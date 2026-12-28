"""llm/chat.py 测试：注入 fake call，断言 JSON 契约、固定选项、mask 生效。"""

from __future__ import annotations

import pytest

from subhunter.config import Config, LLMNotConfiguredError
from subhunter.llm import chat, prompts
from subhunter.llm.client import LLMResponseError


def _cfg(configured: bool = True) -> Config:
    return Config(
        db_path=":memory:",  # type: ignore[arg-type]
        llm_base_url="https://example.invalid/v1" if configured else None,
        llm_api_key="sk-test" if configured else None,
        llm_model="main-model" if configured else None,
        llm_model_cheap="cheap-model" if configured else None,
    )


# prompt 版本契约由 tests/test_prompt_versions.py 覆盖（注册表 + 默认版本必须在册）


def test_interrogate_prompt_fixed_options_and_masking():
    captured: list[list[dict[str, str]]] = []

    def fake_call(messages):
        captured.append(messages)
        return {"question": "最近一个月用过 合成云盘 吗？", "options": ["别的选项"]}

    out = chat.interrogation_prompt(fake_call, "合成云盘 13800138000", 1500, "monthly", 4)
    # 选项不信任模型输出：永远固定三项
    assert out.options == chat.INTERROGATE_OPTIONS
    assert out.question.startswith("最近一个月")
    user_msg = captured[0][1]["content"]
    assert "13800138000" not in user_msg and "*手机号*" in user_msg  # 红线 §1.3
    assert captured[0][0]["content"] == prompts.INTERROGATE_SYSTEM
    assert "15.00 元" in user_msg


def test_interrogate_prompt_rejects_missing_question():
    with pytest.raises(LLMResponseError, match="question"):
        chat.interrogation_prompt(lambda m: {}, "X", 100, "monthly", 3)
    with pytest.raises(LLMResponseError, match="question"):
        chat.interrogation_prompt(lambda m: {"question": "  "}, "X", 100, "monthly", 3)


def test_appeal_message_contract():
    captured: list[list[dict[str, str]]] = []

    def fake_call(messages):
        captured.append(messages)
        return {"message": "请退还 2026-10-01 扣费 15.00 元并关闭代扣。"}

    msg = chat.appeal_message(
        fake_call,
        service_name="某订阅",
        kind_label="退订后仍扣费",
        amount_cents=1500,
        charge_dates=["2026-10-01"],
        knowledge_excerpt="管理入口在「支付设置」。\n[来源: knowledge/alipay.md#自动续费]",
    )
    assert msg.startswith("请退还") and "关闭代扣" in msg
    user_msg = captured[0][1]["content"]
    assert "退订后仍扣费" in user_msg and "2026-10-01" in user_msg
    assert "[来源: knowledge/alipay.md#自动续费]" in user_msg  # 依据可回溯


def test_appeal_rejects_empty_message():
    with pytest.raises(LLMResponseError, match="message"):
        chat.appeal_message(
            lambda m: {"message": ""},
            service_name="X",
            kind_label="重复扣费",
            amount_cents=100,
            charge_dates=[],
            knowledge_excerpt="",
        )


def test_chat_call_requires_config():
    with pytest.raises(LLMNotConfiguredError):
        chat.chat_call_from_config(_cfg(configured=False))


def test_yuan_int_only():
    assert chat.yuan(1500) == "15.00"
    assert chat.yuan(99) == "0.99"
    assert chat.yuan(-1234) == "-12.34"
