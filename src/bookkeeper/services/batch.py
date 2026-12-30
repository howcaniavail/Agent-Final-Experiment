"""批次生命周期（M1；M4-A 接入互动包投递与时间基准）。

确定性批次键：重放相同触发复用原批次，不重新创建（CONC-001）。
崩溃恢复（M1-002）：按当前 current_stage 从适当阶段恢复，
posting 阶段先按 posting_key 复用已提交分录（由 write_entry 幂等
保证），不得从中间阶段强行回到 collecting。
检查点在数据库提交后才更新。
M4-A：批次创建时持久化 checkpoint.target_period（分区依据）与
checkpoint.as_of_at（宽限计算基准），重放只读；processing 阶段先持久化
processing_before_event_ids，再据此计算 created_event_ids（"本批相关"依据）。
"""
from __future__ import annotations

import json
import sqlite3

from bookkeeper.domain.enums import BatchStatus, EventStatus, IssueStatus
from bookkeeper.domain.timeutil import iso, now
from bookkeeper.services.classify import classify_events
from bookkeeper.services.context import RunContext
from bookkeeper.services.helpers import audit
from bookkeeper.services.interaction import (
    apply_fallbacks,
    deliver_interaction_pack,
)
from bookkeeper.services.posting import post_ready_events, write_entry
from bookkeeper.services.reconcile import process_observations
from bookkeeper.services.refunds import allocate_pending_refunds
from bookkeeper.services.rules import Registry, registry_for_batch
from bookkeeper.state.machines import transition

# 可执行阶段的有序流水线；恢复时从当前阶段继续，不回退
PIPELINE = [
    BatchStatus.COLLECTING.value,
    BatchStatus.PROCESSING.value,
    BatchStatus.RECONCILING.value,
    BatchStatus.READY_TO_POST.value,
    BatchStatus.POSTING.value,
]
TERMINAL = (
    BatchStatus.COMPLETED.value,
    BatchStatus.COMPLETED_WITH_OPEN_ISSUES.value,
)


def get_or_create_batch(
    conn: sqlite3.Connection,
    batch_key: str,
    trigger_type: str,
    target_period: str | None = None,
) -> tuple[str, bool]:
    """返回 (batch_key, 是否新建)。重复触发/并发创建复用原批次。

    新建时持久化 checkpoint.target_period（互动包分区依据）与
    checkpoint.as_of_at（宽限计算基准）；重放只读，不用墙上时间重算。
    """
    cur = conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
    ).fetchone()
    if cur is None:
        checkpoint = {
            "target_period": target_period or iso(now())[:7],
            "as_of_at": iso(now()),
        }
        conn.execute(
            "INSERT INTO batch (batch_key, trigger_type, current_stage,"
            " checkpoint, platform_status, result, finished_at)"
            " VALUES (?,?,?,?,NULL,NULL,NULL)",
            (batch_key, trigger_type, BatchStatus.CREATED.value,
             json.dumps(checkpoint, ensure_ascii=False)),
        )
        audit(conn, action="batch", result="created", batch_id=batch_key)
        return batch_key, True
    checkpoint = json.loads(cur["checkpoint"] or "{}")
    if (target_period and checkpoint.get("target_period")
            and checkpoint["target_period"] != target_period):
        # 重放复用原批次：持久化的时间基准优先，不重算（M4-A）
        audit(conn, action="batch", result="target_period_mismatch_ignored",
              batch_id=batch_key,
              decision=json.dumps(
                  {"persisted": checkpoint["target_period"],
                   "passed": target_period}, ensure_ascii=False))
    else:
        audit(conn, action="batch", result="reused", batch_id=batch_key)
    return batch_key, False


def _set_stage(conn: sqlite3.Connection, batch_key: str,
               target: str, checkpoint: dict) -> None:
    row = conn.execute(
        "SELECT current_stage, checkpoint FROM batch WHERE batch_key=?",
        (batch_key,),
    ).fetchone()
    transition("batch", row["current_stage"], target)
    # 合并而非覆盖：创建时持久化的 target_period/as_of_at 等
    # 时间基准与 created_event_ids 不得被阶段推进清空（M4-A）
    existing = json.loads(row["checkpoint"] or "{}")
    merged = {**existing, **checkpoint}
    conn.execute(
        "UPDATE batch SET current_stage=?, checkpoint=? WHERE batch_key=?",
        (target, json.dumps(merged, ensure_ascii=False), batch_key),
    )


