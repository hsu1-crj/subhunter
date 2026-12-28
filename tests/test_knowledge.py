"""知识库测试：同步签名、检索兜底、引用格式。用临时目录自造 md（不依赖真知识库布局）。"""

from __future__ import annotations

import tomllib
from pathlib import Path

from subhunter import config, db, knowledge


def _write(dir_: Path, name: str, text: str) -> None:
    (dir_ / name).write_text(text, encoding="utf-8")


SAMPLE = """# 测试平台

头部的引言不应被索引。

## 自动续费

管理入口在「支付设置」里。

## 申诉与退款

在交易详情页发起投诉。
"""


def test_sync_then_skip_then_rebuild(tmp_path: Path):
    conn = db.connect(":memory:")
    kd = tmp_path / "knowledge"
    kd.mkdir()
    _write(kd, "demo.md", SAMPLE)

    assert knowledge.ensure_synced(conn, kd) is True  # 首次建索引
    assert knowledge.ensure_synced(conn, kd) is False  # 未变化 → 跳过
    (kd / "demo.md").write_text(SAMPLE + "\n## 新增节\n\n内容。\n", encoding="utf-8")
    assert knowledge.ensure_synced(conn, kd) is True  # 变化 → 重建
    n = conn.execute("SELECT COUNT(*) FROM knowledge_fts").fetchone()[0]
    assert n == 3  # 自动续费 / 申诉与退款 / 新增节；头部引言不进索引


def test_sync_missing_dir_yields_empty(tmp_path: Path):
    conn = db.connect(":memory:")
    assert knowledge.ensure_synced(conn, tmp_path / "nope") is True
    assert conn.execute("SELECT COUNT(*) FROM knowledge_fts").fetchone()[0] == 0
    assert knowledge.search(conn, tmp_path / "nope", "支付宝") == []


def test_search_cjk_falls_back_to_like(tmp_path: Path):
    conn = db.connect(":memory:")
    kd = tmp_path / "knowledge"
    kd.mkdir()
    _write(kd, "demo.md", SAMPLE)

    hits = knowledge.search(conn, kd, "设置")
    assert hits and hits[0].file == "demo.md" and hits[0].section == "自动续费"
    assert "[来源: knowledge/demo.md#自动续费]" == hits[0].citation


def test_search_cjk_trigram_match(tmp_path: Path):
    conn = db.connect(":memory:")
    kd = tmp_path / "knowledge"
    kd.mkdir()
    _write(kd, "demo.md", "# 测试\n\n## 说明\n\n请检查支付设置入口。\n")

    assert knowledge.ensure_synced(conn, kd) is True
    rows = conn.execute(
        "SELECT file FROM knowledge_fts WHERE knowledge_fts MATCH ?", ("支付设置",)
    ).fetchall()
    assert rows == [("demo.md",)]


def test_old_fts_index_rebuilds_with_trigram(tmp_path: Path):
    path = tmp_path / "demo.md"
    body = "请检查支付设置入口。"
    _write(tmp_path, path.name, f"# 测试\n\n## 说明\n\n{body}\n")
    stat = path.stat()
    old_signature = f"{path.name}:{stat.st_size}:{int(stat.st_mtime)}"
    conn = db.connect(":memory:")
    conn.executescript(
        "CREATE VIRTUAL TABLE knowledge_fts USING fts5(file UNINDEXED, section UNINDEXED, body);"
        "CREATE TABLE knowledge_meta(signature TEXT NOT NULL);"
    )
    conn.execute("INSERT INTO knowledge_meta VALUES (?)", (old_signature,))
    conn.execute("INSERT INTO knowledge_fts VALUES (?, ?, ?)", (path.name, "说明", body))
    query = "SELECT section FROM knowledge_fts WHERE knowledge_fts MATCH ?"
    assert conn.execute(query, ("支付设置",)).fetchall() == []

    assert knowledge.ensure_synced(conn, tmp_path) is True
    assert conn.execute(query, ("支付设置",)).fetchall() == [("说明",)]
    assert knowledge.ensure_synced(conn, tmp_path) is False


def test_search_english_match(tmp_path: Path):
    conn = db.connect(":memory:")
    kd = tmp_path / "knowledge"
    kd.mkdir()
    _write(
        kd,
        "demo.md",
        SAMPLE.replace(
            "在交易详情页发起投诉。", "File a complaint via the transaction detail page."
        ),
    )

    hits = knowledge.search(conn, kd, "complaint")
    assert hits and hits[0].section == "申诉与退款"


def test_search_empty_query(tmp_path: Path):
    conn = db.connect(":memory:")
    assert knowledge.search(conn, tmp_path, "  ") == []


