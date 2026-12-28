"""台账构建 + 扣费周期拟合（纯函数，无 I/O）。

拟合思路：中位间隔对齐已知周期，容差 ±20%（AGENTS.md §4 "median±tolerance"）。
置信度参考 Bilol5424/subtracker：金额不稳定则罚分，出现次数多则奖分。
"""

from __future__ import annotations

import calendar
from datetime import date
from statistics import median

from subhunter.merchant_profile import FIXED_RESIDUAL_KEY, UNKNOWN, product_key, profile_merchant
from subhunter.models import (
    CATEGORY_TRANSFER,
    PERIOD_ANNUAL,
    PERIOD_MONTHLY,
    PERIOD_QUARTERLY,
    PERIOD_SEMIANNUAL,
    PERIOD_WEEKLY,
    STATUS_ACTIVE,
    STATUS_CANCELLED,
    Service,
    Txn,
)

# 周期 → 平均天数（月按 30.44、季 91.31、半年 182.62、年 365.25）
PERIOD_DAYS: dict[str, float] = {
    PERIOD_WEEKLY: 7.0,
    PERIOD_MONTHLY: 30.44,
    PERIOD_QUARTERLY: 91.31,
    PERIOD_SEMIANNUAL: 182.62,
    PERIOD_ANNUAL: 365.25,
}

_PERIOD_TOLERANCE = 0.20  # 中位间隔落在 ±20% 视为该周期


