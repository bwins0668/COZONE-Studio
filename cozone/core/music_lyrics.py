"""SSRF-safe synced .lrc lyrics fetcher (LRCLIB / NetEase / QQ Music / Meting) with bounded LRU cache.

Supports:
- Title/artist similarity guard (:func:`_is_lyrics_candidate_match`) and pure-instrumental /
  classical / acoustic-reference skip rules to eliminate false-positive pop lyrics.
- Overseas-friendly fast LRCLIB (``/api/search`` & ``/api/get``), NetEase synced bilingual
  (``lrc`` + ``tlyric``), QQ Music bilingual (``lyric`` + ``trans``), and Meting fallback
  with tight ``2.5s`` timeouts and per-host circuit breakers.
- Zero-position clamped :func:`active_lrc_index` consistent with ``music_library_store``.

All network requests validate public HTTP(S) URLs and never raise; offline or upstream errors
return ``[]`` cleanly.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from collections.abc import Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, wait as futures_wait
from difflib import SequenceMatcher
import html
import json
import math
import re
import threading
import time
from typing import Any, overload
import unicodedata
from urllib.parse import urlencode

import requests
from requests.adapters import HTTPAdapter

from .live_catalog import PublicHTTPURLError, validate_public_http_url
from .media_transport import fetch_metadata
from .music_artwork import _fetch_json_pinned
from .music_library_store import LrcLine, parse_lrc_text
from .qing_music_provider import (
    is_qing_node_tripped,
    record_qing_node_success,
    record_qing_node_timeout,
    trip_qing_node,
)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_MAX_LYRIC_BYTES = 256 * 1024
_CACHE_MAX = 256
_MISS_TTL_S = 120.0
_HIT_TTL_S = 1800.0
_BILINGUAL_TOLERANCE_MS = 150
_DEFAULT_BILINGUAL_TOLERANCE_MS = 350
_DEFAULT_TIMEOUT_S = 2.5
_PER_REQUEST_CAP_S = 2.5
_BILINGUAL_GRACE_S = 0.45
_BILINGUAL_ENRICH_GRACE_S = 1.0
_LYRIC_HOST_COOLDOWN_S = 300.0
_LYRIC_TIMEOUT_THRESHOLD = 2

_DIGITS_RE = re.compile(r"^[0-9]{1,20}$")
_QQ_MID_RE = re.compile(r"^[A-Za-z0-9]{8,32}$")
_JSONP_RE = re.compile(r"^\s*[A-Za-z0-9_$.]+\((.*)\)\s*;?\s*$", re.S)
_PRECISE_LRC_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d+))?\]")
_ENHANCED_WORD_TAG_RE = re.compile(r"<\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?>")
_SEPARATORS_RE = re.compile(r"[\W_]+", re.UNICODE)
_BRACKET_NOISE_RE = re.compile(r"\s*[\(\[（【《][^()\[\]（）【】《》]{1,64}[\)\]）】》]\s*", re.UNICODE)
_EDITION_DASH_SUFFIX_RE = re.compile(
    r"\s+[-–—]\s+(?:"
    r"(?:\d{4}\s+)?(?:remaster(?:ed)?|live|radio\s+edit|single\s+version|album\s+version|"
    r"acoustic|deluxe|bonus|mono|stereo|edit|version|ver\.?|remix|mix|ost|soundtrack)\b.*|"
    r"(?:动画)?电影.*|电视剧.*|游戏.*|主题曲.*|印象曲.*|插曲.*|片尾曲.*|片头曲.*|.*(?:版|现场|录音室)$"
    r")",
    re.IGNORECASE | re.UNICODE,
)
_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:[/,、&+;·|]|\b(?:feat\.?|ft\.?|featuring|with|vs\.?)\b)\s*",
    re.IGNORECASE | re.UNICODE,
)
_PAREN_ALIAS_RE = re.compile(r"[\(\[（【]([^()\[\]（）【】]{1,64})[\)\]）】]", re.UNICODE)
_HANZI_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_ALNUM_RE = re.compile(r"^[a-z0-9]+$")
_HTTP_TRIP_STATUS_RE = re.compile(r"HTTP\s+(403|429|5\d\d)\b", re.IGNORECASE)
_TIMEOUT_ERR_RE = re.compile(
    r"timed?\s*out|timeout|超时|connection\s*(?:refused|reset|aborted|error)|connect\s*failed",
    re.IGNORECASE,
)
_HARD_INSTRUMENTAL_RE = re.compile(
    r"(?:"
    r"纯音乐|纯伴奏|伴奏版?|无人声|钢琴纯音乐|轻音乐|"
    r"校准|扫频|声学参考|参考音频|测试音|粉红噪声|白噪声|"
    r"\bacoustic\s+reference\b|"
    r"\breference\s+(?:tone|wav|track|audio|sweep|signal)\b|"
    r"\b(?:test\s+tone|sine\s+sweep|frequency\s+sweep|pink\s+noise|white\s+noise|audio\s+check)\b|"
    r"\b(?:instrumental|karaoke|off\s*vocal|no\s+vocals?)\b"
    r")",
    re.IGNORECASE | re.UNICODE,
)
_CLASSICAL_INSTRUMENTAL_RE = re.compile(
    r"(?:"
    r"\bsymphony\s*(?:no\.?\s*\d+|#\s*\d+|in\s+[a-g]\b)|\bsymphony\s+no\.|"
    r"\b(?:concerto|sonata|nocturne|prelude|etude|étude|mazurka|polonaise|"
    r"scherzo|adagio|adagietto|allegro|andante|largo|presto|vivace|moderato|"
    r"fugue|toccata|partita|capriccio|overture|string\s+quartet|piano\s+trio|"
    r"cello\s+suite|suite\s+no\.?)\b|"
    r"\b(?:op\.?\s*\d+|bwv\s*\d+|kv\.?\s*\d+|k\.\s*\d+|rv\s*\d+)\b|"
    r"交响曲|协奏曲|奏鸣曲|练习曲|前奏曲|赋格|弦乐四重奏|钢琴三重奏|大提琴组曲|管弦乐组曲"
    r")",
    re.IGNORECASE | re.UNICODE,
)
_PLACEHOLDER_INSTRUMENTAL_LYRIC_RE = re.compile(
    r"^(?:纯音乐[，,、\s]*(?:请|敬请)?欣赏|此歌曲为没有填词的纯音乐.*|没有歌词|暂无歌词|pure\s+music|instrumental(?:\s+only)?)$",
    re.IGNORECASE | re.UNICODE,
)
_PLATFORM_SOURCES = frozenset({"wy", "qq", "kw", "kg"})
_LRCLIB_DURATION_TOLERANCE_S = 5.0

_METING_ENDPOINTS = (
    "https://api.qijieya.cn/meting/",
    "https://api.i-meto.com/meting/api",
    "https://api.injahow.cn/meting/",
)

_CACHE_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple[str, ...], tuple[float, tuple[LrcLine, ...]]] = OrderedDict()


def clear_lyrics_cache() -> None:
    """Clear the in-memory bounded LRU lyrics cache."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _cache_get(key: tuple[str, ...]) -> list[LrcLine] | None:
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is None:
            return None
        expires_at, lines = entry
        if expires_at <= now:
            _CACHE.pop(key, None)
            return None
        _CACHE.move_to_end(key)
        return list(lines)


def _cache_put(key: tuple[str, ...], lines: list[LrcLine]) -> None:
    ttl = _HIT_TTL_S if lines else _MISS_TTL_S
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic() + ttl, tuple(lines))
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)


def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _make_proxy_session(proxy: str) -> requests.Session:
    sess = requests.Session()
    sess.trust_env = False
    sess.proxies = {"http": proxy, "https": proxy}
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    return sess


def _record_lyric_host_error(url: str, exc: BaseException) -> None:
    """Update per-host circuit breakers on HTTP 403/429/5xx or network timeouts (never on 404/SSRF)."""
    if isinstance(exc, (PublicHTTPURLError, AssertionError)):
        return
    msg = str(exc)
    if _HTTP_TRIP_STATUS_RE.search(msg):
        trip_qing_node(url, cooldown_s=_LYRIC_HOST_COOLDOWN_S)
        return
    if isinstance(exc, (TimeoutError, requests.exceptions.Timeout, requests.exceptions.ConnectionError)) or _TIMEOUT_ERR_RE.search(msg):
        record_qing_node_timeout(
            url,
            threshold=_LYRIC_TIMEOUT_THRESHOLD,
            cooldown_s=_LYRIC_HOST_COOLDOWN_S,
        )