def test_platform_hint_and_service_search(tmp_path: Path):
    conn = db.connect(":memory:")
    kd = tmp_path / "knowledge"
    kd.mkdir()
    _write(kd, "alipay.md", SAMPLE.replace("测试平台", "支付宝"))

    assert knowledge.platform_hint("支付宝") == "支付宝"
    assert knowledge.platform_hint("OpenAI") == "OpenAI"
    assert knowledge.platform_hint("某不知名商户") is None

    hits = knowledge.search_for_service(conn, kd, "支付宝")
    assert hits and hits[0].file == "alipay.md"
    # 未识别平台不能冒用支付宝专属章节；没有 generic.md 时明确无匹配。
    assert knowledge.search_for_service(conn, kd, "某不知名商户") == []
    _write(kd, "generic.md", "# 通用\n\n## 自动续费\n\n请到服务商核对。\n")
    fallback = knowledge.search_for_service(conn, kd, "某不知名商户")
    assert fallback and {hit.file for hit in fallback} == {"generic.md"}
    assert "尚无该平台专属指引" in knowledge.search_notice("某不知名商户", fallback)


def test_section_body_reads_export_section(tmp_path):
    from subhunter.knowledge import section_body

    _write(tmp_path, "alipay.md", SAMPLE)
    body = section_body(tmp_path, "alipay.md", "自动续费")
    assert body == "管理入口在「支付设置」里。"
    assert section_body(tmp_path, "alipay.md", "不存在的章节") is None
    assert section_body(tmp_path, "nope.md", "自动续费") is None


def test_packaged_knowledge_dir_preferred(tmp_path: Path):
    """wheel 安装后默认知识库在包内 subhunter/knowledge/。"""
    package_dir = tmp_path / "site-packages" / "subhunter"
    packaged = package_dir / "knowledge"
    packaged.mkdir(parents=True)
    _write(packaged, "alipay.md", SAMPLE)

    assert config._resolve_knowledge_dir(package_dir, tmp_path / "no-src") == packaged


def test_knowledge_dir_falls_back_to_repo_root(tmp_path: Path):
    """源码树没有包内副本时读仓库根 knowledge/（开发与测试路径）。"""
    package_dir = tmp_path / "repo" / "subhunter"
    package_dir.mkdir(parents=True)
    repo_knowledge = tmp_path / "repo" / "knowledge"
    repo_knowledge.mkdir()

    assert config._resolve_knowledge_dir(package_dir, tmp_path / "repo") == repo_knowledge


def test_packaged_knowledge_retrievable_outside_source_tree(tmp_path: Path):
    """模拟脱离源码目录：解析出的随包目录仍可检索并给出可回溯引用。"""
    package_dir = tmp_path / "site-packages" / "subhunter"
    packaged = package_dir / "knowledge"
    packaged.mkdir(parents=True)
    _write(packaged, "alipay.md", SAMPLE.replace("测试平台", "支付宝"))

    resolved = config._resolve_knowledge_dir(package_dir, tmp_path / "no-src")
    conn = db.connect(":memory:")
    hits = knowledge.search_for_service(conn, resolved, "支付宝")
    assert hits and hits[0].file == "alipay.md"
    assert hits[0].citation == "[来源: knowledge/alipay.md#自动续费]"


def test_wheel_ships_knowledge_directory():
    """打包契约：wheel 将仓库根 knowledge/ 拷进 subhunter/knowledge/。"""
    root = Path(__file__).resolve().parent.parent
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    wheel = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel["force-include"] == {"knowledge": "subhunter/knowledge"}
    assert (root / "knowledge" / "alipay.md").is_file()


def test_chinese_natural_queries_rank_platform_and_intent(tmp_path):
    conn = db.connect(":memory:")
    _write(
        tmp_path,
        "openai.md",
        "# OpenAI\n\n## 账单导出\n\n下载。\n"
        "\n## 申诉与退款\n\n联系支持。\n\n## 订阅管理\n\nCancel plan。\n",
    )
    _write(tmp_path, "apple.md", "# Apple\n\n## 退订步骤\n\n设置中取消。\n")
    for query in ("怎么取消ChatGPT自动续费", "如何取消 chat gpt", "OpenAI退订"):
        hits = knowledge.search(conn, tmp_path, query)
        assert hits[0].file == "openai.md" and hits[0].section == "订阅管理"
        assert {hit.file for hit in hits} == {"openai.md"}
    assert knowledge.search(conn, tmp_path, "ChatGPT怎么申请退款")[0].section == "申诉与退款"
    assert knowledge.search(conn, tmp_path, "如何导出OpenAI账单")[0].section == "账单导出"
    assert knowledge.search(conn, tmp_path, "苹果怎么退订")[0].file == "apple.md"
    assert "仅本机" in knowledge.search_notice("ChatGPT", hits)


def test_unknown_platform_and_like_wildcards_do_not_borrow_guides(tmp_path):
    conn = db.connect(":memory:")
    _write(tmp_path, "alipay.md", SAMPLE)
    assert knowledge.search(conn, tmp_path, "怎么取消陌生工具自动续费") == []
    assert knowledge.search(conn, tmp_path, "%") == []
    assert knowledge.search(conn, tmp_path, "_") == []
    assert "未找到" in knowledge.search_notice("陌生工具", [])
    assert knowledge.search_for_service(conn, tmp_path, "陌生工具", limit=0) == []
