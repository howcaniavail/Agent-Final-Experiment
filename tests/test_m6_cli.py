"""M6C 提交类 CLI 的真实子进程垂直探针。"""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from bookkeeper.config import Profile
from bookkeeper.services.reports import save_report_snapshot
from bookkeeper.services.rules import load_registry
from bookkeeper.storage import connect, migrate


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "samples" / "md_import" / "fixtures"
VISION_FIXTURE = ROOT / "samples" / "vision" / "fixtures" / "fixed.png"


def _run(db, *args):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    completed = subprocess.run(
        [sys.executable, "-m", "bookkeeper.cli.main", *args,
         "--db", str(db)], cwd=ROOT, env=env, text=True,
        capture_output=True, timeout=30)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return json.loads(completed.stdout)


def _stage(db, evidence, path, name, period="2026-12"):
    return _run(
        db, "imports", "stage", str(path), "--evidence-root", str(evidence),
        "--source-id", name, "--platform", "alipay", "--account-id", "acc-1",
        "--storage-period", period, "--profile", "course")


def _record(db, document_id):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute(
            "SELECT * FROM import_record WHERE document_id=?",
            (document_id,)).fetchone())
    finally:
        conn.close()


def _preview(db, staged, record_id):
    return _run(db, "imports", preview := "preview", staged["document_id"],
                "--record-id", record_id)


def test_imports_commit_cli_commits_record_without_implicit_amount_confirmation(tmp_path):
    db = tmp_path / "commit.db"
    evidence = tmp_path / "evidence"
    path = tmp_path / "transaction.md"
    path.write_text("""<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | cli-commit-ext |
""", encoding="utf-8")
    staged = _stage(db, evidence, path, "cli-commit", "2026-01")
    record = _record(db, staged["document_id"])
    preview = _preview(db, staged, record["record_id"])

    result = _run(
        db, "imports", "commit", staged["document_id"],
        "--record-id", record["record_id"],
        "--preview-hash", preview["preview_hash"], "--profile", "course")

    assert result["results"][0]["status"] == "committed"
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT status,category_id,recognition_basis,paid_amount_confirmed"
            " FROM economic_event").fetchone() \
            == ("blocked", "CO-EDUCATION", "order_display", 0)
        assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 0
    finally:
        conn.close()


def test_imports_confirm_rule_cli_requires_explicit_confirmation(tmp_path):
    db = tmp_path / "rule.db"
    evidence = tmp_path / "evidence"
    path = tmp_path / "rule.md"
    path.write_text((FIXTURES / "rule_draft.md").read_text(encoding="utf-8")
                    .replace("PE-BOOK", "CO-EDUCATION"), encoding="utf-8")
    staged = _stage(db, evidence, path, "cli-rule")
    record = _record(db, staged["document_id"])
    preview = _preview(db, staged, record["record_id"])

    result = _run(
        db, "imports", "confirm-rule", record["record_id"],
        "--preview-hash", preview["preview_hash"], "--profile", "course",
        "--confirmed-by", "CLI审核人", "--reason", "确认CLI规则")

    assert result["status"] == "active"
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT confirmed_by,status FROM imported_rule").fetchone() \
            == ("CLI审核人", "active")
    finally:
        conn.close()


def test_imports_confirm_precedent_cli_creates_review_issue(tmp_path):
    db = tmp_path / "precedent.db"
    evidence = tmp_path / "evidence"
    path = tmp_path / "precedent.md"
    path.write_text((FIXTURES / "precedent_draft.md").read_text(encoding="utf-8")
                    .replace("PE-FOOD", "CO-FOOD"), encoding="utf-8")
    staged = _stage(db, evidence, path, "cli-precedent")
    record = _record(db, staged["document_id"])
    preview = _preview(db, staged, record["record_id"])

    result = _run(
        db, "imports", "confirm-precedent", record["record_id"],
        "--preview-hash", preview["preview_hash"], "--profile", "course",
        "--confirmed-by", "CLI审核人", "--reason", "确认CLI先例",
        "--scope", "scenario", "--target-category-id", "CO-FOOD",
        "--context", '{"merchant":"合成商户","platform":"alipay"}',
        "--origin-period", "2026-01", "--effective-start", "2026-01-01",
        "--effective-end", "2026-12-31")

    assert result["status"] == "active"
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM issue WHERE issue_type='import_precedent_review'"
            " AND status='resolved'").fetchone()[0] == 1
    finally:
        conn.close()


