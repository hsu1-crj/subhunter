# AGENTS.md — subhunter（个人消费分析与消费建议 Agent）

> 本文件面向所有在此仓库工作的 AI 编码代理（Claude Code / Codex / Cursor 等）与人类贡献者，是项目宪法。
> 阅读顺序：先读 §1 红线，再读 §2 形态决策，然后才可以动代码。项目名保留 `subhunter`。

## 0. 一句话定位

**本地优先的个人消费分析与消费建议 Agent（智能记账本）**：用户手动导出支付宝/微信账单文件，subhunter 完成脱敏清洗、自动分类与多维确定性统计（月度收支结构、环比归因、异常消费检测、预算进度与消费目标复盘），由对话 Agent 自主编排本地查询、长期记忆、知识库与受控外部/MCP 上下文，回答“钱花哪了”并给出可执行、可复盘的消费建议。

- **主模式（V5）**：个人消费分析、预算管理与节流建议；**次级兼容模式（Legacy）**：原有订阅审计（台账拟合、续费日历、退订行动清单与挽回金额 KPI），保持向后兼容。
- App Store 仅提供查看购买记录和退订指引，尚无经确认可直接导入的批量文件格式（见 `knowledge/apple.md#账单导出`）。
- **不做**手工每日逐笔录入、多账户资产负债表、云同步/多用户 SaaS；**永不做**任何投资、理财、股票、基金或借贷建议。

## 1. 硬性红线（违反即为 P0 bug，优先级高于一切功能）

1. **只读用户自己导出的文件。** 永不爬取平台、永不模拟登录、永不对支付宝/微信/银行发起任何网络请求。数据获取方式只有一种：用户手动导出的文件。
2. **永不执行资金操作，且不做投资/理财建议。** 不代扣、不代退订、不代退款、不碰任何支付流程；不推荐股票、基金、理财或借贷产品。能力边界止步于「数据分析 + 消费/预算建议 + 平台操作指引」。
3. **数据最小化与隐私守门。** 任何离开本机的数据（即 LLM API 请求体）必须先过 `mask.py` 与 `llm/client.py::_assert_safe_request()` 双重校验。跳过 `transfer` 归一；禁止向模型暴露真实姓名、卡号（含尾号）、手机号、身份证号、`txn_id`、`merchant_counterparty` 或自由 `memo`。
4. **LLM 不裁决钱的事实，写操作须经 HITL 确认。** 总额、分类占比、环比增幅、预算剩余、异常检测及（Legacy）订阅规则一律由本地纯函数（`spending.py` / `spending_rules.py` / `auditor/rules.py`）判定，每条结论携带 `evidence_txn_ids` 可回溯；LLM 只负责归一、多步编排、解释与建议；Agent 所有写工具均须经服务端 HITL 确认门禁。
5. **金额一律 `int` 分（cents），禁止 float。**
6. **导入幂等。** 以 `(source, txn_id)` 去重；重复导入同一文件不得产生重复流水、台账或审计事件。
7. **测试与 fixtures 永不使用真实账单。** 合成数据由 `tools/make_fixtures.py` 生成。
8. **不新增重运行时依赖**（向量库 / ORM / 前端构建链 / agent 框架）。若确有必要，先在 PR 描述里给出理由并更新 §2 决策表。

## 2. 形态决策：轻量 + 丝滑（为什么长这样）

开发机基线：i5-13500H / 16GB / 无独显 / Fedora。一切选型以此为约束。

