"""SQLite 存储层：schema + 轻量迁移 + 跨模块共用的小助手。

金额一律 int 分；日期存 ISO 文本。唯一键 (source, txn_id) 保证导入幂等（红线 §1.6）。
"""

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from threading import Lock
from time import monotonic, sleep

from .models import (
    BUDGET_SCOPE_CATEGORY,
    BUDGET_SCOPE_TOTAL,
    CATEGORY_TRANSFER,
    DECISION_OPEN,
    EVENT_ORIGIN_RULE,
    EVENT_ORIGIN_SESSION,
    GOAL_ACHIEVED,
    GOAL_ACTIVE,
    GOAL_DROPPED,
    GOAL_MISSED,
    SEV_INFO,
    SPENDING_CATEGORIES,
    AuditEvent,
    Budget,
    CategoryOverride,
    Decision,
    Service,
    SpendingGoal,
    Txn,
    event_evidence_key,
    normalize_txn_id,
)

SCHEMA_VERSION = 9
_INITIALIZED: set[Path] = set()
_INIT_LOCK = Lock()


_SERVICE_FIELDS = """(
  service_id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  merchant_canonical TEXT NOT NULL,
  product_key TEXT NOT NULL DEFAULT '',
  billing_period TEXT NOT NULL,
  amount_cents INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  first_seen TEXT NOT NULL,
  last_charged TEXT NOT NULL,
  expected_next TEXT,
  price_history TEXT NOT NULL DEFAULT '[]',
  UNIQUE (merchant_canonical, product_key)
)"""


_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS transactions(
  txn_id TEXT NOT NULL,
  source TEXT NOT NULL,
  date TEXT NOT NULL,
  amount_cents INTEGER NOT NULL,
  merchant_raw TEXT NOT NULL,
  merchant_canonical TEXT,
  category TEXT,
  memo_masked TEXT NOT NULL DEFAULT '',
  merchant_counterparty TEXT NOT NULL DEFAULT '',
  product_raw TEXT NOT NULL DEFAULT '',
  transaction_type TEXT NOT NULL DEFAULT '',
  direction TEXT NOT NULL DEFAULT '',
  charged_at TEXT,
  PRIMARY KEY (source, txn_id)
);
CREATE INDEX IF NOT EXISTS idx_txn_merchant ON transactions(merchant_canonical);
CREATE INDEX IF NOT EXISTS idx_txn_effective_merchant
  ON transactions(COALESCE(NULLIF(merchant_canonical, ''), merchant_raw));

CREATE TABLE IF NOT EXISTS services{_SERVICE_FIELDS};

CREATE TABLE IF NOT EXISTS decisions(
  decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
  service_id INTEGER NOT NULL REFERENCES services(service_id),
  action TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '',
  decided_at TEXT NOT NULL,
  executed_at TEXT,
  due_date TEXT,
  status TEXT NOT NULL DEFAULT 'open',
  followup_result TEXT
);

CREATE TABLE IF NOT EXISTS audit_events(
  event_id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  service_id INTEGER REFERENCES services(service_id),
  severity TEXT NOT NULL,
  evidence_txn_ids TEXT NOT NULL DEFAULT '[]',
  detail TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  origin TEXT NOT NULL DEFAULT 'rule'
);

