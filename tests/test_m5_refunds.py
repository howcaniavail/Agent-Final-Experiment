"""M5A 退款内核失败探针：REFUND-001—006 及并发、恢复与展示边界。"""
from __future__ import annotations

import importlib
import json
import sqlite3
import subprocess
import sys
import threading

import pytest
from conftest import inject

from bookkeeper.config import Profile
from bookkeeper.services.batch import run_batch
from bookkeeper.services.posting import PostingConflictError
from bookkeeper.services.reconcile import process_observations
from bookkeeper.services.rules import load_registry
from bookkeeper.storage import connect, migrate


def _refunds():
    return importlib.import_module("bookkeeper.services.refunds")


def _payment(conn, registry, *, record_id="tx-original", account="acc-1",
             platform="alipay", order_no="order-1", amount=20000,
             paid_at="2026-10-10T10:00:00+08:00", batch="m5-original",
             merchant="沃尔玛", product="超市采买"):
    inject(
        conn, record_type="payment", record_id=record_id, account=account,
        platform=platform,
        normalized={
            "merchant": merchant, "product": product,
            "merchant_order_no": order_no, "paid_at": paid_at,
            "paid_amount_minor": amount,
            "consumption_kind": "ordinary_consumption",
        },
    )
    run_batch(conn, batch, registry, target_period=paid_at[:7])
    return conn.execute(
        "SELECT e.* FROM economic_event e"
        " JOIN event_observation eo ON eo.event_id=e.event_id"
        " JOIN observation o ON o.observation_id=eo.observation_id"
        " WHERE o.platform_record_id=?", (record_id,),
    ).fetchone()


def _refund(conn, registry, *, record_id="refund-1", account="acc-1",
            platform="alipay", order_no="order-1", amount=20000,
            refunded_at="2026-10-20T10:00:00+08:00", batch=None,
            refund_type=None, normalized_extra=None):
    normalized = {
        "merchant_order_no": order_no,
        "refunded_at": refunded_at,
        "refund_amount_minor": amount,
    }
    if refund_type is not None:
        normalized["refund_type"] = refund_type
    if normalized_extra:
        normalized.update(normalized_extra)
    inject(
        conn, record_type="refund", record_id=record_id, account=account,
        platform=platform, normalized=normalized,
    )
    if batch:
        run_batch(conn, batch, registry, target_period=refunded_at[:7])
    else:
        process_observations(conn)
    return conn.execute(
        "SELECT e.* FROM economic_event e"
        " JOIN event_observation eo ON eo.event_id=e.event_id"
        " JOIN observation o ON o.observation_id=eo.observation_id"
        " WHERE o.platform_record_id=?", (record_id,),
    ).fetchone()


def _entry_snapshot(conn, entry_id):
    return tuple(conn.execute(
        "SELECT * FROM ledger_entry WHERE entry_id=?", (entry_id,)
    ).fetchone())


def _issue(conn, event_id, issue_type):
    return conn.execute(
        "SELECT * FROM issue WHERE scope=? AND issue_type=?",
        (f"event:{event_id}", issue_type),
    ).fetchone()


def test_refund_001_same_period_full_refund_net_zero_and_original_immutable(
        conn, course_registry):
    original = _payment(conn, course_registry)
    original_entry = conn.execute(
        "SELECT entry_id FROM ledger_entry WHERE event_id=?",
        (original["event_id"],),
    ).fetchone()["entry_id"]
    before = _entry_snapshot(conn, original_entry)
    refund = _refund(conn, course_registry)

    result = _refunds().allocate_refund(
        conn, course_registry, refund["event_id"])

    assert result["allocated_amount_minor"] == 20000
    assert result["excess_amount_minor"] == 0
    allocation = conn.execute(
        "SELECT * FROM refund_allocation WHERE refund_event_id=?",
        (refund["event_id"],),
    ).fetchone()
    assert allocation["original_event_id"] == original["event_id"]
    assert allocation["adjustment_type"] == "same_period_net"
    entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE entry_id=?",
        (allocation["ledger_entry_id"],),
    ).fetchone()
    assert entry["event_id"] == refund["event_id"]
    assert entry["entry_type"] == "refund_offset"
    assert entry["adjustment_version"] == 0
    assert entry["amount_minor"] == 20000
    assert entry["origin_period"] == "2026-10"
    assert entry["category_id"] == original["category_id"]
    assert _entry_snapshot(conn, original_entry) == before
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (refund["event_id"],),
    ).fetchone()["status"] == "posted"
    projected = _refunds().project_period_net_for_test(conn, period="2026-10")
    assert projected == {
        "period": "2026-10", "gross_expense_minor": 20000,
        "refund_adjustment_minor": 20000, "net_expense_minor": 0,
    }


