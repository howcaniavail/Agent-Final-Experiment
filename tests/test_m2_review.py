"""M2 审查发现回归（M2-001—008）。"""
import subprocess
import sys
from pathlib import Path

import pytest

from bookkeeper.adapters.mock_lingguang import MockLingguangAdapter
from bookkeeper.adapters.mock_taobao import MockTaobaoAdapter
from bookkeeper.config import Profile
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services import query as query_service
from bookkeeper.services.batch import get_or_create_batch, run_batch
from bookkeeper.services.capture import (
    get_or_create_capture,
    register_gap,
    run_capture,
    run_collecting,
)
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.rules import load_registry

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "scenarios"

R1 = ("2026-12-01", "2026-12-15")


def make_order_ctx(tmp_path, scenario, coverage_start="2026-12-01"):
    source = SourceConfig(
        source_id="taobao", account_id="acc-1", source_type="order",
        adapter=MockTaobaoAdapter(scenario), coverage_start=coverage_start)
    ctx = RunContext(
        registry=load_registry(Profile.COURSE),
        evidence_store=EvidenceStore(tmp_path / "evidence"),
        lock_dir=tmp_path / "locks", sources=[source])
    return source, ctx


def make_payment_ctx(tmp_path, scenario, upstream=None,
                     upstream_path=None):
    adapter = MockLingguangAdapter(scenario, upstream=upstream,
                                   upstream_path=upstream_path)
    source = SourceConfig(
        source_id="alipay", account_id="pay-1", source_type="payment",
        adapter=adapter, coverage_start="2026-12-01")
    ctx = RunContext(
        registry=load_registry(Profile.COURSE),
        evidence_store=EvidenceStore(tmp_path / "evidence"),
        lock_dir=tmp_path / "locks", sources=[source])
    return adapter, source, ctx


# ---------------- M2-007：YAML 场景入口与空区间修正 ----------------

def test_yaml_scenario_fixture_entry(conn, tmp_path):
    """场景夹具从 YAML 文件加载并可驱动完整采集链路。"""
    source, ctx = make_order_ctx(tmp_path, FIXTURES / "taobao_ok.yaml")
    get_or_create_batch(conn, "b-yaml", "weekly")
    summary = run_collecting(conn, ctx, "b-yaml", R1[1])
    assert summary["captures"][0]["result"] == "captured"
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 1


def test_empty_declared_range_is_valid(conn, tmp_path):
    """明确声明的空区间通过校验并推进验证游标（不是失败）。"""
    source, ctx = make_order_ctx(
        tmp_path, FIXTURES / "taobao_empty_declared.yaml")
    get_or_create_batch(conn, "b-empty", "weekly")
    summary = run_collecting(conn, ctx, "b-empty", R1[1])
    assert summary["captures"][0]["result"] == "captured"
    cursor = conn.execute(
        "SELECT validated_cursor FROM source_cursor").fetchone()
    assert cursor["validated_cursor"] == R1[1]
    assert conn.execute(
        "SELECT COUNT(*) c FROM coverage_gap").fetchone()["c"] == 0


# ---------------- M2-001：游标推进与缺口解决一致 ----------------

def test_refill_resolves_gap_only_when_cursor_covers(conn, tmp_path):
    """游标覆盖成功才 resolve 缺口；被其他缺口阻断时保持 refilling。"""
    source, ctx = make_order_ctx(tmp_path, {"orders": [
        {"range": ["2026-12-01", "2026-12-09"],
         "response": {"declared_count": 0, "empty_declared": True,
                      "records": []}},
    ]})
    get_or_create_batch(conn, "b-rf", "weekly")
    g1 = register_gap(conn, source_id="taobao", account_id="acc-1",
                      range_start="2026-12-01", range_end="2026-12-08",
                      reason="truncated")
    g2 = register_gap(conn, source_id="taobao", account_id="acc-1",
                      range_start="2026-12-10", range_end="2026-12-12",
                      reason="query_failed")
    # 补采 G1（扩展到 12-09）：validated 从 None 连续推进 → resolved
    summary = run_collecting(conn, ctx, "b-rf", "2026-12-20")
    refill1 = [c for c in summary["captures"]
               if c["purpose"] == "gap_refill"][0]
    assert refill1["result"] == "captured"
    gaps = {g["gap_id"]: g["status"]
            for g in conn.execute("SELECT * FROM coverage_gap")}
    assert gaps[g1] == "resolved"
    cursor = conn.execute(
        "SELECT validated_cursor FROM source_cursor").fetchone()
    assert cursor["validated_cursor"] == "2026-12-09"
    # G2 补采区间 [12-09,12-13) 起点 > validated 12-09？连续（等于）→ 可推进
    # 但 mock 对 [12-09,12-13) 无场景 → 响应为空且未声明 → 校验失败
    assert gaps[g2] == "refilling"  # 未被错误标记 resolved


