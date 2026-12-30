"""M4-A：四分区互动包、可靠投递与兜底通知。

对应样本：samples/interaction_m4/pack_samples.yaml（PACK-001—012）。
"""
import json

from conftest import inject

from bookkeeper.domain.enums import IssueStatus
from bookkeeper.services.batch import get_or_create_batch, run_batch
from bookkeeper.services.helpers import audit
from bookkeeper.services.interaction import (
    SECTION_EARLIER,
    SECTION_LAST_MONTH,
    SECTION_NEW,
    SECTION_NOTIFICATIONS,
    build_interaction_pack,
    compute_fallback_due,
    deliver_interaction_pack,
)

TARGET = "2026-12"


def _pay(paid_at, amount=3000):
    return {"merchant": "未知商户XYZ", "paid_at": paid_at,
            "paid_amount_minor": amount,
            "consumption_kind": "ordinary_consumption"}


def _inject_unknown(conn, record_id, paid_at):
    inject(conn, record_type="payment", record_id=record_id,
           normalized=_pay(paid_at))


def _sections_map(pack):
    return {item["issue_id"]: section
            for section, items in pack["sections"].items()
            for item in items}


def _issues_by_date(conn):
    rows = conn.execute(
        "SELECT i.*, e.business_time FROM issue i"
        " JOIN economic_event e ON i.scope='event:'||e.event_id"
        " WHERE i.issue_type='classification'").fetchall()
    return {r["business_time"][:10]: dict(r) for r in rows}


def _deliver_audits(conn, issue_id):
    return conn.execute(
        "SELECT * FROM audit_record WHERE action='deliver_issue'"
        " AND issue_id=? ORDER BY timestamp", (issue_id,)).fetchall()


def _drive_to_deferred(conn, registry, record_id, paid_at, prefix):
    """注入未知商户支付并跑批次到达上限，第四批触发分类兜底。

    M4-B 时序：第三次投递为最终重提（本批不兜底），下一批到期兜底。
    """
    _inject_unknown(conn, record_id, paid_at)
    for i in range(4):
        run_batch(conn, f"{prefix}-{i}", registry, target_period=TARGET)
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='classification'"
    ).fetchone()
    assert issue["status"] == IssueStatus.DEFERRED.value
    return issue


def test_sections_assigned(conn, course_registry):
    """PACK-001/002：四分区归属与全局唯一。"""
    i4 = _drive_to_deferred(conn, course_registry, "tx-d",
                            "2026-12-01T10:00:00+08:00", "pd")
    _inject_unknown(conn, "tx-m11", "2026-11-15T10:00:00+08:00")
    _inject_unknown(conn, "tx-m10", "2026-10-15T10:00:00+08:00")
    _inject_unknown(conn, "tx-m12", "2026-12-26T10:00:00+08:00")
    run_batch(conn, "b-old", course_registry, target_period=TARGET)

    old = build_interaction_pack(conn, batch_key="b-old",
                                 registry=course_registry)
    old_map = _sections_map(old)
    by_date = _issues_by_date(conn)
    # 本批首次投递 → 本周新增；已兜底未通知 → 通知区
    assert old_map[by_date["2026-11-15"]["issue_id"]] == SECTION_NEW
    assert old_map[by_date["2026-10-15"]["issue_id"]] == SECTION_NEW
    assert old_map[by_date["2026-12-26"]["issue_id"]] == SECTION_NEW
    assert old_map[i4["issue_id"]] == SECTION_NOTIFICATIONS

    _inject_unknown(conn, "tx-new", "2026-12-27T10:00:00+08:00")
    run_batch(conn, "b-new", course_registry, target_period=TARGET)
    new = build_interaction_pack(conn, batch_key="b-new",
                                 registry=course_registry)
    new_map = _sections_map(new)
    by_date = _issues_by_date(conn)
    assert new_map[by_date["2026-12-27"]["issue_id"]] == SECTION_NEW
    # 上月 origin_period → 上月遗留；更早月份与本月更早批次 → 更早遗留
    assert new_map[by_date["2026-11-15"]["issue_id"]] == SECTION_LAST_MONTH
    assert new_map[by_date["2026-10-15"]["issue_id"]] == SECTION_EARLIER
    assert new_map[by_date["2026-12-26"]["issue_id"]] == SECTION_EARLIER
    # 全局唯一：无 issue_id 出现在两个分区
    all_ids = [item["issue_id"] for items in new["sections"].values()
               for item in items]
    assert len(all_ids) == len(set(all_ids))
    # 通知已在 b-old 投递 → 不再出现
    assert i4["issue_id"] not in new_map


