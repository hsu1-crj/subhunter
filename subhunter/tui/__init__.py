"""TUI 包（AGENTS.md §2：Textual TUI 是唯一界面；v1 不做 Web）。"""

from __future__ import annotations

from ..config import Config
from .app import SubhunterApp

__all__ = ["SubhunterApp", "run"]


def run(cfg: Config) -> None:
    SubhunterApp(cfg).run()
