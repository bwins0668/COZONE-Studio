"""Music-section video audio from Bilibili's ordinary anonymous visitor APIs.

Only the fixed first-party session client handles temporary visitor cookies.
They never enter DTOs or the anonymous payload transport. Audio is offered only
after an advertised CDN address has passed a bounded anonymous media probe.
This source exposes original video audio tracks, not a lossless music catalogue.
"""
from __future__ import annotations

import atexit
import base64
from collections import OrderedDict
from dataclasses import dataclass, replace
import hashlib
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import re
import secrets
import socketserver
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import requests

from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .audio_quality import AudioQuality
from .live_catalog import PublicHTTPURLError, validate_public_http_url
from .media_transport import MediaCancelled, probe_media

MAX_BODY = 2 * 1024 * 1024
MAX_PARTS = 8
MAX_VARIANTS = 6
MAX_CDNS = 3
BILI_FNVAL_DASH = 16
BILI_FNVAL_HIRES_DASH = 4048
BILI_AUDIO_ID_HIRES_FLAC = 30251
BILI_AUDIO_ID_DOLBY = 30250
BILI_AUDIO_ID_320K = 30280
BILI_AUDIO_ID_132K = 30232
BILI_AUDIO_ID_64K = 30216
BILI_AUDIO_PRIORITY_IDS: tuple[int, ...] = (
    BILI_AUDIO_ID_HIRES_FLAC,
    BILI_AUDIO_ID_DOLBY,
    BILI_AUDIO_ID_320K,
    BILI_AUDIO_ID_132K,
    BILI_AUDIO_ID_64K,
)
BILI_AUDIO_QUALITY_HINTS = {
    BILI_AUDIO_ID_HIRES_FLAC: "Hi-Res FLAC",
    BILI_AUDIO_ID_DOLBY: "Dolby",
    BILI_AUDIO_ID_320K: "320k",
    BILI_AUDIO_ID_132K: "132k",
    BILI_AUDIO_ID_64K: "64k",
}
_AUDIO_STREAM_SPECS = {
    BILI_AUDIO_ID_HIRES_FLAC: ("hires_flac", "Hi-Res FLAC", "Hi-Res 无损 FLAC", True, "flac", "flac", "audio/flac", 400),
    BILI_AUDIO_ID_DOLBY: ("dolby", "Dolby", "杜比全景声 Dolby（有损）", False, "eac3", "m4a", "audio/mp4", 300),
    BILI_AUDIO_ID_320K: ("aac_320k", "320k", "AAC 320k 原始音轨（有损）", False, "aac", "m4a", "audio/mp4", 200),
    BILI_AUDIO_ID_132K: ("aac_132k", "132k", "AAC 原始音轨（有损）", False, "aac", "m4a", "audio/mp4", 100),
    BILI_AUDIO_ID_64K: ("aac_64k", "64k", "AAC 原始音轨（有损）", False, "aac", "m4a", "audio/mp4", 50),
}
_BVID = re.compile(r"BV1[0-9A-Za-z]{9}\Z", re.ASCII)
_AAC_CODEC_RE = re.compile(r"(?:mp4a\.40\.(?:2|5|29)|aac)", re.IGNORECASE)
_DOLBY_CODEC_RE = re.compile(r"(?:ec-?3|eac-?3|ac-?3|ac-?4|mp4a\.40\.(?:2|5|29))", re.IGNORECASE)
_PATHS = {"search": "/x/web-interface/search/type", "view": "/x/web-interface/view",
          "playurl": "/x/player/playurl"}
_BILI_PROXY_DEFAULT_REFERER = "https://www.bilibili.com/"
_BILI_PROXY_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
_BILI_PROXY_STREAM_PATH_RE = re.compile(r"^/stream/([A-Za-z0-9_-]{8,128})$")
_BILI_PROXY_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
_BILI_PROXY_CHUNK_BYTES = 65536
_BILI_PROXY_MAX_STREAMS = 128
_BILI_SENSITIVE_REDIRECT_HEADERS = frozenset({"cookie", "authorization"})
_BILI_CDN_HOST_SUFFIXES = (
    ".bilivideo.com",
    ".bilivideo.cn",
    ".hdslb.com",
    ".biliapi.net",
    ".bilibili.com",
    ".mcdn.bilivideo.cn",
)
_BILI_YTDLP_ID_RE = re.compile(r"^(\d+)")


class BilibiliMusicError(ValueError):
    """A bounded, user-readable source failure without visitor secrets."""


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _plain(value, maximum=2048):
    if not isinstance(value, str):
        return ""
    parser = _Text()
    parser.feed(value[:16384])
    value = re.sub(r"\s+", " ", "".join(parser.parts)).strip()
    value = "".join(c for c in value if ord(c) >= 32 and ord(c) != 127)
    return value.encode("utf-8", errors="replace")[:maximum].decode("utf-8", errors="ignore")


def _integer(value, minimum=0, maximum=(1 << 53) - 1):
    if type(value) is int and minimum <= value <= maximum:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
        parsed = int(value)
        if minimum <= parsed <= maximum:
            return parsed
    return None


def _duration(value):
    if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 7 * 86400:
        return float(value)
    if isinstance(value, str) and re.fullmatch(r"\d{1,5}:\d{1,2}(?::\d{1,2})?", value):
        parts = [int(piece) for piece in value.split(":")]
        total = 0
        for piece in parts:
            total = total * 60 + piece
        return float(total) if total <= 7 * 86400 else None
    return None


def _positive_flag(value):
    return (value is True or type(value) in (int, float) and value != 0
            or isinstance(value, str) and value.casefold() not in ("", "0", "false")
            or isinstance(value, (dict, list)) and bool(value))


def _remaining(deadline, cancel):
    if cancel is not None and cancel():
        raise MediaCancelled("音乐操作已取消")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BilibiliMusicError("哔哩哔哩来源请求超时，请重试")
    return remaining


def _deadline(timeout):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 120:
        raise BilibiliMusicError("音乐请求时间范围无效")
    return time.monotonic() + timeout


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate metadata key")
        result[key] = value
    return result


def _constant(_value):
    raise ValueError("nonfinite metadata")


