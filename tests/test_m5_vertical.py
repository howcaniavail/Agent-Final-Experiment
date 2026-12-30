"""M5C 端到端垂直验收及 STATE-005 适用回归。"""
from __future__ import annotations

import importlib
import json

from bookkeeper.services.adjustments import append_reclass_adjustment
from bookkeeper.services.batch import run_batch
from bookkeeper.services.interaction import (
    SECTION_LAST_MONTH,
    SECTIONS,
    build_interaction_pack,
)
from bookkeeper.services.refunds import allocate_refund
from test_m5_reports import _pay, _unclassified
from test_m5_refunds import _refund


def _annual():
    return importlib.import_module("bookkeeper.services.annual")


def _reports():
    return importlib.import_module("bookkeeper.services.reports")


def _close_month(conn, registry, period, begin_at, final_at):
    from bookkeeper.services.periods import begin_monthly_close, finalize_monthly_close
    begin_monthly_close(conn, registry, period=period, as_of_at=begin_at)
    return finalize_monthly_close(conn, registry, period=period, as_of_at=final_at)


def test_vertical_refund_month_year_and_post_seal_latest_analysis(
        conn, course_registry):
    original = _pay(
        conn, course_registry, "tx-vertical-original", amount=20000,
        paid_at="2026-10-10T10:00:00+08:00",
    )
    october = _close_month(
        conn, course_registry, "2026-10",
        "2026-11-01T09:00:00+08:00", "2026-11-08T09:00:00+08:00",
    )
    refund = _refund(
        conn, course_registry, record_id="refund-vertical",
        order_no="order-tx-vertical-original", amount=5000,
        refunded_at="2026-11-20T10:00:00+08:00",
    )
    allocate_refund(conn, course_registry, refund["event_id"])
    november = _close_month(
        conn, course_registry, "2026-11",
        "2026-12-01T09:00:00+08:00", "2026-12-08T09:00:00+08:00",
    )
    december = _close_month(
        conn, course_registry, "2026-12",
        "2027-01-01T09:00:00+08:00", "2027-01-08T09:00:00+08:00",
    )
    _annual().begin_annual_close(
        conn, course_registry, year="2026",
        as_of_at="2027-01-10T09:00:00+08:00",
    )
    annual = _annual().finalize_annual_close(
        conn, course_registry, year="2026",
        as_of_at="2027-01-10T10:00:00+08:00",
    )

    assert october["status"] == november["status"] == december["status"] == "sealed"
    assert annual["status"] == "sealed"
    assert annual["report"]["totals"] == {
        "original_expense_minor": 20000,
        "same_year_refund_minor": 5000,
        "net_expense_minor": 15000,
        "cross_year_refund_adjustment_minor": 0,
    }
    october_sealed = _reports().build_monthly_report(
        conn, course_registry, period="2026-10", version="sealed_original")
    november_sealed = _reports().build_monthly_report(
        conn, course_registry, period="2026-11", version="sealed_original")
    assert october_sealed["totals"]["net_expense_minor"] == 20000
    assert november_sealed["totals"]["net_expense_minor"] == -5000

    append_reclass_adjustment(
        conn, course_registry, event_id=original["event_id"],
        new_category_id="CO-DAILY", source_issue_id="iss-vertical-latest",
        source_issue_version=1,
    )
    annual_sealed = _reports().build_annual_report(
        conn, course_registry, year="2026", version="sealed_original")
    annual_latest = _reports().build_annual_report(
        conn, course_registry, year="2026", version="latest_analysis")
    assert annual_sealed["categories"][0]["category_id"] == "CO-FOOD"
    assert annual_latest["categories"][0]["category_id"] == "CO-DAILY"
    assert annual_latest["totals"]["net_expense_minor"] == 15000
    saved = _reports().save_report_snapshot(
        conn, course_registry, period="2026", report_kind="annual",
        version="latest_analysis", payload=annual_latest,
    )
    assert saved["revision"] == 1
    assert _reports().build_monthly_report(
        conn, course_registry, period="2026-10", version="sealed_original"
    )["categories"][0]["category_id"] == "CO-FOOD"


