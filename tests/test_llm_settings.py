"""Persisted LLM settings and Web credential boundary."""

from __future__ import annotations

import json
import stat
from urllib.error import HTTPError, URLError

import pytest

from subhunter import llm_settings
from subhunter.config import Config


def test_settings_persist_with_env_override_and_clear(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    target = llm_settings.settings_path()
    llm_settings.save_settings(
        {
            "base_url": "https://api.example.test/v1",
            "model": "example-main",
            "model_cheap": "example-small",
            "api_key": "fake-secret-only-for-test",
        }
    )
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert Config.from_env().llm_configured
    assert Config.from_env().llm_api_key == "fake-secret-only-for-test"
    llm_settings.save_settings({"model": "replacement", "api_key": ""})
    assert Config.from_env().llm_model == "replacement"
    assert Config.from_env().llm_api_key == "fake-secret-only-for-test"
    monkeypatch.setenv("SUBHUNTER_LLM_MODEL", "env-model")
    assert Config.from_env().llm_model == "env-model"
    llm_settings.save_settings({}, clear_key=True)
    assert Config.from_env().llm_api_key is None
    assert Config.from_env().llm_configured is False


def test_settings_rejects_insecure_file_and_url(tmp_path):
    target = tmp_path / "llm.json"
    target.write_text(json.dumps({"api_key": "test"}), encoding="utf-8")
    target.chmod(0o644)
    with pytest.raises(ValueError, match="权限"):
        llm_settings.read_settings(target)
    target.chmod(0o600)
    with pytest.raises(ValueError, match="端点"):
        llm_settings.save_settings({"base_url": "https://user:secret@example.test/v1"}, path=target)
    assert llm_settings.read_settings(target)["api_key"] == "test"


def test_web_settings_key_never_echoed_and_audit_uses_saved_value(tmp_path, monkeypatch):
    pytest.importorskip("flask")
    from subhunter import web

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for name in ("SUBHUNTER_LLM_API_KEY", "SUBHUNTER_LLM_MODEL", "SUBHUNTER_LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "test.db")})
    app = web.create_app(cfg)
    client = app.test_client()
    token = app.config["SETTINGS_CSRF"]
    headers = {"X-Requested-With": "XMLHttpRequest", "X-Subhunter-CSRF": token}
    payload = {
        "base_url": "https://api.example.test/v1",
        "model": "test-model",
        "api_key": "fake-secret-xyz",
    }

    no_csrf = client.post(
        "/api/settings/llm", json=payload, headers={"X-Requested-With": "XMLHttpRequest"}
    )
    assert no_csrf.status_code == 403
    result = client.post("/api/settings/llm", json=payload, headers=headers)
    assert result.status_code == 200
    assert result.json["configured"] is True
    page = client.get("/settings").get_data(as_text=True)
    assert "fake-secret-xyz" not in page
    assert "fake-secret-xyz" not in result.get_data(as_text=True)
    if cfg.db_path.exists():
        assert b"fake-secret-xyz" not in cfg.db_path.read_bytes()

    observed = {}

    def record_config(conn, active_cfg):
        observed["key"] = active_cfg.llm_api_key

        class FakeResult:
            events = []
            services = []
            transitions = []

        return FakeResult()

    monkeypatch.setattr(web.audit, "run_audit", record_config)
    assert (
        client.post("/api/audit", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    )
    assert observed["key"] == "fake-secret-xyz"
    result = client.post("/api/settings/llm", json={"clear_key": True}, headers=headers)
    assert result.status_code == 200
    assert result.json["configured"] is False
    assert "fake-secret-xyz" not in client.get("/settings").get_data(as_text=True)


def test_web_settings_remote_access_forbidden(tmp_path, monkeypatch):
    pytest.importorskip("flask")
    from subhunter import web

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "test.db")})
    app = web.create_app(cfg, bind_host="0.0.0.0")
    client = app.test_client()
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "X-Subhunter-CSRF": app.config["SETTINGS_CSRF"],
    }
    response = client.post(
        "/api/settings/llm",
        json={"api_key": "fake-secret-xyz"},
        headers=headers,
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    )
    assert response.status_code == 403
    assert not llm_settings.settings_path().exists()
    assert "fake-secret-xyz" not in client.get("/settings").get_data(as_text=True)


