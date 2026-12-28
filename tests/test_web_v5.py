"""V5 Web UI 测试：消费总览仪表盘、预算/目标/分类纠错 API 与消费顾问页。"""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest

pytest.importorskip("flask")

from subhunter import db
from subhunter.config import Config
from subhunter.llm.client import AssistantTurn, ToolCall
from subhunter.models import Txn
from subhunter.web import create_app


def _client(cfg: Config, *, xhr: bool = True):
    client = create_app(cfg).test_client()
    if xhr:
        client.environ_base["HTTP_X_REQUESTED_WITH"] = "XMLHttpRequest"
    return client


def _seed_v5_data(tmp_path) -> Config:
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "v5.db")})
    conn = db.connect(cfg.db_path)
    try:
        db.insert_txns(
            conn,
            [
                # 上月（2026-09）消费基准
                Txn(
                    txn_id="S1",
                    source="alipay",
                    date=date(2026, 9, 5),
                    amount_cents=10000,
                    merchant_raw="美团外卖",
                    merchant_canonical="美团外卖",
                    category="food",
                ),
                Txn(
                    txn_id="S2",
                    source="alipay",
                    date=date(2026, 9, 10),
                    amount_cents=5000,
                    merchant_raw="滴滴出行",
                    merchant_canonical="滴滴出行",
                    category="transport",
                ),
                # 本月（2026-10）：餐饮环比显著上涨 + 单笔大额离群 + 24h 重复扣款 + 退款
                Txn(
                    txn_id="O1",
                    source="alipay",
                    date=date(2026, 10, 2),
                    amount_cents=35000,
                    merchant_raw="合成餐厅",
                    merchant_canonical="合成餐厅",
                    category="food",
                ),
                Txn(
                    txn_id="O2",
                    source="wechat",
                    date=date(2026, 10, 3),
                    amount_cents=5000,
                    merchant_raw="合成咖啡",
                    merchant_canonical="合成咖啡",
                    category="food",
                    charged_at=datetime(2026, 10, 3, 9, 0, 0),
                ),
                Txn(
                    txn_id="O3",
                    source="wechat",
                    date=date(2026, 10, 3),
                    amount_cents=5000,
                    merchant_raw="合成咖啡",
                    merchant_canonical="合成咖啡",
                    category="food",
                    charged_at=datetime(2026, 10, 3, 9, 5, 0),
                ),
                Txn(
                    txn_id="O4",
                    source="alipay",
                    date=date(2026, 10, 4),
                    amount_cents=-2000,
                    merchant_raw="合成餐厅退款",
                    merchant_canonical="合成餐厅",
                    category="food",
                ),
                Txn(
                    txn_id="O5",
                    source="alipay",
                    date=date(2026, 10, 6),
                    amount_cents=8000,
                    merchant_raw="合成书店",
                    merchant_canonical="合成书店",
                    category="education",
                ),
            ],
        )
        db.upsert_budget(conn, "total", "", "2026-10", 60000)
        db.upsert_budget(conn, "category", "food", "2026-10", 30000)
        db.create_spending_goal(
            conn, "2026-10", "控制十月餐饮", 35000, category="food", note="减少夜宵"
        )
    finally:
        conn.close()
    return cfg


