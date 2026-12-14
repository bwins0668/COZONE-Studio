"""Unit and benchmark tests for P5 XOR cover unmasking (cozone.core.vhub_p5_mask)."""
from __future__ import annotations

import hashlib
from pathlib import Path
import time

import pytest

from cozone.core import vhub_p5_mask
from cozone.core.vhub_p5_mask import (
    MASK_BYTE_LEN,
    MASK_SHA256_PREFIX,
    get_p5_cover_mask,
    is_valid_image_bytes,
    unmask_p5_cover_bytes,
)


def _xor_prefix(data: bytes, mask: bytes) -> bytes:
    """Reference helper that XORs the leading min(len(data), len(mask)) bytes."""
    n = min(len(data), len(mask))
    if n == 0:
        return bytes(data)
    head = (int.from_bytes(data[:n], "little") ^ int.from_bytes(mask[:n], "little")).to_bytes(n, "little")
    return head + data[n:]


def _make_sample_jpeg(size: int = 2048) -> bytes:
    header = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    body_len = max(0, size - len(header) - 2)
    pattern = bytes((i * 37 + 13) & 0xFF for i in range(256))
    body = (pattern * (body_len // 256 + 1))[:body_len]
    return header + body + b"\xff\xd9"


def _make_sample_png(size: int = 1024) -> bytes:
    header = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    body_len = max(0, size - len(header))
    return header + bytes((i * 19 + 7) & 0xFF for i in range(body_len))


def _make_sample_webp(size: int = 1024) -> bytes:
    payload_len = max(4, size - 12)
    riff_size = (4 + payload_len).to_bytes(4, "little")
    header = b"RIFF" + riff_size + b"WEBP"
    return header + b"VP8 " + bytes((i * 29 + 3) & 0xFF for i in range(payload_len - 4))


def _make_sample_gif(version: bytes = b"GIF89a", size: int = 512) -> bytes:
    body_len = max(0, size - len(version))
    return version + bytes((i * 41 + 11) & 0xFF for i in range(body_len))


def test_mask_exact_length_and_constants() -> None:
    assert MASK_BYTE_LEN == 831_696
    assert MASK_SHA256_PREFIX == "73f1975df847e1b1"
    mask = get_p5_cover_mask()
    assert isinstance(mask, bytes)
    assert len(mask) == 831_696


def test_mask_sha256_prefix() -> None:
    mask = get_p5_cover_mask()
    digest = hashlib.sha256(mask).hexdigest()
    assert digest.startswith("73f1975df847e1b1")


def test_mask_lru_cache_reuses_single_bytes_instance() -> None:
    get_p5_cover_mask.cache_clear()
    first = get_p5_cover_mask()
    second = get_p5_cover_mask()
    assert first is second
    info = get_p5_cover_mask.cache_info()
    assert info.maxsize == 1
    assert info.misses == 1
    assert info.hits >= 1


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (_make_sample_jpeg(64), True),
        (b"\xff\xd8\xff", True),
        (_make_sample_png(64), True),
        (b"\x89PNG\r\n\x1a\n", True),
        (_make_sample_webp(64), True),
        (b"RIFF\x00\x00\x00\x00WEBP", True),
        (_make_sample_gif(b"GIF87a", 64), True),
        (_make_sample_gif(b"GIF89a", 64), True),
        (b"", False),
        (b"\xff\xd8", False),
        (b"\xff\xd8\xfe\xe0", False),
        (b"\x89PNG\r\n\x1a", False),
        (b"RIFF\x10\x00\x00\x00WAVEfmt ", False),
        (b"RIFF\x00\x00\x00\x00WEB", False),
        (b"GIF88a\x00\x00", False),
        (b"<!DOCTYPE html><html><body>404</body></html>", False),
    ],
)
def test_is_valid_image_bytes_headers(payload: bytes, expected: bool) -> None:
    assert is_valid_image_bytes(payload) is expected
    assert is_valid_image_bytes(bytearray(payload)) is expected
    assert is_valid_image_bytes(memoryview(payload)) is expected


def test_passthrough_jpeg_unchanged() -> None:
    raw = _make_sample_jpeg(4096)
    out = unmask_p5_cover_bytes(raw)
    assert out == raw
    assert isinstance(out, bytes)


def test_passthrough_png_unchanged() -> None:
    raw = _make_sample_png(4096)
    out = unmask_p5_cover_bytes(raw)
    assert out == raw
    assert isinstance(out, bytes)


