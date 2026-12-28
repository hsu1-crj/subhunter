"""账单导入、消费归一流与 Legacy 订阅审计/决策 Blueprint。"""

from __future__ import annotations

import json
import tempfile
import threading
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from queue import Queue

from flask import Blueprint, Response, current_app, jsonify, render_template, request

from .. import config, db
from ..actions import build_action_items
from ..auditor import audit, pipeline, session
from ..ledger import is_stale
from ..llm import normalize as llm_normalize
from ..models import (
    ACTION_CANCEL,
    ACTION_DOWNGRADE,
    ACTION_KEEP,
    DECISION_DROPPED,
    DECISION_OPEN,
    KIND_LABELS,
    SEV_HIGH,
    SEV_INFO,
    SEV_WARN,
    yuan,
)
from ..skills import unsub_guide
from .helpers import (
    _SEVERITY_LABELS,
    _WEB_PERIOD_LABELS,
    _WEB_STALE_LABEL,
    _WEB_STALE_NOTE,
    _WEB_STATUS_LABELS,
    _as_bool,
    _audit_result_html,
    _AuditBusy,
    _has_open_decision,
    _kpi_html,
    _open_decisions_html,
    _render_trend_svg,
    _service_txns,
    _subscription_ledger_html,
)


def create_legacy_blueprint(audit_lock: threading.Lock, acquire_audit, run_web_audit) -> Blueprint:
    """构造导入、消费归一 SSE 与 Legacy 订阅审计 Blueprint。"""
    bp = Blueprint("legacy", __name__)

    @bp.route("/imports")
    def import_history_page():
        conn = db.connect(current_app.config["DB_PATH"])
        try:
            return render_template("imports.html", records=db.load_import_history(conn))
        finally:
            conn.close()

    @bp.route("/api/import", methods=["POST"])
    def api_import():
        """接收账单文件上传（multipart/form-data）。

        默认返回 _import_result.html（兼容既有脚本与单测）；
        当客户端请求头含 `X-Subhunter-JSON: 1` 时返回结构化 JSON 供现代导入模态框使用。
        """
        conn = db.connect(current_app.config["DB_PATH"])
        cfg = current_app.config["CONFIG"]
        try:
            files = request.files.getlist("files")
            password = request.form.get("password", "").strip() or None

            if not files:
                return jsonify({"error": "未选择文件"}), 400

            temp_paths: list[Path] = []
            with tempfile.TemporaryDirectory(prefix="subhunter-upload-") as tmp:
                display_names: list[str] = []
                tmp_dir = Path(tmp)
                for index, upload in enumerate(files):
                    raw_name = (upload.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
                    suffix = Path(raw_name).suffix.lower()
                    if suffix not in pipeline.BILL_SUFFIXES:
                        message = (
                            "仅支持本人手动导出的支付宝/微信账单 .zip/.csv，或已解压的微信 .xlsx；"
                            "不支持图片、PDF、App Store 购买记录或收据。"
                            "须使用官方文件，改扩展名无效。"
                        )
                        return jsonify({"error": message}), 400
                    temp_path = tmp_dir / f"upload-{index}{suffix}"
                    upload.save(temp_path)
                    temp_paths.append(temp_path)
                    display_names.append(raw_name)

                summary = pipeline.run_import(
                    conn, temp_paths, password, cfg, display_names=display_names
                )

            needs_audit = summary.inserted > 0 or summary.corrected > 0
            want_json = request.headers.get("X-Subhunter-JSON") == "1"
            if want_json:
                txns = db.load_txns(conn)
                date_range = (
                    f"{min(t.date for t in txns).isoformat()} ~ "
                    f"{max(t.date for t in txns).isoformat()}"
                    if txns
                    else ""
                )
                latest_month = max(t.date.strftime("%Y-%m") for t in txns) if txns else ""
                return jsonify(
                    {
                        "ok": not summary.errors,
                        "inserted": summary.inserted,
                        "skipped": summary.skipped,
                        "corrected": summary.corrected,
                        "errors": list(summary.errors),
                        "warnings": list(summary.warnings),
                        "needs_normalize": needs_audit,
                        "date_range": date_range,
                        "latest_month": latest_month,
                    }
                )

            if needs_audit and not _as_bool(request.form.get("audit_stream")):
                try:
                    run_web_audit(conn, cfg)
                except _AuditBusy:
                    pass
                else:
                    needs_audit = False

            action_items = build_action_items(conn, current_app.config["KNOWLEDGE_DIR"])
            pending_items = [
                item for item in action_items if not _has_open_decision(conn, item.service_id)
            ]
            return render_template(
                "_import_result.html",
                summary=summary,
                action_items=pending_items,
                needs_audit=needs_audit,
            )
        finally:
            conn.close()

    @bp.route("/api/normalize/stream", methods=["POST"])
    def api_normalize_stream():
        """导入后 V5 消费商户归一 SSE 流（使用 v6 10 类口径，不触发旧订阅弹窗）。"""
        db_path = current_app.config["DB_PATH"]
        cfg = current_app.config["CONFIG"]
        queue: Queue = Queue()
        sentinel = object()

        def work() -> None:
            try:
                with closing(db.connect(db_path)) as conn:
                    txns = db.load_txns(conn)
                    queue.put(("progress", "正在按消费分类标准执行商户归一…"))
                    norm = llm_normalize.normalize_txns(
                        conn,
                        txns,
                        cfg,
                        on_progress=lambda cur, tot, raw: queue.put(
                            ("item", {"completed": cur, "total": tot, "item": raw})
                        ),
                        on_retry=lambda attempt, delay: queue.put(
                            ("progress", f"LLM 请求失败，第 {attempt}/3 次重试（{delay}s 后）…")
                        ),
                    )
                    queue.put(
                        (
                            "done",
                            {
                                "cached_hits": norm.cached_hits,
                                "llm_calls": norm.llm_calls,
                                "llm_new": norm.llm_new,
                                "unresolved": norm.unresolved,
                            },
                        )
                    )
            except Exception as exc:  # noqa: BLE001
                queue.put(("error", f"消费归一失败：{exc}"))
            finally:
                audit_lock.release()
                queue.put((sentinel, None))

        worker = threading.Thread(target=work, daemon=True)
        acquire_audit()
        try:
            worker.start()
        except RuntimeError:
            audit_lock.release()
            raise

        def generate():
            while True:
                kind, payload = queue.get()
                if kind is sentinel:
                    return
                yield f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

        response = Response(generate(), mimetype="text/event-stream")
        response.headers["Cache-Control"] = "no-cache"
        response.headers["X-Accel-Buffering"] = "no"
        return response

    @bp.route("/cards/events")
    def cards_events():
        conn = db.connect(current_app.config["DB_PATH"])
        try:
            action_items = build_action_items(conn, current_app.config["KNOWLEDGE_DIR"])
            pending_items = [
                item for item in action_items if not _has_open_decision(conn, item.service_id)
            ]
            return render_template(
                "_cards.html",
                action_items=pending_items,
                kind_labels=KIND_LABELS,
                severity_labels=_SEVERITY_LABELS,
            )
        finally:
            conn.close()

    @bp.route("/cards/event/<int:event_id>/guide")
    def card_guide(event_id: int):
        conn = db.connect(current_app.config["DB_PATH"])
        try:
            events = db.load_events(conn)
            event = next((e for e in events if e.event_id == event_id), None)
            if not event or not event.service_id:
                return "<p>未找到服务信息</p>", 404

            service = db.get_service(conn, event.service_id)
            if not service:
                return "<p>未找到服务信息</p>", 404

            hits = unsub_guide.guide_hits(conn, current_app.config["CONFIG"], service)
            action = request.args.get("action", ACTION_CANCEL)
            if action not in (ACTION_CANCEL, ACTION_DOWNGRADE):
                action = ACTION_CANCEL
            return render_template(
                "_guide.html", service=service, knowledge_hits=hits, action=action
            )
        finally:
            conn.close()

    @bp.route("/api/decisions", methods=["POST"])
    def api_decisions():
        conn = db.connect(current_app.config["DB_PATH"])
        try:
            if not request.is_json:
                return jsonify({"error": "决定请求须为 JSON"}), 415
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"error": "无效的决定请求"}), 400
            raw_id = data.get("service_id")
            if isinstance(raw_id, bool) or not str(raw_id).isdigit():
                return jsonify({"error": "service_id 须为正整数"}), 400
            service_id = int(raw_id)
            if service_id < 1:
                return jsonify({"error": "service_id 须为正整数"}), 400
            action = data.get("action")
            if not isinstance(action, str) or action not in (
                ACTION_CANCEL,
                ACTION_DOWNGRADE,
                ACTION_KEEP,
                "investigate",
            ):
                return jsonify({"error": "action 须为 cancel/downgrade/keep/investigate"}), 400
            if db.get_service(conn, service_id) is None:
                return jsonify({"error": f"服务 #{service_id} 不存在"}), 404

            executed = _as_bool(data.get("executed", False))
            if action == ACTION_KEEP:
                executed = True
            elif action not in (ACTION_CANCEL, ACTION_DOWNGRADE):
                executed = False
            reason = str(data.get("reason", "")).strip()
            if not reason:
                if action == ACTION_KEEP:
                    reason = "用户选择保留"
                elif action == "investigate":
                    reason = "计划核实/调查（待确认）"
                else:
                    label = "退订" if action == ACTION_CANCEL else "降级"
                    reason = f"用户确认已{label}" if executed else f"计划{label}（待确认）"

            open_decisions = [
                d
                for d in db.load_decisions(conn, service_id=service_id)
                if d.status == DECISION_OPEN
            ]
            if open_decisions:
                if len(open_decisions) != 1 or not executed or open_decisions[0].action != action:
                    return jsonify({"error": "该服务已有待办决定，请先确认已办或放弃计划"}), 409
                decision = session.execute_decision(conn, open_decisions[0].decision_id)
            else:
                decision = session.decide(
                    conn,
                    service_id,
                    action=action,
                    reason=reason,
                    due_date=None if executed else date.today() + timedelta(days=3),
                    executed=executed,
                )

            guide_html = ""
            if executed and action == ACTION_CANCEL:
                service = db.get_service(conn, service_id)
                if service is not None:
                    guide_html = render_template(
                        "_decision_guide.html",
                        service=service,
                        guide=unsub_guide.guide_text(conn, current_app.config["CONFIG"], service),
                    )

            return (
                _kpi_html(conn)
                + guide_html
                + _open_decisions_html(conn, highlight=decision.decision_id)
                + _subscription_ledger_html(conn)
            ), 200
        finally:
            conn.close()

    @bp.route("/api/decisions/<int:decision_id>/execute", methods=["POST"])
    def api_execute_decision(decision_id: int):
        conn = db.connect(current_app.config["DB_PATH"])
        try:
            decision = db.get_decision(conn, decision_id)
            if decision is None:
                return jsonify({"error": "决定不存在"}), 404
            if decision.status != DECISION_OPEN:
                return jsonify({"error": "该决定已处理"}), 409

            decision = session.execute_decision(conn, decision_id)
            if decision is None:
                return jsonify({"error": "决定不存在"}), 404

            guide_html = ""
            if decision.action == ACTION_CANCEL:
                service = db.get_service(conn, decision.service_id)
                if service is not None:
                    guide_html = render_template(
                        "_decision_guide.html",
                        service=service,
                        guide=unsub_guide.guide_text(conn, current_app.config["CONFIG"], service),
                    )
            return (
                _kpi_html(conn)
                + guide_html
                + _open_decisions_html(conn, highlight=decision.decision_id)
                + _subscription_ledger_html(conn)
            ), 200
        finally:
            conn.close()

    @bp.route("/api/decisions/<int:decision_id>/drop", methods=["POST"])
    def api_drop_decision(decision_id: int):
        conn = db.connect(current_app.config["DB_PATH"])
        try:
            decision = db.get_decision(conn, decision_id)
            if decision is None:
                return jsonify({"error": "决定不存在"}), 404
            if decision.status != DECISION_OPEN:
                return jsonify({"error": "该决定已处理"}), 409
            db.resolve_decision(conn, decision_id, DECISION_DROPPED, followup_result="用户放弃计划")
            return (
                _kpi_html(conn) + _open_decisions_html(conn) + _subscription_ledger_html(conn)
            ), 200
        finally:
            conn.close()

    @bp.route("/service/<int:service_id>")
    def service_detail(service_id: int):
        conn = db.connect(current_app.config["DB_PATH"])
        try:
            service = db.get_service(conn, service_id)
            if service is None:
                return "服务不存在", 404
            txns = _service_txns(conn, service)
            events = db.load_events(conn, service_id=service_id)
            decisions = db.load_decisions(conn, service_id=service_id)
            guide = unsub_guide.guide_hits(conn, current_app.config["CONFIG"], service)
            stale = is_stale(service, date.today())
            return render_template(
                "service_detail.html",
                service=service,
                amount_yuan=yuan(service.amount_cents),
                status_label=_WEB_STATUS_LABELS.get(service.status, service.status),
                period_label=_WEB_PERIOD_LABELS.get(service.billing_period, service.billing_period),
                stale=stale,
                stale_label=_WEB_STALE_LABEL,
                stale_note=_WEB_STALE_NOTE,
                price_chips=[(d.isoformat(), yuan(c)) for d, c in service.price_history],
                price_svg=_render_trend_svg(
                    [(d.isoformat(), c) for d, c in service.price_history],
                    label=lambda key: key[5:],
                ),
                txns=txns,
                events=events,
                decisions=decisions,
                knowledge_hits=guide,
                kind_labels=KIND_LABELS,
                severity_labels=_SEVERITY_LABELS,
            )
        finally:
            conn.close()

    @bp.route("/audit")
    def audit_page():
        conn = db.connect(current_app.config["DB_PATH"])
        try:
            has_txns = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] > 0
            severity = request.args.get("severity", "").strip()
            if severity not in {SEV_HIGH, SEV_WARN, SEV_INFO}:
                severity = None
            events = db.load_events(conn)
            if severity:
                events = [event for event in events if event.severity == severity]
            services = {service.service_id: service.name for service in db.load_services(conn)}
            rows = [
                {
                    "event": event,
                    "kind_label": KIND_LABELS.get(event.kind, event.kind),
                    "severity_label": _SEVERITY_LABELS.get(event.severity, event.severity),
                    "service_name": services.get(event.service_id),
                }
                for event in events
            ]
            return render_template(
                "audit.html",
                has_txns=has_txns,
                llm_configured=current_app.config["CONFIG"].llm_configured,
                rows=rows,
                severity=severity,
            )
        finally:
            conn.close()

    @bp.route("/api/audit", methods=["POST"])
    def api_audit():
        app = current_app._get_current_object()
        acquire_audit()
        try:
            with closing(db.connect(app.config["DB_PATH"])) as conn:
                result = audit.run_audit(conn, app.config["CONFIG"])
                return _audit_result_html(conn, result, app=app)
        finally:
            audit_lock.release()

    @bp.route("/api/audit/stream", methods=["POST"])
    def api_audit_stream():
        app = current_app._get_current_object()
        queue: Queue = Queue()
        sentinel = object()

        def work() -> None:
            try:
                with closing(db.connect(app.config["DB_PATH"])) as conn:
                    result = audit.run_audit(
                        conn,
                        app.config["CONFIG"],
                        progress=lambda phase: queue.put(("progress", phase)),
                        on_retry_progress=lambda attempt, delay: queue.put(
                            ("progress", f"LLM 请求失败，第 {attempt}/3 次重试（{delay}s 后）…")
                        ),
                        on_item_progress=lambda item: queue.put(("item", item)),
                    )
                    queue.put(("done", _audit_result_html(conn, result, app=app)))
            except config.LLMNotConfiguredError:
                queue.put(
                    (
                        "error",
                        "未配置 LLM：本次以确定性规则审计（无归一）。"
                        "配置 SUBHUNTER_LLM_BASE_URL / API_KEY / MODEL 后可启用商户归一。",
                    )
                )
            except Exception as exc:  # noqa: BLE001
                queue.put(("error", f"审计失败：{exc}"))
            finally:
                audit_lock.release()
                queue.put((sentinel, None))

        worker = threading.Thread(target=work, daemon=True)
        acquire_audit()
        try:
            worker.start()
        except RuntimeError:
            audit_lock.release()
            raise

        def generate():
            while True:
                kind, payload = queue.get()
                if kind is sentinel:
                    return
                yield f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

        response = Response(generate(), mimetype="text/event-stream")
        response.headers["Cache-Control"] = "no-cache"
        response.headers["X-Accel-Buffering"] = "no"
        return response

    return bp
