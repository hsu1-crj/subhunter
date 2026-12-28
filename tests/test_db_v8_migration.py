"""Schema v8 迁移、V5 记忆库 CRUD、分类纠错优先级与 V5 Prompt 单测。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

from subhunter import config, db
from subhunter.llm import normalize, prompts
from subhunter.models import (
    BUDGET_SCOPE_CATEGORY,
    BUDGET_SCOPE_TOTAL,
    CATEGORY_TRANSFER,
    GOAL_ACHIEVED,
    GOAL_ACTIVE,
    GOAL_MISSED,
    SPENDING_CATEGORIES,
    Txn,
)


def _cfg(llm: bool = True) -> config.Config:
    env = {"SUBHUNTER_DB_PATH": "/tmp/x.db"}
    if llm:
        env |= {
            config.ENV_BASE_URL: "http://fake/v1",
            config.ENV_API_KEY: "sk-test",
            config.ENV_MODEL: "m",
        }
    return config.Config.from_env(env)


def _txn(
    raw: str,
    txn_id: str = "1",
    *,
    canonical: str | None = None,
    category: str | None = None,
    amount_cents: int = 3500,
) -> Txn:
    return Txn(
        txn_id=txn_id,
        source="alipay",
        date=date(2026, 10, 5),
        amount_cents=amount_cents,
        merchant_raw=raw,
        merchant_canonical=canonical,
        category=category,
    )


def _create_v7_db(path: Path) -> None:
    """构造一个真实 v7 库（不含 v8 三表）并写入旧表数据。"""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""
            CREATE TABLE transactions(
              txn_id TEXT NOT NULL,
              source TEXT NOT NULL,
              date TEXT NOT NULL,
              amount_cents INTEGER NOT NULL,
              merchant_raw TEXT NOT NULL,
              merchant_canonical TEXT,
              category TEXT,
              memo_masked TEXT NOT NULL DEFAULT '',
              merchant_counterparty TEXT NOT NULL DEFAULT '',
              product_raw TEXT NOT NULL DEFAULT '',
              transaction_type TEXT NOT NULL DEFAULT '',
              direction TEXT NOT NULL DEFAULT '',
              charged_at TEXT,
              PRIMARY KEY (source, txn_id)
            );
            CREATE TABLE services(
              service_id INTEGER PRIMARY KEY AUTOINCREMENT,
              name TEXT NOT NULL,
              merchant_canonical TEXT NOT NULL,
              product_key TEXT NOT NULL DEFAULT '',
              billing_period TEXT NOT NULL,
              amount_cents INTEGER NOT NULL,
              status TEXT NOT NULL DEFAULT 'active',
              first_seen TEXT NOT NULL,
              last_charged TEXT NOT NULL,
              expected_next TEXT,
              price_history TEXT NOT NULL DEFAULT '[]',
              UNIQUE (merchant_canonical, product_key)
            );
            CREATE TABLE decisions(
              decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
              service_id INTEGER NOT NULL REFERENCES services(service_id),
              action TEXT NOT NULL,
              reason TEXT NOT NULL DEFAULT '',
              decided_at TEXT NOT NULL,
              executed_at TEXT,
              due_date TEXT,
              status TEXT NOT NULL DEFAULT 'open',
              followup_result TEXT
            );
            CREATE TABLE audit_events(
              event_id INTEGER PRIMARY KEY AUTOINCREMENT,
              kind TEXT NOT NULL,
              service_id INTEGER REFERENCES services(service_id),
              severity TEXT NOT NULL,
              evidence_txn_ids TEXT NOT NULL DEFAULT '[]',
              detail TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL,
              origin TEXT NOT NULL DEFAULT 'rule'
            );
            CREATE TABLE merchant_cache(
              raw TEXT PRIMARY KEY,
              canonical TEXT NOT NULL,
              category TEXT,
              hits INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE event_dismissals(
              dismissal_id INTEGER PRIMARY KEY AUTOINCREMENT,
              kind TEXT NOT NULL,
              evidence_key TEXT NOT NULL UNIQUE,
              note TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL
            );
            CREATE TABLE llm_calls(
              call_id INTEGER PRIMARY KEY AUTOINCREMENT,
              called_at TEXT NOT NULL,
              model TEXT NOT NULL,
              purpose TEXT NOT NULL DEFAULT '',
              prompt_tokens INTEGER NOT NULL DEFAULT 0,
              completion_tokens INTEGER NOT NULL DEFAULT 0,
              cost_micros INTEGER
            );
            CREATE TABLE import_history(
              import_id INTEGER PRIMARY KEY AUTOINCREMENT,
              imported_at TEXT NOT NULL,
              display_name TEXT NOT NULL,
              content_hash TEXT NOT NULL,
              source TEXT NOT NULL DEFAULT '',
              date_start TEXT,
              date_end TEXT,
              count INTEGER NOT NULL DEFAULT 0,
              inserted INTEGER NOT NULL DEFAULT 0,
              skipped INTEGER NOT NULL DEFAULT 0,
              corrected INTEGER NOT NULL DEFAULT 0,
              status TEXT NOT NULL,
              error TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO transactions
              (txn_id, source, date, amount_cents, merchant_raw, merchant_canonical, category)
              VALUES ('v7-1', 'alipay', '2026-10-01', 4200, '瑞幸咖啡-门店01', '瑞幸咖啡', 'food');
            INSERT INTO services
              (service_id, name, merchant_canonical, product_key, billing_period, amount_cents,
               status, first_seen, last_charged, expected_next, price_history)
              VALUES (7, 'OpenAI', 'OpenAI', 'plus', 'monthly', 14500, 'active',
                      '2026-08-01', '2026-10-01', '2026-11-01', '[["2026-10-01", 14500]]');
            INSERT INTO decisions
              (decision_id, service_id, action, reason, decided_at, status)
              VALUES (3, 7, 'keep', '常用', '2026-10-02', 'open');
            INSERT INTO merchant_cache (raw, canonical, category, hits)
              VALUES ('瑞幸咖啡-门店01', '瑞幸咖啡', 'food', 4);
            PRAGMA user_version = 7;
        """)


