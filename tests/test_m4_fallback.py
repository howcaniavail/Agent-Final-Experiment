"""M4-B：完整兜底矩阵、无进展触发、创建守卫与重开。

对应样本：samples/interaction_m4/fallback_samples.yaml（FB-001—014）。
"""
import json

import pytest
from conftest import inject

from bookkeeper.adapters.mock_taobao import MockTaobaoAdapter
from bookkeeper.domain.enums import EventStatus, IssueStatus
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.batch import get_or_create_batch, run_batch
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.interaction import (
    _ensure_issue,
    answer_issue,
    build_interaction_pack,
    reopen_issue,
    request_evidence_supplement,
    submit_feedback,
)
from bookkeeper.services.capture import (
    declare_coverage,
    get_or_create_capture,
    register_gap,
    run_capture,
)
from bookkeeper.services.interaction import derive_supplement_list

TARGET = "2026-12"


def _pay(paid_at, amount=3000, **extra):
    base = {"merchant": "未知商户XYZ", "paid_at": paid_at,
            "paid_amount_minor": amount,
            "consumption_kind": "ordinary_consumption"}
    base.update(extra)
    return base


def _single_issue(conn, issue_type):
    return conn.execute(
        "SELECT * FROM issue WHERE issue_type=?", (issue_type,)
    ).fetchone()


def _set_attempts(conn, issue_id, attempts=3):
    conn.execute("UPDATE issue SET attempt_count=? WHERE issue_id=?",
                 (attempts, issue_id))


def _fallback_record(conn, issue_id):
    return json.loads(conn.execute(
        "SELECT fallback_record FROM issue WHERE issue_id=?",
        (issue_id,)).fetchone()["fallback_record"])


def _run_until_deferred(conn, registry, issue_type, prefix, batches=4):
    """连续跑批使指定类型问题到期兜底，返回该问题行。"""
    for i in range(batches):
        run_batch(conn, f"{prefix}-{i}", registry, target_period=TARGET)
    return _single_issue(conn, issue_type)


# ---------------- FB-001/002/003：事实性未决 ----------------

def test_amount_unknown_deferred_unposted(conn, course_registry):
    """FB-001：金额未决 → deferred_unposted，零分录。"""
    inject(conn, record_type="payment", record_id="tx-f1",
           normalized={"merchant": "沃尔玛",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "consumption_kind": "ordinary_consumption"})
    issue = _run_until_deferred(conn, course_registry, "amount_unknown",
                                "f1")
    assert issue["status"] == IssueStatus.DEFERRED.value
    assert _fallback_record(conn, issue["issue_id"])["action"] == \
        "event_deferred_unposted"
    event = conn.execute("SELECT status FROM economic_event").fetchone()
    assert event["status"] == EventStatus.DEFERRED_UNPOSTED.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0


def test_consumption_kind_deferred_unposted(conn, course_registry):
    """FB-002：消费属性未决 → 搁置例外，不猜为消费。"""
    inject(conn, record_type="payment", record_id="tx-f2",
           normalized={"merchant": "某商户",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "paid_amount_minor": 1500,
                       "consumption_kind": "undetermined"})
    issue = _run_until_deferred(conn, course_registry,
                                "consumption_kind_unknown", "f2")
    assert issue["status"] == IssueStatus.DEFERRED.value
    event = conn.execute("SELECT status FROM economic_event").fetchone()
    assert event["status"] == EventStatus.DEFERRED_UNPOSTED.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0


def test_link_ambiguous_conservative(conn, course_registry):
    """FB-003：关联冲突到期 → 保守搁置，不按未关联消费入账。"""
    inject(conn, record_type="payment", record_id="tx-f3",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    run_batch(conn, "f3-0", course_registry, target_period=TARGET)
    # 构造关联冲突形态（等价于 reconcile 的 ambiguous_blocked 产物）
    conn.execute(
        "UPDATE economic_event SET status='blocked',"
        " match_status='ambiguous_blocked'")
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution,"
        " fallback_record)"
        " SELECT 'iss-link-1','link_ambiguous',scope,'pending',1,3,0,"
        " NULL,origin_period,1,'[]',NULL,NULL FROM issue"
        " WHERE issue_type='classification'")
    conn.execute("DELETE FROM issue WHERE issue_type='classification'")
    run_batch(conn, "f3-1", course_registry, target_period=TARGET)
    issue = _single_issue(conn, "link_ambiguous")
    assert issue["status"] == IssueStatus.DEFERRED.value
    assert _fallback_record(conn, issue["issue_id"])["action"] == \
        "event_deferred_unposted"
    event = conn.execute("SELECT status FROM economic_event").fetchone()
    assert event["status"] == EventStatus.DEFERRED_UNPOSTED.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0


