"""端到端验收（AGENTS.md §10 MVP）：合成账单导入 → audit → 报告。

验收口径：≥100 笔导入 <5s；重复导入 0 新增；报告可回溯 evidence txn_id。
"""

from __future__ import annotations

import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

from subhunter import actions, db, report
from subhunter.auditor import session
from subhunter.auditor.audit import run_audit
from subhunter.auditor.pipeline import run_import
from subhunter.config import Config
from subhunter.ledger import service_transactions
from subhunter.models import (
    ACTION_CANCEL,
    DECISION_OPEN,
    KIND_DUPLICATE_CHARGE,
    KIND_IDLE_SUSPECT,
    KIND_POST_CANCELLATION_CHARGE,
    KIND_PRICE_HIKE,
    KIND_RENEWAL_UPCOMING,
    STATUS_ACTIVE,
    STATUS_IDLE_SUSPECT,
    Txn,
)
from subhunter.report import render_audit

FIXTURE_PASSWORD = "999999"


@pytest.fixture()
def fixture_dir(tmp_path: Path) -> Path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
    try:
        from make_fixtures import make_all
    finally:
        sys.path.pop(0)
    make_all(tmp_path)
    return tmp_path


@pytest.fixture()
def cfg(tmp_path: Path) -> Config:
    return Config(
        db_path=tmp_path / "e2e.db",
        llm_base_url=None,
        llm_api_key=None,
        llm_model=None,
        llm_model_cheap=None,
    )


def test_e2e_import_audit_report(fixture_dir: Path, cfg: Config) -> None:
    conn = db.connect(cfg.db_path)

    # 1) 导入两个密码 zip：≥100 笔、<5s（LLM 未配置 → 全走规则/原文，不发请求）
    zips = sorted(fixture_dir.glob("*.zip"))
    assert len(zips) >= 2, "fixtures 应至少产出支付宝与微信两个 zip"
    t0 = time.monotonic()
    summary = run_import(conn, zips, FIXTURE_PASSWORD, cfg)
    elapsed = time.monotonic() - t0
    assert summary.inserted >= 100
    assert elapsed < 5.0, f"导入耗时 {elapsed:.2f}s 超预算"

    # 2) 幂等：重复导入 → 0 笔新增（红线 §1.6）
    again = run_import(conn, zips, FIXTURE_PASSWORD, cfg)
    assert again.inserted == 0
    assert again.skipped == summary.inserted

    # 3) audit：台账 + 事件落库，三类事件齐活
    result = run_audit(conn, cfg)
    kinds = {e["kind"] for e in result.events}
    assert KIND_PRICE_HIKE in kinds
    assert KIND_DUPLICATE_CHARGE in kinds
    assert result.services, "应拟合出订阅台账"
    assert all(s.billing_period for s in result.services)

    # renewal：把 today 推到某个服务的 expected_next 当天，必然触发
    svc = next(s for s in result.services if s.expected_next is not None)
    result = run_audit(conn, cfg, today=svc.expected_next)
    kinds = {e["kind"] for e in result.events}
    assert KIND_RENEWAL_UPCOMING in kinds

    # 4) 报告：纯文本、含证据 txn key、可回溯
    text = render_audit(result)
    assert "涨价" in text or KIND_PRICE_HIKE in text
    assert ":" in text  # evidence 形如 source:txn_id
    for e in result.events:
        assert e["evidence_txn_ids"], f"{e['kind']} 事件缺证据"


def test_e2e_wechat_csv_variant(fixture_dir: Path, cfg: Config) -> None:
    """微信旧版格式（密码 zip 内含 CSV）单独可导入。"""
    csv_zips = [p for p in fixture_dir.glob("*.zip") if "csv" in p.name]
    assert csv_zips, "fixtures 应产出微信 CSV 变体 zip"
    conn = db.connect(cfg.db_path)
    summary = run_import(conn, csv_zips, FIXTURE_PASSWORD, cfg)
    assert summary.inserted > 0


# ---- V2 验收（AGENTS.md §10）：「说要退订但没退」被拦截；退订后仍扣费可回溯 ----


def _import_and_audit(fixture_dir: Path, cfg: Config, today: date):
    conn = db.connect(cfg.db_path)
    summary = run_import(conn, sorted(fixture_dir.glob("*.zip")), FIXTURE_PASSWORD, cfg)
    assert summary.inserted >= 100
    result = run_audit(conn, cfg, today=today)
    return conn, result


