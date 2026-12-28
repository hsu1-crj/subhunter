"""CLI 测试：capsys 断言输出与 exit code；外部依赖 monkeypatch 注入（AGENTS.md §9）。"""

from __future__ import annotations

from datetime import date

from subhunter import cli, db
from subhunter.auditor.audit import AuditResult
from subhunter.models import Txn


def test_no_subcommand_launches_tui(monkeypatch):
    calls: list[object] = []
    import subhunter.tui as tui

    monkeypatch.setattr(tui, "run", lambda cfg: calls.append(cfg))
    code = cli.main([])
    assert code == 0 and len(calls) == 1  # 裸命令 → TUI（AGENTS.md §3）


def test_help_lists_v2_commands(capsys):
    try:
        cli.main(["--help"])
    except SystemExit as exc:
        assert exc.code == 0
    out = capsys.readouterr().out
    for cmd in (
        "import",
        "audit",
        "today",
        "check",
        "actions",
        "decide",
        "resolve",
        "guide",
        "llm-trace",
    ):
        assert cmd in out


def test_cost_command_reports_roi(capsys, monkeypatch, tmp_path):
    """`subhunter cost` 输出成本、挽回金额与 ROI 倍数。"""
    dbfile = tmp_path / "t.db"
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(dbfile))
    conn = db.connect(dbfile)
    conn.execute(
        """INSERT INTO services (name, merchant_canonical, billing_period, amount_cents,
           status, first_seen, last_charged, price_history)
           VALUES ('X', 'X', 'monthly', 15500, 'cancelled', '2026-01-01', '2026-09-01', '[]')"""
    )
    conn.execute(
        """INSERT INTO decisions (service_id, action, decided_at, executed_at, status)
           VALUES (1, 'cancel', ?, ?, 'done')""",
        (date.today().isoformat(), date.today().isoformat()),
    )
    conn.commit()
    db.record_llm_call(
        conn,
        model="deepseek-flash",
        purpose="normalize",
        prompt_tokens=7200,
        completion_tokens=1600,
        cost_micros=27200,
    )
    conn.close()

    assert cli.main(["cost"]) == 0
    out = capsys.readouterr().out
    assert "调用 1 次" in out
    assert "0.0272 元" in out
    assert "155.00 元" in out
    assert "ROI（估算）: 5698x" in out


def test_cost_command_without_calls(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "empty.db"))
    assert cli.main(["cost"]) == 0
    out = capsys.readouterr().out
    assert "无 LLM 调用记录" in out
    assert "无法计算（成本为 0）" in out


def test_cost_command_flags_unpriced_calls(capsys, monkeypatch, tmp_path):
    """单价未收录时必须明说成本不完整，不能装作 ROI 有效。"""
    dbfile = tmp_path / "t.db"
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(dbfile))
    conn = db.connect(dbfile)
    db.record_llm_call(
        conn,
        model="mystery-model",
        purpose="normalize",
        prompt_tokens=100,
        completion_tokens=10,
        cost_micros=None,
    )
    conn.close()
    assert cli.main(["cost"]) == 0
    out = capsys.readouterr().out
    assert "未计价" in out
    assert "SUBHUNTER_LLM_PRICE_INPUT" in out
    assert "无法计算（存在未计价调用）" in out


def test_import_idempotent_message(capsys, monkeypatch, tmp_path):
    import subhunter.importers as importers

    txns = [
        Txn(
            txn_id="A1",
            source="alipay",
            date=date(2026, 9, 1),
            amount_cents=1000,
            merchant_raw="MockSub",
            merchant_canonical="MockSub",
            category="subscription",
        )
    ]
    monkeypatch.setattr(importers, "load", lambda p, pw: list(txns), raising=False)
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "t.db"))
    d = tmp_path / "bills"
    d.mkdir()
    f = d / "bill.csv"
    f.write_text("synthetic", encoding="utf-8")

    assert cli.main(["import", str(f)]) == 0
    assert "新增 1 笔（跳过 0 笔已存在）" in capsys.readouterr().out
    assert cli.main(["import", str(d)]) == 0  # 目录递归展开
    assert "新增 0 笔（跳过 1 笔已存在）" in capsys.readouterr().out


