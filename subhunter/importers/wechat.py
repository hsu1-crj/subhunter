"""微信支付账单解析：密码 zip 内含 xlsx（openpyxl read_only）或 CSV。

新版导出为 xlsx：前 16 行元信息、第 17 行表头——但行数随版本波动，
实现上扫描首个单元格序列为「交易时间,交易类型,…」的行定位表头，而非硬编码 17。
空值占位统一为 `/`。
"""

from __future__ import annotations

import csv
import io
from datetime import datetime, time
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.styles.numbers import is_datetime

from subhunter import mask, models
from subhunter.importers.base import (
    InvalidTransactionIdError,
    is_xlsx_zip,
    parse_charge_time,
    read_member,
    stable_txn_id,
)

HEADER = [
    "交易时间",
    "交易类型",
    "交易对方",
    "商品",
    "收/支",
    "金额(元)",
    "支付方式",
    "当前状态",
    "交易单号",
    "商户单号",
    "备注",
]

# 确定性噪声过滤：内部资金流转（borrowed: rsml/subscription-tracker）
TRANSFER_KEYWORDS = (
    "零钱通",
    "转账",
    "红包",
    "亲属卡",
    "信用卡还款",
    "理财",
    "充值",
    "提现",
)

# 成功态白名单：仅这些（及含「已退款」）计入；空/退款失败/待确认等一律跳过
OK_STATUS = {
    "支付成功",
    "已转账",
    "充值成功",
    "已存入零钱",
    "提现已到账",
    "已收钱",
    "已全额退款",
}

CSV_MARKER = "微信支付账单明细"


def cents(raw) -> int:
    """金额（字符串或数值单元格）→ int 分。禁止 float（红线 §1.5）。"""
    s = str(raw).replace("¥", "").replace("￥", "").replace(",", "").replace(" ", "").strip()
    if s in ("", "/", "-"):
        return 0
    return int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _cell(v) -> str:
    """xlsx 单元格 → 字符串；`/` 与 None 归一为空串。"""
    if v is None:
        return ""
    s = str(v).strip()
    return "" if s == "/" else s


def load(path: Path, password: str | None = None) -> list[models.Txn]:
    """解析微信账单 zip（内含 xlsx 或 CSV）。密码错误抛 ZipPasswordError。"""
    data = path.read_bytes()
    if data[:2] != b"PK":  # 已解压的裸 CSV
        return _parse_csv(data)
    if is_xlsx_zip(data):  # 裸 xlsx 本体（xlsx 本质是 zip，非密码容器）
        return _parse_xlsx(data)
    data = read_member(path, password, lambda _name: True)
    if not data:
        raise ValueError(f"zip 内未找到账单成员：{path}")
    if is_xlsx_zip(data):
        return _parse_xlsx(data)
    return _parse_csv(data)


def _is_header(cells: list[str]) -> bool:
    return len(cells) >= len(HEADER) and cells[:2] == HEADER[:2] and HEADER[8] in cells


def _txn_from(cells: list[str], col: dict[str, int]) -> models.Txn | None:
    status = cells[col["当前状态"]]
    if status not in OK_STATUS and "已退款" not in status:
        return None
    d, charged_at = parse_charge_time(cells[col["交易时间"]])
    id_column = col["交易单号"]
    txn_id = stable_txn_id(cells[id_column] if id_column < len(cells) else "")
    amount = cents(cells[col["金额(元)"]])
    direction = cells[col["收/支"]] or "不计收支"
    # 原支付单可能更新为“已全额退款”；仅独立收入退款行冲减，避免退款扣两遍。
    refunded = "退款" in status or "退款" in cells[col["交易类型"]]
    refund_income = refunded and direction == "收入"
    amount = -abs(amount) if direction == "收入" else abs(amount)
    merchant = cells[col["商品"]] or cells[col["交易对方"]]
    category = (
        models.CATEGORY_TRANSFER
        if (direction != "支出" and not refund_income)
        or any(k in cells[col["交易类型"]] for k in TRANSFER_KEYWORDS)
        else None
    )
    return models.Txn(
        txn_id=txn_id,
        source=models.SOURCE_WECHAT,
        date=d,
        charged_at=charged_at,
        amount_cents=amount,
        merchant_raw=merchant,
        category=category,
        memo_masked=mask.masked_memo(cells[col["备注"]]),
        merchant_counterparty=cells[col["交易对方"]],
        product_raw=cells[col["商品"]],
        transaction_type=cells[col["交易类型"]],
        direction=direction,
    )


def _parse_xlsx(data: bytes) -> list[models.Txn]:
    # read_only：流式读取，账单文件可能到几十 MB（AGENTS.md §2 决策：openpyxl 唯一依赖）
    wb = load_workbook(BytesIO(data), read_only=True, data_only=True)
    try:
        ws = wb.active
        assert ws is not None
        txns: list[models.Txn] = []
        col: dict[str, int] = {}
        header_seen = False
        for row in ws.iter_rows():
            cells = [_cell(cell.value) for cell in row]
            if not header_seen:
                if _is_header(cells):
                    col = {name: i for i, name in enumerate(cells) if name}
                    header_seen = True
                continue
            if not cells or not cells[0]:
                continue  # 尾部空行/汇总行
            when = row[col["交易时间"]]
            # Excel 的纯日期也会被读成午夜 datetime，由单元格格式区分。
            if (
                isinstance(when.value, datetime)
                and when.value.time() == time.min
                and is_datetime(when.number_format.lower()) == "date"
            ):
                cells[col["交易时间"]] = when.value.date().isoformat()
            raw_id = row[col["交易单号"]].value if len(row) > col["交易单号"] else None
            if not isinstance(raw_id, str):
                try:
                    parse_charge_time(cells[0])
                except ValueError:
                    continue  # 空行、汇总行
                raise InvalidTransactionIdError("交易单号必须为文本；请重新导出原始账单")
            try:
                txn = _txn_from(cells, col)
            except (KeyError, IndexError, ValueError):
                continue
            if txn is not None:
                txns.append(txn)
        if not header_seen:
            raise ValueError("未找到微信账单表头行")
        return txns
    finally:
        wb.close()


def _parse_csv(data: bytes) -> list[models.Txn]:
    for enc in ("utf-8-sig", "gbk"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("无法以 UTF-8/GBK 解码账单内容")
    if CSV_MARKER not in text and "微信支付" not in text:
        raise ValueError("CSV 缺少「微信支付账单明细」特征")
    txns: list[models.Txn] = []
    col: dict[str, int] = {}
    header_seen = False
    for row in csv.reader(io.StringIO(text)):
        cells = [c.strip() for c in row]
        if not header_seen:
            if _is_header(cells):
                col = {name: i for i, name in enumerate(cells) if name}
                header_seen = True
            continue
        if not cells or not cells[0] or cells[0].startswith("-"):
            continue
        try:
            txn = _txn_from(cells, col)
        except (KeyError, IndexError, ValueError):
            continue
        if txn is not None:
            txns.append(txn)
    if not header_seen:
        raise ValueError("未找到微信账单表头行")
    return txns
