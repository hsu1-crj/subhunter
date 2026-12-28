"""主仪表盘、预算/目标 API 与统一快速搜索 Blueprint。"""

from __future__ import annotations

from collections import defaultdict
from datetime import date

from flask import Blueprint, current_app, jsonify, render_template, request

from .. import db, knowledge, mask, report, spending_rules
from ..actions import build_action_items
from ..agent_query import parse_yuan_to_cents
from ..llm.agent import ToolError
from ..models import (
    BUDGET_SCOPE_CATEGORY,
    BUDGET_SCOPE_TOTAL,
    CATEGORY_TRANSFER,
    KIND_LABELS,
    SPENDING_CATEGORIES,
    Txn,
    yuan,
)
from ..report import TREND_MONTHS, monthly_spend
from ..skills import unsub_guide
from ..spending import (
    SPENDING_CATEGORY_LABELS,
    resolve_spending_category,
    summarize_all_spending,
)
from .helpers import (
    _ANOMALY_KIND_LABELS,
    _BUDGET_STATUS_LABELS,
    _GOAL_STATUS_LABELS,
    _MONTH_RE,
    _SEVERITY_LABELS,
    CATEGORY_COLOR_VARS,
    _bps_pct,
    _get_upcoming_renewals,
    _has_open_decision,
    _open_decisions,
    _render_donut_svg,
    _render_trend_svg,
    _subscription_ledger_context,
    cost_yuan,
)

dashboard_bp = Blueprint("dashboard", __name__)


def _local_merchant_display_name(txn: Txn) -> str:
    """本机界面展示商户名（永不发给 LLM）：若商品名为泛称且有对方名称，优先展示可辨认名称。"""
    canonical = (txn.merchant_canonical or "").strip()
    raw = (txn.merchant_raw or "").strip()
    party = (txn.merchant_counterparty or "").strip()
    if canonical and canonical != raw:
        return canonical
    if party and (not raw or raw in ("午餐", "早餐", "晚餐", "消费", "商品", "支付")):
        return party
    return canonical or raw or party or "未知商户"


def _local_month_merchants(txns: list[Txn], selected_month: str) -> tuple[list[dict], list[dict]]:
    """统一口径（全量非转账）下的本机商户排行与待归类商户快捷项。"""
    grouped: dict[str, dict] = {}
    unclassified_map: dict[str, dict] = {}
    for txn in txns:
        if txn.category == CATEGORY_TRANSFER or txn.date.strftime("%Y-%m") != selected_month:
            continue
        cat = resolve_spending_category(txn)
        display = _local_merchant_display_name(txn)
        match_key = (txn.merchant_canonical or txn.merchant_raw or display).strip()
        entry = grouped.setdefault(
            display,
            {
                "name": display,
                "match_key": match_key,
                "category": cat,
                "category_label": SPENDING_CATEGORY_LABELS.get(cat, "其他"),
                "amount_cents": 0,
                "purchases": 0,
            },
        )
        entry["amount_cents"] += txn.amount_cents
        if txn.amount_cents > 0:
            entry["purchases"] += 1
            if cat == "other":
                u = unclassified_map.setdefault(
                    match_key,
                    {
                        "name": display,
                        "match_key": match_key,
                        "amount_cents": 0,
                        "purchases": 0,
                    },
                )
                u["amount_cents"] += txn.amount_cents
                u["purchases"] += 1

    merchants = sorted(grouped.values(), key=lambda r: (-r["amount_cents"], r["name"]))
    unclassified_items = sorted(
        unclassified_map.values(), key=lambda r: (-r["amount_cents"], r["name"])
    )
    return merchants, unclassified_items


