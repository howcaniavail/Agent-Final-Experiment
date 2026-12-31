"""视觉提取器共享的确定性图片变换；返回实际处理的 PNG 字节。"""
from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass

from PIL import Image, ImageEnhance, ImageOps

from bookkeeper.domain.models import VisualEffectiveRegion, VisualPreprocess, VisualTransform
from bookkeeper.services.image_identity import ImageDecodeError, decode_image
from bookkeeper.services.parsers import ParseFailure


@dataclass(frozen=True)
class ProcessedPaymentImage:
    png_bytes: bytes
    processed_input_hash: str
    effective_region: VisualEffectiveRegion
    transform: VisualTransform


def process_payment_image(raw_bytes: bytes, manifest: dict) -> ProcessedPaymentImage:
    """执行裁剪、旋转和预处理；哈希对应返回的实际 PNG 内容。"""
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
    png_bytes = output.getvalue()
    return ProcessedPaymentImage(
        png_bytes=png_bytes,
        processed_input_hash=hashlib.sha256(png_bytes).hexdigest(),
        effective_region=region,
        transform=transform,
    )
