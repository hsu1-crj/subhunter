"""audit 管道的非状态机部分：账单导入、事件草稿序列化、按服务的规则收集。

状态迁移（decide/execute/僵尸判定）只在 auditor/session.py 执行（AGENTS.md §5）；
本模块只产出 EventDraft/事件 dict，纯计算，不写用户态。
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path

from .. import db, mask
from ..auditor import rules
from ..config import CANCEL_GRACE_DAYS, RENEWAL_SOON_DAYS, Config
from ..merchant_profile import FIXED_RESIDUAL_KEY, profile_merchant
from ..models import (
    ACTION_CANCEL,
    DECISION_DONE,
    EVENT_ORIGIN_RULE,
    KIND_IDLE_SUSPECT,
    STATUS_ACTIVE,
    STATUS_ZOMBIE,
    Service,
    Txn,
)

# 可注入依赖的类型别名
LoadFn = Callable[[Path, str | None], list[Txn]]

# 目录递归展开时只认这些账单后缀（zip 可能是密码 zip 内含 xlsx）
BILL_SUFFIXES = frozenset({".zip", ".csv", ".xlsx"})


def expand_paths(inputs: list[str]) -> list[Path]:
    """账单文件/目录 → 文件列表（目录递归）。

    唯一实现：CLI 与 TUI 首启向导共用，避免两套「什么算账单文件」的判断。
    不存在的路径由调用方提示（CLI 打印警告，TUI 直接显示错误）。
    """
    paths: list[Path] = []
    for raw in inputs:
        p = Path(raw).expanduser()
        if p.is_dir():
            paths += sorted(
                f for f in p.rglob("*") if f.is_file() and f.suffix.lower() in BILL_SUFFIXES
            )
        elif p.is_file():
            paths.append(p)
    return paths


def missing_paths(inputs: list[str]) -> list[str]:
    """输入里既不是文件也不是目录的原始串（供调用方给可操作提示）。"""
    return [raw for raw in inputs if not Path(raw).expanduser().exists()]


@dataclass
class ImportSummary:
    """一批导入文件的结果汇总；单文件失败不中断整批，错误逐文件记录。"""

    files: list[str] = field(default_factory=list)
    inserted: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    corrected: int = 0
    records: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def run_import(
    conn: sqlite3.Connection,
    paths: list[Path],
    password: str | None,
    cfg: Config,
    load: LoadFn | None = None,
    display_names: list[str] | None = None,
) -> ImportSummary:
    """逐文件原子导入并留历史；相同文件解析后按 (source, txn_id) 幂等。"""
    del cfg
    from ..importers.base import InvalidTransactionIdError, UnsupportedBillError, ZipPasswordError

    if load is None:
        from ..importers import load as _load

        load = _load
    summary = ImportSummary()
    for index, path in enumerate(paths):
        supplied = (
            display_names[index] if display_names and index < len(display_names) else path.name
        )
        basename = supplied.replace("\\", "/").rsplit("/", 1)[-1]
        name = mask.mask_text("".join(c for c in basename if c.isprintable()))[:200] or "账单文件"
        summary.files.append(name)
        record = {
            "imported_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "display_name": name,
            "content_hash": "",
            "source": "",
            "date_start": None,
            "date_end": None,
            "count": 0,
            "inserted": 0,
            "skipped": 0,
            "corrected": 0,
            "status": "failed",
            "error": "",
        }
        try:
            with path.open("rb") as stream:
                record["content_hash"] = hashlib.file_digest(stream, "sha256").hexdigest()
            txns = load(path, password)
            record["count"] = len(txns)
            record["source"] = ",".join(sorted({t.source for t in txns}))
            if txns:
                record["date_start"] = min(t.date for t in txns).isoformat()
                record["date_end"] = max(t.date for t in txns).isoformat()
            record = db.record_import(conn, record, txns)
        except Exception as exc:  # 原始异常可能含路径、密码或账单字段，绝不落盘/展示。
            if isinstance(exc, ZipPasswordError):
                error = "ZIP 密码错误或未提供，请到支付平台的开具记录页查看密码后重试"
            elif isinstance(exc, InvalidTransactionIdError):
                error = "账单缺少稳定文本交易单号，请重新导出原始账单；本文件未导入"
            elif isinstance(exc, UnsupportedBillError):
                error = "无法识别账单格式，请使用支付宝或微信导出的 CSV、XLSX 或 ZIP"
            elif isinstance(exc, OSError):
                error = "无法读取账单文件，请检查文件是否存在及读取权限"
            elif isinstance(exc, sqlite3.Error):
                error = "账单写入失败，本文件已回滚；请检查数据库可写权限及磁盘空间"
            else:
                error = "账单解析失败，请重新导出原始账单并检查编码、表头和交易单号"
            record.update(status="failed", inserted=0, skipped=0, corrected=0, error=error)
            record = db.record_import(conn, record)
            summary.errors.append(f"{name}：{error}")
        summary.records.append(record)
        summary.inserted += record["inserted"]
        summary.skipped += record["skipped"]
        summary.corrected += record["corrected"]
        if record["skipped"]:
            summary.warnings.append(
                f"{name}：与已有流水重叠 {record['skipped']} 笔，仅新增 {record['inserted']} 笔"
            )
        if record["corrected"]:
            summary.warnings.append(
                f"{name}：已按原账单修正 {record['corrected']} 笔收支或交易证据"
            )
    return summary


def service_to_json(s: Service) -> dict:
    """Service → db.replace_services 需要的 dict（日期转 ISO，金额保持 int 分）。"""
    return {
        "name": s.name,
        "merchant_canonical": s.merchant_canonical,
        "product_key": s.product_key,
        "billing_period": s.billing_period,
        "amount_cents": s.amount_cents,
        "status": s.status,
        "first_seen": s.first_seen.isoformat(),
        "last_charged": s.last_charged.isoformat(),
        "expected_next": s.expected_next.isoformat() if s.expected_next else None,
        "price_history": [[d.isoformat(), c] for d, c in s.price_history],
    }


def drafts_to_events(drafts, created_at: str, service_id: int | None) -> list[dict]:
    """EventDraft(单个/列表/None) → 落库 dict；detect_* 无发现时返回 []。"""
    if drafts is None:
        return []
    if not isinstance(drafts, list):
        drafts = [drafts]
    return [
        {
            "kind": d.kind,
            "service_id": d.service_id if d.service_id is not None else service_id,
            "severity": d.severity,
            "evidence_txn_ids": list(d.evidence_txn_ids),
            "detail": d.detail,
            "created_at": created_at,
        }
        for d in drafts
    ]


def collect_duplicate_events(txns: list[Txn], today: date) -> list[dict]:
    """全量交易上的重复扣费检测（含 transfer：转账重复同样值得提示）。"""
    events: list[dict] = []
    by_group: dict[tuple[str, str | None], list[Txn]] = {}
    for t in txns:
        by_group.setdefault((t.source, t.merchant_canonical), []).append(t)
    for (source, canonical), group in sorted(
        by_group.items(), key=lambda kv: (kv[0][1] or "", kv[0][0])
    ):
        for ev in drafts_to_events(rules.detect_duplicate(group), today.isoformat(), None):
            ev["detail"] = ev["detail"] or f"{source}:{canonical}"
            events.append(ev)
    return events


@dataclass
class ServiceFindings:
    """单个服务的规则发现；僵尸迁移由 session 依据 post_decision 决定。"""

    hikes: list[dict] = field(default_factory=list)
    posts: list[dict] = field(default_factory=list)
    idles: list[dict] = field(default_factory=list)
    renewals: list[dict] = field(default_factory=list)
    post_decision: object = None  # 触发退订后扣费的落地决定（Decision，供迁移记录）


@dataclass(frozen=True)
class IdleCandidate:
    """待质询的闲置候选（唯一读数口径：report/check 与 skills/interrogate 共用）。"""

    service: Service
    periods: int
    reason: str
    event_id: int | None = None


def pending_idle_candidates(conn: sqlite3.Connection) -> list[IdleCandidate]:
    """待质询闲置候选：现行 idle_suspect 事件挂着、仍 active、且无未放弃决定的服务。

    过滤口径必须与 collect_service_events 的 idle 分支一致（有决定就不再质询），
    因此这里是「候选数」的唯一来源——check 的提示数与 interrogate 实际会问的条数
    不允许各算各的。
    """
    services = {s.service_id: s for s in db.load_services(conn)}
    decided = {d.service_id for d in db.load_decisions(conn) if d.status != "dropped"}
    seen: set[int] = set()
    out: list[IdleCandidate] = []
    for e in db.load_events(conn, origin=EVENT_ORIGIN_RULE):
        if e.kind != KIND_IDLE_SUSPECT or e.service_id is None or e.service_id in seen:
            continue
        if e.service_id in decided:
            continue
        svc = services.get(e.service_id)
        if svc is None or svc.status != STATUS_ACTIVE:
            continue
        seen.add(e.service_id)
        out.append(
            IdleCandidate(
                service=svc,
                periods=len(e.evidence_txn_ids),
                reason=e.detail,
                event_id=e.event_id,
            )
        )
    return out


def collect_service_events(
    service: Service,
    svc_txns: list[Txn],
    svc_decisions: list,
    today: date,
) -> ServiceFindings:
    """按服务跑涨价/退订后扣费/闲置/续费四类规则（纯计算，仅返回发现）。"""
    found = ServiceFindings()

    # post_cancellation：cancel 实际落地后（宽限外）仍扣费。
    # 基准是 executed_at（真正执行退订的日期）而非 decided_at：决定与执行之间的
    # 扣费发生在用户还没退掉的时候，不算「退订后仍扣费」。
    # 旧数据无 executed_at（decided 即落地）回退 decided_at。
    for dec in sorted(
        (d for d in svc_decisions if d.action == ACTION_CANCEL and d.status == DECISION_DONE),
        key=lambda d: d.executed_at or d.decided_at,
    ):
        executed_at = dec.executed_at or dec.decided_at
        found.posts = drafts_to_events(
            rules.detect_post_cancellation(svc_txns, executed_at, CANCEL_GRACE_DAYS),
            today.isoformat(),
            service.service_id,
        )
        if found.posts:
            found.post_decision = dec
            break

    if (
        service.billing_period == "unknown"
        or not profile_merchant(
            svc_txns, fixed_residual=service.product_key == FIXED_RESIDUAL_KEY
        ).is_fixed_subscription
    ):
        return found
    found.hikes = drafts_to_events(
        rules.detect_price_hike(service, svc_txns), today.isoformat(), service.service_id
    )

    # 续费判定必须在 post_decision 之后：规则按「本次审计后的状态」过滤，
    # 否则首次审计时服务还是重建出的 cancelled，detect_renewal_upcoming 直接
    # 返回 None，而 session 随后才转 zombie——同一场景首审漏报、二审才出现。
    # 状态迁移只归 session（§5）：这里只喂一份改过状态的副本给纯函数，不写 service。
    renewal_status = STATUS_ZOMBIE if found.post_decision is not None else service.status
    found.renewals += drafts_to_events(
        rules.detect_renewal_upcoming(
            replace(service, status=renewal_status), today, RENEWAL_SOON_DAYS
        ),
        today.isoformat(),
        service.service_id,
    )
    for ev in found.renewals:
        # 红线 §1.4：日历推断的证据 = 拟合所用的最近扣费记录
        if not ev["evidence_txn_ids"]:
            ev["evidence_txn_ids"] = [t.key for t in svc_txns if t.amount_cents > 0][-3:]

    # idle：仅标记（info）；有未放弃决定的服务的答案已知，不再重复质询
    if not [d for d in svc_decisions if d.status != "dropped"]:
        found.idles = drafts_to_events(
            rules.detect_idle(service, svc_txns), today.isoformat(), service.service_id
        )
    return found
