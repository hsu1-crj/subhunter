"""llm/trace.py 单测：追踪开关、落盘脱敏、失败也记账、写盘失败不影响调用。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from subhunter import config
from subhunter.llm import client, trace


def _ok_response(content: dict[str, Any]) -> Any:
    """最小 urlopen 返回对象（与 test_llm_client 同构，此处自带避免跨模块依赖）。"""

    class R:
        def __enter__(self) -> R:
            return self

        def __exit__(self, *a: object) -> None:
            pass

        def read(self) -> bytes:
            return json.dumps({"choices": [{"message": {"content": json.dumps(content)}}]}).encode()

    return R()


class _FakeUrllib:
    """按脚本回放响应/异常，并拦截 sleep 避免真实退避等待。"""

    def __init__(self, script: list[Any]) -> None:
        self.script = script
        self.calls: list[urllib.request.Request] = []
        self.sleeps: list[float] = []

    def urlopen(self, req: Any, timeout: int = 0) -> Any:
        self.calls.append(req)
        step = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        if isinstance(step, Exception):
            raise step
        return step

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)


@pytest.fixture()
def fake(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(script: list[Any]) -> _FakeUrllib:
        f = _FakeUrllib(script)
        monkeypatch.setattr(client.urllib.request, "urlopen", f.urlopen)
        monkeypatch.setattr(client.time, "sleep", f.sleep)
        return f

    return install


@pytest.fixture()
def trace_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """隔离追踪目录 + 清掉环境变量，保证测试互不串扰。"""
    d = tmp_path / "trace"
    monkeypatch.setenv(config.ENV_TRACE_DIR, str(d))
    monkeypatch.delenv(config.ENV_LLM_TRACE, raising=False)
    return d


def test_disabled_by_default(trace_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """默认关闭：不产生任何文件。"""
    assert not trace.enabled()
    rec = trace.begin("m", [{"role": "user", "content": "x"}])
    rec.succeeded({"canonical": "X"})
    rec.failed("boom")
    assert list(trace_dir.glob("*.jsonl")) == []


def test_marker_file_roundtrip(trace_dir: Path) -> None:
    assert trace.set_enabled(True) == trace.marker_path()
    assert trace.enabled() and trace.marker_path().exists()
    trace.set_enabled(False)
    assert not trace.enabled() and not trace.marker_path().exists()


def test_env_switch_single_shot(trace_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.ENV_LLM_TRACE, "1")
    assert trace.enabled()
    monkeypatch.setenv(config.ENV_LLM_TRACE, "0")
    assert not trace.enabled()


def test_scrub_masks_sensitive_text() -> None:
    """落盘前的二次脱敏：长数字串/手机号形态一律替换（红线 §1.3、§12）。"""
    digits = "2026" + "10190001234"  # 15 位订单号形态
    assert digits not in trace._scrub(f"订单 {digits} 已扣款")
    assert "*号*" in trace._scrub(f"订单 {digits} 已扣款")


def test_records_success_with_masked_request(trace_dir: Path, fake: Any) -> None:
    """成功调用写一条：ts/model/耗时/请求/响应齐全，响应侧敏感串已脱敏。"""
    f = fake([_ok_response({"canonical": "OpenAI", "memo": "订单 " + "2026" + "10190001234"})])
    trace.set_enabled(True)
    client.chat_json(
        "http://x/v1",
        "sk-secret",
        "m",
        [{"role": "user", "content": "商户原始串：OpenAI"}],
    )
    assert len(f.calls) == 1
    entries = trace.read_entries()
    assert len(entries) == 1
    e = entries[0]
    assert e["model"] == "m" and e["error"] is None
    assert e["messages"][0]["content"] == "商户原始串：OpenAI"
    assert e["response"]["canonical"] == "OpenAI"
    assert "202610190001234" not in json.dumps(entries, ensure_ascii=False)
    assert isinstance(e["duration_ms"], int)
    # api_key 绝不落盘
    assert "sk-secret" not in json.dumps(entries, ensure_ascii=False)


def test_trace_preserves_long_text_and_masks_errors(trace_dir: Path) -> None:
    trace.set_enabled(True)
    message = "x" * 9000 + "完整请求结尾"
    response = "y" * 9000 + "完整响应结尾"
    trace.begin("m", [{"role": "user", "content": message}]).succeeded({"text": response})
    phone = "1" + "3800000001"
    trace.begin("m", [{"role": "user", "content": "x"}]).failed(f"连接失败 {phone}")
    success, failure = trace.read_entries()
    assert success["messages"][0]["content"] == message
    assert success["response"]["text"] == response
    assert phone not in trace.log_path().read_text(encoding="utf-8")
    assert "*手机号*" in failure["error"]
    assert trace.log_path().stat().st_mode & 0o777 == 0o600


def test_records_failure_and_reraises(trace_dir: Path, fake: Any) -> None:
    err = urllib.error.HTTPError(None, 401, "unauthorized", None, None)  # type: ignore[arg-type]
    fake([err])
    trace.set_enabled(True)
    with pytest.raises(client.LLMResponseError):
        client.chat_json("http://x/v1", "k", "m", [{"role": "user", "content": "x"}])
    entries = trace.read_entries()
    assert len(entries) == 1
    assert entries[0]["response"] is None and "HTTP 401" in entries[0]["error"]


def test_write_failure_never_breaks_call(
    trace_dir: Path, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """观测尽力而为：写盘 OSError 不得影响 LLM 调用结果。"""
    fake([_ok_response({"canonical": "X", "category": "ai"})])

    def boom(_entry: dict[str, Any]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(trace, "_write", boom)
    trace.set_enabled(True)
    assert client.chat_json("http://x/v1", "k", "m", [{"role": "user", "content": "x"}]) == {
        "canonical": "X",
        "category": "ai",
    }


def test_read_entries_limit_and_bad_lines(trace_dir: Path) -> None:
    assert trace.read_entries() == []
    path = trace.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [json.dumps({"i": i}) for i in range(3)]
    path.write_text("\n".join(rows) + "\n{坏行\n", encoding="utf-8")
    assert [e["i"] for e in trace.read_entries()] == [0, 1, 2]
    assert [e["i"] for e in trace.read_entries(limit=2)] == [1, 2]
    assert trace.read_entries(date.today() - timedelta(days=1)) == []


def test_normalize_records_traceable_request(trace_dir: Path, fake: Any, tmp_path: Path) -> None:
    """P1-5 验收：开启 trace 后，归一调用留下的记录能回溯到原始请求。

    走真实链路 llm/normalize → client.llm_call_from_config → client.chat_json，
    仅 monkeypatch urllib 出网层（AGENTS.md §9：llm 一律 mock）。
    """
    from subhunter import db
    from subhunter.llm import normalize
    from subhunter.models import Txn

    fake([_ok_response({"canonical": "Figma", "category": "software"})])
    trace.set_enabled(True)
    cfg = config.Config(
        db_path=tmp_path / "t.db",
        llm_base_url="http://x/v1",
        llm_api_key="sk-test",
        llm_model="main-model",
        llm_model_cheap="cheap-model",  # 归一必须走 cheap（§6 路由）
    )
    conn = db.connect(cfg.db_path)
    txn = Txn(
        txn_id="N1",
        source="alipay",
        date=date(2026, 9, 1),
        amount_cents=1200,
        merchant_raw="FIGMA*SUBSCRIPTION",
        merchant_canonical=None,
    )
    db.insert_txns(conn, [txn])

    normalize.normalize_txns(conn, db.load_txns(conn), cfg)

    entries = trace.read_entries()
    assert len(entries) == 1
    entry = entries[-1]
    assert entry["model"] == "cheap-model"
    assert "FIGMA*SUBSCRIPTION" in entry["messages"][1]["content"]  # 原始请求可回溯


def test_normalize_records_cost_for_roi(fake: Any, tmp_path: Path) -> None:
    """Usage is recorded, but an unknown proxy's same-name model stays unpriced."""

    def _response_with_usage(content: dict[str, Any]) -> Any:
        """带 usage 字段的响应：成本记账只在端点报用量时发生。"""

        class R:
            def __enter__(self) -> R:
                return self

            def __exit__(self, *a: object) -> None:
                pass

            def read(self) -> bytes:
                return json.dumps(
                    {
                        "choices": [{"message": {"content": json.dumps(content)}}],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 30},
                    }
                ).encode()

        return R()

    from subhunter import db
    from subhunter.llm import normalize
    from subhunter.models import Txn

    fake([_response_with_usage({"canonical": "Figma", "category": "software"})])
    cfg = config.Config(
        db_path=tmp_path / "t.db",
        llm_base_url="http://x/v1",
        llm_api_key="sk-test",
        llm_model="main-model",
        llm_model_cheap="deepseek-flash",
    )
    conn = db.connect(cfg.db_path)
    db.insert_txns(
        conn,
        [Txn("N1", "alipay", date(2026, 9, 1), 1200, "FIGMA*SUBSCRIPTION", None)],
    )
    normalize.normalize_txns(conn, db.load_txns(conn), cfg)

    s = db.llm_cost_summary(conn)
    assert s["calls"] == 1 and s["prompt_tokens"] > 0
    assert s["unpriced_calls"] == 1  # Unknown proxy cannot inherit DeepSeek prices
    assert s["cost_micros"] == 0
    conn.close()


