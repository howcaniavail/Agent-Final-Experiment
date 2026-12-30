"""综合复审 R1/R2/R3/R4 的最终永久对抗探针。"""
from __future__ import annotations

import calendar
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from bookkeeper.evidence.store import EvidenceIntegrityError, EvidenceStore
from bookkeeper.services.initialization import (
    establish_initialization_baseline,
    reconcile_imported_report,
    validate_initialization_baseline,
)
from bookkeeper.services.interaction import answer_issue, deliver_interaction_pack
from bookkeeper.services.md_import import preview_import, stage_markdown
from bookkeeper.services.reports import save_report_snapshot
from bookkeeper.services.vision import ingest_image
from bookkeeper.storage import connect, migrate


ROOT = Path(__file__).resolve().parents[1]
VISION_FIXTURE = ROOT / "samples" / "vision" / "fixtures" / "fixed.png"
REPORT_FIXTURE = ROOT / "samples" / "md_import" / "fixtures" / "monthly_report.md"
MD_TEXT = """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 最终复审商户 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | final-r1 |
"""


def _retry_local(conn, store, path, kind):
    if kind == "md":
        return stage_markdown(
            conn, store, path, source_id="final-md", platform="md_import",
            account_id="history", profile="course", storage_period="2026-12")
    return ingest_image(
        conn, store, raw_bytes=VISION_FIXTURE.read_bytes(), source_id="final-image",
        platform="alipay", account_id="acc-1", profile="course",
        storage_period="2026-12", ext="png", auto_attempt=False)


def _crash_local(db, evidence_root, path, kind, window):
    program = """
import os
from pathlib import Path
from bookkeeper.evidence import store as store_module
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.md_import import stage_markdown
from bookkeeper.services.vision import ingest_image
from bookkeeper.storage import connect

store = EvidenceStore(%r)
window = %r
if window == 'after_meta':
    original_replace = store_module.os.replace
    def replace(src, dst):
        original_replace(src, dst)
        if str(dst).endswith('.meta.json'):
            os._exit(23)
    store_module.os.replace = replace
elif window == 'before_evidence':
    def crash(*args, **kwargs):
        os._exit(24)
    store._insert_local_evidence = crash
else:
    original_save = store.save_local
    def save(*args, **kwargs):
        original_save(*args, **kwargs)
        os._exit(25)
    store.save_local = save
conn = connect(%r)
if %r == 'md':
    stage_markdown(conn, store, Path(%r), source_id='final-md', platform='md_import',
                   account_id='history', profile='course', storage_period='2026-12')
else:
    raw = open(%r, 'rb').read()
    ingest_image(conn, store, raw_bytes=raw, source_id='final-image',
                 platform='alipay', account_id='acc-1', profile='course',
                 storage_period='2026-12', ext='png', auto_attempt=False)
""" % (str(evidence_root), window, str(db), kind, str(path),
       str(VISION_FIXTURE))
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(
        [sys.executable, "-c", program], cwd=ROOT, env=env,
        text=True, capture_output=True, timeout=30)


def _expected_local_id(meta):
    basis = f"{meta['local_key']}|{meta['content_hash']}"
    return "evi-local-" + hashlib.sha256(basis.encode()).hexdigest()[:32]


def _checkpoint_evidence(conn, batch_key):
    row = conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)).fetchone()
    if row is None:
        return None
    return json.loads(row[0] or "{}").get("m6_staging", {}).get("evidence_id")


