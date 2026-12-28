"""Prompt 消融实验：同一数据集 + 同一端点，跑遍所有 prompt 版本并对比。

    python finetune/ablation.py --dataset dataset.jsonl \
        --base-url https://api.deepseek.com/v1 --api-key sk-... --model deepseek-flash

每个版本写一份 JSON 报告（`--out-dir`，默认 ./ablation），最后用
`finetune/compare.py` 同样的表格给出推荐。**不写死「哪个版本更好」**：
结论只来自本次实测，报告里的数字就是全部依据（docs/V3_PLAN.md §2.3）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import compare  # noqa: E402
import eval as eval_mod  # noqa: E402

from subhunter.llm import prompts  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="归一 prompt 消融实验")
    parser.add_argument("--dataset", required=True, help="export_dataset.py 产出的 JSONL")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--api-key", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--limit", type=int, default=0, help="只评前 N 条（0=全部）")
    parser.add_argument(
        "--versions",
        default=",".join(sorted(prompts.NORMALIZE_PROMPTS)),
        help="逗号分隔的 prompt 版本（默认全部）",
    )
    parser.add_argument("--out-dir", default="ablation", help="JSON 报告输出目录")
    args = parser.parse_args(argv)

    versions = [v.strip() for v in args.versions.split(",") if v.strip()]
    unknown = [v for v in versions if v not in prompts.NORMALIZE_PROMPTS]
    if unknown:
        options = "、".join(sorted(prompts.NORMALIZE_PROMPTS))
        print(f"未知 prompt 版本：{'、'.join(unknown)}（可选：{options}）", file=sys.stderr)
        return 1
    if not Path(args.dataset).exists():
        print(f"数据集不存在：{args.dataset}", file=sys.stderr)
        return 1

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    reports: list[dict] = []
    for version in versions:
        out = out_dir / f"{args.model}-{version}.json".replace("/", "_")
        print(f"\n===== prompt {version} =====", flush=True)
        code = eval_mod.main(
            [
                "--dataset",
                args.dataset,
                "--base-url",
                args.base_url,
                "--api-key",
                args.api_key,
                "--model",
                args.model,
                "--prompt-version",
                version,
                "--json-out",
                str(out),
                *(["--limit", str(args.limit)] if args.limit else []),
            ]
        )
        if code != 0:
            print(f"prompt {version} 评测失败（exit {code}），跳过对比。", file=sys.stderr)
            continue
        reports.extend(compare.load_reports([str(out)]))

    if len(reports) < 2:
        print("可对比的报告不足 2 份，无法给出消融结论。", file=sys.stderr)
        return 1

    print("\n===== 消融对比 =====")
    print(compare.render_table(reports))
    print()
    print(compare.recommend(reports))
    print(f"\n报告目录：{out_dir}（换默认版本前请先把这里的数字记进 docs/V3_PROMPT_ABLATION.md）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
