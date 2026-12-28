# Web UI 使用指南

## 安装 Web 依赖

```bash
# 使用 uv（推荐）
uv sync --extra web

# 或使用 pip
pip install -e ".[web]"
```

## 启动 Web UI

```bash
subhunter serve

# 自定义端口和地址
subhunter serve --host 0.0.0.0 --port 8080
```

启动后访问：http://127.0.0.1:5000

> 默认只绑定 `127.0.0.1`，且写接口没有认证。改为 `--host 0.0.0.0` 暴露到局域网前，
> 必须先加访问控制（反向代理认证 / 令牌），否则同网段任何人都能导入或改决定。

本机设置页支持命名 LLM 配置：每组保存名称、端点、主模型、归一模型和 API Key，
下拉列表显示名称、`sk-*******` 加末四位的脱敏文本及当前启用状态；页面和接口不会返回完整密钥。
长度不足五个字符的密钥仅显示固定星号。环境变量中的密钥也只显示脱敏文本，
非空环境变量逐字段优先于本机文件，页面同时说明覆盖字段和当前实际生效的端点、模型。

配置原子保存到 `~/.config/subhunter/llm.json`（或 `$XDG_CONFIG_HOME/subhunter/llm.json`），
文件权限 600、目录权限 700；这是访问控制，文件中的密钥未加密，页面星号仅为脱敏。
旧版单密钥文件读取时作为「默认配置」兼容使用，下次保存时迁移为命名配置。
空密钥保留所选配置原值，新建配置不会继承其他配置的密钥；重复提交相同内容复用已有配置。
点击启用时整组切换端点、模型和密钥。清除只移除所选配置的密钥并启用该组，
保留名称、端点和模型；删除移除整组，删除当前组后启用首个剩余组，无剩余时不再使用本机密钥。
清除和删除均不影响环境变量。保存后后续 Web 审计即生效，CLI/TUI 新进程同样读取。
绑定非回环地址时密钥管理禁用；设置接口还要求页面 CSRF token。

「保存并测试连接」先保存表单，再用当前实际生效配置发送一条不含账单的请求。
测试状态持久保留成功/失败、时间及标准错误类别（认证、限流、服务端、网络、超时、响应或配置），
不记录上游异常文本；修改端点、模型或密钥后旧结果失效。环境覆盖配置的测试结果单独保存，
不会被误标为本机配置的成功；环境覆盖内容变化后需重新测试。

## 功能概览（V5.1 个人智能记账本 + AI Copilot 工作台）

### 1. 消费总览仪表盘（`/`）
- **顶栏核心指标与精简导航**：展示最新有数据月净支出与预算剩余/超支状态胶囊；主导航精简为 **总览 (`/`) / 明细 (`/transactions`) / 顾问 (`/agent`) / 导入 (`/imports`) / 设置 (`/settings`)**，右侧提供「账单商户 + 本地知识库」双段快速检索、「导入账单」统一模态框、「AI 顾问」右侧抽屉及深浅主题切换。
- **交互式消费趋势与分类 Donut 环形图**：近 6 月柱线 SVG 支持悬停提示与点击柱/点切换月份；分类占比 Donut 环形图与排行表悬停联动，点击任意分类、Top 商户或“待细化归类 N 笔”均一键下钻到 `/transactions`。
- **预算与消费目标（无刷新局部更新）**：采用克制的财务语义色（正常绿 / 预警琥珀 / 超支红），支持新增/删除预算、勾选每月默认模板、一键标记消费目标已达成或放弃，并支持拉起 Copilot 抽屉按 `/budget_coach` 规划预算。
- **消费异动与环比提醒**：高亮环比显著上涨与三类异常消费，每条支持点击下钻明细或带上下文点击「问顾问」。
- **Legacy 订阅审计面板**：原订阅台账、待办决定、风险卡片与 ROI 看板收纳于页面底部折叠区，完整保留向后兼容。

### 2. 交易明细与行内改分类（`/transactions`）
- 支持按月份、日期区间、消费分类、商户关键词、账单来源、金额区间、排序与“包含内部转账”组合筛选并分页。
- 每一行内置分类下拉选择器，选中新分类立即调用 `POST /api/categories/override` 保存个人纠错规则并回刷历史非转账交易；页面底部提供「我的个人分类规则」列表并支持一键删除。