def test_fresh_v8_schema_creates_tables(tmp_path: Path) -> None:
    with closing(db.connect(tmp_path / "fresh.db")) as conn:
        assert db.SCHEMA_VERSION == 9
        assert conn.execute("PRAGMA user_version").fetchone() == (db.SCHEMA_VERSION,)
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"budgets", "category_overrides", "spending_goals", "agent_conversations"} <= tables


def test_v7_to_v8_migration_preserves_existing_data(tmp_path: Path) -> None:
    path = tmp_path / "legacy_v7.db"
    _create_v7_db(path)

    with closing(db.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (db.SCHEMA_VERSION,)
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None

        (txn,) = db.load_txns(conn)
        assert (txn.txn_id, txn.amount_cents, txn.merchant_canonical, txn.category) == (
            "v7-1",
            4200,
            "瑞幸咖啡",
            "food",
        )
        (svc,) = db.load_services(conn)
        assert (svc.service_id, svc.merchant_canonical, svc.product_key, svc.amount_cents) == (
            7,
            "OpenAI",
            "plus",
            14500,
        )
        (dec,) = db.load_decisions(conn)
        assert (dec.decision_id, dec.service_id, dec.action) == (3, 7, "keep")
        assert db.cache_get(conn, "瑞幸咖啡-门店01") == ("瑞幸咖啡", "food")

        # 新建的三张表立即可用
        b = db.upsert_budget(conn, BUDGET_SCOPE_TOTAL, "", "2026-10", 300000)
        assert b.budget_id is not None and b.limit_cents == 300000


def test_budgets_crud_and_validation(tmp_path: Path) -> None:
    with closing(db.connect(tmp_path / "b.db")) as conn:
        tpl = db.upsert_budget(
            conn, BUDGET_SCOPE_TOTAL, "", "", 400000, updated_at="2026-10-01T10:00:00"
        )
        oct_food = db.upsert_budget(
            conn, BUDGET_SCOPE_CATEGORY, "food", "2026-10", 120000, updated_at="2026-10-01T10:00:00"
        )
        sep_food = db.upsert_budget(conn, BUDGET_SCOPE_CATEGORY, "food", "2026-09", 100000)

        # 冲突键覆盖更新，不新增重复行
        oct_food_updated = db.upsert_budget(
            conn, BUDGET_SCOPE_CATEGORY, "food", "2026-10", 150000, updated_at="2026-10-02T12:00:00"
        )
        assert oct_food_updated.budget_id == oct_food.budget_id
        assert oct_food_updated.limit_cents == 150000
        assert oct_food_updated.updated_at == "2026-10-02T12:00:00"

        # load_budgets(month=None) 返回全部 3 条
        assert len(db.load_budgets(conn)) == 3
        # load_budgets(month="2026-10") 返回当月 + 默认模板 ''，不含 2026-09
        oct_rows = db.load_budgets(conn, month="2026-10")
        assert {(b.scope_type, b.scope_key, b.month, b.limit_cents) for b in oct_rows} == {
            (BUDGET_SCOPE_TOTAL, "", "", 400000),
            (BUDGET_SCOPE_CATEGORY, "food", "2026-10", 150000),
        }

        assert db.delete_budget(conn, sep_food.budget_id) is True
        assert db.delete_budget(conn, sep_food.budget_id) is False
        assert len(db.load_budgets(conn)) == 2
        assert tpl.budget_id is not None

        # 参数校验：拒绝 float、负数、非法月份、非法分类、总预算带 scope_key
        with pytest.raises(ValueError):
            db.upsert_budget(conn, BUDGET_SCOPE_TOTAL, "", "", 100.5)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            db.upsert_budget(conn, BUDGET_SCOPE_TOTAL, "", "", -1)
        with pytest.raises(ValueError):
            db.upsert_budget(conn, BUDGET_SCOPE_TOTAL, "food", "", 1000)
        with pytest.raises(ValueError):
            db.upsert_budget(conn, BUDGET_SCOPE_CATEGORY, "unknown_cat", "", 1000)
        with pytest.raises(ValueError):
            db.upsert_budget(conn, BUDGET_SCOPE_TOTAL, "", "2026-13", 1000)


def test_category_overrides_crud_precedence_and_apply(tmp_path: Path) -> None:
    with closing(db.connect(tmp_path / "ov.db")) as conn:
        o1 = db.upsert_category_override(conn, "Coffee", "food", note="咖啡")
        o1_upd = db.upsert_category_override(conn, "coffee", "entertainment", note="改分类")
        assert o1_upd.override_id == o1.override_id
        assert o1_upd.category == "entertainment"

        db.upsert_category_override(conn, "starbucks", "food")
        db.upsert_category_override(conn, "starbucks reserve", "entertainment")
        assert len(db.load_category_overrides(conn)) == 3

        # 精确匹配优先于子串匹配（不区分大小写）
        exact = db.find_category_override(conn, "STARBUCKS", "other")
        assert exact is not None and exact.category == "food"

        # 子串匹配按最长 match_key 优先
        longest = db.find_category_override(conn, "Starbucks Reserve Roastery")
        assert longest is not None and longest.match_key == "starbucks reserve"
        assert longest.category == "entertainment"

        # apply_category_override：更新匹配的非 transfer 交易 + cache，跳过 transfer
        txns = [
            _txn("STARBUCKS-门店01", "t1", canonical="Starbucks", category="other"),
            _txn("Starbucks Reserve 店", "t2", canonical="Starbucks Reserve", category="other"),
            _txn("Starbucks 内部转账", "t3", canonical="Starbucks", category=CATEGORY_TRANSFER),
            _txn("盒马鲜生", "t4", canonical="盒马", category="groceries"),
        ]
        db.insert_txns(conn, txns)
        db.cache_put(conn, "STARBUCKS-门店01", "Starbucks", "other")
        db.cache_put(conn, "Starbucks Reserve 店", "Starbucks Reserve", "other")

        # 回刷 starbucks：命中 t1，但让位于更具体的 starbucks reserve（t2）且跳过 transfer（t3）
        updated = db.apply_category_override(conn, "starbucks", "food")
        assert updated == 1
        by_id = {t.txn_id: t for t in db.load_txns(conn)}
        assert by_id["t1"].category == "food"
        assert by_id["t2"].category == "other"  # 由更具体的 starbucks reserve 拥有
        assert by_id["t3"].category == CATEGORY_TRANSFER  # 永不改写 transfer
        assert by_id["t4"].category == "groceries"
        assert db.cache_get(conn, "STARBUCKS-门店01") == ("Starbucks", "food")
        assert db.cache_get(conn, "Starbucks Reserve 店") == ("Starbucks Reserve", "other")

        # 回刷更具体的 starbucks reserve
        updated_reserve = db.apply_category_override(conn, "starbucks reserve", "entertainment")
        assert updated_reserve == 1
        assert {t.txn_id: t.category for t in db.load_txns(conn)}["t2"] == "entertainment"
        assert db.cache_get(conn, "Starbucks Reserve 店") == ("Starbucks Reserve", "entertainment")


def test_spending_goals_crud(tmp_path: Path) -> None:
    with closing(db.connect(tmp_path / "g.db")) as conn:
        g1 = db.create_spending_goal(
            conn,
            "2026-10",
            "控制餐饮外卖",
            100000,
            category="food",
            note="工作日自带午饭",
            created_at="2026-10-01T09:00:00",
        )
        g2 = db.create_spending_goal(conn, "2026-11", "双十一总支出上限", 300000)

        assert g1.goal_id is not None and g1.status == GOAL_ACTIVE and g1.reviewed_at is None
        assert db.get_spending_goal(conn, g1.goal_id) == g1
        assert db.get_spending_goal(conn, 99999) is None
        assert len(db.load_spending_goals(conn)) == 2
        assert [g.goal_id for g in db.load_spending_goals(conn, month="2026-10")] == [g1.goal_id]

        # 复盘更新状态；note=None 保留原备注
        reviewed = db.update_spending_goal_status(
            conn, g1.goal_id, GOAL_ACHIEVED, reviewed_at="2026-11-01T08:00:00"
        )
        assert reviewed is not None
        assert reviewed.status == GOAL_ACHIEVED
        assert reviewed.note == "工作日自带午饭"
        assert reviewed.reviewed_at == "2026-11-01T08:00:00"

        # 显式传入 note 覆盖备注
        missed = db.update_spending_goal_status(conn, g2.goal_id, GOAL_MISSED, note="超支 200 元")
        assert missed is not None and missed.status == GOAL_MISSED and missed.note == "超支 200 元"
        assert [g.goal_id for g in db.load_spending_goals(conn, status=GOAL_ACHIEVED)] == [
            g1.goal_id
        ]
        assert db.update_spending_goal_status(conn, 99999, GOAL_ACHIEVED) is None

        with pytest.raises(ValueError):
            db.create_spending_goal(conn, "2026-10", "x", 99.9)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            db.create_spending_goal(conn, "", "总目标", 10000)
        with pytest.raises(ValueError):
            db.update_spending_goal_status(conn, g1.goal_id, "invalid_status")


def test_normalize_txns_override_priority(tmp_path: Path) -> None:
    """优先级：category_overrides > RULE_PATTERNS > merchant_cache > LLM。"""
    with closing(db.connect(tmp_path / "norm.db")) as conn:
        # 1) 覆盖内置规则（OpenAI 规则原为 ai，纠错为 education）
        db.upsert_category_override(conn, "OpenAI", "education")
        # 2) 覆盖 merchant_cache（缓存原为 other，纠错为 food）
        db.cache_put(conn, "楼下小店-01", "楼下小店", "other")
        db.upsert_category_override(conn, "楼下小店", "food")
        # 3) 覆盖未知商户（无规则无缓存，直接命中纠错，不调 LLM）
        db.upsert_category_override(conn, "街角干果店", "groceries")
        # 4) 仅匹配 LLM 规范名的纠错（原始串不含关键字，但 LLM 归一后匹配）
        db.upsert_category_override(conn, "云雾咖啡", "food")

        txns = [
            _txn("ChatGPT Plus 订阅", "1"),
            _txn("楼下小店-01", "2"),
            _txn("街角干果店-北京店", "3"),
            _txn("CLOUDCOFFEE-ORDER-99", "4"),
            _txn("街角干果店转账", "5", category=CATEGORY_TRANSFER),
        ]
        db.insert_txns(conn, txns)

        llm_seen: list[str] = []

        def fake_llm(scrubbed: str) -> dict:
            llm_seen.append(scrubbed)
            return {"canonical": "云雾咖啡", "category": "other"}

        res = normalize.normalize_txns(conn, txns, _cfg(), llm_call=fake_llm)

        # 前 3 个商户全部命中本地纠错并计入 cached_hits，只有 CLOUDCOFFEE-ORDER-99 调了 LLM
        assert res.cached_hits == 3
        assert res.llm_calls == 1 and res.llm_new == 1 and res.unresolved == 0
        assert llm_seen == ["CLOUDCOFFEE-ORDER-99"]

        by_id = {t.txn_id: t for t in txns}
        assert (by_id["1"].merchant_canonical, by_id["1"].category) == ("OpenAI", "education")
        assert (by_id["2"].merchant_canonical, by_id["2"].category) == ("楼下小店", "food")
        assert (by_id["3"].merchant_canonical, by_id["3"].category) == (
            "街角干果店-北京店",
            "groceries",
        )
        assert (by_id["4"].merchant_canonical, by_id["4"].category) == ("云雾咖啡", "food")
        assert by_id["5"].category == CATEGORY_TRANSFER

        # 确认落库结果一致
        db_by_id = {t.txn_id: (t.merchant_canonical, t.category) for t in db.load_txns(conn)}
        assert db_by_id["1"] == ("OpenAI", "education")
        assert db_by_id["2"] == ("楼下小店", "food")
        assert db_by_id["3"] == ("街角干果店-北京店", "groceries")
        assert db_by_id["4"] == ("云雾咖啡", "food")
        assert db_by_id["5"][1] == CATEGORY_TRANSFER


def test_prompts_v6_and_agent_v4() -> None:
    # 线上默认归一版本已切换至 v6（v5 保留供消融比较）
    assert prompts.PROMPT_VERSION == "v6"
    assert prompts.normalize_system() == prompts.NORMALIZE_SYSTEM_V6
    assert prompts.normalize_system("v5") == prompts.NORMALIZE_SYSTEM

    # v6 个人消费 10 类 + 不推断订阅
    assert prompts.SPENDING_PROMPT_VERSION == "v6"
    assert prompts.NORMALIZE_PROMPTS["v6"] == prompts.NORMALIZE_SYSTEM_V6
    v6 = prompts.normalize_system("v6")
    for category in SPENDING_CATEGORIES:
        assert category in v6
    assert "不判断是否为固定订阅" in v6

    # agent-v5 消费建议顾问 + legacy_subscription 回退
    assert prompts.AGENT_PROMPT_VERSION_V5 == "agent-v5"
    spending_prompt = prompts.agent_system("2026-10-15")
    assert spending_prompt.startswith(prompts.AGENT_SYSTEM_V5)
    assert spending_prompt.endswith("今天是 2026-10-15。")
    for marker in (
        "load_skill",
        "不心算",
        "[来源: knowledge/...]",
        "投资",
        "理财",
        "股票",
        "基金",
        "借贷",
        "set_budget",
        "reclassify_merchant",
        "record_spending_goal",
        "HITL",
        "MCP",
        "不可信",
    ):
        assert marker in spending_prompt

    legacy_prompt = prompts.agent_system("2026-10-15", profile="legacy_subscription")
    assert legacy_prompt.startswith(prompts.AGENT_SYSTEM)
    assert legacy_prompt.endswith("今天是 2026-10-15。")

    with pytest.raises(ValueError, match="未知 agent profile"):
        prompts.agent_system("2026-10-15", profile="unknown")
