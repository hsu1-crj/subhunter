"""归一质量评测（合成/脱敏 Golden 集，代理拟标，待人工复核）。

支持 `finetune/golden/merchants.json` 与历史 JSONL。评测输出 canonical Exact Match、
Pairwise F1、ARI，以及类别 P/R/F1。真实端点运行只能使用合法专用评测配置，禁止真实账单、
真实 merchant cache 和凭据输出。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from finetune.metrics import canonical_metrics  # noqa: E402
from subhunter.dataset import UnsafeSampleError, safety_fields, sample_record  # noqa: E402
from subhunter.llm import prompts  # noqa: E402
from subhunter.llm.client import LLMResponseError, chat_json  # noqa: E402

_MAX_FAILURES = 20  # 报告里只列这么多错例


def _sample_from_record(record: dict) -> dict | None:
    """接受导出 JSONL 与 R9 merchants.json，两者统一成线上 messages。"""
    if isinstance(record.get("messages"), list):
        messages = record["messages"]
        try:
            truth = json.loads(messages[-1]["content"])
        except (json.JSONDecodeError, KeyError, IndexError, TypeError):
            return None
        if not isinstance(truth, dict) or not all(
            isinstance(m, dict) and isinstance(m.get("content"), str) for m in messages
        ):
            return None
        return {"messages": messages[:-1], "truth": truth}
    raw = record.get("merchant_raw")
    canonical = record.get("canonical")
    category = record.get("category")
    if not all(isinstance(s, str) and s.strip() for s in (raw, canonical, category)):
        return None
    generated = sample_record(raw, canonical, category)
    return {
        "messages": generated["messages"][:-1],
        "truth": {"canonical": canonical, "category": category},
    }


def _records(path: Path) -> tuple[list[dict], int]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        payload = json.loads(text)
        if isinstance(payload, dict):
            payload = payload.get("samples", payload.get("merchants", []))
        return (payload if isinstance(payload, list) else []), 0
    records: list[dict] = []
    bad = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            bad += 1
            continue
        records.append(value)
    return records, bad


def load_samples(path: Path) -> list[dict]:
    """读 JSONL 或 R9 JSON，坏行、不安全样本跳过并计数。"""
    samples: list[dict] = []
    try:
        records, bad = _records(path)
    except (OSError, json.JSONDecodeError, TypeError):
        records, bad = [], 1
    unsafe = 0
    for record in records:
        if not isinstance(record, dict):
            bad += 1
            continue
        try:
            sample = _sample_from_record(record)
        except UnsafeSampleError:
            unsafe += 1
            continue
        if sample is None:
            bad += 1
            continue
        messages = sample["messages"]
        truth = sample["truth"]
        if not messages or safety_fields(messages, truth):
            unsafe += 1
            continue
        samples.append(sample)
    if bad:
        print(f"⚠ 跳过 {bad} 条结构不合法的样本", file=sys.stderr)
    if unsafe:
        print(f"⚠ 拒绝外发 {unsafe} 条含禁止字段的样本（红线 §1.3）", file=sys.stderr)
    return samples


def _norm(value: object) -> str:
    return str(value or "").strip().lower()


def score(
    samples: list[dict], predict, requested: tuple[str, ...] = ("exact", "pairwise_f1", "ari")
) -> dict:
    """跑评测并汇总类别 P/R/F1 与 canonical 聚类指标。"""
    total = len(samples)
    canonical_hits = category_hits = request_failures = 0
    truth_labels: list[str] = []
    predicted_labels: list[str] = []
    labels = sorted(
        {_norm(s["truth"].get("category")) for s in samples if s["truth"].get("category")}
    )
    confusion = {label: {"tp": 0, "fp": 0, "fn": 0} for label in labels}
    failures: list[tuple[str, str, str]] = []
    for index, s in enumerate(samples):
        truth = s["truth"]
        want_cat = _norm(truth.get("category"))
        want = _norm(truth.get("canonical"))
        leaks = safety_fields(s["messages"], truth)
        if leaks:
            raise UnsafeSampleError(leaks, index)
        if want_cat:
            confusion.setdefault(want_cat, {"tp": 0, "fp": 0, "fn": 0})
        truth_labels.append(want)
        try:
            pred = predict(s["messages"])
        except LLMResponseError:
            request_failures += 1
            predicted_labels.append("")
            if want_cat:
                confusion[want_cat]["fn"] += 1
            if len(failures) < _MAX_FAILURES:
                failures.append((str(truth.get("canonical", "")), "<请求失败>", ""))
            continue
        got = _norm(pred.get("canonical"))
        got_cat = _norm(pred.get("category"))
        predicted_labels.append(got)
        if got and got == want:
            canonical_hits += 1
        elif len(failures) < _MAX_FAILURES:
            user_line = next((m["content"] for m in s["messages"] if m.get("role") == "user"), "")
            failures.append(
                (str(truth.get("canonical", "")), str(pred.get("canonical", "")), user_line)
            )
        if got_cat and got_cat == want_cat:
            category_hits += 1
        if want_cat:
            confusion[want_cat]["tp" if got_cat == want_cat else "fn"] += 1
        if got_cat and got_cat != want_cat:
            confusion.setdefault(got_cat, {"tp": 0, "fp": 0, "fn": 0})["fp"] += 1
    per_category: dict[str, dict[str, float]] = {}
    tp_sum = fp_sum = fn_sum = 0
    for label, c in confusion.items():
        tp, fp, fn = c["tp"], c["fp"], c["fn"]
        tp_sum, fp_sum, fn_sum = tp_sum + tp, fp_sum + fp, fn_sum + fn
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        per_category[label] = {"precision": precision, "recall": recall, "f1": f1}
    micro_p = tp_sum / (tp_sum + fp_sum) if tp_sum + fp_sum else 0.0
    micro_r = tp_sum / (tp_sum + fn_sum) if tp_sum + fn_sum else 0.0
    micro_f1 = 2 * micro_p * micro_r / (micro_p + micro_r) if micro_p + micro_r else 0.0
    return {
        "total": total,
        "canonical_accuracy": canonical_hits / total if total else 0.0,
        "category_accuracy": category_hits / total if total else 0.0,
        "request_failures": request_failures,
        "micro": {"precision": micro_p, "recall": micro_r, "f1": micro_f1},
        "per_category": per_category,
        "metrics": canonical_metrics(truth_labels, predicted_labels, requested),
        "cluster_samples": sum(bool(label) for label in predicted_labels),
        "failures": failures,
    }


def render_report(result: dict) -> str:
    lines = [
        f"样本数: {result['total']}",
        f"canonical 完全一致率: {result['canonical_accuracy']:.2%}",
        f"category 准确率: {result['category_accuracy']:.2%}",
    ]
    for name in ("pairwise_f1", "ari"):
        if name in result["metrics"]:
            value = result["metrics"][name]
            shown = "无定义" if value is None else f"{value:.4f}"
            coverage = f"{result['cluster_samples']}/{result['total']}"
            lines.append(f"{name}: {shown}（有效预测 {coverage}）")
    micro = result["micro"]
    lines.append(
        f"类别微平均: precision {micro['precision']:.2f} / recall {micro['recall']:.2f}"
        f" / f1 {micro['f1']:.2f}"
    )
    if result.get("request_failures"):
        lines.append(f"请求失败: {result['request_failures']} 条（已按漏报计入准确率与 recall）")
    if result["per_category"]:
        lines += ["", "类别  precision  recall  f1"]
        for cat, s in sorted(result["per_category"].items()):
            lines.append(f"{cat:<12} {s['precision']:.2f}      {s['recall']:.2f}    {s['f1']:.2f}")
    if result["failures"]:
        lines += ["", f"错例（最多 {_MAX_FAILURES} 条）:"]
        for want, got, ctx in result["failures"]:
            lines.append(f"- 真值 {want} ≠ 预测 {got}｜{ctx}")
    return "\n".join(lines)


def _cost_line(micros: int | None, totals: dict[str, int]) -> str:
    """成本行：只报端点实际返回的 token；单价未知时明说未计价。"""
    from subhunter.llm import costs

    if micros is None:
        return "成本: 未计价（单价或完整用量缺失）"
    return (
        f"成本: 输入 {totals['prompt']} + 输出 {totals['completion']} tokens"
        f" = {costs.format_micros(micros)} 元"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="归一质量评测（合成/脱敏 Golden 集）")
    parser.add_argument(
        "--dataset", required=True, help="JSON merchants.json 或 export_dataset.py JSONL"
    )
    parser.add_argument("--base-url", required=True, help="OpenAI 兼容端点")
    parser.add_argument("--api-key", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--limit", type=int, default=0, help="只评前 N 条（0=全部）")
    parser.add_argument(
        "--metrics", default="exact,pairwise_f1,ari", help="逗号分隔的指标：exact,pairwise_f1,ari"
    )
    parser.add_argument(
        "--prompt-version",
        default=prompts.PROMPT_VERSION,
        choices=sorted(prompts.NORMALIZE_PROMPTS),
        help="归一 prompt 版本（默认 %(default)s）；用于 prompt 消融",
    )
    parser.add_argument("--json-out", default=None, help="写入机器可读 JSON 报告")
    args = parser.parse_args(argv)
    requested = tuple(name.strip() for name in args.metrics.split(",") if name.strip())
    try:
        canonical_metrics([], [], requested)
    except ValueError as exc:
        parser.error(str(exc))

    samples = load_samples(Path(args.dataset))
    if args.limit:
        samples = samples[: args.limit]
    if not samples:
        print("没有可评测样本，请检查数据集路径与格式。", file=sys.stderr)
        return 1

    # 用指定版本重建 system prompt：样本里的 system 是导出时的默认版本
    version = args.prompt_version
    totals = {"prompt": 0, "completion": 0, "calls_with_usage": 0}

    def predict(messages):
        rebuilt = [{"role": "system", "content": prompts.normalize_system(version)}] + [
            m for m in messages if m.get("role") != "system"
        ]

        def on_usage(_model: str, prompt_tokens: int, completion_tokens: int) -> None:
            totals["calls_with_usage"] += 1
            totals["prompt"] += prompt_tokens
            totals["completion"] += completion_tokens

        return chat_json(args.base_url, args.api_key, args.model, rebuilt, on_usage=on_usage)

    result = score(samples, predict, requested)
    from subhunter.llm import costs

    micros = None
    if totals["calls_with_usage"] == len(samples):
        micros = costs.estimate_micros(
            args.model, totals["prompt"], totals["completion"], args.base_url
        )
    print(f"prompt 版本: {version}")
    print(render_report(result))
    print(_cost_line(micros, totals))
    if args.json_out:
        payload = {
            "model": args.model,
            "base_url": args.base_url,
            "prompt_version": version,
            "dataset_sha256": hashlib.sha256(Path(args.dataset).read_bytes()).hexdigest(),
            "cluster_samples": result["cluster_samples"],
            "metrics_requested": list(requested),
            "samples": result["total"],
            "canonical_accuracy": result["canonical_accuracy"],
            "category_accuracy": result["category_accuracy"],
            "metrics": result["metrics"],
            "micro": result["micro"],
            "per_category": result["per_category"],
            "request_failures": result["request_failures"],
            "calls_with_usage": totals["calls_with_usage"],
            "prompt_tokens": totals["prompt"],
            "completion_tokens": totals["completion"],
            "cost_micros": micros,
            "cost_yuan": None if micros is None else costs.format_micros(micros),
        }
        Path(args.json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"报告已写入 {args.json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
