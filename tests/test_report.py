"""报告 KPI 数值回归（重复扣费超额 = 每簇 (n-1)×单笔，不得把正常笔计入）。"""

from __future__ import annotations

from datetime import date

from subhunter import db
from subhunter.auditor.audit import AuditResult
from subhunter.models import (
    CATEGORY_TRANSFER,
    KIND_DUPLICATE_CHARGE,
    SEV_HIGH,
    Service,
    Txn,
)
from subhunter.report import (
    month_keys,
    monthly_spend,
    render_audit,
    render_audit_from_db,
    render_check,
    render_today,
    sparkline,
)


def _txn(
    key: str, d: date, cents: int, merchant: str = "某订阅", category: str | None = None
) -> Txn:
    source, txn_id = key.split(":", 1)
    return Txn(
        txn_id=txn_id,
        source=source,
        date=d,
        amount_cents=cents,
        merchant_raw=merchant,
        merchant_canonical=merchant,
        category=category,
    )


def _dup_event(keys: list[str]) -> dict:
    return {
        "kind": KIND_DUPLICATE_CHARGE,
        "service_id": None,
        "severity": SEV_HIGH,
        "evidence_txn_ids": keys,
        "detail": "x",
        "created_at": "2026-10-19",
    }


def _render(txns: list[Txn], events: list[dict]) -> str:
    result = AuditResult(txns=txns, events=events)
    return render_audit(result)


def test_kpi_two_disjoint_pairs_counts_excess_only() -> None:
    """两对独立重复（248×2、30×2）→ 超额 248+30=278，而非 556。"""
    d = date(2026, 9, 10)
    txns = [
        _txn("alipay:A1", d, 24800),
        _txn("alipay:A2", d, 24800),
        _txn("wechat:W1", date(2026, 7, 20), 3000),
        _txn("wechat:W2", date(2026, 7, 20), 3000),
    ]
    events = [_dup_event(["alipay:A1", "alipay:A2"]), _dup_event(["wechat:W1", "wechat:W2"])]
    text = _render(txns, events)
    kpi = next(line for line in text.splitlines() if "重复扣费金额合计" in line)
    assert "278.00 元" in kpi and "556.00" not in kpi


def test_kpi_three_charge_cluster_counts_n_minus_1() -> None:
    """三笔同簇（规则会出 3 个 pair 事件）→ 超额 (3-1)×99=198，逐对累加会得 594。"""
    d = date(2026, 8, 1)
    txns = [_txn(f"alipay:T{i}", d, 9900) for i in range(3)]
    events = [
        _dup_event(["alipay:T0", "alipay:T1"]),
        _dup_event(["alipay:T0", "alipay:T2"]),
        _dup_event(["alipay:T1", "alipay:T2"]),
    ]
    assert "198.00 元" in _render(txns, events)
    assert "594.00" not in _render(txns, events)


def test_kpi_shared_txn_across_events_not_double_counted() -> None:
    """共享 txn 的两个事件只算一个簇：2 笔 → 超额 1×50=50。"""
    d = date(2026, 6, 1)
    txns = [_txn("alipay:S0", d, 5000), _txn("alipay:S1", d, 5000)]
    events = [_dup_event(["alipay:S0", "alipay:S1"]), _dup_event(["alipay:S0", "alipay:S1"])]
    assert "50.00 元" in _render(txns, events)


# ---- 台账过期（P0-1）：过期不列入「将扣费」，check/audit 如实报过期 ----


def _seed_service(conn, *, last: date, next_day: date, name: str = "Cursor") -> None:
    conn.execute(
        """INSERT INTO services
           (name, merchant_canonical, billing_period, amount_cents, status,
            first_seen, last_charged, expected_next)
           VALUES (?,?,?,?,?,?,?,?)""",
        (
            name,
            name,
            "monthly",
            2000,
            "active",
            last.isoformat(),
            last.isoformat(),
            next_day.isoformat(),
        ),
    )
    conn.commit()


