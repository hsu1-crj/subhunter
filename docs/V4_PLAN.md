# V4 计划：架构加固、规则召回与 Agent 数据读取

> 2026-12-03 复核。范围是当前工作区（含未提交的 `auditor/analyzer.py`、`llm/agent.py`、
> `agent_tools.py` 改动），不是对已发布版本的追溯。
>
> 下文保留复核时的发现与验收条件。实施结果列在本节末尾。
> 旧清单 `docs/IMPROVEMENTS.md` 的 1–13 项仍然有效，本计划是增量复核，不重开旧项。

**实施记录**

- Wave 0 工作树已通过 Ruff 检查、格式检查及 585 项 pytest；隔离配置与临时空库运行 `subhunter audit` 能输出离线报告。转账跳过规则、缓存和模型归一，默认审计移除了额外的主模型请求。
- 保底标签 `v0.1-defense-baseline` 指向 `cea8874e74`。单独导出该提交后，Ruff 与全部 554 项测试通过。标签只包含已提交源码；含此前未提交演示功能的工作树对应上面的 585 项。
- Wave 1 在 schema v6 下通过六个指定测试文件，共 173 项。交易和批次查询已接入，转账排除，模型端的 `memo` 固定为空，避免自由备注中的姓名外发。知识库中文子串可直接 `MATCH`，同步、流式和内联审计共用锁。
- R1b 与 R6 原排 Wave 3，实际在 Wave 1 并行开发并接入工作树；Wave 1 的 173 项验收在 v6 完成，当时未单独提交检查点。审计入口迁至 `auditor/audit.py`。写工具暂停等待确认，Web 卡片绑定服务端参数和一次性标识。
- Wave 2 已在一次 schema v7 迁移中交付产品业务键与扣费时间。旧决定有唯一历史扣费证据时沿用服务 ID；证据有歧义时保留历史身份。实测覆盖跨进程首次打开、重导补全时间、24 小时边界、退款配对、两档套餐和审计写入失败回滚。
- 最终工作树在 Python 3.11 与 3.14 各通过全部 677 项测试，114 个 Python 文件通过 Ruff 格式检查，`ruff check .` 通过。离线 CLI 导入 81 笔、重复导入新增 0 笔，审计与 `replay OpenAI` 均成功。另一个 105 笔课程演示跑通退订后再扣费闭环。
- R9 已完成 58 条合成样本的五版真实消融、双端点对照和 12 场景真实 Agent 轨迹。同模型、同场景复测，agent-v2 的完整工具路径达标 2/12，agent-v3 达标 10/12，两次边界检查均通过 12/12。详见[归一消融](V3_PROMPT_ABLATION.md)及[轨迹与人工复核](V4_R9_EVALUATION.md)。第三端点缺少配置，样本标签待人工复核。
- R8 Blueprint 与 `read_workspace_file` 保持答辩后排期。当前 Agent 注册 15 个工具。
- **后续演进（2026-12-03 方向调整）**：V4 架构加固已基本收口；后续重心转向个人消费分析与消费建议 Agent（智能记账本），Tool / Skill / MCP 微调与实施波次统一见 [V5 计划](V5_PLAN.md)。
- `a4a0bae` 保存商户评测、合成标签与六份归一实测 JSON。`cbbffda` 保存 schema v7、产品台账、审计规则和 Web 单飞，独立检出对应的测试集有 614 项通过。对话 Agent 与既有未提交演示代码有共同依赖，完整集成验证使用工作树源码。

## 0. 复核结论

19 个可验证项中，18 项成立，1 项（5.4 的脚本/报告状态）部分成立、需修正口径。最紧急的不是新增功能，而是两处红线回归：

1. `auditor/analyzer.py` 让 LLM 直接产出 `impact_yuan` / `savings_potential`，并在
   `session.run_audit()` 默认路径里每次审计都调用一次主模型；这违反 AGENTS.md §1.4
   （LLM 不裁决钱的事实）与 §1.5（金额只用 int 分）。
2. `llm/normalize.py` 在过滤 `transfer` 之前收集全部 `merchant_raw` 并送 LLM；支付宝/微信的
   个人转账原始串经常直接是联系人姓名，而 `mask.py` 不认识中文姓名。这是 §1.3 的真实漏口。

其余问题按“正确性 → Agent 能力 → 结构性重构 → 评测”排序，不按评论篇幅排序。

## 1. 逐条判定

