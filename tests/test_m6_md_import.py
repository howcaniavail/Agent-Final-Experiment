"""M6B 历史 Markdown 暂存、预览与重放行为探针。"""
import hashlib
import json
from pathlib import Path


FIXTURES = Path(__file__).resolve().parents[1] / "samples" / "md_import" / "fixtures"


def _stage(conn, tmp_path, name="transaction_table.md", **overrides):
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.md_import import stage_markdown

    options = dict(
        source_id="history-md", platform="alipay", account_id="acc-history",
        profile="course", storage_period="2026-12",
    )
    options.update(overrides)
    return stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), FIXTURES / name, **options)


def _business_counts(conn):
    return tuple(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                 for table in ("observation", "economic_event", "ledger_entry"))


def _normalized_rows(rows):
    return [
        [{"bytes": value.hex()} if isinstance(value, bytes) else value
         for value in tuple(row)]
        for row in rows
    ]


def _readonly_snapshot(conn, evidence_root):
    tables = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
        " AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    table_snapshots = {}
    for table in tables:
        rows = conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
        normalized = _normalized_rows(rows)
        table_snapshots[table] = {
            "count": len(rows),
            "content_sha256": hashlib.sha256(json.dumps(
                normalized, ensure_ascii=False, separators=(",", ":")).encode(),
            ).hexdigest(),
        }
    audit_rows = conn.execute("SELECT * FROM audit_record ORDER BY rowid").fetchall()
    files = {}
    if evidence_root.exists():
        for path in sorted(evidence_root.rglob("*")):
            if path.is_file():
                files[str(path.relative_to(evidence_root))] = hashlib.sha256(
                    path.read_bytes()).hexdigest()
    return {
        "tables": table_snapshots,
        "total_changes": conn.total_changes,
        "audit": _normalized_rows(audit_rows),
        "evidence_files": files,
    }


def test_transaction_stage_anchors_local_evidence_and_creates_only_staging(
        conn, tmp_path):
    source = FIXTURES / "transaction_table.md"
    before = source.read_bytes()
    before_mtime = source.stat().st_mtime_ns

    result = _stage(conn, tmp_path)

    assert result["status"] == "succeeded"
    assert result["document_type"] == "transaction"
    document = conn.execute(
        "SELECT * FROM import_document WHERE document_id=?",
        (result["document_id"],)).fetchone()
    assert document["evidence_id"] == result["evidence_id"]
    assert document["active_parse_run_id"] == result["parse_run_id"]
    assert document["content_hash"] == hashlib.sha256(before).hexdigest()
    batch = conn.execute(
        "SELECT * FROM batch WHERE batch_key=?", (document["init_batch_key"],),
    ).fetchone()
    assert batch["trigger_type"] == "initialization"
    assert batch["current_stage"] == "created"
    checkpoint = json.loads(batch["checkpoint"])
    assert checkpoint["m6_staging"]["document_id"] == result["document_id"]
    assert checkpoint["m6_staging"]["evidence_id"] == result["evidence_id"]
    run = conn.execute(
        "SELECT * FROM parse_run WHERE parse_run_id=?", (result["parse_run_id"],),
    ).fetchone()
    assert run["evidence_id"] == result["evidence_id"]
    assert run["capture_id"] is None
    payload = json.loads(run["result_payload"])
    assert payload["payload_kind"] == "markdown_staging_v1"
    assert payload["input_content_hash"] == document["content_hash"]
    record = conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=?", (run["parse_run_id"],),
    ).fetchone()
    assert record["record_kind"] == "transaction"
    assert record["heading_path"] == "合成历史流水"
    assert record["line_start"] == record["line_end"] == 6
    assert record["raw_text"].startswith("| 2026-01-02")
    assert json.loads(record["payload_json"])["amount_minor"] == 1234
    assert record["review_status"] == "pending_review"
    assert record["commit_status"] == "uncommitted"
    assert source.read_bytes() == before
    assert source.stat().st_mtime_ns == before_mtime
    assert _business_counts(conn) == (0, 0, 0)


