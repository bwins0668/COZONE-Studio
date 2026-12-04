"""Public SSRF-safe Podcast RSS 2.0 / Atom and Xiaoyuzhou (小宇宙) episode parser for COZONE Music."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import html
import json
import re
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
import urllib.request
import xml.etree.ElementTree as ET
import zlib

from .aggregation_http import fetch_document
from .live_catalog import PublicHTTPURLError, validate_public_http_url

MAX_PODCAST_BYTES = 4 * 1024 * 1024
MAX_PODCAST_STREAM_PREFIX_BYTES = 2 * 1024 * 1024
MAX_PODCAST_EPISODES = 500
_MAX_REDIRECT_HOPS = 5
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) COZONE-Podcast/1.0"

_ATOM_NS = "http://www.w3.org/2005/Atom"
_ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
_MEDIA_NS = "http://search.yahoo.com/mrss/"

# Live-verified public RSS podcast directory (primary + canonical HTTPS feeds).
BUILTIN_PODCAST_FEEDS: tuple[dict[str, str], ...] = (
    {
        "id": "pod-kernelpanic",
        "title": "内核恐慌 Kernel Panic",
        "rss_url": "https://pan.icu/feed",
        "category": "tech",
    },
    {
        "id": "pod-crazycapital",
        "title": "疯投圈",
        "rss_url": "https://crazy.capital/feed",
        "category": "business",
    },
    {
        "id": "pod-storyfm",
        "title": "故事FM",
        "rss_url": "https://feeds.storyfm.cn/storyfm.xml",
        "backup_url": "https://storyfm.cn/feed/episodes",
        "category": "story",
    },
    {
        "id": "pod-etw",
        "title": "声东击西",
        "rss_url": "https://feeds.fireside.fm/shengdongjixi/rss",
        "backup_url": "https://etw.fm/rss",
        "category": "culture",
    },
    {
        "id": "pod-jjld",
        "title": "津津乐道",
        "rss_url": "https://feeds.jjldbk.com/all.xml",
        "category": "tech",
    },
    {
        "id": "pod-anywayfm",
        "title": "Anyway.FM 设计杂谈",
        "rss_url": "https://anyway.fm/rss.xml",
        "category": "design",
    },
    {
        "id": "pod-pythonhunter",
        "title": "捕蛇者说 Python Hunter",
        "rss_url": "https://pythonhunter.org/feed/audio.xml",
        "backup_url": "https://pythonhunter.org/episodes/feed.xml",
        "category": "tech",
    },
    {
        "id": "pod-teahour",
        "title": "Teahour 科技访谈",
        "rss_url": "https://feeds.fireside.fm/teahour/rss",
        "category": "tech",
    },
    {
        "id": "pod-bbc-global",
        "title": "BBC Global News Podcast",
        "rss_url": "https://podcasts.files.bbci.co.uk/p02nq0gn.rss",
        "category": "news",
    },
    {
        "id": "pod-bbc-6min",
        "title": "BBC 6 Minute English",
        "rss_url": "https://podcasts.files.bbci.co.uk/p02pc9tn.rss",
        "category": "english",
    },
    {
        "id": "pod-npr-planetmoney",
        "title": "NPR Planet Money",
        "rss_url": "https://feeds.npr.org/510289/podcast.xml",
        "category": "economy",
    },
    {
        "id": "pod-freakonomics",
        "title": "Freakonomics Radio",
        "rss_url": "https://feeds.simplecast.com/Y8lFbOT4",
        "category": "economy",
    },
)

PODCAST_FEED_MIRRORS: dict[str, tuple[str, ...]] = {
    "https://storyfm.cn/feed/episodes": (
        "https://feeds.storyfm.cn/storyfm.xml",
        "https://storyfm.cn/feed/episodes",
    ),
    "https://feeds.storyfm.cn/storyfm.xml": (
        "https://feeds.storyfm.cn/storyfm.xml",
        "https://storyfm.cn/feed/episodes",
    ),
    "https://etw.fm/rss": (
        "https://feeds.fireside.fm/shengdongjixi/rss",
        "https://etw.fm/rss",
    ),
    "https://feeds.fireside.fm/shengdongjixi/rss": (
        "https://feeds.fireside.fm/shengdongjixi/rss",
        "https://etw.fm/rss",
    ),
    "https://pythonhunter.org/episodes/feed.xml": (
        "https://pythonhunter.org/feed/audio.xml",
        "https://pythonhunter.org/episodes/feed.xml",
    ),
    "https://pythonhunter.org/feed/audio.xml": (
        "https://pythonhunter.org/feed/audio.xml",
        "https://pythonhunter.org/episodes/feed.xml",
    ),
}


def default_podcast_feeds() -> tuple[dict[str, str], ...]:
    """Return shallow copies of built-in verified public RSS podcast feeds."""
    return tuple(dict(entry) for entry in BUILTIN_PODCAST_FEEDS)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NEXT_DATA_RE = re.compile(
    r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_LD_JSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_META_TAG_RE = re.compile(r"<meta\b([^>]+)>", re.IGNORECASE)
_META_ATTR_RE = re.compile(r'([a-zA-Z0-9_:-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_DUR_HMS_RE = re.compile(r"^\s*(\d+):(\d{1,2})(?::(\d{1,2}))?\s*$")
_DUR_TEXT_RE = re.compile(
    r"(?:(\d+)\s*h(?:ours?|r)?)?\s*(?:(\d+)\s*m(?:in(?:utes?)?)?)?\s*(?:(\d+)\s*s(?:ec(?:onds?)?)?)?",
    re.IGNORECASE,
)


class PodcastParseError(ValueError):
    """Raised when a Podcast RSS feed or Xiaoyuzhou episode page cannot be parsed safely."""


@dataclass(frozen=True)
class PodcastEpisode:
    title: str
    podcast_name: str
    cover_url: str = ""
    audio_url: str = ""
    duration_sec: int = 0
    summary: str = ""
    pub_date: str = ""
    source_url: str = ""
    episode_id: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> "PodcastEpisode":
        allowed = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in value.items() if k in allowed})


def _clean_text(value: object, limit: int = 1000) -> str:
    raw = str(value or "")
    if "<" in raw and ">" in raw:
        raw = _HTML_TAG_RE.sub(" ", raw)
    raw = html.unescape(raw)
    cleaned = " ".join(raw.replace("\xa0", " ").split())
    return cleaned[:limit]


def _safe_public_url(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return validate_public_http_url(text, resolve_dns=False)
    except PublicHTTPURLError:
        return ""


def _parse_duration_sec(value: object) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(round(value)))
    text = str(value).strip()
    if not text:
        return 0
    if text.isdigit():
        return max(0, int(text))
    try:
        return max(0, int(round(float(text))))
    except ValueError:
        pass
    m = _DUR_HMS_RE.match(text)
    if m:
        first, second, third = int(m.group(1)), int(m.group(2)), m.group(3)
        if third is not None:
            return first * 3600 + second * 60 + int(third)
        return first * 60 + second
    m2 = _DUR_TEXT_RE.fullmatch(text)
    if m2 and any(m2.groups()):
        h = int(m2.group(1) or 0)
        mins = int(m2.group(2) or 0)
        s = int(m2.group(3) or 0)
        return h * 3600 + mins * 60 + s
    return 0


def _decode_payload(raw: bytes | str) -> str:
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, (bytes, bytearray)):
        raise PodcastParseError("无效的播客数据内容")
    data = bytes(raw[:MAX_PODCAST_BYTES])
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        if exc.start >= max(0, len(data) - 4):
            return data[: exc.start].decode("utf-8-sig", errors="ignore")
        return data.decode("gb18030", errors="replace")


def _child_text(elem: ET.Element, *tags: str) -> str:
    for tag in tags:
        node = elem.find(tag)
        if node is not None and node.text and node.text.strip():
            return node.text.strip()
    return ""


def _extract_image_url(elem: ET.Element) -> str:
    for tag in (
        f"{{{_ITUNES_NS}}}image",
        f"{{{_MEDIA_NS}}}thumbnail",
        "image",
        f"{{{_ATOM_NS}}}logo",
        f"{{{_ATOM_NS}}}icon",
    ):
        node = elem.find(tag)
        if node is None:
            continue
        href = node.attrib.get("href") or node.attrib.get("url")
        if href:
            safe = _safe_public_url(href)
            if safe:
                return safe
        url_child = node.find("url")
        if url_child is not None and url_child.text:
            safe = _safe_public_url(url_child.text)
            if safe:
                return safe
        if node.text and node.text.strip():
            safe = _safe_public_url(node.text.strip())
            if safe:
                return safe
    return ""


def _extract_enclosure_url(item: ET.Element) -> str:
    enc = item.find("enclosure")
    if enc is not None:
        safe = _safe_public_url(enc.attrib.get("url"))
        if safe:
            return safe
    for media in item.findall(f"{{{_MEDIA_NS}}}content"):
        safe = _safe_public_url(media.attrib.get("url"))
        if safe:
            return safe
    for link in item.findall(f"{{{_ATOM_NS}}}link") + item.findall("link"):
        rel = (link.attrib.get("rel") or "").strip().lower()
        ltype = (link.attrib.get("type") or "").strip().lower()
        href = link.attrib.get("href") or ""
        if href and (rel == "enclosure" or ltype.startswith("audio/")):
            safe = _safe_public_url(href)
            if safe:
                return safe
    return ""


def _extract_item_link(item: ET.Element) -> str:
    direct = _safe_public_url(_child_text(item, "link"))
    if direct:
        return direct
    for link in item.findall(f"{{{_ATOM_NS}}}link") + item.findall("link"):
        rel = (link.attrib.get("rel") or "alternate").strip().lower()
        href = link.attrib.get("href") or ""
        if href and rel in ("alternate", ""):
            safe = _safe_public_url(href)
            if safe:
                return safe
    return ""


def parse_podcast_rss(xml_bytes: bytes | str, source_url: str = "") -> tuple[PodcastEpisode, ...]:
    """Parse an RSS 2.0 / Atom / iTunes podcast XML feed into SSRF-safe PodcastEpisode entries."""
    text = _decode_payload(xml_bytes).strip()
    if not text:
        raise PodcastParseError("播客 RSS 内容为空")
    if "<!ENTITY" in text.upper() or "<!DOCTYPE" in text.upper():
        raise PodcastParseError("不允许包含外部实体声明的 XML")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise PodcastParseError(f"播客 RSS 解析失败：{exc}") from None

    channel = root.find("channel")
    if channel is None:
        channel = root

    podcast_name = _clean_text(
        _child_text(channel, "title", f"{{{_ATOM_NS}}}title", f"{{{_ITUNES_NS}}}author") or "未命名播客",
        200,
    )
    channel_cover = _extract_image_url(channel)
    safe_source = _safe_public_url(source_url)

    raw_items = channel.findall("item") or channel.findall(f"{{{_ATOM_NS}}}entry") or channel.findall("entry")
    episodes: list[PodcastEpisode] = []
    seen_audio: set[str] = set()
    for item in raw_items:
        if len(episodes) >= MAX_PODCAST_EPISODES:
            break
        audio_url = _extract_enclosure_url(item)
        if not audio_url or audio_url in seen_audio:
            continue
        seen_audio.add(audio_url)
        title = _clean_text(_child_text(item, "title", f"{{{_ATOM_NS}}}title") or "未命名单集", 256)
        cover_url = _extract_image_url(item) or channel_cover
        duration_sec = _parse_duration_sec(
            _child_text(item, f"{{{_ITUNES_NS}}}duration", "duration")
        )
        summary = _clean_text(
            _child_text(
                item,
                f"{{{_ITUNES_NS}}}summary",
                "description",
                f"{{{_ITUNES_NS}}}subtitle",
                f"{{{_ATOM_NS}}}summary",
                f"{{{_ATOM_NS}}}content",
            ),
            1200,
        )
        pub_date = _clean_text(
            _child_text(item, "pubDate", f"{{{_ATOM_NS}}}published", f"{{{_ATOM_NS}}}updated"),
            80,
        )
        ep_link = _extract_item_link(item) or safe_source
        guid = _clean_text(_child_text(item, "guid", f"{{{_ATOM_NS}}}id"), 128)
        if not guid:
            guid = "pod-" + hashlib.sha256(audio_url.encode("utf-8")).hexdigest()[:16]
        episodes.append(
            PodcastEpisode(
                title=title,
                podcast_name=podcast_name,
                cover_url=cover_url,
                audio_url=audio_url,
                duration_sec=duration_sec,
                summary=summary,
                pub_date=pub_date,
                source_url=ep_link,
                episode_id=guid,
            )
        )

    if not episodes:
        raise PodcastParseError("未在 RSS 中解析到有效的公开音频单集")
    return tuple(episodes)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _close_truncated_rss_xml(prefix_text: str) -> str:
    """Close a bounded prefix of a multi-megabyte RSS/Atom feed cleanly at the last complete item."""
    lower = prefix_text.lower()
    last_item = lower.rfind("</item>")
    if last_item >= 0:
        cut = prefix_text[: last_item + len("</item>")]
        if "<channel" in lower[:last_item]:
            return cut + "</channel></rss>"
        return cut + "</rss>"
    last_entry = lower.rfind("</entry>")
    if last_entry >= 0:
        return prefix_text[: last_entry + len("</entry>")] + "</feed>"
    return prefix_text


def _stream_public_rss_prefix(url: str, *, timeout: int = 12, max_decompressed: int = MAX_PODCAST_STREAM_PREFIX_BYTES) -> str:
    """SSRF-validated bounded streaming reader for multi-megabyte podcast RSS feeds (>4 MB)."""
    cur_url = validate_public_http_url(url, resolve_dns=True)
    opener = urllib.request.build_opener(_NoRedirectHandler())
    for hop in range(_MAX_REDIRECT_HOPS + 1):
        req = urllib.request.Request(
            cur_url,
            headers={
                "User-Agent": _USER_AGENT,
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
                "Accept-Encoding": "gzip, deflate",
            },
        )
        try:
            with opener.open(req, timeout=max(2.0, min(float(timeout), 12.0))) as resp:
                encoding = str(resp.headers.get("Content-Encoding") or "").strip().lower()
                decomp = None
                if encoding == "gzip":
                    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                elif encoding == "deflate":
                    decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                chunks: list[bytes] = []
                total = 0
                truncated = False
                while total < max_decompressed:
                    raw_chunk = resp.read(32768)
                    if not raw_chunk:
                        break
                    if decomp is not None:
                        remaining = max_decompressed - total
                        piece = decomp.decompress(raw_chunk, remaining)
                    else:
                        piece = raw_chunk[: max_decompressed - total]
                    if piece:
                        chunks.append(piece)
                        total += len(piece)
                    if total >= max_decompressed:
                        truncated = True
                        break
                if not truncated and decomp is not None and not decomp.eof:
                    try:
                        tail = decomp.flush()
                        if tail:
                            keep = tail[: max(0, max_decompressed - total)]
                            chunks.append(keep)
                            if len(tail) > len(keep):
                                truncated = True
                    except zlib.error:
                        truncated = True
                data = b"".join(chunks)
                text = _decode_payload(data)
                return _close_truncated_rss_xml(text) if truncated else text
        except HTTPError as exc:
            if exc.code in _REDIRECT_CODES and exc.headers:
                loc = str(exc.headers.get("Location") or "").strip()
                try:
                    exc.close()
                except Exception:
                    pass
                if not loc or hop >= _MAX_REDIRECT_HOPS:
                    raise PodcastParseError("播客 RSS 重定向次数过多或目标缺失") from None
                next_raw = urljoin(cur_url, loc)
                if urlsplit(cur_url).scheme == "https" and urlsplit(next_raw).scheme != "https":
                    raise PodcastParseError("播客 RSS 不允许从 HTTPS 降级为 HTTP") from None
                cur_url = validate_public_http_url(next_raw, resolve_dns=True)
                continue
            raise PodcastParseError(f"播客页面返回 HTTP {exc.code}") from None
        except PublicHTTPURLError as exc:
            raise exc
        except PodcastParseError:
            raise
        except Exception as exc:
            raise PodcastParseError(f"播客页面请求失败（{type(exc).__name__}）") from None
    raise PodcastParseError("播客 RSS 重定向次数超过上限")


def _fetch_text_via(url: str, *, fetcher=None, timeout: int = 15, allow_stream_prefix: bool = False) -> str:
    target = validate_public_http_url(url, resolve_dns=(fetcher is None))
    if fetcher is not None:
        res = fetcher(target)
        if isinstance(res, (bytes, bytearray, str)):
            return _decode_payload(res)
        if hasattr(res, "body"):
            return _decode_payload(getattr(res, "body") or b"")
        if hasattr(res, "text"):
            return str(getattr(res, "text") or "")
        raise PodcastParseError("自定义 fetcher 返回了不支持的数据类型")
    bounded_timeout = max(2, min(int(timeout or 15), 12))
    try:
        response = fetch_document(
            target,
            timeout=bounded_timeout,
            max_bytes=MAX_PODCAST_BYTES,
            user_agent=_USER_AGENT,
        )
    except Exception as exc:
        err_txt = str(exc)
        if allow_stream_prefix and any(tok in err_txt for tok in ("超过上限", "过大", "请求槽已满")):
            return _stream_public_rss_prefix(target, timeout=bounded_timeout)
        raise PodcastParseError(f"播客页面请求失败（{type(exc).__name__}）") from None
    if getattr(response, "status", 0) != 200:
        raise PodcastParseError(f"播客页面返回 HTTP {getattr(response, 'status', '错误')}")
    return _decode_payload(getattr(response, "body", b"") or b"")


def _candidate_rss_urls(url: str, *, use_mirrors: bool) -> tuple[str, ...]:
    clean = str(url or "").strip()
    if not use_mirrors or not clean:
        return (clean,)
    mirrors = PODCAST_FEED_MIRRORS.get(clean)
    if mirrors:
        return mirrors
    return (clean,)


def fetch_podcast_rss(url: str, *, fetcher=None, timeout: int = 15) -> tuple[PodcastEpisode, ...]:
    """Fetch a public Podcast RSS URL (with canonical mirror & >4MB stream fallback) and parse episodes."""
    candidates = _candidate_rss_urls(url, use_mirrors=(fetcher is None))
    last_err: Exception | None = None
    for cand in candidates:
        try:
            xml_text = _fetch_text_via(
                cand,
                fetcher=fetcher,
                timeout=timeout,
                allow_stream_prefix=(fetcher is None),
            )
            return parse_podcast_rss(xml_text, source_url=cand)
        except PublicHTTPURLError:
            raise
        except Exception as exc:
            last_err = exc
            continue
    if last_err is not None:
        raise last_err
    raise PodcastParseError("播客 RSS 地址为空")


def _parse_meta_tags(html_text: str) -> dict[str, str]:
    meta: dict[str, str] = {}
    for match in _META_TAG_RE.finditer(html_text):
        attrs = {}
        for am in _META_ATTR_RE.finditer(match.group(1)):
            key = am.group(1).lower()
            val = am.group(2) if am.group(2) is not None else (am.group(3) or "")
            attrs[key] = val
        name = (attrs.get("property") or attrs.get("name") or "").strip().lower()
        content = attrs.get("content", "").strip()
        if name and content and name not in meta:
            meta[name] = content
    return meta


def _extract_from_next_data(html_text: str) -> dict | None:
    m = _NEXT_DATA_RE.search(html_text)
    if not m:
        return None
    try:
        payload = json.loads(m.group(1).strip())
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    props = payload.get("props")
    page_props = props.get("pageProps") if isinstance(props, dict) else None
    if not isinstance(page_props, dict):
        return None
    ep = page_props.get("episode")
    if isinstance(ep, dict):
        return ep
    return None


def _extract_from_ld_json(html_text: str) -> dict | None:
    for m in _LD_JSON_RE.finditer(html_text):
        try:
            payload = json.loads(m.group(1).strip())
        except (ValueError, TypeError):
            continue
        candidates = payload if isinstance(payload, list) else [payload]
        for obj in candidates:
            if not isinstance(obj, dict):
                continue
            kind = str(obj.get("@type") or "").lower()
            if "episode" in kind or "audio" in kind or obj.get("associatedMedia") or obj.get("contentUrl"):
                return obj
    return None


def resolve_xiaoyuzhou_episode(url: str, *, fetcher=None, timeout: int = 15) -> PodcastEpisode:
    """Resolve a Xiaoyuzhou (xiaoyuzhoufm.com) episode page into a public SSRF-safe PodcastEpisode."""
    target = validate_public_http_url(url, resolve_dns=(fetcher is None))
    html_text = _fetch_text_via(target, fetcher=fetcher, timeout=timeout)
    if not html_text.strip():
        raise PodcastParseError("小宇宙页面内容为空")

    title = ""
    podcast_name = ""
    cover_url = ""
    audio_url = ""
    duration_sec = 0
    summary = ""
    pub_date = ""
    episode_id = ""

    # Strategy 1: Next.js __NEXT_DATA__ JSON (standard Xiaoyuzhou SSR payload)
    ep = _extract_from_next_data(html_text)
    if ep:
        title = _clean_text(ep.get("title"), 256)
        podcast = ep.get("podcast") if isinstance(ep.get("podcast"), dict) else {}
        podcast_name = _clean_text(podcast.get("title") or ep.get("podcastTitle"), 200)
        img = ep.get("image") if isinstance(ep.get("image"), dict) else {}
        pod_img = podcast.get("image") if isinstance(podcast.get("image"), dict) else {}
        cover_url = _safe_public_url(
            img.get("picUrl")
            or img.get("largePicUrl")
            or pod_img.get("picUrl")
            or pod_img.get("largePicUrl")
        )
        enclosure = ep.get("enclosure") if isinstance(ep.get("enclosure"), dict) else {}
        media = ep.get("media") if isinstance(ep.get("media"), dict) else {}
        media_src = media.get("source") if isinstance(media.get("source"), dict) else {}
        audio_url = _safe_public_url(
            enclosure.get("url")
            or media_src.get("url")
            or ep.get("mediaUrl")
            or ep.get("audioUrl")
        )
        duration_sec = _parse_duration_sec(ep.get("duration"))
        summary = _clean_text(ep.get("shownotes") or ep.get("description"), 1200)
        pub_date = _clean_text(ep.get("pubDate"), 80)
        episode_id = _clean_text(ep.get("eid") or ep.get("id"), 128)

    # Strategy 2: JSON-LD structured data
    if not audio_url or not title:
        ld = _extract_from_ld_json(html_text)
        if ld:
            title = title or _clean_text(ld.get("name") or ld.get("headline"), 256)
            part_of = ld.get("partOfSeries") if isinstance(ld.get("partOfSeries"), dict) else {}
            podcast_name = podcast_name or _clean_text(part_of.get("name"), 200)
            assoc = ld.get("associatedMedia") if isinstance(ld.get("associatedMedia"), dict) else {}
            audio_url = audio_url or _safe_public_url(assoc.get("contentUrl") or ld.get("contentUrl"))
            cover_url = cover_url or _safe_public_url(ld.get("image") if isinstance(ld.get("image"), str) else "")
            duration_sec = duration_sec or _parse_duration_sec(ld.get("duration") or ld.get("timeRequired"))
            summary = summary or _clean_text(ld.get("description"), 1200)
            pub_date = pub_date or _clean_text(ld.get("datePublished"), 80)

    # Strategy 3: OpenGraph / meta tags
    meta = _parse_meta_tags(html_text)
    if not title:
        og_title = _clean_text(meta.get("og:title") or "", 256)
        if not og_title:
            tm = _TITLE_TAG_RE.search(html_text)
            og_title = _clean_text(tm.group(1) if tm else "", 256)
        title = og_title
    if not podcast_name:
        podcast_name = _clean_text(
            meta.get("og:site_name") or meta.get("music:musician") or "小宇宙播客",
            200,
        )
    if not cover_url:
        cover_url = _safe_public_url(meta.get("og:image") or meta.get("twitter:image"))
    if not audio_url:
        audio_url = _safe_public_url(
            meta.get("og:audio") or meta.get("og:audio:secure_url") or meta.get("og:audio:url")
        )
    if not summary:
        summary = _clean_text(meta.get("og:description") or meta.get("description"), 1200)

    if not audio_url:
        raise PodcastParseError("未在小宇宙页面中找到有效的公开音频流地址")

    if not episode_id:
        episode_id = "xyz-" + hashlib.sha256(audio_url.encode("utf-8")).hexdigest()[:16]

    return PodcastEpisode(
        title=title or "未命名单集",
        podcast_name=podcast_name or "小宇宙播客",
        cover_url=cover_url,
        audio_url=audio_url,
        duration_sec=duration_sec,
        summary=summary,
        pub_date=pub_date,
        source_url=target,
        episode_id=episode_id,
    )


def fetch_xiaoyuzhou_episode(url: str, *, fetcher=None, timeout: int = 15) -> PodcastEpisode:
    """Compatibility alias used by MusicHubPage for Xiaoyuzhou single-episode resolution."""
    return resolve_xiaoyuzhou_episode(url, fetcher=fetcher, timeout=timeout)


__all__ = [
    "BUILTIN_PODCAST_FEEDS",
    "MAX_PODCAST_BYTES",
    "MAX_PODCAST_EPISODES",
    "MAX_PODCAST_STREAM_PREFIX_BYTES",
    "PODCAST_FEED_MIRRORS",
    "PodcastEpisode",
    "PodcastParseError",
    "default_podcast_feeds",
    "fetch_podcast_rss",
    "fetch_xiaoyuzhou_episode",
    "parse_podcast_rss",
    "resolve_xiaoyuzhou_episode",
]
