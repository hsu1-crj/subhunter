"""月报技能（确定性）：审计报告 + 行动清单 + 挽回金额 KPI。

不调用 LLM（月报是事实汇总，红线 §1.4）；结论全部可回溯到 events/evidence。
"""

from __future__ import annotations

import sqlite3
from datetime import date

from .. import actions, db, report
from ..auditor.audit import AuditResult
from ..config import Config
from ..models import Service
from . import Skill, register


def _recovered_cents(
    conn: sqlite3.Connection, services: list[Service], month: str | None = None
) -> int:
    """挽回金额（口径与 report.recovered_cents 一致：decided_at 归月、只算已落地退订）。"""
    return report.recovered_cents(conn, month)


def run(conn: sqlite3.Connection, cfg: Config, month: str | None = None) -> str:
    """纯文本月报（month=YYYY-MM 时只看该月证据）。"""
    services = db.load_services(conn)
    result = AuditResult(
        events=[
            {
                "kind": e.kind,
                "service_id": e.service_id,
                "severity": e.severity,
                "evidence_txn_ids": e.evidence_txn_ids,
                "detail": e.detail,
                "created_at": e.created_at.isoformat() if e.created_at else "",
            }
            for e in db.load_events(conn)
        ],
        services=services,
        txns=db.load_txns(conn),
        service_names={s.service_id: s.name for s in services},
    )
    parts = [report.render_audit(result, month=month, today=date.today()), ""]
    parts.append(actions.render_actions(actions.build_action_items(conn, cfg.knowledge_dir)))
    parts.append("")
    saved = report.yuan(_recovered_cents(conn, services, month))
    if month is None:
        parts.append(f"KPI 累计挽回金额（已落地退订的月支出）: {saved} 元")
    else:
        parts.append(f"KPI {month} 挽回金额（当月记录且已落地的退订月支出）: {saved} 元")
    return "\n".join(parts)


register(Skill("monthly", "月报：审计报告 + 行动清单 + 挽回金额 KPI", run))
