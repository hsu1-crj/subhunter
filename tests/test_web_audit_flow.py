"""Consumer-visible import streaming, history and spending integration."""

import io
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest

pytest.importorskip("flask")
from subhunter import db
from subhunter.config import Config
from subhunter.models import Txn
from subhunter.web import create_app

HEADERS = {"X-Requested-With": "XMLHttpRequest"}


def test_upload_stream_records_history_and_audits_after_import(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "flow.db")})
    app = create_app(cfg)
    client = app.test_client()
    monkeypatch.setattr(
        "subhunter.importers.load",
        lambda *args: [
            Txn(
                "synth-1",
                "wechat",
                date(2001, 1, 1),
                1200,
                "午餐",
                merchant_counterparty="合成面馆",
            ),
            Txn(
                "synth-2",
                "wechat",
                date(2000, 12, 31),
                900,
                "早餐",
                merchant_counterparty="合成饼铺",
            ),
        ],
    )
    payload = {"files": (io.BytesIO(b"synthetic bill"), "bill.xlsx"), "audit_stream": "true"}
    response = client.post("/api/import", data=payload, headers=HEADERS)
    assert response.status_code == 200
    assert b'data-needs-audit="true"' in response.data
    stream = client.post("/api/audit/stream", headers=HEADERS)
    assert stream.status_code == 200
    assert b"event: item" in stream.data
    assert b"event: done" in stream.data
    assert b"event: error" not in stream.data
    again = client.post(
        "/api/import",
        data={
            "files": (io.BytesIO(b"synthetic bill"), "bill.xlsx"),
            "audit_stream": "true",
        },
        headers=HEADERS,
    )
    assert b'data-needs-audit="false"' in again.data
    conn = db.connect(cfg.db_path)
    records = db.load_import_history(conn)
    assert [(r["inserted"], r["skipped"]) for r in records] == [(0, 2), (2, 0)]
    assert len(db.load_txns(conn)) == 2
    conn.close()
    assert client.get("/imports").status_code == 200
    assert client.get("/settings").status_code == 200
    assert client.get("/merchant-knowledge").status_code == 404
    latest = client.get("/").get_data(as_text=True)
    assert "合成面馆" in latest and "合成饼铺" not in latest
    previous = client.get("/?month=2000-12").get_data(as_text=True)
    assert "合成饼铺" in previous and "合成面馆" not in previous


def test_audit_entry_points_return_busy_while_audit_is_running(tmp_path, monkeypatch):
    from subhunter.auditor import audit

    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "busy.db")})
    app = create_app(cfg)
    client = app.test_client()
    entered, release = threading.Event(), threading.Event()
    run_audit = audit.run_audit

    def hold_audit(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return run_audit(*args, **kwargs)

    def first_request():
        with app.test_client() as worker:
            return worker.post("/api/audit", headers=HEADERS)

    monkeypatch.setattr(audit, "run_audit", hold_audit)
    txn = Txn("synthetic", "wechat", date(2026, 10, 1), 1200, "午餐")
    monkeypatch.setattr("subhunter.importers.load", lambda *args: [txn])
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(first_request)
        try:
            assert entered.wait(5)
            assert client.post("/api/audit", headers=HEADERS).status_code == 409
            assert client.post("/api/audit/stream", headers=HEADERS).status_code == 409
            payload = {"files": (io.BytesIO(b"synthetic bill"), "bill.xlsx")}
            upload = client.post("/api/import", data=payload, headers=HEADERS)
            assert upload.status_code == 200 and b'data-needs-audit="true"' in upload.data
        finally:
            release.set()
        assert first.result().status_code == 200
    conn = db.connect(cfg.db_path)
    try:
        assert [t.key for t in db.load_txns(conn)] == [txn.key]
    finally:
        conn.close()


def test_audit_stream_releases_lock_after_error(tmp_path, monkeypatch):
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "error.db")})
    app = create_app(cfg)
    client = app.test_client()

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic audit failure")

    monkeypatch.setattr("subhunter.auditor.audit.run_audit", fail)
    response = client.post("/api/audit/stream", headers=HEADERS)
    assert response.status_code == 200
    assert b"event: error" in response.data
    lock = app.extensions["audit_lock"]
    assert lock.acquire(blocking=False)
    lock.release()


def test_optional_knowledge_settings_require_csrf_and_reject_mcp_web_config(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    app = create_app(Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "tools.db")}))
    client = app.test_client()
    assert client.post("/api/settings/knowledge-tools", json={}, headers=HEADERS).status_code == 403
    csrf_headers = {
        **HEADERS,
        "X-Subhunter-CSRF": app.config["SETTINGS_CSRF"],
    }
    response = client.post(
        "/api/settings/knowledge-tools",
        json={"online_lookup": True},
        headers=csrf_headers,
    )
    assert response.status_code == 200
    assert response.json["online_lookup"] is True
    assert response.json["settings"]["builtin_search"] is True
    assert response.json["settings"]["builtin_pages"] is True
    assert "mcp" not in response.json["settings"]

    off = client.post(
        "/api/settings/knowledge-tools",
        json={"online_lookup": False},
        headers=csrf_headers,
    )
    assert off.status_code == 200
    assert off.json["online_lookup"] is False
    assert off.json["settings"]["builtin_search"] is False

    # Web 层不再允许配置 MCP，且开发者商户调试接口已下线
    blocked = client.post(
        "/api/settings/knowledge-tools",
        json={"mcp": {"enabled": True, "url": "https://example.com/mcp"}},
        headers=csrf_headers,
    )
    assert blocked.status_code == 400
    assert client.get("/api/merchants/knowledge?name=合成私人姓名").status_code == 404