| 决策 | 选择 | 理由 |
|---|---|---|
| LLM | **API-first**，OpenAI 兼容协议（DeepSeek / GLM / Qwen / Kimi 任选），Ollama 仅作可选端点 | 本机无 GPU；API 按 token 计费，且 `merchant_cache` 命中后归一成本≈零 |
| 存储 | SQLite 单文件（stdlib `sqlite3`），知识库检索用 FTS5 | 零部署零守护进程；台账号 <100 条，用不上任何向量库 |
| 界面 | **Textual TUI**（默认）+ **Flask Web UI**（可选，`subhunter serve`） | TUI: SSH 可用、贴开发者用户；Web: 调试友好、可视化更强，内联 JS 零构建、无 CDN |
| 编排 | 自研 pipeline 状态机（`auditor/session.py`，<300 行） | 不引入 LangChain/LangGraph；课程答辩每一行都能讲清 |
| 数据位置 | XDG：`~/.local/share/subhunter/subhunter.db` | 用户目录天然不进 git，隐私兜底 |
| xlsx 解析 | `openpyxl`（唯一运行时第三方依赖；纯 Python，传递依赖仅 et-xmlfile） | 微信新版账单 = 密码 zip 内含 xlsx，不解析则微信导入不可用；2026-10-19 经决策批准加入（§1.8 流程），不用 pandas |

## 3. 常用命令

```bash
# 环境（Python ≥3.11，开发机 3.14）
uv sync                # 或: pip install -e ".[dev]"

# 使用（V5.1 消费分析与顾问主入口）
subhunter import <file|dir> [--password ZIP密码]
subhunter summary [--month 2026-10] [--review]  # 月度消费总览；--review 走 monthly_review 体检技能
subhunter skill list                  # 查看声明式 Skill Playbooks 与本地技能注册表
subhunter budget [--month 2026-10] [--set 1500] [--category food]  # 查看或设置月度总/分类预算
subhunter agent ["问题"] [--profile spending|legacy_subscription]  # 对话 Agent（默认 V5.1 消费顾问，无参数=多轮 REPL）
subhunter serve [--port 5000]         # Web UI（Flask + 零构建原生 CSS/JS + 纯 SVG，可选依赖）
subhunter                             # TUI 仪表盘

# 使用（调试 / 导出 / Legacy 订阅审计兼容）
subhunter audit [--month 2026-09]     # Legacy：订阅审计报告（纯文本，管道友好）
subhunter today                       # Legacy：3 日内将扣费 + 到期未办的决定，<3s 出结果
subhunter inspect [--cache]           # 只读查看 db 状态（调试用）
subhunter replay <service>            # Legacy：重放某服务的订阅规则判定
subhunter export --csv services.csv [--table transactions]  # 导出 CSV（UTF-8 BOM，Excel 友好）
subhunter export-dataset              # V3：导出微调数据对

# 开发
ruff check . && ruff format --check .
pytest                       # 全绿才可合并
python tools/make_fixtures.py   # 重新生成合成账单
```

CI：GitHub Actions，Python 3.11 + 3.14 矩阵（下限 + 开发机实际版本），跑 ruff + pytest。

## 4. 架构与目录

```mermaid
flowchart LR
    F[账单文件 zip/csv/xlsx] --> I[importers/]
    I --> MA[mask.py 脱敏]
    MA --> N[llm/normalize<br/>纠错优先 + merchant_cache]
    N --> T[(transactions)]
    T --> SP[spending.py / spending_rules.py<br/>分类汇总/环比/预算/异动/目标]
    SP --> U[Agent / Web / CLI / TUI]
    M[(budgets / category_overrides / spending_goals)] <--> U
    K[knowledge/*.md FTS5<br/>+ 可选只读 MCP] --> U
    T -. Legacy .-> LE[ledger.py + auditor/]
    LE -. Legacy .-> U
```

