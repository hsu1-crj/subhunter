"""LLM 调用追踪（AGENTS.md §10.1 P1-5）：请求/响应落盘，便于回溯归一质量。

- 落盘前一切文本再过 `mask`（红线 §1.3 / §12：日志记录前必须先脱敏）；
  api_key 和认证头永不落盘。
- 开关默认关：`subhunter llm-trace on` 写标记文件跨进程持久；
  `SUBHUNTER_LLM_TRACE=1` 单次临时开启（用于一次性排障）。
- 追踪写盘失败绝不影响主流程：观测是尽力而为，LLM 调用不能因它失败。
"""

from __future__ import annotations

import json
import os
import time
from datetime import date
from pathlib import Path
from typing import Any

from .. import config, mask


def trace_dir() -> Path:
    """追踪目录（默认 ~/.subhunter/trace，可用 SUBHUNTER_TRACE_DIR 覆盖）。"""
    override = os.environ.get(config.ENV_TRACE_DIR, "").strip()
    return Path(override).expanduser() if override else config.DEFAULT_TRACE_DIR


def marker_path() -> Path:
    """开关标记文件；存在即开启。"""
    return trace_dir() / "enabled"


def enabled() -> bool:
    """是否记录：环境变量开启或标记文件存在。"""
    if os.environ.get(config.ENV_LLM_TRACE, "").strip() not in ("", "0", "false", "False"):
        return True
    return marker_path().exists()


def set_enabled(on: bool) -> Path:
    """写/删标记文件（`subhunter llm-trace on|off`）；返回标记文件路径。"""
    path = marker_path()
    if on:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        path.write_text(f"enabled {date.today().isoformat()}\n", encoding="utf-8")
    else:
        path.unlink(missing_ok=True)
    return path


def log_path(day: date | None = None) -> Path:
    return trace_dir() / f"{(day or date.today()).isoformat()}.jsonl"


def _scrub(obj: Any) -> Any:
    """递归过 mask（字符串一律 mask_text，其它类型原样透传）。"""
    if isinstance(obj, str):
        return mask.mask_text(obj)
    if isinstance(obj, dict):
        return {mask.mask_text(k): _scrub(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def _write(entry: dict[str, Any]) -> None:
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(_scrub(entry), ensure_ascii=False) + "\n")


class _NoopCall:
    """追踪关闭时复用的句柄。"""

    __slots__ = ()

    def succeeded(self, response: Any, usage: tuple[int, int] | None = None) -> None:
        pass

    def failed(self, error: str) -> None:
        pass


class Call:
    """一次 LLM 调用的追踪句柄；succeeded/failed 恰好记一条。"""

    __slots__ = ("_messages", "_model", "_start")

    def __init__(self, model: str, messages: list[dict[str, str]]) -> None:
        self._model = model
        self._messages = messages
        self._start = time.monotonic()

    def _finish(
        self, *, response: Any, error: str | None, usage: tuple[int, int] | None = None
    ) -> None:
        entry = {
            "ts": _now_iso(),
            "model": self._model,
            "duration_ms": round((time.monotonic() - self._start) * 1000),
            "messages": self._messages,
            "response": response,
            "error": error,
        }
        if usage is not None:  # 端点未报用量时不写字段，避免被误读成 0 token
            entry["prompt_tokens"], entry["completion_tokens"] = usage
        try:  # 观测尽力而为：写盘失败（磁盘满/权限）不得影响 LLM 调用
            _write(entry)
        except OSError:
            pass

    def succeeded(self, response: Any, usage: tuple[int, int] | None = None) -> None:
        self._finish(response=response, error=None, usage=usage)

    def failed(self, error: str) -> None:
        self._finish(response=None, error=error)


_NOOP_CALL = _NoopCall()


def begin(model: str, messages: list[dict[str, str]]) -> Call | _NoopCall:
    """开始一次调用计时；追踪关闭时返回空实现。"""
    if enabled():
        return Call(model, messages)
    return _NOOP_CALL


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def read_entries(day: date | None = None, limit: int | None = None) -> list[dict[str, Any]]:
    """读取某日记录（按写入顺序）；文件缺失返回空列表，坏行跳过。"""
    path = log_path(day)
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # 进程中断写入的半行：跳过而非报错
    return entries[-limit:] if limit else entries
