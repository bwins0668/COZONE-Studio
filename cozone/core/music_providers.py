"""Anonymous public-audio catalogues; metadata is never a verified audio payload.

Constructors are inert. All requests use the existing guarded metadata transport,
or an explicitly injected fixture fetcher. No source script, account or Cookie is
loaded here. Internet Archive entries can be collections, so file names and
recording grouping remain visible instead of treating an album as one track.
"""

from __future__ import annotations

import base64
from collections import Counter
import hashlib
from html.parser import HTMLParser
import json
import math
from pathlib import PurePosixPath
import re
from urllib.parse import quote, unquote, urlencode, urlsplit

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .audio_quality import AudioQuality
from .media_transport import MediaCancelled

MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_LIMIT = 50
MAX_CURSOR_BYTES = 2048
MAX_FILES = 1024
MAX_OPTIONS = 256
_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}\Z")
_CONTINUE_KEYS = frozenset(("continue", "gsroffset", "iicontinue"))
_AUDIO_EXTENSIONS = frozenset(
    (
        ".flac",
        ".wav",
        ".wave",
        ".mp3",
        ".m4a",
        ".alac",
        ".aac",
        ".ogg",
        ".oga",
        ".opus",
        ".aif",
        ".aiff",
        ".weba",
    )
)


class MusicProviderError(ValueError):
    """A bounded catalogue/metadata failure, rather than an empty success."""


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        elif tag in ("br", "p", "div", "li"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1
        self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _text(value, limit=1024):
    if isinstance(value, (list, tuple)):
        value = next((part for part in value if isinstance(part, str)), "")
    if not isinstance(value, str):
        return ""
    parser = _PlainText()
    try:
        parser.feed(value[:16384])
        value = "".join(parser.parts)
    except (ValueError, RecursionError):
        value = ""
    value = "".join(char for char in value if ord(char) >= 32 or char in "\n\r\t")
    # Even entity-escaped input must not become Qt's automatically detected HTML.
    value = value.encode("utf-8", errors="replace").decode("utf-8")
    plain = " ".join(value.replace("<", "‹").replace(">", "›").split())
    return plain.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def _strings(value, limit=16, *, text_limit=512):
    source = value if isinstance(value, list) else [value]
    return tuple(dict.fromkeys(text for part in source[:limit] if (text := _text(part, text_limit))))


def _integer(value, *, minimum=0, maximum=10**15):
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 16:
        value = int(value)
    if type(value) is int and minimum <= value <= maximum:
        return value
    return None


def _duration(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        value = float(value)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and 0 < value <= 604800 else None


def _url(value, *, hosts=None):
    if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 33 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        return ""
    if len(value.encode("utf-8")) > 8192:
        return ""
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
        ):
            return ""
        if hosts is not None and parsed.hostname.lower() not in hosts:
            return ""
    except ValueError:
        return ""
    return value.partition("#")[0]


def _check_cancel(cancel):
    if cancel is not None:
        if not callable(cancel):
            raise MusicProviderError("取消标记无效")
        if cancel():
            raise MediaCancelled("音乐检索已取消")


def _query_limit(query, limit):
    if not isinstance(query, str) or len(query) > 512 or any(ord(c) < 32 and not c.isspace() for c in query):
        raise MusicProviderError("请输入有效的音乐关键词（最多512字符）")
    query = " ".join(query.split())
    if not query:
        raise MusicProviderError("请输入音乐关键词")
    if type(limit) is not int or limit < 1:
        raise MusicProviderError("音乐检索数量无效")
    return query, min(limit, MAX_LIMIT)


def _fingerprint(query, limit):
    return hashlib.sha256(query.encode("utf-8")).hexdigest()[:16] + ":" + str(limit)


def _encode_cursor(query, limit, data):
    raw = json.dumps({"q": _fingerprint(query, limit), "c": data}, separators=(",", ":"), ensure_ascii=True)
    cursor = base64.urlsafe_b64encode(raw.encode("ascii")).decode("ascii").rstrip("=")
    if len(cursor) > MAX_CURSOR_BYTES:
        raise MusicProviderError("来源分页信息超出上限")
    return cursor


def _decode_cursor(cursor, query, limit):
    if not cursor:
        return None
    if not isinstance(cursor, str) or len(cursor) > MAX_CURSOR_BYTES or not re.fullmatch(r"[A-Za-z0-9_-]+", cursor):
        raise MusicProviderError("音乐分页信息无效，请重新搜索")
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        result = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise MusicProviderError("音乐分页信息无效，请重新搜索") from error
    if not isinstance(result, dict) or set(result) != {"q", "c"} or result["q"] != _fingerprint(query, limit):
        raise MusicProviderError("分页不属于本次音乐检索，请重新搜索")
    return result["c"]


def _validate_tree(value):
    pending = [(value, 0)]
    count = 0
    while pending:
        row, depth = pending.pop()
        count += 1
        if count > 100000 or depth > 24:
            raise MusicProviderError("来源元数据过于复杂")
        if isinstance(row, dict):
            if len(row) > 10000:
                raise MusicProviderError("来源元数据字段过多")
            pending.extend((child, depth + 1) for child in row.values())
        elif isinstance(row, list):
            if len(row) > 10000:
                raise MusicProviderError("来源元数据条目过多")
            pending.extend((child, depth + 1) for child in row)


def _json_pairs(pairs):
    value = {}
    for key, data in pairs:
        if key in value:
            raise ValueError("duplicate metadata key")
        value[key] = data
    return value


def _reject_constant(_value):
    raise ValueError("non-finite JSON constant")


def _metadata_quality(format_name="", mime="", metadata=()):
    label = _text(format_name, 64)
    normalized = label.casefold()
    mime = str(mime).partition(";")[0].lower().strip()
    codec, container, lossless = "", "", None
    if re.fullmatch(r"(?:[0-9]{1,2}[- ]?bit )?flac(?: \([0-9]{1,2}[- ]?bit\))?", normalized) or mime in (
        "audio/flac",
        "audio/x-flac",
    ):
        codec, container, lossless = "flac", "flac", True
    elif normalized in ("alac", "apple lossless", "apple lossless audio", "apple lossless audio codec"):
        codec, container, lossless = "alac", "m4a", True
    elif "mp3" in normalized or mime in ("audio/mpeg", "audio/mp3"):
        codec, container, lossless = "mp3", "mp3", False
    elif normalized == "opus" or mime == "audio/opus":
        codec, container, lossless = "opus", "ogg", False
    elif "vorbis" in normalized:
        codec, container, lossless = "vorbis", "ogg", False
    elif normalized in ("aac", "advanced audio coding") or mime in ("audio/aac", "audio/aacp"):
        codec, container, lossless = "aac", "aac", False
    elif normalized in ("wave", "wav", "waveform audio") or mime in ("audio/wav", "audio/x-wav"):
        container = "wav"
    elif normalized in ("aiff", "aif") or mime == "audio/aiff":
        container = "aiff"
    elif normalized in ("mpeg4 audio", "mpeg-4 audio", "mpeg4audio", "m4a") or mime in ("audio/mp4", "audio/x-m4a"):
        container = "m4a"
    elif mime in ("audio/ogg", "application/ogg"):
        container = "ogg"
    values = {}
    if isinstance(metadata, dict):
        metadata = [{"name": key, "value": value} for key, value in metadata.items()]
    if isinstance(metadata, list):
        for field in metadata[:256]:
            if isinstance(field, dict) and isinstance(field.get("name"), str):
                values[field["name"].lower().replace("_", "")] = field.get("value")

    def number(names, maximum):
        for name in names:
            value = _integer(values.get(name), minimum=1, maximum=maximum)
            if value is not None:
                return value
        return None

    return AudioQuality(
        codec=codec,
        container=container,
        lossless=lossless,
        verified=False,
        label=label,
        sample_rate=number(("samplerate", "audiosamplerate"), 768000),
        bit_depth=number(("bitspersample", "bitsperrawsample", "bitdepth"), 64),
        channels=number(("channels", "audiochannels"), 64),
    )


class _Provider:
    def __init__(self, fetch=None, **config):
        unknown = set(config) - {"user_agent"}
        if unknown:
            raise MusicProviderError("该音乐来源包含不支持的配置字段")
        self._user_agent = config.get("user_agent", "")
        if (
            not isinstance(self._user_agent, str)
            or len(self._user_agent) > 256
            or any(ord(c) < 32 or ord(c) > 126 for c in self._user_agent)
        ):
            raise MusicProviderError("来源客户端标识无效")
        if fetch is not None and not callable(fetch):
            raise MusicProviderError("音乐元数据传输服务无效")
        self._fetch = fetch if fetch is not None else fetch_document

    def _json(self, url, *, cancel, timeout, proxy, referer=""):
        _check_cancel(cancel)
        kwargs = dict(cancel=cancel, timeout=timeout, proxy=proxy, referer=referer, max_bytes=MAX_BODY_BYTES)
        if self._user_agent:
            kwargs["user_agent"] = self._user_agent
        response = self._fetch(url, **kwargs)
        _check_cancel(cancel)
        if (
            not _url(getattr(response, "url", ""), hosts={urlsplit(url).hostname})
            or getattr(response, "status", 200) != 200
            or getattr(response, "body_truncated", False)
        ):
            raise MusicProviderError("来源元数据返回不受支持的跳转、状态或截断响应")
        body = getattr(response, "body", None)
        if not isinstance(body, bytes) or len(body) > MAX_BODY_BYTES:
            raise MusicProviderError("来源元数据无效或超过大小上限")
        content_type = str(getattr(response, "content_type", "")).partition(";")[0].strip().lower()
        if content_type and content_type not in (
            "application/json",
            "text/json",
            "application/javascript",
            "text/javascript",
        ):
            raise MusicProviderError("来源没有返回JSON音乐元数据")
        try:
            value = json.loads(body, object_pairs_hook=_json_pairs, parse_constant=_reject_constant)
        except (ValueError, UnicodeError, RecursionError) as error:
            raise MusicProviderError("来源音乐元数据无法解析") from error
        if not isinstance(value, dict):
            raise MusicProviderError("来源音乐元数据结构无效")
        _validate_tree(value)
        if "error" in value:
            raise MusicProviderError("来源返回音乐接口错误，请稍后重试")
        return value


def _commons_pages(value):
    query = value.get("query")
    if query is None and "batchcomplete" in value:
        return []
    if not isinstance(query, dict):
        raise MusicProviderError("Commons音乐结果结构无效")
    pages = query.get("pages", [])
    if isinstance(pages, dict):
        pages = list(pages.values())
    if not isinstance(pages, list):
        raise MusicProviderError("Commons音乐条目结构无效")
    return pages


def _ext(info, name):
    values = info.get("extmetadata")
    field = values.get(name) if isinstance(values, dict) else None
    return _text(field.get("value"), 2048) if isinstance(field, dict) else ""


def _commons_info(page):
    if not isinstance(page, dict) or "missing" in page or "filehidden" in page:
        return None
    infos = page.get("imageinfo")
    info = infos[0] if isinstance(infos, list) and infos and isinstance(infos[0], dict) else None
    if info is None or "filehidden" in info or "suppressed" in info:
        return None
    mime = str(info.get("mime", "")).lower()
    if not (mime.startswith("audio/") or (mime == "application/ogg" and info.get("mediatype") == "AUDIO")):
        return None
    return info


class CommonsMusicProvider(_Provider):
    info = ProviderInfo(
        id="commons_music",
        name="Wikimedia Commons 公开音频",
        kind="music",
        homepage="https://commons.wikimedia.org/",
        description="公开音乐与其他音频；许可和音质按实际条目标示。",
    )

    @staticmethod
    def _params(detail=False):
        return dict(
            action="query",
            format="json",
            formatversion=2,
            prop="imageinfo",
            iilimit=1,
            iiprop="url|size|mime|mediatype|commonmetadata|extmetadata|sha1" + ("|metadata" if detail else ""),
            iiextmetadatafilter="LicenseShortName|LicenseUrl|Artist|Attribution|AttributionRequired|ImageDescription",
            maxlag=5,
        )

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        query, limit = _query_limit(query, limit)
        params = self._params()
        params.update(generator="search", gsrnamespace=6, gsrsearch="filetype:audio " + query, gsrlimit=limit)
        continuation = _decode_cursor(cursor, query, limit)
        if continuation is not None:
            if not self._continuation(continuation):
                raise MusicProviderError("Commons音乐分页信息无效")
            params.update(continuation)
        value = self._json(
            "https://commons.wikimedia.org/w/api.php?" + urlencode(params), cancel=cancel, timeout=timeout, proxy=proxy
        )
        rows, warnings, seen = [], [], set()
        api_warnings = value.get("warnings")
        if isinstance(api_warnings, dict):
            for warning in list(api_warnings.values())[:3]:
                if isinstance(warning, dict):
                    message = _text(warning.get("warnings", warning.get("*", "")), 256)
                    if message:
                        warnings.append("来源说明：" + message)
        pages = _commons_pages(value)
        # Generator output carries an explicit relevance index; page-id/list
        # serialization order is not the search order promised to the user.
        ranked = sorted(
            enumerate(pages[:MAX_LIMIT]),
            key=lambda pair: (
                _integer(pair[1].get("index"), minimum=1, maximum=1000000) or 1000001
                if isinstance(pair[1], dict)
                else 1000001,
                pair[0],
            ),
        )
        for _, page in ranked:
            _check_cancel(cancel)
            item = self._item(page)
            if item is not None and item.item_id not in seen:
                rows.append(item)
                seen.add(item.item_id)
        if len(pages) > limit:
            warnings.append("来源返回条目超过本页上限，已限制展示数量。")
        next_cursor = ""
        truncated = len(pages) > limit or bool(warnings)
        if "continue" in value:
            if self._continuation(value["continue"]):
                next_cursor = _encode_cursor(query, limit, value["continue"])
            else:
                warnings.append("来源返回未支持的分页信息，请重新检索或到来源查看。")
                truncated = True
        return SearchPage(self.info.id, tuple(rows[:limit]), next_cursor, tuple(warnings), truncated)

    @staticmethod
    def _continuation(value):
        if not isinstance(value, dict) or not value or not set(value) <= _CONTINUE_KEYS:
            return False
        for key, data in value.items():
            if key == "gsroffset":
                if _integer(data, maximum=1000000) is None or isinstance(data, str):
                    return False
            elif not isinstance(data, str) or len(data) > 512 or any(ord(c) < 32 for c in data):
                return False
        return True

    def _item(self, page):
        if not isinstance(page, dict):
            return None
        page_id = _integer(page.get("pageid"), minimum=1, maximum=10**12)
        info = _commons_info(page)
        title = _text(page.get("title"), 512)
        if page_id is None or info is None or not title:
            return None
        source_url = "https://commons.wikimedia.org/wiki/" + quote(title, safe=":")
        quality = _metadata_quality(mime=info.get("mime", ""), metadata=info.get("commonmetadata", []))
        license_text = _text(" · ".join(filter(None, (_ext(info, "LicenseShortName"), _ext(info, "LicenseUrl")))), 2048)
        description = _ext(info, "ImageDescription")
        attribution = _ext(info, "Attribution")
        if attribution:
            description = (description + " 署名：" + attribution).strip()
        return CatalogItem(
            self.info.id,
            str(page_id),
            "music",
            title.removeprefix("File:"),
            creators=_strings(_ext(info, "Artist")),
            duration=_duration(info.get("duration")),
            source_url=source_url,
            description=description[:2048],
            license=license_text,
            formats=(quality.container.upper(),) if quality.container else (),
            evidence=("commons:imageinfo", "source:reported_metadata_not_file_verified"),
        )

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        if (
            not isinstance(item, CatalogItem)
            or item.provider_id != self.info.id
            or item.kind != "music"
            or item.redacted
            or not re.fullmatch(r"[1-9][0-9]{0,11}", item.item_id)
        ):
            raise MusicProviderError("选中的Commons音频身份无效，请重新搜索")
        params = self._params(detail=True)
        params["pageids"] = item.item_id
        value = self._json(
            "https://commons.wikimedia.org/w/api.php?" + urlencode(params),
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
            referer=item.source_url,
        )
        pages = _commons_pages(value)
        page = next((row for row in pages if isinstance(row, dict) and str(row.get("pageid")) == item.item_id), None)
        info = _commons_info(page)
        url = _url(info.get("url", ""), hosts={"upload.wikimedia.org"}) if info is not None else ""
        if info is None or not url:
            return (
                DownloadOption(
                    self.info.id,
                    item.item_id,
                    "unavailable",
                    title=item.title,
                    source_url=item.source_url,
                    note="该条目没有公开的原始音频文件地址。",
                ),
            )
        quality = _metadata_quality(
            mime=info.get("mime", ""), metadata=info.get("metadata", info.get("commonmetadata", []))
        )
        digest = info.get("sha1", "")
        option_id = (
            "original:" + digest if isinstance(digest, str) and re.fullmatch(r"[a-z0-9]{8,64}", digest) else "original"
        )
        license_text = _text(
            " · ".join(filter(None, (_ext(info, "LicenseShortName"), _ext(info, "LicenseUrl")))) or item.license, 2048
        )
        return (
            DownloadOption(
                self.info.id,
                item.item_id,
                option_id,
                title=item.title,
                url=url,
                format=quality.container.upper() or str(info.get("mime", "")),
                mime=str(info.get("mime", "")),
                size_bytes=_integer(info.get("size")),
                quality=quality,
                availability="public",
                source_url=item.source_url,
                license=license_text,
                evidence=("commons:imageinfo:original_url", "source:reported_metadata_not_file_verified"),
                note="保存原始文件；音质为来源标称，母带历史未知。",
                recording_id=item.item_id,
            ),
        )


def _flag(value):
    """Access flags use explicit false values; unfamiliar declarations fail closed."""
    if value is False or type(value) is int and value == 0:
        return False
    if value is True or type(value) is int and value == 1:
        return True
    if isinstance(value, str):
        return value.strip().casefold() not in ("false", "0", "no", "off", "none")
    if isinstance(value, list):
        return not value or any(_flag(part) for part in value)
    return True


def _access_block(value):
    return any(
        key in value and _flag(value[key])
        for key in ("is_dark", "nodownload", "access-restricted-item", "access_restricted", "restricted", "private")
    )


def _archive_filename(name):
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 1024
        or "\\" in name
        or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in name)
    ):
        return None
    if len(name.encode("utf-8")) > 1024:
        return None
    parts = name.split("/")
    if any(not part or part in (".", "..") for part in parts):
        return None
    for part in parts:
        decoded = part
        for _ in range(2):
            decoded = unquote(decoded)
            if decoded in (".", "..") or "/" in decoded or "\\" in decoded or any(ord(c) < 32 for c in decoded):
                return None
    if PurePosixPath(name).suffix.lower() not in _AUDIO_EXTENSIONS:
        return None
    return "/".join(quote(part, safe="") for part in parts)


