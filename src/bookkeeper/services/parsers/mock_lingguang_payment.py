"""模拟灵光支付原始 JSON 解析器（M3）。

版本常量 mock-lingguang-payment-1.0。输入为模拟适配器保存的原始回答
字节：{range, declared_count, source_total_minor, empty_declared,
records, warnings}。
merchant_order_no：支付侧记录的消费平台商户订单号（M3-B 精确关联
依据）；link_key 只进 raw_fields，不进入任何规范字段。
consumption_kind 缺失时显式 undetermined，不按常识补造普通消费。
"""
from __future__ import annotations

import json

from bookkeeper.domain.enums import ConsumptionKind
from bookkeeper.domain.models import ParsedObservation, ParseResult
from bookkeeper.services.parsers import ParseFailure

PARSER_VERSION = "mock-lingguang-payment-1.0"
SOURCE_TYPE = "payment"

_VALID_KINDS = {k.value for k in ConsumptionKind}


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

        tx_id = rec.get("tx_id")
        if tx_id is None:
            warnings.append("missing_platform_record_id:tx_id")
        elif not isinstance(tx_id, str):
            raise ParseFailure("type_error:tx_id")

        merchant = rec.get("merchant")
        if not isinstance(merchant, str) or not merchant:
            merchant = "unknown"
            warnings.append("missing_field:merchant")
        product = rec.get("product")
        if not isinstance(product, str) or not product:
            product = "unknown"
            warnings.append("missing_field:product")

        paid_at = rec.get("paid_at")
        if paid_at is None:
            warnings.append("missing_field:paid_at")
        elif not isinstance(paid_at, str):
            raise ParseFailure("type_error:paid_at")

        paid = rec.get("paid_amount_minor")
        if paid is None:
            warnings.append("missing_field:paid_amount_minor")
        elif not isinstance(paid, int) or isinstance(paid, bool):
            raise ParseFailure("type_error:paid_amount_minor")

        kind = rec.get("consumption_kind")
        if kind is None:
            kind = ConsumptionKind.UNDETERMINED.value
            warnings.append("missing_field:consumption_kind")
        elif kind not in _VALID_KINDS:
            kind = ConsumptionKind.UNDETERMINED.value
            warnings.append("unknown_consumption_kind")

        merchant_order_no = rec.get("merchant_order_no")
        if merchant_order_no is not None and not isinstance(
                merchant_order_no, str):
            raise ParseFailure("type_error:merchant_order_no")

        normalized = {
            "merchant": merchant,
            "product": product,
            "paid_at": paid_at,
            "paid_amount_minor": paid,
            "consumption_kind": kind,
            "merchant_order_no": merchant_order_no,
        }
        for field, value in normalized.items():
            confidence[field] = 0.0 if value in (None, "unknown") else 1.0

        observations.append(ParsedObservation(
            record_type="payment",
            platform=platform,
            account=account,
            platform_record_id=tx_id,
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
        source_total_minor=payload.get("source_total_minor"),
        empty_declared=bool(payload.get("empty_declared", False)),
        adapter_warnings=list(payload.get("warnings") or []),
        observations=observations,
    )
