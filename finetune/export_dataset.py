"""导出微调样本（租卡机上运行）。

实现只在 `subhunter.dataset` 里，本脚本只是给训练机用的薄入口：

    python finetune/export_dataset.py --db ~/.local/share/subhunter/subhunter.db \
        --out finetune/dataset.jsonl

导出物含用户商户串（已过 mask.llm_scrub），**永远不要提交到仓库**。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from subhunter import db  # noqa: E402
from subhunter.dataset import (  # noqa: E402
    UnsafeOutputPathError,
    UnsafeSampleError,
    ensure_output_path,
    export_records,
    write_jsonl,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从 merchant_cache 导出 SFT JSONL")
    parser.add_argument("--db", required=True, help="subhunter 数据库路径")
    parser.add_argument("--out", default="dataset.jsonl", help="输出 JSONL 路径")
    parser.add_argument("--min-hits", type=int, default=0, help="只用命中次数 ≥ N 的缓存条目")
    args = parser.parse_args(argv)

    db_path = Path(args.db).expanduser()
    try:
        out = ensure_output_path(Path(args.out).expanduser(), db_path)
    except UnsafeOutputPathError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    conn = db.connect(db_path)
    try:
        records, stats = export_records(conn, min_hits=args.min_hits)
    finally:
        conn.close()
    try:
        write_jsonl(out, records)
    except UnsafeSampleError as exc:
        print(f"错误: {exc}；请清理 merchant_cache 后重试。", file=sys.stderr)
        return 1
    print(f"已导出 {stats.samples} 条样本 → {out}（跳过 {stats.skipped_empty} 条）")
    if stats.skipped_unsafe:
        print(f"安全边界：跳过 {stats.skipped_unsafe} 条含禁止字段的缓存条目。", file=sys.stderr)
    if stats.categories:
        dist = "，".join(f"{k}={v}" for k, v in sorted(stats.categories.items()))
        print(f"类别分布：{dist}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
