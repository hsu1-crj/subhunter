# V3 多端点 API 对比（2026-11-05 实测）

对应 V3_PLAN §一「完成条件」1/3：真实多端点评测报告。产出链路：
`subhunter export-dataset` → `finetune/eval.py --json-out` → `finetune/compare.py`。

## 数据集与口径

- 样本：`subhunter export-dataset --out dataset.jsonl` 从真实库 `merchant_cache` 导出 366 条，`--limit 100` 取前 100 条评两端点。
- 真值口径限制（**必读**）：缓存里的 (canonical, category) 是 DeepSeek 历史归一的落库结果，因此本文数字是「与 DeepSeek 历史标签的一致率」，**对 DeepSeek 有利**；没有人工标注集，不能据此声称 DeepSeek 归一更准。
- prompt 版本 v5（线上默认）；canonical 完全一致算正例；请求失败按漏报计（本次 0 失败）。
- 隐私：样本 raw 已过 `mask.llm_scrub`，导出前逐条过 `safety_fields()` 校验。

## 归一评测（100 样本，`finetune/eval.py`）

| 端点 / 模型 | canonical 一致率 | 类别 P | 类别 R | 类别 F1 | 请求失败 | token（入/出） | 成本 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| DeepSeek `deepseek-flash` | 80.0% | 0.96 | 0.96 | 0.96 | 0 | 22263 / 10527 | ¥0.128742 |
| Kimi `kimi-for-coding-highspeed`（api.kimi.com/coding/v1） | 76.0% | 0.91 | 0.91 | 0.91 | 0 | 20926 / 17666 | 未计价（单价表无该模型） |

评测报告 JSON（`--json-out` 产物，仅含指标与 token 数、无商户原文）未入库；用上文命令链可在同一数据集复现。

`finetune/compare.py` 输出「推荐 deepseek-flash」——该推荐在成本维度可信（Kimi 未计价不参与排序），在准确率维度受上述口径限制，只能读作「与既有缓存标签最一致」。

不一致案例集中在命名风格而非事实错误（如交通卡名称是否保留「充值」后缀、或活动前缀放在名称前后等格式差异）；真实台账里这类差异由 merchant_cache 吸收（命中即不调 API），不影响规则判定。

## Agent 工具调用（同一 3 轮脚本，真实库副本）

两端点都原生支持 OpenAI tools 协议（含并行 tool_calls、reasoning_content 回传）：

| 端点 | 工具选择与参数 | 写入结果 | LLM 请求 | token（入/出） | 成本 |
| --- | --- | --- | --- | --- | --- |
| DeepSeek deepseek-flash | 正确（查台账/发现/详情→2×record_interrogation(keep)→查发现/KPI/决定） | decisions 0→2 | 9 | 23424 / 1674 | ¥0.0602 |
| Kimi kimi-for-coding-highspeed | 正确（查发现→2×keep→查发现） | decisions 0→2 | 6 | 10550 / 587 | 未计价 |

延迟：单次工具调用探测 Kimi ≈8.0s、DeepSeek ≈1.2s（单点观测，非基准测试）。

## 成本基线（真实累计，`llm_calls` 表）

- 609 次调用 ¥0.8724：normalize 601 次 ¥0.8166（缓存命中 1055 次后归一边际成本≈0）、appeal 1 次 ¥0.0031、agent 7 次 ¥0.0528。
- 挽回金额 ¥0.00/月、ROI 0x——如实：2 个待确认的 `idle_suspect` 月付会员服务经质询确认仍在正常使用（`keep`），无退订发生。

## 未完成

- 第三端点（GLM/Qwen）；prompt 版本消融（v1–v5）真实运行（工具链 `finetune/ablation.py` 就绪）；人工标注评测集。
- Kimi 单价：可在 `SUBHUNTER_LLM_PRICE_INPUT/OUTPUT` 提供，或等 `llm/costs.py` 收录。
