"""M5C 年度清算、年报、快照与恢复失败探针（§8 M5C）。"""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from bookkeeper.config import Profile
from bookkeeper.domain.enums import EventStatus
from bookkeeper.services.adjustments import append_reclass_adjustment
from bookkeeper.services.posting import post_ready_events
from bookkeeper.services.refunds import allocate_refund
from bookkeeper.services.rules import load_registry
from bookkeeper.storage import connect, migrate
from test_m5_refunds import _refund
from test_m5_reports import _pay, _unclassified

YEAR = "2026"
BEGIN = "2027-01-10T09:00:00+08:00"
FINAL = "2027-01-10T10:00:00+08:00"


def _annual():
    return importlib.import_module("bookkeeper.services.annual")


def _reports():
    return importlib.import_module("bookkeeper.services.reports")


def _seal(conn, period="2026-12", status="sealed"):
    conn.execute(
        "INSERT INTO period_ledger (period,status,coverage_status,sealed_at,"
        " report_versions,exception_summary) VALUES (?,?,'unknown',?,'[]','{}')"
        " ON CONFLICT(period) DO UPDATE SET status=excluded.status",
        (period, status, FINAL),
    )


def _ready_year(conn):
    _seal(conn)


def _begin(conn, registry, *, year=YEAR, as_of_at=BEGIN):
    return _annual().begin_annual_close(
        conn, registry, year=year, as_of_at=as_of_at)


def _finalize(conn, registry, *, year=YEAR, as_of_at=FINAL):
    return _annual().finalize_annual_close(
        conn, registry, year=year, as_of_at=as_of_at)


def _checkpoint(conn, year=YEAR):
    row = conn.execute(
        "SELECT exception_summary FROM period_ledger WHERE period=?", (year,)
    ).fetchone()
    return json.loads(row["exception_summary"])["annual_checkpoint"]


def _status(conn, period=YEAR):
    return conn.execute(
        "SELECT status FROM period_ledger WHERE period=?", (period,)
    ).fetchone()["status"]


def _counts(conn):
    return {
        table: conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
        for table in ("report_snapshot", "audit_record", "issue",
                      "ledger_entry", "economic_event", "batch")
    }


def _event(conn, registry, record_id, *, paid_at="2026-02-10T10:00:00+08:00",
           amount=5000, amount_status=None, recognition_basis="payment_screenshot",
           paid_confirmed=1, personal=1, duplicate="confirmed_not_duplicate",
           kind="ordinary_consumption", category=None,
           classification_status="unclassified", status="deferred_unposted",
           normalized_extra=None):
    event = _unclassified(
        conn, registry, record_id, paid_at=paid_at,
        amount=1000 if amount is None else amount,
    )
    if amount_status is None:
        amount_status = "unknown" if amount is None else "confirmed"
    conn.execute(
        "UPDATE economic_event SET status=?,amount_minor=?,amount_status=?,"
        " recognition_basis=?,paid_amount_confirmed=?,"
        " personal_consumption_confirmed=?,duplicate_status=?,consumption_kind=?,"
        " category_id=?,classification_status=? WHERE event_id=?",
        (status, amount, amount_status, recognition_basis, paid_confirmed,
         personal, duplicate, kind, category, classification_status,
         event["event_id"]),
    )
    if normalized_extra:
        row = conn.execute(
            "SELECT o.observation_id,o.normalized_fields FROM observation o"
            " JOIN event_observation eo ON o.observation_id=eo.observation_id"
            " WHERE eo.event_id=?", (event["event_id"],),
        ).fetchone()
        normalized = json.loads(row["normalized_fields"])
        normalized.update(normalized_extra)
        conn.execute(
            "UPDATE observation SET normalized_fields=? WHERE observation_id=?",
            (json.dumps(normalized, ensure_ascii=False), row["observation_id"]),
        )
    return conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event["event_id"],)
    ).fetchone()


def _annual_report(conn, registry, *, version="preview", year=YEAR):
    return _reports().build_annual_report(
        conn, registry, year=year, version=version)