def test_build_is_pure_preview(conn, course_registry):
    """PACK-003：预览不写状态、不消耗次数。"""
    _inject_unknown(conn, "tx-p3", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "b-p3", course_registry, target_period=TARGET)
    issue = _issues_by_date(conn)["2026-12-20"]
    audits_before = conn.execute(
        "SELECT COUNT(*) c FROM audit_record").fetchone()["c"]
    build_interaction_pack(conn, batch_key="b-p3", registry=course_registry)
    build_interaction_pack(conn, batch_key="b-p3", registry=course_registry)
    row = conn.execute("SELECT attempt_count, status FROM issue"
                       " WHERE issue_id=?", (issue["issue_id"],)).fetchone()
    assert row["attempt_count"] == 1
    assert row["status"] == IssueStatus.PENDING.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record").fetchone()["c"] == audits_before


def test_same_batch_repeated_delivery_idempotent(conn, course_registry):
    """PACK-004：同批同版本重复投递零计数。"""
    _inject_unknown(conn, "tx-p4", "2026-12-20T10:00:00+08:00")
    summary = run_batch(conn, "b-p4", course_registry, target_period=TARGET)
    assert len(summary["issues_delivered"]["delivered"]) == 1
    second = deliver_interaction_pack(conn, batch_key="b-p4",
                                      registry=course_registry)
    assert second["delivered"] == []
    assert second["skipped"] == 1
    assert conn.execute("SELECT attempt_count FROM issue"
                        ).fetchone()["attempt_count"] == 1


def test_new_version_redelivers_without_reset(conn, course_registry):
    """PACK-005：新版本再投递，计数在既有值上递增。"""
    from bookkeeper.services.interaction import answer_issue
    _inject_unknown(conn, "tx-p5", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "b-p5a", course_registry, target_period=TARGET)
    issue_id = conn.execute("SELECT issue_id FROM issue").fetchone()[0]
    # 非法类目 → 校验失败重开为 version=2
    assert answer_issue(conn, course_registry, issue_id,
                        category="CO-NOPE") == "reopened"
    run_batch(conn, "b-p5b", course_registry, target_period=TARGET)
    row = conn.execute(
        "SELECT attempt_count, version, status FROM issue"
        " WHERE issue_id=?", (issue_id,)).fetchone()
    assert row["version"] == 2
    assert row["attempt_count"] == 2  # 既有计数上递增，不重置
    assert row["status"] == IssueStatus.PENDING.value
    versions = {json.loads(a["decision"])["issue_version"]
                for a in _deliver_audits(conn, issue_id)}
    assert versions == {1, 2}


def test_final_ask_then_no_fourth_delivery(conn, course_registry):
    """PACK-006：第三次最终重提；第四批进入到期集合、不再投递。"""
    inject(conn, record_type="payment", record_id="tx-p6",
           normalized={"merchant": "沃尔玛",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "consumption_kind": "ordinary_consumption"})
    for i in range(3):
        run_batch(conn, f"b-p6-{i}", course_registry, target_period=TARGET)
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='amount_unknown'").fetchone()
    assert issue["attempt_count"] == 3
    finals = [a for a in _deliver_audits(conn, issue["issue_id"])
              if a["result"] == "final_ask"]
    assert len(finals) == 1
    assert json.loads(finals[0]["decision"])["final_ask"] is True

    audits_before = len(_deliver_audits(conn, issue["issue_id"]))
    run_batch(conn, "b-p6-3", course_registry, target_period=TARGET)
    row = conn.execute("SELECT attempt_count, status FROM issue"
                       " WHERE issue_id=?", (issue["issue_id"],)).fetchone()
    assert row["attempt_count"] == 3  # 无第四次常规投递
    assert len(_deliver_audits(conn, issue["issue_id"])) == audits_before
    # M4-B：到期集合触发事实兜底 → deferred_unposted，零分录
    assert row["status"] == IssueStatus.DEFERRED.value
    event = conn.execute("SELECT status FROM economic_event").fetchone()
    assert event["status"] == "deferred_unposted"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0
    record = json.loads(conn.execute(
        "SELECT fallback_record FROM issue WHERE issue_id=?",
        (issue["issue_id"],)).fetchone()["fallback_record"])
    assert record["action"] == "event_deferred_unposted"


