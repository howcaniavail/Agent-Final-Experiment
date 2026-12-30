"""M5C 年度最终清算、逐项恢复与年度封存。

普通 posting gate 保持不变：年结首次 confirmed／estimated 分录由本模块的
专用资格判定写入 annual_settlement_adjustment v0。每个冻结项与检查点在
独立事务提交；最终周期状态和 sealed_original 在另一事务原子提交。
"""
from __future__ import annotations

import json
import re
import sqlite3

from bookkeeper.domain.enums import EventStatus, IssueStatus, PeriodStatus
from bookkeeper.domain.timeutil import iso, parse
from bookkeeper.services.helpers import audit, new_id
from bookkeeper.services.interaction import NON_EXPENSE_KINDS, build_interaction_pack
from bookkeeper.services.posting import PostingConflictError
from bookkeeper.services.refunds import REFUND_ISSUE_TYPES, allocate_refund
from bookkeeper.services.reports import build_annual_report, save_report_snapshot
from bookkeeper.services.rules import Registry
from bookkeeper.state.machines import transition

_YEAR = re.compile(r"^\d{4}$")
_ACTIVE_ISSUES = (
    IssueStatus.OPEN.value, IssueStatus.PENDING.value, IssueStatus.ANSWERED.value,
)
_RELIABLE_BASES = {
    "platform_detail", "exported_bill", "payment_screenshot",
    "stored_value_item_deduction", "user_specified",
}
_EXCLUDED_ORDER_STATUSES = {
    "cancelled", "canceled", "unpaid", "pay_failed", "payment_failed", "failed",
}
_CHECKPOINT_KEYS = (
    "close_started_at", "consumption_event_ids", "refund_issue_ids",
    "coverage_gap_ids", "pack_hash", "batch_key", "dispositions",
)


def _validate_year(year: str) -> None:
    if not _YEAR.fullmatch(year):
        raise ValueError(f"非法年度: {year}")


def _summary(row: sqlite3.Row) -> dict:
    try:
        value = json.loads(row["exception_summary"] or "{}")
    except json.JSONDecodeError as exc:
        raise PostingConflictError("年度例外摘要不可解析") from exc
    if not isinstance(value, dict):
        raise PostingConflictError("年度例外摘要不是对象")
    return value


def _checkpoint(row: sqlite3.Row) -> dict:
    checkpoint = _summary(row).get("annual_checkpoint")
    if not isinstance(checkpoint, dict) or not all(
            key in checkpoint for key in _CHECKPOINT_KEYS):
        raise PostingConflictError("年结缺少完整冻结检查点")
    return checkpoint


def _store_checkpoint(conn: sqlite3.Connection, year: str, checkpoint: dict) -> None:
    row = conn.execute(
        "SELECT exception_summary FROM period_ledger WHERE period=?", (year,)
    ).fetchone()
    summary = _summary(row)
    summary["annual_checkpoint"] = checkpoint
    conn.execute(
        "UPDATE period_ledger SET exception_summary=? WHERE period=?",
        (json.dumps(summary, ensure_ascii=False), year),
    )


def _december_prerequisite(conn: sqlite3.Connection, year: str) -> None:
    row = conn.execute(
        "SELECT status FROM period_ledger WHERE period=?", (f"{year}-12",)
    ).fetchone()
    if row is None or row["status"] not in (
            PeriodStatus.SEALED.value, PeriodStatus.SEALED_WITH_EXCEPTIONS.value):
        raise ValueError(f"年结前置条件不满足：{year}-12 月尚未 sealed／sealed_with_exceptions")


def _frozen_consumption_ids(conn: sqlite3.Connection, year: str) -> list[str]:
    rows = conn.execute(
        "SELECT event_id FROM economic_event WHERE event_type='consumption'"
        " AND origin_period LIKE ? AND status NOT IN ('posted','excluded')"
        " ORDER BY event_id", (f"{year}-%",),
    ).fetchall()
    return [row["event_id"] for row in rows]


def _frozen_refund_issue_ids(conn: sqlite3.Connection, year: str) -> list[str]:
    rows = conn.execute(
        "SELECT issue_id FROM issue WHERE origin_period LIKE ?"
        " AND issue_type IN ('refund_unlinked','refund_excess')"
        " AND status IN ('open','pending','answered','deferred')"
        " ORDER BY issue_id", (f"{year}-%",),
    ).fetchall()
    return [row["issue_id"] for row in rows]


def _frozen_gap_ids(conn: sqlite3.Connection, year: str) -> list[str]:
    rows = conn.execute(
        "SELECT gap_id FROM coverage_gap WHERE status IN ('open','refilling')"
        " AND range_start<? AND range_end>=? ORDER BY gap_id",
        (f"{int(year) + 1}-01-01", f"{year}-01-01"),
    ).fetchall()
    return [row["gap_id"] for row in rows]


def _merge_current_universe(
        conn: sqlite3.Connection, year: str, checkpoint: dict) -> dict:
    """把 begin 后新到事项并入同一检查点，不撤销原冻结身份。"""
    current = {
        "consumption_event_ids": _frozen_consumption_ids(conn, year),
        "refund_issue_ids": _frozen_refund_issue_ids(conn, year),
        "coverage_gap_ids": _frozen_gap_ids(conn, year),
    }
    for key, ids in current.items():
        checkpoint[key] = sorted(set(checkpoint[key]) | set(ids))
    return checkpoint


def _refresh_checkpoint(
        conn: sqlite3.Connection, year: str) -> tuple[sqlite3.Row, dict]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM period_ledger WHERE period=?", (year,)
        ).fetchone()
        if row["status"] != PeriodStatus.CLOSING.value:
            raise PostingConflictError("年结重扫前状态已离开 closing")
        checkpoint = _merge_current_universe(conn, year, _checkpoint(row))
        _store_checkpoint(conn, year, checkpoint)
        conn.execute("COMMIT")
        return row, checkpoint
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _active_issue_ids(conn: sqlite3.Connection, year: str) -> list[str]:
    rows = conn.execute(
        "SELECT issue_id FROM issue WHERE origin_period LIKE ?"
        " AND status IN ('open','pending','answered') ORDER BY issue_id",
        (f"{year}-%",),
    ).fetchall()
    return [row["issue_id"] for row in rows]


