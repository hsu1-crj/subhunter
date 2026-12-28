"""Agent 对已导入交易、导入批次的只读投影。"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from . import db, mask
from .llm.agent import ToolError, ToolResult, validate_arguments
from .models import CATEGORY_TRANSFER, SOURCE_ALIPAY, SOURCE_WECHAT, yuan

QUERY_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "date_from": {"type": "string", "description": "起始日期 YYYY-MM-DD（含）"},
        "date_to": {"type": "string", "description": "截止日期 YYYY-MM-DD（含）"},
        "merchant": {"type": "string", "description": "商户或规范名子串"},
        "category": {"type": "string", "description": "交易类别"},
        "source": {"type": "string", "enum": [SOURCE_ALIPAY, SOURCE_WECHAT]},
        "direction": {"type": "string", "enum": ["expense", "income", "neutral"]},
        "min_yuan": {
            "anyOf": [{"type": "number"}, {"type": "string"}],
            "description": "最小金额（元，非负数字或字符串）",
        },
        "max_yuan": {
            "anyOf": [{"type": "number"}, {"type": "string"}],
            "description": "最大金额（元，非负数字或字符串）",
        },
        "sort": {
            "type": "string",
            "enum": ["date_desc", "amount_desc"],
            "description": "排序方式：date_desc（默认，按日期倒序）或 amount_desc（按金额倒序）",
        },
        "limit": {"type": "integer", "description": "默认 50，最大 200"},
        "offset": {"type": "integer", "description": "默认 0，最大 10000"},
    },
    "additionalProperties": False,
}

_IMPORT_FIELDS = (
    "imported_at",
    "source",
    "date_start",
    "date_end",
    "count",
    "inserted",
    "skipped",
    "corrected",
    "status",
)
_DIRECTION = {"expense": "支出", "income": "收入", "neutral": "不计收支"}
_ORDER_BY: dict[str, tuple[str, str]] = {
    "date_desc": ("date DESC, source, txn_id", "t.date DESC, t.source, t.txn_id"),
    "amount_desc": (
        "amount_cents DESC, date DESC, source, txn_id",
        "t.amount_cents DESC, t.date DESC, t.source, t.txn_id",
    ),
}


def parse_yuan_to_cents(value: Any, name: str, *, allow_zero: bool = True) -> int:
    """将用户/模型传入的元金额（int/float/str）无精度损失地转为 int 分。"""
    if isinstance(value, bool):
        raise ToolError(f"{name} 须为有效金额（元）")
    if isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ToolError(f"{name} 须为有限数字（元）")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ToolError(f"{name} 不能为空")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ToolError(f"{name} 不是有效金额（元）") from exc
        if not dec.is_finite():
            raise ToolError(f"{name} 须为有限金额（元）")
    else:
        raise ToolError(f"{name} 须为数字或金额字符串（元）")
    if allow_zero:
        if dec < 0:
            raise ToolError(f"{name} 不能为负数")
    elif dec <= 0:
        raise ToolError(f"{name} 必须大于 0")
    scaled = dec * 100
    if scaled != scaled.to_integral_value():
        raise ToolError(f"{name} 最多支持两位小数（分）")
    return int(scaled)


def _merchant_label(column: str) -> str:
    # 旧库缺少商品和交易对方字段时，无法区分商品名与回填的个人姓名。
    return f"""CASE WHEN (trim(product_raw) = '' AND trim(merchant_counterparty) = '')
                    OR instr(lower({column}), lower(nullif(trim(merchant_counterparty), ''))) > 0
                THEN '' ELSE {column} END"""


def _direction_label(value: str) -> str:
    return value if value in {"支出", "收入"} else "不计收支"


def _filters(args: dict[str, Any]) -> tuple[str, list[Any]]:
    clauses = ["category IS NOT ?"]
    params: list[Any] = [CATEGORY_TRANSFER]
    for key, op in (("date_from", ">="), ("date_to", "<=")):
        if key in args:
            raw = args[key]
            try:
                parsed = date.fromisoformat(raw)
            except ValueError as exc:
                raise ToolError(f"{key} 格式须为 YYYY-MM-DD") from exc
            if parsed.isoformat() != raw:
                raise ToolError(f"{key} 格式须为 YYYY-MM-DD")
            clauses.append(f"date {op} ?")
            params.append(raw)
    if "date_from" in args and "date_to" in args and args["date_from"] > args["date_to"]:
        raise ToolError("date_from 不能晚于 date_to")
    min_cents = (
        parse_yuan_to_cents(args["min_yuan"], "min_yuan", allow_zero=True)
        if "min_yuan" in args
        else None
    )
    max_cents = (
        parse_yuan_to_cents(args["max_yuan"], "max_yuan", allow_zero=True)
        if "max_yuan" in args
        else None
    )
    if min_cents is not None and max_cents is not None and min_cents > max_cents:
        raise ToolError("min_yuan 不能大于 max_yuan")
    if min_cents is not None:
        clauses.append("amount_cents >= ?")
        params.append(min_cents)
    if max_cents is not None:
        clauses.append("amount_cents <= ?")
        params.append(max_cents)
    for key in ("category", "source"):
        if key in args:
            clauses.append(f"{key} = ?")
            params.append(args[key])
    if direction := args.get("direction"):
        clauses.append("direction IN (?, '')" if direction == "neutral" else "direction = ?")
        params.append(_DIRECTION[direction])
    if merchant := args.get("merchant"):
        clauses.append("(instr(lower(merchant), lower(?)) OR instr(lower(canonical), lower(?)))")
        params.extend((merchant, merchant))
    return " AND ".join(clauses), params


def _display_row(record: sqlite3.Row) -> dict[str, str]:
    hidden = tuple(
        value.casefold()
        for value in (record["merchant_counterparty"].strip(), record["txn_id"])
        if value
    )
    row = {}
    for field in ("merchant", "canonical", "category", "product", "type", "source"):
        text = record[field] or ""
        row[field] = (
            "" if any(value in text.casefold() for value in hidden) else mask.mask_text(text)
        )
    row["direction"] = _direction_label(record["direction"])
    # 自由备注即使已脱敏，也可能包含与本次交易对方无关的姓名。
    row.update(date=record["date"], amount_yuan=yuan(record["amount_cents"]), memo="")
    return row


def query_transactions(conn: sqlite3.Connection, args: dict[str, Any]) -> ToolResult:
    """在同一快照里汇总所有匹配交易并返回当前页，证据键只进入本机 details。"""
    if problem := validate_arguments(QUERY_PARAMETERS, args):
        raise ToolError(problem)
    where, params = _filters(args)
    limit = min(max(args.get("limit", 50), 1), 200)
    offset = min(max(args.get("offset", 0), 0), 10000)
    page_order, outer_order = _ORDER_BY[args.get("sort", "date_desc")]
    # matched 只保留排序、连接和汇总使用的列，任意 offset（包括空页）都有完整汇总。
    sql = f"""
        WITH labels AS (
            SELECT rowid AS id, date, source, txn_id, category, direction, amount_cents,
                   {_merchant_label("merchant_raw")} AS merchant,
                   {_merchant_label("merchant_canonical")} AS canonical
            FROM transactions
        ), matched AS (
            SELECT id, date, source, txn_id, amount_cents FROM labels WHERE {where}
        ), totals AS (
            SELECT count(*) AS n, coalesce(sum(max(amount_cents, 0)), 0) AS expense,
                   -coalesce(sum(min(amount_cents, 0)), 0) AS refund FROM matched
        ), page AS (
            SELECT id FROM matched ORDER BY {page_order} LIMIT ? OFFSET ?
        )
        SELECT totals.*, t.txn_id, t.source, t.date, t.amount_cents,
               {_merchant_label("merchant_raw")} AS merchant,
               {_merchant_label("merchant_canonical")} AS canonical, t.category,
               t.product_raw AS product, t.transaction_type AS type,
               t.direction, t.merchant_counterparty
        FROM totals LEFT JOIN page ON true LEFT JOIN transactions t ON t.rowid = page.id
        ORDER BY {outer_order}
    """
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    rows = cursor.execute(sql, (*params, limit, offset)).fetchall()
    total, expense, refund = rows[0][:3]
    page = rows if rows[0]["txn_id"] is not None else []
    data = {
        "total": total,
        "returned": len(page),
        "has_more": offset + len(page) < total,
        "summary": {
            "count": total,
            "expense_yuan": yuan(expense),
            "refund_yuan": yuan(refund),
            "net_yuan": yuan(expense - refund),
        },
        "transactions": [_display_row(row) for row in page],
    }
    return ToolResult(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")),
        details={"txn_ids": [f"{row['source']}:{row['txn_id']}" for row in page]},
    )


def list_imports(conn: sqlite3.Connection, _args: dict[str, Any]) -> ToolResult:
    """显式投影导入批次元数据，文件名、原文与错误详情只留本机。"""
    rows = [{key: record[key] for key in _IMPORT_FIELDS} for record in db.load_import_history(conn)]
    return ToolResult(
        json.dumps({"count": len(rows), "imports": rows}, ensure_ascii=False, separators=(",", ":"))
    )