def test_annual_001_confirmed_first_v0_preserves_evidence_category_and_month(
        conn, course_registry):
    event = _event(
        conn, course_registry, "tx-annual-001", category="CO-FOOD",
        classification_status="confirmed",
    )
    _seal(conn, "2026-02", "sealed_with_exceptions")
    conn.execute(
        "INSERT INTO report_snapshot (snapshot_id,period,profile,report_kind,"
        " version,revision,content_hash,payload,created_at) VALUES"
        " ('snap-feb','2026-02','course','monthly','sealed_original',1,"
        " 'legacy-hash','{\"legacy\":true}','2026-03-01T00:00:00+08:00')"
    )
    _ready_year(conn)

    _begin(conn, course_registry)
    final = _finalize(conn, course_registry)

    entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?", (event["event_id"],)
    ).fetchone()
    disposed = conn.execute(
        "SELECT status,amount_status,recognition_basis,category_id,"
        " classification_status FROM economic_event WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()
    assert entry["entry_type"] == "annual_settlement_adjustment"
    assert entry["adjustment_version"] == 0
    assert entry["adjustment_of"] is None
    assert entry["origin_period"] == "2026-02"
    assert entry["accounting_period"] == "2026-12"
    assert entry["posted_at"] == FINAL
    assert entry["amount_status"] == "confirmed"
    assert entry["recognition_basis"] == "payment_screenshot"
    assert tuple(disposed) == (
        "posted", "confirmed", "payment_screenshot", "CO-FOOD", "confirmed")
    assert final["status"] == "sealed"
    assert _status(conn, "2026-02") == "sealed_with_exceptions"
    assert conn.execute(
        "SELECT payload FROM report_snapshot WHERE snapshot_id='snap-feb'"
    ).fetchone()["payload"] == '{"legacy":true}'


@pytest.mark.parametrize("profile,target", [
    (Profile.COURSE, "SYS-PENDING-VERIFICATION"),
    (Profile.PERSONAL, "PE-RESERVE"),
])
def test_annual_002_estimated_dual_profile_and_normal_gate_unchanged(
        conn, profile, target):
    registry = load_registry(profile)
    event = _event(
        conn, registry, f"tx-annual-002-{profile.value}",
        recognition_basis="order_display", paid_confirmed=0,
    )
    _ready_year(conn)
    _begin(conn, registry)
    final = _finalize(conn, registry)

    entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?", (event["event_id"],)
    ).fetchone()
    assert final["status"] == "sealed"
    assert entry["amount_status"] == "estimated"
    assert entry["recognition_basis"] == "annual_settlement"
    assert entry["category_id"] == target
    assert entry["adjustment_version"] == 0 and entry["adjustment_of"] is None

    ordinary = _event(
        conn, registry, f"tx-normal-gate-{profile.value}",
        paid_at="2026-03-01T10:00:00+08:00", status="ready_to_post",
        recognition_basis="order_display", paid_confirmed=0,
    )
    posted = post_ready_events(conn, registry)
    assert posted["posted"] == []
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=? AND entry_type='expense'",
        (ordinary["event_id"],),
    ).fetchone()["c"] == 0


def test_annual_003_unknown_amount_memo_zero_entry_and_exception(
        conn, course_registry):
    event = _event(
        conn, course_registry, "tx-annual-003", amount=None,
        recognition_basis=None, paid_confirmed=0,
    )
    _ready_year(conn)
    _begin(conn, course_registry)
    final = _finalize(conn, course_registry)

    disposed = conn.execute(
        "SELECT status,amount_minor,amount_status,recognition_basis"
        " FROM economic_event WHERE event_id=?", (event["event_id"],),
    ).fetchone()
    assert tuple(disposed) == ("deferred_unposted", None, "unknown", None)
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()["c"] == 0
    item = _checkpoint(conn)["dispositions"][event["event_id"]]
    assert item["disposition"] == "unquantified"
    assert item["memo_id"] and item["issue_ids"] and item["completed_at"]
    assert final["status"] == "sealed_with_exceptions"
    assert event["event_id"] in final["report"]["exceptions"]["unquantified_event_ids"]
    assert final["report"]["totals"]["net_expense_minor"] == 0


def test_annual_004_coverage_gap_retained_without_fabricated_event(
        conn, course_registry):
    _ready_year(conn)
    conn.execute(
        "INSERT INTO coverage_gap (gap_id,gap_key,source_id,account_id,"
        " range_start,range_end,reason,status,supplement_history,created_at)"
        " VALUES ('gap-annual-004','gap-annual-004','taobao','acc-1',"
        " '2026-06-01','2026-06-30','cookie_expired','open','[]',?)", (BEGIN,),
    )
    before = conn.execute("SELECT COUNT(*) c FROM economic_event").fetchone()["c"]
    begun = _begin(conn, course_registry)
    assert begun["checkpoint"]["coverage_gap_ids"] == ["gap-annual-004"]
    final = _finalize(conn, course_registry)

    assert final["status"] == "sealed_with_exceptions"
    assert final["report"]["coverage"]["open_gap_ids"] == ["gap-annual-004"]
    assert _checkpoint(conn)["dispositions"]["gap-annual-004"]["disposition"] == \
        "coverage_gap_retained"
    assert conn.execute("SELECT COUNT(*) c FROM economic_event").fetchone()["c"] == before


