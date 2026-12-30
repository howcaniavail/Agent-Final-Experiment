"""M4-B：L4 停写与业务拒绝隔离（FB-015/016）。"""
import pytest
from conftest import inject

from bookkeeper.domain.enums import EventStatus, IssueStatus
from bookkeeper.services.batch import run_batch
from bookkeeper.services.interaction import apply_fallbacks
from bookkeeper.services.posting import (
    BusinessReject,
    PostingConflictError,
    write_entry,
)

TARGET = "2026-12"


def _post_one(conn, registry, record_id="tx-l0", amount=2000):
    """注入规则命中支付并入账，返回 event 行。"""
    inject(conn, record_type="payment", record_id=record_id,
           normalized={"merchant": "沃尔玛", "product": "超市采买",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "paid_amount_minor": amount,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "l4-setup", registry, target_period=TARGET)
    return conn.execute("SELECT * FROM economic_event").fetchone()


def test_replay_conflict_is_l4_not_business_reject(conn, course_registry,
                                                   monkeypatch):
    """FB-015：重放意图与既有分录不一致 → PostingConflictError（L4）。

    类型层：冲突异常为 L4 类型（区别于 BusinessReject），保持
    ValueError 兼容；批次层：post_ready_events 实际收到
    PostingConflictError，传播为停写＋批次 failed，并可恢复。
    """
    event = _post_one(conn, course_registry)
    # 直接冲突调用：同一 posting_key 已有分录，意图类目不一致
    with pytest.raises(PostingConflictError):
        write_entry(conn, event_id=event["event_id"], entry_type="expense",
                    category_id="CO-DAILY",
                    classification_status="provisional",
                    registry=course_registry)
    with pytest.raises(ValueError):  # 兼容既有异常类型断言
        write_entry(conn, event_id=event["event_id"], entry_type="expense",
                    category_id="CO-DAILY",
                    classification_status="provisional",
                    registry=course_registry)
    assert not issubclass(PostingConflictError, BusinessReject)
    # 批次层传播：post_ready_events 的 write_entry 实际抛出冲突类型。
    inject(conn, record_type="payment", record_id="tx-l4x",
           normalized={"merchant": "沃尔玛", "product": "超市采买",
                       "paid_at": "2026-12-21T10:00:00+08:00",
                       "paid_amount_minor": 3000,
                       "consumption_kind": "ordinary_consumption"})
    import bookkeeper.services.posting as posting_module
    original_write_entry = posting_module.write_entry

    def conflict_for_new_event(conn, *, event_id, **kwargs):
        if event_id != event["event_id"]:
            raise PostingConflictError("injected posting conflict")
        return original_write_entry(conn, event_id=event_id, **kwargs)

    monkeypatch.setattr(posting_module, "write_entry", conflict_for_new_event)
    summary = run_batch(conn, "l4-conflict", course_registry,
                        target_period=TARGET)
    assert summary["result"] == "failed"
    assert summary["l4"]["error_code"] == "PostingConflictError"
    assert summary["l4"]["event_id"] != event["event_id"]
    batch = conn.execute(
        "SELECT current_stage, finished_at FROM batch"
        " WHERE batch_key='l4-conflict'").fetchone()
    assert batch["current_stage"] == "failed"
    assert batch["finished_at"] is None  # 不得以完成掩盖
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1
    monkeypatch.setattr(posting_module, "write_entry", original_write_entry)
    recovered = run_batch(conn, "l4-conflict", course_registry,
                          target_period=TARGET)
    assert recovered["result"] == "completed"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 2


def test_post_l4_audit_failure_preserves_original_and_recovers(
        conn, course_registry):
    """R-M4-CORE-2：post 保护性审计失败不得掩盖原 L4。"""
    for index in range(2):
        inject(conn, record_type="payment", record_id=f"tx-post-audit-{index}",
               normalized={"merchant": "沃尔玛", "product": "超市采买",
                           "paid_at": f"2026-12-2{index}T10:00:00+08:00",
                           "paid_amount_minor": 2000 + index,
                           "consumption_kind": "ordinary_consumption"})
    conn.execute(
        "CREATE TRIGGER fail_entry BEFORE INSERT ON ledger_entry"
        " BEGIN SELECT RAISE(ABORT, 'injected entry failure'); END;")
    prepared = run_batch(conn, "post-audit-l4", course_registry,
                         target_period=TARGET)
    assert prepared["result"] == "failed"
    first_event = conn.execute(
        "SELECT event_id FROM economic_event ORDER BY event_id LIMIT 1"
    ).fetchone()["event_id"]
    l4_before = conn.execute(
        "SELECT COUNT(*) c FROM exception_record WHERE level='L4'"
    ).fetchone()["c"]
    conn.execute("DROP TRIGGER fail_entry")
    conn.execute(
        "CREATE TRIGGER fail_entry BEFORE INSERT ON ledger_entry"
        f" WHEN NEW.event_id='{first_event}'"
        " BEGIN SELECT RAISE(ABORT, 'injected entry failure'); END;")
    conn.execute(
        "CREATE TRIGGER fail_post_l4_audit BEFORE INSERT ON audit_record"
        " WHEN NEW.action='post' AND NEW.result='l4_stop_writes'"
        " BEGIN SELECT RAISE(ABORT, 'injected audit failure'); END;")

    summary = run_batch(conn, "post-audit-l4", course_registry,
                        target_period=TARGET)
    assert summary["result"] == "failed"
    assert summary["l4"] == {"error_code": "IntegrityError",
                             "event_id": first_event}
    assert conn.execute(
        "SELECT current_stage, finished_at FROM batch"
        " WHERE batch_key='post-audit-l4'").fetchone()["current_stage"] == \
        "failed"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0
    assert conn.execute(
        "SELECT COUNT(*) c FROM exception_record WHERE level='L4'"
        " AND error_code='IntegrityError'").fetchone()["c"] == l4_before + 1

    conn.execute("DROP TRIGGER fail_entry")
    conn.execute("DROP TRIGGER fail_post_l4_audit")
    recovered = run_batch(conn, "post-audit-l4", course_registry,
                          target_period=TARGET)
    assert recovered["result"] == "completed"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 2


def test_business_reject_isolated_from_others(conn, course_registry):
    """FB-016b：业务拒绝只影响本事项，其他事项照常入账。"""
    inject(conn, record_type="payment", record_id="tx-l4a",
           normalized={"merchant": "沃尔玛", "product": "超市采买",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "paid_amount_minor": 2000,
                       "consumption_kind": "ordinary_consumption"})
    inject(conn, record_type="payment", record_id="tx-l4b",
           normalized={"merchant": "沃尔玛", "product": "超市采买",
                       "paid_at": "2026-12-21T10:00:00+08:00",
                       "paid_amount_minor": 3000,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "l4-biz", course_registry, target_period=TARGET)
    posted = conn.execute(
        "SELECT COUNT(*) c FROM economic_event WHERE status='posted'"
    ).fetchone()["c"]
    assert posted == 2
    # 直接以错误状态调用：BusinessReject（ValueError 子类，事项级）
    with pytest.raises(BusinessReject):
        write_entry(conn, event_id="evt-nonexistent",
                    entry_type="expense", registry=course_registry)
    with pytest.raises(ValueError):
        write_entry(conn, event_id="evt-nonexistent",
                    entry_type="expense", registry=course_registry)


def test_same_batch_business_reject_and_ready_event_posted(
        conn, course_registry):
    """R-M4-CORE-2：同批真实 BusinessReject 不阻断另一 ready 事项。"""
    for index in range(2):
        inject(conn, record_type="payment", record_id=f"tx-mixed-{index}",
               normalized={"merchant": "沃尔玛", "product": "超市采买",
                           "paid_at": f"2026-12-2{index}T10:00:00+08:00",
                           "paid_amount_minor": 2000 + index,
                           "consumption_kind": "ordinary_consumption"})
    # 先让同批两个事项进入 ready；仅准备阶段使用通用入账故障。
    conn.execute(
        "CREATE TRIGGER fail_entry BEFORE INSERT ON ledger_entry"
        " BEGIN SELECT RAISE(ABORT, 'prepare ready events'); END;")
    prepared = run_batch(conn, "mixed-business-ready", course_registry,
                         target_period=TARGET)
    assert prepared["result"] == "failed"
    conn.execute("DROP TRIGGER fail_entry")
    events = conn.execute(
        "SELECT event_id FROM economic_event WHERE status='ready_to_post'"
        " ORDER BY event_id").fetchall()
    assert len(events) == 2
    rejected_id, ready_id = [r["event_id"] for r in events]
    # 保留门槛字段为真，金额缺失使 write_entry 自身抛 BusinessReject。
    conn.execute(
        "UPDATE economic_event SET amount_minor=NULL,"
        " paid_amount_confirmed=1 WHERE event_id=?", (rejected_id,))

    summary = run_batch(conn, "mixed-business-ready", course_registry,
                        target_period=TARGET)
    assert summary["post"]["failed"] == [rejected_id]
    assert summary["post"]["posted"] == [ready_id]
    assert summary["post"]["l4"] is None
    assert summary["result"] == "completed_with_open_issues"
    rejected = conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (rejected_id,)).fetchone()
    ready = conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (ready_id,)).fetchone()
    assert rejected["status"] == EventStatus.READY.value
    assert ready["status"] == EventStatus.POSTED.value
    entry = conn.execute("SELECT event_id FROM ledger_entry").fetchone()
    assert entry["event_id"] == ready_id
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE action='post'"
        " AND result='failed:BusinessReject' AND event_id=?",
        (rejected_id,)).fetchone()["c"] == 1


