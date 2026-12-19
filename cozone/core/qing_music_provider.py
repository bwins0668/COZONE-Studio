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
import html
import json
import math
from pathlib import PurePosixPath
import re
import threading
import time
import unicodedata
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .audio_quality import AudioQuality
from .live_catalog import PublicHTTPURLError, validate_public_http_url
from .media_transport import MediaCancelled, MediaTransportError, probe_media
from .music_providers import (MusicProviderError, _check_cancel, _integer, _json_pairs,
                              _query_limit, _reject_constant, _text, _validate_tree)
from .qing_gateway import (QingGateway, QingGatewayError, reset_gateway_circuit_breaker,
                           shared_gateway, should_trip_gateway_error)

MAX_BODY = 2 * 1024 * 1024
MAX_LIMIT = 50
MAX_DURATION_MS = 86400000
MAX_GD_BYTES = 2 * 1024 ** 3
_MAX_TIER_PROBE_S = 4.5
QING_FAST_TIMEOUT_S = 1.8
_GATEWAY_RESOLVE_TIMEOUT_S = 3.2
HAITANGW_HOST = "music.haitangw.cc"
_HAITANGW_HOSTS = frozenset((HAITANGW_HOST, "musicserver.haitangw.cc", "qt.haitangw.net"))
HAITANGW_COOLDOWN_S = 60.0
QING_TIMEOUT_THRESHOLD = 2
_MIGU_SEARCH_URL = "https://pd.musicapp.migu.cn/MIGUM3.0/v1.0/content/search_all.do"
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
_NODE_COOLDOWN_UNTIL: dict[str, float] = {}
_NODE_TIMEOUT_COUNTS: dict[str, int] = {}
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


def trip_qing_node(host: str = HAITANGW_HOST, *, cooldown_s: float = HAITANGW_COOLDOWN_S) -> None:
    """Place ``host`` into fast circuit-breaker cooldown (default 60 seconds)."""
    key = _normalize_node_key(host)
    if not key:
        return
    dur = max(0.0, float(cooldown_s))
    with _BREAKER_LOCK:
        _NODE_TIMEOUT_COUNTS.pop(key, None)
        if dur <= 0.0:
            _NODE_COOLDOWN_UNTIL.pop(key, None)
        else:
            _NODE_COOLDOWN_UNTIL[key] = time.monotonic() + dur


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
    with _BREAKER_LOCK:
        count = _NODE_TIMEOUT_COUNTS.get(key, 0) + 1
        if count >= limit:
            _NODE_TIMEOUT_COUNTS.pop(key, None)
            if dur > 0.0:
                _NODE_COOLDOWN_UNTIL[key] = time.monotonic() + dur
                return True
            return False
        _NODE_TIMEOUT_COUNTS[key] = count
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


