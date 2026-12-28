# V5 计划：个人消费分析与消费建议 Agent（智能记账本）及 V5.1 Harness / UI 深度重构

> - **2026-12-03（V5 初版）**：基于 V4 工程底座（红线收口、HITL 门禁、schema v7、轨迹评测），确立从“订阅审计”转型为**个人消费分析与消费建议 Agent**，完成了 Wave A–D 的基础能力落地（schema v8、`spending_rules.py`、12 个消费工具、4 个独立 Python Skill、`agent-v4`、首页消费卡片与基础 CLI）。
> - **2026-12-14（V5.1 深度审视修订）**：对照现代 Agent Harness 范式（Claude Code / Anthropic Agent Skills / pi-mono / OpenCode）与真实记账用户行为路径，发现初版存在**“Skill 与 Agent 主循环脱节（死代码）”“缺少流式可观测性与工作记忆上下文”“Web UI 仍残留订阅审计壳子且核心下钻/改分类闭环断裂”“MCP 设置页回归报错”**等结构性问题。本文同步修订架构规格，并追加 **Wave E–G** 作为下一阶段实施蓝本。
>
> 本文是增量演进计划：不推倒重写红线底座，不引入重型依赖或前端构建链；所有验收项均以实测命令与报告为准。

---

## 0. 转型动机与新定位

### 0.1 为什么以“个人消费分析与消费建议 Agent”为核心

1. **原始账单的固有信息瓶颈**：支付宝/微信导出的流水缺少统一商品 SKU，像 OpenAI、Apple、美团、阿里云等平台同时包含固定订阅、按量充值与一次性消费，强行靠本地文本判定“是否为固定订阅厂商”维护成本高，容易在精确率与召回率之间陷入两难。
2. **更贴合真实用户需求与 Agent 工程优势**：全品类账单天然适合做**消费结构拆解、环比归因、异常消费预警、预算管理与个性化节流建议**。这能让多步工具调用 Agent、渐进式 Skill 编排、长期记忆（用户分类偏好与预算/目标承诺）以及受控知识库/MCP 发挥比“单点退订指引”大得多的价值。

### 0.2 一句话新定位

**本地优先的 AI-Native 个人记账分析与消费顾问 Agent**：用户手动导入支付宝/微信账单，系统完成脱敏清洗、自动分类与多维确定性统计（收支结构、趋势、预算进度、异动检测），在现代化记账工作台与实时流式 Agent 协作下，由 Agent 按需加载 Skill SOP 并自主编排本地查询、长期记忆、知识库与受控 MCP 工具，回答“钱花哪了”、支持一键下钻改分类，并把可执行建议落成可自动复盘的预算与目标。

### 0.3 继承与不变的红线（AGENTS.md §1）

1. **只读手动导出账单**：永不爬取平台、永不模拟登录、永不请求支付平台接口。
2. **永不执行资金操作，且不做投资/理财建议**：只做消费结构分析、预算规划与节流建议，不推荐股票、基金、理财或借贷产品。
3. **数据最小化与隐私守门不变**：跳过 `transfer` 归一、不向模型暴露 `merchant_counterparty` / `txn_id` / 自由 `memo`；继续执行 `mask.py` + `llm/client.py::_assert_safe_request()` 双重拦截。
4. **LLM 永不算钱，事实全靠本地确定性函数**：所有总额、分类占比、同比/环比增幅、日均花费、预算剩余、异常阈值判定一律由本地纯函数用 **`int` 分**计算，并保留 `evidence_txn_ids` 供本机界面回溯；LLM 只负责归一、多步编排、归因解释与定性建议。
5. **所有写操作须经服务端 HITL 确认门禁**：未确认不落库；确认卡由服务端权威参数驱动，客户端不可伪造参数。
6. **不引入重型依赖**：继续保持 SQLite 单文件 + FTS5 trigram + 自研 `llm/agent.py` 循环 + 零前端构建（Flask + Jinja2 + 原生 CSS/JS + 纯 SVG）。

### 0.4 既有资产处置策略

| 模块 | 处置策略 | 说明 |
|---|---|---|
| `importers/`、`mask.py`、`db.py`、`llm/client.py`、`llm/costs.py`、`llm/trace.py`、`agent_query.py`、`knowledge.py` | **完整保留并作为核心底座** | 账单解析、幂等去重、脱敏、成本追踪、FTS5 trigram 全部复用 |
| `llm/agent.py`、`agent_tools.py`、`skills/`、`spending.py`、`spending_rules.py`、`llm/normalize.py`、`knowledge_tools.py`、`web.py` + `templates/` | **V5.1 深度升级主战场** | 对齐现代 Agent Harness 范式与 AI-Native 记账工作台（详见 §2–§6） |
| `ledger.py`、`auditor/rules.py`、`auditor/session.py`、`audit.html` | **彻底退居二线（Legacy）** | 仅保留 `profile="legacy_subscription"` 与二级折叠/入口，不再占用顶栏 KPI、全局搜索与导入默认反馈 |

---

## 1. 数据模型与确定性消费分析引擎

### 1.1 Schema v8（增量加表，兼容旧库）

核心记账与记忆表（已落地，V5.1 补齐完整 CRUD 与可选会话持久化）：

1. **`budgets`（月度预算表）**
   - `budget_id`, `scope_type`（`total` | `category`）, `scope_key`, `month`（`''` 默认月模板，`YYYY-MM` 指定月覆盖）, `limit_cents INTEGER NOT NULL`, `updated_at`
   - V5.1 补齐：`delete_budget()` 删除接口，支持用户撤回误设预算。
