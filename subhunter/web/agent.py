"""消费顾问 Agent 工作台、同步/SSE 对话流与轻量会话持久化 Blueprint。"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from contextlib import closing
from queue import Queue

from flask import Blueprint, Response, current_app, jsonify, render_template, request

from .. import config, db, mask, skills
from ..llm.agent import PendingConfirmation
from .helpers import (
    AGENT_MAX_CONVERSATIONS,
    AGENT_MAX_MESSAGE_CHARS,
    _AgentConversation,
)


def _sanitize_persisted_messages(messages: list[dict]) -> list[dict]:
    """移除未配对完整 tool 响应的悬空 assistant(tool_calls) 批次，防止重启后上游报 400。"""
    cleaned: list[dict] = []
    idx = 0
    total = len(messages)
    while idx < total:
        msg = messages[idx]
        role = msg.get("role")
        tool_calls = msg.get("tool_calls") if role == "assistant" else None
        if role == "assistant" and isinstance(tool_calls, list) and tool_calls:
            expected_ids = {
                str(tc["id"])
                for tc in tool_calls
                if isinstance(tc, dict) and tc.get("id") is not None
            }
            end = idx + 1
            seen_ids: set[str] = set()
            while end < total and messages[end].get("role") == "tool":
                tid = messages[end].get("tool_call_id")
                if tid is not None:
                    seen_ids.add(str(tid))
                end += 1
            if expected_ids and expected_ids <= seen_ids:
                cleaned.extend(messages[idx:end])
            # 若存在未配对的 tool_calls（如暂停在 PendingConfirmation），丢弃该悬空批次。
            idx = end
            continue
        if role == "tool":
            # 孤立 tool 消息直接跳过
            idx += 1
            continue
        cleaned.append(msg)
        idx += 1
    return cleaned


def create_agent_blueprint(run_web_audit) -> Blueprint:
    """构造绑定进程内会话状态与审计锁的 Agent Blueprint。"""
    bp = Blueprint("agent", __name__)
    # 待确认参数只存进程内存，客户端回传参数永不执行；脱敏消息同步持久化到 SQLite（最近 20 条）。
    conversations: dict[str, _AgentConversation] = {}
    busy: set[str] = set()
    conv_lock = threading.Lock()

    def agent_payload(cid: str, steps: list[dict], **fields: object) -> dict:
        return {"conversation_id": cid, "steps": steps, **fields}

    def _display_messages(raw_messages: list[dict]) -> list[dict]:
        out: list[dict] = []
        for msg in raw_messages:
            role = msg.get("role")
            content = msg.get("content")
            if role in ("user", "assistant") and isinstance(content, str) and content.strip():
                out.append({"role": role, "content": content})
        return out

    def _prepare_agent_request(confirm: bool):
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return None, (jsonify({"error": "对话请求须为 JSON 对象"}), 400)
        cid = data.get("conversation_id", "")
        if not isinstance(cid, str) or (confirm and not cid):
            return None, (jsonify({"error": "须提供有效的 conversation_id"}), 400)
        message = ""
        page_context: dict | None = None
        if confirm:
            if set(data) != {"conversation_id", "pending_id", "approved"} or not isinstance(
                data.get("approved"), bool
            ):
                return None, (jsonify({"error": "请使用当前确认卡片提交确认或取消"}), 400)
        else:
            raw_msg = data.get("message")
            if not isinstance(raw_msg, str) or not raw_msg.strip():
                return None, (jsonify({"error": "请输入问题"}), 400)
            if len(raw_msg) > AGENT_MAX_MESSAGE_CHARS:
                return None, (
                    jsonify({"error": f"单条消息不超过 {AGENT_MAX_MESSAGE_CHARS} 字"}),
                    400,
                )
            message = raw_msg
            raw_ctx = data.get("page_context")
            if isinstance(raw_ctx, dict):
                page_context = raw_ctx
        cfg = current_app.config["CONFIG"]
        if not cfg.llm_configured:
            return None, (jsonify({"error": str(config.LLMNotConfiguredError())}), 400)

        with conv_lock:
            if cid and cid not in conversations:
                if not confirm:
                    with closing(db.connect(current_app.config["DB_PATH"])) as conn:
                        persisted = db.load_agent_conversation(conn, cid)
                    if persisted is not None:
                        conversations[cid] = _AgentConversation(
                            _sanitize_persisted_messages(persisted["messages"])
                        )
                if cid not in conversations:
                    return None, (jsonify({"error": "会话已过期，请开始新对话"}), 404)
            if not cid:
                if len(conversations) >= AGENT_MAX_CONVERSATIONS:
                    oldest = next((key for key in conversations if key not in busy), None)
                    if oldest is None:
                        return None, (jsonify({"error": "对话均在处理中，请稍后重试"}), 409)
                    del conversations[oldest]
                cid = secrets.token_urlsafe(16)
                conversations[cid] = _AgentConversation([])
            state = conversations[cid]
            if cid in busy:
                return None, (jsonify({"error": "上一条消息仍在处理中，请稍候"}), 409)
            if confirm:
                if state.pending is None or data["pending_id"] != state.pending_id:
                    return None, (jsonify({"error": "该确认已失效，请查看当前操作"}), 409)
            elif state.pending is not None:
                return None, (
                    jsonify(
                        agent_payload(
                            cid, [], error="请先确认或取消上一项操作", pending=state.card()
                        )
                    ),
                    409,
                )
            busy.add(cid)
        return (cid, state, data, message, page_context, cfg), None

    def _build_step_payload(conn: sqlite3.Connection, event) -> dict:
        from ..agent_tools import project_evidence_preview

        result = event.data["result"]
        evidence_preview = project_evidence_preview(conn, result.details) if result.details else []
        return {
            "id": event.data.get("id", ""),
            "name": event.data["name"],
            "label": event.data["label"],
            "args": event.data["args"],
            "ok": not result.is_error,
            "error": result.content if result.is_error else None,
            "duration_ms": event.data.get("duration_ms", 0),
            "evidence_preview": evidence_preview,
        }

    @bp.route("/agent")
    def agent_page():
        return render_template(
            "agent.html",
            configured=current_app.config["CONFIG"].llm_configured,
            csrf=current_app.config["AGENT_CSRF"],
            playbooks=skills.list_playbooks(),
        )

    @bp.route("/api/agent/conversations", methods=["GET"])
    def api_agent_conversations():
        with closing(db.connect(current_app.config["DB_PATH"])) as conn:
            items = db.list_agent_conversations(conn, limit=AGENT_MAX_CONVERSATIONS)
        return jsonify({"conversations": items})

    @bp.route("/api/agent/conversations/<cid>", methods=["GET", "DELETE"])
    def api_agent_conversation_detail(cid: str):
        if request.method == "DELETE":
            with conv_lock:
                if cid in busy:
                    return jsonify({"error": "会话正在处理中，稍后再删除"}), 409
                conversations.pop(cid, None)
            with closing(db.connect(current_app.config["DB_PATH"])) as conn:
                deleted = db.delete_agent_conversation(conn, cid)
            return jsonify({"ok": True, "deleted": deleted})
        with conv_lock:
            state = conversations.get(cid)
            pending_card = state.card() if state and state.pending is not None else None
            mem_messages = list(state.messages) if state else None
        if mem_messages is not None:
            return jsonify(
                {
                    "conversation_id": cid,
                    "messages": _display_messages(mem_messages),
                    "pending": pending_card,
                }
            )
        with closing(db.connect(current_app.config["DB_PATH"])) as conn:
            persisted = db.load_agent_conversation(conn, cid)
        if persisted is None:
            return jsonify({"error": "会话不存在"}), 404
        return jsonify(
            {
                "conversation_id": cid,
                "title": persisted["title"],
                "updated_at": persisted["updated_at"],
                "messages": _display_messages(persisted["messages"]),
                "pending": None,
            }
        )

    @bp.post("/api/agent", defaults={"confirm": False})
    @bp.post("/api/agent/confirm", defaults={"confirm": True})
    def api_agent(confirm: bool):
        from ..agent_tools import build_agent
        from ..llm.client import LLMResponseError, UnsafeRequestError

        prepared, err = _prepare_agent_request(confirm)
        if err is not None:
            return err
        cid, state, data, message, page_context, cfg = prepared
        steps: list[dict] = []

        try:
            with closing(db.connect(current_app.config["DB_PATH"])) as conn:

                def collect(event) -> None:
                    if event.type == "tool_execution_end":
                        result = event.data["result"]
                        steps.append(
                            {
                                "name": event.data["name"],
                                "label": event.data["label"],
                                "args": event.data["args"],
                                "ok": not result.is_error,
                                "error": result.content if result.is_error else None,
                            }
                        )

                agent = build_agent(
                    conn,
                    cfg,
                    messages=state.messages,
                    audit_fn=run_web_audit,
                    page_context=page_context,
                )
                agent.subscribe(collect)
                if confirm:
                    agent.pending = state.pending
                    state.pending = None
                    state.pending_id = ""
                try:
                    value = agent.resume(data["approved"]) if confirm else agent.prompt(message)
                except (LLMResponseError, UnsafeRequestError) as exc:
                    if confirm:
                        state.messages = agent.messages
                        db.save_agent_conversation(
                            conn, cid, _sanitize_persisted_messages(state.messages)
                        )
                    return jsonify(agent_payload(cid, steps, error=str(exc))), 502
                except Exception:
                    if confirm:
                        with conv_lock:
                            conversations.pop(cid, None)
                    raise
                state.messages = agent.messages
                db.save_agent_conversation(conn, cid, _sanitize_persisted_messages(state.messages))
                if isinstance(value, PendingConfirmation):
                    state.pending = value
                    state.pending_id = secrets.token_urlsafe(24)
                    return jsonify(agent_payload(cid, steps, pending=state.card()))
                return jsonify(agent_payload(cid, steps, reply=value))
        finally:
            with conv_lock:
                busy.discard(cid)

    @bp.post("/api/agent/stream", defaults={"confirm": False})
    @bp.post("/api/agent/confirm/stream", defaults={"confirm": True})
    def api_agent_stream(confirm: bool):
        """对话 Agent 实时 SSE 事件流（复用 Agent.subscribe()，零新依赖）。"""
        from ..agent_tools import build_agent
        from ..llm.client import LLMResponseError, UnsafeRequestError

        prepared, err = _prepare_agent_request(confirm)
        if err is not None:
            return err
        cid, state, data, message, page_context, cfg = prepared

        db_path = current_app.config["DB_PATH"]
        queue: Queue = Queue()
        sentinel = object()
        steps: list[dict] = []

        def work() -> None:
            try:
                with closing(db.connect(db_path)) as conn:

                    def on_event(event) -> None:
                        if event.type == "turn_start":
                            queue.put(("turn_start", {"turn": event.data.get("turn", 0)}))
                        elif event.type == "tool_execution_start":
                            raw = event.data.get("raw", "")
                            args_preview = mask.mask_text(str(raw))[:160]
                            queue.put(
                                (
                                    "tool_start",
                                    {
                                        "id": event.data.get("id", ""),
                                        "name": event.data.get("name", ""),
                                        "label": event.data.get("label", ""),
                                        "args_preview": args_preview,
                                    },
                                )
                            )
                        elif event.type == "tool_execution_end":
                            step = _build_step_payload(conn, event)
                            steps.append(step)
                            queue.put(("tool_end", step))

                    agent = build_agent(
                        conn,
                        cfg,
                        messages=state.messages,
                        audit_fn=run_web_audit,
                        page_context=page_context,
                    )
                    agent.subscribe(on_event)
                    if confirm:
                        agent.pending = state.pending
                        state.pending = None
                        state.pending_id = ""
                    try:
                        value = agent.resume(data["approved"]) if confirm else agent.prompt(message)
                    except (LLMResponseError, UnsafeRequestError) as exc:
                        if confirm:
                            state.messages = agent.messages
                            db.save_agent_conversation(
                                conn, cid, _sanitize_persisted_messages(state.messages)
                            )
                        queue.put(("error", agent_payload(cid, steps, error=str(exc))))
                        return
                    except Exception as exc:  # noqa: BLE001
                        if confirm:
                            with conv_lock:
                                conversations.pop(cid, None)
                        queue.put(("error", agent_payload(cid, steps, error=f"处理失败：{exc}")))
                        return
                    state.messages = agent.messages
                    db.save_agent_conversation(
                        conn, cid, _sanitize_persisted_messages(state.messages)
                    )
                    if isinstance(value, PendingConfirmation):
                        state.pending = value
                        state.pending_id = secrets.token_urlsafe(24)
                        queue.put(
                            (
                                "confirmation_required",
                                agent_payload(cid, steps, pending=state.card()),
                            )
                        )
                    else:
                        queue.put(("reply", agent_payload(cid, steps, reply=value)))
            finally:
                with conv_lock:
                    busy.discard(cid)
                queue.put(("done", {"conversation_id": cid}))
                queue.put((sentinel, None))

        worker = threading.Thread(target=work, daemon=True)
        try:
            worker.start()
        except RuntimeError:
            with conv_lock:
                busy.discard(cid)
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
