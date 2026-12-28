# V3 实施计划：API 质量优化 + Web UI

> 2026-10-29 状态复核：本文保留 V3 的设计意图，但验收项按仓库**实际产物**标注。
> 未运行的评测、未产出的报告脚本一律标为「未交付」，不得预勾 ✅。

## 目标

V3 三个方向：

1. **多端点 API 质量对比**：评测不同 LLM 提供商（DeepSeek/GLM/Kimi）的归一准确率与成本
2. **Prompt 工程实验框架**：few-shot / CoT 等技术的消融实验，找到最优 prompt 版本
3. **Web UI + 成本监控看板**：Flask 界面，展示挽回金额 vs LLM 成本 ROI

## 一、多端点 API 质量对比

### 1.1 已交付

- `finetune/eval.py`：读 `export_dataset.py` 产出的 JSONL，评 canonical 完全一致率、
  category 准确率与每类 P/R/F1；请求失败按漏报计入，避免 recall 虚高。
- 同一命令通过 `--base-url` / `--model` 切换端点：

```bash
uv run python finetune/eval.py --dataset dataset.jsonl \
  --base-url https://api.deepseek.com/v1 --api-key "$KEY" --model deepseek-flash
```

- 外发前逐条执行 `safety_fields()`；含禁止字段的样本拒绝发送（红线 §1.3）。

### 1.2 未交付（计划项）

- `finetune/eval.py` 的成本估算（token 计数 / 单价 / 单次归一成本）尚未实现。
- `finetune/compare.py` 不存在；多份报告 → 对比表格需手工整理。
- `docs/V3_API_COMPARISON.md` 尚未生成：仓库没有真实多端点评测结果。

### 1.3 完成条件

1. 至少 3 个端点在**同一数据集**上跑出报告；
2. 报告含 P/R/F1 与成本列，并记录推荐端点与理由；
3. 评测输入/标签通过 `safety_fields()` 校验。

## 二、Prompt 工程实验框架

### 2.1 已交付

- `llm/prompts.py`：归一 prompt **多版本注册表** `NORMALIZE_PROMPTS`
  - `v1` 零样本对照（不给类别枚举）
  - `v2` 当前线上口径（默认，`PROMPT_VERSION = "v2"`）
  - `v3` few-shot（system 内带 2 个示例）
  - `v4` 先输出 `reasoning` 再给结论
  线上归一与数据集导出共用 `normalize_messages()`，换版本只改一处。
- `finetune/eval.py --prompt-version {v1,v2,v3,v4}`：换版本重建 system prompt 后评测；
  `--json-out` 输出机器可读报告（含 token 用量与成本）。
- `finetune/compare.py`：多份报告 → 对齐对比表 + 推荐（F1 打平取成本最低，未计价不参与排序）。
- `finetune/ablation.py`：同一数据集跑遍所有版本 → 自动对比 + 推荐。

### 2.2 未交付（计划项）

- `docs/V3_PROMPT_ABLATION.md` 尚未生成：需要真实 API Key 才有实测数字，
  本机无凭据，**不得编造**。工具链已就绪，配好 Key 后一条命令产出。
- 因此默认 `PROMPT_VERSION` 仍是 `v2`：没有实测数据就不换默认。

### 2.3 完成条件

1. 至少 3 个 prompt 版本可被同一评测命令选择；
2. 消融报告给出各版本 P/R/F1 与成本；
3. 最优版本成为默认 `PROMPT_VERSION`，并有 contract 测试锁定。

## 三、Web UI

### 3.1 实际形态

- 后端：Flask 可选依赖 `pip install -e ".[web]"` / `uv sync --extra web`。
- 前端：Jinja2 + 纯内联 CSS/JS，**无 CDN、无构建链**；断网仍可搜索、展开指引、导入、决策。
- 图表：`web.py::_render_trend_svg()` 生成近 6 个自然月净支出 SVG。

### 3.2 实际路由

