"""V5 账单导出与异常退款指引技能：复用 knowledge/*.md FTS5 与章节直读。

全程只读本机知识库，不调用 LLM、不联网、不编造操作路径，恒带 `[来源: knowledge/...]` 引用。
"""

from __future__ import annotations

import re
import sqlite3

from .. import knowledge
from ..config import Config
from . import Skill, register

_EXPORT_FILES = ("alipay.md", "wechat.md")
_EXPORT_SECTION = "账单导出"
_REFUND_SECTION = "申诉与退款"
_REFUND_RE = re.compile(r"退款|申诉|维权|投诉|重复扣|dispute|refund", re.I)
_EXPORT_RE = re.compile(r"导出|下载|流水|账单|export", re.I)


def _direct_hits(
    cfg: Config, query: str, *, topic: str | None = None
) -> list[knowledge.KnowledgeHit]:
    hint = knowledge.platform_hint(query)
    file_name = knowledge.PLATFORM_FILES.get(hint or "")
    is_refund = topic == "refund" or (topic is None and bool(_REFUND_RE.search(query)))
    is_export = topic == "export" or (
        topic is None and not is_refund and bool(_EXPORT_RE.search(query))
    )

    if is_refund:
        target_files = [file_name] if file_name else list(_EXPORT_FILES)
        hits: list[knowledge.KnowledgeHit] = []
        for fname in target_files:
            body = knowledge.section_body(cfg.knowledge_dir, fname, _REFUND_SECTION)
            if body:
                hits.append(knowledge.KnowledgeHit(file=fname, section=_REFUND_SECTION, body=body))
        return hits

    if is_export:
        target_files = [file_name] if file_name else list(_EXPORT_FILES)
        hits = []
        for fname in target_files:
            body = knowledge.section_body(cfg.knowledge_dir, fname, _EXPORT_SECTION)
            if body:
                hits.append(knowledge.KnowledgeHit(file=fname, section=_EXPORT_SECTION, body=body))
        return hits

    return []


def run(
    conn: sqlite3.Connection,
    cfg: Config,
    query: str = "账单导出",
    *,
    topic: str | None = None,
    limit: int = 3,
) -> str:
    """查询支付宝/微信账单导出步骤或异常扣费退款指引，附可回溯引用。"""
    cleaned = query.strip() or "账单导出"
    direct = _direct_hits(cfg, cleaned, topic=topic)
    fts_hits = knowledge.search(conn, cfg.knowledge_dir, cleaned, limit=limit)

    seen: set[tuple[str, str]] = set()
    hits: list[knowledge.KnowledgeHit] = []
    for hit in direct + fts_hits:
        key = (hit.file, hit.section)
        if key not in seen:
            seen.add(key)
            hits.append(hit)
        if len(hits) >= limit:
            break

    lines = [f"【账单与维权指引：{cleaned}】", knowledge.search_notice(cleaned, hits)]
    if not hits:
        return "\n".join(lines)
    for hit in hits:
        lines.append("")
        lines.append(f"## {hit.section}")
        lines.append(hit.body)
        lines.append(hit.citation)
    return "\n".join(lines)


register(Skill("export_guide", "账单导出与退款指引：本地知识库检索，引用可回溯", run))
