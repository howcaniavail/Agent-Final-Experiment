"""M4-C：批次等待、反馈恢复与三结局。

对应样本：samples/interaction_m4/awaiting_samples.yaml（AWAIT-001—013）。
"""
import json

import pytest
from conftest import inject

from bookkeeper.adapters.mock_lingguang import MockLingguangAdapter
from bookkeeper.domain.enums import EventStatus, IssueStatus
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.batch import run_batch
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.interaction import answer_issue, submit_feedback

TARGET = "2026-12"


def _pay(paid_at, amount=3000, merchant="未知商户XYZ", product=None):
    pay = {"merchant": merchant, "paid_at": paid_at,
           "paid_amount_minor": amount,
           "consumption_kind": "ordinary_consumption"}
    if product:
        pay["product"] = product
    return pay


def _inject_unknown(conn, record_id, paid_at, amount=3000):
    inject(conn, record_type="payment", record_id=record_id,
           normalized=_pay(paid_at, amount))


def _batch(conn, batch_key):
    return conn.execute(
        "SELECT * FROM batch WHERE batch_key=?", (batch_key,)).fetchone()


def _issue_id(conn, index=0):
    return conn.execute(
        "SELECT issue_id FROM issue ORDER BY issue_id").fetchall()[index][0]


def test_awaiting_when_all_blocked(conn, course_registry):
    """AWAIT-001：本批全部阻断 → awaiting（非终态，finished_at 为 NULL）。"""
    _inject_unknown(conn, "tx-a1", "2026-12-20T10:00:00+08:00")
    summary = run_batch(conn, "a-1", course_registry, target_period=TARGET)
    assert summary["result"] == "awaiting_feedback"
    batch = _batch(conn, "a-1")
    assert batch["current_stage"] == "awaiting_feedback"
    assert batch["finished_at"] is None
    assert batch["result"] != "completed_with_open_issues"


def test_ready_posted_first_then_completed_with_issues(conn, course_registry):
    """AWAIT-002：有 ready 事项 → 先入账，带遗留完成，不等待。"""
    inject(conn, record_type="payment", record_id="tx-a2ok",
           normalized=_pay("2026-12-20T09:00:00+08:00", 2000,
                           merchant="沃尔玛", product="超市采买"))
    _inject_unknown(conn, "tx-a2", "2026-12-20T10:00:00+08:00")
    summary = run_batch(conn, "a-2", course_registry, target_period=TARGET)
    assert summary["result"] == "completed_with_open_issues"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1


def test_historical_issues_dont_block_new_batch(conn, course_registry):
    """AWAIT-003：历史批次的遗留问题不阻断无关新批次。"""
    _inject_unknown(conn, "tx-a3", "2026-12-20T10:00:00+08:00")
    first = run_batch(conn, "a-3a", course_registry, target_period=TARGET)
    assert first["result"] == "awaiting_feedback"
    inject(conn, record_type="payment", record_id="tx-a3ok",
           normalized=_pay("2026-12-21T09:00:00+08:00", 2000,
                           merchant="沃尔玛", product="超市采买"))
    second = run_batch(conn, "a-3b", course_registry, target_period=TARGET)
    # 不进入等待，按本批结果完成（历史问题仅为遗留，不阻断）
    assert second["result"] == "completed_with_open_issues"
    assert _batch(conn, "a-3a")["current_stage"] == "awaiting_feedback"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1


def test_unvalidated_answer_not_premature_complete(conn, course_registry):
    """AWAIT-004：回答未通过校验（重开）不得提前完成。"""
    _inject_unknown(conn, "tx-a4", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "a-4", course_registry, target_period=TARGET)
    issue_id = _issue_id(conn)
    assert answer_issue(conn, course_registry, issue_id,
                        category="CO-NOPE") == "reopened"
    issue = conn.execute(
        "SELECT status FROM issue WHERE issue_id=?", (issue_id,)).fetchone()
    assert issue["status"] == IssueStatus.OPEN.value
    assert conn.execute(
        "SELECT status FROM economic_event").fetchone()["status"] == \
        EventStatus.BLOCKED.value


def test_feedback_resume_completes_awaiting_batch(conn, course_registry):
    """AWAIT-005：有效回答校验重算后，原批次恢复一次并完成。"""
    _inject_unknown(conn, "tx-a5", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "a-5", course_registry, target_period=TARGET)
    issue_id = _issue_id(conn)
    result = submit_feedback(conn, course_registry, batch_key="a-5",
                             feedback_batch_id="fb-a5",
                             answers=[{"issue_id": issue_id,
                                       "category": "CO-FOOD"}])
    assert "resume" in result
    batch = _batch(conn, "a-5")
    assert batch["current_stage"] == "completed"
    assert batch["finished_at"] is not None
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1


