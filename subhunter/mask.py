"""脱敏（红线 §1.3 的实现处）：唯一允许接触原始 memo 的模块。

任何离开本机的数据（LLM 请求体）必须先过这里的函数。
正则无法可靠识别中文姓名；归一入口须直接跳过可能以联系人姓名为商户串的转账。
"""

from __future__ import annotations

import re

# 边界断言 (?<!\d)(?!\d)：防止长卡号内部嵌套匹配出「身份证/手机号」形态；
# 顺序（见 mask_text）：身份证 → 卡号 → 手机号 → ≥7 位兜底 → 卡尾号
# 兜底先于卡尾号：6 位尾号已被 *号* 吃掉，卡尾号只负责短号（≤5 位，兜底抓不到）
_ID_CARD = re.compile(
    r"(?<!\d)\d{6}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_BANK_CARD = re.compile(r"(?<!\d)\d{16,19}(?!\d)")
_PHONE = re.compile(r"(?<!\d)(?:\+86[ -]?)?1[3-9]\d(?:\d{8}|([ -])\d{4}\1\d{4})(?!\d)")
_EMAIL = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)+", re.ASCII)
# 卡号尾号：≤5 位短号过不了 ≥7 位兜底，只能按「尾号/末四位/后四位」标签识别
# （无标签会误伤金额）；6 位以上已由 _DIGIT_RUN 先行掩掉，故上限写 6 只为兜住顺序变化
_CARD_TAIL = re.compile(r"(?:尾号|末四位|后四位)[:：\s]*\d{4,6}(?!\d)")
_DIGIT_RUN = re.compile(r"\d{7,}")  # 兜底：任何 ≥7 位连续数字（订单号等）不出网

MASK_ID = "*身份证*"
MASK_CARD = "*卡号*"
MASK_PHONE = "*手机号*"
MASK_EMAIL = "*邮箱*"
MASK_CARD_TAIL = "*卡尾号*"
MASK_DIGITS = "*号*"

# 逐类探测：已脱敏文本命中即说明该字段仍会外发（样本/请求边界用）。
_FORBIDDEN: tuple[tuple[str, re.Pattern[str]], ...] = (
    (MASK_EMAIL, _EMAIL),
    (MASK_ID, _ID_CARD),
    (MASK_CARD, _BANK_CARD),
    (MASK_PHONE, _PHONE),
    (MASK_CARD_TAIL, _CARD_TAIL),
    (MASK_DIGITS, _DIGIT_RUN),
)

MEMO_MAX_LEN = 80


def mask_text(text: str) -> str:
    """替换文本中的身份证 / 卡号 / 手机号 / 卡尾号 / 长数字串。"""
    if not text:
        return text
    out = _EMAIL.sub(MASK_EMAIL, text)
    out = _ID_CARD.sub(MASK_ID, out)
    out = _BANK_CARD.sub(MASK_CARD, out)
    out = _PHONE.sub(MASK_PHONE, out)
    out = _DIGIT_RUN.sub(MASK_DIGITS, out)
    out = _CARD_TAIL.sub(MASK_CARD_TAIL, out)
    return out


def forbidden_fields(text: str) -> tuple[str, ...]:
    """文本里仍命中的禁止外发字段名（空元组 = 可外发）。

    用于外发前的二次探测：脱敏不会漏掉的短字段（如卡尾号）与标签字段只有这里能兜住。
    """
    if not text:
        return ()
    return tuple(name for name, pattern in _FORBIDDEN if pattern.search(text))


def masked_memo(raw_memo: str) -> str:
    """memo 落库前清洗 + 截断。"""
    out = mask_text(raw_memo).strip()
    if len(out) > MEMO_MAX_LEN:
        out = out[: MEMO_MAX_LEN - 1] + "…"
    return out


def llm_scrub(merchant_raw: str) -> str:
    """进入 LLM 请求体的商户串。商户原始串允许外发，但须先过本函数（红线 §1.3）。"""
    return mask_text(merchant_raw)