```
subhunter/
  cli.py  tui/  web/        # 入口层：只有这里可以 import 任何下层；web/ 为模块化 Flask Blueprint 包（dashboard/transactions/agent/settings/legacy）
  static/  templates/       # 零构建原生静态资源（app.css / app.js / agent.js，零 CDN、零 innerHTML）与 Jinja2 模板
  config.py                 # 环境变量读取（SUBHUNTER_LLM_* / SUBHUNTER_DB_PATH）
  db.py  models.py          # schema v9 + dataclass；db.py 含轻量无损迁移
  mask.py                   # 脱敏（红线 §1.3 的实现处，必须被单测覆盖）
  importers/                # base.py 定义插件接口；alipay.py(密码zip)、wechat.py(zip/xlsx/csv)；App Store 直接导入不支持
  llm/                      # client.py(OpenAI兼容+tools协议+_assert_safe_request) normalize.py(v6+日常快路径) chat.py agent.py(通用Agent循环+R6 HITL Diff Preview+防死循环守卫)
  agent_tools.py            # Agent 业务工具集：默认 spending 模式（14 核心工具含 load_skill/list_category_overrides/propose_budget_plan + 条件注册 lookup_external_context，3 写工具经 HITL Diff Preview + <ledger_context> 快照）；legacy_subscription 模式兼容旧 15 工具
  agent_query.py            # 已导入交易（筛选/排序/本地汇总）与导入批次的只读脱敏投影
  spending.py               # 全量非转账净消费汇总（支持按月/日期区间）与分类解析
  spending_rules.py         # V5 确定性纯函数规则：compare_periods / evaluate_budgets / detect_spending_anomalies / evaluate_goals
  knowledge.py              # 本地 knowledge/*.md FTS5 trigram 检索，恒带 [来源: ...] 引用
  knowledge_tools.py        # 受控只读外部消费上下文与 Streamable HTTP MCP 客户端（SSRF/IP Pin/readOnlyHint 门禁）
  skills/                   # 双层 Skill Harness：声明式 playbooks/*/SKILL.md（Progressive Disclosure）+ 离线确定性执行器 + Legacy 技能
  ledger.py  auditor/       # Legacy 订阅审计模式：台账周期拟合、五条订阅规则、决定状态机与导入管线
  actions/  report.py       # 行动清单 + 报告/KPI（Legacy 兼容）
knowledge/                  # 本地知识库：budgeting.md、categories.md 及各平台导出/退款/退订指引（alipay.md、wechat.md 等）
finetune/                   # 评测工具链：golden/spending_merchants.json、export_dataset.py、eval.py、ablation.py、trajectory_eval.py（支持 --profile spending|legacy_subscription）
tools/  tests/  docs/
```

**模块边界**（ruff import 规则强制）：`importers → llm → auditor → tui/web` 单向依赖；`auditor`、`importers` 禁止 import `tui`/`cli`/`web`。

## 5. 数据模型与规则（Schema v9）

SQLite 单文件存储（schema 细节以 `db.py` 为准，此处为语义契约）：

**核心交易、缓存与 V5/V5.1 记账记忆表（Schema v9）**：
- `transactions(txn_id, source, date, charged_at, amount_cents, merchant_raw, merchant_canonical, category, memo_masked, merchant_counterparty, product_raw, transaction_type, direction)` — 唯一键 `(source, txn_id)`；`charged_at` 仅在原始账单提供时间时存储。
- `merchant_cache(raw → canonical, category, hits)` — 归一缓存，命中即不调 API。
- `import_history` / `llm_calls` — 逐文件导入审计日志与模型用量/估算成本记录。
- `budgets(budget_id, scope_type, scope_key, month, limit_cents, updated_at)` — 唯一键 `(scope_type, scope_key, month)`；`scope_type` 为 `total|category`，`month=''` 表示默认月模板，`YYYY-MM` 表示指定月覆盖。
- `category_overrides(override_id, match_key, category, note, updated_at)` — 用户分类纠错记忆，解析优先级：**`category_overrides` > 内置规则 > `merchant_cache` > LLM**，并可回刷历史非转账交易。
- `spending_goals(goal_id, month, category, title, target_cents, status, created_at, reviewed_at, note)` — 消费调整目标（`active|achieved|missed|dropped`），新账单导入后由确定性规则自动核算达成进度。
- `agent_conversations(conversation_id, profile, title, messages_json, updated_at)` — V5.1 轻量脱敏会话持久化（自动保留最近 20 条，刷新/重启不丢历史；`PendingConfirmation` 仍严格绑定进程内存，重启后旧待确认卡自动失效）。

**V5 确定性消费分析规则（`spending.py` + `spending_rules.py`，纯函数、`int` 分、携带 `evidence_txn_ids`）**：

