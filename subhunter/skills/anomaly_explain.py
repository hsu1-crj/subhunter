"""V5 消费异动核对技能：针对大额离群、高频小额、重复扣款与环比暴涨生成核对问句。

只读分析，不直接改写数据库；输出结构化核对项与建议后续动作
（spending_goal / reclassify_merchant），供对话 Agent 或 UI 引导用户确认。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date

from .. import db, mask
from ..config import Config, LLMNotConfiguredError
from ..llm import chat
from ..llm.client import LLMResponseError
from ..llm.prompts import ANOMALY_EXPLAIN_SYSTEM
from ..models import yuan
from ..spending import SPENDING_CATEGORY_LABELS
from ..spending_rules import (
    PeriodComparison,
    PeriodDelta,
    SpendingAnomaly,
    compare_periods,
    detect_spending_anomalies,
)
from . import Skill, register

HABIT_OPTIONS = ("一次性刚需", "可优化习惯支出", "分类有误需纠错")
DUPLICATE_OPTIONS = ("确实重复扣款", "正常多次消费", "已退款或待核对")


@dataclass(frozen=True)
class AnomalyCheckIn:
    source_kind: str
    subject: str
    category: str
    amount_cents: int
    question: str
    options: tuple[str, ...]
    suggested_actions: tuple[str, ...]
    evidence_txn_ids: tuple[str, ...]


def _fallback_question_for_anomaly(
    anomaly: SpendingAnomaly,
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    label = SPENDING_CATEGORY_LABELS.get(anomaly.category, "其他")
    if anomaly.kind == "large_outlier":
        return (
            f"「{anomaly.merchant}」在「{label}」产生单笔 {yuan(anomaly.amount_cents)} 元大额支出，"
            "这是一次性刚需（如看病/换设备），还是需要纳入后续预算控制的支出？",
            HABIT_OPTIONS,
            ("spending_goal", "reclassify_merchant"),
        )
    if anomaly.kind == "frequent_small":
        return (
            f"「{anomaly.merchant}」本期高频消费累计 {yuan(anomaly.amount_cents)} 元，"
            "是否属于可优化的习惯支出（可设下月目标），或商户分类有误？",
            HABIT_OPTIONS,
            ("spending_goal", "reclassify_merchant"),
        )
    if anomaly.kind == "duplicate_charge":
        return (
            f"「{anomaly.merchant}」24 小时内出现两笔 {yuan(anomaly.amount_cents)} 元相同扣款，"
            "请核对是否为重复扣费（可查看退款申诉指引）或正常多次消费？",
            DUPLICATE_OPTIONS,
            ("export_guide", "reclassify_merchant"),
        )
    return (
        f"「{anomaly.merchant}」产生 {yuan(anomaly.amount_cents)} 元消费异动，"
        "属于一次性刚需还是可优化习惯支出？",
        HABIT_OPTIONS,
        ("spending_goal", "reclassify_merchant"),
    )


def _fallback_question_for_increase(delta: PeriodDelta) -> str:
    pct = ""
    if delta.change_bps is not None:
        pct = f"（+{delta.change_bps // 100}.{delta.change_bps % 100:02d}%）"
    return (
        f"「{delta.label}」本月较上月多花 {yuan(delta.delta_cents)} 元{pct}，"
        "主要是因为一次性刚需，还是需要设一个消费目标来控制习惯支出？"
    )


def _maybe_rephrase(
    llm_call: chat.ChatCall | None,
    *,
    kind: str,
    subject: str,
    amount_cents: int,
    fallback: str,
) -> str:
    if llm_call is None:
        return fallback
    messages = [
        {"role": "system", "content": ANOMALY_EXPLAIN_SYSTEM},
        {
            "role": "user",
            "content": (
                f"异动类型：{kind}\n对象：{mask.llm_scrub(subject)}\n金额：{yuan(amount_cents)} 元"
            ),
        },
    ]
    try:
        data = llm_call(messages)
        q = data.get("question")
        if isinstance(q, str) and q.strip():
            return q.strip()
    except LLMResponseError:
        pass
    return fallback


def build_checkins(
    anomalies: list[SpendingAnomaly],
    comparison: PeriodComparison | None = None,
    *,
    llm_call: chat.ChatCall | None = None,
) -> list[AnomalyCheckIn]:
    """把异动与环比暴涨项转为结构化核对问句与建议动作。"""
    items: list[AnomalyCheckIn] = []
    for anomaly in anomalies:
        fallback_q, options, actions = _fallback_question_for_anomaly(anomaly)
        question = _maybe_rephrase(
            llm_call,
            kind=anomaly.kind,
            subject=anomaly.merchant,
            amount_cents=anomaly.amount_cents,
            fallback=fallback_q,
        )
        items.append(
            AnomalyCheckIn(
                source_kind=anomaly.kind,
                subject=anomaly.merchant,
                category=anomaly.category,
                amount_cents=anomaly.amount_cents,
                question=question,
                options=options,
                suggested_actions=actions,
                evidence_txn_ids=anomaly.evidence_txn_ids,
            )
        )

    if comparison is not None:
        for inc in comparison.significant_increases:
            fallback_q = _fallback_question_for_increase(inc)
            question = _maybe_rephrase(
                llm_call,
                kind="significant_increase",
                subject=inc.label,
                amount_cents=inc.delta_cents,
                fallback=fallback_q,
            )
            items.append(
                AnomalyCheckIn(
                    source_kind="significant_increase",
                    subject=inc.label,
                    category=inc.category,
                    amount_cents=inc.delta_cents,
                    question=question,
                    options=HABIT_OPTIONS,
                    suggested_actions=("spending_goal", "reclassify_merchant"),
                    evidence_txn_ids=(),
                )
            )
    return items


def render_checkins(items: list[AnomalyCheckIn]) -> str:
    """将核对问句列表渲染为纯文本。"""
    if not items:
        return "本期未检测到需要核对的消费异动或显著环比上涨。"
    lines = ["消费异动核对清单："]
    for idx, item in enumerate(items, start=1):
        opts = " / ".join(item.options)
        acts = "、".join(item.suggested_actions)
        lines.append(f"- {idx}. [{item.source_kind}] {item.question}")
        lines.append(f"  可选项：{opts}｜建议后续动作：{acts}")
    return "\n".join(lines)


def run(
    conn: sqlite3.Connection,
    cfg: Config,
    month: str | None = None,
    *,
    today: date | None = None,
    anomalies: list[SpendingAnomaly] | None = None,
    comparison: PeriodComparison | None = None,
    llm_call: chat.ChatCall | None = None,
) -> list[AnomalyCheckIn]:
    """检测并生成本月消费异动与显著上涨的核对问句（只读）。"""
    ref_today = today or date.today()
    resolved_month = month or ref_today.strftime("%Y-%m")
    if anomalies is None or comparison is None:
        txns = db.load_txns(conn)
        if anomalies is None:
            anomalies = detect_spending_anomalies(txns, month=resolved_month)
        if comparison is None:
            comparison = compare_periods(txns, current_month=resolved_month)

    active_call = llm_call
    if active_call is None:
        try:
            from ..llm import costs

            active_call = chat.chat_call_from_config(
                cfg, on_usage=costs.make_sink(conn, "anomaly_explain", cfg.llm_base_url)
            )
        except LLMNotConfiguredError:
            active_call = None

    return build_checkins(anomalies, comparison, llm_call=active_call)


register(Skill("anomaly_explain", "消费异动核对：区分一次性刚需与习惯支出并给出后续动作", run))
