"""mask.py 红线单测（AGENTS.md §12：必须覆盖）。表驱动：trigger / negative / boundary。"""

from __future__ import annotations

import pytest

from subhunter.mask import (
    MASK_CARD,
    MASK_CARD_TAIL,
    MASK_DIGITS,
    MASK_EMAIL,
    MASK_ID,
    MASK_PHONE,
    forbidden_fields,
    mask_text,
    masked_memo,
)

# ---- 手机号 ----


@pytest.mark.parametrize(
    ("text", "masked"),
    [
        # trigger
        ("给张三转账 13812345678 快", f"给张三转账 {MASK_PHONE} 快"),
        ("15999999999", MASK_PHONE),
        # negative：不是手机号 ≠ 不脱敏——10/12 位数字串落入 ≥7 位兜底
        ("1381234567", MASK_DIGITS),  # 10 位
        ("913812345678", MASK_DIGITS),  # 前贴 9，非手机号形态，兜底掩掉
    ],
)
def test_phone(text: str, masked: str) -> None:
    assert mask_text(text) == masked


@pytest.mark.parametrize("phone", ["138-1234-5678", "138 1234 5678", "+86 138-1234-5678"])
def test_formatted_phone(phone: str) -> None:
    assert mask_text(phone) == MASK_PHONE
    assert forbidden_fields(phone) == (MASK_PHONE,)


def test_email_masks_whole_address_before_numeric_parts() -> None:
    text = "联系13812345678+bill@example.org，费用 88.99 元"
    assert mask_text(text) == f"联系{MASK_EMAIL}，费用 88.99 元"
    assert MASK_EMAIL in forbidden_fields(text)
    assert not forbidden_fields(mask_text(text))


# ---- 卡号 / 身份证 ----


@pytest.mark.parametrize(
    ("text", "masked"),
    [
        # trigger：16~19 位卡号
        ("扣款卡 6222020200112233", f"扣款卡 {MASK_CARD}"),
        ("6222020200112233444", MASK_CARD),  # 19 位
        # 身份证（18 位含校验 X）优先于卡号
        ("11010119900307851X", MASK_ID),
        # negative：短数字不动
        ("订单 123456", "订单 123456"),
        # 兜底：≥7 位连续数字（交易号）替换为 *号*
        ("交易号 202610190001234", f"交易号 {MASK_DIGITS}"),
    ],
)
def test_card_and_id(text: str, masked: str) -> None:
    assert mask_text(text) == masked


# ---- memo 清洗 ----


def test_memo_truncates_to_limit() -> None:
    long_memo = "备注" + "x" * 200
    out = masked_memo(long_memo)
    assert len(out) == 80
    assert out.endswith("…")


def test_memo_masks_and_strips() -> None:
    assert masked_memo("  尾号 6222020200112233  ") == f"尾号 {MASK_CARD}"


def test_empty_stays_empty() -> None:
    assert mask_text("") == ""
    assert masked_memo("") == ""


# ---- 卡尾号（≤4 位，数字兜底抓不到）----

_SYNTHETIC_PHONE = "1" + "3800000001"


@pytest.mark.parametrize(
    ("text", "masked"),
    [
        # trigger：带标签的短尾号，连标签一起替换
        ("尾号 8899 的卡", f"{MASK_CARD_TAIL} 的卡"),
        ("末四位:1234", MASK_CARD_TAIL),
        ("后四位 6222", MASK_CARD_TAIL),
        # negative：无标签的短数字（金额/期数）不动
        ("金额 88.99 元", "金额 88.99 元"),
        ("第 2026 期", "第 2026 期"),
    ],
)
def test_card_tail(text: str, masked: str) -> None:
    assert mask_text(text) == masked


def test_forbidden_fields_flags_unsafe_and_clears_scrubbed() -> None:
    raw = f"张三 尾号8899 卡 6222020200112233 电话 {_SYNTHETIC_PHONE} 交易号 202610190001234"
    assert set(forbidden_fields(raw)) == {MASK_CARD_TAIL, MASK_CARD, MASK_PHONE, MASK_DIGITS}
    assert forbidden_fields(mask_text(raw)) == ()
    assert forbidden_fields("") == ()