def begin_annual_close(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    year: str,
    as_of_at: str,
) -> dict:
    """前置 12 月封存；全年只冻结一个最终处置包，重放完全只读。"""
    _validate_year(year)
    started = iso(parse(as_of_at))
    conn.execute("BEGIN IMMEDIATE")
    try:
        _december_prerequisite(conn, year)
        row = conn.execute(
            "SELECT * FROM period_ledger WHERE period=?", (year,)
        ).fetchone()
        if row is not None and row["status"] == PeriodStatus.CLOSING.value:
            checkpoint = _checkpoint(row)
            conn.execute("COMMIT")
            return {
                "year": year, "status": PeriodStatus.CLOSING.value,
                "checkpoint": checkpoint, "replayed": True,
            }
        if row is not None and row["status"] in (
                PeriodStatus.SEALED.value, PeriodStatus.SEALED_WITH_EXCEPTIONS.value):
            checkpoint = _checkpoint(row)
            conn.execute("COMMIT")
            return {
                "year": year, "status": row["status"],
                "checkpoint": checkpoint, "replayed": True,
            }

        batch_key = f"annual-close:{year}"
        if conn.execute("SELECT 1 FROM batch WHERE batch_key=?", (batch_key,)).fetchone():
            raise PostingConflictError("年度最终处置包已存在但年度检查点缺失")
        conn.execute(
            "INSERT INTO batch (batch_key,trigger_type,current_stage,checkpoint,"
            " platform_status,result,finished_at) VALUES"
            " (?,'annual_close','completed',?,NULL,'final_pack_generated',?)",
            (batch_key, json.dumps({
                "target_period": f"{year}-12", "as_of_at": started,
                "annual_close": True,
            }, ensure_ascii=False), started),
        )
        pack = build_interaction_pack(conn, batch_key=batch_key, registry=registry)
        checkpoint = {
            "close_started_at": started,
            "consumption_event_ids": _frozen_consumption_ids(conn, year),
            "refund_issue_ids": _frozen_refund_issue_ids(conn, year),
            "coverage_gap_ids": _frozen_gap_ids(conn, year),
            "pack_hash": pack["pack_hash"],
            "batch_key": batch_key,
            "dispositions": {},
        }
        if row is None:
            transition("period", PeriodStatus.OPEN.value, PeriodStatus.CLOSING.value)
            conn.execute(
                "INSERT INTO period_ledger (period,status,coverage_status,sealed_at,"
                " report_versions,exception_summary) VALUES"
                " (?,'closing','unknown',NULL,'[]',?)",
                (year, json.dumps({"annual_checkpoint": checkpoint}, ensure_ascii=False)),
            )
        else:
            if row["status"] != PeriodStatus.OPEN.value:
                raise PostingConflictError("年度周期已有不完整或冲突检查点")
            transition("period", PeriodStatus.OPEN.value, PeriodStatus.CLOSING.value)
            summary = _summary(row)
            summary["annual_checkpoint"] = checkpoint
            conn.execute(
                "UPDATE period_ledger SET status='closing',exception_summary=?"
                " WHERE period=? AND status='open'",
                (json.dumps(summary, ensure_ascii=False), year),
            )
        audit(
            conn, action="annual_close", result="closing", batch_id=batch_key,
            decision=json.dumps({
                "consumption_event_ids": checkpoint["consumption_event_ids"],
                "refund_issue_ids": checkpoint["refund_issue_ids"],
                "coverage_gap_ids": checkpoint["coverage_gap_ids"],
                "pack_hash": checkpoint["pack_hash"],
            }, ensure_ascii=False, sort_keys=True),
        )
        conn.execute("COMMIT")
        return {
            "year": year, "status": PeriodStatus.CLOSING.value,
            "checkpoint": checkpoint, "pack": pack, "replayed": False,
        }
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _normalized(conn: sqlite3.Connection, event_id: str) -> dict:
    rows = conn.execute(
        "SELECT o.normalized_fields FROM observation o JOIN event_observation eo"
        " ON o.observation_id=eo.observation_id WHERE eo.event_id=?"
        " ORDER BY o.observation_id", (event_id,),
    ).fetchall()
    result = {}
    for row in rows:
        try:
            fields = json.loads(row["normalized_fields"] or "{}")
        except json.JSONDecodeError as exc:
            raise PostingConflictError("年结事项观察字段不可解析") from exc
        result.update(fields)
    return result


def _fully_refunded(conn: sqlite3.Connection, event: sqlite3.Row) -> bool:
    amount = event["amount_minor"]
    if amount is None or amount <= 0:
        return False
    refunded = conn.execute(
        "SELECT COALESCE(SUM(allocated_amount_minor),0) AS amount"
        " FROM refund_allocation WHERE original_event_id=?", (event["event_id"],),
    ).fetchone()["amount"]
    return refunded >= amount


def _consumption_decision(conn: sqlite3.Connection, event: sqlite3.Row) -> tuple[str, str]:
    """五步顺序判定；refund 由独立路径处理，绝不进入本矩阵。"""
    if event["event_type"] != "consumption":
        raise ValueError("消费五步矩阵只允许 consumption")
    normalized = _normalized(conn, event["event_id"])
    kind = event["consumption_kind"]
    excluded = (
        kind in NON_EXPENSE_KINDS
        or normalized.get("order_status") in _EXCLUDED_ORDER_STATUSES
        or normalized.get("payment_status") in _EXCLUDED_ORDER_STATUSES
        or normalized.get("paid_by_other") is True
        or normalized.get("confirmed_duplicate") is True
        or normalized.get("true_duplicate") is True
        or event["duplicate_status"] == "confirmed_duplicate"
        or _fully_refunded(conn, event)
    )
    if excluded:
        return "excluded", "明确取消／未支付／失败／他人／重复／全退款"

    amount = event["amount_minor"]
    reliable_identity = bool(
        event["personal_consumption_confirmed"]
        and event["duplicate_status"] == "confirmed_not_duplicate"
        and event["match_status"] != "ambiguous_blocked"
        and kind in ("ordinary_consumption", "fee")
    )
    if (amount is not None and event["paid_amount_confirmed"]
            and event["recognition_basis"] in _RELIABLE_BASES and reliable_identity):
        return "confirmed", "可靠支付明细／合格截图／储值实扣及身份方向关系完整"

    estimation_forbidden = any((
        normalized.get("other_payment_channel_unknown") is True,
        normalized.get("stored_value_order") is True,
        normalized.get("order_status") in _EXCLUDED_ORDER_STATUSES,
        normalized.get("payment_status") in _EXCLUDED_ORDER_STATUSES,
        normalized.get("paid_by_other") is True,
    ))
    if (amount is not None and amount > 0
            and event["recognition_basis"] == "order_display"
            and reliable_identity and not estimation_forbidden):
        return "estimated", "仅有参考意义普通订单金额且无暂估禁止条件"

    if amount is None:
        return "unquantified", "金额证据不足，保持 null＋unknown"
    return "unquantified", "支付事实金额保留，但本人增量或重复／关联净关系不可量化"