def test_render_today_excludes_stale_service(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    _seed_service(conn, last=date(2026, 1, 31), next_day=date(2026, 2, 28))
    text = render_today(conn, date(2026, 10, 21))
    assert "Cursor" not in text
    assert "台账" in text and "过期" in text  # 空窗口也要说清为什么空


def test_render_today_includes_future_service(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    _seed_service(conn, last=date(2026, 10, 20), next_day=date(2026, 11, 20))
    text = render_today(conn, date(2026, 10, 21))
    assert "未来 3 天无扣费" in text and "过期" not in text


def test_render_check_reports_stale_ledger(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    _seed_service(conn, last=date(2026, 1, 31), next_day=date(2026, 2, 28), name="Cursor")
    _seed_service(conn, last=date(2026, 2, 15), next_day=date(2026, 3, 15), name="Claude")
    text = render_check(conn, date(2026, 10, 21))
    assert "台账过期：2 项" in text
    assert "Cursor 2026-01-31" in text  # 最早一例
    assert "2026-01-31 ~ 2026-02-15" in text  # 最早 ~ 最新 last_charged


def test_render_audit_reports_stale_ledger():
    stale = Service(
        name="Cursor",
        merchant_canonical="Cursor",
        billing_period="monthly",
        amount_cents=2000,
        first_seen=date(2026, 1, 1),
        last_charged=date(2026, 1, 31),
        expected_next=date(2026, 2, 28),
    )
    result = AuditResult(services=[stale])
    text = render_audit(result, today=date(2026, 10, 21))
    assert "台账过期：1 项" in text and "重新导出账单" in text


# ---- P1-1：month 过滤只作用于事件，KPI 仍按全量台账（否则月报数字退化）----


def test_render_audit_month_keeps_full_kpi():
    def _svc(name: str, last: date, cents: int) -> Service:
        return Service(
            name=name,
            merchant_canonical=name,
            billing_period="monthly",
            amount_cents=cents,
            first_seen=last,
            last_charged=last,
            expected_next=None,
        )

    result = AuditResult(
        services=[
            _svc("九月", date(2026, 9, 1), 1200),
            _svc("十月", date(2026, 10, 1), 3000),
        ]
    )
    text = render_audit(result, month="2026-09", today=date(2026, 10, 21))
    assert "KPI 潜在月支出合计: 42.00 元" in text  # 12 + 30，不因月份过滤退化


def test_stale_hint_ignores_cancelled(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    _seed_service(conn, last=date(2026, 1, 31), next_day=date(2026, 2, 28), name="Cursor")
    _seed_service(conn, last=date(2026, 6, 1), next_day=date(2026, 7, 1), name="已退")
    with conn:
        conn.execute("UPDATE services SET status = 'cancelled' WHERE name = '已退'")
    text = render_check(conn, date(2026, 10, 21))
    assert "台账过期：1 项" in text and "已退" not in text


def test_render_today_excludes_cancelled_service(tmp_path):
    """已退订服务日历里残留的日期不是下一次扣费：today/check/TUI 都不许把它列出来。"""
    conn = db.connect(tmp_path / "t.db")
    _seed_service(conn, last=date(2026, 9, 29), next_day=date(2026, 10, 29), name="已退")
    with conn:
        conn.execute("UPDATE services SET status = 'cancelled'")
    text = render_today(conn, date(2026, 10, 27))
    assert "已退" not in text
    assert "未来 3 天无扣费" in text
    assert "已退" not in render_check(conn, date(2026, 10, 27))


def test_render_today_keeps_zombie_and_active_charges(tmp_path):
    """口径是「只排除已退订」：僵尸仍在扣钱，active 正常；两者都保留。"""
    conn = db.connect(tmp_path / "t.db")
    _seed_service(conn, last=date(2026, 9, 29), next_day=date(2026, 10, 29), name="Claude")
    _seed_service(conn, last=date(2026, 9, 29), next_day=date(2026, 10, 29), name="僵尸")
    _seed_service(conn, last=date(2026, 9, 29), next_day=date(2026, 10, 29), name="已退")
    with conn:
        conn.execute("UPDATE services SET status = 'zombie' WHERE name = '僵尸'")
        conn.execute("UPDATE services SET status = 'cancelled' WHERE name = '已退'")
    text = render_today(conn, date(2026, 10, 27))
    assert "2026-10-29 Claude" in text and "2026-10-29 僵尸" in text
    assert "已退" not in text and "2 笔" in text


# ---- P2-7：近 6 月消费趋势（报告 sparkline + Web SVG 共用聚合）----


def test_month_keys_cross_year_and_fill() -> None:
    assert month_keys(6, date(2026, 1, 15)) == [
        "2025-08",
        "2025-09",
        "2025-10",
        "2025-11",
        "2025-12",
        "2026-01",
    ]
    assert len(month_keys(6, date(2026, 10, 29))) == 6


def test_monthly_spend_fills_zero_and_skips_transfer() -> None:
    today = date(2026, 10, 29)
    txns = [
        _txn("alipay:A1", date(2026, 5, 3), 1000),
        _txn("alipay:A2", date(2026, 7, 3), 2500),
        _txn("alipay:A3", date(2026, 7, 4), -500),  # 退款冲减当月
        _txn("alipay:A4", date(2026, 8, 1), 9999, category=CATEGORY_TRANSFER),
        _txn("alipay:A5", date(2026, 4, 1), 7777),  # 窗口外
    ]
    assert monthly_spend(txns, today=today) == [
        ("2026-05", 1000),
        ("2026-06", 0),
        ("2026-07", 2000),
        ("2026-08", 0),
        ("2026-09", 0),
        ("2026-10", 0),
    ]


def test_render_audit_ends_with_spend_sparkline() -> None:
    today = date(2026, 10, 29)
    txns = [
        _txn("alipay:B1", date(2026, 5, 1), 1000),
        _txn("alipay:B2", date(2026, 6, 1), 3000),
        _txn("alipay:B3", date(2026, 7, 1), 2000),
    ]
    text = render_audit(AuditResult(txns=txns), today=today)
    line = next(line for line in text.splitlines() if line.startswith("近 6 月总支出趋势"))
    assert line.endswith("（2026-05 ~ 2026-10，合计 60.00 元）")
    assert len(line.split(": ")[1].split("（")[0]) == 6
    assert line.split(": ")[1][0] == "▃"  # 1000/3000 → 第 3 档


def test_render_audit_from_db_reads_events_and_trend(tmp_path) -> None:
    conn = db.connect(tmp_path / "t.db")
    db.insert_txns(
        conn,
        [_txn("alipay:C1", date(2026, 10, 1), 1234, merchant="Cursor")],
    )
    with conn:
        conn.execute(
            """INSERT INTO services
               (name, merchant_canonical, billing_period, amount_cents, status,
                first_seen, last_charged, expected_next, price_history)
               VALUES ('Cursor','Cursor','monthly',1234,'active',
                       '2026-10-01','2026-10-01',NULL,'[]')"""
        )
        conn.execute(
            """INSERT INTO audit_events
               (kind, service_id, severity, evidence_txn_ids, detail, created_at, origin)
               VALUES ('price_hike', 1, 'warn', '["alipay:C1"]',
                       'Cursor 涨价', '2026-10-01', 'rule')"""
        )
    text = render_audit_from_db(conn, today=date(2026, 10, 29))
    conn.close()
    assert "Cursor 涨价" in text and "alipay:C1" in text
    assert "近 6 月总支出趋势" in text and "12.34 元" in text


def test_sparkline_shared_contract() -> None:
    assert sparkline([]) == ""
    assert sparkline([5, 5, 5]) == "▁▁▁"
    assert sparkline([100, 200, 400])[-1] == "█"


def test_retained_unknown_service_does_not_inflate_subscription_kpi():
    from subhunter.models import Service
    from subhunter.spending import monthly_cents

    historical = Service(
        name="合成普通商户",
        merchant_canonical="合成普通商户",
        billing_period="unknown",
        amount_cents=500000,
        first_seen=date(2026, 6, 1),
        last_charged=date(2026, 10, 1),
    )
    result = AuditResult(services=[historical])
    assert monthly_cents(historical) == 0
    assert "KPI 潜在月支出合计: 0.00 元" in render_audit(result)
