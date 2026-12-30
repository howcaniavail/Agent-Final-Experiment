"""采集服务（M2）：CaptureRecord、分步检查点、双游标、覆盖缺口。

关键语义（2026-12-29 冻结实施设计）：
- capture_key 始终含 attempt_no；同一尝试重试复用原记录；
- capture_stage 保留最后成功阶段，capture_status=failed 不覆盖它；
- 分适配器恢复：淘宝允许重叠重采（观察身份去重）；灵光不得重新
  ask（query_id 取原答案 / submission_unknown 本地 UUID 恢复协议）；
- 数据库内的索引、游标、缺口、状态、检查点在同一 SQLite 事务更新；
  文件落盘不在事务内；文件已写而库未推进时由证据恢复/对账处理；
- 校验一律从本地证据重放，不因解析失败重新采集。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

from bookkeeper.adapters.base import AdapterError, CaptureRequest
from bookkeeper.domain.timeutil import iso, now
from bookkeeper.services import query as query_service
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.helpers import audit, new_id
from bookkeeper.services.locks import FileLock, collect_lock_name
from bookkeeper.services.structuring import (
    default_parser_version,
    parse_evidence,
)

STAGES = [
    "task_created",
    "adapter_called",
    "evidence_saved",
    "capture_cursor_advanced",
    "validation_done",
    "validated_cursor_advanced",
    "completed",
]
UNRESOLVED_GAP_STATUSES = ("open", "refilling")


def make_capture_key(batch_key: str, source_id: str, account_id: str,
                     range_start: str, range_end: str,
                     capture_purpose: str, attempt_no: int) -> str:
    return hashlib.sha256(
        f"{batch_key}|{source_id}|{account_id}|{range_start}|{range_end}"
        f"|{capture_purpose}|{attempt_no}".encode()
    ).hexdigest()


def get_or_create_capture(
    conn: sqlite3.Connection,
    *,
    batch_key: str,
    source_id: str,
    account_id: str,
    range_start: str,
    range_end: str,
    capture_purpose: str,
    parser_version: str,
    attempt_no: int = 1,
    overlap_days: int = 1,
) -> tuple[str, bool]:
    """幂等创建采集任务：ON CONFLICT 不插入后读回原记录并核对一致性。"""
    capture_key = make_capture_key(
        batch_key, source_id, account_id, range_start, range_end,
        capture_purpose, attempt_no)
    capture_id = new_id("cap")
    conn.execute(
        "INSERT INTO capture_record (capture_id, capture_key, batch_key,"
        " source_id, account_id, capture_purpose, attempt_no,"
        " requested_range_start, requested_range_end, capture_stage,"
        " capture_status, validation_status, overlap_days, parser_version,"
        " created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,'task_created','running','pending',"
        " ?,?,?,?)"
        " ON CONFLICT(capture_key) DO NOTHING",
        (capture_id, capture_key, batch_key, source_id, account_id,
         capture_purpose, attempt_no, range_start, range_end,
         overlap_days, parser_version, iso(now()), iso(now())),
    )
    row = conn.execute(
        "SELECT * FROM capture_record WHERE capture_key=?",
        (capture_key,),
    ).fetchone()
    consistent = (
        row["batch_key"] == batch_key and row["source_id"] == source_id
        and row["account_id"] == account_id
        and row["requested_range_start"] == range_start
        and row["requested_range_end"] == range_end
        and row["capture_purpose"] == capture_purpose
    )
    if not consistent:
        raise ValueError(f"capture_key 冲突但字段不一致: {capture_key}")
    created = row["capture_id"] == capture_id
    if not created:
        audit(conn, action="capture", result="reused",
              batch_id=batch_key,
              decision=json.dumps({"capture_id": row["capture_id"]}))
    return row["capture_id"], created


def _stage(conn: sqlite3.Connection, capture_id: str) -> str:
    return conn.execute(
        "SELECT capture_stage FROM capture_record WHERE capture_id=?",
        (capture_id,)).fetchone()["capture_stage"]


def _advance_stage(conn: sqlite3.Connection, capture_id: str,
                   stage: str, extra: dict | None = None) -> None:
    sets = {"capture_stage": stage, "updated_at": iso(now())}
    if extra:
        sets.update(extra)
    cols = ", ".join(f"{k}=?" for k in sets)
    conn.execute(
        f"UPDATE capture_record SET {cols} WHERE capture_id=?",
        (*sets.values(), capture_id),
    )


def _fail_capture(conn: sqlite3.Connection, capture_id: str,
                  failed_at: str, reason: str) -> None:
    """失败：capture_stage 保留最后成功阶段，失败阶段单独记录。"""
    conn.execute(
        "UPDATE capture_record SET capture_status='failed',"
        " failed_at_stage=?, failure_reason=?, updated_at=?"
        " WHERE capture_id=?",
        (failed_at, reason, iso(now()), capture_id),
    )
    audit(conn, action="capture", result=f"failed_at:{failed_at}",
          decision=json.dumps({"capture_id": capture_id,
                               "reason": reason}, ensure_ascii=False))


def _gap_reason(exc: AdapterError) -> str:
    if "anchor" in str(exc):
        return "anchor_not_found"
    if "login" in str(exc) or "auth" in str(exc):
        return "auth_expired"
    return "query_failed"


def register_gap(conn: sqlite3.Connection, *,
                 source_id: str, account_id: str,
                 range_start: str, range_end: str,
                 reason: str) -> str:
    """登记缺口（gap_key 确定性去重）；重复故障重放不产生重复缺口。"""
    gap_key = hashlib.sha256(
        f"{source_id}|{account_id}|{range_start}|{range_end}|{reason}"
        .encode()).hexdigest()
    conn.execute(
        "INSERT INTO coverage_gap (gap_id, gap_key, source_id, account_id,"
        " range_start, range_end, reason, status, supplement_history,"
        " created_at, resolved_at)"
        " VALUES (?,?,?,?,?,?,?,'open','[]',?,NULL)"
        " ON CONFLICT(gap_key) DO NOTHING",
        (new_id("gap"), gap_key, source_id, account_id, range_start,
         range_end, reason, iso(now())),
    )
    row = conn.execute(
        "SELECT gap_id, status FROM coverage_gap WHERE gap_key=?",
        (gap_key,),
    ).fetchone()
    audit(conn, action="register_gap", result=row["status"],
          decision=json.dumps({"gap_id": row["gap_id"], "reason": reason}))
    return row["gap_id"]


def _unresolved_gaps(conn: sqlite3.Connection, source_id: str,
                     account_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM coverage_gap WHERE source_id=? AND account_id=?"
        " AND status IN ('open','refilling') ORDER BY range_start",
        (source_id, account_id),
    ).fetchall()


def _ensure_cursor(conn: sqlite3.Connection, source_id: str,
                   account_id: str) -> sqlite3.Row:
    conn.execute(
        "INSERT INTO source_cursor (source_id, account_id,"
        " capture_cursor, validated_cursor, updated_at)"
        " VALUES (?,?,NULL,NULL,?)"
        " ON CONFLICT(source_id, account_id) DO NOTHING",
        (source_id, account_id, iso(now())),
    )
    return conn.execute(
        "SELECT * FROM source_cursor WHERE source_id=? AND account_id=?",
        (source_id, account_id),
    ).fetchone()


def advance_capture_cursor(conn: sqlite3.Connection, *,
                           source_id: str, account_id: str,
                           new_end: str) -> None:
    """capture_cursor：可越过已登记缺口，不得越过未登记缺口。"""
    cursor = _ensure_cursor(conn, source_id, account_id)
    current = cursor["capture_cursor"]
    if current is not None and new_end <= current:
        return
    failed = conn.execute(
        "SELECT requested_range_start, requested_range_end"
        " FROM capture_record"
        " WHERE source_id=? AND account_id=?"
        " AND capture_status IN ('failed','partial')"
        " AND requested_range_end>? AND requested_range_start<?",
        (source_id, account_id, current or "", new_end),
    ).fetchall()
    gaps = {(g["range_start"], g["range_end"])
            for g in conn.execute(
                "SELECT range_start, range_end FROM coverage_gap"
                " WHERE source_id=? AND account_id=?",
                (source_id, account_id)).fetchall()}
    for f in failed:
        if (f["requested_range_start"], f["requested_range_end"]) not in gaps:
            raise ValueError(
                "capture_cursor 不得越过未登记缺口: "
                f"{f['requested_range_start']}—{f['requested_range_end']}")
    conn.execute(
        "UPDATE source_cursor SET capture_cursor=?, updated_at=?"
        " WHERE source_id=? AND account_id=?",
        (new_end, iso(now()), source_id, account_id),
    )


def advance_validated_cursor(conn: sqlite3.Connection, *,
                             source_id: str, account_id: str,
                             range_start: str, range_end: str,
                             exclude_gap_id: str | None = None,
                             coverage_start: str | None = None) -> bool:
    """validated_cursor：只沿连续校验通过区间推进；
    不得越过 open/refilling 缺口，不得跳过中间缺口。
    无游标时以 coverage_start 为连续性起点（首个校验区间必须
    从覆盖起点开始，不得在覆盖中段凭空开始）。
    exclude_gap_id：正在补采解决的缺口不参与自身阻断，
    其他未解决缺口仍检查（M2-001）。"""
    cursor = _ensure_cursor(conn, source_id, account_id)
    current = cursor["validated_cursor"]
    if current is not None and range_end <= current:
        return True  # 已覆盖
    continuity_from = current or coverage_start
    if continuity_from is not None and range_start > continuity_from:
        return False  # 不连续：中间存在未校验区间或缺口
    for gap in _unresolved_gaps(conn, source_id, account_id):
        if exclude_gap_id and gap["gap_id"] == exclude_gap_id:
            continue
        if gap["range_start"] < range_end and gap["range_end"] > range_start:
            return False  # 区间与未解决缺口相交
    conn.execute(
        "UPDATE source_cursor SET validated_cursor=?, updated_at=?"
        " WHERE source_id=? AND account_id=?",
        (range_end, iso(now()), source_id, account_id),
    )
    return True


# ---------------- 采集执行 ----------------

def _ensure_manual_query_issue(conn: sqlite3.Connection,
                               source: SourceConfig,
                               rec: sqlite3.Row) -> None:
    """终态查询（failed/expired）转人工/定向补证问题（全状态守卫）。

    M4-B §9.2：已 deferred/resolved/cancelled 的同范围问题不因
    重复失败而新建常规问题（停止常规追问不被抵消）。
    """
    scope = (f"source_range:{source.source_id}:{source.account_id}:"
             f"{rec['requested_range_start']}:{rec['requested_range_end']}")
    existing = conn.execute(
        "SELECT issue_id, status FROM issue"
        " WHERE issue_type='manual_query_required' AND scope=?"
        " ORDER BY rowid DESC LIMIT 1",
        (scope,)).fetchone()
    if existing:
        if existing["status"] in ("open", "pending", "answered"):
            return
        audit(conn, action="manual_query_required",
              result="suppressed_existing_terminal",
              issue_id=existing["issue_id"],
              decision=json.dumps(
                  {"scope": scope,
                   "existing_status": existing["status"]},
                  ensure_ascii=False))
        return
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution,"
        " fallback_record) VALUES (?,?,?,?,0,0,0,NULL,?,1,'[]',NULL,NULL)",
        (new_id("iss"), "manual_query_required", scope, "open",
         rec["requested_range_start"][:7]),
    )
    audit(conn, action="manual_query_required", result="created",
          decision=json.dumps({"scope": scope}))


def _payment_collect(conn: sqlite3.Connection, ctx: RunContext,
                     source: SourceConfig, rec: sqlite3.Row,
                     ) -> str | None:
    """灵光路径（不重新 ask）：prepare → submit →（恢复）→ get_answer。
    返回证据 ID；失败返回 None（已在内部登记失败与缺口）。

    M2-003：failed/expired 终态查询不自动重新 ask，转人工补证；
    M2-004：恢复时先查找已保存证据，一致则复用，不调适配器。
    """
    local_uuid = query_service.prepare_query(
        conn, capture_id=rec["capture_id"], batch_key=rec["batch_key"],
        source_id=source.source_id, account_id=source.account_id,
        range_start=rec["requested_range_start"],
        range_end=rec["requested_range_end"])
    q = conn.execute(
        "SELECT status FROM external_query WHERE local_uuid=?",
        (local_uuid,)).fetchone()
    if q["status"] in ("failed", "expired"):
        # 终态历史：不重新 ask，转人工/定向补证（M2-003）
        _ensure_manual_query_issue(conn, source, rec)
        _fail_capture(conn, rec["capture_id"], "adapter_called",
                      f"query_terminal_{q['status']}_awaiting_manual")
        register_gap(
            conn, source_id=source.source_id,
            account_id=source.account_id,
            range_start=rec["requested_range_start"],
            range_end=rec["requested_range_end"], reason="query_failed")
        return None
    status = query_service.submit_query(conn, source.adapter, local_uuid)
    if status == "submission_unknown":
        status = query_service.recover_submission(
            conn, source.adapter, local_uuid)
    if status == "failed":
        _fail_capture(conn, rec["capture_id"], "adapter_called",
                      "query_unrecoverable")
        _ensure_manual_query_issue(conn, source, rec)
        register_gap(
            conn, source_id=source.source_id,
            account_id=source.account_id,
            range_start=rec["requested_range_start"],
            range_end=rec["requested_range_end"], reason="query_failed")
        return None
    if status != "submitted":
        return None

    # 崩溃恢复：证据已保存则复用，不再调用适配器（M2-004）
    saved = ctx.evidence_store.find_saved(
        conn, capture_id=rec["capture_id"], source_id=source.source_id,
        range_start=rec["requested_range_start"])
    if saved:
        query_service.mark_answered(conn, local_uuid, saved)
        return saved

    def _save(raw) -> str:
        return ctx.evidence_store.save(
            conn, capture_id=rec["capture_id"], source_id=source.source_id,
            account_id=source.account_id, batch_key=rec["batch_key"],
            range_start=rec["requested_range_start"],
            range_end=rec["requested_range_end"],
            parser_version=rec["parser_version"], raw_bytes=raw.raw_bytes)

    status, _raw = query_service.get_answer(
        conn, source.adapter, local_uuid, _save)
    if status != "answered":
        # dispatched_unknown/超时：本批失败，缺口登记；
        # 下批按原 query_id 续取，不重新 ask
        _fail_capture(conn, rec["capture_id"], "adapter_called",
                      f"get_answer:{status}")
        register_gap(
            conn, source_id=source.source_id,
            account_id=source.account_id,
            range_start=rec["requested_range_start"],
            range_end=rec["requested_range_end"], reason="query_failed")
        return None
    q = conn.execute(
        "SELECT evidence_id FROM external_query WHERE local_uuid=?",
        (local_uuid,)).fetchone()
    return q["evidence_id"]


def _reopen_source_issues_after_refill(conn: sqlite3.Connection, *,
                                       gap_id: str, evidence_id: str) -> None:
    """补采解决缺口后，以新证据重开同来源区间的原问题。

    只处理 deferred/resolved；cancelled 不自动重开。调用方负责事务，
    completed capture 的提前返回保证同次补采重放不重复增长版本。
    """
    gap = conn.execute(
        "SELECT * FROM coverage_gap WHERE gap_id=?", (gap_id,)
    ).fetchone()
    scope = (f"source_range:{gap['source_id']}:{gap['account_id']}:"
             f"{gap['range_start']}:{gap['range_end']}")
    rows = conn.execute(
        "SELECT * FROM issue WHERE issue_type IN"
        " ('manual_query_required','evidence_supplement') AND scope=?"
        " AND status IN ('deferred','resolved') ORDER BY issue_id",
        (scope,),
    ).fetchall()
    if not rows:
        return
    from bookkeeper.services.interaction import reopen_issue
    for issue in rows:
        refs = json.loads(issue["evidence_refs"] or "[]")
        if evidence_id not in refs:
            refs.append(evidence_id)
        reopen_issue(conn, issue["issue_id"],
                     reason="gap_refill_resolved", evidence_refs=refs)


def run_capture(conn: sqlite3.Connection, ctx: RunContext,
                source: SourceConfig, capture_id: str,
                refill_gap_id: str | None = None) -> str:
    """按 capture_stage 断点执行/恢复采集。

    返回 captured（含游标推进完成）/ cursor_pending（校验通过但
    游标未推进，停留 validation_done）/ failed。
    refill_gap_id：本采集是某缺口的补采时传入；游标推进、CaptureRecord
    与缺口状态在同一事务完成，只有连续覆盖成功缺口才 resolved。
    """
    rec = conn.execute(
        "SELECT * FROM capture_record WHERE capture_id=?", (capture_id,)
    ).fetchone()
    if rec["capture_stage"] == "completed":
        return rec["capture_status"]

    # ---- 阶段 1：调用适配器并保存原始证据 ----
    # 恢复语义：淘宝允许重叠重采；灵光由 external_query 恢复
    # （不重新 ask），两者都不依赖进程内暂存。
    if STAGES.index(_stage(conn, capture_id)) < STAGES.index(
            "evidence_saved"):
        if source.source_type == "order":
            try:
                raw = source.adapter.capture(CaptureRequest(
                    source_id=source.source_id,
                    account_id=source.account_id,
                    batch_key=rec["batch_key"],
                    range_start=rec["requested_range_start"],
                    range_end=rec["requested_range_end"],
                    local_uuid=capture_id,
                    request_hash=rec["capture_key"],
                    overlap_policy={"days": rec["overlap_days"]},
                ))
            except AdapterError as exc:
                _fail_capture(conn, capture_id, "adapter_called", str(exc))
                register_gap(
                    conn, source_id=source.source_id,
                    account_id=source.account_id,
                    range_start=rec["requested_range_start"],
                    range_end=rec["requested_range_end"],
                    reason=_gap_reason(exc))
                return "failed"
            evidence_id = ctx.evidence_store.save(
                conn, capture_id=capture_id, source_id=source.source_id,
                account_id=source.account_id, batch_key=rec["batch_key"],
                range_start=rec["requested_range_start"],
                range_end=rec["requested_range_end"],
                parser_version=rec["parser_version"],
                raw_bytes=raw.raw_bytes)
        else:
            evidence_id = _payment_collect(conn, ctx, source, rec)
            if evidence_id is None:
                return "failed"
        conn.execute(
            "UPDATE capture_record SET evidence_id=? WHERE capture_id=?",
            (evidence_id, capture_id))
        _advance_stage(conn, capture_id, "evidence_saved")

    # ---- 阶段 2：推进 capture_cursor（可越过已登记缺口）----
    if STAGES.index(_stage(conn, capture_id)) < STAGES.index(
            "capture_cursor_advanced"):
        advance_capture_cursor(
            conn, source_id=source.source_id,
            account_id=source.account_id,
            new_end=rec["requested_range_end"])
        _advance_stage(conn, capture_id, "capture_cursor_advanced")

    # ---- 阶段 3：结构化与完整性校验（M3：经结构化器，从本地证据重放）----
    if STAGES.index(_stage(conn, capture_id)) < STAGES.index(
            "validation_done"):
        rec = conn.execute(
            "SELECT * FROM capture_record WHERE capture_id=?",
            (capture_id,)).fetchone()
        outcome = parse_evidence(conn, ctx, source=source,
                                 capture_id=capture_id)
        if not outcome.ok:
            conn.execute(
                "UPDATE capture_record SET validation_status='failed',"
                " warnings=?, parsed_count=? WHERE capture_id=?",
                (json.dumps(outcome.problems + outcome.adapter_warnings,
                            ensure_ascii=False),
                 outcome.parsed_count, capture_id))
            _fail_capture(conn, capture_id, "validation_done",
                          ";".join(outcome.problems))
            register_gap(
                conn, source_id=source.source_id,
                account_id=source.account_id,
                range_start=rec["requested_range_start"],
                range_end=rec["requested_range_end"],
                reason=outcome.gap_reason or "query_failed")
            return "failed"
        conn.execute(
            "UPDATE capture_record SET validation_status='passed',"
            " parsed_count=?, declared_count=?, warnings=?,"
            " validated_at=? WHERE capture_id=?",
            (outcome.parsed_count, outcome.declared_count,
             json.dumps(outcome.adapter_warnings, ensure_ascii=False),
             iso(now()), capture_id))
        _advance_stage(conn, capture_id, "validation_done")

    # ---- 阶段 4：推进 validated_cursor（连续、不越缺口）----
    # 游标、CaptureRecord、缺口状态在同一事务完成（M2-001）；
    # 游标未实际推进时不得进入 validated_cursor_advanced/completed
    if STAGES.index(_stage(conn, capture_id)) < STAGES.index(
            "validated_cursor_advanced"):
        rec = conn.execute(
            "SELECT * FROM capture_record WHERE capture_id=?",
            (capture_id,)).fetchone()
        conn.execute("BEGIN")
        try:
            advanced = advance_validated_cursor(
                conn, source_id=source.source_id,
                account_id=source.account_id,
                range_start=rec["requested_range_start"],
                range_end=rec["requested_range_end"],
                exclude_gap_id=refill_gap_id,
                coverage_start=source.coverage_start)
            if not advanced:
                conn.execute("ROLLBACK")
                conn.execute(
                    "UPDATE capture_record SET capture_status='captured',"
                    " updated_at=? WHERE capture_id=?",
                    (iso(now()), capture_id))
                audit(conn, action="capture", result="cursor_pending",
                      decision=json.dumps({"capture_id": capture_id}))
                return "cursor_pending"
            _advance_stage(conn, capture_id, "validated_cursor_advanced")
            _advance_stage(conn, capture_id, "completed",
                           {"capture_status": "captured"})
            if refill_gap_id:
                conn.execute(
                    "UPDATE coverage_gap SET status='resolved',"
                    " resolved_at=? WHERE gap_id=? AND status='refilling'",
                    (iso(now()), refill_gap_id))
                _reopen_source_issues_after_refill(
                    conn, gap_id=refill_gap_id, evidence_id=rec["evidence_id"])
                audit(conn, action="resolve_gap", result="resolved",
                      decision=json.dumps({"gap_id": refill_gap_id,
                                           "evidence_id": rec["evidence_id"]}))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return "captured"

    _advance_stage(conn, capture_id, "completed",
                   {"capture_status": "captured"})
    return "captured"


# ---------------- 来源覆盖合同（M3-D，账户粒度＋声明组合＋版本） ----------------

def declare_coverage(conn: sqlite3.Connection, *,
                     declaration_id: str, profile: str,
                     sources: list[dict],
                     confirmed_at: str | None = None) -> list[dict]:
    """登记一次来源覆盖声明（可含多来源多账户）。

    每个来源 dict：source_id/account_id/source_type/account_owner/
    payment_methods_covered/coverage_start/coverage_status
    [/known_limitations/coverage_end]。
    declared_complete 是用户在明确来源组合上的声明事实，不是系统
    自行证明的结论；更新=新版本行＋同事务旧行 superseded_at。
    返回写入的行摘要列表。
    """
    if profile not in ("course", "personal"):
        raise ValueError(f"非法覆盖合同 profile: {profile}")
    stamp = confirmed_at or iso(now())
    written = []
    conn.execute("BEGIN")
    try:
        for src in sources:
            key = (src["source_id"], src["account_id"], profile)
            current = conn.execute(
                "SELECT MAX(version) v FROM source_coverage_contract"
                " WHERE source_id=? AND account_id=? AND profile=?",
                key).fetchone()
            version = (current["v"] or 0) + 1
            conn.execute(
                "UPDATE source_coverage_contract SET superseded_at=?"
                " WHERE source_id=? AND account_id=? AND profile=?"
                " AND superseded_at IS NULL",
                (stamp, *key))
            if src.get("coverage_status") not in (
                    "declared_complete", "partial", "unknown"):
                raise ValueError(
                    f"非法覆盖状态: {src.get('coverage_status')}")
            conn.execute(
                "INSERT INTO source_coverage_contract (declaration_id,"
                " source_id, account_id, profile, version, coverage_start,"
                " coverage_end, source_type, account_owner,"
                " payment_methods_covered, coverage_status,"
                " known_limitations, confirmed_at, superseded_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (declaration_id, *key, version, src["coverage_start"],
                 src.get("coverage_end"), src["source_type"],
                 src["account_owner"],
                 json.dumps(src["payment_methods_covered"],
                            ensure_ascii=False),
                 src["coverage_status"],
                 json.dumps(src.get("known_limitations", []),
                            ensure_ascii=False),
                 stamp))
            written.append({"source_id": key[0], "account_id": key[1],
                            "version": version})
            audit(conn, action="declare_coverage",
                  result=src["coverage_status"],
                  decision=json.dumps(
                      {"declaration_id": declaration_id, "profile": profile,
                       "source_id": key[0], "account_id": key[1],
                       "version": version}, ensure_ascii=False))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return written


def current_coverage(conn: sqlite3.Connection, source_id: str,
                     account_id: str,
                     profile: str) -> sqlite3.Row | None:
    """当前有效合同（部分唯一索引保证至多一条）。"""
    return conn.execute(
        "SELECT * FROM source_coverage_contract WHERE source_id=?"
        " AND account_id=? AND profile=? AND superseded_at IS NULL",
        (source_id, account_id, profile)).fetchone()


def declaration_completeness(conn: sqlite3.Connection,
                             declaration_id: str) -> dict:
    """汇总一次声明的成员与状态。

    仅为用户声明事实的汇总，不声称系统独立验证「所有支付方式
    已覆盖」；如需机器校验须另行持久化声明范围（M3 实施设计 §10）。
    """
    rows = conn.execute(
        "SELECT * FROM source_coverage_contract WHERE declaration_id=?"
        " AND superseded_at IS NULL ORDER BY source_id, account_id",
        (declaration_id,)).fetchall()
    return {
        "declaration_id": declaration_id,
        "members": [
            {"source_id": r["source_id"], "account_id": r["account_id"],
             "coverage_status": r["coverage_status"],
             "payment_methods_covered":
                 json.loads(r["payment_methods_covered"]),
             "version": r["version"], "confirmed_at": r["confirmed_at"]}
            for r in rows
        ],
        "all_declared_complete": bool(rows) and all(
            r["coverage_status"] == "declared_complete" for r in rows),
        "semantics": "user_declaration_summary_not_system_proof",
    }


# ---------------- 批次采集入口 ----------------

def expand_range(start: str, end: str, overlap_days: int,
                 lower: str, upper: str) -> tuple[str, str]:
    """缺口补采区间前后扩展 overlap_days 天，并按 coverage_start /
    collect_until 截断（M2-005）。原始缺口区间保留在 coverage_gap，
    实际补采区间落在 capture_record.requested_range。"""
    from datetime import date, timedelta
    s = max(date.fromisoformat(start[:10]) - timedelta(days=overlap_days),
            date.fromisoformat(lower[:10]))
    e = min(date.fromisoformat(end[:10]) + timedelta(days=overlap_days),
            date.fromisoformat(upper[:10]))
    return s.isoformat(), e.isoformat()


def run_collecting(conn: sqlite3.Connection, ctx: RunContext,
                   batch_key: str, collect_until: str) -> dict:
    """批次 collecting 阶段：来源锁互斥，缺口优先补采 + 计划区间采集。"""
    summary = {"captures": [], "locked_out": []}
    for source in ctx.sources:
        parser_version = (source.parser_version
                          or default_parser_version(source.source_type))
        lock = FileLock(ctx.lock_dir,
                        collect_lock_name(source.source_id,
                                          source.account_id))
        if not lock.acquire(conn):
            summary["locked_out"].append(source.source_id)
            continue
        try:
            _ensure_cursor(conn, source.source_id, source.account_id)
            for gap in _unresolved_gaps(conn, source.source_id,
                                        source.account_id):
                # 重叠扩展（M2-005）：默认 1 天、按来源可配置
                start, end = expand_range(
                    gap["range_start"], gap["range_end"],
                    source.overlap_days, source.coverage_start,
                    collect_until)
                cid, _ = get_or_create_capture(
                    conn, batch_key=batch_key, source_id=source.source_id,
                    account_id=source.account_id,
                    range_start=start, range_end=end,
                    capture_purpose="gap_refill",
                    parser_version=parser_version,
                    attempt_no=1, overlap_days=source.overlap_days)
                conn.execute(
                    "UPDATE coverage_gap SET status='refilling'"
                    " WHERE gap_id=? AND status='open'", (gap["gap_id"],))
                # 游标推进、CaptureRecord、缺口状态在同一事务完成；
                # 只有连续覆盖成功缺口才 resolved（M2-001）
                result = run_capture(conn, ctx, source, cid,
                                     refill_gap_id=gap["gap_id"])
                summary["captures"].append(
                    {"capture_id": cid, "purpose": "gap_refill",
                     "result": result})
            # 缺口补采可能已推进游标，计划区间按最新游标计算
            cursor = _ensure_cursor(conn, source.source_id,
                                    source.account_id)
            start = cursor["capture_cursor"] or source.coverage_start
            if start < collect_until:
                cid, _ = get_or_create_capture(
                    conn, batch_key=batch_key, source_id=source.source_id,
                    account_id=source.account_id,
                    range_start=start, range_end=collect_until,
                    capture_purpose="scheduled",
                    parser_version=parser_version,
                    attempt_no=1, overlap_days=source.overlap_days)
                result = run_capture(conn, ctx, source, cid)
                summary["captures"].append(
                    {"capture_id": cid, "purpose": "scheduled",
                     "result": result})
        finally:
            lock.release(conn)
    return summary
