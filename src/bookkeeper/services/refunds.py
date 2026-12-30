"""M5A 退款观察关联、分配、追加分录与最小净额投影。

退款事实金额始终保留；只有有效分配额进入分录。报告/测试净额投影
只经 refund_allocation.ledger_entry_id 扣减一次，绝不再次独立累加
refund_offset 或 cross_period_adjustment。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

from bookkeeper.config import Profile
from bookkeeper.domain.enums import EventStatus, IssueStatus
from bookkeeper.services.adjustments import _original_v0, append_adjustment
from bookkeeper.services.helpers import audit, new_id, record_exception
from bookkeeper.services.interaction import reopen_issue
from bookkeeper.services.posting import PostingConflictError, write_entry
from bookkeeper.services.rules import Registry
from bookkeeper.state.machines import transition

REFUND_ISSUE_TYPES = ("refund_unlinked", "refund_excess")


def _observation(conn: sqlite3.Connection, event_id: str) -> tuple[sqlite3.Row, dict]:
    row = conn.execute(
        "SELECT o.* FROM observation o JOIN event_observation eo"
        " ON o.observation_id=eo.observation_id WHERE eo.event_id=?"
        " AND o.record_type='refund' ORDER BY o.observation_id LIMIT 1",
        (event_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"退款事项缺少退款观察: {event_id}")
    return row, json.loads(row["normalized_fields"])


def _allocation_id(refund_event_id: str) -> str:
    digest = hashlib.sha256(refund_event_id.encode()).hexdigest()[:20]
    return f"alloc-{digest}"


def _note(conn: sqlite3.Connection, allocation: sqlite3.Row) -> dict:
    try:
        return json.loads(allocation["note"] or "{}")
    except json.JSONDecodeError as exc:
        raise PostingConflictError(
            f"退款分配意图不可解析: {allocation['allocation_id']}") from exc


def _ensure_issue(
    conn: sqlite3.Connection,
    *,
    refund_event_id: str,
    issue_type: str,
    origin_period: str,
    resolution: dict,
) -> str:
    scope = f"event:{refund_event_id}"
    existing = conn.execute(
        "SELECT * FROM issue WHERE issue_type=? AND scope=?"
        " ORDER BY rowid DESC LIMIT 1", (issue_type, scope),
    ).fetchone()
    if existing is not None:
        old = json.loads(existing["resolution"] or "{}")
        if issue_type == "refund_excess" and old and (
                old.get("excess_amount_minor")
                != resolution.get("excess_amount_minor")):
            raise PostingConflictError(
                f"同一退款超额意图发生变化: {refund_event_id}")
        if old != resolution and existing["status"] != IssueStatus.RESOLVED.value:
            conn.execute(
                "UPDATE issue SET resolution=? WHERE issue_id=?",
                (json.dumps(resolution, ensure_ascii=False),
                 existing["issue_id"]),
            )
        return existing["issue_id"]
    issue_id = new_id("iss")
    conn.execute(
        "INSERT INTO issue (issue_id,issue_type,scope,status,blocking_flag,"
        " attempt_count,no_progress_count,deadline,origin_period,version,"
        " evidence_refs,resolution,fallback_record) VALUES"
        " (?,?,?,'open',1,0,0,NULL,?,1,'[]',?,NULL)",
        (issue_id, issue_type, scope, origin_period,
         json.dumps(resolution, ensure_ascii=False)),
    )
    audit(conn, action="create_issue", result=issue_type, issue_id=issue_id,
          event_id=refund_event_id,
          decision=json.dumps(resolution, ensure_ascii=False))
    return issue_id


def _move_event(conn: sqlite3.Connection, event: sqlite3.Row, target: str) -> None:
    current = event["status"]
    if current == target:
        return
    context = {"posting_gate": True} if target == EventStatus.READY.value else None
    transition("economic_event", current, target, context=context)
    conn.execute(
        "UPDATE economic_event SET status=? WHERE event_id=?",
        (target, event["event_id"]),
    )
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event["event_id"],)
    ).fetchone()


def _mark_posted_without_entry(conn: sqlite3.Connection, event: sqlite3.Row) -> None:
    if event["status"] != EventStatus.READY.value:
        _move_event(conn, event, EventStatus.READY.value)
    transition("economic_event", EventStatus.READY.value,
               EventStatus.POSTED.value, context={"posting_gate": True})
    conn.execute(
        "UPDATE economic_event SET status=? WHERE event_id=?",
        (EventStatus.POSTED.value, event["event_id"]),
    )


def _resolve_unlinked(
    conn: sqlite3.Connection, *, refund_event_id: str, original_event_id: str,
) -> None:
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='refund_unlinked' AND scope=?"
        " ORDER BY rowid DESC LIMIT 1", (f"event:{refund_event_id}",),
    ).fetchone()
    if issue is None or issue["status"] == IssueStatus.RESOLVED.value:
        return
    if issue["status"] == IssueStatus.CANCELLED.value:
        return
    if issue["status"] == IssueStatus.DEFERRED.value:
        reopen_issue(conn, issue["issue_id"], reason="late_original_posted")
        issue = conn.execute(
            "SELECT * FROM issue WHERE issue_id=?", (issue["issue_id"],)
        ).fetchone()
    else:
        # 原问题身份不变，新版本表示迟到原消费带来的确定性重勾稽。
        conn.execute(
            "UPDATE issue SET version=version+1 WHERE issue_id=?",
            (issue["issue_id"],),
        )
    status = issue["status"]
    if status == IssueStatus.OPEN.value:
        transition("issue", status, IssueStatus.PENDING.value)
        conn.execute("UPDATE issue SET status='pending' WHERE issue_id=?",
                     (issue["issue_id"],))
        status = IssueStatus.PENDING.value
    if status == IssueStatus.PENDING.value:
        transition("issue", status, IssueStatus.ANSWERED.value)
        conn.execute("UPDATE issue SET status='answered' WHERE issue_id=?",
                     (issue["issue_id"],))
        status = IssueStatus.ANSWERED.value
    transition("issue", status, IssueStatus.RESOLVED.value,
               context={"validated_and_recomputed": True})
    resolution = json.loads(issue["resolution"] or "{}")
    resolution.update({
        "reason": "resolved_after_original_posted",
        "original_event_id": original_event_id,
        "unallocated_amount_minor": 0,
    })
    conn.execute(
        "UPDATE issue SET status='resolved',resolution=? WHERE issue_id=?",
        (json.dumps(resolution, ensure_ascii=False), issue["issue_id"]),
    )
    audit(conn, action="refund_unlinked", result="resolved",
          issue_id=issue["issue_id"], event_id=refund_event_id,
          decision=json.dumps({"original_event_id": original_event_id}))


def _result(allocation: sqlite3.Row, note: dict, *, replayed: bool,
            status: str) -> dict:
    return {
        "allocation_id": allocation["allocation_id"],
        "refund_event_id": allocation["refund_event_id"],
        "original_event_id": allocation["original_event_id"],
        "entry_id": allocation["ledger_entry_id"],
        "allocated_amount_minor": allocation["allocated_amount_minor"],
        "excess_amount_minor": note.get("excess_amount_minor", 0),
        "status": status,
        "replayed": replayed,
    }


def _store_unlinked(
    conn: sqlite3.Connection, *, refund: sqlite3.Row, normalized: dict,
    existing: sqlite3.Row | None, reason: str, status: str,
) -> dict:
    amount = refund["amount_minor"]
    resolution = {
        "reason": reason,
        "unallocated_amount_minor": amount if amount is not None and amount > 0 else None,
        "merchant_order_no": normalized.get("merchant_order_no"),
    }
    issue_id = _ensure_issue(
        conn, refund_event_id=refund["event_id"], issue_type="refund_unlinked",
        origin_period=refund["origin_period"], resolution=resolution,
    )
    # 已延期退款没有唯一已 posted 原消费时保持原状态；迟到原消费入账后
    # 仍会走下方正常分配路径，不会因这里的保留而提前返回。
    if refund["status"] != EventStatus.DEFERRED_UNPOSTED.value:
        _move_event(conn, refund, EventStatus.BLOCKED.value)
    note = {
        "refund_amount_minor": amount,
        "currency": refund["currency"],
        "merchant_order_no": normalized.get("merchant_order_no"),
        "excess_amount_minor": 0,
        "unallocated_amount_minor": resolution["unallocated_amount_minor"],
        "reason": reason,
        "issue_id": issue_id,
    }
    if existing is None:
        allocation_id = _allocation_id(refund["event_id"])
        conn.execute(
            "INSERT INTO refund_allocation (allocation_id,refund_event_id,"
            " original_event_id,allocated_amount_minor,adjustment_type,note,"
            " ledger_entry_id) VALUES (?,?,NULL,0,?,?,NULL)",
            (allocation_id, refund["event_id"], status, json.dumps(note)),
        )
        audit(conn, action="refund_allocate", result=status,
              event_id=refund["event_id"], issue_id=issue_id,
              decision=json.dumps({"reason": reason}, ensure_ascii=False))
    else:
        allocation_id = existing["allocation_id"]
        if _note(conn, existing) != note:
            conn.execute(
                "UPDATE refund_allocation SET adjustment_type=?,note=?"
                " WHERE allocation_id=?", (status, json.dumps(note), allocation_id),
            )
    allocation = conn.execute(
        "SELECT * FROM refund_allocation WHERE allocation_id=?",
        (allocation_id,),
    ).fetchone()
    return _result(allocation, note, replayed=existing is not None, status=status)


def _candidates(conn: sqlite3.Connection, observation: sqlite3.Row,
                order_no: str) -> tuple[list[sqlite3.Row], str | None]:
    rows = conn.execute(
        "SELECT e.*,o.platform AS payment_platform,o.account AS payment_account"
        " FROM economic_event e JOIN event_observation eo"
        " ON eo.event_id=e.event_id JOIN observation o"
        " ON o.observation_id=eo.observation_id"
        " WHERE e.event_type='consumption' AND o.record_type='payment'"
        " AND json_extract(o.normalized_fields,'$.merchant_order_no')=?"
        " ORDER BY e.event_id", (order_no,),
    ).fetchall()
    unique = {row["event_id"]: row for row in rows}
    rows = list(unique.values())
    if not rows:
        return [], "original_not_found"
    same_scope = [
        row for row in rows
        if row["payment_platform"] == observation["platform"]
        and row["payment_account"] == observation["account"]
    ]
    if same_scope:
        rows = same_scope
    else:
        # 账户作用域是硬边界：其他账户的候选只能解释未关联原因，
        # 即使只有一笔也绝不回退为可分配候选。
        accounts = {(row["payment_platform"], row["payment_account"])
                    for row in rows}
        if len(accounts) > 1:
            return [], "ambiguous_account_scope"
        return [], "account_scope_not_found"
    if len(rows) > 1:
        return [], "ambiguous_original_candidates"
    return rows, None


def _replay_linked(
    conn: sqlite3.Connection, registry: Registry, *, refund: sqlite3.Row,
    normalized: dict, allocation: sqlite3.Row,
) -> dict:
    note = _note(conn, allocation)
    expected_fact = {
        "refund_amount_minor": refund["amount_minor"],
        "currency": refund["currency"],
        "merchant_order_no": normalized.get("merchant_order_no"),
        "original_period": None,
        "refund_period": refund["origin_period"],
        "unallocated_amount_minor": 0,
    }
    original = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?",
        (allocation["original_event_id"],),
    ).fetchone()
    if original is None:
        raise PostingConflictError("退款分配指向不存在的原消费事项")
    expected_fact["original_period"] = original["origin_period"]
    for key, value in expected_fact.items():
        if note.get(key) != value:
            raise PostingConflictError(
                f"退款事实与既有分配意图冲突: {refund['event_id']} {key}")

    allocated = allocation["allocated_amount_minor"]
    excess = note.get("excess_amount_minor", 0)
    if (not isinstance(allocated, int) or not isinstance(excess, int)
            or allocated < 0 or excess < 0
            or refund["amount_minor"] != allocated + excess):
        raise PostingConflictError("退款事实金额与分配／超额不守恒")
    original_entry = _original_v0(conn, original["event_id"])
    if (original_entry is None
            or note.get("original_entry_id") != original_entry["entry_id"]):
        raise PostingConflictError("退款分配的原 expense／annual v0 引用不一致")
    base_type = note.get("original_entry_type")
    if base_type is None and original_entry["entry_type"] == "expense":
        base_type = "expense"  # 兼容本轮前已持久化的普通退款意图
    if base_type != original_entry["entry_type"]:
        raise PostingConflictError("退款分配的原 v0 类型与稳定意图不一致")

    cross_period = (
        refund["origin_period"] != original["origin_period"]
        or note.get("sealed_original") is True
        or original_entry["entry_type"] == "annual_settlement_adjustment"
    )
    expected_type = ("cross_period_adjustment" if cross_period
                     else "same_period_net")
    if allocation["adjustment_type"] != expected_type:
        raise PostingConflictError("退款分配类型与稳定双周期意图不一致")
    if note.get("sealed_original") not in (True, False):
        raise PostingConflictError("退款分配缺少稳定原周期封存快照")

    entry_id = allocation["ledger_entry_id"]
    intent = note.get("entry_intent")
    if allocated == 0:
        if entry_id is not None or intent is not None:
            raise PostingConflictError("零分配不得关联分录或分录意图")
    else:
        if entry_id is None:
            raise PostingConflictError("有效退款分配缺少唯一分录勾稽")
        fields = {
            "event_id", "entry_type", "amount_minor", "currency",
            "accounting_period", "origin_period", "amount_status",
            "category_id", "recognition_basis", "adjustment_version",
            "adjustment_of",
        }
        if not isinstance(intent, dict) or set(intent) != fields:
            raise PostingConflictError("有效退款分配缺少完整稳定分录意图")
        # 分类只能取初次分配固化的值；原消费后续重分类不得回写本意图。
        expected_intent = {
            "event_id": (original["event_id"] if cross_period
                         else refund["event_id"]),
            "entry_type": ("cross_period_adjustment" if cross_period
                           else "refund_offset"),
            "amount_minor": allocated,
            "currency": refund["currency"],
            "accounting_period": refund["origin_period"],
            "origin_period": (original["origin_period"] if cross_period
                              else refund["origin_period"]),
            "amount_status": "confirmed",
            "category_id": intent["category_id"],
            "recognition_basis": refund["recognition_basis"],
            "adjustment_version": (note.get("adjustment_version")
                                   if cross_period else 0),
            "adjustment_of": (original_entry["entry_id"] if cross_period
                              else None),
        }
        if intent != expected_intent:
            raise PostingConflictError("稳定分录意图与退款分配事实不一致")
        entry = conn.execute(
            "SELECT * FROM ledger_entry WHERE entry_id=?", (entry_id,)
        ).fetchone()
        if entry is None:
            raise PostingConflictError("退款分配指向不存在的分录")
        posting_key = (
            f"{intent['event_id']}:{intent['entry_type']}:"
            f"{intent['accounting_period']}:{intent['adjustment_version']}"
        )
        conflicts = {
            key: {"expected": value, "actual": entry[key]}
            for key, value in intent.items()
            if entry[key] != value
        }
        if entry["posting_key"] != posting_key:
            conflicts["posting_key"] = {
                "expected": posting_key, "actual": entry["posting_key"],
            }
        if conflicts:
            raise PostingConflictError(
                "既有退款分录与稳定分录意图冲突: "
                + json.dumps(conflicts, ensure_ascii=False, sort_keys=True)
            )
        # entry_intent、实际分录和派生 posting_key 已完整核验，直接复用，
        # 不再经 write_entry 追加 replayed_reuse 审计，保证稳定重放零增长。
    if excess > 0:
        _ensure_issue(
            conn, refund_event_id=refund["event_id"], issue_type="refund_excess",
            origin_period=refund["origin_period"],
            resolution={"excess_amount_minor": excess},
        )
    _resolve_unlinked(
        conn, refund_event_id=refund["event_id"],
        original_event_id=allocation["original_event_id"],
    )
    return _result(allocation, note, replayed=True, status="allocated")


def allocate_refund(
    conn: sqlite3.Connection, registry: Registry, refund_event_id: str,
    *, manage_transaction: bool = True,
) -> dict:
    """在单个事务内完成关联、分配、分录、状态与审计。"""
    if manage_transaction:
        conn.execute("BEGIN IMMEDIATE")

    def finish() -> None:
        if manage_transaction:
            conn.execute("COMMIT")

    try:
        refund = conn.execute(
            "SELECT * FROM economic_event WHERE event_id=?", (refund_event_id,)
        ).fetchone()
        if refund is None or refund["event_type"] != "refund":
            raise ValueError(f"退款事项不存在: {refund_event_id}")
        observation, normalized = _observation(conn, refund_event_id)
        existing = conn.execute(
            "SELECT * FROM refund_allocation WHERE refund_event_id=?",
            (refund_event_id,),
        ).fetchone()
        if existing is not None and existing["original_event_id"] is not None:
            result = _replay_linked(
                conn, registry, refund=refund, normalized=normalized,
                allocation=existing,
            )
            finish()
            return result

        order_no = normalized.get("merchant_order_no")
        amount = refund["amount_minor"]
        if amount is None or amount <= 0:
            result = _store_unlinked(
                conn, refund=refund, normalized=normalized, existing=existing,
                reason="invalid_refund_amount", status="invalid",
            )
            finish()
            return result
        if not refund["paid_amount_confirmed"]:
            result = _store_unlinked(
                conn, refund=refund, normalized=normalized, existing=existing,
                reason="paid_amount_unconfirmed", status="unlinked",
            )
            finish()
            return result
        if not order_no:
            result = _store_unlinked(
                conn, refund=refund, normalized=normalized, existing=existing,
                reason="missing_identity", status="unlinked",
            )
            finish()
            return result
        candidates, ambiguity = _candidates(conn, observation, order_no)
        if ambiguity:
            result = _store_unlinked(
                conn, refund=refund, normalized=normalized, existing=existing,
                reason=ambiguity, status="unlinked",
            )
            finish()
            return result
        if not candidates:
            result = _store_unlinked(
                conn, refund=refund, normalized=normalized, existing=existing,
                reason="original_not_found", status="unlinked",
            )
            finish()
            return result
        original = candidates[0]
        if original["status"] != EventStatus.POSTED.value:
            result = _store_unlinked(
                conn, refund=refund, normalized=normalized, existing=existing,
                reason=f"original_not_posted:{original['status']}", status="unlinked",
            )
            finish()
            return result
        if original["currency"] != refund["currency"]:
            result = _store_unlinked(
                conn, refund=refund, normalized=normalized, existing=existing,
                reason="currency_mismatch", status="invalid",
            )
            finish()
            return result
        original_entry = _original_v0(conn, original["event_id"])
        if original_entry is None or original["amount_minor"] is None:
            raise PostingConflictError("已 posted 原消费缺少唯一合法 expense／annual v0")
        if original_entry["amount_minor"] != original["amount_minor"]:
            raise PostingConflictError("原消费事项与原分录金额不一致")
        allocated_before = conn.execute(
            "SELECT COALESCE(SUM(allocated_amount_minor),0) AS amount"
            " FROM refund_allocation WHERE original_event_id=?",
            (original["event_id"],),
        ).fetchone()["amount"]
        remaining = original["amount_minor"] - allocated_before
        if remaining < 0:
            raise PostingConflictError("历史累计退款已超过原实付")
        allocated = min(amount, remaining)
        excess = amount - allocated
        sealed = conn.execute(
            "SELECT status FROM period_ledger WHERE period=?"
            " AND status IN ('sealed','sealed_with_exceptions')",
            (original["origin_period"],),
        ).fetchone() is not None
        cross_period = (
            refund["origin_period"] != original["origin_period"] or sealed
            or original_entry["entry_type"] == "annual_settlement_adjustment"
        )
        adjustment_type = ("cross_period_adjustment" if cross_period
                           else "same_period_net")
        entry_id = None
        entry_intent = None
        version = 0
        if allocated > 0 and not cross_period:
            entry_intent = {
                "event_id": refund_event_id,
                "entry_type": "refund_offset",
                "amount_minor": allocated,
                "currency": refund["currency"],
                "accounting_period": refund["origin_period"],
                "origin_period": refund["origin_period"],
                "amount_status": "confirmed",
                "category_id": original["category_id"],
                "recognition_basis": refund["recognition_basis"],
                "adjustment_version": 0,
                "adjustment_of": None,
            }
            _move_event(conn, refund, EventStatus.READY.value)
            entry_id = write_entry(
                conn, event_id=refund_event_id, entry_type="refund_offset",
                category_id=original["category_id"],
                classification_status=original["classification_status"],
                registry=registry, adjustment_version=0,
                amount_minor=allocated, currency=refund["currency"],
                accounting_period=refund["origin_period"],
                origin_period=refund["origin_period"], amount_status="confirmed",
                recognition_basis=refund["recognition_basis"],
                manage_transaction=False,
            )
        elif allocated > 0:
            version = conn.execute(
                "SELECT COALESCE(MAX(adjustment_version),0)+1 AS v"
                " FROM ledger_entry WHERE event_id=?", (original["event_id"],),
            ).fetchone()["v"]
            entry_intent = {
                "event_id": original["event_id"],
                "entry_type": "cross_period_adjustment",
                "amount_minor": allocated,
                "currency": refund["currency"],
                "accounting_period": refund["origin_period"],
                "origin_period": original["origin_period"],
                "amount_status": "confirmed",
                "category_id": original["category_id"],
                "recognition_basis": refund["recognition_basis"],
                "adjustment_version": version,
                "adjustment_of": original_entry["entry_id"],
            }
            entry_id = append_adjustment(
                conn, registry, event_id=original["event_id"],
                entry_type="cross_period_adjustment", amount_minor=allocated,
                accounting_period=refund["origin_period"],
                origin_period=original["origin_period"],
                adjustment_version=version,
                adjustment_of=original_entry["entry_id"],
                category_id=original["category_id"],
                recognition_basis=refund["recognition_basis"],
                amount_status="confirmed", currency=refund["currency"],
                manage_transaction=False,
            )
            _mark_posted_without_entry(conn, refund)
        else:
            _mark_posted_without_entry(conn, refund)

        note = {
            "refund_amount_minor": amount,
            "currency": refund["currency"],
            "merchant_order_no": order_no,
            "excess_amount_minor": excess,
            "unallocated_amount_minor": 0,
            "original_entry_id": original_entry["entry_id"],
            "original_entry_type": original_entry["entry_type"],
            "original_period": original["origin_period"],
            "refund_period": refund["origin_period"],
            "sealed_original": sealed,
            "adjustment_version": version,
            "entry_intent": entry_intent,
        }
        allocation_id = existing["allocation_id"] if existing is not None else _allocation_id(refund_event_id)
        if existing is None:
            conn.execute(
                "INSERT INTO refund_allocation (allocation_id,refund_event_id,"
                " original_event_id,allocated_amount_minor,adjustment_type,note,"
                " ledger_entry_id) VALUES (?,?,?,?,?,?,?)",
                (allocation_id, refund_event_id, original["event_id"], allocated,
                 adjustment_type, json.dumps(note), entry_id),
            )
        else:
            conn.execute(
                "UPDATE refund_allocation SET original_event_id=?,"
                " allocated_amount_minor=?,adjustment_type=?,note=?,"
                " ledger_entry_id=? WHERE allocation_id=?",
                (original["event_id"], allocated, adjustment_type,
                 json.dumps(note), entry_id, allocation_id),
            )
        if excess > 0:
            _ensure_issue(
                conn, refund_event_id=refund_event_id, issue_type="refund_excess",
                origin_period=refund["origin_period"],
                resolution={"excess_amount_minor": excess},
            )
        _resolve_unlinked(
            conn, refund_event_id=refund_event_id,
            original_event_id=original["event_id"],
        )
        audit(
            conn, action="refund_allocate", result="allocated",
            event_id=refund_event_id, rule_version=registry.version,
            decision=json.dumps({
                "allocation_id": allocation_id,
                "original_event_id": original["event_id"],
                "entry_id": entry_id, "allocated_amount_minor": allocated,
                "excess_amount_minor": excess,
                "adjustment_type": adjustment_type,
            }, ensure_ascii=False),
        )
        allocation = conn.execute(
            "SELECT * FROM refund_allocation WHERE allocation_id=?",
            (allocation_id,),
        ).fetchone()
        finish()
        return _result(allocation, note, replayed=False, status="allocated")
    except Exception:
        if manage_transaction and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def allocate_pending_refunds(conn: sqlite3.Connection, registry: Registry, *,
                             refund_event_ids: list[str] | None = None,
                             manage_transaction: bool = True) -> dict:
    """批次入口：普通消费入账后重跑退款，靠分配幂等收敛。"""
    query = "SELECT event_id FROM economic_event WHERE event_type='refund'"
    params: list[str] = []
    if refund_event_ids is not None:
        if not refund_event_ids:
            return {"allocated": [], "unlinked": [], "failed": [], "l4": None}
        query += " AND event_id IN (" + ",".join("?" for _ in refund_event_ids) + ")"
        params.extend(refund_event_ids)
    query += " ORDER BY event_id"
    rows = conn.execute(query, params).fetchall()
    result = {"allocated": [], "unlinked": [], "failed": [], "l4": None}
    for row in rows:
        event_id = row["event_id"]
        try:
            if manage_transaction:
                # 保持原三参数扩展点，旧测试/调用方替换函数时仍兼容。
                allocated = allocate_refund(conn, registry, event_id)
            else:
                allocated = allocate_refund(
                    conn, registry, event_id, manage_transaction=False)
        except Exception as exc:
            if not manage_transaction:
                raise
            try:
                record_exception(
                    conn, level="L4", error_code=type(exc).__name__,
                    scope=f"event:{event_id}", blocking=True, retryable=False,
                    final_action="stop_writes_and_recover",
                )
                audit(conn, action="refund_allocate", result="l4_stop_writes",
                      event_id=event_id,
                      decision=json.dumps({"error": type(exc).__name__}))
            except Exception:
                pass
            result["l4"] = {"error_code": type(exc).__name__,
                            "event_id": event_id}
            return result
        if allocated["replayed"]:
            continue
        if allocated["status"] == "allocated":
            result["allocated"].append(event_id)
        elif allocated["status"] == "unlinked":
            result["unlinked"].append(event_id)
        else:
            result["failed"].append(event_id)
    return result


def project_period_net_for_test(conn: sqlite3.Connection, *, period: str) -> dict:
    """M5A 最小净额投影助手；不是 M5B 报告服务。"""
    gross = conn.execute(
        "SELECT COALESCE(SUM(amount_minor),0) AS amount FROM ledger_entry"
        " WHERE accounting_period=? AND entry_type='expense'", (period,),
    ).fetchone()["amount"]
    refunds = conn.execute(
        "SELECT COALESCE(SUM(a.allocated_amount_minor),0) AS amount"
        " FROM refund_allocation a JOIN ledger_entry le"
        " ON le.entry_id=a.ledger_entry_id WHERE le.accounting_period=?",
        (period,),
    ).fetchone()["amount"]
    return {
        "period": period, "gross_expense_minor": gross,
        "refund_adjustment_minor": refunds,
        "net_expense_minor": gross - refunds,
    }


def project_refund_display_for_test(
    conn: sqlite3.Connection, registry: Registry, *, refund_event_id: str,
) -> dict:
    """M5A 双配置展示映射探针；不产生报告快照或周期状态。"""
    allocation = conn.execute(
        "SELECT * FROM refund_allocation WHERE refund_event_id=?",
        (refund_event_id,),
    ).fetchone()
    if allocation is None or allocation["original_event_id"] is None:
        raise ValueError("未关联退款没有原消费展示映射")
    original = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?",
        (allocation["original_event_id"],),
    ).fetchone()
    _, normalized = _observation(conn, refund_event_id)
    cross = allocation["adjustment_type"] == "cross_period_adjustment"
    refund_type = normalized.get("refund_type")
    if registry.profile == Profile.PERSONAL:
        display = ("存钱金额区·退款栏目" if cross or refund_type == "insurance_claim"
                   else "双行冲销净结果")
    else:
        display = "跨期退款调整视图" if cross else "同周期退款净结果"
    result = {
        "display": display, "refund_type": refund_type,
        "origin_period": original["origin_period"],
        "original_event_id": original["event_id"],
    }
    if refund_type == "insurance_claim":
        result["original_medical_expense_minor"] = original["amount_minor"]
        result["original_entry_preserved"] = True
    return result
