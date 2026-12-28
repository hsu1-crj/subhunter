"""TUI 中文文案集中地（AGENTS.md §8：UI 文案集中，便于后续 i18n）。"""

from __future__ import annotations

from ..models import SOURCE_ALIPAY, SOURCE_WECHAT

APP_TITLE = "订阅刺客猎手"
APP_SUBTITLE = "本地优先的个人订阅审计"

SERVICES_TITLE = "订阅台账"
EVENTS_TITLE = "审计发现"
KPI_FMT = "潜在月支出 {monthly} 元/月｜已挽回 {saved} 元/月｜现行告警 {alerts} 条"
EMPTY_SERVICES = "暂无台账：按 i 选择账单文件导入（或运行 subhunter import <账单文件>）"
EMPTY_EVENTS = "未发现异常。"
KPI_HINT = (
    "r 重跑审计｜p 审计报告｜i 质询（空台账时为导入）｜a 行动清单｜"
    "d 记录决定｜g 退订指引｜t 今日提醒｜q 退出"
)

COL_ID = "#"
COL_SERVICE = "服务"
COL_STATUS = "状态"
COL_PERIOD = "周期"
COL_AMOUNT = "金额"
COL_NEXT = "下次扣费"
COL_TREND = "价格趋势"
COL_SEVERITY = "级别"
COL_KIND = "类型"
COL_DETAIL = "详情"
COL_EVIDENCE = "证据"

STATUS_LABELS = {
    "active": "● 在用",
    "idle_suspect": "◐ 疑似闲置",
    "zombie": "☠ 僵尸续费",
    "cancelled": "✓ 已退订",
}
# 台账已过一个周期仍未更新（续费日历失效，日期不可信）
STATUS_STALE = "⟳ 待更新"
PERIOD_LABELS = {
    "weekly": "周付",
    "monthly": "月付",
    "quarterly": "季付",
    "semiannual": "半年付",
    "annual": "年付",
}
SEVERITY_LABELS = {"high": "高危", "warn": "警告", "info": "提示"}

ACTIONS_TITLE = "行动清单"
ACTIONS_EMPTY = "行动清单：暂无待办。"
ACTIONS_HINT = "d 记录决定｜g 退订指引｜esc 返回"
COL_ACTION = "建议"
COL_REASON = "原因"
COL_DUE = "期限"

DECIDE_TITLE = "记录决定：{name}"
DECIDE_HINT = "选择后立即落库（退订-已执行会同时把服务标记为已退订）"
DECIDE_BUTTONS = [
    ("退订（已执行）", "cancel", True),
    ("退订（待执行）", "cancel", False),
    ("降档", "downgrade", False),
    ("保留", "keep", False),
    ("先核实", "investigate", False),
]
DECIDED_FMT = "已记录决定 #{id}：{action}（{status}）"
DECIDE_CANCEL = "取消"

INTERROGATE_TITLE = "质询对话"
INTERROGATE_EMPTY = "没有待质询的订阅。"
INTERROGATE_PROGRESS = "({idx}/{total}) {name}"
INTERROGATE_REASON = "规则线索：{reason}"
INTERROGATE_DONE = "质询完成，已记录 {n} 条决定。"
INTERROGATE_ANSWERED_FMT = "已记录：{action}"
INTERROGATE_CANCEL = "取消"
INTERROGATE_FAILED_FMT = "记录质询失败：{err}"
INTERROGATE_SKIPPED = "已跳过剩余质询。"

GUIDE_TITLE = "退订指引：{name}"
GUIDE_CLOSE = "关闭"

TODAY_TITLE = "今日提醒"
TODAY_CLOSE = "关闭"

REPORT_TITLE = "审计报告"

AUDIT_FAILED_FMT = "审计失败：{err}"
NO_SELECTION = "先在台账中选中一行"
# 孤儿事件（无台账服务）：行动清单里只能按证据关闭，不能 decide/guide
ORPHAN_ITEM_HINT = "该项无台账服务：核实后运行 subhunter dismiss {id} 关闭"
AUDIT_DONE = "审计完成：{n} 条发现"

# ---- 首启导入向导（AGENTS.md §7.1：time-to-first-audit ≤ 2 分钟）----

IMPORT_TITLE = "导入账单（首启向导）"
IMPORT_STEP_SOURCE = "1) 选择账单来源"
IMPORT_STEP_GUIDE = "2) 导出账单（指引来自 knowledge/）"
IMPORT_STEP_FILE = "3) 输入导出文件路径与解压密码"
IMPORT_SOURCE_LABELS = {SOURCE_ALIPAY: "支付宝", SOURCE_WECHAT: "微信"}
IMPORT_GUIDE_FALLBACK = "在对应 App 的账单页导出流水，邮箱接收密码 zip，密码在「开具记录」页查看。"
IMPORT_PATH_PLACEHOLDER = "账单文件或目录路径（zip/csv/xlsx）"
IMPORT_PASSWORD_PLACEHOLDER = "zip 解压密码（纯 CSV 可留空）"
IMPORT_SUBMIT = "导入并审计"
IMPORT_CANCEL = "取消"
IMPORT_RUNNING = "导入中…（解析账单 → 归一 → 审计）"
IMPORT_EMPTY_PATH = "请先输入账单文件路径。"
IMPORT_NOT_FOUND_FMT = "文件不存在：{path}"
IMPORT_NO_BILLS_FMT = "目录下没有可导入的账单（zip/csv/xlsx）：{path}"
IMPORT_DONE_FMT = "导入完成：新增 {inserted} 笔（跳过 {skipped} 笔），审计 {events} 条发现"
IMPORT_NO_NEW = "没有新增交易，已跳过审计（重复导入幂等）。"
IMPORT_FAILED_FMT = "导入失败：{err}"