def test_annual_005_month_exceptions_do_not_mechanically_propagate(
        conn, course_registry):
    _seal(conn, "2026-02", "sealed_with_exceptions")
    _seal(conn, "2026-11", "sealed_with_exceptions")
    _ready_year(conn)
    _begin(conn, course_registry)
    final = _finalize(conn, course_registry)
    assert final["status"] == "sealed"
    assert final["exception_summary"]["annual_checkpoint"]["dispositions"] == {}


@pytest.mark.parametrize("record_id,extra,kind", [
    ("tx-annual-006", {"order_status": "cancelled"}, "ordinary_consumption"),
    ("tx-annual-010", {"paid_by_other": True}, "paid_by_other"),
])
def test_annual_006_010_exclusions_never_mechanically_estimated(
        conn, course_registry, record_id, extra, kind):
    event = _event(
        conn, course_registry, record_id, recognition_basis="order_display",
        paid_confirmed=0, kind=kind, normalized_extra=extra,
    )
    _ready_year(conn)
    _begin(conn, course_registry)
    final = _finalize(conn, course_registry)

    assert final["status"] == "sealed"
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?", (event["event_id"],)
    ).fetchone()["status"] == "excluded"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()["c"] == 0
    assert _checkpoint(conn)["dispositions"][event["event_id"]]["disposition"] == \
        "excluded"


@pytest.mark.parametrize("record_id,extra", [
    ("tx-annual-007", {"stored_value_order": True, "display_amount_minor": 0}),
    ("tx-annual-008", {"other_payment_channel_unknown": True,
                       "display_amount_minor": 80000}),
])
def test_annual_007_008_forbidden_estimation_becomes_unquantified(
        conn, course_registry, record_id, extra):
    event = _event(
        conn, course_registry, record_id, amount=None,
        recognition_basis=None, paid_confirmed=0, normalized_extra=extra,
    )
    _ready_year(conn)
    _begin(conn, course_registry)
    final = _finalize(conn, course_registry)
    assert final["status"] == "sealed_with_exceptions"
    assert conn.execute(
        "SELECT amount_minor,amount_status FROM economic_event WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()[1] == "unknown"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()["c"] == 0


def test_annual_009_full_refund_net_zero_without_second_expense(
        conn, course_registry):
    event = _pay(
        conn, course_registry, "tx-annual-009", amount=10000,
        paid_at="2026-02-10T10:00:00+08:00",
    )
    refund = _refund(
        conn, course_registry, record_id="refund-annual-009",
        order_no="order-tx-annual-009", amount=10000,
        refunded_at="2026-03-01T10:00:00+08:00",
    )
    allocated = allocate_refund(conn, course_registry, refund["event_id"])
    original = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event["event_id"],),
    ).fetchone()
    original_entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=? AND entry_type='expense'"
        " AND adjustment_version=0", (event["event_id"],),
    ).fetchone()
    allocation = conn.execute(
        "SELECT * FROM refund_allocation WHERE refund_event_id=?",
        (refund["event_id"],),
    ).fetchone()
    adjustment = conn.execute(
        "SELECT * FROM ledger_entry WHERE entry_id=?",
        (allocation["ledger_entry_id"],),
    ).fetchone()
    note = json.loads(allocation["note"])

    # 全退款矩阵判定与合法分配、勾稽和守恒分别验证，不再手工伪造非法终态。
    assert _annual()._fully_refunded(conn, original) is True
    assert original["status"] == "posted"
    assert allocated["allocated_amount_minor"] == 10000
    assert allocation["original_event_id"] == event["event_id"]
    assert adjustment["entry_type"] == "cross_period_adjustment"
    assert adjustment["adjustment_of"] == original_entry["entry_id"]
    assert adjustment["amount_minor"] == allocation["allocated_amount_minor"]
    assert note["refund_amount_minor"] == 10000
    assert (allocation["allocated_amount_minor"] + note["excess_amount_minor"]
            + note["unallocated_amount_minor"]) == 10000

    _ready_year(conn)
    _begin(conn, course_registry)
    final = _finalize(conn, course_registry)

    assert final["status"] == "sealed"
    assert final["report"]["totals"]["original_expense_minor"] == 10000
    assert final["report"]["totals"]["same_year_refund_minor"] == 10000
    assert final["report"]["totals"]["net_expense_minor"] == 0
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?"
        " AND entry_type='annual_settlement_adjustment'", (event["event_id"],),
    ).fetchone()["c"] == 0
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id=?"
        " AND amount_status='estimated'", (event["event_id"],),
    ).fetchone()["c"] == 0


