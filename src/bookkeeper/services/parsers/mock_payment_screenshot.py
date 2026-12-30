"""M6A 固定合成支付截图解析器。

这不是 OCR：只读取已保存图片及调用者显式提供的局部合成输入。图中文字、
链接或指令从不 import/eval/执行，不触发 planner、网络或 shell。
"""
from __future__ import annotations

import hashlib
import io

from PIL import Image, ImageEnhance, ImageOps

from bookkeeper.domain.models import (
    VisualCandidate, VisualEffectiveRegion, VisualPreprocess, VisualTransform,
)
from bookkeeper.services.image_identity import ImageDecodeError, decode_image
from bookkeeper.services.parsers import ParseFailure

PARSER_VERSION = "mock-payment-screenshot-1.0"
EXTRACTOR_VERSION = PARSER_VERSION
_FIELDS = (
    "merchant", "product", "paid_at", "paid_amount_minor",
    "platform_record_id", "consumption_kind",
)


def _process_image(raw_bytes: bytes, manifest: dict) -> tuple[
        str, VisualEffectiveRegion, VisualTransform]:
    """对原图像素实际执行冻结变换，并返回确定性 PNG 的内容哈希。"""
    try:
        decode_image(raw_bytes)
        with Image.open(io.BytesIO(raw_bytes)) as source:
            source.load()
            image = ImageOps.exif_transpose(source).convert("RGB")
            crop = manifest.get("crop")
            if crop is not None:
                if isinstance(crop, dict) and set(crop) == {"box"}:
                    crop = crop["box"]
                if (not isinstance(crop, (list, tuple)) or len(crop) != 4
                        or any(not isinstance(v, int) or isinstance(v, bool)
                               for v in crop)):
                    raise ParseFailure("schema_violation:crop")
                left, top, right, bottom = crop
                if not (0 <= left < right <= image.width
                        and 0 <= top < bottom <= image.height):
                    raise ParseFailure("schema_violation:crop_bounds")
                crop_box = list(crop)
                image = image.crop(tuple(crop_box))
            else:
                crop_box = None
            rotation = manifest.get("rotation", 0)
            if isinstance(rotation, bool) or rotation not in {0, 90, 180, 270}:
                raise ParseFailure("schema_violation:rotation")
            image = image.rotate(-rotation, expand=True)
            preprocess = manifest.get("preprocess") or {}
            if not isinstance(preprocess, dict) or set(preprocess) - {
                    "grayscale", "contrast", "brightness"}:
                raise ParseFailure("schema_violation:preprocess")
            normalized = VisualPreprocess.model_validate(preprocess)
            if normalized.grayscale:
                image = ImageOps.grayscale(image)
            image = ImageEnhance.Contrast(image).enhance(normalized.contrast)
            image = ImageEnhance.Brightness(image).enhance(normalized.brightness)
            image = image.convert("RGB")
            output = io.BytesIO()
            image.save(output, format="PNG")
    except ImageDecodeError as exc:
        raise ParseFailure(f"image_decode_failed:{exc}") from exc
    region = VisualEffectiveRegion(
        crop_box=crop_box, width=image.width, height=image.height)
    transform = VisualTransform(
        crop_box=crop_box, rotation=rotation, preprocess=normalized)
    return hashlib.sha256(output.getvalue()).hexdigest(), region, transform


def parse(raw_bytes: bytes, *, manifest: dict) -> VisualCandidate:
    processed_hash, region, transform = _process_image(raw_bytes, manifest)
    local = manifest.get("local_candidate") or {}
    if not isinstance(local, dict):
        raise ParseFailure("schema_violation:local_candidate")
    allowed = {"fields", "field_confidence", "locations", "injection_text"}
    if set(local) - allowed:
        raise ParseFailure("schema_violation:local_candidate_keys")
    supplied = local.get("fields") or {}
    if not isinstance(supplied, dict) or set(supplied) - set(_FIELDS):
        raise ParseFailure("schema_violation:fields")
    fields = {
        "merchant": supplied.get("merchant") or "unknown",
        "product": supplied.get("product") or "unknown",
        "paid_at": supplied.get("paid_at"),
        "paid_amount_minor": supplied.get("paid_amount_minor"),
        "platform_record_id": supplied.get("platform_record_id"),
        "consumption_kind": supplied.get("consumption_kind") or "undetermined",
    }
    amount = fields["paid_amount_minor"]
    if amount is not None and (
            not isinstance(amount, int) or isinstance(amount, bool) or amount < 0):
        raise ParseFailure("type_error:paid_amount_minor")
    for key in ("merchant", "product", "consumption_kind"):
        if not isinstance(fields[key], str):
            raise ParseFailure(f"type_error:{key}")
    for key in ("paid_at", "platform_record_id"):
        if fields[key] is not None and not isinstance(fields[key], str):
            raise ParseFailure(f"type_error:{key}")

    supplied_confidence = local.get("field_confidence") or {}
    if not isinstance(supplied_confidence, dict):
        raise ParseFailure("schema_violation:field_confidence")
    confidence: dict[str, float] = {}
    missing: list[str] = []
    warnings: list[str] = []
    for key in _FIELDS:
        value = fields[key]
        is_missing = value is None or value in {"unknown", "undetermined"}
        if is_missing:
            missing.append(key)
            warnings.append(f"missing_field:{key}")
        default = 0.0 if is_missing else 0.96
        score = supplied_confidence.get(key, default)
        if isinstance(score, bool) or not isinstance(score, (int, float)) \
                or not 0 <= score <= 1:
            raise ParseFailure(f"type_error:field_confidence.{key}")
        confidence[key] = float(score)
    if local.get("injection_text"):
        # 只留受控警告，不复制注入正文，更不解释或执行它。
        warnings.append("embedded_instruction_ignored")
    locations = local.get("locations") or {}
    if not isinstance(locations, dict) or any(
            not isinstance(k, str) or not isinstance(v, str)
            for k, v in locations.items()):
        raise ParseFailure("schema_violation:locations")
    return VisualCandidate(
        extractor_version=EXTRACTOR_VERSION,
        recognition_scope=manifest["recognition_scope"],
        fields=fields,
        field_confidence=confidence,
        warnings=warnings,
        locations={key: locations.get(key, "full") for key in _FIELDS},
        missing_fields=missing,
        processed_input_hash=processed_hash,
        effective_region=region,
        transform=transform,
    )