# ---------------- FB-004：复合未决协调 ----------------

def test_compound_no_classification_fallback(conn, course_registry):
    """FB-004：金额未决＋分类未决 → 分类兜底不抢跑，事实兜底协调。"""
    inject(conn, record_type="payment", record_id="tx-f4",
           normalized={"merchant": "未知商户XYZ",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "f4-0", course_registry, target_period=TARGET)
    amt = _single_issue(conn, "amount_unknown")
    assert amt is not None
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    # 复合形态：同事项补一条分类问题（事实未决时自然流程不生成，
    # 此处按 #8 协调场景直接构造）
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution,"
        " fallback_record) VALUES ('iss-f4-cls','classification',?,"
        " 'pending',1,3,0,NULL,?,1,'[]',NULL,NULL)",
        (f"event:{event['event_id']}", event["origin_period"]))
    # 分类问题先到期：不得借分类兜底入账
    run_batch(conn, "f4-1", course_registry, target_period=TARGET)
    cls = conn.execute(
        "SELECT * FROM issue WHERE issue_id='iss-f4-cls'").fetchone()
    assert cls["status"] == IssueStatus.PENDING.value  # 等待事实兜底
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0
    # 金额问题到期：事实兜底 → 协调分类问题
    _set_attempts(conn, amt["issue_id"], 3)
    run_batch(conn, "f4-2", course_registry, target_period=TARGET)
    cls = conn.execute(
        "SELECT * FROM issue WHERE issue_id='iss-f4-cls'").fetchone()
    amt = _single_issue(conn, "amount_unknown")
    assert amt["status"] == IssueStatus.DEFERRED.value
    assert cls["status"] == IssueStatus.DEFERRED.value
    record = _fallback_record(conn, cls["issue_id"])
    assert record["action"] == "superseded_by_event_fact_fallback"
    assert record["detail"]["trigger_issue_id"] == amt["issue_id"]
    event = conn.execute("SELECT status FROM economic_event").fetchone()
    assert event["status"] == EventStatus.DEFERRED_UNPOSTED.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0


# ---------------- FB-006：事项级补证分流 ----------------

def test_event_supplement_classification_path(conn, course_registry):
    """FB-006a：仅缺分类证据的事项级补证 → 分类兜底入账。"""
    inject(conn, record_type="payment", record_id="tx-f6",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    run_batch(conn, "f6-0", course_registry, target_period=TARGET)
    cls = _single_issue(conn, "classification")
    supp_id = request_evidence_supplement(
        conn, issue_id=cls["issue_id"], needed_fields=["product"])
    conn.execute("DELETE FROM issue WHERE issue_id=?",
                 (cls["issue_id"],))  # 隔离：只留补证问题
    _set_attempts(conn, supp_id, 3)
    run_batch(conn, "f6-1", course_registry, target_period=TARGET)
    issue = _single_issue(conn, "evidence_supplement")
    assert issue["status"] == IssueStatus.DEFERRED.value
    assert _fallback_record(conn, supp_id)["action"] == \
        "classification_fallback"
    event = conn.execute(
        "SELECT status, classification_status FROM economic_event"
    ).fetchone()
    assert event["status"] == EventStatus.POSTED.value
    assert event["classification_status"] == "provisional"


def test_event_supplement_fact_path(conn, course_registry):
    """FB-006b：事实未决的事项级补证 → 事实兜底，零分录。"""
    inject(conn, record_type="payment", record_id="tx-f6b",
           normalized={"merchant": "某商户",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "paid_amount_minor": 1500,
                       "consumption_kind": "undetermined"})
    run_batch(conn, "f6b-0", course_registry, target_period=TARGET)
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    # 事项级补证问题（消费属性未决 → 事实路径）
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution,"
        " fallback_record) VALUES ('iss-f6b-supp','evidence_supplement',"
        " ?,'pending',0,3,0,NULL,?,1,'[]',NULL,NULL)",
        (f"event:{event['event_id']}", event["origin_period"]))
    conn.execute("DELETE FROM issue WHERE issue_type="
                 "'consumption_kind_unknown'")
    run_batch(conn, "f6b-1", course_registry, target_period=TARGET)
    assert _fallback_record(conn, "iss-f6b-supp")["action"] == \
        "event_deferred_unposted"
    assert conn.execute("SELECT status FROM economic_event"
                        ).fetchone()["status"] == \
        EventStatus.DEFERRED_UNPOSTED.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0