def test_begin_requires_sealed_december(conn, course_registry):
    with pytest.raises(ValueError, match="12 月"):
        _begin(conn, course_registry)
    _seal(conn, status="closing")
    with pytest.raises(ValueError, match="12 月"):
        _begin(conn, course_registry)


def test_begin_freezes_all_year_nonfinal_events_and_replays_read_only(
        conn, course_registry):
    _ready_year(conn)
    expected = []
    for index, status in enumerate(
            ("deferred_unposted", "candidate", "evaluating", "blocked", "ready_to_post")):
        event = _event(
            conn, course_registry, f"tx-annual-scan-{index}", status=status,
            paid_at=f"2026-{index + 1:02d}-10T10:00:00+08:00",
        )
        expected.append(event["event_id"])
    posted = _pay(conn, course_registry, "tx-annual-scan-posted")
    excluded = _event(conn, course_registry, "tx-annual-scan-excluded", status="excluded")
    # 后续 run_batch 会重评此前事项；在全部观察处理完后固定本探针的初始状态。
    statuses = ("deferred_unposted", "candidate", "evaluating", "blocked", "ready_to_post")
    for event, status in zip(expected, statuses):
        conn.execute("DELETE FROM ledger_entry WHERE event_id=?", (event,))
        conn.execute("UPDATE economic_event SET status=? WHERE event_id=?", (status, event))

    begun = _begin(conn, course_registry)
    checkpoint = _checkpoint(conn)
    assert set(checkpoint["consumption_event_ids"]) == set(expected)
    assert posted["event_id"] not in checkpoint["consumption_event_ids"]
    assert excluded["event_id"] not in checkpoint["consumption_event_ids"]
    before = _counts(conn)
    replay = _begin(conn, course_registry, as_of_at="2027-01-11T09:00:00+08:00")
    assert replay["replayed"] is True
    assert replay["checkpoint"] == checkpoint
    assert _counts(conn) == before


def test_per_item_crash_recovers_only_missing_and_terminal_replay_zero_growth(
        conn, course_registry, monkeypatch):
    first = _event(conn, course_registry, "tx-annual-crash-a", category="CO-FOOD",
                   classification_status="confirmed")
    second = _event(conn, course_registry, "tx-annual-crash-b", category="CO-FOOD",
                    classification_status="confirmed")
    _ready_year(conn)
    _begin(conn, course_registry)
    module = _annual()
    original = module._write_annual_entry
    calls = 0

    def crash_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("injected annual item crash")
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "_write_annual_entry", crash_second)
    with pytest.raises(RuntimeError, match="injected annual item crash"):
        _finalize(conn, course_registry)
    assert _status(conn) == "closing"
    assert len(_checkpoint(conn)["dispositions"]) == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE event_id IN (?,?)",
        (first["event_id"], second["event_id"]),
    ).fetchone()["c"] == 1

    monkeypatch.setattr(module, "_write_annual_entry", original)
    recovered = _finalize(conn, course_registry)
    assert recovered["status"] == "sealed"
    assert len(_checkpoint(conn)["dispositions"]) == 2
    before = _counts(conn)
    replay = _finalize(conn, course_registry, as_of_at="2027-01-12T10:00:00+08:00")
    assert replay["replayed"] is True
    assert _counts(conn) == before