def _media_url(value):
    if (not isinstance(value, str) or not value or len(value) > 8192
            or any(ord(char) < 33 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        return ""
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.fragment
                or parsed.port not in (None, 443)):
            return ""
    except ValueError:
        return ""
    return value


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
    return value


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
                 gateway=None, probe=None, meting_fallback=None):
        line = _LINES.get(source_id)
        if line is None:
            raise MusicProviderError("该青听线路尚无公开检索实现")
        if fetch is not None and not callable(fetch):
            raise MusicProviderError("青听线路传输服务无效")
        if gateway is not True and gateway is not None and not callable(getattr(gateway, "resolve", None)):
            raise MusicProviderError("青听网关解析器无效")
        self._fetch = fetch if fetch is not None else fetch_document
        self._fixture_transport = fetch is not None
        self._meting_fallback = (not self._fixture_transport) if meting_fallback is None else bool(meting_fallback)
        self._source_id = source_id
        self._line = line
        self._gateway = gateway
        self._gateways = {}
        self._probe = probe if callable(probe) else probe_media
        self.info = ProviderInfo(provider_id, name, "music", homepage=homepage or line.homepage,
                                 description=description or line.description)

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
        if (final.scheme != "https" or final.hostname != requested.hostname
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
            codec, container, lossless, mime, bitrate, size, note = described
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
            seen_formats.add(group)
            label = _LEVEL_LABELS.get(level) or _clean(meta.get("quality"), 96) or level
            if "FLAC" in label and container != "flac":
                label = label.replace("FLAC", container.upper())
            quality = AudioQuality(codec=codec, container=container, sample_rate=sample_rate,
                                   bit_depth=bit_depth, bitrate=bitrate,
                                   lossless=lossless, verified=False, label=label)
            options.append(DownloadOption(
                self.info.id, item.item_id, "gw-%s-%s" % (level, media[-24:]),
                title=item.title, url=media, format=container.upper(), mime=mime,
                size_bytes=size, quality=quality, availability="public",
                source_url=item.source_url, is_original=True,
                evidence=("qing:gateway", "source:level:" + level,
                          "source:reported_metadata_not_file_verified"),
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
        path = urlsplit(url).path.lower()
        query = urlsplit(url).query.lower()
        haystack = path + "?" + query
        size = _integer(meta.get("size_bytes"), minimum=1, maximum=MAX_GD_BYTES)
        known_format = meta.get("format") or ""
        if ".flac" in haystack or "format$flac" in query or "quflac" in haystack or known_format == "flac":
            if size is None:
                remaining = self._remaining(deadline, cancel)
                try:
                    info = self._probe(url, cancel=cancel, timeout=min(3.0, remaining))
                except MediaCancelled:
                    raise
                except Exception:
                    info = None
                prefix = getattr(info, "prefix", b"") or b""
                if info is not None and prefix[:4] != b"fLaC":
                    return None
                size = getattr(info, "total_bytes", None) or None
            return "flac", "flac", True, "audio/flac", None, size, \
                "青听网关返回的FLAC；保存时按实际文件头与完整解码核验。"
        if ".mp3" in haystack or "m500" in haystack or "m800" in haystack or known_format == "mp3":
            bitrate = 128000 if ("m500" in haystack or level == "standard") else 320000
            if meta.get("bitrate"):
                bitrate = int(meta["bitrate"]) * 1000
            return "mp3", "mp3", False, "audio/mpeg", bitrate, size, \
                "青听网关返回的MP3；保存时按实际字节核验。"
        if ".m4a" in haystack or ".aac" in haystack or "format$aac" in query or known_format in ("m4a", "aac"):
            remaining = self._remaining(deadline, cancel)
            try:
                info = self._probe(url, cancel=cancel, timeout=min(3.0, remaining))
            except MediaCancelled:
                raise
            except Exception:
                info = None
            if info is not None:
                size = getattr(info, "total_bytes", None) or size
            return "aac", "m4a", False, "audio/mp4", None, size, \
                "青听网关返回的AAC/M4A；保存时按实际字节核验。"
        # Unknown suffix: one bounded probe decides the real container.
        remaining = self._remaining(deadline, cancel)
        try:
            info = self._probe(url, cancel=cancel, timeout=min(_MAX_TIER_PROBE_S, remaining))
        except (MediaCancelled, ValueError):
            return None
        except Exception:
            return None
        prefix = getattr(info, "prefix", b"") or b""
        size = getattr(info, "total_bytes", None) or None
        if prefix[:4] == b"fLaC":
            return "flac", "flac", True, "audio/flac", None, size, \
                "青听网关返回的FLAC（文件头已探测）；完整解码仍在保存时核验。"
        if prefix[:4] == b"ftyp":
            return "aac", "m4a", False, "audio/mp4", None, size, \
                "青听网关返回的M4A；保存时按实际字节核验。"
        if prefix[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2") or prefix[:3] == b"ID3":
            bitrate = 128000 if level == "standard" else 320000
            return "mp3", "mp3", False, "audio/mpeg", bitrate, size, \
                "青听网关返回的MP3（文件头已探测）；保存时按实际字节核验。"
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
                if cand_qs.get("type") == ["url"] and (urlsplit(media).hostname or "").lower() == host:
                    # Meting song metadata returned its own redirector endpoint; probe once for real audio/CDN
                    try:
                        info = self._probe(media, cancel=cancel, timeout=min(2.2, self._remaining(deadline, cancel)))
                    except MediaCancelled:
                        raise
                    except Exception:
                        continue
                    final_media = _media_url(getattr(info, "url", "") or "")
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


def _netease_item(provider, row):
    return CatalogItem(
        provider.info.id, str(row["id"]), "music", row["title"], creators=row["creators"],
        album=row["album"], duration=row["duration"],
        source_url="https://music.163.com/song?id=" + str(row["id"]), artwork_url=row["artwork"],
        description="网易云目录条目；完整文件由公开聚合接口解析，会员、版权和地区限制按读取结果显示。",
        formats=("FLAC", "MP3"), evidence=("netease:catalog",))


# ---- QQ Music catalogue ----------------------------------------------------
def _qq_search(provider, query, limit, cancel, deadline, proxy):
    fixture = bool(getattr(provider, "_fixture_transport", False))
    if fixture:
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
    from concurrent.futures import ThreadPoolExecutor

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
    """Normalize one QQ legacy ``client_search_cp`` / album payload."""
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
        normalized.append(dict(
            name=row.get("songname") or row.get("name"),
            singer=row.get("singer"),
            album=dict(name=row.get("albumname"), mid=row.get("albummid")),
            mid=row.get("songmid") or row.get("mid"),
            interval=row.get("interval")))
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
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", unicodedata.normalize("NFKC", str(value or "")).casefold())


def _qq_album_expand(provider, query, limit, cancel, deadline, proxy):
    """When the query names a QQ Music album, return its complete official track list."""
    tokens = [t for t in (_qq_norm_token(tok) for tok in re.split(r"[\s/,、&+]+", str(query or ""))) if t]
    if not tokens or _check_cancel(cancel):
        return ()
    q_join = "".join(tokens)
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
    candidates: list[tuple[int, str]] = []
    for alb in album_items[:12]:
        if not isinstance(alb, dict):
            continue
        mid = str(alb.get("mid") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9]{8,32}", mid):
            continue
        aname = _qq_norm_token(alb.get("name"))
        if not aname or (aname not in tokens and aname != q_join):
            continue
        singer = _qq_norm_token(alb.get("singer"))
        score = 2 if singer and (singer in q_join or singer in tokens) else 0
        if aname == q_join:
            score += 1
        candidates.append((score, mid))
    if not candidates:
        return ()
    candidates.sort(key=lambda item: item[0], reverse=True)
    album_mid = candidates[0][1]
    info_deadline = min(deadline, time.monotonic() + 2.0)
    info_url = "https://c.y.qq.com/v8/fcg-bin/fcg_v8_album_info_cp.fcg?" + urlencode(
        {"albummid": album_mid, "format": "json"})
    try:
        info_value = provider._json(info_url, cancel=cancel, deadline=info_deadline, proxy=proxy,
                                    referer="https://y.qq.com/")
    except (MediaTransportError, MusicProviderError):
        return ()
    return _qq_items(provider, _qq_legacy_song_rows(info_value, limit), limit)


def _qq_items(provider, rows, limit):
    items = []
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        title = _clean(row.get("name") or row.get("title"), 1024)
        album = row.get("album") if isinstance(row.get("album"), dict) else {}
        album_name = _clean(album.get("name"), 1024)
        mid = row.get("mid") or row.get("songmid") or ""
        if not isinstance(mid, str) or not re.fullmatch(r"[A-Za-z0-9]{8,32}", mid) or not title:
            continue
        duration = _integer(row.get("interval"), minimum=1, maximum=7 * 86400)
        album_mid = album.get("mid") or album.get("pmid") or row.get("albummid") or ""
        artwork = ("https://y.gtimg.cn/music/photo_new/T002R500x500M000" + album_mid + ".jpg"
                   if isinstance(album_mid, str) and re.fullmatch(r"[A-Za-z0-9]{8,32}", album_mid) else "")
        items.append(CatalogItem(
            provider.info.id, mid, "music", title, creators=_plain_artists(row.get("singer")),
            album=album_name, duration=float(duration) if duration else None,
            source_url="https://y.qq.com/n/ryqq/songDetail/" + mid, artwork_url=artwork,
            description="QQ音乐目录条目；完整文件通过同曲匹配到免登录来源后解析。",
            formats=("FLAC", "MP3"), evidence=("qq:catalog",)))
    return tuple(items)


# ---- Kugou catalogue -------------------------------------------------------
def _kugou_search(provider, query, limit, cancel, deadline, proxy):
    """Kugou catalogue search: legacy songsearch_v2 first, mobile HTTPS fallback.

    The live legacy ``song_search_v2`` endpoint currently returns HTTP 200 with
    an empty list, and ``msearchcdn.kugou.com`` fails TLS. ``msearch.kugou.com``
    and ``mobiles.kugou.com`` over HTTPS return the full mobile catalogue
    (hash / sqhash / songname / singername / album_name).
    """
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
            if not isinstance(row, dict):
                continue
            title = _clean(row.get("SongName") or row.get("songname"), 1024)
            digest = row.get("FileHash") or row.get("SQFileHash") or row.get("HQFileHash")
            if not title or not isinstance(digest, str) or not re.fullmatch(r"[0-9A-Fa-f]{16,64}", digest):
                continue
            duration = _integer(row.get("Duration"), minimum=1, maximum=7 * 86400)
            items.append(CatalogItem(
                provider.info.id, digest.lower(), "music", title,
                creators=_plain_artists(row.get("SingerName")), album=_clean(row.get("AlbumName"), 1024),
                duration=float(duration) if duration else None,
                source_url="https://www.kugou.com/song/#hash=" + digest.lower(),
                artwork_url=_kugou_cover(row.get("Image")),
                description="酷狗目录条目；完整文件通过同曲匹配到免登录来源后解析。",
                formats=("FLAC", "MP3"), evidence=("kugou:catalog",)))
        if items:
            return tuple(items)
    except (MediaTransportError, MusicProviderError):
        pass

    for host in ("https://msearch.kugou.com", "https://mobiles.kugou.com"):
        mobile_url = host + "/api/v3/search/song?" + urlencode(
            {"format": "json", "keyword": query[:256], "page": 1, "pagesize": pagesize, "showtype": 1})
        try:
            value = provider._json(mobile_url, cancel=cancel, deadline=deadline, proxy=proxy,
                                   referer="https://www.kugou.com/")
        except (MediaTransportError, MusicProviderError):
            continue
        data = value.get("data")
        rows = data.get("info") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            continue
        structure_ok = True
        items = []
        for row in rows[:limit]:
            if not isinstance(row, dict):
                continue
            digest = row.get("hash") or row.get("sqhash") or row.get("320hash")
            title = _clean(row.get("songname") or row.get("filename"), 1024)
            if not title or not isinstance(digest, str) or not re.fullmatch(r"[0-9A-Fa-f]{16,64}", digest):
                continue
            duration = _integer(row.get("duration"), minimum=1, maximum=7 * 86400)
            items.append(CatalogItem(
                provider.info.id, digest.lower(), "music", title,
                creators=_plain_artists(row.get("singername")),
                album=_clean(row.get("album_name"), 1024),
                duration=float(duration) if duration else None,
                source_url="https://www.kugou.com/song/#hash=" + digest.lower(),
                artwork_url=_kugou_cover(row.get("Image") or row.get("image")),
                description="酷狗目录条目；完整文件通过同曲匹配到免登录来源后解析。",
                formats=("FLAC", "MP3"), evidence=("kugou:catalog",)))
        if items:
            return tuple(items)

    if structure_ok:
        return ()
    raise MusicProviderError("酷狗线路搜索结构无效")


# ---- Kuwo catalogue --------------------------------------------------------
def _kuwo_search(provider, query, limit, cancel, deadline, proxy):
    url = "https://search.kuwo.cn/r.s?" + urlencode(
        {"all": query[:256], "ft": "music", "itemset": "web_2013", "client": "kt", "pn": 0,
         "rn": max(1, min(limit, 30)), "rformat": "json", "encoding": "utf8"})
    value = provider._kuwo(url, cancel=cancel, deadline=deadline, proxy=proxy, referer="https://www.kuwo.cn/")
    rows = value.get("abslist")
    if not isinstance(rows, list):
        raise MusicProviderError("酷我线路搜索结构无效")
    items = []
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        title = _clean(row.get("SONGNAME"), 1024)
        rid = str(row.get("MUSICRID") or "")
        match = re.fullmatch(r"MUSIC_([0-9]{1,18})", rid)
        if not title or match is None:
            continue
        duration = _integer(row.get("duration"), minimum=1, maximum=7 * 86400)
        cover_raw = (row.get("web_albumpic_short") or row.get("albumpic")
                     or row.get("pic") or row.get("hts_MVPIC") or "")
        items.append(CatalogItem(
            provider.info.id, match.group(1), "music", title,
            creators=_plain_artists(row.get("ARTIST")), album=_clean(row.get("ALBUM"), 1024),
            duration=float(duration) if duration else None,
            source_url="https://www.kuwo.cn/play_detail/" + match.group(1),
            artwork_url=_kuwo_cover(cover_raw),
            description="酷我目录条目；完整文件通过同曲匹配到免登录来源后解析。",
            formats=("FLAC", "MP3"), evidence=("kuwo:catalog",)))
    return tuple(items)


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
    }


def _extract_migu_rows(payload) -> list[dict]:
    if not isinstance(payload, dict):
        return []
    song_result = payload.get("songResultData")
    if isinstance(song_result, dict) and isinstance(song_result.get("result"), list):
        return [r for r in song_result["result"] if isinstance(r, dict)]
    if isinstance(payload.get("musics"), list):
        return [r for r in payload["musics"] if isinstance(r, dict)]
    data = payload.get("data")
    if isinstance(data, dict):
        for key in ("songs", "list", "result", "musics"):
            if isinstance(data.get(key), list):
                return [r for r in data[key] if isinstance(r, dict)]
    if isinstance(payload.get("result"), list):
        return [r for r in payload["result"] if isinstance(r, dict)]
    return []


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
    ):
        if fetch is not None and not callable(fetch):
            raise MusicProviderError("咪咕线路传输服务无效")
        if gateway is not True and gateway is not None and not callable(getattr(gateway, "resolve", None)):
            raise MusicProviderError("咪咕网关解析器无效")
        self._fetch = fetch if fetch is not None else fetch_document
        self._fixture_transport = fetch is not None
        self._gateway = gateway
        self._gateways: dict[str, QingGateway] = {}
        self._probe = probe if callable(probe) else probe_media
        self.info = ProviderInfo(provider_id, name, "music", homepage=homepage, description=description)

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

    def search_rows(self, query, *, limit=25, cancel=None, timeout=25, proxy=None) -> tuple[dict, ...]:
        """Search Migu catalogue and return normalized song dicts with ``source='mg'`` & ``quality_hint``."""
        query, limit = _query_limit(query, limit)
        deadline = self._deadline(timeout)
        url = _MIGU_SEARCH_URL + "?" + urlencode({
            "text": query[:256],
            "pageNo": 1,
            "pageSize": max(1, min(limit, 30)),
            "searchSwitch": '{"song":1}',
        })
        payload = self._json(url, cancel=cancel, deadline=deadline, proxy=proxy, referer="https://music.migu.cn/")
        rows = _extract_migu_rows(payload)
        normalized, seen = [], set()
        for raw_row in rows[:limit]:
            parsed = normalize_migu_song(raw_row)
            if parsed is None or parsed["rid"] in seen:
                continue
            seen.add(parsed["rid"])
            normalized.append(parsed)
        return tuple(normalized)

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None) -> SearchPage:
        query, limit = _query_limit(query, limit)
        if cursor:
            raise MusicProviderError("咪咕线路暂不支持翻页，请重新搜索")
        rows = self.search_rows(query, limit=limit, cancel=cancel, timeout=timeout, proxy=proxy)
        items = []
        for row in rows[:limit]:
            evidence = [
                "migu:catalog",
                "migu:source:mg",
                "migu:quality_hint:" + row["quality_hint"],
            ]
            if row["is_hires_24bit"]:
                evidence.append("migu:zq_24bit")
            items.append(CatalogItem(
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
                evidence=tuple(evidence),
            ))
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


__all__ = [
    "HAITANGW_COOLDOWN_S",
    "HAITANGW_HOST",
    "LINE_IDS",
    "QING_FAST_TIMEOUT_S",
    "QING_TIMEOUT_THRESHOLD",
    "QingLineProvider",
    "QingMiguProvider",
    "is_qing_node_tripped",
    "line_metadata",
    "migu_quality_hint",
    "normalize_migu_song",
    "record_qing_node_success",
    "record_qing_node_timeout",
    "reset_qing_circuit_breakers",
    "should_trip_gateway_error",
    "trip_qing_node",
]


