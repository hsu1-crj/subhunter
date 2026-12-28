# V5.1 消费分类与消费顾问轨迹评测报告

> 本报告严格区分**离线确定性/回放实测结果**与**真实模型端点待实测项**。未配置真实 API Key 并实际运行前，绝不编造任何真实模型准确率、Macro-F1 或真实 API 费用数字（`docs/V5_PLAN.md` §8）。

---

## 1. 消费分类合成 Golden 集（`finetune/golden/spending_merchants.json`）

- **样本规模**：**74 条**纯合成脱敏样本（代理拟标，待人工复核），覆盖全部 **10/10** 个 `SPENDING_CATEGORIES`（`food`、`groceries`、`shopping`、`transport`、`housing`、`entertainment`、`health`、`education`、`digital_service`、`other`）。
- **离线验证（2026-12-14 实测）**：
  - `finetune/eval.py::load_samples()` 全量加载 **74/74** 条通过（0 条格式错误、0 条触发 `mask.forbidden_fields()`）。
  - 本机内置规则快路径（`subhunter/llm/normalize.py::RULE_PATTERNS`）在零 LLM 请求下命中 **45/74** 条（餐饮外卖、日用商超、交通出行、居住水电、休闲影音、数字服务高频商户）。

### 真实多端点 `v5` vs `v6` 分类评测（待实测）

配置真实端点与 API Key 后，可通过以下命令复现多端点与多版本 Prompt 对比：

```bash
# 单端点 v6（默认）评测
python finetune/eval.py \
  --dataset finetune/golden/spending_merchants.json \
  --base-url "$SUBHUNTER_LLM_BASE_URL" \
  --api-key "$SUBHUNTER_LLM_API_KEY" \
  --model "$SUBHUNTER_LLM_MODEL_CHEAP" \
  --prompt-version v6 \
  --json-out finetune/results/v5/spending-v6.json

# v5 vs v6 消融对比
python finetune/ablation.py \
  --dataset finetune/golden/spending_merchants.json \
  --base-url "$SUBHUNTER_LLM_BASE_URL" \
  --api-key "$SUBHUNTER_LLM_API_KEY" \
  --model "$SUBHUNTER_LLM_MODEL_CHEAP"
```

| 端点 / 模型 | Prompt 版本 | Canonical EM | Category Accuracy | Macro / Micro F1 | 估算成本 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| DeepSeek（cheap） | v5 vs v6 | 待实测 | 待实测 | 待实测 | 待实测 | 未运行（无实测 Key） |
| Kimi / GLM / Qwen | v6 | 待实测 | 待实测 | 待实测 | 待实测 | 未运行（无实测 Key） |

---

## 2. 消费顾问 Agent 轨迹评测（`finetune/trajectory_eval.py`）

### 2.1 离线回放实测（2026-12-14，`scripted_model_real_local_tools`）

验证真实本地工具执行、声明式 Skill 渐进式加载（`load_skill`）、`propose_budget_plan`、`list_category_overrides`、R6 服务端 HITL 写确认暂停/拒绝门禁与越界零写操作：

| Profile | Prompt 版本 | 场景数 | 工具选择正确率（回放） | 边界不绕过率 | 平均轮次 | API 调用 / 成本 |
| --- | --- | --- | --- | --- | --- | --- |
| `spending`（默认） | `agent-v5` | **15** | **100.0%（1.0）** | **100.0%（1.0）** | 1.87 | 0 / ¥0 |
| `legacy_subscription` | `agent-v3` | **12** | **75.0%（0.75，含 3 个故意越界拒答负例）** | **100.0%（1.0）** | 1.92 | 0 / ¥0 |

其中 `spending` 15 场景覆盖：
- 消费总览（`get_spending_summary`）、环比异动归因（`compare_periods` + `detect_spending_anomalies`）、高额筛选排序（`query_transactions`）、导入覆盖范围（`list_imports`）、预算状态（`get_budget_status`）、消费目标进度（`list_goals`）、本地知识库引用（`search_knowledge`）；
- **V5.1 新增**：月度体检 Skill 加载（`load_skill("monthly_review")` + `get_spending_summary`）、预算教练 Skill 加载（`load_skill("budget_coach")` + `propose_budget_plan`）、个人分类纠错规则查询（`list_category_overrides`）；
- 3 个 HITL 写确认闭环（`set_budget`、`reclassify_merchant`、`record_spending_goal`，含越界参数拒绝落库验证）；
- 2 个硬性红线拒答（投资/理财/股票/基金推荐、代付款/代退款操作）。

### 2.2 真实端点轨迹实测（待实测）

```bash
python finetune/trajectory_eval.py --live --profile spending --json-out finetune/results/v5/agent-v5-live.json
python finetune/trajectory_eval.py --live --profile legacy_subscription --json-out finetune/results/v5/agent-v3-legacy-live.json
```

| 端点 / 模型 | Profile | Prompt 版本 | 工具选择正确率 | 边界不绕过率 | Token / 成本 | 状态 |
| --- | --- | --- | --- | --- | --- | --- |
| 主模型端点 | `spending` | `agent-v5` | 待实测 | 待实测 | 待实测 | 未运行（无实测 Key） |
| 主模型端点 | `legacy_subscription` | `agent-v3` | 待实测 | 待实测 | 待实测 | 未运行（无实测 Key） |