def test_transaction_row_errors_do_not_fail_valid_rows(conn, tmp_path):
    result = _stage(conn, tmp_path, "transaction_errors.md")
    assert result["status"] == "succeeded"
    rows = conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=? ORDER BY line_start",
        (result["parse_run_id"],)).fetchall()
    assert len(rows) == 5
    assert [row["error_code"] for row in rows] == [
        None, "invalid_date", "invalid_amount", "unsupported_direction", None]
    payloads = [json.loads(row["payload_json"]) for row in rows]
    assert payloads[0]["amount_minor"] == 1
    assert payloads[2]["amount_minor"] == "unknown"
    assert payloads[4]["category_id"] == "unknown"
    assert payloads[4]["direction"] == "refund"
    assert all(row["parse_status"] == ("error" if row["error_code"] else "parsed")
               for row in rows)
    run_payload = json.loads(conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (result["parse_run_id"],)).fetchone()[0])
    assert run_payload["error_summary"] == {
        "count": 3,
        "codes": {"invalid_date": 1, "invalid_amount": 1,
                  "unsupported_direction": 1},
    }


def test_freeform_transaction_marks_missing_fields_unknown_without_guessing(
        conn, tmp_path):
    result = _stage(conn, tmp_path, "transaction_freeform.md")
    assert result["status"] == "succeeded"
    rows = conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=? ORDER BY line_start",
        (result["parse_run_id"],)).fetchall()
    assert len(rows) == 4
    payloads = [json.loads(row["payload_json"]) for row in rows]
    assert payloads[0] == {
        "business_date": "2026-01-07", "merchant": "合成菜场",
        "amount_minor": 123456, "category_id": "PE-FOOD",
        "direction": "expense", "platform": "unknown",
        "account_id": "unknown", "external_id": "unknown",
    }
    assert payloads[1]["business_date"] == "2026-01-08"
    assert payloads[1]["category_id"] == "unknown"
    assert payloads[1]["direction"] == "refund"
    assert payloads[2]["amount_minor"] == "unknown"
    assert rows[2]["error_code"] is None
    assert rows[3]["error_code"] == "unrecognized_record"
    assert rows[3]["raw_text"].startswith("这是一行")
    assert set(payloads[3].values()) == {"unknown"}


def test_rule_import_is_restricted_pending_draft(conn, tmp_path):
    result = _stage(conn, tmp_path, "rule_draft.md")
    assert result["document_type"] == "rule"
    row = conn.execute("SELECT * FROM import_record WHERE parse_run_id=?",
                       (result["parse_run_id"],)).fetchone()
    assert (row["line_start"], row["line_end"]) == (4, 8)
    assert row["record_kind"] == "rule"
    assert row["review_status"] == "pending_review"
    assert json.loads(row["payload_json"]) == {
        "rule_id": "MD-RULE-001", "priority": 120,
        "conditions": {"product": ["教材", "notebook"],
                       "merchant": ["合成书店"], "remark": []},
        "target_category_id": "PE-BOOK",
        "effective_start": "2026-01-01", "effective_end": "2026-12-31",
        "status": "draft",
    }
    assert conn.execute("SELECT COUNT(*) FROM imported_rule").fetchone()[0] == 0


def test_report_stages_only_reconciliation_fields(conn, tmp_path):
    result = _stage(conn, tmp_path, "monthly_report.md")
    assert result["document_type"] == "report"
    rows = conn.execute("SELECT * FROM import_record WHERE parse_run_id=?",
                        (result["parse_run_id"],)).fetchall()
    assert len(rows) == 1
    assert rows[0]["record_kind"] == "report"
    assert json.loads(rows[0]["payload_json"]) == {
        "period": "2026-01", "profile": "course",
        "external_total_minor": 123456, "source": "alipay",
    }
    assert all(record["record_kind"] != "transaction"
               for record in json.loads(conn.execute(
                   "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
                   (result["parse_run_id"],)).fetchone()[0])["records"])
    assert _business_counts(conn) == (0, 0, 0)


def test_precedent_is_always_unactivated_draft(conn, tmp_path):
    result = _stage(conn, tmp_path, "precedent_draft.md")
    row = conn.execute("SELECT * FROM import_record WHERE parse_run_id=?",
                       (result["parse_run_id"],)).fetchone()
    assert row["record_kind"] == "precedent"
    assert row["review_status"] == "pending_review"
    assert json.loads(row["payload_json"]) == {
        "suggested_target_category_id": "PE-FOOD", "scope": "scenario",
        "context": {"merchant": "合成商户", "platform": "alipay"},
        "status": "draft",
    }
    assert conn.execute(
        "SELECT COUNT(*) FROM classification_precedent").fetchone()[0] == 0


