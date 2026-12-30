"""有限互动与双配置分类兜底。

对应样本：STATE-001/002/003/004/007、DUAL-001。
"""
import pytest
from conftest import inject

from bookkeeper.domain.enums import (
    ClassificationStatus,
    EventStatus,
    IssueStatus,
)
from bookkeeper.services.batch import run_batch
from bookkeeper.services.interaction import (
    MAX_ASK_ATTEMPTS,
    answer_issue,
    build_interaction_pack,
)

UNKNOWN_MERCHANT = {
    "merchant": "未知商户XYZ",
    "paid_at": "2026-12-20T10:00:00+08:00",
    "paid_amount_minor": 3000,
    "consumption_kind": "ordinary_consumption",
}


def _inject_unknown(conn):
    inject(conn, record_type="payment", record_id="tx-u1",
           normalized=UNKNOWN_MERCHANT)


def test_no_progress_keeps_pending(conn, course_registry):
    """STATE-001：用户未触及该问题 → 保持 pending，no_progress+1。"""
    _inject_unknown(conn)
    run_batch(conn, "b1", course_registry)
    pack = build_interaction_pack(conn, batch_key="b1",
                                  registry=course_registry)
    items = pack["sections"]["new_this_batch"]
    assert len(items) == 1
    issue_id = items[0]["issue_id"]
    assert items[0]["attempt_count"] == 1

    result = answer_issue(conn, course_registry, issue_id)
    assert result == "no_progress"
    row = conn.execute(
        "SELECT status, no_progress_count FROM issue WHERE issue_id=?",
        (issue_id,),
    ).fetchone()
    assert row["status"] == IssueStatus.PENDING.value
    assert row["no_progress_count"] == 1


def test_valid_answer_resolves_and_recomputes(conn, course_registry):
    """answered → 校验通过 → resolved，且分类应用到事项并允许入账。"""
    _inject_unknown(conn)
    run_batch(conn, "b2", course_registry)
    issue_id = build_interaction_pack(
        conn, batch_key="b2", registry=course_registry
    )["sections"]["new_this_batch"][0]["issue_id"]
    result = answer_issue(conn, course_registry, issue_id, category="CO-FOOD")
    assert result == "resolved"
    event = conn.execute(
        "SELECT category_id, classification_status, status"
        " FROM economic_event"
    ).fetchone()
    assert event["category_id"] == "CO-FOOD"
    assert event["classification_status"] == \
        ClassificationStatus.CONFIRMED.value
    assert event["status"] == EventStatus.READY.value


def test_invalid_answer_reopens_new_version(conn, course_registry):
    """STATE-004：校验不通过 → 回 open 新版本，不得 resolved。"""
    _inject_unknown(conn)
    run_batch(conn, "b3", course_registry)
    issue_id = build_interaction_pack(
        conn, batch_key="b3", registry=course_registry
    )["sections"]["new_this_batch"][0]["issue_id"]
    result = answer_issue(conn, course_registry, issue_id, category="CO-NOPE")
    assert result == "reopened"
    row = conn.execute(
        "SELECT status, version FROM issue WHERE issue_id=?", (issue_id,)
    ).fetchone()
    assert row["status"] == IssueStatus.OPEN.value
    assert row["version"] == 2


@pytest.mark.parametrize(
    "profile,expected_category",
    [("course", "SYS-UNCLASSIFIED-EXPENSE"), ("personal", "PE-RESERVE")],
)
def test_fallback_after_three_attempts(
    conn, profile, expected_category, request
):
    """STATE-002 + DUAL-001：三次上限后兜底成功 → deferred，目标不串用。

    M4-B 时序（attempt_policies 1.1.0）：第三次为最终重提，本批不兜底；
    下一计划批次仍无回答才进入到期集合并兜底。
    """
    registry = request.getfixturevalue(f"{profile}_registry")
    _inject_unknown(conn)
    # 三个批次：初次＋2 次重提，均无有效回答
    for i in range(MAX_ASK_ATTEMPTS):
        run_batch(conn, f"bf-{i}", registry)
    issue = conn.execute("SELECT * FROM issue").fetchone()
    assert issue["attempt_count"] == MAX_ASK_ATTEMPTS
    assert issue["status"] == IssueStatus.PENDING.value  # 最终重提批次不兜底
    # 第四批次：到期集合触发兜底
    run_batch(conn, "bf-3", registry)
    issue = conn.execute("SELECT * FROM issue").fetchone()
    assert issue["attempt_count"] == MAX_ASK_ATTEMPTS
    assert issue["status"] == IssueStatus.DEFERRED.value

    event = conn.execute(
        "SELECT status, classification_status, category_id"
        " FROM economic_event"
    ).fetchone()
    assert event["status"] == EventStatus.POSTED.value
    assert event["classification_status"] == \
        ClassificationStatus.PROVISIONAL.value
    assert event["category_id"] == expected_category
    entries = conn.execute("SELECT * FROM ledger_entry").fetchall()
    assert len(entries) == 1


