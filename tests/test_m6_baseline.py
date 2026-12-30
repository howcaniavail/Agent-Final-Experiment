"""M6C 外部报告核对与初始化基线探针。"""
import json
from pathlib import Path

import pytest

from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.initialization import (
    establish_initialization_baseline, reconcile_imported_report)
from bookkeeper.services.md_import import preview_import, stage_markdown
from bookkeeper.services.reports import save_report_snapshot


FIXTURE = Path(__file__).resolve().parents[1] / "samples" / "md_import" / "fixtures" / "monthly_report.md"


def _stage_report(conn, tmp_path, name="report", *, total="1,234.56",
                  period="2026-01"):
    path = tmp_path / f"{name}.md"
    path.write_text(FIXTURE.read_text(encoding="utf-8")
                    .replace("1,234.56", total).replace("2026-01", period),
                    encoding="utf-8")
    staged = stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path,
        source_id=f"report-{name}", platform="alipay", account_id="history",
        profile="course", storage_period=period)
    record = conn.execute(
        "SELECT * FROM import_record WHERE document_id=?",
        (staged["document_id"],)).fetchone()
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[record["record_id"]])
    return staged, record, preview["preview_hash"]


def _snapshot(conn, registry, period, total, version="sealed_original"):
    return save_report_snapshot(
        conn, registry, period=period, report_kind="monthly", version=version,
        payload={"report_kind": "monthly", "period": period,
                 "profile": "course",
                 "totals": {"net_expense_minor": total}})


def _reconcile(conn, registry, staged, record, preview_hash):
    return reconcile_imported_report(
        conn, registry, record_id=record["record_id"],
        preview_hash=preview_hash, profile="course")


def _baseline(conn, registry, staged, record, **overrides):
    batch_key = conn.execute(
        "SELECT init_batch_key FROM import_document WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    params = {
        "batch_key": batch_key, "profile": "course",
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
    }
    params.update(overrides)
    return establish_initialization_baseline(conn, registry, **params)


def test_report_reconciles_only_sealed_original_and_baseline_blocks_new_conflict(
        conn, tmp_path, course_registry):
    staged, record, preview_hash = _stage_report(conn, tmp_path)
    sealed = _snapshot(conn, course_registry, "2026-01", 123456)

    matched = _reconcile(conn, course_registry, staged, record, preview_hash)
    assert matched["status"] == "matched"
    assert matched["difference_minor"] == 0
    assert matched["sealed_original"]["snapshot_id"] == sealed["snapshot_id"]
    assert matched["sealed_original"]["content_hash"]
    assert matched["latest_analysis"]["net_expense_minor"] == 0
    saved = conn.execute(
        "SELECT reconciliation_status,reconciliation_json FROM import_record"
        " WHERE record_id=?", (record["record_id"],)).fetchone()
    assert saved["reconciliation_status"] == "matched"
    assert json.loads(saved["reconciliation_json"])["source_location"] \
        == {"line_start": 4, "line_end": 7, "record_key": record["record_key"]}
    assert conn.execute("SELECT COUNT(*) FROM source_cursor").fetchone()[0] == 0

    established = _baseline(conn, course_registry, staged, record)
    assert established["status"] == "established"
    baseline = conn.execute(
        "SELECT * FROM initialization_baseline WHERE baseline_id=?",
        (established["baseline_id"],)).fetchone()
    original_payload = baseline["payload_json"]
    payload = json.loads(original_payload)
    assert payload["platform_cursor_untouched"] is True
    assert payload["initial_capture_cursor"] is None
    assert payload["rule_registry_version"]["imported_ruleset_manifest"] \
        ["overlays"] == []
    assert conn.execute("SELECT COUNT(*) FROM source_cursor").fetchone()[0] == 0

    changed = json.loads(record["payload_json"])
    changed["external_total_minor"] = 99999
    from bookkeeper.services.parsers.markdown_import import content_hash
    conn.execute(
        "UPDATE import_record SET payload_json=?,payload_hash=? WHERE record_id=?",
        (json.dumps(changed, ensure_ascii=False), content_hash(changed),
         record["record_id"]))
    run = conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (record["parse_run_id"],)).fetchone()
    snapshot = json.loads(run["result_payload"])
    snapshot["records"][0]["payload"] = changed
    snapshot["records"][0]["payload_hash"] = content_hash(changed)
    conn.execute(
        "UPDATE parse_run SET result_payload=? WHERE parse_run_id=?",
        (json.dumps(snapshot, ensure_ascii=False), record["parse_run_id"]))
    changed_preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[record["record_id"]])
    conflict = _reconcile(
        conn, course_registry, staged, record, changed_preview["preview_hash"])
    assert conflict["status"] == "conflict"
    assert conflict["difference_minor"] == 99999 - 123456
    blocked = conn.execute(
        "SELECT * FROM initialization_baseline WHERE baseline_id=?",
        (established["baseline_id"],)).fetchone()
    assert blocked["status"] == "blocked"
    assert blocked["payload_json"] == original_payload
    assert blocked["payload_hash"] == baseline["payload_hash"]
    assert conn.execute("SELECT COUNT(*) FROM source_cursor").fetchone()[0] == 0

    with pytest.raises(ValueError, match="established_baseline_payload_immutable"):
        _baseline(conn, course_registry, staged, record, cutover_date="2026-03-01")


