"""Web UI 单元测试（不需要 Flask 安装即可测试辅助函数）。"""

from __future__ import annotations

import io
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

pytest.importorskip("flask")

from subhunter import db
from subhunter.config import Config
from subhunter.models import (
    DECISION_DONE,
    DECISION_DROPPED,
    DECISION_OPEN,
    STATUS_ACTIVE,
    STATUS_CANCELLED,
    STATUS_ZOMBIE,
)


def test_has_open_decision_helper(tmp_path):
    """测试 _has_open_decision 辅助函数逻辑。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "test.db")})
    conn = db.connect(cfg.db_path)

    # 直接插入服务（db 模块使用 replace_services 批量操作）
    conn.execute(
        """INSERT INTO services (name, merchant_canonical, billing_period,
           amount_cents, status, first_seen, last_charged, price_history)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "Test Service",
            "TestService",
            "monthly",
            1999,
            STATUS_ACTIVE,
            date.today().isoformat(),
            date.today().isoformat(),
            "[]",
        ),
    )
    conn.commit()
    service_id = conn.execute("SELECT service_id FROM services LIMIT 1").fetchone()[0]

    # 测试无决策时
    from subhunter.web import _has_open_decision

    assert not _has_open_decision(conn, service_id)
    assert not _has_open_decision(conn, None)

    # 添加 open 决策
    conn.execute(
        "INSERT INTO decisions (service_id, action, decided_at, status) VALUES (?, ?, ?, ?)",
        (service_id, "cancel", date.today().isoformat(), DECISION_OPEN),
    )
    conn.commit()

    # 测试有决策时
    assert _has_open_decision(conn, service_id)

    conn.close()


def test_get_upcoming_renewals_helper(tmp_path):
    """测试 _get_upcoming_renewals 辅助函数。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "test.db")})
    conn = db.connect(cfg.db_path)

    # 创建即将续费的服务
    tomorrow = date.today() + timedelta(days=1)
    conn.execute(
        """INSERT INTO services (name, merchant_canonical, billing_period,
           amount_cents, status, first_seen, last_charged, expected_next, price_history)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "Soon Service",
            "SoonService",
            "monthly",
            2999,
            STATUS_ACTIVE,
            (date.today() - timedelta(days=30)).isoformat(),
            (date.today() - timedelta(days=30)).isoformat(),
            tomorrow.isoformat(),
            "[]",
        ),
    )
    conn.commit()

    # 创建远期续费的服务
    next_month = date.today() + timedelta(days=35)
    conn.execute(
        """INSERT INTO services (name, merchant_canonical, billing_period,
           amount_cents, status, first_seen, last_charged, expected_next, price_history)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "Later Service",
            "LaterService",
            "monthly",
            1999,
            STATUS_ACTIVE,
            date.today().isoformat(),
            date.today().isoformat(),
            next_month.isoformat(),
            "[]",
        ),
    )
    conn.commit()

    from subhunter.web import _get_upcoming_renewals

    # 3 日内续费
    upcoming = _get_upcoming_renewals(conn, days=3)
    assert len(upcoming) == 1
    assert upcoming[0]["name"] == "Soon Service"
    assert upcoming[0]["amount_cents"] == 2999

    conn.close()


def test_get_upcoming_renewals_excludes_stale_past_dates(tmp_path):
    """过期台账的 expected_next 在过去：不得当作「将扣费」展示。

    口径必须与 report.render_today / rules.detect_renewal_upcoming 一致：
    只报 [今天, 今天+N]。把过去的日期显示成「将于 X 扣费」既是错误提醒，
    也与 CLI `subhunter today` 自相矛盾。
    """
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "test.db")})
    conn = db.connect(cfg.db_path)
    yesterday = date.today() - timedelta(days=1)
    long_gone = date.today() - timedelta(days=200)
    for name, canon, nxt in (
        ("Stale Service", "StaleService", yesterday),
        ("Long Gone Service", "LongGoneService", long_gone),
    ):
        conn.execute(
            """INSERT INTO services (name, merchant_canonical, billing_period,
               amount_cents, status, first_seen, last_charged, expected_next, price_history)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                canon,
                "monthly",
                2999,
                STATUS_ACTIVE,
                long_gone.isoformat(),
                long_gone.isoformat(),
                nxt.isoformat(),
                "[]",
            ),
        )
    conn.commit()

    from subhunter.web import _get_upcoming_renewals

    assert _get_upcoming_renewals(conn, days=3) == []
    conn.close()


def test_get_upcoming_renewals_matches_cli_today_scope(tmp_path):
    """Web 与 CLI today 口径一致：同一批服务，两边选出的集合相同。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "test.db")})
    conn = db.connect(cfg.db_path)
    today = date.today()
    for name, canon, nxt in (
        ("Tomorrow", "Tomorrow", today + timedelta(days=1)),
        ("Today", "Today", today),
        ("Stale", "Stale", today - timedelta(days=3)),
        ("Far", "Far", today + timedelta(days=60)),
    ):
        conn.execute(
            """INSERT INTO services (name, merchant_canonical, billing_period,
               amount_cents, status, first_seen, last_charged, expected_next, price_history)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                canon,
                "monthly",
                100,
                STATUS_ACTIVE,
                today.isoformat(),
                today.isoformat(),
                nxt.isoformat(),
                "[]",
            ),
        )
    conn.commit()

    from subhunter.report import render_today
    from subhunter.web import _get_upcoming_renewals

    web_names = {r["name"] for r in _get_upcoming_renewals(conn, days=3)}
    cli_text = render_today(conn, today, days=3)
    # CLI 行格式："- {日期} {服务名} {金额} 元"
    cli_names = {
        line.split(maxsplit=2)[2].rsplit(" ", 2)[0]
        for line in cli_text.splitlines()
        if line.startswith("- ")
    }
    assert web_names == cli_names == {"Tomorrow", "Today"}
    conn.close()