def test_dashboard_v5_renders_overview_budgets_anomalies_goals_and_preserves_monochrome(tmp_path):
    cfg = _seed_v5_data(tmp_path)
    client = _client(cfg)
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    # 静态 CSS/JS 拆出且保留极简深浅主题 + 财务语义色 Token
    assert "/static/css/app.css" in html
    assert "/static/js/app.js" in html
    assert "/static/js/agent.js" in html
    css = client.get("/static/css/app.css").get_data(as_text=True)
    assert "--bg: #09090b;" in css
    assert '[data-theme="light"]' in css
    for token in ("--semantic-ok", "--semantic-warn", "--semantic-danger", "--semantic-info"):
        assert token in css
    assert "magnetic-card" in html
    assert "<span>subhunter</span>" in html
    assert "个人智能记账本" in html
    assert "donut-svg" in html
    assert 'id="copilot-drawer"' in html
    assert 'id="import-modal"' in html

    # V5 主卡：月度消费总览与分类占比
    assert "2026-10 月度消费总览与分类占比" in html
    assert "¥510.00" in html  # 350 + 50 + 50 - 20 + 80 = 510.00
    assert "¥530.00" in html  # gross
    assert "退款 -¥20.00" in html
    assert "餐饮外卖" in html and "学习教育" in html
    assert "v5-bar-fill" in html

    # V5 预算与消费目标卡片
    assert "预算与消费目标" in html
    assert "总预算" in html and "¥600.00" in html
    assert "已超支" in html  # 餐饮 430 > 300
    assert "控制十月餐饮" in html
    assert 'id="budget-inline-form"' in html
    assert 'id="goal-inline-form"' in html

    # V5 消费异动与环比提醒卡片 + /agent 入口
    assert "消费异动与环比提醒" in html
    assert "环比暴涨" in html
    assert "疑似重复扣款" in html
    assert "合成咖啡" in html
    assert 'href="/agent"' in html and "向消费顾问追问原因" in html

    # 旧版订阅台账与风险卡片收折进 <details class="... legacy-subscription-panel">
    assert 'class="magnetic-card legacy-subscription-panel"' in html
    assert 'id="subscription-ledger"' in html
    assert 'id="cards-flow"' in html


def test_dashboard_v5_month_switch_and_invalid_month_fallback(tmp_path):
    cfg = _seed_v5_data(tmp_path)
    client = _client(cfg)
    sep = client.get("/?month=2026-09").get_data(as_text=True)
    assert "2026-09 月度消费总览与分类占比" in sep
    assert "¥150.00" in sep
    assert "滴滴出行" in sep

    # 非法月份参数安全回退到最新有数据月份，不报 500
    fallback = client.get("/?month=not-a-month")
    assert fallback.status_code == 200
    assert "2026-10 月度消费总览与分类占比" in fallback.get_data(as_text=True)


