"""M6A 独立审查整改的永久对抗探针。"""
from __future__ import annotations

from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parents[1] / "samples" / "vision" / "fixtures"


def _ingest(conn, store, **changes):
    from bookkeeper.services.vision import ingest_image

    options = dict(
        raw_bytes=(FIXTURES / "fixed.png").read_bytes(), source_id="mock",
        platform="alipay", account_id="acc-1", profile="course",
        storage_period="2026-12", ext="png", auto_attempt=False,
    )
    options.update(changes)
    return ingest_image(conn, store, **options)


def _rows_and_files(conn, store):
    tables = (
        "visual_asset", "visual_attempt", "visual_pair", "evidence",
        "observation", "economic_event", "ledger_entry",
    )
    rows = tuple(
        conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in tables
    )
    files = tuple(sorted(
        str(path.relative_to(store.root)) for path in store.root.rglob("*")
        if path.is_file()
    ))
    return rows, files


def test_exact_duplicate_cross_period_and_parser_does_not_enter_save_local(
        conn, tmp_path, monkeypatch):
    from bookkeeper.evidence.store import EvidenceStore

    store = EvidenceStore(tmp_path / "evidence")
    first = _ingest(conn, store)
    before = _rows_and_files(conn, store)

    def forbidden_save(*args, **kwargs):
        raise AssertionError("完全重复不得进入 save_local")

    monkeypatch.setattr(store, "save_local", forbidden_save)
    second = _ingest(
        conn, store, storage_period="2027-01", parser_version="different-parser")
    assert second["evidence_id"] == first["evidence_id"]
    assert second["asset_id"] == first["asset_id"]
    assert second["status"] == "exact_duplicate"
    assert _rows_and_files(conn, store) == before


def test_exact_duplicate_missing_canonical_recovers_only_original_local_meta(
        conn, tmp_path):
    from bookkeeper.evidence.store import EvidenceStore

    store = EvidenceStore(tmp_path / "evidence")
    first = _ingest(conn, store)
    conn.execute(
        "UPDATE visual_asset SET canonical_evidence_id=NULL WHERE asset_id=?",
        (first["asset_id"],))
    conn.execute("DELETE FROM evidence WHERE evidence_id=?", (first["evidence_id"],))
    second = _ingest(
        conn, store, storage_period="2027-01", parser_version="different-parser")
    assert second["evidence_id"] == first["evidence_id"]
    assert conn.execute(
        "SELECT canonical_evidence_id FROM visual_asset WHERE asset_id=?",
        (first["asset_id"],)).fetchone()[0] == first["evidence_id"]
    metas = list(store.root.rglob("*.meta.json"))
    assert len(metas) == 1
    assert metas[0].parent.name == "2026-12"
    assert "different-parser" not in metas[0].read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("label", "value"),
    [("prompt_version", "prompt-label-2"),
     ("schema_version", "schema-label-2"),
     ("recognition_scope", "display-only-scope"),
     ("recognition_regions", ["display-only-region"])],
)
def test_second_attempt_rejects_display_label_only_without_extractor(
        conn, tmp_path, label, value):
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.vision import BusinessReject, retry_visual_attempt

    calls = []

    def extractor(raw, *, manifest):
        from bookkeeper.services.parsers.mock_payment_screenshot import parse
        calls.append(manifest)
        return parse(raw, manifest=manifest)

    extractor.EXTRACTOR_VERSION = "label-probe-1.0"
    store = EvidenceStore(tmp_path / "evidence")
    first = _ingest(conn, store, auto_attempt=True, extractor=extractor)
    manifest = {"local_candidate": {"fields": {}}, label: value}
    with pytest.raises(BusinessReject, match="material_input_unchanged"):
        retry_visual_attempt(
            conn, store, asset_id=first["asset_id"], input_manifest=manifest,
            extractor=extractor)
    assert len(calls) == 1
    assert conn.execute("SELECT COUNT(*) FROM visual_attempt").fetchone()[0] == 1


