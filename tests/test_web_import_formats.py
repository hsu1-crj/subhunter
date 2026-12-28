"""Browser upload routes accept only recognizable personal export formats."""

from __future__ import annotations

import io
import zipfile

import pytest

pytest.importorskip("flask")

from subhunter.config import Config
from subhunter.web import create_app
from tools.make_fixtures import make_all


def test_upload_zip_and_unpacked_formats_with_idempotency(tmp_path):
    paths = make_all(tmp_path / "fixtures")
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    client = create_app(cfg).test_client()
    headers = {"X-Requested-With": "XMLHttpRequest"}
    cases = [
        (paths["alipay_zip"].read_bytes(), "alipay.zip", "999999"),
        (paths["wechat_zip"].read_bytes(), "wechat.zip", "999999"),
    ]
    with zipfile.ZipFile(paths["alipay_zip"]) as archive:
        cases.append((archive.read(archive.namelist()[0], pwd=b"999999"), "alipay.csv", ""))
    with zipfile.ZipFile(paths["wechat_zip"]) as archive:
        cases.append((archive.read(archive.namelist()[0], pwd=b"999999"), "wechat.xlsx", ""))
    with zipfile.ZipFile(paths["wechat_csv"]) as archive:
        cases.append((archive.read(archive.namelist()[0], pwd=b"999999"), "wechat.csv", ""))
    for content, filename, password in cases:
        data = {"files": (io.BytesIO(content), filename), "password": password}
        result = client.post("/api/import", data=data, headers=headers)
        assert result.status_code == 200
        assert "新增交易" in result.get_data(as_text=True)
        again = client.post(
            "/api/import",
            data={"files": (io.BytesIO(content), filename), "password": password},
            headers=headers,
        )
        assert again.status_code == 200
        assert "0</span> 笔" in again.get_data(as_text=True)


def test_upload_errors_explain_format_and_password(tmp_path):
    paths = make_all(tmp_path / "fixtures")
    cfg = Config.from_env({"SUBHUNTER_DB_PATH": str(tmp_path / "web.db")})
    client = create_app(cfg).test_client()
    headers = {"X-Requested-With": "XMLHttpRequest"}
    for filename in ("receipt.pdf", "screenshot.png"):
        resp = client.post(
            "/api/import",
            data={"files": (io.BytesIO(b"not-a-bill"), filename)},
            headers=headers,
        )
        assert resp.status_code == 400
        assert "不支持图片、PDF" in resp.get_data(as_text=True)
    wrong = client.post(
        "/api/import",
        data={
            "files": (io.BytesIO(paths["alipay_zip"].read_bytes()), "bill.zip"),
            "password": "bad",
        },
        headers=headers,
    )
    assert wrong.status_code == 200
    assert "密码错误" in wrong.get_data(as_text=True)
    assert "开具记录" in wrong.get_data(as_text=True)