CREATE TABLE IF NOT EXISTS merchant_cache(
  raw TEXT PRIMARY KEY,
  canonical TEXT NOT NULL,
  category TEXT,
  hits INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS event_dismissals(
  dismissal_id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  evidence_key TEXT NOT NULL UNIQUE,
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_calls(
  call_id INTEGER PRIMARY KEY AUTOINCREMENT,
  called_at TEXT NOT NULL,
  model TEXT NOT NULL,
  purpose TEXT NOT NULL DEFAULT '',
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  cost_micros INTEGER  -- NULL = 单价未知（未计价），不猜
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_month ON llm_calls(called_at);

CREATE TABLE IF NOT EXISTS import_history(
  import_id INTEGER PRIMARY KEY AUTOINCREMENT,
  imported_at TEXT NOT NULL,
  display_name TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  date_start TEXT,
  date_end TEXT,
  count INTEGER NOT NULL DEFAULT 0,
  inserted INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0,
  corrected INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,
  error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_import_hash ON import_history(content_hash);

CREATE TABLE IF NOT EXISTS budgets(
  budget_id INTEGER PRIMARY KEY AUTOINCREMENT,
  scope_type TEXT NOT NULL,
  scope_key TEXT NOT NULL DEFAULT '',
  month TEXT NOT NULL DEFAULT '',  -- '' = 默认月模板；YYYY-MM = 指定月覆盖
  limit_cents INTEGER NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (scope_type, scope_key, month)
);

CREATE TABLE IF NOT EXISTS category_overrides(
  override_id INTEGER PRIMARY KEY AUTOINCREMENT,
  match_key TEXT NOT NULL UNIQUE,
  category TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spending_goals(
  goal_id INTEGER PRIMARY KEY AUTOINCREMENT,
  month TEXT NOT NULL,
  category TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  target_cents INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL,
  reviewed_at TEXT,
  note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS agent_conversations(
  conversation_id TEXT PRIMARY KEY,
  profile TEXT NOT NULL DEFAULT 'spending',
  title TEXT NOT NULL DEFAULT '',
  messages_json TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_conv_updated ON agent_conversations(updated_at DESC);
"""


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """独立写操作先取得写锁；嵌套操作只释放自己的保存点，由外层提交。"""
    if not conn.in_transaction:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            yield
        return
    conn.execute("SAVEPOINT db_write")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO db_write")
        raise
    finally:
        conn.execute("RELEASE db_write")


def _enable_wal(conn: sqlite3.Connection) -> None:
    # 两个进程同时从 rollback journal 切到 WAL 时，SQLite 可直接返回 BUSY。
    deadline = monotonic() + 5
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL").fetchone()
            return
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                raise
            sleep(0.01)


def _schema_version(conn: sqlite3.Connection) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise sqlite3.DatabaseError(f"数据库版本 {version} 高于支持的版本 {SCHEMA_VERSION}")
    return version


def connect(path: Path | str) -> sqlite3.Connection:
    """打开（必要时创建）数据库并建好 schema。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        version = _schema_version(conn)
        # 同路径文件可能被用户删除或替换，以连接实际读到的版本为准。
        key = p.resolve()
        if (
            version != SCHEMA_VERSION
            or key not in _INITIALIZED
            or conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal"
        ):
            with _INIT_LOCK:
                _enable_wal(conn)
                if version != SCHEMA_VERSION:
                    conn.execute("PRAGMA foreign_keys = OFF")
                    with transaction(conn):
                        _migrate(conn)
                    conn.execute("PRAGMA foreign_keys = ON")
                _INITIALIZED.add(key)
        return conn
    except BaseException:
        conn.close()
        raise


def _migrate(conn: sqlite3.Connection) -> None:
    """逐级迁移锚点（新建库直接使用当前结构）。

    - v1 → v2：audit_events 补 origin；
    - v4：decisions 补 executed_at（cancel 实际落地日）；
    - v6：保留交易对方、商品、类型及收支证据；新增逐文件 import_history；
    - v7：按业务键保存服务与用户态，保留旧服务 ID；旧交易时间未知。
    - v8：纯增量新增 budgets / category_overrides / spending_goals（V5 记账记忆）。
    - v9：纯增量新增 agent_conversations（V5.1 轻量脱敏对话会话持久化，保留最近 20 条）。
    - 新表由 _SCHEMA 的 CREATE TABLE IF NOT EXISTS 承担，不猜改旧交易事实。
    """
    version = _schema_version(conn)
    if version == SCHEMA_VERSION:
        return  # 等待 BEGIN IMMEDIATE 的另一个进程已经迁移完毕
    # executescript 会隐式提交；每条 DDL 均须加入当前迁移事务。
    for statement in _SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)
    if version < 2:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(audit_events)")}
        if "origin" not in cols:
            conn.execute("ALTER TABLE audit_events ADD COLUMN origin TEXT NOT NULL DEFAULT 'rule'")
    if version < 4:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(decisions)")}
        if cols and "executed_at" not in cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN executed_at TEXT")
    if version < 6:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(transactions)")}
        for name in ("merchant_counterparty", "product_raw", "transaction_type", "direction"):
            if name not in cols:
                conn.execute(f"ALTER TABLE transactions ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
    txn_cols = {r[1] for r in conn.execute("PRAGMA table_info(transactions)")}
    if "charged_at" not in txn_cols:
        conn.execute("ALTER TABLE transactions ADD COLUMN charged_at TEXT")
    service_cols = {r[1] for r in conn.execute("PRAGMA table_info(services)")}
    if "product_key" not in service_cols:
        # AUTOINCREMENT 的历史高水位可能高于现存最大 id，删除过的 id 也不能复用。
        sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='services'").fetchone()
        conn.execute(f"CREATE TABLE services_v7{_SERVICE_FIELDS}")
        fields = (
            "service_id, name, merchant_canonical, billing_period, amount_cents, status,"
            " first_seen, last_charged, expected_next, price_history"
        )
        conn.execute(f"INSERT INTO services_v7 ({fields}) SELECT {fields} FROM services")
        conn.execute("DROP TABLE services")
        conn.execute("ALTER TABLE services_v7 RENAME TO services")
        if sequence:
            conn.execute(
                "UPDATE sqlite_sequence SET seq=MAX(seq, ?) WHERE name='services'", sequence
            )
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise sqlite3.IntegrityError("数据库迁移发现无效外键，已回滚")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _insert_txns(conn: sqlite3.Connection, txns: list[Txn]) -> tuple[int, int, int]:
    inserted = skipped = corrected = 0
    # 旧库可能存有边缘空白单号；重导识别其别名，不改写/删除历史证据键。
    existing: dict[tuple[str, str], str] = {}
    for source, raw_id in conn.execute("SELECT source, txn_id FROM transactions"):
        try:
            existing.setdefault((source, normalize_txn_id(raw_id)), raw_id)
        except ValueError:
            continue
    for t in txns:
        txn_id = normalize_txn_id(t.txn_id)
        txn_id = existing.get((t.source, txn_id), txn_id)
        charged_at = t.charged_at.isoformat() if t.charged_at is not None else None
        cur = conn.execute(
            """INSERT INTO transactions
               (txn_id, source, date, amount_cents, merchant_raw,
                merchant_canonical, category, memo_masked, merchant_counterparty,
                product_raw, transaction_type, direction, charged_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT (source, txn_id) DO NOTHING""",
            (
                txn_id,
                t.source,
                t.date.isoformat(),
                t.amount_cents,
                t.merchant_raw,
                t.merchant_canonical,
                t.category,
                t.memo_masked,
                t.merchant_counterparty,
                t.product_raw,
                t.transaction_type,
                t.direction,
                charged_at,
            ),
        )
        if cur.rowcount:
            inserted += 1
            existing[(t.source, normalize_txn_id(t.txn_id))] = txn_id
            continue
        skipped += 1
        changed = False
        # 只有重读原账单得到明确收支方向，才修复旧解析器遗失/误记的事实。
        # 保留已有归一名称和类别；原始凭证确定的 transfer 是例外。
        if t.direction:
            cur = conn.execute(
                """UPDATE transactions SET charged_at=CASE WHEN date=? THEN charged_at END,
                   date=?, amount_cents=?, merchant_raw=?,
                   memo_masked=?, merchant_counterparty=?, product_raw=?, transaction_type=?,
                   direction=?, category=CASE WHEN ?='transfer' THEN 'transfer' ELSE category END
                   WHERE source=? AND txn_id=? AND
                   (date<>? OR amount_cents<>? OR merchant_raw<>? OR memo_masked<>?
                    OR merchant_counterparty<>? OR product_raw<>? OR transaction_type<>?
                    OR direction<>? OR (?='transfer' AND category IS NOT 'transfer'))""",
                (
                    t.date.isoformat(),
                    t.date.isoformat(),
                    t.amount_cents,
                    t.merchant_raw,
                    t.memo_masked,
                    t.merchant_counterparty,
                    t.product_raw,
                    t.transaction_type,
                    t.direction,
                    t.category,
                    t.source,
                    txn_id,
                    t.date.isoformat(),
                    t.amount_cents,
                    t.merchant_raw,
                    t.memo_masked,
                    t.merchant_counterparty,
                    t.product_raw,
                    t.transaction_type,
                    t.direction,
                    t.category,
                ),
            )
            changed = bool(cur.rowcount)
        if charged_at is not None:
            cur = conn.execute(
                "UPDATE transactions SET charged_at=?, date=? WHERE source=? AND txn_id=?"
                " AND (charged_at IS NOT ? OR date<>?)",
                (charged_at, t.date.isoformat(), t.source, txn_id, charged_at, t.date.isoformat()),
            )
            changed |= bool(cur.rowcount)
        corrected += changed
    return inserted, skipped, corrected


def insert_txns(conn: sqlite3.Connection, txns: list[Txn]) -> tuple[int, int]:
    """按来源和稳定单号幂等插入；失败整批回滚，绝不按日期/商户/金额吞单。"""
    with transaction(conn):
        inserted, skipped, _ = _insert_txns(conn, txns)
    return inserted, skipped


def record_import(conn: sqlite3.Connection, record: dict, txns: list[Txn] | None = None) -> dict:
    """单文件流水及历史原子落库；调用方只传安全文件名和固定错误文案。"""
    record = dict(record)
    with transaction(conn):
        if txns is not None:
            inserted, skipped, corrected = _insert_txns(conn, txns)
            record.update(inserted=inserted, skipped=skipped, corrected=corrected)
            record["status"] = (
                "partial_overlap" if inserted and skipped else "duplicate" if skipped else "success"
            )
        names = (
            "imported_at",
            "display_name",
            "content_hash",
            "source",
            "date_start",
            "date_end",
            "count",
            "inserted",
            "skipped",
            "corrected",
            "status",
            "error",
        )
        cur = conn.execute(
            f"INSERT INTO import_history ({','.join(names)}) "
            f"VALUES ({','.join('?' for _ in names)})",
            tuple(record[name] for name in names),
        )
        record["import_id"] = cur.lastrowid
    return record


def load_import_history(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    """最近的逐文件导入记录（不含原始路径、密码或账单行）。"""
    cur = conn.execute("SELECT * FROM import_history ORDER BY import_id DESC LIMIT ?", (limit,))
    names = [column[0] for column in cur.description]
    return [dict(zip(names, row, strict=True)) for row in cur]


def load_txns(
    conn: sqlite3.Connection, source: str | None = None, *, merchant: str | None = None
) -> list[Txn]:
    """按来源或有效商户读取交易，按 (date, txn_id) 稳定排序。"""
    q = (
        "SELECT txn_id, source, date, amount_cents, merchant_raw,"
        " merchant_canonical, category, memo_masked, merchant_counterparty, product_raw,"
        " transaction_type, direction, charged_at FROM transactions"
    )
    args: list[str] = []
    filters: list[str] = []
    if source:
        filters.append("source = ?")
        args.append(source)
    if merchant is not None:
        filters.append("COALESCE(NULLIF(merchant_canonical, ''), merchant_raw) = ?")
        args.append(merchant)
    if filters:
        q += " WHERE " + " AND ".join(filters)
    q += " ORDER BY date, txn_id"
    return [
        Txn(
            txn_id=r[0],
            source=r[1],
            date=date.fromisoformat(r[2]),
            amount_cents=r[3],
            merchant_raw=r[4],
            merchant_canonical=r[5],
            category=r[6],
            memo_masked=r[7],
            merchant_counterparty=r[8],
            product_raw=r[9],
            transaction_type=r[10],
            direction=r[11],
            charged_at=datetime.fromisoformat(r[12]) if r[12] else None,
        )
        for r in conn.execute(q, args)
    ]


def replace_services(
    conn: sqlite3.Connection, services_json: list[dict]
) -> dict[tuple[str, str], int]:
    """按业务键更新台账，返回本轮服务的真实 id，保留有决定或事件引用的历史行。"""
    ids: dict[tuple[str, str], int] = {}
    with transaction(conn):
        unreferenced = {
            row[0]
            for row in conn.execute(
                "SELECT service_id FROM services EXCEPT SELECT service_id FROM decisions"
                " EXCEPT SELECT service_id FROM audit_events"
            )
        }
        for s in services_json:
            key = (s["merchant_canonical"], s.get("product_key", ""))
            (sid,) = conn.execute(
                """INSERT INTO services
                   (merchant_canonical, product_key, name, billing_period, amount_cents, status,
                    first_seen, last_charged, expected_next, price_history)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT (merchant_canonical, product_key) DO UPDATE SET
                   name=excluded.name, billing_period=excluded.billing_period,
                   amount_cents=excluded.amount_cents, status=excluded.status,
                   first_seen=excluded.first_seen, last_charged=excluded.last_charged,
                   expected_next=excluded.expected_next, price_history=excluded.price_history
                   RETURNING service_id""",
                (
                    *key,
                    s["name"],
                    s["billing_period"],
                    s["amount_cents"],
                    s["status"],
                    s["first_seen"],
                    s["last_charged"],
                    s["expected_next"],
                    json.dumps(s["price_history"]),
                ),
            ).fetchone()
            ids[key] = sid
            unreferenced.discard(sid)
        conn.executemany(
            "DELETE FROM services WHERE service_id=?", ((sid,) for sid in unreferenced)
        )
    return ids


def rewrite_events(conn: sqlite3.Connection, events: list[dict]) -> None:
    """audit 派生事件全量重写（origin=rule）；session 迁移事件不可变，保留。"""
    with transaction(conn):
        conn.execute("DELETE FROM audit_events WHERE origin = ?", (EVENT_ORIGIN_RULE,))
        for e in events:
            conn.execute(
                """INSERT INTO audit_events
                   (kind, service_id, severity, evidence_txn_ids, detail, created_at, origin)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    e["kind"],
                    e["service_id"],
                    e["severity"],
                    json.dumps(e["evidence_txn_ids"]),
                    e["detail"],
                    e["created_at"],
                    EVENT_ORIGIN_RULE,
                ),
            )


def append_event(
    conn: sqlite3.Connection,
    *,
    kind: str,
    service_id: int | None = None,
    severity: str = SEV_INFO,
    evidence_txn_ids: list[str] | None = None,
    detail: str = "",
    created_at: date | None = None,
) -> int:
    """追加 session 事件（状态迁移伴随事件，AGENTS.md §5），返回 event_id。"""
    with transaction(conn):
        cur = conn.execute(
            """INSERT INTO audit_events
               (kind, service_id, severity, evidence_txn_ids, detail, created_at, origin)
               VALUES (?,?,?,?,?,?,?)""",
            (
                kind,
                service_id,
                severity,
                json.dumps(evidence_txn_ids or []),
                detail,
                (created_at or date.today()).isoformat(),
                EVENT_ORIGIN_SESSION,
            ),
        )
        return int(cur.lastrowid)


def load_events(
    conn: sqlite3.Connection, origin: str | None = None, service_id: int | None = None
) -> list[AuditEvent]:
    """读回事件（报告/行动清单/TUI 只读这张表）。"""
    q = (
        "SELECT event_id, kind, service_id, severity, evidence_txn_ids, detail,"
        " created_at, origin FROM audit_events"
    )
    conds: list[str] = []
    args: list = []
    if origin is not None:
        conds.append("origin = ?")
        args.append(origin)
    if service_id is not None:
        conds.append("service_id = ?")
        args.append(service_id)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY event_id"
    return [
        AuditEvent(
            event_id=r[0],
            kind=r[1],
            service_id=r[2],
            severity=r[3],
            evidence_txn_ids=json.loads(r[4]),
            detail=r[5],
            created_at=date.fromisoformat(r[6]),
        )
        for r in conn.execute(q, args)
    ]


def dismissed_evidence_keys(conn: sqlite3.Connection) -> set[str]:
    """已关闭的孤儿事件证据键集合（report/actions/check 统一跳过命中项）。"""
    return {r[0] for r in conn.execute("SELECT evidence_key FROM event_dismissals")}


def find_event_by_evidence_key(conn: sqlite3.Connection, key: str) -> int | None:
    """按证据键（kind|txn1|txn2…）定位现行规则事件的 event_id；找不到返回 None。"""
    kind, _, rest = key.partition("|")
    txns = [t for t in rest.split("|") if t]
    row = conn.execute(
        "SELECT event_id, evidence_txn_ids FROM audit_events WHERE origin = ? AND kind = ?",
        (EVENT_ORIGIN_RULE, kind),
    ).fetchall()
    for event_id, evidence_json in row:
        if event_evidence_key(kind, json.loads(evidence_json or "[]")) == key or (
            sorted(json.loads(evidence_json or "[]")) == sorted(txns)
        ):
            return int(event_id)
    return None


def dismiss_event(
    conn: sqlite3.Connection, event_id: int, note: str = "", *, today: date | None = None
) -> tuple[int, str]:
    """关闭一条孤儿规则事件：按 (kind, 证据) 记入 event_dismissals，返回 (id, 证据键)。

    只接受 origin=rule 且无 service_id 的事件，否则抛 ValueError（信息可直接展示）：
    - session 事件是历史记录，不是待办；
    - 挂了服务的事件能走 decide/resolve，且 post_cancellation 一类会驱动
      cancelled→zombie 状态迁移——单独 dismiss 会造成「报告无异常但状态仍是
      zombie」的分裂，故一律留给决定流程处理。
    """
    with transaction(conn):
        row = conn.execute(
            "SELECT kind, evidence_txn_ids, origin, service_id FROM audit_events WHERE event_id=?",
            (event_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"事件 #{event_id} 不存在")
        kind, evidence_json, origin, service_id = row
        if origin != EVENT_ORIGIN_RULE:
            raise ValueError(f"事件 #{event_id} 是状态迁移记录（origin=session），不支持关闭")
        if service_id is not None:
            raise ValueError(
                f"事件 #{event_id} 挂在服务 #{service_id} 上：请用 decide/resolve 处理，"
                "dismiss 只关闭无台账服务的发现"
            )
        key = event_evidence_key(kind, json.loads(evidence_json or "[]"))
        conn.execute(
            """INSERT INTO event_dismissals (kind, evidence_key, note, created_at)
               VALUES (?,?,?,?)
               ON CONFLICT (evidence_key) DO UPDATE SET note = excluded.note""",
            (kind, key, note, (today or date.today()).isoformat()),
        )
        did = conn.execute(
            "SELECT dismissal_id FROM event_dismissals WHERE evidence_key = ?", (key,)
        ).fetchone()[0]
        # 派生事件立即从库里撤下（报告/月报/check 直接读表）；下次 audit 按证据键不再重建
        for other_id, other_json in conn.execute(
            "SELECT event_id, evidence_txn_ids FROM audit_events WHERE origin = ? AND kind = ?",
            (EVENT_ORIGIN_RULE, kind),
        ).fetchall():
            if event_evidence_key(kind, json.loads(other_json or "[]")) == key:
                conn.execute("DELETE FROM audit_events WHERE event_id = ?", (other_id,))
    return int(did), key


def add_decision(
    conn: sqlite3.Connection,
    service_id: int,
    action: str,
    *,
    reason: str = "",
    due_date: date | None = None,
    decided_at: date | None = None,
    status: str = DECISION_OPEN,
    executed_at: date | None = None,
) -> int:
    """记录一条决定，返回 decision_id。executed_at：cancel 立即落地时的执行日。"""
    with transaction(conn):
        cur = conn.execute(
            """INSERT INTO decisions
               (service_id, action, reason, decided_at, due_date, status, executed_at)
               VALUES (?,?,?,?,?,?,?)""",
            (
                service_id,
                action,
                reason,
                (decided_at or date.today()).isoformat(),
                due_date.isoformat() if due_date else None,
                status,
                executed_at.isoformat() if executed_at else None,
            ),
        )
        return int(cur.lastrowid)


def _decision_from_row(r: tuple) -> Decision:
    return Decision(
        decision_id=r[0],
        service_id=r[1],
        action=r[2],
        reason=r[3],
        decided_at=date.fromisoformat(r[4]),
        executed_at=date.fromisoformat(r[5]) if r[5] else None,
        due_date=date.fromisoformat(r[6]) if r[6] else None,
        status=r[7],
        followup_result=r[8] or "",
    )


_DECISION_COLS = (
    "decision_id, service_id, action, reason, decided_at, executed_at, due_date, status,"
    " followup_result"
)


def load_decisions(conn: sqlite3.Connection, service_id: int | None = None) -> list[Decision]:
    q = f"SELECT {_DECISION_COLS} FROM decisions"
    args: tuple = ()
    if service_id is not None:
        q += " WHERE service_id = ?"
        args = (service_id,)
    q += " ORDER BY decision_id"
    return [_decision_from_row(r) for r in conn.execute(q, args)]


def decisions_by_service_key(conn: sqlite3.Connection) -> dict[tuple[str, str], list[Decision]]:
    """按商户与产品分组读取决定，保留同一服务内的决定顺序。"""
    q = (
        "SELECT s.merchant_canonical, s.product_key, d.decision_id, d.service_id, d.action,"
        " d.reason, d.decided_at, d.executed_at, d.due_date, d.status, d.followup_result"
        " FROM decisions d JOIN services s ON s.service_id = d.service_id"
        " ORDER BY d.decision_id"
    )
    out: dict[tuple[str, str], list[Decision]] = {}
    for row in conn.execute(q):
        out.setdefault((row[0], row[1]), []).append(_decision_from_row(row[2:]))
    return out


def get_decision(conn: sqlite3.Connection, decision_id: int) -> Decision | None:
    row = conn.execute(
        f"SELECT {_DECISION_COLS} FROM decisions WHERE decision_id = ?", (decision_id,)
    ).fetchone()
    return _decision_from_row(row) if row else None


def resolve_decision(
    conn: sqlite3.Connection,
    decision_id: int,
    status: str,
    *,
    followup_result: str = "",
    executed_at: date | None = None,
) -> Decision | None:
    """更新决定状态（done=已落地 / dropped=放弃），返回更新后的 Decision。

    落地（done）时记录 executed_at：post_cancellation 的判定基准。
    """
    with transaction(conn):
        if executed_at is not None:
            cur = conn.execute(
                "UPDATE decisions SET status = ?, followup_result = ?, executed_at = ?"
                " WHERE decision_id = ?",
                (status, followup_result, executed_at.isoformat(), decision_id),
            )
        else:
            cur = conn.execute(
                "UPDATE decisions SET status = ?, followup_result = ? WHERE decision_id = ?",
                (status, followup_result, decision_id),
            )
        if not cur.rowcount:
            return None
        return get_decision(conn, decision_id)


def load_services(conn: sqlite3.Connection) -> list[Service]:
    """读回台账（TUI / 行动清单 / check 用）。"""
    rows = conn.execute(
        """SELECT service_id, name, merchant_canonical, billing_period, amount_cents,
           status, first_seen, last_charged, expected_next, price_history, product_key
           FROM services ORDER BY merchant_canonical, product_key"""
    ).fetchall()
    return [
        Service(
            service_id=r[0],
            name=r[1],
            merchant_canonical=r[2],
            billing_period=r[3],
            amount_cents=r[4],
            status=r[5],
            first_seen=date.fromisoformat(r[6]),
            last_charged=date.fromisoformat(r[7]),
            expected_next=date.fromisoformat(r[8]) if r[8] else None,
            price_history=[(date.fromisoformat(d), int(a)) for d, a in json.loads(r[9] or "[]")],
            product_key=r[10],
        )
        for r in rows
    ]


def service_status_map(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    """按业务键恢复每项服务的状态。"""
    return {
        (merchant, product): status
        for merchant, product, status in conn.execute(
            "SELECT merchant_canonical, product_key, status FROM services"
        )
    }


def rekey_service(conn: sqlite3.Connection, service_id: int, product_key: str) -> None:
    """审计确认旧服务的产品后更新业务键，保留原 id、状态和外键引用。"""
    with transaction(conn):
        conn.execute(
            "UPDATE services SET product_key=? WHERE service_id=?", (product_key, service_id)
        )


def set_service_status(conn: sqlite3.Connection, service_id: int, status: str) -> None:
    with transaction(conn):
        conn.execute("UPDATE services SET status = ? WHERE service_id = ?", (status, service_id))


def get_service(conn: sqlite3.Connection, service_id: int) -> Service | None:
    """按 id 取单条台账（CLI/TUI/技能共用）。"""
    return next((s for s in load_services(conn) if s.service_id == service_id), None)


def cache_get(conn: sqlite3.Connection, raw: str) -> tuple[str, str | None] | None:
    """merchant_cache 查询；命中即回填 hits（缓存命中绝不发 LLM 请求，红线 §6）。"""
    with transaction(conn):
        row = conn.execute(
            "SELECT canonical, category FROM merchant_cache WHERE raw = ?", (raw,)
        ).fetchone()
        if row is not None:
            conn.execute("UPDATE merchant_cache SET hits = hits + 1 WHERE raw = ?", (raw,))
        return (row[0], row[1]) if row is not None else None


def cache_put(conn: sqlite3.Connection, raw: str, canonical: str, category: str | None) -> None:
    with transaction(conn):
        conn.execute(
            """INSERT INTO merchant_cache (raw, canonical, category, hits)
               VALUES (?,?,?,0)
               ON CONFLICT (raw) DO UPDATE SET canonical=?, category=?""",
            (raw, canonical, category, canonical, category),
        )


# ---- LLM 调用成本记账（V3 ROI 看板）----


def record_llm_call(
    conn: sqlite3.Connection,
    *,
    model: str,
    purpose: str,
    prompt_tokens: int,
    completion_tokens: int,
    cost_micros: int | None,
    called_at: date | None = None,
) -> None:
    """记录一次 LLM 调用的 token 用量与估算成本。

    cost_micros 为 None 表示「单价未知，未计价」——存 NULL 而不是 0，
    否则未计价会被当成免费，ROI 就被算虚了。
    """
    with transaction(conn):
        conn.execute(
            """INSERT INTO llm_calls
               (called_at, model, purpose, prompt_tokens, completion_tokens, cost_micros)
               VALUES (?,?,?,?,?,?)""",
            (
                (called_at or date.today()).isoformat(),
                model,
                purpose,
                max(0, prompt_tokens),
                max(0, completion_tokens),
                cost_micros,
            ),
        )


def llm_cost_summary(conn: sqlite3.Connection, month: str | None = None) -> dict:
    """LLM 成本汇总：调用数、token 数、已计价成本（微元）。

    month=None 统计全部；有 month 时只统计该自然月（called_at 前 7 位）。
    unpriced_calls = 有 token 用量但单价未知的调用数（成本不可信时看它）。
    """
    where = ""
    args: tuple = ()
    if month:
        where = "WHERE called_at LIKE ?"
        args = (f"{month}%",)
    row = conn.execute(
        f"""SELECT COUNT(*),
                   COALESCE(SUM(prompt_tokens), 0),
                   COALESCE(SUM(completion_tokens), 0),
                   COALESCE(SUM(cost_micros), 0),
                   COALESCE(SUM(CASE WHEN cost_micros IS NULL THEN 1 ELSE 0 END), 0)
            FROM llm_calls {where}""",
        args,
    ).fetchone()
    return {
        "calls": row[0],
        "prompt_tokens": row[1],
        "completion_tokens": row[2],
        "cost_micros": row[3],
        "unpriced_calls": row[4],
    }


def llm_calls_by_month(conn: sqlite3.Connection) -> list[tuple[str, int, int]]:
    """按自然月汇总已计价成本：(YYYY-MM, 调用数, 成本微元)。"""
    rows = conn.execute(
        """SELECT substr(called_at, 1, 7) AS ym,
                  COUNT(*),
                  COALESCE(SUM(cost_micros), 0)
           FROM llm_calls
           WHERE cost_micros IS NOT NULL
           GROUP BY ym
           ORDER BY ym"""
    ).fetchall()
    return [(r[0], r[1], r[2]) for r in rows]


# ---- V5 记账记忆：预算 / 分类纠错 / 消费目标（schema v8）----

_MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
_GOAL_STATUSES = (GOAL_ACTIVE, GOAL_ACHIEVED, GOAL_MISSED, GOAL_DROPPED)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _check_cents(value: object, name: str) -> int:
    """金额必须是非负 int 分（红线 §1.5：拒绝 float/bool）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} 必须是非负整数（单位：分）")
    return value


def _check_month(month: str, *, allow_template: bool) -> str:
    if (allow_template and month == "") or _MONTH_RE.fullmatch(month):
        return month
    hint = "YYYY-MM 或空串（默认月模板）" if allow_template else "YYYY-MM"
    raise ValueError(f"月份格式应为 {hint}：{month!r}")


def _check_category(category: str) -> str:
    if category not in SPENDING_CATEGORIES:
        options = "、".join(SPENDING_CATEGORIES)
        raise ValueError(f"未知消费类别：{category!r}（可选：{options}）")
    return category


_BUDGET_COLS = "budget_id, scope_type, scope_key, month, limit_cents, updated_at"


def upsert_budget(
    conn: sqlite3.Connection,
    scope_type: str,
    scope_key: str,
    month: str,
    limit_cents: int,
    *,
    updated_at: str | None = None,
) -> Budget:
    """按 (scope_type, scope_key, month) 写入或覆盖预算；total 的 scope_key 必须为空串。"""
    _check_cents(limit_cents, "limit_cents")
    _check_month(month, allow_template=True)
    if scope_type == BUDGET_SCOPE_TOTAL:
        if scope_key:
            raise ValueError("总预算的 scope_key 必须为空串")
    elif scope_type == BUDGET_SCOPE_CATEGORY:
        _check_category(scope_key)
    else:
        raise ValueError(f"未知预算范围：{scope_type!r}（可选：total、category）")
    with transaction(conn):
        row = conn.execute(
            f"""INSERT INTO budgets (scope_type, scope_key, month, limit_cents, updated_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT (scope_type, scope_key, month) DO UPDATE SET
               limit_cents=excluded.limit_cents, updated_at=excluded.updated_at
               RETURNING {_BUDGET_COLS}""",
            (scope_type, scope_key, month, limit_cents, updated_at or _now_iso()),
        ).fetchone()
    return Budget(*row)


def load_budgets(conn: sqlite3.Connection, *, month: str | None = None) -> list[Budget]:
    """month=None 返回全部；指定月份时返回该月覆盖 + 默认月模板（month=''）。"""
    q = f"SELECT {_BUDGET_COLS} FROM budgets"
    args: tuple = ()
    if month is not None:
        q += " WHERE month IN (?, '')"
        args = (month,)
    q += " ORDER BY month, scope_type DESC, scope_key"
    return [Budget(*r) for r in conn.execute(q, args)]


def delete_budget(conn: sqlite3.Connection, budget_id: int) -> bool:
    with transaction(conn):
        cur = conn.execute("DELETE FROM budgets WHERE budget_id = ?", (budget_id,))
    return bool(cur.rowcount)


def get_budget(
    conn: sqlite3.Connection, scope_type: str, scope_key: str, month: str
) -> Budget | None:
    row = conn.execute(
        f"SELECT {_BUDGET_COLS} FROM budgets WHERE scope_type=? AND scope_key=? AND month=?",
        (scope_type, scope_key, month),
    ).fetchone()
    return Budget(*row) if row else None


def get_budget_by_id(conn: sqlite3.Connection, budget_id: int) -> Budget | None:
    row = conn.execute(
        f"SELECT {_BUDGET_COLS} FROM budgets WHERE budget_id = ?", (budget_id,)
    ).fetchone()
    return Budget(*row) if row else None


_OVERRIDE_COLS = "override_id, match_key, category, note, updated_at"


def upsert_category_override(
    conn: sqlite3.Connection,
    match_key: str,
    category: str,
    *,
    note: str = "",
    updated_at: str | None = None,
) -> CategoryOverride:
    """记录用户分类纠错；match_key 不区分大小写去重（同键再次纠错即覆盖）。"""
    key = match_key.strip()
    if not key:
        raise ValueError("match_key 不能为空")
    _check_category(category)
    stamp = updated_at or _now_iso()
    with transaction(conn):
        existing = next(
            (o for o in load_category_overrides(conn) if o.match_key.casefold() == key.casefold()),
            None,
        )
        if existing is None:
            row = conn.execute(
                f"""INSERT INTO category_overrides (match_key, category, note, updated_at)
                   VALUES (?,?,?,?) RETURNING {_OVERRIDE_COLS}""",
                (key, category, note, stamp),
            ).fetchone()
        else:
            row = conn.execute(
                f"""UPDATE category_overrides SET match_key=?, category=?, note=?, updated_at=?
                   WHERE override_id=? RETURNING {_OVERRIDE_COLS}""",
                (key, category, note, stamp, existing.override_id),
            ).fetchone()
    return CategoryOverride(*row)


def load_category_overrides(conn: sqlite3.Connection) -> list[CategoryOverride]:
    return [
        CategoryOverride(*r)
        for r in conn.execute(
            f"SELECT {_OVERRIDE_COLS} FROM category_overrides ORDER BY override_id"
        )
    ]


def delete_category_override(conn: sqlite3.Connection, override_id: int) -> bool:
    with transaction(conn):
        cur = conn.execute("DELETE FROM category_overrides WHERE override_id = ?", (override_id,))
    return bool(cur.rowcount)


def count_matching_override_txns(conn: sqlite3.Connection, match_key: str) -> int:
    """只读统计若写入/应用该 match_key 将同步影响多少笔历史非转账交易（供 HITL Preview 使用）。"""
    key = match_key.strip()
    if not key:
        return 0
    folded = key.casefold()
    existing = load_category_overrides(conn)
    synthetic = [o for o in existing if o.match_key.casefold() != folded]
    synthetic.append(CategoryOverride(0, key, "other", "", ""))
    count = 0
    for raw, canonical in conn.execute(
        "SELECT merchant_raw, merchant_canonical FROM transactions WHERE category IS NOT ?",
        (CATEGORY_TRANSFER,),
    ).fetchall():
        texts = (raw, canonical or "")
        texts_folded = [t.casefold() for t in texts if t]
        if not any(folded in t for t in texts_folded):
            continue
        best = _best_override(synthetic, texts)
        if best is None or best.match_key.casefold() == folded:
            count += 1
    return count


def _best_override(
    overrides: list[CategoryOverride], candidates: tuple[str, ...]
) -> CategoryOverride | None:
    texts = [c.strip().casefold() for c in candidates if c and c.strip()]
    if not texts:
        return None
    for o in overrides:
        if o.match_key.casefold() in texts:
            return o
    for o in sorted(overrides, key=lambda o: (-len(o.match_key), o.override_id or 0)):
        key = o.match_key.casefold()
        if key and any(key in text for text in texts):
            return o
    return None


def find_category_override(conn: sqlite3.Connection, *candidates: str) -> CategoryOverride | None:
    """按候选串（原始商户、规范名、商品名等）查用户纠错。

    先做不区分大小写的精确匹配，再做子串匹配（match_key 越长越具体，优先）。
    """
    return _best_override(load_category_overrides(conn), candidates)


def apply_category_override(conn: sqlite3.Connection, match_key: str, category: str) -> int:
    """按纠错回刷历史分类：非 transfer 交易与 merchant_cache 中由该 match_key 决定的行。

    匹配口径与 find_category_override 一致；若更具体的其他纠错命中同一行，则让位于它。
    返回回刷的交易笔数。
    """
    key = match_key.strip()
    if not key:
        raise ValueError("match_key 不能为空")
    _check_category(category)
    folded = key.casefold()
    with transaction(conn):
        overrides = load_category_overrides(conn)

        def owns(*texts: str) -> bool:
            texts_folded = [t.casefold() for t in texts if t]
            if not any(folded in t for t in texts_folded):
                return False
            best = _best_override(overrides, texts)
            return best is None or best.match_key.casefold() == folded

        txn_rows = [
            (source, txn_id)
            for source, txn_id, raw, canonical in conn.execute(
                "SELECT source, txn_id, merchant_raw, merchant_canonical FROM transactions"
                " WHERE category IS NOT ?",
                (CATEGORY_TRANSFER,),
            ).fetchall()
            if owns(raw, canonical or "")
        ]
        conn.executemany(
            "UPDATE transactions SET category=? WHERE source=? AND txn_id=?",
            ((category, source, txn_id) for source, txn_id in txn_rows),
        )
        cache_rows = [
            raw
            for raw, canonical in conn.execute(
                "SELECT raw, canonical FROM merchant_cache"
            ).fetchall()
            if owns(raw, canonical)
        ]
        conn.executemany(
            "UPDATE merchant_cache SET category=? WHERE raw=?",
            ((category, raw) for raw in cache_rows),
        )
    return len(txn_rows)


_GOAL_COLS = "goal_id, month, category, title, target_cents, status, created_at, reviewed_at, note"


def create_spending_goal(
    conn: sqlite3.Connection,
    month: str,
    title: str,
    target_cents: int,
    *,
    category: str = "",
    note: str = "",
    created_at: str | None = None,
) -> SpendingGoal:
    """新建消费调整目标（category='' 表示总支出目标）。"""
    _check_month(month, allow_template=False)
    _check_cents(target_cents, "target_cents")
    if not title.strip():
        raise ValueError("目标标题不能为空")
    if category:
        _check_category(category)
    with transaction(conn):
        row = conn.execute(
            f"""INSERT INTO spending_goals
               (month, category, title, target_cents, status, created_at, note)
               VALUES (?,?,?,?,?,?,?) RETURNING {_GOAL_COLS}""",
            (
                month,
                category,
                title.strip(),
                target_cents,
                GOAL_ACTIVE,
                created_at or _now_iso(),
                note,
            ),
        ).fetchone()
    return SpendingGoal(*row)


def load_spending_goals(
    conn: sqlite3.Connection, *, month: str | None = None, status: str | None = None
) -> list[SpendingGoal]:
    q = f"SELECT {_GOAL_COLS} FROM spending_goals"
    conds: list[str] = []
    args: list[str] = []
    if month is not None:
        conds.append("month = ?")
        args.append(month)
    if status is not None:
        conds.append("status = ?")
        args.append(status)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY month, goal_id"
    return [SpendingGoal(*r) for r in conn.execute(q, args)]


def get_spending_goal(conn: sqlite3.Connection, goal_id: int) -> SpendingGoal | None:
    row = conn.execute(
        f"SELECT {_GOAL_COLS} FROM spending_goals WHERE goal_id = ?", (goal_id,)
    ).fetchone()
    return SpendingGoal(*row) if row else None


def update_spending_goal_status(
    conn: sqlite3.Connection,
    goal_id: int,
    status: str,
    *,
    note: str | None = None,
    reviewed_at: str | None = None,
) -> SpendingGoal | None:
    """复盘目标：更新状态与复盘时间；note=None 保留原备注。目标不存在返回 None。"""
    if status not in _GOAL_STATUSES:
        raise ValueError(f"未知目标状态：{status!r}（可选：{'、'.join(_GOAL_STATUSES)}）")
    with transaction(conn):
        row = conn.execute(
            f"""UPDATE spending_goals SET status=?, reviewed_at=?, note=COALESCE(?, note)
               WHERE goal_id=? RETURNING {_GOAL_COLS}""",
            (status, reviewed_at or _now_iso(), note, goal_id),
        ).fetchone()
    return SpendingGoal(*row) if row else None


# ---- V5.1 轻量脱敏 Agent 会话持久化（schema v9，保留最近 N 条）----


def save_agent_conversation(
    conn: sqlite3.Connection,
    conversation_id: str,
    messages: list[dict],
    *,
    profile: str = "spending",
    title: str = "",
    updated_at: str | None = None,
    max_keep: int = 20,
) -> None:
    """保存脱敏后的对话消息并自动清理超出上限的旧会话。"""
    cid = conversation_id.strip()
    if not cid:
        raise ValueError("conversation_id 不能为空")
    derived_title = title.strip()
    if not derived_title:
        for msg in messages:
            if msg.get("role") == "user" and isinstance(msg.get("content"), str):
                derived_title = msg["content"].strip().replace("\n", " ")[:48]
                if derived_title:
                    break
    stamp = updated_at or _now_iso()
    payload = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
    with transaction(conn):
        conn.execute(
            """INSERT INTO agent_conversations
               (conversation_id, profile, title, messages_json, updated_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT (conversation_id) DO UPDATE SET
               profile=excluded.profile,
               title=CASE WHEN excluded.title != '' THEN excluded.title ELSE title END,
               messages_json=excluded.messages_json,
               updated_at=excluded.updated_at""",
            (cid, profile, derived_title or "新对话", payload, stamp),
        )
        if max_keep > 0:
            conn.execute(
                """DELETE FROM agent_conversations
                   WHERE conversation_id NOT IN (
                       SELECT conversation_id FROM agent_conversations
                       ORDER BY updated_at DESC, rowid DESC
                       LIMIT ?
                   )""",
                (max_keep,),
            )


def load_agent_conversation(conn: sqlite3.Connection, conversation_id: str) -> dict | None:
    row = conn.execute(
        """SELECT conversation_id, profile, title, messages_json, updated_at
           FROM agent_conversations WHERE conversation_id = ?""",
        (conversation_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        messages = json.loads(row[3] or "[]")
        if not isinstance(messages, list):
            messages = []
    except json.JSONDecodeError:
        messages = []
    return {
        "conversation_id": row[0],
        "profile": row[1],
        "title": row[2],
        "messages": messages,
        "updated_at": row[4],
    }


def list_agent_conversations(conn: sqlite3.Connection, *, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        """SELECT conversation_id, profile, title, updated_at
           FROM agent_conversations
           ORDER BY updated_at DESC, rowid DESC
           LIMIT ?""",
        (max(1, limit),),
    ).fetchall()
    return [
        {
            "conversation_id": r[0],
            "profile": r[1],
            "title": r[2] or "新对话",
            "updated_at": r[3],
        }
        for r in rows
    ]


def delete_agent_conversation(conn: sqlite3.Connection, conversation_id: str) -> bool:
    with transaction(conn):
        cur = conn.execute(
            "DELETE FROM agent_conversations WHERE conversation_id = ?", (conversation_id,)
        )
    return bool(cur.rowcount)
