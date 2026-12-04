"""Pure, credential-free intent for explicitly selected browser-session files.

The page and the actual payload address stay in the browser connection manager.
This module stores only the public source page and opaque, short-lived RAM grant
identifiers. Constructing a selection or a spec never opens a profile or pipe.
"""
from __future__ import annotations

from collections.abc import Mapping
import copy
from dataclasses import dataclass, fields
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from urllib.parse import parse_qsl, urlsplit

from .audio_quality import AudioQuality
from .errors import UnsupportedError
from .models import TaskOptions, TaskSpec

CONNECTION_VERSION = 1
MAX_CONNECTION_BYTES = 1024 ** 3
_ID = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_FORMATS = {"music": frozenset(("flac", "wav", "mp3", "m4a", "aac", "ogg", "oga", "opus", "aiff", "aif", "amr",
                                "wma", "weba", "alac")),
            "ebooks": frozenset(("pdf", "epub", "mobi", "azw3", "djvu"))}
_SECRET_QUERY = frozenset(("access_token", "refresh_token", "token", "auth", "authorization", "cookie", "password", "secret", "api_key", "apikey", "signature"))
_PAGE_QUERY = frozenset(("q", "query", "search", "id", "title", "page", "lang", "locale"))


def _text(value, label, limit, *, empty=False):
    if (not isinstance(value, str) or len(value) > limit or (not empty and not value.strip())
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError("连接下载" + label + "无效")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError("连接下载" + label + "编码无效") from None
    return value


def _integer(value, label, maximum, *, minimum=0):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("连接下载" + label + "无效")
    return value


def connection_origin(url):
    """Canonical HTTP(S) origin only; this is data validation, not DNS permission."""
    value = _text(url, "来源地址", 16384)
    if "\\" in value or any(c.isspace() for c in value):
        raise ValueError("连接下载来源地址无效")
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
        if parts.scheme not in ("http", "https") or not host or parts.username is not None or parts.password is not None:
            raise ValueError
        if "%" in host or port == 0:
            raise ValueError
        host = host.rstrip(".").encode("idna").decode("ascii").lower()
        if ":" in host:
            import ipaddress
            host = "[" + str(ipaddress.IPv6Address(host)) + "]"
        elif not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", host):
            raise ValueError
        suffix = "" if port is None or port == (443 if parts.scheme == "https" else 80) else ":" + str(port)
        return parts.scheme + "://" + host + suffix
    except (ValueError, UnicodeError):
        raise ValueError("连接下载来源地址无效") from None


@dataclass(frozen=True)
class ConnectionPreset:
    id: str
    name: str
    kind: str
    description: str
    provider_id: str
    homepage: str
    login_url: str
    requires_login: bool
    identity_verified: bool
    file_hosts: tuple[str, ...] = ()


_PRESETS = (
    ConnectionPreset("archive-music-account", "Internet Archive 音乐会话", "music", "可选连接自己的账号；文件是否可保存以实际访问权限为准。", "archive_music", "https://archive.org", "https://archive.org/account/login", False, True, ("archive.org", "*.archive.org")),
    ConnectionPreset("commons-music-account", "Wikimedia Commons 音乐会话", "music", "公开文件可直接下载；账号为可选连接，文件仅可转到官方上传域名。", "commons_music", "https://commons.wikimedia.org", "https://commons.wikimedia.org/w/index.php?title=Special:UserLogin", False, True, ("upload.wikimedia.org",)),
    ConnectionPreset("musopen-account", "Musopen 会员连接", "music", "需自行登录会员；无损权益以站方账号为准，当前文件在连接后检测。", "musopen", "https://musopen.org/music/", "https://musopen.org/account/login/", True, True),
    ConnectionPreset("archive-books-account", "Internet Archive 电子书会话", "ebooks", "可选连接自己的账号；受借阅或 DRM 保护的文件不在此绕过。", "archive_books", "https://archive.org", "https://archive.org/account/login", False, True, ("archive.org", "*.archive.org")),
    ConnectionPreset("zlibrary-account", "Z-Library（用户指定站点）", "ebooks", "需要自行登录；此域名运营身份未独立确认。", "zlibrary", "https://z-lib.id", "https://z-lib.id/login", True, False),
)


def connection_presets(kind):
    if type(kind) is not str or kind not in _FORMATS:
        raise ValueError("未知连接类型")
    return tuple(p for p in _PRESETS if p.kind == kind)


def _preset_origin(preset):
    return connection_origin(getattr(preset, "homepage", getattr(preset, "origin", "")))


def _file_hosts(preset):
    """Return code-defined hosts only; source-store data cannot add CDN grants."""
    import ipaddress

    values = getattr(preset, "file_hosts", ())
    if type(values) is not tuple or len(values) > 8:
        raise ValueError("连接文件域名策略无效")
    for value in values:
        if (type(value) is not str or value != value.lower() or len(value) > 253
                or any(c in value for c in "/:@%\\") or any(c.isspace() for c in value)):
            raise ValueError("连接文件域名策略无效")
        host = value[2:] if value.startswith("*.") else value
        if ("*" in host or "." not in host or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))
                or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split("."))):
            raise ValueError("连接文件域名策略无效")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError("连接文件域名策略不得使用 IP 地址")
    if values:
        known = next((p for p in _PRESETS if p.id == getattr(preset, "id", None)), None)
        if known is None or values != known.file_hosts or _preset_origin(preset) != _preset_origin(known):
            raise ValueError("连接文件域名只能使用程序预置策略")
    return values


