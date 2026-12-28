"""Deterministic spending summaries, separate from subscription findings."""

from __future__ import annotations

import calendar
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from .merchant_profile import product_key, profile_merchant
from .models import (
    CATEGORY_TRANSFER,
    PERIOD_ANNUAL,
    PERIOD_QUARTERLY,
    PERIOD_SEMIANNUAL,
    PERIOD_WEEKLY,
    SPENDING_CATEGORIES,
    Service,
    Txn,
)

CATEGORY_LABELS = {
    "food": "餐饮与外卖",
    "dining": "餐饮与外卖",
    "shopping": "购物",
    "transport": "交通出行",
    "groceries": "日用与商超",
    "health": "医疗健康",
    "education": "教育",
    "entertainment": "休闲娱乐",
    "media": "影音",
    "ai": "AI 服务",
    "software": "软件",
    "cloud": "云服务",
    "other": "其他／待分类",
    "unknown": "其他／待分类",
}

SPENDING_CATEGORY_LABELS: dict[str, str] = {
    "food": "餐饮外卖",
    "groceries": "日用商超",
    "shopping": "购物",
    "transport": "交通出行",
    "housing": "居住水电",
    "entertainment": "休闲影音",
    "health": "医疗健康",
    "education": "学习教育",
    "digital_service": "数字服务",
    "other": "其他",
}

_CATEGORY_ALIASES: dict[str, str] = {
    "dining": "food",
    "餐饮": "food",
    "餐饮美食": "food",
    "餐饮外卖": "food",
    "日用百货": "groceries",
    "日用商超": "groceries",
    "购物": "shopping",
    "交通出行": "transport",
    "居住水电": "housing",
    "media": "entertainment",
    "休闲娱乐": "entertainment",
    "休闲影音": "entertainment",
    "医疗健康": "health",
    "教育": "education",
    "学习教育": "education",
    "ai": "digital_service",
    "software": "digital_service",
    "cloud": "digital_service",
    "subscription": "digital_service",
    "数字服务": "digital_service",
    "unknown": "other",
    "其他": "other",
}

_VALID_SPENDING_CATEGORIES = frozenset(SPENDING_CATEGORIES)
_MONTH_RE = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")


def canonical_spending_category(raw: str | None) -> str:
    """将历史/原始类别码归一到 V5 个人消费 10 类。"""
    if raw is None:
        return "other"
    key = raw.strip().casefold()
    if not key:
        return "other"
    if key in _VALID_SPENDING_CATEGORIES:
        return key
    return _CATEGORY_ALIASES.get(key, "other")


def resolve_spending_category(txn: Txn) -> str:
    """优先使用交易自带类别，缺失时回退到本地商户画像规则。"""
    if txn.category and txn.category.strip():
        return canonical_spending_category(txn.category)
    return canonical_spending_category(profile_merchant([txn]).category)


def month_bounds(month: str) -> tuple[date, date]:
    """YYYY-MM → (该月首日, 该月末日)。"""
    match = _MONTH_RE.fullmatch(month)
    if not match:
        raise ValueError(f"月份格式应为 YYYY-MM：{month!r}")
    year, mon = int(match.group(1)), int(match.group(2))
    return date(year, mon, 1), date(year, mon, calendar.monthrange(year, mon)[1])


def resolve_period(
    *,
    month: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    today: date | None = None,
) -> tuple[str, date, date]:
    """解析统计区间；返回 (period_label, start, end)。"""
    ref_today = today or date.today()
    if date_from is not None or date_to is not None:
        end = date_to or ref_today
        start = date_from or date(end.year, end.month, 1)
        if start > end:
            raise ValueError("date_from 不能晚于 date_to")
        label = month or f"{start.isoformat()}..{end.isoformat()}"
        return label, start, end
    resolved_month = month or ref_today.strftime("%Y-%m")
    start, end = month_bounds(resolved_month)
    return resolved_month, start, end