| 函数 / 规则 | 判定与输出 |
|---|---|
| `summarize_all_spending` | 全量非转账净消费按月/区间汇总：总额、退款、日均、10 类占比（bps）、客单价与 Top 商户 |
| `compare_periods` | 对比两个月份/区间净支出，标记显著上涨分类（涨幅 ≥30% 且 ≥¥100） |
| `evaluate_budgets` | 对比 `budgets` 与当月实际净支出及已过天数，给出使用率、剩余日均可用额与 `pace_warning`/`over_budget` |
| `detect_spending_anomalies` | 单笔大额离群（≥同类历史中位数 3 倍且 ≥¥200）、高频小额/拿铁因子（同商户月频 ≥8 且 ≥¥150）、24h 疑似重复扣款（72h 退款配对豁免） |
| `evaluate_goals` | 核对 `spending_goals` 对应月份/分类实际净支出，计算差额与达成状态 |

**Legacy 订阅审计表与状态机（兼容保留）**：
- `services`（唯一键 `(merchant_canonical, product_key)`）、`decisions`（`cancel/downgrade/keep/investigate`）、`audit_events`（`origin=rule|session`）。
- **服务状态机**：`active → idle_suspect → cancelled`，宽限期后再次扣费经 `auditor/session.py::_transition` 转为 `zombie`；状态更新与 `audit_event` 同事务落库。
- **Legacy 订阅规则（`auditor/rules.py`）**：`price_hike` / `duplicate_charge` / `post_cancellation_charge` / `idle_suspect` / `renewal_upcoming`。

## 6. LLM 层规范（`llm/`）

- 配置：`SUBHUNTER_LLM_BASE_URL` / `SUBHUNTER_LLM_API_KEY` / `SUBHUNTER_LLM_MODEL` / `SUBHUNTER_LLM_MODEL_CHEAP`。未配置时给出可操作的报错（含申请链接指引）。
- 全部调用走 JSON mode；唯一例外是 `llm/agent.py` 的工具调用轮次（OpenAI tools 协议，
  参数本身是结构化 JSON，最终回复是给用户的自然语言）；429/5xx 指数退避重试 3 次；超时 30s。
- 模型路由：归一/分类 → cheap；质询对话/话术 → main。
- 归一结果写 `merchant_cache`；缓存命中绝不发请求。
- 所有 prompt 模板集中在 `llm/prompts.py`，版本化（prompt 变更视同 API 变更，需测试）。

## 7. UX 基准（「丝滑」的可验收定义）

1. **Time-to-first-audit ≤ 2 分钟**：从 `pip install` 到第一份审计报告。首启向导：检测无 db → 选账单来源 → 图文跳转指引（尝试 deep link，3s 失败自动降级为三步截图级文字指引）→ 输文件路径 + zip 密码 → 进度条 → 报告。
2. **`subhunter today` < 3s**：3 日内将扣费 + 到期未办的决定，一眼看完。
3. 台账状态徽章（`active/闲置/僵尸/已退订`）、价格历史 unicode sparkline。
4. 错误信息必须可操作：zip 密码错 → 提示「回支付宝 开具记录 页查看密码」并附跳转指引，而非裸 traceback。
5. 导入增量幂等：同一文件导两次，第二次秒回「0 笔新增」。

## 8. 编码规范

- Python ≥3.11，类型注解全覆盖；`ruff`（line-length 100）+ `pytest` 全绿是合并前提。
- 标识符英文，UI 文案中文且集中在 `tui/strings.py`（便于后续 i18n）。
- Conventional commits：`feat/fix/docs/test/chore`。
- 只改与任务相关的代码；不顺手重排格式、不引入"顺手"的抽象。

## 9. 测试策略

- **importers**：golden tests，合成 fixtures 必须覆盖已知坑——GBK 编码、千分位、引号转义、退款负数、密码 zip、跨年账单。
- **rules**：表驱动，每条规则覆盖 trigger / negative / boundary 三类用例。
- **llm**：一律 mock，不发真实请求；contract 测试用录制的响应样本。
- **session**：端到端——导入合成账单 → 断言 audit_events 序列与「说要退订但没退被拦截」场景。
- 涉及 `mask.py`、金额计算、导入去重的改动，必须跑全量 pytest。

