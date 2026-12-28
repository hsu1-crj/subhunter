"""合成支付宝账单在台账、规则、KPI 与详情中使用同一产品身份。"""

from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

from subhunter import cli, db, report
from subhunter.auditor import session
from subhunter.auditor.audit import run_audit
from subhunter.auditor.pipeline import run_import
from subhunter.config import Config
from subhunter.ledger import service_transactions
from subhunter.merchant_profile import FIXED_RESIDUAL_KEY
from subhunter.spending import summarize_spending


def import_bill(
    cfg: Config, merchant: str, rows: list[tuple[str, str, str, str]], *, corrected: int = 0
) -> None:
    path = Path(cfg.db_path).with_suffix(".csv")
    path.write_text(
        "支付宝交易记录明细查询\n"
        "交易时间,交易分类,交易对方,对方账号,商品说明,收/支,金额,收/付款方式,交易状态,"
        "交易订单号,商家订单号,备注\n"
        + "".join(
            f"{day},商户消费,合成商户,,{merchant},支出,{amount},余额,交易成功,{key},,{product}\n"
            for key, day, amount, product in rows
        ),
        encoding="utf-8",
    )
    with closing(db.connect(cfg.db_path)) as conn:
        imported = run_import(conn, [path], None, cfg)
        assert (imported.inserted, imported.corrected) == (len(rows) - corrected, corrected)


@pytest.mark.parametrize(
    ("merchant", "plan", "other"),
    [
        ("B站", "大会员连续包月", "一次性购买"),
        ("WPS", "专业版月费", "模板一次购买"),
        ("Spotify", "Premium subscription", "单曲购买"),
        ("阿里云", "主机包月", "流量按量"),
        ("OpenAI", "ChatGPT Plus", "OpenAI API 充值"),
    ],
)
def test_long_tail_plans_survive_usage_and_ordinary_spend(tmp_path, merchant, plan, other):
    cfg = Config(tmp_path / "products.db", None, None, None, None)
    import_bill(
        cfg,
        merchant,
        [
            ("A", "2026-08-01", "20.00", plan),
            ("B", "2026-09-01", "25.00", plan),
            ("X", "2026-09-02", "3.00", other),
        ],
    )
    with closing(db.connect(cfg.db_path)) as conn:
        audited = run_audit(conn, cfg, date(2026, 9, 3))
        (service,) = audited.services
        assert service.product_key and service.price_history[-1] == (date(2026, 9, 1), 2500)
        assert [(e["service_id"], e["evidence_txn_ids"]) for e in audited.events] == [
            (service.service_id, ["alipay:A", "alipay:B"])
        ]
        ordinary = summarize_spending(audited.txns, "2026-09")
        assert (ordinary.total_cents, ordinary.merchants[0].evidence) == (300, ("alipay:X",))


def test_fixed_singleton_memos_fit_without_ordinary_transactions(tmp_path):
    cfg = Config(tmp_path / "members.db", None, None, None, None)
    import_bill(
        cfg,
        "合成会员平台",
        [
            ("M9", "2026-09-01", "20.00", "2026年9月会员"),
            ("M10", "2026-10-01", "25.00", "2026年10月会员"),
            ("X", "2026-10-01", "12.00", "一次性礼品"),
        ],
    )
    with closing(db.connect(cfg.db_path)) as conn:
        audited = run_audit(conn, cfg, date(2026, 10, 2))
        (service,) = audited.services
        assert (service.product_key, service.billing_period) == (FIXED_RESIDUAL_KEY, "monthly")
        assert service_transactions(service, audited.txns) == [
            t for t in audited.txns if t.txn_id.startswith("M")
        ]
        (hike,) = audited.events
        assert (hike["kind"], hike["evidence_txn_ids"]) == (
            "price_hike",
            ["alipay:M9", "alipay:M10"],
        )


