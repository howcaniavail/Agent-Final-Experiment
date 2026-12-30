"""模拟淘宝订单原始 JSON 解析器（M3）。

版本常量 mock-taobao-order-1.0。输入为模拟适配器保存的原始响应字节：
{range, declared_count, empty_declared, records, warnings}。
link_key 只进 raw_fields，不进入任何规范字段（M3-B 关联器不读取）。
"""
from __future__ import annotations

import json

from bookkeeper.domain.models import ParsedObservation, ParseResult
from bookkeeper.services.parsers import ParseFailure

PARSER_VERSION = "mock-taobao-order-1.0"
SOURCE_TYPE = "order"


def _optional_str(rec: dict, field: str, warnings: list[str]) -> str | None:
    value = rec.get(field)
    if value is None:
        warnings.append(f"missing_field:{field}")
        return None
    if not isinstance(value, str):
        raise ParseFailure(f"type_error:{field}")
    return value


def parse(raw_bytes: bytes, *, platform: str, account: str) -> ParseResult:
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParseFailure(f"invalid_json:{type(exc).__name__}") from exc
    if not isinstance(payload, dict) or not isinstance(
            payload.get("records"), list):
        raise ParseFailure("schema_violation:records")

    observations: list[ParsedObservation] = []
    for index, rec in enumerate(payload["records"]):
        if not isinstance(rec, dict):
            raise ParseFailure(f"schema_violation:records[{index}]")
        warnings: list[str] = []
        confidence: dict[str, float] = {}

        order_id = rec.get("order_id")
        if order_id is None:
            warnings.append("missing_platform_record_id:order_id")
        elif not isinstance(order_id, str):
            raise ParseFailure("type_error:order_id")

        merchant = _optional_str(rec, "merchant", warnings)
        product = _optional_str(rec, "product", warnings)
        ordered_at = _optional_str(rec, "ordered_at", warnings)
        order_status = _optional_str(rec, "order_status", warnings)

        display = rec.get("display_amount_minor")
        if display is None:
            warnings.append("missing_field:display_amount_minor")
        elif not isinstance(display, int) or isinstance(display, bool):
            raise ParseFailure("type_error:display_amount_minor")

        normalized = {
            "merchant": merchant if merchant is not None else "unknown",
            "product": product if product is not None else "unknown",
            "ordered_at": ordered_at,
            "display_amount_minor": display,
            "order_status":
                order_status if order_status is not None else "unknown",
        }
        for field, value in normalized.items():
            confidence[field] = 0.0 if value in (None, "unknown") else 1.0

        observations.append(ParsedObservation(
            record_type="order",
            platform=platform,
            account=account,
            platform_record_id=order_id,
            raw_location=f"records[{index}]",
            raw_fields={"record": rec, "location": f"records[{index}]"},
            normalized_fields=normalized,
            field_confidence=confidence,
            parse_warnings=warnings,
        ))

    return ParseResult(
        parser_version=PARSER_VERSION,
        source_type=SOURCE_TYPE,
        declared_range=payload.get("range"),
        declared_count=payload.get("declared_count"),
        source_total_minor=None,
        empty_declared=bool(payload.get("empty_declared", False)),
        adapter_warnings=list(payload.get("warnings") or []),
        observations=observations,
    )