# 周期 → 一期覆盖的月数（潜在月支出 KPI 用；整除避免 float，红线 §1.5）
_MONTHS_PER_PERIOD = {
    PERIOD_QUARTERLY: 3,
    PERIOD_SEMIANNUAL: 6,
    PERIOD_ANNUAL: 12,
}


def monthly_cents(s: Service) -> int:
    """把一期金额折算成月支出（int 分）。"""
    if s.billing_period == "unknown":
        return 0  # 仅为保留用户决定的历史身份，不能继续计为订阅月费。
    if s.billing_period == PERIOD_WEEKLY:
        return s.amount_cents * 52 // 12
    months = _MONTHS_PER_PERIOD.get(s.billing_period, 1)
    return s.amount_cents // months


@dataclass(frozen=True)
class SpendingRow:
    name: str
    amount_cents: int
    purchases: int
    evidence: tuple[str, ...]
    kind: str = ""
    reason: str = ""


@dataclass(frozen=True)
class SpendingSummary:
    month: str
    total_cents: int
    merchants: tuple[SpendingRow, ...]
    frequency: tuple[SpendingRow, ...]
    categories: tuple[SpendingRow, ...]
    unclassified: int


@dataclass(frozen=True)
class CategoryBreakdown:
    category: str
    label: str
    amount_cents: int
    gross_cents: int
    refund_cents: int
    purchases: int
    share_bps: int
    avg_ticket_cents: int
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class SpendingOverview:
    period_label: str
    date_from: date
    date_to: date
    total_cents: int
    gross_cents: int
    refund_cents: int
    purchases: int
    daily_avg_cents: int
    unclassified: int
    categories: tuple[CategoryBreakdown, ...]
    merchants: tuple[SpendingRow, ...]
    frequency: tuple[SpendingRow, ...]


def summarize_spending(
    txns: list[Txn], month: str | None = None, *, include_all: bool = False
) -> SpendingSummary:
    """Rank non-subscription net spending; refunds reduce totals, never purchase count."""
    month = month or date.today().strftime("%Y-%m")
    groups: dict[str, list[Txn]] = defaultdict(list)
    for txn in txns:
        if txn.category == CATEGORY_TRANSFER or txn.date.strftime("%Y-%m") != month:
            continue
        if not include_all and product_key(txn):
            continue
        name = txn.merchant_counterparty or txn.merchant_canonical or txn.merchant_raw
        groups[name].append(txn)
    merchants: list[SpendingRow] = []
    categories: dict[str, list[Txn]] = defaultdict(list)
    unknown = 0
    for name, rows in groups.items():
        profile = profile_merchant(rows)
        purchases = sum(t.amount_cents > 0 for t in rows)
        if profile.kind == "unknown":
            unknown += purchases
        label = CATEGORY_LABELS.get(profile.category or "other", "其他／待分类")
        categories[label].extend(rows)
        merchants.append(
            SpendingRow(
                name,
                sum(t.amount_cents for t in rows),
                purchases,
                tuple(t.key for t in rows),
                profile.kind,
                profile.reason,
            )
        )
    category_rows = tuple(
        sorted(
            (
                SpendingRow(
                    name,
                    sum(t.amount_cents for t in rows),
                    sum(t.amount_cents > 0 for t in rows),
                    tuple(t.key for t in rows),
                )
                for name, rows in categories.items()
            ),
            key=lambda row: (-row.amount_cents, row.name),
        )
    )
    return SpendingSummary(
        month,
        sum(row.amount_cents for row in merchants),
        tuple(sorted(merchants, key=lambda row: (-row.amount_cents, row.name))),
        tuple(sorted(merchants, key=lambda row: (-row.purchases, -row.amount_cents, row.name))),
        category_rows,
        unknown,
    )


