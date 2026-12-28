"""用旧版 DDL 建合成账本，验证迁移、跨连接可见性与业务键。"""

import multiprocessing
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from multiprocessing.synchronize import Barrier
from pathlib import Path

import pytest

from subhunter import db
from subhunter.auditor.audit import run_audit
from subhunter.config import Config
from subhunter.models import Txn


@pytest.fixture
def v6(tmp_path: Path) -> Path:
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            """
            CREATE TABLE services(
              service_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
              merchant_canonical TEXT NOT NULL UNIQUE, billing_period TEXT NOT NULL,
              amount_cents INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'active',
              first_seen TEXT NOT NULL, last_charged TEXT NOT NULL, expected_next TEXT,
              price_history TEXT NOT NULL DEFAULT '[]');
            CREATE TABLE decisions(
              decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
              service_id INTEGER NOT NULL REFERENCES services(service_id), action TEXT NOT NULL,
              reason TEXT NOT NULL DEFAULT '', decided_at TEXT NOT NULL, executed_at TEXT,
              due_date TEXT, status TEXT NOT NULL DEFAULT 'open', followup_result TEXT);
            CREATE TABLE audit_events(
              event_id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
              service_id INTEGER REFERENCES services(service_id), severity TEXT NOT NULL,
              evidence_txn_ids TEXT NOT NULL DEFAULT '[]', detail TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL, origin TEXT NOT NULL DEFAULT 'rule');
            CREATE TABLE transactions(
              txn_id TEXT NOT NULL, source TEXT NOT NULL, date TEXT NOT NULL,
              amount_cents INTEGER NOT NULL, merchant_raw TEXT NOT NULL, merchant_canonical TEXT,
              category TEXT, memo_masked TEXT NOT NULL DEFAULT '',
              merchant_counterparty TEXT NOT NULL DEFAULT '', product_raw TEXT NOT NULL DEFAULT '',
              transaction_type TEXT NOT NULL DEFAULT '', direction TEXT NOT NULL DEFAULT '',
              PRIMARY KEY(source, txn_id));
            INSERT INTO services VALUES(14,'合成旧服务','合成商户','monthly',1000,'cancelled',
              '2026-09-10','2026-10-10',NULL,'[["2026-10-10",1000]]');
            INSERT INTO services SELECT 99,'已删除','已删除',billing_period,amount_cents,status,
              first_seen,last_charged,expected_next,price_history FROM services WHERE service_id=14;
            DELETE FROM services WHERE service_id=99;
            INSERT INTO decisions(service_id,action,decided_at) VALUES(14,'cancel','2026-10-11');
            INSERT INTO transactions
              (txn_id,source,date,amount_cents,merchant_raw,merchant_canonical)
              VALUES(' A001 ','alipay','2026-10-10',1000,'合成月费','合成商户');
            INSERT INTO audit_events(kind,service_id,severity,evidence_txn_ids,created_at,origin)
              VALUES('status_change',14,'info','["alipay: A001 "]','2026-10-11','session'),
                    ('idle_suspect',14,'warn','["alipay: A001 "]','2026-10-10','rule');
            PRAGMA user_version=6;
            """
        )
    return path


def _service(product: str, status: str = "active") -> dict:
    return {
        "name": f"合成服务 {product}",
        "merchant_canonical": "合成商户",
        "product_key": product,
        "billing_period": "monthly",
        "amount_cents": 2000,
        "status": status,
        "first_seen": "2026-09-10",
        "last_charged": "2026-10-10",
        "expected_next": "2026-11-10",
        "price_history": [["2026-10-10", 2000]],
    }


