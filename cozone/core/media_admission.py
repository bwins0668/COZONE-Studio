"""Explicit captured-media intent, rechecked in the worker before file or network activity.

An observed URL is a candidate, not proof that its response is downloadable. The
direct and stream engines validate the actual response through the anonymous
transport before they publish a file. No browser headers or cookies are stored.
"""
from __future__ import annotations

import copy
import hashlib
import os
import re
from collections.abc import Mapping
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from .errors import UnsupportedError
from .media_discovery import MediaCandidate
from .media_options import kind_enabled
from .models import TaskOptions, TaskSpec

MEDIA_INTENT_VERSION = 1
DIRECT_KINDS = frozenset(("image", "video", "audio", "subtitle", "document"))
STREAM_KINDS = frozenset(("hls", "dash"))
_EXTENSIONS = {
    "image": frozenset((".jpg", ".jpeg", ".jpe", ".png", ".gif", ".webp", ".bmp", ".avif", ".tif", ".tiff",
                        ".heic", ".heif", ".svg", ".ico")),
    "video": frozenset((".mp4", ".m4v", ".webm", ".mov", ".mkv", ".avi", ".flv", ".ts", ".ogv", ".mpg",
                        ".mpeg", ".3gp", ".m2ts")),
    "audio": frozenset((".mp3", ".m4a", ".aac", ".flac", ".wav", ".wave", ".ogg", ".oga", ".opus", ".aif", ".aiff",
                        ".alac", ".amr", ".wma", ".weba")),
    "subtitle": frozenset((".vtt", ".srt", ".ttml", ".dfxp", ".lrc", ".ass", ".ssa", ".sbv")),
    "document": frozenset((".pdf", ".epub", ".txt", ".mobi", ".azw3", ".djvu", ".md", ".csv", ".rtf", ".doc", ".docx",
                           ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".zip", ".rar", ".7z")),
}
_MIME_EXTENSIONS = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp",
    "image/avif": ".avif", "image/bmp": ".bmp", "image/tiff": ".tiff",
    "video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov", "video/x-matroska": ".mkv",
    "video/x-msvideo": ".avi", "video/mp2t": ".ts", "video/mpeg": ".mpeg", "video/ogg": ".ogv",
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a",
    "audio/aac": ".aac", "audio/aacp": ".aac", "audio/flac": ".flac", "audio/x-flac": ".flac",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/ogg": ".ogg", "audio/opus": ".opus",
    "audio/aiff": ".aiff", "audio/amr": ".amr", "audio/webm": ".weba",
    "text/vtt": ".vtt", "application/x-subrip": ".srt", "application/ttml+xml": ".ttml",
    "application/pdf": ".pdf", "application/epub+zip": ".epub", "text/plain": ".txt",
    "application/x-mobipocket-ebook": ".mobi", "application/vnd.amazon.ebook": ".azw3",
    "image/vnd.djvu": ".djvu", "image/x.djvu": ".djvu",
    "text/markdown": ".md", "text/csv": ".csv", "application/rtf": ".rtf", "text/rtf": ".rtf",
    "application/msword": ".doc", "application/zip": ".zip", "application/x-rar-compressed": ".rar",
    "application/vnd.rar": ".rar", "application/x-7z-compressed": ".7z",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.ms-excel": ".xls", "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.oasis.opendocument.text": ".odt", "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.oasis.opendocument.presentation": ".odp",
}
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_INVISIBLE = re.compile("[\u200b\u200e\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$", re.I)


def mime_type(value: str) -> str:
    return str(value or "").partition(";")[0].strip().lower()


def _safe_segment(value: str, limit: int = 64) -> str:
    value = _UNSAFE_NAME.sub("_", _INVISIBLE.sub("", str(value)))
    value = re.sub(r"\s+", " ", value).strip(" .")[:limit].rstrip(" .")
    return ("_" + value if _RESERVED.fullmatch(value) else value) or "media"


def _directory(value) -> str:
    try:
        directory = os.fspath(value)
    except TypeError as error:
        raise UnsupportedError("请选择有效的绝对保存目录") from error
    if (not isinstance(directory, str) or not directory.strip() or not os.path.isabs(directory)
            or any(ord(char) < 32 for char in directory)):
        raise UnsupportedError("请选择有效的绝对保存目录")
    return os.path.normpath(directory)


def _proxy_value(value) -> str | None:
    if value is None:
        return None
    from .resource_transport import ResourceFetchError, _proxy

    try:
        _proxy(value)  # Pure endpoint validation: no settings, DNS or connection.
    except ResourceFetchError as error:
        raise UnsupportedError(str(error)) from None
    return value


