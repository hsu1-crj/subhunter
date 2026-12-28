"""TUI 冒烟测试：textual pilot 驱动真实 App（合成数据，无 LLM）。"""

from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path

from textual.widgets import DataTable

from subhunter import db
from subhunter.auditor import audit
from subhunter.config import Config
from subhunter.models import Txn
from subhunter.tui.app import ActionsScreen, SubhunterApp, sparkline

TODAY = date(2026, 10, 19)
KNOWN = Path(__file__).resolve().parent.parent / "knowledge"


def _cfg(tmp_path: Path) -> Config:
    return Config(
        db_path=tmp_path / "t.db",
        llm_base_url=None,
        llm_api_key=None,
        llm_model=None,
        llm_model_cheap=None,
        knowledge_dir=KNOWN,
    )


def _txn(tid: int, day: date, amount: int, merchant: str) -> Txn:
    return Txn(
        txn_id=f"T{tid}",
        source="alipay",
        date=day,
        amount_cents=amount,
        merchant_raw=merchant,
        merchant_canonical=merchant,
        memo_masked=f"{merchant}基础版月度订阅",
    )


def _seed(tmp_path: Path) -> Config:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg.db_path)
    db.insert_txns(
        conn,
        [
            _txn(1, date(2026, 7, 1), 1500, "IdleSvc"),
            _txn(2, date(2026, 8, 1), 1500, "IdleSvc"),
            _txn(3, date(2026, 9, 1), 1500, "IdleSvc"),
        ],
    )
    audit.run_audit(conn, cfg, TODAY, normalize_fn=lambda c, t, cfg, **kw: t)
    conn.close()
    return cfg


def test_sparkline():
    assert sparkline([]) == ""
    assert sparkline([5, 5, 5]) == "▁▁▁"
    out = sparkline([100, 200, 400])
    assert len(out) == 3 and out[-1] == "█"


def test_dashboard_renders_and_navigates(tmp_path):
    cfg = _seed(tmp_path)
    app = SubhunterApp(cfg)

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            table = app.screen.query_one("#services", DataTable)
            assert table.row_count == 1
            events = app.screen.query_one("#events", DataTable)
            assert events.row_count >= 1  # idle_suspect 事件
            kpi = app.screen.query_one("#kpi").render()
            assert "潜在月支出" in str(kpi) and "元" in str(kpi)

            await pilot.press("a")
            await pilot.pause()
            assert isinstance(app.screen, ActionsScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, ActionsScreen)

            await pilot.press("q")

    asyncio.run(scenario())


# ---- P1-2：首启导入向导（空台账时 i → 导入 → 直接审计）----


def _fixture_zip(tmp_path: Path) -> Path:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
    try:
        from make_fixtures import make_all
    finally:
        sys.path.pop(0)
    bills = tmp_path / "bills"
    bills.mkdir()
    make_all(bills)
    return sorted(bills.glob("*alipay*.zip"))[0]


def test_empty_dashboard_i_opens_import_wizard(tmp_path):
    from subhunter.tui.app import ImportScreen

    app = SubhunterApp(_cfg(tmp_path))  # 空库：首启

    async def scenario() -> None:
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            assert app.services == []
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, ImportScreen)
            # 默认支付宝指引复用 knowledge/alipay.md 的导出段
            guide = str(app.screen.query_one("#import-guide").render())
            assert "开具记录" in guide and "zip" in guide
            # 切到微信 → 指引换成 wechat.md 的段落
            app.screen.query_one("#import-source").value = "wechat"
            await pilot.pause()
            guide = str(app.screen.query_one("#import-guide").render())
            assert "xlsx" in guide or "CSV" in guide
            await pilot.press("q")

    asyncio.run(scenario())


def test_wizard_import_runs_audit_and_fills_dashboard(tmp_path):
    from subhunter.tui.app import ImportScreen

    bill = _fixture_zip(tmp_path)
    app = SubhunterApp(_cfg(tmp_path))

    async def scenario() -> None:
        async with app.run_test(size=(160, 60)) as pilot:
            await pilot.pause()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, ImportScreen)
            app.screen.query_one("#import-path").value = str(bill)
            app.screen.query_one("#import-password").value = "999999"
            await pilot.click("#import-submit")
            for _ in range(20):
                await pilot.pause()
            assert app.screen.query_one("#services", DataTable).row_count >= 1
            assert app.services and app.events  # 导入后同一流程直接出审计结果
            await pilot.press("q")

    asyncio.run(scenario())


