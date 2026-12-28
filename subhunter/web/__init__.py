"""Web UI 模块化 Blueprint 包（Flask + 原生 CSS/JS + 纯 SVG，零构建，AGENTS.md §2）。

严格保持 `from subhunter.web import create_app, run` 与全部路由及辅助函数向后兼容。
"""

from __future__ import annotations

import secrets
import sqlite3
import sys
import threading
from datetime import date
from pathlib import Path

from flask import Flask, g, jsonify, request

from .. import db, knowledge, skills, spending_rules
from ..auditor import audit, pipeline
from ..config import Config
from ..models import BUDGET_SCOPE_TOTAL, yuan
from ..spending import summarize_all_spending
from .agent import create_agent_blueprint
from .dashboard import dashboard_bp
from .helpers import (
    AGENT_MAX_CONVERSATIONS,
    AGENT_MAX_MESSAGE_CHARS,
    CATEGORY_COLOR_VARS,
    MAX_UPLOAD_BYTES,
    _AgentConversation,
    _as_bool,
    _audit_result_html,
    _AuditBusy,
    _bps_pct,
    _get_active_services,
    _get_upcoming_renewals,
    _has_open_decision,
    _kpi_html,
    _local_settings_request,
    _open_decisions,
    _open_decisions_html,
    _reload_llm_config,
    _render_donut_svg,
    _render_trend_svg,
    _savings_cents,
    _service_txns,
    _subscription_ledger_context,
    _subscription_ledger_html,
    cost_yuan,
)
from .legacy import create_legacy_blueprint
from .settings import settings_bp
from .transactions import transactions_bp

__all__ = [
    "AGENT_MAX_CONVERSATIONS",
    "AGENT_MAX_MESSAGE_CHARS",
    "CATEGORY_COLOR_VARS",
    "MAX_UPLOAD_BYTES",
    "_AgentConversation",
    "_AuditBusy",
    "_as_bool",
    "_audit_result_html",
    "_bps_pct",
    "_get_active_services",
    "_get_upcoming_renewals",
    "_has_open_decision",
    "_kpi_html",
    "_local_settings_request",
    "_open_decisions",
    "_open_decisions_html",
    "_reload_llm_config",
    "_render_donut_svg",
    "_render_trend_svg",
    "_savings_cents",
    "_service_txns",
    "_subscription_ledger_context",
    "_subscription_ledger_html",
    "cost_yuan",
    "create_app",
    "pipeline",
    "run",
]

_PKG_ROOT = Path(__file__).resolve().parent.parent


def _compute_header_summary(conn: sqlite3.Connection) -> dict:
    """顶栏个人消费 + 预算状态胶囊数据（纯 int 分核算）。"""
    txns = db.load_txns(conn)
    if txns:
        latest_month = max(t.date.strftime("%Y-%m") for t in txns)
    else:
        latest_month = date.today().strftime("%Y-%m")
    overview = summarize_all_spending(txns, month=latest_month)
    evals = spending_rules.evaluate_budgets(
        txns, db.load_budgets(conn, month=latest_month), latest_month
    )
    total_budget = next((b for b in evals if b.scope_type == BUDGET_SCOPE_TOTAL), None)
    if total_budget is None and evals:
        total_budget = evals[0]
    month_num = int(latest_month.split("-")[1])
    budget_text = ""
    budget_status = "none"
    if total_budget is not None:
        budget_status = total_budget.status
        if total_budget.remaining_cents >= 0:
            budget_text = f"预算剩余 ¥{yuan(total_budget.remaining_cents)}"
        else:
            budget_text = f"已超支 ¥{yuan(-total_budget.remaining_cents)}"
    return {
        "month": latest_month,
        "month_label": f"{month_num}月支出",
        "spent_yuan": yuan(overview.total_cents),
        "budget_text": budget_text,
        "budget_status": budget_status,
        "has_data": bool(txns),
    }


