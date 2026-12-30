"""金额未决与事实性问题的回答分派。

对应审查：M1-001（缺金额不伪装确定）、M1-004（按问题类型分派回答）、
M1-005（迁移原子性）。
"""
import pytest
from conftest import inject

from bookkeeper.domain.enums import EventStatus, IssueStatus
from bookkeeper.services.batch import run_batch
from bookkeeper.services.interaction import (
    answer_issue,
    build_interaction_pack,
)
from bookkeeper.storage import connect, migrate
from bookkeeper.storage.migrate import migrate as run_migrations

NO_AMOUNT = {
    "merchant": "沃尔玛",
    "product": "超市采买",
    "paid_at": "2026-12-20T10:00:00+08:00",
    "consumption_kind": "ordinary_consumption",
    # 无 paid_amount_minor
}

UNDETERMINED = {
    "merchant": "某商户",
    "paid_at": "2026-12-20T10:00:00+08:00",
    "paid_amount_minor": 800,
    "consumption_kind": "undetermined",
}


def test_missing_amount_not_disguised(conn, course_registry):
    """M1-001：缺金额 → unknown/blocked/有问题/批次带遗留，不入账。"""
    inject(conn, record_type="payment", record_id="tx-noamt",
           normalized=NO_AMOUNT)
    summary = run_batch(conn, "amt-1", course_registry)

    event = conn.execute(
        "SELECT status, amount_minor, amount_status,"
        " paid_amount_confirmed FROM economic_event"
    ).fetchone()
    assert event["amount_minor"] is None
    assert event["amount_status"] == "unknown"
    assert event["paid_amount_confirmed"] == 0
    assert event["status"] == EventStatus.BLOCKED.value

    issues = conn.execute(
        "SELECT issue_type FROM issue"
    ).fetchall()
    assert any(i["issue_type"] == "amount_unknown" for i in issues)
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry"
    ).fetchone()["c"] == 0
    # M4-C：本批无可入账事项且全部等待用户反馈 → awaiting（非终态）
    assert summary["result"] == "awaiting_feedback"
    assert conn.execute(
        "SELECT finished_at FROM batch WHERE batch_key='amt-1'"
    ).fetchone()["finished_at"] is None


def test_amount_answer_uses_user_specified(conn, course_registry):
    """金额未决问题接受金额回答 → user_specified，下游重算后可入账。"""
    inject(conn, record_type="payment", record_id="tx-noamt2",
           normalized=NO_AMOUNT)
    run_batch(conn, "amt-2", course_registry)
    issue = conn.execute(
        "SELECT issue_id FROM issue WHERE issue_type='amount_unknown'"
    ).fetchone()
    # 类目回答必须被拒绝
    with pytest.raises(ValueError):
        answer_issue(conn, course_registry, issue["issue_id"],
                     category="CO-FOOD")
    result = answer_issue(conn, course_registry, issue["issue_id"],
                          amount_minor=9800)
    assert result == "resolved"
    event = conn.execute(
        "SELECT amount_minor, amount_status, recognition_basis, status"
        " FROM economic_event"
    ).fetchone()
    assert event["amount_minor"] == 9800
    assert event["amount_status"] == "confirmed"
    assert event["recognition_basis"] == "user_specified"