def test_second_attempt_applies_crop_rotation_preprocess_to_pixels(conn, tmp_path):
    import hashlib
    import io

    from PIL import Image, ImageEnhance, ImageOps

    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.vision import retry_visual_attempt

    store = EvidenceStore(tmp_path / "evidence")
    first = _ingest(conn, store, auto_attempt=True)
    manifest = {
        "crop": {"box": [1, 2, 13, 10]}, "rotation": 90,
        "preprocess": {"grayscale": True, "contrast": 1.25, "brightness": 0.8},
        "recognition_regions": ["amount-and-time"],
        "local_candidate": {"fields": {}},
    }
    second = retry_visual_attempt(
        conn, store, asset_id=first["asset_id"], input_manifest=manifest)
    assert second["attempt_no"] == 2
    assert second["status"] == "candidate"
    payload = second["result_payload"]

    raw = (FIXTURES / "fixed.png").read_bytes()
    with Image.open(io.BytesIO(raw)) as source:
        processed = ImageOps.exif_transpose(source).convert("RGB")
        processed = processed.crop((1, 2, 13, 10)).rotate(-90, expand=True)
        processed = ImageOps.grayscale(processed)
        processed = ImageEnhance.Contrast(processed).enhance(1.25)
        processed = ImageEnhance.Brightness(processed).enhance(0.8)
        processed = processed.convert("RGB")
        buffer = io.BytesIO()
        processed.save(buffer, format="PNG")
    expected_hash = hashlib.sha256(buffer.getvalue()).hexdigest()
    assert payload["processed_input_hash"] == expected_hash
    assert payload["effective_region"] == {
        "crop_box": [1, 2, 13, 10], "width": 8, "height": 12}
    assert payload["transform"] == {
        "crop_box": [1, 2, 13, 10], "rotation": 90,
        "preprocess": {"grayscale": True, "contrast": 1.25, "brightness": 0.8}}


def test_concurrent_identical_running_attempt_calls_extractor_exactly_once(tmp_path):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.vision import BusinessReject, run_visual_attempt
    from bookkeeper.storage import connect, migrate

    db = tmp_path / "single-execution.db"
    store = EvidenceStore(tmp_path / "evidence")
    setup = connect(db)
    migrate(setup)
    asset = _ingest(setup, store, auto_attempt=False)
    setup.close()
    lock = threading.Lock()
    calls = []

    def extractor(raw, *, manifest):
        from bookkeeper.services.parsers.mock_payment_screenshot import parse
        with lock:
            calls.append(1)
        time.sleep(0.35)
        candidate = parse(raw, manifest=manifest)
        return candidate.model_copy(
            update={"extractor_version": "single-execution-1.0"})

    extractor.EXTRACTOR_VERSION = "single-execution-1.0"

    def call():
        conn = connect(db)
        try:
            return run_visual_attempt(
                conn, store, asset_id=asset["asset_id"], input_manifest={},
                extractor=extractor)
        except BusinessReject as exc:
            assert str(exc) == "attempt_in_progress"
            return str(exc)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: call(), range(2)))
    assert calls == [1]
    assert all(isinstance(item, dict) for item in outcomes)
    assert {item["attempt_no"] for item in outcomes} == {1}
    check = connect(db)
    assert check.execute("SELECT COUNT(*) FROM visual_attempt").fetchone()[0] == 1
    check.close()


