"""QingTing-style music lines backed by public catalogue and resolver endpoints.

The imported QingTing file only declares line names and host callback symbols; it
carries no callable media endpoint. This adapter implements the line names
against fixed public JSON endpoints instead:

* ``kw`` Kuwo catalogue search
* ``kg`` Kugou catalogue search
* ``tx`` QQ Music catalogue search
* ``wy`` NetEase catalogue search

A catalogue hit is never a download verdict. Detail first asks the optional
QingTing PC music gateway for the real quality ladder (hires/lossless/exhigh/
standard), then falls back to a public aggregation endpoint, an exact
title+artist NetEase match, or Kugou's own mobile player address. Every returned
address remains a source claim: the ordinary worker downloads and inspects the
real bytes before anything is published.
"""
from __future__ import annotations

import ast
import atexit
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
import html
import json
import math
from pathlib import PurePosixPath
import re
import ssl
import sys
import threading
import time
import unicodedata
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .audio_quality import AudioQuality
from .live_catalog import PublicHTTPURLError, validate_public_http_url
from .media_transport import MediaCancelled, MediaTransportError, MetadataResponse, probe_media
from .music_providers import (MusicProviderError, _check_cancel, _integer, _json_pairs,
                              _query_limit, _reject_constant, _text, _validate_tree)
from .qing_gateway import (QingGateway, QingGatewayError, reset_gateway_circuit_breaker,
                           shared_gateway, should_trip_gateway_error)

MAX_BODY = 2 * 1024 * 1024
MAX_LIMIT = 50
MAX_DURATION_MS = 86400000
MAX_GD_BYTES = 2 * 1024 ** 3
PLAYLIST_BATCH_SIZE = 100
PLAYLIST_MAX_TRACKS = 2000
QING_HTTP_POOL_CONNECTIONS: int = 96
QING_HTTP_POOL_MAXSIZE: int = 96
KUWO_SYCDN_SAN_HOST: str = "sycdn.kuwo.cn"
KUWO_SYCDN_SAN_SUFFIX: str = ".sycdn.kuwo.cn"
_DEFAULT_FETCH_DOCUMENT = fetch_document
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.ASCII)
_TLS_SAN_ERROR_TOKENS: tuple[str, ...] = (
    "certificate_verify_failed",
    "certificate verify failed",
    "sslcertverificationerror",
    "hostname mismatch",
    "doesn't match",
    "subject alternative name",
    "ip address mismatch",
    "sslerror",
)
_QING_SESSION_LOCK = threading.Lock()
_MAX_QING_SHARED_SESSIONS = 8
_QING_SHARED_SESSIONS: OrderedDict[str, requests.Session] = OrderedDict()
_MAX_TIER_PROBE_S = 4.5
QING_FAST_TIMEOUT_S = 1.8
_GATEWAY_RESOLVE_TIMEOUT_S = 3.2
HAITANGW_HOST = "music.haitangw.cc"
_HAITANGW_HOSTS = frozenset((HAITANGW_HOST, "musicserver.haitangw.cc", "qt.haitangw.net"))
HAITANGW_COOLDOWN_S = 60.0
QING_TIMEOUT_THRESHOLD = 2
_MIGU_SEARCH_URL = "https://pd.musicapp.migu.cn/MIGUM3.0/v1.0/content/search_all.do"
_MIGU_ALBUM_SONG_URLS = (
    "https://pd.musicapp.migu.cn/MIGUM3.0/v1.0/content/queryAlbumSongs.do",
    "https://app.c.nf.migu.cn/MIGUM2.0/v1.0/content/queryAlbumSongs.do",
)
_TRACK_NUMBER_EVIDENCE_PREFIX = "track_number:"
_TRACK_DISC_PAIR_RE = re.compile(r"^\s*(?:cd|disc)?\s*(\d{1,2})\s*[-_.:]\s*(\d{1,4})\s*$", re.IGNORECASE)
_TRACK_NUM_FRACTION_RE = re.compile(r"^\s*(?:track|no\.?|#)?\s*(\d{1,4})(?:\s*/\s*\d{1,4})?\s*$", re.IGNORECASE)
_DIGITS_ID_RE = re.compile(r"[0-9]{1,20}\Z", re.ASCII)
_ALBUM_MID_RE = re.compile(r"[A-Za-z0-9]{8,32}\Z", re.ASCII)
_METING_FALLBACK_ENDPOINTS = (
    "https://api.qijieya.cn/meting/",
    "https://api.i-meto.com/meting/api",
    "https://api.injahow.cn/meting/",
)
_METING_SERVER_MAP = {
    "wy": "netease",
    "tx": "tencent",
    "qq": "tencent",
    "kw": "kuwo",
    "kg": "kugou",
}
_HTTP_STATUS_RE = re.compile(r"(?<![A-Za-z])HTTP[\s/:]*([1-5][0-9]{2})\b", re.IGNORECASE)
_BREAKER_LOCK = threading.Lock()
_MAX_NODE_COOLDOWN_ENTRIES = 512
_NODE_COOLDOWN_UNTIL: OrderedDict[str, float] = OrderedDict()
_NODE_TIMEOUT_COUNTS: OrderedDict[str, int] = OrderedDict()
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
_GD_ENDPOINT = "https://music-api.gdstudio.xyz/api.php"
_KUGOU_INFO = "https://m.kugou.com/app/i/getSongInfo.php"
# (requested tier, codec hint, lossless hint). The resolver keeps whatever the
# endpoint actually returns and deduplicates identical addresses.
_TIERS = ((999, True), (740, True), (320, False), (192, False), (128, False))
_GATEWAY_LEVELS = {
    "wy": ("lossless", "exhigh", "standard"),
    "kg": ("lossless", "exhigh", "standard"),
    "kw": ("lossless", "exhigh", "standard"),
    "qq": ("lossless", "exhigh", "standard"),
}
_QUALITY_SIZE_URLS = {
    "wy": "https://music.haitangw.cc/wy/getwy_quality_size.php?id={rid}",
    "kg": "https://music.haitangw.cc/kgqq/get_qualitysize.php/?id={rid}&platform=kg",
    "qq": "https://music.haitangw.cc/kgqq/get_qualitysize.php/?id={rid}&platform=qq",
    "kw": "https://music.haitangw.cc/kw/getkw_quality_size.php?id={rid}",
}
_LEVEL_LABELS = {
    "standard": "标准音质 MP3",
    "exhigh": "超高音质 MP3",
    "lossless": "无损音质 FLAC",
    "hires": "高解析无损 FLAC",
    "sky": "沉浸全景声 Spatial",
    "jyeffect": "高清臻音 FLAC",
    "jymaster": "超清母带 Master",
    "master": "超清母带 Master",
    "atmos": "2.0 蝰蛇全景声 FLAC",
    "atmos_plus": "2.0 沉浸臻品 2.0",
    "sur": "2.0 沉浸臻品 2.0",
    "clear": "蝰蛇超清 FLAC",
    "dolby": "杜比全景声",
    "vinyl": "黑胶 FLAC",
}
_SIZE_TEXT = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(GB|MB|KB|B)", re.IGNORECASE)
_SUFFIX = {".flac": ("flac", "flac", True, "audio/flac"),
           ".mp3": ("mp3", "mp3", False, "audio/mpeg"),
           ".m4a": ("aac", "m4a", False, "audio/mp4")}
_ARTIST_SPLIT = re.compile(r"\s*(?:、|&|;|\+|／)\s*")
_SEPARATORS = re.compile(r"[\W_]+", re.UNICODE)
_NO_MATCH = "未在免登录完整文件来源中找到同一录音（标题与歌手需同时吻合）；可能受版权或地区限制。"
_NO_URL = "已匹配到同曲条目，但聚合接口没有返回可用的完整文件；通常是版权或地区限制。"


def _normalize(value):
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return _SEPARATORS.sub("", text)


def _normalize_node_key(host: str) -> str:
    raw = str(host or "").strip().lower()
    if "://" in raw:
        raw = (urlsplit(raw).hostname or raw).lower()
    return raw.rstrip(".")


def is_qing_node_tripped(host: str = HAITANGW_HOST) -> bool:
    """Return True if ``host`` is within its 403/5xx circuit-breaker cooldown window."""
    key = _normalize_node_key(host)
    if not key:
        return False
    now = time.monotonic()
    with _BREAKER_LOCK:
        until = _NODE_COOLDOWN_UNTIL.get(key)
        if until is None:
            return False
        if now >= until:
            _NODE_COOLDOWN_UNTIL.pop(key, None)
            return False
        return True


def _prune_breaker_dicts_locked(now: float) -> None:
    if len(_NODE_COOLDOWN_UNTIL) > _MAX_NODE_COOLDOWN_ENTRIES:
        expired = [k for k, exp in _NODE_COOLDOWN_UNTIL.items() if exp <= now]
        for k in expired:
            _NODE_COOLDOWN_UNTIL.pop(k, None)
        while len(_NODE_COOLDOWN_UNTIL) > _MAX_NODE_COOLDOWN_ENTRIES:
            _NODE_COOLDOWN_UNTIL.popitem(last=False)
    while len(_NODE_TIMEOUT_COUNTS) > _MAX_NODE_COOLDOWN_ENTRIES:
        _NODE_TIMEOUT_COUNTS.popitem(last=False)


def trip_qing_node(host: str = HAITANGW_HOST, *, cooldown_s: float = HAITANGW_COOLDOWN_S) -> None:
    """Place ``host`` into fast circuit-breaker cooldown (default 60 seconds)."""
    key = _normalize_node_key(host)
    if not key:
        return
    dur = max(0.0, float(cooldown_s))
    now = time.monotonic()
    with _BREAKER_LOCK:
        _NODE_TIMEOUT_COUNTS.pop(key, None)
        if dur <= 0.0:
            _NODE_COOLDOWN_UNTIL.pop(key, None)
        else:
            _NODE_COOLDOWN_UNTIL[key] = now + dur
            _NODE_COOLDOWN_UNTIL.move_to_end(key)
            _prune_breaker_dicts_locked(now)


def record_qing_node_timeout(
    host: str = HAITANGW_HOST,
    *,
    threshold: int = QING_TIMEOUT_THRESHOLD,
    cooldown_s: float = HAITANGW_COOLDOWN_S,
) -> bool:
    """Track consecutive timeouts for ``host`` and trip cooldown once ``threshold`` is reached.

    Returns ``True`` when the consecutive timeout count reaches ``threshold`` and
    activates the cooldown circuit breaker, ``False`` otherwise.
    """
    key = _normalize_node_key(host)
    if not key:
        return False
    limit = max(1, int(threshold))
    dur = max(0.0, float(cooldown_s))
    now = time.monotonic()
    with _BREAKER_LOCK:
        count = _NODE_TIMEOUT_COUNTS.get(key, 0) + 1
        if count >= limit:
            _NODE_TIMEOUT_COUNTS.pop(key, None)
            if dur > 0.0:
                _NODE_COOLDOWN_UNTIL[key] = now + dur
                _NODE_COOLDOWN_UNTIL.move_to_end(key)
                _prune_breaker_dicts_locked(now)
                return True
            return False
        _NODE_TIMEOUT_COUNTS[key] = count
        _NODE_TIMEOUT_COUNTS.move_to_end(key)
        _prune_breaker_dicts_locked(now)
        return False


def record_qing_node_success(host: str) -> None:
    """Reset any accumulated consecutive timeout streak for ``host`` after a healthy response."""
    key = _normalize_node_key(host)
    if not key:
        return
    with _BREAKER_LOCK:
        _NODE_TIMEOUT_COUNTS.pop(key, None)


def reset_qing_circuit_breakers() -> None:
    """Clear all in-memory Qing/Meting node circuit-breaker cooldowns and timeout counters."""
    with _BREAKER_LOCK:
        _NODE_COOLDOWN_UNTIL.clear()
        _NODE_TIMEOUT_COUNTS.clear()
    reset_gateway_circuit_breaker()


def _extract_http_status(exc: BaseException) -> int | None:
    for attr in ("code", "status", "status_code"):
        val = getattr(exc, attr, None)
        if type(val) is int and 100 <= val <= 599:
            return val
    resp = getattr(exc, "response", None)
    if resp is not None:
        val = getattr(resp, "status_code", None) or getattr(resp, "status", None)
        if type(val) is int and 100 <= val <= 599:
            return val
    match = _HTTP_STATUS_RE.search(str(exc))
    if match:
        return int(match.group(1))
    return None


def _is_circuit_trip_status(status: int | None) -> bool:
    return status == 403 or (type(status) is int and 500 <= status < 600)


def _is_gateway_outage_error(exc: BaseException) -> bool:
    status = _extract_http_status(exc)
    if _is_circuit_trip_status(status):
        return True
    return should_trip_gateway_error(str(exc))


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    msg = str(exc)
    lower = msg.lower()
    return "超时" in msg or "时限" in msg or "timed out" in lower or "timeout" in lower


def _clean(value, limit=1024):
    if not isinstance(value, str):
        return ""
    # Kuwo's legacy r.s body is a JavaScript literal, so escaped BMP characters
    # such as \u0026 arrive as text rather than a decoded character.
    value = re.sub(r"\\u([0-9a-fA-F]{4})", lambda match: chr(int(match.group(1), 16)), value)
    return _text(html.unescape(value).replace("\xa0", " "), limit)


def _plain_artists(value):
    if isinstance(value, str):
        return tuple(part for part in (_clean(item, 512) for item in _ARTIST_SPLIT.split(value)) if part)
    result = []
    for row in value if isinstance(value, (list, tuple)) else ():
        name = row.get("name") if isinstance(row, dict) else row
        name = _clean(name, 512) if isinstance(name, str) else ""
        if name:
            result.append(name)
    return tuple(dict.fromkeys(result))


def _https(value):
    if not isinstance(value, str) or not value.startswith("http://"):
        return value if isinstance(value, str) else ""
    return "https://" + value[7:]


def _kugou_cover(value):
    """Kugou's catalogue row gives ``http://imge.kugou.com/stdmusic/{size}/...``."""
    if not isinstance(value, str):
        return ""
    value = value.strip().replace("{size}", "500")
    if not re.fullmatch(r"https?://imge\.kugou\.com/stdmusic/\d{2,4}/[\w/.-]{1,200}\.(?:jpg|jpeg|png|webp)",
                        value, re.IGNORECASE):
        return ""
    return _https(value)


def _parse_track_number_value(value) -> tuple[int | None, int | None]:
    """Parse ``(disc_number, track_number)`` from int or common string representations."""
    if isinstance(value, bool) or value is None:
        return None, None
    if isinstance(value, int):
        return (None, value) if 1 <= value <= 9999 else (None, None)
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            parsed = int(value)
            return (None, parsed) if 1 <= parsed <= 9999 else (None, None)
        return None, None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None, None
        pair = _TRACK_DISC_PAIR_RE.match(raw)
        if pair:
            disc = int(pair.group(1))
            track = int(pair.group(2))
            if 1 <= track <= 9999:
                return (disc if 1 <= disc <= 99 else None), track
            return None, None
        match = _TRACK_NUM_FRACTION_RE.match(raw)
        if match:
            track = int(match.group(1))
            if 1 <= track <= 9999:
                return None, track
    return None, None


def _parse_disc_number(row: dict) -> int:
    if not isinstance(row, dict):
        return 1
    for key in ("disc_number", "discNumber", "disc_no", "discNo", "disc", "cd", "cd_index", "cdIndex", "index_cd", "CD"):
        val = row.get(key)
        if isinstance(val, bool) or val is None:
            continue
        parsed = _integer(val, minimum=1, maximum=99)
        if parsed is not None:
            return parsed
        if isinstance(val, str):
            m = re.search(r"(\d{1,2})", val)
            if m:
                n = int(m.group(1))
                if 1 <= n <= 99:
                    return n
    return 1


def _parse_track_position(row: dict) -> tuple[int, int | None]:
    """Extract ``(disc_number, track_number)`` from a raw provider song dict."""
    if not isinstance(row, dict):
        return 1, None
    disc = _parse_disc_number(row)
    for key in (
        "track_number",
        "trackNumber",
        "track_no",
        "trackNo",
        "trackNum",
        "TrackNum",
        "TRACKNUM",
        "track",
        "index_album",
        "no",
        "album_track_num",
        "album_audio_order",
        "songOrder",
        "song_order",
        "MUSICINDEX",
        "index",
        "INDEX",
        "sort",
    ):
        if key not in row:
            continue
        parsed_disc, parsed_track = _parse_track_number_value(row.get(key))
        if parsed_track is not None:
            return (parsed_disc if parsed_disc is not None else disc), parsed_track
    return disc, None


def extract_track_number(item_or_row) -> int | None:
    """Extract 1-based ``track_number`` metadata from a :class:`CatalogItem` or song dict."""
    if isinstance(item_or_row, CatalogItem):
        for tag in item_or_row.evidence:
            if isinstance(tag, str) and tag.startswith(_TRACK_NUMBER_EVIDENCE_PREFIX):
                _, parsed = _parse_track_number_value(tag[len(_TRACK_NUMBER_EVIDENCE_PREFIX):])
                if parsed is not None:
                    return parsed
        return None
    if isinstance(item_or_row, dict):
        return _parse_track_position(item_or_row)[1]
    return None


def _evidence_with_track_number(
    evidence: tuple[str, ...] | list[str],
    track_number: int | None,
    *extra: str,
) -> tuple[str, ...]:
    merged: list[str] = [str(tag) for tag in evidence if tag]
    for tag in extra:
        if tag and tag not in merged:
            merged.append(tag)
    if type(track_number) is int and 1 <= track_number <= 9999:
        tag = f"{_TRACK_NUMBER_EVIDENCE_PREFIX}{track_number}"
        if tag not in merged:
            merged.append(tag)
    return tuple(dict.fromkeys(merged))


def _order_album_entries(entries: list[tuple[int, int | None, int, object]]) -> list[tuple[int, object]]:
    """Stably order official album rows by ``(disc, track_number, original_index)`` and preserve 1-based track numbers.

    * Single-disc albums with unique explicit positive track numbers keep those exact track numbers.
    * Multi-disc albums or rows missing explicit track numbers are sorted cleanly by disc/track
      and assigned sequential 1-based track numbers so no album track loses ordering metadata.
    """
    if not entries:
        return []
    ordered = sorted(
        entries,
        key=lambda entry: (entry[1] is None, entry[0], entry[1] or 0, entry[2]),
    )
    discs = {entry[0] for entry in ordered}
    explicit_nums = [entry[1] for entry in ordered if entry[1] is not None]
    keep_explicit = (
        len(discs) <= 1
        and len(explicit_nums) == len(ordered)
        and len(set(explicit_nums)) == len(explicit_nums)
    )
    result: list[tuple[int, object]] = []
    for idx, (_disc, explicit_no, _orig_idx, payload) in enumerate(ordered, start=1):
        effective_no = explicit_no if (keep_explicit and explicit_no is not None) else idx
        result.append((effective_no, payload))
    return result


def _norm_album_token(value) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", unicodedata.normalize("NFKC", str(value or "")).casefold())


def _match_official_album(query: str, candidates: list[tuple[str, str, str, object]]):
    """Score candidate official albums ``(album_id, album_name, singer_name, payload)`` against *query*."""
    tokens = [t for t in (_norm_album_token(tok) for tok in re.split(r"[\s/,、&+]+", str(query or ""))) if t]
    if not tokens:
        return None
    q_join = "".join(tokens)
    scored: list[tuple[tuple[int, int, int, int], tuple[str, str, str, object]]] = []
    for idx, cand in enumerate(candidates):
        album_id, album_name, singer_name, _payload = cand
        aname = _norm_album_token(album_name)
        sname = _norm_album_token(singer_name)
        if not album_id or not aname:
            continue
        exact_token = aname in tokens or aname == q_join
        concat_match = bool(sname and len(aname) >= 2 and sname in q_join and aname in q_join)
        if not exact_token and not concat_match:
            continue
        artist_hit = 1 if (sname and (sname in q_join or sname in tokens)) else 0
        exact_full = 1 if aname == q_join else 0
        scored.append(((artist_hit, 1 if exact_token else 0, exact_full, -idx), cand))
    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[0][1]