def _recording_id(file, files_by_name):
    """Group only an explicit, bounded derivative chain ending at an original."""
    own = file["name"]
    row, visited = file, set()
    for _ in range(8):
        name = row["name"]
        if name in visited:
            break
        visited.add(name)
        if row.get("source") == "original":
            return "track:" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:32]
        if row.get("source") != "derivative":
            break
        parent = row.get("original")
        if not isinstance(parent, str) or parent not in files_by_name:
            break
        row = files_by_name[parent]
    # Missing/cyclic relationships never merge distinct tracks by title/stem.
    return "track:" + hashlib.sha256(own.encode("utf-8")).hexdigest()[:32]


def _archive_format(file):
    label = _text(file.get("format"), 64)
    if label.casefold().startswith(
        (
            "jpeg",
            "jpg",
            "png",
            "gif",
            "pdf",
            "epub",
            "xml",
            "json",
            "text",
            "bitmap",
            "html",
            "metadata",
            "sqlite",
            "bittorrent",
            "torrent",
            "zip",
            "7z",
        )
    ):
        return None
    extension = PurePosixPath(file["name"]).suffix.lower()
    mime = {
        ".flac": "audio/flac",
        ".wav": "audio/wav",
        ".wave": "audio/wav",
        ".mp3": "audio/mpeg",
        ".m4a": "audio/mp4",
        ".alac": "audio/mp4",
        ".aac": "audio/aac",
        ".ogg": "audio/ogg",
        ".oga": "audio/ogg",
        ".opus": "audio/opus",
        ".aif": "audio/aiff",
        ".aiff": "audio/aiff",
        ".weba": "audio/webm",
    }[extension]
    # A suffix remains a transfer hint, not proof of the embedded encoding.
    quality = _metadata_quality(label, "", file)
    # Archive's descriptive format labels are not admission container names.
    # Preserve them as quality.label while passing an actual supported format.
    container = {".wave": "wav", ".oga": "ogg", ".aif": "aiff"}.get(extension, extension.lstrip("."))
    return container.upper(), mime, quality


