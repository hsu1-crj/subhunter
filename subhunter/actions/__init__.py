"""行动清单（AGENTS.md §4：actions/ 行动清单 + KPI）。

由 audit_events（规则事件 = 现行问题）+ decisions 合成可执行动作：
- 已挂 open 决定的服务不重复建议（报告不催第二遍）；
- idle 候选在任何决定（keep/cancel/investigate）之后不再建议质询；
- 有知识库命中时附退订指引引用（可回溯）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .. import db, knowledge
from ..models import (
    ACTION_DOWNGRADE,
    ACTION_INVESTIGATE,
    DECISION_OPEN,
    EVENT_ORIGIN_RULE,
    KIND_DUPLICATE_CHARGE,
    KIND_IDLE_SUSPECT,
    KIND_POST_CANCELLATION_CHARGE,
    KIND_PRICE_HIKE,
    KIND_RENEWAL_UPCOMING,
    SEV_HIGH,
    SEV_INFO,
    SEV_WARN,
    Service,
    event_evidence_key,
)

# kind → 建议动作（其余 action 供用户手动决定，见 session.decide）
_SUGGESTED_ACTION = {
    KIND_PRICE_HIKE: ACTION_DOWNGRADE,
    KIND_DUPLICATE_CHARGE: ACTION_INVESTIGATE,
    KIND_POST_CANCELLATION_CHARGE: ACTION_INVESTIGATE,
    KIND_IDLE_SUSPECT: ACTION_INVESTIGATE,
    KIND_RENEWAL_UPCOMING: ACTION_INVESTIGATE,
}
_ACTION_LABELS = {
    "cancel": "退订",
    "downgrade": "降档/核对",
    "keep": "保留",
    "investigate": "核实/申诉",
}
_SEVERITY_RANK = {SEV_HIGH: 0, SEV_WARN: 1, SEV_INFO: 2}


@dataclass(frozen=True)
class ActionItem:
    service_id: int | None
    service_name: str
    action: str
    reason: str
    kind: str
    severity: str
    evidence_txn_ids: list[str] = field(default_factory=list)
    due: date | None = None
    guide: knowledge.KnowledgeHit | None = None
    event_id: int | None = None
    evidence_key: str | None = None

    @property
    def action_label(self) -> str:
        if self.kind == KIND_IDLE_SUSPECT:
            return "质询确认"
        return _ACTION_LABELS.get(self.action, self.action)


def build_action_items(
    conn: sqlite3.Connection, knowledge_dir: Path | None = None
) -> list[ActionItem]:
    """现行规则事件 → 行动项（防重复建议；可选挂知识库指引）。"""
    services = {s.service_id: s for s in db.load_services(conn)}
    decisions = db.load_decisions(conn)
    dismissed = db.dismissed_evidence_keys(conn)
    open_sids = {d.service_id for d in decisions if d.status == DECISION_OPEN}
    decided_sids = {d.service_id for d in decisions if d.status != "dropped"}
    # 已完成的决定只关闭「决定当时已存在」的事件；之后审计新产生的事件照常提示
    settled = {d.service_id: d.decided_at for d in decisions if d.status != "dropped"}
    # 孤儿事件（无 service_id）的展示名：从证据 txn 反查商户，不依赖 detail 文本格式
    key_to_merchant = {
        t.key: (t.merchant_canonical or t.merchant_raw or "") for t in db.load_txns(conn)
    }

    items: list[ActionItem] = []
    for e in db.load_events(conn, origin=EVENT_ORIGIN_RULE):
        if event_evidence_key(e.kind, e.evidence_txn_ids) in dismissed:
            continue  # 用户已核实关闭（dismiss），不再建议
        if e.service_id is None:
            # 重复扣费可能发生在未成台账的商户上（无周期）：仍要可行动
            name = (
                next(
                    (key_to_merchant[k] for k in e.evidence_txn_ids if key_to_merchant.get(k)),
                    "",
                )
                or "未识别商户"
            )
            guide = None
            if knowledge_dir is not None:
                hits = knowledge.search_for_service(conn, knowledge_dir, name, limit=1)
                guide = hits[0] if hits else None
            items.append(
                ActionItem(
                    service_id=None,
                    service_name=name,
                    action=_SUGGESTED_ACTION.get(e.kind, ACTION_INVESTIGATE),
                    reason=e.detail or e.kind,
                    kind=e.kind,
                    severity=e.severity,
                    evidence_txn_ids=list(e.evidence_txn_ids),
                    guide=guide,
                    event_id=e.event_id,
                    evidence_key=event_evidence_key(e.kind, e.evidence_txn_ids),
                )
            )
            continue
        if e.service_id not in services:
            continue
        if (
            e.created_at is not None
            and e.service_id in settled
            and settled[e.service_id] >= e.created_at
        ):
            continue  # 决定已覆盖该事件（确认已办后不再催同一笔）
        if e.service_id in open_sids:
            continue  # 已有待办，不重复建议
        if e.kind == KIND_IDLE_SUSPECT and e.service_id in decided_sids:
            continue  # 质询已有结论
        svc: Service = services[e.service_id]
        guide = None
        if knowledge_dir is not None:
            hits = knowledge.search_for_service(conn, knowledge_dir, svc.name, limit=1)
            guide = hits[0] if hits else None
        items.append(
            ActionItem(
                service_id=e.service_id,
                service_name=svc.name,
                action=_SUGGESTED_ACTION.get(e.kind, ACTION_INVESTIGATE),
                reason=e.detail or e.kind,
                kind=e.kind,
                severity=e.severity,
                evidence_txn_ids=list(e.evidence_txn_ids),
                due=svc.expected_next if e.kind == KIND_RENEWAL_UPCOMING else None,
                guide=guide,
                event_id=e.event_id,
                evidence_key=event_evidence_key(e.kind, e.evidence_txn_ids),
            )
        )
    items.sort(key=lambda it: (_SEVERITY_RANK.get(it.severity, 9), it.due or date.max))
    return items


def render_actions(items: list[ActionItem]) -> str:
    """纯文本行动清单（管道友好，与 report 风格一致）。"""
    if not items:
        return "行动清单：暂无待办。"
    lines = [f"行动清单（{len(items)} 项）"]
    for i, it in enumerate(items, 1):
        sid = f"#{it.service_id}" if it.service_id is not None else "—"
        head = (
            f"{i}. [{_sev_label(it.severity)}] {it.service_name}（{sid}）｜建议: {it.action_label}"
        )
        lines.append(head)
        lines.append(f"   原因: {it.reason}")
        if it.due:
            lines.append(f"   期限: {it.due}")
        lines.append(f"   证据: {', '.join(it.evidence_txn_ids) or '无'}")
        if it.guide:
            lines.append(f"   指引: {it.guide.ref}")
        if it.service_id is None and it.evidence_key is not None:
            # 孤儿事件挂不上服务（无法 decide/guide）：核实后按证据键关闭（跨 audit 稳定）
            lines.append(f"   关闭: 核实后 subhunter dismiss --key {it.evidence_key} 关闭")
    return "\n".join(lines)


def _sev_label(severity: str) -> str:
    return {SEV_HIGH: "高危", SEV_WARN: "警告", SEV_INFO: "提示"}.get(severity, severity)