# ---------------- FB-007：来源级停止追问＋缺口保持 open ----------------

def test_source_supplement_stops_asks_gap_open(conn, course_registry):
    """FB-007：来源补证到期停止追问；缺口 open；重复派生不新建。"""
    declare_coverage(conn, declaration_id="d-f7", profile="course",
                     sources=[{
                         "source_id": "taobao", "account_id": "acc-1",
                         "source_type": "taobao_order",
                         "account_owner": "tester",
                         "payment_methods_covered": ["alipay"],
                         "coverage_start": "2026-12-01",
                         "coverage_status": "declared_complete",
                     }])
    register_gap(conn, source_id="taobao", account_id="acc-1",
                 range_start="2026-12-15", range_end="2026-12-18",
                 reason="auth_expired")
    items = derive_supplement_list(conn, "course")
    assert len(items) == 1
    issue_id = items[0]["issue_id"]
    _set_attempts(conn, issue_id, 3)
    run_batch(conn, "f7-0", course_registry, target_period=TARGET)
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_id=?", (issue_id,)).fetchone()
    assert issue["status"] == IssueStatus.DEFERRED.value
    record = _fallback_record(conn, issue_id)
    assert record["action"] == "stop_routine_ask_keep_gap_open"
    # 缺口保持 open
    assert conn.execute(
        "SELECT status FROM coverage_gap").fetchone()["status"] == "open"
    # 反复派生不新建问题、不重新计数
    assert derive_supplement_list(conn, "course") != []
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue"
        " WHERE issue_type='evidence_supplement'").fetchone()["c"] == 1
    # 通知注明缺口仍存在
    run_batch(conn, "f7-1", course_registry, target_period=TARGET)
    pack = build_interaction_pack(conn, batch_key="f7-1",
                                  registry=course_registry)
    notes = [i for i in pack["sections"]["fallback_notifications"]]
    assert len(notes) == 1
    assert "缺口仍存在" in notes[0]["note"]


