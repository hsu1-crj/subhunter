"""多端点 / 多 prompt 评测结果并排对比（AGENTS.md §10 V3）。

`eval.py` 把每次评测的指标写到 JSON（`--json-out`），本脚本把多份报告拼成
一张对比表：canonical 一致率、类别 P/R/F1、成本、推荐结论。

    python finetune/compare.py a.json b.json c.json

单位约定：成本来自评测时端点回报的 usage × 本地单价表；
单价未知的那份报告成本列显示「未计价」，不参与推荐排序。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def load_reports(paths: list[str]) -> list[dict]:
    """读评测报告；坏文件给可操作报错（不静默跳过，否则对比表会少行）。"""
    reports: list[dict] = []
    for raw in paths:
        path = Path(raw)
        if not path.exists():
            raise SystemExit(f"报告不存在：{path}")
        try:
            reports.append(json.loads(path.read_text(encoding="utf-8")))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"报告不是合法 JSON：{path}（{exc}）") from exc
    return reports


def _fmt_pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.1%}"


def _fmt_cost(report: dict) -> str:
    if report.get("cost_micros") is None:
        return "未计价"
    return f"{report['cost_yuan']}"


def render_table(reports: list[dict]) -> str:
    """多份报告 → 对齐的纯文本表 + 推荐结论。"""
    header = (
        f"{'端点/模型':<28} {'prompt':<7} {'样本':>5} {'canonical':>10} "
        f"{'类别 P':>7} {'类别 R':>7} {'类别 F1':>8} {'失败':>5} {'成本(元)':>10}"
    )
    lines = [header, "-" * len(header)]
    for r in reports:
        micro = r.get("micro") or {}
        label = f"{r.get('model', '?')}"
        lines.append(
            f"{label:<28} {r.get('prompt_version', '?'):<7} {r.get('samples', 0):>5} "
            f"{_fmt_pct(r.get('canonical_accuracy')):>10} "
            f"{micro.get('precision', 0):>7.2f} {micro.get('recall', 0):>7.2f} "
            f"{micro.get('f1', 0):>8.2f} {r.get('request_failures', 0):>5} "
            f"{_fmt_cost(r):>10}"
        )
    return "\n".join(lines)


def recommend(reports: list[dict]) -> str:
    """推荐结论：先按类别 F1 取最高档（0.01 内视为打平），同档里取成本最低。

    未计价的报告不参与推荐——成本不可信时不给「更划算」的结论。
    """
    priced = [r for r in reports if r.get("cost_micros") is not None]
    if not priced:
        return "推荐：无法给出——所有报告成本都未计价（设 SUBHUNTER_LLM_PRICE_* 后重跑）。"
    best_f1 = max((r.get("micro") or {}).get("f1", 0.0) for r in priced)
    tied = [r for r in priced if best_f1 - (r.get("micro") or {}).get("f1", 0.0) < 0.01]
    winner = min(tied, key=lambda r: r["cost_micros"])
    head = (
        f"推荐：{winner.get('model')} / prompt {winner.get('prompt_version')}"
        f"——类别 F1 {best_f1:.2f}"
    )
    if len(tied) > 1:
        names = "、".join(r.get("prompt_version", "?") for r in tied)
        return f"{head}（{names} 在 0.01 内打平，取成本最低），成本 {winner.get('cost_yuan')} 元。"
    return f"{head}（最高），成本 {winner.get('cost_yuan')} 元。"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="多端点 / 多 prompt 评测对比")
    parser.add_argument("reports", nargs="+", help="eval.py --json-out 产出的报告文件")
    args = parser.parse_args(argv)

    reports = load_reports(args.reports)
    if not reports:
        print("没有可对比的报告。", file=sys.stderr)
        return 1
    print(render_table(reports))
    print()
    print(recommend(reports))
    return 0


if __name__ == "__main__":
    sys.exit(main())
