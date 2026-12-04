"""Pure-Python offline ISO/IEC 18004 QR code decoder backed by Qt QImage ingestion (no network calls)."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Iterable

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter

IMAGE_EXTENSIONS: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".ico",
})

# ISO/IEC 18004 Format Info table (15-bit BCH(15,5) masked with 0x5412), ECC bits: M=00, L=01, H=10, Q=11
_FORMAT_INFO_DECODE: tuple[tuple[int, int, int], ...] = (
    (0x5412, 0, 0), (0x5125, 0, 1), (0x5E7C, 0, 2), (0x5B4B, 0, 3),
    (0x45F9, 0, 4), (0x40CE, 0, 5), (0x4F97, 0, 6), (0x4AA0, 0, 7),
    (0x77C4, 1, 0), (0x72F3, 1, 1), (0x7DAA, 1, 2), (0x789D, 1, 3),
    (0x662F, 1, 4), (0x6318, 1, 5), (0x6C41, 1, 6), (0x6976, 1, 7),
    (0x1689, 2, 0), (0x13BE, 2, 1), (0x1CE7, 2, 2), (0x19D0, 2, 3),
    (0x0762, 2, 4), (0x0255, 2, 5), (0x0D0C, 2, 6), (0x083B, 2, 7),
    (0x355F, 3, 0), (0x3068, 3, 1), (0x3F31, 3, 2), (0x3A06, 3, 3),
    (0x24B4, 3, 4), (0x2183, 3, 5), (0x2EDA, 3, 6), (0x2BED, 3, 7),
)

_VERSION_INFO_DECODE: tuple[int, ...] = (
    0x07C94, 0x085BC, 0x09A99, 0x0A4D3, 0x0BBF6, 0x0C762, 0x0D847, 0x0E60D,
    0x0F928, 0x10B78, 0x1145D, 0x12A17, 0x13532, 0x149A6, 0x15683, 0x168C9,
    0x177EC, 0x18EC4, 0x191E1, 0x1AFAB, 0x1B08E, 0x1CC1A, 0x1D33F, 0x1ED75,
    0x1F250, 0x209D5, 0x216F0, 0x228BA, 0x2379F, 0x24B0B, 0x2542E, 0x26A64,
    0x27541, 0x28C69,
)  # Versions 7..40

_ALIGN_POS: tuple[tuple[int, ...], ...] = (
    (),
    (),
    (6, 18), (6, 22), (6, 26), (6, 30), (6, 34),
    (6, 22, 38), (6, 24, 42), (6, 26, 46), (6, 28, 50), (6, 30, 54), (6, 32, 58), (6, 34, 62),
    (6, 26, 46, 66), (6, 26, 48, 70), (6, 26, 50, 74), (6, 30, 54, 78), (6, 30, 56, 82), (6, 30, 58, 86), (6, 34, 62, 90),
    (6, 28, 50, 72, 94), (6, 26, 50, 74, 98), (6, 30, 54, 78, 102), (6, 28, 54, 80, 106), (6, 32, 58, 84, 110),
    (6, 30, 58, 86, 114), (6, 34, 62, 90, 118),
    (6, 26, 50, 74, 98, 122), (6, 30, 54, 78, 102, 126), (6, 26, 52, 78, 104, 130), (6, 30, 56, 82, 108, 134),
    (6, 34, 60, 86, 112, 138), (6, 30, 58, 86, 114, 142), (6, 34, 62, 90, 118, 146),
    (6, 30, 54, 78, 102, 126, 150), (6, 24, 50, 76, 102, 128, 154), (6, 28, 54, 80, 106, 132, 158),
    (6, 32, 58, 84, 110, 136, 162), (6, 26, 54, 82, 110, 138, 166), (6, 30, 58, 86, 114, 142, 170),
)

# ISO/IEC 18004 Table 9: ec_cw_per_block, n1, d1, n2, d2 for ecc index 0=M, 1=L, 2=H, 3=Q
# Order per version (1..40): dict key = ecc (1=L, 0=M, 3=Q, 2=H) -> (ec_cw, ((count, data_cw), ...))
_RS_BLOCKS: tuple[dict[int, tuple[int, tuple[tuple[int, int], ...]]], ...] = (
    {},  # 0 placeholder
    {1: (7, ((1, 19),)), 0: (10, ((1, 16),)), 3: (13, ((1, 13),)), 2: (17, ((1, 9),))},
    {1: (10, ((1, 34),)), 0: (16, ((1, 28),)), 3: (22, ((1, 22),)), 2: (28, ((1, 16),))},
    {1: (15, ((1, 55),)), 0: (26, ((1, 44),)), 3: (18, ((2, 17),)), 2: (22, ((2, 13),))},
    {1: (20, ((1, 80),)), 0: (18, ((2, 32),)), 3: (26, ((2, 24),)), 2: (16, ((4, 9),))},
    {1: (26, ((1, 108),)), 0: (24, ((2, 43),)), 3: (18, ((2, 15), (2, 16))), 2: (22, ((2, 11), (2, 12)))},
    {1: (18, ((2, 68),)), 0: (16, ((4, 27),)), 3: (24, ((4, 19),)), 2: (28, ((4, 15),))},
    {1: (20, ((2, 78),)), 0: (18, ((4, 31),)), 3: (18, ((2, 14), (4, 15))), 2: (26, ((4, 13), (1, 14)))},
    {1: (24, ((2, 97),)), 0: (22, ((2, 38), (2, 39))), 3: (22, ((4, 18), (2, 19))), 2: (26, ((4, 14), (2, 15)))},
    {1: (30, ((2, 116),)), 0: (22, ((3, 36), (2, 37))), 3: (20, ((4, 16), (4, 17))), 2: (24, ((4, 12), (4, 13)))},
    {1: (18, ((2, 68), (2, 69))), 0: (26, ((4, 43), (1, 44))), 3: (24, ((6, 19), (2, 20))), 2: (28, ((6, 15), (2, 16)))},
    {1: (20, ((4, 81),)), 0: (30, ((1, 50), (4, 51))), 3: (28, ((4, 22), (4, 23))), 2: (24, ((3, 12), (8, 13)))},
    {1: (24, ((2, 92), (2, 93))), 0: (22, ((6, 36), (2, 37))), 3: (26, ((4, 20), (6, 21))), 2: (28, ((7, 14), (4, 15)))},
    {1: (26, ((4, 107),)), 0: (22, ((8, 37), (1, 38))), 3: (24, ((8, 20), (4, 21))), 2: (22, ((12, 11), (4, 12)))},
    {1: (30, ((3, 115), (1, 116))), 0: (24, ((4, 40), (5, 41))), 3: (20, ((11, 16), (5, 17))), 2: (24, ((11, 12), (5, 13)))},
    {1: (22, ((5, 87), (1, 88))), 0: (24, ((5, 41), (5, 42))), 3: (30, ((5, 24), (7, 25))), 2: (24, ((11, 12), (7, 13)))},
    {1: (24, ((5, 98), (1, 99))), 0: (28, ((7, 45), (3, 46))), 3: (24, ((15, 19), (2, 20))), 2: (30, ((3, 15), (13, 16)))},
    {1: (28, ((1, 107), (5, 108))), 0: (28, ((10, 46), (1, 47))), 3: (28, ((1, 22), (15, 23))), 2: (28, ((2, 14), (17, 15)))},
    {1: (30, ((5, 120), (1, 121))), 0: (26, ((9, 43), (4, 44))), 3: (28, ((17, 22), (1, 23))), 2: (28, ((2, 14), (19, 15)))},
    {1: (28, ((3, 113), (4, 114))), 0: (26, ((3, 44), (11, 45))), 3: (26, ((17, 21), (4, 22))), 2: (26, ((9, 13), (16, 14)))},
    {1: (28, ((3, 107), (5, 108))), 0: (26, ((3, 41), (13, 42))), 3: (30, ((15, 24), (5, 25))), 2: (28, ((15, 15), (10, 16)))},
    {1: (28, ((4, 116), (4, 117))), 0: (26, ((17, 42),)), 3: (28, ((17, 22), (6, 23))), 2: (30, ((19, 16), (6, 17)))},
    {1: (28, ((2, 111), (7, 112))), 0: (28, ((17, 46),)), 3: (30, ((7, 24), (16, 25))), 2: (24, ((34, 13),))},
    {1: (30, ((4, 121), (5, 122))), 0: (28, ((4, 47), (14, 48))), 3: (30, ((11, 24), (14, 25))), 2: (30, ((16, 15), (14, 16)))},
    {1: (30, ((6, 117), (4, 118))), 0: (28, ((6, 45), (14, 46))), 3: (30, ((11, 24), (16, 25))), 2: (30, ((30, 16), (2, 17)))},
    {1: (26, ((8, 106), (4, 107))), 0: (28, ((8, 47), (13, 48))), 3: (30, ((7, 24), (22, 25))), 2: (30, ((22, 15), (13, 16)))},
    {1: (28, ((10, 114), (2, 115))), 0: (28, ((19, 46), (4, 47))), 3: (28, ((28, 22), (6, 23))), 2: (30, ((33, 16), (4, 17)))},
    {1: (30, ((8, 122), (4, 123))), 0: (28, ((22, 45), (3, 46))), 3: (30, ((8, 23), (26, 24))), 2: (30, ((12, 15), (28, 16)))},
    {1: (30, ((3, 117), (10, 118))), 0: (28, ((3, 45), (23, 46))), 3: (30, ((4, 24), (31, 25))), 2: (30, ((11, 15), (31, 16)))},
    {1: (30, ((7, 116), (7, 117))), 0: (28, ((21, 45), (7, 46))), 3: (30, ((1, 23), (37, 24))), 2: (30, ((19, 15), (26, 16)))},
    {1: (30, ((5, 115), (10, 116))), 0: (28, ((19, 47), (10, 48))), 3: (30, ((15, 24), (25, 25))), 2: (30, ((23, 15), (25, 16)))},
    {1: (30, ((13, 115), (3, 116))), 0: (28, ((2, 46), (29, 47))), 3: (30, ((42, 24), (1, 25))), 2: (30, ((23, 15), (28, 16)))},
    {1: (30, ((17, 115),)), 0: (28, ((10, 46), (23, 47))), 3: (30, ((10, 24), (35, 25))), 2: (30, ((19, 15), (35, 16)))},
    {1: (30, ((17, 115), (1, 116))), 0: (28, ((14, 46), (21, 47))), 3: (30, ((29, 24), (19, 25))), 2: (30, ((11, 15), (46, 16)))},
    {1: (30, ((13, 115), (6, 116))), 0: (28, ((14, 46), (23, 47))), 3: (30, ((44, 24), (7, 25))), 2: (30, ((59, 16), (1, 17)))},
    {1: (30, ((12, 121), (7, 122))), 0: (28, ((12, 47), (26, 48))), 3: (30, ((39, 24), (14, 25))), 2: (30, ((22, 15), (41, 16)))},
    {1: (30, ((6, 121), (14, 122))), 0: (28, ((6, 47), (34, 48))), 3: (30, ((46, 24), (10, 25))), 2: (30, ((2, 15), (64, 16)))},
    {1: (30, ((17, 122), (4, 123))), 0: (28, ((29, 46), (14, 47))), 3: (30, ((49, 24), (10, 25))), 2: (30, ((24, 15), (46, 16)))},
    {1: (30, ((4, 122), (18, 123))), 0: (28, ((13, 46), (32, 47))), 3: (30, ((48, 24), (14, 25))), 2: (30, ((42, 15), (32, 16)))},
    {1: (30, ((20, 117), (4, 118))), 0: (28, ((40, 47), (7, 48))), 3: (30, ((43, 24), (22, 25))), 2: (30, ((10, 15), (67, 16)))},
    {1: (30, ((19, 118), (6, 119))), 0: (28, ((18, 47), (31, 48))), 3: (30, ((34, 24), (34, 25))), 2: (30, ((20, 15), (61, 16)))},
)

# GF(256) lookup tables modulo primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11D)
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _gf_div(a: int, b: int) -> int:
    if a == 0:
        return 0
    if b == 0:
        raise ZeroDivisionError
    return _GF_EXP[(_GF_LOG[a] - _GF_LOG[b]) % 255]


def _poly_eval(poly: list[int], x: int) -> int:
    y = 0
    for coef in poly:
        y = _gf_mul(y, x) ^ coef
    return y


def _rs_decode_forney_verified(cw: list[int], n_ec: int) -> bytes | None:
    """Correct byte errors in RS(N, K) and verify resulting syndromes vanish."""
    n = len(cw)
    synd = [_poly_eval(cw, _GF_EXP[i]) for i in range(n_ec)]
    if max(synd) == 0:
        return bytes(cw[:n - n_ec])

    # Convert to syndrome polynomial S(x) = sum(synd[i] * x^i)
    sigma = [1]
    prev_sigma = [1]
    L, m, b = 0, 1, 1
    for step in range(n_ec):
        d = synd[step]
        for j in range(1, L + 1):
            d ^= _gf_mul(sigma[j], synd[step - j])
        if d == 0:
            m += 1
        elif 2 * L <= step:
            t = list(sigma)
            coef = _gf_div(d, b)
            shifted = [0] * m + [_gf_mul(coef, c) for c in prev_sigma]
            if len(sigma) < len(shifted):
                sigma.extend([0] * (len(shifted) - len(sigma)))
            for j, val in enumerate(shifted):
                sigma[j] ^= val
            L = step + 1 - L
            prev_sigma = t
            b = d
            m = 1
        else:
            coef = _gf_div(d, b)
            shifted = [0] * m + [_gf_mul(coef, c) for c in prev_sigma]
            if len(sigma) < len(shifted):
                sigma.extend([0] * (len(shifted) - len(sigma)))
            for j, val in enumerate(shifted):
                sigma[j] ^= val
            m += 1

    deg = len(sigma) - 1
    if deg == 0 or 2 * deg > n_ec:
        return None

    # Roots of sigma(x) = 0 -> x_k^(-1) = alpha^(p_pow) so error location power = p_pow
    err_pows: list[int] = []
    err_idx: list[int] = []
    for p_pow in range(n):
        x_inv = _GF_EXP[(255 - p_pow) % 255]
        # Evaluate ascending sigma at x_inv
        val = 0
        x_acc = 1
        for c in sigma:
            if c:
                val ^= _gf_mul(c, x_acc)
            x_acc = _gf_mul(x_acc, x_inv)
        if val == 0:
            err_pows.append(p_pow)
            err_idx.append(n - 1 - p_pow)
    if len(err_idx) != deg:
        return None

    # Omega(x) = (S(x) * sigma(x)) mod x^n_ec
    omega = [0] * n_ec
    for i in range(n_ec):
        acc = 0
        for j in range(min(i + 1, len(sigma))):
            acc ^= _gf_mul(sigma[j], synd[i - j])
        omega[i] = acc

    out = list(cw)
    for pos, _p_pow in zip(err_idx, err_pows):
        x_inv = _GF_EXP[(255 - _p_pow) % 255]
        num = 0
        xp = 1
        for c in omega:
            if c:
                num ^= _gf_mul(c, xp)
            xp = _gf_mul(xp, x_inv)
        # Formal derivative sigma'(x) evaluated at x_inv (ascending odd coefficients * x_inv^(j-1))
        den = 0
        for j in range(1, len(sigma), 2):
            if sigma[j]:
                den ^= _gf_mul(sigma[j], _GF_EXP[((j - 1) * _GF_LOG[x_inv]) % 255] if x_inv else (1 if j == 1 else 0))
        if den == 0:
            return None
        out[pos] ^= _gf_div(num, den)

    if any(_poly_eval(out, _GF_EXP[i]) != 0 for i in range(n_ec)):
        return None
    return bytes(out[:n - n_ec])


def _is_function_module(r: int, c: int, n: int, version: int) -> bool:
    """ISO/IEC 18004 fixed function patterns (finders, separators, timing, dark module, format, version, alignment)."""
    if (r < 9 and c < 9) or (r < 9 and c >= n - 8) or (r >= n - 8 and c < 9):
        return True
    if r == 6 or c == 6:
        return True
    if version >= 7:
        if (r < 6 and c >= n - 11) or (c < 6 and r >= n - 11):
            return True
    pos = _ALIGN_POS[version]
    for ar in pos:
        for ac in pos:
            if (ar == 6 and ac == 6) or (ar == 6 and ac == n - 7) or (ar == n - 7 and ac == 6):
                continue
            if abs(r - ar) <= 2 and abs(c - ac) <= 2:
                return True
    return False


def _mask_bit(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _decode_format(bits_a: int, bits_b: int) -> tuple[int, int] | None:
    best = None
    best_dist = 4
    for fmt_bits in (bits_a, bits_b):
        for target, ecc, mask_id in _FORMAT_INFO_DECODE:
            d = (fmt_bits ^ target).bit_count()
            if d < best_dist:
                best_dist = d
                best = (ecc, mask_id)
                if d == 0:
                    return best
    return best


def _decode_version(bits_a: int, bits_b: int) -> int | None:
    best = None
    best_dist = 4
    for v_bits in (bits_a, bits_b):
        for idx, target in enumerate(_VERSION_INFO_DECODE):
            d = (v_bits ^ target).bit_count()
            if d < best_dist:
                best_dist = d
                best = idx + 7
                if d == 0:
                    return best
    return best


def _extract_matrix_payload(matrix: list[list[int]]) -> str | None:
    """Decode an N x N binary module matrix (1 = black, 0 = white) for any rotation."""
    n = len(matrix)
    if n < 21 or (n - 21) % 4 != 0:
        return None
    version = ((n - 21) // 4) + 1
    if not (1 <= version <= 40):
        return None

    # Format copy 1 around top-left finder
    fmt_a = 0
    for c in (0, 1, 2, 3, 4, 5, 7, 8):
        fmt_a = (fmt_a << 1) | matrix[8][c]
    for r in (7, 5, 4, 3, 2, 1, 0):
        fmt_a = (fmt_a << 1) | matrix[r][8]

    # Format copy 2 around bottom-left & top-right finders
    fmt_b = 0
    for r in range(n - 1, n - 8, -1):
        fmt_b = (fmt_b << 1) | matrix[r][8]
    for c in range(n - 8, n):
        fmt_b = (fmt_b << 1) | matrix[8][c]

    fmt = _decode_format(fmt_a, fmt_b)
    if fmt is None:
        return None
    ecc, mask_id = fmt

    if version >= 7:
        v_a = 0
        for r in range(5, -1, -1):
            for c in range(n - 9, n - 12, -1):
                v_a = (v_a << 1) | matrix[r][c]
        v_b = 0
        for c in range(5, -1, -1):
            for r in range(n - 9, n - 12, -1):
                v_b = (v_b << 1) | matrix[r][c]
        v_dec = _decode_version(v_a, v_b)
        if v_dec is not None and 7 <= v_dec <= 40:
            version = v_dec
            n = 21 + 4 * (version - 1)
            if len(matrix) != n:
                return None

    # Read data codewords via ISO 18004 zig-zag traversal
    raw_bits: list[int] = []
    upward = True
    c = n - 1
    while c > 0:
        if c == 6:
            c -= 1
        rows = range(n - 1, -1, -1) if upward else range(n)
        for r in rows:
            for col in (c, c - 1):
                if not _is_function_module(r, col, n, version):
                    bit = matrix[r][col] ^ (1 if _mask_bit(mask_id, r, col) else 0)
                    raw_bits.append(bit)
        c -= 2
        upward = not upward

    codewords: list[int] = []
    for i in range(0, len(raw_bits) - 7, 8):
        val = 0
        for b_idx in range(8):
            val = (val << 1) | raw_bits[i + b_idx]
        codewords.append(val)

    ec_cw, block_specs = _RS_BLOCKS[version][ecc]
    blocks_info: list[tuple[int, int]] = []  # (data_cw, total_cw)
    for cnt, d_cw in block_specs:
        for _ in range(cnt):
            blocks_info.append((d_cw, d_cw + ec_cw))
    total_expected = sum(tot for _d, tot in blocks_info)
    if len(codewords) < total_expected:
        return None
    codewords = codewords[:total_expected]

    # De-interleave data & ECC codewords
    blocks: list[list[int]] = [[0] * tot for _d, tot in blocks_info]
    max_data = max(d for d, _t in blocks_info)
    cw_idx = 0
    for col in range(max_data):
        for blk_idx, (d_cw, _t) in enumerate(blocks_info):
            if col < d_cw:
                blocks[blk_idx][col] = codewords[cw_idx]
                cw_idx += 1
    for col in range(ec_cw):
        for blk_idx, (d_cw, _t) in enumerate(blocks_info):
            blocks[blk_idx][d_cw + col] = codewords[cw_idx]
            cw_idx += 1

    stream_bytes = bytearray()
    for blk in blocks:
        dec = _rs_decode_forney_verified(blk, ec_cw)
        if dec is None:
            return None
        stream_bytes.extend(dec)

    return _decode_data_bitstream(bytes(stream_bytes), version)


_ALNUM_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"


def _char_count_bits(mode: int, version: int) -> int:
    if mode == 1:
        return 10 if version < 10 else (12 if version < 27 else 14)
    if mode == 2:
        return 9 if version < 10 else (11 if version < 27 else 13)
    if mode == 4:
        return 8 if version < 10 else 16
    if mode == 8:
        return 8 if version < 10 else (10 if version < 27 else 12)
    return 0


def _decode_data_bitstream(data: bytes, version: int) -> str | None:
    bits: list[int] = []
    for byte in data:
        for shift in range(7, -1, -1):
            bits.append((byte >> shift) & 1)
    pos = 0
    n_bits = len(bits)

    def read_int(k: int) -> int:
        nonlocal pos
        if pos + k > n_bits:
            raise ValueError("eof")
        val = 0
        for _ in range(k):
            val = (val << 1) | bits[pos]
            pos += 1
        return val

    out_chunks: list[bytes] = []
    eci_encoding = "utf-8"
    try:
        while pos + 4 <= n_bits:
            mode = read_int(4)
            if mode == 0:
                break
            if mode == 7:  # ECI
                first = read_int(8)
                if (first & 0x80) == 0:
                    eci_num = first
                elif (first & 0xC0) == 0x80:
                    eci_num = ((first & 0x3F) << 8) | read_int(8)
                else:
                    eci_num = ((first & 0x1F) << 16) | read_int(16)
                eci_encoding = {26: "utf-8", 3: "latin-1", 4: "latin-1", 20: "shift_jis", 29: "gb18030"}.get(eci_num, "utf-8")
                continue
            if mode == 3:  # Structured Append header
                read_int(8)
                continue
            if mode in (5, 9):  # FNC1
                if mode == 9:
                    read_int(8)
                continue
            cnt_bits = _char_count_bits(mode, version)
            if cnt_bits == 0:
                return None
            cnt = read_int(cnt_bits)
            if mode == 1:  # Numeric
                buf = []
                while cnt >= 3:
                    val = read_int(10)
                    buf.append(f"{val:03d}")
                    cnt -= 3
                if cnt == 2:
                    buf.append(f"{read_int(7):02d}")
                elif cnt == 1:
                    buf.append(f"{read_int(4):01d}")
                out_chunks.append("".join(buf).encode("ascii"))
            elif mode == 2:  # Alphanumeric
                buf = []
                while cnt >= 2:
                    val = read_int(11)
                    buf.append(_ALNUM_CHARS[val // 45] + _ALNUM_CHARS[val % 45])
                    cnt -= 2
                if cnt == 1:
                    buf.append(_ALNUM_CHARS[read_int(6)])
                out_chunks.append("".join(buf).encode("ascii"))
            elif mode == 4:  # Byte
                raw = bytearray(read_int(8) for _ in range(cnt))
                out_chunks.append(bytes(raw))
            elif mode == 8:  # Kanji
                raw = bytearray()
                for _ in range(cnt):
                    val = read_int(13)
                    assembled = ((val // 0xC0) << 8) | (val % 0xC0)
                    assembled += 0x8140 if assembled < 0x1F00 else 0xC140
                    raw.extend([(assembled >> 8) & 0xFF, assembled & 0xFF])
                out_chunks.append(bytes(raw).decode("shift_jis", "replace").encode("utf-8"))
            else:
                return None
    except ValueError:
        if not out_chunks:
            return None

    joined = b"".join(out_chunks)
    if not joined:
        return None
    for enc in (eci_encoding, "utf-8", "gb18030", "latin-1"):
        try:
            text = joined.decode(enc)
            if text:
                return text
        except UnicodeDecodeError:
            continue
    return joined.decode("utf-8", "replace")


def _binarize_otsu_and_adaptive(gray: bytearray, w: int, h: int) -> tuple[bytearray, bytearray]:
    """Return both global Otsu binary map and local integral-threshold binary map (1=black, 0=white)."""
    n = w * h
    hist = [0] * 256
    for px in gray:
        hist[px] += 1
    total_sum = sum(i * hist[i] for i in range(256))
    sum_b = 0
    w_b = 0
    best_var = -1.0
    otsu_thresh = 128
    for t in range(256):
        w_b += hist[t]
        if w_b == 0:
            continue
        w_f = n - w_b
        if w_f == 0:
            break
        sum_b += t * hist[t]
        m_b = sum_b / w_b
        m_f = (total_sum - sum_b) / w_f
        var_between = w_b * w_f * (m_b - m_f) ** 2
        if var_between > best_var:
            best_var = var_between
            otsu_thresh = t

    otsu_bin = bytearray(1 if px <= otsu_thresh else 0 for px in gray)

    # Integral image for fast adaptive threshold (helps screenshots with gradients/shadows)
    stride = w + 1
    integ = [0] * (stride * (h + 1))
    for y in range(h):
        row_acc = 0
        g_off = y * w
        i_off = (y + 1) * stride
        prev_off = y * stride
        for x in range(w):
            row_acc += gray[g_off + x]
            integ[i_off + x + 1] = integ[prev_off + x + 1] + row_acc

    radius = max(8, min(w, h) // 16)
    adap_bin = bytearray(n)
    for y in range(h):
        y0 = max(0, y - radius)
        y1 = min(h, y + radius + 1)
        off0 = y0 * stride
        off1 = y1 * stride
        row_off = y * w
        dy = y1 - y0
        for x in range(w):
            x0 = max(0, x - radius)
            x1 = min(w, x + radius + 1)
            area = dy * (x1 - x0)
            s = integ[off1 + x1] - integ[off0 + x1] - integ[off1 + x0] + integ[off0 + x0]
            if gray[row_off + x] * area < s * 0.90:
                adap_bin[row_off + x] = 1
    return otsu_bin, adap_bin


def _match_11311(counts: list[int]) -> float | None:
    """Return total width if 5 consecutive run lengths match 1:1:3:1:1 QR finder proportions."""
    total = sum(counts)
    if total < 7:
        return None
    mod = total / 7.0
    max_var = mod * 0.55
    if (
        abs(counts[0] - mod) <= max_var
        and abs(counts[1] - mod) <= max_var
        and abs(counts[2] - 3.0 * mod) <= 3.0 * max_var
        and abs(counts[3] - mod) <= max_var
        and abs(counts[4] - mod) <= max_var
    ):
        return mod
    return None


def _check_vertical_finder(bmap: bytearray, w: int, h: int, cx: int, cy: int, max_half: int, orig_mod: float) -> tuple[float, float] | None:
    """Confirm 1:1:3:1:1 finder cross vertically through (cx, cy) and return (cy_refined, mod_y)."""
    start_color = bmap[cy * w + cx]
    if start_color != 1:
        return None
    # Count central black run up and down
    up = cy
    while up > 0 and bmap[(up - 1) * w + cx] == 1 and cy - up < max_half:
        up -= 1
    down = cy
    while down + 1 < h and bmap[(down + 1) * w + cx] == 1 and down - cy < max_half:
        down += 1
    c2 = down - up + 1

    # White above
    y = up - 1
    c1 = 0
    while y >= 0 and bmap[y * w + cx] == 0 and c1 < max_half:
        c1 += 1
        y -= 1
    # Black top
    c0 = 0
    while y >= 0 and bmap[y * w + cx] == 1 and c0 < max_half:
        c0 += 1
        y -= 1

    # White below
    y = down + 1
    c3 = 0
    while y < h and bmap[y * w + cx] == 0 and c3 < max_half:
        c3 += 1
        y += 1
    # Black bottom
    c4 = 0
    while y < h and bmap[y * w + cx] == 1 and c4 < max_half:
        c4 += 1
        y += 1

    if min(c0, c1, c2, c3, c4) <= 0:
        return None
    mod_y = _match_11311([c0, c1, c2, c3, c4])
    if mod_y is None or abs(mod_y - orig_mod) > max(1.5, orig_mod * 0.45):
        return None
    return ((up + down) * 0.5 + 0.5, mod_y)


def _check_diagonal_finder(bmap: bytearray, w: int, h: int, cx_f: float, cy_f: float, mod: float) -> bool:
    """Confirm 1:1:3:1:1 finder cross along 45-deg diagonals to filter out 1D data coincidences."""
    for sx, sy in ((1, 1), (1, -1)):
        counts = [0, 0, 1, 0, 0]
        step_x = sx * 0.7071
        step_y = sy * 0.7071
        max_len = int(mod * 6.0) + 4
        # Walk backwards and forwards from center in 1-pixel increments along diagonal
        neg_b = 0
        for d in range(1, max_len):
            px = int(cx_f - d * step_x)
            py = int(cy_f - d * step_y)
            if not (0 <= px < w and 0 <= py < h) or bmap[py * w + px] != 1:
                break
            neg_b += 1
        pos_b = 0
        for d in range(1, max_len):
            px = int(cx_f + d * step_x)
            py = int(cy_f + d * step_y)
            if not (0 <= px < w and 0 <= py < h) or bmap[py * w + px] != 1:
                break
            pos_b += 1
        counts[2] = 1 + neg_b + pos_b
        # Check outer white ring at ~2*mod and black frame at ~3*mod on both sides of this diagonal
        ok = True
        for sign in (-1, 1):
            dist = (neg_b if sign < 0 else pos_b) + max(1.5, mod * 0.6)
            w_px = int(cx_f + sign * dist * step_x)
            w_py = int(cy_f + sign * dist * step_y)
            if not (0 <= w_px < w and 0 <= w_py < h) or bmap[w_py * w + w_px] != 0:
                ok = False
                break
        if not ok or counts[2] < max(2, int(mod * 1.4)):
            return False
    return True


def _find_finders(bmap: bytearray, w: int, h: int) -> list[tuple[float, float, float]]:
    """Locate clustered QR finder pattern centers as (x, y, module_size) ranked by hit support."""
    step = 1 if min(w, h) <= 450 else 2
    candidates: list[list[float]] = []  # [sum_x, sum_y, sum_mod, count]
    for y in range(2, h - 2, step):
        row_off = y * w
        state_len = [0, 0, 0, 0, 0]
        cur_state = 0
        x = 0
        while x < w:
            val = bmap[row_off + x]
            run = 1
            while x + run < w and bmap[row_off + x + run] == val:
                run += 1
            if val == 1:
                if cur_state in (0, 2, 4):
                    state_len[cur_state] += run
                else:
                    cur_state += 1
                    state_len[cur_state] = run
            else:
                if cur_state == 0:
                    if state_len[0] > 0:
                        cur_state = 1
                        state_len[1] = run
                elif cur_state in (1, 3):
                    state_len[cur_state] += run
                elif cur_state == 2:
                    cur_state = 3
                    state_len[3] = run
                elif cur_state == 4:
                    mod = _match_11311(state_len)
                    if mod is not None:
                        cx_f = x - state_len[4] - state_len[3] - state_len[2] * 0.5
                        cx = int(cx_f)
                        if 0 <= cx < w:
                            vert = _check_vertical_finder(bmap, w, h, cx, y, int(mod * 5) + 4, mod)
                            if vert is not None:
                                cy_f, mod_y = vert
                                est_mod = (mod + mod_y) * 0.5
                                if _check_diagonal_finder(bmap, w, h, cx_f, cy_f, est_mod):
                                    placed = False
                                    for c in candidates:
                                        mx, my, mm = c[0] / c[3], c[1] / c[3], c[2] / c[3]
                                        if (
                                            abs(cx_f - mx) <= max(4.0, mm * 1.4)
                                            and abs(cy_f - my) <= max(4.0, mm * 1.4)
                                            and abs(est_mod - mm) <= max(1.0, mm * 0.25)
                                        ):
                                            c[0] += cx_f
                                            c[1] += cy_f
                                            c[2] += est_mod
                                            c[3] += 1.0
                                            placed = True
                                            break
                                    if not placed:
                                        candidates.append([cx_f, cy_f, est_mod, 1.0])
                    state_len = [state_len[2], state_len[3], state_len[4], run, 0]
                    cur_state = 3
            x += run

    ranked = sorted(
        (c for c in candidates if c[3] >= 2.0),
        key=lambda item: -item[3],
    )
    return [(c[0] / c[3], c[1] / c[3], c[2] / c[3]) for c in ranked]


def _solve_homography(src_pts: list[tuple[float, float]], dst_pts: list[tuple[float, float]]) -> list[float] | None:
    """Solve 8x8 linear system mapping (u, v) module centers to (x, y) pixel coords."""
    A = []
    B = []
    for (u, v), (x, y) in zip(src_pts, dst_pts):
        A.append([u, v, 1.0, 0.0, 0.0, 0.0, -x * u, -x * v])
        B.append(x)
        A.append([0.0, 0.0, 0.0, u, v, 1.0, -y * u, -y * v])
        B.append(y)
    m = 8
    for i in range(m):
        piv = max(range(i, m), key=lambda r: abs(A[r][i]))
        if abs(A[piv][i]) < 1e-9:
            return None
        A[i], A[piv] = A[piv], A[i]
        B[i], B[piv] = B[piv], B[i]
        inv = 1.0 / A[i][i]
        for j in range(i, m):
            A[i][j] *= inv
        B[i] *= inv
        for r in range(m):
            if r != i and abs(A[r][i]) > 1e-12:
                f = A[r][i]
                for j in range(i, m):
                    A[r][j] -= f * A[i][j]
                B[r] -= f * B[i]
    return B


def _sample_triad(
    bmap: bytearray,
    w: int,
    h: int,
    p_a: tuple[float, float, float],
    p_b: tuple[float, float, float],
    p_c: tuple[float, float, float],
) -> list[str]:
    """Try ordering 3 finder centers into (TL, TR, BL), sample grid, and decode QR payload."""
    pts = [p_a, p_b, p_c]
    # Find the corner forming closest to 90 degrees with two similar legs
    best_corner = None
    best_score = 1e9
    for i in range(3):
        p0 = pts[i]
        p1, p2 = pts[(i + 1) % 3], pts[(i + 2) % 3]
        vx1, vy1 = p1[0] - p0[0], p1[1] - p0[1]
        vx2, vy2 = p2[0] - p0[0], p2[1] - p0[1]
        l1 = math.hypot(vx1, vy1)
        l2 = math.hypot(vx2, vy2)
        if l1 < 10 or l2 < 10:
            continue
        ratio = max(l1, l2) / min(l1, l2)
        cos_ang = abs((vx1 * vx2 + vy1 * vy2) / (l1 * l2))
        score = cos_ang + abs(ratio - 1.0) * 1.5
        if ratio <= 1.35 and cos_ang <= 0.35 and score < best_score:
            best_score = score
            best_corner = (p0, p1, p2)
    if best_corner is None:
        return []

    tl, p1, p2 = best_corner
    # In standard orientation (x right, y down), cross product (TR - TL) x (BL - TL) > 0
    cross = (p1[0] - tl[0]) * (p2[1] - tl[1]) - (p1[1] - tl[1]) * (p2[0] - tl[0])
    tr, bl = (p1, p2) if cross > 0 else (p2, p1)

    mod_est = (tl[2] + tr[2] + bl[2]) / 3.0
    if mod_est < 0.8:
        return []
    dist_x = math.hypot(tr[0] - tl[0], tr[1] - tl[1])
    dist_y = math.hypot(bl[0] - tl[0], bl[1] - tl[1])
    dim_raw = (((dist_x + dist_y) * 0.5) / mod_est) + 7.0
    n_approx = round((dim_raw - 21.0) / 4.0) * 4 + 21

    results: list[str] = []
    # Try candidate dimensions around estimated N (step 4) to tolerate slight module-size estimation noise
    cand_dims = sorted(
        {max(21, min(177, n_approx + delta)) for delta in (0, -4, 4, -8, 8)},
        key=lambda d: abs(d - dim_raw),
    )
    for n in cand_dims:
        if (n - 21) % 4 != 0:
            continue

        # For version >= 2 look for bottom-right alignment center near affine estimate
        br_est_x = tr[0] - tl[0] + bl[0]
        br_est_y = tr[1] - tl[1] + bl[1]
        # Scale inward from (n-3.5, n-3.5) toward (n-6.5, n-6.5) along finder-span units
        ux = (tr[0] - tl[0]) / (n - 7.0)
        uy = (tr[1] - tl[1]) / (n - 7.0)
        vx = (bl[0] - tl[0]) / (n - 7.0)
        vy = (bl[1] - tl[1]) / (n - 7.0)
        ap_x = tl[0] + ux * (n - 10.0) + vx * (n - 10.0)
        ap_y = tl[1] + uy * (n - 10.0) + vy * (n - 10.0)

        h_coeffs = None
        if n >= 25:
            # Search small 4-module radius around predicted alignment center for compact black core surrounded by white
            best_ap = None
            rad = max(4, int(mod_est * 3.5))
            ix0, iy0 = int(round(ap_x)), int(round(ap_y))
            best_ap_dist = 1e9
            for ay in range(max(2, iy0 - rad), min(h - 2, iy0 + rad + 1)):
                for ax in range(max(2, ix0 - rad), min(w - 2, ix0 + rad + 1)):
                    if bmap[ay * w + ax] == 1:
                        # Check 1-module white ring +-round(1.5*mod) on 4 cardinals and 2-module black frame
                        step_m = max(1, int(round(1.4 * mod_est)))
                        if (
                            0 <= ax - step_m and ax + step_m < w and 0 <= ay - step_m and ay + step_m < h
                            and bmap[ay * w + (ax - step_m)] == 0
                            and bmap[ay * w + (ax + step_m)] == 0
                            and bmap[(ay - step_m) * w + ax] == 0
                            and bmap[(ay + step_m) * w + ax] == 0
                        ):
                            d2 = (ax - ap_x) ** 2 + (ay - ap_y) ** 2
                            if d2 < best_ap_dist:
                                best_ap_dist = d2
                                best_ap = (float(ax) + 0.5, float(ay) + 0.5)
            if best_ap is not None:
                h_coeffs = _solve_homography(
                    [(3.5, 3.5), (n - 3.5, 3.5), (3.5, n - 3.5), (n - 6.5, n - 6.5)],
                    [(tl[0], tl[1]), (tr[0], tr[1]), (bl[0], bl[1]), best_ap],
                )

        if h_coeffs is None:
            # Affine matrix using inferred BR corner at (n-3.5, n-3.5)
            h_coeffs = _solve_homography(
                [(3.5, 3.5), (n - 3.5, 3.5), (3.5, n - 3.5), (n - 3.5, n - 3.5)],
                [(tl[0], tl[1]), (tr[0], tr[1]), (bl[0], bl[1]), (br_est_x, br_est_y)],
            )
        if h_coeffs is None:
            continue

        a0, a1, a2, a3, a4, a5, a6, a7 = h_coeffs
        matrix = [[0] * n for _ in range(n)]
        out_of_bounds = 0
        for r in range(n):
            mv = r + 0.5
            for c in range(n):
                mu = c + 0.5
                denom = a6 * mu + a7 * mv + 1.0
                if abs(denom) < 1e-6:
                    continue
                px = int((a0 * mu + a1 * mv + a2) / denom)
                py = int((a3 * mu + a4 * mv + a5) / denom)
                if 0 <= px < w and 0 <= py < h:
                    matrix[r][c] = bmap[py * w + px]
                else:
                    out_of_bounds += 1
        if out_of_bounds > n * n // 5:
            continue
        decoded = _extract_matrix_payload(matrix)
        if decoded:
            results.append(decoded)
            break
    return results


def _decode_binary_map(bmap: bytearray, w: int, h: int) -> list[str]:
    finders = _find_finders(bmap, w, h)
    if len(finders) < 3:
        return []
    top = finders[: min(12, len(finders))]
    out: list[str] = []
    seen_texts: set[str] = set()
    m = len(top)
    for i in range(m):
        for j in range(i + 1, m):
            for k in range(j + 1, m):
                # Quick module size consistency check before sampling
                mods = (top[i][2], top[j][2], top[k][2])
                if max(mods) > min(mods) * 1.65:
                    continue
                for val in _sample_triad(bmap, w, h, top[i], top[j], top[k]):
                    if val and val not in seen_texts:
                        seen_texts.add(val)
                        out.append(val)
    return out


def _qimage_to_gray_bytes(image: QImage) -> tuple[bytearray, int, int]:
    img = image
    w, h = img.width(), img.height()
    if w <= 0 or h <= 0:
        return bytearray(), 0, 0
    if max(w, h) > 1280:
        img = img.scaled(1280, 1280, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        w, h = img.width(), img.height()
    # Small pixel-exact QR PNGs (< 120px wide) decode much more cleanly at 3x nearest scaling
    elif min(w, h) < 120:
        img = img.scaled(w * 3, h * 3, Qt.KeepAspectRatio, Qt.FastTransformation)
        w, h = img.width(), img.height()
    # Composite transparent background onto white before converting to grayscale
    if img.hasAlphaChannel():
        canvas = QImage(w, h, QImage.Format_RGB32)
        canvas.fill(Qt.white)
        painter = QPainter(canvas)
        painter.drawImage(0, 0, img)
        painter.end()
        gray_img = canvas.convertToFormat(QImage.Format_Grayscale8)
    else:
        gray_img = img.convertToFormat(QImage.Format_Grayscale8)
    bpl = gray_img.bytesPerLine()
    raw = bytes(gray_img.constBits())
    if bpl == w:
        return bytearray(raw[: w * h]), w, h
    out = bytearray(w * h)
    for y in range(h):
        src_off = y * bpl
        out[y * w : (y + 1) * w] = raw[src_off : src_off + w]
    return out, w, h


def decode_qr_image(source: str | Path | bytes | QImage) -> tuple[str, ...]:
    """Decode one or more QR payloads offline from a QImage, raw image bytes, or local image file."""
    img: QImage | None = None
    if isinstance(source, QImage):
        img = source
    elif isinstance(source, (bytes, bytearray)):
        candidate = QImage()
        if candidate.loadFromData(bytes(source)):
            img = candidate
    elif isinstance(source, (str, Path)):
        p = Path(source)
        if p.is_file():
            candidate = QImage(str(p))
            if not candidate.isNull():
                img = candidate
    if img is None or img.isNull():
        return ()

    gray, w, h = _qimage_to_gray_bytes(img)
    if not gray:
        return ()
    otsu_bin, adap_bin = _binarize_otsu_and_adaptive(gray, w, h)
    for cand_map in (otsu_bin, adap_bin):
        found = _decode_binary_map(cand_map, w, h)
        if found:
            return tuple(found)
    # Inverted fallback (dark-mode share cards / light-on-dark QR)
    for cand_map in (otsu_bin, adap_bin):
        inv = bytearray(1 - b for b in cand_map)
        found = _decode_binary_map(inv, w, h)
        if found:
            return tuple(found)
    return ()


def is_image_file(path: str | Path) -> bool:
    return Path(path).suffix.lower() in IMAGE_EXTENSIONS


def extract_qr_payloads_from_files(paths: Iterable[str | Path]) -> tuple[str, ...]:
    """Offline-scan a list of image paths and return unique decoded QR texts."""
    seen: list[str] = []
    for p in paths:
        if not is_image_file(p):
            continue
        for val in decode_qr_image(p):
            if val not in seen:
                seen.append(val)
    return tuple(seen)