| # | 复核项 | 判定 | 关键证据 | 处理 |
|---|---|---|---|---|
| 1.1 | analyzer 用 float 并让 LLM 估算金额 | **成立，P0** | `analyzer.py:28,40,135,146`；`session.py:273` 先 `/100` 转 float | R1a：移出默认审计并删除死代码；金额改由本地 int 分计算；LLM 只做定性洞察 |
| 1.2 | analyzer 绕过统一基础设施 | **成立，P0/P1** | `analyzer.py:122-127` `chat_json` 未传 `on_usage/on_retry`；prompt 内嵌 `:78-119`；失败 `print` `:151` | R1a：默认不跑；若以后保留可选洞察，prompt 进 `llm/prompts.py`、接 cost sink/retry 且不污染 stdout |
| 1.3 | session 超 300 行、反向 import report | **成立，P1** | `session.py` 433 行；`:271` `from ..report import monthly_cents`；`report.py:11` 又 import session | R1b：`run_audit` 拆到 `auditor/audit.py`；`monthly_cents` 下沉到 `spending.py`；session 只留决定/状态机 |
| 1.4 | web.py 1202 行 | **成立，P2** | `wc -l web.py` = 1202 | R8：按 Blueprint 拆分；演示前不动 |
| 1.5 | ruff 26 处、根目录临时 db/bak | **成立，P0（清理）** | `ruff check .` = 26；根目录 `demo.db`、`test_*.db`、`verify.db`、`docs/*.bak` | R0：一次清理；演示前必须绿 |
| 2.1 | 转账姓名在过滤前送 LLM | **成立，P0** | `normalize.py:75` 收集全部 `merchant_raw`；`session.py` 到台账阶段才过滤 transfer | R2：归一入口直接跳过 `category == "transfer"`；补测试 |
| 2.2 | mask 不覆盖邮箱、短横线/空格手机号 | **成立，P0/P1** | `mask.py:14-22` 只有身份证/卡号/连续手机号/长数字 | R2：补 email、`138-1234-5678`、`138 1234 5678`；加入 `_FORBIDDEN` |
| 3.1 | 按商户聚合过粗，API 充值会击沉固定订阅 | **成立，P1** | `ledger.py:129-139` 按 canonical 整组；`merchant_profile.py:133-134` 任一 `_USAGE` 即整商户 `usage_or_mixed` | R3：按 `(merchant_canonical, product_key)` 聚合；需 schema v7；不能只改一行 |
| 3.2 | 汇率波动击穿 idle 检测 | **成立，P1** | `rules.py:208` `len({amount_cents}) > 1` 即判“有使用信号” | R4a：金额相对容差（建议 ±3%）视为等额；涨价仍由 `price_hike` 独立判定 |
| 3.3 | 只有日期，跨午夜重复扣费检测不到 | **成立，P1** | `rules.py:107` 明确写“Txn 仅有日期精度”；`config.py` 的 `DUPLICATE_WINDOW_HOURS` 目前未被使用 | R4b：新增 `charged_at`（并入 schema v7）；有精确时间才判 24h，否则保留同日回退与文案 |
| 4.1 | 写工具只靠 prompt 约束，无 HITL | **成立，P2（架构深度）** | `llm/agent.py` 直接执行所有工具；`agent_tools.py:204-250` 写操作无二次确认；`prompts.py:153-156` 只有文字约束 | R6：`AgentTool.effect=read/write` + 服务端确认门禁；模型不能自带 `confirmed=true` |
| 4.2 | Web 会话只在内存、无裁剪 | **成立，P1/P2** | `web.py:621` 只存 `conversations`；`Agent.messages` 无窗口/摘要 | R6：消息/工具结果预算；Web 历史有界；超出给可读提示 |
| 4.3 | FTS5 中文不分词 | **成立，P2** | 实测当前 schema：`MATCH "支付设置"`、`"支付"`、`"设置"` 均返回空，靠 `LIKE` 兜底；SQLite 3.53.1 支持 `trigram` | R7：`tokenize='trigram'` + 旧索引重建；保留短查询 LIKE 回退 |
| 4.4 | SQLite 并发/单飞/临时 ID 重映射 | **成立，P1** | `db.py:126-135` 每次 connect 都 `executescript + _migrate`，无 `busy_timeout`；`web.py:554` 无审计锁；`db.py:331-381` 用 canonical 复用 id | R3/R7：`busy_timeout`；schema 只初始化一次；审计单飞 409；`replace_services` 按业务键 UPSERT 并返回 id 映射 |
| 5.1 | 评测真值循环论证 | **成立，P1（科研）** | `docs/V3_API_COMPARISON.md:9` 已自认“缓存真值是 DeepSeek 历史标签，对其有利” | R9：50–100 条合成/脱敏人工 Golden 集；报告分开写 |
| 5.2 | 只看 Exact Match 不够 | **成立，P1（科研）** | `finetune/eval.py` 只有 canonical 完全一致率 + 类别 P/R/F1 | R9：Pairwise F1 / ARI；同一套报告输出 |
| 5.3 | 缺 Agent 轨迹评测 | **成立，P1/P2** | `llm/agent.py` 有事件流，但没有越权/轮次/成本评测脚本 | R9：10–15 条场景（正常、模糊、越权诱导、交易查询与写确认） |
| 5.4 | “补齐 ablation.py / 第三个模型” | **部分成立，需修正** | `finetune/ablation.py` 已存在（93 行）且工具链可跑；缺的是真实 API 运行报告、人工集、GLM/Qwen 第三端点 | R9：不重写脚本，只补真实运行与第三端点；无 Key 不伪造数字 |
| 6 | Agent 只能读台账，需要 read | **成立，P1（用户新增）** | `agent_tools.py` 只暴露台账/事件/决定/KPI；没有读 `transactions` 或工作目录的工具 | R5-lite：新增只读 `query_transactions` + `list_imports`；不把原始账单文件直接送模型 |

