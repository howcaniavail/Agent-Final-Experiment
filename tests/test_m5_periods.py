"""M5B 月结、例外封存、并发与恢复失败探针（§8 M5B）。"""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest
from test_m5_refunds import _refund
from test_m5_reports import _monthly, _pay, _unclassified

from bookkeeper.config import Profile
from bookkeeper.domain.enums import EventStatus
from bookkeeper.services.posting import PostingConflictError
from bookkeeper.services.refunds import allocate_refund
from bookkeeper.services.rules import load_registry
from bookkeeper.storage import connect, migrate

START = "2026-11-01T09:00:00+08:00"
DEADLINE = "2026-11-08T09:00:00+08:00"


def _periods():
    return importlib.import_module("bookkeeper.services.periods")


def _begin(conn, registry, period="2026-10", as_of_at=START):
    return _periods().begin_monthly_close(
        conn, registry, period=period, as_of_at=as_of_at)


def _finalize(conn, registry, period="2026-10", as_of_at=DEADLINE):
    return _periods().finalize_monthly_close(
        conn, registry, period=period, as_of_at=as_of_at)


def _checkpoint(conn, period="2026-10"):
    row = conn.execute(
        "SELECT exception_summary FROM period_ledger WHERE period=?",
        (period,),
    ).fetchone()
    return json.loads(row["exception_summary"])["close_checkpoint"]


def _status(conn, period="2026-10"):
    return conn.execute(
        "SELECT status FROM period_ledger WHERE period=?", (period,),
    ).fetchone()["status"]


def _counts(conn):
    return {
        table: conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
        for table in ("report_snapshot", "audit_record", "issue",
                      "ledger_entry", "economic_event", "batch")
    }


def test_begin_freezes_empty_set_and_exact_seven_day_boundary(
        conn, course_registry):
    begun = _begin(conn, course_registry)
    checkpoint = _checkpoint(conn)
    assert begun["status"] == "closing"
    assert checkpoint["close_started_at"] == START
    assert checkpoint["deadline"] == DEADLINE
    assert checkpoint["final_issue_ids"] == []
    assert checkpoint["fallback_due_issue_ids"] == []
    assert checkpoint["pack_hash"]
    before = _counts(conn)

    replay = _begin(conn, course_registry, as_of_at="2026-11-03T09:00:00+08:00")
    assert replay["replayed"] is True
    assert _checkpoint(conn) == checkpoint
    assert _counts(conn) == before

    early = _finalize(conn, course_registry,
                      as_of_at="2026-11-08T08:59:59+08:00")
    assert early["status"] == "closing"
    assert early["preview"]["version"] == "preview"
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 0

    final = _finalize(conn, course_registry, as_of_at=DEADLINE)
    assert final["status"] == "sealed"
    assert final["snapshot"]["revision"] == 1
    assert _status(conn) == "sealed"
    assert _checkpoint(conn)["closed_at"] == DEADLINE
    assert _checkpoint(conn)["fallback_due_issue_ids"] == []


def test_due_active_issue_uses_monthly_fallback_without_extra_attempts(
        conn, course_registry):
    event = _unclassified(conn, course_registry, "tx-close-fallback")
    issue = conn.execute(
        "SELECT * FROM issue WHERE scope=? AND issue_type='classification'",
        (f"event:{event['event_id']}",),
    ).fetchone()
    _begin(conn, course_registry)
    attempts = conn.execute(
        "SELECT attempt_count FROM issue WHERE issue_id=?",
        (issue["issue_id"],),
    ).fetchone()["attempt_count"]

    final = _finalize(conn, course_registry)

    disposed = conn.execute(
        "SELECT i.status,i.attempt_count,i.fallback_record,e.status,"
        " e.classification_status,e.category_id FROM issue i"
        " JOIN economic_event e ON e.event_id=? WHERE i.issue_id=?",
        (event["event_id"], issue["issue_id"]),
    ).fetchone()
    record = json.loads(disposed["fallback_record"])
    assert disposed["status"] == "deferred"
    assert disposed["attempt_count"] == attempts
    assert disposed["classification_status"] == "provisional"
    assert disposed["category_id"] == "SYS-UNCLASSIFIED-EXPENSE"
    assert disposed[3] == EventStatus.POSTED.value
    assert record["reason"] == "monthly_grace_expired"
    assert final["status"] == "sealed"  # provisional posted 不自动构成例外
    assert _checkpoint(conn)["fallback_due_issue_ids"] == [issue["issue_id"]]


