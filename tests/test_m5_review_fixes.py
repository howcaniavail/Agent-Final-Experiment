"""M5A 独立审查整改永久探针（P0/P1/P2）。

只覆盖审查指出的账户隔离、0004 重入、问题版本重放、退款入账门禁、
稳定分录意图、批次恢复和双配置底层等价，不涉及 M5B/M5C。
"""
from __future__ import annotations

import importlib
import json

import pytest
from test_m5_adjustments import (
    _classification_issue,
    _post_payment,
    _seed_v3_expense,
    _v3_db,
)
from test_m5_refunds import _payment, _refund

from bookkeeper.config import Profile
from bookkeeper.services.adjustments import append_reclass_adjustment
from bookkeeper.services.batch import run_batch
from bookkeeper.services.interaction import (
    answer_issue,
    deliver_interaction_pack,
    reopen_issue,
)
from bookkeeper.services.posting import (
    BusinessReject,
    PostingConflictError,
    post_ready_events,
    write_entry,
)
from bookkeeper.services.refunds import allocate_refund
from bookkeeper.services.rules import load_registry
from bookkeeper.storage import connect, migrate

migrate_module = importlib.import_module("bookkeeper.storage.migrate")
refunds_module = importlib.import_module("bookkeeper.services.refunds")


def test_p0_single_other_account_candidate_never_allocates(conn, course_registry):
    _payment(
        conn, course_registry, record_id="tx-other-only", account="acc-other",
        order_no="order-other-only",
    )
    refund = _refund(
        conn, course_registry, record_id="refund-other-only", account="acc-refund",
        order_no="order-other-only", amount=5000,
    )

    result = allocate_refund(conn, course_registry, refund["event_id"])

    assert result["status"] == "unlinked"
    assert result["allocated_amount_minor"] == 0
    assert result["entry_id"] is None
    allocation = conn.execute(
        "SELECT original_event_id,allocated_amount_minor,ledger_entry_id"
        " FROM refund_allocation WHERE refund_event_id=?",
        (refund["event_id"],),
    ).fetchone()
    assert tuple(allocation) == (None, 0, None)
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE entry_type IN"
        " ('refund_offset','cross_period_adjustment')"
    ).fetchone()["c"] == 0
    issue = conn.execute(
        "SELECT resolution FROM issue WHERE issue_type='refund_unlinked'"
        " AND scope=?", (f"event:{refund['event_id']}",),
    ).fetchone()
    assert json.loads(issue["resolution"])["reason"] == "account_scope_not_found"


def test_p1_1_0004_hook_failure_recovers_reentrantly(
        tmp_path, monkeypatch):
    conn = _v3_db(tmp_path, "v3-reentrant.db")
    _seed_v3_expense(conn)
    before = tuple(conn.execute("SELECT * FROM ledger_entry").fetchone())
    original_hook = migrate_module.PY_MIGRATIONS[4]

    def bad_hook(_conn):
        raise RuntimeError("injected 0004 projection failure")

    monkeypatch.setitem(migrate_module.PY_MIGRATIONS, 4, bad_hook)
    with pytest.raises(RuntimeError, match="injected 0004"):
        migrate(conn)
    assert conn.execute(
        "SELECT COUNT(*) c FROM schema_migrations WHERE version=4"
    ).fetchone()["c"] == 0

    monkeypatch.setitem(migrate_module.PY_MIGRATIONS, 4, original_hook)
    assert migrate(conn) == [4, 5]
    assert migrate(conn) == []
    row = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id='evt-history'"
    ).fetchone()
    assert (row["origin_period"], row["category_id"], row["recognition_basis"]) == (
        "2026-10", "CO-FOOD", "platform_detail")
    after = tuple(row)
    assert after[:len(before)] == before
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
        " AND name='report_snapshot'"
    ).fetchone() is not None
    conn.close()


