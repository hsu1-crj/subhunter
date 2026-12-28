"""支付宝「开具交易流水证明」（手机端，密码 zip 内 GBK CSV）与旧版桌面格式解析。

格式知识来自开源实现（zsxsoft/my-beancount-scripts、jiegec/china_bean_importers）：
- 手机端：头部若干元信息行（含「起始时间：[...]」），表头 12 列，
  数据区以 `------` 开头的行结束；
- 旧版桌面：首行「支付宝交易记录明细查询」，前 4 行头、后 8 行尾，列名不同。
"""

from __future__ import annotations

import csv
import io
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from subhunter import mask, models
from subhunter.importers.base import parse_charge_time, read_member, stable_txn_id

# 确定性噪声过滤：内部资金流转，绝不进入台账拟合（borrowed: rsml/subscription-tracker）
TRANSFER_KEYWORDS = (
    "转账",
    "余额宝",
    "零钱",
    "理财",
    "信用卡还款",
    "充值",
    "提现",
    "红包",
    "亲属卡",
    "公益",
)

SKIP_STATUS = ("交易关闭", "冻结成功")
REFUND_STATUS = "退款成功"

# 现代（手机端）格式表头
MODERN_HEADER = [
    "交易时间",
    "交易分类",
    "交易对方",
    "对方账号",
    "商品说明",
    "收/支",
    "金额",
    "收付款方式",
    "交易状态",
    "交易订单号",
    "商家订单号",
    "备注",
]

# 旧版桌面格式表头（仅取我们需要的列）
OLD_HEADER = [
    "交易号",
    "商家订单号",
    "交易创建时间",
    "交易来源地",
    "类型",
    "交易对方",
    "商品名称",
    "金额（元）",
    "服务费（元）",
    "成功退款（元）",
    "备注",
    "资金状态",
]

OLD_FIRST_LINE = "支付宝交易记录明细查询"


def cents(raw: str) -> int:
    """金额字符串 → int 分。禁止 float（红线 §1.5）。"""
    s = raw.replace("¥", "").replace("￥", "").replace(",", "").replace(" ", "").strip()
    if s in ("", "/", "-"):
        return 0
    return int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _is_transfer(*texts: str) -> bool:
    joined = "".join(t for t in texts if t)
    return any(k in joined for k in TRANSFER_KEYWORDS)


def _csv_rows(data: bytes) -> list[list[str]]:
    for enc in ("utf-8-sig", "gbk"):  # UTF-8 必须优先，避免可解码为 GBK 的内容悄然乱码
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("无法以 GBK/UTF-8 解码账单内容")
    return [row for row in csv.reader(io.StringIO(text))]


def _find_header(rows: list[list[str]]) -> tuple[int, list[str]] | None:
    for i, row in enumerate(rows):
        cells = [c.strip() for c in row]
        if cells[:2] == MODERN_HEADER[:2] and MODERN_HEADER[9] in cells:
            return i, cells
        if cells and cells[0] == OLD_HEADER[0] and OLD_HEADER[6] in cells:
            return i, cells
    return None


def load(path: Path, password: str | None = None) -> list[models.Txn]:
    """解析支付宝账单文件（zip 内 CSV）。密码错误抛 ZipPasswordError。"""
    if path.read_bytes()[:2] != b"PK":  # 已解压的裸 CSV
        return parse_bytes(path.read_bytes())
    data = read_member(path, password, lambda _name: True)
    if not data:
        raise ValueError(f"zip 内未找到账单成员：{path}")
    return parse_bytes(data)


def parse_bytes(data: bytes) -> list[models.Txn]:
    rows = _csv_rows(data)
    found = _find_header(rows)
    if found is None:
        # 整体无表头：内容既非已知格式，交给上层按 UnsupportedBillError 处理
        raise ValueError("未找到支付宝账单表头行")
    header_idx, header = found
    old = header[0] == OLD_HEADER[0]
    col = {name: i for i, name in enumerate(header)}

    txns: list[models.Txn] = []
    for row in rows[header_idx + 1 :]:
        cells = [c.strip() for c in row]
        if not cells or not any(cells):
            continue
        if cells[0].startswith("-") or "----" in cells[0]:
            break
        try:
            if old:
                txn = _row_old(cells, col)
            else:
                txn = _row_modern(cells, col)
        except (KeyError, IndexError, ValueError):
            continue  # 尾部说明行等形态异常行直接跳过
        if txn is not None:
            txns.append(txn)
    return txns


def _row_modern(cells: list[str], col: dict[str, int]) -> models.Txn | None:
    status = cells[col["交易状态"]]
    if status in SKIP_STATUS:
        return None
    d, charged_at = parse_charge_time(cells[col["交易时间"]])
    id_column = col["交易订单号"]
    txn_id = stable_txn_id(cells[id_column] if id_column < len(cells) else "")
    amount = cents(cells[col["金额"]])
    direction = cells[col["收/支"]] or "不计收支"
    refund = status == REFUND_STATUS
    category_transfer = direction != "支出" and not refund
    if refund or direction == "收入":
        amount = -abs(amount)
    else:
        amount = abs(amount)
    merchant = cells[col["商品说明"]] or cells[col["交易对方"]]
    category = (
        models.CATEGORY_TRANSFER
        if category_transfer or _is_transfer(cells[col["交易分类"]], cells[col["商品说明"]])
        else None
    )
    return models.Txn(
        txn_id=txn_id,
        source=models.SOURCE_ALIPAY,
        date=d,
        charged_at=charged_at,
        amount_cents=amount,
        merchant_raw=merchant,
        category=category,
        memo_masked=mask.masked_memo(cells[col["备注"]]),
        merchant_counterparty=cells[col["交易对方"]],
        product_raw=cells[col["商品说明"]],
        transaction_type=cells[col["交易分类"]],
        direction=direction,
    )


def _row_old(cells: list[str], col: dict[str, int]) -> models.Txn | None:
    status = cells[col["交易状态"]]
    if status in SKIP_STATUS:
        return None
    d, charged_at = parse_charge_time(cells[col["交易创建时间"]])
    id_column = col["交易号"]
    txn_id = stable_txn_id(cells[id_column] if id_column < len(cells) else "")
    amount = cents(cells[col["金额（元）"]])
    direction = cells[col["收/支"]] or "不计收支"
    refund = status == REFUND_STATUS
    category_transfer = direction != "支出" and not refund
    if refund or direction == "收入":
        amount = -abs(amount)
    else:
        amount = abs(amount)
    merchant = cells[col["商品名称"]] or cells[col["交易对方"]]
    category = (
        models.CATEGORY_TRANSFER
        if category_transfer or _is_transfer(cells[col["类型"]], cells[col["商品名称"]])
        else None
    )
    return models.Txn(
        txn_id=txn_id,
        source=models.SOURCE_ALIPAY,
        date=d,
        charged_at=charged_at,
        amount_cents=amount,
        merchant_raw=merchant,
        category=category,
        memo_masked=mask.masked_memo(cells[col["备注"]]),
        merchant_counterparty=cells[col["交易对方"]],
        product_raw=cells[col["商品名称"]],
        transaction_type=cells[col["类型"]],
        direction=direction,
    )