def _event_issue_ids(conn: sqlite3.Connection, event_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT issue_id FROM issue WHERE scope=? ORDER BY issue_id",
        (f"event:{event_id}",),
    ).fetchall()
    return [row["issue_id"] for row in rows]


def _resolve_event_issues(
    conn: sqlite3.Connection, event_id: str, disposition: str,
) -> list[str]:
    rows = conn.execute(
        "SELECT * FROM issue WHERE scope=? ORDER BY issue_id", (f"event:{event_id}",),
    ).fetchall()
    for issue in rows:
        if issue["status"] not in _ACTIVE_ISSUES:
            continue
        status = issue["status"]
        if status == IssueStatus.OPEN.value:
            transition("issue", status, IssueStatus.PENDING.value)
            status = IssueStatus.PENDING.value
        if status == IssueStatus.PENDING.value:
            transition("issue", status, IssueStatus.ANSWERED.value)
            status = IssueStatus.ANSWERED.value
        transition("issue", status, IssueStatus.RESOLVED.value,
                   context={"validated_and_recomputed": True})
        resolution = json.loads(issue["resolution"] or "{}")
        resolution.update({"annual_disposition": disposition, "validated": True})
        conn.execute(
            "UPDATE issue SET status='resolved',resolution=? WHERE issue_id=?",
            (json.dumps(resolution, ensure_ascii=False), issue["issue_id"]),
        )
        audit(conn, action="annual_issue", result="resolved",
              issue_id=issue["issue_id"], event_id=event_id,
              decision=json.dumps({"disposition": disposition}, ensure_ascii=False))
    return [row["issue_id"] for row in rows]


def _defer_issue_in_tx(conn: sqlite3.Connection, issue: sqlite3.Row,
                       action: str, detail: dict) -> None:
    if issue["status"] in (IssueStatus.DEFERRED.value,
                           IssueStatus.RESOLVED.value,
                           IssueStatus.CANCELLED.value):
        return
    status = issue["status"]
    if status == IssueStatus.OPEN.value:
        transition("issue", status, IssueStatus.PENDING.value)
        status = IssueStatus.PENDING.value
    transition("issue", status, IssueStatus.DEFERRED.value,
               context={"fallback_write_success": True})
    record = {
        "reason": "annual_settlement", "action": action,
        "original_issue": issue["issue_id"], "detail": detail,
        "notification_notified_at": None,
        "notification_batch_key": None,
        "notification_pack_hash": None,
    }
    conn.execute(
        "UPDATE issue SET status='deferred',fallback_record=? WHERE issue_id=?",
        (json.dumps(record, ensure_ascii=False), issue["issue_id"]),
    )


def _ensure_unquantified_issue(conn: sqlite3.Connection, event: sqlite3.Row,
                               memo_id: str, reason: str) -> str:
    scope = f"event:{event['event_id']}"
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='annual_unquantified' AND scope=?"
        " ORDER BY rowid DESC LIMIT 1", (scope,),
    ).fetchone()
    if issue is None:
        issue_id = new_id("iss")
        conn.execute(
            "INSERT INTO issue (issue_id,issue_type,scope,status,blocking_flag,"
            " attempt_count,no_progress_count,deadline,origin_period,version,"
            " evidence_refs,resolution,fallback_record) VALUES"
            " (?,?,?,'open',1,0,0,NULL,?,1,'[]',?,NULL)",
            (issue_id, "annual_unquantified", scope, event["origin_period"],
             json.dumps({"memo_id": memo_id, "reason": reason}, ensure_ascii=False)),
        )
        audit(conn, action="create_issue", result="annual_unquantified",
              issue_id=issue_id, event_id=event["event_id"],
              decision=json.dumps({"memo_id": memo_id}, ensure_ascii=False))
        issue = conn.execute("SELECT * FROM issue WHERE issue_id=?", (issue_id,)).fetchone()
    _defer_issue_in_tx(conn, issue, "annual_unquantified_retained",
                       {"memo_id": memo_id, "reason": reason})
    return issue["issue_id"]


def _move_to_deferred(conn: sqlite3.Connection, event: sqlite3.Row) -> None:
    status = event["status"]
    if status == EventStatus.DEFERRED_UNPOSTED.value:
        return
    if status == EventStatus.CANDIDATE.value:
        transition("economic_event", status, EventStatus.EVALUATING.value)
        status = EventStatus.EVALUATING.value
    if status == EventStatus.EVALUATING.value:
        transition("economic_event", status, EventStatus.BLOCKED.value)
        status = EventStatus.BLOCKED.value
    if status != EventStatus.BLOCKED.value:
        raise PostingConflictError(f"事项当前状态无法形成无法量化备忘: {status}")
    transition("economic_event", status, EventStatus.DEFERRED_UNPOSTED.value)
    conn.execute(
        "UPDATE economic_event SET status='deferred_unposted' WHERE event_id=?",
        (event["event_id"],),
    )


def _move_to_excluded(conn: sqlite3.Connection, event: sqlite3.Row) -> None:
    status = event["status"]
    if status == EventStatus.EXCLUDED.value:
        return
    transition("economic_event", status, EventStatus.EXCLUDED.value)
    conn.execute(
        "UPDATE economic_event SET status='excluded' WHERE event_id=?",
        (event["event_id"],),
    )