@dataclass(frozen=True)
class QingPlaylistResult:
    """Full multi-batch hydrated playlist result for NetEase (``wy``) or QQ Music (``tx``)."""

    source: str
    playlist_id: str
    title: str
    creator: str = ""
    cover_url: str = ""
    description: str = ""
    total: int = 0
    tracks: tuple[CatalogItem, ...] = ()
    batches_fetched: int = 1
    truncated: bool = False

    @property
    def track_count(self) -> int:
        return len(self.tracks)


def _parse_playlist_ref(ref: str, *, expected_source: str | None = None) -> tuple[str, str]:
    """Parse a playlist ID, ``wy:``/``qq:`` prefix, or NetEase/QQ playlist URL into ``(source, id)``."""
    raw = str(ref or "").strip()
    if not raw:
        raise MusicProviderError("歌单标识不能为空")
    expected = "tx" if expected_source == "qq" else expected_source
    if _DIGITS_ID_RE.fullmatch(raw):
        if expected not in ("wy", "tx"):
            raise MusicProviderError("纯数字歌单 ID 需要指定来源（wy 或 tx）")
        return expected, raw
    lowered = raw.lower()
    for prefix, src in (("wy:", "wy"), ("qq:", "tx"), ("tx:", "tx")):
        if lowered.startswith(prefix):
            val = raw[len(prefix):].strip()
            if not _DIGITS_ID_RE.fullmatch(val):
                raise MusicProviderError("歌单 ID 应为数字")
            if expected and expected != src:
                raise MusicProviderError("歌单来源与当前线路不匹配")
            return src, val
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    query = parse_qs(parsed.query)
    if parsed.fragment.startswith("/") or "?" in parsed.fragment:
        frag = urlsplit("https://x" + parsed.fragment if parsed.fragment.startswith("/") else parsed.fragment)
        for k, vals in parse_qs(frag.query).items():
            query.setdefault(k, vals)
    if host.endswith("music.163.com"):
        pid = (query.get("id") or [""])[0].strip()
        if not _DIGITS_ID_RE.fullmatch(pid):
            raise MusicProviderError("网易云歌单链接缺少有效的数字 ID")
        if expected and expected != "wy":
            raise MusicProviderError("歌单来源与当前线路不匹配")
        return "wy", pid
    if host.endswith("qq.com"):
        match = re.search(r"/playlist/([0-9]{1,20})", parsed.path)
        if match is None:
            match = re.search(r"/taoge[^0-9]*([0-9]{1,20})", parsed.path)
        pid = match.group(1) if match else (query.get("id") or query.get("disstid") or [""])[0].strip()
        if not _DIGITS_ID_RE.fullmatch(pid):
            raise MusicProviderError("QQ音乐歌单链接缺少有效的数字 ID")
        if expected and expected != "tx":
            raise MusicProviderError("歌单来源与当前线路不匹配")
        return "tx", pid
    raise MusicProviderError("无法识别歌单标识；请提供网易云/QQ音乐歌单链接、wy:/qq: 前缀或数字 ID")


def _kuwo_cover(value):
    """Kuwo's ``web_albumpic_short`` is ``120/47/9/….jpg`` under its album-cover CDN."""
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw:
        return ""
    if re.fullmatch(r"https?://[\w.-]+\.(?:kuwo\.cn|kwcdn\.kuwo\.cn)/[\w/.-]{4,240}\.(?:jpg|jpeg|png|webp)",
                    raw, re.IGNORECASE):
        return _https(raw)
    match = re.fullmatch(r"\d{2,4}/([\w/.-]{4,200}\.(?:jpg|jpeg|png|webp))", raw, re.IGNORECASE)
    if match is None:
        return ""
    return "https://img1.kuwo.cn/star/albumcover/500/" + match.group(1)


def _artist_match(wanted, returned):
    left = {_normalize(name) for name in wanted if _normalize(name)}
    right = {_normalize(name) for name in returned if _normalize(name)}
    for one in left:
        for other in right:
            if one == other:
                return True
            if len(one) >= 2 and len(other) >= 2 and (one in other or other in one):
                return True
    return False


def is_kuwo_sycdn_san_host(url_or_host: str | None) -> bool:
    """Return True strictly for Kuwo ``*.sycdn.kuwo.cn`` (or apex ``sycdn.kuwo.cn``) hosts."""
    if not isinstance(url_or_host, str):
        return False
    raw = url_or_host.strip()
    if not raw or len(raw) > 8192 or any(ord(ch) < 33 or 0xD800 <= ord(ch) <= 0xDFFF for ch in raw):
        return False
    if "://" in raw:
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return False
        if (
            parsed.scheme not in ("http", "https")
            or parsed.username is not None
            or parsed.password is not None
            or not parsed.hostname
        ):
            return False
        host = parsed.hostname.lower().rstrip(".")
    else:
        if any(ch in raw for ch in ("/", "@", ":", "?", "#")):
            return False
        host = raw.lower().rstrip(".")
    if not host or len(host) > 253:
        return False
    labels = host.split(".")
    if any(not _DNS_LABEL_RE.fullmatch(label) for label in labels):
        return False
    return host == KUWO_SYCDN_SAN_HOST or host.endswith(KUWO_SYCDN_SAN_SUFFIX)


def is_tls_san_mismatch_error(exc: BaseException | str | None) -> bool:
    """Return True if *exc* (or its cause chain) is a TLS/SSL certificate or SAN verification failure."""
    if exc is None:
        return False
    if isinstance(exc, str):
        low = exc.lower()
        return any(tok in low for tok in _TLS_SAN_ERROR_TOKENS)
    cert_err_cls = getattr(ssl, "CertificateError", ())
    queue: list[BaseException] = [exc]
    seen: set[int] = set()
    depth = 0
    while queue and depth < 16:
        curr = queue.pop(0)
        depth += 1
        ident = id(curr)
        if ident in seen:
            continue
        seen.add(ident)
        if isinstance(curr, (ssl.SSLError, requests.exceptions.SSLError)) or (
            cert_err_cls and isinstance(curr, cert_err_cls)
        ):
            return True
        low = str(curr).lower()
        if any(tok in low for tok in _TLS_SAN_ERROR_TOKENS):
            return True
        for nxt in (
            getattr(curr, "__cause__", None),
            getattr(curr, "__context__", None),
            getattr(curr, "reason", None),
        ):
            if isinstance(nxt, BaseException) and id(nxt) not in seen:
                queue.append(nxt)
        for arg in getattr(curr, "args", ()):
            if isinstance(arg, BaseException) and id(arg) not in seen:
                queue.append(arg)
    return False


def is_kuwo_sycdn_san_error(url: str | None, exc: BaseException | str | None) -> bool:
    """Return True ONLY when *url* targets ``*.sycdn.kuwo.cn`` and *exc* is a TLS/SAN failure."""
    return bool(is_kuwo_sycdn_san_host(url) and is_tls_san_mismatch_error(exc))


def kuwo_sycdn_http_fallback_url(url: str | None) -> str:
    """Produce a safe public ``http://`` fallback URL strictly for ``*.sycdn.kuwo.cn`` SAN mismatches.

    Returns ``""`` for every non-``*.sycdn.kuwo.cn`` host so strict HTTPS is never weakened elsewhere.
    """
    if not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw or len(raw) > 8192 or any(ord(ch) < 33 or 0xD800 <= ord(ch) <= 0xDFFF for ch in raw):
        return ""
    if not is_kuwo_sycdn_san_host(raw):
        return ""
    try:
        validate_public_http_url(raw, resolve_dns=False)
        parsed = urlsplit(raw)
        port = parsed.port
    except (PublicHTTPURLError, ValueError):
        return ""
    if (
        parsed.scheme not in ("http", "https")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or port not in (None, 80, 443)
    ):
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    if not is_kuwo_sycdn_san_host(host):
        return ""
    candidate = urlunsplit(("http", host, parsed.path, parsed.query, ""))
    try:
        validate_public_http_url(candidate, resolve_dns=False)
    except (PublicHTTPURLError, ValueError):
        return ""
    return candidate


def normalize_kuwo_sycdn_url(url: str | None, *, force_http_fallback: bool = False) -> str:
    """Safely canonicalize a ``*.sycdn.kuwo.cn`` URL (or return non-Kuwo URLs untouched).

    Strict HTTPS is preserved by default; ``force_http_fallback=True`` downgrades to ``http://``
    ONLY for verified ``*.sycdn.kuwo.cn`` hosts and never touches other domains.
    """
    if not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw:
        return ""
    if not is_kuwo_sycdn_san_host(raw):
        return raw
    if force_http_fallback:
        return kuwo_sycdn_http_fallback_url(raw)
    try:
        validate_public_http_url(raw, resolve_dns=False)
        parsed = urlsplit(raw)
        port = parsed.port
    except (PublicHTTPURLError, ValueError):
        return ""
    default_port = 443 if parsed.scheme == "https" else 80
    if (
        parsed.scheme not in ("http", "https")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or port not in (None, default_port)
    ):
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    return urlunsplit((parsed.scheme, host, parsed.path, parsed.query, ""))


def build_qing_http_session(*, proxy: str | None = None, user_agent: str = _UA) -> requests.Session:
    """Build a strict-TLS keep-alive :class:`requests.Session` with 96-slot HTTPAdapter pools."""
    session = requests.Session()
    session.trust_env = False
    session.verify = True
    session.headers.update({
        "User-Agent": user_agent or _UA,
        "Connection": "keep-alive",
    })
    http_adapter = HTTPAdapter(
        pool_connections=QING_HTTP_POOL_CONNECTIONS,
        pool_maxsize=QING_HTTP_POOL_MAXSIZE,
    )
    https_adapter = HTTPAdapter(
        pool_connections=QING_HTTP_POOL_CONNECTIONS,
        pool_maxsize=QING_HTTP_POOL_MAXSIZE,
    )
    session.mount("http://", http_adapter)
    session.mount("https://", https_adapter)
    clean_proxy = str(proxy or "").strip()
    if clean_proxy:
        session.proxies = {"http": clean_proxy, "https": clean_proxy}
    return session


def get_qing_http_session(proxy: str | None = None) -> requests.Session:
    """Return a shared, thread-safe keep-alive :class:`requests.Session` (pool=96, bounded max=8) keyed by proxy."""
    key = str(proxy or "").strip()
    evicted: list[requests.Session] = []
    with _QING_SESSION_LOCK:
        sess = _QING_SHARED_SESSIONS.get(key)
        if sess is not None:
            _QING_SHARED_SESSIONS.move_to_end(key)
            return sess
        sess = build_qing_http_session(proxy=key or None)
        _QING_SHARED_SESSIONS[key] = sess
        _QING_SHARED_SESSIONS.move_to_end(key)
        while len(_QING_SHARED_SESSIONS) > _MAX_QING_SHARED_SESSIONS:
            _old_key, old_sess = _QING_SHARED_SESSIONS.popitem(last=False)
            evicted.append(old_sess)
    for old_sess in evicted:
        with suppress(Exception):
            old_sess.close()
    return sess


def close_qing_http_sessions() -> int:
    """Close and drain all shared Qing provider keep-alive sessions."""
    with _QING_SESSION_LOCK:
        sessions = list(_QING_SHARED_SESSIONS.values())
        _QING_SHARED_SESSIONS.clear()
    for sess in sessions:
        with suppress(Exception):
            sess.close()
    return len(sessions)


atexit.register(close_qing_http_sessions)


def _load_pooled_fetch_document():
    """Return ``public_pooled_http.fetch_pooled_document`` when available, else None."""
    mod_name = "cozone.core.public_pooled_http"
    if mod_name in sys.modules:
        mod = sys.modules[mod_name]
        if mod is None:
            return None
        fn = getattr(mod, "fetch_pooled_document", None)
        return fn if callable(fn) else None
    try:
        from .public_pooled_http import fetch_pooled_document
    except ImportError:
        return None
    return fetch_pooled_document if callable(fetch_pooled_document) else None


def _runtime_fetch_document(
    url: str,
    *,
    referer: str = "",
    cancel=None,
    timeout: float = 25.0,
    max_bytes: int = MAX_BODY,
    proxy: str | None = None,
    user_agent: str = _UA,
):
    """Route anonymous document fetches with monkeypatch preservation, pooled fast path & Kuwo SAN guard."""
    if fetch_document is not _DEFAULT_FETCH_DOCUMENT:
        return fetch_document(
            url,
            referer=referer,
            cancel=cancel,
            timeout=timeout,
            max_bytes=max_bytes,
            proxy=proxy,
            user_agent=user_agent,
        )
    transport = _load_pooled_fetch_document() or _DEFAULT_FETCH_DOCUMENT
    try:
        return transport(
            url,
            referer=referer,
            cancel=cancel,
            timeout=timeout,
            max_bytes=max_bytes,
            proxy=proxy,
            user_agent=user_agent,
        )
    except Exception as exc:
        if is_kuwo_sycdn_san_error(url, exc):
            fb_url = kuwo_sycdn_http_fallback_url(url)
            if fb_url:
                return transport(
                    fb_url,
                    referer=referer,
                    cancel=cancel,
                    timeout=timeout,
                    max_bytes=max_bytes,
                    proxy=proxy,
                    user_agent=user_agent,
                )
        raise


def _fetch_via_pooled_session(
    url: str,
    *,
    referer: str = "",
    cancel=None,
    timeout: float = 25.0,
    max_bytes: int = MAX_BODY,
    proxy: str | None = None,
    user_agent: str = _UA,
    session: requests.Session | None = None,
) -> MetadataResponse:
    """Fetch bounded public metadata over a pooled 96-slot keep-alive session with Kuwo SAN guard."""
    _check_cancel(cancel)
    try:
        validate_public_http_url(url, resolve_dns=False)
    except (PublicHTTPURLError, ValueError) as exc:
        raise MediaTransportError("青听线路请求地址无效") from exc

    sess = session if session is not None else get_qing_http_session(proxy)
    req_headers: dict[str, str] = {
        "User-Agent": user_agent or _UA,
        "Accept": "application/json, text/plain, */*",
    }
    if referer:
        req_headers["Referer"] = referer

    deadline = time.monotonic() + max(0.1, float(timeout))
    current_url = url
    orig_host = (urlsplit(url).hostname or "").lower()
    kuwo_san_retried: set[str] = set()

    for _hop in range(4):
        _check_cancel(cancel)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("青听线路请求超时")
        try:
            resp = sess.get(
                current_url,
                headers=req_headers,
                timeout=max(0.1, remaining),
                allow_redirects=False,
                stream=True,
            )
        except (requests.exceptions.SSLError, ssl.SSLError) as ssl_exc:
            if is_kuwo_sycdn_san_error(current_url, ssl_exc):
                fb_url = kuwo_sycdn_http_fallback_url(current_url)
                if fb_url and fb_url not in kuwo_san_retried:
                    kuwo_san_retried.add(fb_url)
                    current_url = fb_url
                    continue
            raise MediaTransportError("青听线路 TLS 证书校验失败") from ssl_exc
        except requests.exceptions.Timeout as to_exc:
            raise TimeoutError("青听线路请求超时") from to_exc
        except requests.exceptions.RequestException as req_exc:
            if is_kuwo_sycdn_san_error(current_url, req_exc):
                fb_url = kuwo_sycdn_http_fallback_url(current_url)
                if fb_url and fb_url not in kuwo_san_retried:
                    kuwo_san_retried.add(fb_url)
                    current_url = fb_url
                    continue
            raise MediaTransportError("青听线路网络请求失败") from req_exc

        try:
            status = int(getattr(resp, "status_code", 200) or 200)
            if status in (301, 302, 303, 307, 308):
                loc = str(resp.headers.get("Location") or "").strip()
                if not loc:
                    raise MediaTransportError("青听线路重定向缺少目标地址")
                next_url = urljoin(current_url, loc)
                try:
                    validate_public_http_url(next_url, resolve_dns=False)
                except (PublicHTTPURLError, ValueError) as exc:
                    raise MediaTransportError("青听线路重定向目标无效") from exc
                next_parts = urlsplit(next_url)
                next_host = (next_parts.hostname or "").lower()
                if next_host != orig_host:
                    raise MediaTransportError("青听线路跨主机重定向已拦截")
                if next_parts.scheme != "https" and not is_kuwo_sycdn_san_host(next_url):
                    raise MediaTransportError("青听线路禁止 HTTPS 降级重定向")
                current_url = next_url
                continue

            chunks = bytearray()
            truncated = False
            for chunk in resp.iter_content(chunk_size=16384):
                _check_cancel(cancel)
                if not chunk:
                    continue
                chunks.extend(chunk)
                if len(chunks) > max_bytes:
                    del chunks[max_bytes:]
                    truncated = True
                    break
            final_url = str(getattr(resp, "url", "") or current_url)
            content_type = str(resp.headers.get("Content-Type") or "")
            return MetadataResponse(
                url=final_url,
                body=bytes(chunks),
                content_type=content_type,
                status=status,
                body_truncated=truncated,
            )
        finally:
            with suppress(Exception):
                resp.close()

    raise MediaTransportError("青听线路重定向次数过多")