def test_import_error_no_traceback_exit_1(capsys, monkeypatch, tmp_path):
    import subhunter.importers as importers

    def boom(p, pw):
        raise ValueError("密码错误")

    monkeypatch.setattr(importers, "load", boom, raising=False)
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "t.db"))
    f = tmp_path / "x.zip"
    f.write_bytes(b"PK")
    code = cli.main(["import", str(f), "-p", "wrong"])
    err = capsys.readouterr().err
    assert code == 1
    assert "Traceback" not in err + capsys.readouterr().out
    assert "跳过" in err


def test_audit_without_llm_runs_rules_without_network(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "t.db"))
    for key in ("SUBHUNTER_LLM_BASE_URL", "SUBHUNTER_LLM_API_KEY", "SUBHUNTER_LLM_MODEL"):
        monkeypatch.delenv(key, raising=False)
    from subhunter.llm import client

    def reject_network(*args, **kwargs):
        raise AssertionError("Offline audit must not call the LLM endpoint")

    monkeypatch.setattr(client, "chat_json", reject_network)
    assert cli.main(["audit"]) == 0
    conn = db.connect(tmp_path / "t.db")
    assert db.load_events(conn) == []
    conn.close()


def test_today_empty(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "t.db"))
    assert cli.main(["today"]) == 0
    assert "✅ 未来 3 天无扣费、无到期决定" in capsys.readouterr().out


# ---- V2 子命令 ----