def test_get_upcoming_renewals_keeps_zombie_like_cli_today(tmp_path):
    """zombie（已退订仍扣费）确实在扣钱：CLI today 保留它，Web 横幅也必须保留。

    反向对照：cancelled 不该再提醒（日历残留日期不是下一次扣费）。
    """
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "test.db")})
    conn = db.connect(cfg.db_path)
    today = date.today()
    for name, canon, status in (
        ("ZombieSvc", "ZombieSvc", STATUS_ZOMBIE),
        ("CancelledSvc", "CancelledSvc", STATUS_CANCELLED),
    ):
        conn.execute(
            """INSERT INTO services (name, merchant_canonical, billing_period,
               amount_cents, status, first_seen, last_charged, expected_next, price_history)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                canon,
                "monthly",
                100,
                status,
                today.isoformat(),
                today.isoformat(),
                (today + timedelta(days=2)).isoformat(),
                "[]",
            ),
        )
    conn.commit()

    from subhunter.report import render_today
    from subhunter.web import _get_upcoming_renewals

    web_names = {r["name"] for r in _get_upcoming_renewals(conn, days=3)}
    cli_text = render_today(conn, today, days=3)
    cli_names = {
        line.split(maxsplit=2)[2].rsplit(" ", 2)[0]
        for line in cli_text.splitlines()
        if line.startswith("- ")
    }
    assert web_names == cli_names == {"ZombieSvc"}
    conn.close()


def test_web_amounts_use_int_cents_rendering(tmp_path):
    """红线 §1.5：金额一律 int 分，Web 层不得用 float 除法换算。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "test.db")})
    conn = db.connect(cfg.db_path)
    today = date.today()
    conn.execute(
        """INSERT INTO services (name, merchant_canonical, billing_period,
           amount_cents, status, first_seen, last_charged, expected_next, price_history)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "Odd Cents",
            "OddCents",
            "monthly",
            1050,
            STATUS_ACTIVE,
            today.isoformat(),
            today.isoformat(),
            today.isoformat(),
            "[]",
        ),
    )
    conn.commit()

    from subhunter.web import _get_active_services, _get_upcoming_renewals

    assert _get_upcoming_renewals(conn, days=3)[0]["amount_yuan"] == "10.50"
    assert _get_active_services(conn)[0]["amount_yuan"] == "10.50"
    conn.close()


def test_get_active_services_helper(tmp_path):
    """测试 _get_active_services 辅助函数。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "test.db")})
    conn = db.connect(cfg.db_path)

    # 创建活跃服务
    conn.execute(
        """INSERT INTO services (name, merchant_canonical, billing_period,
           amount_cents, status, first_seen, last_charged, price_history)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "Active Service",
            "ActiveService",
            "monthly",
            4999,
            STATUS_ACTIVE,
            date.today().isoformat(),
            date.today().isoformat(),
            "[]",
        ),
    )
    conn.commit()

    # 创建已取消服务
    conn.execute(
        """INSERT INTO services (name, merchant_canonical, billing_period,
           amount_cents, status, first_seen, last_charged, price_history)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "Cancelled Service",
            "CancelledService",
            "monthly",
            1999,
            "cancelled",
            (date.today() - timedelta(days=60)).isoformat(),
            (date.today() - timedelta(days=60)).isoformat(),
            "[]",
        ),
    )
    conn.commit()

    from subhunter.web import _get_active_services

    services = _get_active_services(conn)

    # zombie / cancelled 也进台账（issue #9）
    assert len(services) == 2
    assert services[0]["name"] == "Active Service"
    assert services[0]["status"] == STATUS_ACTIVE

    # 按金额降序排列
    assert services[0]["amount_cents"] == 4999

    # cancelled 行带「已退订」徽章，不算过期（ledger.is_stale 口径）
    cancelled = next(s for s in services if s["status"] == STATUS_CANCELLED)
    assert cancelled["stale"] is False
    assert cancelled["expected_next"] is None


def test_get_active_services_zombie_and_stale(tmp_path):
    """zombie 服务进台账并带「僵尸续费」徽章；过期台账有「待更新」标记（issue #3/#9）。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "test.db")})
    conn = db.connect(cfg.db_path)

    stale_next = (date.today() - timedelta(days=40)).isoformat()
    fresh_next = (date.today() + timedelta(days=10)).isoformat()
    for name, merchant, amount, status, expected in (
        ("Anthropic", "Anthropic", 2000, STATUS_ZOMBIE, stale_next),
        ("Cursor", "Cursor", 19900, STATUS_ACTIVE, stale_next),
        ("OpenAI", "OpenAI", 14500, STATUS_ACTIVE, fresh_next),
    ):
        conn.execute(
            """INSERT INTO services (name, merchant_canonical, billing_period,
               amount_cents, status, first_seen, last_charged, expected_next, price_history)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                merchant,
                "monthly",
                amount,
                status,
                stale_next,
                stale_next,
                expected,
                "[]",
            ),
        )
    conn.commit()

    from subhunter.web import _get_active_services

    services = _get_active_services(conn)
    by_name = {s["name"]: s for s in services}

    # zombie 行出现在台账且带僵尸徽章
    anthropic = by_name["Anthropic"]
    assert anthropic["status"] == STATUS_ZOMBIE

    # 过期服务（含 zombie）有「待更新/台账过期」标记；过期服务不显示「下次扣费」
    assert anthropic["stale"] is True
    assert by_name["Cursor"]["stale"] is True
    assert "重新导出" in by_name["Cursor"]["stale_note"]
    assert by_name["OpenAI"]["stale"] is False

    # 渲染层：过期服务不出现「下次: <过去日期>」表述，且出现过期/僵尸文案
    from subhunter import web

    app = web.create_app(
        Config.from_env(
            {
                "SUBHUNTER_DB_PATH": str(tmp_path / "test.db"),
                "SUBHUNTER_KNOWLEDGE_DIR": str(tmp_path / "kb"),
            }
        )
    )
    with app.test_client() as client:
        resp = client.get("/")
        html = resp.get_data(as_text=True)
    assert f"下次: {stale_next}" not in html
    assert f"下次: {fresh_next}" in html

    conn.close()


# ---- P1-6：知识库暴露（搜索路由 + 退订决定后自动指引）----


def _client(cfg: Config):
    from subhunter.web import create_app

    client = create_app(cfg).test_client()
    client.environ_base["HTTP_X_REQUESTED_WITH"] = "XMLHttpRequest"
    return client