_ARCHIVE_AUDIO_FILTER = " OR ".join(
    (
        "format:Flac",
        "format:WAVE",
        'format:"Apple Lossless Audio"',
        'format:"Apple Lossless"',
        "format:ALAC",
        'format:"VBR MP3"',
        'format:"Ogg Vorbis"',
        'format:"MPEG4 Audio"',
        'format:"MPEG-4 Audio"',
        'format:"128Kbps MP3"',
        'format:"64Kbps MP3"',
        "format:MP3",
        "format:Opus",
        "format:AIFF",
    )
)


def _archive_query(query):
    literal = '"' + query.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return (
        f"mediatype:audio AND (title:({literal}) OR creator:({literal}) OR identifier:({literal})) "
        f"AND ({_ARCHIVE_AUDIO_FILTER})"
    )


_LMA_AUDIO_FILTER = " OR ".join(
    (
        'format:"24bit Flac"',
        "format:Flac",
        'format:"Apple Lossless Audio"',
        'format:"Apple Lossless"',
        "format:ALAC",
        "format:WAVE",
        'format:"VBR MP3"',
        "format:MP3",
    )
)


def _lma_archive_query(query):
    literal = '"' + query.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return (
        f"collection:(etree) AND mediatype:audio "
        f"AND (title:({literal}) OR creator:({literal}) OR identifier:({literal})) "
        f"AND ({_LMA_AUDIO_FILTER})"
    )


