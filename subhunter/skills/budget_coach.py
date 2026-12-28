"""V5 预算规划教练技能：近 3 月分类中位数（int 分）+ 预算原则 → 保守/平衡两档方案。

纯本地确定性计算，默认只读不写库；仅在调用方显式传入 confirmed=True 与 apply_tier 时才落库。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date

from .. import db, knowledge
from ..config import Config
from ..models import BUDGET_SCOPE_CATEGORY, BUDGET_SCOPE_TOTAL, CATEGORY_TRANSFER, Budget, yuan
from ..spending import SPENDING_CATEGORY_LABELS, summarize_all_spending
from ..spending_rules import previous_month_key
from . import Skill, register

CONSERVATIVE_PCT = 85  # 保守档：中位支出 × 85%
BALANCED_PCT = 100  # 平衡档：中位支出 × 100%

_BUDGETING_FILE = "budgeting.md"
_BUDGETING_SECTION = "月度预算分配原则"


@dataclass(frozen=True)
class CategoryBudgetProposal:
    category: str
    label: str
    median_cents: int
    conservative_cents: int
    balanced_cents: int
    months_sampled: int


@dataclass(frozen=True)
class BudgetPlan:
    month: str
    sample_months: tuple[str, ...]
    total_median_cents: int
    total_conservative_cents: int
    total_balanced_cents: int
    categories: tuple[CategoryBudgetProposal, ...]
    principles_excerpt: str
    citations: tuple[str, ...]
    summary_text: str


def _int_median(values: list[int]) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    n = len(ordered)
    return (ordered[(n - 1) // 2] + ordered[n // 2]) // 2


def _select_sample_months(txns: list, target_month: str) -> tuple[str, ...]:
    """选取用于预算基线的近 3 个月（优先严格早于 target_month 且有数据的月份）。"""
    active_months = sorted(
        {t.date.strftime("%Y-%m") for t in txns if t.category != CATEGORY_TRANSFER}
    )
    prior_candidates = [
        previous_month_key(previous_month_key(previous_month_key(target_month))),
        previous_month_key(previous_month_key(target_month)),
        previous_month_key(target_month),
    ]
    prior_with_data = [m for m in prior_candidates if m in active_months]
    if prior_with_data:
        return tuple(prior_with_data)
    earlier = [m for m in active_months if m < target_month]
    if earlier:
        return tuple(earlier[-3:])
    if target_month in active_months:
        return (target_month,)
    return ()


def propose_budgets(
    conn: sqlite3.Connection,
    cfg: Config,
    month: str | None = None,
    *,
    today: date | None = None,
) -> BudgetPlan:
    """生成保守档（~85%）与平衡档（~100%）月度预算建议，绝不写库。"""
    ref_today = today or date.today()
    target_month = month or ref_today.strftime("%Y-%m")
    txns = db.load_txns(conn)
    sample_months = _select_sample_months(txns, target_month)

    overviews = {m: summarize_all_spending(txns, month=m, today=ref_today) for m in sample_months}

    cat_series: dict[str, list[int]] = {}
    all_cats = sorted(
        {c.category for ov in overviews.values() for c in ov.categories if c.amount_cents > 0}
    )
    for cat in all_cats:
        series: list[int] = []
        for m in sample_months:
            cat_map = {c.category: max(c.amount_cents, 0) for c in overviews[m].categories}
            series.append(cat_map.get(cat, 0))
        cat_series[cat] = series

    proposals: list[CategoryBudgetProposal] = []
    for cat, series in cat_series.items():
        median = _int_median(series)
        if median <= 0:
            continue
        proposals.append(
            CategoryBudgetProposal(
                category=cat,
                label=SPENDING_CATEGORY_LABELS.get(cat, "其他"),
                median_cents=median,
                conservative_cents=median * CONSERVATIVE_PCT // 100,
                balanced_cents=median * BALANCED_PCT // 100,
                months_sampled=len(sample_months),
            )
        )
    proposals.sort(key=lambda p: (-p.median_cents, p.category))

    total_series = [max(overviews[m].total_cents, 0) for m in sample_months]
    total_median = _int_median(total_series)
    total_conservative = total_median * CONSERVATIVE_PCT // 100
    total_balanced = total_median * BALANCED_PCT // 100

    principles = knowledge.section_body(cfg.knowledge_dir, _BUDGETING_FILE, _BUDGETING_SECTION)
    citations: list[str] = []
    if principles:
        citations.append(f"[来源: knowledge/{_BUDGETING_FILE}#{_BUDGETING_SECTION}]")
    else:
        hits = knowledge.search(conn, cfg.knowledge_dir, "预算分配原则", limit=1)
        if hits:
            principles = hits[0].body
            citations.append(hits[0].citation)
        else:
            principles = "参考近 3 个月同分类中位支出：保守档约 85%，平衡档约 100%。"

    lines = [f"月度预算建议（目标月 {target_month}）"]
    if not sample_months:
        lines.append("- 暂无历史消费记录，请先导入账单后再生成预算方案。")
    else:
        lines.append(f"- 统计基线月份：{'、'.join(sample_months)}（共 {len(sample_months)} 个月）")
        lines.append(
            f"- 总预算建议：中位 {yuan(total_median)} 元｜"
            f"保守档（85%）{yuan(total_conservative)} 元｜"
            f"平衡档（100%）{yuan(total_balanced)} 元"
        )
        for p in proposals:
            lines.append(
                f"- {p.label}（{p.category}）：中位 {yuan(p.median_cents)} 元｜"
                f"保守 {yuan(p.conservative_cents)} 元｜平衡 {yuan(p.balanced_cents)} 元"
            )
    if citations:
        lines.append(" ".join(citations))
    lines.append("提示：以上方案尚未写入数据库，确认档位后再落库生效。")

    return BudgetPlan(
        month=target_month,
        sample_months=sample_months,
        total_median_cents=total_median,
        total_conservative_cents=total_conservative,
        total_balanced_cents=total_balanced,
        categories=tuple(proposals),
        principles_excerpt=principles,
        citations=tuple(citations),
        summary_text="\n".join(lines),
    )


def apply_plan(
    conn: sqlite3.Connection,
    plan: BudgetPlan,
    tier: str,
    *,
    confirmed: bool = False,
    as_template: bool = False,
) -> list[Budget]:
    """将已确认的预算方案写入 budgets 表；未确认时拒绝写库。"""
    if not confirmed:
        raise ValueError("写入预算需要用户明确确认（confirmed=True）")
    if tier not in ("conservative", "balanced"):
        raise ValueError(f"未知预算档位：{tier!r}（可选：conservative、balanced）")
    target_month = "" if as_template else plan.month
    total_limit = (
        plan.total_conservative_cents if tier == "conservative" else plan.total_balanced_cents
    )
    saved: list[Budget] = []
    if total_limit > 0:
        saved.append(db.upsert_budget(conn, BUDGET_SCOPE_TOTAL, "", target_month, total_limit))
    for item in plan.categories:
        limit = item.conservative_cents if tier == "conservative" else item.balanced_cents
        if limit > 0:
            saved.append(
                db.upsert_budget(conn, BUDGET_SCOPE_CATEGORY, item.category, target_month, limit)
            )
    return saved


def run(
    conn: sqlite3.Connection,
    cfg: Config,
    month: str | None = None,
    *,
    today: date | None = None,
    apply_tier: str | None = None,
    confirmed: bool = False,
) -> BudgetPlan:
    """计算预算建议方案；仅当 apply_tier 与 confirmed=True 同时显式传入时才落库。"""
    plan = propose_budgets(conn, cfg, month=month, today=today)
    if apply_tier is not None and confirmed:
        apply_plan(conn, plan, apply_tier, confirmed=True)
    return plan


register(Skill("budget_coach", "预算教练：近 3 月中位支出生成保守/平衡预算方案", run))
