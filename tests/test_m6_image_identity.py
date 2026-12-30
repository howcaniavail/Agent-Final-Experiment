"""M6A 图片身份：固定像素、EXIF、阈值与受控解码失败。"""
from __future__ import annotations

import hashlib
import io
import struct
import zlib
from pathlib import Path

import pytest
from PIL import Image, ImageOps

from bookkeeper.services import image_identity as identity_module
from bookkeeper.services.image_identity import (
    DHASH_ALGORITHM_VERSION,
    DEFAULT_PAIR_THRESHOLD,
    MAX_FILE_BYTES,
    MAX_PIXELS,
    MAX_SIDE,
    ImageDecodeError,
    compute_dhash,
    decode_image,
    dhash_distance,
    is_near_duplicate,
)

FIXTURES = Path(__file__).resolve().parents[1] / "samples" / "vision" / "fixtures"


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _png_header(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    # Image.open 需要至少一个 IDAT 才识别 PNG；尺寸预检在像素 load 前失败。
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(b"\x00")) + chunk(b"IEND", b""))


def test_fixed_png_has_stable_cross_platform_identity():
    raw = _fixture("fixed.png")
    identity = decode_image(raw)
    assert identity.content_hash == hashlib.sha256(raw).hexdigest()
    assert identity.algorithm_version == DHASH_ALGORITHM_VERSION == "dhash64-1.0"
    assert identity.decode_status == "ready"
    assert (identity.width, identity.height) == (18, 12)
    # 固定 PNG 像素基线：变更算法时必须显式升版本并更新独立审查。
    assert identity.dhash == 3617290116947653170
    assert identity.dhash == compute_dhash(raw)


@pytest.mark.parametrize("name", ["fixed.jpg", "rgba.png", "palette.png"])
def test_jpeg_rgba_and_palette_decode(name):
    result = decode_image(_fixture(name))
    assert result.decode_status == "ready"
    assert result.dhash is not None


def test_exif_transpose_precedes_dhash():
    oriented = decode_image(_fixture("exif-6.jpg"))
    with Image.open(io.BytesIO(_fixture("exif-6.jpg"))) as source:
        transposed = ImageOps.exif_transpose(source).convert("RGB")
        buffer = io.BytesIO()
        transposed.save(buffer, format="PNG")
    normalized = decode_image(buffer.getvalue())
    assert oriented.dhash == normalized.dhash


def test_brightness_near_image_has_different_sha_and_distance_at_most_eight():
    original = decode_image(_fixture("fixed.png"))
    brightness = decode_image(_fixture("brightness.png"))
    assert original.content_hash != brightness.content_hash
    assert dhash_distance(original.dhash, brightness.dhash) <= 8


def test_dhash_threshold_boundary_and_unsigned_64_bit_values():
    assert DEFAULT_PAIR_THRESHOLD == 8
    assert dhash_distance(0, 0xFF) == 8
    assert is_near_duplicate(0, 0xFF)
    assert not is_near_duplicate(0, 0x1FF)
    assert dhash_distance(0, 2**64 - 1) == 64
    with pytest.raises(ValueError):
        dhash_distance(-1, 0)
    with pytest.raises(ValueError):
        is_near_duplicate(0, 0, threshold=65)


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b"", "empty_file"),
        (b"not-an-image", "unsupported_format"),
        (b"\x89PNG\r\n\x1a\nbroken", "decode_failed"),
        (b"\xff\xd8\xffbroken", "decode_failed"),
        (_fixture("fixed.png")[:-20], "decode_failed"),
    ],
)
def test_corrupt_fake_signature_and_truncated_inputs_fail(raw, code):
    with pytest.raises(ImageDecodeError, match=code):
        decode_image(raw)


def test_file_size_pixel_and_side_limits_fail_before_pixel_allocation(monkeypatch):
    assert MAX_FILE_BYTES == 30 * 1024 * 1024
    assert MAX_PIXELS == 40_000_000
    assert MAX_SIDE == 12_000
    monkeypatch.setattr(identity_module, "MAX_FILE_BYTES", 16)
    with pytest.raises(ImageDecodeError, match="file_too_large"):
        decode_image(_fixture("fixed.png"))
    monkeypatch.setattr(identity_module, "MAX_FILE_BYTES", MAX_FILE_BYTES)
    with pytest.raises(ImageDecodeError, match="too_many_pixels"):
        decode_image(_png_header(7_000, 7_000))
    with pytest.raises(ImageDecodeError, match="side_too_large"):
        decode_image(_png_header(12_001, 1))


def test_pillow_decompression_bomb_is_controlled_decode_failure(monkeypatch):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1)
    with pytest.raises(ImageDecodeError, match="decompression_bomb"):
        decode_image(_fixture("fixed.png"))
