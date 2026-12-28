"""make_fixtures 生成器测试：确定性（同参同输出）、双格式、密码 zip、可调计数。"""

from __future__ import annotations

import hashlib
import sys
from collections import defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from subhunter import db  # noqa: E402
from subhunter.auditor.pipeline import run_import  # noqa: E402
from subhunter.config import Config  # noqa: E402
from subhunter.importers import load, sniff  # noqa: E402
from subhunter.ledger import build_services  # noqa: E402
from subhunter.llm.normalize import normalize_txns  # noqa: E402
from subhunter.merchant_profile import (  # noqa: E402
    ORDINARY,
    USAGE_OR_MIXED,
    profile_merchant,
)
from subhunter.models import Txn  # noqa: E402
from tools import make_fixtures  # noqa: E402

PWD = make_fixtures.PASSWORD


def _digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def fx(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    return make_fixtures.make_all(tmp_path_factory.mktemp("mf1"))


def test_deterministic_same_args_same_bytes(tmp_path: Path) -> None:
    a = make_fixtures.make_all(tmp_path / "a")
    b = make_fixtures.make_all(tmp_path / "b")
    assert sorted(a) == ["alipay_zip", "wechat_csv", "wechat_zip"]
    for k in a:
        assert _digest(a[k]) == _digest(b[k]), f"{k} 非确定"


def test_all_password_999999_and_loadable(fx: dict[str, Path]) -> None:
    for k, p in fx.items():
        assert sniff(p) is not None
        txns = load(p, PWD)
        assert txns, f"{k} 解析为空"
        assert len({t.key for t in txns}) == len(txns)


def test_wrong_password_rejected(fx: dict[str, Path]) -> None:
    from subhunter.importers import ZipPasswordError

    with pytest.raises(ZipPasswordError):
        load(fx["wechat_zip"], "888888")


def test_counts_are_parameterised(tmp_path: Path) -> None:
    small = make_fixtures.make_all(tmp_path / "small", count_alipay=40, count_wechat=45)
    ali = load(small["alipay_zip"], PWD)
    assert len(ali) == 40 - 2  # 固定 2 行跳过状态不计入
    total_wechat = len(load(small["wechat_zip"], PWD)) + len(load(small["wechat_csv"], PWD))
    assert total_wechat == 45 - 3  # 固定 3 行白名单外状态不计入


def test_fixture_covers_known_pitfalls(fx: dict[str, Path]) -> None:
    ali = load(fx["alipay_zip"], PWD)
    # GBK + ￥ + 千分位：能解析出精确分值即覆盖
    by_m = {t.merchant_raw: t.amount_cents for t in ali}
    assert by_m["百度网盘超级会员年卡"] == 128000
    assert by_m["GitHub Copilot年费"] == 129900
    # 引号转义（含逗号商品名）
    assert "OpenAI,ChatGPT Plus订阅" in by_m
    # 跨年：2025-12 与 2026-01 各至少一笔
    dates = {t.date.isoformat()[:7] for t in ali}
    assert {"2025-12", "2026-01"} <= dates
    # 退款负数
    assert any(t.amount_cents < 0 for t in ali)
    # 24h 同商户同金额重复
    dup = [t for t in ali if t.merchant_raw == "JetBrains All Products Pack"]
    assert len(dup) == 2
    # 涨价序列 + monthly/annual 并存
    netease = [
        t.amount_cents
        for t in sorted(
            (t for t in ali if t.merchant_raw == "网易云音乐黑胶VIP"), key=lambda t: t.date
        )
    ]
    assert netease[:5] == [1100] * 5 and netease[5:] == [1500] * 5


def test_wechat_dual_format(fx: dict[str, Path]) -> None:
    assert fx["wechat_zip"].read_bytes()[:2] == b"PK"  # zip 内 xlsx
    assert len(load(fx["wechat_zip"], PWD)) > 0
    assert len(load(fx["wechat_csv"], PWD)) > 0


def test_cli_main(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = make_fixtures.main([str(tmp_path), "--count-alipay", "30", "--count-wechat", "10"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "alipay_zip" in out and "wechat_zip" in out and "wechat_csv" in out
    assert (tmp_path / "alipay_fixture.zip").exists()


def test_demo_import_builds_fixed_plans_without_usage_or_consumption(tmp_path: Path) -> None:
    demo = make_fixtures.make_demo(tmp_path / "bills")["demo_csv"]
    cfg = Config(tmp_path / "demo.db", None, None, None, None)
    with closing(db.connect(cfg.db_path)) as conn:
        imported = run_import(conn, [demo], None, cfg)
        assert not imported.errors
        txns = db.load_txns(conn)
        normalized = normalize_txns(conn, txns, cfg)
        assert normalized.llm_calls == 0
        services = {s.name: s for s in build_services(txns, date(2026, 10, 31))}
        expected = {
            "OpenAI": ("monthly", 14600),
            "Anthropic": ("monthly", 15800),
            "Cursor": ("monthly", 14900),
            "GitHub Copilot": ("monthly", 7200),
            "Kimi会员月度订阅": ("monthly", 4900),
            "豆包专业版月度订阅": ("monthly", 3900),
            "腾讯云轻量服务器月度订阅": ("monthly", 5500),
            "Vercel": ("monthly", 13800),
            "网易云音乐": ("monthly", 1800),
            "QQ音乐": ("monthly", 1600),
            "腾讯视频": ("quarterly", 6800),
            "爱奇艺": ("monthly", 2600),
            "百度网盘": ("annual", 26800),
            "iCloud": ("monthly", 2100),
            "Notion Plus月度订阅": ("monthly", 6900),
            "WPS超级会员季度订阅": ("quarterly", 7900),
            "JetBrains": ("annual", 188000),
            "微信读书无限卡月度订阅": ("monthly", 2200),
            "得到听书会员年度订阅": ("annual", 19800),
        }
        actual = {name: (s.billing_period, s.amount_cents) for name, s in services.items()}
        assert actual == expected
        for service in services.values():
            assert len(service.price_history) >= 3
            assert service.last_charged.year == 2026 and service.last_charged.month == 10
            assert service.expected_next is not None
            assert service.expected_next > service.last_charged

        groups: dict[str, list[Txn]] = defaultdict(list)
        for txn in txns:
            groups[txn.merchant_raw].append(txn)
        for merchant in (
            "DeepSeek API按量用量结算",
            "智谱GLM API按量结算",
            "阿里云对象存储按量流量费",
            "Cloudflare Workers按量用量结算",
        ):
            assert profile_merchant(groups[merchant]).kind == USAGE_OR_MIXED
        for merchant, category in (
            ("咖啡与三明治早餐", "food"),
            ("地铁乘车", "transport"),
            ("超市日用百货购物", "shopping"),
        ):
            profile = profile_merchant(groups[merchant])
            assert (profile.kind, profile.category) == (ORDINARY, category)
        refund = next(t for t in txns if t.transaction_type == "退款")
        assert refund.amount_cents == -1290 and refund.category != "transfer"
        transfers = [t for t in txns if t.transaction_type == "转账"]
        assert {t.amount_cents for t in transfers} == {8800, -6600}
        assert all(t.category == "transfer" for t in transfers)
        repeated = run_import(conn, [demo], None, cfg)
        assert not repeated.errors and repeated.inserted == 0
        assert repeated.skipped == imported.inserted


def test_demo_has_deterministic_independent_transaction_ids(
    tmp_path: Path, fx: dict[str, Path]
) -> None:
    first = make_fixtures.make_demo(tmp_path / "first")["demo_csv"]
    second = make_fixtures.make_demo(tmp_path / "second")["demo_csv"]
    assert _digest(first) == _digest(second)
    golden_keys = {t.key for path in fx.values() for t in load(path, PWD)}
    demo_keys = {t.key for t in load(first)}
    assert demo_keys.isdisjoint(golden_keys)


def test_cli_demo_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert make_fixtures.main([str(tmp_path), "--demo-only"]) == 0
    assert "demo_csv:" in capsys.readouterr().out
    assert load(tmp_path / "demo_wechat_2026_10.csv")
    assert not (tmp_path / "alipay_fixture.zip").exists()