def test_replay_preserves_original_fallback_due_set(conn, course_registry):
    """R-M4-CORE-1：A/B/C 后重放 A 不倒推当前到期集合，D 才兜底。"""
    _inject_unknown(conn, "tx-due-replay", "2026-12-20T10:00:00+08:00")
    # 同事项可直接入账，使 A 以 completed_with_open_issues 终态结束；
    # 否则 A 是 awaiting_feedback，后续调用属于反馈恢复而非终态重放。
    inject(conn, record_type="payment", record_id="tx-due-ready",
           normalized=_pay("2026-12-20T09:00:00+08:00") | {
               "merchant": "沃尔玛", "product": "超市采买"})
    for key in ("due-a", "due-b", "due-c"):
        run_batch(conn, key, course_registry, target_period=TARGET)
    assert conn.execute(
        "SELECT current_stage FROM batch WHERE batch_key='due-a'"
    ).fetchone()["current_stage"] == "completed_with_open_issues"
    issue_id = conn.execute("SELECT issue_id FROM issue").fetchone()[0]
    assert conn.execute(
        "SELECT attempt_count FROM issue WHERE issue_id=?",
        (issue_id,)).fetchone()["attempt_count"] == 3
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1

    replay = run_batch(conn, "due-a", course_registry, target_period=TARGET)
    assert replay["issues_delivered"]["fallback_due"] == []
    assert replay["fallback"]["deferred"] == []
    assert conn.execute(
        "SELECT status FROM issue WHERE issue_id=?", (issue_id,)
    ).fetchone()["status"] == IssueStatus.PENDING.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1
    checkpoint = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key='due-a'"
    ).fetchone()["checkpoint"])
    assert checkpoint["fallback_due_issue_ids"] == []

    final = run_batch(conn, "due-d", course_registry, target_period=TARGET)
    assert final["issues_delivered"]["fallback_due"] == [issue_id]
    assert final["fallback"]["deferred"] == [issue_id]
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 2
    run_batch(conn, "due-d", course_registry, target_period=TARGET)
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 2


def test_unnotified_fallback_persists_then_notified(conn, course_registry):
    """PACK-007/008：未通知不消失；通知后离开通知区。"""
    issue = _drive_to_deferred(conn, course_registry, "tx-p7",
                               "2026-12-01T10:00:00+08:00", "p7")
    get_or_create_batch(conn, "b-p7a", "weekly", TARGET)
    pack = build_interaction_pack(conn, batch_key="b-p7a",
                                  registry=course_registry)
    items = pack["sections"][SECTION_NOTIFICATIONS]
    assert [i["issue_id"] for i in items] == [issue["issue_id"]]
    assert items[0]["notification_only"] is True

    deliver_interaction_pack(conn, batch_key="b-p7a",
                             registry=course_registry)
    record = json.loads(conn.execute(
        "SELECT fallback_record FROM issue WHERE issue_id=?",
        (issue["issue_id"],)).fetchone()["fallback_record"])
    assert record["notification_notified_at"] is not None
    assert record["notification_batch_key"] == "b-p7a"
    assert record["notification_pack_hash"] == pack["pack_hash"]

    get_or_create_batch(conn, "b-p7b", "weekly", TARGET)
    later = build_interaction_pack(conn, batch_key="b-p7b",
                                   registry=course_registry)
    assert issue["issue_id"] not in _sections_map(later)


def test_replay_rebuilds_same_notification(conn, course_registry):
    """PACK-009：当前批重放可重建通知，但写入与审计不重复。"""
    issue = _drive_to_deferred(conn, course_registry, "tx-p9",
                               "2026-12-01T10:00:00+08:00", "p9")
    get_or_create_batch(conn, "b-p9", "weekly", TARGET)
    deliver_interaction_pack(conn, batch_key="b-p9",
                             registry=course_registry)
    notified_at = json.loads(conn.execute(
        "SELECT fallback_record FROM issue WHERE issue_id=?",
        (issue["issue_id"],)).fetchone()["fallback_record"]
    )["notification_notified_at"]
    audits_before = len(_deliver_audits(conn, issue["issue_id"]))

    # 重放同批投递：通知项仍出现（可重建），写入被守卫跳过
    replay = deliver_interaction_pack(conn, batch_key="b-p9",
                                      registry=course_registry)
    assert replay["notifications"] == []
    assert replay["skipped"] >= 1
    pack = build_interaction_pack(conn, batch_key="b-p9",
                                  registry=course_registry)
    assert _sections_map(pack)[issue["issue_id"]] == SECTION_NOTIFICATIONS
    record = json.loads(conn.execute(
        "SELECT fallback_record FROM issue WHERE issue_id=?",
        (issue["issue_id"],)).fetchone()["fallback_record"])
    assert record["notification_notified_at"] == notified_at
    assert len(_deliver_audits(conn, issue["issue_id"])) == audits_before