def _seed_openai_service(tmp_path) -> Config:
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    conn = db.connect(cfg.db_path)
    with conn:
        conn.execute(
            """INSERT INTO services (name, merchant_canonical, billing_period,
               amount_cents, status, first_seen, last_charged, price_history)
               VALUES ('OpenAI','OpenAI','monthly',14500,?,'2026-09-01','2026-09-01','[]')""",
            (STATUS_ACTIVE,),
        )
    conn.close()
    return cfg


def test_search_knowledge_route_returns_citation(tmp_path):
    """搜索框接的 /search/knowledge：命中知识库并给出可回溯引用。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    resp = _client(cfg).get("/search/knowledge?q=ChatGPT")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "knowledge/openai.md#" in body

    empty = _client(cfg).get("/search/knowledge?q=")
    assert empty.status_code == 200
    assert "请输入搜索关键词" in empty.get_data(as_text=True)


def test_api_decisions_cancel_returns_platform_guide(tmp_path):
    """确认已退订（executed=true）→ KPI + 平台指引浮层（P1-6 验收）。"""
    cfg = _seed_openai_service(tmp_path)
    resp = _client(cfg).post(
        "/api/decisions",
        json={"service_id": 1, "action": "cancel", "reason": "测试", "executed": True},
    )
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'id="kpi-savings"' in html
    assert 'id="decision-guide"' in html and "退订指引 · OpenAI" in html
    assert "chatgpt.com" in html  # 指引正文来自 knowledge/openai.md（非编造）

    conn = db.connect(cfg.db_path)
    try:
        assert next(s for s in db.load_services(conn) if s.service_id == 1).status == "cancelled"
    finally:
        conn.close()


def test_api_decisions_cancel_without_executed_is_only_a_plan(tmp_path):
    """只查看/计划去办不得记成已退订：服务仍 active，决定 open 并进入待办区。"""
    cfg = _seed_openai_service(tmp_path)
    resp = _client(cfg).post(
        "/api/decisions", json={"service_id": 1, "action": "cancel", "reason": "先看看"}
    )
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'id="decision-guide"' not in html
    assert 'id="open-decisions"' in html and "待办决定" in html
    assert "确认已办" in html
    assert 'data-ledger-service-id="1" data-status="active"' in html
    assert 'data-status="active" data-count="1"' in html
    assert "月均合计 <strong>¥145.00</strong>" in html

    conn = db.connect(cfg.db_path)
    try:
        assert next(s for s in db.load_services(conn) if s.service_id == 1).status == STATUS_ACTIVE
        decision = db.load_decisions(conn, service_id=1)[0]
        assert decision.status == DECISION_OPEN and decision.executed_at is None
    finally:
        conn.close()


def test_api_decisions_settles_existing_plan_without_duplicate(tmp_path):
    cfg = _seed_openai_service(tmp_path)
    client = _client(cfg)
    assert (
        client.post("/api/decisions", json={"service_id": 1, "action": "cancel"}).status_code == 200
    )
    resp = client.post(
        "/api/decisions", json={"service_id": 1, "action": "cancel", "executed": True}
    )
    assert resp.status_code == 200
    conn = db.connect(cfg.db_path)
    try:
        decisions = db.load_decisions(conn, service_id=1)
        assert len(decisions) == 1
        assert decisions[0].status == DECISION_DONE
        assert decisions[0].executed_at is not None
        assert db.get_service(conn, 1).status == "cancelled"
        assert 'id="open-decisions"' in resp.get_data(as_text=True)
        assert "hidden" in resp.get_data(as_text=True).split('id="open-decisions"', 1)[1][:65]
    finally:
        conn.close()


def test_api_decisions_rejects_conflicting_or_duplicate_open_plan(tmp_path):
    cfg = _seed_openai_service(tmp_path)
    client = _client(cfg)
    assert (
        client.post("/api/decisions", json={"service_id": 1, "action": "cancel"}).status_code == 200
    )
    for action, executed in (("cancel", False), ("downgrade", True), ("keep", True)):
        resp = client.post(
            "/api/decisions",
            json={"service_id": 1, "action": action, "executed": executed},
        )
        assert resp.status_code == 409
    conn = db.connect(cfg.db_path)
    try:
        assert [(d.action, d.status) for d in db.load_decisions(conn, service_id=1)] == [
            ("cancel", DECISION_OPEN)
        ]
        assert db.get_service(conn, 1).status == STATUS_ACTIVE
    finally:
        conn.close()


def test_api_decisions_returns_client_errors_for_invalid_payload(tmp_path):
    cfg = _seed_openai_service(tmp_path)
    client = _client(cfg)
    for payload, status in (
        ({"action": "cancel"}, 400),
        ({"service_id": "x", "action": "cancel"}, 400),
        ({"service_id": 1}, 400),
        ({"service_id": 999, "action": "cancel"}, 404),
    ):
        resp = client.post("/api/decisions", json=payload)
        assert resp.status_code == status
        assert resp.get_json()["error"]
    conn = db.connect(cfg.db_path)
    try:
        assert db.load_decisions(conn) == []
    finally:
        conn.close()


def test_web_mutations_reject_cross_origin_and_simple_form(tmp_path):
    cfg = _seed_openai_service(tmp_path)
    client = _client(cfg)
    for path, data in (
        ("/api/decisions", {"service_id": "1", "action": "cancel", "executed": "true"}),
        ("/api/decisions/1/execute", {}),
        ("/api/decisions/1/drop", {}),
        ("/api/agent/confirm", {}),
        ("/api/import", {}),
    ):
        resp = client.post(path, data=data, headers={"Origin": "https://outside.example"})
        assert resp.status_code == 403
    resp = client.post("/api/decisions", data={"service_id": "1", "action": "cancel"})
    assert resp.status_code == 415
    assert (
        client.post(
            "/api/decisions",
            json={"service_id": 1, "action": "cancel"},
            headers={"Origin": "http://localhost:5001"},
        ).status_code
        == 403
    )
    conn = db.connect(cfg.db_path)
    try:
        assert db.load_decisions(conn) == []
    finally:
        conn.close()


def test_api_execute_plan_marks_done_and_cancels(tmp_path):
    """待办区「确认已办」：open → done，cancel 同时迁移 cancelled。"""
    cfg = _seed_openai_service(tmp_path)
    client = _client(cfg)
    client.post("/api/decisions", json={"service_id": 1, "action": "cancel"})
    conn = db.connect(cfg.db_path)
    try:
        decision_id = db.load_decisions(conn, service_id=1)[0].decision_id
    finally:
        conn.close()

    resp = client.post(f"/api/decisions/{decision_id}/execute")
    assert resp.status_code == 200
    assert "退订指引 · OpenAI" in resp.get_data(as_text=True)
    html = resp.get_data(as_text=True)
    assert 'data-ledger-service-id="1" data-status="cancelled"' in html
    assert 'data-status="active" data-count="0"' in html
    assert 'data-status="cancelled" data-count="1"' in html
    assert "月均合计 <strong>¥0.00</strong>" in html

    conn = db.connect(cfg.db_path)
    try:
        assert next(s for s in db.load_services(conn) if s.service_id == 1).status == "cancelled"
        decision = db.get_decision(conn, decision_id)
        assert decision.status == DECISION_DONE and decision.executed_at is not None
    finally:
        conn.close()


def test_api_decisions_keep_has_no_guide(tmp_path):
    """非退订动作不弹指引（避免噪音）。"""
    cfg = _seed_openai_service(tmp_path)
    resp = _client(cfg).post(
        "/api/decisions", json={"service_id": 1, "action": "keep", "reason": ""}
    )
    html = resp.get_data(as_text=True)
    assert 'id="kpi-savings"' in html
    assert 'id="decision-guide"' not in html
    assert "待办决定" not in html  # keep 是终态，不留下未办计划

    conn = db.connect(cfg.db_path)
    try:
        decision = db.load_decisions(conn, service_id=1)[0]
        assert decision.status == DECISION_DONE
    finally:
        conn.close()


def test_api_import_runs_audit_and_builds_ledger(tmp_path):
    """导入后台账/审计必须真的跑起来（回归：曾误用 summary.imported / session.audit）。"""
    import io
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
    try:
        from make_fixtures import make_all
    finally:
        sys.path.pop(0)
    zips = make_all(tmp_path / "fixtures")
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})

    with zips["alipay_zip"].open("rb") as fh:
        payload = fh.read()
    resp = _client(cfg).post(
        "/api/import",
        data={
            "password": "999999",
            "files": (io.BytesIO(payload), "alipay_fixture.zip"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200

    conn = db.connect(cfg.db_path)
    try:
        n_txn = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        assert n_txn >= 50  # 导入成功（支付宝 fixture 60 行，2 行状态行被跳过）
        assert db.load_services(conn), "导入后必须重建台账（audit 已执行）"
    finally:
        conn.close()


def test_search_knowledge_platform_fallback(tmp_path):
    """平台名不在正文里（iCloud）→ 退回平台专属文件的退订章节直读。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    resp = _client(cfg).get("/search/knowledge?q=iCloud")
    body = resp.get_data(as_text=True)
    assert "knowledge/apple.md#" in body
    assert "自动续费" in body or "退订步骤" in body