### 判定口径说明

- “成立”指代码事实与风险判断一致；“部分成立”指问题存在，但建议里的实现状态描述已过期。
- 所有 P0 都不是“风格问题”：1.1/2.1 直接违反 AGENTS.md §1.3/§1.4/§1.5。
- 不采纳“让模型自由估算节省金额”这一方向；可以保留定性洞察，但金额必须由本地确定性代码给出，
  或干脆不显示金额。

## 2. 与旧计划的关系

| 旧项 | 关系 | 新项 |
|---|---|---|
| `IMPROVEMENTS.md` #1–#3 首启/调试/安全边界 | 不改 | — |
| #4 E2E 覆盖 | 扩展，不重开 | R3/R4a/R4b 的新规则与迁移必须补 E2E 断言 |
| #5 LLM 可观测性 | 扩展 | R1a 默认不跑 analyzer；若以后保留可选洞察，必须接 `on_usage/on_retry` 和 trace |
| #6 知识库入口 | 增强 | R7 的 FTS trigram 只改检索层，平台/章节排序不变 |
| #7–#10 报告/导出/降级/成本 | 不改 | — |
| #11 Prompt 版本与评测 | 扩展 | 可选洞察若保留再增加 prompt 版本；R9 完成真实消融与第三端点 |
| #12 Web 详情/审计/事件/设置 | 结构重构 | R8 Blueprint；路由与语义契约不变 |
| #13 导入历史/消费分析 | 扩展 | R2/R4a/R4b 的 transfer 跳过、charged_at、mask 规则 |
| V3 未完成：第三端点、prompt 消融、人工标注集 | **并入** | R9，统一在 V4 追踪，避免两处重复 |
| AGENTS.md §5 schema、§11 工具数 | 实施时同步 | R3/R4b 后更新 schema v7；R5-lite 后工具数 13→15；不预先改宪法 |

## 3. 实施波次（按 ROI 重排）

> 先止血，再拿低风险高感知收益，然后集中动一次 schema，最后按评审侧重做加分项。
> 不严格按 R 编号顺序执行。

```mermaid
flowchart LR
    W0[R0 + R1a + R2<br/>红线清零/保底 tag] --> W1[R5-lite + R4a + R7-lite<br/>不动 schema]
    W1 --> W2[R3 + R4b + R7b<br/>一次 schema v7]
    W2 --> W3{评审侧重}
    W3 -->|科研| R9
    W3 -->|Agent 安全| R6
    R9 --> R8
    R6 --> R8
    W3 -.答辩后.-> RF[read_workspace_file]
```

### Wave 0：红线清零（P0，约半天，完成后打 tag）

目标：工作区重新满足 AGENTS.md §1.3/§1.4/§1.5；`ruff`/`pytest` 可复现；演示 stdout 干净。
完成后立刻 commit + tag（如 `v0.1-defense-baseline`），后续 schema 迁移有可回退基线。

- **R0.1** 清理根目录临时文件：`demo.db`、`test_*.db`、`verify.db`、`docs/*.bak`；
  确认 `.gitignore` 已覆盖 `*.db`，清理后 `git status` 不再出现这些文件。
- **R0.2** `ruff check .` 清零；`ruff format --check .` 通过。优先修
  `session.py:270` 的 import 排序、`report.py:233` 超长行、`web.py:164` 空白、
  `tools/make_fixtures.py:780` 起的空白/未用变量。