def test_closing_late_events_are_checked_without_delay_or_second_pack(
        conn, course_registry):
    _begin(conn, course_registry)
    original_checkpoint = _checkpoint(conn)
    determined = _pay(conn, course_registry, "tx-close-late-posted", amount=8000)
    unresolved = _unclassified(conn, course_registry, "tx-close-late-blocked")

    replay = _begin(conn, course_registry, as_of_at="2026-11-05T09:00:00+08:00")
    assert replay["checkpoint"] == original_checkpoint
    final = _finalize(conn, course_registry)

    statuses = {
        row["event_id"]: row["status"]
        for row in conn.execute(
            "SELECT event_id,status FROM economic_event WHERE event_id IN (?,?)",
            (determined["event_id"], unresolved["event_id"]),
        )
    }
    assert statuses[determined["event_id"]] == "posted"
    assert statuses[unresolved["event_id"]] == "deferred_unposted"
    assert final["status"] == "sealed_with_exceptions"
    assert unresolved["event_id"] in final["exception_summary"]["deferred_unposted_event_ids"]
    assert _checkpoint(conn)["deadline"] == DEADLINE
    assert _checkpoint(conn)["final_issue_ids"] == []
    assert _checkpoint(conn)["fallback_due_issue_ids"] == []
    assert _checkpoint(conn)["pack_hash"] == original_checkpoint["pack_hash"]


def test_refund_excess_is_deferred_as_refund_exception_not_classification(
        conn, course_registry):
    _pay(conn, course_registry, "tx-close-excess", amount=10000)
    refund = _refund(conn, course_registry, record_id="refund-close-excess",
                     order_no="order-tx-close-excess", amount=12000)
    allocate_refund(conn, course_registry, refund["event_id"])
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='refund_excess'").fetchone()
    _begin(conn, course_registry)

    final = _finalize(conn, course_registry)

    disposed = conn.execute(
        "SELECT status,fallback_record FROM issue WHERE issue_id=?",
        (issue["issue_id"],),
    ).fetchone()
    record = json.loads(disposed["fallback_record"])
    assert disposed["status"] == "deferred"
    assert record["action"] == "monthly_refund_excess_retained"
    assert record["reason"] == "monthly_grace_expired"
    assert final["status"] == "sealed_with_exceptions"
    assert issue["issue_id"] in final["exception_summary"]["refund_exception_issue_ids"]
    assert _monthly(conn, course_registry)["totals"]["net_expense_minor"] == 0
    assert conn.execute(
        "SELECT category_id FROM economic_event WHERE event_type='consumption'"
    ).fetchone()["category_id"] == "CO-FOOD"


def test_unlinked_refund_conservation_and_exception_seal(conn, course_registry):
    refund = _refund(conn, course_registry, record_id="refund-close-unlinked",
                     order_no="order-close-unlinked", amount=5000)
    allocate_refund(conn, course_registry, refund["event_id"])
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='refund_unlinked'").fetchone()
    _begin(conn, course_registry)

    final = _finalize(conn, course_registry)

    assert final["status"] == "sealed_with_exceptions"
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (refund["event_id"],),
    ).fetchone()["status"] == "deferred_unposted"
    assert conn.execute(
        "SELECT status FROM issue WHERE issue_id=?", (issue["issue_id"],),
    ).fetchone()["status"] == "deferred"
    assert issue["issue_id"] in final["exception_summary"]["refund_exception_issue_ids"]
    allocation = conn.execute("SELECT * FROM refund_allocation").fetchone()
    note = json.loads(allocation["note"])
    assert allocation["allocated_amount_minor"] == 0
    assert allocation["ledger_entry_id"] is None
    assert note["unallocated_amount_minor"] == 5000


