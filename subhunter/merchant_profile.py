"""本地商户/商品画像；类别与频率均不能单独证明订阅，LLM 归一不提供财务证据。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .models import Txn

ORDINARY = "ordinary"
FIXED_SUBSCRIPTION = "fixed_subscription"
USAGE_OR_MIXED = "usage_or_mixed"
UNKNOWN = "unknown"

_ORDINARY_CATEGORIES = {
    "food",
    "dining",
    "shopping",
    "transport",
    "groceries",
    "health",
    "education",
    "餐饮",
    "餐饮美食",
    "购物",
    "日用百货",
    "交通出行",
    "医疗健康",
}
_CATEGORY_PATTERNS = (
    (
        "food",
        r"美团|饿了么|外卖|餐厅|饭店|餐饮|食堂|早餐|午餐|晚餐|咖啡|奶茶|瑞幸|星巴克|麦当劳|肯德基|蜜雪|茶百道|喜茶|汉堡|面馆|麻辣烫|火锅|披萨",
    ),
    (
        "shopping",
        r"淘宝|天猫|京东|拼多多|超市|便利店|商场|百货|服饰|鞋|书店|菜市场|生鲜|水果|盒马|山姆|沃尔玛|美宜佳|罗森|全家|711|7-eleven",
    ),
    (
        "transport",
        r"滴滴|高德打车|出租车|网约车|地铁|公交|铁路|火车票|高铁|停车|加油|充电桩|哈啰|青桔|单车|机票",
    ),
    ("health", r"医院|诊所|药房|药店|挂号"),
)
_USAGE = re.compile(
    r"\bapi\b|tokens?|按量|用量|流量费|算力|余额充值|充值|超额|overage|usage|pay.as.you.go", re.I
)
_MIXED_PROVIDERS = re.compile(
    r"openai|anthropic|claude|cursor|vercel|cloudflare|阿里云|aliyun|腾讯云|aws|azure", re.I
)
_SUBSCRIPTION = re.compile(
    r"自动续费|包[月季年]|订阅|月费|年费|大会员|\d{4}年\d{1,2}月会员|"
    r"\bsubscription\b|\bsubscr\b|recurring",
    re.I,
)
# 产品知识而非公司名单：同一公司也可经营按量 API 或一次性商品。
_FIXED_PRODUCTS = (
    re.compile(r"chatgpt\s*(?:plus|pro|team|business|go)", re.I),
    re.compile(r"claude\s*(?:pro|max|team)", re.I),
    re.compile(r"cursor\s*(?:pro\+?|ultra|business)", re.I),
    re.compile(r"github\s*copilot\s*(?:pro\+?|business|enterprise)?", re.I),
    re.compile(r"jetbrains\s*all\s*products\s*pack", re.I),
    re.compile(r"(网易云音乐|腾讯视频|百度网盘).*?(黑胶|vip|会员)", re.I),
    re.compile(r"icloud\s*(?:\+|plus|(?:储存空间|存储空间)?\s*\d+\s*(?:gb|tb))", re.I),
)
_PLAN_SPEC = re.compile(r"\d+(?:\.\d+)?\s*(?:gb|tb|mb|seats?)|基础版|专业版|家庭版|个人版", re.I)

# 单例续费商品汇集于专用键，与普通消费及 v6 历史身份的空键隔离。
FIXED_RESIDUAL_KEY = "fixed:residual"


@dataclass(frozen=True)
class MerchantProfile:
    kind: str
    category: str
    reason: str
    product_key: str | None = None

    @property
    def is_fixed_subscription(self) -> bool:
        return self.kind == FIXED_SUBSCRIPTION


def _text(txn: Txn) -> str:
    # canonical 可能仅由 LLM 猜出，不能用来证明一个付款属于固定套餐。
    return (
        f"{txn.merchant_raw} {getattr(txn, 'product_raw', '')} {txn.memo_masked}".strip().casefold()
    )


def product_key(txn: Txn) -> str:
    """固定订阅证据对应的产品键；普通、按量与未知交易返回空键。"""
    text = _text(txn)
    if _USAGE.search(text):
        return ""
    for pattern in _FIXED_PRODUCTS:
        if match := pattern.search(text):
            # 对跨字段的影音会员模式，仅保留公共品牌和档位，丢弃中间的账单备注。
            product = "".join(match.groups()) if match.groups() else " ".join(match.group().split())
            specs = sorted(spec for spec in set(_PLAN_SPEC.findall(text)) if spec not in product)
            cycle = "annual" if re.search(r"年卡|年费|年度|年付|annual|yearly", text) else ""
            if re.search(r"月卡|月费|月度|月付|monthly", text):
                cycle += "monthly"
            return "plan:" + "|".join((product, *specs, cycle)).rstrip("|")
    if not _SUBSCRIPTION.search(text):
        return ""
    # 保留商品与规格。仅清掉明确的订单号/日期，不删除容量、席位或套餐数字。
    text = re.sub(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|(?:订单号?|交易号)\s*[:：]?\s*[\w-]+", " ", text)
    text = re.sub(r"\b\d{7,}\b", " ", text)
    text = re.sub(r"自动续费|续费|扣费|支付成功|交易成功", " ", text)
    return "product:" + " ".join(text.split())


def profile_merchant(txns: list[Txn], *, fixed_residual: bool = False) -> MerchantProfile:
    """判断同一商户的交易画像；调用方负责分组，退款不改变正向消费画像。

    kind 为 ordinary/fixed_subscription/usage_or_mixed/unknown；category 提供本地
    food/shopping/transport/health 等分类。固定订阅必须每笔正向交易都有独立的
    商品/续费证据且 product_key 一致。金额或付款间隔从不升级未知画像。
    """
    charges = [t for t in txns if t.amount_cents > 0 and t.category != "transfer"]
    if not charges:
        return MerchantProfile(UNKNOWN, "other", "没有正向付款证据")
    texts = [_text(t) for t in charges]
    merchant_texts = [
        f"{text} {getattr(t, 'merchant_counterparty', '')}"
        for t, text in zip(charges, texts, strict=True)
    ]
    category = next((t.category for t in charges if t.category in _ORDINARY_CATEGORIES), None)
    if category is None:
        category = next(
            (
                name
                for name, pattern in _CATEGORY_PATTERNS
                if any(re.search(pattern, s, re.I) for s in merchant_texts)
            ),
            None,
        )
    keys = {product_key(t) for t in charges}
    if any(_USAGE.search(s) for s in texts):
        return MerchantProfile(USAGE_OR_MIXED, category or "other", "存在按量、充值或混合计费证据")
    if category is not None and keys == {""}:
        return MerchantProfile(ORDINARY, category, "日常消费类别或本地商户/商品关键词")
    if fixed_residual and len(keys) > 1:
        plans = {key for key in keys if key.startswith("plan:")}
        specs = {tuple(sorted(set(_PLAN_SPEC.findall(text)))) for text in texts}
        if len(plans) > 1 or len(specs - {()}) > 1:
            return MerchantProfile(USAGE_OR_MIXED, "other", "残组含相互冲突的固定产品或套餐规格")
    if "" not in keys and (len(keys) == 1 or fixed_residual):
        key = next(iter(keys)) if len(keys) == 1 else FIXED_RESIDUAL_KEY
        return MerchantProfile(
            FIXED_SUBSCRIPTION, "subscription", "每笔均有固定产品或续费证据", key
        )
    if keys != {""}:
        return MerchantProfile(
            USAGE_OR_MIXED, category or "other", "同一商户包含不同产品、规格或证据不足的付款"
        )
    if any(_MIXED_PROVIDERS.search(s) for s in texts):
        return MerchantProfile(
            USAGE_OR_MIXED, "other", "该服务商可能同时提供固定套餐与按量服务，尚无固定产品证据"
        )
    return MerchantProfile(UNKNOWN, category or "other", "缺少可确认的商品/固定续费证据")