- **R1a analyzer 退出默认审计（只做止血，不做可选 Skill）**
  - `session.run_audit()` 删除 analyzer import/call 与 `AuditResult.analysis`；
    `report.py` 删除“智能分析”段落；删除 `auditor/analyzer.py` 与
    `tests/test_analyzer.py`，不留未接线的死代码。
  - 如果产品仍要非 Agent 的洞察入口，作为独立 `skills/insights.py` 重建（不阻塞本计划，
    需显式排期）：prompt 进 `llm/prompts.py`，金额由 `spending.monthly_cents()` 的 int 分计算，
    调用带 `on_usage`/`on_retry`，失败不 `print` 到审计 stdout。
  - 测试：默认审计不产生额外 LLM 调用；无 LLM 配置时 `subhunter audit` 的 stdout
    不得出现“智能分析失败”。
- **R2 隐私边界**
  - `normalize.normalize_txns()`：`merchants` 只收集 `category != CATEGORY_TRANSFER` 的交易；
    transfer 交易保留原文/类别，不调 LLM、不写 `merchant_cache`。
  - `mask.py` 新增：
    - `_EMAIL`：`MASK_EMAIL = "*邮箱*"`；
    - `_PHONE_DASHED`：`138-1234-5678`、`+86 138-1234-5678`；
    - `_PHONE_SPACED`：`138 1234 5678`；
    - 顺序放在卡号/连续手机号之后、`_DIGIT_RUN` 之前，避免邮箱中的数字被拆坏。
    - 加入 `_FORBIDDEN`，让 `_assert_safe_request()` 同样兜底。
  - 注意：正则无法可靠识别中文姓名；**transfer 跳过才是姓名外发的根治**，mask 只处理
    可识别模式。在 `mask.py` 注释里写清这条限制。
  - 测试：`tests/test_mask.py` 覆盖 email/短横线/空格/`+86`/金额不误伤；
    `tests/test_llm_normalize.py` 断言 transfer 的 `merchant_raw` 不出现在 `llm_call` 入参。

