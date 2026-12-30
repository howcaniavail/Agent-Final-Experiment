"""M6B 独立审查不通过后的最小整改永久对抗探针。"""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.storage import connect, migrate


FIXTURES = Path(__file__).resolve().parents[1] / "samples" / "md_import" / "fixtures"


def _stage_options(**overrides):
    options = {
        "source_id": "history-md",
        "platform": "alipay",
        "account_id": "acc-history",
        "profile": "course",
        "storage_period": "2026-12",
    }
    options.update(overrides)
    return options


def _run_two_calls(db, call):
    barrier = threading.Barrier(2)

    def worker():
        conn = connect(db)
        try:
            barrier.wait(timeout=10)
            return call(conn)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker) for _ in range(2)]
        return [future.result(timeout=20) for future in futures]


def _assert_single_staging_graph(db, store: EvidenceStore, results):
    assert all(result["status"] == "succeeded" for result in results)
    assert sorted(result["reused"] for result in results) == [False, True]
    assert len({result["document_id"] for result in results}) == 1
    assert len({result["evidence_id"] for result in results}) == 1
    assert len({result["parse_run_id"] for result in results}) == 1
    conn = connect(db)
    try:
        for table in ("import_document", "parse_run", "import_record", "evidence"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
    finally:
        conn.close()
    assert len(list(store.root.rglob("*.meta.json"))) == 1
    assert len(list(store.root.rglob("*.md"))) == 1


@pytest.mark.parametrize("preexisting_parent", [False, True])
def test_concurrent_stage_serializes_before_batch_with_or_without_parent(
        tmp_path, preexisting_parent):
    from bookkeeper.services.md_import import _identity, stage_markdown

    db = tmp_path / "concurrent-stage.db"
    store = EvidenceStore(tmp_path / "evidence")
    source = FIXTURES / "transaction_table.md"
    raw = source.read_bytes()
    options = _stage_options()
    if preexisting_parent:
        from bookkeeper.services.batch import get_or_create_batch

        setup = connect(db)
        migrate(setup)
        document_id, batch_key, _ = _identity(
            options["source_id"], options["platform"], options["account_id"],
            options["profile"], raw)
        get_or_create_batch(setup, batch_key, "initialization", "2026-12")
        checkpoint = json.loads(setup.execute(
            "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,),
        ).fetchone()[0])
        checkpoint["m6_staging"] = {
            "document_id": document_id,
            "content_hash": __import__("hashlib").sha256(raw).hexdigest(),
            "kind": "markdown_staging_v1",
            "source_id": options["source_id"],
            "platform": options["platform"],
            "account_id": options["account_id"],
            "profile": options["profile"],
        }
        setup.execute(
            "UPDATE batch SET checkpoint=? WHERE batch_key=?",
            (json.dumps(checkpoint), batch_key))
        setup.close()
    else:
        setup = connect(db)
        migrate(setup)
        setup.close()

    results = _run_two_calls(
        db, lambda conn: stage_markdown(conn, store, source, **options))

    _assert_single_staging_graph(db, store, results)


def test_concurrent_stage_across_storage_periods_keeps_one_evidence(tmp_path):
    from bookkeeper.services.md_import import stage_markdown

    db = tmp_path / "concurrent-periods.db"
    store = EvidenceStore(tmp_path / "evidence")
    source = FIXTURES / "transaction_table.md"
    setup = connect(db)
    migrate(setup)
    setup.close()
    periods = iter(("2026-12", "2027-01"))

    results = _run_two_calls(
        db,
        lambda conn: stage_markdown(
            conn, store, source,
            **_stage_options(storage_period=next(periods))))

    _assert_single_staging_graph(db, store, results)


def test_concurrent_same_version_replay_reuses_committed_terminal_run(tmp_path):
    from bookkeeper.services.md_import import replay_markdown, stage_markdown

    db = tmp_path / "concurrent-replay.db"
    store = EvidenceStore(tmp_path / "evidence")
    setup = connect(db)
    migrate(setup)
    staged = stage_markdown(
        setup, store, FIXTURES / "transaction_table.md", **_stage_options())
    setup.close()

    results = _run_two_calls(
        db,
        lambda conn: replay_markdown(
            conn, store, document_id=staged["document_id"],
            parser_version="md-import-concurrent-replay"))

    assert all(result["status"] == "succeeded" for result in results)
    assert sorted(result["reused"] for result in results) == [False, True]
    assert len({result["parse_run_id"] for result in results}) == 1
    conn = connect(db)
    try:
        for table, expected in (("import_document", 1), ("evidence", 1),
                                ("parse_run", 2), ("import_record", 2)):
            assert conn.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0] == expected
        assert conn.execute(
            "SELECT active_parse_run_id FROM import_document WHERE document_id=?",
            (staged["document_id"],)).fetchone()[0] == results[0]["parse_run_id"]
    finally:
        conn.close()
    assert len(list(store.root.rglob("*.meta.json"))) == 1
    assert len(list(store.root.rglob("*.md"))) == 1


