"""质询对话技能（AGENTS.md §5：idle 候选必须经质询确认才迁移状态）。

LLM 只负责问句措辞（main 模型）；答案 → 决定的映射是确定性代码。
未配置 LLM / 调用失败 → 确定性问句回退，流程不中断。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from ..auditor import pipeline, session
from ..config import Config, LLMNotConfiguredError
from ..llm import chat
from ..llm.client import LLMResponseError
from ..models import ACTION_CANCEL, Decision, Service
from . import Skill, register
from .unsub_guide import guide_text

QUESTION_FALLBACK = "最近一个月用过 {name} 吗？每期 {amount} 元，已连续扣费 {periods} 期。"


@dataclass(frozen=True)
class Target:
    service: Service
    periods: int
    reason: str


def find_targets(conn: sqlite3.Connection) -> list[Target]:
    """待质询：现行 idle_suspect 事件挂着的 active 服务，且尚无未放弃的决定。

    候选判定下沉到 pipeline.pending_idle_candidates，供 skills 与 report/check 共用，
    保持 report → skills 的反向依赖不存在（单一读数口径）。
    """
    return [
        Target(service=c.service, periods=c.periods, reason=c.reason)
        for c in pipeline.pending_idle_candidates(conn)
    ]


def map_answer(answer: str) -> str | None:
    """用户答案 → 质询结论（keep/cancel/investigate）；不识别的输入返回 None。"""
    a = answer.strip().lower()
    if a in ("1", "在用", "keep", "use"):
        return "keep"
    if a in ("2", "没用", "cancel"):
        return "cancel"
    if a in ("3", "不确定", "investigate"):
        return "investigate"
    return None


def question_for(
    cfg: Config,
    target: Target,
    *,
    llm_call: chat.ChatCall | None = None,
    conn: sqlite3.Connection | None = None,
) -> chat.InterrogationPrompt:
    """LLM 措辞问句；未配置/失败 → 确定性回退（选项永远固定三项）。"""
    fallback = chat.InterrogationPrompt(
        question=QUESTION_FALLBACK.format(
            name=target.service.name,
            amount=chat.yuan(target.service.amount_cents),
            periods=target.periods,
        ),
        options=list(chat.INTERROGATE_OPTIONS),
    )
    if llm_call is None:
        try:
            if conn is None:
                llm_call = chat.chat_call_from_config(cfg)
            else:
                from ..llm import costs

                llm_call = chat.chat_call_from_config(
                    cfg, on_usage=costs.make_sink(conn, "interrogate", cfg.llm_base_url)
                )
        except LLMNotConfiguredError:
            return fallback
    try:
        return chat.interrogation_prompt(
            llm_call,
            target.service.name,
            target.service.amount_cents,
            target.service.billing_period,
            target.periods,
        )
    except LLMResponseError:
        return fallback


def run(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    ask: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
    llm_call: chat.ChatCall | None = None,
    targets: list[Target] | None = None,
    today: date | None = None,
) -> list[Decision]:
    """逐条质询并落决定；返回本次记录的决定列表。

    非 TTY（`</dev/null`、cron）时 input() 抛 EOFError：提示后结束，退出码 0，
    绝不把裸 traceback 抛给用户（AGENTS.md §7.4）。
    """
    todo = find_targets(conn) if targets is None else list(targets)
    if not todo:
        say("没有待质询的订阅。")
        return []
    decisions: list[Decision] = []
    for t in todo:
        prompt = question_for(cfg, t, llm_call=llm_call, conn=conn)
        say(f"— {t.service.name}（{t.reason}）")
        try:
            answer = ask(f"{prompt.question}\n选项：1) 在用  2) 没用  3) 不确定\n请选择: ")
        except EOFError:
            say("无输入，跳过剩余质询。")
            break
        mapped = map_answer(answer)
        if mapped is None:
            say("未识别的答案，跳过。")
            continue
        dec = session.record_interrogation(conn, t.service.service_id, mapped, today=today)
        say(f"已记录决定：{dec.action}（#{dec.decision_id}，状态 {dec.status}）")
        if dec.action == ACTION_CANCEL:
            # P1-6：确认要退订 → 立刻给平台指引（知识库检索，引用可回溯）
            say("")
            say(guide_text(conn, cfg, t.service))
        decisions.append(dec)
    return decisions


register(Skill("interrogate", "质询对话：确认闲置订阅是否还在用", run))
