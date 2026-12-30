"""公共助手：ID 生成、审计写入、故障注入钩子。"""
from __future__ import annotations

import os
import sqlite3
import uuid

from bookkeeper.domain.timeutil import iso, now


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def audit(
    conn: sqlite3.Connection,
    action: str,
    result: str,
    actor: str = "workflow_engine",
    batch_id: str | None = None,
    event_id: str | None = None,
    issue_id: str | None = None,
    evidence_id: str | None = None,
    rule_version: str | None = None,
    decision: str | None = None,
) -> str:
    """追加式审计记录。只记 ID/哈希/定位，不复制账单全文。"""
    audit_id = new_id("aud")
    conn.execute(
        "INSERT INTO audit_record (audit_id, batch_id, event_id, issue_id,"
        " evidence_id, actor, action, rule_version, decision, result, timestamp)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (audit_id, batch_id, event_id, issue_id, evidence_id, actor,
         action, rule_version, decision, result, iso(now())),
    )
    return audit_id


def fault_inject(point: str) -> None:
    """故障注入钩子：仅当环境变量命中时生效，用于崩溃恢复测试。
    生产路径不得设置 BOOKKEEPER_FAULT_AT。"""
    if os.environ.get("BOOKKEEPER_FAULT_AT") == point:
        os._exit(1)  # 模拟进程崩溃，不做任何清理


def record_exception(
    conn: sqlite3.Connection,
    *,
    level: str,
    error_code: str,
    scope: str,
    blocking: bool,
    retryable: bool,
    final_action: str,
) -> str:
    """统一异常登记（M4-B）。L4/L5 由调用方保证先回滚业务写入。"""
    exception_id = new_id("exc")
    conn.execute(
        "INSERT INTO exception_record (exception_id, level, error_code,"
        " scope, blocking, retryable, final_action, created_at)"
        " VALUES (?,?,?,?,?,?,?,datetime('now'))",
        (exception_id, level, error_code, scope, int(blocking),
         int(retryable), final_action),
    )
    return exception_id
