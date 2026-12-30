"""M5B 周报、月报与快照失败探针（§8 M5B）。"""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from conftest import inject
from test_m5_refunds import _payment, _refund

from bookkeeper.services.adjustments import append_reclass_adjustment
from bookkeeper.services.batch import run_batch
from bookkeeper.services.interaction import apply_fallbacks
from bookkeeper.services.posting import PostingConflictError, write_entry
from bookkeeper.services.refunds import allocate_refund


def _reports():
    return importlib.import_module("bookkeeper.services.reports")


def _pay(conn, registry, record_id, **kwargs):
    return _payment(
        conn, registry, record_id=record_id,
        order_no=f"order-{record_id}", batch=f"batch-{record_id}", **kwargs,
    )


def _unclassified(conn, registry, record_id, *,
                  paid_at="2026-10-10T10:00:00+08:00", amount=5000):
    inject(
        conn, record_type="payment", record_id=record_id,
        normalized={
            "merchant_order_no": f"order-{record_id}", "paid_at": paid_at,
            "paid_amount_minor": amount,
            "consumption_kind": "ordinary_consumption",
        },
    )
    run_batch(conn, f"batch-{record_id}", registry,
              target_period=paid_at[:7])
    return conn.execute(
        "SELECT e.* FROM economic_event e JOIN event_observation eo"
        " ON eo.event_id=e.event_id JOIN observation o"
        " ON o.observation_id=eo.observation_id WHERE o.platform_record_id=?",
        (record_id,),
    ).fetchone()


def _monthly(conn, registry, period="2026-10", version="preview"):
    return _reports().build_monthly_report(
        conn, registry, period=period, version=version)


def _save(conn, registry, payload, *, version="latest_analysis", revision=None):
    return _reports().save_report_snapshot(
        conn, registry, period=payload["period"],
        report_kind=payload["report_kind"], version=version,
        payload=payload, revision=revision,
    )


def test_weekly_top_three_stable_sort(conn, course_registry):
    for record_id, product in (
        ("tx-week-shop", "衣物"),
        ("tx-week-house", "水费"),
        ("tx-week-food", "超市采买"),
        ("tx-week-daily", "咖啡"),
    ):
        _pay(conn, course_registry, record_id, product=product, amount=5000)

    report = _reports().build_weekly_report(
        conn, course_registry, week_start="2026-10-05T00:00:00+08:00",
        week_end="2026-10-12T00:00:00+08:00",
    )

    assert [row["category_id"] for row in report["categories"]] == [
        "CO-DAILY", "CO-FOOD", "CO-HOUSING",
    ]
    assert all(row["amount_minor"] == 5000 for row in report["categories"])
    assert report["totals"]["week_net_expense_minor"] == 20000
    assert report["totals"]["month_to_date_expense_minor"] == 20000
    assert report["totals"]["month_to_date_income_minor"] == 0
    assert report["reconciliation"]["integer_minor"] is True


def test_weekly_personal_reserve_provisional_is_explicitly_disclosed(
        conn, personal_registry):
    event = _unclassified(conn, personal_registry, "tx-week-reserve",
                          paid_at="2026-10-06T10:00:00+08:00")
    issue_id = conn.execute(
        "SELECT issue_id FROM issue WHERE scope=? AND issue_type='classification'",
        (f"event:{event['event_id']}",),
    ).fetchone()["issue_id"]
    apply_fallbacks(conn, personal_registry, write_entry,
                    due_issue_ids=[issue_id])

    report = _reports().build_weekly_report(
        conn, personal_registry, week_start="2026-10-05T00:00:00+08:00",
        week_end="2026-10-12T00:00:00+08:00")

    row = report["categories"][0]
    assert row["category_id"] == "PE-RESERVE"
    assert row["provisional"] is True
    assert "备用金暂记" in row["disclosure"]
    assert report["reserve_disclosures"] == [{
        "event_id": event["event_id"], "category_id": "PE-RESERVE",
        "classification_status": "provisional",
    }]


