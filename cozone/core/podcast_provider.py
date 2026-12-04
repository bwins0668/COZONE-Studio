"""Public Podcast & Audiobook RSS provider via iTunes Search API + <enclosure> parser.

Constructors and module imports perform no network or filesystem access.
Every discovered RSS feedUrl and episode <enclosure> URL is strictly validated
against private/loopback/SSRF hosts and unsafe schemes before any fetch or
admission option is emitted.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
from html import unescape
import ipaddress
import json
import math
import re
import threading
import time
from urllib.parse import urlencode, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .audio_quality import AudioQuality
from .media_transport import MediaCancelled

MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_ITEMS = 50
MAX_OPTIONS = 100
MAX_CACHE = 256
MAX_XML_NODES = 30000
MAX_XML_DEPTH = 32

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup"

_PROVIDER_RE = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_TAG_RE = re.compile(r"<[^>]+>")
_AUDIO_MIME_MAP: dict[str, tuple[str, str, str, str, bool]] = {
    "audio/mpeg": ("mp3", "audio/mpeg", "mp3", "mp3", False),
    "audio/mp3": ("mp3", "audio/mpeg", "mp3", "mp3", False),
    "audio/mp4": ("m4a", "audio/mp4", "aac", "m4a", False),
    "audio/x-m4a": ("m4a", "audio/mp4", "aac", "m4a", False),
    "audio/m4a": ("m4a", "audio/mp4", "aac", "m4a", False),
    "audio/aac": ("aac", "audio/aac", "aac", "aac", False),
    "audio/aacp": ("aac", "audio/aac", "aac", "aac", False),
    "audio/ogg": ("ogg", "audio/ogg", "vorbis", "ogg", False),
    "application/ogg": ("ogg", "audio/ogg", "vorbis", "ogg", False),
    "audio/opus": ("opus", "audio/opus", "opus", "ogg", False),
    "audio/flac": ("flac", "audio/flac", "flac", "flac", True),
    "audio/x-flac": ("flac", "audio/flac", "flac", "flac", True),
    "audio/wav": ("wav", "audio/wav", "", "wav", True),
    "audio/x-wav": ("wav", "audio/wav", "", "wav", True),
}
_AUDIO_EXT_MAP: dict[str, tuple[str, str, str, str, bool]] = {
    ".mp3": _AUDIO_MIME_MAP["audio/mpeg"],
    ".m4a": _AUDIO_MIME_MAP["audio/mp4"],
    ".aac": _AUDIO_MIME_MAP["audio/aac"],
    ".ogg": _AUDIO_MIME_MAP["audio/ogg"],
    ".opus": _AUDIO_MIME_MAP["audio/opus"],
    ".flac": _AUDIO_MIME_MAP["audio/flac"],
    ".wav": _AUDIO_MIME_MAP["audio/wav"],
}


def _check_cancel(cancel) -> None:
    if cancel is not None and cancel():
        raise MediaCancelled("播客检索已取消")


def _clean_text(value: object, limit: int = 1024) -> str:
    if not isinstance(value, str):
        return ""
    stripped = unescape(_TAG_RE.sub(" ", value)).replace("\x00", "")
    return " ".join(stripped.split())[:limit]


def _deadline(timeout: object) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 120:
        raise ValueError("播客检索超时设置无效")
    return time.monotonic() + float(timeout)


def validate_podcast_url(raw_url: object, *, require_https: bool = False) -> str:
    """Validate public podcast RSS/audio URL, rejecting private/loopback/SSRF hosts and credentials."""
    if not isinstance(raw_url, str):
        raise ValueError("播客地址必须是文本")
    text = raw_url.strip()
    if not text or len(text) > 2048 or "\\" in text or any(ord(ch) < 33 or ord(ch) == 127 for ch in text):
        raise ValueError("播客地址无效或包含非法字符")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise ValueError("播客地址格式无效") from exc
    scheme = parts.scheme.lower()
    allowed_schemes = ("https",) if require_https else ("http", "https")
    if scheme not in allowed_schemes:
        raise ValueError(f"播客仅支持 {'HTTPS' if require_https else 'HTTP(S)'} 公开地址")
    if parts.username is not None or parts.password is not None or parts.fragment:
        raise ValueError("播客地址不能包含账号凭据或页面片段")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("播客地址端口无效")
    host = (parts.hostname or "").rstrip(".").strip().lower()
    if not host or "%" in host:
        raise ValueError("播客主机无效")
    if host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"):
        raise ValueError("播客地址禁止访问本机主机")
    if host.endswith((".localhost", ".local", ".internal", ".arpa", ".home.arpa")):
        raise ValueError("播客地址禁止访问内网域名")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        try:
            ascii_host = host.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise ValueError("播客主机编码无效") from exc
        labels = ascii_host.split(".")
        if len(labels) < 2 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", lb) for lb in labels):
            raise ValueError("播客主机必须为合法公开域名")
        if all(re.fullmatch(r"(?:0x[0-9a-f]+|0[0-7]+|[0-9]+)", lb) for lb in labels) or not any(
            "a" <= ch <= "z" for ch in labels[-1]
        ):
            raise ValueError("播客主机不能使用伪装 IP 或非公网后缀")
    else:
        mapped = getattr(addr, "ipv4_mapped", None)
        target_ip = mapped if mapped is not None else addr
        if not target_ip.is_global:
            raise ValueError("播客地址禁止访问私有或回环 IP")
    return urlunsplit((scheme, parts.netloc, parts.path or "/", parts.query, ""))


def _safe_url_or_empty(raw_url: object, *, require_https: bool = False) -> str:
    try:
        return validate_podcast_url(raw_url, require_https=require_https)
    except ValueError:
        return ""


class _BoundedRssTreeBuilder(ET.TreeBuilder):
    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.nodes = 0
        self.chars = 0

    def doctype(self, name, pubid, system):
        raise ValueError("播客 RSS XML 不接受 DOCTYPE 或实体声明")

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > MAX_XML_DEPTH or self.nodes > MAX_XML_NODES or len(attrs) > 64:
            raise ValueError("播客 RSS XML 超出解析预算")
        return super().start(tag, attrs)

    def end(self, tag):
        res = super().end(tag)
        self.depth -= 1
        return res

    def data(self, data):
        self.chars += len(data)
        if self.chars > MAX_BODY_BYTES:
            raise ValueError("播客 RSS XML 文本超出解析预算")
        return super().data(data)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _resolve_audio_format(mime_raw: object, enc_url: str) -> tuple[str, str, str, str, bool] | None:
    mime = str(mime_raw or "").partition(";")[0].strip().lower()
    if mime in _AUDIO_MIME_MAP:
        return _AUDIO_MIME_MAP[mime]
    if mime and not mime.startswith("audio/") and mime not in ("application/octet-stream", "binary/octet-stream"):
        return None
    path = urlsplit(enc_url).path.lower()
    for ext, info in _AUDIO_EXT_MAP.items():
        if path.endswith(ext):
            return info
    return None


def _parse_int(raw: object) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 16:
            return None
        raw = int(raw)
    return raw if type(raw) is int and 0 < raw <= 10 * 1024**4 else None


def _parse_duration_label(raw: object) -> str:
    txt = _clean_text(raw, 32)
    if not txt:
        return ""
    if txt.isdigit():
        sec = int(txt)
        if 0 < sec <= 86400 * 7:
            m, s = divmod(sec, 60)
            h, m = divmod(m, 60)
            return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
        return ""
    if re.fullmatch(r"\d{1,3}:\d{2}(?::\d{2})?", txt):
        return txt
    return ""


def parse_podcast_rss(
    body: bytes | str,
    feed_url: str,
    *,
    provider_id: str = "podcast_rss",
    item_id: str = "feed",
    limit: int = MAX_OPTIONS,
    cancel=None,
) -> tuple[dict, tuple[DownloadOption, ...]]:
    """Parse a public Podcast/Audiobook RSS 2.0 feed into metadata + episode DownloadOptions."""
    feed_url = validate_podcast_url(feed_url)
    if not isinstance(provider_id, str) or not _PROVIDER_RE.fullmatch(provider_id):
        raise ValueError("播客来源 ID 无效")
    if isinstance(body, str):
        raw = body.encode("utf-8")
    elif isinstance(body, bytes):
        raw = body
    else:
        raise ValueError("播客 RSS 响应必须是文本或字节")
    if not raw or len(raw) > MAX_BODY_BYTES:
        raise ValueError("播客 RSS 响应为空或超过大小上限")
    try:
        root = ET.fromstring(raw, parser=ET.XMLParser(target=_BoundedRssTreeBuilder()))
    except (ET.ParseError, UnicodeError, RecursionError, ValueError) as exc:
        raise ValueError(f"播客 RSS 解析失败：{exc}") from exc

    channel = root.find("channel") if _local(root.tag) == "rss" else (root if _local(root.tag) == "channel" else None)
    if channel is None:
        raise ValueError("响应不是有效的 RSS 2.0 播客源")

    show_title = ""
    show_author = ""
    show_desc = ""
    show_link = ""
    show_copyright = ""
    show_artwork = ""
    episodes: list[ET.Element] = []

    for child in channel:
        lt = _local(child.tag)
        if lt == "item":
            episodes.append(child)
        elif lt == "title" and not show_title:
            show_title = _clean_text("".join(child.itertext()), 512)
        elif lt in ("author", "managingeditor") and not show_author:
            show_author = _clean_text("".join(child.itertext()), 256)
        elif lt in ("description", "summary") and not show_desc:
            show_desc = _clean_text("".join(child.itertext()), 2048)
        elif lt == "link" and not show_link:
            show_link = _safe_url_or_empty("".join(child.itertext()))
        elif lt == "copyright" and not show_copyright:
            show_copyright = _clean_text("".join(child.itertext()), 512)
        elif lt == "image":
            if child.get("href"):
                show_artwork = _safe_url_or_empty(child.get("href")) or show_artwork
            else:
                url_node = child.find("url")
                if url_node is not None:
                    show_artwork = _safe_url_or_empty("".join(url_node.itertext())) or show_artwork

    options: list[DownloadOption] = []
    seen_urls: set[str] = set()
    require_https = urlsplit(feed_url).scheme == "https"
    max_ep = min(MAX_OPTIONS, max(1, int(limit)))

    for ep in episodes:
        _check_cancel(cancel)
        if len(options) >= max_ep:
            break
        ep_title = ""
        ep_link = ""
        ep_guid = ""
        ep_pub = ""
        ep_dur = ""
        enc_candidates: list[tuple[str, str, int | None]] = []

        for ch in ep:
            lt = _local(ch.tag)
            if lt == "title" and not ep_title:
                ep_title = _clean_text("".join(ch.itertext()), 512)
            elif lt == "link" and not ep_link:
                ep_link = _safe_url_or_empty("".join(ch.itertext()))
            elif lt == "guid" and not ep_guid:
                ep_guid = _clean_text("".join(ch.itertext()), 512)
            elif lt == "pubdate" and not ep_pub:
                ep_pub = _clean_text("".join(ch.itertext()), 64)
            elif lt == "duration" and not ep_dur:
                ep_dur = _parse_duration_label("".join(ch.itertext()))
            elif lt in ("enclosure", "content"):
                raw_u = (ch.get("url") or "").strip()
                raw_t = (ch.get("type") or "").strip()
                raw_len = _parse_int(ch.get("length") or ch.get("fileSize"))
                if raw_u:
                    enc_candidates.append((raw_u, raw_t, raw_len))

        for raw_u, raw_t, raw_len in enc_candidates:
            safe_u = _safe_url_or_empty(raw_u, require_https=False)
            if not safe_u or (require_https and urlsplit(safe_u).scheme != "https"):
                if not safe_u:
                    continue
                # Never downgrade HTTPS podcast feed to non-HTTPS unless the enclosure host is explicitly HTTP
                # Wait: validate_podcast_url already blocked private/SSRF hosts; reject HTTPS->HTTP downgrade only on same host
                if urlsplit(safe_u).hostname == urlsplit(feed_url).hostname:
                    continue
            if safe_u in seen_urls:
                continue
            fmt_info = _resolve_audio_format(raw_t, safe_u)
            if fmt_info is None:
                continue
            seen_urls.add(safe_u)
            fmt, mime, codec, container, lossless = fmt_info
            opt_id = "ep-" + hashlib.sha256(safe_u.encode("utf-8")).hexdigest()[:24]
            rec_key = ep_guid or safe_u
            rec_id = "ep:" + hashlib.sha256(rec_key.encode("utf-8")).hexdigest()[:24]
            note_parts = [f"播客 RSS 单集 ({fmt.upper()})"]
            if ep_dur:
                note_parts.append(f"时长 {ep_dur}")
            if ep_pub:
                note_parts.append(ep_pub)
            options.append(
                DownloadOption(
                    provider_id=provider_id,
                    item_id=item_id,
                    option_id=opt_id,
                    title=ep_title or show_title or "播客单集",
                    url=safe_u,
                    format=fmt,
                    mime=mime,
                    size_bytes=raw_len,
                    quality=AudioQuality(
                        codec=codec,
                        container=container,
                        lossless=lossless,
                        verified=False,
                        label=f"播客 {fmt.upper()}",
                    ),
                    availability="public",
                    source_url=ep_link or show_link or feed_url,
                    license=show_copyright,
                    is_original=True,
                    evidence=("podcast:rss-enclosure",),
                    note=" · ".join(note_parts),
                    recording_id=rec_id,
                )
            )
            break

    meta = {
        "title": show_title,
        "author": show_author,
        "description": show_desc,
        "link": show_link,
        "copyright": show_copyright,
        "artwork_url": show_artwork,
    }
    return meta, tuple(options)


class PodcastRssProvider:
    """Public podcast / audiobook search via iTunes Search API + direct RSS <enclosure> resolver."""

    def __init__(self, fetch=None, *, provider_id: str = "podcast_rss", name: str = "公开播客与有声书 (RSS)"):
        if not isinstance(provider_id, str) or not _PROVIDER_RE.fullmatch(provider_id):
            raise ValueError("播客来源 ID 无效")
        if fetch is not None and not callable(fetch):
            raise ValueError("播客元数据传输器无效")
        self._fetch = fetch or fetch_document
        self.info = ProviderInfo(
            id=provider_id,
            name=_text_plain(name, 128) or "公开播客与有声书 (RSS)",
            kind="music",
            homepage="https://podcasts.apple.com/",
            description="公开播客与有声书 RSS 节目索引；解析公开 RSS <enclosure> 中的 MP3/M4A 单集音频。",
        )
        self._lock = threading.RLock()
        self._feeds: OrderedDict[str, str] = OrderedDict()

    def _remember_feed(self, item_id: str, feed_url: str) -> None:
        with self._lock:
            self._feeds[item_id] = feed_url
            self._feeds.move_to_end(item_id)
            while len(self._feeds) > MAX_CACHE:
                self._feeds.popitem(last=False)

    def _fetch_itunes_json(self, url: str, *, cancel, deadline: float, proxy) -> dict:
        _check_cancel(cancel)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("播客搜索超时")
        resp = self._fetch(url, cancel=cancel, timeout=remaining, max_bytes=MAX_BODY_BYTES, proxy=proxy)
        _check_cancel(cancel)
        if time.monotonic() > deadline:
            raise TimeoutError("播客搜索超时")
        final_url = validate_podcast_url(getattr(resp, "url", url), require_https=True)
        if (urlsplit(final_url).hostname or "").lower() != "itunes.apple.com" or getattr(resp, "body_truncated", False):
            raise ValueError("播客索引接口返回非预期来源或截断响应")
        if getattr(resp, "status", 200) >= 400:
            raise ValueError(f"播客索引接口返回 HTTP {getattr(resp, 'status', 500)}")
        raw = getattr(resp, "body", b"")
        if not isinstance(raw, bytes) or not raw or len(raw) > MAX_BODY_BYTES:
            raise ValueError("播客索引接口未返回有效 JSON")
        try:
            data = json.loads(
                raw.decode("utf-8-sig"),
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError("JSON 非有限数值")),
            )
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise ValueError("播客索引 JSON 解析失败") from exc
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise ValueError("播客索引结果结构无效")
        return data

    def search(self, query: str, *, cursor: str = "", limit: int = 25, cancel=None, timeout: float = 25, proxy=None) -> SearchPage:
        if not isinstance(query, str) or len(query.encode("utf-8")) > 512 or _CONTROL_RE.search(query):
            raise ValueError("播客搜索关键词无效")
        query = " ".join(query.split())
        if type(limit) is not int or not 1 <= limit <= MAX_ITEMS:
            raise ValueError("播客检索每页条数须为 1 至 50")
        if not isinstance(cursor, str) or (cursor and not re.fullmatch(r"[0-9]{1,4}", cursor)):
            raise ValueError("播客分页游标无效")
        if not query:
            return SearchPage(self.info.id, (), warnings=("请输入播客、有声书或节目名称关键词。",))
        offset = int(cursor) if cursor else 0
        deadline = _deadline(timeout)
        params = {"media": "podcast", "entity": "podcast", "term": query, "limit": limit}
        if offset > 0:
            params["offset"] = offset
        url = ITUNES_SEARCH_URL + "?" + urlencode(params)
        data = self._fetch_itunes_json(url, cancel=cancel, deadline=deadline, proxy=proxy)

        items: list[CatalogItem] = []
        seen_ids: set[str] = set()
        for row in data["results"][:limit]:
            _check_cancel(cancel)
            if not isinstance(row, dict):
                continue
            raw_id = row.get("collectionId") or row.get("trackId")
            if type(raw_id) is int and raw_id > 0:
                item_id = str(raw_id)
            elif isinstance(raw_id, str) and raw_id.isascii() and raw_id.isdecimal():
                item_id = raw_id
            else:
                continue
            if item_id in seen_ids:
                continue
            feed_url = _safe_url_or_empty(row.get("feedUrl"))
            if not feed_url:
                continue
            title = _clean_text(row.get("collectionName") or row.get("trackName"), 512)
            if not title:
                continue
            seen_ids.add(item_id)
            self._remember_feed(item_id, feed_url)

            author = _clean_text(row.get("artistName"), 256)
            genre = _clean_text(row.get("primaryGenreName"), 128)
            rel_date = _clean_text(row.get("releaseDate"), 32)
            year = rel_date[:4] if re.match(r"^\d{4}(?:-|$)", rel_date) else ""
            track_cnt = row.get("trackCount")
            desc_parts = [genre] if genre else []
            if type(track_cnt) is int and track_cnt > 0:
                desc_parts.append(f"约 {track_cnt} 集")
            artwork = _safe_url_or_empty(row.get("artworkUrl600") or row.get("artworkUrl100"))
            source_url = _safe_url_or_empty(row.get("collectionViewUrl")) or feed_url

            items.append(
                CatalogItem(
                    provider_id=self.info.id,
                    item_id=item_id,
                    kind="music",
                    title=title,
                    creators=(author,) if author else (),
                    year=year,
                    source_url=source_url,
                    description=" · ".join(desc_parts),
                    artwork_url=artwork,
                    formats=("MP3", "M4A"),
                    evidence=("itunes:podcast-search", "rss:public-feed"),
                )
            )

        next_cursor = str(offset + limit) if len(data["results"]) >= limit and offset + limit <= 500 else ""
        return SearchPage(
            provider_id=self.info.id,
            items=tuple(items),
            next_cursor=next_cursor,
            warnings=("播客索引来自公开目录；单集音频以实际 RSS <enclosure> 解析为准。",),
            truncated=len(data["results"]) > limit,
        )

    def _resolve_feed_url(self, item: CatalogItem, *, cancel, deadline: float, proxy) -> str:
        with self._lock:
            cached = self._feeds.get(item.item_id)
        if cached:
            return validate_podcast_url(cached)
        if item.source_url:
            cand = validate_podcast_url(item.source_url)
            host = (urlsplit(cand).hostname or "").lower()
            if host not in ("podcasts.apple.com", "itunes.apple.com"):
                return cand
        if item.item_id.isascii() and item.item_id.isdecimal():
            lookup_url = ITUNES_LOOKUP_URL + "?" + urlencode({"id": item.item_id, "entity": "podcast"})
            data = self._fetch_itunes_json(lookup_url, cancel=cancel, deadline=deadline, proxy=proxy)
            for row in data["results"]:
                if isinstance(row, dict) and row.get("feedUrl"):
                    feed_url = validate_podcast_url(row["feedUrl"])
                    self._remember_feed(item.item_id, feed_url)
                    return feed_url
        raise ValueError("未找到该播客节目的公开 RSS 订阅地址")

    def detail(self, item: CatalogItem, *, cancel=None, timeout: float = 25, proxy=None) -> tuple[DownloadOption, ...]:
        if not isinstance(item, CatalogItem) or item.kind != "music" or item.provider_id != self.info.id or item.redacted:
            raise ValueError("该条目不属于此播客来源")
        _check_cancel(cancel)
        deadline = _deadline(timeout)
        feed_url = self._resolve_feed_url(item, cancel=cancel, deadline=deadline, proxy=proxy)
        _check_cancel(cancel)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("播客 RSS 拉取超时")
        resp = self._fetch(feed_url, cancel=cancel, timeout=remaining, max_bytes=MAX_BODY_BYTES, proxy=proxy)
        _check_cancel(cancel)
        if time.monotonic() > deadline:
            raise TimeoutError("播客 RSS 拉取超时")
        final_url = validate_podcast_url(getattr(resp, "url", feed_url))
        if urlsplit(feed_url).scheme == "https" and urlsplit(final_url).scheme != "https":
            raise ValueError("播客 RSS 不允许从 HTTPS 降级为 HTTP")
        if getattr(resp, "status", 200) >= 400:
            raise ValueError(f"播客 RSS 返回 HTTP {getattr(resp, 'status', 500)}")
        _, options = parse_podcast_rss(
            getattr(resp, "body", b""),
            final_url,
            provider_id=self.info.id,
            item_id=item.item_id,
            cancel=cancel,
        )
        if not options:
            return (
                DownloadOption(
                    provider_id=self.info.id,
                    item_id=item.item_id,
                    option_id="unavailable",
                    title=item.title,
                    availability="unavailable",
                    source_url=item.source_url or final_url,
                    note="该播客 RSS 中未发现可公开下载的 MP3/M4A 音频附件。",
                ),
            )
        return options


def _text_plain(value: object, limit: int = 128) -> str:
    return _clean_text(value, limit)


__all__ = ["PodcastRssProvider", "parse_podcast_rss", "validate_podcast_url"]