2. **`category_overrides`（用户分类纠错记忆表）**
   - `override_id`, `match_key`（脱敏后的商户规范名或关键词）, `category TEXT NOT NULL`, `note`, `updated_at`
   - 解析优先级：**`category_overrides` > 内置规则 > `merchant_cache` > LLM**；V5.1 补齐列表查看与删除/撤销接口（`delete_category_override`）。
3. **`spending_goals`（消费调整目标与复盘表）**
   - `goal_id`, `month`, `category`, `title`, `target_cents INTEGER NOT NULL`, `status`（`active` | `achieved` | `missed` | `dropped`）, `created_at`, `reviewed_at`, `note`
4. **`agent_conversations`（V5.1 可选轻量会话持久化，Schema v9 或 JSON 本地存储）**
   - 保存脱敏后的对话消息、当前 `profile` 与最近更新时间（`updated_at`），限制保留最近 20 个会话，解决刷新页面或重启服务即丢历史的问题；`PendingConfirmation` 仍严格绑定进程内一次性 CSRF/ID，重启后旧待确认卡自动失效，不破坏 HITL 安全边界。

### 1.2 确定性消费分析规则（`spending.py` + `spending_rules.py`）

全部纯函数、`int` 分、返回 `evidence_txn_ids`：

| 规则 / 分析项 | 确定性判定逻辑 | 输出事实 |
|---|---|---|
| **全量分类结构** (`summarize_all_spending`) | 全量非转账净消费按月/区间汇总（退款冲减金额不计笔数） | 总净支出、总消费、总退款、日均、10 类占比（bps）、客单价、Top 商户与频次榜 |
| **周期对比** (`compare_periods`) | 对比两个月份/区间的总额与分类净支出 | 各分类增减分值、变化基点、标记显著上涨项（涨幅 ≥30% 且 ≥¥100） |
| **预算进度** (`evaluate_budgets`) | 对比 `budgets` 与当月实际净支出及已过天数比例 | 已用/剩余金额、使用率、剩余日均可用额度、`ok` / `pace_warning` / `over_budget` |
| **消费异常检测** (`detect_spending_anomalies`) | 1) 单笔大额离群（≥同类历史中位数 3 倍且 ≥¥200）；2) 高频小额/拿铁因子（同商户月频 ≥8 且净额 ≥¥150）；3) 24h 疑似重复扣款（72h 同额退款豁免） | `kind`、`severity`、`merchant`、`category`、`amount_cents`、`detail`、`evidence_txn_ids` |
| **目标自动复盘** (`evaluate_goals`) | 核对 `spending_goals` 对应月份/分类的实际净支出 | 实际 vs 目标、差额、自动核算状态 |

> **口径统一要求（V5.1）**：Web 首页不再同时混用旧 `summarize_spending()`（剔除 `product_key`）与新 `summarize_all_spending()`，避免同一页面出现两套互相打架的“本月支出/待分类笔数”数字。

---

## 2. Agent Harness 架构升级（Tool + Context Engineering + 流式事件 + HITL）

> 对标主流 Agent Harness（pi-mono / Claude Code / Anthropic Agent Skills / OpenCode），在保持零第三方框架的前提下，把现有“同步工具调用循环”升级为**上下文自感知、技能按需加载、过程实时可观测、写前 Diff 可审阅、结论证据可展开**的完整记账 Agent Harness。

### 2.1 Harness Core Memory（账本运行态工作记忆快照）

**现状问题**：`agent_system()` 目前只拼入 `"今天是 {today}。"`，Agent 每次回答都要盲探数据库，容易对缺月数据下错误结论或浪费首轮 token。

**V5.1 改造**：在构建 Agent System Prompt 时，动态注入一段严格脱敏、确定性生成、只读且紧凑（≤ 250 tokens）的 **`<ledger_context>` 工作记忆快照**，包含：
- **数据覆盖范围**：已导入交易总笔数、覆盖日期区间（如 `2026-09-01 ~ 2026-10-31`）、最新有消费数据的月份；
- **当前记忆状态**：已生效预算条数、活跃消费目标条数、用户分类纠错规则条数、未归类（`other`）交易笔数；
- **外部工具状态**：外部参考/MCP 是否已开启；
- **页面上下文锚点（可选）**：当用户从仪表盘点击某月/某分类/某条异动发起追问时，将脱敏后的只读上下文（如 `selected_month=2026-10`, `focus_category=food`）注入当前轮次。
- **渐进式 Skill 目录（Layer 1）**：仅列出可用消费 Skill 的 `name` + 一句话触发说明（详见 §3）。

> 安全约束：快照仅含聚合计数、日期区间与标准类别码，绝不含商户原串、个人姓名、`txn_id` 或备注，同样过 `_assert_safe_request()`。

### 2.2 Agent Tool 矩阵（`subhunter/agent_tools.py`，V5.1 完整闭环）

默认 `profile="spending"` 注册高内聚工具集（全部带 JSON Schema 严格校验、`effect="read"|"write"` 与 `details` 本地证据隔离）：

#### 只读工具（`effect="read"`）