def test_weekly_month_to_date_and_largest_single_item(conn, course_registry):
    _pay(conn, course_registry, "tx-mtd-early", amount=10000,
         paid_at="2026-10-01T10:00:00+08:00")
    _pay(conn, course_registry, "tx-mtd-small", amount=2000,
         paid_at="2026-10-06T10:00:00+08:00", merchant="小额商户")
    _pay(conn, course_registry, "tx-mtd-large", amount=6000,
         paid_at="2026-10-07T10:00:00+08:00", merchant="大额商户")
    _pay(conn, course_registry, "tx-mtd-after", amount=7000,
         paid_at="2026-10-20T10:00:00+08:00")

    report = _reports().build_weekly_report(
        conn, course_registry, week_start="2026-10-05T00:00:00+08:00",
        week_end="2026-10-12T00:00:00+08:00",
    )

    assert report["totals"]["week_original_expense_minor"] == 8000
    assert report["totals"]["month_to_date_expense_minor"] == 18000
    largest = report["categories"][0]["largest_expense"]
    assert largest["amount_minor"] == 6000
    assert "大额商户" in largest["name"]
    assert report["week_start"] == "2026-10-05T00:00:00+08:00"
    assert report["week_end"] == "2026-10-12T00:00:00+08:00"


def test_monthly_same_period_refund_is_deducted_exactly_once(
        conn, course_registry):
    _pay(conn, course_registry, "tx-report-same", amount=20000)
    refund = _refund(conn, course_registry, record_id="refund-report-same",
                     order_no="order-tx-report-same", amount=5000)
    allocate_refund(conn, course_registry, refund["event_id"])

    report = _monthly(conn, course_registry)

    assert report["totals"] == {
        "original_expense_minor": 20000,
        "same_period_refund_minor": 5000,
        "cross_period_adjustment_minor": 0,
        "net_expense_minor": 15000,
    }
    assert report["categories"] == [{
        "category_id": "CO-FOOD", "category_name": "伙食费",
        "amount_minor": 15000, "direction": "expense",
        "classification_status": "confirmed", "provisional": False,
    }]
    assert report["reconciliation"]["adjustment_minor"] == -5000


def test_monthly_cross_period_refund_not_double_deducted_and_origin_shown(
        conn, course_registry):
    original = _pay(conn, course_registry, "tx-report-cross", amount=20000,
                    paid_at="2026-09-20T10:00:00+08:00")
    refund = _refund(
        conn, course_registry, record_id="refund-report-cross",
        order_no="order-tx-report-cross", amount=5000,
        refunded_at="2026-10-03T10:00:00+08:00",
    )
    allocate_refund(conn, course_registry, refund["event_id"])

    september = _monthly(conn, course_registry, period="2026-09")
    october = _monthly(conn, course_registry, period="2026-10")

    assert september["totals"]["net_expense_minor"] == 20000
    assert october["totals"] == {
        "original_expense_minor": 0,
        "same_period_refund_minor": 0,
        "cross_period_adjustment_minor": 5000,
        "net_expense_minor": -5000,
    }
    assert october["cross_period_adjustments"] == [{
        "refund_event_id": refund["event_id"],
        "original_event_id": original["event_id"],
        "category_id": "CO-FOOD", "amount_minor": 5000,
        "accounting_period": "2026-10", "origin_period": "2026-09",
    }]
    assert october["categories"][0]["amount_minor"] == -5000


def test_sealed_original_immutable_while_latest_uses_reclass_chain(
        conn, course_registry):
    event = _pay(conn, course_registry, "tx-report-reclass", amount=10000)
    original = _monthly(conn, course_registry)
    sealed = _save(conn, course_registry, original, version="sealed_original")

    append_reclass_adjustment(
        conn, course_registry, event_id=event["event_id"],
        new_category_id="CO-DAILY", source_issue_id="iss-report-reclass",
        source_issue_version=1,
    )
    sealed_read = _monthly(conn, course_registry, version="sealed_original")
    latest = _monthly(conn, course_registry, version="latest_analysis")

    assert sealed["revision"] == 1
    assert sealed_read["categories"][0]["category_id"] == "CO-FOOD"
    assert latest["categories"][0]["category_id"] == "CO-DAILY"
    assert latest["totals"]["net_expense_minor"] == 10000
    assert sealed_read["totals"] == original["totals"]
    assert sealed_read["snapshot_source"] == "stored"


def test_preview_and_default_latest_are_zero_side_effect(conn, course_registry):
    _pay(conn, course_registry, "tx-report-preview", amount=10000)
    tables = ("report_snapshot", "audit_record", "issue", "ledger_entry",
              "economic_event", "batch", "period_ledger")
    before = {table: conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
              for table in tables}

    _reports().build_weekly_report(
        conn, course_registry, week_start="2026-10-05T00:00:00+08:00",
        week_end="2026-10-12T00:00:00+08:00")
    preview = _monthly(conn, course_registry, version="preview")
    latest = _monthly(conn, course_registry, version="latest_analysis")
    after = {table: conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
             for table in tables}

    assert after == before
    assert preview["snapshot_source"] == "derived"
    assert latest["snapshot_source"] == "derived"
    assert latest["revision"] is None