def test_p1_2_reopened_issue_version_appends_reclass_end_to_end(
        conn, course_registry):
    event = _post_payment(conn, course_registry)
    issue_id = _classification_issue(conn, event["event_id"])  # version=2

    assert answer_issue(conn, course_registry, issue_id,
                        category="CO-DAILY") == "resolved"
    first = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?"
        " AND entry_type='reclass_adjustment'", (event["event_id"],),
    ).fetchone()
    first_audit = conn.execute(
        "SELECT decision FROM audit_record WHERE action='reclass_adjustment'"
        " AND event_id=? ORDER BY timestamp DESC LIMIT 1", (event["event_id"],),
    ).fetchone()
    assert json.loads(first_audit["decision"])["source_issue_version"] == 2

    reopen_issue(conn, issue_id, reason="new_evidence")
    delivered = deliver_interaction_pack(
        conn, batch_key="batch-tx-adjust", registry=course_registry)
    assert issue_id in delivered["delivered"]
    assert answer_issue(conn, course_registry, issue_id,
                        category="CO-SHOPPING") == "resolved"

    entries = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?"
        " AND entry_type='reclass_adjustment' ORDER BY adjustment_version",
        (event["event_id"],),
    ).fetchall()
    assert [r["adjustment_version"] for r in entries] == [1, 2]
    assert entries[0]["entry_id"] == first["entry_id"]
    assert entries[0]["category_id"] == "CO-DAILY"
    assert entries[1]["category_id"] == "CO-SHOPPING"
    current = conn.execute(
        "SELECT category_id,status FROM economic_event WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()
    assert tuple(current) == ("CO-SHOPPING", "posted")
    issue = conn.execute(
        "SELECT version,resolution,status FROM issue WHERE issue_id=?", (issue_id,)
    ).fetchone()
    assert issue["version"] == 3
    assert issue["status"] == "resolved"
    assert json.loads(issue["resolution"])["category_id"] == "CO-SHOPPING"
    active = conn.execute(
        "SELECT target_category_id,source_answer_version"
        " FROM classification_precedent WHERE event_id=? AND status='active'",
        (event["event_id"],),
    ).fetchall()
    assert [tuple(r) for r in active] == [("CO-SHOPPING", 3)]
    audits = conn.execute(
        "SELECT decision FROM audit_record WHERE action='reclass_adjustment'"
        " AND event_id=? ORDER BY timestamp", (event["event_id"],),
    ).fetchall()
    assert [json.loads(r["decision"])["source_issue_version"] for r in audits] == [2, 3]

    replayed = append_reclass_adjustment(
        conn, course_registry, event_id=event["event_id"],
        new_category_id="CO-SHOPPING", source_issue_id=issue_id,
        source_issue_version=3,
    )
    assert replayed == entries[1]["entry_id"]
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?"
        " AND entry_type='reclass_adjustment'", (event["event_id"],),
    ).fetchone()["c"] == 2


def _second_review_reclass_case(conn, registry):
    event = _post_payment(conn, registry)
    issue_id = _classification_issue(conn, event["event_id"])  # version=2
    assert answer_issue(conn, registry, issue_id, category="CO-DAILY") == "resolved"
    reopen_issue(conn, issue_id, reason="new_evidence")
    deliver_interaction_pack(
        conn, batch_key="batch-tx-adjust", registry=registry)
    assert answer_issue(
        conn, registry, issue_id, category="CO-SHOPPING") == "resolved"
    return event, issue_id


def _ledger_and_audit_snapshot(conn):
    return {
        table: [tuple(row) for row in conn.execute(
            f"SELECT * FROM {table} ORDER BY rowid")]
        for table in ("ledger_entry", "audit_record")
    }


def test_second_review_same_version_different_category_rejects_zero_writes(
        conn, course_registry):
    event, issue_id = _second_review_reclass_case(conn, course_registry)
    before = _ledger_and_audit_snapshot(conn)

    with pytest.raises(PostingConflictError):
        append_reclass_adjustment(
            conn, course_registry, event_id=event["event_id"],
            new_category_id="CO-FOOD", source_issue_id=issue_id,
            source_issue_version=3,
        )

    assert _ledger_and_audit_snapshot(conn) == before


@pytest.mark.parametrize(
    "field,tampered",
    [
        ("category_id", "CO-DAILY"),
        ("posting_key", "tampered-reclass-posting-key"),
        ("adjustment_version", 9),
    ],
)
def test_second_review_reclass_replay_rejects_tampered_entry(
        conn, course_registry, field, tampered):
    event, issue_id = _second_review_reclass_case(conn, course_registry)
    entry = conn.execute(
        "SELECT entry_id FROM ledger_entry WHERE event_id=?"
        " AND entry_type='reclass_adjustment' AND adjustment_version=2",
        (event["event_id"],),
    ).fetchone()
    conn.execute(
        f"UPDATE ledger_entry SET {field}=? WHERE entry_id=?",
        (tampered, entry["entry_id"]),
    )
    before = _ledger_and_audit_snapshot(conn)

    with pytest.raises(PostingConflictError):
        append_reclass_adjustment(
            conn, course_registry, event_id=event["event_id"],
            new_category_id="CO-SHOPPING", source_issue_id=issue_id,
            source_issue_version=3,
        )

    assert _ledger_and_audit_snapshot(conn) == before