| 工具名 | 职责与 V5.1 强化点 |
|---|---|
| `load_skill` | **【V5.1 新增 — Harness 核心】** 按需加载指定 Skill 的完整工作流 SOP（`SKILL.md` 正文与输出契约），实现 Progressive Disclosure（详见 §3） |
| `query_transactions` | 按日期、商户、类别、来源、收支、金额区间筛选并排序已导入交易，返回本地 `summary` 与明细；`details` 保留本机可展开的脱敏交易摘要供 UI 回溯 |
| `get_spending_summary` | 按月或日期区间返回全量非转账净消费、分类占比（bps）、日均、未分类笔数与 Top 商户 |
| `compare_periods` | 对比两个月份/区间的总额与分类增减，定位显著上涨项 |
| `detect_spending_anomalies` | 检测单笔大额、高频小额、24h 疑似重复扣款；`details` 带本机证据交易列表 |
| `get_budget_status` | 查询月度总预算与分类预算进度、使用率、剩余日均可用额度与预警状态 |
| `list_goals` | 查看消费调整目标及按当前账单自动核算的达成进度 |
| `list_category_overrides` | **【V5.1 新增】** 查看用户已保存的商户分类纠错记忆，避免重复询问或覆盖已有偏好 |
| `list_imports` | 查看已导入账单的时间跨度与批次状态 |
| `search_knowledge` | FTS5 trigram 检索本地消费预算方法论、分类口径、账单导出与退款指引，恒带 `[来源: ...]` 引用 |
| `lookup_external_context` | **条件注册**：仅当设置中显式启用外部知识工具或只读 MCP 时注册（详见 §4） |

#### 写入工具（`effect="write"`，全部经 R6 服务端 HITL 确认门禁）

| 工具名 | 职责与安全约束 |
|---|---|
| `set_budget` | 设定或更新月度总预算/分类预算（`int` 分校验；支持传 `delete=true` 或独立管理删除） |
| `reclassify_merchant` | 记录商户分类纠错到 `category_overrides` 并回刷历史非转账交易 |
| `record_spending_goal` | 创建消费目标（`mode=create`）或复盘更新状态（`mode=update`） |

### 2.3 HITL 写确认升级：人类可读 Diff Preview

**现状问题**：前端直接把 `JSON.stringify(item.args)` 抛给用户确认，普通记账用户难以判断变更影响。

**V5.1 改造**：
- `AgentTool` 可选提供 `preview(args) -> dict`（只读、无副作用），在触发 `PendingConfirmation` 时由**服务端**计算结构化预览对象 `preview`，包含：
  - `title`（如 `"设置 2026-10 餐饮外卖预算"` / `"将「星云书店」重新归类为「学习教育」"`）；
  - `changes`（`[{"field": "预算上限", "before": "未设置 / ¥1,200.00", "after": "¥1,500.00"}]`）；
  - `impact`（如 `"将同步更新历史 6 笔相关交易的分类统计"`）；
  - `raw_args`（放入折叠明细供技术排障）。
- 确认执行依然严格读取服务端保存的 `PendingConfirmation.call`，绝不信任客户端回传参数。

### 2.4 流式可观测性与循环保护（`llm/agent.py` + `web.py`）

1. **实时 SSE 事件流（`/api/agent/stream` & `/api/agent/confirm/stream`）**：
   - 直接复用 `llm/agent.py` 已有的 `Agent.subscribe()` 事件总线与工作线程 `Queue`（与 `/api/audit/stream` 同构，零新依赖）；
   - 推送标准 SSE 事件帧：`turn_start`、`tool_start`（中文标签 + 简明参数）、`tool_end`（成功/失败 + 耗时 ms + 本机证据摘要 `evidence_preview`）、`confirmation_required`（含 Diff Preview）、`reply`、`error`、`done`；
   - 原同步 `/api/agent` 与 `/api/agent/confirm` 路由保留兼容，确保既有自动化测试与脚本不受破坏。
2. **循环防抖与上下文管理**：
   - 在 `llm/agent.py` 中增加**重复相同只读调用防死循环守卫**（同一轮会话连续 2 次完全相同 `(name, args)` 调用时向模型返回提示“该查询已执行，请基于已有结果分析或缩小范围”）；
   - 记录每步耗时 `duration_ms` 供 UI 轨迹条展示。
3. **本机证据回溯透传**：
   - 工具结果 `details` 永不发给 LLM，但在服务端经安全投影后（日期、脱敏商户、分类、金额，不暴露敏感原备注），通过 SSE `tool_end` 返回前端折叠面板“查看本机证据（N 笔）”，兑现“每条结论可回溯”的交互闭环。

---

## 3. Skill 架构重构：从孤立 Python 脚本 → Harness 渐进式声明 Skill

### 3.1 初版痛点诊断

初版在 `subhunter/skills/` 下新增了 `monthly_review.py`、`budget_coach.py`、`anomaly_explain.py`、`export_guide.py`，但存在三个严重架构缺陷：
1. **完全孤立（Dead Code）**：除单测外，Agent、Web、CLI、TUI 全部没有调用过这 4 个 Skill；
2. **绕开 Agent 主循环**：内部自行拼装 prompt 并直接调 `chat_json()`，既违反 `AGENTS.md §6`（prompt 集中于 `llm/prompts.py`），又无法串联工具探索与 HITL 写确认；
3. **不符合现代 Agent Skill 范式**：缺少声明式元数据、触发条件、分步工具编排 SOP 与 Progressive Disclosure。

### 3.2 V5.1 双层 Skill Harness 设计（对标 Anthropic Agent Skills / Claude Code / pi-mono）

采用 **“声明式 Playbook（`SKILL.md`）+ 确定性本地计算底座 + `load_skill` 按需加载 + `/slash` 显式入口”** 的混合双层架构：