def test_latest_analysis_alone_is_unverified_external(
        conn, tmp_path, course_registry):
    staged, record, preview_hash = _stage_report(
        conn, tmp_path, "latest-only")
    _snapshot(conn, course_registry, "2026-01", 123456,
              version="latest_analysis")

    result = _reconcile(conn, course_registry, staged, record, preview_hash)

    assert result["status"] == "unverified_external"
    assert result["sealed_original"] is None
    assert result["difference_minor"] is None
    assert result["latest_analysis"]["net_expense_minor"] == 0


def test_baseline_requires_registration_of_uncommitted_errors(
        conn, tmp_path, course_registry):
    from bookkeeper.config import Profile
    from bookkeeper.services.initialization import commit_import

    path = tmp_path / "mixed-history.md"
    path.write_text("""<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | baseline-ok |
| not-a-date | 错误行 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | baseline-bad |
""", encoding="utf-8")
    staged = stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path,
        source_id="baseline-mixed", platform="alipay", account_id="acc-1",
        profile="course", storage_period="2026-01")
    rows = conn.execute(
        "SELECT * FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[rows[0]["record_id"]])
    commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[rows[0]["record_id"]], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE)

    blocked = _baseline(conn, course_registry, staged, rows[0])
    assert blocked["status"] == "blocked"
    assert "unregistered_error" in blocked["blocking_reason"]
    verification = json.loads(conn.execute(
        "SELECT verification_json FROM initialization_baseline WHERE baseline_id=?",
        (blocked["baseline_id"],)).fetchone()[0])
    assert verification["unregistered_error_record_ids"] == [rows[1]["record_id"]]
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM source_cursor").fetchone()[0] == 0