def _media_url(value):
    if (not isinstance(value, str) or not value or len(value) > 8192
            or any(ord(char) < 33 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        return ""
    try:
        parsed = urlsplit(value)
        if (not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.fragment):
            return ""
        if parsed.scheme == "https" and parsed.port in (None, 443):
            return normalize_kuwo_sycdn_url(value) if is_kuwo_sycdn_san_host(value) else value
        if parsed.scheme == "http" and parsed.port in (None, 80) and is_kuwo_sycdn_san_host(value):
            return normalize_kuwo_sycdn_url(value)
        return ""
    except ValueError:
        return ""


def _gateway_media_url(value):
    """The gateway returns signed CDN addresses; some are HTTP-only by design."""
    if (not isinstance(value, str) or not value or len(value) > 8192
            or any(ord(char) < 33 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        return ""
    try:
        parsed = urlsplit(value)
        default = 443 if parsed.scheme == "https" else 80
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.fragment or parsed.port not in (None, default)):
            return ""
    except ValueError:
        return ""
    return normalize_kuwo_sycdn_url(value) if is_kuwo_sycdn_san_host(value) else value


def _suffix_format(value):
    suffix = PurePosixPath(urlsplit(value).path).suffix.lower()
    return _SUFFIX.get(suffix)


class _Line:
    __slots__ = ("name", "homepage", "description", "search")

    def __init__(self, name, homepage, description, search):
        self.name, self.homepage, self.description = name, homepage, description
        self.search = search


class QingLineProvider:
    """One imported QingTing line with bounded search and a resolver detail step."""

    def __init__(self, *, source_id, provider_id, name, homepage="", description="", fetch=None,
                 gateway=None, probe=None, meting_fallback=None, expand_albums=None, session=None):
        line = _LINES.get(source_id)
        if line is None:
            raise MusicProviderError("该青听线路尚无公开检索实现")
        if fetch is not None and not callable(fetch):
            raise MusicProviderError("青听线路传输服务无效")
        if gateway is not True and gateway is not None and not callable(getattr(gateway, "resolve", None)):
            raise MusicProviderError("青听网关解析器无效")
        if session is not None and not callable(getattr(session, "get", None)):
            raise MusicProviderError("青听线路会话无效")
        self._custom_session = session
        self._fixture_transport = fetch is not None
        self._fetch = fetch if fetch is not None else self._default_fetch
        self._expand_albums = None if expand_albums is None else bool(expand_albums)
        self._meting_fallback = (not self._fixture_transport) if meting_fallback is None else bool(meting_fallback)
        self._source_id = source_id
        self._line = line
        self._gateway = gateway
        self._gateways = {}
        self._custom_probe = callable(probe)
        self._probe = probe if self._custom_probe else probe_media
        self.info = ProviderInfo(provider_id, name, "music", homepage=homepage or line.homepage,
                                 description=description or line.description)

    def http_session(self, proxy: str | None = None) -> requests.Session:
        """Return the provider's pooled 96-slot keep-alive :class:`requests.Session`."""
        if self._custom_session is not None:
            return self._custom_session
        return get_qing_http_session(proxy)

    @property
    def session(self) -> requests.Session:
        return self.http_session()

    def _default_fetch(
        self,
        url: str,
        *,
        referer: str = "",
        cancel=None,
        timeout: float = 25.0,
        max_bytes: int = MAX_BODY,
        proxy: str | None = None,
        user_agent: str = _UA,
    ):
        if self._custom_session is not None:
            return _fetch_via_pooled_session(
                url,
                referer=referer,
                cancel=cancel,
                timeout=timeout,
                max_bytes=max_bytes,
                proxy=proxy,
                user_agent=user_agent,
                session=self._custom_session,
            )
        return _runtime_fetch_document(
            url,
            referer=referer,
            cancel=cancel,
            timeout=timeout,
            max_bytes=max_bytes,
            proxy=proxy,
            user_agent=user_agent,
        )

    def _probe_media_url(self, url: str, *, cancel, timeout: float):
        """Probe a candidate media URL with targeted ``*.sycdn.kuwo.cn`` SAN recovery."""
        try:
            info = self._probe(url, cancel=cancel, timeout=timeout)
            return info, url, False, False
        except MediaCancelled:
            raise
        except Exception as exc:
            if is_kuwo_sycdn_san_error(url, exc):
                fb_url = kuwo_sycdn_http_fallback_url(url)
                if fb_url:
                    try:
                        fb_info = self._probe(fb_url, cancel=cancel, timeout=timeout)
                        return fb_info, fb_url, True, False
                    except MediaCancelled:
                        raise
                    except Exception:
                        return None, url, True, True
                return None, url, True, True
            if is_tls_san_mismatch_error(exc):
                return None, url, False, True
            return None, url, False, False

    def _should_expand_albums(self) -> bool:
        if self._expand_albums is not None:
            return self._expand_albums
        return not self._fixture_transport

    # ---- bounded source reads ----
    def _deadline(self, timeout):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 120:
            raise MusicProviderError("青听线路请求时间范围无效")
        return time.monotonic() + float(timeout)

    @staticmethod
    def _remaining(deadline, cancel):
        _check_cancel(cancel)
        left = deadline - time.monotonic()
        if left <= 0:
            raise MusicProviderError("青听线路请求超时，请重试")
        return left

    def _document(self, url, *, cancel, deadline, proxy, referer):
        remaining = self._remaining(deadline, cancel)
        requested = urlsplit(url)
        req_host = (requested.hostname or "").lower()
        is_haitangw = req_host in _HAITANGW_HOSTS
        if is_haitangw and (is_qing_node_tripped(HAITANGW_HOST) or is_qing_node_tripped(req_host)):
            raise MusicProviderError("青听音乐网关熔断冷却中")
        fetch_timeout = min(remaining, QING_FAST_TIMEOUT_S) if is_haitangw else remaining
        try:
            response = self._fetch(url, cancel=cancel, timeout=fetch_timeout, proxy=proxy, referer=referer,
                                   max_bytes=MAX_BODY, user_agent=_UA)
        except MusicProviderError:
            raise
        except Exception as exc:
            if is_haitangw:
                if _is_circuit_trip_status(_extract_http_status(exc)) or _is_timeout_error(exc):
                    trip_qing_node(HAITANGW_HOST, cooldown_s=HAITANGW_COOLDOWN_S)
            elif req_host in ("api.qijieya.cn", "api.i-meto.com", "api.injahow.cn"):
                if _is_circuit_trip_status(_extract_http_status(exc)):
                    trip_qing_node(req_host)
                elif _is_timeout_error(exc):
                    record_qing_node_timeout(req_host)
            raise
        _check_cancel(cancel)
        self._remaining(deadline, cancel)
        resp_status = getattr(response, "status", 200)
        if is_haitangw:
            if _is_circuit_trip_status(resp_status):
                trip_qing_node(HAITANGW_HOST, cooldown_s=HAITANGW_COOLDOWN_S)
            elif resp_status == 200:
                record_qing_node_success(HAITANGW_HOST)
        elif req_host in ("api.qijieya.cn", "api.i-meto.com", "api.injahow.cn"):
            if _is_circuit_trip_status(resp_status):
                trip_qing_node(req_host)
            elif resp_status == 200:
                record_qing_node_success(req_host)
        try:
            final = urlsplit(getattr(response, "url", ""))
        except (TypeError, ValueError):
            raise MusicProviderError("青听线路返回了无效地址") from None
        kuwo_san_http_ok = (
            final.scheme == "http"
            and final.hostname == requested.hostname
            and is_kuwo_sycdn_san_host(requested.hostname)
        )
        if ((final.scheme != "https" and not kuwo_san_http_ok) or final.hostname != requested.hostname
                or resp_status != 200
                or getattr(response, "body_truncated", False)):
            raise MusicProviderError("青听线路接口状态、跳转或完整性无效")
        body = getattr(response, "body", None)
        if not isinstance(body, bytes) or not body or len(body) > MAX_BODY:
            raise MusicProviderError("青听线路没有返回有界数据")
        content = str(getattr(response, "content_type", "")).partition(";")[0].strip().lower()
        if content.startswith(("audio/", "image/", "video/", "application/octet-stream")):
            raise MusicProviderError("青听线路没有返回JSON数据")
        try:
            return body.decode("utf-8-sig")
        except UnicodeError:
            raise MusicProviderError("青听线路数据不是有效UTF-8") from None

    def _json(self, url, *, cancel, deadline, proxy, referer):
        text = self._document(url, cancel=cancel, deadline=deadline, proxy=proxy, referer=referer)
        return _parse_json(text)

    def _kuwo(self, url, *, cancel, deadline, proxy, referer):
        text = self._document(url, cancel=cancel, deadline=deadline, proxy=proxy, referer=referer)
        return _parse_kuwo(text)

    # ---- catalogue ----
    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        query, limit = _query_limit(query, limit)
        if cursor:
            raise MusicProviderError("青听线路暂不支持翻页，请重新搜索")
        deadline = self._deadline(timeout)
        items = self._line.search(self, query, limit, cancel, deadline, proxy)
        unique, seen = [], set()
        for item in items:
            if item is not None and item.item_id not in seen:
                seen.add(item.item_id)
                unique.append(item)
        warning = ("本线路的完整文件经公开聚合接口解析；链接有效期与地区可用性由来源决定，"
                   "音质为来源标称，保存时按实际字节核验。")
        return SearchPage(self.info.id, tuple(unique[:limit]), "", (warning,), len(items) > limit)

    def playlist(
        self,
        playlist_ref: str,
        *,
        max_tracks: int = PLAYLIST_MAX_TRACKS,
        batch_size: int = PLAYLIST_BATCH_SIZE,
        cancel=None,
        timeout: float = 25,
        proxy=None,
    ) -> QingPlaylistResult:
        """Fetch a full NetEase (``wy``) or QQ Music (``tx``) playlist with multi-batch hydration."""
        if self._source_id not in ("wy", "tx"):
            raise MusicProviderError("当前青听线路暂不支持歌单分页读取")
        source, pid = _parse_playlist_ref(playlist_ref, expected_source=self._source_id)
        deadline = self._deadline(timeout)
        cap = max(1, min(int(max_tracks), PLAYLIST_MAX_TRACKS))
        chunk = max(1, min(int(batch_size), 200))
        if source == "wy":
            return _netease_playlist_full(
                self, pid, max_tracks=cap, batch_size=chunk, cancel=cancel, deadline=deadline, proxy=proxy
            )
        return _qq_playlist_full(
            self, pid, max_tracks=cap, batch_size=chunk, cancel=cancel, deadline=deadline, proxy=proxy
        )

    def album_tracks(
        self,
        album_id: str,
        *,
        limit: int = MAX_LIMIT,
        cancel=None,
        timeout: float = 25,
        proxy=None,
    ) -> tuple[CatalogItem, ...]:
        """Fetch cleanly ordered official album tracks with ``track_number`` metadata preserved."""
        clean_id = str(album_id or "").strip()
        if not clean_id:
            raise MusicProviderError("专辑标识不能为空")
        deadline = self._deadline(timeout)
        cap = max(1, min(int(limit), 200))
        if self._source_id == "kg":
            return _kugou_album_tracks(self, clean_id, limit=cap, cancel=cancel, deadline=deadline, proxy=proxy)
        if self._source_id == "kw":
            return _kuwo_album_tracks(self, clean_id, limit=cap, cancel=cancel, deadline=deadline, proxy=proxy)
        if self._source_id == "tx":
            return _qq_album_tracks(self, clean_id, limit=cap, cancel=cancel, deadline=deadline, proxy=proxy)
        if self._source_id == "wy":
            return _netease_album_tracks(self, clean_id, limit=cap, cancel=cancel, deadline=deadline, proxy=proxy)
        raise MusicProviderError("当前青听线路暂不支持专辑曲目读取")

    # ---- detail ----
    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        if (not isinstance(item, CatalogItem) or item.provider_id != self.info.id
                or item.kind != "music" or item.redacted or not item.item_id.isascii()):
            raise MusicProviderError("选中的青听线路条目身份无效，请重新搜索")
        deadline = self._deadline(timeout)
        options = self._gateway_options(item, cancel=cancel, deadline=deadline, proxy=proxy)
        if options:
            return options
        if self._source_id == "wy":
            identity = _integer(item.item_id, minimum=1, maximum=2 ** 53 - 1)
            if identity is None:
                raise MusicProviderError("选中的网易云条目身份无效，请重新搜索")
            options = self._resolve(identity, item, cancel=cancel, deadline=deadline, proxy=proxy, matched=False)
            if not options and self._meting_fallback:
                options = self._resolve_meting("wy", str(identity), item, cancel=cancel, deadline=deadline, proxy=proxy)
            return options or self._blocked(item, _NO_URL)
        if self._meting_fallback and self._source_id in ("tx", "kw", "kg"):
            direct_meting = ()
        else:
            direct_meting = ()
        try:
            identity = self._match(item, cancel=cancel, deadline=deadline, proxy=proxy)
        except MusicProviderError:
            if self._source_id != "kg" and not self._meting_fallback:
                raise
            identity = None
        if identity is not None:
            options = self._resolve(identity, item, cancel=cancel, deadline=deadline, proxy=proxy, matched=True)
            if options:
                return options
            if self._meting_fallback:
                options = self._resolve_meting("wy", str(identity), item, cancel=cancel, deadline=deadline, proxy=proxy,
                                               matched=True)
                if options:
                    return options
        if self._meting_fallback and self._source_id in ("tx", "kw", "kg"):
            direct_meting = self._resolve_meting(self._source_id, item.item_id, item,
                                                 cancel=cancel, deadline=deadline, proxy=proxy)
            if direct_meting:
                return direct_meting
        if self._source_id == "kg":
            return self._kugou_detail(item, cancel=cancel, deadline=deadline, proxy=proxy)
        return self._blocked(item, _NO_MATCH)

    def _gateway_client(self, proxy):
        if self._gateway is not True:
            return self._gateway
        key = proxy or ""
        client = self._gateways.get(key)
        if client is None:
            client = self._gateways[key] = shared_gateway(proxy)
        return client

    def _gateway_options(self, item, *, cancel, deadline, proxy):
        """Real quality ladder from the QingTing gateway, before local fallbacks."""
        if self._gateway is None:
            return ()
        if self._gateway is True and self._fixture_transport:
            # An injected metadata transport means a controlled test/self-check;
            # never let a fixture detail call reach the real gateway.
            return ()
        source = "qq" if self._source_id == "tx" else self._source_id
        if source not in ("wy", "qq", "kg", "kw"):
            return ()
        client = self._gateway_client(proxy)
        if client is None or is_qing_node_tripped(HAITANGW_HOST):
            return ()
        size_deadline = min(deadline, time.monotonic() + QING_FAST_TIMEOUT_S)
        metadata = self._quality_sizes(source, item.item_id, cancel=cancel, deadline=size_deadline, proxy=proxy)
        if is_qing_node_tripped(HAITANGW_HOST):
            return ()
        level_rows = [(row["level"], row) for row in metadata if row.get("available") is not False]
        if not level_rows:
            level_rows = [(level, {}) for level in _GATEWAY_LEVELS.get(source, ("lossless", "exhigh", "standard"))]
        options, seen, seen_formats = [], set(), set()
        for level, meta in level_rows:
            data = None
            tier_deadline = min(deadline, time.monotonic() + _GATEWAY_RESOLVE_TIMEOUT_S)
            for attempt in range(2):
                remaining = self._remaining(deadline, cancel)
                tier_left = tier_deadline - time.monotonic()
                if tier_left <= 0.15:
                    break
                try:
                    data = client.resolve(source, item.item_id, level, cancel=cancel,
                                          timeout=min(_GATEWAY_RESOLVE_TIMEOUT_S, remaining, tier_left))
                    break
                except (QingGatewayError, MusicProviderError) as gw_err:
                    if _is_gateway_outage_error(gw_err):
                        trip_qing_node(HAITANGW_HOST, cooldown_s=HAITANGW_COOLDOWN_S)
                        return ()
                    if attempt:
                        break
                    time.sleep(0.15)
            if not data:
                continue
            media = _gateway_media_url(str(data.get("url") or ""))
            if not media or media in seen:
                continue
            merged_meta = dict(meta)
            if not merged_meta.get("size_bytes") and data.get("size_bytes"):
                merged_meta["size_bytes"] = data.get("size_bytes")
            if not merged_meta.get("format") and data.get("encode_type"):
                merged_meta["format"] = str(data.get("encode_type") or "").lower()
            if not merged_meta.get("bitrate") and data.get("bitrate_kbps"):
                merged_meta["bitrate"] = data.get("bitrate_kbps")
            described = self._describe_gateway(media, level, meta=merged_meta, cancel=cancel, deadline=deadline)
            if described is None:
                continue
            codec, container, lossless, mime, bitrate, size, note, effective_media, san_fallback = described
            if not effective_media or effective_media in seen:
                continue
            if lossless and not bitrate and size and item.duration:
                try:
                    bitrate = max(1, int(size * 8 / item.duration))
                except (TypeError, ZeroDivisionError, OverflowError):
                    bitrate = None
            sample_rate = _integer(data.get("sample_rate"), minimum=8000, maximum=1_048_575)
            bit_depth = _integer(data.get("bit_depth"), minimum=1, maximum=64)
            group = (codec, container, lossless, bitrate, sample_rate, bit_depth)
            if group in seen_formats:
                continue
            seen.add(media)
            seen.add(effective_media)
            seen_formats.add(group)
            label = _LEVEL_LABELS.get(level) or _clean(meta.get("quality"), 96) or level
            if "FLAC" in label and container != "flac":
                label = label.replace("FLAC", container.upper())
            quality = AudioQuality(codec=codec, container=container, sample_rate=sample_rate,
                                   bit_depth=bit_depth, bitrate=bitrate,
                                   lossless=lossless, verified=False, label=label)
            evidence_list = [
                "qing:gateway",
                "source:level:" + level,
                "source:reported_metadata_not_file_verified",
            ]
            if san_fallback:
                evidence_list.append("kuwo:sycdn_san_fallback")
            options.append(DownloadOption(
                self.info.id, item.item_id, "gw-%s-%s" % (level, effective_media[-24:]),
                title=item.title, url=effective_media, format=container.upper(), mime=mime,
                size_bytes=size, quality=quality, availability="public",
                source_url=item.source_url, is_original=True,
                evidence=tuple(evidence_list),
                note=note, recording_id="gw:%s:%s" % (source, item.item_id)))
        return tuple(options)

    def _quality_sizes(self, source, rid, *, cancel, deadline, proxy):
        if is_qing_node_tripped(HAITANGW_HOST):
            return []
        template = _QUALITY_SIZE_URLS.get(source)
        if not template:
            return []
        url = template.format(rid=quote(str(rid), safe=""))
        try:
            value = self._json(url, cancel=cancel, deadline=deadline, proxy=proxy,
                               referer="https://music.haitangw.cc/")
        except (MusicProviderError, MediaTransportError):
            return []
        data = value.get("data") if isinstance(value.get("data"), dict) else value
        rows = data.get("qualities") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return []
        result = []
        for row in rows[:32]:
            if not isinstance(row, dict):
                continue
            level = str(row.get("level") or "").strip().lower()
            if not level or level not in _LEVEL_LABELS:
                continue
            size = _integer(row.get("size_bytes"), minimum=1, maximum=MAX_GD_BYTES)
            if size is None:
                match = _SIZE_TEXT.search(str(row.get("size") or ""))
                if match:
                    amount = float(match.group(1))
                    unit = match.group(2).upper()
                    factor = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}[unit]
                    size = int(amount * factor)
            result.append(dict(level=level, size_bytes=size, size=str(row.get("size") or ""),
                               quality=str(row.get("quality") or ""),
                               format=str(row.get("format") or "").lower(),
                               bitrate=_integer(row.get("bitrate"), minimum=1, maximum=10000),
                               available=row.get("available") is not False))
        return result

    def _describe_gateway(self, url, level, *, meta=None, cancel, deadline):
        meta = meta or {}
        parts = urlsplit(url)
        path = parts.path.lower()
        query = parts.query.lower()
        haystack = path + "?" + query
        size = _integer(meta.get("size_bytes"), minimum=1, maximum=MAX_GD_BYTES)
        known_format = meta.get("format") or ""
        effective_url = url
        san_fallback = False
        needs_kuwo_san_probe = (
            parts.scheme == "https"
            and is_kuwo_sycdn_san_host(url)
            and (self._custom_probe or not self._fixture_transport)
        )
        if ".flac" in haystack or "format$flac" in query or "quflac" in haystack or known_format == "flac":
            if size is None or needs_kuwo_san_probe:
                remaining = self._remaining(deadline, cancel)
                info, effective_url, san_fallback, ssl_rejected = self._probe_media_url(
                    url, cancel=cancel, timeout=min(3.0, remaining)
                )
                if ssl_rejected:
                    return None
                prefix = getattr(info, "prefix", b"") or b""
                if info is not None and prefix[:4] != b"fLaC":
                    return None
                probed_size = getattr(info, "total_bytes", None) or None
                if probed_size is not None:
                    size = probed_size
            return ("flac", "flac", True, "audio/flac", None, size,
                    "青听网关返回的FLAC；保存时按实际文件头与完整解码核验。",
                    effective_url, san_fallback)
        if ".mp3" in haystack or "m500" in haystack or "m800" in haystack or known_format == "mp3":
            if needs_kuwo_san_probe:
                remaining = self._remaining(deadline, cancel)
                info, effective_url, san_fallback, ssl_rejected = self._probe_media_url(
                    url, cancel=cancel, timeout=min(3.0, remaining)
                )
                if ssl_rejected:
                    return None
                if info is not None:
                    prefix = getattr(info, "prefix", b"") or b""
                    if prefix and not (
                        prefix[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa")
                        or prefix[:3] == b"ID3"
                    ):
                        return None
                    size = getattr(info, "total_bytes", None) or size
            bitrate = 128000 if ("m500" in haystack or level == "standard") else 320000
            if meta.get("bitrate"):
                bitrate = int(meta["bitrate"]) * 1000
            return ("mp3", "mp3", False, "audio/mpeg", bitrate, size,
                    "青听网关返回的MP3；保存时按实际字节核验。",
                    effective_url, san_fallback)
        if ".m4a" in haystack or ".aac" in haystack or "format$aac" in query or known_format in ("m4a", "aac"):
            remaining = self._remaining(deadline, cancel)
            info, effective_url, san_fallback, ssl_rejected = self._probe_media_url(
                url, cancel=cancel, timeout=min(3.0, remaining)
            )
            if ssl_rejected:
                return None
            if info is not None:
                size = getattr(info, "total_bytes", None) or size
            return ("aac", "m4a", False, "audio/mp4", None, size,
                    "青听网关返回的AAC/M4A；保存时按实际字节核验。",
                    effective_url, san_fallback)
        # Unknown suffix: one bounded probe decides the real container.
        remaining = self._remaining(deadline, cancel)
        try:
            info, effective_url, san_fallback, ssl_rejected = self._probe_media_url(
                url, cancel=cancel, timeout=min(_MAX_TIER_PROBE_S, remaining)
            )
        except (MediaCancelled, ValueError):
            return None
        if ssl_rejected or info is None:
            return None
        prefix = getattr(info, "prefix", b"") or b""
        size = getattr(info, "total_bytes", None) or None
        if prefix[:4] == b"fLaC":
            return ("flac", "flac", True, "audio/flac", None, size,
                    "青听网关返回的FLAC（文件头已探测）；完整解码仍在保存时核验。",
                    effective_url, san_fallback)
        if prefix[:4] == b"ftyp" or (len(prefix) >= 8 and prefix[4:8] == b"ftyp"):
            return ("aac", "m4a", False, "audio/mp4", None, size,
                    "青听网关返回的M4A；保存时按实际字节核验。",
                    effective_url, san_fallback)
        if prefix[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2") or prefix[:3] == b"ID3":
            bitrate = 128000 if level == "standard" else 320000
            return ("mp3", "mp3", False, "audio/mpeg", bitrate, size,
                    "青听网关返回的MP3（文件头已探测）；保存时按实际字节核验。",
                    effective_url, san_fallback)
        return None

    @staticmethod
    def _blocked(item, note):
        return (DownloadOption(item.provider_id, item.item_id, "unavailable", title=item.title,
                               availability="unavailable", source_url=item.source_url, note=note),)

    def _match(self, item, *, cancel, deadline, proxy):
        query = " ".join(part for part in (item.title, *item.creators[:2]) if part).strip()[:256]
        if not query:
            return None
        rows = _netease_rows(self, query, min(MAX_LIMIT, 30), cancel=cancel, deadline=deadline, proxy=proxy)
        for row in rows:
            if _normalize(row["title"]) != _normalize(item.title):
                continue
            if _artist_match(item.creators, row["creators"]):
                return row["id"]
        return None

    def _resolve(self, identity, item, *, cancel, deadline, proxy, matched):
        options, seen, seen_id = [], set(), set()
        failures, first_error = 0, None
        for tier, _lossless_hint in _TIERS:
            self._remaining(deadline, cancel)
            url = _GD_ENDPOINT + "?" + urlencode({"types": "url", "source": "netease",
                                                  "id": str(identity), "br": str(tier)})
            try:
                tier_deadline = min(deadline, time.monotonic() + _MAX_TIER_PROBE_S)
                value = self._json(url, cancel=cancel, deadline=tier_deadline, proxy=proxy,
                                   referer="https://music.gdstudio.xyz/")
            except MusicProviderError as error:
                # One quality request failing must not hide the tiers that did
                # return a public address. Only an all-tier outage is surfaced.
                failures += 1
                first_error = first_error or error
                continue
            if not isinstance(value, dict) or value.get("error") or value.get("detail"):
                continue
            media = _media_url(value.get("url"))
            actual = _integer(value.get("br"), minimum=1, maximum=10000)
            size = _integer(value.get("size"), minimum=1, maximum=MAX_GD_BYTES)
            described = _suffix_format(media) if media else None
            if not media or described is None or actual is None or size is None:
                continue
            if media in seen:
                continue
            codec, container, lossless, mime = described
            option_id = "ne%d-%d-%s" % (identity, actual, container)
            if option_id in seen_id:
                continue
            seen.add(media)
            seen_id.add(option_id)
            label = (f"来源标称无损 · {actual} kbps" if lossless
                     else f"来源标称 {actual} kbps {container.upper()}")
            evidence = ["gdstudio:aggregate_url", "qing:line:" + self._source_id,
                        "source:netease_id:" + str(identity), "source:reported_metadata_not_file_verified"]
            if matched:
                evidence.append("source:netease_exact_title_artist_match")
            options.append(DownloadOption(
                self.info.id, item.item_id, option_id, title=item.title, url=media,
                format=container.upper(), mime=mime, size_bytes=size,
                quality=AudioQuality(codec=codec, container=container, bitrate=actual * 1000,
                                     lossless=lossless, verified=False, label=label),
                availability="public", source_url="https://music.163.com/song?id=" + str(identity),
                is_original=True, evidence=tuple(evidence),
                note="经公开聚合接口解析的完整文件；链接有效期和地区可用性由来源控制。保存时按实际字节核验，不把标称当已验证。",
                recording_id="ne:" + str(identity)))
        if not options and failures == len(_TIERS) and first_error is not None:
            if self._meting_fallback:
                meting_opts = self._resolve_meting("wy", str(identity), item,
                                                   cancel=cancel, deadline=deadline, proxy=proxy, matched=matched)
                if meting_opts:
                    return meting_opts
            raise first_error
        return tuple(options)

    def _resolve_meting(self, source, rid, item, *, cancel, deadline, proxy, matched=False):
        """High-bitrate Meting multi-node fallback with explicit ``server`` and empty-shell circuit break."""
        server = _METING_SERVER_MAP.get(source)
        if not server or not rid:
            return ()
        for base in _METING_FALLBACK_ENDPOINTS:
            host = (urlsplit(base).hostname or "").lower()
            if host and is_qing_node_tripped(host):
                continue
            try:
                remaining = self._remaining(deadline, cancel)
            except MusicProviderError:
                break
            if remaining <= 0.2:
                break
            url = base + "?" + urlencode({"server": server, "type": "song", "id": str(rid)})
            node_deadline = min(deadline, time.monotonic() + min(2.4, remaining))
            try:
                raw_text = self._document(url, cancel=cancel, deadline=node_deadline, proxy=proxy, referer=base)
            except (MusicProviderError, MediaTransportError):
                continue
            if len(raw_text.encode("utf-8")) <= 32:
                if host:
                    trip_qing_node(host)
                continue
            try:
                payload = _parse_json(raw_text)
            except MusicProviderError:
                continue
            rows = payload if isinstance(payload, list) else ([payload] if isinstance(payload, dict) else [])
            for row in rows[:4]:
                if not isinstance(row, dict):
                    continue
                cand_url = str(row.get("url") or "").strip()
                media = _media_url(cand_url)
                if not media:
                    continue
                cand_qs = parse_qs(urlsplit(media).query)
                meting_san_fallback = False
                if cand_qs.get("type") == ["url"] and (urlsplit(media).hostname or "").lower() == host:
                    # Meting song metadata returned its own redirector endpoint; probe once for real audio/CDN
                    info, effective_probe_url, meting_san_fallback, ssl_rejected = self._probe_media_url(
                        media, cancel=cancel, timeout=min(2.2, self._remaining(deadline, cancel))
                    )
                    if ssl_rejected or info is None:
                        continue
                    final_media = _media_url(getattr(info, "url", "") or effective_probe_url)
                    prefix = getattr(info, "prefix", b"") or b""
                    total_sz = getattr(info, "total_bytes", None)
                    if not final_media:
                        continue
                    if prefix[:4] == b"fLaC":
                        described = ("flac", "flac", True, "audio/flac")
                    elif prefix[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2") or prefix[:3] == b"ID3":
                        described = ("mp3", "mp3", False, "audio/mpeg")
                    elif prefix[4:8] == b"ftyp" or prefix[:4] == b"ftyp":
                        described = ("aac", "m4a", False, "audio/mp4")
                    else:
                        described = _suffix_format(final_media)
                    media = final_media
                elif urlsplit(media).scheme == "https" and is_kuwo_sycdn_san_host(media) and (
                    self._custom_probe or not self._fixture_transport
                ):
                    info, effective_probe_url, meting_san_fallback, ssl_rejected = self._probe_media_url(
                        media, cancel=cancel, timeout=min(2.2, self._remaining(deadline, cancel))
                    )
                    if ssl_rejected:
                        continue
                    media = effective_probe_url
                    total_sz = getattr(info, "total_bytes", None) if info is not None else None
                    described = _suffix_format(media)
                else:
                    described = _suffix_format(media)
                    total_sz = None
                if described is None:
                    continue
                codec, container, lossless, mime = described
                bitrate = None if lossless else 320000
                label = "Meting 无损 · FLAC" if lossless else f"Meting 高码率 · 320 kbps {container.upper()}"
                evidence = [
                    "meting:public_fallback",
                    "meting:server:" + server,
                    "qing:line:" + self._source_id,
                    "source:reported_metadata_not_file_verified",
                ]
                if meting_san_fallback:
                    evidence.append("kuwo:sycdn_san_fallback")
                if matched:
                    evidence.append("source:netease_exact_title_artist_match")
                return (
                    DownloadOption(
                        self.info.id,
                        item.item_id,
                        f"meting-{server}-{str(rid)[:16]}-{container}",
                        title=item.title,
                        url=media,
                        format=container.upper(),
                        mime=mime,
                        size_bytes=_integer(total_sz, minimum=1, maximum=MAX_GD_BYTES),
                        quality=AudioQuality(
                            codec=codec,
                            container=container,
                            bitrate=bitrate,
                            lossless=lossless,
                            verified=False,
                            label=label,
                        ),
                        availability="public",
                        source_url=item.source_url,
                        is_original=True,
                        evidence=tuple(evidence),
                        note="经多节点 Meting 公共网关回退解析的音频地址；保存时按实际字节核验。",
                        recording_id=f"meting:{server}:{rid}",
                    ),
                )
        return ()

    def _kugou_detail(self, item, *, cancel, deadline, proxy):
        """Kugou's own anonymous player address, when the NetEase match has none.

        The mobile endpoint returns one public full file for many free tracks
        (usually 128 kbps MP3). Paid or delisted entries return no address; those
        stay an explicit authorization condition instead of a fake success.
        """
        digest = item.item_id.lower()
        if not re.fullmatch(r"[0-9a-f]{16,64}", digest):
            return self._blocked(item, "该酷狗条目缺少可解析的文件标识。")
        url = _KUGOU_INFO + "?" + urlencode({"cmd": "playInfo", "hash": digest})
        value = self._json(url, cancel=cancel, deadline=deadline, proxy=proxy, referer="https://m.kugou.com/")
        media = _media_url(_https(value.get("url"))) if isinstance(value.get("url"), str) else ""
        extension = str(value.get("extName") or "").lower()
        described = _SUFFIX.get("." + extension) if extension else None
        bitrate = _integer(value.get("bitRate"), minimum=1, maximum=10000)
        size = _integer(value.get("fileSize"), minimum=1, maximum=MAX_GD_BYTES)
        if value.get("status") == 1 and media and described is not None and bitrate and size:
            codec, container, lossless, mime = described
            option = DownloadOption(
                self.info.id, item.item_id, "kg-%s-%s" % (digest[:12], bitrate), title=item.title,
                url=media, format=container.upper(), mime=mime, size_bytes=size,
                quality=AudioQuality(codec=codec, container=container, bitrate=bitrate * 1000,
                                     lossless=lossless, verified=False,
                                     label=("来源标称无损 · %s kbps" % bitrate if lossless
                                            else "来源标称 %s kbps %s" % (bitrate, container.upper()))),
                availability="public", source_url=item.source_url, is_original=True,
                evidence=("kugou:mobile_playinfo", "source:reported_metadata_not_file_verified"),
                note="酷狗移动接口返回的公开完整文件；通常为有损档，保存时按实际字节核验。",
                recording_id="kg:" + digest)
            condition = DownloadOption(
                self.info.id, item.item_id, "kg-authorized", title=item.title, format="FLAC",
                availability="needs_auth", source_url=item.source_url,
                quality=AudioQuality(codec="flac", container="flac", lossless=True, verified=False),
                note="酷狗的无损和 320 kbps 档位需要平台客户端授权；本版只保存公开返回的完整文件。")
            return (option, condition)
        return (DownloadOption(
            self.info.id, item.item_id, "kg-authorized", title=item.title, format="MP3",
            availability="needs_auth", source_url=item.source_url,
            quality=AudioQuality(codec="mp3", container="mp3", bitrate=128000, lossless=False, verified=False),
            note="酷狗没有返回公开完整文件；该曲可能需要客户端授权、付费或已下架。"),)


# ---- NetEase catalogue rows -------------------------------------------------
def _netease_rows(provider, query, limit, *, cancel, deadline, proxy):
    url = "https://music.163.com/api/cloudsearch/pc?" + urlencode(
        {"s": query[:256], "type": 1, "offset": 0, "limit": max(1, min(limit, 30))})
    value = provider._json(url, cancel=cancel, deadline=deadline, proxy=proxy,
                           referer="https://music.163.com/")
    if type(value.get("code")) is int and value["code"] != 200:
        raise MusicProviderError("网易云线路搜索接口未返回成功结果")
    result = value.get("result")
    if result is None:
        # A zero-result anonymous search is {"result":{"songCount":0},"code":200}
        # with no "songs" key; that is an empty page, not a broken source.
        return []
    songs = result.get("songs", []) if isinstance(result, dict) else None
    if songs is None:
        return []
    if not isinstance(songs, list):
        raise MusicProviderError("网易云线路搜索结构无效")
    rows = []
    for song in songs[:limit]:
        if not isinstance(song, dict):
            continue
        identity = _integer(song.get("id"), minimum=1, maximum=2 ** 53 - 1)
        title = _clean(song.get("name"), 1024)
        if identity is None or not title:
            continue
        album = song.get("al") if isinstance(song.get("al"), dict) else {}
        duration = _integer(song.get("dt"), minimum=1, maximum=MAX_DURATION_MS)
        rows.append(dict(id=identity, title=title, creators=_plain_artists(song.get("ar")),
                         album=_clean(album.get("name"), 1024), duration=duration / 1000 if duration else None,
                         artwork=_https(album.get("picUrl") if isinstance(album.get("picUrl"), str) else ""),
                         fee=_integer(song.get("fee"))))
    return rows


def _netease_search(provider, query, limit, cancel, deadline, proxy):
    return tuple(_netease_item(provider, row) for row in
                 _netease_rows(provider, query, limit, cancel=cancel, deadline=deadline, proxy=proxy))


def _netease_song_row(song: dict, *, fallback_cover: str = "") -> dict | None:
    if not isinstance(song, dict):
        return None
    identity = _integer(song.get("id"), minimum=1, maximum=2 ** 53 - 1)
    title = _clean(song.get("name"), 1024)
    if identity is None or not title:
        return None
    album = song.get("al") if isinstance(song.get("al"), dict) else song.get("album")
    album = album if isinstance(album, dict) else {}
    artists = song.get("ar") if isinstance(song.get("ar"), list) else song.get("artists")
    duration = _integer(
        song.get("dt") if song.get("dt") is not None else song.get("duration"),
        minimum=1,
        maximum=MAX_DURATION_MS,
    )
    pic = album.get("picUrl") if isinstance(album.get("picUrl"), str) else ""
    disc, track_no = _parse_track_position(song)
    return dict(
        id=identity,
        title=title,
        creators=_plain_artists(artists),
        album=_clean(album.get("name"), 1024),
        duration=duration / 1000 if duration else None,
        artwork=_https(pic) or fallback_cover,
        fee=_integer(song.get("fee")),
        disc_number=disc,
        track_number=track_no,
    )


def _netease_item(provider, row, *, track_number: int | None = None, extra_evidence: tuple[str, ...] = ()):
    effective_no = track_number if track_number is not None else row.get("track_number")
    evidence = _evidence_with_track_number(("netease:catalog",), effective_no, *extra_evidence)
    return CatalogItem(
        provider.info.id, str(row["id"]), "music", row["title"], creators=row["creators"],
        album=row["album"], duration=row["duration"],
        source_url="https://music.163.com/song?id=" + str(row["id"]), artwork_url=row["artwork"],
        description="网易云目录条目；完整文件由公开聚合接口解析，会员、版权和地区限制按读取结果显示。",
        formats=("FLAC", "MP3"), evidence=evidence)


def _netease_album_tracks(provider, album_id: str, *, limit: int = MAX_LIMIT, cancel, deadline, proxy):
    if not _DIGITS_ID_RE.fullmatch(album_id):
        raise MusicProviderError("网易云专辑 ID 应为数字")
    value = None
    for url in (
        f"https://music.163.com/api/v1/album/{album_id}",
        f"https://music.163.com/api/album/{album_id}",
    ):
        try:
            candidate = provider._json(url, cancel=cancel, deadline=deadline, proxy=proxy,
                                       referer="https://music.163.com/")
            if isinstance(candidate, dict) and (candidate.get("songs") or isinstance(candidate.get("album"), dict)):
                value = candidate
                break
        except MediaCancelled:
            raise
        except (MediaTransportError, MusicProviderError):
            continue
    if not isinstance(value, dict):
        raise MusicProviderError("网易云专辑不存在或接口无响应")
    album = value.get("album") if isinstance(value.get("album"), dict) else {}
    cover = _https(album.get("picUrl") if isinstance(album.get("picUrl"), str) else "")
    raw_songs = value.get("songs") if isinstance(value.get("songs"), list) else []
    if not raw_songs and isinstance(album.get("songs"), list):
        raw_songs = album["songs"]
    entries = []
    for idx, song in enumerate(raw_songs):
        row = _netease_song_row(song, fallback_cover=cover)
        if row is None:
            continue
        entries.append((row["disc_number"], row["track_number"], idx, row))
    ordered = _order_album_entries(entries)
    items, seen = [], set()
    for track_no, row in ordered:
        sid = str(row["id"])
        if sid in seen:
            continue
        seen.add(sid)
        items.append(_netease_item(provider, row, track_number=track_no, extra_evidence=("netease:official_album",)))
        if len(items) >= limit:
            break
    return tuple(items)


def _netease_playlist_full(
    provider,
    playlist_id: str,
    *,
    max_tracks: int,
    batch_size: int,
    cancel,
    deadline,
    proxy,
) -> QingPlaylistResult:
    """Hydrate a NetEase playlist across all trackId batches without truncating at page 1."""
    detail_url = f"https://music.163.com/api/v6/playlist/detail?id={playlist_id}&n=1000&s=0&t=0"
    value = provider._json(detail_url, cancel=cancel, deadline=deadline, proxy=proxy,
                           referer="https://music.163.com/")
    playlist = value.get("playlist") if isinstance(value, dict) else None
    if not isinstance(playlist, dict):
        raise MusicProviderError("网易云歌单不存在、是私密歌单或需要登录")
    cover = _https(playlist.get("coverImgUrl") if isinstance(playlist.get("coverImgUrl"), str) else "")
    initial_rows = playlist.get("tracks") if isinstance(playlist.get("tracks"), list) else []
    by_id: dict[str, dict] = {}
    fallback_order: list[str] = []
    for raw_song in initial_rows:
        row = _netease_song_row(raw_song, fallback_cover=cover)
        if row is None:
            continue
        sid = str(row["id"])
        if sid not in by_id:
            by_id[sid] = row
            fallback_order.append(sid)

    ordered_ids: list[int] = []
    seen_ordered: set[int] = set()
    raw_track_ids = playlist.get("trackIds") if isinstance(playlist.get("trackIds"), list) else ()
    for entry in raw_track_ids:
        ident = entry.get("id") if isinstance(entry, dict) else entry
        parsed_id = _integer(ident, minimum=1, maximum=2 ** 53 - 1)
        if parsed_id is not None and parsed_id not in seen_ordered:
            seen_ordered.add(parsed_id)
            ordered_ids.append(parsed_id)

    target_ids = ordered_ids[:max_tracks]
    missing_ids = [tid for tid in target_ids if str(tid) not in by_id]
    batches_fetched = 1
    chunk = max(1, min(int(batch_size), 200))
    for start in range(0, len(missing_ids), chunk):
        provider._remaining(deadline, cancel)
        batch = missing_ids[start:start + chunk]
        if not batch:
            continue
        batch_url = "https://music.163.com/api/song/detail?ids=" + quote(
            json.dumps(batch, separators=(",", ":"))
        )
        batch_payload = provider._json(batch_url, cancel=cancel, deadline=deadline, proxy=proxy,
                                       referer="https://music.163.com/")
        batches_fetched += 1
        songs = batch_payload.get("songs") if isinstance(batch_payload, dict) else None
        if not isinstance(songs, list) and isinstance(batch_payload, dict):
            songs = batch_payload.get("data") if isinstance(batch_payload.get("data"), list) else []
        for raw_song in songs or ():
            row = _netease_song_row(raw_song, fallback_cover=cover)
            if row is not None:
                by_id[str(row["id"])] = row

    final_ids: list[str] = [str(tid) for tid in target_ids if str(tid) in by_id]
    if not final_ids:
        final_ids = fallback_order[:max_tracks]
    else:
        seen_final = set(final_ids)
        for sid in fallback_order:
            if sid not in seen_final and len(final_ids) < max_tracks:
                seen_final.add(sid)
                final_ids.append(sid)

    tracks: list[CatalogItem] = []
    for idx, sid in enumerate(final_ids[:max_tracks], start=1):
        row = by_id.get(sid)
        if row is not None:
            tracks.append(
                _netease_item(provider, row, track_number=idx, extra_evidence=("netease:playlist",))
            )

    creator_obj = playlist.get("creator") if isinstance(playlist.get("creator"), dict) else {}
    declared_total = _integer(playlist.get("trackCount"), minimum=0, maximum=10_000_000) or 0
    total = max(declared_total, len(ordered_ids), len(tracks))
    truncated = len(ordered_ids) > max_tracks or (total > len(tracks) and len(tracks) >= max_tracks)
    return QingPlaylistResult(
        source="wy",
        playlist_id=str(playlist_id),
        title=_clean(playlist.get("name"), 1024) or "未命名歌单",
        creator=_clean(creator_obj.get("nickname"), 512),
        cover_url=cover,
        description=_clean(playlist.get("description"), 2048),
        total=total,
        tracks=tuple(tracks),
        batches_fetched=batches_fetched,
        truncated=truncated,
    )


# ---- QQ Music catalogue ----------------------------------------------------
def _qq_search(provider, query, limit, cancel, deadline, proxy):
    fixture = bool(getattr(provider, "_fixture_transport", False))
    expand = provider._should_expand_albums() if hasattr(provider, "_should_expand_albums") else (not fixture)
    if fixture and not expand:
        items = _qq_search_modern(provider, query, limit, cancel, deadline, proxy)
        if items:
            return items
        items = _qq_search_legacy(provider, query, limit, cancel, deadline, proxy)
        if items:
            return items
        return _qq_search_shc(provider, query, limit, cancel, deadline, proxy)
    # Live network: u.y.qq.com DoSearchForQQMusicDesktop returns an empty list
    # and c.y.qq.com stalls until timeout, so go straight to shc.y.qq.com and
    # expand a smartbox album hit to its full official track list (e.g. all 10
    # tracks of 范特西). Run both requests concurrently to keep latency low.
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="qq-search")
    try:
        f_shc = pool.submit(_qq_search_shc, provider, query, limit, cancel, deadline, proxy)
        f_alb = pool.submit(_qq_album_expand, provider, query, limit, cancel, deadline, proxy)
        try:
            found = list(f_shc.result(timeout=max(0.2, deadline - time.monotonic())))
        except Exception:
            found = []
        try:
            album_items = f_alb.result(timeout=max(0.1, deadline - time.monotonic()))
        except Exception:
            album_items = ()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if album_items:
        seen_ids: set[str] = set()
        merged = []
        for item in (*album_items, *found):
            if item.item_id not in seen_ids:
                seen_ids.add(item.item_id)
                merged.append(item)
        found = merged
    if found:
        return tuple(found[:limit])
    return _qq_search_legacy(provider, query, limit, cancel, deadline, proxy)


def _qq_search_modern(provider, query, limit, cancel, deadline, proxy):
    request = {"comm": {"ct": "19", "cv": "1859", "uin": "0"},
               "req_0": {"module": "music.search.SearchCgiService", "method": "DoSearchForQQMusicDesktop",
                         "param": {"grp": 1, "search_type": 0, "remoteplace": "txt.yqq.song",
                                   "query": query[:256], "num_per_page": max(1, min(limit, 30)), "page_num": 1}}}
    url = "https://u.y.qq.com/cgi-bin/musicu.fcg?" + urlencode(
        {"format": "json", "data": json.dumps(request, separators=(",", ":"), ensure_ascii=False)})
    try:
        value = provider._json(url, cancel=cancel, deadline=deadline, proxy=proxy, referer="https://y.qq.com/")
    except MediaTransportError:
        return ()
    module = value.get("req_0")
    data = module.get("data") if isinstance(module, dict) and module.get("code") == 0 else None
    body = data.get("body") if isinstance(data, dict) else None
    song = body.get("song") if isinstance(body, dict) else None
    rows = song.get("list") if isinstance(song, dict) else None
    if not isinstance(rows, list):
        return ()
    return _qq_items(provider, rows, limit)


def _qq_legacy_song_rows(value, limit):
    """Normalize one QQ legacy ``client_search_cp`` / album / playlist payload."""
    if not isinstance(value, dict):
        return ()
    data = value.get("data")
    song = data.get("song") if isinstance(data, dict) else None
    rows = song.get("list") if isinstance(song, dict) else None
    if not isinstance(rows, list):
        album_list = data.get("list") if isinstance(data, dict) else None
        rows = album_list if isinstance(album_list, list) else []
    normalized = []
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        album_obj = row.get("album") if isinstance(row.get("album"), dict) else {}
        disc, track_no = _parse_track_position(row)
        normalized.append(dict(
            id=row.get("songid") or row.get("id"),
            name=row.get("songname") or row.get("name") or row.get("title"),
            singer=row.get("singer"),
            album=dict(
                name=album_obj.get("name") or row.get("albumname"),
                mid=album_obj.get("mid") or album_obj.get("pmid") or row.get("albummid"),
            ),
            mid=row.get("songmid") or row.get("mid"),
            interval=row.get("interval") if row.get("interval") is not None else row.get("duration"),
            disc_number=disc,
            track_number=track_no,
        ))
    return tuple(normalized)


def _qq_search_legacy(provider, query, limit, cancel, deadline, proxy):
    url = "https://c.y.qq.com/soso/fcgi-bin/client_search_cp?" + urlencode(
        {"p": 1, "n": max(1, min(limit, 30)), "w": query[:256], "format": "json",
         "cr": 1, "aggr": 1, "lossless": 0})
    attempt_deadline = deadline
    if not getattr(provider, "_fixture_transport", False):
        # c.y.qq.com can hang until the whole lane budget is gone; bound it.
        attempt_deadline = min(deadline, time.monotonic() + 1.2)
    try:
        value = provider._json(url, cancel=cancel, deadline=attempt_deadline, proxy=proxy,
                               referer="https://y.qq.com/")
    except (MediaTransportError, MusicProviderError):
        return ()
    return _qq_items(provider, _qq_legacy_song_rows(value, limit), limit)


def _qq_search_shc(provider, query, limit, cancel, deadline, proxy):
    """Working QQ legacy mirror (shc.y.qq.com) verified on live network."""
    url = "https://shc.y.qq.com/soso/fcgi-bin/client_search_cp?" + urlencode(
        {"p": 1, "n": max(1, min(limit, 30)), "w": query[:256], "format": "json",
         "cr": 1, "aggr": 1, "lossless": 0})
    try:
        value = provider._json(url, cancel=cancel, deadline=deadline, proxy=proxy,
                               referer="https://y.qq.com/")
    except (MediaTransportError, MusicProviderError):
        return ()
    return _qq_items(provider, _qq_legacy_song_rows(value, limit), limit)


def _qq_norm_token(value):
    return _norm_album_token(value)


def _qq_album_tracks(provider, album_mid: str, *, limit: int = MAX_LIMIT, cancel, deadline, proxy):
    if not _ALBUM_MID_RE.fullmatch(album_mid):
        raise MusicProviderError("QQ音乐专辑 mid 格式不正确")
    info_url = "https://c.y.qq.com/v8/fcg-bin/fcg_v8_album_info_cp.fcg?" + urlencode(
        {"albummid": album_mid, "format": "json"})
    info_value = provider._json(info_url, cancel=cancel, deadline=deadline, proxy=proxy,
                                referer="https://y.qq.com/")
    rows = _qq_legacy_song_rows(info_value, max(limit, 200))
    entries = [
        (row.get("disc_number", 1), row.get("track_number"), idx, row)
        for idx, row in enumerate(rows)
    ]
    ordered = _order_album_entries(entries)
    ordered_rows = []
    for track_no, row in ordered[:limit]:
        copied = dict(row)
        copied["track_number"] = track_no
        ordered_rows.append(copied)
    return _qq_items(provider, ordered_rows, limit, extra_evidence=("qq:official_album",))


def _qq_album_expand(provider, query, limit, cancel, deadline, proxy):
    """When the query names a QQ Music album, return its complete official track list."""
    tokens = [t for t in (_qq_norm_token(tok) for tok in re.split(r"[\s/,、&+]+", str(query or ""))) if t]
    if not tokens or _check_cancel(cancel):
        return ()
    sb_deadline = min(deadline, time.monotonic() + 2.0)
    sb_url = "https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg?" + urlencode(
        {"key": query[:128], "format": "json", "inCharset": "utf8", "outCharset": "utf-8"})
    try:
        sb_data = provider._json(sb_url, cancel=cancel, deadline=sb_deadline, proxy=proxy,
                                 referer="https://y.qq.com/")
    except (MediaTransportError, MusicProviderError):
        return ()
    data_obj = sb_data.get("data") if isinstance(sb_data, dict) else None
    album_items = ((data_obj.get("album") or {}).get("itemlist") or []) if isinstance(data_obj, dict) else []
    candidates = []
    for alb in album_items[:12]:
        if not isinstance(alb, dict):
            continue
        mid = str(alb.get("mid") or "").strip()
        if not _ALBUM_MID_RE.fullmatch(mid):
            continue
        candidates.append((mid, str(alb.get("name") or ""), str(alb.get("singer") or ""), alb))
    matched = _match_official_album(query, candidates)
    if matched is None:
        return ()
    album_mid = matched[0]
    info_deadline = min(deadline, time.monotonic() + 2.0)
    try:
        return _qq_album_tracks(provider, album_mid, limit=limit, cancel=cancel, deadline=info_deadline, proxy=proxy)
    except (MediaTransportError, MusicProviderError):
        return ()


def _qq_items(provider, rows, limit, *, fallback_cover: str = "", extra_evidence: tuple[str, ...] = ()):
    items = []
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        title = _clean(row.get("name") or row.get("title") or row.get("songname"), 1024)
        album = row.get("album") if isinstance(row.get("album"), dict) else {}
        album_name = _clean(album.get("name") or row.get("albumname"), 1024)
        mid = row.get("mid") or row.get("songmid") or ""
        if not isinstance(mid, str) or not re.fullmatch(r"[A-Za-z0-9]{8,32}", mid) or not title:
            continue
        duration = _integer(
            row.get("interval") if row.get("interval") is not None else row.get("duration"),
            minimum=1,
            maximum=7 * 86400,
        )
        album_mid = album.get("mid") or album.get("pmid") or row.get("albummid") or ""
        artwork = (
            "https://y.gtimg.cn/music/photo_new/T002R500x500M000" + album_mid + ".jpg"
            if isinstance(album_mid, str) and re.fullmatch(r"[A-Za-z0-9]{8,32}", album_mid)
            else fallback_cover
        )
        _, track_no = _parse_track_position(row)
        evidence = _evidence_with_track_number(("qq:catalog",), track_no, *extra_evidence)
        items.append(CatalogItem(
            provider.info.id, mid, "music", title, creators=_plain_artists(row.get("singer")),
            album=album_name, duration=float(duration) if duration else None,
            source_url="https://y.qq.com/n/ryqq/songDetail/" + mid, artwork_url=artwork,
            description="QQ音乐目录条目；完整文件通过同曲匹配到免登录来源后解析。",
            formats=("FLAC", "MP3"), evidence=evidence))
    return tuple(items)


def _qq_parse_id_sequence(value, *, is_mid: bool = False) -> list[str]:
    raw_items: list[str] = []
    if isinstance(value, str):
        raw_items = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        for entry in value:
            if isinstance(entry, dict):
                cand = entry.get("songmid") or entry.get("mid") if is_mid else (entry.get("songid") or entry.get("id"))
            else:
                cand = entry
            if isinstance(cand, (str, int)) and not isinstance(cand, bool):
                raw_items.append(str(cand).strip())
    result: list[str] = []
    seen: set[str] = set()
    pattern = _ALBUM_MID_RE if is_mid else _DIGITS_ID_RE
    for tok in raw_items:
        if tok and tok not in seen and pattern.fullmatch(tok):
            seen.add(tok)
            result.append(tok)
    return result


def _qq_extract_playlist_rows(payload: dict) -> tuple[dict, list[dict]]:
    if not isinstance(payload, dict):
        return {}, []
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    cdlist = data.get("cdlist") if isinstance(data, dict) and isinstance(data.get("cdlist"), list) else []
    if cdlist and isinstance(cdlist[0], dict):
        pl = cdlist[0]
        rows = pl.get("songlist") if isinstance(pl.get("songlist"), list) else []
        return pl, [r for r in rows if isinstance(r, dict)]
    if isinstance(data, dict) and isinstance(data.get("songlist"), list):
        return data, [r for r in data["songlist"] if isinstance(r, dict)]
    if isinstance(payload.get("cdlist"), list) and payload["cdlist"] and isinstance(payload["cdlist"][0], dict):
        pl = payload["cdlist"][0]
        rows = pl.get("songlist") if isinstance(pl.get("songlist"), list) else []
        return pl, [r for r in rows if isinstance(r, dict)]
    return {}, []


def _qq_playlist_full(
    provider,
    playlist_id: str,
    *,
    max_tracks: int,
    batch_size: int,
    cancel,
    deadline,
    proxy,
) -> QingPlaylistResult:
    """Hydrate a QQ Music playlist across all pages and songid/songmid batches without page-1 truncation."""
    chunk = max(1, min(int(batch_size), 200))
    hosts = ("https://c.y.qq.com", "https://shc.y.qq.com")
    working_host = hosts[0]
    first_payload = None
    last_err = None
    for host in hosts:
        page1_url = host + "/v8/fcg-bin/fcg_v8_playlist_cp.fcg?" + urlencode({
            "id": playlist_id,
            "format": "json",
            "newsong": 1,
            "platform": "jqspaframe.json",
            "song_begin": 0,
            "song_num": chunk,
        })
        try:
            first_payload = provider._json(page1_url, cancel=cancel, deadline=deadline, proxy=proxy,
                                           referer="https://y.qq.com/")
            working_host = host
            break
        except MediaCancelled:
            raise
        except (MediaTransportError, MusicProviderError) as exc:
            last_err = exc
            continue
    if first_payload is None:
        raise last_err or MusicProviderError("QQ音乐歌单接口无响应")

    pl_meta, initial_rows = _qq_extract_playlist_rows(first_payload)
    if not pl_meta:
        raise MusicProviderError("QQ音乐歌单不存在、未公开或接口受限")

    cover = _https(pl_meta.get("logo")) or _https(pl_meta.get("dir_pic_url2"))
    declared_songnum = _integer(
        pl_meta.get("songnum") if pl_meta.get("songnum") is not None else pl_meta.get("total_song_num"),
        minimum=0,
        maximum=10_000_000,
    ) or 0
    all_songmids = _qq_parse_id_sequence(pl_meta.get("songmids") or pl_meta.get("songmid_list"), is_mid=True)
    all_songids = _qq_parse_id_sequence(pl_meta.get("songids") or pl_meta.get("songid_list"), is_mid=False)

    ordered_rows: list[dict] = []
    seen_mids: set[str] = set()
    seen_ids: set[str] = set()

    def _ingest_rows(raw_rows: list[dict]) -> int:
        added = 0
        for raw in raw_rows:
            if not isinstance(raw, dict):
                continue
            mid = str(raw.get("songmid") or raw.get("mid") or "").strip()
            if not mid or not _ALBUM_MID_RE.fullmatch(mid) or mid in seen_mids:
                continue
            seen_mids.add(mid)
            sid_val = raw.get("songid") if raw.get("songid") is not None else raw.get("id")
            if isinstance(sid_val, (str, int)) and not isinstance(sid_val, bool):
                sid_s = str(sid_val).strip()
                if sid_s:
                    seen_ids.add(sid_s)
            ordered_rows.append(raw)
            added += 1
            if len(ordered_rows) >= max_tracks:
                break
        return added

    _ingest_rows(initial_rows)
    batches_fetched = 1
    declared_total = max(declared_songnum, len(all_songmids), len(all_songids), len(ordered_rows))
    target = min(declared_total, max_tracks) if declared_total > 0 else max_tracks

    # Phase 1: Paginate via song_begin / song_num across multiple pages
    offset = len(initial_rows)
    effective_page_size = max(1, min(chunk, len(initial_rows) or chunk))
    max_pages = max(4, (target // effective_page_size) + 4)
    pages_tried = 0
    while len(ordered_rows) < target and offset > 0 and pages_tried < max_pages:
        provider._remaining(deadline, cancel)
        req_num = min(chunk, target - len(ordered_rows))
        page_url = working_host + "/v8/fcg-bin/fcg_v8_playlist_cp.fcg?" + urlencode({
            "id": playlist_id,
            "format": "json",
            "newsong": 1,
            "platform": "jqspaframe.json",
            "onlysong": 1,
            "song_begin": offset,
            "song_num": req_num,
        })
        try:
            page_payload = provider._json(page_url, cancel=cancel, deadline=deadline, proxy=proxy,
                                          referer="https://y.qq.com/")
        except MediaCancelled:
            raise
        except (MediaTransportError, MusicProviderError):
            break
        batches_fetched += 1
        pages_tried += 1
        _meta, page_rows = _qq_extract_playlist_rows(page_payload)
        if not page_rows:
            break
        added = _ingest_rows(page_rows)
        if added <= 0:
            break
        offset += len(page_rows)

    # Phase 2: If playlist truncated songlist on page 1 but exposed full songmids/songids,
    # batch-hydrate the remaining entries via fcg_play_single_song.fcg.
    if len(ordered_rows) < target and (all_songmids or all_songids):
        use_mids = bool(all_songmids)
        missing_keys = (
            [m for m in all_songmids if m not in seen_mids]
            if use_mids
            else [s for s in all_songids if s not in seen_ids]
        )
        need = max(0, target - len(ordered_rows))
        missing_keys = missing_keys[:need]
        for start in range(0, len(missing_keys), chunk):
            provider._remaining(deadline, cancel)
            batch_keys = missing_keys[start:start + chunk]
            if not batch_keys:
                continue
            param_name = "songmid" if use_mids else "songid"
            hydrate_url = working_host + "/v8/fcg-bin/fcg_play_single_song.fcg?" + urlencode({
                param_name: ",".join(batch_keys),
                "format": "json",
            })
            try:
                hydrate_payload = provider._json(hydrate_url, cancel=cancel, deadline=deadline, proxy=proxy,
                                                 referer="https://y.qq.com/")
            except MediaCancelled:
                raise
            except (MediaTransportError, MusicProviderError):
                break
            batches_fetched += 1
            hydrated_rows = hydrate_payload.get("data") if isinstance(hydrate_payload, dict) else None
            if not isinstance(hydrated_rows, list) and isinstance(hydrate_payload, dict):
                hydrated_rows = hydrate_payload.get("songs") if isinstance(hydrate_payload.get("songs"), list) else []
            if not hydrated_rows:
                continue
            # Preserve requested batch_keys order when hydrating
            by_key: dict[str, dict] = {}
            for row in hydrated_rows:
                if not isinstance(row, dict):
                    continue
                k = str(row.get("mid") or row.get("songmid") or "").strip() if use_mids else str(
                    row.get("id") if row.get("id") is not None else (row.get("songid") or "")
                ).strip()
                if k:
                    by_key[k] = row
            batch_ordered = [by_key[k] for k in batch_keys if k in by_key]
            if not batch_ordered:
                batch_ordered = [r for r in hydrated_rows if isinstance(r, dict)]
            _ingest_rows(batch_ordered)

    numbered_rows = []
    for idx, raw in enumerate(ordered_rows[:max_tracks], start=1):
        copied = dict(raw)
        copied["track_number"] = idx
        numbered_rows.append(copied)
    tracks = _qq_items(
        provider,
        numbered_rows,
        max_tracks,
        fallback_cover=cover,
        extra_evidence=("qq:playlist",),
    )
    if not tracks:
        raise MusicProviderError("QQ音乐歌单里没有可解析的歌曲")
    total = max(declared_total, len(tracks))
    truncated = total > len(tracks) and len(tracks) >= max_tracks
    return QingPlaylistResult(
        source="tx",
        playlist_id=str(playlist_id),
        title=_clean(pl_meta.get("dissname"), 1024) or "未命名歌单",
        creator=_clean(pl_meta.get("nickname"), 512),
        cover_url=cover,
        description=_clean(pl_meta.get("desc"), 2048),
        total=total,
        tracks=tracks,
        batches_fetched=batches_fetched,
        truncated=truncated,
    )


# ---- Kugou catalogue -------------------------------------------------------
def _kugou_song_item(
    provider,
    row: dict,
    *,
    album_fallback: str = "",
    artist_fallback: str = "",
    cover_fallback: str = "",
    track_number: int | None = None,
    official_album: bool = False,
) -> CatalogItem | None:
    if not isinstance(row, dict):
        return None
    digest = (
        row.get("FileHash")
        or row.get("SQFileHash")
        or row.get("HQFileHash")
        or row.get("hash")
        or row.get("sqhash")
        or row.get("320hash")
    )
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9A-Fa-f]{16,64}", digest):
        return None
    raw_title = row.get("SongName") or row.get("songname") or row.get("name") or ""
    raw_artist = row.get("SingerName") or row.get("singername") or row.get("author_name") or ""
    filename = row.get("filename") or row.get("FileName") or ""
    if not raw_title and isinstance(filename, str) and " - " in filename:
        left, _, right = filename.partition(" - ")
        raw_title = right
        if not raw_artist:
            raw_artist = left
    elif not raw_title:
        raw_title = filename
    title = _clean(raw_title, 1024)
    if not title:
        return None
    creators = _plain_artists(raw_artist or artist_fallback)
    album_name = _clean(row.get("AlbumName") or row.get("album_name") or album_fallback, 1024)
    duration = _integer(
        row.get("Duration") if row.get("Duration") is not None else row.get("duration"),
        minimum=1,
        maximum=7 * 86400,
    )
    trans = row.get("trans_param") if isinstance(row.get("trans_param"), dict) else {}
    cover_raw = (
        row.get("Image")
        or row.get("image")
        or row.get("img")
        or trans.get("union_cover")
        or ""
    )
    artwork = _kugou_cover(cover_raw) or cover_fallback
    _, parsed_no = _parse_track_position(row)
    effective_no = track_number if track_number is not None else parsed_no
    extra = ("kugou:official_album",) if official_album else ()
    evidence = _evidence_with_track_number(("kugou:catalog",), effective_no, *extra)
    return CatalogItem(
        provider.info.id,
        digest.lower(),
        "music",
        title,
        creators=creators,
        album=album_name,
        duration=float(duration) if duration else None,
        source_url="https://www.kugou.com/song/#hash=" + digest.lower(),
        artwork_url=artwork,
        description="酷狗目录条目；完整文件通过同曲匹配到免登录来源后解析。",
        formats=("FLAC", "MP3"),
        evidence=evidence,
    )


def _kugou_album_tracks(
    provider,
    album_id: str,
    *,
    album_name: str = "",
    artist_name: str = "",
    cover_url: str = "",
    limit: int = MAX_LIMIT,
    cancel,
    deadline,
    proxy,
) -> tuple[CatalogItem, ...]:
    clean_id = str(album_id or "").strip()
    if not _DIGITS_ID_RE.fullmatch(clean_id):
        raise MusicProviderError("酷狗专辑 ID 应为数字")
    rows = None
    last_err = None
    for host in ("https://mobilecdn.kugou.com", "https://msearch.kugou.com", "https://mobiles.kugou.com"):
        url = host + "/api/v3/album/song?" + urlencode({
            "albumid": clean_id,
            "page": 1,
            "pagesize": max(1, min(int(limit), 100)),
            "version": 9108,
        })
        try:
            value = provider._json(url, cancel=cancel, deadline=deadline, proxy=proxy,
                                   referer="https://www.kugou.com/")
        except MediaCancelled:
            raise
        except (MediaTransportError, MusicProviderError) as exc:
            last_err = exc
            continue
        data = value.get("data") if isinstance(value, dict) else None
        cand_rows = data.get("info") if isinstance(data, dict) else None
        if not isinstance(cand_rows, list) and isinstance(data, dict):
            cand_rows = data.get("lists") if isinstance(data.get("lists"), list) else None
        if isinstance(cand_rows, list):
            rows = cand_rows
            if not album_name and isinstance(data, dict):
                album_name = _clean(data.get("albumname") or data.get("album_name"), 1024)
            if not artist_name and isinstance(data, dict):
                artist_name = _clean(data.get("singername"), 512)
            if not cover_url and isinstance(data, dict):
                cover_url = _kugou_cover(data.get("imgurl") or data.get("image") or "")
            break
    if rows is None:
        if last_err is not None:
            raise last_err
        return ()

    entries = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        disc, track_no = _parse_track_position(row)
        entries.append((disc, track_no, idx, row))
    ordered = _order_album_entries(entries)
    items, seen = [], set()
    for track_no, row in ordered:
        item = _kugou_song_item(
            provider,
            row,
            album_fallback=album_name,
            artist_fallback=artist_name,
            cover_fallback=cover_url,
            track_number=track_no,
            official_album=True,
        )
        if item is None or item.item_id in seen:
            continue
        seen.add(item.item_id)
        items.append(item)
        if len(items) >= limit:
            break
    return tuple(items)


def _kugou_album_expand(provider, query, limit, cancel, deadline, proxy) -> tuple[CatalogItem, ...]:
    if _check_cancel(cancel):
        return ()
    alb_deadline = min(deadline, time.monotonic() + 2.0)
    candidates = []
    for host in ("https://msearch.kugou.com", "https://mobiles.kugou.com"):
        search_url = host + "/api/v3/search/album?" + urlencode({
            "format": "json",
            "keyword": query[:128],
            "page": 1,
            "pagesize": 8,
        })
        try:
            payload = provider._json(search_url, cancel=cancel, deadline=alb_deadline, proxy=proxy,
                                     referer="https://www.kugou.com/")
        except MediaCancelled:
            raise
        except (MediaTransportError, MusicProviderError):
            continue
        data = payload.get("data") if isinstance(payload, dict) else None
        rows = data.get("info") if isinstance(data, dict) else None
        if not isinstance(rows, list) and isinstance(data, dict):
            rows = data.get("lists") if isinstance(data.get("lists"), list) else []
        if not isinstance(rows, list):
            continue
        for alb in rows[:12]:
            if not isinstance(alb, dict):
                continue
            aid = alb.get("albumid") if alb.get("albumid") is not None else alb.get("AlbumID")
            aid_str = str(aid).strip() if isinstance(aid, (str, int)) and not isinstance(aid, bool) else ""
            if not _DIGITS_ID_RE.fullmatch(aid_str):
                continue
            aname = str(alb.get("albumname") or alb.get("album_name") or alb.get("AlbumName") or "")
            sname = str(alb.get("singername") or alb.get("SingerName") or "")
            candidates.append((aid_str, aname, sname, alb))
        if candidates:
            break
    matched = _match_official_album(query, candidates)
    if matched is None:
        return ()
    aid_str, aname, sname, alb_meta = matched
    cover = _kugou_cover(alb_meta.get("imgurl") or alb_meta.get("image") or "") if isinstance(alb_meta, dict) else ""
    info_deadline = min(deadline, time.monotonic() + 2.0)
    try:
        return _kugou_album_tracks(
            provider,
            aid_str,
            album_name=aname,
            artist_name=sname,
            cover_url=cover,
            limit=limit,
            cancel=cancel,
            deadline=info_deadline,
            proxy=proxy,
        )
    except MediaCancelled:
        raise
    except (MediaTransportError, MusicProviderError):
        return ()


def _kugou_song_search_only(provider, query, limit, cancel, deadline, proxy):
    pagesize = max(1, min(limit, 30))
    url = "https://songsearch.kugou.com/song_search_v2?" + urlencode(
        {"keyword": query[:256], "page": 1, "pagesize": pagesize, "platform": "WebFilter",
         "userid": -1, "clientver": 2000, "iscorrection": 1, "privilege_filter": 0, "filter": 10,
         "token": "", "appid": 1014})
    structure_ok = False
    try:
        value = provider._json(url, cancel=cancel, deadline=deadline, proxy=proxy,
                               referer="https://www.kugou.com/")
        data = value.get("data")
        rows = data.get("lists") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise MusicProviderError("酷狗线路搜索结构无效")
        structure_ok = True
        items = []
        for row in rows[:limit]:
            item = _kugou_song_item(provider, row)
            if item is not None:
                items.append(item)
        if items:
            return tuple(items), True
    except MediaCancelled:
        raise
    except (MediaTransportError, MusicProviderError):
        pass

    for host in ("https://msearch.kugou.com", "https://mobiles.kugou.com"):
        mobile_url = host + "/api/v3/search/song?" + urlencode(
            {"format": "json", "keyword": query[:256], "page": 1, "pagesize": pagesize, "showtype": 1})
        try:
            value = provider._json(mobile_url, cancel=cancel, deadline=deadline, proxy=proxy,
                                   referer="https://www.kugou.com/")
        except MediaCancelled:
            raise
        except (MediaTransportError, MusicProviderError):
            continue
        data = value.get("data")
        rows = data.get("info") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            continue
        structure_ok = True
        items = []
        for row in rows[:limit]:
            item = _kugou_song_item(provider, row)
            if item is not None:
                items.append(item)
        if items:
            return tuple(items), True

    return (), structure_ok


def _kugou_search(provider, query, limit, cancel, deadline, proxy):
    """Kugou catalogue search: legacy songsearch_v2 first, mobile HTTPS fallback, plus official album expansion."""
    expand = provider._should_expand_albums() if hasattr(provider, "_should_expand_albums") else False
    if not expand:
        items, structure_ok = _kugou_song_search_only(provider, query, limit, cancel, deadline, proxy)
        if items:
            return items
        if structure_ok:
            return ()
        raise MusicProviderError("酷狗线路搜索结构无效")

    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="kg-search")
    try:
        f_song = pool.submit(_kugou_song_search_only, provider, query, limit, cancel, deadline, proxy)
        f_alb = pool.submit(_kugou_album_expand, provider, query, limit, cancel, deadline, proxy)
        try:
            found, structure_ok = f_song.result(timeout=max(0.2, deadline - time.monotonic()))
        except Exception:
            found, structure_ok = (), False
        try:
            album_items = f_alb.result(timeout=max(0.1, deadline - time.monotonic()))
        except Exception:
            album_items = ()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if album_items:
        seen_ids: set[str] = set()
        merged = []
        for item in (*album_items, *found):
            if item.item_id not in seen_ids:
                seen_ids.add(item.item_id)
                merged.append(item)
        return tuple(merged[:limit])
    if found:
        return tuple(found[:limit])
    if structure_ok:
        return ()
    raise MusicProviderError("酷狗线路搜索结构无效")


# ---- Kuwo catalogue --------------------------------------------------------
def _kuwo_song_item(
    provider,
    row: dict,
    *,
    album_fallback: str = "",
    artist_fallback: str = "",
    cover_fallback: str = "",
    track_number: int | None = None,
    official_album: bool = False,
) -> CatalogItem | None:
    if not isinstance(row, dict):
        return None
    title = _clean(row.get("SONGNAME") or row.get("name") or row.get("songname"), 1024)
    raw_rid = row.get("MUSICRID") or row.get("musicrid") or row.get("rid") or row.get("id") or ""
    rid_str = str(raw_rid).strip() if isinstance(raw_rid, (str, int)) and not isinstance(raw_rid, bool) else ""
    match = re.fullmatch(r"(?:MUSIC_)?([0-9]{1,18})", rid_str)
    if not title or match is None:
        return None
    song_id = match.group(1)
    duration = _integer(
        row.get("duration") if row.get("duration") is not None else row.get("DURATION"),
        minimum=1,
        maximum=7 * 86400,
    )
    cover_raw = (
        row.get("web_albumpic_short")
        or row.get("albumpic")
        or row.get("pic")
        or row.get("hts_MVPIC")
        or ""
    )
    artwork = _kuwo_cover(cover_raw) or cover_fallback
    creators = _plain_artists(row.get("ARTIST") or row.get("artist") or artist_fallback)
    album_name = _clean(row.get("ALBUM") or row.get("album") or album_fallback, 1024)
    _, parsed_no = _parse_track_position(row)
    effective_no = track_number if track_number is not None else parsed_no
    extra = ("kuwo:official_album",) if official_album else ()
    evidence = _evidence_with_track_number(("kuwo:catalog",), effective_no, *extra)
    return CatalogItem(
        provider.info.id,
        song_id,
        "music",
        title,
        creators=creators,
        album=album_name,
        duration=float(duration) if duration else None,
        source_url="https://www.kuwo.cn/play_detail/" + song_id,
        artwork_url=artwork,
        description="酷我目录条目；完整文件通过同曲匹配到免登录来源后解析。",
        formats=("FLAC", "MP3"),
        evidence=evidence,
    )


def _kuwo_album_tracks(
    provider,
    album_id: str,
    *,
    album_name: str = "",
    artist_name: str = "",
    cover_url: str = "",
    limit: int = MAX_LIMIT,
    cancel,
    deadline,
    proxy,
) -> tuple[CatalogItem, ...]:
    clean_id = str(album_id or "").strip()
    if not _DIGITS_ID_RE.fullmatch(clean_id):
        raise MusicProviderError("酷我专辑 ID 应为数字")
    url = "https://search.kuwo.cn/r.s?" + urlencode({
        "stype": "albuminfo",
        "albumid": clean_id,
        "pn": 0,
        "rn": max(1, min(int(limit), 100)),
        "rformat": "json",
        "encoding": "utf8",
        "show_copyright_off": 1,
        "pcmp4": 1,
        "vipver": "MUSIC_9.1.1.2_BCS2",
    })
    value = provider._kuwo(url, cancel=cancel, deadline=deadline, proxy=proxy, referer="https://www.kuwo.cn/")
    rows = value.get("musiclist") if isinstance(value.get("musiclist"), list) else None
    if rows is None:
        data = value.get("data") if isinstance(value.get("data"), dict) else None
        if isinstance(data, dict):
            for key in ("musicList", "musiclist", "list"):
                if isinstance(data.get(key), list):
                    rows = data[key]
                    break
    if rows is None and isinstance(value.get("abslist"), list):
        rows = value["abslist"]
    if not isinstance(rows, list):
        return ()

    alb_title = _clean(album_name or value.get("name") or value.get("album"), 1024)
    alb_artist = _clean(artist_name or value.get("artist"), 512)
    alb_cover = cover_url or _kuwo_cover(value.get("img") or value.get("pic") or "")
    entries = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        disc, track_no = _parse_track_position(row)
        entries.append((disc, track_no, idx, row))
    ordered = _order_album_entries(entries)
    items, seen = [], set()
    for track_no, row in ordered:
        item = _kuwo_song_item(
            provider,
            row,
            album_fallback=alb_title,
            artist_fallback=alb_artist,
            cover_fallback=alb_cover,
            track_number=track_no,
            official_album=True,
        )
        if item is None or item.item_id in seen:
            continue
        seen.add(item.item_id)
        items.append(item)
        if len(items) >= limit:
            break
    return tuple(items)


def _kuwo_album_expand(provider, query, limit, cancel, deadline, proxy) -> tuple[CatalogItem, ...]:
    if _check_cancel(cancel):
        return ()
    alb_deadline = min(deadline, time.monotonic() + 2.0)
    search_url = "https://search.kuwo.cn/r.s?" + urlencode({
        "all": query[:128],
        "ft": "album",
        "itemset": "web_2013",
        "client": "kt",
        "pn": 0,
        "rn": 8,
        "rformat": "json",
        "encoding": "utf8",
    })
    try:
        payload = provider._kuwo(search_url, cancel=cancel, deadline=alb_deadline, proxy=proxy,
                                 referer="https://www.kuwo.cn/")
    except MediaCancelled:
        raise
    except (MediaTransportError, MusicProviderError):
        return ()
    rows = payload.get("albumlist") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return ()
    candidates = []
    for alb in rows[:12]:
        if not isinstance(alb, dict):
            continue
        aid = alb.get("albumid") if alb.get("albumid") is not None else alb.get("id")
        aid_str = str(aid).strip() if isinstance(aid, (str, int)) and not isinstance(aid, bool) else ""
        if not _DIGITS_ID_RE.fullmatch(aid_str):
            continue
        aname = str(alb.get("name") or alb.get("album") or "")
        sname = str(alb.get("artist") or "")
        candidates.append((aid_str, aname, sname, alb))
    matched = _match_official_album(query, candidates)
    if matched is None:
        return ()
    aid_str, aname, sname, alb_meta = matched
    cover = _kuwo_cover(alb_meta.get("pic") or alb_meta.get("img") or "") if isinstance(alb_meta, dict) else ""
    info_deadline = min(deadline, time.monotonic() + 2.0)
    try:
        return _kuwo_album_tracks(
            provider,
            aid_str,
            album_name=aname,
            artist_name=sname,
            cover_url=cover,
            limit=limit,
            cancel=cancel,
            deadline=info_deadline,
            proxy=proxy,
        )
    except MediaCancelled:
        raise
    except (MediaTransportError, MusicProviderError):
        return ()


def _kuwo_song_search_only(provider, query, limit, cancel, deadline, proxy):
    url = "https://search.kuwo.cn/r.s?" + urlencode(
        {"all": query[:256], "ft": "music", "itemset": "web_2013", "client": "kt", "pn": 0,
         "rn": max(1, min(limit, 30)), "rformat": "json", "encoding": "utf8"})
    value = provider._kuwo(url, cancel=cancel, deadline=deadline, proxy=proxy, referer="https://www.kuwo.cn/")
    rows = value.get("abslist")
    if not isinstance(rows, list):
        raise MusicProviderError("酷我线路搜索结构无效")
    items = []
    for row in rows[:limit]:
        item = _kuwo_song_item(provider, row)
        if item is not None:
            items.append(item)
    return tuple(items)


def _kuwo_search(provider, query, limit, cancel, deadline, proxy):
    expand = provider._should_expand_albums() if hasattr(provider, "_should_expand_albums") else False
    if not expand:
        return _kuwo_song_search_only(provider, query, limit, cancel, deadline, proxy)

    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="kw-search")
    try:
        f_song = pool.submit(_kuwo_song_search_only, provider, query, limit, cancel, deadline, proxy)
        f_alb = pool.submit(_kuwo_album_expand, provider, query, limit, cancel, deadline, proxy)
        song_exc = None
        try:
            found = f_song.result(timeout=max(0.2, deadline - time.monotonic()))
        except Exception as exc:
            found = ()
            song_exc = exc
        try:
            album_items = f_alb.result(timeout=max(0.1, deadline - time.monotonic()))
        except Exception:
            album_items = ()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if album_items:
        seen_ids: set[str] = set()
        merged = []
        for item in (*album_items, *found):
            if item.item_id not in seen_ids:
                seen_ids.add(item.item_id)
                merged.append(item)
        return tuple(merged[:limit])
    if song_exc is not None and not found:
        raise song_exc
    return tuple(found[:limit])


# ---- Migu 24-bit / ZQ Hi-Res catalogue & gateway provider ------------------
_MIGU_RID_RE = re.compile(r"[A-Za-z0-9_-]{3,64}\Z", re.ASCII)
_MIGU_DURATION_TEXT_RE = re.compile(r"^(\d{1,4}):(\d{1,2})(?::(\d{1,2}))?$")
_MIGU_HIRES_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:zq(?:24|3d)?|sq24|hr|hi-?res|24-?bit|master)(?:$|[^a-z0-9])|至臻|母带",
    re.IGNORECASE,
)
_MIGU_LOSSLESS_RE = re.compile(r"(?:^|[^a-z0-9])(?:sq|flac|lossless)(?:$|[^a-z0-9])|无损", re.IGNORECASE)
_MIGU_HQ_RE = re.compile(r"(?:^|[^a-z0-9])(?:hq|320k(?:bps)?|320|exhigh)(?:$|[^a-z0-9])", re.IGNORECASE)
_MIGU_GATEWAY_HIRES_LEVELS = ("jymaster", "hires", "lossless", "exhigh", "standard")
_MIGU_GATEWAY_STD_LEVELS = ("hires", "lossless", "exhigh", "standard")


def _truthy_flag(value) -> bool:
    if value is True:
        return True
    if type(value) in (int, float):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "null", "none")
    return False


