"""M6 综合审查整改 R3：审核、基线、初始化事务与 CLI 永久探针。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading

import pytest

from bookkeeper.config import Profile
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.initialization import (
    commit_import,
    confirm_imported_precedent,
    confirm_imported_rule,
    establish_initialization_baseline,
    prepare_initialization_batch,
    reconcile_imported_report,
    run_initialization_batch,
)
from bookkeeper.services.md_import import preview_import, replay_markdown, stage_markdown
from bookkeeper.services.posting import PostingConflictError
from bookkeeper.services.reports import save_report_snapshot
from bookkeeper.services.rules import registry_for_batch
from bookkeeper.storage import connect, migrate


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "samples" / "md_import" / "fixtures"


def _stage_text(conn, tmp_path, name, text, *, source_id="history-a",
                platform="alipay", account="acc-1", parser_version="md-v1"):
    path = tmp_path / f"{name}.md"
    path.write_text(text, encoding="utf-8")
    return stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path,
        source_id=source_id, platform=platform, account_id=account,
        profile="course", storage_period="2026-06", parser_version=parser_version)


def _stage_fixture(conn, tmp_path, kind, *, source_id="history-a"):
    name = {"rule": "rule_draft.md", "precedent": "precedent_draft.md",
            "report": "monthly_report.md"}[kind]
    text = (FIXTURES / name).read_text(encoding="utf-8")
    text = text.replace("PE-BOOK", "CO-EDUCATION").replace("PE-FOOD", "CO-FOOD")
    return _stage_text(conn, tmp_path, f"{kind}-v1", text, source_id=source_id)


def _record(conn, staged, *, parse_run_id=None):
    run_id = parse_run_id or staged["parse_run_id"]
    return conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=?", (run_id,)).fetchone()


def _preview(conn, staged, row):
    return preview_import(
        conn, document_id=staged["document_id"], parser_version=conn.execute(
            "SELECT parser_version FROM parse_run WHERE parse_run_id=?",
            (row["parse_run_id"],)).fetchone()[0], record_ids=[row["record_id"]])


def _replay_v2(conn, tmp_path, staged):
    return replay_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), document_id=staged["document_id"],
        parser_version="md-v2")


def _review(conn, registry, kind, row, preview_hash):
    if kind == "rule":
        return confirm_imported_rule(
            conn, registry, record_id=row["record_id"], preview_hash=preview_hash,
            profile="course", confirmed_by="审核人", reason="R3 审核")
    if kind == "precedent":
        return confirm_imported_precedent(
            conn, registry, record_id=row["record_id"], preview_hash=preview_hash,
            profile="course", confirmed_by="审核人", reason="R3 审核",
            scope="scenario", target_category_id="CO-FOOD",
            effective_start="2026-01-01", origin_period="2026-01",
            context={"merchant": "合成商户", "platform": "alipay"})
    return reconcile_imported_report(
        conn, registry, record_id=row["record_id"], preview_hash=preview_hash,
        profile="course")


@pytest.mark.parametrize("kind", ["rule", "precedent", "report"])
def test_review_uses_record_run_after_active_run_switches(
        conn, tmp_path, course_registry, kind):
    staged = _stage_fixture(conn, tmp_path, kind)
    old = _record(conn, staged)
    old_preview = _preview(conn, staged, old)
    replayed = _replay_v2(conn, tmp_path, staged)
    assert replayed["parse_run_id"] != old["parse_run_id"]

    result = _review(conn, course_registry, kind, old, old_preview["preview_hash"])

    assert result["status"] in {"active", "unverified_external"}
    refs = conn.execute(
        "SELECT commit_refs,reconciliation_json FROM import_record WHERE record_id=?",
        (old["record_id"],)).fetchone()
    evidence = refs["commit_refs"] or refs["reconciliation_json"]
    assert old["parse_run_id"] in evidence


@pytest.mark.parametrize("kind", ["rule", "precedent", "report"])
def test_review_payload_tamper_inside_transaction_rolls_back_without_review_writes(
        conn, tmp_path, course_registry, kind, monkeypatch):
    from bookkeeper.services import initialization as service

    staged = _stage_fixture(conn, tmp_path, kind)
    row = _record(conn, staged)
    original_payload = row["payload_json"]
    legitimate = _preview(conn, staged, row)
    original_preview = service.preview_import

    def tamper_then_preview(*args, **kwargs):
        changed = json.loads(original_payload)
        if kind == "rule":
            changed["target_category_id"] = "CO-DAILY"
        elif kind == "precedent":
            changed["suggested_target_category_id"] = "CO-DAILY"
        else:
            changed["external_total_minor"] = 99999
        conn.execute("UPDATE import_record SET payload_json=? WHERE record_id=?",
                     (json.dumps(changed, ensure_ascii=False), row["record_id"]))
        return original_preview(*args, **kwargs)

    monkeypatch.setattr(service, "preview_import", tamper_then_preview)
    with pytest.raises(PostingConflictError):
        _review(conn, course_registry, kind, row, legitimate["preview_hash"])

    assert conn.execute(
        "SELECT payload_json FROM import_record WHERE record_id=?",
        (row["record_id"],)).fetchone()[0] == original_payload
    assert conn.execute("SELECT COUNT(*) FROM imported_rule").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM classification_precedent").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action IN"
        " ('imported_rule','import_precedent','import_report')").fetchone()[0] == 0


def _transaction_text(*, source="A", invalid_amount=False, second=False):
    amount = "bad" if invalid_amount else "12.34"
    second_row = ("| 2026-01-03 | 未选商户 | 23.45 | CO-EDUCATION | expense | alipay"
                  " | acc-1 | unselected-r3 |\n" if second else "")
    return f"""<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 来源{source}商户 | {amount} | CO-EDUCATION | expense | alipay | acc-1 | selected-{source}-r3 |
{second_row}"""


def _commit_one(conn, registry, staged, row=None, **kwargs):
    row = row or _record(conn, staged)
    preview = _preview(conn, staged, row)
    return commit_import(
        conn, registry, document_id=staged["document_id"], record_ids=[row["record_id"]],
        preview_hash=preview["preview_hash"], profile="course", confirm_amounts=True,
        **kwargs)


def _baseline(conn, registry, batch_key, row, *, history=None, gaps=None,
              excluded=None, source_scope=None, cutover="2026-02-01"):
    history = history or {"start": "2026-01-01", "end": "2026-01-31"}
    return establish_initialization_baseline(
        conn, registry, batch_key=batch_key, profile="course",
        cutover_date=cutover, history_range=history,
        known_coverage_gaps=list(gaps or []), imported_ranges=[],
        excluded_history_ranges=list(excluded or []),
        verified_record_ids=[row["record_id"]],
        verified_parse_run_ids=[row["parse_run_id"]], source_scope=source_scope)


def _staging_batch(conn, staged):
    return conn.execute(
        "SELECT init_batch_key FROM import_document WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]


def test_staging_baseline_uses_only_active_parse_run(
        conn, tmp_path, course_registry):
    staged = _stage_text(conn, tmp_path, "active-only", _transaction_text())
    replayed = _replay_v2(conn, tmp_path, staged)
    active = _record(conn, staged, parse_run_id=replayed["parse_run_id"])
    _commit_one(conn, course_registry, staged, active)

    result = _baseline(conn, course_registry, _staging_batch(conn, staged), active)

    assert result["status"] == "established"
    assert result["verification"]["verified_parse_run_ids"] == [active["parse_run_id"]]


def test_selection_baseline_ignores_unselected_and_old_run_records(
        conn, tmp_path, course_registry):
    staged = _stage_text(conn, tmp_path, "selection-only", _transaction_text(second=True))
    selected = _record(conn, staged)
    committed = _commit_one(conn, course_registry, staged, selected)

    result = _baseline(conn, course_registry, committed["batch_key"], selected)

    assert result["status"] == "established"
    assert result["verification"]["record_ids"] == [selected["record_id"]]


def _report(conn, tmp_path, name, source_id, *, period="2026-01", total="1,234.56"):
    text = (FIXTURES / "monthly_report.md").read_text(encoding="utf-8")
    text = text.replace("2026-01", period).replace("1,234.56", total)
    staged = _stage_text(conn, tmp_path, name, text, source_id=source_id)
    row = _record(conn, staged)
    preview = _preview(conn, staged, row)
    return staged, row, preview["preview_hash"]


def _snapshot(conn, registry, period, total):
    return save_report_snapshot(
        conn, registry, period=period, report_kind="monthly",
        version="sealed_original",
        payload={"report_kind": "monthly", "period": period, "profile": "course",
                 "totals": {"net_expense_minor": total}})


def test_cross_batch_report_conflict_is_scoped_by_source_period_and_validation(
        conn, tmp_path, course_registry):
    source_a = _stage_text(conn, tmp_path, "source-a", _transaction_text(source="A"),
                           source_id="source-a")
    row_a = _record(conn, source_a)
    _commit_one(conn, course_registry, source_a, row_a)
    matched_staged, matched_row, matched_hash = _report(
        conn, tmp_path, "matched-a", "source-a")
    _snapshot(conn, course_registry, "2026-01", 123456)
    assert reconcile_imported_report(
        conn, course_registry, record_id=matched_row["record_id"],
        preview_hash=matched_hash, profile="course")["status"] == "matched"
    baseline_a = _baseline(conn, course_registry, _staging_batch(conn, source_a), row_a)
    assert baseline_a["status"] == "established"
    before = conn.execute(
        "SELECT payload_json,payload_hash,verification_json FROM initialization_baseline"
        " WHERE baseline_id=?", (baseline_a["baseline_id"],)).fetchone()

    conflict_staged, conflict_row, conflict_hash = _report(
        conn, tmp_path, "conflict-a", "source-a", total="9.99")
    assert reconcile_imported_report(
        conn, course_registry, record_id=conflict_row["record_id"],
        preview_hash=conflict_hash, profile="course")["status"] == "conflict"
    assert conn.execute(
        "SELECT status FROM initialization_baseline WHERE baseline_id=?",
        (baseline_a["baseline_id"],)).fetchone()[0] == "blocked"

    from bookkeeper.services.initialization import validate_initialization_baseline
    validated = validate_initialization_baseline(
        conn, course_registry, baseline_id=baseline_a["baseline_id"])
    assert validated["status"] == "blocked"
    after = conn.execute(
        "SELECT payload_json,payload_hash,verification_json FROM initialization_baseline"
        " WHERE baseline_id=?", (baseline_a["baseline_id"],)).fetchone()
    assert tuple(after) == tuple(before)

    source_b = _stage_text(conn, tmp_path, "source-b", _transaction_text(source="B"),
                           source_id="source-b")
    row_b = _record(conn, source_b)
    _commit_one(conn, course_registry, source_b, row_b)
    other_source = _baseline(conn, course_registry, _staging_batch(conn, source_b), row_b)
    assert other_source["status"] == "established"
    source_a_february = _stage_text(
        conn, tmp_path, "source-a-february", _transaction_text(source="A-February"),
        source_id="source-a")
    row_a_february = _record(conn, source_a_february)
    _commit_one(conn, course_registry, source_a_february, row_a_february)
    other_period = _baseline(
        conn, course_registry, _staging_batch(conn, source_a_february), row_a_february,
        history={"start": "2026-02-01", "end": "2026-02-28"}, cutover="2026-03-01")
    assert other_period["status"] == "established"


def test_active_matched_report_does_not_carry_old_conflict_into_baseline(
        conn, tmp_path, course_registry):
    staged, old, _ = _report(conn, tmp_path, "report-runs", "source-runs")
    from bookkeeper.services.parsers.markdown_import import content_hash
    changed = json.loads(old["payload_json"])
    changed["external_total_minor"] = 0
    conn.execute(
        "UPDATE import_record SET payload_json=?,payload_hash=? WHERE record_id=?",
        (json.dumps(changed, ensure_ascii=False), content_hash(changed),
         old["record_id"]))
    run = conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (old["parse_run_id"],)).fetchone()
    snapshot = json.loads(run["result_payload"])
    snapshot["records"][0]["payload"] = changed
    snapshot["records"][0]["payload_hash"] = content_hash(changed)
    conn.execute(
        "UPDATE parse_run SET result_payload=? WHERE parse_run_id=?",
        (json.dumps(snapshot, ensure_ascii=False), old["parse_run_id"]))
    old_preview = _preview(conn, staged, old)
    _snapshot(conn, course_registry, "2026-01", 123456)
    assert reconcile_imported_report(
        conn, course_registry, record_id=old["record_id"],
        preview_hash=old_preview["preview_hash"], profile="course"
    )["status"] == "conflict"
    replayed = _replay_v2(conn, tmp_path, staged)
    active = _record(conn, staged, parse_run_id=replayed["parse_run_id"])
    active_preview = _preview(conn, staged, active)
    assert reconcile_imported_report(
        conn, course_registry, record_id=active["record_id"],
        preview_hash=active_preview["preview_hash"], profile="course")["status"] == "matched"

    result = _baseline(
        conn, course_registry, _staging_batch(conn, staged), active,
        source_scope=["source-runs"])
    assert result["status"] == "established"
    assert conn.execute(
        "SELECT reconciliation_status FROM import_record WHERE record_id=?",
        (old["record_id"],)).fetchone()[0] == "conflict"


@pytest.mark.parametrize("excluded", [
    [{"start": "2026-01-01", "end": "2026-02-01", "reason": "截止日未严格提前"}],
    [{"start": "2025-12-01", "end": "2026-01-15", "reason": "超出历史范围"}],
    [{"start": "2026-01-01", "end": "2026/01/15", "reason": "非严格日期"}],
])
def test_excluded_history_range_must_be_strict_precutover_subset(
        conn, tmp_path, course_registry, excluded):
    staged = _stage_text(conn, tmp_path, "bad-excluded", _transaction_text())
    row = _record(conn, staged)
    _commit_one(conn, course_registry, staged, row)
    with pytest.raises(ValueError):
        _baseline(conn, course_registry, _staging_batch(conn, staged), row,
                  excluded=excluded)


def test_parse_error_and_unknown_date_never_disappear_into_excluded_ranges(
        conn, tmp_path, course_registry):
    staged = _stage_text(
        conn, tmp_path, "error-excluded", _transaction_text(invalid_amount=True))
    row = _record(conn, staged)
    excluded = [{"start": "2026-01-01", "end": "2026-01-31",
                 "reason": "启用前明确未导入"}]

    blocked = _baseline(conn, course_registry, _staging_batch(conn, staged), row,
                        excluded=excluded)

    assert blocked["status"] == "blocked"
    assert blocked["verification"]["unregistered_error_record_ids"] == [row["record_id"]]
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 0


def test_canonical_commit_replay_keeps_committed_status(
        conn, tmp_path, course_registry):
    staged = _stage_text(conn, tmp_path, "canonical", _transaction_text())
    row = _record(conn, staged)
    first = _commit_one(conn, course_registry, staged, row)
    replayed = _commit_one(conn, course_registry, staged, row)

    assert first["results"][0]["status"] == "committed"
    assert replayed["results"][0]["status"] == "committed"
    assert replayed["results"][0]["reused"] is True
    assert conn.execute(
        "SELECT commit_status FROM import_record WHERE record_id=?",
        (row["record_id"],)).fetchone()[0] == "committed"


def _prepared_batch(conn, tmp_path, registry, name="l4"):
    staged = _stage_text(conn, tmp_path, name, _transaction_text())
    row = _record(conn, staged)
    preview = _preview(conn, staged, row)
    batch_key = f"selection-{name}"
    from bookkeeper.services.batch import get_or_create_batch
    get_or_create_batch(conn, batch_key, "initialization", "2026-01")
    prepare_initialization_batch(
        conn, registry, batch_key=batch_key, document_id=staged["document_id"],
        record_ids=[row["record_id"]], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, parser_version="md-v1", confirm_amounts=True)
    return staged, row, preview, batch_key


def test_posting_returned_l4_is_recorded_and_recovery_archives_l4(
        conn, tmp_path, course_registry, monkeypatch):
    from bookkeeper.services import initialization as service

    _staged, row, _preview, batch_key = _prepared_batch(
        conn, tmp_path, course_registry, "posting-l4")
    monkeypatch.setattr(service, "post_ready_events", lambda *a, **k: {
        "l4": {"error_code": "injected_posting_l4"}, "posted": []})

    failed = run_initialization_batch(conn, batch_key, course_registry)

    assert failed["result"] == "failed"
    assert failed["l4"]["error_code"] == "ValueError"
    assert conn.execute(
        "SELECT COUNT(*) FROM exception_record WHERE level='L4'").fetchone()[0] == 1
    assert json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)).fetchone()[0]
    )["l4"]["record_id"] == row["record_id"]

    monkeypatch.undo()
    recovered = run_initialization_batch(conn, batch_key, course_registry)
    checkpoint = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)).fetchone()[0])
    assert recovered["result"] == "completed"
    assert "l4" not in checkpoint
    assert checkpoint["previous_l4"][-1]["record_id"] == row["record_id"]
    assert checkpoint["resume_stage"] == "completed"


def test_outer_transaction_owns_rollback_for_initialization_integrity_failure(
        conn, tmp_path, course_registry, monkeypatch):
    from bookkeeper.services import initialization as service

    _staged, _row, _preview, batch_key = _prepared_batch(
        conn, tmp_path, course_registry, "outer-l4")
    monkeypatch.setattr(service, "post_ready_events", lambda *a, **k: {
        "l4": {"error_code": "injected_posting_l4"}, "posted": []})
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(PostingConflictError):
        run_initialization_batch(conn, batch_key, course_registry)
    assert conn.in_transaction
    conn.execute("ROLLBACK")

    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM exception_record").fetchone()[0] == 0
    assert conn.execute(
        "SELECT current_stage FROM batch WHERE batch_key=?", (batch_key,)).fetchone()[0] \
        == "created"


def test_stale_preview_during_run_is_l4_not_processing_without_exception(
        conn, tmp_path, course_registry):
    _staged, _row, preview, batch_key = _prepared_batch(
        conn, tmp_path, course_registry, "stale-run")
    batch = conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)).fetchone()[0]
    checkpoint = json.loads(batch)
    checkpoint["initialization"]["preview_hash"] = "0" * 64
    conn.execute("UPDATE batch SET checkpoint=? WHERE batch_key=?",
                 (json.dumps(checkpoint), batch_key))

    failed = run_initialization_batch(conn, batch_key, course_registry)

    assert failed["result"] == "failed"
    assert conn.execute("SELECT COUNT(*) FROM exception_record WHERE level='L4'"
                        ).fetchone()[0] == 1
    saved = conn.execute(
        "SELECT current_stage,finished_at,checkpoint FROM batch WHERE batch_key=?",
        (batch_key,)).fetchone()
    assert saved["current_stage"] == "failed" and saved["finished_at"] is None
    assert json.loads(saved["checkpoint"])["l4"]["error_code"] == "ValueError"
    checkpoint["initialization"]["preview_hash"] = preview["preview_hash"]
    checkpoint.pop("l4", None)
    conn.execute("UPDATE batch SET checkpoint=? WHERE batch_key=?",
                 (json.dumps(checkpoint), batch_key))


def test_established_baseline_replay_is_byte_immutable(
        conn, tmp_path, course_registry):
    staged = _stage_text(conn, tmp_path, "immutable", _transaction_text())
    row = _record(conn, staged)
    _commit_one(conn, course_registry, staged, row)
    batch_key = _staging_batch(conn, staged)
    established = _baseline(conn, course_registry, batch_key, row)
    before = conn.execute(
        "SELECT payload_json,payload_hash,verification_json,status,updated_at"
        " FROM initialization_baseline WHERE baseline_id=?",
        (established["baseline_id"],)).fetchone()
    _replay_v2(conn, tmp_path, staged)

    replayed = _baseline(conn, course_registry, batch_key, row)

    after = conn.execute(
        "SELECT payload_json,payload_hash,verification_json,status,updated_at"
        " FROM initialization_baseline WHERE baseline_id=?",
        (established["baseline_id"],)).fetchone()
    assert established["status"] == replayed["status"] == "established"
    assert replayed["reused"] is True
    assert tuple(after) == tuple(before)


def test_distinct_selection_batches_freeze_distinct_current_manifests(
        conn, tmp_path, course_registry):
    from test_m6_vertical import _activate_course_rule

    manifest_text = _transaction_text(second=True).replace(
        "未选商户", "来源A商户").replace("CO-EDUCATION", "unknown")
    staged = _stage_text(conn, tmp_path, "batch-manifest", manifest_text)
    rows = conn.execute(
        "SELECT * FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()
    first = _commit_one(conn, course_registry, staged, rows[0], batch_key="manifest-old")
    _activate_course_rule(
        conn, tmp_path, course_registry, "r3-new-rule", merchant="来源A商户",
        target="CO-DAILY")
    second = _commit_one(conn, course_registry, staged, rows[1], batch_key="manifest-new")
    replay = _commit_one(conn, course_registry, staged, rows[0], batch_key="manifest-old")

    first_hash = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key='manifest-old'").fetchone()[0]
    )["initialization"]["imported_ruleset_manifest"]["ruleset_hash"]
    second_hash = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key='manifest-new'").fetchone()[0]
    )["initialization"]["imported_ruleset_manifest"]["ruleset_hash"]
    assert first_hash != second_hash
    old_manifest = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key='manifest-old'").fetchone()[0]
    )["initialization"]["imported_ruleset_manifest"]
    new_manifest = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key='manifest-new'").fetchone()[0]
    )["initialization"]["imported_ruleset_manifest"]
    assert old_manifest["overlays"] == []
    assert [item["rule_id"] for item in new_manifest["overlays"]] == ["MD-RULE-001"]
    assert replay["results"][0]["status"] == "committed"
    assert first["batch_key"] != second["batch_key"]


def test_registry_for_batch_concurrent_first_freeze_has_one_manifest(
        conn, tmp_path, course_registry):
    from bookkeeper.services.batch import get_or_create_batch

    get_or_create_batch(conn, "concurrent-manifest", "weekly")
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    barrier = threading.Barrier(3)
    results = []
    errors = []

    def worker():
        other = connect(db_path)
        try:
            barrier.wait()
            effective = registry_for_batch(
                other, course_registry, batch_key="concurrent-manifest", freeze=True)
            results.append(effective._ruleset_manifest["ruleset_hash"])
        except BaseException as exc:  # pragma: no cover - 失败时保留真实异常
            errors.append(exc)
        finally:
            other.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=15)
    assert not errors
    assert len(results) == 2 and len(set(results)) == 1
    checkpoint = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key='concurrent-manifest'"
    ).fetchone()[0])
    assert checkpoint["imported_ruleset_manifest"]["ruleset_hash"] == results[0]


def _cli(db, *args, home=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    if home is not None:
        env["HOME"] = str(home)
    return subprocess.run(
        [sys.executable, "-m", "bookkeeper.cli.main", *args, "--db", str(db)],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=30)


def test_cli_requires_db_before_touching_default_directory(tmp_path):
    home = tmp_path / "isolated-home"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    env["HOME"] = str(home)
    result = subprocess.run(
        [sys.executable, "-m", "bookkeeper.cli.main", "imports", "preview", "missing"],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=30)

    assert result.returncode != 0
    assert not home.exists() or not list(home.rglob("*.db"))


def test_readonly_cli_missing_db_returns_json_and_does_not_create_file(tmp_path):
    db = tmp_path / "missing.db"
    result = _cli(db, "imports", "preview", "missing")

    assert result.returncode != 0
    assert json.loads(result.stdout)["status"] == "error"
    assert not db.exists()


def test_cli_expected_errors_are_single_line_json(tmp_path, course_registry):
    db = tmp_path / "errors.db"
    conn = connect(db)
    migrate(conn)
    staged = _stage_text(conn, tmp_path, "cli-error", _transaction_text())
    row = _record(conn, staged)
    preview = _preview(conn, staged, row)
    conn.close()

    missing = _cli(db, "imports", "preview", "not-a-document")
    stale = _cli(
        db, "imports", "commit", staged["document_id"], "--record-id", row["record_id"],
        "--preview-hash", "0" * 64, "--profile", "course")
    wrong_profile = _cli(
        db, "imports", "commit", staged["document_id"], "--record-id", row["record_id"],
        "--preview-hash", preview["preview_hash"], "--profile", "personal")
    for result in (missing, stale, wrong_profile):
        assert result.returncode != 0
        assert len(result.stdout.strip().splitlines()) == 1
        assert json.loads(result.stdout)["status"] == "error"
        assert "Traceback" not in result.stderr


def test_preview_is_readonly_and_commit_confirm_amounts_is_explicit(
        tmp_path, course_registry):
    db = tmp_path / "readonly.db"
    conn = connect(db)
    migrate(conn)
    staged = _stage_text(conn, tmp_path, "cli-confirm", _transaction_text())
    row = _record(conn, staged)
    preview = _preview(conn, staged, row)
    conn.close()
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    viewed = _cli(
        db, "imports", "preview", staged["document_id"],
        "--record-id", row["record_id"])
    assert viewed.returncode == 0, viewed.stdout + viewed.stderr
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before

    committed = _cli(
        db, "imports", "commit", staged["document_id"], "--record-id", row["record_id"],
        "--preview-hash", preview["preview_hash"], "--profile", "course",
        "--confirm-amounts")
    assert committed.returncode == 0, committed.stdout + committed.stderr
    payload = json.loads(committed.stdout)
    assert payload["results"][0]["status"] == "committed"
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT recognition_basis,paid_amount_confirmed,status FROM economic_event"
        ).fetchone() == ("user_specified", 1, "posted")
    finally:
        conn.close()
