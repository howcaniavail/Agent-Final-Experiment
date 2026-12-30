"""M5C 独立审查不通过后的永久整改探针。"""
from __future__ import annotations

import json

import pytest

from bookkeeper.services.adjustments import append_reclass_adjustment
from bookkeeper.services.posting import PostingConflictError
from bookkeeper.services.refunds import allocate_refund
from test_m5_annual import (
    BEGIN,
    YEAR,
    _annual_report,
    _begin,
    _checkpoint,
    _counts,
    _event,
    _finalize,
    _ready_year,
    _status,
)
from test_m5_refunds import _refund


@pytest.mark.parametrize("late_status", [
    "blocked", "ready_to_post", "deferred_unposted",
])
def test_p1_1_late_consumption_enters_same_batch_checkpoint_and_report(
        conn, course_registry, late_status):
    _ready_year(conn)
    begun = _begin(conn, course_registry)
    late = _event(
        conn, course_registry, f"tx-annual-late-{late_status}",
        status=late_status, category="CO-FOOD",
        classification_status="confirmed",
    )
    issue = conn.execute(
        "SELECT * FROM issue WHERE scope=? AND issue_type='classification'",
        (f"event:{late['event_id']}",),
    ).fetchone()
    assert issue["status"] in ("open", "pending", "answered")

    final = _finalize(conn, course_registry)

    checkpoint = _checkpoint(conn)
    item = checkpoint["dispositions"][late["event_id"]]
    entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?",
        (late["event_id"],),
    ).fetchone()
    resolved = conn.execute(
        "SELECT status FROM issue WHERE issue_id=?", (issue["issue_id"],),
    ).fetchone()["status"]
    assert late["event_id"] in checkpoint["consumption_event_ids"]
    assert item["disposition"] == "confirmed"
    assert item["entry_id"] == entry["entry_id"]
    assert entry["entry_type"] == "annual_settlement_adjustment"
    assert entry["adjustment_version"] == 0
    assert resolved == "resolved"
    assert final["status"] == "sealed"
    assert final["report"]["totals"]["original_expense_minor"] == 5000
    assert final["report"]["totals"]["net_expense_minor"] == 5000
    assert late["event_id"] not in \
        final["report"]["exceptions"]["unquantified_event_ids"]
    assert checkpoint["batch_key"] == begun["checkpoint"]["batch_key"]
    assert conn.execute(
        "SELECT COUNT(*) c FROM batch WHERE batch_key='annual-close:2026'"
    ).fetchone()["c"] == 1

    before = _counts(conn)
    sealed_checkpoint = _checkpoint(conn)
    replay = _finalize(conn, course_registry)
    assert replay["replayed"] is True
    assert replay["report"] == final["report"]
    assert _checkpoint(conn) == sealed_checkpoint
    assert _counts(conn) == before


def test_p1_1_late_unquantified_is_memoized_and_exception_sealed(
        conn, course_registry):
    _ready_year(conn)
    _begin(conn, course_registry)
    late = _event(
        conn, course_registry, "tx-annual-late-unquantified",
        status="blocked", amount=None, recognition_basis=None,
        paid_confirmed=0,
    )

    final = _finalize(conn, course_registry)

    item = _checkpoint(conn)["dispositions"][late["event_id"]]
    issue = conn.execute(
        "SELECT status FROM issue WHERE issue_id=?", (item["issue_ids"][0],),
    ).fetchone()["status"]
    assert final["status"] == "sealed_with_exceptions"
    assert item["disposition"] == "unquantified"
    assert item["memo_id"]
    assert issue == "deferred"
    assert late["event_id"] in \
        final["report"]["exceptions"]["unquantified_event_ids"]
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?",
        (late["event_id"],),
    ).fetchone()["c"] == 0


def test_p1_1_late_refund_exception_and_gap_enter_same_checkpoint(
        conn, course_registry):
    _ready_year(conn)
    begun = _begin(conn, course_registry)
    refund = _refund(
        conn, course_registry, record_id="refund-annual-late",
        order_no="order-annual-late-missing", amount=3000,
        refunded_at="2026-08-01T10:00:00+08:00",
    )
    allocate_refund(conn, course_registry, refund["event_id"])
    issue = conn.execute(
        "SELECT issue_id FROM issue WHERE scope=? AND issue_type='refund_unlinked'",
        (f"event:{refund['event_id']}",),
    ).fetchone()["issue_id"]
    conn.execute(
        "INSERT INTO coverage_gap (gap_id,gap_key,source_id,account_id,"
        " range_start,range_end,reason,status,supplement_history,created_at)"
        " VALUES ('gap-annual-late','gap-annual-late','taobao','acc-1',"
        " '2026-06-01','2026-06-30','cookie_expired','open','[]',?)", (BEGIN,),
    )

    final = _finalize(conn, course_registry)

    checkpoint = _checkpoint(conn)
    assert final["status"] == "sealed_with_exceptions"
    assert issue in checkpoint["refund_issue_ids"]
    assert "gap-annual-late" in checkpoint["coverage_gap_ids"]
    assert checkpoint["dispositions"][issue]["disposition"] == \
        "refund_unlinked_retained"
    assert checkpoint["dispositions"]["gap-annual-late"]["disposition"] == \
        "coverage_gap_retained"
    assert issue in final["report"]["exceptions"]["refund_exception_issue_ids"]
    assert "gap-annual-late" in final["report"]["coverage"]["open_gap_ids"]
    assert checkpoint["batch_key"] == begun["checkpoint"]["batch_key"]
    assert conn.execute(
        "SELECT COUNT(*) c FROM batch WHERE batch_key='annual-close:2026'"
    ).fetchone()["c"] == 1

    before = _counts(conn)
    replay = _finalize(conn, course_registry)
    assert replay["replayed"] is True
    assert _counts(conn) == before


