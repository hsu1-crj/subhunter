"""V5 确定性消费分析规则（纯函数、int 分、全部携带 evidence_txn_ids）。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, time, timedelta

from .models import (
    BUDGET_SCOPE_CATEGORY,
    BUDGET_SCOPE_TOTAL,
    CATEGORY_TRANSFER,
    GOAL_ACHIEVED,
    GOAL_ACTIVE,
    GOAL_DROPPED,
    GOAL_MISSED,
    SEV_HIGH,
    SEV_INFO,
    SEV_WARN,
    Budget,
    SpendingGoal,
    Txn,
    yuan,
)
from .spending import (
    SPENDING_CATEGORY_LABELS,
    canonical_spending_category,
    month_bounds,
    resolve_period,
    resolve_spending_category,
    summarize_all_spending,
)

# 环比显著上涨阈值：涨幅 ≥30%（3000 bps）且 ≥¥100（10_000 分）
SIGNIFICANT_INCREASE_MIN_CENTS = 10_000
SIGNIFICANT_INCREASE_MIN_BPS = 3_000

# 异常检测阈值
LARGE_OUTLIER_MULTIPLIER = 3
LARGE_OUTLIER_MIN_CENTS = 20_000  # ¥200
FREQUENT_SMALL_MIN_COUNT = 8
FREQUENT_SMALL_MIN_CENTS = 15_000  # ¥150
DUPLICATE_WINDOW = timedelta(hours=24)
REFUND_EXEMPT_WINDOW = timedelta(hours=72)

_SEVERITY_RANK = {SEV_HIGH: 0, SEV_WARN: 1, SEV_INFO: 2}


@dataclass(frozen=True)
class PeriodDelta:
    category: str
    label: str
    current_cents: int
    previous_cents: int
    delta_cents: int
    change_bps: int | None
    significant_increase: bool


@dataclass(frozen=True)
class PeriodComparison:
    current_label: str
    previous_label: str
    current_total_cents: int
    previous_total_cents: int
    delta_cents: int
    change_bps: int | None
    categories: tuple[PeriodDelta, ...]
    significant_increases: tuple[PeriodDelta, ...]


@dataclass(frozen=True)
class BudgetEvaluation:
    budget_id: int | None
    scope_type: str
    scope_key: str
    label: str
    month: str
    limit_cents: int
    spent_cents: int
    remaining_cents: int
    usage_bps: int
    elapsed_days: int
    total_days: int
    days_remaining: int
    daily_allowance_cents: int
    status: str
    evidence_txn_ids: tuple[str, ...]


@dataclass(frozen=True)
class SpendingAnomaly:
    kind: str
    severity: str
    merchant: str
    category: str
    amount_cents: int
    detail: str
    evidence_txn_ids: tuple[str, ...]


@dataclass(frozen=True)
class GoalEvaluation:
    goal_id: int | None
    month: str
    category: str
    label: str
    title: str
    target_cents: int
    actual_cents: int
    delta_cents: int
    stored_status: str
    computed_status: str
    evidence_txn_ids: tuple[str, ...]


def previous_month_key(month: str) -> str:
    """YYYY-MM → 上一个自然月 YYYY-MM。"""
    start, _ = month_bounds(month)
    if start.month == 1:
        return f"{start.year - 1:04d}-12"
    return f"{start.year:04d}-{start.month - 1:02d}"


def _change_bps(delta_cents: int, previous_cents: int) -> int | None:
    if previous_cents <= 0:
        return None
    sign = -1 if delta_cents < 0 else 1
    return sign * (abs(delta_cents) * 10_000 // previous_cents)


def _is_significant_increase(delta_cents: int, previous_cents: int) -> bool:
    return (
        delta_cents >= SIGNIFICANT_INCREASE_MIN_CENTS
        and previous_cents > 0
        and delta_cents * 10_000 >= SIGNIFICANT_INCREASE_MIN_BPS * previous_cents
    )


def _txn_merchant(txn: Txn) -> str:
    return txn.merchant_canonical or txn.merchant_raw or "未知商户"


def compare_periods(
    txns: list[Txn],
    current_month: str | None = None,
    previous_month: str | None = None,
    *,
    current_range: tuple[date, date] | None = None,
    previous_range: tuple[date, date] | None = None,
) -> PeriodComparison:
    """对比两个区间的净支出（默认本月 vs 上月），标记显著上涨分类。"""
    if current_range is not None:
        cur_start, cur_end = current_range
        if cur_start > cur_end:
            raise ValueError("current_range 起始日期不能晚于截止日期")
        cur_overview = summarize_all_spending(txns, date_from=cur_start, date_to=cur_end)
        if previous_range is not None:
            prev_start, prev_end = previous_range
            if prev_start > prev_end:
                raise ValueError("previous_range 起始日期不能晚于截止日期")
            prev_overview = summarize_all_spending(txns, date_from=prev_start, date_to=prev_end)
        elif previous_month is not None:
            prev_overview = summarize_all_spending(txns, month=previous_month)
        else:
            span_days = (cur_end - cur_start).days + 1
            prev_end = cur_start - timedelta(days=1)
            prev_start = prev_end - timedelta(days=span_days - 1)
            prev_overview = summarize_all_spending(txns, date_from=prev_start, date_to=prev_end)
    else:
        cur_month = current_month or date.today().strftime("%Y-%m")
        cur_overview = summarize_all_spending(txns, month=cur_month)
        if previous_range is not None:
            prev_start, prev_end = previous_range
            if prev_start > prev_end:
                raise ValueError("previous_range 起始日期不能晚于截止日期")
            prev_overview = summarize_all_spending(txns, date_from=prev_start, date_to=prev_end)
        else:
            prev_month = previous_month or previous_month_key(cur_month)
            prev_overview = summarize_all_spending(txns, month=prev_month)

    cur_by_cat = {c.category: c.amount_cents for c in cur_overview.categories}
    prev_by_cat = {c.category: c.amount_cents for c in prev_overview.categories}
    all_cats = sorted(set(cur_by_cat) | set(prev_by_cat))

    deltas: list[PeriodDelta] = []
    for cat in all_cats:
        cur_amt = cur_by_cat.get(cat, 0)
        prev_amt = prev_by_cat.get(cat, 0)
        delta = cur_amt - prev_amt
        deltas.append(
            PeriodDelta(
                category=cat,
                label=SPENDING_CATEGORY_LABELS.get(cat, "其他"),
                current_cents=cur_amt,
                previous_cents=prev_amt,
                delta_cents=delta,
                change_bps=_change_bps(delta, prev_amt),
                significant_increase=_is_significant_increase(delta, prev_amt),
            )
        )
    deltas.sort(key=lambda d: (-d.delta_cents, -d.current_cents, d.category))

    total_delta = cur_overview.total_cents - prev_overview.total_cents
    return PeriodComparison(
        current_label=cur_overview.period_label,
        previous_label=prev_overview.period_label,
        current_total_cents=cur_overview.total_cents,
        previous_total_cents=prev_overview.total_cents,
        delta_cents=total_delta,
        change_bps=_change_bps(total_delta, prev_overview.total_cents),
        categories=tuple(deltas),
        significant_increases=tuple(d for d in deltas if d.significant_increase),
    )


def evaluate_budgets(
    txns: list[Txn],
    budgets: list[Budget],
    month: str,
    *,
    today: date | None = None,
) -> list[BudgetEvaluation]:
    """评估月度总预算与分类预算进度（指定月覆盖默认月模板）。"""
    start, end = month_bounds(month)
    total_days = (end - start).days + 1
    ref_today = today or date.today()
    if ref_today < start:
        elapsed_days = 0
    elif ref_today > end:
        elapsed_days = total_days
    else:
        elapsed_days = (ref_today - start).days + 1
    days_remaining = max(total_days - elapsed_days, 0)
    elapsed_bps = elapsed_days * 10_000 // total_days

    effective: dict[tuple[str, str], Budget] = {}
    for budget in budgets:
        if budget.month not in ("", month):
            continue
        key = (budget.scope_type, budget.scope_key)
        existing = effective.get(key)
        if existing is None or (existing.month == "" and budget.month == month):
            effective[key] = budget

    month_txns = [t for t in txns if t.category != CATEGORY_TRANSFER and start <= t.date <= end]
    by_cat: dict[str, list[Txn]] = defaultdict(list)
    for txn in month_txns:
        by_cat[resolve_spending_category(txn)].append(txn)

    ordered = sorted(
        effective.values(),
        key=lambda b: (0 if b.scope_type == BUDGET_SCOPE_TOTAL else 1, b.scope_key),
    )

    results: list[BudgetEvaluation] = []
    for budget in ordered:
        if budget.scope_type == BUDGET_SCOPE_TOTAL:
            matched = month_txns
            label = "总预算"
        elif budget.scope_type == BUDGET_SCOPE_CATEGORY:
            matched = by_cat.get(budget.scope_key, [])
            label = SPENDING_CATEGORY_LABELS.get(budget.scope_key, budget.scope_key)
        else:
            continue

        spent_cents = sum(t.amount_cents for t in matched)
        remaining_cents = budget.limit_cents - spent_cents
        if budget.limit_cents > 0:
            usage_bps = max(spent_cents, 0) * 10_000 // budget.limit_cents
        else:
            usage_bps = 10_000 if spent_cents > 0 else 0

        if spent_cents > budget.limit_cents:
            status = "over_budget"
        elif remaining_cents >= 0 and (
            (elapsed_bps <= 5_000 and usage_bps >= 7_500)
            or (usage_bps >= elapsed_bps + 2_000 and usage_bps >= 6_000)
        ):
            status = "pace_warning"
        else:
            status = "ok"

        daily_allowance_cents = max(remaining_cents, 0) // max(days_remaining, 1)
        results.append(
            BudgetEvaluation(
                budget_id=budget.budget_id,
                scope_type=budget.scope_type,
                scope_key=budget.scope_key,
                label=label,
                month=month,
                limit_cents=budget.limit_cents,
                spent_cents=spent_cents,
                remaining_cents=remaining_cents,
                usage_bps=usage_bps,
                elapsed_days=elapsed_days,
                total_days=total_days,
                days_remaining=days_remaining,
                daily_allowance_cents=daily_allowance_cents,
                status=status,
                evidence_txn_ids=tuple(t.key for t in matched),
            )
        )
    return results


def _refund_within_72h(charge: Txn, refund: Txn) -> bool:
    if charge.charged_at is not None and refund.charged_at is not None:
        return abs(charge.charged_at - refund.charged_at) <= REFUND_EXEMPT_WINDOW
    return abs((charge.date - refund.date).days) <= 3


def _within_24h(a: Txn, b: Txn) -> bool:
    if a.charged_at is not None and b.charged_at is not None:
        return abs(b.charged_at - a.charged_at) <= DUPLICATE_WINDOW
    return abs((b.date - a.date).days) <= 1


def detect_spending_anomalies(
    txns: list[Txn],
    *,
    month: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[SpendingAnomaly]:
    """检测三类消费异常：单笔大额离群、高频小额、24h 疑似重复扣款。"""
    non_transfer = [t for t in txns if t.category != CATEGORY_TRANSFER]
    if not non_transfer:
        return []

    if month is None and date_from is None and date_to is None:
        start = min(t.date for t in non_transfer)
        end = max(t.date for t in non_transfer)
    else:
        _, start, end = resolve_period(month=month, date_from=date_from, date_to=date_to)

    period_txns = [t for t in non_transfer if start <= t.date <= end]
    if not period_txns:
        return []

    anomalies: list[SpendingAnomaly] = []

    # 1) 单笔大额离群（按历史同类正消费中位数判定，至少 2 笔其他同类历史作基准）
    hist_by_cat: dict[str, list[Txn]] = defaultdict(list)
    for txn in non_transfer:
        if txn.amount_cents > 0:
            hist_by_cat[resolve_spending_category(txn)].append(txn)

    for txn in sorted(period_txns, key=lambda t: (t.date, t.key)):
        if txn.amount_cents < LARGE_OUTLIER_MIN_CENTS:
            continue
        cat = resolve_spending_category(txn)
        others = [h.amount_cents for h in hist_by_cat[cat] if h.key != txn.key]
        if len(others) < 2:
            continue
        others.sort()
        n = len(others)
        twice_median = others[(n - 1) // 2] + others[n // 2]
        if 2 * txn.amount_cents >= LARGE_OUTLIER_MULTIPLIER * twice_median:
            merchant = _txn_merchant(txn)
            cat_label = SPENDING_CATEGORY_LABELS.get(cat, "其他")
            median_cents = twice_median // 2
            anomalies.append(
                SpendingAnomaly(
                    kind="large_outlier",
                    severity=SEV_WARN,
                    merchant=merchant,
                    category=cat,
                    amount_cents=txn.amount_cents,
                    detail=(
                        f"{txn.date.isoformat()} {merchant} 单笔 {yuan(txn.amount_cents)} 元，"
                        f"达到「{cat_label}」同类历史中位（约 {yuan(median_cents)} 元）的 3 倍以上"
                    ),
                    evidence_txn_ids=(txn.key,),
                )
            )

    # 2) 高频小额（同商户本期 ≥8 笔正消费且净支出 ≥¥150）
    by_merchant: dict[str, list[Txn]] = defaultdict(list)
    for txn in period_txns:
        by_merchant[_txn_merchant(txn)].append(txn)

    for merchant, rows in sorted(by_merchant.items()):
        positives = [t for t in rows if t.amount_cents > 0]
        if len(positives) < FREQUENT_SMALL_MIN_COUNT:
            continue
        net_cents = sum(t.amount_cents for t in rows)
        gross_cents = sum(t.amount_cents for t in positives)
        if net_cents < FREQUENT_SMALL_MIN_CENTS:
            continue
        cat_counts = Counter(resolve_spending_category(t) for t in positives)
        cat = sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        avg_cents = gross_cents // len(positives)
        ordered_rows = sorted(rows, key=lambda t: (t.date, t.key))
        anomalies.append(
            SpendingAnomaly(
                kind="frequent_small",
                severity=SEV_INFO,
                merchant=merchant,
                category=cat,
                amount_cents=net_cents,
                detail=(
                    f"{merchant} 本期消费 {len(positives)} 笔，净支出 {yuan(net_cents)} 元"
                    f"（笔均 {yuan(avg_cents)} 元），疑似高频小额习惯支出"
                ),
                evidence_txn_ids=tuple(t.key for t in ordered_rows),
            )
        )

    # 3) 24h 疑似重复扣款（同商户同金额，72h 内同商户同金额退款豁免）
    window_start = start - timedelta(days=1)
    candidate_positives = sorted(
        (t for t in non_transfer if t.amount_cents > 0 and window_start <= t.date <= end),
        key=lambda t: (t.date, t.charged_at.time() if t.charged_at else time.min, t.key),
    )
    refunds = [t for t in non_transfer if t.amount_cents < 0]

    for i, a in enumerate(candidate_positives):
        for j in range(i + 1, len(candidate_positives)):
            b = candidate_positives[j]
            if (b.date - a.date).days > 1:
                break
            if not (start <= a.date <= end or start <= b.date <= end):
                continue
            if a.key == b.key or a.amount_cents != b.amount_cents:
                continue
            merchant = _txn_merchant(a)
            if merchant != _txn_merchant(b):
                continue
            if not _within_24h(a, b):
                continue
            if any(
                r.amount_cents == -a.amount_cents
                and _txn_merchant(r) == merchant
                and (_refund_within_72h(a, r) or _refund_within_72h(b, r))
                for r in refunds
            ):
                continue
            cat = resolve_spending_category(b)
            when_a = a.charged_at.isoformat(sep=" ") if a.charged_at else a.date.isoformat()
            when_b = b.charged_at.isoformat(sep=" ") if b.charged_at else b.date.isoformat()
            anomalies.append(
                SpendingAnomaly(
                    kind="duplicate_charge",
                    severity=SEV_HIGH,
                    merchant=merchant,
                    category=cat,
                    amount_cents=a.amount_cents,
                    detail=(
                        f"{merchant} 疑似 24 小时内重复扣款：{when_a} 与 {when_b} "
                        f"各扣 {yuan(a.amount_cents)} 元，72 小时内未见匹配退款"
                    ),
                    evidence_txn_ids=(a.key, b.key),
                )
            )

    anomalies.sort(
        key=lambda a: (_SEVERITY_RANK.get(a.severity, 9), -a.amount_cents, a.kind, a.merchant)
    )
    return anomalies


def evaluate_goals(
    txns: list[Txn],
    goals: list[SpendingGoal],
    *,
    today: date | None = None,
) -> list[GoalEvaluation]:
    """按实际净支出核对消费目标达成情况（不修改数据库）。"""
    ref_today = today or date.today()
    non_transfer = [t for t in txns if t.category != CATEGORY_TRANSFER]

    results: list[GoalEvaluation] = []
    for goal in goals:
        start, end = month_bounds(goal.month)
        target_cat = canonical_spending_category(goal.category) if goal.category else ""
        matched = [
            t
            for t in non_transfer
            if start <= t.date <= end
            and (not target_cat or resolve_spending_category(t) == target_cat)
        ]
        actual_cents = sum(t.amount_cents for t in matched)
        delta_cents = actual_cents - goal.target_cents

        if goal.status == GOAL_DROPPED:
            computed_status = GOAL_DROPPED
        elif actual_cents > goal.target_cents:
            computed_status = GOAL_MISSED
        elif ref_today > end:
            computed_status = GOAL_ACHIEVED
        else:
            computed_status = GOAL_ACTIVE

        label = "总支出" if not target_cat else SPENDING_CATEGORY_LABELS.get(target_cat, target_cat)
        results.append(
            GoalEvaluation(
                goal_id=goal.goal_id,
                month=goal.month,
                category=target_cat,
                label=label,
                title=goal.title,
                target_cents=goal.target_cents,
                actual_cents=actual_cents,
                delta_cents=delta_cents,
                stored_status=goal.status,
                computed_status=computed_status,
                evidence_txn_ids=tuple(t.key for t in matched),
            )
        )
    return results
