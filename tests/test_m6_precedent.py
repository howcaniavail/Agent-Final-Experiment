"""M6C 历史先例显式审核探针。"""
import json
from pathlib import Path

import pytest

from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.initialization import confirm_imported_precedent
from bookkeeper.services.md_import import preview_import, stage_markdown


FIXTURE = Path(__file__).resolve().parents[1] / "samples" / "md_import" / "fixtures" / "precedent_draft.md"


def _stage_precedent(conn, tmp_path, name, *, target="CO-FOOD",
                     merchant="合成商户"):
    path = tmp_path / f"{name}.md"
    path.write_text(FIXTURE.read_text(encoding="utf-8")
                    .replace("PE-FOOD", target)
                    .replace("合成商户", merchant), encoding="utf-8")
    staged = stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path,
        source_id=f"precedent-{name}", platform="md_import", account_id="history",
        profile="course", storage_period="2026-12")
    record_id = conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[record_id])
    return staged, record_id, preview["preview_hash"]


def _confirm(conn, registry, record_id, preview_hash, **overrides):
    params = {
        "profile": "course", "confirmed_by": "审核人", "reason": "确认历史先例",
        "scope": "scenario", "target_category_id": "CO-FOOD",
        "context": {"merchant": "合成商户", "platform": "alipay"},
        "origin_period": "2026-01", "effective_start": "2026-01-01",
        "effective_end": "2026-12-31",
    }
    params.update(overrides)
    return confirm_imported_precedent(
        conn, registry, record_id=record_id, preview_hash=preview_hash, **params)


def test_scenario_confirmation_creates_real_resolved_review_and_is_idempotent(
        conn, tmp_path, course_registry):
    _, record_id, preview_hash = _stage_precedent(conn, tmp_path, "scenario")

    first = _confirm(conn, course_registry, record_id, preview_hash)
    second = _confirm(conn, course_registry, record_id, preview_hash)

    assert first["status"] == "active"
    assert second["status"] == "reused"
    assert second["precedent_id"] == first["precedent_id"]
    precedent = conn.execute(
        "SELECT * FROM classification_precedent WHERE precedent_id=?",
        (first["precedent_id"],)).fetchone()
    assert precedent["scope"] == "scenario"
    assert precedent["event_id"] is None
    assert json.loads(precedent["context_json"]) == {
        "merchant": "合成商户", "platform": "alipay"}
    assert precedent["context_fingerprint"]
    assert precedent["source_answer_version"] == 1
    review = conn.execute(
        "SELECT * FROM issue WHERE issue_id=?", (precedent["source_issue_id"],)
    ).fetchone()
    assert review["issue_type"] == "import_precedent_review"
    assert review["status"] == "resolved"
    assert review["origin_period"] == "2026-01"
    assert review["attempt_count"] == review["no_progress_count"] == 0
    resolution = json.loads(review["resolution"])
    assert resolution["source_record_id"] == record_id
    assert resolution["confirmed_by"] == "审核人"
    assert resolution["original_draft"]["status"] == "draft"
    assert conn.execute(
        "SELECT COUNT(*) FROM classification_precedent").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM issue WHERE issue_type='import_precedent_review'"
    ).fetchone()[0] == 1

    with pytest.raises(ValueError, match="precedent_source_confirmation_conflict"):
        _confirm(conn, course_registry, record_id, preview_hash,
                 target_category_id="CO-DAILY")
    assert conn.execute(
        "SELECT COUNT(*) FROM classification_precedent").fetchone()[0] == 1


def test_single_event_confirmation_uses_event_period_and_never_auto_retires(
        conn, tmp_path, course_registry):
    from test_m6_vertical import _source_target
    from bookkeeper.services.reconcile import process_observations

    observation_id = _source_target(conn, record_id="precedent-event-1", normalized={
        "merchant": "合成商户", "product": "食材",
        "paid_at": "2026-11-02T10:00:00+08:00", "paid_amount_minor": 1234,
        "consumption_kind": "ordinary_consumption"})
    event_id = process_observations(conn, observation_ids=[observation_id])[0]
    _, first_id, first_hash = _stage_precedent(conn, tmp_path, "single-1")
    created = _confirm(
        conn, course_registry, first_id, first_hash, scope="single_event",
        event_id=event_id, context=None, origin_period=None)

    precedent = conn.execute(
        "SELECT * FROM classification_precedent WHERE precedent_id=?",
        (created["precedent_id"],)).fetchone()
    assert precedent["event_id"] == event_id
    assert precedent["context_json"] is None
    assert precedent["context_fingerprint"] is None
    review = conn.execute(
        "SELECT origin_period FROM issue WHERE issue_id=?",
        (precedent["source_issue_id"],)).fetchone()
    assert review[0] == "2026-11"

    _, second_id, second_hash = _stage_precedent(
        conn, tmp_path, "single-2", target="CO-DAILY")
    conflict = _confirm(
        conn, course_registry, second_id, second_hash, scope="single_event",
        event_id=event_id, context=None, origin_period=None,
        target_category_id="CO-DAILY")

    assert conflict["status"] == "precedent_conflict"
    assert tuple(conn.execute(
        "SELECT status,target_category_id FROM classification_precedent"
        " WHERE precedent_id=?", (created["precedent_id"],)).fetchone()) \
        == ("active", "CO-FOOD")
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_id=?", (conflict["issue_id"],)
    ).fetchone()
    assert issue["issue_type"] == "precedent_conflict"
    assert issue["status"] == "open"
    assert conn.execute(
        "SELECT COUNT(*) FROM classification_precedent").fetchone()[0] == 1


def test_scenario_multi_target_confirmation_enters_precedent_conflict(
        conn, tmp_path, course_registry):
    _, first_id, first_hash = _stage_precedent(conn, tmp_path, "scenario-ok")
    _confirm(conn, course_registry, first_id, first_hash)
    _, second_id, second_hash = _stage_precedent(
        conn, tmp_path, "scenario-conflict", target="CO-DAILY")

    conflict = _confirm(
        conn, course_registry, second_id, second_hash,
        target_category_id="CO-DAILY")

    assert conflict["status"] == "precedent_conflict"
    assert conn.execute(
        "SELECT COUNT(*) FROM classification_precedent").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM issue WHERE issue_type='precedent_conflict'"
        " AND status='open'").fetchone()[0] == 1



def test_cross_profile_precedent_confirmation_is_rejected_without_writes(
        conn, tmp_path, course_registry, personal_registry):
    _, record_id, preview_hash = _stage_precedent(
        conn, tmp_path, "course-precedent")
    before = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("classification_precedent", "issue", "audit_record")
    }

    with pytest.raises(ValueError, match="import_profile_mismatch"):
        _confirm(
            conn, personal_registry, record_id, preview_hash,
            profile="personal", target_category_id="PE-FOOD")

    assert {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in before
    } == before
    saved = conn.execute(
        "SELECT commit_status FROM import_record WHERE record_id=?",
        (record_id,)).fetchone()
    assert saved[0] == "uncommitted"