def test_p1_1_residual_active_issue_blocks_seal_and_snapshot(
        conn, course_registry):
    _ready_year(conn)
    _begin(conn, course_registry)
    conn.execute(
        "INSERT INTO issue (issue_id,issue_type,scope,status,blocking_flag,"
        " attempt_count,no_progress_count,deadline,origin_period,version,"
        " evidence_refs,resolution,fallback_record) VALUES"
        " ('iss-annual-late-active','classification','batch:annual-late',"
        " 'open',1,0,0,NULL,'2026-05',1,'[]',NULL,NULL)",
    )

    with pytest.raises(PostingConflictError, match="活跃问题"):
        _finalize(conn, course_registry)

    assert _status(conn) == "closing"
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 0
    assert _annual_report(conn, course_registry)["version"] == "preview"


def _closed_annual_v0(conn, registry, record_id):
    event = _event(
        conn, registry, record_id, amount=10000, category="CO-FOOD",
        classification_status="confirmed",
    )
    _ready_year(conn)
    _begin(conn, registry)
    final = _finalize(conn, registry)
    entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?"
        " AND entry_type='annual_settlement_adjustment' AND adjustment_version=0",
        (event["event_id"],),
    ).fetchone()
    snapshot = conn.execute(
        "SELECT content_hash FROM report_snapshot WHERE period='2026'"
        " AND report_kind='annual' AND version='sealed_original'",
    ).fetchone()["content_hash"]
    return event, entry, final, snapshot


def test_p1_2_annual_v0_post_close_reclass_appends_and_replays(
        conn, course_registry):
    event, annual, final, sealed_hash = _closed_annual_v0(
        conn, course_registry, "tx-annual-v0-reclass")

    entry_id = append_reclass_adjustment(
        conn, course_registry, event_id=event["event_id"],
        new_category_id="CO-DAILY", source_issue_id="iss-annual-v0-reclass",
        source_issue_version=1,
    )

    reclass = conn.execute(
        "SELECT * FROM ledger_entry WHERE entry_id=?", (entry_id,),
    ).fetchone()
    assert reclass["entry_type"] == "reclass_adjustment"
    assert reclass["adjustment_version"] == 1
    assert reclass["adjustment_of"] == annual["entry_id"]
    assert reclass["accounting_period"] == "2026-12"
    assert reclass["origin_period"] == annual["origin_period"]
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?"
        " AND entry_type='expense'", (event["event_id"],),
    ).fetchone()["c"] == 0
    assert conn.execute(
        "SELECT content_hash FROM report_snapshot WHERE period='2026'"
        " AND report_kind='annual' AND version='sealed_original'",
    ).fetchone()["content_hash"] == sealed_hash
    sealed = _annual_report(conn, course_registry, version="sealed_original")
    latest = _annual_report(conn, course_registry, version="latest_analysis")
    assert sealed["snapshot_id"] == final["snapshot"]["snapshot_id"]
    assert sealed["categories"][0]["category_id"] == "CO-FOOD"
    assert sealed["totals"]["net_expense_minor"] == 10000
    assert latest["categories"][0]["category_id"] == "CO-DAILY"
    assert latest["totals"]["net_expense_minor"] == 10000

    before = _counts(conn)
    replay_id = append_reclass_adjustment(
        conn, course_registry, event_id=event["event_id"],
        new_category_id="CO-DAILY", source_issue_id="iss-annual-v0-reclass",
        source_issue_version=1,
    )
    assert replay_id == entry_id
    assert _counts(conn) == before
    with pytest.raises(PostingConflictError):
        append_reclass_adjustment(
            conn, course_registry, event_id=event["event_id"],
            new_category_id="CO-HOUSING", source_issue_id="iss-annual-v0-reclass",
            source_issue_version=1,
        )
    assert _counts(conn) == before


