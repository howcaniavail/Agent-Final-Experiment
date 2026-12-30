"""M5B 月结两阶段、例外封存、并发与崩溃恢复。

begin 只初始化一次冻结检查点；finalize 到期后先在独立幂等事务中处置
确定事项、退款和既有兜底，再在 BEGIN IMMEDIATE 中重读状态，原子写入
sealed_original 与周期终态。冻结集合之外的新到事项不延期、不二包。
"""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import json
import re
import sqlite3

from bookkeeper.domain.enums import EventStatus, IssueStatus, PeriodStatus
from bookkeeper.domain.timeutil import iso, parse
from bookkeeper.services.classify import classify_events
from bookkeeper.services.helpers import audit
from bookkeeper.services.interaction import (
    CLASSIFICATION_FALLBACK_TYPES,
    FACT_FALLBACK_TYPES,
    SOURCE_FALLBACK_TYPES,
    apply_fallbacks,
    build_interaction_pack,
)
from bookkeeper.services.posting import (
    PostingConflictError,
    post_ready_events,
    write_entry,
)
from bookkeeper.services.reconcile import process_observations
from bookkeeper.services.refunds import REFUND_ISSUE_TYPES, allocate_refund
from bookkeeper.services.reports import build_monthly_report, save_report_snapshot
from bookkeeper.services.rules import (
    Registry, effective_registry, with_imported_rules)
from bookkeeper.state.machines import transition

_PERIOD = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_ACTIVE_ISSUES = (
    IssueStatus.OPEN.value, IssueStatus.PENDING.value, IssueStatus.ANSWERED.value,
)
_TERMINAL_ISSUES = (
    IssueStatus.RESOLVED.value, IssueStatus.DEFERRED.value,
    IssueStatus.CANCELLED.value,
)
_TERMINAL_EVENTS = (
    EventStatus.POSTED.value, EventStatus.EXCLUDED.value,
    EventStatus.DEFERRED_UNPOSTED.value,
)
_KNOWN_ISSUE_TYPES = set(
    CLASSIFICATION_FALLBACK_TYPES + FACT_FALLBACK_TYPES + SOURCE_FALLBACK_TYPES
    + REFUND_ISSUE_TYPES
    + ("evidence_supplement", "parse_diff_posted_event")
)
_CHECKPOINT_KEYS = (
    "close_started_at", "deadline", "final_issue_ids",
    "fallback_due_issue_ids", "pack_hash",
)


def _validate_period(period: str) -> None:
    if not _PERIOD.fullmatch(period):
        raise ValueError(f"非法月度周期: {period}")


def _summary(row: sqlite3.Row) -> dict:
    try:
        value = json.loads(row["exception_summary"] or "{}")
    except json.JSONDecodeError as exc:
        raise PostingConflictError("周期例外摘要不可解析") from exc
    if not isinstance(value, dict):
        raise PostingConflictError("周期例外摘要不是对象")
    return value


def _checkpoint(row: sqlite3.Row) -> dict:
    summary = _summary(row)
    checkpoint = summary.get("close_checkpoint")
    if not isinstance(checkpoint, dict) or not all(
            key in checkpoint for key in _CHECKPOINT_KEYS):
        raise PostingConflictError("月结缺少完整冻结检查点")
    return checkpoint


def _active_issues(conn: sqlite3.Connection, period: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM issue WHERE origin_period=?"
        " AND status IN ('open','pending','answered') ORDER BY issue_id",
        (period,),
    ).fetchall()


