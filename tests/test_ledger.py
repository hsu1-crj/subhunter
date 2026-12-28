"""ledger.py 表驱动测试：周期拟合 trigger/negative/boundary、服务构建。100% 合成数据。"""

from __future__ import annotations

from datetime import date

import pytest

from subhunter.ledger import add_months, build_services, fit_period, is_stale
from subhunter.models import (
    CATEGORY_TRANSFER,
    PERIOD_ANNUAL,
    PERIOD_MONTHLY,
    PERIOD_QUARTERLY,
    PERIOD_WEEKLY,
    STATUS_ACTIVE,
    Service,
    Txn,
)

TODAY = date(2026, 10, 19)


def d(s: str) -> date:
    return date.fromisoformat(s)


def txn(
    txn_id: str,
    day: str,
    amount: int,
    merchant: str = "合成流媒体",
    category: str | None = None,
    memo: str = "合成流媒体基础版月度订阅",
) -> Txn:
    return Txn(
        txn_id=txn_id,
        source="alipay",
        date=d(day),
        amount_cents=amount,
        merchant_raw=merchant,
        merchant_canonical=merchant,
        category=category,
        memo_masked=memo,
    )


# ---- fit_period ----


@pytest.mark.parametrize(
    ("days_apart", "amounts", "expected_period"),
    [
        ([7, 7, 7], [2500] * 4, PERIOD_WEEKLY),  # trigger：稳定周付
        ([7, 8, 7], [2500] * 4, PERIOD_WEEKLY),  # 中位 7，容差内
        ([31, 30, 31], [1500] * 4, PERIOD_MONTHLY),  # 中位 31 ∈ 30.44±20%
        ([28, 29, 30], [1500] * 4, PERIOD_MONTHLY),  # 中位 29
        ([90, 92, 91], [9900] * 4, PERIOD_QUARTERLY),
        ([365, 366], [29900] * 3, PERIOD_ANNUAL),
        ([50, 51, 49], [100] * 4, None),  # negative：不匹配任何周期
        ([14, 14, 14], [100] * 4, None),  # negative：14 天是 weekly 的 2 倍，不在 ±20%
    ],
)
def test_fit_period_table(days_apart, amounts, expected_period):
    start = d("2026-01-01")
    dates = []
    offset = 0
    for gap in [0, *days_apart]:
        offset += gap
        dates.append(date.fromordinal(start.toordinal() + offset))
    result = fit_period(dates, amounts)
    if expected_period is None:
        assert result is None
    else:
        assert result is not None
        assert result[0] == expected_period
        assert 0.0 <= result[1] <= 1.0


def test_fit_period_single_txn_no_interval():
    assert fit_period([d("2026-01-01")], [100]) is None
    assert fit_period([], []) is None


def test_fit_period_boundary_tolerance_edges():
    base = d("2026-01-01")
    # monthly 30.44：±20% → [24.35, 36.53]。中位 25 恰在界内；中位 24 恰在界外
    assert fit_period([base, date(2026, 1, 26), date(2026, 2, 21)], [1000] * 3)[0] == PERIOD_MONTHLY
    assert fit_period([base, date(2026, 1, 24), date(2026, 2, 18)], [1000] * 3) is None


def test_fit_period_confidence_penalizes_unstable_amount():
    base = d("2026-01-01")
    dates = [base, date(2026, 2, 1), date(2026, 3, 1), date(2026, 4, 1)]
    stable = fit_period(dates, [2000] * 4)
    unstable = fit_period(dates, [2000, 2000, 6000, 2000])
    assert stable is not None and unstable is not None
    assert unstable[1] < stable[1]  # 罚不稳定金额


def test_fit_period_confidence_rewards_more_occurrences():
    base = d("2026-01-01")
    few = fit_period([base, date(2026, 2, 1), date(2026, 3, 1)], [2000] * 3)
    many = fit_period(
        [base, date(2026, 2, 1), date(2026, 3, 1), date(2026, 4, 1), date(2026, 5, 1)],
        [2000] * 5,
    )
    assert few is not None and many is not None
    assert many[1] > few[1]  # 奖多次出现


# ---- add_months（月末手写推进）----


