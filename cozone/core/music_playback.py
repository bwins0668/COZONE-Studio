"""在线播放的纯逻辑：音质档位偏好、可播放文件挑选、播放队列步进。

音乐页把青听目录条目直接交给匿名网关解析一个可流式播放的地址；普通来源则先
读取详情再挑一个公开音频文件。这里只放不碰网络、不碰 Qt 的判定，方便回归。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import math
from pathlib import Path
import random
import re
import time
from typing import Any
from urllib.parse import urlsplit

from . import durable as _durable
from .aggregation_models import DownloadOption
from .audio_quality import AudioQuality

# 青听网关的四个基础档位；沉浸/母带等极端档位仍留在下载菜单里。
PREFERENCES = (("auto", "自动（高品）"), ("standard", "标准"), ("exhigh", "高品"),
               ("lossless", "无损"), ("hires", "Hi-Res"))
LEVEL_NAMES = {"standard": "标准音质", "exhigh": "高品 320k", "lossless": "无损", "hires": "Hi-Res"}
# 每个偏好的回落顺序：宁可降一档，也不让可以播放的曲目变成“无法播放”。
LEVEL_ORDERS = {
    "auto": ("exhigh", "standard", "lossless", "hires"),
    "standard": ("standard", "exhigh", "lossless", "hires"),
    "exhigh": ("exhigh", "standard", "lossless", "hires"),
    "lossless": ("lossless", "exhigh", "standard", "hires"),
    "hires": ("hires", "lossless", "exhigh", "standard"),
}
# 只有这四条青听线路能直接向匿名网关解析；汽水/小粉没有接入。
# 注意 QQ 线路在网关里的 source 是 "qq"，而 provider_id 是 qing_tx。
QING_SOURCES = {"qing_wy": "wy", "qing_tx": "qq", "qing_kg": "kg", "qing_kw": "kw"}
MODES = (("list", "列表循环"), ("one", "单曲循环"), ("shuffle", "随机播放"))
_AUDIO_MIME = re.compile(r"^audio/[a-z0-9.+-]+$", re.IGNORECASE)
_OGG_MIME = frozenset(("application/ogg", "application/x-ogg"))
PLAYABLE_FORMATS = frozenset(("mp3", "flac", "m4a", "aac", "ogg", "oga", "opus", "wav", "wma", "ape"))


class PlaybackError(ValueError):
    """一句可以直接显示给用户的播放失败原因。"""


def order_for(preference: str) -> tuple[str, ...]:
    """偏好档位的回落顺序；未知偏好按“自动”。"""
    return LEVEL_ORDERS.get(str(preference or "").strip().lower(), LEVEL_ORDERS["auto"])


def level_label(level: str) -> str:
    return LEVEL_NAMES.get(str(level or "").strip().lower(), "在线播放")


def streamable(option: DownloadOption) -> bool:
    """这一条文件地址能否直接交给播放器：公开、有地址、音频 MIME / 格式明确。"""
    if option.availability != "public" or option.drm or option.redacted or not option.url:
        return False
    try:
        parsed = urlsplit(option.url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    mime = option.mime.lower()
    return bool(_AUDIO_MIME.match(mime) or mime in _OGG_MIME or option.format.strip().lower() in PLAYABLE_FORMATS)


def option_level(option: DownloadOption) -> str:
    """把任意来源的文件归到四个可播放档位之一。"""
    quality = option.quality
    if quality is not None:
        if quality.lossless is True:
            if (quality.bit_depth and quality.bit_depth > 16) or (quality.sample_rate and quality.sample_rate > 48000):
                return "hires"
            return "lossless"
        if quality.bitrate and quality.bitrate >= 256000:
            return "exhigh"
        return "standard"
    name = (option.format or "").strip().lower()
    if name in ("flac", "wav", "ape"):
        return "lossless"
    return "standard"


def pick_stream_option(options, preference: str = "auto") -> DownloadOption | None:
    """按偏好挑一个可播放文件；同档优先原始文件，再看音质和体积。"""
    usable = [option for option in options if isinstance(option, DownloadOption) and streamable(option)]
    if not usable:
        return None
    by_level = {}
    for option in usable:
        by_level.setdefault(option_level(option), []).append(option)
    for level in order_for(preference):
        group = by_level.get(level)
        if group:
            return max(group, key=lambda option: (option.is_original, _rank(option), -(option.size_bytes or 0)))
    return max(usable, key=_rank)


def _rank(option: DownloadOption):
    quality = option.quality
    if quality is None:
        return (0, 0)
    return (1 if quality.lossless else 0, quality.bitrate or 0)


_FORMATS = {
    "flac": ("FLAC", "audio/flac", "flac", True),
    "mp3": ("MP3", "audio/mpeg", "mp3", False),
    "m4a": ("M4A", "audio/mp4", "aac", False),
    "aac": ("AAC", "audio/aac", "aac", False),
    "ogg": ("OGG", "audio/ogg", "vorbis", False),
    "opus": ("OPUS", "audio/ogg", "opus", False),
    "wav": ("WAV", "audio/wav", "pcm_s16le", True),
    "ape": ("APE", "audio/x-ape", "ape", True),
}


def option_from_url(item, url, level, source):
    """把网关直链变成下载选项；扩展名不在已知音频里时返回 None。"""
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    name = path.rsplit("/", 1)[-1].lower()
    extension = name.rsplit(".", 1)[-1] if "." in name else ""
    meta = _FORMATS.get(extension)
    if meta is None:
        return None
    fmt, mime, codec, lossless = meta
    label = level_label(level)
    if not lossless and level in ("lossless", "hires"):
        # 网关降档返回有损文件时不冒充无损。
        label = fmt
    quality = AudioQuality(codec=codec, container=extension, lossless=lossless, label=label, verified=False)
    return DownloadOption(
        item.provider_id, item.item_id, "batch-%s" % level, title=item.title, url=url,
        format=fmt, mime=mime, quality=quality, availability="public", source_url=item.source_url,
        is_original=True, evidence=("qing:gateway", "source:level:" + level,
                                   "source:reported_metadata_not_file_verified"),
        recording_id="gw:%s:%s" % (source, item.item_id))


def resolve_download_option(item, preference, gateway, *, stop=None, timeout=12):
    """批量下载用：只解析一个档位就返回 DownloadOption，不跑完整音质阶梯。"""
    source = QING_SOURCES.get(item.provider_id)
    if source is None or gateway is None:
        raise PlaybackError("该来源不支持批量解析")
    last = ""
    per_tier_cap = min(float(timeout), 4.5)
    deadline = time.monotonic() + 18.0
    for level in order_for(preference):
        if callable(stop) and stop():
            raise PlaybackError("已取消解析")
        left = deadline - time.monotonic()
        if left <= 0.5:
            break
        try:
            data = gateway.resolve(source, item.item_id, level, cancel=stop, timeout=min(per_tier_cap, left))
        except Exception as error:  # noqa: BLE001 - gateway gives short Chinese reasons
            last = str(error)
            continue
        url = data.get("url") if isinstance(data, dict) else None
        if isinstance(url, str) and url.startswith(("http://", "https://")) and len(url) <= 4096:
            option = option_from_url(item, url, level, source)
            if option is not None:
                return option
            last = "网关返回了无法识别的文件格式"
            continue
        last = "网关没有返回播放地址"
    raise PlaybackError(last or "该曲目没有可下载的完整文件")


def next_index(index: int, count: int, mode: str = "list", *, automatic: bool = False,
               choose=None) -> int:
    """下一首的下标；``automatic`` 表示当前曲目自然播完（单曲循环才原地重复）。"""
    if count <= 0:
        return -1
    index = max(0, min(int(index), count - 1))
    if mode == "one" and automatic:
        return index
    if mode == "shuffle":
        if count == 1:
            return 0
        pick = choose or random.randrange
        candidate = max(0, min(int(pick(count)), count - 1))
        return candidate if candidate != index else (candidate + 1) % count
    return (index + 1) % count


def previous_index(index: int, count: int, mode: str = "list", *, choose=None) -> int:
    if count <= 0:
        return -1
    index = max(0, min(int(index), count - 1))
    if mode == "shuffle":
        if count == 1:
            return 0
        pick = choose or random.randrange
        candidate = max(0, min(int(pick(count)), count - 1))
        return candidate if candidate != index else (candidate - 1) % count
    return (index - 1) % count


HIFI_PREFS_FILENAME = "hifi_audio_prefs.json"
HIFI_PREFS_SCHEMA_VERSION = 1
HIFI_TRANSPORT_MODES: tuple[str, ...] = ("wasapi_exclusive", "wasapi_shared_hifi", "qt_multimedia")
HIFI_DSP_PRESET_IDS: tuple[str, ...] = (
    "bit_perfect_bypass",
    "hd490_producing_ref",
    "hd490_mixing_pleasure",
    "hd490_ta22_tube_synergy",
    "classical_wide_stage",
    "audiophile_vocal_intimate",
    "custom_peq",
)
HIFI_DSP_PRESET_ALIASES: dict[str, str] = {
    "open_velour_ref": "hd490_producing_ref",
    "open_fabric_studio": "hd490_mixing_pleasure",
    "tube_hybrid_synergy": "hd490_ta22_tube_synergy",
}
HIFI_DSP_PRESET_UNIVERSAL_ALIASES: dict[str, str] = {
    canonical: alias for alias, canonical in HIFI_DSP_PRESET_ALIASES.items()
}
HIFI_HD490_PAD_MODES: tuple[str, ...] = ("producing", "mixing")
HIFI_EARPAD_MODES: tuple[str, ...] = HIFI_HD490_PAD_MODES
HIFI_EARPAD_MODE_ALIASES: dict[str, str] = {
    "producing": "producing",
    "producing_velour": "producing",
    "velour": "producing",
    "mixing": "mixing",
    "mixing_fabric": "mixing",
    "fabric": "mixing",
}
HIFI_QUALITY_PREFERENCES: tuple[str, ...] = ("auto", "standard", "exhigh", "lossless", "hires")
HIFI_PEQ_BAND_COUNT = 10
HIFI_PEQ_MIN_GAIN_DB = -15.0
HIFI_PEQ_MAX_GAIN_DB = 15.0
_MAX_DEVICE_ID_LEN = 512
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DEFAULT_PEQ_GAINS: tuple[float, ...] = (0.0,) * HIFI_PEQ_BAND_COUNT
_UNSET_PAD_MODE: Any = object()


def app_dir() -> Path:
    from . import settings as _settings

    return _settings.app_dir()


def _coerce_enum(value: Any, allowed: tuple[str, ...], default: str) -> str:
    if not isinstance(value, str):
        return default
    norm = value.strip().lower()
    return norm if norm in allowed else default


def normalize_hifi_dsp_preset_id(value: Any, default: str = "bit_perfect_bypass") -> str:
    """Normalize legacy and clean universal DSP preset IDs to canonical ``HIFI_DSP_PRESET_IDS`` values."""
    if not isinstance(value, str):
        return default
    norm = value.strip().lower()
    if not norm:
        return default
    resolved = HIFI_DSP_PRESET_ALIASES.get(norm, norm)
    return resolved if resolved in HIFI_DSP_PRESET_IDS else default


def normalize_hifi_earpad_mode(value: Any, default: str = "producing") -> str:
    """Normalize earpad mode names/aliases to canonical ``'producing'`` or ``'mixing'``."""
    if not isinstance(value, str):
        return default
    norm = value.strip().lower()
    if not norm:
        return default
    return HIFI_EARPAD_MODE_ALIASES.get(norm, default)


def _coerce_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _coerce_float(value: Any, default: float, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    fval = float(value)
    if not math.isfinite(fval):
        return default
    return max(lo, min(hi, fval))


def _coerce_device_id(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _CTRL_CHARS_RE.sub("", value).strip()
    return cleaned[:_MAX_DEVICE_ID_LEN]


def _coerce_peq_gains(value: Any) -> tuple[float, ...]:
    if not isinstance(value, (list, tuple)) or len(value) != HIFI_PEQ_BAND_COUNT:
        return _DEFAULT_PEQ_GAINS
    return tuple(
        _coerce_float(item, 0.0, HIFI_PEQ_MIN_GAIN_DB, HIFI_PEQ_MAX_GAIN_DB)
        for item in value
    )


@dataclass(init=False)
class HiFiAudioPrefs:
    """Persistent audiophile playback & DSP preferences (never logs raw device names)."""

    transport_mode: str = "wasapi_exclusive"
    preferred_device_id: str = ""
    dop_enabled: bool = True
    unity_volume_0db: bool = False
    gapless_enabled: bool = True
    dsp_preset_id: str = "bit_perfect_bypass"
    hd490_pad_mode: str = "producing"
    crossfeed_enabled: bool = False
    crossfeed_strength: float = 0.25
    replaygain_enabled: bool = False
    custom_peq_gains: tuple[float, ...] = _DEFAULT_PEQ_GAINS
    preferred_quality: str = "hires"

    def __init__(
        self,
        transport_mode: str = "wasapi_exclusive",
        preferred_device_id: str = "",
        dop_enabled: bool = True,
        unity_volume_0db: bool = False,
        gapless_enabled: bool = True,
        dsp_preset_id: str = "bit_perfect_bypass",
        hd490_pad_mode: str = _UNSET_PAD_MODE,
        crossfeed_enabled: bool = False,
        crossfeed_strength: float = 0.25,
        replaygain_enabled: bool = False,
        custom_peq_gains: tuple[float, ...] = _DEFAULT_PEQ_GAINS,
        preferred_quality: str = "hires",
        *,
        earpad_mode: str | None = None,
    ) -> None:
        self.transport_mode = transport_mode
        self.preferred_device_id = preferred_device_id
        self.dop_enabled = dop_enabled
        self.unity_volume_0db = unity_volume_0db
        self.gapless_enabled = gapless_enabled
        self.dsp_preset_id = dsp_preset_id
        if hd490_pad_mode is _UNSET_PAD_MODE:
            self.hd490_pad_mode = earpad_mode if earpad_mode is not None else "producing"
        elif earpad_mode is not None:
            alias_pad = normalize_hifi_earpad_mode(earpad_mode, "")
            self.hd490_pad_mode = alias_pad if alias_pad else hd490_pad_mode
        else:
            self.hd490_pad_mode = hd490_pad_mode
        self.crossfeed_enabled = crossfeed_enabled
        self.crossfeed_strength = crossfeed_strength
        self.replaygain_enabled = replaygain_enabled
        self.custom_peq_gains = custom_peq_gains
        self.preferred_quality = preferred_quality
        self.__post_init__()

    def __post_init__(self) -> None:
        self.transport_mode = _coerce_enum(self.transport_mode, HIFI_TRANSPORT_MODES, "wasapi_exclusive")
        self.preferred_device_id = _coerce_device_id(self.preferred_device_id)
        self.dop_enabled = _coerce_bool(self.dop_enabled, True)
        self.unity_volume_0db = _coerce_bool(self.unity_volume_0db, False)
        self.gapless_enabled = _coerce_bool(self.gapless_enabled, True)
        self.dsp_preset_id = normalize_hifi_dsp_preset_id(self.dsp_preset_id, "bit_perfect_bypass")
        self.hd490_pad_mode = normalize_hifi_earpad_mode(self.hd490_pad_mode, "producing")
        self.crossfeed_enabled = _coerce_bool(self.crossfeed_enabled, False)
        self.crossfeed_strength = _coerce_float(self.crossfeed_strength, 0.25, 0.0, 1.0)
        self.replaygain_enabled = _coerce_bool(self.replaygain_enabled, False)
        self.custom_peq_gains = _coerce_peq_gains(self.custom_peq_gains)
        self.preferred_quality = _coerce_enum(self.preferred_quality, HIFI_QUALITY_PREFERENCES, "hires")

    @property
    def earpad_mode(self) -> str:
        """Universal alias for ``hd490_pad_mode`` (``'producing'`` or ``'mixing'``)."""
        return self.hd490_pad_mode

    @earpad_mode.setter
    def earpad_mode(self, value: Any) -> None:
        self.hd490_pad_mode = normalize_hifi_earpad_mode(value, "producing")

    def is_bit_perfect_configured(self) -> bool:
        """Return True when exclusive transport and pure DSP bypass are both active."""
        return (
            self.transport_mode == "wasapi_exclusive"
            and normalize_hifi_dsp_preset_id(self.dsp_preset_id, "bit_perfect_bypass") == "bit_perfect_bypass"
            and not self.crossfeed_enabled
            and not self.replaygain_enabled
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize local HiFi preferences with strict schema metadata."""
        return {
            "schema_version": HIFI_PREFS_SCHEMA_VERSION,
            "transport_mode": _coerce_enum(self.transport_mode, HIFI_TRANSPORT_MODES, "wasapi_exclusive"),
            "preferred_device_id": _coerce_device_id(self.preferred_device_id),
            "dop_enabled": _coerce_bool(self.dop_enabled, True),
            "unity_volume_0db": _coerce_bool(self.unity_volume_0db, False),
            "gapless_enabled": _coerce_bool(self.gapless_enabled, True),
            "dsp_preset_id": normalize_hifi_dsp_preset_id(self.dsp_preset_id, "bit_perfect_bypass"),
            "hd490_pad_mode": normalize_hifi_earpad_mode(self.hd490_pad_mode, "producing"),
            "crossfeed_enabled": _coerce_bool(self.crossfeed_enabled, False),
            "crossfeed_strength": _coerce_float(self.crossfeed_strength, 0.25, 0.0, 1.0),
            "replaygain_enabled": _coerce_bool(self.replaygain_enabled, False),
            "custom_peq_gains": list(_coerce_peq_gains(self.custom_peq_gains)),
            "preferred_quality": _coerce_enum(self.preferred_quality, HIFI_QUALITY_PREFERENCES, "hires"),
        }

    def to_anonymized_backup_dict(self) -> dict[str, Any]:
        """Serialize portable preferences for backup, stripping hardware device IDs and display names."""
        payload = self.to_dict()
        payload.pop("preferred_device_id", None)
        return payload

    @classmethod
    def from_dict(cls, data: Any) -> HiFiAudioPrefs:
        """Strictly validate a parsed mapping into ``HiFiAudioPrefs``, falling back safely on corruption."""
        if not isinstance(data, Mapping):
            return cls()
        if "schema_version" in data:
            ver = data["schema_version"]
            if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1 or ver > HIFI_PREFS_SCHEMA_VERSION:
                return cls()
        raw_pad: Any = data.get("hd490_pad_mode")
        if "earpad_mode" in data:
            alias_pad = normalize_hifi_earpad_mode(data.get("earpad_mode"), "")
            if alias_pad:
                raw_pad = alias_pad
            elif "hd490_pad_mode" not in data:
                raw_pad = data.get("earpad_mode")
        return cls(
            transport_mode=_coerce_enum(data.get("transport_mode"), HIFI_TRANSPORT_MODES, "wasapi_exclusive"),
            preferred_device_id=_coerce_device_id(data.get("preferred_device_id")),
            dop_enabled=_coerce_bool(data.get("dop_enabled"), True),
            unity_volume_0db=_coerce_bool(data.get("unity_volume_0db"), False),
            gapless_enabled=_coerce_bool(data.get("gapless_enabled"), True),
            dsp_preset_id=normalize_hifi_dsp_preset_id(data.get("dsp_preset_id"), "bit_perfect_bypass"),
            hd490_pad_mode=normalize_hifi_earpad_mode(raw_pad, "producing"),
            crossfeed_enabled=_coerce_bool(data.get("crossfeed_enabled"), False),
            crossfeed_strength=_coerce_float(data.get("crossfeed_strength"), 0.25, 0.0, 1.0),
            replaygain_enabled=_coerce_bool(data.get("replaygain_enabled"), False),
            custom_peq_gains=_coerce_peq_gains(data.get("custom_peq_gains")),
            preferred_quality=_coerce_enum(data.get("preferred_quality"), HIFI_QUALITY_PREFERENCES, "hires"),
        )