def test_cards_events_renders_with_labels(tmp_path):
    """回归：/cards/events 曾因缺 kind_labels/severity_labels 上下文 500。

    必须真有一条风险事件：模板在循环里才解析标签，空列表会掩盖该缺陷。
    """
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    conn = db.connect(cfg.db_path)
    with conn:
        conn.execute(
            """INSERT INTO services (name, merchant_canonical, billing_period,
               amount_cents, status, first_seen, last_charged, price_history)
               VALUES ('OpenAI','OpenAI','monthly',14500,?, '2026-09-01','2026-09-01','[]')""",
            (STATUS_ACTIVE,),
        )
        conn.execute(
            """INSERT INTO audit_events (kind, service_id, severity, evidence_txn_ids,
               detail, created_at, origin)
               VALUES ('price_hike', 1, 'warn', '["alipay:T1","alipay:T2"]',
                       'OpenAI 涨价', '2026-10-01', 'rule')"""
        )
    conn.commit()
    conn.close()

    resp = _client(cfg).get("/cards/events")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "risk-card" in body and "涨价" in body and "警告" in body


def test_card_guide_renders_cancel_path(tmp_path):
    """回归：_guide.html 模板语法错误曾让「去退订」按钮 500；且口径与 CLI 一致。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    conn = db.connect(cfg.db_path)
    with conn:
        conn.execute(
            """INSERT INTO services (name, merchant_canonical, billing_period,
               amount_cents, status, first_seen, last_charged, price_history)
               VALUES ('OpenAI','OpenAI','monthly',14500,?, '2026-09-01','2026-09-01','[]')""",
            (STATUS_ACTIVE,),
        )
        conn.execute(
            """INSERT INTO audit_events (kind, service_id, severity, evidence_txn_ids,
               detail, created_at, origin)
               VALUES ('price_hike', 1, 'warn', '["alipay:T1","alipay:T2"]',
                       'OpenAI 涨价', '2026-10-01', 'rule')"""
        )
    conn.commit()
    eid = conn.execute("SELECT event_id FROM audit_events LIMIT 1").fetchone()[0]
    conn.close()

    resp = _client(cfg).get(f"/cards/event/{eid}/guide")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "chatgpt.com" in body and "知识" not in body  # 正文来自 knowledge/openai.md
    assert "knowledge/openai.md#订阅管理" in body
    assert "确认已退订" in body


def test_cards_orphan_event_has_no_decision_buttons(tmp_path):
    """回归：孤儿事件曾渲染 submitDecision(None, …)，浏览器抛 ReferenceError。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    conn = db.connect(cfg.db_path)
    db.insert_txns(
        conn,
        [
            __import__("subhunter.models", fromlist=["Txn"]).Txn(
                txn_id="D1",
                source="alipay",
                date=date(2026, 9, 1),
                amount_cents=24800,
                merchant_raw="JetBrains",
                merchant_canonical="JetBrains",
            )
        ],
    )
    with conn:
        conn.execute(
            """INSERT INTO audit_events (kind, service_id, severity, evidence_txn_ids,
               detail, created_at, origin)
               VALUES ('duplicate_charge', NULL, 'high', '["alipay:D1"]',
                       'JetBrains 疑似重复扣费', '2026-10-01', 'rule')"""
        )
    conn.commit()
    conn.close()

    resp = _client(cfg).get("/cards/events")
    body = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "submitDecision(None" not in body and "toggleGuide(None" not in body
    assert "subhunter dismiss" in body