def test_wizard_bad_path_reports_inline(tmp_path):
    from subhunter.tui.app import ImportScreen

    app = SubhunterApp(_cfg(tmp_path))

    async def scenario() -> None:
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, ImportScreen)
            app.screen.query_one("#import-path").value = str(tmp_path / "nope.zip")
            await pilot.click("#import-submit")
            await pilot.pause()
            status = str(app.screen.query_one("#import-status").render())
            assert "文件不存在" in status  # 可操作提示，不崩溃、不关窗
            assert isinstance(app.screen, ImportScreen)
            await pilot.press("q")

    asyncio.run(scenario())


# ---- 回归：Textual id 不得含 ':'（Decide/Interrogate 曾一挂载就 BadIdentifier）----


def test_decide_and_interrogate_screens_mount(tmp_path):
    from subhunter.tui.app import DecideScreen, InterrogateScreen

    cfg = _seed(tmp_path)
    app = SubhunterApp(cfg)

    async def scenario() -> None:
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            svc = app.services[0]
            app.push_screen(DecideScreen(svc))
            await pilot.pause()
            assert isinstance(app.screen, DecideScreen)
            await pilot.click("#decide_cancel_1")  # 退订（已执行）
            await pilot.pause()
            assert app.decisions and app.decisions[-1].action == "cancel"

            app.push_screen(InterrogateScreen())
            await pilot.pause()
            assert isinstance(app.screen, InterrogateScreen)
            if app.screen.targets:
                await pilot.click("#ans_keep")
                await pilot.pause()
            await pilot.press("q")

    asyncio.run(scenario())


def test_wizard_reports_import_error_as_notification(tmp_path):
    """失败必须留在仪表盘上（关窗后内联文案会消失）：如 zip 密码错。"""
    from subhunter.tui.app import ImportScreen

    bill = _fixture_zip(tmp_path)
    app = SubhunterApp(_cfg(tmp_path))
    notifications: list[tuple[str, str]] = []

    async def scenario() -> None:
        original = app.notify

        def spy(message, **kwargs):
            notifications.append((str(message), str(kwargs.get("severity", ""))))
            return original(message, **kwargs)

        app.notify = spy
        async with app.run_test(size=(160, 60)) as pilot:
            await pilot.pause()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, ImportScreen)
            app.screen.query_one("#import-path").value = str(bill)
            app.screen.query_one("#import-password").value = "wrong-password"
            await pilot.click("#import-submit")
            for _ in range(20):
                await pilot.pause()
            await pilot.press("q")

    asyncio.run(scenario())
    errors = [msg for msg, sev in notifications if sev == "error"]
    assert errors and "导入失败" in errors[0]
    assert any("密码" in msg or "password" in msg.lower() for msg in errors)


def test_wizard_directory_without_bills_reports_distinctly(tmp_path):
    from subhunter.tui.app import ImportScreen

    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "note.pdf").write_text("x", encoding="utf-8")
    app = SubhunterApp(_cfg(tmp_path))

    async def scenario() -> None:
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, ImportScreen)
            app.screen.query_one("#import-path").value = str(empty)
            await pilot.click("#import-submit")
            await pilot.pause()
            status = str(app.screen.query_one("#import-status").render())
            assert "没有可导入的账单" in status and "文件不存在" not in status
            await pilot.press("q")

    asyncio.run(scenario())


# ---- P1-6：决定退订后自动弹出平台指引 ----


