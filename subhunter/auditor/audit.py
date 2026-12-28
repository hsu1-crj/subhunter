"""归一账单、重建派生台账并收集带证据的规则事件。"""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from .. import db
from ..config import Config
from ..ledger import group_products, product_transactions, services_from_products
from ..merchant_profile import FIXED_RESIDUAL_KEY
from ..models import CATEGORY_TRANSFER, STATUS_ZOMBIE, Service, Txn, event_evidence_key
from . import pipeline, session

# 可注入依赖的类型别名
NormalizeFn = Callable[..., object]
BuildServicesFn = Callable[[list[Txn], date], list[Service]]


@dataclass
class AuditResult:
    """一次 audit 的全部产物；txns 供 report 计算 KPI / 月份过滤。"""

    events: list[dict] = field(default_factory=list)
    services: list[Service] = field(default_factory=list)
    normalize: object = None
    txns: list[Txn] = field(default_factory=list)
    # 报告与状态迁移都使用台账 UPSERT 返回的真实 service_id。
    service_names: dict[int, str] = field(default_factory=dict)
    transitions: list[str] = field(default_factory=list)
    merchant_knowledge: list[dict] = field(default_factory=list)


def _historical_product(service: Service, products: dict[str, list[Txn]]) -> str | None:
    """全部历史扣费的日期、金额与笔数均指向一个产品才允许沿用决定。"""
    history = Counter(service.price_history)
    if not history:
        return None
    matched = None
    for key, txns in products.items():
        found = Counter(
            (t.date, t.amount_cents) for t in txns if (t.date, t.amount_cents) in history
        )
        if found:
            if matched is not None or not key or not (history <= found):
                return None
            matched = key
    return matched


def _restore_services(
    conn: sqlite3.Connection, services: list[Service], merchants: dict[str, dict[str, list[Txn]]]
) -> dict:
    prior = db.load_services(conn)
    existing = {(s.merchant_canonical, s.product_key) for s in prior}
    current = {(s.merchant_canonical, s.product_key): s for s in services}
    claims: dict[tuple[str, str], list[Service]] = defaultdict(list)
    for old in prior:
        if old.product_key not in ("", FIXED_RESIDUAL_KEY):
            continue
        merchant = old.merchant_canonical
        product = _historical_product(old, merchants.get(merchant, {}))
        if product == old.product_key:
            continue
        if product and (merchant, product) in current and (merchant, product) not in existing:
            claims[merchant, product].append(old)
        if old.product_key == FIXED_RESIDUAL_KEY and (merchant, old.product_key) in current:
            # 新残组已无法证明与旧残组相同；腾出固定键，保留旧决定的独立身份。
            old.product_key = f"history:{old.service_id}"
            db.rekey_service(conn, old.service_id, old.product_key)
    for (_, product), owners in claims.items():
        if len(owners) == 1:
            (old,) = owners
            db.rekey_service(conn, old.service_id, product)
            old.product_key = product

    decisions = db.decisions_by_service_key(conn)
    session_ids = {
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT service_id FROM audit_events WHERE origin='session'"
        )
    }
    for old in prior:
        key = (old.merchant_canonical, old.product_key)
        if key in current:
            current[key].status = old.status
        elif key in decisions or old.service_id in session_ids:
            old.expected_next = None
            old.billing_period = "unknown"
            services.append(old)
    return decisions