def test_imports_report_reconcile_and_baseline_cli(tmp_path):
    db = tmp_path / "baseline.db"
    evidence = tmp_path / "evidence"
    staged = _stage(
        db, evidence, FIXTURES / "monthly_report.md", "cli-report", "2026-01")
    record = _record(db, staged["document_id"])
    preview = _preview(db, staged, record["record_id"])
    conn = connect(db)
    migrate(conn)
    save_report_snapshot(
        conn, load_registry(Profile.COURSE), period="2026-01",
        report_kind="monthly", version="sealed_original",
        payload={"report_kind": "monthly", "period": "2026-01",
                 "profile": "course",
                 "totals": {"net_expense_minor": 123456}})
    conn.close()

    reconciled = _run(
        db, "imports", "reconcile-report", record["record_id"],
        "--preview-hash", preview["preview_hash"], "--profile", "course")
    assert reconciled["status"] == "matched"
    declaration = tmp_path / "baseline.json"
    declaration.write_text(json.dumps({
        "cutover_date": "2026-02-01",
        "history_range": {"start": "2026-01-01", "end": "2026-01-31"},
        "initial_capture_cursor": None, "initial_validated_cursor": None,
        "known_coverage_gaps": [],
        "source_coverage_declaration": {"status": "unknown"},
        "imported_ranges": [{"source": "alipay", "start": "2026-01-01",
                             "end": "2026-01-31"}],
        "excluded_history_ranges": [],
        "verified_record_ids": [record["record_id"]],
        "verified_parse_run_ids": [record["parse_run_id"]],
    }, ensure_ascii=False), encoding="utf-8")
    batch_key = record["document_id"]
    conn = sqlite3.connect(db)
    try:
        batch_key = conn.execute(
            "SELECT init_batch_key FROM import_document WHERE document_id=?",
            (record["document_id"],)).fetchone()[0]
    finally:
        conn.close()
    baseline = _run(
        db, "imports", "baseline", batch_key, "--declaration", str(declaration),
        "--profile", "course")
    assert baseline["status"] == "established"
    assert baseline["platform_cursor_untouched"] is True


def _vision_manifest(tmp_path, *, external_id=None, amount=1234,
                     paid_at="2026-12-30T10:00:00+08:00"):
    path = tmp_path / f"vision-{external_id or 'new'}.json"
    path.write_text(json.dumps({"local_candidate": {"fields": {
        "merchant": "合成书店", "product": "图书",
        "paid_at": paid_at, "paid_amount_minor": amount,
        "platform_record_id": external_id,
        "consumption_kind": "ordinary_consumption",
    }}}), encoding="utf-8")
    return path


def _vision_ingest(db, evidence, manifest):
    return _run(
        db, "vision", "ingest", str(VISION_FIXTURE),
        "--evidence-root", str(evidence), "--source-id", "mock",
        "--platform", "alipay", "--account-id", "acc-1",
        "--storage-period", "2026-12", "--profile", "course",
        "--input-manifest", str(manifest))


def test_vision_promote_cli_uses_existing_duplicate_gate(tmp_path):
    db = tmp_path / "vision-promote.db"
    candidate = _vision_ingest(
        db, tmp_path / "evidence", _vision_manifest(tmp_path))

    result = _run(
        db, "vision", "promote", candidate["attempt"]["attempt_id"],
        "--profile", "course", "--confirm-personal-consumption")

    assert result["status"] == "blocked"
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT duplicate_status,status FROM economic_event").fetchone() \
            == ("suspected_duplicate_candidate", "blocked")
    finally:
        conn.close()


def test_vision_supplement_event_cli_fills_amount_without_new_event(tmp_path):
    from test_m6_vertical import _markdown_source_target

    db = tmp_path / "vision-supplement.db"
    conn = connect(db)
    migrate(conn)
    registry = load_registry(Profile.COURSE)
    target = _markdown_source_target(
        conn, tmp_path, registry, record_id="cli-visual-target", source_id="mock")
    event_id = target["event_id"]
    conn.close()
    candidate = _vision_ingest(
        db, tmp_path / "evidence",
        _vision_manifest(
            tmp_path, external_id="cli-visual-target",
            paid_at="2026-12-30T00:00:00+08:00"))

    result = _run(
        db, "vision", "supplement-event", candidate["attempt"]["attempt_id"],
        "--target-event-id", event_id, "--profile", "course")

    assert result["status"] == "posted"
    assert result["event_id"] == event_id
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
        assert conn.execute(
            "SELECT amount_minor,status FROM economic_event").fetchone() \
            == (1234, "posted")
    finally:
        conn.close()