def test_api_budgets_upsert_validation_and_xhr_guard(tmp_path):
    cfg = _seed_v5_data(tmp_path)
    client = _client(cfg)

    # 创建总预算模板（元字符串含角分 → int 分）
    resp = client.post(
        "/api/budgets",
        json={"scope_type": "total", "scope_key": "", "month": "", "limit_yuan": "2500.50"},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["budget"]["limit_cents"] == 250050
    assert data["budget"]["limit_yuan"] == "2500.50"

    # 创建分类预算
    cat_resp = client.post(
        "/api/budgets",
        json={
            "scope_type": "category",
            "scope_key": "transport",
            "month": "2026-11",
            "limit_yuan": 400,
        },
    )
    assert cat_resp.status_code == 200
    assert cat_resp.get_json()["budget"]["limit_cents"] == 40000

    # 校验拒绝非法请求
    for bad_payload in (
        {"scope_type": "bad", "limit_yuan": 100},
        {"scope_type": "total", "scope_key": "food", "limit_yuan": 100},
        {"scope_type": "category", "scope_key": "unknown_cat", "limit_yuan": 100},
        {"scope_type": "total", "month": "2026-13", "limit_yuan": 100},
        {"scope_type": "total", "limit_yuan": "0"},
        {"scope_type": "total", "limit_yuan": "-10"},
        {"scope_type": "total", "limit_yuan": "12.345"},
        {"scope_type": "total"},
    ):
        r = client.post("/api/budgets", json=bad_payload)
        assert r.status_code == 400
        assert r.get_json()["error"]

    # 非 JSON → 415
    assert client.post("/api/budgets", data={"limit_yuan": "100"}).status_code == 415

    # 缺 XHR 头 / 跨源 Origin → 403
    no_xhr = _client(cfg, xhr=False)
    assert (
        no_xhr.post("/api/budgets", json={"scope_type": "total", "limit_yuan": 100}).status_code
        == 403
    )
    assert (
        client.post(
            "/api/budgets",
            json={"scope_type": "total", "limit_yuan": 100},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )


def test_api_goals_create_update_validation_and_xhr_guard(tmp_path):
    cfg = _seed_v5_data(tmp_path)
    client = _client(cfg)

    created = client.post(
        "/api/goals",
        json={
            "mode": "create",
            "month": "2026-11",
            "title": "十一月购物节制 13800138000",
            "target_yuan": "600.25",
            "category": "shopping",
            "note": "双十一预算",
        },
    )
    assert created.status_code == 200
    goal = created.get_json()["goal"]
    assert goal["target_cents"] == 60025
    assert goal["target_yuan"] == "600.25"
    assert "13800138000" not in goal["title"]

    updated = client.post(
        "/api/goals",
        json={"mode": "update", "goal_id": goal["goal_id"], "status": "achieved", "note": "达标"},
    )
    assert updated.status_code == 200
    assert updated.get_json()["goal"]["status"] == "achieved"

    # 不存在目标 → 404
    missing = client.post(
        "/api/goals", json={"mode": "update", "goal_id": 9999, "status": "dropped"}
    )
    assert missing.status_code == 404

    # 非法输入 → 400
    for bad in (
        {"mode": "invalid"},
        {"mode": "create", "month": "bad", "title": "x", "target_yuan": 100},
        {"mode": "create", "month": "2026-11", "title": "", "target_yuan": 100},
        {"mode": "create", "month": "2026-11", "title": "x", "target_yuan": "0"},
        {"mode": "update", "goal_id": "abc", "status": "achieved"},
        {"mode": "update", "goal_id": goal["goal_id"], "status": "invalid"},
    ):
        assert client.post("/api/goals", json=bad).status_code == 400

    # 缺 XHR 头 → 403
    assert (
        _client(cfg, xhr=False)
        .post(
            "/api/goals",
            json={"mode": "create", "month": "2026-11", "title": "x", "target_yuan": 100},
        )
        .status_code
        == 403
    )


def test_api_categories_override_applies_and_rejects_pii(tmp_path):
    cfg = _seed_v5_data(tmp_path)
    client = _client(cfg)

    resp = client.post(
        "/api/categories/override",
        json={"match_key": "合成咖啡", "category": "entertainment", "note": "下午茶算休闲"},
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True
    assert body["override"]["category"] == "entertainment"
    assert body["updated_transactions"] == 2

    conn = db.connect(cfg.db_path)
    try:
        cats = {t.category for t in db.load_txns(conn) if t.merchant_canonical == "合成咖啡"}
        assert cats == {"entertainment"}
    finally:
        conn.close()

    # 含手机号 PII → 400
    pii = client.post(
        "/api/categories/override",
        json={"match_key": "13800138000", "category": "food"},
    )
    assert pii.status_code == 400

    # 未知分类 / 空键 → 400
    assert (
        client.post(
            "/api/categories/override", json={"match_key": "合成咖啡", "category": "nope"}
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/categories/override", json={"match_key": "", "category": "food"}
        ).status_code
        == 400
    )
    # 缺 XHR 头 → 403
    assert (
        _client(cfg, xhr=False)
        .post("/api/categories/override", json={"match_key": "合成咖啡", "category": "food"})
        .status_code
        == 403
    )


def test_agent_page_v5_prompts_and_spending_profile(tmp_path, monkeypatch):
    from subhunter.llm import agent as agent_mod

    cfg = Config.from_env(
        {
            "SUBHUNTER_DB_PATH": str(tmp_path / "agent.db"),
            "SUBHUNTER_LLM_BASE_URL": "https://api.example.invalid/v1",
            "SUBHUNTER_LLM_API_KEY": "sk-test",
            "SUBHUNTER_LLM_MODEL": "test-model",
        }
    )
    conn = db.connect(cfg.db_path)
    db.insert_txns(
        conn,
        [
            Txn(
                txn_id="A1",
                source="alipay",
                date=date(2026, 10, 5),
                amount_cents=12300,
                merchant_raw="合成餐馆",
                merchant_canonical="合成餐馆",
                category="food",
            )
        ],
    )
    conn.close()

    client = _client(cfg)
    page = client.get("/agent")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "/monthly_review" in html
    assert "/budget_coach" in html
    assert "/anomaly_explain" in html
    assert "/export_guide" in html
    agent_js = client.get("/static/js/agent.js").get_data(as_text=True)
    assert "/api/agent/stream" in agent_js
    assert "/api/agent/confirm/stream" in agent_js
    assert "innerHTML" not in agent_js

    # 验证 /api/agent 默认以 spending profile 运行，并调用消费汇总工具
    turns = iter(
        [
            AssistantTurn(
                None,
                [ToolCall("c1", "get_spending_summary", json.dumps({"month": "2026-10"}))],
            ),
            AssistantTurn("2026-10 净支出 ¥123.00，全部为餐饮外卖。"),
        ]
    )
    seen_tools: list[str] = []

    def fake_chat_tools(base_url, api_key, model, messages, tools, **kwargs):
        seen_tools[:] = [t["function"]["name"] for t in tools]
        return next(turns)

    monkeypatch.setattr(agent_mod, "chat_tools", fake_chat_tools)
    resp = client.post("/api/agent", json={"message": "十月花了多少钱？"})
    assert resp.status_code == 200
    payload = resp.get_json()
    assert "get_spending_summary" in seen_tools
    assert "set_budget" in seen_tools
    assert "list_services" not in seen_tools
    assert payload["steps"][0]["name"] == "get_spending_summary"
    assert payload["steps"][0]["ok"] is True
    assert "123.00" in payload["reply"]


def test_settings_page_uses_plain_online_toggle_without_dev_jargon(tmp_path):
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "settings.db")})
    db.connect(cfg.db_path).close()
    html = _client(cfg).get("/settings").get_data(as_text=True)
    assert "允许联网查询公开商户信息" in html
    assert 'name="online_lookup"' in html
    assert "lookup_external_context" not in html
    assert "mcp_enabled" not in html