| 路由 | 方法 | 作用 |
|---|---|---|
| `/` | GET | 仪表盘：KPI、趋势、续费警示、风险卡片、待办决定、活跃台账 |
| `/cards/events` | GET | 风险卡片流片段 |
| `/cards/event/<id>/guide?action=cancel\|downgrade` | GET | 知识库退订/降级指引 |
| `/api/decisions` | POST | 记录决定；`executed=false` 为「计划去办」，`true` 为「确认已办」 |
| `/api/decisions/<id>/execute` | POST | 待办决定落地（cancel 迁移 `cancelled`） |
| `/api/decisions/<id>/drop` | POST | 放弃计划，不改服务状态 |
| `/api/import` | POST | 上传账单；服务端生成临时名、20 MiB 上限、异常必清理 |
| `/search/knowledge` | GET | 本地知识搜索（别名/中文问句，平台文件与章节意图排序） |
| `/api/theme` | POST | 主题切换占位（实际存 localStorage） |

### 3.3 语义约束

- 打开指引或点「计划去办」只创建 `open` 决定，不改服务状态、不计入挽回金额；
- 只有「确认已办」写 `executed_at`，cancel 才触发 `cancelled` 迁移与 KPI 更新；
- downgrade 指引与决定都使用 `downgrade` action，不串成 cancel；
- 待办决定在仪表盘独立展示，可「确认已办」或「放弃计划」。

### 3.4 未交付（计划项）

- （无）Web 计划项已全部交付：详情页、审计触发页（含 SSE 进度流）、
  事件列表、设置页、ROI 看板、知识库搜索均可用。

### 3.5 成本看板（已交付）

- `subhunter cost [--month YYYY-MM]`：token 用量、已计价成本、挽回金额、ROI 倍数；
- Web 仪表盘顶栏 ROI 卡片：调用数 / LLM 成本 / 挽回金额 / ROI 倍数（与 CLI 同源 `report.monthly_stats()`）；
- 单价表（`llm/costs.py`）按提供方与模型精确匹配 DeepSeek/智谱官方 CNY 快照（2026-10-31 核验）；
  `subhunter cost --refresh-prices` 可主动刷新，过期标为估算；未知价仍记 `NULL`，不计算 ROI。
  见 [PRICING.md](PRICING.md)；特殊协议价可用 `SUBHUNTER_LLM_PRICE_INPUT/OUTPUT` 覆盖。
- 金额全程 int（微元，1 元 = 1_000_000 微元），ROI 用微元直接除，不先截断成分（避免放大倍数）。

> V4 的合成集实测、轨迹评测及待完成的第三端点、人工复核统一记入 [V4_PLAN.md](V4_PLAN.md)。

## 四、时间安排（历史计划，未按周验收）

| 周 | 任务 | 实际 |
|---|---|---|
| W5.1-2 | API 对比增强（成本/compare） | 仅 eval.py P/R/F1；成本与 compare 未做 |
| W5.3-4 | Prompt 工程实验 | 未做（仅单一 prompt 版本） |
| W5.5 | Web UI 基础框架 | 已交付（Flask + 模板） |
| W6.1-2 | 核心功能（列表/详情/审计/决定） | 仪表盘/卡片/决定已交付；详情与审计触发未做 |
| W6.3 | 可视化 + ROI 看板 | 6 月趋势 SVG 已交付；ROI 未做 |
| W6.4 | 知识库搜索 | 已交付（本地 FTS5 + 别名/中文问句/章节意图排序） |
| W6.5 | 文档 + 验收 | 本文按真实状态复核；评测报告未产出 |

## 五、验收标准：实际状态

### 1. API 质量对比

- ✅ 评测框架支持任意 OpenAI 兼容端点（`finetune/eval.py`）
- ✅ 多端点实测报告（2026-11-05：`docs/V3_API_COMPARISON.md`，DeepSeek 80% / Kimi coding 76%，
  100 样本；口径限制：缓存真值由 DeepSeek 产生，对其有利，非人工标注 P/R）