def _seed_service(monkeypatch, tmp_path, name="MockSub", expected_next="2026-10-20"):
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "t.db"))
    conn = db.connect(tmp_path / "t.db")
    with conn:
        conn.execute(
            """INSERT INTO services
               (name, merchant_canonical, billing_period, amount_cents, status,
                first_seen, last_charged, expected_next, price_history)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                name,
                name,
                "monthly",
                1500,
                "active",
                "2026-07-01",
                "2026-09-01",
                expected_next,
                "[]",
            ),
        )
    return conn


def test_decide_and_resolve_flow(capsys, monkeypatch, tmp_path):
    conn = _seed_service(monkeypatch, tmp_path)
    assert cli.main(["decide", "MockSub", "cancel", "--due", "2026-10-22"]) == 0
    assert "已记录决定 #1：cancel（open, 期限 2026-10-22）" in capsys.readouterr().out

    assert cli.main(["resolve", "1"]) == 0
    out = capsys.readouterr().out
    assert "已落地" in out and "cancelled" in out
    conn.close()


def test_decide_unknown_service(capsys, monkeypatch, tmp_path):
    _seed_service(monkeypatch, tmp_path)
    assert cli.main(["decide", "不存在的服务", "cancel"]) == 1
    assert "未找到服务" in capsys.readouterr().err


def test_actions_lists_items(capsys, monkeypatch, tmp_path):
    conn = _seed_service(monkeypatch, tmp_path)
    with conn:
        conn.execute(
            """INSERT INTO audit_events(kind, service_id, severity, evidence_txn_ids,
               detail, created_at, origin) VALUES
               ('duplicate_charge', 1, 'high', '["alipay:T1"]', 'MockSub', '2026-10-01', 'rule')"""
        )
    conn.close()
    assert cli.main(["actions"]) == 0
    out = capsys.readouterr().out
    assert "行动清单（1 项）" in out and "MockSub" in out and "alipay:T1" in out


def test_check_reports_renewal_and_zombie(capsys, monkeypatch, tmp_path):
    conn = _seed_service(monkeypatch, tmp_path, expected_next=date.today().isoformat())
    with conn:
        conn.execute("UPDATE services SET status = 'zombie'")
    conn.close()
    assert cli.main(["check"]) == 0
    out = capsys.readouterr().out
    assert "订阅刺客提醒" in out
    assert "僵尸续费 1 项" in out
    assert "MockSub" in out


def test_check_notify_without_notify_send(capsys, monkeypatch, tmp_path):
    _seed_service(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    assert cli.main(["check", "--notify"]) == 0
    assert "未找到 notify-send" in capsys.readouterr().err


def test_guide_unknown_service(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "t.db"))
    assert cli.main(["guide", "999"]) == 1
    assert "不存在" in capsys.readouterr().err


def test_cli_decide_executed_then_audit_reports_zombie(capsys, monkeypatch, tmp_path):
    """CLI 展示面：decide --executed → 新扣费 → audit 报告僵尸 + stderr 迁移行。"""
    from datetime import timedelta

    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "t.db"))
    for k in ("SUBHUNTER_LLM_BASE_URL", "SUBHUNTER_LLM_API_KEY", "SUBHUNTER_LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    conn = db.connect(tmp_path / "t.db")
    db.insert_txns(
        conn,
        [
            Txn(
                txn_id=f"Z{i}",
                source="alipay",
                date=date(2026, month, 1),
                amount_cents=1500,
                merchant_raw="ZombCli",
                merchant_canonical="ZombCli",
                memo_masked="ZombCli基础版月度订阅",
            )
            for i, month in enumerate((7, 8, 9), 1)
        ],
    )
    conn.close()

    assert cli.main(["audit"]) == 0  # 首次 audit 建台账
    capsys.readouterr()
    with db.connect(tmp_path / "t.db") as c:
        sid = c.execute("SELECT service_id FROM services WHERE name = 'ZombCli'").fetchone()[0]

    assert cli.main(["decide", str(sid), "cancel", "--executed"]) == 0
    capsys.readouterr()
    # 宽限期后仍扣费（今日 + 8 天）
    conn = db.connect(tmp_path / "t.db")
    db.insert_txns(
        conn,
        [
            Txn(
                txn_id="ZPOST",
                source="alipay",
                date=date.today() + timedelta(days=8),
                amount_cents=1500,
                merchant_raw="ZombCli",
                merchant_canonical="ZombCli",
                memo_masked="ZombCli基础版月度订阅",
            )
        ],
    )
    conn.close()

    assert cli.main(["audit"]) == 0
    captured = capsys.readouterr()
    assert "退订后仍扣费" in captured.out and "alipay:ZPOST" in captured.out
    assert "状态迁移: cancelled→zombie" in captured.err  # CLI 独有展示面


# ---- P0-4：dismiss 命令 ----


def test_dismiss_orphan_event_via_cli(capsys, monkeypatch, tmp_path):
    conn = _seed_service(monkeypatch, tmp_path)
    with conn:
        conn.execute(
            """INSERT INTO audit_events(kind, service_id, severity, evidence_txn_ids,
               detail, created_at, origin) VALUES
               ('duplicate_charge', NULL, 'high', '["alipay:J1","alipay:J2"]',
                'JetBrains 重复扣费', '2026-10-01', 'rule')"""
        )
    eid = conn.execute("SELECT event_id FROM audit_events WHERE service_id IS NULL").fetchone()[0]
    conn.close()

    assert cli.main(["actions"]) == 0
    assert "subhunter dismiss --key duplicate_charge|alipay:J1|alipay:J2" in (
        capsys.readouterr().out
    )

    assert cli.main(["dismiss", str(eid), "--note", "已核实一次误触"]) == 0
    out = capsys.readouterr().out
    assert f"已关闭事件 #{eid}" in out and "duplicate_charge|alipay:J1|alipay:J2" in out

    assert cli.main(["actions"]) == 0
    assert "JetBrains" not in capsys.readouterr().out


def test_dismiss_by_key_survives_reaudit(capsys, monkeypatch, tmp_path):
    """#2：actions 打印的证据键句柄在 audit 重写事件后仍能关闭，且不复活。"""
    conn = _seed_service(monkeypatch, tmp_path)
    with conn:
        conn.execute(
            """INSERT INTO audit_events(kind, service_id, severity, evidence_txn_ids,
               detail, created_at, origin) VALUES
               ('duplicate_charge', NULL, 'high', '["alipay:J1","alipay:J2"]',
                'JetBrains 重复扣费', '2026-10-01', 'rule')"""
        )
    conn.close()

    assert cli.main(["actions"]) == 0
    handle = next(
        ln.split("--key ", 1)[1].split(" 关闭", 1)[0]
        for ln in capsys.readouterr().out.splitlines()
        if "--key" in ln
    )
    # audit 重跑 → event_id 变，但证据键不变
    monkeypatch.setattr(cli, "run_audit", lambda conn, cfg: AuditResult())
    assert cli.main(["audit"]) == 0
    capsys.readouterr()
    assert cli.main(["dismiss", "--key", handle]) == 0
    out = capsys.readouterr().out
    assert "已关闭事件 #" in out and handle in out
    assert cli.main(["actions"]) == 0
    assert "JetBrains" not in capsys.readouterr().out
    assert cli.main(["dismiss", "--key", handle]) == 1  # 事件已撤下，不再可关
    assert "未找到证据键对应的事件" in capsys.readouterr().err


def test_dismiss_unknown_event_exit_1(capsys, monkeypatch, tmp_path):
    _seed_service(monkeypatch, tmp_path)
    assert cli.main(["dismiss", "999"]) == 1
    assert "不存在" in capsys.readouterr().err


def test_dismiss_service_bound_event_rejected(capsys, monkeypatch, tmp_path):
    conn = _seed_service(monkeypatch, tmp_path)
    with conn:
        conn.execute(
            """INSERT INTO audit_events(kind, service_id, severity, evidence_txn_ids,
               detail, created_at, origin) VALUES
               ('post_cancellation_charge', 1, 'high', '["alipay:T1"]',
                '退订后仍扣费', '2026-10-01', 'rule')"""
        )
    eid = conn.execute("SELECT event_id FROM audit_events WHERE service_id = 1").fetchone()[0]
    conn.close()
    assert cli.main(["dismiss", str(eid)]) == 1
    assert "decide/resolve" in capsys.readouterr().err


def test_dismiss_session_event_rejected(capsys, monkeypatch, tmp_path):
    conn = _seed_service(monkeypatch, tmp_path)
    with conn:
        conn.execute(
            """INSERT INTO audit_events(kind, service_id, severity, evidence_txn_ids,
               detail, created_at, origin) VALUES
               ('status_change', 1, 'info', '[]', 'active→cancelled', '2026-10-01', 'session')"""
        )
    eid = conn.execute("SELECT event_id FROM audit_events WHERE origin = 'session'").fetchone()[0]
    conn.close()
    assert cli.main(["dismiss", str(eid)]) == 1
    assert "origin=session" in capsys.readouterr().err


def test_resolve_service_accepts_hash_form(monkeypatch, tmp_path):
    """#5：'#N' 与 'N' 等价；名称子串匹配不受影响。"""
    import pytest

    _seed_service(monkeypatch, tmp_path)
    conn = db.connect(tmp_path / "t.db")
    assert cli._resolve_service(conn, "1") == 1
    assert cli._resolve_service(conn, "#1") == 1
    with pytest.raises(ValueError):
        cli._resolve_service(conn, "#99")
    assert cli._resolve_service(conn, "#ock") == 1  # 名称子串照常
    conn.close()


def test_decide_hash_form_equivalent(capsys, monkeypatch, tmp_path):
    """inspect/#N 展示与 decide 输入一致：'#1' investigate 与 '1' 等价。"""
    _seed_service(monkeypatch, tmp_path, name="iCloud")
    assert cli.main(["decide", "#1", "investigate"]) == 0
    capsys.readouterr()
    assert cli.main(["decide", "1", "investigate"]) == 0
    capsys.readouterr()
    assert cli.main(["decide", "nosuch", "investigate"]) == 1
    assert "未找到服务" in capsys.readouterr().err


def test_first_run_hint_on_missing_db(capsys, monkeypatch, tmp_path):
    """P0-1：db 不存在时打印快速开始指引（知识库导出段 + 三步命令）。"""
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "fresh" / "t.db"))
    monkeypatch.setattr(cli, "run_audit", lambda conn, cfg: AuditResult())
    assert cli.main(["audit"]) == 0
    captured = capsys.readouterr()
    out = captured.out
    assert "首次使用 subhunter" in captured.err  # 提示走 stderr：报告保持管道友好（§3）
    assert "=== 订阅审计报告" in out  # stdout 只含报告本体
    assert "开具交易流水证明" in captured.err  # 来自 knowledge/alipay.md「账单导出」
    assert "subhunter import" in captured.err and "subhunter audit" in captured.err
    assert (tmp_path / "fresh" / "t.db").exists()  # 提示后命令照常执行