def _annual_ready(conn: sqlite3.Connection, event: sqlite3.Row) -> None:
    status = event["status"]
    if status == EventStatus.CANDIDATE.value:
        transition("economic_event", status, EventStatus.EVALUATING.value)
        status = EventStatus.EVALUATING.value
    if status == EventStatus.EVALUATING.value:
        transition("economic_event", status, EventStatus.READY.value,
                   context={"posting_gate": True})  # 年结专用资格，不改普通 gate
        status = EventStatus.READY.value
    elif status in (EventStatus.BLOCKED.value, EventStatus.DEFERRED_UNPOSTED.value):
        transition("economic_event", status, EventStatus.READY.value)
        status = EventStatus.READY.value
    if status != EventStatus.READY.value:
        raise PostingConflictError(f"年结首次入账前状态非法: {status}")


def _write_annual_entry(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    event: sqlite3.Row,
    disposition: str,
    as_of_at: str,
) -> str:
    if disposition not in ("confirmed", "estimated"):
        raise ValueError("只有 confirmed／estimated 可写年结首次分录")
    category_id = event["category_id"]
    classification_status = event["classification_status"]
    if not category_id or classification_status == "unclassified":
        category_id = registry.fallback_targets["annual_unverified"]
        classification_status = "provisional"
    amount_status = disposition
    recognition_basis = (event["recognition_basis"] if disposition == "confirmed"
                         else "annual_settlement")
    period = event["origin_period"][:4] + "-12"
    posting_key = (
        f"{event['event_id']}:annual_settlement_adjustment:{period}:0")
    intent = {
        "event_id": event["event_id"],
        "entry_type": "annual_settlement_adjustment",
        "amount_minor": event["amount_minor"],
        "currency": event["currency"],
        "accounting_period": period,
        "origin_period": event["origin_period"],
        "amount_status": amount_status,
        "category_id": category_id,
        "recognition_basis": recognition_basis,
        "adjustment_version": 0,
        "adjustment_of": None,
    }
    existing = conn.execute(
        "SELECT * FROM ledger_entry WHERE posting_key=?", (posting_key,)
    ).fetchone()
    if existing is not None:
        conflicts = {key: {"expected": value, "actual": existing[key]}
                     for key, value in intent.items() if existing[key] != value}
        if existing["posted_at"] != as_of_at:
            conflicts["posted_at"] = {
                "expected": as_of_at, "actual": existing["posted_at"]}
        if conflicts:
            raise PostingConflictError(
                "年结首次分录重放意图冲突: "
                + json.dumps(conflicts, ensure_ascii=False, sort_keys=True))
        return existing["entry_id"]

    _annual_ready(conn, event)
    transition("economic_event", EventStatus.READY.value, EventStatus.POSTED.value,
               context={"posting_gate": True})
    entry_id = new_id("ent")
    conn.execute(
        "INSERT INTO ledger_entry (entry_id,event_id,entry_type,amount_minor,"
        " currency,accounting_period,posted_at,amount_status,rule_version,"
        " adjustment_version,adjustment_of,posting_key,origin_period,category_id,"
        " recognition_basis) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (entry_id, event["event_id"], "annual_settlement_adjustment",
         event["amount_minor"], event["currency"], period, as_of_at,
         amount_status, registry.version, 0, None, posting_key,
         event["origin_period"], category_id, recognition_basis),
    )
    conn.execute(
        "UPDATE economic_event SET status='posted',category_id=?,"
        " classification_status=?,amount_status=?,recognition_basis=?"
        " WHERE event_id=?",
        (category_id, classification_status, amount_status, recognition_basis,
         event["event_id"]),
    )
    audit(
        conn, action="annual_settlement", result=disposition,
        event_id=event["event_id"], rule_version=registry.version,
        decision=json.dumps({
            "entry_id": entry_id, "posting_key": posting_key,
            "annual_qualification": True, "recognition_basis": recognition_basis,
        }, ensure_ascii=False),
    )
    return entry_id