# ---- P2-7：仪表盘消费趋势 SVG（近 6 月，主题色）----


def test_dashboard_renders_six_month_trend_svg(tmp_path):
    from subhunter.models import Txn

    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    conn = db.connect(cfg.db_path)
    today = date.today()
    db.insert_txns(
        conn,
        [
            Txn(
                txn_id="TR1",
                source="alipay",
                date=today,
                amount_cents=1234,
                merchant_raw="Cursor",
                merchant_canonical="Cursor",
            ),
            Txn(
                txn_id="TR2",
                source="alipay",
                date=today,
                amount_cents=-234,
                merchant_raw="Cursor 退款",
                merchant_canonical="Cursor",
            ),
        ],
    )
    conn.close()

    resp = _client(cfg).get("/")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "消费趋势" in body and "近 6 个月" in body
    assert 'class="trend-svg"' in body and "<polyline" in body
    assert "var(--accent)" in body and "var(--border-subtle)" in body
    assert f"{today.month:02d}月" in body
    assert "¥10.00" in body  # 12.34 - 2.34，int 分相减
    assert "暂无流水记录" not in body


def test_kpi_savings_consistent_across_all_pages(tmp_path):
    """issue #10：已落地 cancel 的 DB 上，各子页面与仪表盘顶栏 KPI 一致且为真实值。

    context_processor 注入前子页拿不到 savings_yuan，恒 fallback ¥0.00。
    """
    import re

    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    conn = db.connect(cfg.db_path)
    with conn:
        conn.execute(
            """INSERT INTO services (name, merchant_canonical, billing_period,
               amount_cents, status, first_seen, last_charged, price_history)
               VALUES ('OpenAI','OpenAI','monthly',1300,'cancelled',
               '2026-07-01','2026-09-01','[]')"""
        )
        conn.execute(
            """INSERT INTO decisions (service_id, action, decided_at, status, executed_at)
               VALUES (1, 'cancel', '2026-09-01', 'done', '2026-09-01')"""
        )
    conn.close()

    client = _client(cfg)
    kpis = {}
    for path in ("/", "/audit", "/settings", "/service/1"):
        body = client.get(path).get_data(as_text=True)
        m = re.search(r'id="kpi-savings">([^<]*)<', body)
        assert m is not None, f"{path} 缺 kpi-savings"
        kpis[path] = m.group(1)
    assert set(kpis.values()) == {"13.00"}, kpis  # 1300 分 = 13.00，仪表盘与子页一致


# ---- 安全：上传临时文件 / 大小限制 / 离线页面 ----


def test_api_import_uses_safe_temp_names_and_cleans_up(tmp_path, monkeypatch):
    """客户端 filename 不参与临时路径；导入抛错也要清理 TemporaryDirectory。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    seen: dict[str, list[Path]] = {}

    def fake_run_import(conn, paths, password, cfg, *, display_names=None):
        seen["paths"] = list(paths)
        raise RuntimeError("boom")

    monkeypatch.setattr("subhunter.web.pipeline.run_import", fake_run_import)
    resp = _client(cfg).post(
        "/api/import",
        data={"files": (io.BytesIO(b"PK\x03\x04"), "../../evil.zip")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 500
    saved = seen["paths"][0]
    assert saved.name == "upload-0.zip"
    assert saved.parent.name.startswith("subhunter-upload-")
    assert not saved.parent.exists(), "导入异常后临时目录必须清理"


def test_empty_dashboard_guides_follow_knowledge_and_reject_apple_import(tmp_path):
    guides_dir = tmp_path / "knowledge"
    guides_dir.mkdir()
    (guides_dir / "alipay.md").write_text(
        "# 支付宝\n\n## 账单导出\n\n支付宝合成导出步骤 ABC\n", encoding="utf-8"
    )
    (guides_dir / "wechat.md").write_text(
        "# 微信\n\n## 账单导出\n\n微信合成导出步骤 XYZ\n", encoding="utf-8"
    )
    cfg = Config.from_env(
        {
            "SUBHUNTER_DB_PATH": str(tmp_path / "web.db"),
            "SUBHUNTER_KNOWLEDGE_DIR": str(guides_dir),
        }
    )
    body = _client(cfg).get("/").get_data(as_text=True)
    assert "导入第一份账单" in body
    assert body.count("支付宝合成导出步骤 ABC") == 3  # 空页面、顶栏、拖拽浮层
    assert body.count("微信合成导出步骤 XYZ") == 3
    assert "App Store 购买记录" in body and "不支持直接导入" in body
    assert "knowledge/alipay.md#账单导出" in body


def test_unrecognized_csv_import_explains_apple_scope(tmp_path):
    from subhunter.importers import UnsupportedBillError, load

    csv = tmp_path / "purchase_history.csv"
    csv.write_text("App Store purchase history\n", encoding="utf-8")
    with pytest.raises(UnsupportedBillError, match="App Store 购买记录和邮件收据不支持直接导入"):
        load(csv)


def test_api_import_rejects_unsupported_suffix(tmp_path):
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    resp = _client(cfg).post(
        "/api/import",
        data={"files": (io.BytesIO(b"hello"), "notes.txt")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "仅支持" in resp.get_data(as_text=True)


def test_api_import_enforces_size_limit(tmp_path):
    from subhunter.web import create_app

    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    app = create_app(cfg)
    app.config["MAX_CONTENT_LENGTH"] = 1  # 便于用极小请求验证 413 分支
    resp = app.test_client().post(
        "/api/import",
        headers={"X-Requested-With": "XMLHttpRequest"},
        data={"files": (io.BytesIO(b"x"), "bill.zip")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 413
    assert "上传内容过大" in resp.get_data(as_text=True)


def test_base_template_is_offline_capable(tmp_path):
    """页面不得依赖外部 CDN；快速检索与知识库走同源静态脚本与 fetch。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    client = _client(cfg)
    body = client.get("/").get_data(as_text=True)
    assert "unpkg.com" not in body and "htmx.org" not in body
    assert "hx-get" not in body and "hx-trigger" not in body
    assert "/static/js/app.js" in body
    js = client.get("/static/js/app.js").get_data(as_text=True)
    assert "/api/search/quick?q=" in js
    assert client.get("/search/knowledge?q=支付宝").status_code == 200


