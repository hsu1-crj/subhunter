"""用户决定与服务状态机。每次迁移都记录一条 origin=session 的审计事件。"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from .. import db
from ..models import (
    ACTION_CANCEL,
    DECISION_DONE,
    DECISION_DROPPED,
    DECISION_OPEN,
    KIND_STATUS_CHANGE,
    STATUS_ACTIVE,
    STATUS_CANCELLED,
    STATUS_IDLE_SUSPECT,
    Decision,
)


def _service_status(conn: sqlite3.Connection, service_id: int) -> tuple[str, str] | None:
    row = conn.execute(
        "SELECT status, name FROM services WHERE service_id = ?", (service_id,)
    ).fetchone()
    return (row[0], row[1]) if row else None


def _transition(
    conn: sqlite3.Connection,
    service_id: int,
    old: str,
    new: str,
    detail: str,
    today: date,
    evidence_txn_ids: list[str] | None = None,
) -> None:
    if old == new:
        return
    db.set_service_status(conn, service_id, new)
    db.append_event(
        conn,
        kind=KIND_STATUS_CHANGE,
        service_id=service_id,
        evidence_txn_ids=evidence_txn_ids or [],
        detail=f"{old}→{new}（{detail}）",
        created_at=today,
    )


_VALID_ACTIONS = {ACTION_CANCEL, "downgrade", "keep", "investigate"}


def decide(
    conn: sqlite3.Connection,
    service_id: int,
    action: str,
    *,
    reason: str = "",
    due_date: date | None = None,
    executed: bool = False,
    today: date | None = None,
) -> Decision:
    """记录决定（CLI / TUI / 质询共用入口）。

    executed=True 视为立即落地：cancel 决定执行 active/idle_suspect/zombie→cancelled 迁移。
    """
    if action not in _VALID_ACTIONS:
        raise ValueError(f"未知 action: {action}（可选 cancel/downgrade/keep/investigate）")
    with db.transaction(conn):
        today = today or date.today()
        svc = _service_status(conn, service_id)
        if svc is None:
            raise ValueError(f"service_id {service_id} 不存在")
        open_decisions = [
            d for d in db.load_decisions(conn, service_id=service_id) if d.status == DECISION_OPEN
        ]
        if open_decisions:
            existing = open_decisions[0]
            if existing.action != action:
                raise ValueError(
                    f"该服务已有待办决定（#{existing.decision_id}，{existing.action}），"
                    "请先 resolve 或 --drop"
                )
            if due_date is not None and due_date != existing.due_date:
                conn.execute(
                    "UPDATE decisions SET due_date = ? WHERE decision_id = ?",
                    (due_date.isoformat(), existing.decision_id),
                )
                existing = db.get_decision(conn, existing.decision_id) or existing
            if not executed:
                return existing
            return execute_decision(conn, existing.decision_id, today=today)
        did = db.add_decision(
            conn,
            service_id,
            action,
            reason=reason,
            due_date=due_date,
            decided_at=today,
            status=DECISION_DONE if executed else DECISION_OPEN,
            executed_at=today if executed else None,
        )
        if executed and action == ACTION_CANCEL:
            _transition(
                conn, service_id, svc[0], STATUS_CANCELLED, f"决定 #{did} cancel 已落地", today
            )
        return db.get_decision(conn, did)  # type: ignore[return-value]


def execute_decision(
    conn: sqlite3.Connection, decision_id: int, *, today: date | None = None
) -> Decision | None:
    """决定落地：标记 done；cancel → cancelled 迁移。不存在返回 None，已处理返回原值。"""
    with db.transaction(conn):
        dec = db.get_decision(conn, decision_id)
        if dec is None:
            return None
        if dec.status == DECISION_DROPPED:
            raise ValueError(f"决定 #{decision_id} 已放弃，不能再落地")
        if dec.status == DECISION_DONE:
            return dec
        today = today or date.today()
        svc = _service_status(conn, dec.service_id)
        updated = db.resolve_decision(
            conn, decision_id, DECISION_DONE, followup_result="已落地", executed_at=today
        )
        if dec.action == ACTION_CANCEL and svc is not None:
            _transition(
                conn,
                dec.service_id,
                svc[0],
                STATUS_CANCELLED,
                f"决定 #{decision_id} cancel 已落地",
                today,
            )
        return updated


_INTERROGATE_ANSWERS = ("keep", "cancel", "investigate")


def record_interrogation(
    conn: sqlite3.Connection,
    service_id: int,
    answer: str,
    *,
    reason: str = "",
    today: date | None = None,
    due_days: int = 3,
) -> Decision:
    """质询结论落库（AGENTS.md §5：idle_suspect 必须经质询确认才迁移）。

    answer：keep=在用（决定落地，之后 audit 不再标记闲置）/ cancel=没用
    （active→idle_suspect，挂 open 退订决定，due 默认 3 天）/ investigate=不确定。
    """
    if answer not in _INTERROGATE_ANSWERS:
        raise ValueError(f"未知 answer: {answer}（可选 {'/'.join(_INTERROGATE_ANSWERS)}）")
    with db.transaction(conn):
        today = today or date.today()
        svc = _service_status(conn, service_id)
        if svc is None:
            raise ValueError(f"service_id {service_id} 不存在")
        if answer == "cancel":
            if svc[0] == STATUS_ACTIVE:
                _transition(
                    conn, service_id, STATUS_ACTIVE, STATUS_IDLE_SUSPECT, "质询确认闲置", today
                )
            return decide(
                conn,
                service_id,
                ACTION_CANCEL,
                reason=reason or "质询确认闲置，待退订",
                due_date=today + timedelta(days=due_days),
                today=today,
            )
        if answer == "keep":
            return decide(
                conn,
                service_id,
                "keep",
                reason=reason or "质询确认在用",
                executed=True,
                today=today,
            )
        return decide(conn, service_id, "investigate", reason=reason, today=today)
