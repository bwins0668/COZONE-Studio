"""Pure, fixed music/book intent shared by admission, workers and scheduling.

No field in this mapping is an output path or an HTTP header. The original
payload URL stays in MediaCandidate; work identity deliberately excludes it.
"""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import re
from urllib.parse import urlsplit

COLLECTION_VERSION = 1
COLLECTION_KINDS = frozenset(("music", "ebooks"))
_FIELDS = frozenset(("version", "kind", "provider_id", "item_id", "option_id", "title", "format",
                     "lossless_only", "quality", "availability", "drm", "source_url", "recording_id"))
_PROVIDER = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_FORMAT = re.compile(r"[a-z0-9]{0,16}")
SUPPORTED_BOOK_FORMATS = frozenset(("pdf", "epub", "txt", "mobi", "azw3", "djvu"))
SUPPORTED_AUDIO_FORMATS = frozenset(("", "flac", "wav", "mp3", "m4a", "aac", "ogg", "oga", "opus", "aiff", "aif",
                                    "amr", "wma", "weba", "alac"))


def supports_collection_format(kind, format) -> bool:
    """Report admission's canonical format boundary, without guessing aliases.

    Music's empty format retains the existing MIME-only admission path. This
    capability is separate from verifying a file's encoding or losslessness.
    """
    if not isinstance(kind, str) or not isinstance(format, str):
        return False
    if kind == "music":
        return format in SUPPORTED_AUDIO_FORMATS
    return kind == "ebooks" and format in SUPPORTED_BOOK_FORMATS


def _text(value, label, maximum, *, empty=False):
    if (not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip())
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError(f"聚合下载{label}无效")
    try:
        if len(value.encode("utf-8")) > maximum * 4:
            raise ValueError(f"聚合下载{label}过长")
    except UnicodeError:
        raise ValueError(f"聚合下载{label}编码无效") from None
    return value


def validate_collection(value) -> dict:
    """Return a canonical inert copy; malformed nonempty intent never disappears."""
    if not isinstance(value, Mapping) or set(value) != _FIELDS:
        raise ValueError("聚合下载意图字段无效")
    if type(value["version"]) is not int or value["version"] != COLLECTION_VERSION:
        raise ValueError("聚合下载意图版本无效")
    kind = value["kind"]
    if not isinstance(kind, str) or kind not in COLLECTION_KINDS:
        raise ValueError("聚合下载类型无效")
    provider = _text(value["provider_id"], "来源标识", 64)
    if not _PROVIDER.fullmatch(provider):
        raise ValueError("聚合下载来源标识无效")
    item = _text(value["item_id"], "作品标识", 512)
    option = _text(value["option_id"], "格式标识", 512)
    recording = _text(value["recording_id"], "录音标识", 512, empty=True)
    title = _text(value["title"], "名称", 1024)
    extension = _text(value["format"], "格式", 16, empty=True)
    if not _FORMAT.fullmatch(extension):
        raise ValueError("聚合下载格式无效")
    if not supports_collection_format(kind, extension):
        raise ValueError("当前聚合下载尚不支持这个文件格式")
    if type(value["lossless_only"]) is not bool or (kind != "music" and value["lossless_only"]):
        raise ValueError("聚合下载无损选择无效")
    if value["availability"] != "public" or value["drm"] is not False:
        raise ValueError("该条目不是可匿名保存的完整公开资源")
    source = _text(value["source_url"], "来源页面", 16384, empty=True)
    if source:
        try:
            parsed = urlsplit(source)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname
                    or parsed.username or parsed.password or "\\" in source):
                raise ValueError
            _ = parsed.port
        except ValueError:
            raise ValueError("聚合下载来源页面无效") from None
    quality = value["quality"]
    if quality is not None:
        from .audio_quality import AudioQuality

        quality = AudioQuality.from_dict(quality).to_dict()
    if value["lossless_only"] and (quality is None or quality.get("lossless") is not True):
        raise ValueError("来源没有声明可用的无损版本；未降级为有损或试听")
    if kind == "ebooks" and quality is not None:
        raise ValueError("电子书不接受音乐音质意图")
    return dict(version=COLLECTION_VERSION, kind=kind, provider_id=provider, item_id=item, option_id=option,
                title=title, format=extension, lossless_only=value["lossless_only"], quality=quality,
                availability="public", drm=False, source_url=source, recording_id=recording)


def collection_from_spec(spec) -> dict | None:
    """No key is legacy; an explicit bad key is a refusal, including None/{}."""
    media = getattr(getattr(spec, "options", None), "media", None)
    if not isinstance(media, Mapping) or "collection" not in media:
        return None
    return validate_collection(media["collection"])


def collection_identity(value) -> str | None:
    """Stable active-work identity independent of signatures and random TaskSpec.id."""
    intent = validate_collection(value) if isinstance(value, Mapping) else collection_from_spec(value)
    if intent is None:
        return None
    identity = [intent[key] for key in ("kind", "provider_id", "item_id", "option_id")]
    raw = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "collection:v1:" + hashlib.sha256(raw).hexdigest()


__all__ = ["COLLECTION_VERSION", "COLLECTION_KINDS", "SUPPORTED_AUDIO_FORMATS", "SUPPORTED_BOOK_FORMATS",
           "supports_collection_format", "validate_collection", "collection_from_spec", "collection_identity"]