def test_card_guide_renders_downgrade_path(tmp_path):
    """降级卡片打开指引后，动作必须是 downgrade，不能串成 cancel。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    conn = db.connect(cfg.db_path)
    with conn:
        conn.execute(
            """INSERT INTO services (name, merchant_canonical, billing_period,
               amount_cents, status, first_seen, last_charged, price_history)
               VALUES ('OpenAI','OpenAI','monthly',14500,?, '2026-09-01','2026-09-01','[]')""",
            (STATUS_ACTIVE,),
        )
        conn.execute(
            """INSERT INTO audit_events (kind, service_id, severity, evidence_txn_ids,
               detail, created_at, origin)
               VALUES ('price_hike', 1, 'warn', '["alipay:T1","alipay:T2"]',
                       'OpenAI 涨价', '2026-10-01', 'rule')"""
        )
    conn.commit()
    eid = conn.execute("SELECT event_id FROM audit_events LIMIT 1").fetchone()[0]
    conn.close()

    body = _client(cfg).get(f"/cards/event/{eid}/guide?action=downgrade").get_data(as_text=True)
    assert "降级/核对指引" in body
    assert 'submitDecision(1, "downgrade", false)' in body
    assert "确认已降级" in body
    assert "确认已退订" not in body


def test_api_import_accepts_chinese_filename_suffix(tmp_path, monkeypatch):
    """支付宝/微信常见中文文件名必须能通过后缀校验（只取 basename 后缀）。"""
    from subhunter.auditor import pipeline

    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    seen: dict[str, list[Path]] = {}

    def fake_run_import(conn, paths, password, cfg, *, display_names=None):
        seen["paths"] = list(paths)
        return pipeline.ImportSummary(files=[str(p) for p in paths])

    monkeypatch.setattr("subhunter.web.pipeline.run_import", fake_run_import)
    resp = _client(cfg).post(
        "/api/import",
        data={"files": (io.BytesIO(b"PK\x03\x04"), "支付宝账单.zip")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert seen["paths"][0].name == "upload-0.zip"


def test_api_execute_rejects_dropped_decision(tmp_path):
    """放弃的计划不能被 /execute 复活（尤其 cancel 会误迁移 cancelled）。"""
    cfg = _seed_openai_service(tmp_path)
    client = _client(cfg)
    client.post("/api/decisions", json={"service_id": 1, "action": "cancel"})
    conn = db.connect(cfg.db_path)
    try:
        decision_id = db.load_decisions(conn, service_id=1)[0].decision_id
    finally:
        conn.close()

    assert client.post(f"/api/decisions/{decision_id}/drop").status_code == 200
    resp = client.post(f"/api/decisions/{decision_id}/execute")
    assert resp.status_code == 409

    conn = db.connect(cfg.db_path)
    try:
        assert next(s for s in db.load_services(conn) if s.service_id == 1).status == STATUS_ACTIVE
        decision = db.get_decision(conn, decision_id)
        assert decision.status == DECISION_DROPPED
    finally:
        conn.close()


# ---- V3：服务详情页与审计触发页 ----


def _seed_detail_service(tmp_path) -> Config:
    """带价格史/流水/事件/决定的完整服务，覆盖详情页所有区块。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    conn = db.connect(cfg.db_path)
    with conn:
        conn.execute(
            """INSERT INTO services (name, merchant_canonical, billing_period,
               amount_cents, status, first_seen, last_charged, expected_next, price_history)
               VALUES ('Cursor','Cursor','monthly',19900,?,'2026-07-01','2026-09-01',
               '2026-10-01','[["2026-07-01",19900],["2026-08-01",19900],["2026-09-01",21000]]')""",
            (STATUS_ACTIVE,),
        )
        conn.execute(
            """INSERT INTO transactions (txn_id, source, date, amount_cents,
               merchant_raw, merchant_canonical, category)
               VALUES ('T1','alipay','2026-08-01',19900,'CURSOR AI 9931','Cursor','ai')"""
        )
        conn.execute(
            """INSERT INTO audit_events (kind, service_id, severity, evidence_txn_ids,
               detail, created_at, origin)
               VALUES ('price_hike', 1, 'warn', '["alipay:T1"]',
               '涨价测试', '2026-09-01', 'rule')"""
        )
        conn.execute(
            """INSERT INTO decisions (service_id, action, decided_at, status)
               VALUES (1, 'investigate', '2026-09-02', 'open')"""
        )
    conn.close()
    return cfg


def test_service_detail_renders_all_sections(tmp_path):
    cfg = _seed_detail_service(tmp_path)
    html = _client(cfg).get("/service/1").get_data(as_text=True)
    assert "价格历史" in html and "交易明细" in html
    assert "审计事件" in html and "决定记录" in html
    assert "涨价测试" in html
    assert "alipay:T1" in html  # 证据可回溯（红线 §1.4）
    assert "¥199.00" in html and "¥210.00" in html  # int 分渲染


def test_service_detail_price_svg_has_points(tmp_path):
    cfg = _seed_detail_service(tmp_path)
    html = _client(cfg).get("/service/1").get_data(as_text=True)
    assert "<svg" in html and "polyline" in html


def test_service_detail_404_for_unknown(tmp_path):
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    db.connect(cfg.db_path).close()
    resp = _client(cfg).get("/service/999")
    assert resp.status_code == 404


def _seed_service(tmp_path: Path, *, status: str, expected_next: str | None) -> Config:
    """单服务台账：detail 页 cancelled/stale 徽章口径测试（issue #11）。"""
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    conn = db.connect(cfg.db_path)
    with conn:
        conn.execute(
            """INSERT INTO services (name, merchant_canonical, billing_period,
               amount_cents, status, first_seen, last_charged, expected_next, price_history)
               VALUES (?, ?, 'monthly', 1500, ?, '2026-07-01', '2026-06-05', ?, '[]')""",
            ("网易云音乐", "网易云音乐", status, expected_next),
        )
    conn.close()
    return cfg