@pytest.mark.parametrize("refunded_at", [
    "2026-02-20T10:00:00+08:00",
    "2027-01-20T10:00:00+08:00",
])
def test_p1_2_annual_v0_same_and_cross_period_refunds_deduct_once(
        conn, course_registry, refunded_at):
    event, annual, final, sealed_hash = _closed_annual_v0(
        conn, course_registry, "tx-annual-v0-refund")
    refund = _refund(
        conn, course_registry, record_id=f"refund-annual-v0-{refunded_at[:4]}",
        order_no="order-tx-annual-v0-refund", amount=3000,
        refunded_at=refunded_at,
    )

    result = allocate_refund(conn, course_registry, refund["event_id"])

    adjustment = conn.execute(
        "SELECT * FROM ledger_entry WHERE entry_id=?", (result["entry_id"],),
    ).fetchone()
    allocation = conn.execute(
        "SELECT * FROM refund_allocation WHERE refund_event_id=?",
        (refund["event_id"],),
    ).fetchone()
    note = json.loads(allocation["note"])
    assert result["allocated_amount_minor"] == 3000
    assert adjustment["entry_type"] == "cross_period_adjustment"
    assert adjustment["adjustment_version"] == 1
    assert adjustment["adjustment_of"] == annual["entry_id"]
    assert adjustment["origin_period"] == annual["origin_period"]
    assert adjustment["accounting_period"] == refunded_at[:7]
    assert note["original_entry_id"] == annual["entry_id"]
    assert note["original_entry_type"] == "annual_settlement_adjustment"
    assert note["entry_intent"]["adjustment_of"] == annual["entry_id"]
    for key, value in note["entry_intent"].items():
        assert adjustment[key] == value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?"
        " AND entry_type='expense'", (event["event_id"],),
    ).fetchone()["c"] == 0
    assert conn.execute(
        "SELECT content_hash FROM report_snapshot WHERE period='2026'"
        " AND report_kind='annual' AND version='sealed_original'",
    ).fetchone()["content_hash"] == sealed_hash
    assert _annual_report(
        conn, course_registry, version="sealed_original"
    )["snapshot_id"] == final["snapshot"]["snapshot_id"]

    latest = _annual_report(conn, course_registry, version="latest_analysis")
    if refunded_at.startswith("2026"):
        assert latest["totals"] == {
            "original_expense_minor": 10000,
            "same_year_refund_minor": 3000,
            "net_expense_minor": 7000,
            "cross_year_refund_adjustment_minor": 0,
        }
        assert len(latest["categories"]) == 1
        category = latest["categories"][0]
        assert category["category_id"] == "CO-FOOD"
        assert category["amount_minor"] == 7000
        assert category["classification_status"] == "confirmed"
        assert category["provisional"] is False
    else:
        assert latest["totals"]["net_expense_minor"] == 10000
        assert latest["totals"]["same_year_refund_minor"] == 0
        following = _annual_report(
            conn, course_registry, version="latest_analysis", year="2027")
        assert following["totals"]["original_expense_minor"] == 0
        assert following["totals"]["same_year_refund_minor"] == 0
        assert following["totals"]["net_expense_minor"] == 0
        assert following["totals"]["cross_year_refund_adjustment_minor"] == 3000
        assert len(following["cross_year_adjustments"]) == 1

    before = _counts(conn)
    replay = allocate_refund(conn, course_registry, refund["event_id"])
    assert replay["replayed"] is True
    assert replay["entry_id"] == result["entry_id"]
    assert _counts(conn) == before


@pytest.mark.parametrize("path,tampered", [
    (("original_entry_id",), "ent-fabricated-expense"),
    (("entry_intent", "adjustment_of"), "ent-fabricated-expense"),
    (("entry_intent", "origin_period"), "2026-01"),
    (("entry_intent", "accounting_period"), "2026-03"),
    (("entry_intent", "entry_type"), "refund_offset"),
])
def test_p1_2_annual_refund_replay_rejects_unstable_base_and_entry_intent(
        conn, course_registry, path, tampered):
    event, annual, _, _ = _closed_annual_v0(
        conn, course_registry, "tx-annual-v0-refund-tamper")
    refund = _refund(
        conn, course_registry,
        record_id=f"refund-annual-v0-tamper-{'-'.join(path)}",
        order_no="order-tx-annual-v0-refund-tamper", amount=3000,
        refunded_at="2026-02-20T10:00:00+08:00",
    )
    allocate_refund(conn, course_registry, refund["event_id"])
    allocation = conn.execute(
        "SELECT * FROM refund_allocation WHERE refund_event_id=?",
        (refund["event_id"],),
    ).fetchone()
    note = json.loads(allocation["note"])
    target = note
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = tampered
    conn.execute(
        "UPDATE refund_allocation SET note=? WHERE allocation_id=?",
        (json.dumps(note, ensure_ascii=False), allocation["allocation_id"]),
    )
    before = _counts(conn)

    with pytest.raises(PostingConflictError):
        allocate_refund(conn, course_registry, refund["event_id"])

    assert _counts(conn) == before
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()["c"] == 2
    assert conn.execute(
        "SELECT entry_type FROM ledger_entry WHERE entry_id=?",
        (annual["entry_id"],),
    ).fetchone()["entry_type"] == "annual_settlement_adjustment"
