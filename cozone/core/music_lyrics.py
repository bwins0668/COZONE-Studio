"""SSRF-safe synced .lrc lyrics fetcher (NetEase / QQ Music / Meting / LRCLIB) with bounded LRU cache.

Supports bilingual translation merging (QQ ``trans`` and NetEase ``tlyric``),
Meting public lyric fallback (``api.injahow.cn`` / ``api.qijieya.cn``), and
QQ ``songmid`` search lookup when direct ID / LRCLIB lookups miss.

All network requests go through :func:`cozone.core.media_transport.fetch_metadata`
with a strict 4.0s default wall-clock budget. Offline or upstream errors always
return ``[]`` cleanly and never raise.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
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

from .live_catalog import PublicHTTPURLError, validate_public_http_url
from .media_transport import fetch_metadata
from .music_artwork import _fetch_json_pinned
from .music_library_store import LrcLine, parse_lrc_text
from .qing_music_provider import is_qing_node_tripped, trip_qing_node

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

_DIGITS_RE = re.compile(r"^[0-9]{1,20}$")
_QQ_MID_RE = re.compile(r"^[A-Za-z0-9]{8,32}$")
_JSONP_RE = re.compile(r"^\s*[A-Za-z0-9_$.]+\((.*)\)\s*;?\s*$", re.S)
_PRECISE_LRC_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d+))?\]")
_ENHANCED_WORD_TAG_RE = re.compile(r"<\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?>")
_SEPARATORS_RE = re.compile(r"[\W_]+", re.UNICODE)
_BRACKET_NOISE_RE = re.compile(r"\s*[\(\[（【《][^)\]）】》]{1,48}[\)\]）】》]\s*", re.UNICODE)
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
    return sess


def _fetch_lrc_plain_safe(
    url: str,
    *,
    referer: str,
    deadline: float,
    cap_s: float = 2.0,
    proxy: str | None = None,
) -> str:
    rem = _remaining(deadline)
    if rem <= 0.12:
        return ""
    budget = min(rem, cap_s)
    clean_proxy = str(proxy or "").strip() or None
    if clean_proxy:
        try:
            validated = validate_public_http_url(url, resolve_dns=False)
        except PublicHTTPURLError:
            return ""
        headers = {"User-Agent": _UA}
        if referer:
            headers["Referer"] = referer
        sess = _make_proxy_session(clean_proxy)
        try:
            with sess.get(
                validated,
                headers=headers,
                stream=True,
                timeout=(min(budget, 3.0), budget),
                allow_redirects=False,
            ) as resp:
                if resp.status_code != 200:
                    if resp.status_code == 403 or 500 <= resp.status_code < 600:
                        trip_qing_node(validated)
                    return ""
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
        except Exception:
            return ""
        finally:
            sess.close()
    try:
        resp = fetch_metadata(
            url,
            referer=referer,
            timeout=budget,
            io_timeout=budget,
            max_bytes=_MAX_LYRIC_BYTES,
            user_agent=_UA,
        )
    except Exception as exc:
        msg = str(exc)
        if "HTTP 403" in msg or any(f"HTTP {c}" in msg for c in (500, 502, 503, 504, 522)):
            trip_qing_node(url)
        return ""
    status = getattr(resp, "status", 0)
    if status != 200:
        if status == 403 or 500 <= int(status) < 600:
            trip_qing_node(url)
        return ""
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
    cap_s: float = 2.2,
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


def _fetch_netease_lrc(rid: str, deadline: float, *, proxy: str | None = None) -> list[LrcLine]:
    if not _DIGITS_RE.fullmatch(rid):
        return []
    url = f"https://music.163.com/api/song/lyric?id={rid}&lv=1&kv=1&tv=-1"
    data = _fetch_json_safe(url, referer="https://music.163.com/", deadline=deadline, proxy=proxy)
    if not isinstance(data, dict):
        return []
    lrc_obj = data.get("lrc")
    raw = lrc_obj.get("lyric") if isinstance(lrc_obj, dict) else ""
    if not isinstance(raw, str) or not raw.strip():
        return []
    main_lines = parse_lrc_text(html.unescape(raw))
    if not main_lines:
        return []
    tlyric_obj = data.get("tlyric")
    trans_raw = tlyric_obj.get("lyric") if isinstance(tlyric_obj, dict) else ""
    if isinstance(trans_raw, str) and trans_raw.strip():
        trans_lines = parse_lrc_text(html.unescape(trans_raw))
        if trans_lines:
            return merge_bilingual_lrc(main_lines, trans_lines, tolerance_ms=_BILINGUAL_TOLERANCE_MS)
    return main_lines


def _fetch_qq_lrc(rid: str, deadline: float, *, proxy: str | None = None) -> list[LrcLine]:
    if not _QQ_MID_RE.fullmatch(rid):
        return []
    url = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg?" + urlencode(
        {"songmid": rid, "format": "json", "nobase64": "1"}
    )
    data = _fetch_json_safe(url, referer="https://y.qq.com/", deadline=deadline, proxy=proxy)
    if not isinstance(data, dict):
        return []
    raw = data.get("lyric")
    if not isinstance(raw, str) or not raw.strip():
        return []
    main_lines = parse_lrc_text(_decode_maybe_base64_lrc(raw))
    if not main_lines:
        return []
    trans_raw = data.get("trans")
    if isinstance(trans_raw, str) and trans_raw.strip():
        trans_lines = parse_lrc_text(_decode_maybe_base64_lrc(trans_raw))
        if trans_lines:
            return merge_bilingual_lrc(main_lines, trans_lines, tolerance_ms=_BILINGUAL_TOLERANCE_MS)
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
            f"{base}{sep}{query}", referer=base, deadline=deadline, cap_s=1.6, proxy=proxy
        )
        if raw and len(raw.encode("utf-8")) > 24 and "[" in raw and "]" in raw:
            lines = _parse_and_clean_synced_lrc(raw)
            if lines:
                return lines
    return []


def _lookup_qq_songmid(title: str, artist: str, deadline: float, *, proxy: str | None = None) -> str:
    clean_title = str(title or "").strip()[:120]
    clean_artist = str(artist or "").strip()[:120]
    q = f"{clean_title} {clean_artist}".strip()
    if not q or _remaining(deadline) <= 0.2:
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
    clean_proxy = str(proxy or "").strip() or None
    data: dict | list | None = None
    if clean_proxy:
        sess = _make_proxy_session(clean_proxy)
        try:
            resp = sess.post(
                "https://u.y.qq.com/cgi-bin/musicu.fcg",
                json=payload,
                headers={"User-Agent": _UA, "Referer": "https://y.qq.com/"},
                timeout=(min(rem, 2.0), min(rem, 2.0)),
                allow_redirects=False,
            )
            if resp.status_code == 200 and resp.content:
                data = json.loads(resp.content[:_MAX_LYRIC_BYTES].decode("utf-8-sig", errors="replace"))
        except Exception:
            data = None
        finally:
            sess.close()
    else:
        data = _fetch_json_pinned(
            "https://u.y.qq.com/cgi-bin/musicu.fcg",
            method="POST",
            payload=payload,
            referer="https://y.qq.com/",
            timeout=min(rem, 2.0),
        )
    if not isinstance(data, dict):
        return ""
    songs = (data.get("req") or {}).get("data", {}).get("body", {}).get("song", {}).get("list") or []
    if not isinstance(songs, list):
        return ""
    t_norm = clean_title.casefold()
    a_norm = clean_artist.casefold()
    best_mid = ""
    best_score = -1
    for song in songs[:5]:
        if not isinstance(song, dict):
            continue
        mid = str(song.get("mid") or "").strip()
        if not mid or not _QQ_MID_RE.fullmatch(mid):
            continue
        score = 0
        s_name = str(song.get("name") or song.get("title") or "").casefold()
        singers = " ".join(
            str(sg.get("name") or "") for sg in (song.get("singer") or []) if isinstance(sg, dict)
        ).casefold()
        if t_norm and t_norm in s_name:
            score += 2
        if a_norm and a_norm in singers:
            score += 2
        if score > best_score:
            best_score = score
            best_mid = mid
    return best_mid


def _norm_lyric_token(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return _SEPARATORS_RE.sub("", text)


def _base_lyric_title(title: str) -> str:
    raw = unicodedata.normalize("NFKC", str(title or "")).strip()
    if not raw:
        return ""
    stripped = _BRACKET_NOISE_RE.sub(" ", raw)
    norm = _norm_lyric_token(stripped)
    return norm if norm else _norm_lyric_token(raw)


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
    """Score an LRCLIB search candidate by title, artist, and <=5s duration precision."""
    if not isinstance(row, dict):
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

    cand_title = _norm_lyric_token(track_raw)
    cand_base = _base_lyric_title(track_raw)

    score = 0.0
    if want_title and cand_title == want_title:
        score += 50.0
    elif want_base and cand_base == want_base:
        score += 44.0
    elif want_base and cand_base and (want_base in cand_base or cand_base in want_base):
        score += 24.0
    elif want_title and cand_title and (want_title in cand_title or cand_title in want_title):
        score += 20.0
    else:
        return -1e9

    want_artist = _norm_lyric_token(artist)
    cand_artist = _norm_lyric_token(artist_raw)
    if want_artist:
        artist_tokens = [
            _norm_lyric_token(tok)
            for tok in re.split(r"[\s/,、&+;]+", str(artist or ""))
            if len(_norm_lyric_token(tok)) >= 2
        ]
        if cand_artist == want_artist:
            score += 35.0
        elif cand_artist and (
            want_artist in cand_artist
            or cand_artist in want_artist
            or any(tok in cand_artist for tok in artist_tokens)
        ):
            score += 24.0
        elif cand_artist:
            score -= 30.0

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
            if s_lines:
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
            if p_lines:
                plain_matches.append((meta_score, -idx, p_lines))

    if synced_matches:
        best_synced = max(synced_matches, key=lambda item: (item[0], item[1]))
        return best_synced[2], True
    if plain_matches:
        best_plain = max(plain_matches, key=lambda item: (item[0], item[1]))
        return best_plain[2], False
    return [], False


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
    if not clean_title or _remaining(deadline) <= 0.2:
        return [], False

    queries: list[dict[str, str]] = []
    q_combined = f"{clean_title} {clean_artist}".strip()
    queries.append({"q": q_combined[:200]})
    if clean_artist:
        queries.append({"track_name": clean_title, "artist_name": clean_artist})
    base_only = unicodedata.normalize("NFKC", clean_title)
    base_stripped = _BRACKET_NOISE_RE.sub(" ", base_only).strip()
    if base_stripped and base_stripped != clean_title:
        queries.append({"q": f"{base_stripped} {clean_artist}".strip()[:200]})

    fallback_plain: list[LrcLine] = []
    seen_qs: set[str] = set()
    for params in queries:
        if _remaining(deadline) <= 0.2:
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
    elif clean_rid:
        if _DIGITS_RE.fullmatch(clean_rid):
            lines = _fetch_netease_lrc(clean_rid, deadline, proxy=proxy)
            if not lines and _remaining(deadline) > 0.2:
                lines = _fetch_meting_lrc("netease", clean_rid, deadline, proxy=proxy)
        elif _QQ_MID_RE.fullmatch(clean_rid):
            lines = _fetch_qq_lrc(clean_rid, deadline, proxy=proxy)
            if not lines and _remaining(deadline) > 0.2:
                lines = _fetch_meting_lrc("tencent", clean_rid, deadline, proxy=proxy)
    return lines


def fetch_lyrics_for_track(
    title: str,
    artist: str = "",
    *,
    source: str = "",
    rid: str = "",
    duration_s: float | int = 0,
    album: str = "",
    timeout: float = 4.0,
    proxy: str | None = None,
) -> list[LrcLine]:
    """Fetch synced .lrc (or graceful plain-lyric fallback) via concurrent Platform/Meting + LRCLIB dual-insurance.

    Supports bilingual translation merging (QQ ``trans`` and NetEase ``tlyric``),
    LRCLIB ``syncedLyrics`` -> ``plainLyrics`` fallback with ``<= 5s`` duration scoring,
    and optional explicit HTTP(S) proxy routing via ``Session(trust_env=False)``.
    Never raises; returns ``[]`` on offline, timeout, or missing lyrics.
    """
    try:
        clean_title = str(title or "").strip()
        clean_artist = str(artist or "").strip()
        clean_album = str(album or "").strip()
        src = str(source or "").strip().lower()
        if src in ("qing_tx", "tx"):
            src = "qq"
        elif src == "qing_wy":
            src = "wy"
        elif src == "qing_kw":
            src = "kw"
        elif src == "qing_kg":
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

        budget = max(0.2, min(float(timeout or 4.0), 12.0))
        deadline = time.monotonic() + budget
        lines: list[LrcLine] = []
        lrclib_plain_backup: list[LrcLine] = []

        # 1. Concurrent Dual-Insurance: Platform/Meting by rid || LRCLIB open search
        if clean_rid and clean_title:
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
                try:
                    lines = fut_primary.result(timeout=max(0.05, _remaining(deadline)))
                except (FuturesTimeoutError, Exception):
                    lines = []

                if not lines:
                    rem = _remaining(deadline)
                    if rem > 0.02 or fut_lrclib.done():
                        try:
                            lrc_lines, is_synced = fut_lrclib.result(timeout=max(0.02, rem))
                            if lrc_lines and is_synced:
                                lines = lrc_lines
                            elif lrc_lines:
                                lrclib_plain_backup = lrc_lines
                        except (FuturesTimeoutError, Exception):
                            pass
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
        elif clean_rid:
            lines = _fetch_primary_platform_lrc(src, clean_rid, deadline, proxy=clean_proxy)
        elif clean_title and _remaining(deadline) > 0.2:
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

        # 2. QQ songmid lookup fallback when primary/LRCLIB synced missed
        if not lines and clean_title and _remaining(deadline) > 0.2:
            qq_mid = _lookup_qq_songmid(clean_title, clean_artist, deadline, proxy=clean_proxy)
            if qq_mid and _remaining(deadline) > 0.15:
                lines = _fetch_qq_lrc(qq_mid, deadline, proxy=clean_proxy)
                if not lines and _remaining(deadline) > 0.15:
                    lines = _fetch_meting_lrc("tencent", qq_mid, deadline, proxy=clean_proxy)

        # 3. Graceful fallback to LRCLIB plainLyrics when no synced timestamps exist anywhere
        if not lines and lrclib_plain_backup:
            lines = lrclib_plain_backup

        _cache_put(cache_key, lines)
        return lines
    except Exception:
        return []


__all__ = [
    "clear_lyrics_cache",
    "fetch_lyrics_for_track",
    "merge_bilingual_lrc",
    "plain_lyrics_to_lrc_lines",
    "score_lrclib_candidate",
    "select_best_lrclib_lyrics",
]
