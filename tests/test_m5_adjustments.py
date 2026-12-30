"""M5A 0004 迁移、重分类与调整版本链失败探针（STATE-006/008）。"""
from __future__ import annotations

import importlib
import shutil
import threading

import pytest
from conftest import inject

from bookkeeper.config import Profile
from bookkeeper.services.interaction import answer_issue
from bookkeeper.services.posting import PostingConflictError, write_entry
from bookkeeper.services.reconcile import process_observations
from bookkeeper.services.rules import load_registry
from bookkeeper.storage import connect, migrate

migrate_module = importlib.import_module("bookkeeper.storage.migrate")
MIGRATIONS_DIR = migrate_module.MIGRATIONS_DIR


def _adjustments():
    return importlib.import_module("bookkeeper.services.adjustments")


def _refunds():
    return importlib.import_module("bookkeeper.services.refunds")


def _post_payment(conn, registry, *, record_id="tx-adjust", amount=5000,
                  paid_at="2026-10-10T10:00:00+08:00", merchant="沃尔玛",
                  product="超市采买"):
    from bookkeeper.services.batch import run_batch
    inject(
        conn, record_type="payment", record_id=record_id,
        normalized={
            "merchant": merchant, "product": product,
            "merchant_order_no": "order-adjust", "paid_at": paid_at,
            "paid_amount_minor": amount,
            "consumption_kind": "ordinary_consumption",
        },
    )
    run_batch(conn, f"batch-{record_id}", registry, target_period=paid_at[:7])
    return conn.execute(
        "SELECT * FROM economic_event WHERE event_type='consumption'"
        " ORDER BY event_id LIMIT 1"
    ).fetchone()


def _classification_issue(conn, event_id, issue_id="iss-reclass"):
    conn.execute(
        "INSERT INTO issue (issue_id,issue_type,scope,status,blocking_flag,"
        " attempt_count,no_progress_count,deadline,origin_period,version,"
        " evidence_refs,resolution,fallback_record) VALUES"
        " (?,?,?,'pending',1,1,0,NULL,?,2,'[]',NULL,NULL)",
        (issue_id, "classification", f"event:{event_id}", "2026-10"),
    )
    return issue_id


def _v3_db(tmp_path, name="v3.db"):
    db = tmp_path / name
    conn = connect(db)
    old = tmp_path / f"{name}.migrations"
    old.mkdir()
    for filename in ("0001_init.sql", "0002_m2.sql", "0003_m3.sql"):
        shutil.copy(MIGRATIONS_DIR / filename, old / filename)
    migrate(conn, migrations_dir=old)
    return conn


def _seed_v3_expense(conn, *, event_id="evt-history", status="posted",
                     category="CO-FOOD", recognition="platform_detail"):
    conn.execute(
        "INSERT INTO economic_event (event_id,event_type,business_time,"
        " amount_minor,currency,amount_status,recognition_basis,"
        " consumption_kind,match_status,personal_consumption_confirmed,"
        " paid_amount_confirmed,duplicate_status,classification_status,"
        " category_id,status,origin_period) VALUES"
        " (?,'consumption','2026-10-10T10:00:00+08:00',5000,'CNY','confirmed',?,"
        " 'ordinary_consumption','matched_high_confidence',1,1,"
        " 'confirmed_not_duplicate','confirmed',?,?,'2026-10')",
        (event_id, recognition, category, status),
    )
    conn.execute(
        "INSERT INTO ledger_entry (entry_id,event_id,entry_type,amount_minor,"
        " currency,accounting_period,posted_at,amount_status,rule_version,"
        " adjustment_version,adjustment_of,posting_key) VALUES"
        " (?,?,'expense',5000,'CNY','2026-10','2026-10-10T10:01:00+08:00',"
        " 'confirmed','1.0.0',0,NULL,?)",
        (f"ent-{event_id}", event_id, f"{event_id}:expense:2026-10:0"),
    )


def test_0004_legal_history_backfills_projection_fields(tmp_path):
    conn = _v3_db(tmp_path)
    _seed_v3_expense(conn)
    before = tuple(conn.execute("SELECT * FROM ledger_entry").fetchone())

    assert migrate(conn) == [4, 5]
    row = conn.execute(
        "SELECT origin_period,category_id,recognition_basis FROM ledger_entry"
        " WHERE event_id='evt-history'"
    ).fetchone()
    assert tuple(row) == ("2026-10", "CO-FOOD", "platform_detail")
    after = tuple(conn.execute("SELECT * FROM ledger_entry").fetchone())
    # 纯追加列只增加投影，不改变既有列的顺序、值或分录身份。
    assert after[:len(before)] == before
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
        " AND name='report_snapshot'"
    ).fetchone() is not None
    assert migrate(conn) == []
    conn.close()


