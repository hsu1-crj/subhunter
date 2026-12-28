"""合成账单的 R5-lite 查询、隐私投影与分页。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import date

import pytest

from subhunter import db, mask
from subhunter.agent_query import list_imports, query_transactions
from subhunter.llm.agent import ToolError
from subhunter.models import Txn

BASE = Txn(
    txn_id="SYNTH-SEP-01",
    source="wechat",
    date=date(2026, 9, 1),
    amount_cents=1234,
    merchant_raw="PLAN_100% svc@example.test",
    merchant_canonical="Example",
    category="software",
    product_raw="Plan 138-1234-5678",
    transaction_type="商户消费",
    direction="支出",
    merchant_counterparty="合成甲",
    memo_masked="记在合成乙名下，电话 138 1234 5678",
)


@pytest.fixture()
def conn() -> Iterator[sqlite3.Connection]:
    connection = db.connect(":memory:")
    yield connection
    connection.close()


@pytest.fixture()
def populated(conn: sqlite3.Connection) -> sqlite3.Connection:
    db.insert_txns(
        conn,
        [
            BASE,
            replace(BASE, source="alipay", direction="收入", amount_cents=-235),
            replace(
                BASE,
                txn_id="SYNTH-OCT-01",
                date=date(2026, 10, 1),
                category=None,
                merchant_raw="Other",
                merchant_canonical=None,
                direction="",
                amount_cents=102,
            ),
            replace(BASE, txn_id="SYNTH-NOCOUNT", direction="不计收支", amount_cents=0),
            replace(
                BASE,
                txn_id="SYNTH-TRANSFER",
                category="transfer",
                merchant_raw="转账合成丙",
                amount_cents=999_999,
            ),
        ],
    )
    return conn


def test_summary_covers_all_matches_across_pages(populated: sqlite3.Connection) -> None:
    expected = {"count": 4, "expense_yuan": "13.36", "refund_yuan": "2.35", "net_yuan": "11.01"}
    result = query_transactions(populated, {"limit": 1})
    first = json.loads(result.content)
    assert first["summary"] == expected
    assert (first["returned"], first["total"], first["has_more"]) == (1, 4, True)
    assert result.details == {"txn_ids": ["wechat:SYNTH-OCT-01"]}
    result = query_transactions(populated, {"limit": 3, "offset": 1})
    last = json.loads(result.content)
    assert last["summary"] == expected
    assert last["returned"] == 3 and not last["has_more"]
    assert result.details["txn_ids"] == ["alipay:SYNTH-SEP-01", "wechat:SYNTH-NOCOUNT", BASE.key]
    assert "转账合成丙" not in result.content and "SYNTH-" not in result.content
    empty = query_transactions(populated, {"offset": 500})
    assert json.loads(empty.content) == {
        **first,
        "has_more": False,
        "returned": 0,
        "transactions": [],
    }
    assert empty.details == {"txn_ids": []}


@pytest.mark.parametrize(
    ("filters", "keys"),
    [
        (
            {
                "merchant": "eXaMpLe",
                "source": "alipay",
                "category": "software",
                "direction": "income",
                "date_from": "2026-09-01",
                "date_to": "2026-09-01",
            },
            ["alipay:SYNTH-SEP-01"],
        ),
        ({"merchant": "_100%", "direction": "expense"}, [BASE.key]),
        ({"merchant": "%_"}, []),
        ({"date_to": "2026-08-31"}, []),
        ({"direction": "neutral"}, ["wechat:SYNTH-OCT-01", "wechat:SYNTH-NOCOUNT"]),
        ({"category": "transfer"}, []),
        ({"merchant": "' OR 1=1 --"}, []),
    ],
)
def test_filters(populated: sqlite3.Connection, filters: dict, keys: list[str]) -> None:
    result = query_transactions(populated, filters)
    assert result.details["txn_ids"] == keys
    assert json.loads(result.content)["summary"]["count"] == len(keys)


def test_page_sizes_and_offsets_are_clamped(conn: sqlite3.Connection) -> None:
    db.insert_txns(conn, [replace(BASE, txn_id=f"SYNTH-{i:05d}") for i in range(10001)])
    assert json.loads(query_transactions(conn, {}).content)["returned"] == 50
    assert json.loads(query_transactions(conn, {"limit": 201}).content)["returned"] == 200
    first = query_transactions(conn, {"limit": 0, "offset": -5})
    assert first.details["txn_ids"] == ["wechat:SYNTH-00000"]
    last = query_transactions(conn, {"offset": 10**20})
    assert last.details["txn_ids"] == ["wechat:SYNTH-10000"]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"date_from": "20260201"}, "YYYY-MM-DD"),
        ({"date_to": "2026-02-30"}, "YYYY-MM-DD"),
        ({"date_from": "2026-03-01", "date_to": "2026-02-01"}, "不能晚于"),
        ({"source": "bank"}, "source"),
        ({"direction": "all"}, "direction"),
        ({"limit": True}, "limit"),
        ({"offset": "0"}, "offset"),
        ({"path": "notes.txt"}, "未知参数"),
    ],
)
def test_invalid_queries(conn: sqlite3.Connection, args: dict, message: str) -> None:
    with pytest.raises(ToolError, match=message):
        query_transactions(conn, args)


def test_private_fallbacks_and_freeform_memo_stay_local(conn: sqlite3.Connection) -> None:
    private = replace(
        BASE,
        txn_id="SYNTH-PRIVATE",
        merchant_raw="合成甲",
        merchant_canonical="合成甲",
        product_raw="",
        merchant_counterparty="合成甲",
    )
    legacy = replace(
        private,
        txn_id="SYNTH-LEGACY",
        merchant_raw="旧库合成丁",
        merchant_canonical=None,
        merchant_counterparty="",
    )
    mirrored = replace(
        BASE,
        txn_id="SYNTH-MIRROR",
        product_raw="合成甲的会员",
        merchant_canonical="合成甲的会员",
        transaction_type="SYNTH-MIRROR",
    )
    db.insert_txns(conn, [BASE, private, legacy, mirrored])
    result = query_transactions(conn, {})
    for secret in ("合成甲", "合成乙", "旧库合成丁", "SYNTH-", "merchant_counterparty", "txn_id"):
        assert secret not in result.content
    assert not mask.forbidden_fields(result.content)
    rows = json.loads(result.content)["transactions"]
    assert all(row["memo"] == "" for row in rows)
    assert any(row["merchant"].endswith(mask.MASK_EMAIL) for row in rows)
    assert any(row["product"].endswith(mask.MASK_PHONE) for row in rows)
    assert json.loads(query_transactions(conn, {"merchant": "合成甲"}).content)["total"] == 0


def test_imports_only_exposes_batch_metadata(conn: sqlite3.Connection) -> None:
    public = dict(
        imported_at="2026-09-01T10:30:00",
        source="alipay",
        date_start="2026-09-01",
        date_end="2026-09-01",
        count=4,
        inserted=1,
        skipped=3,
        corrected=1,
        status="partial_overlap",
    )
    db.record_import(
        conn,
        {
            **public,
            "display_name": "/tmp/合成甲/原始.csv",
            "content_hash": "file-hash",
            "error": "错误详情（可能含口令与账单行）",
        },
    )
    result = list_imports(conn, {})
    assert json.loads(result.content) == {"count": 1, "imports": [public]}
    assert result.details == {}