def _should_await_feedback(conn: sqlite3.Connection, batch_key: str) -> bool:
    """awaiting_feedback 窄条件（M4-C，M4 实施设计 0.10 §12.1）：

    ① 全局无 ready_to_post 事项（确定事项先入账原则下没有可入账的）；
    ② 持久化到期集合为空（有兜底待执行则先进 posting）；
    ③ 本批新建事项中存在 blocked 且带活跃问题的（进展必须等用户）。
    L4/L5 在 posting 阶段另行短路为 failed，不经此路径。
    """
    ready = conn.execute(
        "SELECT COUNT(*) c FROM economic_event WHERE status=?",
        (EventStatus.READY.value,),
    ).fetchone()["c"]
    if ready > 0:
        return False
    checkpoint = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
    ).fetchone()["checkpoint"] or "{}")
    if checkpoint.get("fallback_due_issue_ids"):
        return False
    created = checkpoint.get("created_event_ids", [])
    if not created:
        return False
    placeholders = ",".join("?" for _ in created)
    blocked = conn.execute(
        f"SELECT COUNT(*) c FROM economic_event e WHERE e.event_id IN"
        f" ({placeholders}) AND e.status=?"
        f" AND EXISTS (SELECT 1 FROM issue i"
        f"  WHERE i.scope='event:'||e.event_id"
        f"  AND i.issue_type NOT IN ('refund_unlinked','refund_excess')"
        f"  AND i.status IN ('open','pending'))",
        (*created, EventStatus.BLOCKED.value),
    ).fetchone()["c"]
    return blocked > 0


def _fail_batch_l4(conn: sqlite3.Connection, batch_key: str,
                   summary: dict, l4: dict) -> None:
    """L4 停写：批次转 failed（可恢复），不写 finished_at。"""
    row = conn.execute(
        "SELECT current_stage, checkpoint FROM batch WHERE batch_key=?",
        (batch_key,),
    ).fetchone()
    transition("batch", row["current_stage"], BatchStatus.FAILED.value)
    checkpoint = json.loads(row["checkpoint"] or "{}")
    checkpoint["resume_stage"] = BatchStatus.POSTING.value
    checkpoint["l4"] = l4
    conn.execute(
        "UPDATE batch SET current_stage=?, checkpoint=?, result=?,"
        " finished_at=NULL WHERE batch_key=?",
        (BatchStatus.FAILED.value,
         json.dumps(checkpoint, ensure_ascii=False), "failed", batch_key),
    )
    summary["result"] = "failed"
    summary["l4"] = l4
    audit(conn, action="batch", result="failed_l4", batch_id=batch_key,
          decision=json.dumps(l4, ensure_ascii=False))


