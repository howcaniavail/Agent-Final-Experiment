"""历史 Markdown 的确定性、纯文本暂存解析器（M6B）。

只读取 UTF-8 文本；HTML、代码、链接和提示均按普通文本处理，绝不执行。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation

PARSER_VERSION = "md-import-1.0"
SCHEMA_VERSION = "markdown-staging-1.0"
DOCUMENT_KINDS = {
    "transaction", "rule", "report", "precedent", "note", "mixed", "unknown",
}
_SUPPORTED_RULE_FIELDS = {"rule_id", "优先级", "条件关键词", "目标类目", "有效期"}


class MarkdownParseFailure(ValueError):
    """文件级确定性失败；调用方负责写 failed_deterministic。"""


def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def content_hash(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def record_key(line_start: int, line_end: int, raw_text: str) -> str:
    basis = f"{line_start}:{line_end}:{raw_text}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _explicit_kind(text: str) -> str | None:
    match = re.search(
        r"<!--\s*import-type\s*:\s*([a-z]+)\s*-->", text, re.IGNORECASE)
    if match:
        kind = match.group(1).lower()
        if kind not in DOCUMENT_KINDS:
            raise MarkdownParseFailure(f"unsupported_document_kind:{kind}")
        return kind
    return None


def _split_row(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _amount_minor(raw: str) -> int:
    normalized = raw.replace(",", "").replace("￥", "").replace("¥", "").strip()
    try:
        value = Decimal(normalized)
        minor = value * 100
        if (not value.is_finite() or minor != minor.to_integral_value()
                or minor < 0 or minor > 9_000_000_000_000_000):
            raise ValueError("invalid_amount")
        return int(minor)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("invalid_amount") from exc


def _business_date(raw: str) -> str:
    normalized = raw.strip().replace("/", "-").replace("年", "-").replace("月", "-")
    normalized = normalized.removesuffix("日")
    try:
        parts = normalized.split("-")
        if len(parts) != 3:
            raise ValueError
        return date(*(int(part) for part in parts)).isoformat()
    except ValueError as exc:
        raise ValueError("invalid_date") from exc


def _transaction_row(cells: list[str], headings: list[str]) -> tuple[dict, str | None]:
    values = dict(zip(headings, cells))
    raw_date = values.get("日期") or values.get("date") or ""
    raw_amount = values.get("金额") or values.get("amount") or ""
    direction = values.get("方向") or values.get("direction") or "unknown"
    payload = {
        "business_date": "unknown",
        "merchant": values.get("商户") or values.get("merchant") or "unknown",
        "amount_minor": "unknown",
        "category_id": values.get("分类") or values.get("category") or "unknown",
        "direction": direction or "unknown",
        "platform": values.get("平台") or values.get("platform") or "unknown",
        "account_id": values.get("账户") or values.get("account") or "unknown",
        "external_id": (values.get("交易 ID") or values.get("交易ID")
                        or values.get("支付交易号") or values.get("external_id")
                        or "unknown"),
    }
    for field, aliases in (("product", ("商品", "product")),
                           ("remark", ("备注", "remark"))):
        if any(alias in values for alias in aliases):
            payload[field] = next(
                (values[alias] for alias in aliases if values.get(alias)), "unknown")
    if any(field in values for field in
           ("订单号", "商户订单号", "merchant_order_no")):
        payload["merchant_order_no"] = (
            values.get("订单号") or values.get("商户订单号")
            or values.get("merchant_order_no") or "unknown")
    error = None
    if raw_date.strip():
        try:
            payload["business_date"] = _business_date(raw_date)
        except ValueError:
            error = "invalid_date"
    if raw_amount.strip():
        try:
            payload["amount_minor"] = _amount_minor(raw_amount)
        except ValueError:
            error = error or "invalid_amount"
    if direction not in {"expense", "refund", "unknown"}:
        error = error or "unsupported_direction"
    return payload, error


def _new_record(kind: str, payload: dict, error: str | None, *,
                line_no: int, line: str, heading_path: list[str],
                line_end: int | None = None) -> dict:
    end = line_end if line_end is not None else line_no
    return {
        "record_key": record_key(line_no, end, line),
        "record_kind": kind,
        "heading_path": " > ".join(heading_path),
        "line_start": line_no,
        "line_end": end,
        "raw_text": line,
        "payload": payload,
        "payload_hash": content_hash(payload),
        "parse_status": "error" if error else "parsed",
        "error_code": error,
        "review_status": "pending_review",
    }


def _freeform_values(line: str) -> dict[str, str]:
    labels = ("商户", "商品", "备注", "金额", "方向", "分类", "平台", "账户", "订单号",
              "商户订单号", "交易ID", "交易 ID", "支付交易号")
    values: dict[str, str] = {}
    for label in labels:
        others = "|".join(labels)
        match = re.search(
            rf"{label}\s*[:：]\s*(.*?)(?=\s+(?:{others})\s*[:：]|$)", line)
        if match:
            values[label] = match.group(1).strip()
    date_match = re.search(
        r"\d{4}(?:-\d{1,2}-\d{1,2}|/\d{1,2}/\d{1,2}|年\d{1,2}月\d{1,2}日?)",
        line)
    if date_match:
        values["日期"] = date_match.group(0)
    if "金额" in values:
        amount_match = re.search(r"[￥¥]?\s*-?[\d,]+(?:\.\d+)?", values["金额"])
        if amount_match:
            values["金额"] = amount_match.group(0).replace(" ", "")
    return values


def _field_blocks(text: str):
    heading_path: list[str] = []
    block: list[tuple[int, str]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if heading or not line.strip():
            if block:
                yield heading_path, block
                block = []
            if heading:
                level = len(heading.group(1))
                heading_path = heading_path[:level - 1] + [heading.group(2)]
            continue
        if re.fullmatch(r"\s*<!--\s*import-type.*?-->\s*", line):
            continue
        block.append((line_no, line))
    if block:
        yield heading_path, block


def _fields(block: list[tuple[int, str]]) -> dict[str, str]:
    result = {}
    for _, line in block:
        match = re.match(r"\s*-?\s*([^：:]+)[：:]\s*(.*?)\s*$", line)
        if match:
            result[match.group(1).strip()] = match.group(2).strip()
    return result


def _result(raw: bytes, kind: str, records: list[dict]) -> dict:
    if not records:
        raise MarkdownParseFailure("document_kind_unrecognized")
    codes: dict[str, int] = {}
    for record in records:
        if record["error_code"]:
            codes[record["error_code"]] = codes.get(record["error_code"], 0) + 1
    return {
        "payload_kind": "markdown_staging_v1", "schema_version": SCHEMA_VERSION,
        "document_type": kind, "records": records,
        "error_summary": {"count": sum(codes.values()), "codes": codes},
        "input_content_hash": hashlib.sha256(raw).hexdigest(),
    }


def _parse_rule_document(raw: bytes, text: str) -> dict:
    records = []
    for headings, block in _field_blocks(text):
        values = _fields(block)
        payload = {"status": "draft"}
        error = None
        try:
            conditions = {"product": [], "merchant": [], "remark": []}
            for condition in re.split(r"[;；]", values["条件关键词"]):
                key, value = condition.split("=", 1)
                if key.strip() not in conditions:
                    raise ValueError
                conditions[key.strip()] = [v.strip() for v in value.split(",") if v.strip()]
            start, end = re.split(r"\s*至\s*", values["有效期"], maxsplit=1)
            payload.update({
                "rule_id": values["rule_id"],
                "priority": int(values["优先级"]),
                "conditions": conditions,
                "target_category_id": values["目标类目"],
                "effective_start": _business_date(start),
                "effective_end": _business_date(end),
                "status": "draft",
            })
            if not any(conditions.values()):
                raise ValueError
        except (KeyError, ValueError):
            error = "incomplete_rule_draft"
        unsupported_fields = sorted(set(values) - _SUPPORTED_RULE_FIELDS)
        if unsupported_fields:
            error = "unsupported_rule_semantics"
            payload["unsupported_fields"] = unsupported_fields
        records.append(_new_record(
            "rule", payload, error, line_no=block[0][0],
            line="\n".join(line for _, line in block), heading_path=headings,
            line_end=block[-1][0]))
    return _result(raw, "rule", records)


def _parse_report_document(raw: bytes, text: str) -> dict:
    records = []
    for headings, block in _field_blocks(text):
        values = _fields(block)
        error = None
        try:
            period = values["期间"]
            date.fromisoformat(period + "-01")
            total = _amount_minor(values["外部总额"])
            if values["profile"] not in {"course", "personal"}:
                raise ValueError
        except (KeyError, ValueError):
            error = "incomplete_report"
        payload = {
            "period": values.get("期间", "unknown"),
            "profile": values.get("profile", "unknown"),
            "external_total_minor": total if error is None else "unknown",
            "source": values.get("来源", "unknown"),
        }
        records.append(_new_record(
            "report", payload, error, line_no=block[0][0],
            line="\n".join(line for _, line in block), heading_path=headings,
            line_end=block[-1][0]))
    return _result(raw, "report", records)


def _parse_precedent_document(raw: bytes, text: str) -> dict:
    records = []
    for headings, block in _field_blocks(text):
        values = _fields(block)
        context = {}
        error = None
        try:
            for item in re.split(r"[;；]", values.get("上下文", "")):
                if item.strip():
                    key, value = item.split("=", 1)
                    context[key.strip()] = value.strip()
            if values["scope"] not in {"single_event", "scenario"}:
                raise ValueError
            if not values["建议目标"]:
                raise ValueError
        except (KeyError, ValueError):
            error = "incomplete_precedent_draft"
        payload = {
            "suggested_target_category_id": values.get("建议目标", "unknown"),
            "scope": values.get("scope", "unknown"), "context": context,
            "status": "draft",
        }
        if values.get("event_id"):
            payload["event_id"] = values["event_id"]
        records.append(_new_record(
            "precedent", payload, error, line_no=block[0][0],
            line="\n".join(line for _, line in block), heading_path=headings,
            line_end=block[-1][0]))
    return _result(raw, "precedent", records)


def _parse_note_document(raw: bytes, text: str) -> dict:
    records = []
    for headings, block in _field_blocks(text):
        raw_note = "\n".join(line for _, line in block)
        records.append(_new_record(
            "note", {"note": raw_note}, None, line_no=block[0][0], line=raw_note,
            heading_path=headings, line_end=block[-1][0]))
    return _result(raw, "note", records)


def _parse_mixed_document(raw: bytes, text: str) -> dict:
    aliases = {
        "transaction": "transaction", "流水": "transaction", "历史流水": "transaction",
        "rule": "rule", "规则": "rule", "规则草稿": "rule",
        "report": "report", "报告": "report", "月报": "report",
        "precedent": "precedent", "先例": "precedent", "先例草稿": "precedent",
        "note": "note", "说明": "note", "备注": "note",
    }
    records = []
    heading_path: list[str] = []
    section_kind = "unknown"
    headings: list[str] | None = None
    field_block: list[tuple[int, str]] = []

    def flush_field_block() -> None:
        nonlocal field_block
        if not field_block:
            return
        block_text = "\n".join(line for _, line in field_block)
        parser = {"rule": _parse_rule_document, "report": _parse_report_document,
                  "precedent": _parse_precedent_document}[section_kind]
        parsed = parser(block_text.encode("utf-8"), block_text)["records"]
        assert len(parsed) == 1
        record = parsed[0]
        offset = field_block[0][0] - 1
        record["line_start"] += offset
        record["line_end"] += offset
        record["heading_path"] = " > ".join(heading_path)
        record["record_key"] = record_key(
            record["line_start"], record["line_end"], record["raw_text"])
        records.append(record)
        field_block = []

    for line_no, line in enumerate(text.splitlines(), start=1):
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if heading:
            flush_field_block()
            level = len(heading.group(1))
            title = heading.group(2)
            heading_path = heading_path[:level - 1] + [title]
            section_kind = aliases.get(title.strip().lower(), "unknown")
            headings = None
            continue
        if not line.strip():
            flush_field_block()
            continue
        if re.fullmatch(r"\s*<!--\s*import-type.*?-->\s*", line):
            continue
        if section_kind in {"rule", "report", "precedent"}:
            field_block.append((line_no, line))
            continue
        if section_kind == "transaction":
            if line.lstrip().startswith("|"):
                cells = _split_row(line)
                if headings is None:
                    headings = cells
                    continue
                if all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", ""))
                       for cell in cells):
                    continue
                payload, error = _transaction_row(cells, headings)
            else:
                values = _freeform_values(line)
                payload, error = _transaction_row(list(values.values()), list(values))
                if not values:
                    payload = {key: "unknown" for key in payload}
                    error = "unrecognized_record"
            records.append(_new_record(
                "transaction", payload, error, line_no=line_no, line=line,
                heading_path=heading_path))
        elif section_kind == "note":
            records.append(_new_record(
                "note", {"note": line}, None, line_no=line_no, line=line,
                heading_path=heading_path))
        else:
            records.append(_new_record(
                section_kind, {"raw_text": line}, "unclassified_section",
                line_no=line_no, line=line, heading_path=heading_path))
    flush_field_block()
    return _result(raw, "mixed", records)


def parse_markdown(raw: bytes, *, explicit_kind: str | None = None) -> dict:
    """返回文档类型及完整行级暂存快照，不写数据库或文件。"""
    if explicit_kind is not None and explicit_kind not in DOCUMENT_KINDS:
        raise MarkdownParseFailure(f"unsupported_document_kind:{explicit_kind}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MarkdownParseFailure("invalid_utf8") from exc
    marked_kind = _explicit_kind(text)
    inferred = None
    if re.search(r"\|\s*日期\s*\|[^\n]*商户\s*\|", text):
        inferred = "transaction"
    elif all(label in text for label in ("rule_id：", "优先级：", "条件关键词：", "目标类目：")):
        inferred = "rule"
    elif all(label in text for label in ("期间：", "profile：", "外部总额：")):
        inferred = "report"
    elif all(label in text for label in ("建议目标：", "scope：", "上下文：")):
        inferred = "precedent"
    elif re.search(r"^#{1,6}\s*(?:说明|备注)\s*$", text, re.MULTILINE):
        inferred = "note"
    kind = marked_kind or explicit_kind or inferred
    if kind in {None, "unknown"}:
        raise MarkdownParseFailure("document_kind_required")
    if kind == "rule":
        return _parse_rule_document(raw, text)
    if kind == "report":
        return _parse_report_document(raw, text)
    if kind == "precedent":
        return _parse_precedent_document(raw, text)
    if kind == "note":
        return _parse_note_document(raw, text)
    if kind == "mixed":
        return _parse_mixed_document(raw, text)
    if kind != "transaction":
        raise MarkdownParseFailure(f"document_kind_not_implemented:{kind}")

    records = []
    heading_path: list[str] = []
    headings: list[str] | None = None
    for line_no, line in enumerate(text.splitlines(), start=1):
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if heading:
            level = len(heading.group(1))
            heading_path = heading_path[:level - 1] + [heading.group(2)]
            headings = None
            continue
        if not line.strip() or re.fullmatch(r"\s*<!--\s*import-type.*?-->\s*", line):
            continue
        if line.lstrip().startswith("|"):
            cells = _split_row(line)
            if headings is None:
                headings = cells
                continue
            if all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", ""))
                   for cell in cells):
                continue
            payload, error = _transaction_row(cells, headings)
        else:
            values = _freeform_values(line)
            if values:
                payload, error = _transaction_row(
                    list(values.values()), list(values))
            else:
                payload = {key: "unknown" for key in (
                    "business_date", "merchant", "amount_minor", "category_id",
                    "direction", "platform", "account_id", "external_id")}
                error = "unrecognized_record"
        records.append(_new_record(
            "transaction", payload, error, line_no=line_no, line=line,
            heading_path=heading_path))
    if not records:
        raise MarkdownParseFailure("document_kind_unrecognized")
    codes: dict[str, int] = {}
    for record in records:
        if record["error_code"]:
            codes[record["error_code"]] = codes.get(record["error_code"], 0) + 1
    return {
        "payload_kind": "markdown_staging_v1",
        "schema_version": SCHEMA_VERSION,
        "document_type": kind,
        "records": records,
        "error_summary": {"count": sum(codes.values()), "codes": codes},
        "input_content_hash": hashlib.sha256(raw).hexdigest(),
    }