def test_gap_stays_unresolved_when_cursor_blocked(conn, tmp_path):
    """validated 游标未推进时：采集不得 completed，缺口不得 resolved。"""
    source, ctx = make_order_ctx(tmp_path, {"orders": [
        {"range": ["2026-12-14", "2026-12-19"],
         "response": {"declared_count": 0, "empty_declared": True,
                      "records": []}},
    ]})
    get_or_create_batch(conn, "b-rb", "weekly")
    gap = register_gap(conn, source_id="taobao", account_id="acc-1",
                       range_start="2026-12-15", range_end="2026-12-18",
                       reason="truncated")
    # 远端另有一个 12-01—12-10 的未解决缺口使游标停在起点
    register_gap(conn, source_id="taobao", account_id="acc-1",
                 range_start="2026-12-01", range_end="2026-12-10",
                 reason="query_failed")
    # validated=None，补采区间 [12-14,12-19) 不连续 → cursor_pending
    cid, _ = get_or_create_capture(
        conn, batch_key="b-rb", source_id="taobao", account_id="acc-1",
        range_start="2026-12-14", range_end="2026-12-19",
        capture_purpose="gap_refill", parser_version="mock-taobao-order-1.0")
    result = run_capture(conn, ctx, source, cid, refill_gap_id=gap)
    assert result == "cursor_pending"
    rec = conn.execute(
        "SELECT * FROM capture_record WHERE capture_id=?", (cid,)).fetchone()
    assert rec["capture_stage"] == "validation_done"  # 未进 completed
    assert conn.execute(
        "SELECT status FROM coverage_gap WHERE gap_id=?",
        (gap,)).fetchone()["status"] == "open"  # 未 resolved
    assert conn.execute(
        "SELECT validated_cursor FROM source_cursor"
        " WHERE source_id='taobao'").fetchone()["validated_cursor"] is None


# ---------------- M2-002：批次完成口径 ----------------

def test_batch_not_completed_when_source_fails(conn, tmp_path,
                                               course_registry):
    """认证失效：批次不得 clean completed，缺口与影响范围可查。"""
    source, ctx = make_order_ctx(tmp_path, {"orders": [
        {"range": list(R1), "fault": {"at": "auth_expired"}}]})
    summary = run_batch(conn, "b-auth", course_registry, context=ctx,
                        collect_until=R1[1])
    assert summary["result"] == "completed_with_open_issues"
    gap = conn.execute("SELECT * FROM coverage_gap").fetchone()
    assert gap["status"] == "open"
    assert gap["reason"] == "auth_expired"


# ---------------- M2-003：终态查询不自动重 ask ----------------

def test_terminal_query_no_auto_reask_over_batches(conn, tmp_path):
    """不可恢复提交连跑三批：ask 始终 1 次，生成人工处置问题。"""
    scenario = {"queries": [
        {"range": ["2026-12-01", "2026-12-22"], "submit": "crash_after_send",
         "recoverable": False,
         "answer": {"status": "ok", "declared_count": 0,
                    "empty_declared": True, "records": []}}]}
    adapter, source, ctx = make_payment_ctx(tmp_path, scenario)
    for i in range(3):
        get_or_create_batch(conn, f"b-t{i}", "weekly")
        run_collecting(conn, ctx, f"b-t{i}", "2026-12-22")
    assert adapter.ask_count == 1
    issue = conn.execute(
        "SELECT * FROM issue"
        " WHERE issue_type='manual_query_required'").fetchone()
    assert issue is not None
    # 不重复创建
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue"
        " WHERE issue_type='manual_query_required'").fetchone()["c"] == 1


# ---------------- M2-004：证据保存后 answered 前崩溃（真实子进程） ----------------