def _fetch_lrc_plain_safe(
    url: str,
    *,
    referer: str,
    deadline: float,
    cap_s: float = 2.0,
    proxy: str | None = None,
) -> str:
    try:
        validated = validate_public_http_url(url, resolve_dns=False)
    except PublicHTTPURLError:
        return ""
    if is_qing_node_tripped(validated):
        return ""
    rem = _remaining(deadline)
    if rem <= 0.12:
        return ""
    budget = min(rem, cap_s, _PER_REQUEST_CAP_S)
    clean_proxy = str(proxy or "").strip() or None
    if clean_proxy:
        headers = {"User-Agent": _UA}
        if referer:
            headers["Referer"] = referer
        sess = _make_proxy_session(clean_proxy)
        try:
            with sess.get(
                validated,
                headers=headers,
                stream=True,
                timeout=(min(budget, 2.0), budget),
                allow_redirects=False,
            ) as resp:
                if resp.status_code != 200:
                    if resp.status_code in (403, 429) or 500 <= resp.status_code < 600:
                        trip_qing_node(validated, cooldown_s=_LYRIC_HOST_COOLDOWN_S)
                    return ""
                record_qing_node_success(validated)
                buf = bytearray()
                for chunk in resp.iter_content(chunk_size=16 * 1024):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > _MAX_LYRIC_BYTES:
                        del buf[_MAX_LYRIC_BYTES:]
                        break
                    if _remaining(deadline) <= 0.0:
                        break
                if not buf:
                    return ""
                return bytes(buf).decode("utf-8-sig", errors="replace").strip()
        except Exception as exc:
            _record_lyric_host_error(validated, exc)
            return ""
        finally:
            sess.close()
    try:
        resp = fetch_metadata(
            validated,
            referer=referer,
            timeout=budget,
            io_timeout=budget,
            max_bytes=_MAX_LYRIC_BYTES,
            user_agent=_UA,
        )
    except Exception as exc:
        _record_lyric_host_error(validated, exc)
        return ""
    status = getattr(resp, "status", 0)
    if status != 200:
        if status in (403, 429) or 500 <= int(status) < 600:
            trip_qing_node(validated, cooldown_s=_LYRIC_HOST_COOLDOWN_S)
        return ""
    record_qing_node_success(validated)
    body = getattr(resp, "body", b"") or b""
    if not isinstance(body, (bytes, bytearray)) or not body:
        return ""
    try:
        return bytes(body).decode("utf-8-sig", errors="replace").strip()
    except Exception:
        return ""


def _fetch_json_safe(
    url: str,
    *,
    referer: str,
    deadline: float,
    cap_s: float = 2.0,
    proxy: str | None = None,
) -> dict | list | None:
    text = _fetch_lrc_plain_safe(url, referer=referer, deadline=deadline, cap_s=cap_s, proxy=proxy)
    if not text:
        return None
    if not text.startswith(("{", "[")):
        m = _JSONP_RE.match(text)
        if m:
            text = m.group(1).strip()
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, (dict, list)) else None


def _decode_maybe_base64_lrc(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "[" in text and "]" in text:
        return html.unescape(text)
    try:
        decoded = base64.b64decode(text, validate=False).decode("utf-8", errors="replace")
        if "[" in decoded and "]" in decoded:
            return html.unescape(decoded)
    except Exception:
        pass
    return html.unescape(text)


def _parse_precise_lrc_lines(raw: str) -> list[LrcLine]:
    """Parse LRC text with millisecond-precise ``[mm:ss.xxx]`` validation.

    Gracefully skips malformed timestamps (e.g. seconds >= 60, negative values,
    non-numeric tags, unclosed brackets, metadata headers, and blank lines).
    Supports multi-timestamp lines, NetEase/QQ HTML entities, and enhanced word tags.
    """
    if not isinstance(raw, str) or not raw.strip():
        return []
    decoded = _decode_maybe_base64_lrc(raw)
    if not decoded:
        return []

    entries: list[LrcLine] = []
    for raw_line in decoded.splitlines():
        matches = list(_PRECISE_LRC_TAG_RE.finditer(raw_line))
        if not matches:
            continue
        valid_times: list[int] = []
        for match in matches:
            mins = int(match.group(1))
            secs = int(match.group(2))
            if mins < 0 or secs < 0 or secs >= 60:
                continue
            frac = match.group(3)
            if not frac:
                ms = 0
            elif len(frac) == 1:
                ms = int(frac) * 100
            elif len(frac) == 2:
                ms = int(frac) * 10
            else:
                ms = int(frac[:3])
            valid_times.append((mins * 60 + secs) * 1000 + ms)
        if not valid_times:
            continue
        lyric = _PRECISE_LRC_TAG_RE.sub("", raw_line)
        lyric = _clean_enhanced_word_tags(lyric)
        if not lyric:
            continue
        for time_ms in valid_times:
            entries.append(LrcLine(time_ms=time_ms, text=lyric))

    entries.sort(key=lambda item: item.time_ms)
    return entries


def _align_bilingual_lines(
    main_lines: Sequence[LrcLine],
    trans_lines: Sequence[LrcLine],
    *,
    tolerance_ms: int,
) -> list[tuple[int, str, str]]:
    """Align original and translated LRC entries via exact match then closest-pair tolerance."""
    clean_main: list[LrcLine] = []
    for item in main_lines:
        txt = str(getattr(item, "text", "") or "").strip()
        if not txt:
            continue
        clean_main.append(LrcLine(time_ms=int(item.time_ms), text=txt))
    if not clean_main:
        return []

    clean_trans: list[LrcLine] = []
    for item in trans_lines:
        txt = str(getattr(item, "text", "") or "").strip()
        if not txt or txt in ("//", "/", "-"):
            continue
        clean_trans.append(LrcLine(time_ms=int(item.time_ms), text=txt))
    if not clean_trans:
        return [(line.time_ms, line.text, "") for line in clean_main]

    eff_tol = max(0, int(tolerance_ms))
    exact_buckets: dict[int, list[int]] = {}
    exact_fallback: dict[int, str] = {}
    for t_idx, cand in enumerate(clean_trans):
        exact_buckets.setdefault(cand.time_ms, []).append(t_idx)
        exact_fallback.setdefault(cand.time_ms, cand.text)

    matched: dict[int, str] = {}
    used_trans: set[int] = set()

    # Pass 1: exact millisecond timestamp matches take priority and reserve their translation line.
    for m_idx, line in enumerate(clean_main):
        bucket = exact_buckets.get(line.time_ms)
        if bucket:
            t_idx = bucket.pop(0)
            used_trans.add(t_idx)
            matched[m_idx] = clean_trans[t_idx].text
        elif line.time_ms in exact_fallback:
            matched[m_idx] = exact_fallback[line.time_ms]

    # Pass 2: optimal closest-pair matching within tolerance_ms for remaining unmatched lines.
    if eff_tol > 0 and len(matched) < len(clean_main) and len(used_trans) < len(clean_trans):
        candidates: list[tuple[int, int, int]] = []
        for m_idx, line in enumerate(clean_main):
            if m_idx in matched:
                continue
            for t_idx, cand in enumerate(clean_trans):
                if t_idx in used_trans:
                    continue
                diff = abs(cand.time_ms - line.time_ms)
                if diff <= eff_tol:
                    candidates.append((diff, m_idx, t_idx))
        candidates.sort()
        for _diff, m_idx, t_idx in candidates:
            if m_idx in matched or t_idx in used_trans:
                continue
            matched[m_idx] = clean_trans[t_idx].text
            used_trans.add(t_idx)

    aligned: list[tuple[int, str, str]] = []
    for m_idx, line in enumerate(clean_main):
        t_text = matched.get(m_idx, "")
        if t_text and t_text.casefold() == line.text.casefold():
            t_text = ""
        aligned.append((line.time_ms, line.text, t_text))
    return aligned


@overload
def merge_bilingual_lrc(
    original_lrc: str,
    translation_lrc: str = "",
    *,
    tolerance_ms: int = _DEFAULT_BILINGUAL_TOLERANCE_MS,
) -> list[dict[str, Any]]: ...


@overload
def merge_bilingual_lrc(
    original_lrc: Sequence[LrcLine],
    translation_lrc: Sequence[LrcLine],
    *,
    tolerance_ms: int = _BILINGUAL_TOLERANCE_MS,
) -> list[LrcLine]: ...


def merge_bilingual_lrc(
    original_lrc: str | Sequence[LrcLine] | None,
    translation_lrc: str | Sequence[LrcLine] | None = "",
    *,
    tolerance_ms: int = _DEFAULT_BILINGUAL_TOLERANCE_MS,
) -> list[dict[str, Any]] | list[LrcLine]:
    """Align original + translated synced LRC lyrics (NetEase ``tlyric`` / QQ ``trans``).

    - String mode (``original_lrc: str, translation_lrc: str``): parses millisecond-precise
      ``[mm:ss.xxx]`` timestamps and returns ``[{"time_ms": int, "text": str, "translation": str}]``.
    - Backward-compatible sequence mode (``list[LrcLine], list[LrcLine]``): returns
      ``list[LrcLine]`` with matched translations merged as ``orig\\ntrans``.
    """
    if isinstance(original_lrc, str) or (
        original_lrc is None and isinstance(translation_lrc, (str, type(None)))
    ):
        main_lines = _parse_precise_lrc_lines(original_lrc or "")
        if not main_lines:
            return []
        trans_lines = _parse_precise_lrc_lines(
            translation_lrc if isinstance(translation_lrc, str) else ""
        )
        aligned = _align_bilingual_lines(main_lines, trans_lines, tolerance_ms=tolerance_ms)
        return [
            {"time_ms": time_ms, "text": orig_text, "translation": trans_text}
            for time_ms, orig_text, trans_text in aligned
        ]

    main_seq = list(original_lrc or ())
    trans_seq = list(translation_lrc or ()) if not isinstance(translation_lrc, str) else []
    if not main_seq or not trans_seq:
        return main_seq
    aligned = _align_bilingual_lines(main_seq, trans_seq, tolerance_ms=tolerance_ms)
    return [
        LrcLine(time_ms=time_ms, text=f"{orig_text}\n{trans_text}" if trans_text else orig_text)
        for time_ms, orig_text, trans_text in aligned
    ]


def active_lrc_index(lines: Sequence[LrcLine | dict[str, Any]], pos_ms: int | float) -> int:
    """Return index of the active lyric line for ``pos_ms``, or ``-1`` before the first line.

    Clamps negative or non-finite ``pos_ms`` to ``0`` so ``pos_ms <= 0`` behaves identically:
    returns ``-1`` when ``lines`` is empty or ``lines[0].time_ms > 0``, and ``0`` when the
    first lyric starts at ``0ms`` (matching :func:`cozone.core.music_library_store.active_lrc_index`).
    """
    if not lines:
        return -1
    if isinstance(pos_ms, bool) or pos_ms is None:
        pos = 0
    elif isinstance(pos_ms, float):
        pos = 0 if not math.isfinite(pos_ms) else max(0, int(pos_ms))
    else:
        try:
            pos = max(0, int(pos_ms))
        except (TypeError, ValueError):
            pos = 0

    lo, hi = 0, len(lines) - 1
    ans = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        entry = lines[mid]
        ts = int(entry["time_ms"]) if isinstance(entry, dict) else int(entry.time_ms)
        if ts <= pos:
            ans = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return ans


def _is_placeholder_instrumental_lrc(lines: Sequence[LrcLine]) -> bool:
    """Return True if *lines* only contain platform placeholder text like '纯音乐，请欣赏'."""
    if not lines or len(lines) > 2:
        return False
    parts = [
        seg.strip()
        for item in lines
        for seg in str(getattr(item, "text", "") or "").splitlines()
        if seg.strip()
    ]
    if not parts:
        return True
    return all(_PLACEHOLDER_INSTRUMENTAL_LYRIC_RE.fullmatch(part) is not None for part in parts)


def _has_bilingual_lines(lines: Sequence[LrcLine]) -> bool:
    return any("\n" in (ln.text or "") for ln in lines)


def _lines_contain_hanzi(lines: Sequence[LrcLine]) -> bool:
    return any(_HANZI_RE.search(ln.text or "") is not None for ln in lines[:12])


def _fetch_netease_lrc(rid: str, deadline: float, *, proxy: str | None = None) -> list[LrcLine]:
    if not _DIGITS_RE.fullmatch(rid) or is_qing_node_tripped("music.163.com"):
        return []
    url = f"https://music.163.com/api/song/lyric?id={rid}&lv=1&kv=1&tv=-1"
    data = _fetch_json_safe(
        url, referer="https://music.163.com/", deadline=deadline, cap_s=2.0, proxy=proxy
    )
    if not isinstance(data, dict):
        return []
    lrc_obj = data.get("lrc")
    raw = lrc_obj.get("lyric") if isinstance(lrc_obj, dict) else ""
    if not isinstance(raw, str) or not raw.strip():
        return []
    tlyric_obj = data.get("tlyric")
    trans_raw = tlyric_obj.get("lyric") if isinstance(tlyric_obj, dict) else ""
    has_trans = isinstance(trans_raw, str) and bool(trans_raw.strip())
    main_lines = (
        _parse_precise_lrc_lines(raw)
        if has_trans
        else _parse_and_clean_synced_lrc(raw)
    )
    if not main_lines or _is_placeholder_instrumental_lrc(main_lines):
        return []
    if has_trans:
        trans_lines = _parse_precise_lrc_lines(trans_raw)
        if trans_lines:
            merged = merge_bilingual_lrc(
                main_lines, trans_lines, tolerance_ms=_DEFAULT_BILINGUAL_TOLERANCE_MS
            )
            return [] if _is_placeholder_instrumental_lrc(merged) else merged
    return main_lines


def _fetch_qq_lrc(rid: str, deadline: float, *, proxy: str | None = None) -> list[LrcLine]:
    if not _QQ_MID_RE.fullmatch(rid) or is_qing_node_tripped("c.y.qq.com"):
        return []
    url = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg?" + urlencode(
        {"songmid": rid, "format": "json", "nobase64": "1"}
    )
    data = _fetch_json_safe(
        url, referer="https://y.qq.com/", deadline=deadline, cap_s=2.0, proxy=proxy
    )
    if not isinstance(data, dict):
        return []
    raw = data.get("lyric")
    if not isinstance(raw, str) or not raw.strip():
        return []
    trans_raw = data.get("trans")
    has_trans = isinstance(trans_raw, str) and bool(trans_raw.strip())
    main_lines = (
        _parse_precise_lrc_lines(raw)
        if has_trans
        else _parse_and_clean_synced_lrc(_decode_maybe_base64_lrc(raw))
    )
    if not main_lines or _is_placeholder_instrumental_lrc(main_lines):
        return []
    if has_trans:
        trans_lines = _parse_precise_lrc_lines(trans_raw)
        if trans_lines:
            merged = merge_bilingual_lrc(
                main_lines, trans_lines, tolerance_ms=_DEFAULT_BILINGUAL_TOLERANCE_MS
            )
            return [] if _is_placeholder_instrumental_lrc(merged) else merged
    return main_lines