def test_open_coverage_gap_causes_exception_and_known_amount_claim(
        conn, course_registry):
    conn.execute(
        "INSERT INTO source_coverage_contract (declaration_id,source_id,"
        " account_id,profile,version,coverage_start,coverage_end,source_type,"
        " account_owner,payment_methods_covered,coverage_status,known_limitations,"
        " confirmed_at,superseded_at) VALUES ('decl-close','alipay','acc-1',"
        " 'course',1,'2026-10-01',NULL,'payment','self','[]','partial','[]',?,NULL)",
        (START,),
    )
    conn.execute(
        "INSERT INTO coverage_gap (gap_id,gap_key,source_id,account_id,"
        " range_start,range_end,reason,status,supplement_history,created_at)"
        " VALUES ('gap-close','gap-close','alipay','acc-1','2026-10-03',"
        " '2026-10-04','missing','open','[]',?)", (START,),
    )
    _begin(conn, course_registry)

    final = _finalize(conn, course_registry)

    assert final["status"] == "sealed_with_exceptions"
    assert final["report"]["coverage"]["status"] == "partial"
    assert final["report"]["amount_scope"] == "known_amounts_only"
    assert final["exception_summary"]["open_coverage_gap_ids"] == ["gap-close"]


def test_refund_conservation_failure_blocks_sealing(conn, course_registry):
    _pay(conn, course_registry, "tx-close-conservation", amount=10000)
    refund = _refund(conn, course_registry, record_id="refund-close-conservation",
                     order_no="order-tx-close-conservation", amount=5000)
    allocate_refund(conn, course_registry, refund["event_id"])
    _begin(conn, course_registry)
    allocation = conn.execute("SELECT * FROM refund_allocation").fetchone()
    note = json.loads(allocation["note"])
    note["excess_amount_minor"] = 1000
    conn.execute("UPDATE refund_allocation SET note=? WHERE allocation_id=?",
                 (json.dumps(note), allocation["allocation_id"]))

    with pytest.raises(PostingConflictError):
        _finalize(conn, course_registry)

    assert _status(conn) == "closing"
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 0


def test_unknown_issue_type_blocks_sealing(conn, course_registry):
    event = _unclassified(conn, course_registry, "tx-close-unknown-issue")
    conn.execute(
        "UPDATE issue SET issue_type='mystery_close_issue' WHERE scope=?",
        (f"event:{event['event_id']}",),
    )
    _begin(conn, course_registry)

    with pytest.raises(ValueError, match="未知问题类型"):
        _finalize(conn, course_registry)
    assert _status(conn) == "closing"
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 0


def test_crash_before_final_commit_reuses_checkpoint_and_recovers(
        conn, course_registry, monkeypatch):
    event = _unclassified(conn, course_registry, "tx-close-crash")
    _begin(conn, course_registry)
    checkpoint = _checkpoint(conn)
    module = _periods()
    original_save = module.save_report_snapshot

    def injected_crash(*args, **kwargs):
        original_save(*args, **kwargs)
        raise RuntimeError("injected monthly close crash")

    monkeypatch.setattr(module, "save_report_snapshot", injected_crash)
    with pytest.raises(RuntimeError, match="injected monthly close crash"):
        _finalize(conn, course_registry)
    assert _status(conn) == "closing"
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 0
    entries = conn.execute("SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"]
    assert entries == 1  # 冻结集合兜底已独立提交，恢复不重复入账

    monkeypatch.setattr(module, "save_report_snapshot", original_save)
    recovered = _finalize(conn, course_registry)
    assert recovered["status"] == "sealed"
    assert _checkpoint(conn)["fallback_due_issue_ids"] == \
        checkpoint["fallback_due_issue_ids"]
    assert _checkpoint(conn)["deadline"] == checkpoint["deadline"]
    before = _counts(conn)
    replay = _finalize(conn, course_registry,
                       as_of_at="2026-11-20T09:00:00+08:00")
    assert replay["replayed"] is True
    assert _counts(conn) == before
    assert conn.execute(
        "SELECT category_id FROM economic_event WHERE event_id=?",
        (event["event_id"],),
    ).fetchone()["category_id"] == "SYS-UNCLASSIFIED-EXPENSE"