def hifi_audio_prefs_path(path: Path | str | None = None) -> Path:
    """Return the target JSON path for persistent HiFi audio preferences."""
    return Path(path) if path is not None else (app_dir() / HIFI_PREFS_FILENAME)


def load_hifi_audio_prefs(path: Path | str | None = None) -> HiFiAudioPrefs:
    """Load and validate HiFi audio preferences, falling back to safe defaults on missing/corrupt files."""
    target = hifi_audio_prefs_path(path)
    try:
        if not target.is_file():
            return HiFiAudioPrefs()
        raw = target.read_bytes()
        if not raw.strip(b"\x00 \t\r\n"):
            return HiFiAudioPrefs()
        parsed = json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return HiFiAudioPrefs()
    return HiFiAudioPrefs.from_dict(parsed)


def save_hifi_audio_prefs(
    prefs: HiFiAudioPrefs | Mapping[str, Any],
    path: Path | str | None = None,
) -> Path:
    """Atomically persist validated HiFi audio preferences via ``cozone.core.durable.atomic_write_json``."""
    target = hifi_audio_prefs_path(path)
    normalized = (
        HiFiAudioPrefs.from_dict(prefs.to_dict())
        if isinstance(prefs, HiFiAudioPrefs)
        else HiFiAudioPrefs.from_dict(prefs)
    )
    return _durable.atomic_write_json(target, normalized.to_dict())


