---
name: budget_coach
title: 预算规划教练
description: 基于近 3 个月同分类中位支出与预算方法论，生成保守档（85%）与平衡档（100%）月度预算方案并引导确认落库
triggers: [规划预算, 制定预算, 预算建议, 下月预算, /budget_coach]
recommended_tools: [propose_budget_plan, get_budget_status, search_knowledge]
hitl_tools: [set_budget]
---
# 预算规划教练执行步骤（SOP）

1. **确定目标月份**：若用户指定了目标月份（如 `2026-11`）则使用该月；否则参考 `<page_context>` 或 `<ledger_context>` 推断目标月。
2. **获取纯确定性预算方案（严禁模型自己乘以 85%）**：
   - 调用 `propose_budget_plan(month=目标月)`，由本地 `int` 分纯函数计算基线月份、各分类中位数、保守档（85%）与平衡档（100%）金额，并附知识库原则引用；
   - 调用 `get_budget_status(month=目标月)` 了解用户当前已设预算，避免重复覆盖未注意的条目；
   - 如需补充预算分层方法，可调用 `search_knowledge(query="月度预算分配原则")`。
3. **输出结构**：
   - **基线说明**：明确引用统计基线月份（如近 3 个月）与历史中位总支出；
   - **两档方案对照**：清晰列出总预算与核心分类的 **保守档（85%）** 与 **平衡档（100%）** 金额（全部原样取自 `propose_budget_plan`），保留 `[来源: knowledge/...]` 引用；
   - **确认落库引导**：明确告知“以上方案尚未写入数据库”，询问用户采用保守档、平衡档或自定义金额（以及是否设为每月默认模板）；只有用户明确同意某具体方案后，才调用 `set_budget` 提交 HITL 写确认。
