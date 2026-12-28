"""dataclass 模型与全项目常量（语义契约见 AGENTS.md §5）。金额一律 int 分。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

# ---- 常量 ----

SOURCE_ALIPAY = "alipay"
SOURCE_WECHAT = "wechat"

# 支出为正、退款为负（见 db.py schema 注释）
PERIOD_WEEKLY = "weekly"
PERIOD_MONTHLY = "monthly"
PERIOD_QUARTERLY = "quarterly"
PERIOD_SEMIANNUAL = "semiannual"
PERIOD_ANNUAL = "annual"

STATUS_ACTIVE = "active"
STATUS_IDLE_SUSPECT = "idle_suspect"
STATUS_ZOMBIE = "zombie"
STATUS_CANCELLED = "cancelled"

KIND_PRICE_HIKE = "price_hike"
KIND_DUPLICATE_CHARGE = "duplicate_charge"
KIND_POST_CANCELLATION_CHARGE = "post_cancellation_charge"
KIND_IDLE_SUSPECT = "idle_suspect"
KIND_STATUS_CHANGE = "status_change"
KIND_RENEWAL_UPCOMING = "renewal_upcoming"

SEV_INFO = "info"
SEV_WARN = "warn"
SEV_HIGH = "high"

DECISION_OPEN = "open"
DECISION_DONE = "done"
DECISION_DROPPED = "dropped"

# 事件类型 → 中文标签（报告/话术/行动清单共用）
KIND_LABELS = {
    KIND_PRICE_HIKE: "涨价",
    KIND_DUPLICATE_CHARGE: "重复扣费",
    KIND_POST_CANCELLATION_CHARGE: "退订后仍扣费",
    KIND_IDLE_SUSPECT: "疑似闲置",
    KIND_RENEWAL_UPCOMING: "即将续费",
}


def yuan(cents: int) -> str:
    """int 分 → 元字符串（整除，红线 §1.5：金额计算禁止 float）。"""
    sign = "-" if cents < 0 else ""
    a = abs(cents)
    return f"{sign}{a // 100}.{a % 100:02d}"


# audit_events.origin：rule=每次 audit 全量重算的派生事件；
# session=状态迁移伴随的不可变事件（AGENTS.md §5），audit 重写时保留
EVENT_ORIGIN_RULE = "rule"
EVENT_ORIGIN_SESSION = "session"


def event_evidence_key(kind: str, evidence_txn_ids: list[str]) -> str:
    """孤儿事件的关闭键：按证据而非事件自增 id（re-audit 重写事件后仍能命中）。

    不用商户字符串：归一会变，证据 txn 不会。
    """
    return f"{kind}|{'|'.join(sorted(evidence_txn_ids))}"


ACTION_CANCEL = "cancel"
ACTION_DOWNGRADE = "downgrade"
ACTION_KEEP = "keep"
ACTION_INVESTIGATE = "investigate"

# 噪声类别：内部资金流转，绝不进入台账拟合（borrowed: rsml/subscription-tracker noise filter）
CATEGORY_TRANSFER = "transfer"
CATEGORY_REFUND = "refund"

# V5 个人消费 10 类（互斥；归一 prompt v6 与用户纠错共用）
SPENDING_CATEGORIES = (
    "food",
    "groceries",
    "shopping",
    "transport",
    "housing",
    "entertainment",
    "health",
    "education",
    "digital_service",
    "other",
)

# spending_goals.status
GOAL_ACTIVE = "active"
GOAL_ACHIEVED = "achieved"
GOAL_MISSED = "missed"
GOAL_DROPPED = "dropped"

# budgets.scope_type：total 的 scope_key 为空串；category 的 scope_key 为类别码
BUDGET_SCOPE_TOTAL = "total"
BUDGET_SCOPE_CATEGORY = "category"

# ---- dataclass ----


def normalize_txn_id(raw: str) -> str:
    """仅去导出单元格边缘的空白/BOM；保留前导零、大小写和内部字符。"""
    if not isinstance(raw, str):
        raise ValueError("交易单号必须为文本；请重新导出原始账单")
    value = raw.strip().strip("\ufeff\u200b").strip()
    if not value or value in {"/", "-", "--"}:
        raise ValueError("账单缺少稳定交易单号；请重新导出原始账单")
    return value


@dataclass(frozen=True)
class Txn:
    """一笔交易。amount_cents：支出为正，退款为负。"""

    txn_id: str
    source: str
    date: date
    amount_cents: int
    merchant_raw: str
    merchant_canonical: str | None = None
    category: str | None = None
    memo_masked: str = ""
    merchant_counterparty: str = ""
    product_raw: str = ""
    transaction_type: str = ""
    direction: str = ""
    charged_at: datetime | None = None

    @property
    def key(self) -> str:
        return f"{self.source}:{self.txn_id}"


@dataclass(kw_only=True)
class Service:
    """台账中的一条订阅服务 + 续费日历。"""

    service_id: int | None = None
    name: str
    merchant_canonical: str
    billing_period: str
    amount_cents: int
    status: str = STATUS_ACTIVE
    first_seen: date
    last_charged: date
    expected_next: date | None = None
    price_history: list[tuple[date, int]] = field(default_factory=list)
    product_key: str = ""


@dataclass(kw_only=True)
class Decision:
    decision_id: int | None = None
    service_id: int
    action: str
    reason: str = ""
    decided_at: date
    executed_at: date | None = None  # cancel 实际落地日：post_cancellation 判定基准
    due_date: date | None = None
    status: str = "open"
    followup_result: str = ""


@dataclass(kw_only=True)
class AuditEvent:
    """一切审计发现。evidence_txn_ids 可回溯到原始交易。"""

    event_id: int | None = None
    kind: str
    service_id: int | None = None
    severity: str = SEV_INFO
    evidence_txn_ids: list[str] = field(default_factory=list)
    detail: str = ""
    created_at: date | None = None


@dataclass
class Budget:
    """月度预算。month='' 为默认月模板，'YYYY-MM' 为指定月覆盖。"""

    budget_id: int | None = None
    scope_type: str = BUDGET_SCOPE_TOTAL
    scope_key: str = ""
    month: str = ""
    limit_cents: int = 0
    updated_at: str = ""


@dataclass
class CategoryOverride:
    """用户分类纠错记忆：优先级高于内置规则、merchant_cache 与 LLM。"""

    override_id: int | None = None
    match_key: str = ""
    category: str = "other"
    note: str = ""
    updated_at: str = ""


@dataclass
class SpendingGoal:
    """消费调整目标与复盘（category='' 表示总支出目标）。"""

    goal_id: int | None = None
    month: str = ""
    category: str = ""
    title: str = ""
    target_cents: int = 0
    status: str = GOAL_ACTIVE
    created_at: str = ""
    reviewed_at: str | None = None
    note: str = ""