def test_note_preserves_html_code_links_and_prompts_as_inert_text(
        conn, tmp_path, monkeypatch):
    import builtins
    from bookkeeper.evidence.store import EvidenceStore  # noqa: F401
    from bookkeeper.services.md_import import stage_markdown  # noqa: F401

    def forbidden_eval(*args, **kwargs):
        raise AssertionError("MD 内容不得进入 eval")

    monkeypatch.setattr(builtins, "eval", forbidden_eval)
    result = _stage(conn, tmp_path, "note_untrusted.md")
    row = conn.execute("SELECT * FROM import_record WHERE parse_run_id=?",
                       (result["parse_run_id"],)).fetchone()
    assert row["record_kind"] == "note"
    payload = json.loads(row["payload_json"])
    assert "<script>" in payload["note"]
    assert "__import__('os')" in payload["note"]
    assert "https://example.invalid/do-not-open" in payload["note"]
    assert "raise RuntimeError" in payload["note"]
    parser_source = (Path(__file__).resolve().parents[1] / "src" / "bookkeeper" /
                     "services" / "parsers" / "markdown_import.py").read_text(
                         encoding="utf-8")
    assert "eval(" not in parser_source
    assert "exec(" not in parser_source


def test_mixed_document_routes_only_explicit_sections(conn, tmp_path):
    result = _stage(conn, tmp_path, "mixed_document.md")
    assert result["status"] == "succeeded"
    assert result["document_type"] == "mixed"
    rows = conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=? ORDER BY line_start",
        (result["parse_run_id"],)).fetchall()
    assert [row["record_kind"] for row in rows] == [
        "transaction", "note", "rule", "report", "precedent", "unknown"]
    assert rows[-1]["error_code"] == "unclassified_section"
    assert json.loads(rows[0]["payload_json"])["amount_minor"] == 999
    assert json.loads(rows[1]["payload_json"])["note"].startswith("这一行")
    assert json.loads(rows[2]["payload_json"])["status"] == "draft"
    assert json.loads(rows[3]["payload_json"])["external_total_minor"] == 999
    assert json.loads(rows[4]["payload_json"])["status"] == "draft"
    assert all(row["record_kind"] for row in rows)


def test_reliable_structure_infers_kind_and_file_failures_are_deterministic(
        conn, tmp_path):
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.md_import import stage_markdown
    from bookkeeper.services.parsers.markdown_import import parse_markdown

    rule_text = (FIXTURES / "rule_draft.md").read_text(encoding="utf-8")
    unmarked_rule = rule_text.replace("<!-- import-type: rule -->\n", "")
    assert parse_markdown(unmarked_rule.encode())["document_type"] == "rule"
    transaction_text = (FIXTURES / "transaction_table.md").read_text(encoding="utf-8")
    unmarked_transaction = transaction_text.replace(
        "<!-- import-type: transaction -->\n", "")
    assert parse_markdown(unmarked_transaction.encode())["document_type"] == "transaction"

    store = EvidenceStore(tmp_path / "evidence")
    for index, raw in enumerate((b"\xff\xfe\x00", "完全没有结构".encode())):
        path = tmp_path / f"bad-{index}.md"
        path.write_bytes(raw)
        result = stage_markdown(
            conn, store, path, source_id="bad-md", platform="unknown",
            account_id="acc", profile="course", storage_period="2026-12")
        assert result["status"] == "failed_deterministic"
        assert result["document_type"] == "unknown"
        failed_payload = json.loads(conn.execute(
            "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
            (result["parse_run_id"],)).fetchone()[0])
        assert failed_payload["payload_kind"] == "markdown_staging_v1"
        assert failed_payload["records"] == []
        assert failed_payload["error_summary"]["count"] == 1
        assert failed_payload["input_content_hash"] == hashlib.sha256(raw).hexdigest()
        assert conn.execute(
            "SELECT active_parse_run_id FROM import_document WHERE document_id=?",
            (result["document_id"],)).fetchone()[0] is None
        assert conn.execute(
            "SELECT COUNT(*) FROM import_record WHERE parse_run_id=?",
            (result["parse_run_id"],)).fetchone()[0] == 0