def test_no_progress_feedback_re_awaits(conn, course_registry):
    """AWAIT-006：无关反馈只记无进展；批次再次等待，不完成。"""
    _inject_unknown(conn, "tx-a6", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "a-6", course_registry, target_period=TARGET)
    result = submit_feedback(conn, course_registry, batch_key="a-6",
                             feedback_batch_id="fb-a6", answers=[])
    assert result["no_progress"] == [_issue_id(conn)]
    batch = _batch(conn, "a-6")
    assert batch["current_stage"] == "awaiting_feedback"
    assert batch["finished_at"] is None
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0


def test_multi_answer_single_resume(conn, course_registry):
    """AWAIT-007：多问题反馈包只恢复一次，两个事项均入账。"""
    _inject_unknown(conn, "tx-a7a", "2026-12-20T10:00:00+08:00")
    _inject_unknown(conn, "tx-a7b", "2026-12-21T10:00:00+08:00", 5000)
    run_batch(conn, "a-7", course_registry, target_period=TARGET)
    ids = [r["issue_id"] for r in conn.execute(
        "SELECT issue_id FROM issue").fetchall()]
    result = submit_feedback(
        conn, course_registry, batch_key="a-7", feedback_batch_id="fb-a7",
        answers=[{"issue_id": ids[0], "category": "CO-FOOD"},
                 {"issue_id": ids[1], "category": "CO-DAILY"}])
    assert "resume" in result
    assert result["resume"]["resumed_from"] == "awaiting_feedback"
    assert _batch(conn, "a-7")["current_stage"] == "completed"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 2
    transitions = conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE action='batch'"
        " AND result='awaiting_feedback' AND batch_id='a-7'"
    ).fetchone()["c"]
    assert transitions == 1  # 只进入/恢复一次


def test_closed_replay_resumes_after_crash(conn, course_registry,
                                           monkeypatch):
    """AWAIT-008：closed 后、恢复前崩溃 → 重放续做恢复，零重复。"""
    _inject_unknown(conn, "tx-a8", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "a-8", course_registry, target_period=TARGET)
    issue_id = _issue_id(conn)
    answers = [{"issue_id": issue_id, "category": "CO-FOOD"}]

    # 注入"恢复阶段崩溃"：closed 审计已提交，恢复未执行
    import bookkeeper.services.batch as batch_module
    original = batch_module.run_batch

    def crashing_run_batch(*args, **kwargs):
        raise RuntimeError("crash_before_resume")

    monkeypatch.setattr(batch_module, "run_batch", crashing_run_batch)
    with pytest.raises(RuntimeError):
        submit_feedback(conn, course_registry, batch_key="a-8",
                        feedback_batch_id="fb-a8", answers=answers)
    monkeypatch.setattr(batch_module, "run_batch", original)
    assert _batch(conn, "a-8")["current_stage"] == "awaiting_feedback"

    # 重放同一反馈：内容零重复，续做幂等恢复
    replay = submit_feedback(conn, course_registry, batch_key="a-8",
                             feedback_batch_id="fb-a8", answers=answers)
    assert replay["replayed"] is True
    assert "resume" in replay
    assert _batch(conn, "a-8")["current_stage"] == "completed"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM classification_precedent"
    ).fetchone()["c"] == 1  # 先例未重复保存


def test_same_feedback_id_different_batches(conn, course_registry):
    """AWAIT-009：相同 feedback_batch_id 跨批次互不吞没。"""
    _inject_unknown(conn, "tx-a9", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "a-9a", course_registry, target_period=TARGET)
    _inject_unknown(conn, "tx-a9b", "2026-12-21T10:00:00+08:00", 5000)
    run_batch(conn, "a-9b", course_registry, target_period=TARGET)
    first = submit_feedback(conn, course_registry, batch_key="a-9a",
                            feedback_batch_id="fb-shared", answers=[])
    second = submit_feedback(conn, course_registry, batch_key="a-9b",
                             feedback_batch_id="fb-shared", answers=[])
    assert first["replayed"] is False
    assert second["replayed"] is False  # 不被第一批的同 ID 吞掉