def _dispose_consumption(
    conn: sqlite3.Connection, registry: Registry, *, year: str,
    event_id: str, as_of_at: str,
) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM period_ledger WHERE period=?", (year,)).fetchone()
        checkpoint = _checkpoint(row)
        if event_id in checkpoint["dispositions"]:
            result = checkpoint["dispositions"][event_id]
            conn.execute("COMMIT")
            return result
        event = conn.execute(
            "SELECT * FROM economic_event WHERE event_id=?", (event_id,)
        ).fetchone()
        if event is None or event["event_type"] != "consumption":
            raise PostingConflictError("冻结消费事项不存在或类型改变")
        disposition, reason = _consumption_decision(conn, event)
        entry_id = None
        memo_id = None
        if disposition in ("confirmed", "estimated"):
            entry_id = _write_annual_entry(
                conn, registry, event=event, disposition=disposition,
                as_of_at=as_of_at,
            )
            issue_ids = _resolve_event_issues(conn, event_id, disposition)
        elif disposition == "excluded":
            _move_to_excluded(conn, event)
            issue_ids = _resolve_event_issues(conn, event_id, disposition)
            audit(conn, action="annual_settlement", result="excluded",
                  event_id=event_id, rule_version=registry.version,
                  decision=json.dumps({"reason": reason}, ensure_ascii=False))
        else:
            _move_to_deferred(conn, event)
            memo_id = f"memo-{year}-{event_id}"
            issue_ids = _event_issue_ids(conn, event_id)
            for issue in conn.execute(
                    "SELECT * FROM issue WHERE scope=? ORDER BY issue_id",
                    (f"event:{event_id}",),).fetchall():
                _defer_issue_in_tx(conn, issue, "annual_unquantified_retained",
                                   {"memo_id": memo_id, "reason": reason})
            annual_issue = _ensure_unquantified_issue(conn, event, memo_id, reason)
            if annual_issue not in issue_ids:
                issue_ids.append(annual_issue)
            audit(conn, action="annual_memo", result="unquantified",
                  event_id=event_id, rule_version=registry.version,
                  decision=json.dumps({
                      "memo_id": memo_id, "reason": reason,
                      "amount_minor": event["amount_minor"],
                      "amount_status": event["amount_status"],
                      "entry_id": None,
                  }, ensure_ascii=False))
        item = {
            "disposition": disposition, "entry_id": entry_id,
            "memo_id": memo_id, "issue_ids": sorted(issue_ids),
            "completed_at": as_of_at, "amount_minor": event["amount_minor"],
            "reason": reason,
        }
        checkpoint["dispositions"][event_id] = item
        _store_checkpoint(conn, year, checkpoint)
        conn.execute("COMMIT")
        return item
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _dispose_refund(
    conn: sqlite3.Connection, registry: Registry, *, year: str,
    issue_id: str, as_of_at: str,
) -> dict:
    # 新证据使问题重新活跃时，先走 M5A；deferred 重放不强行重开旧问题。
    issue = conn.execute("SELECT * FROM issue WHERE issue_id=?", (issue_id,)).fetchone()
    if issue is None or issue["issue_type"] not in REFUND_ISSUE_TYPES:
        raise PostingConflictError("年度退款冻结项不是有效退款例外")
    event_id = issue["scope"].split(":", 1)[1]
    if issue["status"] in _ACTIVE_ISSUES:
        allocate_refund(conn, registry, event_id)

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM period_ledger WHERE period=?", (year,)).fetchone()
        checkpoint = _checkpoint(row)
        if issue_id in checkpoint["dispositions"]:
            result = checkpoint["dispositions"][issue_id]
            conn.execute("COMMIT")
            return result
        issue = conn.execute("SELECT * FROM issue WHERE issue_id=?", (issue_id,)).fetchone()
        allocation = conn.execute(
            "SELECT * FROM refund_allocation WHERE refund_event_id=?", (event_id,)
        ).fetchone()
        if issue["status"] in (IssueStatus.RESOLVED.value,
                               IssueStatus.CANCELLED.value):
            item = {
                "disposition": ("refund_allocated" if issue["status"] ==
                                IssueStatus.RESOLVED.value else "refund_cancelled"),
                "entry_id": allocation["ledger_entry_id"] if allocation else None,
                "memo_id": None, "issue_ids": [issue_id], "completed_at": as_of_at,
            }
        else:
            retained = ("refund_unlinked_retained"
                        if issue["issue_type"] == "refund_unlinked"
                        else "refund_excess_retained")
            memo_id = f"memo-{year}-{event_id}-{retained}"
            event = conn.execute(
                "SELECT * FROM economic_event WHERE event_id=?", (event_id,)
            ).fetchone()
            if issue["issue_type"] == "refund_unlinked" and event["status"] not in (
                    EventStatus.DEFERRED_UNPOSTED.value, EventStatus.EXCLUDED.value):
                _move_to_deferred(conn, event)
            _defer_issue_in_tx(conn, issue, retained, {
                "memo_id": memo_id,
                "unallocated_amount_minor": (
                    json.loads(allocation["note"] or "{}").get(
                        "unallocated_amount_minor", 0) if allocation else None),
                "excess_amount_minor": (
                    json.loads(allocation["note"] or "{}").get(
                        "excess_amount_minor", 0) if allocation else None),
            })
            audit(conn, action="annual_memo", result=retained,
                  event_id=event_id, issue_id=issue_id, rule_version=registry.version,
                  decision=json.dumps({
                      "memo_id": memo_id,
                      "allocation_id": allocation["allocation_id"] if allocation else None,
                      "entry_id": allocation["ledger_entry_id"] if allocation else None,
                      "no_automatic_income_or_negative_expense": True,
                  }, ensure_ascii=False))
            item = {
                "disposition": retained,
                "entry_id": allocation["ledger_entry_id"] if allocation else None,
                "memo_id": memo_id, "issue_ids": [issue_id],
                "completed_at": as_of_at,
            }
        checkpoint["dispositions"][issue_id] = item
        _store_checkpoint(conn, year, checkpoint)
        conn.execute("COMMIT")
        return item
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _dispose_gap(conn: sqlite3.Connection, *, year: str, gap_id: str,
                 as_of_at: str) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM period_ledger WHERE period=?", (year,)).fetchone()
        checkpoint = _checkpoint(row)
        if gap_id in checkpoint["dispositions"]:
            result = checkpoint["dispositions"][gap_id]
            conn.execute("COMMIT")
            return result
        gap = conn.execute("SELECT * FROM coverage_gap WHERE gap_id=?", (gap_id,)).fetchone()
        if gap is None:
            raise PostingConflictError("冻结覆盖缺口不存在")
        resolved = gap["status"] not in ("open", "refilling")
        disposition = "coverage_gap_resolved" if resolved else "coverage_gap_retained"
        memo_id = None if resolved else f"memo-{year}-{gap_id}"
        if not resolved:
            audit(conn, action="annual_memo", result=disposition,
                  decision=json.dumps({
                      "memo_id": memo_id, "gap_id": gap_id,
                      "range_start": gap["range_start"], "range_end": gap["range_end"],
                      "reason": gap["reason"], "fabricated_events": 0,
                  }, ensure_ascii=False))
        item = {
            "disposition": disposition, "entry_id": None, "memo_id": memo_id,
            "issue_ids": [], "completed_at": as_of_at,
        }
        checkpoint["dispositions"][gap_id] = item
        _store_checkpoint(conn, year, checkpoint)
        conn.execute("COMMIT")
        return item
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _exception_summary(conn: sqlite3.Connection, report: dict,
                       checkpoint: dict, closed_at: str) -> tuple[str, dict]:
    items = checkpoint["dispositions"]
    unquantified = sorted(
        key for key, item in items.items() if item["disposition"] == "unquantified")
    refund_exceptions = sorted({
        key for key, item in items.items()
        if item["disposition"] in ("refund_unlinked_retained", "refund_excess_retained")
    } | set(report["exceptions"]["refund_exception_issue_ids"]))
    gaps = sorted({
        key for key, item in items.items()
        if item["disposition"] == "coverage_gap_retained"
    } | set(report["coverage"]["open_gap_ids"]))
    deferred = report["exceptions"]["deferred_unposted_event_ids"]
    summary = {
        "deferred_unposted_event_ids": deferred,
        "unknown_amount_event_ids": report["exceptions"]["unknown_amount_event_ids"],
        "unquantified_event_ids": unquantified,
        "refund_exception_issue_ids": refund_exceptions,
        "open_coverage_gap_ids": gaps,
        "annual_checkpoint": {**checkpoint, "closed_at": closed_at},
    }
    exceptional = any((unquantified, refund_exceptions, gaps, deferred))
    return (PeriodStatus.SEALED_WITH_EXCEPTIONS.value if exceptional
            else PeriodStatus.SEALED.value), summary


