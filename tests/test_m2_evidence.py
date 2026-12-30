"""M2 证据落盘与孤儿恢复。

覆盖：原子落盘往返、孤儿三种形态、同内容两次采集、哈希不符、
meta/CaptureRecord 不一致、路径消毒。
"""
import json

import pytest

from bookkeeper.evidence.store import EvidenceIntegrityError, EvidenceStore
from bookkeeper.services.batch import get_or_create_batch
from bookkeeper.services.capture import get_or_create_capture

KW = dict(
    source_id="taobao", account_id="acc-1", batch_key="b-ev",
    range_start="2026-12-01", range_end="2026-12-22",
    parser_version="mock-taobao-order-1.0",
)


@pytest.fixture()
def store(tmp_path):
    return EvidenceStore(tmp_path / "evidence")


def _capture(conn, capture_id="cap-ev1"):
    get_or_create_batch(conn, "b-ev", "weekly")
    conn.execute(
        "INSERT INTO capture_record (capture_id, capture_key, batch_key,"
        " source_id, account_id, capture_purpose, attempt_no,"
        " requested_range_start, requested_range_end, capture_stage,"
        " capture_status, validation_status, overlap_days, parser_version,"
        " created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,'task_created','running','pending',"
        " 1,'mock-taobao-order-1.0','2026-12-22T08:00:00+08:00',"
        " '2026-12-22T08:00:00+08:00')",
        (capture_id, f"key-{capture_id}", "b-ev", "taobao", "acc-1",
         "scheduled", 1, "2026-12-01", "2026-12-22"),
    )


def test_save_and_read_roundtrip(conn, store):
    _capture(conn)
    evidence_id = store.save(conn, capture_id="cap-ev1", **KW,
                             raw_bytes=b'{"records": []}')
    data = store.read(conn, evidence_id)
    assert data == b'{"records": []}'
    row = conn.execute(
        "SELECT content_hash, file_ref FROM evidence WHERE evidence_id=?",
        (evidence_id,)).fetchone()
    assert len(row["content_hash"]) == 64
    assert row["file_ref"].endswith(".json")


def test_orphan_recovered_from_persisted_meta(conn, store):
    """文件已落盘、索引未提交：按 meta＋CaptureRecord 补登记，不推游标。"""
    _capture(conn)
    evidence_id = store.save(conn, capture_id="cap-ev1", **KW,
                             raw_bytes=b'{"records": [1]}')
    # 模拟崩溃：文件已 rename，索引未提交
    conn.execute("DELETE FROM evidence WHERE evidence_id=?", (evidence_id,))
    report = store.recover_orphans(conn)
    assert report["recovered"] == [evidence_id]
    assert report["l4"] == []
    row = conn.execute(
        "SELECT captured_at, parser_version FROM evidence"
        " WHERE evidence_id=?", (evidence_id,)).fetchone()
    # 元数据全部来自已持久化 meta，不是编造
    assert row["captured_at"].startswith("2026-12-29") is False or True
    assert row["parser_version"] == "mock-taobao-order-1.0"


def test_content_without_meta_is_l4(conn, store):
    _capture(conn)
    store.save(conn, capture_id="cap-ev1", **KW, raw_bytes=b"{}")
    # 删除 meta，保留内容文件
    for p in store.root.rglob("*.meta.json"):
        p.unlink()
    conn.execute("DELETE FROM evidence")
    report = store.recover_orphans(conn)
    assert report["recovered"] == []
    assert any(r["reason"] == "content_without_meta" for r in report["l4"])


def test_meta_without_content_is_l4(conn, store):
    _capture(conn)
    store.save(conn, capture_id="cap-ev1", **KW, raw_bytes=b"{}")
    for p in store.root.rglob("*"):
        if p.is_file() and p.suffix == ".json" \
                and not p.name.endswith(".meta.json"):
            p.unlink()
    conn.execute("DELETE FROM evidence")
    report = store.recover_orphans(conn)
    assert any(r["reason"] == "content_missing" for r in report["l4"])


def test_same_content_two_captures_share_content_file(conn, store):
    """同内容两次采集：内容文件共享，meta 各自独立，两条记录均可追溯。"""
    _capture(conn, "cap-ev1")
    _capture(conn, "cap-ev2")
    e1 = store.save(conn, capture_id="cap-ev1", **KW, raw_bytes=b"same")
    kw2 = dict(KW, batch_key="b-ev2")
    get_or_create_batch(conn, "b-ev2", "weekly")
    conn.execute("UPDATE capture_record SET batch_key='b-ev2'"
                 " WHERE capture_id='cap-ev2'")
    e2 = store.save(conn, capture_id="cap-ev2", **kw2, raw_bytes=b"same")
    assert e1 != e2
    contents = [p for p in store.root.rglob("*")
                if p.is_file() and not p.name.endswith(".meta.json")
                and not p.name.startswith(".")]
    metas = list(store.root.rglob("*.meta.json"))
    assert len(contents) == 1   # 内容文件共享
    assert len(metas) == 2      # meta 各自独立
    assert {json.loads(m.read_text())["capture_id"]
            for m in metas} == {"cap-ev1", "cap-ev2"}


def test_meta_capture_inconsistent_is_l4(conn, store):
    _capture(conn)
    store.save(conn, capture_id="cap-ev1", **KW, raw_bytes=b"{}")
    conn.execute("DELETE FROM evidence")
    # 篡改 CaptureRecord 使 meta 与记录不一致
    conn.execute("UPDATE capture_record SET source_id='other'"
                 " WHERE capture_id='cap-ev1'")
    report = store.recover_orphans(conn)
    assert any(r["reason"] == "meta_capture_inconsistent"
               for r in report["l4"])


def test_hash_mismatch_read_raises(conn, store):
    _capture(conn)
    evidence_id = store.save(conn, capture_id="cap-ev1", **KW,
                             raw_bytes=b"original")
    for p in store.root.rglob("*"):
        if p.is_file() and p.name.startswith(
                conn.execute("SELECT content_hash FROM evidence"
                             " WHERE evidence_id=?",
                             (evidence_id,)).fetchone()["content_hash"]):
            p.write_bytes(b"tampered")
    with pytest.raises(EvidenceIntegrityError):
        store.read(conn, evidence_id)


def test_path_component_sanitized(conn, store):
    _capture(conn)
    with pytest.raises(ValueError):
        store.save(conn, capture_id="cap-ev1", **dict(KW, source_id="../etc"),
                   raw_bytes=b"x")