def test_terminal_batch_feedback_no_reopen(conn, course_registry):
    """AWAIT-010：终态批次反馈生效但不重开、不改 finished_at。"""
    _inject_unknown(conn, "tx-a10", "2026-12-20T10:00:00+08:00")
    inject(conn, record_type="payment", record_id="tx-a10ok",
           normalized=_pay("2026-12-20T09:00:00+08:00", 2000,
                           merchant="沃尔玛", product="超市采买"))
    run_batch(conn, "a-10", course_registry, target_period=TARGET)
    batch = _batch(conn, "a-10")
    assert batch["current_stage"] == "completed_with_open_issues"
    finished_at = batch["finished_at"]
    issue_id = _issue_id(conn)
    result = submit_feedback(conn, course_registry, batch_key="a-10",
                             feedback_batch_id="fb-a10",
                             answers=[{"issue_id": issue_id,
                                       "category": "CO-FOOD"}])
    assert "resume" not in result  # 终态不重开
    after = _batch(conn, "a-10")
    assert after["current_stage"] == "completed_with_open_issues"
    assert after["finished_at"] == finished_at
    event = conn.execute(
        "SELECT category_id FROM economic_event"
        " WHERE category_id IS NOT NULL").fetchone()
    assert event is not None


def test_resume_l4_becomes_failed_not_awaiting(conn, course_registry):
    """AWAIT-011：恢复过程 L4 → failed，不转回 awaiting，可再恢复。"""
    _inject_unknown(conn, "tx-a11", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "a-11", course_registry, target_period=TARGET)
    issue_id = _issue_id(conn)
    conn.execute(
        "CREATE TRIGGER fail_entry BEFORE INSERT ON ledger_entry"
        " BEGIN SELECT RAISE(ABORT, 'injected failure'); END;")
    result = submit_feedback(conn, course_registry, batch_key="a-11",
                             feedback_batch_id="fb-a11",
                             answers=[{"issue_id": issue_id,
                                       "category": "CO-FOOD"}])
    assert result["resume"]["result"] == "failed"
    assert _batch(conn, "a-11")["current_stage"] == "failed"
    conn.execute("DROP TRIGGER fail_entry")
    recovered = run_batch(conn, "a-11", course_registry,
                          target_period=TARGET)
    assert recovered["result"] == "completed"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1


@pytest.mark.parametrize("terminal", [False, True])
def test_feedback_fallback_l4_is_retryable_without_closed(
        conn, course_registry, terminal):
    """R-M4-CORE-2：即时兜底 L4 不 closed，同反馈可恢复且零重复。"""
    _inject_unknown(conn, f"tx-feedback-l4-{terminal}",
                    "2026-12-20T10:00:00+08:00")
    if terminal:
        inject(conn, record_type="payment",
               record_id=f"tx-feedback-l4-ok-{terminal}",
               normalized=_pay("2026-12-20T09:00:00+08:00", 2000,
                               merchant="沃尔玛", product="超市采买"))
    batch_key = f"feedback-l4-{terminal}"
    initial = run_batch(conn, batch_key, course_registry, target_period=TARGET)
    assert initial["result"] == (
        "completed_with_open_issues" if terminal else "awaiting_feedback")
    issue_id = _issue_id(conn)
    for index in range(2):
        submit_feedback(conn, course_registry, batch_key=batch_key,
                        feedback_batch_id=f"fb-before-l4-{index}", answers=[])

    conn.execute(
        "CREATE TRIGGER fail_entry BEFORE INSERT ON ledger_entry"
        " BEGIN SELECT RAISE(ABORT, 'injected failure'); END;")
    failed = submit_feedback(conn, course_registry, batch_key=batch_key,
                             feedback_batch_id="fb-l4-retry", answers=[])
    assert failed["fallbacks"]["l4"] is not None
    batch = _batch(conn, batch_key)
    checkpoint = json.loads(batch["checkpoint"])
    assert batch["current_stage"] == "failed"
    assert batch["finished_at"] is None
    assert checkpoint["resume_stage"] == "posting"
    assert checkpoint["l4"]["issue_id"] == issue_id
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record"
        " WHERE action='feedback_batch_closed' AND batch_id=?"
        " AND json_extract(decision,'$.feedback_batch_id')='fb-l4-retry'",
        (batch_key,)).fetchone()["c"] == 0
    pending = conn.execute(
        "SELECT status, no_progress_count FROM issue WHERE issue_id=?",
        (issue_id,)).fetchone()
    assert pending["status"] == IssueStatus.PENDING.value
    assert pending["no_progress_count"] == 3

    conn.execute("DROP TRIGGER fail_entry")
    expected_entries = 2 if terminal else 1
    recovered = submit_feedback(conn, course_registry, batch_key=batch_key,
                                feedback_batch_id="fb-l4-retry", answers=[])
    assert recovered["fallbacks"]["l4"] is None
    assert recovered["fallbacks"]["deferred"] == [issue_id]
    assert "resume" in recovered
    assert _batch(conn, batch_key)["current_stage"] in (
        "completed", "completed_with_open_issues")
    assert _batch(conn, batch_key)["finished_at"] is not None
    issue = conn.execute(
        "SELECT status, no_progress_count FROM issue WHERE issue_id=?",
        (issue_id,)).fetchone()
    assert issue["status"] == IssueStatus.DEFERRED.value
    assert issue["no_progress_count"] == 3
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == \
        expected_entries
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record"
        " WHERE action='feedback_batch_closed' AND batch_id=?"
        " AND json_extract(decision,'$.feedback_batch_id')='fb-l4-retry'",
        (batch_key,)).fetchone()["c"] == 1

    replay = submit_feedback(conn, course_registry, batch_key=batch_key,
                             feedback_batch_id="fb-l4-retry", answers=[])
    assert replay["replayed"] is True
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == \
        expected_entries
    assert conn.execute(
        "SELECT no_progress_count FROM issue WHERE issue_id=?",
        (issue_id,)).fetchone()[0] == 3