def test_successful_refill_reopens_source_issues_with_evidence(
        conn, tmp_path, course_registry):
    """R-M4-CORE-2：补采成功以新证据重开原问题，取消项与重放不变。"""
    start, end = "2026-12-15", "2026-12-18"
    gap_id = register_gap(conn, source_id="taobao", account_id="acc-1",
                          range_start=start, range_end=end,
                          reason="query_failed")
    scope = f"source_range:taobao:acc-1:{start}:{end}"
    issue_rows = [
        ("iss-refill-manual", "manual_query_required", "deferred", 1, 3, 2),
        ("iss-refill-resolved", "evidence_supplement", "resolved", 2, 2, 1),
        ("iss-refill-cancelled", "evidence_supplement", "cancelled", 1, 1, 1),
    ]
    for issue_id, issue_type, status, version, attempts, no_progress in issue_rows:
        conn.execute(
            "INSERT INTO issue (issue_id, issue_type, scope, status,"
            " blocking_flag, attempt_count, no_progress_count, deadline,"
            " origin_period, version, evidence_refs, resolution,"
            " fallback_record) VALUES (?,?,?,?,0,?,?,NULL,'2026-12',?,"
            " '[]',NULL,?)",
            (issue_id, issue_type, scope, status, attempts, no_progress,
             version,
             json.dumps({"action": "stop_routine_ask_keep_gap_open",
                         "fallback_version": 1})
             if status == "deferred" else None))

    adapter = MockTaobaoAdapter({"orders": [{
        "range": [start, end],
        "response": {"records": [{
            "order_id": "order-refill", "merchant": "沃尔玛",
            "product": "超市采买",
            "ordered_at": "2026-12-16T10:00:00+08:00",
            "display_amount_minor": 5000}]},
    }]})
    source = SourceConfig(
        source_id="taobao", account_id="acc-1", source_type="order",
        adapter=adapter, coverage_start=start)
    ctx = RunContext(
        registry=course_registry,
        evidence_store=EvidenceStore(tmp_path / "evidence"),
        lock_dir=tmp_path / "locks", sources=[source])
    get_or_create_batch(conn, "refill-reopen", "weekly", TARGET)
    capture_id, _ = get_or_create_capture(
        conn, batch_key="refill-reopen", source_id="taobao",
        account_id="acc-1", range_start=start, range_end=end,
        capture_purpose="gap_refill", parser_version="mock-taobao-order-1.0")
    conn.execute("UPDATE coverage_gap SET status='refilling' WHERE gap_id=?",
                 (gap_id,))

    assert run_capture(conn, ctx, source, capture_id,
                       refill_gap_id=gap_id) == "captured"
    evidence_id = conn.execute(
        "SELECT evidence_id FROM capture_record WHERE capture_id=?",
        (capture_id,)).fetchone()["evidence_id"]
    assert evidence_id is not None
    assert conn.execute(
        "SELECT status FROM coverage_gap WHERE gap_id=?",
        (gap_id,)).fetchone()["status"] == "resolved"
    for issue_id, expected_version in (
            ("iss-refill-manual", 2), ("iss-refill-resolved", 3)):
        issue = conn.execute(
            "SELECT * FROM issue WHERE issue_id=?", (issue_id,)).fetchone()
        assert issue["status"] == IssueStatus.OPEN.value
        assert issue["version"] == expected_version
        assert evidence_id in json.loads(issue["evidence_refs"])
        reopen_audit = conn.execute(
            "SELECT decision FROM audit_record WHERE action='reopen_issue'"
            " AND issue_id=? ORDER BY timestamp DESC LIMIT 1",
            (issue_id,)).fetchone()
        assert reopen_audit is not None
        assert evidence_id in json.loads(reopen_audit["decision"])[
            "evidence_refs"]
    cancelled = conn.execute(
        "SELECT status, version FROM issue WHERE issue_id='iss-refill-cancelled'"
    ).fetchone()
    assert cancelled["status"] == IssueStatus.CANCELLED.value
    assert cancelled["version"] == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE scope=?", (scope,)
    ).fetchone()["c"] == 3
    pack = build_interaction_pack(conn, batch_key="refill-reopen",
                                  registry=course_registry)
    assert pack["sections"]["fallback_notifications"] == []

    assert run_capture(conn, ctx, source, capture_id,
                       refill_gap_id=gap_id) == "captured"
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE action='reopen_issue'"
        " AND issue_id IN ('iss-refill-manual','iss-refill-resolved')"
    ).fetchone()["c"] == 2
    versions = conn.execute(
        "SELECT version FROM issue WHERE issue_id IN"
        " ('iss-refill-manual','iss-refill-resolved') ORDER BY issue_id"
    ).fetchall()
    assert [r["version"] for r in versions] == [2, 3]
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE scope=?", (scope,)
    ).fetchone()["c"] == 3


# ---------------- FB-008：已入账解析差异 ----------------

def test_parse_diff_retain_original_ledger(conn, course_registry):
    """FB-008：parse_diff 到期 → 原分录不变，差异引用保留。"""
    inject(conn, record_type="payment", record_id="tx-f8",
           normalized={"merchant": "沃尔玛", "product": "超市采买",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "paid_amount_minor": 2000,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "f8-0", course_registry, target_period=TARGET)
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    assert event["status"] == EventStatus.POSTED.value
    # 构造已入账解析差异问题（等价 structuring 产物）
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution,"
        " fallback_record) VALUES ('iss-pd-1','parse_diff_posted_event',"
        " ?, 'pending', 1, 3, 0, NULL, ?, 1, '[]', NULL, NULL)",
        (f"event:{event['event_id']}", event["origin_period"]))
    run_batch(conn, "f8-1", course_registry, target_period=TARGET)
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_id='iss-pd-1'").fetchone()
    assert issue["status"] == IssueStatus.DEFERRED.value
    assert _fallback_record(conn, "iss-pd-1")["action"] == \
        "retain_original_ledger"
    entries = conn.execute("SELECT * FROM ledger_entry").fetchall()
    assert len(entries) == 1
    assert entries[0]["amount_minor"] == 2000
    assert entries[0]["adjustment_version"] == 0


# ---------------- FB-009：未知问题类型 ----------------

