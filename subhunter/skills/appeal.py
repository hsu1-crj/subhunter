"""申诉话术技能：LLM（main 模型）生成 + 知识库引用；证据来自 audit_events。

LLM 未配置/调用失败 → 确定性模板（明确标注），流程不中断。
无论哪条路径，末尾都附知识库 `[来源: ...]` 引用（可回溯）。
"""

from __future__ import annotations

import sqlite3

from .. import db, knowledge
from ..config import Config, LLMNotConfiguredError
from ..llm import chat
from ..llm.client import LLMResponseError
from ..models import (
    KIND_DUPLICATE_CHARGE,
    KIND_IDLE_SUSPECT,
    KIND_LABELS,
    KIND_POST_CANCELLATION_CHARGE,
    KIND_PRICE_HIKE,
    AuditEvent,
    Service,
)
from . import Skill, register

# 同一服务多类事件时，申诉取最相关的一类
_KIND_PRIORITY = (
    KIND_POST_CANCELLATION_CHARGE,
    KIND_DUPLICATE_CHARGE,
    KIND_PRICE_HIKE,
    KIND_IDLE_SUSPECT,
)

_TEMPLATES = {
    KIND_POST_CANCELLATION_CHARGE: (
        "您好，我此前已取消该订阅，但于 {dates} 合计仍被扣费 {amount} 元。"
        "请核对并退还该笔款项，同时确保自动续费代扣已关闭。谢谢。"
    ),
    KIND_DUPLICATE_CHARGE: (
        "您好，该订阅于 {dates} 出现重复扣费（合计 {amount} 元）。请退还被重复扣取的款项。谢谢。"
    ),
    KIND_PRICE_HIKE: (
        "您好，该订阅本期扣费 {amount} 元（{dates}）较此前上涨且未获显著通知。"
        "请核实价格变更并协助退订或退还差额。谢谢。"
    ),
    KIND_IDLE_SUSPECT: (
        "您好，我想确认该订阅 {dates} 的扣费（{amount} 元）并申请退订，"
        "请告知如何停止自动续费。谢谢。"
    ),
}
_DEFAULT_TEMPLATE = "您好，请核对该订阅 {dates} 的扣费 {amount} 元并协助退订。谢谢。"


def pick_event(conn: sqlite3.Connection, service_id: int) -> AuditEvent | None:
    """该服务最相关的证据事件（优先级见 _KIND_PRIORITY）。"""
    events = db.load_events(conn, service_id=service_id)
    for kind in _KIND_PRIORITY:
        hits = [e for e in events if e.kind == kind]
        if hits:
            return hits[-1]
    return events[-1] if events else None


def _charge_context(
    conn: sqlite3.Connection, service: Service, event: AuditEvent | None
) -> tuple[int, list[str]]:
    """(申诉金额, 扣费日期)。

    - price_hike / idle_suspect：只取最新一期（金额是单期事实，不累计）；
    - duplicate_charge：重复部分 = 合计 − 一笔正常扣费；
    - post_cancellation_charge：宽限外扣费合计。
    """
    by_key = {t.key: t for t in db.load_txns(conn)}
    txns = [by_key[k] for k in (event.evidence_txn_ids if event else []) if k in by_key]
    positive = [t for t in txns if t.amount_cents > 0]
    kind = event.kind if event is not None else ""
    if kind in (KIND_PRICE_HIKE, KIND_IDLE_SUSPECT) and positive:
        positive = [max(positive, key=lambda t: t.date)]
    amount = sum(t.amount_cents for t in positive)
    if kind == KIND_DUPLICATE_CHARGE and len(positive) > 1:
        amount -= min(t.amount_cents for t in positive)  # 退重复部分
    amount = amount or service.amount_cents
    dates = sorted(t.date.isoformat() for t in positive) or [service.last_charged.isoformat()]
    return amount, dates


def run(
    conn: sqlite3.Connection,
    cfg: Config,
    service_id: int,
    *,
    llm_call: chat.ChatCall | None = None,
) -> str:
    """生成申诉话术（含知识库引用）。"""
    svc = db.get_service(conn, service_id)
    if svc is None:
        raise ValueError(f"service_id {service_id} 不存在")
    event = pick_event(conn, service_id)
    amount, dates = _charge_context(conn, svc, event)
    kind = event.kind if event else ""
    kind_label = KIND_LABELS.get(kind, "订阅扣费")
    hits = knowledge.search_for_service(
        conn,
        cfg.knowledge_dir,
        svc.name,
        limit=2,
        prefer_sections=("申诉与退款",),
    )
    excerpt = "\n".join(f"{h.body}\n{h.citation}" for h in hits)

    if llm_call is None:
        try:
            from ..llm import costs

            llm_call = chat.chat_call_from_config(
                cfg, on_usage=costs.make_sink(conn, "appeal", cfg.llm_base_url)
            )
        except LLMNotConfiguredError:
            llm_call = None

    message: str | None = None
    if llm_call is not None:
        try:
            message = chat.appeal_message(
                llm_call,
                service_name=svc.name,
                kind_label=kind_label,
                amount_cents=amount,
                charge_dates=dates,
                knowledge_excerpt=excerpt,
            )
        except LLMResponseError:
            message = None
    if message is None:
        template = _TEMPLATES.get(kind, _DEFAULT_TEMPLATE)
        message = "（未配置 LLM，以下为模板话术）\n" + template.format(
            dates="、".join(dates), amount=chat.yuan(amount)
        )
    if hits:
        message += "\n\n依据：\n" + "\n".join(h.citation for h in hits)
    return message


register(Skill("appeal", "申诉话术：LLM 生成 + 知识库引用", run))