def test_refund_002_partial_multiple_refunds_and_replay(conn, course_registry):
    original = _payment(conn, course_registry, amount=30000)
    first = _refund(conn, course_registry, record_id="refund-50", amount=5000)
    second = _refund(conn, course_registry, record_id="refund-30", amount=3000)
    one = _refunds().allocate_refund(conn, course_registry, first["event_id"])
    two = _refunds().allocate_refund(conn, course_registry, second["event_id"])

    replay_one = _refunds().allocate_refund(
        conn, course_registry, first["event_id"])
    replay_two = _refunds().allocate_refund(
        conn, course_registry, second["event_id"])

    assert (one["entry_id"], two["entry_id"]) == (
        replay_one["entry_id"], replay_two["entry_id"])
    assert replay_one["replayed"] and replay_two["replayed"]
    amounts = [r["allocated_amount_minor"] for r in conn.execute(
        "SELECT * FROM refund_allocation ORDER BY allocated_amount_minor DESC"
    ).fetchall()]
    assert amounts == [5000, 3000]
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE entry_type='refund_offset'"
    ).fetchone()["c"] == 2
    projected = _refunds().project_period_net_for_test(conn, period="2026-10")
    assert projected["net_expense_minor"] == 22000
    assert conn.execute(
        "SELECT COUNT(*) c FROM economic_event WHERE event_type='refund'"
    ).fetchone()["c"] == 2
    assert original["status"] == "posted"


def test_refund_003_cross_period_sealed_original_and_dual_display(
        conn, course_registry, personal_registry):
    original = _payment(conn, course_registry)
    original_entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?", (original["event_id"],)
    ).fetchone()
    before = _entry_snapshot(conn, original_entry["entry_id"])
    conn.execute(
        "INSERT INTO period_ledger (period,status,coverage_status,sealed_at,"
        " report_versions,exception_summary) VALUES"
        " ('2026-10','sealed','declared_complete','2026-11-01T00:00:00+08:00',"
        " '[]',NULL)"
    )
    refund = _refund(
        conn, course_registry, amount=5000,
        refunded_at="2026-11-02T10:00:00+08:00",
    )
    result = _refunds().allocate_refund(
        conn, course_registry, refund["event_id"])
    entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE entry_id=?", (result["entry_id"],)
    ).fetchone()

    assert entry["event_id"] == original["event_id"]
    assert entry["entry_type"] == "cross_period_adjustment"
    assert entry["accounting_period"] == "2026-11"
    assert entry["origin_period"] == "2026-10"
    assert entry["adjustment_version"] == 1
    assert entry["adjustment_of"] == original_entry["entry_id"]
    assert _entry_snapshot(conn, original_entry["entry_id"]) == before
    assert _refunds().project_period_net_for_test(
        conn, period="2026-10")["net_expense_minor"] == 20000
    assert _refunds().project_period_net_for_test(
        conn, period="2026-11")["net_expense_minor"] == -5000
    course = _refunds().project_refund_display_for_test(
        conn, course_registry, refund_event_id=refund["event_id"])
    personal = _refunds().project_refund_display_for_test(
        conn, personal_registry, refund_event_id=refund["event_id"])
    assert course["display"] == "跨期退款调整视图"
    assert personal["display"] == "存钱金额区·退款栏目"
    assert personal["origin_period"] == "2026-10"


def test_refund_004_cross_year_uses_cross_period_adjustment(
        conn, course_registry):
    original = _payment(
        conn, course_registry, paid_at="2026-12-20T10:00:00+08:00")
    refund = _refund(
        conn, course_registry, amount=2000,
        refunded_at="2027-01-03T10:00:00+08:00",
    )
    result = _refunds().allocate_refund(
        conn, course_registry, refund["event_id"])
    entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE entry_id=?", (result["entry_id"],)
    ).fetchone()
    assert entry["entry_type"] == "cross_period_adjustment"
    assert entry["origin_period"] == "2026-12"
    assert entry["accounting_period"] == "2027-01"
    assert original["event_id"] == entry["event_id"]