@pytest.mark.parametrize("kind", ["md", "screenshot"])
@pytest.mark.parametrize("window", ["after_meta", "before_evidence", "before_document"])
def test_real_process_crash_retries_and_recovers_one_deterministic_local_evidence(
        tmp_path, kind, window):
    db = tmp_path / "crash.db"
    evidence_root = tmp_path / "evidence"
    path = tmp_path / "crash.md"
    path.write_text(MD_TEXT, encoding="utf-8")
    setup = connect(db)
    migrate(setup)
    setup.close()
    crashed = _crash_local(db, evidence_root, path, kind, window)
    assert crashed.returncode == {
        "after_meta": 23, "before_evidence": 24, "before_document": 25,
    }[window], crashed.stdout + crashed.stderr

    conn = connect(db)
    store = EvidenceStore(evidence_root)
    metas = list(evidence_root.rglob("*.meta.json"))
    assert len(metas) == 1
    meta_path = metas[0]
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    expected = _expected_local_id(meta)
    assert meta["evidence_id"] == expected
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 0

    recovered = _retry_local(conn, store, path, kind)
    assert recovered["evidence_id"] == expected
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM evidence WHERE evidence_id=?", (expected,)
    ).fetchone()[0] == 1
    if kind == "md":
        assert conn.execute("SELECT COUNT(*) FROM import_document").fetchone()[0] == 1
    else:
        assert conn.execute("SELECT COUNT(*) FROM visual_asset").fetchone()[0] == 1

    # 保留真实持久化父锚，只移除索引，显式 recover 也必须收敛到同一 ID。
    conn.execute("PRAGMA foreign_keys=OFF")
    if kind == "screenshot":
        conn.execute("UPDATE visual_asset SET canonical_evidence_id=NULL")
    conn.execute("DELETE FROM evidence")
    conn.execute("PRAGMA foreign_keys=ON")
    report = store.recover_orphans(conn)
    assert report["recovered"] == [expected]
    assert conn.execute(
        "SELECT evidence_id FROM evidence").fetchone()[0] == expected
    assert len(list(evidence_root.rglob("*.meta.json"))) == 1
    if kind == "md":
        batch_key = conn.execute(
            "SELECT init_batch_key FROM import_document").fetchone()[0]
        assert _checkpoint_evidence(conn, batch_key) == expected
    else:
        assert conn.execute(
            "SELECT canonical_evidence_id FROM visual_asset").fetchone()[0] == expected
    conn.close()


def _tamper_meta(evidence_root):
    meta_path = next(evidence_root.rglob("*.meta.json"))
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    expected = _expected_local_id(meta)
    forged = "evi-" + "f" * 32
    assert forged != expected
    meta["evidence_id"] = forged
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return meta_path, forged


@pytest.mark.parametrize("kind", ["md", "screenshot"])
def test_tampered_null_parent_binding_is_rejected_by_direct_retry(tmp_path, kind):
    db = tmp_path / "tampered-retry.db"
    evidence_root = tmp_path / "evidence"
    path = tmp_path / "tampered.md"
    path.write_text(MD_TEXT, encoding="utf-8")
    setup = connect(db)
    migrate(setup)
    setup.close()
    assert _crash_local(
        db, evidence_root, path, kind, "before_evidence").returncode == 24
    _meta_path, forged = _tamper_meta(evidence_root)
    conn = connect(db)
    store = EvidenceStore(evidence_root)

    with pytest.raises(EvidenceIntegrityError):
        _retry_local(conn, store, path, kind)

    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM evidence WHERE evidence_id=?", (forged,)
    ).fetchone()[0] == 0
    if kind == "md":
        assert conn.execute("SELECT COUNT(*) FROM import_document").fetchone()[0] == 0
        assert not conn.execute(
            "SELECT checkpoint FROM batch WHERE checkpoint LIKE '%\"evidence_id\":%'"
        ).fetchone()
    else:
        assert conn.execute("SELECT COUNT(*) FROM visual_asset").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize("kind", ["md", "screenshot"])
def test_tampered_null_parent_binding_is_l4_without_recover_write(tmp_path, kind):
    db = tmp_path / "tampered-recover.db"
    evidence_root = tmp_path / "evidence"
    path = tmp_path / "tampered.md"
    path.write_text(MD_TEXT, encoding="utf-8")
    setup = connect(db)
    migrate(setup)
    setup.close()
    assert _crash_local(
        db, evidence_root, path, kind, "before_evidence").returncode == 24
    conn = connect(db)
    store = EvidenceStore(evidence_root)
    legitimate = _retry_local(conn, store, path, kind)

    # 构造题目指定的 checkpoint/canonical=NULL 且 document/evidence 缺失窗口。
    conn.execute("PRAGMA foreign_keys=OFF")
    if kind == "md":
        batch_key = conn.execute(
            "SELECT init_batch_key FROM import_document").fetchone()[0]
        conn.execute("DELETE FROM import_document")
        checkpoint = json.loads(conn.execute(
            "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
        ).fetchone()[0])
        checkpoint["m6_staging"]["evidence_id"] = None
        conn.execute(
            "UPDATE batch SET checkpoint=? WHERE batch_key=?",
            (json.dumps(checkpoint), batch_key))
    else:
        batch_key = None
        conn.execute("UPDATE visual_asset SET canonical_evidence_id=NULL")
    conn.execute("DELETE FROM evidence")
    conn.execute("PRAGMA foreign_keys=ON")
    meta_path, forged = _tamper_meta(evidence_root)
    before_recover_audits = conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='recover_orphan'"
    ).fetchone()[0]

    report = store.recover_orphans(conn)

    assert report["recovered"] == []
    assert any(item.get("meta") == str(meta_path)
               and item["reason"] == "local_parent_inconsistent"
               for item in report["l4"])
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='recover_orphan'"
    ).fetchone()[0] == before_recover_audits
    assert conn.execute(
        "SELECT COUNT(*) FROM evidence WHERE evidence_id=?", (forged,)
    ).fetchone()[0] == 0
    if kind == "md":
        assert _checkpoint_evidence(conn, batch_key) is None
    else:
        assert conn.execute(
            "SELECT canonical_evidence_id FROM visual_asset").fetchone()[0] is None
    assert legitimate["evidence_id"] != forged
    conn.close()


