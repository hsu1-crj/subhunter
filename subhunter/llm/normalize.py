"""四级商户归一：用户纠错 → 内置规则 → merchant_cache → LLM（AGENTS.md §5、V5_PLAN §5.1）。

LLM 请求体发出前必须过 mask.llm_scrub（红线 §1.3）；未配置 LLM 时新商户保持原文，
不中断流水线（归一是尽力而为，台账/规则仍可运行）。
"""

from __future__ import annotations

import dataclasses
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .. import config, mask
from ..models import CATEGORY_TRANSFER, Txn

# (pattern, canonical, category)：命中即零请求、零缓存依赖的快路径。
# 全部对齐 V5 10 类标准枚举（models.SPENDING_CATEGORIES），覆盖高频日常消费与数字服务。
RULE_PATTERNS: list[tuple[re.Pattern[str], str, str]] = [
    # ---- 数字服务（digital_service）----
    (re.compile(r"openai|chatgpt", re.I), "OpenAI", "digital_service"),
    (re.compile(r"anthropic|claude", re.I), "Anthropic", "digital_service"),
    (re.compile(r"cursor", re.I), "Cursor", "digital_service"),
    (re.compile(r"github.?copilot", re.I), "GitHub Copilot", "digital_service"),
    (re.compile(r"jetbrains", re.I), "JetBrains", "digital_service"),
    (re.compile(r"vercel", re.I), "Vercel", "digital_service"),
    (re.compile(r"cloudflare", re.I), "Cloudflare", "digital_service"),
    (re.compile(r"icloud", re.I), "iCloud", "digital_service"),
    (re.compile(r"阿里云|aliyun", re.I), "阿里云", "digital_service"),
    (re.compile(r"百度网盘|baidu.?netdisk", re.I), "百度网盘", "digital_service"),
    # ---- 休闲影音（entertainment）----
    (re.compile(r"网易云音乐|netease.?music", re.I), "网易云音乐", "entertainment"),
    (re.compile(r"qq音乐|qq.?music", re.I), "QQ音乐", "entertainment"),
    (re.compile(r"腾讯视频|vip\.qq\.com", re.I), "腾讯视频", "entertainment"),
    (re.compile(r"爱奇艺|iqiyi", re.I), "爱奇艺", "entertainment"),
    (re.compile(r"哔哩哔哩|bilibili|b站", re.I), "哔哩哔哩", "entertainment"),
    (re.compile(r"猫眼|淘票票", re.I), "猫眼电影", "entertainment"),
    # ---- 餐饮外卖（food）----
    (re.compile(r"美团外卖|美团点餐", re.I), "美团外卖", "food"),
    (re.compile(r"饿了么|ele\.me", re.I), "饿了么", "food"),
    (re.compile(r"瑞幸|luckin", re.I), "瑞幸咖啡", "food"),
    (re.compile(r"星巴克|starbucks", re.I), "星巴克", "food"),
    (re.compile(r"麦当劳|mcdonald", re.I), "麦当劳", "food"),
    (re.compile(r"肯德基|kfc", re.I), "肯德基", "food"),
    (re.compile(r"霸王茶姬", re.I), "霸王茶姬", "food"),
    (re.compile(r"喜茶|heytea", re.I), "喜茶", "food"),
    (re.compile(r"蜜雪冰城", re.I), "蜜雪冰城", "food"),
    (re.compile(r"海底捞", re.I), "海底捞", "food"),
    # ---- 日用商超（groceries）----
    (re.compile(r"盒马", re.I), "盒马鲜生", "groceries"),
    (re.compile(r"叮咚买菜", re.I), "叮咚买菜", "groceries"),
    (re.compile(r"山姆|sam'?s\s*club", re.I), "山姆会员商店", "groceries"),
    (re.compile(r"永辉超市|永辉生活", re.I), "永辉超市", "groceries"),
    (re.compile(r"沃尔玛|walmart", re.I), "沃尔玛", "groceries"),
    (re.compile(r"大润发", re.I), "大润发", "groceries"),
    (re.compile(r"全家|familymart", re.I), "全家便利店", "groceries"),
    (re.compile(r"罗森|lawson", re.I), "罗森便利店", "groceries"),
    (re.compile(r"7-?eleven|7-11", re.I), "7-ELEVEN", "groceries"),
    # ---- 交通出行（transport）----
    (re.compile(r"滴滴|didi", re.I), "滴滴出行", "transport"),
    (re.compile(r"高德打车", re.I), "高德打车", "transport"),
    (re.compile(r"铁路12306|中国铁路", re.I), "铁路12306", "transport"),
    (re.compile(r"地铁|metro", re.I), "地铁出行", "transport"),
    (re.compile(r"公交", re.I), "公共交通", "transport"),
    (re.compile(r"哈啰|hellobike", re.I), "哈啰出行", "transport"),
    (re.compile(r"青桔", re.I), "青桔单车", "transport"),
    (re.compile(r"中石化|中石油|中国石化|中国石油", re.I), "加油站", "transport"),
    # ---- 居住水电（housing）----
    (re.compile(r"国家电网|国网电力", re.I), "国家电网", "housing"),
    (re.compile(r"自来水|水务", re.I), "水务缴费", "housing"),
    (re.compile(r"燃气|煤气", re.I), "燃气缴费", "housing"),
    (re.compile(r"中国移动|中国联通|中国电信", re.I), "通信宽带", "housing"),
]