def _tree(value):
    pending = [(value, 0)]
    count = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if count > 50000 or depth > 20:
            raise BilibiliMusicError("哔哩哔哩来源元数据过于复杂")
        if isinstance(item, (dict, list)):
            if len(item) > 10000:
                raise BilibiliMusicError("哔哩哔哩来源元数据条目过多")
            pending.extend((child, depth + 1) for child in (item.values() if isinstance(item, dict) else item))


def _cursor(query, limit, page):
    fingerprint = hashlib.sha256((query + "\0" + str(limit)).encode()).hexdigest()
    return base64.urlsafe_b64encode(json.dumps({"q": fingerprint, "p": page}, separators=(",", ":")).encode()).decode().rstrip("=")


def _page(value, query, limit):
    if value == "":
        return 1
    if not isinstance(value, str) or len(value) > 512:
        raise BilibiliMusicError("音乐分页信息无效")
    try:
        data = json.loads(base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True))
        expected = hashlib.sha256((query + "\0" + str(limit)).encode()).hexdigest()
        if not isinstance(data, dict) or set(data) != {"q", "p"} or data["q"] != expected:
            raise ValueError
        page = _integer(data["p"], 1, 1000)
        if page is None:
            raise ValueError
        return page
    except (ValueError, TypeError, RecursionError):
        raise BilibiliMusicError("音乐分页不属于本次查询，请重新搜索") from None


def _media_url(value):
    if not isinstance(value, str) or not value or len(value) > 8192 or "\\" in value or any(ord(c) < 33 or ord(c) == 127 for c in value):
        return ""
    try:
        parts = urlsplit(value)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
        ):
            return ""
        port = parts.port
        if port == 0:
            return ""
        host = parts.hostname.rstrip(".").lower()
        if not host or host.endswith(".home.arpa"):
            return ""
        validate_public_http_url(value, resolve_dns=False)
    except (PublicHTTPURLError, ValueError, UnicodeError):
        return ""
    return value


def is_safe_public_media_url(value: object) -> bool:
    """Return True iff ``value`` is a safe public HTTPS media URL (SSRF-validated)."""
    return bool(_media_url(value))


def _row_safe_urls(row: dict) -> list[str]:
    candidates = [row.get("baseUrl") or row.get("base_url") or row.get("url")]
    backups = row.get("backupUrl") or row.get("backup_url")
    if isinstance(backups, list):
        candidates.extend(backups[:MAX_CDNS * 2])
    safe: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        url = _media_url(raw)
        if not url or url in seen:
            continue
        seen.add(url)
        safe.append(url)
        if len(safe) >= MAX_CDNS:
            break
    return safe


def _collect_dash_audio_rows(dash: object) -> list[tuple[dict, int | None]]:
    """Safely gather candidate DASH audio rows from ``dash.flac``, ``dash.dolby``, and ``dash.audio``."""
    if not isinstance(dash, dict):
        return []
    rows: list[tuple[dict, int | None]] = []

    flac_section = dash.get("flac")
    if isinstance(flac_section, dict):
        flac_audio = flac_section.get("audio")
        if isinstance(flac_audio, dict):
            rows.append((flac_audio, BILI_AUDIO_ID_HIRES_FLAC))
        elif isinstance(flac_audio, list):
            for entry in flac_audio[:8]:
                if isinstance(entry, dict):
                    rows.append((entry, BILI_AUDIO_ID_HIRES_FLAC))

    dolby_section = dash.get("dolby")
    if isinstance(dolby_section, dict):
        dolby_audio = dolby_section.get("audio")
        if isinstance(dolby_audio, dict):
            rows.append((dolby_audio, BILI_AUDIO_ID_DOLBY))
        elif isinstance(dolby_audio, list):
            for entry in dolby_audio[:8]:
                if isinstance(entry, dict):
                    rows.append((entry, BILI_AUDIO_ID_DOLBY))

    std_audio = dash.get("audio")
    if isinstance(std_audio, list):
        for entry in std_audio[:128]:
            if isinstance(entry, dict):
                rows.append((entry, None))
    return rows


def _classify_dash_audio_row(row: dict, default_id: int | None = None) -> dict | None:
    if not isinstance(row, dict):
        return None
    if any(_positive_flag(row.get(key)) for key in ("drm", "drmType", "drm_tech_type")):
        return None
    raw_id = row.get("id")
    if raw_id is not None:
        audio_id = _integer(raw_id, 1)
        if audio_id is None:
            return None
    elif default_id is not None:
        audio_id = default_id
    else:
        return None

    raw_codec = row.get("codecs")
    if raw_codec is None:
        raw_codec = ""
    if not isinstance(raw_codec, str):
        return None
    codec_stripped = raw_codec.strip()
    codec_lower = codec_stripped.lower()

    if audio_id == BILI_AUDIO_ID_HIRES_FLAC:
        if codec_lower not in ("flac", ""):
            return None
        tier, quality_hint, label, lossless, codec_name, fmt, mime, priority = _AUDIO_STREAM_SPECS[BILI_AUDIO_ID_HIRES_FLAC]
    elif audio_id == BILI_AUDIO_ID_DOLBY:
        if codec_lower and not _DOLBY_CODEC_RE.fullmatch(codec_lower):
            return None
        tier, quality_hint, label, lossless, _def_codec, fmt, mime, priority = _AUDIO_STREAM_SPECS[BILI_AUDIO_ID_DOLBY]
        if codec_lower in ("ac-3", "ac3"):
            codec_name = "ac3"
        elif codec_lower.startswith("mp4a"):
            codec_name = "aac"
        else:
            codec_name = "eac3"
    else:
        spec = _AUDIO_STREAM_SPECS.get(audio_id)
        mime_hint = str(row.get("mimeType") or row.get("mime_type") or "").strip().lower()
        allow_empty_aac = (
            spec is not None
            and codec_stripped == ""
            and (not mime_hint or mime_hint.startswith("audio/"))
        )
        if not allow_empty_aac and not _AAC_CODEC_RE.fullmatch(codec_stripped):
            return None
        if spec is not None:
            tier, quality_hint, label, lossless, codec_name, fmt, mime, priority = spec
        else:
            tier, quality_hint, label, lossless, codec_name, fmt, mime, priority = (
                "aac", "AAC", "AAC 原始音轨（有损）", False, "aac", "m4a", "audio/mp4", 10
            )

    bandwidth = _integer(row.get("bandwidth"), 1, 20000000)
    return {
        "id": audio_id,
        "tier": tier,
        "quality_hint": quality_hint,
        "label": label,
        "codec": codec_name,
        "raw_codecs": codec_stripped,
        "format": fmt,
        "mime": mime,
        "lossless": lossless,
        "bandwidth": bandwidth,
        "priority": priority,
        "row": row,
    }