def test_refund_006_excess_recorded_once_and_only_valid_part_posted(
        conn, course_registry):
    _payment(conn, course_registry, amount=10000)
    refund = _refund(conn, course_registry, amount=12000)
    first = _refunds().allocate_refund(
        conn, course_registry, refund["event_id"])
    replay = _refunds().allocate_refund(
        conn, course_registry, refund["event_id"])

    assert first["allocated_amount_minor"] == 10000
    assert first["excess_amount_minor"] == 2000
    assert replay["excess_amount_minor"] == 2000
    assert conn.execute(
        "SELECT amount_minor FROM ledger_entry WHERE entry_type='refund_offset'"
    ).fetchone()["amount_minor"] == 10000
    issues = conn.execute(
        "SELECT * FROM issue WHERE issue_type='refund_excess' AND scope=?",
        (f"event:{refund['event_id']}",),
    ).fetchall()
    assert len(issues) == 1
    assert json.loads(issues[0]["resolution"])["excess_amount_minor"] == 2000
    assert _issue(conn, refund["event_id"], "refund_unlinked") is None


def test_fully_excess_refund_has_zero_allocation_and_no_entry(
        conn, course_registry):
    _payment(conn, course_registry, amount=10000)
    first = _refund(conn, course_registry, record_id="refund-full", amount=10000)
    second = _refund(conn, course_registry, record_id="refund-extra", amount=2000)
    _refunds().allocate_refund(conn, course_registry, first["event_id"])
    result = _refunds().allocate_refund(
        conn, course_registry, second["event_id"])

    assert result["allocated_amount_minor"] == 0
    assert result["excess_amount_minor"] == 2000
    assert result["entry_id"] is None
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE entry_type='refund_offset'"
    ).fetchone()["c"] == 1
    assert _issue(conn, second["event_id"], "refund_excess") is not None


def test_refund_005_unlinked_then_late_original_reopens_same_issue(
        conn, course_registry):
    refund = _refund(conn, course_registry, batch="refund-first")
    blocked = _issue(conn, refund["event_id"], "refund_unlinked")
    assert blocked is not None
    unlinked = conn.execute(
        "SELECT original_event_id,allocated_amount_minor,ledger_entry_id"
        " FROM refund_allocation WHERE refund_event_id=?",
        (refund["event_id"],),
    ).fetchone()
    assert tuple(unlinked) == (None, 0, None)
    assert conn.execute("SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0

    _payment(conn, course_registry, batch="late-original")
    allocation = conn.execute(
        "SELECT * FROM refund_allocation WHERE refund_event_id=?",
        (refund["event_id"],),
    ).fetchone()
    assert allocation["allocated_amount_minor"] == 20000
    assert allocation["ledger_entry_id"] is not None
    after = _issue(conn, refund["event_id"], "refund_unlinked")
    assert after["issue_id"] == blocked["issue_id"]
    assert after["status"] == "resolved"
    assert after["version"] > blocked["version"]
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE issue_type='refund_unlinked'"
    ).fetchone()["c"] == 1


def test_original_not_posted_is_unlinked_until_normal_posting(
        conn, course_registry):
    inject(
        conn, record_type="payment", record_id="tx-not-posted",
        normalized={
            "merchant": "沃尔玛", "product": "超市采买",
            "merchant_order_no": "order-1", "paid_at": "2026-10-10T10:00:00+08:00",
            "paid_amount_minor": 20000,
            "consumption_kind": "ordinary_consumption",
        },
    )
    refund = _refund(conn, course_registry)
    result = _refunds().allocate_refund(
        conn, course_registry, refund["event_id"])
    assert result["status"] == "unlinked"
    issue = _issue(conn, refund["event_id"], "refund_unlinked")
    assert "original_not_posted" in issue["resolution"]

    run_batch(conn, "post-late-original", course_registry,
              target_period="2026-10")
    assert conn.execute(
        "SELECT allocated_amount_minor FROM refund_allocation"
        " WHERE refund_event_id=?", (refund["event_id"],),
    ).fetchone()["allocated_amount_minor"] == 20000


def test_ambiguous_order_scope_never_auto_links(conn, course_registry):
    _payment(conn, course_registry, record_id="tx-a", account="acc-a",
             order_no="shared-order", batch="original-a")
    _payment(conn, course_registry, record_id="tx-b", account="acc-b",
             order_no="shared-order", batch="original-b")
    refund = _refund(conn, course_registry, account="acc-refund",
                     order_no="shared-order")
    result = _refunds().allocate_refund(
        conn, course_registry, refund["event_id"])

    assert result["status"] == "unlinked"
    assert result["entry_id"] is None
    assert "ambiguous" in _issue(
        conn, refund["event_id"], "refund_unlinked")["resolution"]
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE entry_type='refund_offset'"
    ).fetchone()["c"] == 0