LlmCall = Callable[[str], dict[str, Any]]


@dataclass
class NormalizeResult:
    cached_hits: int  # 用户纠错 + 规则 + merchant_cache 命中（未发请求）
    llm_calls: int
    llm_new: int  # LLM 成功归一（已写缓存）
    unresolved: int  # 未配置 LLM / LLM 失败 / 返回缺字段，保持原文


def normalize_txns(
    conn: sqlite3.Connection,
    txns: list[Txn],
    cfg: config.Config,
    *,
    llm_call: LlmCall | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
    on_retry: Callable[[int, int], None] | None = None,
) -> NormalizeResult:
    """原地填充 txns 的 merchant_canonical/category 并 UPDATE transactions。

    llm_call 为注入点（测试用）；None 且 cfg 已配置时组装真实 client。
    LLM 未配置：规则/缓存层照常执行，未知商户计入 unresolved 并保持原文（不抛异常，
    管道必须离线可跑——CLI 层负责打印提示）。
    on_progress(current,total,merchant)：按稳定排序的唯一原始商户逐项完成通知，
    缓存/规则命中、失败、离线均计数；回调异常不影响归一。on_retry 不替代 usage 记录。
    """
    if llm_call is None and cfg.llm_configured:
        from . import costs

        llm_call = _default_llm_call(
            cfg, costs.make_sink(conn, "normalize", cfg.llm_base_url), on_retry=on_retry
        )

    from .. import db

    result = NormalizeResult(0, 0, 0, 0)
    resolved: dict[str, tuple[str, str | None]] = {}
    # 用户纠错只决定类别；规范名仍由规则/缓存/LLM 给出，缺失时保留原文。
    merchants = sorted({t.merchant_raw for t in txns if t.category != CATEGORY_TRANSFER})
    # 商品列为空时导入器用交易对方填充商户串。完整对方名称只允许在本机做规则/缓存匹配。
    local_only = {
        t.merchant_raw
        for t in txns
        if (party := t.merchant_counterparty.strip().casefold())
        and party in t.merchant_raw.casefold()
    }
    for current, raw in enumerate(merchants, 1):
        try:
            hit = _rule_lookup(raw)
            if hit is None:
                hit = db.cache_get(conn, raw)
            override = db.find_category_override(conn, raw, hit[0] if hit else "")
            if override is not None:
                resolved[raw] = (hit[0] if hit else raw, override.category)
                result.cached_hits += 1
                continue
            if hit is not None:
                resolved[raw] = (hit[0], hit[1])
                result.cached_hits += 1
                continue
            if llm_call is None or raw in local_only:
                result.unresolved += 1
                continue
            result.llm_calls += 1
            try:
                out = llm_call(mask.llm_scrub(raw))
                canonical = out.get("canonical")
                category = out.get("category")
            except Exception:  # noqa: BLE001 — 单商户失败不拖垮整批
                result.unresolved += 1
                continue
            if not isinstance(canonical, str) or not canonical.strip():
                result.unresolved += 1
                continue
            category = category if isinstance(category, str) else None
            db.cache_put(conn, raw, canonical, category)
            # 缓存保留模型口径；交易类别仍以用户对规范名的纠错为准。
            if (override := db.find_category_override(conn, canonical)) is not None:
                category = override.category
            resolved[raw] = (canonical, category)
            result.llm_new += 1
        finally:
            if on_progress is not None:
                try:
                    on_progress(current, len(merchants), raw)
                except Exception:  # noqa: BLE001 — 观测失败不影响归一
                    pass

    # Txn frozen：以 replace 生成归一后的新对象并整体替换列表内容（调用方引用同步更新）
    normalized: list[Txn] = []
    for t in txns:
        if t.category == CATEGORY_TRANSFER:
            normalized.append(t)
            continue
        hit = resolved.get(t.merchant_raw)
        if hit is not None:
            category = hit[1] if hit[1] is not None else t.category
            normalized.append(dataclasses.replace(t, merchant_canonical=hit[0], category=category))
        else:
            # unresolved：保持原文与已有类别（含导入器 transfer 判定），流水线继续
            normalized.append(dataclasses.replace(t, merchant_canonical=t.merchant_raw))
    with db.transaction(conn):
        conn.executemany(
            "UPDATE transactions SET merchant_canonical=?, category=? WHERE source=? AND txn_id=?",
            (
                (t.merchant_canonical, t.category, t.source, t.txn_id)
                for t in normalized
                if t.category != CATEGORY_TRANSFER
            ),
        )
    txns[:] = normalized
    return result


def _rule_lookup(raw: str) -> tuple[str, str | None] | None:
    for pattern, canonical, category in RULE_PATTERNS:
        if pattern.search(raw):
            return (canonical, category)
    return None


def _default_llm_call(
    cfg: config.Config,
    on_usage: Callable[[str, int, int], None] | None = None,
    on_retry: Callable[[int, int], None] | None = None,
) -> LlmCall:
    from .client import llm_call_from_config

    return llm_call_from_config(cfg, on_usage=on_usage, on_retry=on_retry)
