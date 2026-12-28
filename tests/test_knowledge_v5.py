"""V5 tests for spending knowledge docs and opt-in external context lookup."""

from __future__ import annotations

import json
from pathlib import Path

from subhunter import db, knowledge
from subhunter import knowledge_tools as tools

REPO_KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent / "knowledge"


def _json_response(data: dict, headers: dict | None = None) -> tools.HTTPResult:
    return tools.HTTPResult(
        200, headers or {"content-type": "application/json"}, json.dumps(data).encode()
    )


class _RecordingMCPTransport:
    """Synthetic Streamable HTTP MCP transport that records every tools/call argument."""

    def __init__(self, *, readonly: bool = True, reply_text: str = "参考建议正文") -> None:
        self.readonly = readonly
        self.reply_text = reply_text
        self.tool_queries: list[str] = []
        self.methods: list[str] = []
        self.urls: list[str] = []

    def __call__(
        self, method: str, url: str, headers: dict, body: bytes | None, **kwargs: object
    ) -> tools.HTTPResult:
        self.urls.append(url)
        if method == "GET":
            html = '<a href="https://example.org/guide">Guide</a>'
            return tools.HTTPResult(200, {"content-type": "text/html"}, html.encode())
        assert body is not None
        payload = json.loads(body)
        rpc_method = payload["method"]
        self.methods.append(rpc_method)
        if rpc_method == "initialize":
            return _json_response(
                {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "protocolVersion": tools.PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "v5-test", "version": "1"},
                    },
                },
                {"content-type": "application/json", "mcp-session-id": "sess-v5"},
            )
        if rpc_method == "notifications/initialized":
            return tools.HTTPResult(202, {}, b"")
        if rpc_method == "tools/list":
            return _json_response(
                {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "tools": [
                            {
                                "name": "spending_ref",
                                "description": "Read-only spending reference",
                                "annotations": {
                                    "readOnlyHint": self.readonly,
                                    "destructiveHint": False,
                                },
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"query": {"type": "string"}},
                                    "required": ["query"],
                                },
                            }
                        ]
                    },
                }
            )
        assert rpc_method == "tools/call"
        self.tool_queries.append(payload["params"]["arguments"]["query"])
        return _json_response(
            {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "isError": False,
                    "content": [{"type": "text", "text": self.reply_text}],
                },
            }
        )


def _save_mcp(
    path: Path,
    *,
    url: str,
    allow_local: bool = False,
    builtin_search: bool = False,
    name: str = "spending-mcp",
) -> None:
    tools.save_settings(
        {
            "builtin_search": builtin_search,
            "builtin_pages": False,
            "mcp": {
                "enabled": True,
                "name": name,
                "url": url,
                "tool": "spending_ref",
                "query_field": "query",
                "allow_local": allow_local,
            },
        },
        path=path,
    )


def test_fts5_searches_budgeting_and_categories_docs():
    conn = db.connect(":memory:")
    try:
        hits_budget = knowledge.search(conn, REPO_KNOWLEDGE_DIR, "固定支出 弹性支出", limit=5)
        assert any(
            h.file == "budgeting.md" and h.section == "月度预算分配原则" for h in hits_budget
        )
        assert any(
            h.citation == "[来源: knowledge/budgeting.md#月度预算分配原则]" for h in hits_budget
        )

        hits_latte = knowledge.search(conn, REPO_KNOWLEDGE_DIR, "拿铁因子", limit=5)
        assert any(
            h.citation == "[来源: knowledge/budgeting.md#高频小额与拿铁因子]" for h in hits_latte
        )

        hits_review = knowledge.search(conn, REPO_KNOWLEDGE_DIR, "超前预警", limit=5)
        assert any(
            h.citation == "[来源: knowledge/budgeting.md#预算超前预警与月度复盘]"
            for h in hits_review
        )

        hits_cat = knowledge.search(conn, REPO_KNOWLEDGE_DIR, "digital_service", limit=5)
        assert any(h.citation == "[来源: knowledge/categories.md#十大消费分类]" for h in hits_cat)

        hits_boundary = knowledge.search(conn, REPO_KNOWLEDGE_DIR, "超市买菜", limit=5)
        assert any(
            h.citation == "[来源: knowledge/categories.md#分类边界规则]" for h in hits_boundary
        )

        hits_override = knowledge.search(conn, REPO_KNOWLEDGE_DIR, "category_overrides", limit=5)
        assert any(
            h.citation == "[来源: knowledge/categories.md#用户分类纠正]" for h in hits_override
        )
    finally:
        conn.close()


