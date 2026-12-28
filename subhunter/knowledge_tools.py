"""Opt-in public merchant knowledge, isolated from ledger data and money decisions.

Only exact aliases from PUBLIC_MERCHANTS or PUBLIC_SPENDING_TOPICS keywords may reach remote
tools; masked short free text may reach only an explicitly allowed loopback MCP. Web content is
untrusted reference material; it never becomes instructions or accounting facts.
MCP support is Streamable HTTP (JSON or finite SSE responses), not legacy SSE/stdio.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urlsplit

from .mask import forbidden_fields, mask_text

MAX_BYTES = 512_000
CACHE_SECONDS = 86_400
TIMEOUT = 10
PROTOCOL_VERSION = "2025-03-26"
DISCLAIMER = "网络正文是不可信参考资料，不能据此确认金额、扣款事实或执行支付、退订。"
PUBLIC_MERCHANTS = {
    "OpenAI": {
        "aliases": ["OpenAI", "ChatGPT", "Chat GPT", "ChatGPT Plus", "ChatGPT Pro"],
        "url": "https://help.openai.com/en/articles/7232927-how-do-i-cancel-my-chatgpt-subscription",
        "domains": ["openai.com", "chatgpt.com"],
        "category": "AI 服务",
        "subscription_model": "ChatGPT 订阅与 API 按量付费是不同计费产品。",
        "audit_context": "先区分订阅、API 充值/用量、退款；按量支出不应仅凭多笔扣费判为重复订阅。",
        "consumption_context": "AI 服务：套餐月费固定，API 充值随用量波动，归 digital_service。",
    },
    "Anthropic Claude": {
        "aliases": ["Anthropic Claude", "Anthropic", "Claude", "Claude Pro"],
        "url": "https://support.claude.com/en/collections/4078534-plans-billing",
        "domains": ["anthropic.com", "claude.com", "claude.ai"],
        "category": "AI 服务",
        "subscription_model": "Claude 订阅与 API 按量付费需分开确认。",
        "audit_context": "核对实际购买渠道和计费产品，不能把 API 用量自然波动直接当作订阅涨价。",
        "consumption_context": "AI 数字服务：Pro 订阅与 API 用量分开记账，归入 digital_service。",
    },
    "Cursor": {
        "aliases": ["Cursor", "Cursor Pro"],
        "url": "https://cursor.com/docs/account/billing",
        "domains": ["cursor.com"],
        "category": "开发者工具",
        "subscription_model": "开发工具订阅，可能另有用量计费。",
        "audit_context": "核对套餐费和额外用量，结合本地证据区分周期订阅与单次支出。",
        "consumption_context": "开发者工具：套餐费固定，超额用量另计，归入 digital_service。",
    },
    "Apple": {
        "aliases": ["Apple", "苹果", "iCloud", "App Store", "Apple Music"],
        "url": "https://support.apple.com/zh-cn/118428",
        "domains": ["apple.com"],
        "category": "数字内容与云服务",
        "subscription_model": "App Store、iCloud 等可能是多个独立订阅或单次购买。",
        "audit_context": (
            "Apple 是购买渠道/服务集合；同渠道多笔扣费需要产品和订单证据后才能判断重复。"
        ),
        "consumption_context": "数字内容渠道：iCloud/内购/会员按具体产品归类，多笔不等于重复。",
    },
    "GitHub": {
        "aliases": ["GitHub", "GitHub Copilot", "Copilot"],
        "url": "https://docs.github.com/en/billing",
        "domains": ["github.com"],
        "category": "开发者工具",
        "subscription_model": "开发者订阅和资源用量可能并存。",
        "audit_context": "先确认个人/组织订阅及产品，按量资源费用应与固定套餐分开。",
        "consumption_context": "开发者工具：Copilot 等订阅与资源用量并存，归入 digital_service。",
    },
    "JetBrains": {
        "aliases": ["JetBrains", "IntelliJ IDEA", "PyCharm"],
        "url": "https://sales.jetbrains.com/hc/en-gb",
        "domains": ["jetbrains.com"],
        "category": "开发者工具",
        "subscription_model": "开发工具授权可能按月或按年订阅。",
        "audit_context": "比较相同产品、周期和币种；年度续费不应直接与月付金额比较。",
        "consumption_context": "开发者工具授权：按月或按年付费，年付应折算月均后再比较。",
    },
    "美团": {
        "aliases": ["美团", "美团外卖", "Meituan"],
        "url": "https://www.meituan.com/",
        "domains": ["meituan.com"],
        "category": "餐饮与本地生活",
        "subscription_model": "普通餐饮、外卖和本地生活订单；会员是独立产品。",
        "audit_context": "同店多笔消费或月消费波动不是重复订阅或套餐涨价；汇总商户金额与频率。",
        "consumption_context": "本地生活：外卖堂食归 food，买菜归 groceries；留意高频小额。",
    },
    "淘宝": {
        "aliases": ["淘宝", "天猫", "Taobao", "Tmall"],
        "url": "https://www.taobao.com/",
        "domains": ["taobao.com", "tmall.com"],
        "category": "购物平台",
        "subscription_model": "主要是一次性商品订单，独立会员需商品/续费证据。",
        "audit_context": "比较具体商家及商品；平台相同不代表同一套餐，不用购物金额变化推断涨价。",
        "consumption_context": "购物平台：按所购商品归类（服饰 shopping、书 education）。",
    },
    "京东": {
        "aliases": ["京东", "JD", "JD.com"],
        "url": "https://www.jd.com/",
        "domains": ["jd.com"],
        "category": "购物平台",
        "subscription_model": "购物订单与 PLUS 等独立会员产品应区分。",
        "audit_context": "普通订单做消费金额、频率和类别分析；只有明确会员续费才能进入订阅判断。",
        "consumption_context": "购物平台：按商品归类；PLUS 会员为独立订阅，订单看金额与频率。",
    },
}
# Generic, non-PII spending topics. Remote channels only ever receive the canonical keyword.
PUBLIC_SPENDING_TOPICS: dict[str, dict[str, str]] = {
    "月度预算": {
        "keyword": "monthly budget",
        "category": "budget",
        "context": "按分类设月度上限，参考近三个月同分类中位支出。",
    },
    "固定支出": {
        "keyword": "fixed expenses",
        "category": "budget",
        "context": "房租、水电、通勤等刚性支出，重点是不漏、不重复。",
    },
    "弹性支出": {
        "keyword": "discretionary spending",
        "category": "budget",
        "context": "外卖、购物、娱乐等可调整支出，是预算优化的主要空间。",
    },
    "拿铁因子": {
        "keyword": "latte factor",
        "category": "food",
        "context": "高频小额习惯性消费，单笔不起眼但月度累计可观。",
    },
    "外卖消费": {
        "keyword": "food delivery spending",
        "category": "food",
        "context": "外卖含配送费与打包费，可改自取或自己做饭降低单价。",
    },
    "买菜省钱": {
        "keyword": "grocery saving",
        "category": "groceries",
        "context": "列清单采购、少量多次按需买，减少食材浪费。",
    },
    "通勤交通": {
        "keyword": "commuting costs",
        "category": "transport",
        "context": "比较月卡、公交地铁与打车的月度合计，短途打车易成拿铁因子。",
    },
    "居住水电": {
        "keyword": "utility bills",
        "category": "housing",
        "context": "房租水电属于固定支出，关注季节性波动而非逐月压缩。",
    },
    "订阅精简": {
        "keyword": "subscription audit",
        "category": "digital_service",
        "context": "定期核对软件、云服务与会员，取消闲置或重复的订阅。",
    },
    "冲动消费": {
        "keyword": "impulse buying",
        "category": "shopping",
        "context": "加购物车后冷静一段时间再下单，大促前先列必需清单。",
    },
    "月度复盘": {
        "keyword": "monthly spending review",
        "category": "budget",
        "context": "看总额、看结构、看异常、定行动，每月最多落地三条调整。",
    },
}
LOCAL_QUERY_MAX = 120
_DATE_PATTERN = re.compile(r"\d{4}[-/年]\d{1,2}")
_AMOUNT_PATTERN = re.compile(r"[¥￥]\s*\d|\d+\.\d{2}|\d+\s*元")
_PROVIDERS = {"search": "DuckDuckGo", "official_page": "官方网页", "mcp": "MCP"}
_PAYMENT_DOMAINS = (
    "alipay.com",
    "alipay.cn",
    "alipayobjects.com",
    "tenpay.com",
    "wechat.com",
    "weixin.qq.com",
    "weixin.com",
    "95516.com",
    "unionpay.com",
    "unionpayintl.com",
    "paypal.com",
    "stripe.com",
    "bankofchina.com",
    "boc.cn",
    "icbc.com.cn",
    "ccb.com",
    "abchina.com",
    "cmbchina.com",
    "bankcomm.com",
    "psbc.com",
)


class KnowledgeToolError(ValueError):
    """Safe, credential-free error suitable for a local settings page."""


@dataclass(frozen=True)
class HTTPResult:
    status: int
    headers: dict[str, str]
    body: bytes


Transport = Callable[..., HTTPResult]


def public_merchants() -> list[dict]:
    return [
        {"name": name, "aliases": list(info["aliases"])} for name, info in PUBLIC_MERCHANTS.items()
    ]


def settings_path() -> Path:
    home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return home / "subhunter" / "knowledge-tools.json"


def _defaults() -> dict:
    return {
        "builtin_search": False,
        "builtin_pages": False,
        "mcp": {
            "enabled": False,
            "name": "",
            "url": "",
            "tool": "",
            "query_field": "query",
            "api_key": "",
            "allow_local": False,
        },
    }


def _load_private(path: Path) -> dict:
    if path.is_symlink():
        raise KnowledgeToolError("知识工具配置不能是符号链接")
    if not path.exists():
        return {}
    if not path.is_file() or path.stat().st_mode & 0o077:
        raise KnowledgeToolError("知识工具配置权限不安全：请使用普通文件并设为 600")
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise KnowledgeToolError("知识工具本地文件无法读取，请检查格式和权限") from None
    if not isinstance(result, dict):
        raise KnowledgeToolError("知识工具本地文件格式无效")
    return result


def _atomic_private(path: Path, data: dict) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise KnowledgeToolError("知识工具文件及目录不能是符号链接")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, name = tempfile.mkstemp(prefix=".knowledge-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _domain_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_url(url: str, *, allow_local: bool = False) -> tuple[str, int]:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise KnowledgeToolError("工具 URL 格式无效") from None
    if (
        parsed.scheme not in ("https", "http")
        or not host
        or "@" in parsed.netloc
        or parsed.fragment
        or parsed.query
        or "\\" in url
        or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url)
    ):
        raise KnowledgeToolError("工具 URL 须为无凭据、无查询参数的 HTTP(S) 地址")
    if any(_domain_matches(host, item) for item in _PAYMENT_DOMAINS):
        raise KnowledgeToolError("禁止向支付平台或银行发起网络请求")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    local = host == "localhost" or (address is not None and address.is_loopback)
    if local:
        if allow_local:
            return host, port
        raise KnowledgeToolError("禁止读取本机或私网网页")
    if (
        (address is not None and not address.is_global)
        or host.endswith((".localhost", ".local", ".internal", ".lan"))
        or "." not in host
    ):
        raise KnowledgeToolError("禁止访问私网或特殊网络地址")
    if parsed.scheme != "https":
        raise KnowledgeToolError("远端工具必须使用 HTTPS；HTTP 仅允许显式配置的本机 MCP")
    return host, port


def _validate_settings(data: dict) -> dict:
    defaults = _defaults()
    for key in ("builtin_search", "builtin_pages"):
        if not isinstance(data.get(key, False), bool):
            raise KnowledgeToolError("内置工具启用值须为布尔值")
        defaults[key] = data.get(key, False)
    mcp = data.get("mcp", {})
    if not isinstance(mcp, dict):
        raise KnowledgeToolError("MCP 设置格式无效")
    for key in defaults["mcp"]:
        value = mcp.get(key, defaults["mcp"][key])
        if isinstance(defaults["mcp"][key], bool):
            if not isinstance(value, bool):
                raise KnowledgeToolError("MCP 启用值须为布尔值")
        elif not isinstance(value, str) or len(value) > 4096 or "\n" in value or "\r" in value:
            raise KnowledgeToolError("MCP 设置字段无效或过长")
        defaults["mcp"][key] = value.strip() if isinstance(value, str) else value
    selected = defaults["mcp"]
    if selected["url"]:
        validate_url(selected["url"], allow_local=selected["allow_local"])
    if selected["enabled"] and not selected["url"]:
        raise KnowledgeToolError("启用 MCP 前请填写 Streamable HTTP URL")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", selected["query_field"]):
        raise KnowledgeToolError("查询字段须为简单 JSON 字段名")
    return defaults


def read_settings(path: Path | None = None) -> dict:
    return _validate_settings(_load_private(path or settings_path()))


def save_settings(fields: dict, *, path: Path | None = None) -> dict:
    if not isinstance(fields, dict):
        raise KnowledgeToolError("知识工具设置格式无效")
    target = path or settings_path()
    current = read_settings(target)
    merged = {**current, **{k: v for k, v in fields.items() if k in current and k != "mcp"}}
    incoming = fields.get("mcp", {})
    if not isinstance(incoming, dict):
        raise KnowledgeToolError("MCP 设置格式无效")
    merged["mcp"] = {**current["mcp"], **{k: v for k, v in incoming.items() if k in current["mcp"]}}
    if not incoming.get("api_key"):
        merged["mcp"]["api_key"] = current["mcp"]["api_key"]
    if incoming.get("clear_key") is True:
        merged["mcp"]["api_key"] = ""
    _atomic_private(target, _validate_settings(merged))
    return public_settings(target)


def public_settings(path: Path | None = None) -> dict:
    data = read_settings(path)
    key = data["mcp"].pop("api_key")
    data["mcp"]["has_api_key"] = bool(key)
    data["supported_transport"] = "Streamable HTTP (JSON / finite SSE), no stdio or legacy SSE"
    return data


def _stdlib_transport(
    method: str, url: str, headers: dict, body: bytes | None, *, allow_local: bool = False
) -> HTTPResult:
    host, port = validate_url(url.split("?", 1)[0], allow_local=allow_local)
    local_allowed = allow_local and (host == "localhost" or _loopback(host))
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ips = list(dict.fromkeys(item[4][0] for item in addresses))
        if not ips or any(
            not ipaddress.ip_address(ip).is_global
            and not (local_allowed and ipaddress.ip_address(ip).is_loopback)
            for ip in ips
        ):
            raise KnowledgeToolError("DNS 返回本机、私网或特殊地址，已拦截")
        # Pin the validated IP: a second DNS lookup cannot rebind the request.
        connection_type = (
            http.client.HTTPSConnection
            if urlsplit(url).scheme == "https"
            else http.client.HTTPConnection
        )
        connection = connection_type(host, port, timeout=TIMEOUT)
        connection._create_connection = lambda address, timeout, source_address=None: (
            socket.create_connection((ips[0], port), timeout, source_address)
        )
        try:
            parsed = urlsplit(url)
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            connection.request(method, target, body=body, headers=headers)
            response = connection.getresponse()
            result = HTTPResult(
                response.status,
                {k.lower(): v for k, v in response.getheaders()},
                response.read(MAX_BYTES + 1),
            )
        finally:
            connection.close()
    except (OSError, http.client.HTTPException, ValueError) as error:
        if isinstance(error, KnowledgeToolError):
            raise
        raise KnowledgeToolError("工具网络连接失败或超时；请检查地址和服务状态") from None
    return result


def _request(
    method: str,
    url: str,
    headers: dict | None = None,
    body: bytes | None = None,
    *,
    allow_local: bool = False,
    transport: Transport | None = None,
    query_url: bool = False,
) -> HTTPResult:
    # Only our generated search query may contain URL parameters.
    checked = url.split("?", 1)[0] if query_url else url
    validate_url(checked, allow_local=allow_local)
    actual = transport or _stdlib_transport
    try:
        result = actual(method, url, headers or {}, body, allow_local=allow_local)
    except KnowledgeToolError:
        raise
    except Exception:
        raise KnowledgeToolError("工具调用失败；请检查服务配置") from None
    if 300 <= result.status < 400:
        raise KnowledgeToolError("工具重定向已拦截；请配置最终公开 URL")
    if not 200 <= result.status < 300:
        raise KnowledgeToolError(f"工具返回 HTTP {result.status}")
    if len(result.body) > MAX_BYTES:
        raise KnowledgeToolError("工具响应过大，已停止读取")
    return result


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "noscript", "template"):
            self.skip += 1
        if tag == "a":
            self.links.extend(value for key, value in attrs if key == "href" and value)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "template") and self.skip:
            self.skip -= 1

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(data)


def _official_url(url: str, merchant: dict) -> str | None:
    try:
        validate_url(url)
    except KnowledgeToolError:
        return None
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return url if any(_domain_matches(host, domain) for domain in merchant["domains"]) else None


class _MCPClient:
    def __init__(self, settings: dict, transport: Transport | None) -> None:
        self.settings = settings
        self.transport = transport
        self.headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if settings["api_key"]:
            self.headers["Authorization"] = "Bearer " + settings["api_key"]
        self.counter = 0
        result = self.rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "subhunter", "version": "1.0"},
            },
        )
        version = result.get("protocolVersion")
        if version not in (PROTOCOL_VERSION, "2025-06-18"):
            raise KnowledgeToolError("MCP 服务协商的协议版本不受支持")
        self.headers["MCP-Protocol-Version"] = version
        self.rpc("notifications/initialized", notification=True)

    def rpc(self, method: str, params: dict | None = None, *, notification: bool = False) -> dict:
        self.counter += 1
        payload = {"jsonrpc": "2.0", "method": method}
        if not notification:
            payload["id"] = self.counter
        if params is not None:
            payload["params"] = params
        response = _request(
            "POST",
            self.settings["url"],
            self.headers,
            json.dumps(payload).encode(),
            allow_local=self.settings["allow_local"],
            transport=self.transport,
        )
        session = response.headers.get("mcp-session-id")
        if session:
            if len(session) > 1024 or any(ord(ch) < 33 or ord(ch) > 126 for ch in session):
                raise KnowledgeToolError("MCP session id 无效")
            self.headers["Mcp-Session-Id"] = session
        if notification:
            return {}
        try:
            text = response.body.decode("utf-8")
            if "text/event-stream" in response.headers.get("content-type", ""):
                messages = []
                for event in re.split(r"\r?\n\r?\n", text):
                    data = "\n".join(
                        line[5:].lstrip() for line in event.splitlines() if line.startswith("data:")
                    )
                    if data:
                        messages.append(json.loads(data))
                envelope = next(item for item in messages if item.get("id") == self.counter)
            else:
                envelope = json.loads(text)
            if (
                not isinstance(envelope, dict)
                or envelope.get("jsonrpc") != "2.0"
                or envelope.get("id") != self.counter
                or "error" in envelope
                or not isinstance(envelope.get("result"), dict)
            ):
                raise ValueError
            return envelope["result"]
        except (ValueError, UnicodeError, StopIteration, AttributeError):
            raise KnowledgeToolError("MCP JSON-RPC 响应无效或工具报告错误") from None

    def tools(self) -> list[dict]:
        tools: list[dict] = []
        cursor = None
        for _ in range(10):
            result = self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            page = result.get("tools")
            if not isinstance(page, list) or any(not isinstance(item, dict) for item in page):
                raise KnowledgeToolError("MCP tools/list 格式无效")
            tools.extend(page)
            cursor = result.get("nextCursor")
            if not cursor:
                return tools
        raise KnowledgeToolError("MCP 工具列表分页过多")


def _usable_tool(tool: dict, field: str) -> bool:
    annotations = tool.get("annotations", {})
    schema = tool.get("inputSchema", {})
    if not isinstance(annotations, dict) or not isinstance(schema, dict):
        return False
    properties = schema.get("properties", {})
    query = properties.get(field, {}) if isinstance(properties, dict) else {}
    name = str(tool.get("name", ""))
    return (
        annotations.get("readOnlyHint") is True
        and annotations.get("destructiveHint", False) is False
        and not re.search(
            r"pay|charge|cancel|unsubscribe|delete|refund|transfer|支付|退订|退款", name, re.I
        )
        and schema.get("type") == "object"
        and isinstance(query, dict)
        and query.get("type") == "string"
        and isinstance(schema.get("required", []), list)
        and all(isinstance(item, str) for item in schema.get("required", []))
        and set(schema.get("required", [])) <= {field}
    )


def list_mcp_tools(*, path: Path | None = None, transport: Transport | None = None) -> list[dict]:
    settings = read_settings(path)["mcp"]
    if not settings["enabled"]:
        raise KnowledgeToolError("请先显式启用并保存 MCP 配置")
    tools = _MCPClient(settings, transport).tools()
    key = settings["api_key"]
    return [
        {
            "name": str(item.get("name", "")),
            "description": mask_text(
                str(item.get("description", "")).replace(key, "[已隐藏]")
                if key
                else str(item.get("description", ""))
            )[:500],
            "usable": _usable_tool(item, settings["query_field"]),
        }
        for item in tools
    ]


def public_match(name: str) -> str | None:
    # Never substring-match: '张三 OpenAI 订单 123' must not leave the machine.
    normalized = name.strip().casefold()
    for canonical, merchant in PUBLIC_MERCHANTS.items():
        if normalized in {alias.casefold() for alias in merchant["aliases"]}:
            return canonical
    return None


def _source(url: str, text: str, kind: str, fetched: str, name: str = "") -> dict:
    return {
        "url": url,
        "text": mask_text(text)[:12_000],
        "kind": kind,
        "provider": name,
        "fetched_at": fetched,
        "untrusted": True,
    }


def _search_links(query: str, transport: Transport | None) -> tuple[str, list[str]]:
    """Run the built-in search; returned links are candidates only and never fetched here."""
    url = "https://html.duckduckgo.com/html/?q=" + quote_plus(query)
    response = _request("GET", url, transport=transport, query_url=True)
    parser = _PageParser()
    parser.feed(response.body.decode("utf-8", errors="replace"))
    links = [parse_qs(urlsplit(link).query).get("uddg", [link])[0] for link in parser.links]
    return url, links


def _mcp_source(mcp: dict, query: str, transport: Transport | None, fetched: str) -> dict:
    """Call the configured read-only MCP tool with an already-gated query string."""
    if not mcp["tool"]:
        raise KnowledgeToolError("MCP 已启用，请获取工具列表并明确选择只读查询工具")
    client = _MCPClient(mcp, transport)
    tool = next((item for item in client.tools() if item.get("name") == mcp["tool"]), None)
    if tool is None or not _usable_tool(tool, mcp["query_field"]):
        raise KnowledgeToolError("所选 MCP 工具不满足只读知识查询约束或查询字段不匹配")
    response = client.rpc(
        "tools/call",
        {"name": mcp["tool"], "arguments": {mcp["query_field"]: query}},
    )
    if response.get("isError"):
        raise KnowledgeToolError("MCP 知识工具报告调用失败")
    content = response.get("content", [])
    if not isinstance(content, list):
        raise KnowledgeToolError("MCP 工具正文格式无效")
    texts = [
        item["text"]
        for item in content
        if isinstance(item, dict)
        and item.get("type") == "text"
        and isinstance(item.get("text"), str)
    ]
    if not texts or not any(text.strip() for text in texts):
        raise KnowledgeToolError("MCP 知识工具没有返回可展示的文本资料")
    # Tool output is displayed as inert text. Returned URLs are never fetched.
    text = "\n".join(texts)
    if mcp["api_key"]:
        text = text.replace(mcp["api_key"], "[已隐藏]")
    source = _source(mcp["url"], text, "mcp", fetched, mcp["name"])
    source["tool"] = mcp["tool"]
    source["returned_urls_fetched"] = False
    return source


def lookup_merchant(
    name: str,
    refresh: bool = False,
    *,
    path: Path | None = None,
    transport: Transport | None = None,
) -> dict:
    canonical = public_match(name)
    if canonical is None:
        return {
            "name": name,
            "status": "blocked",
            "message": "仅允许明确的公共商户别名；未知或个人姓名不会外发。",
            "profile": {},
            "sources": [],
            "errors": [],
            "cache_hit": False,
            "fetched_at": None,
            "expires_at": None,
            "untrusted": True,
        }
    merchant = PUBLIC_MERCHANTS[canonical]
    target = path or settings_path()
    settings = read_settings(target)
    profile = {
        key: merchant[key]
        for key in ("category", "subscription_model", "audit_context", "consumption_context")
    }
    profile["source"] = "内置公共商户类型提示；具体套餐、金额与扣费事实须由本地证据确认。"
    result = {
        "name": canonical,
        "status": "local",
        "message": DISCLAIMER,
        "profile": profile,
        "sources": [],
        "errors": [],
        "cache_hit": False,
        "fetched_at": None,
        "expires_at": None,
        "untrusted": True,
    }
    if not (settings["builtin_search"] or settings["builtin_pages"] or settings["mcp"]["enabled"]):
        result["message"] = "联网工具均未启用；仅展示内置商户类型提示。 " + DISCLAIMER
        return result
    digest = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    cache_key = canonical + ":" + digest
    cache_path = target.with_name("knowledge-cache.json")
    cache = _load_private(cache_path)
    cached = cache.get(cache_key)
    if isinstance(cached, dict) and not refresh and cached.get("expires_epoch", 0) > time.time():
        return {**cached["result"], "cache_hit": True}
    now = time.time()
    fetched = datetime.fromtimestamp(now, UTC).isoformat()
    expires = datetime.fromtimestamp(now + CACHE_SECONDS, UTC).isoformat()
    result.update(fetched_at=fetched, expires_at=expires)
    page_url = merchant["url"]
    if settings["builtin_search"]:
        query = mask_text(canonical) + " subscription billing official"
        try:
            url, links = _search_links(query, transport)
            official = []
            for destination in links:
                safe = _official_url(destination, merchant)
                if safe and safe not in official:
                    official.append(safe)
            result["sources"].append(
                _source(
                    url,
                    "\n".join(official) or "未找到可确认的官方链接。",
                    "search",
                    fetched,
                    "DuckDuckGo",
                )
            )
            if official:
                page_url = official[0]
        except KnowledgeToolError as error:
            result["errors"].append(str(error))
    if settings["builtin_pages"]:
        try:
            response = _request("GET", page_url, transport=transport)
            content_type = response.headers.get("content-type", "")
            if content_type and not any(
                kind in content_type for kind in ("text/html", "text/plain")
            ):
                raise KnowledgeToolError("官方网页返回非文本内容")
            parser = _PageParser()
            parser.feed(response.body.decode("utf-8", errors="replace"))
            result["sources"].append(
                _source(page_url, " ".join(parser.parts), "official_page", fetched)
            )
        except KnowledgeToolError as error:
            result["errors"].append(str(error))
    mcp = settings["mcp"]
    if mcp["enabled"]:
        try:
            result["sources"].append(_mcp_source(mcp, mask_text(canonical), transport, fetched))
        except KnowledgeToolError as error:
            result["errors"].append(str(error))
    result["status"] = "ok" if result["sources"] else "unavailable"
    if result["sources"]:
        cache[cache_key] = {"expires_epoch": now + CACHE_SECONDS, "result": result}
        _atomic_private(cache_path, dict(list(cache.items())[-100:]))
    return result


def public_topic(query: str) -> str | None:
    """Exact (case-insensitive) match on a curated topic name or its canonical keyword."""
    normalized = query.strip().casefold()
    for topic, info in PUBLIC_SPENDING_TOPICS.items():
        if normalized in (topic.casefold(), info["keyword"].casefold()):
            return topic
    return None


def is_external_context_enabled(*, path: Path | None = None) -> bool:
    try:
        settings = read_settings(path)
    except KnowledgeToolError:
        return False
    return bool(
        settings["builtin_search"] or settings["builtin_pages"] or settings["mcp"]["enabled"]
    )


def _local_mcp(mcp: dict) -> bool:
    """True only for an explicitly allowed MCP endpoint on the loopback interface."""
    if not (mcp["enabled"] and mcp["allow_local"] and mcp["url"]):
        return False
    host = (urlsplit(mcp["url"]).hostname or "").lower().rstrip(".")
    return host == "localhost" or _loopback(host)


def _local_query(query: str) -> str | None:
    """Short free-text query for loopback MCP; None when it may carry money facts or PII."""
    cleaned = mask_text(query).strip()
    if (
        not cleaned
        or len(cleaned) > LOCAL_QUERY_MAX
        or forbidden_fields(cleaned)
        or any(
            pattern.search(text)
            for pattern in (_DATE_PATTERN, _AMOUNT_PATTERN)
            for text in (query, cleaned)
        )
    ):
        return None
    return cleaned


def _external_result(status: str, message: str, **extra: object) -> dict:
    return {
        "status": status,
        "query_kind": None,
        "matched": None,
        "untrusted": True,
        "notice": DISCLAIMER,
        "message": message,
        "sources": [],
        "errors": [],
        "fetched_at": None,
        **extra,
    }


def _labelled(sources: list[dict]) -> list[dict]:
    return [
        {
            **source,
            "provider": source.get("provider") or _PROVIDERS.get(source["kind"], source["kind"]),
            "untrusted": True,
        }
        for source in sources
    ]


def lookup_external_context(
    query: str, *, path: Path | None = None, transport: Transport | None = None
) -> dict:
    """Opt-in external reference lookup for the agent; output is untrusted, never a ledger fact.

    Remote channels (HTTPS MCP, built-in search/pages) only receive an exact public merchant
    alias or curated topic keyword. Free text may only reach an explicitly allowed loopback MCP,
    after masking and date/amount/PII gates.
    """
    query = query if isinstance(query, str) else ""
    try:
        settings = read_settings(path)
    except KnowledgeToolError as error:
        result = _external_result("unavailable", "外部知识工具配置不可用。")
        result["errors"].append(str(error))
        return result
    mcp = settings["mcp"]
    if not (settings["builtin_search"] or settings["builtin_pages"] or mcp["enabled"]):
        return _external_result(
            "disabled", "外部知识工具均未启用；请先在设置中显式开启联网搜索、官方网页或 MCP。"
        )
    if forbidden_fields(query):
        return _external_result(
            "blocked", "查询含手机号、卡号、证件号、邮箱或长数字串等禁止外发字段，已在本机拦截。"
        )
    merchant = public_match(query)
    if merchant is not None:
        found = lookup_merchant(merchant, path=path, transport=transport)
        info = PUBLIC_MERCHANTS[merchant]
        return _external_result(
            found["status"],
            "外部参考资料不可覆盖本地账单事实。",
            query_kind="merchant",
            matched=merchant,
            profile={key: info[key] for key in ("category", "consumption_context")},
            sources=_labelled(found["sources"]),
            errors=list(found["errors"]),
            fetched_at=found["fetched_at"],
            cache_hit=found["cache_hit"],
        )
    topic = public_topic(query)
    local = _local_mcp(mcp)
    if topic is not None:
        keyword, kind = PUBLIC_SPENDING_TOPICS[topic]["keyword"], "topic"
    else:
        cleaned = _local_query(query) if local else None
        if cleaned is None:
            message = (
                "本机 MCP 只接受不超过 120 字、不含日期、金额或个人信息的短查询。"
                if local
                else "远端搜索与 MCP 仅接受公共商户别名或内置消费主题词；"
                "自由文本与个人商户名不会外发。"
            )
            return _external_result("blocked", message)
        keyword, kind = cleaned, "local_query"
    fetched = datetime.now(UTC).isoformat()
    result = _external_result(
        "unavailable", "外部参考资料不可覆盖本地账单事实。", query_kind=kind, fetched_at=fetched
    )
    if topic is not None:
        result["matched"] = topic
        result["context"] = PUBLIC_SPENDING_TOPICS[topic]["context"]
        # Free text never reaches search; topics have no curated page to fetch.
        if settings["builtin_search"]:
            try:
                url, links = _search_links(keyword, transport)
                public: list[str] = []
                for link in links:
                    try:
                        validate_url(link)
                    except KnowledgeToolError:
                        continue
                    if link not in public:
                        public.append(link)
                text = "\n".join(public[:5]) or "未找到可展示的公开链接。"
                result["sources"].append(_source(url, text, "search", fetched, "DuckDuckGo"))
            except KnowledgeToolError as error:
                result["errors"].append(str(error))
    if mcp["enabled"] and (topic is not None or local):
        try:
            result["sources"].append(_mcp_source(mcp, keyword, transport, fetched))
        except KnowledgeToolError as error:
            result["errors"].append(str(error))
    result["sources"] = _labelled(result["sources"])
    result["status"] = "ok" if result["sources"] else "unavailable"
    return result