```
subhunter/skills/
  __init__.py                  # SkillRegistry：同时管理声明式 Playbook 索引与离线确定性执行器
  playbooks/
    monthly_review/SKILL.md    # YAML frontmatter + 分步工具编排 SOP + 结论模板
    budget_coach/SKILL.md      # 近 3 月基线采集 → 知识库原则 → 保守/平衡方案 → HITL set_budget
    anomaly_explain/SKILL.md   # 异动+环比拉取 → 逐条核对提问 → 引导转 goal 或 reclassify
    export_guide/SKILL.md      # 平台识别 → search_knowledge → 严格带 [来源: ...] 输出
  monthly_review.py            # 保留确定性汇总与离线 CLI 降级能力（移除内嵌散落 prompt）
  budget_coach.py              # 保留近 3 月中位预算纯函数计算底座（可被工具/离线模式复用）
  anomaly_explain.py           # 保留确定性异动核对项生成底座（移除内嵌散落 prompt）
  export_guide.py              # 保留本地知识库章节直读底座
```

**每个 `SKILL.md` 包含标准结构**：
```markdown
---
name: monthly_review
title: 月度消费体检
description: 对指定月份做全维度消费体检：结构占比、环比归因、预算节奏、异动排查与最多 3 条可执行建议
triggers: [月度体检, 月报, 本月总结, 消费复盘, /monthly_review]
recommended_tools: [get_spending_summary, compare_periods, get_budget_status, detect_spending_anomalies, list_goals, search_knowledge]
hitl_tools: [set_budget, record_spending_goal]
---
# 执行步骤（SOP）
1. 先确认目标月份（未指定时取 `<ledger_context>` 最新有数据月份）...
2. 依次调用 ...
3. 输出结构：结论摘要 → 关键数据依据 → 最多 3 条可执行调整（并主动询问是否将其写入预算或消费目标）。
```

**渐进式披露（Progressive Disclosure）执行链路**：
1. **Tier 1（轻量目录注入）**：`agent_system()` 仅在 System Prompt 注入 4 个 Skill 的 `name + title + description`（约 150 tokens），绝不把全部 SOP 塞进每一轮请求；
2. **Tier 2（模型自主或用户 `/slash` 触发加载）**：
   - 模型识别到复合意图（如“帮我做个 10 月消费体检”“帮我规划下月预算”）时，先调 `load_skill(name)` 获取完整 SOP，随后按 SOP 编排多个原子工具、给出数据依据，并在收尾主动触发 HITL 写工具；
   - 用户在 Web 顾问区点击 Skill 快捷按钮（或输入 `/monthly_review`、`/budget_coach`、`/anomaly_explain`、`/export_guide`），或在 CLI 运行 `subhunter skill list` / `subhunter summary --review`，都能直接驱动同一套 Skill 体系；
3. **离线降级保留**：无 LLM 配置时，CLI `subhunter summary` 与 Skill 离线函数仍可基于纯确定性计算输出完整文本月报与保守/平衡预算方案。

> **额外加分项**：将 `budget_coach.propose_budgets()` 的近 3 月中位预算纯函数同时暴露给只读工具（或并入 `get_budget_status(include_proposal=true)` / 新增 `propose_budget_plan` 只读工具），这样 Agent 执行 `budget_coach` Skill 时，保守档（85%）与平衡档（100%）金额也 100% 由本地 `int` 分纯函数算出，彻底杜绝模型自己算 85%！

---

## 4. MCP 与外部知识工具修复与微调（`subhunter/knowledge_tools.py`）

### 4.1 V5.1 必修回归 Bug（P0）

V5 初版改造误删了 `subhunter/web.py` 中的 `/api/settings/knowledge-tools/mcp/tools` 路由以及 `subhunter/templates/_tools_settings.html` 中的 MCP 配置表单 HTML（导致 `<div class="tools-options">` 未闭合且内联 JS 访问 `form.elements.mcp_api_key` 与 `#mcp-list-tools` 直接抛 `TypeError`）。

**修复要求**：
1. 完整恢复 `/api/settings/knowledge-tools/mcp/tools` 路由（保留回环地址 + CSRF 保护）；
2. 完整修复 `_tools_settings.html` 的 DOM 结构与 MCP 表单（名称、Streamable HTTP URL、查询字段、只读工具名 + `获取可用工具`、可选 API Key、`allow_local` 开关、清除密钥），确保前端提交与加载零 JS 错误；
3. 补齐 `tests/test_web_v5.py` 对 `/settings` 页 DOM 完整性与 `/api/settings/knowledge-tools/mcp/tools` 的回归测试。

### 4.2 消费上下文与安全约束保持不变

- 远端 HTTPS MCP / 搜索仅允许发送公共商户别名或 `PUBLIC_SPENDING_TOPICS` 规范词；
- 显式开启的本机回环 MCP（`allow_local=true`）允许发送经 `mask_text` 且通过 `forbidden_fields()`、无日期/金额模式的 ≤120 字短查询；
- 所有外部结果恒带 `untrusted: true`、`provider`、`fetched_at` 与免责提示，永不覆盖本地账单事实；
- 仅支持 Streamable HTTP（JSON / 有限 SSE），强制 `readOnlyHint=true` 且禁用资金/破坏性工具名。

---

## 5. Prompt、分类体系与归一主口径统一

### 5.1 归一主口径切换到 V5 10 类（解决“精神分裂”）

**现状问题**：`llm/prompts.py:81` `PROMPT_VERSION` 仍停留在旧版 `"v5"`（输出 `software/cloud/media/ai`），且 `llm/normalize.py:21-34` 的 `RULE_PATTERNS` 仅覆盖 12 家开发者/订阅厂商，导致日常记账核心商户（餐饮、商超、交通、水电）在离线或未配置 LLM 时大量落入 `other`。

