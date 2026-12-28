"""llm/agent.py 循环语义 + client.chat_tools 协议。全部 mock，不发真实请求（AGENTS.md §9）。"""

from __future__ import annotations

import json
from typing import Any

import pytest

from subhunter.llm import client
from subhunter.llm.agent import Agent, AgentTool, ToolError, ToolResult, validate_arguments
from subhunter.llm.client import AssistantTurn, ToolCall

ECHO_SCHEMA = {
    "type": "object",
    "properties": {"q": {"type": "string"}},
    "required": ["q"],
    "additionalProperties": False,
}


def _call(name: str = "echo", arguments: str = '{"q": "hi"}', cid: str = "c1") -> AssistantTurn:
    return AssistantTurn(content=None, tool_calls=[ToolCall(cid, name, arguments)])


def _scripted(*turns: AssistantTurn):
    requests: list[list[dict[str, Any]]] = []
    queue = list(turns)

    def chat(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AssistantTurn:
        requests.append(json.loads(json.dumps(messages)))
        return queue.pop(0)

    return chat, requests


def _agent(chat, execute=lambda args: ToolResult(f"echo:{args['q']}"), **kw) -> Agent:
    tool = AgentTool("echo", "回声", "echo back", ECHO_SCHEMA, execute)
    return Agent(system_prompt="sys", tools=[tool], chat=chat, **kw)


def test_tool_result_is_fed_back_before_final_reply():
    chat, requests = _scripted(_call(), AssistantTurn(content="完成"))
    agent = _agent(chat)
    assert agent.prompt("问") == "完成"
    second = requests[1]
    assert second[0] == {"role": "system", "content": "sys"}
    assert second[2]["tool_calls"][0]["function"] == {"name": "echo", "arguments": '{"q": "hi"}'}
    assert second[3] == {"role": "tool", "tool_call_id": "c1", "content": "echo:hi"}
    assert agent.messages[-1] == {"role": "assistant", "content": "完成"}


@pytest.mark.parametrize(
    ("turn", "expected"),
    [
        (_call(arguments='{"q": 1}'), "错误：参数 q 类型应为 string"),
        (_call(arguments="{}"), "错误：缺少必填参数 q"),
        (_call(arguments='{"q": "x", "z": 1}'), "错误：未知参数 z"),
        (_call(arguments="{oops"), "错误：工具参数不是合法 JSON"),
        (_call(name="nope"), "错误：未知工具 nope"),
        (
            AssistantTurn(None, [ToolCall("c1", "echo", '{"q": "x"}')], finish_reason="length"),
            "错误：模型输出被截断，工具参数可能不完整，未执行。",
        ),
    ],
)
def test_invalid_calls_are_reported_to_model_without_executing(turn, expected):
    executed: list[dict] = []
    chat, requests = _scripted(turn, AssistantTurn(content="抱歉"))
    agent = _agent(chat, execute=lambda args: executed.append(args) or ToolResult("x"))
    assert agent.prompt("问") == "抱歉"
    assert executed == []
    assert requests[1][-1] == {"role": "tool", "tool_call_id": "c1", "content": expected}


def test_tool_exception_becomes_error_result_and_loop_continues():
    def boom(args: dict) -> ToolResult:
        raise ToolError("服务 #9 不存在")

    chat, requests = _scripted(_call(), AssistantTurn(content="没找到"))
    ends = []
    agent = _agent(chat, execute=boom)
    agent.subscribe(lambda e: ends.append(e) if e.type == "tool_execution_end" else None)
    assert agent.prompt("问") == "没找到"
    assert requests[1][-1]["content"] == "错误：服务 #9 不存在"
    assert ends[0].data["result"].is_error


def test_max_turns_stops_and_leaves_assistant_tail():
    chat, requests = _scripted(_call(cid="a"), _call(cid="b"), _call(cid="c"))
    agent = _agent(chat, max_turns=2)
    reply = agent.prompt("问")
    assert "2 轮" in reply
    assert len(requests) == 2
    assert agent.messages[-1] == {"role": "assistant", "content": reply}


def test_user_text_and_tool_output_are_masked_before_reaching_model():
    chat, requests = _scripted(_call(), AssistantTurn(content="ok"))
    agent = _agent(chat, execute=lambda args: ToolResult("订单 4200003158202606194743550743"))
    agent.prompt("我手机 13812345678")
    sent = json.dumps(requests, ensure_ascii=False)
    assert "13812345678" not in sent and "*手机号*" in sent
    assert "4200003158202606194743550743" not in sent


def test_chat_failure_emits_agent_end_with_error_and_raises():
    def chat(messages, tools):
        raise client.LLMResponseError("HTTP 500")

    events = []
    agent = _agent(chat)
    agent.subscribe(events.append)
    with pytest.raises(client.LLMResponseError):
        agent.prompt("问")
    assert events[-1].type == "agent_end" and events[-1].data["error"] == "HTTP 500"


def test_message_budget_keeps_tool_groups_atomic_and_details_local():
    chat, requests = _scripted(_call(), AssistantTurn("答一"), AssistantTurn("答二"))
    evidence = {"ids": ["local-only"]}
    agent = _agent(
        chat, lambda _: ToolResult("长" * 100, evidence), max_tool_chars=32, max_messages=4
    )
    ends = []
    agent.subscribe(
        lambda event: (
            ends.append(event.data["result"]) if event.type == "tool_execution_end" else None
        )
    )
    assert agent.prompt("第一问") == "答一"
    assert len(requests[1][-1]["content"]) == 32
    assert requests[1][-1]["content"].endswith("已截断，可缩小查询范围。")
    assert ends[0].details == evidence and "local-only" not in str(requests)
    assert agent.prompt("第二问") == "答二"
    assert [m["role"] for m in requests[-1]] == ["system", "user"]


def test_write_pauses_batch_in_order_and_resume_retains_turn_budget():
    executed = []

    def execute(args):
        executed.append(args["q"])
        return ToolResult(args["q"])

    calls = [
        ToolCall(str(i), name, json.dumps({"q": str(i)}))
        for i, name in enumerate(["read", "write", "read", "write"])
    ]
    chat, requests = _scripted(AssistantTurn(None, calls))
    tools = [
        AgentTool(effect, effect, effect, ECHO_SCHEMA, execute, effect)
        for effect in ("read", "write")
    ]
    agent = Agent(system_prompt="sys", tools=tools, chat=chat, max_turns=1)
    first = agent.prompt("问")
    assert executed == ["0"] and first.args == {"q": "1"}
    first.args["q"] = "changed"
    with pytest.raises(ValueError):
        agent.prompt("重试")
    second = agent.resume(True)
    assert executed == ["0", "1", "2"] and second.args == {"q": "3"}
    assert "1 轮" in agent.resume(False)
    results = [m for m in agent.messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == ["0", "1", "2", "3"]
    assert "用户取消" in results[-1]["content"] and len(requests) == 1
    with pytest.raises(ValueError):
        agent.resume(True)


def test_oversized_batch_stops_before_execution_or_recording_tool_calls():
    chat, _ = _scripted(_call())
    agent = _agent(chat, lambda args: pytest.fail("工具不得执行"), max_messages=3)
    assert "消息预算" in agent.prompt("问")
    assert [m["role"] for m in agent.messages] == ["user", "assistant"]


@pytest.mark.parametrize(
    ("schema", "args", "problem"),
    [
        ({"properties": {"n": {"type": "integer"}}}, {"n": True}, "参数 n 类型应为 integer"),
        ({"properties": {"n": {"type": "integer"}}}, {"n": 3}, None),
        ({"properties": {"a": {"type": "string", "enum": ["x"]}}}, {"a": "y"}, "参数 a 只能是 x"),
        ({"properties": {}}, {"extra": 1}, None),
        ({"properties": {}}, [], "参数必须是 JSON 对象"),
    ],
)
def test_validate_arguments_boundaries(schema, args, problem):
    assert validate_arguments(schema, args) == problem


# ---- client.chat_tools ----


class _Resp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *a: object) -> None:
        pass

    def read(self) -> bytes:
        return json.dumps(self.payload).encode()


def test_chat_tools_parses_calls_and_echoes_reasoning(monkeypatch):
    sent: list[dict] = []
    payload = {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": "",
                    "reasoning_content": "先查台账",
                    "tool_calls": [
                        {
                            "id": "t1",
                            "type": "function",
                            "function": {"name": "f", "arguments": "{}"},
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }

    def urlopen(req, timeout=0):
        sent.append(json.loads(req.data))
        return _Resp(payload)

    monkeypatch.setattr(client.urllib.request, "urlopen", urlopen)
    usage: list[tuple] = []
    turn = client.chat_tools(
        "http://x/v1",
        "k",
        "m",
        [{"role": "user", "content": "hi"}],
        [{"type": "function", "function": {"name": "f"}}],
        on_usage=lambda *a: usage.append(a),
    )
    assert "response_format" not in sent[0] and sent[0]["tools"][0]["function"]["name"] == "f"
    assert turn.content is None and turn.finish_reason == "tool_calls"
    assert turn.to_message() == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
        ],
        "reasoning_content": "先查台账",
    }
    assert usage == [("m", 10, 2)]


def test_chat_tools_blocks_forbidden_field_in_tool_arguments(monkeypatch):
    def urlopen(req, timeout=0):  # pragma: no cover — 必须在出网前拦截
        raise AssertionError("不应发出请求")

    monkeypatch.setattr(client.urllib.request, "urlopen", urlopen)
    leaked = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "t",
                "type": "function",
                "function": {"name": "f", "arguments": '{"p":"13812345678"}'},
            }
        ],
    }
    with pytest.raises(client.UnsafeRequestError):
        client.chat_tools("http://x/v1", "k", "m", [leaked], [])


def test_chat_tools_malformed_payload_is_readable_error(monkeypatch):
    monkeypatch.setattr(client.urllib.request, "urlopen", lambda req, timeout=0: _Resp({}))
    with pytest.raises(client.LLMResponseError, match="function calling"):
        client.chat_tools("http://x/v1", "k", "m", [{"role": "user", "content": "hi"}], [])
