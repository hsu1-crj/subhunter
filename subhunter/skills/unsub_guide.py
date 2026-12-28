"""退订指引技能：知识库检索（FTS5）→ 可回溯步骤文本。

指引必须可回溯（AGENTS.md §4 引用格式），因此本技能不调用 LLM：
检索不到专属文件时退回通用流程，而不是编造步骤。
"""

from __future__ import annotations

import sqlite3

from .. import db, knowledge
from ..config import Config
from ..models import Service
from . import Skill, register

GENERIC_STEPS = (
    "通用路径：1) 服务商 App/网站内取消订阅；"
    "2) 扣费渠道（支付宝/微信/Apple）关闭对应的自动续费代扣；"
    "3) 一周后核对账单，仍被扣费即可发起申诉。"
)

# 「如何退订」优先章节（顺序即优先级）：已知平台按此补齐，避免只命中「申诉与退款」旁支
_PREFER_SECTIONS = ("订阅管理", "退订步骤", "自动续费")


def platform_section_hits(cfg: Config, service_name: str) -> list[knowledge.KnowledgeHit]:
    """按平台文件直读「退订路径」优先章节（已知平台 → 专属文件，未知 → generic.md）。

    检索靠 token 命中，body 里没有服务名的关键章节（如 openai.md 的「订阅管理」
    只提 chatgpt.com）会漏掉；直接按章节名取正文可保证退订路径一定出现，
    且仍来自 knowledge/ 文件（可回溯，不编造）。Web 搜索框复用同一入口。
    """
    hint = knowledge.platform_hint(service_name)
    file_name = knowledge.PLATFORM_FILES.get(hint or "", "generic.md")
    hits: list[knowledge.KnowledgeHit] = []
    for section in _PREFER_SECTIONS:
        body = knowledge.section_body(cfg.knowledge_dir, file_name, section)
        if body:
            hits.append(knowledge.KnowledgeHit(file=file_name, section=section, body=body))
    return hits


def guide_hits(
    conn: sqlite3.Connection, cfg: Config, service: Service, limit: int = 2
) -> list[knowledge.KnowledgeHit]:
    """退订指引用的知识命中：平台专属取消路径优先，检索命中补位（CLI/TUI/Web 共用）。"""
    hits = knowledge.search_for_service(
        conn,
        cfg.knowledge_dir,
        service.name,
        limit=limit,
        prefer_sections=_PREFER_SECTIONS,
    )
    direct = platform_section_hits(cfg, service.name)
    seen = {(h.file, h.section) for h in direct}
    return (direct + [h for h in hits if (h.file, h.section) not in seen])[:limit]


def guide_text(conn: sqlite3.Connection, cfg: Config, service: Service, limit: int = 2) -> str:
    """按服务名检索知识库，返回步骤 + `[来源: ...]` 引用。"""
    hits = guide_hits(conn, cfg, service, limit)
    lines = [f"【{service.name}】退订指引", knowledge.search_notice(service.name, hits)]
    if not hits:
        lines.append("本机没有该平台专属指引；以下是通用建议，请核对官方当前页面。")
        lines.append(GENERIC_STEPS)
        return "\n".join(lines)
    for hit in hits:
        lines.append("")
        lines.append(f"## {hit.section}")
        lines.append(hit.body)
        lines.append(hit.citation)
    return "\n".join(lines)


def run(conn: sqlite3.Connection, cfg: Config, service_id: int, limit: int = 2) -> str:
    svc = db.get_service(conn, service_id)
    if svc is None:
        raise ValueError(f"service_id {service_id} 不存在")
    return guide_text(conn, cfg, svc, limit=limit)


register(Skill("guide", "退订指引：知识库检索，引用可回溯", run))