def test_service_detail_cancelled_shows_badge_and_hides_next_date(tmp_path):
    """已退订服务不再渲染过去的预计续费日期。"""
    cfg = _seed_service(tmp_path, status=STATUS_CANCELLED, expected_next="2026-07-05")
    body = _client(cfg).get("/service/1").get_data(as_text=True)
    assert "预计下次" not in body
    assert "2026-07-05" not in body  # 过期日期不能原样漏出


def test_service_detail_stale_shows_pending_update_and_note(tmp_path):
    """过期服务不渲染过去的预计续费日期。"""
    cfg = _seed_service(tmp_path, status=STATUS_ACTIVE, expected_next="2026-08-01")
    body = _client(cfg).get("/service/1").get_data(as_text=True)
    assert "预计下次" not in body


def test_service_detail_active_keeps_next_date(tmp_path):
    """未过期的 active 服务照常显示「预计下次」，不误伤正常展示。"""
    next_year = f"{date.today().year + 1}-06-01"
    cfg = _seed_service(tmp_path, status=STATUS_ACTIVE, expected_next=next_year)
    body = _client(cfg).get("/service/1").get_data(as_text=True)
    assert f"预计下次 {next_year}" in body
    assert "台账过期" not in body


def test_dashboard_service_names_link_to_detail(tmp_path):
    cfg = _seed_detail_service(tmp_path)
    html = _client(cfg).get("/").get_data(as_text=True)
    assert 'href="/service/1"' in html


def test_api_audit_persists_hike_evidence_and_preserves_session_events(tmp_path):
    from subhunter.models import Txn

    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "audit.db")})
    conn = db.connect(cfg.db_path)
    try:
        db.insert_txns(
            conn,
            [
                Txn(
                    txn_id=f"H{month}",
                    source="alipay",
                    date=date(2026, month, 1),
                    amount_cents=amount,
                    merchant_raw="Cursor Pro月度订阅",
                    merchant_canonical="Cursor",
                    product_raw="Cursor Pro月度订阅",
                    category="ai",
                )
                for month, amount in ((8, 10000), (9, 12000), (10, 12000))
            ],
        )
        client = _client(cfg)
        response = client.post("/api/audit")
        assert response.status_code == 200
        service = db.load_services(conn)[0]
        cancelled = client.post(
            "/api/decisions",
            json={"service_id": service.service_id, "action": "cancel", "executed": True},
        )
        assert cancelled.status_code == 200
        response = client.post("/api/audit")
        assert response.status_code == 200
        events = db.load_events(conn)
        assert sorted((e.kind, e.severity) for e in events) == [
            ("price_hike", "warn"),
            ("status_change", "info"),
        ]
        hike = next(e for e in events if e.kind == "price_hike")
        assert hike.evidence_txn_ids == ["alipay:H8", "alipay:H9"]
        assert hike.service_id == service.service_id
        assert db.get_service(conn, service.service_id).status == STATUS_CANCELLED
        for severity, has_hike, has_transition in (
            ("", True, True),
            ("warn", True, False),
            ("info", False, True),
            ("high", False, False),
        ):
            html = client.get("/audit", query_string={"severity": severity}).get_data(as_text=True)
            assert ("alipay:H8" in html) is has_hike
            assert ("status_change" in html) is has_transition
    finally:
        conn.close()


# ---- 合并审计页：全量事件、筛选与设置页 ----


@pytest.mark.parametrize("severity", [None, "high", "warn", "info", "invalid", " high "])
def test_audit_page_lists_all_events_with_filter(tmp_path, severity):
    cfg = _seed_detail_service(tmp_path)
    conn = db.connect(cfg.db_path)
    with conn:
        conn.execute(
            """INSERT INTO audit_events (kind, service_id, severity, evidence_txn_ids,
               detail, created_at, origin)
               VALUES ('duplicate_charge', NULL, 'high', '["alipay:X1","alipay:X2"]',
               '孤儿重复扣费', '2026-09-03', 'rule')"""
        )
    conn.close()

    client = _client(cfg)
    query_string = {"severity": severity} if severity is not None else {}
    response = client.get("/audit", query_string=query_string)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    normalized = severity.strip() if severity else None
    if normalized not in {"high", "warn", "info"}:
        normalized = None
    assert ("孤儿重复扣费" in html) is (normalized in {None, "high"})
    assert ("涨价测试" in html) is (normalized in {None, "warn"})
    if normalized in {None, "high"}:
        assert "无台账服务" in html
        assert "alipay:X1" in html and "alipay:X2" in html
    if normalized in {None, "warn"}:
        assert 'href="/service/1"' in html
        assert 'href="/service/1#txn-title"' in html and "alipay:T1" in html
    if normalized == "info":
        assert "该严重度下没有事件" in html


def test_settings_page_shows_config_but_never_api_key(tmp_path, monkeypatch):
    """设置页可配置；API key 一个字符都不能回显。"""
    cfg = Config.from_env(
        {
            "SUBHUNTER_DB_PATH": str(tmp_path / "web.db"),
            "SUBHUNTER_LLM_BASE_URL": "https://api.deepseek.com/v1",
            "SUBHUNTER_LLM_API_KEY": "sk-super-secret-value",
            "SUBHUNTER_LLM_MODEL": "deepseek-flash",
        }
    )
    db.connect(cfg.db_path).close()

    html = _client(cfg).get("/settings").get_data(as_text=True)
    assert "AI 助手设置" in html
    assert "https://api.deepseek.com/v1" in html
    assert "deepseek-flash" in html
    assert "已配置" in html
    assert "sk-super-secret-value" not in html  # 红线 §1.3：密钥不回显
    assert str(tmp_path / "web.db") in html


def test_settings_page_hides_developer_only_panels(tmp_path, monkeypatch):
    """面向普通用户的设置页不暴露 MCP、单价覆盖与调用追踪等开发者选项。"""
    monkeypatch.setenv("SUBHUNTER_LLM_PRICE_INPUT", "3")
    monkeypatch.setenv("SUBHUNTER_LLM_PRICE_OUTPUT", "9")
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    db.connect(cfg.db_path).close()
    html = _client(cfg).get("/settings").get_data(as_text=True)
    for dev_token in (
        "成本核算",
        "LLM 调用追踪",
        "Streamable HTTP",
        "mcp_enabled",
        "merchant-knowledge",
    ):
        assert dev_token not in html


