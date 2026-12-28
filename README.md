# subhunter

**本地优先的个人消费分析与消费建议 Agent（智能记账本）。**

导入支付宝 / 微信手动导出的账单文件，在本地完成脱敏清洗、自动分类与确定性多维统计（月度收支结构、环比归因、异常消费检测、预算进度与目标复盘），并由对话 Agent 自主编排本地工具、长期记忆与知识库，回答「钱花哪了」并给出可执行的节流与预算建议。原有订阅审计能力（台账拟合、续费日历、退订追踪与挽回金额）保留为次级兼容模式（Legacy）。

---

## 核心原则

- **只读手动导出文件**：仅解析用户导出的支付宝 / 微信账单（`.zip` / `.xlsx` / `.csv`），永不爬取平台、永不模拟登录、不接入支付接口。
- **不碰资金、不做理财建议**：不代扣、不代退订、不代退款，不提供股票、基金、理财或借贷建议。
- **确定性算账，证据可回溯**：金额统一按 `int` 分计算，统计、环比、预算与异动一律由本地纯函数判定并附交易证据 ID；LLM 仅负责商户归一、多步编排与解释建议。
- **隐私守门与写前确认（HITL）**：所有出网请求经 `mask.py` 与 `_assert_safe_request()` 双重校验，个人转账跳过归一；Agent 所有写库操作须经服务端 Diff 预览与人工确认。

---

## 核心特性

- **幂等导入与隐私脱敏**：支持支付宝/微信密码 ZIP、XLSX 与 CSV，按 `(source, txn_id)` 去重；自动排除内部转账与无效收支，独立退款按负数冲减。
- **确定性消费引擎**：月度 10 类消费汇总、跨月环比上涨归因、三类异常检测（单笔大额离群 / 高频小额 / 24h 疑似重复扣款）、月度总/分类预算进度与消费目标自动复盘。
- **可控对话 Agent + Skill Playbook**：OpenAI 兼容 `tools` 协议自研循环，内置 14 个核心业务工具 + 4 个声明式 Skill（`/monthly_review`、`/budget_coach`、`/anomaly_explain`、`/export_guide`），按需加载 SOP，写操作强制暂停等待人工确认。
- **本地记忆与 FTS5 知识库**：SQLite 单文件存储（Schema v9：预算、用户分类纠错记忆、消费目标、脱敏会话历史、商户归一缓存）；本地 Markdown 知识库经 SQLite FTS5 检索，输出恒带 `[来源: ...]` 引用。
- **零构建 Web UI + TUI + CLI**：Flask Web 工作台提供交互式趋势图、分类环形图、交易明细行内改分类与右侧可折叠 AI 顾问抽屉（原生 CSS/JS + 纯 SVG，无构建链、无外部 CDN）；未配置 LLM 时统计与确定性规则仍可完全离线运行。

---

## 快速开始

### 1. 安装（Python ≥ 3.11）

```bash
# 推荐（含 Web UI）
uv sync --extra web

# 或使用 pip
pip install -e ".[web]"
```

### 2. 配置 LLM（可选，未配置可离线使用本地统计与规则）

支持任意 OpenAI 兼容接口（DeepSeek / 智谱 GLM / Qwen / Kimi / 本地 Ollama），可通过环境变量配置，或启动 Web UI 后在「设置」页管理：

```bash
export SUBHUNTER_LLM_BASE_URL="https://api.deepseek.com/v1"
export SUBHUNTER_LLM_API_KEY="your-api-key"
export SUBHUNTER_LLM_MODEL="deepseek-flash"
export SUBHUNTER_LLM_MODEL_CHEAP="deepseek-flash"
```

### 3. 导入账单并开始使用

```bash
# 导入支付宝或微信导出的账单（密码 zip 附带 --password）
subhunter import 账单.zip --password 解压密码

# 查看月度消费总览 / 运行月度消费体检
subhunter summary
subhunter summary --review

# 查看或设置月度总预算 / 分类预算
subhunter budget --set 3000
subhunter budget --set 800 --category food

# 启动个人消费顾问对话（无参数进入多轮交互）
subhunter agent "本月钱主要花在哪了？"

# 启动本地 Web 工作台（默认 http://127.0.0.1:5000）
subhunter serve

# 或启动终端 TUI 仪表盘
subhunter
```

### 4. 使用合成账单离线体验（无需真实账单与 API Key）

```bash
python tools/make_fixtures.py fixtures/demo --demo-only
(
  export SUBHUNTER_DB_PATH="$PWD/fixtures/demo/demo.db"
  export XDG_CONFIG_HOME="$PWD/fixtures/demo/config"
  unset SUBHUNTER_LLM_BASE_URL SUBHUNTER_LLM_API_KEY SUBHUNTER_LLM_MODEL SUBHUNTER_LLM_MODEL_CHEAP
  subhunter import fixtures/demo/demo_wechat_2026_10.csv
  subhunter summary --month 2026-10
  subhunter serve
)
```

---

## 账单导出指引