def test_l4_stops_subsequent_fallback_writes(conn, course_registry):
    """FB-016a：首个兜底 L4 即停止后续；恢复后一致生效。"""
    inject(conn, record_type="payment", record_id="tx-l4c",
           normalized={"merchant": "未知商户XYZ",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "paid_amount_minor": 3000,
                       "consumption_kind": "ordinary_consumption"})
    inject(conn, record_type="payment", record_id="tx-l4d",
           normalized={"merchant": "陌生商户ABC",
                       "paid_at": "2026-12-21T10:00:00+08:00",
                       "paid_amount_minor": 4000,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "l4-c0", course_registry, target_period=TARGET)
    ids = [r["issue_id"] for r in conn.execute(
        "SELECT issue_id FROM issue ORDER BY issue_id").fetchall()]
    assert len(ids) == 2
    for iid in ids:
        conn.execute(
            "UPDATE issue SET attempt_count=3 WHERE issue_id=?", (iid,))
    conn.execute(
        "CREATE TRIGGER fail_entry BEFORE INSERT ON ledger_entry"
        " BEGIN SELECT RAISE(ABORT, 'injected failure'); END;")
    result = apply_fallbacks(conn, course_registry, write_entry,
                             due_issue_ids=ids)
    assert len(result["failed"]) == 1
    assert result["l4"] is not None
    # 第二个问题未被尝试（停写），两个均保持 pending
    pending = conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE status='pending'"
    ).fetchone()["c"]
    assert pending == 2
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0
    conn.execute("DROP TRIGGER fail_entry")
    recovered = apply_fallbacks(conn, course_registry, write_entry,
                                due_issue_ids=ids)
    assert len(recovered["deferred"]) == 2
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 2