**V5.1 调整**：
1. 将线上默认 `PROMPT_VERSION` 切换为 `"v6"`（严格对齐 10 个个人记账分类：`food`、`groceries`、`shopping`、`transport`、`housing`、`entertainment`、`health`、`education`、`digital_service`、`other`），保留 `v1–v5` 供消融脚本对比；
2. 扩展 `llm/normalize.py::RULE_PATTERNS` 覆盖高频日常消费快路径（零 LLM 成本）：
   - 餐饮外卖（`food`）：美团外卖、饿了么、瑞幸、星巴克、麦当劳、肯德基、霸王茶姬、喜茶、蜜雪冰城、海底捞等；
   - 日用商超（`groceries`）：盒马、叮咚买菜、山姆、永辉、沃尔玛、大润发、全家、罗森、7-ELEVEN 等；
   - 交通出行（`transport`）：滴滴、高德打车、铁路12306、中国铁路、地铁、公交、哈啰、青桔、中石化/中石油等；
   - 居住水电（`housing`）：国家电网、水务/自来水、燃气、中国移动/联通/电信话费宽带等；
   - 休闲影音（`entertainment`）：网易云音乐、QQ音乐、腾讯视频、爱奇艺、哔哩哔哩/B站、猫眼/淘票票等；
   - 数字服务（`digital_service`）：原有 OpenAI、Anthropic、Cursor、GitHub Copilot、JetBrains、Vercel、Cloudflare、iCloud、阿里云、百度网盘等统一映射至 `digital_service`；
3. 统一回收 `monthly_review.py` 与 `anomaly_explain.py` 中散落的 prompt 到 `llm/prompts.py`，全面遵守 `AGENTS.md §6`；
4. 升级 `agent-v5` System Prompt：
   - 移除“禁止 Markdown”限制（配合前端安全 DOM 渲染器，允许使用清晰的加粗、项目列表与简洁小结，严禁复杂嵌套 HTML）；
   - 明确渐进式 Skill 使用规范：复合任务（月度体检、预算规划、异动核对、导出/退款指引）先调 `load_skill` 再按 SOP 编排工具；
   - 明确数字必须来自本地工具、`propose_budget_plan` 算出保守/平衡金额不口算、严格拒答投资理财与资金操作、写操作前说明变更并等待 HITL 确认。

---

## 6. Web UI 现代化与记账用户心智重构（零构建、AI-Native）

> 原则：严格遵守 `AGENTS.md §1.8` 零前端构建链（纯 Flask + Jinja2 + 原生 CSS/JS + 内联 SVG，无 CDN），彻底撕掉“订阅刺客旧后台”外壳，重塑符合个人记账直觉与 Agent 协同体验的现代化界面。

### 6.1 信息架构与导航重构（去订阅化、以记账为核心）

| 区域 | 旧版问题 | V5.1 目标形态 |
|---|---|---|
| `<title>` 与品牌副标 | `"subhunter - 订阅刺客猎手"` | `"subhunter · 个人智能记账本"` |
| 顶栏核心指标 | 固定展示 `"挽回金额 ¥0.00"` | 动态展示**最新月净支出 + 预算状态胶囊**（如 `10月支出 ¥3,240 · 预算剩余 ¥760`），一目了然 |
| 顶栏导航 | 对话 / 审计 / 导入记录 / 设置 / 如何导出 / 导入账单（8+ 控件拥挤） | 精简清晰 5 项主导航：**总览**（`/`）、**明细**（`/transactions`）、**顾问**（`/agent`）、**导入**（`/imports`）、**设置**（`/settings`）+ 右侧主按钮 **导入账单** + **唤起 AI 顾问抽屉** + 主题图标按钮；旧 `/audit` 收敛进首页次级折叠入口与设置/导航二级菜单 |
| 顶栏全局搜索 | 只能搜“本地退订指南” | 升级为**“搜流水商户 + 搜消费知识库”**统一快速检索（输入“美团”直接显示该商户消费汇总并跳转明细，输入“预算/退款”返回知识库章节） |

### 6.2 视觉系统升级：克制的现代财务设计语言

1. **黑白灰基底 + 财务语义色 Token**：
   - 保留深/浅双主题与高质感极简排版（去掉廉价的全屏点阵背景噪声与高耗能全文档 `pointermove` 磁吸计算，改用柔和边框层次、细微阴影与 `tabular-nums` 等宽数字对齐）；
   - 新增语义色 CSS 变量（深/浅主题分别调优对比度）：
     - `--semantic-ok`（低饱和翠绿）：预算健康、消费环比下降、目标已达成；
     - `--semantic-warn`（琥珀黄）：预算进度偏快（`pace_warning`）、单笔大额离群、高频小额提醒；
     - `--semantic-danger`（珊瑚红）：已超支（`over_budget`）、24h 疑似重复扣款、环比暴涨；
     - `--semantic-info`（雾蓝）：AI 顾问高亮、Skill 徽章、知识库来源。
   - 10 大消费分类绑定固定、和谐的色板 Token，贯穿环形图、分类进度条与明细徽章，建立稳定视觉记忆。
2. **数据可视化升级（零依赖纯 SVG + 原生交互）**：
   - **近 6 月支出趋势图**：升级为可悬停查看当月净支出 tooltip、**点击任意月份柱/点直接切换当前月**的交互式 SVG 柱线图；
   - **分类占比 Donut 环形图**：与分类排行表并排展示，鼠标悬停/点击某扇区或某行直接高亮对应分类并一键下钻到该分类流水。

