"""M6C 历史资料提交与初始化恢复。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from copy import deepcopy
from datetime import date
from functools import wraps

from bookkeeper.config import Profile
from bookkeeper.domain.enums import BatchStatus
from bookkeeper.domain.models import ParsedObservation
from bookkeeper.domain.timeutil import iso, now
from bookkeeper.services.batch import get_or_create_batch
from bookkeeper.services.classify import classify_events
from bookkeeper.services.helpers import audit, fault_inject, new_id, record_exception
from bookkeeper.services.md_import import preview_import, _validated_staging_record
from bookkeeper.services.parsers.markdown_import import canonical_json
from bookkeeper.services.posting import PostingConflictError, post_ready_events
from bookkeeper.services.reconcile import process_observation_subset
from bookkeeper.services.refunds import allocate_pending_refunds
from bookkeeper.services.rules import (
    current_imported_ruleset_manifest, effective_registry, with_imported_rules)
from bookkeeper.services.structuring import (
    compute_identity_key, persist_external_observation)
from bookkeeper.state.machines import transition


def _profile_value(profile: Profile | str) -> str:
    return profile.value if isinstance(profile, Profile) else str(profile)


def _serializes_review(function):
    """审核记录、预览、意图与写入共用事务；外层事务仍由调用方所有。"""
    @wraps(function)
    def wrapped(conn: sqlite3.Connection, *args, **kwargs):
        owns_transaction = not conn.in_transaction
        if owns_transaction:
            conn.execute("BEGIN IMMEDIATE")
        try:
            result = function(conn, *args, **kwargs)
            if owns_transaction and conn.in_transaction:
                conn.execute("COMMIT")
            return result
        except BaseException:
            if owns_transaction and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    return wrapped


def _record_run_preview(conn: sqlite3.Connection, record_id: str):
    """绑定记录自己的 parse_run，而非 document 当前 active run。"""
    row = conn.execute(
        "SELECT r.*,d.profile AS document_profile,d.evidence_id,d.init_batch_key"
        " FROM import_record r JOIN import_document d ON d.document_id=r.document_id"
        " WHERE r.record_id=?", (record_id,)).fetchone()
    if row is None:
        raise ValueError("record_missing")
    _validated_staging_record(conn, record_id)
    run = conn.execute(
        "SELECT parser_version FROM parse_run WHERE parse_run_id=? AND status='succeeded'",
        (row["parse_run_id"],)).fetchone()
    if run is None:
        raise PostingConflictError("import_staging_integrity")
    preview = preview_import(
        conn, document_id=row["document_id"], parser_version=run["parser_version"],
        record_ids=[record_id])
    return row, preview


def _intent_hash(row: sqlite3.Row, payload: dict, target: str,
                 document: sqlite3.Row) -> str:
    business = {
        field: payload.get(field, "unknown") for field in (
            "business_date", "amount_minor", "direction", "merchant",
            "category_id", "platform", "account_id", "external_id",
            "merchant_order_no")
    }
    for field, default in (("platform", document["platform"]),
                           ("account_id", document["account_id"])):
        if business[field] in (None, "", "unknown"):
            business[field] = default
    business["currency"] = "CNY"
    intent = {
        "record_key": row["record_key"],
        "target_type": target,
        "business": business,
        "commit_target": "economic_event",
    }
    return hashlib.sha256(canonical_json(intent).encode("utf-8")).hexdigest()


def _observation_for(row: sqlite3.Row, payload: dict,
                     document: sqlite3.Row, *,
                     confirm_amounts: bool = False) -> ParsedObservation:
    payload = dict(payload)
    for field, default in (("platform", document["platform"]),
                           ("account_id", document["account_id"])):
        if payload.get(field) in (None, "", "unknown"):
            payload[field] = default
    for field in ("business_date", "platform", "account_id", "direction"):
        if payload.get(field) in (None, "", "unknown"):
            raise ValueError(f"required_import_field_unknown:{field}")
    if payload["direction"] not in {"expense", "refund"}:
        raise ValueError("unsupported_import_direction")
    refund = payload["direction"] == "refund"
    amount = payload.get("amount_minor")
    if amount == "unknown":
        amount = None
    occurred_at = payload["business_date"] + "T00:00:00+08:00"
    normalized = {
        "merchant": payload.get("merchant", "unknown"),
        "currency": "CNY",
        "consumption_kind": "ordinary_consumption",
        "recognition_basis": "user_specified" if confirm_amounts else "order_display",
        "paid_amount_confirmed": bool(confirm_amounts and amount is not None),
        "_source_profile": document["profile"],
        "_source_id": document["source_id"],
        "_source_platform": payload["platform"],
        "_source_account": payload["account_id"],
    }
    if payload.get("category_id") not in (None, "", "unknown"):
        normalized["category_hint"] = payload["category_id"]
    for field in ("product", "remark"):
        if payload.get(field) not in (None, "", "unknown"):
            normalized[field] = payload[field]
    if refund:
        normalized.update({
            "refunded_at": occurred_at,
            "refund_amount_minor": amount,
            "refund_type": "historical_import",
        })
    else:
        normalized.update({"paid_at": occurred_at, "paid_amount_minor": amount})
    external_id = payload.get("external_id")
    if external_id in (None, "", "unknown"):
        external_id = None
    merchant_order_no = payload.get("merchant_order_no")
    if merchant_order_no not in (None, "", "unknown"):
        normalized["merchant_order_no"] = merchant_order_no
    record_type = "refund" if refund else "payment"
    if external_id is not None:
        identity_key = compute_identity_key(
            payload["platform"], payload["account_id"], record_type, external_id)
    else:
        identity_basis = canonical_json({
            "namespace": "md_import", "profile": document["profile"],
            "document_id": document["document_id"], "record_key": row["record_key"],
        })
        identity_key = hashlib.sha256(identity_basis.encode("utf-8")).hexdigest()
    obs = ParsedObservation(
        record_type=record_type,
        platform=payload["platform"], account=payload["account_id"],
        platform_record_id=external_id,
        raw_location=f"md:{row['line_start']}-{row['line_end']}",
        raw_fields={"raw_text": row["raw_text"], "record_key": row["record_key"]},
        normalized_fields=normalized,
        field_confidence={}, parse_warnings=[])
    obs._import_identity_key = identity_key
    return obs


def _linked_platform_identity(conn: sqlite3.Connection, obs: ParsedObservation):
    """真实平台 ID 已关联事项时，只允许实质一致的跨导入复用。"""
    existing = conn.execute(
        "SELECT * FROM observation WHERE identity_key=?",
        (obs._import_identity_key,)).fetchone()
    if existing is None:
        return None
    links = conn.execute(
        "SELECT e.* FROM economic_event e JOIN event_observation eo"
        " ON e.event_id=eo.event_id WHERE eo.observation_id=?"
        " ORDER BY e.event_id", (existing["observation_id"],)).fetchall()
    if not links:
        return None
    if len(links) != 1:
        raise PostingConflictError("import_platform_identity_multiple_events")
    old = json.loads(existing["normalized_fields"])
    new = obs.normalized_fields
    refund = obs.record_type == "refund"
    amount_field = "refund_amount_minor" if refund else "paid_amount_minor"
    time_field = "refunded_at" if refund else "paid_at"
    differences = {
        field: {"old": existing[field], "new": getattr(obs, field)}
        for field in ("record_type", "platform", "account", "platform_record_id")
        if existing[field] != getattr(obs, field)
    }
    for field, old_value, new_value in (
            ("amount_minor", old.get(amount_field), new.get(amount_field)),
            ("business_time", old.get(time_field), new.get(time_field)),
            ("merchant", old.get("merchant", "unknown"),
             new.get("merchant", "unknown")),
            ("currency", old.get("currency", "CNY"), new.get("currency", "CNY"))):
        if old_value != new_value:
            differences[field] = {"old": old_value, "new": new_value}
    event = links[0]
    if (event["amount_minor"] != new.get(amount_field)
            or event["business_time"] != new.get(time_field)
            or event["currency"] != new.get("currency", "CNY")):
        differences["event_projection"] = {
            "old": {"amount_minor": event["amount_minor"],
                    "business_time": event["business_time"],
                    "currency": event["currency"]},
            "new": {"amount_minor": new.get(amount_field),
                    "business_time": new.get(time_field),
                    "currency": new.get("currency", "CNY")}}
    if differences:
        raise PostingConflictError(
            "import_platform_identity_conflict:"
            + canonical_json(differences))
    return existing, event


def _reuse_linked_import(conn: sqlite3.Connection, *, row: sqlite3.Row,
                         intent_hash: str, observation: sqlite3.Row,
                         event: sqlite3.Row) -> dict:
    """把当前导入出现绑定到既有 observation/event，不调用事项创建。"""
    canonical = conn.execute(
        "SELECT * FROM import_record WHERE committed_observation_id=?"
        " AND committed_event_id=? AND commit_status IN ('committed','reused')"
        " ORDER BY rowid LIMIT 1",
        (observation["observation_id"], event["event_id"])).fetchone()
    old_refs = json.loads(canonical["commit_refs"] or "{}") if canonical else {}
    run = conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (row["parse_run_id"],)).fetchone()
    source_hash = hashlib.sha256(run["result_payload"].encode("utf-8")).hexdigest()
    allocation = conn.execute(
        "SELECT allocation_id FROM refund_allocation WHERE refund_event_id=?",
        (event["event_id"],)).fetchone()
    refs = {
        "canonical_committed_record_id": old_refs.get(
            "canonical_committed_record_id",
            canonical["record_id"] if canonical is not None else None),
        "canonical_observation_id": observation["observation_id"],
        "canonical_event_id": event["event_id"],
        "original_committed_parse_run_id": old_refs.get(
            "original_committed_parse_run_id",
            canonical["parse_run_id"] if canonical is not None else None),
        "original_result_payload_hash": old_refs.get(
            "original_result_payload_hash"),
        "original_parse_run_id": old_refs.get(
            "original_parse_run_id",
            canonical["parse_run_id"] if canonical is not None else None),
        "original_result_hash": old_refs.get("original_result_hash"),
        "source_parse_run_id": row["parse_run_id"],
        "source_result_hash": source_hash,
        "ledger_entry_ids": [item["entry_id"] for item in conn.execute(
            "SELECT entry_id FROM ledger_entry WHERE event_id=? ORDER BY entry_id",
            (event["event_id"],)).fetchall()],
        "refund_allocation_id": (
            allocation["allocation_id"] if allocation is not None else None),
    }
    timestamp = iso(now())
    conn.execute(
        "UPDATE import_record SET committed_intent_hash=?,"
        " committed_observation_id=?,committed_event_id=?,committed_at=?,"
        " commit_refs=?,commit_status='reused',updated_at=? WHERE record_id=?",
        (intent_hash, observation["observation_id"], event["event_id"],
         timestamp, canonical_json(refs), timestamp, row["record_id"]))
    audit(conn, action="initialization", result="platform_identity_reused",
          event_id=event["event_id"], evidence_id=observation["evidence_ref"],
          decision=canonical_json({"record_id": row["record_id"],
                                   "identity_key": observation["identity_key"]}))
    return {"record_id": row["record_id"], "status": "reused",
            "observation_id": observation["observation_id"],
            "event_id": event["event_id"]}


def _commit_transaction(conn: sqlite3.Connection, registry, *,
                        document: sqlite3.Row, row: sqlite3.Row,
                        confirm_amounts: bool = False) -> dict:
    # 必须在当前记录写事务内重读，防止预览后、写入前的暂存篡改。
    row = _validated_staging_record(conn, row["record_id"])
    payload = json.loads(row["payload_json"])
    target = "refund" if payload.get("direction") == "refund" else "payment"
    intent_hash = _intent_hash(row, payload, target, document)
    if (row["commit_status"] in ("committed", "reused")
            and row["committed_intent_hash"] == intent_hash):
        return {"record_id": row["record_id"], "status": row["commit_status"],
                "reused": True,
                "observation_id": row["committed_observation_id"],
                "event_id": row["committed_event_id"]}
    obs = _observation_for(
        row, payload, document, confirm_amounts=confirm_amounts)
    previous = conn.execute(
        "SELECT * FROM import_record WHERE document_id=? AND record_key=?"
        " AND record_id<>? AND commit_status IN ('committed','reused')"
        " ORDER BY rowid LIMIT 1",
        (document["document_id"], row["record_key"], row["record_id"])).fetchone()
    if previous is not None and previous["committed_intent_hash"] == intent_hash:
        old_refs = json.loads(previous["commit_refs"] or "{}")
        refs = {
            "canonical_committed_record_id": old_refs.get(
                "canonical_committed_record_id", previous["record_id"]),
            "canonical_observation_id": previous["committed_observation_id"],
            "canonical_event_id": previous["committed_event_id"],
            "original_committed_parse_run_id": old_refs.get(
                "original_committed_parse_run_id", previous["parse_run_id"]),
            "original_result_payload_hash": old_refs.get(
                "original_result_payload_hash", old_refs.get("source_result_hash")),
            "original_parse_run_id": old_refs.get(
                "original_parse_run_id", previous["parse_run_id"]),
            "original_result_hash": old_refs.get(
                "original_result_hash", old_refs.get("source_result_hash")),
            "source_parse_run_id": row["parse_run_id"],
            "source_result_hash": hashlib.sha256(canonical_json({
                "payload_hash": row["payload_hash"], "run": row["parse_run_id"],
            }).encode("utf-8")).hexdigest(),
        }
        for key in ("ledger_entry_ids", "refund_allocation_id"):
            if key in old_refs:
                refs[key] = old_refs[key]
        timestamp = iso(now())
        conn.execute(
            "UPDATE import_record SET committed_intent_hash=?,"
            " committed_observation_id=?,committed_event_id=?,committed_at=?,"
            " commit_refs=?,commit_status='reused',updated_at=? WHERE record_id=?",
            (intent_hash, previous["committed_observation_id"],
             previous["committed_event_id"], timestamp, canonical_json(refs),
             timestamp, row["record_id"]))
        return {"record_id": row["record_id"], "status": "reused",
                "observation_id": previous["committed_observation_id"],
                "event_id": previous["committed_event_id"]}
    if previous is not None:
        # 同 record_key 的实质变化保留业务冲突；若同时占用真实平台 ID，
        # 字段不一致必须升级为 PostingConflictError，不能静默复用。
        _linked_platform_identity(conn, obs)
        refs = {
            "conflict_with_record_id": previous["record_id"],
            "canonical_observation_id": previous["committed_observation_id"],
            "canonical_event_id": previous["committed_event_id"],
            "previous_intent_hash": previous["committed_intent_hash"],
            "source_parse_run_id": row["parse_run_id"],
        }
        timestamp = iso(now())
        conn.execute(
            "UPDATE import_record SET committed_intent_hash=?,commit_refs=?,"
            " commit_status='conflict',updated_at=? WHERE record_id=?",
            (intent_hash, canonical_json(refs), timestamp, row["record_id"]))
        return {"record_id": row["record_id"], "status": "conflict"}
    interval_overlap = conn.execute(
        "SELECT record_id,committed_observation_id,committed_event_id"
        " FROM import_record WHERE document_id=? AND record_id<>?"
        " AND record_key<>? AND commit_status IN ('committed','reused')"
        " AND line_start<=? AND line_end>=? ORDER BY rowid LIMIT 1",
        (document["document_id"], row["record_id"], row["record_key"],
         row["line_end"], row["line_start"])).fetchone()
    if interval_overlap is not None:
        timestamp = iso(now())
        refs = {"mapping_candidates": [dict(interval_overlap)],
                "reason": "committed_raw_interval_overlap"}
        conn.execute(
            "UPDATE import_record SET committed_intent_hash=?,commit_refs=?,"
            " commit_status='identity_mapping_required',updated_at=?"
            " WHERE record_id=?",
            (intent_hash, canonical_json(refs), timestamp, row["record_id"]))
        return {"record_id": row["record_id"],
                "status": "identity_mapping_required"}
    linked = _linked_platform_identity(conn, obs)
    if linked is not None:
        return _reuse_linked_import(
            conn, row=row, intent_hash=intent_hash,
            observation=linked[0], event=linked[1])
    if confirm_amounts:
        audit(conn, action="initialization", result="amount_confirmed",
              evidence_id=document["evidence_id"],
              decision=canonical_json({
                  "record_id": row["record_id"],
                  "confirmation": "user_specified"}))
    identity_key = obs._import_identity_key
    observation_id = persist_external_observation(
        conn, obs, evidence_id=document["evidence_id"],
        parser_version="md-import-commit-1.0", parse_run_id=row["parse_run_id"],
        identity_key=identity_key)
    event_ids = process_observation_subset(
        conn, observation_ids=[observation_id])
    if len(event_ids) != 1:
        raise ValueError("import_event_creation_failed")
    category = payload.get("category_id")
    if category not in (None, "", "unknown") and registry.category_exists(category):
        conn.execute(
            "UPDATE economic_event SET category_id=?,classification_status='confirmed'"
            " WHERE event_id=?", (category, event_ids[0]))
    classify_events(conn, registry, event_ids=event_ids)
    posting = post_ready_events(
        conn, registry, event_ids=event_ids, manage_transaction=False)
    if posting["l4"] is not None:
        raise ValueError("import_posting_l4")
    if target == "refund":
        allocate_pending_refunds(
            conn, registry, refund_event_ids=event_ids, manage_transaction=False)
    ledger_entry_ids = [item["entry_id"] for item in conn.execute(
        "SELECT entry_id FROM ledger_entry WHERE event_id=? ORDER BY entry_id",
        (event_ids[0],)).fetchall()]
    allocation = None
    if target == "refund":
        allocation = conn.execute(
            "SELECT * FROM refund_allocation WHERE refund_event_id=?",
            (event_ids[0],)).fetchone()
    timestamp = iso(now())
    run = conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (row["parse_run_id"],)).fetchone()
    result_hash = hashlib.sha256(run["result_payload"].encode("utf-8")).hexdigest()
    refs = {
        "canonical_committed_record_id": row["record_id"],
        "canonical_observation_id": observation_id,
        "canonical_event_id": event_ids[0],
        "original_committed_parse_run_id": row["parse_run_id"],
        "original_result_payload_hash": result_hash,
        "original_parse_run_id": row["parse_run_id"],
        "original_result_hash": result_hash,
        "source_parse_run_id": row["parse_run_id"],
        "source_result_hash": result_hash,
        "ledger_entry_ids": ledger_entry_ids,
        "refund_allocation_id": (
            allocation["allocation_id"] if allocation is not None else None),
    }
    conn.execute(
        "UPDATE import_record SET committed_intent_hash=?,"
        " committed_observation_id=?,committed_event_id=?,committed_at=?,"
        " commit_refs=?,commit_status='committed',updated_at=? WHERE record_id=?",
        (intent_hash, observation_id, event_ids[0], timestamp,
         canonical_json(refs), timestamp, row["record_id"]))
    return {"record_id": row["record_id"], "status": "committed",
            "observation_id": observation_id, "event_id": event_ids[0]}


def _business_rejection_code(exc: ValueError) -> str | None:
    code = str(exc)
    if code.startswith("required_import_field_unknown:") \
            or code == "unsupported_import_direction":
        return code
    return None


def _record_business_rejection(conn: sqlite3.Connection, *,
                               document: sqlite3.Row, record_id: str,
                               error_code: str) -> dict:
    """合法选择集中的单项业务事实不足，登记后允许后续行继续。"""
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        timestamp = iso(now())
        refs = {"error_code": error_code, "business_commit": "rejected"}
        conn.execute(
            "UPDATE import_record SET review_status='blocked',commit_refs=?,"
            " updated_at=? WHERE record_id=?",
            (canonical_json(refs), timestamp, record_id))
        audit(conn, action="initialization", result="record_rejected",
              evidence_id=document["evidence_id"],
              decision=canonical_json({"record_id": record_id,
                                       "error_code": error_code}))
        if owns_transaction:
            conn.execute("COMMIT")
    except BaseException:
        if owns_transaction and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"record_id": record_id, "status": "rejected",
            "error_code": error_code}


def _selection_batch_key(document_id: str, preview: dict,
                         record_ids: list[str]) -> str:
    basis = canonical_json({
        "document_id": document_id,
        "parse_run_id": preview["parse_run_id"],
        "record_ids": list(record_ids),
        "preview_hash": preview["preview_hash"],
    })
    return "init-md-commit-" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]


def commit_import(conn: sqlite3.Connection, registry, *, document_id: str,
                  parser_version: str | None = None,
                  record_ids: list[str], preview_hash: str,
                  profile: Profile | str,
                  confirm_amounts: bool = False,
                  batch_key: str | None = None) -> dict:
    """兼容逐条提交返回；实际执行统一走选择集 prepare＋run 协议。"""
    if type(confirm_amounts) is not bool:
        raise ValueError("confirm_amounts_must_be_boolean")
    document = conn.execute(
        "SELECT * FROM import_document WHERE document_id=?", (document_id,)
    ).fetchone()
    if document is None:
        raise ValueError("import_document_not_found")
    if document["profile"] != _profile_value(profile):
        raise ValueError("import_profile_mismatch")
    preview = preview_import(
        conn, document_id=document_id, parser_version=parser_version,
        record_ids=record_ids)
    if preview["preview_hash"] != preview_hash:
        raise ValueError("stale_preview_hash")
    if batch_key is None:
        batch_key = _selection_batch_key(document_id, preview, record_ids)
    elif not isinstance(batch_key, str) or not batch_key.strip():
        raise ValueError("initialization_batch_key_required")
    business_dates = [item["payload"].get("business_date")
                      for item in preview["records"]
                      if isinstance(item["payload"].get("business_date"), str)]
    target_period = min(business_dates)[:7] if business_dates \
        else document["created_at"][:7]
    get_or_create_batch(conn, batch_key, "initialization", target_period)
    prepare_initialization_batch(
        conn, registry, batch_key=batch_key, document_id=document_id,
        record_ids=record_ids, preview_hash=preview_hash, profile=profile,
        parser_version=parser_version, confirm_amounts=confirm_amounts)
    outcome = run_initialization_batch(conn, batch_key, registry)
    saved = outcome.get("results", {})
    results = []
    for record_id in record_ids:
        if record_id not in saved:  # L4 当前项及后续项尚未形成检查点结果。
            continue
        item = deepcopy(saved[record_id])
        results.append(item)
    response = {"document_id": document_id, "preview_hash": preview_hash,
                "results": results, "batch_key": batch_key,
                "result": outcome["result"], "replay": outcome["replay"]}
    if outcome.get("l4") is not None:
        response["l4"] = outcome["l4"]
    return response


def prepare_initialization_batch(conn: sqlite3.Connection, registry, *,
                                 batch_key: str, document_id: str,
                                 record_ids: list[str], preview_hash: str,
                                 profile: Profile | str,
                                 parser_version: str | None = None,
                                 confirm_amounts: bool = False) -> dict:
    """首次提交前冻结完整选择集和规则上下文；之后只读检查点恢复。"""
    if type(confirm_amounts) is not bool:
        raise ValueError("confirm_amounts_must_be_boolean")
    batch = conn.execute(
        "SELECT * FROM batch WHERE batch_key=?", (batch_key,)).fetchone()
    if batch is None or batch["trigger_type"] != "initialization":
        raise ValueError("initialization_batch_required")
    preview = preview_import(
        conn, document_id=document_id, parser_version=parser_version,
        record_ids=record_ids)
    if preview["preview_hash"] != preview_hash:
        raise ValueError("stale_preview_hash")
    checkpoint = json.loads(batch["checkpoint"] or "{}")
    existing = checkpoint.get("initialization")
    if existing is not None:
        manifest = deepcopy(existing["imported_ruleset_manifest"])
    else:
        manifest = current_imported_ruleset_manifest(conn, registry)
    frozen = {
        "document_id": document_id, "parse_run_id": preview["parse_run_id"],
        "parser_version": preview["parser_version"], "preview_hash": preview_hash,
        "record_ids": list(record_ids), "profile": _profile_value(profile),
        "confirm_amounts": confirm_amounts,
        "imported_ruleset_manifest": manifest, "record_results": {},
    }
    if existing is not None:
        comparable = {k: v for k, v in existing.items() if k != "record_results"}
        if comparable != {k: v for k, v in frozen.items() if k != "record_results"}:
            raise ValueError("initialization_checkpoint_conflict")
    else:
        checkpoint["initialization"] = frozen
        conn.execute(
            "UPDATE batch SET checkpoint=? WHERE batch_key=?",
            (canonical_json(checkpoint), batch_key))
        audit(conn, action="initialization", result="checkpoint_frozen",
              batch_id=batch_key,
              decision=canonical_json({"record_count": len(record_ids),
                                       "ruleset_hash": manifest["ruleset_hash"]}))
    return {"batch_key": batch_key, "preview_hash": preview_hash,
            "ruleset_hash": manifest["ruleset_hash"]}


@_serializes_review
def _fail_initialization_l4(conn: sqlite3.Connection, batch_key: str,
                            record_id: str | None, exc: BaseException) -> dict:
    """唯一 L4 登记路径：停写、保留 processing 恢复点且不写完成时间。"""
    error_type = type(exc).__name__
    l4 = {"error_code": error_type, "error_type": error_type,
          "record_id": record_id}
    current = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,),
    ).fetchone()[0] or "{}")
    current["resume_stage"] = BatchStatus.PROCESSING.value
    current["l4"] = l4
    stage = conn.execute(
        "SELECT current_stage FROM batch WHERE batch_key=?", (batch_key,),
    ).fetchone()[0]
    transition("batch", stage, BatchStatus.FAILED.value)
    conn.execute(
        "UPDATE batch SET current_stage='failed',result='failed',"
        " checkpoint=?,finished_at=NULL WHERE batch_key=?",
        (canonical_json(current), batch_key))
    record_exception(
        conn, level="L4", error_code=error_type,
        scope=(f"import_record:{record_id}" if record_id is not None
               else f"initialization_batch:{batch_key}"),
        blocking=True, retryable=False, final_action="stop_writes_and_recover")
    audit(conn, action="initialization", result="failed_l4",
          batch_id=batch_key, decision=canonical_json(l4))
    return {"batch_key": batch_key, "result": "failed", "replay": False,
            "l4": l4,
            "results": current.get("initialization", {}).get("record_results", {})}


def run_initialization_batch(conn: sqlite3.Connection, batch_key: str,
                             registry, manage_transaction: bool = True) -> dict:
    """按事务所有权统一返回 L4；外层事务的完整性错误交由调用方回滚。"""
    if type(manage_transaction) is not bool:
        raise ValueError("manage_transaction_must_be_boolean")
    owns_transaction = manage_transaction and not conn.in_transaction
    try:
        return _run_initialization_batch(
            conn, batch_key, registry, owns_transaction=owns_transaction)
    except (sqlite3.Error, PostingConflictError, ValueError) as exc:
        if not owns_transaction:
            if isinstance(exc, PostingConflictError):
                raise
            raise PostingConflictError(
                f"initialization_integrity:{type(exc).__name__}:{exc}") from exc
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        return _fail_initialization_l4(conn, batch_key, None, exc)


def _run_initialization_batch(conn: sqlite3.Connection, batch_key: str,
                              registry, *, owns_transaction: bool) -> dict:
    """仅按冻结检查点逐项恢复，绝不进入普通全局采集或关联流程。"""
    batch = conn.execute(
        "SELECT * FROM batch WHERE batch_key=?", (batch_key,)).fetchone()
    if batch is None or batch["trigger_type"] != "initialization":
        raise ValueError("initialization_batch_required")
    checkpoint = json.loads(batch["checkpoint"] or "{}")
    frozen = checkpoint.get("initialization")
    if frozen is None:
        raise ValueError("initialization_checkpoint_missing")
    terminal = batch["current_stage"] in {
        BatchStatus.COMPLETED.value, BatchStatus.COMPLETED_WITH_OPEN_ISSUES.value}
    if terminal:
        results = deepcopy(frozen["record_results"])
        for item in results.values():
            if item.get("status") in {"committed", "reused"}:
                item["reused"] = True
        return {"batch_key": batch_key, "result": batch["result"],
                "replay": True, "results": results}
    registry = with_imported_rules(
        conn, registry, manifest=frozen["imported_ruleset_manifest"])
    if batch["current_stage"] == BatchStatus.FAILED.value:
        resume = checkpoint.get("resume_stage", BatchStatus.PROCESSING.value)
        transition("batch", BatchStatus.FAILED.value, resume)
        conn.execute(
            "UPDATE batch SET current_stage=?,result=NULL WHERE batch_key=?",
            (resume, batch_key))
    elif batch["current_stage"] == BatchStatus.CREATED.value:
        transition("batch", BatchStatus.CREATED.value, BatchStatus.COLLECTING.value)
        transition("batch", BatchStatus.COLLECTING.value, BatchStatus.PROCESSING.value)
        conn.execute(
            "UPDATE batch SET current_stage=? WHERE batch_key=?",
            (BatchStatus.PROCESSING.value, batch_key))
    document = conn.execute(
        "SELECT * FROM import_document WHERE document_id=?",
        (frozen["document_id"],)).fetchone()
    preview = preview_import(
        conn, document_id=frozen["document_id"],
        parser_version=frozen["parser_version"], record_ids=frozen["record_ids"])
    if preview["preview_hash"] != frozen["preview_hash"]:
        raise ValueError("stale_preview_hash")
    by_id = {r["record_id"]: r for r in preview["records"]}
    for record_id in frozen["record_ids"]:
        if record_id in frozen["record_results"]:
            continue
        item = by_id[record_id]
        if item["parse_status"] == "error" or item["error_code"]:
            result = {"record_id": record_id, "status": "skipped_parse_error"}
        else:
            row = conn.execute(
                "SELECT * FROM import_record WHERE record_id=?", (record_id,)
            ).fetchone()
            if owns_transaction:
                conn.execute("BEGIN IMMEDIATE")
            try:
                result = _commit_transaction(
                    conn, registry, document=document, row=row,
                    confirm_amounts=frozen.get("confirm_amounts", False))
                if owns_transaction:
                    conn.execute("COMMIT")
            except (sqlite3.Error, PostingConflictError) as exc:
                if owns_transaction and conn.in_transaction:
                    conn.execute("ROLLBACK")
                if not owns_transaction:
                    if isinstance(exc, PostingConflictError):
                        raise
                    raise PostingConflictError(
                        f"initialization_integrity:{type(exc).__name__}:{exc}") from exc
                return _fail_initialization_l4(
                    conn, batch_key, record_id, exc)
            except ValueError as exc:
                if owns_transaction and conn.in_transaction:
                    conn.execute("ROLLBACK")
                error_code = _business_rejection_code(exc)
                if error_code is not None:
                    result = _record_business_rejection(
                        conn, document=document, record_id=record_id,
                        error_code=error_code)
                elif owns_transaction:
                    return _fail_initialization_l4(
                        conn, batch_key, record_id, exc)
                else:
                    raise PostingConflictError(
                        f"initialization_integrity:ValueError:{exc}") from exc
            except BaseException:
                if owns_transaction and conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        fault_inject("initialization_after_record_commit")
        # 业务项提交与检查点更新是两个真实持久化边界；崩溃后靠记录状态重放。
        current = json.loads(conn.execute(
            "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
        ).fetchone()[0] or "{}")
        current["initialization"]["record_results"][record_id] = result
        conn.execute(
            "UPDATE batch SET checkpoint=? WHERE batch_key=?",
            (canonical_json(current), batch_key))
        frozen = current["initialization"]
    open_items = any(item["status"] in {
        "conflict", "identity_mapping_required", "skipped_parse_error", "rejected"}
                     for item in frozen["record_results"].values())
    target = (BatchStatus.COMPLETED_WITH_OPEN_ISSUES.value if open_items
              else BatchStatus.COMPLETED.value)
    current_stage = conn.execute(
        "SELECT current_stage FROM batch WHERE batch_key=?", (batch_key,)
    ).fetchone()[0]
    for intermediate in (BatchStatus.RECONCILING.value,
                         BatchStatus.READY_TO_POST.value,
                         BatchStatus.POSTING.value):
        if current_stage == intermediate:
            continue
        transition("batch", current_stage, intermediate)
        current_stage = intermediate
    conn.execute(
        "UPDATE batch SET current_stage=? WHERE batch_key=?",
        (current_stage, batch_key))
    transition("batch", current_stage, target)
    result_name = ("completed_with_open_issues" if open_items else "completed")
    current = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
    ).fetchone()[0] or "{}")
    if current.get("l4") is not None:
        current.setdefault("previous_l4", []).append(current.pop("l4"))
    current["resume_stage"] = target
    conn.execute(
        "UPDATE batch SET current_stage=?,result=?,finished_at=?,checkpoint=?"
        " WHERE batch_key=?",
        (target, result_name, iso(now()), canonical_json(current), batch_key))
    audit(conn, action="initialization", result=result_name, batch_id=batch_key)
    return {"batch_key": batch_key, "result": result_name, "replay": False,
            "results": frozen["record_results"]}


def _rule_signature(payload: dict) -> str:
    conditions = payload["conditions"]
    return canonical_json({
        "platform_scope": payload.get("platform_scope"),
        "conditions": {key: sorted(conditions.get(key, []))
                       for key in ("product", "merchant", "remark")},
    })


@_serializes_review
def confirm_imported_rule(conn: sqlite3.Connection, registry, *, record_id: str,
                          preview_hash: str, profile: Profile | str,
                          confirmed_by: str, reason: str,
                          rule_version: str = "1",
                          supersedes_overlay_seq: int | None = None) -> dict:
    """显式确认一条受限分类规则草稿，并保留完整历史行。"""
    if not confirmed_by.strip() or not reason.strip():
        raise ValueError("rule_confirmation_actor_and_reason_required")
    row, preview = _record_run_preview(conn, record_id)
    if row["record_kind"] != "rule":
        raise ValueError("import_rule_record_required")
    if row["document_profile"] != _profile_value(profile) \
            or registry.profile.value != _profile_value(profile):
        raise ValueError("import_profile_mismatch")
    if preview["preview_hash"] != preview_hash:
        raise ValueError("stale_preview_hash")
    if row["parse_status"] == "error" or row["error_code"] \
            or row["commit_status"] == "conflict":
        raise ValueError("invalid_rule_draft")
    payload = json.loads(row["payload_json"])
    conditions = payload.get("conditions", {})
    if (set(conditions) - {"product", "merchant", "remark"}
            or not any(conditions.values())
            or any(not isinstance(values, list) or not values
                   and key not in conditions
                   for key, values in conditions.items())):
        raise ValueError("unsupported_rule_conditions")
    if any(not isinstance(value, str) or not value.strip()
           for values in conditions.values() for value in values):
        raise ValueError("unsupported_rule_conditions")
    if (payload.get("rule_id") in {r.get("rule_id") for r in registry.rules}
            or not registry.category_exists(payload.get("target_category_id"))):
        raise ValueError("invalid_imported_rule_target_or_base_id")
    if (type(payload.get("priority")) is not int
            or not payload.get("effective_start")
            or not payload.get("effective_end")
            or payload["effective_start"] > payload["effective_end"]):
        raise ValueError("invalid_imported_rule_priority_or_dates")
    try:
        existing_source = conn.execute(
            "SELECT * FROM imported_rule WHERE source_record_id=?"
            " ORDER BY overlay_seq", (record_id,)).fetchall()
        stored_payload = dict(payload)
        stored_payload.update({"status": "active", "confirmed_by": confirmed_by,
                               "confirmation_reason": reason})
        payload_hash = hashlib.sha256(
            canonical_json(stored_payload).encode("utf-8")).hexdigest()
        if existing_source:
            old = existing_source[0]
            if (old["rule_version"] != rule_version
                    or old["payload_hash"] != payload_hash
                    or old["confirmed_by"] != confirmed_by):
                raise ValueError("rule_source_confirmation_conflict")
            return {"overlay_seq": old["overlay_seq"], "status": "reused",
                    "rule_version": old["rule_version"],
                    "payload_hash": old["payload_hash"]}
        superseded = None
        if supersedes_overlay_seq is not None:
            superseded = conn.execute(
                "SELECT * FROM imported_rule WHERE overlay_seq=? AND profile=?"
                " AND status='active'",
                (supersedes_overlay_seq, _profile_value(profile))).fetchone()
            if superseded is None or superseded["rule_id"] != payload["rule_id"]:
                raise ValueError("invalid_rule_supersede_target")
        active = conn.execute(
            "SELECT * FROM imported_rule WHERE profile=? AND status='active'",
            (_profile_value(profile),)).fetchall()
        for old in active:
            if old["rule_id"] == payload["rule_id"] and superseded is None:
                raise ValueError("active_rule_requires_supersede")
            old_payload = json.loads(old["payload_json"])
            if (_rule_signature(old_payload) == _rule_signature(stored_payload)
                    and old_payload["target_category_id"]
                    != stored_payload["target_category_id"]
                    and old["overlay_seq"] != supersedes_overlay_seq):
                raise ValueError("imported_rule_signature_conflict")
        timestamp = iso(now())
        # 部分唯一索引要求同事务内先退役旧 active 行，再插入替代行。
        if superseded is not None:
            conn.execute(
                "UPDATE imported_rule SET status='superseded' WHERE overlay_seq=?",
                (supersedes_overlay_seq,))
        cursor = conn.execute(
            "INSERT INTO imported_rule (rule_id,profile,source_record_id,"
            " rule_version,payload_json,payload_hash,supersedes_overlay_seq,"
            " status,confirmed_by,confirmed_at) VALUES (?,?,?,?,?,?,?,'active',?,?)",
            (payload["rule_id"], _profile_value(profile), record_id,
             rule_version, canonical_json(stored_payload), payload_hash,
             supersedes_overlay_seq, confirmed_by, timestamp))
        overlay_seq = cursor.lastrowid
        conn.execute(
            "UPDATE import_record SET commit_status='committed',committed_at=?,"
            " committed_intent_hash=?,commit_refs=?,updated_at=? WHERE record_id=?",
            (timestamp, payload_hash,
             canonical_json({"overlay_seq": overlay_seq,
                             "confirmed_by": confirmed_by, "reason": reason,
                             "source_parse_run_id": row["parse_run_id"]}),
             timestamp, record_id))
        from bookkeeper.services.rules import with_imported_rules
        effective = with_imported_rules(conn, registry)
        audit(conn, action="imported_rule", result="activated",
              evidence_id=row["evidence_id"], rule_version=effective.version,
              decision=canonical_json({"overlay_seq": overlay_seq,
                                       "rule_id": payload["rule_id"],
                                       "confirmed_by": confirmed_by,
                                       "reason": reason}))
        return {"overlay_seq": overlay_seq, "status": "active",
                "rule_version": rule_version, "payload_hash": payload_hash}
    except BaseException:
        raise



def _validate_precedent_date(value: str, *, period: bool = False) -> str:
    from datetime import date
    try:
        date.fromisoformat(f"{value}-01" if period else value)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_precedent_effective_period") from exc
    if period and (len(value) != 7 or value[4] != "-"):
        raise ValueError("invalid_precedent_origin_period")
    return value


_CALENDAR_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _validate_calendar_date(value) -> date:
    if not isinstance(value, str) or not _CALENDAR_DATE.fullmatch(value):
        raise ValueError("invalid_calendar_date")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("invalid_calendar_date") from exc


def _validate_date_range(value, code: str) -> None:
    if not isinstance(value, dict) or not value:
        raise ValueError(f"{code}_required")
    start = _validate_calendar_date(value.get("start"))
    end = _validate_calendar_date(value.get("end"))
    if start > end:
        raise ValueError(f"invalid_{code}")


def _contains_unknown_string(value) -> bool:
    if isinstance(value, str):
        return value.strip() == "unknown"
    if isinstance(value, dict):
        return any(_contains_unknown_string(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_unknown_string(item) for item in value)
    return False


@_serializes_review
def confirm_imported_precedent(
        conn: sqlite3.Connection, registry, *, record_id: str,
        preview_hash: str, profile: Profile | str, confirmed_by: str,
        reason: str, scope: str, target_category_id: str,
        effective_start: str, effective_end: str | None = None,
        event_id: str | None = None, context: dict | None = None,
        origin_period: str | None = None) -> dict:
    """显式审核导入先例；成功以真实 resolved review issue 为来源。"""
    if not confirmed_by.strip() or not reason.strip():
        raise ValueError("precedent_confirmation_actor_and_reason_required")
    if scope not in {"single_event", "scenario"}:
        raise ValueError("invalid_precedent_scope")
    if registry.profile.value != _profile_value(profile) \
            or not registry.category_exists(target_category_id):
        raise ValueError("invalid_precedent_profile_or_target")
    start_date = _validate_calendar_date(effective_start)
    if effective_end is not None:
        end_date = _validate_calendar_date(effective_end)
        if end_date < start_date:
            raise ValueError("invalid_precedent_effective_range")
    event = None
    if scope == "single_event":
        if not event_id or context:
            raise ValueError("single_event_precedent_shape_required")
        event = conn.execute(
            "SELECT * FROM economic_event WHERE event_id=?", (event_id,)
        ).fetchone()
        if event is None:
            raise ValueError("precedent_target_event_not_found")
        from bookkeeper.services.vision import resolve_event_source_scope
        source_scope = resolve_event_source_scope(conn, event_id)
        if source_scope is None \
                or source_scope["profile"] != _profile_value(profile):
            raise ValueError("precedent_target_profile_unproven_or_mismatch")
        if origin_period is not None and origin_period != event["origin_period"]:
            raise ValueError("single_event_origin_period_is_derived")
        origin_period = event["origin_period"]
        context = {}
    else:
        if event_id is not None or origin_period is None:
            raise ValueError("scenario_precedent_shape_required")
        _validate_precedent_date(origin_period, period=True)
        if not isinstance(context, dict) or not context:
            raise ValueError("scenario_precedent_context_required")
        if _contains_unknown_string(context):
            raise ValueError("scenario_precedent_context_unknown")
        from bookkeeper.services.interaction import SCENARIO_CONTEXT_FIELDS
        if (set(context) - set(SCENARIO_CONTEXT_FIELDS)
                or any(not isinstance(value, str) or not value.strip()
                       for value in context.values())):
            raise ValueError("unsupported_scenario_precedent_context")
        context = {key: context[key].strip() for key in sorted(context)}

    row, preview = _record_run_preview(conn, record_id)
    if row["record_kind"] != "precedent":
        raise ValueError("import_precedent_record_required")
    if row["document_profile"] != _profile_value(profile):
        raise ValueError("import_profile_mismatch")
    if preview["preview_hash"] != preview_hash:
        raise ValueError("stale_preview_hash")
    if row["parse_status"] == "error" or row["error_code"]:
        raise ValueError("invalid_precedent_draft")
    original_draft = json.loads(row["payload_json"])
    confirmation = {
        "profile": _profile_value(profile), "scope": scope,
        "event_id": event_id if scope == "single_event" else None,
        "context": context if scope == "scenario" else None,
        "target_category_id": target_category_id,
        "effective_start": effective_start, "effective_end": effective_end,
        "origin_period": origin_period,
        "confirmed_by": confirmed_by, "reason": reason,
    }
    intent_hash = hashlib.sha256(
        canonical_json(confirmation).encode("utf-8")).hexdigest()
    source_scope = f"import_precedent:{row['document_id']}:{row['record_key']}"
    try:
        prior = conn.execute(
            "SELECT * FROM issue WHERE issue_type IN"
            " ('import_precedent_review','precedent_conflict')"
            " AND json_extract(resolution,'$.source_document_id')=?"
            " AND json_extract(resolution,'$.source_record_key')=?"
            " ORDER BY rowid LIMIT 1",
            (row["document_id"], row["record_key"])).fetchone()
        if prior is not None:
            resolution = json.loads(prior["resolution"] or "{}")
            if resolution.get("confirmation_intent_hash") != intent_hash:
                raise ValueError("precedent_source_confirmation_conflict")
            if prior["issue_type"] == "precedent_conflict":
                if row["commit_status"] != "conflict":
                    timestamp = iso(now())
                    conn.execute(
                        "UPDATE import_record SET commit_status='conflict',"
                        " committed_intent_hash=?,commit_refs=?,updated_at=?"
                        " WHERE record_id=?",
                        (intent_hash, canonical_json({"issue_id": prior["issue_id"]}),
                         timestamp, record_id))
                return {"status": "precedent_conflict",
                        "issue_id": prior["issue_id"], "reused": True}
            precedent_id = resolution["precedent_id"]
            if row["commit_status"] != "committed":
                timestamp = iso(now())
                conn.execute(
                    "UPDATE import_record SET commit_status='reused',"
                    " committed_intent_hash=?,committed_event_id=?,committed_at=?,"
                    " commit_refs=?,updated_at=? WHERE record_id=?",
                    (intent_hash, event_id if scope == "single_event" else None,
                     timestamp, canonical_json({
                         "precedent_id": precedent_id,
                         "review_issue_id": prior["issue_id"],
                         "canonical_record_id": resolution["source_record_id"],
                         "source_parse_run_id": row["parse_run_id"]}),
                     timestamp, record_id))
            return {"status": "reused", "precedent_id": precedent_id,
                    "review_issue_id": prior["issue_id"]}

        timestamp = iso(now())
        conflicting = []
        if scope == "single_event":
            conflicting = conn.execute(
                "SELECT * FROM classification_precedent WHERE profile=?"
                " AND scope='single_event' AND event_id=? AND status='active'",
                (_profile_value(profile), event_id)).fetchall()
        else:
            from bookkeeper.services.interaction import _context_fingerprint
            conflicting = conn.execute(
                "SELECT * FROM classification_precedent WHERE profile=?"
                " AND scope='scenario' AND context_fingerprint=?"
                " AND status='active' AND target_category_id<>?",
                (_profile_value(profile), _context_fingerprint(context),
                 target_category_id)).fetchall()
        if conflicting:
            conflict_resolution = {
                "source_document_id": row["document_id"],
                "source_record_key": row["record_key"],
                "source_record_id": record_id,
                "confirmation_intent_hash": intent_hash,
                "confirmation": confirmation, "original_draft": original_draft,
                "conflicting_precedent_ids": [
                    item["precedent_id"] for item in conflicting],
            }
            issue_id = new_id("iss")
            conn.execute(
                "INSERT INTO issue (issue_id,issue_type,scope,status,blocking_flag,"
                " attempt_count,no_progress_count,origin_period,version,"
                " evidence_refs,resolution) VALUES"
                " (?,'precedent_conflict',?,'open',1,0,0,?,1,?,?)",
                (issue_id, f"event:{event_id}" if event_id else source_scope,
                 origin_period, canonical_json([row["evidence_id"]]),
                 canonical_json(conflict_resolution)))
            conn.execute(
                "UPDATE import_record SET commit_status='conflict',"
                " committed_intent_hash=?,commit_refs=?,updated_at=?"
                " WHERE record_id=?",
                (intent_hash, canonical_json({"issue_id": issue_id}),
                 timestamp, record_id))
            audit(conn, action="import_precedent", result="precedent_conflict",
                  issue_id=issue_id, event_id=event_id,
                  evidence_id=row["evidence_id"], rule_version=registry.version,
                  decision=canonical_json(conflict_resolution))
            return {"status": "precedent_conflict", "issue_id": issue_id,
                    "conflicting_precedent_ids": [
                        item["precedent_id"] for item in conflicting]}

        review_resolution = {
            "source_document_id": row["document_id"],
            "source_record_key": row["record_key"],
            "source_record_id": record_id,
            "confirmation_intent_hash": intent_hash,
            "confirmed_by": confirmed_by, "reason": reason,
            "confirmation": confirmation, "original_draft": original_draft,
        }
        review_issue_id = new_id("iss")
        conn.execute(
            "INSERT INTO issue (issue_id,issue_type,scope,status,blocking_flag,"
            " attempt_count,no_progress_count,origin_period,version,"
            " evidence_refs,resolution) VALUES"
            " (?,'import_precedent_review',?,'resolved',0,0,0,?,1,?,?)",
            (review_issue_id, source_scope, origin_period,
             canonical_json([row["evidence_id"]]), canonical_json(review_resolution)))
        from bookkeeper.services.interaction import _insert_precedent
        precedent_id = _insert_precedent(
            conn, registry, scope=scope,
            event_id=event_id if scope == "single_event" else None,
            context=context, target=target_category_id,
            source_issue_id=review_issue_id, source_answer_version=1,
            confirmed_at=timestamp[:10], effective_start=effective_start,
            effective_end=effective_end, audit_event_id=event_id)
        review_resolution["precedent_id"] = precedent_id
        conn.execute(
            "UPDATE issue SET resolution=? WHERE issue_id=?",
            (canonical_json(review_resolution), review_issue_id))
        refs = {
            "precedent_id": precedent_id, "review_issue_id": review_issue_id,
            "canonical_record_id": record_id,
            "original_committed_parse_run_id": row["parse_run_id"],
            "source_parse_run_id": row["parse_run_id"],
        }
        conn.execute(
            "UPDATE import_record SET commit_status='committed',"
            " committed_intent_hash=?,committed_event_id=?,committed_at=?,"
            " commit_refs=?,updated_at=? WHERE record_id=?",
            (intent_hash, event_id if scope == "single_event" else None,
             timestamp, canonical_json(refs), timestamp, record_id))
        audit(conn, action="import_precedent", result="activated",
              issue_id=review_issue_id, event_id=event_id,
              evidence_id=row["evidence_id"], rule_version=registry.version,
              decision=canonical_json({
                  "precedent_id": precedent_id, "source_record_id": record_id,
                  "confirmed_by": confirmed_by, "reason": reason}))
        return {"status": "active", "precedent_id": precedent_id,
                "review_issue_id": review_issue_id}
    except BaseException:
        raise


@_serializes_review
def reconcile_imported_report(conn: sqlite3.Connection, registry, *,
                              record_id: str, preview_hash: str,
                              profile: Profile | str) -> dict:
    """只与同 profile/period 的 sealed_original 净额核对。"""
    row, preview = _record_run_preview(conn, record_id)
    if row["record_kind"] != "report":
        raise ValueError("import_report_record_required")
    if row["document_profile"] != _profile_value(profile) \
            or registry.profile.value != _profile_value(profile):
        raise ValueError("import_profile_mismatch")
    if preview["preview_hash"] != preview_hash:
        raise ValueError("stale_preview_hash")
    if row["parse_status"] == "error" or row["error_code"]:
        raise ValueError("invalid_report_record")
    payload = json.loads(row["payload_json"])
    if payload.get("profile") != _profile_value(profile):
        raise ValueError("report_profile_mismatch")
    period = payload.get("period")
    external = payload.get("external_total_minor")
    _validate_precedent_date(period, period=True)
    if type(external) is not int:
        raise ValueError("invalid_external_report_total")
    sealed_row = conn.execute(
        "SELECT * FROM report_snapshot WHERE period=? AND profile=?"
        " AND report_kind='monthly' AND version='sealed_original'"
        " ORDER BY revision DESC LIMIT 1",
        (period, _profile_value(profile))).fetchone()
    sealed = None
    internal = None
    if sealed_row is not None:
        from bookkeeper.services.reports import _stored_payload
        sealed_payload = _stored_payload(sealed_row)
        internal = sealed_payload["totals"]["net_expense_minor"]
        if type(internal) is not int:
            raise ValueError("invalid_sealed_report_net_total")
        sealed = {
            "snapshot_id": sealed_row["snapshot_id"],
            "content_hash": sealed_row["content_hash"],
            "net_expense_minor": internal,
        }
    status = ("unverified_external" if sealed is None
              else "matched" if external == internal else "conflict")
    from bookkeeper.services.reports import build_monthly_report
    latest = build_monthly_report(
        conn, registry, period=period, version="latest_analysis")
    latest_total = latest["totals"]["net_expense_minor"]
    result = {
        "schema_version": "external_report_reconciliation_v1",
        "record_id": record_id, "period": period,
        "source_parse_run_id": row["parse_run_id"],
        "profile": _profile_value(profile), "source": payload.get("source"),
        "external_total_minor": external,
        "sealed_original": sealed,
        "internal_total_minor": internal,
        "difference_minor": None if internal is None else external - internal,
        "status": status,
        "source_location": {
            "line_start": row["line_start"], "line_end": row["line_end"],
            "record_key": row["record_key"]},
        "latest_analysis": {
            "net_expense_minor": latest_total,
            "difference_minor": external - latest_total,
            "informational_only": True,
        },
    }
    try:
        previous_json = conn.execute(
            "SELECT reconciliation_json FROM import_record WHERE record_id=?",
            (record_id,)).fetchone()[0]
        reused = previous_json == canonical_json(result)
        if not reused:
            conn.execute(
                "UPDATE import_record SET reconciliation_status=?,"
                " reconciliation_json=?,updated_at=? WHERE record_id=?",
                (status, canonical_json(result), iso(now()), record_id))
            audit(conn, action="import_report", result=status,
                  evidence_id=row["evidence_id"], decision=canonical_json({
                      "record_id": record_id, "period": period,
                      "snapshot_id": None if sealed is None else sealed["snapshot_id"],
                      "difference_minor": result["difference_minor"]}))
    except BaseException:
        raise
    if status == "conflict":
        established = conn.execute(
            "SELECT * FROM initialization_baseline WHERE profile=?"
            " AND status='established' ORDER BY baseline_id",
            (_profile_value(profile),)).fetchall()
        for baseline in established:
            _refresh_baseline_report_conflicts(
                conn, baseline, audit_prefix="reconcile")
    return {**result, "reused": reused}


def _excluded_record(payload: dict, excluded_ranges: list[dict]) -> bool:
    business_date = payload.get("business_date")
    try:
        business_date = _validate_calendar_date(business_date).isoformat()
    except ValueError:
        return False
    for item in excluded_ranges:
        start = item.get("start", item.get("start_date"))
        end = item.get("end", item.get("end_date"))
        if start <= business_date <= end:
            return True
    return False


def _active_report_conflicts(conn: sqlite3.Connection, *, profile: str,
                             source_ids: set[str], history_range: dict) -> list[str]:
    """只统计 active run 中同来源、同历史期间的报告冲突。"""
    if not source_ids:
        return []
    placeholders = ",".join("?" for _ in source_ids)
    rows = conn.execute(
        f"SELECT r.record_id,r.payload_json FROM import_record r"
        f" JOIN import_document d ON d.document_id=r.document_id"
        f" WHERE d.profile=? AND d.source_id IN ({placeholders})"
        f" AND r.parse_run_id=d.active_parse_run_id AND r.record_kind='report'"
        f" AND r.reconciliation_status='conflict' ORDER BY r.record_id",
        [profile, *sorted(source_ids)]).fetchall()
    start_month = history_range["start"][:7]
    end_month = history_range["end"][:7]
    return [row["record_id"] for row in rows
            if start_month <= (json.loads(row["payload_json"]).get("period") or "")
            <= end_month]


def _refresh_baseline_report_conflicts(conn: sqlite3.Connection, baseline, *,
                                       audit_prefix: str) -> dict:
    """用同一局部计算复核基线；冻结 payload/hash/verification 字节。"""
    payload = json.loads(baseline["payload_json"])
    conflicts = _active_report_conflicts(
        conn, profile=baseline["profile"],
        source_ids=set(payload.get("source_scope") or []),
        history_range=payload["history_range"])
    prior_reasons = [
        value for value in (baseline["blocking_reason"] or "").split(",") if value]
    other_reasons = [value for value in prior_reasons
                     if value != "external_report_conflict"]
    reasons = other_reasons + (["external_report_conflict"] if conflicts else [])
    if baseline["status"] == "established" and conflicts:
        status = "blocked"
        reasons = ["external_report_conflict"]
    elif baseline["status"] == "blocked":
        status = "blocked" if reasons else "established"
    else:
        status = baseline["status"]
        reasons = prior_reasons
    blocking_reason = ",".join(reasons) or None
    reused = (status == baseline["status"]
              and blocking_reason == baseline["blocking_reason"])
    if not reused:
        conn.execute(
            "UPDATE initialization_baseline SET status=?,blocking_reason=?,updated_at=?"
            " WHERE baseline_id=?",
            (status, blocking_reason, iso(now()), baseline["baseline_id"]))
        audit(conn, action="initialization_baseline",
              result=f"{audit_prefix}_{status}", batch_id=baseline["batch_key"],
              decision=canonical_json({
                  "baseline_id": baseline["baseline_id"],
                  "report_conflict_record_ids": conflicts,
                  "previous_status": baseline["status"], "status": status}))
    return {
        "baseline_id": baseline["baseline_id"], "batch_key": baseline["batch_key"],
        "status": status, "payload_hash": baseline["payload_hash"],
        "blocking_reason": blocking_reason,
        "verification": json.loads(baseline["verification_json"] or "{}"),
        "report_conflict_record_ids": conflicts, "reused": reused,
        "platform_cursor_untouched": True,
    }


def _registered_gap_record_ids(known_coverage_gaps: list) -> set[str]:
    registered: set[str] = set()
    for gap in known_coverage_gaps:
        if isinstance(gap, str):
            registered.add(gap)
        elif isinstance(gap, dict):
            if isinstance(gap.get("record_id"), str):
                registered.add(gap["record_id"])
            values = gap.get("record_ids", [])
            if isinstance(values, list):
                registered.update(value for value in values if isinstance(value, str))
    return registered


def _records_by_id(conn: sqlite3.Connection, record_ids: list[str]) -> list[sqlite3.Row]:
    if not record_ids:
        return []
    placeholders = ",".join("?" for _ in record_ids)
    rows = conn.execute(
        f"SELECT * FROM import_record WHERE record_id IN ({placeholders})",
        record_ids).fetchall()
    by_id = {row["record_id"]: row for row in rows}
    return [by_id[record_id] for record_id in record_ids if record_id in by_id]


@_serializes_review
def establish_initialization_baseline(
        conn: sqlite3.Connection, registry, *, batch_key: str,
        profile: Profile | str, cutover_date: str, history_range: dict,
        initial_capture_cursor=None, initial_validated_cursor=None,
        known_coverage_gaps: list | None = None,
        source_coverage_declaration: dict | None = None,
        imported_ranges: list | None = None,
        excluded_history_ranges: list | None = None,
        verified_record_ids: list | None = None,
        verified_parse_run_ids: list | None = None,
        source_scope: list[str] | None = None) -> dict:
    """校验初始化声明并建立独立基线；绝不读写平台游标。"""
    if registry.profile.value != _profile_value(profile):
        raise ValueError("import_profile_mismatch")
    _validate_calendar_date(cutover_date)
    _validate_date_range(history_range, "history_range")
    known_coverage_gaps = list(known_coverage_gaps or [])
    if imported_ranges is None:
        imported_ranges = []
    elif not isinstance(imported_ranges, list):
        raise ValueError("imported_ranges_must_be_list")
    for item in imported_ranges:
        _validate_date_range(item, "imported_range")
    excluded_history_ranges = list(excluded_history_ranges or [])
    verified_record_ids = list(verified_record_ids or [])
    verified_parse_run_ids = list(verified_parse_run_ids or [])
    if len(set(verified_record_ids)) != len(verified_record_ids) \
            or len(set(verified_parse_run_ids)) != len(verified_parse_run_ids):
        raise ValueError("baseline_verified_ids_duplicated")
    history_start = _validate_calendar_date(history_range["start"])
    history_end = _validate_calendar_date(history_range["end"])
    cutover = _validate_calendar_date(cutover_date)
    for item in excluded_history_ranges:
        if not isinstance(item, dict) or not item.get("reason"):
            raise ValueError("excluded_history_reason_required")
        start_value = item.get("start", item.get("start_date"))
        end_value = item.get("end", item.get("end_date"))
        start = _validate_calendar_date(start_value)
        end = _validate_calendar_date(end_value)
        if (start > end or start < history_start or end > history_end
                or end >= cutover):
            raise ValueError("invalid_excluded_history_range")
    batch = conn.execute(
        "SELECT * FROM batch WHERE batch_key=?", (batch_key,)).fetchone()
    if batch is None or batch["trigger_type"] != "initialization":
        raise ValueError("initialization_batch_required")
    existing = conn.execute(
        "SELECT * FROM initialization_baseline WHERE batch_key=?",
        (batch_key,)).fetchone()
    if existing is not None and existing["status"] == "established":
        prior_payload = json.loads(existing["payload_json"])
        declaration = {
            "cutover_date": cutover_date, "history_range": history_range,
            "initial_capture_cursor": initial_capture_cursor,
            "initial_validated_cursor": initial_validated_cursor,
            "known_coverage_gaps": known_coverage_gaps,
            "source_coverage_declaration": source_coverage_declaration or {
                "status": "unknown"},
            "imported_ranges": imported_ranges,
            "excluded_history_ranges": excluded_history_ranges,
            "verified_record_ids": verified_record_ids,
            "verified_parse_run_ids": verified_parse_run_ids,
        }
        if any(prior_payload.get(key) != value for key, value in declaration.items()):
            raise ValueError("established_baseline_payload_immutable")
        return {
            "baseline_id": existing["baseline_id"], "batch_key": batch_key,
            "status": existing["status"], "payload_hash": existing["payload_hash"],
            "blocking_reason": existing["blocking_reason"],
            "verification": json.loads(existing["verification_json"] or "{}"),
            "reused": True, "platform_cursor_untouched": True,
        }
    checkpoint = json.loads(batch["checkpoint"] or "{}")
    selection = checkpoint.get("initialization")
    records: list[sqlite3.Row] = []
    if selection is not None and selection.get("record_ids") is not None:
        selected_ids = list(selection["record_ids"])
        records = _records_by_id(conn, selected_ids)
        by_selected_id = {row["record_id"]: row for row in records}
        canonical_ids = []
        for record_id in selected_ids:
            row = by_selected_id.get(record_id)
            if row is None or row["commit_status"] != "reused":
                continue
            refs = json.loads(row["commit_refs"] or "{}")
            canonical_id = refs.get("canonical_committed_record_id")
            if isinstance(canonical_id, str) and canonical_id not in selected_ids:
                canonical_ids.append(canonical_id)
        record_ids = selected_ids + [
            record_id for record_id in canonical_ids if record_id not in selected_ids]
        records = _records_by_id(conn, record_ids)
        document_ids = sorted({row["document_id"] for row in records})
    else:
        documents = conn.execute(
            "SELECT * FROM import_document WHERE init_batch_key=? AND profile=?"
            " ORDER BY document_id", (batch_key, _profile_value(profile))).fetchall()
        document_ids = [row["document_id"] for row in documents]
        record_ids = []
        if document_ids:
            placeholders = ",".join("?" for _ in document_ids)
            records = conn.execute(
                f"SELECT r.* FROM import_record r JOIN import_document d"
                f" ON d.document_id=r.document_id"
                f" WHERE r.document_id IN ({placeholders})"
                f" AND r.parse_run_id=d.active_parse_run_id"
                f" ORDER BY r.document_id,r.line_start,r.line_end,r.record_id",
                document_ids).fetchall()
            record_ids = [row["record_id"] for row in records]
    by_id = {row["record_id"]: row for row in records}
    outside = [record_id for record_id in verified_record_ids if record_id not in by_id]
    if outside:
        raise ValueError(f"baseline_record_out_of_scope:{outside[0]}")
    run_ids = {row["parse_run_id"] for row in records}
    if any(run_id not in run_ids for run_id in verified_parse_run_ids):
        raise ValueError("baseline_parse_run_out_of_scope")
    if any(by_id[record_id]["parse_run_id"] not in verified_parse_run_ids
           for record_id in verified_record_ids):
        raise ValueError("baseline_record_run_not_verified")
    if source_scope is None:
        if document_ids:
            placeholders = ",".join("?" for _ in document_ids)
            source_ids = {row[0] for row in conn.execute(
                f"SELECT DISTINCT source_id FROM import_document"
                f" WHERE document_id IN ({placeholders})", document_ids)
                if isinstance(row[0], str) and row[0]}
        else:
            source_ids = set()
    else:
        if (not isinstance(source_scope, list)
                or any(not isinstance(value, str) or not value.strip()
                       for value in source_scope)):
            raise ValueError("invalid_baseline_source_scope")
        source_ids = set(source_scope)

    registered = _registered_gap_record_ids(known_coverage_gaps)
    verified = set(verified_record_ids)
    errors = [row for row in records
              if row["parse_status"] == "error" or row["error_code"]]
    unregistered_errors = [
        row["record_id"] for row in errors if row["record_id"] not in registered]
    incomplete = []
    unaccounted = []
    report_conflicts = _active_report_conflicts(
        conn, profile=_profile_value(profile), source_ids=source_ids,
        history_range=history_range)
    for row in records:
        payload = json.loads(row["payload_json"])
        excluded = _excluded_record(payload, excluded_history_ranges)
        if row["record_id"] in verified:
            complete = False
            if row["record_kind"] == "transaction":
                complete = row["commit_status"] in {"committed", "reused"}
            elif row["record_kind"] in {"rule", "precedent"}:
                complete = row["commit_status"] in {"committed", "reused"}
            elif row["record_kind"] == "report":
                complete = row["reconciliation_status"] in {
                    "matched", "unverified_external"}
            elif row["record_kind"] == "note":
                complete = True
            if not complete and not excluded:
                incomplete.append(row["record_id"])
        elif row not in errors and row["record_kind"] != "note" \
                and row["record_id"] not in registered and not excluded:
            committed = row["commit_status"] in {"committed", "reused"}
            reconciled = row["reconciliation_status"] in {
                "matched", "unverified_external"}
            if not (committed or reconciled):
                unaccounted.append(row["record_id"])
    reasons = []
    if unregistered_errors:
        reasons.append("unregistered_error")
    if incomplete:
        reasons.append("selected_records_incomplete")
    if unaccounted:
        reasons.append("unexcluded_history_records")
    if report_conflicts:
        reasons.append("external_report_conflict")
    status = "blocked" if reasons else "established"
    verification = {
        "schema_version": "initialization_baseline_verification_v1",
        "unregistered_error_record_ids": unregistered_errors,
        "incomplete_record_ids": incomplete,
        "unaccounted_record_ids": unaccounted,
        "report_conflict_record_ids": report_conflicts,
        "registered_gap_record_ids": sorted(registered),
        "verified_record_ids": verified_record_ids,
        "verified_parse_run_ids": verified_parse_run_ids,
        "record_ids": record_ids,
        "document_ids": document_ids,
    }
    manifest = current_imported_ruleset_manifest(conn, registry)
    effective = with_imported_rules(conn, registry, manifest=manifest)
    payload = {
        "schema_version": "initialization_baseline_v1",
        "cutover_date": cutover_date, "history_range": history_range,
        "initial_capture_cursor": initial_capture_cursor,
        "initial_validated_cursor": initial_validated_cursor,
        "known_coverage_gaps": known_coverage_gaps,
        "source_coverage_declaration": source_coverage_declaration or {
            "status": "unknown"},
        "rule_registry_version": {
            "base_version": manifest["base_version"],
            "imported_ruleset_manifest": manifest,
            "ruleset_hash": manifest["ruleset_hash"],
            "effective_version": effective.version,
        },
        "imported_ranges": imported_ranges,
        "excluded_history_ranges": excluded_history_ranges,
        "verified_record_ids": verified_record_ids,
        "verified_parse_run_ids": verified_parse_run_ids,
        "source_scope": sorted(source_ids),
        "platform_cursor_untouched": True,
    }
    payload_hash = hashlib.sha256(
        canonical_json(payload).encode("utf-8")).hexdigest()
    if status == "established":
        verification["established_payload_hash"] = payload_hash
    try:
        existing = conn.execute(
            "SELECT * FROM initialization_baseline WHERE batch_key=?",
            (batch_key,)).fetchone()
        timestamp = iso(now())
        reused = False
        if existing is not None:
            prior_verification = json.loads(existing["verification_json"] or "{}")
            established_hash = prior_verification.get("established_payload_hash")
            if established_hash == existing["payload_hash"]:
                verification["established_payload_hash"] = established_hash
                if existing["payload_hash"] != payload_hash:
                    raise ValueError("established_baseline_payload_immutable")
        if existing is None:
            baseline_id = new_id("base")
            conn.execute(
                "INSERT INTO initialization_baseline (baseline_id,batch_key,"
                " profile,status,schema_version,payload_json,payload_hash,"
                " verification_json,blocking_reason,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (baseline_id, batch_key, _profile_value(profile), status,
                 payload["schema_version"], canonical_json(payload), payload_hash,
                 canonical_json(verification), ",".join(reasons) or None,
                 timestamp, timestamp))
        else:
            baseline_id = existing["baseline_id"]
            reused = (existing["payload_hash"] == payload_hash
                      and existing["status"] == status
                      and existing["verification_json"] == canonical_json(verification))
            if not reused:
                conn.execute(
                    "UPDATE initialization_baseline SET status=?,payload_json=?,"
                    " payload_hash=?,verification_json=?,blocking_reason=?,"
                    " updated_at=? WHERE baseline_id=?",
                    (status, canonical_json(payload), payload_hash,
                     canonical_json(verification), ",".join(reasons) or None,
                     timestamp, baseline_id))
        if not reused:
            audit(conn, action="initialization_baseline", result=status,
                  batch_id=batch_key, decision=canonical_json({
                      "baseline_id": baseline_id, "payload_hash": payload_hash,
                      "verification": verification}))
    except BaseException:
        raise
    return {"baseline_id": baseline_id, "batch_key": batch_key,
            "status": status, "payload_hash": payload_hash,
            "blocking_reason": ",".join(reasons) or None,
            "verification": verification, "reused": reused,
            "platform_cursor_untouched": True}


@_serializes_review
def validate_initialization_baseline(conn: sqlite3.Connection, registry, *,
                                     baseline_id: str) -> dict:
    """复核 active 报告冲突；已冻结的 payload 与 verification 永不重写。"""
    baseline = conn.execute(
        "SELECT * FROM initialization_baseline WHERE baseline_id=?",
        (baseline_id,)).fetchone()
    if baseline is None:
        raise ValueError("initialization_baseline_not_found")
    if registry.profile.value != baseline["profile"]:
        raise ValueError("import_profile_mismatch")
    return _refresh_baseline_report_conflicts(
        conn, baseline, audit_prefix="validated")
