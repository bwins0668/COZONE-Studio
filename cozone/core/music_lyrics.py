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
import html
import json
import re
import threading
import time
from urllib.parse import urlencode

import requests

from .live_catalog import PublicHTTPURLError, validate_public_http_url
from .media_transport import fetch_metadata
from .music_artwork import _fetch_json_pinned
from .music_library_store import LrcLine, parse_lrc_text

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_MAX_LYRIC_BYTES = 256 * 1024
_CACHE_MAX = 256
_MISS_TTL_S = 120.0
_HIT_TTL_S = 1800.0
_BILINGUAL_TOLERANCE_MS = 150

_DIGITS_RE = re.compile(r"^[0-9]{1,20}$")
_QQ_MID_RE = re.compile(r"^[A-Za-z0-9]{8,32}$")
_JSONP_RE = re.compile(r"^\s*[A-Za-z0-9_$.]+\((.*)\)\s*;?\s*$", re.S)

_METING_ENDPOINTS = (
    "https://api.injahow.cn/meting/",
    "https://api.qijieya.cn/meting/",
)

_CACHE_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple[str, str, str, str, str], tuple[float, tuple[LrcLine, ...]]] = OrderedDict()


def clear_lyrics_cache() -> None:
    """Clear the in-memory bounded LRU lyrics cache."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _cache_get(key: tuple[str, str, str, str, str]) -> list[LrcLine] | None:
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


def _cache_put(key: tuple[str, str, str, str, str], lines: list[LrcLine]) -> None:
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
    except Exception:
        return ""
    if getattr(resp, "status", 0) != 200:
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


def merge_bilingual_lrc(
    main_lines: list[LrcLine],
    trans_lines: list[LrcLine],
    *,
    tolerance_ms: int = _BILINGUAL_TOLERANCE_MS,
) -> list[LrcLine]:
    """Merge matching translation LRC lines into main lines as ``orig\\ntrans``."""
    if not main_lines or not trans_lines:
        return list(main_lines)

    clean_trans: list[LrcLine] = []
    for item in trans_lines:
        txt = str(item.text or "").strip()
        if not txt or txt in ("//", "/", "-"):
            continue
        clean_trans.append(LrcLine(time_ms=item.time_ms, text=txt))
    if not clean_trans:
        return list(main_lines)

    exact_map: dict[int, str] = {}
    for item in clean_trans:
        exact_map.setdefault(item.time_ms, item.text)

    used_indices: set[int] = set()
    merged: list[LrcLine] = []
    for line in main_lines:
        m_text = str(line.text or "").strip()
        t_text = exact_map.get(line.time_ms, "")
        if not t_text:
            best_idx = -1
            best_diff = tolerance_ms + 1
            for idx, cand in enumerate(clean_trans):
                if idx in used_indices:
                    continue
                diff = abs(cand.time_ms - line.time_ms)
                if diff <= tolerance_ms and diff < best_diff:
                    best_diff = diff
                    best_idx = idx
            if best_idx >= 0:
                used_indices.add(best_idx)
                t_text = clean_trans[best_idx].text

        if t_text and t_text.casefold() != m_text.casefold():
            merged.append(LrcLine(time_ms=line.time_ms, text=f"{m_text}\n{t_text}"))
        else:
            merged.append(line)
    return merged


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
            return merge_bilingual_lrc(main_lines, trans_lines)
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
            return merge_bilingual_lrc(main_lines, trans_lines)
    return main_lines


def _fetch_meting_lrc(server: str, rid: str, deadline: float, *, proxy: str | None = None) -> list[LrcLine]:
    if server not in ("netease", "tencent") or not rid:
        return []
    if server == "netease" and not _DIGITS_RE.fullmatch(rid):
        return []
    if server == "tencent" and not _QQ_MID_RE.fullmatch(rid):
        return []
    query = urlencode({"server": server, "type": "lrc", "id": rid})
    for base in _METING_ENDPOINTS:
        if _remaining(deadline) <= 0.15:
            break
        raw = _fetch_lrc_plain_safe(
            f"{base}?{query}", referer=base, deadline=deadline, cap_s=1.6, proxy=proxy
        )
        if raw and "[" in raw and "]" in raw:
            lines = parse_lrc_text(html.unescape(raw))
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


def _fetch_lrclib_lrc(
    title: str, artist: str, deadline: float, *, proxy: str | None = None
) -> list[LrcLine]:
    clean_title = str(title or "").strip()[:160]
    clean_artist = str(artist or "").strip()[:160]
    if not clean_title:
        return []

    if clean_artist and _remaining(deadline) > 0.25:
        url = "https://lrclib.net/api/get?" + urlencode(
            {"track_name": clean_title, "artist_name": clean_artist}
        )
        data = _fetch_json_safe(
            url, referer="https://lrclib.net/", deadline=deadline, cap_s=1.5, proxy=proxy
        )
        if isinstance(data, dict):
            synced = data.get("syncedLyrics")
            if isinstance(synced, str) and synced.strip():
                lines = parse_lrc_text(synced)
                if lines:
                    return lines

    if _remaining(deadline) <= 0.25:
        return []
    q = f"{clean_title} {clean_artist}".strip()
    search_url = "https://lrclib.net/api/search?" + urlencode({"q": q[:200]})
    rows = _fetch_json_safe(
        search_url, referer="https://lrclib.net/", deadline=deadline, cap_s=1.5, proxy=proxy
    )
    if isinstance(rows, list):
        for row in rows[:8]:
            if not isinstance(row, dict):
                continue
            synced = row.get("syncedLyrics")
            if isinstance(synced, str) and synced.strip():
                lines = parse_lrc_text(synced)
                if lines:
                    return lines
    return []


def fetch_lyrics_for_track(
    title: str,
    artist: str = "",
    *,
    source: str = "",
    rid: str = "",
    timeout: float = 4.0,
    proxy: str | None = None,
) -> list[LrcLine]:
    """Fetch synced .lrc lyrics via NetEase / QQ / Meting / LRCLIB with hard timeout and LRU cache.

    Supports bilingual translation merging (QQ ``trans`` and NetEase ``tlyric``)
    and optional explicit HTTP(S) proxy routing via ``Session(trust_env=False)``.
    Never raises; returns ``[]`` on offline, timeout, or missing synced lyrics.
    """
    try:
        clean_title = str(title or "").strip()
        clean_artist = str(artist or "").strip()
        src = str(source or "").strip().lower()
        if src in ("qing_tx", "tx"):
            src = "qq"
        elif src in ("qing_wy",):
            src = "wy"
        elif src in ("qing_kw",):
            src = "kw"
        clean_rid = str(rid or "").strip()
        clean_proxy = str(proxy or "").strip() or None

        if not clean_title and not clean_rid:
            return []

        cache_key = (src, clean_rid, clean_title.casefold(), clean_artist.casefold(), clean_proxy or "")
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached

        budget = max(0.2, min(float(timeout or 4.0), 12.0))
        deadline = time.monotonic() + budget
        lines: list[LrcLine] = []

        # 1. Direct provider lookup by rid (+ Meting fallback for same provider)
        if src == "wy" and clean_rid:
            lines = _fetch_netease_lrc(clean_rid, deadline, proxy=clean_proxy)
            if not lines and _remaining(deadline) > 0.2:
                lines = _fetch_meting_lrc("netease", clean_rid, deadline, proxy=clean_proxy)
        elif src == "qq" and clean_rid:
            lines = _fetch_qq_lrc(clean_rid, deadline, proxy=clean_proxy)
            if not lines and _remaining(deadline) > 0.2:
                lines = _fetch_meting_lrc("tencent", clean_rid, deadline, proxy=clean_proxy)
        elif clean_rid:
            if _DIGITS_RE.fullmatch(clean_rid):
                lines = _fetch_netease_lrc(clean_rid, deadline, proxy=clean_proxy)
                if not lines and _remaining(deadline) > 0.2:
                    lines = _fetch_meting_lrc("netease", clean_rid, deadline, proxy=clean_proxy)
            elif _QQ_MID_RE.fullmatch(clean_rid):
                lines = _fetch_qq_lrc(clean_rid, deadline, proxy=clean_proxy)
                if not lines and _remaining(deadline) > 0.2:
                    lines = _fetch_meting_lrc("tencent", clean_rid, deadline, proxy=clean_proxy)

        # 2. LRCLIB fallback by title + artist
        if not lines and clean_title and _remaining(deadline) > 0.2:
            lines = _fetch_lrclib_lrc(clean_title, clean_artist, deadline, proxy=clean_proxy)

        # 3. QQ songmid lookup fallback (especially when source != "qq" or rid missing)
        if not lines and clean_title and _remaining(deadline) > 0.2:
            qq_mid = _lookup_qq_songmid(clean_title, clean_artist, deadline, proxy=clean_proxy)
            if qq_mid and _remaining(deadline) > 0.15:
                lines = _fetch_qq_lrc(qq_mid, deadline, proxy=clean_proxy)
                if not lines and _remaining(deadline) > 0.15:
                    lines = _fetch_meting_lrc("tencent", qq_mid, deadline, proxy=clean_proxy)

        _cache_put(cache_key, lines)
        return lines
    except Exception:
        return []


__all__ = ["clear_lyrics_cache", "fetch_lyrics_for_track", "merge_bilingual_lrc"]