def _public_url_safe(value: str, *, allow_http: bool = False) -> str:
    candidate = _gateway_media_url(value) if allow_http else _media_url(value)
    if not candidate:
        return ""
    try:
        parsed = urlsplit(candidate)
        host = (parsed.hostname or "").rstrip(".").lower()
        if not host or host.endswith(".home.arpa"):
            return ""
        validate_public_http_url(candidate, resolve_dns=False)
    except (PublicHTTPURLError, ValueError):
        return ""
    return candidate


def _migu_cover(value) -> str:
    if isinstance(value, list):
        ordered = sorted(
            (row for row in value if isinstance(row, dict)),
            key=lambda r: str(r.get("imgSizeType") or ""),
            reverse=True,
        )
        for row in ordered:
            raw = row.get("img") or row.get("url") or row.get("pic") or ""
            safe = _public_url_safe(_https(raw))
            if safe:
                return safe
        return ""
    if isinstance(value, dict):
        return _public_url_safe(_https(value.get("img") or value.get("url") or ""))
    if isinstance(value, str):
        return _public_url_safe(_https(value.strip()))
    return ""


def _migu_duration(value, *, is_ms: bool = False) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            return None
        if is_ms or value > 36000:
            return float(value) / 1000.0 if value <= MAX_DURATION_MS else None
        return float(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        match = _MIGU_DURATION_TEXT_RE.match(raw)
        if match:
            parts = [int(p) for p in raw.split(":")]
            total = 0
            for part in parts:
                total = total * 60 + part
            return float(total) if 0 < total <= 7 * 86400 else None
        parsed = _integer(raw, minimum=1, maximum=MAX_DURATION_MS)
        if parsed is not None:
            return float(parsed) / 1000.0 if (is_ms or parsed > 36000) else float(parsed)
    return None


def migu_quality_hint(row: dict) -> str:
    """Inspect Migu upstream rate/format flags and return ``Hi-Res`` for ZQ/24bit, else ``FLAC``/``320k``/``128k``."""
    if not isinstance(row, dict):
        return "128k"
    has_hires = False
    has_flac = False
    has_hq = False

    def _scan_text(raw) -> None:
        nonlocal has_hires, has_flac, has_hq
        if not isinstance(raw, str) or not raw.strip():
            return
        text = raw.strip()
        if _MIGU_HIRES_RE.search(text):
            has_hires = True
        elif _MIGU_LOSSLESS_RE.search(text):
            has_flac = True
        elif _MIGU_HQ_RE.search(text):
            has_hq = True

    for flag_key in ("has24Bit", "has_24bit", "is24bit", "is_24bit", "hasZQ", "hasZq", "zq", "hasHiRes", "has_hires"):
        if _truthy_flag(row.get(flag_key)):
            has_hires = True
    for depth_key in ("bitDepth", "bit_depth", "bits"):
        depth = _integer(row.get(depth_key), minimum=1, maximum=64)
        if depth is not None and depth >= 24:
            has_hires = True
    for flac_key in ("hasSQ", "has_sq", "hasFlac", "has_flac", "lossless"):
        if _truthy_flag(row.get(flac_key)):
            has_flac = True
    for hq_key in ("hasHQ", "has_hq"):
        if _truthy_flag(row.get(hq_key)):
            has_hq = True
    for text_key in ("quality", "quality_hint", "qualityHint", "formatType", "androidNewFormatType", "resourceType"):
        val = row.get(text_key)
        if text_key == "resourceType" and isinstance(val, str) and val.strip().upper() == "E":
            has_hires = True
        else:
            _scan_text(val)

    for list_key in ("newRateFormats", "rateFormats", "rate_formats", "formats"):
        entries = row.get(list_key)
        if not isinstance(entries, list):
            continue
        for entry in entries[:32]:
            if isinstance(entry, str):
                _scan_text(entry)
                continue
            if not isinstance(entry, dict):
                continue
            res_type = str(entry.get("resourceType") or "").strip().upper()
            if res_type == "E":
                has_hires = True
            entry_depth = _integer(
                entry.get("bitDepth") if entry.get("bitDepth") is not None else entry.get("bit_depth"),
                minimum=1,
                maximum=64,
            )
            if entry_depth is not None and entry_depth >= 24:
                has_hires = True
            entry_sr = _integer(
                entry.get("sampleRate") if entry.get("sampleRate") is not None else entry.get("sample_rate"),
                minimum=8000,
                maximum=1_048_575,
            )
            if entry_sr is not None and entry_sr > 48000:
                has_hires = True
            for sub_key in (
                "formatType",
                "androidNewFormatType",
                "androidFormatType",
                "iosFormatType",
                "quality",
                "desc",
                "fileType",
                "androidFileType",
                "iosFileType",
            ):
                _scan_text(entry.get(sub_key))

    if has_hires:
        return "Hi-Res"
    if has_flac:
        return "FLAC"
    if has_hq:
        return "320k"
    return "128k"


def normalize_migu_song(row: dict) -> dict | None:
    """Normalize one Migu search entry into a safe dict carrying ``source='mg'`` and ``quality_hint``."""
    if not isinstance(row, dict):
        return None
    raw_rid = row.get("copyrightId") or row.get("copyright_id") or row.get("contentId") or row.get("id") or ""
    rid = str(raw_rid).strip() if isinstance(raw_rid, (str, int)) and not isinstance(raw_rid, bool) else ""
    if not rid or not _MIGU_RID_RE.fullmatch(rid):
        return None
    title = _clean(row.get("name") or row.get("songName") or row.get("title"), 1024)
    if not title:
        return None
    creators = _plain_artists(
        row.get("singers")
        or row.get("artists")
        or row.get("singerName")
        or row.get("singer")
        or row.get("artist")
    )
    album = ""
    albums = row.get("albums")
    if isinstance(albums, list) and albums:
        first_album = albums[0]
        if isinstance(first_album, dict):
            album = _clean(first_album.get("name") or first_album.get("title"), 1024)
        elif isinstance(first_album, str):
            album = _clean(first_album, 1024)
    if not album:
        raw_album = row.get("album")
        if isinstance(raw_album, dict):
            album = _clean(raw_album.get("name") or raw_album.get("title"), 1024)
        else:
            album = _clean(raw_album or row.get("albumName"), 1024)
    duration = _migu_duration(row.get("duration") if row.get("duration") is not None else row.get("length"))
    if duration is None:
        ms_val = row.get("dt") if row.get("dt") is not None else (
            row.get("duration_ms") if row.get("duration_ms") is not None else row.get("durationMs")
        )
        duration = _migu_duration(ms_val, is_ms=True)
    cover_url = (
        _migu_cover(row.get("imgItems"))
        or _migu_cover(row.get("albumImgs"))
        or _migu_cover(row.get("cover"))
        or _migu_cover(row.get("picUrl"))
    )
    quality_hint = migu_quality_hint(row)
    is_hires_24bit = quality_hint == "Hi-Res"
    if is_hires_24bit:
        formats = ("Hi-Res", "FLAC", "MP3")
    elif quality_hint == "FLAC":
        formats = ("FLAC", "MP3")
    else:
        formats = ("MP3",)
    disc_number, track_number = _parse_track_position(row)
    return {
        "source": "mg",
        "rid": rid,
        "title": title,
        "artist": " / ".join(creators),
        "creators": creators,
        "album": album,
        "duration": duration,
        "cover_url": cover_url,
        "source_url": "https://music.migu.cn/v3/music/song/" + rid,
        "quality_hint": quality_hint,
        "is_hires_24bit": is_hires_24bit,
        "formats": formats,
        "track_number": track_number,
        "disc_number": disc_number,
    }


def _extract_migu_rows(payload) -> list[dict]:
    if not isinstance(payload, dict):
        return []
    song_result = payload.get("songResultData")
    if isinstance(song_result, dict) and isinstance(song_result.get("result"), list):
        return [r for r in song_result["result"] if isinstance(r, dict)]
    for top_key in ("songList", "songs", "musics", "songItems"):
        if isinstance(payload.get(top_key), list):
            return [r for r in payload[top_key] if isinstance(r, dict)]
    data = payload.get("data")
    if isinstance(data, dict):
        for key in ("songs", "songList", "songItems", "list", "result", "musics"):
            if isinstance(data.get(key), list):
                return [r for r in data[key] if isinstance(r, dict)]
    result = payload.get("result")
    if isinstance(result, dict):
        for key in ("songs", "songList", "songItems", "list"):
            if isinstance(result.get(key), list):
                return [r for r in result[key] if isinstance(r, dict)]
    if isinstance(result, list):
        return [r for r in result if isinstance(r, dict)]
    return []


def _extract_migu_album_candidates(payload) -> list[tuple[str, str, str, dict]]:
    if not isinstance(payload, dict):
        return []
    raw_albums = None
    alb_result = payload.get("albumResultData")
    if isinstance(alb_result, dict) and isinstance(alb_result.get("result"), list):
        raw_albums = alb_result["result"]
    elif isinstance(payload.get("albums"), list):
        raw_albums = payload["albums"]
    elif isinstance(payload.get("data"), dict) and isinstance(payload["data"].get("albums"), list):
        raw_albums = payload["data"]["albums"]
    if not isinstance(raw_albums, list):
        return []
    candidates: list[tuple[str, str, str, dict]] = []
    for alb in raw_albums[:12]:
        if not isinstance(alb, dict):
            continue
        raw_id = alb.get("id") or alb.get("albumId") or alb.get("album_id") or ""
        aid = str(raw_id).strip() if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) else ""
        if not aid or not _MIGU_RID_RE.fullmatch(aid):
            continue
        aname = str(alb.get("name") or alb.get("title") or alb.get("albumName") or "")
        singers = _plain_artists(alb.get("singers") or alb.get("singer") or alb.get("singerName") or alb.get("artist"))
        candidates.append((aid, aname, " ".join(singers), alb))
    return candidates


