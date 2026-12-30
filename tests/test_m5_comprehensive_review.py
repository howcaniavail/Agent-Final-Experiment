"""M5 综合独立验收不通过后的永久失败探针。"""
from __future__ import annotations

import importlib
import json

import pytest

from bookkeeper.services.batch import run_batch
from bookkeeper.services.posting import PostingConflictError
from bookkeeper.services.refunds import allocate_refund
from test_m5_annual import (
    FINAL, _begin as _begin_annual, _event, _finalize as _finalize_annual,
    _ready_year, _status as _annual_status,
)
from test_m5_periods import DEADLINE, START, _begin, _finalize, _status
from test_m5_refunds import _issue, _payment, _refund
from test_m5_reports import _pay


def _periods():
    return importlib.import_module("bookkeeper.services.periods")


def _business_rows(conn):
    return {
        table: [tuple(row) for row in conn.execute(
            f"SELECT * FROM {table} ORDER BY rowid")]
        for table in (
            "economic_event", "issue", "refund_allocation", "ledger_entry",
        )
    }


def _defer_unlinked_refund(conn, registry, record_id, order_no):
    refund = _refund(
        conn, registry, record_id=record_id, order_no=order_no, amount=5000,
        refunded_at="2026-10-20T10:00:00+08:00",
    )
    allocate_refund(conn, registry, refund["event_id"])
    _begin(conn, registry, period="2026-10", as_of_at=START)
    final = _finalize(conn, registry, period="2026-10", as_of_at=DEADLINE)
    assert final["status"] == "sealed_with_exceptions"
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (refund["event_id"],),
    ).fetchone()["status"] == "deferred_unposted"
    return refund


def test_deferred_unlinked_refund_empty_batch_replay_is_stable(
        conn, course_registry):
    refund = _defer_unlinked_refund(
        conn, course_registry, "refund-review-deferred-replay",
        "order-review-deferred-replay",
    )
    issue = _issue(conn, refund["event_id"], "refund_unlinked")
    before = _business_rows(conn)

    result = run_batch(
        conn, "batch-review-deferred-empty", course_registry,
        target_period="2026-11",
    )

    assert result["result"] != "failed"
    assert result["refunds"]["l4"] is None
    after = _business_rows(conn)
    for table in ("economic_event", "refund_allocation", "ledger_entry"):
        assert after[table] == before[table]
    current_issue = _issue(conn, refund["event_id"], "refund_unlinked")
    for key in issue.keys():
        if key != "fallback_record":
            assert current_issue[key] == issue[key]
    old_fallback = json.loads(issue["fallback_record"])
    new_fallback = json.loads(current_issue["fallback_record"])
    for key in ("reason", "action", "original_issue"):
        assert new_fallback[key] == old_fallback[key]
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (refund["event_id"],),
    ).fetchone()["status"] == "deferred_unposted"
    assert current_issue["status"] == issue["status"] == "deferred"

    before_replay = _business_rows(conn)
    replay = run_batch(
        conn, "batch-review-deferred-empty", course_registry,
        target_period="2026-11",
    )
    assert replay["replay"] is True
    assert replay["result"] != "failed"
    assert _business_rows(conn) == before_replay


def test_month_close_snapshot_crash_recovers_with_deferred_refund(
        conn, course_registry, monkeypatch):
    refund = _refund(
        conn, course_registry, record_id="refund-review-close-crash",
        order_no="order-review-close-crash", amount=5000,
    )
    allocate_refund(conn, course_registry, refund["event_id"])
    _begin(conn, course_registry)
    module = _periods()
    original_save = module.save_report_snapshot

    def injected_crash(*args, **kwargs):
        original_save(*args, **kwargs)
        raise RuntimeError("injected deferred refund close crash")

    monkeypatch.setattr(module, "save_report_snapshot", injected_crash)
    with pytest.raises(RuntimeError, match="injected deferred refund close crash"):
        _finalize(conn, course_registry)
    assert _status(conn) == "closing"
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 0
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (refund["event_id"],),
    ).fetchone()["status"] == "deferred_unposted"
    before = _business_rows(conn)

    monkeypatch.setattr(module, "save_report_snapshot", original_save)
    recovered = _finalize(conn, course_registry)

    assert recovered["status"] == "sealed_with_exceptions"
    assert _business_rows(conn) == before
    assert conn.execute(
        "SELECT COUNT(*) c FROM report_snapshot WHERE period='2026-10'"
        " AND report_kind='monthly' AND version='sealed_original'"
    ).fetchone()["c"] == 1
    allocation = conn.execute(
        "SELECT * FROM refund_allocation WHERE refund_event_id=?",
        (refund["event_id"],),
    ).fetchone()
    assert allocation["allocated_amount_minor"] == 0
    assert allocation["ledger_entry_id"] is None
    assert json.loads(allocation["note"])["unallocated_amount_minor"] == 5000


