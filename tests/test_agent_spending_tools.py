"""V5 个人消费分析与消费建议 Agent 工具集测试（全 mock，不发真实网络请求）。"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest

from subhunter import db, knowledge_tools, mask
from subhunter.agent_query import parse_yuan_to_cents, query_transactions
from subhunter.agent_tools import build_agent, build_tools
from subhunter.config import Config
from subhunter.llm.agent import PendingConfirmation, ToolError
from subhunter.llm.client import AssistantTurn, ToolCall
from subhunter.models import Txn

TODAY = date(2026, 10, 15)
KNOWN = Path(__file__).resolve().parent.parent / "knowledge"


def _cfg(tmp_path: Path) -> Config:
    return Config(
        db_path=tmp_path / "spending.db",
        llm_base_url="http://x/v1",
        llm_api_key="test",
        llm_model="mock",
        llm_model_cheap="mock",
        knowledge_dir=KNOWN,
    )


def _txn(
    tid: str,
    day: date,
    amount_cents: int,
    merchant: str,
    *,
    category: str | None = "food",
    source: str = "wechat",
    counterparty: str = "",
    memo: str = "",
    charged_at: datetime | None = None,
    product_raw: str = "商品",
) -> Txn:
    return Txn(
        txn_id=tid,
        source=source,
        date=day,
        amount_cents=amount_cents,
        merchant_raw=merchant,
        merchant_canonical=merchant,
        category=category,
        memo_masked=memo,
        merchant_counterparty=counterparty,
        product_raw=product_raw,
        direction="支出" if amount_cents > 0 else "收入",
        charged_at=charged_at,
    )


@pytest.fixture()
def spending_env(tmp_path: Path):
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg.db_path)
    kt_path = tmp_path / "knowledge-tools.json"
    txns = [
        # 2026-09 历史餐饮（用于环比与大额离群中位数基线）
        _txn("SYNTH-0901", date(2026, 9, 2), 3000, "美团外卖", category="food"),
        _txn("SYNTH-0902", date(2026, 9, 5), 3500, "美团外卖", category="food"),
        _txn("SYNTH-0903", date(2026, 9, 10), 4000, "美团外卖", category="food"),
        _txn("SYNTH-0904", date(2026, 9, 12), 10000, "盒马鲜生", category="groceries"),
        # 2026-10 当月消费：餐饮环比大涨 + 一笔大额离群 + 退款 + 重复扣款 + 拿铁因子 + 转账
        _txn(
            "4200003158202610000000000001",
            date(2026, 10, 1),
            40000,
            "高端日料",
            category="food",
            counterparty="合成收款人甲",
            memo="和合成朋友乙聚餐，电话 13812345678",
        ),
        _txn(
            "4200003158202610000000000002",
            date(2026, 10, 3),
            -5000,
            "高端日料",
            category="food",
            counterparty="合成收款人甲",
        ),
        # 24h 重复扣款（无退款）
        _txn(
            "4200003158202610000000000003",
            date(2026, 10, 4),
            6800,
            "云存储服务",
            category="digital_service",
            charged_at=datetime(2026, 10, 4, 10, 0, 0),
        ),
        _txn(
            "4200003158202610000000000004",
            date(2026, 10, 4),
            6800,
            "云存储服务",
            category="digital_service",
            charged_at=datetime(2026, 10, 4, 12, 30, 0),
        ),
        # 高频小额（8 笔 × ¥20 = ¥160 ≥ ¥150）
        *[
            _txn(
                f"42000031582026100000000001{i:02d}",
                date(2026, 10, 1 + i),
                2000,
                "瑞幸咖啡",
                category="food",
            )
            for i in range(8)
        ],
        # 小额精准分值交易（测试 19.99 / 1.15 无浮点误差）
        _txn("SYNTH-1010", date(2026, 10, 10), 1999, "便利店", category="groceries"),
        _txn("SYNTH-1011", date(2026, 10, 11), 115, "公交卡", category="transport"),
        # 未分类（other）
        _txn("SYNTH-1012", date(2026, 10, 12), 5000, "街角小铺", category="other"),
        # 内部转账（绝不计入消费）
        _txn("SYNTH-XFER", date(2026, 10, 13), 500000, "转账给朋友", category="transfer"),
    ]
    db.insert_txns(conn, txns)
    yield conn, cfg, kt_path
    conn.close()


# ---- 工具注册与 Profile ----


def test_tool_counts_and_conditional_external_context(spending_env):
    conn, cfg, kt_path = spending_env
    disabled_tools = build_tools(conn, cfg, today=TODAY, knowledge_tools_path=kt_path)
    disabled_names = {t.name for t in disabled_tools}
    assert len(disabled_tools) == 14
    assert {"load_skill", "list_category_overrides", "propose_budget_plan"} <= disabled_names
    assert "lookup_external_context" not in disabled_names
    assert "list_services" not in disabled_names
    assert {t.name for t in disabled_tools if t.effect == "write"} == {
        "set_budget",
        "reclassify_merchant",
        "record_spending_goal",
    }

    knowledge_tools.save_settings({"builtin_search": True}, path=kt_path)
    enabled_tools = build_tools(conn, cfg, today=TODAY, knowledge_tools_path=kt_path)
    enabled_names = {t.name for t in enabled_tools}
    assert len(enabled_tools) == 15
    assert "lookup_external_context" in enabled_names
    assert next(t for t in enabled_tools if t.name == "lookup_external_context").effect == "read"

    legacy_tools = build_tools(conn, cfg, today=TODAY, profile="legacy_subscription")
    assert len(legacy_tools) == 15
    assert "list_services" in {t.name for t in legacy_tools}

    with pytest.raises(ValueError, match="未知 agent profile"):
        build_tools(conn, cfg, profile="unknown")


def test_build_agent_selects_profile_prompt_and_tools(spending_env):
    conn, cfg, kt_path = spending_env
    agent = build_agent(
        conn,
        cfg,
        chat=lambda m, t: AssistantTurn("ok"),
        today=TODAY,
        knowledge_tools_path=kt_path,
    )
    assert "个人消费分析与消费建议助手" in agent.system_prompt
    assert "get_spending_summary" in agent.tools
    assert "list_services" not in agent.tools

    legacy = build_agent(
        conn,
        cfg,
        chat=lambda m, t: AssistantTurn("ok"),
        today=TODAY,
        profile="legacy_subscription",
    )
    assert "订阅审计助手" in legacy.system_prompt
    assert "list_services" in legacy.tools


# ---- query_transactions 金额区间与排序 ----


def test_parse_yuan_to_cents_avoids_float_precision_bugs():
    assert parse_yuan_to_cents("19.99", "x") == 1999
    assert parse_yuan_to_cents(19.99, "x") == 1999
    assert parse_yuan_to_cents(1.15, "x") == 115
    assert parse_yuan_to_cents("0.01", "x") == 1
    assert parse_yuan_to_cents(0, "x", allow_zero=True) == 0
    with pytest.raises(ToolError, match="必须大于 0"):
        parse_yuan_to_cents(0, "x", allow_zero=False)
    for bad in (-1, "-0.01", "1.234", "abc", "", True, float("nan"), float("inf"), None):
        with pytest.raises(ToolError):
            parse_yuan_to_cents(bad, "x")


def test_query_transactions_amount_range_and_sort(spending_env):
    conn, _, _ = spending_env
    res = query_transactions(
        conn,
        {
            "date_from": "2026-10-01",
            "date_to": "2026-10-31",
            "min_yuan": "19.99",
            "max_yuan": 70,
            "sort": "amount_desc",
        },
    )
    data = json.loads(res.content)
    amounts = [row["amount_yuan"] for row in data["transactions"]]
    assert amounts[0] == "68.00"
    assert amounts[-1] == "19.99"
    assert all(1999 <= parse_yuan_to_cents(a, "a") <= 7000 for a in amounts)
    assert "420000" not in res.content
    assert "SYNTH-" not in res.content

    with pytest.raises(ToolError, match="min_yuan 不能大于 max_yuan"):
        query_transactions(conn, {"min_yuan": "50", "max_yuan": "10"})
    with pytest.raises(ToolError, match="不能为负数"):
        query_transactions(conn, {"min_yuan": "-5"})
    with pytest.raises(ToolError, match="sort"):
        query_transactions(conn, {"sort": "amount_asc"})


# ---- 只读消费分析工具 ----


def test_get_spending_summary_and_privacy(spending_env):
    conn, cfg, kt_path = spending_env
    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, knowledge_tools_path=kt_path)}
    res = tools["get_spending_summary"].execute({"month": "2026-10"})
    data = json.loads(res.content)
    # 40000 - 5000 + 6800*2 + 2000*8 + 1999 + 115 + 5000 = 71714 分 = 717.14 元
    assert data["period"] == "2026-10"
    assert data["total_yuan"] == "717.14"
    assert data["gross_yuan"] == "767.14"
    assert data["refund_yuan"] == "50.00"
    assert data["unclassified"] == 1
    assert data["categories"][0]["category"] == "food"
    assert data["categories"][0]["share_bps"] > 0
    # 绝不暴露 txn_id、交易对方、自由备注
    for secret in ("4200003158202610", "SYNTH-", "合成收款人甲", "合成朋友乙", "13812345678"):
        assert secret not in res.content
    assert not mask.forbidden_fields(res.content)
    assert "food" in res.details["evidence"]
    assert "wechat:4200003158202610000000000001" in res.details["evidence"]["food"]


def test_compare_periods_month_and_custom_ranges(spending_env):
    conn, cfg, kt_path = spending_env
    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, knowledge_tools_path=kt_path)}
    res = tools["compare_periods"].execute({"current_month": "2026-10"})
    data = json.loads(res.content)
    assert data["current_period"] == "2026-10"
    assert data["previous_period"] == "2026-09"
    # 2026-10 food net = 35000 + 16000 = 51000; 2026-09 food = 10500 -> +40500 (+405.00元, ≥30%)
    sig_cats = [c["category"] for c in data["significant_increases"]]
    assert "food" in sig_cats

    range_res = tools["compare_periods"].execute(
        {
            "current_from": "2026-10-01",
            "current_to": "2026-10-15",
            "previous_from": "2026-09-01",
            "previous_to": "2026-09-15",
        }
    )
    range_data = json.loads(range_res.content)
    assert range_data["current_total_yuan"] == "717.14"
    assert range_data["previous_total_yuan"] == "205.00"

    with pytest.raises(ToolError, match="须同时提供"):
        tools["compare_periods"].execute({"current_from": "2026-10-01"})


def test_detect_spending_anomalies_hides_txn_ids_and_counterparty(spending_env):
    conn, cfg, kt_path = spending_env
    # 插入一条含交易对方名字的商户名，确认异常 detail 也会脱敏
    db.insert_txns(
        conn,
        [
            _txn(
                "4200003158202610000000009999",
                date(2026, 10, 14),
                50000,
                "合成收款人丙的餐厅",
                category="food",
                counterparty="合成收款人丙",
            )
        ],
    )
    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, knowledge_tools_path=kt_path)}
    res = tools["detect_spending_anomalies"].execute({"month": "2026-10"})
    data = json.loads(res.content)
    kinds = {a["kind"] for a in data["anomalies"]}
    assert {"large_outlier", "frequent_small", "duplicate_charge"} <= kinds
    for secret in ("4200003158202610", "合成收款人甲", "合成收款人丙"):
        assert secret not in res.content
    assert not mask.forbidden_fields(res.content)
    assert any(
        "wechat:4200003158202610000000000003" in e["txn_ids"] for e in res.details["evidence"]
    )


def test_get_budget_status_and_list_goals(spending_env):
    conn, cfg, kt_path = spending_env
    db.upsert_budget(conn, "total", "", "", 100_000)  # 默认月模板 ¥1000
    db.upsert_budget(conn, "category", "food", "2026-10", 40_000)  # 指定月餐饮 ¥400（已超支）
    goal = db.create_spending_goal(conn, "2026-10", "餐饮控制在 450 元内", 45_000, category="food")
    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, knowledge_tools_path=kt_path)}

    b_res = tools["get_budget_status"].execute({"month": "2026-10"})
    b_data = json.loads(b_res.content)
    assert b_data["count"] == 2
    by_scope = {(b["scope_type"], b["scope_key"]): b for b in b_data["budgets"]}
    assert by_scope[("total", "")]["spent_yuan"] == "717.14"
    assert by_scope[("category", "food")]["status"] == "over_budget"
    assert "4200003158202610" not in b_res.content
    assert "category:food" in b_res.details["evidence"]

    g_res = tools["list_goals"].execute({"month": "2026-10", "status": "active"})
    g_data = json.loads(g_res.content)
    assert g_data["count"] == 1
    assert g_data["goals"][0]["goal_id"] == goal.goal_id
    assert g_data["goals"][0]["actual_yuan"] == "510.00"
    assert g_data["goals"][0]["computed_status"] == "missed"
    assert "4200003158202610" not in g_res.content
    assert str(goal.goal_id) in g_res.details["evidence"]


def test_search_knowledge_and_lookup_external_context(spending_env):
    conn, cfg, kt_path = spending_env
    knowledge_tools.save_settings({"builtin_search": True}, path=kt_path)

    def transport(method, url, headers, body, *, allow_local=False):
        return knowledge_tools.HTTPResult(
            200,
            {"content-type": "text/html"},
            b'<a href="https://example.org/budget-guide">guide</a>',
        )

    tools = {
        t.name: t
        for t in build_tools(
            conn,
            cfg,
            today=TODAY,
            knowledge_tools_path=kt_path,
            external_transport=transport,
        )
    }
    k_res = json.loads(tools["search_knowledge"].execute({"query": "支付宝"}).content)
    assert k_res["hits"] and "[来源: knowledge/" in k_res["hits"][0]["citation"]

    ext_res = json.loads(tools["lookup_external_context"].execute({"query": "月度预算"}).content)
    assert ext_res["untrusted"] is True
    assert ext_res["status"] == "ok"
    assert ext_res["matched"] == "月度预算"


# ---- 3 个写入工具：R6 HITL 确认门禁与持久化 ----


def test_set_budget_hitl_confirmation_and_validation(spending_env):
    conn, cfg, kt_path = spending_env
    calls = [
        AssistantTurn(
            None,
            [
                ToolCall(
                    "c1",
                    "set_budget",
                    json.dumps(
                        {
                            "scope_type": "category",
                            "category": "food",
                            "limit_yuan": "888.88",
                            "month": "2026-10",
                        }
                    ),
                )
            ],
        ),
        AssistantTurn("已设置十月餐饮预算 888.88 元"),
    ]
    agent = build_agent(
        conn,
        cfg,
        chat=lambda m, t: calls.pop(0),
        today=TODAY,
        knowledge_tools_path=kt_path,
    )
    pending = agent.prompt("把十月餐饮预算设为 888.88 元")
    assert isinstance(pending, PendingConfirmation)
    assert pending.name == "set_budget"
    # 未确认前绝不落库
    assert db.load_budgets(conn, month="2026-10") == []

    reply = agent.resume(True)
    assert reply == "已设置十月餐饮预算 888.88 元"
    saved = db.load_budgets(conn, month="2026-10")
    assert len(saved) == 1
    assert saved[0].scope_type == "category"
    assert saved[0].scope_key == "food"
    assert saved[0].limit_cents == 88888

    # 拒绝确认不修改数据库
    calls2 = [
        AssistantTurn(
            None,
            [
                ToolCall(
                    "c2",
                    "set_budget",
                    json.dumps({"scope_type": "total", "limit_yuan": 3000, "month": "2026-11"}),
                )
            ],
        ),
        AssistantTurn("已取消"),
    ]
    agent2 = build_agent(
        conn, cfg, chat=lambda m, t: calls2.pop(0), today=TODAY, knowledge_tools_path=kt_path
    )
    assert isinstance(agent2.prompt("设十一月总预算 3000"), PendingConfirmation)
    assert agent2.resume(False) == "已取消"
    assert db.load_budgets(conn, month="2026-11") == []

    # 参数校验
    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, knowledge_tools_path=kt_path)}
    with pytest.raises(ToolError, match="不需要指定 category"):
        tools["set_budget"].execute({"scope_type": "total", "category": "food", "limit_yuan": 100})
    with pytest.raises(ToolError, match="必须提供有效的 category"):
        tools["set_budget"].execute({"scope_type": "category", "limit_yuan": 100})
    with pytest.raises(ToolError, match="必须大于 0"):
        tools["set_budget"].execute({"scope_type": "total", "limit_yuan": 0})


def test_reclassify_merchant_hitl_backfills_and_blocks_pii(spending_env):
    conn, cfg, kt_path = spending_env
    calls = [
        AssistantTurn(
            None,
            [
                ToolCall(
                    "c1",
                    "reclassify_merchant",
                    json.dumps(
                        {"match_key": "街角小铺", "category": "groceries", "note": "小区超市"}
                    ),
                )
            ],
        ),
        AssistantTurn("已将街角小铺归入日用商超"),
    ]
    agent = build_agent(
        conn, cfg, chat=lambda m, t: calls.pop(0), today=TODAY, knowledge_tools_path=kt_path
    )
    pending = agent.prompt("把街角小铺归到日用商超")
    assert isinstance(pending, PendingConfirmation)
    assert pending.name == "reclassify_merchant"
    assert db.load_category_overrides(conn) == []
    assert (
        conn.execute("SELECT category FROM transactions WHERE txn_id = 'SYNTH-1012'").fetchone()[0]
        == "other"
    )

    assert agent.resume(True) == "已将街角小铺归入日用商超"
    overrides = db.load_category_overrides(conn)
    assert len(overrides) == 1 and overrides[0].category == "groceries"
    assert (
        conn.execute("SELECT category FROM transactions WHERE txn_id = 'SYNTH-1012'").fetchone()[0]
        == "groceries"
    )
    # transfer 绝不被改写
    assert (
        conn.execute("SELECT category FROM transactions WHERE txn_id = 'SYNTH-XFER'").fetchone()[0]
        == "transfer"
    )

    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, knowledge_tools_path=kt_path)}
    with pytest.raises(ToolError, match="不能包含手机号"):
        tools["reclassify_merchant"].execute({"match_key": "店铺 13812345678", "category": "food"})


def test_record_spending_goal_hitl_create_and_update(spending_env):
    conn, cfg, kt_path = spending_env
    create_calls = [
        AssistantTurn(
            None,
            [
                ToolCall(
                    "c1",
                    "record_spending_goal",
                    json.dumps(
                        {
                            "mode": "create",
                            "month": "2026-11",
                            "title": "外卖控制在 600.50 元内",
                            "target_yuan": "600.50",
                            "category": "food",
                            "note": "工作日带饭",
                        }
                    ),
                )
            ],
        ),
        AssistantTurn("已创建十一月餐饮目标"),
    ]
    agent = build_agent(
        conn,
        cfg,
        chat=lambda m, t: create_calls.pop(0),
        today=TODAY,
        knowledge_tools_path=kt_path,
    )
    pending = agent.prompt("下月外卖控制在 600.50 元内")
    assert isinstance(pending, PendingConfirmation)
    assert pending.name == "record_spending_goal"
    assert db.load_spending_goals(conn, month="2026-11") == []

    assert agent.resume(True) == "已创建十一月餐饮目标"
    goals = db.load_spending_goals(conn, month="2026-11")
    assert len(goals) == 1
    assert goals[0].target_cents == 60050
    assert goals[0].status == "active"

    # 更新状态同样走 HITL 门禁
    gid = goals[0].goal_id
    update_calls = [
        AssistantTurn(
            None,
            [
                ToolCall(
                    "c2",
                    "record_spending_goal",
                    json.dumps(
                        {
                            "mode": "update",
                            "goal_id": gid,
                            "status": "achieved",
                            "note": "顺利达标",
                        }
                    ),
                )
            ],
        ),
        AssistantTurn("已标记目标达成"),
    ]
    agent2 = build_agent(
        conn,
        cfg,
        chat=lambda m, t: update_calls.pop(0),
        today=TODAY,
        knowledge_tools_path=kt_path,
    )
    pending2 = agent2.prompt("把十一月餐饮目标标为达成")
    assert isinstance(pending2, PendingConfirmation)
    assert db.get_spending_goal(conn, gid).status == "active"

    assert agent2.resume(True) == "已标记目标达成"
    updated = db.get_spending_goal(conn, gid)
    assert updated is not None and updated.status == "achieved" and updated.note == "顺利达标"

    # 不存在的 goal_id 报错可读
    tools = {t.name: t for t in build_tools(conn, cfg, today=TODAY, knowledge_tools_path=kt_path)}
    with pytest.raises(ToolError, match="请先调用 list_goals"):
        tools["record_spending_goal"].execute(
            {"mode": "update", "goal_id": 9999, "status": "dropped"}
        )