def _twice_median(ordered: list[int]) -> int:
    """已排序的非空金额序列。中位数的两倍始终是整数。"""
    n = len(ordered)
    return ordered[n // 2] + ordered[(n - 1) // 2]


def _amount_stability(amounts: list[int]) -> float:
    """金额稳定度：完全相等 → 1.0；偏差越大越低，下限 0。用相对 MAD，抵抗单次涨价。"""
    if not amounts:
        return 0.0
    twice_median = _twice_median(sorted(amounts))
    if twice_median == 0:
        return 0.0
    deviation = sum(abs(2 * amount - twice_median) for amount in amounts)
    scale = twice_median * len(amounts)
    return max(0, scale - deviation) / scale


def fit_period(dates: list[date], amounts: list[int] | None = None) -> tuple[str, float] | None:
    """由扣费日期序列拟合周期。

    返回 (周期常量, 置信度 0~1)；间隔 <2 个或无周期命中 → None。
    置信度 = 金额稳定度 × 出现次数因子（罚不稳定金额、奖多次出现）。
    """
    ds = sorted(dates)
    gaps = [(b - a).days for a, b in zip(ds, ds[1:], strict=False)]
    if len(gaps) < 1:  # 单笔无间隔
        return None
    med_gap = median(gaps)
    best: tuple[str, float] | None = None
    best_dev = 0.0
    for period, days in PERIOD_DAYS.items():
        dev = abs(med_gap - days) / days
        if dev <= _PERIOD_TOLERANCE and (best is None or dev < best_dev):
            best, best_dev = period, dev
    if best is None:
        return None
    stability = _amount_stability(amounts) if amounts is not None else 1.0
    # 出现次数因子：3 个间隔（4 笔）满置信；间隔越多证据越足
    occurrence = min(1.0, len(gaps) / 3.0)
    return best, round(stability * occurrence, 4)


def add_months(d: date, months: int) -> date:
    """日历推进 N 个月，手写处理月末（1-31 → 次月缺日则取月末），不引入 dateutil。"""
    total = d.month - 1 + months
    year = d.year + total // 12
    month = total % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return d.replace(year=year, month=month, day=day)


_MONTHS_PER_PERIOD = {
    PERIOD_MONTHLY: 1,
    PERIOD_QUARTERLY: 3,
    PERIOD_SEMIANNUAL: 6,
    PERIOD_ANNUAL: 12,
}


def _advance(last: date, period: str) -> date | None:
    if period == PERIOD_WEEKLY:
        return date.fromordinal(last.toordinal() + 7)
    months = _MONTHS_PER_PERIOD.get(period)
    if months is None:
        return None
    return add_months(last, months)


def is_stale(service: Service, today: date) -> bool:
    """台账是否已过一个周期仍未更新（expected_next 早于今天）。

    过期只如实上报（check/audit/TUI），绝不把日期滚动到未来：没有扣费证据却
    报告「某天将扣费」会违反红线 §1.4（结论必须可回溯）。

    已退订服务不算过期：它本就不该再有下一次扣费，expected_next 停留在过去是
    正确状态，不能反过来催用户「重新导出账单」。
    """
    if service.status == STATUS_CANCELLED:
        return False
    return service.expected_next is not None and service.expected_next < today


def group_products(txns: list[Txn]) -> dict[str, dict[str, list[Txn]]]:
    """商户 → 商品 → 交易。退款保留原商品，但不增加该商品的付款次数。"""
    merchants: dict[str, dict[str, list[Txn]]] = {}
    for txn in txns:
        if txn.category == CATEGORY_TRANSFER:
            continue
        products = merchants.setdefault(txn.merchant_canonical or txn.merchant_raw, {})
        products.setdefault(product_key(txn), []).append(txn)
    for products in merchants.values():
        residual = []
        for key in list(products):
            if key and sum(t.amount_cents > 0 for t in products[key]) < 2:
                residual.extend(products.pop(key))
        if residual:
            products[FIXED_RESIDUAL_KEY] = sorted(residual, key=lambda t: (t.date, t.txn_id))
    return merchants


def product_transactions(service: Service, products: dict[str, list[Txn]]) -> list[Txn]:
    """按业务键回溯证据。已拆分商户的旧决定不能接管任一新产品的交易。"""
    if service.product_key == FIXED_RESIDUAL_KEY:
        rows = products.get(FIXED_RESIDUAL_KEY, [])
        return rows if profile_merchant(rows, fixed_residual=True).is_fixed_subscription else []
    if service.product_key in products and service.product_key:
        return products[service.product_key]
    if not service.product_key and service.billing_period != "unknown" and len(products) == 1:
        # 尚未重审的 v6 台账（及自定义构建器），只有一个来源组时可直接回溯。
        return next(iter(products.values()))
    if not service.product_key.startswith(("plan:", "product:")) or set(products) != {""}:
        return []
    if service.billing_period != "unknown":
        return []
    rows = products[""]
    if profile_merchant(rows).kind != UNKNOWN:
        return []
    # 原始订阅描述被账单修正为无描述时，须有原台账的付款记录佐证，才继续追踪退订。
    history = set(service.price_history)
    originals = {
        (t.merchant_raw, t.amount_cents) for t in rows if (t.date, t.amount_cents) in history
    }
    return [t for t in rows if (t.merchant_raw, t.amount_cents) in originals]


def service_transactions(service: Service, txns: list[Txn]) -> list[Txn]:
    return product_transactions(service, group_products(txns).get(service.merchant_canonical, {}))


def build_services(txns: list[Txn], today: date) -> list[Service]:
    """按商户和产品建台账，从最近一次真实扣费推进一期。"""
    return services_from_products(group_products(txns))


def services_from_products(merchants: dict[str, dict[str, list[Txn]]]) -> list[Service]:
    services: list[Service] = []
    for merchant, products in merchants.items():
        start = len(services)
        for key, group in products.items():
            if not key:
                continue
            positive = [txn for txn in group if txn.amount_cents > 0]
            if len(positive) < 2:
                continue
            if (
                key == FIXED_RESIDUAL_KEY
                and not profile_merchant(positive, fixed_residual=True).is_fixed_subscription
            ):
                continue
            dates = [t.date for t in positive]
            fitted = fit_period(dates)
            if fitted is None:
                continue
            period, _confidence = fitted
            amount_cents = _twice_median(sorted(t.amount_cents for t in positive)) // 2
            first, last = min(dates), max(dates)
            services.append(
                Service(
                    name=merchant,
                    merchant_canonical=merchant,
                    product_key=key,
                    billing_period=period,
                    amount_cents=amount_cents,
                    status=STATUS_ACTIVE,
                    first_seen=first,
                    last_charged=last,
                    expected_next=_advance(last, period),
                    price_history=sorted((t.date, t.amount_cents) for t in positive),
                )
            )
        if len(services) - start > 1:
            for index, service in enumerate(services[start:], 1):
                # 服务名可由 Agent 对外发送；长尾键含账单备注，仅留在本机分组。
                label = f"固定续费 {index}"
                if service.product_key.startswith("plan:"):
                    label = service.product_key.removeprefix("plan:").replace("|", " ")
                elif service.product_key == FIXED_RESIDUAL_KEY:
                    label = "其他固定续费"
                service.name = f"{merchant} · {label}"
    return services