CRASH_BEFORE_ANSWERED = """
import sys, os
sys.path.insert(0, {src!r})
os.environ['BOOKKEEPER_FAULT_AT'] = 'after_evidence_before_answered'
from bookkeeper.storage.db import open_database
from bookkeeper.adapters.mock_lingguang import MockLingguangAdapter
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.rules import load_registry
from bookkeeper.services.batch import get_or_create_batch
from bookkeeper.services.capture import get_or_create_capture, run_capture
from bookkeeper.config import Profile

conn = open_database({db!r})
scenario = {scenario!r}
adapter = MockLingguangAdapter(scenario, upstream_path={up!r})
source = SourceConfig(source_id='alipay', account_id='pay-1',
    source_type='payment', adapter=adapter, coverage_start='2026-12-01')
ctx = RunContext(registry=load_registry(Profile.COURSE),
    evidence_store=EvidenceStore({ev!r}),
    lock_dir={lockdir!r}, sources=[source])
get_or_create_batch(conn, 'b-crash', 'weekly')
cid, _ = get_or_create_capture(conn, batch_key='b-crash',
    source_id='alipay', account_id='pay-1', range_start='2026-12-01',
    range_end='2026-12-22', capture_purpose='scheduled',
    parser_version='mock-lingguang-payment-1.0')
run_capture(conn, ctx, source, cid)
print('UNEXPECTED COMPLETION', flush=True)
"""

RECOVER_AFTER_ANSWERED_CRASH = """
import sys
sys.path.insert(0, {src!r})
from bookkeeper.storage.db import open_database
from bookkeeper.adapters.mock_lingguang import MockLingguangAdapter
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.rules import load_registry
from bookkeeper.services.capture import run_capture
from bookkeeper.config import Profile

conn = open_database({db!r})
# 恢复实例取答永远超时：若恢复路径调用适配器则必然失败
scenario = {{'queries': [{{'range': ['2026-12-01', '2026-12-22'],
    'answer': {{'status': 'timeout'}}}}]}}
adapter = MockLingguangAdapter(scenario, upstream_path={up!r})
source = SourceConfig(source_id='alipay', account_id='pay-1',
    source_type='payment', adapter=adapter, coverage_start='2026-12-01')
ctx = RunContext(registry=load_registry(Profile.COURSE),
    evidence_store=EvidenceStore({ev!r}),
    lock_dir={lockdir!r}, sources=[source])
cid = __import__('sqlite3')
result = run_capture(conn, ctx, source, {cid!r})
print('RESULT=' + result, flush=True)
"""


def test_evidence_saved_then_crash_before_answered(tmp_path):
    """M2-004 窗口真实子进程崩溃：恢复后 answered、证据仅一份、
    不重复调用适配器、校验可继续。"""
    db = tmp_path / "crash.db"
    ev_dir = tmp_path / "evidence"
    lock_dir = tmp_path / "locks"
    up = tmp_path / "upstream.json"
    scenario = {"queries": [
        {"range": ["2026-12-01", "2026-12-22"],
         "answer": {"status": "ok", "declared_count": 1,
                    "source_total_minor": 5000,
                    "records": [{
                        "tx_id": "tx-1", "merchant": "沃尔玛",
                        "product": "超市采买",
                        "paid_at": "2026-12-10T10:00:00+08:00",
                        "paid_amount_minor": 5000,
                        "consumption_kind": "ordinary_consumption"}]}}]}

    p1 = subprocess.run(
        [sys.executable, "-c", CRASH_BEFORE_ANSWERED.format(
            src=str(SRC), db=str(db), scenario=scenario, up=str(up),
            ev=str(ev_dir), lockdir=str(lock_dir))],
        capture_output=True, text=True)
    assert p1.returncode != 0  # 注入崩溃

    from bookkeeper.storage.db import open_database
    conn = open_database(db)
    q = conn.execute("SELECT * FROM external_query").fetchone()
    assert q["status"] == "submitted"   # 尚未 answered
    assert conn.execute(
        "SELECT COUNT(*) c FROM evidence").fetchone()["c"] == 1
    cid = q["capture_id"]
    conn.close()

    p2 = subprocess.run(
        [sys.executable, "-c", RECOVER_AFTER_ANSWERED_CRASH.format(
            src=str(SRC), db=str(db), up=str(up), ev=str(ev_dir),
            lockdir=str(lock_dir), cid=cid)],
        capture_output=True, text=True)
    assert "RESULT=captured" in p2.stdout, p2.stderr

    conn = open_database(db)
    q = conn.execute("SELECT * FROM external_query").fetchone()
    assert q["status"] == "answered"
    assert conn.execute(
        "SELECT COUNT(*) c FROM evidence").fetchone()["c"] == 1  # 证据仅一份
    rec = conn.execute(
        "SELECT * FROM capture_record WHERE capture_id=?", (cid,)).fetchone()
    assert rec["capture_stage"] == "completed"
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 1
    conn.close()


