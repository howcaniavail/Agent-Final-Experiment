"""崩溃恢复：分录提交后、检查点更新前崩溃，重放按 posting_key 复用。

对应样本：CRASH-004、STATE-008（调整版本幂等的内核部分）。
"""
import subprocess
import sys
from pathlib import Path

from conftest import inject

from bookkeeper.services.batch import run_batch
from bookkeeper.services.rules import load_registry
from bookkeeper.config import Profile
from bookkeeper.storage import connect, migrate

PROJECT_ROOT = Path(__file__).resolve().parents[1]

PAYMENT = {
    "merchant": "沃尔玛",
    "product": "超市采买",
    "paid_at": "2026-12-20T10:00:00+08:00",
    "paid_amount_minor": 5000,
    "consumption_kind": "ordinary_consumption",
}


def test_crash_after_entry_commit_replay_reuses(tmp_path):
    """CRASH-004：after_entry_commit 注入崩溃后重放不产生重复分录。"""
    db = tmp_path / "crash.db"
    script = tmp_path / "crash_run.py"
    script.write_text(
        "import sys, os\n"
        f"sys.path.insert(0, {str(PROJECT_ROOT / 'src')!r})\n"
        f"sys.path.insert(0, {str(PROJECT_ROOT / 'tests')!r})\n"
        "os.environ['BOOKKEEPER_FAULT_AT'] = 'after_entry_commit'\n"
        "from conftest import inject\n"
        "from bookkeeper.storage import connect, migrate\n"
        "from bookkeeper.services.batch import run_batch\n"
        "from bookkeeper.services.rules import load_registry\n"
        "from bookkeeper.config import Profile\n"
        f"conn = connect({str(db)!r}); migrate(conn)\n"
        f"inject(conn, record_type='payment', record_id='tx-crash',"
        f" normalized={PAYMENT!r})\n"
        "run_batch(conn, 'crash-batch', load_registry(Profile.COURSE))\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(script)], capture_output=True
    )
    assert result.returncode != 0  # 注入崩溃

    # 恢复：新连接、同一批次键重放（M1-002：原批次检查点恢复）
    conn = connect(db)
    migrate(conn)
    entries_before = conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry"
    ).fetchone()["c"]
    assert entries_before == 1  # 分录已提交
    stage = conn.execute(
        "SELECT current_stage FROM batch WHERE batch_key='crash-batch'"
    ).fetchone()["current_stage"]
    assert stage == "posting"

    summary = run_batch(conn, "crash-batch", load_registry(Profile.COURSE))
    assert summary["result"] == "completed"
    assert summary["resumed_from"] == "posting"
    entries_after = conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry"
    ).fetchone()["c"]
    assert entries_after == 1  # 重放复用，不重复入账
    event = conn.execute(
        "SELECT status FROM economic_event"
    ).fetchone()
    assert event["status"] == "posted"


def test_adjustment_versions_replay_idempotent(conn, course_registry):
    """STATE-008 内核：同一调整重放幂等，不同版本不互相覆盖。"""
    inject(conn, record_type="payment", record_id="tx-adj",
           normalized=PAYMENT)
    run_batch(conn, "adj-batch", course_registry)
    event = conn.execute("SELECT event_id FROM economic_event").fetchone()
    event_id = event["event_id"]

    from bookkeeper.services.posting import write_entry
    # 两次不同调整
    e1 = write_entry(conn, event_id=event_id,
                     entry_type="cross_period_adjustment",
                     registry=course_registry, adjustment_version=1)
    e2 = write_entry(conn, event_id=event_id,
                     entry_type="reclass_adjustment",
                     registry=course_registry, adjustment_version=2)
    # 分别重放
    e1r = write_entry(conn, event_id=event_id,
                      entry_type="cross_period_adjustment",
                      registry=course_registry, adjustment_version=1)
    e2r = write_entry(conn, event_id=event_id,
                      entry_type="reclass_adjustment",
                      registry=course_registry, adjustment_version=2)
    assert e1 == e1r and e2 == e2r
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry"
    ).fetchone()["c"] == 3  # 原分录 + 两次调整
