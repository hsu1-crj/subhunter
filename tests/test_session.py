"""session 管道测试：手造 Txn + 临时 db，不依赖 fixtures 文件（AGENTS.md §9）。"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest

from subhunter import db
from subhunter.auditor import audit, pipeline, session
from subhunter.config import Config
from subhunter.models import (
    CATEGORY_TRANSFER,
    KIND_DUPLICATE_CHARGE,
    KIND_IDLE_SUSPECT,
    KIND_POST_CANCELLATION_CHARGE,
    KIND_PRICE_HIKE,
    KIND_RENEWAL_UPCOMING,
    KIND_STATUS_CHANGE,
    PERIOD_MONTHLY,
    STATUS_ACTIVE,
    STATUS_ZOMBIE,
    Service,
    Txn,
)


def _cfg(tmp_path: Path) -> Config:
    return Config(
        db_path=tmp_path / "t.db",
        llm_base_url=None,
        llm_api_key=None,
        llm_model=None,
        llm_model_cheap=None,
    )


def _txn(
    i: int,
    day: date,
    cents: int,
    canonical: str,
    category: str = "subscription",
    source: str = "alipay",
) -> Txn:
    return Txn(
        txn_id=f"T{i}",
        source=source,
        date=day,
        amount_cents=cents,
        merchant_raw=f"raw-{canonical}",
        merchant_canonical=canonical,
        category=category,
        memo_masked=f"{canonical}基础版月度订阅" if category == "subscription" else "",
    )


def test_default_audit_with_known_merchant_makes_no_model_request(tmp_path, monkeypatch):
    from dataclasses import replace
    from urllib import request

    cfg = replace(
        _cfg(tmp_path),
        llm_base_url="http://example.invalid",
        llm_api_key="test",
        llm_model="main",
        llm_model_cheap="cheap",
    )
    conn = db.connect(cfg.db_path)
    db.insert_txns(conn, [_txn(1, date(2026, 9, 1), 1000, "OpenAI")])
    monkeypatch.setattr(request, "urlopen", lambda *a, **kw: pytest.fail("意外的模型请求"))
    result = audit.run_audit(conn, cfg)
    assert result.normalize.cached_hits == 1


def test_run_import_idempotent(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    (tmp_path / "a.csv").write_text("synthetic bill", encoding="utf-8")
    txns = [_txn(1, date(2026, 9, 1), 1000, "MockSub")]
    load = lambda p, pw: list(txns)  # noqa: E731
    s1 = pipeline.run_import(conn, [tmp_path / "a.csv"], None, _cfg(tmp_path), load=load)
    assert (s1.inserted, s1.skipped) == (1, 0)
    s2 = pipeline.run_import(conn, [tmp_path / "a.csv"], None, _cfg(tmp_path), load=load)
    assert (s2.inserted, s2.skipped) == (0, 1)  # 红线 §1.6：重复导入 0 新增


def test_run_import_single_file_failure_does_not_abort(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    for name in ("bad.csv", "ok.csv"):
        (tmp_path / name).write_text(name, encoding="utf-8")

    def bad_load(p, pw):
        raise ValueError("坏文件")

    s = pipeline.run_import(
        conn,
        [tmp_path / "bad.csv", tmp_path / "ok.csv"],
        None,
        _cfg(tmp_path),
        load=lambda p, pw: (
            bad_load(p, pw) if p.name == "bad.csv" else [_txn(1, date(2026, 9, 1), 1000, "M")]
        ),
    )
    assert s.inserted == 1
    assert len(s.errors) == 1


def test_import_history_overlap_keeps_distinct_orders(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    first = tmp_path / "first.csv"
    overlap = tmp_path / "overlap.csv"
    first.write_bytes(b"synthetic first bill")
    overlap.write_bytes(b"synthetic overlapping bill")
    a, b, c = [_txn(i, date(2026, 10, 1), 1000, "SameShop") for i in (1, 2, 3)]
    loader = lambda p, pw: [a, b] if p == first else [b, c]  # noqa: E731
    s1 = pipeline.run_import(conn, [first], None, _cfg(tmp_path), load=loader)
    s2 = pipeline.run_import(conn, [first], None, _cfg(tmp_path), load=loader)
    s3 = pipeline.run_import(conn, [overlap], None, _cfg(tmp_path), load=loader)
    assert (s1.inserted, s2.inserted, s2.skipped) == (2, 0, 2)
    assert (s3.inserted, s3.skipped) == (1, 1)
    assert s3.records[0]["status"] == "partial_overlap"
    assert s3.warnings
    assert conn.execute("SELECT COUNT(*), SUM(amount_cents) FROM transactions").fetchone() == (
        3,
        3000,
    )
    history = db.load_import_history(conn)
    assert [r["status"] for r in history] == ["partial_overlap", "duplicate", "success"]
    assert history[1]["content_hash"] == history[2]["content_hash"]
    assert len(history[0]["content_hash"]) == 64
    assert history[0]["source"] == "alipay"
    assert history[0]["date_start"] == history[0]["date_end"] == "2026-10-01"


def test_import_failure_is_safe_and_rolls_back_transactions(tmp_path):
    from dataclasses import replace

    conn = db.connect(tmp_path / "t.db")
    path = tmp_path / "private.csv"
    path.write_bytes(b"synthetic invalid bill")
    txns = [_txn(1, date(2026, 10, 1), 1000, "Shop")]
    txns.append(replace(txns[0], txn_id=" \t "))
    summary = pipeline.run_import(
        conn,
        [path],
        "secret-test-password",
        _cfg(tmp_path),
        load=lambda p, pw: txns,
        display_names=[r"C:\private\safe.csv"],
    )
    assert summary.inserted == 0 and summary.errors
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0
    record = db.load_import_history(conn)[0]
    assert record["status"] == "failed" and record["inserted"] == 0
    assert record["display_name"] == "safe.csv"
    assert str(tmp_path) not in repr(record) and "secret-test-password" not in repr(record)


def test_import_parser_exception_never_exposes_original_details(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    path = tmp_path / "bad.csv"
    path.write_bytes(b"synthetic parser failure")

    def fail(p, pw):
        raise ValueError(f"{p} secret-test-password account=13800138000")

    summary = pipeline.run_import(conn, [path], None, _cfg(tmp_path), load=fail)
    stored = repr(summary.errors) + repr(db.load_import_history(conn))
    assert "secret-test-password" not in stored and "13800138000" not in stored
    assert str(tmp_path) not in stored


def test_import_history_write_failure_rolls_back_insert(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    conn.execute(
        "CREATE TRIGGER reject_import BEFORE INSERT ON import_history "
        "BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        db.record_import(
            conn,
            {
                "imported_at": "2026-10-01T00:00:00+00:00",
                "display_name": "synthetic.csv",
                "content_hash": "a" * 64,
                "source": "alipay",
                "date_start": "2026-10-01",
                "date_end": "2026-10-01",
                "count": 1,
                "inserted": 0,
                "skipped": 0,
                "corrected": 0,
                "status": "success",
                "error": "",
            },
            [_txn(1, date(2026, 10, 1), 1000, "Shop")],
        )
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0


def test_reimport_corrects_only_original_bill_facts(tmp_path):
    from dataclasses import replace

    conn = db.connect(tmp_path / "t.db")
    path = tmp_path / "fixed.csv"
    path.write_bytes(b"synthetic original bill with income direction")
    legacy = _txn(1, date(2026, 10, 1), 1000, "KnownShop", category="other")
    db.insert_txns(conn, [legacy])
    corrected = replace(
        legacy,
        amount_cents=-1000,
        merchant_canonical=None,
        category="transfer",
        direction="收入",
        transaction_type="收款",
        merchant_counterparty="Synthetic Merchant",
        product_raw="Synthetic Goods",
    )
    summary = pipeline.run_import(
        conn, [path], None, _cfg(tmp_path), load=lambda p, pw: [corrected]
    )
    assert (summary.inserted, summary.skipped, summary.corrected) == (0, 1, 1)
    saved = db.load_txns(conn)[0]
    assert saved.amount_cents == -1000 and saved.category == "transfer"
    assert saved.merchant_canonical == "KnownShop" and saved.direction == "收入"
    again = pipeline.run_import(conn, [path], None, _cfg(tmp_path), load=lambda p, pw: [corrected])
    assert (again.inserted, again.skipped, again.corrected) == (0, 1, 0)


def test_original_bill_non_spending_placeholder_corrects_legacy_category(tmp_path):
    from dataclasses import replace

    conn = db.connect(tmp_path / "t.db")
    path = tmp_path / "non-spending.csv"
    path.write_bytes(b"synthetic bill with non-spending placeholder")
    legacy = _txn(1, date(2026, 10, 1), 1000, "Shop", category="other")
    db.insert_txns(conn, [legacy])
    original = replace(legacy, category="transfer", direction="不计收支")
    summary = pipeline.run_import(conn, [path], None, _cfg(tmp_path), load=lambda p, pw: [original])
    assert (summary.inserted, summary.skipped, summary.corrected) == (0, 1, 1)
    assert db.load_txns(conn)[0].category == "transfer"
    assert db.load_txns(conn)[0].direction == "不计收支"


def test_transaction_id_normalization_preserves_significant_characters(tmp_path):
    from dataclasses import replace

    conn = db.connect(tmp_path / "t.db")
    txn = _txn(1, date(2026, 10, 1), 1000, "SameShop")
    assert db.insert_txns(conn, [replace(txn, txn_id="\ufeff\t001 AB\u200b ")]) == (1, 0)
    assert db.insert_txns(conn, [replace(txn, txn_id="001 AB")]) == (0, 1)
    assert db.insert_txns(conn, [replace(txn, txn_id="001AB")]) == (1, 0)
    assert {t.txn_id for t in db.load_txns(conn)} == {"001 AB", "001AB"}
    with pytest.raises(ValueError):
        db.insert_txns(conn, [replace(txn, txn_id="/")])


def test_reimport_recognizes_legacy_whitespace_without_deleting(tmp_path):
    from dataclasses import replace

    conn = db.connect(tmp_path / "t.db")
    txn = _txn(1, date(2026, 10, 1), 1000, "Shop")
    db.insert_txns(conn, [txn])
    with conn:
        conn.execute("UPDATE transactions SET txn_id=' T1\t'")
    assert db.insert_txns(conn, [replace(txn, txn_id="T1")]) == (0, 1)
    assert conn.execute("SELECT txn_id FROM transactions").fetchone()[0] == " T1\t"


TODAY = date(2026, 10, 19)


def _fake_normalize(conn, txns, cfg, *, llm_call=None):
    """identity 归一：canonical 已在 Txn 上，模拟缓存全命中。"""
    return txns


def _fake_build_services(txns, today):
    """按 canonical 聚一台账；断言输入已滤掉 transfer。"""
    assert all(t.category != CATEGORY_TRANSFER for t in txns)
    by_canonical: dict[str, list[Txn]] = {}
    for t in txns:
        by_canonical.setdefault(t.merchant_canonical, []).append(t)
    services = []
    for i, (canonical, group) in enumerate(sorted(by_canonical.items())):
        group.sort(key=lambda t: t.date)
        last = group[-1]
        services.append(
            Service(
                service_id=i + 1,
                name=canonical,
                merchant_canonical=canonical,
                billing_period=PERIOD_MONTHLY,
                amount_cents=last.amount_cents,
                status=STATUS_ACTIVE,
                first_seen=group[0].date,
                last_charged=last.date,
                expected_next=last.date + timedelta(days=30),
                price_history=[(t.date, t.amount_cents) for t in group if t.amount_cents > 0],
            )
        )
    return services


@pytest.fixture
def audit_db(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    sub_txns = [
        # 3 期月付，第 3 期从 2000 涨到 3000（≥5% 且 ≥1 元 → price_hike）
        _txn(1, date(2026, 8, 1), 2000, "MockSub"),
        _txn(2, date(2026, 9, 1), 2000, "MockSub"),
        _txn(3, date(2026, 10, 1), 3000, "MockSub"),
        # 同日同商户同金额重复扣费；末次扣费+30d=10-20，距 TODAY ≤3 → renewal_upcoming
        _txn(4, date(2026, 9, 20), 1500, "MockDup"),
        _txn(5, date(2026, 9, 20), 1500, "MockDup"),
        # 噪声：内部转账，不得进台账
        _txn(6, date(2026, 10, 2), 500, "余额宝", category=CATEGORY_TRANSFER),
    ]
    db.insert_txns(conn, sub_txns)
    return conn


def test_run_audit_pipeline(audit_db, tmp_path):
    result = audit.run_audit(
        audit_db,
        _cfg(tmp_path),
        TODAY,
        normalize_fn=_fake_normalize,
        build_services_fn=_fake_build_services,
    )
    kinds = [e["kind"] for e in result.events]
    assert KIND_PRICE_HIKE in kinds
    assert KIND_DUPLICATE_CHARGE in kinds
    assert KIND_RENEWAL_UPCOMING in kinds  # expected_next=11-01 距 10-19 ≤3? 由真规则判定

    dup = next(e for e in result.events if e["kind"] == KIND_DUPLICATE_CHARGE)
    assert dup["service_id"] is None
    assert set(dup["evidence_txn_ids"]) == {"alipay:T4", "alipay:T5"}
    assert dup["created_at"] == TODAY.isoformat()

    # 台账不含 transfer；落库验证
    canonicals = [s.merchant_canonical for s in result.services]
    assert "余额宝" not in canonicals and "MockSub" in canonicals
    rows = audit_db.execute("SELECT merchant_canonical FROM services").fetchall()
    assert {r[0] for r in rows} == set(canonicals)
    n_events = audit_db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
    assert n_events == len(result.events)


def test_run_audit_events_rewrite_is_full(audit_db, tmp_path):
    audit.run_audit(
        audit_db,
        _cfg(tmp_path),
        TODAY,
        normalize_fn=_fake_normalize,
        build_services_fn=_fake_build_services,
    )
    # 二次 audit：events 全量重写，不累积
    again = audit.run_audit(
        audit_db,
        _cfg(tmp_path),
        TODAY,
        normalize_fn=_fake_normalize,
        build_services_fn=_fake_build_services,
    )
    n = audit_db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
    assert n == len(again.events)


# ---- V2：状态机（决定/迁移/僵尸/闲置质询）----


def _sid(conn, canonical: str) -> int:
    return conn.execute(
        "SELECT service_id FROM services WHERE merchant_canonical = ?", (canonical,)
    ).fetchone()[0]


def _status(conn, canonical: str) -> str:
    return conn.execute(
        "SELECT status FROM services WHERE merchant_canonical = ?", (canonical,)
    ).fetchone()[0]


def _run(conn, tmp_path, today=TODAY):
    return audit.run_audit(conn, _cfg(tmp_path), today, normalize_fn=_fake_normalize)


def test_zombie_flow_cancel_then_charged(audit_db, tmp_path):
    # 等额 3 期 → 台账；落地 cancel 决定后又扣费 → cancelled→zombie + 事件
    db.insert_txns(
        audit_db,
        [
            _txn(11, date(2026, 7, 1), 1500, "Zomb"),
            _txn(12, date(2026, 8, 1), 1500, "Zomb"),
            _txn(13, date(2026, 9, 1), 1500, "Zomb"),
        ],
    )
    _run(audit_db, tmp_path)
    sid = _sid(audit_db, "Zomb")
    session.decide(audit_db, sid, "cancel", executed=True, today=date(2026, 9, 15))
    assert _status(audit_db, "Zomb") == "cancelled"

    db.insert_txns(audit_db, [_txn(14, date(2026, 10, 1), 1500, "Zomb")])
    result = _run(audit_db, tmp_path)
    assert _status(audit_db, "Zomb") == "zombie"
    kinds = [e["kind"] for e in result.events]
    assert KIND_POST_CANCELLATION_CHARGE in kinds
    post = next(e for e in result.events if e["kind"] == KIND_POST_CANCELLATION_CHARGE)
    assert post["evidence_txn_ids"] == ["alipay:T14"]  # 红线 §1.4：证据可回溯
    assert result.transitions and "cancelled→zombie" in result.transitions[0]

    # 迁移事件（origin=session）在二次 audit 重写后仍在，且不重复
    session_events = db.load_events(audit_db, origin="session", service_id=sid)
    assert [e.kind for e in session_events] == [KIND_STATUS_CHANGE, KIND_STATUS_CHANGE]
    again = _run(audit_db, tmp_path)
    assert _status(audit_db, "Zomb") == "zombie"  # 状态保持
    session_events = db.load_events(audit_db, origin="session", service_id=sid)
    assert len(session_events) == 2  # 无新迁移
    assert KIND_POST_CANCELLATION_CHARGE in [e["kind"] for e in again.events]  # 规则事件仍在


def test_post_cancellation_uses_execution_time_not_decision_time(audit_db, tmp_path):
    # 决定（decided_at）与实际执行（executed_at）之间的扣费发生在退订落地前，
    # 属正常续费：不触发 post_cancellation_charge，也不迁移 zombie。
    db.insert_txns(
        audit_db,
        [
            _txn(31, date(2026, 7, 1), 1500, "Late"),
            _txn(32, date(2026, 8, 1), 1500, "Late"),
            _txn(33, date(2026, 9, 1), 1500, "Late"),
        ],
    )
    _run(audit_db, tmp_path)
    sid = _sid(audit_db, "Late")
    dec = session.decide(audit_db, sid, "cancel", today=date(2026, 9, 10))  # open，未执行
    session.execute_decision(audit_db, dec.decision_id, today=date(2026, 9, 25))
    assert _status(audit_db, "Late") == "cancelled"
    assert db.get_decision(audit_db, dec.decision_id).executed_at == date(2026, 9, 25)

    # 09-26 的扣费在执行（09-25）与宽限截止（10-02）之间 → 豁免
    db.insert_txns(audit_db, [_txn(34, date(2026, 9, 26), 1500, "Late")])
    result = _run(audit_db, tmp_path)
    assert _status(audit_db, "Late") == "cancelled"
    assert KIND_POST_CANCELLATION_CHARGE not in [e["kind"] for e in result.events]

    # 10-03（宽限截止后第一天）的扣费 → 触发，基准是执行日 09-25
    db.insert_txns(audit_db, [_txn(35, date(2026, 10, 3), 1500, "Late")])
    result = _run(audit_db, tmp_path)
    assert _status(audit_db, "Late") == "zombie"
    post = next(e for e in result.events if e["kind"] == KIND_POST_CANCELLATION_CHARGE)
    assert post["evidence_txn_ids"] == ["alipay:T35"]
    assert "2026-09-25" in post["detail"]  # 判定基准是执行日而非 decided_at
    trans = db.load_events(audit_db, origin="session", service_id=sid)
    zombie_ev = next(e for e in trans if "zombie" in e.detail)
    assert "alipay:T35" in zombie_ev.evidence_txn_ids  # 迁移事件带证据（红线 §1.4）


def test_v3_db_migrates_executed_at_column(tmp_path):
    # 旧 v3 库（decisions 无 executed_at）打开后自动补列，历史决定仍可读
    p = tmp_path / "old.db"
    conn = sqlite3.connect(p)
    conn.executescript(
        """
        CREATE TABLE services(
          service_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
          merchant_canonical TEXT NOT NULL UNIQUE, billing_period TEXT NOT NULL,
          amount_cents INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'active',
          first_seen TEXT NOT NULL, last_charged TEXT NOT NULL,
          expected_next TEXT, price_history TEXT NOT NULL DEFAULT '[]');
        CREATE TABLE decisions(
          decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
          service_id INTEGER NOT NULL REFERENCES services(service_id),
          action TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
          decided_at TEXT NOT NULL, due_date TEXT,
          status TEXT NOT NULL DEFAULT 'open', followup_result TEXT);
        INSERT INTO services(name, merchant_canonical, billing_period, amount_cents,
          first_seen, last_charged) VALUES('Old', 'Old', 'monthly', 1500,
          '2026-07-01', '2026-09-01');
        INSERT INTO decisions(service_id, action, decided_at, status)
          VALUES(1, 'cancel', '2026-09-10', 'done');
        PRAGMA user_version = 3;
        """
    )
    conn.commit()
    conn.close()

    conn = db.connect(p)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    (dec,) = db.load_decisions(conn)
    assert dec.decided_at == date(2026, 9, 10)
    assert dec.executed_at is None  # 旧数据回退 decided_at 判定，语义不变


def test_cancelled_status_survives_rebuild_without_new_charges(audit_db, tmp_path):
    db.insert_txns(
        audit_db,
        [
            _txn(21, date(2026, 7, 1), 1500, "Gone"),
            _txn(22, date(2026, 8, 1), 1500, "Gone"),
            _txn(23, date(2026, 9, 1), 1500, "Gone"),
        ],
    )
    _run(audit_db, tmp_path)
    session.decide(audit_db, _sid(audit_db, "Gone"), "cancel", executed=True)
    _run(audit_db, tmp_path)
    assert _status(audit_db, "Gone") == "cancelled"  # 不被重建冲回 active


def test_idle_marks_only_then_interrogation(audit_db, tmp_path):
    db.insert_txns(
        audit_db,
        [
            _txn(31, date(2026, 6, 1), 1200, "IdleSvc"),
            _txn(32, date(2026, 7, 1), 1200, "IdleSvc"),
            _txn(33, date(2026, 8, 1), 1200, "IdleSvc"),
            _txn(34, date(2026, 9, 1), 1200, "IdleSvc"),
        ],
    )
    result = _run(audit_db, tmp_path)
    assert KIND_IDLE_SUSPECT in [e["kind"] for e in result.events]
    assert _status(audit_db, "IdleSvc") == "active"  # 仅标记，不改状态

    # 质询确认在用 → keep 决定落地 → audit 不再标记闲置
    session.record_interrogation(audit_db, _sid(audit_db, "IdleSvc"), "keep", today=TODAY)
    result = _run(audit_db, tmp_path)
    sidle = [
        e
        for e in result.events
        if e["kind"] == KIND_IDLE_SUSPECT and e["service_id"] == _sid(audit_db, "IdleSvc")
    ]
    assert sidle == []


def test_record_interrogation_cancel_transitions_idle_suspect(audit_db, tmp_path):
    db.insert_txns(
        audit_db,
        [
            _txn(41, date(2026, 7, 1), 900, "QuitSvc"),
            _txn(42, date(2026, 8, 1), 900, "QuitSvc"),
            _txn(43, date(2026, 9, 1), 900, "QuitSvc"),
        ],
    )
    _run(audit_db, tmp_path)
    sid = _sid(audit_db, "QuitSvc")
    dec = session.record_interrogation(audit_db, sid, "cancel", today=TODAY)
    assert _status(audit_db, "QuitSvc") == "idle_suspect"
    assert dec.action == "cancel" and dec.status == "open"
    assert dec.due_date == TODAY + timedelta(days=3)

    # 落地 → cancelled；「说要退订但没退」到期未办由 today/check 拦截（见 report/e2e 测试）
    session.execute_decision(audit_db, dec.decision_id, today=TODAY)
    assert _status(audit_db, "QuitSvc") == "cancelled"
    done = db.get_decision(audit_db, dec.decision_id)
    assert done.status == "done" and done.followup_result == "已落地"


def test_decide_rejects_bad_input(audit_db, tmp_path):
    db.insert_txns(
        audit_db,
        [
            _txn(51, date(2026, 8, 1), 900, "One"),
            _txn(52, date(2026, 9, 1), 900, "One"),
        ],
    )
    _run(audit_db, tmp_path)
    with pytest.raises(ValueError, match="未知 action"):
        session.decide(audit_db, _sid(audit_db, "One"), "nonsense")
    with pytest.raises(ValueError, match="不存在"):
        session.decide(audit_db, 9999, "keep")
    with pytest.raises(ValueError, match="未知 answer"):
        session.record_interrogation(audit_db, _sid(audit_db, "One"), "maybe")


# (已有 open 的 action, 本次 action, 本次 executed, 期望错误片段, 期望服务状态)
_DECIDE_OPEN_CASES = [
    ("cancel", "cancel", False, None, STATUS_ACTIVE),
    ("cancel", "cancel", True, None, "cancelled"),
    ("keep", "keep", False, None, STATUS_ACTIVE),
    ("keep", "keep", True, None, STATUS_ACTIVE),
    ("cancel", "downgrade", False, "该服务已有待办决定", STATUS_ACTIVE),
    ("investigate", "cancel", True, "该服务已有待办决定", STATUS_ACTIVE),
]


@pytest.mark.parametrize(
    "existing_action,call_action,executed,error,expected_status", _DECIDE_OPEN_CASES
)
def test_decide_reuses_or_rejects_open_decision(
    audit_db, tmp_path, existing_action, call_action, executed, error, expected_status
):
    """同一服务已有 open 决定时：动作一致→复用（executed 则落地），不一致→拒绝。"""
    db.insert_txns(
        audit_db,
        [
            _txn(61, date(2026, 8, 1), 900, "Dup"),
            _txn(62, date(2026, 9, 1), 900, "Dup"),
        ],
    )
    _run(audit_db, tmp_path)
    sid = _sid(audit_db, "Dup")
    first = session.decide(audit_db, sid, existing_action, today=TODAY)
    due = date(2026, 11, 5)
    if error is not None:
        with pytest.raises(ValueError, match=error):
            session.decide(audit_db, sid, call_action, due_date=due, executed=executed, today=TODAY)
        assert _status(audit_db, "Dup") == expected_status
        assert db.get_decision(audit_db, first.decision_id).status == "open"
        return

    again = session.decide(audit_db, sid, call_action, due_date=due, executed=executed, today=TODAY)
    assert again.decision_id == first.decision_id  # 复用，不产生第二条决定
    n = audit_db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
    assert n == 1
    assert again.status == ("done" if executed else "open")
    assert again.due_date == due  # 新调用的期限覆盖旧的
    assert _status(audit_db, "Dup") == expected_status


@pytest.mark.parametrize("action", ["cancel", "keep"])
def test_execute_decision_rejects_dropped(audit_db, tmp_path, action):
    """已放弃的决定不可再落地：不迁移服务、不改状态（issue #1）。"""
    db.insert_txns(
        audit_db,
        [
            _txn(71, date(2026, 8, 1), 900, "Gone2"),
            _txn(72, date(2026, 9, 1), 900, "Gone2"),
        ],
    )
    _run(audit_db, tmp_path)
    sid = _sid(audit_db, "Gone2")
    dec = session.decide(audit_db, sid, action, due_date=date(2026, 11, 5), today=TODAY)
    db.resolve_decision(audit_db, dec.decision_id, "dropped", followup_result="用户放弃")

    with pytest.raises(ValueError, match=f"决定 #{dec.decision_id} 已放弃"):
        session.execute_decision(audit_db, dec.decision_id, today=TODAY)
    assert db.get_decision(audit_db, dec.decision_id).status == "dropped"
    assert _status(audit_db, "Gone2") == STATUS_ACTIVE


