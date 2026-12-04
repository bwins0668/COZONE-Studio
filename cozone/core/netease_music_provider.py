"""Official-host anonymous NetEase catalogue and explicitly free full MP3s.

Only fixed, observed first-party form endpoints are used through the public
source transport. No account, Cookie, external script, secret key or signature
is accepted. Search is catalogue information; fresh song, download privilege
and player responses must all permit a complete free file before it is offered.
"""
from __future__ import annotations

import json
import math
import re
import time
from urllib.parse import urlsplit

from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .audio_quality import AudioQuality
from .music_providers import (MusicProviderError, _check_cancel, _decode_cursor,
                              _encode_cursor, _json_pairs, _query_limit,
                              _reject_constant, _text, _validate_tree)

_API_PATHS = {"search": "/api/cloudsearch/pc", "detail": "/api/v3/song/detail",
              "player": "/api/song/enhance/player/url"}
_RATES = (320000, 192000, 128000)
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_DURATION_MS = 86400000


def _integer(value, minimum=0, maximum=10**15):
    return value if type(value) is int and minimum <= value <= maximum else None


def _song_id(value):
    return _integer(value, 1, 2**53 - 1)


def _source_url(identity):
    return "https://music.163.com/song?id=" + str(identity)


def _url(value):
    if (not isinstance(value, str) or not value or len(value.encode("utf-8", errors="replace")) > 8192
            or any(ord(c) < 33 or 0xD800 <= ord(c) <= 0xDFFF for c in value) or "\\" in value):
        return ""
    try:
        url = urlsplit(value)
        host = (url.hostname or "").lower()
        if (url.scheme not in ("http", "https") or url.username is not None or url.password is not None
                or url.fragment or url.port not in (None, 80 if url.scheme == "http" else 443)
                or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.music\.126\.net", host)
                or not url.path):
            return ""
    except ValueError:
        return ""
    return value


def _trial(value, *, required=False):
    if value is None:
        return "unknown" if required else "none"
    if not isinstance(value, dict):
        return "unknown"
    if value.get("resConsumable") is True or value.get("userConsumable") is True:
        return "trial"
    if value.get("resConsumable") is not False or value.get("userConsumable") is not False:
        return "unknown"
    if any(value.get(key) is not None for key in ("cannotListenReason", "listenType", "playReason", "freeLimitTagType")):
        return "restricted"
    if "type" in value and (type(value["type"]) is not int or value["type"] != 0):
        return "trial"
    if "remainTime" in value and (type(value["remainTime"]) is not int or value["remainTime"] != 0):
        return "trial"
    return "none"


def _free_rates(song, privilege):
    """An explicit download allowance, not merely play permission or maxbr."""
    if _integer(song.get("fee")) is None or not isinstance(privilege, dict):
        return (), "unavailable", "来源未提供可核实的匿名下载权限"
    if song["fee"] != 0:
        return (), "needs_auth", "该录音不属于无需账号的免费完整下载范围"
    if (privilege.get("fee") != 0 or type(privilege.get("fee")) is not int
            or privilege.get("payed") != 0 or type(privilege.get("payed")) is not int):
        return (), "unavailable", "来源的免费资格不完整或发生变化"
    if _integer(privilege.get("st"), -10**9) != 0:
        return (), "unavailable", "来源当前未开放该录音的匿名访问"
    if "preSell" in privilege and privilege["preSell"] is not False:
        return (), "unavailable", "来源标为预售或尚未开放完整录音"
    if _trial(privilege.get("freeTrialPrivilege"), required=True) != "none":
        return (), "preview", "来源返回试听、限制或未知的试听资格，未提供完整文件"
    cap = min(_integer(privilege.get("pl")) or 0, _integer(privilege.get("dl")) or 0, 320000)
    charges = privilege.get("chargeInfoList")
    if not isinstance(charges, list) or len(charges) > 32:
        return (), "unavailable", "来源没有可核实的免费音质档位"
    if any(not isinstance(row, dict) or _integer(row.get("rate"), 1) is None
           or _integer(row.get("chargeType"), 0, 100) is None for row in charges):
        return (), "unavailable", "来源音质收费信息不完整，未推定为免费"
    permitted = {rate for rate in _RATES if any(row["rate"] == rate for row in charges)
                 and all(row["chargeType"] == 0 for row in charges if row["rate"] == rate)}
    rates = tuple(rate for rate in _RATES if rate <= cap and rate in permitted)
    return (rates, "public", "") if rates else ((), "unavailable", "可播放不等于可下载；来源没有开放匿名下载档位")