def test_two_explicit_recoveries_cas_one_token_and_extract_once(tmp_path):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.vision import (
        BusinessReject, recover_visual_attempt, run_visual_attempt,
    )
    from bookkeeper.storage import connect, migrate

    db = tmp_path / "recover-cas.db"
    store = EvidenceStore(tmp_path / "evidence")
    setup = connect(db)
    migrate(setup)
    asset = _ingest(setup, store, auto_attempt=False)

    def crash(raw, *, manifest):
        raise KeyboardInterrupt

    crash.EXTRACTOR_VERSION = "recover-cas-1.0"
    with pytest.raises(KeyboardInterrupt):
        run_visual_attempt(
            setup, store, asset_id=asset["asset_id"], input_manifest={},
            extractor=crash)
    setup.execute("UPDATE visual_attempt SET lease_until='2000-01-01T00:00:00+00:00'")
    original_token = setup.execute(
        "SELECT execution_token FROM visual_attempt").fetchone()[0]
    setup.close()
    lock = threading.Lock()
    calls = []

    def extractor(raw, *, manifest):
        from bookkeeper.services.parsers.mock_payment_screenshot import parse
        with lock:
            calls.append(1)
        time.sleep(0.35)
        return parse(raw, manifest=manifest).model_copy(
            update={"extractor_version": "recover-cas-1.0"})

    extractor.EXTRACTOR_VERSION = "recover-cas-1.0"

    def recover():
        conn = connect(db)
        try:
            return recover_visual_attempt(
                conn, store, asset_id=asset["asset_id"], input_manifest={},
                extractor=extractor)
        except BusinessReject as exc:
            assert str(exc) == "attempt_in_progress"
            return str(exc)
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: recover(), range(2)))
    assert calls == [1]
    assert outcomes.count("attempt_in_progress") == 1
    check = connect(db)
    row = check.execute("SELECT * FROM visual_attempt").fetchone()
    assert row["status"] == "succeeded"
    assert row["execution_token"] != original_token
    check.close()


def test_real_subprocess_crash_recovers_after_lease_expiry(tmp_path):
    import os
    import subprocess
    import sys

    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.vision import recover_visual_attempt
    from bookkeeper.storage import connect, migrate

    db = tmp_path / "process-crash.db"
    store = EvidenceStore(tmp_path / "evidence")
    setup = connect(db)
    migrate(setup)
    asset = _ingest(setup, store, auto_attempt=False)
    setup.close()
    program = """
import os
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.vision import run_visual_attempt
from bookkeeper.storage import connect

def crash(raw, *, manifest):
    os._exit(17)
crash.EXTRACTOR_VERSION = 'process-crash-1.0'
conn = connect(%r)
run_visual_attempt(conn, EvidenceStore(%r), asset_id=%r,
                   input_manifest={}, extractor=crash)
""" % (str(db), str(store.root), asset["asset_id"])
    env = os.environ.copy()
    root = Path(__file__).resolve().parents[1]
    env["PYTHONPATH"] = str(root / "src")
    completed = subprocess.run(
        [sys.executable, "-c", program], cwd=root, env=env,
        capture_output=True, timeout=30)
    assert completed.returncode == 17
    conn = connect(db)
    running = conn.execute("SELECT * FROM visual_attempt").fetchone()
    assert running["status"] == "running"
    conn.execute("UPDATE visual_attempt SET lease_until='2000-01-01T00:00:00+00:00'")

    calls = []

    def extractor(raw, *, manifest):
        from bookkeeper.services.parsers.mock_payment_screenshot import parse
        calls.append(1)
        return parse(raw, manifest=manifest).model_copy(
            update={"extractor_version": "process-crash-1.0"})

    extractor.EXTRACTOR_VERSION = "process-crash-1.0"
    recovered = recover_visual_attempt(
        conn, store, asset_id=asset["asset_id"], input_manifest={},
        extractor=extractor)
    assert recovered["attempt_no"] == 1
    assert recovered["status"] == "candidate"
    assert calls == [1]
    assert conn.execute("SELECT COUNT(*) FROM visual_attempt").fetchone()[0] == 1
    conn.close()


@pytest.mark.parametrize("extractor", [42, None])
def test_invalid_extractor_configuration_creates_no_attempt(
        conn, tmp_path, extractor):
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.vision import BusinessReject

    if extractor is None:
        def extractor(raw, *, manifest):
            raise AssertionError("不得调用空版本提取器")
        extractor.EXTRACTOR_VERSION = "  "
    store = EvidenceStore(tmp_path / "evidence")
    with pytest.raises(BusinessReject, match="invalid_extractor"):
        _ingest(conn, store, auto_attempt=True, extractor=extractor)
    assert conn.execute("SELECT COUNT(*) FROM visual_attempt").fetchone()[0] == 0