@pytest.mark.parametrize(
    ("merchant", "first_plan", "next_plan", "extra"),
    [
        ("合成 App Store", "iCloud 50GB", "iCloud 200GB", "游戏一次购买"),
        ("OpenAI", "ChatGPT Plus", "ChatGPT Pro", "API 充值"),
    ],
)
def test_tier_change_product_details_replay_and_decisions(
    tmp_path, monkeypatch, capsys, merchant, first_plan, next_plan, extra
):
    cfg = Config(tmp_path / "tiers.db", None, None, None, None)
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(cfg.db_path))
    import_bill(
        cfg,
        merchant,
        [
            ("S7", "2026-07-01", "6.00", first_plan),
            ("S8", "2026-08-01", "6.00", first_plan),
            ("L9", "2026-09-01", "21.00", next_plan),
            ("L10", "2026-10-01", "21.00", next_plan),
            ("GAME", "2026-10-03", "5.00", extra),
        ],
    )
    with closing(db.connect(cfg.db_path)) as conn:
        first = run_audit(conn, cfg, date(2026, 10, 5))
        small, large = sorted(first.services, key=lambda s: s.amount_cents)
        assert small.name != large.name and small.product_key != large.product_key
        assert not any(e["kind"] == "price_hike" for e in first.events)
        session.decide(conn, small.service_id, "cancel", executed=True, today=date(2026, 8, 5))
        second = run_audit(conn, cfg, date(2026, 10, 5))
        assert {s.service_id: s.status for s in second.services} == {
            small.service_id: "cancelled",
            large.service_id: "active",
        }
        assert not any(e["kind"] == "post_cancellation_charge" for e in second.events)
        assert report.recovered_cents(conn, "2026-08") == 600
        assert summarize_spending(second.txns, "2026-10").total_cents == 500

    assert cli.main(["replay", merchant]) == 0
    first_text, second_text = capsys.readouterr().out.split("== replay: ")[1:]
    for section in (first_text, second_text):
        assert "GAME" not in section
        assert ("alipay:S8" in section) != ("alipay:L10" in section)
    assert "alipay:S8" in first_text + second_text and "alipay:L10" in first_text + second_text
    assert cli.main(["replay", str(large.service_id)]) == 0
    exact = capsys.readouterr().out
    assert "alipay:L10" in exact and "alipay:S8" not in exact

    from subhunter.web import create_app

    with create_app(cfg).test_client() as client:
        detail = client.get(f"/service/{small.service_id}").get_data(as_text=True)
        assert "S8" in detail and "L10" not in detail and "GAME" not in detail


def test_cancellation_follows_residual_with_uniquely_matched_history(tmp_path):
    cfg = Config(tmp_path / "residual-upgrade.db", None, None, None, None)
    merchant = "合成会员平台"
    import_bill(
        cfg,
        merchant,
        [
            ("A", "2026-07-01", "20.00", "2026年7月会员"),
            ("B", "2026-08-01", "20.00", "2026年8月会员"),
        ],
    )
    with closing(db.connect(cfg.db_path)) as conn:
        (old,) = run_audit(conn, cfg, date(2026, 8, 2)).services
        assert old.product_key == FIXED_RESIDUAL_KEY
        session.decide(conn, old.service_id, "cancel", executed=True, today=date(2026, 8, 5))
    import_bill(
        cfg,
        merchant,
        [
            ("A", "2026-07-01", "20.00", "基础版订阅"),
            ("B", "2026-08-01", "20.00", "基础版订阅"),
            ("C", "2026-09-01", "20.00", "基础版订阅"),
            ("X", "2026-09-02", "20.00", "一次性购买"),
        ],
        corrected=2,
    )
    with closing(db.connect(cfg.db_path)) as conn:
        for _ in range(2):
            audited = run_audit(conn, cfg, date(2026, 9, 3))
            (current,) = audited.services
            assert current.product_key != FIXED_RESIDUAL_KEY
            assert (current.service_id, current.status) == (old.service_id, "zombie")
            (post,) = [e for e in audited.events if e["kind"] == "post_cancellation_charge"]
            assert (post["service_id"], post["evidence_txn_ids"]) == (old.service_id, ["alipay:C"])


def test_residual_split_keeps_ambiguous_decision_on_historical_service(tmp_path):
    cfg = Config(tmp_path / "residual-split.db", None, None, None, None)
    merchant = "合成会员平台"
    import_bill(
        cfg,
        merchant,
        [
            ("A", "2026-07-01", "20.00", "A产品订阅"),
            ("B", "2026-08-01", "21.00", "B产品订阅"),
        ],
    )
    with closing(db.connect(cfg.db_path)) as conn:
        (old,) = run_audit(conn, cfg, date(2026, 8, 2)).services
        session.decide(conn, old.service_id, "cancel", executed=True, today=date(2026, 8, 5))
    import_bill(
        cfg,
        merchant,
        [
            ("A2", "2026-08-01", "20.00", "A产品订阅"),
            ("C", "2026-09-01", "21.00", "C产品订阅"),
        ],
    )
    with closing(db.connect(cfg.db_path)) as conn:
        for _ in range(2):
            audited = run_audit(conn, cfg, date(2026, 9, 2))
            historical = db.get_service(conn, old.service_id)
            assert (historical.status, historical.billing_period) == ("cancelled", "unknown")
            assert db.load_decisions(conn)[0].service_id == old.service_id
            assert len([s for s in audited.services if s.status == "active"]) == 2
            assert all(e["service_id"] != old.service_id for e in audited.events)
            assert report.recovered_cents(conn, "2026-08") == 0
