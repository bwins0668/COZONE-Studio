"""Tests for COZONE Studio v1.1.5 S06: externalized P5 cover mask binary resource."""
from __future__ import annotations

import hashlib
import inspect
from pathlib import Path
import sys

import pytest

from cozone.core import vhub_p5_mask
from cozone.core.vhub_p5_mask import (
    MASK_BYTE_LEN,
    MASK_SHA256_PREFIX,
    _GIF_MAGICS,
    _JPEG_MAGIC,
    _PNG_MAGIC,
    get_p5_cover_mask,
    is_valid_image_bytes,
    unmask_p5_cover_bytes,
)

EXPECTED_MASK_BYTES = 831_696
EXPECTED_MASK_SHA256 = "73f1975df847e1b12ab4303662c2d8e92fbdf9dcf1a10fbca5cd76bc2934bb0a"

REPO_ROOT = Path(__file__).resolve().parents[1]
MASK_MODULE_PATH = REPO_ROOT / "cozone" / "core" / "vhub_p5_mask.py"
MASK_BIN_PATH = REPO_ROOT / "cozone" / "resources" / "p5_cover_mask.bin"


def _xor_prefix(data: bytes, mask: bytes) -> bytes:
    n = min(len(data), len(mask))
    if n == 0:
        return bytes(data)
    head = (int.from_bytes(data[:n], "little") ^ int.from_bytes(mask[:n], "little")).to_bytes(n, "little")
    return head + data[n:]


def test_binary_resource_exact_length_and_sha256() -> None:
    assert MASK_BIN_PATH.is_file()
    raw = MASK_BIN_PATH.read_bytes()
    assert len(raw) == EXPECTED_MASK_BYTES == MASK_BYTE_LEN
    digest = hashlib.sha256(raw).hexdigest()
    assert digest == EXPECTED_MASK_SHA256
    assert digest.startswith(MASK_SHA256_PREFIX)

    get_p5_cover_mask.cache_clear()
    loaded = get_p5_cover_mask()
    assert loaded == raw
    assert hashlib.sha256(loaded).hexdigest() == EXPECTED_MASK_SHA256


def test_vhub_p5_mask_module_slim_and_hygienic() -> None:
    raw = MASK_MODULE_PATH.read_bytes()
    assert b"\r" not in raw
    assert not raw.startswith(b"\xef\xbb\xbf")
    lines = raw.decode("utf-8").splitlines()
    assert len(lines) < 100, f"vhub_p5_mask.py must be < 100 lines, got {len(lines)}"
    assert all(len(line) <= 120 for line in lines)
    assert len(raw) < 8_192
    assert not hasattr(vhub_p5_mask, "_MASK_ZLIB_B85")
    assert list(MASK_MODULE_PATH.parent.glob("*.bin")) == []


def test_preserved_symbols_and_signatures() -> None:
    assert MASK_BYTE_LEN == EXPECTED_MASK_BYTES
    assert MASK_SHA256_PREFIX == EXPECTED_MASK_SHA256[:16]
    assert _JPEG_MAGIC == b"\xff\xd8\xff"
    assert _PNG_MAGIC == b"\x89PNG\r\n\x1a\n"
    assert _GIF_MAGICS == (b"GIF87a", b"GIF89a")
    assert set(vhub_p5_mask.__all__) == {
        "MASK_BYTE_LEN",
        "MASK_SHA256_PREFIX",
        "is_valid_image_bytes",
        "get_p5_cover_mask",
        "unmask_p5_cover_bytes",
    }
    assert list(inspect.signature(is_valid_image_bytes).parameters) == ["data"]
    assert list(inspect.signature(get_p5_cover_mask).parameters) == []
    unmask_params = inspect.signature(unmask_p5_cover_bytes).parameters
    assert list(unmask_params) == ["data", "mask"]
    assert unmask_params["mask"].kind is inspect.Parameter.KEYWORD_ONLY
    assert unmask_params["mask"].default is None


