"""真实淘宝订单原始 JSON 解析器（M7 隔离实现）。

版本常量 taobao-order-1.0，来源类型 order。与 mock 解析器完全独立：
- 输入信封除 range / declared_count / empty_declared / records / warnings 外，
  必须携带经适配器硬门禁核验的 coverage 覆盖元数据；解析器独立复核
  页码连续性、游标链连续性、末页与下一页、筛选区间与本地日窗口一致性、
  每页解析计数守恒和空页确认，任何覆盖缺口一律抛 ParseFailure（确定性失败）；
- display_amount_minor 口径为订单实付款（整数分，列表 payment 列 priceReal）；
- ordered_at 仅有日期时保留 YYYY-MM-DD，记非阻断 date_only_order_time 警告；
- raw_fields 严格白名单重建，不透传收件信息、HTML、链接或 Cookie。
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime

from bookkeeper.domain.models import ParsedObservation, ParseResult
from bookkeeper.domain.timeutil import TZ
from bookkeeper.services.parsers import ParseFailure

PARSER_VERSION = "taobao-order-1.0"
SOURCE_TYPE = "order"
ENVELOPE_SCHEMA = "taobao-order-capture-v1"

AMOUNT_BASIS = "actual_paid"
PRODUCT_SEPARATOR = " | "

# 显式中文 UI 状态 → 核心英文规范状态（reconcile.EXCLUDED_ORDER_STATUSES
# 仅排除 cancelled / unpaid / pay_failed）。精确匹配，不猜测细分退款文案。
ORDER_STATUS_MAP: dict[str, str] = {
    # 已付款履约状态
    "交易成功": "paid",
    "卖家已发货": "paid",
    "等待买家收货": "paid",
    "买家已付款": "paid",
    # 待付款状态
    "等待买家付款": "unpaid",
    "待付款": "unpaid",
    # 交易关闭（仅精确文案；退款后关闭细分未经实测不擅自归类）
    "交易关闭": "cancelled",
    # 明确支付失败
    "支付失败": "pay_failed",
    "付款失败": "pay_failed",
}

NORMALIZED_ORDER_STATUSES = frozenset(
    {"paid", "unpaid", "cancelled", "pay_failed", "unknown"}
)

_ORDER_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ORDER_TIME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}:\d{2}))?$"
)

# raw_fields 白名单说明（实际字段在下方由代码逐键构造，不整字典透传）：
# order_id / merchant / product / ordered_at / date_only_order_time /
# display_amount_minor / amount_basis / is_zero_paid /
# order_status / order_status_raw / page_no / page_index


def local_day_bounds(range_start: str, range_end: str) -> tuple[str, str]:
    """将请求区间换算为 Asia/Shanghai 本地日 [start_day, end_day)（左闭右开）。

    列表下单时间仅精确到日；为避免边界日秒级归属不可证明，边界必须是
    本地日期字符串（YYYY-MM-DD）或 Asia/Shanghai 本地午夜时刻，且 start < end。
    不依赖运行机器系统本地时区。
    """
    if not isinstance(range_start, str) or not isinstance(range_end, str):
        raise ValueError("range bounds must be strings")
    days: list[date] = []
    for value in (range_start, range_end):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("range bound is not ISO date/datetime") from exc
        if dt.tzinfo is not None:
            dt = dt.astimezone(TZ)
        else:
            dt = dt.replace(tzinfo=TZ)
        if (dt.hour, dt.minute, dt.second, dt.microsecond) != (0, 0, 0, 0):
            raise ValueError("range bound must be midnight for day-only orders")
        days.append(dt.date())
    if not days[0] < days[1]:
        raise ValueError("range_start must be before range_end")
    return days[0].isoformat(), days[1].isoformat()


def map_order_status(raw_status: str | None) -> tuple[str, str | None]:
    """中文状态精确映射，返回 (规范英文状态, 警告码或 None)。绝不猜测。"""
    if not raw_status or not raw_status.strip():
        return "unknown", "unknown_order_status"
    key = raw_status.strip()
    if key in ORDER_STATUS_MAP:
        return ORDER_STATUS_MAP[key], None
    return "unknown", "unknown_order_status"


def _reject_constant(value: str):
    raise ValueError(f"non_standard_json_constant:{value}")


def _require_int(value, code: str) -> int:
    if type(value) is not int:
        raise ParseFailure(code)
    return value


def _require_str(value, code: str) -> str:
    if not isinstance(value, str):
        raise ParseFailure(code)
    return value


def _optional_str(rec: dict, field: str, warnings: list[str]) -> str | None:
    value = rec.get(field)
    if value is None:
        warnings.append(f"missing_field:{field}")
        return None
    if isinstance(value, str) and not value.strip():
        warnings.append(f"missing_field:{field}")
        return None
    if not isinstance(value, str):
        raise ParseFailure(f"type_error:{field}")
    return value


def _validate_coverage(payload: dict, declared_range: list[str],
                       records: list) -> dict:
    coverage = payload.get("coverage")
    if not isinstance(coverage, dict):
        raise ParseFailure("schema_violation:coverage")
    if coverage.get("requested_range") != declared_range:
        raise ParseFailure("coverage_range_mismatch")
    if not isinstance(coverage.get("filter_range"), list) or len(
            coverage["filter_range"]) != 2 or not all(
                isinstance(x, str) for x in coverage["filter_range"]):
        raise ParseFailure("schema_violation:coverage.filter_range")

    for flag in ("filter_applied", "loading_complete", "reached_last_page"):
        if coverage.get(flag) is not True:
            raise ParseFailure(f"coverage_incomplete:{flag}")
    if coverage.get("has_next_page") is not False:
        raise ParseFailure("coverage_incomplete:has_next_page")

    for key in ("unexplained_warnings", "errors"):
        if not isinstance(coverage.get(key), list) or coverage[key]:
            raise ParseFailure(f"coverage_incomplete:{key}")

    pages = coverage.get("pages")
    if not isinstance(pages, list) or not pages:
        raise ParseFailure("schema_violation:coverage.pages")

    seen_cursors: set[str] = set()
    prev: dict | None = None
    total_kept = 0
    for i, page in enumerate(pages):
        if not isinstance(page, dict):
            raise ParseFailure(f"schema_violation:coverage.pages[{i}]")
        if _require_int(page.get("page_no"), "type_error:page_no") != i + 1:
            raise ParseFailure("page_number_not_contiguous")
        if page.get("status") != "ok":
            raise ParseFailure("page_parse_status_not_ok")
        cursor = _require_str(page.get("page_cursor"),
                              "type_error:page_cursor")
        if not cursor or cursor in seen_cursors:
            raise ParseFailure("page_cursor_invalid_or_duplicate")
        seen_cursors.add(cursor)
        next_cursor = page.get("next_cursor")
        if prev is not None and prev.get("next_cursor") != cursor:
            raise ParseFailure("page_cursor_chain_broken")
        if i < len(pages) - 1:
            if not isinstance(next_cursor, str) or not next_cursor or (
                    next_cursor == cursor):
                raise ParseFailure("page_cursor_chain_broken")
        elif next_cursor is not None:
            raise ParseFailure("last_page_next_cursor_not_null")
        prev = page

        card_count = _require_int(page.get("card_count"), "type_error:card_count")
        parsed_count = _require_int(page.get("parsed_count"),
                                    "type_error:parsed_count")
        kept_count = _require_int(page.get("kept_count"), "type_error:kept_count")
        filtered_count = _require_int(
            page.get("filtered_count"), "type_error:filtered_count")
        if min(card_count, parsed_count, kept_count, filtered_count) < 0:
            raise ParseFailure("negative_page_count")
        if parsed_count != card_count or kept_count + filtered_count != parsed_count:
            raise ParseFailure("page_count_conservation_failed")
        total_kept += kept_count

    if total_kept != len(records):
        raise ParseFailure("coverage_kept_count_mismatch")
    if "filtered_out_count" in coverage and (
            _require_int(coverage["filtered_out_count"],
                         "type_error:filtered_out_count")
            != sum(p["filtered_count"] for p in pages)):
        raise ParseFailure("coverage_filtered_count_mismatch")

    # 记录归属页码必须与 coverage.pages 块顺序一致，禁止把部分页记录
    # 伪装成多页完整采集或张冠李戴。
    pos = 0
    for page in pages:
        for _ in range(page["kept_count"]):
            rec = records[pos]
            if not isinstance(rec, dict) or rec.get("page_no") != page["page_no"]:
                raise ParseFailure("record_page_no_mismatch")
            pos += 1

    if type(coverage.get("empty_confirmed")) is not bool:
        raise ParseFailure("type_error:empty_confirmed")
    return coverage


def parse(raw_bytes: bytes, *, platform: str, account: str) -> ParseResult:
    if not isinstance(raw_bytes, bytes):
        raise ParseFailure("type_error:raw_bytes")
    try:
        payload = json.loads(
            raw_bytes.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ParseFailure(f"invalid_json:{type(exc).__name__}") from exc

    if not isinstance(payload, dict):
        raise ParseFailure("schema_violation:envelope")
    if payload.get("schema") != ENVELOPE_SCHEMA:
        raise ParseFailure("schema_violation:schema_tag")
    if "parser_version" in payload and payload["parser_version"] != PARSER_VERSION:
        raise ParseFailure("parser_version_mismatch")

    declared_range = payload.get("range")
    if (not isinstance(declared_range, list) or len(declared_range) != 2
            or not all(isinstance(x, str) and x for x in declared_range)):
        raise ParseFailure("schema_violation:range")
    try:
        start_day, end_day = local_day_bounds(declared_range[0], declared_range[1])
    except ValueError as exc:
        raise ParseFailure("invalid_range_bounds") from exc

    records = payload.get("records")
    if not isinstance(records, list):
        raise ParseFailure("schema_violation:records")

    coverage = _validate_coverage(payload, declared_range, records)
    if coverage["filter_range"] != [start_day, end_day]:
        raise ParseFailure("coverage_filter_range_mismatch")

    declared_count = payload.get("declared_count")
    if type(declared_count) is not int or declared_count < 0:
        raise ParseFailure("type_error:declared_count")
    if declared_count != len(records):
        raise ParseFailure("count_mismatch:declared_count")

    empty_declared = payload.get("empty_declared")
    if type(empty_declared) is not bool:
        raise ParseFailure("type_error:empty_declared")
    if not records:
        if not empty_declared or coverage["empty_confirmed"] is not True:
            raise ParseFailure("empty_without_declaration")
    else:
        if empty_declared or coverage["empty_confirmed"] is not False:
            raise ParseFailure("nonempty_but_empty_declared")

    raw_warnings = payload.get("warnings", [])
    if not isinstance(raw_warnings, list) or not all(
            isinstance(w, str) for w in raw_warnings):
        raise ParseFailure("type_error:warnings")
    adapter_warnings = list(raw_warnings)

    observations: list[ParsedObservation] = []
    for index, rec in enumerate(records):
        if not isinstance(rec, dict):
            raise ParseFailure(f"schema_violation:records[{index}]")
        warnings: list[str] = []
        confidence: dict[str, float] = {}

        order_id = rec.get("order_id")
        if order_id is None or (isinstance(order_id, str) and not order_id.strip()):
            platform_record_id = None
            warnings.append("missing_platform_record_id:order_id")
        elif isinstance(order_id, str):
            platform_record_id = order_id
        else:
            # 严禁把 JSON 数字订单号隐式转字符串，防精度丢失被掩盖
            raise ParseFailure("type_error:order_id")

        merchant = _optional_str(rec, "merchant", warnings)
        product = _optional_str(rec, "product", warnings)

        ordered_at = rec.get("ordered_at")
        if ordered_at is None:
            warnings.append("missing_field:ordered_at")
            date_only = False
        elif isinstance(ordered_at, str):
            m = _ORDER_TIME_RE.match(ordered_at)
            if not m:
                raise ParseFailure("type_error:ordered_at")
            try:
                date.fromisoformat(m.group(1))
            except ValueError as exc:
                raise ParseFailure("type_error:ordered_at") from exc
            flag = rec.get("date_only_order_time", m.group(2) is None)
            if type(flag) is not bool:
                raise ParseFailure("type_error:date_only_order_time")
            date_only = m.group(2) is None
            if flag != date_only:
                raise ParseFailure("inconsistent_date_only_flag")
            if date_only:
                warnings.append("date_only_order_time")
        else:
            raise ParseFailure("type_error:ordered_at")

        display = rec.get("display_amount_minor")
        if display is None:
            warnings.append("missing_field:display_amount_minor")
        else:
            if type(display) is not int:
                raise ParseFailure("type_error:display_amount_minor")
            if display < 0:
                raise ParseFailure("value_error:display_amount_minor")

        amount_basis = rec.get("amount_basis", AMOUNT_BASIS)
        if amount_basis != AMOUNT_BASIS:
            raise ParseFailure("unsupported_amount_basis")

        raw_status = rec.get("order_status_raw")
        if raw_status is not None and not isinstance(raw_status, str):
            raise ParseFailure("type_error:order_status_raw")
        if raw_status is None and isinstance(rec.get("order_status"), str) and (
                rec["order_status"] in NORMALIZED_ORDER_STATUSES):
            status_norm = rec["order_status"]
            status_warning = None if status_norm != "unknown" else "unknown_order_status"
        else:
            status_norm, status_warning = map_order_status(raw_status)
        if status_warning:
            warnings.append(status_warning)

        page_no = rec.get("page_no")
        page_index = rec.get("page_index")
        if page_no is not None and type(page_no) is not int:
            raise ParseFailure("type_error:page_no")
        if page_index is not None and (
                type(page_index) is not int or page_index < 0):
            raise ParseFailure("type_error:page_index")
        raw_location = (
            f"page:{page_no}:record:{page_index}"
            if page_no is not None and page_index is not None
            else f"records[{index}]"
        )

        normalized = {
            "merchant": merchant if merchant is not None else "unknown",
            "product": product if product is not None else "unknown",
            "ordered_at": ordered_at,
            "display_amount_minor": display,
            "order_status": status_norm,
        }
        for field, value in normalized.items():
            confidence[field] = 0.0 if value in (None, "unknown") else 1.0

        # 严格白名单重建：不透传链接、详情正文、HTML、Cookie、收件人等信息
        raw_fields = {
            "order_id": platform_record_id,
            "merchant": merchant,
            "product": product,
            "ordered_at": ordered_at,
            "date_only_order_time": date_only,
            "display_amount_minor": display,
            "amount_basis": AMOUNT_BASIS,
            "is_zero_paid": display == 0 if display is not None else False,
            "order_status": status_norm,
            "order_status_raw": raw_status,
        }
        if page_no is not None:
            raw_fields["page_no"] = page_no
        if page_index is not None:
            raw_fields["page_index"] = page_index

        observations.append(ParsedObservation(
            record_type="order",
            platform=platform,
            account=account,
            platform_record_id=platform_record_id,
            raw_location=raw_location,
            raw_fields=raw_fields,
            normalized_fields=normalized,
            field_confidence=confidence,
            parse_warnings=warnings,
        ))

    return ParseResult(
        parser_version=PARSER_VERSION,
        source_type=SOURCE_TYPE,
        declared_range=list(declared_range),
        declared_count=declared_count,
        source_total_minor=None,
        empty_declared=empty_declared,
        adapter_warnings=adapter_warnings,
        observations=observations,
    )
