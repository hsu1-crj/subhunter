"""Local named LLM credentials; only masked metadata may reach the Web UI."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from uuid import uuid4

FIELDS = ("base_url", "model", "model_cheap", "api_key")
_ENV = {field: f"SUBHUNTER_LLM_{field.upper()}" for field in FIELDS}
_TEST_MESSAGES = {
    "": "尚未测试",
    "authentication": "认证失败，请检查密钥及端点权限",
    "rate_limit": "请求受限，请稍后重试或检查额度",
    "server": "服务端异常，请稍后重试",
    "http": "接口请求失败，请检查端点与模型",
    "timeout": "连接超时，请检查网络与端点",
    "network": "无法连接，请检查网络与端点",
    "response": "响应格式无效，请确认模型支持 JSON mode",
    "configuration": "配置不完整或无效，请检查端点、模型与密钥",
    "request": "连接失败，请检查端点、模型与密钥后重试",
}


def settings_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home / "subhunter" / "llm.json"


def _untested() -> dict[str, str]:
    return {"status": "untested", "error_category": "", "checked_at": ""}


def _read_test(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return _untested()
    status = value.get("status")
    category = value.get("error_category", "")
    checked = value.get("checked_at", "")
    if (
        status not in ("untested", "success", "error")
        or not isinstance(category, str)
        or category not in _TEST_MESSAGES
        or not isinstance(checked, str)
    ):
        raise ValueError("LLM 测试状态格式无效")
    # Discard unknown fields, especially upstream error text.
    return {"status": status, "error_category": category, "checked_at": checked}


def _validate_fields(fields: dict[str, str]) -> None:
    if any(not isinstance(value, str) or len(value) > 4096 for value in fields.values()):
        raise ValueError("LLM 配置项须为不超过 4096 字符的文本")
    endpoint = fields["base_url"]
    if endpoint:
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or "@" in parsed.netloc
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("端点须为无凭据、无查询参数的 http(s) URL")


def _read_document(target: Path) -> dict[str, Any]:
    if target.is_symlink():
        raise ValueError("LLM 配置文件权限不安全：请移除符号链接并设置权限为 600")
    if not target.exists():
        return {"version": 2, "active_profile_id": "", "profiles": []}
    if target.stat().st_mode & 0o077:
        raise ValueError("LLM 配置文件权限不安全：请移除符号链接并设置权限为 600")
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("LLM 配置文件格式无效，请检查本机配置文件")
    if "profiles" not in data:
        if any(not isinstance(data.get(key, ""), str) for key in FIELDS):
            raise ValueError("LLM 配置文件格式无效，请检查本机配置文件")
        fields = {key: data.get(key, "") for key in FIELDS}
        _validate_fields(fields)
        if not any(fields.values()):
            return {"version": 2, "active_profile_id": "", "profiles": []}
        return {
            "version": 2,
            "active_profile_id": "legacy-default",
            "profiles": [
                {"id": "legacy-default", "name": "默认配置", **fields, "test": _untested()}
            ],
        }
    if data.get("version") != 2 or not isinstance(data["profiles"], list):
        raise ValueError("LLM 配置文件版本或格式无效")
    profiles = []
    ids: set[str] = set()
    names: set[str] = set()
    for raw in data["profiles"]:
        if not isinstance(raw, dict):
            raise ValueError("LLM 命名配置格式无效")
        profile_id, name = raw.get("id"), raw.get("name")
        if (
            not isinstance(profile_id, str)
            or not profile_id
            or len(profile_id) > 128
            or profile_id in ids
            or not isinstance(name, str)
            or not name.strip()
            or len(name) > 80
            or name.casefold() in names
            or any(not isinstance(raw.get(key, ""), str) for key in FIELDS)
        ):
            raise ValueError("LLM 命名配置格式无效")
        fields = {key: raw.get(key, "") for key in FIELDS}
        _validate_fields(fields)
        profiles.append(
            {"id": profile_id, "name": name, **fields, "test": _read_test(raw.get("test"))}
        )
        ids.add(profile_id)
        names.add(name.casefold())
    active = data.get("active_profile_id", "")
    if not isinstance(active, str) or (active and active not in ids) or (profiles and not active):
        raise ValueError("LLM 当前命名配置无效")
    result = {"version": 2, "active_profile_id": active, "profiles": profiles}
    env_test = data.get("environment_test")
    if isinstance(env_test, dict) and isinstance(env_test.get("fingerprint"), str):
        result["environment_test"] = {
            "fingerprint": env_test["fingerprint"],
            **_read_test(env_test),
        }
    return result


def _profile(document: dict[str, Any], profile_id: str | None = None) -> dict[str, Any] | None:
    selected = document["active_profile_id"] if profile_id is None else profile_id
    for profile in document["profiles"]:
        if profile["id"] == selected:
            return profile
    if selected:
        raise ValueError("所选命名配置不存在，请刷新后重试")
    return None


def read_settings(path: Path | None = None) -> dict[str, str]:
    """Return the active profile's flat FIELDS for Config; never send this to a client."""
    selected = _profile(_read_document(path or settings_path()))
    return {key: selected[key] for key in FIELDS} if selected else {}


