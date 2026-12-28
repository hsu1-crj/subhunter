"""V5 CLI 测试：summary、budget 与 agent --profile。"""

from __future__ import annotations

from datetime import date, datetime

from subhunter import cli, db
from subhunter.llm.client import AssistantTurn
from subhunter.models import Txn


def _seed_cli_v5(monkeypatch, tmp_path):
    dbfile = tmp_path / "cli_v5.db"
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(dbfile))
    conn = db.connect(dbfile)
    try:
        db.insert_txns(
            conn,
            [
                Txn(
                    txn_id="P1",
                    source="alipay",
                    date=date(2026, 9, 8),
                    amount_cents=10000,
                    merchant_raw="合成餐馆",
                    merchant_canonical="合成餐馆",
                    category="food",
                ),
                Txn(
                    txn_id="C1",
                    source="alipay",
                    date=date(2026, 10, 4),
                    amount_cents=35000,
                    merchant_raw="合成餐馆",
                    merchant_canonical="合成餐馆",
                    category="food",
                ),
                Txn(
                    txn_id="C2",
                    source="wechat",
                    date=date(2026, 10, 5),
                    amount_cents=4000,
                    merchant_raw="合成咖啡",
                    merchant_canonical="合成咖啡",
                    category="food",
                    charged_at=datetime(2026, 10, 5, 10, 0, 0),
                ),
                Txn(
                    txn_id="C3",
                    source="wechat",
                    date=date(2026, 10, 5),
                    amount_cents=4000,
                    merchant_raw="合成咖啡",
                    merchant_canonical="合成咖啡",
                    category="food",
                    charged_at=datetime(2026, 10, 5, 10, 10, 0),
                ),
                Txn(
                    txn_id="C4",
                    source="alipay",
                    date=date(2026, 10, 6),
                    amount_cents=6000,
                    merchant_raw="合成书店",
                    merchant_canonical="合成书店",
                    category="education",
                ),
            ],
        )
        db.upsert_budget(conn, "total", "", "2026-10", 50000)
        db.create_spending_goal(conn, "2026-10", "十月控制餐饮", 40000, category="food")
    finally:
        conn.close()
    return dbfile


def test_help_lists_v5_subcommands(capsys):
    try:
        cli.main(["--help"])
    except SystemExit as exc:
        assert exc.code == 0
    out = capsys.readouterr().out
    assert "summary" in out
    assert "budget" in out
    assert "agent" in out


def test_cli_summary_renders_full_v5_sections(capsys, monkeypatch, tmp_path):
    _seed_cli_v5(monkeypatch, tmp_path)
    assert cli.main(["summary"]) == 0
    out = capsys.readouterr().out
    assert "个人消费总览（2026-10）" in out
    assert "¥490.00" in out
    assert "分类占比" in out
    assert "餐饮外卖" in out and "学习教育" in out
    assert "环比变化（vs 2026-09）" in out
    assert "显著上涨分类" in out
    assert "消费异动" in out and "疑似重复扣款" in out and "合成咖啡" in out
    assert "预算进度" in out and "总预算" in out and "¥500.00" in out
    assert "消费目标" in out and "十月控制餐饮" in out


def test_cli_summary_explicit_month_and_invalid_month(capsys, monkeypatch, tmp_path):
    _seed_cli_v5(monkeypatch, tmp_path)
    assert cli.main(["summary", "--month", "2026-09"]) == 0
    out = capsys.readouterr().out
    assert "个人消费总览（2026-09）" in out
    assert "¥100.00" in out

    assert cli.main(["summary", "--month", "2026-99"]) == 1
    assert "YYYY-MM" in capsys.readouterr().err


def test_cli_summary_empty_db(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "empty.db"))
    assert cli.main(["summary", "--month", "2026-10"]) == 0
    out = capsys.readouterr().out
    assert "本月暂无消费记录" in out
    assert "未设置预算" in out


def test_cli_budget_set_and_inspect(capsys, monkeypatch, tmp_path):
    dbfile = _seed_cli_v5(monkeypatch, tmp_path)

    # 设定默认月模板总预算 + 分类预算（int 分验证）
    assert cli.main(["budget", "--set", "3000"]) == 0
    assert "总预算（默认月模板）上限 ¥3000.00" in capsys.readouterr().out

    assert cli.main(["budget", "--month", "2026-10", "--set", "1500.50", "--category", "food"]) == 0
    assert "餐饮外卖（2026-10）上限 ¥1500.50" in capsys.readouterr().out

    conn = db.connect(dbfile)
    try:
        budgets = {
            (b.scope_type, b.scope_key, b.month): b.limit_cents for b in db.load_budgets(conn)
        }
        assert budgets[("total", "", "")] == 300000
        assert budgets[("category", "food", "2026-10")] == 150050
    finally:
        conn.close()

    # 查看进度（全部 & 按分类筛选）
    assert cli.main(["budget", "--month", "2026-10"]) == 0
    out = capsys.readouterr().out
    assert "预算进度（2026-10）" in out
    assert "总预算" in out and "¥500.00" in out  # 2026-10 显式覆盖默认模板
    assert "餐饮外卖" in out and "¥1500.50" in out

    assert cli.main(["budget", "--month", "2026-10", "--category", "food"]) == 0
    filtered = capsys.readouterr().out
    assert "餐饮外卖" in filtered
    assert "总预算" not in filtered


def test_cli_budget_rejects_invalid_arguments(capsys, monkeypatch, tmp_path):
    dbfile = tmp_path / "bad_budget.db"
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(dbfile))

    for argv in (
        ["budget", "--set", "0"],
        ["budget", "--set", "-100"],
        ["budget", "--set", "12.345"],
        ["budget", "--set", "abc"],
        ["budget", "--set", "500", "--category", "not_a_cat"],
        ["budget", "--set", "500", "--month", "2026-13"],
        ["budget", "--month", "bad"],
    ):
        assert cli.main(argv) == 1
        assert "错误:" in capsys.readouterr().err

    conn = db.connect(dbfile)
    try:
        assert db.load_budgets(conn) == []
    finally:
        conn.close()


def test_cli_agent_profile_option(capsys, monkeypatch, tmp_path):
    from subhunter.llm import agent as agent_mod

    dbfile = tmp_path / "agent_profile.db"
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(dbfile))
    monkeypatch.setenv("SUBHUNTER_LLM_BASE_URL", "https://api.example.invalid/v1")
    monkeypatch.setenv("SUBHUNTER_LLM_API_KEY", "sk-test")
    monkeypatch.setenv("SUBHUNTER_LLM_MODEL", "test-model")
    db.connect(dbfile).close()

    seen_tools: list[list[str]] = []

    def fake_chat_tools(base_url, api_key, model, messages, tools, **kwargs):
        seen_tools.append([t["function"]["name"] for t in tools])
        return AssistantTurn("ok")

    monkeypatch.setattr(agent_mod, "chat_tools", fake_chat_tools)

    # 默认 spending profile
    assert cli.main(["agent", "看看支出"]) == 0
    assert capsys.readouterr().out.strip() == "ok"
    assert "get_spending_summary" in seen_tools[-1]
    assert "list_services" not in seen_tools[-1]

    # 显式 --profile legacy_subscription
    assert cli.main(["agent", "--profile", "legacy_subscription", "看看订阅"]) == 0
    assert capsys.readouterr().out.strip() == "ok"
    assert "list_services" in seen_tools[-1]
    assert "get_spending_summary" not in seen_tools[-1]