def test_transactions_page_api_filters_and_override_delete(tmp_path):
    cfg = _seed_v5_data(tmp_path)
    client = _client(cfg)

    # 流水明细页与筛选 API
    page = client.get("/transactions?month=2026-10&category=food")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert '<h1 class="detail-title"' in html and "交易明细" in html
    assert "已记住的分类习惯" in html
    assert "合成餐厅" in html
    assert "合成书店" not in html

    api = client.get("/api/transactions?month=2026-10&category=food&sort=amount_desc")
    assert api.status_code == 200
    data = api.get_json()
    assert data["summary"]["count"] == 4  # 350 + 50 + 50 - 20
    assert data["summary"]["net_yuan"] == "430.00"
    assert data["transactions"][0]["merchant"] == "合成餐厅"

    # 创建并删除个人分类规则
    created = client.post(
        "/api/categories/override",
        json={"match_key": "合成咖啡", "category": "entertainment"},
    )
    assert created.status_code == 200
    oid = created.get_json()["override"]["override_id"]
    listed = client.get("/api/categories/overrides").get_json()
    assert any(item["override_id"] == oid for item in listed["overrides"])
    deleted = client.delete(f"/api/categories/override/{oid}")
    assert deleted.status_code == 200 and deleted.get_json()["ok"] is True
    assert client.delete(f"/api/categories/override/{oid}").status_code == 404


