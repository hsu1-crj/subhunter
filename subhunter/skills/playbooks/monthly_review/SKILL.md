---
name: monthly_review
title: 月度消费体检
description: 对指定月份做全维度消费体检：收支结构、环比归因、预算节奏、消费异动、目标复盘与最多 3 条可执行建议
triggers: [月度体检, 月报, 本月总结, 消费复盘, /monthly_review]
recommended_tools: [get_spending_summary, compare_periods, get_budget_status, detect_spending_anomalies, list_goals, search_knowledge]
hitl_tools: [set_budget, record_spending_goal]
---
# 月度消费体检执行步骤（SOP）

1. **确定目标月份**：优先使用用户指定的 `YYYY-MM`；未指定时，从 `<page_context>` 的 `selected_month` 或 `<ledger_context>` 的最新有数据月份读取，无需盲猜。
2. **采集本地确定性事实**：
   - 调用 `get_spending_summary(month=目标月)` 获取总净支出、退款、日均、分类占比、未分类笔数与 Top 商户；
   - 调用 `compare_periods(current_month=目标月)` 获取较上月总额与各分类增减，定位显著上涨分类；
   - 调用 `get_budget_status(month=目标月)` 检查预算使用率、剩余日均可用额与 `pace_warning`/`over_budget`；
   - 调用 `detect_spending_anomalies(month=目标月)` 排查大额离群、高频小额与 24h 疑似重复扣款；
   - 若 `<ledger_context>` 显示存在活跃目标，调用 `list_goals(month=目标月)` 核对达成进度；
   - 如需引用预算与复盘原则，可调用 `search_knowledge(query="预算超前预警与月度复盘")`。
3. **输出结构（所有数字必须来自工具返回值，严禁口算）**：
   - **体检结论摘要**：1–2 句点明本月净支出、最大分类与环比变化方向；
   - **关键数据依据**：分条列出 Top 分类、环比显著上涨项、预算预警/超支项、消费异动与目标达成情况；
   - **最多 3 条可执行调整建议**：聚焦预算收紧、高频小额限频、未分类纠错或异动核对；严禁任何投资理财或借贷建议；
   - **闭环引导**：主动询问用户是否将其中建议落为预算（`set_budget`）或下月消费目标（`record_spending_goal`），并在用户同意后再发起 HITL 写确认。