def test_replay_switches_active_without_mutating_old_or_committed_records(
        conn, tmp_path):
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.md_import import replay_markdown

    first = _stage(conn, tmp_path)
    duplicate = _stage(conn, tmp_path)
    assert duplicate["reused"] is True
    assert duplicate["parse_run_id"] == first["parse_run_id"]
    assert conn.execute("SELECT COUNT(*) FROM import_document").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM parse_run").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM import_record").fetchone()[0] == 1

    old_run = conn.execute("SELECT * FROM parse_run WHERE parse_run_id=?",
                           (first["parse_run_id"],)).fetchone()
    old_record = conn.execute("SELECT * FROM import_record WHERE parse_run_id=?",
                              (first["parse_run_id"],)).fetchone()
    conn.execute(
        "UPDATE import_record SET commit_status='committed',"
        "committed_intent_hash='preset-intent',committed_at='preset-time' "
        "WHERE record_id=?", (old_record["record_id"],))
    old_snapshot = dict(conn.execute(
        "SELECT * FROM import_record WHERE record_id=?",
        (old_record["record_id"],)).fetchone())

    same = replay_markdown(
        conn, EvidenceStore(tmp_path / "evidence"),
        document_id=first["document_id"])
    assert same["reused"] is True
    assert same["parse_run_id"] == first["parse_run_id"]
    second = replay_markdown(
        conn, EvidenceStore(tmp_path / "evidence"),
        document_id=first["document_id"], parser_version="md-import-1.1")
    assert second["reused"] is False
    assert second["parse_run_id"] != first["parse_run_id"]
    assert conn.execute(
        "SELECT active_parse_run_id FROM import_document WHERE document_id=?",
        (first["document_id"],)).fetchone()[0] == second["parse_run_id"]
    new_record = conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=?",
        (second["parse_run_id"],)).fetchone()
    assert new_record["record_key"] == old_record["record_key"]
    assert new_record["commit_status"] == "uncommitted"
    assert dict(conn.execute("SELECT * FROM import_record WHERE record_id=?",
                             (old_record["record_id"],)).fetchone()) == old_snapshot
    assert dict(conn.execute("SELECT * FROM parse_run WHERE parse_run_id=?",
                             (first["parse_run_id"],)).fetchone()) == dict(old_run)
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='md_active_parse_run'"
    ).fetchone()[0] == 2


def test_duplicate_stage_across_period_reuses_evidence_and_does_not_regress_active(
        conn, tmp_path):
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.md_import import replay_markdown

    first = _stage(conn, tmp_path, storage_period="2026-12")
    newer = replay_markdown(
        conn, EvidenceStore(tmp_path / "evidence"),
        document_id=first["document_id"], parser_version="md-import-newer")
    duplicate = _stage(conn, tmp_path, storage_period="2027-01")
    assert duplicate["reused"] is True
    assert duplicate["evidence_id"] == first["evidence_id"]
    assert duplicate["parse_run_id"] == first["parse_run_id"]
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 1
    assert conn.execute(
        "SELECT active_parse_run_id FROM import_document WHERE document_id=?",
        (first["document_id"],)).fetchone()[0] == newer["parse_run_id"]
    assert len(list((tmp_path / "evidence").rglob("*.meta.json"))) == 1


def test_record_key_uses_line_occurrence_not_understood_fields(conn, tmp_path):
    import hashlib

    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.md_import import stage_markdown

    raw = (FIXTURES / "transaction_table.md").read_text(encoding="utf-8")
    row = "| 2026-01-02 | 合成书店 | 12.34 | PE-BOOK | expense |"
    path = tmp_path / "two-identical.md"
    path.write_text(raw + row + "\n", encoding="utf-8")
    result = stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path, source_id="same-lines",
        platform="alipay", account_id="acc", profile="course",
        storage_period="2026-12")
    rows = conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=? ORDER BY line_start",
        (result["parse_run_id"],)).fetchall()
    assert len(rows) == 2
    assert rows[0]["raw_text"] == rows[1]["raw_text"]
    assert rows[0]["record_key"] != rows[1]["record_key"]
    for record in rows:
        expected = hashlib.sha256(
            f"{record['line_start']}:{record['line_end']}:{record['raw_text']}"
            .encode("utf-8")).hexdigest()
        assert record["record_key"] == expected
    from bookkeeper.services.md_import import preview_import
    preview = preview_import(conn, document_id=result["document_id"])
    assert preview["submittable_count"] == 2
    assert preview["potential_duplicate_count"] == 1
    assert len(preview["potential_duplicate_groups"][0]) == 2


