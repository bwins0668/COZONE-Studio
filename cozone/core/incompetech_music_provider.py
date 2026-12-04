"""Kevin MacLeod's published, anonymous Incompetech catalogue and full MP3s.

The publisher documents this exact JSON and MP3 directory at /agent-section/.
The free offer is Creative Commons BY 4.0; the advertised paid WAV offer is not
treated as a free file. MP3 remains explicitly lossy and never wins a request
that requires lossless audio. Construction performs no network or file access.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re
import time
from urllib.parse import quote, unquote, urlsplit

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .audio_quality import AudioQuality
from .music_providers import (MusicProviderError, _check_cancel, _decode_cursor,
                              _encode_cursor, _json_pairs, _query_limit,
                              _reject_constant, _text, _validate_tree)

CATALOG_URL = "https://incompetech.com/music/royalty-free/pieces.json"
MUSIC_URL = "https://incompetech.com/music/royalty-free/music.html"
MP3_ROOT = "https://incompetech.com/music/royalty-free/mp3-royaltyfree/"
LICENSE_URL = "https://creativecommons.org/licenses/by/4.0/"
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_TRACKS = 5000
CACHE_SECONDS = 300
_ISRC = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}\Z", re.ASCII)
_DURATION = re.compile(r"([0-9]{1,2}):([0-5][0-9]):([0-5][0-9])\Z", re.ASCII)


@dataclass(frozen=True)
class _Track:
    identity: str
    title: str
    filename: str
    duration: int
    year: str
    description: str
    search_text: str


def _filename(value):
    if not isinstance(value, str):
        return ""
    try:
        value = unquote(value, errors="strict")
    except UnicodeError:
        return ""
    if (not isinstance(value, str) or not value or len(value) > 200
            or len(value.encode("utf-8", errors="replace")) > 512
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
            or any(c in value for c in "/\\%?#")
            or not value.lower().endswith(".mp3") or value.startswith(".")):
        return ""
    return value


def _track(value):
    if not isinstance(value, dict):
        return None
    identity, title, filename = value.get("isrc"), _text(value.get("title"), 1024), _filename(value.get("filename"))
    duration = value.get("length")
    match = _DURATION.fullmatch(duration) if isinstance(duration, str) else None
    if not isinstance(identity, str) or not _ISRC.fullmatch(identity) or not title or not filename or not match:
        return None
    seconds = int(match[1]) * 3600 + int(match[2]) * 60 + int(match[3])
    if not 0 < seconds <= 24 * 3600:
        return None
    fields = tuple(_text(value.get(name), 2048) for name in ("description", "instruments", "feel"))
    uploaded = value.get("uploaded")
    year = uploaded[:4] if isinstance(uploaded, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", uploaded) else ""
    description = fields[0] + ("；乐器：" + fields[1] if fields[1] else "") + ("；情绪：" + fields[2] if fields[2] else "")
    search_text = " ".join((title, identity, "Kevin MacLeod", *fields)).casefold()
    return _Track(identity, title, filename, seconds, year, description[:8192], search_text)


class IncompetechMusicProvider:
    info = ProviderInfo("incompetech_music", "Incompetech · Kevin MacLeod", "music",
                        homepage="https://incompetech.com/",
                        description="无需账号的完整 MP3；CC BY 4.0，使用需署名。此源不提供免费无损版本。")

    def __init__(self, fetch=None, **config):
        if config:
            raise MusicProviderError("Incompetech 为预置公开来源，无需接口配置")
        if fetch is not None and not callable(fetch):
            raise MusicProviderError("音乐元数据传输服务无效")
        self._fetch = fetch if fetch is not None else fetch_document
        self._cache = None
        self._cache_at = 0.0

    def _catalog(self, *, cancel, timeout, proxy):
        _check_cancel(cancel)
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 86400:
            raise MusicProviderError("音乐来源超时设置无效")
        if self._cache is not None and time.monotonic() - self._cache_at < CACHE_SECONDS:
            return self._cache
        response = self._fetch(CATALOG_URL, cancel=cancel, timeout=timeout,
                               max_bytes=MAX_BODY_BYTES, proxy=proxy)
        _check_cancel(cancel)
        final = urlsplit(getattr(response, "url", ""))
        if (final.scheme != "https" or final.netloc != "incompetech.com"
                or final.path != "/music/royalty-free/pieces.json" or final.query or final.fragment
                or getattr(response, "status", 200) != 200 or getattr(response, "body_truncated", False)):
            raise MusicProviderError("Incompetech 目录状态、跳转或完整性无效")
        body = getattr(response, "body", None)
        mime = str(getattr(response, "content_type", "")).partition(";")[0].strip().lower()
        if not isinstance(body, bytes) or len(body) > MAX_BODY_BYTES or mime not in ("application/json", "text/json"):
            raise MusicProviderError("Incompetech 未返回有界 JSON 目录")
        try:
            values = json.loads(body, object_pairs_hook=_json_pairs, parse_constant=_reject_constant)
        except (ValueError, UnicodeError, RecursionError) as error:
            raise MusicProviderError("Incompetech 目录无法解析") from error
        if not isinstance(values, list) or len(values) > MAX_TRACKS:
            raise MusicProviderError("Incompetech 目录结构或数量无效")
        _validate_tree(values)
        tracks = []
        identities = set()
        for value in values:
            _check_cancel(cancel)
            track = _track(value)
            if track is None:
                continue
            if track.identity in identities:
                raise MusicProviderError("Incompetech 目录存在重复录音身份，请稍后重试")
            identities.add(track.identity)
            tracks.append(track)
        if values and not tracks:
            raise MusicProviderError("Incompetech 目录没有可识别的完整 MP3 条目")
        self._cache, self._cache_at = tuple(tracks), time.monotonic()
        return self._cache

    @staticmethod
    def _item(track):
        return CatalogItem("incompetech_music", track.identity, "music", track.title,
                           creators=("Kevin MacLeod",), year=track.year, duration=track.duration,
                           source_url=MUSIC_URL, description=track.description,
                           license="CC BY 4.0 · " + LICENSE_URL, formats=("MP3",),
                           evidence=("publisher_catalog:pieces.json", "publisher_full_mp3", "attribution_required"))

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        query, limit = _query_limit(query, limit)
        offset = _decode_cursor(cursor, query, limit)
        if offset is None:
            offset = 0
        if type(offset) is not int or not 0 <= offset <= MAX_TRACKS or offset % limit:
            raise MusicProviderError("Incompetech 分页信息无效，请重新搜索")
        tracks = self._catalog(cancel=cancel, timeout=timeout, proxy=proxy)
        terms = query.casefold().split()
        matches = [track for track in tracks if all(term in track.search_text for term in terms)]
        _check_cancel(cancel)
        selected = matches[offset:offset + limit]
        next_cursor = _encode_cursor(query, limit, offset + limit) if offset + limit < len(matches) else ""
        return SearchPage(self.info.id, tuple(self._item(track) for track in selected), next_cursor=next_cursor,
                          warnings=("此来源提供完整 MP3（有损），无免费无损版本；保存需取消“仅无损”。使用音乐需署名 Kevin MacLeod。",))

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        if (not isinstance(item, CatalogItem) or item.provider_id != self.info.id or item.kind != "music"
                or item.redacted or not _ISRC.fullmatch(item.item_id)):
            raise MusicProviderError("Incompetech 条目身份无效，请重新搜索")
        tracks = self._catalog(cancel=cancel, timeout=timeout, proxy=proxy)
        track = next((track for track in tracks if track.identity == item.item_id), None)
        if track is None:
            raise MusicProviderError("该录音已不在来源目录，请重新搜索")
        _check_cancel(cancel)
        credit = f'“{track.title}” Kevin MacLeod (incompetech.com)，CC BY 4.0：{LICENSE_URL}'
        return (DownloadOption(self.info.id, track.identity, "full-mp3", title=track.title,
                url=MP3_ROOT + quote(track.filename, safe=""), format="mp3", mime="audio/mpeg",
                quality=AudioQuality(codec="mp3", container="mp3", lossless=False, verified=False,
                                     label="来源完整 MP3（有损）"),
                availability="public", source_url=MUSIC_URL, license=credit, is_original=True,
                evidence=("publisher_catalog:pieces.json", "publisher_full_mp3", "source_duration:" + str(track.duration)),
                note=credit + "；不提供免费无损版本，不会转换成 FLAC。", recording_id=track.identity),)


__all__ = ["IncompetechMusicProvider"]