def _fetch_meting_lrc(server: str, rid: str, deadline: float, *, proxy: str | None = None) -> list[LrcLine]:
    if server not in ("netease", "tencent", "kuwo", "kugou") or not rid:
        return []
    if server in ("netease", "kuwo") and not _DIGITS_RE.fullmatch(rid):
        return []
    if server == "tencent" and not _QQ_MID_RE.fullmatch(rid):
        return []
    query = urlencode({"server": server, "type": "lrc", "id": rid})
    for base in _METING_ENDPOINTS:
        if _remaining(deadline) <= 0.15:
            break
        if is_qing_node_tripped(base):
            continue
        sep = "&" if "?" in base else "?"
        raw = _fetch_lrc_plain_safe(
            f"{base}{sep}{query}", referer=base, deadline=deadline, cap_s=1.5, proxy=proxy
        )
        if raw and len(raw.encode("utf-8")) > 24 and "[" in raw and "]" in raw:
            lines = _parse_and_clean_synced_lrc(raw)
            if lines and not _is_placeholder_instrumental_lrc(lines):
                return lines
    return []


def _lookup_netease_song_id(
    title: str,
    artist: str,
    deadline: float,
    *,
    duration_s: float = 0.0,
    proxy: str | None = None,
) -> str:
    clean_title = str(title or "").strip()[:120]
    clean_artist = str(artist or "").strip()[:120]
    q = f"{clean_title} {clean_artist}".strip()
    if not q or _remaining(deadline) <= 0.2 or is_qing_node_tripped("music.163.com"):
        return ""
    if is_instrumental_track(clean_title, clean_artist):
        return ""
    endpoint = "https://music.163.com/api/cloudsearch/pc?" + urlencode(
        {"s": q, "type": "1", "limit": "5"}
    )
    rem = _remaining(deadline)
    if rem <= 0.2:
        return ""
    budget = min(rem, 2.0, _PER_REQUEST_CAP_S)
    clean_proxy = str(proxy or "").strip() or None
    data: dict | list | None = None
    if clean_proxy:
        try:
            validated = validate_public_http_url(endpoint, resolve_dns=False)
        except PublicHTTPURLError:
            return ""
        sess = _make_proxy_session(clean_proxy)
        try:
            resp = sess.get(
                validated,
                headers={"User-Agent": _UA, "Referer": "https://music.163.com/"},
                timeout=(min(budget, 1.8), budget),
                allow_redirects=False,
            )
            if resp.status_code == 200 and resp.content:
                record_qing_node_success(validated)
                data = json.loads(resp.content[:_MAX_LYRIC_BYTES].decode("utf-8-sig", errors="replace"))
            elif resp.status_code in (403, 429) or 500 <= resp.status_code < 600:
                trip_qing_node(validated, cooldown_s=_LYRIC_HOST_COOLDOWN_S)
        except Exception as exc:
            _record_lyric_host_error(validated, exc)
            data = None
        finally:
            sess.close()
    else:
        try:
            data = _fetch_json_pinned(
                endpoint,
                method="GET",
                referer="https://music.163.com/",
                timeout=budget,
            )
        except Exception as exc:
            _record_lyric_host_error(endpoint, exc)
            data = None
    if not isinstance(data, dict):
        return ""
    songs = (data.get("result") or {}).get("songs") or []
    if not isinstance(songs, list):
        return ""
    best_id = ""
    best_score = -1.0
    for song in songs[:5]:
        if not isinstance(song, dict):
            continue
        sid = str(song.get("id") or "").strip()
        if not sid or not _DIGITS_RE.fullmatch(sid):
            continue
        s_name = str(song.get("name") or "").strip()
        ar_list = song.get("ar") or song.get("artists") or []
        s_artist = " / ".join(
            str(a.get("name") or "").strip()
            for a in (ar_list if isinstance(ar_list, list) else [])
            if isinstance(a, dict) and str(a.get("name") or "").strip()
        )
        dt_raw = song.get("dt") or song.get("duration") or 0
        s_dur = (
            float(dt_raw) / 1000.0
            if (isinstance(dt_raw, (int, float)) and not isinstance(dt_raw, bool) and dt_raw > 0)
            else 0.0
        )
        if not _is_lyrics_candidate_match(
            clean_title,
            clean_artist,
            s_name,
            s_artist,
            query_duration_s=duration_s,
            cand_duration_s=s_dur,
        ):
            continue
        t_sim, t_exact = _title_similarity(clean_title, s_name)
        a_sim, a_exact = _artist_similarity(clean_artist, s_artist)
        score = t_sim * 50.0 + a_sim * 35.0 + (10.0 if t_exact else 0.0) + (8.0 if a_exact else 0.0)
        if duration_s > 0.0 and s_dur > 0.0:
            diff = abs(s_dur - duration_s)
            if diff <= _LRCLIB_DURATION_TOLERANCE_S:
                score += 20.0 - diff * 2.0
            elif diff > 20.0:
                score -= min(15.0, (diff - 20.0) * 0.2)
        if score > best_score:
            best_score = score
            best_id = sid
    return best_id


