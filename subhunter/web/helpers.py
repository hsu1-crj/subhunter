"""Web 层公共辅助函数、SVG 图表渲染与向后兼容的 Legacy 台账投影。"""

from __future__ import annotations

import ipaddress
import math
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, timedelta
from html import escape

from flask import Flask, render_template, request

from .. import db
from ..config import Config
from ..ledger import is_stale, service_transactions
from ..llm.agent import PendingConfirmation
from ..models import (
    ACTION_CANCEL,
    DECISION_DONE,
    DECISION_OPEN,
    GOAL_ACHIEVED,
    GOAL_ACTIVE,
    GOAL_DROPPED,
    GOAL_MISSED,
    KIND_LABELS,
    SEV_HIGH,
    SEV_INFO,
    SEV_WARN,
    STATUS_ACTIVE,
    STATUS_CANCELLED,
    STATUS_ZOMBIE,
    Service,
    yuan,
)
from ..spending import CategoryBreakdown, monthly_cents

# 单次上传上限：账单 zip 通常 < 10 MiB；给足余量同时防内存打爆
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
# 对话 Agent：限制会话数量与单条消息长度，防止内存与 token 无界增长
AGENT_MAX_CONVERSATIONS = 20
AGENT_MAX_MESSAGE_CHARS = 2000

_SEVERITY_LABELS = {SEV_HIGH: "高危", SEV_WARN: "警告", SEV_INFO: "提示"}
_BUDGET_STATUS_LABELS = {"ok": "正常", "pace_warning": "进度偏快", "over_budget": "已超支"}
_GOAL_STATUS_LABELS = {
    GOAL_ACTIVE: "进行中",
    GOAL_ACHIEVED: "已达成",
    GOAL_MISSED: "未达成",
    GOAL_DROPPED: "已放弃",
}
_ANOMALY_KIND_LABELS = {
    "large_outlier": "单笔大额",
    "frequent_small": "高频消费",
    "duplicate_charge": "疑似重复扣款",
}
_MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")

# 10 大消费分类色板变量名（定义在 static/css/app.css）
CATEGORY_COLOR_VARS: dict[str, str] = {
    "food": "var(--cat-food)",
    "groceries": "var(--cat-groceries)",
    "shopping": "var(--cat-shopping)",
    "transport": "var(--cat-transport)",
    "housing": "var(--cat-housing)",
    "entertainment": "var(--cat-entertainment)",
    "health": "var(--cat-health)",
    "education": "var(--cat-education)",
    "digital_service": "var(--cat-digital_service)",
    "other": "var(--cat-other)",
}

# Web 台账状态徽章（语义对齐 tui/strings.py，但不依赖 TUI）
_WEB_STATUS_LABELS = {
    STATUS_ACTIVE: "在用",
    "idle_suspect": "疑似闲置",
    STATUS_ZOMBIE: "僵尸续费",
    STATUS_CANCELLED: "已退订",
}
_WEB_PERIOD_LABELS = {
    "weekly": "每周",
    "monthly": "每月",
    "quarterly": "每季",
    "semiannual": "每半年",
    "annual": "每年",
    "unknown": "周期待确认",
}
_WEB_STALE_LABEL = "待更新"
_WEB_STALE_NOTE = "台账过期，建议重新导出账单"


@dataclass
class _AgentConversation:
    messages: list[dict]
    pending: PendingConfirmation | None = None
    pending_id: str = ""

    def card(self) -> dict:
        assert self.pending is not None
        return {
            "id": self.pending_id,
            "label": self.pending.label,
            "name": self.pending.name,
            "args": self.pending.args,
            "preview": self.pending.preview,
        }


class _AuditBusy(ValueError):
    """另一个 Web 请求正在运行审计。"""


def _bps_pct(bps: int, *, signed: bool = False) -> str:
    """基点（10000 = 100.0%）→ 百分比字符串（纯整数运算，不用 float）。"""
    prefix = "+" if signed and bps > 0 else "-" if bps < 0 else ""
    abs_bps = abs(bps)
    return f"{prefix}{abs_bps // 100}.{(abs_bps % 100) // 10}%"


def cost_yuan(micros: int) -> str:
    """微元 → 元字符串（int 运算，红线 §1.5）。"""
    from ..llm.costs import format_micros

    return format_micros(micros)