def test_v2_decision_tracking_acceptance(fixture_dir: Path, cfg: Config) -> None:
    today = date(2026, 10, 19)
    conn, result = _import_and_audit(fixture_dir, cfg, today)
    svc = max(result.services, key=lambda s: len(s.price_history))
    sid = next(s.service_id for s in db.load_services(conn) if s.name == svc.name)

    # 1) 「说要退订但没退」：open 决定到期 → today/check 拦截提醒
    decided_on = today - timedelta(days=30)  # 30 天前决定退订（已被扣费一次）
    dec = session.decide(
        conn, sid, "cancel", due_date=today, reason="测试：预定退订", today=decided_on
    )
    assert dec.status == "open"
    today_text = report.render_today(conn, today)
    assert "到期未办的决定" in today_text and "待办: cancel" in today_text
    check_text = report.render_check(conn, today)
    assert "待办: cancel" in check_text

    # 2) 落地退订 → 已退订；宽限期外仍扣费 → zombie + post_cancellation 事件（证据可回溯）
    executed_on = today - timedelta(days=20)  # 实际执行退订：宽限 7 天于 10 天前截止
    session.execute_decision(conn, dec.decision_id, today=executed_on)
    cancelled = next(s for s in db.load_services(conn) if s.service_id == sid)
    assert cancelled.status == "cancelled"
    # 保留同一商品/套餐证据，真实用户决定仍可追踪；不能仅造公司名代替产品。
    original = next(t for t in service_transactions(svc, result.txns) if t.amount_cents > 0)
    db.insert_txns(
        conn,
        [
            Txn(
                txn_id="ZOMBIE01",
                source="alipay",
                date=today,
                amount_cents=svc.amount_cents,
                merchant_raw=original.merchant_raw,
                merchant_canonical=svc.merchant_canonical,
                memo_masked=original.memo_masked,
                product_raw=original.product_raw,
                merchant_counterparty=original.merchant_counterparty,
            )
        ],
    )
    result = run_audit(conn, cfg, today=today)
    zombie = next(s for s in db.load_services(conn) if s.service_id == sid)
    assert zombie.status == "zombie"
    post = [e for e in result.events if e["kind"] == KIND_POST_CANCELLATION_CHARGE]
    assert post and post[0]["evidence_txn_ids"] == ["alipay:ZOMBIE01"]
    assert result.transitions and "cancelled→zombie" in result.transitions[0]

    # 3) 报告与行动清单均呈现该发现，且每条结论带证据
    text = render_audit(result)
    assert "退订后仍扣费" in text and "alipay:ZOMBIE01" in text
    items = actions.build_action_items(conn, cfg.knowledge_dir)
    assert any(it.service_id == sid and it.kind == KIND_POST_CANCELLATION_CHARGE for it in items)
    assert all(item.evidence_txn_ids for item in items)

    # 4) 迁移事件（session origin）在重跑 audit 后仍可查
    transitions = [e for e in db.load_events(conn, origin="session") if e.service_id == sid]
    assert [e.detail.split("→")[-1].split("（")[0] for e in transitions] == ["cancelled", "zombie"]


# ---- P1-4（AGENTS.md §10.1）：每条规则至少一个端到端场景 ----
# fixtures 已内置涨价/重复/续费数据；下面按规则逐条断言「导入 → 审计 → 事件/报告」全链路。


def test_e2e_price_hike_rule(fixture_dir: Path, cfg: Config) -> None:
    """网易云音乐 11→15 元逐月涨价 → price_hike 事件，证据回溯到前后两期 txn。"""
    conn = db.connect(cfg.db_path)
    run_import(conn, sorted(fixture_dir.glob("*.zip")), FIXTURE_PASSWORD, cfg)
    result = run_audit(conn, cfg, today=date(2026, 10, 19))

    hikes = [e for e in result.events if e["kind"] == KIND_PRICE_HIKE]
    assert hikes, "fixtures 含网易云音乐 11→15 涨价序列，应触发 price_hike"
    ev = hikes[0]
    assert len(ev["evidence_txn_ids"]) == 2
    assert "11" in ev["detail"] and "15" in ev["detail"]
    assert "涨价" in render_audit(result)


def test_e2e_idle_with_exchange_rate_variation(tmp_path: Path, cfg: Config) -> None:
    bill = tmp_path / "synthetic_subscription.csv"
    bill.write_text(
        "交易时间,交易分类,交易对方,对方账号,商品说明,收/支,金额,收付款方式,交易状态,"
        "交易订单号,商家订单号,备注\n"
        + "".join(
            f"2026-{month}-01,订阅服务,合成商户,,ChatGPT Plus,支出,{amount},"
            f"余额,交易成功,T{month},,\n"
            for month, amount in [("07", "97.00"), ("08", "100.00"), ("09", "103.00")]
        ),
        encoding="utf-8",
    )
    conn = db.connect(cfg.db_path)
    try:
        assert run_import(conn, [bill], None, cfg).inserted == 3
        result = run_audit(conn, cfg, today=date(2026, 9, 2))
        idle = [e for e in result.events if e["kind"] == KIND_IDLE_SUSPECT]
        assert [e["evidence_txn_ids"] for e in idle] == [["alipay:T07", "alipay:T08", "alipay:T09"]]
    finally:
        conn.close()


