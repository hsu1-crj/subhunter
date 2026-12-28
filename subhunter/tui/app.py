"""Textual TUI 仪表盘（AGENTS.md §2：Textual TUI，单进程 subhunter 命令）。

数据一律现读 SQLite（报告只读 audit_events/services/decisions）；
`r` 显式重跑 audit（可能调用 LLM），其余操作都是本地读写。
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import date

from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, DataTable, Footer, Header, Input, Select, Static

from .. import db, knowledge, report, spending
from ..auditor import audit, session
from ..auditor.pipeline import expand_paths, missing_paths, run_import
from ..config import Config
from ..ledger import is_stale
from ..models import (
    ACTION_CANCEL,
    KIND_LABELS,
    SEV_HIGH,
    SEV_WARN,
    SOURCE_ALIPAY,
    SOURCE_WECHAT,
    Service,
)
from ..skills import interrogate, unsub_guide
from . import strings


def sparkline(values: list[int]) -> str:
    """金额序列 → unicode sparkline（单一实现见 report.sparkline）。"""
    return report.sparkline(values)


class DecideScreen(ModalScreen[None]):
    BINDINGS = [("escape", "dismiss", "取消")]

    def __init__(self, service: Service) -> None:
        super().__init__()
        self.service = service

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(strings.DECIDE_TITLE.format(name=self.service.name))
            yield Static(strings.DECIDE_HINT, classes="hint")
            # Textual id 只允许字母/数字/下划线/连字符：用下划线分隔
            for label, action, executed in strings.DECIDE_BUTTONS:
                yield Button(label, id=f"decide_{action}_{int(executed)}")
            yield Button(strings.DECIDE_CANCEL, id="decide_cancel_btn")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "decide_cancel_btn":
            # 取消：只关窗，不落库（不参与 decide_<action>_<executed> 解析）
            self.dismiss()
            return
        _, action, executed = (event.button.id or "").split("_")
        try:
            dec = session.decide(
                self.app.conn, self.service.service_id, action, executed=bool(int(executed))
            )
        except ValueError as exc:
            self.app.notify(strings.DECIDE_FAILED_FMT.format(err=exc), severity="error")
            self.dismiss()
            return
        self.app.notify(
            strings.DECIDED_FMT.format(id=dec.decision_id, action=dec.action, status=dec.status)
        )
        self.app.reload()
        self.dismiss()
        if dec.action == ACTION_CANCEL:
            # P1-6：决定退订后自动展示对应平台指引（知识库检索，引用可回溯）
            body = unsub_guide.guide_text(self.app.conn, self.app.cfg, self.service)
            self.app.push_screen(
                TextScreen(strings.GUIDE_TITLE.format(name=self.service.name), body)
            )


class InterrogateScreen(ModalScreen[None]):
    BINDINGS = [("escape", "dismiss", "取消")]

    def __init__(self) -> None:
        super().__init__()
        self.targets = interrogate.find_targets(self.app.conn)
        self.index = 0
        self.answered = 0

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(id="question")
            with Vertical(id="answers"):
                yield Button("在用", id="ans_keep")
                yield Button("没用", id="ans_cancel")
                yield Button("不确定", id="ans_investigate")
            yield Button(strings.INTERROGATE_CANCEL, id="interrogate_cancel")

    def on_mount(self) -> None:
        if not self.targets:
            self.query_one("#question", Static).update(strings.INTERROGATE_EMPTY)
            self.query_one("#answers").display = False
            return
        self._show_question()

    def _show_question(self) -> None:
        target = self.targets[self.index]
        prompt = interrogate.question_for(self.app.cfg, target)
        text = "\n".join(
            [
                strings.INTERROGATE_PROGRESS.format(
                    idx=self.index + 1, total=len(self.targets), name=target.service.name
                ),
                prompt.question,
                strings.INTERROGATE_REASON.format(reason=target.reason),
            ]
        )
        self.query_one("#question", Static).update(text)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "interrogate_cancel":
            # 取消：终止整个质询流程（剩余题目全部跳过，不落库）
            self.app.notify(strings.INTERROGATE_SKIPPED)
            self.dismiss()
            return
        answer = (event.button.id or "").partition("_")[2]
        target = self.targets[self.index]
        try:
            dec = session.record_interrogation(self.app.conn, target.service.service_id, answer)
        except ValueError as exc:
            # 已有待办决定等落库拒绝：提示后跳过该题继续（不中断整个质询）
            self.app.notify(strings.INTERROGATE_FAILED_FMT.format(err=exc), severity="error")
            self.index += 1
            if self.index >= len(self.targets):
                self.dismiss()
            else:
                self._show_question()
            return
        self.answered += 1
        self.app.notify(strings.INTERROGATE_ANSWERED_FMT.format(action=dec.action))
        self.index += 1
        if self.index >= len(self.targets):
            self.app.notify(strings.INTERROGATE_DONE.format(n=self.answered))
            self.app.reload()
            self.dismiss()
        else:
            self._show_question()


class ImportScreen(ModalScreen[None]):
    """首启导入向导（AGENTS.md §7.1）：选来源 → 看导出指引 → 输路径/密码 → 导入 + 审计。

    指引复用 knowledge/ 既有段落（不另写文案、不做 deep link）；导入是本地文件解析，
    与 CLI 的 `subhunter import` 走同一个 run_import（幂等由 (source, txn_id) 保证）。
    """

    BINDINGS = [("escape", "dismiss", "取消")]

    # 来源 → 知识库里「账单导出」一节（三步指引的来源）
    _GUIDE_FILES = {SOURCE_ALIPAY: "alipay.md", SOURCE_WECHAT: "wechat.md"}
    _GUIDE_SECTION = "账单导出"

    def __init__(self) -> None:
        super().__init__()
        self.busy = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog wide"):
            yield Static(strings.IMPORT_TITLE, classes="hint")
            yield Static(strings.IMPORT_STEP_SOURCE)
            yield Select(
                [
                    (strings.IMPORT_SOURCE_LABELS[SOURCE_ALIPAY], SOURCE_ALIPAY),
                    (strings.IMPORT_SOURCE_LABELS[SOURCE_WECHAT], SOURCE_WECHAT),
                ],
                value=SOURCE_ALIPAY,
                allow_blank=False,
                id="import-source",
            )
            yield Static(strings.IMPORT_STEP_GUIDE, classes="hint")
            yield Static(id="import-guide", classes="scroll")
            yield Static(strings.IMPORT_STEP_FILE)
            yield Input(placeholder=strings.IMPORT_PATH_PLACEHOLDER, id="import-path")
            yield Input(
                placeholder=strings.IMPORT_PASSWORD_PLACEHOLDER,
                password=True,
                id="import-password",
            )
            yield Static(id="import-status", classes="hint")
            yield Button(strings.IMPORT_SUBMIT, id="import-submit")
            yield Button(strings.IMPORT_CANCEL, id="close")

    def on_mount(self) -> None:
        self._show_guide(SOURCE_ALIPAY)

    def on_select_changed(self, event: Select.Changed) -> None:
        self._show_guide(str(event.value))

    def _show_guide(self, source: str) -> None:
        file_name = self._GUIDE_FILES.get(source)
        body = (
            knowledge.section_body(self.app.cfg.knowledge_dir, file_name, self._GUIDE_SECTION)
            if file_name
            else None
        )
        self.query_one("#import-guide", Static).update(body or strings.IMPORT_GUIDE_FALLBACK)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss()
            return
        if self.busy:
            return
        status = self.query_one("#import-status", Static)
        raw = self.query_one("#import-path", Input).value.strip()
        password = self.query_one("#import-password", Input).value or None
        if not raw:
            status.update(strings.IMPORT_EMPTY_PATH)
            return
        if missing_paths([raw]):
            status.update(strings.IMPORT_NOT_FOUND_FMT.format(path=raw))
            return
        paths = expand_paths([raw])
        if not paths:
            # 目录存在但没有账单文件：与「不存在」区分开，提示才可操作
            status.update(strings.IMPORT_NO_BILLS_FMT.format(path=raw))
            return

        self.busy = True
        status.update(strings.IMPORT_RUNNING)
        await asyncio.sleep(0)  # 让进度文案先渲染再做同步 I/O（导入 <5s）
        try:
            summary = run_import(self.app.conn, paths, password, self.app.cfg)
            if summary.errors:
                # 关窗后内联文案就消失了：错误必须以通知形式留在仪表盘上（§7.4）
                self.app.notify(
                    "；".join(strings.IMPORT_FAILED_FMT.format(err=e) for e in summary.errors),
                    severity="error",
                    timeout=15,
                )
                return
            for warning in summary.warnings:
                self.app.notify(warning, timeout=15)
            if summary.inserted == 0 and summary.corrected == 0:
                self.app.notify(strings.IMPORT_NO_NEW)
            else:
                result = self.app.run_audit()
                self.app.notify(
                    strings.IMPORT_DONE_FMT.format(
                        inserted=summary.inserted,
                        skipped=summary.skipped,
                        events=len(result.events) if result is not None else 0,
                    )
                )
        except Exception as exc:  # 可操作报错而非崩溃（AGENTS.md §7.4）
            self.app.notify(strings.IMPORT_FAILED_FMT.format(err=exc), severity="error", timeout=15)
        finally:
            self.busy = False
            self.app.reload()
            self.dismiss()


class TextScreen(ModalScreen[None]):
    """只读文本对话框（退订指引 / 今日提醒）。"""

    BINDINGS = [("escape", "dismiss", "取消")]

    def __init__(self, title: str, body: str) -> None:
        super().__init__()
        self.title_text = title
        self.body = body

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog wide"):
            yield Static(self.title_text, classes="hint")
            yield Static(self.body, classes="scroll")
            yield Button(strings.GUIDE_CLOSE, id="close")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss()


class ActionsScreen(Screen[None]):
    """行动清单：由规则事件 + 决定合成（actions.build_action_items）。"""

    BINDINGS = [("escape", "app.pop_screen", "返回")]

    def __init__(self) -> None:
        super().__init__()
        self.items = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(strings.ACTIONS_TITLE, classes="section")
        yield DataTable(id="actions")
        yield Static(strings.ACTIONS_HINT, classes="hint")
        yield Footer()

    def on_mount(self) -> None:
        self.items = self.app.action_items()
        table = self.query_one("#actions", DataTable)
        table.add_columns(
            strings.COL_ID,
            strings.COL_SERVICE,
            strings.COL_SEVERITY,
            strings.COL_ACTION,
            strings.COL_REASON,
            strings.COL_DUE,
        )
        for it in self.items:
            if it.service_id is not None:
                sid_text = f"#{it.service_id}"
            elif it.event_id is not None:
                sid_text = f"事件#{it.event_id}"
            else:
                sid_text = "—"
            table.add_row(
                sid_text,
                it.service_name,
                strings.SEVERITY_LABELS.get(it.severity, it.severity),
                it.action_label,
                it.reason,
                str(it.due or ""),
            )
        if not self.items:
            message = self.query_one("#actions", DataTable)
            message.styles.height = 3

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        it = self.items[event.cursor_row]
        if it.service_id is None:
            # 孤儿事件挂不上服务：引导用 CLI 按证据关闭（不可 decide/guide）
            self.app.notify(
                strings.ORPHAN_ITEM_HINT.format(id=it.event_id if it.event_id is not None else "—")
            )
            return
        svc = db.get_service(self.app.conn, it.service_id)
        if svc is not None:
            self.app.push_screen(DecideScreen(svc))


class DashboardScreen(Screen[None]):
    """主仪表盘：KPI + 台账 + 审计发现。"""

    def __init__(self) -> None:
        super().__init__()
        self._service_ids: list[int | None] = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="kpi", classes="kpi")
        yield Static(strings.SERVICES_TITLE, classes="section")
        yield DataTable(id="services")
        yield Static(strings.EVENTS_TITLE, classes="section")
        yield DataTable(id="events")
        yield Static(strings.KPI_HINT, classes="hint")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#services", DataTable)
        table.cursor_type = "row"
        table.add_columns(
            strings.COL_ID,
            strings.COL_SERVICE,
            strings.COL_STATUS,
            strings.COL_PERIOD,
            strings.COL_AMOUNT,
            strings.COL_NEXT,
            strings.COL_TREND,
        )
        events = self.query_one("#events", DataTable)
        events.add_columns(
            strings.COL_SEVERITY, strings.COL_KIND, strings.COL_DETAIL, strings.COL_EVIDENCE
        )
        self.refresh_view()

    def on_screen_resume(self) -> None:
        self.refresh_view()

    def refresh_view(self) -> None:
        services = self.app.services
        events = self.app.events
        self.query_one("#kpi", Static).update(self.app.kpi_text())
        table = self.query_one("#services", DataTable)
        table.clear()
        self._service_ids = []
        for svc in services:
            self._service_ids.append(svc.service_id)
            prices = [amount for _, amount in svc.price_history]
            status = strings.STATUS_LABELS.get(svc.status, svc.status)
            if is_stale(svc, date.today()):
                status = f"{status} {strings.STATUS_STALE}"
            table.add_row(
                f"#{svc.service_id}",
                svc.name,
                status,
                strings.PERIOD_LABELS.get(svc.billing_period, svc.billing_period),
                f"{report.yuan(svc.amount_cents)}",
                str(svc.expected_next or ""),
                sparkline(prices),
            )
        if not services:
            table.add_row("—", strings.EMPTY_SERVICES, "", "", "", "", "")
        ev_table = self.query_one("#events", DataTable)
        ev_table.clear()
        for e in events:
            evidence = ", ".join(e.evidence_txn_ids[:2])
            if len(e.evidence_txn_ids) > 2:
                evidence += "…"
            ev_table.add_row(
                strings.SEVERITY_LABELS.get(e.severity, e.severity),
                KIND_LABELS.get(e.kind, e.kind),
                e.detail or e.kind,
                evidence,
            )
        if not events:
            ev_table.add_row("—", strings.EMPTY_EVENTS, "", "")

    def _selected_service(self) -> Service | None:
        table = self.query_one("#services", DataTable)
        if not self._service_ids or table.cursor_row >= len(self._service_ids):
            return None
        sid = self._service_ids[table.cursor_row]
        return db.get_service(self.app.conn, sid) if sid is not None else None

    def action_decide(self) -> None:
        svc = self._selected_service()
        if svc is None:
            self.app.notify(strings.NO_SELECTION)
            return
        self.app.push_screen(DecideScreen(svc))

    def action_guide(self) -> None:
        svc = self._selected_service()
        if svc is None:
            self.app.notify(strings.NO_SELECTION)
            return
        body = unsub_guide.guide_text(self.app.conn, self.app.cfg, svc)
        self.app.push_screen(TextScreen(strings.GUIDE_TITLE.format(name=svc.name), body))

    def action_today(self) -> None:
        body = report.render_today(self.app.conn, date.today())
        self.app.push_screen(TextScreen(strings.TODAY_TITLE, body))

    BINDINGS = [
        ("d", "decide", "记录决定"),
        ("g", "guide", "退订指引"),
        ("t", "today", "今日提醒"),
    ]


class SubhunterApp(App[None]):
    """单进程 TUI；conn 生命周期由 App 管理。"""

    TITLE = strings.APP_TITLE
    SUB_TITLE = strings.APP_SUBTITLE
    CSS = """
    Screen { layout: vertical; }
    .kpi { padding: 1 1 0 1; text-style: bold; }
    .section { padding: 1 1 0 1; text-style: bold; }
    .hint { padding: 0 1; color: $text-muted; }
    .dialog { padding: 1 2; width: 60; height: auto; border: round $primary; }
    .dialog.wide { width: 90; }
    .scroll { max-height: 30; overflow-y: auto; padding: 1 0; }
    DataTable { height: 1fr; }
    """

    BINDINGS = [
        ("q", "quit", "退出"),
        ("r", "refresh_audit", "重跑审计"),
        ("p", "report", "审计报告"),
        ("i", "interrogate", "质询"),
        ("a", "actions_list", "行动清单"),
    ]

    def __init__(self, cfg: Config) -> None:
        super().__init__()
        self.cfg = cfg
        self.conn: sqlite3.Connection = db.connect(cfg.db_path)
        self.services: list[Service] = []
        self.events: list = []
        self.decisions: list = []
        self.reload()

    def on_mount(self) -> None:
        self.push_screen(DashboardScreen())

    def on_unmount(self) -> None:
        self.conn.close()

    # ---- 数据 ----

    def reload(self) -> None:
        self.services = db.load_services(self.conn)
        self.events = db.load_events(self.conn)
        self.decisions = db.load_decisions(self.conn)

    def kpi_text(self) -> str:
        from ..models import ACTION_CANCEL, DECISION_DONE

        active_cents = sum(spending.monthly_cents(s) for s in self.services if s.status == "active")
        done_cancel = {
            d.service_id
            for d in self.decisions
            if d.action == ACTION_CANCEL and d.status == DECISION_DONE
        }
        saved = sum(spending.monthly_cents(s) for s in self.services if s.service_id in done_cancel)
        alerts = sum(1 for e in self.events if e.severity in (SEV_HIGH, SEV_WARN))
        return strings.KPI_FMT.format(
            monthly=report.yuan(active_cents), saved=report.yuan(saved), alerts=alerts
        )

    def action_items(self):
        from .. import actions

        return actions.build_action_items(self.conn, self.cfg.knowledge_dir)

    # ---- 动作 ----

    def run_audit(self):
        """跑一次 audit 并刷新界面；失败返回 None（错误已弹通知，不抛给用户）。"""
        try:
            result = audit.run_audit(self.conn, self.cfg)
        except Exception as exc:  # 可操作报错而非崩溃（AGENTS.md §7.4）
            self.notify(strings.AUDIT_FAILED_FMT.format(err=exc), severity="error")
            return None
        self.reload()
        screen = self.screen
        if isinstance(screen, DashboardScreen):
            screen.refresh_view()
        return result

    def action_refresh_audit(self) -> None:
        result = self.run_audit()
        if result is not None:
            self.notify(strings.AUDIT_DONE.format(n=len(result.events)))

    def action_report(self) -> None:
        """只读审计报告（不重跑 audit；末尾含近 6 月总支出 sparkline）。"""
        body = report.render_audit_from_db(self.conn, today=date.today())
        self.push_screen(TextScreen(strings.REPORT_TITLE, body))

    def action_interrogate(self) -> None:
        # 空台账（首启）时 i 即导入向导：否则 TUI 里没有任何导入入口（AGENTS.md §7.1）
        self.push_screen(ImportScreen() if not self.services else InterrogateScreen())

    def action_actions_list(self) -> None:
        self.push_screen(ActionsScreen())


def run(cfg: Config) -> None:
    """TUI 入口（cli 懒加载；textual 只在该路径 import）。"""
    SubhunterApp(cfg).run()