def test_new_fallback_version_new_notification(conn, course_registry):
    """PACK-010：新兜底版本重新通知，旧版本审计保留。"""
    issue = _drive_to_deferred(conn, course_registry, "tx-p10",
                               "2026-12-01T10:00:00+08:00", "p10")
    get_or_create_batch(conn, "b-p10a", "weekly", TARGET)
    deliver_interaction_pack(conn, batch_key="b-p10a",
                             registry=course_registry)
    # 模拟再次兜底（M4-B 由正式重开路径产生）：新版本未通知
    record = json.loads(conn.execute(
        "SELECT fallback_record FROM issue WHERE issue_id=?",
        (issue["issue_id"],)).fetchone()["fallback_record"])
    old = dict(record)
    record["previous_fallbacks"] = [{k: v for k, v in old.items()
                                     if not k.startswith("notification_")}]
    record["fallback_version"] = 2
    record["notification_notified_at"] = None
    record["notification_batch_key"] = None
    record["notification_pack_hash"] = None
    conn.execute("UPDATE issue SET fallback_record=? WHERE issue_id=?",
                 (json.dumps(record, ensure_ascii=False), issue["issue_id"]))

    get_or_create_batch(conn, "b-p10b", "weekly", TARGET)
    pack = build_interaction_pack(conn, batch_key="b-p10b",
                                  registry=course_registry)
    items = pack["sections"][SECTION_NOTIFICATIONS]
    assert items[0]["fallback_version"] == 2
    deliver_interaction_pack(conn, batch_key="b-p10b",
                             registry=course_registry)
    versions = {json.loads(a["decision"]).get("fallback_version")
                for a in _deliver_audits(conn, issue["issue_id"])
                if a["result"] == "notification"}
    assert versions == {1, 2}  # 两版通知均投递、审计均保留


def test_grace_fields_without_deadline(conn, course_registry):
    """PACK-011（前段）：无 deadline 不虚构宽限。"""
    _inject_unknown(conn, "tx-p11", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "b-p11", course_registry, target_period=TARGET)
    pack = build_interaction_pack(conn, batch_key="b-p11",
                                  registry=course_registry)
    item = pack["sections"][SECTION_NEW][0]
    assert item["deadline"] is None
    assert item["remaining_grace"] is None
    assert item["grace_status"] == "not_in_monthly_close"


def test_legacy_batch_recovers_as_of_from_creation_audit(
        conn, course_registry):
    """PACK-011：旧批次可从创建审计恢复完整 as_of_at 与宽限。"""
    _inject_unknown(conn, "tx-p12", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "b-p12", course_registry, target_period=TARGET)
    issue_id = conn.execute("SELECT issue_id FROM issue").fetchone()[0]
    conn.execute("UPDATE issue SET deadline='2027-01-10T00:00:00+08:00'"
                 " WHERE issue_id=?", (issue_id,))
    # 构造无 as_of_at 的旧批次（checkpoint 为早期形态），创建审计保留完整时间。
    conn.execute(
        "INSERT INTO batch (batch_key, trigger_type, current_stage,"
        " checkpoint, result, finished_at)"
        " VALUES ('legacy-1','weekly','completed','{}','completed',"
        " '2026-12-01T08:00:00+08:00')")
    audit(conn, action="batch", result="created", batch_id="legacy-1")
    created_at = "2026-12-20T08:00:00+08:00"
    conn.execute(
        "UPDATE audit_record SET timestamp=? WHERE batch_id='legacy-1'"
        " AND action='batch' AND result='created'", (created_at,))
    pack = build_interaction_pack(conn, batch_key="legacy-1",
                                  registry=course_registry)
    assert pack["as_of_at"] == created_at
    item = next(i for s in pack["sections"].values() for i in s
                if i["issue_id"] == issue_id)
    assert item["deadline"] == "2027-01-10T00:00:00+08:00"
    assert item["remaining_grace"] == 20
    assert item["grace_status"] == "in_grace"