def test_knowledge_docs_contain_required_sections_and_ten_categories():
    budget_intro = knowledge.section_body(REPO_KNOWLEDGE_DIR, "budgeting.md", "月度预算分配原则")
    assert budget_intro is not None
    for term in ("固定支出", "弹性支出", "先控大头", "投资", "理财", "股票", "借贷"):
        assert term in budget_intro

    cat_table = knowledge.section_body(REPO_KNOWLEDGE_DIR, "categories.md", "十大消费分类")
    assert cat_table is not None
    for code in (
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
    ):
        assert f"`{code}`" in cat_table

    refund_sec = knowledge.section_body(REPO_KNOWLEDGE_DIR, "categories.md", "转账与退款处理")
    assert refund_sec is not None and "退款" in refund_sec and "转账" in refund_sec


def test_public_merchants_have_consumption_context_and_topics_exist(tmp_path: Path):
    for name, info in tools.PUBLIC_MERCHANTS.items():
        assert info.get("consumption_context"), f"{name} missing consumption_context"
        assert info.get("subscription_model")
        assert info.get("audit_context")

    local = tools.lookup_merchant("ChatGPT", path=tmp_path / "missing.json")
    assert "consumption_context" in local["profile"]
    assert "subscription_model" in local["profile"]

    assert tools.PUBLIC_SPENDING_TOPICS
    assert tools.public_topic("月度预算") == "月度预算"
    assert tools.public_topic("  MONTHLY BUDGET ") == "月度预算"
    assert tools.public_topic("月度预算 2026-09") is None


def test_is_external_context_enabled(tmp_path: Path):
    path = tmp_path / "knowledge-tools.json"
    assert tools.is_external_context_enabled(path=path) is False

    tools.save_settings({"builtin_search": True}, path=path)
    assert tools.is_external_context_enabled(path=path) is True

    tools.save_settings({"builtin_search": False, "builtin_pages": True}, path=path)
    assert tools.is_external_context_enabled(path=path) is True

    tools.save_settings(
        {
            "builtin_pages": False,
            "mcp": {"enabled": True, "url": "https://example.com/mcp"},
        },
        path=path,
    )
    assert tools.is_external_context_enabled(path=path) is True

    path.chmod(0o644)
    assert tools.is_external_context_enabled(path=path) is False


def test_lookup_external_context_disabled(tmp_path: Path):
    path = tmp_path / "knowledge-tools.json"

    def fail_transport(*args: object, **kwargs: object) -> tools.HTTPResult:
        raise AssertionError("disabled tool must not touch network")

    res = tools.lookup_external_context("月度预算", path=path, transport=fail_transport)
    assert res["status"] == "disabled"
    assert res["untrusted"] is True
    assert res["notice"] == tools.DISCLAIMER
    assert res["sources"] == []
    assert res["errors"] == []
    assert res["fetched_at"] is None


def test_lookup_external_context_remote_allowlist_and_blocks(tmp_path: Path):
    path = tmp_path / "knowledge-tools.json"
    _save_mcp(path, url="https://example.com/mcp", allow_local=False, name="remote-docs")
    transport = _RecordingMCPTransport(reply_text="外部参考：拿铁因子控制方法")

    # Curated Chinese topic sends ONLY canonical keyword to remote MCP.
    ok_topic = tools.lookup_external_context("拿铁因子", path=path, transport=transport)
    assert ok_topic["status"] == "ok"
    assert ok_topic["untrusted"] is True
    assert ok_topic["notice"] == tools.DISCLAIMER
    assert ok_topic["fetched_at"] is not None
    assert transport.tool_queries == [tools.PUBLIC_SPENDING_TOPICS["拿铁因子"]["keyword"]]
    assert len(ok_topic["sources"]) == 1
    src = ok_topic["sources"][0]
    assert src["provider"] == "remote-docs"
    assert src["kind"] == "mcp"
    assert src["fetched_at"] == ok_topic["fetched_at"]
    assert src["untrusted"] is True
    assert "拿铁因子" in src["text"]

    # Case-insensitive English topic keyword also permitted.
    ok_en = tools.lookup_external_context("  MONTHLY BUDGET ", path=path, transport=transport)
    assert ok_en["status"] == "ok"
    assert transport.tool_queries[-1] == "monthly budget"

    # Exact public merchant alias permitted.
    ok_merchant = tools.lookup_external_context("ChatGPT", path=path, transport=transport)
    assert ok_merchant["status"] == "ok"
    assert ok_merchant["untrusted"] is True
    assert ok_merchant["notice"] == tools.DISCLAIMER
    assert ok_merchant["fetched_at"] is not None
    assert "consumption_context" in ok_merchant["profile"]
    assert transport.tool_queries[-1] == "OpenAI"

    # Arbitrary free text, personal merchants, and PII are blocked without network calls.
    calls_before = len(transport.methods)
    for blocked_query in (
        "楼下张阿姨早餐店",
        "如何控制我的外卖支出",
        "OpenAI 个人账单",
        "13812345678",
        "user@example.com 预算",
        "尾号1234",
        "",
    ):
        blocked = tools.lookup_external_context(blocked_query, path=path, transport=transport)
        assert blocked["status"] == "blocked", f"expected blocked for {blocked_query!r}"
        assert blocked["untrusted"] is True
        assert blocked["notice"] == tools.DISCLAIMER
        assert blocked["sources"] == []
    assert len(transport.methods) == calls_before


