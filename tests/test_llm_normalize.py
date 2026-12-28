"""normalize.py 单测：全 mock，绝不发真实网络请求。"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from subhunter import config, db
from subhunter.llm import normalize
from subhunter.models import Txn


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    return db.connect(tmp_path / "t.db")


def _cfg(llm: bool = True) -> config.Config:
    env = {"SUBHUNTER_DB_PATH": "/tmp/x.db"}
    if llm:
        env |= {
            config.ENV_BASE_URL: "http://fake/v1",
            config.ENV_API_KEY: "sk-test",
            config.ENV_MODEL: "m",
        }
    return config.Config.from_env(env)


def _txn(raw: str, txn_id: str = "1") -> Txn:
    return Txn(
        txn_id=txn_id,
        source="alipay",
        date=date(2026, 9, 1),
        amount_cents=2000,
        merchant_raw=raw,
    )


def test_rule_hit_no_llm_no_cache_write(conn: sqlite3.Connection) -> None:
    txns = [_txn("OPENAI-1234567"), _txn("ChatGPT Plus 订阅", "2")]
    db.insert_txns(conn, txns)
    calls: list[str] = []

    def llm(raw: str) -> dict:
        calls.append(raw)
        raise AssertionError("规则命中绝不应调 LLM")

    res = normalize.normalize_txns(conn, txns, _cfg(), llm_call=llm)
    assert res.cached_hits == 2
    assert res.llm_calls == 0 and res.llm_new == 0 and res.unresolved == 0
    assert txns[0].merchant_canonical == "OpenAI"
    assert txns[0].category == "digital_service"
    row = conn.execute(
        "SELECT merchant_canonical, category FROM transactions WHERE txn_id='2'"
    ).fetchone()
    assert row == ("OpenAI", "digital_service")


def test_cache_hit_no_request(conn: sqlite3.Connection) -> None:
    db.cache_put(conn, "某某小商户-编号", "某某云", "cloud")
    txns = [_txn("某某小商户-编号")]
    db.insert_txns(conn, txns)

    def llm(raw: str) -> dict:
        raise AssertionError("缓存命中绝不发请求")

    res = normalize.normalize_txns(conn, txns, _cfg(), llm_call=llm)
    assert res.cached_hits == 1
    assert txns[0].merchant_canonical == "某某云"


def test_llm_called_scrubbed_and_cached(conn: sqlite3.Connection) -> None:
    raw = "张三的小店 联系13800001111"
    txns = [_txn(raw)]
    db.insert_txns(conn, txns)
    seen: list[str] = []

    def llm(scrubbed: str) -> dict:
        seen.append(scrubbed)
        return {"canonical": "张三的小店", "category": "other"}

    res = normalize.normalize_txns(conn, txns, _cfg(), llm_call=llm)
    assert res.llm_new == 1 and res.llm_calls == 1 and res.unresolved == 0
    assert "*手机号*" in seen[0]  # 出网前已脱敏
    assert txns[0].merchant_canonical == "张三的小店"
    # 缓存已写：第二次跑零请求
    txns2 = [_txn(raw, "2")]
    db.insert_txns(conn, txns2)
    res2 = normalize.normalize_txns(conn, txns2, _cfg(), llm_call=llm)
    assert res2.cached_hits == 1 and res2.llm_calls == 0


def test_dedup_same_raw_one_call(conn: sqlite3.Connection) -> None:
    txns = [_txn("神秘商户X", str(i)) for i in range(5)]
    db.insert_txns(conn, txns)
    n = [0]

    def llm(s: str) -> dict:
        n[0] += 1
        return {"canonical": "神秘X", "category": "software"}

    res = normalize.normalize_txns(conn, txns, _cfg(), llm_call=llm)
    assert n[0] == 1
    assert res.llm_new == 1
    assert all(t.merchant_canonical == "神秘X" for t in txns)


def test_not_configured_unresolved_keeps_raw(conn: sqlite3.Connection) -> None:
    """LLM 未配置：规则层照常命中，未知商户计 unresolved 并保持原文，不抛异常。"""
    txns = [_txn("完全未知商户"), _txn("JetBrains 全家桶", "2")]
    db.insert_txns(conn, txns)

    res = normalize.normalize_txns(conn, txns, _cfg(llm=False))

    assert res.unresolved == 1
    assert res.cached_hits == 1  # 规则层命中 JetBrains
    by_raw = {t.merchant_raw: t for t in txns}
    assert by_raw["JetBrains 全家桶"].merchant_canonical == "JetBrains"
    assert by_raw["完全未知商户"].merchant_canonical == "完全未知商户"  # 原文兜底


def test_llm_failure_counts_unresolved_batch_continues(conn: sqlite3.Connection) -> None:
    txns = [_txn("商户A", "1"), _txn("商户B", "2")]
    db.insert_txns(conn, txns)

    def llm(s: str) -> dict:
        if "A" in s:
            raise RuntimeError("boom")
        return {"canonical": "B规", "category": "media"}

    res = normalize.normalize_txns(conn, txns, _cfg(), llm_call=llm)
    assert res.unresolved == 1 and res.llm_new == 1
    assert txns[0].merchant_canonical == "商户A"  # 失败保持原文
    assert txns[1].merchant_canonical == "B规"
    row = conn.execute("SELECT merchant_canonical FROM transactions WHERE txn_id='1'").fetchone()
    assert row == ("商户A",)


def test_llm_missing_canonical_unresolved(conn: sqlite3.Connection) -> None:
    txns = [_txn("商户C")]
    db.insert_txns(conn, txns)
    res = normalize.normalize_txns(conn, txns, _cfg(), llm_call=lambda s: {"category": "ai"})
    assert res.unresolved == 1
    assert txns[0].merchant_canonical == "商户C"


def test_item_progress_stably_counts_unique_cache_rules_and_failure(conn):
    txns = [_txn("Z未知", "1"), _txn("OpenAI", "2"), _txn("A缓存", "3"), _txn("Z未知", "4")]
    db.insert_txns(conn, txns)
    db.cache_put(conn, "A缓存", "合成咖啡", "food")
    progress = []

    def failed(_raw):
        raise RuntimeError("synthetic failure")

    result = normalize.normalize_txns(
        conn,
        txns,
        _cfg(),
        llm_call=failed,
        on_progress=lambda current, total, merchant: progress.append((current, total, merchant)),
    )
    assert progress == [(1, 3, "A缓存"), (2, 3, "OpenAI"), (3, 3, "Z未知")]
    assert result.llm_calls == 1 and result.unresolved == 1 and result.cached_hits == 2


def test_item_progress_offline_and_callback_failure_do_not_abort(conn):
    txns = [_txn("未知", "1"), _txn("OpenAI", "2")]
    db.insert_txns(conn, txns)
    seen = []

    def observer(current, total, merchant):
        seen.append((current, total, merchant))
        raise RuntimeError("synthetic observer failure")

    result = normalize.normalize_txns(conn, txns, _cfg(False), on_progress=observer)
    assert len(seen) == 2 and seen[-1][0:2] == (2, 2)
    assert result.unresolved == 1


def test_retry_observer_and_cost_sink_both_reach_default_client(conn, monkeypatch):
    captured = {}

    def client(cfg, on_usage=None, on_retry=None):
        captured.update(usage=on_usage, retry=on_retry)
        return lambda raw: {"canonical": "合成商户", "category": "food"}

    monkeypatch.setattr(normalize, "_default_llm_call", client)

    def retry(attempt, delay):
        return None

    normalize.normalize_txns(conn, [_txn("未知")], _cfg(), on_retry=retry)
    assert captured["retry"] is retry and callable(captured["usage"])


def test_transfer_excluded_from_llm_cache_and_merchant_updates(conn: sqlite3.Connection) -> None:
    from dataclasses import replace

    contact = replace(_txn("合成联系人"), category="transfer")
    same_brand = replace(_txn("ChatGPT Plus", "2"), category="transfer")
    txns = [contact, same_brand, _txn("ChatGPT Plus", "3")]
    db.insert_txns(conn, txns)
    seen = []
    result = normalize.normalize_txns(conn, txns, _cfg(), llm_call=seen.append)
    assert seen == [] and result.cached_hits == 1
    assert db.cache_get(conn, contact.merchant_raw) is None
    assert txns[:2] == [contact, same_brand]
    assert txns[2].merchant_canonical == "OpenAI"


def test_counterparty_fallback_stays_local_even_outside_transfer(conn: sqlite3.Connection) -> None:
    from dataclasses import replace

    sensitive = replace(_txn("服务费 合成收款人"), merchant_counterparty="合成收款人")
    safe = replace(_txn("合成宽带套餐", "2"), merchant_counterparty="合成收款人")
    txns = [sensitive, safe]
    db.insert_txns(conn, txns)
    seen = []

    def normalize_safe(text: str) -> dict:
        seen.append(text)
        return {"canonical": "宽带套餐", "category": "other"}

    result = normalize.normalize_txns(conn, txns, _cfg(), llm_call=normalize_safe)
    assert seen == [safe.merchant_raw] and result.unresolved == 1
    assert db.cache_get(conn, sensitive.merchant_raw) is None


def test_rollback_after_normalization_preserves_outer_transaction(conn: sqlite3.Connection) -> None:
    with pytest.raises(RuntimeError, match="回滚"):
        with db.transaction(conn):
            txns = [_txn("ChatGPT Plus")]
            db.insert_txns(conn, txns)
            normalize.normalize_txns(conn, txns, _cfg(False))
            raise RuntimeError("回滚导入")
    assert db.load_txns(conn) == []