def test_repeated_audit_keeps_services_and_ids(audit_db, tmp_path):
    """回归：无决定时二次 audit 曾把整张 services 删光（DELETE 后 UPDATE 命中空集）。"""
    first = _run(audit_db, tmp_path)
    ids1 = {s.name: s.service_id for s in db.load_services(audit_db)}
    second = _run(audit_db, tmp_path)
    ids2 = {s.name: s.service_id for s in db.load_services(audit_db)}
    assert len(ids1) == len(first.services) == len(second.services)
    assert ids1 == ids2  # 服务 id 稳定（decisions/事件靠它回溯）
    # 事件都挂上真实服务（新规则事件不再丢 service_id）
    for e in db.load_events(audit_db):
        assert e.service_id is None or 1 <= e.service_id <= max(ids2.values())
    assert any(e.service_id is not None for e in db.load_events(audit_db))


def test_first_audit_zombie_reports_renewal_like_second_audit(audit_db, tmp_path):
    """周付服务退订后宽限外扣费：首审（cancelled→zombie）与二审规则发现必须一致。

    回归点：续费曾在 post_decision 之前判定，首审时状态还是重建出的 cancelled，
    detect_renewal_upcoming 直接返回 None，同一场景要等二审才出现提醒。
    """
    db.insert_txns(
        audit_db,
        [
            _txn(41, date(2026, 8, 30), 700, "Weekly"),
            _txn(42, date(2026, 9, 6), 700, "Weekly"),
            _txn(43, date(2026, 9, 13), 700, "Weekly"),
        ],
    )
    _run(audit_db, tmp_path, today=date(2026, 9, 14))
    assert (
        audit_db.execute("SELECT billing_period FROM services WHERE name = 'Weekly'").fetchone()[0]
        == "weekly"
    )
    sid = _sid(audit_db, "Weekly")
    session.decide(audit_db, sid, "cancel", executed=True, today=date(2026, 9, 20))

    # 10-25 扣费（宽限 7 天外）；last_charged 推进一期 → 11-01 落在 3 天窗口内
    db.insert_txns(audit_db, [_txn(44, date(2026, 10, 25), 700, "Weekly")])
    first = _run(audit_db, tmp_path, today=date(2026, 10, 29))
    assert _status(audit_db, "Weekly") == "zombie"
    assert first.transitions and "cancelled→zombie" in first.transitions[0]

    def weekly_kinds(result):
        # fixture 里另有 MockSub/MockDup 的事件，这里只比对 Weekly 这一条服务
        name = next(k for k, v in result.service_names.items() if v == "Weekly")
        return sorted({e["kind"] for e in result.events if e["service_id"] == name})

    assert weekly_kinds(first) == [KIND_POST_CANCELLATION_CHARGE, KIND_RENEWAL_UPCOMING]
    renewal = next(
        e for e in first.events if e["kind"] == KIND_RENEWAL_UPCOMING and "Weekly" in e["detail"]
    )
    # 红线 §1.4：日历推断的证据 = 拟合所用的最近三笔扣费
    assert renewal["evidence_txn_ids"] == ["alipay:T42", "alipay:T43", "alipay:T44"]

    second = _run(audit_db, tmp_path, today=date(2026, 10, 29))
    assert weekly_kinds(second) == weekly_kinds(first)  # 首审不欠发现


