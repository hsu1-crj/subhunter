"""插件式技能注册表与声明式 Skill Playbook（AGENTS.md §4/§11、V5_PLAN.md §3）。

双层 Skill Harness 架构：
1. 声明式 Playbook（`playbooks/<name>/SKILL.md`）：供 Agent 通过 Progressive Disclosure
   （Tier-1 目录注入 + Tier-2 `load_skill` 按需加载）自主编排工具与 HITL 写确认；
2. 确定性 Python 技能执行器：保留离线降级与 CLI/TUI 直接调用能力。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_PLAYBOOKS_DIR = Path(__file__).resolve().parent / "playbooks"


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    run: Callable[..., Any]


@dataclass(frozen=True)
class SkillPlaybook:
    name: str
    title: str
    description: str
    triggers: tuple[str, ...]
    recommended_tools: tuple[str, ...]
    hitl_tools: tuple[str, ...]
    body: str
    source_path: str


_REGISTRY: dict[str, Skill] = {}
_PLAYBOOKS_CACHE: dict[str, SkillPlaybook] | None = None


def register(skill: Skill) -> Skill:
    _REGISTRY[skill.name] = skill
    return skill


def get(name: str) -> Skill:
    return _REGISTRY[name]


def all_skills() -> list[Skill]:
    return [_REGISTRY[k] for k in sorted(_REGISTRY)]


def _parse_frontmatter_list(raw: str) -> tuple[str, ...]:
    text = raw.strip()
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return ()
        return tuple(item.strip().strip("'\"") for item in inner.split(",") if item.strip())
    return (text.strip("'\""),) if text else ()


def _parse_playbook_file(path: Path) -> SkillPlaybook:
    raw = path.read_text(encoding="utf-8")
    meta: dict[str, str] = {}
    body = raw.strip()
    if raw.startswith("---\n") or raw.startswith("---\r\n"):
        lines = raw.splitlines()
        end_idx = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            for line in lines[1:end_idx]:
                if ":" not in line:
                    continue
                key, _, value = line.partition(":")
                meta[key.strip()] = value.strip()
            body = "\n".join(lines[end_idx + 1 :]).strip()
    name = meta.get("name") or path.parent.name
    title = meta.get("title") or name
    description = meta.get("description") or ""
    rel = f"subhunter/skills/playbooks/{path.parent.name}/{path.name}"
    return SkillPlaybook(
        name=name,
        title=title,
        description=description,
        triggers=_parse_frontmatter_list(meta.get("triggers", "")),
        recommended_tools=_parse_frontmatter_list(meta.get("recommended_tools", "")),
        hitl_tools=_parse_frontmatter_list(meta.get("hitl_tools", "")),
        body=body,
        source_path=rel,
    )


def _load_playbooks() -> dict[str, SkillPlaybook]:
    global _PLAYBOOKS_CACHE
    if _PLAYBOOKS_CACHE is None:
        loaded: dict[str, SkillPlaybook] = {}
        if _PLAYBOOKS_DIR.is_dir():
            for path in sorted(_PLAYBOOKS_DIR.glob("*/SKILL.md")):
                pb = _parse_playbook_file(path)
                loaded[pb.name] = pb
        _PLAYBOOKS_CACHE = loaded
    return _PLAYBOOKS_CACHE


def list_playbooks() -> list[SkillPlaybook]:
    """返回所有已加载的声明式 Skill Playbook（按名称稳定排序）。"""
    playbooks = _load_playbooks()
    return [playbooks[k] for k in sorted(playbooks)]


def load_playbook(name: str) -> SkillPlaybook:
    """按名称加载声明式 Skill Playbook；未知名称给出可操作报错。"""
    playbooks = _load_playbooks()
    key = name.strip().lstrip("/")
    if key in playbooks:
        return playbooks[key]
    options = "、".join(sorted(playbooks))
    raise KeyError(f"未知技能 {name!r}（可选：{options}）")


def format_playbook_catalog() -> str:
    """生成 Tier-1 轻量 Skill 目录文本（用于注入 Agent System Prompt）。"""
    lines: list[str] = []
    for pb in list_playbooks():
        lines.append(f"- `{pb.name}`（{pb.title}）：{pb.description}")
    return "\n".join(lines)


def _load_builtin() -> None:
    from . import (
        anomaly_explain,
        appeal,
        budget_coach,
        export_guide,
        interrogate,
        monthly,
        monthly_review,
        unsub_guide,
    )

    del (
        anomaly_explain,
        appeal,
        budget_coach,
        export_guide,
        interrogate,
        monthly,
        monthly_review,
        unsub_guide,
    )  # 导入即注册


_load_builtin()