def _validate_dispositions(checkpoint: dict) -> None:
    expected = set(checkpoint["consumption_event_ids"])
    expected.update(checkpoint["refund_issue_ids"])
    expected.update(checkpoint["coverage_gap_ids"])
    completed = set(checkpoint["dispositions"])
    missing = sorted(expected - completed)
    if missing:
        raise PostingConflictError(f"年结仍有未完成冻结项: {missing[0]}")
    for key in expected:
        item = checkpoint["dispositions"][key]
        if not item.get("completed_at") or "disposition" not in item:
            raise PostingConflictError(f"年结冻结项检查点不完整: {key}")


def _nonnegative_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _has_audit_intent(
    conn: sqlite3.Connection, *, action: str, result: str | None,
    decision_key: str, decision_value: str, event_id: str | None = None,
) -> bool:
    sql = "SELECT event_id,decision FROM audit_record WHERE action=?"
    params: list = [action]
    if result is not None:
        sql += " AND result=?"
        params.append(result)
    if event_id is not None:
        sql += " AND event_id=?"
        params.append(event_id)
    for row in conn.execute(sql + " ORDER BY timestamp,audit_id", params):
        try:
            decision = json.loads(row["decision"] or "{}")
        except json.JSONDecodeError:
            continue
        if isinstance(decision, dict) and \
                decision.get(decision_key) == decision_value:
            return True
    return False


def _validate_event_evidence(conn: sqlite3.Connection, event_id: str) -> None:
    rows = conn.execute(
        "SELECT o.normalized_fields,ev.evidence_id FROM event_observation eo"
        " JOIN observation o ON o.observation_id=eo.observation_id"
        " LEFT JOIN evidence ev ON ev.evidence_id=o.evidence_ref"
        " WHERE eo.event_id=? ORDER BY o.observation_id", (event_id,),
    ).fetchall()
    for row in rows:
        if row["evidence_id"] is None:
            continue
        try:
            normalized = json.loads(row["normalized_fields"] or "{}")
        except json.JSONDecodeError:
            continue
        if isinstance(normalized, dict):
            return
    raise PostingConflictError(f"posted consumption 缺少可读观察或规范化证据: {event_id}")


def _validate_annual_adjustments(
    conn: sqlite3.Connection, event: sqlite3.Row, original: sqlite3.Row,
) -> None:
    event_id = event["event_id"]
    reclasses = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?"
        " AND entry_type='reclass_adjustment'"
        " ORDER BY adjustment_version,entry_id", (event_id,),
    ).fetchall()
    report_category = reclasses[-1]["category_id"] if reclasses else original["category_id"]
    if report_category != event["category_id"]:
        raise PostingConflictError("年度最新重分类类目与 posted 事项不一致")
    adjustments = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?"
        " AND entry_type IN ('reclass_adjustment','cross_period_adjustment')"
        " ORDER BY adjustment_version,entry_id", (event_id,),
    ).fetchall()
    for adjustment in adjustments:
        if (adjustment["adjustment_of"] != original["entry_id"]
                or adjustment["adjustment_version"] < 1
                or adjustment["origin_period"] != event["origin_period"]
                or adjustment["currency"] != event["currency"]):
            raise PostingConflictError("年度调整未指向合法 v0 或稳定事项事实不一致")
        if adjustment["entry_type"] == "reclass_adjustment":
            if (adjustment["amount_minor"] != 0
                    or adjustment["accounting_period"] != original["accounting_period"]):
                raise PostingConflictError("年度重分类金额或入账周期不合法")
            action = "reclass_adjustment"
        else:
            if adjustment["amount_minor"] <= 0:
                raise PostingConflictError("年度跨期调整金额必须为正整数分")
            action = "adjustment"
        if not _has_audit_intent(
                conn, event_id=event_id, action=action, result="created",
                decision_key="entry_id", decision_value=adjustment["entry_id"]):
            raise PostingConflictError("年度调整分录缺少可读调整审计")


def _validate_annual_posted_consumption(conn: sqlite3.Connection, year: str) -> None:
    events = conn.execute(
        "SELECT * FROM economic_event WHERE event_type='consumption'"
        " AND status='posted' AND origin_period LIKE ? ORDER BY event_id",
        (f"{year}-%",),
    ).fetchall()
    for event in events:
        event_id = event["event_id"]
        originals = conn.execute(
            "SELECT * FROM ledger_entry WHERE event_id=?"
            " AND entry_type IN ('expense','annual_settlement_adjustment')"
            " AND adjustment_version=0 ORDER BY entry_id", (event_id,),
        ).fetchall()
        if len(originals) != 1:
            raise PostingConflictError(
                f"posted consumption 必须恰有 expense／annual v0: {event_id}")
        original = originals[0]
        expected_period = (f"{year}-12" if original["entry_type"] ==
                           "annual_settlement_adjustment" else event["origin_period"])
        if any((
            original["adjustment_of"] is not None,
            original["amount_minor"] != event["amount_minor"],
            original["currency"] != event["currency"],
            original["origin_period"] != event["origin_period"],
            original["accounting_period"] != expected_period,
            original["amount_status"] != event["amount_status"],
            original["recognition_basis"] != event["recognition_basis"],
            original["posting_key"] != (
                f"{event_id}:{original['entry_type']}:"
                f"{original['accounting_period']}:0"),
            not original["posted_at"],
        )):
            raise PostingConflictError("年度 posted consumption 与合法 v0 意图不一致")
        _validate_event_evidence(conn, event_id)
        if not _has_audit_intent(
                conn, event_id=event_id, action="create_event", result=None,
                decision_key="__readable__", decision_value=None):
            raise PostingConflictError("年度 posted consumption 缺少事项创建审计")
        if original["entry_type"] == "expense":
            posting_audit = _has_audit_intent(
                conn, event_id=event_id, action="post", result="created",
                decision_key="posting_key", decision_value=original["posting_key"])
        else:
            posting_audit = _has_audit_intent(
                conn, event_id=event_id, action="annual_settlement",
                result=event["amount_status"], decision_key="entry_id",
                decision_value=original["entry_id"])
        if not posting_audit:
            raise PostingConflictError("年度 posted consumption 缺少对应入账审计")
        _validate_annual_adjustments(conn, event, original)