def test_decide_cancel_auto_shows_guide(tmp_path):
    """d → 退订（已执行）→ 决定落库 + 自动弹出可回溯退订指引。"""
    from subhunter.tui.app import DecideScreen, TextScreen

    cfg = _seed(tmp_path)
    app = SubhunterApp(cfg)

    async def scenario() -> None:
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            await pilot.press("d")
            await pilot.pause()
            assert isinstance(app.screen, DecideScreen)
            await pilot.click("#decide_cancel_1")  # 退订（已执行）
            await pilot.pause()
            assert isinstance(app.screen, TextScreen)
            assert "退订指引：IdleSvc" in app.screen.title_text
            assert "knowledge/" in app.screen.body  # 引用可回溯（非编造）
            await pilot.press("q")

    asyncio.run(scenario())

    conn = db.connect(cfg.db_path)
    try:
        dec = db.load_decisions(conn)
        assert len(dec) == 1 and dec[0].action == "cancel" and dec[0].status != "open"
    finally:
        conn.close()


# ---- P2-7：TUI 审计报告入口（末尾含总支出 sparkline）----


def test_report_key_shows_audit_report_with_spend_trend(tmp_path):
    from subhunter.tui.app import TextScreen

    cfg = _seed(tmp_path)
    app = SubhunterApp(cfg)

    async def scenario() -> None:
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            assert isinstance(app.screen, TextScreen)
            assert app.screen.title_text == "审计报告"
            assert "疑似闲置" in app.screen.body  # 规则事件可读回
            assert "近 6 月总支出趋势" in app.screen.body
            assert "▁" in app.screen.body
            await pilot.press("q")

    asyncio.run(scenario())


# ---- Issue 7：Modal 弹窗 Esc 可关；决定/质询对话框有「取消」入口且不落库 ----


def test_every_modal_escape_returns_to_dashboard(tmp_path):
    """p/d/i 打开的弹窗按 Esc 一律回 DashboardScreen，且 Esc 不落库。"""
    from subhunter.tui.app import DashboardScreen, DecideScreen, InterrogateScreen, TextScreen

    cfg = _seed(tmp_path)
    app = SubhunterApp(cfg)

    async def scenario() -> None:
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            cases = [
                ("t", TextScreen),
                ("p", TextScreen),
                ("d", DecideScreen),
                ("i", InterrogateScreen),
            ]
            for key, modal in cases:
                await pilot.press(key)
                await pilot.pause()
                assert isinstance(app.screen, modal)
                await pilot.press("escape")
                await pilot.pause()
                assert isinstance(app.screen, DashboardScreen)
            assert app.decisions == []  # Esc 关闭决定/质询均不落库

    asyncio.run(scenario())


def test_import_wizard_escape_returns_to_dashboard(tmp_path):
    from subhunter.tui.app import DashboardScreen, ImportScreen

    app = SubhunterApp(_cfg(tmp_path))  # 空台账：i 打开首启导入向导

    async def scenario() -> None:
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, ImportScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)

    asyncio.run(scenario())


def test_decide_cancel_button_dismisses_without_decision(tmp_path):
    """点「取消」只关窗：不产生 decisions 行、服务状态不变。"""
    from subhunter.tui.app import DashboardScreen, DecideScreen

    cfg = _seed(tmp_path)
    app = SubhunterApp(cfg)

    async def scenario() -> None:
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            await pilot.press("d")
            await pilot.pause()
            assert isinstance(app.screen, DecideScreen)
            await pilot.click("#decide_cancel_btn")
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)

    asyncio.run(scenario())

    conn = db.connect(cfg.db_path)
    try:
        assert db.load_decisions(conn) == []
        assert all(s.status == "active" for s in db.load_services(conn))
    finally:
        conn.close()


def test_interrogate_cancel_skips_remaining_without_decisions(tmp_path):
    """质询点「取消」终止整个流程：剩余题目全跳过，不落任何决定。"""
    from subhunter.tui.app import DashboardScreen, InterrogateScreen

    cfg = _seed(tmp_path)
    app = SubhunterApp(cfg)

    async def scenario() -> None:
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, InterrogateScreen)
            assert app.screen.targets  # 有待质询目标，才能证明「跳过剩余」
            await pilot.click("#interrogate_cancel")
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)

    asyncio.run(scenario())

    conn = db.connect(cfg.db_path)
    try:
        assert db.load_decisions(conn) == []
    finally:
        conn.close()
