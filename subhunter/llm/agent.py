"""模型自主工具调用的 Agent 循环（设计参照 pi-mono `packages/agent` 的 agent-loop）。

每一轮 = 一次 LLM 请求 + 本轮全部工具执行：
    prompt → [turn: assistant 回复 → 有 tool_calls 则逐个执行并回填 tool 消息] → …
    → 无工具调用即结束
与 pi 对齐的语义：
- AgentTool：name/label/description/JSON Schema parameters/execute；execute 抛错即工具失败，
  错误以 tool 消息回给模型（pi 的 isError），由模型决定重试或向用户解释，不中断循环。
- 参数先按 schema 校验，非法参数不执行工具。
- finish_reason=length 的回复参数可能被截断：该轮全部工具调用直接判失败，不执行。
- 事件流：agent_start / turn_start / message_end / tool_execution_start / tool_execution_end /
  turn_end / agent_end，CLI 与 Web 只订阅事件做展示。
差异（本项目约束）：工具顺序执行（sqlite 连接非线程安全）；无 steering/follow-up 队列；
max_turns 熔断控制成本。

隐私（红线 §1.3）：用户输入与工具结果进入上下文前先过 mask.mask_text；工具结果分成
content（发给模型）与 details（仅本机界面展示，例如证据 txn_id），client 出网前再兜底检查。
本模块是 llm/ 层，不 import 任何业务模块；业务工具在 subhunter/agent_tools.py。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, Literal

from .. import config, mask
from .client import AssistantTurn, LLMResponseError, ToolCall, UnsafeRequestError, chat_tools

DEFAULT_MAX_TURNS = 8
_TRUNCATED = "……已截断，可缩小查询范围。"


class ToolError(Exception):
    """工具可预期的失败（参数不合法、对象不存在）。文案直接回给模型。"""


@dataclass(frozen=True)
class ToolResult:
    """content 发给模型（会被 mask）；details 只留在本机（界面展示、证据回溯）。"""

    content: str
    details: dict[str, Any] = field(default_factory=dict)
    is_error: bool = False


@dataclass(frozen=True)
class PendingConfirmation:
    """进程内的续跑位置。每次展示重新解码参数，避免修改展示对象影响执行。"""

    label: str
    call: ToolCall
    remaining: tuple[ToolCall, ...]
    turn_index: int
    results: tuple[ToolResult, ...]
    _preview_json: str = "{}"

    @property
    def name(self) -> str:
        return self.call.name

    @property
    def args(self) -> dict[str, Any]:
        return json.loads(self.call.arguments or "{}")

    @property
    def preview(self) -> dict[str, Any]:
        return json.loads(self._preview_json or "{}")


@dataclass(frozen=True)
class AgentTool:
    name: str
    label: str  # 界面展示用中文名
    description: str
    parameters: dict[str, Any]  # JSON Schema（type=object）
    execute: Callable[[dict[str, Any]], ToolResult]
    effect: Literal["read", "write"] = "read"
    preview: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    validate: Callable[[dict[str, Any]], None] | None = None

    def declaration(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass(frozen=True)
class AgentEvent:
    type: str
    data: dict[str, Any] = field(default_factory=dict)


ChatFn = Callable[[list[dict[str, Any]], list[dict[str, Any]]], AssistantTurn]
Listener = Callable[[AgentEvent], None]

_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


def validate_arguments(schema: dict[str, Any], args: Any) -> str | None:
    """最小 JSON Schema 校验（object/required/properties.type/enum/additionalProperties）。

    返回错误描述；None = 通过。只覆盖本项目工具用到的子集。
    """
    if not isinstance(args, dict):
        return "参数必须是 JSON 对象"
    props: dict[str, Any] = schema.get("properties", {})
    for name in schema.get("required", []):
        if name not in args:
            return f"缺少必填参数 {name}"
    for name, value in args.items():
        spec = props.get(name)
        if spec is None:
            if schema.get("additionalProperties") is False:
                return f"未知参数 {name}"
            continue
        expected = _JSON_TYPES.get(spec.get("type", ""))
        if expected is not None:
            # bool 是 int 子类：integer/number 不接受 true/false
            is_bool_mismatch = isinstance(value, bool) and bool not in expected
            if is_bool_mismatch or not isinstance(value, expected):
                return f"参数 {name} 类型应为 {spec['type']}"
        if "enum" in spec and value not in spec["enum"]:
            return f"参数 {name} 只能是 {'/'.join(map(str, spec['enum']))}"
    return None


class Agent:
    """有状态 Agent，写工具必须经过服务端确认后才会执行。"""

    def __init__(
        self,
        *,
        system_prompt: str,
        tools: list[AgentTool],
        chat: ChatFn,
        messages: list[dict[str, Any]] | None = None,
        max_turns: int = DEFAULT_MAX_TURNS,
        max_messages: int = 40,
        max_tool_chars: int = 4000,
    ) -> None:
        self.system_prompt = system_prompt
        self.tools = {t.name: t for t in tools}
        self.chat = chat
        self.max_turns = max_turns
        self.max_messages = max_messages
        self.max_tool_chars = max_tool_chars
        if max_messages < 2 or max_tool_chars < len(_TRUNCATED) + 3:
            raise ValueError("上下文预算不足以保存一问一答或截断提示")
        self.messages: list[dict[str, Any]] = list(messages or [])
        self._listeners: list[Listener] = []
        self.pending: PendingConfirmation | None = None
        self._seen_read_sigs: set[tuple[str, str]] = set()

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _emit(self, type_: str, **data: Any) -> None:
        event = AgentEvent(type_, data)
        for listener in list(self._listeners):
            listener(event)

    def _reserve(self, count: int) -> bool:
        """仅按整轮用户对话裁剪，始终保留当前问题及完整的 tool_calls/result 对。"""
        if len(self.messages) + count <= self.max_messages:
            return True
        excess = len(self.messages) + count - self.max_messages
        for index in range(excess, len(self.messages)):
            if self.messages[index]["role"] == "user":
                del self.messages[:index]
                return True
        return False

    def prompt(self, text: str) -> str | PendingConfirmation:
        if self.pending is not None:
            raise ValueError("上一项写操作仍待确认")
        self._seen_read_sigs.clear()
        self._emit("agent_start")
        user = {"role": "user", "content": mask.mask_text(text)}
        self.messages.append(user)
        self._reserve(1)
        self._emit("message_end", message=user)
        return self._continue(0)

    def resume(self, approved: bool) -> str | PendingConfirmation:
        if not isinstance(approved, bool) or self.pending is None:
            raise ValueError("请对当前待确认操作给出明确的确认或拒绝")
        pending, self.pending = self.pending, None
        results = list(pending.results)
        return self._continue(
            pending.turn_index, (pending.call, *pending.remaining), results, approved
        )

    def _continue(
        self,
        turn_index: int,
        calls: tuple[ToolCall, ...] = (),
        results: list[ToolResult] | None = None,
        approved: bool | None = None,
    ) -> str | PendingConfirmation:
        declarations = [t.declaration() for t in self.tools.values()]
        try:
            while turn_index < self.max_turns:
                truncated = False
                if not calls:
                    self._emit("turn_start", turn=turn_index)
                    context = [{"role": "system", "content": self.system_prompt}, *self.messages]
                    turn = self.chat(context, declarations)
                    if turn.tool_calls and not self._reserve(len(turn.tool_calls) + 2):
                        return self._stop("本轮工具调用超出消息预算，已停止。请缩小查询范围。")
                    message = turn.to_message()
                    self.messages.append(message)
                    self._emit("message_end", message=message)
                    if not turn.tool_calls:
                        self._emit("turn_end", turn=turn_index, tool_results=[])
                        reply = turn.content or ""
                        self._emit("agent_end", reply=reply)
                        return reply
                    calls = tuple(turn.tool_calls)
                    truncated = turn.finish_reason == "length"
                    results = []
                assert results is not None
                for index, call in enumerate(calls):
                    tool = self.tools.get(call.name)
                    args, problem = self._arguments(tool, call, truncated)
                    if approved is None and not problem and tool and tool.effect == "write":
                        if tool.validate is not None:
                            try:
                                tool.validate(args)
                            except (ToolError, ValueError) as exc:
                                problem = str(exc)
                        if not problem:
                            preview_json = self._build_preview_json(tool, args)
                            self.pending = PendingConfirmation(
                                tool.label,
                                call,
                                calls[index + 1 :],
                                turn_index,
                                tuple(results),
                                preview_json,
                            )
                            self._emit("tool_confirmation_required", pending=self.pending)
                            return self.pending
                    if approved is False:
                        problem = "用户取消了该操作。"
                    elif approved is True and (tool is None or tool.effect != "write"):
                        problem = "待确认工具已变更，未执行。"
                    if not problem and tool is not None and tool.effect == "read":
                        sig = (
                            call.name,
                            json.dumps(args, ensure_ascii=False, sort_keys=True),
                        )
                        if sig in self._seen_read_sigs:
                            problem = "该查询已执行，请基于已有结果分析或缩小范围。"
                        else:
                            self._seen_read_sigs.add(sig)
                    tool_result = self._run_tool(tool, call, args, problem)
                    if not tool_result.is_error and tool is not None and tool.effect == "write":
                        self._seen_read_sigs.clear()
                    results.append(tool_result)
                    approved = None
                self._emit("turn_end", turn=turn_index, tool_results=results)
                calls = ()
                turn_index += 1
        except Exception as exc:
            self._emit("agent_end", error=str(exc))
            raise
        return self._stop(
            f"已连续调用工具 {self.max_turns} 轮仍未得出结论，已停止。请缩小问题范围后重试。"
        )

    def _stop(self, notice: str) -> str:
        self.messages.append({"role": "assistant", "content": notice})
        self._emit("agent_end", reply=notice)
        return notice

    @staticmethod
    def _arguments(
        tool: AgentTool | None, call: ToolCall, truncated: bool
    ) -> tuple[Any, str | None]:
        if truncated:
            return None, "模型输出被截断，工具参数可能不完整，未执行。"
        if tool is None:
            return None, f"未知工具 {call.name}"
        try:
            args = json.loads(call.arguments or "{}")
        except json.JSONDecodeError:
            return None, "工具参数不是合法 JSON"
        return args, validate_arguments(tool.parameters, args)

    @staticmethod
    def _sanitize_preview_value(value: Any) -> Any:
        if isinstance(value, str):
            return mask.mask_text(value)
        if isinstance(value, list):
            return [Agent._sanitize_preview_value(item) for item in value]
        if isinstance(value, dict):
            return {str(k): Agent._sanitize_preview_value(v) for k, v in value.items()}
        return value

    @classmethod
    def _build_preview_json(cls, tool: AgentTool, args: Any) -> str:
        if tool.preview is None or not isinstance(args, dict):
            return "{}"
        try:
            raw = tool.preview(args)
            if not isinstance(raw, dict):
                return "{}"
            safe = cls._sanitize_preview_value(raw)
            return json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
        except Exception:  # noqa: BLE001 — 预览失败不阻断 HITL 门禁
            return "{}"

    def _run_tool(
        self, tool: AgentTool | None, call: ToolCall, args: Any, problem: str | None
    ) -> ToolResult:
        label = tool.label if tool else call.name
        self._emit(
            "tool_execution_start", id=call.id, name=call.name, label=label, raw=call.arguments
        )
        started = monotonic()
        if problem:
            result = ToolResult(problem, is_error=True)
        else:
            assert tool is not None
            try:
                result = tool.execute(args)
            except (ToolError, ValueError, LLMResponseError, UnsafeRequestError) as exc:
                result = ToolResult(str(exc), is_error=True)
        duration_ms = int((monotonic() - started) * 1000)
        prefix = "错误：" if result.is_error else ""
        content = mask.mask_text(result.content)
        budget = self.max_tool_chars - len(prefix)
        if len(content) > budget:
            content = content[: budget - len(_TRUNCATED)] + _TRUNCATED
        result = ToolResult(content, result.details, result.is_error)
        self.messages.append({"role": "tool", "tool_call_id": call.id, "content": prefix + content})
        self._emit(
            "tool_execution_end",
            id=call.id,
            name=call.name,
            label=label,
            args=args,
            result=result,
            duration_ms=duration_ms,
        )
        return result


def chat_fn_from_config(
    cfg: config.Config, *, on_usage: Callable[[str, int, int], None] | None = None
) -> ChatFn:
    """Agent 走 main 模型（AGENTS.md §6：对话 → main）；未配置抛 LLMNotConfiguredError。"""
    if not cfg.llm_configured:
        raise config.LLMNotConfiguredError()
    base_url = cfg.llm_base_url or ""
    api_key = cfg.llm_api_key or ""
    model = cfg.llm_model or ""

    def chat(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AssistantTurn:
        return chat_tools(base_url, api_key, model, messages, tools, on_usage=on_usage)

    return chat
