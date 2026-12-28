"""Spending rankings count purchases, net refunds and keep subscriptions separate."""

from datetime import date

from subhunter.models import Txn
from subhunter.spending import summarize_spending


def test_spending_ranks_merchants_and_frequency_without_income_or_subscriptions():
    txns = [
        Txn("lunch", "wechat", date(2026, 10, 1), 3000, "午餐", merchant_counterparty="合成面馆"),
        Txn("dinner", "wechat", date(2026, 10, 2), 3000, "晚餐", merchant_counterparty="合成面馆"),
        Txn("refund", "wechat", date(2026, 10, 3), -1000, "午餐", merchant_counterparty="合成面馆"),
        Txn("shop", "wechat", date(2026, 10, 2), 10000, "日用品", merchant_counterparty="合成超市"),
        Txn("income", "wechat", date(2026, 10, 2), -80000, "转账收入", category="transfer"),
        Txn("plan", "wechat", date(2026, 10, 3), 14000, "ChatGPT Plus"),
        Txn("old", "wechat", date(2026, 9, 30), 90000, "日用品", merchant_counterparty="合成超市"),
    ]
    result = summarize_spending(txns, "2026-10")
    assert result.total_cents == 15000
    assert [(r.name, r.amount_cents) for r in result.merchants] == [
        ("合成超市", 10000),
        ("合成面馆", 5000),
    ]
    assert [(r.name, r.purchases) for r in result.frequency] == [("合成面馆", 2), ("合成超市", 1)]
    assert [(r.name, r.amount_cents) for r in result.categories] == [
        ("购物", 10000),
        ("餐饮与外卖", 5000),
    ]
    assert set(result.frequency[0].evidence) == {"wechat:lunch", "wechat:dinner", "wechat:refund"}


def test_unknown_stays_visible_and_refund_only_merchant_reduces_total():
    rows = [
        Txn("a", "alipay", date(2026, 10, 1), 5000, "合成未知产品"),
        Txn("b", "alipay", date(2026, 10, 2), -2000, "合成历史订单退款"),
    ]
    summary = summarize_spending(rows, "2026-10")
    assert summary.total_cents == 3000
    assert summary.unclassified == 1
    assert summary.frequency[0].name == "合成未知产品"
    assert summary.merchants[-1].purchases == 0