def test_unknown_issue_type_no_default_fallback(conn, course_registry):
    """FB-009：未知类型 → 规格错误，不默认分类兜底，批次不 failed。"""
    inject(conn, record_type="payment", record_id="tx-f9",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    run_batch(conn, "f9-0", course_registry, target_period=TARGET)
    conn.execute("DELETE FROM issue")
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution,"
        " fallback_record)"
        " SELECT 'iss-x','mystery_type','event:'||event_id,'pending',"
        " 1,3,0,NULL,origin_period,1,'[]',NULL,NULL"
        " FROM economic_event")
    summary = run_batch(conn, "f9-1", course_registry, target_period=TARGET)
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_id='iss-x'").fetchone()
    assert issue["status"] == IssueStatus.PENDING.value  # 不默认兜底
    assert issue["fallback_record"] is None
    exc = conn.execute(
        "SELECT * FROM exception_record WHERE error_code="
        "'unknown_issue_type' AND level='L2'").fetchone()
    assert exc is not None
    assert summary["result"] != "failed"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0


# ---------------- FB-010：N..N+3 完整时序 ----------------

def test_timeline_final_ask_then_fallback_next_batch(conn, course_registry):
    """FB-010：逐批断言计数、final_ask、问题状态与兜底发生批次。"""
    inject(conn, record_type="payment", record_id="tx-f10",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    s1 = run_batch(conn, "t-0", course_registry, target_period=TARGET)
    assert conn.execute("SELECT attempt_count FROM issue"
                        ).fetchone()["attempt_count"] == 1
    # 本批全部阻断 → awaiting（M4-C）；投递已完成（attempt=1）
    assert s1["result"] == "awaiting_feedback"
    s2 = run_batch(conn, "t-1", course_registry, target_period=TARGET)
    assert conn.execute("SELECT attempt_count FROM issue"
                        ).fetchone()["attempt_count"] == 2
    assert s2["fallback"]["deferred"] == []
    s3 = run_batch(conn, "t-2", course_registry, target_period=TARGET)
    row = conn.execute("SELECT attempt_count, status FROM issue").fetchone()
    assert row["attempt_count"] == 3
    assert row["status"] == IssueStatus.PENDING.value
    assert s3["fallback"]["deferred"] == []  # 最终重提批次不兜底
    s4 = run_batch(conn, "t-3", course_registry, target_period=TARGET)
    row = conn.execute("SELECT attempt_count, status FROM issue").fetchone()
    assert row["attempt_count"] == 3  # 无第四次投递
    assert row["status"] == IssueStatus.DEFERRED.value
    assert len(s4["fallback"]["deferred"]) == 1  # 兜底发生在 N+3
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1


# ---------------- FB-011/012/013：反馈与无进展 ----------------

def test_no_progress_triggers_immediate_fallback(conn, course_registry):
    """FB-011：无进展达 3，反馈处理结束立即兜底（attempt 仅 1）。"""
    inject(conn, record_type="payment", record_id="tx-f11",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    run_batch(conn, "f11-0", course_registry, target_period=TARGET)
    for i in range(3):
        result = submit_feedback(conn, course_registry, batch_key="f11-0",
                                 feedback_batch_id=f"fb-{i}", answers=[])
        assert result["replayed"] is False
    issue = conn.execute("SELECT * FROM issue").fetchone()
    assert issue["no_progress_count"] == 3
    assert issue["attempt_count"] == 1
    assert issue["status"] == IssueStatus.DEFERRED.value
    assert result["fallbacks"]["deferred"]
    event = conn.execute(
        "SELECT status, classification_status FROM economic_event").fetchone()
    assert event["status"] == EventStatus.POSTED.value
    assert event["classification_status"] == "provisional"


def test_no_progress_fallback_limited_to_feedback_causal_set(
        conn, course_registry):
    """R-M4-CORE-2：旧反馈遗留到期问题不被新反馈全局扫描带走。"""
    inject(conn, record_type="payment", record_id="tx-causal-new",
           normalized=_pay("2026-12-21T10:00:00+08:00"))
    run_batch(conn, "causal-new", course_registry, target_period=TARGET)
    new_id = conn.execute("SELECT issue_id, scope FROM issue").fetchone()
    scope = new_id["scope"]
    new_id = new_id["issue_id"]
    # 遗留到期问题在本批投递结束后才进入该形态，不属于本反馈因果集合。
    old_id = "iss-old-unrelated"
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution, fallback_record)"
        " VALUES (?,'classification',?,'pending',1,1,3,NULL,?,1,'[]',NULL,NULL)",
        (old_id, scope, TARGET))

    for index in range(2):
        submit_feedback(conn, course_registry, batch_key="causal-new",
                        feedback_batch_id=f"fb-new-{index}", answers=[])
    third = submit_feedback(
        conn, course_registry, batch_key="causal-new",
        feedback_batch_id="fb-new-2", answers=[{"issue_id": new_id}])
    assert third["fallbacks"]["deferred"] == [new_id]
    old = conn.execute(
        "SELECT status, no_progress_count FROM issue WHERE issue_id=?",
        (old_id,)).fetchone()
    new = conn.execute(
        "SELECT status, no_progress_count FROM issue WHERE issue_id=?",
        (new_id,)).fetchone()
    assert old["status"] == IssueStatus.PENDING.value
    assert old["no_progress_count"] == 3
    assert new["status"] == IssueStatus.DEFERRED.value
    assert new["no_progress_count"] == 3
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1

    replay = submit_feedback(
        conn, course_registry, batch_key="causal-new",
        feedback_batch_id="fb-new-2", answers=[{"issue_id": new_id}])
    assert replay["replayed"] is True
    assert conn.execute(
        "SELECT status FROM issue WHERE issue_id=?", (old_id,)
    ).fetchone()["status"] == IssueStatus.PENDING.value
    assert conn.execute(
        "SELECT no_progress_count FROM issue WHERE issue_id=?", (new_id,)
    ).fetchone()["no_progress_count"] == 3
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1