def _file_policy_digest(origin, hosts):
    raw = json.dumps({"version": 1, "origin": origin, "file_hosts": list(hosts)},
                     sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def connection_file_policy_digest(preset):
    return _file_policy_digest(_preset_origin(preset), _file_hosts(preset))


def connection_file_allowed(preset, url):
    """Pure fixed-host URL permission, not DNS resolution or numeric-IP pinning.

    Top-level login/navigation remains exactly origin-bound. This additional
    policy is only for a selected file's HTTPS redirect to a known fixed CDN.
    The browser applies its own URL syntax filter and network resolution; this
    predicate does not establish that a hostname resolves to a public address.
    """
    try:
        source = _preset_origin(preset)
        hosts = _file_hosts(preset)
        target = connection_origin(url)
        if target == source:
            return True
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.port not in (None, 443):
            return False
        host = parts.hostname.rstrip(".").lower()
        for allowed in hosts:
            if allowed.startswith("*."):
                if host.endswith("." + allowed[2:]):
                    return True
            elif host == allowed:
                return True
        return False
    except (TypeError, ValueError, AttributeError):
        return False


@dataclass(frozen=True)
class ConnectionSelection:
    kind: str
    provider_id: str
    item_id: str
    option_id: str
    title: str
    format: str
    mime: str = ""
    size_bytes: int | None = None
    quality: AudioQuality | None = None
    lossless_only: bool = False
    source_url: str = ""
    origin: str = ""
    connection_id: str = ""
    grant_id: str = ""
    request_id: int = 0
    generation: int = 0
    expires_at: float = 0.0
    spec_id: str = ""
    file_policy_digest: str = ""

    def __post_init__(self):
        if type(self.kind) is not str or self.kind not in _FORMATS:
            raise ValueError("连接下载类型无效")
        if not _ID.fullmatch(_text(self.provider_id, "来源标识", 64)):
            raise ValueError("连接下载来源标识无效")
        for key in ("item_id", "option_id"):
            _text(getattr(self, key), "作品或版本标识", 512)
        _text(self.title, "名称", 1024)
        if type(self.format) is not str or self.format not in _FORMATS[self.kind]:
            raise ValueError("连接下载不支持此文件格式")
        _text(self.mime, "文件类型", 128, empty=True)
        if self.mime and not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", self.mime):
            raise ValueError("连接下载文件类型无效")
        if self.size_bytes is not None:
            _integer(self.size_bytes, "文件大小", MAX_CONNECTION_BYTES, minimum=1)
        if type(self.lossless_only) is not bool or self.kind == "ebooks" and self.lossless_only:
            raise ValueError("连接下载无损选择无效")
        quality = self.quality
        if isinstance(quality, Mapping):
            if set(quality) != {f.name for f in fields(AudioQuality)}:
                raise ValueError("连接下载音质字段无效")
            quality = AudioQuality.from_dict(quality)
        if quality is not None and not isinstance(quality, AudioQuality):
            raise ValueError("连接下载音质无效")
        if quality is not None and (self.kind != "music" or quality.verified):
            raise ValueError("连接下载候选不得预先声明文件已核验")
        if self.lossless_only and (quality is None or quality.lossless is not True):
            raise ValueError("连接下载来源未提供可核验无损版本")
        object.__setattr__(self, "quality", quality)
        origin = connection_origin(self.origin)
        parts = urlsplit(self.origin)
        if self.origin != origin or parts.path or parts.query or parts.fragment:
            raise ValueError("连接下载来源必须为精确来源 origin")
        if connection_origin(self.source_url) != origin or urlsplit(self.source_url).fragment:
            raise ValueError("连接下载来源页面不属于所选会话")
        if any(key.strip().casefold().replace("-", "_") not in _PAGE_QUERY
               for key, _ in parse_qsl(urlsplit(self.source_url).query, keep_blank_values=True)):
            raise ValueError("连接下载来源页面不能包含凭据参数")
        for key in ("connection_id", "grant_id", "spec_id"):
            if not _HEX32.fullmatch(_text(getattr(self, key), "会话标识", 32)):
                raise ValueError("连接下载会话标识无效")
        _integer(self.request_id, "请求标识", 2 ** 31 - 1)
        _integer(self.generation, "代际", 2 ** 31 - 1)
        if type(self.expires_at) not in (int, float) or not math.isfinite(self.expires_at) or not 0 < self.expires_at <= 10 ** 12:
            raise ValueError("连接下载过期时间无效")
        object.__setattr__(self, "expires_at", float(self.expires_at))
        if type(self.file_policy_digest) is not str:
            raise ValueError("连接下载文件域名策略标识无效")
        policy = self.file_policy_digest or _file_policy_digest(origin, ())
        if not re.fullmatch(r"[0-9a-f]{64}", policy):
            raise ValueError("连接下载文件域名策略标识无效")
        object.__setattr__(self, "file_policy_digest", policy)

    def to_dict(self):
        return {f.name: (self.quality.to_dict() if f.name == "quality" and self.quality is not None else getattr(self, f.name)) for f in fields(self)}

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, Mapping) or set(value) != {f.name for f in fields(cls)}:
            raise ValueError("连接下载选择字段无效")
        return cls(**dict(value))