def test_web_settings_rejects_foreign_host_header(tmp_path, monkeypatch):
    pytest.importorskip("flask")
    from subhunter import web

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "test.db")})
    app = web.create_app(cfg)
    client = app.test_client()
    headers = {
        "Host": "attacker.example",
        "X-Requested-With": "XMLHttpRequest",
        "X-Subhunter-CSRF": app.config["SETTINGS_CSRF"],
    }
    assert client.get("/settings", headers={"Host": "attacker.example"}).status_code == 403
    assert (
        client.post(
            "/api/settings/llm", json={"api_key": "fake-secret"}, headers=headers
        ).status_code
        == 403
    )
    assert not llm_settings.settings_path().exists()


def _fields(suffix="one"):
    return {
        "base_url": f"https://{suffix}.example.test/v1",
        "model": f"main-{suffix}",
        "model_cheap": f"cheap-{suffix}",
        "api_key": f"sk-synthetic-secret-{suffix}-1234",
    }


def test_legacy_settings_migrate_on_write_without_losing_credentials(tmp_path):
    target = tmp_path / "llm.json"
    original = _fields()
    target.write_text(json.dumps(original), encoding="utf-8")
    target.chmod(0o600)
    assert llm_settings.read_settings(target) == original
    metadata = llm_settings.read_metadata(target, env={})
    assert metadata["profiles"][0]["name"] == "默认配置"
    assert metadata["profiles"][0]["api_key_masked"] == "sk-*******1234"
    assert original["api_key"] not in json.dumps(metadata)
    # Reading is compatible and does not rewrite a user's legacy file.
    assert "profiles" not in json.loads(target.read_text(encoding="utf-8"))
    selected = llm_settings.save_settings({"model": "updated"}, path=target)
    document = json.loads(target.read_text(encoding="utf-8"))
    assert document["version"] == 2
    assert document["active_profile_id"] == selected == "legacy-default"
    assert llm_settings.read_settings(target)["api_key"] == original["api_key"]
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_named_profiles_switch_whole_endpoint_model_key_tuple(tmp_path):
    target = tmp_path / "llm.json"
    first = llm_settings.save_settings(_fields("first"), profile_name="工作", path=target)
    second = llm_settings.save_settings(
        _fields("second"), profile_id="", profile_name="个人", path=target
    )
    assert first != second
    assert llm_settings.read_settings(target) == _fields("second")
    llm_settings.activate_profile(first, path=target)
    assert llm_settings.read_settings(target) == _fields("first")
    metadata = llm_settings.read_metadata(target, env={})
    assert [p["active"] for p in metadata["profiles"]] == [True, False]
    assert metadata["effective"]["base_url"] == _fields("first")["base_url"]
    assert metadata["effective"]["model"] == "main-first"
    assert metadata["effective"]["configured"] is True


def test_duplicate_save_reuses_profile_and_rejects_conflicting_name(tmp_path):
    target = tmp_path / "llm.json"
    first = llm_settings.save_settings(_fields(), profile_name="Daily", path=target)
    assert (
        llm_settings.save_settings(
            _fields(), profile_id="", profile_name="Another name", path=target
        )
        == first
    )
    assert len(llm_settings.read_metadata(target, env={})["profiles"]) == 1
    with pytest.raises(ValueError, match="名称已存在"):
        llm_settings.save_settings(
            _fields("other"), profile_id="", profile_name="daily", path=target
        )
    assert llm_settings.read_settings(target) == _fields()
    assert (
        llm_settings.save_settings({"model": "renamed-model"}, profile_name="daily", path=target)
        == first
    )
    assert llm_settings.read_settings(target)["api_key"] == _fields()["api_key"]


def test_blank_new_key_never_inherits_another_profile_key(tmp_path):
    target = tmp_path / "llm.json"
    first = llm_settings.save_settings(_fields(), profile_name="First", path=target)
    second = llm_settings.save_settings(
        {"base_url": "https://local.example.test/v1", "model": "local", "api_key": ""},
        profile_id="",
        profile_name="Second",
        path=target,
    )
    assert first != second
    assert llm_settings.read_settings(target)["api_key"] == ""
    assert llm_settings.read_metadata(target, env={})["effective"]["configured"] is False