def test_fallback_write_failure_not_deferred(conn, course_registry):
    """STATE-003/CRASH-005/M1-003：兜底写入失败整体回滚，
    事项保持 blocked、问题保持 pending、记 L4；恢复后兜底一致生效。"""
    _inject_unknown(conn)
    for i in range(MAX_ASK_ATTEMPTS - 1):
        run_batch(conn, f"bg-{i}", course_registry)

    from bookkeeper.services.batch import get_or_create_batch
    from bookkeeper.services.interaction import (
        apply_fallbacks,
        deliver_interaction_pack,
    )
    from bookkeeper.services.posting import write_entry
    get_or_create_batch(conn, "bg-final", "weekly")
    deliver_interaction_pack(conn, batch_key="bg-final",
                             registry=course_registry)  # 第 3 次（最终重提）
    issue_id = conn.execute("SELECT issue_id FROM issue").fetchone()[0]

    # 用触发器注入真实分录写入失败（M1-003 复验方式）
    conn.execute(
        "CREATE TRIGGER fail_entry BEFORE INSERT ON ledger_entry"
        " BEGIN SELECT RAISE(ABORT, 'injected failure'); END;"
    )
    # 显式到期集合（模拟 N+3 批次语义，M4-B 到期集合驱动）
    result = apply_fallbacks(conn, course_registry, write_entry,
                             due_issue_ids=[issue_id])
    assert result["failed"]
    assert result["l4"] is not None
    issue = conn.execute("SELECT * FROM issue").fetchone()
    assert issue["status"] == IssueStatus.PENDING.value
    event = conn.execute(
        "SELECT status, category_id, classification_status"
        " FROM economic_event"
    ).fetchone()
    # 失败不得遗留 ready_to_post 或无类目就绪状态
    assert event["status"] == EventStatus.BLOCKED.value
    assert event["category_id"] is None
    assert event["classification_status"] == \
        ClassificationStatus.UNCLASSIFIED.value
    exc = conn.execute(
        "SELECT * FROM exception_record WHERE level='L4'"
    ).fetchone()
    assert exc is not None
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry"
    ).fetchone()["c"] == 0

    # 移除故障后重跑：兜底必须一致生效（类目、暂记、deferred、一条分录）
    conn.execute("DROP TRIGGER fail_entry")
    result2 = apply_fallbacks(conn, course_registry, write_entry,
                              due_issue_ids=[issue_id])
    assert result2["deferred"]
    event = conn.execute(
        "SELECT status, category_id, classification_status"
        " FROM economic_event"
    ).fetchone()
    assert event["status"] == EventStatus.POSTED.value
    assert event["category_id"] == "SYS-UNCLASSIFIED-EXPENSE"
    assert event["classification_status"] == \
        ClassificationStatus.PROVISIONAL.value
    issue = conn.execute("SELECT status FROM issue").fetchone()
    assert issue["status"] == IssueStatus.DEFERRED.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry"
    ).fetchone()["c"] == 1


def test_single_event_block_does_not_block_others(conn, course_registry):
    """STATE-007：一个分类问题不阻断其他已确定事项。"""
    inject(conn, record_type="payment", record_id="tx-ok",
           normalized={
               "merchant": "沃尔玛",
               "product": "超市采买",
               "paid_at": "2026-12-20T09:00:00+08:00",
               "paid_amount_minor": 2000,
               "consumption_kind": "ordinary_consumption",
           })
    _inject_unknown(conn)
    summary = run_batch(conn, "b7", course_registry)
    assert summary["result"] == "completed_with_open_issues"
    statuses = {
        r["event_id"]: r["status"]
        for r in conn.execute("SELECT event_id, status FROM economic_event")
    }
    assert sorted(statuses.values()) == sorted(
        [EventStatus.POSTED.value, EventStatus.BLOCKED.value]
    )