def _write_document(target: Path, document: dict[str, Any]) -> None:
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.parent.is_symlink():
        raise ValueError("LLM 配置目录不能是符号链接")
    os.chmod(target.parent, 0o700)
    fd, name = tempfile.mkstemp(prefix=".llm-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(name, 0o600)
        os.replace(name, target)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def save_settings(
    fields: dict[str, str],
    *,
    profile_id: str | None = None,
    profile_name: str | None = None,
    clear_key: bool = False,
    path: Path | None = None,
) -> str:
    """Save and activate a profile. None edits active; an empty id explicitly creates one.

    Empty keys retain the selected profile's credential. clear_key erases only that
    credential. Identical settings reuse their existing profile rather than duplicate it.
    """
    target = path or settings_path()
    document = _read_document(target)
    if profile_id is not None and not isinstance(profile_id, str):
        raise ValueError("profile_id 须为文本")
    if profile_name is not None and not isinstance(profile_name, str):
        raise ValueError("配置名称须为文本")
    if not isinstance(clear_key, bool):
        raise ValueError("clear_key 须为布尔值")
    if any(not isinstance(fields[key], str) for key in FIELDS if key in fields):
        raise ValueError("LLM 配置项须为文本")
    current = _profile(document, profile_id)
    # A name alone can select an existing profile; this also makes repeat saves idempotent.
    if profile_id is None and profile_name:
        current = next(
            (
                p
                for p in document["profiles"]
                if p["name"].casefold() == profile_name.strip().casefold()
            ),
            None,
        )
    name = (
        profile_name if profile_name is not None else (current or {}).get("name", "默认配置")
    ).strip()
    if not name or len(name) > 80:
        raise ValueError("配置名称须为 1 至 80 个字符")
    updated = {key: fields.get(key, (current or {}).get(key, "")).strip() for key in FIELDS}
    if not fields.get("api_key", "").strip():
        updated["api_key"] = (current or {}).get("api_key", "")
    if clear_key:
        updated["api_key"] = ""
    _validate_fields(updated)
    for other in document["profiles"]:
        if current and other["id"] == current["id"]:
            continue
        if not clear_key and all(other[key] == updated[key] for key in FIELDS):
            if current is not None:
                raise ValueError("相同配置已存在，请选择已有配置；未修改当前配置")
            document["active_profile_id"] = other["id"]
            _write_document(target, document)
            return other["id"]
        if other["name"].casefold() == name.casefold():
            raise ValueError("配置名称已存在，请选择该配置编辑或使用其他名称")
    if current is None:
        current = {"id": uuid4().hex, "name": name, **updated, "test": _untested()}
        document["profiles"].append(current)
    else:
        if any(current[key] != updated[key] for key in FIELDS):
            current["test"] = _untested()
        current.update(name=name, **updated)
    document["active_profile_id"] = current["id"]
    _write_document(target, document)
    return current["id"]


def activate_profile(profile_id: str, *, path: Path | None = None) -> None:
    """Activate the complete saved endpoint/model/key tuple without editing it."""
    target = path or settings_path()
    document = _read_document(target)
    if not profile_id or _profile(document, profile_id) is None:
        raise ValueError("请选择已保存的命名配置")
    document["active_profile_id"] = profile_id
    _write_document(target, document)


def delete_profile(profile_id: str, *, path: Path | None = None) -> None:
    """Delete a profile and its key; activate the first remaining profile if needed."""
    target = path or settings_path()
    document = _read_document(target)
    if not profile_id or _profile(document, profile_id) is None:
        raise ValueError("请选择要删除的命名配置")
    document["profiles"] = [p for p in document["profiles"] if p["id"] != profile_id]
    if document["active_profile_id"] == profile_id:
        document["active_profile_id"] = (
            document["profiles"][0]["id"] if document["profiles"] else ""
        )
    _write_document(target, document)


def mask_key(key: str) -> str:
    """Display only a fixed mask and the final four characters of longer keys."""
    return "sk-*******" + (key[-4:] if len(key) > 4 else "") if key else ""


def _effective(document: dict[str, Any], env: Mapping[str, str]) -> dict[str, str]:
    current = _profile(document) or {}
    effective = {key: env.get(_ENV[key], "").strip() or current.get(key, "") for key in FIELDS}
    effective["model_cheap"] = effective["model_cheap"] or effective["model"]
    return effective


def _fingerprint(fields: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode("utf-8")).hexdigest()


def _test_metadata(test: dict[str, str]) -> dict[str, str]:
    return {
        **test,
        "message": "连接成功"
        if test["status"] == "success"
        else _TEST_MESSAGES[test["error_category"]],
    }


def read_metadata(
    path: Path | None = None, *, env: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Return client-safe profiles and effective status; never returns a full API key."""
    document = _read_document(path or settings_path())
    environment = os.environ if env is None else env
    active = _profile(document) or {}
    effective = _effective(document, environment)
    overridden = [key for key in FIELDS if environment.get(_ENV[key], "").strip()]
    test = active.get("test", _untested())
    if overridden:
        recorded = document.get("environment_test", {})
        test = (
            _read_test(recorded)
            if recorded.get("fingerprint") == _fingerprint(effective)
            else _untested()
        )
    sources = {
        key: "环境变量" if key in overridden else "本机文件" if active.get(key) else "未配置"
        for key in FIELDS
    }
    if not effective["model_cheap"]:
        sources["model_cheap"] = "未配置"
    elif sources["model_cheap"] == "未配置":
        sources["model_cheap"] = "跟随主模型"
    profiles = [
        {
            "id": profile["id"],
            "name": profile["name"],
            **{key: profile[key] for key in FIELDS if key != "api_key"},
            "api_key_masked": mask_key(profile["api_key"]),
            "has_key": bool(profile["api_key"]),
            "active": profile["id"] == document["active_profile_id"],
            "test": _test_metadata(profile["test"]),
        }
        for profile in document["profiles"]
    ]
    return {
        "profiles": profiles,
        "active_profile_id": document["active_profile_id"],
        "environment_overrides": overridden,
        "env_key_masked": mask_key(environment.get(_ENV["api_key"], "").strip()),
        "field_sources": sources,
        "effective": {
            **{key: effective[key] for key in FIELDS if key != "api_key"},
            "api_key_masked": mask_key(effective["api_key"]),
            "configured": all(effective[key] for key in ("base_url", "model", "api_key")),
            "test": _test_metadata(test),
        },
    }


def error_category(error: BaseException) -> str:
    """Classify exception types/HTTP codes, without inspecting or storing error text."""
    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, HTTPError):
            if cause.code in (401, 403):
                return "authentication"
            if cause.code == 429:
                return "rate_limit"
            return "server" if cause.code >= 500 else "http"
        if isinstance(cause, TimeoutError):
            return "timeout"
        if isinstance(cause, URLError):
            return "timeout" if isinstance(cause.reason, TimeoutError) else "network"
        if isinstance(cause, (json.JSONDecodeError, TypeError, KeyError)):
            return "response"
        if isinstance(cause, OSError):
            return "network"
        cause = cause.__cause__ or cause.__context__
    return "configuration" if isinstance(error, ValueError) else "request"


def record_test_result(
    error: BaseException | None = None,
    *,
    profile_id: str | None = None,
    path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Record a test of the active effective config, or an explicit saved local profile.

    Omit profile_id when testing Config.from_env(): environment overrides then get
    their own fingerprinted result, never a misleading success on a saved profile.
    """
    target = path or settings_path()
    document = _read_document(target)
    environment = os.environ if env is None else env
    test = {
        "status": "success" if error is None else "error",
        "error_category": error_category(error) if error is not None else "",
        "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if profile_id is None and any(environment.get(name, "").strip() for name in _ENV.values()):
        document["environment_test"] = {
            "fingerprint": _fingerprint(_effective(document, environment)),
            **test,
        }
    else:
        profile = _profile(document, profile_id)
        if profile is None:
            raise ValueError("请先保存命名配置或设置环境变量")
        profile["test"] = test
    _write_document(target, document)
    return _test_metadata(test)
