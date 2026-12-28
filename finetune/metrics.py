"""纯 Python 的商户归一评测指标。

canonical 标签被视为聚类标签。Pairwise F1 衡量样本对是否被放进同一组，ARI
衡量预测分组与真值分组的调整兰德指数。实现不依赖 sklearn，适合离线评测脚本。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from math import comb

METRICS = ("exact", "pairwise_f1", "ari")


def canonical_metrics(
    truth: Sequence[str], predicted: Sequence[str], requested: Sequence[str] = METRICS
) -> dict[str, float | None]:
    """输入与 score 共用已规范化的标签。缺失预测在 exact 计错，聚类只评有效回复。"""
    if not requested or set(requested).difference(METRICS):
        raise ValueError("可选指标为 exact,pairwise_f1,ari")
    if len(truth) != len(predicted):
        raise ValueError("真值与预测长度不同")
    result: dict[str, float | None] = {}
    if "exact" in requested:
        hits = sum(bool(p) and t == p for t, p in zip(truth, predicted, strict=True))
        result["exact"] = hits / len(truth) if truth else 0.0
    if "pairwise_f1" not in requested and "ari" not in requested:
        return result

    # 从列联表直接累计同组样本对，避免枚举 O(n²) 个组合。
    cells = Counter((t, p) for t, p in zip(truth, predicted, strict=True) if p)
    rows: Counter[str] = Counter()
    columns: Counter[str] = Counter()
    common_pairs = 0
    for (t, p), count in cells.items():
        common_pairs += comb(count, 2)
        rows[t] += count
        columns[p] += count
    pairs = comb(rows.total(), 2)
    true_pairs = sum(comb(n, 2) for n in rows.values())
    predicted_pairs = sum(comb(n, 2) for n in columns.values())
    pair_sum = true_pairs + predicted_pairs
    if "pairwise_f1" in requested:
        # 两边都没有正样本对时，F1 无定义。
        result["pairwise_f1"] = 2 * common_pairs / pair_sum if pair_sum else None
    if "ari" in requested:
        # 乘以公共分母，保留整数运算直至最终除法。相同退化划分取 1。
        expected_scaled = 2 * true_pairs * predicted_pairs
        denominator = pair_sum * pairs - expected_scaled
        if not pairs:
            result["ari"] = None
        elif denominator:
            result["ari"] = (2 * common_pairs * pairs - expected_scaled) / denominator
        else:
            result["ari"] = 1.0
    return result
