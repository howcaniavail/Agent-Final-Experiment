"""正式入账（M1；M4-B 异常分层）。

约束（工作流 v2.0 §10.1）：每事项独立事务；posting_key 唯一约束；
崩溃后重放按 posting_key 复用；审计与入账事务一致。
posting_key = event_id + entry_type + accounting_period + adjustment_version

M1-003：write_entry 不自动解除 blocked；兜底的状态变更由
interaction.apply_fallbacks 在同一事务内完成。
M4-B：BusinessReject（业务门禁，事项级隔离）与 PostingConflictError
（账本幂等冲突，L4 停写）分层；两者均子类化 ValueError。
"""
from __future__ import annotations

import json
import sqlite3

from bookkeeper.domain.enums import EventStatus
from bookkeeper.domain.timeutil import iso, now
from bookkeeper.services.helpers import (
    audit,
    fault_inject,
    new_id,
    record_exception,
)
from bookkeeper.services.rules import Registry
from bookkeeper.state.machines import transition


class BusinessReject(ValueError):
    """业务门禁不满足（事项级）：金额未知、状态非 ready、门槛未满足。
    其他事项继续入账。"""


class PostingConflictError(ValueError):
    """账务幂等冲突（L4）：同一 posting_key 已有分录，但当前意图与其
    类目/暂记状态不一致。停止本批后续正式写入，批次转 failed。"""


def write_entry(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    entry_type: str,
    category_id: str | None = None,
    classification_status: str | None = None,
    registry: Registry | None = None,
    adjustment_version: int = 0,
    adjustment_of: str | None = None,
    amount_minor: int | None = None,
    currency: str | None = None,
    accounting_period: str | None = None,
    origin_period: str | None = None,
    amount_status: str | None = None,
    recognition_basis: str | None = None,
    manage_transaction: bool = True,
) -> str | None:
    """写入正式分录（幂等）。已存在相同 posting_key 时复用原分录。

    manage_transaction=False 时由调用方负责事务边界（兜底事务）。
    """
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event_id,)
    ).fetchone()
    if event is None:
        raise BusinessReject(f"事项不存在: {event_id}")
    if event["event_type"] == "refund" and entry_type == "expense":
        raise BusinessReject(f"退款事项不得写入 expense 分录: {event_id}")
    if event["amount_minor"] is None and amount_minor is None:
        # unknown 金额不得生成分录（ANNUAL-003）
        raise BusinessReject(f"金额未知，不得生成分录: {event_id}")

    period = accounting_period or event["origin_period"]
    original_period = origin_period or event["origin_period"]
    intended_amount = amount_minor
    if intended_amount is None:
        intended_amount = (0 if entry_type == "reclass_adjustment"
                           else event["amount_minor"])
    intent = {
        "event_id": event_id,
        "entry_type": entry_type,
        "amount_minor": intended_amount,
        "currency": currency or event["currency"],
        "accounting_period": period,
        "origin_period": original_period,
        "amount_status": amount_status or event["amount_status"],
        "category_id": (category_id if category_id is not None
                        else event["category_id"]),
        "recognition_basis": (recognition_basis if recognition_basis is not None
                              else event["recognition_basis"]),
        "adjustment_version": adjustment_version,
        "adjustment_of": adjustment_of,
    }
    posting_key = f"{event_id}:{entry_type}:{period}:{adjustment_version}"
    existing = conn.execute(
        "SELECT * FROM ledger_entry WHERE posting_key=?",
        (posting_key,),
    ).fetchone()
    if existing:
        # 完整意图重放校验（M5A）：任何实质差异均为 L4，不用事项的
        # 当前分类覆盖原分录，也不因 posting_key 相同就静默复用。
        conflicts = {
            key: {"expected": value, "actual": existing[key]}
            for key, value in intent.items()
            if key in existing.keys() and existing[key] != value
        }
        if conflicts:
            raise PostingConflictError(
                f"重放意图与已存在分录不一致: {event_id} "
                + json.dumps(conflicts, ensure_ascii=False, sort_keys=True)
            )
        audit(conn, action="post", result="replayed_reuse",
              event_id=event_id,
              decision=json.dumps({"posting_key": posting_key}))
        return existing["entry_id"]

    # 原始分录（version=0）：事项必须处于 ready_to_post 且门槛满足；
    # 调整分录（version>0）作用于已入账事项，不改变事项状态
    if adjustment_version == 0:
        gate = bool(
            event["personal_consumption_confirmed"]
            and event["paid_amount_confirmed"]
            and event["duplicate_status"] == "confirmed_not_duplicate"
        )
        if event["status"] != EventStatus.READY.value:
            raise BusinessReject(
                f"事项状态不允许入账: {event_id} status={event['status']}"
            )
        transition("economic_event", EventStatus.READY.value,
                   EventStatus.POSTED.value,
                   context={"posting_gate": gate})

    rule_version = registry.version if registry else "unknown"
    if manage_transaction:
        conn.execute("BEGIN")
    try:
        entry_id = new_id("ent")
        conn.execute(
            "INSERT INTO ledger_entry (entry_id, event_id, entry_type,"
            " amount_minor, currency, accounting_period, posted_at,"
            " amount_status, rule_version, adjustment_version,"
            " adjustment_of, posting_key, origin_period, category_id,"
            " recognition_basis) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                entry_id, event_id, entry_type, intent["amount_minor"],
                intent["currency"], period, iso(now()),
                intent["amount_status"], rule_version, adjustment_version,
                adjustment_of, posting_key, original_period,
                intent["category_id"], intent["recognition_basis"],
            ),
        )
        if adjustment_version == 0:
            conn.execute(
                "UPDATE economic_event SET status=?,"
                " category_id=COALESCE(?, category_id),"
                " classification_status=COALESCE(?, classification_status)"
                " WHERE event_id=?",
                (EventStatus.POSTED.value, category_id,
                 classification_status, event_id),
            )
        audit(conn, action="post", result="created", event_id=event_id,
              rule_version=rule_version,
              decision=json.dumps({"posting_key": posting_key,
                                   "entry_type": entry_type}))
        if manage_transaction:
            conn.execute("COMMIT")
    except Exception:
        if manage_transaction:
            conn.execute("ROLLBACK")
        raise
    if manage_transaction:
        # 崩溃窗口：分录提交后、批次检查点更新前（CRASH-004 注入点）
        fault_inject("after_entry_commit")
    return entry_id