def create_app(cfg: Config, *, bind_host: str = "127.0.0.1") -> Flask:
    """创建 Flask 应用实例（注册 V5.1 模块化 Blueprint 并保留全部安全门禁）。"""
    app = Flask(
        "subhunter.web",
        template_folder=str(_PKG_ROOT / "templates"),
        static_folder=str(_PKG_ROOT / "static"),
    )
    app.config["DB_PATH"] = cfg.db_path
    app.config["KNOWLEDGE_DIR"] = cfg.knowledge_dir
    app.config["CONFIG"] = cfg
    app.config["BIND_HOST"] = bind_host
    app.config["SETTINGS_CSRF"] = secrets.token_urlsafe(32)
    app.config["AGENT_CSRF"] = secrets.token_urlsafe(32)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    app.json.ensure_ascii = False

    audit_lock = threading.Lock()
    app.extensions["audit_lock"] = audit_lock

    def acquire_audit() -> None:
        if not audit_lock.acquire(blocking=False):
            raise _AuditBusy("审计或归一正在运行，请在完成后重试。")

    def run_web_audit(
        conn: sqlite3.Connection, active_cfg: Config, today: date | None = None
    ) -> audit.AuditResult:
        acquire_audit()
        try:
            return audit.run_audit(conn, active_cfg, today)
        finally:
            audit_lock.release()

    @app.errorhandler(_AuditBusy)
    def audit_busy(exc: _AuditBusy):
        return jsonify({"error": str(exc)}), 409

    @app.before_request
    def check_write_origin():
        if request.method not in ("POST", "DELETE"):
            return None
        origin = request.headers.get("Origin")
        if origin is not None and origin != request.host_url.rstrip("/"):
            return jsonify({"error": "仅允许从当前页面提交请求"}), 403
        if request.headers.get("X-Requested-With") != "XMLHttpRequest":
            return jsonify({"error": "仅允许从当前页面提交请求"}), 403
        if request.path.startswith("/api/settings/"):
            if not _local_settings_request(app.config["BIND_HOST"], request.remote_addr):
                return jsonify({"error": "密钥管理仅允许本机回环地址访问"}), 403
            if not secrets.compare_digest(
                request.headers.get("X-Subhunter-CSRF", ""), app.config["SETTINGS_CSRF"]
            ):
                return jsonify({"error": "页面已过期，请刷新设置页后重试"}), 403
        if request.path in ("/api/agent/confirm", "/api/agent/confirm/stream"):
            token = request.headers.get("X-Subhunter-CSRF", "")
            if origin != request.host_url.rstrip("/"):
                return jsonify({"error": "请从当前对话页确认操作"}), 403
            if not token.isascii() or not secrets.compare_digest(token, app.config["AGENT_CSRF"]):
                return jsonify({"error": "页面已过期，请刷新对话页后重试"}), 403
        return None

    @app.errorhandler(413)
    def upload_too_large(_exc):
        limit_mib = MAX_UPLOAD_BYTES // (1024 * 1024)
        return jsonify({"error": f"上传内容过大（单次上限 {limit_mib} MiB）"}), 413

    app.register_blueprint(dashboard_bp)
    app.register_blueprint(transactions_bp)
    app.register_blueprint(create_agent_blueprint(run_web_audit))
    app.register_blueprint(settings_bp)
    app.register_blueprint(create_legacy_blueprint(audit_lock, acquire_audit, run_web_audit))

    @app.context_processor
    def inject_header_summary() -> dict:
        if "header_spending" not in g:
            conn = db.connect(app.config["DB_PATH"])
            try:
                g.header_spending = _compute_header_summary(conn)
                g.savings_yuan = yuan(_savings_cents(conn))
            finally:
                conn.close()
        return {
            "header_spending": g.header_spending,
            "savings_yuan": g.savings_yuan,
        }

    @app.context_processor
    def inject_import_guidance() -> dict:
        guides = [
            {
                "label": label,
                "body": knowledge.section_body(app.config["KNOWLEDGE_DIR"], filename, "账单导出")
                or "",
                "source": f"knowledge/{filename}#账单导出",
            }
            for label, filename in (("支付宝", "alipay.md"), ("微信", "wechat.md"))
        ]
        return {
            "export_guides": guides,
            "csrf_token": app.config["SETTINGS_CSRF"],
            "agent_csrf": app.config["AGENT_CSRF"],
            "agent_configured": app.config["CONFIG"].llm_configured,
            "agent_playbooks": skills.list_playbooks(),
        }

    return app


def run(cfg: Config, host: str = "127.0.0.1", port: int = 5000) -> None:
    """启动 Flask 开发服务器。"""
    app = create_app(cfg, bind_host=host)
    print(f"🚀 subhunter Web UI 启动: http://{host}:{port}")
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "⚠ 警告：导入/决策写接口没有认证，当前绑定非回环地址。"
            "请先在反向代理加认证或令牌，不要直接暴露到不可信网络。",
            file=sys.stderr,
        )
    print("   按 Ctrl+C 停止服务")
    app.run(host=host, port=port, debug=False)