@pytest.mark.parametrize(
    ("start", "months", "expected"),
    [
        (d("2026-01-31"), 1, d("2026-02-28")),  # boundary：1-31 → 次月缺日取月末
        (d("2024-01-31"), 1, d("2024-02-29")),  # 闰年
        (d("2026-01-15"), 12, d("2027-01-15")),
        (d("2026-08-31"), 6, d("2027-02-28")),
        (d("2026-10-19"), 0, d("2026-10-19")),
    ],
)
def test_add_months_table(start, months, expected):
    assert add_months(start, months) == expected


# ---- build_services ----


def test_build_services_monthly_subscription():
    txns = [
        txn("t1", "2026-06-15", 1500),
        txn("t2", "2026-07-15", 1500),
        txn("t3", "2026-08-15", 1500),
        txn("t4", "2026-09-15", 1500),
    ]
    services = build_services(txns, TODAY)
    assert len(services) == 1
    s = services[0]
    assert s.name == "合成流媒体"
    assert s.billing_period == PERIOD_MONTHLY
    assert s.amount_cents == 1500  # 中位数
    assert s.status == STATUS_ACTIVE
    assert s.first_seen == d("2026-06-15")
    assert s.last_charged == d("2026-09-15")
    assert s.expected_next == d("2026-10-15")  # 日历推进而非 +30 天
    assert s.price_history == [
        (d("2026-06-15"), 1500),
        (d("2026-07-15"), 1500),
        (d("2026-08-15"), 1500),
        (d("2026-09-15"), 1500),
    ]


def test_build_services_excludes_transfer_category():
    txns = [
        txn("t1", "2026-06-15", 1500),
        txn("t2", "2026-07-15", 1500),
        txn("t3", "2026-07-16", 1500, category=CATEGORY_TRANSFER),
    ]
    services = build_services(txns, TODAY)
    assert len(services) == 1
    assert len(services[0].price_history) == 2  # 转账不进拟合


def test_build_services_refund_excluded_from_history():
    txns = [
        txn("t1", "2026-06-15", 1500),
        txn("t2", "2026-07-15", -1500),  # 退款
        txn("t3", "2026-07-15", 1500),
        txn("t4", "2026-08-15", 1500),
    ]
    services = build_services(txns, TODAY)
    assert len(services) == 1
    assert len(services[0].price_history) == 3  # 负数不进 price_history


def test_build_services_grouping_fallback_to_raw_merchant():
    txns = [
        Txn("a1", "alipay", d("2026-07-01"), 990, merchant_raw="RAW-A"),
        Txn("a2", "alipay", d("2026-08-01"), 990, merchant_raw="RAW-A-别名"),
    ]
    # canonical 缺省 → 各自按 raw 分组，均 <2 次出现不成 service
    assert build_services(txns, TODAY) == []


def test_build_services_one_off_purchase_not_a_service():
    txns = [
        txn("t1", "2026-06-01", 9900),
        txn("t2", "2026-07-15", 9900),  # 间隔 44 天，不匹配任何周期
    ]
    assert build_services(txns, TODAY) == []


def test_build_services_requires_two_occurrences():
    txns = [txn("t1", "2026-06-15", 1500)]
    assert build_services(txns, TODAY) == []


def test_build_services_month_end_calendar_advance():
    txns = [
        txn("t1", "2026-06-30", 1500),
        txn("t2", "2026-07-31", 1500),
        txn("t3", "2026-08-31", 1500),
    ]
    services = build_services(txns, TODAY)
    assert len(services) == 1
    # 8-31 + 1 月 → 9-30（非 +30 天到 9-30 巧合，改验 9 月无 31 日）
    assert services[0].expected_next == d("2026-09-30")


# ---- is_stale（台账过期：日期只从真实扣费推进，today 不参与滚动）----


def _monthly_until(day: str) -> list[Txn]:
    last = d(day)
    return [
        txn("t1", add_months(last, -2).isoformat(), 1500),
        txn("t2", add_months(last, -1).isoformat(), 1500),
        txn("t3", day, 1500),
    ]


def test_is_stale_true_when_period_elapsed():
    services = build_services(_monthly_until("2026-01-31"), TODAY)
    assert services[0].expected_next == d("2026-02-28")  # 只推进一期，不向 today 滚动
    assert is_stale(services[0], TODAY) is True


def test_is_stale_false_right_after_charge():
    services = build_services(_monthly_until(TODAY.isoformat()), TODAY)
    assert services[0].expected_next == d("2026-11-19")
    assert is_stale(services[0], TODAY) is False