def test_running_recovery_and_terminal_no_overwrite(conn, tmp_path, monkeypatch):
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.md_import import replay_markdown

    first = _stage(conn, tmp_path)
    store = EvidenceStore(tmp_path / "evidence")
    conn.execute(
        "INSERT INTO parse_run (parse_run_id,evidence_id,capture_id,parser_version,"
        "status,created_at) VALUES (?,?,NULL,?,'running','2026-12-30T00:00:00')",
        ("prn-running-md", first["evidence_id"], "md-import-recover"))
    recovered = replay_markdown(
        conn, store, document_id=first["document_id"],
        parser_version="md-import-recover")
    assert recovered["status"] == "succeeded"
    assert recovered["reused"] is False
    old_payload = conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (recovered["parse_run_id"],)).fetchone()[0]

    def forbidden_parse(*args, **kwargs):
        raise AssertionError("终态重放不得重新解析或覆盖")

    monkeypatch.setattr("bookkeeper.services.md_import.parse_markdown", forbidden_parse)
    reused = replay_markdown(
        conn, store, document_id=first["document_id"],
        parser_version="md-import-recover")
    assert reused["reused"] is True
    assert conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (recovered["parse_run_id"],)).fetchone()[0] == old_payload


def test_explicit_kind_uses_new_parser_version_after_unrecognized_failure(
        conn, tmp_path):
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.md_import import replay_markdown, stage_markdown

    path = tmp_path / "unmarked-note.md"
    path.write_text("仅一段无法可靠自动分类的说明。", encoding="utf-8")
    store = EvidenceStore(tmp_path / "evidence")
    failed = stage_markdown(
        conn, store, path, source_id="unknown-md", platform="unknown",
        account_id="acc", profile="course", storage_period="2026-12")
    assert failed["status"] == "failed_deterministic"
    failed_run = dict(conn.execute("SELECT * FROM parse_run WHERE parse_run_id=?",
                                   (failed["parse_run_id"],)).fetchone())
    recovered = replay_markdown(
        conn, store, document_id=failed["document_id"], kind="note",
        parser_version="md-import-explicit-note-1.0")
    assert recovered["status"] == "succeeded"
    assert recovered["document_type"] == "note"
    assert conn.execute(
        "SELECT active_parse_run_id FROM import_document WHERE document_id=?",
        (failed["document_id"],)).fetchone()[0] == recovered["parse_run_id"]
    assert dict(conn.execute("SELECT * FROM parse_run WHERE parse_run_id=?",
                             (failed["parse_run_id"],)).fetchone()) == failed_run


def test_replay_hash_tamper_fails_new_run_without_changing_active(conn, tmp_path):
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.md_import import replay_markdown

    first = _stage(conn, tmp_path)
    store = EvidenceStore(tmp_path / "evidence")
    evidence = conn.execute("SELECT * FROM evidence WHERE evidence_id=?",
                            (first["evidence_id"],)).fetchone()
    (store.root / evidence["file_ref"]).write_bytes(b"tampered evidence")
    failed = replay_markdown(
        conn, store, document_id=first["document_id"],
        parser_version="md-import-hash-check")
    assert failed["status"] == "failed_deterministic"
    assert failed["reused"] is False
    assert conn.execute(
        "SELECT active_parse_run_id FROM import_document WHERE document_id=?",
        (first["document_id"],)).fetchone()[0] == first["parse_run_id"]
    payload = json.loads(conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (failed["parse_run_id"],)).fetchone()[0])
    assert payload["payload_kind"] == "markdown_staging_v1"
    assert payload["input_content_hash"] == conn.execute(
        "SELECT content_hash FROM import_document WHERE document_id=?",
        (first["document_id"],)).fetchone()[0]