def _url_domain_suffix(value, suffixes):
    clean = _url(value)
    if not clean:
        return ""
    host = (urlsplit(clean).hostname or "").lower().rstrip(".")
    if any(host == suf or host.endswith("." + suf) for suf in suffixes):
        return clean
    return ""


def _upgrade_itunes_artwork(raw_url):
    clean = _url_domain_suffix(raw_url, ("mzstatic.com", "itunes.apple.com", "apple.com"))
    if not clean:
        return ""
    return re.sub(r"/[0-9]{2,4}x[0-9]{2,4}bb\.", "/600x600bb.", clean)


class ArchiveMusicProvider(_Provider):
    info = ProviderInfo(
        id="archive_music",
        name="Internet Archive 公开音频",
        kind="music",
        homepage="https://archive.org/",
        description="公开音乐和现场音频档案；本页优先来源标称无损，合集音轨分别显示，实际格式在保存时核验。",
    )

    @staticmethod
    def _build_search_query(query):
        return _archive_query(query)

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        query, limit = _query_limit(query, limit)
        page = _decode_cursor(cursor, query, limit)
        if page is None:
            page = 1
        if _integer(page, minimum=1, maximum=100000) is None or type(page) is not int:
            raise MusicProviderError("Internet Archive音乐分页信息无效")
        params = [("q", self._build_search_query(query)), ("rows", limit), ("page", page), ("output", "json")]
        params += [
            ("fl[]", field)
            for field in (
                "identifier",
                "title",
                "creator",
                "date",
                "year",
                "description",
                "licenseurl",
                "rights",
                "format",
            )
        ]
        request_url = "https://archive.org/advancedsearch.php?" + urlencode(params)
        if len(request_url) > 8192:
            raise MusicProviderError("关键词较长，请缩短音乐名称后重试")
        value = self._json(request_url, cancel=cancel, timeout=timeout, proxy=proxy)
        response = value.get("response")
        if not isinstance(response, dict) or not isinstance(response.get("docs"), list):
            raise MusicProviderError("Internet Archive音乐结果结构无效")
        rows, seen = [], set()
        docs = response["docs"]
        for doc in docs[:MAX_LIMIT]:
            _check_cancel(cancel)
            item = self._item(doc)
            if item is not None and item.item_id not in seen:
                rows.append(item)
                seen.add(item.item_id)
        # Only reorder the current source page; preserve API relevance within
        # each class and never use file bitrate/download counts as fidelity.
        rows.sort(key=lambda item: not any(_metadata_quality(label).lossless is True for label in item.formats))
        total = _integer(response.get("numFound"), maximum=10**12)
        warnings = []
        truncated = len(docs) > limit
        next_cursor = ""
        if total is None:
            warnings.append("来源没有返回可验证的分页总数，仅展示本页结果。")
            truncated = True
        elif page * limit < total:
            next_cursor = _encode_cursor(query, limit, page + 1)
        if len(docs) > limit:
            warnings.append("来源返回条目超过本页上限，已限制展示数量。")
        return SearchPage(self.info.id, tuple(rows[:limit]), next_cursor, tuple(warnings), truncated)

    def _item(self, doc):
        if (
            not isinstance(doc, dict)
            or not isinstance(doc.get("identifier"), str)
            or not _IDENTIFIER.fullmatch(doc["identifier"])
        ):
            return None
        identifier = doc["identifier"]
        title = _text(doc.get("title"), 512)
        if not title:
            return None
        formats = _strings(doc.get("format"), limit=32, text_limit=128)
        if formats and not any((quality := _metadata_quality(label)).codec or quality.container for label in formats):
            return None
        license_text = _text(" · ".join(_strings(doc.get("licenseurl"))) or _text(doc.get("rights"), 1024), 2048)
        return CatalogItem(
            self.info.id,
            identifier,
            "music",
            title,
            creators=_strings(doc.get("creator")),
            year=(
                str(doc["year"])
                if type(doc.get("year")) is int and 1000 <= doc["year"] <= 9999
                else _text(doc.get("year") or doc.get("date"), 64)
            ),
            source_url="https://archive.org/details/" + quote(identifier, safe=""),
            description=_text(doc.get("description"), 2048),
            license=license_text,
            artwork_url="https://archive.org/services/img/" + quote(identifier, safe=""),
            formats=formats,
            evidence=("archive:advancedsearch", "source:reported_metadata"),
        )

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        if (
            not isinstance(item, CatalogItem)
            or item.provider_id != self.info.id
            or item.kind != "music"
            or item.redacted
            or not _IDENTIFIER.fullmatch(item.item_id)
        ):
            raise MusicProviderError("选中的Internet Archive音频身份无效，请重新搜索")
        value = self._json(
            "https://archive.org/metadata/" + quote(item.item_id, safe=""),
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
            referer=item.source_url,
        )
        metadata = value.get("metadata", {})
        if not isinstance(metadata, dict):
            raise MusicProviderError("Internet Archive音频详情结构无效")
        if metadata.get("identifier") not in (None, item.item_id):
            raise MusicProviderError("来源音频身份与选中条目不一致")
        if _access_block(value) or _access_block(metadata):
            return (
                DownloadOption(
                    self.info.id,
                    item.item_id,
                    "needs_auth",
                    title=item.title,
                    availability="needs_auth",
                    source_url=item.source_url,
                    note="该档案限制匿名下载，请在来源查看访问条件。",
                ),
            )
        files = value.get("files")
        if not isinstance(files, list):
            raise MusicProviderError("Internet Archive没有返回音频文件列表")
        options, seen, overflow = [], set(), False
        name_counts = Counter(
            file["name"]
            for file in files[:MAX_FILES]
            if isinstance(file, dict) and _archive_filename(file.get("name")) is not None
        )
        files_by_name = {
            file["name"]: file
            for file in files[:MAX_FILES]
            if isinstance(file, dict)
            and _archive_filename(file.get("name")) is not None
            and name_counts[file["name"]] == 1
        }
        license_text = _text(
            " · ".join(_strings(metadata.get("licenseurl"))) or _text(metadata.get("rights"), 1024) or item.license,
            2048,
        )
        for file in files[:MAX_FILES]:
            _check_cancel(cancel)
            if not isinstance(file, dict):
                continue
            encoded_name = _archive_filename(file.get("name"))
            if encoded_name is None or file["name"] in seen or name_counts[file["name"]] != 1:
                continue
            seen.add(file["name"])
            described_format = _archive_format(file)
            if described_format is None:
                continue
            if len(options) >= MAX_OPTIONS:
                overflow = True
                break
            label, mime, quality = described_format
            protected = (
                any(key in file and _flag(file[key]) for key in ("drm", "encrypted")) or "drm" in label.casefold()
            )
            blocked = _access_block(file)
            preview = any(key in file and _flag(file[key]) for key in ("is_preview", "preview_only", "preview"))
            availability = "protected" if protected else "needs_auth" if blocked else "preview" if preview else "public"
            file_name = file["name"]
            option_id = "file:" + hashlib.sha256(file_name.encode("utf-8")).hexdigest()[:32]
            note = "档案中的单独音轨；保存原始响应字节，来源标称参数未经本地文件验证。"
            if file.get("source") != "original":
                note += " 此文件为来源派生版本，不代表原始母带。"
            options.append(
                DownloadOption(
                    self.info.id,
                    item.item_id,
                    option_id,
                    title=_text(file_name, 512),
                    url="https://archive.org/download/" + quote(item.item_id, safe="") + "/" + encoded_name
                    if availability in ("public", "preview")
                    else "",
                    format=label,
                    mime=mime,
                    size_bytes=_integer(file.get("size")),
                    quality=quality,
                    availability=availability,
                    source_url=item.source_url,
                    license=license_text,
                    is_original=file.get("source") == "original",
                    drm=protected,
                    evidence=("archive:metadata:files", "source:reported_metadata_not_file_verified"),
                    note=note,
                    recording_id=_recording_id(file, files_by_name),
                )
            )
        if len(files) > MAX_FILES or overflow or any(count > 1 for count in name_counts.values()):
            # The shared DTO/selector limit includes this explanatory sentinel.
            options = options[: MAX_OPTIONS - 1]
            options.append(
                DownloadOption(
                    self.info.id,
                    item.item_id,
                    "truncated",
                    title="档案文件较多，结果已限制",
                    source_url=item.source_url,
                    note="文件列表过大或包含重复名称，仅展示可明确识别的音轨，请到来源查看其他文件。",
                )
            )
        if not options:
            return (
                DownloadOption(
                    self.info.id,
                    item.item_id,
                    "unavailable",
                    title=item.title,
                    source_url=item.source_url,
                    note="未发现支持的公开音频文件。",
                ),
            )
        return tuple(options)