def test_fallback_l4_audit_failure_preserves_original_and_recovers(
        conn, course_registry):
    """R-M4-CORE-2：fallback 保护性审计失败不得掩盖原 L4。"""
    for index in range(2):
        inject(conn, record_type="payment", record_id=f"tx-fb-audit-{index}",
               normalized={"merchant": f"未知商户{index}",
                           "paid_at": f"2026-12-2{index}T10:00:00+08:00",
                           "paid_amount_minor": 3000 + index,
                           "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "fallback-audit-setup", course_registry,
              target_period=TARGET)
    issues = conn.execute(
        "SELECT issue_id, scope FROM issue ORDER BY issue_id").fetchall()
    for issue in issues:
        conn.execute("UPDATE issue SET attempt_count=3 WHERE issue_id=?",
                     (issue["issue_id"],))
    first_event = issues[0]["scope"].split(":", 1)[1]
    conn.execute(
        "CREATE TRIGGER fail_entry BEFORE INSERT ON ledger_entry"
        f" WHEN NEW.event_id='{first_event}'"
        " BEGIN SELECT RAISE(ABORT, 'injected entry failure'); END;")
    conn.execute(
        "CREATE TRIGGER fail_fallback_l4_audit BEFORE INSERT ON audit_record"
        " WHEN NEW.action='fallback' AND NEW.result='write_failed'"
        " BEGIN SELECT RAISE(ABORT, 'injected audit failure'); END;")

    summary = run_batch(conn, "fallback-audit-l4", course_registry,
                        target_period=TARGET)
    assert summary["result"] == "failed"
    assert summary["l4"] == {"error_code": "IntegrityError",
                             "issue_id": issues[0]["issue_id"]}
    assert conn.execute(
        "SELECT current_stage FROM batch WHERE batch_key='fallback-audit-l4'"
    ).fetchone()["current_stage"] == "failed"
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE status='pending'"
    ).fetchone()["c"] == 2
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0
    assert conn.execute(
        "SELECT COUNT(*) c FROM exception_record WHERE level='L4'"
        " AND error_code='IntegrityError'").fetchone()["c"] == 1

    conn.execute("DROP TRIGGER fail_entry")
    conn.execute("DROP TRIGGER fail_fallback_l4_audit")
    recovered = run_batch(conn, "fallback-audit-l4", course_registry,
                          target_period=TARGET)
    assert recovered["result"] == "completed"
    assert len(recovered["fallback"]["deferred"]) == 2
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 2


