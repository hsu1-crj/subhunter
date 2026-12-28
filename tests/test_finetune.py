"""finetune/eval.py 评测逻辑（注入假预测，不发请求）。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _eval_module():
    if "finetune_eval" in sys.modules:
        return sys.modules["finetune_eval"]
    spec = importlib.util.spec_from_file_location("finetune_eval", ROOT / "finetune" / "eval.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["finetune_eval"] = module
    spec.loader.exec_module(module)
    return module


def _write(tmp_path: Path, rows: list[tuple[str, str, str]]) -> Path:
    path = tmp_path / "d.jsonl"
    lines = []
    for user, canonical, category in rows:
        lines.append(
            json.dumps(
                {
                    "messages": [
                        {"role": "system", "content": "sys"},
                        {"role": "user", "content": f"商户原始串：{user}"},
                        {
                            "role": "assistant",
                            "content": json.dumps({"canonical": canonical, "category": category}),
                        },
                    ]
                },
                ensure_ascii=False,
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_load_samples_drops_bad_lines(tmp_path):
    module = _eval_module()
    path = _write(tmp_path, [("a", "Cursor", "ai")])
    path.write_text(path.read_text(encoding="utf-8") + "{broken\n", encoding="utf-8")
    samples = module.load_samples(path)
    assert len(samples) == 1 and samples[0]["truth"]["canonical"] == "Cursor"


def test_score_counts_hits_and_failures(tmp_path):
    module = _eval_module()
    path = _write(
        tmp_path,
        [("a", "Cursor", "ai"), ("b", "OpenAI", "ai"), ("c", "网易云音乐", "media")],
    )
    samples = module.load_samples(path)
    # 第二条答错 canonical；第三条 category 错
    answers = iter(
        [
            {"canonical": "cursor", "category": "ai"},
            {"canonical": "Anthropic", "category": "ai"},
            {"canonical": "网易云音乐", "category": "music"},
        ]
    )
    result = module.score(samples, lambda messages: next(answers))
    assert result["total"] == 3
    assert result["canonical_accuracy"] == 2 / 3 or abs(result["canonical_accuracy"] - 2 / 3) < 1e-9
    assert result["category_accuracy"] == 2 / 3 or abs(result["category_accuracy"] - 2 / 3) < 1e-9
    assert result["per_category"]["media"]["recall"] == 0.0
    assert result["per_category"]["music"]["precision"] == 0.0  # 多报的类
    assert result["failures"] and result["failures"][0][0] == "OpenAI"
    text = module.render_report(result)
    assert "canonical 完全一致率" in text and "错例" in text


def test_score_request_failure_counted_once_and_capped(tmp_path):
    module = _eval_module()
    path = _write(tmp_path, [("a", "Cursor", "ai"), ("b", "OpenAI", "ai")])

    def boom(messages):
        from subhunter.llm.client import LLMResponseError

        raise LLMResponseError("boom")

    result = module.score(module.load_samples(path), boom)
    assert result["canonical_accuracy"] == 0.0
    assert len(result["failures"]) == 2  # 每条样本只记一条错例
    assert all("<请求失败" in got for _, got, _ in result["failures"])


def _three(tmp_path):
    module = _eval_module()
    path = _write(
        tmp_path,
        [("a", "Cursor", "ai"), ("b", "OpenAI", "ai"), ("c", "网易云音乐", "media")],
    )
    return module, module.load_samples(path)


def test_score_all_correct(tmp_path):
    module, samples = _three(tmp_path)
    truth = [
        {"canonical": "Cursor", "category": "ai"},
        {"canonical": "OpenAI", "category": "ai"},
        {"canonical": "网易云音乐", "category": "media"},
    ]
    answers = iter(list(truth))
    result = module.score(samples, lambda m: next(answers))
    assert result["canonical_accuracy"] == 1.0
    assert result["category_accuracy"] == 1.0
    assert result["micro"] == {"precision": 1.0, "recall": 1.0, "f1": 1.0}
    assert result["failures"] == []
    assert result["per_category"]["ai"]["f1"] == 1.0


def test_score_all_wrong(tmp_path):
    module, samples = _three(tmp_path)
    answers = iter(
        [
            {"canonical": "别的", "category": "software"},
            {"canonical": "别的", "category": "software"},
            {"canonical": "别的", "category": "software"},
        ]
    )
    result = module.score(samples, lambda m: next(answers))
    assert result["canonical_accuracy"] == 0.0
    assert result["category_accuracy"] == 0.0
    assert result["micro"] == {"precision": 0.0, "recall": 0.0, "f1": 0.0}
    assert len(result["failures"]) == 3


def test_score_partial_category_confusion(tmp_path):
    """ai 类命中一半、media 漏成 music：两类 recall/precision 都要落后，不能只算真值标签。"""
    module, samples = _three(tmp_path)
    answers = iter(
        [
            {"canonical": "Cursor", "category": "ai"},
            {"canonical": "OpenAI", "category": "cloud"},
            {"canonical": "网易云音乐", "category": "music"},
        ]
    )
    result = module.score(samples, lambda m: next(answers))
    cats = result["per_category"]
    assert cats["ai"]["recall"] == 0.5 and cats["ai"]["precision"] == 1.0
    assert cats["media"]["recall"] == 0.0
    assert cats["cloud"]["precision"] == 0.0  # 预测出真值集合外的类 → 误报
    assert cats["music"]["precision"] == 0.0
    assert 0.0 < result["micro"]["precision"] < 1.0


# ---- ① 评测请求的外发边界 ----


def test_load_samples_drops_unsafe_input_label_and_extra_messages(tmp_path, capsys):
    """红线 §1.3：输入、标签、中间轮次任一含禁止字段，整条样本不外发。"""
    phone = "1" + "3800000002"
    card = "6222020200112233"
    rows = [
        ("安全商户", "Cursor", "ai"),
        (f"商户 {phone}", "OpenAI", "ai"),  # 输入泄露
        ("安全商户", f"OpenAI {card}", "ai"),  # 标签泄露
    ]
    path = _write(tmp_path, rows)
    extra = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    extra["messages"].insert(1, {"role": "user", "content": f"卡 {card}"})  # 额外轮次泄露
    path.write_text(
        path.read_text(encoding="utf-8") + json.dumps(extra, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    samples = _eval_module().load_samples(path)
    assert len(samples) == 1  # 只剩第一条安全样本
    err = capsys.readouterr().err
    assert "3" in err and "禁止字段" in err  # 输入/标签/额外轮次各拦一条
    assert samples[0]["truth"]["canonical"] == "Cursor"
    assert all(phone not in m["content"] for m in samples[0]["messages"])


def test_score_refuses_unsafe_sample_before_any_request(tmp_path):
    """样本可来自任意 JSONL：score() 自身也要挡住泄露，不能只靠 load_samples。"""
    module = _eval_module()
    card = "6222020200112233"
    samples = [
        {
            "messages": [{"role": "user", "content": f"卡 {card}"}],
            "truth": {"canonical": "Cursor", "category": "ai"},
        }
    ]
    calls: list[object] = []
    with pytest.raises(module.UnsafeSampleError):
        module.score(samples, lambda m: calls.append(m) or {})
    assert calls == []  # 一个请求都没发


# ---- ⑥ 请求失败计入漏报 ----


def test_request_failure_drags_recall_and_micro_f1(tmp_path):
    """混合成功/失败：失败样本必须作为 fn 进入分母，否则 recall 被高估。"""
    module, samples = _three(tmp_path)

    def predict(messages):
        user = next(m["content"] for m in messages if m["role"] == "user")
        if user.endswith("b"):  # 第二条样本（OpenAI）
            from subhunter.llm.client import LLMResponseError

            raise LLMResponseError("boom")
        if user.endswith("c"):  # 第三条样本（网易云音乐）
            return {"canonical": "网易云音乐", "category": "music"}
        return {"canonical": "Cursor", "category": "ai"}

    result = module.score(samples, predict)
    assert result["request_failures"] == 1
    # 手算：canonical 2/3（失败那条未命中）、category 1/3（第三条 music ≠ media）
    assert abs(result["canonical_accuracy"] - 2 / 3) < 1e-9
    assert abs(result["category_accuracy"] - 1 / 3) < 1e-9
    cats = result["per_category"]
    assert cats["ai"] == {"precision": 1.0, "recall": 0.5, "f1": 2 / 3}
    assert cats["media"]["recall"] == 0.0
    assert cats["music"]["precision"] == 0.0
    micro = result["micro"]
    assert abs(micro["precision"] - 0.5) < 1e-9
    assert abs(micro["recall"] - 1 / 3) < 1e-9
    assert abs(micro["f1"] - 0.4) < 1e-9
    text = module.render_report(result)
    assert "请求失败: 1 条" in text


def test_render_report_omits_failure_line_when_clean(tmp_path):
    module, samples = _three(tmp_path)
    answers = iter(
        [
            {"canonical": "Cursor", "category": "ai"},
            {"canonical": "OpenAI", "category": "ai"},
            {"canonical": "网易云音乐", "category": "media"},
        ]
    )
    result = module.score(samples, lambda m: next(answers))
    assert result["request_failures"] == 0
    assert "请求失败" not in module.render_report(result)


def test_score_counts_request_failure_recall_zero(tmp_path):
    """全失败：recall 与 f1 必须为 0，而不是「无样本」形态的 0/0。"""
    module = _eval_module()
    path = _write(tmp_path, [("a", "Cursor", "ai"), ("b", "OpenAI", "ai")])

    def boom(messages):
        from subhunter.llm.client import LLMResponseError

        raise LLMResponseError("boom")

    result = module.score(module.load_samples(path), boom)
    assert result["request_failures"] == 2

    assert result["per_category"]["ai"] == {"precision": 0.0, "recall": 0.0, "f1": 0.0}


def test_canonical_metrics_exact_pairwise_and_ari():
    module = _eval_module()
    result = module.canonical_metrics(
        ["openai", "openai", "cursor", "cursor"],
        ["openai", "openai", "cursor", "other"],
        ("exact", "pairwise_f1", "ari"),
    )
    assert result["exact"] == 0.75
    assert result["pairwise_f1"] == pytest.approx(2 / 3)
    assert result["ari"] == pytest.approx(4 / 7)


def test_negative_ari_and_label_permutation():
    metric = _eval_module().canonical_metrics
    assert metric(["a", "a", "b", "b"], ["x", "y", "x", "y"])["ari"] == -0.5
    assert metric(["a", "a", "b"], ["x", "x", "y"]) == {"exact": 0, "pairwise_f1": 1, "ari": 1}
    assert metric(["a", "b"], ["", "x"]) == {"exact": 0, "pairwise_f1": None, "ari": None}


def test_load_samples_accepts_synthetic_golden_json(tmp_path):
    module = _eval_module()
    path = tmp_path / "merchants.json"
    path.write_text(
        json.dumps(
            {
                "labeling": "代理拟标，待人工复核",
                "merchants": [
                    {"merchant_raw": "SYNTHETIC OPENAI", "canonical": "OpenAI", "category": "ai"}
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    samples = module.load_samples(path)
    assert len(samples) == 1
    assert samples[0]["truth"] == {"canonical": "OpenAI", "category": "ai"}
    assert "SYNTHETIC OPENAI" in samples[0]["messages"][1]["content"]