def summarize_all_spending(
    txns: list[Txn],
    *,
    month: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    today: date | None = None,
) -> SpendingOverview:
    """全量非转账净消费汇总（int 分）；含订阅/按量/日常消费，退款冲减总额不计笔数。"""
    ref_today = today or date.today()
    period_label, start, end = resolve_period(
        month=month, date_from=date_from, date_to=date_to, today=ref_today
    )

    by_category: dict[str, list[Txn]] = defaultdict(list)
    by_merchant: dict[str, list[tuple[Txn, str]]] = defaultdict(list)

    total_cents = 0
    gross_cents = 0
    refund_cents = 0
    purchases = 0
    unclassified = 0

    for txn in txns:
        if txn.category == CATEGORY_TRANSFER:
            continue
        if not (start <= txn.date <= end):
            continue
        cat = resolve_spending_category(txn)
        by_category[cat].append(txn)
        merchant_name = txn.merchant_canonical or txn.merchant_raw or "未知商户"
        by_merchant[merchant_name].append((txn, cat))

        total_cents += txn.amount_cents
        if txn.amount_cents > 0:
            gross_cents += txn.amount_cents
            purchases += 1
            if cat == "other":
                unclassified += 1
        elif txn.amount_cents < 0:
            refund_cents += -txn.amount_cents

    total_days = (end - start).days + 1
    if start <= ref_today <= end:
        elapsed_days = (ref_today - start).days + 1
    else:
        elapsed_days = total_days
    elapsed_days = max(elapsed_days, 1)
    daily_avg_cents = total_cents // elapsed_days

    cat_rows: list[CategoryBreakdown] = []
    for cat, rows in by_category.items():
        c_net = sum(t.amount_cents for t in rows)
        c_gross = sum(t.amount_cents for t in rows if t.amount_cents > 0)
        c_refund = sum(-t.amount_cents for t in rows if t.amount_cents < 0)
        c_purchases = sum(1 for t in rows if t.amount_cents > 0)
        share_bps = max(c_net, 0) * 10_000 // total_cents if total_cents > 0 else 0
        avg_ticket = c_gross // c_purchases if c_purchases else 0
        cat_rows.append(
            CategoryBreakdown(
                category=cat,
                label=SPENDING_CATEGORY_LABELS.get(cat, "其他"),
                amount_cents=c_net,
                gross_cents=c_gross,
                refund_cents=c_refund,
                purchases=c_purchases,
                share_bps=share_bps,
                avg_ticket_cents=avg_ticket,
                evidence=tuple(t.key for t in rows),
            )
        )
    cat_rows.sort(key=lambda r: (-r.amount_cents, r.category))

    merchant_rows: list[SpendingRow] = []
    for name, items in by_merchant.items():
        rows = [t for t, _ in items]
        cat_totals: dict[str, int] = defaultdict(int)
        for t, cat in items:
            cat_totals[cat] += max(t.amount_cents, 0)
        primary_cat = max(cat_totals.items(), key=lambda kv: (kv[1], kv[0]))[0]
        merchant_rows.append(
            SpendingRow(
                name=name,
                amount_cents=sum(t.amount_cents for t in rows),
                purchases=sum(1 for t in rows if t.amount_cents > 0),
                evidence=tuple(t.key for t in rows),
                kind=primary_cat,
                reason=SPENDING_CATEGORY_LABELS.get(primary_cat, "其他"),
            )
        )

    return SpendingOverview(
        period_label=period_label,
        date_from=start,
        date_to=end,
        total_cents=total_cents,
        gross_cents=gross_cents,
        refund_cents=refund_cents,
        purchases=purchases,
        daily_avg_cents=daily_avg_cents,
        unclassified=unclassified,
        categories=tuple(cat_rows),
        merchants=tuple(sorted(merchant_rows, key=lambda r: (-r.amount_cents, r.name))),
        frequency=tuple(
            sorted(merchant_rows, key=lambda r: (-r.purchases, -r.amount_cents, r.name))
        ),
    )