def _next_month(period):
    year, month = (int(value) for value in period.split("-"))
    return f"{year + int(month == 12):04d}-{1 if month == 12 else month + 1:02d}"


def _stage_report(conn, tmp_path, name, source_id, *, period="2026-01",
                  total="1,234.56", profile="course"):
    text = REPORT_FIXTURE.read_text(encoding="utf-8")
    text = (text.replace("2026-01", period).replace("1,234.56", total)
            .replace("profile：course", f"profile：{profile}"))
    path = tmp_path / f"{name}.md"
    path.write_text(text, encoding="utf-8")
    staged = stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path, source_id=source_id,
        platform="alipay", account_id="history", profile=profile,
        storage_period=period)
    row = conn.execute(
        "SELECT * FROM import_record WHERE document_id=?", (staged["document_id"],)
    ).fetchone()
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[row["record_id"]])
    return staged, row, preview["preview_hash"]


def _establish_report_baseline(conn, registry, tmp_path, name, source_id, *,
                               period="2026-01", total="1,234.56", profile="course"):
    staged, row, preview_hash = _stage_report(
        conn, tmp_path, name, source_id, period=period, total=total, profile=profile)
    reconciled = reconcile_imported_report(
        conn, registry, record_id=row["record_id"],
        preview_hash=preview_hash, profile=profile)
    assert reconciled["status"] in {"matched", "unverified_external"}
    last_day = calendar.monthrange(*(int(value) for value in period.split("-")))[1]
    batch_key = conn.execute(
        "SELECT init_batch_key FROM import_document WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    baseline = establish_initialization_baseline(
        conn, registry, batch_key=batch_key, profile=profile,
        cutover_date=f"{_next_month(period)}-01",
        history_range={"start": f"{period}-01", "end": f"{period}-{last_day:02d}"},
        known_coverage_gaps=[], imported_ranges=[], excluded_history_ranges=[],
        verified_record_ids=[row["record_id"]],
        verified_parse_run_ids=[row["parse_run_id"]], source_scope=[source_id])
    assert baseline["status"] == "established"
    return staged, row, preview_hash, baseline


def _snapshot(conn, registry, period, total, profile="course"):
    return save_report_snapshot(
        conn, registry, period=period, report_kind="monthly",
        version="sealed_original",
        payload={"report_kind": "monthly", "period": period, "profile": profile,
                 "totals": {"net_expense_minor": total}})


def _immutable_baseline(conn, baseline_id):
    return tuple(conn.execute(
        "SELECT payload_json,payload_hash,verification_json"
        " FROM initialization_baseline WHERE baseline_id=?", (baseline_id,)
    ).fetchone())


