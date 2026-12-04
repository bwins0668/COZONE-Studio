"""The publisher's open ccHost API, full remix audio, and per-upload licences.

Lean search rows avoid ccHost's legacy duplicate X-JSON response header. Detail
uses the documented info_avatar view and probes each offered audio file before
making it selectable; neither a catalogue URL nor a ZIP stem pack is a song.
"""
from __future__ import annotations

import json
import math
import re
import time
from urllib.parse import unquote, urlencode, urlsplit

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .audio_quality import AudioQuality
from .media_transport import MediaCancelled, MediaTransportError, probe_media
from .music_providers import (MusicProviderError, _check_cancel, _decode_cursor,
                              _encode_cursor, _integer, _json_pairs, _query_limit,
                              _reject_constant, _text, _validate_tree)

API = "https://ccmixter.org/api/query"
# The current public URL context caps replies at five rows, despite larger
# requested limits. Four visible rows plus one lookahead proves a next page.
MAX_PAGE = 4
MAX_BODY = 4 * 1024 * 1024
MAX_AUDIO_OPTIONS = 8
_PAGE = re.compile(r"/files/([A-Za-z0-9_][A-Za-z0-9_.-]{0,99})/([1-9][0-9]{0,9})\Z", re.ASCII)
_FORMATS = {"mp3": "audio/mpeg", "flac": "audio/flac", "wav": "audio/wav", "ogg": "audio/ogg",
            "opus": "audio/opus", "m4a": "audio/mp4", "aiff": "audio/aiff"}
_NOT_FULL = frozenset(("sample", "samples", "stem", "stems", "preview", "excerpt", "acappella", "a_cappella"))


def _url(value, *, page=False, audio=False):
    if not isinstance(value, str) or len(value.encode("utf-8", errors="replace")) > 8192:
        return ""
    if any(ord(c) < 33 or 0xD800 <= ord(c) <= 0xDFFF for c in value) or "\\" in value:
        return ""
    try:
        p = urlsplit(value)
        if p.scheme != "https" or p.netloc != "ccmixter.org" or p.fragment or p.query:
            return ""
        path = unquote(p.path, errors="strict")
        if any(part in (".", "..") for part in path.split("/")) or "\\" in path or "%" in path:
            return ""
        if page and not _PAGE.fullmatch(path):
            return ""
        if audio and not path.startswith(("/content/", "/contests/")):
            return ""
    except (ValueError, UnicodeError):
        return ""
    return value


def _identity(page):
    page = _url(page, page=True)
    match = _PAGE.fullmatch(unquote(urlsplit(page).path)) if page else None
    return (page, match[1], match[2]) if match else ("", "", "")


def _duration(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]{1,2}:)?[0-5]?[0-9]:[0-5][0-9]", value):
        return None
    parts = [int(part) for part in value.split(":")]
    result = sum(part * 60 ** i for i, part in enumerate(reversed(parts)))
    return result if 0 < result <= 86400 else None


def _quality(fmt, values):
    codecs = {"mp3": "mp3", "flac": "flac", "ogg": "vorbis", "opus": "opus"}
    codec = codecs.get(fmt, "")
    lossy = fmt in ("mp3", "ogg", "opus")
    bitrate = values.get("br")
    match = re.fullmatch(r"([1-9][0-9]{0,3})kbps", bitrate) if isinstance(bitrate, str) else None
    return AudioQuality(codec=codec, container=fmt, lossless=True if fmt == "flac" else False if lossy else None,
                        verified=False, bitrate=int(match[1]) * 1000 if match else None,
                        label="来源标称 " + fmt.upper())


def _signature(fmt, prefix):
    if not isinstance(prefix, bytes):
        return False
    return {"mp3": lambda: prefix.startswith(b"ID3") or len(prefix) > 1 and prefix[0] == 255 and prefix[1] & 224 == 224,
            "flac": lambda: prefix.startswith(b"fLaC"),
            "wav": lambda: prefix.startswith(b"RIFF") and prefix[8:12] == b"WAVE",
            "ogg": lambda: prefix.startswith(b"OggS"), "opus": lambda: prefix.startswith(b"OggS") and b"OpusHead" in prefix,
            "m4a": lambda: prefix[4:8] == b"ftyp", "aiff": lambda: prefix.startswith(b"FORM") and prefix[8:12] in (b"AIFF", b"AIFC")}[fmt]()