def test_legacy_batch_without_any_creation_time_has_unknown_as_of(
        conn, course_registry):
    """PACK-011：检查点与创建审计均无时间时才显式 unknown。"""
    _inject_unknown(conn, "tx-p12-no-time", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "b-p12-no-time", course_registry, target_period=TARGET)
    issue_id = conn.execute("SELECT issue_id FROM issue").fetchone()[0]
    conn.execute("UPDATE issue SET deadline='2027-01-10T00:00:00+08:00'"
                 " WHERE issue_id=?", (issue_id,))
    conn.execute(
        "INSERT INTO batch (batch_key, trigger_type, current_stage,"
        " checkpoint, result, finished_at) VALUES"
        " ('legacy-no-time','weekly','completed',?, 'completed',NULL)",
        (json.dumps({"target_period": TARGET}),))
    pack = build_interaction_pack(conn, batch_key="legacy-no-time",
                                  registry=course_registry)
    assert pack["as_of_at"] is None
    item = next(i for s in pack["sections"].values() for i in s
                if i["issue_id"] == issue_id)
    assert item["remaining_grace"] is None
    assert item["grace_status"] == "unknown"


def test_exhausted_reopened_issue_final_disposition(conn, course_registry):
    """PACK-012：预算耗尽的重开问题不计数转 pending 并立即兜底。"""
    _inject_unknown(conn, "tx-p13", "2026-12-20T10:00:00+08:00")
    run_batch(conn, "b-p13a", course_registry, target_period=TARGET)
    issue_id = conn.execute("SELECT issue_id FROM issue").fetchone()[0]
    # 模拟预算耗尽后重开（deferred→open 形态）：open、version+1、attempt=3
    conn.execute(
        "UPDATE issue SET status='open', version=2, attempt_count=3"
        " WHERE issue_id=?", (issue_id,))

    result = run_batch(conn, "b-p13b", course_registry, target_period=TARGET)
    row = conn.execute(
        "SELECT attempt_count, status FROM issue WHERE issue_id=?",
        (issue_id,)).fetchone()
    assert row["attempt_count"] == 3  # 无第四次常规提问
    assert row["status"] == IssueStatus.DEFERRED.value
    delivered = result["issues_delivered"]
    assert delivered["final_disposition"] == [issue_id]
    audits = [a for a in _deliver_audits(conn, issue_id)
              if json.loads(a["decision"])["issue_version"] == 2]
    assert len(audits) == 1
    assert audits[0]["result"] == "final_disposition"
    assert json.loads(audits[0]["decision"])["counted"] is False
    # 分类兜底已生效：事项入账（provisional），后续批次形成通知
    event = conn.execute(
        "SELECT status, classification_status FROM economic_event").fetchone()
    assert event["status"] == "posted"
    assert event["classification_status"] == "provisional"
    run_batch(conn, "b-p13c", course_registry, target_period=TARGET)
    record = json.loads(conn.execute(
        "SELECT fallback_record FROM issue WHERE issue_id=?",
        (issue_id,)).fetchone()["fallback_record"])
    assert record["notification_batch_key"] == "b-p13c"


def test_target_period_replay_stability(conn, course_registry):
    """M4-A 附：target_period 创建时持久化，重放不用新值重算。"""
    _inject_unknown(conn, "tx-p14", "2026-11-20T10:00:00+08:00")
    run_batch(conn, "b-p14", course_registry, target_period="2026-11")
    run_batch(conn, "b-p14", course_registry, target_period="2026-12")
    checkpoint = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key='b-p14'"
    ).fetchone()["checkpoint"])
    assert checkpoint["target_period"] == "2026-11"
    assert conn.execute(
        "SELECT 1 FROM audit_record"
        " WHERE result='target_period_mismatch_ignored'"
        " AND batch_id='b-p14'").fetchone() is not None
    pack = build_interaction_pack(conn, batch_key="b-p14",
                                  registry=course_registry)
    assert pack["target_period"] == "2026-11"


def test_target_period_collect_until_fallback_and_replay(conn, course_registry):
    """R-M4-CORE-1：显式期间优先，否则取 collect_until 月份；重放稳定。"""
    run_batch(conn, "period-explicit", course_registry,
              collect_until="2026-11-15", target_period="2026-10")
    explicit = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key='period-explicit'"
    ).fetchone()["checkpoint"])
    assert explicit["target_period"] == "2026-10"

    run_batch(conn, "period-fallback", course_registry,
              collect_until="2026-11-15")
    fallback = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key='period-fallback'"
    ).fetchone()["checkpoint"])
    assert fallback["target_period"] == "2026-11"

    run_batch(conn, "period-fallback", course_registry,
              collect_until="2027-02-15", target_period="2027-01")
    replayed = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key='period-fallback'"
    ).fetchone()["checkpoint"])
    assert replayed["target_period"] == "2026-11"
    pack = build_interaction_pack(conn, batch_key="period-fallback",
                                  registry=course_registry)
    assert pack["target_period"] == "2026-11"
