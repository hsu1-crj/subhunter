"""LLM 成本记账测试：单价表、估算、ROI、db 聚合。全部 mock，不发真实请求。"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest

from subhunter import cli, db
from subhunter.config import Config
from subhunter.llm import costs
from subhunter.report import monthly_stats


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    return db.connect(tmp_path / "t.db")


def _cfg(tmp_path: Path) -> Config:
    return Config(
        db_path=tmp_path / "t.db",
        llm_base_url=None,
        llm_api_key=None,
        llm_model=None,
        llm_model_cheap=None,
    )


# ---- 单价与估算（红线 §1.5：int 运算，不经过 float）----


def test_price_table_known_models():
    deepseek = "https://api.deepseek.com/v1"
    glm = "https://open.bigmodel.cn/api/paas/v4"
    assert costs.price_for("deepseek-flash", deepseek) == costs._price("2", "8")
    assert costs.price_for("DeepSeek-Flash ", deepseek) is not None
    assert costs.price_for("glm-5.3", glm) == costs._price("8", "28")
    assert costs.price_for("glm-4.7", glm) is None  # Multiple billing tiers
    assert costs.price_for("glm-5.3", deepseek) is None
    assert costs.price_for("deepseek-flash", "https://proxy.invalid/v1") is None
    assert costs.price_for("deepseek-flash") is None


def test_unknown_model_is_unpriced():
    """Unlisted model and mismatched provider remain NULL, never guessed."""
    assert costs.price_for("mystery-model-9000", "https://api.deepseek.com") is None
    assert costs.estimate_micros("mystery-model-9000", 10**6, 10**6) is None


def test_estimate_uses_integer_micros():
    # DeepSeek peak uncached input 2 CNY/M; output 8 CNY/M.
    micros = costs.estimate_micros("deepseek-flash", 1000, 500, "https://api.deepseek.com")
    assert micros == 6000
    assert costs.format_micros(micros) == "0.006"


def test_format_micros_zero_and_large():
    assert costs.format_micros(0) == "0.00"
    assert costs.format_micros(1_234_567_890) == "1234.56789"


def test_env_override_beats_table(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SUBHUNTER_LLM_PRICE_INPUT", "10")
    monkeypatch.setenv("SUBHUNTER_LLM_PRICE_OUTPUT", "20")
    # 未收录模型也能通过环境变量计价
    micros = costs.estimate_micros("my-own-model", 1_000_000, 1_000_000)
    assert micros == 30_000_000  # 10 元 + 20 元 = 30 元


def test_env_override_partial_is_ignored(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SUBHUNTER_LLM_PRICE_INPUT", "10")
    monkeypatch.delenv("SUBHUNTER_LLM_PRICE_OUTPUT", raising=False)
    assert costs.price_for("my-own-model") is None  # 缺一项 = 未配置


def test_env_override_invalid_is_ignored(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SUBHUNTER_LLM_PRICE_INPUT", "abc")
    monkeypatch.setenv("SUBHUNTER_LLM_PRICE_OUTPUT", "1")
    assert costs.price_for("my-own-model") is None


def test_price_status_marks_stale_snapshot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(costs, "PRICE_CACHE", tmp_path / "missing.json")
    monkeypatch.setattr(costs, "SNAPSHOT_DATE", (date.today() - timedelta(days=91)).isoformat())
    status = costs.pricing_status("https://api.deepseek.com/v1", "deepseek-flash")
    assert status.stale and status.estimate
    assert status.source_url == costs.DEEPSEEK_SOURCE
    assert status.as_of == costs.SNAPSHOT_DATE
    invalid = "https://api.deepseek.com.evil.invalid"
    assert costs.pricing_status(invalid, "deepseek-flash").price is None


def test_bad_manual_prices_do_not_count_as_free(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SUBHUNTER_LLM_PRICE_INPUT", "NaN")
    monkeypatch.setenv("SUBHUNTER_LLM_PRICE_OUTPUT", "1")
    assert costs.price_for("unknown") is None
    monkeypatch.setenv("SUBHUNTER_LLM_PRICE_INPUT", "0.0000001")
    assert costs.price_for("unknown") is None


def test_refresh_prices_requires_complete_official_markdown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr(costs, "PRICE_CACHE", tmp_path / "prices.json")

    class Response:
        def __init__(self, url: str, content: bytes):
            self.url, self.content = url, content

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def geturl(self):
            return self.url

        def read(self, size: int):
            return self.content

    def fetch(request, timeout):
        assert timeout == 10
        assert request.full_url in costs.SOURCES.values()
        return Response(request.full_url, b"<html>changed</html>")

    monkeypatch.setattr(costs, "urlopen", fetch)
    with pytest.raises(ValueError, match="layout changed"):
        costs.refresh_prices()
    assert not costs.PRICE_CACHE.exists()


def test_refresh_prices_accepts_official_markdown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    cache = tmp_path / "prices.json"
    monkeypatch.setattr(costs, "PRICE_CACHE", cache)
    deepseek = "\n".join(
        (
            "# 模型 & 价格",
            "| 模型 | 模型 | 模型 | deepseek-flash(1) | deepseek-v4-pro |",
            "百万tokens输入",
            "| 价格(2) | 百万tokens输入 / （缓存未命中） | 高峰时段 | 3元 | 9元 |",
            "| 价格(2) | 百万tokens输出 | 高峰时段 | 9元 | 27元 |",
            "旧模型名 `deepseek-v4-flash`、`deepseek-v4-flash-vision-exp`",
        )
    )
    # The provider table must contain every recognized model before it can be cached.
    glm = "# API 定价\n元/百万 Tokens\n" + "\n".join(
        f"| {model} | 1M | {costs.format_micros(price.input_micros_per_mtok)} | "
        f"{costs.format_micros(price.output_micros_per_mtok)} | 0 | 0 |"
        for (provider, model), price in costs.PRICE_TABLE.items()
        if provider == "glm"
    )
    glm = glm.replace("| glm-5.3 | 1M | 8.00 | 28.00 |", "| glm-5.3 | 1M | 9 | 28.00 |")

    class Response:
        def __init__(self, url: str, text: str):
            self.url, self.text = url, text

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def geturl(self):
            return self.url

        def read(self, size: int):
            return self.text.encode("utf-8")

    def fetch(request, timeout):
        text = deepseek if request.full_url == costs.DEEPSEEK_SOURCE else glm
        return Response(request.full_url, text)

    monkeypatch.setattr(costs, "urlopen", fetch)
    assert costs.refresh_prices() == {
        "deepseek": date.today().isoformat(),
        "glm": date.today().isoformat(),
    }
    assert costs.price_for("deepseek-flash", "https://api.deepseek.com") == costs._price("3", "9")
    assert costs.price_for("glm-5.3", "https://open.bigmodel.cn/api/paas/v4") == costs._price(
        "9", "28"
    )


def test_invalid_cache_falls_back_to_bundle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    cache = tmp_path / "prices.json"
    monkeypatch.setattr(costs, "PRICE_CACHE", cache)
    cache.write_text(json.dumps({"schema": 1, "dates": {}, "prices": {}}), encoding="utf-8")
    assert costs.price_for("deepseek-flash", "https://api.deepseek.com") == costs._price("2", "8")


def test_cli_marks_estimate_and_source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys):
    cfg = Config(
        db_path=tmp_path / "t.db",
        llm_base_url="https://api.deepseek.com/v1",
        llm_api_key="test",
        llm_model="deepseek-flash",
        llm_model_cheap="deepseek-flash",
    )
    monkeypatch.setattr(costs, "PRICE_CACHE", tmp_path / "missing.json")
    conn = db.connect(cfg.db_path)
    db.record_llm_call(
        conn,
        model="deepseek-flash",
        purpose="normalize",
        prompt_tokens=1000,
        completion_tokens=500,
        cost_micros=6000,
    )
    conn.close()
    assert cli._cmd_cost(type("Args", (), {"month": None, "refresh_prices": False})(), cfg) == 0
    output = capsys.readouterr().out
    assert "已计价成本（估算）: 0.006 元" in output
    assert costs.DEEPSEEK_SOURCE in output
    assert "token 成本为估算值" in output


def test_cli_refresh_failure_keeps_previous_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
):
    def failed_refresh():
        raise ValueError("source changed")

    monkeypatch.setattr(costs, "refresh_prices", failed_refresh)
    result = cli._cmd_cost(
        type("Args", (), {"month": None, "refresh_prices": True})(), _cfg(tmp_path)
    )
    assert result == 1
    assert "继续使用本地快照" in capsys.readouterr().err


# ---- db 记录与聚合 ----


def test_record_and_summarize(conn: sqlite3.Connection):
    db.record_llm_call(
        conn,
        model="deepseek-flash",
        purpose="normalize",
        prompt_tokens=1000,
        completion_tokens=500,
        cost_micros=6000,
        called_at=date(2026, 10, 1),
    )
    db.record_llm_call(
        conn,
        model="mystery",
        purpose="normalize",
        prompt_tokens=100,
        completion_tokens=50,
        cost_micros=None,  # 未计价
        called_at=date(2026, 10, 2),
    )
    s = db.llm_cost_summary(conn)
    assert s["calls"] == 2
    assert s["prompt_tokens"] == 1100
    assert s["completion_tokens"] == 550
    assert s["cost_micros"] == 6000
    assert s["unpriced_calls"] == 1


def test_summary_month_scope(conn: sqlite3.Connection):
    db.record_llm_call(
        conn,
        model="m",
        purpose="p",
        prompt_tokens=1,
        completion_tokens=1,
        cost_micros=100,
        called_at=date(2026, 9, 30),
    )
    db.record_llm_call(
        conn,
        model="m",
        purpose="p",
        prompt_tokens=1,
        completion_tokens=1,
        cost_micros=200,
        called_at=date(2026, 10, 1),
    )
    assert db.llm_cost_summary(conn, "2026-09")["cost_micros"] == 100
    assert db.llm_cost_summary(conn, "2026-10")["cost_micros"] == 200


def test_unpriced_stored_as_null_not_zero(conn: sqlite3.Connection):
    """未计价必须存 NULL：存 0 会被当成免费，ROI 虚高。"""
    db.record_llm_call(
        conn,
        model="x",
        purpose="p",
        prompt_tokens=1,
        completion_tokens=1,
        cost_micros=None,
    )
    row = conn.execute("SELECT cost_micros FROM llm_calls").fetchone()
    assert row[0] is None


def test_monthly_grouping_skips_unpriced(conn: sqlite3.Connection):
    db.record_llm_call(
        conn,
        model="m",
        purpose="p",
        prompt_tokens=1,
        completion_tokens=1,
        cost_micros=1000,
        called_at=date(2026, 10, 5),
    )
    db.record_llm_call(
        conn,
        model="m",
        purpose="p",
        prompt_tokens=1,
        completion_tokens=1,
        cost_micros=None,
        called_at=date(2026, 10, 6),
    )
    assert db.llm_calls_by_month(conn) == [("2026-10", 1, 1000)]


# ---- monthly_stats / ROI ----


def _add_recovered_cancel(conn: sqlite3.Connection, monthly_cents: int) -> None:
    conn.execute(
        """INSERT INTO services (name, merchant_canonical, billing_period,
           amount_cents, status, first_seen, last_charged, price_history)
           VALUES ('已退订', 'Cancelled', 'monthly', ?, 'cancelled', '2026-09-01',
           '2026-09-01', '[]')""",
        (monthly_cents,),
    )
    conn.execute(
        """INSERT INTO decisions (service_id, action, decided_at, executed_at, status)
           VALUES (1, 'cancel', '2026-10-05', '2026-10-05', 'done')"""
    )
    conn.commit()


def test_monthly_stats_roi(conn: sqlite3.Connection):
    """ROI 用微元直接算：先截断成分会把成本压低，ROI 被放大几个数量级。"""
    _add_recovered_cancel(conn, 15500)  # 155 元/月
    micros = 27200  # 0.0272 元
    db.record_llm_call(
        conn,
        model="deepseek-flash",
        purpose="normalize",
        prompt_tokens=40 * 180,
        completion_tokens=40 * 40,
        cost_micros=micros,
        called_at=date(2026, 10, 5),
    )
    stats = monthly_stats(conn, "2026-10")
    assert stats.cost_cents == 2  # 0.0272 元 → 2 分（仅展示用）
    # 精确倍数：15500 分 * 10000 / 27200 = 5698x（若先截断成 2 分则会是 7750x）
    assert stats.roi_x == (15500 * 10_000) // 27200 == 5698
    assert stats.unpriced_calls == 0


def test_monthly_stats_roi_blocked_by_unpriced(conn: sqlite3.Connection):
    """有未计价调用 → ROI 不给结论（成本不可信）。"""
    _add_recovered_cancel(conn, 19900)
    db.record_llm_call(
        conn,
        model="mystery",
        purpose="normalize",
        prompt_tokens=1,
        completion_tokens=1,
        cost_micros=None,
    )
    stats = monthly_stats(conn, "2026-10")
    assert stats.roi_x is None


def test_monthly_stats_zero_cost_no_recovery(conn: sqlite3.Connection):
    stats = monthly_stats(conn)
    assert stats.recovered_cents == 0
    assert stats.calls == 0
    assert stats.cost_cents == 0
    assert stats.roi_x is None


# ---- client usage 回调 ----


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def read(self) -> bytes:
        import json

        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *a: object) -> None:
        pass


def test_client_passes_usage_to_sink(monkeypatch: pytest.MonkeyPatch):
    """chat_json 从响应提取 usage 并回调 on_usage（成本记账的入口）。"""
    from subhunter.llm import client

    payload = {
        "choices": [{"message": {"content": '{"canonical": "X", "category": "ai"}'}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }

    class FakeUrllib:
        def __init__(self) -> None:
            self.calls: list[object] = []

        def __call__(self, req: object, timeout: int) -> _FakeResponse:
            self.calls.append(req)
            return _FakeResponse(payload)

    fake = FakeUrllib()
    monkeypatch.setattr(client.urllib.request, "urlopen", fake)
    seen: list[tuple[str, int, int]] = []
    out = client.chat_json(
        "http://x/v1",
        "k",
        "deepseek-flash",
        [{"role": "user", "content": "x"}],
        on_usage=lambda m, p, c: seen.append((m, p, c)),
    )
    assert out == {"canonical": "X", "category": "ai"}
    assert seen == [("deepseek-flash", 100, 20)]


def test_client_without_usage_skips_sink(monkeypatch: pytest.MonkeyPatch):
    """端点不报 usage → 不回调（宁缺毋错）。"""
    from subhunter.llm import client

    payload = {"choices": [{"message": {"content": '{"canonical": "X", "category": "ai"}'}}]}

    monkeypatch.setattr(
        client.urllib.request,
        "urlopen",
        lambda req, timeout: _FakeResponse(payload),
    )
    seen: list[tuple[str, int, int]] = []
    client.chat_json(
        "http://x/v1",
        "k",
        "m",
        [{"role": "user", "content": "x"}],
        on_usage=lambda m, p, c: seen.append((m, p, c)),
    )
    assert seen == []


def test_cost_sink_records_via_client(monkeypatch: pytest.MonkeyPatch, conn: sqlite3.Connection):
    """Client usage sink binds model to the actual configured endpoint."""
    sink = costs.make_sink(conn, "normalize", "https://api.deepseek.com/v1")
    sink("deepseek-flash", 1000, 500)
    sink("glm-5.3", 1000, 500)
    s = db.llm_cost_summary(conn)
    assert s["calls"] == 2 and s["cost_micros"] == 6000
    assert s["unpriced_calls"] == 1


def test_sink_swallows_db_errors(conn: sqlite3.Connection):
    """记账失败不得拖垮 LLM 调用（观测尽力而为）。"""
    sink = costs.make_sink(conn, "normalize")
    conn.close()  # 关闭连接后写库必然失败
    sink("deepseek-flash", 10, 10)  # 不抛异常即通过