@pytest.mark.parametrize(
    "status,category,recognition",
    [
        ("ready_to_post", "CO-FOOD", "platform_detail"),
        ("posted", None, "platform_detail"),
        ("posted", "CO-FOOD", None),
    ],
)
def test_0004_unsafe_history_stops_before_additive_ddl(
        tmp_path, status, category, recognition):
    conn = _v3_db(tmp_path)
    _seed_v3_expense(conn, status=status, category=category,
                     recognition=recognition)
    with pytest.raises(RuntimeError, match="evt-history"):
        migrate(conn)
    columns = {r[1] for r in conn.execute("PRAGMA table_info('ledger_entry')")}
    assert "origin_period" not in columns
    assert conn.execute(
        "SELECT COUNT(*) c FROM schema_migrations WHERE version=4"
    ).fetchone()["c"] == 0
    conn.close()


def test_state_006_posted_classification_answer_appends_zero_reclass(
        conn, course_registry):
    event = _post_payment(conn, course_registry)
    original = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?", (event["event_id"],)
    ).fetchone()
    before = tuple(original)
    issue_id = _classification_issue(conn, event["event_id"])

    assert answer_issue(conn, course_registry, issue_id,
                        category="CO-DAILY") == "resolved"
    event_after = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event["event_id"],)
    ).fetchone()
    assert event_after["status"] == "posted"
    assert event_after["category_id"] == "CO-DAILY"
    assert event_after["classification_status"] == "confirmed"
    adjustment = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?"
        " AND entry_type='reclass_adjustment'", (event["event_id"],),
    ).fetchone()
    assert adjustment["amount_minor"] == 0
    assert adjustment["adjustment_version"] == 1
    assert adjustment["adjustment_of"] == original["entry_id"]
    assert adjustment["category_id"] == "CO-DAILY"
    assert adjustment["origin_period"] == "2026-10"
    assert tuple(conn.execute(
        "SELECT * FROM ledger_entry WHERE entry_id=?", (original["entry_id"],)
    ).fetchone()) == before
    audit = conn.execute(
        "SELECT decision FROM audit_record WHERE action='reclass_adjustment'"
        " AND event_id=? ORDER BY timestamp DESC LIMIT 1", (event["event_id"],),
    ).fetchone()
    assert audit is not None
    assert "CO-FOOD" in audit["decision"]
    assert "CO-DAILY" in audit["decision"]
    assert issue_id in audit["decision"]


def test_unposted_classification_answer_keeps_existing_ready_path(
        conn, course_registry):
    from bookkeeper.services.batch import run_batch
    inject(
        conn, record_type="payment", record_id="tx-unposted-reclass",
        normalized={
            "merchant": "完全未知商户", "paid_at": "2026-10-10T10:00:00+08:00",
            "paid_amount_minor": 5000,
            "consumption_kind": "ordinary_consumption",
        },
    )
    run_batch(conn, "unposted-classification", course_registry,
              target_period="2026-10")
    issue = conn.execute("SELECT * FROM issue WHERE issue_type='classification'").fetchone()
    event_id = issue["scope"].split(":", 1)[1]
    assert answer_issue(conn, course_registry, issue["issue_id"],
                        category="CO-DAILY") == "resolved"
    event = conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?", (event_id,)
    ).fetchone()
    assert event["status"] == "ready_to_post"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE entry_type='reclass_adjustment'"
    ).fetchone()["c"] == 0


def test_state_008_cross_period_v1_then_reclass_v2_and_full_replay(
        conn, course_registry):
    event = _post_payment(conn, course_registry)
    inject(
        conn, record_type="refund", record_id="refund-adjust-v1",
        normalized={
            "merchant_order_no": "order-adjust",
            "refunded_at": "2026-11-02T10:00:00+08:00",
            "refund_amount_minor": 1000,
        },
    )
    process_observations(conn)
    refund_id = conn.execute(
        "SELECT event_id FROM economic_event WHERE event_type='refund'"
    ).fetchone()["event_id"]
    cross = _refunds().allocate_refund(conn, course_registry, refund_id)
    issue_id = _classification_issue(conn, event["event_id"])
    answer_issue(conn, course_registry, issue_id, category="CO-DAILY")

    entries = conn.execute(
        "SELECT entry_type,adjustment_version,amount_minor FROM ledger_entry"
        " WHERE event_id=? ORDER BY adjustment_version", (event["event_id"],)
    ).fetchall()
    assert [tuple(r) for r in entries] == [
        ("expense", 0, 5000),
        ("cross_period_adjustment", 1, 1000),
        ("reclass_adjustment", 2, 0),
    ]
    reclass = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?"
        " AND entry_type='reclass_adjustment'", (event["event_id"],),
    ).fetchone()
    replay = _adjustments().append_adjustment(
        conn, course_registry, event_id=event["event_id"],
        entry_type="reclass_adjustment", amount_minor=0,
        accounting_period=reclass["accounting_period"],
        origin_period="2026-10", adjustment_version=2,
        adjustment_of=reclass["adjustment_of"], category_id="CO-DAILY",
        recognition_basis="platform_detail",
    )
    replay_refund = _refunds().allocate_refund(
        conn, course_registry, refund_id)
    assert replay == reclass["entry_id"]
    assert replay_refund["entry_id"] == cross["entry_id"]
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()["c"] == 3