@dashboard_bp.route("/")
def index():
    """个人消费分析主工作台（统一 V5.1 全量非转账口径 + Legacy 折叠面板）。"""
    conn = db.connect(current_app.config["DB_PATH"])
    try:
        action_items = build_action_items(conn, current_app.config["KNOWLEDGE_DIR"])
        pending_items = [
            item for item in action_items if not _has_open_decision(conn, item.service_id)
        ]
        upcoming = _get_upcoming_renewals(conn, days=3)
        ledger_context = _subscription_ledger_context(conn)
        open_decisions = _open_decisions(conn)

        txns = db.load_txns(conn)
        trend = monthly_spend(txns, months=TREND_MONTHS)
        raw_month = request.args.get("month")
        selected_month = raw_month if (raw_month and _MONTH_RE.fullmatch(raw_month)) else None
        if selected_month is None:
            if txns:
                selected_month = max(t.date.strftime("%Y-%m") for t in txns)
            else:
                selected_month = date.today().strftime("%Y-%m")

        overview = summarize_all_spending(txns, month=selected_month)
        comparison = spending_rules.compare_periods(txns, current_month=selected_month)
        budget_evals = spending_rules.evaluate_budgets(
            txns, db.load_budgets(conn, month=selected_month), selected_month
        )
        anomalies = spending_rules.detect_spending_anomalies(txns, month=selected_month)
        goal_evals = spending_rules.evaluate_goals(txns, db.load_spending_goals(conn))
        local_merchants, unclassified_items = _local_month_merchants(txns, selected_month)
        local_frequency = sorted(
            local_merchants, key=lambda r: (-r["purchases"], -r["amount_cents"], r["name"])
        )

        available_months = sorted({t.date.strftime("%Y-%m") for t in txns}, reverse=True)
        trend_total_cents = sum(cents for _, cents in trend)

        stats = report.monthly_stats(conn)
        from ..llm import costs

        active_cfg = current_app.config["CONFIG"]
        pricing = costs.pricing_status(active_cfg.llm_base_url, active_cfg.llm_model)

        return render_template(
            "dashboard.html",
            action_items=pending_items,
            open_decisions=open_decisions,
            upcoming=upcoming,
            **ledger_context,
            trend_svg=_render_trend_svg(
                trend, selected_month=selected_month, interactive_months=True
            ),
            donut_svg=_render_donut_svg(
                overview.categories, overview.total_cents, selected_month=selected_month
            ),
            trend_has_data=any(cents for _, cents in trend),
            trend_months=len(trend),
            trend_total_yuan=yuan(trend_total_cents),
            trend_range=f"{trend[0][0]} ~ {trend[-1][0]}",
            kind_labels=KIND_LABELS,
            severity_labels=_SEVERITY_LABELS,
            budget_status_labels=_BUDGET_STATUS_LABELS,
            goal_status_labels=_GOAL_STATUS_LABELS,
            anomaly_kind_labels=_ANOMALY_KIND_LABELS,
            spending_categories=[(c, SPENDING_CATEGORY_LABELS[c]) for c in SPENDING_CATEGORIES],
            category_color_vars=CATEGORY_COLOR_VARS,
            llm_calls=stats.calls,
            llm_cost_yuan=cost_yuan(stats.cost_micros),
            llm_unpriced=stats.unpriced_calls,
            roi_x=stats.roi_x,
            roi_recovered_yuan=yuan(stats.recovered_cents),
            pricing=pricing,
            overview=overview,
            comparison=comparison,
            budget_evals=budget_evals,
            anomalies=anomalies,
            goal_evals=goal_evals,
            local_merchants=local_merchants,
            local_frequency=local_frequency,
            unclassified_items=unclassified_items[:6],
            selected_month=selected_month,
            available_months=available_months,
            yuan=yuan,
            bps_pct=_bps_pct,
            has_transactions=bool(txns),
        )
    finally:
        conn.close()