class QingMiguProvider:
    """Migu Music (``source='mg'``) catalogue search & 24-bit ZQ/Hi-Res lossless gateway provider.

    Kept independent from ``LINE_IDS`` so existing 4-line ``QingLineProvider``
    contracts remain 100% unchanged while providing full Migu 24-bit Hi-Res support.
    """

    source_id = "mg"

    def __init__(
        self,
        *,
        provider_id: str = "qing_mg",
        name: str = "小粉源 · 咪咕音乐",
        homepage: str = "https://music.migu.cn/",
        description: str = "咪咕音乐公开目录检索与 24-bit ZQ/Hi-Res 无损网关解析；音质为来源标称，保存时按实际字节核验。",
        fetch=None,
        gateway=None,
        probe=None,
        expand_albums=None,
        session=None,
    ):
        if fetch is not None and not callable(fetch):
            raise MusicProviderError("咪咕线路传输服务无效")
        if gateway is not True and gateway is not None and not callable(getattr(gateway, "resolve", None)):
            raise MusicProviderError("咪咕网关解析器无效")
        if session is not None and not callable(getattr(session, "get", None)):
            raise MusicProviderError("咪咕线路会话无效")
        self._custom_session = session
        self._fixture_transport = fetch is not None
        self._fetch = fetch if fetch is not None else self._default_fetch
        self._expand_albums = None if expand_albums is None else bool(expand_albums)
        self._gateway = gateway
        self._gateways: dict[str, QingGateway] = {}
        self._probe = probe if callable(probe) else probe_media
        self.info = ProviderInfo(provider_id, name, "music", homepage=homepage, description=description)

    def http_session(self, proxy: str | None = None) -> requests.Session:
        """Return the provider's pooled 96-slot keep-alive :class:`requests.Session`."""
        if self._custom_session is not None:
            return self._custom_session
        return get_qing_http_session(proxy)

    @property
    def session(self) -> requests.Session:
        return self.http_session()

    def _default_fetch(
        self,
        url: str,
        *,
        referer: str = "",
        cancel=None,
        timeout: float = 25.0,
        max_bytes: int = MAX_BODY,
        proxy: str | None = None,
        user_agent: str = _UA,
    ):
        if self._custom_session is not None:
            return _fetch_via_pooled_session(
                url,
                referer=referer,
                cancel=cancel,
                timeout=timeout,
                max_bytes=max_bytes,
                proxy=proxy,
                user_agent=user_agent,
                session=self._custom_session,
            )
        return _runtime_fetch_document(
            url,
            referer=referer,
            cancel=cancel,
            timeout=timeout,
            max_bytes=max_bytes,
            proxy=proxy,
            user_agent=user_agent,
        )

    def _should_expand_albums(self) -> bool:
        if self._expand_albums is not None:
            return self._expand_albums
        return not self._fixture_transport

    def _deadline(self, timeout):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 120:
            raise MusicProviderError("咪咕线路请求时间范围无效")
        return time.monotonic() + float(timeout)

    @staticmethod
    def _remaining(deadline, cancel):
        _check_cancel(cancel)
        left = deadline - time.monotonic()
        if left <= 0:
            raise MusicProviderError("咪咕线路请求超时，请重试")
        return left

    def _document(self, url, *, cancel, deadline, proxy, referer):
        remaining = self._remaining(deadline, cancel)
        requested = urlsplit(url)
        response = self._fetch(
            url,
            cancel=cancel,
            timeout=remaining,
            proxy=proxy,
            referer=referer,
            max_bytes=MAX_BODY,
            user_agent=_UA,
        )
        _check_cancel(cancel)
        self._remaining(deadline, cancel)
        try:
            final = urlsplit(getattr(response, "url", ""))
        except (TypeError, ValueError):
            raise MusicProviderError("咪咕线路返回了无效地址") from None
        if (
            final.scheme != "https"
            or final.hostname != requested.hostname
            or getattr(response, "status", 200) != 200
            or getattr(response, "body_truncated", False)
        ):
            raise MusicProviderError("咪咕线路接口状态、跳转或完整性无效")
        body = getattr(response, "body", None)
        if not isinstance(body, bytes) or not body or len(body) > MAX_BODY:
            raise MusicProviderError("咪咕线路没有返回有界数据")
        content = str(getattr(response, "content_type", "")).partition(";")[0].strip().lower()
        if content.startswith(("audio/", "image/", "video/", "application/octet-stream")):
            raise MusicProviderError("咪咕线路没有返回JSON数据")
        try:
            return body.decode("utf-8-sig")
        except UnicodeError:
            raise MusicProviderError("咪咕线路数据不是有效UTF-8") from None

    def _json(self, url, *, cancel, deadline, proxy, referer):
        return _parse_json(self._document(url, cancel=cancel, deadline=deadline, proxy=proxy, referer=referer))

    def _gateway_client(self, proxy):
        if self._gateway is not True:
            return self._gateway
        key = proxy or ""
        client = self._gateways.get(key)
        if client is None:
            client = self._gateways[key] = shared_gateway(proxy)
        return client

    def _fetch_album_rows(
        self,
        album_id: str,
        *,
        album_name: str = "",
        cover_url: str = "",
        inline_songs: list[dict] | None = None,
        limit: int = MAX_LIMIT,
        cancel,
        deadline,
        proxy,
    ) -> list[dict]:
        clean_id = str(album_id or "").strip()
        if not clean_id or not _MIGU_RID_RE.fullmatch(clean_id):
            raise MusicProviderError("咪咕专辑标识无效")
        raw_songs = [r for r in inline_songs if isinstance(r, dict)] if isinstance(inline_songs, list) else []
        if not raw_songs:
            for endpoint in _MIGU_ALBUM_SONG_URLS:
                url = endpoint + "?" + urlencode({
                    "albumId": clean_id,
                    "pageNo": 1,
                    "pageSize": max(1, min(int(limit), 100)),
                })
                try:
                    payload = self._json(url, cancel=cancel, deadline=deadline, proxy=proxy,
                                         referer="https://music.migu.cn/")
                except MediaCancelled:
                    raise
                except (MediaTransportError, MusicProviderError):
                    continue
                extracted = _extract_migu_rows(payload)
                if extracted:
                    raw_songs = extracted
                    break
        if not raw_songs:
            return []

        entries = []
        for idx, raw_row in enumerate(raw_songs):
            parsed = normalize_migu_song(raw_row)
            if parsed is None:
                continue
            if not parsed["album"] and album_name:
                parsed["album"] = _clean(album_name, 1024)
            if not parsed["cover_url"] and cover_url:
                parsed["cover_url"] = cover_url
            entries.append((parsed.get("disc_number", 1), parsed.get("track_number"), idx, parsed))
        ordered = _order_album_entries(entries)
        result, seen = [], set()
        for track_no, parsed in ordered:
            if parsed["rid"] in seen:
                continue
            seen.add(parsed["rid"])
            updated = dict(parsed)
            updated["track_number"] = track_no
            updated["official_album"] = True
            result.append(updated)
            if len(result) >= limit:
                break
        return result

    def _row_to_catalog_item(self, row: dict) -> CatalogItem:
        evidence = [
            "migu:catalog",
            "migu:source:mg",
            "migu:quality_hint:" + row["quality_hint"],
        ]
        if row.get("is_hires_24bit"):
            evidence.append("migu:zq_24bit")
        extra = ("migu:official_album",) if row.get("official_album") else ()
        final_evidence = _evidence_with_track_number(evidence, row.get("track_number"), *extra)
        return CatalogItem(
            self.info.id,
            row["rid"],
            "music",
            row["title"],
            creators=row["creators"],
            album=row["album"],
            duration=row["duration"],
            source_url=row["source_url"],
            artwork_url=row["cover_url"],
            description="咪咕音乐目录条目；24-bit ZQ/Hi-Res 与无损档位由青听网关或公开聚合接口解析。",
            formats=row["formats"],
            evidence=final_evidence,
        )

    def album_tracks(
        self,
        album_id: str,
        *,
        limit: int = MAX_LIMIT,
        cancel=None,
        timeout: float = 25,
        proxy=None,
    ) -> tuple[CatalogItem, ...]:
        """Fetch cleanly ordered official Migu album tracks with ``track_number`` metadata preserved."""
        deadline = self._deadline(timeout)
        cap = max(1, min(int(limit), 200))
        rows = self._fetch_album_rows(album_id, limit=cap, cancel=cancel, deadline=deadline, proxy=proxy)
        return tuple(self._row_to_catalog_item(row) for row in rows[:cap])

    def search_rows(self, query, *, limit=25, cancel=None, timeout=25, proxy=None) -> tuple[dict, ...]:
        """Search Migu catalogue and return normalized song dicts with ``source='mg'`` & ``quality_hint``."""
        query, limit = _query_limit(query, limit)
        deadline = self._deadline(timeout)
        url = _MIGU_SEARCH_URL + "?" + urlencode({
            "text": query[:256],
            "pageNo": 1,
            "pageSize": max(1, min(limit, 30)),
            "searchSwitch": '{"song":1,"album":1}',
        })
        payload = self._json(url, cancel=cancel, deadline=deadline, proxy=proxy, referer="https://music.migu.cn/")
        rows = _extract_migu_rows(payload)

        album_rows: list[dict] = []
        album_candidates = _extract_migu_album_candidates(payload)
        if album_candidates and (self._should_expand_albums() or self._expand_albums is None):
            matched = _match_official_album(query, album_candidates)
            if matched is not None:
                aid, aname, _sname, alb_meta = matched
                alb_cover = _migu_cover(alb_meta.get("imgItems") or alb_meta.get("cover") or "")
                inline = alb_meta.get("songItems") if isinstance(alb_meta.get("songItems"), list) else (
                    alb_meta.get("songs") if isinstance(alb_meta.get("songs"), list) else None
                )
                try:
                    album_rows = self._fetch_album_rows(
                        aid,
                        album_name=aname,
                        cover_url=alb_cover,
                        inline_songs=inline,
                        limit=limit,
                        cancel=cancel,
                        deadline=min(deadline, time.monotonic() + 2.5),
                        proxy=proxy,
                    )
                except MediaCancelled:
                    raise
                except (MediaTransportError, MusicProviderError):
                    album_rows = []

        normalized, seen = [], set()
        for alb_row in album_rows:
            if alb_row["rid"] in seen:
                continue
            seen.add(alb_row["rid"])
            normalized.append(alb_row)
            if len(normalized) >= limit:
                return tuple(normalized)
        for raw_row in rows:
            parsed = normalize_migu_song(raw_row)
            if parsed is None or parsed["rid"] in seen:
                continue
            seen.add(parsed["rid"])
            normalized.append(parsed)
            if len(normalized) >= limit:
                break
        return tuple(normalized)

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None) -> SearchPage:
        query, limit = _query_limit(query, limit)
        if cursor:
            raise MusicProviderError("咪咕线路暂不支持翻页，请重新搜索")
        rows = self.search_rows(query, limit=limit, cancel=cancel, timeout=timeout, proxy=proxy)
        items = [self._row_to_catalog_item(row) for row in rows[:limit]]
        warning = (
            "本线路支持咪咕 24-bit ZQ/Hi-Res 与无损音质解析；音质为来源标称，保存时按实际字节核验。"
        )
        return SearchPage(self.info.id, tuple(items), "", (warning,), False)

    def _describe_migu_media(self, url: str, level: str, data: dict, *, cancel, deadline):
        encode = str(data.get("encode_type") or data.get("type") or "").strip().lower()
        size = _integer(data.get("size_bytes"), minimum=1, maximum=MAX_GD_BYTES)
        bitrate_kbps = _integer(data.get("bitrate_kbps"), minimum=1, maximum=100_000)
        sample_rate = _integer(data.get("sample_rate"), minimum=8000, maximum=1_048_575)
        bit_depth = _integer(data.get("bit_depth"), minimum=1, maximum=64)
        path_lower = urlsplit(url).path.lower()
        if encode == "flac" or ".flac" in path_lower:
            if size is None and not self._fixture_transport:
                try:
                    info = self._probe(url, cancel=cancel, timeout=min(3.0, self._remaining(deadline, cancel)))
                    size = _integer(getattr(info, "total_bytes", None), minimum=1, maximum=MAX_GD_BYTES)
                except MediaCancelled:
                    raise
                except Exception:
                    pass
            bitrate = bitrate_kbps * 1000 if bitrate_kbps else None
            return "flac", "flac", True, "audio/flac", bitrate, size, sample_rate, bit_depth
        if encode == "mp3" or ".mp3" in path_lower:
            bitrate = (bitrate_kbps * 1000) if bitrate_kbps else (128000 if level == "standard" else 320000)
            return "mp3", "mp3", False, "audio/mpeg", bitrate, size, sample_rate, bit_depth
        if encode in ("m4a", "aac") or ".m4a" in path_lower or ".aac" in path_lower:
            bitrate = bitrate_kbps * 1000 if bitrate_kbps else None
            return "aac", "m4a", False, "audio/mp4", bitrate, size, sample_rate, bit_depth
        return None

    def detail(self, item, *, cancel=None, timeout=25, proxy=None) -> tuple[DownloadOption, ...]:
        if (
            not isinstance(item, CatalogItem)
            or item.provider_id != self.info.id
            or item.kind != "music"
            or item.redacted
            or not item.item_id.isascii()
        ):
            raise MusicProviderError("选中的咪咕线路条目身份无效，请重新搜索")
        deadline = self._deadline(timeout)
        options = self._gateway_options(item, cancel=cancel, deadline=deadline, proxy=proxy)
        if options:
            return options
        gd_options = self._resolve_gd_migu(item, cancel=cancel, deadline=deadline, proxy=proxy)
        if gd_options:
            return gd_options
        return (DownloadOption(
            item.provider_id,
            item.item_id,
            "unavailable",
            title=item.title,
            availability="unavailable",
            source_url=item.source_url,
            note=_NO_URL,
        ),)

    def _gateway_options(self, item: CatalogItem, *, cancel, deadline, proxy) -> tuple[DownloadOption, ...]:
        if self._gateway is None:
            return ()
        if self._gateway is True and self._fixture_transport:
            return ()
        client = self._gateway_client(proxy)
        if client is None or is_qing_node_tripped(HAITANGW_HOST):
            return ()
        is_zq_hires = ("migu:zq_24bit" in item.evidence) or ("Hi-Res" in item.formats)
        levels = _MIGU_GATEWAY_HIRES_LEVELS if is_zq_hires else _MIGU_GATEWAY_STD_LEVELS
        options, seen_urls, seen_groups = [], set(), set()
        for level in levels:
            remaining = self._remaining(deadline, cancel)
            try:
                data = client.resolve("mg", item.item_id, level, cancel=cancel,
                                      timeout=min(QING_FAST_TIMEOUT_S, remaining))
            except (QingGatewayError, MusicProviderError) as gw_err:
                if _is_gateway_outage_error(gw_err):
                    trip_qing_node(HAITANGW_HOST, cooldown_s=HAITANGW_COOLDOWN_S)
                    break
                continue
            if not isinstance(data, dict):
                continue
            media = _public_url_safe(str(data.get("url") or ""), allow_http=True)
            if not media or media in seen_urls:
                continue
            described = self._describe_migu_media(media, level, data, cancel=cancel, deadline=deadline)
            if described is None:
                continue
            codec, container, lossless, mime, bitrate, size, sample_rate, bit_depth = described
            group = (codec, container, lossless, bitrate, sample_rate, bit_depth)
            if group in seen_groups:
                continue
            seen_urls.add(media)
            seen_groups.add(group)
            resolved_level = str(data.get("resolved_level") or level).strip().lower()
            is_hi_res_opt = lossless and (
                (bit_depth is not None and bit_depth >= 24)
                or (sample_rate is not None and sample_rate > 48000)
                or resolved_level in ("jymaster", "hires")
            )
            label = (
                "至臻 24bit Hi-Res FLAC"
                if (is_hi_res_opt and (bit_depth == 24 or is_zq_hires))
                else (_LEVEL_LABELS.get(resolved_level) or _LEVEL_LABELS.get(level) or level)
            )
            evidence = [
                "qing:gateway",
                "migu:source:mg",
                "source:level:" + resolved_level,
                "source:reported_metadata_not_file_verified",
            ]
            if is_hi_res_opt:
                evidence.append("migu:quality_hint:Hi-Res")
            quality = AudioQuality(
                codec=codec,
                container=container,
                sample_rate=sample_rate,
                bit_depth=bit_depth,
                bitrate=bitrate,
                lossless=lossless,
                verified=False,
                label=label,
            )
            options.append(DownloadOption(
                self.info.id,
                item.item_id,
                f"mg-{resolved_level}-{media[-20:]}",
                title=item.title,
                url=media,
                format=container.upper(),
                mime=mime,
                size_bytes=size,
                quality=quality,
                availability="public",
                source_url=item.source_url,
                is_original=True,
                evidence=tuple(evidence),
                note="青听网关咪咕线路返回的音轨；保存时按实际字节与音频头核验。",
                recording_id="gw:mg:" + item.item_id,
            ))
        return tuple(options)

    def _resolve_gd_migu(self, item: CatalogItem, *, cancel, deadline, proxy) -> tuple[DownloadOption, ...]:
        options, seen = [], set()
        for tier in (999, 740, 320, 128):
            self._remaining(deadline, cancel)
            url = _GD_ENDPOINT + "?" + urlencode({
                "types": "url",
                "source": "migu",
                "id": item.item_id,
                "br": str(tier),
            })
            try:
                tier_deadline = min(deadline, time.monotonic() + _MAX_TIER_PROBE_S)
                value = self._json(url, cancel=cancel, deadline=tier_deadline, proxy=proxy,
                                   referer="https://music.gdstudio.xyz/")
            except (MusicProviderError, MediaTransportError):
                continue
            if not isinstance(value, dict) or value.get("error") or value.get("detail"):
                continue
            media = _public_url_safe(str(value.get("url") or ""), allow_http=False)
            described = _suffix_format(media) if media else None
            if not media or described is None or media in seen:
                continue
            seen.add(media)
            codec, container, lossless, mime = described
            actual = _integer(value.get("br"), minimum=1, maximum=10000)
            size = _integer(value.get("size"), minimum=1, maximum=MAX_GD_BYTES)
            is_hires = lossless and tier == 999 and ("migu:zq_24bit" in item.evidence or "Hi-Res" in item.formats)
            label = "咪咕 24bit Hi-Res FLAC" if is_hires else (
                f"来源标称无损 · {actual} kbps" if (lossless and actual)
                else ("来源标称无损 FLAC" if lossless else f"来源标称 {actual or tier} kbps {container.upper()}")
            )
            options.append(DownloadOption(
                self.info.id,
                item.item_id,
                f"mg-gd-{tier}-{container}",
                title=item.title,
                url=media,
                format=container.upper(),
                mime=mime,
                size_bytes=size,
                quality=AudioQuality(
                    codec=codec,
                    container=container,
                    bitrate=(actual * 1000) if actual else None,
                    lossless=lossless,
                    verified=False,
                    label=label,
                ),
                availability="public",
                source_url=item.source_url,
                is_original=True,
                evidence=(
                    "gdstudio:aggregate_url",
                    "migu:source:mg",
                    "source:reported_metadata_not_file_verified",
                ),
                note="经公开聚合接口解析的咪咕音轨；保存时按实际字节核验。",
                recording_id="mg:" + item.item_id,
            ))
        return tuple(options)


