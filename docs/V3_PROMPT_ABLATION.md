# 商户归一 prompt 消融与双端点实测

2026-12-03 在同一份 58 条合成商户描述上运行 DeepSeek v1–v5，并用相同的 v5 运行 Kimi。每个组合对每条样本请求一次，348 个预测全部返回可用的规范名。17 个规范名和 8 个消费类别由代理拟标，尚待人工复核。下表衡量与这份参考集的一致性。[数据集](../finetune/golden/merchants.json) · [六份原始 JSON 报告](../finetune/results/v4/)

| 模型 | Prompt | 规范名完全一致 | 商户对 Pairwise F1 | ARI | 类别 micro F1 | 输入 / 输出 tokens | 估算费用（元） |
|---|---|---:|---:|---:|---:|---:|---:|
| deepseek-flash | v1 | 48.28% | 0.5741 | 0.5624 | 0.0345 | 5684 / 9669 | 0.088720 |
| deepseek-flash | v2 | 67.24% | 0.7273 | 0.7177 | 0.7241 | 8700 / 4191 | 0.050928 |
| deepseek-flash | v3 | 79.31% | 0.8759 | 0.8706 | 0.7931 | 12934 / 4730 | 0.063708 |
| deepseek-flash | v4 | 56.90% | 0.6724 | 0.6618 | 0.7759 | 9570 / 8471 | 0.086908 |
| deepseek-flash | v5 | 32.76% | 0.2889 | 0.2792 | 0.9483 | 12702 / 4954 | 0.065036 |
| kimi-for-coding-highspeed | v5 | 37.93% | 0.4124 | 0.4009 | 0.8793 | 11930 / 9768 | 未计价 |

DeepSeek v3 对 46/58 条描述给出了参考规范名，同商户聚类得分也最高。v5 对 55/58 条给出了参考类别，但常把套餐写入规范名。例如参考集将 ChatGPT Plus 和 OpenAI API 都归入 `OpenAI`，v5 将两者分开。是否应在规范名内保留套餐，是人工复核时需要明确的标注口径；产品拆分另有台账业务键。线上默认继续使用 v5。

费用按项目价表和端点返回的用量计算，DeepSeek 五轮合计 0.355300 元。Kimi 已返回用量，项目未配置该模型单价。以上费用仅覆盖表中请求，服务商账单为最终依据。历史报告使用缓存标签，与本表采用不同样本及标注口径。[历史对比](V3_API_COMPARISON.md)

## 复现

```bash
.venv/bin/python finetune/ablation.py --dataset finetune/golden/merchants.json \
  --base-url "$EVAL_BASE_URL" --api-key "$EVAL_API_KEY" --model "$EVAL_MODEL" --out-dir /tmp/subhunter-ablation
```

样本文件 SHA-256 为 `259bad5c25f703d0c979e47df24756eaf92fea2f0a5dac2f0d17c76db29d4548`。每份 JSON 含相同指纹、prompt 版本、样本数、失败数与 token 用量。第三端点仍待 GLM 或 Qwen 的可用配置。
