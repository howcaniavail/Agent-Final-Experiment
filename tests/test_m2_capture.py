"""M2 采集链路：CaptureRecord 幂等、断点恢复、双游标、缺口。

覆盖验收：capture_key 复用/新尝试；淘宝重叠重采恢复；
capture_cursor 越过已登记缺口但不越过未登记缺口；
validated_cursor 不越过 open/refilling 缺口；锚点未找到登记缺口；
截断响应推进 capture 但登记缺口且 validated 不推进。
"""
import pytest

from bookkeeper.adapters.mock_taobao import MockTaobaoAdapter
from bookkeeper.config import Profile
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.batch import get_or_create_batch
from bookkeeper.services.capture import (
    advance_capture_cursor,
    advance_validated_cursor,
    get_or_create_capture,
    run_capture,
    run_collecting,
)
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.rules import load_registry

R1 = ("2026-12-01", "2026-12-15")
R2 = ("2026-12-15", "2026-12-18")
R3 = ("2026-12-18", "2026-12-21")

ORDER_OK = {
    "records": [{
        "order_id": "order-1", "merchant": "沃尔玛", "product": "超市采买",
        "ordered_at": "2026-12-10T10:00:00+08:00",
        "display_amount_minor": 5000,
    }],
}


def make_ctx(tmp_path, scenario, **overrides):
    source = SourceConfig(
        source_id="taobao", account_id="acc-1", source_type="order",
        adapter=MockTaobaoAdapter(scenario),
        coverage_start="2026-12-01", **overrides)
    return source, RunContext(
        registry=load_registry(Profile.COURSE),
        evidence_store=EvidenceStore(tmp_path / "evidence"),
        lock_dir=tmp_path / "locks",
        sources=[source],
    )


def _cap(conn, batch, start, end, purpose="scheduled", attempt_no=1):
    get_or_create_batch(conn, batch, "weekly")
    return get_or_create_capture(
        conn, batch_key=batch, source_id="taobao", account_id="acc-1",
        range_start=start, range_end=end, capture_purpose=purpose,
        attempt_no=attempt_no, parser_version="mock-taobao-order-1.0")


def test_capture_key_reuse_and_new_attempt(conn, tmp_path):
    """相同 capture_key+attempt_no 复用原记录；显式新 attempt 才新增。"""
    source, ctx = make_ctx(tmp_path, {"orders": []})
    cid1, created1 = _cap(conn, "b-c1", *R1)
    cid2, created2 = _cap(conn, "b-c1", *R1)
    assert created1 and not created2
    assert cid1 == cid2
    cid3, created3 = _cap(conn, "b-c1", *R1, attempt_no=2)
    assert created3 and cid3 != cid1
    assert conn.execute(
        "SELECT COUNT(*) c FROM capture_record"
    ).fetchone()["c"] == 2


def test_taobao_happy_path_full_chain(conn, tmp_path):
    """完整链路：采集→证据→游标→校验→观察注入→事项可入账。"""
    source, ctx = make_ctx(tmp_path, {"orders": [
        {"range": list(R1), "response": ORDER_OK}]})
    cid, _ = _cap(conn, "b-ok", *R1)
    result = run_capture(conn, ctx, source, cid)
    assert result == "captured"
    rec = conn.execute(
        "SELECT * FROM capture_record WHERE capture_id=?", (cid,)).fetchone()
    assert rec["capture_stage"] == "completed"
    assert rec["validation_status"] == "passed"
    assert rec["parsed_count"] == 1
    cursor = conn.execute(
        "SELECT * FROM source_cursor WHERE source_id='taobao'").fetchone()
    assert cursor["capture_cursor"] == R1[1]
    assert cursor["validated_cursor"] == R1[1]
    obs = conn.execute(
        "SELECT * FROM observation WHERE capture_id=?", (cid,)).fetchone()
    assert obs is not None  # 观察归属采集记录，可追溯


def test_truncated_advances_capture_but_not_validated(conn, tmp_path):
    """截断：证据已存可推 capture_cursor，但登记缺口且 validated 不推进。"""
    source, ctx = make_ctx(tmp_path, {"orders": [
        {"range": list(R2),
         "response": {"declared_count": 3, "records": [{}]}}]})
    cid, _ = _cap(conn, "b-tr", *R2)
    result = run_capture(conn, ctx, source, cid)
    assert result == "failed"
    rec = conn.execute(
        "SELECT * FROM capture_record WHERE capture_id=?", (cid,)).fetchone()
    assert rec["capture_stage"] == "capture_cursor_advanced"  # 最后成功阶段保留
    assert rec["failed_at_stage"] == "validation_done"
    cursor = conn.execute(
        "SELECT * FROM source_cursor WHERE source_id='taobao'").fetchone()
    assert cursor["capture_cursor"] == R2[1]
    assert cursor["validated_cursor"] is None
    gap = conn.execute("SELECT * FROM coverage_gap").fetchone()
    assert gap["reason"] == "truncated"
    assert gap["status"] == "open"