def test_v6_migration_preserves_identity_and_groups_by_product(v6: Path) -> None:
    with closing(db.connect(v6)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (db.SCHEMA_VERSION,)
        assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
        (legacy,) = db.load_services(conn)
        assert (legacy.service_id, legacy.product_key, legacy.status) == (14, "", "cancelled")
        assert legacy.price_history == [(date(2026, 10, 10), 1000)]
        legacy_key = (legacy.merchant_canonical, "")
        large = _service("200GB")
        small = _service("50GB", "idle_suspect")
        large_key = (legacy.merchant_canonical, "200GB")
        small_key = (legacy.merchant_canonical, "50GB")
        with db.transaction(conn):
            db.rewrite_events(conn, [])
            ids = db.replace_services(conn, [large, small])
            assert ids[large_key] != ids[small_key]
            assert min(ids.values()) > 99
            db.add_decision(conn, ids[small_key], "investigate")
            db.append_event(conn, kind="status_change", service_id=ids[large_key])
        assert db.replace_services(conn, [small, large]) == ids
        assert db.service_status_map(conn) == {
            legacy_key: "cancelled",
            small_key: "idle_suspect",
            large_key: "active",
        }
        decisions = db.decisions_by_service_key(conn)
        actions = {(key, d.service_id, d.action) for key, group in decisions.items() for d in group}
        assert actions == {
            (legacy_key, 14, "cancel"),
            (small_key, ids[small_key], "investigate"),
        }
        temporary = _service("临时套餐")
        db.replace_services(conn, [temporary])
        db.replace_services(conn, [])
        assert {s.service_id for s in db.load_services(conn)} == {14, *ids.values()}
        assert [e.service_id for e in db.load_events(conn)] == [14, ids[large_key]]
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None


def test_restore_legacy_backup_over_previously_initialized_path(v6: Path) -> None:
    path = v6.with_name("restored.db")
    with closing(db.connect(path)) as conn:
        assert db.load_services(conn) == []
    v6.replace(path)
    with closing(db.connect(path)) as conn:
        (old,) = db.load_services(conn)
        assert (old.service_id, old.product_key) == (14, "")
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA synchronous").fetchone() == (1,)
        assert conn.execute("PRAGMA busy_timeout").fetchone() == (5000,)


def test_newer_database_version_is_preserved(v6: Path) -> None:
    with closing(sqlite3.connect(v6)) as conn, conn:
        conn.execute(f"PRAGMA user_version={db.SCHEMA_VERSION + 1}")
    with pytest.raises(sqlite3.DatabaseError, match=f"版本 {db.SCHEMA_VERSION + 1}"):
        db.connect(v6)
    with closing(sqlite3.connect(v6)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (db.SCHEMA_VERSION + 1,)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert conn.execute("SELECT service_id FROM services").fetchone() == (14,)


def test_recognized_product_preserves_identity_and_rejects_collisions(v6: Path) -> None:
    with closing(db.connect(v6)) as conn:
        db.replace_services(conn, [_service("200GB")])
        with pytest.raises(sqlite3.IntegrityError), db.transaction(conn):
            db.rekey_service(conn, 14, "50GB")
            db.rekey_service(conn, 14, "200GB")
        assert db.get_service(conn, 14).product_key == ""
        db.rekey_service(conn, 14, "50GB")
    with closing(db.connect(v6)) as reader:
        service = db.get_service(reader, 14)
        assert (service.product_key, service.status) == ("50GB", "cancelled")
        (decision,) = db.decisions_by_service_key(reader)[("合成商户", "50GB")]
        assert decision.service_id == 14
        assert db.load_events(reader, origin="session")[0].service_id == 14


@pytest.fixture
def v6_two_products(v6: Path) -> Path:
    with closing(sqlite3.connect(v6)) as conn, conn:
        conn.execute("UPDATE transactions SET product_raw='iCloud 50GB'")
        conn.executemany(
            "INSERT INTO transactions"
            " (txn_id, source, date, amount_cents, merchant_raw, product_raw)"
            " VALUES(?, 'alipay', ?, ?, '合成月费', ?)",
            [
                ("A002", "2026-11-10", 1200, "iCloud 50GB"),
                ("B001", "2026-10-12", 2000, "iCloud 200GB"),
                ("B002", "2026-11-12", 2400, "iCloud 200GB"),
            ],
        )
    return v6


def test_migrated_cancel_tracks_only_the_recognized_product(v6_two_products: Path) -> None:
    with closing(sqlite3.connect(v6_two_products)) as conn, conn:
        conn.execute(
            "UPDATE decisions SET status='done', executed_at='2026-10-11' WHERE service_id=14"
        )
    cfg = Config(v6_two_products, None, None, None, None)
    with closing(db.connect(v6_two_products)) as conn:
        db.cache_put(conn, "合成月费", "合成商户", "subscription")
        assert db.get_service(conn, 14).product_key == ""
    for _ in range(2):
        with closing(db.connect(v6_two_products)) as conn:
            run_audit(conn, cfg, today=date(2026, 11, 13))
            services = db.load_services(conn)
            (small,) = [s for s in services if "50gb" in s.product_key.casefold()]
            (large,) = [s for s in services if "200gb" in s.product_key.casefold()]
            assert {s.service_id for s in services} == {14, large.service_id}
            assert (small.service_id, small.status, large.status) == (14, "zombie", "active")
            (decision,) = db.decisions_by_service_key(conn)[("合成商户", small.product_key)]
            assert (decision.service_id, decision.status, decision.executed_at) == (
                14,
                "done",
                date(2026, 10, 11),
            )
            (post,) = [e for e in db.load_events(conn) if e.kind == "post_cancellation_charge"]
            assert (post.service_id, post.evidence_txn_ids) == (14, ["alipay:A002"])
            original, zombie = db.load_events(conn, origin="session")
            assert (original.service_id, original.evidence_txn_ids) == (14, ["alipay: A001 "])
            assert (zombie.service_id, zombie.evidence_txn_ids) == (14, ["alipay:A002"])


def test_reaudit_after_migration_links_findings_to_the_correct_product(
    v6_two_products: Path,
) -> None:
    v6 = v6_two_products
    with closing(sqlite3.connect(v6)) as conn, conn:
        # 旧台账确实混合了两个产品，拆分后历史决定仍归原服务。
        conn.execute(
            "UPDATE services SET last_charged='2026-10-12', price_history=? WHERE service_id=14",
            ('[["2026-10-10",1000],["2026-10-12",2000]]',),
        )
    cfg = Config(v6, None, None, None, None)
    with closing(db.connect(v6)) as conn:
        db.cache_put(conn, "合成月费", "合成商户", "subscription")
        previous_services, previous_events = db.load_services(conn), db.load_events(conn)
        conn.execute(
            "CREATE TEMP TRIGGER abort_event BEFORE INSERT ON audit_events BEGIN "
            "SELECT RAISE(ABORT, '合成写入故障'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="合成写入故障"):
            run_audit(conn, cfg, today=date(2026, 11, 13))
        assert db.load_services(conn) == previous_services
        assert db.load_events(conn) == previous_events
        conn.execute("DROP TRIGGER abort_event")
        for _ in range(2):
            run_audit(conn, cfg, today=date(2026, 11, 13))
            products = {s.product_key: s.service_id for s in db.load_services(conn)}
            assert products[""] == db.load_decisions(conn)[0].service_id == 14
            hikes = {
                e.service_id: set(e.evidence_txn_ids)
                for e in db.load_events(conn, origin="rule")
                if e.kind == "price_hike"
            }
            small = next(sid for key, sid in products.items() if "50gb" in key.casefold())
            large = next(sid for key, sid in products.items() if "200gb" in key.casefold())
            assert hikes == {
                small: {"alipay: A001 ", "alipay:A002"},
                large: {"alipay:B001", "alipay:B002"},
            }
            (history,) = db.load_events(conn, origin="session")
            assert (history.service_id, history.evidence_txn_ids) == (14, ["alipay: A001 "])


@pytest.mark.parametrize("direction", ["", "支出"])
def test_reimport_adds_time_without_duplicate_or_precision_loss(v6: Path, direction: str) -> None:
    record = {
        "imported_at": "2026-12-01",
        "display_name": "合成账单",
        "content_hash": "abc",
        "source": "alipay",
        "date_start": "2026-10-10",
        "date_end": "2026-10-10",
        "count": 1,
        "error": "",
    }
    when = datetime(2026, 10, 10, 23, 55, 42)
    with closing(db.connect(v6)) as conn:
        (old,) = db.load_txns(conn)
        assert old.charged_at is None
        precise = replace(old, txn_id="A001", charged_at=when, direction=direction)
        result = db.record_import(conn, record, [precise])
        assert (result["inserted"], result["skipped"], result["corrected"]) == (0, 1, 1)
        for duplicate in (precise, replace(precise, charged_at=None)):
            assert db.record_import(conn, record, [duplicate])["corrected"] == 0
        (saved,) = db.load_txns(conn, merchant="合成商户")
        assert (saved.key, saved.charged_at) == (old.key, when)
        assert db.load_events(conn)[0].evidence_txn_ids == [saved.key]
        other = replace(precise, source="wechat", merchant_canonical=None)
        assert db.insert_txns(conn, [other]) == (1, 0)
        assert db.load_txns(conn, "wechat", merchant=other.merchant_raw) == [other]
        assert db.load_txns(conn, "wechat", merchant="合成商户") == []


def test_migration_invalid_foreign_key_rolls_back_schema_and_version(v6: Path) -> None:
    with closing(sqlite3.connect(v6)) as conn, conn:
        conn.execute("UPDATE decisions SET service_id=13")
    with pytest.raises(sqlite3.IntegrityError):
        db.connect(v6)
    with closing(sqlite3.connect(v6)) as conn, conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (6,)
        assert "charged_at" not in {r[1] for r in conn.execute("PRAGMA table_info(transactions)")}
        assert "product_key" not in {r[1] for r in conn.execute("PRAGMA table_info(services)")}
        conn.execute("UPDATE decisions SET service_id=14")
    with closing(db.connect(v6)) as conn:
        assert db.load_decisions(conn)[0].service_id == 14


def test_audit_helpers_are_atomic_and_readers_see_last_commit(v6: Path) -> None:
    with closing(db.connect(v6)) as conn:
        before = db.load_events(conn)
        with pytest.raises(sqlite3.IntegrityError), db.transaction(conn):
            db.rewrite_events(conn, [])
            ids = db.replace_services(conn, [_service("50GB")])
            db.set_service_status(conn, 14, "zombie")
            db.add_decision(conn, next(iter(ids.values())), "keep")
            with closing(db.connect(v6)) as reader:
                assert [s.status for s in db.load_services(reader)] == ["cancelled"]
                assert db.load_events(reader) == before
            db.append_event(conn, kind="status_change", service_id=-1)
        assert db.load_events(conn) == before
        assert [s.status for s in db.load_services(conn)] == ["cancelled"]
        assert [d.action for d in db.load_decisions(conn)] == ["cancel"]


def _concurrent_import(path: Path, barrier: Barrier, index: int) -> None:
    barrier.wait(timeout=10)
    with closing(db.connect(path)) as conn:
        txn = Txn("overlap", "wechat", date(2026, 10, 10), 1500, "合成月费")
        db.insert_txns(conn, [txn, replace(txn, txn_id=f"unique-{index}")])


@pytest.mark.parametrize("legacy", [False, True])
def test_concurrent_first_open_and_overlapping_imports(v6: Path, legacy: bool) -> None:
    path = v6 if legacy else v6.with_name("fresh.db")
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(3)
    workers = [ctx.Process(target=_concurrent_import, args=(path, barrier, i)) for i in range(3)]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=15)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
    with closing(db.connect(path)) as conn:
        assert {t.txn_id for t in db.load_txns(conn, "wechat")} == {
            "overlap",
            "unique-0",
            "unique-1",
            "unique-2",
        }
        if legacy:
            assert db.load_decisions(conn)[0].service_id == 14
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
