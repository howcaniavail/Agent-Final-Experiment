"""M6C 独立审查：七项 P1、范围 P2 与统一初始化协议对抗探针。"""
from __future__ import annotations

import json
import sqlite3

import pytest

from bookkeeper.config import Profile
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.md_import import preview_import, stage_markdown
from bookkeeper.services.posting import PostingConflictError
from bookkeeper.services.reconcile import process_observations
from conftest import inject
from test_m6_initialization import _stage_transactions
from test_m6_precedent import _confirm, _stage_precedent
from test_m6_vertical import _activate_course_rule, _source_target, _visual_candidate


def _records(conn, staged):
    return conn.execute(
        "SELECT * FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()


def _commit(conn, registry, staged, record_ids, **kwargs):
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=record_ids)
    from bookkeeper.services.initialization import commit_import
    return commit_import(
        conn, registry, document_id=staged["document_id"],
        record_ids=record_ids, preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, **kwargs)


def _source_observation(conn, *, profile="course", source_id="alipay",
                        record_id="source-target", account="acc-1"):
    return _source_target(
        conn, record_id=record_id, account=account, normalized={
            "merchant": "来源书店", "product": "图书",
            "paid_at": "2026-12-30T10:00:00+08:00", "paid_amount_minor": 9999,
            "consumption_kind": "ordinary_consumption",
            "_source_profile": profile, "_source_id": source_id,
            "_source_platform": source_id, "_source_account": account,
        })


@pytest.mark.parametrize("mutation", ["payload", "line", "run_snapshot"])
def test_preview_rejects_staging_tampering_without_any_write(
        conn, tmp_path, course_registry, mutation):
    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | integrity-preview |
""")
    row = _records(conn, staged)[0]
    if mutation == "payload":
        payload = json.loads(row["payload_json"])
        payload["amount_minor"] = 99999
        conn.execute("UPDATE import_record SET payload_json=? WHERE record_id=?",
                     (json.dumps(payload, ensure_ascii=False), row["record_id"]))
    elif mutation == "line":
        conn.execute("UPDATE import_record SET line_start=line_start+1 WHERE record_id=?",
                     (row["record_id"],))
    else:
        run = conn.execute("SELECT * FROM parse_run WHERE parse_run_id=?",
                           (row["parse_run_id"],)).fetchone()
        snapshot = json.loads(run["result_payload"])
        snapshot["records"][0]["payload"]["amount_minor"] = 99999
        conn.execute("UPDATE parse_run SET result_payload=? WHERE parse_run_id=?",
                     (json.dumps(snapshot, ensure_ascii=False), row["parse_run_id"]))
    before = conn.total_changes

    with pytest.raises(PostingConflictError):
        preview_import(conn, document_id=staged["document_id"],
                       record_ids=[row["record_id"]])

    assert conn.total_changes == before
    assert conn.execute("SELECT COUNT(*) FROM exception_record").fetchone()[0] == 0


def test_commit_rechecks_integrity_inside_record_transaction_and_recovers(
        conn, tmp_path, course_registry, monkeypatch):
    from bookkeeper.services import initialization as service

    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | integrity-toctou |
""")
    row = _records(conn, staged)[0]
    original = service._commit_transaction

    def tamper_before_write(connection, registry, *, document, row,
                            confirm_amounts=False):
        payload = json.loads(row["payload_json"])
        payload["amount_minor"] = 99999
        connection.execute("UPDATE import_record SET payload_json=? WHERE record_id=?",
                           (json.dumps(payload, ensure_ascii=False), row["record_id"]))
        return original(connection, registry, document=document, row=row,
                        confirm_amounts=confirm_amounts)

    monkeypatch.setattr(service, "_commit_transaction", tamper_before_write)
    failed = _commit(conn, course_registry, staged, [row["record_id"]])

    assert failed["result"] == "failed"
    batch = conn.execute("SELECT * FROM batch WHERE batch_key=?",
                         (failed["batch_key"],)).fetchone()
    assert batch["current_stage"] == "failed"
    assert batch["finished_at"] is None
    assert json.loads(batch["checkpoint"])["l4"]["record_id"] == row["record_id"]
    assert conn.execute("SELECT COUNT(*) FROM exception_record WHERE level='L4'"
                        ).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 0

    monkeypatch.setattr(service, "_commit_transaction", original)
    recovered = service.run_initialization_batch(
        conn, failed["batch_key"], course_registry)
    assert recovered["result"] == "completed"
    assert conn.execute("SELECT amount_minor FROM economic_event").fetchone()[0] == 1234