def test_report_conflict_immediately_blocks_only_matching_established_baselines(
        conn, tmp_path, course_registry, personal_registry):
    _snapshot(conn, course_registry, "2026-01", 123456)
    _snapshot(conn, course_registry, "2026-02", 123456)
    target = _establish_report_baseline(
        conn, course_registry, tmp_path, "target-matched", "source-target")
    other_source = _establish_report_baseline(
        conn, course_registry, tmp_path, "other-source", "source-other")
    other_period = _establish_report_baseline(
        conn, course_registry, tmp_path, "other-period", "source-target",
        period="2026-02")
    other_profile = _establish_report_baseline(
        conn, personal_registry, tmp_path, "other-profile", "source-target",
        profile="personal")
    baseline_ids = [target[3]["baseline_id"], other_source[3]["baseline_id"],
                    other_period[3]["baseline_id"], other_profile[3]["baseline_id"]]
    before = {baseline_id: _immutable_baseline(conn, baseline_id)
              for baseline_id in baseline_ids}

    conflict_staged, conflict_row, conflict_hash = _stage_report(
        conn, tmp_path, "second-matched", "source-target")
    changed = json.loads(conflict_row["payload_json"])
    changed["external_total_minor"] = 999
    from bookkeeper.services.parsers.markdown_import import content_hash
    conn.execute(
        "UPDATE import_record SET payload_json=?,payload_hash=? WHERE record_id=?",
        (json.dumps(changed, ensure_ascii=False), content_hash(changed),
         conflict_row["record_id"]))
    run = conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (conflict_row["parse_run_id"],)).fetchone()
    result_payload = json.loads(run["result_payload"])
    result_payload["records"][0]["payload"] = changed
    result_payload["records"][0]["payload_hash"] = content_hash(changed)
    conn.execute(
        "UPDATE parse_run SET result_payload=? WHERE parse_run_id=?",
        (json.dumps(result_payload, ensure_ascii=False), conflict_row["parse_run_id"]))
    changed_preview = preview_import(
        conn, document_id=conflict_staged["document_id"],
        record_ids=[conflict_row["record_id"]])

    conflict = reconcile_imported_report(
        conn, course_registry, record_id=conflict_row["record_id"],
        preview_hash=changed_preview["preview_hash"], profile="course")

    assert conflict["status"] == "conflict"
    statuses = dict(conn.execute(
        "SELECT baseline_id,status FROM initialization_baseline").fetchall())
    assert statuses[target[3]["baseline_id"]] == "blocked"
    for other in (other_source, other_period, other_profile):
        assert statuses[other[3]["baseline_id"]] == "established"
    assert _immutable_baseline(conn, target[3]["baseline_id"]) == before[
        target[3]["baseline_id"]]
    blocked = conn.execute(
        "SELECT blocking_reason FROM initialization_baseline WHERE baseline_id=?",
        (target[3]["baseline_id"],)).fetchone()[0]
    assert "external_report_conflict" in blocked
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='initialization_baseline'"
        " AND batch_id=? AND result LIKE '%blocked%'",
        (target[3]["batch_key"],)).fetchone()[0] >= 1
    validated = validate_initialization_baseline(
        conn, course_registry, baseline_id=target[3]["baseline_id"])
    assert validated["status"] == "blocked" and validated["reused"] is True


def _cli(db, *args):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(
        [sys.executable, "-m", "bookkeeper.cli.main", *args, "--db", str(db)],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=30)


def test_real_cli_report_conflict_automatically_blocks_baseline_byte_immutably(
        tmp_path, course_registry):
    db = tmp_path / "cli-conflict.db"
    conn = connect(db)
    migrate(conn)
    _snapshot(conn, course_registry, "2026-01", 123456)
    target = _establish_report_baseline(
        conn, course_registry, tmp_path, "cli-target", "cli-source")
    other = _establish_report_baseline(
        conn, course_registry, tmp_path, "cli-other", "cli-other-source")
    conflict_staged, conflict_row, conflict_hash = _stage_report(
        conn, tmp_path, "cli-conflict", "cli-source", total="9.99")
    before = _immutable_baseline(conn, target[3]["baseline_id"])
    conn.close()

    completed = _cli(
        db, "imports", "reconcile-report", conflict_row["record_id"],
        "--preview-hash", conflict_hash, "--profile", "course")

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert json.loads(completed.stdout)["status"] == "conflict"
    check = sqlite3.connect(db)
    check.row_factory = sqlite3.Row
    statuses = dict(check.execute(
        "SELECT baseline_id,status FROM initialization_baseline").fetchall())
    assert statuses[target[3]["baseline_id"]] == "blocked"
    assert statuses[other[3]["baseline_id"]] == "established"
    assert tuple(check.execute(
        "SELECT payload_json,payload_hash,verification_json"
        " FROM initialization_baseline WHERE baseline_id=?",
        (target[3]["baseline_id"],)).fetchone()) == before
    check.close()


