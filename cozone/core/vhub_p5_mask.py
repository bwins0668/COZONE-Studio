"""XOR cover-image unmasking helper for P5 vhub sources.

P5 cover responses can arrive XOR-masked against a fixed 831,696-byte keystream
stored in ``cozone/resources/p5_cover_mask.bin`` and loaded lazily on first use.
"""
from __future__ import annotations

import functools
import hashlib
from pathlib import Path
import sys

MASK_BYTE_LEN = 831_696
MASK_SHA256_PREFIX = "73f1975df847e1b1"

_JPEG_MAGIC = b"\xff\xd8\xff"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_GIF_MAGICS = (b"GIF87a", b"GIF89a")

__all__ = [
    "MASK_BYTE_LEN",
    "MASK_SHA256_PREFIX",
    "is_valid_image_bytes",
    "get_p5_cover_mask",
    "unmask_p5_cover_bytes",
]


def _mask_resource_path() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "cozone" / "resources" / "p5_cover_mask.bin"
        if bundled.is_file():
            return bundled
    return Path(__file__).resolve().parents[1] / "resources" / "p5_cover_mask.bin"


def is_valid_image_bytes(data: bytes) -> bool:
    """Return True when *data* starts with a JPEG, PNG, WebP, or GIF magic header."""
    if not data or not isinstance(data, (bytes, bytearray, memoryview)):
        return False
    head = bytes(data[:12])
    if head.startswith(_JPEG_MAGIC) or head.startswith(_PNG_MAGIC) or head.startswith(_GIF_MAGICS):
        return True
    return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"


@functools.lru_cache(maxsize=1)
def get_p5_cover_mask() -> bytes:
    """Load and cache the 831,696-byte P5 cover XOR mask."""
    mask = _mask_resource_path().read_bytes()
    if len(mask) != MASK_BYTE_LEN:
        raise ValueError(f"P5 cover mask length mismatch: {len(mask)} != {MASK_BYTE_LEN}")
    digest = hashlib.sha256(mask).hexdigest()
    if not digest.startswith(MASK_SHA256_PREFIX):
        raise ValueError(f"P5 cover mask SHA-256 mismatch: {digest[:16]} != {MASK_SHA256_PREFIX}")
    return mask


def unmask_p5_cover_bytes(data: bytes, *, mask: bytes | None = None) -> bytes:
    """Unmask a P5 XOR-obfuscated cover payload if unmasking yields a valid image."""
    if not data:
        return b""
    raw = data if isinstance(data, bytes) else bytes(data)
    if is_valid_image_bytes(raw):
        return raw
    ks = get_p5_cover_mask() if mask is None else (mask if isinstance(mask, bytes) else bytes(mask))
    if not ks:
        return raw
    n = min(len(raw), len(ks))
    head_n = min(n, 12)
    head_xor = int.from_bytes(raw[:head_n], "little") ^ int.from_bytes(ks[:head_n], "little")
    if not is_valid_image_bytes(head_xor.to_bytes(head_n, "little") + raw[head_n:12]):
        return raw
    body_xor = int.from_bytes(raw[:n], "little") ^ int.from_bytes(ks[:n], "little")
    unmasked = body_xor.to_bytes(n, "little") + raw[n:]
    return unmasked if is_valid_image_bytes(unmasked) else raw
