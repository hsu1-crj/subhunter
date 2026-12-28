"""微信导入器 golden 测试（xlsx 与 CSV 双格式，fixtures 100% 合成）。"""

from __future__ import annotations

import sys
import zipfile as _zipfile
from datetime import date, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from subhunter.importers import ZipPasswordError, load, sniff  # noqa: E402
from subhunter.importers.base import UnsupportedBillError  # noqa: E402
from tools import make_fixtures  # noqa: E402

PWD = make_fixtures.PASSWORD


@pytest.fixture(scope="module")
def fx(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    return make_fixtures.make_all(tmp_path_factory.mktemp("wechat_fx"))


@pytest.fixture(scope="module")
def xlsx(fx: dict[str, Path]) -> list:
    return load(fx["wechat_zip"], PWD)


@pytest.fixture(scope="module")
def csv_txns(fx: dict[str, Path]) -> list:
    return load(fx["wechat_csv"], PWD)


def test_sniff(fx: dict[str, Path]) -> None:
    assert sniff(fx["wechat_zip"]) == "wechat"
    assert sniff(fx["wechat_csv"]) == "wechat"


def test_wrong_password(fx: dict[str, Path]) -> None:
    with pytest.raises(ZipPasswordError) as ei:
        load(fx["wechat_zip"], "123456")
    assert "开具记录" in str(ei.value)


def test_xlsx_count_and_keys(xlsx: list) -> None:
    # 41 行数据 − 2 行白名单外状态（退款失败 / 占位 "/"）
    assert len(xlsx) == 39
    assert len({t.key for t in xlsx}) == len(xlsx)
    assert all(t.source == "wechat" for t in xlsx)


def test_xlsx_header_found_by_scan_not_row_number(xlsx: list) -> None:
    # 表头第 18 行（16 元信息 + 空行）；解析靠扫描，找到了数据即证明
    assert any(t.merchant_raw == "ChatGPT Plus" for t in xlsx)


def test_xlsx_price_hike(xlsx: list) -> None:
    claude = [
        t.amount_cents
        for t in sorted((t for t in xlsx if t.merchant_raw == "Claude Pro"), key=lambda t: t.date)
        if t.amount_cents > 0
    ]
    assert claude == [14000, 15500, 15500]


def test_xlsx_full_refund_negative(xlsx: list) -> None:
    refunds = [t for t in xlsx if t.amount_cents < 0]
    assert [(t.merchant_raw, t.amount_cents) for t in refunds] == [
        ("GitHub Copilot月度退款", -3500)
    ]


def test_xlsx_duplicate_24h(xlsx: list) -> None:
    dup = [t for t in xlsx if t.merchant_raw == "腾讯视频VIP月卡"]
    assert [t.amount_cents for t in dup] == [3000, 3000]
    assert [t.charged_at for t in dup] == [datetime(2026, 7, 20, 9), datetime(2026, 7, 20, 20)]


def test_xlsx_transfer_noise(xlsx: list) -> None:
    transfers = [t for t in xlsx if t.category == "transfer"]
    assert len(transfers) == 8
    names = {t.merchant_raw for t in transfers}
    assert "零钱通-转入" in names and "提现到银行卡" in names


def test_xlsx_memo_masked(xlsx: list) -> None:
    t = next(t for t in xlsx if t.merchant_raw == "对象存储月费")
    assert t.memo_masked == "工单*号*"  # ≥7 位数字串不出库


def test_xlsx_skipped_statuses(xlsx: list) -> None:
    assert not [t for t in xlsx if t.merchant_raw in ("退款失败订单", "待确认订单")]


def test_csv_count_and_refund(csv_txns: list) -> None:
    # 9 行 − 1 行退款失败
    assert len(csv_txns) == 8
    refunds = [t for t in csv_txns if t.amount_cents < 0]
    assert [(t.merchant_raw, t.amount_cents) for t in refunds] == [("大会员退款", -2500)]


def test_csv_transfer_noise(csv_txns: list) -> None:
    transfers = [t for t in csv_txns if t.category == "transfer"]
    assert {t.merchant_raw for t in transfers} == {"零钱通-转入", "发出的红包"}


@pytest.fixture(scope="module")
def bare_xlsx(fx: dict[str, Path], tmp_path_factory: pytest.TempPathFactory) -> Path:
    """从密码 zip 中解出的裸 xlsx 本体。"""
    out = tmp_path_factory.mktemp("bare_xlsx") / "微信支付账单明细(合成).xlsx"
    with _zipfile.ZipFile(fx["wechat_zip"]) as zf:
        name = zf.namelist()[0]
        out.write_bytes(zf.read(name, pwd=PWD.encode()))
    return out


def test_bare_xlsx_matches_zip(bare_xlsx: Path, xlsx: list) -> None:
    assert sniff(bare_xlsx) == "wechat"
    assert [(t.date, t.merchant_raw, t.amount_cents) for t in load(bare_xlsx)] == [
        (t.date, t.merchant_raw, t.amount_cents) for t in xlsx
    ]


def test_plain_zip_not_mistaken_as_xlsx(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """非账单普通 zip 不误判为 xlsx 本体，仍按容器走 read_member。"""
    plain = tmp_path_factory.mktemp("plain") / "plain.zip"
    with _zipfile.ZipFile(plain, "w") as zf:
        zf.writestr("notes.txt", "hello")
    with pytest.raises(UnsupportedBillError):
        load(plain, None)


def _synthetic_wechat_row(txn_id="001 AB", direction="支出", status="支付成功", kind="商户消费"):
    return [
        "2026-10-01",
        kind,
        "Synthetic Shop",
        "Synthetic Meal",
        direction,
        "10.00",
        "零钱",
        status,
        txn_id,
        "",
        "工单13800138000",
    ]


@pytest.mark.parametrize("encoding", ["utf-8-sig", "gbk"])
def test_wechat_csv_id_whitespace_and_repeated_header(encoding):
    import csv
    import io

    from subhunter.importers import wechat
    from subhunter.importers.base import InvalidTransactionIdError

    def bill(txn_id):
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([wechat.CSV_MARKER])
        writer.writerow(wechat.HEADER)
        writer.writerow(_synthetic_wechat_row(txn_id))
        writer.writerow(wechat.HEADER)
        writer.writerow(["支出合计", "10.00"])
        return buf.getvalue().encode(encoding)

    parsed = wechat._parse_csv(bill("\t001 AB \t"))
    assert len(parsed) == 1 and parsed[0].txn_id == "001 AB"
    assert (parsed[0].date, parsed[0].charged_at) == (date(2026, 10, 1), None)
    with pytest.raises(InvalidTransactionIdError):
        wechat._parse_csv(bill("/"))


def test_xlsx_native_date_and_midnight(tmp_path: Path) -> None:
    from openpyxl import Workbook

    from subhunter.importers import wechat

    book = Workbook()
    sheet = book.active
    sheet.append(wechat.HEADER)
    times = [date(2026, 9, 1), datetime(2026, 9, 2), datetime(2026, 9, 3, 23, 55)]
    for i, when in enumerate(times):
        row = _synthetic_wechat_row(f"W{i}")
        row[0] = when
        sheet.append(row)
    path = tmp_path / "synthetic.xlsx"
    book.save(path)
    book.close()

    assert [(t.date, t.charged_at) for t in wechat.load(path)] == [
        (date(2026, 9, 1), None),
        (date(2026, 9, 2), datetime(2026, 9, 2)),
        (date(2026, 9, 3), datetime(2026, 9, 3, 23, 55)),
    ]


def test_wechat_xlsx_rejects_lossy_numeric_ids():
    from io import BytesIO

    from openpyxl import Workbook

    from subhunter.importers import wechat
    from subhunter.importers.base import InvalidTransactionIdError

    wb = Workbook()
    ws = wb.active
    ws.append(wechat.HEADER)
    ws.append(_synthetic_wechat_row(12345678901234567890))
    buf = BytesIO()
    wb.save(buf)
    wb.close()
    with pytest.raises(InvalidTransactionIdError):
        wechat._parse_xlsx(buf.getvalue())


@pytest.mark.parametrize(
    ("direction", "status", "kind", "amount", "category"),
    [
        ("收入", "已收钱", "收款", -1000, "transfer"),
        ("不计收支", "支付成功", "零钱充值", 1000, "transfer"),
        ("收入", "已全额退款", "退款", -1000, None),
        ("支出", "已全额退款", "商户消费", 1000, None),
        ("支出", "已转账", "转账", 1000, "transfer"),
    ],
)
def test_wechat_direction_and_original_merchant_evidence(direction, status, kind, amount, category):
    from subhunter.importers import wechat

    txn = wechat._txn_from(
        _synthetic_wechat_row(direction=direction, status=status, kind=kind),
        {name: i for i, name in enumerate(wechat.HEADER)},
    )
    assert txn.amount_cents == amount and txn.category == category
    assert txn.merchant_counterparty == "Synthetic Shop" and txn.product_raw == "Synthetic Meal"
    assert txn.transaction_type == kind and txn.direction == direction
    assert "13800138000" not in txn.memo_masked


def test_wechat_placeholder_direction_is_explicit_non_spending():
    from subhunter.importers import wechat

    cells = [wechat._cell(v) for v in _synthetic_wechat_row(direction="/")]
    txn = wechat._txn_from(cells, {name: i for i, name in enumerate(wechat.HEADER)})
    assert txn.direction == "不计收支" and txn.category == "transfer"
