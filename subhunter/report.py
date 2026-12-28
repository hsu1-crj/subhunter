"""纯文本报告（AGENTS.md §3：`subhunter audit` 输出，管道友好，无 ANSI 色）。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

from . import db
from .auditor import pipeline
from .auditor.audit import AuditResult
from .config import RENEWAL_SOON_DAYS
from .ledger import is_stale
from .models import (
    ACTION_CANCEL,
    CATEGORY_TRANSFER,
    DECISION_DONE,
    EVENT_ORIGIN_RULE,
    KIND_DUPLICATE_CHARGE,
    KIND_LABELS,
    SEV_HIGH,
    SEV_INFO,
    SEV_WARN,
    STATUS_CANCELLED,
    Service,
    Txn,
    yuan,
)
from .spending import monthly_cents, summarize_spending

_SEVERITY_ORDER = [SEV_HIGH, SEV_WARN, SEV_INFO]
_SEVERITY_LABELS = {SEV_HIGH: "高危", SEV_WARN: "警告", SEV_INFO: "提示"}

_SPARK = "▁▂▃▄▅▆▇█"
TREND_MONTHS = 6


def month_keys(months: int = TREND_MONTHS, today: date | None = None) -> list[str]:
    """近 N 个自然月（含当月）的 YYYY-MM 键，升序。"""
    today = today or date.today()
    # 年月 → 连续月份序号：避免 dateutil，也不会被月末天数坑到
    current = today.year * 12 + today.month - 1
    return [
        f"{index // 12:04d}-{index % 12 + 1:02d}"
        for index in range(current - months + 1, current + 1)
    ]


def monthly_spend(
    txns: list[Txn], months: int = TREND_MONTHS, today: date | None = None
) -> list[tuple[str, int]]:
    """近 N 个月净支出（int 分）；无流水月份补零。

    与台账同一口径：内部资金流转（CATEGORY_TRANSFER）不算消费；退款为负数，
    自然冲减当月支出。月份键始终完整，图表不会因缺月而错位。
    """
    keys = month_keys(months, today)
    totals = dict.fromkeys(keys, 0)
    for t in txns:
        if t.category == CATEGORY_TRANSFER:
            continue
        key = t.date.isoformat()[:7]
        if key in totals:
            totals[key] += t.amount_cents
    return [(key, totals[key]) for key in keys]


def sparkline(values: list[int]) -> str:
    """金额序列 → unicode sparkline（AGENTS.md §7.3）。"""
    if not values:
        return ""
    lo, hi = min(values), max(values)
    if hi == lo:
        return _SPARK[0] * len(values)
    return "".join(_SPARK[(v - lo) * (len(_SPARK) - 1) // (hi - lo)] for v in values)


def _duplicate_excess_cents(events: list[dict], txn_by_key: dict[str, Txn]) -> int:
    """重复扣费造成的超额金额 = Σ 每簇 (n-1) × 单笔。

    规则按「逐对」出事件（三笔同簇 → 3 个 pair），直接对证据求和会
    把正常那笔也计入、且多笔时重复累计；故对证据做连通分量（并查集），
    每个分量是一个重复簇，超额 = 簇内笔数减一 × 单笔金额。
    """
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]  # 路径减半
            x = parent[x]
        return x

    for e in events:
        if e["kind"] != KIND_DUPLICATE_CHARGE:
            continue
        keys = [k for k in e["evidence_txn_ids"] if k in txn_by_key]
        for k in keys:
            find(k)
        for a, b in zip(keys, keys[1:], strict=False):  # 有意短一位：相邻配对
            parent[find(b)] = find(a)

    clusters: dict[str, list[str]] = {}
    for k in parent:
        clusters.setdefault(find(k), []).append(k)

    total = 0
    for members in clusters.values():
        # 同簇金额本应一致（规则保证）；若不一致取最小值，超额只少不多
        amount = min(txn_by_key[k].amount_cents for k in members)
        total += (len(members) - 1) * amount
    return total


def stale_services(services: list[Service], today: date) -> list[Service]:
    """台账已过一期的服务（按最后扣费日升序）。"""
    return sorted((s for s in services if is_stale(s, today)), key=lambda s: s.last_charged)


def stale_hint(services: list[Service], today: date) -> str | None:
    """台账过期提示（check / audit / TUI 共用同一句话）。"""
    stale = stale_services(services, today)
    if not stale:
        return None
    first, last = stale[0], stale[-1]
    return (
        f"⚠ 台账过期：{len(stale)} 项最近扣费早于一个周期"
        f"（如 {first.name} {first.last_charged.isoformat()}），建议重新导出账单"
        f"（last_charged {first.last_charged.isoformat()} ~ {last.last_charged.isoformat()}）"
    )


def render_audit(result: AuditResult, month: str | None = None, today: date | None = None) -> str:
    """按 severity 分组的中文审计报告。

    month=YYYY-MM 只过滤事件（证据落在该月）；KPI 与台账过期提示一律按全量台账，
    否则月报的「潜在月支出」会退化成一两家，属于误导。
    """
    txn_by_key = {t.key: t for t in result.txns}

    def _in_month(keys: list[str]) -> bool:
        if month is None:
            return True
        return any(
            (t := txn_by_key.get(k)) is not None and t.date.isoformat()[:7] == month for k in keys
        )

    events = [e for e in result.events if _in_month(e["evidence_txn_ids"])]

    lines: list[str] = [f"=== 订阅审计报告（{month or '全部'}）==="]
    if not events:
        lines.append("未发现异常。")
    for sev in _SEVERITY_ORDER:
        group = [e for e in events if e["severity"] == sev]
        if not group:
            continue
        lines.append("")
        for e in group:
            label = KIND_LABELS.get(e["kind"], e["kind"])
            # session 落库后回填的真实 service_id → 名称映射；duplicate 类未挂服务时
            # detail 已含商户名，不再显示占位符
            name = result.service_names.get(e.get("service_id"))
            head = f"{label}｜{name}｜" if name else f"{label}｜"
            lines.append(f"- {head}{e['detail']}")
            lines.append(f"  证据: {', '.join(e['evidence_txn_ids']) or '无'}")

    lines.append("")
    # KPI 一律按全量台账算：按月过滤 services 会让「潜在月支出」退化成一两家
    monthly_total = sum(monthly_cents(s) for s in result.services if s.status == "active")
    dup_total = _duplicate_excess_cents(events, txn_by_key)
    lines.append(f"KPI 潜在月支出合计: {yuan(monthly_total)} 元")
    lines.append(f"KPI 检测出的重复扣费金额合计: {yuan(dup_total)} 元")
    # 台账过期 = 续费日历失效，KPI 与「无扣费」结论都可能失真，必须提示
    hint = stale_hint(result.services, today or date.today())
    if hint:
        lines.append(hint)
    if result.txns:
        trend = monthly_spend(result.txns, today=today)
        values = [cents for _, cents in trend]
        lines.append(
            f"近 {len(trend)} 月总支出趋势: {sparkline(values)}"
            f"（{trend[0][0]} ~ {trend[-1][0]}，合计 {yuan(sum(values))} 元）"
        )
        spending = summarize_spending(
            result.txns, month or (today or date.today()).strftime("%Y-%m")
        )
        lines.append(
            f"普通/按量消费（{spending.month}，退款冲减）：{yuan(spending.total_cents)} 元"
        )
        for label, rows in (
            ("消费金额前五", spending.merchants),
            ("消费频率前五", spending.frequency),
            ("消费类别", spending.categories),
        ):
            lines.append(label + "：")
            for row in rows[:5]:
                lines.append(f"  {row.name}：{yuan(row.amount_cents)} 元，付款 {row.purchases} 次")
        if spending.unclassified:
            lines.append(f"商户类型待确认：{spending.unclassified} 笔；未因付款频率推断为订阅。")

    return "\n".join(lines)


def render_audit_from_db(
    conn: sqlite3.Connection, month: str | None = None, today: date | None = None
) -> str:
    """从 SQLite 现读规则事件渲染审计报告（TUI 只读路径，不重跑 audit/LLM）。"""
    services = db.load_services(conn)
    events = [
        {
            "kind": e.kind,
            "service_id": e.service_id,
            "severity": e.severity,
            "evidence_txn_ids": e.evidence_txn_ids,
            "detail": e.detail,
        }
        for e in db.load_events(conn, origin=EVENT_ORIGIN_RULE)
    ]
    result = AuditResult(
        events=events,
        services=services,
        txns=db.load_txns(conn),
        service_names={s.service_id: s.name for s in services if s.service_id is not None},
    )
    return render_audit(result, month=month, today=today)


def render_today(conn: sqlite3.Connection, today: date, days: int = RENEWAL_SOON_DAYS) -> str:
    """≤N 天将扣费清单 + 到期未办决定（AGENTS.md §7.2：`today` <3s）。

    expected_next 早于今天的台账（过期）不列入「将扣费」：没有扣费证据就不预测日期。
    已退订服务同样不列入：日历残留日期不是下一次扣费（与 `rules.detect_renewal_upcoming`
    同一口径，`check`/TUI 复用本函数即自动一致）。zombie 保留——它确实还在扣钱。
    """
    deadline = today + timedelta(days=days)
    charges = conn.execute(
        """SELECT name, expected_next, amount_cents FROM services
           WHERE expected_next IS NOT NULL AND expected_next != ''
             AND status != ?
             AND expected_next >= ? AND expected_next <= ?
           ORDER BY expected_next""",
        (STATUS_CANCELLED, today.isoformat(), deadline.isoformat()),
    ).fetchall()
    due = conn.execute(
        """SELECT d.action, d.due_date, s.name FROM decisions d
           JOIN services s ON s.service_id = d.service_id
           WHERE d.status = 'open' AND d.due_date IS NOT NULL AND d.due_date <= ?
           ORDER BY d.due_date""",
        (today.isoformat(),),
    ).fetchall()
    # 复用同一判定（含已退订豁免），不在 SQL 里重写一遍过期谓词
    stale_count = len(stale_services(db.load_services(conn), today))

    if not charges and not due:
        suffix = f"（⚠ 台账 {stale_count} 项已过期，续费日历可能失效）" if stale_count else ""
        return f"✅ 未来 {days} 天无扣费、无到期决定{suffix}"

    lines: list[str] = []
    if charges:
        lines.append(f"未来 {days} 天将扣费（{len(charges)} 笔）:")
        for name, day, cents in charges:
            lines.append(f"- {day} {name} {yuan(cents)} 元")
    if due:
        lines.append(f"到期未办的决定（{len(due)} 条）:")
        for action, day, name in due:
            lines.append(f"- {day} {name} 待办: {action}")
    return "\n".join(lines)


def render_check(conn: sqlite3.Connection, today: date, days: int = RENEWAL_SOON_DAYS) -> str:
    """提醒总入口（cron/notify-send 用）：today + 僵尸续费 + 台账过期 + 待质询候选。"""
    lines = [f"=== 订阅刺客提醒（{today}） ===", "", render_today(conn, today, days)]
    zombies = [
        r[0]
        for r in conn.execute("SELECT name FROM services WHERE status = 'zombie' ORDER BY name")
    ]
    if zombies:
        lines += ["", f"⚠ 僵尸续费 {len(zombies)} 项（已退订仍扣费，可申诉）："]
        lines += [f"- {n}" for n in zombies]
    hint = stale_hint(db.load_services(conn), today)
    if hint:
        lines += ["", hint]
    idle_candidates = len(pipeline.pending_idle_candidates(conn))
    if idle_candidates:
        lines += ["", f"待质询闲置候选 {idle_candidates} 项（运行 subhunter interrogate）"]
    return "\n".join(lines)


# ---- 月度 KPI：挽回金额 vs LLM 成本（V3 ROI 看板）----


def recovered_cents(conn: sqlite3.Connection, month: str | None = None) -> int:
    """挽回金额 = 该月落定的退订（action=cancel、status=done、decided_at 落在该月）的月支出。

    month=None 时退回全量（文案标明「累计」）。归月口径按需求定义用 decided_at
    （决定记录时间），不是 last_charged（扣费时间）。
    已知取舍：先记录退订、隔月才 resolve 的决定，仍记在记录月。
    """
    done_cancel = {
        d.service_id
        for d in db.load_decisions(conn)
        if d.action == ACTION_CANCEL
        and d.status == DECISION_DONE
        and (month is None or d.decided_at.isoformat()[:7] == month)
    }
    services = db.load_services(conn)
    return sum(monthly_cents(s) for s in services if s.service_id in done_cancel)


@dataclass(frozen=True)
class MonthlyStats:
    """月度 KPI：挽回金额 vs LLM 成本。金额一律 int 分/微元（红线 §1.5）。"""

    month: str | None
    recovered_cents: int
    cost_micros: int
    calls: int
    unpriced_calls: int

    @property
    def cost_cents(self) -> int:
        """成本折算成分（向下取整，仅用于「成本是否接近 0」的判断与展示）。"""
        return self.cost_micros // 10_000

    @property
    def roi_x(self) -> int | None:
        """ROI 倍数（整数倍，向下取整）。

        用微元直接算，不先用 cost_cents 截断——成本只有几厘时，先截断成分
        会把成本降到 0 或 1 分，ROI 被放大几个数量级。
        None = 算不出来：成本为 0、或存在未计价的调用（成本不可信时不给结论）。
        """
        if self.unpriced_calls or self.cost_micros <= 0:
            return None
        return (self.recovered_cents * 10_000) // self.cost_micros


def monthly_stats(conn: sqlite3.Connection, month: str | None = None) -> MonthlyStats:
    """月度统计：挽回金额、LLM 成本、调用数、ROI 倍数。"""
    summary = db.llm_cost_summary(conn, month)
    return MonthlyStats(
        month=month,
        recovered_cents=recovered_cents(conn, month),
        cost_micros=summary["cost_micros"],
        calls=summary["calls"],
        unpriced_calls=summary["unpriced_calls"],
    )