def _parse_json(text):
    try:
        value = json.loads(text, object_pairs_hook=_json_pairs, parse_constant=_reject_constant)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise MusicProviderError("青听线路返回的数据无法解析") from error
    _validate_tree(value)
    return value


def _parse_kuwo(text):
    if text.lstrip().startswith("{"):
        try:
            return _parse_json(text)
        except MusicProviderError:
            pass
    translated = (text.replace("null", "None").replace("true", "True").replace("false", "False")
                  .replace("\\/", "/"))
    try:
        value = ast.literal_eval(translated)
    except (ValueError, SyntaxError, TypeError, RecursionError, MemoryError):
        raise MusicProviderError("酷我线路返回的数据无法解析") from None
    if not isinstance(value, dict):
        raise MusicProviderError("酷我线路返回的数据结构无效")
    _validate_tree(value)
    return value


_LINES = {
    "kg": _Line("小狗源 · 酷狗", "https://www.kugou.com/",
                "青听音源的小狗线路：酷狗目录检索，完整文件由青听音乐网关解析；失败时回退同曲匹配。",
                _kugou_search),
    "tx": _Line("小Q源 · QQ音乐", "https://y.qq.com/",
                "青听音源的小Q线路：QQ音乐目录检索，完整文件由青听音乐网关解析；失败时回退同曲匹配。",
                _qq_search),
    "wy": _Line("小云源 · 网易云", "https://music.163.com/",
                "青听音源的小云线路：网易云全库检索，完整文件由青听音乐网关解析，"
                "标准到无损/Hi-Res按实际返回列出。",
                _netease_search),
    "kw": _Line("小窝源 · 酷我", "https://www.kuwo.cn/",
                "青听音源的小窝线路：酷我目录检索，完整文件由青听音乐网关解析；失败时回退同曲匹配。",
                _kuwo_search),
}
LINE_IDS = tuple(_LINES)


