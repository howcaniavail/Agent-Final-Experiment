"""M2 灵光支付查询：两阶段协议、submission_unknown 两变体、不重复 ask。

覆盖验收：正常链路；提交后崩溃可恢复与不可恢复；dispatched_unknown
只取原结果；取答计数持久化；支付查询必须归属 CaptureRecord；
跨批次补采不重新 ask。
"""
import pytest

from bookkeeper.adapters.base import AdapterError
from bookkeeper.adapters.mock_lingguang import MockLingguangAdapter
from bookkeeper.config import Profile
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.batch import get_or_create_batch
from bookkeeper.services.capture import get_or_create_capture, run_capture
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.rules import load_registry

R1 = ("2026-12-01", "2026-12-22")
ANSWER = {
    "status": "ok",
    "declared_count": 1,
    "source_total_minor": 5000,
    "records": [{
        "tx_id": "tx-1", "merchant": "沃尔玛", "product": "超市采买",
        "paid_at": "2026-12-10T10:00:00+08:00", "paid_amount_minor": 5000,
        "consumption_kind": "ordinary_consumption",
    }],
}


def make_ctx(tmp_path, scenario, upstream=None):
    adapter = MockLingguangAdapter(scenario, upstream=upstream)
    source = SourceConfig(
        source_id="alipay", account_id="pay-1", source_type="payment",
        adapter=adapter, coverage_start="2026-12-01")
    ctx = RunContext(
        registry=load_registry(Profile.COURSE),
        evidence_store=EvidenceStore(tmp_path / "evidence"),
        lock_dir=tmp_path / "locks", sources=[source])
    return adapter, source, ctx


def _cap(conn, batch="b-q1"):
    get_or_create_batch(conn, batch, "weekly")
    cid, _ = get_or_create_capture(
        conn, batch_key=batch, source_id="alipay", account_id="pay-1",
        range_start=R1[0], range_end=R1[1], capture_purpose="scheduled",
        parser_version="mock-lingguang-payment-1.0")
    return cid


def test_lingguang_happy_path(conn, tmp_path):
    """正常链路：prepare→submit→get_answer→证据→校验→游标→观察入账就绪。"""
    adapter, source, ctx = make_ctx(
        tmp_path, {"queries": [{"range": list(R1), "answer": ANSWER}]})
    cid = _cap(conn)
    assert run_capture(conn, ctx, source, cid) == "captured"
    q = conn.execute("SELECT * FROM external_query").fetchone()
    assert q["status"] == "answered"
    assert q["capture_id"] == cid           # 查询归属采集记录
    assert q["query_id"] is not None
    rec = conn.execute(
        "SELECT * FROM capture_record WHERE capture_id=?", (cid,)).fetchone()
    assert rec["capture_stage"] == "completed"
    assert q["evidence_id"] == rec["evidence_id"]  # 证据关系一致
    obs = conn.execute(
        "SELECT * FROM observation WHERE platform_record_id='tx-1'"
    ).fetchone()
    assert obs is not None
    assert adapter.ask_count == 1


def test_submission_unknown_recoverable(conn, tmp_path):
    """提交后崩溃（query_id 未保存）→ submission_unknown →
    本地 UUID 恢复原查询 → 取答成功；全程只 ask 一次。"""
    scenario = {"queries": [
        {"range": list(R1), "submit": "crash_after_send", "answer": ANSWER}]}
    adapter, source, ctx = make_ctx(tmp_path, scenario)
    cid = _cap(conn)
    assert run_capture(conn, ctx, source, cid) == "captured"
    assert adapter.ask_count == 1
    q = conn.execute("SELECT * FROM external_query").fetchone()
    assert q["status"] == "answered"
    assert q["query_id"] is not None


def test_submission_unknown_unrecoverable_no_reask(conn, tmp_path):
    """上游无法找回 → 不重新 ask，查询 failed，缺口登记，等待补证路径。"""
    upstream = {}
    scenario = {"queries": [
        {"range": list(R1), "submit": "crash_after_send",
         "recoverable": False, "answer": ANSWER}]}
    adapter, source, ctx = make_ctx(tmp_path, scenario, upstream)
    cid = _cap(conn)
    assert run_capture(conn, ctx, source, cid) == "failed"
    assert adapter.ask_count == 1  # 未重新 ask
    q = conn.execute("SELECT * FROM external_query").fetchone()
    assert q["status"] == "failed"
    assert q["last_error"] == "unrecoverable_submission"
    gap = conn.execute("SELECT * FROM coverage_gap").fetchone()
    assert gap["reason"] == "query_failed"