## 10. 路线图与验收标准

| 阶段 | 内容 | 验收 |
|---|---|---|
| MVP（W1–2） | 支付宝(密码zip)+微信导入 → 归一+缓存 → 台账+续费日历 → `price_hike/duplicate/renewal` 规则 → 文本报告 + `today` | 合成账单 100 笔导入 <5s；time-to-first-audit ≤2min |
| V2（W3–4） | `post_cancellation/idle` 规则 + 质询对话 + decisions 追踪 + knowledge/FTS5 + 行动清单 + Textual TUI + `check` 提醒（cron/notify-send） | 「说要退订但没退」场景被拦截；每条结论可回溯 txn_id |
| V3（W5+） | API 质量对比（DeepSeek/GLM/Kimi 多端点 P/R 评测）+ prompt 工程实验（few-shot/CoT 消融）+ 成本监控看板（挽回金额 vs LLM 成本 ROI）+ Web UI（Flask + 内联 JS） | 多端点 P/R 报告与消融实验见 `docs/V3_API_COMPARISON.md` / `docs/V3_PROMPT_ABLATION.md`；Web UI 启动 <3s |
| V4 | 红线收口（跳过 transfer、隐蔽 counterparty）、R6 服务端 HITL 写确认门禁、FTS5 trigram、受控只读 MCP、schema v7、轨迹评测底座 | `pytest` 全绿；写操作未确认不落库 |
| V5 / V5.1 | 转型为个人消费分析与消费建议 Agent 并完成 Harness/UI 深度重构：schema v9（`budgets`/`category_overrides`/`spending_goals`/`agent_conversations`）、`spending_rules.py` 确定性引擎、14+1 消费顾问工具 + 4 个声明式 `SKILL.md` Playbook（Progressive Disclosure）+ `<ledger_context>` 工作记忆 + HITL Diff Preview + SSE 实时时间线与证据回溯 + 模块化 `web/` Blueprint 与现代化 `/transactions` + 右侧 Copilot 抽屉（零构建、零 `innerHTML`） | `ruff` + `pytest`（800+ 用例）全绿；`finetune/trajectory_eval.py --mock --profile spending`（15 场景）与 `legacy_subscription`（12 场景）均通过（真实端点实测见 `docs/V5_EVALUATION.md`，禁止编造数字） |

## 10.1 阶段性改善清单

以下为各阶段需逐步完成的技术债与体验优化（按优先级排序）：

### P0（影响可用性，优先修复）

1. **首启体验（已完成）**
   - 实现：`cli.py::_first_run_hint()` 在碰 db 前打印三步指引（文案复用 knowledge 导出章节）；
     TUI 空台账按 `i` 进入导入向导
   - 验收：新用户从零到第一份审计报告 ≤ 2 分钟（含下载账单时间）

2. **调试工具（已完成）**
   - 实现：`subhunter inspect [--cache]` 只读打印台账/事件/决定/缓存；
     `subhunter replay <service>` 重放五条规则并解释触发/未触发
   - 验收：能在 30 秒内定位"为什么某个涨价没被检测到"

3. **安全边界运行时验证（已完成）**
   - 实现：`llm/client.py::_assert_safe_request()` 在每次出网前对所有 message 跑
     `mask.forbidden_fields()`；命中禁止字段抛 `UnsafeRequestError`，不重试
   - 验收：构造含手机号的 merchant_raw，归一调用被拦截且有可读报错

### P1（技术债，逐步清理）

4. **E2E 测试覆盖（已完成）**
   - 实现：合成账单导入 → 审计 → 事件与证据断言，覆盖五条规则；补齐闲置候选 → 质询 → 退订决定闭环
   - 验证：`pytest tests/test_e2e.py -v`

5. **LLM 调用可观测性（已完成）**
   - 实现：`subhunter llm-trace on/off` 持久开关；无参数查看记录；支持按日期与条数筛选
   - 默认关闭，写入 `~/.subhunter/trace/YYYY-MM-DD.jsonl`；请求、响应与错误文本经过 `mask.py`，不记录认证头或 API key
   - 验证：归一调用可通过脱敏请求、模型、响应与耗时回溯；缓存命中不产生 API 调用记录

