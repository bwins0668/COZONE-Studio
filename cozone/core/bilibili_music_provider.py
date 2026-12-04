"""Music-section video audio from Bilibili's ordinary anonymous visitor APIs.

Only the fixed first-party session client handles temporary visitor cookies.
They never enter DTOs or the anonymous payload transport. Audio is offered only
after an advertised CDN address has passed a bounded anonymous media probe.
This source exposes original video audio tracks, not a lossless music catalogue.
"""
from __future__ import annotations

import base64
from dataclasses import replace
import hashlib
from html.parser import HTMLParser
import json
import math
import re
import threading
import time
from urllib.parse import urlsplit

from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .audio_quality import AudioQuality
from .media_transport import MediaCancelled, probe_media

MAX_BODY = 2 * 1024 * 1024
MAX_PARTS = 8
MAX_VARIANTS = 4
MAX_CDNS = 3
_BVID = re.compile(r"BV1[0-9A-Za-z]{9}\Z", re.ASCII)
_PATHS = {"search": "/x/web-interface/search/type", "view": "/x/web-interface/view",
          "playurl": "/x/player/playurl"}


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
    if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 33 for c in value):
        return ""
    try:
        parts = urlsplit(value)
        if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None or parts.fragment:
            return ""
        _ = parts.port
    except (ValueError, UnicodeError):
        return ""
    return value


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

    def _reachable(self, row, *, deadline, cancel, proxy):
        urls = [row.get("baseUrl") or row.get("base_url")]
        backups = row.get("backupUrl") or row.get("backup_url") or []
        if isinstance(backups, list):
            urls.extend(backups[:MAX_CDNS])
        seen = set()
        for raw in urls:
            url = _media_url(raw)
            if not url or url in seen:
                continue
            seen.add(url)
            if len(seen) > MAX_CDNS:
                break
            try:
                response = self._probe(url, referer="https://www.bilibili.com/", cancel=cancel,
                                       timeout=min(8, _remaining(deadline, cancel)), proxy=proxy)
                _remaining(deadline, cancel)
                if (response.status == 200 and isinstance(response.prefix, bytes) and len(response.prefix) >= 12
                        and response.prefix[4:8] == b"ftyp" and response.total_bytes != 0):
                    return url, response.total_bytes
            except MediaCancelled:
                raise
            except Exception as error:
                if getattr(error, "cleanup_uncertain", False):
                    raise
                _remaining(deadline, cancel)
                continue
        return "", None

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
            audio = dash.get("audio") if isinstance(dash, dict) else None
            if not isinstance(audio, list) or len(audio) > 128:
                options.append(self._unavailable(item, f"p{index}-noaudio", title, "unavailable",
                                                 "来源未提供独立可保存的公开音轨", recording_id=recording))
                continue
            seen_audio = set()
            variants = sorted((row for row in audio if isinstance(row, dict)),
                              key=lambda row: _integer(row.get("bandwidth")) or 0, reverse=True)
            for row in variants:
                audio_id = _integer(row.get("id"), 1)
                codec = row.get("codecs", "")
                if (audio_id is None or audio_id in seen_audio or len(seen_audio) >= MAX_VARIANTS
                        or not isinstance(codec, str) or not re.fullmatch(r"mp4a\.40\.(?:2|5|29)", codec)
                        or any(_positive_flag(row.get(key)) for key in ("drm", "drmType", "drm_tech_type"))):
                    continue
                seen_audio.add(audio_id)
                try:
                    url, size = self._reachable(row, deadline=deadline, cancel=cancel, proxy=proxy)
                except BilibiliMusicError:
                    if not any(option.downloadable for option in options):
                        raise
                    return tuple(replace(option, note=option.note + " 部分音轨未在本次时限内完成检查，已保留已确认版本。")
                                 for option in options)
                note = "来源原始AAC音轨（有损）；保留原字节，不转换升格。许可与完整内容以来源作品为准。"
                if not url:
                    note = "已检查来源提供的音轨地址，当前不可达；请重新读取详情或选择其他来源。"
                options.append(DownloadOption(self.info.id, item.item_id, f"cid{cid}-audio-{audio_id}",
                    title=title, url=url, format="m4a", mime="audio/mp4", size_bytes=size,
                    quality=AudioQuality(codec="aac", container="m4a", lossless=False, verified=False,
                                         bitrate=_integer(row.get("bandwidth"), 1, 20000000), label="AAC 原始音轨（有损）"),
                    availability="public" if url else "unavailable", source_url=item.source_url,
                    is_original=True, evidence=("bilibili:anonymous-public-audio",
                        "cdn:advertised-and-anonymously-probed" if url else "cdn:no-verified-candidate"),
                    note=note, recording_id=recording))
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


__all__ = ["BilibiliMusicProvider", "BilibiliMusicError"]