def _validate_annual_dispositions(
    conn: sqlite3.Connection, year: str, checkpoint: dict,
) -> None:
    valid = {
        "confirmed", "estimated", "excluded", "unquantified",
        "refund_allocated", "refund_cancelled", "refund_unlinked_retained",
        "refund_excess_retained", "coverage_gap_resolved", "coverage_gap_retained",
    }
    for key, item in checkpoint["dispositions"].items():
        disposition = item.get("disposition")
        if disposition not in valid:
            raise PostingConflictError(f"年结检查点含未知处置: {key}")
        issue_ids = item.get("issue_ids")
        if not isinstance(issue_ids, list):
            raise PostingConflictError(f"年结检查点 issue_ids 非法: {key}")
        for issue_id in issue_ids:
            if conn.execute("SELECT 1 FROM issue WHERE issue_id=?", (issue_id,)).fetchone() \
                    is None:
                raise PostingConflictError(f"年结检查点指向不存在问题: {issue_id}")
        if disposition in ("confirmed", "estimated"):
            event = conn.execute(
                "SELECT * FROM economic_event WHERE event_id=?"
                " AND event_type='consumption'", (key,),
            ).fetchone()
            entry = conn.execute(
                "SELECT * FROM ledger_entry WHERE entry_id=?", (item.get("entry_id"),),
            ).fetchone()
            expected_key = f"{key}:annual_settlement_adjustment:{year}-12:0"
            if (event is None or event["status"] != "posted" or entry is None
                    or entry["event_id"] != key
                    or entry["entry_type"] != "annual_settlement_adjustment"
                    or entry["adjustment_version"] != 0
                    or entry["adjustment_of"] is not None
                    or entry["amount_minor"] != event["amount_minor"]
                    or entry["currency"] != event["currency"]
                    or entry["origin_period"] != event["origin_period"]
                    or entry["accounting_period"] != f"{year}-12"
                    or entry["amount_status"] != disposition
                    or event["amount_status"] != disposition
                    or entry["recognition_basis"] != event["recognition_basis"]
                    or not entry["recognition_basis"]
                    or entry["posting_key"] != expected_key
                    or entry["posted_at"] != item.get("completed_at")
                    or item.get("amount_minor") != event["amount_minor"]
                    or item.get("memo_id") is not None):
                raise PostingConflictError(f"年结首次入账检查点勾稽失败: {key}")
        elif disposition == "excluded":
            event = conn.execute(
                "SELECT status FROM economic_event WHERE event_id=?", (key,),
            ).fetchone()
            if (event is None or event["status"] != "excluded"
                    or item.get("entry_id") is not None or item.get("memo_id") is not None):
                raise PostingConflictError(f"年结排除检查点勾稽失败: {key}")
        elif disposition == "unquantified":
            event = conn.execute(
                "SELECT status FROM economic_event WHERE event_id=?", (key,),
            ).fetchone()
            if (event is None or event["status"] != "deferred_unposted"
                    or item.get("entry_id") is not None):
                raise PostingConflictError(f"年结无法量化检查点勾稽失败: {key}")
        if disposition in (
                "unquantified", "refund_unlinked_retained",
                "refund_excess_retained", "coverage_gap_retained"):
            memo_id = item.get("memo_id")
            event_id = None if disposition == "coverage_gap_retained" else (
                conn.execute("SELECT scope FROM issue WHERE issue_id=?", (key,)).fetchone()
                ["scope"].split(":", 1)[1] if disposition.startswith("refund_") else key
            )
            if not memo_id or not _has_audit_intent(
                    conn, event_id=event_id, action="annual_memo", result=disposition,
                    decision_key="memo_id", decision_value=memo_id):
                raise PostingConflictError(f"年结保留事项缺少可读 memo 审计: {key}")


def _validate_annual_refunds(conn: sqlite3.Connection, year: str) -> None:
    rows = conn.execute(
        "SELECT a.*,r.amount_minor AS refund_amount,r.currency AS refund_currency,"
        " r.origin_period AS refund_period,o.event_id AS original_join_id,"
        " o.amount_minor AS original_amount,o.currency AS original_currency,"
        " o.origin_period AS original_period FROM refund_allocation a"
        " JOIN economic_event r ON r.event_id=a.refund_event_id"
        " LEFT JOIN economic_event o ON o.event_id=a.original_event_id"
        " WHERE r.origin_period LIKE ? OR o.origin_period LIKE ?"
        " ORDER BY a.allocation_id", (f"{year}-%", f"{year}-%"),
    ).fetchall()
    for row in rows:
        try:
            note = json.loads(row["note"] or "{}")
        except json.JSONDecodeError as exc:
            raise PostingConflictError("年度退款分配意图不可解析") from exc
        if not isinstance(note, dict):
            raise PostingConflictError("年度退款分配意图不是对象")
        allocated = row["allocated_amount_minor"]
        excess = note.get("excess_amount_minor", 0)
        unallocated = note.get("unallocated_amount_minor", 0) or 0
        if not all(_nonnegative_int(value)
                   for value in (allocated, excess, unallocated)):
            raise PostingConflictError("年度退款分配含非法金额")
        if (note.get("refund_amount_minor") != row["refund_amount"]
                or note.get("currency") != row["refund_currency"]):
            raise PostingConflictError("年度退款分配 note 与退款事实不一致")
        amount = row["refund_amount"]
        if amount is not None and amount > 0 and \
                allocated + excess + unallocated != amount:
            raise PostingConflictError("年度退款事实金额与分配／超额／未分配不守恒")
        if row["original_event_id"] is None:
            if allocated != 0 or row["ledger_entry_id"] is not None:
                raise PostingConflictError("年度未关联退款不得产生有效分配或分录")
            continue
        if row["original_join_id"] is None or unallocated != 0:
            raise PostingConflictError("年度已关联退款原事项缺失或仍有未分配金额")
        if row["refund_currency"] != row["original_currency"]:
            raise PostingConflictError("年度退款与原实付币种不一致")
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
                    or entry["accounting_period"] != row["refund_period"]
                    or entry["currency"] != row["refund_currency"]):
                raise PostingConflictError("年度有效退款分配缺少唯一分录勾稽")
        elif row["ledger_entry_id"] is not None:
            raise PostingConflictError("年度零退款分配不得勾稽分录")
    original_ids = sorted({
        row["original_event_id"] for row in rows if row["original_event_id"] is not None
    })
    if not original_ids:
        return
    placeholders = ",".join("?" for _ in original_ids)
    allocations = conn.execute(
        "SELECT a.*,o.amount_minor AS original_amount,"
        " o.currency AS original_currency,r.currency AS refund_currency,"
        " le.currency AS entry_currency FROM refund_allocation a"
        " JOIN economic_event o ON o.event_id=a.original_event_id"
        " JOIN economic_event r ON r.event_id=a.refund_event_id"
        " LEFT JOIN ledger_entry le ON le.entry_id=a.ledger_entry_id"
        f" WHERE a.original_event_id IN ({placeholders})"
        " ORDER BY a.original_event_id,a.allocation_id", original_ids,
    ).fetchall()
    totals: dict[str, int] = {}
    originals: dict[str, sqlite3.Row] = {}
    entry_ids: set[str] = set()
    for row in allocations:
        original_id = row["original_event_id"]
        originals[original_id] = row
        allocated = row["allocated_amount_minor"]
        if not _nonnegative_int(allocated):
            raise PostingConflictError("年度全库退款累计含非法分配金额")
        if (row["original_amount"] is None or not row["original_currency"]
                or row["refund_currency"] != row["original_currency"]):
            raise PostingConflictError("年度全库退款与原实付金额或币种不一致")
        if allocated > 0:
            if (row["ledger_entry_id"] is None
                    or row["entry_currency"] != row["original_currency"]
                    or row["ledger_entry_id"] in entry_ids):
                raise PostingConflictError("年度全库有效退款分录缺失、重复或币种不一致")
            entry_ids.add(row["ledger_entry_id"])
        elif row["ledger_entry_id"] is not None:
            raise PostingConflictError("年度全库零退款分配不得勾稽分录")
        totals[original_id] = totals.get(original_id, 0) + allocated
    for original_id, allocated in totals.items():
        if allocated > originals[original_id]["original_amount"]:
            raise PostingConflictError("年度历史累计有效退款超过原实付")