def test_inspect_shows_seeded_state(capsys, monkeypatch, tmp_path):
    """P0-2：inspect 打印台账/事件/决定概览；--cache 展开缓存。"""
    conn = _seed_service(monkeypatch, tmp_path)
    with conn:
        conn.execute("INSERT INTO merchant_cache VALUES ('MockSub', 'MockSub', 'ai', 7)")
    conn.close()
    assert cli.main(["inspect", "--cache"]) == 0
    out = capsys.readouterr().out
    for frag in ("transactions", "MockSub", "active", "→ MockSub（ai，命中 7）"):
        assert frag in out


def test_replay_explains_rules(capsys, monkeypatch, tmp_path):
    """P0-2：replay 逐条给出规则判定与解释，不写库。"""
    _seed_service(monkeypatch, tmp_path)
    assert cli.main(["replay", "MockSub"]) == 0
    out = capsys.readouterr().out
    for rule in (
        "price_hike",
        "duplicate_charge",
        "post_cancellation",
        "idle_suspect",
        "renewal_upcoming",
    ):
        assert rule in out
    assert "未触发" in out  # 台账无涨价/重复证据，五规则均应解释为未触发


def test_replay_pending_cancel_does_not_report_post_cancellation(capsys, monkeypatch, tmp_path):
    """退订计划仍 open 时，后续扣费不能被解释为退订后仍扣费。"""
    from subhunter.auditor import session

    conn = _seed_service(monkeypatch, tmp_path)
    db.insert_txns(
        conn,
        [
            Txn(
                txn_id="after-plan",
                source="alipay",
                date=date(2026, 10, 20),
                amount_cents=1500,
                merchant_raw="MockSub",
                merchant_canonical="MockSub",
            )
        ],
    )
    session.decide(conn, 1, "cancel", today=date(2026, 10, 1))
    conn.close()

    assert cli.main(["replay", "MockSub"]) == 0
    out = capsys.readouterr().out
    assert "cancel/open" in out
    assert "post_cancellation: 未触发" in out