def to_anonymized_backup_dict(prefs: HiFiAudioPrefs | Mapping[str, Any]) -> dict[str, Any]:
    """Return an anonymized backup dict with hardware device IDs and display names stripped."""
    normalized = (
        HiFiAudioPrefs.from_dict(prefs.to_dict())
        if isinstance(prefs, HiFiAudioPrefs)
        else HiFiAudioPrefs.from_dict(prefs)
    )
    return normalized.to_anonymized_backup_dict()


__all__ = [
    "HIFI_DSP_PRESET_ALIASES",
    "HIFI_DSP_PRESET_IDS",
    "HIFI_DSP_PRESET_UNIVERSAL_ALIASES",
    "HIFI_EARPAD_MODES",
    "HIFI_EARPAD_MODE_ALIASES",
    "HIFI_HD490_PAD_MODES",
    "HIFI_PEQ_BAND_COUNT",
    "HIFI_PEQ_MAX_GAIN_DB",
    "HIFI_PEQ_MIN_GAIN_DB",
    "HIFI_PREFS_FILENAME",
    "HIFI_PREFS_SCHEMA_VERSION",
    "HIFI_QUALITY_PREFERENCES",
    "HIFI_TRANSPORT_MODES",
    "HiFiAudioPrefs",
    "LEVEL_NAMES",
    "LEVEL_ORDERS",
    "MODES",
    "PLAYABLE_FORMATS",
    "PREFERENCES",
    "PlaybackError",
    "QING_SOURCES",
    "hifi_audio_prefs_path",
    "level_label",
    "load_hifi_audio_prefs",
    "next_index",
    "normalize_hifi_dsp_preset_id",
    "normalize_hifi_earpad_mode",
    "option_from_url",
    "option_level",
    "order_for",
    "pick_stream_option",
    "previous_index",
    "resolve_download_option",
    "save_hifi_audio_prefs",
    "streamable",
    "to_anonymized_backup_dict",
]
