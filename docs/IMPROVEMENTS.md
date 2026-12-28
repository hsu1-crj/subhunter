# 阶段性改善追踪清单

> 追踪 AGENTS.md §10.1 技术债与体验优化项。状态以仓库现有实现与可运行命令为准；
> 未交付的评测/报告类产物在 V3_PLAN.md 中单独标注为「计划中」，不在此处预勾。

## P0 - 影响可用性

### 1. 首启体验 ✅

**实现**
- `cli.py::_first_run_hint()`：在碰数据库前判断 db 是否存在，向 stderr 打印三步指引
  （导出账单 → `subhunter import` → `subhunter audit`），文案复用 `knowledge/alipay.md`、
  `knowledge/wechat.md` 的「账单导出」章节。
- TUI：空台账按 `i` 进入首启导入向导（`tui/app.py::ImportScreen`），选来源 → 导出指引 →
  路径/密码 → 导入并审计。

**验证**
```bash
SUBHUNTER_DB_PATH=/tmp/new.db uv run subhunter audit
uv run pytest tests/test_cli.py tests/test_tui.py -q
```

### 2. 调试工具 ✅

**实现**
- `subhunter inspect [--cache]`：只读打印 transactions/services/events/decisions 概览；
  `--cache` 展开 `merchant_cache` 命中次数（`cli.py::_cmd_inspect`）。
- `subhunter replay <服务>`：重放单服务的五条规则、周期拟合与已落地 cancel 决定，
  逐条打印触发/未触发原因及证据交易（`cli.py::_cmd_replay`，不写库）。

**验证**
```bash
uv run subhunter inspect
uv run subhunter replay OpenAI
```

### 3. 安全边界运行时验证 ✅

**实现**
- `llm/client.py::_assert_safe_request()` 在每次 `chat_json()` 出网前对所有 message 执行
  `mask.forbidden_fields()`；命中姓名/卡号/手机号等禁止字段即抛
  `UnsafeRequestError`，不重试、不发请求。
- 该检查始终开启（不依赖 debug 环境变量），作为调用方漏脱敏时的最后一道兜底。

**验证**
```bash
uv run pytest tests/test_llm_client.py -q
```

## P1 - 技术债

### 4. E2E 测试覆盖 ✅

**实现**
- `tests/test_e2e.py` 覆盖导入 → 审计 → 事件/报告全链路：price_hike、duplicate_charge、
  renewal_upcoming、post_cancellation_charge、idle_suspect（含质询 → 退订决定闭环）。
- 每条结论断言 `evidence_txn_ids` 可回溯；zh-CN 报告与行动清单共用同一事件源。
- 审计前先按本地商品/脱敏备注证据分为普通消费、固定订阅、按量/混合与未知。
  只有同一固定产品才建立续费日历并检查涨价/闲置；OpenAI 公司名和付款间隔不能证明订阅。
  不同容量/套餐不比较为涨价；重复扣费只提示同日同渠道同固定产品的等额付款，
  不把日期精度的「次日」声称为「24 小时内」，日常重复购物不报警。
- `merchant_profile.profile_merchant(txns)` 返回 `MerchantProfile(kind, category, reason,
  product_key)`，`is_fixed_subscription` 供台账和普通消费分析复用；画像不会发送交易信息。
  有决定引用的旧服务保留身份及退订后扣费追踪，但失去固定产品证据后清空续费日历。
- `normalize_txns(..., on_progress=callback, on_retry=callback)` 按稳定排序的唯一商户
  通知 `(current,total,merchant)`，命中缓存/失败/离线均推进；retry 与成本 usage 回调同时生效。
  `session.run_audit(..., on_item_progress=callback)` 通知
  `{phase: normalize|knowledge|rules, completed, total, item}`，旧 `progress(str)` 仍可用。
  启用知识工具才按原始公共商户精确别名查询，`AuditResult.merchant_knowledge` 保留来源与时间，
  网络正文只作类型解释，不进入规则裁决。默认归一 prompt v5 同时支持普通消费类别。