- ✅ 成本估算基础设施（`llm/costs.py` 单价表 + int 微元估算；`llm_calls` 表记账）
- ✅ `eval.py` 输出成本列（`--json-out` 含 token 用量与成本）
- ✅ `finetune/compare.py`：多份报告 → 对比表 + 推荐

### 2. Prompt 工程实验

- 五版归一 prompt 共用版本注册表。线上默认 v5。
- ✅ `--prompt-version` 与 `finetune/ablation.py`（同数据集跑遍所有版本 + 自动对比）
- 真实端点消融已完成。58 条合成描述逐条运行 DeepSeek v1–v5，另在 Kimi 运行 v5。[实测与原始 JSON](V3_PROMPT_ABLATION.md)
      **未实测出更优版本前不改默认 `PROMPT_VERSION`。**

### 3. Web UI

- ✅ `subhunter serve` 启动，仪表盘展示台账 + 风险卡片 + 续费警示
- ✅ 近 6 月消费趋势 SVG（主题色变量）
- ✅ 知识库搜索可用，且不依赖 CDN
- ✅ 决策区分「计划去办」与「确认已办」；待办决定可落地/放弃
- ✅ 上传文件名安全化、20 MiB 上限、异常路径清理
- ✅ 服务详情页（`/service/<id>`：价格历史 SVG + 交易明细 + 事件 + 决定 + 退订指引）
- ✅ 审计触发页（`/audit` + `POST /api/audit`；SSE 流式进度 `/api/audit/stream`
  实时推送归一/台账/落库阶段文案）
- ✅ ROI 卡片与成本看板（仪表盘顶栏，与 `subhunter cost` 同源）
- ✅ `/events` 全部事件列表（severity 过滤；孤儿事件标「无台账服务」）
- ✅ `/settings` 本机配置页（回环地址限定；原子保存 LLM 配置文件，API Key 不回显）

### 4. 成本监控

- ✅ `report.monthly_stats()`（挽回金额 / LLM 成本 / ROI 倍数）
- ✅ `subhunter cost [--month]` CLI
- ✅ Web UI ROI 展示来自本地历史成本的估算；来源、核验日期、未计价调用数可查。
  历史成本不因新价自动改写；无真实账单与 API 使用证据，不能把示例倍数称为实测。
- ✅ 多端点成本对比（2026-11-05：DeepSeek ¥0.1287/100 样本；Kimi 单价表无该模型，未计价；
  真实累计 ¥0.8724/609 次。见 `docs/V3_API_COMPARISON.md`）

## 六、课程要求映射

| 课程要求 | V3 落点 |
|---|---|
| 大模型核心 | 多端点评测框架（`finetune/eval.py`）；2 端点实测完成（见 `docs/V3_API_COMPARISON.md`），第三端点待补 |
| 知识库 | Web FTS5 搜索 + 退订后自动指引 |
| 记忆库 | `merchant_cache` 作为评测数据源（`export-dataset`） |
| 微调 | 采用 prompt 工程实验，已交付五版真实消融报告。见 [V3_PROMPT_ABLATION.md](V3_PROMPT_ABLATION.md) |
| 工具调用 | **模型自主工具调用已实现并真实验证**：`llm/agent.py`（参照 pi-mono agent-loop）+ `agent_tools.py` 13 工具；CLI `subhunter agent` + Web `/agent`；真实库完成决定闭环（decisions 0→2）。程序编排层（importers/知识工具/MCP 客户端）不变 |
| 任务分解 | `auditor/session.py` 的固定审计阶段 + Agent 循环的模型自主多步工具调用 |
| 编排 | Web 决策/待办状态与 `auditor/session.py` 共用状态机 |

---

**关键变更说明**：

- 原计划「租卡微调 LoRA」需要 GPU 与数据量，改为 API 对比 + prompt 工程；
- Web UI 为可选组件，Flask 不进入默认依赖，不影响 TUI/CLI；
- 本文件只描述真实代码与产物；计划中的脚本/报告不得写成已完成。