### 3. 统一导入模态框（零 `prompt()` / `alert()`）
- 点击顶栏「导入账单」或将文件拖入页面弹出导入模态框：自动识别 `.zip` 展开带显示/隐藏开关的密码输入框，内置支付宝/微信三步导出指引折叠面板；上传后流式执行 V5 消费分类归一（`/api/normalize/stream`），完成后自动无刷新同步首页图表与顶栏指标，并给出「让 AI 顾问做本月体检」按钮。

### 4. AI 消费顾问（全屏 `/agent` 与右侧可折叠 Copilot 抽屉）
- 双入口共用实时 SSE 事件流（`/api/agent/stream` & `/api/agent/confirm/stream`）：展示实时折叠工具时间线与耗时 ms、4 大声明式 Skill 快捷药丸与 `/slash` 补全、纯 DOM 安全 Markdown 渲染（零 `innerHTML`）、人类可读 HITL Diff 确认卡、可展开的本机证据交易表，以及 SQLite 轻量会话历史（刷新/重启不丢）。
- 当用户在抽屉内通过 HITL 确认写入预算、分类纠错或消费目标后，左侧看板自动无刷新同步。


## API 路由说明

| 路由 | 方法 | 功能 |
|------|------|------|
| `/` | GET | 个人消费分析主工作台（交互式近 6 月趋势柱线、分类 Donut、预算/目标、异动提醒与 Legacy 折叠区） |
| `/transactions` | GET | 交易明细与分类整理页（组合筛选、行内改分类、个人分类规则管理） |
| `/api/transactions` | GET | 交易流水只读筛选 API（JSON，支持分页与本机净消费汇总） |
| `/api/budgets` | POST | 创建或更新月度总预算/分类预算（`int` 分） |
| `/api/budgets/<id>` | DELETE | 删除单条预算（同源 + XHR 门禁） |
| `/api/goals` | POST | 创建（`mode=create`）或复盘更新（`mode=update`）消费目标 |
| `/api/categories/overrides` | GET | 列出全部个人分类纠错规则 |
| `/api/categories/override` | POST | 保存商户分类纠错并回刷历史非转账交易 |
| `/api/categories/override/<id>` | DELETE | 删除单条个人分类纠错规则 |
| `/api/search/quick` | GET | 顶栏双段快速检索（匹配账单商户汇总 + 本地知识库章节） |
| `/api/normalize/stream` | POST | 导入后 V5 消费商户归一 SSE 进度流 |
| `/service/<id>` | GET | Legacy 服务详情：价格历史 SVG + 交易明细 + 事件 + 决定 + 退订指引 |
| `/audit` | GET | Legacy 订阅审计页；`?severity=high\|warn\|info` 筛选 |
| `/api/audit` | POST | Legacy 同步审计 |
| `/api/audit/stream` | POST | Legacy 审计 SSE 进度流 |
| `/settings` | GET | 本机命名 LLM 配置、脱敏密钥、启用/测试状态与可选知识/MCP 工具 |
| `/api/settings/llm` | POST | `action=save/activate/clear/delete` 管理命名配置（回环地址 + CSRF） |
| `/api/settings/llm/test` | POST | 测试当前生效配置 |
| `/api/settings/knowledge-tools` | POST | 保存可选搜索、官方网页、MCP 设置（回环地址 + CSRF） |
| `/api/settings/knowledge-tools/mcp/tools` | POST | MCP 初始化并列出可用只读工具（回环地址 + CSRF） |
| `/agent` | GET | 双栏 AI 消费顾问工作台（会话列表 + 4 大声明式 Skill + 实时 SSE 对话流） |
| `/api/agent/conversations` | GET | 列出最近 20 个脱敏持久化会话 |
| `/api/agent/conversations/<cid>` | GET / DELETE | 恢复或删除持久化会话（待确认卡不跨重启恢复） |
| `/api/agent/stream` | POST | 对话 Agent 实时 SSE 事件流（`turn_start`/`tool_start`/`tool_end` 含耗时与本机证据投影/`confirmation_required` 含 Diff Preview/`reply`/`error`/`done`） |
| `/api/agent/confirm/stream` | POST | 同源 + CSRF 流式确认或拒绝服务端 HITL 写操作 |
| `/api/agent` | POST | 同步兼容对话接口 |
| `/api/agent/confirm` | POST | 同步兼容 HITL 确认接口 |
| `/api/import` | POST | 账单上传导入；传 `X-Subhunter-JSON: 1` 返回结构化 JSON 供导入模态框使用，默认返回 `_import_result.html` 兼容旧流 |
| `/imports` | GET | 每文件导入历史、日期范围、新增/跳过/修正及失败结果 |
| `/search/knowledge` | GET | 本地知识库 HTML 片段检索（向后兼容） |
| `/merchant-knowledge` | GET | 公共商户类型、资料来源和更新时间 |
| `/api/merchants/knowledge` | GET / POST | 查询资料 / 强制刷新；仅公共商户精确别名，POST 需 CSRF |
| `/cards/events` / `/cards/event/<id>/guide` | GET | Legacy 风险卡片流与退订/降级指引 |
| `/api/decisions` / `/execute` / `/drop` | POST | Legacy 订阅决策提交、落地与放弃 |