### 6.3 记账核心闭环：下钻 → 明细 → 行内改分类 → 即时生效

1. **新增独立流水页 `/transactions`（与 `/api/transactions` 只读筛选接口）**：
   - 支持按**月份 / 日期区间 / 分类 / 商户关键词 / 来源（支付宝/微信）/ 金额区间 / 排序（时间/金额）**组合筛选与分页，默认排除内部转账（提供“包含转账”可选开关）；
   - 首页分类占比行、Top 商户行、频次排行行、“待细化归类 N 笔”指标卡、异动卡片全部变为**可点击下钻入口**，一键带着筛选条件直达 `/transactions`；
2. **激活 `/api/categories/override`——行内快速改分类 + 纠错规则管理**：
   - 在 `/transactions` 流水表与首页“待细化归类”快捷区，每一行提供**分类下拉选择器**：用户选中新分类后弹出轻确认（`"将「星云书店」归类为「学习教育」并同步更新历史 N 笔交易？"`），调用 `/api/categories/override` 即时更新，无需整页刷新；
   - 提供“我的分类规则”抽屉/区块，展示全部 `category_overrides` 并支持一键删除恢复；
3. **预算与目标完整交互（告别 `window.location.reload()`）**：
   - 预算卡支持：**一键让 AI 规划预算**（拉起 Copilot 并触发 `/budget_coach`）、内联新增/修改上限、**删除预算**（`DELETE /api/budgets/<id>`）、月份使用原生 `<input type="month">` + “设为每月默认模板”勾选框；
   - 目标卡支持：内联创建、**一键标记「已达成 / 放弃」**（对接已有的 `/api/goals` `mode=update` 后端接口！）；
   - 所有增删改均局部刷新对应卡片 + 轻量化 Toast 提示，不整页白屏重载。

### 6.4 导入体验现代化（告别 `prompt()` / `alert()` 与旧审计劫持）

1. **统一导入模态框（Modal）**：点击顶栏「导入账单」或拖拽文件到页面，弹出干净的导入模态框（展示文件列表、检测 `.zip` 自动展开带眼睛开关的密码输入框、可折叠的支付宝/微信导出三步图解，**彻底移除 `window.prompt()` 和 `window.alert()`**）；
2. **导入后主路径切换为消费归一与看板刷新**：
   - 导入完成后，在模态框内直接显示新增/跳过/修正笔数、新覆盖日期范围与流式商户归一进度（使用 V5 10 类口径）；
   - 完成后自动刷新首页 V5 消费数据与图表（不再把结果 HTML 裸插在 `<body>` 末尾，不再强制弹出“刺客风险”），并提供主按钮 **“让 AI 顾问做本月体检”**；旧订阅审计退为可选后台/折叠区按需触发。

### 6.5 AI-Native 消费顾问体验（Copilot 抽屉 + 独立 `/agent` 工作台）

1. **双入口联动**：
   - **独立全屏 `/agent`**：三栏/两栏式现代对话工作台（左侧轻量会话历史 + 4 大 Skill 快捷卡片，右侧实时对话流）；
   - **全站可呼出 Copilot 抽屉**：在首页 `/` 或明细页 `/transactions` 点击右上角“AI 顾问”或任意异常/预算/分类卡片上的 **“问顾问”** 按钮，右侧滑出顾问抽屉，**自动带入当前页面上下文**（当前月份、聚焦分类或异动描述）发起提问；当用户通过 HITL 确认写入预算/分类/目标后，**自动触发左侧看板数据同步更新**！
2. **现代 Agent 交互细节**：
   - **4 大 Skill 显式快捷药丸**：`📊 月度消费体检 (/monthly_review)`、`🎯 预算规划教练 (/budget_coach)`、`🔍 异动逐条核对 (/anomaly_explain)`、`📄 导出与退款指引 (/export_guide)`；
   - **实时 SSE 工具执行时间线**：模型每调用一个工具（含 `load_skill`），实时在气泡顶部折叠面板动态追加状态胶囊（`⏳ 正在加载技能：月度消费体检` → `✓ 消费汇总 · 12ms` → `✓ 周期对比 · 8ms`），默认收起为一行摘要“已完成 3 步本地核查”，点击可展开详情；
   - **安全 DOM 富文本渲染**：手写 50 行以内的纯 DOM 节点 Markdown 渲染器（支持粗体、无序/有序列表、小标题、行内代码与 `[来源: knowledge/...]` 高亮引用徽章，**全程 `createElement` + `textContent`，零 `innerHTML` 注入，绝对防 XSS**）；
   - **人类可读 HITL Diff 确认卡**：展示清晰的标题、变更前后对照表与影响范围说明，原始参数 JSON 收进 `<details>` 折叠区；
   - **本机证据回溯折叠条**：当工具返回了本机交易证据时，消息下方附“查看本机证据（N 笔）”折叠表，直接展示对应交易并可一键跳去 `/transactions`。

### 6.6 前端资源与路由工程化（零构建前提下解耦）

- 将 `base.html` 中 1,500+ 行的 CSS 与 JS 拆出为原生静态资源：`subhunter/static/css/app.css`、`subhunter/static/js/app.js`、`subhunter/static/js/agent.js`（Flask 原生 `url_for('static', ...)` 服务，零构建工具、零 CDN）；
- 拆瘦 `subhunter/web.py` 为模块化 Blueprint（`subhunter/web/__init__.py`、`dashboard.py`、`transactions.py`、`agent.py`、`settings.py`、`legacy.py`），严格保持 `from subhunter.web import create_app, run` 导入路径与既有路由 100% 向后兼容。

---