def test_vertical_annual_backfill_enters_december_latest_once(
        conn, course_registry):
    october = _close_month(
        conn, course_registry, "2026-10",
        "2026-11-01T09:00:00+08:00", "2026-11-08T09:00:00+08:00",
    )
    original_snapshot = conn.execute(
        "SELECT content_hash,payload FROM report_snapshot"
        " WHERE period='2026-10' AND report_kind='monthly'"
        " AND version='sealed_original'"
    ).fetchone()
    original_payload = json.loads(original_snapshot["payload"])
    original = _unclassified(
        conn, course_registry, "tx-vertical-annual-backfill", amount=12000)
    _close_month(
        conn, course_registry, "2026-12",
        "2027-01-01T09:00:00+08:00", "2027-01-08T09:00:00+08:00",
    )
    _annual().begin_annual_close(
        conn, course_registry, year="2026",
        as_of_at="2027-01-10T09:00:00+08:00",
    )
    _annual().finalize_annual_close(
        conn, course_registry, year="2026",
        as_of_at="2027-01-10T10:00:00+08:00",
    )

    december = _reports().build_monthly_report(
        conn, course_registry, period="2026-12", version="latest_analysis")
    annual = _reports().build_annual_report(
        conn, course_registry, year="2026", version="latest_analysis")
    sealed = conn.execute(
        "SELECT content_hash,payload FROM report_snapshot"
        " WHERE period='2026-10' AND report_kind='monthly'"
        " AND version='sealed_original'"
    ).fetchone()
    entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?"
        " AND entry_type='annual_settlement_adjustment' AND adjustment_version=0",
        (original["event_id"],),
    ).fetchone()

    assert october["status"] == "sealed"
    assert original_payload["totals"]["original_expense_minor"] == 0
    assert entry["accounting_period"] == "2026-12"
    assert entry["origin_period"] == "2026-10"
    assert december["totals"]["original_expense_minor"] == 12000
    assert december["totals"]["net_expense_minor"] == 12000
    assert december["reconciliation"]["occurred_minor"] == 0
    assert december["reconciliation"]["posted_minor"] == 12000
    assert december["reconciliation"]["backfilled_minor"] == 12000
    assert annual["totals"]["original_expense_minor"] == 12000
    assert annual["totals"]["net_expense_minor"] == 12000
    assert annual["reconciliation"]["backfilled_minor"] == 12000
    assert sealed["content_hash"] == original_snapshot["content_hash"]
    assert sealed["payload"] == original_snapshot["payload"]
    assert _reports().build_monthly_report(
        conn, course_registry, period="2026-10", version="sealed_original"
    )["totals"]["original_expense_minor"] == 0


def test_state_005_weekly_pack_keeps_month_deadline_and_single_section(
        conn, course_registry):
    from bookkeeper.services.periods import begin_monthly_close, finalize_monthly_close
    event = _unclassified(conn, course_registry, "tx-state-005-vertical")
    issue = conn.execute(
        "SELECT * FROM issue WHERE scope=? AND issue_type='classification'",
        (f"event:{event['event_id']}",),
    ).fetchone()
    begin_monthly_close(
        conn, course_registry, period="2026-10",
        as_of_at="2026-11-01T09:00:00+08:00",
    )
    attempts_before = conn.execute(
        "SELECT attempt_count FROM issue WHERE issue_id=?", (issue["issue_id"],),
    ).fetchone()[0]
    run_batch(conn, "weekly-state-005-vertical", course_registry,
              target_period="2026-11")
    pack = build_interaction_pack(
        conn, batch_key="weekly-state-005-vertical", registry=course_registry)
    memberships = [
        section for section in SECTIONS
        if any(item["issue_id"] == issue["issue_id"]
               for item in pack["sections"][section])
    ]
    current = conn.execute(
        "SELECT deadline,attempt_count FROM issue WHERE issue_id=?",
        (issue["issue_id"],),
    ).fetchone()
    assert memberships == [SECTION_LAST_MONTH]
    assert current["deadline"] == "2026-11-08T09:00:00+08:00"
    assert current["attempt_count"] == attempts_before + 1

    final = finalize_monthly_close(
        conn, course_registry, period="2026-10",
        as_of_at="2026-11-08T09:00:00+08:00",
    )
    disposed = conn.execute(
        "SELECT status,attempt_count,deadline,fallback_record FROM issue"
        " WHERE issue_id=?", (issue["issue_id"],),
    ).fetchone()
    assert final["status"] == "sealed"
    assert disposed["status"] == "deferred"
    assert disposed["attempt_count"] == attempts_before + 1
    assert disposed["deadline"] == "2026-11-08T09:00:00+08:00"
    assert json.loads(disposed["fallback_record"])["reason"] == \
        "monthly_grace_expired"
