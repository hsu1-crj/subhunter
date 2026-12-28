"""微调数据导出测试：样本结构、真值、脱敏红线（§1.3）、CLI 计数。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from subhunter import cli, db
from subhunter.dataset import (
    UnsafeOutputPathError,
    UnsafeSampleError,
    ensure_output_path,
    export_records,
    sample_record,
    write_jsonl,
)
from subhunter.llm import prompts
from subhunter.mask import MASK_PHONE

# 合成手机号：不在源码里写 11 位连续数字，避免被当成真实数据误判
_SYNTHETIC_PHONE = "1" + "3800000001"


def _seed_cache(conn, rows) -> None:
    with conn:
        for raw, canonical, category, hits in rows:
            conn.execute(
                "INSERT INTO merchant_cache(raw, canonical, category, hits) VALUES (?,?,?,?)",
                (raw, canonical, category, hits),
            )


def test_sample_record_matches_online_normalize_shape():
    rec = sample_record("CURSOR 月费订单 99887700", "Cursor", "ai")
    roles = [m["role"] for m in rec["messages"]]
    assert roles == ["system", "user", "assistant"]
    assert rec["messages"][0]["content"] == prompts.NORMALIZE_SYSTEM_V6
    assert rec["messages"][1]["content"] == prompts.normalize_user("CURSOR 月费订单 *号*")
    assert "99887700" not in rec["messages"][1]["content"]  # ≥7 位数字串不出网
    assert json.loads(rec["messages"][2]["content"]) == {"canonical": "Cursor", "category": "ai"}


def test_sample_record_scrubs_personal_data(tmp_path):
    """红线 §1.3：导出样本不得含手机号/长数字串。"""
    rec = sample_record("某商户 13800138000 订单 123456789", "某商户", None)
    user = rec["messages"][1]["content"]
    assert "13800138000" not in user and "123456789" not in user
    assert "*手机号*" in user


def test_export_records_category_and_skip(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    _seed_cache(
        conn,
        [
            ("raw-a", "OpenAI", "ai", 3),
            ("raw-b", "网易云音乐", None, 1),
            ("raw-c", "冷门", "other", 0),
        ],
    )
    records, stats = export_records(conn)
    assert stats.samples == 3 and stats.skipped_empty == 0
    assert stats.categories == {"ai": 1, "other": 2}
    assert json.loads(records[1]["messages"][2]["content"])["category"] == "other"  # 缺类别补齐

    records, stats = export_records(conn, min_hits=1)
    assert stats.samples == 2 and stats.skipped_empty == 1


def test_write_jsonl_roundtrip(tmp_path):
    out = tmp_path / "sub" / "d.jsonl"
    rec = sample_record("Cursor", "Cursor", "ai")
    assert write_jsonl(out, [rec]) == 1
    lines = out.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0]) == rec


def test_cli_export_dataset(capsys, monkeypatch, tmp_path):
    dbfile = tmp_path / "t.db"
    conn = db.connect(dbfile)
    _seed_cache(conn, [("raw-a", "OpenAI", "ai", 2)])
    conn.close()
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(dbfile))
    out = tmp_path / "out.jsonl"
    assert cli.main(["export-dataset", "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "已导出 1 条微调样本" in printed and "ai=1" in printed
    assert out.exists()


def test_cli_export_empty_hints(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(tmp_path / "empty.db"))
    out = tmp_path / "out.jsonl"
    assert cli.main(["export-dataset", "--out", str(out)]) == 0
    captured = capsys.readouterr()
    assert "已导出 0 条" in captured.out
    assert "缓存为空" in captured.err


def test_exported_file_is_gitignored():
    ignore = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8")
    assert "*.jsonl" in ignore  # 导出物含商户串，永不入库


# ---- ① 隐私边界：输入 / 标签 / 额外轮次 ----


def test_sample_record_masks_card_tail_in_input():
    rec = sample_record("星巴克 绑定卡 尾号 8899", "星巴克", "other")
    user = rec["messages"][1]["content"]
    assert "8899" not in user and "*卡尾号*" in user


def test_sample_record_rejects_leaky_label():
    """真值不可改写：标签含手机号即整条拒绝，否则会教模型输出未脱敏字段。"""
    with pytest.raises(UnsafeSampleError) as exc:
        sample_record("Cursor", f"Cursor {_SYNTHETIC_PHONE}", "ai")
    assert MASK_PHONE in str(exc.value)


def test_write_jsonl_refuses_extra_message_leak(tmp_path):
    """外发的是整个 messages 数组：中间轮次塞进去的卡号也必须拦下。"""
    rec = sample_record("Cursor", "Cursor", "ai")
    rec["messages"].insert(1, {"role": "user", "content": "我的卡 6222020200112233"})
    out = tmp_path / "d.jsonl"
    with pytest.raises(UnsafeSampleError):
        write_jsonl(out, [rec])
    assert not out.exists()  # 半批文件不落盘


def test_export_records_counts_unsafe_rows(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    _seed_cache(
        conn,
        [("raw-a", "OpenAI", "ai", 1), ("raw-b", f"运营 {_SYNTHETIC_PHONE}", "ai", 1)],
    )
    records, stats = export_records(conn)
    assert stats.samples == 1 and stats.skipped_unsafe == 1
    assert stats.categories == {"ai": 1}


# ---- ② 导出目标不得覆盖源库 ----


def test_ensure_output_path_rejects_same_file_and_aliases(tmp_path):
    dbfile = tmp_path / "t.db"
    db.connect(dbfile).close()
    with pytest.raises(UnsafeOutputPathError):
        ensure_output_path(dbfile, dbfile)
    link = tmp_path / "alias.db"
    link.symlink_to(dbfile)
    with pytest.raises(UnsafeOutputPathError):
        ensure_output_path(link, dbfile)
    hard = tmp_path / "hard.db"
    os.link(dbfile, hard)
    with pytest.raises(UnsafeOutputPathError):
        ensure_output_path(hard, dbfile)
    with pytest.raises(UnsafeOutputPathError):
        ensure_output_path(Path(f"{dbfile}-wal"), dbfile)
    assert ensure_output_path(tmp_path / "ok.jsonl", dbfile) == tmp_path / "ok.jsonl"


def test_cli_export_refuses_db_path_and_keeps_db_readable(capsys, monkeypatch, tmp_path):
    dbfile = tmp_path / "t.db"
    conn = db.connect(dbfile)
    _seed_cache(conn, [("raw-a", "OpenAI", "ai", 2)])
    conn.close()
    monkeypatch.setenv("SUBHUNTER_DB_PATH", str(dbfile))
    assert cli.main(["export-dataset", "--out", str(dbfile)]) == 1
    assert "拒绝写入" in capsys.readouterr().err
    conn = db.connect(dbfile)  # 库依旧完整可读
    assert conn.execute("SELECT COUNT(*) FROM merchant_cache").fetchone()[0] == 1
    conn.close()
