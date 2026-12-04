"""Colour distance and contrast for the platform-colour rules of the tests (v0.18, contract C1).

Written from the published formulas, no outside code:

* :func:`lab`: an sRGB ``#rrggbb`` colour as CIE L*a*b* (D65 white).
* :func:`delta_e`: CIEDE2000 (Sharma, Wu, Dalal 2005; kL = kC = kH = 1) of two colours, or of two Lab triples
  (:func:`delta_e_lab`).
* :func:`contrast`: the WCAG 2 contrast ratio of two colours (1 … 21).

The rule (tests/test_contracts_v018_platforms.py, and the theme tests that check the platform colours): every pair of
platform colours that a platform added since v0.17 is part of differs by ΔE00 >= :data:`MIN_DELTA_E` in both themes,
and such a platform's colour reads on the window and on a card (:data:`MIN_CONTRAST`).
"""
from __future__ import annotations

import math

MIN_DELTA_E = 14.0
MIN_CONTRAST = 4.5
_WHITE = (0.95047, 1.0, 1.08883)          # D65


def _channels(hex_colour: str) -> tuple[float, float, float]:
    s = str(hex_colour).strip().lstrip("#")
    if len(s) != 6:
        raise ValueError(f"not a #rrggbb colour: {hex_colour!r}")
    return tuple(int(s[i:i + 2], 16) / 255 for i in (0, 2, 4))


def _linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def lab(hex_colour: str) -> tuple[float, float, float]:
    r, g, b = (_linear(c) for c in _channels(hex_colour))
    x = 0.4124564 * r + 0.3575761 * g + 0.1804375 * b
    y = 0.2126729 * r + 0.7151522 * g + 0.0721750 * b
    z = 0.0193339 * r + 0.1191920 * g + 0.9503041 * b

    def f(t: float) -> float:
        return t ** (1 / 3) if t > (6 / 29) ** 3 else t / (3 * (6 / 29) ** 2) + 4 / 29

    fx, fy, fz = (f(v / w) for v, w in zip((x, y, z), _WHITE, strict=True))
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def delta_e_lab(lab1, lab2) -> float:
    """CIEDE2000 of two L*a*b* triples."""
    l1, a1, b1 = lab1
    l2, a2, b2 = lab2
    c_bar = (math.hypot(a1, b1) + math.hypot(a2, b2)) / 2
    g = 0.5 * (1 - math.sqrt(c_bar ** 7 / (c_bar ** 7 + 25 ** 7)))
    a1p, a2p = (1 + g) * a1, (1 + g) * a2
    c1p, c2p = math.hypot(a1p, b1), math.hypot(a2p, b2)

    def hue(b: float, ap: float) -> float:
        return 0.0 if b == 0 and ap == 0 else math.degrees(math.atan2(b, ap)) % 360

    h1p, h2p = hue(b1, a1p), hue(b2, a2p)
    d_l = l2 - l1
    d_c = c2p - c1p
    if c1p * c2p == 0:
        dh = 0.0
    elif abs(h2p - h1p) <= 180:
        dh = h2p - h1p
    elif h2p - h1p > 180:
        dh = h2p - h1p - 360
    else:
        dh = h2p - h1p + 360
    d_h = 2 * math.sqrt(c1p * c2p) * math.sin(math.radians(dh) / 2)
    l_bar = (l1 + l2) / 2
    cp_bar = (c1p + c2p) / 2
    if c1p * c2p == 0:
        h_bar = h1p + h2p
    elif abs(h1p - h2p) <= 180:
        h_bar = (h1p + h2p) / 2
    elif h1p + h2p < 360:
        h_bar = (h1p + h2p + 360) / 2
    else:
        h_bar = (h1p + h2p - 360) / 2
    t = (1 - 0.17 * math.cos(math.radians(h_bar - 30)) + 0.24 * math.cos(math.radians(2 * h_bar))
         + 0.32 * math.cos(math.radians(3 * h_bar + 6)) - 0.20 * math.cos(math.radians(4 * h_bar - 63)))
    d_theta = 30 * math.exp(-(((h_bar - 275) / 25) ** 2))
    r_c = 2 * math.sqrt(cp_bar ** 7 / (cp_bar ** 7 + 25 ** 7))
    s_l = 1 + 0.015 * (l_bar - 50) ** 2 / math.sqrt(20 + (l_bar - 50) ** 2)
    s_c = 1 + 0.045 * cp_bar
    s_h = 1 + 0.015 * cp_bar * t
    r_t = -math.sin(math.radians(2 * d_theta)) * r_c
    return math.sqrt((d_l / s_l) ** 2 + (d_c / s_c) ** 2 + (d_h / s_h) ** 2 + r_t * (d_c / s_c) * (d_h / s_h))


def delta_e(hex_a: str, hex_b: str) -> float:
    """CIEDE2000 of two ``#rrggbb`` colours."""
    return delta_e_lab(lab(hex_a), lab(hex_b))


def luminance(hex_colour: str) -> float:
    """The WCAG 2 relative luminance (0 … 1)."""
    r, g, b = (_linear(c) for c in _channels(hex_colour))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(hex_a: str, hex_b: str) -> float:
    la, lb = luminance(hex_a), luminance(hex_b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)
