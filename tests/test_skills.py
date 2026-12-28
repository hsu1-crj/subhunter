"""skills/ 测试：注册表、质询（LLM 可选回退）、退订指引、申诉话术、月报。

LLM 一律注入 fake call（AGENTS.md §9）；知识库用真仓库 knowledge/。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

import subhunter.skills as skills
from subhunter import db
from subhunter.auditor import audit, session
from subhunter.config import Config
from subhunter.models import (
    BUDGET_SCOPE_CATEGORY,
    KIND_POST_CANCELLATION_CHARGE,
    Txn,
)
from subhunter.skills import (
    anomaly_explain,
    appeal,
    budget_coach,
    export_guide,
    interrogate,
    monthly,
    monthly_review,
    unsub_guide,
)

TODAY = date(2026, 10, 19)
KNOWN = Path(__file__).resolve().parent.parent / "knowledge"


def _cfg(tmp_path: Path, llm: bool = False) -> Config:
    return Config(
        db_path=tmp_path / "t.db",
        llm_base_url="https://example.invalid/v1" if llm else None,
        llm_api_key="sk-test" if llm else None,
        llm_model="main-model" if llm else None,
        llm_model_cheap="cheap-model" if llm else None,
        knowledge_dir=KNOWN,
    )


def _txn(tid: int, day: date, amount: int, merchant: str) -> Txn:
    return Txn(
        txn_id=f"T{tid}",
        source="alipay",
        date=day,
        amount_cents=amount,
        merchant_raw=merchant,
        merchant_canonical=merchant,
        memo_masked=f"{merchant}基础版月度订阅",
    )


def _seed(conn, tmp_path, merchant="IdleSvc"):
    db.insert_txns(
        conn,
        [
            _txn(1, date(2026, 6, 1), 1200, merchant),
            _txn(2, date(2026, 7, 1), 1200, merchant),
            _txn(3, date(2026, 8, 1), 1200, merchant),
            _txn(4, date(2026, 9, 1), 1200, merchant),
        ],
    )
    audit.run_audit(conn, _cfg(tmp_path), TODAY, normalize_fn=lambda c, t, cfg, **kw: t)
    return conn.execute("SELECT service_id FROM services").fetchone()[0]


def _seed_second(conn, cfg: Config, merchant: str) -> int:
    """再建一条闲置候选（4 期等额，独立商户）。"""
    db.insert_txns(
        conn,
        [
            _txn(11, date(2026, 6, 1), 800, merchant),
            _txn(12, date(2026, 7, 1), 800, merchant),
            _txn(13, date(2026, 8, 1), 800, merchant),
            _txn(14, date(2026, 9, 1), 800, merchant),
        ],
    )
    audit.run_audit(conn, cfg, TODAY, normalize_fn=lambda c, t, cfg, **kw: t)
    return conn.execute(
        "SELECT service_id FROM services WHERE merchant_canonical = ?", (merchant,)
    ).fetchone()[0]


def test_registry_has_four_skills():
    names = [s.name for s in skills.all_skills()]
    assert names == [
        "anomaly_explain",
        "appeal",
        "budget_coach",
        "export_guide",
        "guide",
        "interrogate",
        "monthly",
        "monthly_review",
    ]
    assert skills.get("interrogate").run is interrogate.run
    assert skills.get("monthly_review").run is monthly_review.run
    assert skills.get("budget_coach").run is budget_coach.run
    assert skills.get("anomaly_explain").run is anomaly_explain.run
    assert skills.get("export_guide").run is export_guide.run


def test_map_answer():
    assert interrogate.map_answer("在用") == "keep"
    assert interrogate.map_answer("2") == "cancel"
    assert interrogate.map_answer("investigate") == "investigate"
    assert interrogate.map_answer("啥") is None


def test_interrogate_flow_with_fake_llm(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    _seed(conn, tmp_path)
    calls: list[list[dict]] = []
    answers = iter(["在用"])

    def fake_llm(messages):
        calls.append(messages)
        return {"question": "最近用过 IdleSvc 吗？", "options": ["在用"]}

    said: list[str] = []
    decs = interrogate.run(
        conn,
        _cfg(tmp_path),
        ask=lambda q: next(answers),
        say=said.append,
        llm_call=fake_llm,
        today=TODAY,
    )
    assert calls and "IdleSvc" in calls[0][1]["content"]
    assert len(decs) == 1 and decs[0].action == "keep" and decs[0].status == "done"
    assert any("已记录决定" in s for s in said)
    # keep 之后 audit 不再产出 idle 事件（见 test_session）；目标清空
    audit.run_audit(conn, _cfg(tmp_path), TODAY, normalize_fn=lambda c, t, cfg, **kw: t)
    assert interrogate.find_targets(conn) == []


def test_interrogate_fallback_without_llm(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    _seed(conn, tmp_path)
    answers = iter(["x", "没用"])  # 第一次无法识别 → 跳过；第二次 cancel

    targets = interrogate.find_targets(conn)
    assert len(targets) == 1
    prompt = interrogate.question_for(_cfg(tmp_path), targets[0])
    assert "IdleSvc" in prompt.question and "12.00 元" in prompt.question
    assert prompt.options == ["在用", "没用", "不确定"]

    decs = interrogate.run(
        conn, _cfg(tmp_path), ask=lambda q: next(answers), say=lambda s: None, today=TODAY
    )
    # 第一次答案无法识别不落库，但循环只跑一个目标 → 无决定；用第二次单目标重放
    conn2 = db.connect(tmp_path / "t2.db")
    _seed(conn2, tmp_path)
    decs = interrogate.run(
        conn2, _cfg(tmp_path), ask=lambda q: "没用", say=lambda s: None, today=TODAY
    )
    assert len(decs) == 1 and decs[0].action == "cancel" and decs[0].status == "open"
    assert decs[0].due_date == TODAY.replace(day=22)


def test_guide_with_real_knowledge(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    sid = _seed(conn, tmp_path)
    text = unsub_guide.run(conn, _cfg(tmp_path), sid)
    assert "退订指引" in text
    assert "knowledge/" in text and "#自动续费" in text  # 未知平台 → generic.md 兜底


def test_guide_known_platform_uses_cancel_path(tmp_path):
    """P1-6：OpenAI 的退订指引必须来自 openai.md 的取消路径章节，而非旁支。

    回归：检索靠 token 命中时，openai.md「订阅管理」正文只提 chatgpt.com，
    只命中「申诉与退款」；直读章节保证显示「订阅管理 → Manage → Cancel plan」。
    """
    conn = db.connect(tmp_path / "t.db")
    sid = _seed(conn, tmp_path, merchant="OpenAI")
    text = unsub_guide.run(conn, _cfg(tmp_path), sid)
    assert "#订阅管理" in text and "chatgpt.com" in text
    assert "[来源: knowledge/openai.md#订阅管理]" in text
    assert "#申诉与退款" not in text.split("#订阅管理")[0]


def test_interrogate_cancel_reports_guide(tmp_path):
    """P1-6：质询确认「没用」后立即给出平台指引（不用再手动 guide）。"""
    conn = db.connect(tmp_path / "t.db")
    _seed(conn, tmp_path, merchant="OpenAI")
    said: list[str] = []
    decs = interrogate.run(conn, _cfg(tmp_path), ask=lambda q: "没用", say=said.append, today=TODAY)
    assert len(decs) == 1 and decs[0].action == "cancel"
    assert any("退订指引" in s and "knowledge/openai.md" in s for s in said)


def test_guide_unknown_service_id(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    with pytest.raises(ValueError, match="不存在"):
        unsub_guide.run(conn, _cfg(tmp_path), 999)


def test_appeal_with_mock_llm(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    sid = _seed(conn, tmp_path)
    session.decide(conn, sid, "cancel", executed=True, today=TODAY)

    text = appeal.run(
        conn,
        _cfg(tmp_path),
        sid,
        llm_call=lambda m: {"message": "请退还该笔款项并关闭代扣。"},
    )
    assert text.startswith("请退还")
    assert "依据：" in text and "knowledge/" in text


def test_appeal_template_without_llm(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    sid = _seed(conn, tmp_path)
    text = appeal.run(conn, _cfg(tmp_path), sid)
    assert "未配置 LLM" in text and "模板话术" in text
    assert "12.00" in text
    assert "knowledge/" in text


def test_appeal_pick_event_priority(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    sid = _seed(conn, tmp_path)
    session.decide(conn, sid, "cancel", executed=True, today=date(2026, 9, 15))
    db.insert_txns(conn, [_txn(9, date(2026, 10, 1), 1200, "IdleSvc")])
    audit.run_audit(conn, _cfg(tmp_path), TODAY, normalize_fn=lambda c, t, cfg, **kw: t)
    ev = appeal.pick_event(conn, sid)
    assert ev is not None and ev.kind == KIND_POST_CANCELLATION_CHARGE
    assert ev.evidence_txn_ids == ["alipay:T9"]


def test_monthly_report(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    sid = _seed(conn, tmp_path)
    text = monthly.run(conn, _cfg(tmp_path), month="2026-09")
    assert "订阅审计报告（2026-09）" in text
    assert "行动清单" in text
    assert "挽回金额" in text

    session.decide(conn, sid, "cancel", executed=True, today=TODAY)
    text = monthly.run(conn, _cfg(tmp_path))
    assert "12.00 元" in text  # 已落地退订 → 挽回月支出 12.00


# ---- P0-2：质询去重与 EOF 保护 ----


def test_interrogate_twice_asks_once(tmp_path):
    """答完「在用」不重跑 audit 也再问：候选过滤与 pipeline 同口径（非 dropped 决定）。"""
    conn = db.connect(tmp_path / "t.db")
    _seed(conn, tmp_path)
    asked: list[str] = []

    def ask(question: str) -> str:
        asked.append(question)
        return "在用"

    first = interrogate.run(conn, _cfg(tmp_path), ask=ask, say=lambda s: None, today=TODAY)
    assert len(first) == 1 and len(asked) == 1

    assert interrogate.find_targets(conn) == []  # idle 事件还在库里，但已有决定
    second = interrogate.run(conn, _cfg(tmp_path), ask=ask, say=lambda s: None, today=TODAY)
    assert second == [] and len(asked) == 1  # 第二次不再调用 ask


def test_interrogate_eof_returns_recorded_without_raising(tmp_path):
    """</dev/null：第二个问题 EOF → 保留已记录决定，不抛 traceback。"""
    conn = db.connect(tmp_path / "t.db")
    _seed(conn, tmp_path, merchant="IdleA")
    _seed_second(conn, _cfg(tmp_path), "IdleB")
    calls = iter(["在用"])

    def ask(question: str) -> str:
        try:
            return next(calls)
        except StopIteration:
            raise EOFError from None

    said: list[str] = []
    decs = interrogate.run(conn, _cfg(tmp_path), ask=ask, say=said.append, today=TODAY)
    assert len(decs) == 1 and decs[0].action == "keep"
    assert "无输入，跳过剩余质询。" in said


# ---- P0-3：check 的待质询数与 interrogate 同源 ----


def test_check_candidate_count_matches_interrogate(tmp_path):
    from subhunter import report

    conn = db.connect(tmp_path / "t.db")
    _seed(conn, tmp_path)
    _seed_second(conn, _cfg(tmp_path), "IdleB")
    assert "待质询闲置候选 2 项" in report.render_check(conn, TODAY)
    assert len(interrogate.find_targets(conn)) == 2

    interrogate.run(
        conn,
        _cfg(tmp_path),
        ask=lambda q: "在用",
        say=lambda s: None,
        today=TODAY,
    )
    text = report.render_check(conn, TODAY)
    assert "待质询闲置候选" not in text  # 质询完立即清空，无需再跑 audit
    assert interrogate.find_targets(conn) == []


# ---- P1-1：挽回金额按月口径（decided_at 落在该月）----


def test_monthly_recovered_scoped_to_month(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    sid = _seed(conn, tmp_path)
    session.decide(conn, sid, "cancel", executed=True, today=TODAY)  # 2026-10-19 落地

    assert "KPI 2026-10 挽回金额（当月记录且已落地的退订月支出）: 12.00 元" in monthly.run(
        conn, _cfg(tmp_path), month="2026-10"
    )
    # 9 月没有落地的退订：不能被 10 月的退订计入
    assert "KPI 2026-09 挽回金额（当月记录且已落地的退订月支出）: 0.00 元" in monthly.run(
        conn, _cfg(tmp_path), month="2026-09"
    )
    # 无 --month → 全量，文案标明累计
    text = monthly.run(conn, _cfg(tmp_path))
    assert "KPI 累计挽回金额（已落地退订的月支出）: 12.00 元" in text


def test_monthly_ignores_open_cancel_and_keep(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    sid = _seed(conn, tmp_path)
    # 直接造历史决定：open cancel 未落地 + 已落地 keep 均不计入 KPI
    db.add_decision(conn, sid, "cancel", decided_at=TODAY, status="open")
    db.add_decision(conn, sid, "keep", decided_at=TODAY, status="done", executed_at=TODAY)
    assert "KPI 2026-10 挽回金额（当月记录且已落地的退订月支出）: 0.00 元" in monthly.run(
        conn, _cfg(tmp_path), month="2026-10"
    )


# ---- V5 个人消费顾问 4 个新 Skill ----


def _seed_spending_months(conn) -> None:
    db.insert_txns(
        conn,
        [
            Txn("m7_f", "alipay", date(2026, 7, 10), 100000, "合成餐饮", "合成餐饮", "food"),
            Txn("m7_s", "alipay", date(2026, 7, 12), 40000, "合成商城", "合成商城", "shopping"),
            Txn("m8_f", "alipay", date(2026, 8, 10), 120000, "合成餐饮", "合成餐饮", "food"),
            Txn("m8_s", "alipay", date(2026, 8, 12), 60000, "合成商城", "合成商城", "shopping"),
            Txn("m9_f", "alipay", date(2026, 9, 10), 110000, "合成餐饮", "合成餐饮", "food"),
            Txn("m9_s", "alipay", date(2026, 9, 12), 50000, "合成商城", "合成商城", "shopping"),
            Txn(
                "m10_f1",
                "alipay",
                date(2026, 10, 5),
                160000,
                "合成餐饮",
                "合成餐饮",
                "food",
                merchant_counterparty="张三私密商户名",
            ),
            Txn("m10_s1", "alipay", date(2026, 10, 8), 50000, "合成商城", "合成商城", "shopping"),
        ],
    )


def test_monthly_review_offline_and_with_fake_llm(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    _seed_spending_months(conn)
    db.upsert_budget(conn, BUDGET_SCOPE_CATEGORY, "food", "2026-10", 120000)
    db.create_spending_goal(conn, "2026-10", "餐饮控制", 120000, category="food")

    # 离线降级：无 LLM 配置时输出结构化纯文本月报
    offline = monthly_review.run(conn, _cfg(tmp_path, llm=False), month="2026-10", today=TODAY)
    assert "月度消费体检报告（2026-10）" in offline
    assert "2100.00 元" in offline  # 1600 + 500
    assert "环比显著上涨" in offline
    assert "已超支" in offline
    assert "离线体检总结" in offline
    assert "[来源: knowledge/budgeting.md#预算超前预警与月度复盘]" in offline

    # 注入 fake LLM：校验隐私不外泄，输出 LLM 总结 + 3 条建议
    sent: list[list[dict[str, str]]] = []

    def fake_llm(messages):
        sent.append(messages)
        return {
            "summary": "本月餐饮支出较上月明显上升并超出预算。",
            "suggestions": ["缩减高价外卖频次", "下月优先控制餐饮预算", "每周复盘一次进度"],
        }

    with_llm = monthly_review.run(
        conn, _cfg(tmp_path), month="2026-10", today=TODAY, llm_call=fake_llm
    )
    assert sent
    prompt_body = sent[0][1]["content"]
    assert "m10_f1" not in prompt_body
    assert "张三私密商户名" not in prompt_body
    assert "LLM 定性总结" in with_llm
    assert "缩减高价外卖频次" in with_llm


def test_budget_coach_proposes_without_writing_and_writes_only_when_confirmed(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    _seed_spending_months(conn)

    plan = budget_coach.run(conn, _cfg(tmp_path), month="2026-10", today=TODAY)
    assert plan.sample_months == ("2026-07", "2026-08", "2026-09")
    # 7/8/9 月总支出分别为 140000, 180000, 160000 -> 中位数 160000
    assert plan.total_median_cents == 160000
    assert plan.total_conservative_cents == 136000  # 85%
    assert plan.total_balanced_cents == 160000  # 100%
    cats = {c.category: c for c in plan.categories}
    assert cats["food"].median_cents == 110000
    assert cats["food"].conservative_cents == 93500
    assert cats["shopping"].median_cents == 50000
    assert "[来源: knowledge/budgeting.md#月度预算分配原则]" in plan.citations
    # 未确认绝不写库
    assert db.load_budgets(conn) == []

    with pytest.raises(ValueError, match="确认"):
        budget_coach.apply_plan(conn, plan, "conservative", confirmed=False)
    assert db.load_budgets(conn) == []

    saved = budget_coach.apply_plan(conn, plan, "conservative", confirmed=True)
    assert len(saved) == 3
    assert len(db.load_budgets(conn, month="2026-10")) == 3


def test_anomaly_explain_generates_checkins_and_actions(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    # 造高频小额 + 环比显著上涨
    rows = [
        Txn(f"sep{i}", "alipay", date(2026, 9, i + 1), 3000, "合成快餐", "合成快餐", "food")
        for i in range(3)
    ]
    rows += [
        Txn(f"oct{i}", "alipay", date(2026, 10, i * 3 + 1), 2500, "合成咖啡", "合成咖啡", "food")
        for i in range(8)
    ]
    db.insert_txns(conn, rows)

    items = anomaly_explain.run(conn, _cfg(tmp_path), month="2026-10", today=TODAY)
    kinds = {item.source_kind for item in items}
    assert "frequent_small" in kinds
    assert "significant_increase" in kinds
    for item in items:
        assert "spending_goal" in item.suggested_actions
        assert "reclassify_merchant" in item.suggested_actions
        assert "一次性刚需" in item.options

    rendered = anomaly_explain.render_checkins(items)
    assert "消费异动核对清单" in rendered

    # 注入 fake LLM 改写问句，不泄漏 txn_id
    captured: list[str] = []

    def fake_llm(messages):
        captured.append(messages[1]["content"])
        return {"question": "合成咖啡近期频次偏高，这是刚需还是可以设个周上限？"}

    with_llm = anomaly_explain.run(
        conn, _cfg(tmp_path), month="2026-10", today=TODAY, llm_call=fake_llm
    )
    assert captured and all("oct0" not in body for body in captured)
    assert any("设个周上限" in item.question for item in with_llm)


def test_export_guide_returns_cited_export_and_refund_steps(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    cfg = _cfg(tmp_path)

    both = export_guide.run(conn, cfg, "账单导出")
    assert "[来源: knowledge/alipay.md#账单导出]" in both
    assert "[来源: knowledge/wechat.md#账单导出]" in both

    alipay_refund = export_guide.run(conn, cfg, "支付宝 重复扣费 退款")
    assert "[来源: knowledge/alipay.md#申诉与退款]" in alipay_refund
    assert "95188" in alipay_refund

    wechat_export = export_guide.run(conn, cfg, "微信 导出账单")
    assert "[来源: knowledge/wechat.md#账单导出]" in wechat_export
    assert "下载账单" in wechat_export
