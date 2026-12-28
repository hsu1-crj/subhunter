"""确定性审计规则（纯函数，AGENTS.md §1.4：LLM 不裁决钱的事实，一切结论带证据）。"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, time, timedelta

from subhunter.config import (
    CANCEL_GRACE_DAYS,
    DUPLICATE_WINDOW_HOURS,
    IDLE_AMOUNT_TOLERANCE_MIN_CENTS,
    IDLE_AMOUNT_TOLERANCE_RATIO,
    IDLE_MIN_PERIODS,
    PRICE_HIKE_MIN_ABS_CENTS,
    PRICE_HIKE_MIN_RATIO,
    RENEWAL_SOON_DAYS,
)
from subhunter.ledger import PERIOD_DAYS
from subhunter.merchant_profile import FIXED_RESIDUAL_KEY, product_key, profile_merchant
from subhunter.models import (
    CATEGORY_TRANSFER,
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
    yuan,
)

_REFUND_PAIR_WINDOW = timedelta(hours=72)  # 退款配对豁免窗口：扣费前后 72h 内的退款视为配对


@dataclass(frozen=True)
class EventDraft:
    """规则的原始发现，写库前由 session 编排去重/落库。"""

    kind: str
    service_id: int | None = None
    severity: str = SEV_INFO
    evidence_txn_ids: list[str] = field(default_factory=list)
    detail: str = ""


def _txn_merchant(t: Txn) -> str:
    return t.merchant_canonical or t.merchant_raw


def _is_fixed_service(service: Service, txns: list[Txn]) -> bool:
    return profile_merchant(
        txns, fixed_residual=service.product_key == FIXED_RESIDUAL_KEY
    ).is_fixed_subscription


def detect_price_hike(service: Service, txns: list[Txn]) -> EventDraft | None:
    """相邻两期涨幅同时 ≥ 比例阈值且 ≥ 绝对值阈值 → price_hike（warn）。

    交易须有同一固定产品/规格证据；canonical 相同或间隔相近都不足以证明涨价。
    每个历史金额必须唯一匹配真实交易，不能仅按日期覆盖同日不同商品。
    """
    if len(service.price_history) < 2 or not _is_fixed_service(service, txns):
        return None
    gap_days = PERIOD_DAYS.get(service.billing_period)
    evidence: dict[tuple[date, int], list[Txn]] = {}
    for t in txns:
        if t.amount_cents > 0 and _txn_merchant(t) == service.merchant_canonical:
            evidence.setdefault((t.date, t.amount_cents), []).append(t)
    history = service.price_history
    for (d_old, old), (d_new, new) in zip(history, history[1:], strict=False):
        rise = new - old
        if rise <= 0:
            continue
        if gap_days is not None:
            actual_days = (d_new - d_old).days
            if not 0.5 * gap_days <= actual_days <= 1.5 * gap_days:
                continue  # 间隔不合理：多半是不同规格/渠道的扣费，非同一订阅相邻两期
        if rise >= PRICE_HIKE_MIN_ABS_CENTS and rise >= PRICE_HIKE_MIN_RATIO * old:
            old_matches = evidence.get((d_old, old), [])
            new_matches = evidence.get((d_new, new), [])
            if len(old_matches) != 1 or len(new_matches) != 1:
                continue  # 同日多笔歧义或证据缺失，不作财务结论
            t_old, t_new = old_matches[0], new_matches[0]
            detail = (
                f"{service.name} 涨价：{d_old.isoformat()} {yuan(old)} 元 → "
                f"{d_new.isoformat()} {yuan(new)} 元，多收 {yuan(rise)} 元/期"
            )
            return EventDraft(
                kind=KIND_PRICE_HIKE,
                service_id=service.service_id,
                severity=SEV_WARN,
                evidence_txn_ids=[t_old.key, t_new.key],
                detail=detail,
            )
    return None


def _refund_within_window(charge: Txn, refund: Txn) -> bool:
    if charge.charged_at is not None and refund.charged_at is not None:
        return abs(charge.charged_at - refund.charged_at) <= _REFUND_PAIR_WINDOW
    return abs(charge.date - refund.date) <= _REFUND_PAIR_WINDOW


def detect_duplicate(txns: list[Txn]) -> list[EventDraft]:
    """同渠道、同一固定产品等额付款；只有两笔时间齐全才按小时跨日匹配。"""
    window = timedelta(hours=DUPLICATE_WINDOW_HOURS)
    max_calendar_gap = (DUPLICATE_WINDOW_HOURS + 23) // 24
    positives = sorted(
        (t for t in txns if t.amount_cents > 0 and t.category != CATEGORY_TRANSFER),
        key=lambda t: (t.date, t.charged_at.time() if t.charged_at else time.min, t.key),
    )
    refunds = [t for t in txns if t.amount_cents < 0 and t.category != CATEGORY_TRANSFER]
    events: list[EventDraft] = []
    for i, a in enumerate(positives):
        for j in range(i + 1, len(positives)):
            b = positives[j]
            if (b.date - a.date).days > max_calendar_gap:
                break
            if a.key == b.key or a.source != b.source or a.amount_cents != b.amount_cents:
                continue
            merchant = _txn_merchant(a)
            if merchant != _txn_merchant(b):
                continue
            if a.charged_at is not None and b.charged_at is not None:
                if abs(b.charged_at - a.charged_at) > window:
                    continue
                first, second = str(a.charged_at), str(b.charged_at)
                precision = f"间隔在 {DUPLICATE_WINDOW_HOURS} 小时内"
            else:
                if a.date != b.date:
                    continue
                first, second = str(a.date), str(b.date)
                precision = "同日，日期精度无法确认小时差"
            profile = profile_merchant([a, b])
            if not profile.is_fixed_subscription:
                continue
            if any(
                r.source == a.source
                and r.amount_cents == -a.amount_cents
                and _txn_merchant(r) == merchant
                and (_refund_within_window(a, r) or _refund_within_window(b, r))
                and product_key(r) in ("", profile.product_key)
                for r in refunds
            ):
                continue
            events.append(
                EventDraft(
                    kind=KIND_DUPLICATE_CHARGE,
                    severity=SEV_HIGH,
                    evidence_txn_ids=[a.key, b.key],
                    detail=(
                        f"{merchant}｜疑似重复扣费：{first} 与 {second} "
                        f"各扣 {yuan(a.amount_cents)} 元（同一固定产品，{precision}；"
                        "未见退款配对，请核对）"
                    ),
                )
            )
    return events


def detect_renewal_upcoming(
    service: Service, today: date, days: int = RENEWAL_SOON_DAYS
) -> EventDraft | None:
    """expected_next 距今 [0, days] 天 → renewal_upcoming（info，拦截式提醒）。

    已退订服务不再有下一次扣费：日历残留的日期不能变成「即将扣费」提醒
    （否则用户按提示去关一个已经关掉的续费，纯噪音）。
    """
    if service.status == STATUS_CANCELLED or service.expected_next is None:
        return None
    delta = (service.expected_next - today).days
    if not 0 <= delta <= days:
        return None
    detail = (
        f"{service.name} 预计 {service.expected_next.isoformat()} 扣费 "
        f"{yuan(service.amount_cents)} 元（{delta} 天后）"
    )
    return EventDraft(
        kind=KIND_RENEWAL_UPCOMING,
        service_id=service.service_id,
        severity=SEV_INFO,
        detail=detail,
    )


def detect_post_cancellation(
    txns: list[Txn],
    executed_at: date,
    grace_days: int = CANCEL_GRACE_DAYS,
) -> EventDraft | None:
    """cancel 实际落地（executed_at）后宽限期外仍出现扣费 → post_cancellation_charge（high）。

    边界：扣费日 > executed_at + grace_days 才算；宽限最后一天当天的扣费豁免
    （在途扣款/周期收尾，AGENTS.md §5「含宽限期」）。执行前（决定未落地时）
    的扣费属于正常续费，不在此判定。
    """
    deadline = executed_at + timedelta(days=grace_days)
    charges = sorted(
        (t for t in txns if t.amount_cents > 0 and t.date > deadline), key=lambda t: t.date
    )
    if not charges:
        return None
    return EventDraft(
        kind=KIND_POST_CANCELLATION_CHARGE,
        severity=SEV_HIGH,
        evidence_txn_ids=[t.key for t in charges],
        detail=(
            f"已于 {executed_at} 退订落地（宽限 {grace_days} 天）后仍扣费"
            f" {len(charges)} 笔，最近一次 {charges[-1].date}"
        ),
    )


def _amounts_equivalent(amounts: Iterable[int]) -> bool:
    """非空扣费序列中，每笔金额与中位数的差距均在容差内。"""
    ordered = sorted(amounts)
    n = len(ordered)
    # 中位数可落在半分上，按两倍分值比较能保留精确边界。
    twice_median = ordered[(n - 1) // 2] + ordered[n // 2]
    ratio = IDLE_AMOUNT_TOLERANCE_RATIO
    relative_tolerance = twice_median * ratio.numerator // ratio.denominator
    tolerance = max(2 * IDLE_AMOUNT_TOLERANCE_MIN_CENTS, relative_tolerance)
    deviation = max(twice_median - 2 * ordered[0], 2 * ordered[-1] - twice_median)
    return deviation <= tolerance


def detect_idle(
    service: Service, txns: list[Txn], min_periods: int = IDLE_MIN_PERIODS
) -> EventDraft | None:
    """active ≥min_periods 期且账单内无使用信号 → idle_suspect（info，仅标记）。

    金额超出容差视为使用信号；金额接近则交质询确认。本规则不改状态。
    """
    if service.status != STATUS_ACTIVE or not _is_fixed_service(service, txns):
        return None
    charges = [t for t in txns if t.amount_cents > 0]
    if len(charges) < min_periods:
        return None
    if not _amounts_equivalent(t.amount_cents for t in charges):
        return None
    return EventDraft(
        kind=KIND_IDLE_SUSPECT,
        severity=SEV_INFO,
        evidence_txn_ids=[t.key for t in charges],
        detail=f"连续 {len(charges)} 期扣费金额接近且账单内无使用信号，待质询确认",
    )