def test_final_snapshot_and_status_are_atomic_after_item_commits(
        conn, course_registry, monkeypatch):
    _event(conn, course_registry, "tx-annual-final-crash", category="CO-FOOD",
           classification_status="confirmed")
    _ready_year(conn)
    _begin(conn, course_registry)
    module = _annual()
    original = module.save_report_snapshot

    def injected(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("injected annual final crash")

    monkeypatch.setattr(module, "save_report_snapshot", injected)
    with pytest.raises(RuntimeError, match="injected annual final crash"):
        _finalize(conn, course_registry)
    assert _status(conn) == "closing"
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 0
    assert len(_checkpoint(conn)["dispositions"]) == 1

    monkeypatch.setattr(module, "save_report_snapshot", original)
    final = _finalize(conn, course_registry)
    assert final["status"] == "sealed"
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 1


def test_unlinked_and_excess_refunds_have_independent_final_dispositions(
        conn, course_registry):
    original = _pay(
        conn, course_registry, "tx-annual-refund-original", amount=10000,
        paid_at="2026-06-10T10:00:00+08:00",
    )
    excess = _refund(
        conn, course_registry, record_id="refund-annual-excess",
        order_no="order-tx-annual-refund-original", amount=12000,
        refunded_at="2026-07-01T10:00:00+08:00",
    )
    unlinked = _refund(
        conn, course_registry, record_id="refund-annual-unlinked",
        order_no="order-annual-missing", amount=3000,
        refunded_at="2026-08-01T10:00:00+08:00",
    )
    allocate_refund(conn, course_registry, excess["event_id"])
    allocate_refund(conn, course_registry, unlinked["event_id"])
    valid_entry = conn.execute(
        "SELECT ledger_entry_id FROM refund_allocation WHERE refund_event_id=?",
        (excess["event_id"],),
    ).fetchone()["ledger_entry_id"]
    _ready_year(conn)
    begun = _begin(conn, course_registry)
    assert len(begun["checkpoint"]["refund_issue_ids"]) == 2
    final = _finalize(conn, course_registry)

    assert final["status"] == "sealed_with_exceptions"
    allocation = conn.execute(
        "SELECT * FROM refund_allocation WHERE refund_event_id=?",
        (excess["event_id"],),
    ).fetchone()
    assert allocation["original_event_id"] == original["event_id"]
    assert allocation["allocated_amount_minor"] == 10000
    assert allocation["ledger_entry_id"] == valid_entry
    note = json.loads(allocation["note"])
    assert note["excess_amount_minor"] == 2000
    missing = conn.execute(
        "SELECT * FROM refund_allocation WHERE refund_event_id=?",
        (unlinked["event_id"],),
    ).fetchone()
    assert missing["original_event_id"] is None
    assert missing["allocated_amount_minor"] == 0
    assert missing["ledger_entry_id"] is None
    assert json.loads(missing["note"])["unallocated_amount_minor"] == 3000
    assert not conn.execute(
        "SELECT 1 FROM ledger_entry WHERE entry_type IN ('income','expense')"
        " AND event_id IN (?,?)", (excess["event_id"], unlinked["event_id"]),
    ).fetchone()
    refund_items = [item for item in _checkpoint(conn)["dispositions"].values()
                    if item["disposition"].startswith("refund_")]
    assert len(refund_items) == 2
    assert all(item["memo_id"] and item["issue_ids"] for item in refund_items)


def test_annual_formula_from_entries_and_allocations_separates_cross_year_refund(
        conn, course_registry):
    _pay(conn, course_registry, "tx-annual-prior", amount=10000,
         paid_at="2025-12-10T10:00:00+08:00")
    _pay(conn, course_registry, "tx-annual-current", amount=20000,
         paid_at="2026-04-10T10:00:00+08:00")
    current_refund = _refund(
        conn, course_registry, record_id="refund-annual-current",
        order_no="order-tx-annual-current", amount=5000,
        refunded_at="2026-05-01T10:00:00+08:00",
    )
    prior_refund = _refund(
        conn, course_registry, record_id="refund-annual-prior",
        order_no="order-tx-annual-prior", amount=3000,
        refunded_at="2026-06-01T10:00:00+08:00",
    )
    allocate_refund(conn, course_registry, current_refund["event_id"])
    allocate_refund(conn, course_registry, prior_refund["event_id"])

    report = _annual_report(conn, course_registry)
    assert report["totals"]["original_expense_minor"] == 20000
    assert report["totals"]["same_year_refund_minor"] == 5000
    assert report["totals"]["net_expense_minor"] == 15000
    assert report["totals"]["cross_year_refund_adjustment_minor"] == 3000
    assert len(report["cross_year_adjustments"]) == 1
    assert report["cross_year_adjustments"][0]["origin_period"] == "2025-12"
    assert report["cross_year_adjustments"][0]["category_id"] == "CO-FOOD"
    assert report["totals"]["net_expense_minor"] != 12000


def test_annual_sealed_original_immutable_and_post_close_reclass_latest_revision(
        conn, course_registry):
    event = _pay(conn, course_registry, "tx-annual-snapshot", amount=10000)
    _ready_year(conn)
    _begin(conn, course_registry)
    final = _finalize(conn, course_registry)
    sealed_id = final["snapshot"]["snapshot_id"]

    append_reclass_adjustment(
        conn, course_registry, event_id=event["event_id"],
        new_category_id="CO-DAILY", source_issue_id="iss-annual-latest-1",
        source_issue_version=1,
    )
    sealed = _annual_report(conn, course_registry, version="sealed_original")
    latest = _annual_report(conn, course_registry, version="latest_analysis")
    assert sealed["snapshot_id"] == sealed_id
    assert sealed["categories"][0]["category_id"] == "CO-FOOD"
    assert latest["categories"][0]["category_id"] == "CO-DAILY"
    first = _reports().save_report_snapshot(
        conn, course_registry, period=YEAR, report_kind="annual",
        version="latest_analysis", payload=latest,
    )
    assert first["revision"] == 1
    append_reclass_adjustment(
        conn, course_registry, event_id=event["event_id"],
        new_category_id="CO-HOUSING", source_issue_id="iss-annual-latest-2",
        source_issue_version=1,
    )
    second_payload = _annual_report(conn, course_registry, version="latest_analysis")
    second = _reports().save_report_snapshot(
        conn, course_registry, period=YEAR, report_kind="annual",
        version="latest_analysis", payload=second_payload,
    )
    assert second["revision"] == 2
    assert second["categories"][0]["category_id"] == "CO-HOUSING"
    assert second["totals"]["net_expense_minor"] == 10000


def test_known_amount_with_unreliable_net_relation_retains_fact_in_memo(
        conn, course_registry):
    event = _event(
        conn, course_registry, "tx-annual-known-unreliable", amount=8000,
        duplicate="suspected_duplicate_candidate",
    )
    _ready_year(conn)
    _begin(conn, course_registry)
    final = _finalize(conn, course_registry)
    row = conn.execute(
        "SELECT status,amount_minor,amount_status,recognition_basis"
        " FROM economic_event WHERE event_id=?", (event["event_id"],),
    ).fetchone()
    assert tuple(row) == (
        "deferred_unposted", 8000, "confirmed", "payment_screenshot")
    assert final["status"] == "sealed_with_exceptions"
    item = _checkpoint(conn)["dispositions"][event["event_id"]]
    assert item["disposition"] == "unquantified"
    assert item["amount_minor"] == 8000
    assert item["reason"]


def test_only_unknown_classification_uses_fallback_without_changing_amount_basis(
        conn, course_registry):
    event = _event(conn, course_registry, "tx-annual-only-classification")
    _ready_year(conn)
    _begin(conn, course_registry)
    _finalize(conn, course_registry)
    entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?", (event["event_id"],)
    ).fetchone()
    assert entry["amount_status"] == "confirmed"
    assert entry["recognition_basis"] == "payment_screenshot"
    assert entry["category_id"] == "SYS-PENDING-VERIFICATION"
    disposed = conn.execute(
        "SELECT classification_status FROM economic_event WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()
    assert disposed[0] == "provisional"


def test_annual_and_close_year_cli_preview_save_and_finalize(tmp_path):
    db = tmp_path / "annual-cli.db"
    conn = connect(db)
    migrate(conn)
    _ready_year(conn)
    conn.close()
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root / "src"))
    report_base = [sys.executable, "-m", "bookkeeper.cli.main", "reports",
                   "annual", "--year", YEAR, "--db", str(db)]
    preview = subprocess.run(report_base, cwd=root, env=env, capture_output=True,
                             text=True, check=True)
    assert json.loads(preview.stdout)["report_kind"] == "annual"
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 0
    conn.close()
    saved = subprocess.run(report_base + ["--save-latest"], cwd=root, env=env,
                           capture_output=True, text=True, check=True)
    assert json.loads(saved.stdout)["version"] == "latest_analysis"

    close_base = [sys.executable, "-m", "bookkeeper.cli.main", "periods",
                  "close-year", YEAR, "--as-of", BEGIN, "--db", str(db)]
    begun = subprocess.run(close_base, cwd=root, env=env, capture_output=True,
                           text=True, check=True)
    assert json.loads(begun.stdout)["status"] == "closing"
    final = subprocess.run(
        close_base[:-4] + ["--as-of", FINAL, "--finalize", "--db", str(db)],
        cwd=root, env=env, capture_output=True, text=True, check=True,
    )
    assert json.loads(final.stdout)["status"] == "sealed"
    conn = connect(db)
    assert conn.execute(
        "SELECT COUNT(*) c FROM report_snapshot WHERE report_kind='annual'"
    ).fetchone()["c"] == 2
    conn.close()