class LiveMusicArchiveProvider(ArchiveMusicProvider):
    """Internet Archive Live Music Archive (etree) lossless concert recordings."""

    info = ProviderInfo(
        id="live_music_archive",
        name="Internet Archive 现场无损音乐会 (FLAC)",
        kind="music",
        homepage="https://archive.org/details/etree",
        description="Internet Archive Live Music Archive (etree) 授权现场无损音乐会集；优先 FLAC/24-bit 音轨。",
    )

    @staticmethod
    def _build_search_query(query):
        return _lma_archive_query(query)


class DeezerPublicMusicProvider(_Provider):
    """Deezer login-free public search for high-res track metadata, artwork, and MP3 previews."""

    info = ProviderInfo(
        id="deezer_music",
        name="Deezer 公开曲目与试听",
        kind="music",
        homepage="https://www.deezer.com/",
        description="免登录公开曲目元数据、高清专辑封面与 30 秒试听片段；试听音频明确标示为 preview。",
    )

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        query, limit = _query_limit(query, limit)
        offset = _decode_cursor(cursor, query, limit)
        if offset is None:
            offset = 0
        if _integer(offset, minimum=0, maximum=100000) is None or type(offset) is not int:
            raise MusicProviderError("Deezer 音乐分页信息无效")
        params = {"q": query, "limit": limit, "index": offset}
        value = self._json(
            "https://api.deezer.com/search?" + urlencode(params),
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
            referer="https://www.deezer.com/",
        )
        rows_raw = value.get("data")
        if not isinstance(rows_raw, list):
            raise MusicProviderError("Deezer 音乐结果结构无效")
        rows, seen = [], set()
        for doc in rows_raw[:MAX_LIMIT]:
            _check_cancel(cancel)
            item = self._item(doc)
            if item is not None and item.item_id not in seen:
                rows.append(item)
                seen.add(item.item_id)
        total = _integer(value.get("total"), minimum=0, maximum=10**9)
        has_next = isinstance(value.get("next"), str) and bool(value["next"].strip())
        next_cursor = ""
        warnings = []
        truncated = len(rows_raw) > limit
        if total is not None and offset + limit < total:
            next_cursor = _encode_cursor(query, limit, offset + limit)
        elif has_next:
            next_cursor = _encode_cursor(query, limit, offset + limit)
        if len(rows_raw) > limit:
            warnings.append("来源返回条目超过本页上限，已限制展示数量。")
        return SearchPage(self.info.id, tuple(rows[:limit]), next_cursor, tuple(warnings), truncated)

    def _item(self, doc):
        if not isinstance(doc, dict):
            return None
        track_id = _integer(doc.get("id"), minimum=1, maximum=10**18)
        title = _text(doc.get("title") or doc.get("title_short"), 512)
        if track_id is None or not title:
            return None
        artist = doc.get("artist") if isinstance(doc.get("artist"), dict) else {}
        album = doc.get("album") if isinstance(doc.get("album"), dict) else {}
        artwork = _url_domain_suffix(
            album.get("cover_xl")
            or album.get("cover_big")
            or album.get("cover_medium")
            or artist.get("picture_xl")
            or "",
            ("dzcdn.net", "deezer.com"),
        )
        link = _url_domain_suffix(doc.get("link") or "", ("deezer.com",)) or f"https://www.deezer.com/track/{track_id}"
        preview = _url_domain_suffix(doc.get("preview") or "", ("dzcdn.net", "deezer.com"))
        return CatalogItem(
            self.info.id,
            str(track_id),
            "music",
            title,
            creators=_strings(artist.get("name")),
            album=_text(album.get("title"), 512),
            duration=_duration(doc.get("duration")),
            source_url=link,
            artwork_url=artwork,
            description="Deezer 公开曲目元数据与高清封面；匿名接口仅提供试听片段。",
            formats=("MP3",) if preview else (),
            evidence=("deezer:public_search", "source:reported_metadata"),
        )

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        if (
            not isinstance(item, CatalogItem)
            or item.provider_id != self.info.id
            or item.kind != "music"
            or item.redacted
            or not re.fullmatch(r"[1-9][0-9]{0,17}", item.item_id)
        ):
            raise MusicProviderError("选中的 Deezer 曲目身份无效，请重新搜索")
        value = self._json(
            "https://api.deezer.com/track/" + item.item_id,
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
            referer="https://www.deezer.com/",
        )
        preview = _url_domain_suffix(value.get("preview") or "", ("dzcdn.net", "deezer.com"))
        if value.get("readable") is False or not preview:
            return (
                DownloadOption(
                    self.info.id,
                    item.item_id,
                    "unavailable",
                    title=item.title,
                    availability="unavailable",
                    source_url=item.source_url,
                    note="该条目在 Deezer 公开接口无可用试听音频。",
                ),
            )
        return (
            DownloadOption(
                self.info.id,
                item.item_id,
                "preview:" + item.item_id,
                title=item.title,
                url=preview,
                format="MP3",
                mime="audio/mpeg",
                quality=AudioQuality(
                    codec="mp3",
                    container="mp3",
                    bitrate=128000,
                    lossless=False,
                    verified=False,
                    label="Deezer 128kbps MP3 试听",
                ),
                availability="preview",
                source_url=item.source_url,
                is_original=False,
                evidence=("deezer:track:preview", "source:reported_metadata_not_file_verified"),
                note="Deezer 免登录公开试听片段（约 30 秒 MP3），不作为完整无损母带。",
                recording_id="deezer:" + item.item_id,
            ),
        )