def _as_bool(value: object) -> bool:
    """表单/JSON 里的布尔值统一解析（字符串 "false"/"0" 不得当成 True）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _local_settings_request(bind_host: str, remote_addr: str | None) -> bool:
    """Require loopback binding, client IP, and Host to avoid DNS rebinding."""
    if bind_host == "localhost":
        bound = True
    else:
        try:
            bound = ipaddress.ip_address(bind_host).is_loopback
        except ValueError:
            bound = False
    try:
        remote = ipaddress.ip_address(remote_addr or "").is_loopback
    except ValueError:
        remote = False
    host = request.host
    if host.startswith("["):
        host = host[1:].split("]", 1)[0]
    else:
        host = host.split(":", 1)[0]
    try:
        local_host = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        local_host = host == "localhost"
    return bound and remote and local_host


def _reload_llm_config(cfg: Config) -> Config:
    """Apply persisted settings immediately while preserving explicit app DB/KB paths."""
    fresh = Config.from_env()
    return replace(fresh, db_path=cfg.db_path, knowledge_dir=cfg.knowledge_dir)


def _audit_result_html(conn: sqlite3.Connection, result, *, app: Flask) -> str:
    """审计结果 → 摘要片段（同步 /api/audit 与 SSE 流共用同一渲染）。"""
    del conn
    normalize = getattr(result, "normalize", None)
    with app.app_context():
        return render_template(
            "_audit_result.html",
            events=result.events,
            services=len(result.services),
            transitions=result.transitions,
            llm_calls=getattr(normalize, "llm_calls", 0),
            unresolved=getattr(normalize, "unresolved", 0),
            cached_hits=getattr(normalize, "cached_hits", 0),
            merchant_knowledge=getattr(result, "merchant_knowledge", []),
            kind_labels=KIND_LABELS,
            severity_labels=_SEVERITY_LABELS,
        )


def _render_trend_svg(
    data: list[tuple[str, int]],
    width: int = 720,
    height: int = 192,
    label: Callable[[str], str] | None = None,
    *,
    selected_month: str | None = None,
    interactive_months: bool = False,
) -> str:
    """(标签, 金额分) 序列 → 纸感极简 SVG 折线图（金额保持 int 分，浮点仅用于像素坐标）。"""
    if not data:
        return ""
    left, right, top, bottom = 58, 22, 18, 34
    plot_w = width - left - right
    plot_h = height - top - bottom
    values = [cents for _, cents in data]
    max_v = max([*values, 0])
    min_v = min([*values, 0])
    span = max_v - min_v or 1

    def x_at(i: int) -> float:
        return left + (plot_w / 2 if len(data) == 1 else plot_w * (i + 0.5) / len(data))

    def y_at(cents: int) -> float:
        return top + (max_v - cents) * plot_h / span

    xs = [x_at(i) for i in range(len(data))]
    ys = [y_at(cents) for cents in values]
    baseline = y_at(0)

    points = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys, strict=True))
    area = (
        f"M {xs[0]:.1f} {baseline:.1f} "
        + " ".join(f"L {x:.1f} {y:.1f}" for x, y in zip(xs, ys, strict=True))
        + f" L {xs[-1]:.1f} {baseline:.1f} Z"
    )

    grid = []
    labels = []
    for frac in (0, 1, 2):
        value = max_v - (max_v - min_v) * frac // 2
        y = y_at(value)
        grid.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" '
            'stroke="var(--border-subtle)" stroke-width="1"/>'
        )
        labels.append(
            f'<text x="{left - 10}" y="{y:.1f}" text-anchor="end" '
            f'dominant-baseline="middle" fill="var(--fg-muted)" font-size="11">'
            f"{yuan(value)}</text>"
        )

    bar_w = min(44.0, max(20.0, (plot_w / max(1, len(data))) * 0.5))
    fmt = label or (lambda key: f"{key[5:]}月")
    bars: list[str] = []
    dots: list[str] = []
    month_labels: list[str] = []
    for x, y, (key, cents) in zip(xs, ys, data, strict=True):
        is_selected = selected_month == key
        safe_key = escape(key, quote=True)
        safe_amt = escape(yuan(cents), quote=True)
        cls = "trend-point is-selected" if is_selected else "trend-point"
        click_attr = (
            f' data-month="{safe_key}" tabindex="0" role="button"' if interactive_months else ""
        )
        if interactive_months:
            bars.append(
                f'<rect class="trend-bar{" is-selected" if is_selected else ""}" '
                f'x="{x - bar_w / 2:.1f}" y="{top:.1f}" width="{bar_w:.1f}" '
                f'height="{plot_h:.1f}" rx="8" data-month="{safe_key}" data-yuan="{safe_amt}"/>'
            )
        dots.append(
            f'<g class="{cls}"{click_attr} data-label="{safe_key}" data-yuan="{safe_amt}">'
            f"<title>{safe_key}：¥{safe_amt}</title>"
            f'<circle class="trend-hit" cx="{x:.1f}" cy="{y:.1f}" r="14" fill="transparent"/>'
            f'<circle class="trend-dot" cx="{x:.1f}" cy="{y:.1f}" '
            f'r="{5.0 if is_selected else 3.5:.1f}"/>'
            "</g>"
        )
        month_labels.append(
            f'<text x="{x:.1f}" y="{height - 10}" text-anchor="middle" '
            f'class="trend-axis-label{" is-selected" if is_selected else ""}" '
            f'font-size="11">{escape(fmt(key))}</text>'
        )

    return (
        f'<svg class="trend-svg" viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="近 {len(data)} 个月消费趋势">'
        + "".join(grid)
        + "".join(bars)
        + f'<path d="{area}" fill="var(--accent)" opacity="0.05"/>'
        + f'<polyline points="{points}" fill="none" stroke="var(--accent)" '
        'stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>'
        + "".join(dots)
        + "".join(labels)
        + "".join(month_labels)
        + "</svg>"
    )


def _render_donut_svg(
    categories: tuple[CategoryBreakdown, ...] | list[CategoryBreakdown],
    total_cents: int,
    *,
    selected_month: str = "",
) -> str:
    """分类占比纯 SVG Donut 环形图（零依赖，点击扇区跳转该分类流水明细）。"""
    positive = [c for c in categories if c.amount_cents > 0]
    if not positive or total_cents <= 0:
        return ""
    cx, cy, r = 90.0, 90.0, 68.0
    circumference = 2.0 * math.pi * r
    gap = 2.4 if len(positive) > 1 else 0.0
    offset = 0.0
    segments: list[str] = []
    for cat in positive:
        frac = min(1.0, max(0.0, cat.share_bps / 10_000.0))
        seg_len = circumference * frac
        if seg_len < 0.8:
            continue
        draw_len = max(0.8, seg_len - gap)
        color = CATEGORY_COLOR_VARS.get(cat.category, "var(--cat-other)")
        safe_cat = escape(cat.category, quote=True)
        safe_label = escape(cat.label, quote=True)
        safe_amt = escape(yuan(cat.amount_cents), quote=True)
        safe_pct = escape(_bps_pct(cat.share_bps), quote=True)
        href = f"/transactions?month={escape(selected_month, quote=True)}&category={safe_cat}"
        segments.append(
            f'<a href="{href}" class="donut-seg" data-category="{safe_cat}" '
            f'data-label="{safe_label}" data-yuan="{safe_amt}" data-pct="{safe_pct}">'
            f"<title>{safe_label}：¥{safe_amt}（{safe_pct}）</title>"
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="none" '
            f'stroke="{color}" stroke-width="16" '
            f'stroke-dasharray="{draw_len:.2f} {circumference:.2f}" '
            f'stroke-dashoffset="{-offset:.2f}" transform="rotate(-90 {cx:.1f} {cy:.1f})"/>'
            "</a>"
        )
        offset += seg_len
    return (
        '<svg class="donut-svg" viewBox="0 0 180 180" role="img" aria-label="消费分类占比环形图">'
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="none" '
        'stroke="var(--surface-elevated)" stroke-width="16"/>'
        + "".join(segments)
        + f'<text x="{cx:.1f}" y="{cy - 7:.1f}" text-anchor="middle" '
        'class="donut-center-label">本月净支出</text>'
        + f'<text x="{cx:.1f}" y="{cy + 14:.1f}" text-anchor="middle" '
        f'class="donut-center-value">¥{escape(yuan(total_cents))}</text>'
        "</svg>"
    )


def _service_txns(conn: sqlite3.Connection, service: Service) -> list[dict]:
    """仅展示该产品的流水，最近交易在前。"""
    rows = db.load_txns(conn, merchant=service.merchant_canonical)
    return [
        {
            "txn_id": txn.txn_id,
            "source": txn.source,
            "date": txn.date.isoformat(),
            "amount_cents": txn.amount_cents,
            "amount_yuan": yuan(txn.amount_cents),
            "merchant_raw": txn.merchant_raw,
            "category": txn.category or "-",
        }
        for txn in reversed(service_transactions(service, rows))
    ]


def _savings_cents(conn: sqlite3.Connection) -> int:
    """已落地 cancel 决定对应的月支出（Legacy 挽回金额口径）。"""
    services = db.load_services(conn)
    done_cancel_ids = {
        d.service_id
        for d in db.load_decisions(conn)
        if d.action == ACTION_CANCEL and d.status == DECISION_DONE
    }
    return sum(monthly_cents(s) for s in services if s.service_id in done_cancel_ids)


def _kpi_html(conn: sqlite3.Connection) -> str:
    """挽回金额片段（兼容既有决策更新响应）。"""
    return f'<span id="kpi-savings" class="counter-bump">{yuan(_savings_cents(conn))}</span>'


def _open_decisions(conn: sqlite3.Connection) -> list[dict]:
    """open 决定 + 服务名：计划去办但尚未确认已办的待办。"""
    rows: list[dict] = []
    for decision in db.load_decisions(conn):
        if decision.status != DECISION_OPEN:
            continue
        service = db.get_service(conn, decision.service_id)
        rows.append(
            {
                "decision": decision,
                "service_name": service.name if service else f"服务 #{decision.service_id}",
            }
        )
    return rows


def _open_decisions_html(conn: sqlite3.Connection, highlight: int | None = None) -> str:
    return render_template(
        "_open_decisions.html",
        open_decisions=_open_decisions(conn),
        highlight=highlight,
    )


def _has_open_decision(conn: sqlite3.Connection, service_id: int | None) -> bool:
    """检查服务是否有未完成的决策。"""
    if service_id is None:
        return False
    cur = conn.execute(
        "SELECT COUNT(*) FROM decisions WHERE service_id = ? AND status = ?",
        (service_id, DECISION_OPEN),
    )
    return cur.fetchone()[0] > 0


def _get_upcoming_renewals(conn: sqlite3.Connection, days: int = 3) -> list[dict]:
    """获取即将续费的服务（N 日内，口径对齐 report.render_today）。"""
    today = date.today()
    cutoff = (today + timedelta(days=days)).isoformat()
    cur = conn.execute(
        """
        SELECT service_id, name, merchant_canonical, amount_cents, expected_next
        FROM services
        WHERE status != ? AND expected_next IS NOT NULL AND expected_next != ''
          AND expected_next >= ? AND expected_next <= ?
        ORDER BY expected_next
        """,
        (STATUS_CANCELLED, today.isoformat(), cutoff),
    )
    rows = cur.fetchall()
    return [
        {
            "service_id": r[0],
            "name": r[1],
            "merchant": r[2],
            "amount_cents": r[3],
            "expected_next": r[4],
            "amount_yuan": yuan(r[3]),
        }
        for r in rows
    ]


def _get_active_services(conn: sqlite3.Connection) -> list[dict]:
    """读取完整订阅台账；状态、周期与续费信息同源于 services。"""
    today = date.today()
    result = []
    for service in sorted(db.load_services(conn), key=lambda s: (-s.amount_cents, s.name)):
        stale = is_stale(service, today)
        prices = [cents for _, cents in service.price_history]
        low, high = (min(prices), max(prices)) if prices else (0, 0)
        points = " ".join(
            f"{4 + index * 112 // max(1, len(prices) - 1)},"
            f"{28 - (price - low) * 24 // (high - low) if high > low else 16}"
            for index, price in enumerate(prices)
        )
        result.append(
            {
                "service_id": service.service_id,
                "name": service.name,
                "merchant": service.merchant_canonical,
                "billing_period": service.billing_period,
                "period_label": _WEB_PERIOD_LABELS.get(
                    service.billing_period, service.billing_period
                ),
                "amount_yuan": yuan(service.amount_cents),
                "amount_cents": service.amount_cents,
                "monthly_cents": monthly_cents(service),
                "status": service.status,
                "status_label": _WEB_STATUS_LABELS.get(service.status, service.status),
                "status_class": f"status-{service.status}",
                "stale": stale,
                "stale_label": _WEB_STALE_LABEL,
                "stale_note": _WEB_STALE_NOTE if stale else "",
                "last_charged": service.last_charged,
                "expected_next": (
                    service.expected_next if service.status != STATUS_CANCELLED else None
                ),
                "price_points": points if len(prices) > 1 else "",
                "price_first_yuan": yuan(prices[0]) if prices else "",
                "price_last_yuan": yuan(prices[-1]) if prices else "",
            }
        )
    return result


def _subscription_ledger_context(conn: sqlite3.Connection) -> dict:
    services = _get_active_services(conn)
    return {
        "services": services,
        "service_statuses": [
            {
                "status": status,
                "label": label,
                "count": sum(s["status"] == status for s in services),
            }
            for status, label in _WEB_STATUS_LABELS.items()
        ],
        "subscription_monthly_yuan": yuan(
            sum(s["monthly_cents"] for s in services if s["status"] != STATUS_CANCELLED)
        ),
    }


def _subscription_ledger_html(conn: sqlite3.Connection) -> str:
    return render_template("_subscription_ledger.html", **_subscription_ledger_context(conn))
