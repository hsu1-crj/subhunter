"""Reproducible course walkthrough using generated bills and a local normalization mock.

Run from any directory: python tools/demo_acceptance.py
No API key, network access, or personal bill is needed. The temporary database is discarded.
"""

from __future__ import annotations

import sys
import tempfile
from contextlib import closing
from datetime import date
from pathlib import Path

# Direct execution (`python tools/demo_acceptance.py`) needs the repository root on sys.path.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from subhunter import db, report, skills  # noqa: E402
from subhunter.auditor import audit, session  # noqa: E402
from subhunter.auditor.pipeline import run_import  # noqa: E402
from subhunter.config import Config  # noqa: E402
from subhunter.merchant_profile import product_key  # noqa: E402
from subhunter.models import KIND_POST_CANCELLATION_CHARGE, Txn  # noqa: E402
from tools.make_fixtures import make_all  # noqa: E402

AUDIT_DAY = date(2026, 10, 19)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="subhunter-acceptance-") as tmp:
        base = Path(tmp)
        paths = make_all(base / "bills")
        cfg = Config(
            db_path=base / "demo.db",
            llm_base_url=None,
            llm_api_key=None,
            llm_model=None,
            llm_model_cheap=None,
            knowledge_dir=ROOT / "knowledge",
        )
        with closing(db.connect(cfg.db_path)) as conn:
            bills = sorted(paths.values())
            first = run_import(conn, bills, "999999", cfg)
            assert not first.errors and first.inserted >= 100, first
            again = run_import(conn, bills, "999999", cfg)
            assert not again.errors and again.inserted == 0 and again.skipped == first.inserted
            print(f"合成账单导入：{first.inserted} 笔；重复导入：{again.inserted} 笔新增")

            # Injected callable stands in for the JSON result of a normalization model.
            # normalize_txns still applies mask.llm_scrub before calling it; no HTTP request occurs.
            mock_inputs: list[str] = []

            def local_mock(scrubbed_merchant: str) -> dict[str, str | None]:
                mock_inputs.append(scrubbed_merchant)
                # No category override: preserve the importer's transfer/refund classification.
                return {"canonical": scrubbed_merchant, "category": None}

            initial = audit.run_audit(conn, cfg, today=AUDIT_DAY, llm_call=local_mock)
            assert initial.normalize.llm_calls == len(mock_inputs) > 0
            assert any(e["kind"] == "price_hike" for e in initial.events)
            assert any(e["kind"] == "duplicate_charge" for e in initial.events)
            keys = {t.key for t in db.load_txns(conn)}
            for event in initial.events:
                assert event["evidence_txn_ids"], event
                assert set(event["evidence_txn_ids"]) <= keys, event
            example = next(e for e in initial.events if e["kind"] == "price_hike")
            print(
                f"本地归一 mock：{len(mock_inputs)} 个不同未知商户；"
                f"规则证据：{example['kind']} -> {', '.join(example['evidence_txn_ids'])}"
            )
            print(f"审计报告生成：{len(report.render_audit(initial))} 字符（合成数据）")

            # A repeat audit must reuse merchant_cache and built-in normalization rules.
            def unexpected_call(_: str) -> dict[str, str]:
                raise AssertionError("缓存命中不应触发归一模型")

            cached = audit.run_audit(conn, cfg, today=AUDIT_DAY, llm_call=unexpected_call)
            assert cached.normalize.llm_calls == 0
            assert cached.normalize.cached_hits == initial.normalize.cached_hits + len(mock_inputs)
            # 仅限本机处理的交易对手在两次审计中都保留原文。
            assert cached.normalize.unresolved == initial.normalize.unresolved
            print(f"重复审计：{cached.normalize.cached_hits} 个内置规则/缓存命中，0 次 mock 调用")

            charge = Txn("DEMO_POST_CANCEL_01", "alipay", date(2026, 10, 27), 14500, "ChatGPT Plus")
            service = next(
                s
                for s in cached.services
                if s.merchant_canonical == "OpenAI" and s.product_key == product_key(charge)
            )
            assert service.service_id is not None
            guide = skills.get("guide").run(conn, cfg, service.service_id)
            assert "[来源: knowledge/openai.md#订阅管理]" in guide, guide
            print("Skill guide：OpenAI 退订步骤 [来源: knowledge/openai.md#订阅管理]")

            # Record an intended cancellation first; only executing it changes service state.
            planned = session.decide(
                conn, service.service_id, "cancel", today=AUDIT_DAY, due_date=AUDIT_DAY
            )
            assert planned.status == "open"
            assert db.get_service(conn, service.service_id).status == "active"
            assert "待办: cancel" in report.render_today(conn, AUDIT_DAY)
            print("决定：cancel=open；到期提醒仍在，服务未取消")

            executed = session.execute_decision(conn, planned.decision_id, today=AUDIT_DAY)
            assert executed is not None and executed.status == "done"
            assert db.get_service(conn, service.service_id).status == "cancelled"
            db.insert_txns(conn, [charge])
            rechecked = audit.run_audit(
                conn, cfg, today=date(2026, 10, 27), llm_call=unexpected_call
            )
            post = [
                e
                for e in rechecked.events
                if e["kind"] == KIND_POST_CANCELLATION_CHARGE
                and e["service_id"] == service.service_id
            ]
            assert post and any("alipay:DEMO_POST_CANCEL_01" in e["evidence_txn_ids"] for e in post)
            assert db.get_service(conn, service.service_id).status == "zombie"
            assert any(
                e.kind == "status_change" and "alipay:DEMO_POST_CANCEL_01" in e.evidence_txn_ids
                for e in db.load_events(conn, origin="session", service_id=service.service_id)
            )
            print(
                "复审：cancelled -> zombie；post_cancellation_charge -> alipay:DEMO_POST_CANCEL_01"
            )
            print("以上全为合成数据、本地 mock 与确定性规则；未调用真实 LLM API。")


if __name__ == "__main__":
    main()