def test_clear_preserves_profile_and_delete_selects_remaining_profile(tmp_path):
    target = tmp_path / "llm.json"
    first = llm_settings.save_settings(_fields("first"), profile_name="First", path=target)
    second = llm_settings.save_settings(
        _fields("second"), profile_id="", profile_name="Second", path=target
    )
    llm_settings.save_settings({}, profile_id=first, clear_key=True, path=target)
    assert llm_settings.read_settings(target) == {**_fields("first"), "api_key": ""}
    assert len(llm_settings.read_metadata(target, env={})["profiles"]) == 2
    llm_settings.delete_profile(first, path=target)
    assert llm_settings.read_metadata(target, env={})["active_profile_id"] == second
    assert llm_settings.read_settings(target) == _fields("second")
    llm_settings.delete_profile(second, path=target)
    assert llm_settings.read_settings(target) == {}
    assert llm_settings.read_metadata(target, env={})["profiles"] == []


@pytest.mark.parametrize("operation", ["save", "activate", "delete"])
def test_unknown_profile_is_rejected_without_changing_saved_settings(tmp_path, operation):
    target = tmp_path / "llm.json"
    llm_settings.save_settings(_fields(), path=target)
    with pytest.raises(ValueError, match="不存在"):
        if operation == "save":
            llm_settings.save_settings({}, profile_id="missing", path=target)
        elif operation == "activate":
            llm_settings.activate_profile("missing", path=target)
        else:
            llm_settings.delete_profile("missing", path=target)
    assert llm_settings.read_settings(target) == _fields()


def test_metadata_masks_environment_key_and_explains_field_precedence(tmp_path):
    target = tmp_path / "llm.json"
    llm_settings.save_settings(_fields(), profile_name="Saved", path=target)
    env_key = _fields("environment")["api_key"]
    env = {"SUBHUNTER_LLM_API_KEY": env_key, "SUBHUNTER_LLM_MODEL": "env-model"}
    metadata = llm_settings.read_metadata(target, env=env)
    serialized = json.dumps(metadata)
    assert env_key not in serialized
    assert _fields()["api_key"] not in serialized
    assert metadata["env_key_masked"] == "sk-*******1234"
    assert metadata["effective"]["api_key_masked"] == "sk-*******1234"
    assert metadata["profiles"][0]["api_key_masked"] == "sk-*******1234"
    assert metadata["field_sources"]["api_key"] == "环境变量"
    assert metadata["field_sources"]["base_url"] == "本机文件"
    assert metadata["effective"]["model"] == "env-model"
    assert metadata["effective"]["model_cheap"] == "cheap-one"
    llm_settings.save_settings({}, clear_key=True, path=target)
    assert llm_settings.read_metadata(target, env=env)["effective"]["configured"] is True


@pytest.mark.parametrize("key", ["a", "ab", "abc", "abcd"])
def test_short_key_is_never_displayed_in_full(key):
    assert llm_settings.mask_key(key) == "sk-*******"


def test_test_results_are_standardized_persistent_and_invalidated_on_change(tmp_path):
    target = tmp_path / "llm.json"
    selected = llm_settings.save_settings(_fields(), path=target)
    secret_error = RuntimeError("upstream echoed sk-synthetic-secret-one-1234")
    secret_error.__cause__ = HTTPError("https://example.test", 401, "secret body", {}, None)
    outcome = llm_settings.record_test_result(secret_error, path=target, env={})
    assert outcome["status"] == "error"
    assert outcome["error_category"] == "authentication"
    assert "sk-synthetic" not in json.dumps(outcome)
    persisted = json.loads(target.read_text(encoding="utf-8"))
    assert "upstream echoed" not in json.dumps(persisted)
    assert "secret body" not in json.dumps(persisted)
    metadata = llm_settings.read_metadata(target, env={})
    assert metadata["profiles"][0]["test"]["error_category"] == "authentication"
    assert metadata["effective"]["test"]["checked_at"]
    llm_settings.record_test_result(path=target, env={})
    llm_settings.save_settings({}, profile_id=selected, profile_name="Renamed", path=target)
    assert llm_settings.read_metadata(target, env={})["effective"]["test"]["status"] == "success"
    llm_settings.save_settings({"model": "different"}, path=target)
    assert llm_settings.read_metadata(target, env={})["effective"]["test"]["status"] == "untested"


