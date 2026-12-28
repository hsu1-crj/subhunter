"""Tests must never load the user's saved credentials or knowledge tools."""

import pytest


@pytest.fixture(autouse=True)
def isolate_user_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SUBHUNTER_TRACE_DIR", str(tmp_path / "trace"))
    for name in (
        "SUBHUNTER_LLM_BASE_URL",
        "SUBHUNTER_LLM_API_KEY",
        "SUBHUNTER_LLM_MODEL",
        "SUBHUNTER_LLM_MODEL_CHEAP",
        "SUBHUNTER_LLM_TRACE",
    ):
        monkeypatch.delenv(name, raising=False)
