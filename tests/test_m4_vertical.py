"""M4-D 最终垂直验收（VERT-M4-001）。

综合场景：A 事实完整正常消费 / B 仅分类不明 / C 金额不明 /
D 关联冲突 / E 来源覆盖缺口 / F 有效回答 / G 无进展兜底。
双配置分别验收（B、G 兜底目标不串用）。
"""
import json

import pytest
from conftest import inject

from bookkeeper.domain.enums import (
    ClassificationStatus,
    EventStatus,
    IssueStatus,
)
from bookkeeper.services.batch import run_batch
from bookkeeper.services.capture import declare_coverage, register_gap
from bookkeeper.services.interaction import (
    derive_supplement_list,
    submit_feedback,
)

TARGET = "2026-12"


def _pay(merchant, paid_at, amount, **extra):
    base = {"merchant": merchant, "paid_at": paid_at,
            "consumption_kind": "ordinary_consumption"}
    if amount is not None:
        base["paid_amount_minor"] = amount
    base.update(extra)
    return base


def _setup(conn, registry, profile, food_category):
    # E：来源覆盖合同＋缺口 → 定向补证
    declare_coverage(conn, declaration_id=f"d-{profile}", profile=profile,
                     sources=[{
                         "source_id": "taobao", "account_id": "acc-1",
                         "source_type": "taobao_order",
                         "account_owner": "tester",
                         "payment_methods_covered": ["alipay"],
                         "coverage_start": "2026-12-01",
                         "coverage_status": "declared_complete"}])
    register_gap(conn, source_id="taobao", account_id="acc-1",
                 range_start="2026-12-15", range_end="2026-12-18",
                 reason="auth_expired")
    derive_supplement_list(conn, profile)
    # A 正常消费（规则命中）
    inject(conn, record_type="payment", record_id="tx-va",
           normalized=_pay("沃尔玛", "2026-12-20T09:00:00+08:00", 2000,
                           product="超市采买"))
    # B 仅分类不明
    inject(conn, record_type="payment", record_id="tx-vb",
           normalized=_pay("未知商户B", "2026-12-20T10:00:00+08:00", 3000))
    # C 金额不明
    inject(conn, record_type="payment", record_id="tx-vc",
           normalized=_pay("某商户C", "2026-12-20T11:00:00+08:00", None))
    # F 将被有效回答
    inject(conn, record_type="payment", record_id="tx-vf",
           normalized=_pay("未知商户F", "2026-12-20T12:00:00+08:00", 4000))
    # G 将连续无进展
    inject(conn, record_type="payment", record_id="tx-vg",
           normalized=_pay("未知商户G", "2026-12-20T13:00:00+08:00", 5000))
    # D：同一订单被两笔支付声明 → 关联冲突
    inject(conn, record_type="order", platform="taobao", account="acc-1",
           record_id="order-d1",
           normalized={"merchant": "某店D",
                       "ordered_at": "2026-12-19T10:00:00+08:00",
                       "display_amount_minor": 6000,
                       "order_status": "paid"})
    for rid in ("tx-vd1", "tx-vd2"):
        inject(conn, record_type="payment", record_id=rid,
               normalized=_pay("某店D", "2026-12-19T11:00:00+08:00", 6000,
                               merchant_order_no="order-d1"))
    return food_category


def _events_by_amount(conn):
    grouped: dict = {}
    for r in conn.execute("SELECT * FROM economic_event").fetchall():
        grouped.setdefault(r["amount_minor"], []).append(dict(r))
    return grouped