def _lookup_qq_songmid(
    title: str,
    artist: str,
    deadline: float,
    *,
    duration_s: float = 0.0,
    proxy: str | None = None,
) -> str:
    clean_title = str(title or "").strip()[:120]
    clean_artist = str(artist or "").strip()[:120]
    q = f"{clean_title} {clean_artist}".strip()
    if not q or _remaining(deadline) <= 0.2 or is_qing_node_tripped("u.y.qq.com"):
        return ""
    if is_instrumental_track(clean_title, clean_artist):
        return ""
    payload = {
        "comm": {"ct": "19", "cv": "1859", "uin": "0"},
        "req": {
            "method": "DoSearchForQQMusicDesktop",
            "module": "music.search.SearchCgiService",
            "param": {
                "grp": 1,
                "num_per_page": 5,
                "page_num": 1,
                "query": q,
                "search_type": 0,
            },
        },
    }
    rem = _remaining(deadline)
    if rem <= 0.2:
        return ""
    budget = min(rem, 2.0, _PER_REQUEST_CAP_S)
    endpoint = "https://u.y.qq.com/cgi-bin/musicu.fcg"
    try:
        validated_endpoint = validate_public_http_url(endpoint, resolve_dns=False)
    except PublicHTTPURLError:
        return ""
    clean_proxy = str(proxy or "").strip() or None
    data: dict | list | None = None
    if clean_proxy:
        sess = _make_proxy_session(clean_proxy)
        try:
            resp = sess.post(
                validated_endpoint,
                json=payload,
                headers={"User-Agent": _UA, "Referer": "https://y.qq.com/"},
                timeout=(min(budget, 1.8), budget),
                allow_redirects=False,
            )
            if resp.status_code == 200 and resp.content:
                record_qing_node_success(validated_endpoint)
                data = json.loads(resp.content[:_MAX_LYRIC_BYTES].decode("utf-8-sig", errors="replace"))
            elif resp.status_code in (403, 429) or 500 <= resp.status_code < 600:
                trip_qing_node(validated_endpoint, cooldown_s=_LYRIC_HOST_COOLDOWN_S)
        except Exception as exc:
            _record_lyric_host_error(validated_endpoint, exc)
            data = None
        finally:
            sess.close()
    else:
        try:
            data = _fetch_json_pinned(
                validated_endpoint,
                method="POST",
                payload=payload,
                referer="https://y.qq.com/",
                timeout=budget,
            )
        except Exception as exc:
            _record_lyric_host_error(validated_endpoint, exc)
            data = None
    if not isinstance(data, dict):
        return ""
    songs = (data.get("req") or {}).get("data", {}).get("body", {}).get("song", {}).get("list") or []
    if not isinstance(songs, list):
        return ""
    best_mid = ""
    best_score = -1.0
    for song in songs[:5]:
        if not isinstance(song, dict):
            continue
        mid = str(song.get("mid") or "").strip()
        if not mid or not _QQ_MID_RE.fullmatch(mid):
            continue
        s_name = str(song.get("name") or song.get("title") or "").strip()
        singers = " / ".join(
            str(sg.get("name") or "").strip()
            for sg in (song.get("singer") or [])
            if isinstance(sg, dict) and str(sg.get("name") or "").strip()
        )
        interval_raw = song.get("interval") or 0
        s_dur = (
            float(interval_raw)
            if (isinstance(interval_raw, (int, float)) and not isinstance(interval_raw, bool) and interval_raw > 0)
            else 0.0
        )
        if not _is_lyrics_candidate_match(
            clean_title,
            clean_artist,
            s_name,
            singers,
            query_duration_s=duration_s,
            cand_duration_s=s_dur,
        ):
            continue
        t_sim, t_exact = _title_similarity(clean_title, s_name)
        a_sim, a_exact = _artist_similarity(clean_artist, singers)
        score = t_sim * 50.0 + a_sim * 35.0 + (10.0 if t_exact else 0.0) + (8.0 if a_exact else 0.0)
        if duration_s > 0.0 and s_dur > 0.0:
            diff = abs(s_dur - duration_s)
            if diff <= _LRCLIB_DURATION_TOLERANCE_S:
                score += 20.0 - diff * 2.0
            elif diff > 20.0:
                score -= min(15.0, (diff - 20.0) * 0.2)
        if score > best_score:
            best_score = score
            best_mid = mid
    return best_mid


def _fold_latin_diacritics(text: str) -> str:
    """Fold Latin accented letters (e.g. Frédéric -> Frederic) while keeping CJK/Kana/Hangul intact."""
    out: list[str] = []
    for ch in unicodedata.normalize("NFKC", str(text or "")):
        code = ord(ch)
        if 0x00C0 <= code <= 0x024F or 0x1E00 <= code <= 0x1EFF:
            decomp = unicodedata.normalize("NFKD", ch)
            out.extend(c for c in decomp if unicodedata.category(c) != "Mn")
        else:
            out.append(ch)
    return "".join(out)


def _norm_lyric_token(value: str) -> str:
    text = _fold_latin_diacritics(value).casefold()
    return _SEPARATORS_RE.sub("", text)


def _strip_title_noise(title: str) -> str:
    raw = unicodedata.normalize("NFKC", str(title or "")).strip()
    if not raw:
        return ""
    stripped = raw
    for _ in range(3):
        nxt = _BRACKET_NOISE_RE.sub(" ", stripped).strip()
        if nxt == stripped:
            break
        stripped = nxt
    stripped = _EDITION_DASH_SUFFIX_RE.sub("", stripped).strip()
    return stripped if stripped else raw


def _base_lyric_title(title: str) -> str:
    raw = unicodedata.normalize("NFKC", str(title or "")).strip()
    if not raw:
        return ""
    stripped = _strip_title_noise(raw)
    norm = _norm_lyric_token(stripped)
    return norm if norm else _norm_lyric_token(raw)


def _title_variants(title: str) -> list[str]:
    """Return normalized primary title variants (full base + slash-separated bilingual titles)."""
    raw = unicodedata.normalize("NFKC", str(title or "")).strip()
    if not raw:
        return []
    variants: list[str] = []
    for cand in (_base_lyric_title(raw), _norm_lyric_token(raw)):
        if cand and cand not in variants:
            variants.append(cand)
    stripped = _strip_title_noise(raw)
    if "/" in stripped or "／" in stripped:
        for seg in re.split(r"\s*[/／]\s*", stripped):
            tok = _norm_lyric_token(seg)
            if tok and len(tok) >= 2 and tok not in variants:
                variants.append(tok)
    return variants


def _artist_segments(artist: str) -> list[str]:
    """Split artist metadata into normalized individual names & parenthetical aliases."""
    raw = unicodedata.normalize("NFKC", str(artist or "")).strip()
    if not raw:
        return []
    segs: list[str] = []
    aliases = [m.group(1).strip() for m in _PAREN_ALIAS_RE.finditer(raw)]
    cleaned = _PAREN_ALIAS_RE.sub(" ", raw)
    parts = [p.strip() for p in _ARTIST_SPLIT_RE.split(cleaned) if p.strip()]
    parts.extend(a for a in aliases if a)
    full = _norm_lyric_token(cleaned)
    if full:
        segs.append(full)
    for part in parts:
        tok = _norm_lyric_token(part)
        if tok and tok not in segs:
            segs.append(tok)
    return segs


def _is_hard_instrumental_text(title: str, artist: str = "", album: str = "") -> bool:
    """Return True for explicit instrumental, karaoke, calibration, sweep, or acoustic reference audio."""
    combined = " ".join(str(x or "").strip() for x in (title, artist, album) if str(x or "").strip())
    if not combined:
        return False
    return _HARD_INSTRUMENTAL_RE.search(combined) is not None


