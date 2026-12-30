"""M6B Markdown local 父锚恢复与 initialization 批次隔离探针。"""
import hashlib
import json
from pathlib import Path

import pytest


FIXTURES = Path(__file__).resolve().parents[1] / "samples" / "md_import" / "fixtures"


def _saved_md(conn, store, batch_key="init-md-local"):
    from bookkeeper.services.batch import get_or_create_batch

    get_or_create_batch(conn, batch_key, "initialization", "2026-12")
    raw = (FIXTURES / "transaction_table.md").read_bytes()
    checkpoint = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,),
    ).fetchone()[0])
    checkpoint["m6_staging"] = {
        "document_id": "imd-local", "content_hash": hashlib.sha256(raw).hexdigest(),
        "kind": "markdown_staging_v1", "source_id": "history-md",
        "platform": "alipay", "account_id": "acc", "profile": "course",
    }
    conn.execute("UPDATE batch SET checkpoint=? WHERE batch_key=?",
                 (json.dumps(checkpoint), batch_key))
    local_key = f"{batch_key}-imd-local"
    evidence_id = store.save_local(
        conn, source_id="history-md", platform="alipay", account_id="acc",
        source_type="md_import", profile="course", local_key=local_key,
        storage_period="2026-12", parser_version="md-import-1.0",
        import_batch_key=batch_key,
        raw_bytes=raw, ext="md")
    return evidence_id, local_key


def test_md_local_orphan_with_initialization_parent_recovers(conn, tmp_path):
    from bookkeeper.evidence.store import EvidenceStore

    store = EvidenceStore(tmp_path / "evidence")
    evidence_id, _ = _saved_md(conn, store)
    conn.execute("DELETE FROM evidence WHERE evidence_id=?", (evidence_id,))
    report = store.recover_orphans(conn)
    assert report["recovered"] == [evidence_id]
    assert report["l4"] == []
    assert store.read(conn, evidence_id) == (FIXTURES / "transaction_table.md").read_bytes()
    assert store.recover_orphans(conn) == {
        "recovered": [], "l4": [], "skipped_shared": []}


@pytest.mark.parametrize("mode", ["missing_parent", "tampered_meta"])
def test_md_local_orphan_without_matching_parent_is_l4(conn, tmp_path, mode):
    from bookkeeper.evidence.store import EvidenceStore

    store = EvidenceStore(tmp_path / "evidence")
    evidence_id, local_key = _saved_md(conn, store)
    conn.execute("DELETE FROM evidence WHERE evidence_id=?", (evidence_id,))
    meta_path = next(store.root.rglob(f"local-{local_key}.meta.json"))
    if mode == "missing_parent":
        conn.execute("DELETE FROM batch WHERE batch_key='init-md-local'")
    else:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["account_id"] = "tampered-account"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
    report = store.recover_orphans(conn)
    assert report["recovered"] == []
    assert any(item["reason"] == "local_parent_inconsistent" for item in report["l4"])
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 0


def test_bad_md_meta_does_not_block_valid_recovery(conn, tmp_path):
    from bookkeeper.evidence.store import EvidenceStore

    store = EvidenceStore(tmp_path / "evidence")
    evidence_id, _ = _saved_md(conn, store)
    directory = next(store.root.rglob("local-init-md-local-imd-local.meta.json")).parent
    (directory / "local-broken.meta.json").write_bytes(b"\xffnot-json")
    conn.execute("DELETE FROM evidence WHERE evidence_id=?", (evidence_id,))
    report = store.recover_orphans(conn)
    assert report["recovered"] == [evidence_id]
    assert any(item["reason"] == "local_meta_inconsistent" for item in report["l4"])


def test_run_batch_rejects_initialization_before_collecting(conn):
    from bookkeeper.services.batch import get_or_create_batch, run_batch

    class ExplodingContext:
        @property
        def sources(self):
            raise AssertionError("initialization 不得进入普通采集")

    with pytest.raises(ValueError, match="initialization"):
        run_batch(conn, "init-new", None, trigger_type="initialization",
                  context=ExplodingContext())
    assert conn.execute("SELECT COUNT(*) FROM batch WHERE batch_key='init-new'"
                        ).fetchone()[0] == 0
    get_or_create_batch(conn, "init-existing", "initialization")
    with pytest.raises(ValueError, match="initialization"):
        run_batch(conn, "init-existing", None, context=ExplodingContext())