def test_second_review_no_original_rows_reports_original_not_found(
        conn, course_registry):
    refund = _refund(
        conn, course_registry, record_id="refund-no-original-rows",
        order_no="order-no-original-rows", amount=5000,
    )

    result = allocate_refund(conn, course_registry, refund["event_id"])

    assert result["status"] == "unlinked"
    assert result["allocated_amount_minor"] == 0
    assert result["entry_id"] is None
    issue = conn.execute(
        "SELECT resolution FROM issue WHERE issue_type='refund_unlinked'"
        " AND scope=?", (f"event:{refund['event_id']}",),
    ).fetchone()
    assert json.loads(issue["resolution"])["reason"] == "original_not_found"


def _make_ready_refund(conn, registry):
    refund = _refund(conn, registry, record_id="refund-ready-expense", amount=5000)
    conn.execute(
        "UPDATE economic_event SET status='ready_to_post',"
        " personal_consumption_confirmed=1,paid_amount_confirmed=1,"
        " duplicate_status='confirmed_not_duplicate' WHERE event_id=?",
        (refund["event_id"],),
    )
    return refund


def test_p1_3_post_ready_events_never_posts_refund_as_expense(
        conn, course_registry):
    refund = _make_ready_refund(conn, course_registry)

    result = post_ready_events(conn, course_registry)

    assert result == {"posted": [], "failed": [], "l4": None}
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?"
        " AND entry_type='expense'", (refund["event_id"],),
    ).fetchone()["c"] == 0
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (refund["event_id"],),
    ).fetchone()["status"] == "ready_to_post"


def test_p1_3_write_entry_rejects_refund_expense_combination(
        conn, course_registry):
    refund = _make_ready_refund(conn, course_registry)

    with pytest.raises(BusinessReject):
        write_entry(
            conn, event_id=refund["event_id"], entry_type="expense",
            registry=course_registry,
        )

    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?",
        (refund["event_id"],),
    ).fetchone()["c"] == 0
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (refund["event_id"],),
    ).fetchone()["status"] == "ready_to_post"


def _allocated_cross_refund(conn, registry):
    _payment(conn, registry)
    refund = _refund(
        conn, registry, amount=5000,
        refunded_at="2026-11-02T10:00:00+08:00",
    )
    result = allocate_refund(conn, registry, refund["event_id"])
    return refund, result


def test_p1_4_allocation_note_persists_stable_entry_intent(
        conn, course_registry):
    _refund_row, result = _allocated_cross_refund(conn, course_registry)
    allocation = conn.execute(
        "SELECT * FROM refund_allocation WHERE ledger_entry_id=?",
        (result["entry_id"],),
    ).fetchone()
    note = json.loads(allocation["note"])

    intent = note["entry_intent"]
    assert intent == {
        "event_id": allocation["original_event_id"],
        "entry_type": "cross_period_adjustment",
        "amount_minor": 5000,
        "currency": "CNY",
        "accounting_period": "2026-11",
        "origin_period": "2026-10",
        "amount_status": "confirmed",
        "category_id": "CO-FOOD",
        "recognition_basis": "platform_detail",
        "adjustment_version": 1,
        "adjustment_of": note["original_entry_id"],
    }


@pytest.mark.parametrize(
    "field,tampered",
    [
        ("currency", "USD"),
        ("recognition_basis", "user_specified"),
        ("accounting_period", "2026-10"),
        ("origin_period", "2026-11"),
        ("entry_type", "reclass_adjustment"),
        ("adjustment_of", None),
        ("adjustment_version", 2),
        ("category_id", "CO-DAILY"),
        ("amount_status", "estimated"),
    ],
)
def test_p1_4_replay_rejects_tampered_entry_from_stable_intent(
        conn, course_registry, field, tampered):
    _refund_row, result = _allocated_cross_refund(conn, course_registry)
    if field == "adjustment_of":
        other = _payment(
            conn, course_registry, record_id="tx-other-adjustment-of",
            order_no="order-other-adjustment-of",
        )
        tampered = conn.execute(
            "SELECT entry_id FROM ledger_entry WHERE event_id=?"
            " AND entry_type='expense'", (other["event_id"],),
        ).fetchone()["entry_id"]
    conn.execute(
        f"UPDATE ledger_entry SET {field}=? WHERE entry_id=?",
        (tampered, result["entry_id"]),
    )

    with pytest.raises(PostingConflictError):
        allocate_refund(conn, course_registry, _refund_row["event_id"])