# ---------------- M2-005：重叠扩展真实生效 ----------------

def test_gap_refill_expands_range_and_dedupes(conn, tmp_path):
    """IDENTITY-006：重叠补采区间真实扩大；重叠记录按身份去重。"""
    source, ctx = make_order_ctx(tmp_path, {"orders": [
        {"range": ["2026-12-10", "2026-12-21"],
         "response": {"declared_count": 1, "records": [{
             "order_id": "order-b", "merchant": "沃尔玛",
             "product": "超市采买",
             "ordered_at": "2026-12-10T10:00:00+08:00",
             "display_amount_minor": 3000}]}},
        # 缺口 [12-05,12-10) 扩展 1 天 → [12-04,12-11)，含重叠的 order-b
        {"range": ["2026-12-04", "2026-12-11"],
         "response": {"declared_count": 2, "records": [
             {"order_id": "order-a", "merchant": "沃尔玛",
              "product": "超市采买",
              "ordered_at": "2026-12-05T10:00:00+08:00",
              "display_amount_minor": 2000},
             {"order_id": "order-b", "merchant": "沃尔玛",
              "product": "超市采买",
              "ordered_at": "2026-12-10T10:00:00+08:00",
              "display_amount_minor": 3000}]}},
    ]}, )
    # 已覆盖到 12-10（既有采集进展：双游标均已在 12-10）
    from bookkeeper.services.capture import _ensure_cursor
    _ensure_cursor(conn, "taobao", "acc-1")
    conn.execute(
        "UPDATE source_cursor SET capture_cursor='2026-12-10',"
        " validated_cursor='2026-12-10'"
        " WHERE source_id='taobao' AND account_id='acc-1'")
    get_or_create_batch(conn, "b-ov1", "weekly")
    run_collecting(conn, ctx, "b-ov1", "2026-12-21")
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 1

    # 注册缺口并补采（重叠 1 天默认生效）
    get_or_create_batch(conn, "b-ov2", "weekly")
    register_gap(conn, source_id="taobao", account_id="acc-1",
                 range_start="2026-12-05", range_end="2026-12-10",
                 reason="truncated")
    run_collecting(conn, ctx, "b-ov2", "2026-12-21")
    # 补采记录区间确实是扩展后的 [12-04,12-11)
    refill = conn.execute(
        "SELECT * FROM capture_record WHERE capture_purpose='gap_refill'"
    ).fetchone()
    assert (refill["requested_range_start"],
            refill["requested_range_end"]) == ("2026-12-04", "2026-12-11")
    # 重叠的 order-b 未重复注入，新区间的 order-a 已注入
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 2
    ids = {r["platform_record_id"] for r in conn.execute(
        "SELECT platform_record_id FROM observation")}
    assert ids == {"order-a", "order-b"}


# ---------------- M2-006：CAS 防护 ----------------

def test_cond_update_cas_and_query_id_guard(conn, tmp_path):
    """条件更新携带 status+version；query_id 只能 NULL→值一次。"""
    adapter, source, ctx = make_payment_ctx(tmp_path, {"queries": []})
    get_or_create_batch(conn, "b-cas", "weekly")
    cid, _ = get_or_create_capture(
        conn, batch_key="b-cas", source_id="alipay", account_id="pay-1",
        range_start=R1[0], range_end=R1[1], capture_purpose="scheduled",
        parser_version="mock-lingguang-payment-1.0")
    local_uuid = query_service.prepare_query(
        conn, capture_id=cid, batch_key="b-cas", source_id="alipay",
        account_id="pay-1", range_start=R1[0], range_end=R1[1])
    # 状态不匹配的 CAS 失败
    ok = query_service._cond_update(
        conn, local_uuid, "submitted", {"status": "answered"})
    assert ok is False
    # query_id 二次写入被拒绝
    query_service.submit_query(conn, adapter, local_uuid)
    ok = query_service._cond_update(
        conn, local_uuid, "submitted", {"query_id": "q-other"},
        query_id_guard=True)
    assert ok is False
    assert conn.execute(
        "SELECT query_id FROM external_query WHERE local_uuid=?",
        (local_uuid,)).fetchone()["query_id"] != "q-other"