def test_latest_explicit_save_reuses_same_content_and_appends_revision(
        conn, course_registry):
    _pay(conn, course_registry, "tx-report-revision", amount=10000)
    first_payload = _monthly(conn, course_registry, version="latest_analysis")
    first = _save(conn, course_registry, first_payload)
    replay = _save(conn, course_registry, first_payload)
    assert first["revision"] == replay["revision"] == 1
    assert replay["reused"] is True

    _pay(conn, course_registry, "tx-report-revision-2", amount=2000)
    second_payload = _monthly(conn, course_registry, version="latest_analysis")
    second = _save(conn, course_registry, second_payload)
    rows = conn.execute(
        "SELECT revision,payload FROM report_snapshot"
        " WHERE version='latest_analysis' ORDER BY revision").fetchall()

    assert second["revision"] == 2
    assert second["reused"] is False
    assert [row["revision"] for row in rows] == [1, 2]
    assert json.loads(rows[0]["payload"])["totals"]["net_expense_minor"] == 10000
    assert json.loads(rows[1]["payload"])["totals"]["net_expense_minor"] == 12000


def test_snapshot_same_key_conflict_and_tamper_detection(conn, course_registry):
    _pay(conn, course_registry, "tx-report-conflict", amount=10000)
    payload = _monthly(conn, course_registry)
    saved = _save(conn, course_registry, payload, version="sealed_original")
    tampered = dict(payload)
    tampered["totals"] = dict(payload["totals"])
    tampered["totals"]["net_expense_minor"] = 999

    with pytest.raises(PostingConflictError):
        _save(conn, course_registry, tampered, version="sealed_original")
    conn.execute(
        "UPDATE report_snapshot SET payload=? WHERE snapshot_id=?",
        (json.dumps(tampered, ensure_ascii=False), saved["snapshot_id"]),
    )
    with pytest.raises(PostingConflictError):
        _monthly(conn, course_registry, version="sealed_original")


def test_unknown_amount_and_coverage_never_claim_complete_totals(
        conn, course_registry):
    _refund(conn, course_registry, record_id="refund-report-unknown",
            order_no="order-report-unknown", amount=None)

    report = _monthly(conn, course_registry)

    assert report["totals"]["net_expense_minor"] == 0
    assert report["coverage"]["status"] == "unknown"
    assert report["amount_scope"] == "known_amounts_only"
    assert report["exceptions"]["unknown_amount_event_ids"]
    assert report["coverage"]["claim"] == "仅汇总已知金额，不声称完整收支"


def test_dual_profile_display_does_not_change_ledger_projection(
        conn, course_registry, personal_registry):
    _pay(conn, course_registry, "tx-report-profile", amount=10000)
    refund = _refund(conn, course_registry, record_id="refund-report-profile",
                     order_no="order-tx-report-profile", amount=2000)
    allocate_refund(conn, course_registry, refund["event_id"])
    before = [tuple(row) for row in conn.execute(
        "SELECT * FROM ledger_entry ORDER BY entry_id")]

    course = _monthly(conn, course_registry, version="latest_analysis")
    personal = _monthly(conn, personal_registry, version="latest_analysis")
    after = [tuple(row) for row in conn.execute(
        "SELECT * FROM ledger_entry ORDER BY entry_id")]

    assert course["totals"] == personal["totals"]
    assert [
        (row["category_id"], row["amount_minor"])
        for row in course["categories"]
    ] == [
        (row["category_id"], row["amount_minor"])
        for row in personal["categories"]
    ]
    assert course["display"]["cross_period_refund"] == "跨期退款调整视图"
    assert personal["display"]["cross_period_refund"] == "存钱金额区·退款栏目"
    assert after == before


def test_reports_cli_preview_and_explicit_latest_save(tmp_path):
    from bookkeeper.services.rules import load_registry
    from bookkeeper.config import Profile
    from bookkeeper.storage import connect, migrate

    db = tmp_path / "report-cli.db"
    conn = connect(db)
    migrate(conn)
    registry = load_registry(Profile.COURSE)
    _pay(conn, registry, "tx-report-cli", amount=10000)
    conn.close()
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root / "src"))
    base = [sys.executable, "-m", "bookkeeper.cli.main", "reports", "monthly",
            "--period", "2026-10", "--db", str(db)]
    preview = subprocess.run(base, cwd=root, env=env, capture_output=True,
                             text=True, check=True)
    assert json.loads(preview.stdout)["version"] == "preview"
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 0
    conn.close()
    saved = subprocess.run(base + ["--save-latest"], cwd=root, env=env,
                           capture_output=True, text=True, check=True)
    assert json.loads(saved.stdout)["version"] == "latest_analysis"
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) c FROM report_snapshot").fetchone()["c"] == 1
    conn.close()