## 7. 分波次实施计划

```mermaid
flowchart LR
    DONE[Wave A-D<br/>V5 初版底座已完成] --> WE[Wave E<br/>止血修复 + Skill/Harness 范式重构]
    WE --> WF[Wave F<br/>AI-Native Web UI 与记账闭环重塑]
    WF --> WG[Wave G<br/>消费分类/轨迹实测评测与文档收口]
```

### 已完成基线：Wave A–D（V5 初版底座）
- Schema v8（`budgets`、`category_overrides`、`spending_goals`）及迁移测试；
- `spending.py::summarize_all_spending`、`spending_rules.py` 确定性引擎；
- `agent_tools.py` `profile="spending"` 工具集与 HITL 门禁；
- `knowledge/budgeting.md`、`knowledge/categories.md` 与 `knowledge_tools.py::lookup_external_context`；
- CLI `subhunter summary`、`subhunter budget`、`subhunter agent` 与 `trajectory_eval.py --profile spending` 骨架。

---

### Wave E：回归止血 + Agent Harness 核心重构（P0/P1，2 天）

1. **E1 回归止血（优先）**：
   - 修复 `subhunter/web.py` 恢复 `/api/settings/knowledge-tools/mcp/tools` 路由；
   - 修复 `subhunter/templates/_tools_settings.html` 缺失的闭合标签与 MCP 表单，消除页面 JS `TypeError`；
   - 补齐回归测试。
2. **E2 分类主口径统一与日常消费快路径**：
   - `llm/prompts.py` 将默认 `PROMPT_VERSION` 切换为 `"v6"`，统一回收 `monthly_review.py` / `anomaly_explain.py` 内嵌 prompt；
   - `llm/normalize.py` 扩充常见餐饮/商超/交通/水电/影音 `RULE_PATTERNS` 并把原订阅正则类别统一映射到 10 类标准枚举（兼容旧测试断言时做好过渡说明与更新）。
3. **E3 渐进式声明 Skill 接入 Agent Loop**：
   - 新增 `subhunter/skills/playbooks/{monthly_review,budget_coach,anomaly_explain,export_guide}/SKILL.md`；
   - `subhunter/skills/__init__.py` 新增 Playbook 解析与目录导出（`list_playbooks()`、`load_playbook(name)`）；
   - `agent_tools.py` 注册只读工具 `load_skill`、`list_category_overrides`、`propose_budget_plan`（复用 `budget_coach.propose_budgets()` 纯 `int` 分计算），并补齐预算删除/管理能力；
   - CLI 新增 `subhunter skill list` / `subhunter summary --review` 打通 Skill 入口。
4. **E4 Harness 上下文记忆、HITL Diff Preview 与流式 SSE**：
   - `agent_tools.py` / `llm/prompts.py` 实现脱敏 `<ledger_context>` 工作记忆快照 + Skill Tier-1 目录注入（升级 `agent-v5`）；
   - `llm/agent.py` 支持 `AgentTool.preview` 生成人类可读 Diff、记录工具 `duration_ms`、增加重复只读调用防死循环守卫；
   - `web.py` 新增 `/api/agent/stream` 与 `/api/agent/confirm/stream` SSE 接口（实时推送 `turn_start`/`tool_start`/`tool_end`/`confirmation_required`/`reply` + 本机证据摘要），新增轻量会话持久化（保留最近 20 条脱敏会话，刷新不丢历史）。

- **Wave E 验收**：
  - `uv run ruff check . && uv run ruff format --check . && uv run pytest` 全绿；
  - 单测覆盖：`load_skill` 渐进式披露、`<ledger_context>` 无 PII 泄露、`HITL preview` 不可被客户端篡改、`/api/agent/stream` SSE 帧顺序、`MCP` 设置页与接口回归测试；
  - `uv run python finetune/trajectory_eval.py --mock --profile spending` 增补 Skill 触发场景（如 `monthly_review` / `budget_coach`）且全部通过。

---

### Wave F：AI-Native 记账工作台与 Web UI 现代化重构（P1，2–3 天）

1. **F1 工程解耦（零构建）**：
   - 拆出 `subhunter/static/css/app.css`、`subhunter/static/js/app.js`、`subhunter/static/js/agent.js`；
   - 将 `subhunter/web.py` 拆分为 `subhunter/web/` Blueprint 包（保持 `create_app`/`run` 导入路径与既有 API 100% 兼容）。
2. **F2 信息架构与现代视觉重构**：
   - 刷新 `base.html` 品牌标题、顶栏精简导航、顶栏“本月净支出 + 预算状态”KPI 胶囊、财务语义色 Token（`ok/warn/danger/info` + 10 类色板）、去除全文档 `pointermove` 磁吸性能隐患；
   - 顶栏搜索升级为“流水商户 + 消费知识库”双段快速检索；
   - 首页 `/` 去除旧 `summarize_spending` 口径混用，新增交互式近 6 月柱线 SVG（悬停 tooltip + 点击切月）与分类占比 Donut 环形图。
3. **F3 记账核心闭环与现代导入流**：
   - 新增 `/transactions` 交易明细页与 `/api/transactions` 筛选 API；首页分类/商户/异动/未分类指标全面支持点击下钻；
   - 激活 `/api/categories/override`：行内下拉改分类 + 同步回刷提示 + “我的分类规则”查看与删除；
   - 预算与目标支持无刷新局部更新、删除预算（`DELETE /api/budgets/<id>`）、目标一键标记达成/放弃（对接 `/api/goals` `mode=update`）；
   - 替换 `window.prompt()` / `window.alert()` 为统一导入模态框与 Toast 通知；导入后执行消费归一并自动刷新首页消费图表，旧订阅审计退居次级折叠/入口。