def _validate_annual_integrity(
    conn: sqlite3.Connection, year: str, checkpoint: dict,
) -> None:
    _validate_annual_posted_consumption(conn, year)
    _validate_annual_dispositions(conn, year, checkpoint)
    _validate_annual_refunds(conn, year)


def _stored_terminal_result(conn: sqlite3.Connection, registry: Registry,
                            row: sqlite3.Row, *, replayed: bool) -> dict:
    report = build_annual_report(
        conn, registry, year=row["period"], version="sealed_original")
    return {
        "year": row["period"], "status": row["status"],
        "report": report, "snapshot": report,
        "exception_summary": _summary(row), "replayed": replayed,
    }


def finalize_annual_close(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    year: str,
    as_of_at: str,
) -> dict:
    """逐项恢复已完成集合；最终状态与 sealed_original 同事务提交。"""
    _validate_year(year)
    as_of = iso(parse(as_of_at))
    row = conn.execute("SELECT * FROM period_ledger WHERE period=?", (year,)).fetchone()
    if row is None:
        raise ValueError(f"年结尚未 begin: {year}")
    if row["status"] in (PeriodStatus.SEALED.value,
                         PeriodStatus.SEALED_WITH_EXCEPTIONS.value):
        return _stored_terminal_result(conn, registry, row, replayed=True)
    if row["status"] != PeriodStatus.CLOSING.value:
        raise ValueError(f"年度周期不在 closing: {row['status']}")
    row, checkpoint = _refresh_checkpoint(conn, year)
    results = {}
    for event_id in checkpoint["consumption_event_ids"]:
        results[event_id] = _dispose_consumption(
            conn, registry, year=year, event_id=event_id, as_of_at=as_of)
    for issue_id in checkpoint["refund_issue_ids"]:
        results[issue_id] = _dispose_refund(
            conn, registry, year=year, issue_id=issue_id, as_of_at=as_of)
    for gap_id in checkpoint["coverage_gap_ids"]:
        results[gap_id] = _dispose_gap(
            conn, year=year, gap_id=gap_id, as_of_at=as_of)

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM period_ledger WHERE period=?", (year,)).fetchone()
        if row["status"] in (PeriodStatus.SEALED.value,
                             PeriodStatus.SEALED_WITH_EXCEPTIONS.value):
            result = _stored_terminal_result(conn, registry, row, replayed=True)
            conn.execute("COMMIT")
            return result
        if row["status"] != PeriodStatus.CLOSING.value:
            raise PostingConflictError("年结最终提交前状态发生变化")
        checkpoint = _merge_current_universe(conn, year, _checkpoint(row))
        expected = set(checkpoint["consumption_event_ids"])
        expected.update(checkpoint["refund_issue_ids"])
        expected.update(checkpoint["coverage_gap_ids"])
        missing = sorted(expected - set(checkpoint["dispositions"]))
        active_issues = _active_issue_ids(conn, year)
        if missing or active_issues:
            # 最终重扫发现的新项先进入原检查点；不写快照，下次只补未完成项。
            _store_checkpoint(conn, year, checkpoint)
            conn.execute("COMMIT")
            if missing:
                raise PostingConflictError(f"年结最终重扫仍有未完成事项: {missing[0]}")
            raise PostingConflictError(f"年结仍有活跃问题: {active_issues[0]}")
        _validate_dispositions(checkpoint)
        _validate_annual_integrity(conn, year, checkpoint)
        payload = build_annual_report(conn, registry, year=year, version="preview")
        payload["version"] = "sealed_original"
        status, exceptions = _exception_summary(conn, payload, checkpoint, as_of)
        snapshot = save_report_snapshot(
            conn, registry, period=year, report_kind="annual",
            version="sealed_original", payload=payload, revision=1,
            manage_transaction=False,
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
             json.dumps(exceptions, ensure_ascii=False), year),
        )
        if updated.rowcount != 1:
            raise PostingConflictError("年结状态原子推进失败")
        audit(conn, action="annual_close", result=status,
              batch_id=checkpoint["batch_key"],
              decision=json.dumps({
                  "snapshot_id": snapshot["snapshot_id"], "closed_at": as_of,
              }, ensure_ascii=False))
        report = build_annual_report(
            conn, registry, year=year, version="sealed_original")
        conn.execute("COMMIT")
        return {
            "year": year, "status": status, "report": report,
            "snapshot": report, "exception_summary": exceptions,
            "disposition": results, "replayed": False,
        }
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
