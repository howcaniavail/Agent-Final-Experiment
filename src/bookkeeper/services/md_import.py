"""M6B 历史 Markdown 本地证据暂存与解析器重放。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from functools import wraps
from pathlib import Path

from bookkeeper.domain.enums import ParseRunStatus
from bookkeeper.domain.timeutil import iso, now
from bookkeeper.evidence.store import EvidenceIntegrityError, EvidenceStore
from bookkeeper.services.batch import get_or_create_batch
from bookkeeper.services.helpers import audit
from bookkeeper.services.parsers.markdown_import import (
    PARSER_VERSION,
    SCHEMA_VERSION,
    MarkdownParseFailure,
    canonical_json,
    content_hash,
    parse_markdown,
    record_key,
)
from bookkeeper.services.posting import PostingConflictError
from bookkeeper.services.structuring import _finalize_run, _get_or_create_parse_run


def _validated_staging_record(conn: sqlite3.Connection, record_id: str) -> sqlite3.Row:
    """重读并绑定记录、内容哈希与 parse_run 快照；调用方事务边界不变。"""
    try:
        row = conn.execute(
            "SELECT * FROM import_record WHERE record_id=?", (record_id,),
        ).fetchone()
        if row is None:
            raise ValueError("record_missing")
        run = conn.execute(
            "SELECT * FROM parse_run WHERE parse_run_id=? AND status='succeeded'",
            (row["parse_run_id"],),
        ).fetchone()
        if run is None:
            raise ValueError("parse_run_missing")
        payload = json.loads(row["payload_json"])
        snapshot = json.loads(run["result_payload"])
        if not isinstance(payload, dict) or not isinstance(snapshot, dict):
            raise ValueError("payload_shape")
        snapshots = snapshot.get("records")
        if not isinstance(snapshots, list):
            raise ValueError("snapshot_records")
        matches = [item for item in snapshots
                   if isinstance(item, dict) and item.get("record_key") == row["record_key"]]
        if len(matches) != 1:
            raise ValueError("snapshot_record_key")
        expected = matches[0]
        actual_key = record_key(row["line_start"], row["line_end"], row["raw_text"])
        actual_hash = content_hash(payload)
        if actual_key != row["record_key"] or actual_hash != row["payload_hash"]:
            raise ValueError("record_digest")
        # review_status 是提交／审核工作流投影，不属于 parser 不可变快照。
        fields = ("record_key", "record_kind", "heading_path", "line_start",
                  "line_end", "raw_text", "payload_hash", "parse_status",
                  "error_code")
        if any(expected.get(field) != row[field] for field in fields) \
                or expected.get("payload") != payload \
                or expected.get("payload_hash") != actual_hash:
            raise ValueError("snapshot_mismatch")
        return row
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PostingConflictError("import_staging_integrity") from exc


def _identity(source_id: str, platform: str, account_id: str, profile: str,
              raw: bytes) -> tuple[str, str, str]:
    digest = hashlib.sha256(canonical_json({
        "source_id": source_id, "platform": platform, "account_id": account_id,
        "profile": profile, "content_hash": hashlib.sha256(raw).hexdigest(),
    }).encode("utf-8")).hexdigest()
    document_id = f"imd-{digest[:24]}"
    batch_key = f"init-md-{digest[:32]}"
    return document_id, batch_key, f"{batch_key}-{document_id}"


def _run_result(conn: sqlite3.Connection, document: sqlite3.Row,
                run: sqlite3.Row, *, reused: bool) -> dict:
    payload = json.loads(run["result_payload"]) if run["result_payload"] else {}
    return {
        "document_id": document["document_id"],
        "evidence_id": document["evidence_id"],
        "parse_run_id": run["parse_run_id"],
        "parser_version": run["parser_version"],
        "document_type": payload.get("document_type", document["document_type"]),
        "status": run["status"],
        "reused": reused,
        "record_count": len(payload.get("records", [])),
        "error": run["error"],
    }


def _serializes_document_flow(function):
    """公开入口自持写事务；调用方已有事务时绝不接管其边界。"""
    @wraps(function)
    def wrapped(conn: sqlite3.Connection, *args, **kwargs):
        owns_transaction = not conn.in_transaction
        if owns_transaction:
            conn.execute("BEGIN IMMEDIATE")
        try:
            result = function(conn, *args, **kwargs)
            if owns_transaction:
                conn.execute("COMMIT")
            return result
        except BaseException:
            if owns_transaction and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    return wrapped


@_serializes_document_flow
def stage_markdown(conn: sqlite3.Connection, store: EvidenceStore, path: Path, *,
                   source_id: str, platform: str, account_id: str, profile: str,
                   storage_period: str, kind: str | None = None,
                   parser_version: str = PARSER_VERSION) -> dict:
    """保存原 MD 的只读副本并暂存；不生成观察、事项、规则或分录。"""
    raw = path.read_bytes()
    document_id, batch_key, local_key = _identity(
        source_id, platform, account_id, profile, raw)
    get_or_create_batch(conn, batch_key, "initialization", storage_period)
    batch = conn.execute(
        "SELECT * FROM batch WHERE batch_key=?", (batch_key,)).fetchone()
    if batch["trigger_type"] != "initialization":
        raise ValueError("initialization_batch_required")
    checkpoint = json.loads(batch["checkpoint"] or "{}")
    marker = {
        "document_id": document_id, "content_hash": hashlib.sha256(raw).hexdigest(),
        "kind": "markdown_staging_v1", "source_id": source_id,
        "platform": platform, "account_id": account_id, "profile": profile,
    }
    staging = checkpoint.get("m6_staging")
    if staging is not None and (
            any(staging.get(field) != value for field, value in marker.items())
            or set(staging) - set(marker) - {"evidence_id"}):
        raise ValueError("initialization_batch_parent_conflict")
    if staging is None:
        checkpoint["m6_staging"] = marker
        conn.execute("UPDATE batch SET checkpoint=? WHERE batch_key=?",
                     (json.dumps(checkpoint, ensure_ascii=False), batch_key))

    content_hash = hashlib.sha256(raw).hexdigest()
    document = conn.execute(
        "SELECT * FROM import_document WHERE document_id=?", (document_id,),
    ).fetchone()
    if document is None:
        conflict = conn.execute(
            "SELECT document_id FROM import_document WHERE source_id=? AND"
            " account_id=? AND profile=? AND content_hash=?",
            (source_id, account_id, profile, content_hash)).fetchone()
        if conflict is not None:
            raise ValueError("import_document_identity_conflict")
        evidence_id = store.save_local(
            conn, source_id=source_id, platform=platform, account_id=account_id,
            source_type="md_import", profile=profile, local_key=local_key,
            storage_period=storage_period, parser_version=parser_version,
            import_batch_key=batch_key, raw_bytes=raw, ext="md")
        timestamp = iso(now())
        conn.execute(
            "INSERT INTO import_document (document_id,source_id,platform,account_id,"
            "profile,evidence_id,content_hash,source_name,document_type,status,"
            "active_parse_run_id,init_batch_key,created_at,updated_at) VALUES "
            "(?,?,?,?,?,?,?,?,?,'staging',NULL,?,?,?)",
            (document_id, source_id, platform, account_id, profile, evidence_id,
             content_hash, path.name, kind or "unknown", batch_key, timestamp,
             timestamp))
        document = conn.execute(
            "SELECT * FROM import_document WHERE document_id=?", (document_id,),
        ).fetchone()
    else:
        expected = (source_id, platform, account_id, profile, content_hash, batch_key)
        actual = tuple(document[key] for key in (
            "source_id", "platform", "account_id", "profile", "content_hash",
            "init_batch_key"))
        if (actual != expected
                or checkpoint["m6_staging"].get("evidence_id")
                != document["evidence_id"]
                or store.read(conn, document["evidence_id"]) != raw):
            raise ValueError("import_document_identity_conflict")
    evidence_id = document["evidence_id"]

    return _execute_parse(
        conn, document, raw, kind=kind, parser_version=parser_version)


def _activate(conn: sqlite3.Connection, document: sqlite3.Row,
              run: sqlite3.Row, document_type: str) -> None:
    valid = conn.execute(
        "SELECT parse_run_id FROM parse_run WHERE parse_run_id=? AND evidence_id=?"
        " AND status='succeeded'",
        (run["parse_run_id"], document["evidence_id"])).fetchone()
    if valid is None:
        raise ValueError("active_parse_run_scope_violation")
    if document["active_parse_run_id"] == run["parse_run_id"]:
        return
    conn.execute(
        "UPDATE import_document SET document_type=?,status='staged',"
        "active_parse_run_id=?,updated_at=? WHERE document_id=?",
        (document_type, run["parse_run_id"], iso(now()), document["document_id"]))
    audit(conn, action="md_active_parse_run", result="activated",
          batch_id=document["init_batch_key"], evidence_id=document["evidence_id"],
          decision=canonical_json({
              "previous_parse_run_id": document["active_parse_run_id"],
              "parse_run_id": run["parse_run_id"],
              "parser_version": run["parser_version"]}))


def _execute_parse(conn: sqlite3.Connection, document: sqlite3.Row, raw: bytes,
                   *, kind: str | None, parser_version: str) -> dict:
    run = _get_or_create_parse_run(
        conn, evidence_id=document["evidence_id"], capture_id=None,
        parser_version=parser_version)
    if run["status"] != ParseRunStatus.RUNNING.value:
        if (run["status"] == ParseRunStatus.SUCCEEDED.value
                and document["active_parse_run_id"] is None):
            payload = json.loads(run["result_payload"])
            _activate(conn, document, run, payload["document_type"])
            document = conn.execute(
                "SELECT * FROM import_document WHERE document_id=?",
                (document["document_id"],)).fetchone()
        return _run_result(conn, document, run, reused=True)
    try:
        parsed = parse_markdown(raw, explicit_kind=kind)
    except MarkdownParseFailure as exc:
        failure_payload = {
            "payload_kind": "markdown_staging_v1", "schema_version": SCHEMA_VERSION,
            "document_type": kind or "unknown", "records": [],
            "error_summary": {"count": 1, "codes": {str(exc): 1}},
            "input_content_hash": hashlib.sha256(raw).hexdigest(),
        }
        _finalize_run(conn, run["parse_run_id"],
                      status=ParseRunStatus.FAILED_DETERMINISTIC.value,
                      result_payload=canonical_json(failure_payload),
                      error=str(exc))
        audit(conn, action="md_parse_run", result="failed_deterministic",
              batch_id=document["init_batch_key"],
              evidence_id=document["evidence_id"])
        run = conn.execute("SELECT * FROM parse_run WHERE parse_run_id=?",
                           (run["parse_run_id"],)).fetchone()
        return _run_result(conn, document, run, reused=False)

    timestamp = iso(now())
    for record in parsed["records"]:
        record_id = "imr-" + hashlib.sha256(
            f"{run['parse_run_id']}|{record['record_key']}".encode()
        ).hexdigest()[:24]
        conn.execute(
            "INSERT INTO import_record (record_id,document_id,parse_run_id,"
            "record_key,record_kind,heading_path,line_start,line_end,raw_text,"
            "payload_json,payload_hash,parse_status,error_code,review_status,"
            "commit_status,created_at,updated_at) VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'uncommitted',?,?) "
            "ON CONFLICT(parse_run_id,record_key) DO NOTHING",
            (record_id, document["document_id"], run["parse_run_id"],
             record["record_key"], record["record_kind"], record["heading_path"],
             record["line_start"], record["line_end"], record["raw_text"],
             canonical_json(record["payload"]), record["payload_hash"],
             record["parse_status"], record["error_code"],
             record["review_status"], timestamp, timestamp))
        saved = conn.execute(
            "SELECT * FROM import_record WHERE parse_run_id=? AND record_key=?",
            (run["parse_run_id"], record["record_key"])).fetchone()
        expected = (document["document_id"], canonical_json(record["payload"]),
                    record["raw_text"])
        actual = (saved["document_id"], saved["payload_json"], saved["raw_text"])
        if actual != expected:
            raise ValueError("running_parse_record_conflict")
    _finalize_run(conn, run["parse_run_id"],
                  status=ParseRunStatus.SUCCEEDED.value,
                  result_payload=canonical_json(parsed))
    run = conn.execute("SELECT * FROM parse_run WHERE parse_run_id=?",
                       (run["parse_run_id"],)).fetchone()
    _activate(conn, document, run, parsed["document_type"])
    document = conn.execute("SELECT * FROM import_document WHERE document_id=?",
                            (document["document_id"],)).fetchone()
    return _run_result(conn, document, run, reused=False)


@_serializes_document_flow
def replay_markdown(conn: sqlite3.Connection, store: EvidenceStore, *,
                    document_id: str, kind: str | None = None,
                    parser_version: str = PARSER_VERSION) -> dict:
    """仅从已保存的本地证据重放；文件路径不参与新版本输入。"""
    document = conn.execute("SELECT * FROM import_document WHERE document_id=?",
                            (document_id,)).fetchone()
    if document is None:
        raise ValueError("import_document_not_found")
    try:
        raw = store.read(conn, document["evidence_id"])
    except EvidenceIntegrityError as exc:
        run = _get_or_create_parse_run(
            conn, evidence_id=document["evidence_id"], capture_id=None,
            parser_version=parser_version)
        if run["status"] != ParseRunStatus.RUNNING.value:
            return _run_result(conn, document, run, reused=True)
        code = "evidence_integrity:" + str(exc).split(":", 1)[0]
        failure_payload = {
            "payload_kind": "markdown_staging_v1", "schema_version": SCHEMA_VERSION,
            "document_type": kind or document["document_type"], "records": [],
            "error_summary": {"count": 1, "codes": {code: 1}},
            "input_content_hash": document["content_hash"],
        }
        _finalize_run(conn, run["parse_run_id"],
                      status=ParseRunStatus.FAILED_DETERMINISTIC.value,
                      result_payload=canonical_json(failure_payload), error=code)
        audit(conn, action="md_parse_run", result="failed_deterministic",
              batch_id=document["init_batch_key"],
              evidence_id=document["evidence_id"])
        run = conn.execute("SELECT * FROM parse_run WHERE parse_run_id=?",
                           (run["parse_run_id"],)).fetchone()
        return _run_result(conn, document, run, reused=False)
    return _execute_parse(
        conn, document, raw, kind=kind, parser_version=parser_version)


def preview_import(conn: sqlite3.Connection, *, document_id: str,
                   parser_version: str | None = None,
                   record_ids: list[str] | None = None) -> dict:
    """纯查询预览；哈希绑定 run 快照及选择集，不执行任何提交校验。"""
    document = conn.execute(
        "SELECT * FROM import_document WHERE document_id=?", (document_id,),
    ).fetchone()
    if document is None:
        raise ValueError("import_document_not_found")
    if parser_version is None:
        if document["active_parse_run_id"] is None:
            raise ValueError("active_parse_run_unavailable")
        run = conn.execute(
            "SELECT * FROM parse_run WHERE parse_run_id=? AND evidence_id=?"
            " AND status='succeeded'",
            (document["active_parse_run_id"], document["evidence_id"])).fetchone()
    else:
        run = conn.execute(
            "SELECT * FROM parse_run WHERE evidence_id=? AND parser_version=?"
            " AND status='succeeded'",
            (document["evidence_id"], parser_version)).fetchone()
    if run is None:
        raise ValueError("preview_parse_run_unavailable_or_out_of_scope")
    rows = conn.execute(
        "SELECT * FROM import_record WHERE document_id=? AND parse_run_id=?"
        " ORDER BY line_start,line_end,record_key",
        (document_id, run["parse_run_id"])).fetchall()
    if record_ids is not None:
        requested = set(record_ids)
        if len(requested) != len(record_ids):
            raise ValueError("preview_record_ids_duplicated")
        rows = [row for row in rows if row["record_id"] in requested]
        if len(rows) != len(requested):
            raise ValueError("preview_record_id_out_of_run")

    kind_counts = {kind: 0 for kind in
                   ("transaction", "rule", "precedent", "report", "note")}
    category_totals: dict[str, int] = {}
    unknown_fields: dict[str, list[str]] = {}
    submittable = 0
    errors = 0
    duplicate_groups: dict[tuple, list[str]] = {}
    output_records = []
    for row in rows:
        row = _validated_staging_record(conn, row["record_id"])
        payload = json.loads(row["payload_json"])
        kind = row["record_kind"]
        if kind in kind_counts:
            kind_counts[kind] += 1
        if row["parse_status"] == "error" or row["error_code"]:
            errors += 1
        elif kind == "transaction":
            submittable += 1
            direction = payload.get("direction")
            amount = payload.get("amount_minor")
            if (direction in {"expense", "refund"}
                    and type(amount) is int):  # bool 不是合法金额
                sign = 1 if direction == "expense" else -1
                category = payload.get("category_id", "unknown")
                category_totals[category] = category_totals.get(category, 0) + sign * amount
            duplicate_key = (
                payload.get("external_id")
                if payload.get("external_id") not in {None, "unknown"}
                else (payload.get("business_date"), payload.get("merchant"),
                      amount, direction))
            duplicate_groups.setdefault(duplicate_key, []).append(row["record_id"])
        missing = [field for field, value in payload.items() if value == "unknown"]
        if missing:
            unknown_fields[row["record_id"]] = missing
        output_records.append({
            "record_id": row["record_id"], "parse_run_id": row["parse_run_id"],
            "record_key": row["record_key"], "record_kind": kind,
            "heading_path": row["heading_path"], "line_start": row["line_start"],
            "line_end": row["line_end"], "raw_text": row["raw_text"],
            "payload": payload, "payload_hash": row["payload_hash"],
            "parse_status": row["parse_status"], "error_code": row["error_code"],
            "review_status": row["review_status"], "commit_status": row["commit_status"],
        })
    duplicates = [ids for ids in duplicate_groups.values() if len(ids) > 1]
    hash_input = {
        "parse_run_id": run["parse_run_id"],
        "result_payload_hash": hashlib.sha256(
            run["result_payload"].encode("utf-8")).hexdigest(),
        "selected": [{"record_id": row["record_id"],
                      "record_key": row["record_key"],
                      "payload_hash": row["payload_hash"]} for row in rows],
    }
    return {
        "document_id": document_id, "parse_run_id": run["parse_run_id"],
        "parser_version": run["parser_version"],
        "document_type": json.loads(run["result_payload"])["document_type"],
        "total_records": len(rows), "submittable_count": submittable,
        "potential_duplicate_count": sum(len(ids) - 1 for ids in duplicates),
        "potential_duplicate_groups": duplicates,
        "error_count": errors, "category_totals_minor": category_totals,
        "unknown_fields": unknown_fields, "kind_counts": kind_counts,
        "rule_count": kind_counts["rule"],
        "precedent_count": kind_counts["precedent"],
        "report_count": kind_counts["report"], "note_count": kind_counts["note"],
        "selected_record_ids": [row["record_id"] for row in rows],
        "records": output_records,
        "preview_hash": hashlib.sha256(
            canonical_json(hash_input).encode("utf-8")).hexdigest(),
    }
