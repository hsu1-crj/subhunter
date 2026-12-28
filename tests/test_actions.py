"""actions/ 测试：事件→行动项、决定抑制、排序、知识引用、渲染。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from subhunter import actions, db
from subhunter.auditor import audit, session
from subhunter.config import Config
from subhunter.models import (
    KIND_DUPLICATE_CHARGE,
    KIND_IDLE_SUSPECT,
    KIND_PRICE_HIKE,
    KIND_STATUS_CHANGE,
    SEV_HIGH,
    Txn,
)

TODAY = date(2026, 10, 19)
KNOWN = Path(__file__).resolve().parent.parent / "knowledge"


def _cfg(tmp_path: Path) -> Config:
    return Config(
        db_path=tmp_path / "t.db",
        llm_base_url=None,
        llm_api_key=None,
        llm_model=None,
        llm_model_cheap=None,
        knowledge_dir=KNOWN,
    )


def _txn(tid: int, day: date, amount: int, merchant: str) -> Txn:
    return Txn(
        txn_id=f"T{tid}",
        source="alipay",
        date=day,
        amount_cents=amount,
        merchant_raw=merchant,
        merchant_canonical=merchant,
        memo_masked=f"{merchant}基础版月度订阅",
    )


@pytest.fixture()
def seeded(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    db.insert_txns(
        conn,
        [
            _txn(1, date(2026, 7, 1), 1500, "IdleSvc"),
            _txn(2, date(2026, 8, 1), 1500, "IdleSvc"),
            _txn(3, date(2026, 9, 1), 1500, "IdleSvc"),
            _txn(4, date(2026, 9, 20), 2000, "DupSvc"),
            _txn(5, date(2026, 9, 20), 2000, "DupSvc"),
        ],
    )
    audit.run_audit(conn, _cfg(tmp_path), TODAY, normalize_fn=lambda c, t, cfg, **kw: t)
    return conn


def _sid(conn, name: str) -> int:
    return conn.execute(
        "SELECT service_id FROM services WHERE merchant_canonical = ?", (name,)
    ).fetchone()[0]


def test_build_items_from_rule_events(seeded):
    items = actions.build_action_items(seeded, KNOWN)
    kinds = {it.kind for it in items}
    assert KIND_IDLE_SUSPECT in kinds and KIND_DUPLICATE_CHARGE in kinds
    # 高危排在提示前
    assert items[0].severity == SEV_HIGH
    # 指引只挂在有台账服务上（duplicate 挂重复事件所属服务）
    idle = next(it for it in items if it.kind == KIND_IDLE_SUSPECT)
    assert idle.service_name == "IdleSvc"
    assert idle.evidence_txn_ids  # 红线 §1.4：行动项也带证据


def test_open_decision_suppresses_items(seeded):
    session.decide(seeded, _sid(seeded, "IdleSvc"), "cancel", due_date=TODAY)
    items = actions.build_action_items(seeded)
    assert all(it.service_name != "IdleSvc" for it in items)


def test_keep_decision_suppresses_idle_but_not_duplicate(seeded):
    # DupSvc（重复扣费）留 open 决定前先测 IdleSvc 的 keep 抑制
    session.record_interrogation(seeded, _sid(seeded, "IdleSvc"), "keep", today=TODAY)
    items = actions.build_action_items(seeded)
    assert all(it.kind != KIND_IDLE_SUSPECT for it in items)
    assert any(it.kind == KIND_DUPLICATE_CHARGE for it in items)


def test_guide_attached_and_render(seeded):
    items = actions.build_action_items(seeded, KNOWN)
    assert any(it.guide is not None for it in items)
    text = actions.render_actions(items)
    assert "行动清单" in text and "建议" in text and "证据" in text


def test_render_empty():
    assert actions.render_actions([]) == "行动清单：暂无待办。"


def test_event_origin_session_not_in_actions(seeded):
    # 状态迁移事件（session origin）不是「现行问题」，不进行动清单
    session.decide(seeded, _sid(seeded, "IdleSvc"), "cancel", executed=True, today=TODAY)
    items = actions.build_action_items(seeded)
    assert all(it.service_name != "IdleSvc" for it in items)


def test_orphan_duplicate_name_comes_from_evidence(seeded):
    """无台账的重复扣费：名字从证据 txn 反查，而不是猜 detail 文本。"""
    items = actions.build_action_items(seeded, KNOWN)
    jetbrains = [it for it in items if it.kind == KIND_DUPLICATE_CHARGE and it.service_id is None]
    assert jetbrains and all(it.service_name in {"DupSvc"} for it in jetbrains)


# ---- P0-4：孤儿事件可按证据关闭（dismiss），re-audit 不复活 ----


def _orphan_item(conn):
    items = actions.build_action_items(conn, KNOWN)
    return next(it for it in items if it.kind == KIND_DUPLICATE_CHARGE and it.service_id is None)


def test_dismiss_orphan_item_removes_it_and_keeps_others(seeded):
    item = _orphan_item(seeded)
    assert item.event_id is not None
    idle_before = [it for it in actions.build_action_items(seeded) if it.kind == KIND_IDLE_SUSPECT]
    did, _key = db.dismiss_event(seeded, item.event_id, note="核实：一次误触")
    assert did is not None

    items = actions.build_action_items(seeded, KNOWN)
    assert all(it.event_id != item.event_id for it in items)
    assert all(not (it.service_id is None and it.kind == KIND_DUPLICATE_CHARGE) for it in items)
    assert [it.event_id for it in items if it.kind == KIND_IDLE_SUSPECT] == [
        it.event_id for it in idle_before
    ]  # 普通事件不受影响
    # 已关闭的事件不再出现在库里（报告/月报直接读表）
    assert all(e.event_id != item.event_id for e in db.load_events(seeded))


def test_dismiss_survives_reaudit(seeded, tmp_path):
    item = _orphan_item(seeded)
    db.dismiss_event(seeded, item.event_id)
    audit.run_audit(seeded, _cfg(tmp_path), TODAY, normalize_fn=lambda c, t, cfg, **kw: t)
    items = actions.build_action_items(seeded)
    assert all(not (it.service_id is None and it.kind == KIND_DUPLICATE_CHARGE) for it in items)


def test_dismiss_rejects_session_event_and_missing_id(seeded):
    session.decide(seeded, _sid(seeded, "IdleSvc"), "cancel", executed=True, today=TODAY)
    session_event = next(
        e for e in db.load_events(seeded, origin="session") if e.kind == KIND_STATUS_CHANGE
    )
    with pytest.raises(ValueError, match="origin=session"):
        db.dismiss_event(seeded, session_event.event_id)
    with pytest.raises(ValueError, match="不存在"):
        db.dismiss_event(seeded, 99999)


def test_dismiss_rejects_service_bound_event(seeded):
    """挂了服务的事件走 decide/resolve：否则状态迁移与报告会分裂。"""
    idle = next(e for e in db.load_events(seeded, origin="rule") if e.kind == KIND_IDLE_SUSPECT)
    with pytest.raises(ValueError, match="decide/resolve"):
        db.dismiss_event(seeded, idle.event_id)
    assert any(it.kind == KIND_IDLE_SUSPECT for it in actions.build_action_items(seeded))


def test_render_actions_shows_dismiss_hint_for_orphan(seeded):
    item = _orphan_item(seeded)
    text = actions.render_actions(actions.build_action_items(seeded, KNOWN))
    assert f"subhunter dismiss --key {item.evidence_key}" in text


def test_done_decision_suppresses_covered_event_but_not_newer(seeded):
    """确认已办只关闭决定当时已有的事件；之后新审计出的事件仍要提示。"""
    sid = _sid(seeded, "IdleSvc")
    with seeded:
        seeded.execute(
            """INSERT INTO audit_events (kind, service_id, severity, evidence_txn_ids,
               detail, created_at, origin)
               VALUES (?, ?, 'warn', '["alipay:T1","alipay:T2"]',
                       'IdleSvc 涨价', ?, 'rule')""",
            (KIND_PRICE_HIKE, sid, TODAY.isoformat()),
        )
    session.decide(seeded, sid, "downgrade", executed=True, today=TODAY)
    items = actions.build_action_items(seeded)
    assert all(it.service_name != "IdleSvc" for it in items)

    with seeded:
        seeded.execute(
            "UPDATE audit_events SET created_at = ? WHERE service_id = ? AND kind = ?",
            ("2026-10-20", sid, KIND_PRICE_HIKE),
        )
    items = actions.build_action_items(seeded)
    assert any(it.service_name == "IdleSvc" and it.kind == KIND_PRICE_HIKE for it in items)
