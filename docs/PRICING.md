# LLM 单价快照与成本估算

本地成本记录是**估算**，不是供应商账单。默认完全离线；无单价的调用将 `cost_micros` 存为 SQLite `NULL`，不能当成免费。`subhunter cost [--month YYYY-MM]` 展示已计价成本、未计价调用数、估算 ROI 与单价来源；有未计价调用时不输出 ROI 倍数。历史调用记录保留记录时估算值，更新单价不会追溯重算。

## 来源、日期与计价口径

内置快照标记日期：**2026-10-31**。此日期是项目快照标记，不能证明供应商该日确实发布或维持这些价格；使用前请核对下面的官方页面。官方价目表均按 **人民币元 / 百万 tokens** 标注；代码以整数**微元**（1 元 = 1,000,000 微元）计算，既不使用浮点金额，也不兑换美元。来源：

| 提供方 / 识别端点 | 官方来源 | 当前内置模型及输入 / 输出价格（元 / 百万 tokens） | 采用口径 |
| --- | --- | --- | --- |
| DeepSeek：`https://api.deepseek.com` 或 `/v1` | [官方模型与价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing.md) | `deepseek-flash` 2 / 8；`deepseek-v4-pro` 9 / 27；旧名 `deepseek-v4-flash`、`deepseek-v4-flash-vision-exp` 2 / 8 | 北京时间**高峰时段、输入缓存未命中**价格；官方说明旧名路由到 Flash 并按 Flash 收费。非高峰及缓存命中会更便宜。 |
| 智谱 GLM：`https://open.bigmodel.cn/api/paas/v4` | [官方 API 定价](https://docs.bigmodel.cn/cn/guide/start/pricing.md)，[官方请求端点](https://docs.bigmodel.cn/cn/guide/start/quick-start.md) | `glm-5.3` 8 / 28；`glm-5.3-flash` 0.8 / 2.8；`glm-5.3-flashx` 2 / 7；`glm-5.2` 8 / 28；`glm-4.7-flashx` 0.5 / 3；`glm-4-plus` 5 / 5；`glm-4-air-250414` 0.5 / 0.5；`glm-4-long` 1 / 1；`glm-z1-air` 0.5 / 0.5 | 标准文本 API 的普通输入和输出，不折算缓存命中。 |

`glm-4.7`、`glm-5.1`、`glm-5-turbo`、`glm-5` 等按输入或输出长度分档：当前记录的总 tokens 不足以准确选择档位，所以保持未知。GLM 标价“限时免费”的型号也可能变价，因此不将它们永久记录为 0。DeepSeek 的网页搜索 / 抓取费用、GLM 的搜索 / 存储 / 多模态附加费用均未包含；折扣、节假日、充值余额和账单取整也未包含。价格属于调用时的**估算**。同名模型在代理、自建端点或另一提供方不继承上述单价。

快照超过 **90 天** 标为“已过期”，但离线状态仍保留估算值并显示来源日期。联网更新只在用户显式运行 `subhunter cost --refresh-prices` 时发生：程序从上述两个**官方 HTTPS Markdown** URL 抓取，并严格验证已跟踪模型、表格形态、数字和完整性后原子写入本地 `~/.local/share/subhunter/prices.json`。未通过验证时不写入新快照。绝不抓取动态 HTML 页面，不定时后台联网，也不将交易或 token 用量送到价格站点。更新后仍需对照官方账单确认价格与用量。可使用 `SUBHUNTER_LLM_PRICE_INPUT` 和 `SUBHUNTER_LLM_PRICE_OUTPUT` 两个环境变量，以十进制人民币元 / 百万 tokens 手动覆盖本次端点单价；必须两项同时存在且非负、可精确换算整数微元。该覆盖适用于自建或代理端点，CLI 标记“环境变量手动单价”。

## 数据源与 MCP 方案评估

| 方案 | 可核查来源 | 本项目决策 |
| --- | --- | --- |
| 官方 CNY Markdown 快照 | 上述 DeepSeek / GLM 官方文档 | 采用：金额口径明确，可在离线时读取，用户可选择刷新；Markdown 表格变化会被校验拒绝。 |
| LiteLLM 社区模型价格表 | [官方项目文档](https://docs.litellm.ai/docs/proxy/model_cost_map)、[源 JSON](https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json) | 不作为人民币权威来源；其 USD / token 定价需要汇率与提供方键映射，不能直接当本地 CNY 账单。 |
| 第三方 MCP 价格服务器 | [TokenCost MCP README](https://github.com/ankit-aglawe/tokencost-mcp-server)、[ComparEdge MCP README](https://github.com/comparedge/llm-cost-mcp) | 不引入：两个示例都需要 Node.js/npx 运行时；上游价格不是本项目官方人民币账单，模型/提供方口径需再次核对。ComparEdge 文档说明服务器定期抓取其公共 USD 价格 feed；这增加独立的更新和网络依赖，但不能代替官方 CNY 快照。 |

[阿里云百炼 / Qwen 定价](https://help.aliyun.com/zh/model-studio/user-guide/billing-for-model-studio)和[Moonshot / Kimi 定价](https://platform.moonshot.cn/docs/pricing)需逐一验证模型名、计费档位、人民币单位及可机读来源；目前没有加入价格表，配置这些模型仍为 `NULL`。没有为价格刷新引入 MCP 运行时依赖。