# M5B 独立审查永久回归探针：income、覆盖证据与 gross/net。
def test_weekly_existing_income_v0_joins_top_ranking_not_expense_net(
        conn, course_registry):
    _pay(conn, course_registry, "tx-review-income-expense", amount=10000)
    conn.execute(
        "INSERT INTO economic_event (event_id,event_type,business_time,amount_minor,"
        " currency,amount_status,recognition_basis,consumption_kind,match_status,"
        " personal_consumption_confirmed,paid_amount_confirmed,duplicate_status,"
        " classification_status,category_id,status,origin_period) VALUES"
        " ('evt-review-income','income','2026-10-06T10:00:00+08:00',12000,'CNY',"
        " 'confirmed','legacy_income','ordinary_consumption','matched_high_confidence',"
        " 1,1,'confirmed_not_duplicate','confirmed','LEGACY-INCOME','posted','2026-10')"
    )
    conn.execute(
        "INSERT INTO ledger_entry (entry_id,event_id,entry_type,amount_minor,currency,"
        " accounting_period,posted_at,amount_status,rule_version,adjustment_version,"
        " adjustment_of,posting_key,origin_period,category_id,recognition_basis) VALUES"
        " ('ent-review-income','evt-review-income','income',12000,'CNY','2026-10',"
        " '2026-10-06T10:00:00+08:00','confirmed','legacy',0,NULL,"
        " 'evt-review-income:income:2026-10:0','2026-10','LEGACY-INCOME','legacy_income')"
    )

    report = _reports().build_weekly_report(
        conn, course_registry, week_start="2026-10-05T00:00:00+08:00",
        week_end="2026-10-12T00:00:00+08:00")

    assert report["categories"][0]["category_id"] == "LEGACY-INCOME"
    assert report["categories"][0]["amount_minor"] == 12000
    assert report["categories"][0]["direction"] == "income"
    assert report["categories"][0]["largest_expense"]["amount_minor"] == 12000
    assert report["totals"]["week_original_expense_minor"] == 10000
    assert report["totals"]["week_net_expense_minor"] == 10000
    assert report["totals"]["month_to_date_income_minor"] == 12000


def test_single_complete_source_does_not_prove_global_coverage(
        conn, course_registry):
    conn.execute(
        "INSERT INTO source_coverage_contract (declaration_id,source_id,"
        " account_id,profile,version,coverage_start,coverage_end,source_type,"
        " account_owner,payment_methods_covered,coverage_status,known_limitations,"
        " confirmed_at,superseded_at) VALUES ('decl-single','alipay','acc-1',"
        " 'course',1,'2026-10-01',NULL,'payment','self','[]','declared_complete',"
        " '[]','2026-11-01T09:00:00+08:00',NULL)"
    )

    report = _monthly(conn, course_registry)

    assert report["coverage"]["status"] == "unknown"
    assert report["coverage"]["declaration_ids"] == ["decl-single"]
    scoped = report["coverage"]["scoped_declarations"]
    assert len(scoped) == 1
    assert scoped[0]["source_id"] == "alipay"
    assert scoped[0]["account_id"] == "acc-1"
    assert scoped[0]["coverage_status"] == "declared_complete"
    assert report["coverage"]["claim"] == "仅汇总已知金额，不声称完整收支"


def test_weekly_month_to_date_gross_net_and_refund_are_separate(
        conn, course_registry):
    _pay(conn, course_registry, "tx-review-gross-net", amount=10000)
    refund = _refund(
        conn, course_registry, record_id="refund-review-gross-net",
        order_no="order-tx-review-gross-net", amount=3000,
        refunded_at="2026-10-07T10:00:00+08:00")
    allocate_refund(conn, course_registry, refund["event_id"])

    report = _reports().build_weekly_report(
        conn, course_registry, week_start="2026-10-05T00:00:00+08:00",
        week_end="2026-10-12T00:00:00+08:00")

    assert report["totals"]["month_to_date_expense_minor"] == 10000
    assert report["totals"]["month_to_date_net_expense_minor"] == 7000
    assert report["totals"]["month_to_date_refund_adjustment_minor"] == 3000