def _is_classical_instrumental_text(title: str, artist: str = "", album: str = "") -> bool:
    """Return True for classical instrumental forms (Symphony No., Concerto, Sonata, Nocturne, Prelude, etc.)."""
    combined = " ".join(str(x or "").strip() for x in (title, album) if str(x or "").strip())
    if not combined:
        return False
    return _CLASSICAL_INSTRUMENTAL_RE.search(combined) is not None


def is_instrumental_track(title: str, artist: str = "", album: str = "") -> bool:
    """Return True if track metadata indicates pure-instrumental classical or acoustic reference audio."""
    return _is_hard_instrumental_text(title, artist, album) or _is_classical_instrumental_text(
        title, artist, album
    )


def _title_similarity(query_title: str, cand_title: str) -> tuple[float, bool]:
    """Return ``(similarity_0_to_1, is_exact)`` comparing query and candidate track titles."""
    want_full = _norm_lyric_token(query_title)
    want_base = _base_lyric_title(query_title)
    cand_full = _norm_lyric_token(cand_title)
    cand_base = _base_lyric_title(cand_title)
    if not (want_full or want_base) or not (cand_full or cand_base):
        return 0.0, False
    if (want_full and cand_full == want_full) or (want_base and cand_base == want_base):
        return 1.0, True

    want_vars = _title_variants(query_title)
    cand_vars = _title_variants(cand_title)
    for wv in want_vars:
        if wv in cand_vars:
            return 0.96, True

    best = 0.0
    for wv in want_vars:
        for cv in cand_vars:
            if not wv or not cv:
                continue
            ratio = SequenceMatcher(None, wv, cv).ratio()
            if ratio > best:
                best = ratio
            shorter, longer = (wv, cv) if len(wv) <= len(cv) else (cv, wv)
            min_len = 4 if _ASCII_ALNUM_RE.fullmatch(shorter) else 2
            if len(shorter) >= min_len and shorter in longer:
                len_ratio = len(shorter) / float(len(longer))
                if len_ratio >= 0.55:
                    best = max(best, 0.72 + 0.24 * len_ratio)
    return best, False


def _artist_similarity(query_artist: str, cand_artist: str) -> tuple[float, bool]:
    """Return ``(similarity_0_to_1, is_exact)`` comparing query and candidate artist strings."""
    want_segs = _artist_segments(query_artist)
    cand_segs = _artist_segments(cand_artist)
    if not want_segs or not cand_segs:
        return 0.0, False
    if want_segs[0] == cand_segs[0]:
        return 1.0, True
    want_set = set(want_segs)
    cand_set = set(cand_segs)
    if want_set & cand_set:
        return 0.96, True

    # Whole-word token match (e.g. "Miki" vs "Miki Matsubara", without matching random 2-char substrings)
    q_words = {
        _norm_lyric_token(tok)
        for tok in re.split(r"[\s/,、&+;·|\(\)（）\[\]【】]+", str(query_artist or ""))
        if len(_norm_lyric_token(tok)) >= (3 if _ASCII_ALNUM_RE.fullmatch(_norm_lyric_token(tok)) else 2)
    }
    c_words = {
        _norm_lyric_token(tok)
        for tok in re.split(r"[\s/,、&+;·|\(\)（）\[\]【】]+", str(cand_artist or ""))
        if len(_norm_lyric_token(tok)) >= (3 if _ASCII_ALNUM_RE.fullmatch(_norm_lyric_token(tok)) else 2)
    }
    if q_words and c_words and (q_words <= c_words or c_words <= q_words):
        return 0.85, False

    best = 0.0
    for ws in want_segs:
        for cs in cand_segs:
            ratio = SequenceMatcher(None, ws, cs).ratio()
            if ratio > best:
                best = ratio
            shorter, longer = (ws, cs) if len(ws) <= len(cs) else (cs, ws)
            min_len = 4 if _ASCII_ALNUM_RE.fullmatch(shorter) else 2
            if len(shorter) >= min_len and shorter in longer and (len(shorter) / float(len(longer))) >= 0.5:
                best = max(best, 0.78)
    return best, False


def _is_lyrics_candidate_match(
    query_title: str,
    query_artist: str,
    cand_title: str,
    cand_artist: str = "",
    *,
    query_duration_s: float = 0.0,
    cand_duration_s: float = 0.0,
    require_exact: bool = False,
) -> bool:
    """Verify title/artist similarity before accepting LRCLIB / NetEase / QQ lyric search hits.

    - Unconditionally rejects explicit instrumental/calibration/sweep/acoustic-reference works
      (and rejects instrumental/karaoke candidates when querying vocal tracks).
    - Requires a confirmed exact normalized title + artist match for classical instrumental titles
      (``Symphony No.``, ``Concerto``, ``Sonata``, ``Nocturne``, ``Prelude``, etc.).
    - Rejects wrong-artist collisions and unrelated substring matches.
    """
    if not str(query_title or "").strip() or not str(cand_title or "").strip():
        return False
    if _is_hard_instrumental_text(query_title, query_artist):
        return False
    if _is_hard_instrumental_text(cand_title, ""):
        return False

    strict = bool(require_exact) or _is_classical_instrumental_text(query_title)
    t_sim, t_exact = _title_similarity(query_title, cand_title)
    want_artist = _norm_lyric_token(query_artist)
    cand_artist_norm = _norm_lyric_token(cand_artist)

    if strict:
        if not t_exact or not want_artist or not cand_artist_norm:
            return False
        _a_sim, a_exact = _artist_similarity(query_artist, cand_artist)
        if not a_exact:
            return False
    else:
        if want_artist:
            if cand_artist_norm:
                a_sim, _a_exact = _artist_similarity(query_artist, cand_artist)
                if a_sim < 0.72:
                    return False
                if t_sim < 0.70:
                    return False
            else:
                want_base = _base_lyric_title(query_title)
                if not t_exact or len(want_base) < (4 if _ASCII_ALNUM_RE.fullmatch(want_base) else 2):
                    return False
        else:
            want_base = _base_lyric_title(query_title)
            min_len = 3 if _ASCII_ALNUM_RE.fullmatch(want_base) else 2
            if len(want_base) < min_len or t_sim < 0.85:
                return False

    q_dur = (
        float(query_duration_s)
        if (isinstance(query_duration_s, (int, float)) and not isinstance(query_duration_s, bool) and math.isfinite(query_duration_s) and query_duration_s > 0)
        else 0.0
    )
    c_dur = (
        float(cand_duration_s)
        if (isinstance(cand_duration_s, (int, float)) and not isinstance(cand_duration_s, bool) and math.isfinite(cand_duration_s) and cand_duration_s > 0)
        else 0.0
    )
    if q_dur > 0.0 and c_dur > 0.0:
        diff = abs(c_dur - q_dur)
        if not t_exact and diff > 45.0:
            return False
        if diff > max(120.0, q_dur * 0.8):
            return False
    return True


def _clean_enhanced_word_tags(text: str) -> str:
    cleaned = _ENHANCED_WORD_TAG_RE.sub("", str(text or ""))
    lines = [" ".join(part.split()) for part in cleaned.splitlines()]
    return "\n".join(part for part in lines if part).strip()


def _parse_and_clean_synced_lrc(raw: str) -> list[LrcLine]:
    unescaped = html.unescape(str(raw or ""))
    parsed = parse_lrc_text(unescaped)
    if not parsed:
        return []
    coalesced: list[LrcLine] = []
    for item in parsed:
        txt = _clean_enhanced_word_tags(item.text)
        if not txt:
            continue
        if (
            coalesced
            and coalesced[-1].time_ms == item.time_ms
            and txt.casefold() not in {p.casefold() for p in coalesced[-1].text.splitlines()}
            and len(coalesced[-1].text.splitlines()) < 2
        ):
            coalesced[-1] = LrcLine(time_ms=item.time_ms, text=f"{coalesced[-1].text}\n{txt}")
        else:
            coalesced.append(LrcLine(time_ms=item.time_ms, text=txt))
    return coalesced


