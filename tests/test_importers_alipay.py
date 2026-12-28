"""支付宝导入器 golden 测试（fixtures 100% 合成，红线 §1.7）。"""

from __future__ import annotations

import sys
import zipfile
from datetime import date, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # 仓库根（namespace pkg tools）

from subhunter.importers import (  # noqa: E402
    UnsupportedBillError,
    ZipPasswordError,
    load,
    sniff,
)
from tools import make_fixtures  # noqa: E402

PWD = make_fixtures.PASSWORD


@pytest.fixture(scope="module")
def fx(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    return make_fixtures.make_all(tmp_path_factory.mktemp("alipay_fx"))


@pytest.fixture(scope="module")
def txns(fx: dict[str, Path]) -> list:
    return load(fx["alipay_zip"], PWD)


def test_sniff(fx: dict[str, Path]) -> None:
    assert sniff(fx["alipay_zip"]) == "alipay"


def test_wrong_password(fx: dict[str, Path]) -> None:
    with pytest.raises(ZipPasswordError) as ei:
        load(fx["alipay_zip"], "000000")
    assert "开具记录" in str(ei.value)


def test_missing_password_also_actionable(fx: dict[str, Path]) -> None:
    with pytest.raises(ZipPasswordError):
        load(fx["alipay_zip"], None)


def test_unknown_file(tmp_path: Path) -> None:
    p = tmp_path / "junk.bin"
    p.write_bytes(b"definitely not a bill")
    with pytest.raises(UnsupportedBillError) as ei:
        load(p)
    assert "alipay" in str(ei.value) and "wechat" in str(ei.value)


def test_count_and_idempotent_keys(txns: list) -> None:
    # 60 行数据 − 2 行跳过状态（交易关闭/冻结成功）
    assert len(txns) == 58
    assert len({t.key for t in txns}) == len(txns)
    assert all(t.source == "alipay" for t in txns)


def test_price_hike_sequence_exact_cents(txns: list) -> None:
    netease = [t for t in txns if t.merchant_raw == "网易云音乐黑胶VIP"]
    amounts = [t.amount_cents for t in sorted(netease, key=lambda t: t.date)]
    assert amounts == [1100] * 5 + [1500] * 5


def test_refund_is_negative(txns: list) -> None:
    refunds = [t for t in txns if t.amount_cents < 0]
    assert [(t.merchant_raw, t.amount_cents) for t in refunds] == [
        ("Claude Pro月度订阅退款", -14000)
    ]


def test_claude_pro_hike(txns: list) -> None:
    charges = [
        t.amount_cents
        for t in txns
        if t.merchant_raw == "Claude Pro月度订阅" and t.amount_cents > 0
    ]
    assert charges == [14000, 15500]


def test_duplicate_charge_within_24h(txns: list) -> None:
    dup = [t for t in txns if t.merchant_raw == "JetBrains All Products Pack"]
    assert len(dup) == 2
    assert [t.amount_cents for t in dup] == [24800, 24800]
    assert [t.charged_at for t in dup] == [datetime(2026, 9, 10, 10), datetime(2026, 9, 10, 22)]


def test_thousands_separator_and_yen_signs(txns: list) -> None:
    by_merchant = {t.merchant_raw: t.amount_cents for t in txns}
    assert by_merchant["百度网盘超级会员年卡"] == 128000  # ￥1,280.00
    assert by_merchant["GitHub Copilot年费"] == 129900  # ￥1,299.00
    assert by_merchant["OpenAI,ChatGPT Plus订阅"] == 14500  # 含逗号商品名（引号转义）
    assert by_merchant["iCloud储存空间8GB"] == 800


def test_transfer_noise_categorized(txns: list) -> None:
    transfers = [t for t in txns if t.category == "transfer"]
    assert len(transfers) == 7
    names = {t.merchant_raw for t in transfers}
    assert "余额宝-自动转入" in names
    assert "信用卡还款" in names
    assert "公益捐赠" in names
    # 非噪声订阅不得被误标
    assert all(t.category is None for t in txns if t.merchant_raw == "网易云音乐黑胶VIP")


def test_cross_year_subscription(txns: list) -> None:
    cursor = sorted(
        (t for t in txns if t.merchant_raw == "Cursor Pro月度订阅"), key=lambda t: t.date
    )
    assert [t.date.isoformat() for t in cursor] == ["2025-11-30", "2025-12-31", "2026-01-31"]


def test_skipped_statuses_absent(txns: list) -> None:
    assert not [t for t in txns if t.merchant_raw in ("已关闭订单", "冻结订单")]


def test_memo_is_masked_before_storage(txns: list) -> None:
    t = next(t for t in txns if t.merchant_raw == "视频月卡")
    assert t.memo_masked == "联系客服*手机号*"


def test_old_desktop_format(tmp_path: Path) -> None:
    """旧版桌面导出（首行「支付宝交易记录明细查询」，GBK，头尾行）。"""
    lines = [
        "支付宝交易记录明细查询",
        "起始时间:[2025-01-01 00:00:00]    终止时间:[2025-04-01 00:00:00]",
        "",
        "交易号,商家订单号,交易创建时间,交易来源地,类型,交易对方,商品名称,金额（元）,收/支,交易状态,服务费（元）,成功退款（元）,备注,资金状态",
        "T1,M1,2025-03-01,上海,转账,张三,转账,66.00,支出,交易成功,0.00,0.00,,资金转移",
        "T2,M2,2025-03-02 10:00:00,沪,娱乐,某视频,视频月卡,30.00,支出,交易成功,0.00,0.00,,已收入",
        "T3,M3,2025-03-03 10:00:00,上海,文化娱乐,某视频,视频月卡退款,30.00,收入,退款成功,0.00,30.00,,已退款",  # noqa: E501
        "---------------------------------交易记录明细列表截止--------------------------------",
    ]
    p = tmp_path / "old_alipay.csv.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("old.csv", "\n".join(lines).encode("gbk"))
    assert sniff(p) == "alipay"
    txns = load(p)
    assert (txns[0].date, txns[0].charged_at) == (date(2025, 3, 1), None)
    assert txns[1].charged_at == datetime(2025, 3, 2, 10)
    assert [(t.txn_id, t.amount_cents, t.category) for t in txns] == [
        ("T1", 6600, "transfer"),
        ("T2", 3000, None),
        ("T3", -3000, None),
    ]


def test_plain_csv_sniff_and_load(tmp_path: Path) -> None:
    """解压后的裸 CSV（GBK）也应可嗅探与导入。"""
    import csv as _csv
    import io

    buf = io.StringIO()
    w = _csv.writer(buf, lineterminator="\n")
    w.writerow(["支付宝交易流水证明（合成）"])
    w.writerow(["起始时间：[2026-01-01 00:00:00]"])
    w.writerow(
        [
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
    )
    w.writerow(
        [
            "2026-01-05 10:00:00",
            "文化休闲",
            "某平台",
            "acct",
            "月卡",
            "支出",
            "￥10.00",
            "余额",
            "交易成功",
            "X1",
            "M1",
            "",
        ]
    )
    p = tmp_path / "plain.csv"
    p.write_bytes(buf.getvalue().encode("gbk"))
    assert sniff(p) == "alipay"
    txns = load(p)
    assert len(txns) == 1 and txns[0].amount_cents == 1000


@pytest.mark.parametrize("encoding", ["gbk", "utf-8-sig"])
def test_alipay_id_whitespace_encoding_and_missing_id(encoding):
    import csv
    import io

    from subhunter.importers import alipay
    from subhunter.importers.base import InvalidTransactionIdError

    def bill(txn_id):
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(alipay.MODERN_HEADER)
        writer.writerow(
            [
                "2026-10-01",
                "餐饮",
                "Synthetic Shop",
                "",
                "Synthetic Meal",
                "支出",
                "10.00",
                "余额",
                "交易成功",
                txn_id,
                "",
                "",
            ]
        )
        writer.writerow(alipay.MODERN_HEADER)  # 重复表头不能成为交易/汇总金额。
        writer.writerow(["合计", "", "", "", "", "", "10.00"])
        return buf.getvalue().encode(encoding)

    assert alipay.parse_bytes(bill("\t001 AB \t"))[0].txn_id == "001 AB"
    with pytest.raises(InvalidTransactionIdError):
        alipay.parse_bytes(bill(" \t "))


def test_alipay_income_and_refund_spending_direction():
    from subhunter.importers import alipay
    from subhunter.models import CATEGORY_TRANSFER

    col = {name: i for i, name in enumerate(alipay.MODERN_HEADER)}
    row = [
        "2026-10-01",
        "收款",
        "Synthetic Shop",
        "",
        "Synthetic Goods",
        "收入",
        "10.00",
        "余额",
        "交易成功",
        "INCOME1",
        "",
        "",
    ]
    income = alipay._row_modern(row, col)
    assert income.amount_cents == -1000 and income.category == CATEGORY_TRANSFER
    assert income.merchant_counterparty == "Synthetic Shop"
    assert income.product_raw == "Synthetic Goods" and income.direction == "收入"
    row[col["交易状态"]] = "退款成功"
    refund = alipay._row_modern(row, col)
    assert refund.amount_cents == -1000 and refund.category is None
