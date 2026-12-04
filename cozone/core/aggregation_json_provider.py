"""Inert, bounded JSON-source declarations; no imported program is executed.

This adapter reads only named dictionary/list fields. A returned public option
is a source claim, not a completed download or a verified lossless recording.
The ordinary media worker still checks the actual response and file bytes.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import replace
from html.parser import HTMLParser
import ipaddress
import json
import math
import re
import string
import threading
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .audio_quality import AudioQuality
from .media_transport import MediaCancelled

MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_JSON_DEPTH = 24
MAX_JSON_NODES = 20000
MAX_JSON_STRING = 16384
MAX_PAGE_ITEMS = 50
MAX_OPTIONS = 32
MAX_CACHE_ITEMS = 1000
MAX_CURSOR = 512
MAX_URL = 4096
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
_PATH_TOKEN = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_-]{0,63}|[0-9]{1,3})\Z")
_FIELDS = frozenset(("query", "id", "cursor", "limit"))
_CONFIG_KEYS = frozenset(("search_url", "detail_url", "items_path", "next_cursor_path",
                         "options_path", "item_fields", "option_fields", "quality_fields", "public_acquisition"))
_ITEM_DEFAULTS = dict(item_id="id", title="title", creators="creators", album="album", year="year",
                      duration="duration", language="language", isbn="isbn", source_url="source_url",
                      description="description", license="license", artwork_url="artwork_url", formats="formats", redacted="redacted")
_OPTION_DEFAULTS = dict(option_id="id", title="title", url="url", format="format", mime="mime",
                        size_bytes="size_bytes", availability="availability", source_url="source_url",
                        license="license", is_original="is_original", drm="drm", redacted="redacted",
                        note="note", recording_id="recording_id")
_QUALITY_DEFAULTS = {key: "quality." + key for key in
                     ("codec", "container", "sample_rate", "bit_depth", "channels", "bitrate", "lossless", "label")}
_AUDIO_FORMATS = frozenset(("flac", "alac", "wav", "aif", "aiff", "mp3", "m4a", "aac", "ogg", "oga",
                            "opus", "weba", "webm", "amr", "wma"))
_BOOK_FORMATS = frozenset(("pdf", "epub"))
_MIME_FORMAT = {
    "audio/flac": "flac", "audio/x-flac": "flac", "audio/wav": "wav", "audio/x-wav": "wav",
    "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/aac": "aac", "audio/aacp": "aac",
    "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/ogg": "ogg", "audio/opus": "opus",
    "audio/aiff": "aiff", "audio/x-aiff": "aiff", "audio/webm": "weba", "audio/amr": "amr",
    "audio/x-ms-wma": "wma", "application/pdf": "pdf", "application/epub+zip": "epub",
    "text/plain": "txt", "text/rtf": "rtf", "application/rtf": "rtf",
}
_AUTH_SEGMENTS = frozenset(("login", "log-in", "signin", "sign-in", "signup", "sign-up", "register"))
_AVAILABILITIES = frozenset(("public", "preview", "needs_auth", "protected", "unavailable"))
_MISSING = object()


def _string(value, *, maximum=MAX_JSON_STRING, blank=True):
    if not isinstance(value, str) or len(value) > maximum or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("来源配置或元数据文本无效")
    if not blank and not value.strip():
        raise ValueError("来源配置缺少必需文本")
    return value


def _url(value):
    value = _string(value, maximum=MAX_URL, blank=False)
    if "\\" in value or any(char.isspace() for char in value):
        raise ValueError("来源地址无效")
    try:
        parsed = urlsplit(value)
        port = parsed.port
        host = parsed.hostname
    except ValueError:
        raise ValueError("来源地址无效") from None
    if parsed.scheme not in ("http", "https") or not host or parsed.username is not None or parsed.password is not None:
        raise ValueError("来源仅支持不含凭据的公开HTTP(S)地址")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("来源端口无效")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            ascii_host = host.rstrip(".").encode("idna").decode("ascii").lower()
        except UnicodeError:
            raise ValueError("来源主机无效") from None
        if (not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", ascii_host)
                or ".." in ascii_host or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                                             for label in ascii_host.split("."))):
            raise ValueError("来源主机语法无效") from None
    else:
        # This pure validator grants no network permission. Public/private DNS,
        # per-hop IP pinning and the unforgeable fixture lease belong to the
        # guarded transport, including for literal addresses.
        del address
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))


def _origin(url):
    parsed = urlsplit(url)
    return parsed.scheme.lower(), parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)


def _template(value, *, required):
    if not value and not required:
        return ""
    _string(value, maximum=MAX_URL, blank=False)
    try:
        chunks = list(string.Formatter().parse(value))
    except ValueError:
        raise ValueError("来源地址模板无效") from None
    # Even escaped braces are rejected: this is a deliberately small URL language.
    if "{{" in value or "}}" in value:
        raise ValueError("来源地址模板不支持转义花括号")
    for _, field, spec, conversion in chunks:
        if field is not None and (field not in _FIELDS or spec or conversion):
            raise ValueError("来源地址模板含不支持的占位符")
    authority_end = value.find("://")
    if authority_end < 0:
        raise ValueError("来源地址模板缺少HTTP(S)协议")
    after_scheme = value[authority_end + 3:]
    authority = re.split(r"[/?#]", after_scheme, maxsplit=1)[0]
    if "{" in value[:authority_end + 3] or "{" in authority:
        raise ValueError("来源占位符不能修改协议或主机")
    sample = value.format_map({field: "placeholder" for field in _FIELDS})
    _url(sample)
    if urlsplit(sample).fragment:
        raise ValueError("来源接口地址不能包含片段")
    return value


def _path(value):
    _string(value, maximum=256)
    if value == "":
        return value
    parts = value.split(".")
    if len(parts) > 8 or any(not _PATH_TOKEN.fullmatch(part) for part in parts):
        raise ValueError("来源字段映射仅支持有界字典或列表路径")
    return value


def _mapping(value, defaults):
    if value is None:
        return dict(defaults)
    if not isinstance(value, Mapping) or len(value) > len(defaults) or set(value) - set(defaults):
        raise ValueError("来源字段映射包含不支持的字段")
    # An explicit mapping replaces defaults, so absent fields stay unknown.
    return {key: _path(path) for key, path in value.items()}


def validate_json_source_config(config):
    """Return a fresh inert config; rejects executable or credential-bearing fields.

    The registry keeps id/name/kind/enabled outside this network-only object.
    No network call, session, settings read or directory write happens here.
    """
    if not isinstance(config, Mapping) or set(config) - _CONFIG_KEYS:
        raise ValueError("JSON来源配置包含不支持的字段")
    search_url = _template(config.get("search_url"), required=True)
    if "{query}" not in search_url:
        raise ValueError("搜索接口需包含关键词占位符 {query}")
    public_acquisition = config.get("public_acquisition", False)
    if type(public_acquisition) is not bool:
        raise ValueError("公开完整文件策略必须为布尔值")
    return dict(search_url=search_url,
                detail_url=_template(config.get("detail_url", ""), required=False),
                items_path=_path(config.get("items_path", "items")),
                next_cursor_path=_path(config.get("next_cursor_path", "next_cursor")),
                options_path=_path(config.get("options_path", "options")),
                item_fields=_mapping(config.get("item_fields"), _ITEM_DEFAULTS),
                option_fields=_mapping(config.get("option_fields"), _OPTION_DEFAULTS),
                quality_fields=_mapping(config.get("quality_fields"), _QUALITY_DEFAULTS),
                public_acquisition=public_acquisition)


def _get(root, path, default=_MISSING):
    value = root
    for part in path.split(".") if path else ():
        if isinstance(value, dict):
            if part not in value:
                return default
            value = value[part]
        elif isinstance(value, list) and part.isascii() and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return default
    return value


def _fields(row, mapping):
    return {key: value for key, path in mapping.items() if (value := _get(row, path)) is not _MISSING}


def _contexts(root, path):
    """Only real ancestors of this option list can constrain its access state."""
    result, value = [], root
    if isinstance(value, dict):
        result.append(value)
    for part in path.split(".") if path else ():
        value = _get(value, part)
        if value is _MISSING:
            break
        if isinstance(value, dict):
            result.append(value)
    return tuple(result)


def _access_state(values, row, contexts, *, public_acquisition, preview_field=False):
    """Explicit import policy fills an absent claim, never reverses source limits."""
    claims = []
    if "availability" in values:
        claims.append(values["availability"])
    drm = _boolean(values.get("drm", _MISSING), default=False)
    redacted = _boolean(values.get("redacted", _MISSING), default=False)
    for source in (*contexts, row):
        if "availability" in source:
            claims.append(source["availability"])
        for name in ("drm", "protected", "is_protected", "encrypted"):
            drm = _boolean(source.get(name, _MISSING), default=False) or drm
        redacted = _boolean(source.get("redacted", _MISSING), default=False) or redacted
        for name in ("requires_auth", "requires_login", "needs_auth", "login_required"):
            if _boolean(source.get(name, _MISSING), default=False):
                claims.append("needs_auth")
        for name in ("preview", "is_preview", "isPreview", "is_preview_only", "isPreviewOnly"):
            if _boolean(source.get(name, _MISSING), default=False):
                claims.append("preview")
        for name in ("is_public", "downloadable", "can_download"):
            if name in source and _boolean(source[name], default=None) is not True:
                claims.append("unavailable")
        status = source.get("status")
        if isinstance(status, str):
            status = status.strip().lower()
            if status in ("private", "locked", "login_required", "authorization_required"):
                claims.append("needs_auth")
            elif status in ("drm", "encrypted", "protected"):
                claims.append("protected")
            elif status in ("preview", "sample", "trial"):
                claims.append("preview")
            elif status in ("unavailable", "blocked", "denied", "error"):
                claims.append("unavailable")
    if preview_field:
        claims.append("preview")
    if drm or "protected" in claims:
        return "protected", True, redacted
    if redacted:
        return "unavailable", drm, True
    for restrictive in ("needs_auth", "preview", "unavailable"):
        if restrictive in claims:
            return restrictive, drm, redacted
    if any(not isinstance(claim, str) or claim not in _AVAILABILITIES for claim in claims):
        return "unavailable", drm, redacted
    if values.get("availability", _MISSING) == "public":
        return "public", drm, redacted
    return ("public" if public_acquisition else "unavailable"), drm, redacted


def _restriction_snapshot(contexts):
    """Retain only negative claims, never an entire response in the item cache."""
    state, drm, redacted = _access_state({}, {}, contexts, public_acquisition=True)
    result = {}
    if state != "public":
        result["availability"] = state
    if drm:
        result["drm"] = True
    if redacted:
        result["redacted"] = True
    return result


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def _plain(value, *, maximum=512):
    if value is _MISSING or value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("来源文本字段无效")
    parser = _Text()
    parser.feed(value[:MAX_JSON_STRING])
    parser.close()
    text = " ".join("".join(parser.parts).split())
    # A second unescape must not turn escaped tags into auto-rich-text input.
    return text.replace("<", "‹").replace(">", "›")[:maximum]


def _strings(value, *, maximum=32, text_maximum=256):
    if value is _MISSING or value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)) or len(value) > maximum:
        raise ValueError("来源列表字段无效")
    return tuple(dict.fromkeys(text for item in value if (text := _plain(item, maximum=text_maximum))))


def _integer(value, *, maximum):
    if value is None or value is _MISSING or value == "":
        return None
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 20:
        value = int(value)
    if type(value) is not int or not 0 < value <= maximum:
        raise ValueError("来源数值字段无效")
    return value


def _boolean(value, *, default=None):
    if value is _MISSING or value is None:
        return default
    if type(value) is not bool:
        raise ValueError("来源布尔字段无效")
    return value


def _optional_url(value, base=""):
    if value in (None, _MISSING, ""):
        return ""
    if not isinstance(value, str):
        raise ValueError("来源链接字段无效")
    return _url(urljoin(base, value))


def _cancelled(cancel):
    if cancel is not None and not callable(cancel):
        raise ValueError("来源取消回调无效")
    if cancel is not None and cancel():
        raise MediaCancelled("已取消来源请求")


def _load_json(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_JSON_BYTES:
        raise ValueError("来源JSON超过读取预算")

    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError("来源JSON含重复字段")
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError("来源JSON含无效数字")

    try:
        value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=pairs, parse_constant=reject_constant)
    except (UnicodeError, json.JSONDecodeError, RecursionError, OverflowError):
        raise ValueError("来源未返回有效JSON") from None
    nodes = 0
    stack = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        nodes += 1
        if nodes > MAX_JSON_NODES or depth > MAX_JSON_DEPTH:
            raise ValueError("来源JSON超过结构预算")
        if isinstance(node, dict):
            if len(node) > MAX_JSON_NODES:
                raise ValueError("来源JSON超过结构预算")
            stack.extend((part, depth + 1) for pair in node.items() for part in pair)
        elif isinstance(node, list):
            if len(node) > MAX_JSON_NODES:
                raise ValueError("来源JSON超过结构预算")
            stack.extend((part, depth + 1) for part in node)
        elif isinstance(node, str):
            if len(node) > MAX_JSON_STRING:
                raise ValueError("来源JSON文本超过预算")
        elif isinstance(node, float) and not math.isfinite(node):
            raise ValueError("来源JSON含无效数字")
    return value


class JsonApiProvider:
    """A user-selected GET/JSON source, never a MusicFree/LX script runtime."""

    def __init__(self, fetch=None, *, provider_id=None, id=None, name, kind, homepage="", description="",
                 enabled=True, **config):
        if provider_id is not None and id is not None and provider_id != id:
            raise ValueError("来源标识不一致")
        identifier = provider_id if provider_id is not None else id
        if not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier):
            raise ValueError("来源标识无效")
        if kind not in ("music", "ebooks") or type(enabled) is not bool:
            raise ValueError("来源类型或启用状态无效")
        if fetch is not None and not callable(fetch):
            raise ValueError("来源传输器无效")
        name = _string(name, maximum=128, blank=False)
        description = _string(description, maximum=4096)
        homepage = _url(homepage) if homepage else ""
        self.config = validate_json_source_config(config)
        self.info = ProviderInfo(id=identifier, name=_plain(name, maximum=128), kind=kind, homepage=homepage,
                                 description=_plain(description, maximum=4096), enabled=enabled)
        if fetch is None:
            from .aggregation_http import fetch_document
            self._fetch = fetch_document
        else:
            self._fetch = fetch
        self._cache = OrderedDict()
        self._cache_lock = threading.Lock()

    def _expand(self, template, *, query="", item_id="", cursor="", limit=25):
        values = dict(query=query, id=item_id, cursor=cursor, limit=str(limit))
        for key, value in values.items():
            _string(value, maximum=512)
            if key in ("id", "cursor") and value in (".", ".."):
                raise ValueError("来源标识或游标无效")
        url = template.format_map({key: quote(value, safe="") for key, value in values.items()})
        expected = _origin(template.format_map({key: "placeholder" for key in _FIELDS}))
        url = _url(url)
        if _origin(url) != expected:
            raise ValueError("来源地址模板改变了请求主机")
        return url

    def _json(self, url, *, cancel, timeout, proxy):
        _cancelled(cancel)
        if not self.info.enabled:
            raise ValueError("该来源尚未启用")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
            raise ValueError("来源请求时限无效")
        response = self._fetch(url, cancel=cancel, timeout=timeout, max_bytes=MAX_JSON_BYTES, proxy=proxy)
        _cancelled(cancel)
        final = _url(response.url)
        if _origin(final) != _origin(url):
            raise ValueError("来源接口重定向改变了协议或主机")
        mime = str(response.content_type or "").split(";", 1)[0].strip().lower()
        if mime not in ("", "application/json", "text/json", "text/plain") and not mime.endswith("+json"):
            raise ValueError("来源接口未返回JSON内容")
        document = _load_json(response.body)
        _cancelled(cancel)
        return document, final

    def _item(self, row, base, contexts=()):
        values = _fields(row, self.config["item_fields"])
        identifier = values.get("item_id")
        if type(identifier) is int:
            identifier = str(identifier)
        _string(identifier, maximum=512, blank=False)
        title = _plain(values.get("title", _MISSING))
        if not title:
            raise ValueError("来源作品缺少标题")
        duration = values.get("duration")
        if duration is not None:
            if type(duration) not in (int, float) or not math.isfinite(duration) or not 0 <= duration <= 31536000:
                raise ValueError("来源时长无效")
        year = values.get("year", "")
        if type(year) is int:
            year = str(year)
        isbn = values.get("isbn", "")
        if type(isbn) is int:
            isbn = str(isbn)
        return CatalogItem(provider_id=self.info.id, item_id=identifier, kind=self.info.kind, title=title,
                           creators=_strings(values.get("creators", _MISSING)), album=_plain(values.get("album", _MISSING)),
                           year=_plain(year, maximum=32), duration=duration, language=_plain(values.get("language", _MISSING), maximum=64),
                           isbn=_plain(isbn, maximum=64), source_url=_optional_url(values.get("source_url", _MISSING), base),
                           description=_plain(values.get("description", _MISSING), maximum=4096),
                           license=_plain(values.get("license", _MISSING), maximum=1024),
                           artwork_url=_optional_url(values.get("artwork_url", _MISSING), base),
                           formats=_strings(values.get("formats", _MISSING), text_maximum=64),
                           evidence=("declared-json-source", "metadata:search"),
                           redacted=(_boolean(values.get("redacted", _MISSING), default=False)
                                     or _boolean(row.get("redacted", _MISSING), default=False)
                                     or any(_boolean(context.get("redacted", _MISSING), default=False)
                                            for context in (*contexts, *_contexts(row, self.config["item_fields"].get("source_url", ""))))))

    def _quality(self, row):
        values = _fields(row, self.config["quality_fields"])
        if not values:
            return None
        codec = _plain(values.get("codec", _MISSING), maximum=64)
        lossless = _boolean(values.get("lossless", _MISSING))
        if codec.lower() in ("mp3", "mp2", "aac", "vorbis", "opus", "wmav1", "wmav2", "adpcm", "pcm_mulaw", "pcm_alaw") and lossless is True:
            raise ValueError("来源音质字段相互矛盾")
        return AudioQuality(codec=codec,
                            container=_plain(values.get("container", _MISSING), maximum=64),
                            sample_rate=_integer(values.get("sample_rate", _MISSING), maximum=1048575),
                            bit_depth=_integer(values.get("bit_depth", _MISSING), maximum=64),
                            channels=_integer(values.get("channels", _MISSING), maximum=256),
                            bitrate=_integer(values.get("bitrate", _MISSING), maximum=10000000000),
                            lossless=lossless, verified=False,
                            label=_plain(values.get("label", _MISSING), maximum=128))

    def _option(self, row, item, base, contexts=()):
        values = _fields(row, self.config["option_fields"])
        identifier = values.get("option_id")
        if type(identifier) is int:
            identifier = str(identifier)
        _string(identifier, maximum=512, blank=False)
        mime = _plain(values.get("mime", _MISSING), maximum=128).split(";", 1)[0].lower()
        format_name = _plain(values.get("format", _MISSING), maximum=32).lower().lstrip(".")
        format_name = format_name or _MIME_FORMAT.get(mime, "")
        source_url = _optional_url(values.get("source_url", _MISSING), base) or item.source_url
        url = _optional_url(values.get("url", _MISSING), base)
        url_path = self.config["option_fields"].get("url", "")
        url_field = url_path.lower()
        availability, drm, redacted = _access_state(values, row, (*contexts, *_contexts(row, url_path)),
            public_acquisition=self.config["public_acquisition"], preview_field="preview" in url_field or "sample" in url_field)
        note = _plain(values.get("note", _MISSING), maximum=1024)
        allowed_formats = _AUDIO_FORMATS if self.info.kind == "music" else _BOOK_FORMATS
        mime_format = _MIME_FORMAT.get(mime)
        compatible = ({format_name, mime_format} <= {"alac", "m4a"}
                      or {format_name, mime_format} <= {"aif", "aiff"}
                      or {format_name, mime_format} <= {"ogg", "oga", "opus"}
                      or {format_name, mime_format} <= {"weba", "webm"})
        known_format = format_name in allowed_formats and (not mime_format or mime_format == format_name or compatible)
        generic_mime = mime in ("", "application/octet-stream", "application/binary")
        genre_matches = (generic_mime or mime.startswith("audio/")) if self.info.kind == "music" else (
            generic_mime or mime in ("application/pdf", "application/epub+zip", "text/plain", "text/rtf", "application/rtf")
            or (format_name == "epub" and mime == "application/zip"))
        known_format = known_format and genre_matches
        path_parts = tuple(part.lower() for part in urlsplit(url).path.split("/")) if url else ()
        is_page = bool(url and (_AUTH_SEGMENTS.intersection(path_parts)
                               or urlsplit(url).path.lower().endswith((".html", ".htm", ".php", ".aspx"))))
        downgrade = bool(url and urlsplit(base).scheme == "https" and urlsplit(url).scheme == "http")
        quality = self._quality(row)
        flac_claim = mime in ("audio/flac", "audio/x-flac") or format_name == "flac"
        raw_quality = row.get("quality", {})
        raw_quality = raw_quality if isinstance(raw_quality, dict) else {}
        source_lossless = raw_quality.get("lossless", _MISSING)
        source_codec = raw_quality.get("codec", "")
        quality_conflict = flac_claim and (
            (quality is not None and (quality.lossless is False or (quality.codec and quality.codec.lower() != "flac")))
            or source_lossless is False
            or (source_lossless is not _MISSING and source_lossless is not None and type(source_lossless) is not bool)
            or (isinstance(source_codec, str) and source_codec and source_codec.lower() != "flac"))
        if drm or availability == "protected":
            drm, availability, url = True, "protected", ""
        elif redacted:
            availability, url = "unavailable", ""
            note = note or "脱敏数据仅供查看，不能还原为下载地址"
        elif availability == "needs_auth" or _AUTH_SEGMENTS.intersection(path_parts):
            availability, url = "needs_auth", ""
        elif not url or not known_format or is_page or downgrade or quality_conflict:
            availability, url = "unavailable", ""
            if quality_conflict:
                note = note or "来源音质信息与FLAC格式声明冲突，未启用保存"
            elif self.info.kind == "ebooks" and format_name and format_name not in _BOOK_FORMATS:
                note = note or "当前版本仅支持保存PDF和EPUB；该来源格式尚未启用"
            else:
                note = note or "来源尚未提供可提交保存的文件地址与格式"
        elif flac_claim and availability == "public":
            # A declared native codec is useful for selecting a source, but is
            # not file verification or proof of the original master recording.
            if quality is None:
                quality = AudioQuality(codec="flac", container="flac", lossless=True, verified=False,
                                       label="来源标称FLAC，待文件核验")
            elif quality.lossless is None:
                quality = replace(quality, codec="flac", container=quality.container or "flac", lossless=True,
                                  verified=False, label=quality.label or "来源标称FLAC，待文件核验")
        return DownloadOption(provider_id=self.info.id, item_id=item.item_id, option_id=identifier,
                              title=_plain(values.get("title", _MISSING)) or item.title, url=url, format=format_name,
                              mime=mime, size_bytes=_integer(values.get("size_bytes", _MISSING), maximum=10**15),
                              quality=quality, availability=availability, source_url=source_url,
                              license=_plain(values.get("license", _MISSING), maximum=1024) or item.license,
                              is_original=_boolean(values.get("is_original", _MISSING), default=False), drm=drm,
                              evidence=("declared-json-source", "metadata:file-option", "quality:source-claim"), note=note,
                              recording_id=_plain(values.get("recording_id", _MISSING), maximum=512), redacted=redacted)

    def _options(self, root, item, base, contexts=()):
        rows = _get(root, self.config["options_path"], [])
        if rows is None:
            rows = []
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            raise ValueError("来源文件列表无效")
        if len(rows) > MAX_OPTIONS:
            raise ValueError("来源文件列表超过预算")
        options, blocked = {}, set()
        contexts = (*contexts, *_contexts(root, self.config["options_path"]))
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                option = self._option(row, item, base, contexts)
            except (ValueError, TypeError, KeyError, OverflowError):
                continue
            if option.option_id in blocked:
                continue
            previous = options.get(option.option_id)
            if previous is not None and previous != option:
                options.pop(option.option_id)
                blocked.add(option.option_id)
            else:
                options[option.option_id] = option
        return tuple(options.values())

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        _string(query, maximum=512, blank=False)
        _string(cursor, maximum=MAX_CURSOR)
        if type(limit) is not int or not 1 <= limit <= MAX_PAGE_ITEMS:
            raise ValueError("来源单页数量无效")
        url = self._expand(self.config["search_url"], query=query, cursor=cursor, limit=limit)
        document, base = self._json(url, cancel=cancel, timeout=timeout, proxy=proxy)
        rows = _get(document, self.config["items_path"])
        if not isinstance(rows, list):
            raise ValueError("来源搜索结果不是作品列表")
        envelope = _contexts(document, self.config["items_path"])
        warnings, records, blocked = [], OrderedDict(), set()
        truncated = len(rows) > limit
        # Large responses are bounded in structure; only the requested page is parsed.
        for row in rows[:limit]:
            _cancelled(cancel)
            if not isinstance(row, dict):
                warnings.append("已省略无效作品条目")
                continue
            try:
                item = self._item(row, base, envelope)
                options = self._options(row, item, base, envelope)
                restrictions = _restriction_snapshot((*envelope, row))
            except (ValueError, TypeError, KeyError, OverflowError):
                warnings.append("已省略字段无效的作品条目")
                continue
            if item.item_id in blocked:
                continue
            previous = records.get(item.item_id)
            if previous is not None and previous != (item, options, restrictions):
                records.pop(item.item_id)
                blocked.add(item.item_id)
                warnings.append("已省略标识冲突的作品条目")
            else:
                records[item.item_id] = (item, options, restrictions)
        next_cursor = _get(document, self.config["next_cursor_path"], "")
        if next_cursor is None:
            next_cursor = ""
        if type(next_cursor) is int:
            next_cursor = str(next_cursor)
        _string(next_cursor, maximum=MAX_CURSOR)
        if next_cursor in (".", "..") or next_cursor == cursor:
            next_cursor = ""
        _cancelled(cancel)
        with self._cache_lock:
            _cancelled(cancel)
            for item_id, value in records.items():
                self._cache[item_id] = value
                self._cache.move_to_end(item_id)
            while len(self._cache) > MAX_CACHE_ITEMS:
                self._cache.popitem(last=False)
        return SearchPage(provider_id=self.info.id, items=tuple(value[0] for value in records.values()),
                          next_cursor=next_cursor, warnings=tuple(dict.fromkeys(warnings)), truncated=truncated)

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        _cancelled(cancel)
        if not isinstance(item, CatalogItem) or item.provider_id != self.info.id or item.kind != self.info.kind:
            raise ValueError("作品不属于当前来源")
        if item.redacted:
            raise ValueError("脱敏条目仅供查看，不能恢复下载地址")
        if not self.info.enabled:
            raise ValueError("该来源尚未启用")
        with self._cache_lock:
            cached = self._cache.get(item.item_id)
            if cached is not None and cached[0].redacted:
                raise ValueError("脱敏条目仅供查看，不能恢复下载地址")
            restrictions = cached[2] if cached is not None else {}
            if not self.config["detail_url"]:
                if cached is None:
                    return ()
                _cancelled(cancel)
                return cached[1]
        url = self._expand(self.config["detail_url"], item_id=item.item_id)
        document, base = self._json(url, cancel=cancel, timeout=timeout, proxy=proxy)
        options = self._options(document, item, base, (restrictions,))
        _cancelled(cancel)
        return options
