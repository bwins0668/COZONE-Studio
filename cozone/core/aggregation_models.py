"""Bounded aggregation values; a catalogue entry is not a download verdict.

There is no network, settings or filesystem access here. Operational ``to_dict``
keeps signed URLs. Use ``to_export_dict`` for diagnostics and ordinary exports;
its redacted values cannot be admitted as downloadable resources again.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
import hashlib
from itertools import islice
import json
import math
import re
from urllib.parse import unquote, urlsplit

from .audio_quality import AudioQuality, bitrate_comparison_group, quality_rank
from .media_discovery import MediaCandidate, redact_url

KINDS = frozenset(("music", "ebooks"))
AVAILABILITIES = frozenset(("public", "preview", "needs_auth", "protected", "unavailable"))
MAX_ITEMS = 100
MAX_OPTIONS = 256
MAX_TEXT_BYTES = 16384
MAX_NUMBER = (1 << 63) - 1
_PROVIDER = re.compile(r"[a-z][a-z0-9_.-]{0,63}", re.ASCII)
_MIME = re.compile(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", re.ASCII)
_URL_IN_TEXT = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)
_PAGE_MIMES = frozenset(("text/html", "application/xhtml+xml"))
_LOGIN_PARTS = frozenset(("login", "signin", "sign-in", "signup", "sign-up", "register", "login.php",
                          "login.html", "signin.php", "signin.html", "authenticate", "authentication"))


def _text(value, name, maximum=1024, *, required=False):
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise ValueError(f"聚合{name}必须为有界文本")
    try:
        if len(value.encode("utf-8")) > maximum:
            raise ValueError(f"聚合{name}过长")
    except UnicodeError as error:
        raise ValueError(f"聚合{name}编码无效") from error
    if any(ord(char) < 32 and char not in "\t\n\r" for char in value) or "\x7f" in value:
        raise ValueError(f"聚合{name}含无效控制字符")
    if required and not value.strip():
        raise ValueError(f"聚合{name}不能为空")
    return value


def _identifier(value, name):
    _text(value, name, 1024, required=True)
    if any(char in value for char in "\r\n\t"):
        raise ValueError(f"聚合{name}不能包含换行")
    return value


def _provider(value):
    if not isinstance(value, str) or not _PROVIDER.fullmatch(value):
        raise ValueError("聚合来源ID无效")
    return value


def _kind(value):
    if not isinstance(value, str) or value not in KINDS:
        raise ValueError("聚合内容类型无效")
    return value


def _boolean(value, name):
    if type(value) is not bool:
        raise ValueError(f"聚合{name}必须为布尔值")
    return value


def _url(value, name):
    _text(value, name, 8192)
    if value:
        # Reuse the existing pure HTTP(S)/host/port/credential checks, not its
        # transport. Literal private addresses remain transport's responsibility.
        try:
            MediaCandidate(value, "unknown")
        except (TypeError, ValueError, UnicodeError) as error:
            raise ValueError(f"聚合{name}必须为不含凭据的HTTP(S)地址") from error
    return value


def _texts(value, name, maximum=32, item_limit=512):
    if not isinstance(value, (list, tuple)) or len(value) > maximum:
        raise ValueError(f"聚合{name}必须为有界列表")
    return tuple(dict.fromkeys(_text(item, name, item_limit) for item in value))


def _number(value, name, maximum=MAX_NUMBER):
    if value is not None and (type(value) is not int or not 0 <= value <= maximum):
        raise ValueError(f"聚合{name}必须为有效整数或null")
    return value


def _identity(prefix, values):
    raw = json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return prefix + hashlib.sha256(raw).hexdigest()


def _safe_text(value):
    return _URL_IN_TEXT.sub(lambda match: redact_url(match.group(0)), value)


def _safe_values(value):
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, list):
        return [_safe_values(item) for item in value]
    if isinstance(value, dict):
        return {key: _safe_values(item) for key, item in value.items()}
    return value


def _mapping(value, cls):
    if not isinstance(value, Mapping) or len(value) > len(fields(cls)):
        raise ValueError("聚合数据必须为有界对象")
    names = {field.name for field in fields(cls)}
    if any(not isinstance(key, str) or key not in names for key in value):
        raise ValueError("聚合数据包含未知字段")
    return dict(value)


def _plain(value, redact):
    _boolean(redact, "脱敏开关")
    result = {field.name: getattr(value, field.name) for field in fields(value)}
    for key, item in result.items():
        if isinstance(item, tuple):
            result[key] = list(item)
    return result


@dataclass(frozen=True)
class ProviderInfo:
    id: str
    name: str
    kind: str
    homepage: str = ""
    description: str = ""
    supports_search: bool = True
    enabled: bool = True

    def __post_init__(self):
        _provider(self.id)
        _text(self.name, "来源名称", 256, required=True)
        _kind(self.kind)
        _url(self.homepage, "来源主页")
        _text(self.description, "来源说明", 4096)
        _boolean(self.supports_search, "可搜索状态")
        _boolean(self.enabled, "启用状态")

    def to_dict(self, redact: bool = False) -> dict:
        result = _plain(self, redact)
        if redact:
            result["homepage"] = redact_url(self.homepage)
            result["name"] = _safe_text(self.name)
            result["description"] = _safe_text(self.description)
        return result

    def to_export_dict(self) -> dict:
        return self.to_dict(redact=True)

    @classmethod
    def from_dict(cls, value: Mapping) -> ProviderInfo:
        try:
            return cls(**_mapping(value, cls))
        except TypeError as error:
            raise ValueError("聚合来源缺少必需字段") from error


@dataclass(frozen=True)
class CatalogItem:
    provider_id: str
    item_id: str
    kind: str
    title: str
    creators: tuple[str, ...] = ()
    album: str = ""
    year: str = ""
    duration: float | None = None
    language: str = ""
    isbn: str = ""
    source_url: str = ""
    description: str = ""
    license: str = ""
    artwork_url: str = ""
    formats: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    redacted: bool = False

    def __post_init__(self):
        _provider(self.provider_id)
        _identifier(self.item_id, "作品ID")
        _kind(self.kind)
        _text(self.title, "作品名称", 2048, required=True)
        for name, maximum in (("album", 1024), ("year", 64), ("language", 128), ("isbn", 128),
                              ("description", MAX_TEXT_BYTES), ("license", 2048)):
            _text(getattr(self, name), name, maximum)
        if self.duration is not None:
            if (type(self.duration) not in (int, float) or not 0 <= self.duration <= 365 * 86400
                    or not math.isfinite(self.duration)):
                raise ValueError("聚合时长必须为有界有限数字或null")
        _url(self.source_url, "作品页面")
        _url(self.artwork_url, "封面地址")
        for name, maximum, item_limit in (("creators", 32, 512), ("formats", 32, 128), ("evidence", 32, 1024)):
            object.__setattr__(self, name, _texts(getattr(self, name), name, maximum, item_limit))
        _boolean(self.redacted, "脱敏状态")

    @property
    def key(self) -> str:
        return _identity("catalog:", [self.kind, self.provider_id, self.item_id])

    def to_dict(self, redact: bool = False) -> dict:
        result = _plain(self, redact)
        if redact:
            for name in ("source_url", "artwork_url"):
                result[name] = redact_url(result[name])
            result = _safe_values(result)
            result["redacted"] = True
        return result

    def to_export_dict(self) -> dict:
        return self.to_dict(redact=True)

    @classmethod
    def from_dict(cls, value: Mapping) -> CatalogItem:
        try:
            return cls(**_mapping(value, cls))
        except TypeError as error:
            raise ValueError("聚合作品缺少必需字段") from error


@dataclass(frozen=True)
class DownloadOption:
    provider_id: str
    item_id: str
    option_id: str
    title: str = ""
    url: str = ""
    format: str = ""
    mime: str = ""
    size_bytes: int | None = None
    quality: AudioQuality | None = None
    availability: str = "unavailable"
    source_url: str = ""
    license: str = ""
    is_original: bool = True
    drm: bool = False
    evidence: tuple[str, ...] = ()
    note: str = ""
    redacted: bool = False
    recording_id: str = ""

    def __post_init__(self):
        _provider(self.provider_id)
        _identifier(self.item_id, "作品ID")
        _identifier(self.option_id, "文件选项ID")
        if self.recording_id:
            _identifier(self.recording_id, "录音ID")
        else:
            _text(self.recording_id, "录音ID", 1024)
        for name, maximum in (("title", 2048), ("format", 128), ("license", 2048), ("note", 4096)):
            _text(getattr(self, name), name, maximum)
        _url(self.url, "文件地址")
        _url(self.source_url, "作品页面")
        mime = _text(self.mime, "MIME", 256).partition(";")[0].strip().lower()
        if mime and not _MIME.fullmatch(mime):
            raise ValueError("聚合MIME无效")
        object.__setattr__(self, "mime", mime)
        _number(self.size_bytes, "文件大小")
        if self.quality is not None and not isinstance(self.quality, AudioQuality):
            raise ValueError("聚合音质必须为AudioQuality或null")
        if not isinstance(self.availability, str) or self.availability not in AVAILABILITIES:
            raise ValueError("聚合可用状态无效")
        for name in ("is_original", "drm", "redacted"):
            _boolean(getattr(self, name), name)
        object.__setattr__(self, "evidence", _texts(self.evidence, "来源证据", 32, 1024))

    @property
    def key(self) -> str:
        return _identity("option:", [self.provider_id, self.item_id, self.option_id])

    def _file_address(self) -> bool:
        if (not self.url or self.drm or self.redacted or self.mime in _PAGE_MIMES
                or self.format.strip().lower() in ("html", "htm", "xhtml")):
            return False
        parsed = urlsplit(self.url)
        parts = [unquote(part).casefold() for part in parsed.path.split("/") if part]
        if any(part in _LOGIN_PARTS for part in parts):
            return False
        # No suffix guessing: an opaque endpoint needs an actual format/MIME
        # assertion from a provider before it is offered as a file candidate.
        return bool(self.format.strip() or self.mime)

    @property
    def downloadable(self) -> bool:
        return self.availability == "public" and self._file_address()

    def to_dict(self, redact: bool = False) -> dict:
        result = _plain(self, redact)
        result["quality"] = self.quality.to_dict() if self.quality is not None else None
        if redact:
            for name in ("url", "source_url"):
                result[name] = redact_url(result[name])
            result = _safe_values(result)
            result["redacted"] = True
        return result

    def to_export_dict(self) -> dict:
        return self.to_dict(redact=True)

    @classmethod
    def from_dict(cls, value: Mapping) -> DownloadOption:
        known = _mapping(value, cls)
        quality = known.get("quality")
        if quality is not None:
            known["quality"] = AudioQuality.from_dict(quality)
        try:
            return cls(**known)
        except TypeError as error:
            raise ValueError("聚合文件选项缺少必需字段") from error


@dataclass(frozen=True)
class SearchPage:
    provider_id: str
    items: tuple[CatalogItem, ...] = ()
    next_cursor: str = ""
    warnings: tuple[str, ...] = ()
    truncated: bool = False

    def __post_init__(self):
        _provider(self.provider_id)
        if not isinstance(self.items, (list, tuple)) or len(self.items) > MAX_ITEMS:
            raise ValueError("聚合搜索条目必须为有界列表")
        if any(not isinstance(item, CatalogItem) or item.provider_id != self.provider_id for item in self.items):
            raise ValueError("聚合搜索条目来源不一致")
        if len({item.key for item in self.items}) != len(self.items):
            raise ValueError("聚合搜索页包含重复作品")
        object.__setattr__(self, "items", tuple(self.items))
        _text(self.next_cursor, "翻页游标", 8192)
        object.__setattr__(self, "warnings", _texts(self.warnings, "警告", 32, 2048))
        _boolean(self.truncated, "截断状态")

    def to_dict(self, redact: bool = False) -> dict:
        result = _plain(self, redact)
        result["items"] = [item.to_dict(redact=redact) for item in self.items]
        if redact:
            result["next_cursor"] = ""
            result["warnings"] = [_safe_text(item) for item in self.warnings]
        return result

    def to_export_dict(self) -> dict:
        return self.to_dict(redact=True)

    @classmethod
    def from_dict(cls, value: Mapping) -> SearchPage:
        known = _mapping(value, cls)
        items = known.get("items", ())
        if not isinstance(items, (list, tuple)) or len(items) > MAX_ITEMS:
            raise ValueError("聚合搜索条目必须为有界列表")
        known["items"] = tuple(CatalogItem.from_dict(item) for item in items)
        try:
            return cls(**known)
        except TypeError as error:
            raise ValueError("聚合搜索页缺少来源ID") from error


def select_best_option(options: Iterable[DownloadOption], *, lossless_only: bool = True,
                       allow_preview: bool = False) -> DownloadOption | None:
    """Select within one recording, preferring comparable lossy source bitrates.

    Explicit ``allow_preview`` may return a preview for display, but it does not
    change its availability or ``downloadable`` into a public full-file verdict.
    Bitrates only distinguish declared lossy variants with the same known codec,
    sample rate and channel count, without changing existing access, original or
    verification preferences. Unknown facts retain the existing stable tie.
    """
    _boolean(lossless_only, "仅无损开关")
    _boolean(allow_preview, "试听开关")
    if isinstance(options, (str, bytes, Mapping)):
        raise ValueError("聚合文件选项必须为有界集合")
    try:
        values = tuple(islice(iter(options), MAX_OPTIONS + 1))
    except TypeError as error:
        raise ValueError("聚合文件选项必须为有界集合") from error
    if len(values) > MAX_OPTIONS or any(not isinstance(item, DownloadOption) for item in values):
        raise ValueError("聚合文件选项必须为有界DownloadOption集合")
    if len({(item.provider_id, item.item_id) for item in values}) > 1:
        raise ValueError("最高音质只能在同一来源同一作品中选择")
    if len({item.recording_id for item in values}) > 1:
        raise ValueError("最高音质只能在同一录音中选择，请先按曲目分组")
    candidates = [item for item in values if item._file_address()
                  and (item.availability == "public" or (allow_preview and item.availability == "preview"))
                  and (not lossless_only or (item.quality is not None and item.quality.lossless is True))]
    if not candidates:
        return None
    # Remove only a strictly dominated, comparable source variant. This does not
    # compare different codecs or infer zero for missing bitrate/layout values.
    groups = {}
    for item in candidates:
        group = bitrate_comparison_group(item.quality)
        if group is not None:
            key = item.availability, item.is_original, item.quality.verified, group
            groups[key] = max(groups.get(key, 0), item.quality.bitrate)
    candidates = [item for item in candidates if (
        (group := bitrate_comparison_group(item.quality)) is None
        or item.quality.bitrate == groups[item.availability, item.is_original, item.quality.verified, group])]
    # Lossless facts precede original/derivative preference: a lossy original
    # cannot silently displace an available lossless option. Remaining quality
    # comparisons are delegated to the independent quality contract.
    return max(candidates, key=lambda item: (item.availability == "public",
               item.quality is not None and item.quality.lossless is True,
               item.is_original, quality_rank(item.quality or AudioQuality()), item.option_id))