6. **知识库入口（已完成）**
   - 实现：CLI/TUI 退订决定与质询确认退订后自动展示平台指引；Web 顶栏提供知识库搜索，确认退订后展示指引浮层
   - CLI/TUI/Web 共用平台退订章节，正文与 `knowledge/` 来源引用一致
   - 验证：OpenAI/ChatGPT 指引展示知识库中的 `chatgpt.com → Settings → Subscription → Manage → Cancel plan` 路径；iCloud 搜索可展示 Apple 退订步骤

### P2（体验优化，有时间就做）

7. **报告可视化（已完成）**
   - 实现：Web 仪表盘 `_render_trend_svg()` 输出近 6 月净支出 SVG；TUI 按 `p` 打开只读报告，
     末尾附总支出 sparkline
   - 验收：Web UI 展示近 6 个月消费曲线；TUI 报告末尾展示总支出 sparkline

8. **数据导出（已完成）**
   - 实现：`subhunter export --csv services.csv`（台账）/
     `subhunter export --csv transactions.csv`（流水），UTF-8 BOM；目标为源 db 时拒绝写入
   - 验收：导出 CSV 可被 Excel 直接打开，中文无乱码

9. **LLM 未配置降级（已完成）**
   - 实现：`subhunter audit` 未配置时以"确定性规则 only"模式运行（不交互、不阻断），
     stderr 打印能力清单与配置指引
   - 验收：无 LLM 配置也能跑通价格上涨/重复扣费检测

## 11. 课程要求映射（别删这些模块）

| 课程要求 | 落点 |
|---|---|
| 大模型核心 | `llm/` 商户归一（默认 `v6` 10 类 + 日常消费快路径）、消费顾问对话（`agent-v5`）、月度复盘/异动核对/话术生成 |
| 知识库 | `knowledge/`（`budgeting.md`、`categories.md` 及平台导出/退款指引）+ FTS5 trigram，引用可回溯 |
| 记忆库 | Schema v9：`budgets`/`category_overrides`/`spending_goals`/`agent_conversations`/`merchant_cache`（+ Legacy `services`/`decisions`/`audit_events`） |
| Skill 调用 | `skills/` 双层 Harness：4 个声明式 `playbooks/*/SKILL.md`（Tier-1 目录 + Tier-2 `load_skill` + `/slash`）+ 离线确定性执行器（+ Legacy 订阅技能） |
| 工具调用 | importers（文件）、通知、受控只读 MCP（`knowledge_tools.py`）；**模型自主工具调用**：`llm/agent.py` 循环 + `agent_tools.py`（默认 V5.1 消费顾问 14 核心工具 + 条件注册 `lookup_external_context`，写工具经服务端 HITL Diff Preview 门禁；`--profile legacy_subscription` 兼容旧 15 工具） |
| 任务分解 | 确定性消费引擎（`spending.py`/`spending_rules.py`）+ Agent 多步编排 + Legacy audit session 流水线 |
| 编排 | `llm/agent.py` 多步工具与 HITL 状态循环 + `auditor/session.py` 决定状态机（Legacy） |
| 微调与评测 | `finetune/`（API 质量对比、prompt 消融、`trajectory_eval.py` 轨迹评测；数据飞轮：`category_overrides` + `merchant_cache`） |

## 12. 隐私与安全清单

- `.gitignore` 必含：`*.csv`、`*.zip`、`*.xlsx`、`*.db`、`*.sqlite`、`.env`。
- PR 中出现真实账单数据（真实姓名/卡号/手机号）→ 直接关闭。
- `mask.py` 是唯一允许接触原始 memo 字段并负责清洗的模块。
- LLM 请求体在出网前经 `_assert_safe_request()` 校验，在 debug/trace 日志中记录前先过 mask（日志开关默认关）。

---

**给 AI 代理的三句话**：规则在 `spending_rules.py` / `rules.py`、事实靠证据、改动跟测试。拿不准就选更无聊的实现。