def run_audit(
    conn: sqlite3.Connection,
    cfg: Config,
    today: date | None = None,
    *,
    llm_call: object = None,
    normalize_fn: NormalizeFn | None = None,
    build_services_fn: BuildServicesFn | None = None,
    progress: Callable[[str], None] | None = None,
    on_retry_progress: Callable[[int, int], None] | None = None,
    on_item_progress: Callable[[dict], None] | None = None,
) -> AuditResult:
    """audit 管道：归一 → 噪声过滤 → 台账（带状态保持）→ 五规则 → 落库。

    状态机（AGENTS.md §5）：audit 重建台账时按 canonical 恢复既有状态；
    落地 cancel 决定后仍扣费 → cancelled→zombie（迁移伴随 session 事件）。
    LLM 未配置时归一对新商户保持原文，缓存与规则照常运行。

    progress：阶段边界回调（归一/台账/规则/落库），供 Web 审计页的流式进度。
    on_retry_progress(attempt, delay)：LLM 退避重试观测回调（issue #12），转发给
    组装的默认 llm_call；注入 llm_call 的调用方（测试/CLI）行为不变。
    两者回调抛异常都只被忽略——进度观测尽力而为，不得影响审计本身。
    on_item_progress：逐项结构化进度 {phase: normalize|rules, completed, total, item}；
    normalize 按唯一商户完成计数，rules 按真实服务完成计数，回调失败不影响审计。
    """
    from ..llm.normalize import normalize_txns

    if today is None:
        today = date.today()
    result = AuditResult()

    def report(phase: str) -> None:
        if progress is not None:
            try:
                progress(phase)
            except Exception:  # noqa: BLE001 — 进度失败不得拖垮审计
                pass

    def report_item(phase: str, completed: int, total: int, item: str) -> None:
        if on_item_progress is not None:
            try:
                on_item_progress(
                    {"phase": phase, "completed": completed, "total": total, "item": item}
                )
            except Exception:  # noqa: BLE001 — 观测失败不得拖垮审计
                pass

    txns = db.load_txns(conn)
    report("归一商户（新商户可能调用 LLM，需要几十秒）…")
    normalize_kwargs: dict = {"llm_call": llm_call}
    if normalize_fn is None:
        normalize_kwargs["on_progress"] = lambda current, total, merchant: report_item(
            "normalize", current, total, merchant
        )
        normalize_kwargs["on_retry"] = on_retry_progress
    else:
        # 注入旧接口不要求新增 kwargs；支持新接口的实现可观测真实逐项进度。
        from inspect import Parameter, signature

        parameters = signature(normalize_fn).parameters
        if "on_progress" in parameters or any(
            p.kind == Parameter.VAR_KEYWORD for p in parameters.values()
        ):
            normalize_kwargs["on_progress"] = lambda current, total, merchant: report_item(
                "normalize", current, total, merchant
            )
    result.normalize = (normalize_fn or normalize_txns)(conn, txns, cfg, **normalize_kwargs)

    # 只有已启用知识工具且 raw 严格命中公共别名时才查询。任何交易字段/未知名称
    # 都不进入工具；网络正文只作为报告上下文，绝不作为下面规则的证据。
    from .. import knowledge_tools

    tool_settings = knowledge_tools.public_settings()
    if (
        tool_settings["builtin_search"]
        or tool_settings["builtin_pages"]
        or tool_settings["mcp"]["enabled"]
    ):
        public_raws: dict[str, str] = {}
        for raw in sorted({t.merchant_raw for t in txns}):
            public_name = knowledge_tools.public_match(raw)
            if public_name is not None:
                public_raws.setdefault(public_name, raw)
        for current, (public_name, raw) in enumerate(sorted(public_raws.items()), 1):
            result.merchant_knowledge.append(knowledge_tools.lookup_merchant(raw))
            report_item("knowledge", current, len(public_raws), public_name)

    report("重建台账与续费日历…")
    # 归一和公共知识查询可能访问网络。只在本地读取决定、重建并发布结果时持写锁。
    with db.transaction(conn):
        txns = db.load_txns(conn)
        result.txns = txns
        merchants = group_products(txns)
        if build_services_fn is None:
            services = services_from_products(merchants)
        else:
            services = build_services_fn(
                [t for t in txns if t.category != CATEGORY_TRANSFER], today
            )

        decisions = _restore_services(conn, services, merchants)

        db.rewrite_events(conn, [])
        ids = db.replace_services(conn, [pipeline.service_to_json(s) for s in services])
        result.services = services
        duplicate = pipeline.collect_duplicate_events(txns, today)
        hikes, posts, idles, renewals = [], [], [], []
        for i, service in enumerate(services, 1):
            key = (service.merchant_canonical, service.product_key)
            sid = ids[key]
            service.service_id = sid
            result.service_names[sid] = service.name
            rows = product_transactions(service, merchants.get(service.merchant_canonical, {}))
            found = pipeline.collect_service_events(service, rows, decisions.get(key, []), today)
            hikes.extend(found.hikes)
            posts.extend(found.posts)
            idles.extend(found.idles)
            renewals.extend(found.renewals)
            if found.post_decision is not None and service.status != STATUS_ZOMBIE:
                dec = found.post_decision
                executed = dec.executed_at or dec.decided_at
                reason = f"决定 #{dec.decision_id} 落地于 {executed} 后仍扣费"
                evidence = found.posts[0]["evidence_txn_ids"]
                session._transition(
                    conn, sid, service.status, STATUS_ZOMBIE, reason, today, evidence
                )
                result.transitions.append(
                    f"{service.status}→{STATUS_ZOMBIE}｜{service.name}｜{reason}"
                )
                service.status = STATUS_ZOMBIE
            report_item("rules", i, len(services), service.name)

        report("落库事件与状态迁移…")
        dismissed = db.dismissed_evidence_keys(conn)
        result.events = [
            e
            for e in hikes + posts + duplicate + idles + renewals
            if event_evidence_key(e["kind"], e["evidence_txn_ids"]) not in dismissed
        ]
        db.rewrite_events(conn, result.events)
    return result