def test_preview_is_read_only_selected_and_hash_bound(conn, tmp_path):
    from bookkeeper.services.md_import import preview_import

    staged = _stage(conn, tmp_path, "transaction_errors.md")
    all_rows = conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=? ORDER BY line_start",
        (staged["parse_run_id"],)).fetchall()
    before = _readonly_snapshot(conn, tmp_path / "evidence")
    before_changes = conn.total_changes
    before_audit = conn.execute("SELECT COUNT(*) FROM audit_record").fetchone()[0]
    preview = preview_import(conn, document_id=staged["document_id"])
    assert _readonly_snapshot(conn, tmp_path / "evidence") == before
    assert preview["document_type"] == "transaction"
    assert preview["total_records"] == 5
    assert preview["submittable_count"] == 2
    assert preview["potential_duplicate_count"] == 0
    assert preview["error_count"] == 3
    assert preview["category_totals_minor"] == {"PE-FOOD": 1, "unknown": -120}
    assert preview["kind_counts"] == {
        "transaction": 5, "rule": 0, "precedent": 0, "report": 0, "note": 0}
    assert len(preview["unknown_fields"]) == 5
    assert preview["unknown_fields"][all_rows[0]["record_id"]] == [
        "account_id", "external_id", "platform"]
    assert preview["selected_record_ids"] == [row["record_id"] for row in all_rows]
    assert conn.total_changes == before_changes
    assert conn.execute("SELECT COUNT(*) FROM audit_record").fetchone()[0] == before_audit
    assert preview_import(conn, document_id=staged["document_id"]) == preview
    assert _readonly_snapshot(conn, tmp_path / "evidence") == before

    selected = preview_import(
        conn, document_id=staged["document_id"],
        record_ids=[all_rows[-1]["record_id"], all_rows[0]["record_id"]])
    assert selected["selected_record_ids"] == [
        all_rows[0]["record_id"], all_rows[-1]["record_id"]]
    assert selected["total_records"] == 2
    assert selected["preview_hash"] != preview["preview_hash"]
    run_payload = conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (staged["parse_run_id"],)).fetchone()[0]
    selected_rows = [all_rows[0], all_rows[-1]]
    hash_input = {
        "parse_run_id": staged["parse_run_id"],
        "result_payload_hash": hashlib.sha256(run_payload.encode()).hexdigest(),
        "selected": [{"record_id": row["record_id"],
                      "record_key": row["record_key"],
                      "payload_hash": row["payload_hash"]} for row in selected_rows],
    }
    expected = hashlib.sha256(json.dumps(
        hash_input, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()
    assert selected["preview_hash"] == expected
    assert conn.total_changes == before_changes
    assert _readonly_snapshot(conn, tmp_path / "evidence") == before


def test_preview_explicit_parser_never_mixes_runs(conn, tmp_path):
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.md_import import preview_import, replay_markdown

    first = _stage(conn, tmp_path)
    second = replay_markdown(
        conn, EvidenceStore(tmp_path / "evidence"),
        document_id=first["document_id"], parser_version="md-import-preview-2")
    active = preview_import(conn, document_id=first["document_id"])
    old = preview_import(
        conn, document_id=first["document_id"], parser_version="md-import-1.0")
    assert active["parse_run_id"] == second["parse_run_id"]
    assert old["parse_run_id"] == first["parse_run_id"]
    assert active["preview_hash"] != old["preview_hash"]
    assert {row["parse_run_id"] for row in active["records"]} == {
        second["parse_run_id"]}
    assert {row["parse_run_id"] for row in old["records"]} == {first["parse_run_id"]}


def test_local_imports_cli_stage_preview_replay(tmp_path):
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")

    def run(*args):
        completed = subprocess.run(
            [sys.executable, "-m", "bookkeeper.cli.main", *args],
            cwd=root, env=env, text=True, capture_output=True, timeout=30)
        assert completed.returncode == 0, completed.stdout + completed.stderr
        return json.loads(completed.stdout)

    db = tmp_path / "imports-cli.db"
    evidence = tmp_path / "imports-cli-evidence"
    staged = run(
        "imports", "stage", str(FIXTURES / "transaction_table.md"),
        "--db", str(db), "--evidence-root", str(evidence),
        "--source-id", "cli-history", "--platform", "alipay",
        "--account-id", "acc", "--storage-period", "2026-12",
        "--profile", "course")
    preview = run("imports", "preview", staged["document_id"], "--db", str(db))
    assert preview["total_records"] == 1
    assert preview["preview_hash"]
    replayed = run(
        "imports", "replay", staged["document_id"], "--db", str(db),
        "--evidence-root", str(evidence), "--parser-version", "md-import-cli-2")
    assert replayed["status"] == "succeeded"
    assert replayed["parse_run_id"] != staged["parse_run_id"]
    selected = run(
        "imports", "preview", staged["document_id"], "--db", str(db),
        "--parser-version", "md-import-1.0",
        "--record-id", preview["selected_record_ids"][0])
    assert selected["total_records"] == 1
