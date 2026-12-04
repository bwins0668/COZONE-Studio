"""Pure shared content-type intent, independent of accounts, Qt and extractor SDKs.

The four switches select final saved resources. Audio tracks inside an ordinary
video file do not make that file an audio-only selection. Captured subtitles use
the documents switch; this never enables YouTube's optional subtitle download.
"""
from __future__ import annotations

from collections.abc import Mapping
import copy
import json
from pathlib import PurePath
import re

IMAGE_EXTS = frozenset({'jpg', 'jpeg', 'jpe', 'png', 'webp', 'gif', 'heic', 'heif', 'bmp', 'avif', 'tif',
                        'tiff', 'svg', 'psd'})
VIDEO_EXTS = frozenset({'mp4', 'mov', 'm4v', 'webm', 'mkv', 'flv', 'ts', 'avi', 'wmv', '3gp', 'ogv',
                        'ogm', 'mpeg', 'mpg'})
AUDIO_EXTS = frozenset({'mp3', 'm4a', 'aac', 'flac', 'ogg', 'oga', 'opus', 'wav', 'weba', 'aiff', 'aif',
                        'alac', 'amr', 'wma'})
SUBTITLE_EXTS = frozenset({'vtt', 'srt', 'ass', 'ssa', 'ttml', 'dfxp', 'lrc', 'sbv'})
DOCUMENT_EXTS = frozenset({'pdf', 'epub', 'txt', 'md', 'rtf', 'doc', 'docx', 'odt', 'ppt', 'pptx', 'xls',
                           'xlsx', 'csv', 'zip', 'rar', '7z'})
KINDS = ('image', 'video', 'audio', 'document')
_FLAGS = {'image': 'images', 'video': 'videos', 'audio': 'audios', 'document': 'documents', 'subtitle': 'documents'}
_TEMP_FORMAT = re.compile(r'\.f(?:\d+(?:-[a-z0-9]+)*|a|v|audio|video)\.[a-z0-9]{2,8}$', re.I)
_SECRET_KEYS = frozenset({'cookie', 'cookies', 'set-cookie', 'authorization', 'proxy-authorization',
                          'auth', 'password', 'credentials'})
_HEADER_FIELDS = frozenset({'headers', 'request-headers', 'response-headers', 'http-headers'})
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


def _get(options, name, default=True):
    value = options.get(name, default) if isinstance(options, Mapping) else getattr(options, name, default)
    return value if isinstance(value, bool) else default


def kind_enabled(options, kind: str) -> bool:
    """Whether a final resource kind is selected; unknown kinds are not admitted."""
    kind = str(kind or '').lower()
    if kind in ('hls', 'dash'):
        return _get(options, 'videos') or _get(options, 'audios')
    return _get(options, _FLAGS[kind]) if kind in _FLAGS else False


def has_selection(options) -> bool:
    return any(kind_enabled(options, kind) for kind in KINDS)


def kind_for_extension(extension: str) -> str:
    """Classify a filename or extension without filesystem or URL access."""
    value = str(extension or '').lower()
    name = PurePath(value).name
    ext = name.rsplit('.', 1)[-1]
    if ext in VIDEO_EXTS and name.endswith('.og-audio.' + ext):
        return 'audio'  # writer-owned final type marker; the container extension is retained
    for kind, values in (('image', IMAGE_EXTS), ('video', VIDEO_EXTS), ('audio', AUDIO_EXTS),
                         ('subtitle', SUBTITLE_EXTS), ('document', DOCUMENT_EXTS)):
        if ext in values:
            return kind
    return 'unknown'


def mark_audio_filename(name: str) -> str:
    """Keep an ambiguous audio container distinct from a video's final file."""
    text = str(name)
    stem, dot, extension = text.rpartition('.')
    if dot and extension.lower() in VIDEO_EXTS and not stem.lower().endswith('.og-audio'):
        return stem + '.og-audio.' + extension
    return text


def audio_output_template(options, template: str) -> str:
    """Give audio-only extractor outputs a stable type marker and original container.

    This also prevents an existing audio WebM from occupying the path of a later
    video WebM with the same work ID/title. Defaults are byte-for-byte unchanged.
    """
    if kind_enabled(options, 'audio') and not kind_enabled(options, 'video'):
        suffix = '.%(ext)s'
        if not template.endswith(suffix):
            raise ValueError('音频输出模板必须保留容器扩展名')
        stem = template[:-len(suffix)]
        return template if stem.endswith('.og-audio') else stem + '.og-audio' + suffix
    return template


def is_temporary_media(name: str) -> bool:
    low = str(name or '').lower()
    return (low.endswith(('.part', '.part.json', '.ytdl', '.temp', '.tmp', '.ogstream'))
            or bool(re.search(r'\.part-frag\d+$', low)) or bool(_TEMP_FORMAT.search(low)))


