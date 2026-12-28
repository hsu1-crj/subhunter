"""交易流水明细页、筛选 API 与商户分类纠错闭环 Blueprint。"""

from __future__ import annotations

from datetime import date

from flask import Blueprint, current_app, jsonify, render_template, request

from .. import db, mask
from ..agent_query import parse_yuan_to_cents
from ..llm.agent import ToolError
from ..models import CATEGORY_TRANSFER, SPENDING_CATEGORIES, Txn, yuan
from ..spending import SPENDING_CATEGORY_LABELS, resolve_spending_category
from .helpers import _MONTH_RE, CATEGORY_COLOR_VARS, _as_bool

transactions_bp = Blueprint("transactions", __name__)


def _query_local_transactions(conn, params: dict) -> dict:
    """按组合条件筛选本机流水并返回分页结果与净消费汇总（纯 int 分）。"""
    month = (params.get("month") or "").strip()
    if month and not _MONTH_RE.fullmatch(month):
        month = ""
    date_from = (params.get("date_from") or "").strip()
    date_to = (params.get("date_to") or "").strip()
    category = (params.get("category") or "").strip()
    if category and category not in SPENDING_CATEGORIES:
        category = ""
    merchant = (params.get("merchant") or "").strip()
    source = (params.get("source") or "").strip().lower()
    if source not in ("alipay", "wechat"):
        source = ""
    include_transfers = _as_bool(params.get("include_transfers", False))
    sort = (params.get("sort") or "date_desc").strip()
    if sort not in ("date_desc", "date_asc", "amount_desc", "amount_asc"):
        sort = "date_desc"

    min_cents: int | None = None
    max_cents: int | None = None
    raw_min = (params.get("min_yuan") or "").strip()
    raw_max = (params.get("max_yuan") or "").strip()
    if raw_min:
        try:
            min_cents = parse_yuan_to_cents(raw_min, "min_yuan", allow_zero=True)
        except ToolError:
            min_cents = None
    if raw_max:
        try:
            max_cents = parse_yuan_to_cents(raw_max, "max_yuan", allow_zero=True)
        except ToolError:
            max_cents = None

    try:
        page = max(1, int(params.get("page") or 1))
    except ValueError:
        page = 1
    try:
        page_size = min(100, max(10, int(params.get("page_size") or 50)))
    except ValueError:
        page_size = 50

    d_from_obj = None
    d_to_obj = None
    if date_from:
        try:
            d_from_obj = date.fromisoformat(date_from)
        except ValueError:
            date_from = ""
    if date_to:
        try:
            d_to_obj = date.fromisoformat(date_to)
        except ValueError:
            date_to = ""

    all_txns = db.load_txns(conn)
    available_months = sorted({t.date.strftime("%Y-%m") for t in all_txns}, reverse=True)
    matched: list[tuple[Txn, str]] = []
    m_folded = merchant.casefold()

    for txn in all_txns:
        is_transfer = txn.category == CATEGORY_TRANSFER
        if is_transfer and not include_transfers:
            continue
        if month and txn.date.strftime("%Y-%m") != month:
            continue
        if d_from_obj is not None and txn.date < d_from_obj:
            continue
        if d_to_obj is not None and txn.date > d_to_obj:
            continue
        if source and txn.source.lower() != source:
            continue
        cat = CATEGORY_TRANSFER if is_transfer else resolve_spending_category(txn)
        if category and cat != category:
            continue
        if m_folded:
            hay = " ".join(
                p
                for p in (
                    txn.merchant_canonical or "",
                    txn.merchant_raw,
                    txn.merchant_counterparty,
                    txn.product_raw,
                )
                if p
            ).casefold()
            if m_folded not in hay:
                continue
        if min_cents is not None and abs(txn.amount_cents) < min_cents:
            continue
        if max_cents is not None and abs(txn.amount_cents) > max_cents:
            continue
        matched.append((txn, cat))

    if sort == "date_asc":
        matched.sort(key=lambda pair: (pair[0].date, pair[0].txn_id))
    elif sort == "amount_desc":
        matched.sort(key=lambda pair: (-pair[0].amount_cents, pair[0].date))
    elif sort == "amount_asc":
        matched.sort(key=lambda pair: (pair[0].amount_cents, pair[0].date))
    else:
        matched.sort(key=lambda pair: (pair[0].date, pair[0].txn_id), reverse=True)

    expense_cents = sum(
        t.amount_cents for t, c in matched if c != CATEGORY_TRANSFER and t.amount_cents > 0
    )
    refund_cents = sum(
        -t.amount_cents for t, c in matched if c != CATEGORY_TRANSFER and t.amount_cents < 0
    )
    net_cents = expense_cents - refund_cents
    total = len(matched)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, total_pages)
    start_idx = (page - 1) * page_size
    page_items = matched[start_idx : start_idx + page_size]

    rows = []
    for txn, cat in page_items:
        canonical = (txn.merchant_canonical or "").strip()
        raw = (txn.merchant_raw or "").strip()
        match_key = canonical or raw
        display = canonical or raw or txn.merchant_counterparty or "未知商户"
        rows.append(
            {
                "txn_id": txn.txn_id,
                "source": txn.source,
                "source_label": "支付宝" if txn.source == "alipay" else "微信",
                "date": txn.date.isoformat(),
                "merchant": display,
                "merchant_raw": raw,
                "match_key": match_key,
                "product_raw": txn.product_raw,
                "category": cat,
                "category_label": (
                    "内部转账"
                    if cat == CATEGORY_TRANSFER
                    else SPENDING_CATEGORY_LABELS.get(cat, "其他")
                ),
                "is_transfer": cat == CATEGORY_TRANSFER,
                "amount_cents": txn.amount_cents,
                "amount_yuan": yuan(txn.amount_cents),
                "direction": txn.direction or ("支出" if txn.amount_cents > 0 else "退款/收入"),
            }
        )

    return {
        "filters": {
            "month": month,
            "date_from": date_from,
            "date_to": date_to,
            "category": category,
            "merchant": merchant,
            "source": source,
            "min_yuan": raw_min,
            "max_yuan": raw_max,
            "include_transfers": include_transfers,
            "sort": sort,
        },
        "available_months": available_months,
        "summary": {
            "count": total,
            "expense_cents": expense_cents,
            "expense_yuan": yuan(expense_cents),
            "refund_cents": refund_cents,
            "refund_yuan": yuan(refund_cents),
            "net_cents": net_cents,
            "net_yuan": yuan(net_cents),
        },
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        },
        "transactions": rows,
    }