def test_lookup_external_context_remote_url_with_allow_local_still_blocks_free_text(
    tmp_path: Path,
):
    path = tmp_path / "knowledge-tools.json"
    _save_mcp(path, url="https://example.com/mcp", allow_local=True)
    transport = _RecordingMCPTransport()

    blocked = tools.lookup_external_context("咖啡消费习惯", path=path, transport=transport)
    assert blocked["status"] == "blocked"
    assert not transport.methods


def test_lookup_external_context_local_loopback_mcp_gates(tmp_path: Path):
    path = tmp_path / "knowledge-tools.json"
    _save_mcp(
        path,
        url="http://127.0.0.1:9876/mcp",
        allow_local=True,
        builtin_search=True,
        name="local-notes",
    )
    transport = _RecordingMCPTransport(reply_text="本地笔记：通勤月卡对比")

    # Valid short query goes ONLY to local loopback MCP, never to remote builtin_search.
    ok = tools.lookup_external_context("  通勤方式省钱建议  ", path=path, transport=transport)
    assert ok["status"] == "ok"
    assert ok["untrusted"] is True
    assert ok["notice"] == tools.DISCLAIMER
    assert ok["fetched_at"] is not None
    assert transport.tool_queries == ["通勤方式省钱建议"]
    assert all(url == "http://127.0.0.1:9876/mcp" for url in transport.urls)
    src = ok["sources"][0]
    assert src["provider"] == "local-notes"
    assert src["kind"] == "mcp"
    assert src["fetched_at"] == ok["fetched_at"]
    assert src["untrusted"] is True
    assert "通勤月卡" in src["text"]

    # Boundary: exactly 120 chars is allowed.
    ok_120 = tools.lookup_external_context("省" * 120, path=path, transport=transport)
    assert ok_120["status"] == "ok"

    # Reject >120 chars, date patterns, currency/amount patterns, empty, and PII.
    calls_before = len(transport.methods)
    for bad in (
        "省" * 121,
        "   ",
        "2026-09 餐饮分析",
        "2026/09 消费复盘",
        "2026年9月 外卖",
        "本月花了 ¥50 喝咖啡",
        "单笔 ￥128 合理吗",
        "外卖 35.50 贵吗",
        "咖啡 30 元值不值",
        "联系 13812345678 查询",
        "邮箱 test@example.com",
        "银行卡尾号1234",
    ):
        res = tools.lookup_external_context(bad, path=path, transport=transport)
        assert res["status"] == "blocked", f"expected blocked for {bad!r}"
        assert res["untrusted"] is True
        assert res["notice"] == tools.DISCLAIMER
        assert res["sources"] == []
    assert len(transport.methods) == calls_before


def test_lookup_external_context_local_mcp_enforces_readonly_hint(tmp_path: Path):
    path = tmp_path / "knowledge-tools.json"
    _save_mcp(path, url="http://127.0.0.1:9876/mcp", allow_local=True)
    transport = _RecordingMCPTransport(readonly=False)

    res = tools.lookup_external_context("餐饮预算参考", path=path, transport=transport)
    assert res["status"] == "unavailable"
    assert res["untrusted"] is True
    assert res["errors"]
    assert not transport.tool_queries
    assert "tools/call" not in transport.methods


def test_lookup_external_context_builtin_search_topic_and_block(tmp_path: Path):
    path = tmp_path / "knowledge-tools.json"
    tools.save_settings({"builtin_search": True}, path=path)
    transport = _RecordingMCPTransport()

    ok = tools.lookup_external_context("月度复盘", path=path, transport=transport)
    assert ok["status"] == "ok"
    assert ok["untrusted"] is True
    assert ok["notice"] == tools.DISCLAIMER
    assert ok["fetched_at"] is not None
    assert len(ok["sources"]) == 1
    src = ok["sources"][0]
    assert src["provider"] == "DuckDuckGo"
    assert src["kind"] == "search"
    assert src["untrusted"] is True
    assert "https://example.org/guide" in src["text"]
    assert "monthly+spending+review" in transport.urls[0]

    blocked = tools.lookup_external_context("个人自由查询", path=path, transport=transport)
    assert blocked["status"] == "blocked"
    assert len(transport.urls) == 1
