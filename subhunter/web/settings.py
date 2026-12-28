"""本机 AI 模型设置与在线辅助开关 Blueprint。"""

from __future__ import annotations

import json

from flask import Blueprint, current_app, jsonify, render_template, request

from .. import knowledge_tools, llm_settings
from .helpers import _local_settings_request, _reload_llm_config

settings_bp = Blueprint("settings", __name__)


@settings_bp.route("/settings")
def settings_page():
    """Manage local LLM credentials and simplified online reference toggle."""
    if not _local_settings_request(current_app.config["BIND_HOST"], request.remote_addr):
        return "本机配置页仅允许回环地址访问", 403
    cfg = current_app.config["CONFIG"]
    tools_settings = knowledge_tools.public_settings()
    online_lookup_enabled = bool(
        tools_settings.get("builtin_search") or tools_settings.get("builtin_pages")
    )
    return render_template(
        "settings.html",
        db_path=str(cfg.db_path),
        llm_configured=cfg.llm_configured,
        llm_base_url=cfg.llm_base_url or "",
        llm_model=cfg.llm_model or "",
        llm_metadata=llm_settings.read_metadata(),
        online_lookup_enabled=online_lookup_enabled,
        settings_writable=_local_settings_request(
            current_app.config["BIND_HOST"], request.remote_addr
        ),
    )


@settings_bp.route("/api/settings/llm", methods=["POST"])
def save_llm_settings():
    if not request.is_json or not isinstance(data := request.get_json(silent=True), dict):
        return jsonify({"error": "配置请求须为 JSON 对象"}), 400
    fields = {}
    for name in llm_settings.FIELDS:
        if name in data:
            if not isinstance(data[name], str):
                return jsonify({"error": f"{name} 须为文本"}), 400
            fields[name] = data[name]
    for name in ("action", "profile_id", "profile_name"):
        if name in data and not isinstance(data[name], str):
            return jsonify({"error": f"{name} 须为文本"}), 400
    if not isinstance(data.get("clear_key", False), bool):
        return jsonify({"error": "clear_key 须为布尔值"}), 400
    try:
        action = data.get("action", "save")
        profile_id = data.get("profile_id")
        if action == "activate":
            llm_settings.activate_profile(profile_id or "")
        elif action == "delete":
            llm_settings.delete_profile(profile_id or "")
        elif action in ("save", "clear"):
            llm_settings.save_settings(
                fields,
                profile_id=profile_id,
                profile_name=data.get("profile_name"),
                clear_key=action == "clear" or data.get("clear_key", False),
            )
        else:
            return jsonify({"error": "未知配置操作"}), 400
        current_app.config["CONFIG"] = _reload_llm_config(current_app.config["CONFIG"])
    except (ValueError, OSError, json.JSONDecodeError):
        return jsonify({"error": "保存失败：请检查接口地址格式和本机配置文件权限"}), 400
    return jsonify(
        {
            "ok": True,
            "configured": current_app.config["CONFIG"].llm_configured,
            "metadata": llm_settings.read_metadata(),
        }
    )


@settings_bp.route("/api/settings/llm/test", methods=["POST"])
def test_llm_settings():
    cfg = current_app.config["CONFIG"]
    if not cfg.llm_configured:
        metadata = llm_settings.read_metadata()
        if metadata["profiles"] or metadata["environment_overrides"]:
            llm_settings.record_test_result(ValueError())
            metadata = llm_settings.read_metadata()
        return jsonify({"error": "请先保存服务商配置和 API Key", "metadata": metadata}), 400
    from ..llm.client import LLMResponseError, chat_json

    try:
        chat_json(
            cfg.llm_base_url or "",
            cfg.llm_api_key or "",
            cfg.llm_model or "",
            [{"role": "user", "content": '请回复 JSON：{"ok":true}'}],
        )
    except (LLMResponseError, OSError, ValueError) as exc:
        tested = llm_settings.record_test_result(exc)
        return jsonify({"error": tested["message"], "metadata": llm_settings.read_metadata()}), 502
    llm_settings.record_test_result()
    return jsonify({"ok": True, "message": "连接成功", "metadata": llm_settings.read_metadata()})


@settings_bp.route("/api/settings/knowledge-tools", methods=["POST"])
def save_knowledge_tools():
    """仅暴露用户可理解的联网参考开关，不在 Web 层开放 MCP 连接配置。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "设置请求须为 JSON 对象"}), 400
    if "mcp" in data:
        return jsonify({"error": "当前设置页不支持修改高级连接配置"}), 400
    payload: dict[str, bool] = {}
    if "online_lookup" in data:
        if not isinstance(data["online_lookup"], bool):
            return jsonify({"error": "online_lookup 须为布尔值"}), 400
        payload["builtin_search"] = data["online_lookup"]
        payload["builtin_pages"] = data["online_lookup"]
    for key in ("builtin_search", "builtin_pages"):
        if key in data:
            if not isinstance(data[key], bool):
                return jsonify({"error": f"{key} 须为布尔值"}), 400
            payload[key] = data[key]
    try:
        saved = knowledge_tools.save_settings(payload)
    except (knowledge_tools.KnowledgeToolError, OSError):
        return jsonify({"error": "保存失败，请检查本机配置文件权限"}), 400
    online = bool(saved["builtin_search"] or saved["builtin_pages"])
    return jsonify(
        {
            "ok": True,
            "online_lookup": online,
            "settings": {
                "builtin_search": saved["builtin_search"],
                "builtin_pages": saved["builtin_pages"],
            },
        }
    )