def line_metadata(source_id):
    line = _LINES.get(source_id)
    return None if line is None else dict(name=line.name, homepage=line.homepage,
                                          description=line.description)


def fetch_netease_playlist(
    playlist_ref: str,
    *,
    fetch=None,
    provider: QingLineProvider | None = None,
    max_tracks: int = PLAYLIST_MAX_TRACKS,
    batch_size: int = PLAYLIST_BATCH_SIZE,
    cancel=None,
    timeout: float = 25,
    proxy=None,
) -> QingPlaylistResult:
    """Hydrate a full NetEase playlist (>100 / >500 tracks) via batched ``/api/song/detail`` calls."""
    prov = provider or QingLineProvider(source_id="wy", provider_id="qing_wy", name="小云源 · 网易云", fetch=fetch)
    return prov.playlist(
        playlist_ref, max_tracks=max_tracks, batch_size=batch_size, cancel=cancel, timeout=timeout, proxy=proxy
    )


def fetch_qq_playlist(
    playlist_ref: str,
    *,
    fetch=None,
    provider: QingLineProvider | None = None,
    max_tracks: int = PLAYLIST_MAX_TRACKS,
    batch_size: int = PLAYLIST_BATCH_SIZE,
    cancel=None,
    timeout: float = 25,
    proxy=None,
) -> QingPlaylistResult:
    """Hydrate a full QQ Music playlist (>100 / >500 tracks) via paginated & batched hydration."""
    prov = provider or QingLineProvider(source_id="tx", provider_id="qing_tx", name="小Q源 · QQ音乐", fetch=fetch)
    return prov.playlist(
        playlist_ref, max_tracks=max_tracks, batch_size=batch_size, cancel=cancel, timeout=timeout, proxy=proxy
    )


