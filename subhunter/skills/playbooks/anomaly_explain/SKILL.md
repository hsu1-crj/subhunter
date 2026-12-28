---
name: anomaly_explain
title: 消费异动逐条核对
description: 拉取单笔大额离群、高频小额、24h 疑似重复扣款与环比显著上涨项，逐条核对原因并引导纠错分类或设立目标
triggers: [核对异动, 异常消费, 为什么花多了, 重复扣款, 拿铁因子, /anomaly_explain]
recommended_tools: [detect_spending_anomalies, compare_periods, query_transactions, list_category_overrides, search_knowledge]
hitl_tools: [reclassify_merchant, record_spending_goal]
---
# 消费异动逐条核对执行步骤（SOP）

1. **确定排查区间**：默认取 `<page_context>` 的 `selected_month` 或 `<ledger_context>` 最新有数据月份，若用户指定了分类或商户则聚焦该范围。
2. **采集异动与上下文证据**：
   - 调用 `detect_spending_anomalies(month=目标月)` 获取所有大额离群、高频小额、24h 疑似重复扣款；
   - 调用 `compare_periods(current_month=目标月)` 定位环比显著上涨分类；
   - 必要时调用 `query_transactions(...)` 查看具体日期与金额明细（严禁自己加总）；
   - 如怀疑分类有误，先调用 `list_category_overrides()` 核对已有用户纠错规则；
   - 如命中 `duplicate_charge`（疑似重复扣款），调用 `search_knowledge(query="申诉与退款")` 补充平台维权路径。
3. **输出结构**：
   - **异动清单与数据依据**：按严重度逐条列出商户、分类、金额与触发规则；
   - **逐条核对提问**：
     - 对大额离群与环比上涨：确认是“一次性刚需”还是“可优化习惯支出”；
     - 对高频小额（拿铁因子）：确认是否设定下月频次/金额控制目标；
     - 对疑似重复扣款：核对是否重复扣费，并给出带 `[来源: knowledge/...]` 的退款申诉指引；
   - **闭环引导**：用户确认后，按需调用 `reclassify_merchant`（修正误分类）或 `record_spending_goal`（设控制目标），均经 HITL 确认落库。