@pytest.mark.parametrize(
    "local_field", ["merchant_counterparty", "product_raw", "transaction_type", "direction"]
)
def test_local_transaction_evidence_never_enters_request_or_trace(
    local_field: str, trace_dir: Path, fake: Any, tmp_path: Path
) -> None:
    from subhunter import db
    from subhunter.llm import normalize
    from subhunter.models import Txn

    private_evidence = "合成私人对方甲_仅本地证据_" + local_field
    network = fake([_ok_response({"canonical": "Figma", "category": "software"})])
    trace.set_enabled(True)
    cfg = config.Config(
        db_path=tmp_path / "evidence.db",
        llm_base_url="http://x/v1",
        llm_api_key="sk-synthetic",
        llm_model="main",
        llm_model_cheap="cheap",
    )
    txn = Txn(
        txn_id="LOCAL-EVIDENCE",
        source="wechat",
        date=date(2026, 10, 1),
        amount_cents=1200,
        merchant_raw="FIGMA*SUBSCRIPTION",
        **{local_field: private_evidence},
    )
    conn = db.connect(cfg.db_path)
    try:
        db.insert_txns(conn, [txn])
        normalize.normalize_txns(conn, db.load_txns(conn), cfg)
        assert getattr(db.load_txns(conn)[0], local_field) == private_evidence
        request_body = json.loads(network.calls[0].data)
        assert request_body["messages"][1]["content"] == "商户原始串：FIGMA*SUBSCRIPTION"
        assert private_evidence not in json.dumps(request_body, ensure_ascii=False)
        entries = trace.read_entries()
        assert entries[0]["response"]["canonical"] == "Figma"
        assert private_evidence not in json.dumps(entries, ensure_ascii=False)
    finally:
        conn.close()