def plain_lyrics_to_lrc_lines(raw_plain: str, *, duration_s: float = 0.0) -> list[LrcLine]:
    """Convert unsynced ``plainLyrics`` text into ascending ``LrcLine`` entries."""
    text = html.unescape(str(raw_plain or "")).strip()
    if not text:
        return []
    # If plainLyrics actually contains embedded [mm:ss.xx] LRC tags, preserve them
    embedded = _parse_and_clean_synced_lrc(text)
    if embedded:
        return embedded
    clean_rows = [
        _clean_enhanced_word_tags(line)
        for line in text.splitlines()
        if _clean_enhanced_word_tags(line)
    ]
    if not clean_rows:
        return []
    eff_dur = float(duration_s) if (isinstance(duration_s, (int, float)) and not isinstance(duration_s, bool) and math.isfinite(duration_s) and duration_s > 0) else 0.0
    if eff_dur > 0 and len(clean_rows) > 1:
        span_ms = max(2000, int(eff_dur * 900.0))
        step_ms = max(1000, span_ms // len(clean_rows))
    else:
        step_ms = 2500 if len(clean_rows) > 1 else 0
    return [LrcLine(time_ms=idx * step_ms, text=row) for idx, row in enumerate(clean_rows)]


def score_lrclib_candidate(
    row: dict,
    *,
    title: str,
    artist: str = "",
    duration_s: float = 0.0,
    album: str = "",
) -> float:
    """Score an LRCLIB search candidate by similarity guard, title, artist, and <=5s duration precision."""
    if not isinstance(row, dict):
        return -1e9
    if row.get("instrumental") is True:
        return -1e9
    want_title = _norm_lyric_token(title)
    want_base = _base_lyric_title(title)
    if not want_title and not want_base:
        return -1e9

    track_raw = str(row.get("trackName") or row.get("name") or "").strip()
    artist_raw = str(row.get("artistName") or "").strip()
    album_raw = str(row.get("albumName") or "").strip()
    if not track_raw:
        return -1e9

    target_dur = (
        float(duration_s)
        if (isinstance(duration_s, (int, float)) and not isinstance(duration_s, bool) and math.isfinite(duration_s) and duration_s > 0)
        else 0.0
    )
    raw_dur = row.get("duration")
    cand_dur = (
        float(raw_dur)
        if (isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool) and math.isfinite(raw_dur) and raw_dur > 0)
        else 0.0
    )

    if not _is_lyrics_candidate_match(
        title,
        artist,
        track_raw,
        artist_raw,
        query_duration_s=target_dur,
        cand_duration_s=cand_dur,
    ):
        return -1e9

    cand_title = _norm_lyric_token(track_raw)
    cand_base = _base_lyric_title(track_raw)
    t_sim, _t_exact = _title_similarity(title, track_raw)

    score = 0.0
    if want_title and cand_title == want_title:
        score += 50.0
    elif want_base and cand_base == want_base:
        score += 44.0
    else:
        score += 18.0 + t_sim * 24.0

    want_artist = _norm_lyric_token(artist)
    cand_artist = _norm_lyric_token(artist_raw)
    if want_artist and cand_artist:
        a_sim, a_exact = _artist_similarity(artist, artist_raw)
        if cand_artist == want_artist:
            score += 35.0
        elif a_exact:
            score += 30.0
        else:
            score += 14.0 + a_sim * 16.0

    if target_dur > 0.0 and cand_dur > 0.0:
        diff = abs(cand_dur - target_dur)
        if diff <= _LRCLIB_DURATION_TOLERANCE_S:
            score += 45.0 - diff * 3.0
        elif diff <= 12.0:
            score += 6.0 - (diff - _LRCLIB_DURATION_TOLERANCE_S)
        else:
            score -= min(65.0, 20.0 + (diff - 12.0) * 1.2)

    want_album = _norm_lyric_token(album)
    cand_album = _norm_lyric_token(album_raw)
    if want_album and cand_album and (
        want_album == cand_album or want_album in cand_album or cand_album in want_album
    ):
        score += 8.0

    return score


def select_best_lrclib_lyrics(
    rows: list[dict] | tuple[dict, ...],
    *,
    title: str,
    artist: str = "",
    duration_s: float = 0.0,
    album: str = "",
) -> tuple[list[LrcLine], bool]:
    """Select the highest-scoring LRCLIB match, prioritizing ``syncedLyrics`` and falling back to ``plainLyrics``.

    Returns ``(lines, is_synced)``.
    """
    if not isinstance(rows, (list, tuple)) or not rows:
        return [], False

    target_dur = (
        float(duration_s)
        if (isinstance(duration_s, (int, float)) and not isinstance(duration_s, bool) and math.isfinite(duration_s) and duration_s > 0)
        else 0.0
    )
    synced_matches: list[tuple[float, int, list[LrcLine]]] = []
    plain_matches: list[tuple[float, int, list[LrcLine]]] = []

    for idx, row in enumerate(rows[:25]):
        if not isinstance(row, dict):
            continue
        if row.get("instrumental") is True:
            continue
        meta_score = score_lrclib_candidate(
            row,
            title=title,
            artist=artist,
            duration_s=target_dur,
            album=album,
        )
        if meta_score < 15.0:
            continue

        synced_raw = row.get("syncedLyrics")
        if isinstance(synced_raw, str) and synced_raw.strip():
            s_lines = _parse_and_clean_synced_lrc(synced_raw)
            if s_lines and not _is_placeholder_instrumental_lrc(s_lines):
                synced_matches.append((meta_score, -idx, s_lines))
                continue

        plain_raw = row.get("plainLyrics")
        if isinstance(plain_raw, str) and plain_raw.strip():
            raw_dur = row.get("duration")
            cand_dur = (
                float(raw_dur)
                if (isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool) and math.isfinite(raw_dur) and raw_dur > 0)
                else 0.0
            )
            p_lines = plain_lyrics_to_lrc_lines(plain_raw, duration_s=target_dur or cand_dur)
            if p_lines and not _is_placeholder_instrumental_lrc(p_lines):
                plain_matches.append((meta_score, -idx, p_lines))

    if synced_matches:
        best_synced = max(synced_matches, key=lambda item: (item[0], item[1]))
        return best_synced[2], True
    if plain_matches:
        best_plain = max(plain_matches, key=lambda item: (item[0], item[1]))
        return best_plain[2], False
    return [], False


def _lrclib_rows_mark_exact_instrumental(
    rows: list[dict],
    *,
    title: str,
    artist: str,
    duration_s: float = 0.0,
) -> bool:
    for row in rows[:10]:
        if not isinstance(row, dict) or row.get("instrumental") is not True:
            continue
        track_raw = str(row.get("trackName") or row.get("name") or "").strip()
        artist_raw = str(row.get("artistName") or "").strip()
        raw_dur = row.get("duration")
        cand_dur = (
            float(raw_dur)
            if (isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool) and math.isfinite(raw_dur) and raw_dur > 0)
            else 0.0
        )
        if _is_lyrics_candidate_match(
            title,
            artist,
            track_raw,
            artist_raw,
            query_duration_s=duration_s,
            cand_duration_s=cand_dur,
            require_exact=True,
        ):
            return True
    return False


def _fetch_lrclib_get(
    title: str,
    artist: str,
    deadline: float,
    *,
    duration_s: float = 0.0,
    album: str = "",
    proxy: str | None = None,
) -> tuple[list[LrcLine], bool, bool]:
    """Query LRCLIB exact match endpoint (``https://lrclib.net/api/get``).

    Returns ``(lines, is_synced, is_instrumental)``.
    """
    clean_title = str(title or "").strip()[:160]
    clean_artist = str(artist or "").strip()[:160]
    clean_album = str(album or "").strip()[:160]
    if not clean_title or not clean_artist or _remaining(deadline) <= 0.15:
        return [], False, False
    if is_qing_node_tripped("lrclib.net"):
        return [], False, False

    params: dict[str, str] = {
        "track_name": clean_title,
        "artist_name": clean_artist,
    }
    if clean_album:
        params["album_name"] = clean_album
    if isinstance(duration_s, (int, float)) and not isinstance(duration_s, bool) and math.isfinite(duration_s) and duration_s > 0:
        params["duration"] = str(int(round(duration_s)))

    get_url = f"https://lrclib.net/api/get?{urlencode(params)}"
    row = _fetch_json_safe(
        get_url, referer="https://lrclib.net/", deadline=deadline, cap_s=1.6, proxy=proxy
    )
    if not isinstance(row, dict):
        return [], False, False
    if row.get("instrumental") is True:
        return [], False, True
    lines, is_synced = select_best_lrclib_lyrics(
        [row],
        title=clean_title,
        artist=clean_artist,
        duration_s=duration_s,
        album=clean_album,
    )
    return lines, is_synced, False


def _fetch_lrclib_with_kind(
    title: str,
    artist: str,
    deadline: float,
    *,
    duration_s: float = 0.0,
    album: str = "",
    proxy: str | None = None,
) -> tuple[list[LrcLine], bool]:
    clean_title = str(title or "").strip()[:160]
    clean_artist = str(artist or "").strip()[:160]
    if not clean_title or _remaining(deadline) <= 0.15 or is_qing_node_tripped("lrclib.net"):
        return [], False

    queries: list[dict[str, str]] = []
    q_combined = f"{clean_title} {clean_artist}".strip()
    queries.append({"q": q_combined[:200]})
    if clean_artist:
        queries.append({"track_name": clean_title, "artist_name": clean_artist})
    base_stripped = _strip_title_noise(clean_title)
    if base_stripped and base_stripped != clean_title:
        queries.append({"q": f"{base_stripped} {clean_artist}".strip()[:200]})

    fallback_plain: list[LrcLine] = []
    seen_qs: set[str] = set()
    for params in queries:
        if _remaining(deadline) <= 0.15 or is_qing_node_tripped("lrclib.net"):
            break
        encoded = urlencode(params)
        if encoded in seen_qs:
            continue
        seen_qs.add(encoded)
        search_url = f"https://lrclib.net/api/search?{encoded}"
        rows = _fetch_json_safe(
            search_url, referer="https://lrclib.net/", deadline=deadline, cap_s=1.8, proxy=proxy
        )
        if not isinstance(rows, list) or not rows:
            continue
        lines, is_synced = select_best_lrclib_lyrics(
            rows,
            title=clean_title,
            artist=clean_artist,
            duration_s=duration_s,
            album=album,
        )
        if lines and is_synced:
            return lines, True
        if lines and not fallback_plain:
            fallback_plain = lines
            continue
        if not lines and _lrclib_rows_mark_exact_instrumental(
            rows, title=clean_title, artist=clean_artist, duration_s=duration_s
        ):
            return [], False

    if not fallback_plain and clean_artist and _remaining(deadline) > 0.2 and not is_qing_node_tripped("lrclib.net"):
        get_lines, get_synced, get_inst = _fetch_lrclib_get(
            clean_title,
            clean_artist,
            deadline,
            duration_s=duration_s,
            album=album,
            proxy=proxy,
        )
        if get_inst:
            return [], False
        if get_lines and get_synced:
            return get_lines, True
        if get_lines:
            fallback_plain = get_lines

    if fallback_plain:
        return fallback_plain, False
    return [], False


