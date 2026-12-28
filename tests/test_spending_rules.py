"""V5 确定性消费分析引擎与规则测试（table-driven：trigger / negative / boundary）。"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from subhunter.models import (
    BUDGET_SCOPE_CATEGORY,
    BUDGET_SCOPE_TOTAL,
    CATEGORY_TRANSFER,
    GOAL_ACHIEVED,
    GOAL_ACTIVE,
    GOAL_DROPPED,
    GOAL_MISSED,
    SPENDING_CATEGORIES,
    Budget,
    SpendingGoal,
    Txn,
)
from subhunter.spending import (
    SPENDING_CATEGORY_LABELS,
    canonical_spending_category,
    summarize_all_spending,
    summarize_spending,
)
from subhunter.spending_rules import (
    compare_periods,
    detect_spending_anomalies,
    evaluate_budgets,
    evaluate_goals,
)


def _txn(
    tid: str,
    day: date,
    amount: int,
    merchant: str = "合成商户",
    *,
    category: str | None = None,
    source: str = "alipay",
    canonical: str | None = None,
    counterparty: str = "",
    charged_at: datetime | None = None,
) -> Txn:
    return Txn(
        txn_id=tid,
        source=source,
        date=day,
        amount_cents=amount,
        merchant_raw=merchant,
        merchant_canonical=canonical,
        category=category,
        merchant_counterparty=counterparty,
        charged_at=charged_at,
    )


# ---- 1. 分类归一与全量消费汇总 ----


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("food", "food"),
        ("groceries", "groceries"),
        ("shopping", "shopping"),
        ("transport", "transport"),
        ("housing", "housing"),
        ("entertainment", "entertainment"),
        ("health", "health"),
        ("education", "education"),
        ("digital_service", "digital_service"),
        ("other", "other"),
        ("dining", "food"),
        ("ai", "digital_service"),
        ("software", "digital_service"),
        ("cloud", "digital_service"),
        ("media", "entertainment"),
        ("unknown", "other"),
        ("", "other"),
        (None, "other"),
        ("  AI  ", "digital_service"),
        ("unrecognized_code", "other"),
    ],
)
def test_canonical_spending_category(raw: str | None, expected: str):
    assert canonical_spending_category(raw) == expected
    assert set(SPENDING_CATEGORY_LABELS) == set(SPENDING_CATEGORIES)


def test_summarize_all_spending_includes_subscriptions_nets_refunds_and_hides_counterparty():
    txns = [
        _txn("sub1", date(2026, 10, 1), 14000, "ChatGPT Plus", category="ai"),
        _txn("f1", date(2026, 10, 2), 4000, "合成面馆", counterparty="张三个人店"),
        _txn("f2", date(2026, 10, 3), 2000, "合成面馆", counterparty="张三个人店"),
        _txn(
            "r1",
            date(2026, 10, 4),
            -1000,
            "合成面馆",
            category="food",
            counterparty="张三个人店",
        ),
        _txn("u1", date(2026, 10, 5), 1000, "合成神秘店"),
        _txn("tr", date(2026, 10, 6), 50000, "转账", category=CATEGORY_TRANSFER),
        _txn("prev", date(2026, 9, 30), 99999, "九月消费", category="shopping"),
    ]
    # include_all=False（默认）仍排除 ChatGPT Plus，保证旧测试语义
    legacy = summarize_spending(txns, "2026-10")
    assert legacy.total_cents == 6000
    assert summarize_spending(txns, "2026-10", include_all=True).total_cents == 20000

    # summarize_all_spending 纳入全部非转账净消费，且按 today=10/10 计算 10 天日均
    ov = summarize_all_spending(txns, month="2026-10", today=date(2026, 10, 10))
    assert ov.period_label == "2026-10"
    assert (ov.date_from, ov.date_to) == (date(2026, 10, 1), date(2026, 10, 31))
    assert ov.total_cents == 20000
    assert ov.gross_cents == 21000
    assert ov.refund_cents == 1000
    assert ov.purchases == 4
    assert ov.daily_avg_cents == 2000  # 20000 // 10
    assert ov.unclassified == 1  # 合成神秘店 -> other

    # 绝不向 merchants 泄漏 merchant_counterparty
    assert all("张三" not in m.name for m in ov.merchants)

    cats = {c.category: c for c in ov.categories}
    assert cats["digital_service"].amount_cents == 14000
    assert cats["digital_service"].share_bps == 7000  # 14000 / 20000 = 70%
    assert cats["food"].amount_cents == 5000
    assert cats["food"].gross_cents == 6000
    assert cats["food"].refund_cents == 1000
    assert cats["food"].purchases == 2
    assert cats["food"].avg_ticket_cents == 3000  # 6000 // 2
    assert cats["food"].share_bps == 2500
    assert cats["other"].amount_cents == 1000
    assert cats["other"].share_bps == 500


def test_summarize_all_spending_custom_range_and_past_month_elapsed_days():
    txns = [
        _txn("a", date(2026, 10, 10), 6000, "餐饮", category="food"),
        _txn("b", date(2026, 10, 12), 3000, "打车", category="transport"),
        _txn("out", date(2026, 10, 20), 9000, "购物", category="shopping"),
    ]
    ov = summarize_all_spending(
        txns, date_from=date(2026, 10, 10), date_to=date(2026, 10, 12), today=date(2026, 10, 25)
    )
    assert ov.total_cents == 9000
    assert ov.daily_avg_cents == 3000  # 3 days in range, today outside range
    assert ov.purchases == 2

    with pytest.raises(ValueError, match="不能晚于"):
        summarize_all_spending(txns, date_from=date(2026, 10, 12), date_to=date(2026, 10, 10))


# ---- 2. 周期环比对比 ----


@pytest.mark.parametrize(
    ("prev_cents", "cur_cents", "expect_sig", "expect_bps"),
    [
        # 边界：正好 +¥100 且正好 +30%（previous=33333 -> 10000*10000 >= 3000*33333）
        (33333, 43333, True, 3000),
        # 触发：+¥150 且 +50%
        (30000, 45000, True, 5000),
        # 负例：涨幅 ≥30% 但差额 ¥99.99 < ¥100
        (20000, 29999, False, 4999),
        # 负例：差额 ≥¥100 但涨幅 29.99% < 30%（previous=33334 -> 10000*10000 < 3000*33334）
        (33334, 43334, False, 2999),
        # 负例：上期为 0（不计显著上涨，change_bps=None）
        (0, 50000, False, None),
        # 负例：下降
        (40000, 20000, False, -5000),
    ],
)
def test_compare_periods_significant_increase_boundaries(
    prev_cents: int, cur_cents: int, expect_sig: bool, expect_bps: int | None
):
    txns = []
    if prev_cents:
        txns.append(_txn("p", date(2026, 9, 10), prev_cents, "外卖", category="food"))
    if cur_cents:
        txns.append(_txn("c", date(2026, 10, 10), cur_cents, "外卖", category="food"))

    cmp = compare_periods(txns, "2026-10")
    assert (cmp.current_label, cmp.previous_label) == ("2026-10", "2026-09")
    assert cmp.delta_cents == cur_cents - prev_cents
    assert cmp.change_bps == expect_bps
    assert len(cmp.categories) == 1
    assert cmp.categories[0].significant_increase is expect_sig
    assert len(cmp.significant_increases) == (1 if expect_sig else 0)


def test_compare_periods_year_rollover_and_custom_ranges():
    txns = [
        _txn("dec", date(2025, 12, 15), 20000, "超市", category="groceries"),
        _txn("jan", date(2026, 1, 15), 35000, "超市", category="groceries"),
    ]
    cmp = compare_periods(txns, "2026-01")
    assert cmp.previous_label == "2025-12"
    assert cmp.delta_cents == 15000
    assert len(cmp.significant_increases) == 1

    r_cmp = compare_periods(
        txns,
        current_range=(date(2026, 1, 1), date(2026, 1, 31)),
        previous_range=(date(2025, 12, 1), date(2025, 12, 31)),
    )
    assert r_cmp.current_total_cents == 35000
    assert r_cmp.previous_total_cents == 20000


# ---- 3. 预算进度评估 ----


@pytest.mark.parametrize(
    ("limit_cents", "spent_cents", "today", "expected_status"),
    [
        # over_budget：超出 1 分即超支
        (100000, 100001, date(2026, 10, 15), "over_budget"),
        # 边界：正好用完预算（remaining=0，15/31=4838 bps <= 5000，usage=10000 -> pace_warning）
        (100000, 100000, date(2026, 10, 15), "pace_warning"),
        # pace_warning 条件 1：时间过半前（elapsed_bps <= 5000）消耗正好 75%
        (100000, 75000, date(2026, 10, 15), "pace_warning"),
        # 边界：15/31=4838 bps，usage=7499 >= 4838+2000 且 >= 6000 -> 触发条件 2
        (100000, 74990, date(2026, 10, 15), "pace_warning"),
        # 边界负例：15/31=4838 bps，usage=6837 < 4838+2000 -> ok
        (100000, 68370, date(2026, 10, 15), "ok"),
        # pace_warning 条件 2：下旬（20/31=6451 bps），usage=8500 >= 8451 -> pace_warning
        (100000, 85000, date(2026, 10, 20), "pace_warning"),
        # 负例：月初（5/31=1612 bps），usage=5999 < 6000（尽管超前 >2000 bps，但未达 60%）-> ok
        (100000, 59990, date(2026, 10, 5), "ok"),
        # 月末已结束且未超支 -> ok
        (100000, 99000, date(2026, 11, 2), "ok"),
    ],
)
def test_evaluate_budgets_statuses(
    limit_cents: int, spent_cents: int, today: date, expected_status: str
):
    txns = [_txn("t1", date(2026, 10, 2), spent_cents, "美团", category="food")]
    budgets = [Budget(1, BUDGET_SCOPE_CATEGORY, "food", "2026-10", limit_cents)]
    (ev,) = evaluate_budgets(txns, budgets, "2026-10", today=today)
    assert ev.status == expected_status
    assert ev.evidence_txn_ids == ("alipay:t1",)


def test_evaluate_budgets_month_override_and_daily_allowance():
    txns = [
        _txn("f1", date(2026, 10, 5), 30000, "外卖", category="food"),
        _txn("s1", date(2026, 10, 6), 20000, "网购", category="shopping"),
        _txn("tr", date(2026, 10, 7), 90000, "转账", category=CATEGORY_TRANSFER),
    ]
    budgets = [
        Budget(1, BUDGET_SCOPE_TOTAL, "", "", 100000),  # 默认模板
        Budget(2, BUDGET_SCOPE_TOTAL, "", "2026-10", 150000),  # 指定月覆盖
        Budget(3, BUDGET_SCOPE_CATEGORY, "food", "", 50000),  # 仅默认模板
        Budget(4, BUDGET_SCOPE_CATEGORY, "shopping", "2026-09", 10000),  # 其他月份忽略
    ]
    evals = evaluate_budgets(txns, budgets, "2026-10", today=date(2026, 10, 21))
    assert [(e.scope_type, e.scope_key, e.limit_cents) for e in evals] == [
        ("total", "", 150000),
        ("category", "food", 50000),
    ]
    total_ev, food_ev = evals
    assert total_ev.spent_cents == 50000
    assert total_ev.remaining_cents == 100000
    assert (total_ev.elapsed_days, total_ev.total_days, total_ev.days_remaining) == (21, 31, 10)
    assert total_ev.daily_allowance_cents == 10000  # 100000 // 10
    assert food_ev.budget_id == 3 and food_ev.month == "2026-10"
    assert food_ev.daily_allowance_cents == 2000  # 20000 // 10

    # 最后一天（days_remaining=0）不除零
    (last_day_ev,) = evaluate_budgets(txns, [budgets[2]], "2026-10", today=date(2026, 10, 31))
    assert last_day_ev.days_remaining == 0
    assert last_day_ev.daily_allowance_cents == 20000


# ---- 4. 三类消费异常检测 ----


@pytest.mark.parametrize(
    ("baseline", "candidate", "should_trigger"),
    [
        # 触发：中位数 10000，候选正好 3× = 30000 且 ≥ 20000
        ([10000, 10000, 10000], 30000, True),
        # 边界负例：中位数 10000，候选 29999 < 3×
        ([10000, 10000, 10000], 29999, False),
        # 边界触发：中位数 5000，候选正好 ¥200 (20000)
        ([5000, 5000, 5000], 20000, True),
        # 边界负例：中位数 5000，候选 ¥199.99 (19999 < 20000)
        ([5000, 5000, 5000], 19999, False),
        # 历史不足 2 笔不报离群
        ([5000], 50000, False),
    ],
)
def test_detect_large_outlier(baseline: list[int], candidate: int, should_trigger: bool):
    txns = [
        _txn(f"h{i}", date(2026, 9, i + 1), amt, f"历史餐馆{i}", category="food")
        for i, amt in enumerate(baseline)
    ]
    txns.append(_txn("big", date(2026, 10, 5), candidate, "高端聚餐", category="food"))
    # transfer 不应干扰历史或触发离群
    txns.append(_txn("tr", date(2026, 10, 6), 500000, "转账", category=CATEGORY_TRANSFER))

    found = [
        a for a in detect_spending_anomalies(txns, month="2026-10") if a.kind == "large_outlier"
    ]
    assert bool(found) is should_trigger
    if should_trigger:
        assert found[0].evidence_txn_ids == ("alipay:big",)
        assert found[0].amount_cents == candidate


@pytest.mark.parametrize(
    ("count", "each_cents", "refund_cents", "should_trigger"),
    [
        # 边界触发：8 笔 × ¥20 = ¥160 ≥ ¥150
        (8, 2000, 0, True),
        # 边界触发：8 笔，合计正好 ¥150 (15000)
        (8, 1875, 0, True),
        # 负例：7 笔（不足 8 笔），尽管总额 ¥210
        (7, 3000, 0, False),
        # 负例：8 笔 × ¥18 = ¥144 < ¥150
        (8, 1800, 0, False),
        # 负例：8 笔 × ¥20 = ¥160，但退款 ¥20 → 净额 ¥140 < ¥150
        (8, 2000, 2000, False),
    ],
)
def test_detect_frequent_small(
    count: int, each_cents: int, refund_cents: int, should_trigger: bool
):
    txns = [
        _txn(f"c{i}", date(2026, 10, i + 1), each_cents, "合成咖啡", category="food")
        for i in range(count)
    ]
    if refund_cents:
        txns.append(_txn("ref", date(2026, 10, 20), -refund_cents, "合成咖啡", category="food"))

    found = [
        a for a in detect_spending_anomalies(txns, month="2026-10") if a.kind == "frequent_small"
    ]
    assert bool(found) is should_trigger
    if should_trigger:
        assert found[0].merchant == "合成咖啡"
        assert len(found[0].evidence_txn_ids) == count


@pytest.mark.parametrize(
    ("t1", "t2", "refund_at", "should_trigger"),
    [
        # 精确时间 24h 内（跨午夜），无退款 → 触发
        (datetime(2026, 10, 1, 23, 0), datetime(2026, 10, 2, 23, 0), None, True),
        # 精确时间 24h01m → 不触发
        (datetime(2026, 10, 1, 23, 0), datetime(2026, 10, 2, 23, 1), None, False),
        # 72h 内（精确边界 72h）有匹配退款 → 豁免
        (
            datetime(2026, 10, 1, 10, 0),
            datetime(2026, 10, 1, 10, 5),
            datetime(2026, 10, 4, 10, 5),
            False,
        ),
        # 退款超过 72h（72h01m）→ 不豁免，仍触发
        (
            datetime(2026, 10, 1, 10, 0),
            datetime(2026, 10, 1, 10, 5),
            datetime(2026, 10, 4, 10, 6),
            True,
        ),
    ],
)
def test_detect_duplicate_charge_charged_at_and_72h_refund(
    t1: datetime, t2: datetime, refund_at: datetime | None, should_trigger: bool
):
    txns = [
        _txn("d1", t1.date(), 6800, "合成影院", category="entertainment", charged_at=t1),
        _txn("d2", t2.date(), 6800, "合成影院", category="entertainment", charged_at=t2),
    ]
    if refund_at is not None:
        txns.append(
            _txn(
                "r1",
                refund_at.date(),
                -6800,
                "合成影院",
                category="entertainment",
                charged_at=refund_at,
            )
        )
    found = [
        a for a in detect_spending_anomalies(txns, month="2026-10") if a.kind == "duplicate_charge"
    ]
    assert bool(found) is should_trigger
    if should_trigger:
        assert found[0].evidence_txn_ids == ("alipay:d1", "alipay:d2")
        assert found[0].severity == "high"


def test_detect_duplicate_charge_date_fallback_and_refund_mismatch():
    # 无 charged_at：日期差 1 天触发，日期差 2 天不触发
    txns_hit = [
        _txn("a", date(2026, 10, 10), 4500, "合成健身", category="health"),
        _txn("b", date(2026, 10, 11), 4500, "合成健身", category="health"),
        # 金额不匹配的退款不能豁免
        _txn("r_wrong", date(2026, 10, 11), -4400, "合成健身", category="health"),
    ]
    dups = [
        a
        for a in detect_spending_anomalies(txns_hit, month="2026-10")
        if a.kind == "duplicate_charge"
    ]
    assert len(dups) == 1

    # 日期差 2 天 → 不触发
    txns_miss = [
        _txn("a", date(2026, 10, 10), 4500, "合成健身", category="health"),
        _txn("b", date(2026, 10, 12), 4500, "合成健身", category="health"),
    ]
    assert not [
        a
        for a in detect_spending_anomalies(txns_miss, month="2026-10")
        if a.kind == "duplicate_charge"
    ]

    # 3 天内匹配退款 → 豁免
    txns_exempt = [
        _txn("a", date(2026, 10, 10), 4500, "合成健身", category="health"),
        _txn("b", date(2026, 10, 11), 4500, "合成健身", category="health"),
        _txn("r_ok", date(2026, 10, 14), -4500, "合成健身", category="health"),
    ]
    assert not [
        a
        for a in detect_spending_anomalies(txns_exempt, month="2026-10")
        if a.kind == "duplicate_charge"
    ]


# ---- 5. 消费目标评估 ----


@pytest.mark.parametrize(
    ("category", "target", "stored", "today", "expected_computed", "expected_delta"),
    [
        # 月中未超标 -> active
        ("food", 80000, GOAL_ACTIVE, date(2026, 10, 20), GOAL_ACTIVE, -20000),
        # 月末结束后未超标 -> achieved
        ("food", 80000, GOAL_ACTIVE, date(2026, 11, 1), GOAL_ACHIEVED, -20000),
        # 正好压线达成（delta=0）-> achieved
        ("food", 60000, GOAL_ACTIVE, date(2026, 11, 1), GOAL_ACHIEVED, 0),
        # 月中即已超标 -> missed
        ("food", 50000, GOAL_ACTIVE, date(2026, 10, 20), GOAL_MISSED, 10000),
        # 总支出目标（category=""）超标 -> missed
        ("", 80000, GOAL_ACTIVE, date(2026, 10, 20), GOAL_MISSED, 10000),
        # 已放弃目标保持 dropped
        ("food", 10000, GOAL_DROPPED, date(2026, 10, 20), GOAL_DROPPED, 50000),
    ],
)
def test_evaluate_goals(
    category: str,
    target: int,
    stored: str,
    today: date,
    expected_computed: str,
    expected_delta: int,
):
    txns = [
        _txn("f1", date(2026, 10, 5), 60000, "外卖", category="food"),
        _txn("s1", date(2026, 10, 6), 30000, "购物", category="shopping"),
        _txn("tr", date(2026, 10, 7), 90000, "转账", category=CATEGORY_TRANSFER),
    ]
    goal = SpendingGoal(
        goal_id=1,
        month="2026-10",
        category=category,
        title="控制消费",
        target_cents=target,
        status=stored,
    )
    (ev,) = evaluate_goals(txns, [goal], today=today)
    assert ev.stored_status == stored
    assert ev.computed_status == expected_computed
    assert ev.delta_cents == expected_delta
    if category == "food":
        assert ev.evidence_txn_ids == ("alipay:f1",)
    else:
        assert ev.evidence_txn_ids == ("alipay:f1", "alipay:s1")