def test_refilling_gap_remains_month_and_year_exception(conn, course_registry):
    conn.execute(
        "INSERT INTO source_coverage_contract (declaration_id,source_id,"
        " account_id,profile,version,coverage_start,coverage_end,source_type,"
        " account_owner,payment_methods_covered,coverage_status,known_limitations,"
        " confirmed_at,superseded_at) VALUES ('decl-review-refilling','alipay',"
        " 'acc-1','course',1,'2026-10-01',NULL,'payment','self','[]',"
        " 'declared_complete','[]',?,NULL)", (START,),
    )
    conn.execute(
        "INSERT INTO coverage_gap (gap_id,gap_key,source_id,account_id,"
        " range_start,range_end,reason,status,supplement_history,created_at)"
        " VALUES ('gap-review-refilling','gap-review-refilling','alipay','acc-1',"
        " '2026-10-03','2026-10-04','cookie_expired','refilling','[]',?)",
        (START,),
    )
    _begin(conn, course_registry)

    final = _finalize(conn, course_registry)
    annual = importlib.import_module(
        "bookkeeper.services.reports").build_annual_report(
            conn, course_registry, year="2026", version="latest_analysis")

    assert final["status"] == "sealed_with_exceptions"
    assert final["report"]["coverage"]["status"] == "partial"
    assert final["report"]["coverage"]["open_gap_ids"] == ["gap-review-refilling"]
    assert final["exception_summary"]["open_coverage_gap_ids"] == [
        "gap-review-refilling"]
    assert annual["coverage"]["status"] == "partial"
    assert annual["coverage"]["open_gap_ids"] == ["gap-review-refilling"]
    assert annual["exceptions"]["open_coverage_gap_ids"] == [
        "gap-review-refilling"]


def test_deferred_unlinked_refund_allocates_after_late_original_posts(
        conn, course_registry):
    refund = _defer_unlinked_refund(
        conn, course_registry, "refund-review-deferred-late-original",
        "order-review-deferred-late-original",
    )
    issue = _issue(conn, refund["event_id"], "refund_unlinked")

    original = _payment(
        conn, course_registry, record_id="tx-review-deferred-late-original",
        order_no="order-review-deferred-late-original", amount=10000,
        paid_at="2026-11-02T10:00:00+08:00", batch="batch-review-late-original",
    )

    allocation = conn.execute(
        "SELECT * FROM refund_allocation WHERE refund_event_id=?",
        (refund["event_id"],),
    ).fetchone()
    resolved = _issue(conn, refund["event_id"], "refund_unlinked")
    assert allocation["original_event_id"] == original["event_id"]
    assert allocation["allocated_amount_minor"] == 5000
    assert allocation["ledger_entry_id"] is not None
    assert resolved["issue_id"] == issue["issue_id"]
    assert resolved["status"] == "resolved"
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (refund["event_id"],),
    ).fetchone()["status"] == "posted"


def _assert_annual_integrity_conflict(conn):
    assert _annual_status(conn) == "closing"
    assert conn.execute(
        "SELECT COUNT(*) c FROM report_snapshot WHERE period='2026'"
        " AND report_kind='annual'"
    ).fetchone()["c"] == 0


def test_annual_posted_consumption_missing_legal_v0_blocks_final_seal(
        conn, course_registry):
    original = _pay(
        conn, course_registry, "tx-review-annual-missing-v0", amount=10000)
    _ready_year(conn)
    _begin_annual(conn, course_registry)
    conn.execute(
        "DELETE FROM ledger_entry WHERE event_id=? AND entry_type='expense'"
        " AND adjustment_version=0", (original["event_id"],))

    with pytest.raises(PostingConflictError):
        _finalize_annual(conn, course_registry)

    _assert_annual_integrity_conflict(conn)