def _fetch_lrclib_lrc(
    title: str,
    artist: str,
    deadline: float,
    *,
    duration_s: float = 0.0,
    album: str = "",
    proxy: str | None = None,
) -> list[LrcLine]:
    lines, _is_synced = _fetch_lrclib_with_kind(
        title,
        artist,
        deadline,
        duration_s=duration_s,
        album=album,
        proxy=proxy,
    )
    return lines


def _fetch_primary_platform_lrc(
    src: str,
    clean_rid: str,
    deadline: float,
    *,
    proxy: str | None = None,
) -> list[LrcLine]:
    lines: list[LrcLine] = []
    if src == "wy" and clean_rid:
        lines = _fetch_netease_lrc(clean_rid, deadline, proxy=proxy)
        if not lines and _remaining(deadline) > 0.2:
            lines = _fetch_meting_lrc("netease", clean_rid, deadline, proxy=proxy)
    elif src == "qq" and clean_rid:
        lines = _fetch_qq_lrc(clean_rid, deadline, proxy=proxy)
        if not lines and _remaining(deadline) > 0.2:
            lines = _fetch_meting_lrc("tencent", clean_rid, deadline, proxy=proxy)
    elif src == "kw" and clean_rid:
        lines = _fetch_meting_lrc("kuwo", clean_rid, deadline, proxy=proxy)
    elif src == "kg" and clean_rid:
        lines = _fetch_meting_lrc("kugou", clean_rid, deadline, proxy=proxy)
    elif not src and clean_rid:
        if _DIGITS_RE.fullmatch(clean_rid):
            lines = _fetch_netease_lrc(clean_rid, deadline, proxy=proxy)
            if not lines and _remaining(deadline) > 0.2:
                lines = _fetch_meting_lrc("netease", clean_rid, deadline, proxy=proxy)
        elif _QQ_MID_RE.fullmatch(clean_rid):
            lines = _fetch_qq_lrc(clean_rid, deadline, proxy=proxy)
            if not lines and _remaining(deadline) > 0.2:
                lines = _fetch_meting_lrc("tencent", clean_rid, deadline, proxy=proxy)
    return lines


def _search_netease_bilingual_lrc(
    title: str,
    artist: str,
    deadline: float,
    *,
    duration_s: float = 0.0,
    proxy: str | None = None,
) -> list[LrcLine]:
    if _remaining(deadline) <= 0.2 or is_qing_node_tripped("music.163.com"):
        return []
    wy_id = _lookup_netease_song_id(title, artist, deadline, duration_s=duration_s, proxy=proxy)
    if not wy_id or _remaining(deadline) <= 0.15:
        return []
    lines = _fetch_netease_lrc(wy_id, deadline, proxy=proxy)
    if not lines and _remaining(deadline) > 0.15:
        lines = _fetch_meting_lrc("netease", wy_id, deadline, proxy=proxy)
    return lines


def _search_qq_bilingual_lrc(
    title: str,
    artist: str,
    deadline: float,
    *,
    duration_s: float = 0.0,
    proxy: str | None = None,
) -> list[LrcLine]:
    if _remaining(deadline) <= 0.2:
        return []
    qq_mid = _lookup_qq_songmid(title, artist, deadline, duration_s=duration_s, proxy=proxy)
    if not qq_mid or _remaining(deadline) <= 0.15:
        return []
    lines = _fetch_qq_lrc(qq_mid, deadline, proxy=proxy)
    if not lines and _remaining(deadline) > 0.15:
        lines = _fetch_meting_lrc("tencent", qq_mid, deadline, proxy=proxy)
    return lines