def fetch_qing_playlist(
    playlist_ref: str,
    *,
    fetch=None,
    max_tracks: int = PLAYLIST_MAX_TRACKS,
    batch_size: int = PLAYLIST_BATCH_SIZE,
    cancel=None,
    timeout: float = 25,
    proxy=None,
) -> QingPlaylistResult:
    """Auto-detect NetEase vs QQ Music playlist reference and hydrate all batches."""
    source, pid = _parse_playlist_ref(playlist_ref)
    if source == "wy":
        return fetch_netease_playlist(
            pid, fetch=fetch, max_tracks=max_tracks, batch_size=batch_size, cancel=cancel, timeout=timeout, proxy=proxy
        )
    return fetch_qq_playlist(
        pid, fetch=fetch, max_tracks=max_tracks, batch_size=batch_size, cancel=cancel, timeout=timeout, proxy=proxy
    )


def fetch_kugou_album_tracks(
    album_id: str,
    *,
    fetch=None,
    provider: QingLineProvider | None = None,
    limit: int = MAX_LIMIT,
    cancel=None,
    timeout: float = 25,
    proxy=None,
) -> tuple[CatalogItem, ...]:
    """Fetch cleanly ordered Kugou official album tracks with ``track_number`` metadata preserved."""
    prov = provider or QingLineProvider(source_id="kg", provider_id="qing_kg", name="小狗源 · 酷狗", fetch=fetch)
    return prov.album_tracks(album_id, limit=limit, cancel=cancel, timeout=timeout, proxy=proxy)


def fetch_kuwo_album_tracks(
    album_id: str,
    *,
    fetch=None,
    provider: QingLineProvider | None = None,
    limit: int = MAX_LIMIT,
    cancel=None,
    timeout: float = 25,
    proxy=None,
) -> tuple[CatalogItem, ...]:
    """Fetch cleanly ordered Kuwo official album tracks with ``track_number`` metadata preserved."""
    prov = provider or QingLineProvider(source_id="kw", provider_id="qing_kw", name="小窝源 · 酷我", fetch=fetch)
    return prov.album_tracks(album_id, limit=limit, cancel=cancel, timeout=timeout, proxy=proxy)


def fetch_migu_album_tracks(
    album_id: str,
    *,
    fetch=None,
    provider: QingMiguProvider | None = None,
    limit: int = MAX_LIMIT,
    cancel=None,
    timeout: float = 25,
    proxy=None,
) -> tuple[CatalogItem, ...]:
    """Fetch cleanly ordered Migu official album tracks with ``track_number`` metadata preserved."""
    prov = provider or QingMiguProvider(fetch=fetch)
    return prov.album_tracks(album_id, limit=limit, cancel=cancel, timeout=timeout, proxy=proxy)


__all__ = [
    "HAITANGW_COOLDOWN_S",
    "HAITANGW_HOST",
    "KUWO_SYCDN_SAN_HOST",
    "KUWO_SYCDN_SAN_SUFFIX",
    "LINE_IDS",
    "PLAYLIST_BATCH_SIZE",
    "PLAYLIST_MAX_TRACKS",
    "QING_FAST_TIMEOUT_S",
    "QING_HTTP_POOL_CONNECTIONS",
    "QING_HTTP_POOL_MAXSIZE",
    "QING_TIMEOUT_THRESHOLD",
    "QingLineProvider",
    "QingMiguProvider",
    "QingPlaylistResult",
    "build_qing_http_session",
    "close_qing_http_sessions",
    "extract_track_number",
    "fetch_kugou_album_tracks",
    "fetch_kuwo_album_tracks",
    "fetch_migu_album_tracks",
    "fetch_netease_playlist",
    "fetch_qing_playlist",
    "fetch_qq_playlist",
    "get_qing_http_session",
    "is_kuwo_sycdn_san_error",
    "is_kuwo_sycdn_san_host",
    "is_qing_node_tripped",
    "is_tls_san_mismatch_error",
    "kuwo_sycdn_http_fallback_url",
    "line_metadata",
    "migu_quality_hint",
    "normalize_kuwo_sycdn_url",
    "normalize_migu_song",
    "record_qing_node_success",
    "record_qing_node_timeout",
    "reset_qing_circuit_breakers",
    "should_trip_gateway_error",
    "trip_qing_node",
]