def test_annual_checkpoint_entry_deleted_before_final_transaction_rolls_back(
        conn, course_registry, monkeypatch):
    original = _event(
        conn, course_registry, "tx-review-annual-checkpoint-entry",
        category="CO-FOOD", classification_status="confirmed")
    _ready_year(conn)
    _begin_annual(conn, course_registry)
    module = importlib.import_module("bookkeeper.services.annual")
    original_dispose = module._dispose_consumption

    def dispose_then_delete(*args, **kwargs):
        item = original_dispose(*args, **kwargs)
        conn.execute(
            "DELETE FROM ledger_entry WHERE entry_id=?", (item["entry_id"],))
        return item

    monkeypatch.setattr(module, "_dispose_consumption", dispose_then_delete)
    with pytest.raises(PostingConflictError):
        _finalize_annual(conn, course_registry)

    _assert_annual_integrity_conflict(conn)
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (original["event_id"],),
    ).fetchone()["status"] == "posted"


def test_annual_all_database_refund_conservation_blocks_even_with_exceptions(
        conn, course_registry, monkeypatch):
    original = _pay(
        conn, course_registry, "tx-review-annual-refund-overflow", amount=10000)
    first = _refund(
        conn, course_registry, record_id="refund-review-annual-overflow-1",
        order_no="order-tx-review-annual-refund-overflow", amount=6000)
    second = _refund(
        conn, course_registry, record_id="refund-review-annual-overflow-2",
        order_no="order-tx-review-annual-refund-overflow", amount=6000,
        refunded_at="2026-10-21T10:00:00+08:00")
    allocate_refund(conn, course_registry, first["event_id"])
    allocate_refund(conn, course_registry, second["event_id"])
    _ready_year(conn)
    _begin_annual(conn, course_registry)
    module = importlib.import_module("bookkeeper.services.annual")
    original_dispose = module._dispose_refund

    def dispose_then_tamper(*args, **kwargs):
        item = original_dispose(*args, **kwargs)
        allocation = conn.execute(
            "SELECT * FROM refund_allocation WHERE refund_event_id=?",
            (second["event_id"],),
        ).fetchone()
        note = json.loads(allocation["note"])
        note["excess_amount_minor"] = 0
        note["entry_intent"]["amount_minor"] = 6000
        conn.execute(
            "UPDATE refund_allocation SET allocated_amount_minor=6000,note=?"
            " WHERE allocation_id=?",
            (json.dumps(note, ensure_ascii=False), allocation["allocation_id"]),
        )
        conn.execute(
            "UPDATE ledger_entry SET amount_minor=6000 WHERE entry_id=?",
            (allocation["ledger_entry_id"],),
        )
        return item

    monkeypatch.setattr(module, "_dispose_refund", dispose_then_tamper)
    with pytest.raises(PostingConflictError):
        _finalize_annual(conn, course_registry)

    _assert_annual_integrity_conflict(conn)
    assert conn.execute(
        "SELECT SUM(allocated_amount_minor) AS amount FROM refund_allocation"
        " WHERE original_event_id=?", (original["event_id"],),
    ).fetchone()["amount"] == 12000


def test_annual_positive_allocation_without_entry_or_valid_note_is_l4(
        conn, course_registry):
    original = _pay(
        conn, course_registry, "tx-review-annual-invalid-allocation", amount=10000)
    refund = _refund(
        conn, course_registry, record_id="refund-review-annual-invalid-allocation",
        order_no="order-tx-review-annual-invalid-allocation", amount=3000)
    allocate_refund(conn, course_registry, refund["event_id"])
    conn.execute(
        "UPDATE refund_allocation SET ledger_entry_id=NULL,note='{}'"
        " WHERE refund_event_id=?", (refund["event_id"],))
    _ready_year(conn)
    _begin_annual(conn, course_registry)

    with pytest.raises(PostingConflictError):
        _finalize_annual(conn, course_registry)

    _assert_annual_integrity_conflict(conn)
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (original["event_id"],),
    ).fetchone()["status"] == "posted"
    assert _annual_status(conn, period="2026-12") == "sealed"