def test_lazy_load_and_lru_cache() -> None:
    get_p5_cover_mask.cache_clear()
    plain_jpeg = b"\xff\xd8\xff\xe0" + b"\x11" * 64 + b"\xff\xd9"
    assert unmask_p5_cover_bytes(plain_jpeg) == plain_jpeg
    assert unmask_p5_cover_bytes(b"") == b""
    assert get_p5_cover_mask.cache_info().misses == 0

    first = get_p5_cover_mask()
    second = get_p5_cover_mask()
    assert first is second
    info = get_p5_cover_mask.cache_info()
    assert info.maxsize == 1
    assert info.misses == 1
    assert info.hits == 1


def test_frozen_meipass_resolution_and_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    expected = MASK_BIN_PATH.read_bytes()
    frozen_root = tmp_path / "meipass"
    frozen_bin = frozen_root / "cozone" / "resources" / "p5_cover_mask.bin"
    frozen_bin.parent.mkdir(parents=True, exist_ok=True)
    frozen_bin.write_bytes(expected)

    try:
        monkeypatch.setattr(sys, "_MEIPASS", str(frozen_root), raising=False)
        assert vhub_p5_mask._mask_resource_path() == frozen_bin
        get_p5_cover_mask.cache_clear()
        assert get_p5_cover_mask() == expected

        empty_meipass = tmp_path / "empty_meipass"
        empty_meipass.mkdir()
        monkeypatch.setattr(sys, "_MEIPASS", str(empty_meipass), raising=False)
        assert vhub_p5_mask._mask_resource_path() == MASK_BIN_PATH.resolve()
        get_p5_cover_mask.cache_clear()
        assert get_p5_cover_mask() == expected
    finally:
        get_p5_cover_mask.cache_clear()


def test_corrupt_binary_validation_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad_root = tmp_path / "bad_meipass"
    bad_bin = bad_root / "cozone" / "resources" / "p5_cover_mask.bin"
    bad_bin.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sys, "_MEIPASS", str(bad_root), raising=False)

    try:
        bad_bin.write_bytes(b"\x00" * 1024)
        get_p5_cover_mask.cache_clear()
        with pytest.raises(ValueError, match="length mismatch"):
            get_p5_cover_mask()

        bad_bin.write_bytes(b"\x00" * MASK_BYTE_LEN)
        get_p5_cover_mask.cache_clear()
        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            get_p5_cover_mask()
    finally:
        get_p5_cover_mask.cache_clear()


@pytest.mark.parametrize(
    "plain",
    [
        b"\xff\xd8\xff\xe0\x00\x10JFIF" + bytes(range(256)) * 16 + b"\xff\xd9",
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes((i * 13) & 0xFF for i in range(512)),
        b"RIFF\x20\x01\x00\x00WEBPVP8 " + bytes((i * 29) & 0xFF for i in range(256)),
        b"GIF87a" + bytes((i * 7) & 0xFF for i in range(256)),
        b"GIF89a" + bytes((i * 11) & 0xFF for i in range(256)),
    ],
)
def test_unmask_roundtrip_all_formats(plain: bytes) -> None:
    mask = get_p5_cover_mask()
    masked = _xor_prefix(plain, mask)
    assert masked != plain
    assert not is_valid_image_bytes(masked)
    restored = unmask_p5_cover_bytes(masked)
    assert restored == plain
    assert is_valid_image_bytes(restored)


def test_unmask_roundtrip_exact_and_oversized_payloads() -> None:
    mask = get_p5_cover_mask()
    base_jpeg = b"\xff\xd8\xff\xe0" + (b"\x42\x99" * ((MASK_BYTE_LEN - 6) // 2)) + b"\xff\xd9"
    assert len(base_jpeg) == MASK_BYTE_LEN

    masked_exact = _xor_prefix(base_jpeg, mask)
    assert unmask_p5_cover_bytes(masked_exact) == base_jpeg

    oversized = base_jpeg + b"TAIL_BYTES_PRESERVED_VERBATIM" * 64
    masked_over = _xor_prefix(oversized, mask)
    assert masked_over[MASK_BYTE_LEN:] == oversized[MASK_BYTE_LEN:]
    assert unmask_p5_cover_bytes(masked_over) == oversized