def test_missing_order_identity_does_not_use_similar_merchant_or_amount(
        conn, course_registry):
    _payment(conn, course_registry)
    refund = _refund(conn, course_registry, order_no=None,
                     normalized_extra={"merchant": "沃尔玛"})
    result = _refunds().allocate_refund(
        conn, course_registry, refund["event_id"])
    assert result["status"] == "unlinked"
    assert result["allocated_amount_minor"] == 0
    assert "missing_identity" in _issue(
        conn, refund["event_id"], "refund_unlinked")["resolution"]


@pytest.mark.parametrize("amount", [None, 0, -1])
def test_missing_or_nonpositive_refund_amount_never_silent_allocates(
        conn, course_registry, amount):
    _payment(conn, course_registry)
    refund = _refund(conn, course_registry, amount=amount)
    result = _refunds().allocate_refund(
        conn, course_registry, refund["event_id"])
    assert result["status"] == "invalid"
    assert result["entry_id"] is None
    stored = conn.execute(
        "SELECT amount_minor,amount_status FROM economic_event WHERE event_id=?",
        (refund["event_id"],),
    ).fetchone()
    if amount is None:
        assert tuple(stored) == (None, "unknown")
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE entry_type='refund_offset'"
    ).fetchone()["c"] == 0


def test_currency_mismatch_is_explicit_invalid_path(conn, course_registry):
    original = _payment(conn, course_registry)
    conn.execute("UPDATE economic_event SET currency='USD' WHERE event_id=?",
                 (original["event_id"],))
    refund = _refund(conn, course_registry)
    result = _refunds().allocate_refund(
        conn, course_registry, refund["event_id"])
    assert result["status"] == "invalid"
    assert result["entry_id"] is None
    assert "currency_mismatch" in _issue(
        conn, refund["event_id"], "refund_unlinked")["resolution"]


def test_allocation_replay_detects_ledger_intent_conflict(
        conn, course_registry):
    _payment(conn, course_registry)
    refund = _refund(conn, course_registry, amount=5000)
    result = _refunds().allocate_refund(
        conn, course_registry, refund["event_id"])
    conn.execute("UPDATE ledger_entry SET amount_minor=4999 WHERE entry_id=?",
                 (result["entry_id"],))
    with pytest.raises(PostingConflictError):
        _refunds().allocate_refund(conn, course_registry, refund["event_id"])


@pytest.mark.parametrize("failure", ["entry", "audit"])
def test_entry_and_audit_failure_roll_back_whole_allocation(
        conn, course_registry, failure):
    _payment(conn, course_registry)
    refund = _refund(conn, course_registry, amount=5000)
    if failure == "entry":
        clause = "WHEN NEW.entry_type='refund_offset'"
        table = "ledger_entry"
    else:
        clause = "WHEN NEW.action='refund_allocate' AND NEW.result='allocated'"
        table = "audit_record"
    conn.execute(
        f"CREATE TRIGGER fail_m5 BEFORE INSERT ON {table} {clause}"
        " BEGIN SELECT RAISE(ABORT, 'injected m5 failure'); END;"
    )
    with pytest.raises(sqlite3.IntegrityError):
        _refunds().allocate_refund(conn, course_registry, refund["event_id"])
    assert conn.execute(
        "SELECT COUNT(*) c FROM refund_allocation").fetchone()["c"] == 0
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE entry_type='refund_offset'"
    ).fetchone()["c"] == 0
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (refund["event_id"],),
    ).fetchone()["status"] == "evaluating"
    conn.execute("DROP TRIGGER fail_m5")
    recovered = _refunds().allocate_refund(
        conn, course_registry, refund["event_id"])
    assert recovered["allocated_amount_minor"] == 5000


