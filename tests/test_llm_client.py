"""client.py 单测：monkeypatch 假 urllib，绝不发真实网络请求。"""

from __future__ import annotations

import json
import urllib.error
from typing import Any

import pytest

from subhunter.llm import client


def _ok_response(content: dict[str, Any]) -> Any:
    """构造一个最小 urlopen 返回对象。"""

    class R:
        def __enter__(self) -> R:
            return self

        def __exit__(self, *a: object) -> None:
            pass

        def read(self) -> bytes:
            return json.dumps({"choices": [{"message": {"content": json.dumps(content)}}]}).encode()

    return R()


class FakeUrllib:
    """记录调用并按脚本回放响应/异常；同时拦截 sleep 避免真实退避等待。"""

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


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(script: list[Any]) -> FakeUrllib:
        f = FakeUrllib(script)
        monkeypatch.setattr(client.urllib.request, "urlopen", f.urlopen)
        monkeypatch.setattr(client.time, "sleep", f.sleep)
        return f

    return install


def _messages() -> list[dict[str, str]]:
    return [{"role": "user", "content": "商户原始串：OpenAI"}]


def test_success_first_try(fake: Any) -> None:
    f = fake([_ok_response({"canonical": "OpenAI", "category": "ai"})])
    out = client.chat_json("http://x/v1", "sk-test", "m", _messages())
    assert out == {"canonical": "OpenAI", "category": "ai"}
    assert len(f.calls) == 1
    assert f.sleeps == []


def test_request_shape(fake: Any) -> None:
    f = fake([_ok_response({"canonical": "X", "category": "other"})])
    client.chat_json("http://x/v1/", "sk-test", "m", _messages())
    req = f.calls[0]
    assert req.full_url == "http://x/v1/chat/completions"
    assert req.get_header("Authorization") == "Bearer sk-test"
    body = json.loads(req.data.decode())
    assert body["response_format"] == {"type": "json_object"}
    assert body["model"] == "m"


def test_429_then_success(fake: Any) -> None:
    f = fake(
        [
            urllib.error.HTTPError(None, 429, "Too Many Requests", None, None),  # type: ignore[arg-type]
            _ok_response({"canonical": "X", "category": "other"}),
        ]
    )
    out = client.chat_json("http://x/v1", "k", "m", _messages())
    assert out["canonical"] == "X"
    assert len(f.calls) == 2
    assert f.sleeps == [1]  # 指数退避第一步


def test_backoff_schedule_5xx(fake: Any) -> None:
    err = urllib.error.HTTPError(None, 503, "unavailable", None, None)  # type: ignore[arg-type]
    f = fake([err, err, err, _ok_response({"canonical": "X", "category": "other"})])
    client.chat_json("http://x/v1", "k", "m", _messages())
    assert f.sleeps == [1, 2, 4]


def test_retry_exhausted_raises(fake: Any) -> None:
    err = urllib.error.HTTPError(None, 500, "oops", None, None)  # type: ignore[arg-type]
    f = fake([err, err, err, err])
    with pytest.raises(client.LLMResponseError, match="HTTP 500"):
        client.chat_json("http://x/v1", "k", "m", _messages())
    assert len(f.calls) == 4  # 首发 + 3 次重试
    assert f.sleeps == [1, 2, 4]


def test_urlerror_retries_then_raises(fake: Any) -> None:
    f = fake([urllib.error.URLError("conn refused")] * 4)
    with pytest.raises(client.LLMResponseError, match="无法连接"):
        client.chat_json("http://x/v1", "k", "m", _messages())
    assert f.sleeps == [1, 2, 4]


def test_401_no_retry(fake: Any) -> None:
    err = urllib.error.HTTPError(None, 401, "unauthorized", None, None)  # type: ignore[arg-type]
    f = fake([err])
    with pytest.raises(client.LLMResponseError, match="HTTP 401"):
        client.chat_json("http://x/v1", "k", "m", _messages())
    assert len(f.calls) == 1
    assert f.sleeps == []