@pytest.mark.parametrize(
    "mutation",
    ["extra_field", "negative_amount", "bool_amount", "bad_time",
     "bad_confidence", "version_mismatch", "scope_mismatch", "region_mismatch"],
)
def test_malformed_or_manifest_mismatched_candidate_is_one_failed_response(
        conn, tmp_path, mutation):
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.vision import BusinessReject, retry_visual_attempt

    store = EvidenceStore(tmp_path / "evidence")
    calls = []

    def extractor(raw, *, manifest):
        from bookkeeper.services.parsers.mock_payment_screenshot import parse
        calls.append(1)
        payload = parse(raw, manifest=manifest).model_dump(mode="json")
        payload["extractor_version"] = "strict-output-1.0"
        if mutation == "extra_field":
            payload["fields"]["unexpected"] = "not-allowed"
        elif mutation == "negative_amount":
            payload["fields"]["paid_amount_minor"] = -1
        elif mutation == "bool_amount":
            payload["fields"]["paid_amount_minor"] = True
        elif mutation == "bad_time":
            payload["fields"]["paid_at"] = "not-a-time"
        elif mutation == "bad_confidence":
            payload["field_confidence"]["paid_amount_minor"] = 1.2
        elif mutation == "version_mismatch":
            payload["extractor_version"] = "different-version"
        elif mutation == "scope_mismatch":
            payload["recognition_scope"] = "different-scope"
        elif mutation == "region_mismatch":
            payload["effective_region"]["crop_box"] = [0, 0, 2, 2]
        return payload

    extractor.EXTRACTOR_VERSION = "strict-output-1.0"
    result = _ingest(conn, store, auto_attempt=True, extractor=extractor)
    assert result["attempt"]["status"] == "failed"
    assert result["attempt"]["review_status"] == "needs_supplement"
    assert result["attempt"]["result_payload"] is None
    assert conn.execute("SELECT COUNT(*) FROM visual_attempt").fetchone()[0] == 1
    with pytest.raises(BusinessReject, match="same_input_rejected"):
        retry_visual_attempt(
            conn, store, asset_id=result["asset_id"], input_manifest={},
            extractor=extractor)
    assert calls == [1]


@pytest.mark.parametrize(
    ("dimension", "changes", "expected_pairs"),
    [("account", {"account_id": "acc-2"}, 0),
     ("source", {"source_id": "other-source"}, 0),
     ("platform", {"platform": "wechat"}, 0),
     ("profile", {"profile": "personal"}, 0),
     ("same_scope", {}, 1)],
)
def test_near_pairs_require_complete_asset_scope(
        conn, tmp_path, dimension, changes, expected_pairs):
    from bookkeeper.evidence.store import EvidenceStore

    store = EvidenceStore(tmp_path / "evidence")
    _ingest(conn, store)
    options = dict(changes)
    options["raw_bytes"] = (FIXTURES / "brightness.png").read_bytes()
    _ingest(conn, store, **options)
    assert conn.execute("SELECT COUNT(*) FROM visual_pair").fetchone()[0] \
        == expected_pairs


@pytest.mark.parametrize("bad_first", [True, False])
def test_local_recovery_rolls_back_only_conflicting_item_in_either_order(
        conn, tmp_path, bad_first):
    import json

    from bookkeeper.evidence.store import EvidenceStore

    store = EvidenceStore(tmp_path / "evidence")
    first = _ingest(conn, store)
    second = _ingest(
        conn, store, raw_bytes=(FIXTURES / "brightness.png").read_bytes())
    for item in (first, second):
        conn.execute(
            "UPDATE visual_asset SET canonical_evidence_id=NULL WHERE asset_id=?",
            (item["asset_id"],))
        conn.execute("DELETE FROM evidence WHERE evidence_id=?", (item["evidence_id"],))
    conn.execute(
        "INSERT INTO evidence (evidence_id,source_id,source_type,content_hash,"
        "file_ref,captured_at,parser_version) VALUES ('evi-decoy','mock',"
        "'screenshot','decoy','decoy','t','v')")
    bad, good = (first, second) if bad_first else (second, first)
    conn.execute(
        "UPDATE visual_asset SET canonical_evidence_id='evi-decoy' WHERE asset_id=?",
        (bad["asset_id"],))
    paths = {}
    for item in (first, second):
        paths[item["asset_id"]] = next(store.root.rglob(
            f"local-{item['asset_id']}.meta.json"))
    paths[bad["asset_id"]].rename(
        paths[bad["asset_id"]].with_name("local-000-bad.meta.json"))
    paths[good["asset_id"]].rename(
        paths[good["asset_id"]].with_name("local-999-good.meta.json"))

    report = store.recover_orphans(conn)
    assert report["recovered"] == [good["evidence_id"]]
    assert any(item["reason"] == "local_parent_inconsistent"
               for item in report["l4"])
    registered = {row[0] for row in conn.execute("SELECT evidence_id FROM evidence")}
    assert good["evidence_id"] in registered
    assert bad["evidence_id"] not in registered
    assert conn.execute(
        "SELECT canonical_evidence_id FROM visual_asset WHERE asset_id=?",
        (good["asset_id"],)).fetchone()[0] == good["evidence_id"]