def test_field_dictionary_describes_implemented_m6_contracts():
    text = (ROOT / "spec" / "field_dictionary.yaml").read_text(encoding="utf-8")
    for outdated in (
            "M6A 仅建表，不实现 MD 业务", "M6A 不实现业务",
            "M6A 不实现激活业务", "M6B/M6C 仅随 0005 登记结构，不代表业务已实现",
            "M6A 不实现 MD stage"):
        assert outdated not in text
    assert "M6A/B/C 已实现契约" in text


def _multi_batch_issue(conn, registry, tmp_path, name):
    from test_m6_review_rules_vision import (
        _activate_course_rule, _freeze_empty_manifest, _pending_amount_issue,
    )
    from bookkeeper.services.batch import get_or_create_batch

    first = f"{name}-first"
    second = f"{name}-second"
    issue_id, event_id = _pending_amount_issue(
        conn, registry, name, batch=first)
    _freeze_empty_manifest(conn, registry, first)
    get_or_create_batch(conn, second, "weekly", "2026-06")
    deliver_interaction_pack(conn, batch_key=second, registry=registry)
    unrelated = f"{name}-unrelated"
    get_or_create_batch(conn, unrelated, "weekly", "2026-06")
    _activate_course_rule(
        conn, tmp_path, registry, f"{name}-new-rule",
        merchant=f"回答商户{name}", target="CO-DAILY")
    return issue_id, event_id, first, second, unrelated


def _guard_rows(db_or_conn, issue_id, event_id, unrelated):
    owns = not isinstance(db_or_conn, sqlite3.Connection)
    conn = sqlite3.connect(db_or_conn) if owns else db_or_conn
    conn.row_factory = sqlite3.Row
    rows = (
        tuple(conn.execute("SELECT * FROM issue WHERE issue_id=?", (issue_id,)).fetchone()),
        tuple(conn.execute(
            "SELECT * FROM economic_event WHERE event_id=?", (event_id,)).fetchone()),
        conn.execute("SELECT COUNT(*) FROM audit_record").fetchone()[0],
        conn.execute("SELECT checkpoint FROM batch WHERE batch_key=?", (unrelated,)
                     ).fetchone()[0],
    )
    if owns:
        conn.close()
    return rows


def test_cli_explicit_delivered_batch_freezes_and_uses_its_manifest(
        tmp_path, course_registry):
    db = tmp_path / "cli-answer-batch.db"
    conn = connect(db)
    migrate(conn)
    issue_id, event_id, _first, second, _unrelated = _multi_batch_issue(
        conn, course_registry, tmp_path, "cli-selected")
    conn.close()

    completed = _cli(
        db, "issues", "answer", issue_id, "--amount", "1234",
        "--profile", "course", "--batch-key", second)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    check = connect(db)
    checkpoint = json.loads(check.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (second,)).fetchone()[0])
    frozen_hash = checkpoint["imported_ruleset_manifest"]["ruleset_hash"]
    context = check.execute(
        "SELECT decision FROM audit_record WHERE action='answer_issue'"
        " AND result='ruleset_context' AND issue_id=?", (issue_id,)).fetchone()[0]
    assert json.loads(context)["ruleset_hash"] == frozen_hash
    assert check.execute(
        "SELECT category_id FROM economic_event WHERE event_id=?", (event_id,)
    ).fetchone()[0] == "CO-DAILY"
    check.close()


def test_service_unrelated_batch_is_rejected_with_zero_writes(
        conn, tmp_path, course_registry):
    issue_id, event_id, _first, _second, unrelated = _multi_batch_issue(
        conn, course_registry, tmp_path, "service-unrelated")
    before = _guard_rows(conn, issue_id, event_id, unrelated)

    with pytest.raises(ValueError, match="issue_not_in_batch"):
        answer_issue(
            conn, course_registry, issue_id, amount_minor=1234,
            batch_key=unrelated)

    assert _guard_rows(conn, issue_id, event_id, unrelated) == before


def test_cli_omitted_batch_with_multiple_deliveries_fails_without_state_change(
        tmp_path, course_registry):
    db = tmp_path / "cli-ambiguous.db"
    conn = connect(db)
    migrate(conn)
    issue_id, event_id, _first, _second, unrelated = _multi_batch_issue(
        conn, course_registry, tmp_path, "cli-ambiguous")
    conn.close()
    before = _guard_rows(db, issue_id, event_id, unrelated)

    completed = _cli(
        db, "issues", "answer", issue_id, "--amount", "1234", "--profile", "course")

    assert completed.returncode != 0
    assert _guard_rows(db, issue_id, event_id, unrelated) == before