class CcMixterMusicProvider:
    info = ProviderInfo("ccmixter_music", "ccMixter 公开混音音乐", "music", homepage="https://ccmixter.org/",
                        description="无需账号；完整公开混音音频，逐曲显示 CC 许可与署名条件。分轨、样本包和试听不作为整曲。")

    def __init__(self, fetch=None, *, probe=None):
        if fetch is not None and not callable(fetch) or probe is not None and not callable(probe):
            raise MusicProviderError("ccMixter 传输服务无效")
        self._fetch = fetch if fetch is not None else fetch_document
        self._probe = probe if probe is not None else probe_media

    @staticmethod
    def _deadline(timeout, cancel):
        _check_cancel(cancel)
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 86400:
            raise MusicProviderError("ccMixter 超时设置无效")
        return time.monotonic() + timeout

    @staticmethod
    def _remaining(deadline, cancel):
        _check_cancel(cancel)
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise MusicProviderError("ccMixter 来源请求超时，请重试")
        return seconds

    def _json(self, params, *, deadline, cancel, proxy):
        url = API + "?" + urlencode(dict(f="json", **params))
        r = self._fetch(url, cancel=cancel, timeout=self._remaining(deadline, cancel), proxy=proxy, max_bytes=MAX_BODY)
        self._remaining(deadline, cancel)
        final = urlsplit(getattr(r, "url", ""))
        mime = str(getattr(r, "content_type", "")).partition(";")[0].lower().strip()
        if (final.scheme != "https" or final.netloc != "ccmixter.org" or final.path != "/api/query"
                or final.query != urlsplit(url).query or final.fragment
                or getattr(r, "status", 200) != 200 or getattr(r, "body_truncated", False)
                or mime not in ("application/json", "text/json", "text/plain")):
            raise MusicProviderError("ccMixter 返回不支持的目录状态、格式或跳转")
        raw = getattr(r, "body", None)
        if not isinstance(raw, bytes) or len(raw) > MAX_BODY:
            raise MusicProviderError("ccMixter 目录响应超过上限")
        try:
            value = json.loads(raw, object_pairs_hook=_json_pairs, parse_constant=_reject_constant)
        except (ValueError, UnicodeError, RecursionError) as e:
            raise MusicProviderError("ccMixter 目录无法解析") from e
        if not isinstance(value, list) or len(value) > 100:
            raise MusicProviderError("ccMixter 目录结构无效")
        _validate_tree(value)
        return value

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        query, requested = _query_limit(query, limit)
        limit = min(requested, MAX_PAGE)
        offset = _decode_cursor(cursor, query, limit)
        offset = 0 if offset is None else offset
        if type(offset) is not int or not 0 <= offset <= 100000 or offset % limit:
            raise MusicProviderError("ccMixter 分页无效，请重新搜索")
        deadline = self._deadline(timeout, cancel)
        rows = self._json(dict(dataview="links", search=query, search_type="all", tags="remix",
                               limit=limit + 1, offset=offset), deadline=deadline, cancel=cancel, proxy=proxy)
        if len(rows) > limit + 1:
            raise MusicProviderError("ccMixter 未遵循所请求分页范围")
        items = []
        for row in rows[:limit]:
            self._remaining(deadline, cancel)
            page, author, identity = _identity(row.get("file_page_url")) if isinstance(row, dict) else ("", "", "")
            title = _text(row.get("upload_name"), 1024) if isinstance(row, dict) else ""
            if page and title:
                items.append(CatalogItem(self.info.id, identity, "music", title, creators=(author,), source_url=page,
                                         evidence=("ccmixter:public-remix-search",)))
        cursor = _encode_cursor(query, limit, offset + limit) if len(rows) > limit else ""
        warnings = ("此来源每页最多 4 项（来源接口限制）；详情会核对实际文件、许可及是否为完整音频。",)
        return SearchPage(self.info.id, tuple(items), next_cursor=cursor, warnings=warnings)

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        if (not isinstance(item, CatalogItem) or item.provider_id != self.info.id or item.kind != "music"
                or item.redacted or not re.fullmatch(r"[1-9][0-9]{0,9}", item.item_id)):
            raise MusicProviderError("ccMixter 条目身份无效，请重新搜索")
        deadline = self._deadline(timeout, cancel)
        rows = self._json(dict(dataview="info_avatar", ids=item.item_id, limit=1), deadline=deadline, cancel=cancel, proxy=proxy)
        if len(rows) != 1 or not isinstance(rows[0], dict) or _integer(rows[0].get("upload_id"), minimum=1) != int(item.item_id):
            raise MusicProviderError("ccMixter 详情与所选作品不一致")
        row = rows[0]
        page, author, identity = _identity(row.get("file_page_url"))
        if identity != item.item_id or row.get("upload_published", 1) != 1:
            raise MusicProviderError("ccMixter 作品当前未公开或页面身份不匹配")
        title = _text(row.get("upload_name"), 1024) or item.title
        artist = _text(row.get("user_real_name"), 512) or author
        license_name = _text(row.get("license_name"), 512)
        license_url = row.get("license_url", "")
        try:
            lic = urlsplit(license_url) if isinstance(license_url, str) else None
            license_url = license_url if lic and lic.scheme in ("http", "https") and lic.netloc == "creativecommons.org" and lic.path.startswith(("/licenses/", "/publicdomain/")) and not lic.query and not lic.fragment else ""
        except ValueError:
            license_url = ""
        license_text = " · ".join(part for part in (license_name, license_url) if part)
        files = row.get("files", [])
        if not isinstance(files, list) or len(files) > 64:
            raise MusicProviderError("ccMixter 文件列表无效或超出上限")
        seen_file_ids = set()
        for file in files:
            if not isinstance(file, dict) or _integer(file.get("file_upload"), minimum=1) != int(item.item_id):
                continue
            file_id = _integer(file.get("file_id"), minimum=1)
            if file_id is not None:
                if file_id in seen_file_ids:
                    raise MusicProviderError("ccMixter 返回重复文件身份，请重新读取详情")
                seen_file_ids.add(file_id)
        options = []
        for file in files:
            self._remaining(deadline, cancel)
            if len(options) >= MAX_AUDIO_OPTIONS:
                break
            if not isinstance(file, dict) or _integer(file.get("file_upload"), minimum=1) != int(item.item_id):
                continue
            file_id = _integer(file.get("file_id"), minimum=1)
            values = file.get("file_format_info")
            extra = file.get("file_extra", {})
            if file_id is None or not isinstance(values, dict) or values.get("media-type") != "audio" or not isinstance(extra, dict):
                continue
            fmt = values.get("default-ext")
            if not isinstance(fmt, str) or fmt not in _FORMATS or str(extra.get("type", "")).lower() in _NOT_FULL or file.get("file_is_remote", 0) != 0:
                continue
            nicname = _text(file.get("file_nicname"), 256)
            if any(word in nicname.casefold().split() for word in _NOT_FULL):
                continue
            url = _url(file.get("download_url"), audio=True)
            if not url:
                continue
            size = _integer(file.get("file_rawsize"), minimum=1)
            duration = _duration(values.get("ps"))
            available, reason = "unavailable", "来源文件当前不可访问或与声明格式不符"
            try:
                probe = self._probe(url, referer=page, cancel=cancel, timeout=self._remaining(deadline, cancel), proxy=proxy)
                self._remaining(deadline, cancel)
                if (probe.status == 200 and _url(probe.url, audio=True) and _signature(fmt, probe.prefix)
                        and (size is None or probe.total_bytes is None or size == probe.total_bytes)):
                    available, reason = "public", "已核对文件响应与格式；保存时仍校验实际完整文件"
            except MediaTransportError as error:
                if isinstance(error, MediaCancelled) or getattr(error, "cleanup_uncertain", False):
                    raise
                self._remaining(deadline, cancel)
            credit = f'“{title}” — {artist}；{license_text or "来源未提供许可，请到来源页核对"}'
            evidence = ["ccmixter:full-remix-audio", "file_id:" + str(file_id)]
            if duration is not None:
                evidence.append("source_duration:" + str(duration))
            digest = extra.get("sha1")
            if isinstance(digest, str) and re.fullmatch(r"[A-Z2-7]{32}", digest):
                evidence.append("publisher_sha1_base32:" + digest)
            recording = item.item_id if not options or extra.get("type") == "multiple_formats" else item.item_id + ":" + str(file_id)
            options.append(DownloadOption(self.info.id, item.item_id, str(file_id), title=title + (" · " + nicname if nicname else ""),
                url=url, format=fmt, mime=_FORMATS[fmt], size_bytes=size, quality=_quality(fmt, values),
                availability=available, source_url=page, license=license_text, is_original=True,
                evidence=tuple(evidence), note=credit + "；" + reason, recording_id=recording))
        return tuple(options)


__all__ = ["CcMixterMusicProvider"]