普通写接口接受同源 `fetch`（请求头 `X-Requested-With: XMLHttpRequest`；若带
`Origin`，需与页面地址一致）；密钥管理还要求页面 CSRF token 和回环地址绑定。
`/api/decisions` 仅接受 JSON；服务 ID、动作不合法返回 400，不存在返回 404，
已有待办时同动作「确认已办」落地原决定；重复计划或冲突动作返回 409。
普通写接口仍没有用户认证，勿直接公开到不可信网络。

### 审计页面

顶栏「审计」进入 `/audit`，页面上方「运行审计」提供开始按钮、流式进度和本次摘要；
没有流水时显示导入入口，未配置 LLM 时仍可使用确定性规则。摘要中的「查看订阅台账」
链接返回 `/`。摘要的「本轮规则事件」仅计本次规则结果；下方「全部审计事件」还包含历史
状态变更等保留记录，因此数量可能不同。可按高危、警告、提示筛选，结果为空时显示对应空态。

事件列出完整说明、严重度、类型、时间与交易证据 ID。有关联台账的服务名链接到服务详情，
证据 ID 链接到该服务的交易明细；孤儿事件保留证据 ID 并显示「无台账服务」。
窄屏下事件表可横向滚动，避免挤压说明和证据。原 `/events` 路由已移除。

事件区域由 `_audit_events.html` 渲染，根容器为 `id="audit-events"`，
`data-severity` 保存当前有效筛选值（全部为空字符串）。审计完成后，前端使用当前筛选
重新获取 `/audit?severity=...`，从返回页面提取并替换 `#audit-events`，无需额外事件 API。
运行结果只展示汇总与跳转入口，完整事件统一列在下方，避免重复列表占用页面。


## 技术栈

- **后端**：Flask 3.0+ 模块化 Blueprint 包（`subhunter/web/`：dashboard / transactions / agent / settings / legacy）
- **前端**：Jinja2 模板 + 原生静态资源（`subhunter/static/css/app.css`、`app.js`、`agent.js`），零 CDN、零构建链、零 `innerHTML` 渲染模型内容
- **样式**：深/浅极简基底 + 财务语义色 Token + 10 大消费分类色板 + 纯 SVG 交互式图表

## 与 TUI 的关系

- Web UI 是 **可选** 组件（V3 计划）
- 不影响 TUI 和 CLI 的使用
- 共享同一个 SQLite 数据库（`~/.local/share/subhunter/subhunter.db`）
- 可以混用：CLI 导入 + Web UI 查看，或反之

## 性能指标

- 启动时间：< 3s（符合 AGENTS.md §7 要求）
- 首屏渲染：< 500ms（100 条订阅记录）
- 卡片展开动画：360ms 物理曲线
- 导入处理：与 CLI 相同（幂等、去重）

## 故障排查

### 端口被占用
```bash
# 使用其他端口
subhunter serve --port 8080
```

### Flask 未安装
```bash
# 确认安装了 web 可选依赖
uv sync --extra web
```

### 浏览器不支持 CSS 变量
需要现代浏览器：Chrome 49+, Firefox 31+, Safari 9.1+, Edge 15+

### 主题不生效
清除浏览器 localStorage：
```javascript
// 在浏览器控制台执行
localStorage.removeItem('subhunter-theme')
location.reload()
```

## 开发调试

```bash
# 带详细日志启动（需修改 web.py 中的 debug=True）
export FLASK_ENV=development
subhunter serve
```

## 未来扩展（V3+）

- [x] 成本监控看板（LLM 调用统计 + ROI）——仪表盘「成本与 ROI」卡片 + `subhunter cost`
- [x] 消费趋势图表（近 6 月净支出 SVG）
- [x] 知识库全文搜索界面（FTS5 + 平台回退）
- [x] 服务详情页（价格历史 SVG + 交易明细 + 事件 + 决定）
- [x] 合并审计页（运行按钮 + SSE 流式进度 + 全量事件筛选与证据；同步接口保留为无流兜底）