def test_dispatched_unknown_no_reask_across_batches(conn, tmp_path):
    """dispatched_unknown：本批失败登记缺口；下批续取原 query_id，
    不重新 ask，成功后链路完成。"""
    scenario = {"queries": [
        {"range": list(R1),
         "answer": {"status": "dispatched_unknown"}}]}
    adapter, source, ctx = make_ctx(tmp_path, scenario)
    cid1 = _cap(conn, "b-d1")
    assert run_capture(conn, ctx, source, cid1) == "failed"
    q = conn.execute("SELECT * FROM external_query").fetchone()
    assert q["status"] == "submitted"      # 已提交，等待取答
    assert q["get_answer_attempts"] == 1   # 计数已持久化

    # 下一批次：上游答案就绪；复用原查询（不重新 ask）
    scenario["queries"][0]["answer"] = ANSWER
    get_or_create_batch(conn, "b-d2", "weekly")
    gap = conn.execute("SELECT * FROM coverage_gap").fetchone()
    conn.execute(
        "UPDATE coverage_gap SET status='refilling' WHERE gap_id=?",
        (gap["gap_id"],))
    cid2, _ = get_or_create_capture(
        conn, batch_key="b-d2", source_id="alipay", account_id="pay-1",
        range_start=R1[0], range_end=R1[1], capture_purpose="gap_refill",
        parser_version="mock-lingguang-payment-1.0")
    # 补采流程排除自身缺口阻断（M2-001）
    assert run_capture(conn, ctx, source, cid2,
                       refill_gap_id=gap["gap_id"]) == "captured"
    assert adapter.ask_count == 1           # 全程一次 ask
    q2 = conn.execute(
        "SELECT * FROM external_query").fetchone()
    assert q2["status"] == "answered"
    assert q2["get_answer_attempts"] == 2   # 计数延续，未被重置
    assert q2["query_id"] == q["query_id"]  # 原 query_id


def test_query_id_written_once(conn, tmp_path):
    """query_id 只允许 NULL→值 一次写入，不得更换。"""
    adapter, source, ctx = make_ctx(
        tmp_path, {"queries": [{"range": list(R1), "answer": ANSWER}]})
    cid = _cap(conn)
    from bookkeeper.services import query as query_service
    local_uuid = query_service.prepare_query(
        conn, capture_id=cid, batch_key="b-q1", source_id="alipay",
        account_id="pay-1", range_start=R1[0], range_end=R1[1])
    query_service.submit_query(conn, adapter, local_uuid)
    first = conn.execute(
        "SELECT query_id FROM external_query WHERE local_uuid=?",
        (local_uuid,)).fetchone()["query_id"]
    # 重复提交：不重复 ask，query_id 不变
    query_service.submit_query(conn, adapter, local_uuid)
    again = conn.execute(
        "SELECT query_id FROM external_query WHERE local_uuid=?",
        (local_uuid,)).fetchone()["query_id"]
    assert again == first
    assert adapter.ask_count == 1


def test_get_answer_attempt_limit(conn, tmp_path):
    """取答最多 5 次，达到上限转 expired；次数调用前持久化。"""
    scenario = {"queries": [
        {"range": list(R1), "answer": {"status": "timeout"}}]}
    adapter, source, ctx = make_ctx(tmp_path, scenario)
    cid = _cap(conn)
    from bookkeeper.services import query as query_service
    local_uuid = query_service.prepare_query(
        conn, capture_id=cid, batch_key="b-q1", source_id="alipay",
        account_id="pay-1", range_start=R1[0], range_end=R1[1])
    query_service.submit_query(conn, adapter, local_uuid)
    for _ in range(5):
        status, _ = query_service.get_answer(
            conn, adapter, local_uuid, lambda raw: "evi-x")
    status, _ = query_service.get_answer(
        conn, adapter, local_uuid, lambda raw: "evi-x")
    assert status == "expired"
    q = conn.execute(
        "SELECT get_answer_attempts FROM external_query"
        " WHERE local_uuid=?", (local_uuid,)).fetchone()
    assert q["get_answer_attempts"] == 5