def test_p2_batch_refund_l4_failed_then_same_key_recovers(
        conn, course_registry, monkeypatch):
    _payment(conn, course_registry)
    refund = _refund(conn, course_registry, amount=5000)
    original_allocate = refunds_module.allocate_refund

    def injected_l4(conn_arg, registry_arg, event_id):
        if event_id == refund["event_id"]:
            raise PostingConflictError("injected refund batch L4")
        return original_allocate(conn_arg, registry_arg, event_id)

    monkeypatch.setattr(refunds_module, "allocate_refund", injected_l4)
    failed = run_batch(conn, "refund-l4-recovery", course_registry,
                       target_period="2026-10")
    assert failed["result"] == "failed"
    assert failed["l4"]["error_code"] == "PostingConflictError"
    assert failed["refunds"]["l4"]["event_id"] == refund["event_id"]
    batch = conn.execute(
        "SELECT current_stage,finished_at FROM batch WHERE batch_key=?",
        ("refund-l4-recovery",),
    ).fetchone()
    assert tuple(batch) == ("failed", None)
    assert conn.execute(
        "SELECT COUNT(*) c FROM refund_allocation WHERE refund_event_id=?",
        (refund["event_id"],),
    ).fetchone()["c"] == 0

    monkeypatch.setattr(refunds_module, "allocate_refund", original_allocate)
    recovered = run_batch(conn, "refund-l4-recovery", course_registry,
                          target_period="2026-10")
    assert recovered["result"] == "completed"
    assert recovered["refunds"]["allocated"] == [refund["event_id"]]
    allocation = conn.execute(
        "SELECT allocated_amount_minor,ledger_entry_id FROM refund_allocation"
        " WHERE refund_event_id=?", (refund["event_id"],),
    ).fetchone()
    assert allocation["allocated_amount_minor"] == 5000
    assert allocation["ledger_entry_id"] is not None
    batch = conn.execute(
        "SELECT current_stage,finished_at FROM batch WHERE batch_key=?",
        ("refund-l4-recovery",),
    ).fetchone()
    assert batch["current_stage"] == "completed"
    assert batch["finished_at"] is not None
    before_replay = conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"]
    replayed = run_batch(conn, "refund-l4-recovery", course_registry,
                         target_period="2026-10")
    assert replayed["replay"] is True
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == before_replay


def _normalized_refund_snapshot(conn):
    original = conn.execute(
        "SELECT event_id FROM economic_event WHERE event_type='consumption'"
    ).fetchone()["event_id"]
    refund = conn.execute(
        "SELECT event_id FROM economic_event WHERE event_type='refund'"
    ).fetchone()["event_id"]
    entries = conn.execute(
        "SELECT * FROM ledger_entry ORDER BY entry_type,adjustment_version"
    ).fetchall()
    entry_roles = {
        row["entry_id"]: f"entry:{row['entry_type']}:{row['adjustment_version']}"
        for row in entries
    }
    replacements = {
        original: "event:original",
        refund: "event:refund",
        **entry_roles,
    }

    def normalize(value):
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()}
        if isinstance(value, list):
            return [normalize(item) for item in value]
        if isinstance(value, str):
            value = replacements.get(value, value)
            for source, target in sorted(
                    replacements.items(), key=lambda item: -len(item[0])):
                value = value.replace(source, target)
            if value.startswith("CO-") or value.startswith("PE-"):
                return "category:original"
            return value
        return value

    normalized_entries = []
    for row in entries:
        item = dict(row)
        item.pop("posted_at")
        item["category_id"] = "category:original"
        normalized_entries.append(normalize(item))
    allocation = dict(conn.execute("SELECT * FROM refund_allocation").fetchone())
    allocation["allocation_id"] = "allocation"
    allocation["note"] = normalize(json.loads(allocation["note"]))
    return {
        "entries": normalized_entries,
        "allocation": normalize(allocation),
    }


def test_p2_two_profiles_have_equivalent_normalized_ledger_and_allocation(
        tmp_path):
    snapshots = {}
    for profile in (Profile.COURSE, Profile.PERSONAL):
        db = tmp_path / f"{profile.value}-refund.db"
        conn = connect(db)
        migrate(conn)
        registry = load_registry(profile)
        _refund_row, _result = _allocated_cross_refund(conn, registry)
        snapshots[profile.value] = _normalized_refund_snapshot(conn)
        conn.close()

    assert snapshots["course"] == snapshots["personal"]
    assert snapshots["course"]["allocation"]["allocated_amount_minor"] == 5000
    assert snapshots["course"]["allocation"]["adjustment_type"] == \
        "cross_period_adjustment"