@pytest.mark.parametrize("operation", ["stage", "replay"])
def test_public_entries_never_commit_or_nest_caller_transaction(
        conn, tmp_path, operation):
    from bookkeeper.services.md_import import replay_markdown, stage_markdown

    store = EvidenceStore(tmp_path / "evidence")
    source = FIXTURES / "transaction_table.md"
    staged = None
    if operation == "replay":
        staged = stage_markdown(conn, store, source, **_stage_options())
    conn.execute("BEGIN IMMEDIATE")
    if operation == "stage":
        stage_markdown(conn, store, source, **_stage_options())
    else:
        replay_markdown(
            conn, store, document_id=staged["document_id"],
            parser_version="md-import-caller-transaction")
    assert conn.in_transaction is True
    conn.execute("ROLLBACK")
    assert conn.in_transaction is False
    if operation == "stage":
        assert conn.execute(
            "SELECT COUNT(*) FROM import_document").fetchone()[0] == 0
    else:
        assert conn.execute("SELECT COUNT(*) FROM parse_run").fetchone()[0] == 1
        assert conn.execute(
            "SELECT active_parse_run_id FROM import_document WHERE document_id=?",
            (staged["document_id"],)).fetchone()[0] == staged["parse_run_id"]


@pytest.mark.parametrize("document_exists", [True, False])
def test_md_meta_evidence_id_must_match_document_or_checkpoint(
        conn, tmp_path, document_exists):
    from bookkeeper.services.md_import import stage_markdown

    store = EvidenceStore(tmp_path / "evidence")
    staged = stage_markdown(
        conn, store, FIXTURES / "transaction_table.md", **_stage_options())
    conn.execute("PRAGMA foreign_keys=OFF")
    if not document_exists:
        conn.execute(
            "DELETE FROM import_document WHERE document_id=?",
            (staged["document_id"],))
    conn.execute("DELETE FROM evidence WHERE evidence_id=?", (staged["evidence_id"],))
    conn.execute("PRAGMA foreign_keys=ON")
    meta_path = next(store.root.rglob("*.meta.json"))
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["evidence_id"] = "evi-forged-second-id"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    before_evidence = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
    before_recovery_audits = conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='recover_orphan'"
    ).fetchone()[0]

    report = store.recover_orphans(conn)

    assert report["recovered"] == []
    assert any(item.get("meta") == str(meta_path)
               and item["reason"] == "local_parent_inconsistent"
               for item in report["l4"])
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == before_evidence
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='recover_orphan'"
    ).fetchone()[0] == before_recovery_audits
    assert conn.execute(
        "SELECT COUNT(*) FROM import_document WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0] == int(document_exists)


@pytest.mark.parametrize("field", ["secondary", "resolution", "condition_groups"])
def test_unsupported_rule_fields_are_explicit_error_not_simplified_parsed(
        conn, tmp_path, field):
    from bookkeeper.services.md_import import stage_markdown

    source = tmp_path / f"rule-{field}.md"
    source.write_text(
        (FIXTURES / "rule_draft.md").read_text(encoding="utf-8")
        + f"{field}：不得静默忽略\nanother_extension：同样不支持\n",
        encoding="utf-8")

    staged = stage_markdown(conn, store=EvidenceStore(tmp_path / "evidence"),
                            path=source, **_stage_options())

    assert staged["status"] == "succeeded"
    row = conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=?",
        (staged["parse_run_id"],)).fetchone()
    assert row["parse_status"] == "error"
    assert row["error_code"] == "unsupported_rule_semantics"
    assert f"{field}：不得静默忽略" in row["raw_text"]
    assert "another_extension：同样不支持" in row["raw_text"]
    payload = json.loads(row["payload_json"])
    assert payload["unsupported_fields"] == sorted([field, "another_extension"])
    assert payload["rule_id"] == "MD-RULE-001"
    assert payload["priority"] == 120
    assert payload["target_category_id"] == "PE-BOOK"
    assert payload["effective_start"] == "2026-01-01"
    assert payload["effective_end"] == "2026-12-31"
