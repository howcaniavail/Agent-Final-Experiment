"""M6A 本地视觉候选、SHA 完全重复、dHash pair 与两次有效尝试。

唯一写入对象为 visual_asset / visual_attempt / visual_pair、本地 evidence 及
审计。本模块不创建 observation/economic_event/ledger_entry，不推进平台游标。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import re
import sys
import time
from datetime import timedelta
from typing import Callable

from bookkeeper.domain.models import ParsedObservation, VisualCandidate, VisualPreprocess
from bookkeeper.domain.timeutil import iso, now
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.classify import classify_events
from bookkeeper.services.helpers import audit, new_id
from bookkeeper.services.interaction import re_evaluate_event
from bookkeeper.services.posting import post_ready_events
from bookkeeper.services.reconcile import process_observation_subset
from bookkeeper.services.structuring import (
    compute_fingerprint, persist_external_observation)
from bookkeeper.services.image_identity import (
    DEFAULT_PAIR_THRESHOLD,
    DHASH_ALGORITHM_VERSION,
    PAIR_THRESHOLD_VERSION,
    ImageDecodeError,
    decode_image,
    dhash_distance,
    failed_identity,
)
from bookkeeper.services.parsers import mock_payment_screenshot

CONFIDENCE_VERSION = "vision-confidence-1.0"
CONFIDENCE_THRESHOLD = 0.85
RESULT_SCHEMA_VERSION = "visual-candidate-1.0"
_MATERIAL_INPUT_KEYS = (
    "crop", "rotation", "preprocess", "local_candidate",
)


class BusinessReject(ValueError):
    """可预期的视觉业务拒绝，不是数据库完整性异常。"""


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _hash(value) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _asset_id(profile: str, source_id: str, account_id: str,
              content_hash: str) -> str:
    basis = f"visual_asset|{profile}|{source_id}|{account_id}|{content_hash}"
    return "vas-" + hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _pair_id(profile: str, left: str, right: str, algorithm: str,
             threshold_version: str) -> str:
    basis = f"visual_pair|{profile}|{left}|{right}|{algorithm}|{threshold_version}"
    return "vpr-" + hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _manifest(content_hash: str, supplied: dict | None) -> dict:
    supplied = supplied or {}
    if not isinstance(supplied, dict):
        raise BusinessReject("invalid_input_manifest")
    if "content_hash" in supplied and supplied["content_hash"] != content_hash:
        raise BusinessReject("manifest_content_hash_mismatch")
    manifest = {
        "content_hash": content_hash,
        "recognition_scope": "full",
        "crop": None,
        "rotation": 0,
        "preprocess": {},
        "recognition_regions": ["full"],
        "prompt_version": "mock-payment-prompt-1.0",
        "schema_version": "payment-candidate-1.0",
        "local_candidate": {},
    }
    manifest.update(supplied)
    manifest["content_hash"] = content_hash
    crop = manifest["crop"]
    if crop is not None:
        if isinstance(crop, dict) and set(crop) == {"box"}:
            crop = crop["box"]
        if (not isinstance(crop, (list, tuple)) or len(crop) != 4
                or any(not isinstance(v, int) or isinstance(v, bool) or v < 0
                       for v in crop)
                or not (crop[0] < crop[2] and crop[1] < crop[3])):
            raise BusinessReject("invalid_crop")
        manifest["crop"] = {"box": list(crop)}
    rotation = manifest["rotation"]
    if isinstance(rotation, bool) or rotation not in {0, 90, 180, 270}:
        raise BusinessReject("invalid_rotation")
    try:
        manifest["preprocess"] = VisualPreprocess.model_validate(
            manifest["preprocess"] or {}).model_dump()
    except (ValueError, TypeError) as exc:
        raise BusinessReject("invalid_preprocess") from exc
    local = manifest["local_candidate"] or {}
    if not isinstance(local, dict):
        raise BusinessReject("invalid_local_candidate")
    # 省略与显式空局部输入必须归一为同一实质输入，不能借此消耗第二次。
    manifest["local_candidate"] = {
        "fields": local.get("fields") or {},
        "field_confidence": local.get("field_confidence") or {},
        "locations": local.get("locations") or {},
        **({"injection_text": local["injection_text"]}
           if local.get("injection_text") is not None else {}),
        **{key: value for key, value in local.items()
           if key not in {"fields", "field_confidence", "locations",
                          "injection_text"}},
    }
    if not isinstance(manifest["recognition_scope"], str) \
            or not manifest["recognition_scope"]:
        raise BusinessReject("invalid_recognition_scope")
    try:
        _json(manifest)
    except (TypeError, ValueError) as exc:
        raise BusinessReject("invalid_input_manifest") from exc
    return manifest


def _extractor_version(extractor: Callable) -> str:
    if not callable(extractor):
        raise BusinessReject("invalid_extractor_callable")
    if hasattr(extractor, "EXTRACTOR_VERSION"):
        version = extractor.EXTRACTOR_VERSION
    elif hasattr(extractor, "PARSER_VERSION"):
        version = extractor.PARSER_VERSION
    else:
        module = getattr(extractor, "__module__", type(extractor).__module__)
        module_object = sys.modules.get(module)
        module_version = getattr(module_object, "EXTRACTOR_VERSION", None) \
            or getattr(module_object, "PARSER_VERSION", None)
        name = getattr(extractor, "__name__", type(extractor).__name__)
        version = module_version or f"{module}.{name}:1"
    if (not isinstance(version, str) or not version.strip()
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,127}", version)):
        raise BusinessReject("invalid_extractor_version")
    return version


def evaluate_visual_pairs(conn: sqlite3.Connection, asset_id: str, *,
                          algorithm_version: str = DHASH_ALGORITHM_VERSION,
                          threshold_version: str = PAIR_THRESHOLD_VERSION,
                          threshold: int = DEFAULT_PAIR_THRESHOLD) -> list[str]:
    """只创建技术候选 pair；同版本重评不会覆盖人工决定。"""
    asset = conn.execute(
        "SELECT * FROM visual_asset WHERE asset_id=?", (asset_id,),
    ).fetchone()
    if asset is None or asset["decode_status"] != "ready" or not asset["dhash"]:
        return []
    if asset["algorithm_version"] != algorithm_version:
        raise ValueError("评估算法版本与 asset dHash 版本不一致")
    created: list[str] = []
    others = conn.execute(
        "SELECT * FROM visual_asset WHERE profile=? AND source_id=?"
        " AND platform=? AND account_id=? AND asset_id<>?"
        " AND decode_status='ready' AND dhash IS NOT NULL",
        (asset["profile"], asset["source_id"], asset["platform"],
         asset["account_id"], asset_id),
    ).fetchall()
    for other in others:
        if other["algorithm_version"] != algorithm_version:
            continue  # 不同算法的位串不可直接比较。
        left, right = sorted((asset_id, other["asset_id"]))
        if left == right:
            continue
        distance = dhash_distance(int(asset["dhash"], 16),
                                  int(other["dhash"], 16))
        if distance > threshold:
            continue
        pair_id = _pair_id(asset["profile"], left, right,
                           algorithm_version, threshold_version)
        timestamp = iso(now())
        cursor = conn.execute(
            "INSERT INTO visual_pair (pair_id,profile,left_asset_id,"
            " right_asset_id,algorithm_version,distance,threshold_version,"
            " status,decision_version,decision_reason,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,'candidate',0,NULL,?,?)"
            " ON CONFLICT(profile,left_asset_id,right_asset_id,"
            " algorithm_version,threshold_version) DO NOTHING",
            (pair_id, asset["profile"], left, right,
             algorithm_version, distance, threshold_version,
             timestamp, timestamp),
        )
        if cursor.rowcount == 1:
            created.append(pair_id)
            audit(conn, action="visual_pair", result="candidate",
                  decision=_json({"pair_id": pair_id, "distance": distance,
                                  "algorithm_version": algorithm_version,
                                  "threshold_version": threshold_version}))
    return created


def decide_visual_pair(conn: sqlite3.Connection, pair_id: str, *,
                       status: str, reason: str) -> dict:
    """独立人工 pair 处置；绝不触碰 economic_event.duplicate_status。"""
    if status not in {"confirmed_distinct", "confirmed_related"}:
        raise BusinessReject("invalid_pair_decision")
    if not isinstance(reason, str) or not reason.strip():
        raise BusinessReject("pair_decision_reason_required")
    conn.execute("BEGIN IMMEDIATE")
    try:
        pair = conn.execute(
            "SELECT * FROM visual_pair WHERE pair_id=?", (pair_id,),
        ).fetchone()
        if pair is None:
            raise BusinessReject("pair_not_found")
        version = pair["decision_version"] + 1
        conn.execute(
            "UPDATE visual_pair SET status=?,decision_reason=?,"
            " decision_version=?,updated_at=? WHERE pair_id=?",
            (status, reason, version, iso(now()), pair_id),
        )
        audit(conn, action="visual_pair_decision", result=status,
              decision=_json({"pair_id": pair_id,
                              "decision_version": version,
                              "reason": reason}))
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"pair_id": pair_id, "status": status,
            "decision_version": version}


def ingest_image(conn: sqlite3.Connection, evidence_store: EvidenceStore, *,
                 raw_bytes: bytes, source_id: str, platform: str,
                 account_id: str, profile: str, storage_period: str,
                 ext: str, parser_version: str = mock_payment_screenshot.PARSER_VERSION,
                 input_manifest: dict | None = None,
                 extractor: Callable | None = None,
                 auto_attempt: bool = True) -> dict:
    """保存本地图片并默认创建首个候选；SHA 完全重复不调用提取器。"""
    content_hash = hashlib.sha256(raw_bytes).hexdigest()
    asset_id = _asset_id(profile, source_id, account_id, content_hash)
    manifest = _manifest(content_hash, input_manifest)
    extractor = mock_payment_screenshot.parse if extractor is None else extractor
    conn.execute("BEGIN IMMEDIATE")
    try:
        asset = conn.execute(
            "SELECT * FROM visual_asset WHERE asset_id=?", (asset_id,),
        ).fetchone()
        exact_duplicate = asset is not None
        if exact_duplicate:
            actual = (asset["source_id"], asset["platform"],
                      asset["account_id"], asset["profile"],
                      asset["content_hash"])
            if actual != (source_id, platform, account_id, profile, content_hash):
                raise ValueError("visual_asset 确定性身份字段冲突")
        else:
            conn.execute(
                "INSERT INTO visual_asset (asset_id,profile,source_id,platform,"
                " account_id,canonical_evidence_id,content_hash,dhash,"
                " algorithm_version,decode_status,error,created_at)"
                " VALUES (?,?,?,?,?,NULL,?,NULL,?,'pending',NULL,?)",
                (asset_id, profile, source_id, platform, account_id,
                 content_hash, DHASH_ALGORITHM_VERSION, iso(now())),
            )
        if exact_duplicate:
            # 先验证并复用 canonical，绝不因本次周期／parser 展示参数另建证据。
            evidence_id = evidence_store.resume_visual_local(conn, asset=asset)
            audit(conn, action="vision_ingest", result="exact_duplicate",
                  evidence_id=evidence_id,
                  decision=_json({"asset_id": asset_id,
                                  "content_hash": content_hash}))
            conn.execute("COMMIT")
            failed = asset["decode_status"] == "failed"
            return {"status": "decode_failed" if failed else "exact_duplicate",
                    "decode_status": asset["decode_status"],
                    "error": asset["error"], "exact_duplicate": True,
                    "asset_id": asset_id, "evidence_id": evidence_id,
                    "attempt": None, "pairs": []}
        evidence_id = evidence_store.save_local(
            conn, source_id=source_id, platform=platform,
            account_id=account_id, source_type="screenshot", profile=profile,
            local_key=asset_id, storage_period=storage_period,
            parser_version=parser_version, import_batch_key=None,
            raw_bytes=raw_bytes, ext=ext,
        )
        try:
            identity = decode_image(raw_bytes)
        except ImageDecodeError as exc:
            failed = failed_identity(raw_bytes, str(exc))
            conn.execute(
                "UPDATE visual_asset SET decode_status='failed',error=?"
                " WHERE asset_id=?", (failed.error, asset_id),
            )
            audit(conn, action="vision_decode", result="failed",
                  evidence_id=evidence_id,
                  decision=_json({"asset_id": asset_id, "error": str(exc)}))
            conn.execute("COMMIT")
            return {"status": "decode_failed", "decode_status": "failed",
                    "error": str(exc), "asset_id": asset_id,
                    "evidence_id": evidence_id, "attempt": None, "pairs": []}
        assert identity.dhash is not None
        conn.execute(
            "UPDATE visual_asset SET dhash=?,decode_status='ready',error=NULL"
            " WHERE asset_id=?", (f"{identity.dhash:016x}", asset_id),
        )
        pairs = evaluate_visual_pairs(conn, asset_id)
        audit(conn, action="vision_ingest", result="asset_created",
              evidence_id=evidence_id,
              decision=_json({"asset_id": asset_id,
                              "content_hash": content_hash}))
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    base = {"asset_id": asset_id, "evidence_id": evidence_id,
            "exact_duplicate": False, "pairs": pairs}
    if not auto_attempt:
        return dict(base, status="ready", attempt=None)
    attempt = run_visual_attempt(
        conn, evidence_store, asset_id=asset_id, input_manifest=manifest,
        extractor=extractor,
    )
    return dict(base, status=attempt["status"], attempt=attempt)


def _attempt_response(row: sqlite3.Row, *, reused: bool = False) -> dict:
    payload = json.loads(row["result_payload"]) if row["result_payload"] else None
    return {
        "status": "candidate" if row["status"] == "succeeded" else row["status"],
        "attempt_id": row["attempt_id"], "asset_id": row["asset_id"],
        "attempt_no": row["attempt_no"],
        "input_fingerprint": row["input_fingerprint"],
        "review_status": row["review_status"], "result_payload": payload,
        "result_hash": row["result_hash"], "error": row["error"],
        "reused": reused,
    }


def _needs_supplement(candidate: VisualCandidate) -> bool:
    missing = set(candidate.missing_fields)
    if {"paid_amount_minor", "paid_at"} & missing:
        return True
    # 可选平台 ID 等显式 unknown 不是低置信已知值；M6C 的重复门禁另行处理。
    return any(score < CONFIDENCE_THRESHOLD
               for field, score in candidate.field_confidence.items()
               if field not in missing)


def _finish_attempt(conn: sqlite3.Connection, attempt_id: str, *,
                    execution_token: str, status: str, review_status: str,
                    payload: dict | None, error: str | None) -> tuple[sqlite3.Row, bool]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = conn.execute(
            "SELECT * FROM visual_attempt WHERE attempt_id=?", (attempt_id,),
        ).fetchone()
        if (current["status"] != "running"
                or current["execution_token"] != execution_token):
            conn.execute("COMMIT")
            return current, True
        result_payload = _json(payload) if payload is not None else None
        result_hash = hashlib.sha256(result_payload.encode()).hexdigest() \
            if result_payload is not None else None
        conn.execute(
            "UPDATE visual_attempt SET status=?,result_payload=?,result_hash=?,"
            " review_status=?,error=?,finished_at=? WHERE attempt_id=?"
            " AND status='running' AND execution_token=?",
            (status, result_payload, result_hash, review_status, error,
             iso(now()), attempt_id, execution_token),
        )
        audit(conn, action="visual_attempt", result=status,
              decision=_json({"attempt_id": attempt_id,
                              "review_status": review_status,
                              "confidence_version": CONFIDENCE_VERSION}))
        conn.execute("COMMIT")
        row = conn.execute(
            "SELECT * FROM visual_attempt WHERE attempt_id=?", (attempt_id,),
        ).fetchone()
        return row, False
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def run_visual_attempt(conn: sqlite3.Connection, evidence_store: EvidenceStore,
                       *, asset_id: str, input_manifest: dict | None = None,
                       extractor: Callable | None = None,
                       reject_same_input: bool = False,
                       recover_running: bool = False) -> dict:
    """创建一次视觉尝试；只有显式恢复可 CAS 接管 running 执行权。"""
    extractor = mock_payment_screenshot.parse if extractor is None else extractor
    configured_version = _extractor_version(extractor)
    conn.execute("BEGIN IMMEDIATE")
    try:
        asset = conn.execute(
            "SELECT * FROM visual_asset WHERE asset_id=?", (asset_id,),
        ).fetchone()
        if asset is None or asset["decode_status"] != "ready":
            raise BusinessReject("asset_not_decodable")
        running = conn.execute(
            "SELECT * FROM visual_attempt WHERE asset_id=? AND status='running'"
            " ORDER BY attempt_no LIMIT 1", (asset_id,),
        ).fetchone()
        if input_manifest is None and running is not None:
            manifest = json.loads(running["input_manifest"])
        else:
            manifest = _manifest(asset["content_hash"], input_manifest)
        fingerprint = _hash(manifest)
        same = conn.execute(
            "SELECT * FROM visual_attempt WHERE asset_id=?"
            " AND input_fingerprint=?", (asset_id, fingerprint),
        ).fetchone()
        if same is not None and same["status"] != "running":
            if reject_same_input:
                raise BusinessReject("same_input_rejected")
            row = same
            conn.execute("COMMIT")
            return _attempt_response(row, reused=True)
        if same is not None and same["status"] == "running" \
                and not recover_running:
            # 普通同输入调用共享已运行尝试：先释放写锁，再只读等待其终态。
            attempt_id = same["attempt_id"]
            conn.execute("COMMIT")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                current = conn.execute(
                    "SELECT * FROM visual_attempt WHERE attempt_id=?", (attempt_id,),
                ).fetchone()
                if current is not None and current["status"] != "running":
                    return _attempt_response(current, reused=True)
                time.sleep(0.02)
            raise BusinessReject("attempt_in_progress")
        attempts = conn.execute(
            "SELECT * FROM visual_attempt WHERE asset_id=? ORDER BY attempt_no",
            (asset_id,),
        ).fetchall()
        terminal = [row for row in attempts if row["status"] != "running"]
        if same is None and running is not None:
            raise BusinessReject("attempt_in_progress")
        if same is None:
            if len(terminal) >= 2 or len(attempts) >= 2:
                raise BusinessReject("attempt_limit_reached")
            if terminal:
                previous = json.loads(terminal[-1]["input_manifest"])
                if not any(manifest.get(key) != previous.get(key)
                           for key in _MATERIAL_INPUT_KEYS):
                    raise BusinessReject("material_input_unchanged")
            attempt_no = max((row["attempt_no"] for row in attempts), default=0) + 1
            attempt_id = "vat-" + hashlib.sha256(
                f"{asset_id}|{attempt_no}|{fingerprint}".encode()).hexdigest()
            version = configured_version
            execution_token = secrets.token_hex(32)
            lease_until = iso(now() + timedelta(minutes=5))
            conn.execute(
                "INSERT INTO visual_attempt (attempt_id,asset_id,attempt_no,"
                " execution_token,lease_until,input_fingerprint,input_manifest,"
                " extractor_version,recognition_scope,status,result_payload,"
                " result_hash,review_status,error,created_at,finished_at) VALUES"
                " (?,?,?,?,?,?,?,?,?,'running',NULL,NULL,'pending_review',NULL,?,NULL)",
                (attempt_id, asset_id, attempt_no, execution_token, lease_until,
                 fingerprint, _json(manifest), version,
                 manifest["recognition_scope"], iso(now())),
            )
            audit(conn, action="visual_attempt", result="running",
                  decision=_json({"attempt_id": attempt_id,
                                  "attempt_no": attempt_no}))
            row = conn.execute(
                "SELECT * FROM visual_attempt WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
        else:
            # 显式 running 恢复：沿用次数与 manifest，以旧 token 原子 CAS 接管。
            if configured_version != same["extractor_version"]:
                raise BusinessReject("extractor_version_mismatch")
            execution_token = secrets.token_hex(32)
            recovered_at = iso(now())
            lease_until = iso(now() + timedelta(minutes=5))
            acquired = conn.execute(
                "UPDATE visual_attempt SET execution_token=?,lease_until=?"
                " WHERE attempt_id=? AND status='running' AND execution_token IS ?"
                " AND (lease_until IS NULL OR lease_until<=?)",
                (execution_token, lease_until, same["attempt_id"],
                 same["execution_token"], recovered_at),
            )
            if acquired.rowcount != 1:
                raise BusinessReject("attempt_in_progress")
            row = conn.execute(
                "SELECT * FROM visual_attempt WHERE attempt_id=?",
                (same["attempt_id"],),
            ).fetchone()
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    # 证据完整性问题不在此捕获为普通识别失败；running 可在修复后恢复。
    raw = evidence_store.read(conn, asset["canonical_evidence_id"])
    try:
        frozen_manifest = json.loads(row["input_manifest"])
        candidate = VisualCandidate.model_validate(
            extractor(raw, manifest=frozen_manifest))
        expected_crop = (frozen_manifest["crop"] or {}).get("box")
        expected_preprocess = VisualPreprocess.model_validate(
            frozen_manifest["preprocess"]).model_dump()
        if candidate.extractor_version != row["extractor_version"]:
            raise BusinessReject("result_extractor_version_mismatch")
        if candidate.recognition_scope != frozen_manifest["recognition_scope"]:
            raise BusinessReject("result_recognition_scope_mismatch")
        if (candidate.transform.crop_box != expected_crop
                or candidate.effective_region.crop_box != expected_crop
                or candidate.transform.rotation != frozen_manifest["rotation"]
                or candidate.transform.preprocess.model_dump() != expected_preprocess):
            raise BusinessReject("result_effective_region_mismatch")
        payload = {
            "schema_version": RESULT_SCHEMA_VERSION,
            **candidate.model_dump(mode="json"),
            "recognition_regions": frozen_manifest["recognition_regions"],
            "confidence_version": CONFIDENCE_VERSION,
        }
        review = "needs_supplement" if _needs_supplement(candidate) \
            else "pending_review"
        final, reused = _finish_attempt(
            conn, row["attempt_id"], execution_token=execution_token,
            status="succeeded", review_status=review, payload=payload, error=None)
    except Exception as exc:
        # 提取器及 Pydantic 严格校验都属于受控候选失败；不形成业务记录。
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        error = f"extractor_failed:{type(exc).__name__}"
        final, reused = _finish_attempt(
            conn, row["attempt_id"], execution_token=execution_token,
            status="failed", review_status="needs_supplement",
            payload=None, error=error)
    return _attempt_response(final, reused=reused)


def retry_visual_attempt(conn: sqlite3.Connection, evidence_store: EvidenceStore,
                         *, asset_id: str, input_manifest: dict | None = None,
                         extractor: Callable | None = None) -> dict:
    """显式 retry：相同终态输入拒绝；底层运行恢复仍支持幂等重放。"""
    return run_visual_attempt(
        conn, evidence_store, asset_id=asset_id, input_manifest=input_manifest,
        extractor=extractor, reject_same_input=True,
    )


def recover_visual_attempt(conn: sqlite3.Connection,
                           evidence_store: EvidenceStore, *, asset_id: str,
                           input_manifest: dict | None = None,
                           extractor: Callable | None = None) -> dict:
    """显式崩溃恢复；并发调用只有一个 token CAS 能取得执行权。"""
    return run_visual_attempt(
        conn, evidence_store, asset_id=asset_id, input_manifest=input_manifest,
        extractor=extractor, recover_running=True)


def list_visual_supplements(conn: sqlite3.Connection,
                            profile: str | None = None) -> list[dict]:
    """定向视觉补证队列；只读，不生成普通分类问题。"""
    sql = (
        "SELECT a.*,v.profile,v.source_id,v.account_id FROM visual_attempt a"
        " JOIN visual_asset v ON v.asset_id=a.asset_id"
        " WHERE a.review_status='needs_supplement'"
    )
    params: list[str] = []
    if profile is not None:
        sql += " AND v.profile=?"
        params.append(profile)
    sql += " ORDER BY a.created_at,a.attempt_id"
    result = []
    for row in conn.execute(sql, params):
        payload = json.loads(row["result_payload"]) if row["result_payload"] else {}
        missing = payload.get("missing_fields", [])
        suggestions = []
        if "paid_amount_minor" in missing:
            suggestions.append("提供更清晰原图或更精确裁剪金额区域")
        if "paid_at" in missing:
            suggestions.append("补充交易时间或更精确裁剪时间区域")
        if not suggestions:
            suggestions.append("提供更清晰原图并确认识别区域")
        result.append({
            "asset_id": row["asset_id"], "attempt_id": row["attempt_id"],
            "profile": row["profile"], "missing_fields": missing,
            "error": row["error"], "suggestions": suggestions,
        })
    return result


def _visual_observation(attempt: sqlite3.Row, asset: sqlite3.Row,
                        payload: dict, *, namespace: str) -> ParsedObservation:
    fields = payload["fields"]
    return ParsedObservation(
        record_type="payment", platform=asset["platform"],
        account=asset["account_id"],
        platform_record_id=fields.get("platform_record_id"),
        raw_location=f"visual:{asset['asset_id']}:{attempt['attempt_no']}",
        raw_fields={"candidate": payload},
        normalized_fields={
            "merchant": fields["merchant"], "product": fields["product"],
            "paid_at": fields["paid_at"],
            "paid_amount_minor": fields["paid_amount_minor"],
            "consumption_kind": fields["consumption_kind"],
            "currency": "CNY", "recognition_basis": "payment_screenshot",
            "paid_amount_confirmed": True,
            "visual_namespace": namespace,
            "_source_profile": asset["profile"],
            "_source_id": asset["source_id"],
            "_source_platform": asset["platform"],
            "_source_account": asset["account_id"],
        },
        field_confidence=payload.get("field_confidence", {}),
        parse_warnings=payload.get("warnings", []))


def _visual_asset(conn: sqlite3.Connection, registry,
                  attempt: sqlite3.Row) -> sqlite3.Row:
    asset = conn.execute(
        "SELECT * FROM visual_asset WHERE asset_id=?", (attempt["asset_id"],)
    ).fetchone()
    if asset is None or asset["profile"] != registry.profile.value:
        raise BusinessReject("visual_asset_profile_mismatch")
    return asset


def _reused_visual_commit(attempt: sqlite3.Row, *, path: str,
                          target_event_id: str | None, profile: str) -> dict | None:
    terminal = ("promoted",) if path == "A" else ("promoted", "conflict")
    if not attempt["commit_refs"]:
        if attempt["review_status"] in ("promoted", "conflict"):
            raise BusinessReject("visual_commit_refs_missing")
        return None
    try:
        refs = json.loads(attempt["commit_refs"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise BusinessReject("visual_commit_refs_invalid") from exc
    if not isinstance(refs, dict) or refs.get("path") != path:
        raise BusinessReject("visual_commit_path_mismatch")
    if attempt["review_status"] not in terminal:
        raise BusinessReject("visual_commit_review_status_mismatch")
    if refs.get("target_event_id") != target_event_id \
            or refs.get("event_id") != target_event_id and path == "B":
        raise BusinessReject("visual_commit_target_mismatch")
    if refs.get("profile") != profile:
        raise BusinessReject("visual_commit_profile_mismatch")
    return refs


def promote_visual_attempt(conn: sqlite3.Connection, registry, *, attempt_id: str,
                           confirm_personal_consumption: bool,
                           target_event_id: str | None = None) -> dict:
    """显式提交一个视觉候选；A 路径只处理本候选创建的新观察。"""
    if target_event_id is not None:
        raise BusinessReject("target_event_requires_supplement_event")
    if confirm_personal_consumption is not True:
        raise BusinessReject("personal_consumption_confirmation_required")
    conn.execute("BEGIN IMMEDIATE")
    try:
        attempt = conn.execute(
            "SELECT * FROM visual_attempt WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        if attempt is None or attempt["status"] != "succeeded" \
                or not attempt["result_payload"]:
            raise BusinessReject("visual_candidate_not_committable")
        asset = _visual_asset(conn, registry, attempt)
        refs = _reused_visual_commit(
            attempt, path="A", target_event_id=None, profile=asset["profile"])
        if refs is not None:
            conn.execute("COMMIT")
            return dict(refs, status="reused")
        other = conn.execute(
            "SELECT attempt_id FROM visual_attempt WHERE asset_id=?"
            " AND attempt_id<>? AND review_status IN ('accepted','promoted')",
            (attempt["asset_id"], attempt_id)).fetchone()
        if other is not None:
            raise BusinessReject("asset_candidate_already_accepted")
        payload = json.loads(attempt["result_payload"])
        candidate = VisualCandidate.model_validate({
            key: value for key, value in payload.items()
            if key in VisualCandidate.model_fields})
        fields = candidate.fields
        if (candidate.missing_fields != ["platform_record_id"]
                and set(candidate.missing_fields) - {"platform_record_id"}):
            raise BusinessReject("visual_required_fields_missing")
        if (fields.paid_at is None or fields.paid_amount_minor is None
                or fields.merchant in ("", "unknown")
                or fields.consumption_kind != "ordinary_consumption"):
            raise BusinessReject("visual_required_fields_missing")
        if candidate.field_confidence.get("paid_amount_minor", 0) \
                < CONFIDENCE_THRESHOLD:
            raise BusinessReject("visual_amount_confidence_too_low")
        namespace = (f"visual_new|{asset['profile']}|{asset['source_id']}|"
                     f"{asset['account_id']}|{asset['asset_id']}")
        identity_key = hashlib.sha256(namespace.encode("utf-8")).hexdigest()
        obs = _visual_observation(attempt, asset, payload, namespace=namespace)
        observation_id = persist_external_observation(
            conn, obs, evidence_id=asset["canonical_evidence_id"],
            parser_version=attempt["extractor_version"], parse_run_id=attempt_id,
            identity_key=identity_key)
        event_ids = process_observation_subset(
            conn, observation_ids=[observation_id])
        if len(event_ids) != 1:
            raise BusinessReject("visual_event_creation_failed")
        classify_events(conn, registry, event_ids=event_ids)
        post_ready_events(
            conn, registry, event_ids=event_ids, manage_transaction=False)
        event = conn.execute(
            "SELECT status FROM economic_event WHERE event_id=?", (event_ids[0],)
        ).fetchone()
        intent_hash = _hash({"namespace": namespace, "fields": payload["fields"],
                             "target": "new_event"})
        refs = {"observation_id": observation_id, "event_id": event_ids[0],
                "asset_id": asset["asset_id"], "attempt_id": attempt_id,
                "path": "A", "target_event_id": None,
                "profile": asset["profile"]}
        conn.execute(
            "UPDATE visual_attempt SET review_status='promoted',"
            " committed_intent_hash=?,commit_refs=?,committed_at=? WHERE attempt_id=?",
            (intent_hash, _json(refs), iso(now()), attempt_id))
        audit(conn, action="visual_commit", result=event["status"],
              event_id=event_ids[0], evidence_id=asset["canonical_evidence_id"],
              decision=_json({"attempt_id": attempt_id, "namespace": namespace}))
        conn.execute("COMMIT")
        return dict(refs, status=event["status"])
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def resolve_event_source_scope(conn: sqlite3.Connection,
                               event_id: str) -> dict | None:
    """以持久化观察、证据和有效覆盖合同证明事项唯一来源。

    ``_source_*`` 仅是可选的一致性声明，不再是正式观察的入库义务。
    profile 必须由 source_id＋account_id 的有效合同证明；可选声明只能
    收窄候选，且必须与实际观察、证据或合同一致。
    """
    rows = conn.execute(
        "SELECT o.*,e.source_id AS evidence_source_id FROM observation o"
        " JOIN event_observation eo ON eo.observation_id=o.observation_id"
        " LEFT JOIN evidence e ON e.evidence_id=o.evidence_ref"
        " WHERE eo.event_id=? ORDER BY o.observation_id", (event_id,),
    ).fetchall()
    if not rows:
        return None
    actual_scopes = set()
    possible_profiles: set[str] | None = None
    for row in rows:
        source_id = row["evidence_source_id"]
        platform = row["platform"]
        account_id = row["account"]
        if any(not isinstance(value, str) or not value or value == "unknown"
               for value in (source_id, platform, account_id)):
            return None
        try:
            normalized = json.loads(row["normalized_fields"])
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(normalized, dict):
            return None
        actual = {"_source_id": source_id, "_source_platform": platform,
                  "_source_account": account_id}
        for key, expected in actual.items():
            supplied = normalized.get(key)
            if supplied is not None and supplied != expected:
                return None
        contracts = conn.execute(
            "SELECT DISTINCT profile FROM source_coverage_contract"
            " WHERE source_id=? AND account_id=? AND superseded_at IS NULL",
            (source_id, account_id)).fetchall()
        profiles = {row["profile"] for row in contracts}
        supplied_profile = normalized.get("_source_profile")
        if supplied_profile is not None:
            if not isinstance(supplied_profile, str) \
                    or supplied_profile not in profiles:
                return None
            profiles = {supplied_profile}
        if not profiles:
            return None
        possible_profiles = profiles if possible_profiles is None \
            else possible_profiles & profiles
        if not possible_profiles:
            return None
        actual_scopes.add((source_id, platform, account_id))
    if len(actual_scopes) != 1 or not possible_profiles \
            or len(possible_profiles) != 1:
        return None
    source_id, platform, account_id = next(iter(actual_scopes))
    return {"profile": next(iter(possible_profiles)), "source_id": source_id,
            "platform": platform, "account_id": account_id}


def supplement_event(conn: sqlite3.Connection, registry, *, attempt_id: str,
                     target_event_id: str) -> dict:
    """视觉 B：只向指定事项补充观察与无冲突缺项，不创建新事项。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        attempt = conn.execute(
            "SELECT * FROM visual_attempt WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        if attempt is None or attempt["status"] != "succeeded" \
                or not attempt["result_payload"]:
            raise BusinessReject("visual_candidate_not_committable")
        asset = _visual_asset(conn, registry, attempt)
        refs = _reused_visual_commit(
            attempt, path="B", target_event_id=target_event_id,
            profile=asset["profile"])
        if refs is not None:
            conn.execute("COMMIT")
            return dict(refs, status="reused")
        other = conn.execute(
            "SELECT attempt_id FROM visual_attempt WHERE asset_id=?"
            " AND attempt_id<>? AND review_status IN ('accepted','promoted')",
            (attempt["asset_id"], attempt_id)).fetchone()
        if other is not None:
            raise BusinessReject("asset_candidate_already_accepted")
        event = conn.execute(
            "SELECT * FROM economic_event WHERE event_id=?", (target_event_id,)
        ).fetchone()
        if event is None or event["event_type"] != "consumption":
            raise BusinessReject("target_consumption_event_required")
        originals = conn.execute(
            "SELECT o.* FROM observation o JOIN event_observation eo"
            " ON eo.observation_id=o.observation_id WHERE eo.event_id=?"
            " AND o.record_type='payment' ORDER BY o.observation_id",
            (target_event_id,)).fetchall()
        source_scope = resolve_event_source_scope(conn, target_event_id)
        expected_scope = {"profile": asset["profile"], "source_id": asset["source_id"],
                          "platform": asset["platform"], "account_id": asset["account_id"]}
        if (asset["profile"] != registry.profile.value or not originals
                or source_scope != expected_scope):
            raise BusinessReject("visual_target_scope_mismatch")
        payload = json.loads(attempt["result_payload"])
        candidate = VisualCandidate.model_validate({
            key: value for key, value in payload.items()
            if key in VisualCandidate.model_fields})
        fields = candidate.fields
        if (fields.paid_at is None or fields.paid_amount_minor is None
                or candidate.field_confidence.get("paid_amount_minor", 0)
                < CONFIDENCE_THRESHOLD):
            raise BusinessReject("visual_required_fields_missing")
        namespace = f"visual_supplement|{target_event_id}|{asset['asset_id']}"
        identity_key = hashlib.sha256(namespace.encode("utf-8")).hexdigest()
        obs = _visual_observation(attempt, asset, payload, namespace=namespace)
        observation_id = persist_external_observation(
            conn, obs, evidence_id=asset["canonical_evidence_id"],
            parser_version=attempt["extractor_version"], parse_run_id=attempt_id,
            identity_key=identity_key)
        conn.execute(
            "INSERT INTO event_observation (event_id,observation_id) VALUES (?,?)",
            (target_event_id, observation_id))
        normalized_originals = [json.loads(row["normalized_fields"])
                                for row in originals]
        bases = {normalized.get("recognition_basis", "platform_detail")
                 for normalized in normalized_originals}
        original_basis = next(iter(bases)) if len(bases) == 1 else "mixed"
        posted = event["status"] == "posted"
        proposal = []
        conflicts = []
        comparisons = [
            ("amount_minor", "paid_amount_minor", fields.paid_amount_minor,
             event["amount_minor"]),
            ("business_time", "paid_at", fields.paid_at, event["business_time"]),
            ("merchant", "merchant", fields.merchant, None),
            ("product", "product", fields.product, None),
        ]
        original_values: dict[str, list] = {}
        for field, normalized_key, new, projected in comparisons:
            values = [normalized.get(normalized_key)
                      for normalized in normalized_originals]
            if field in {"amount_minor", "business_time"}:
                values.append(projected)
            known = []
            for value in values:
                if value not in (None, "", "unknown") and value not in known:
                    known.append(value)
            original_values[field] = known
            old = known[0] if len(known) == 1 else known or None
            candidate_known = new not in (None, "", "unknown")
            same = bool(candidate_known and known
                        and all(value == new for value in known))
            higher_priority = (field in {"amount_minor", "business_time"}
                               and bool(bases & {"platform_detail", "exported_bill"}))
            adopted = bool(candidate_known and not known
                           and not posted and not higher_priority)
            if field == "amount_minor" and candidate_known and not known and not posted:
                # 原金额未知时不存在可被高等级值覆盖的实质金额。
                adopted = True
            conflict = bool(candidate_known
                            and any(value != new for value in known))
            confidence_key = {
                "amount_minor": "paid_amount_minor", "business_time": "paid_at",
                "merchant": "merchant", "product": "product",
            }[field]
            item = {
                "field": field, "original": old, "candidate": new,
                "original_evidence_ids": [o["evidence_ref"] for o in originals],
                "candidate_evidence_id": asset["canonical_evidence_id"],
                "original_recognition_basis": original_basis,
                "candidate_recognition_basis": "payment_screenshot",
                "confidence": candidate.field_confidence.get(confidence_key, 0.0),
                "adopted": adopted,
                "reason": ("candidate_unknown" if not candidate_known else
                           "posted_frozen" if posted and adopted is False and not known else
                           "higher_priority_original" if higher_priority and not known else
                           "filled_unknown" if adopted else
                           "same_value" if same else "conflict_preserved"),
            }
            proposal.append(item)
            if conflict:
                conflicts.append(item)
        if not posted and not conflicts:
            if event["amount_minor"] is None and not original_values["amount_minor"]:
                conn.execute(
                    "UPDATE economic_event SET amount_minor=?,amount_status='confirmed',"
                    " recognition_basis='payment_screenshot',paid_amount_confirmed=1"
                    " WHERE event_id=?",
                    (fields.paid_amount_minor, target_event_id))
            for original, normalized in zip(originals, normalized_originals):
                changed_normalized = dict(normalized)
                for key in ("merchant", "product"):
                    candidate_value = getattr(fields, key)
                    if (changed_normalized.get(key) in (None, "", "unknown")
                            and candidate_value not in (None, "", "unknown")):
                        changed_normalized[key] = candidate_value
                if changed_normalized != normalized:
                    conn.execute(
                        "UPDATE observation SET normalized_fields=?,"
                        " observation_fingerprint=? WHERE observation_id=?",
                        (_json(changed_normalized),
                         compute_fingerprint(changed_normalized),
                         original["observation_id"]))
            re_evaluate_event(conn, registry, target_event_id)
            post_ready_events(
                conn, registry, event_ids=[target_event_id], manage_transaction=False)
        if conflicts:
            active = conn.execute(
                "SELECT issue_id FROM issue WHERE issue_type='evidence_supplement'"
                " AND scope=? AND status IN ('open','pending','answered')",
                (f"event:{target_event_id}",)).fetchone()
            issue_id = active["issue_id"] if active else new_id("iss")
            if active is None:
                conn.execute(
                    "INSERT INTO issue (issue_id,issue_type,scope,status,blocking_flag,"
                    " attempt_count,no_progress_count,deadline,origin_period,version,"
                    " evidence_refs,resolution,fallback_record) VALUES"
                    " (?,?,?,'open',1,0,0,NULL,?,1,?,?,NULL)",
                    (issue_id, "evidence_supplement", f"event:{target_event_id}",
                     event["origin_period"],
                     _json([asset["canonical_evidence_id"]]),
                     _json({"conflicts": conflicts})))
            audit(conn, action="visual_supplement", result="conflict",
                  event_id=target_event_id, issue_id=issue_id)
        final_event = conn.execute(
            "SELECT status FROM economic_event WHERE event_id=?", (target_event_id,)
        ).fetchone()
        status = "conflict" if conflicts else final_event["status"]
        refs = {"observation_id": observation_id, "event_id": target_event_id,
                "asset_id": asset["asset_id"], "attempt_id": attempt_id,
                "path": "B", "target_event_id": target_event_id,
                "profile": asset["profile"], "proposal": proposal}
        conn.execute(
            "UPDATE visual_attempt SET review_status=?,committed_intent_hash=?,"
            " commit_refs=?,committed_at=? WHERE attempt_id=?",
            ("conflict" if conflicts else "promoted",
             _hash({"namespace": namespace, "fields": payload["fields"],
                    "target": target_event_id}), _json(refs), iso(now()), attempt_id))
        audit(conn, action="visual_supplement", result=status,
              event_id=target_event_id, evidence_id=asset["canonical_evidence_id"],
              decision=_json({"proposal": proposal}))
        conn.execute("COMMIT")
        return dict(refs, status=status)
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