def test_direct_commits_can_share_an_explicit_selection_batch_ruleset(
        conn, tmp_path, course_registry):
    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-06-02 | 清单商户 | 12.34 | unknown | expense | alipay | acc-1 | direct-rule-a |
| 2026-06-03 | 清单商户 | 23.45 | unknown | expense | alipay | acc-1 | direct-rule-b |
""")
    rows = _records(conn, staged)
    first = _commit(
        conn, course_registry, staged, [rows[0]["record_id"]],
        batch_key="direct-shared-ruleset")
    assert "batch_key" in first
    first_checkpoint = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?",
        (first["batch_key"],)).fetchone()[0])["initialization"]
    frozen = first_checkpoint["imported_ruleset_manifest"]
    assert first_checkpoint["record_ids"] == [rows[0]["record_id"]]
    assert first_checkpoint["preview_hash"] == first["preview_hash"]

    _activate_course_rule(
        conn, tmp_path, course_registry, "after-first-direct",
        merchant="清单商户", target="CO-DAILY")
    second = _commit(
        conn, course_registry, staged, [rows[0]["record_id"]],
        batch_key="direct-shared-ruleset")
    second_checkpoint = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?",
        (second["batch_key"],)).fetchone()[0])["initialization"]

    assert second_checkpoint["imported_ruleset_manifest"] == frozen
    second_event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?",
        (second["results"][0]["event_id"],)).fetchone()
    assert second_event["category_id"] != "CO-DAILY"
    replayed = _commit(
        conn, course_registry, staged, [rows[0]["record_id"]],
        batch_key="direct-shared-ruleset")
    assert replayed["batch_key"] == second["batch_key"]
    assert replayed["results"][0]["status"] == "committed"
    assert replayed["results"][0]["reused"] is True
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1


def test_direct_commit_integrity_failure_is_l4_and_resumes_same_batch(
        conn, tmp_path, course_registry, monkeypatch):
    from bookkeeper.services import initialization as service

    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | direct-l4-a |
| 2026-01-03 | 合成书店 | 23.45 | CO-EDUCATION | expense | alipay | acc-1 | direct-l4-b |
""")
    rows = _records(conn, staged)
    monkeypatch.setattr(
        service, "process_observation_subset",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            sqlite3.IntegrityError("injected_direct_commit_integrity")))

    failed = _commit(conn, course_registry, staged,
                     [row["record_id"] for row in rows])

    assert failed["result"] == "failed"
    batch = conn.execute("SELECT * FROM batch WHERE batch_key=?",
                         (failed["batch_key"],)).fetchone()
    assert batch["current_stage"] == "failed"
    assert batch["result"].startswith("failed")
    assert batch["finished_at"] is None
    assert json.loads(batch["checkpoint"])["resume_stage"] == "processing"
    assert conn.execute("SELECT COUNT(*) FROM exception_record WHERE level='L4'"
                        ).fetchone()[0] == 1
    assert _records(conn, staged)[1]["commit_status"] == "uncommitted"

    monkeypatch.undo()
    recovered = service.run_initialization_batch(
        conn, failed["batch_key"], course_registry)
    assert recovered["result"] == "completed"
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 2
    replayed = service.run_initialization_batch(
        conn, failed["batch_key"], course_registry)
    assert replayed["replay"] is True
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 2