def begin_monthly_close(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    period: str,
    as_of_at: str,
) -> dict:
    """open→closing；冻结最终互动与月结兜底 ID 集，重放完全只读。"""
    _validate_period(period)
    started = iso(parse(as_of_at))
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM period_ledger WHERE period=?", (period,),
        ).fetchone()
        if row is not None and row["status"] == PeriodStatus.CLOSING.value:
            summary = _summary(row)
            checkpoint = summary.get("close_checkpoint")
            if isinstance(checkpoint, dict) and all(
                    key in checkpoint for key in _CHECKPOINT_KEYS):
                conn.execute("COMMIT")
                return {
                    "period": period, "status": PeriodStatus.CLOSING.value,
                    "checkpoint": checkpoint, "replayed": True,
                }
        if row is not None and row["status"] in (
                PeriodStatus.SEALED.value,
                PeriodStatus.SEALED_WITH_EXCEPTIONS.value):
            checkpoint = _checkpoint(row)
            conn.execute("COMMIT")
            return {
                "period": period, "status": row["status"],
                "checkpoint": checkpoint, "replayed": True,
            }

        deadline = iso(parse(started) + timedelta(days=7))
        batch_key = f"monthly-close:{period}"
        batch = conn.execute(
            "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,),
        ).fetchone()
        if batch is None:
            conn.execute(
                "INSERT INTO batch (batch_key,trigger_type,current_stage,checkpoint,"
                " platform_status,result,finished_at) VALUES"
                " (?,'monthly_close','completed',?,NULL,'final_pack_generated',?)",
                (batch_key, json.dumps({
                    "target_period": period, "as_of_at": started,
                    "monthly_close": True,
                }, ensure_ascii=False), started),
            )
            audit(conn, action="batch", result="created", batch_id=batch_key)

        # 分类与互动包共用 begin 当时的规则；finalize 仅按此清单重建。
        registry = effective_registry(conn, registry)
        imported_manifest = deepcopy(registry._ruleset_manifest)
        issues = _active_issues(conn, period)
        final_ids = [issue["issue_id"] for issue in issues]
        fallback_ids = [
            issue["issue_id"] for issue in issues
            if issue["status"] in (IssueStatus.OPEN.value, IssueStatus.PENDING.value)
            and issue["issue_type"] not in REFUND_ISSUE_TYPES
        ]
        for issue in issues:
            conn.execute(
                "UPDATE issue SET deadline=? WHERE issue_id=?",
                (deadline, issue["issue_id"]),
            )
        pack = build_interaction_pack(conn, batch_key=batch_key, registry=registry)
        checkpoint = {
            "close_started_at": started,
            "deadline": deadline,
            "final_issue_ids": final_ids,
            "fallback_due_issue_ids": fallback_ids,
            "pack_hash": pack["pack_hash"],
            "batch_key": batch_key,
            "imported_ruleset_manifest": imported_manifest,
        }
        if row is None:
            transition("period", PeriodStatus.OPEN.value, PeriodStatus.CLOSING.value)
            conn.execute(
                "INSERT INTO period_ledger (period,status,coverage_status,sealed_at,"
                " report_versions,exception_summary) VALUES"
                " (?,'closing','unknown',NULL,'[]',?)",
                (period, json.dumps({"close_checkpoint": checkpoint},
                                    ensure_ascii=False)),
            )
        else:
            if row["status"] != PeriodStatus.OPEN.value:
                raise PostingConflictError("closing 周期已有不完整或冲突检查点")
            transition("period", PeriodStatus.OPEN.value, PeriodStatus.CLOSING.value)
            summary = _summary(row)
            summary["close_checkpoint"] = checkpoint
            conn.execute(
                "UPDATE period_ledger SET status='closing',exception_summary=?"
                " WHERE period=? AND status='open'",
                (json.dumps(summary, ensure_ascii=False), period),
            )
        audit(
            conn, action="monthly_close", result="closing", batch_id=batch_key,
            decision=json.dumps(checkpoint, ensure_ascii=False, sort_keys=True),
        )
        conn.execute("COMMIT")
        return {
            "period": period, "status": PeriodStatus.CLOSING.value,
            "checkpoint": checkpoint, "pack": pack, "replayed": False,
        }
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _fallback_record(issue: sqlite3.Row, action: str, extra: dict | None = None) -> str:
    record = {
        "reason": "monthly_grace_expired",
        "action": action,
        "original_issue": issue["issue_id"],
        "notification_notified_at": None,
        "notification_batch_key": None,
        "notification_pack_hash": None,
        **(extra or {}),
    }
    return json.dumps(record, ensure_ascii=False)