def post_ready_events(
    conn: sqlite3.Connection, registry: Registry, *,
    event_ids: list[str] | None = None, manage_transaction: bool = True
) -> dict:
    """对 ready_to_post 事项执行入账；业务拒绝只影响本事项。

    M1-003：存在未决分类问题的事项不由普通入账抢先处理（等待
    互动解决或分类兜底）。
    M4-B：BusinessReject 事项级隔离继续；L4（账本冲突/数据库/审计）
    停止本批后续正式写入并以 l4 字段上报批次层。
    """
    query = (
        "SELECT e.event_id FROM economic_event e"
        " WHERE e.status=? AND e.event_type='consumption' AND NOT EXISTS ("
        "   SELECT 1 FROM issue i"
        "   WHERE i.scope='event:'||e.event_id"
        "   AND i.issue_type='classification'"
        "   AND i.status IN ('open','pending','answered'))")
    params: list[str] = [EventStatus.READY.value]
    if event_ids is not None:
        if not event_ids:
            return {"posted": [], "failed": [], "l4": None}
        query += " AND e.event_id IN (" + ",".join("?" for _ in event_ids) + ")"
        params.extend(event_ids)
    query += " ORDER BY e.event_id"
    rows = conn.execute(query, params).fetchall()
    posted, failed = [], []
    for r in rows:
        event_id = r["event_id"]
        event = conn.execute(
            "SELECT * FROM economic_event WHERE event_id=?", (event_id,)
        ).fetchone()
        gate = bool(
            event["personal_consumption_confirmed"]
            and event["paid_amount_confirmed"]
            and event["duplicate_status"] == "confirmed_not_duplicate"
        )
        if not gate:
            continue  # 门槛未过不入账（分类不明不属于门槛，可兜底）
        try:
            write_entry(conn, event_id=event_id, entry_type="expense",
                        registry=registry, manage_transaction=manage_transaction)
            posted.append(event_id)
        except BusinessReject as exc:
            audit(conn, action="post", result=f"failed:{type(exc).__name__}",
                  event_id=event_id)
            failed.append(event_id)
        except Exception as exc:  # L4 账务完整性异常：停写并上报批次层
            if not manage_transaction:
                raise
            try:
                record_exception(
                    conn, level="L4", error_code=type(exc).__name__,
                    scope=f"event:{event_id}", blocking=True, retryable=False,
                    final_action="stop_writes_and_recover")
                audit(conn, action="post", result="l4_stop_writes",
                      event_id=event_id,
                      decision=json.dumps({"error": type(exc).__name__},
                                          ensure_ascii=False))
            except Exception:
                # 保护性记录不可用不得二次抛出并掩盖原始 L4。
                pass
            return {"posted": posted, "failed": failed,
                    "l4": {"error_code": type(exc).__name__,
                           "event_id": event_id}}
    return {"posted": posted, "failed": failed, "l4": None}
