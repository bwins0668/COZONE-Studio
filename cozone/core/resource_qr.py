"""Standard QR Code matrices, using the bundled MIT Nayuki encoder only.

The immutable matrix excludes the quiet zone; renderers must add at least four
white modules on every side. Text is never truncated and non-ASCII UTF-8 uses
ECI assignment 26. No QR-like fallback pattern is ever returned.
"""
from __future__ import annotations

MAX_QR_BYTES = 2331  # QR version 40, medium ECC byte capacity (ECI costs extra).


class ResourceQrError(ValueError):
    """Input or bundled encoder is unavailable; no matrix was generated."""


def make_qr_matrix(text):
    """Return tuple[tuple[bool,...],...] for the entire exact input.

    Raises ResourceQrError for empty/invalid Unicode, over-capacity text or an
    unavailable vendored encoder. Versions 1..40, medium ECC, automatic mask;
    no network, optional dependencies or application settings are consulted.
    """
    if not isinstance(text, str) or not text or "\x00" in text:
        raise ResourceQrError("二维码内容不能为空或含 NUL 字符")
    # Before encoding: avoid allocating arbitrarily large UTF-8 byte strings.
    if len(text) > MAX_QR_BYTES:
        raise ResourceQrError("二维码内容过长，不会截断；请复制或导出原始链接")
    try:
        raw = text.encode("utf-8", errors="strict")
    except UnicodeEncodeError as error:
        raise ResourceQrError("二维码内容包含无效 Unicode") from error
    if len(raw) > MAX_QR_BYTES:
        raise ResourceQrError("二维码 UTF-8 内容超过容量，不会截断；请复制或导出原始链接")
    try:
        from cozone._vendor.qrcodegen import QrCode, QrSegment
    except ImportError as error:
        raise ResourceQrError("原生二维码编码库尚未就绪，不能生成二维码") from error
    try:
        segments = QrSegment.make_segments(text) if text.isascii() else [QrSegment.make_eci(26), QrSegment.make_bytes(raw)]
        code = QrCode.encode_segments(segments, QrCode.Ecc.MEDIUM, minversion=1, maxversion=40, boostecl=False)
    except ValueError as error:
        raise ResourceQrError("二维码内容超过容量，不会截断；请复制或导出原始链接") from error
    size = code.get_size()
    if not 21 <= size <= 177 or (size - 21) % 4:
        raise ResourceQrError("二维码编码库返回无效尺寸")
    return tuple(tuple(bool(code.get_module(x, y)) for x in range(size)) for y in range(size))