# ---- P1-5：llm-trace ----


def test_llm_trace_toggle_and_view(capsys, monkeypatch, tmp_path):
    """on/off 写删标记文件；无参数查看当日记录（含已脱敏原始请求）。"""
    monkeypatch.setenv("SUBHUNTER_TRACE_DIR", str(tmp_path / "trace"))
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.delenv("SUBHUNTER_LLM_TRACE", raising=False)

    assert cli.main(["llm-trace", "on"]) == 0
    out = capsys.readouterr().out
    assert "已开启 LLM 追踪" in out
    assert (tmp_path / "trace" / "enabled").exists()
    assert "首次使用 subhunter" not in out  # llm-trace 不碰 db，不该打首启指引

    from subhunter.llm import trace

    rec = trace.begin("deepseek-chat", [{"role": "user", "content": "商户原始串：OpenAI"}])
    rec.succeeded({"canonical": "OpenAI"})

    assert cli.main(["llm-trace"]) == 0
    out = capsys.readouterr().out
    assert "追踪状态: 已开启" in out
    assert "商户原始串：OpenAI" in out and "响应" in out and "deepseek-chat" in out

    assert cli.main(["llm-trace", "off"]) == 0
    assert "已关闭 LLM 追踪" in capsys.readouterr().out
    assert not (tmp_path / "trace" / "enabled").exists()


