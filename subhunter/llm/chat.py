"""会话补全（main 模型）：质询对话与申诉话术（AGENTS.md §6：质询/话术 → main）。

- 全部调用 JSON mode（与 client.chat_json 一致）。
- 入参中的商户/服务名先过 mask.llm_scrub（红线 §1.3）；只发审计字段
  （服务名、金额、周期、日期），不发用户自由文本之外的个人信息。
- 未配置 LLM 时抛 LLMNotConfiguredError（可操作报错），由 caller 做确定性回退。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .. import config, mask
from ..models import yuan
from .client import LLMResponseError, chat_json

ChatCall = Callable[[list[dict[str, str]]], dict[str, Any]]

# 质询选项固定（answer → 决定的映射必须确定性，LLM 只负责问句措辞）
INTERROGATE_OPTIONS = ["在用", "没用", "不确定"]


def chat_call_from_config(
    cfg: config.Config, *, on_usage: Callable[[str, int, int], None] | None = None
) -> ChatCall:
    """main 模型调用器；未配置抛 LLMNotConfiguredError。"""
    if not cfg.llm_configured:
        raise config.LLMNotConfiguredError()
    base_url = cfg.llm_base_url or ""
    api_key = cfg.llm_api_key or ""
    model = cfg.llm_model or ""

    def call(messages: list[dict[str, str]]) -> dict[str, Any]:
        return chat_json(base_url, api_key, model, messages, on_usage=on_usage)

    return call


@dataclass(frozen=True)
class InterrogationPrompt:
    question: str
    options: list[str]


def interrogation_prompt(
    call: ChatCall, service_name: str, amount_cents: int, period_label: str, periods: int
) -> InterrogationPrompt:
    """LLM 生成质询问句；选项固定为 INTERROGATE_OPTIONS（不信任模型输出）。"""
    from . import prompts

    messages = [
        {"role": "system", "content": prompts.INTERROGATE_SYSTEM},
        {
            "role": "user",
            "content": prompts.interrogate_user(
                mask.llm_scrub(service_name), yuan(amount_cents), period_label, periods
            ),
        },
    ]
    data = call(messages)
    question = data.get("question")
    if not isinstance(question, str) or not question.strip():
        raise LLMResponseError("质询响应缺少 question 字段")
    return InterrogationPrompt(question=question.strip(), options=list(INTERROGATE_OPTIONS))


def appeal_message(
    call: ChatCall,
    *,
    service_name: str,
    kind_label: str,
    amount_cents: int,
    charge_dates: list[str],
    knowledge_excerpt: str,
) -> str:
    """生成退款/申诉话术（依据知识库片段，可回溯），返回中文正文。"""
    from . import prompts

    messages = [
        {"role": "system", "content": prompts.APPEAL_SYSTEM},
        {
            "role": "user",
            "content": prompts.appeal_user(
                mask.llm_scrub(service_name),
                kind_label,
                yuan(amount_cents),
                "、".join(charge_dates),
                knowledge_excerpt,
            ),
        },
    ]
    data = call(messages)
    message = data.get("message")
    if not isinstance(message, str) or not message.strip():
        raise LLMResponseError("话术响应缺少 message 字段")
    return message.strip()