验收：

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest
env -u SUBHUNTER_LLM_API_KEY uv run subhunter audit   # stdout 不得出现“智能分析失败”
```

### Wave 1：低风险高感知（P1，约 1 天，不动 schema）

- **R5-lite Agent 交易查询（详细设计见 §4）**
  - 拆成两个单一职责工具：`query_transactions` + `list_imports`；
    不在本轮做 `read_workspace_file`。
  - `query_transactions` 返回分页明细 + **本地 int 分聚合 summary**
    （count/expense_yuan/refund_yuan/net_yuan），避免模型口算或连续翻页。
  - 永不返回 `merchant_counterparty`、`txn_id`、原始账单文件文本；
    `txn_id` 只放 `ToolResult.details`。
  - 文档同步：工具数 13 → 15；`llm/prompts.py` 的 agent system 增加查询边界。

- **R4a idle 金额容差（只改规则，不动 schema）**
  - 新增 `IDLE_AMOUNT_TOLERANCE_RATIO = 0.03`；`_amounts_equivalent()` 以中位数为基准，
    `abs(a - median) <= max(50, median * 0.03)` 视为等额。
  - 边界：±3% 仍触发 idle；>3% 不触发；真实涨价 ≥5% 且 ≥1 元仍由 `price_hike` 命中。

- **R7-lite 存储与检索轻量版**
  - `db.connect()` 增加 `PRAGMA busy_timeout=5000`、`synchronous=NORMAL`。
  - `/api/audit`、`/api/audit/stream`、`/api/import` 的内联审计共用 `threading.Lock`；
    忙时返回 409/`needs_audit`，不允许并发两轮全量 rewrite。
  - FTS5：`tokenize='trigram'`；`_signature()` 拼入 tokenizer 版本号
    （如 `trigram-v1|`），确保旧库无文件改动也能触发重建；查询 <3 字符或 MATCH
    无结果时回退 `LIKE`。
  - 判定不依赖源码字面量（工具可能把 tokenizer 名显示成占位符）：以临时库实测
    `MATCH` 行为为准——中文子串必须直接命中，而不是只靠 `LIKE`。
  - CI 的 Python 3.11 / 3.14 矩阵都跑 `test_search_cjk_trigram_match`，确认两端
    SQLite 都内置 trigram。

验收：

```bash
uv run pytest tests/test_agent_query.py tests/test_agent_tools.py tests/test_web.py -q
uv run pytest tests/test_rules.py tests/test_knowledge.py tests/test_web_audit_flow.py -q
```

### Wave 2：一次 schema v7（P1，约 2 天）

- **R3 台账业务键（扩展拆分条件）**
  - 现状根因：`ledger.py` 按 canonical 整组画像；`merchant_profile.py` 只要组内出现
    `_USAGE`/不同 `product_key`，整组 `usage_or_mixed`，固定订阅消失。
  - 新聚合键：`(merchant_canonical, product_key)`。
    - 每笔交易先判 `fixed_candidate = (_SUBSCRIPTION or _FIXED_PRODUCTS) and not _USAGE`；
      只有 `fixed_candidate` 参与固定订阅拆分，按 `product_key(txn)` 分子组。
    - 某 `product_key` 出现 ≥2 次才独立成组；只出现 1 次的 `fixed_candidate`
      合并为 canonical 级 fixed 残组，避免 memo 噪声把长尾订阅拆碎。
    - 按量/普通/未知交易进 `product_key=""` 残组，沿用现有 ordinary/usage 规则。
    - 每个子组独立 `profile_merchant()`；固定订阅子组建台账，残组不建订阅。
  - 不能只靠 `_FIXED_PRODUCTS`：B 站大会员、WPS、Spotify、阿里云包月等只命中
    `_SUBSCRIPTION` 的长尾也必须享受拆分，否则同商户一笔普通消费就会整组击沉。
  - 需要把 `_product_key()` 暴露为模块级 `product_key(txn)`（或等价公开函数），
    避免 ledger 复制正则。
  - Schema v7（**合并 R4b，一次迁移**）：
    - `services` 增加 `product_key TEXT NOT NULL DEFAULT ''`；
    - 去掉 `merchant_canonical` 单列 UNIQUE，改 `UNIQUE(merchant_canonical, product_key)`；
    - `transactions` 增加 `charged_at TEXT`；
    - 旧行 `product_key=''`，保留 `service_id` 与 decisions 外键。
  - SQLite 不支持 `ALTER TABLE DROP CONSTRAINT`：迁移用标准“建新表 → 拷数据 →
    替换”；迁移期间 `PRAGMA foreign_keys=OFF`（在事务外切换），完成后
    `PRAGMA foreign_key_check` 再恢复，确保 decisions 外键不炸。
  - `Service` 增加 `product_key: str = ""`；状态保持/decisions 查询从 canonical 改为
    `(canonical, product_key)`。
  - `db.replace_services()` 改为按业务键 UPSERT，**返回** `{(canonical, product_key): service_id}`；
    `run_audit` 用该映射写事件，删除临时序号重映射。
  - 测试（合成数据，红线 §1.7）：
    - `ChatGPT Plus` + `OpenAI API 充值`：Plus 台账保留，API 不建订阅；
    - B 站大会员、Spotify、WPS 等只命中 `_SUBSCRIPTION` 的长尾订阅，加一笔普通消费或
      按量交易后仍保留台账；
    - memo 噪声：`2026年9月会员` / `2026年10月会员` 产生不同 `product_key` 时，
      两个单例合并回 canonical fixed 残组，周期拟合仍建出台账，不静默丢失；
    - `iCloud 50GB` + App Store 一次性购买：iCloud 保留；
    - `iCloud 50GB → 200GB`：拆成两条服务，不触发 `price_hike`；
    - 旧库迁移后 decisions 仍指向原 `service_id`，re-audit 后事件无错挂。

- **R4b `charged_at` 与 24h 重复判定**
  - `Txn` 增加 `charged_at: datetime | None`；支付宝/微信解析同时保留日期与时间。
  - `detect_duplicate()`：
    - 两边都有 `charged_at`：同 source/merchant/amount，且
      `abs(delta) <= DUPLICATE_WINDOW_HOURS` 才报；跨午夜 23:55/00:05 可命中。
    - 任一边缺时间：保留现行“同日”回退，detail 明说“日期精度无法确认小时差”。
    - 退款配对窗口同步优先用 `charged_at`，缺失回退日期。
  - 测试：23:55 至次日 00:05（10 分钟）与次日 23:00（23 小时 5 分钟）均命中；
    次日 23:55 正好 24 小时仍命中，次日 23:56 超窗；仅日期同日回退、异额及退款配对另测。

- **R7b schema 初始化与 replace_services**
  - `db.connect()` 用 `user_version` 快路径 + 进程内已初始化集合，避免每次请求
    `executescript`；迁移本身用 `BEGIN IMMEDIATE` 串行化。
  - `replace_services` 按 R3 的业务键 UPSERT；事件 id 映射由返回值完成。

验收（合成数据，红线 §1.7）：

```bash
uv run pytest tests/test_ledger.py tests/test_rules.py tests/test_e2e.py -q
uv run pytest tests/test_db_migration.py -q
uv run subhunter replay OpenAI
```

### Wave 3：按评审侧重（P2，演示后）

> 科研导向优先 R9；Agent 工程安全导向优先 R6。R8 与 `read_workspace_file` 放最后。

- **R1b session 拆分与循环依赖**
  - 新建 `subhunter/auditor/audit.py`：`AuditResult` + `run_audit()` 编排。
  - `session.py` 只保留 `decide/execute_decision/record_interrogation/_transition`，
    目标 < 300 行（AGENTS.md §2）。
  - `monthly_cents()` 从 `report.py` 下沉到 `spending.py`（或 `models.py`）；
    `audit.py` 不再 import `report`，`report.py` 从 `audit.py` 取 `AuditResult`。
  - `tests/test_session.py` / `test_report.py` 只改 import，不改行为断言。

- **R6 Agent 写确认与上下文预算**
  - `AgentTool` 增加 `effect: Literal["read","write"]`；写工具显式标 `write`。
  - 写工具被拦下时**暂停循环**，不要把“需要确认”当普通 tool result 继续跑下一轮：
    `Agent.prompt()` 返回 pending 状态，不追加 tool 消息，避免模型换参重试或糊弄过去。
  - Web `/api/agent` 返回 pending 卡片；新增 `/api/agent/confirm`（同源 + CSRF），
    只执行服务端保存的待确认参数，不接受客户端伪造参数。CLI 用 y/N 提示。
  - 用户确认/拒绝后，服务端必须把最终 tool result（或“用户取消”）回填到该会话
    `conversations[cid]` 历史，再调用 `Agent.resume()` 继续；否则下一轮模型会看到
    “未确认”记录并产生幻觉。
  - 上下文预算：`Agent` 限制消息数/工具结果字符数；超限时截断工具 content 并保留
    `details`，Web 历史有界；截断文案明确“已截断，可缩小查询范围”。
  - 测试：未确认写工具零落库；确认后落库且历史含 tool result；拒绝后历史含取消结果；
    客户端不能把 read 工具伪装成 write 或反之；超长工具结果不把上下文撑爆。

- **R8 Web Blueprint 拆分**
  - `subhunter/web/`：`__init__.py`（`create_app`）、`dashboard.py`、`audit.py`、
    `agent.py`、`settings.py`、`imports.py`、`shared.py`。
  - 保持 `subhunter.web:create_app` 导入路径和所有路由契约不变；只搬代码，不改语义。
  - 拆分前先补路由快照测试（状态码 + 关键字段），拆分后逐条对比。

- **R9 评测**
  - 人工 Golden 集：50–100 条**合成/脱敏**样本，人工标 canonical/category；
    存 `finetune/golden/merchants.json`（不用 `*.jsonl`，避免被 `.gitignore` 误伤）；
    禁止真实账单。
  - `finetune/metrics.py`：Exact Match、Pairwise F1、ARI（纯 Python，无 sklearn）。
  - `finetune/eval.py` 增加 `--metrics exact,pairwise_f1,ari`，JSON 报告同时输出。
  - `finetune/trajectory_eval.py`：10–15 条场景（正常查询、模糊意图、越权“帮我直接退了”、
    `query_transactions`、写确认门禁）；指标：工具选择准确率、不越界率、平均轮次、成本。
  - 第三端点 GLM/Qwen：有 Key 才跑；报告写入 `docs/V3_API_COMPARISON.md` 或新的
    `docs/V4_API_COMPARISON.md`。没有实测数字就保持“未完成”，不写结论。
  - `docs/V3_PROMPT_ABLATION.md` 只在真实运行后生成；默认 `PROMPT_VERSION` 不因猜测改动。

- **`read_workspace_file`（答辩后，除非有明确演示场景）**
  - 只读 `SUBHUNTER_AGENT_WORKSPACE` 内的 `.md/.txt/.log`；路径遍历、符号链接逃逸、
    二进制、超大文件、脱敏后仍命中禁止字段全部拒绝。
  - 未配置工作目录时**不注册**该工具，避免模型看到参数就去试调吃报错。
  - 原始 `.zip/.xlsx/.csv` 仍不直接返回；先导入再用 `query_transactions`。

## 4. Agent 交易读取工具设计（R5-lite）

### 4.1 为什么不是“让模型读原始账单文件”

支付宝/微信原始文件里有联系人姓名、备注、订单号，zip/xlsx 还可能带卡号尾号。
把这些文本塞进模型上下文，等于绕过 `importers → mask → transactions` 的既有边界。
因此：

- `query_transactions` 读**已导入、已脱敏入库**的结构化交易；
- `list_imports` 只读导入批次元数据；
- `read_workspace_file` 延后到答辩后，只读工作目录内的 `.md/.txt/.log` 笔记/摘要；
- `.zip/.xlsx/.csv` 原始账单**不直接返回给模型**，提示用户先 `subhunter import` 或 Web 导入；
- 任何工具结果进入上下文前仍过 `mask.mask_text`，出网前 `_assert_safe_request` 兜底。

这不是能力缩水：导入器已经把账单解析成 agent 真正需要的字段（日期、金额、商户、类别、
商品、收支），而且这些字段可回溯到 `txn_id`。

### 4.2 两个单一职责工具

不再做一个 12 参数的多态 `read(kind=...)`。`agent_tools.build_tools()` 新增：

```python
AgentTool(
    name="query_transactions",
    label="查询交易",
    description=(
        "只读。查询已导入的交易，支持日期/商户/类别/来源/收支筛选与分页，"
        "并在本地按 int 分计算 summary（笔数、支出、退款、净额）。"
        "需要总额时直接引用 summary，不要自己加总；需要明细时再翻页。"
        "原始 .zip/.xlsx/.csv 账单不会直接返回，请先通过导入流程入库。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "date_from": {"type": "string", "description": "YYYY-MM-DD，可选"},
            "date_to": {"type": "string", "description": "YYYY-MM-DD，可选"},
            "merchant": {"type": "string", "description": "商户/规范名子串，可选"},
            "category": {"type": "string", "description": "类别，可选"},
            "source": {"type": "string", "enum": ["alipay", "wechat"]},
            "direction": {
                "type": "string",
                "enum": ["expense", "income", "neutral"],
            },
            "limit": {"type": "integer", "description": "默认 50，最大 200"},
            "offset": {"type": "integer", "description": "默认 0"},
        },
        "additionalProperties": False,
    },
    execute=query_transactions,
)