def test_concurrent_finalize_creates_exactly_one_sealed_snapshot(
        tmp_path, course_registry):
    db = tmp_path / "concurrent-close.db"
    setup = connect(db)
    migrate(setup)
    _begin(setup, course_registry)
    setup.close()
    barrier = threading.Barrier(3)
    results, errors = [], []

    def worker():
        conn = connect(db)
        try:
            barrier.wait()
            results.append(_finalize(conn, course_registry))
        except Exception as exc:  # pragma: no cover - 断言输出实际异常
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=20)

    assert not errors
    assert len(results) == 2
    assert {result["status"] for result in results} == {"sealed"}
    assert len({result["snapshot"]["snapshot_id"] for result in results}) == 1
    conn = connect(db)
    assert conn.execute(
        "SELECT COUNT(*) c FROM report_snapshot WHERE version='sealed_original'"
    ).fetchone()["c"] == 1
    assert _status(conn) == "sealed"
    conn.close()


def test_periods_close_month_cli(tmp_path):
    db = tmp_path / "period-cli.db"
    conn = connect(db)
    migrate(conn)
    conn.close()
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root / "src"))
    base = [sys.executable, "-m", "bookkeeper.cli.main", "periods",
            "close-month", "2026-10", "--as-of", START, "--db", str(db)]
    begun = subprocess.run(base, cwd=root, env=env, capture_output=True,
                           text=True, check=True)
    assert json.loads(begun.stdout)["status"] == "closing"
    final = subprocess.run(
        base[:-4] + ["--as-of", DEADLINE, "--finalize", "--db", str(db)],
        cwd=root, env=env, capture_output=True, text=True, check=True)
    assert json.loads(final.stdout)["status"] == "sealed"
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 1
    conn.close()


# M5B 独立审查永久回归探针：posted v0／审计与跨期累计守恒。
def test_posted_consumption_missing_expense_v0_blocks_sealing(
        conn, course_registry):
    event = _pay(conn, course_registry, "tx-review-missing-v0", amount=10000)
    _begin(conn, course_registry)
    conn.execute(
        "DELETE FROM ledger_entry WHERE event_id=? AND entry_type='expense'"
        " AND adjustment_version=0", (event["event_id"],))

    with pytest.raises(PostingConflictError):
        _finalize(conn, course_registry)

    assert _status(conn) == "closing"
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 0


def test_posted_consumption_missing_event_audit_blocks_sealing(
        conn, course_registry):
    event = _pay(conn, course_registry, "tx-review-missing-audit", amount=10000)
    _begin(conn, course_registry)
    conn.execute("DELETE FROM audit_record WHERE event_id=?", (event["event_id"],))

    with pytest.raises(PostingConflictError):
        _finalize(conn, course_registry)

    assert _status(conn) == "closing"
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 0


def test_refund_month_close_checks_all_original_allocations_across_periods(
        conn, course_registry):
    original = _pay(
        conn, course_registry, "tx-review-cross-total", amount=10000,
        paid_at="2026-09-20T10:00:00+08:00")
    october = _refund(
        conn, course_registry, record_id="refund-review-cross-oct",
        order_no="order-tx-review-cross-total", amount=6000,
        refunded_at="2026-10-03T10:00:00+08:00")
    november = _refund(
        conn, course_registry, record_id="refund-review-cross-nov",
        order_no="order-tx-review-cross-total", amount=6000,
        refunded_at="2026-11-03T10:00:00+08:00")
    allocate_refund(conn, course_registry, october["event_id"])
    allocate_refund(conn, course_registry, november["event_id"])
    _begin(conn, course_registry, period="2026-10")
    # 第二笔初次只分配 4000；模拟全库累计分配被破坏为 12000。
    conn.execute(
        "UPDATE refund_allocation SET allocated_amount_minor=6000"
        " WHERE refund_event_id=?", (november["event_id"],))
    assert conn.execute(
        "SELECT SUM(allocated_amount_minor) AS amount FROM refund_allocation"
        " WHERE original_event_id=?", (original["event_id"],),
    ).fetchone()["amount"] == 12000

    with pytest.raises(PostingConflictError):
        _finalize(conn, course_registry, period="2026-10")

    assert _status(conn, period="2026-10") == "closing"
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 0