def extract_dash_audio_streams(playurl_data: object) -> list[dict]:
    """Extract & rank public SSRF-validated Bilibili DASH audio streams without crashing on malformed JSON.

    Supports Hi-Res Lossless FLAC (``id == 30251``), Dolby (``id == 30250``),
    320k AAC (``id == 30280``), and standard AAC tracks from ``dash.flac``,
    ``dash.dolby``, and ``dash.audio``.
    """
    if not isinstance(playurl_data, dict):
        return []
    if isinstance(playurl_data.get("data"), dict):
        root = playurl_data["data"]
    elif isinstance(playurl_data.get("result"), dict):
        root = playurl_data["result"]
    else:
        root = playurl_data
    dash = root.get("dash") if isinstance(root, dict) and isinstance(root.get("dash"), dict) else (
        root if isinstance(root, dict) and any(k in root for k in ("audio", "flac", "dolby")) else None
    )
    if not isinstance(dash, dict):
        return []
    if isinstance(dash.get("audio"), list) and len(dash["audio"]) > 128:
        return []

    classified: list[dict] = []
    for row, default_id in _collect_dash_audio_rows(dash):
        info = _classify_dash_audio_row(row, default_id=default_id)
        if info is None:
            continue
        urls = _row_safe_urls(row)
        if not urls:
            continue
        classified.append({
            "id": info["id"],
            "tier": info["tier"],
            "quality_hint": info["quality_hint"],
            "label": info["label"],
            "codec": info["codec"],
            "raw_codecs": info["raw_codecs"],
            "format": info["format"],
            "mime": info["mime"],
            "lossless": info["lossless"],
            "bandwidth": info["bandwidth"],
            "priority": info["priority"],
            "base_url": urls[0],
            "backup_urls": tuple(urls[1:]),
            "urls": tuple(urls),
        })

    classified.sort(key=lambda item: (item["priority"], item["bandwidth"] or 0), reverse=True)
    deduped: list[dict] = []
    by_id: dict[int, dict] = {}
    for item in classified:
        existing = by_id.get(item["id"])
        if existing is not None:
            merged = list(existing["urls"])
            for cand_u in item["urls"]:
                if cand_u not in merged and len(merged) < MAX_CDNS:
                    merged.append(cand_u)
            existing["urls"] = tuple(merged)
            existing["backup_urls"] = tuple(merged[1:])
            continue
        if len(deduped) >= MAX_VARIANTS:
            continue
        item_out = {k: v for k, v in item.items() if k != "priority"}
        by_id[item["id"]] = item_out
        deduped.append(item_out)
    return deduped


def select_best_dash_audio_stream(playurl_data: object) -> dict | None:
    """Return the highest-priority safe Bilibili DASH audio stream (30251 > 30250 > 30280 > 30232 > 30216)."""
    streams = extract_dash_audio_streams(playurl_data)
    return streams[0] if streams else None


def extract_bili_ytdlp_audio_stream(entry: object) -> dict[str, Any] | None:
    """Select the highest-priority Bilibili DASH audio format from a yt_dlp info dict.

    Prioritizes ``30251`` (Hi-Res FLAC) > ``30250`` (Dolby) > ``30280`` (192k-320k M4A)
    > ``30232`` (132k M4A) > ``30216`` (64k M4A), then falls back to highest-bitrate
    audio-only format if format IDs are non-standard.
    """
    if not isinstance(entry, dict):
        return None
    raw_formats = entry.get("formats")
    candidates: list[dict[str, Any]] = []
    if isinstance(raw_formats, list):
        candidates.extend(f for f in raw_formats if isinstance(f, dict))
    if not candidates and entry.get("url"):
        candidates.append(entry)

    ranked: list[tuple[int, float, dict[str, Any]]] = []
    for fmt in candidates:
        url = _media_url(fmt.get("url"))
        if not url:
            continue
        vcodec = str(fmt.get("vcodec") or "").strip().lower()
        acodec = str(fmt.get("acodec") or "").strip().lower()
        if acodec == "none":
            continue
        is_audio_only = vcodec in ("", "none")

        raw_fid = str(fmt.get("format_id") or "").strip()
        m_id = _BILI_YTDLP_ID_RE.match(raw_fid)
        audio_id = int(m_id.group(1)) if m_id else 0

        spec = _AUDIO_STREAM_SPECS.get(audio_id)
        if spec is not None:
            tier, quality_hint, label, lossless, codec_name, ext_name, mime, base_priority = spec
            if audio_id == BILI_AUDIO_ID_DOLBY and acodec in ("ac-3", "ac3"):
                codec_name = "ac3"
        elif is_audio_only:
            if "flac" in acodec or str(fmt.get("ext") or "").lower() == "flac":
                tier, quality_hint, label, lossless, codec_name, ext_name, mime, base_priority = (
                    "hires_flac", "Hi-Res FLAC", "Hi-Res 无损 FLAC", True, "flac", "flac", "audio/flac", 380
                )
            elif "ec-3" in acodec or "eac3" in acodec or "ac-3" in acodec:
                tier, quality_hint, label, lossless, codec_name, ext_name, mime, base_priority = (
                    "dolby", "Dolby", "杜比全景声 Dolby（有损）", False, "eac3", "m4a", "audio/mp4", 280
                )
            else:
                tier, quality_hint, label, lossless, codec_name, ext_name, mime, base_priority = (
                    "aac", "M4A", "AAC 原始音轨（有损）", False, "aac", "m4a", "audio/mp4", 40
                )
        else:
            # Skip muxed video streams when audio-only DASH rows exist; keep low fallback priority
            tier, quality_hint, label, lossless, codec_name, ext_name, mime, base_priority = (
                "muxed", "M4A", "视频音轨（有损）", False, "aac", "m4a", "audio/mp4", 5
            )

        try:
            abr = float(fmt.get("abr") or fmt.get("tbr") or 0.0)
            if not math.isfinite(abr) or abr < 0:
                abr = 0.0
        except (TypeError, ValueError):
            abr = 0.0

        priority_score = base_priority + (20 if is_audio_only else 0)
        hdrs = fmt.get("http_headers") if isinstance(fmt.get("http_headers"), dict) else entry.get("http_headers")
        ranked.append((
            priority_score,
            abr,
            {
                "id": audio_id,
                "tier": tier,
                "quality_hint": quality_hint,
                "label": label,
                "codec": codec_name,
                "format": ext_name,
                "mime": mime,
                "lossless": lossless,
                "abr": abr,
                "base_url": url,
                "headers": dict(hdrs) if isinstance(hdrs, dict) else {},
            },
        ))

    if not ranked:
        return None
    ranked.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return ranked[0][2]