def test_delete_budget_and_quick_search_and_normalize_stream(tmp_path):
    cfg = _seed_v5_data(tmp_path)
    client = _client(cfg)

    # 删除预算（含 XHR 门禁与 404 检查）
    with db.connect(cfg.db_path) as conn:
        budgets = db.load_budgets(conn, month="2026-10")
        bid = budgets[0].budget_id
    assert _client(cfg, xhr=False).delete(f"/api/budgets/{bid}").status_code == 403
    assert client.delete(f"/api/budgets/{bid}").status_code == 200
    assert client.delete(f"/api/budgets/{bid}").status_code == 404

    # 顶栏双段统一快速检索：既能搜账单商户也能搜本地知识库
    m_search = client.get("/api/search/quick?q=合成咖啡").get_json()
    assert any(m["name"] == "合成咖啡" for m in m_search["merchants"])
    kb_search = client.get("/api/search/quick?q=预算").get_json()
    assert len(kb_search["knowledge"]) >= 1
    assert "[来源: knowledge/" in kb_search["knowledge"][0]["citation"]

    # 导入后 V5 消费归一流（SSE）
    norm = client.post("/api/normalize/stream")
    assert norm.status_code == 200
    body = norm.get_data(as_text=True)
    assert "event: done" in body and "event: error" not in body


def test_wave_f_security_and_modern_js_invariants(tmp_path):
    """核查静态 JS 与主模板：零 innerHTML、零 prompt()/alert()、零全文档 pointermove。"""
    cfg = _seed_v5_data(tmp_path)
    client = _client(cfg)
    app_js = client.get("/static/js/app.js").get_data(as_text=True)
    agent_js = client.get("/static/js/agent.js").get_data(as_text=True)
    for source in (app_js, agent_js):
        assert "innerHTML" not in source
        assert "prompt(" not in source
        assert "alert(" not in source
        assert "pointermove" not in source
        assert "window.location.reload" not in source
    for path in ("/", "/transactions", "/agent", "/imports", "/settings"):
        assert client.get(path).status_code == 200

    # 校验 CSS 暗色表单与漏迁样式补齐 + base.html FOUC 防闪烁脚本
    css = client.get("/static/css/app.css").get_data(as_text=True)
    for selector in (
        "#llm-form input",
        ".provider-pill",
        ".settings-switch",
        ".settings-list",
        ".settings-mono",
        ".roi-warn",
        ".filter-row",
        ".filter-chip",
        ".service-item",
        ".service-header",
        ".pending-decisions",
        ".pending-item",
        ".decision-guide",
        ".export-guide-body",
        "white-space: pre-wrap",
    ):
        assert selector in css

    home_html = client.get("/").get_data(as_text=True)
    assert 'localStorage.getItem("subhunter-theme")' in home_html
    assert "全量非转账净消费汇总" not in home_html
    assert "（点击下钻）" not in home_html
    assert "（Legacy）" not in home_html
    assert "固定周期扣费与订阅管理" in home_html

    # 空库首页包含 id="onboarding-card" 供导入后自动移除
    empty_cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "empty_onboard.db")})
    empty_html = _client(empty_cfg).get("/").get_data(as_text=True)
    assert 'id="onboarding-card"' in empty_html

    # 交易页分页链接保留 date_from / date_to / include_transfers
    with db.connect(cfg.db_path) as conn:
        db.insert_txns(
            conn,
            [
                Txn(
                    f"PG-{i}",
                    "alipay",
                    date(2026, 10, 10),
                    1000 + i,
                    f"商户{i}",
                    merchant_canonical=f"商户{i}",
                    category="food",
                )
                for i in range(15)
            ],
        )
    paged_html = client.get(
        "/transactions?date_from=2026-10-01&date_to=2026-10-31&include_transfers=1&page_size=10"
    ).get_data(as_text=True)
    assert "date_from=2026-10-01" in paged_html
    assert "date_to=2026-10-31" in paged_html
    assert "include_transfers=1" in paged_html

    # /agent 面向用户文案去黑话，仍保留 data-skill-prompt 触发词
    agent_html = client.get("/agent").get_data(as_text=True)
    assert "基于你的账单记录回答消费问题" in agent_html
    assert "历史对话" in agent_html and "常用分析" in agent_html
    assert "渐进式 Skill Playbook" not in agent_html
    assert "(/monthly_review)" not in agent_html
    assert 'data-skill-prompt="/monthly_review' in agent_html
