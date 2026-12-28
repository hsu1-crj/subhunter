"""知识库检索（AGENTS.md §4：knowledge/ 一平台一文件 + SQLite FTS5）。

同步策略：文件集（名/大小/mtime）签名不变则跳过，变化则全量重建 FTS——
知识库只有十几个文件，重建成本可忽略，换取零增量状态。

检索策略：已知平台/自然问句先限制平台文件并按章节意图排序，其余先 FTS5 MATCH、
无命中再 LIKE 子串兜底。搜索只读本机文件，命中一律返回可回溯引用
`[来源: knowledge/<file>#<section>]`（AGENTS.md §4 引用格式）。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

_FTS_SCHEMA = """
CREATE VIRTUAL TABLE knowledge_fts USING fts5(
  file UNINDEXED, section UNINDEXED, body, tokenize='trigram'
)
"""

_FTS_SIGNATURE_PREFIX = "trigram-v1"

# 服务 canonical → 检索提示词（提升 FTS/LIKE 命中；规则与 llm/normalize 的内置表对齐）
PLATFORM_HINTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"openai|chat[\s-]?gpt", re.I), "OpenAI"),
    (re.compile(r"anthropic|claude|克劳德", re.I), "Anthropic Claude"),
    (re.compile(r"cursor", re.I), "Cursor"),
    (re.compile(r"github|copilot", re.I), "GitHub"),
    (re.compile(r"jetbrains", re.I), "JetBrains"),
    (re.compile(r"icloud|apple|app\s*store|苹果", re.I), "Apple"),
    (re.compile(r"支付宝|alipay", re.I), "支付宝"),
    (re.compile(r"微信|wechat", re.I), "微信"),
]


# 提示词 → 期望的知识文件（检索结果排序提升用；GitHub/JetBrains 无专属文件）
PLATFORM_FILES: dict[str, str] = {
    "OpenAI": "openai.md",
    "Anthropic Claude": "anthropic.md",
    "Cursor": "cursor.md",
    "GitHub": "generic.md",
    "JetBrains": "generic.md",
    "Apple": "apple.md",
    "支付宝": "alipay.md",
    "微信": "wechat.md",
}


@dataclass(frozen=True)
class KnowledgeHit:
    """一条知识命中。citation 直接可贴进报告/话术（可回溯）。"""

    file: str  # 如 "alipay.md"
    section: str  # 如 "自动续费"
    body: str

    @property
    def citation(self) -> str:
        return f"[来源: knowledge/{self.file}#{self.section}]"

    @property
    def ref(self) -> str:
        """短引用（正文行内用）。"""
        return f"knowledge/{self.file}#{self.section}"


def platform_hint(service_name: str) -> str | None:
    """服务名 → 平台检索提示词；未识别返回 None。"""
    for pattern, hint in PLATFORM_HINTS:
        if pattern.search(service_name):
            return hint
    return None


def _parse_sections(text: str) -> list[tuple[str, str]]:
    """按 `## ` 切节；文件头（首个二级标题前）不进索引。"""
    sections: list[tuple[str, str]] = []
    title: str | None = None
    lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if title is not None:
                sections.append((title, "\n".join(lines).strip()))
            title, lines = line[3:].strip(), []
        elif title is not None:
            lines.append(line)
    if title is not None:
        sections.append((title, "\n".join(lines).strip()))
    return sections


def _signature(files: list[Path]) -> str:
    parts = [_FTS_SIGNATURE_PREFIX]
    for path in files:
        stat = path.stat()
        parts.append(f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}")
    return "|".join(parts)


def ensure_synced(conn: sqlite3.Connection, knowledge_dir: Path) -> bool:
    """文件集变化时重建 FTS；返回是否发生了重建。目录缺失按空库处理。"""
    conn.execute("CREATE TABLE IF NOT EXISTS knowledge_meta(signature TEXT NOT NULL)")
    table = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'knowledge_fts'"
    ).fetchone()
    legacy_tokenizer = table is not None and "trigram" not in (table[0] or "").lower()
    files = (
        sorted(p for p in knowledge_dir.glob("*.md") if p.is_file())
        if knowledge_dir.is_dir()
        else []
    )
    sig = _signature(files)
    row = conn.execute("SELECT signature FROM knowledge_meta LIMIT 1").fetchone()
    if row is not None and row[0] == sig and not legacy_tokenizer:
        return False
    with conn:
        # 先写签名表开启事务，旧索引和签名在重建失败时一起回滚。
        conn.execute("DELETE FROM knowledge_meta")
        conn.execute("DROP TABLE IF EXISTS knowledge_fts")
        conn.execute(_FTS_SCHEMA)
        for p in files:
            for section, body in _parse_sections(p.read_text(encoding="utf-8")):
                conn.execute(
                    "INSERT INTO knowledge_fts(file, section, body) VALUES (?,?,?)",
                    (p.name, section, body),
                )
        conn.execute("INSERT INTO knowledge_meta(signature) VALUES (?)", (sig,))
    return True


def section_body(knowledge_dir: Path, file_name: str, section: str) -> str | None:
    """读取知识库里某一节的正文（TUI 首启向导复用既有导出指引，不另写文案）。

    文件或章节缺失返回 None，由调用方回退到可操作的通用提示。
    """
    path = knowledge_dir / file_name
    if not path.is_file():
        return None
    for title, body in _parse_sections(path.read_text(encoding="utf-8")):
        if title == section:
            return body.strip()
    return None


def _fts_query(query: str) -> str:
    """裸查询 → 引号包裹的 AND 查询，吃掉 FTS5 语法字符。"""
    tokens = [f'"{t}"' for t in query.split() if t]
    return " ".join(tokens) or '""'


def search(
    conn: sqlite3.Connection, knowledge_dir: Path, query: str, limit: int = 3
) -> list[KnowledgeHit]:
    """只搜索本机打包的 Markdown；别名和中文问句按平台及章节意图排序。"""
    query = query.strip()
    if not query or limit <= 0:
        return []
    ensure_synced(conn, knowledge_dir)
    hint = platform_hint(query)
    file_name = PLATFORM_FILES.get(hint or "")
    if file_name and file_name != "generic.md":
        rows = conn.execute(
            "SELECT file, section, body FROM knowledge_fts WHERE file = ?", (file_name,)
        ).fetchall()
        sections = query_sections(query)
        ranks = {section: i for i, section in enumerate(sections)}
        rows.sort(key=lambda row: ranks.get(row[1], len(ranks)))
        return [KnowledgeHit(*row) for row in rows[:limit]]
    rows: list[tuple] = []
    if len(query) >= 3:
        try:
            rows = conn.execute(
                "SELECT file, section, body FROM knowledge_fts"
                " WHERE knowledge_fts MATCH ? ORDER BY rank LIMIT ?",
                (_fts_query(query), limit),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
    if not rows:
        like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = conn.execute(
            "SELECT file, section, body FROM knowledge_fts"
            " WHERE body LIKE ? ESCAPE '\\' OR section LIKE ? ESCAPE '\\' LIMIT ?",
            (like, like, limit),
        ).fetchall()
    return [KnowledgeHit(file=r[0], section=r[1], body=r[2]) for r in rows]


def query_sections(query: str) -> tuple[str, ...]:
    if re.search(r"导出|下载账单|流水|export", query, re.I):
        return ("账单导出",)
    if re.search(r"退款|申诉|refund", query, re.I):
        return ("申诉与退款", "订阅管理", "自动续费")
    return ("订阅管理", "退订步骤", "自动续费")


def search_notice(query: str, hits: list[KnowledgeHit]) -> str:
    """供界面展示的范围和缺失说明；搜索从不隐式联网。"""
    scope = "搜索范围：仅本机 knowledge/*.md，不含实时网络资料。"
    if not hits:
        return scope + " 未找到匹配的本地指引；请到服务商官方帮助中心核对。"
    if all(hit.file == "generic.md" for hit in hits):
        return scope + " 尚无该平台专属指引，以下仅为通用流程。"
    return scope


def search_for_service(
    conn: sqlite3.Connection,
    knowledge_dir: Path,
    service_name: str,
    limit: int = 3,
    prefer_sections: tuple[str, ...] = (),
) -> list[KnowledgeHit]:
    """专属文件内排序；未知平台仅使用明确标注的通用指引。"""
    if limit <= 0:
        return []
    ensure_synced(conn, knowledge_dir)
    hint = platform_hint(service_name)
    preferred = PLATFORM_FILES.get(hint or "", "generic.md")
    rows = conn.execute(
        "SELECT file, section, body FROM knowledge_fts WHERE file = ?", (preferred,)
    ).fetchall()
    sections = prefer_sections or query_sections(service_name)
    ranks = {section: i for i, section in enumerate(sections)}
    rows.sort(key=lambda row: ranks.get(row[1], len(ranks)))
    return [KnowledgeHit(*row) for row in rows[:limit]]