class NetEaseMusicProvider:
    info = ProviderInfo("netease_music", "网易云音乐 · 免费完整曲目", "music",
                        homepage="https://music.163.com/",
                        description="官方站点匿名目录；仅开放免费完整 MP3，会员、付费、试听及未知资格不作为完整文件下载。")

    def __init__(self, fetch=None, **config):
        if config:
            raise MusicProviderError("网易云免费来源已预置，无需密钥或账号配置")
        if fetch is not None and not callable(fetch):
            raise MusicProviderError("网易云固定接口传输服务无效")
        # Injected fetch has the same named-endpoint signature as the safe
        # NetEasePublicSession.fetch, rather than arbitrary URL/header access.
        self._fetch = fetch
        self._session = None

    @staticmethod
    def _deadline(timeout):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 86400:
            raise MusicProviderError("音乐来源超时设置无效")
        return time.monotonic() + timeout

    def _json(self, endpoint, params, *, cancel, deadline, proxy):
        _check_cancel(cancel)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MusicProviderError("网易云来源请求超时，请重试")
        if self._fetch is None:
            if self._session is None:
                from .public_source_session import NetEasePublicSession
                self._session = NetEasePublicSession()
            fetch = self._session.fetch
        else:
            fetch = self._fetch
        response = fetch(endpoint, params, cancel=cancel, timeout=remaining, proxy=proxy)
        _check_cancel(cancel)
        if deadline <= time.monotonic():
            raise MusicProviderError("网易云来源请求超时，请重试")
        try:
            final = urlsplit(getattr(response, "url", ""))
        except ValueError:
            raise MusicProviderError("网易云来源返回无效地址") from None
        if (final.scheme != "https" or final.netloc != "music.163.com" or final.path != _API_PATHS[endpoint]
                or final.query or final.fragment or getattr(response, "status", 200) != 200
                or getattr(response, "body_truncated", False)):
            raise MusicProviderError("网易云来源接口状态、跳转或完整性无效")
        body = getattr(response, "body", None)
        mime = str(getattr(response, "content_type", "")).partition(";")[0].strip().lower()
        if (not isinstance(body, bytes) or len(body) > MAX_BODY_BYTES
                or mime not in ("application/json", "text/json", "text/plain")):
            raise MusicProviderError("网易云来源没有返回有界 JSON")
        try:
            value = json.loads(body, object_pairs_hook=_json_pairs, parse_constant=_reject_constant)
        except (ValueError, UnicodeError, RecursionError) as error:
            raise MusicProviderError("网易云来源 JSON 无法解析") from error
        if not isinstance(value, dict) or type(value.get("code")) is not int or value["code"] != 200:
            raise MusicProviderError("网易云来源接口未返回成功结果")
        _validate_tree(value)
        return value

    def _item(self, song):
        if not isinstance(song, dict) or _song_id(song.get("id")) is None:
            return None
        title = _text(song.get("name"), 1024)
        duration = _integer(song.get("dt"), 1, MAX_DURATION_MS)
        if not title or duration is None:
            return None
        artists = song.get("ar")
        artists = tuple(_text(row.get("name"), 512) for row in artists[:32] if isinstance(row, dict)) if isinstance(artists, list) else ()
        artists = tuple(name for name in artists if name)
        album = song.get("al")
        album = _text(album.get("name"), 1024) if isinstance(album, dict) else ""
        fee = _integer(song.get("fee"))
        return CatalogItem(self.info.id, str(song["id"]), "music", title, creators=artists, album=album,
                           duration=duration / 1000, source_url=_source_url(song["id"]),
                           formats=("MP3（详情核实免费资格）",),
                           description="来源版权与访问条件以网易云当前信息为准；免费获取不代表开放许可。",
                           evidence=("netease:official_anonymous_catalog", "source_fee:" + str(fee)))

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        query, limit = _query_limit(query, limit)
        if len(query) > 256:
            raise MusicProviderError("网易云搜索词最多256字符")
        limit = min(limit, 30)
        offset = _decode_cursor(cursor, query, limit)
        offset = 0 if offset is None else offset
        if type(offset) is not int or not 0 <= offset <= 100000 or offset % limit:
            raise MusicProviderError("网易云分页信息无效，请重新搜索")
        value = self._json("search", {"s": query, "type": 1, "offset": offset, "limit": limit},
                           cancel=cancel, deadline=self._deadline(timeout), proxy=proxy)
        result = value.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("songs", []), list):
            raise MusicProviderError("网易云来源搜索结构无效")
        songs = result.get("songs", [])
        items, seen = [], set()
        for song in songs[:limit]:
            _check_cancel(cancel)
            item = self._item(song)
            if item is not None and item.item_id not in seen:
                seen.add(item.item_id)
                items.append(item)
        total = _integer(result.get("songCount"), 0, 10**9)
        warnings = ["免费完整版本需读取详情核实；此匿名通路不提供会员、付费、试听或免费无损承诺。"]
        next_cursor = _encode_cursor(query, limit, offset + limit) if total is not None and offset + limit < total and songs else ""
        if total is None:
            warnings.append("来源未返回可核实的分页总数，仅展示本页。")
        return SearchPage(self.info.id, tuple(items), next_cursor, tuple(warnings), len(songs) > limit or total is None)

    def _blocked(self, item, availability, note):
        return (DownloadOption(self.info.id, item.item_id, "access-status", title=item.title,
                               availability=availability, source_url=_source_url(int(item.item_id)),
                               note=note, recording_id=item.item_id),)

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        if (not isinstance(item, CatalogItem) or item.provider_id != self.info.id or item.kind != "music"
                or item.redacted or not re.fullmatch(r"[1-9][0-9]{0,15}", item.item_id)
                or _song_id(int(item.item_id)) is None):
            raise MusicProviderError("网易云条目身份无效，请重新搜索")
        deadline = self._deadline(timeout)
        identity = int(item.item_id)
        value = self._json("detail", {"c": json.dumps([{"id": identity}], separators=(",", ":"))},
                           cancel=cancel, deadline=deadline, proxy=proxy)
        songs, privileges = value.get("songs"), value.get("privileges")
        if not isinstance(songs, list) or not isinstance(privileges, list) or len(songs) > 10 or len(privileges) > 10:
            raise MusicProviderError("网易云来源详情或权限结构无效")
        songs = [song for song in songs if isinstance(song, dict) and _song_id(song.get("id")) == identity]
        privileges = [priv for priv in privileges if isinstance(priv, dict) and _song_id(priv.get("id")) == identity]
        if len(songs) != 1 or len(privileges) != 1:
            return self._blocked(item, "unavailable", "来源当前没有该录音的唯一、可核实详情及权限")
        song, privilege = songs[0], privileges[0]
        fresh_item = self._item(song)
        if fresh_item is None:
            return self._blocked(item, "unavailable", "来源没有可核实的完整录音时长")
        rates, availability, note = _free_rates(song, privilege)
        if not rates:
            return self._blocked(fresh_item, availability, note)
        options, seen = [], set()
        for requested in rates:
            value = self._json("player", {"ids": [identity], "br": requested}, cancel=cancel, deadline=deadline, proxy=proxy)
            rows = value.get("data")
            if not isinstance(rows, list) or len(rows) > 10:
                raise MusicProviderError("网易云来源文件结构无效")
            rows = [row for row in rows if isinstance(row, dict) and _song_id(row.get("id")) == identity]
            if len(rows) != 1:
                continue
            row = rows[0]
            # The legacy response has no trialInfo key; absence of that
            # optional field is not invented evidence that it returned null.
            if (type(row.get("code")) is not int or row["code"] != 200
                    or type(row.get("fee")) is not int or row["fee"] != 0
                    or type(row.get("payed")) is not int or row["payed"] != 0
                    or "freeTrialInfo" not in row or row["freeTrialInfo"] is not None
                    or row.get("trialInfo") is not None
                    or _trial(row.get("freeTrialPrivilege"), required=True) != "none"
                    or _trial(row.get("freeTimeTrialPrivilege")) != "none"):
                continue
            bitrate = _integer(row.get("br"), 1, requested)
            duration = _integer(row.get("time"), 1, MAX_DURATION_MS)
            size = _integer(row.get("size"), 1, 1024**3)
            url = _url(row.get("url"))
            if (bitrate not in _RATES or bitrate not in rates or bitrate in seen
                    or str(row.get("type", "")).lower() != "mp3" or not url or size is None
                    or duration is None or abs(duration - song["dt"]) > 1000):
                continue
            seen.add(bitrate)
            md5 = row.get("md5")
            evidence = ["netease:official_free_song_and_download_privilege", "source_duration_ms:" + str(duration)]
            if isinstance(md5, str) and re.fullmatch(r"[a-fA-F0-9]{32}", md5):
                evidence.append("source_md5:" + md5.lower())
            options.append(DownloadOption(self.info.id, item.item_id, "mp3-" + str(bitrate),
                title=fresh_item.title, url=url, format="mp3", mime="audio/mpeg", size_bytes=size,
                quality=AudioQuality(codec="mp3", container="mp3", bitrate=bitrate, lossless=False,
                                     verified=False, label=f"来源免费完整 MP3 · {bitrate // 1000} kbps"),
                availability="public", source_url=_source_url(identity), is_original=True,
                evidence=tuple(evidence), note="来源当前允许的免费完整 MP3；有损编码，不转换为无损。临时链接的有效期由来源控制。",
                recording_id=item.item_id))
        return tuple(options) or self._blocked(fresh_item, "unavailable", "来源没有返回权限、时长和格式均可核实的免费完整文件；未采用试听或付费文件")


__all__ = ["NetEaseMusicProvider"]