class ITunesMusicProvider(_Provider):
    """Apple Music / iTunes public search for high-res 600x600 artwork, metadata, and AAC previews."""

    info = ProviderInfo(
        id="itunes_music",
        name="Apple Music / iTunes 公开目录",
        kind="music",
        homepage="https://music.apple.com/",
        description="免登录高解析专辑封面、曲目时长元数据与 256kbps AAC 试听片段。",
    )

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        query, limit = _query_limit(query, limit)
        offset = _decode_cursor(cursor, query, limit)
        if offset is None:
            offset = 0
        if _integer(offset, minimum=0, maximum=100000) is None or type(offset) is not int:
            raise MusicProviderError("iTunes 音乐分页信息无效")
        params = {
            "term": query,
            "media": "music",
            "entity": "song",
            "limit": limit,
            "offset": offset,
        }
        value = self._json(
            "https://itunes.apple.com/search?" + urlencode(params),
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
            referer="https://music.apple.com/",
        )
        results = value.get("results")
        if not isinstance(results, list):
            raise MusicProviderError("iTunes 音乐结果结构无效")
        rows, seen = [], set()
        for doc in results[:MAX_LIMIT]:
            _check_cancel(cancel)
            item = self._item(doc)
            if item is not None and item.item_id not in seen:
                rows.append(item)
                seen.add(item.item_id)
        next_cursor = _encode_cursor(query, limit, offset + limit) if len(results) >= limit else ""
        warnings = []
        if len(results) > limit:
            warnings.append("来源返回条目超过本页上限，已限制展示数量。")
        return SearchPage(self.info.id, tuple(rows[:limit]), next_cursor, tuple(warnings), len(results) > limit)

    def _item(self, doc):
        if not isinstance(doc, dict):
            return None
        track_id = _integer(doc.get("trackId"), minimum=1, maximum=10**18)
        title = _text(doc.get("trackName") or doc.get("trackCensoredName"), 512)
        if track_id is None or not title:
            return None
        dur_ms = _integer(doc.get("trackTimeMillis"), minimum=1, maximum=7 * 86400 * 1000)
        rel_date = str(doc.get("releaseDate") or "").strip()
        year = rel_date[:4] if len(rel_date) >= 4 and rel_date[:4].isdecimal() else ""
        artwork = _upgrade_itunes_artwork(doc.get("artworkUrl100") or doc.get("artworkUrl60") or "")
        view_url = (
            _url_domain_suffix(doc.get("trackViewUrl") or "", ("apple.com", "itunes.apple.com"))
            or f"https://music.apple.com/song/{track_id}"
        )
        preview = _url_domain_suffix(doc.get("previewUrl") or "", ("apple.com", "itunes.apple.com", "mzstatic.com"))
        return CatalogItem(
            self.info.id,
            str(track_id),
            "music",
            title,
            creators=_strings(doc.get("artistName")),
            album=_text(doc.get("collectionName"), 512),
            year=year,
            duration=_duration(dur_ms / 1000.0) if dur_ms is not None else None,
            source_url=view_url,
            artwork_url=artwork,
            description="Apple Music / iTunes 高清封面与曲目元数据；公开接口提供 AAC 试听片段。",
            formats=("M4A",) if preview else (),
            evidence=("itunes:search", "source:reported_metadata"),
        )

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        if (
            not isinstance(item, CatalogItem)
            or item.provider_id != self.info.id
            or item.kind != "music"
            or item.redacted
            or not re.fullmatch(r"[1-9][0-9]{0,17}", item.item_id)
        ):
            raise MusicProviderError("选中的 iTunes 曲目身份无效，请重新搜索")
        value = self._json(
            "https://itunes.apple.com/lookup?" + urlencode({"id": item.item_id, "entity": "song"}),
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
            referer="https://music.apple.com/",
        )
        results = value.get("results")
        if not isinstance(results, list):
            raise MusicProviderError("iTunes 曲目详情结构无效")
        matched = next(
            (row for row in results if isinstance(row, dict) and str(row.get("trackId")) == item.item_id),
            None,
        )
        preview = (
            _url_domain_suffix(
                matched.get("previewUrl") or "",
                ("apple.com", "itunes.apple.com", "mzstatic.com"),
            )
            if isinstance(matched, dict)
            else ""
        )
        if not preview:
            return (
                DownloadOption(
                    self.info.id,
                    item.item_id,
                    "unavailable",
                    title=item.title,
                    availability="unavailable",
                    source_url=item.source_url,
                    note="该条目在 iTunes 公开目录无可用试听音频。",
                ),
            )
        return (
            DownloadOption(
                self.info.id,
                item.item_id,
                "preview:" + item.item_id,
                title=item.title,
                url=preview,
                format="M4A",
                mime="audio/mp4",
                quality=AudioQuality(
                    codec="aac",
                    container="m4a",
                    bitrate=256000,
                    lossless=False,
                    verified=False,
                    label="iTunes 256kbps AAC 试听",
                ),
                availability="preview",
                source_url=item.source_url,
                is_original=False,
                evidence=("itunes:lookup:preview", "source:reported_metadata_not_file_verified"),
                note="iTunes 免登录公开试听片段（256kbps AAC M4A），不作为完整无损母带。",
                recording_id="itunes:" + item.item_id,
            ),
        )


