"""V5 月度消费体检技能：确定性汇总 + 环比 + 预算 + 异动 + 目标 + 可选 LLM 定性总结。

红线 §1.4：所有金额、占比、环比、预算与异常事实均由本地确定性函数计算（int 分）；
LLM 仅基于脱敏后的结构化事实生成定性体检总结与 3 条建议，不得编造新数字或投资理财建议。
未配置 LLM 或调用失败时，优雅降级为纯文本结构化月报。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date

from .. import db, mask
from ..config import Config, LLMNotConfiguredError
from ..llm import chat
from ..llm.client import LLMResponseError
from ..llm.prompts import MONTHLY_REVIEW_SYSTEM
from ..models import GOAL_ACHIEVED, GOAL_ACTIVE, GOAL_DROPPED, GOAL_MISSED, yuan
from ..spending import SpendingOverview, summarize_all_spending
from ..spending_rules import (
    BudgetEvaluation,
    GoalEvaluation,
    PeriodComparison,
    SpendingAnomaly,
    compare_periods,
    detect_spending_anomalies,
    evaluate_budgets,
    evaluate_goals,
)
from . import Skill, register

_BUDGET_STATUS_LABELS = {
    "ok": "正常",
    "pace_warning": "进度超前",
    "over_budget": "已超支",
}

_GOAL_STATUS_LABELS = {
    GOAL_ACTIVE: "进行中",
    GOAL_ACHIEVED: "已达成",
    GOAL_MISSED: "未达成",
    GOAL_DROPPED: "已放弃",
}


@dataclass(frozen=True)
class MonthlyReview:
    month: str
    overview: SpendingOverview
    comparison: PeriodComparison
    budgets: tuple[BudgetEvaluation, ...]
    anomalies: tuple[SpendingAnomaly, ...]
    goals: tuple[GoalEvaluation, ...]
    summary: str
    suggestions: tuple[str, ...]
    used_llm: bool


def _fmt_bps(bps: int) -> str:
    sign = "-" if bps < 0 else ""
    a = abs(bps)
    return f"{sign}{a // 100}.{a % 100:02d}%"


def _facts_for_llm(
    month: str,
    overview: SpendingOverview,
    comparison: PeriodComparison,
    budgets: list[BudgetEvaluation],
    anomalies: list[SpendingAnomaly],
    goals: list[GoalEvaluation],
) -> str:
    lines = [
        f"月份：{month}",
        f"总净支出：{yuan(overview.total_cents)} 元（总消费 {yuan(overview.gross_cents)} 元，"
        f"退款 {yuan(overview.refund_cents)} 元，共 {overview.purchases} 笔，"
        f"日均 {yuan(overview.daily_avg_cents)} 元）",
        f"较上月（{comparison.previous_label}）：{yuan(comparison.previous_total_cents)} 元 → "
        f"{yuan(comparison.current_total_cents)} 元（差额 {yuan(comparison.delta_cents)} 元）",
    ]
    if overview.categories:
        cats = "；".join(
            f"{c.label} {yuan(c.amount_cents)} 元（{_fmt_bps(c.share_bps)}，{c.purchases} 笔）"
            for c in overview.categories[:5]
        )
        lines.append(f"主要分类：{cats}")
    if comparison.significant_increases:
        inc = "；".join(
            f"{d.label} +{yuan(d.delta_cents)} 元"
            + (f"（+{_fmt_bps(d.change_bps)}）" if d.change_bps is not None else "")
            for d in comparison.significant_increases
        )
        lines.append(f"显著上涨分类：{inc}")
    if budgets:
        b_lines = "；".join(
            f"{b.label} 已用 {yuan(b.spent_cents)}/{yuan(b.limit_cents)} 元"
            f"（{_BUDGET_STATUS_LABELS.get(b.status, b.status)}）"
            for b in budgets
        )
        lines.append(f"预算执行：{b_lines}")
    if anomalies:
        a_lines = "；".join(
            f"{a.kind} {mask.llm_scrub(a.merchant)} {yuan(a.amount_cents)} 元"
            for a in anomalies[:5]
        )
        lines.append(f"消费异动：{a_lines}")
    if goals:
        g_lines = "；".join(
            f"{mask.llm_scrub(g.title)} 目标 {yuan(g.target_cents)} 元，"
            f"实际 {yuan(g.actual_cents)} 元"
            f"（{_GOAL_STATUS_LABELS.get(g.computed_status, g.computed_status)}）"
            for g in goals
        )
        lines.append(f"消费目标：{g_lines}")
    return "\n".join(lines)


def _offline_summary_and_suggestions(
    overview: SpendingOverview,
    comparison: PeriodComparison,
    budgets: list[BudgetEvaluation],
    anomalies: list[SpendingAnomaly],
) -> tuple[str, tuple[str, ...]]:
    if overview.purchases == 0 and overview.total_cents == 0:
        return (
            "本月暂无已导入的非转账消费记录。",
            ("请先通过 subhunter import 导入支付宝或微信账单，再查看月度消费体检。",),
        )

    top_cat = overview.categories[0] if overview.categories else None
    summary_parts = [f"本月净支出 {yuan(overview.total_cents)} 元"]
    if top_cat is not None:
        summary_parts.append(
            f"最大支出分类为「{top_cat.label}」（占比 {_fmt_bps(top_cat.share_bps)}）"
        )
    if comparison.previous_total_cents > 0 and comparison.change_bps is not None:
        direction = "增长" if comparison.delta_cents >= 0 else "下降"
        summary_parts.append(
            f"较上月{direction} {yuan(abs(comparison.delta_cents))} 元"
            f"（{_fmt_bps(abs(comparison.change_bps))}）"
        )
    summary = "，".join(summary_parts) + "。"

    suggestions: list[str] = []
    over_or_warn = [b for b in budgets if b.status in ("over_budget", "pace_warning")]
    if over_or_warn:
        names = "、".join(b.label for b in over_or_warn[:2])
        suggestions.append(f"优先收紧预算预警/超支项（{names}），按剩余日均可用额度控制弹性支出。")
    if comparison.significant_increases:
        inc_names = "、".join(d.label for d in comparison.significant_increases[:2])
        suggestions.append(f"核对环比显著上涨分类（{inc_names}），区分一次性刚需与可优化习惯支出。")
    if anomalies:
        kinds = {a.kind for a in anomalies}
        if "duplicate_charge" in kinds:
            suggestions.append(
                "发现疑似 24 小时内重复扣款，请尽快核对原始订单并按平台路径申请退款。"
            )
        elif "frequent_small" in kinds:
            suggestions.append("存在高频小额习惯支出，可设置每周频次上限或转化为下月消费目标。")
        elif "large_outlier" in kinds:
            suggestions.append(
                "存在单笔大额离群消费，确认是否为一次性刚需后再决定是否调整下月预算。"
            )
    if overview.unclassified > 0 and len(suggestions) < 3:
        suggestions.append(
            f"有 {overview.unclassified} 笔消费归类为「其他」，可通过分类纠正提高后续统计准确度。"
        )
    if not suggestions:
        suggestions.append("消费节奏总体平稳，可结合近 3 个月中位支出设定下月分类预算并持续复盘。")
    return summary, tuple(suggestions[:3])


def build_review(
    conn: sqlite3.Connection,
    cfg: Config,
    month: str | None = None,
    *,
    today: date | None = None,
    llm_call: chat.ChatCall | None = None,
) -> MonthlyReview:
    """计算月度消费体检（确定性事实 + 可选 LLM 定性总结）。"""
    ref_today = today or date.today()
    resolved_month = month or ref_today.strftime("%Y-%m")
    txns = db.load_txns(conn)
    overview = summarize_all_spending(txns, month=resolved_month, today=ref_today)
    comparison = compare_periods(txns, current_month=resolved_month)
    budgets = evaluate_budgets(
        txns, db.load_budgets(conn, month=resolved_month), resolved_month, today=ref_today
    )
    anomalies = detect_spending_anomalies(txns, month=resolved_month)
    goals = evaluate_goals(
        txns, db.load_spending_goals(conn, month=resolved_month), today=ref_today
    )

    offline_summary, offline_suggestions = _offline_summary_and_suggestions(
        overview, comparison, budgets, anomalies
    )

    active_call = llm_call
    if active_call is None:
        try:
            from ..llm import costs

            active_call = chat.chat_call_from_config(
                cfg, on_usage=costs.make_sink(conn, "monthly_review", cfg.llm_base_url)
            )
        except LLMNotConfiguredError:
            active_call = None

    summary = offline_summary
    suggestions = offline_suggestions
    used_llm = False

    if active_call is not None:
        facts = _facts_for_llm(resolved_month, overview, comparison, budgets, anomalies, goals)
        messages = [
            {"role": "system", "content": MONTHLY_REVIEW_SYSTEM},
            {"role": "user", "content": facts},
        ]
        try:
            data = active_call(messages)
            llm_summary = data.get("summary")
            llm_suggestions = data.get("suggestions")
            if (
                isinstance(llm_summary, str)
                and llm_summary.strip()
                and isinstance(llm_suggestions, list)
            ):
                cleaned = tuple(
                    s.strip() for s in llm_suggestions if isinstance(s, str) and s.strip()
                )[:3]
                if cleaned:
                    summary = llm_summary.strip()
                    suggestions = cleaned
                    used_llm = True
        except LLMResponseError:
            pass

    return MonthlyReview(
        month=resolved_month,
        overview=overview,
        comparison=comparison,
        budgets=tuple(budgets),
        anomalies=tuple(anomalies),
        goals=tuple(goals),
        summary=summary,
        suggestions=suggestions,
        used_llm=used_llm,
    )


def render_review(review: MonthlyReview) -> str:
    """将 MonthlyReview 渲染为纯文本月度消费体检报告。"""
    ov = review.overview
    cmp = review.comparison
    lines = [
        f"月度消费体检报告（{review.month}）",
        f"- 总净支出：{yuan(ov.total_cents)} 元（消费 {yuan(ov.gross_cents)} 元，"
        f"退款 {yuan(ov.refund_cents)} 元，共 {ov.purchases} 笔，"
        f"日均 {yuan(ov.daily_avg_cents)} 元）",
    ]
    if cmp.previous_total_cents > 0 and cmp.change_bps is not None:
        sign = "+" if cmp.delta_cents >= 0 else ""
        lines.append(
            f"- 环比上月（{cmp.previous_label}）：{yuan(cmp.previous_total_cents)} 元 → "
            f"{yuan(cmp.current_total_cents)} 元（{sign}{yuan(cmp.delta_cents)} 元，"
            f"{sign}{_fmt_bps(cmp.change_bps)}）"
        )
    else:
        lines.append(
            f"- 环比上月（{cmp.previous_label}）：上月净支出 {yuan(cmp.previous_total_cents)} 元"
        )

    lines.append("")
    lines.append("分类结构：")
    if ov.categories:
        for c in ov.categories:
            lines.append(
                f"- {c.label}：{yuan(c.amount_cents)} 元（占比 {_fmt_bps(c.share_bps)}，"
                f"{c.purchases} 笔，笔均 {yuan(c.avg_ticket_cents)} 元）"
            )
    else:
        lines.append("- 本月暂无消费记录。")

    if cmp.significant_increases:
        lines.append("")
        lines.append("环比显著上涨（≥30% 且 ≥100.00 元）：")
        for d in cmp.significant_increases:
            pct = f"，+{_fmt_bps(d.change_bps)}" if d.change_bps is not None else ""
            lines.append(
                f"- {d.label}：{yuan(d.previous_cents)} 元 → {yuan(d.current_cents)} 元"
                f"（+{yuan(d.delta_cents)} 元{pct}）"
            )

    if review.budgets:
        lines.append("")
        lines.append("预算进度：")
        for b in review.budgets:
            st = _BUDGET_STATUS_LABELS.get(b.status, b.status)
            lines.append(
                f"- {b.label}：{yuan(b.spent_cents)} / {yuan(b.limit_cents)} 元"
                f"（{_fmt_bps(b.usage_bps)}，{st}，"
                f"剩余日均可用 {yuan(b.daily_allowance_cents)} 元）"
            )

    if review.anomalies:
        lines.append("")
        lines.append("消费异动：")
        for a in review.anomalies:
            lines.append(f"- [{a.severity}] {a.detail}")

    if review.goals:
        lines.append("")
        lines.append("消费目标复盘：")
        for g in review.goals:
            st = _GOAL_STATUS_LABELS.get(g.computed_status, g.computed_status)
            lines.append(
                f"- {g.title}（{g.label}）：目标 {yuan(g.target_cents)} 元，"
                f"实际 {yuan(g.actual_cents)} 元（{st}）"
            )

    lines.append("")
    mode = "LLM 定性总结" if review.used_llm else "离线体检总结（未配置 LLM，基于本地规则）"
    lines.append(f"{mode}：")
    lines.append(f"- {review.summary}")
    lines.append("可执行建议：")
    for idx, suggestion in enumerate(review.suggestions, start=1):
        lines.append(f"- {idx}. {suggestion}")
    lines.append("[来源: knowledge/budgeting.md#预算超前预警与月度复盘]")
    return "\n".join(lines)


def run(
    conn: sqlite3.Connection,
    cfg: Config,
    month: str | None = None,
    *,
    today: date | None = None,
    llm_call: chat.ChatCall | None = None,
) -> str:
    """运行月度消费体检技能并返回纯文本报告。"""
    return render_review(build_review(conn, cfg, month=month, today=today, llm_call=llm_call))


register(Skill("monthly_review", "月度消费体检：分类结构 + 环比 + 预算 + 异动 + 消费建议", run))
