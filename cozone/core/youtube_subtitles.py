"""Explicit single-video subtitle choices. Catalogs never contain signed media URLs."""
from __future__ import annotations

from dataclasses import dataclass
import re
import time
from urllib.parse import parse_qs, quote, urlsplit

SOURCES = {"manual": "人工字幕", "automatic": "自动字幕", "translated": "自动翻译"}


class SubtitleCancelled(Exception):
    pass


def video_id(url):
    from .router import classify
    route = classify(str(url))
    if route.platform != "youtube" or route.kind.value != "single" or not re.fullmatch(r"[A-Za-z0-9_-]{11}", route.ident or ""):
        raise ValueError("字幕选择只用于一个明确的 YouTube 单视频链接，频道和播放列表不批量读取。")
    return route.ident


def clean_intent(value):
    if value is None:
        return None
    if not isinstance(value, dict) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", str(value.get("video_id", ""))):
        raise ValueError("字幕选择缺少原视频身份")
    tracks = value.get("tracks")
    if not isinstance(tracks, list):
        raise ValueError("字幕语言选择无效")
    result = []
    for track in tracks:
        if (not isinstance(track, dict) or not isinstance(track.get("language"), str)
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", track["language"]) is None
                or track.get("source") not in SOURCES):
            raise ValueError("字幕语言或来源无效")
        item = {"language": track["language"], "source": track["source"]}
        if item not in result:
            result.append(item)
    return {"video_id": value["video_id"], "tracks": result}


@dataclass(frozen=True)
class SubtitleTrack:
    language: str
    name: str
    source: str
    vtt: bool


def source_of(language, formats, manual=False):
    if manual:
        return "manual"
    translated = any(parse_qs(urlsplit(str(f.get("url") or "")).query).get("tlang") for f in formats)
    return "translated" if translated else "automatic"


def catalog(info, expected_id):
    if not isinstance(info, dict) or str(info.get("id") or "") != expected_id or info.get("_type", "video") != "video":
        raise ValueError("字幕资料不属于原视频，未应用")
    rows = []
    for key, manual in (("subtitles", True), ("automatic_captions", False)):
        mapping = info.get(key) or {}
        if not isinstance(mapping, dict):
            raise ValueError("字幕列表格式无效，请重新读取")
        for language, formats in mapping.items():
            if language == "live_chat" or not isinstance(language, str) or not isinstance(formats, list):
                continue
            formats = [f for f in formats if isinstance(f, dict)]
            groups = {}
            for fmt in formats:
                groups.setdefault(source_of(language, [fmt], manual), []).append(fmt)
            if not groups:
                groups["manual" if manual else "automatic"] = []
            for source, group in groups.items():
                name = next((str(f["name"]) for f in group if f.get("name")), language)
                row = SubtitleTrack(language, name, source, any(f.get("ext") == "vtt" and f.get("url") for f in group))
                if row not in rows:
                    rows.append(row)
    return tuple(rows)


def selected_urls(info, intent):
    choice = clean_intent(intent)
    rows = catalog(info, choice["video_id"])
    result = []
    for selected in choice["tracks"]:
        language, source = selected["language"], selected["source"]
        row = next((r for r in rows if r.language == language and r.source == source), None)
        if row is None:
            raise ValueError(f"该视频当前没有所选字幕：{language} · {SOURCES[source]}；请重新读取语言列表")
        if not row.vtt:
            raise ValueError(f"{language} 当前没有可用 VTT 原格式，本次没有转换或替代语言")
        mapping = info.get("subtitles" if source == "manual" else "automatic_captions") or {}
        urls = [str(f["url"]) for f in mapping[language] if isinstance(f, dict) and f.get("ext") == "vtt" and f.get("url")
                and source_of(language, [f], source == "manual") == source]
        # Literal SDK language names/codes remain in the UI; only filenames are encoded.
        suffix = ".sub." + source + "." + quote(language, safe="-_") + ".vtt"
        if any(suffix.casefold() == item[1].casefold() for item in result):
            raise ValueError("字幕语言的文件名冲突，请分别选择下载")
        result.append((row, suffix, urls))
    return result


def read_catalog(url, *, proxy=None, cancelled=lambda: False, timeout=45):
    """Opt-in metadata extraction only. Cancel/timeout rejects late results and any next request."""
    from yt_dlp import YoutubeDL
    ident = video_id(url)
    deadline = time.monotonic() + timeout

    def check():
        if cancelled() or time.monotonic() >= deadline:
            raise SubtitleCancelled("字幕列表读取已取消或超时；没有应用旧结果")

    class AnonymousMetadata(YoutubeDL):
        def urlopen(self, request):
            check()
            response = super().urlopen(request)
            try:
                check()
            except BaseException:
                response.close()
                raise
            return response

    warnings = []

    class Logger:
        def debug(self, _message):
            pass

        info = debug
        error = debug

        def warning(self, message):
            warnings.append(re.sub(r"https?://\S+", "（网址已省略）", str(message))[:400])

    params = dict(quiet=True, no_warnings=False, logger=Logger(), skip_download=True, listsubtitles=True,
                  noplaylist=True, ignore_no_formats_error=True, cachedir=False,
                  cookiefile=None, cookiesfrombrowser=None, usenetrc=False,
                  socket_timeout=8, retries=0, extractor_retries=0,
                  proxy=proxy or "", remote_components=[], plugin_dirs=[])
    check()
    with AnonymousMetadata(params) as ydl:
        info = ydl.extract_info("https://www.youtube.com/watch?v=" + ident, download=False, process=False)
    check()
    return ident, catalog(info, ident), tuple(warnings)