@transactions_bp.route("/transactions")
def transactions_page():
    """交易流水明细页：支持组合筛选、行内下拉改分类与个人分类规则管理。"""
    conn = db.connect(current_app.config["DB_PATH"])
    try:
        result = _query_local_transactions(conn, request.args)
        overrides = [
            {
                "override_id": o.override_id,
                "match_key": o.match_key,
                "category": o.category,
                "label": SPENDING_CATEGORY_LABELS.get(o.category, o.category),
                "note": o.note,
                "updated_at": o.updated_at,
            }
            for o in db.load_category_overrides(conn)
        ]
        return render_template(
            "transactions.html",
            **result,
            overrides=overrides,
            spending_categories=[(c, SPENDING_CATEGORY_LABELS[c]) for c in SPENDING_CATEGORIES],
            category_color_vars=CATEGORY_COLOR_VARS,
        )
    finally:
        conn.close()


@transactions_bp.route("/api/transactions", methods=["GET"])
def api_transactions():
    """交易流水只读筛选 API（JSON，支持分页与本机汇总）。"""
    conn = db.connect(current_app.config["DB_PATH"])
    try:
        return jsonify(_query_local_transactions(conn, request.args))
    finally:
        conn.close()


@transactions_bp.route("/api/categories/overrides", methods=["GET"])
def api_list_category_overrides():
    """列出用户全部个人分类纠错规则。"""
    conn = db.connect(current_app.config["DB_PATH"])
    try:
        rows = [
            {
                "override_id": o.override_id,
                "match_key": o.match_key,
                "category": o.category,
                "label": SPENDING_CATEGORY_LABELS.get(o.category, o.category),
                "note": o.note,
                "updated_at": o.updated_at,
            }
            for o in db.load_category_overrides(conn)
        ]
        return jsonify({"count": len(rows), "overrides": rows})
    finally:
        conn.close()


@transactions_bp.route("/api/categories/override", methods=["POST"])
def api_category_override():
    """记录商户分类纠错并回刷历史非转账交易。"""
    if not request.is_json:
        return jsonify({"error": "分类纠错请求须为 JSON"}), 415
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "无效的分类纠错请求"}), 400
    match_key = data.get("match_key")
    category = data.get("category")
    note = data.get("note", "")
    if not isinstance(match_key, str) or not match_key.strip():
        return jsonify({"error": "match_key 不能为空"}), 400
    if not isinstance(category, str) or not isinstance(note, str):
        return jsonify({"error": "category 与 note 须为文本"}), 400
    cleaned_key = match_key.strip()
    if mask.forbidden_fields(cleaned_key):
        return jsonify({"error": "match_key 不能包含手机号、邮箱、证件号或长数字串"}), 400
    masked_note = mask.mask_text(note.strip())

    conn = db.connect(current_app.config["DB_PATH"])
    try:
        with db.transaction(conn):
            override = db.upsert_category_override(
                conn, cleaned_key, category.strip(), note=masked_note
            )
            updated = db.apply_category_override(conn, override.match_key, override.category)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        conn.close()
    return (
        jsonify(
            {
                "ok": True,
                "override": {
                    "override_id": override.override_id,
                    "match_key": override.match_key,
                    "category": override.category,
                    "label": SPENDING_CATEGORY_LABELS.get(override.category, override.category),
                    "note": override.note,
                    "updated_at": override.updated_at,
                },
                "updated_transactions": updated,
            }
        ),
        200,
    )


@transactions_bp.route("/api/categories/override/<int:override_id>", methods=["DELETE"])
def api_delete_category_override(override_id: int):
    """删除一条个人分类纠错规则（受 check_write_origin 同源与 XHR 保护）。"""
    conn = db.connect(current_app.config["DB_PATH"])
    try:
        deleted = db.delete_category_override(conn, override_id)
    finally:
        conn.close()
    if not deleted:
        return jsonify({"error": f"分类规则 #{override_id} 不存在"}), 404
    return jsonify({"ok": True, "override_id": override_id})