def test_baseline_registers_bad_rows_and_explicitly_excludes_pre_cutover_history(
        conn, tmp_path, course_registry):
    from bookkeeper.config import Profile
    from bookkeeper.services.initialization import commit_import

    path = tmp_path / "coverage-history.md"
    path.write_text("""<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-02-02 | 启用后书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | baseline-current |
| 2026-01-15 | 启用前书店 | 20.00 | CO-EDUCATION | expense | alipay | acc-1 | baseline-old |
| not-a-date | 非法未选行 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | baseline-invalid |
""", encoding="utf-8")
    staged = stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path,
        source_id="coverage-history", platform="alipay", account_id="acc-1",
        profile="course", storage_period="2026-02")
    rows = conn.execute(
        "SELECT * FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()
    selected = rows[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[selected["record_id"]])
    commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[selected["record_id"]], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE)
    excluded = [{
        "start": "2026-01-01", "end": "2026-01-31",
        "reason": "启用日前未导入，明确排除而非零交易",
    }]

    result = _baseline(
        conn, course_registry, staged, selected,
        history_range={"start": "2026-01-01", "end": "2026-02-28"},
        imported_ranges=[{
            "source": "alipay", "start": "2026-02-01", "end": "2026-02-28",
        }],
        excluded_history_ranges=excluded,
        known_coverage_gaps=[{
            "record_ids": [rows[2]["record_id"]], "reason": "非法未选行已登记",
        }])

    assert result["status"] == "established"
    assert result["verification"]["unregistered_error_record_ids"] == []
    assert result["verification"]["unaccounted_record_ids"] == []
    payload = json.loads(conn.execute(
        "SELECT payload_json FROM initialization_baseline WHERE baseline_id=?",
        (result["baseline_id"],)).fetchone()[0])
    assert payload["excluded_history_ranges"] == excluded
    assert payload["known_coverage_gaps"][0]["record_ids"] == [rows[2]["record_id"]]
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM economic_event WHERE amount_minor=2000"
    ).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM source_cursor").fetchone()[0] == 0



def test_report_conflict_blocks_only_its_own_batch_and_period(
        conn, tmp_path, course_registry):
    first_staged, first_record, first_hash = _stage_report(
        conn, tmp_path, "period-a", period="2026-01")
    second_staged, second_record, second_hash = _stage_report(
        conn, tmp_path, "period-b", period="2026-02")
    _snapshot(conn, course_registry, "2026-01", 123456)
    _snapshot(conn, course_registry, "2026-02", 123456)
    assert _reconcile(
        conn, course_registry, first_staged, first_record, first_hash
    )["status"] == "matched"
    assert _reconcile(
        conn, course_registry, second_staged, second_record, second_hash
    )["status"] == "matched"
    first_baseline = _baseline(conn, course_registry, first_staged, first_record)
    second_baseline = _baseline(
        conn, course_registry, second_staged, second_record,
        cutover_date="2026-03-01",
        history_range={"start": "2026-02-01", "end": "2026-02-28"},
        imported_ranges=[{
            "source": "alipay", "start": "2026-02-01", "end": "2026-02-28",
        }])
    assert first_baseline["status"] == second_baseline["status"] == "established"
    second_payload = conn.execute(
        "SELECT payload_json,payload_hash FROM initialization_baseline WHERE baseline_id=?",
        (second_baseline["baseline_id"],)).fetchone()

    changed = json.loads(first_record["payload_json"])
    changed["external_total_minor"] = 99999
    from bookkeeper.services.parsers.markdown_import import content_hash
    conn.execute(
        "UPDATE import_record SET payload_json=?,payload_hash=? WHERE record_id=?",
        (json.dumps(changed, ensure_ascii=False), content_hash(changed),
         first_record["record_id"]))
    run = conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (first_record["parse_run_id"],)).fetchone()
    snapshot = json.loads(run["result_payload"])
    snapshot["records"][0]["payload"] = changed
    snapshot["records"][0]["payload_hash"] = content_hash(changed)
    conn.execute(
        "UPDATE parse_run SET result_payload=? WHERE parse_run_id=?",
        (json.dumps(snapshot, ensure_ascii=False), first_record["parse_run_id"]))
    changed_preview = preview_import(
        conn, document_id=first_staged["document_id"],
        record_ids=[first_record["record_id"]])
    conflict = _reconcile(
        conn, course_registry, first_staged, first_record,
        changed_preview["preview_hash"])

    assert conflict["status"] == "conflict"
    assert conn.execute(
        "SELECT status FROM initialization_baseline WHERE baseline_id=?",
        (first_baseline["baseline_id"],)).fetchone()[0] == "blocked"
    unaffected = conn.execute(
        "SELECT status,payload_json,payload_hash FROM initialization_baseline"
        " WHERE baseline_id=?", (second_baseline["baseline_id"],)).fetchone()
    assert unaffected["status"] == "established"
    assert unaffected["payload_json"] == second_payload["payload_json"]
    assert unaffected["payload_hash"] == second_payload["payload_hash"]