def test_concurrent_refunds_serialize_remaining_amount_and_versions(tmp_path):
    db = tmp_path / "concurrent-refunds.db"
    setup = connect(db)
    migrate(setup)
    registry = load_registry(Profile.COURSE)
    _payment(setup, registry, amount=1000, paid_at="2026-10-10T10:00:00+08:00")
    first = _refund(setup, registry, record_id="refund-a", amount=800,
                    refunded_at="2026-11-01T10:00:00+08:00")
    second = _refund(setup, registry, record_id="refund-b", amount=800,
                     refunded_at="2026-11-02T10:00:00+08:00")
    ids = [first["event_id"], second["event_id"]]
    setup.close()
    barrier = threading.Barrier(3)
    errors = []

    def worker(event_id):
        conn = connect(db)
        try:
            barrier.wait()
            _refunds().allocate_refund(conn, registry, event_id)
        except Exception as exc:  # pragma: no cover - 断言汇总真实并发异常
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(event_id,))
               for event_id in ids]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=15)
    assert not errors
    assert all(not thread.is_alive() for thread in threads)

    conn = connect(db)
    allocations = conn.execute(
        "SELECT allocated_amount_minor,excess_amount_minor FROM ("
        " SELECT allocated_amount_minor,"
        "  CAST(json_extract(note,'$.excess_amount_minor') AS INTEGER)"
        "  AS excess_amount_minor FROM refund_allocation)"
        " ORDER BY allocated_amount_minor"
    ).fetchall()
    assert [tuple(r) for r in allocations] == [(200, 600), (800, 0)]
    entries = conn.execute(
        "SELECT adjustment_version FROM ledger_entry"
        " WHERE entry_type='cross_period_adjustment'"
        " ORDER BY adjustment_version"
    ).fetchall()
    assert [r["adjustment_version"] for r in entries] == [1, 2]
    assert sum(r["allocated_amount_minor"] for r in conn.execute(
        "SELECT allocated_amount_minor FROM refund_allocation")) == 1000
    conn.close()


def test_same_refund_concurrent_replay_has_one_allocation_and_entry(tmp_path):
    db = tmp_path / "same-refund.db"
    setup = connect(db)
    migrate(setup)
    registry = load_registry(Profile.COURSE)
    _payment(setup, registry)
    refund = _refund(setup, registry, amount=5000)
    setup.close()
    barrier = threading.Barrier(3)
    results, errors = [], []

    def worker():
        conn = connect(db)
        try:
            barrier.wait()
            results.append(_refunds().allocate_refund(
                conn, registry, refund["event_id"]))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=15)
    assert not errors
    assert len({r["entry_id"] for r in results}) == 1
    conn = connect(db)
    assert conn.execute(
        "SELECT COUNT(*) c FROM refund_allocation").fetchone()["c"] == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry WHERE entry_type='refund_offset'"
    ).fetchone()["c"] == 1
    conn.close()


def test_batch_allocates_after_original_posting_and_cli_is_local(
        conn, course_registry):
    _payment(conn, course_registry)
    refund = _refund(conn, course_registry, amount=5000)
    summary = run_batch(conn, "refund-batch", course_registry,
                        target_period="2026-10")
    assert summary["refunds"]["l4"] is None
    assert summary["refunds"]["allocated"] == [refund["event_id"]]
    assert conn.execute(
        "SELECT allocated_amount_minor FROM refund_allocation"
        " WHERE refund_event_id=?", (refund["event_id"],),
    ).fetchone()["allocated_amount_minor"] == 5000

    # 独立进程验证真实 CLI，避免旧测试的进程内 typer 替身造成顺序污染。
    help_result = subprocess.run(
        [sys.executable, "-m", "bookkeeper.cli.main", "refunds", "--help"],
        check=False, capture_output=True, text=True, timeout=15,
    )
    assert help_result.returncode == 0, help_result.stderr
    assert "allocate" in help_result.stdout


def test_insurance_claim_display_preserves_medical_original(
        conn, personal_registry, course_registry):
    original = _payment(
        conn, personal_registry, merchant="医院", product="医疗", amount=8000)
    refund = _refund(
        conn, personal_registry, amount=3000,
        refunded_at="2026-11-05T10:00:00+08:00",
        refund_type="insurance_claim",
    )
    _refunds().allocate_refund(conn, personal_registry, refund["event_id"])
    personal = _refunds().project_refund_display_for_test(
        conn, personal_registry, refund_event_id=refund["event_id"])
    course = _refunds().project_refund_display_for_test(
        conn, course_registry, refund_event_id=refund["event_id"])
    assert personal["display"] == "存钱金额区·退款栏目"
    assert personal["refund_type"] == "insurance_claim"
    assert personal["original_medical_expense_minor"] == 8000
    assert personal["original_event_id"] == original["event_id"]
    assert course["display"] == "跨期退款调整视图"