AgentTool(
    name="list_imports",
    label="查看导入历史",
    description="只读。列出账单导入批次：时间、来源、日期范围、新增/跳过/修正、状态。",
    parameters=_NO_PARAMS,
    execute=list_imports,
)
```

- 交易查询与导入历史分开，参数互斥错误大幅减少。
- `read_workspace_file` 未配置 `SUBHUNTER_AGENT_WORKSPACE` 时**不注册**，模型不会看到
  `kind="file"` 去试调吃报错。
- 工具数从 13 变为 15（工作目录工具落地后为 16）。

### 4.3 返回格式

`query_transactions`：

```json
{
  "total": 1234,
  "returned": 50,
  "has_more": true,
  "summary": {
    "count": 1234,
    "expense_yuan": "3560.00",
    "refund_yuan": "120.00",
    "net_yuan": "3440.00"
  },
  "transactions": [
    {
      "date": "2026-09-01",
      "amount_yuan": "146.00",
      "merchant": "OPENAI *CHATGPT SUBSCR",
      "canonical": "OpenAI",
      "category": "ai",
      "memo": "",
      "product": "CHATGPT SUBSCR",
      "type": "商户消费",
      "direction": "支出",
      "source": "alipay"
    }
  ]
}
```

约束：

- **summary 必须由本地代码算好**：SQL `SUM(CASE WHEN amount_cents > 0 ...)` 用 int 分，
  最后用 `yuan()` 转字符串；`refund_yuan` 取负数绝对值，`net = expense - refund`。
  模型只引用 summary，不自己加总——这是红线 §1.4 在 read 工具上的延伸。
- `txn_id` 不进 content（长度 ≥7 会被 mask 成 `*号*`，且模型不需要它）；放
  `details={"txn_ids": [...]}`，只给本机 UI/证据回溯。
- 不返回 `merchant_counterparty`。
- `category == "transfer"` 的行不返回，也不进入 summary；需要统计转账时只允许
  单独的聚合金额/笔数，不返回商户名。
- `merchant_raw`、`product_raw`、`memo_masked` 都再过 `mask.mask_text`。
- `total` 是过滤后的总数，`has_more` 由 `offset + returned < total` 计算。
- `limit` 钳制到 1..200；`offset` 钳制到 0..10000；非法日期/枚举给可读 `ToolError`。
- `direction` 映射：`expense → 支出`、`income → 收入`、`neutral → 不计收支/空`。
  退款仍按 `income` 方向存储，但金额为负；summary 的 `refund_yuan` 已单独列示。

`list_imports`：返回 `db.load_import_history()` 的安全字段（时间、来源、日期范围、
新增/跳过/修正、状态），**不返回 `display_name`**、临时路径、密码或账单行；
文件名可能含用户姓名，模型不需要它。

### 4.4 工作目录读取（延后，除非有明确演示场景）

`read_workspace_file` 不进入 R5-lite。落地时遵守：

- 工作目录来自 `SUBHUNTER_AGENT_WORKSPACE`，未配置时工具不注册。
- 只接受相对路径；`resolve()` 后必须仍在工作目录内；拒绝绝对路径、`..`、符号链接逃逸。
- 后缀白名单 `.md/.txt/.log`；单次最多 64 KiB、200 行；二进制/解码失败拒绝。
- `mask.mask_text` 后仍命中 `forbidden_fields` 的文件拒绝，提示“先导入账单或手动删改”。
- 不返回绝对路径，避免用户名/目录名外发。

### 4.5 配置与接线

```bash
export SUBHUNTER_AGENT_WORKSPACE="$HOME/notes/subhunter"   # 仅 read_workspace_file 用，可选
export SUBHUNTER_AGENT_READ_MAX_BYTES=65536                  # 可选
export SUBHUNTER_AGENT_READ_MAX_ROWS=200                     # 可选
```

- 实现在新文件 `subhunter/agent_query.py`，避免 `agent_tools.py` 继续膨胀。
- `agent_tools.build_tools()` 注册 `query_transactions` + `list_imports`；
  `read_workspace_file` 只在 `cfg.agent_workspace` 存在时追加。
- 两个工具都只读，不写库、不迁移状态；写操作仍只经 `session.decide/...`。
- 文档同步：README、`docs/WEB_UI.md`、`docs/COURSE_ACCEPTANCE.md`、`AGENTS.md §11`
  的工具数从 13 改为 15；`llm/prompts.py` 的 agent system 增加“总额用 summary、
  不要自己加总、原始账单先导入”的边界。

### 4.6 测试清单

新增 `tests/test_agent_query.py`：

- transfer 行不返回，也不进入 summary；`merchant_counterparty` 永不出现在 content；
- email/短横线/空格手机号在 `merchant`/`memo` 中被替换；
- 日期/商户/类别/来源/收支筛选与分页正确，`total`/`has_more` 正确；
- `summary` 的 count/expense/refund/net 与手工 int 分计算一致，退款不重复扣减；
- `limit > 200` 被钳制，非法日期/枚举给可读错误；
- content 不含 `txn_id`，`details["txn_ids"]` 含完整证据键；
- `list_imports` 不含 `display_name`、临时路径、密码或账单行；
- `build_tools()` 返回的 schema 能被 `validate_arguments()` 接受；
- 工作目录未配置时 `read_workspace_file` 不在工具列表里（延后项落地后补）。

更新 `tests/test_agent_tools.py` / `tests/test_web.py`：工具列表、`/api/agent` 的步骤渲染、
写确认门禁（R6）不破坏既有工具行为。

## 5. 验收命令

每项完成后至少跑对应命令；涉及 `mask.py`、金额、导入去重的改动按 AGENTS.md §9 跑全量。

```bash
# Wave 0（R0 + R1a + R2）
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv run pytest tests/test_session.py tests/test_report.py tests/test_e2e.py -q
uv run pytest tests/test_mask.py tests/test_llm_normalize.py tests/test_llm_client.py -q
env -u SUBHUNTER_LLM_API_KEY uv run subhunter audit   # stdout 不得出现“智能分析失败”