**验证**
```bash
uv run pytest tests/test_e2e.py -v
```

### 5. LLM 调用可观测性 ✅

**实现**
- `subhunter llm-trace on|off` 写入/删除 `~/.subhunter/trace/enabled` 持久开关；
  无参数查看记录，支持 `--date`、`--limit`、`--json`。
- 记录文件 `~/.subhunter/trace/YYYY-MM-DD.jsonl`：请求/响应/错误文本落盘前经过
  `mask.py`，不记录认证头或 API key；缓存命中不产生 API 调用记录。
- `SUBHUNTER_TRACE_DIR` 可改目录，`SUBHUNTER_LLM_TRACE=1` 可临时开启。

**验证**
```bash
uv run subhunter llm-trace on
uv run subhunter audit
uv run subhunter llm-trace --limit 5
uv run subhunter llm-trace off
uv run pytest tests/test_llm_trace.py -q
```

### 6. 知识库入口 ✅

**实现**
- CLI `subhunter guide <服务>`、`decide … cancel`、质询确认退订后自动展示平台指引。
- TUI 退订决定与质询确认退订后展示知识库章节；`subhunter appeal` 恒带 `[来源: …]` 引用。
- Web 顶栏搜索 `/search/knowledge` 仅查本机 Markdown；支持平台别名和中文自然问句，
  已知平台按专属文件与章节意图排序，未知平台不借用其它平台步骤。
  卡片指引与 CLI/TUI 共用 `skills/unsub_guide`，确认退订后弹出指引浮层。
- 设置可选公共商户搜索、官方网页读取和 MCP Streamable HTTP，只发送白名单公共商户名，
  附来源/获取时间/24 小时缓存及手动刷新。API Key 单独以 600 存储；网页正文不可信，
  不裁决钱或执行退订。详见 `docs/V4_PLAN.md` 与 `subhunter/knowledge_tools.py` 的工具边界。

**验证**
```bash
uv run pytest tests/test_knowledge.py tests/test_skills.py tests/test_web.py -q
```

## P2 - 体验优化

### 7. 报告可视化 ✅

**实现**
- `report.monthly_spend()` 聚合近 N 个自然月净支出；Web 仪表盘
  `_render_trend_svg()` 输出近 6 月 SVG（`var(--accent)` / `var(--border-subtle)`）。
- TUI 按 `p` 打开只读审计报告，末尾附总支出 sparkline。

**验证**
```bash
uv run pytest tests/test_report.py tests/test_web.py -q
```

### 8. 数据导出 ✅

**实现**
- `subhunter export --csv services.csv` 默认导出台账；`transactions.csv` 或
  `--table transactions` 导出流水；`utf-8-sig` BOM，Excel 直接打开。
- 金额同时输出 int 分与元列；目标为源数据库（含软/硬链接与 `-wal`/`-shm`）时拒绝写入。

**验证**
```bash
uv run subhunter export --csv /tmp/services.csv
uv run pytest tests/test_dataset.py tests/test_cli.py -q
```

### 9. LLM 未配置降级 ✅

**实现**
- `subhunter audit` 未配置 LLM 时以「确定性规则 only」模式运行：不交互、不阻断，
  涨价/重复扣费/退订后扣费/闲置线索/续费提醒照常检测；新商户跳过归一，
  内置规则与缓存仍生效，stderr 给出配置指引与未归一商户数。

**验证**
```bash
env -u SUBHUNTER_LLM_API_KEY uv run subhunter audit
uv run pytest tests/test_cli.py -q
```

### 10. LLM 成本与 ROI ✅

**实现**
- `llm/costs.py`：官方价目表单价（DeepSeek / 智谱 GLM，2026-10-30 抓取）+ int 微元估算；
  `SUBHUNTER_LLM_PRICE_INPUT` / `SUBHUNTER_LLM_PRICE_OUTPUT`（元/百万 tokens）可覆盖。