4. **F4 AI-Native Copilot 抽屉与独立 `/agent` 升级**：
   - 首页/明细页内置右侧可折叠 Copilot 抽屉，卡片“问顾问”自动带入当月/分类/异动上下文；HITL 确认写入后自动无刷新同步左侧看板；
   - 对话区落地：4 大 Skill 快捷药丸 + `/slash` 补全、实时 SSE 工具时间线折叠条、安全 DOM Markdown 渲染（零 `innerHTML`）、人类可读 HITL Diff 确认卡、可展开的本机证据交易表、会话列表切换。

- **Wave F 验收**：
  - `uv run ruff check . && uv run ruff format --check . && uv run pytest` 全绿（兼容既有 `tests/test_web.py`、`tests/test_web_audit_flow.py` 并大幅扩展 `tests/test_web_v5.py`）；
  - 人工/端到端验收完整闭环：**拖拽导入账单（无 `prompt`/`alert`）→ 看 Donut/趋势图与语义色预算条 → 点击某分类下钻明细并改归类 → 卡片点“问顾问”拉起 Copilot 流式执行 `/monthly_review` 或 `/budget_coach` → 审阅 Diff 确认卡落库 → 左侧看板即时同步**；
  - 浏览器控制台零报错（重点验证 `/`、`/transactions`、`/agent`、`/settings`、`/imports`）。

---

### Wave G：真实评测与文档答辩收口（P1/P2，1 天）

- **G1 消费分类 Golden 集与多端点实测**：构造 60–100 条合成/脱敏消费分类样本（覆盖 10 类与高频噪声商户），实测 `v5` vs `v6` 与多端点分类 Macro-F1 / Accuracy / 成本（无 Key 时标注待实测，严禁编造数字）；
- **G2 消费顾问轨迹实测**：扩展 `finetune/trajectory_eval.py` 覆盖 `load_skill`（`monthly_review`/`budget_coach`/`anomaly_explain`）、`list_category_overrides`、HITL 确认与拒绝、外部 MCP、投资/资金越界拒答，在可用真实端点运行并产出 `docs/V5_EVALUATION.md`；
- **G3 宪法与文档同步**：同步更新 `AGENTS.md`（目录、工具数、Skill Playbook 机制、Web 路由）、`README.md`、`docs/WEB_UI.md`、`docs/COURSE_ACCEPTANCE.md`、`docs/architecture_defense.md`。

---

## 8. 明确不做

- 不做手工每日逐笔流水录入表单（仍以支付宝/微信导出账单批量导入为唯一数据源）。
- 不做多账户资产负债表、信用卡还款管理、股票/基金/投资理财建议。
- 不引入 React/Vue/Vite/Tailwind 构建链、不引入 LangChain/LangGraph/向量库/ORM。
- 不削弱 V4/V5 任何隐私与安全红线（transfer 跳过、`mask.py`、`_assert_safe_request`、HITL 服务端确认、零 `innerHTML` 渲染模型内容）。
- 不在没有真实运行的情况下填报任何模型准确率、成本或轨迹通过率数字。

---

## 9. V5.1 实施记录（2026-12-14）

- **Wave E（已完成并通过验收）**：
  - E1：恢复 `/api/settings/knowledge-tools/mcp/tools` 路由与 `_tools_settings.html` 完整 MCP 表单及闭合 DOM；
  - E2：默认 `PROMPT_VERSION` 切换至 `"v6"`，回收 `MONTHLY_REVIEW_SYSTEM` / `ANOMALY_EXPLAIN_SYSTEM` 至 `llm/prompts.py`，新增 `agent-v5`，扩充日常消费 `RULE_PATTERNS` 统一至 10 类标准；
  - E3：落地 4 个声明式 `subhunter/skills/playbooks/*/SKILL.md` 与 `list_playbooks()`/`load_playbook()`，新增 `load_skill`、`list_category_overrides`、`propose_budget_plan` 工具、`db.delete_category_override`、`db.agent_conversations`（Schema v9）及 CLI `subhunter skill list` / `subhunter summary --review`；
  - E4：实现脱敏 `<ledger_context>` / `<page_context>` 注入、服务端 HITL Diff Preview、`duration_ms`、连续相同只读防死循环守卫、`/api/agent/stream` + `/api/agent/confirm/stream` SSE 事件流（含本机证据安全投影）及轻量会话持久化。
- **Wave F（已完成并通过验收）**：
  - F1：将 `subhunter/web.py` 拆分为 `subhunter/web/` Blueprint 包并抽离 `subhunter/static/{css/app.css,js/app.js,js/agent.js}`（零构建、零 CDN）；
  - F2–F4：重塑个人智能记账本顶栏与双段快速检索、财务语义色 Token + 10 类色板、交互式趋势柱线与分类 Donut SVG、新增 `/transactions` 明细页与行内改分类闭环、无刷新预算/目标增删改、统一导入模态框（零 `prompt()`/`alert()`）与右侧可折叠 Copilot 抽屉（纯 DOM 安全 Markdown，零 `innerHTML`）。
- **Wave G（已完成离线基线与文档收口；真实端点实测待配 Key 运行）**：
  - 新增 74 条 10 类合成消费评测集 `finetune/golden/spending_merchants.json` 与 `docs/V5_EVALUATION.md`，同步更新 `AGENTS.md`、`README.md`、`docs/WEB_UI.md`、`docs/COURSE_ACCEPTANCE.md`。