def test_monthly_close_uses_rules_frozen_before_interaction_pack(
        conn, tmp_path, course_registry):
    from bookkeeper.services.classify import classify_events
    from bookkeeper.services.periods import begin_monthly_close, finalize_monthly_close

    observation_id = inject(conn, record_id="monthly-frozen-rule", normalized={
        "merchant": "月结新规则商户", "product": "未知物品",
        "paid_at": "2026-10-02T10:00:00+08:00", "paid_amount_minor": 1234,
        "consumption_kind": "ordinary_consumption"})
    event_id = process_observations(conn, observation_ids=[observation_id])[0]
    classify_events(conn, course_registry, event_ids=[event_id])
    begun = begin_monthly_close(
        conn, course_registry, period="2026-10",
        as_of_at="2026-11-01T09:00:00+08:00")
    assert begun["checkpoint"]["imported_ruleset_manifest"]["overlays"] == []
    activated = _activate_course_rule(
        conn, tmp_path, course_registry, "monthly-after-begin",
        merchant="月结新规则商户", target="CO-DAILY")

    closed = finalize_monthly_close(
        conn, course_registry, period="2026-10",
        as_of_at="2026-11-08T09:00:00+08:00")

    assert closed["status"] in {"sealed", "sealed_with_exceptions"}
    event = conn.execute("SELECT * FROM economic_event WHERE event_id=?",
                         (event_id,)).fetchone()
    assert event["category_id"] != "CO-DAILY"
    new_version = conn.execute(
        "SELECT rule_version FROM imported_rule WHERE overlay_seq=?",
        (activated["overlay_seq"],)).fetchone()[0]
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE event_id=? AND rule_version=?",
        (event_id, new_version)).fetchone()[0] == 0
    checkpoint = json.loads(conn.execute(
        "SELECT exception_summary FROM period_ledger WHERE period='2026-10'"
    ).fetchone()[0])["close_checkpoint"]
    assert checkpoint["imported_ruleset_manifest"]["overlays"] == []


@pytest.mark.parametrize("profile,source_id", [
    ("personal", "mock"), ("course", "other-source"), (None, "mock"),
])
def test_visual_supplement_requires_complete_matching_source_scope(
        conn, tmp_path, course_registry, profile, source_id):
    from bookkeeper.services.vision import BusinessReject, supplement_event

    if profile is None:
        observation_id = inject(conn, record_id="unproven-visual-target", normalized={
            "merchant": "来源书店", "paid_at": "2026-12-30T10:00:00+08:00",
            "paid_amount_minor": 9999, "consumption_kind": "ordinary_consumption"})
    else:
        observation_id = _source_observation(
            conn, profile=profile, source_id=source_id,
            record_id=f"visual-scope-{profile}-{source_id}")
    event_id = process_observations(conn, observation_ids=[observation_id])[0]
    candidate = _visual_candidate(conn, tmp_path, external_id="visual-scope-candidate")
    before_links = conn.execute("SELECT COUNT(*) FROM event_observation").fetchone()[0]
    before_entries = conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0]

    with pytest.raises(BusinessReject, match="visual_target_scope"):
        supplement_event(conn, course_registry,
                         attempt_id=candidate["attempt"]["attempt_id"],
                         target_event_id=event_id)

    assert conn.execute("SELECT COUNT(*) FROM event_observation").fetchone()[0] \
        == before_links
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] \
        == before_entries


def test_single_event_precedent_rejects_cross_profile_target_without_writes(
        conn, tmp_path, course_registry):
    observation_id = _source_observation(
        conn, profile="personal", record_id="personal-precedent-target")
    event_id = process_observations(conn, observation_ids=[observation_id])[0]
    _, record_id, preview_hash = _stage_precedent(
        conn, tmp_path, "cross-profile-single")
    before = {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
              for table in ("classification_precedent", "issue", "audit_record")}

    with pytest.raises(ValueError, match="precedent_target_profile"):
        _confirm(conn, course_registry, record_id, preview_hash,
                 scope="single_event", event_id=event_id,
                 context=None, origin_period=None)

    assert {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in before} == before


def test_report_snapshot_payload_hash_is_recomputed_before_reconciliation(
        conn, tmp_path, course_registry):
    from test_m6_baseline import _reconcile, _snapshot, _stage_report

    staged, record, preview_hash = _stage_report(conn, tmp_path, "hash-report")
    snapshot = _snapshot(conn, course_registry, "2026-01", 123456)
    saved = conn.execute("SELECT * FROM report_snapshot WHERE snapshot_id=?",
                         (snapshot["snapshot_id"],)).fetchone()
    payload = json.loads(saved["payload"])
    payload["totals"]["net_expense_minor"] = 99999
    conn.execute("UPDATE report_snapshot SET payload=? WHERE snapshot_id=?",
                 (json.dumps(payload, ensure_ascii=False), saved["snapshot_id"]))
    before = conn.total_changes

    with pytest.raises(PostingConflictError):
        _reconcile(conn, course_registry, staged, record, preview_hash)

    assert conn.total_changes == before
    assert conn.execute("SELECT reconciliation_status FROM import_record WHERE record_id=?",
                        (record["record_id"],)).fetchone()[0] is None


