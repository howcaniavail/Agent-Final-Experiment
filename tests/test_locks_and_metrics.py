"""DEFER-001 FileLock 阻塞超时修复与 M8 运行指标重算测试。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from bookkeeper.config import PROJECT_ROOT
from bookkeeper.services.locks import FileLock
from bookkeeper.services.metrics import compute_metrics
from bookkeeper.storage import connect, migrate
from bookkeeper.storage.db import open_database

HOLD_SCRIPT = """
import sys
sys.path.insert(0, {src!r})
from bookkeeper.services.locks import FileLock
lk = FileLock({lock_dir!r}, {name!r})
ok = lk.acquire(blocking=True, timeout=2.0)
assert ok
print("HELD", flush=True)
sys.stdin.readline()
lk.release()
"""


def _start_holder(lock_dir: Path, name: str) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLD_SCRIPT.format(
            src=str(PROJECT_ROOT / "src"),
            lock_dir=str(lock_dir), name=name)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True)
    line = proc.stdout.readline().strip()
    assert line == "HELD", (line, proc.stderr.read())
    return proc


def test_blocking_acquire_cross_process_timeout_and_release(tmp_path):
    lock_dir = tmp_path / "locks"
    name = "contended-resource"
    holder = _start_holder(lock_dir, name)
    try:
        # 1) blocking=True 带超时：必须在有限时间内返回 False，不得无限阻塞
        contender = FileLock(lock_dir, name)
        t0 = time.monotonic()
        got = contender.acquire(blocking=True, timeout=0.2)
        elapsed = time.monotonic() - t0
        assert got is False
        assert elapsed < 1.5, f"阻塞超时未生效: elapsed={elapsed:.3f}s"
        assert elapsed >= 0.15
        assert contender._fh is None

        # 2) blocking=False 立即失败
        nonblock = FileLock(lock_dir, name)
        t1 = time.monotonic()
        assert nonblock.acquire(blocking=False) is False
        assert time.monotonic() - t1 < 0.5
        assert nonblock._fh is None

        # 3) timeout=0 的 blocking=True 至多尝试一次立即超时
        zero = FileLock(lock_dir, name)
        t2 = time.monotonic()
        assert zero.acquire(blocking=True, timeout=0) is False
        assert time.monotonic() - t2 < 0.5
        assert zero._fh is None

        # 4) busy 审计在 blocking=True 超时且传 conn 时保持原有语义
        db = connect(tmp_path / "audit.db")
        migrate(db)
        aud_lock = FileLock(lock_dir, name)
        assert aud_lock.acquire(db, blocking=True, timeout=0.1) is False
        row = db.execute(
            "SELECT action, result FROM audit_record WHERE action='lock'"
            " ORDER BY rowid DESC LIMIT 1").fetchone()
        assert row["result"] == "busy"
        db.close()
    finally:
        holder.stdin.write("go\n")
        holder.stdin.flush()
        holder.wait(timeout=10)
        assert holder.returncode == 0

    # 持锁方释放后新实例可获得，且重复 acquire 不覆盖泄漏 fd
    later = FileLock(lock_dir, name)
    assert later.acquire(blocking=True, timeout=1.0) is True
    fh_before = later._fh
    fd_before = fh_before.fileno()
    assert later.acquire(blocking=True, timeout=0.5) is True
    assert later._fh is fh_before and later._fh.fileno() == fd_before
    later.release()
    assert later._fh is None


def test_open_database_multiprocess_safety_and_lock_protocol(tmp_path):
    db_path = tmp_path / "shared.db"
    c1 = open_database(db_path)
    try:
        lk = FileLock(tmp_path / "locks", "migrate")
        assert lk.acquire(blocking=True, timeout=1.0) is True
        lk.release()
    finally:
        c1.close()

    script = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from bookkeeper.storage.db import open_database;"
        "conn = open_database(sys.argv[2]);"
        "conn.execute(\"INSERT INTO audit_record (audit_id, actor, action, result,"
        " timestamp) VALUES ('a-' || randomblob(8), 'p', 'probe', 'ok', 't')\");"
        "conn.close(); print('DONE', flush=True)"
    )
    procs = [subprocess.Popen(
        [sys.executable, "-c", script, str(PROJECT_ROOT / "src"), str(db_path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(3)]
    for p in procs:
        out, err = p.communicate(timeout=20)
        assert p.returncode == 0, (out, err)
        assert "DONE" in out

    c2 = open_database(db_path)
    try:
        cnt = c2.execute(
            "SELECT COUNT(*) FROM audit_record WHERE action='probe'").fetchone()[0]
        assert cnt == 3
    finally:
        c2.close()


# ---------------- compute_metrics ----------------

def _seed_metrics_rows(db: Path) -> None:
    from bookkeeper.services.helpers import audit
    from bookkeeper.services.ingest import register_evidence

    conn = connect(db)
    migrate(conn)
    try:
        conn.execute(
            "INSERT INTO batch (batch_key, trigger_type, current_stage,"
            " checkpoint, result, finished_at)"
            " VALUES ('m-batch-1', 'weekly', 'completed', '{}', 'completed', 't'),"
            " ('m-batch-2', 'recovery', 'posting', '{}', NULL, NULL)")
        eid = register_evidence(
            conn, source_id="synthetic-metrics", source_type="synthetic",
            content=b'{"synthetic": true}', file_ref="synthetic://m",
            parser_version="mock-lingguang-payment-1.0")
        conn.execute(
            "INSERT INTO observation (observation_id, record_type, platform,"
            " account, platform_record_id, raw_location, observation_fingerprint,"
            " raw_fields, normalized_fields, field_confidence, evidence_ref,"
            " parse_warnings, identity_key) VALUES"
            " ('obs-m1','payment','alipay','acc-1','tx-sec-1','l0','fp',"
            " '{\"merchant\":\"敏感商户SECRET\"}','{\"merchant\":\"敏感商户SECRET\"}','{}',?,"
            " '[]','ik-1')", (eid,))
        conn.execute(
            "INSERT INTO parse_run (parse_run_id, evidence_id, capture_id,"
            " parser_version, status, created_at) VALUES"
            " ('pr-m1', ?, NULL, 'mock-lingguang-payment-1.0', 'succeeded', 't')", (eid,))
        conn.execute(
            "INSERT INTO capture_record (capture_id, capture_key, batch_key,"
            " source_id, account_id, capture_purpose, requested_range_start,"
            " requested_range_end, capture_stage, capture_status, parser_version,"
            " created_at, updated_at) VALUES"
            " ('cap-m1','ck-m1','m-batch-1','alipay','acc-1','scheduled','2026-12-01',"
            " '2026-12-02','completed','captured','mock-lingguang-payment-1.0','t','t')")
        conn.execute(
            "INSERT INTO capture_record (capture_id, capture_key, batch_key,"
            " source_id, account_id, capture_purpose, requested_range_start,"
            " requested_range_end, capture_stage, capture_status, parser_version,"
            " created_at, updated_at) VALUES"
            " ('cap-m2','ck-m2','m-batch-1','alipay','acc-1','scheduled','2026-12-01',"
            " '2026-12-02','completed','failed','mock-lingguang-payment-1.0','t','t')")
        conn.execute(
            "INSERT INTO external_query (local_uuid, capture_id, batch_key,"
            " source_id, account_id, range_start, range_end, request_hash,"
            " status, created_at, updated_at) VALUES"
            " ('qry-m1','cap-m1','m-batch-1','alipay','acc-1','2026-12-01','2026-12-02',"
            " 'rh','answered','t','t')")
        conn.execute(
            "INSERT INTO coverage_gap (gap_id, gap_key, source_id, account_id,"
            " range_start, range_end, reason, status, created_at) VALUES"
            " ('gap-m1','gk-m1','alipay','acc-1','2026-12-01','2026-12-02',"
            " 'query_failed','open','t')")
        conn.execute(
            "INSERT INTO issue (issue_id, issue_type, scope, status, blocking_flag,"
            " attempt_count, no_progress_count, origin_period, version, fallback_record)"
            " VALUES ('iss-m1','classification','scope:x','deferred',0,0,0,'2026-12',1,'{\"fallback\":true}'),"
            " ('iss-m2','classification','scope:y','open',1,0,0,'2026-12',1,NULL)")
        conn.execute(
            "INSERT INTO economic_event (event_id, event_type, business_time,"
            " amount_minor, amount_status, consumption_kind, match_status,"
            " personal_consumption_confirmed, paid_amount_confirmed, duplicate_status,"
            " classification_status, status, origin_period) VALUES"
            " ('ev-m1','consumption','2026-12-01T10:00:00+08:00',100,'confirmed','ordinary_consumption',"
            " 'matched','1','1','unique','classified','posted','2026-12'),"
            " ('ev-m2','consumption','2026-12-02T10:00:00+08:00',200,'confirmed','ordinary_consumption',"
            " 'matched','1','1','unique','classified','blocked','2026-12')")
        conn.execute(
            "INSERT INTO ledger_entry (entry_id, event_id, entry_type, amount_minor,"
            " currency, accounting_period, posted_at, amount_status, rule_version,"
            " posting_key) VALUES ('le-m1','ev-m1','expense',100,'CNY','2026-12','t','confirmed','1','pk-1')")
        conn.execute(
            "INSERT INTO refund_allocation (allocation_id, refund_event_id,"
            " allocated_amount_minor, adjustment_type) VALUES ('ra-m1','ev-m2',50,'refund_offset')")
        audit(conn, action="custom_metric_probe", result="ok",
              decision=json.dumps({"merchant": "敏感商户SECRET"}))
    finally:
        conn.close()


def test_compute_metrics_empty_readonly_and_idempotent(tmp_path):
    # 完全无表的内存连接也不报错
    bare = sqlite3.connect(":memory:")
    m0 = compute_metrics(bare)
    assert m0["observations"]["total"] == 0
    assert m0["refund_allocations"] == 0
    assert m0["fallback_issues"] == 0
    assert m0["entries_by_type"] == {}
    bare.close()

    db = tmp_path / "m.db"
    c = connect(db)
    migrate(c)
    c.close()

    # 在只读连接上运行
    ro = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        a = compute_metrics(ro)
        b = compute_metrics(ro)
        assert a == b
        assert a["batches_by_stage"] == {}
        assert a["batches_by_result"] == {}
    finally:
        ro.close()


def test_compute_metrics_matches_direct_sql_and_no_sensitive_text(tmp_path):
    db = tmp_path / "seeded.db"
    _seed_metrics_rows(db)
    ro = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        m = compute_metrics(ro)

        def cnt(sql):
            return ro.execute(sql).fetchone()[0]

        assert m["observations"]["total"] == 1
        assert m["observations"]["by_record_type"] == {"payment": 1}
        assert m["events_by_status"] == {
            r[0]: r[1] for r in ro.execute(
                "SELECT status, COUNT(*) FROM economic_event GROUP BY 1")}
        assert m["entries_by_type"] == {"expense": 1}
        assert m["refund_allocations"] == cnt("SELECT COUNT(*) FROM refund_allocation")
        assert m["issues_by_status"] == {"deferred": 1, "open": 1}
        assert m["fallback_issues"] == 1
        assert m["batches_by_trigger_type"] == {"recovery": 1, "weekly": 1}
        assert m["batches_by_stage"] == {"completed": 1, "posting": 1}
        assert m["batches_by_result"] == {"completed": 1, "null": 1}
        assert m["captures_by_status"] == {"captured": 1, "failed": 1}
        assert m["parse_runs_by_status"] == {"succeeded": 1}
        assert m["coverage_gaps_by_status"] == {"open": 1}
        assert m["external_queries_by_status"] == {"answered": 1}
        assert m["audit_actions"]["custom_metric_probe"] == 1
        assert m["audit_actions"] == {
            r[0]: r[1] for r in ro.execute(
                "SELECT action, COUNT(*) FROM audit_record GROUP BY 1")}

        again = compute_metrics(ro)
        assert again == m
        rendered = json.dumps(m, ensure_ascii=False, sort_keys=True)
        assert "敏感商户SECRET" not in rendered
        assert "tx-sec-1" not in rendered
    finally:
        ro.close()


def test_m09_open_database_lock_busy_closes_conn_and_skips_migrate(
        tmp_path, monkeypatch):
    import importlib
    import bookkeeper.storage.db as db_mod
    from bookkeeper.services.locks import LockBusy

    m_mod = importlib.import_module("bookkeeper.storage.migrate")
    real_migrate = m_mod.migrate
    monkeypatch.setattr(db_mod, "_MIGRATE_LOCK_TIMEOUT_SECONDS", 0.2)
    db_path = tmp_path / "migrate_lock.db"

    held = FileLock(db_path.parent / "locks", "migrate")
    assert held.acquire()

    migrate_calls = []
    def spy_migrate(conn):
        migrate_calls.append(1)
        raise AssertionError("未持锁时不得执行 migrate")

    # open_database 内部 from bookkeeper.storage.migrate import migrate → patch 源模块属性
    monkeypatch.setattr(m_mod, "migrate", spy_migrate)

    opened_conns = []
    orig_connect = db_mod.connect
    def tracking_connect(path):
        c = orig_connect(path)
        opened_conns.append(c)
        return c
    monkeypatch.setattr(db_mod, "connect", tracking_connect)

    try:
        with pytest.raises(LockBusy):
            db_mod.open_database(db_path)
        assert migrate_calls == [], "未拿到迁移锁却执行了 migrate"
        assert len(opened_conns) == 1
        with pytest.raises(sqlite3.ProgrammingError):
            opened_conns[0].execute("SELECT 1")
    finally:
        held.release()

    monkeypatch.setattr(m_mod, "migrate", real_migrate)
    ok_conn = db_mod.open_database(db_path)
    try:
        assert ok_conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        ok_conn.close()