@pytest.mark.parametrize(
    "overrides",
    [
        {"amount_minor": 4999},
        {"currency": "USD"},
        {"origin_period": "2026-09"},
        {"amount_status": "estimated"},
        {"category_id": "CO-DAILY"},
        {"recognition_basis": "user_specified"},
        {"adjustment_of": "ent-other"},
    ],
)
def test_write_entry_replay_any_substantive_intent_conflict_is_l4(
        conn, course_registry, overrides):
    event = _post_payment(conn, course_registry)
    with pytest.raises(PostingConflictError):
        write_entry(
            conn, event_id=event["event_id"], entry_type="expense",
            registry=course_registry, **overrides,
        )


def test_reclass_audit_failure_rolls_back_entry_category_and_answer(
        conn, course_registry):
    event = _post_payment(conn, course_registry)
    issue_id = _classification_issue(conn, event["event_id"])
    conn.execute(
        "CREATE TRIGGER fail_reclass_audit BEFORE INSERT ON audit_record"
        " WHEN NEW.action='reclass_adjustment' AND NEW.result='created'"
        " BEGIN SELECT RAISE(ABORT, 'injected reclass audit failure'); END;"
    )
    with pytest.raises(Exception, match="injected reclass audit failure"):
        answer_issue(conn, course_registry, issue_id, category="CO-DAILY")
    current = conn.execute(
        "SELECT category_id,status FROM economic_event WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()
    assert tuple(current) == ("CO-FOOD", "posted")
    assert conn.execute(
        "SELECT status FROM issue WHERE issue_id=?", (issue_id,)
    ).fetchone()["status"] == "pending"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE entry_type='reclass_adjustment'"
    ).fetchone()["c"] == 0


@pytest.mark.parametrize(
    "entry_type,amount,version,adjustment_of,period",
    [
        ("cross_period_adjustment", 0, 1, "original", "2026-11"),
        ("reclass_adjustment", 1, 1, "original", "2026-10"),
        ("cross_period_adjustment", 100, 2, "original", "2026-11"),
        ("cross_period_adjustment", 100, 1, None, "2026-11"),
        ("cross_period_adjustment", 100, 1, "original", "bad-period"),
    ],
)
def test_internal_adjustment_helper_rejects_invalid_intent(
        conn, course_registry, entry_type, amount, version, adjustment_of, period):
    event = _post_payment(conn, course_registry)
    original_id = conn.execute(
        "SELECT entry_id FROM ledger_entry WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()["entry_id"]
    with pytest.raises(ValueError):
        _adjustments().append_adjustment(
            conn, course_registry, event_id=event["event_id"],
            entry_type=entry_type, amount_minor=amount,
            accounting_period=period, origin_period="2026-10",
            adjustment_version=version,
            adjustment_of=original_id if adjustment_of else None,
            category_id="CO-FOOD", recognition_basis="platform_detail",
        )


def test_concurrent_reclass_versions_serialize_without_overwrite(tmp_path):
    db = tmp_path / "concurrent-reclass.db"
    setup = connect(db)
    migrate(setup)
    registry = load_registry(Profile.COURSE)
    event = _post_payment(setup, registry)
    setup.close()
    barrier = threading.Barrier(3)
    errors = []

    def worker(category, issue_id):
        conn = connect(db)
        try:
            barrier.wait()
            _adjustments().append_reclass_adjustment(
                conn, registry, event_id=event["event_id"],
                new_category_id=category, source_issue_id=issue_id,
                source_issue_version=1,
            )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            conn.close()

    threads = [
        threading.Thread(target=worker, args=("CO-DAILY", "iss-reclass-a")),
        threading.Thread(target=worker, args=("CO-SHOPPING", "iss-reclass-b")),
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=15)
    assert not errors
    assert all(not thread.is_alive() for thread in threads)
    conn = connect(db)
    rows = conn.execute(
        "SELECT adjustment_version,amount_minor FROM ledger_entry"
        " WHERE entry_type='reclass_adjustment' ORDER BY adjustment_version"
    ).fetchall()
    assert [tuple(r) for r in rows] == [(1, 0), (2, 0)]
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()["status"] == "posted"
    conn.close()