def test_resume_does_not_recollect(conn, tmp_path, course_registry):
    """AWAIT-012：反馈恢复不重新采集（适配器零调用、无新证据）。"""
    adapter = MockLingguangAdapter({"queries": [{
        "range": ["2026-12-01", "2026-12-15"],
        "answer": {"status": "ok", "declared_count": 1,
                   "source_total_minor": 1500,
                   "records": [{
                       "tx_id": "tx-aw", "merchant": "某商户",
                       "paid_at": "2026-12-10T10:00:00+08:00",
                       "paid_amount_minor": 1500,
                       "consumption_kind": "undetermined"}]}}]})
    source = SourceConfig(
        source_id="alipay", account_id="acc-1", source_type="payment",
        adapter=adapter, coverage_start="2026-12-01",
        order_account_scope=[])
    ctx = RunContext(
        registry=course_registry,
        evidence_store=EvidenceStore(tmp_path / "evidence"),
        lock_dir=tmp_path / "locks", sources=[source])
    summary = run_batch(conn, "a-12", course_registry, context=ctx,
                        collect_until="2026-12-15", target_period=TARGET)
    assert summary["result"] == "awaiting_feedback"
    ask_before = adapter.ask_count
    captures_before = conn.execute(
        "SELECT COUNT(*) c FROM capture_record").fetchone()["c"]
    evidence_before = conn.execute(
        "SELECT COUNT(*) c FROM evidence").fetchone()["c"]

    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='consumption_kind_unknown'"
    ).fetchone()
    result = submit_feedback(
        conn, course_registry, batch_key="a-12",
        feedback_batch_id="fb-a12",
        answers=[{"issue_id": issue["issue_id"],
                  "consumption_kind": "ordinary_consumption"}])
    assert "resume" in result
    assert adapter.ask_count == ask_before  # 不重新 ask
    assert conn.execute(
        "SELECT COUNT(*) c FROM capture_record").fetchone()["c"] == \
        captures_before
    assert conn.execute(
        "SELECT COUNT(*) c FROM evidence").fetchone()["c"] == evidence_before
    # 属性已清、分类未决（未知商户）→ 再次等待而非失败
    assert _batch(conn, "a-12")["current_stage"] == "awaiting_feedback"


