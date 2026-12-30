"""授权工具层（M4-D）。

工具面只允许调用既有确定性服务（批次、互动包、反馈、只读状态
查询），不暴露 SQL、文件写入、适配器或直接正式入账能力
（write_entry / apply_fallbacks / re_evaluate_event 物理不可达）。
所有正式写入仍由确定性服务与状态机完成。
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable

from pydantic import BaseModel, ValidationError

from bookkeeper.domain.models import (
    AgentBatchKeyInput,
    AgentBatchRunInput,
    AgentBatchRunOutput,
    AgentBatchStatusOutput,
    AgentCoverageStatusOutput,
    AgentEmptyInput,
    AgentEventInput,
    AgentEventOutput,
    AgentFeedbackInput,
    AgentFeedbackOutput,
    AgentIssuesInput,
    AgentIssuesOutput,
    AgentPackDeliverOutput,
    InteractionPack,
)
from bookkeeper.services.helpers import audit
from bookkeeper.services.rules import Registry


class ToolError(ValueError):
    """未授权工具或非法参数（不产生任何副作用）。"""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    permission: str          # read / write
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    invoke: Callable[[sqlite3.Connection, Registry, BaseModel], Any]


def _error(name: str, field: str, code: str) -> ToolError:
    """稳定且最小的工具错误；不得拼接原始输入值或异常文本。"""
    return ToolError(f"工具错误: {name}: {field}: {code}")


def _require_batch(conn, name: str, batch_key: str) -> None:
    row = conn.execute("SELECT 1 FROM batch WHERE batch_key=?",
                       (batch_key,)).fetchone()
    if row is None:
        raise _error(name, "batch_key", "batch_not_found")


def _run_or_resume(conn, registry, payload):
    from bookkeeper.services.batch import run_batch
    return run_batch(conn, payload.batch_key, registry,
                     trigger_type=payload.trigger_type,
                     target_period=payload.target_period)


def _pack_preview(conn, registry, payload):
    from bookkeeper.services.interaction import build_interaction_pack
    _require_batch(conn, "pack_preview", payload.batch_key)
    return build_interaction_pack(conn, batch_key=payload.batch_key,
                                  registry=registry)


def _pack_deliver(conn, registry, payload):
    from bookkeeper.services.interaction import deliver_interaction_pack
    _require_batch(conn, "pack_deliver", payload.batch_key)
    return deliver_interaction_pack(conn, batch_key=payload.batch_key,
                                    registry=registry)


def _feedback_submit(conn, registry, payload):
    from bookkeeper.services.interaction import submit_feedback
    _require_batch(conn, "feedback_submit", payload.batch_key)
    # 全部回答先验完毕再进入服务，混合合法/非法也不得产生部分副作用。
    for answer in payload.answers:
        related = conn.execute(
            "SELECT 1 FROM audit_record WHERE action='deliver_issue'"
            " AND batch_id=? AND issue_id=?",
            (payload.batch_key, answer.issue_id)).fetchone()
        if related is None:
            raise _error("feedback_submit", "answers.issue_id",
                         "issue_not_in_batch")
    return submit_feedback(
        conn, registry, batch_key=payload.batch_key,
        feedback_batch_id=payload.feedback_batch_id,
        answers=[a.model_dump() for a in payload.answers])


def _batch_status(conn, registry, payload):
    row = conn.execute(
        "SELECT batch_key, trigger_type, current_stage, checkpoint, result,"
        " finished_at FROM batch WHERE batch_key=?",
        (payload.batch_key,)).fetchone()
    if row is None:
        raise _error("batch_status", "batch_key", "batch_not_found")
    result = dict(row)
    result["checkpoint"] = json.loads(result["checkpoint"] or "{}")
    return result


def _event_show(conn, registry, payload):
    row = conn.execute(
        "SELECT event_id, event_type, business_time, amount_minor,"
        " currency, amount_status, consumption_kind, match_status,"
        " duplicate_status, classification_status, category_id, status,"
        " origin_period FROM economic_event WHERE event_id=?",
        (payload.event_id,)).fetchone()
    if row is None:
        raise _error("event_show", "event_id", "event_not_found")
    return dict(row)


def _issues_list(conn, registry, payload):
    if payload.status:
        rows = conn.execute(
            "SELECT issue_id, issue_type, scope, status, attempt_count,"
            " no_progress_count, origin_period, version FROM issue"
            " WHERE status=? ORDER BY issue_id",
            (payload.status,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT issue_id, issue_type, scope, status, attempt_count,"
            " no_progress_count, origin_period, version FROM issue"
            " ORDER BY issue_id").fetchall()
    return [dict(r) for r in rows]


def _coverage_status(conn, registry, payload):
    cursors = [dict(r) for r in conn.execute(
        "SELECT source_id, account_id, capture_cursor, validated_cursor"
        " FROM source_cursor ORDER BY source_id, account_id").fetchall()]
    gaps = [dict(r) for r in conn.execute(
        "SELECT gap_id, source_id, account_id, range_start, range_end,"
        " reason, status FROM coverage_gap ORDER BY gap_id").fetchall()]
    contracts = [dict(r) for r in conn.execute(
        "SELECT source_id, account_id, profile, coverage_status, version"
        " FROM source_coverage_contract WHERE superseded_at IS NULL"
        " ORDER BY source_id").fetchall()]
    return {"cursors": cursors, "gaps": gaps, "contracts": contracts}


TOOLS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        ToolSpec("batch_run_or_resume", "write", AgentBatchRunInput,
                 AgentBatchRunOutput, _run_or_resume),
        ToolSpec("pack_preview", "read", AgentBatchKeyInput,
                 InteractionPack, _pack_preview),
        ToolSpec("pack_deliver", "write", AgentBatchKeyInput,
                 AgentPackDeliverOutput, _pack_deliver),
        ToolSpec("feedback_submit", "write", AgentFeedbackInput,
                 AgentFeedbackOutput, _feedback_submit),
        ToolSpec("batch_status", "read", AgentBatchKeyInput,
                 AgentBatchStatusOutput, _batch_status),
        ToolSpec("event_show", "read", AgentEventInput,
                 AgentEventOutput, _event_show),
        ToolSpec("issues_list", "read", AgentIssuesInput,
                 AgentIssuesOutput, _issues_list),
        ToolSpec("coverage_status", "read", AgentEmptyInput,
                 AgentCoverageStatusOutput, _coverage_status),
    )
}


def _validation_error(name: str, exc: ValidationError) -> ToolError:
    details = []
    for error in exc.errors():
        path = ".".join(str(part) for part in error["loc"]) or "<root>"
        details.append(f"{path}:{error['type']}")
    return ToolError(f"非法工具参数: {name}: {';'.join(details)}")


def call_tool(conn: sqlite3.Connection, registry: Registry,
              name: str, args: dict | None = None) -> Any:
    """经授权守卫调用工具。未授权工具/非法参数 → ToolError（无副作用）。"""
    if not isinstance(name, str):
        raise ToolError(
            f"未授权工具: 期望字符串，实际 {type(name).__name__}")
    spec = TOOLS.get(name)
    if spec is None:
        raise ToolError(f"未授权工具: {name}")
    if args is not None and not isinstance(args, Mapping):
        raise ToolError(f"非法工具参数: {name}: 参数必须为 mapping")
    try:
        payload = spec.input_model.model_validate(args or {})
    except ValidationError as exc:
        raise _validation_error(name, exc) from None
    result = spec.invoke(conn, registry, payload)
    # 输出合同错误属于实现/合同缺陷，不得伪装成用户参数 ToolError。
    spec.output_model.model_validate(result)
    audit(conn, action="agent_tool", result=f"{name}:ok",
          actor="agent_tool",
          decision=json.dumps({"tool": name,
                               "permission": spec.permission},
                              ensure_ascii=False))
    return result
