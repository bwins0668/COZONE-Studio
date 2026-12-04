"""Pure, bounded media-discovery values; observation is never a transfer verdict.

No settings, filesystem, Qt, SDK or network imports belong in this module.
The original URL, including signed query parameters, is retained for explicit
operations. Use to_dict(redact=True) for diagnostics and default exports.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, replace
import hashlib
import ipaddress
from itertools import islice
import re
from urllib.parse import unquote, urlsplit

KINDS = frozenset({"image", "video", "audio", "subtitle", "document", "hls", "dash", "unknown"})
MAX_CANDIDATES = 512
MAX_OBSERVATIONS = 4096
MAX_URL_BYTES = 8192
MAX_EVIDENCE = 32
MAX_WARNINGS = 64
MAX_NUMBER = (1 << 63) - 1
_REDACTED = "[redacted]"
_URL_IN_TEXT = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)
_MIME = re.compile(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", re.ASCII)
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_EXTENSIONS = {
    "image": frozenset("jpg jpeg jpe png gif webp avif heic heif bmp tiff tif svg ico".split()),
    "video": frozenset("mp4 m4v mov mkv webm avi mpg mpeg ogv flv ts 3gp m2ts".split()),
    "audio": frozenset("mp3 m4a aac flac wav wave ogg oga opus aiff aif alac amr wma weba".split()),
    "subtitle": frozenset("vtt srt ass ssa ttml dfxp lrc sbv".split()),
    "document": frozenset("pdf epub txt mobi azw3 djvu md rtf doc docx odt ods odp ppt pptx xls xlsx csv zip rar 7z".split()),
    "hls": frozenset({"m3u8", "m3u"}),
    "dash": frozenset({"mpd"}),
}
_MIME_KINDS = {
    "application/vnd.apple.mpegurl": "hls",
    "application/x-mpegurl": "hls",
    "audio/mpegurl": "hls",
    "audio/x-mpegurl": "hls",
    "application/dash+xml": "dash",
    "text/vtt": "subtitle",
    "application/x-subrip": "subtitle",
    "application/ttml+xml": "subtitle",
    "text/srt": "subtitle",
    "application/pdf": "document",
    "application/epub+zip": "document",
    "application/msword": "document",
    "application/rtf": "document",
    "text/plain": "document",
    "text/csv": "document",
    "text/markdown": "document",
    "application/ogg": "audio",
}


def _text(value, name: str, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ValueError(f"媒体候选{name}无效或过长")
    try:
        if len(value.encode("utf-8")) > limit:
            raise ValueError(f"媒体候选{name}过长")
    except UnicodeError as exc:
        raise ValueError(f"媒体候选{name}编码无效") from exc
    return value


def _host(host: str) -> str:
    if not host or "%" in host:
        raise ValueError("媒体候选缺少有效主机")
    if ":" in host:
        return "[" + ipaddress.IPv6Address(host).compressed + "]"
    value = host.rstrip(".").encode("idna").decode("ascii").lower()
    if not value or len(value) > 253 or any(not _HOST_LABEL.fullmatch(label) for label in value.split(".")):
        raise ValueError("媒体候选主机无效")
    return value


def _parts(value: str, *, credentials=False):
    _text(value, "URL", MAX_URL_BYTES)
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value) or "\\" in value:
        raise ValueError("媒体候选URL含无效字符")
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("媒体候选仅支持HTTP(S)")
    if not credentials and (parsed.username is not None or parsed.password is not None):
        raise ValueError("媒体候选URL不能包含账号凭据")
    host = _host(parsed.hostname or "")
    port = parsed.port
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("媒体候选URL端口无效")
    return parsed, host, port


def _url(value, *, empty=False) -> str:
    if empty and value == "":
        return ""
    try:
        _parts(value)
    except (AttributeError, TypeError, UnicodeError, ValueError) as exc:
        raise ValueError("媒体候选URL无效") from exc
    return value


def _mime(value: str) -> str:
    value = _text(value, "MIME", 256).split(";", 1)[0].strip().lower()
    if value and not _MIME.fullmatch(value):
        raise ValueError("媒体候选MIME无效")
    return value


def _number(value, name: str, *, zero=False):
    if value is not None and (type(value) is not int or not (0 if zero else 1) <= value <= MAX_NUMBER):
        raise ValueError(f"媒体候选{name}必须为有效整数或null")
    return value


def redact_url(url: str) -> str:
    """Retain only a public origin; paths, query, fragment and userinfo may be secrets."""
    if url == "":
        return ""
    try:
        parsed, host, port = _parts(url, credentials=True)
        authority = host + (f":{port}" if port is not None else "")
        return f"{parsed.scheme.lower()}://{authority}/{_REDACTED}"
    except (AttributeError, TypeError, UnicodeError, ValueError):
        return _REDACTED


def _redact_text(value: str) -> str:
    return _URL_IN_TEXT.sub(lambda match: redact_url(match.group(0)), value)


@dataclass(frozen=True)
class MediaCandidate:
    url: str
    kind: str
    title: str = ""
    mime: str = ""
    source_url: str = ""
    evidence: tuple[str, ...] = ()
    size_bytes: int | None = None
    drm: bool = False
    live: bool = False
    requires_resolution: bool = False
    note: str = ""
    quality: str = ""
    language: str = ""
    bandwidth: int | None = None
    width: int | None = None
    height: int | None = None
    codecs: str = ""
    # Redacted exports are metadata, never a transferable replacement URL.
    redacted: bool = False
    # v0.49 (P5): probed playback seconds; None = unknown. Ranking weighs duration first.
    duration: float | None = None

    def __post_init__(self):
        _url(self.url)
        _url(self.source_url, empty=True)
        if not isinstance(self.kind, str) or self.kind not in KINDS:
            raise ValueError("媒体候选类型无效")
        for name, limit in (("title", 1024), ("note", 2048), ("quality", 128), ("language", 64), ("codecs", 512)):
            _text(getattr(self, name), name, limit)
        object.__setattr__(self, "mime", _mime(self.mime))
        if not isinstance(self.evidence, (tuple, list)) or len(self.evidence) > MAX_EVIDENCE:
            raise ValueError("媒体候选证据必须是有界列表")
        evidence = tuple(dict.fromkeys(_text(item, "证据", 512) for item in self.evidence))
        object.__setattr__(self, "evidence", evidence)
        _number(self.size_bytes, "大小", zero=True)
        for name in ("bandwidth", "width", "height"):
            _number(getattr(self, name), name)
        for name in ("drm", "live", "requires_resolution", "redacted"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"媒体候选{name}必须为布尔值")
        if self.duration is not None and (type(self.duration) not in (int, float)
                                          or not 0 <= self.duration <= 1e9):
            raise ValueError("媒体候选时长无效")

    @property
    def key(self) -> str:
        # Exact signed URLs are distinct. Do not strip signatures or guess identity.
        return "media:" + hashlib.sha256(self.url.encode("utf-8")).hexdigest()

    @property
    def downloadable(self) -> bool:
        """Eligible for explicit admission, not proof of an HTTP/stream transfer."""
        return self.kind != "unknown" and not (self.drm or self.live or self.requires_resolution or self.redacted)

    def to_dict(self, redact: bool = False) -> dict:
        if type(redact) is not bool:
            raise ValueError("媒体候选脱敏开关无效")
        result = {field.name: getattr(self, field.name) for field in fields(self)}
        result["evidence"] = list(self.evidence)
        if redact:
            result["url"] = redact_url(self.url)
            result["source_url"] = redact_url(self.source_url)
            for name in ("title", "note", "quality", "language", "codecs"):
                result[name] = _redact_text(result[name])
            result["evidence"] = [_redact_text(item) for item in self.evidence]
            result["redacted"] = True
        return result

    @classmethod
    def from_dict(cls, value: Mapping) -> MediaCandidate:
        if not isinstance(value, Mapping):
            raise ValueError("媒体候选必须为对象")
        known = {field.name: value[field.name] for field in fields(cls) if field.name in value}
        if "url" not in known or "kind" not in known:
            raise ValueError("媒体候选缺少URL或类型")
        return cls(**known)


@dataclass(frozen=True)
class DiscoveryResult:
    candidates: tuple[MediaCandidate, ...] = ()
    warnings: tuple[str, ...] = ()
    truncated: bool = False

    def __post_init__(self):
        if not isinstance(self.candidates, (tuple, list)) or not isinstance(self.warnings, (tuple, list)):
            raise ValueError("媒体发现结果必须是有界列表")
        if type(self.truncated) is not bool or any(not isinstance(item, MediaCandidate) for item in self.candidates):
            raise ValueError("媒体发现结果类型无效")
        warnings = tuple(_text(item, "警告", 1024) for item in self.warnings[:MAX_WARNINGS])
        object.__setattr__(self, "truncated", self.truncated or len(self.candidates) > MAX_CANDIDATES
                           or len(self.warnings) > MAX_WARNINGS)
        object.__setattr__(self, "candidates", tuple(self.candidates[:MAX_CANDIDATES]))
        object.__setattr__(self, "warnings", warnings)


def _infer_kind(url: str, mime: str) -> str:
    if mime in _MIME_KINDS:
        return _MIME_KINDS[mime]
    for prefix, kind in (("image/", "image"), ("video/", "video"), ("audio/", "audio")):
        if mime.startswith(prefix):
            return kind
    if mime.startswith("application/vnd.openxmlformats-officedocument."):
        return "document"
    path = unquote(urlsplit(url).path).rsplit("/", 1)[-1]
    extension = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    return next((kind for kind, extensions in _EXTENSIONS.items() if extension in extensions), "unknown")


def make_candidate(url, *, kind="", title="", mime="", source_url="", evidence=()) -> MediaCandidate | None:
    """Build a syntactically valid observation; invalid input is not a candidate.

    An explicit known kind can come from a DOM/API fact even for extensionless
    URLs. No DNS, HTTP request, settings access or claim of transfer is performed.
    """
    try:
        if not isinstance(url, str) or not isinstance(kind, str):
            return None
        value = _url(url.strip())
        mime = _mime(mime)
        selected = kind.strip().lower() or _infer_kind(value, mime)
        return MediaCandidate(value, selected, title, mime, source_url, evidence)
    except (TypeError, UnicodeError, ValueError):
        return None


def _merged(left: MediaCandidate, right: MediaCandidate) -> MediaCandidate:
    kind = left.kind
    conflict = kind != right.kind and "unknown" not in (kind, right.kind)
    if kind == "unknown" or (right.kind in ("hls", "dash") and kind not in ("hls", "dash")):
        kind = right.kind
    # A video DOM tag referring to an HLS/DASH manifest is not a contradictory
    # direct-file claim; the manifest-aware engine still validates it.
    if {left.kind, right.kind} & {"hls", "dash"} and {left.kind, right.kind} & {"audio", "video"}:
        conflict = False
    evidence = tuple(dict.fromkeys((*left.evidence, *right.evidence)))[:MAX_EVIDENCE]
    changes = {name: getattr(left, name) or getattr(right, name)
               for name in ("title", "mime", "source_url", "note", "quality", "language", "codecs")}
    for name in ("size_bytes", "bandwidth", "width", "height", "duration"):
        before, after = getattr(left, name), getattr(right, name)
        changes[name] = before if before is not None else after
        if before is not None and after is not None and before != after:
            changes[name] = None
    return replace(left, **changes, kind=kind, evidence=evidence,
                   drm=left.drm or right.drm, live=left.live or right.live,
                   requires_resolution=left.requires_resolution or right.requires_resolution or conflict,
                   redacted=left.redacted or right.redacted)


def merge_candidates(candidates: Iterable[MediaCandidate | None], limit: int = MAX_CANDIDATES) -> tuple:
    """Merge exact URL observations in order, with bounded output and input work.

    At most MAX_OBSERVATIONS inputs are consumed. Callers that need an overflow
    notice must preserve their own snapshot/parse truncation fact.
    """
    if type(limit) is not int or limit < 0:
        raise ValueError("媒体候选数量上限无效")
    limit = min(limit, MAX_CANDIDATES)
    if not limit:
        return ()
    merged, observed_numbers = {}, {}
    for candidate in islice(candidates, MAX_OBSERVATIONS):
        if candidate is None:
            continue
        if not isinstance(candidate, MediaCandidate):
            raise ValueError("媒体合并输入必须为候选对象")
        if candidate.key in merged:
            merged[candidate.key] = _merged(merged[candidate.key], candidate)
        elif len(merged) < limit:
            merged[candidate.key] = candidate
        if candidate.key in merged:
            seen = observed_numbers.setdefault(candidate.key, {})
            for name in ("size_bytes", "bandwidth", "width", "height", "duration"):
                value = getattr(candidate, name)
                if value is not None:
                    seen.setdefault(name, set()).add(value)
    for key, seen in observed_numbers.items():
        conflicts = {name: None for name, values in seen.items() if len(values) > 1}
        if conflicts:
            merged[key] = replace(merged[key], **conflicts)
    return tuple(merged.values())


__all__ = ["MediaCandidate", "DiscoveryResult", "make_candidate", "merge_candidates", "redact_url",
           "KINDS", "MAX_CANDIDATES", "MAX_OBSERVATIONS", "MAX_URL_BYTES"]