@pytest.mark.parametrize("consumption_kind", [
    "ordinary_consumption",  # 普通创建路径，后续产生分类问题
    "undetermined",          # reconcile 的提前分支，不返回 created ID
])
def test_processing_crash_recovers_created_event_baseline(
        conn, course_registry, monkeypatch, consumption_kind):
    """R-M4-CORE-1：事项已提交而 created_event_ids 未写入时崩溃可恢复。"""
    inject(conn, record_type="payment", record_id=f"tx-crash-{consumption_kind}",
           normalized=_pay("2026-12-20T10:00:00+08:00") | {
               "consumption_kind": consumption_kind})
    import bookkeeper.services.batch as batch_module
    original = batch_module.process_observations

    def create_then_crash(*args, **kwargs):
        created = original(*args, **kwargs)
        # autocommit 下事项及关联已经持久化，模拟返回前进程崩溃。
        raise RuntimeError("crash_before_created_event_ids")
        return created  # pragma: no cover

    monkeypatch.setattr(batch_module, "process_observations", create_then_crash)
    with pytest.raises(RuntimeError, match="crash_before_created_event_ids"):
        run_batch(conn, "crash-processing", course_registry,
                  target_period=TARGET)
    monkeypatch.setattr(batch_module, "process_observations", original)
    assert _batch(conn, "crash-processing")["current_stage"] == "processing"
    assert conn.execute(
        "SELECT COUNT(*) c FROM economic_event").fetchone()["c"] == 1

    recovered = run_batch(conn, "crash-processing", course_registry,
                          target_period=TARGET)
    assert recovered["result"] == "awaiting_feedback"
    batch = _batch(conn, "crash-processing")
    assert batch["current_stage"] == "awaiting_feedback"
    assert batch["finished_at"] is None
    event_id = conn.execute("SELECT event_id FROM economic_event").fetchone()[0]
    checkpoint = json.loads(batch["checkpoint"])
    assert checkpoint["created_event_ids"] == [event_id]

    if consumption_kind == "undetermined":
        issue = conn.execute(
            "SELECT issue_id FROM issue"
            " WHERE issue_type='consumption_kind_unknown'").fetchone()
        first = submit_feedback(
            conn, course_registry, batch_key="crash-processing",
            feedback_batch_id="fb-crash-kind",
            answers=[{"issue_id": issue["issue_id"],
                      "consumption_kind": "ordinary_consumption"}])
        assert first["resume"]["result"] == "awaiting_feedback"
        assert _batch(conn, "crash-processing")["finished_at"] is None

    issue_id = conn.execute(
        "SELECT issue_id FROM issue WHERE issue_type='classification'"
        " AND status='pending'").fetchone()["issue_id"]
    answers = [{"issue_id": issue_id, "category": "CO-FOOD"}]
    feedback_id = "fb-crash-classification"
    result = submit_feedback(
        conn, course_registry, batch_key="crash-processing",
        feedback_batch_id=feedback_id, answers=answers)
    assert result["resume"]["result"] == "completed"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1

    replay = submit_feedback(
        conn, course_registry, batch_key="crash-processing",
        feedback_batch_id=feedback_id, answers=answers)
    assert replay["replayed"] is True
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1


def test_persisted_answered_reopens_new_version_and_redelivers(
        conn, course_registry):
    """R-M4-CORE-1：异常 answered 不可信，保守重开、重投后可正常反馈。"""
    _inject_unknown(conn, "tx-answered-recovery", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "answered-recovery", course_registry, target_period=TARGET)
    issue_id = _issue_id(conn)
    # 正常回答事务不会留下该形态；模拟异常/旧数据，且无已校验重算上下文。
    conn.execute("UPDATE issue SET status='answered' WHERE issue_id=?",
                 (issue_id,))

    recovered = run_batch(conn, "answered-recovery", course_registry,
                          target_period=TARGET)
    assert recovered["result"] == "awaiting_feedback"
    batch = _batch(conn, "answered-recovery")
    assert batch["finished_at"] is None
    issue = conn.execute(
        "SELECT status, version, attempt_count, no_progress_count FROM issue"
        " WHERE issue_id=?", (issue_id,)).fetchone()
    assert issue["status"] == IssueStatus.PENDING.value
    assert issue["version"] == 2
    assert issue["attempt_count"] == 2  # 原计数保留，新版本仅正常重投一次
    assert issue["no_progress_count"] == 0
    delivery_versions = [json.loads(r["decision"])["issue_version"]
                         for r in conn.execute(
                             "SELECT decision FROM audit_record"
                             " WHERE action='deliver_issue' AND issue_id=?"
                             " ORDER BY timestamp", (issue_id,)).fetchall()]
    assert delivery_versions == [1, 2]
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE action='recover_issue'"
        " AND result='answered_reopened' AND issue_id=?", (issue_id,)
    ).fetchone()["c"] == 1

    result = submit_feedback(
        conn, course_registry, batch_key="answered-recovery",
        feedback_batch_id="fb-answered-recovery",
        answers=[{"issue_id": issue_id, "category": "CO-FOOD"}])
    assert result["resume"]["result"] == "completed"
    assert _batch(conn, "answered-recovery")["finished_at"] is not None
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1
