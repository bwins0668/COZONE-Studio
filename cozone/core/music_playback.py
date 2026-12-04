"""在线播放的纯逻辑：音质档位偏好、可播放文件挑选、播放队列步进。

音乐页把青听目录条目直接交给匿名网关解析一个可流式播放的地址；普通来源则先
读取详情再挑一个公开音频文件。这里只放不碰网络、不碰 Qt 的判定，方便回归。
"""
from __future__ import annotations

import random
import re
import time
from urllib.parse import urlsplit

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


__all__ = ["LEVEL_NAMES", "LEVEL_ORDERS", "MODES", "PLAYABLE_FORMATS", "PREFERENCES", "PlaybackError",
           "QING_SOURCES", "level_label", "next_index", "option_from_url", "option_level", "order_for",
           "pick_stream_option", "previous_index", "resolve_download_option", "streamable"]