def fetch_lyrics_for_track(
    title: str,
    artist: str = "",
    *,
    source: str = "",
    rid: str = "",
    duration_s: float | int = 0,
    album: str = "",
    timeout: float = _DEFAULT_TIMEOUT_S,
    proxy: str | None = None,
) -> list[LrcLine]:
    """Fetch synced .lrc (or graceful plain-lyric fallback) via overseas-friendly LRCLIB + NetEase/QQ/Meting.

    - Skips vocal lyric lookup for pure-instrumental classical works and acoustic reference/calibration audio.
    - Guards all LRCLIB / NetEase / QQ search hits with :func:`_is_lyrics_candidate_match`.
    - Supports bilingual translation merging (NetEase ``tlyric`` and QQ ``trans``),
      LRCLIB ``/api/search`` + ``/api/get`` with ``<= 5s`` duration scoring, per-host circuit breakers,
      tight ``2.5s`` default timeout, and optional explicit HTTP(S) proxy routing.
    Never raises; returns ``[]`` on offline, timeout, instrumental, or missing lyrics.
    """
    try:
        clean_title = str(title or "").strip()
        clean_artist = str(artist or "").strip()
        clean_album = str(album or "").strip()
        src = str(source or "").strip().lower()
        if src in ("qing_tx", "tx", "tencent"):
            src = "qq"
        elif src in ("qing_wy", "netease"):
            src = "wy"
        elif src in ("qing_kw", "kuwo"):
            src = "kw"
        elif src in ("qing_kg", "kugou"):
            src = "kg"
        clean_rid = str(rid or "").strip()
        clean_proxy = str(proxy or "").strip() or None
        target_dur = (
            float(duration_s)
            if (isinstance(duration_s, (int, float)) and not isinstance(duration_s, bool) and math.isfinite(duration_s) and duration_s > 0)
            else 0.0
        )

        if not clean_title and not clean_rid:
            return []

        # Skip vocal lyric lookup for obviously pure-instrumental classical works & reference WAVs
        if is_instrumental_track(clean_title, clean_artist, clean_album):
            return []

        dur_key = str(int(round(target_dur))) if target_dur > 0 else ""
        cache_key = (
            src,
            clean_rid,
            clean_title.casefold(),
            clean_artist.casefold(),
            dur_key,
            clean_proxy or "",
        )
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached

        budget = max(0.2, min(float(timeout or _DEFAULT_TIMEOUT_S), 12.0))
        deadline = time.monotonic() + budget
        lines: list[LrcLine] = []
        lrclib_plain_backup: list[LrcLine] = []

        has_platform_rid = bool(clean_rid) and (
            src in _PLATFORM_SOURCES
            or (not src and bool(_DIGITS_RE.fullmatch(clean_rid) or _QQ_MID_RE.fullmatch(clean_rid)))
        )

        # 1. Concurrent Dual-Insurance: Platform/Meting by verified platform rid || LRCLIB
        if has_platform_rid and clean_title:
            pool = ThreadPoolExecutor(max_workers=2)
            try:
                fut_primary = pool.submit(
                    _fetch_primary_platform_lrc,
                    src,
                    clean_rid,
                    deadline,
                    proxy=clean_proxy,
                )
                fut_lrclib = pool.submit(
                    _fetch_lrclib_with_kind,
                    clean_title,
                    clean_artist,
                    deadline,
                    duration_s=target_dur,
                    album=clean_album,
                    proxy=clean_proxy,
                )
                done, _pending = futures_wait(
                    (fut_primary, fut_lrclib),
                    timeout=max(0.05, _remaining(deadline)),
                    return_when=FIRST_COMPLETED,
                )
                primary_lines: list[LrcLine] = []
                lrc_lines: list[LrcLine] = []
                lrc_synced = False

                if fut_primary in done:
                    try:
                        primary_lines = fut_primary.result() or []
                    except Exception:
                        primary_lines = []
                    if primary_lines:
                        lines = primary_lines
                    else:
                        rem = _remaining(deadline)
                        if rem > 0.02 or fut_lrclib.done():
                            try:
                                lrc_lines, lrc_synced = fut_lrclib.result(timeout=max(0.02, rem))
                                if lrc_lines and lrc_synced:
                                    lines = lrc_lines
                                elif lrc_lines:
                                    lrclib_plain_backup = lrc_lines
                            except (FuturesTimeoutError, Exception):
                                pass
                elif fut_lrclib in done:
                    try:
                        lrc_lines, lrc_synced = fut_lrclib.result()
                    except Exception:
                        lrc_lines, lrc_synced = [], False
                    if lrc_lines and lrc_synced:
                        if _has_bilingual_lines(lrc_lines):
                            lines = lrc_lines
                        else:
                            # Fast overseas LRCLIB hit: give primary a brief grace window for bilingual tlyric/trans
                            grace = min(_BILINGUAL_GRACE_S, max(0.02, _remaining(deadline)))
                            try:
                                primary_lines = fut_primary.result(timeout=grace) or []
                            except (FuturesTimeoutError, Exception):
                                primary_lines = []
                            lines = primary_lines if primary_lines else lrc_lines
                    else:
                        if lrc_lines:
                            lrclib_plain_backup = lrc_lines
                        rem = _remaining(deadline)
                        if rem > 0.02 or fut_primary.done():
                            try:
                                primary_lines = fut_primary.result(timeout=max(0.02, rem)) or []
                                if primary_lines:
                                    lines = primary_lines
                            except (FuturesTimeoutError, Exception):
                                pass
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
        elif has_platform_rid:
            lines = _fetch_primary_platform_lrc(src, clean_rid, deadline, proxy=clean_proxy)
        elif clean_title and _remaining(deadline) > 0.15:
            # Concurrent overseas race: LRCLIB (/api/search + /api/get) || NetEase bilingual (lrc + tlyric)
            if not is_qing_node_tripped("music.163.com"):
                pool_no_rid = ThreadPoolExecutor(max_workers=2)
                try:
                    fut_lrclib = pool_no_rid.submit(
                        _fetch_lrclib_with_kind,
                        clean_title,
                        clean_artist,
                        deadline,
                        duration_s=target_dur,
                        album=clean_album,
                        proxy=clean_proxy,
                    )
                    fut_wy = pool_no_rid.submit(
                        _search_netease_bilingual_lrc,
                        clean_title,
                        clean_artist,
                        deadline,
                        duration_s=target_dur,
                        proxy=clean_proxy,
                    )
                    done, _pending = futures_wait(
                        (fut_lrclib, fut_wy),
                        timeout=max(0.05, _remaining(deadline)),
                        return_when=FIRST_COMPLETED,
                    )
                    wy_lines: list[LrcLine] = []
                    lrc_lines: list[LrcLine] = []
                    lrc_synced = False

                    if fut_wy in done:
                        try:
                            wy_lines = fut_wy.result() or []
                        except Exception:
                            wy_lines = []
                        if wy_lines:
                            lines = wy_lines
                        else:
                            rem = _remaining(deadline)
                            if rem > 0.02 or fut_lrclib.done():
                                try:
                                    lrc_lines, lrc_synced = fut_lrclib.result(timeout=max(0.02, rem))
                                    if lrc_lines and lrc_synced:
                                        lines = lrc_lines
                                    elif lrc_lines:
                                        lrclib_plain_backup = lrc_lines
                                except (FuturesTimeoutError, Exception):
                                    pass
                    elif fut_lrclib in done:
                        try:
                            lrc_lines, lrc_synced = fut_lrclib.result()
                        except Exception:
                            lrc_lines, lrc_synced = [], False
                        if lrc_lines and lrc_synced:
                            if _has_bilingual_lines(lrc_lines) or _lines_contain_hanzi(lrc_lines):
                                lines = lrc_lines
                            else:
                                grace = min(_BILINGUAL_ENRICH_GRACE_S, max(0.02, _remaining(deadline)))
                                try:
                                    wy_lines = fut_wy.result(timeout=grace) or []
                                except (FuturesTimeoutError, Exception):
                                    wy_lines = []
                                lines = wy_lines if (wy_lines and _has_bilingual_lines(wy_lines)) else lrc_lines
                        else:
                            if lrc_lines:
                                lrclib_plain_backup = lrc_lines
                            rem = _remaining(deadline)
                            if rem > 0.02 or fut_wy.done():
                                try:
                                    wy_lines = fut_wy.result(timeout=max(0.02, rem)) or []
                                    if wy_lines:
                                        lines = wy_lines
                                except (FuturesTimeoutError, Exception):
                                    pass
                finally:
                    pool_no_rid.shutdown(wait=False, cancel_futures=True)
            else:
                lrc_lines, is_synced = _fetch_lrclib_with_kind(
                    clean_title,
                    clean_artist,
                    deadline,
                    duration_s=target_dur,
                    album=clean_album,
                    proxy=clean_proxy,
                )
                if lrc_lines and is_synced:
                    lines = lrc_lines
                elif lrc_lines:
                    lrclib_plain_backup = lrc_lines

        # 2. NetEase / QQ search fallback when synced lyrics still missed
        if not lines and clean_title and _remaining(deadline) > 0.2:
            if has_platform_rid and not is_qing_node_tripped("music.163.com"):
                pool2 = ThreadPoolExecutor(max_workers=2)
                try:
                    fut_wy = pool2.submit(
                        _search_netease_bilingual_lrc,
                        clean_title,
                        clean_artist,
                        deadline,
                        duration_s=target_dur,
                        proxy=clean_proxy,
                    )
                    fut_qq = pool2.submit(
                        _search_qq_bilingual_lrc,
                        clean_title,
                        clean_artist,
                        deadline,
                        duration_s=target_dur,
                        proxy=clean_proxy,
                    )
                    done2, _pending2 = futures_wait(
                        (fut_wy, fut_qq),
                        timeout=max(0.05, _remaining(deadline)),
                        return_when=FIRST_COMPLETED,
                    )
                    first_res: list[LrcLine] = []
                    other_fut = None
                    if fut_wy in done2:
                        try:
                            first_res = fut_wy.result() or []
                        except Exception:
                            first_res = []
                        other_fut = fut_qq
                    elif fut_qq in done2:
                        try:
                            first_res = fut_qq.result() or []
                        except Exception:
                            first_res = []
                        other_fut = fut_wy

                    if first_res and _has_bilingual_lines(first_res):
                        lines = first_res
                    elif first_res:
                        lines = first_res
                        if other_fut is not None and _remaining(deadline) > 0.05:
                            try:
                                other_res = other_fut.result(timeout=min(_BILINGUAL_GRACE_S, _remaining(deadline))) or []
                                if other_res and _has_bilingual_lines(other_res):
                                    lines = other_res
                            except (FuturesTimeoutError, Exception):
                                pass
                    elif other_fut is not None:
                        rem2 = _remaining(deadline)
                        if rem2 > 0.02 or other_fut.done():
                            try:
                                lines = other_fut.result(timeout=max(0.02, rem2)) or []
                            except (FuturesTimeoutError, Exception):
                                lines = []
                finally:
                    pool2.shutdown(wait=False, cancel_futures=True)
            else:
                lines = _search_qq_bilingual_lrc(
                    clean_title,
                    clean_artist,
                    deadline,
                    duration_s=target_dur,
                    proxy=clean_proxy,
                )

        # 3. Graceful fallback to LRCLIB plainLyrics when no synced timestamps exist anywhere
        if not lines and lrclib_plain_backup:
            lines = lrclib_plain_backup

        _cache_put(cache_key, lines)
        return lines
    except Exception:
        return []


def format_lrc_lines(lines: Sequence[LrcLine | dict[str, Any]]) -> str:
    """Serialize ``LrcLine`` (or bilingual dict) entries into canonical synced ``.lrc`` text.

    Preserves exact millisecond precision (``[mm:ss.xx]`` when centisecond-aligned,
    ``[mm:ss.xxx]`` otherwise) and repeats the timestamp for bilingual translation rows
    so standard LRC players and :func:`parse_lrc_text` roundtrip cleanly.
    """
    if not lines:
        return ""
    out: list[str] = []
    for entry in lines:
        if isinstance(entry, dict):
            raw_ms = entry.get("time_ms", 0)
            orig = str(entry.get("text") or "").strip()
            trans = str(entry.get("translation") or "").strip()
            parts = [seg.strip() for seg in orig.splitlines() if seg.strip()]
            if trans:
                parts.extend(seg.strip() for seg in trans.splitlines() if seg.strip())
        else:
            raw_ms = getattr(entry, "time_ms", 0)
            raw_text = str(getattr(entry, "text", "") or "")
            parts = [seg.strip() for seg in raw_text.splitlines() if seg.strip()]
        if not parts:
            continue
        try:
            ts_ms = max(0, int(raw_ms))
        except (TypeError, ValueError):
            ts_ms = 0
        mins, rem = divmod(ts_ms, 60_000)
        secs, ms = divmod(rem, 1000)
        tag = f"[{mins:02d}:{secs:02d}.{ms // 10:02d}]" if (ms % 10 == 0) else f"[{mins:02d}:{secs:02d}.{ms:03d}]"
        for part in parts:
            out.append(f"{tag}{part}")
    return "\n".join(out)


__all__ = [
    "active_lrc_index",
    "clear_lyrics_cache",
    "fetch_lyrics_for_track",
    "format_lrc_lines",
    "is_instrumental_track",
    "merge_bilingual_lrc",
    "plain_lyrics_to_lrc_lines",
    "score_lrclib_candidate",
    "select_best_lrclib_lyrics",
]