def detect_bilibili_audio_quality_hint(playurl_data: object) -> str:
    """Return the highest detected safe Bilibili DASH audio quality hint (e.g. ``Hi-Res FLAC``, ``Dolby``, ``320k``)."""
    streams = extract_dash_audio_streams(playurl_data)
    return streams[0]["quality_hint"] if streams else ""


def is_bili_cdn_url(url: object) -> bool:
    """Return True if *url* points to a Bilibili CDN / UPOS media host requiring Referer."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        return False
    if any(host == s.lstrip(".") or host.endswith(s) for s in _BILI_CDN_HOST_SUFFIXES):
        return True
    # Akamai / overseas UPOS mirrors used by Bilibili DASH (e.g. upos-hz-mirrorakam.akamaized.net/upgcxcode/...)
    if host.startswith("upos-") and (
        host.endswith(".akamaized.net") or "/upgcxcode/" in (parts.path or "")
    ):
        return True
    return False


def _sanitize_header_value(value: object) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 2048 or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        return ""
    return cleaned


def _build_bili_proxy_headers(headers: dict[str, str] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    has_referer = False
    has_ua = False
    if isinstance(headers, dict):
        for raw_k, raw_v in headers.items():
            if not isinstance(raw_k, str):
                continue
            key = raw_k.strip()
            if not key or len(key) > 64 or not _BILI_PROXY_HEADER_NAME_RE.fullmatch(key):
                continue
            low = key.lower()
            if low in ("host", "connection", "content-length", "transfer-encoding", "accept-encoding"):
                continue
            val = _sanitize_header_value(raw_v)
            if not val:
                continue
            if low == "referer":
                has_referer = True
            elif low == "user-agent":
                has_ua = True
            result[key] = val
    if not has_referer:
        result["Referer"] = _BILI_PROXY_DEFAULT_REFERER
    if not has_ua:
        result["User-Agent"] = _BILI_PROXY_DEFAULT_UA
    return result


def _validate_bili_proxy_arg(proxy: str | None) -> str | None:
    if proxy is None:
        return None
    if not isinstance(proxy, str):
        raise BilibiliMusicError("代理地址格式无效")
    cleaned = proxy.strip()
    if not cleaned:
        return None
    if len(cleaned) > 1024 or any(ord(c) <= 32 or ord(c) == 127 for c in cleaned):
        raise BilibiliMusicError("代理地址格式无效")
    try:
        parts = urlsplit(cleaned)
        port = parts.port
    except ValueError:
        raise BilibiliMusicError("代理地址格式无效") from None
    if parts.scheme not in ("http", "https", "socks5", "socks5h") or not parts.hostname or port == 0:
        raise BilibiliMusicError("代理地址协议不受支持")
    return cleaned


def _validate_bili_upstream_url(upstream_url: str, *, public_only: bool) -> str:
    if not isinstance(upstream_url, str):
        raise BilibiliMusicError("上游音频地址无效")
    cleaned = upstream_url.strip()
    if not cleaned or len(cleaned) > 8192 or "\\" in cleaned or any(ord(c) <= 32 or ord(c) == 127 for c in cleaned):
        raise BilibiliMusicError("上游音频地址无效")
    if public_only:
        try:
            validate_public_http_url(cleaned, resolve_dns=False)
        except PublicHTTPURLError as exc:
            raise BilibiliMusicError(f"上游音频地址未通过公网安全校验：{exc}") from None
        return cleaned
    try:
        parts = urlsplit(cleaned)
        port = parts.port
    except ValueError:
        raise BilibiliMusicError("上游音频地址无效") from None
    if parts.scheme not in ("http", "https") or not parts.hostname or port == 0:
        raise BilibiliMusicError("上游音频地址无效")
    return cleaned


def _host_of(url: str) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


class _BiliProxyUpstreamSession(requests.Session):
    """Requests session enforcing SSRF checks on initial request and every redirect hop."""

    def __init__(self, *, public_only: bool, proxy: str | None) -> None:
        super().__init__()
        self.trust_env = False
        self._public_only = bool(public_only)
        if proxy:
            self.proxies = {"http": proxy, "https": proxy}
        elif self._public_only:
            from .cinema_proxy import _PublicHTTPAdapter

            adapter = _PublicHTTPAdapter()
            self.mount("https://", adapter)
            self.mount("http://", adapter)

    def request(self, method, url, **kwargs):
        if self._public_only:
            validate_public_http_url(url, resolve_dns=True)
        return super().request(method, url, **kwargs)

    def rebuild_auth(self, prepared_request, response):
        if self._public_only:
            validate_public_http_url(prepared_request.url, resolve_dns=True)
        orig_host = _host_of(getattr(getattr(response, "request", None), "url", ""))
        new_host = _host_of(prepared_request.url)
        if orig_host and new_host and orig_host != new_host:
            for hdr in list(prepared_request.headers.keys()):
                if hdr.lower() in _BILI_SENSITIVE_REDIRECT_HEADERS:
                    prepared_request.headers.pop(hdr, None)
        return super().rebuild_auth(prepared_request, response)


@dataclass(frozen=True)
class _BiliProxyStreamEntry:
    token: str
    upstream_url: str
    headers: dict[str, str]
    proxy: str | None
    public_only: bool


class _BiliRangeProxyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    block_on_close = False

    def __init__(self, server_address, handler_cls, controller: "_BiliHeaderProxyController") -> None:
        self.controller = controller
        super().__init__(server_address, handler_cls)

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = int(self.server_address[1])

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError)):
            return
        super().handle_error(request, client_address)


class _BiliRangeProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib signature
        return None

    def do_HEAD(self) -> None:  # noqa: N802 - stdlib signature
        self._handle_stream(head_only=True)

    def do_GET(self) -> None:  # noqa: N802 - stdlib signature
        self._handle_stream(head_only=False)

    def _send_simple(self, status: int, body: bytes = b"") -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            pass

    def _handle_stream(self, *, head_only: bool) -> None:
        controller: _BiliHeaderProxyController = self.server.controller  # type: ignore[attr-defined]
        if controller.closed:
            self._send_simple(503, b"Proxy shutting down")
            return
        try:
            path = urlsplit(self.path).path
        except ValueError:
            self._send_simple(400, b"Bad request")
            return
        match = _BILI_PROXY_STREAM_PATH_RE.fullmatch(path)
        if match is None:
            self._send_simple(404, b"Not found")
            return
        entry = controller.lookup(match.group(1))
        if entry is None:
            self._send_simple(404, b"Unknown stream token")
            return

        req_headers = dict(entry.headers)
        req_headers["Accept-Encoding"] = "identity"
        client_range = _sanitize_header_value(self.headers.get("Range"))
        if client_range:
            req_headers["Range"] = client_range
        client_if_range = _sanitize_header_value(self.headers.get("If-Range"))
        if client_if_range:
            req_headers["If-Range"] = client_if_range

        session = controller.get_session(public_only=entry.public_only, proxy=entry.proxy)
        if session is None:
            self._send_simple(503, b"Proxy shutting down")
            return
        resp: requests.Response | None = None
        head_range_fallback = False
        headers_sent = False
        try:
            method = "HEAD" if head_only else "GET"
            resp = session.request(
                method,
                entry.upstream_url,
                headers=req_headers,
                stream=True,
                allow_redirects=True,
                timeout=(5.0, 20.0),
            )
            if head_only and resp.status_code in (403, 405, 501):
                resp.close()
                probe_headers = dict(req_headers)
                if not client_range:
                    probe_headers["Range"] = "bytes=0-0"
                    head_range_fallback = True
                resp = session.request(
                    "GET",
                    entry.upstream_url,
                    headers=probe_headers,
                    stream=True,
                    allow_redirects=True,
                    timeout=(5.0, 20.0),
                )
            if not controller.track_response(resp):
                self._send_simple(503, b"Proxy shutting down")
                return

            status = int(resp.status_code)
            derived_total = ""
            if head_range_fallback and status == 206:
                cr = _sanitize_header_value(resp.headers.get("Content-Range"))
                if "/" in cr:
                    tail = cr.rsplit("/", 1)[-1].strip()
                    if tail.isdigit():
                        derived_total = tail
                        status = 200
            self.send_response(status)
            content_type = _sanitize_header_value(resp.headers.get("Content-Type")) or "audio/mp4"
            self.send_header("Content-Type", content_type)
            if derived_total:
                self.send_header("Content-Length", derived_total)
                for hdr_name in ("ETag", "Last-Modified"):
                    hdr_val = _sanitize_header_value(resp.headers.get(hdr_name))
                    if hdr_val:
                        self.send_header(hdr_name, hdr_val)
            else:
                for hdr_name in ("Content-Length", "Content-Range", "ETag", "Last-Modified"):
                    hdr_val = _sanitize_header_value(resp.headers.get(hdr_name))
                    if hdr_val:
                        self.send_header(hdr_name, hdr_val)
            accept_ranges = _sanitize_header_value(resp.headers.get("Accept-Ranges"))
            if accept_ranges:
                self.send_header("Accept-Ranges", accept_ranges)
            elif status in (200, 206):
                self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            headers_sent = True

            if head_only:
                return

            for chunk in resp.iter_content(chunk_size=_BILI_PROXY_CHUNK_BYTES):
                if controller.closed:
                    break
                if chunk:
                    self.wfile.write(chunk)
        except PublicHTTPURLError:
            if headers_sent:
                self.close_connection = True
            else:
                self._send_simple(403, b"Upstream blocked by SSRF policy")
        except requests.Timeout:
            if headers_sent:
                self.close_connection = True
            else:
                self._send_simple(504, b"Upstream timeout")
        except requests.RequestException:
            if headers_sent:
                self.close_connection = True
            else:
                self._send_simple(502, b"Upstream request failed")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
        finally:
            if resp is not None:
                controller.untrack_response(resp)
                try:
                    resp.close()
                except Exception:
                    pass


class _BiliHeaderProxyController:
    """Thread-safe loopback-only (127.0.0.1:0) HTTP Range header-injecting audio proxy."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._closed = False
        self._streams: OrderedDict[str, _BiliProxyStreamEntry] = OrderedDict()
        self._key_to_token: dict[tuple, str] = {}
        self._active_responses: set[requests.Response] = set()
        self._sessions: OrderedDict[tuple[bool, str | None], _BiliProxyUpstreamSession] = OrderedDict()
        self._httpd = _BiliRangeProxyHTTPServer(("127.0.0.1", 0), _BiliRangeProxyHandler, self)
        self.port: int = int(self._httpd.server_address[1])
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="cozone-bili-header-proxy",
            daemon=True,
        )
        self._thread.start()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def is_alive(self) -> bool:
        with self._lock:
            return (not self._closed) and self._thread.is_alive()

    def is_own_stream_url(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        if parts.scheme != "http" or parts.hostname != "127.0.0.1" or parts.port != self.port:
            return False
        match = _BILI_PROXY_STREAM_PATH_RE.fullmatch(parts.path)
        if match is None:
            return False
        with self._lock:
            return (not self._closed) and (match.group(1) in self._streams)

    def register(
        self,
        upstream_url: str,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        public_only: bool = True,
    ) -> str:
        raw_clean = str(upstream_url or "").strip()
        if self.is_own_stream_url(raw_clean):
            return raw_clean
        validated_url = _validate_bili_upstream_url(raw_clean, public_only=public_only)
        validated_proxy = _validate_bili_proxy_arg(proxy)
        effective_headers = _build_bili_proxy_headers(headers)
        dedup_key = (
            validated_url,
            tuple(sorted(effective_headers.items())),
            validated_proxy or "",
            bool(public_only),
        )
        with self._lock:
            if self._closed:
                raise BilibiliMusicError("本地音频代理已关闭")
            existing_tok = self._key_to_token.get(dedup_key)
            if existing_tok and existing_tok in self._streams:
                self._streams.move_to_end(existing_tok)
                return f"http://127.0.0.1:{self.port}/stream/{existing_tok}"
            tok = secrets.token_urlsafe(18)
            while tok in self._streams:
                tok = secrets.token_urlsafe(18)
            entry = _BiliProxyStreamEntry(
                token=tok,
                upstream_url=validated_url,
                headers=effective_headers,
                proxy=validated_proxy,
                public_only=bool(public_only),
            )
            self._streams[tok] = entry
            self._key_to_token[dedup_key] = tok
            while len(self._streams) > _BILI_PROXY_MAX_STREAMS:
                evicted_tok, _evicted_entry = self._streams.popitem(last=False)
                for k, v in list(self._key_to_token.items()):
                    if v == evicted_tok:
                        self._key_to_token.pop(k, None)
            return f"http://127.0.0.1:{self.port}/stream/{tok}"

    def lookup(self, token: str) -> _BiliProxyStreamEntry | None:
        with self._lock:
            if self._closed:
                return None
            entry = self._streams.get(token)
            if entry is not None:
                self._streams.move_to_end(token)
            return entry

    def get_session(self, *, public_only: bool, proxy: str | None) -> _BiliProxyUpstreamSession | None:
        key = (bool(public_only), proxy or None)
        evicted: list[_BiliProxyUpstreamSession] = []
        with self._lock:
            if self._closed:
                return None
            sess = self._sessions.get(key)
            if sess is not None:
                self._sessions.move_to_end(key)
                return sess
            sess = _BiliProxyUpstreamSession(public_only=bool(public_only), proxy=proxy or None)
            self._sessions[key] = sess
            while len(self._sessions) > 4:
                _old_k, old_sess = self._sessions.popitem(last=False)
                evicted.append(old_sess)
        for old_sess in evicted:
            try:
                old_sess.close()
            except Exception:
                pass
        return sess

    def track_response(self, resp: requests.Response) -> bool:
        with self._lock:
            if self._closed:
                try:
                    resp.close()
                except Exception:
                    pass
                return False
            self._active_responses.add(resp)
            return True

    def untrack_response(self, resp: requests.Response) -> None:
        with self._lock:
            self._active_responses.discard(resp)

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            active = list(self._active_responses)
            self._active_responses.clear()
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._streams.clear()
            self._key_to_token.clear()
        for resp in active:
            try:
                resp.close()
            except Exception:
                pass
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        self._thread.join(timeout=2.0)


_BILI_PROXY_LOCK = threading.RLock()
_BILI_PROXY_CONTROLLER: _BiliHeaderProxyController | None = None


def ensure_bili_header_proxy_url(
    upstream_url: str,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    *,
    public_only: bool = True,
) -> str:
    """Wrap *upstream_url* behind a loopback-only HTTP Range proxy injecting Bilibili headers.

    Binds strictly to ``127.0.0.1:0`` (ephemeral port, daemon threads, opaque random
    ``/stream/<tok>`` token path), forwards client ``Range`` headers, injects
    ``Referer: https://www.bilibili.com/`` and desktop ``User-Agent`` by default, and
    streams ``200/206`` chunks cleanly so both ``QMediaPlayer`` and FFmpeg play Bilibili
    DASH audio with zero HTTP 403 errors.
    """
    global _BILI_PROXY_CONTROLLER
    raw_clean = str(upstream_url or "").strip()
    # Validate before starting the loopback server so invalid/SSRF URLs never spin up threads.
    with _BILI_PROXY_LOCK:
        if _BILI_PROXY_CONTROLLER is not None and _BILI_PROXY_CONTROLLER.is_own_stream_url(raw_clean):
            return raw_clean
    _validate_bili_upstream_url(raw_clean, public_only=public_only)
    _validate_bili_proxy_arg(proxy)

    with _BILI_PROXY_LOCK:
        ctrl = _BILI_PROXY_CONTROLLER
        if ctrl is None or not ctrl.is_alive():
            ctrl = _BiliHeaderProxyController()
            _BILI_PROXY_CONTROLLER = ctrl
        return ctrl.register(raw_clean, headers=headers, proxy=proxy, public_only=public_only)


def is_bili_header_proxy_url_active(url: str) -> bool:
    """Return True iff *url* refers to a live stream token on the currently running local proxy."""
    with _BILI_PROXY_LOCK:
        ctrl = _BILI_PROXY_CONTROLLER
        return bool(ctrl is not None and ctrl.is_own_stream_url(str(url or "").strip()))


def shutdown_bili_header_proxy() -> None:
    """Stop the localhost Bilibili Range header proxy and join its listener thread cleanly."""
    global _BILI_PROXY_CONTROLLER
    with _BILI_PROXY_LOCK:
        ctrl = _BILI_PROXY_CONTROLLER
        _BILI_PROXY_CONTROLLER = None
    if ctrl is not None:
        ctrl.shutdown()


atexit.register(shutdown_bili_header_proxy)


class BilibiliMusicProvider:
    info = ProviderInfo("bilibili_music", "哔哩哔哩音乐区音轨", "music",
                        homepage="https://www.bilibili.com/v/music/",
                        description="音乐分区公开视频的原始音轨；无需账号的完整版本优先，音质按实际编码，不把标题中的无损当作验证。")

    def __init__(self, fetch=None, *, probe=None):
        # fetch is the fixed named-endpoint client contract, not a script or an
        # arbitrary-header HTTP client. It is injectable for deterministic tests.
        if fetch is not None and not callable(fetch) or probe is not None and not callable(probe):
            raise BilibiliMusicError("哔哩哔哩来源传输服务无效")
        self._fetch = fetch
        self._probe = probe or probe_media
        self._client = None
        self._client_lock = threading.Lock()

    def _json(self, endpoint, params, *, deadline, cancel, proxy):
        timeout = _remaining(deadline, cancel)
        if self._fetch is None:
            with self._client_lock:
                if self._client is None:
                    from .public_source_session import BiliGuestSession
                    self._client = BiliGuestSession()
                fetch = self._client.fetch
        else:
            fetch = self._fetch
        response = fetch(endpoint, params, cancel=cancel, timeout=timeout, proxy=proxy)
        _remaining(deadline, cancel)
        try:
            parts = urlsplit(response.url)
            if (parts.scheme != "https" or parts.hostname != "api.bilibili.com"
                    or parts.path != _PATHS[endpoint] or parts.port not in (None, 443) or parts.fragment
                    or parts.username is not None or parts.password is not None
                    or response.status != 200 or getattr(response, "body_truncated", False)):
                raise ValueError
            raw = response.body
            if not isinstance(raw, bytes) or len(raw) > MAX_BODY:
                raise ValueError
            value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_pairs, parse_constant=_constant)
            _tree(value)
            if not isinstance(value, dict) or type(value.get("code")) is not int:
                raise ValueError
        except (ValueError, TypeError, AttributeError, UnicodeError, RecursionError):
            raise BilibiliMusicError("哔哩哔哩来源返回的元数据无效") from None
        if value["code"] != 0:
            raise BilibiliMusicError(f"哔哩哔哩来源暂不可用（状态 {value['code']}），请稍后重试或选择其他来源")
        data = value.get("data")
        if not isinstance(data, dict):
            raise BilibiliMusicError("哔哩哔哩来源未返回有效条目")
        return data

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        if (not isinstance(query, str) or not query.strip() or len(query.encode("utf-8")) > 512
                or any(ord(c) < 32 or ord(c) == 127 for c in query)):
            raise BilibiliMusicError("请输入有效的音乐关键词")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise BilibiliMusicError("音乐检索数量无效")
        query = query.strip()
        page = _page(cursor, query, limit)
        page_size = min(limit, 30)
        data = self._json("search", {"search_type": "video", "keyword": query, "page": page,
                                    "page_size": page_size, "tids": 3}, deadline=_deadline(timeout), cancel=cancel, proxy=proxy)
        rows = data.get("result")
        if not isinstance(rows, list) or len(rows) > 1000:
            raise BilibiliMusicError("哔哩哔哩音乐结果结构无效")
        items = []
        seen = set()
        for row in rows[:page_size]:
            if not isinstance(row, dict):
                continue
            bvid = row.get("bvid")
            if not isinstance(bvid, str) or not _BVID.fullmatch(bvid) or bvid in seen:
                continue
            title = _plain(row.get("title"))
            if not title:
                continue
            seen.add(bvid)
            author = _plain(row.get("author"), 512)
            items.append(CatalogItem(self.info.id, bvid, "music", title,
                creators=(author,) if author else (), album="B站音乐区公开视频音轨",
                duration=_duration(row.get("duration")), source_url="https://www.bilibili.com/video/" + bvid,
                description=_plain(row.get("description"), 8192), formats=("读取详情确认音轨",),
                evidence=("bilibili:music-section-search", "source-audio:not-master-or-lossless-proof")))
        pages = _integer(data.get("numPages"), 1, 1000)
        next_cursor = _cursor(query, limit, page + 1) if items and pages is not None and page < pages else ""
        warnings = ("此来源为公开视频音轨，可能包含人声、配乐或多段内容；AAC为有损格式，不因标题写有无损而升格。",)
        if page_size < limit:
            warnings += ("本来源每页最多返回30条，可按实际分页继续检索。",)
        return SearchPage(self.info.id, tuple(items), next_cursor=next_cursor, warnings=warnings,
                          truncated=len(rows) > page_size or page_size < limit)

    def _unavailable(self, item, option_id, title, status, note, *, recording_id=""):
        return DownloadOption(self.info.id, item.item_id, option_id, title=title,
                              availability=status, source_url=item.source_url, note=note,
                              recording_id=recording_id)

    def _reachable_with_container(self, row, *, deadline, cancel, proxy, allow_flac=False):
        urls = _row_safe_urls(row)
        for url in urls:
            try:
                response = self._probe(url, referer="https://www.bilibili.com/", cancel=cancel,
                                       timeout=min(8, _remaining(deadline, cancel)), proxy=proxy)
                _remaining(deadline, cancel)
                prefix = getattr(response, "prefix", None)
                total = getattr(response, "total_bytes", None)
                if getattr(response, "status", None) == 200 and isinstance(prefix, bytes) and total != 0:
                    if allow_flac and len(prefix) >= 4 and prefix[:4] == b"fLaC":
                        return url, total, "flac"
                    if len(prefix) >= 12 and prefix[4:8] == b"ftyp":
                        return url, total, "m4a"
            except MediaCancelled:
                raise
            except Exception as error:
                if getattr(error, "cleanup_uncertain", False):
                    raise
                _remaining(deadline, cancel)
                continue
        return "", None, ""

    def _reachable(self, row, *, deadline, cancel, proxy, allow_flac=False):
        url, total, _container = self._reachable_with_container(
            row, deadline=deadline, cancel=cancel, proxy=proxy, allow_flac=allow_flac
        )
        return url, total

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        if (not isinstance(item, CatalogItem) or item.provider_id != self.info.id or item.kind != "music"
                or item.redacted or not _BVID.fullmatch(item.item_id)
                or item.source_url != "https://www.bilibili.com/video/" + item.item_id):
            raise BilibiliMusicError("哔哩哔哩音乐条目身份无效，请重新搜索")
        deadline = _deadline(timeout)
        view = self._json("view", {"bvid": item.item_id}, deadline=deadline, cancel=cancel, proxy=proxy)
        if view.get("bvid") != item.item_id or type(view.get("state")) is not int or view["state"] != 0:
            raise BilibiliMusicError("哔哩哔哩作品不可用或身份已变化")
        rights = view.get("rights") if isinstance(view.get("rights"), dict) else {}
        if any(_positive_flag(rights.get(key)) for key in ("pay", "arc_pay", "ugc_pay", "ugc_pay_preview")):
            return (self._unavailable(item, "authorization", item.title, "needs_auth", "该作品需要平台授权，匿名来源不提供受限音轨"),)
        if type(rights.get("download")) is not int or rights["download"] != 1:
            return (self._unavailable(item, "download-disabled", item.title, "unavailable", "来源未提供明确的此作品下载许可"),)
        pages = view.get("pages")
        if not isinstance(pages, list) or not pages or len(pages) > 10000:
            raise BilibiliMusicError("哔哩哔哩作品分段信息无效")
        options = []
        for index, page in enumerate(pages[:MAX_PARTS], 1):
            if not isinstance(page, dict) or _integer(page.get("cid"), 1) is None:
                continue
            cid = int(page["cid"])
            recording = f"{item.item_id}:{cid}"
            title = _plain(page.get("part")) or item.title
            try:
                data = self._json("playurl", {"bvid": item.item_id, "cid": cid, "fnval": 16, "fourk": 0},
                                  deadline=deadline, cancel=cancel, proxy=proxy)
            except MediaCancelled:
                raise
            except Exception as error:
                if getattr(error, "cleanup_uncertain", False):
                    raise
                if not options:
                    raise
                options.append(self._unavailable(item, f"p{index}-unavailable", title, "unavailable",
                                                  "该分段未能读取，已保留其他可用分段", recording_id=recording))
                break
            if any(_positive_flag(data.get(key)) for key in ("is_preview", "isPreview", "preview", "trial_info")):
                options.append(self._unavailable(item, f"p{index}-preview", title, "preview",
                                                 "来源仅提供试听或预览，不能作为完整音轨下载", recording_id=recording))
                continue
            if any(_positive_flag(data.get(key)) for key in ("drm_tech_type", "drm", "drmType")):
                options.append(self._unavailable(item, f"p{index}-protected", title, "protected",
                                                 "来源音轨受保护，不能在此保存", recording_id=recording))
                continue
            actual_ms = _integer(data.get("timelength"), 1, 7 * 86400 * 1000)
            expected_seconds = _duration(page.get("duration"))
            if actual_ms is None or expected_seconds is None or abs(actual_ms / 1000 - expected_seconds) > 2:
                options.append(self._unavailable(item, f"p{index}-duration", title, "unavailable",
                                                 "来源未提供可确认完整时长的音轨", recording_id=recording))
                continue
            dash = data.get("dash")
            raw_audio = dash.get("audio") if isinstance(dash, dict) else None
            if not isinstance(dash, dict) or (isinstance(raw_audio, list) and len(raw_audio) > 128):
                options.append(self._unavailable(item, f"p{index}-noaudio", title, "unavailable",
                                                 "来源未提供独立可保存的公开音轨", recording_id=recording))
                continue
            raw_candidates = _collect_dash_audio_rows(dash)
            if not raw_candidates:
                options.append(self._unavailable(item, f"p{index}-noaudio", title, "unavailable",
                                                 "来源未提供独立可保存的公开音轨", recording_id=recording))
                continue
            classified = []
            for row, default_id in raw_candidates:
                info = _classify_dash_audio_row(row, default_id=default_id)
                if info is not None:
                    classified.append(info)
            classified.sort(key=lambda entry: (entry["priority"], entry["bandwidth"] or 0), reverse=True)
            seen_audio = set()
            for entry in classified:
                audio_id = entry["id"]
                if audio_id in seen_audio or len(seen_audio) >= MAX_VARIANTS:
                    continue
                seen_audio.add(audio_id)
                is_flac = audio_id == BILI_AUDIO_ID_HIRES_FLAC
                try:
                    url, size, detected_container = self._reachable_with_container(
                        entry["row"], deadline=deadline, cancel=cancel, proxy=proxy, allow_flac=is_flac
                    )
                except BilibiliMusicError:
                    if not any(option.downloadable for option in options):
                        raise
                    return tuple(replace(option, note=option.note + " 部分音轨未在本次时限内完成检查，已保留已确认版本。")
                                 for option in options)
                if is_flac:
                    container = detected_container or "flac"
                    fmt = "flac"
                    mime = "audio/flac" if container == "flac" else "audio/mp4"
                    note = "来源 Hi-Res 无损 FLAC 音轨；保留原字节，保存时按实际文件头核验。许可与完整内容以来源作品为准。"
                elif audio_id == BILI_AUDIO_ID_DOLBY:
                    container = "m4a"
                    fmt = "m4a"
                    mime = "audio/mp4"
                    note = "来源杜比音轨（有损）；保留原字节，不转换升格。许可与完整内容以来源作品为准。"
                else:
                    container = "m4a"
                    fmt = "m4a"
                    mime = "audio/mp4"
                    note = "来源原始AAC音轨（有损）；保留原字节，不转换升格。许可与完整内容以来源作品为准。"
                if not url:
                    note = "已检查来源提供的音轨地址，当前不可达；请重新读取详情或选择其他来源。"
                options.append(DownloadOption(
                    self.info.id,
                    item.item_id,
                    f"cid{cid}-audio-{audio_id}",
                    title=title,
                    url=url,
                    format=fmt,
                    mime=mime,
                    size_bytes=size,
                    quality=AudioQuality(
                        codec=entry["codec"],
                        container=container,
                        lossless=entry["lossless"],
                        verified=False,
                        bitrate=entry["bandwidth"],
                        label=entry["label"],
                    ),
                    availability="public" if url else "unavailable",
                    source_url=item.source_url,
                    is_original=True,
                    evidence=(
                        "bilibili:anonymous-public-audio",
                        f"bilibili:audio-id:{audio_id}",
                        f"bilibili:quality-hint:{entry['quality_hint']}",
                        "cdn:advertised-and-anonymously-probed" if url else "cdn:no-verified-candidate",
                    ),
                    note=note,
                    recording_id=recording,
                ))
        if not options:
            return (self._unavailable(item, "no-supported-audio", item.title, "unavailable",
                                      "来源未提供当前可确认的完整AAC音轨"),)
        if len(pages) > MAX_PARTS:
            options = [replace(option, note=option.note + f" 本次仅解析前{MAX_PARTS}个分段。") for option in options]
        return tuple(options)

    def close(self):
        with self._client_lock:
            client, self._client = self._client, None
        if client is not None and callable(getattr(client, "close", None)):
            client.close()


__all__ = [
    "BILI_AUDIO_ID_132K",
    "BILI_AUDIO_ID_320K",
    "BILI_AUDIO_ID_64K",
    "BILI_AUDIO_ID_DOLBY",
    "BILI_AUDIO_ID_HIRES_FLAC",
    "BILI_AUDIO_PRIORITY_IDS",
    "BILI_AUDIO_QUALITY_HINTS",
    "BILI_FNVAL_DASH",
    "BILI_FNVAL_HIRES_DASH",
    "BilibiliMusicError",
    "BilibiliMusicProvider",
    "detect_bilibili_audio_quality_hint",
    "ensure_bili_header_proxy_url",
    "extract_bili_ytdlp_audio_stream",
    "extract_dash_audio_streams",
    "is_bili_cdn_url",
    "is_bili_header_proxy_url_active",
    "is_safe_public_media_url",
    "select_best_dash_audio_stream",
    "shutdown_bili_header_proxy",
]
