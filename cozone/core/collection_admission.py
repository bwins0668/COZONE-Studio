"""Translate explicitly selected full catalog files into existing sites tasks."""
from __future__ import annotations

import copy
from pathlib import PurePosixPath
import re
from urllib.parse import unquote, urlsplit

from .collection_intent import COLLECTION_VERSION, collection_identity, validate_collection
from .errors import UnsupportedError
from .media_admission import create_media_spec
from .media_discovery import MediaCandidate
from .models import TaskOptions

_MIMES = {"flac": "audio/flac", "wav": "audio/wav", "mp3": "audio/mpeg", "m4a": "audio/mp4",
          "alac": "audio/mp4", "aac": "audio/aac", "ogg": "audio/ogg", "oga": "audio/ogg",
          "opus": "audio/opus", "aiff": "audio/aiff", "aif": "audio/aiff", "weba": "audio/webm",
          "pdf": "application/pdf", "epub": "application/epub+zip", "txt": "text/plain",
          "mobi": "application/x-mobipocket-ebook", "azw3": "application/x-mobipocket-ebook",
          "djvu": "image/vnd.djvu"}
_MIME_FORMATS = {value: key for key, value in _MIMES.items() if key not in ("alac", "oga", "aif")}


def resolve_collection_format(option):
    """Resolve a selected option's format exactly as admission does, without IO.

    This canonicalizes the existing explicit-format, MIME, then URL-suffix
    precedence. Supported-format and file-content checks are separate.
    """
    value = option.format.lower().strip().lstrip(".")
    if not value:
        value = _MIME_FORMATS.get(option.mime.partition(";")[0].lower().strip(), "")
    if not value:
        value = PurePosixPath(unquote(urlsplit(option.url).path)).suffix.lower().lstrip(".")
    return value


def create_collection_spec(item, option, out_dir, *, selected=False, lossless_only=False, options=None,
                           ffmpeg=None, proxy=None):
    """Pure explicit admission; no network, directories, probes or account reads."""
    from .aggregation_models import CatalogItem, DownloadOption

    if selected is not True:
        raise UnsupportedError("请先明确选择要保存的音乐或电子书")
    if not isinstance(item, CatalogItem) or not isinstance(option, DownloadOption):
        raise UnsupportedError("聚合条目或格式无效，请重新选择")
    if (item.kind not in ("music", "ebooks") or item.redacted or item.provider_id != option.provider_id
            or item.item_id != option.item_id or not option.downloadable):
        raise UnsupportedError("条目与选中格式不一致，或该格式不是可保存的完整公开资源")
    if type(lossless_only) is not bool:
        raise UnsupportedError("聚合下载无损选择无效")
    quality = option.quality.to_dict() if option.quality is not None else None
    intent = dict(version=COLLECTION_VERSION, kind=item.kind, provider_id=item.provider_id, item_id=item.item_id,
                  option_id=option.option_id, title=re.sub(r"\s+", " ", item.title).strip(),
                  format=resolve_collection_format(option),
                  lossless_only=lossless_only,
                  quality=quality, availability=option.availability, drm=option.drm,
                  source_url=option.source_url or item.source_url, recording_id=option.recording_id)
    try:
        intent = validate_collection(intent)
        if item.kind == "ebooks" and option.size_bytes is not None:
            from .ebook_validation import ebook_file_size_limit

            if option.size_bytes > ebook_file_size_limit(intent["format"]):
                raise ValueError("所选电子书超过该格式的大小验证上限")
        source_evidence = (entry for entry in (*item.evidence, *option.evidence)
                           if len(entry) <= 512 and not any(char in entry for char in "\r\n\t"))
        evidence = tuple(dict.fromkeys(("collection:" + item.kind, collection_identity(intent),
                                        *source_evidence)))[:32]
        candidate = MediaCandidate(option.url, "audio" if item.kind == "music" else "document",
            title=item.title, mime=option.mime or _MIMES.get(intent["format"], ""), source_url=intent["source_url"],
            evidence=evidence, size_bytes=option.size_bytes)
    except (TypeError, ValueError) as error:
        raise UnsupportedError(str(error)) from None
    if options is not None and not isinstance(options, TaskOptions):
        raise UnsupportedError("聚合下载选项无效")
    own = copy.deepcopy(options) if options is not None else TaskOptions()
    # This explicit workspace selection determines type; shared speed/space/
    # size policy remains intact and no unrelated extractor type is enabled.
    own.images = own.videos = False
    own.audios, own.documents = item.kind == "music", item.kind == "ebooks"
    spec = create_media_spec(candidate, out_dir, selected=True, options=own, ffmpeg=ffmpeg, proxy=proxy)
    spec.options.media["collection"] = intent
    return spec


__all__ = ["create_collection_spec", "resolve_collection_format"]