def _defer_issue_in_tx(conn: sqlite3.Connection, issue: sqlite3.Row, record: str) -> None:
    status = issue["status"]
    if status == IssueStatus.OPEN.value:
        transition("issue", status, IssueStatus.PENDING.value)
        conn.execute(
            "UPDATE issue SET status='pending' WHERE issue_id=?",
            (issue["issue_id"],),
        )
        status = IssueStatus.PENDING.value
    transition("issue", status, IssueStatus.DEFERRED.value,
               context={"fallback_write_success": True})
    conn.execute(
        "UPDATE issue SET status='deferred',fallback_record=? WHERE issue_id=?",
        (record, issue["issue_id"]),
    )


def _dispose_refund_issues(
    conn: sqlite3.Connection, registry: Registry, *, period: str,
) -> None:
    rows = conn.execute(
        "SELECT * FROM issue WHERE origin_period=? AND issue_type IN"
        " ('refund_unlinked','refund_excess') AND status IN"
        " ('open','pending','answered') ORDER BY issue_id", (period,),
    ).fetchall()
    for issue in rows:
        event_id = issue["scope"].split(":", 1)[1]
        event = conn.execute(
            "SELECT * FROM economic_event WHERE event_id=?", (event_id,),
        ).fetchone()
        if event is None:
            raise PostingConflictError("退款问题指向不存在事项")
        unlinked = issue["issue_type"] == "refund_unlinked"
        if unlinked and event["status"] != EventStatus.DEFERRED_UNPOSTED.value:
            if event["status"] != EventStatus.BLOCKED.value:
                raise PostingConflictError("未关联退款不在可延期状态")
            transition("economic_event", EventStatus.BLOCKED.value,
                       EventStatus.DEFERRED_UNPOSTED.value)
        action = ("monthly_refund_unlinked_retained" if unlinked
                  else "monthly_refund_excess_retained")
        conn.execute("BEGIN")
        try:
            if unlinked and event["status"] != EventStatus.DEFERRED_UNPOSTED.value:
                conn.execute(
                    "UPDATE economic_event SET status='deferred_unposted'"
                    " WHERE event_id=?", (event_id,),
                )
            _defer_issue_in_tx(conn, issue, _fallback_record(issue, action))
            audit(
                conn, action="monthly_refund_fallback", result="deferred",
                issue_id=issue["issue_id"], event_id=event_id,
                rule_version=registry.version,
                decision=json.dumps({"action": action}, ensure_ascii=False),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def _dispose_late_events(
    conn: sqlite3.Connection, registry: Registry, *, period: str,
    frozen_issue_ids: list[str],
) -> None:
    """冻结后新到的非退款未决事项进入明确例外，不加入原集合。"""
    frozen = set(frozen_issue_ids)
    events = conn.execute(
        "SELECT * FROM economic_event WHERE origin_period=?"
        " AND event_type!='refund' AND status NOT IN"
        " ('posted','excluded','deferred_unposted') ORDER BY event_id",
        (period,),
    ).fetchall()
    for event in events:
        issues = conn.execute(
            "SELECT * FROM issue WHERE scope=? AND status IN"
            " ('open','pending','answered') ORDER BY issue_id",
            (f"event:{event['event_id']}",),
        ).fetchall()
        late = [issue for issue in issues if issue["issue_id"] not in frozen]
        if not late:
            continue
        if any(issue["issue_type"] not in _KNOWN_ISSUE_TYPES for issue in late):
            continue  # 最终校验明确拒绝未知类型，不借月结兜底掩盖规格错误
        if event["status"] != EventStatus.BLOCKED.value:
            raise PostingConflictError(
                f"迟到事项未进入可延期状态: {event['event_id']} {event['status']}")
        transition("economic_event", EventStatus.BLOCKED.value,
                   EventStatus.DEFERRED_UNPOSTED.value)
        conn.execute("BEGIN")
        try:
            conn.execute(
                "UPDATE economic_event SET status='deferred_unposted'"
                " WHERE event_id=?", (event["event_id"],),
            )
            for issue in late:
                _defer_issue_in_tx(
                    conn, issue,
                    _fallback_record(issue, "monthly_late_event_deferred"),
                )
            audit(
                conn, action="monthly_late_event", result="deferred_unposted",
                event_id=event["event_id"], rule_version=registry.version,
                decision=json.dumps({"issue_ids": [i["issue_id"] for i in late]},
                                    ensure_ascii=False),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def _process_due(
    conn: sqlite3.Connection, registry: Registry, *, period: str,
    checkpoint: dict,
) -> dict:
    """最终事务外的幂等处置；各项提交后崩溃不会重复入账。"""
    process_observations(conn)
    classify_events(conn, registry)
    posted = post_ready_events(conn, registry)
    if posted.get("l4"):
        raise PostingConflictError("月结确定事项入账失败")

    refund_ids = conn.execute(
        "SELECT DISTINCT r.event_id FROM economic_event r"
        " LEFT JOIN refund_allocation a ON a.refund_event_id=r.event_id"
        " LEFT JOIN economic_event o ON o.event_id=a.original_event_id"
        " WHERE r.event_type='refund' AND (r.origin_period=? OR o.origin_period=?)"
        " ORDER BY r.event_id", (period, period),
    ).fetchall()
    for row in refund_ids:
        allocate_refund(conn, registry, row["event_id"])

    fallback = apply_fallbacks(
        conn, registry, write_entry,
        due_issue_ids=list(checkpoint["fallback_due_issue_ids"]),
        reason="monthly_grace_expired",
    )
    if fallback.get("l4"):
        raise PostingConflictError("月结兜底写入失败")
    _dispose_refund_issues(conn, registry, period=period)
    _dispose_late_events(
        conn, registry, period=period,
        frozen_issue_ids=checkpoint["fallback_due_issue_ids"],
    )
    return {"posting": posted, "fallback": fallback}


def _nonnegative_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _validate_refunds(conn: sqlite3.Connection, *, period: str) -> None:
    rows = conn.execute(
        "SELECT a.*,r.amount_minor AS refund_amount,r.origin_period AS refund_period,"
        " o.amount_minor AS original_amount,o.origin_period AS original_period"
        " FROM refund_allocation a"
        " JOIN economic_event r ON r.event_id=a.refund_event_id"
        " LEFT JOIN economic_event o ON o.event_id=a.original_event_id"
        " WHERE r.origin_period=? OR o.origin_period=? ORDER BY a.allocation_id",
        (period, period),
    ).fetchall()
    for row in rows:
        try:
            note = json.loads(row["note"] or "{}")
        except json.JSONDecodeError as exc:
            raise PostingConflictError("退款分配意图不可解析") from exc
        allocated = row["allocated_amount_minor"]
        excess = note.get("excess_amount_minor", 0)
        unallocated = note.get("unallocated_amount_minor", 0) or 0
        if not all(_nonnegative_int(value)
                   for value in (allocated, excess, unallocated)):
            raise PostingConflictError("退款分配含非法金额")
        amount = row["refund_amount"]
        if amount is not None and amount > 0:
            if allocated + excess + unallocated != amount:
                raise PostingConflictError("退款事实金额与分配／超额不守恒")
        if row["original_event_id"] is None:
            if allocated != 0 or row["ledger_entry_id"] is not None:
                raise PostingConflictError("未关联退款不得产生有效分配或分录")
            continue
        if unallocated != 0:
            raise PostingConflictError("已关联退款仍包含未分配金额")
        if allocated > 0:
            entry = conn.execute(
                "SELECT * FROM ledger_entry WHERE entry_id=?",
                (row["ledger_entry_id"],),
            ).fetchone()
            expected_type = ("cross_period_adjustment"
                             if row["adjustment_type"] == "cross_period_adjustment"
                             else "refund_offset")
            if (entry is None or entry["amount_minor"] != allocated
                    or entry["entry_type"] != expected_type
                    or entry["accounting_period"] != row["refund_period"]):
                raise PostingConflictError("有效退款分配缺少唯一分录勾稽")
        elif row["ledger_entry_id"] is not None:
            raise PostingConflictError("零退款分配不得勾稽分录")
    # 本期只用于确定原事项范围；上限必须汇总这些原事项在全库的分配，
    # 否则封存实际退款月时会漏掉原消费期和其他退款期的有效分配。
    original_ids = sorted({
        row["original_event_id"] for row in rows if row["original_event_id"] is not None
    })
    if not original_ids:
        return
    placeholders = ",".join("?" for _ in original_ids)
    allocations = conn.execute(
        "SELECT a.original_event_id,a.allocated_amount_minor,a.ledger_entry_id,"
        " o.amount_minor AS original_amount,o.currency AS original_currency,"
        " r.currency AS refund_currency,le.currency AS entry_currency"
        " FROM refund_allocation a JOIN economic_event o"
        " ON o.event_id=a.original_event_id JOIN economic_event r"
        " ON r.event_id=a.refund_event_id LEFT JOIN ledger_entry le"
        " ON le.entry_id=a.ledger_entry_id"
        f" WHERE a.original_event_id IN ({placeholders})"
        " ORDER BY a.original_event_id,a.allocation_id", original_ids,
    ).fetchall()
    totals: dict[str, int] = {}
    originals: dict[str, sqlite3.Row] = {}
    for row in allocations:
        original_id = row["original_event_id"]
        originals[original_id] = row
        allocated = row["allocated_amount_minor"]
        if not _nonnegative_int(allocated):
            raise PostingConflictError("全库退款累计含非法分配金额")
        if (row["original_amount"] is None or not row["original_currency"]
                or row["refund_currency"] != row["original_currency"]):
            raise PostingConflictError("退款与原实付金额或币种不一致")
        if allocated > 0 and (
                row["ledger_entry_id"] is None
                or row["entry_currency"] != row["original_currency"]):
            raise PostingConflictError("有效退款分录缺失或币种不一致")
        totals[original_id] = totals.get(original_id, 0) + allocated
    for original_id, allocated in totals.items():
        if allocated > originals[original_id]["original_amount"]:
            raise PostingConflictError("历史累计有效退款超过原实付")


def _has_audit_intent(
    conn: sqlite3.Connection, *, event_id: str, action: str,
    result: str | None = None, decision_key: str | None = None,
    decision_value: str | None = None,
) -> bool:
    sql = "SELECT decision FROM audit_record WHERE event_id=? AND action=?"
    params: list = [event_id, action]
    if result is not None:
        sql += " AND result=?"
        params.append(result)
    rows = conn.execute(sql + " ORDER BY timestamp,audit_id", params).fetchall()
    for row in rows:
        try:
            decision = json.loads(row["decision"] or "{}")
        except json.JSONDecodeError:
            continue
        if not isinstance(decision, dict):
            continue
        if decision_key is None or decision.get(decision_key) == decision_value:
            return True
    return False


def _validate_posted_consumption(conn: sqlite3.Connection, *, period: str) -> None:
    events = conn.execute(
        "SELECT * FROM economic_event WHERE origin_period=?"
        " AND event_type='consumption' AND status='posted' ORDER BY event_id",
        (period,),
    ).fetchall()
    for event in events:
        event_id = event["event_id"]
        originals = conn.execute(
            "SELECT * FROM ledger_entry WHERE event_id=? AND entry_type='expense'"
            " AND adjustment_version=0", (event_id,),
        ).fetchall()
        if len(originals) != 1:
            raise PostingConflictError(f"posted consumption 必须恰有 expense v0: {event_id}")
        original = originals[0]
        if any((
            original["amount_minor"] != event["amount_minor"],
            original["currency"] != event["currency"],
            original["origin_period"] != event["origin_period"],
        )):
            raise PostingConflictError("事项与原 expense v0 金额、币种或原周期不一致")
        reclasses = conn.execute(
            "SELECT * FROM ledger_entry WHERE event_id=?"
            " AND entry_type='reclass_adjustment'"
            " ORDER BY adjustment_version,entry_id", (event_id,),
        ).fetchall()
        report_category = (reclasses[-1]["category_id"] if reclasses
                           else original["category_id"])
        if report_category != event["category_id"]:
            raise PostingConflictError("最新重分类报告类目与 posted 事项不一致")
        if not _has_audit_intent(conn, event_id=event_id, action="create_event"):
            raise PostingConflictError(f"posted consumption 缺少事项创建审计: {event_id}")
        if not _has_audit_intent(
                conn, event_id=event_id, action="post", result="created",
                decision_key="posting_key", decision_value=original["posting_key"]):
            raise PostingConflictError(f"posted consumption 缺少入账审计: {event_id}")
        for adjustment in reclasses:
            if not _has_audit_intent(
                    conn, event_id=event_id, action="reclass_adjustment",
                    result="created", decision_key="entry_id",
                    decision_value=adjustment["entry_id"]):
                raise PostingConflictError("重分类分录缺少可读调整审计")
        cross_entries = conn.execute(
            "SELECT entry_id FROM ledger_entry WHERE event_id=?"
            " AND entry_type='cross_period_adjustment' ORDER BY entry_id",
            (event_id,),
        ).fetchall()
        for adjustment in cross_entries:
            if not _has_audit_intent(
                    conn, event_id=event_id, action="adjustment", result="created",
                    decision_key="entry_id", decision_value=adjustment["entry_id"]):
                raise PostingConflictError("跨期调整分录缺少可读调整审计")
        if event["classification_status"] == "provisional" and not _has_audit_intent(
                conn, event_id=event_id, action="fallback", result="deferred",
                decision_key="action", decision_value="classification_fallback"):
            raise PostingConflictError("provisional posted 缺少分类兜底审计")


def _validate_close(conn: sqlite3.Connection, *, period: str) -> None:
    issues = conn.execute(
        "SELECT * FROM issue WHERE origin_period=? ORDER BY issue_id", (period,),
    ).fetchall()
    unknown = [row for row in issues if row["issue_type"] not in _KNOWN_ISSUE_TYPES]
    if unknown:
        raise ValueError(f"未知问题类型: {unknown[0]['issue_type']}")
    active = [row for row in issues if row["status"] in _ACTIVE_ISSUES]
    if active:
        raise PostingConflictError(f"月结仍有活跃问题: {active[0]['issue_id']}")
    if any(row["status"] not in _TERMINAL_ISSUES for row in issues):
        raise PostingConflictError("月结问题未全部进入终态")
    events = conn.execute(
        "SELECT * FROM economic_event WHERE origin_period=? ORDER BY event_id",
        (period,),
    ).fetchall()
    undisposed = [row for row in events if row["status"] not in _TERMINAL_EVENTS]
    if undisposed:
        raise PostingConflictError(
            f"月结仍有未处置事项: {undisposed[0]['event_id']}")
    missing_evidence = conn.execute(
        "SELECT DISTINCT e.event_id FROM economic_event e"
        " LEFT JOIN event_observation eo ON eo.event_id=e.event_id"
        " LEFT JOIN observation o ON o.observation_id=eo.observation_id"
        " LEFT JOIN evidence ev ON ev.evidence_id=o.evidence_ref"
        " WHERE e.origin_period=? AND ev.evidence_id IS NULL LIMIT 1",
        (period,),
    ).fetchone()
    if missing_evidence is not None:
        raise PostingConflictError("月结事项证据不可访问")
    _validate_posted_consumption(conn, period=period)
    _validate_refunds(conn, period=period)


def _exception_summary(
    conn: sqlite3.Connection, report: dict, checkpoint: dict, *, closed_at: str,
) -> tuple[str, dict]:
    refund_exceptions = conn.execute(
        "SELECT issue_id FROM issue WHERE origin_period=?"
        " AND issue_type IN ('refund_unlinked','refund_excess')"
        " AND status='deferred' ORDER BY issue_id", (report["period"],),
    ).fetchall()
    summary = {
        "deferred_unposted_event_ids": report["exceptions"]["deferred_unposted_event_ids"],
        "unknown_amount_event_ids": report["exceptions"]["unknown_amount_event_ids"],
        "unquantified_event_ids": report["exceptions"]["unknown_amount_event_ids"],
        "refund_exception_issue_ids": [row["issue_id"] for row in refund_exceptions],
        "open_coverage_gap_ids": report["coverage"]["open_gap_ids"],
        "close_checkpoint": {**checkpoint, "closed_at": closed_at},
    }
    exceptional = any(summary[key] for key in (
        "deferred_unposted_event_ids", "unknown_amount_event_ids",
        "refund_exception_issue_ids", "open_coverage_gap_ids",
    ))
    return (PeriodStatus.SEALED_WITH_EXCEPTIONS.value if exceptional
            else PeriodStatus.SEALED.value), summary


def _stored_terminal_result(conn: sqlite3.Connection, registry: Registry,
                            row: sqlite3.Row, *, replayed: bool) -> dict:
    report = build_monthly_report(
        conn, registry, period=row["period"], version="sealed_original")
    return {
        "period": row["period"], "status": row["status"],
        "report": report, "snapshot": report,
        "exception_summary": _summary(row), "replayed": replayed,
    }


def finalize_monthly_close(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    period: str,
    as_of_at: str,
) -> dict:
    """七天前只读预览；到期原子封存，终态重放复用同一快照。"""
    _validate_period(period)
    as_of = iso(parse(as_of_at))
    row = conn.execute(
        "SELECT * FROM period_ledger WHERE period=?", (period,),
    ).fetchone()
    if row is None:
        raise ValueError(f"月结尚未 begin: {period}")
    if row["status"] in (PeriodStatus.SEALED.value,
                         PeriodStatus.SEALED_WITH_EXCEPTIONS.value):
        # 旧终态没有 manifest 时只能按基础规则重放，不得吸收新激活规则。
        manifest = _checkpoint(row).get("imported_ruleset_manifest")
        registry = (with_imported_rules(conn, registry, manifest=manifest)
                    if manifest is not None
                    else with_imported_rules(conn, registry, max_seq=0))
        return _stored_terminal_result(conn, registry, row, replayed=True)
    if row["status"] != PeriodStatus.CLOSING.value:
        raise ValueError(f"周期不在 closing: {row['status']}")
    checkpoint = _checkpoint(row)
    manifest = checkpoint.get("imported_ruleset_manifest")
    registry = (with_imported_rules(conn, registry, manifest=manifest)
                if manifest is not None
                else with_imported_rules(conn, registry, max_seq=0))
    if parse(as_of) < parse(checkpoint["deadline"]):
        return {
            "period": period, "status": PeriodStatus.CLOSING.value,
            "checkpoint": checkpoint,
            "preview": build_monthly_report(
                conn, registry, period=period, version="preview"),
            "replayed": False,
        }

    disposition = _process_due(conn, registry, period=period, checkpoint=checkpoint)
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 锁内重读：另一连接可能已完成处置并封存，终态不得回 closing。
        row = conn.execute(
            "SELECT * FROM period_ledger WHERE period=?", (period,),
        ).fetchone()
        if row["status"] in (PeriodStatus.SEALED.value,
                             PeriodStatus.SEALED_WITH_EXCEPTIONS.value):
            result = _stored_terminal_result(conn, registry, row, replayed=True)
            conn.execute("COMMIT")
            return result
        if row["status"] != PeriodStatus.CLOSING.value:
            raise PostingConflictError("月结最终提交前状态发生变化")
        checkpoint = _checkpoint(row)
        _validate_close(conn, period=period)
        payload = build_monthly_report(conn, registry, period=period, version="preview")
        payload["version"] = "sealed_original"
        status, exceptions = _exception_summary(
            conn, payload, checkpoint, closed_at=as_of)
        snapshot = save_report_snapshot(
            conn, registry, period=period, report_kind="monthly",
            version="sealed_original", payload=payload,
            revision=1, manage_transaction=False,
        )
        transition("period", PeriodStatus.CLOSING.value, status)
        updated = conn.execute(
            "UPDATE period_ledger SET status=?,coverage_status=?,sealed_at=?,"
            " report_versions=?,exception_summary=? WHERE period=?"
            " AND status='closing'",
            (status, payload["coverage"]["status"], as_of,
             json.dumps([{
                 "version": "sealed_original", "revision": snapshot["revision"],
                 "snapshot_id": snapshot["snapshot_id"],
             }], ensure_ascii=False),
             json.dumps(exceptions, ensure_ascii=False), period),
        )
        if updated.rowcount != 1:
            raise PostingConflictError("月结状态原子推进失败")
        audit(
            conn, action="monthly_close", result=status,
            batch_id=checkpoint.get("batch_key"),
            decision=json.dumps({
                "snapshot_id": snapshot["snapshot_id"],
                "closed_at": as_of,
            }, ensure_ascii=False),
        )
        report = build_monthly_report(
            conn, registry, period=period, version="sealed_original")
        conn.execute("COMMIT")
        return {
            "period": period, "status": status, "report": report,
            "snapshot": report, "exception_summary": exceptions,
            "disposition": disposition, "replayed": False,
        }
    except Exception:
        conn.execute("ROLLBACK")
        raise
