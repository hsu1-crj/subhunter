"""Wave E 专项验收测试：MCP 回归、日常规则、Skill Playbook、Harness 上下文/Diff/SSE 与持久化。"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pytest

from subhunter import cli, db, mask, skills
from subhunter.agent_tools import build_agent, build_ledger_context, build_page_context, build_tools
from subhunter.config import Config
from subhunter.llm import agent as agent_mod
from subhunter.llm import normalize, prompts
from subhunter.llm.agent import Agent, AgentTool, PendingConfirmation, ToolResult
from subhunter.llm.client import AssistantTurn, ToolCall
from subhunter.models import Txn

TODAY = date(2026, 10, 15)
KNOWN = Path(__file__).resolve().parent.parent / "knowledge"


def _cfg(tmp_path: Path, *, llm: bool = True) -> Config:
    return Config(
        db_path=tmp_path / "wave_e.db",
        llm_base_url="http://example.invalid/v1" if llm else None,
        llm_api_key="sk-test" if llm else None,
        llm_model="mock-main" if llm else None,
        llm_model_cheap="mock-cheap" if llm else None,
        knowledge_dir=KNOWN,
    )


def _seed_db(tmp_path: Path, *, llm: bool = True) -> tuple[Config, Path]:
    cfg = _cfg(tmp_path, llm=llm)
    kt_path = tmp_path / "knowledge-tools.json"
    with closing(db.connect(cfg.db_path)) as conn:
        db.insert_txns(
            conn,
            [
                Txn(
                    "S-0901",
                    "wechat",
                    date(2026, 9, 5),
                    10000,
                    "美团外卖订单01",
                    merchant_canonical="美团外卖",
                    category="food",
                    direction="支出",
                ),
                Txn(
                    "S-0902",
                    "wechat",
                    date(2026, 9, 10),
                    6000,
                    "盒马鲜生门店",
                    merchant_canonical="盒马鲜生",
                    category="groceries",
                    direction="支出",
                ),
                Txn(
                    "4200003158202610000000000001",
                    "wechat",
                    date(2026, 10, 2),
                    32000,
                    "星云书店",
                    merchant_canonical="星云书店",
                    category="other",
                    memo_masked="含敏感手机 13812345678",
                    merchant_counterparty="合成收款人甲",
                    direction="支出",
                    charged_at=datetime(2026, 10, 2, 10, 0, 0),
                ),
                Txn(
                    "S-1002",
                    "alipay",
                    date(2026, 10, 5),
                    8000,
                    "瑞幸咖啡",
                    merchant_canonical="瑞幸咖啡",
                    category="food",
                    direction="支出",
                ),
            ],
        )
    return cfg, kt_path


def _parse_sse(raw_text: str) -> list[tuple[str, dict]]:
    frames: list[tuple[str, dict]] = []
    event_name = ""
    for line in raw_text.splitlines():
        if line.startswith("event: "):
            event_name = line[7:].strip()
        elif line.startswith("data: "):
            frames.append((event_name, json.loads(line[6:])))
    return frames


# ---- E1：设置页极简化回归（移除前端 MCP 表单与调试路由，保留底层库能力） ----


def test_settings_page_simplified_and_mcp_web_route_removed(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("flask")
    from subhunter.web import create_app

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    cfg, _ = _seed_db(tmp_path)
    app = create_app(cfg)
    client = app.test_client()

    page = client.get("/settings")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    # 面向普通用户的预设与联网开关存在，MCP 开发者表单不再暴露
    assert 'data-preset="deepseek"' in html
    assert 'name="online_lookup"' in html
    for dev_token in (
        'name="mcp_enabled"',
        'name="mcp_url"',
        'name="mcp_tool"',
        'id="mcp-list-tools"',
        'name="mcp_allow_local"',
        "Streamable HTTP",
    ):
        assert dev_token not in html

    # Web 层 MCP 工具枚举接口与独立商户知识页均已下线
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "X-Subhunter-CSRF": app.config["SETTINGS_CSRF"],
    }
    assert (
        client.post("/api/settings/knowledge-tools/mcp/tools", json={}, headers=headers).status_code
        == 404
    )
    assert client.get("/merchant-knowledge").status_code == 404

    # 联网参考总开关正常切换并落盘
    resp = client.post(
        "/api/settings/knowledge-tools",
        json={"online_lookup": True},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.get_json() == {
        "ok": True,
        "online_lookup": True,
        "settings": {"builtin_search": True, "builtin_pages": True},
    }


# ---- E2：日常消费快路径与集中式 Prompt ----


def test_daily_spending_rule_patterns_cover_v5_categories(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, llm=False)
    samples = [
        ("美团外卖-午饭", "美团外卖", "food"),
        ("盒马鲜生-朝阳店", "盒马鲜生", "groceries"),
        ("滴滴快车订单", "滴滴出行", "transport"),
        ("国家电网电费", "国家电网", "housing"),
        ("哔哩哔哩大会员", "哔哩哔哩", "entertainment"),
        ("OpenAI ChatGPT", "OpenAI", "digital_service"),
    ]
    txns = [
        Txn(f"T{i}", "wechat", TODAY, 2500, raw, direction="支出")
        for i, (raw, _, _) in enumerate(samples, 1)
    ]
    with closing(db.connect(cfg.db_path)) as conn:
        db.insert_txns(conn, txns)
        res = normalize.normalize_txns(conn, txns, cfg)
        assert res.cached_hits == len(samples)
        assert res.llm_calls == 0 and res.unresolved == 0
        for txn, (_, expected_canonical, expected_cat) in zip(txns, samples, strict=True):
            assert txn.merchant_canonical == expected_canonical
            assert txn.category == expected_cat


def test_skill_prompts_centralized_in_llm_prompts() -> None:
    assert "严禁编造" in prompts.MONTHLY_REVIEW_SYSTEM
    assert "一次性刚需" in prompts.ANOMALY_EXPLAIN_SYSTEM
    from subhunter.skills import anomaly_explain, monthly_review

    assert monthly_review.MONTHLY_REVIEW_SYSTEM is prompts.MONTHLY_REVIEW_SYSTEM
    assert anomaly_explain.ANOMALY_EXPLAIN_SYSTEM is prompts.ANOMALY_EXPLAIN_SYSTEM


# ---- E3：声明式 Skill Playbook、只读新工具、删除接口与 CLI ----


def test_playbooks_progressive_disclosure_and_new_tools(tmp_path: Path) -> None:
    playbooks = skills.list_playbooks()
    assert [pb.name for pb in playbooks] == [
        "anomaly_explain",
        "budget_coach",
        "export_guide",
        "monthly_review",
    ]
    for pb in playbooks:
        assert pb.title and pb.description and pb.body and pb.triggers

    cfg, kt_path = _seed_db(tmp_path)
    with closing(db.connect(cfg.db_path)) as conn:
        ov = db.upsert_category_override(conn, "星云书店", "education", note="买书")
        tools = {
            t.name: t for t in build_tools(conn, cfg, today=TODAY, knowledge_tools_path=kt_path)
        }

        loaded = json.loads(tools["load_skill"].execute({"name": "budget_coach"}).content)
        assert loaded["name"] == "budget_coach"
        assert "propose_budget_plan" in loaded["recommended_tools"]
        assert "85%" in loaded["sop"]

        overrides = json.loads(tools["list_category_overrides"].execute({}).content)
        assert overrides["count"] == 1
        assert overrides["overrides"][0]["match_key"] == "星云书店"
        assert db.delete_category_override(conn, ov.override_id or 0) is True
        assert db.load_category_overrides(conn) == []

        plan = json.loads(tools["propose_budget_plan"].execute({"month": "2026-10"}).content)
        assert plan["month"] == "2026-10"
        assert plan["sample_months"] == ["2026-09"]
        assert plan["total_median_yuan"] == "160.00"
        assert plan["total_conservative_yuan"] == "136.00"
        assert plan["total_balanced_yuan"] == "160.00"


def test_cli_skill_list_and_summary_review_offline(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, _ = _seed_db(tmp_path, llm=False)
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(cfg.db_path))
    monkeypatch.delenv("SUBHUNTER_LLM_API_KEY", raising=False)

    assert cli.main(["skill", "list"]) == 0
    out_list = capsys.readouterr().out
    assert "/monthly_review" in out_list and "/budget_coach" in out_list

    assert cli.main(["summary", "--month", "2026-10", "--review"]) == 0
    out_review = capsys.readouterr().out
    assert "月度消费体检报告（2026-10）" in out_review
    assert "离线体检总结" in out_review


# ---- E4：工作记忆快照、HITL Diff Preview、防死循环守卫、SSE 流与会话持久化 ----


def test_ledger_context_and_page_context_no_pii_leak(tmp_path: Path) -> None:
    cfg, kt_path = _seed_db(tmp_path)
    with closing(db.connect(cfg.db_path)) as conn:
        snap = build_ledger_context(conn, today=TODAY, knowledge_tools_path=kt_path)
        assert "4 笔非转账交易" in snap
        assert "2026-09-05 ~ 2026-10-05" in snap
        assert "最新有数据月 2026-10" in snap
        assert "待细化归类（other）1 笔" in snap
        for forbidden in ("4200003158202610", "合成收款人甲", "13812345678", "星云书店"):
            assert forbidden not in snap
        assert not mask.forbidden_fields(snap)

        pctx = build_page_context(
            {
                "selected_month": "2026-10",
                "focus_category": "food",
                "focus_merchant": "瑞幸咖啡 13812345678",
                "focus_anomaly": "单笔大额离群",
            }
        )
        assert "2026-10" in pctx and "餐饮外卖（food）" in pctx
        assert "13812345678" not in pctx

        agent = build_agent(
            conn,
            cfg,
            chat=lambda m, t: AssistantTurn("ok"),
            today=TODAY,
            knowledge_tools_path=kt_path,
            page_context={"selected_month": "2026-10", "focus_category": "food"},
        )
        assert "<ledger_context>" in agent.system_prompt
        assert "<available_skills>" in agent.system_prompt
        assert "<page_context>" in agent.system_prompt


def test_hitl_preview_immutability_and_duplicate_read_guard(tmp_path: Path) -> None:
    cfg, kt_path = _seed_db(tmp_path)
    with closing(db.connect(cfg.db_path)) as conn:
        script = iter(
            [
                AssistantTurn(
                    None,
                    [
                        ToolCall(
                            "w1",
                            "reclassify_merchant",
                            json.dumps({"match_key": "星云书店", "category": "education"}),
                        )
                    ],
                ),
                AssistantTurn("已更新星云书店分类"),
            ]
        )
        agent = build_agent(
            conn,
            cfg,
            chat=lambda m, t: next(script),
            today=TODAY,
            knowledge_tools_path=kt_path,
        )
        pending = agent.prompt("把星云书店改为学习教育")
        assert isinstance(pending, PendingConfirmation)
        preview = pending.preview
        assert "星云书店" in preview["title"]
        assert "历史 1 笔" in preview["impact"]
        # 篡改返回对象不得影响服务端状态
        preview["title"] = "tampered"
        assert "星云书店" in pending.preview["title"]
        assert agent.resume(True) == "已更新星云书店分类"

    # 连续相同只读调用防死循环守卫 + duration_ms 记录
    exec_count = 0

    def read_exec(args: dict) -> ToolResult:
        nonlocal exec_count
        exec_count += 1
        return ToolResult("ok")

    turns = iter(
        [
            AssistantTurn(None, [ToolCall("c1", "ping", '{"q":"same"}')]),
            AssistantTurn(None, [ToolCall("c2", "ping", '{"q":"same"}')]),
            AssistantTurn("收到"),
        ]
    )
    events = []
    guard_agent = Agent(
        system_prompt="sys",
        tools=[
            AgentTool(
                "ping",
                "测试读",
                "ping",
                {"type": "object", "properties": {"q": {"type": "string"}}},
                read_exec,
            )
        ],
        chat=lambda m, t: next(turns),
    )
    guard_agent.subscribe(events.append)
    assert guard_agent.prompt("test") == "收到"
    assert exec_count == 1  # 第二次相同只读被拦截未执行
    ends = [e for e in events if e.type == "tool_execution_end"]
    assert len(ends) == 2
    assert isinstance(ends[0].data["duration_ms"], int)
    assert ends[1].data["result"].is_error
    assert "该查询已执行" in ends[1].data["result"].content


def test_agent_sse_stream_confirm_and_conversation_persistence(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("flask")
    from subhunter.web import create_app

    cfg, _ = _seed_db(tmp_path)
    turns = iter(
        [
            AssistantTurn(
                None,
                [ToolCall("r1", "get_spending_summary", json.dumps({"month": "2026-10"}))],
            ),
            AssistantTurn(
                None,
                [
                    ToolCall(
                        "w1",
                        "set_budget",
                        json.dumps(
                            {
                                "scope_type": "category",
                                "category": "food",
                                "limit_yuan": 500,
                                "month": "2026-10",
                            }
                        ),
                    )
                ],
            ),
            AssistantTurn("已为您设置 2026-10 餐饮预算 500.00 元。"),
        ]
    )
    monkeypatch.setattr(agent_mod, "chat_tools", lambda *a, **kw: next(turns))

    app = create_app(cfg)
    client = app.test_client()
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "http://localhost",
        "X-Subhunter-CSRF": app.config["AGENT_CSRF"],
    }

    resp = client.post(
        "/api/agent/stream",
        json={
            "message": "看看十月消费并把餐饮预算设为 500",
            "page_context": {"selected_month": "2026-10"},
        },
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.mimetype == "text/event-stream"
    frames = _parse_sse(resp.get_data(as_text=True))
    event_names = [name for name, _ in frames]
    assert event_names == [
        "turn_start",
        "tool_start",
        "tool_end",
        "turn_start",
        "confirmation_required",
        "done",
    ]
    tool_end_payload = frames[2][1]
    assert tool_end_payload["ok"] is True
    assert isinstance(tool_end_payload["duration_ms"], int)
    assert len(tool_end_payload["evidence_preview"]) >= 1
    assert "4200003158202610" not in json.dumps(tool_end_payload, ensure_ascii=False)
    assert "合成收款人甲" not in json.dumps(tool_end_payload, ensure_ascii=False)

    confirm_payload = frames[4][1]
    cid = confirm_payload["conversation_id"]
    pending = confirm_payload["pending"]
    assert (
        pending["preview"]["title"] == "设置 2026-10 餐饮外卖"
        or "餐饮外卖" in pending["preview"]["title"]
    )

    # 缺失 CSRF 的确认流必须被拒
    bad_confirm = client.post(
        "/api/agent/confirm/stream",
        json={"conversation_id": cid, "pending_id": pending["id"], "approved": True},
        headers={"X-Requested-With": "XMLHttpRequest", "Origin": "http://localhost"},
    )
    assert bad_confirm.status_code == 403

    # 合法确认流执行写入并持久化会话
    resp2 = client.post(
        "/api/agent/confirm/stream",
        json={"conversation_id": cid, "pending_id": pending["id"], "approved": True},
        headers=headers,
    )
    assert resp2.status_code == 200
    frames2 = _parse_sse(resp2.get_data(as_text=True))
    assert [name for name, _ in frames2] == [
        "tool_start",
        "tool_end",
        "turn_start",
        "reply",
        "done",
    ]
    assert "500.00" in frames2[3][1]["reply"]

    # 模拟重启服务（新建 create_app）：会话历史仍可恢复，旧待确认卡不可重放
    app_restarted = create_app(cfg)
    client2 = app_restarted.test_client()
    listed = client2.get("/api/agent/conversations")
    assert listed.status_code == 200
    assert any(c["conversation_id"] == cid for c in listed.get_json()["conversations"])

    detail = client2.get(f"/api/agent/conversations/{cid}")
    assert detail.status_code == 200
    assert len(detail.get_json()["messages"]) >= 2
    assert detail.get_json()["pending"] is None

    replay = client2.post(
        "/api/agent/confirm/stream",
        json={"conversation_id": cid, "pending_id": pending["id"], "approved": True},
        headers={
            "X-Requested-With": "XMLHttpRequest",
            "Origin": "http://localhost",
            "X-Subhunter-CSRF": app_restarted.config["AGENT_CSRF"],
        },
    )
    assert replay.status_code in (404, 409)


def test_spending_golden_dataset_loads_all_ten_categories_safely() -> None:
    from finetune.eval import load_samples
    from subhunter.models import SPENDING_CATEGORIES

    golden_path = (
        Path(__file__).resolve().parent.parent / "finetune" / "golden" / "spending_merchants.json"
    )
    samples = load_samples(golden_path)
    assert len(samples) >= 60
    cats = {s["truth"]["category"] for s in samples}
    assert cats == set(SPENDING_CATEGORIES)
    for sample in samples:
        assert not mask.forbidden_fields(sample["messages"][1]["content"])


def test_restart_after_pending_confirmation_drops_dangling_tool_calls(
    tmp_path: Path, monkeypatch
) -> None:
    """暂停在待确认状态 → 模拟重启重载会话 → 发新消息时绝无悬空 assistant(tool_calls)。"""
    pytest.importorskip("flask")
    from subhunter.web import create_app

    cfg, _ = _seed_db(tmp_path)
    first_turns = iter(
        [
            AssistantTurn(
                None,
                [
                    ToolCall(
                        "w-dangling",
                        "set_budget",
                        json.dumps({"scope_type": "total", "limit_yuan": 2000, "month": "2026-10"}),
                    )
                ],
            )
        ]
    )
    monkeypatch.setattr(agent_mod, "chat_tools", lambda *a, **kw: next(first_turns))

    app1 = create_app(cfg)
    client1 = app1.test_client()
    headers = {"X-Requested-With": "XMLHttpRequest", "Origin": "http://localhost"}
    resp = client1.post("/api/agent", json={"message": "设本月总预算 2000"}, headers=headers)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body.get("pending") is not None
    cid = body["conversation_id"]

    # 模拟服务重启后继续在同一 conversation_id 发新问题
    sent_messages: list[list[dict]] = []

    def fake_after_restart(base_url, api_key, model, messages, tools, **kwargs):
        sent_messages.append(messages)
        return AssistantTurn("已重新回答。")

    monkeypatch.setattr(agent_mod, "chat_tools", fake_after_restart)
    app2 = create_app(cfg)
    client2 = app2.test_client()
    resp2 = client2.post(
        "/api/agent",
        json={"conversation_id": cid, "message": "算了，先看看本月支出"},
        headers=headers,
    )
    assert resp2.status_code == 200
    assert resp2.get_json()["reply"] == "已重新回答。"
    assert sent_messages
    for msg in sent_messages[0]:
        if msg.get("role") == "assistant":
            assert not msg.get("tool_calls"), "重启恢复后的消息历史不得包含悬空 tool_calls"


def test_write_tool_semantic_validation_rejects_before_hitl_pause(tmp_path: Path) -> None:
    """写工具语义缺参时直接返回 is_error=True 给模型自愈，不弹空白 HITL 确认卡。"""
    cfg, kt_path = _seed_db(tmp_path)
    with closing(db.connect(cfg.db_path)) as conn:
        turns = iter(
            [
                AssistantTurn(
                    None,
                    [ToolCall("bad-b", "set_budget", json.dumps({"scope_type": "total"}))],
                ),
                AssistantTurn(
                    None,
                    [
                        ToolCall(
                            "bad-g",
                            "record_spending_goal",
                            json.dumps({"mode": "create", "month": "2026-10"}),
                        )
                    ],
                ),
                AssistantTurn("请告诉我具体预算金额和目标标题。"),
            ]
        )
        events = []
        agent = build_agent(
            conn,
            cfg,
            chat=lambda m, t: next(turns),
            today=TODAY,
            knowledge_tools_path=kt_path,
        )
        agent.subscribe(events.append)
        out = agent.prompt("帮我设个预算和目标")
        assert isinstance(out, str)
        assert not any(e.type == "tool_confirmation_required" for e in events)
        ends = [e for e in events if e.type == "tool_execution_end"]
        assert len(ends) == 2
        assert all(e.data["result"].is_error for e in ends)
        assert "limit_yuan" in ends[0].data["result"].content
        assert "title" in ends[1].data["result"].content


def test_ping_pong_read_loop_guard_blocks_ab_ab_and_resets_after_write() -> None:
    """防死循环守卫按 prompt 周期追踪集合，拦截 A→B→A→B 乒乓循环，写工具成功后清空。"""
    read_calls: list[str] = []

    def do_read(args: dict) -> ToolResult:
        read_calls.append(args["q"])
        return ToolResult(f"ok:{args['q']}")

    def do_write(args: dict) -> ToolResult:
        return ToolResult(f"wrote:{args['q']}")

    schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    turns = iter(
        [
            AssistantTurn(None, [ToolCall("c1", "rd", '{"q":"A"}')]),
            AssistantTurn(None, [ToolCall("c2", "rd", '{"q":"B"}')]),
            AssistantTurn(None, [ToolCall("c3", "rd", '{"q":"A"}')]),
            AssistantTurn(None, [ToolCall("c4", "wr", '{"q":"X"}')]),
            AssistantTurn(None, [ToolCall("c5", "rd", '{"q":"A"}')]),
            AssistantTurn("完成"),
        ]
    )
    events = []
    agent = Agent(
        system_prompt="sys",
        tools=[
            AgentTool("rd", "读", "read", schema, do_read, effect="read"),
            AgentTool("wr", "写", "write", schema, do_write, effect="write"),
        ],
        chat=lambda m, t: next(turns),
    )
    agent.subscribe(events.append)
    pending = agent.prompt("test")
    assert isinstance(pending, PendingConfirmation)
    assert read_calls == ["A", "B"]  # 第 3 轮的 A 被乒乓守卫拦截
    assert agent.resume(True) == "完成"
    assert read_calls == ["A", "B", "A"]  # 写工具成功后允许重新读取 A
    ends = [e for e in events if e.type == "tool_execution_end"]
    assert ends[2].data["result"].is_error and "该查询已执行" in ends[2].data["result"].content
    assert not ends[-1].data["result"].is_error


def test_build_page_context_filters_local_counterparty_and_preview_no_table_jargon(
    tmp_path: Path,
) -> None:
    """focus_merchant 命中交易对方时被过滤；HITL 预览文案不暴露数据库表名。"""
    cfg, kt_path = _seed_db(tmp_path)
    with closing(db.connect(cfg.db_path)) as conn:
        filtered = build_page_context(
            {"selected_month": "2026-10", "focus_merchant": "合成收款人甲"}, conn=conn
        )
        assert "2026-10" in filtered
        assert "合成收款人甲" not in filtered

        safe = build_page_context(
            {"selected_month": "2026-10", "focus_merchant": "瑞幸咖啡"}, conn=conn
        )
        assert "瑞幸咖啡" in safe

        tools = {
            t.name: t for t in build_tools(conn, cfg, today=TODAY, knowledge_tools_path=kt_path)
        }
        b_prev = tools["set_budget"].preview(
            {"scope_type": "total", "limit_yuan": 1500, "month": "2026-10"}
        )
        g_prev = tools["record_spending_goal"].preview(
            {"mode": "create", "month": "2026-10", "title": "控制外卖", "target_yuan": 500}
        )
        assert "budgets 表" not in b_prev["impact"]
        assert "spending_goals" not in g_prev["impact"]