def test_environment_tests_do_not_mark_local_profile_successful(tmp_path):
    target = tmp_path / "llm.json"
    llm_settings.save_settings(_fields(), path=target)
    env_key = _fields("environment")["api_key"]
    env = {"SUBHUNTER_LLM_API_KEY": env_key}
    llm_settings.record_test_result(path=target, env=env)
    metadata = llm_settings.read_metadata(target, env=env)
    assert metadata["effective"]["test"]["status"] == "success"
    assert metadata["profiles"][0]["test"]["status"] == "untested"
    other_env = {"SUBHUNTER_LLM_API_KEY": _fields("different-environment")["api_key"]}
    assert (
        llm_settings.read_metadata(target, env=other_env)["effective"]["test"]["status"]
        == "untested"
    )
    assert llm_settings.read_metadata(target, env={})["effective"]["test"]["status"] == "untested"
    assert env_key not in target.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("error", "category"),
    [
        (HTTPError("https://example.test", 429, "private", {}, None), "rate_limit"),
        (HTTPError("https://example.test", 503, "private", {}, None), "server"),
        (HTTPError("https://example.test", 404, "private", {}, None), "http"),
        (URLError("private"), "network"),
        (URLError(TimeoutError("private")), "timeout"),
        (TimeoutError("private"), "timeout"),
        (ValueError("private"), "configuration"),
        (RuntimeError("private"), "request"),
    ],
)
def test_connection_error_categories_never_depend_on_error_text(error, category):
    assert llm_settings.error_category(error) == category


def test_web_profile_actions_and_failed_test_return_safe_metadata(tmp_path, monkeypatch):
    pytest.importorskip("flask")
    from subhunter import web
    from subhunter.llm import client as llm_client

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for field in llm_settings.FIELDS:
        monkeypatch.delenv(f"SUBHUNTER_LLM_{field.upper()}", raising=False)
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "test.db")})
    app = web.create_app(cfg)
    client = app.test_client()
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "X-Subhunter-CSRF": app.config["SETTINGS_CSRF"],
    }
    first = client.post(
        "/api/settings/llm",
        json={"action": "save", "profile_id": "", "profile_name": "First", **_fields("first")},
        headers=headers,
    )
    assert first.status_code == 200
    first_id = first.json["metadata"]["active_profile_id"]
    second = client.post(
        "/api/settings/llm",
        json={"action": "save", "profile_id": "", "profile_name": "Second", **_fields("second")},
        headers=headers,
    )
    assert second.status_code == 200
    assert len(second.json["metadata"]["profiles"]) == 2
    switched = client.post(
        "/api/settings/llm", json={"action": "activate", "profile_id": first_id}, headers=headers
    )
    assert switched.status_code == 200
    assert app.config["CONFIG"].llm_base_url == _fields("first")["base_url"]
    assert app.config["CONFIG"].llm_model == "main-first"
    assert app.config["CONFIG"].llm_api_key == _fields("first")["api_key"]

    def fail_connection(*args, **kwargs):
        raise HTTPError("https://example.test", 401, _fields("first")["api_key"], {}, None)

    monkeypatch.setattr(llm_client, "chat_json", fail_connection)
    failed = client.post("/api/settings/llm/test", json={}, headers=headers)
    assert failed.status_code == 502
    assert _fields("first")["api_key"] not in failed.get_data(as_text=True)
    assert failed.json["metadata"]["effective"]["test"]["error_category"] == "authentication"
    page = client.get("/settings").get_data(as_text=True)
    assert "sk-*******1234" in page
    assert _fields("first")["api_key"] not in page
    assert _fields("second")["api_key"] not in page
    assert "authentication" in page
    assert "First" in page and "Second" in page
    assert 'id="llm-profile"' in page
    assert 'href="/merchant-knowledge"' not in page
    cleared = client.post(
        "/api/settings/llm", json={"action": "clear", "profile_id": first_id}, headers=headers
    )
    assert cleared.status_code == 200
    assert len(cleared.json["metadata"]["profiles"]) == 2
    assert cleared.json["metadata"]["effective"]["configured"] is False
    deleted = client.post(
        "/api/settings/llm", json={"action": "delete", "profile_id": first_id}, headers=headers
    )
    assert deleted.status_code == 200
    assert len(deleted.json["metadata"]["profiles"]) == 1
    assert deleted.json["metadata"]["effective"]["model"] == "main-second"
