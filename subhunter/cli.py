"""CLI 入口（AGENTS.md §3）。只有入口层可以 import 任何下层模块。"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

from . import actions, db, report, spending, spending_rules
from .agent_query import parse_yuan_to_cents
from .auditor import session
from .auditor.audit import run_audit
from .auditor.pipeline import expand_paths, missing_paths, run_import
from .config import Config, LLMNotConfiguredError
from .llm.agent import ToolError
from .models import (
    ACTION_CANCEL,
    BUDGET_SCOPE_CATEGORY,
    BUDGET_SCOPE_TOTAL,
    DECISION_DROPPED,
    GOAL_ACHIEVED,
    GOAL_ACTIVE,
    GOAL_DROPPED,
    GOAL_MISSED,
    KIND_LABELS,
    SPENDING_CATEGORIES,
    Decision,
    Service,
    Txn,
    yuan,
)

_EPILOG = "本地个人消费分析与订阅审计：导入支付宝/微信账单，分析收支/预算/异动。裸命令启动 TUI。"
_MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
_BUDGET_STATUS_LABELS = {"ok": "正常", "pace_warning": "进度偏快", "over_budget": "已超支"}
_GOAL_STATUS_LABELS = {
    GOAL_ACTIVE: "进行中",
    GOAL_ACHIEVED: "已达成",
    GOAL_MISSED: "未达成",
    GOAL_DROPPED: "已放弃",
}
_ANOMALY_KIND_LABELS = {
    "large_outlier": "单笔大额",
    "frequent_small": "高频小额",
    "duplicate_charge": "疑似重复扣款",
}


def _bps_pct(bps: int, *, signed: bool = False) -> str:
    """基点（10000 = 100.0%）→ 百分比字符串（纯整数运算）。"""
    prefix = "+" if signed and bps > 0 else "-" if bps < 0 else ""
    abs_bps = abs(bps)
    return f"{prefix}{abs_bps // 100}.{(abs_bps % 100) // 10}%"


def _resolve_target_month(txns: list[Txn], raw_month: str | None) -> str:
    if raw_month is not None:
        if not _MONTH_RE.fullmatch(raw_month):
            raise ValueError(f"月份格式应为 YYYY-MM：{raw_month}")
        return raw_month
    if txns:
        return max(t.date.strftime("%Y-%m") for t in txns)
    return date.today().strftime("%Y-%m")


def _first_run_hint(cfg: Config) -> None:
    """首启（db 不存在）打印快速开始指引（AGENTS.md §10.1 P0-1）。

    指引复用 knowledge/ 的「账单导出」一节（与 TUI 导入向导同一文案来源）；
    db.connect 会静默建库，所以必须在任何命令碰 db 之前判断文件是否存在。
    """
    from .knowledge import section_body

    lines = [
        "首次使用 subhunter，三步开始你的第一份审计：",
        "",
        "1) 从账单 App 导出流水文件：",
    ]
    for file_name, label in (("alipay.md", "支付宝"), ("wechat.md", "微信")):
        body = section_body(cfg.knowledge_dir, file_name, "账单导出")
        if body:
            lines.append(f"  【{label}】" + body.replace("\n", "\n        "))
        else:  # 知识库缺失时回退到可操作的通用提示（§7.4）
            lines.append(f"  【{label}】在账单页导出流水，邮箱接收密码 zip。")
    lines += [
        "",
        "2) 导入（zip 需解压密码，纯 CSV 留空）：",
        "  subhunter import ~/Downloads/alipay账单.zip -p 密码",
        "",
        "3) 生成审计报告：",
        "  subhunter audit        # 涨价 / 重复扣费 / 退订后仍扣费",
        "  subhunter today        # 3 日内将扣费 + 到期未办的决定",
        "",
        "裸命令 subhunter 启动 TUI 仪表盘；也可 subhunter serve 启动 Web UI。",
    ]
    # stderr：audit 报告要管道友好（§3），提示不得混进报告输出
    print("\n".join(lines), file=sys.stderr)


def _expand_paths(inputs: list[str]) -> list[Path]:
    """文件/目录 → 账单文件列表；不存在的路径给警告后跳过（实现见 pipeline）。"""
    for raw in missing_paths(inputs):
        print(f"文件不存在，跳过: {raw}", file=sys.stderr)
    return expand_paths(inputs)


def _resolve_service(conn: sqlite3.Connection, token: str) -> int:
    """service id 或（唯一的）名称子串 → service_id。"""
    token = token.lstrip("#")
    if token.isdigit():
        sid = int(token)
        if db.get_service(conn, sid) is not None:
            return sid
        raise ValueError(f"service_id {sid} 不存在")
    rows = conn.execute(
        "SELECT service_id, name FROM services WHERE name LIKE ?", (f"%{token}%",)
    ).fetchall()
    if not rows:
        raise ValueError(f"未找到服务：{token}")
    if len(rows) > 1:
        detail = ", ".join(f"{r[0]}={r[1]}" for r in rows)
        raise ValueError(f"匹配到多个服务，请用 id：{detail}")
    return rows[0][0]


def _parse_due(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"日期格式应为 YYYY-MM-DD：{raw}") from exc


def _cmd_import(args: argparse.Namespace, cfg: Config) -> int:
    paths = _expand_paths(args.files)
    if not paths:
        print("未找到可导入的账单文件（支持 zip/csv/xlsx）。", file=sys.stderr)
        return 1
    conn = db.connect(cfg.db_path)
    try:
        summary = run_import(conn, paths, args.password, cfg)
    except Exception as exc:  # 可操作报错而非 traceback（AGENTS.md §7.4）
        print(f"导入失败: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    for err in summary.errors:
        print(f"跳过 {err}", file=sys.stderr)
        if "password" in err.lower() or "密码" in err:
            print("  提示: 密码可在支付宝「开具记录」页查看后重试。", file=sys.stderr)
    print(f"新增 {summary.inserted} 笔（跳过 {summary.skipped} 笔已存在）")
    for warning in summary.warnings:
        print(warning, file=sys.stderr)
    return 0 if not summary.errors else 1


def _cmd_audit(args: argparse.Namespace, cfg: Config) -> int:
    if not cfg.llm_configured:
        # 不交互、不阻断（脚本/cron 友好）：规则照常跑，只跳过 LLM 归一
        print(LLMNotConfiguredError.AUDIT_DEGRADED_MESSAGE, file=sys.stderr)
    conn = db.connect(cfg.db_path)
    try:
        result = run_audit(conn, cfg)
        print(report.render_audit(result, month=args.month, today=date.today()))
        for line in result.transitions:  # 状态迁移单独提示（stderr，报告管道友好）
            print(f"状态迁移: {line}", file=sys.stderr)
        unresolved = getattr(result.normalize, "unresolved", 0)
        if not cfg.llm_configured and unresolved:
            print(
                f"降级模式：{unresolved} 个商户未归一，保留原文并按产品证据筛选订阅"
                "（配置 LLM 后重跑 audit 即可归一）。",
                file=sys.stderr,
            )
    finally:
        conn.close()
    return 0


def _cmd_today(args: argparse.Namespace, cfg: Config) -> int:
    conn = db.connect(cfg.db_path)
    try:
        print(report.render_today(conn, date.today(), days=args.days))
    finally:
        conn.close()
    return 0


def _cmd_check(args: argparse.Namespace, cfg: Config) -> int:
    conn = db.connect(cfg.db_path)
    try:
        text = report.render_check(conn, date.today(), days=args.days)
        print(text)
    finally:
        conn.close()
    if args.notify:
        _notify("订阅刺客提醒", text)
    return 0


def _notify(title: str, body: str) -> None:
    """notify-send 桌面通知（cron 用）；缺失时降级为 stderr 提示，不影响退出码。"""
    exe = shutil.which("notify-send")
    if exe is None:
        print("未找到 notify-send，跳过桌面通知。", file=sys.stderr)
        return
    try:
        subprocess.run([exe, title, body], check=False, timeout=5, capture_output=True)
    except OSError as exc:
        print(f"桌面通知失败: {exc}", file=sys.stderr)


def _cmd_decide(args: argparse.Namespace, cfg: Config) -> int:
    conn = db.connect(cfg.db_path)
    guide: str | None = None
    try:
        sid = _resolve_service(conn, args.service)
        dec = session.decide(
            conn,
            sid,
            args.action,
            reason=args.reason or "",
            due_date=args.due,
            executed=args.executed,
        )
        if dec.action == ACTION_CANCEL:
            # P1-6：决定退订后立即给出可回溯的平台指引，用户不用再手动 `guide`
            guide = _skill("guide")(conn, cfg, sid)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    due = f", 期限 {dec.due_date}" if dec.due_date else ""
    print(f"已记录决定 #{dec.decision_id}：{dec.action}（{dec.status}{due}）")
    if args.executed and dec.action == "cancel":
        print("服务已标记为已退订；之后若再扣费，audit 将标记为僵尸续费。")
    if guide:
        print()
        print(guide)
    return 0


def _cmd_resolve(args: argparse.Namespace, cfg: Config) -> int:
    conn = db.connect(cfg.db_path)
    try:
        if args.drop:
            dec = db.get_decision(conn, args.decision_id)
            if dec is None:
                print(f"决定 #{args.decision_id} 不存在", file=sys.stderr)
                return 1
            updated = db.resolve_decision(
                conn, args.decision_id, DECISION_DROPPED, followup_result=args.result or ""
            )
            print(f"决定 #{args.decision_id} 已放弃。")
            del updated
            return 0
        try:
            dec = session.execute_decision(conn, args.decision_id)
        except ValueError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 1
        if dec is None:
            print(f"决定 #{args.decision_id} 不存在", file=sys.stderr)
            return 1
        svc = db.get_service(conn, dec.service_id)
        status = f"，服务状态 → {svc.status}" if svc is not None else ""
        print(f"决定 #{dec.decision_id} 已落地{status}。")
        return 0
    finally:
        conn.close()


def _cmd_actions(args: argparse.Namespace, cfg: Config) -> int:
    conn = db.connect(cfg.db_path)
    try:
        items = actions.build_action_items(conn, cfg.knowledge_dir)
        print(actions.render_actions(items))
    finally:
        conn.close()
    return 0


def _cmd_dismiss(args: argparse.Namespace, cfg: Config) -> int:
    conn = db.connect(cfg.db_path)
    try:
        if args.key:
            eid = db.find_event_by_evidence_key(conn, args.key)
            if eid is None:
                print(f"错误: 未找到证据键对应的事件：{args.key}", file=sys.stderr)
                return 1
        else:
            eid = args.event_id
        did, key = db.dismiss_event(conn, eid, args.note or "")
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(f"已关闭事件 #{eid}（dismissal #{did}，按证据键 {key} 生效）")
    return 0


def _cmd_guide(args: argparse.Namespace, cfg: Config) -> int:
    conn = db.connect(cfg.db_path)
    try:
        print(_skill("guide")(conn, cfg, _resolve_service(conn, args.service)))
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def _cmd_appeal(args: argparse.Namespace, cfg: Config) -> int:
    conn = db.connect(cfg.db_path)
    try:
        print(_skill("appeal")(conn, cfg, _resolve_service(conn, args.service)))
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def _cmd_interrogate(args: argparse.Namespace, cfg: Config) -> int:
    conn = db.connect(cfg.db_path)
    try:
        _skill("interrogate")(conn, cfg)
    finally:
        conn.close()
    return 0


def _cmd_export_dataset(args: argparse.Namespace, cfg: Config) -> int:
    from .dataset import (
        UnsafeOutputPathError,
        UnsafeSampleError,
        ensure_output_path,
        export_records,
        write_jsonl,
    )

    try:
        out = ensure_output_path(Path(args.out), cfg.db_path)
    except UnsafeOutputPathError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    conn = db.connect(cfg.db_path)
    try:
        records, stats = export_records(conn, min_hits=args.min_hits)
    finally:
        conn.close()
    try:
        write_jsonl(out, records)
    except UnsafeSampleError as exc:
        print(f"错误: {exc}；该样本不导出，请清理 merchant_cache 后重试。", file=sys.stderr)
        return 1
    print(f"已导出 {stats.samples} 条微调样本 → {out}（跳过 {stats.skipped_empty} 条）")
    if stats.skipped_unsafe:
        print(f"安全边界：跳过 {stats.skipped_unsafe} 条含禁止字段的缓存条目。", file=sys.stderr)
    if stats.categories:
        dist = "，".join(f"{k}={v}" for k, v in sorted(stats.categories.items()))
        print(f"类别分布：{dist}")
    if not stats.samples:
        print("提示：缓存为空（尚未跑过归一），先 subhunter import + audit。", file=sys.stderr)
    return 0


def _cmd_export(args: argparse.Namespace, cfg: Config) -> int:
    """导出台账/流水 CSV：默认台账；文件名或 --table 指定流水。"""
    from .dataset import UnsafeOutputPathError
    from .exporters import export_csv

    # 兼容两种写法：--table transactions；或直接 --csv transactions.csv（AGENTS §10.1）
    table = args.table
    if table is None:
        table = "transactions" if Path(args.csv).stem.lower() == "transactions" else "services"

    conn = db.connect(cfg.db_path)
    try:
        path, count = export_csv(conn, table, Path(args.csv), db_path=cfg.db_path)
    except UnsafeOutputPathError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    label = "台账" if table == "services" else "流水"
    print(f"已导出{label} {count} 条记录 → {path}（UTF-8 BOM，Excel 可直接打开）")
    return 0


def _cmd_monthly(args: argparse.Namespace, cfg: Config) -> int:
    conn = db.connect(cfg.db_path)
    try:
        print(_skill("monthly")(conn, cfg, month=args.month))
    finally:
        conn.close()
    return 0


def _cmd_cost(args: argparse.Namespace, cfg: Config) -> int:
    """LLM 成本与 ROI（V3：挽回金额 vs LLM 成本）。"""
    from .llm import costs

    if args.refresh_prices:
        try:
            dates = costs.refresh_prices()
        except (OSError, UnicodeError, ValueError) as exc:
            print(f"官方价目表刷新失败：{exc}；继续使用本地快照。", file=sys.stderr)
            return 1
        print(f"官方价目表已更新：DeepSeek {dates['deepseek']}，GLM {dates['glm']}")

    conn = db.connect(cfg.db_path)
    try:
        stats = report.monthly_stats(conn, args.month)
        summary = db.llm_cost_summary(conn, args.month)
        by_month = db.llm_calls_by_month(conn)
    finally:
        conn.close()

    scope = f"{args.month}" if args.month else "累计"
    print(f"== LLM 成本（{scope}）==")
    print(
        f"调用 {stats.calls} 次｜输入 {summary['prompt_tokens']} tokens"
        f"｜输出 {summary['completion_tokens']} tokens"
    )
    status = costs.pricing_status(cfg.llm_base_url, cfg.llm_model)
    cheap_status = costs.pricing_status(cfg.llm_base_url, cfg.llm_model_cheap)
    statuses = (status, cheap_status)
    if any(item.price is not None for item in statuses):
        print("计价说明：token 成本为估算值，不等于 API 账单；历史记录不随刷新重算。")
        seen: set[str | None] = set()
        for model, item in ((cfg.llm_model, status), (cfg.llm_model_cheap, cheap_status)):
            if item.price is None or model in seen:
                continue
            seen.add(model)
            origin = (
                f"官方快照 {item.as_of}（{item.source_url}）"
                if item.source_url
                else "环境变量手动单价"
            )
            label = "；快照已过期" if item.stale else ""
            print(f"  {model}: {origin}；{item.basis}{label}")
    elif stats.calls:
        print("计价说明：未匹配官方提供方和模型的单价；仅环境变量手动单价可覆盖。")
    if stats.unpriced_calls:
        print(f"⚠ {stats.unpriced_calls} 次调用未计价（提供方/模型单价未知）：成本与 ROI 不完整。")
        print(
            "  可设置 SUBHUNTER_LLM_PRICE_INPUT / SUBHUNTER_LLM_PRICE_OUTPUT"
            "（元/百万 tokens）覆盖后续调用；已有记录不追溯重算。"
        )
    if stats.calls:
        print(f"已计价成本（估算）: {costs.format_micros(stats.cost_micros)} 元")
    else:
        print("已计价成本（估算）: 无 LLM 调用记录")

    print(f"\n挽回金额（{scope}，已落地退订的月支出）: {report.yuan(stats.recovered_cents)} 元")
    if stats.roi_x is None:
        if stats.unpriced_calls:
            print("ROI: 无法计算（存在未计价调用）")
        elif stats.cost_micros <= 0:
            print("ROI: 无法计算（成本为 0）")
        elif stats.recovered_cents <= 0:
            print("ROI: 无法计算（无挽回金额）")
        else:  # pragma: no cover — roi_x 已覆盖上面三种情形
            print("ROI: 无法计算")
    else:
        print(f"ROI（估算）: {stats.roi_x}x（挽回金额 / 估算 LLM 成本）")

    if by_month:
        print("\n== 按月已计价成本（估算）==")
        for ym, calls, micros in by_month:
            print(f"  {ym}｜{calls} 次｜{costs.format_micros(micros)} 元")
    return 0


def _cmd_summary(args: argparse.Namespace, cfg: Config) -> int:
    """个人消费总览：分类占比 + 环比对比 + 消费异动 + 预算进度 + 消费目标。

    传入 --review 时，直接调用 monthly_review Skill 生成体检报告与可执行建议（支持离线降级）。
    """
    conn = db.connect(cfg.db_path)
    try:
        txns = db.load_txns(conn)
        try:
            target_month = _resolve_target_month(txns, args.month)
        except ValueError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 1
        if getattr(args, "review", False):
            print(_skill("monthly_review")(conn, cfg, month=target_month))
            return 0
        overview = spending.summarize_all_spending(txns, month=target_month)
        comparison = spending_rules.compare_periods(txns, current_month=target_month)
        budgets = spending_rules.evaluate_budgets(
            txns, db.load_budgets(conn, month=target_month), target_month
        )
        anomalies = spending_rules.detect_spending_anomalies(txns, month=target_month)
        goals = spending_rules.evaluate_goals(
            txns, db.load_spending_goals(conn, month=target_month)
        )
    finally:
        conn.close()

    print(f"=== 个人消费总览（{target_month}）===")
    print(
        f"净支出: ¥{yuan(overview.total_cents)}｜"
        f"总支出 ¥{yuan(overview.gross_cents)}｜退款 -¥{yuan(overview.refund_cents)}｜"
        f"{overview.purchases} 笔｜日均 ¥{yuan(overview.daily_avg_cents)}"
    )
    if overview.unclassified:
        print(f"待细化归类: {overview.unclassified} 笔（暂归入「其他」）")

    print("\n== 分类占比 ==")
    if overview.categories:
        for cat in overview.categories:
            print(
                f"  - {cat.label}（{cat.category}）: ¥{yuan(cat.amount_cents)}"
                f"（{_bps_pct(cat.share_bps)}，{cat.purchases} 笔，"
                f"笔均 ¥{yuan(cat.avg_ticket_cents)}）"
            )
    else:
        print("  本月暂无消费记录。")

    print(f"\n== 环比变化（vs {comparison.previous_label}）==")
    sign = "+" if comparison.delta_cents > 0 else ""
    pct = (
        f"（{_bps_pct(comparison.change_bps, signed=True)}）"
        if comparison.change_bps is not None
        else "（上月无对比支出）"
    )
    print(
        f"  总净支出: ¥{yuan(comparison.previous_total_cents)} → "
        f"¥{yuan(comparison.current_total_cents)}（{sign}¥{yuan(comparison.delta_cents)}{pct}）"
    )
    if comparison.significant_increases:
        print("  显著上涨分类：")
        for inc in comparison.significant_increases:
            inc_pct = f"（{_bps_pct(inc.change_bps, signed=True)}）" if inc.change_bps else ""
            print(
                f"    * {inc.label}: ¥{yuan(inc.previous_cents)} → ¥{yuan(inc.current_cents)}"
                f"（+¥{yuan(inc.delta_cents)}{inc_pct}）"
            )

    print("\n== 消费异动 ==")
    if anomalies:
        for item in anomalies:
            kind_label = _ANOMALY_KIND_LABELS.get(item.kind, item.kind)
            print(
                f"  - [{item.severity}] {kind_label}｜{item.merchant}｜"
                f"¥{yuan(item.amount_cents)}｜{item.detail}"
            )
    else:
        print("  本月无消费异动。")

    print("\n== 预算进度 ==")
    if budgets:
        for b in budgets:
            status_label = _BUDGET_STATUS_LABELS.get(b.status, b.status)
            daily = (
                f"，剩余日均可用 ¥{yuan(b.daily_allowance_cents)}"
                if b.days_remaining > 0
                else "，本月已结束"
            )
            print(
                f"  - {b.label} [{status_label}]: 已用 ¥{yuan(b.spent_cents)} / "
                f"¥{yuan(b.limit_cents)}（{_bps_pct(b.usage_bps)}），"
                f"剩余 ¥{yuan(b.remaining_cents)}{daily}"
            )
    else:
        print("  未设置预算（可用 subhunter budget --set 3000 设定）。")

    print("\n== 消费目标 ==")
    if goals:
        for g in goals:
            status_label = _GOAL_STATUS_LABELS.get(g.computed_status, g.computed_status)
            print(
                f"  - #{g.goal_id} {g.title}（{g.label}）[{status_label}]: "
                f"实际 ¥{yuan(g.actual_cents)} / 目标 ¥{yuan(g.target_cents)}"
            )
    else:
        print("  未设置本月消费目标。")
    return 0


def _cmd_budget(args: argparse.Namespace, cfg: Config) -> int:
    """查看月度预算进度，或使用 --set 设置月度总预算/分类预算（int 分）。"""
    category = args.category
    if category is not None and category not in SPENDING_CATEGORIES:
        print(
            f"错误: 未知分类 {category!r}（可选：{'、'.join(SPENDING_CATEGORIES)}）",
            file=sys.stderr,
        )
        return 1

    conn = db.connect(cfg.db_path)
    try:
        if args.set is not None:
            try:
                limit_cents = parse_yuan_to_cents(args.set, "--set", allow_zero=False)
            except ToolError as exc:
                print(f"错误: {exc}", file=sys.stderr)
                return 1
            budget_month = "" if args.month is None else args.month
            if budget_month and not _MONTH_RE.fullmatch(budget_month):
                print(f"错误: 月份格式应为 YYYY-MM：{budget_month}", file=sys.stderr)
                return 1
            scope_type = BUDGET_SCOPE_CATEGORY if category else BUDGET_SCOPE_TOTAL
            scope_key = category or ""
            try:
                budget = db.upsert_budget(conn, scope_type, scope_key, budget_month, limit_cents)
            except ValueError as exc:
                print(f"错误: {exc}", file=sys.stderr)
                return 1
            label = (
                "总预算"
                if scope_type == BUDGET_SCOPE_TOTAL
                else spending.SPENDING_CATEGORY_LABELS.get(scope_key, scope_key)
            )
            month_label = budget.month or "默认月模板"
            print(f"已设置预算：{label}（{month_label}）上限 ¥{yuan(budget.limit_cents)}")
            return 0

        txns = db.load_txns(conn)
        try:
            target_month = _resolve_target_month(txns, args.month)
        except ValueError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 1
        evals = spending_rules.evaluate_budgets(
            txns, db.load_budgets(conn, month=target_month), target_month
        )
        if category is not None:
            evals = [e for e in evals if e.scope_key == category]
    finally:
        conn.close()

    print(f"=== 预算进度（{target_month}）===")
    if not evals:
        print("未设置预算。示例：subhunter budget --set 3000 或 --set 1500 --category food")
        return 0
    for b in evals:
        status_label = _BUDGET_STATUS_LABELS.get(b.status, b.status)
        daily = (
            f"｜剩余日均可用 ¥{yuan(b.daily_allowance_cents)}"
            if b.days_remaining > 0
            else "｜本月已结束"
        )
        print(
            f"- {b.label} [{status_label}]｜已用 ¥{yuan(b.spent_cents)} / "
            f"¥{yuan(b.limit_cents)}（{_bps_pct(b.usage_bps)}）｜"
            f"剩余 ¥{yuan(b.remaining_cents)}{daily}"
        )
    return 0


def _cmd_agent(args: argparse.Namespace, cfg: Config) -> int:
    """对话 Agent：模型自主选择并调用工具（llm/agent.py + agent_tools.py）。

    带参数 = 单次提问；无参数 = REPL（空行或 Ctrl-D 退出）。工具步骤打印到 stderr，
    最终回复打印到 stdout（管道友好）。
    """
    from .agent_tools import build_agent
    from .llm.agent import AgentEvent, PendingConfirmation
    from .llm.client import LLMResponseError, UnsafeRequestError

    if not cfg.llm_configured:
        print(str(LLMNotConfiguredError()), file=sys.stderr)
        return 1
    conn = db.connect(cfg.db_path)
    try:
        agent = build_agent(conn, cfg, profile=args.profile)

        def show(event: AgentEvent) -> None:
            if event.type == "tool_execution_start":
                print(f"  → {event.data['label']} {event.data['raw']}", file=sys.stderr)
            elif event.type == "tool_execution_end" and event.data["result"].is_error:
                print(f"  ✗ {event.data['result'].content}", file=sys.stderr)

        agent.subscribe(show)

        def ask(text: str) -> bool:
            try:
                value = agent.prompt(text)
                while isinstance(value, PendingConfirmation):
                    print(
                        f"需要确认：{value.label} {json.dumps(value.args, ensure_ascii=False)}",
                        file=sys.stderr,
                    )
                    try:
                        print("确认执行？[y/N] ", end="", file=sys.stderr, flush=True)
                        answer = input()
                    except EOFError:
                        answer = ""
                    value = agent.resume(answer.strip().lower() in {"y", "yes"})
                print(value)
            except (LLMResponseError, UnsafeRequestError) as exc:
                print(f"错误: {exc}", file=sys.stderr)
                return False
            return True

        if args.message:
            return 0 if ask(" ".join(args.message)) else 1
        print("subhunter agent：直接提问，空行或 Ctrl-D 退出。", file=sys.stderr)
        while True:
            try:
                line = input("你> ").strip()
            except EOFError:
                break
            if not line:
                break
            ask(line)
        return 0
    finally:
        conn.close()


def _cmd_skill(args: argparse.Namespace, cfg: Config) -> int:
    """查看可用声明式 Skill Playbook 与本地技能注册表。"""
    from . import skills

    del cfg
    if args.skill_action == "list":
        playbooks = skills.list_playbooks()
        print("== 声明式消费顾问 Skill Playbooks（Agent 可通过 load_skill / /slash 调用）==")
        for pb in playbooks:
            triggers = " / ".join(pb.triggers[:3])
            tools = ", ".join(pb.recommended_tools) or "-"
            print(f"  - /{pb.name}（{pb.title}）: {pb.description}")
            print(f"    触发词: {triggers}｜推荐工具: {tools}")
        print("\n== 已注册本地技能（离线 / CLI / Legacy 兼容）==")
        for item in skills.all_skills():
            print(f"  - {item.name}: {item.description}")
        return 0
    return 1


def _skill(name: str):
    """技能懒加载：只在使用时 import（AGENTS.md §4：Skill 注册表）。"""
    from . import skills

    return skills.get(name).run


# ---- 调试工具（AGENTS.md §10.1 P0-2：30s 内定位「为什么某发现没被检测到」）----


def _cmd_inspect(args: argparse.Namespace, cfg: Config) -> int:
    """只读打印 db 现状：统计 → 台账 → 事件 → 决定 → 归一缓存，调参/排障用。"""
    conn = db.connect(cfg.db_path)
    try:
        n_txn = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        n_cache = conn.execute("SELECT COUNT(*) FROM merchant_cache").fetchone()[0]
        n_hits = conn.execute("SELECT COALESCE(SUM(hits),0) FROM merchant_cache").fetchone()[0]
        print(
            f"== 概览 ==\n"
            f"transactions {n_txn} 笔｜services {len(db.load_services(conn))} 条｜"
            f"audit_events {len(db.load_events(conn))} 条｜"
            f"decisions {len(db.load_decisions(conn))} 条\n"
            f"merchant_cache {n_cache} 条（累计命中 {n_hits} 次）"
        )

        services = db.load_services(conn)
        if services:
            print("\n== 台账 services ==")
            for s in services:
                prices = "/".join(report.yuan(c) for _, c in s.price_history) or "-"
                nxt = s.expected_next.isoformat() if s.expected_next else "-"
                print(
                    f"  #{s.service_id} {s.name}｜{s.status}｜{s.billing_period}｜"
                    f"{report.yuan(s.amount_cents)}｜上次 {s.last_charged}｜下次 {nxt}｜"
                    f"价格史 {prices}"
                )

        events = db.load_events(conn)
        if events:
            print("\n== 事件 audit_events ==")
            for e in events:
                name = (
                    db.get_service(conn, e.service_id).name
                    if e.service_id is not None and db.get_service(conn, e.service_id)
                    else "-"
                )
                print(
                    f"  #{e.event_id} [{e.severity}] {KIND_LABELS.get(e.kind, e.kind)}"
                    f"｜{name}｜证据 {','.join(e.evidence_txn_ids) or '-'}｜{e.detail}"
                )

        decisions = db.load_decisions(conn)
        if decisions:
            print("\n== 决定 decisions ==")
            for d in decisions:
                svc = db.get_service(conn, d.service_id)
                print(
                    f"  #{d.decision_id} {svc.name if svc else d.service_id}｜{d.action}"
                    f"｜{d.status}｜决定于 {d.decided_at}"
                    f"｜落地 {d.executed_at.isoformat() if d.executed_at else '-'}"
                    f"｜{d.reason or '-'}"
                )

        if args.cache:
            print("\n== 归一缓存 merchant_cache ==")
            for raw, canonical, category, hits in conn.execute(
                "SELECT raw, canonical, category, hits FROM merchant_cache ORDER BY hits DESC"
            ):
                print(f"  {raw!r} → {canonical}（{category or '-'}，命中 {hits}）")
        elif n_cache:
            print(f"\n（merchant_cache 共 {n_cache} 条，--cache 查看全部）")
    finally:
        conn.close()
    return 0


def _cmd_replay(args: argparse.Namespace, cfg: Config) -> int:
    """重放指定服务，或逐项重放同一商户下的所有产品。"""
    from .ledger import group_products, product_transactions

    conn = db.connect(cfg.db_path)
    try:
        token = args.service
        matches = []
        if not token.lstrip("#").isdigit():
            matches = [
                s
                for s in db.load_services(conn)
                if s.merchant_canonical.casefold() == token.casefold()
            ]
        if not matches:
            service = db.get_service(conn, _resolve_service(conn, token))
            matches = [service]
        merchant = matches[0].merchant_canonical
        products = group_products(db.load_txns(conn, merchant=merchant)).get(merchant, {})
        for service in matches:
            txns = product_transactions(service, products)
            decisions = db.load_decisions(conn, service_id=service.service_id)
            _replay_product(service, txns, decisions)
    finally:
        conn.close()
    return 0


def _replay_product(svc: Service, txns: list[Txn], decisions: list[Decision]) -> None:
    from .auditor import pipeline
    from .ledger import fit_period

    print(
        f"== replay: {svc.name}（#{svc.service_id}）==\n"
        f"状态 {svc.status}｜周期 {svc.billing_period}｜现行 {report.yuan(svc.amount_cents)}\n"
        f"价格史 {[(report.yuan(c), d.isoformat()) for d, c in svc.price_history]}\n"
        f"相关交易 {len(txns)} 笔："
    )
    for t in txns:
        print(
            f"  {t.date} {report.yuan(t.amount_cents):>8} {t.key}｜raw={t.merchant_raw!r}"
            f"｜canonical={t.merchant_canonical or '-'}｜类别 {t.category or '-'}"
        )
    if decisions:
        print(
            "决定："
            + "；".join(
                f"#{d.decision_id} {d.action}/{d.status}"
                f"（落地 {d.executed_at.isoformat() if d.executed_at else '未落地'}）"
                for d in decisions
            )
        )
    today = date.today()
    found = pipeline.collect_service_events(svc, txns, decisions, today)
    print("\n== 规则逐条判定 ==")
    for rule, events, reason in (
        ("price_hike", found.hikes, "无同一固定产品的相邻涨价证据"),
        ("duplicate_charge", pipeline.collect_duplicate_events(txns, today), "无同额重复扣费证据"),
        ("post_cancellation", found.posts, "无已落地 cancel，或宽限期外无扣费"),
        ("idle_suspect", found.idles, "期数不足、有使用信号或已有处理决定"),
        ("renewal_upcoming", found.renewals, "缺少有效续费日历或不在提醒窗口内"),
    ):
        print(f"  {rule}:", "；".join(e["detail"] for e in events) or f"未触发（{reason}）")
    positive = [t for t in txns if t.amount_cents > 0]
    period = fit_period([t.date for t in positive], [t.amount_cents for t in positive])
    print(f"\n周期拟合（ledger.fit_period）: {period}；台账记录 {svc.billing_period}")


def _cmd_llm_trace(args: argparse.Namespace, cfg: Config) -> int:
    """LLM 调用追踪开关与查看（AGENTS.md §10.1 P1-5）。

    无参数 → 查看记录摘要（含原始请求，已脱敏）；on/off → 写/删标记文件。
    """
    from .llm import trace

    if args.mode in ("on", "off"):
        path = trace.set_enabled(args.mode == "on")
        if args.mode == "on":
            print(f"已开启 LLM 追踪：{path}\n记录目录 {trace.trace_dir()}（每行一条 JSON，已脱敏）")
            print("查看：subhunter llm-trace [--date YYYY-MM-DD] [--limit N]")
        else:
            print(f"已关闭 LLM 追踪（标记文件已删除：{path}）")
        return 0

    print(
        f"追踪状态: {'已开启' if trace.enabled() else '已关闭'}"
        f"｜目录 {trace.trace_dir()}｜标记 {trace.marker_path()}"
    )
    print(
        "开启: subhunter llm-trace on｜关闭: subhunter llm-trace off"
        "（也可 SUBHUNTER_LLM_TRACE=1 临时开启）"
    )
    day = date.fromisoformat(args.date) if args.date else date.today()
    entries = trace.read_entries(day, limit=args.limit)
    if not entries:
        print(f"\n{day} 无记录。")
        return 0
    print(f"\n== {day} 共 {len(entries)} 条（最多显示 {args.limit} 条）==")
    for i, e in enumerate(entries, 1):
        status = f"失败: {e['error']}" if e.get("error") else "成功"
        print(
            f"\n#{i} {e.get('ts', '')} {e.get('model', '')} {e.get('duration_ms', 0)}ms｜{status}"
        )
        for msg in e.get("messages") or []:
            print(f"  [{msg.get('role')}] {msg.get('content')}")
        if e.get("response") is not None:
            print(f"  响应: {json.dumps(e['response'], ensure_ascii=False)}")
        if args.json:
            print(f"  原始: {json.dumps(e, ensure_ascii=False)}")
    return 0


def _cmd_tui(cfg: Config) -> int:
    from .tui import run as _tui_run

    _tui_run(cfg)
    return 0


def _cmd_serve(args: argparse.Namespace, cfg: Config) -> int:
    """启动 Web UI（Flask，可选依赖）。"""
    try:
        from .web import run as _web_run
    except ImportError:
        print(
            "Web UI 需要安装可选依赖：\n  uv sync --extra web\n或：\n  pip install -e '.[web]'",
            file=sys.stderr,
        )
        return 1
    _web_run(cfg, host=args.host, port=args.port)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="subhunter", description=_EPILOG)
    sub = parser.add_subparsers(dest="command", required=False)

    p_import = sub.add_parser("import", help="导入账单文件或目录")
    p_import.add_argument("files", nargs="+", help="账单文件/目录（目录递归 zip/csv/xlsx）")
    p_import.add_argument("--password", "-p", default=None, help="密码 zip 的解压密码")
    p_import.set_defaults(func=_cmd_import)

    p_audit = sub.add_parser("audit", help="生成审计报告")
    p_audit.add_argument("--month", default=None, help="只看该月，格式 YYYY-MM")
    p_audit.set_defaults(func=_cmd_audit)

    p_today = sub.add_parser("today", help="未来几天将扣费 + 到期决定")
    p_today.add_argument("--days", type=int, default=3, help="提醒窗口天数")
    p_today.set_defaults(func=_cmd_today)

    p_check = sub.add_parser("check", help="提醒总入口（cron 友好，可 --notify）")
    p_check.add_argument("--days", type=int, default=3, help="提醒窗口天数")
    p_check.add_argument("--notify", action="store_true", help="用 notify-send 弹桌面通知")
    p_check.set_defaults(func=_cmd_check)

    p_actions = sub.add_parser("actions", help="行动清单")
    p_actions.set_defaults(func=_cmd_actions)

    p_dismiss = sub.add_parser("dismiss", help="关闭已核实的规则事件（无台账商户也可闭环）")
    p_dismiss.add_argument(
        "event_id", nargs="?", type=int, default=None, help="事件 id（audit 报告里的编号）"
    )
    p_dismiss.add_argument(
        "--key", default=None, help="按证据键关闭（actions 输出的稳定句柄，跨 audit 有效）"
    )
    p_dismiss.add_argument("--note", default="", help="核实备注")
    p_dismiss.set_defaults(func=_cmd_dismiss)

    p_decide = sub.add_parser("decide", help="记录决定（cancel/downgrade/keep/investigate）")
    p_decide.add_argument("service", help="服务 id 或名称子串")
    p_decide.add_argument("action", choices=["cancel", "downgrade", "keep", "investigate"])
    p_decide.add_argument("--reason", default="", help="决定理由")
    p_decide.add_argument("--due", type=_parse_due, default=None, help="截止日 YYYY-MM-DD")
    p_decide.add_argument("--executed", action="store_true", help="立即落地（cancel → 已退订）")
    p_decide.set_defaults(func=_cmd_decide)

    p_resolve = sub.add_parser("resolve", help="决定落地（取消订阅已执行）")
    p_resolve.add_argument("decision_id", type=int)
    p_resolve.add_argument("--result", default="", help="回执/备注")
    p_resolve.add_argument("--drop", action="store_true", help="放弃该决定")
    p_resolve.set_defaults(func=_cmd_resolve)

    p_guide = sub.add_parser("guide", help="退订指引（知识库引用）")
    p_guide.add_argument("service", help="服务 id 或名称子串")
    p_guide.set_defaults(func=_cmd_guide)

    p_appeal = sub.add_parser("appeal", help="申诉话术（LLM + 知识库引用）")
    p_appeal.add_argument("service", help="服务 id 或名称子串")
    p_appeal.set_defaults(func=_cmd_appeal)

    p_interrogate = sub.add_parser("interrogate", help="质询对话：确认闲置订阅")
    p_interrogate.set_defaults(func=_cmd_interrogate)

    p_summary = sub.add_parser("summary", help="个人消费总览：分类占比、环比、异动、预算与目标")
    p_summary.add_argument(
        "--month", default=None, help="只看该月，格式 YYYY-MM（默认最新有数据月）"
    )
    p_summary.add_argument(
        "--review",
        action="store_true",
        help="调用 monthly_review 技能生成含可执行建议的月度消费体检（支持离线降级）",
    )
    p_summary.set_defaults(func=_cmd_summary)

    p_skill = sub.add_parser("skill", help="查看可用消费顾问 Skill Playbook")
    p_skill.add_argument("skill_action", choices=["list"], help="list：列出所有声明式与本地技能")
    p_skill.set_defaults(func=_cmd_skill)

    p_budget = sub.add_parser("budget", help="查看预算进度或设置月度总预算/分类预算")
    p_budget.add_argument(
        "--month", default=None, help="指定月份 YYYY-MM（--set 省略时保存为默认月模板）"
    )
    p_budget.add_argument("--set", default=None, metavar="AMOUNT_YUAN", help="设置预算上限（元）")
    p_budget.add_argument(
        "--category",
        default=None,
        metavar="CAT",
        help=f"分类预算码（可选：{', '.join(SPENDING_CATEGORIES)}；省略=总预算）",
    )
    p_budget.set_defaults(func=_cmd_budget)

    p_agent = sub.add_parser("agent", help="对话 Agent：模型自主调用消费分析/预算/知识库工具")
    p_agent.add_argument(
        "--profile",
        choices=["spending", "legacy_subscription"],
        default="spending",
        help="Agent 模式：spending=个人消费顾问（默认），legacy_subscription=旧版订阅审计",
    )
    p_agent.add_argument("message", nargs="*", help="单次提问；省略则进入对话模式")
    p_agent.set_defaults(func=_cmd_agent)

    p_export = sub.add_parser("export-dataset", help="导出归一微调样本（JSONL，raw 已脱敏）")
    p_export.add_argument("--out", default="dataset.jsonl", help="输出 JSONL 路径")
    p_export.add_argument("--min-hits", type=int, default=0, help="只用命中次数 ≥ N 的缓存条目")
    p_export.set_defaults(func=_cmd_export_dataset)

    p_export_csv = sub.add_parser("export", help="导出 CSV（台账/流水，Excel 可直接打开）")
    p_export_csv.add_argument("--csv", required=True, help="输出 CSV 路径，如 services.csv")
    p_export_csv.add_argument(
        "--table",
        choices=["services", "transactions"],
        default=None,
        help="导出内容：services=台账（默认）/transactions=流水；可用文件名 transactions.csv 省略",
    )
    p_export_csv.set_defaults(func=_cmd_export)

    p_monthly = sub.add_parser("monthly", help="月报：报告 + 行动清单 + 挽回金额")
    p_monthly.add_argument("--month", default=None, help="只看该月，格式 YYYY-MM")
    p_monthly.set_defaults(func=_cmd_monthly)

    p_cost = sub.add_parser("cost", help="LLM 估算成本与 ROI（挽回金额 / LLM 成本）")
    p_cost.add_argument("--month", default=None, help="只看该月，格式 YYYY-MM")
    p_cost.add_argument(
        "--refresh-prices", action="store_true", help="联网更新官方 Markdown 单价快照"
    )
    p_cost.set_defaults(func=_cmd_cost)

    p_inspect = sub.add_parser("inspect", help="查看 db 现状（台账/事件/决定/缓存，调试用）")
    p_inspect.add_argument("--cache", action="store_true", help="额外打印全部归一缓存条目")
    p_inspect.set_defaults(func=_cmd_inspect)

    p_replay = sub.add_parser("replay", help="重放某服务的审计判定并解释规则触发与否")
    p_replay.add_argument("service", help="服务 id 或名称子串")
    p_replay.set_defaults(func=_cmd_replay)

    p_llm_trace = sub.add_parser(
        "llm-trace", help="LLM 调用追踪：on/off 开关；无参数则查看记录（已脱敏）"
    )
    p_llm_trace.add_argument("mode", nargs="?", choices=["on", "off"], default=None)
    p_llm_trace.add_argument("--date", default=None, help="查看某日记录，格式 YYYY-MM-DD")
    p_llm_trace.add_argument("--limit", type=int, default=20, help="最多显示条数（默认 20）")
    p_llm_trace.add_argument("--json", action="store_true", help="额外打印原始 JSON 行")
    p_llm_trace.set_defaults(func=_cmd_llm_trace)

    # serve 子命令（可选，需安装 web 依赖）
    serve = sub.add_parser("serve", help="启动 Web UI（需 pip install -e '.[web]'）")
    serve.add_argument("--host", default="127.0.0.1", help="绑定地址（默认 127.0.0.1）")
    serve.add_argument("--port", type=int, default=5000, help="端口号（默认 5000）")
    serve.set_defaults(func=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    cfg = Config.from_env()
    if not getattr(args, "func", None):
        return _cmd_tui(cfg)  # 裸命令启动 TUI 仪表盘（AGENTS.md §3，首启向导在 TUI 内）
    if not cfg.db_path.exists() and args.func not in (
        _cmd_tui,
        _cmd_serve,
        _cmd_llm_trace,
        _cmd_skill,
    ):
        # 首启提示（AGENTS.md §10.1 P0-1）：connect 会静默建库，必须在碰 db 前判断
        _first_run_hint(cfg)
    try:
        return args.func(args, cfg)
    except sqlite3.Error as exc:
        print(f"数据库错误: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"文件错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