def test_feedback_replay_no_double_count(conn, course_registry):
    """FB-012：同 (batch_key, feedback_batch_id) 重放零副作用。"""
    inject(conn, record_type="payment", record_id="tx-f12a",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    inject(conn, record_type="payment", record_id="tx-f12b",
           normalized=_pay("2026-12-21T10:00:00+08:00", amount=5000))
    run_batch(conn, "f12-0", course_registry, target_period=TARGET)
    issues = conn.execute(
        "SELECT issue_id FROM issue WHERE status='pending'").fetchall()
    assert len(issues) == 2
    first = submit_feedback(
        conn, course_registry, batch_key="f12-0", feedback_batch_id="fb-x",
        answers=[{"issue_id": issues[0]["issue_id"],
                  "category": "CO-FOOD"}])
    assert first["replayed"] is False
    assert len(first["no_progress"]) == 1
    replay = submit_feedback(
        conn, course_registry, batch_key="f12-0", feedback_batch_id="fb-x",
        answers=[{"issue_id": issues[0]["issue_id"],
                  "category": "CO-FOOD"}])
    assert replay["replayed"] is True
    counts = conn.execute(
        "SELECT issue_id, no_progress_count FROM issue").fetchall()
    assert sorted(r["no_progress_count"] for r in counts) == [0, 1]
    assert conn.execute(
        "SELECT COUNT(*) c FROM classification_precedent").fetchone()["c"] == 1


def test_feedback_mixed_batch_rejected(conn, course_registry):
    """FB-013：跨批次混合反馈整体拒绝。"""
    inject(conn, record_type="payment", record_id="tx-f13a",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    run_batch(conn, "f13-0", course_registry, target_period=TARGET)
    inject(conn, record_type="payment", record_id="tx-f13b",
           normalized=_pay("2026-12-21T10:00:00+08:00", amount=5000))
    run_batch(conn, "f13-1", course_registry, target_period=TARGET)
    # 第二笔（2026-12-21）只在 f13-1 投递过，对 f13-0 的反馈属于混合
    other = conn.execute(
        "SELECT i.issue_id FROM issue i"
        " JOIN economic_event e ON i.scope='event:'||e.event_id"
        " WHERE e.business_time LIKE '2026-12-21%'").fetchone()
    with pytest.raises(ValueError, match="不属于本反馈批次"):
        submit_feedback(conn, course_registry, batch_key="f13-0",
                        feedback_batch_id="fb-mix",
                        answers=[{"issue_id": other["issue_id"],
                                  "category": "CO-FOOD"}])
    # 无部分应用
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE status='answered'"
        " OR status='resolved'").fetchone()["c"] == 0


def test_feedback_answer_resolves_and_recomputes(conn, course_registry):
    """FB-012 附：反馈包内有效回答经校验重算并保存先例。"""
    inject(conn, record_type="payment", record_id="tx-f12c",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    run_batch(conn, "f12c-0", course_registry, target_period=TARGET)
    issue_id = conn.execute("SELECT issue_id FROM issue").fetchone()[0]
    result = submit_feedback(
        conn, course_registry, batch_key="f12c-0", feedback_batch_id="fb-ok",
        answers=[{"issue_id": issue_id, "category": "CO-FOOD"}])
    assert result["answered"][0]["result"] == "resolved"
    event = conn.execute(
        "SELECT category_id, status FROM economic_event").fetchone()
    assert event["category_id"] == "CO-FOOD"
    # M4-C：批次原处于 awaiting，反馈后恢复一次并自动入账
    assert "resume" in result
    assert event["status"] == EventStatus.POSTED.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1


def test_generic_issue_guard_terminal_evidence_pair(conn, course_registry):
    """R-M4-CORE-2：通用守卫无证据抑制，新证据重开并保留历史。"""
    inject(conn, record_type="payment", record_id="tx-generic-guard",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    run_batch(conn, "generic-guard", course_registry, target_period=TARGET)
    original = _single_issue(conn, "classification")
    issue_id = original["issue_id"]
    event_id = original["scope"].split(":", 1)[1]
    history = json.dumps({"action": "classification_fallback",
                          "fallback_version": 1,
                          "previous_fallbacks": [{"fallback_version": 0}]})
    conn.execute(
        "UPDATE issue SET status='deferred', attempt_count=3,"
        " no_progress_count=2, fallback_record=? WHERE issue_id=?",
        (history, issue_id))

    reused = _ensure_issue(conn, "classification", event_id, TARGET)
    assert reused == issue_id
    suppressed = conn.execute(
        "SELECT * FROM issue WHERE issue_id=?", (issue_id,)).fetchone()
    assert suppressed["status"] == IssueStatus.DEFERRED.value
    assert suppressed["version"] == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE issue_type='classification'"
    ).fetchone()["c"] == 1

    reopened = _ensure_issue(conn, "classification", event_id, TARGET,
                             new_evidence=["ev-new-generic"])
    assert reopened == issue_id
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_id=?", (issue_id,)).fetchone()
    assert issue["status"] == IssueStatus.OPEN.value
    assert issue["version"] == 2
    assert issue["attempt_count"] == 3
    assert issue["no_progress_count"] == 2
    assert json.loads(issue["evidence_refs"]) == ["ev-new-generic"]
    assert issue["fallback_record"] == history
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE issue_type='classification'"
    ).fetchone()["c"] == 1

    # cancelled 即使传入新证据也不自动重开、不另建常规问题。
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution, fallback_record)"
        " VALUES ('iss-cancelled-guard','amount_unknown',?,'cancelled',"
        " 1,1,1,NULL,?,1,'[]',NULL,NULL)",
        (f"event:{event_id}", TARGET))
    cancelled = _ensure_issue(conn, "amount_unknown", event_id, TARGET,
                              new_evidence=["ev-new-generic"])
    assert cancelled == "iss-cancelled-guard"
    assert conn.execute(
        "SELECT status, version FROM issue WHERE issue_id='iss-cancelled-guard'"
    ).fetchone()["status"] == IssueStatus.CANCELLED.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE issue_type='amount_unknown'"
    ).fetchone()["c"] == 1