def test_e2e_wechat_midnight_duplicate(tmp_path: Path, cfg: Config) -> None:
    bill = tmp_path / "synthetic_wechat.csv"
    bill.write_text(
        "微信支付账单明细\n"
        "交易时间,交易类型,交易对方,商品,收/支,金额(元),支付方式,当前状态,交易单号,商户单号,备注\n"
        + "".join(
            f"{stamp},商户消费,合成商户,ChatGPT Plus,支出,{amount},零钱,支付成功,{key},,\n"
            for key, stamp, amount in [
                ("A", "2026-09-01 23:55:00", "10.00"),
                ("B", "2026-09-02 00:05:00", "10.00"),
                ("C", "2026-09-01 23:55:00", "20.00"),
                ("D", "2026-09-02 23:55:01", "20.00"),
                ("E", "2026-09-01", "30.00"),
                ("F", "2026-09-02 00:00:00", "30.00"),
            ]
        ),
        encoding="utf-8",
    )
    conn = db.connect(cfg.db_path)
    try:
        assert run_import(conn, [bill], None, cfg).inserted == 6
    finally:
        conn.close()
    conn = db.connect(cfg.db_path)
    try:
        events = run_audit(conn, cfg, today=date(2026, 9, 3)).events
        (duplicate,) = [e for e in events if e["kind"] == KIND_DUPLICATE_CHARGE]
        assert duplicate["evidence_txn_ids"] == ["wechat:A", "wechat:B"]
        assert "2026-09-01 23:55:00" in duplicate["detail"]
    finally:
        conn.close()


def test_e2e_duplicate_charge_rule(fixture_dir: Path, cfg: Config) -> None:
    """JetBrains 同日两笔等额扣费（无退款配对）→ duplicate_charge，双 txn 证据。"""
    conn = db.connect(cfg.db_path)
    run_import(conn, sorted(fixture_dir.glob("*.zip")), FIXTURE_PASSWORD, cfg)
    result = run_audit(conn, cfg, today=date(2026, 10, 19))

    dups = [e for e in result.events if e["kind"] == KIND_DUPLICATE_CHARGE]
    assert dups, "fixtures 含 JetBrains 24h 内同额双扣，应触发 duplicate_charge"
    ev = dups[0]
    assert len(ev["evidence_txn_ids"]) == 2
    # 证据键形如 source:txn_id，可回溯（红线 §1.4）
    assert all(":" in k for k in ev["evidence_txn_ids"])


def test_e2e_renewal_upcoming_rule(fixture_dir: Path, cfg: Config) -> None:
    """today 推到某台账 expected_next → renewal_upcoming，且报告含拦截式提醒。"""
    conn = db.connect(cfg.db_path)
    run_import(conn, sorted(fixture_dir.glob("*.zip")), FIXTURE_PASSWORD, cfg)
    result = run_audit(conn, cfg, today=date(2026, 10, 19))
    svc = next(s for s in result.services if s.expected_next is not None)

    result = run_audit(conn, cfg, today=svc.expected_next)
    renewals = [e for e in result.events if e["kind"] == KIND_RENEWAL_UPCOMING]
    assert renewals, "expected_next 当天审计必触发 renewal_upcoming"
    assert any(svc.name in e["detail"] for e in renewals)


def test_e2e_idle_suspect_flow(fixture_dir: Path, cfg: Config) -> None:
    """idle 全流程：审计标记 → 质询确认「没用」→ idle_suspect 状态 + 退订决定。"""
    conn = db.connect(cfg.db_path)
    run_import(conn, sorted(fixture_dir.glob("*.zip")), FIXTURE_PASSWORD, cfg)
    today = date(2026, 10, 19)
    result = run_audit(conn, cfg, today=today)

    # 1) 标记阶段：active 服务连扣 ≥3 期等额 → idle_suspect 事件（不迁移状态）
    idle_events = [e for e in result.events if e["kind"] == KIND_IDLE_SUSPECT]
    assert idle_events, "fixtures 等额连扣服务应被标记 idle_suspect"
    target = next(
        s
        for s in result.services
        if s.status == STATUS_ACTIVE
        and len(s.price_history) >= 3
        and len({c for _, c in s.price_history}) == 1
    )
    sid = next(s.service_id for s in db.load_services(conn) if s.name == target.name)
    assert next(s for s in db.load_services(conn) if s.service_id == sid).status == STATUS_ACTIVE

    # 2) 质询确认「没用」→ active→idle_suspect 迁移（伴随 session 事件）+ open 退订决定
    dec = session.record_interrogation(conn, sid, "cancel", today=today)
    assert dec.action == ACTION_CANCEL and dec.status == DECISION_OPEN
    row = next(s for s in db.load_services(conn) if s.service_id == sid)
    assert row.status == STATUS_IDLE_SUSPECT
    transitions = [e for e in db.load_events(conn, origin="session") if e.service_id == sid]
    assert any("active→idle_suspect" in e.detail for e in transitions)

    # 3) 已确认的服务不再出现在待质询候选（口径唯一：pipeline.pending_idle_candidates）
    from subhunter.auditor.pipeline import pending_idle_candidates

    assert all(c.service.service_id != sid for c in pending_idle_candidates(conn))