- `client.chat_json(on_usage=…)`：从响应 `usage` 取 token 用量；端点不报用量时不估算（宁缺毋错）。
- `db.llm_calls`（schema v5）：每次调用记 model/purpose/tokens/cost；
  单价未知存 `NULL`（未计价），**不存 0**，否则会被当成免费。
- 归一（`normalize`）、质询（`interrogate`）、申诉（`appeal`）三条链路都接入了记账。
- `report.monthly_stats()`：挽回金额 vs LLM 成本 → ROI 倍数（微元直接相除，不先截断成分）。
- `subhunter cost [--month]` CLI + Web 仪表盘 ROI 卡片（同源）。

**验证**
```bash
uv run subhunter cost --month 2026-10
uv run pytest tests/test_costs.py tests/test_cli.py -q
```
- 实测：40 次归一调用成本 0.0272 元，挽回 155.00 元 → ROI 5698x。
- 未计价调用存在时 CLI 与 Web 都明确标注，且 ROI 不给结论。

### 11. Prompt 版本与评测对比 ✅

**实现**
- `llm/prompts.py` 归一 prompt 注册表：`v1` 零样本 / `v2` 线上默认 / `v3` few-shot /
  `v4` 先 reasoning 后结论；`normalize_messages()` 是线上与数据集导出的唯一构造入口。
- `finetune/eval.py --prompt-version` + `--json-out`（报告含 P/R/F1、token、成本）。
- `finetune/compare.py`：多报告对比表 + 推荐；F1 0.01 内视为打平，同档取成本最低。
- `finetune/ablation.py`：同数据集跑遍所有版本，自动出对比与推荐。

**验证**
```bash
uv run python finetune/eval.py --dataset d.jsonl --base-url … --api-key … \
  --model deepseek-flash --prompt-version v3 --json-out r.json
uv run python finetune/compare.py r1.json r2.json
uv run pytest tests/test_prompt_versions.py -q
```
- 用本地 OpenAI 兼容 stub 端点跑通 4 个版本的完整消融：
  v1（无类别枚举）类别 P/R/F1 = 0.00，v2/v3/v4 = 1.00，推荐 v2；
  四份报告成本各 0.0022 元，打平取最低。
- DeepSeek 五版 prompt 与 Kimi v5 已在同一合成集上实测。[消融报告](V3_PROMPT_ABLATION.md)

### 12. Web 详情页 / 审计触发 / 事件列表 / 设置页 ✅

**实现**
- `/service/<id>`：价格历史 SVG（复用 `_render_trend_svg`，新增横轴 label 参数）
  + 价格 chips + 交易明细 + 审计事件 + 决定记录 + 退订指引。
  流水按 `merchant_canonical` 回溯，证据 txn 明细直接展示（红线 §1.4）。
- `/audit` + `POST /api/audit`：结果以片段注入
  （台账/事件/LLM 归一/缓存命中计数 + 事件清单 + 状态迁移）；
  另有 `POST /api/audit/stream` SSE 流：逐唯一商户及规则服务推送 `item` 计数，
  页面展示阶段加权百分比、完成数/总数、可关闭的当前处理项，重试保留进度；
  仅收到 `done` 后显示 100%，中断明确失败。导入自动复用此流程，同步调用继续可用。
- `/events`：`audit_events` 全量视图（含已关闭/被决定覆盖的事件），
  `?severity=high|warn|info` 过滤；孤儿事件标「无台账服务」。
- `/settings`：命名 LLM 配置、脱敏密钥、启用与连接测试状态；仅本机回环地址可管理，
  写操作须 CSRF。可勾选搜索/官方网页、配置 MCP，并查看有来源和时效的公共商户知识。

**验证**
```bash
uv run subhunter serve
# 浏览器检查 /service/1、/audit、/events、/settings
uv run pytest tests/test_web.py -q
```
- 详情页实测价格曲线正确展示 11→15 元涨价；审计页点按钮跑完确定性管道
  （5 台账 / 7 事件 / 49 未归一商户）；事件页按 severity 过滤生效；
  设置页确认不含 API Key。窄视口（PiP）下配置表改为两行一组，不再挤成竖线。