def validated_candidate(value, *, allow_streams: bool = True) -> MediaCandidate:
    """Validate inert intent. This function performs no I/O and creates no files."""
    try:
        raw = value.to_dict() if isinstance(value, MediaCandidate) else value
        if not isinstance(raw, Mapping):
            raise ValueError("candidate")
        candidate = MediaCandidate.from_dict(dict(raw))
    except (TypeError, ValueError, KeyError, OverflowError) as error:
        raise UnsupportedError("媒体候选无效，请重新分析页面并明确选择资源") from error
    allowed = DIRECT_KINDS | STREAM_KINDS if allow_streams else DIRECT_KINDS
    if candidate.kind not in allowed:
        raise UnsupportedError("该资源不是可直接保存的媒体类型")
    if not any(item.strip() for item in candidate.evidence):
        raise UnsupportedError("媒体候选缺少来源依据，请重新分析页面")
    if candidate.drm:
        raise UnsupportedError("该媒体标记为受保护内容，当前不能保存")
    if candidate.redacted:
        raise UnsupportedError("脱敏导出仅用于查看，不能作为媒体下载地址")
    if candidate.live:
        raise UnsupportedError("当前媒体嗅探仅保存有限资源，不录制直播")
    if candidate.requires_resolution and candidate.kind not in STREAM_KINDS:
        raise UnsupportedError("该资源仍需解析，尚不能直接保存")
    parsed = urlsplit(candidate.url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise UnsupportedError("仅可保存无内嵌凭据的 HTTP(S) 媒体地址")
    return candidate


def create_media_spec(candidate, out_dir, *, selected: bool = False, options: TaskOptions | None = None,
                      ffmpeg: str | None = None, proxy: str | None = None) -> TaskSpec:
    """Create one ordinary sites task only after an explicit user selection."""
    if selected is not True:
        raise UnsupportedError("请先明确选择要保存的媒体资源")
    candidate = validated_candidate(candidate)
    directory = _directory(out_dir)
    if options is not None and not isinstance(options, TaskOptions):
        raise UnsupportedError("媒体下载选项无效")
    own_options = copy.deepcopy(options) if options is not None else TaskOptions()
    if not hasattr(own_options, "media"):
        raise UnsupportedError("当前任务模型尚未提供媒体下载能力")
    if not kind_enabled(own_options, candidate.kind):
        raise UnsupportedError("该媒体类型未启用，请调整下载选项后重新选择")
    own_options.bt = None
    own_options.yt = None
    own_options.youtube_subtitles = None
    own_options.media = dict(version=MEDIA_INTENT_VERSION, candidate=candidate.to_dict(), selected=True)
    return TaskSpec(candidate.url, "sites", "single", os.path.normpath(directory), cookies=None,
                    proxy=_proxy_value(proxy), options=own_options, ffmpeg=ffmpeg)


def candidate_from_spec(spec: TaskSpec, *, allow_streams: bool = False) -> MediaCandidate:
    """Recheck serialized intent in each worker; never infer consent from a URL."""
    if not isinstance(spec, TaskSpec) or spec.platform != "sites" or spec.kind != "single":
        raise UnsupportedError("媒体候选只能由明确的单资源任务执行")
    media = getattr(spec.options, "media", None)
    if not isinstance(media, dict) or type(media.get("version")) is not int or media["version"] != MEDIA_INTENT_VERSION:
        raise UnsupportedError("媒体任务版本无效，请重新选择资源")
    if media.get("selected") is not True:
        raise UnsupportedError("媒体任务缺少明确的资源选择")
    candidate = validated_candidate(media.get("candidate"), allow_streams=allow_streams)
    if spec.url != candidate.url:
        raise UnsupportedError("媒体任务地址与选中资源不一致，请重新选择")
    if spec.cookies:
        raise UnsupportedError("媒体嗅探下载不接收浏览器 Cookie 或账号凭据")
    if not kind_enabled(spec.options, candidate.kind):
        raise UnsupportedError("该媒体类型未启用，请调整下载选项后重新选择")
    _directory(spec.out_dir)
    _proxy_value(spec.proxy)
    # An explicitly present collection block is never silently discarded into
    # the ordinary media path, including after a worker JSON round trip.
    from .collection_intent import collection_from_spec

    try:
        collection = collection_from_spec(spec)
    except (TypeError, ValueError) as error:
        raise UnsupportedError(str(error)) from None
    if collection is not None:
        expected_kind = "audio" if collection["kind"] == "music" else "document"
        if candidate.kind != expected_kind:
            raise UnsupportedError("聚合下载类型与所选媒体不一致，未创建文件")
    return candidate


def candidate_filename(candidate: MediaCandidate, *, content_type: str = "", extension: str = "") -> str:
    """A stable safe segment. Never use server Content-Disposition as a path."""
    candidate = validated_candidate(candidate)
    if candidate.kind in STREAM_KINDS:
        suffix = ".mp4"
    else:
        allowed = _EXTENSIONS[candidate.kind]
        mime_suffix = _MIME_EXTENSIONS.get(mime_type(content_type or candidate.mime), "")
        url_suffix = PurePosixPath(unquote(urlsplit(candidate.url).path)).suffix.lower()
        suffix = extension.lower() if extension.lower() in allowed else ""
        suffix = suffix or (mime_suffix if mime_suffix in allowed else "")
        suffix = suffix or (url_suffix if url_suffix in allowed else "")
        if not suffix:
            raise UnsupportedError("媒体格式尚未确认，不能猜测保存文件的扩展名")
    label = candidate.title or PurePosixPath(unquote(urlsplit(candidate.url).path)).stem or "media"
    if PurePosixPath(label).suffix.lower() in _EXTENSIONS.get(candidate.kind, ()):
        label = label[:-len(PurePosixPath(label).suffix)]
    digest = hashlib.sha256((candidate.kind + "\0" + candidate.url).encode("utf-8")).hexdigest()[:12]
    return _safe_segment(label) + "-" + digest + suffix


__all__ = ["DIRECT_KINDS", "STREAM_KINDS", "MEDIA_INTENT_VERSION", "candidate_filename", "candidate_from_spec",
           "create_media_spec", "mime_type", "validated_candidate"]