def test_passthrough_webp_unchanged() -> None:
    raw = _make_sample_webp(4096)
    out = unmask_p5_cover_bytes(raw)
    assert out == raw
    assert isinstance(out, bytes)


@pytest.mark.parametrize("version", [b"GIF87a", b"GIF89a"])
def test_passthrough_gif_unchanged(version: bytes) -> None:
    raw = _make_sample_gif(version, 2048)
    out = unmask_p5_cover_bytes(raw)
    assert out == raw
    assert isinstance(out, bytes)


@pytest.mark.parametrize(
    "plain",
    [
        _make_sample_jpeg(64),
        _make_sample_jpeg(4096),
        _make_sample_png(1024),
        _make_sample_webp(2048),
        _make_sample_gif(b"GIF87a", 512),
        _make_sample_gif(b"GIF89a", 512),
    ],
)
def test_xor_roundtrip_small_payloads(plain: bytes) -> None:
    mask = get_p5_cover_mask()
    masked = _xor_prefix(plain, mask)
    assert masked != plain
    assert not is_valid_image_bytes(masked)
    restored = unmask_p5_cover_bytes(masked)
    assert restored == plain
    assert is_valid_image_bytes(restored)


def test_xor_roundtrip_exact_mask_length() -> None:
    mask = get_p5_cover_mask()
    plain = _make_sample_jpeg(MASK_BYTE_LEN)
    assert len(plain) == MASK_BYTE_LEN
    masked = _xor_prefix(plain, mask)
    assert not is_valid_image_bytes(masked)
    restored = unmask_p5_cover_bytes(masked)
    assert restored == plain


def test_xor_roundtrip_oversized_payload_preserves_tail() -> None:
    mask = get_p5_cover_mask()
    tail_len = 32_768
    plain = _make_sample_jpeg(MASK_BYTE_LEN + tail_len)
    assert len(plain) > MASK_BYTE_LEN
    masked = _xor_prefix(plain, mask)
    assert masked[MASK_BYTE_LEN:] == plain[MASK_BYTE_LEN:]
    assert masked[:MASK_BYTE_LEN] != plain[:MASK_BYTE_LEN]
    assert not is_valid_image_bytes(masked)

    restored = unmask_p5_cover_bytes(masked)
    assert len(restored) == len(plain)
    assert restored == plain
    assert restored[MASK_BYTE_LEN:] == plain[MASK_BYTE_LEN:]


def test_custom_mask_override_and_short_mask_webp() -> None:
    webp = _make_sample_webp(256)
    short_mask = b"\x5a\xa5\x3c\xc3"
    masked = _xor_prefix(webp, short_mask)
    assert not is_valid_image_bytes(masked)
    assert unmask_p5_cover_bytes(masked, mask=short_mask) == webp
    assert unmask_p5_cover_bytes(masked, mask=b"") == masked


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\x00",
        b"\x01\x02",
        b"<html><body>403 Forbidden</body></html>",
        b'{"error":"not_found"}',
        bytes(range(256)) * 16,
    ],
)
def test_empty_and_corrupt_payload_resilience(payload: bytes) -> None:
    out = unmask_p5_cover_bytes(payload)
    assert isinstance(out, bytes)
    assert out == payload
    assert unmask_p5_cover_bytes(bytearray(payload)) == payload
    assert unmask_p5_cover_bytes(memoryview(payload)) == payload


def test_decode_benchmark_under_10ms() -> None:
    mask = get_p5_cover_mask()
    plain = _make_sample_jpeg(262_144)  # 256 KiB realistic cover payload
    masked = _xor_prefix(plain, mask)
    assert not is_valid_image_bytes(masked)

    # Warm up before measuring steady-state per-cover decode time.
    assert unmask_p5_cover_bytes(masked) == plain

    timings_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        restored = unmask_p5_cover_bytes(masked)
        timings_ms.append((time.perf_counter() - t0) * 1000.0)
        assert restored == plain

    timings_ms.sort()
    median_ms = timings_ms[len(timings_ms) // 2]
    assert median_ms < 10.0, f"Median unmask time {median_ms:.2f}ms exceeded 10ms (runs={timings_ms})"


def test_module_hygiene_inline_b85_no_bin_sidecar() -> None:
    mod_path = Path(vhub_p5_mask.__file__).resolve()
    raw = mod_path.read_bytes()
    assert b"\r" not in raw
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert all(len(line) <= 120 for line in raw.decode("utf-8").splitlines())
    bin_files = list(mod_path.parent.glob("*.bin"))
    assert bin_files == []
