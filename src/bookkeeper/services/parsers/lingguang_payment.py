"""真实灵光固定模板文本专用解析器（隔离实现，M7）。

版本 lingguang-payment-text-1.0。输入为 LingguangCliPaymentAdapter 保存的
规范 JSON UTF-8 信封（format_version=lingguang-payment-envelope-1.0）。

安全口径：
- 只支持固定模板，不做通用自然语言推断；
- declared_range 只取自上游正文“查询区间”行，绝不把请求回显当上游声明；
- 金额一律用 Decimal 精确转整数分，禁止 float；
- paid_at 必须带有效时区偏移（拒 naive 与 date-only），且按绝对时刻落在
  Asia/Shanghai 请求日期半开区间 [start_day 00:00, end_day 00:00) 内；
- 非法金额、缺 paid_at/金额、区间缺失或不符、笔数或合计不勾稽、
  表格截断/结构不完整、多表或歧义一律抛 ParseFailure；
- 只有正文显式声明空结果且表格 0 行、笔数与合计均为 0 时
  empty_declared=True；
- 上游 warnings 原样进入 ParseResult.adapter_warnings，不过滤。

已知限制：上游无平台交易号（tx_id）时，compute_identity_key 退化为
evidence_ref|raw_location，跨证据重复采集的同笔交易会产生不同
identity_key，可能形成重复观察候选；本解析器不生成伪平台 ID，也不修改
去重算法，依赖内容指纹、跨源核对与双轨验证承接。
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

from bookkeeper.domain.enums import ConsumptionKind
from bookkeeper.domain.models import ParsedObservation, ParseResult
from bookkeeper.domain.timeutil import TZ
from bookkeeper.services.parsers import ParseFailure

PARSER_VERSION = "lingguang-payment-text-1.0"
SOURCE_TYPE = "payment"
ENVELOPE_FORMAT_VERSION = "lingguang-payment-envelope-1.0"

CONTRACT_COLUMNS = (
    "tx_id",
    "merchant",
    "product",
    "paid_at",
    "paid_amount",
    "consumption_kind",
    "merchant_order_no",
)
_REQUIRED_COLUMN_SET = frozenset(CONTRACT_COLUMNS)
_VALID_KINDS = {k.value for k in ConsumptionKind}

_RANGE_RE = re.compile(
    r"^查询区间\s*[:：]\s*\[\s*(\d{4}-\d{2}-\d{2})\s*,\s*"
    r"(\d{4}-\d{2}-\d{2})\s*\)\s*$")
_COUNT_RE = re.compile(r"^明细笔数\s*[:：]\s*(\d+)\s*(?:笔)?\s*$")
_TOTAL_RE = re.compile(
    r"^支出合计\s*[:：]\s*[¥￥]?\s*"
    r"([+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?)\s*(?:元)?\s*$")
_EMPTY_RE = re.compile(
    r"^空结果声明\s*[:：]\s*该查询区间(?:内)?无(?:任何)?支出记录\s*$")
_AMOUNT_RE = re.compile(
    r"^[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?$")
_SEP_CELL_RE = re.compile(r"^:?-{3,}:?$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_MAX_MINOR = 9_000_000_000_000_000


def _amount_minor(raw: str) -> int:
    cleaned = raw.strip().replace("¥", "").replace("￥", "").strip()
    if not _AMOUNT_RE.match(cleaned):
        raise ValueError("invalid_amount")
    try:
        value = Decimal(cleaned.replace(",", ""))
    except InvalidOperation as exc:
        raise ValueError("invalid_amount") from exc
    if not value.is_finite():
        raise ValueError("invalid_amount")
    minor = value * 100
    if minor != minor.to_integral_value():
        raise ValueError("invalid_amount_precision")
    result = int(minor)
    if abs(result) > _MAX_MINOR:
        raise ValueError("amount_out_of_range")
    return result


def _is_iso_date(value: str) -> bool:
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _split_md_row(line: str) -> list[str]:
    stripped = line.strip()
    if not (stripped.startswith("|") and stripped.endswith("|")):
        raise ParseFailure("incomplete_table_row_missing_pipe")
    return [cell.strip() for cell in stripped[1:-1].split("|")]


def _validate_envelope(raw_bytes: bytes) -> tuple[str, list[str], list[str]]:
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise ParseFailure("type_error:raw_bytes")
    try:
        payload = json.loads(bytes(raw_bytes).decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ParseFailure("invalid_json:utf8_decode") from exc
    except json.JSONDecodeError as exc:
        raise ParseFailure("invalid_json:decode") from exc
    if not isinstance(payload, dict):
        raise ParseFailure("schema_violation:envelope_object")
    if payload.get("format_version") != ENVELOPE_FORMAT_VERSION:
        raise ParseFailure("schema_violation:format_version")

    request = payload.get("request")
    if not isinstance(request, dict):
        raise ParseFailure("schema_violation:request")
    req_start = request.get("range_start")
    req_end = request.get("range_end")
    if not _is_iso_date(req_start) or not _is_iso_date(req_end):
        raise ParseFailure("schema_violation:request_range")
    if req_start >= req_end:
        raise ParseFailure("schema_violation:request_range_order")

    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ParseFailure("schema_violation:text")

    warnings = payload.get("warnings", [])
    if warnings is None:
        warnings = []
    if not isinstance(warnings, list) or not all(
            isinstance(w, str) for w in warnings):
        raise ParseFailure("type_error:warnings")
    return text, list(warnings), [req_start, req_end]


def _extract_contract_blocks(
    lines: list[str],
) -> tuple[list[tuple[int, list[str]]], str, list[str], int, int, bool]:
    range_matches: list[tuple[str, str]] = []
    count_matches: list[int] = []
    total_matches: list[int] = []
    empty_declarations = 0

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("查询区间"):
            m = _RANGE_RE.match(stripped)
            if not m:
                raise ParseFailure("invalid_range_line")
            range_matches.append((m.group(1), m.group(2)))
        elif stripped.startswith("明细笔数"):
            m = _COUNT_RE.match(stripped)
            if not m:
                raise ParseFailure("invalid_count_line")
            count_matches.append(int(m.group(1)))
        elif stripped.startswith("支出合计"):
            m = _TOTAL_RE.match(stripped)
            if not m:
                raise ParseFailure("invalid_total_line")
            try:
                total_matches.append(_amount_minor(m.group(1)))
            except ValueError as exc:
                raise ParseFailure("invalid_total_amount") from exc
        elif stripped.startswith("空结果声明"):
            if not _EMPTY_RE.match(stripped):
                raise ParseFailure("invalid_empty_declaration")
            empty_declarations += 1

    if not range_matches:
        raise ParseFailure("missing_range_line")
    if len(range_matches) > 1:
        raise ParseFailure("ambiguous_multiple_range_lines")
    body_start, body_end = range_matches[0]
    if not _is_iso_date(body_start) or not _is_iso_date(body_end):
        raise ParseFailure("invalid_range_dates")
    if body_start >= body_end:
        raise ParseFailure("invalid_range_order")

    if not count_matches:
        raise ParseFailure("missing_count_line")
    if len(count_matches) > 1:
        raise ParseFailure("ambiguous_multiple_count_lines")
    if not total_matches:
        raise ParseFailure("missing_total_line")
    if len(total_matches) > 1:
        raise ParseFailure("ambiguous_multiple_total_lines")
    if empty_declarations > 1:
        raise ParseFailure("ambiguous_multiple_empty_declarations")

    pipe_blocks: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    for idx, line in enumerate(lines, start=1):
        if line.strip().startswith("|"):
            current.append((idx, line))
        elif current:
            pipe_blocks.append(current)
            current = []
    if current:
        pipe_blocks.append(current)

    if not pipe_blocks:
        raise ParseFailure("missing_detail_table")
    if len(pipe_blocks) > 1:
        raise ParseFailure("ambiguous_multiple_tables")

    block = pipe_blocks[0]
    if len(block) < 2:
        raise ParseFailure("incomplete_table_missing_separator")
    header = _split_md_row(block[0][1])
    if len(header) != len(set(header)):
        raise ParseFailure("ambiguous_duplicate_column")
    if not _REQUIRED_COLUMN_SET.issubset(set(header)):
        raise ParseFailure("schema_violation:table_columns")

    sep_cells = _split_md_row(block[1][1])
    if len(sep_cells) != len(header) or not all(
            _SEP_CELL_RE.match(cell) for cell in sep_cells):
        raise ParseFailure("incomplete_table_bad_separator")

    data_rows: list[tuple[int, list[str]]] = []
    for line_no, line in block[2:]:
        cells = _split_md_row(line)
        if len(cells) != len(header):
            raise ParseFailure(f"table_row_column_mismatch:line_{line_no}")
        data_rows.append((line_no, cells))

    return (
        data_rows,
        f"{body_start},{body_end}",
        header,
        count_matches[0],
        total_matches[0],
        empty_declarations == 1,
    )


def parse(raw_bytes: bytes, *, platform: str, account: str) -> ParseResult:
    text, upstream_warnings, req_range = _validate_envelope(raw_bytes)
    lines = text.splitlines()
    data_rows, body_range_str, header, declared_count, \
        source_total_minor, has_empty_decl = _extract_contract_blocks(lines)
    body_start, body_end = body_range_str.split(",")

    if [body_start, body_end] != req_range:
        raise ParseFailure("range_mismatch")

    range_start_dt = datetime.combine(
        date.fromisoformat(req_range[0]), time(0, 0), tzinfo=TZ)
    range_end_dt = datetime.combine(
        date.fromisoformat(req_range[1]), time(0, 0), tzinfo=TZ)
    observations = [
        _parse_row(
            line_no, cells, header,
            row_index=index,
            platform=platform,
            account=account,
            range_start_dt=range_start_dt,
            range_end_dt=range_end_dt,
        )
        for index, (line_no, cells) in enumerate(data_rows)
    ]

    if declared_count != len(observations):
        raise ParseFailure("count_mismatch")
    amounts = [obs.normalized_fields["paid_amount_minor"]
               for obs in observations]
    if sum(amounts) != source_total_minor:
        raise ParseFailure("total_mismatch")

    if has_empty_decl:
        if observations or declared_count != 0 or source_total_minor != 0:
            raise ParseFailure("empty_declaration_conflict")
        empty_declared = True
    else:
        empty_declared = False

    return ParseResult(
        parser_version=PARSER_VERSION,
        source_type=SOURCE_TYPE,
        declared_range=[body_start, body_end],
        declared_count=declared_count,
        source_total_minor=source_total_minor,
        empty_declared=empty_declared,
        adapter_warnings=list(upstream_warnings),
        observations=observations,
    )


def _parse_row(
    line_no: int,
    row: list[str],
    header: list[str],
    *,
    row_index: int,
    platform: str,
    account: str,
    range_start_dt: datetime,
    range_end_dt: datetime,
) -> ParsedObservation:
    values = dict(zip(header, row))
    raw_location = f"text_line:{line_no}"
    warnings: list[str] = []

    tx_raw = values["tx_id"].strip()
    if tx_raw in ("", "-"):
        tx_id = None
        warnings.append("missing_platform_record_id:tx_id")
    else:
        tx_id = tx_raw

    order_raw = values["merchant_order_no"].strip()
    if order_raw in ("", "-"):
        merchant_order_no = None
        warnings.append("missing_field:merchant_order_no")
    else:
        merchant_order_no = order_raw

    merchant = values["merchant"].strip()
    if merchant in ("", "-"):
        merchant = "unknown"
        warnings.append("missing_field:merchant")

    product = values["product"].strip()
    if product in ("", "-"):
        product = "unknown"
        warnings.append("missing_field:product")

    paid_at_raw = values["paid_at"].strip()
    if paid_at_raw in ("", "-"):
        raise ParseFailure(f"missing_field:paid_at:row_{row_index}")
    try:
        paid_dt = datetime.fromisoformat(paid_at_raw)
    except ValueError as exc:
        raise ParseFailure(f"invalid_paid_at:row_{row_index}") from exc
    if paid_dt.tzinfo is None or paid_dt.utcoffset() is None:
        raise ParseFailure(f"missing_timezone:paid_at:row_{row_index}")
    if paid_dt < range_start_dt or paid_dt >= range_end_dt:
        raise ParseFailure(f"paid_at_out_of_range:row_{row_index}")
    paid_at = paid_at_raw

    amount_raw = values["paid_amount"].strip()
    if amount_raw in ("", "-"):
        raise ParseFailure(f"missing_field:paid_amount_minor:row_{row_index}")
    try:
        paid_minor = _amount_minor(amount_raw)
    except ValueError as exc:
        raise ParseFailure(f"invalid_amount:row_{row_index}") from exc

    kind_raw = values["consumption_kind"].strip()
    if kind_raw in ("", "-"):
        kind = ConsumptionKind.UNDETERMINED.value
        warnings.append("missing_field:consumption_kind")
    elif kind_raw in _VALID_KINDS:
        kind = kind_raw
    else:
        kind = ConsumptionKind.UNDETERMINED.value
        warnings.append("unknown_consumption_kind")

    normalized = {
        "merchant": merchant,
        "product": product,
        "paid_at": paid_at,
        "paid_amount_minor": paid_minor,
        "consumption_kind": kind,
        "merchant_order_no": merchant_order_no,
    }
    confidence = {
        field: (0.0 if value is None or value == "unknown" else 1.0)
        for field, value in normalized.items()
    }
    contract_fields = {col: values[col] for col in CONTRACT_COLUMNS}
    return ParsedObservation(
        record_type="payment",
        platform=platform,
        account=account,
        platform_record_id=tx_id,
        raw_location=raw_location,
        raw_fields={
            "location": raw_location,
            "line_number": line_no,
            "fields": contract_fields,
        },
        normalized_fields=normalized,
        field_confidence=confidence,
        parse_warnings=warnings,
    )