@pytest.mark.parametrize("failure", ["bad_json", "non_utf8", "read_failure"])
def test_local_recovery_bad_metadata_does_not_stop_later_valid_item(
        conn, tmp_path, failure, monkeypatch):
    from bookkeeper.evidence.store import EvidenceStore

    store = EvidenceStore(tmp_path / "evidence")
    good = _ingest(conn, store)
    conn.execute(
        "UPDATE visual_asset SET canonical_evidence_id=NULL WHERE asset_id=?",
        (good["asset_id"],))
    conn.execute("DELETE FROM evidence WHERE evidence_id=?", (good["evidence_id"],))
    good_meta = next(store.root.rglob(f"local-{good['asset_id']}.meta.json"))
    bad_meta = good_meta.with_name("local-000-invalid.meta.json")
    good_meta.rename(good_meta.with_name("local-999-valid.meta.json"))
    if failure == "bad_json":
        bad_meta.write_text("{not-json", encoding="utf-8")
    elif failure == "non_utf8":
        bad_meta.write_bytes(b"\xff\xfe\x80")
    else:
        bad_meta.write_text("{}", encoding="utf-8")
        original = Path.read_text

        def fail_one(path, *args, **kwargs):
            if path == bad_meta:
                raise OSError("synthetic metadata read failure")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fail_one)
    report = store.recover_orphans(conn)
    assert report["recovered"] == [good["evidence_id"]]
    assert any(item.get("meta") == str(bad_meta)
               and item["reason"] == "local_meta_inconsistent"
               for item in report["l4"])


@pytest.mark.parametrize(
    ("fixture", "declared_ext"),
    [("fixed.png", "jpg"), ("fixed.jpg", "png")],
)
def test_save_local_rejects_extension_real_format_mismatch_before_writes(
        conn, tmp_path, fixture, declared_ext):
    from bookkeeper.evidence.store import EvidenceStore

    store = EvidenceStore(tmp_path / "evidence")
    with pytest.raises(ValueError, match="格式|format"):
        _ingest(
            conn, store, raw_bytes=(FIXTURES / fixture).read_bytes(),
            ext=declared_ext)
    assert conn.execute("SELECT COUNT(*) FROM visual_asset").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 0
    assert not store.root.exists() or not any(store.root.rglob("*"))


def test_applied_0005_database_reentrantly_adds_execution_columns(conn):
    from bookkeeper.storage.migrate import MIGRATIONS_DIR, migrate

    ddl = (MIGRATIONS_DIR / "0005_m6.sql").read_text(encoding="utf-8")
    assert "execution_token" in ddl and "lease_until" in ddl
    old_table = ddl.split("CREATE TABLE IF NOT EXISTS visual_attempt (", 1)[1]
    old_table = old_table.split(");", 1)[0]
    old_table = "\n".join(
        line for line in old_table.splitlines()
        if "execution_token" not in line and "lease_until" not in line)
    conn.execute("DROP TABLE visual_attempt")
    conn.execute("CREATE TABLE visual_attempt (" + old_table + ")")
    assert migrate(conn) == []  # 版本 5 已登记，仍执行关卡内幂等补列。
    columns = {row[1] for row in conn.execute("PRAGMA table_info(visual_attempt)")}
    assert {"execution_token", "lease_until"} <= columns
    assert migrate(conn) == []
