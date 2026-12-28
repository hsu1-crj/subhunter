"""Prompt 版本注册表 / 评测对比 / 消融的测试（全部离线，不发真实请求）。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from subhunter.llm import prompts

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str):
    """按路径加载 finetune/ 下的脚本（与 test_finetune 同一手法）。"""
    key = f"finetune_{name}"
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, ROOT / "finetune" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


# ---- prompt 版本注册表 ----


def test_registry_has_at_least_three_versions():
    """V3 §2.3 完成条件：≥3 个 prompt 版本可被同一评测命令选择。"""
    assert len(prompts.NORMALIZE_PROMPTS) >= 3
    assert {"v1", "v2", "v3", "v4"} <= set(prompts.NORMALIZE_PROMPTS)


def test_default_version_is_registered():
    """默认版本必须在注册表里，否则线上归一直接 KeyError。"""
    assert prompts.PROMPT_VERSION in prompts.NORMALIZE_PROMPTS


def test_each_version_is_distinct():
    """版本内容不得重复——重复的版本做消融毫无意义。"""
    texts = list(prompts.NORMALIZE_PROMPTS.values())
    assert len(set(texts)) == len(texts)


def test_normalize_messages_shape():
    msgs = prompts.normalize_messages("OPENAI 8812", "v3")
    assert [m["role"] for m in msgs] == ["system", "user"]
    assert msgs[0]["content"] == prompts.NORMALIZE_PROMPTS["v3"]
    assert "OPENAI 8812" in msgs[1]["content"]


def test_normalize_messages_default_version():
    assert prompts.normalize_messages("X")[0]["content"] == prompts.NORMALIZE_SYSTEM_V6


def test_unknown_version_raises_actionable():
    with pytest.raises(ValueError) as exc:
        prompts.normalize_system("v99")
    assert "v99" in str(exc.value) and "v1" in str(exc.value)


def test_v3_contains_few_shot_examples():
    """v3 是 few-shot 变体：必须真的带示例，否则消融对比名不副实。"""
    system = prompts.NORMALIZE_PROMPTS["v3"]
    assert "示例" in system and "OpenAI" in system


def test_v4_asks_for_reasoning_field():
    assert "reasoning" in prompts.NORMALIZE_PROMPTS["v4"]


def test_default_prompt_does_not_turn_every_merchant_into_subscription():
    text = prompts.normalize_system()
    assert prompts.PROMPT_VERSION == "v6"
    assert all(
        category in text
        for category in ("food", "groceries", "shopping", "transport", "housing", "digital_service")
    )
    assert "不判断是否为固定订阅" in text


# ---- compare.py ----


def _report(model: str, version: str, f1: float, cost: int | None) -> dict[str, Any]:
    return {
        "model": model,
        "prompt_version": version,
        "samples": 100,
        "canonical_accuracy": 0.9,
        "category_accuracy": 0.9,
        "micro": {"precision": f1, "recall": f1, "f1": f1},
        "request_failures": 0,
        "cost_micros": cost,
        "cost_yuan": None if cost is None else "0.010000",
    }


def test_compare_table_lists_all_rows(tmp_path: Path):
    compare = _load("compare")
    table = compare.render_table(
        [_report("deepseek-flash", "v2", 0.9, 1000), _report("glm-4.7", "v2", 0.8, 2000)]
    )
    assert "deepseek-flash" in table and "glm-4.7" in table
    assert "90.0%" in table


def test_compare_marks_unpriced():
    compare = _load("compare")
    table = compare.render_table([_report("mystery", "v2", 0.9, None)])
    assert "未计价" in table


def test_recommend_breaks_ties_by_cost():
    """F1 打平时选便宜的那个，而不是按输入顺序。"""
    compare = _load("compare")
    text = compare.recommend(
        [_report("expensive", "v2", 0.90, 20_000), _report("cheap", "v3", 0.90, 10_000)]
    )
    assert "cheap" in text and "expensive" not in text.split("——")[0]


def test_recommend_prefers_higher_f1():
    compare = _load("compare")
    text = compare.recommend(
        [_report("good", "v3", 0.95, 20_000), _report("bad", "v1", 0.40, 10_000)]
    )
    assert "good" in text


def test_recommend_refuses_when_all_unpriced():
    compare = _load("compare")
    text = compare.recommend([_report("a", "v2", 0.9, None), _report("b", "v3", 0.9, None)])
    assert "无法给出" in text and "未计价" in text


def test_recommend_excludes_unpriced_from_ranking():
    """未计价报告不参与推荐：成本未知不能当「最划算」。"""
    compare = _load("compare")
    text = compare.recommend(
        [_report("unpriced", "v2", 0.99, None), _report("priced", "v3", 0.80, 5000)]
    )
    assert "priced" in text and "unpriced" not in text.split("——")[0]


def test_load_reports_rejects_missing_file(tmp_path: Path):
    compare = _load("compare")
    with pytest.raises(SystemExit, match="不存在"):
        compare.load_reports([str(tmp_path / "nope.json")])


def test_load_reports_rejects_bad_json(tmp_path: Path):
    compare = _load("compare")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit, match="合法 JSON"):
        compare.load_reports([str(bad)])


# ---- eval.py：prompt 版本切换 ----


def test_eval_main_uses_selected_prompt_version(tmp_path: Path, monkeypatch, capsys):
    """--prompt-version 必须真的换 system prompt，而不是只改标签。"""
    eval_mod = _load("eval")
    dataset = tmp_path / "d.jsonl"
    dataset.write_text(
        json.dumps(
            {
                "messages": [
                    {"role": "system", "content": "旧 prompt"},
                    {"role": "user", "content": "商户原始串：CURSOR 9931"},
                    {"role": "assistant", "content": '{"canonical": "Cursor", "category": "ai"}'},
                ]
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    seen: list[list[dict[str, str]]] = []

    def fake_chat_json(base_url, api_key, model, messages, timeout=30, *, on_usage=None):
        seen.append(messages)
        if on_usage:
            on_usage(model, 100, 20)
        return {"canonical": "Cursor", "category": "ai"}

    monkeypatch.setattr(eval_mod, "chat_json", fake_chat_json)
    out = tmp_path / "r.json"
    code = eval_mod.main(
        [
            "--dataset",
            str(dataset),
            "--base-url",
            "https://api.deepseek.com/v1",
            "--api-key",
            "k",
            "--model",
            "deepseek-flash",
            "--prompt-version",
            "v3",
            "--json-out",
            str(out),
        ]
    )
    assert code == 0
    assert seen[0][0]["content"] == prompts.NORMALIZE_PROMPTS["v3"]
    assert out.exists()
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["prompt_version"] == "v3"
    # deepseek-flash 高峰单价：输入 2 元/M、输出 8 元/M
    # 100 tok 输入 = 200 微元，20 tok 输出 = 160 微元，合计 360 微元 = 0.00036 元
    assert payload["cost_micros"] == 360
    assert payload["cost_yuan"] == "0.00036"


# ---- ablation.py ----


def test_ablation_runs_all_versions_and_recommends(tmp_path: Path, monkeypatch, capsys):
    """消融：每个版本各跑一次，最后给出对比表与推荐。"""
    ablation = _load("ablation")
    dataset = tmp_path / "d.jsonl"
    dataset.write_text(
        json.dumps(
            {
                "messages": [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "商户原始串：CURSOR 9931"},
                    {"role": "assistant", "content": '{"canonical": "Cursor", "category": "ai"}'},
                ]
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    systems: list[str] = []

    def fake_chat_json(base_url, api_key, model, messages, timeout=30, *, on_usage=None):
        systems.append(messages[0]["content"])
        if on_usage:
            on_usage(model, 100, 20)
        # v1 模拟质量更差：类别答错
        if messages[0]["content"] == prompts.NORMALIZE_PROMPTS["v1"]:
            return {"canonical": "Cursor", "category": "other"}
        return {"canonical": "Cursor", "category": "ai"}

    monkeypatch.setattr(ablation.eval_mod, "chat_json", fake_chat_json)
    code = ablation.main(
        [
            "--dataset",
            str(dataset),
            "--base-url",
            "http://x/v1",
            "--api-key",
            "k",
            "--model",
            "deepseek-flash",
            "--versions",
            "v1,v2,v3",
            "--out-dir",
            str(tmp_path / "out"),
        ]
    )
    assert code == 0
    assert len(systems) == 3  # 三个版本各跑一次
    out = capsys.readouterr().out
    assert "消融对比" in out
    assert "推荐" in out
    assert len(list((tmp_path / "out").glob("*.json"))) == 3


def test_ablation_rejects_unknown_version(tmp_path: Path, capsys):
    ablation = _load("ablation")
    code = ablation.main(
        [
            "--dataset",
            str(tmp_path / "d.jsonl"),
            "--base-url",
            "http://x",
            "--api-key",
            "k",
            "--model",
            "m",
            "--versions",
            "v9",
        ]
    )
    assert code == 1
    assert "未知 prompt 版本" in capsys.readouterr().err


def test_ablation_requires_two_reports(tmp_path: Path, monkeypatch, capsys):
    """只跑一个版本不算消融——必须明确报错，而不是给个假结论。"""
    ablation = _load("ablation")
    dataset = tmp_path / "d.jsonl"
    dataset.write_text(
        json.dumps(
            {
                "messages": [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "商户原始串：X"},
                    {"role": "assistant", "content": '{"canonical": "X", "category": "other"}'},
                ]
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        ablation.eval_mod,
        "chat_json",
        lambda *a, on_usage=None, **k: {"canonical": "X", "category": "other"},
    )
    code = ablation.main(
        [
            "--dataset",
            str(dataset),
            "--base-url",
            "http://x",
            "--api-key",
            "k",
            "--model",
            "m",
            "--versions",
            "v2",
            "--out-dir",
            str(tmp_path / "o"),
        ]
    )
    assert code == 1
    assert "不足 2 份" in capsys.readouterr().err


def test_eval_json_out_marks_unpriced_model(tmp_path: Path, monkeypatch):
    eval_mod = _load("eval")
    dataset = tmp_path / "d.jsonl"
    dataset.write_text(
        json.dumps(
            {
                "messages": [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "商户原始串：X"},
                    {"role": "assistant", "content": '{"canonical": "X", "category": "other"}'},
                ]
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        eval_mod,
        "chat_json",
        lambda *a, on_usage=None, **k: (
            (on_usage("m", 10, 5) if on_usage else None) or {"canonical": "X", "category": "other"}
        ),
    )
    out = tmp_path / "r.json"
    eval_mod.main(
        [
            "--dataset",
            str(dataset),
            "--base-url",
            "http://x",
            "--api-key",
            "k",
            "--model",
            "mystery-model",
            "--json-out",
            str(out),
        ]
    )
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["cost_micros"] is None and payload["cost_yuan"] is None