@pytest.mark.parametrize("overrides", [
    {"history_range": {}},
    {"history_range": {"start": "2026-02-01", "end": "2026-01-01"}},
    {"imported_ranges": [{}]},
    {"cutover_date": None},
])
def test_baseline_rejects_invalid_ranges_before_writing(
        conn, tmp_path, course_registry, overrides):
    from test_m6_baseline import _baseline, _reconcile, _stage_report

    staged, record, preview_hash = _stage_report(conn, tmp_path, "range-report")
    assert _reconcile(conn, course_registry, staged, record,
                      preview_hash)["status"] == "unverified_external"
    before = conn.total_changes

    with pytest.raises(ValueError):
        _baseline(conn, course_registry, staged, record, **overrides)

    assert conn.total_changes == before
    assert conn.execute("SELECT COUNT(*) FROM initialization_baseline").fetchone()[0] == 0


def _assert_baseline_rejected_without_writes(conn, before):
    assert conn.total_changes == before
    assert conn.execute(
        "SELECT COUNT(*) FROM initialization_baseline").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='initialization_baseline'"
        " AND result IN ('established','blocked')").fetchone()[0] == 0


@pytest.mark.parametrize("target", ["history_range", "imported_ranges"])
def test_baseline_rejects_iso_week_dates_before_writing(
        conn, tmp_path, course_registry, target):
    from test_m6_baseline import _baseline, _reconcile, _stage_report

    staged, record, preview_hash = _stage_report(conn, tmp_path, "week-date-report")
    assert _reconcile(conn, course_registry, staged, record,
                      preview_hash)["status"] == "unverified_external"
    week_range = {"start": "2026-01-01", "end": "2026-W01-1"}
    overrides = ({ "history_range": week_range } if target == "history_range"
                 else {"imported_ranges": [week_range]})
    before = conn.total_changes

    with pytest.raises(ValueError):
        _baseline(conn, course_registry, staged, record, **overrides)

    _assert_baseline_rejected_without_writes(conn, before)


def test_baseline_rejects_iso_week_cutover_before_writing(
        conn, tmp_path, course_registry):
    from test_m6_baseline import _baseline, _reconcile, _stage_report

    staged, record, preview_hash = _stage_report(conn, tmp_path, "week-cutover-report")
    assert _reconcile(conn, course_registry, staged, record,
                      preview_hash)["status"] == "unverified_external"
    before = conn.total_changes

    with pytest.raises(ValueError):
        _baseline(conn, course_registry, staged, record,
                  cutover_date="2026-W01-1")

    _assert_baseline_rejected_without_writes(conn, before)


@pytest.mark.parametrize("imported_ranges", [
    {},
    "2026-01-01",
    {"start": "2026-01-01", "end": "2026-01-31"},
], ids=["empty-dict", "string", "nonempty-dict"])
def test_baseline_requires_imported_ranges_list_before_writing(
        conn, tmp_path, course_registry, imported_ranges):
    from test_m6_baseline import _baseline, _reconcile, _stage_report

    staged, record, preview_hash = _stage_report(conn, tmp_path, "range-container-report")
    assert _reconcile(conn, course_registry, staged, record,
                      preview_hash)["status"] == "unverified_external"
    before = conn.total_changes

    with pytest.raises(ValueError):
        _baseline(conn, course_registry, staged, record,
                  imported_ranges=imported_ranges)

    _assert_baseline_rejected_without_writes(conn, before)


@pytest.mark.parametrize("imported_ranges", [
    None,
    [],
    [{"source": "alipay", "start": "2026-01-01", "end": "2026-01-31"}],
], ids=["none", "empty-list", "valid-list"])
def test_baseline_accepts_only_normalized_or_valid_imported_range_lists(
        conn, tmp_path, course_registry, imported_ranges):
    from test_m6_baseline import _baseline, _reconcile, _stage_report

    staged, record, preview_hash = _stage_report(conn, tmp_path, "valid-range-report")
    assert _reconcile(conn, course_registry, staged, record,
                      preview_hash)["status"] == "unverified_external"

    result = _baseline(conn, course_registry, staged, record,
                       imported_ranges=imported_ranges)

    assert result["status"] == "established"
    saved = conn.execute(
        "SELECT payload_json FROM initialization_baseline WHERE baseline_id=?",
        (result["baseline_id"],)).fetchone()
    expected = [] if imported_ranges is None else imported_ranges
    assert json.loads(saved["payload_json"])["imported_ranges"] == expected
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='initialization_baseline'"
        " AND result='established'").fetchone()[0] == 1
