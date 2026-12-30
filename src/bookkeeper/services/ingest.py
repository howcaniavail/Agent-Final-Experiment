"""观察注入（tests/CLI 专用夹具工厂，M3 起非正式业务入口）。

正式业务路径的观察由 structuring.parse_evidence 从原始证据解析产生；
本模块仅供单元测试隔离状态机/入账语义与本地 CLI 测试入口使用。
来源观察身份：identity_key（structuring.compute_identity_key 单点计算）。
相同身份重复注入 → 复用已存在观察，不生成新观察、不生成新事项。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

from bookkeeper.domain.models import ObservationPayload
from bookkeeper.domain.timeutil import iso, now
from bookkeeper.services.helpers import audit, new_id
from bookkeeper.services.structuring import (
    compute_fingerprint,
    compute_identity_key,
)


def inject_observation(
    conn: sqlite3.Connection, payload: ObservationPayload,
    capture_id: str | None = None,
) -> tuple[str, bool]:
    """注入观察，返回 (observation_id, 是否新建)。重复注入幂等。
    capture_id：M2 采集链路的归属采集记录；M1 合成注入保持 NULL。"""
    raw_location = payload.raw_fields.get("location")
    identity_key = compute_identity_key(
        payload.platform, payload.account, payload.record_type,
        payload.platform_record_id,
        evidence_ref=payload.evidence_ref, raw_location=raw_location)
    row = conn.execute(
        "SELECT observation_id FROM observation WHERE identity_key=?",
        (identity_key,),
    ).fetchone()
    if row:
        audit(
            conn,
            action="inject_observation",
            result="deduplicated",
            decision=json.dumps({"identity_key": identity_key}),
        )
        return row["observation_id"], False

    # M1 合成注入：证据由注入方先行登记，此处只验证引用存在
    evidence = conn.execute(
        "SELECT evidence_id FROM evidence WHERE evidence_id=?",
        (payload.evidence_ref,),
    ).fetchone()
    if evidence is None:
        raise ValueError(
            f"证据未登记，拒绝注入观察: {payload.evidence_ref}"
        )

    observation_id = new_id("obs")
    conn.execute(
        "INSERT INTO observation (observation_id, record_type, platform,"
        " account, platform_record_id, raw_location, observation_fingerprint,"
        " raw_fields, normalized_fields, field_confidence, evidence_ref,"
        " parse_warnings, capture_id, identity_key)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            observation_id,
            payload.record_type,
            payload.platform,
            payload.account,
            payload.platform_record_id,
            raw_location,
            compute_fingerprint(payload.normalized_fields),
            json.dumps(payload.raw_fields, ensure_ascii=False),
            json.dumps(payload.normalized_fields, ensure_ascii=False),
            json.dumps(payload.field_confidence, ensure_ascii=False),
            payload.evidence_ref,
            json.dumps(payload.parse_warnings, ensure_ascii=False),
            capture_id,
            identity_key,
        ),
    )
    audit(
        conn,
        action="inject_observation",
        result="created",
        evidence_id=payload.evidence_ref,
    )
    return observation_id, True


def register_evidence(
    conn: sqlite3.Connection,
    source_id: str,
    source_type: str,
    content: bytes,
    file_ref: str,
    parser_version: str = "m1-synthetic-1.0",
    supplement_reason: str | None = None,
) -> str:
    """登记原始证据（不可变），返回 evidence_id。相同内容+来源幂等。"""
    content_hash = hashlib.sha256(content).hexdigest()
    row = conn.execute(
        "SELECT evidence_id FROM evidence"
        " WHERE source_id=? AND content_hash=?",
        (source_id, content_hash),
    ).fetchone()
    if row:
        return row["evidence_id"]
    evidence_id = new_id("evi")
    conn.execute(
        "INSERT INTO evidence (evidence_id, source_id, source_type,"
        " content_hash, file_ref, captured_at, parser_version,"
        " supplement_reason) VALUES (?,?,?,?,?,?,?,?)",
        (evidence_id, source_id, source_type, content_hash, file_ref,
         iso(now()), parser_version, supplement_reason),
    )
    audit(conn, action="register_evidence", result="created",
          evidence_id=evidence_id)
    return evidence_id