def _feedback_replay_snapshot(conn):
    """反馈重放前后的业务与动作快照（feedback_replay_double_count）。"""
    def count(sql, params=()):
        return conn.execute(sql, params).fetchone()["c"]

    return {
        "answers": count(
            "SELECT COUNT(*) c FROM audit_record WHERE action='answer_issue'"),
        "no_progress_audits": count(
            "SELECT COUNT(*) c FROM audit_record"
            " WHERE action='no_progress_mark'"),
        "no_progress_total": count(
            "SELECT COALESCE(SUM(no_progress_count),0) c FROM issue"),
        "fallbacks": count(
            "SELECT COUNT(*) c FROM audit_record WHERE action='fallback'"),
        "entries": [dict(r) for r in conn.execute(
            "SELECT * FROM ledger_entry ORDER BY entry_id").fetchall()],
        "notification_audits": count(
            "SELECT COUNT(*) c FROM audit_record WHERE action='deliver_issue'"
            " AND result='notification'"),
        "notified_issues": count(
            "SELECT COUNT(*) c FROM issue WHERE json_extract(fallback_record,"
            " '$.notification_notified_at') IS NOT NULL"),
        "business_objects": {
            table: count(f"SELECT COUNT(*) c FROM {table}")
            for table in (
                "economic_event", "issue", "classification_precedent",
                "observation", "evidence", "event_observation",
                "coverage_gap", "batch")
        },
    }