def test_cursor_may_cross_registered_but_not_unregistered_gap(conn,
                                                              tmp_path):
    """capture_cursor 可越过已登记缺口；未登记缺口处被拒绝。"""
    source, ctx = make_ctx(tmp_path, {"orders": []})
    _cap(conn, "b-cur", *R2)
    cid = conn.execute(
        "SELECT capture_id FROM capture_record").fetchone()["capture_id"]
    conn.execute(
        "UPDATE capture_record SET capture_status='failed'")
    # 未登记缺口：推进越过该区间必须被拒绝
    with pytest.raises(ValueError):
        advance_capture_cursor(conn, source_id="taobao", account_id="acc-1",
                               new_end=R3[1])
    # 登记后允许越过
    from bookkeeper.services.capture import register_gap
    register_gap(conn, source_id="taobao", account_id="acc-1",
                 range_start=R2[0], range_end=R2[1], reason="truncated")
    advance_capture_cursor(conn, source_id="taobao", account_id="acc-1",
                           new_end=R3[1])
    cursor = conn.execute(
        "SELECT capture_cursor FROM source_cursor").fetchone()
    assert cursor["capture_cursor"] == R3[1]


def test_validated_cursor_never_crosses_unresolved_gap(conn, tmp_path):
    """12-21/12-14 场景：capture 已到 12-21，validated 停在缺口前。"""
    source, ctx = make_ctx(tmp_path, {"orders": [
        {"range": list(R1), "response": ORDER_OK},
        {"range": list(R3), "response": ORDER_OK}]})
    cid1, _ = _cap(conn, "b-v1", *R1)
    assert run_capture(conn, ctx, source, cid1) == "captured"
    # 中间区间登记开放缺口（未解决）
    from bookkeeper.services.capture import register_gap
    register_gap(conn, source_id="taobao", account_id="acc-1",
                 range_start=R2[0], range_end=R2[1], reason="truncated")
    cid3, _ = _cap(conn, "b-v1", *R3)
    # 游标未推进时不得 completed（M2-001）：校验通过但停留 validation_done
    assert run_capture(conn, ctx, source, cid3) == "cursor_pending"
    rec3 = conn.execute(
        "SELECT * FROM capture_record WHERE capture_id=?", (cid3,)).fetchone()
    assert rec3["capture_stage"] == "validation_done"
    assert rec3["capture_status"] == "captured"
    cursor = conn.execute(
        "SELECT * FROM source_cursor WHERE source_id='taobao'").fetchone()
    assert cursor["capture_cursor"] == R3[1]        # 12-21
    assert cursor["validated_cursor"] == R1[1]      # 12-15，不越过缺口


def test_taobao_crash_before_evidence_save_allows_recapture(conn,
                                                            tmp_path):
    """adapter_called 崩溃（响应未落盘）：淘宝允许重叠重采并去重。"""
    scenario = {"orders": [
        {"range": list(R1),
         "fault": {"at": "after_answer_before_evidence_save"},
         "response": ORDER_OK}]}
    source, ctx = make_ctx(tmp_path, scenario)
    cid, _ = _cap(conn, "b-crash", *R1)
    assert run_capture(conn, ctx, source, cid) == "failed"
    rec = conn.execute(
        "SELECT * FROM capture_record WHERE capture_id=?", (cid,)).fetchone()
    assert rec["capture_stage"] == "task_created"  # 最后成功阶段未被覆盖
    assert rec["failed_at_stage"] == "adapter_called"

    # 平台恢复后原记录恢复：允许重新调用适配器（重叠重采）
    scenario["orders"][0]["fault"] = None
    # 缺口仍 open：validated 不越过，cursor_pending（M2-001 正确行为）
    assert run_capture(conn, ctx, source, cid) == "cursor_pending"
    assert len(source.adapter.calls) == 2  # 重采一次
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 1  # 去重

    # 缺口经补采流程解决：排除自身阻断后游标推进、缺口 resolved
    from bookkeeper.services.capture import run_collecting
    get_or_create_batch(conn, "b-crash2", "weekly")
    summary = run_collecting(conn, ctx, "b-crash2", R1[1])
    refill = [c for c in summary["captures"] if c["purpose"] == "gap_refill"]
    assert refill and refill[0]["result"] == "captured"
    assert conn.execute(
        "SELECT status FROM coverage_gap").fetchone()["status"] == "resolved"
    assert conn.execute(
        "SELECT validated_cursor FROM source_cursor"
        " WHERE source_id='taobao'").fetchone()["validated_cursor"] is not None


def test_anchor_not_found_registers_gap(conn, tmp_path):
    source, ctx = make_ctx(tmp_path, {"orders": [
        {"range": list(R1), "fault": {"at": "anchor_not_found"}}]})
    cid, _ = _cap(conn, "b-anchor", *R1)
    assert run_capture(conn, ctx, source, cid) == "failed"
    gap = conn.execute("SELECT * FROM coverage_gap").fetchone()
    assert gap["reason"] == "anchor_not_found"


def test_gap_refill_priority_and_resolution(conn, tmp_path):
    """下一批次缺口优先补采；成功后缺口 resolved、游标连续推进。"""
    scenario = {"orders": [
        {"range": list(R1), "fault": {"at": "before_call"},
         "response": ORDER_OK}]}
    source, ctx = make_ctx(tmp_path, scenario)
    get_or_create_batch(conn, "b-g1", "weekly")
    summary = run_collecting(conn, ctx, "b-g1", R1[1])
    assert summary["captures"][0]["result"] == "failed"
    assert conn.execute(
        "SELECT status FROM coverage_gap").fetchone()["status"] == "open"

    # 平台恢复，下一批次补采
    scenario["orders"][0]["fault"] = None
    get_or_create_batch(conn, "b-g2", "weekly")
    summary2 = run_collecting(conn, ctx, "b-g2", R1[1])
    refill = [c for c in summary2["captures"]
              if c["purpose"] == "gap_refill"]
    assert refill and refill[0]["result"] == "captured"
    assert conn.execute(
        "SELECT status FROM coverage_gap").fetchone()["status"] == "resolved"
