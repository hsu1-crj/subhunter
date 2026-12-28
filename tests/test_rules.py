"""auditor/rules.py 表驱动测试：每条规则 trigger / negative / boundary。100% 合成数据。"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from subhunter.auditor.rules import (
    EventDraft,
    detect_duplicate,
    detect_idle,
    detect_post_cancellation,
    detect_price_hike,
    detect_renewal_upcoming,
)
from subhunter.config import CANCEL_GRACE_DAYS, IDLE_MIN_PERIODS, RENEWAL_SOON_DAYS
from subhunter.models import (
    KIND_DUPLICATE_CHARGE,
    KIND_IDLE_SUSPECT,
    KIND_POST_CANCELLATION_CHARGE,
    KIND_PRICE_HIKE,
    KIND_RENEWAL_UPCOMING,
    SEV_HIGH,
    SEV_INFO,
    SEV_WARN,
    STATUS_ACTIVE,
    STATUS_CANCELLED,
    Service,
    Txn,
)

TODAY = date(2026, 10, 19)


def d(s: str) -> date:
    return date.fromisoformat(s)


def txn(
    txn_id: str,
    day: str | date,
    amount: int,
    merchant: str = "合成云存储",
    source: str = "alipay",
    memo: str = "合成云存储基础版月度订阅",
) -> Txn:
    charged_at = datetime.fromisoformat(day) if isinstance(day, str) and " " in day else None
    if charged_at is not None:
        day = charged_at.date()
    return Txn(
        txn_id=txn_id,
        source=source,
        date=day if isinstance(day, date) else d(day),
        charged_at=charged_at,
        amount_cents=amount,
        merchant_raw=merchant,
        merchant_canonical=merchant,
        memo_masked=memo,
    )


def service(price_history: list[tuple[str, int]], **overrides) -> Service:
    """按 price_history 构造 service；默认字段取首尾日期。"""
    kw = dict(
        service_id=7,
        name="合成云存储",
        merchant_canonical="合成云存储",
        billing_period="monthly",
        amount_cents=price_history[-1][1],
        first_seen=d(price_history[0][0]),
        last_charged=d(price_history[-1][0]),
        expected_next=None,
        price_history=[(d(day), amt) for day, amt in price_history],
    )
    kw.update(overrides)
    return Service(**kw)


# ---- detect_price_hike ----

# 阈值：涨 ≥5% 且 ≥100 分。基准价 2000 分：5% = 100 分 → 两条件同时卡在边界。
_BASE = 2000


@pytest.mark.parametrize(
    ("old", "new", "triggers"),
    [
        (_BASE, _BASE + 200, True),  # trigger：比例 10%、绝对 2 元，双达标
        (_BASE, _BASE + 50, False),  # negative：绝对 <100 分
        (_BASE, _BASE - 100, False),  # negative：降价
        (200, 320, True),  # 比例 60% 且绝对 120 分 → 触发
        (200, 299, False),  # 比例达标但绝对 99 分 < 1 元 → 不触发
        (200, 301, True),  # 绝对 101 分（边界上 1 分）且比例达标
        (10000, 10499, False),  # 绝对达标(499≥100)但比例 4.99%<5% → 不触发
        (10000, 10500, True),  # 比例恰 5%（边界）且绝对达标
        (10000, 10501, True),  # 比例 5.01%（边界上）触发
    ],
)
def test_price_hike_threshold_table(old, new, triggers):
    svc = service([("2026-08-01", old), ("2026-09-01", new)])
    txns = [txn("t1", "2026-08-01", old), txn("t2", "2026-09-01", new)]
    ev = detect_price_hike(svc, txns)
    if triggers:
        assert ev is not None
        assert ev.kind == KIND_PRICE_HIKE
        assert ev.severity == SEV_WARN
        assert ev.evidence_txn_ids == ["alipay:t1", "alipay:t2"]
        assert "涨价" in ev.detail
    else:
        assert ev is None


def test_price_hike_uses_adjacent_periods_only():
    # 首期 1500 → 1500 → 3000：只看相邻，前一对不涨，后一对涨 100% 触发
    svc = service([("2026-07-01", 1500), ("2026-08-01", 1500), ("2026-09-01", 3000)])
    txns = [
        txn("t1", "2026-07-01", 1500),
        txn("t2", "2026-08-01", 1500),
        txn("t3", "2026-09-01", 3000),
    ]
    ev = detect_price_hike(svc, txns)
    assert ev is not None
    assert ev.evidence_txn_ids == ["alipay:t2", "alipay:t3"]


def test_price_hike_needs_two_periods():
    svc = service([("2026-09-01", 2000)])
    assert detect_price_hike(svc, [txn("t1", "2026-09-01", 2000)]) is None


# 两期扣费间隔须落在 [0.5, 1.5] × 周期天数（PERIOD_DAYS），否则视为跨规格/渠道扣费，不报。
@pytest.mark.parametrize(
    ("billing_period", "day_gaps", "triggers"),
    [
        ("monthly", [30], True),  # trigger：30 天 ≈ 1× 月周期，合法涨价
        ("monthly", [2], False),  # negative：2 天交替（600/800），跨规格震荡
        ("annual", [300], True),  # trigger：300 天 ≈ 0.82× 年周期，合法
        ("monthly", [14], False),  # boundary：14/30.44 ≈ 0.46× < 0.5× → 不报
        ("monthly", [16], True),  # boundary：16/30.44 ≈ 0.53× ≥ 0.5× → 报
        ("monthly", [45], True),  # boundary：45/30.44 ≈ 1.48× ≤ 1.5× → 报
        ("monthly", [46], False),  # boundary：46/30.44 ≈ 1.51× > 1.5× → 不报
        ("monthly", [2, 30], True),  # 非法对被跳过后，后续合法对仍触发
    ],
)
def test_price_hike_period_plausibility_table(billing_period, day_gaps, triggers):
    # 金额逐期递增 100 分：每个相邻对都是涨价（≥5% 且 ≥100 分），只看间隔是否合理
    history, txns = [], []
    day = date(2026, 1, 1)
    for i in range(len(day_gaps) + 1):
        amt = 600 + 100 * i
        history.append((day.isoformat(), amt))
        txns.append(txn(f"t{i}", day, amt))
        if i < len(day_gaps):
            day += timedelta(days=day_gaps[i])
    svc = service(history, billing_period=billing_period)
    ev = detect_price_hike(svc, txns)
    if triggers:
        assert ev is not None
        assert ev.kind == KIND_PRICE_HIKE
    else:
        assert ev is None


def test_price_hike_period_plausibility_alternating_skus():
    # issue #4 复现：iCloud 8GB/50GB 每 2 天交替 600/800，上升对全部被间隔校验跳过
    svc = service(
        [("2025-12-08", 600), ("2025-12-10", 800), ("2025-12-12", 600), ("2025-12-14", 800)],
        billing_period="monthly",
    )
    txns = [txn(f"t{i}", day, amt) for i, (day, amt) in enumerate(svc.price_history)]
    assert detect_price_hike(svc, txns) is None


# ---- detect_duplicate ----


def test_duplicate_same_day_date_only():
    txns = [txn("a", "2026-09-01", 2500), txn("b", "2026-09-01", 2500)]
    events = detect_duplicate(txns)
    assert len(events) == 1
    ev = events[0]
    assert ev.kind == KIND_DUPLICATE_CHARGE
    assert ev.severity == SEV_HIGH
    assert ev.evidence_txn_ids == ["alipay:a", "alipay:b"]
    assert "日期精度无法确认小时差" in ev.detail


@pytest.mark.parametrize(
    ("second", "matches"),
    [
        ("2026-09-02 00:05:00", True),
        ("2026-09-02 23:00:00", True),  # 距前日 23:55 为 23 小时 05 分钟
        ("2026-09-02 23:55:00", True),
        ("2026-09-02 23:55:01", False),
    ],
)
def test_duplicate_precise_window(second: str, matches: bool) -> None:
    first = "2026-09-01 23:55:00"
    events = detect_duplicate([txn("b", second, 2500), txn("a", first, 2500)])
    if matches:
        (event,) = events
        assert event.evidence_txn_ids == ["alipay:a", "alipay:b"]
        assert first in event.detail and second in event.detail and "24 小时" in event.detail
    else:
        assert events == []


@pytest.mark.parametrize("day", ["2026-09-01", "2026-09-02"])
def test_duplicate_partial_precision(day: str) -> None:
    events = detect_duplicate([txn("a", "2026-09-01 23:55:00", 2500), txn("b", day, 2500)])
    if day == "2026-09-01":
        (event,) = events
        assert "日期精度无法确认小时差" in event.detail
    else:
        assert events == []


def test_duplicate_cross_day_cannot_establish_24h():
    # 只有日期：次日可能间隔接近48小时，不能声称恰好24小时。
    txns = [txn("a", "2026-09-01", 2500), txn("b", "2026-09-02", 2500)]
    assert detect_duplicate(txns) == []


def test_duplicate_negative_beyond_window():
    txns = [txn("a", "2026-09-01", 2500), txn("b", "2026-09-03", 2500)]
    assert detect_duplicate(txns) == []


def test_duplicate_negative_different_amount_or_merchant_or_source():
    txns = [
        txn("a", "2026-09-01", 2500),
        txn("b", "2026-09-01", 2501, merchant="合成云存储"),  # 金额差 1 分
        txn("c", "2026-09-01", 2500, merchant="合成音乐"),
        txn("d", "2026-09-01", 2500, source="wechat"),  # 不同 source
    ]
    assert detect_duplicate(txns) == []


def test_duplicate_refund_pair_exemption():
    txns = [
        txn("a", "2026-09-01", 2500),
        txn("b", "2026-09-01", 2500),
        txn("r", "2026-09-01", -2500),  # 同商户同绝对值退款 → 配对豁免
    ]
    assert detect_duplicate(txns) == []


def test_duplicate_refund_outside_72h_no_exemption():
    txns = [
        txn("a", "2026-09-01", 2500),
        txn("b", "2026-09-01", 2500),
        txn("r", "2026-09-06", -2500),  # 距第二笔 4 天 > 72h，不算配对
    ]
    events = detect_duplicate(txns)
    assert len(events) == 1


@pytest.mark.parametrize(
    ("refund", "exempt"),
    [
        ("2026-08-29 23:54:59", False),  # 早于第一笔 72 小时零一秒
        ("2026-08-29 23:55:00", True),
        ("2026-09-05 00:05:00", True),
        ("2026-09-05 00:05:01", False),  # 晚于第二笔 72 小时零一秒
        ("2026-09-05", True),  # 退款仅有日期，距第二笔 3 个日历日
        ("2026-09-06", False),
    ],
)
def test_duplicate_refund_window(refund: str, exempt: bool) -> None:
    evidence = [txn("a", "2026-09-01 23:55:00", 2500), txn("b", "2026-09-02 00:05:00", 2500)]
    events = detect_duplicate([*evidence, txn("r", refund, -2500)])
    assert [e.evidence_txn_ids for e in events] == ([] if exempt else [["alipay:a", "alipay:b"]])


@pytest.mark.parametrize(
    ("refund_product", "exempt"),
    [("iCloud 50GB", True), ("iCloud 200GB", False), ("", True)],
)
def test_refund_product_evidence(refund_product: str, exempt: bool) -> None:
    charges = [
        txn("a", "2026-09-01 23:55:00", 2500, merchant="Apple", memo="iCloud 50GB"),
        txn("b", "2026-09-02 00:05:00", 2500, merchant="Apple", memo="iCloud 50GB"),
    ]
    refund = txn("r", "2026-09-02 00:10:00", -2500, merchant="Apple", memo=refund_product)
    events = detect_duplicate([*charges, refund])
    assert [e.evidence_txn_ids for e in events] == ([] if exempt else [["alipay:a", "alipay:b"]])


def test_refund_on_other_channel_does_not_exempt_charge() -> None:
    txns = [
        txn("a", "2026-09-01 23:55:00", 2500),
        txn("b", "2026-09-02 00:05:00", 2500),
        txn("r", "2026-09-02 00:10:00", -2500, source="wechat"),
    ]
    (event,) = detect_duplicate(txns)
    assert event.evidence_txn_ids == ["alipay:a", "alipay:b"]


def test_duplicate_negative_amount_ignored():
    txns = [txn("r1", "2026-09-01", -2500), txn("r2", "2026-09-01", -2500)]
    assert detect_duplicate(txns) == []


# ---- detect_renewal_upcoming ----


@pytest.mark.parametrize(
    ("expected_next", "today", "days", "triggers"),
    [
        ("2026-10-20", TODAY, None, True),  # 明天扣费 → 触发
        ("2026-10-19", TODAY, None, True),  # 恰今天（下界 0）→ 触发
        ("2026-10-22", TODAY, None, True),  # 恰好 3 天（上界）→ 触发
        ("2026-10-23", TODAY, None, False),  # 4 天 > 默认 3 天 → 不触发
        ("2026-10-15", TODAY, None, False),  # 已过期（负数）→ 不触发
        ("2026-10-25", TODAY, 7, True),  # 自定义窗口 7 天
        (None, TODAY, None, False),  # 无预计日期
    ],
)
def test_renewal_upcoming_table(expected_next, today, days, triggers):
    svc = service(
        [("2026-09-19", 1800)],
        expected_next=d(expected_next) if expected_next else None,
    )
    ev = (
        detect_renewal_upcoming(svc, today)
        if days is None
        else detect_renewal_upcoming(svc, today, days)
    )
    if triggers:
        assert ev is not None
        assert ev.kind == KIND_RENEWAL_UPCOMING
        assert ev.severity == SEV_INFO
        assert ev.detail is not None and "18.00" in ev.detail
    else:
        assert ev is None


def test_renewal_upcoming_skips_cancelled_service():
    """已退订：日历残留的日期不能变成「即将扣费」（否则催用户关已关掉的续费）。"""
    svc = service(
        [("2026-09-19", 1800)],
        expected_next=TODAY + timedelta(days=1),
        status="cancelled",
    )
    assert detect_renewal_upcoming(svc, TODAY) is None


def test_renewal_upcoming_default_window_is_config():
    svc = service(
        [("2026-09-19", 1800)],
        expected_next=TODAY + timedelta(days=RENEWAL_SOON_DAYS),
    )
    assert detect_renewal_upcoming(svc, TODAY) is not None


# ---- EventDraft 形状 ----


def test_event_draft_defaults():
    e = EventDraft(kind=KIND_PRICE_HIKE)
    assert e.service_id is None
    assert e.severity == SEV_INFO
    assert e.evidence_txn_ids == []
    assert e.detail == ""


# ---- detect_post_cancellation ----


def test_post_cancellation_trigger_after_grace():
    txns = [
        txn("a", "2026-08-01", 2000),
        txn("b", "2026-09-01", 2000),  # decided_at=2026-09-01 + 7d 宽限 → 09-08 后算
        txn("c", "2026-10-01", 2000),
    ]
    ev = detect_post_cancellation(txns, d("2026-09-01"))
    assert ev is not None and ev.kind == KIND_POST_CANCELLATION_CHARGE
    assert ev.severity == SEV_HIGH
    assert ev.evidence_txn_ids == ["alipay:c"]


def test_post_cancellation_boundary_last_grace_day_exempted():
    # decided 09-01 + 7 天宽限 → 09-08 当天仍属宽限，不触发；09-09 触发
    txns = [txn("a", "2026-09-01", 2000), txn("b", "2026-09-08", 2000)]
    assert detect_post_cancellation(txns, d("2026-09-01")) is None
    txns.append(txn("c", "2026-09-09", 2000))
    ev = detect_post_cancellation(txns, d("2026-09-01"))
    assert ev is not None and ev.evidence_txn_ids == ["alipay:c"]


def test_post_cancellation_negative_charge_before_decision():
    txns = [txn("a", "2026-08-01", 2000), txn("b", "2026-08-20", 2000)]
    assert detect_post_cancellation(txns, d("2026-09-01")) is None


def test_post_cancellation_negative_refund_not_a_charge():
    txns = [txn("r", "2026-10-01", -2000)]
    assert detect_post_cancellation(txns, d("2026-09-01")) is None


def test_post_cancellation_default_grace_is_config():
    assert CANCEL_GRACE_DAYS == 7  # 上述边界用例依赖 config 默认值


# ---- detect_idle ----


def test_idle_trigger_three_equal_periods():
    svc = service([("2026-07-01", 1500), ("2026-08-01", 1500), ("2026-09-01", 1500)])
    txns = [
        txn("a", "2026-07-01", 1500),
        txn("b", "2026-08-01", 1500),
        txn("c", "2026-09-01", 1500),
    ]
    ev = detect_idle(svc, txns)
    assert ev is not None and ev.kind == KIND_IDLE_SUSPECT
    assert ev.severity == SEV_INFO
    assert ev.evidence_txn_ids == ["alipay:a", "alipay:b", "alipay:c"]


@pytest.mark.parametrize(
    ("amounts", "idle"),
    [
        ([9700, 10000, 10300], True),  # 相对中位数恰好 ±3%
        ([9699, 10000, 10300], False),
        ([9700, 10000, 10301], False),
        ([950, 1000, 1050], True),  # 小额扣费的 50 分容差
        ([950, 1000, 1051], False),
        ([2078, 2017, 1957, 2018], True),  # 中位数 2017.5 分，极差两端各偏离 60.5 分
        ([1940, 2000, 2001, 2060], False),  # 距中位数 2000.5 分最远 60.5 分，刚超 3%
    ],
)
def test_idle_amount_tolerance(amounts: list[int], idle: bool) -> None:
    history = [(f"2026-{month:02d}-01", amount) for month, amount in enumerate(amounts, 1)]
    txns = [txn(day, day, amount) for day, amount in history]
    event = detect_idle(service(history), txns)
    if idle:
        assert event is not None and event.evidence_txn_ids == [t.key for t in txns]
    else:
        assert event is None


def test_idle_tolerance_preserves_price_hike() -> None:
    history = [("2026-07-01", 2000), ("2026-08-01", 2000), ("2026-09-01", 2100)]
    txns = [txn(day, day, amount) for day, amount in history]
    svc = service(history)
    assert detect_idle(svc, txns) is None
    hike = detect_price_hike(svc, txns)
    assert hike is not None and hike.evidence_txn_ids == [txns[1].key, txns[2].key]


def test_idle_boundary_exactly_min_periods():
    assert IDLE_MIN_PERIODS == 3
    svc = service([("2026-08-01", 1500), ("2026-09-01", 1500)])
    txns = [txn("a", "2026-08-01", 1500), txn("b", "2026-09-01", 1500)]
    assert detect_idle(svc, txns) is None  # 少一期不触发


def test_idle_negative_variable_amounts_signal_usage():
    svc = service([("2026-07-01", 1500), ("2026-08-01", 1600), ("2026-09-01", 1500)])
    txns = [
        txn("a", "2026-07-01", 1500),
        txn("b", "2026-08-01", 1600),
        txn("c", "2026-09-01", 1500),
    ]
    assert detect_idle(svc, txns) is None  # 金额波动 = 使用信号


def test_idle_negative_non_active_status():
    svc = service(
        [("2026-07-01", 1500), ("2026-08-01", 1500), ("2026-09-01", 1500)],
        status=STATUS_CANCELLED,
    )
    txns = [txn("a", "2026-07-01", 1500), txn("b", "2026-08-01", 1500)]
    txns.append(txn("c", "2026-09-01", 1500))
    assert detect_idle(svc, txns) is None


def test_idle_default_active_status_triggers():
    svc = service([("2026-07-01", 1500), ("2026-08-01", 1500), ("2026-09-01", 1500)])
    assert svc.status == STATUS_ACTIVE


@pytest.mark.parametrize("merchant", ["瑞幸咖啡", "合成超市"])
def test_daily_repeat_purchases_do_not_raise_duplicate(merchant):
    txns = [
        txn("a", "2026-09-01", 2000, merchant, memo=""),
        txn("b", "2026-09-01", 2000, merchant, memo=""),
    ]
    assert detect_duplicate(txns) == []


@pytest.mark.parametrize("memo", ["", "OpenAI API usage", "按量充值"])
def test_unknown_or_usage_has_no_subscription_findings(memo):
    txns = [
        txn(str(i), day, 2000 + i * 500, "OpenAI", memo=memo)
        for i, day in enumerate(["2026-07-01", "2026-08-01", "2026-09-01"])
    ]
    svc = service([(t.date.isoformat(), t.amount_cents) for t in txns], merchant_canonical="OpenAI")
    assert detect_price_hike(svc, txns) is None
    assert detect_idle(svc, txns) is None


def test_different_storage_plans_one_month_apart_are_not_price_hike():
    txns = [
        txn("a", "2026-08-01", 600, "iCloud", memo="iCloud 50GB月度订阅"),
        txn("b", "2026-09-01", 2100, "iCloud", memo="iCloud 200GB月度订阅"),
    ]
    svc = service([("2026-08-01", 600), ("2026-09-01", 2100)], merchant_canonical="iCloud")
    assert detect_price_hike(svc, txns) is None


def test_same_transaction_key_is_not_second_charge():
    t = txn("a", "2026-09-01", 2000)
    assert detect_duplicate([t, t]) == []
