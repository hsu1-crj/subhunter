"""Official CNY token price snapshots. Unknown providers and models stay unpriced.

Amounts are integer micro-yuan; all priced usage is an estimate, never a bill.
See docs/PRICING.md for source, refresh rules and limitations.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

MICROS_PER_YUAN = 1_000_000

ENV_PRICE_INPUT = "SUBHUNTER_LLM_PRICE_INPUT"
ENV_PRICE_OUTPUT = "SUBHUNTER_LLM_PRICE_OUTPUT"

SNAPSHOT_DATE = "2026-10-31"
STALE_AFTER_DAYS = 90
DEEPSEEK_SOURCE = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing.md"
GLM_SOURCE = "https://docs.bigmodel.cn/cn/guide/start/pricing.md"
PRICE_CACHE = Path.home() / ".local" / "share" / "subhunter" / "prices.json"
SOURCES = {"deepseek": DEEPSEEK_SOURCE, "glm": GLM_SOURCE}
BASIS = {
    "deepseek": "CNY / 1M tokens; peak, uncached input and output; cache savings excluded",
    "glm": "CNY / 1M tokens; standard uncached text input and output; cache savings excluded",
}


@dataclass(frozen=True)
class ModelPrice:
    """单价：微元 / 百万 tokens（输入、输出分开计费）。"""

    input_micros_per_mtok: int
    output_micros_per_mtok: int


@dataclass(frozen=True)
class PricingStatus:
    provider: str | None
    price: ModelPrice | None
    source_url: str | None
    as_of: str | None
    basis: str | None
    stale: bool
    estimate: bool


def _price(yuan_input: str, yuan_output: str) -> ModelPrice:
    """Parse exact CNY decimals into integer micro-yuan; never round to zero."""

    def convert(raw: str) -> int:
        value = Decimal(raw)
        if not value.is_finite() or value < 0 or value.as_tuple().exponent < -6:
            raise ValueError("Invalid price precision")
        micros = value * MICROS_PER_YUAN
        if micros != micros.to_integral_value():
            raise ValueError("Invalid price precision")
        return int(micros)

    return ModelPrice(convert(yuan_input), convert(yuan_output))


# DeepSeek's peak uncached rate gives an upper estimate for token-only billing.
# GLM tiered/temporary rates are omitted: usage does not encode the billing tier.
PRICE_TABLE: dict[tuple[str, str], ModelPrice] = {
    ("deepseek", "deepseek-flash"): _price("2", "8"),
    ("deepseek", "deepseek-v4-flash"): _price("2", "8"),
    ("deepseek", "deepseek-v4-flash-vision-exp"): _price("2", "8"),
    ("deepseek", "deepseek-v4-pro"): _price("9", "27"),
    ("glm", "glm-5.3"): _price("8", "28"),
    ("glm", "glm-5.3-flash"): _price("0.8", "2.8"),
    ("glm", "glm-5.3-flashx"): _price("2", "7"),
    ("glm", "glm-5.2"): _price("8", "28"),
    ("glm", "glm-4.7-flashx"): _price("0.5", "3"),
    ("glm", "glm-4-plus"): _price("5", "5"),
    ("glm", "glm-4-air-250414"): _price("0.5", "0.5"),
    ("glm", "glm-4-long"): _price("1", "1"),
    ("glm", "glm-z1-air"): _price("0.5", "0.5"),
}


def provider_for(base_url: str | None) -> str | None:
    """Recognize only the official OpenAI-compatible API origins and paths."""
    try:
        url = urlsplit(base_url or "")
        if url.scheme != "https" or "@" in url.netloc or url.port not in (None, 443):
            return None
        if url.hostname is None:
            return None
    except ValueError:
        return None
    host, path = (url.hostname or "").lower(), url.path.rstrip("/")
    if url.query or url.fragment:
        return None
    if host == "api.deepseek.com" and path in ("", "/v1"):
        return "deepseek"
    if host == "open.bigmodel.cn" and path == "/api/paas/v4":
        return "glm"
    return None


def _cached_prices() -> tuple[dict[tuple[str, str], ModelPrice], dict[str, str]]:
    """Use a validated local refresh only; malformed caches fall back to bundled values."""
    try:
        data = json.loads(PRICE_CACHE.read_text(encoding="utf-8"))
        dates = data["dates"]
        entries = data["prices"]
        if data["schema"] != 1 or set(dates) != set(SOURCES):
            raise ValueError("Invalid cache schema")
        for stamp in dates.values():
            if not isinstance(stamp, str) or not SNAPSHOT_DATE <= stamp <= date.today().isoformat():
                raise ValueError("Invalid date")
            if date.fromisoformat(stamp).isoformat() != stamp:
                raise ValueError("Invalid date format")
        if set(entries) != {f"{provider}/{model}" for provider, model in PRICE_TABLE}:
            raise ValueError("Incomplete cache")
        prices = PRICE_TABLE.copy()
        for key, pair in entries.items():
            provider, model = key.split("/", 1)
            if (provider, model) not in PRICE_TABLE or not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("Invalid model")
            if any(type(value) is not int or value < 0 for value in pair):
                raise ValueError("Invalid price")
            prices[provider, model] = ModelPrice(*pair)
        return prices, dates
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return PRICE_TABLE, {provider: SNAPSHOT_DATE for provider in SOURCES}


def pricing_status(base_url: str | None, model: str | None) -> PricingStatus:
    """Resolved provider and exact model; missing price means NULL cost."""
    provider = provider_for(base_url)
    override = _env_price()
    if override is not None:
        return PricingStatus(
            provider, override, None, None, "manual env CNY / 1M tokens", False, True
        )
    if not provider or not model:
        return PricingStatus(provider, None, None, None, None, False, False)
    prices, dates = _cached_prices()
    price = prices.get((provider, model.strip().lower()))
    if price is None:
        return PricingStatus(provider, None, None, None, None, False, False)
    stamp = dates[provider]
    return PricingStatus(
        provider,
        price,
        SOURCES[provider],
        stamp,
        BASIS[provider],
        (date.today() - date.fromisoformat(stamp)).days > STALE_AFTER_DAYS,
        True,
    )


def _env_price() -> ModelPrice | None:
    """环境变量覆盖（元/百万 tokens）；缺任一项即视为未配置。"""
    raw_in = os.environ.get(ENV_PRICE_INPUT, "").strip()
    raw_out = os.environ.get(ENV_PRICE_OUTPUT, "").strip()
    if not raw_in or not raw_out:
        return None
    try:
        price = _price(raw_in, raw_out)
    except (InvalidOperation, ValueError):
        return None
    return price


def price_for(model: str, base_url: str | None = None) -> ModelPrice | None:
    """Resolve exact provider/model prices or an explicitly configured manual rate."""
    return pricing_status(base_url, model).price


def estimate_micros(
    model: str, prompt_tokens: int, completion_tokens: int, base_url: str | None = None
) -> int | None:
    """Estimate integer micro-yuan; unknown prices are NULL, not zero."""
    price = price_for(model, base_url)
    if price is None:
        return None
    return (
        prompt_tokens * price.input_micros_per_mtok
        + completion_tokens * price.output_micros_per_mtok
    ) // 1_000_000


def _markdown_prices(provider: str, text: str) -> dict[str, ModelPrice]:
    """Accept only the known official Markdown table layout and all tracked rows."""
    if provider == "deepseek":
        if "# 模型 & 价格" not in text or "百万tokens输入" not in text:
            raise ValueError("DeepSeek Markdown layout changed")
        if not any(
            line.startswith("| 模型") and "deepseek-flash(1)" in line and "deepseek-v4-pro" in line
            for line in text.splitlines()
        ):
            raise ValueError("DeepSeek model headings changed")
        rows = [line.split("|") for line in text.splitlines() if line.startswith("| 价格(2)")]
        input_row = next(
            (
                row
                for row in rows
                if len(row) == 7 and "（缓存未命中）" in row[2] and "高峰时段" in row[3]
            ),
            None,
        )
        output_row = next(
            (
                row
                for row in rows
                if len(row) == 7 and "百万tokens输出" in row[2] and "高峰时段" in row[3]
            ),
            None,
        )
        if input_row is None or output_row is None:
            raise ValueError("DeepSeek pricing tiers changed")

        def cell(row: list[str], index: int) -> str:
            return row[index].strip().removesuffix("元")

        flash = _price(cell(input_row, 4), cell(output_row, 4))
        pro = _price(cell(input_row, 5), cell(output_row, 5))
        if "旧模型名 `deepseek-v4-flash`、`deepseek-v4-flash-vision-exp`" not in text:
            raise ValueError("DeepSeek legacy model terms changed")
        return {
            "deepseek-flash": flash,
            "deepseek-v4-flash": flash,
            "deepseek-v4-flash-vision-exp": flash,
            "deepseek-v4-pro": pro,
        }
    if provider == "glm":
        if "# API 定价" not in text or "元/百万 Tokens" not in text:
            raise ValueError("GLM Markdown layout changed")
        tracked = {model for name, model in PRICE_TABLE if name == "glm"}
        results: dict[str, ModelPrice] = {}
        for line in text.splitlines():
            cells = [cell.strip() for cell in line.split("|")]
            if len(cells) < 6 or cells[1].lower() not in tracked:
                continue
            model = cells[1].lower()
            if "输入长度" in cells[2] or cells[2].startswith("输入 "):
                raise ValueError("GLM model now has multiple price tiers")
            if model in results:
                raise ValueError("GLM model duplicated")
            results[model] = _price(cells[3], cells[4])
        if set(results) != tracked:
            raise ValueError("GLM supported models missing or tiered")
        return results
    raise ValueError("Unknown provider")


def refresh_prices() -> dict[str, str]:
    """Explicitly fetch the two official Markdown price sheets and atomically validate/cache.

    Raises on schema changes or network errors; the previous valid snapshot stays intact.
    """
    prices: dict[tuple[str, str], ModelPrice] = {}
    for provider, url in SOURCES.items():
        request = Request(url, headers={"Accept": "text/markdown"})
        with urlopen(request, timeout=10) as response:
            if response.geturl() != url:
                raise ValueError("Unexpected pricing source redirect")
            raw = response.read(512_001)
        if len(raw) > 512_000:
            raise ValueError("Pricing source too large")
        for model, price in _markdown_prices(provider, raw.decode("utf-8")).items():
            prices[provider, model] = price
    if prices.keys() != PRICE_TABLE.keys():
        raise ValueError("Incomplete pricing snapshot")
    stamp = date.today().isoformat()
    dates = {provider: stamp for provider in SOURCES}
    payload = {
        "schema": 1,
        "dates": dates,
        "prices": {
            f"{provider}/{model}": [price.input_micros_per_mtok, price.output_micros_per_mtok]
            for (provider, model), price in prices.items()
        },
    }
    PRICE_CACHE.parent.mkdir(parents=True, exist_ok=True)
    temporary = PRICE_CACHE.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(PRICE_CACHE)
    return dates


def format_micros(micros: int) -> str:
    """微元 → 元字符串（纯整数运算，至少两位小数）。"""
    sign = "-" if micros < 0 else ""
    a = abs(micros)
    whole, frac = divmod(a, MICROS_PER_YUAN)
    digits = f"{frac:06d}".rstrip("0")
    if len(digits) < 2:
        digits = (digits + "00")[:2]
    return f"{sign}{whole}.{digits}"


def make_sink(
    conn: sqlite3.Connection, purpose: str, base_url: str | None = None
) -> Callable[[str, int, int], None]:
    """构造 usage 回调：每次 LLM 调用把 token 用量与估算成本写入 llm_calls。

    作为依赖注入点传给 client.chat_json 的 on_usage；写库失败不拖垮 LLM 调用
    （成本观测是尽力而为，与 trace 同一原则）。
    """

    def sink(model: str, prompt_tokens: int, completion_tokens: int) -> None:
        from .. import db

        try:
            db.record_llm_call(
                conn,
                model=model,
                purpose=purpose,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_micros=estimate_micros(model, prompt_tokens, completion_tokens, base_url),
            )
        except sqlite3.Error:  # 成本观测尽力而为，失败不拖垮 LLM 调用
            pass

    return sink