def test_run_audit_reports_phase_progress(audit_db, tmp_path):
    """progress 回调依次收到各阶段文案；回调抛异常不影响审计结果。"""
    db.insert_txns(
        audit_db,
        [
            _txn(i, date(2026, 9, 1) + timedelta(days=30 * k), 1500, "ChatGPT Plus")
            for i, k in enumerate(range(4))
        ],
    )
    phases: list[str] = []
    result = audit.run_audit(audit_db, _cfg(tmp_path), date(2026, 10, 30), progress=phases.append)
    assert phases == [
        "归一商户（新商户可能调用 LLM，需要几十秒）…",
        "重建台账与续费日历…",
        "落库事件与状态迁移…",
    ]
    assert result.services  # 审计本身照常完成


def test_run_audit_progress_exception_is_swallowed(audit_db, tmp_path):
    def boom(_phase: str) -> None:
        raise RuntimeError("progress sink exploded")

    db.insert_txns(audit_db, [_txn(1, date(2026, 9, 1), 1500, "OpenAI")])
    result = audit.run_audit(audit_db, _cfg(tmp_path), date(2026, 10, 30), progress=boom)
    assert result.services  # 进度观测失败不影响主流程


def test_item_progress_reports_real_normalization_and_service_work(audit_db, tmp_path):
    items = []
    result = audit.run_audit(audit_db, _cfg(tmp_path), TODAY, on_item_progress=items.append)
    normalized = [p for p in items if p["phase"] == "normalize"]
    rules = [p for p in items if p["phase"] == "rules"]
    assert normalized[-1]["completed"] == normalized[-1]["total"]
    assert [p["item"] for p in normalized] == sorted(
        {t.merchant_raw for t in result.txns if t.category != CATEGORY_TRANSFER}
    )
    assert len(rules) == len(result.services)
    assert rules[-1]["completed"] == rules[-1]["total"]


