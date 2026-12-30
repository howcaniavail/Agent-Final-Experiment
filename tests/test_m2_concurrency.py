"""M2 并发与双进程测试。

覆盖验收：同账户采集互斥；相同触发只产生一个批次；持有者崩溃后
另一进程可安全继续；手动重放不额外采集。
"""
import subprocess
import sys
import time
from pathlib import Path

import pytest

from bookkeeper.services.locks import FileLock, collect_lock_name

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"

HOLD_LOCK_SCRIPT = """
import sys, time
sys.path.insert(0, {src!r})
from bookkeeper.services.locks import FileLock
lock = FileLock({lock_dir!r}, {name!r})
assert lock.acquire()
print("ACQUIRED", flush=True)
time.sleep(30)
"""

HOLD_AND_CRASH_SCRIPT = """
import sys, os
sys.path.insert(0, {src!r})
from bookkeeper.services.locks import FileLock
lock = FileLock({lock_dir!r}, {name!r})
assert lock.acquire()
print("ACQUIRED", flush=True)
os._exit(1)
"""

DUAL_BATCH_SCRIPT = """
import sys, time
sys.path.insert(0, {src!r})
from bookkeeper.storage.db import open_database
from bookkeeper.services.batch import get_or_create_batch
conn = open_database({db!r})
time.sleep({delay})
get_or_create_batch(conn, "b-dual", "weekly")
print("DONE", flush=True)
"""


def test_same_account_mutual_exclusion(conn, tmp_path):
    """两个真实进程：持有者在时，另一进程非阻塞获取失败。"""
    lock_dir = tmp_path / "locks"
    name = collect_lock_name("alipay", "pay-1")
    proc = subprocess.Popen(
        [sys.executable, "-c",
         HOLD_LOCK_SCRIPT.format(src=str(SRC), lock_dir=str(lock_dir),
                                 name=name)],
        stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "ACQUIRED"
    try:
        contender = FileLock(lock_dir, name)
        assert contender.acquire(conn) is False  # 互斥
        busy = conn.execute(
            "SELECT COUNT(*) c FROM audit_record"
            " WHERE action='lock' AND result='busy'").fetchone()["c"]
        assert busy == 1
    finally:
        proc.kill()
        proc.wait()


def test_lock_released_after_holder_crash(conn, tmp_path):
    """持有者崩溃后 OS 释放锁，另一进程可安全继续。"""
    lock_dir = tmp_path / "locks"
    name = collect_lock_name("alipay", "pay-1")
    proc = subprocess.Popen(
        [sys.executable, "-c",
         HOLD_AND_CRASH_SCRIPT.format(src=str(SRC), lock_dir=str(lock_dir),
                                      name=name)],
        stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "ACQUIRED"
    proc.wait()
    assert proc.returncode != 0  # 崩溃
    successor = FileLock(lock_dir, name)
    assert successor.acquire(conn) is True
    successor.release(conn)


def test_dual_process_single_batch(tmp_path):
    """两个真实进程并发创建同一批次键：只产生一个批次。"""
    db = tmp_path / "dual.db"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c",
             DUAL_BATCH_SCRIPT.format(src=str(SRC), db=str(db),
                                      delay=d)],
            stdout=subprocess.PIPE, text=True)
        for d in (0.0, 0.05)
    ]
    for p in procs:
        assert p.stdout.readline().strip() == "DONE"
        p.wait()
        assert p.returncode == 0
    from bookkeeper.storage import connect
    conn = connect(db)
    count = conn.execute(
        "SELECT COUNT(*) c FROM batch WHERE batch_key='b-dual'"
    ).fetchone()["c"]
    assert count == 1
    conn.close()


def test_manual_replay_no_extra_collection(conn, tmp_path,
                                           course_registry):
    """手动重放进入原批次，不额外采集（CONC-003）。"""
    from bookkeeper.adapters.mock_taobao import MockTaobaoAdapter
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.batch import run_batch
    from bookkeeper.services.context import RunContext, SourceConfig

    scenario = {"orders": [{
        "range": ["2026-12-01", "2026-12-15"],
        "response": {"records": [{
            "order_id": "order-1", "merchant": "沃尔玛",
            "product": "超市采买",
            "ordered_at": "2026-12-10T10:00:00+08:00",
            "display_amount_minor": 5000}],
            "declared_count": 1}}]}
    adapter = MockTaobaoAdapter(scenario)
    source = SourceConfig(
        source_id="taobao", account_id="acc-1", source_type="order",
        adapter=adapter, coverage_start="2026-12-01")
    ctx = RunContext(
        registry=course_registry,
        evidence_store=EvidenceStore(tmp_path / "evidence"),
        lock_dir=tmp_path / "locks", sources=[source])

    run_batch(conn, "b-replay", course_registry, context=ctx,
              collect_until="2026-12-15")
    calls_after_first = len(adapter.calls)
    assert calls_after_first == 1

    # 手动重放：同批次键，不额外采集
    summary = run_batch(conn, "b-replay", course_registry,
                        trigger_type="manual_replay", context=ctx,
                        collect_until="2026-12-15")
    assert len(adapter.calls) == calls_after_first
    assert summary["replay"] is True