# ---------------- FB-014：重开历史链 ----------------

def test_reopen_refallback_history_chain(conn, course_registry):
    """FB-014：重开→再兜底 → fallback_version=2，历史链保留。"""
    inject(conn, record_type="payment", record_id="tx-f14",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    for i in range(4):
        run_batch(conn, f"f14-{i}", course_registry, target_period=TARGET)
    issue = conn.execute("SELECT * FROM issue").fetchone()
    assert issue["status"] == IssueStatus.DEFERRED.value
    v1 = _fallback_record(conn, issue["issue_id"])
    assert v1["fallback_version"] == 1
    # 用户主动重开（无新信息）→ 再兜底
    reopen_issue(conn, issue["issue_id"], reason="user_requested")
    run_batch(conn, "f14-4", course_registry, target_period=TARGET)
    issue = conn.execute("SELECT * FROM issue").fetchone()
    assert issue["status"] == IssueStatus.DEFERRED.value
    assert issue["version"] == 2
    assert issue["attempt_count"] == 3  # 不重置，无第四次常规提问
    v2 = _fallback_record(conn, issue["issue_id"])
    assert v2["fallback_version"] == 2
    assert len(v2["previous_fallbacks"]) == 1
    assert v2["previous_fallbacks"][0]["fallback_version"] == 1
    assert v2["notification_notified_at"] is None  # 新通知版本
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1
