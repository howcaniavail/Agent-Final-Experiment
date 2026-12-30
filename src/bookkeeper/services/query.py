"""外部查询持久化与恢复（M2）。

状态机（spec/state_machines.yaml external_query）：
prepared → submitting → submitted → answered
submitting → submission_unknown；等待态 → expired / failed

铁律：非幂等查询不得盲目重新 ask；answered 只在原始回答证据
保存成功后进入；状态更新一律 local_uuid+status+version 条件更新。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

from bookkeeper.adapters.base import (
    AdapterError,
    PaymentQueryAdapter,
    QueryIntent,
    QueryReference,
)
from bookkeeper.domain.enums import QueryStatus
from bookkeeper.domain.timeutil import iso, now
from bookkeeper.services.helpers import audit, fault_inject, new_id

MAX_GET_ANSWER_ATTEMPTS = 5
GET_ANSWER_DEADLINE_HOURS = 24


def _request_hash(source_id: str, account_id: str,
                  range_start: str, range_end: str) -> str:
    return hashlib.sha256(
        f"{source_id}|{account_id}|{range_start}|{range_end}".encode()
    ).hexdigest()


def _cond_update(conn: sqlite3.Connection, local_uuid: str,
                 from_status: str, sets: dict,
                 query_id_guard: bool = False) -> bool:
    """CAS 条件更新（M2-006）：WHERE 同时携带 status 与当前 version，
    query_id 写入额外要求 query_id IS NULL。影响行数为 0 → False，
    调用方必须按当前库内状态重估，不得继续执行旧计划。"""
    row = conn.execute(
        "SELECT version FROM external_query WHERE local_uuid=?",
        (local_uuid,),
    ).fetchone()
    if row is None:
        return False
    current_version = row["version"]
    sets = dict(sets)
    sets["version"] = current_version + 1
    sets["updated_at"] = iso(now())
    cols = ", ".join(f"{k}=?" for k in sets)
    where = " WHERE local_uuid=? AND status=? AND version=?"
    params = list(sets.values()) + [local_uuid, from_status,
                                    current_version]
    if query_id_guard:
        where += " AND query_id IS NULL"
    cur = conn.execute(
        f"UPDATE external_query SET {cols}{where}", params)
    return cur.rowcount == 1


def prepare_query(
    conn: sqlite3.Connection,
    *,
    capture_id: str,
    batch_key: str,
    source_id: str,
    account_id: str,
    range_start: str,
    range_end: str,
) -> str:
    """持久化查询意图（prepared）。

    复用优先级（M2-003）：
    1. 同来源账户同区间的未完结查询（submitted/submission_unknown）
       → 续用，不重新 ask；
    2. 同区间的终态查询（failed/expired）→ 返回该记录，由调用方
       走补证/人工路径，不得据此创建新 ask；
    3. 每账户每批次唯一，重复调用复用；
    4. 全新区间才创建新意图（计划批次的常规采集为既有授权）。
    """
    active = conn.execute(
        "SELECT local_uuid FROM external_query"
        " WHERE source_id=? AND account_id=? AND range_start=?"
        " AND range_end=? AND status IN ('submitted','submission_unknown')",
        (source_id, account_id, range_start, range_end),
    ).fetchone()
    if active:
        audit(conn, action="prepare_query", result="reuse_active_query",
              decision=json.dumps({"local_uuid": active["local_uuid"]}))
        return active["local_uuid"]
    terminal = conn.execute(
        "SELECT local_uuid FROM external_query"
        " WHERE source_id=? AND account_id=? AND range_start=?"
        " AND range_end=? AND status IN ('failed','expired')",
        (source_id, account_id, range_start, range_end),
    ).fetchone()
    if terminal:
        # 终态查询保留为历史；调用方识别后转人工，不得重新 ask
        audit(conn, action="prepare_query",
              result="terminal_query_found_no_reask",
              decision=json.dumps({"local_uuid": terminal["local_uuid"]}))
        return terminal["local_uuid"]
    existing = conn.execute(
        "SELECT local_uuid FROM external_query"
        " WHERE batch_key=? AND source_id=? AND account_id=?",
        (batch_key, source_id, account_id),
    ).fetchone()
    if existing:
        return existing["local_uuid"]
    local_uuid = new_id("qry")
    conn.execute(
        "INSERT INTO external_query (local_uuid, capture_id, batch_key,"
        " source_id, account_id, range_start, range_end, request_hash,"
        " status, query_id, get_answer_attempts, first_submitted_at,"
        " last_attempt_at, deadline, last_error, evidence_id, version,"
        " created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,NULL,0,NULL,NULL,NULL,NULL,NULL,0,?,?)",
        (local_uuid, capture_id, batch_key, source_id, account_id,
         range_start, range_end,
         _request_hash(source_id, account_id, range_start, range_end),
         QueryStatus.PREPARED.value,
         iso(now()), iso(now())),
    )
    audit(conn, action="prepare_query", result="prepared",
          decision=json.dumps({"local_uuid": local_uuid,
                               "capture_id": capture_id}))
    return local_uuid


def submit_query(
    conn: sqlite3.Connection,
    adapter: PaymentQueryAdapter,
    local_uuid: str,
) -> str:
    """提交查询。崩溃/超时按 submission_certainty 落相应状态。"""
    q = conn.execute(
        "SELECT * FROM external_query WHERE local_uuid=?", (local_uuid,)
    ).fetchone()
    if q["status"] != QueryStatus.PREPARED.value:
        return q["status"]  # 已提交过：不重复 ask
    if not _cond_update(conn, local_uuid, QueryStatus.PREPARED.value,
                        {"status": QueryStatus.SUBMITTING.value}):
        return conn.execute(
            "SELECT status FROM external_query WHERE local_uuid=?",
            (local_uuid,)).fetchone()["status"]

    intent = QueryIntent(
        source_id=q["source_id"], account_id=q["account_id"],
        batch_key=q["batch_key"], range_start=q["range_start"],
        range_end=q["range_end"], local_uuid=local_uuid,
        request_hash=q["request_hash"],
    )
    try:
        receipt = adapter.submit(intent)
    except AdapterError as exc:
        new_status = (
            QueryStatus.SUBMISSION_UNKNOWN.value
            if exc.submission_certainty == "unknown"
            else QueryStatus.FAILED.value
        )
        _cond_update(conn, local_uuid, QueryStatus.SUBMITTING.value,
                     {"status": new_status, "last_error": str(exc)})
        audit(conn, action="submit_query", result=new_status,
              decision=json.dumps({"local_uuid": local_uuid}))
        return new_status
    # query_id 只允许 NULL→值 一次写入（query_id IS NULL 条件守护）
    ok = _cond_update(conn, local_uuid, QueryStatus.SUBMITTING.value, {
        "status": QueryStatus.SUBMITTED.value,
        "query_id": receipt.query_id,
        "first_submitted_at": iso(now()),
    }, query_id_guard=True)
    if not ok:
        raise AdapterError(
            "query_id 已存在或并发冲突", retryable=False,
            failure_scope="batch")
    audit(conn, action="submit_query", result="submitted",
          decision=json.dumps({"local_uuid": local_uuid,
                               "query_id": receipt.query_id}))
    return QueryStatus.SUBMITTED.value


def get_answer(
    conn: sqlite3.Connection,
    adapter: PaymentQueryAdapter,
    local_uuid: str,
    save_evidence,
) -> tuple[str, object | None]:
    """取原 query_id 答案。次数调用前持久化；answered 只在证据
    保存成功后进入。save_evidence(raw) 由采集链路提供。"""
    q = conn.execute(
        "SELECT * FROM external_query WHERE local_uuid=?", (local_uuid,)
    ).fetchone()
    if q["status"] == QueryStatus.ANSWERED.value:
        return q["status"], None
    if q["status"] != QueryStatus.SUBMITTED.value:
        return q["status"], None
    # 期限判断：首次提交超过 24 小时即过期（M2-003）
    if q["first_submitted_at"]:
        from datetime import timedelta
        from bookkeeper.domain.timeutil import parse
        if now() > parse(q["first_submitted_at"]) + timedelta(
                hours=GET_ANSWER_DEADLINE_HOURS):
            _cond_update(conn, local_uuid, QueryStatus.SUBMITTED.value,
                         {"status": QueryStatus.EXPIRED.value,
                          "last_error": "get_answer_deadline_exceeded"})
            return QueryStatus.EXPIRED.value, None
    if q["get_answer_attempts"] >= MAX_GET_ANSWER_ATTEMPTS:
        _cond_update(conn, local_uuid, QueryStatus.SUBMITTED.value,
                     {"status": QueryStatus.EXPIRED.value})
        return QueryStatus.EXPIRED.value, None
    # 取答次数调用前持久化（崩溃不重置计数）
    _cond_update(conn, local_uuid, QueryStatus.SUBMITTED.value, {
        "get_answer_attempts": q["get_answer_attempts"] + 1,
        "last_attempt_at": iso(now()),
    })
    ref = QueryReference(local_uuid=local_uuid, query_id=q["query_id"])
    try:
        raw = adapter.get_answer(ref)
    except AdapterError as exc:
        audit(conn, action="get_answer", result=f"error:{exc}",
              decision=json.dumps({"local_uuid": local_uuid}))
        if not exc.retryable:
            # 非可重试异常不继续轮询（M2-003）
            _cond_update(conn, local_uuid, QueryStatus.SUBMITTED.value,
                         {"status": QueryStatus.FAILED.value,
                          "last_error": str(exc)})
            return QueryStatus.FAILED.value, None
        return QueryStatus.SUBMITTED.value, None
    evidence_id = save_evidence(raw)
    # 崩溃窗口（M2-004）：证据保存成功后、answered 前的注入点；
    # 恢复时 save_evidence 按 capture_id 复用已保存证据，不调适配器
    fault_inject("after_evidence_before_answered")
    # 证据保存成功后才进入 answered
    _cond_update(conn, local_uuid, QueryStatus.SUBMITTED.value, {
        "status": QueryStatus.ANSWERED.value,
        "evidence_id": evidence_id,
    })
    audit(conn, action="get_answer", result="answered",
          evidence_id=evidence_id)
    return QueryStatus.ANSWERED.value, raw


def mark_answered(conn: sqlite3.Connection, local_uuid: str,
                  evidence_id: str) -> bool:
    """证据已存在（崩溃恢复）时直接标记 answered，不调用适配器。"""
    ok = _cond_update(conn, local_uuid, QueryStatus.SUBMITTED.value, {
        "status": QueryStatus.ANSWERED.value,
        "evidence_id": evidence_id,
    })
    if ok:
        audit(conn, action="get_answer", result="answered_recovered",
              evidence_id=evidence_id)
    return ok


def recover_submission(
    conn: sqlite3.Connection,
    adapter: PaymentQueryAdapter,
    local_uuid: str,
) -> str:
    """submission_unknown 恢复：优先本地 UUID 找原查询；
    上游无法找回时不重新 ask，转 failed（截图/人工路径由问题流程承接）。"""
    q = conn.execute(
        "SELECT * FROM external_query WHERE local_uuid=?", (local_uuid,)
    ).fetchone()
    if q["status"] != QueryStatus.SUBMISSION_UNKNOWN.value:
        return q["status"]
    ref = adapter.recover_by_local_uuid(local_uuid)
    if ref is not None:
        _cond_update(conn, local_uuid, QueryStatus.SUBMISSION_UNKNOWN.value,
                     {"status": QueryStatus.SUBMITTED.value,
                      "query_id": ref.query_id})
        audit(conn, action="recover_submission", result="recovered",
              decision=json.dumps({"local_uuid": local_uuid}))
        return QueryStatus.SUBMITTED.value
    _cond_update(conn, local_uuid, QueryStatus.SUBMISSION_UNKNOWN.value,
                 {"status": QueryStatus.FAILED.value,
                  "last_error": "unrecoverable_submission"})
    audit(conn, action="recover_submission",
          result="unrecoverable_no_reask",
          decision=json.dumps({"local_uuid": local_uuid}))
    return QueryStatus.FAILED.value
