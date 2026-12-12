"""Intelligent multi-line share-link & password extraction and obfuscation restoration (pure, no Qt/network)."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import re

from . import router
from ..engines.netdisk import pwd_from_query, text_pwd, text_unpack_pwd

_NETDISK_PLATFORMS: frozenset[str] = frozenset({
    "lanzou", "ctfile", "quark", "uc", "baidu", "pan123", "aliyun", "xunlei",
    "cloud189", "cloud139", "pikpak", "gofile", "pixeldrain", "mediafire", "gdrive",
})

_FULLWIDTH_ASCII_TRANS = str.maketrans({chr(c): chr(c - 0xFEE0) for c in range(0xFF01, 0xFF5F)})
_FW_URL_HINT_RE = re.compile(
    r"(?:ｈｔｔｐｓ?|ｐａｎ|ｑｕａｒｋ|ｂａｉｄｕ|ｌａｎｚｏｕ|ａｌｉ|ｃｔｆｉｌｅ|ｘｕｎｌｅｉ|１２３ｐａｎ)[^\s\n\r]+",
    re.I,
)
_CLOUD_DOT_OBFUSCATION_RE = re.compile(
    r"\b((?:pan|drive|fast|www|url\d+|ww[a-z]?|cloud|caiyun|share|mypikpak|mega))\s*(?:点|。|\[dot\]|\(dot\)|\{dot\})\s*"
    r"(baidu|quark|uc|xunlei|xlpan|123pan|123684|123865|lanzou[a-z]?|lanzn|woozooo|ctfile|aliyundrive|alipan|189|139|mypikpak)"
    r"\s*(?:点|。|\[dot\]|\(dot\)|\{dot\})\s*(com|cn|net|nz|org)\b",
    re.I,
)
_ZW_SPLIT_DOMAIN_RE = re.compile(
    r"(https?://[A-Za-z0-9.\-_/]*?)[\u200b\u200c\u200d\u2060\ufeff]+([A-Za-z0-9.\-_/]{2,})"
)
_WRAPPED_SHARE_LINE_RE = re.compile(
    r"(https?://(?:pan\.baidu\.com/s|pan\.quark\.cn/s|drive\.uc\.cn/s|pan\.xunlei\.com/s|"
    r"(?:www\.)?(?:alipan|aliyundrive)\.com/s|(?:www\.)?123(?:pan|684|865|912)\.(?:com|cn)/s|"
    r"[a-z0-9.-]*ctfile\.(?:com|net)/[fd]|[a-z0-9.-]*lanzou[a-z]?\.(?:com|cn))/)\s*\n\s*([A-Za-z0-9_-]{4,64})",
    re.I,
)
_B64_CAND_RE = re.compile(r"(?<![A-Za-z0-9_+/=-])([A-Za-z0-9+/_-]{18,}={0,2})(?![A-Za-z0-9_+/=-])")
_LABELED_HASH_RE = re.compile(
    r"(?:磁力|hash|btih|infohash|种子|特征码)\s*(?:为|是)?\s*[:：=\s]\s*([0-9a-fA-F]{40}|[A-Z2-7]{32})(?![A-Za-z0-9])",
    re.I,
)
_STANDALONE_HEX40_RE = re.compile(
    r"(?<![A-Za-z0-9_/:.?=&%-])([0-9a-fA-F]{40})(?![A-Za-z0-9_/:.?=&%-])"
)
_ED2K_RE = re.compile(r"(?<![0-9A-Za-z])ed2k://\|file\|[^\s<>\"']+\|/", re.I)


@dataclass(frozen=True)
class ExtractedShare:
    url: str
    raw_url: str
    platform: str
    access_code: str = ""
    unpack_password: str = ""
    line_no: int = 1
    text_range: tuple[int, int] | None = None
    excerpt: str = ""
    restored_from: str = ""  # "", "base64", "obfuscated", "infohash"


def deobfuscate_share_text(raw: str) -> str:
    """Safely normalize anti-censorship share obfuscations without altering valid URLs or Chinese prose."""
    text = str(raw or "")
    if not text:
        return ""
    text = _FW_URL_HINT_RE.sub(
        lambda m: m.group(0).translate(_FULLWIDTH_ASCII_TRANS).replace("。", ".").replace("／", "/").replace("：", ":"),
        text,
    )
    text = _CLOUD_DOT_OBFUSCATION_RE.sub(lambda m: f"{m.group(1)}.{m.group(2)}.{m.group(3)}", text)
    # Remove interleaved zero-width characters inside broken netdisk URLs (up to 3 passes)
    for _ in range(3):
        nxt = _ZW_SPLIT_DOMAIN_RE.sub(r"\1\2", text)
        if nxt == text:
            break
        text = nxt
    text = _WRAPPED_SHARE_LINE_RE.sub(r"\1\2", text)
    return text


def _decode_b64_url(token: str) -> str:
    b64 = (token or "").strip()
    if len(b64) < 16 or len(b64) > 2048:
        return ""
    # Skip tokens that look like pure path slugs lacking Base64 URL prefix markers
    prefixes = ("aHR0c", "bWFnbmV0", "dGh1bmRlc", "ZWQy", "Zmxhc2hnZXQ", "cXFkb")  # http, magnet, thunder, ed2k, flashget, qqdl
    if not any(b64.startswith(p) for p in prefixes):
        return ""
    pad = (-len(b64)) % 4
    try:
        raw_bytes = (
            base64.urlsafe_b64decode(b64 + "=" * pad)
            if ("-" in b64 or "_" in b64)
            else base64.b64decode(b64 + "=" * pad, validate=True)
        )
    except Exception:
        return ""
    for enc in ("utf-8", "gb18030"):
        try:
            decoded = raw_bytes.decode(enc).strip()
        except UnicodeDecodeError:
            continue
        low = decoded.lower()
        if low.startswith(("https://", "http://", "magnet:?", "ed2k://")):
            return decoded
        if low.startswith(("thunder://", "flashget://", "qqdl://")):
            unwrapped = router.decode_special_link(decoded)
            return unwrapped or ""
    return ""


def _span_overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(not (end <= a or start >= b) for a, b in spans)


def _line_window_around(lines: list[str], line_idx: int, link_line_indices: set[int]) -> str:
    """Return [prev_if_no_other_link_and_not_prev_link_code, current, next_if_no_other_link, next2_if_code] prose window."""
    parts = [lines[line_idx]]
    if line_idx > 0 and (line_idx - 1) not in link_line_indices:
        prev_ln = lines[line_idx - 1]
        prev_owned_by_earlier_link = (
            (line_idx - 2) in link_line_indices
            and bool(text_pwd(prev_ln) or text_unpack_pwd(prev_ln))
        )
        if not prev_owned_by_earlier_link:
            parts.insert(0, prev_ln)
    if line_idx + 1 < len(lines) and (line_idx + 1) not in link_line_indices:
        parts.append(lines[line_idx + 1])
        if (
            line_idx + 2 < len(lines)
            and (line_idx + 2) not in link_line_indices
            and (text_pwd(lines[line_idx + 2]) or text_unpack_pwd(lines[line_idx + 2]))
        ):
            parts.append(lines[line_idx + 2])
    return "\n".join(parts)


def extract_share_records(raw_text: str) -> tuple[ExtractedShare, ...]:
    """Extract links, decoded Base64/special links, naked InfoHashes, and per-block access/unpack codes."""
    raw = str(raw_text or "")
    if not raw.strip():
        return ()
    norm = deobfuscate_share_text(raw)
    restored_hint = "obfuscated" if norm != raw else ""

    hits: list[tuple[int, int, str, str, str]] = []  # (start, end, target_url, raw_literal, restored_from)
    occupied: list[tuple[int, int]] = []

    offset = 0
    norm_low = norm.lower()
    for url in router.extract_link_occurrences(norm):
        lit = url
        pos = norm.find(lit, offset)
        if pos < 0:
            pos = norm_low.find(lit.lower(), offset)
            if pos >= 0:
                lit = norm[pos : pos + len(lit)]
        if pos < 0 and lit.lower().startswith(("https://", "http://")):
            stripped = lit.split("://", 1)[1]
            pos = norm.find(stripped, offset)
            if pos < 0:
                pos = norm_low.find(stripped.lower(), offset)
            if pos >= 0:
                lit = norm[pos : pos + len(stripped)]
        if pos < 0:
            for m_sp in router.SPECIAL_LINK_RE.finditer(norm, offset):
                dec_sp = router.decode_special_link(m_sp.group(0))
                if not dec_sp:
                    continue
                dec_trim = (
                    router._trim_magnet(dec_sp)
                    if dec_sp.lower().startswith("magnet:?")
                    else router._trim_link(dec_sp)
                )
                if dec_sp == url or dec_trim == url:
                    lit = m_sp.group(0)
                    pos = m_sp.start()
                    break
        if pos >= 0:
            span = (pos, pos + len(lit))
            occupied.append(span)
            offset = pos + len(lit)
            hits.append((span[0], span[1], url, lit, restored_hint))
        else:
            # Preserve cursor line position rather than jumping to end of text
            hits.append((offset, offset, url, url, restored_hint))

    # Decode standalone Base64 URL blocks outside already-matched URLs
    for m_b64 in _B64_CAND_RE.finditer(norm):
        s, e = m_b64.span(1)
        if _span_overlaps(s, e, occupied):
            continue
        dec = _decode_b64_url(m_b64.group(1))
        if dec:
            occupied.append((s, e))
            hits.append((s, e, dec, m_b64.group(1), "base64"))

    # Capture labeled InfoHash (hex40 or base32) or standalone hex40 outside URLs
    for pat in (_LABELED_HASH_RE, _STANDALONE_HEX40_RE):
        for m_h in pat.finditer(norm):
            s, e = m_h.span(1)
            if _span_overlaps(s, e, occupied):
                continue
            token = m_h.group(1)
            # Standalone 40-digit integers (IDs/timestamps) are not BT hashes
            if pat is _STANDALONE_HEX40_RE and (token.isdigit() or token.isalpha()):
                continue
            mag = f"magnet:?xt=urn:btih:{token.lower()}"
            occupied.append((s, e))
            hits.append((s, e, mag, token, "infohash"))

    # Sort hits in source order and compute physical line indices for scoped code lookup
    hits.sort(key=lambda x: x[0])
    lines = norm.splitlines()
    if not lines:
        lines = [norm]
    link_line_indices: set[int] = set()
    line_of_pos: list[int] = []
    for s, _e, _u, _lit, _rf in hits:
        ln_idx = norm.count("\n", 0, min(s, len(norm)))
        link_line_indices.add(ln_idx)
        line_of_pos.append(ln_idx)

    global_unpack = text_unpack_pwd(norm) if len(hits) <= 1 else ""
    global_pwd = text_pwd(norm) if len(hits) <= 1 else ""

    records: list[ExtractedShare] = []
    for (s, e, url, lit, rf), ln_idx in zip(hits, line_of_pos):
        target = router.unwrap_share_url(url)
        route = router.safe_classify(target)
        plat = route.platform.value
        win_text = _line_window_around(lines, min(ln_idx, len(lines) - 1), link_line_indices)
        code = ""
        if plat in _NETDISK_PLATFORMS:
            code = pwd_from_query(target) or pwd_from_query(lit) or text_pwd(lines[min(ln_idx, len(lines) - 1)]) or text_pwd(win_text) or global_pwd
        upwd = text_unpack_pwd(win_text) or global_unpack
        cur_line = lines[min(ln_idx, len(lines) - 1)]
        records.append(
            ExtractedShare(
                url=url,
                raw_url=lit,
                platform=plat,
                access_code=code,
                unpack_password=upwd,
                line_no=ln_idx + 1,
                text_range=(s, e),
                excerpt=win_text or cur_line,
                restored_from=rf,
            )
        )
    return tuple(records)


def extract_ed2k_links(raw_text: str) -> tuple[str, ...]:
    """Extract ed2k:// file links cleanly for reporting or manual handoff."""
    return tuple(dict.fromkeys(_ED2K_RE.findall(str(raw_text or ""))))