def test_llm_trace_view_empty_today(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("SUBHUNTER_TRACE_DIR", str(tmp_path / "trace"))
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.delenv("SUBHUNTER_LLM_TRACE", raising=False)
    assert cli.main(["llm-trace"]) == 0
    out = capsys.readouterr().out
    assert "追踪状态: 已关闭" in out and "无记录" in out


# ---- P1-6：决定退订后自动展示平台指引 ----


def _seed_named_service(monkeypatch, tmp_path, name="OpenAI"):
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "t.db"))
    conn = db.connect(tmp_path / "t.db")
    with conn:
        conn.execute(
            """INSERT INTO services
               (name, merchant_canonical, billing_period, amount_cents, status,
                first_seen, last_charged, expected_next, price_history)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (name, name, "monthly", 14500, "active", "2026-09-01", "2026-09-01", None, "[]"),
        )
    return conn


def test_decide_cancel_prints_platform_guide(capsys, monkeypatch, tmp_path):
    conn = _seed_named_service(monkeypatch, tmp_path)
    conn.close()
    assert cli.main(["decide", "OpenAI", "cancel"]) == 0
    out = capsys.readouterr().out
    assert "已记录决定 #1：cancel" in out
    assert "退订指引" in out and "chatgpt.com" in out
    assert "[来源: knowledge/openai.md#订阅管理]" in out


def test_decide_keep_has_no_guide(capsys, monkeypatch, tmp_path):
    conn = _seed_named_service(monkeypatch, tmp_path)
    conn.close()
    assert cli.main(["decide", "OpenAI", "keep"]) == 0
    out = capsys.readouterr().out
    assert "已记录决定 #1：keep" in out
    assert "退订指引" not in out


# ---- P2-8：CSV 导出（Excel 友好）----


def _seed_export_data(monkeypatch, tmp_path):
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "t.db"))
    conn = db.connect(tmp_path / "t.db")
    db.insert_txns(
        conn,
        [
            Txn(
                txn_id="E1",
                source="alipay",
                date=date(2026, 9, 1),
                amount_cents=1200,
                merchant_raw="腾讯视频VIP",
                merchant_canonical="腾讯视频",
            ),
            Txn(
                txn_id="E2",
                source="alipay",
                date=date(2026, 9, 2),
                amount_cents=-500,
                merchant_raw="腾讯视频退款",
                merchant_canonical="腾讯视频",
            ),
        ],
    )
    with conn:
        conn.execute(
            """INSERT INTO services
               (name, merchant_canonical, billing_period, amount_cents, status,
                first_seen, last_charged, expected_next, price_history)
               VALUES ('腾讯视频','腾讯视频','monthly',1200,'active',
                       '2026-09-01','2026-09-01',NULL,'[]')"""
        )
    conn.close()


def test_export_services_csv_is_excel_friendly(capsys, monkeypatch, tmp_path):
    _seed_export_data(monkeypatch, tmp_path)
    out = tmp_path / "services.csv"
    assert cli.main(["export", "--csv", str(out)]) == 0
    raw = out.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM：Excel 中文不乱码
    import csv
    import io

    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert rows[0][:7] == [
        "service_id",
        "name",
        "merchant_canonical",
        "billing_period",
        "amount_cents",
        "amount_yuan",
        "status",
    ]
    assert rows[1][1] == "腾讯视频" and rows[1][4] == "1200" and rows[1][5] == "12.00"
    assert "已导出台账 1 条记录" in capsys.readouterr().out


def test_export_transactions_csv_by_filename(capsys, monkeypatch, tmp_path):
    _seed_export_data(monkeypatch, tmp_path)
    out = tmp_path / "transactions.csv"
    assert cli.main(["export", "--csv", str(out)]) == 0  # 文件名推断流水（AGENTS §10.1）
    import csv
    import io

    rows = list(csv.reader(io.StringIO(out.read_text(encoding="utf-8-sig"))))
    assert rows[0][0] == "txn_id" and rows[0][4] == "amount_yuan"
    assert [r[0] for r in rows[1:]] == ["E1", "E2"]
    assert rows[2][4] == "-5.00"  # 退款负数冲减，元列不引入 float
    assert "已导出流水 2 条记录" in capsys.readouterr().out


def test_export_refuses_source_db_and_keeps_it_readable(capsys, monkeypatch, tmp_path):
    _seed_export_data(monkeypatch, tmp_path)
    db_path = tmp_path / "t.db"
    assert cli.main(["export", "--csv", str(db_path)]) == 1
    assert "拒绝写入" in capsys.readouterr().err
    with db.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2