from .music_hires_open_sources import OpenHiResArchiveProvider  # noqa: E402

OPEN_HIRES_ARCHIVE_PROVIDER_ID = OpenHiResArchiveProvider.info.id

_BUILTIN_MUSIC_PROVIDER_CLASSES: dict[str, type] = {
    CommonsMusicProvider.info.id: CommonsMusicProvider,
    ArchiveMusicProvider.info.id: ArchiveMusicProvider,
    LiveMusicArchiveProvider.info.id: LiveMusicArchiveProvider,
    OpenHiResArchiveProvider.info.id: OpenHiResArchiveProvider,
    DeezerPublicMusicProvider.info.id: DeezerPublicMusicProvider,
    ITunesMusicProvider.info.id: ITunesMusicProvider,
}


def open_hires_archive_provider(*, http_get=None, fetch=None, **kwargs) -> OpenHiResArchiveProvider:
    """Create an inert :class:`OpenHiResArchiveProvider` for 24-bit archival Hi-Res discovery."""
    return OpenHiResArchiveProvider(http_get=http_get, fetch=fetch, **kwargs)


def music_provider_catalog() -> dict[str, type]:
    """Return a shallow copy of built-in public music provider classes keyed by ``ProviderInfo.id``."""
    return dict(_BUILTIN_MUSIC_PROVIDER_CLASSES)


def get_music_provider_class(provider_id: str) -> type | None:
    """Look up a built-in public music provider class by its ``ProviderInfo.id``."""
    if not isinstance(provider_id, str):
        return None
    return _BUILTIN_MUSIC_PROVIDER_CLASSES.get(provider_id.strip())


def create_music_provider(provider_id: str, *, fetch=None, http_get=None, **kwargs):
    """Instantiate a built-in public music provider without performing any network or disk I/O."""
    cls = get_music_provider_class(provider_id)
    if cls is None:
        raise MusicProviderError(f"未知公开音乐来源：{provider_id!r}")
    if cls is OpenHiResArchiveProvider:
        return cls(http_get=http_get, fetch=fetch, **kwargs)
    if http_get is not None:
        raise MusicProviderError("该音乐来源不支持 http_get 参数，请使用 fetch")
    return cls(fetch=fetch, **kwargs)