- **支付宝**：支付宝 App → 我的 → 账单 → 右上角「…」→ 开具交易流水证明 → 邮箱领取密码 ZIP（解压密码见「开具记录」），详见 [knowledge/alipay.md](knowledge/alipay.md#账单导出)。
- **微信**：微信 → 我 → 服务 → 钱包 → 账单 → 右上角「…」→ 下载账单（用于个人对账）→ 邮箱领取密码 ZIP，详见 [knowledge/wechat.md](knowledge/wechat.md#账单导出)。
- **App Store**：仅提供购买记录查看与退订路径，不支持批量导入，详见 [knowledge/apple.md](knowledge/apple.md#账单导出)。

---

## 常用命令

| 命令 | 说明 |
| --- | --- |
| `subhunter import <file\|dir> [--password 密码]` | 幂等导入支付宝 / 微信账单（`.zip` / `.xlsx` / `.csv`） |
| `subhunter summary [--month YYYY-MM] [--review]` | 月度消费总览（结构、环比、异动、预算与目标）；`--review` 走体检技能 |
| `subhunter budget [--month YYYY-MM] [--set 金额] [--category 分类]` | 查看或设定月度总预算与分类预算 |
| `subhunter agent ["问题"] [--profile spending\|legacy_subscription]` | 个人消费顾问对话（支持切换 Legacy 订阅审计工具集） |
| `subhunter skill list` | 查看声明式 Skill Playbooks 与本地技能注册表 |
| `subhunter serve [--port 5000] [--host 127.0.0.1]` | 启动本地 Web UI（默认仅绑定回环地址） |
| `subhunter cost [--month YYYY-MM]` | 查看本机 LLM Token 用量与估算成本 |
| `subhunter export --csv services.csv [--table transactions]` | 导出 UTF-8 BOM CSV（Excel 直接打开） |
| `subhunter inspect [--cache]` / `subhunter llm-trace [on\|off]` | 只读排查本地数据库状态与脱敏 LLM 调用追踪 |

> Legacy 订阅审计兼容命令（`audit` / `today` / `actions` / `decide` / `resolve` / `guide` / `appeal` / `interrogate` / `monthly` / `check` / `dismiss` / `replay`）继续保留，可通过 `subhunter --help` 查看完整用法。

---

## 项目结构

```text
subhunter/
├── cli.py                  # CLI 入口
├── web/                    # 模块化 Flask Blueprint（dashboard / transactions / agent / settings / legacy）
├── static/  templates/     # 零构建原生前端资源与 Jinja2 模板
├── tui/                    # Textual TUI 仪表盘
├── importers/              # 支付宝 / 微信账单解析器
├── mask.py                 # 隐私脱敏守门
├── spending.py             # 全量非转账净消费汇总与分类解析
├── spending_rules.py       # 环比、预算、异常检测与消费目标纯函数引擎
├── llm/                    # OpenAI 兼容客户端、安全断言、商户归一与 Agent 循环
├── agent_tools.py          # Agent 业务工具集与服务端 HITL Diff Preview
├── skills/                 # 声明式 playbooks/*/SKILL.md 与离线技能执行器
├── knowledge.py            # 本地 Markdown FTS5 知识库检索
├── knowledge_tools.py      # 可选受控只读外部上下文与 MCP 客户端（默认关闭）
├── db.py  models.py        # SQLite Schema v9 存储与数据模型
└── ledger.py  auditor/     # Legacy 订阅台账拟合、规则与状态机
knowledge/                  # 预算、分类与各平台导出/退订本地知识库
finetune/                   # 合成评测集、Prompt 消融与 Agent 轨迹评测工具链
tools/                      # 合成账单生成器与验收脚本
tests/                      # 单元测试与端到端测试（纯合成数据）
```

---

## 开发与测试

```bash
# 代码检查与格式校验
ruff check . && ruff format --check .

# 全量测试（纯合成数据，不发真实网络请求）
pytest

# Agent 离线轨迹评测（默认 spending 15 场景）
python finetune/trajectory_eval.py --mock
```

本地数据库默认位于 `~/.local/share/subhunter/subhunter.db`，配置文件位于 `~/.config/subhunter/`，与源码目录隔离；真实账单（`*.csv` / `*.zip` / `*.xlsx`）、数据库与 `.env` 均已由 `.gitignore` 拦截。

---

## 相关文档

- [项目规范与架构说明（AGENTS.md）](AGENTS.md)
- [Web UI 使用指南与路由说明](docs/WEB_UI.md)
- [LLM 单价快照与成本估算口径](docs/PRICING.md)
- [V5 / V5.1 消费分析与 Agent Harness 设计](docs/V5_PLAN.md)
- [V5.1 消费分类与轨迹评测报告](docs/V5_EVALUATION.md)
- [Prompt 消融与双端点评测报告](docs/V3_PROMPT_ABLATION.md)
- [Agent 轨迹评测对比（agent-v2 vs agent-v3）](docs/V4_R9_EVALUATION.md)

## License

MIT