@dashboard_bp.route("/api/budgets", methods=["POST"])
def api_budgets():
    """写入或更新月度总预算/分类预算（金额转为 int 分，经 check_write_origin 保护）。"""
    if not request.is_json:
        return jsonify({"error": "预算请求须为 JSON"}), 415
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "无效的预算请求"}), 400
    scope_type = data.get("scope_type")
    if not isinstance(scope_type, str) or scope_type not in (
        BUDGET_SCOPE_TOTAL,
        BUDGET_SCOPE_CATEGORY,
    ):
        return jsonify({"error": "scope_type 须为 total 或 category"}), 400
    raw_scope_key = data.get("scope_key")
    if raw_scope_key is None and "category" in data:
        raw_scope_key = data.get("category")
    scope_key = "" if raw_scope_key is None else raw_scope_key
    if not isinstance(scope_key, str):
        return jsonify({"error": "scope_key 须为文本"}), 400
    scope_key = scope_key.strip()
    raw_month = data.get("month", "")
    if not isinstance(raw_month, str):
        return jsonify({"error": "month 须为 YYYY-MM 或空串"}), 400
    month = raw_month.strip()
    if "limit_yuan" not in data:
        return jsonify({"error": "缺少必填字段 limit_yuan"}), 400
    try:
        limit_cents = parse_yuan_to_cents(data["limit_yuan"], "limit_yuan", allow_zero=False)
    except ToolError as exc:
        return jsonify({"error": str(exc)}), 400

    conn = db.connect(current_app.config["DB_PATH"])
    try:
        budget = db.upsert_budget(conn, scope_type, scope_key, month, limit_cents)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        conn.close()
    label = (
        "总预算"
        if budget.scope_type == BUDGET_SCOPE_TOTAL
        else SPENDING_CATEGORY_LABELS.get(budget.scope_key, budget.scope_key)
    )
    return (
        jsonify(
            {
                "ok": True,
                "budget": {
                    "budget_id": budget.budget_id,
                    "scope_type": budget.scope_type,
                    "scope_key": budget.scope_key,
                    "label": label,
                    "month": budget.month,
                    "limit_cents": budget.limit_cents,
                    "limit_yuan": yuan(budget.limit_cents),
                    "updated_at": budget.updated_at,
                },
            }
        ),
        200,
    )


@dashboard_bp.route("/api/budgets/<int:budget_id>", methods=["DELETE"])
def api_delete_budget(budget_id: int):
    """删除单条预算（受 check_write_origin 同源与 XHR 保护）。"""
    conn = db.connect(current_app.config["DB_PATH"])
    try:
        deleted = db.delete_budget(conn, budget_id)
    finally:
        conn.close()
    if not deleted:
        return jsonify({"error": f"预算 #{budget_id} 不存在"}), 404
    return jsonify({"ok": True, "budget_id": budget_id})


@dashboard_bp.route("/api/goals", methods=["POST"])
def api_goals():
    """创建消费目标或更新目标状态（mode=create|update，金额转为 int 分）。"""
    if not request.is_json:
        return jsonify({"error": "目标请求须为 JSON"}), 415
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "无效的目标请求"}), 400
    mode = data.get("mode", "create")
    if mode not in ("create", "update"):
        return jsonify({"error": "mode 须为 create 或 update"}), 400

    conn = db.connect(current_app.config["DB_PATH"])
    try:
        if mode == "create":
            month = data.get("month")
            title = data.get("title")
            category = data.get("category", "")
            note = data.get("note", "")
            if not isinstance(month, str) or not isinstance(title, str):
                return jsonify({"error": "month 与 title 须为文本"}), 400
            if not isinstance(category, str) or not isinstance(note, str):
                return jsonify({"error": "category 与 note 须为文本"}), 400
            if "target_yuan" not in data:
                return jsonify({"error": "缺少必填字段 target_yuan"}), 400
            try:
                target_cents = parse_yuan_to_cents(
                    data["target_yuan"], "target_yuan", allow_zero=False
                )
            except ToolError as exc:
                return jsonify({"error": str(exc)}), 400
            masked_title = mask.mask_text(title.strip())
            masked_note = mask.mask_text(note.strip())
            try:
                goal = db.create_spending_goal(
                    conn,
                    month.strip(),
                    masked_title,
                    target_cents,
                    category=category.strip(),
                    note=masked_note,
                )
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        else:
            raw_id = data.get("goal_id")
            if isinstance(raw_id, bool) or not str(raw_id).isdigit():
                return jsonify({"error": "goal_id 须为正整数"}), 400
            goal_id = int(raw_id)
            if goal_id < 1:
                return jsonify({"error": "goal_id 须为正整数"}), 400
            status = data.get("status")
            if not isinstance(status, str):
                return jsonify({"error": "status 须为文本"}), 400
            raw_note = data.get("note")
            if raw_note is not None and not isinstance(raw_note, str):
                return jsonify({"error": "note 须为文本"}), 400
            masked_note = mask.mask_text(raw_note.strip()) if raw_note is not None else None
            try:
                goal = db.update_spending_goal_status(
                    conn, goal_id, status.strip(), note=masked_note
                )
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            if goal is None:
                return jsonify({"error": f"目标 #{goal_id} 不存在"}), 404
    finally:
        conn.close()

    label = (
        "总支出"
        if not goal.category
        else SPENDING_CATEGORY_LABELS.get(goal.category, goal.category)
    )
    return (
        jsonify(
            {
                "ok": True,
                "goal": {
                    "goal_id": goal.goal_id,
                    "month": goal.month,
                    "category": goal.category,
                    "label": label,
                    "title": goal.title,
                    "target_cents": goal.target_cents,
                    "target_yuan": yuan(goal.target_cents),
                    "status": goal.status,
                    "reviewed_at": goal.reviewed_at,
                    "note": goal.note,
                },
            }
        ),
        200,
    )