def validate_connection_intent(value):
    if not isinstance(value, Mapping) or set(value) != {f.name for f in fields(ConnectionSelection)} | {"version"}:
        raise ValueError("连接下载意图字段无效")
    if type(value["version"]) is not int or value["version"] != CONNECTION_VERSION:
        raise ValueError("连接下载意图版本无效")
    result = ConnectionSelection.from_dict({k: v for k, v in value.items() if k != "version"}).to_dict()
    return dict(version=CONNECTION_VERSION, **result)


def connection_intent_digest(value):
    intent = dict(version=CONNECTION_VERSION, **value.to_dict()) if isinstance(value, ConnectionSelection) else validate_connection_intent(value)
    return hashlib.sha256(json.dumps(intent, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _options_valid(options, proxy):
    if proxy is not None:
        raise UnsupportedError("授权会话下载使用浏览器系统网络；请明确选择直连会话后重试")
    if not isinstance(options, TaskOptions):
        raise UnsupportedError("连接下载选项无效")
    if type(options.speed_limit_kb) is not int or options.speed_limit_kb != 0:
        raise UnsupportedError("授权会话下载暂不支持逐字节限速，请关闭本任务限速后重试")


def _directory(out_dir):
    try:
        value = os.fspath(out_dir)
    except TypeError:
        raise UnsupportedError("请选择有效的绝对保存目录") from None
    if (not isinstance(value, str) or not os.path.isabs(value) or value.startswith(("\\\\", "//"))
            or os.name == "nt" and not re.fullmatch(r"[A-Za-z]:", os.path.splitdrive(value)[0])
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise UnsupportedError("连接下载只接受本机绝对保存目录")
    return os.path.normpath(value)


def create_connection_spec(selection, out_dir, *, selected=False, options=None, ffmpeg=None, proxy=None):
    if selected is not True or not isinstance(selection, ConnectionSelection):
        raise UnsupportedError("请先明确选择会话中要保存的文件")
    if selection.expires_at <= time.monotonic():
        raise UnsupportedError("来源会话选择已过期，请重新读取文件后确认")
    own = copy.deepcopy(options) if options is not None else TaskOptions()
    _options_valid(own, proxy)
    own.images = own.videos = False
    own.audios, own.documents = selection.kind == "music", selection.kind == "ebooks"
    own.bt = own.yt = own.youtube_subtitles = None
    own.media = {"version": CONNECTION_VERSION, "connection": dict(version=CONNECTION_VERSION, **selection.to_dict())}
    return TaskSpec(selection.source_url, "sites", "single", _directory(out_dir), cookies=None, proxy=None,
                    options=own, ffmpeg=ffmpeg, id=selection.spec_id)


def connection_from_spec(spec):
    media = getattr(getattr(spec, "options", None), "media", None)
    if not isinstance(media, Mapping) or "connection" not in media:
        return None
    if (set(media) != {"version", "connection"} or type(media["version"]) is not int
            or media["version"] != CONNECTION_VERSION):
        raise ValueError("连接下载意图不能与匿名媒体任务混用")
    intent = validate_connection_intent(media["connection"])
    if (not isinstance(spec, TaskSpec) or spec.platform != "sites" or spec.kind != "single"
            or spec.cookies is not None or spec.url != intent["source_url"] or spec.id != intent["spec_id"]):
        raise ValueError("连接下载任务与授权选择不匹配")
    _options_valid(spec.options, spec.proxy)
    _directory(spec.out_dir)
    return intent


def connection_identity(value):
    if isinstance(value, ConnectionSelection):
        intent = value.to_dict()
    elif isinstance(value, Mapping):
        intent = validate_connection_intent(value)
    else:
        intent = connection_from_spec(value)
        if intent is None:
            return None
    raw = json.dumps([intent[k] for k in ("kind", "provider_id", "item_id", "option_id")], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "collection:v1:" + hashlib.sha256(raw).hexdigest()


def connection_output_path(spec):
    intent = connection_from_spec(spec)
    if intent is None:
        raise ValueError("不是连接下载任务")
    from .media_admission import _safe_segment

    digest = connection_identity(intent).rsplit(":", 1)[-1][:20]
    basename = _safe_segment(intent["item_id"], 32) + "-" + _safe_segment(intent["option_id"], 32) + "-" + digest + "." + intent["format"]
    return Path(_directory(spec.out_dir)) / intent["kind"] / intent["provider_id"] / basename


__all__ = ["CONNECTION_VERSION", "MAX_CONNECTION_BYTES", "ConnectionPreset", "ConnectionSelection", "connection_presets", "connection_origin", "connection_file_allowed", "connection_file_policy_digest", "validate_connection_intent", "connection_intent_digest", "create_connection_spec", "connection_from_spec", "connection_identity", "connection_output_path"]
