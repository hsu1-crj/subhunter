"""CSV 导出（AGENTS.md §10.1 P2-8）：台账 / 流水，Excel 可直接打开。

UTF-8 BOM（utf-8-sig）让 Excel for Windows 正确识别中文；金额同时给 int 分与元字符串，
元列由 `models.yuan` 整除生成，不引入 float（红线 §1.5）。导出目标若指向源数据库
（含 -wal/-shm、软硬链接），在打开文件前就拒绝，避免把台账截断成空文件。
"""

from __future__ import annotations

import csv
import sqlite3
from pathlib import Path

from .dataset import ensure_output_path
from .models import yuan

SERVICE_HEADERS = [
    "service_id",
    "name",
    "merchant_canonical",
    "billing_period",
    "amount_cents",
    "amount_yuan",
    "status",
    "first_seen",
    "last_charged",
    "expected_next",
    "price_history",
]

TXN_HEADERS = [
    "txn_id",
    "source",
    "date",
    "amount_cents",
    "amount_yuan",
    "merchant_raw",
    "merchant_canonical",
    "category",
    "memo_masked",
]

_TABLES = {
    "services": (
        SERVICE_HEADERS,
        """SELECT service_id, name, merchant_canonical, billing_period, amount_cents,
                  status, first_seen, last_charged, expected_next, price_history
           FROM services ORDER BY service_id""",
    ),
    "transactions": (
        TXN_HEADERS,
        """SELECT txn_id, source, date, amount_cents, merchant_raw, merchant_canonical,
                  category, memo_masked
           FROM transactions ORDER BY date, source, txn_id""",
    ),
}


def export_csv(
    conn: sqlite3.Connection, table: str, out: Path, *, db_path: Path
) -> tuple[Path, int]:
    """导出服务台账或交易流水，返回 (展开后的路径, 行数)。"""
    if table not in _TABLES:
        raise ValueError(f"不支持的表: {table}（可选 services/transactions）")
    headers, query = _TABLES[table]
    rows = conn.execute(query).fetchall()

    path = ensure_output_path(out, db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        for row in rows:
            # amount_cents 在 services/transactions 里分别位于索引 4/3
            cents_at = 4 if table == "services" else 3
            values = list(row)
            values.insert(cents_at + 1, yuan(row[cents_at]))
            writer.writerow(values)
    return path, len(rows)
