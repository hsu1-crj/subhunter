"""微调数据集导出（AGENTS.md §4：finetune/ 数据飞轮）。

从 `merchant_cache` 直出 OpenAI 兼容的 SFT 样本：真值就是缓存里已确认的
(canonical, category)，输入与线上归一请求完全一致（同一 system prompt + 同一
`mask.llm_scrub` 脱敏），否则训练分布与推理分布不一致。

红线：raw 商户串属于个人账单信息，必须过 mask.llm_scrub 才能进样本；
导出文件落在用户指定路径，`.gitignore` 用 `*.jsonl` 兜底禁止入库（§12）。

两道边界：
- **字段边界**：样本的每条消息（含额外轮次）在落盘/外发前都要过
  `mask.forbidden_fields`；标签真值不改写（改写即污染监督信号），命中即整条拒绝。
- **路径边界**：导出目标与源库是同一文件（含软/硬链接别名、-wal/-shm）时拒绝导出，
  否则 `open("w")` 会把台账截断成空文件。
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import mask
from .llm import prompts

CATEGORY_OTHER = "other"


class UnsafeSampleError(ValueError):
    """样本含禁止外发字段（红线 §1.3）：拒绝落盘/发送，绝不带病通过边界。"""

    def __init__(self, fields: tuple[str, ...], index: int | None = None) -> None:
        self.fields = fields
        self.index = index
        where = f"第 {index + 1} 条样本" if index is not None else "样本"
        super().__init__(f"{where}含禁止外发字段：{'、'.join(fields)}")


class UnsafeOutputPathError(ValueError):
    """导出目标是源数据库（或其别名/旁路文件）：继续写会截断台账。"""


@dataclass(frozen=True)
class DatasetStats:
    """导出统计（CLI 只报计数与类别分布，绝不回显商户串）。"""

    samples: int = 0
    skipped_empty: int = 0
    skipped_unsafe: int = 0
    categories: dict[str, int] = field(default_factory=dict)


def messages_forbidden_fields(messages: object) -> tuple[str, ...]:
    """消息列表里仍会外发的禁止字段（去重保序；空元组 = 安全）。

    检查**全部**消息而不只是首轮 user：外发的是整个 messages 数组，
    额外轮次里塞进去的手机号一样会出网。
    """
    found: list[str] = []
    for message in messages if isinstance(messages, list) else ():
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            found.extend(mask.forbidden_fields(content))
    return tuple(dict.fromkeys(found))


def truth_forbidden_fields(truth: object) -> tuple[str, ...]:
    """标签里的禁止字段：标签随样本文件一起离开本机（租卡机），同样受 §1.3 约束。"""
    if not isinstance(truth, dict):
        return ()
    found: list[str] = []
    for value in truth.values():
        if isinstance(value, str):
            found.extend(mask.forbidden_fields(value))
    return tuple(dict.fromkeys(found))


def sample_fields(record: dict) -> tuple[str, ...]:
    """单个样本（messages 结构）的禁止字段。"""
    return messages_forbidden_fields(record.get("messages"))


def safety_fields(messages: object, truth: object = None) -> tuple[str, ...]:
    """一次请求（输入 messages + 可选标签）的禁止字段并集。"""
    fields = list(messages_forbidden_fields(messages))
    fields.extend(truth_forbidden_fields(truth))
    return tuple(dict.fromkeys(fields))


def ensure_safe_samples(records: list[dict]) -> None:
    """落盘/外发前的整批校验：任一条不安全就拒绝，绝不写出半批污染样本。"""
    for index, record in enumerate(records):
        fields = sample_fields(record)
        if fields:
            raise UnsafeSampleError(fields, index)


def sample_record(raw: str, canonical: str, category: str | None) -> dict:
    """一条 SFT 样本：messages 与线上归一请求同构（system/user/assistant）。

    输入走 `mask.llm_scrub`；标签含禁止字段时抛 `UnsafeSampleError`
    （真值不可改写：改过的标签会教模型输出脱敏占位符）。
    """
    answer = {"canonical": canonical.strip(), "category": category or CATEGORY_OTHER}
    record = {
        "messages": [
            *prompts.normalize_messages(mask.llm_scrub(raw)),
            {"role": "assistant", "content": json.dumps(answer, ensure_ascii=False)},
        ]
    }
    fields = sample_fields(record)
    if fields:
        raise UnsafeSampleError(fields)
    return record


def export_records(conn: sqlite3.Connection, min_hits: int = 0) -> tuple[list[dict], DatasetStats]:
    """merchant_cache → 样本列表 + 统计；min_hits 过滤被用得很少的条目。"""
    rows = conn.execute(
        "SELECT raw, canonical, category, hits FROM merchant_cache ORDER BY raw"
    ).fetchall()
    records: list[dict] = []
    categories: dict[str, int] = {}
    skipped = 0
    unsafe = 0
    for raw, canonical, category, hits in rows:
        if not raw or not canonical or hits < min_hits:
            skipped += 1
            continue
        try:
            sample = sample_record(raw, canonical, category)
        except UnsafeSampleError:
            unsafe += 1
            continue
        records.append(sample)
        key = category or CATEGORY_OTHER
        categories[key] = categories.get(key, 0) + 1
    return records, DatasetStats(
        samples=len(records),
        skipped_empty=skipped,
        skipped_unsafe=unsafe,
        categories=categories,
    )


def _same_file(a: Path, b: Path) -> bool:
    """同路径、软链接、硬链接都算同一个文件。"""
    if a.resolve() == b.resolve():
        return True
    try:
        return a.exists() and b.exists() and os.path.samefile(a, b)
    except OSError:
        return False


def ensure_output_path(out: Path, db_path: Path) -> Path:
    """校验导出目标不是源库（含 -wal/-shm 与链接别名），返回展开后的路径。

    必须在 `db.connect` 与任何写入之前调用。
    """
    target = Path(out).expanduser()
    db = Path(db_path).expanduser()
    for candidate in (db, Path(f"{db}-wal"), Path(f"{db}-shm")):
        if _same_file(target, candidate):
            raise UnsafeOutputPathError(
                f"拒绝写入 {target}：它是源数据库 {db} 的同一文件（或链接别名）。"
                "导出会覆盖并截断台账，请换一个 --out 路径。"
            )
    return target


def write_jsonl(path: Path, records: list[dict]) -> int:
    """逐行写 JSONL（UTF-8，不转义中文），返回写入条数。"""
    ensure_safe_samples(records)  # 文件会被拷去租卡机：落盘即出网
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return len(records)