def test_batch_l4_failed_then_recover(conn, course_registry):
    """FB-015 附：批次级 L4 → failed，故障消除后幂等恢复。"""
    inject(conn, record_type="payment", record_id="tx-l4e",
           normalized={"merchant": "未知商户XYZ",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "paid_amount_minor": 3000,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "l4-d0", course_registry, target_period=TARGET)
    issue_id = conn.execute("SELECT issue_id FROM issue").fetchone()[0]
    conn.execute("UPDATE issue SET attempt_count=3 WHERE issue_id=?",
                 (issue_id,))
    conn.execute(
        "CREATE TRIGGER fail_entry BEFORE INSERT ON ledger_entry"
        " BEGIN SELECT RAISE(ABORT, 'injected failure'); END;")
    summary = run_batch(conn, "l4-d1", course_registry,
                        target_period=TARGET)
    assert summary["result"] == "failed"
    assert conn.execute(
        "SELECT current_stage FROM batch WHERE batch_key='l4-d1'"
    ).fetchone()["current_stage"] == "failed"
    issue = conn.execute(
        "SELECT status FROM issue WHERE issue_id=?", (issue_id,)).fetchone()
    assert issue["status"] == IssueStatus.PENDING.value
    conn.execute("DROP TRIGGER fail_entry")
    recovered = run_batch(conn, "l4-d1", course_registry,
                          target_period=TARGET)
    assert recovered["result"] in ("completed",
                                   "completed_with_open_issues")
    issue = conn.execute(
        "SELECT status FROM issue WHERE issue_id=?", (issue_id,)).fetchone()
    assert issue["status"] == IssueStatus.DEFERRED.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1