def gallery_filter(options) -> str:
    """gallery-dl's final-file filter; unfamiliar extensions remain documents.

    The default all-types case deliberately leaves the extractor's own policy
    unchanged. When documents are off, only recognized selected extensions pass.
    """
    known = (('image', IMAGE_EXTS), ('video', VIDEO_EXTS), ('audio', AUDIO_EXTS))
    extension = "str(locals().get('extension') or '').lower().lstrip('.')"
    if kind_enabled(options, 'document'):
        blocked = sorted(set().union(*(values for kind, values in known if not kind_enabled(options, kind))))
        return extension + ' not in ' + repr(tuple(blocked)) if blocked else ''
    allowed = sorted(set().union(*(values for kind, values in known if kind_enabled(options, kind))))
    return extension + ' in ' + repr(tuple(allowed)) if allowed else 'False'


def _audio_info(info: dict) -> bool:
    selected = [row for row in info.get('requested_formats') or () if isinstance(row, dict)]
    if selected:
        return all(_audio_info(row) for row in selected)
    if info.get('vcodec') == 'none':
        return True
    return kind_for_extension(str(info.get('ext') or '')) == 'audio' and not (
        info.get('vcodec') not in (None, '', 'none'))


def ytdl_filter(options):
    """A match_filter for final A/V intent, to compose with existing guards."""
    def check(info, *, incomplete=False):
        if incomplete or info.get('_type') in ('url', 'url_transparent', 'playlist'):
            return None
        videos, audios = kind_enabled(options, 'video'), kind_enabled(options, 'audio')
        if videos and audios:
            return None
        audio = _audio_info(info)
        if audio:
            return None if audios else '未选择音频，已跳过该音频资源'
        if videos:
            return None
        # An audio-only request may take an actual audio-only format of a video
        # page, but never fall back to saving the video itself.
        if audios and not info.get('requested_formats') and any(
                _audio_info(row) for row in info.get('formats') or () if isinstance(row, dict)):
            return None
        return '未选择视频，且没有可用的独立音轨' if audios else '未选择音频或视频，已跳过该媒体资源'
    return check


def ytdl_options(options) -> dict:
    """Only format intent; callers retain their own owner/date/size filters."""
    if kind_enabled(options, 'audio') and not kind_enabled(options, 'video'):
        return {'format': 'bestaudio'}
    return {}


def clean_media_payload(value) -> dict:
    """Copy bounded JSON data, preserving invalid intent as a safe refusal marker.

    Only a genuine empty dictionary means an ordinary task. An explicitly bad
    captured candidate must not downgrade into that ordinary-task path after a
    worker JSON round trip. No part of rejected cookie/auth data is retained.
    """
    if not isinstance(value, dict):
        return {'version': 0, 'selected': False}
    # When browser_takeover already externalized its secret headers under an opaque
    # takeover_token, strip only the in-memory secret headers before JSON persistence so
    # cookie-authenticated worker tasks survive round trips without ever writing secrets.
    bt = value.get('browser_takeover')
    if isinstance(bt, dict) and isinstance(bt.get('takeover_token'), str) and bt['takeover_token'].strip():
        clean_copy = copy.deepcopy(value)
        hdrs = clean_copy['browser_takeover'].get('headers')
        if isinstance(hdrs, dict):
            clean_copy['browser_takeover']['headers'] = {
                k: v for k, v in hdrs.items()
                if not (isinstance(k, str) and k.strip().casefold().replace('_', '-') in _SECRET_KEYS)
            }
        value = clean_copy
    count = 0

    def visit(item, depth=0):
        nonlocal count
        count += 1
        if depth > 12 or count > 1024:
            raise ValueError('media candidate exceeds bounds')
        if isinstance(item, dict):
            if len(item) > 128 or any(not isinstance(key, str) or len(key) > 128
                                     or key.strip().casefold().replace('_', '-') in _SECRET_KEYS for key in item):
                raise ValueError('invalid media candidate mapping')
            for key, value in item.items():
                if key.strip().casefold().replace('_', '-') in _HEADER_FIELDS:
                    if not isinstance(value, dict) or any(
                            not isinstance(name, str) or not _HEADER_NAME.fullmatch(name)
                            or not isinstance(content, str) or any(c in content for c in '\r\n\0')
                            for name, content in value.items()):
                        raise ValueError('invalid media candidate headers')
            return {key: visit(child, depth + 1) for key, child in item.items()}
        if isinstance(item, (list, tuple)):
            if len(item) > 128:
                raise ValueError('media candidate list exceeds bounds')
            return [visit(child, depth + 1) for child in item]
        if isinstance(item, str) and len(item) > 16384:
            raise ValueError('media candidate string exceeds bounds')
        if item is None or isinstance(item, (str, bool, int, float)):
            return item
        raise ValueError('media candidate must be JSON data')

    try:
        result = visit(value)
        if len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode('utf-8')) > 65536:
            return {'version': 0, 'selected': False}
        return copy.deepcopy(result)
    except (ValueError, TypeError, OverflowError, RecursionError):
        return {'version': 0, 'selected': False}