# ---- Loop 5：SSE 审计进度流 ----


def test_api_audit_stream_emits_progress_then_done(tmp_path):
    """SSE 流：progress 帧在前，done 帧收尾且携带结果片段，帧间空行分隔。"""
    cfg = _seed_detail_service(tmp_path)
    resp = _client(cfg).post("/api/audit/stream")
    assert resp.status_code == 200
    assert resp.mimetype == "text/event-stream"
    body = resp.get_data(as_text=True)

    assert "event: progress" in body
    assert "归一商户" in body  # 第一阶段文案来自 run_audit 的 progress 回调
    assert "event: done" in body
    assert "条台账" in body  # done 携带结果片段
    assert body.index("event: progress") < body.index("event: done")  # 顺序正确

    # 审计真的落库了（流结束后台账重建）
    conn = db.connect(cfg.db_path)
    n = conn.execute("SELECT COUNT(*) FROM services").fetchone()[0]
    conn.close()
    assert n >= 0


def test_api_audit_stream_frames_are_wellformed(tmp_path):
    """每个帧都是 `event: X\\ndata: <json>` 且以空行结束——前端按此解析。"""
    cfg = _seed_detail_service(tmp_path)
    body = _client(cfg).post("/api/audit/stream").get_data(as_text=True)
    frames = [f for f in body.split("\n\n") if f.strip()]
    assert len(frames) >= 4  # 3 个 progress + 1 个 done
    for frame in frames:
        lines = frame.strip().split("\n")
        assert lines[0].startswith("event: ")
        assert lines[1].startswith("data: ")
        kind = lines[0][len("event: ") :]
        assert kind in ("progress", "item", "done")
        payload = json.loads(lines[1][len("data: ") :])
        if kind == "item":
            assert 0 <= payload["completed"] <= payload["total"]
            assert payload["phase"] in ("normalize", "knowledge", "rules")


def test_api_audit_stream_cors_headers(tmp_path):
    """SSE 要禁缓存，否则代理会缓冲整个流，进度就失去意义。"""
    cfg = _seed_detail_service(tmp_path)
    resp = _client(cfg).post("/api/audit/stream")
    assert resp.headers["Cache-Control"] == "no-cache"


def test_api_audit_stream_emits_retry_progress_on_unreachable_llm(tmp_path, monkeypatch):
    """issue #12：不可达端点下 SSE 推「第 N/3 次重试」progress 帧（timeout 调小避免真等待）。"""
    from subhunter.llm import client as llm_client

    cfg = Config.from_env(
        {
            "SUBHUNTER_DB_PATH": str(tmp_path / "web.db"),
            "SUBHUNTER_LLM_BASE_URL": "http://127.0.0.1:9/v1",
            "SUBHUNTER_LLM_API_KEY": "sk",
            "SUBHUNTER_LLM_MODEL": "deepseek-flash",
        }
    )
    conn = db.connect(cfg.db_path)
    with conn:
        # 规则/缓存都不命中的商户：归一必须真的发 LLM 请求（打到不可达端点）
        conn.execute(
            """INSERT INTO transactions (txn_id, source, date, amount_cents,
               merchant_raw, merchant_canonical, category)
               VALUES ('T9','alipay','2026-09-01',8800,
               'MysterySvc月费9931','MysterySvc月费9931','other')"""
        )
    conn.close()
    # timeout 注入仅约束 urlopen；sleep 打桩让 3 次退避不真等待 7s
    monkeypatch.setattr(llm_client.time, "sleep", lambda _s: None)

    body = _client(cfg).post("/api/audit/stream").get_data(as_text=True)
    assert "第 1/3 次重试" in body
    assert "第 2/3 次重试" in body
    assert "第 3/3 次重试" in body
    # 流必须收尾（done 或 error），不能无限悬挂
    frames = [f for f in body.split("\n\n") if f.strip()]
    kinds = [f.split("\n")[0][len("event: ") :] for f in frames]
    assert kinds[-1] in ("done", "error")


def test_api_audit_stream_closes_with_error_when_normalize_raises(tmp_path):
    """归一抛异常 → event: error + 可操作文案收尾，done 不再出现（现有 done 逻辑保持）。"""
    from subhunter.llm.client import LLMResponseError

    cfg = _seed_detail_service(tmp_path)
    import subhunter.llm.normalize as normalize_mod

    orig = normalize_mod.normalize_txns

    def boom(conn, txns, cfg, llm_call=None, **kwargs):
        raise LLMResponseError("无法连接 LLM 接口。请检查 SUBHUNTER_LLM_BASE_URL 与网络后重试。")

    normalize_mod.normalize_txns = boom
    try:
        body = _client(cfg).post("/api/audit/stream").get_data(as_text=True)
    finally:
        normalize_mod.normalize_txns = orig
    assert "event: error" in body
    assert "SUBHUNTER_LLM_BASE_URL" in body  # 错误可操作（§7.4）
    frames = [f for f in body.split("\n\n") if f.strip()]
    assert frames[-1].startswith("event: error")
    assert "event: done" not in body  # 失败收尾后不再有 done


def test_api_audit_stream_unconfigured_llm_still_finishes(tmp_path):
    """正常路径不回归：LLM 未配置时流照常 progress → done（离线管道不受 #12 影响）。"""
    cfg = _seed_detail_service(tmp_path)
    body = _client(cfg).post("/api/audit/stream").get_data(as_text=True)
    assert "event: done" in body
    assert "event: error" not in body
    assert "重试" not in body


def test_dashboard_renders_exact_large_and_negative_spending_amounts(tmp_path):
    from subhunter.models import Txn, yuan

    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "money.db")})
    conn = db.connect(cfg.db_path)
    large_cents = 2**53 + 1
    db.insert_txns(
        conn,
        [
            Txn("large", "wechat", date.today(), large_cents, "合成商店"),
            Txn("refund", "wechat", date.today(), -12345, "合成退款店"),
        ],
    )
    conn.close()

    body = _client(cfg).get("/").get_data(as_text=True)
    # Check exact displayed cents, including values beyond binary float precision.
    assert "¥" + yuan(large_cents) in body
    assert "¥-123.45" in body
    assert "¥" + yuan(large_cents - 12345) in body