def test_kind_issue_rejects_category_answer(conn, course_registry):
    """M1-004：消费属性问题拒绝类目回答；属性回答后下游重算。"""
    inject(conn, record_type="payment", record_id="tx-kind",
           normalized=UNDETERMINED)
    summary = run_batch(conn, "kind-1", course_registry)
    # M4-C：本批无可入账事项且全部等待用户反馈 → awaiting（非终态）
    assert summary["result"] == "awaiting_feedback"
    assert conn.execute(
        "SELECT finished_at FROM batch WHERE batch_key='kind-1'"
    ).fetchone()["finished_at"] is None
    issue = conn.execute(
        "SELECT issue_id FROM issue"
        " WHERE issue_type='consumption_kind_unknown'"
    ).fetchone()

    with pytest.raises(ValueError):
        answer_issue(conn, course_registry, issue["issue_id"],
                     category="CO-FOOD")
    # 问题仍未解决
    row = conn.execute(
        "SELECT status FROM issue WHERE issue_id=?", (issue["issue_id"],)
    ).fetchone()
    assert row["status"] == IssueStatus.PENDING.value

    result = answer_issue(conn, course_registry, issue["issue_id"],
                          consumption_kind="ordinary_consumption")
    assert result == "resolved"
    event = conn.execute(
        "SELECT consumption_kind, status FROM economic_event"
    ).fetchone()
    assert event["consumption_kind"] == "ordinary_consumption"
    # 无规则命中 → 产生后续分类问题，不静默完成
    assert event["status"] == EventStatus.BLOCKED.value
    followup = conn.execute(
        "SELECT issue_type FROM issue WHERE issue_type='classification'"
    ).fetchone()
    assert followup is not None


def test_kind_answer_non_expense_excludes(conn, course_registry):
    """消费属性回答为投资划转 → 明确排除，不计支出。"""
    inject(conn, record_type="payment", record_id="tx-kind2",
           normalized=UNDETERMINED)
    run_batch(conn, "kind-2", course_registry)
    issue = conn.execute(
        "SELECT issue_id FROM issue"
        " WHERE issue_type='consumption_kind_unknown'"
    ).fetchone()
    result = answer_issue(conn, course_registry, issue["issue_id"],
                          consumption_kind="investment_transfer")
    assert result == "resolved"
    event = conn.execute(
        "SELECT status FROM economic_event"
    ).fetchone()
    assert event["status"] == EventStatus.EXCLUDED.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry"
    ).fetchone()["c"] == 0


def test_migration_atomic_on_failure(tmp_path):
    """M1-005：迁移失败整体回滚，修复后可安全重入。"""
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "0001_bad.sql").write_text(
        "CREATE TABLE t1 (id INTEGER);\n"
        "CREATE TABLE t1 (id INTEGER);\n",  # 第二张表必然失败
        encoding="utf-8",
    )
    db = tmp_path / "mig.db"
    conn = connect(db)
    with pytest.raises(Exception):
        run_migrations(conn, migrations_dir=mig_dir)
    # 回滚：表不存在、版本未登记
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "t1" not in tables
    assert conn.execute(
        "SELECT COUNT(*) c FROM schema_migrations"
    ).fetchone()["c"] == 0

    # 修复后重入成功
    (mig_dir / "0001_bad.sql").write_text(
        "CREATE TABLE t1 (id INTEGER);\n", encoding="utf-8"
    )
    done = run_migrations(conn, migrations_dir=mig_dir)
    assert done == [1]
    # 再次执行为幂等空转
    assert run_migrations(conn, migrations_dir=mig_dir) == []
    conn.close()


