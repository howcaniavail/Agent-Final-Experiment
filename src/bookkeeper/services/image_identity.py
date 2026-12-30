"""M6A 受控图片解码与自实现 64 位 dHash。

只接受本地 PNG/JPEG 字节。解码失败是图片身份未知，绝不是业务上的
“已确认不重复”。本模块不写业务表、不访问网络，也不使用 OCR／NumPy。
"""
from __future__ import annotations

import hashlib
import io
import warnings

from PIL import Image, ImageFile, ImageOps, UnidentifiedImageError

from bookkeeper.domain.models import ImageIdentity

MAX_FILE_BYTES = 30 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_SIDE = 12_000
DHASH_ALGORITHM_VERSION = "dhash64-1.0"
PAIR_THRESHOLD_VERSION = "candidate-threshold-1.0"
DEFAULT_PAIR_THRESHOLD = 8


class ImageDecodeError(ValueError):
    """损坏、伪签名、截断、超限或格式不受支持的受控失败。"""


def _fail(code: str) -> None:
    raise ImageDecodeError(code)


def _validate_signature(raw_bytes: bytes) -> None:
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return
    _fail("unsupported_format")


def _check_dimensions(width: int, height: int) -> None:
    if width <= 0 or height <= 0:
        _fail("invalid_dimensions")
    if width > MAX_SIDE or height > MAX_SIDE:
        _fail("side_too_large")
    if width * height > MAX_PIXELS:
        _fail("too_many_pixels")


def _checked_image(raw_bytes: bytes) -> Image.Image:
    if not raw_bytes:
        _fail("empty_file")
    if len(raw_bytes) > MAX_FILE_BYTES:
        _fail("file_too_large")
    _validate_signature(raw_bytes)
    old_truncated = ImageFile.LOAD_TRUNCATED_IMAGES
    try:
        ImageFile.LOAD_TRUNCATED_IMAGES = False
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw_bytes)) as probe:
                if probe.format not in {"PNG", "JPEG"}:
                    _fail("unsupported_format")
                width, height = probe.size
                _check_dimensions(width, height)
                # verify 检查文件结构；随后重新打开并 load 检查实际像素流。
                probe.verify()
            with Image.open(io.BytesIO(raw_bytes)) as decoded:
                if decoded.format not in {"PNG", "JPEG"}:
                    _fail("unsupported_format")
                decoded.load()
                return decoded.copy()
    except ImageDecodeError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        # Pillow 的默认预警阈值可能低于本项目 40,000,000 像素硬上限。
        # 先按自有上限归类；未超自有上限时仍是受控 bomb 解码失败。
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            try:
                with Image.open(io.BytesIO(raw_bytes)) as probe:
                    _check_dimensions(*probe.size)
            except ImageDecodeError:
                raise
            except Exception:
                pass
        raise ImageDecodeError("decompression_bomb") from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise ImageDecodeError("decode_failed") from exc
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = old_truncated


def _dhash(image: Image.Image) -> int:
    # EXIF 方向先归一，再 RGB/灰度与固定 9×8 采样；逐行左>右置位。
    normalized = ImageOps.exif_transpose(image).convert("RGB").convert("L")
    sampled = normalized.resize((9, 8), Image.Resampling.LANCZOS)
    pixels = list(sampled.getdata())
    value = 0
    for row in range(8):
        for col in range(8):
            bit_index = row * 8 + col
            if pixels[row * 9 + col] > pixels[row * 9 + col + 1]:
                value |= 1 << (63 - bit_index)
    return value


def decode_image(raw_bytes: bytes) -> ImageIdentity:
    """完整校验并计算内容 SHA-256 与 dHash；失败抛受控异常。"""
    content_hash = hashlib.sha256(raw_bytes).hexdigest()
    try:
        image = _checked_image(raw_bytes)
        return ImageIdentity(
            content_hash=content_hash,
            dhash=_dhash(image),
            algorithm_version=DHASH_ALGORITHM_VERSION,
            decode_status="ready",
            width=image.width,
            height=image.height,
        )
    except ImageDecodeError:
        # 对 ingest 的持久化失败记录，由调用方用同一 content_hash 建 failed DTO；
        # 纯解码 API 保持异常语义，避免调用者误把 failed 当成功结果。
        raise


def failed_identity(raw_bytes: bytes, error: str) -> ImageIdentity:
    return ImageIdentity(
        content_hash=hashlib.sha256(raw_bytes).hexdigest(),
        algorithm_version=DHASH_ALGORITHM_VERSION,
        decode_status="failed",
        error=error,
    )


def compute_dhash(raw_bytes: bytes) -> int:
    """便捷 API：返回 64 位整数；无效图片不会被解释为零哈希。"""
    identity = decode_image(raw_bytes)
    assert identity.dhash is not None
    return identity.dhash


def dhash_distance(left: int, right: int) -> int:
    if not (0 <= left < 2**64 and 0 <= right < 2**64):
        raise ValueError("dHash 必须为 64 位无符号整数")
    return (left ^ right).bit_count()


def is_near_duplicate(left: int, right: int, *, threshold: int = DEFAULT_PAIR_THRESHOLD) -> bool:
    """仅回答是否应生成技术候选，不回答经济事项是否重复。"""
    if not 0 <= threshold <= 64:
        raise ValueError("dHash 阈值必须位于 0..64")
    return dhash_distance(left, right) <= threshold
