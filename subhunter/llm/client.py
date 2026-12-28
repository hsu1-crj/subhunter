"""OpenAI 兼容 chat/completions 客户端：stdlib urllib，禁第三方 HTTP 库。

重试策略（AGENTS.md §6）：429/5xx/网络错误指数退避 1s/2s/4s 共 3 次重试。
红线：请求体可能含用户商户串，禁止记录到日志。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .. import config
from ..mask import forbidden_fields
from . import trace

_RETRY_DELAYS = (1, 2, 4)  # 指数退避；重试耗尽抛错
_TIMEOUT = 30


class LLMResponseError(RuntimeError):
    """LLM 请求最终失败（重试耗尽 / 响应不可解析）。信息面向用户，可操作。"""


class UnsafeRequestError(RuntimeError):
    """请求体命中禁止外发字段（红线 §1.3）：拒绝出网，绝不重试。"""


def _message_texts(msg: dict[str, Any]) -> list[str]:
    """一条 message 中会出网的全部文本：content + 工具调用参数。"""
    texts = [msg.get("content") or ""]
    for call in msg.get("tool_calls") or ():
        texts.append(call.get("function", {}).get("arguments") or "")
    return texts


def _assert_safe_request(messages: list[dict[str, Any]]) -> None:
    """发请求前对每个 message 内容跑 mask.forbidden_fields（AGENTS.md §10.1 P0-3）。

    上游（normalize/chat/agent）各自先脱敏；这里是最后一道运行时兜底——
    未来新增调用点漏脱敏时在此拦截，而不是把敏感数据发出去。
    工具调用轮次里 content 可能为空，参数串同样要检查。
    """
    for msg in messages:
        for text in _message_texts(msg):
            hits = forbidden_fields(text)
            if hits:
                raise UnsafeRequestError(
                    f"LLM 请求体含禁止外发字段 {', '.join(hits)}（红线 §1.3），已拦截。"
                    "请检查调用方是否先过 mask.llm_scrub。"
                )


def chat_json(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    timeout: int = _TIMEOUT,
    *,
    on_usage: Callable[[str, int, int], None] | None = None,
    on_retry: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """POST {base_url}/chat/completions（JSON mode），返回解析后的 content dict。

    - 429/5xx/URLError：按 1s/2s/4s 退避重试，共 3 次后抛 LLMResponseError。
    - 响应 content 不是合法 JSON 同样抛 LLMResponseError。
    - 开启 llm-trace 时记录请求/响应（落盘前再过 mask；api_key 不落盘）。
    - on_retry(attempt, delay)：每次退避等待前回调（attempt 从 1 起，delay 秒），
      供上层展示「第 N/3 次重试」进度；默认 None，现有调用方行为不变。
    - on_usage(model, prompt_tokens, completion_tokens)：响应带 usage 时回调一次，
      用于成本记账（AGENTS.md §10 V3 ROI 看板）。回调异常不影响主流程。
    """
    _assert_safe_request(messages)  # 红线 §1.3 运行时兜底：命中禁止字段即拒绝出网
    rec = trace.begin(model, messages)
    try:
        result, usage = _post_chat_json(
            base_url, api_key, model, messages, timeout, on_retry=on_retry
        )
    except Exception as exc:  # 记录失败调用后原样抛出（错误类型/文案不变）
        rec.failed(str(exc))
        raise
    rec.succeeded(result, usage)
    if on_usage is not None and usage is not None:
        try:
            on_usage(model, usage[0], usage[1])
        except Exception:  # noqa: BLE001 — 成本记账失败不得拖垮 LLM 调用
            pass
    return result


def _notify_retry(on_retry: Callable[[int, int], None] | None, attempt: int, delay: int) -> None:
    """退避等待前触发观测回调；回调只做进度展示，异常吞掉不拖垮重试。"""
    if on_retry is None:
        return
    try:
        on_retry(attempt, delay)
    except Exception:  # noqa: BLE001 — 进度观测尽力而为
        pass


def _post_chat_json(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    timeout: int,
    on_retry: Callable[[int, int], None] | None = None,
) -> tuple[dict[str, Any], tuple[int, int] | None]:
    """chat_json 的实际网络部分（追踪包装在其外层）。

    返回 (解析后的 content, usage)；usage = (prompt_tokens, completion_tokens)，
    响应没带 usage 字段时为 None（端点不报用量 → 不估算成本）。
    """
    body = {"model": model, "messages": messages, "response_format": {"type": "json_object"}}
    return _post_with_retry(
        base_url,
        api_key,
        body,
        timeout,
        on_retry,
        _extract_json,
        "LLM 返回内容不是合法 JSON 或结构异常，无法解析归一结果。"
        "请确认模型支持 response_format=json_object（如 deepseek-flash）。",
    )


def _post_with_retry(
    base_url: str,
    api_key: str,
    body: dict[str, Any],
    timeout: int,
    on_retry: Callable[[int, int], None] | None,
    parse: Callable[[dict[str, Any]], Any],
    bad_payload_message: str,
) -> tuple[Any, tuple[int, int] | None]:
    """POST {base_url}/chat/completions：429/5xx/网络错误按 1s/2s/4s 退避重试。

    on_retry(attempt, delay) 在每次退避 sleep 前触发（attempt 从 1 起）；回调只做
    观测，异常吞掉不拖垮重试。响应结构异常时重试无意义（同样的模型输出），直接失败。
    """
    url = base_url.rstrip("/") + "/chat/completions"
    data = json.dumps(body).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    last_err: Exception | None = None
    for attempt in range(len(_RETRY_DELAYS) + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            return parse(payload), _extract_usage(payload)
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429 or e.code >= 500:
                if attempt < len(_RETRY_DELAYS):
                    _notify_retry(on_retry, attempt + 1, _RETRY_DELAYS[attempt])
                    time.sleep(_RETRY_DELAYS[attempt])
                    continue
            raise LLMResponseError(
                f"LLM 接口返回 HTTP {e.code}，已重试 {len(_RETRY_DELAYS)} 次仍失败。"
                "请稍后重试；若持续 401/403 请检查 SUBHUNTER_LLM_API_KEY 是否正确。"
            ) from e
        except urllib.error.URLError as e:
            last_err = e
            if attempt < len(_RETRY_DELAYS):
                _notify_retry(on_retry, attempt + 1, _RETRY_DELAYS[attempt])
                time.sleep(_RETRY_DELAYS[attempt])
                continue
            raise LLMResponseError(
                f"无法连接 LLM 接口（{e.reason}）。请检查 SUBHUNTER_LLM_BASE_URL"
                " 与网络后重试；Ollama 用户请确认服务已启动。"
            ) from e
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
            raise LLMResponseError(bad_payload_message) from e
    raise LLMResponseError(f"LLM 请求失败：{last_err}")  # pragma: no cover


def _extract_json(payload: dict[str, Any]) -> dict[str, Any]:
    """从 chat/completions 响应中取 choices[0].message.content 并解析为 dict。"""
    content = payload["choices"][0]["message"]["content"]
    parsed = json.loads(content)
    if not isinstance(parsed, dict):
        raise TypeError("content 不是 JSON object")
    return parsed


def _extract_usage(payload: dict[str, Any]) -> tuple[int, int] | None:
    """从响应里取 (prompt_tokens, completion_tokens)；缺失或非法 → None。

    不估算：端点没报 usage 就不记成本（宁缺毋错，ROI 不能靠猜的 token 数）。
    """
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt_tokens = usage.get("prompt_tokens")
    completion_tokens = usage.get("completion_tokens")
    if not isinstance(prompt_tokens, int) or not isinstance(completion_tokens, int):
        return None
    if prompt_tokens < 0 or completion_tokens < 0:
        return None
    return prompt_tokens, completion_tokens


def llm_call_from_config(
    cfg: config.Config,
    *,
    on_usage: Callable[[str, int, int], None] | None = None,
    on_retry: Callable[[int, int], None] | None = None,
) -> Any:
    """未配置 LLM 时抛可操作错误（config.LLMNotConfiguredError）。"""
    if not cfg.llm_configured:
        raise config.LLMNotConfiguredError()
    base_url = cfg.llm_base_url or ""
    api_key = cfg.llm_api_key or ""
    model = cfg.llm_model_cheap or cfg.llm_model or ""  # 归一走 cheap（路由规则见 §6）

    def call(merchant_scrubbed: str) -> dict[str, Any]:
        from . import prompts

        # 线上固定用默认版本；只有评测脚本显式切版本做消融。
        messages = prompts.normalize_messages(merchant_scrubbed)
        return chat_json(base_url, api_key, model, messages, on_usage=on_usage, on_retry=on_retry)

    return call


# ---- 工具调用（Agent 循环用，见 llm/agent.py）----


@dataclass(frozen=True)
class ToolCall:
    """assistant 发起的一次工具调用；arguments 是模型给出的 JSON 字符串（未校验）。"""

    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class AssistantTurn:
    """一轮 assistant 回复。调用工具时 content 可能为 None。

    reasoning_content：推理模型（DeepSeek/Kimi thinking）返回的思考串，工具调用轮次
    需原样回传给端点，否则部分端点拒绝后续请求；不展示给用户。
    """

    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    reasoning_content: str | None = None

    def to_message(self) -> dict[str, Any]:
        """转回 OpenAI 兼容的 assistant message（追加进上下文）。"""
        msg: dict[str, Any] = {"role": "assistant", "content": self.content or ""}
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": c.arguments},
                }
                for c in self.tool_calls
            ]
        if self.reasoning_content:
            msg["reasoning_content"] = self.reasoning_content
        return msg


def chat_tools(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    timeout: int = _TIMEOUT,
    *,
    on_usage: Callable[[str, int, int], None] | None = None,
    on_retry: Callable[[int, int], None] | None = None,
) -> AssistantTurn:
    """POST chat/completions（OpenAI tools 协议），返回一轮 assistant 回复。

    与 chat_json 共用出网兜底、退避重试、追踪与成本回调。这是 AGENTS.md §6
    「全部调用走 JSON mode」的唯一例外：工具参数本身已是结构化 JSON，
    最终回复是给用户看的自然语言。
    """
    _assert_safe_request(messages)
    rec = trace.begin(model, messages)
    try:
        turn, usage = _post_with_retry(
            base_url,
            api_key,
            {"model": model, "messages": messages, "tools": tools},
            timeout,
            on_retry,
            _extract_turn,
            "LLM 返回内容结构异常，无法解析工具调用结果。"
            "请确认模型支持 tools（function calling）。",
        )
    except Exception as exc:  # 记录失败调用后原样抛出
        rec.failed(str(exc))
        raise
    rec.succeeded(turn.to_message(), usage)
    if on_usage is not None and usage is not None:
        try:
            on_usage(model, usage[0], usage[1])
        except Exception:  # noqa: BLE001 — 成本记账失败不得拖垮 LLM 调用
            pass
    return turn


def _extract_turn(payload: dict[str, Any]) -> AssistantTurn:
    """choices[0] → AssistantTurn；字段缺失抛 KeyError/TypeError 由调用方转可读错误。"""
    choice = payload["choices"][0]
    message = choice["message"]
    calls = [
        ToolCall(
            id=str(raw["id"]),
            name=str(raw["function"]["name"]),
            arguments=raw["function"].get("arguments") or "{}",
        )
        for raw in message.get("tool_calls") or ()
    ]
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise TypeError("content 不是字符串")
    reasoning = message.get("reasoning_content")
    return AssistantTurn(
        content=content or None,
        tool_calls=calls,
        finish_reason=str(choice.get("finish_reason") or "stop"),
        reasoning_content=reasoning if isinstance(reasoning, str) and reasoning else None,
    )