def run_batch(
    conn: sqlite3.Connection,
    batch_key: str,
    registry: Registry,
    trigger_type: str = "weekly",
    context: RunContext | None = None,
    collect_until: str | None = None,
    target_period: str | None = None,
) -> dict:
    """执行批次主流程，支持检查点恢复。

    context=None（或 context.sources 为空）时保持 M1 合成闭环；
    提供 RunContext 时 collecting 阶段执行真实采集链路（M2）。
    target_period 仅在批次新建时生效，缺省取 collect_until 的 YYYY-MM；
    重放复用持久化值（M4-A）。
    """
    if trigger_type == "initialization":
        raise ValueError("initialization batch 不得进入普通 run_batch")
    persisted = conn.execute(
        "SELECT trigger_type FROM batch WHERE batch_key=?", (batch_key,),
    ).fetchone()
    if persisted is not None and persisted["trigger_type"] == "initialization":
        raise ValueError("initialization batch 不得进入普通 run_batch")
    effective_target_period = target_period or (
        collect_until[:7] if collect_until else None)
    get_or_create_batch(
        conn, batch_key, trigger_type, effective_target_period)
    summary: dict = {"batch_key": batch_key}

    row = conn.execute(
        "SELECT current_stage, checkpoint FROM batch WHERE batch_key=?",
        (batch_key,),
    ).fetchone()
    stage = row["current_stage"]

    replay = stage in TERMINAL
    registry = registry_for_batch(
        conn, registry, batch_key=batch_key, freeze=not replay)
    summary["replay"] = replay
    summary["resumed_from"] = None if stage == BatchStatus.CREATED.value else stage

    if replay:
        # 已结束批次的重放：各步骤幂等重跑，不改变阶段
        start_index = 0
    elif stage == BatchStatus.FAILED.value:
        # 失败恢复：回到检查点记录的阶段（M1 默认 processing）
        resume = json.loads(row["checkpoint"] or "{}").get(
            "resume_stage", BatchStatus.PROCESSING.value)
        transition("batch", stage, resume)
        _set_stage(conn, batch_key, resume, {})
        stage = resume
        start_index = PIPELINE.index(stage)
    elif stage == BatchStatus.AWAITING_FEEDBACK.value:
        # 反馈恢复（M4-C）：显式回到 processing 续跑，不重新采集
        transition("batch", stage, BatchStatus.PROCESSING.value)
        _set_stage(conn, batch_key, BatchStatus.PROCESSING.value, {})
        stage = BatchStatus.PROCESSING.value
        start_index = PIPELINE.index(stage)
        summary["resumed_from"] = "awaiting_feedback"
    elif stage == BatchStatus.CREATED.value:
        _set_stage(conn, batch_key, BatchStatus.COLLECTING.value, {})
        stage = BatchStatus.COLLECTING.value
        start_index = PIPELINE.index(BatchStatus.COLLECTING.value)
    else:
        # 中间阶段崩溃恢复：从当前阶段继续（如 posting），不回退
        start_index = PIPELINE.index(stage)

    def advance(target: str, checkpoint: dict) -> None:
        if replay:
            return
        cur = conn.execute(
            "SELECT current_stage FROM batch WHERE batch_key=?",
            (batch_key,),
        ).fetchone()["current_stage"]
        if cur == target:
            return
        # 恢复场景只前进不回退：当前阶段已越过 target 时跳过
        if (target in PIPELINE and cur in PIPELINE
                and PIPELINE.index(cur) > PIPELINE.index(target)):
            return
        _set_stage(conn, batch_key, target, checkpoint)

    def at(stage_name: str) -> bool:
        return PIPELINE.index(stage_name) >= start_index

    # collecting 阶段：M2 采集链路（模拟/真实适配器），M1 旁路跳过
    if (at(BatchStatus.COLLECTING.value) and context is not None
            and context.sources):
        from bookkeeper.services.capture import run_collecting
        advance(BatchStatus.COLLECTING.value, {})
        summary["collecting"] = run_collecting(
            conn, context, batch_key,
            collect_until or iso(now())[:10])

    if at(BatchStatus.PROCESSING.value):
        advance(BatchStatus.PROCESSING.value, {})
        order_scope = None
        if context is not None and context.sources:
            order_scope = {
                (s.source_id, s.account_id): list(s.order_account_scope)
                for s in context.sources
                if s.source_type == "payment"
                and s.order_account_scope is not None
            }
        checkpoint_row = conn.execute(
            "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
        ).fetchone()
        checkpoint = json.loads(checkpoint_row["checkpoint"] or "{}")
        if "processing_before_event_ids" in checkpoint:
            before_ids = set(checkpoint["processing_before_event_ids"])
        else:
            # 必须先持久化处理前基线：事项创建已提交、created_event_ids
            # 尚未写入的崩溃恢复仍使用同一基线，而非把新事项当成旧事项。
            before_ids = {r["event_id"] for r in conn.execute(
                "SELECT event_id FROM economic_event").fetchall()}
            checkpoint["processing_before_event_ids"] = sorted(before_ids)
            conn.execute(
                "UPDATE batch SET checkpoint=? WHERE batch_key=?",
                (json.dumps(checkpoint, ensure_ascii=False), batch_key),
            )
        created = process_observations(conn, order_scope=order_scope)
        # 本批新建事项以处理前后差集为准（reconcile 返回值不覆盖
        # undetermined 提前分支；"本批相关"判定依据，M4-C awaiting）
        after_ids = {r["event_id"] for r in conn.execute(
            "SELECT event_id FROM economic_event").fetchall()}
        new_event_ids = sorted(after_ids - before_ids)
        summary["events_created"] = new_event_ids
        checkpoint_row = conn.execute(
            "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
        ).fetchone()
        checkpoint = json.loads(checkpoint_row["checkpoint"] or "{}")
        if new_event_ids or "created_event_ids" not in checkpoint:
            known = set(checkpoint.get("created_event_ids", []))
            checkpoint["created_event_ids"] = sorted(
                known | set(new_event_ids))
            conn.execute(
                "UPDATE batch SET checkpoint=? WHERE batch_key=?",
                (json.dumps(checkpoint, ensure_ascii=False), batch_key),
            )
    if at(BatchStatus.RECONCILING.value):
        advance(BatchStatus.RECONCILING.value, {})
        cls = classify_events(conn, registry)
        summary["classify"] = cls
        summary["issues_delivered"] = deliver_interaction_pack(
            conn, batch_key=batch_key, registry=registry)
        if not replay and _should_await_feedback(conn, batch_key):
            # 本批相关事项全部等待用户反馈：进入非终态等待（M4-C），
            # 不写 finished_at；反馈经 submit_feedback 恢复
            advance(BatchStatus.AWAITING_FEEDBACK.value, {})
            summary["result"] = "awaiting_feedback"
            audit(conn, action="batch", result="awaiting_feedback",
                  batch_id=batch_key)
            return summary
    if at(BatchStatus.POSTING.value):
        advance(BatchStatus.READY_TO_POST.value, {})
        advance(BatchStatus.POSTING.value, {})
        # posting 恢复：write_entry 按 posting_key 幂等复用已提交分录
        post_result = post_ready_events(conn, registry)
        summary["post"] = post_result
        l4 = post_result.get("l4")
        if l4 is None:
            # 原消费先按普通路径入账，再串行重跑退款分配；退款专用
            # 异常与数据库/审计/幂等冲突同样按 L4 停止后续写入。
            refund_result = allocate_pending_refunds(conn, registry)
            summary["refunds"] = refund_result
            l4 = refund_result.get("l4")
        if l4 is None:
            # 兜底只处理投递前持久化的到期集合（崩溃恢复只读，
            # 不按当前计数倒推；最终重提批次不兜底）
            checkpoint = json.loads(conn.execute(
                "SELECT checkpoint FROM batch WHERE batch_key=?",
                (batch_key,)).fetchone()["checkpoint"] or "{}")
            due = checkpoint.get("fallback_due_issue_ids") or []
            fb = apply_fallbacks(conn, registry, write_entry,
                                 due_issue_ids=due)
            summary["fallback"] = fb
            l4 = fb.get("l4")
        if l4 is not None:
            # L4 账务完整性异常：停写并转 failed，不得以
            # completed_with_open_issues 掩盖（M4-B，工作流 §12.3）
            _fail_batch_l4(conn, batch_key, summary, l4)
            return summary
    else:
        post_result = {"posted": [], "failed": [], "l4": None}

    # 批次完成口径（M1-001 + M2-002）：存在未决问题、未处置事项、
    # 入账失败、采集失败/未完成、开放或补采中的缺口、被锁住的来源时，
    # 不得返回无遗留问题的 completed；来源覆盖失败必须保留影响范围
    open_issues = conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE status IN (?, ?, ?)",
        (IssueStatus.OPEN.value, IssueStatus.PENDING.value,
         IssueStatus.ANSWERED.value),
    ).fetchone()["c"]
    undisposed = conn.execute(
        "SELECT COUNT(*) c FROM economic_event WHERE status NOT IN (?, ?, ?)",
        (EventStatus.POSTED.value, EventStatus.EXCLUDED.value,
         EventStatus.DEFERRED_UNPOSTED.value),
    ).fetchone()["c"]
    has_failures = bool(post_result.get("failed"))
    capture_failures = 0
    incomplete_captures = 0
    locked_out: list = []
    open_gaps = conn.execute(
        "SELECT COUNT(*) c FROM coverage_gap"
        " WHERE status IN ('open','refilling')").fetchone()["c"]
    if context is not None:
        locked_out = summary.get("collecting", {}).get("locked_out", [])
        capture_failures = conn.execute(
            "SELECT COUNT(*) c FROM capture_record"
            " WHERE batch_key=? AND capture_status='failed'",
            (batch_key,)).fetchone()["c"]
        incomplete_captures = conn.execute(
            "SELECT COUNT(*) c FROM capture_record"
            " WHERE batch_key=? AND capture_stage!='completed'",
            (batch_key,)).fetchone()["c"]
    final = (
        BatchStatus.COMPLETED_WITH_OPEN_ISSUES.value
        if (open_issues > 0 or undisposed > 0 or has_failures
            or capture_failures > 0 or incomplete_captures > 0
            or open_gaps > 0 or locked_out)
        else BatchStatus.COMPLETED.value
    )
    advance(final, {"posted": len(post_result.get("posted", []))})
    conn.execute(
        "UPDATE batch SET result=?, finished_at=? WHERE batch_key=?",
        (final, iso(now()), batch_key),
    )
    summary["result"] = final
    summary["open_issues"] = open_issues
    summary["undisposed_events"] = undisposed
    audit(conn, action="batch", result=final, batch_id=batch_key)
    return summary