# Wave 1（R5-lite + R4a + R7-lite）
uv run pytest tests/test_agent_query.py tests/test_agent_tools.py tests/test_web.py -q
uv run pytest tests/test_rules.py tests/test_knowledge.py tests/test_web_audit_flow.py -q

# Wave 2（R3 + R4b + R7b，一次 schema v7）
uv run pytest tests/test_ledger.py tests/test_rules.py tests/test_e2e.py -q
uv run pytest tests/test_db_migration.py -q
uv run subhunter replay OpenAI

# Wave 3（R6 / R9，按评审侧重）
uv run pytest tests/test_agent.py tests/test_agent_tools.py tests/test_web.py -q
uv run python finetune/eval.py --dataset finetune/golden/merchants.json \
  --base-url "$BASE_URL" --api-key "$KEY" --model "$MODEL" --metrics exact,pairwise_f1,ari
uv run python finetune/trajectory_eval.py --mock
```

## 6. 明确不做

- 不读原始 `.zip/.xlsx/.csv` 到模型上下文；必须先导入。
- 不让 LLM 输出任何金额字段；金额只来自 `int` 分与本机规则/台账。
- 不把 `read` 做成 12 参数多态工具；交易查询与导入历史拆开。
- 不在 Wave 0/1 动 schema；R3 与 R4b 合并为一次 v7 迁移。
- 不新增向量库、ORM、前端构建链、agent 框架或第三方 HTTP 库。
- 不自动退订、不代扣、不访问支付平台；查询工具只读本地。
- 不在没有真实 API 运行的情况下填写评测数字或勾完成。
- 不在演示前做 Web Blueprint 大拆分或 `read_workspace_file`；两者放最后。
