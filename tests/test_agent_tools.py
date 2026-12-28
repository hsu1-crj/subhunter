"""agent_tools.py 工具集、CLI 与 Web 端到端。Mock LLM 不发真实网络请求（AGENTS.md §9）。"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import pytest

from subhunter import cli, db
from subhunter.agent_tools import build_agent, build_tools
from subhunter.auditor import audit, session
from subhunter.config import Config
from subhunter.llm.agent import PendingConfirmation, ToolError, validate_arguments
from subhunter.llm.client import AssistantTurn, ToolCall
from subhunter.models import DECISION_DONE, DECISION_DROPPED, Txn

TODAY = date(2026, 10, 19)
KNOWN = Path(__file__).resolve().parent.parent / "knowledge"


def _cfg(tmp_path: Path) -> Config:
    return Config(
        db_path=tmp_path / "t.db",
        llm_base_url="http://x/v1",
        llm_api_key="test",
        llm_model="mock",
        llm_model_cheap="mock",
        knowledge_dir=KNOWN,
    )


def _txn(tid: int, day: date, amount: int, merchant: str) -> Txn:
    return Txn(
        txn_id=f"4200003158202606{tid:012d}",
        source="wechat",
        date=day,
        amount_cents=amount,
        merchant_raw=merchant,
        merchant_canonical=merchant,
        memo_masked=f"{merchant}基础版月度订阅",
    )


@pytest.fixture()
def seeded(tmp_path):
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg.db_path)
    db.insert_txns(
        conn,
        [
            _txn(1, date(2026, 7, 1), 1500, "IdleSvc"),
            _txn(2, date(2026, 8, 1), 1500, "IdleSvc"),
            _txn(3, date(2026, 9, 1), 1500, "IdleSvc"),
            _txn(4, date(2026, 9, 20), 2000, "DupSvc"),
            _txn(5, date(2026, 9, 20), 2000, "DupSvc"),
        ],
    )
    audit.run_audit(conn, cfg, TODAY, normalize_fn=lambda c, t, cfg, **kw: t)
    return conn, cfg


def _sid(conn, name: str) -> int:
    return conn.execute(
        "SELECT service_id FROM services WHERE merchant_canonical = ?", (name,)
    ).fetchone()[0]


def test_list_findings_excludes_txn_ids_but_keeps_evidence_in_details(seeded):
    conn, cfg = seeded
    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, profile="legacy_subscription")}
    result = tools["list_findings"].execute({})
    data = json.loads(result.content)
    assert data["count"] == 2
    # 交易 ID 不进入发给模型的 content，避免被 mask 成 *号*
    assert "420000" not in result.content
    # evidence_count 告诉模型有几笔证据，但具体 ID 只在 details 给 UI
    assert all(f["evidence_count"] > 0 for f in data["findings"])
    assert "IdleSvc:idle_suspect" in result.details["evidence"]


def test_record_interrogation_keep_resolves_and_removes_idle_finding(seeded):
    conn, cfg = seeded
    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, profile="legacy_subscription")}
    sid = _sid(conn, "IdleSvc")
    result = tools["record_interrogation"].execute({"service_id": sid, "answer": "keep"})
    data = json.loads(result.content)
    assert data["action"] == "keep" and data["status"] == DECISION_DONE
    # keep 决定已落地 → 下次 list_findings 不再建议质询
    findings = json.loads(tools["list_findings"].execute({}).content)
    assert all(f["service"] != "IdleSvc" for f in findings["findings"])


def test_resolve_decision_done_on_cancel_marks_service_cancelled(seeded):
    conn, cfg = seeded
    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, profile="legacy_subscription")}
    sid = _sid(conn, "IdleSvc")
    dec = session.decide(conn, sid, "cancel", today=TODAY)
    result = tools["resolve_decision"].execute(
        {"decision_id": dec.decision_id, "outcome": DECISION_DONE}
    )
    data = json.loads(result.content)
    assert data["status"] == DECISION_DONE and data["service_status"] == "cancelled"


def test_resolve_decision_rejects_non_open(seeded):
    conn, cfg = seeded
    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, profile="legacy_subscription")}
    sid = _sid(conn, "IdleSvc")
    dec = session.decide(conn, sid, "cancel", executed=True, today=TODAY)
    with pytest.raises(ToolError, match="只有 open 可放弃"):
        tools["resolve_decision"].execute(
            {"decision_id": dec.decision_id, "outcome": DECISION_DROPPED}
        )


def test_decide_with_bad_due_date_raises_readable_error(seeded):
    conn, cfg = seeded
    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, profile="legacy_subscription")}
    sid = _sid(conn, "IdleSvc")
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        tools["decide"].execute({"service_id": sid, "action": "cancel", "due_date": "bad"})


def test_tools_with_unknown_service_raise_helpful_error(seeded):
    conn, cfg = seeded
    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, profile="legacy_subscription")}
    with pytest.raises(ToolError, match="请先调用 list_services"):
        tools["get_service"].execute({"service_id": 999})


def test_agent_e2e_scripted_interrogation_persists_decision(seeded):
    conn, cfg = seeded
    sid = _sid(conn, "IdleSvc")
    requests = []

    def chat(messages, tools):
        requests.append(len(messages))
        if len(requests) == 1:
            return AssistantTurn(
                None,
                [
                    ToolCall(
                        "c1",
                        "record_interrogation",
                        json.dumps({"service_id": sid, "answer": "keep", "reason": "还在用"}),
                    )
                ],
            )
        return AssistantTurn("已记录为保留")

    agent = build_agent(conn, cfg, chat=chat, today=TODAY, profile="legacy_subscription")
    pending = agent.prompt("IdleSvc 还在用")
    assert isinstance(pending, PendingConfirmation)
    assert pending.args == {"service_id": sid, "answer": "keep", "reason": "还在用"}
    assert len(requests) == 1
    assert db.load_decisions(conn, service_id=sid) == []
    assert agent.resume(True) == "已记录为保留"
    assert len(requests) == 2
    dec = db.load_decisions(conn, service_id=sid)[0]
    assert dec.action == "keep" and dec.status == DECISION_DONE


# ---- CLI / Web：在 client.chat_tools 出网层打桩，走真实 build_agent 默认组装 ----


def _fake_chat_tools(script: list[AssistantTurn], seen: list[list[dict]]):
    """按脚本回放；签名与 client.chat_tools 一致，并像真实端点一样回报用量。"""

    def chat_tools(base_url, api_key, model, messages, tools, timeout=30, *, on_usage=None, **kw):
        seen.append(messages)
        if on_usage is not None:
            on_usage(model, 10, 5)
        return script.pop(0)

    return chat_tools


def _llm_env(monkeypatch, cfg: Config) -> None:
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(cfg.db_path))
    monkeypatch.setenv("SUBHUNTER_LLM_BASE_URL", cfg.llm_base_url or "")
    monkeypatch.setenv("SUBHUNTER_LLM_API_KEY", cfg.llm_api_key or "")
    monkeypatch.setenv("SUBHUNTER_LLM_MODEL", cfg.llm_model or "")


def test_cli_agent_without_llm_exits_with_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "t.db"))
    assert cli.main(["agent", "hi"]) == 1
    assert "未配置 LLM" in capsys.readouterr().err


def test_cli_agent_one_shot_prints_steps_and_bills_purpose_agent(seeded, monkeypatch, capsys):
    from subhunter.llm import agent as agent_mod

    conn, cfg = seeded
    conn.close()
    _llm_env(monkeypatch, cfg)
    seen: list[list[dict]] = []
    script = [
        AssistantTurn(
            None, [ToolCall("c1", "get_spending_summary", json.dumps({"month": "2026-09"}))]
        ),
        AssistantTurn("九月共支出 55.00 元"),
    ]
    monkeypatch.setattr(agent_mod, "chat_tools", _fake_chat_tools(script, seen))
    assert cli.main(["agent", "九月花了多少"]) == 0
    out = capsys.readouterr()
    assert out.out.strip() == "九月共支出 55.00 元"
    assert "→ 消费汇总" in out.err
    conn = db.connect(cfg.db_path)
    calls = conn.execute("SELECT model FROM llm_calls WHERE purpose = 'agent'").fetchall()
    assert calls == [("mock",), ("mock",)]  # 每轮请求各记一次成本


# ---- Web ----


@pytest.fixture()
def web_client():
    pytest.importorskip("flask")
    from subhunter.web import create_app

    def make(cfg: Config):
        client = create_app(cfg).test_client()
        client.environ_base["HTTP_X_REQUESTED_WITH"] = "XMLHttpRequest"
        return client

    return make


def test_web_agent_queries_imported_data(seeded, monkeypatch, web_client):
    from subhunter.llm import agent as agent_mod

    conn, cfg = seeded
    legacy_tools = {
        tool.name: tool for tool in build_tools(conn, cfg, profile="legacy_subscription")
    }
    assert len(legacy_tools) == 15
    tools = {
        tool.name: tool
        for tool in build_tools(conn, cfg, knowledge_tools_path=cfg.db_path.with_name("kt.json"))
    }
    assert len(tools) == 14
    assert "read_workspace_file" not in tools
    filters = {"date_from": "2026-09-01", "source": "wechat", "limit": 1}
    assert validate_arguments(tools["query_transactions"].parameters, filters) is None
    assert validate_arguments(tools["list_imports"].parameters, {}) is None
    assert tools["query_transactions"].effect == tools["list_imports"].effect == "read"
    seen = []
    calls = [
        ToolCall("q", "query_transactions", json.dumps(filters)),
        ToolCall("i", "list_imports", "{}"),
    ]
    script = [AssistantTurn(None, calls), AssistantTurn("九月支出 55.00 元。")]
    monkeypatch.setattr(agent_mod, "chat_tools", _fake_chat_tools(script, seen))
    response = web_client(cfg).post("/api/agent", json={"message": "查九月流水与导入历史"})
    assert response.status_code == 200
    assert [s["label"] for s in response.get_json()["steps"]] == ["查询交易", "查看导入历史"]
    contents = [msg["content"] for msg in seen[-1] if msg["role"] == "tool"]
    query, batches = map(json.loads, contents)
    assert query["summary"]["expense_yuan"] == "55.00"
    assert query["returned"] == 1 and query["total"] == 3
    assert batches["imports"] == []
    assert "420000" not in contents[0]


def test_web_agent_keeps_history_server_side_and_returns_steps(seeded, monkeypatch, web_client):
    from subhunter.llm import agent as agent_mod

    _, cfg = seeded
    seen: list[list[dict]] = []
    script = [
        AssistantTurn(
            None, [ToolCall("c1", "get_spending_summary", json.dumps({"month": "2026-09"}))]
        ),
        AssistantTurn("九月共支出 55.00 元"),
        AssistantTurn("好的"),
    ]
    monkeypatch.setattr(agent_mod, "chat_tools", _fake_chat_tools(script, seen))
    client = web_client(cfg)
    first = client.post("/api/agent", json={"message": "九月花了多少"})
    assert first.status_code == 200
    data = first.get_json()
    assert data["reply"] == "九月共支出 55.00 元"
    assert data["steps"] == [
        {
            "name": "get_spending_summary",
            "label": "消费汇总",
            "args": {"month": "2026-09"},
            "ok": True,
            "error": None,
        }
    ]
    second = client.post(
        "/api/agent", json={"message": "谢谢", "conversation_id": data["conversation_id"]}
    )
    assert second.status_code == 200
    # 第二轮请求带上服务端保存的完整历史：system + user + assistant(tool) + tool + assistant + user
    assert [m["role"] for m in seen[2]] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
    ]


def test_web_agent_unknown_conversation_returns_404(seeded, web_client):
    _, cfg = seeded
    resp = web_client(cfg).post("/api/agent", json={"message": "hi", "conversation_id": "gone"})
    assert resp.status_code == 404


def test_web_agent_without_llm_returns_400(tmp_path, web_client):
    cfg = Config(tmp_path / "t.db", None, None, None, None, KNOWN)
    db.connect(cfg.db_path).close()
    resp = web_client(cfg).post("/api/agent", json={"message": "hi"})
    assert resp.status_code == 400
    assert "未配置 LLM" in resp.get_json()["error"]


def test_confirmed_agent_audit_excludes_concurrent_stream(tmp_path, monkeypatch, web_client):
    from subhunter import agent_tools as agent_tools_mod

    orig_build_agent = agent_tools_mod.build_agent
    monkeypatch.setattr(
        agent_tools_mod,
        "build_agent",
        lambda *a, **kw: orig_build_agent(*a, profile="legacy_subscription", **kw),
    )
    client = web_client(_cfg(tmp_path))
    script = [AssistantTurn(None, [ToolCall("a", "run_audit", "{}")]), AssistantTurn("审计完成")]
    monkeypatch.setattr("subhunter.llm.agent.chat_tools", _fake_chat_tools(script, []))
    card = client.post("/api/agent", json={"message": "运行审计"}).get_json()
    ticket = {
        "conversation_id": card["conversation_id"],
        "pending_id": card["pending"]["id"],
        "approved": True,
    }
    app = client.application
    entered, release = threading.Event(), threading.Event()
    run_audit = audit.run_audit

    def hold_audit(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return run_audit(*args, **kwargs)

    def confirm():
        headers = {
            "Origin": "http://localhost",
            "X-Requested-With": "XMLHttpRequest",
            "X-Subhunter-CSRF": app.config["AGENT_CSRF"],
        }
        with app.test_client() as worker:
            return worker.post("/api/agent/confirm", json=ticket, headers=headers)

    monkeypatch.setattr(audit, "run_audit", hold_audit)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(confirm)
        try:
            assert entered.wait(5)
            assert client.post("/api/audit/stream").status_code == 409
        finally:
            release.set()
        result = first.result().get_json()
        assert [(s["name"], s["ok"]) for s in result["steps"]] == [("run_audit", True)]
    assert b"event: done" in client.post("/api/audit/stream").data


def test_web_agent_consumes_each_card_once_across_requests(seeded, monkeypatch, web_client):
    from subhunter.llm import agent as agent_mod
    from subhunter.llm.client import LLMResponseError

    conn, cfg = seeded
    entered, release = threading.Event(), threading.Event()
    seen = []

    def chat(base_url, api_key, model, messages, tools, **kwargs):
        seen.append(messages)
        if len(seen) == 1:
            args = json.dumps(
                {
                    "mode": "create",
                    "month": "2026-10",
                    "title": "控制十月餐饮",
                    "target_yuan": "800",
                    "category": "food",
                }
            )
            return AssistantTurn(
                None, [ToolCall(i, "record_spending_goal", args) for i in ("a", "b")]
            )
        if len(seen) == 2:
            entered.set()
            assert release.wait(5)
            raise LLMResponseError("模型暂时不可用")
        return AssistantTurn("已核对")

    monkeypatch.setattr(agent_mod, "chat_tools", chat)
    client = web_client(cfg)
    ask = "/api/agent"
    confirm = "/api/agent/confirm"
    first = client.post(ask, json={"message": "记录餐饮目标"}).get_json()
    cid = first["conversation_id"]
    ticket = {"conversation_id": cid, "pending_id": first["pending"]["id"], "approved": True}
    headers = {
        "Origin": "http://localhost",
        "X-Subhunter-CSRF": client.application.config["AGENT_CSRF"],
    }
    assert (
        client.post(confirm, json=ticket, headers={"Origin": "http://localhost"}).status_code == 403
    )
    assert (
        client.post(
            confirm, json=ticket, headers={**headers, "Origin": "https://other.example"}
        ).status_code
        == 403
    )
    assert (
        client.post(confirm, json={**ticket, "effect": "read"}, headers=headers).status_code == 400
    )
    assert client.post(ask, json={"conversation_id": cid, "message": "绕过确认"}).status_code == 409
    assert db.load_spending_goals(conn, month="2026-10") == []
    second = client.post(confirm, json=ticket, headers=headers).get_json()["pending"]
    assert second["id"] != ticket["pending_id"]
    assert client.post(confirm, json=ticket, headers=headers).status_code == 409
    assert len(db.load_spending_goals(conn, month="2026-10")) == 1
    ticket.update(pending_id=second["id"], approved=False)

    def reject():
        with client.application.test_client() as worker:
            return worker.post(
                confirm, json=ticket, headers={**headers, "X-Requested-With": "XMLHttpRequest"}
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(reject)
        try:
            assert entered.wait(5)
            assert client.post(confirm, json=ticket, headers=headers).status_code == 409
        finally:
            release.set()
        assert future.result().status_code == 502
    assert client.post(confirm, json=ticket, headers=headers).status_code == 409
    assert client.post(ask, json={"conversation_id": cid, "message": "核对"}).status_code == 200
    results = [m for m in seen[-1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == ["a", "b"]
    assert json.loads(results[0]["content"])["title"] == "控制十月餐饮"
    assert "用户取消" in results[1]["content"]
    assert len(db.load_spending_goals(conn, month="2026-10")) == 1


@pytest.mark.parametrize("answer,expected", [("y", 1), ("", 0), ("no", 0)])
def test_cli_agent_prompts_before_recording_decision(seeded, monkeypatch, capsys, answer, expected):
    from subhunter.llm import agent as agent_mod

    conn, cfg = seeded
    _llm_env(monkeypatch, cfg)
    call = ToolCall(
        "c",
        "set_budget",
        json.dumps({"scope_type": "total", "limit_yuan": "2000", "month": "2026-10"}),
    )
    seen = []
    monkeypatch.setattr(
        agent_mod,
        "chat_tools",
        _fake_chat_tools([AssistantTurn(None, [call]), AssistantTurn("完成")], seen),
    )
    monkeypatch.setattr("builtins.input", lambda: answer)
    assert cli.main(["agent", "设十月总预算 2000 元"]) == 0
    output = capsys.readouterr()
    assert "[y/N]" in output.err and output.out.strip() == "完成"
    assert len(db.load_budgets(conn, month="2026-10")) == expected