def _run_vertical(conn, registry, profile, food_category, fallback_target):
    _setup(conn, registry, profile, food_category)

    # 批次 1：A 入账；B/C/D 互不阻断；E 只影响覆盖；F/G 待答
    s1 = run_batch(conn, "v-1", registry, target_period=TARGET)
    assert s1["result"] == "completed_with_open_issues"
    by_amount = _events_by_amount(conn)
    assert by_amount[2000][0]["status"] == EventStatus.POSTED.value
    assert by_amount[3000][0]["status"] == EventStatus.BLOCKED.value
    assert by_amount[None][0]["status"] == EventStatus.BLOCKED.value
    conflicts = by_amount[6000]
    assert len(conflicts) == 2
    assert all(e["match_status"] == "ambiguous_blocked"
               for e in conflicts)
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE issue_type='link_ambiguous'"
    ).fetchone()["c"] == 2
    supp = conn.execute(
        "SELECT * FROM issue WHERE issue_type='evidence_supplement'"
    ).fetchone()
    assert supp is not None

    # F：有效回答经校验重算
    f_issue = conn.execute(
        "SELECT i.issue_id FROM issue i JOIN economic_event e"
        " ON i.scope='event:'||e.event_id"
        " WHERE e.amount_minor=4000 AND i.issue_type='classification'"
    ).fetchone()["issue_id"]
    f_answers = [{"issue_id": f_issue, "category": food_category}]
    f_feedback = submit_feedback(conn, registry, batch_key="v-1",
                                 feedback_batch_id="fb-v1",
                                 answers=f_answers)
    assert f_feedback["answered"] == [
        {"issue_id": f_issue, "result": "resolved"}]

    # feedback_replay_double_count：同反馈立即重放，动作与业务对象零增长。
    before_replay = _feedback_replay_snapshot(conn)
    f_replay = submit_feedback(conn, registry, batch_key="v-1",
                               feedback_batch_id="fb-v1", answers=f_answers)
    assert f_replay["replayed"] is True
    assert _feedback_replay_snapshot(conn) == before_replay

    # 终态批次不因反馈重开；同批幂等重放执行已回答事项的正式入账。
    run_batch(conn, "v-1", registry, target_period=TARGET)
    f_event = conn.execute(
        "SELECT * FROM economic_event WHERE amount_minor=4000").fetchone()
    assert f_event["status"] == EventStatus.POSTED.value
    assert f_event["category_id"] == food_category
    assert f_event["classification_status"] == \
        ClassificationStatus.CONFIRMED.value
    f_entries = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?",
        (f_event["event_id"],)).fetchall()
    assert len(f_entries) == 1
    assert f_entries[0]["event_id"] == f_event["event_id"]
    assert f_entries[0]["entry_type"] == "expense"
    assert f_entries[0]["amount_minor"] == 4000
    assert f_entries[0]["rule_version"] == registry.version

    # 最简真实证据链：F 事项 → 关联观察 → observation.evidence_ref → evidence。
    f_trace = conn.execute(
        "SELECT o.observation_id, o.platform_record_id, o.evidence_ref,"
        " ev.evidence_id FROM event_observation eo"
        " JOIN observation o ON o.observation_id=eo.observation_id"
        " JOIN evidence ev ON ev.evidence_id=o.evidence_ref"
        " WHERE eo.event_id=? AND o.platform_record_id='tx-vf'",
        (f_event["event_id"],)).fetchall()
    assert len(f_trace) == 1
    assert f_trace[0]["evidence_id"] == f_trace[0]["evidence_ref"]

    # G：连续三个反馈包未触及 → 无进展立即兜底（attempt 仅 1）
    for i in range(3):
        submit_feedback(conn, registry, batch_key="v-1",
                        feedback_batch_id=f"fb-vg-{i}", answers=[])
    g_event = conn.execute(
        "SELECT status, classification_status, category_id"
        " FROM economic_event WHERE amount_minor=5000").fetchone()
    assert g_event["status"] == EventStatus.POSTED.value
    assert g_event["classification_status"] == "provisional"
    assert g_event["category_id"] == fallback_target

    # 批次 2-4：完成其余批次兜底；第四次提问时序由 fallback 专实验证。
    for i in (2, 3, 4):
        run_batch(conn, f"v-{i}", registry, target_period=TARGET)

    # B：双配置分类兜底并入账
    b_event = conn.execute(
        "SELECT status, classification_status, category_id"
        " FROM economic_event WHERE amount_minor=3000").fetchone()
    assert b_event["status"] == EventStatus.POSTED.value
    assert b_event["classification_status"] == "provisional"
    assert b_event["category_id"] == fallback_target
    # C：deferred_unposted，零分录
    assert _events_by_amount(conn)[None][0]["status"] == \
        EventStatus.DEFERRED_UNPOSTED.value
    # D：两笔均 deferred_unposted，不按未关联消费入账
    d_events = _events_by_amount(conn)[6000]
    assert all(e["status"] == EventStatus.DEFERRED_UNPOSTED.value
               for e in d_events)
    # E：停止追问，缺口保持 open，重复派生不新建
    supp = conn.execute(
        "SELECT * FROM issue WHERE issue_type='evidence_supplement'"
    ).fetchone()
    assert supp["status"] == IssueStatus.DEFERRED.value
    assert json.loads(supp["fallback_record"])["action"] == \
        "stop_routine_ask_keep_gap_open"
    assert conn.execute(
        "SELECT status FROM coverage_gap").fetchone()["status"] == "open"
    derive_supplement_list(conn, profile)
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue"
        " WHERE issue_type='evidence_supplement'").fetchone()["c"] == 1
    # 分录：A、B、F、G 共 4 条
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 4

    # 批次 5：全部兜底事项均已形成可靠通知（G 在 v-2、其余在 v-5）
    run_batch(conn, "v-5", registry, target_period=TARGET)
    notified = conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE status='deferred'"
        " AND json_extract(fallback_record,"
        "'$.notification_notified_at') IS NOT NULL").fetchone()["c"]
    deferred_total = conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE status='deferred'"
    ).fetchone()["c"]
    assert notified == deferred_total == 6  # B/C/D×2/E/G
    # 全部通知审计可追溯（每问题恰好一次通知投递）
    notification_audits = conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE action='deliver_issue'"
        " AND result='notification'").fetchone()["c"]
    assert notification_audits == 6
    # 整批重放不重复计数、入账或通知（业务对象与业务动作审计零增长）
    counts_before = {
        t: conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
        for t in ("economic_event", "ledger_entry", "issue")}
    business_audits_before = conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE action IN"
        " ('deliver_issue','fallback','post','create_issue',"
        " 'create_event')").fetchone()["c"]
    for key in ("v-4", "v-5"):
        run_batch(conn, key, registry, target_period=TARGET)
    for t, before in counts_before.items():
        assert conn.execute(
            f"SELECT COUNT(*) c FROM {t}").fetchone()["c"] == before, t
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE action IN"
        " ('deliver_issue','fallback','post','create_issue',"
        " 'create_event')").fetchone()["c"] == business_audits_before
    return {"b_event": dict(b_event)}


def test_vertical_course(conn, course_registry):
    """VERT-M4-001（course）：B/G 兜底到待分类支出。"""
    _run_vertical(conn, course_registry, "course", "CO-FOOD",
                  "SYS-UNCLASSIFIED-EXPENSE")


def test_vertical_personal(conn, personal_registry):
    """VERT-M4-001（personal）：B/G 兜底到备用金，provisional 保留。"""
    _run_vertical(conn, personal_registry, "personal", "PE-FOOD",
                  "PE-RESERVE")