def test_bad_json_content_raises(fake: Any) -> None:
    class R:
        def __enter__(self) -> R:
            return self

        def __exit__(self, *a: object) -> None:
            pass

        def read(self) -> bytes:
            return json.dumps({"choices": [{"message": {"content": "不是JSON"}}]}).encode()

    f = fake([R()])
    with pytest.raises(client.LLMResponseError, match="不是合法 JSON"):
        client.chat_json("http://x/v1", "k", "m", _messages())
    assert f.sleeps == []


def test_llm_call_from_config_not_configured() -> None:
    from subhunter import config

    cfg = config.Config.from_env({"SUBHUNTER_DB_PATH": "/tmp/does-not-matter.db"})
    assert not cfg.llm_configured
    from subhunter.config import LLMNotConfiguredError

    with pytest.raises(LLMNotConfiguredError):
        client.llm_call_from_config(cfg)


def test_unsafe_request_blocked_before_network(fake: Any) -> None:
    """红线 §1.3 运行时兜底：请求体含禁止字段 → UnsafeRequestError，零网络调用。"""
    f = fake([_ok_response({"canonical": "X", "category": "ai"})])  # 若出网会"成功"
    with pytest.raises(client.UnsafeRequestError) as ei:
        client.chat_json(
            "http://x/v1", "k", "m", [{"role": "user", "content": "手机号 13812345678 收款"}]
        )
    assert "*手机号*" in str(ei.value)
    assert f.calls == [] and f.sleeps == []  # 未出网、未重试


def test_on_retry_callback_fires_with_attempt_and_delay(fake: Any) -> None:
    """issue #12：每次退避等待前触发 on_retry(attempt, delay)，参数从 1 起且对齐 sleep 序列。"""
    err = urllib.error.HTTPError(None, 503, "unavailable", None, None)  # type: ignore[arg-type]
    f = fake([err] * 4)  # 3 次重试全部失败
    retries: list[tuple[int, int]] = []
    with pytest.raises(client.LLMResponseError):
        client.chat_json(
            "http://x/v1", "k", "m", _messages(), on_retry=lambda a, d: retries.append((a, d))
        )
    assert retries == [(1, 1), (2, 2), (3, 4)]  # 次数与 (attempt, delay) 全对齐
    assert f.sleeps == [1, 2, 4]  # 重试策略本身不变（红线：不改 1/2/4s、3 次）


def test_on_retry_urlerror_path(fake: Any) -> None:
    """URLError（不可达端点）路径同样触发 on_retry——Web SSE 进度依赖它。"""
    f = fake(
        [
            urllib.error.URLError("conn refused"),
            _ok_response({"canonical": "X", "category": "ai"}),
        ]
    )
    retries: list[tuple[int, int]] = []
    out = client.chat_json(
        "http://x/v1", "k", "m", _messages(), on_retry=lambda a, d: retries.append((a, d))
    )
    assert out == {"canonical": "X", "category": "ai"}
    assert retries == [(1, 1)]
    assert f.sleeps == [1]


def test_on_retry_none_keeps_callers_unchanged(fake: Any) -> None:
    """默认 None：现有调用方行为不变（不触发任何回调路径）。"""
    f = fake(
        [urllib.error.URLError("conn refused"), _ok_response({"canonical": "X", "category": "ai"})]
    )
    out = client.chat_json("http://x/v1", "k", "m", _messages())
    assert out == {"canonical": "X", "category": "ai"}
    assert f.sleeps == [1]


def test_on_retry_callback_exception_is_swallowed(fake: Any) -> None:
    """回调抛异常只吞掉，不拖垮重试主流程。"""
    err = urllib.error.URLError("conn refused")
    f = fake([err, _ok_response({"canonical": "X", "category": "ai"})])

    def bad_callback(attempt: int, delay: int) -> None:
        raise RuntimeError("progress sink exploded")

    out = client.chat_json("http://x/v1", "k", "m", _messages(), on_retry=bad_callback)
    assert out == {"canonical": "X", "category": "ai"}
    assert f.sleeps == [1]
