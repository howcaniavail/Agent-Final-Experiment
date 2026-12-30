"""结构化器（M3-A）：解析器选择、统一 ParseResult 校验、parse_run
管理与观察落库协调。

口径（M3 实施设计 0.10 §4.1、§6）：
- 生产路径的观察必须经本模块由原始证据解析产生，不得信任适配器直接
  提供的规范字段；
- parse_run：UNIQUE(evidence_id, parser_version)；running 可由进程
  恢复幂等重放；failed_deterministic 同版本永不重试；终态后
  result_payload/error/finished_at 不得覆盖；
- result_payload 保存完整观察候选快照（raw/normalized/confidence/
  warnings），支撑跨版本逐字段对照与已入账事项差异留证；
- 观察身份 identity_key 由本模块单点计算（0003 迁移钩子共用）；
- 完整性判断失败不推进 validated_cursor、不重新采集，登记缺口。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from typing import Callable

from bookkeeper.domain.enums import ParseRunStatus
from bookkeeper.domain.models import ParseResult
from bookkeeper.domain.timeutil import iso, now
from bookkeeper.services.helpers import audit, new_id
from bookkeeper.services.parsers import ParseFailure

# (source_type, parser_version) → parse(raw_bytes, *, platform, account)
PARSER_REGISTRY: dict[tuple[str, str], Callable[..., ParseResult]] = {}

_DEFAULT_PARSER_VERSION: dict[str, str] = {}


def register_parser(source_type: str, parser_version: str,
                    parse_fn: Callable[..., ParseResult],
                    *, default: bool = False) -> None:
    """注册来源解析器。测试可注册新版本解析器用于本地重放。"""
    PARSER_REGISTRY[(source_type, parser_version)] = parse_fn
    if default or source_type not in _DEFAULT_PARSER_VERSION:
        _DEFAULT_PARSER_VERSION[source_type] = parser_version


def default_parser_version(source_type: str) -> str:
    if source_type not in _DEFAULT_PARSER_VERSION:
        raise ValueError(f"无默认解析器版本: {source_type}")
    return _DEFAULT_PARSER_VERSION[source_type]


def _register_builtin_parsers() -> None:
    from bookkeeper.services.parsers import (
        lingguang_payment,
        mock_lingguang_payment,
        mock_taobao_order,
        taobao_order,
    )
    # 先注册 mock 并固定默认版本，再非默认注册两个真实解析器
    register_parser(mock_taobao_order.SOURCE_TYPE,
                    mock_taobao_order.PARSER_VERSION,
                    mock_taobao_order.parse,
                    default=True)
    register_parser(mock_lingguang_payment.SOURCE_TYPE,
                    mock_lingguang_payment.PARSER_VERSION,
                    mock_lingguang_payment.parse,
                    default=True)
    register_parser(lingguang_payment.SOURCE_TYPE,
                    lingguang_payment.PARSER_VERSION,
                    lingguang_payment.parse,
                    default=False)
    register_parser(taobao_order.SOURCE_TYPE,
                    taobao_order.PARSER_VERSION,
                    taobao_order.parse,
                    default=False)


_register_builtin_parsers()


# ---------------- 身份与内容指纹（单点实现，迁移钩子共用） ----------------

def compute_identity_key(platform: str, account: str, record_type: str,
                         platform_record_id: str | None,
                         *, evidence_ref: str | None = None,
                         raw_location: str | None = None) -> str:
    """稳定观察身份（M3 实施设计 §6.1）。

    有稳定平台 ID：platform|account|record_type|platform_record_id；
    无稳定平台 ID：platform|account|record_type|evidence_ref|raw_location
    （同一证据同一原始位置重放复用；不同证据不合并；不编造平台 ID）。
    """
    if platform_record_id is not None:
        basis = f"{platform}|{account}|{record_type}|{platform_record_id}"
    else:
        basis = (f"{platform}|{account}|{record_type}|"
                 f"{evidence_ref}|{raw_location}")
    return hashlib.sha256(basis.encode()).hexdigest()


def compute_fingerprint(normalized_fields: dict) -> str:
    """内容指纹：解析后确定性字段组合哈希（身份由 identity_key 回答）。"""
    return hashlib.sha256(
        json.dumps(normalized_fields, sort_keys=True, ensure_ascii=False,
                   default=str).encode()).hexdigest()


# ---------------- 解析结果 ----------------

@dataclass
class ParseOutcome:
    """parse_evidence 结果。ok=False 时 capture 登记缺口且不推进游标。"""
    ok: bool
    reused: bool = False           # 复用既有 parse_run（未重新解析）
    parsed_count: int = 0
    declared_count: int | None = None
    adapter_warnings: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    gap_reason: str | None = None


def _gap_reason_for(problems: list[str]) -> str:
    """完整性失败 → 缺口原因：截断类（笔数/合计/关键字段缺失）、
    解析器硬失败（parse_failed）与其他（query_failed）三分。"""
    if any(p.startswith(("count_mismatch", "total_mismatch",
                         "critical_field_missing")) for p in problems):
        return "truncated"
    if any(p.startswith(("invalid_json", "schema_violation",
                         "type_error", "no_parser")) for p in problems):
        return "parse_failed"
    return "query_failed"


def _get_or_create_parse_run(conn: sqlite3.Connection, *,
                             evidence_id: str, capture_id: str,
                             parser_version: str) -> sqlite3.Row:
    conn.execute(
        "INSERT INTO parse_run (parse_run_id, evidence_id, capture_id,"
        " parser_version, status, created_at)"
        " VALUES (?,?,?,?,'running',?)"
        " ON CONFLICT(evidence_id, parser_version) DO NOTHING",
        (new_id("prn"), evidence_id, capture_id, parser_version,
         iso(now())),
    )
    return conn.execute(
        "SELECT * FROM parse_run WHERE evidence_id=? AND parser_version=?",
        (evidence_id, parser_version),
    ).fetchone()


def _finalize_run(conn: sqlite3.Connection, parse_run_id: str, *,
                  status: str, result_payload: str | None = None,
                  error: str | None = None) -> None:
    """终态写入。仅允许 running → 终态；终态后不得覆盖（守卫条件）。"""
    cur = conn.execute(
        "UPDATE parse_run SET status=?, result_payload=?, error=?,"
        " finished_at=? WHERE parse_run_id=? AND status='running'",
        (status, result_payload, error, iso(now()), parse_run_id),
    )
    if cur.rowcount != 1:
        raise ValueError(
            f"parse_run 非 running，拒绝覆盖终态结果: {parse_run_id}")


# 关键字段（M3-002）：缺失即完整性失败并登记缺口，验证游标不推进；
# 非关键字段警告（商户/商品/显示金额/订单时间等参考字段）留痕但
# 不阻断。支付的金额与支付时间决定金额确定性与账务归属，为关键字段。
CRITICAL_FIELDS = {
    "payment": ("paid_amount_minor", "paid_at"),
}


def _integrity_problems(result: ParseResult, *, range_start: str,
                        range_end: str, source_type: str) -> list[str]:
    """自动核账最低条件（工作流 v2.0 §7.4；原 capture._validate_payload）。

    字段级 parse_warnings 必须进入完整性判断：关键字段缺失一律
    失败（M3-002），缺失金额不得以 0 参与来源合计校验。
    """
    problems: list[str] = []
    critical = CRITICAL_FIELDS.get(source_type, ())
    for obs in result.observations:
        for field in critical:
            if f"missing_field:{field}" in obs.parse_warnings:
                problem = f"critical_field_missing:{field}"
                if problem not in problems:
                    problems.append(problem)
    if result.declared_range != [range_start, range_end]:
        problems.append("range_mismatch")
    if (result.declared_count is not None
            and result.declared_count != len(result.observations)):
        problems.append("count_mismatch")
    if source_type == "payment" and result.source_total_minor is not None:
        amounts = [obs.normalized_fields.get("paid_amount_minor")
                   for obs in result.observations]
        # 任一金额缺失已由 critical_field_missing 标记并使整体失败；
        # 缺失不以 0 参与合计，此处显式跳过（M3-008）
        if not any(a is None for a in amounts):
            if sum(amounts) != result.source_total_minor:
                problems.append("total_mismatch")
    if not result.observations and not result.empty_declared:
        problems.append("empty_without_declaration")
    if result.adapter_warnings:
        problems.append("unexplained_warnings")
    return problems


def _snapshot(obs, observation_id: str, identity_key: str,
              fingerprint: str) -> dict:
    """完整观察候选快照（M3 实施设计 §4.1）。"""
    return {
        "raw_location": obs.raw_location,
        "observation_id": observation_id,
        "identity_key": identity_key,
        "fingerprint": fingerprint,
        "record_type": obs.record_type,
        "platform": obs.platform,
        "account": obs.account,
        "platform_record_id": obs.platform_record_id,
        "raw_fields": obs.raw_fields,
        "normalized_fields": obs.normalized_fields,
        "field_confidence": obs.field_confidence,
        "parse_warnings": obs.parse_warnings,
    }


def _ensure_parse_diff_issue(conn: sqlite3.Connection, *,
                             event_id: str, origin_period: str) -> str:
    """已入账事项解析差异问题（全状态感知守卫，M4-B §9.2）。

    活跃问题复用；已 deferred/resolved 的原问题：本函数只在新解析
    产生不同指纹时被调用（调用点已判定差异），属于新证据——重开
    原问题（deferred/resolved→open，版本+1，计数不重置），不新建。
    """
    scope = f"event:{event_id}"
    existing = conn.execute(
        "SELECT issue_id, status FROM issue"
        " WHERE issue_type='parse_diff_posted_event' AND scope=?"
        " ORDER BY rowid DESC LIMIT 1",
        (scope,)).fetchone()
    if existing:
        if existing["status"] in ("open", "pending", "answered"):
            return existing["issue_id"]
        if existing["status"] in ("deferred", "resolved"):
            from bookkeeper.services.interaction import reopen_issue
            reopen_issue(conn, existing["issue_id"],
                         reason="new_parse_diff_evidence")
        # cancelled 不自动重开
        return existing["issue_id"]
    issue_id = new_id("iss")
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution,"
        " fallback_record) VALUES (?,?,?,?,1,0,0,NULL,?,1,'[]',NULL,NULL)",
        (issue_id, "parse_diff_posted_event", scope,
         "open", origin_period),
    )
    audit(conn, action="create_issue", result="parse_diff_posted_event",
          issue_id=issue_id, event_id=event_id)
    return issue_id


def _upsert_observation(conn: sqlite3.Connection, obs, *,
                        evidence_id: str, capture_id: str | None,
                        parser_version: str, parse_run_id: str,
                        identity_key: str | None = None
                        ) -> tuple[str, str, str]:
    """按 identity_key 幂等落库，返回 (observation_id, identity_key, fingerprint)。

    重放导致字段变化时（M3 实施设计 §6.3）：
    - 关联事项均未 posted → 更新投影并审计字段级 diff；
    - 关联到 posted 事项 → 不原地修改，生成 parse_diff_posted_event
      问题，新值只留存在 parse_run 完整快照中。
    """
    if identity_key is None:
        identity_key = compute_identity_key(
            obs.platform, obs.account, obs.record_type, obs.platform_record_id,
            evidence_ref=evidence_id, raw_location=obs.raw_location)
    fingerprint = compute_fingerprint(obs.normalized_fields)
    existing = conn.execute(
        "SELECT * FROM observation WHERE identity_key=?",
        (identity_key,)).fetchone()
    if existing is None:
        observation_id = new_id("obs")
        conn.execute(
            "INSERT INTO observation (observation_id, record_type, platform,"
            " account, platform_record_id, raw_location,"
            " observation_fingerprint, raw_fields, normalized_fields,"
            " field_confidence, evidence_ref, parse_warnings, capture_id,"
            " identity_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (observation_id, obs.record_type, obs.platform, obs.account,
             obs.platform_record_id, obs.raw_location, fingerprint,
             json.dumps(obs.raw_fields, ensure_ascii=False),
             json.dumps(obs.normalized_fields, ensure_ascii=False),
             json.dumps(obs.field_confidence, ensure_ascii=False),
             evidence_id,
             json.dumps(obs.parse_warnings, ensure_ascii=False),
             capture_id, identity_key),
        )
        audit(conn, action="parse_observation", result="created",
              evidence_id=evidence_id,
              decision=json.dumps({"identity_key": identity_key,
                                   "parse_run_id": parse_run_id}))
        return observation_id, identity_key, fingerprint

    observation_id = existing["observation_id"]
    if existing["observation_fingerprint"] == fingerprint:
        audit(conn, action="parse_observation", result="deduplicated",
              evidence_id=evidence_id,
              decision=json.dumps({"identity_key": identity_key}))
        return observation_id, identity_key, fingerprint

    # 字段变化：posted 判定
    posted = conn.execute(
        "SELECT e.event_id, e.origin_period FROM economic_event e"
        " JOIN event_observation eo ON e.event_id=eo.event_id"
        " WHERE eo.observation_id=? AND e.status='posted'",
        (observation_id,)).fetchall()
    if posted:
        for event in posted:
            _ensure_parse_diff_issue(
                conn, event_id=event["event_id"],
                origin_period=event["origin_period"])
            audit(conn, action="parse_observation",
                  result="posted_projection_frozen",
                  event_id=event["event_id"],
                  evidence_id=evidence_id,
                  decision=json.dumps(
                      {"observation_id": observation_id,
                       "old_fingerprint":
                           existing["observation_fingerprint"],
                       "new_fingerprint": fingerprint,
                       "new_snapshot_parse_run": parse_run_id,
                       "parser_version": parser_version},
                      ensure_ascii=False))
        return observation_id, identity_key, fingerprint

    old_normalized = json.loads(existing["normalized_fields"])
    diff = {k: {"old": old_normalized.get(k), "new": v}
            for k, v in obs.normalized_fields.items()
            if old_normalized.get(k) != v}
    conn.execute(
        "UPDATE observation SET observation_fingerprint=?, raw_fields=?,"
        " normalized_fields=?, field_confidence=?, parse_warnings=?"
        " WHERE observation_id=?",
        (fingerprint, json.dumps(obs.raw_fields, ensure_ascii=False),
         json.dumps(obs.normalized_fields, ensure_ascii=False),
         json.dumps(obs.field_confidence, ensure_ascii=False),
         json.dumps(obs.parse_warnings, ensure_ascii=False),
         observation_id),
    )
    audit(conn, action="parse_observation", result="projection_updated",
          evidence_id=evidence_id,
          decision=json.dumps({"observation_id": observation_id,
                               "diff": diff,
                               "parser_version": parser_version},
                              ensure_ascii=False, default=str))
    return observation_id, identity_key, fingerprint


def persist_external_observation(conn: sqlite3.Connection, obs, *,
                                 evidence_id: str, parser_version: str,
                                 parse_run_id: str, identity_key: str,
                                 capture_id: str | None = None) -> str:
    """持久化已由受信导入边界校验的外部观察。

    身份命名空间由调用方按来源合同计算；平台流水号只保存真实外部 ID。
    本函数仍复用正式观察的投影、posted 冻结和审计逻辑。
    """
    observation_id, _, _ = _upsert_observation(
        conn, obs, evidence_id=evidence_id, capture_id=capture_id,
        parser_version=parser_version, parse_run_id=parse_run_id,
        identity_key=identity_key)
    return observation_id


def parse_evidence(conn: sqlite3.Connection, ctx, *,
                   source, capture_id: str,
                   parser_version: str | None = None) -> ParseOutcome:
    """从本地证据解析并落库观察。新版本重放只读本地证据，不调用适配器。"""
    rec = conn.execute(
        "SELECT * FROM capture_record WHERE capture_id=?",
        (capture_id,)).fetchone()
    evidence_id = rec["evidence_id"]
    version = parser_version or rec["parser_version"]

    run = _get_or_create_parse_run(
        conn, evidence_id=evidence_id, capture_id=capture_id,
        parser_version=version)

    if run["status"] == ParseRunStatus.SUCCEEDED.value:
        payload = json.loads(run["result_payload"])
        return ParseOutcome(
            ok=True, reused=True,
            parsed_count=payload["summary"]["parsed_count"],
            declared_count=payload["summary"].get("declared_count"),
            adapter_warnings=payload["summary"].get("adapter_warnings", []))
    if run["status"] == ParseRunStatus.FAILED_DETERMINISTIC.value:
        # 确定性失败同版本不重试（parse_same_response）
        problems = (run["error"] or "").split(";")
        return ParseOutcome(ok=False, reused=True, problems=problems,
                            gap_reason=_gap_reason_for(problems))

    # running：新建或崩溃残留，幂等执行
    parse_fn = PARSER_REGISTRY.get((source.source_type, version))
    raw = ctx.evidence_store.read(conn, evidence_id)
    try:
        if parse_fn is None:
            raise ParseFailure(
                f"no_parser:{source.source_type}/{version}")
        result = parse_fn(raw, platform=source.source_id,
                          account=source.account_id)
        problems = _integrity_problems(
            result, range_start=rec["requested_range_start"],
            range_end=rec["requested_range_end"],
            source_type=source.source_type)
    except ParseFailure as exc:
        problems = str(exc).split(";")
        _finalize_run(conn, run["parse_run_id"],
                      status=ParseRunStatus.FAILED_DETERMINISTIC.value,
                      error=";".join(problems))
        audit(conn, action="parse_run", result="failed_deterministic",
              evidence_id=evidence_id,
              decision=json.dumps({"problems": problems,
                                   "parser_version": version}))
        return ParseOutcome(ok=False, problems=problems,
                            gap_reason="parse_failed")
    except Exception as exc:
        # 非 ParseFailure 解析异常兜底（不捕 BaseException）：
        # 只落安全码，绝不回显异常原文；由 capture 既有失败路径登记缺口
        problems = [f"parser_exception:{type(exc).__name__}"]
        _finalize_run(conn, run["parse_run_id"],
                      status=ParseRunStatus.FAILED_DETERMINISTIC.value,
                      error=";".join(problems))
        audit(conn, action="parse_run", result="failed_deterministic",
              evidence_id=evidence_id,
              decision=json.dumps({"problems": problems,
                                   "parser_version": version}))
        return ParseOutcome(ok=False, problems=problems,
                            gap_reason="parse_failed")

    if problems:
        _finalize_run(conn, run["parse_run_id"],
                      status=ParseRunStatus.FAILED_DETERMINISTIC.value,
                      error=";".join(problems))
        audit(conn, action="parse_run", result="integrity_failed",
              evidence_id=evidence_id,
              decision=json.dumps({"problems": problems,
                                   "parser_version": version}))
        gap_reason = _gap_reason_for(problems)
        return ParseOutcome(ok=False, problems=problems,
                            parsed_count=len(result.observations),
                            declared_count=result.declared_count,
                            adapter_warnings=result.adapter_warnings,
                            gap_reason=gap_reason)

    snapshots = []
    conn.execute("BEGIN")
    try:
        for obs in result.observations:
            observation_id, identity_key, fingerprint = _upsert_observation(
                conn, obs, evidence_id=evidence_id, capture_id=capture_id,
                parser_version=version,
                parse_run_id=run["parse_run_id"])
            snapshots.append(_snapshot(obs, observation_id, identity_key,
                                       fingerprint))
        payload = {
            "parser": {"source_type": source.source_type,
                       "parser_version": version},
            "summary": {"parsed_count": len(result.observations),
                        "declared_count": result.declared_count,
                        "warning_count": sum(
                            len(o.parse_warnings)
                            for o in result.observations),
                        "empty_declared": result.empty_declared,
                        "adapter_warnings": result.adapter_warnings},
            "observations": snapshots,
        }
        _finalize_run(conn, run["parse_run_id"],
                      status=ParseRunStatus.SUCCEEDED.value,
                      result_payload=json.dumps(payload, ensure_ascii=False))
        audit(conn, action="parse_run", result="succeeded",
              evidence_id=evidence_id,
              decision=json.dumps({"parsed_count": len(result.observations),
                                   "parser_version": version}))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return ParseOutcome(ok=True, parsed_count=len(result.observations),
                        declared_count=result.declared_count,
                        adapter_warnings=result.adapter_warnings)