@dashboard_bp.route("/api/search/quick")
def api_quick_search():
    """顶栏统一双段检索：本地账单商户汇总 + 本地消费/维权知识库。"""
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"query": "", "merchants": [], "knowledge": []})

    conn = db.connect(current_app.config["DB_PATH"])
    try:
        folded = query.casefold()
        agg: dict[str, dict] = defaultdict(lambda: {"amount_cents": 0, "count": 0, "category": ""})
        for txn in db.load_txns(conn):
            if txn.category == CATEGORY_TRANSFER:
                continue
            display = _local_merchant_display_name(txn)
            hay = " ".join(
                part for part in (display, txn.merchant_canonical or "", txn.merchant_raw) if part
            ).casefold()
            if folded not in hay:
                continue
            item = agg[display]
            item["amount_cents"] += txn.amount_cents
            if txn.amount_cents > 0:
                item["count"] += 1
            item["category"] = resolve_spending_category(txn)

        merchants = [
            {
                "name": name,
                "amount_yuan": yuan(info["amount_cents"]),
                "count": info["count"],
                "category": info["category"],
                "category_label": SPENDING_CATEGORY_LABELS.get(info["category"], "其他"),
            }
            for name, info in sorted(agg.items(), key=lambda kv: (-kv[1]["amount_cents"], kv[0]))[
                :6
            ]
        ]

        hits = knowledge.search(conn, current_app.config["KNOWLEDGE_DIR"], query, limit=4)
        if not hits and knowledge.platform_hint(query):
            hits = unsub_guide.platform_section_hits(current_app.config["CONFIG"], query)
        kb_items = [
            {
                "file": h.file,
                "section": h.section,
                "citation": h.citation,
                "snippet": h.body[:220],
                "body": h.body,
            }
            for h in hits[:4]
        ]
        return jsonify({"query": query, "merchants": merchants, "knowledge": kb_items})
    finally:
        conn.close()


@dashboard_bp.route("/search/knowledge")
def search_knowledge():
    """检索本地知识库片段（保留兼容旧前端与单测）。"""
    query = request.args.get("q", "").strip()
    if not query:
        return "<p>请输入搜索关键词</p>", 200

    conn = db.connect(current_app.config["DB_PATH"])
    try:
        hits = knowledge.search(conn, current_app.config["KNOWLEDGE_DIR"], query)
        if not hits and knowledge.platform_hint(query):
            hits = unsub_guide.platform_section_hits(current_app.config["CONFIG"], query)
        return render_template("_knowledge_results.html", hits=hits, query=query)
    finally:
        conn.close()


@dashboard_bp.route("/api/theme", methods=["POST"])
def api_theme():
    """主题切换（仅返回状态，实际存储在 localStorage）。"""
    return "", 204