def test_is_stale_ignores_service_without_calendar():
    svc = Service(
        name="无周期",
        merchant_canonical="无周期",
        billing_period=PERIOD_MONTHLY,
        amount_cents=100,
        first_seen=d("2026-01-01"),
        last_charged=d("2026-01-01"),
        expected_next=None,
    )
    assert is_stale(svc, TODAY) is False


def test_is_stale_exempts_cancelled_service():
    """已退订不再有下次扣费：expected_next 停在过去是正确状态，不催导账单。"""
    svc = Service(
        name="已退",
        merchant_canonical="已退",
        billing_period=PERIOD_MONTHLY,
        amount_cents=100,
        status="cancelled",
        first_seen=d("2026-01-01"),
        last_charged=d("2026-06-01"),
        expected_next=d("2026-07-01"),
    )
    assert is_stale(svc, TODAY) is False


@pytest.mark.parametrize(
    "merchant,category",
    [
        ("瑞幸咖啡", "food"),
        ("合成超市", "shopping"),
        ("OpenAI", "ai"),
        ("未知商户", "software"),
    ],
)
def test_regular_payments_alone_do_not_create_subscription(merchant, category):
    txns = [
        txn(str(i), day, 2000, merchant, category, memo="")
        for i, day in enumerate(["2026-07-01", "2026-08-01", "2026-09-01"])
    ]
    assert build_services(txns, TODAY) == []


def test_chatgpt_fixed_plan_and_api_are_separate_profiles():
    fixed = [
        txn("a", "2026-08-01", 2000, "ChatGPT Plus", memo=""),
        txn("b", "2026-09-01", 2000, "ChatGPT Plus", memo=""),
    ]
    assert len(build_services(fixed, TODAY)) == 1
    mixed = [*fixed, txn("c", "2026-10-01", 5000, "ChatGPT Plus", memo="OpenAI API usage")]
    from subhunter.ledger import service_transactions

    (service,) = build_services(mixed, TODAY)
    assert service.price_history == [(t.date, t.amount_cents) for t in fixed]
    assert service_transactions(service, mixed) == fixed


def test_profile_classifies_counterparty_and_preserves_unknown():
    from dataclasses import replace

    from subhunter.merchant_profile import ORDINARY, UNKNOWN, profile_merchant

    coffee = replace(
        txn("a", "2026-09-01", 1900, "商品", memo=""), merchant_counterparty="瑞幸咖啡"
    )
    profile = profile_merchant([coffee])
    assert profile.kind == ORDINARY and profile.category == "food"
    unknown = replace(
        coffee, merchant_counterparty="未知店", category="ai", merchant_canonical="ChatGPT Plus"
    )
    assert profile_merchant([unknown]).kind == UNKNOWN  # LLM canonical不充当证据


def test_known_chatgpt_product_aliases_share_product_identity():
    txns = [
        txn("a", "2026-08-01", 2000, "OpenAI,ChatGPT Plus订阅", memo=""),
        txn("b", "2026-09-01", 2000, "ChatGPT Plus", memo=""),
    ]
    from dataclasses import replace

    txns = [replace(t, merchant_canonical="OpenAI") for t in txns]
    assert len(build_services(txns, TODAY)) == 1


def test_known_singletons_enter_fixed_residual_without_combining_conflicting_tiers():
    from subhunter.ledger import group_products
    from subhunter.merchant_profile import FIXED_RESIDUAL_KEY

    rows = [
        txn("A", "2026-07-01", 600, "Apple", memo="iCloud 50GB"),
        txn("B", "2026-08-01", 2100, "Apple", memo="iCloud 200GB"),
        txn("X", "2026-09-01", 3000, "Apple", memo="一次购买"),
    ]
    assert group_products(rows) == {"Apple": {FIXED_RESIDUAL_KEY: rows[:2], "": rows[2:]}}
    assert build_services(rows, TODAY) == []


def test_even_large_amounts_keep_integer_median():
    amount = 2**53
    rows = [txn("A", "2026-07-01", amount), txn("B", "2026-08-01", amount + 2)]
    (service,) = build_services(rows, TODAY)
    assert service.amount_cents == amount + 1
    assert service.price_history == [(t.date, t.amount_cents) for t in rows]