def test_regular_food_and_usage_are_not_subscription_alerts(tmp_path):
    from dataclasses import replace

    conn = db.connect(tmp_path / "ordinary.db")
    txns = [
        replace(
            _txn(i, date(2026, month, 1), 2000 + month * 100, merchant),
            merchant_raw=merchant,
            memo_masked="",
        )
        for merchant in ("瑞幸咖啡", "OpenAI API usage", "未知商户")
        for i, month in enumerate((7, 8, 9), start=1)
    ]
    # 每个商户使用独立交易号；同日第二杯咖啡也不提示重复扣费。
    txns = [replace(t, txn_id=str(i)) for i, t in enumerate(txns)]
    txns.append(replace(txns[0], txn_id="second-coffee"))
    db.insert_txns(conn, txns)
    result = audit.run_audit(conn, _cfg(tmp_path), TODAY)
    assert result.services == [] and result.events == []


def test_executed_cancellation_survives_conservative_reclassification(audit_db, tmp_path):
    _run(audit_db, tmp_path)
    sid = _sid(audit_db, "MockSub")
    session.decide(audit_db, sid, "cancel", executed=True, today=date(2026, 10, 2))
    with audit_db:
        audit_db.execute(
            "UPDATE transactions SET memo_masked='' WHERE merchant_canonical='MockSub'"
        )
    from dataclasses import replace

    late = replace(_txn(99, date(2026, 10, 20), 3000, "MockSub"), memo_masked="")
    db.insert_txns(audit_db, [late])
    result = _run(audit_db, tmp_path, date(2026, 10, 21))
    retained = next(s for s in db.load_services(audit_db) if s.service_id == sid)
    assert retained.expected_next is None and retained.status == STATUS_ZOMBIE
    assert db.load_decisions(audit_db, service_id=sid)[0].status == "done"
    assert any(e["kind"] == KIND_POST_CANCELLATION_CHARGE for e in result.events)
    assert not any(
        e["kind"] in {KIND_PRICE_HIKE, KIND_RENEWAL_UPCOMING, KIND_IDLE_SUSPECT}
        and e["service_id"] == sid
        for e in result.events
    )