def test_compound_fact_issues_both_tracked(conn, course_registry):
    """M1-007：金额与消费属性同时未知 → 两个问题都登记；
    补金额后消费属性问题保留，事项不进入 ready，不消失。"""
    inject(conn, record_type="payment", record_id="tx-compound",
           normalized={
               "merchant": "某商户",
               "paid_at": "2026-12-20T10:00:00+08:00",
               "consumption_kind": "undetermined",
               # 无 paid_amount_minor
           })
    summary = run_batch(conn, "compound-1", course_registry)
    # M4-C：本批无可入账事项且全部等待用户反馈 → awaiting（非终态）
    assert summary["result"] == "awaiting_feedback"

    types = {
        r["issue_type"]
        for r in conn.execute("SELECT issue_type FROM issue")
    }
    assert types == {"amount_unknown", "consumption_kind_unknown"}
    event = conn.execute(
        "SELECT status, paid_amount_confirmed, recognition_basis"
        " FROM economic_event"
    ).fetchone()
    assert event["status"] == EventStatus.BLOCKED.value
    assert event["paid_amount_confirmed"] == 0
    assert event["recognition_basis"] is None

    # 回答金额后：消费属性仍未决 → 保持 blocked，属性问题保留
    amount_issue = conn.execute(
        "SELECT issue_id FROM issue WHERE issue_type='amount_unknown'"
    ).fetchone()
    result = answer_issue(conn, course_registry,
                          amount_issue["issue_id"], amount_minor=800)
    assert result == "resolved"
    event = conn.execute(
        "SELECT status, consumption_kind, duplicate_status"
        " FROM economic_event"
    ).fetchone()
    assert event["status"] == EventStatus.BLOCKED.value
    assert event["consumption_kind"] == "undetermined"

    active = conn.execute(
        "SELECT issue_type FROM issue"
        " WHERE status IN ('open','pending','answered')"
    ).fetchall()
    assert len(active) == 1
    assert active[0]["issue_type"] == "consumption_kind_unknown"

    # 下一批次：属性问题被投递，事项有明确处理入口，不滞留
    summary2 = run_batch(conn, "compound-2", course_registry)
    assert summary2["open_issues"] == 1
    assert summary2["result"] == "completed_with_open_issues"
    pack = build_interaction_pack(conn, batch_key="compound-2",
                                  registry=course_registry)
    # 上批创建的问题本批重提，进入更早周期遗留分区
    items = pack["sections"]["earlier_leftover"]
    assert len(items) == 1
    assert items[0]["issue_type"] == "consumption_kind_unknown"

    # 问题不重复创建：重跑重评后同类活跃问题仍只有一个
    run_batch(conn, "compound-3", course_registry)
    kind_issues = conn.execute(
        "SELECT COUNT(*) c FROM issue"
        " WHERE issue_type='consumption_kind_unknown'"
    ).fetchone()["c"]
    assert kind_issues == 1


def test_exclusion_cancels_sibling_issues(conn, course_registry):
    """M1-008：复合未决事项被确认为非支出后，其他未回答问题
    按状态机 cancelled，不再追问，批次可正常完成。"""
    inject(conn, record_type="payment", record_id="tx-excl",
           normalized={
               "merchant": "某商户",
               "paid_at": "2026-12-20T10:00:00+08:00",
               "consumption_kind": "undetermined",
               # 无 paid_amount_minor：金额与属性同时未决
           })
    run_batch(conn, "excl-1", course_registry)
    kind_issue = conn.execute(
        "SELECT issue_id FROM issue"
        " WHERE issue_type='consumption_kind_unknown'"
    ).fetchone()
    amount_issue = conn.execute(
        "SELECT issue_id FROM issue WHERE issue_type='amount_unknown'"
    ).fetchone()

    # 不答金额，先答属性为投资划转 → 排除
    result = answer_issue(conn, course_registry,
                          kind_issue["issue_id"],
                          consumption_kind="investment_transfer")
    assert result == "resolved"

    event = conn.execute(
        "SELECT status FROM economic_event"
    ).fetchone()
    assert event["status"] == EventStatus.EXCLUDED.value

    amount_row = conn.execute(
        "SELECT status, resolution FROM issue WHERE issue_id=?",
        (amount_issue["issue_id"],),
    ).fetchone()
    assert amount_row["status"] == IssueStatus.CANCELLED.value
    assert "event_excluded:investment_transfer" in amount_row["resolution"]

    # 后续批次：无活跃问题，不再追问，批次正常完成
    for i in range(3):
        summary = run_batch(conn, f"excl-next-{i}", course_registry)
    assert summary["open_issues"] == 0
    assert summary["result"] == "completed"
    attempt = conn.execute(
        "SELECT attempt_count FROM issue WHERE issue_id=?",
        (amount_issue["issue_id"],),
    ).fetchone()["attempt_count"]
    assert attempt <= 1  # 取消后不再重提
