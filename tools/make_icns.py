"""Build a standard Apple ``.icns`` icon bundle from ``assets/cozone.png`` with zero extra dependencies.

Uses ``PySide6.QtGui.QImage`` smooth scaling when PySide6 is installed, with a pure-stdlib PNG
decoder/bilinear-resampler/encoder fallback so icon generation works on macOS, Windows, and Linux
without ``iconutil``, ``sips``, or Pillow.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import struct
import sys
from typing import Sequence
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ICNS_MAGIC = b"icns"

# Standard Apple PNG-backed icon element types supported cleanly on macOS 12+:
# 16x16..1024x1024 (including 512x512@2x Retina via ic10).
ICON_SPECS: tuple[tuple[bytes, int], ...] = (
    (b"icp4", 16),
    (b"icp5", 32),
    (b"icp6", 64),
    (b"ic07", 128),
    (b"ic08", 256),
    (b"ic09", 512),
    (b"ic10", 1024),
)

DEFAULT_INPUT_REL = Path("assets") / "cozone.png"


def inspect_png(data: bytes) -> tuple[int, int]:
    """Validate PNG signature, chunk lengths/CRCs, IHDR and IEND; return ``(width, height)``."""
    if len(data) < 33 or data[:8] != PNG_SIGNATURE:
        raise ValueError("Invalid PNG signature")
    pos = 8
    width = height = 0
    saw_ihdr = False
    saw_idat = False
    saw_iend = False
    while pos < len(data):
        if pos + 12 > len(data):
            raise ValueError("Truncated PNG chunk header")
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        body_end = pos + 8 + length
        crc_end = body_end + 4
        if crc_end > len(data):
            raise ValueError(f"Truncated PNG chunk {ctype!r}")
        body = data[pos + 8 : body_end]
        expected_crc = struct.unpack(">I", data[body_end:crc_end])[0]
        actual_crc = zlib.crc32(ctype + body) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            raise ValueError(f"PNG chunk CRC mismatch in {ctype!r}")
        if ctype == b"IHDR":
            if pos != 8 or length != 13:
                raise ValueError("Malformed PNG IHDR chunk")
            width, height = struct.unpack(">II", body[:8])
            if width <= 0 or height <= 0:
                raise ValueError("Invalid PNG dimensions")
            saw_ihdr = True
        elif ctype == b"IDAT":
            saw_idat = True
        elif ctype == b"IEND":
            if length != 0 or crc_end != len(data):
                raise ValueError("Malformed or trailing bytes after PNG IEND")
            saw_iend = True
        pos = crc_end
    if not (saw_ihdr and saw_idat and saw_iend):
        raise ValueError("Incomplete PNG stream (missing IHDR, IDAT, or IEND)")
    return width, height


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _decode_png_rgba_stdlib(data: bytes) -> tuple[int, int, bytearray]:
    """Decode an 8-bit RGB or RGBA non-interlaced PNG into flat RGBA8888 bytes."""
    inspect_png(data)
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    idat_parts: list[bytes] = []
    while pos < len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        body = data[pos + 8 : pos + 8 + length]
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _comp, _flt, interlace = struct.unpack(">IIBBBBB", body)
        elif ctype == b"IDAT":
            idat_parts.append(body)
        elif ctype == b"IEND":
            break
        pos += 12 + length
    if bit_depth != 8 or interlace != 0 or color_type not in (2, 6):
        raise ValueError(f"Unsupported PNG format for stdlib fallback (depth={bit_depth}, color={color_type})")
    bpp = 4 if color_type == 6 else 3
    stride = width * bpp
    raw = zlib.decompress(b"".join(idat_parts))
    expected_raw = height * (1 + stride)
    if len(raw) != expected_raw:
        raise ValueError("Unexpected decompressed PNG scanline byte count")
    rgba = bytearray(width * height * 4)
    prev = bytearray(stride)
    cur = bytearray(stride)
    src_offset = 0
    for y in range(height):
        ftype = raw[src_offset]
        src_offset += 1
        scan = raw[src_offset : src_offset + stride]
        src_offset += stride
        if ftype == 0:
            cur[:] = scan
        elif ftype == 1:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                cur[i] = (scan[i] + left) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                cur[i] = (scan[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                cur[i] = (scan[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                up = prev[i]
                up_left = prev[i - bpp] if i >= bpp else 0
                cur[i] = (scan[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG filter type {ftype}")
        dst_row = y * width * 4
        if bpp == 4:
            rgba[dst_row : dst_row + stride] = cur
        else:
            for x in range(width):
                s = x * 3
                d = dst_row + x * 4
                rgba[d] = cur[s]
                rgba[d + 1] = cur[s + 1]
                rgba[d + 2] = cur[s + 2]
                rgba[d + 3] = 255
        prev[:] = cur
    return width, height, rgba


def _encode_png_rgba_stdlib(width: int, height: int, rgba: bytes | bytearray) -> bytes:
    stride = width * 4
    if len(rgba) != height * stride:
        raise ValueError("RGBA buffer length does not match dimensions")
    rows = bytearray()
    mv = memoryview(rgba)
    for y in range(height):
        rows.append(0)  # filter type 0 (None)
        start = y * stride
        rows.extend(mv[start : start + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    compressed = zlib.compress(bytes(rows), level=9)
    return PNG_SIGNATURE + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", compressed) + _png_chunk(b"IEND", b"")


def _resample_rgba_bilinear(src: bytearray, src_w: int, src_h: int, dst_w: int, dst_h: int) -> bytearray:
    if src_w == dst_w and src_h == dst_h:
        return bytearray(src)
    # Iterative 2x box downsampling first prevents aliasing when shrinking e.g. 512 -> 16.
    cur_w, cur_h, cur = src_w, src_h, src
    while cur_w >= dst_w * 2 and cur_h >= dst_h * 2:
        half_w = cur_w // 2
        half_h = cur_h // 2
        nxt = bytearray(half_w * half_h * 4)
        for y in range(half_h):
            r0 = (2 * y) * cur_w * 4
            r1 = (2 * y + 1) * cur_w * 4
            out_row = y * half_w * 4
            for x in range(half_w):
                c0 = 2 * x * 4
                c1 = (2 * x + 1) * 4
                d = out_row + x * 4
                for ch in range(4):
                    s = cur[r0 + c0 + ch] + cur[r0 + c1 + ch] + cur[r1 + c0 + ch] + cur[r1 + c1 + ch]
                    nxt[d + ch] = (s + 2) >> 2
        cur_w, cur_h, cur = half_w, half_h, nxt
    if cur_w == dst_w and cur_h == dst_h:
        return cur
    out = bytearray(dst_w * dst_h * 4)
    scale_x = cur_w / dst_w
    scale_y = cur_h / dst_h
    max_x = cur_w - 1
    max_y = cur_h - 1
    for dy in range(dst_h):
        fy = (dy + 0.5) * scale_y - 0.5
        y0 = 0 if fy < 0.0 else (max_y if int(fy) > max_y else int(fy))
        y1 = max_y if y0 + 1 > max_y else y0 + 1
        wy = 0.0 if fy < 0.0 else (1.0 if fy > max_y else fy - y0)
        wy0 = 1.0 - wy
        row0 = y0 * cur_w * 4
        row1 = y1 * cur_w * 4
        out_row = dy * dst_w * 4
        for dx in range(dst_w):
            fx = (dx + 0.5) * scale_x - 0.5
            x0 = 0 if fx < 0.0 else (max_x if int(fx) > max_x else int(fx))
            x1 = max_x if x0 + 1 > max_x else x0 + 1
            wx = 0.0 if fx < 0.0 else (1.0 if fx > max_x else fx - x0)
            wx0 = 1.0 - wx
            p00 = row0 + x0 * 4
            p01 = row0 + x1 * 4
            p10 = row1 + x0 * 4
            p11 = row1 + x1 * 4
            d = out_row + dx * 4
            for ch in range(4):
                val = (
                    cur[p00 + ch] * wx0 * wy0
                    + cur[p01 + ch] * wx * wy0
                    + cur[p10 + ch] * wx0 * wy
                    + cur[p11 + ch] * wx * wy
                )
                iv = int(val + 0.5)
                out[d + ch] = 0 if iv < 0 else (255 if iv > 255 else iv)
    return out


def _scale_png_qimage(raw_png: bytes, size: int) -> bytes:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QBuffer, QIODevice, Qt
    from PySide6.QtGui import QImage

    image = QImage.fromData(raw_png, "PNG")
    if image.isNull() or image.width() <= 0 or image.height() <= 0:
        raise ValueError("PySide6 QImage could not decode source PNG")
    rgba_image = image.convertToFormat(QImage.Format.Format_RGBA8888)
    if rgba_image.width() != size or rgba_image.height() != size:
        rgba_image = rgba_image.scaled(
            size,
            size,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    buf = QBuffer()
    if not buf.open(QIODevice.OpenModeFlag.WriteOnly):
        raise RuntimeError("Failed to open QBuffer for PNG encoding")
    try:
        if not rgba_image.save(buf, "PNG"):
            raise RuntimeError("QImage failed to encode PNG payload")
        return bytes(buf.data())
    finally:
        buf.close()


def _scale_png_stdlib(raw_png: bytes, size: int) -> bytes:
    src_w, src_h, rgba = _decode_png_rgba_stdlib(raw_png)
    scaled = _resample_rgba_bilinear(rgba, src_w, src_h, size, size)
    return _encode_png_rgba_stdlib(size, size, scaled)


def scale_png_bytes(source: Path | bytes, size: int, *, backend: str = "auto") -> bytes:
    """Scale ``source`` PNG bytes (or file path) smoothly to ``size x size`` PNG bytes."""
    if size <= 0 or size > 4096:
        raise ValueError(f"Invalid icon dimension: {size}")
    if backend not in ("auto", "qimage", "stdlib"):
        raise ValueError(f"Unsupported backend: {backend!r}")
    raw = source.read_bytes() if isinstance(source, Path) else bytes(source)
    inspect_png(raw)
    if backend in ("auto", "qimage"):
        try:
            out = _scale_png_qimage(raw, size)
            if inspect_png(out) != (size, size):
                raise RuntimeError("QImage output dimensions did not match requested size")
            return out
        except ImportError:
            if backend == "qimage":
                raise
    out = _scale_png_stdlib(raw, size)
    if inspect_png(out) != (size, size):
        raise RuntimeError("Stdlib PNG output dimensions did not match requested size")
    return out


def build_icns_bytes(
    source: Path | bytes,
    specs: Sequence[tuple[bytes, int]] = ICON_SPECS,
    *,
    backend: str = "auto",
) -> bytes:
    """Pack a big-endian Apple ``icns`` container from ``source`` PNG across ``specs``."""
    if not specs:
        raise ValueError("At least one icon spec is required")
    raw = source.read_bytes() if isinstance(source, Path) else bytes(source)
    inspect_png(raw)
    blocks: list[bytes] = []
    seen_types: set[bytes] = set()
    for ostype, size in specs:
        if not isinstance(ostype, (bytes, bytearray)) or len(ostype) != 4:
            raise ValueError(f"Invalid 4-byte icns OSType: {ostype!r}")
        tag = bytes(ostype)
        if tag in seen_types:
            raise ValueError(f"Duplicate icns OSType: {tag!r}")
        seen_types.add(tag)
        png_payload = scale_png_bytes(raw, size, backend=backend)
        block_len = 8 + len(png_payload)
        blocks.append(tag + struct.pack(">I", block_len) + png_payload)
    body = b"".join(blocks)
    total_len = 8 + len(body)
    return ICNS_MAGIC + struct.pack(">I", total_len) + body


def parse_icns_blocks(data: bytes) -> list[tuple[bytes, int, int, bytes]]:
    """Validate an ``icns`` binary header and all child blocks; return ``(ostype, width, height, png_bytes)``."""
    if len(data) < 16 or data[:4] != ICNS_MAGIC:
        raise ValueError("Missing 'icns' magic header")
    total_len = struct.unpack(">I", data[4:8])[0]
    if total_len != len(data):
        raise ValueError(f"icns header length {total_len} != actual byte length {len(data)}")
    pos = 8
    parsed: list[tuple[bytes, int, int, bytes]] = []
    while pos < total_len:
        if pos + 8 > total_len:
            raise ValueError("Truncated icns element header")
        ostype = data[pos : pos + 4]
        block_len = struct.unpack(">I", data[pos + 4 : pos + 8])[0]
        if block_len < 8 or pos + block_len > total_len:
            raise ValueError(f"Invalid icns block length {block_len} for {ostype!r}")
        payload = data[pos + 8 : pos + block_len]
        width, height = inspect_png(payload)
        parsed.append((ostype, width, height, payload))
        pos += block_len
    if not parsed:
        raise ValueError("icns container has zero icon elements")
    return parsed


def write_icns(
    source_png: Path,
    output_icns: Path,
    *,
    specs: Sequence[tuple[bytes, int]] = ICON_SPECS,
    backend: str = "auto",
) -> Path:
    """Generate, verify, and atomically write ``output_icns`` from ``source_png``."""
    src = Path(source_png)
    dst = Path(output_icns)
    if not src.is_file():
        raise FileNotFoundError(f"Source PNG not found: {src}")
    icns_bytes = build_icns_bytes(src, specs=specs, backend=backend)
    parsed = parse_icns_blocks(icns_bytes)
    if [(tag, w) for tag, w, h, _ in parsed if w == h] != [( bytes(t), s) for t, s in specs]:
        raise RuntimeError("Generated icns verification failed")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(icns_bytes)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return dst


def main(argv: Sequence[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        type=Path,
        default=repo_root / DEFAULT_INPUT_REL,
        help="Input square PNG path (default: assets/cozone.png)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=False,
        help="Output .icns file path (omit with --verify to validate an existing .icns)",
    )
    parser.add_argument(
        "--verify",
        type=Path,
        default=None,
        help="Verify an existing .icns file and print block summary",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "qimage", "stdlib"),
        default="auto",
        help="PNG scaling backend",
    )
    args = parser.parse_args(argv)
    if args.verify is not None:
        raw = args.verify.read_bytes()
        blocks = parse_icns_blocks(raw)
        summary = ", ".join(f"{tag.decode('ascii', 'replace')}:{w}x{h}" for tag, w, h, _ in blocks)
        print(f"Verified {args.verify.name} ({len(raw)} bytes): {summary}")
        return 0
    if args.output is None:
        parser.error("--output is required when not using --verify")
    out = write_icns(args.input, args.output, backend=args.backend)
    blocks = parse_icns_blocks(out.read_bytes())
    summary = ", ".join(f"{tag.decode('ascii', 'replace')}:{w}x{h}" for tag, w, h, _ in blocks)
    print(f"Wrote {out} ({out.stat().st_size} bytes): {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