- 顺带修正：续费警示条状态过滤改为 `!= cancelled`，与 CLI `today` 对齐
  （zombie 仍扣钱，必须保留提醒）；配置指引里的 `deepseek-chat` 更新为当前在售的
  `deepseek-flash`。

### 13. 导入历史、消费分析与收支修正

- 每文件导入保存成功/重复/部分重叠/失败记录，按交易号保留新流水；重导原凭证可修正旧版遗失的收支、商品和商户字段。
- 收入与不计收支排除消费，退款冲减；资金流转类别不被 LLM 覆盖。普通消费展示金额榜、频率榜、类别榜与分类依据。
- 验证：全量 pytest、ruff、105 笔合成端到端演示通过；原始账单本地隔离验证后按凭证修正当前库，保留用户决定；真实账单不进入 fixtures。本地 MCP 实际 HTTP 查询成功，外网网页请求被 DNS 地址检查拦截。
- 新增交易证据逐字段验证仅留本地：实际归一请求体与追踪记录不含这些字段内容；金额回归直接检查页面显示的大整数分与负数退款，避免以源码字符串代替精度验证。

## 完成统计

- **P0**：3/3 完成
- **P1**：3/3 完成
- **P2**：3/3 完成
- **V3**：成本记账与 ROI (#10)、prompt 版本与评测对比 (#11)、
  Web 详情/审计/事件/设置 (#12) 完成

**总计**：12/12 完成。

> 实测报告（2026-11-05）：`docs/V3_API_COMPARISON.md`（多端点归一 + Agent 工具调用双端点闭环）
> 已产出。V4 补齐了[真实消融报告](V3_PROMPT_ABLATION.md)。第三端点与合成标签的人工复核列入 R9。

## 2026-12 架构复核（V4）

> 旧清单 1–13 的完成状态不变；但“12/12 完成”只代表旧项，不代表当前工作区满足 AGENTS.md
> 红线。2026-12-03 复核新增项统一记在 [V4_PLAN.md](V4_PLAN.md)，不与本清单重复追踪。

初次复核发现的三项演示前 P0 已在 Wave 0 修复。

| 项 | 问题 | V4 项 |
|---|---|---|
| 红线回归 | `auditor/analyzer.py` 让 LLM 产出 `impact_yuan`/`savings_potential`（float），并在 `run_audit` 默认路径调用主模型 | R1a |
| 隐私回归 | `normalize_txns` 在过滤 transfer 前把个人转账 `merchant_raw` 送 LLM；`mask.py` 不识别邮箱/短横线手机号 | R2 |
| 演示卫生 | `ruff check .` 26 处报错；根目录散落 `demo.db`/`test_*.db`/`verify.db`/`*.bak` | R0 |

Wave 0 工作树通过 Ruff 检查、格式检查和全量 585 项测试。离线审计在独立空库完成。后续验收见 [V4 计划实施记录](V4_PLAN.md)。

Wave 1、Wave 2、R1b 与 R6 已交付。R9 已有真实消融和轨迹报告；GLM/Qwen 第三端点及独立人工标签仍待完成。R8 与工作目录工具按计划留到答辩后。[验收记录](V4_PLAN.md) · [消融报告](V3_PROMPT_ABLATION.md) · [Agent 轨迹](V4_R9_EVALUATION.md)

## 2026-12 方向调整（V5：个人消费分析与建议 Agent）

经讨论决定将后续重心从“订阅审计”调整为面向全品类账单的**个人消费分析与消费建议 Agent**（保留全部安全红线、V4 底座与 HITL 门禁，微调 Tool / Skill / MCP 并在新场景下补齐评测）。具体方案与波次见 [V5_PLAN.md](V5_PLAN.md)。