def test_audit_knowledge_only_sends_exact_public_raw_aliases(tmp_path, monkeypatch):
    from dataclasses import replace

    from subhunter import knowledge_tools

    conn = db.connect(tmp_path / "knowledge.db")
    txns = [
        replace(_txn(i, date(2026, 9, 1), 2000, "OpenAI"), merchant_raw=raw)
        for i, raw in enumerate(("OpenAI", "ChatGPT Plus", "私人商品", "OpenAI 私人备注"))
    ]
    db.insert_txns(conn, txns)
    monkeypatch.setattr(
        knowledge_tools,
        "public_settings",
        lambda: {
            "builtin_search": True,
            "builtin_pages": False,
            "mcp": {"enabled": False},
        },
    )
    calls = []

    def lookup(name):
        calls.append(name)
        return {
            "name": "OpenAI",
            "profile": {"subscription_model": "API与固定套餐分开"},
            "sources": [{"url": "https://example.org", "fetched_at": "2026-10-31"}],
        }

    monkeypatch.setattr(knowledge_tools, "lookup_merchant", lookup)
    items = []
    result = audit.run_audit(conn, _cfg(tmp_path), TODAY, on_item_progress=items.append)
    assert calls == ["ChatGPT Plus"]  # 两个公共别名同一品牌只查一次
    assert len(result.merchant_knowledge) == 1
    assert result.merchant_knowledge[0]["sources"][0]["fetched_at"] == "2026-10-31"
    assert [p for p in items if p["phase"] == "knowledge"] == [
        {"phase": "knowledge", "completed": 1, "total": 1, "item": "OpenAI"}
    ]


def test_audit_knowledge_disabled_never_calls_lookup(tmp_path, monkeypatch):
    from subhunter import knowledge_tools

    conn = db.connect(tmp_path / "knowledge-off.db")
    db.insert_txns(conn, [_txn(1, TODAY, 2000, "OpenAI")])
    monkeypatch.setattr(
        knowledge_tools,
        "public_settings",
        lambda: {
            "builtin_search": False,
            "builtin_pages": False,
            "mcp": {"enabled": False},
        },
    )

    def forbidden(name):
        raise AssertionError("disabled tools must not be called")

    monkeypatch.setattr(knowledge_tools, "lookup_merchant", forbidden)
    assert audit.run_audit(conn, _cfg(tmp_path), TODAY).merchant_knowledge == []
