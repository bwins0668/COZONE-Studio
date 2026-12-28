"""Live channel catalogue and playback."""
from __future__ import annotations

from collections import Counter, OrderedDict
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
import importlib
import logging
import math
import os
from pathlib import Path
import re
import threading
from time import monotonic, time
from types import SimpleNamespace
from typing import Any

import shiboken6
from PySide6.QtCore import SIGNAL, QEvent, QModelIndex, QObject, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSplitter,
    QStackedWidget,
    QStyle,
    QStyleOptionSlider,
    QTextEdit,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from ...core import live_catalog as _live_catalog_mod
from ...core.cinema_models import CinemaItem, PlayEpisode, PlayRoute, make_item_key
from ...core.live_catalog import (
    FEATURED_LIVE_CHANNELS,
    GLOBAL_PUBLIC_SOURCES,
    MAINLAND_VERIFIED_CHANNELS,
    RADIO_COMPANION_CHANNELS,
    REGIONAL_VERIFIED_CHANNELS,
    LiveCatalogError,
    LiveChannel,
    LiveSource,
    load_local_playlist,
    load_m3u,
    load_source as load_source_channels,
)
from ...core.live_health import (
    LiveHealth,
    LiveHealthStatus,
    LiveHealthStore,
    load_live_prefs,
    save_live_prefs,
)
from ...core.live_sources_store import LiveCustomSourceStore
from ...core.search_history_store import shared_search_history_store, should_record_query
from ..qthreads import FnWorker, disconnect_all, release
from .live_list_view import (
    ROLE_TOOLTIP,
    ChannelSearchIndex,
    LiveChannelListModel,
    VirtualChannelListView,
    VirtualChannelRow,
    extract_search_initials,
)
from .media_focus import claim_media_focus, release_media_focus
from .motion import LoadingPulseBar, ShimmerSkeleton, stop_animations_for
from .qt_utils import clear_layout_safely, safe_disconnect
from .search_history_bar import SearchHistoryBar
from .theme import mono_font, studio_theme
from .widgets import EmptyState, StudioPageHeader, _bind_theme_changed

_LOG = logging.getLogger(__name__)
NO_EPG_TEXT = "暂无节目单"

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "FAMELACK_CATEGORIES": ("...core.famelack_catalog", "FAMELACK_CATEGORIES"),
    "FAMELACK_CATEGORY_LABEL_MAP": ("...core.famelack_catalog", "FAMELACK_CATEGORY_LABEL_MAP"),
    "FAMELACK_MODE_MAP": ("...core.famelack_catalog", "FAMELACK_MODE_MAP"),
    "FAMELACK_MODES": ("...core.famelack_catalog", "FAMELACK_MODES"),
    "PRIORITY_COUNTRY_ORDER": ("...core.famelack_catalog", "PRIORITY_COUNTRY_ORDER"),
    "fetch_famelack_category_online": ("...core.famelack_catalog", "fetch_famelack_category_online"),
    "get_famelack_category_counts": ("...core.famelack_catalog", "get_famelack_category_counts"),
    "get_famelack_channels": ("...core.famelack_catalog", "get_famelack_channels"),
    "parse_famelack_source_key": ("...core.famelack_catalog", "parse_famelack_source_key"),
    "search_famelack_channels": ("...core.famelack_catalog", "search_famelack_channels"),
    "LiveEpgService": ("...core.live_epg", "LiveEpgService"),
    "MAX_PROBE_CHANNELS": ("...core.live_probe", "MAX_PROBE_CHANNELS"),
    "classify_live_failure": ("...core.live_probe", "classify_live_failure"),
    "probe_channels": ("...core.live_probe", "probe_channels"),
    "is_youtube_live_url": ("...core.live_youtube_resolver", "is_youtube_live_url"),
    "resolve_youtube_live_hls": ("...core.live_youtube_resolver", "resolve_youtube_live_hls"),
}
_LAZY_MODULE_ATTRS = _LAZY_EXPORTS
_LAZY_MOD_CACHE: dict[str, Any] = {}
_FAMELACK_MODE_KEYS: frozenset[str] = frozenset({"tv", "radio", "webcams"})
_HANDLED_LIVE_FILTER_EVENTS: frozenset[QEvent.Type] = frozenset({
    QEvent.Type.WindowStateChange,
    QEvent.Type.Show,
    QEvent.Type.Hide,
    QEvent.Type.Resize,
    QEvent.Type.Move,
    QEvent.Type.Wheel,
    QEvent.Type.ShortcutOverride,
    QEvent.Type.KeyPress,
})


def _lazy_attr(name: str) -> Any:
    g = globals()
    if name in g:
        return g[name]
    mod_name, attr_name = _LAZY_MODULE_ATTRS[name]
    mod = _LAZY_MOD_CACHE.get(mod_name)
    if mod is None:
        mod = importlib.import_module(mod_name, __package__)
        _LAZY_MOD_CACHE[mod_name] = mod
    return getattr(mod, attr_name)


def __getattr__(name: str) -> Any:
    if name in _LAZY_MODULE_ATTRS:
        return _lazy_attr(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _is_famelack_mode(mode: str) -> bool:
    if "FAMELACK_MODE_MAP" in globals():
        return mode in globals()["FAMELACK_MODE_MAP"]
    return mode in _FAMELACK_MODE_KEYS


def _parse_famelack_key(key: str) -> tuple[str, str] | None:
    if "parse_famelack_source_key" in globals():
        return globals()["parse_famelack_source_key"](key)
    raw = str(key or "").strip().lower()
    if not raw or not raw.startswith(("famelack-", "fl-")):
        return None
    return _lazy_attr("parse_famelack_source_key")(key)


def _is_youtube_url(url: str) -> bool:
    if "is_youtube_live_url" in globals():
        return bool(globals()["is_youtube_live_url"](url))
    if "youtu" not in str(url or "").lower():
        return False
    return bool(_lazy_attr("is_youtube_live_url")(url))


def _qt_valid(obj: object) -> bool:
    """Guard Qt C++ objects with explicit shiboken6.isValid before calling methods."""
    if obj is None:
        return False
    if isinstance(obj, QObject):
        return bool(shiboken6.isValid(obj))
    return True

_DEFAULT_LOAD_M3U = load_m3u
DEFAULT_LIVE_SOURCE_KEY = "jp"
_SOURCE_REGION_ORDER: tuple[str, ...] = (
    "jp",
    "tw",
    "hk",
    "mo",
    "cn",
    "kr",
    "sg",
    "featured",
    "us",
    "gb",
    "eu",
    "ca_au",
    "zho",
    "news",
    "sports",
    "documentary",
    "music",
    "radio",
    "world-all",
    "sea",
)
_SOURCE_REGION_LABELS: dict[str, str] = {
    "jp": "日本",
    "tw": "台湾",
    "hk": "香港",
    "mo": "澳门",
    "cn": "中国大陆 · 卫视",
    "kr": "韩国",
    "sg": "新加坡 · 马来西亚",
    "featured": "推荐频道",
    "us": "美国",
    "gb": "英国",
    "eu": "欧洲",
    "ca_au": "加澳",
    "zho": "全球华语",
    "news": "国际新闻",
    "sports": "全球体育",
    "documentary": "纪录片",
    "famelack-tv": "全球电视全库 · 29分类",
    "famelack-radio": "全球电台全库 · 29分类",
    "famelack-webcams": "全球实景镜头 · 20分类",
    "music": "音乐",
    "radio": "电台",
    "world-all": "全球频道",
    "sea": "泰国 · 越南",
}
_FALLBACK_STANDARD_LIVE_CATEGORIES: tuple[str, ...] = (
    "新闻资讯",
    "综合频道",
    "影视剧场",
    "综艺娱乐",
    "体育赛事",
    "动漫少儿",
    "纪录科教",
    "财经商业",
    "音乐生活",
    "广播电台",
    "购物其他",
)
# v0.83: smart priority first-screen auto probe covers 72 channels at 24 concurrency / 2.5s timeout;
# a manual "测速刷新" forces a full re-probe. Results flush to the list every 400ms.
AUTO_PROBE_CHANNELS = 72
PROBE_CONCURRENCY = 24
PROBE_TIMEOUT_SEC = 2.5
VIEWPORT_PROBE_MAX = 20
MAX_AUTO_SWITCH_HOPS = 4
MAX_STATION_BACKUP_HOPS = 12
DEFAULT_FAILOVER_TIMEOUT_SEC = 3.5
PROBE_FLUSH_MS = 400
BG_HEALTH_REFRESH_MS = 180_000
BG_HEALTH_BATCH = 8
EPG_TICK_INTERVAL_MS = 15_000
MAX_RECENT_CHANNELS = 12
_SEARCH_INDEX_CACHE_MAX = 8
_SEARCH_INDEX_LOCK = threading.Lock()
_SEARCH_INDEX_CACHE: OrderedDict[tuple, ChannelSearchIndex] = OrderedDict()
_GLOBAL_FAMELACK_INDEX: ChannelSearchIndex | None = None
_GLOBAL_FAMELACK_INDEX_SIG: tuple[int, str, str] | None = None
_GLOBAL_FAMELACK_INDEX_FUTURE = None
_HTTP_OR_NET_ERROR_RE = re.compile(
    r"(?:http\s*/?\s*\d?(?:\.\d)?\s*[45]\d{2}\b|\b(?:400|401|403|404|408|410|429|500|502|503|504)\b|"
    r"forbidden|not\s*found|bad\s*gateway|service\s*unavailable|gateway\s*timeout|unauthorized|"
    r"time\s*out|timed\s*out|timeout|超时|connect(?:ion)?|refused|reset\s*by\s*peer|unreachable|"
    r"dns|resolve|ssl|tls|handshake|network|网络|socket|broken\s*pipe|\beof\b|server\s*error|"
    r"upstream|offline|连接失败|连接超时|连接中断|缓冲超时|无法连接|拒绝连接)",
    re.I,
)
_CODEC_ONLY_ERROR_RE = re.compile(
    r"(?:codec|decoder|decode|demux|unsupported\s*(?:media|format|codec|stream|pixel)|"
    r"format\s*error|hvc1|hevc|h\.?265|av01|vp9|ac-?3|eac3|dts|pixel\s*format|"
    r"解码|编码|格式不受支持|容器不受支持|不支持的格式)",
    re.I,
)
_FEATURED_KEYS = frozenset(ch.key for ch in FEATURED_LIVE_CHANNELS)
_PRIORITY_CHANNEL_RE = re.compile(
    r"(?:cctv|cgtn|央视|卫视|翡翠|明珠|港台|凤凰|tvbs|民视|民視|台视|台視|中视|中視|华视|華視|东森|東森|三立|中天|澳视|澳視|nhk|cna|bbc|cnn)",
    re.I,
)
_RES_TOKEN_RE = re.compile(r"\b(?:4k|2160[pi]?|1440[pi]?|1080[pi]?|720[pi]?|576[pi]?|480[pi]?|360[pi]?|\d{3,4}x\d{3,4})\b", re.I)
_CODEC_TOKEN_RE = re.compile(r"\b(?:h\.?264|avc1?|h\.?265|hevc|hvc1|vp9|av1|av01)\b", re.I)
_NOISE_METRIC_RE = re.compile(r"(?:预取|%|kb/s|mb/s|b/s)", re.I)
_CHANNEL_SUFFIX_RE = re.compile(
    r"(?:\s*(?:\(\s*\d{3,4}[pi]\s*\)|\[\s*[^\]]+\s*\]|线路\s*\d+|备用\s*\d*|\d{3,4}[pPiI]|4[kK]|F?HD|SD))+\s*$"
)
_STATUS_SORT_RANK = {
    LiveHealthStatus.VERIFIED: 0,
    LiveHealthStatus.REACHABLE: 1,
    LiveHealthStatus.UNKNOWN: 2,
    LiveHealthStatus.CHECKING: 2,
    LiveHealthStatus.UNSTABLE: 3,
    LiveHealthStatus.FAILED: 4,
    LiveHealthStatus.RESTRICTED: 5,
    LiveHealthStatus.AUTH_REQUIRED: 6,
}


def _standard_live_categories() -> tuple[str, ...]:
    cats = getattr(_live_catalog_mod, "STANDARD_LIVE_CATEGORIES", None)
    if cats:
        return tuple(cats)
    return _FALLBACK_STANDARD_LIVE_CATEGORIES


def _normalize_category(raw_category: str, channel_name: str = "") -> str:
    fn = getattr(_live_catalog_mod, "normalize_live_category", None)
    if callable(fn):
        try:
            res = str(fn(raw_category, channel_name) or "").strip()
            if res:
                return res
        except (TypeError, ValueError, AttributeError) as exc:
            _LOG.debug("normalize_live_category failed: %s", exc)
    text = f"{raw_category or ''} {channel_name or ''}".casefold()
    if any(k in text for k in ("radio", "电台", "广播", "fm", "am ", "audio", "podcast", "lo-fi")):
        return "广播电台"
    if any(k in text for k in ("news", "新闻", "資訊", "资讯", "时事", "weather", "气象", "氣象", "nhk", "cnn", "bbc news", "fnn", "ann", "tvbs", "cna", "euronews", "jazeera", "france 24", "dw ")):
        return "新闻资讯"
    if any(k in text for k in ("business", "finance", "财经", "財經", "商业", "商業", "bloomberg", "cnbc", "biz", "股市")):
        return "财经商业"
    if any(k in text for k in ("sport", "体育", "體育", "足球", "篮球", "賽事", "赛事", "espn", "nba", "nfl", "golf", "racing")):
        return "体育赛事"
    if any(k in text for k in ("movie", "film", "cinema", "drama", "series", "影视", "影視", "电影", "電影", "剧场", "劇場", "戏剧", "戲劇", "axn", "hbo")):
        return "影视剧场"
    if any(k in text for k in ("anime", "animation", "cartoon", "kids", "child", "动漫", "動漫", "少儿", "少兒", "儿童", "兒童", "卡通", "animax")):
        return "动漫少儿"
    if any(k in text for k in ("doc", "science", "education", "history", "nature", "culture", "纪录", "紀錄", "科教", "教育", "文化", "探索", "人文", "地理", "ebs")):
        return "纪录科教"
    if any(k in text for k in ("entertainment", "variety", "comedy", "show", "综艺", "綜藝", "娱乐", "娛樂", "abema", "tver")):
        return "综艺娱乐"
    if any(k in text for k in ("music", "lifestyle", "travel", "food", "cooking", "fashion", "pet", "音乐", "音樂", "生活", "旅游", "美食", "时尚", "宠物", "古典", "爵士")):
        return "音乐生活"
    if any(k in text for k in ("shop", "qvc", "gstv", "购物", "購物", "religious", "宗教", "other", "其他", "undefined")):
        return "购物其他"
    if any(k in text for k in ("general", "classic", "public", "national", "regional", "local", "综合", "綜合", "卫视", "衛視", "公共", "央视", "央視", "翡翠", "明珠", "港台", "直播")):
        return "综合频道"
    return "综合频道"


_SEARCH_COMPACT_RE = re.compile(r"[\s\-_·.]+")


def _channel_matches_keyword(channel, keyword: str) -> bool:
    """Single keyword matcher shared by the list filter and the global catalog search.

    ``keyword`` must already be casefolded. Matches substrings, compact punctuation-stripped text,
    Latin acronyms, and Hanzi pinyin initials so ``cctv1`` finds ``CCTV-1`` and ``bjws`` finds ``北京卫视``.
    """
    if not keyword:
        return True
    norm_cat = _normalize_category(channel.category, channel.name)
    haystack = " ".join((
        channel.name,
        channel.country,
        channel.language,
        channel.category,
        norm_cat,
        getattr(channel, "group", "") or "",
        channel.provider,
        channel.notes,
    )).casefold()
    if keyword in haystack:
        return True
    compact_kw = _SEARCH_COMPACT_RE.sub("", keyword)
    if compact_kw and compact_kw in _SEARCH_COMPACT_RE.sub("", haystack):
        return True
    name_acr, name_hz = extract_search_initials(channel.name)
    if compact_kw and (compact_kw in name_acr or compact_kw in name_hz):
        return True
    _, meta_hz = extract_search_initials(f"{channel.country} {channel.category} {norm_cat}")
    if compact_kw and compact_kw in meta_hz:
        return True
    if " " in keyword:
        tokens = [t for t in keyword.split() if t]
        if tokens and all(t in haystack or t in name_acr or t in name_hz for t in tokens):
            return True
    return False


def _search_index_cache_key(values: Sequence[LiveChannel], is_fl_mode: bool) -> tuple | None:
    n = len(values)
    if n < 500:
        return None
    first_k = str(getattr(values[0], "key", "") or "")
    mid_k = str(getattr(values[n // 2], "key", "") or "")
    last_k = str(getattr(values[-1], "key", "") or "")
    return (bool(is_fl_mode), n, first_k, mid_k, last_k)


def _store_cached_search_index(cache_key: tuple | None, idx: ChannelSearchIndex) -> None:
    if cache_key is None or getattr(idx, "cancelled", False):
        return
    with _SEARCH_INDEX_LOCK:
        _SEARCH_INDEX_CACHE[cache_key] = idx
        _SEARCH_INDEX_CACHE.move_to_end(cache_key)
        while len(_SEARCH_INDEX_CACHE) > _SEARCH_INDEX_CACHE_MAX:
            _SEARCH_INDEX_CACHE.popitem(last=False)


def _lookup_cached_search_index(
    values: Sequence[LiveChannel],
    is_fl_mode: bool,
) -> ChannelSearchIndex | None:
    n = len(values)
    if n < 500:
        return None
    cache_key = _search_index_cache_key(values, is_fl_mode)
    sig = (n, str(getattr(values[0], "key", "") or ""), str(getattr(values[-1], "key", "") or ""))
    with _SEARCH_INDEX_LOCK:
        if cache_key is not None:
            cached = _SEARCH_INDEX_CACHE.get(cache_key)
            if cached is not None and len(cached) == n:
                _SEARCH_INDEX_CACHE.move_to_end(cache_key)
                return cached
        if (
            is_fl_mode
            and _GLOBAL_FAMELACK_INDEX is not None
            and _GLOBAL_FAMELACK_INDEX_SIG == sig
            and len(_GLOBAL_FAMELACK_INDEX) == n
        ):
            if cache_key is not None:
                _SEARCH_INDEX_CACHE[cache_key] = _GLOBAL_FAMELACK_INDEX
                _SEARCH_INDEX_CACHE.move_to_end(cache_key)
            return _GLOBAL_FAMELACK_INDEX
    return None


def _all_famelack_channels() -> tuple[LiveChannel, ...]:
    get_fl = _lazy_attr("get_famelack_channels")
    return (
        get_fl("tv", "all")
        + get_fl("radio", "all")
        + get_fl("webcams", "all")
    )


def get_global_famelack_search_index() -> ChannelSearchIndex:
    """Return cached pre-indexed search structure covering all 37,702 global TV/Radio/Webcam channels."""
    global _GLOBAL_FAMELACK_INDEX, _GLOBAL_FAMELACK_INDEX_SIG
    channels = _all_famelack_channels()
    sig = (
        len(channels),
        channels[0].key if channels else "",
        channels[-1].key if channels else "",
    )
    with _SEARCH_INDEX_LOCK:
        if _GLOBAL_FAMELACK_INDEX is not None and _GLOBAL_FAMELACK_INDEX_SIG == sig:
            return _GLOBAL_FAMELACK_INDEX
    idx = ChannelSearchIndex(
        channels,
        normalize_category_fn=_normalize_category,
        is_famelack_mode=True,
    )
    cache_key = _search_index_cache_key(channels, True)
    with _SEARCH_INDEX_LOCK:
        _GLOBAL_FAMELACK_INDEX = idx
        _GLOBAL_FAMELACK_INDEX_SIG = sig
        if cache_key is not None:
            _SEARCH_INDEX_CACHE[cache_key] = idx
            _SEARCH_INDEX_CACHE.move_to_end(cache_key)
            while len(_SEARCH_INDEX_CACHE) > _SEARCH_INDEX_CACHE_MAX:
                _SEARCH_INDEX_CACHE.popitem(last=False)
    return idx


def warm_global_famelack_search_index_async(*, on_ready=None):
    """Build the 37,702-channel global search index off the UI thread and return its Future (or None if ready)."""
    global _GLOBAL_FAMELACK_INDEX, _GLOBAL_FAMELACK_INDEX_SIG, _GLOBAL_FAMELACK_INDEX_FUTURE
    channels = _all_famelack_channels()
    sig = (
        len(channels),
        channels[0].key if channels else "",
        channels[-1].key if channels else "",
    )
    with _SEARCH_INDEX_LOCK:
        if _GLOBAL_FAMELACK_INDEX is not None and _GLOBAL_FAMELACK_INDEX_SIG == sig:
            ready_idx = _GLOBAL_FAMELACK_INDEX
            if callable(on_ready):
                on_ready(ready_idx)
            return None
        existing = _GLOBAL_FAMELACK_INDEX_FUTURE
        if existing is not None and not existing.done():
            return existing

    cache_key = _search_index_cache_key(channels, True)

    def _finish(built: ChannelSearchIndex) -> None:
        global _GLOBAL_FAMELACK_INDEX, _GLOBAL_FAMELACK_INDEX_SIG, _GLOBAL_FAMELACK_INDEX_FUTURE
        with _SEARCH_INDEX_LOCK:
            _GLOBAL_FAMELACK_INDEX = built
            _GLOBAL_FAMELACK_INDEX_SIG = sig
            if cache_key is not None:
                _SEARCH_INDEX_CACHE[cache_key] = built
                _SEARCH_INDEX_CACHE.move_to_end(cache_key)
                while len(_SEARCH_INDEX_CACHE) > _SEARCH_INDEX_CACHE_MAX:
                    _SEARCH_INDEX_CACHE.popitem(last=False)
            _GLOBAL_FAMELACK_INDEX_FUTURE = None
        if callable(on_ready):
            on_ready(built)

    fut = ChannelSearchIndex.build_async(
        channels,
        normalize_category_fn=_normalize_category,
        is_famelack_mode=True,
        on_done=_finish,
    )
    with _SEARCH_INDEX_LOCK:
        _GLOBAL_FAMELACK_INDEX_FUTURE = fut
    return fut


class _HorizontalWheelScrollArea(QScrollArea):
    """Compact single-row horizontal scroll strip translating mouse wheel to horizontal scroll."""

    def wheelEvent(self, event) -> None:  # noqa: N802
        hbar = self.horizontalScrollBar()
        if hbar is not None and hbar.maximum() > 0:
            delta = event.angleDelta().y() or event.angleDelta().x()
            if delta:
                hbar.setValue(hbar.value() - delta)
                event.accept()
                return
        super().wheelEvent(event)


class _CategoryComboBox(QComboBox):
    """QComboBox whose findData accepts normalized Chinese categories and legacy aliases."""

    def findData(self, data, role=Qt.UserRole, flags=Qt.MatchExactly | Qt.MatchCaseSensitive):  # noqa: N802
        idx = super().findData(data, role, flags)
        if idx >= 0 or role != Qt.UserRole or not isinstance(data, str) or not data.strip():
            return idx
        norm = _normalize_category(data, "")
        if norm and norm != data:
            return super().findData(norm, role, flags)
        return -1


def _theme_icon(name: str, role: str = "text", size: int = 14, *, fallback: str = "globe"):
    from . import theme as _theme_mod

    paths = getattr(_theme_mod, "_SVG_PATHS", {})
    chosen = name if name in paths else fallback
    return studio_theme.icon(chosen, role, size)


def _normalize_res_label(raw: str) -> str:
    txt = str(raw or "").strip()
    if not txt or _NOISE_METRIC_RE.search(txt):
        return ""
    low = txt.lower()
    if "2160" in low or low == "4k":
        return "4K"
    if "1080" in low:
        return "1080P"
    if "720" in low:
        return "720P"
    if "576" in low:
        return "576P"
    if "480" in low:
        return "480P"
    if "360" in low:
        return "360P"
    m = _RES_TOKEN_RE.search(txt)
    return m.group(0).upper() if m else ""


def _normalize_codec_label(raw: str) -> str:
    txt = str(raw or "").strip()
    if not txt or _NOISE_METRIC_RE.search(txt):
        return ""
    low = txt.lower()
    if "264" in low or "avc" in low:
        return "H.264"
    if "265" in low or "hevc" in low or "hvc" in low:
        return "H.265"
    if "vp9" in low:
        return "VP9"
    if "av1" in low or "av01" in low:
        return "AV1"
    return ""


def _parse_clean_res_codec(media_info: str) -> tuple[str, str]:
    res = ""
    codec = ""
    for part in re.split(r"[·|,/]+", str(media_info or "")):
        p = part.strip()
        if not p or _NOISE_METRIC_RE.search(p):
            continue
        if not res:
            cand_r = _normalize_res_label(p)
            if cand_r:
                res = cand_r
                continue
        if not codec:
            cand_c = _normalize_codec_label(p)
            if cand_c:
                codec = cand_c
    return res, codec


def _format_bitrate_bps(bps: int) -> str:
    val = int(bps or 0)
    if val <= 0:
        return "--"
    if val >= 1_000_000:
        return f"{val / 1_000_000:.1f} Mbps"
    if val >= 1000:
        return f"{val // 1000} kbps"
    return f"{val} bps"


class _LiveClickJumpSlider(QSlider):
    """Horizontal QSlider with direct click-to-jump, smooth drag, and fine-step wheel control."""

    def __init__(
        self,
        orientation: Qt.Orientation = Qt.Horizontal,
        parent: QWidget | None = None,
        *,
        wheel_step: int = 2,
    ) -> None:
        super().__init__(orientation, parent)
        self._press_dragging = False
        self._wheel_step = max(1, int(wheel_step))
        self.setSingleStep(self._wheel_step)
        self.setCursor(Qt.PointingHandCursor)

    def _value_for_pos(self, pos_x: float) -> int:
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
        handle = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
        if groove.width() > handle.width() and groove.width() > 2:
            span_min = groove.x() + handle.width() // 2
            span_len = max(1, groove.width() - handle.width())
        else:
            span_min = 0
            span_len = max(1, self.width() - 1)
        pos = max(0, min(span_len, int(round(pos_x)) - span_min))
        return QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), pos, span_len, opt.upsideDown)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if (
            self.orientation() == Qt.Horizontal
            and event.button() == Qt.LeftButton
            and self.maximum() > self.minimum()
        ):
            x = event.position().x() if hasattr(event, "position") else float(event.x())
            val = self._value_for_pos(x)
            self._press_dragging = True
            self.setSliderDown(True)
            self.setValue(val)
            self.sliderPressed.emit()
            self.sliderMoved.emit(val)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._press_dragging and self.orientation() == Qt.Horizontal and self.maximum() > self.minimum():
            x = event.position().x() if hasattr(event, "position") else float(event.x())
            val = self._value_for_pos(x)
            self.setValue(val)
            self.sliderMoved.emit(val)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._press_dragging:
            self._press_dragging = False
            if self.orientation() == Qt.Horizontal and self.maximum() > self.minimum():
                x = event.position().x() if hasattr(event, "position") else float(event.x())
                val = self._value_for_pos(x)
                self.setValue(val)
            self.setSliderDown(False)
            self.sliderReleased.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802
        if event is None or self.maximum() <= self.minimum():
            super().wheelEvent(event)
            return
        if event.modifiers() & Qt.ControlModifier:
            event.ignore()
            return
        delta = event.angleDelta().y() if hasattr(event, "angleDelta") else 0
        if delta == 0 and hasattr(event, "angleDelta"):
            delta = event.angleDelta().x()
        if delta == 0 and hasattr(event, "pixelDelta"):
            delta = event.pixelDelta().y() or event.pixelDelta().x()
        if delta != 0:
            notches = int(delta / 120) if abs(delta) >= 120 else (1 if delta > 0 else -1)
            step = 1 if (event.modifiers() & Qt.ShiftModifier) else self._wheel_step
            target = max(self.minimum(), min(self.maximum(), self.value() + notches * step))
            self.setValue(target)
            event.accept()
            return
        super().wheelEvent(event)


class _EpgProgressBar(QFrame):
    """Monochrome 3px hairline EPG progress bar with Brushed Pearl fill."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._progress: float = -1.0
        self.setFixedHeight(3)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_progress(self, ratio: float) -> None:
        val = float(ratio)
        if val != self._progress:
            self._progress = val
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        track = studio_theme.color("track")
        fill = studio_theme.color("accent")
        w = self.width()
        h = self.height()
        painter.setPen(Qt.NoPen)
        painter.setBrush(track)
        painter.drawRoundedRect(0, 0, w, h, 1.5, 1.5)
        if 0.0 <= self._progress <= 1.0 and w > 0:
            fw = int(round(w * self._progress))
            if fw > 0:
                painter.setBrush(fill)
                painter.drawRoundedRect(0, 0, max(2, fw), h, 1.5, 1.5)
        painter.end()


class _LazyChannelRow(VirtualChannelRow):
    """VirtualChannelRow computing tooltips lazily on Qt.ToolTipRole access."""

    def __init__(
        self,
        *,
        channel: object,
        status_key: str,
        status_label: str,
        resolution: str,
        is_favorite: bool,
        is_active: bool,
        tooltip_fn,
        epg_now: str = "",
        epg_progress: float = -1.0,
        epg_start_ts: float = 0.0,
        epg_stop_ts: float = 0.0,
        logo_bytes: bytes | None = None,
        logo_url: str = "",
        requires_proxy: bool = False,
        line_count: int = 1,
        category_label: str = "",
        latency_ms: int = 0,
        tested_at: float = 0.0,
    ) -> None:
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "status_key", status_key)
        object.__setattr__(self, "status_label", status_label)
        object.__setattr__(self, "resolution", resolution)
        object.__setattr__(self, "is_favorite", is_favorite)
        object.__setattr__(self, "is_active", is_active)
        object.__setattr__(self, "_tooltip_fn", tooltip_fn)
        object.__setattr__(self, "_tooltip_cache", None)
        object.__setattr__(self, "epg_now", epg_now)
        object.__setattr__(self, "epg_progress", epg_progress)
        object.__setattr__(self, "epg_start_ts", float(epg_start_ts or 0.0))
        object.__setattr__(self, "epg_stop_ts", float(epg_stop_ts or 0.0))
        object.__setattr__(self, "logo_bytes", logo_bytes)
        object.__setattr__(self, "logo_url", logo_url)
        object.__setattr__(self, "requires_proxy", requires_proxy)
        object.__setattr__(self, "line_count", line_count)
        object.__setattr__(self, "category_label", category_label)
        object.__setattr__(self, "latency_ms", int(latency_ms or 0))
        object.__setattr__(self, "tested_at", float(tested_at or 0.0))

    @property
    def tooltip(self) -> str:
        cached = object.__getattribute__(self, "_tooltip_cache")
        if cached is None:
            fn = object.__getattribute__(self, "_tooltip_fn")
            cached = fn(self.channel) if callable(fn) else ""
            object.__setattr__(self, "_tooltip_cache", cached)
        return cached


class _LazyChannelListModel(LiveChannelListModel):
    """Shared channel model supporting virtualized rows and targeted logo dataChanged updates without reset."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._logo_url_to_rows: dict[str, list[int]] = {}

    def set_rows(self, rows: list[VirtualChannelRow]) -> bool:
        url_map: dict[str, list[int]] = {}
        for idx, row in enumerate(rows):
            logo_url = str(getattr(row, "logo_url", "") or "")
            if logo_url:
                url_map.setdefault(logo_url, []).append(idx)
        self._logo_url_to_rows = url_map
        return super().set_rows(rows)

    def set_virtual_channels(self, channels, row_factory, *, row_keys=None) -> bool:
        self._logo_url_to_rows = {}
        return super().set_virtual_channels(channels, row_factory, row_keys=row_keys)

    def row_at(self, idx: int) -> VirtualChannelRow | None:
        had_cached = self._virtual_factory is not None and idx in self._virtual_cache
        row = super().row_at(idx)
        if self._virtual_factory is not None and row is not None and not had_cached:
            logo_url = str(getattr(row, "logo_url", "") or "")
            if logo_url:
                bucket = self._logo_url_to_rows.setdefault(logo_url, [])
                if idx not in bucket:
                    bucket.append(idx)
        return row

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < self.rowCount()):
            return None
        if role == Qt.ToolTipRole or role == ROLE_TOOLTIP:
            row = self.row_at(index.row())
            return row.tooltip if row is not None else ""
        return super().data(index, role)

    def update_logo_for_url(self, logo_url: str, logo_bytes: bytes) -> list[str]:
        if not logo_url or not logo_bytes:
            return []
        indices = self._logo_url_to_rows.get(logo_url)
        if not indices:
            return []
        updated_keys: list[str] = []
        is_virtual = self._virtual_factory is not None
        for row_idx in indices:
            if is_virtual:
                row = self._virtual_cache.get(row_idx)
                if row is None or row.logo_bytes == logo_bytes:
                    continue
                if isinstance(row, _LazyChannelRow):
                    object.__setattr__(row, "logo_bytes", logo_bytes)
                else:
                    self._virtual_cache[row_idx] = replace(row, logo_bytes=logo_bytes)
            else:
                if not (0 <= row_idx < len(self._rows)):
                    continue
                row = self._rows[row_idx]
                if row.logo_bytes == logo_bytes:
                    continue
                if isinstance(row, _LazyChannelRow):
                    object.__setattr__(row, "logo_bytes", logo_bytes)
                else:
                    self._rows[row_idx] = replace(row, logo_bytes=logo_bytes)
            model_idx = self.index(row_idx, 0)
            self.dataChanged.emit(model_idx, model_idx, [Qt.DecorationRole, Qt.DisplayRole])
            ch_key = str(getattr(row.channel, "key", "") or "")
            if ch_key:
                updated_keys.append(ch_key)
        return updated_keys

    def update_epg_rows(self, snapshot_fn, now_ts: float) -> int:
        """Refresh EPG title, bounds, and progress on materialized rows without resetting scroll."""
        updated = 0
        is_virtual = self._virtual_factory is not None
        entries = list(self._virtual_cache.items()) if is_virtual else list(enumerate(self._rows))
        for row_idx, row in entries:
            ch = getattr(row, "channel", None)
            if ch is None:
                continue
            ch_key = str(getattr(ch, "key", "") or "")
            if ch_key.startswith(("fl-radio-", "fl-webcams-")):
                continue
            snap = snapshot_fn(ch, now_ts=now_ts)
            now_prog = snap.now_playing if snap is not None else None
            new_title = now_prog.title if now_prog is not None else ""
            new_prog = now_prog.progress_at(now_ts) if now_prog is not None else -1.0
            new_start = float(now_prog.start_ts) if now_prog is not None else 0.0
            new_stop = float(now_prog.stop_ts) if now_prog is not None else 0.0
            changed = (
                new_title != row.epg_now
                or new_start != float(getattr(row, "epg_start_ts", 0.0) or 0.0)
                or new_stop != float(getattr(row, "epg_stop_ts", 0.0) or 0.0)
                or (
                    new_prog >= 0.0
                    and abs(new_prog - float(getattr(row, "epg_progress", -1.0))) >= 0.002
                )
            )
            if not changed:
                continue
            if isinstance(row, _LazyChannelRow):
                object.__setattr__(row, "epg_now", new_title)
                object.__setattr__(row, "epg_progress", new_prog)
                object.__setattr__(row, "epg_start_ts", new_start)
                object.__setattr__(row, "epg_stop_ts", new_stop)
            else:
                new_row = replace(
                    row,
                    epg_now=new_title,
                    epg_progress=new_prog,
                    epg_start_ts=new_start,
                    epg_stop_ts=new_stop,
                )
                if is_virtual:
                    self._virtual_cache[row_idx] = new_row
                elif 0 <= row_idx < len(self._rows):
                    self._rows[row_idx] = new_row
            model_idx = self.index(row_idx, 0)
            self.dataChanged.emit(model_idx, model_idx, [Qt.DisplayRole])
            updated += 1
        return updated


class _LiveStagePlaceholder(QFrame):
    """Right-stage guidance surface that adapts to empty/filtered/ready states while preserving QLabel text() API."""

    def __init__(self, on_action, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("studioLiveStagePlaceholder")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 24, 32, 24)
        lay.setSpacing(8)
        lay.addStretch(1)
        self.title_lbl = QLabel("尚未加载频道", self)
        self.title_lbl.setAlignment(Qt.AlignCenter)
        self.title_lbl.setWordWrap(True)
        self.title_lbl.setProperty("role", "strong")
        lay.addWidget(self.title_lbl)
        self.sub_lbl = QLabel("请选择地区频道源或导入自定义订阅", self)
        self.sub_lbl.setAlignment(Qt.AlignCenter)
        self.sub_lbl.setWordWrap(True)
        self.sub_lbl.setProperty("role", "muted")
        lay.addWidget(self.sub_lbl)
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 6, 0, 0)
        btn_row.addStretch(1)
        self.action_btn = QPushButton("选择地区频道源", self)
        self.action_btn.setProperty("tier", "primary")
        self.action_btn.setMinimumHeight(30)
        self.action_btn.setCursor(Qt.PointingHandCursor)
        if callable(on_action):
            self.action_btn.clicked.connect(on_action)
        btn_row.addWidget(self.action_btn)
        btn_row.addStretch(1)
        lay.addLayout(btn_row)
        lay.addStretch(1)

    def set_guidance(self, title: str, subtitle: str = "", action_text: str = "") -> None:
        self.title_lbl.setText(str(title or ""))
        clean_sub = str(subtitle or "")
        self.sub_lbl.setText(clean_sub)
        self.sub_lbl.setVisible(bool(clean_sub))
        clean_act = str(action_text or "").strip()
        if clean_act:
            self.action_btn.setText(clean_act)
            self.action_btn.setVisible(True)
        else:
            self.action_btn.setVisible(False)

    def setText(self, value: str) -> None:  # noqa: N802
        lines = [part.strip() for part in str(value or "").splitlines() if part.strip()]
        head = lines[0] if lines else ""
        rest = "\n".join(lines[1:]) if len(lines) > 1 else ""
        self.set_guidance(head, rest, action_text="")

    def text(self) -> str:
        parts = [p for p in (self.title_lbl.text().strip(), self.sub_lbl.text().strip()) if p]
        return "\n".join(parts)


class LiveHubPage(QWidget):
    status_changed = Signal(str)
    fullscreen_requested = Signal(bool)
    pip_requested = Signal()
    live_nav_mode_changed = Signal(str)
    _epg_refresh_sig = Signal()
    _logo_ready_sig = Signal(str)

    def __init__(
        self,
        host_obj,
        parent: QWidget | None = None,
        *,
        health_store=None,
        custom_source_store=None,
        epg_service=None,
        auto_probe: bool = True,
        failover_timeout_sec: float = DEFAULT_FAILOVER_TIMEOUT_SEC,
        prefs_path: str | Path | None = None,
    ):
        super().__init__(parent)
        self._in_live_init = True
        self._dpi_sync_pending = False
        self._cached_init_prefs: dict | None = None
        self._last_watched_hydrated = False
        self._bg_health_paused_for_minimize = False
        self._host = host_obj
        self._prefs_path: Path | None = Path(prefs_path) if prefs_path is not None else None
        self._channels: list[LiveChannel] = []
        self._visible_channels: list[LiveChannel] = []
        self._search_index: ChannelSearchIndex | None = None
        self._index_workers: list[FnWorker] = []
        self._search_index_gen = 0
        self._search_index_warming = False
        self._record_finalize_workers: list[FnWorker] = []
        self._load_workers: list[FnWorker] = []
        self._probe_workers: list[FnWorker] = []
        self._yt_resolve_workers: list[FnWorker] = []
        self._yt_resolve_cancel: threading.Event | None = None
        self._play_request_seq = 0
        self._is_resolving_youtube = False
        self._resolved_source_originals: dict[str, LiveChannel] = {}
        self._load_generation = 0
        self._probe_generation = 0
        self._stage_volume = 85
        self._stage_muted = False
        self._syncing_stage_audio = False
        self._hooked_error_mp = None
        self._probe_total = 0
        self._probe_progress = [0]
        self._probe_pending: list = []
        self._probe_pending_lock = threading.Lock()
        self._probe_flushed_keys: set[str] = set()
        self._probe_timer = QTimer(self)
        self._probe_timer.setInterval(PROBE_FLUSH_MS)
        self._probe_timer.timeout.connect(self._refresh_probe_progress)
        self._hover_prewarm_target: LiveChannel | None = None
        self._hover_prewarm_timer = QTimer(self)
        self._hover_prewarm_timer.setSingleShot(True)
        self._hover_prewarm_timer.setInterval(180)
        self._hover_prewarm_timer.timeout.connect(self._fire_hover_prewarm)
        self._bg_health_timer = QTimer(self)
        self._bg_health_timer.setInterval(BG_HEALTH_REFRESH_MS)
        self._bg_health_timer.timeout.connect(self._run_bg_health_refresh)
        self._epg_tick_timer = QTimer(self)
        self._epg_tick_timer.setInterval(EPG_TICK_INTERVAL_MS)
        self._epg_tick_timer.timeout.connect(self._on_epg_tick)
        self._viewport_probe_gen = 0
        self._stage_osd_gen = 0
        self._last_stage_osd_text = ""
        self._fs_epg_has_content = False
        self._fs_epg_title_text = ""
        self._fs_epg_progress_val = -1.0
        self._watched_window: QWidget | None = None
        self._search_debounce_timer = self._new_single_shot_timer(75, self._on_search_debounce_timeout)
        self._seed_load_timer = QTimer(self)
        self._seed_load_timer.setSingleShot(True)
        self._seed_load_timer.setInterval(16)
        self._seed_load_timer.timeout.connect(self._run_deferred_seed_load)
        self._is_loading_catalog = False
        self._directory_cards_built = False
        self._source_cards_map: dict[str, QFrame] = {}
        self._current_channel: LiveChannel | None = None
        self._previous_played_channel: LiveChannel | None = None
        self._last_watched_channel: LiveChannel | None = None
        self._last_watched_snapshot: dict | None = None
        self._focused_channel: LiveChannel | None = None
        self._keypad_buffer: str = ""
        self._keypad_timer = QTimer(self)
        self._keypad_timer.setSingleShot(True)
        self._keypad_timer.setInterval(900)
        self._keypad_timer.timeout.connect(self._commit_keypad_jump)
        self._epg_reminders: dict[str, dict] = {}
        self._scheduled_recorders: list = []
        self._last_record_path: Path | None = None
        self._last_record_retry_ctx: dict | None = None
        self._last_record_outcome: str = ""
        self._rec_monitor_timer = QTimer(self)
        self._rec_monitor_timer.setInterval(200)
        self._rec_monitor_timer.timeout.connect(self._poll_active_recorders)
        self._player_generation = -1
        self._player = None
        self._hooked_mp = None
        self._closed = False
        self._fullscreen = False
        self._fullscreen_exit_emitted = False
        self._auto_probe = bool(auto_probe)
        self._seed_loaded = False
        self._in_source_load_callback = False
        self._in_source_merge_callback = False
        self._active_source_key = DEFAULT_LIVE_SOURCE_KEY
        self._catalog_mode: str = "curated"
        self._famelack_category_slug: str = "all"
        self._famelack_mode_btns: dict[str, QPushButton] = {}
        self._famelack_dir_category_btns: dict[tuple[str, str], QPushButton] = {}
        self._auto_switch_hops = 0
        self._tried_keys_in_chain: set[str] = set()
        self._tried_urls_in_chain: set[str] = set()
        self._failover_timeout_sec = max(0.05, float(failover_timeout_sec or DEFAULT_FAILOVER_TIMEOUT_SEC))
        self._failover_anchor_channel: LiveChannel | None = None
        self._station_backup_pool: list[LiveChannel] = []
        self._station_total_backups: int = 0
        self._station_backup_step: int = 0
        self._station_all_failed: bool = False
        self._in_auto_failover_switch: bool = False
        self._synthetic_backup_channels: dict[tuple[str, str], LiveChannel] = {}
        self._backup_latency_hints: dict[str, int] = {}
        self._playback_confirmed: bool = False
        self._is_paused: bool = False
        self._attempt_started_at: float = 0.0
        self._watchdog_last_pos_ms: int | None = None
        self._watchdog_last_progress_at: float = 0.0
        self._failover_watchdog = QTimer(self)
        self._failover_watchdog.setInterval(self._compute_watchdog_interval_ms())
        self._failover_watchdog.timeout.connect(self._on_failover_watchdog_tick)
        self._failover_banner_timer = QTimer(self)
        self._failover_banner_timer.setSingleShot(True)
        self._failover_banner_timer.setInterval(5200)
        self._failover_banner_timer.timeout.connect(self._hide_failover_banner)
        self._play_started_at = 0.0
        self._startup_latency = 0.0
        self._media_info = ""
        self._failure_message = ""
        self._pip_keep_alive = False
        self._page_hidden = False
        self._epg_refresh_pending_on_show = False
        self._resume_watchdog_on_show = False
        self._recent_channel_ids: list[str] = []
        self._recent_channel_snapshots: dict[str, dict] = {}
        self._recent_strip_buttons: list[QPushButton] = []
        self._syncing_nav_mode = False
        self._live_empty_mode = "no_channels"
        self._applied_stage_theme_sig: tuple | None = None
        self._applied_failover_state: str = "warn"
        self._epg_refresh_timer = self._new_single_shot_timer(120, self._flush_epg_refresh)
        self._health_store: LiveHealthStore | None = health_store
        self._health_store_worker: FnWorker | None = None
        self._health_store_preload_scheduled: bool = health_store is not None
        self._custom_source_store: LiveCustomSourceStore | None = custom_source_store
        self._epg_service: Any = epg_service
        self._epg_refresh_sig.connect(self._on_epg_refreshed, Qt.QueuedConnection)
        self._logo_ready_sig.connect(self._on_logo_ready, Qt.QueuedConnection)
        self.setObjectName("studioPage")
        self.setAcceptDrops(True)

        root = QVBoxLayout(self)
        self._root_layout = root
        root.setContentsMargins(16, 8, 16, 10)
        root.setSpacing(6)

        # ---- Compact single-line header (maximizes EPG list & player height) ----
        self._header = StudioPageHeader("全球电视直播", "", eyebrow="")
        self._header.title_lbl.setProperty("role", "section")
        self._header.setMinimumHeight(26)
        self._header.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        root.addWidget(self._header)

        self._notice = QLabel(
            "公开源取决于发布方和网络。同台可自动换源，不绕过付费墙或 DRM。",
            self,
        )
        self._notice.setWordWrap(True)
        self._notice.setProperty("role", "muted")
        self._notice.hide()  # keep attribute & text available without crowding the viewport

        # Lightweight hidden compatibility stub (replaced by primary source_region_combo)
        self._region_bar = QFrame(self)
        self._region_bar.hide()
        self._region_chips: dict[str, QPushButton] = {}
        self._sources_tab_chip: QPushButton | None = None

        # ---- Main 2-column TV Studio splitter: Left Full-Height EPG Dock | Right Theater Stage ----
        splitter = QSplitter(Qt.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        root.addWidget(splitter, 1)

        # Left Dock: Tab 0 = Channel EPG List (default), Tab 1 = Official Pilot & Directory Cards + M3U Import
        self._directory = QWidget(splitter)
        self._directory.setMinimumWidth(340)
        self._directory.setMaximumWidth(500)
        left_lay = QVBoxLayout(self._directory)
        left_lay.setContentsMargins(0, 0, 10, 0)
        left_lay.setSpacing(8)

        tab_row = QHBoxLayout()
        tab_row.setSpacing(6)
        self._epg_tab_btn = self._button("频道列表", primary=True, parent=self._directory)
        self._epg_tab_btn.setMinimumHeight(30)
        self._epg_tab_btn.setIconSize(QSize(14, 14))
        self._epg_tab_btn.clicked.connect(lambda: self._switch_side_tab(0))
        self._dir_tab_btn = self._button("来源目录", parent=self._directory)
        self._dir_tab_btn.setMinimumHeight(30)
        self._dir_tab_btn.setIconSize(QSize(14, 14))
        self._dir_tab_btn.clicked.connect(lambda: self._switch_side_tab(1))
        tab_row.addWidget(self._epg_tab_btn, 1)
        tab_row.addWidget(self._dir_tab_btn, 1)
        left_lay.addLayout(tab_row)

        self._side_stack = QStackedWidget(self._directory)
        left_lay.addWidget(self._side_stack, 1)

        # -- Left Tab 0: Full-height EPG Channel List --
        epg_page = QWidget(self._side_stack)
        epg_lay = QVBoxLayout(epg_page)
        epg_lay.setContentsMargins(0, 0, 0, 0)
        epg_lay.setSpacing(6)

        # Global Live Catalog Mode Switcher (Curated Regions | Global TV | Global Radio | Live Webcams)
        self._catalog_mode_bar = QFrame(epg_page)
        self._catalog_mode_bar.setObjectName("studioLiveModeBar")
        mode_lay = QHBoxLayout(self._catalog_mode_bar)
        mode_lay.setContentsMargins(2, 2, 2, 2)
        mode_lay.setSpacing(3)
        for mode_key, mode_lbl, mode_tip in (
            ("curated", "精选", "精选地区与官方直播源"),
            ("tv", "电视", "全球 175 国电视频道 · 全 29 个分类"),
            ("radio", "电台", "全球 227 国广播电台 · 全 29 个分类"),
            ("webcams", "实景", "全球 93 国实时实景镜头 · 全 20 个分类"),
        ):
            mbtn = QPushButton(mode_lbl, self._catalog_mode_bar)
            mbtn.setObjectName(f"studioLiveModeBtn_{mode_key}")
            mbtn.setProperty("liveModeBtn", True)
            mbtn.setCheckable(True)
            mbtn.setChecked(mode_key == "curated")
            mbtn.setCursor(Qt.PointingHandCursor)
            mbtn.setMinimumHeight(26)
            mbtn.setToolTip(mode_tip)
            mbtn.clicked.connect(lambda _c=False, mk=mode_key: self._on_catalog_mode_clicked(mk))
            self._famelack_mode_btns[mode_key] = mbtn
            mode_lay.addWidget(mbtn, 1)
        epg_lay.addWidget(self._catalog_mode_bar)

        self._region_row_wrap = QWidget(epg_page)
        region_row = QHBoxLayout(self._region_row_wrap)
        region_row.setContentsMargins(0, 0, 0, 0)
        region_row.setSpacing(6)
        self._source_region_lbl = QLabel("地区源", self._region_row_wrap)
        self._source_region_lbl.setProperty("role", "muted")
        region_row.addWidget(self._source_region_lbl, 0)
        self.source_region_combo = QComboBox(self._region_row_wrap)
        self.source_region_combo.setMinimumHeight(30)
        self.source_region_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self._populate_source_region_combo()
        self.source_region_combo.currentIndexChanged.connect(self._on_source_region_changed)
        region_row.addWidget(self.source_region_combo, 1)
        epg_lay.addWidget(self._region_row_wrap)

        self._famelack_cat_wrap = QWidget(epg_page)
        fl_cat_row = QHBoxLayout(self._famelack_cat_wrap)
        fl_cat_row.setContentsMargins(0, 0, 0, 0)
        fl_cat_row.setSpacing(6)
        self._famelack_cat_lbl = QLabel("频道分类", self._famelack_cat_wrap)
        self._famelack_cat_lbl.setProperty("role", "muted")
        fl_cat_row.addWidget(self._famelack_cat_lbl, 0)
        self.famelack_category_combo = QComboBox(self._famelack_cat_wrap)
        self.famelack_category_combo.setMinimumHeight(30)
        self.famelack_category_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.famelack_category_combo.currentIndexChanged.connect(self._on_famelack_category_changed)
        fl_cat_row.addWidget(self.famelack_category_combo, 1)
        self.famelack_sync_btn = self._button("同步", parent=self._famelack_cat_wrap)
        self.famelack_sync_btn.setMinimumHeight(30)
        self.famelack_sync_btn.setToolTip("在线同步该分类最新全球公开频道列表")
        self.famelack_sync_btn.clicked.connect(self.sync_current_famelack_category)
        fl_cat_row.addWidget(self.famelack_sync_btn, 0)
        self._famelack_cat_wrap.hide()
        epg_lay.addWidget(self._famelack_cat_wrap)

        search_row = QHBoxLayout()
        search_row.setSpacing(6)
        self.search_edit = QLineEdit(epg_page)
        self.search_edit.setAccessibleName("搜索频道")
        self.search_edit.setAccessibleDescription("按频道名、地区、语言或分类搜索")
        self._search_icon = self.search_edit.addAction(_theme_icon("search"), QLineEdit.LeadingPosition)
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        self.search_edit.textChanged.connect(self._sync_fs_search_text)
        self.search_edit.returnPressed.connect(self.search_all_catalogs)
        self.search_edit.editingFinished.connect(self._commit_live_search_history)
        search_row.addWidget(self.search_edit, 1)
        self.global_search_btn = self._button("搜全库", parent=epg_page)
        self.global_search_btn.setMinimumHeight(30)
        self.global_search_btn.clicked.connect(self.search_all_catalogs)
        search_row.addWidget(self.global_search_btn)
        epg_lay.addLayout(search_row)

        self.search_history_bar = SearchHistoryBar(
            epg_page,
            label_text="历史：",
            max_visible=4,
            max_chip_chars=10,
            compact=True,
        )
        self.search_history_bar.bind_callbacks(
            load_fn=lambda: shared_search_history_store().list_recent("live", limit=4),
            on_select=self._select_live_search_history,
            remove_fn=self._remove_live_search_history,
            clear_fn=self._clear_live_search_history,
        )
        epg_lay.addWidget(self.search_history_bar)

        self._filter_row = QHBoxLayout()
        self._filter_row.setSpacing(6)
        self.country_combo = QComboBox(epg_page)
        self.country_combo.setMinimumWidth(84)
        self.country_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.country_combo.currentIndexChanged.connect(self._apply_filters)
        self._filter_row.addWidget(self.country_combo, 1)
        self.category_combo = _CategoryComboBox(epg_page)
        self.category_combo.setMinimumWidth(84)
        self.category_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.category_combo.currentIndexChanged.connect(self._apply_filters)
        self._filter_row.addWidget(self.category_combo, 1)
        self.availability_combo = QComboBox(epg_page)
        self.availability_combo.setMinimumWidth(92)
        self.availability_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        for text, value in (
            ("全部状态", "all"),
            ("仅看可用", "available"),
            ("未检测", "unknown"),
            ("不可用", "unavailable"),
            ("我的收藏", "favorite"),
        ):
            self.availability_combo.addItem(text, value)
        self.availability_combo.setCurrentIndex(self.availability_combo.findData("all"))
        self.availability_combo.currentIndexChanged.connect(self._on_availability_changed)
        self._filter_row.addWidget(self.availability_combo, 1)
        epg_lay.addLayout(self._filter_row)

        self._quick_filter_bar = QWidget(epg_page)
        self._quick_filter_bar.setObjectName("studioLiveQuickFilterBar")
        qf_lay = QHBoxLayout(self._quick_filter_bar)
        qf_lay.setContentsMargins(0, 0, 0, 0)
        qf_lay.setSpacing(6)
        self.recent_filter_pill = self._button("最近常看", parent=self._quick_filter_bar)
        self.recent_filter_pill.setObjectName("studioLiveRecentPill")
        self.recent_filter_pill.setProperty("pill", True)
        self.recent_filter_pill.setCheckable(True)
        self.recent_filter_pill.setMinimumHeight(28)
        self.recent_filter_pill.setIcon(_theme_icon("history", "muted", 13, fallback="timer"))
        self.recent_filter_pill.setIconSize(QSize(13, 13))
        self.recent_filter_pill.setToolTip("筛选最近收看的频道")
        self.recent_filter_pill.toggled.connect(self._on_recent_filter_toggled)
        qf_lay.addWidget(self.recent_filter_pill, 0)
        self.favorite_filter_pill = self._button("收藏置顶", parent=self._quick_filter_bar)
        self.favorite_filter_pill.setObjectName("studioLiveFavPill")
        self.favorite_filter_pill.setProperty("pill", True)
        self.favorite_filter_pill.setCheckable(True)
        self.favorite_filter_pill.setMinimumHeight(28)
        self.favorite_filter_pill.setIcon(_theme_icon("star", "muted", 13, fallback="bolt"))
        self.favorite_filter_pill.setIconSize(QSize(13, 13))
        self.favorite_filter_pill.setToolTip("仅看星标置顶频道")
        self.favorite_filter_pill.toggled.connect(self._on_favorite_filter_toggled)
        qf_lay.addWidget(self.favorite_filter_pill, 0)
        self.recent_count_lbl = QLabel("", self._quick_filter_bar)
        self.recent_count_lbl.setProperty("role", "muted")
        self.recent_count_lbl.hide()
        qf_lay.addWidget(self.recent_count_lbl, 0)
        qf_lay.addStretch(1)
        epg_lay.addWidget(self._quick_filter_bar)

        # Compact "最近常看" (up to 12 recently watched channels) quick-access horizontal strip
        self.recent_strip_wrap = QFrame(epg_page)
        self.recent_strip_wrap.setObjectName("studioLiveRecentStrip")
        rs_outer = QHBoxLayout(self.recent_strip_wrap)
        rs_outer.setContentsMargins(0, 0, 0, 0)
        rs_outer.setSpacing(0)
        self.recent_strip_scroll = _HorizontalWheelScrollArea(self.recent_strip_wrap)
        self.recent_strip_scroll.setObjectName("studioLiveRecentStripScroll")
        self.recent_strip_scroll.setWidgetResizable(True)
        self.recent_strip_scroll.setFrameShape(QFrame.NoFrame)
        self.recent_strip_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.recent_strip_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.recent_strip_bar = QWidget(self.recent_strip_scroll)
        self.recent_strip_bar.setObjectName("studioLiveRecentStripBar")
        self._recent_strip_lay = QHBoxLayout(self.recent_strip_bar)
        self._recent_strip_lay.setContentsMargins(0, 2, 0, 2)
        self._recent_strip_lay.setSpacing(5)
        self._recent_strip_lay.addStretch(1)
        self.recent_strip_scroll.setWidget(self.recent_strip_bar)
        rs_outer.addWidget(self.recent_strip_scroll, 1)
        self.recent_strip_wrap.hide()
        epg_lay.addWidget(self.recent_strip_wrap)

        self.channel_count_lbl = QLabel("当前可选 0 个 · 尚未加载频道源", epg_page)
        self.channel_count_lbl.setObjectName("studioLiveCountBadge")
        self.channel_count_lbl.setProperty("role", "muted")
        self.channel_count_lbl.setWordWrap(True)
        epg_lay.addWidget(self.channel_count_lbl)

        self.loading_pulse_bar = LoadingPulseBar(epg_page, height=3)
        self.loading_pulse_bar.hide()
        epg_lay.addWidget(self.loading_pulse_bar)

        self.channel_list_stack = QStackedWidget(epg_page)
        self.channel_list_stack.setMinimumHeight(180)
        self._channel_model = _LazyChannelListModel(self)
        self.channel_list = VirtualChannelListView(self.channel_list_stack, shared_model=self._channel_model)
        self.channel_list.setMinimumHeight(180)
        self.channel_list.itemClicked.connect(self._play_list_item)
        self.channel_list.itemDoubleClicked.connect(self._play_list_item)
        self.channel_list.favorite_toggled.connect(self._toggle_row_favorite)
        self.channel_list.channel_hovered.connect(self._on_channel_hovered)
        self.channel_list.channel_focused.connect(self._on_channel_focused)
        self.channel_list.zap_requested.connect(self._on_zap_requested)
        self.channel_list.verticalScrollBar().valueChanged.connect(self._schedule_viewport_probe)
        self.channel_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.channel_list.customContextMenuRequested.connect(
            lambda pos: self._open_channel_context_menu(self.channel_list, pos)
        )
        self.channel_list.installEventFilter(self)
        self.channel_list_stack.addWidget(self.channel_list)

        self.channel_skeleton = ShimmerSkeleton(self.channel_list_stack, rows=6, card_height=48)
        self.channel_skeleton.setObjectName("studioLiveChannelSkeleton")
        self.channel_list_stack.addWidget(self.channel_skeleton)

        self.channel_empty_state = EmptyState(
            "尚未加载频道",
            "当前可选 0 个频道 · 请选择地区频道源或导入自定义订阅",
            icon_name="tv",
            action_text="选择地区频道源",
            on_action=self._on_live_empty_primary_action,
            secondary_text="",
            on_secondary=self._on_live_empty_secondary_action,
            parent=self.channel_list_stack,
        )
        self.channel_list_stack.addWidget(self.channel_empty_state)
        self.channel_list_stack.setCurrentWidget(self.channel_empty_state)
        epg_lay.addWidget(self.channel_list_stack, 1)

        self._policy_panel = QFrame(epg_page)
        self._policy_panel.setObjectName("studioLivePolicyPanel")
        policy_grid = QGridLayout(self._policy_panel)
        policy_grid.setContentsMargins(10, 8, 10, 8)
        policy_grid.setHorizontalSpacing(10)
        policy_grid.setVerticalSpacing(4)
        self.auto_failover_check = QCheckBox("自动换台", self._policy_panel)
        self.auto_failover_check.setToolTip("失败时换源或换台，最多试4路")
        self.auto_failover_check.setChecked(True)
        self.auto_failover_check.toggled.connect(self._update_left_strategy_summary)
        policy_grid.addWidget(self.auto_failover_check, 0, 0)
        self.hide_dead_check = QCheckBox("隐藏失效", self._policy_panel)
        self.hide_dead_check.setToolTip("隐藏不可用、受限或需登录的频道")
        self.hide_dead_check.toggled.connect(self._on_hide_dead_toggled)
        policy_grid.addWidget(self.hide_dead_check, 0, 1)
        self.live_proxy_check = QCheckBox("直播代理", self._policy_panel)
        self.live_proxy_check.setToolTip("直播与探活走代理，仅限公网")
        self.live_proxy_check.toggled.connect(self._on_live_proxy_toggled)
        policy_grid.addWidget(self.live_proxy_check, 1, 0)
        self.audio_only_check = QCheckBox("仅音频", self._policy_panel)
        self.audio_only_check.setToolTip("隐藏画面，继续播放声音")
        self.audio_only_check.toggled.connect(self._on_audio_only_toggled)
        policy_grid.addWidget(self.audio_only_check, 1, 1)
        self._policy_panel.hide()
        epg_lay.addWidget(self._policy_panel)

        play_row = QHBoxLayout()
        play_row.setSpacing(6)
        self._policy_toggle_btn = self._button("播放策略", parent=epg_page)
        self._policy_toggle_btn.setProperty("pill", True)
        self._policy_toggle_btn.setCheckable(True)
        self._policy_toggle_btn.setMinimumHeight(30)
        self._policy_toggle_btn.setIconSize(QSize(13, 13))
        self._policy_toggle_btn.setToolTip("展开或收起播放策略")
        self._policy_toggle_btn.toggled.connect(self._toggle_policy_panel)
        play_row.addWidget(self._policy_toggle_btn, 0)
        self._left_strategy_summary_lbl = QLabel("自动换台 · 直连", epg_page)
        self._left_strategy_summary_lbl.setObjectName("studioLiveStrategySummary")
        self._left_strategy_summary_lbl.setProperty("role", "muted")
        self._left_strategy_summary_lbl.setWordWrap(True)
        self._left_strategy_summary_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._left_strategy_summary_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        play_row.addWidget(self._left_strategy_summary_lbl, 1)
        epg_lay.addLayout(play_row)
        self._side_stack.addWidget(epg_page)

        # Left Tab 1 (dir_page: M3U Import + Global Directory Cards) is built lazily via _ensure_dir_tab().

        # ---- Right Theater Stage (Video Player dominates viewport) ----
        player_panel = QWidget(splitter)
        player_panel.setMinimumWidth(460)
        player_layout = QVBoxLayout(player_panel)
        self._player_layout = player_layout
        player_layout.setContentsMargins(6, 0, 0, 0)
        player_layout.setSpacing(6)

        # Lightweight non-blocking top failover notice & all-failed recovery bar
        self.failover_banner = QFrame(player_panel)
        self.failover_banner.setObjectName("studioLiveFailoverBanner")
        fb_lay = QHBoxLayout(self.failover_banner)
        fb_lay.setContentsMargins(12, 8, 12, 8)
        fb_lay.setSpacing(8)
        self.failover_banner_lbl = QLabel("", self.failover_banner)
        self.failover_banner_lbl.setWordWrap(True)
        self.failover_banner_lbl.setProperty("role", "strong")
        fb_lay.addWidget(self.failover_banner_lbl, 1)
        self.failover_reprobe_btn = self._button("重新测速", primary=True, parent=self.failover_banner)
        self.failover_reprobe_btn.setMinimumHeight(26)
        self.failover_reprobe_btn.setToolTip("重新测速当前频道源")
        self.failover_reprobe_btn.clicked.connect(self.reprobe_and_recover_station)
        self.failover_reprobe_btn.hide()
        fb_lay.addWidget(self.failover_reprobe_btn, 0)
        self.failover_dismiss_btn = self._button("关闭", parent=self.failover_banner)
        self.failover_dismiss_btn.setMinimumHeight(26)
        self.failover_dismiss_btn.setToolTip("关闭提示")
        self.failover_dismiss_btn.clicked.connect(self._hide_failover_banner)
        fb_lay.addWidget(self.failover_dismiss_btn, 0)
        self.failover_banner.hide()
        player_layout.addWidget(self.failover_banner, 0)

        self.stage = QStackedWidget(player_panel)
        self.stage.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.stage.setMinimumHeight(260)
        self.placeholder = _LiveStagePlaceholder(self._on_live_empty_primary_action, self.stage)
        self.stage.addWidget(self.placeholder)

        # Audio-only companion surface (hides video while keeping audio playing)
        self._audio_only_card = QFrame(self.stage)
        self._audio_only_card.setObjectName("studioLiveAudioOnlyCard")
        ao_lay = QVBoxLayout(self._audio_only_card)
        ao_lay.setContentsMargins(24, 24, 24, 24)
        ao_lay.setSpacing(8)
        ao_lay.addStretch(1)
        self._audio_only_badge = QLabel("仅音频", self._audio_only_card)
        self._audio_only_badge.setAlignment(Qt.AlignCenter)
        self._audio_only_badge.setProperty("role", "eyebrow")
        ao_lay.addWidget(self._audio_only_badge)
        self._audio_only_title = QLabel("正在收听", self._audio_only_card)
        self._audio_only_title.setAlignment(Qt.AlignCenter)
        self._audio_only_title.setProperty("role", "strong")
        ao_lay.addWidget(self._audio_only_title)
        self._audio_only_sub = QLabel(self._audio_only_card)
        self._audio_only_sub.hide()
        self._audio_only_sub.setAlignment(Qt.AlignCenter)
        self._audio_only_sub.setWordWrap(True)
        self._audio_only_sub.setProperty("role", "muted")
        ao_lay.addWidget(self._audio_only_sub)
        ao_lay.addStretch(1)
        self.stage.addWidget(self._audio_only_card)
        self.stage.installEventFilter(self)
        self.placeholder.installEventFilter(self)
        self._audio_only_card.installEventFilter(self)
        player_layout.addWidget(self.stage, 1)

        # Native Right-Stage Playback Control Bar (Play/Pause, Volume, Mute, Recall Pill, Route Pill, PiP, Fullscreen)
        self.stage_ctrl_bar = QFrame(player_panel)
        self.stage_ctrl_bar.setObjectName("studioLiveStageCtrlBar")
        scb_lay = QHBoxLayout(self.stage_ctrl_bar)
        scb_lay.setContentsMargins(8, 6, 8, 6)
        scb_lay.setSpacing(6)

        self.stage_play_btn = self._button("播放", primary=True, parent=self.stage_ctrl_bar)
        self.stage_play_btn.setObjectName("studioLiveStagePlayBtn")
        self.stage_play_btn.setMinimumHeight(30)
        self.stage_play_btn.setIcon(_theme_icon("play", "accent_fg", 14, fallback="play"))
        self.stage_play_btn.setIconSize(QSize(14, 14))
        self.stage_play_btn.setToolTip("播放 / 暂停 (空格)")
        self.stage_play_btn.setAccessibleName("播放或暂停")
        self.stage_play_btn.clicked.connect(self.toggle_stage_play_pause)
        scb_lay.addWidget(self.stage_play_btn, 0)

        self.stage_mute_btn = self._button("", parent=self.stage_ctrl_bar)
        self.stage_mute_btn.setObjectName("studioLiveStageMuteBtn")
        self.stage_mute_btn.setProperty("chrome", "tool")
        self.stage_mute_btn.setProperty("iconOnly", True)
        self.stage_mute_btn.setCheckable(True)
        self.stage_mute_btn.setFixedSize(30, 30)
        self.stage_mute_btn.setIcon(_theme_icon("volume", "text", 15, fallback="volume"))
        self.stage_mute_btn.setIconSize(QSize(15, 15))
        self.stage_mute_btn.setToolTip("静音 / 取消静音 (M)")
        self.stage_mute_btn.setAccessibleName("静音切换")
        self.stage_mute_btn.clicked.connect(self._on_stage_mute_clicked)
        scb_lay.addWidget(self.stage_mute_btn, 0)

        self.stage_vol_slider = _LiveClickJumpSlider(Qt.Horizontal, self.stage_ctrl_bar, wheel_step=2)
        self.stage_vol_slider.setObjectName("studioLiveStageVolSlider")
        self.stage_vol_slider.setRange(0, 100)
        self.stage_vol_slider.setValue(self._stage_volume)
        self.stage_vol_slider.setMinimumWidth(64)
        self.stage_vol_slider.setMaximumWidth(116)
        self.stage_vol_slider.setToolTip("点击或滚轮调音量")
        self.stage_vol_slider.setAccessibleName("直播音量")
        self.stage_vol_slider.valueChanged.connect(self._on_stage_volume_changed)
        scb_lay.addWidget(self.stage_vol_slider, 0)

        self.stage_vol_lbl = QLabel(f"{self._stage_volume}%", self.stage_ctrl_bar)
        self.stage_vol_lbl.setObjectName("studioLiveStageVolLbl")
        self.stage_vol_lbl.setFont(mono_font(8.5))
        self.stage_vol_lbl.setProperty("role", "muted")
        self.stage_vol_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        scb_lay.addWidget(self.stage_vol_lbl, 0)

        scb_lay.addStretch(1)

        self.stage_recall_btn = self._button("回看", parent=self.stage_ctrl_bar)
        self.stage_recall_btn.setObjectName("studioLiveStageRecallPill")
        self.stage_recall_btn.setProperty("pill", True)
        self.stage_recall_btn.setMinimumHeight(28)
        self.stage_recall_btn.setIcon(_theme_icon("history", "text", 13, fallback="timer"))
        self.stage_recall_btn.setIconSize(QSize(13, 13))
        self.stage_recall_btn.setToolTip("回看上一台 (Backspace)")
        self.stage_recall_btn.setAccessibleName("回看上一台")
        self.stage_recall_btn.setEnabled(False)
        self.stage_recall_btn.clicked.connect(self.recall_previous_channel)
        scb_lay.addWidget(self.stage_recall_btn, 0)

        self.stage_route_btn = self._button("切换线路", parent=self.stage_ctrl_bar)
        self.stage_route_btn.setObjectName("studioLiveStageRoutePill")
        self.stage_route_btn.setProperty("pill", True)
        self.stage_route_btn.setMinimumHeight(28)
        self.stage_route_btn.setIcon(_theme_icon("sync", "text", 13, fallback="globe"))
        self.stage_route_btn.setIconSize(QSize(13, 13))
        self.stage_route_btn.setToolTip("切换下一可用线路")
        self.stage_route_btn.setAccessibleName("切换直播线路")
        self.stage_route_btn.clicked.connect(self.switch_next_route)
        self.stage_route_btn.setContextMenuPolicy(Qt.CustomContextMenu)
        self.stage_route_btn.customContextMenuRequested.connect(self._open_stage_route_menu)
        scb_lay.addWidget(self.stage_route_btn, 0)

        self.stage_pip_btn = self._button("画中画", parent=self.stage_ctrl_bar)
        self.stage_pip_btn.setObjectName("studioLiveStagePipBtn")
        self.stage_pip_btn.setMinimumHeight(28)
        self.stage_pip_btn.setIcon(_theme_icon("pip", "text", 14, fallback="pip"))
        self.stage_pip_btn.setIconSize(QSize(14, 14))
        self.stage_pip_btn.setToolTip("画中画小窗 (Alt+P)")
        self.stage_pip_btn.setAccessibleName("画中画小窗")
        self.stage_pip_btn.clicked.connect(self.pip_requested.emit)
        scb_lay.addWidget(self.stage_pip_btn, 0)

        self.stage_fs_btn = self._button("全屏", parent=self.stage_ctrl_bar)
        self.stage_fs_btn.setObjectName("studioLiveStageFsBtn")
        self.stage_fs_btn.setMinimumHeight(28)
        self.stage_fs_btn.setIcon(_theme_icon("maximize", "text", 14, fallback="maximize"))
        self.stage_fs_btn.setIconSize(QSize(14, 14))
        self.stage_fs_btn.setToolTip("切换全屏 (F)")
        self.stage_fs_btn.setAccessibleName("切换全屏")
        self.stage_fs_btn.clicked.connect(self.toggle_fullscreen)
        scb_lay.addWidget(self.stage_fs_btn, 0)

        for _ctrl_w in (
            self.stage_ctrl_bar,
            self.stage_play_btn,
            self.stage_mute_btn,
            self.stage_vol_slider,
            self.stage_recall_btn,
            self.stage_route_btn,
            self.stage_pip_btn,
            self.stage_fs_btn,
        ):
            _ctrl_w.installEventFilter(self)

        player_layout.addWidget(self.stage_ctrl_bar, 0)

        # Top-level Qt.Tool OSD & fullscreen drawer overlays are built lazily on first use via _ensure_*().

        # Compact broadcast info & quick actions bar underneath the player
        self.stage_panel = QFrame(player_panel)
        self.stage_panel.setObjectName("studioSurfaceCard")
        panel_layout = QVBoxLayout(self.stage_panel)
        panel_layout.setContentsMargins(14, 10, 14, 10)
        panel_layout.setSpacing(6)

        head_row = QHBoxLayout()
        head_row.setSpacing(8)
        self.stop_back_btn = self._button("‹ 停止返回", parent=self.stage_panel)
        self.stop_back_btn.setObjectName("liveStopBackBtn")
        self.stop_back_btn.setMinimumHeight(26)
        self.stop_back_btn.setToolTip("停止直播并返回")
        self.stop_back_btn.clicked.connect(self.stop_playback)
        self.stop_back_btn.hide()
        head_row.addWidget(self.stop_back_btn)
        self.stage_title = QLabel(self.stage_panel)
        self.stage_title.setProperty("role", "strong")
        self.stage_title.setWordWrap(True)
        head_row.addWidget(self.stage_title, 0)
        self.status_lbl = QLabel(self.stage_panel)
        self.status_lbl.setProperty("role", "muted")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.status_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        head_row.addWidget(self.status_lbl, 1)
        panel_layout.addLayout(head_row)

        self.stage_detail = QLabel(self.stage_panel)
        self.stage_detail.setWordWrap(True)
        self.stage_detail.setProperty("role", "muted")
        panel_layout.addWidget(self.stage_detail)

        # Flat tonal EPG section separated by 1px hairline divider (zero nested borders)
        self.epg_panel = QFrame(self.stage_panel)
        self.epg_panel.setObjectName("studioLiveEpgPanel")
        epg_panel_lay = QVBoxLayout(self.epg_panel)
        epg_panel_lay.setContentsMargins(2, 8, 2, 4)
        epg_panel_lay.setSpacing(4)
        self.epg_now_lbl = QLabel(f"正在播出 · {NO_EPG_TEXT}", self.epg_panel)
        self.epg_now_lbl.setProperty("role", "strong")
        self.epg_now_lbl.setWordWrap(True)
        epg_panel_lay.addWidget(self.epg_now_lbl)
        self.epg_progress_bar = _EpgProgressBar(self.epg_panel)
        epg_panel_lay.addWidget(self.epg_progress_bar)
        epg_next_row = QHBoxLayout()
        epg_next_row.setContentsMargins(0, 0, 0, 0)
        epg_next_row.setSpacing(8)
        self.epg_next_lbl = QLabel("接下来 · 暂无后续节目", self.epg_panel)
        self.epg_next_lbl.setProperty("role", "muted")
        self.epg_next_lbl.setWordWrap(True)
        epg_next_row.addWidget(self.epg_next_lbl, 1)
        self.epg_remind_btn = self._button("预约提醒 / 录制", parent=self.epg_panel)
        self.epg_remind_btn.setProperty("pill", True)
        self.epg_remind_btn.setMinimumHeight(26)
        self.epg_remind_btn.setToolTip("提醒或录制下一档节目")
        self.epg_remind_btn.clicked.connect(self._on_epg_remind_clicked)
        epg_next_row.addWidget(self.epg_remind_btn, 0)
        self.live_rec_cancel_btn = self._button("取消录制", parent=self.epg_panel)
        self.live_rec_cancel_btn.setProperty("pill", True)
        self.live_rec_cancel_btn.setMinimumHeight(26)
        self.live_rec_cancel_btn.setToolTip("取消当前正在进行的录制")
        self.live_rec_cancel_btn.clicked.connect(lambda _c=False: self.cancel_scheduled_recording())
        self.live_rec_cancel_btn.hide()
        epg_next_row.addWidget(self.live_rec_cancel_btn, 0)
        self.live_rec_open_dir_btn = self._button("打开目录", parent=self.epg_panel)
        self.live_rec_open_dir_btn.setProperty("pill", True)
        self.live_rec_open_dir_btn.setMinimumHeight(26)
        self.live_rec_open_dir_btn.setToolTip("打开录制文件所在目录")
        self.live_rec_open_dir_btn.clicked.connect(lambda _c=False: self.open_last_recording_dir())
        self.live_rec_open_dir_btn.hide()
        epg_next_row.addWidget(self.live_rec_open_dir_btn, 0)
        self.live_rec_retry_btn = self._button("重试录制", parent=self.epg_panel)
        self.live_rec_retry_btn.setProperty("pill", True)
        self.live_rec_retry_btn.setMinimumHeight(26)
        self.live_rec_retry_btn.setToolTip("重新启动上一次直播录制")
        self.live_rec_retry_btn.clicked.connect(lambda _c=False: self.retry_last_recording())
        self.live_rec_retry_btn.hide()
        epg_next_row.addWidget(self.live_rec_retry_btn, 0)
        epg_panel_lay.addLayout(epg_next_row)
        panel_layout.addWidget(self.epg_panel)

        # Flat tonal 4-metric channel detail strip separated by 1px hairline divider
        self.channel_detail_card = QFrame(self.stage_panel)
        self.channel_detail_card.setObjectName("studioLiveDetailCard")
        detail_lay = QHBoxLayout(self.channel_detail_card)
        detail_lay.setContentsMargins(2, 6, 2, 2)
        detail_lay.setSpacing(12)
        metric_font = mono_font(8.5)
        self.detail_res_lbl = QLabel("分辨率：--", self.channel_detail_card)
        self.detail_bitrate_lbl = QLabel("码率：--", self.channel_detail_card)
        self.detail_latency_lbl = QLabel("延迟：--", self.channel_detail_card)
        self.detail_route_lbl = QLabel("线路：--", self.channel_detail_card)
        for lbl in (
            self.detail_res_lbl,
            self.detail_bitrate_lbl,
            self.detail_latency_lbl,
            self.detail_route_lbl,
        ):
            lbl.setFont(metric_font)
            lbl.setProperty("role", "muted")
            lbl.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Preferred)
            detail_lay.addWidget(lbl)
        detail_lay.addStretch(1)
        panel_layout.addWidget(self.channel_detail_card)

        self.stage_actions = QHBoxLayout()
        self.stage_actions.setSpacing(6)
        self.first_available_btn = self._button("播放首个可用", primary=True, parent=self.stage_panel)
        self.first_available_btn.setMinimumHeight(28)
        self.first_available_btn.clicked.connect(self.play_first_available)
        self.reprobe_btn = self._button("测速刷新", parent=self.stage_panel)
        self.reprobe_btn.setProperty("pill", True)
        self.reprobe_btn.setMinimumHeight(28)
        self.reprobe_btn.clicked.connect(self.reprobe_channels)
        self.show_all_btn = self._button("显示全部", parent=self.stage_panel)
        self.show_all_btn.setMinimumHeight(28)
        self.show_all_btn.clicked.connect(self.show_all_channels)
        self.next_available_btn = self._button("换源或换台", primary=True, parent=self.stage_panel)
        self.next_available_btn.setMinimumHeight(28)
        self.next_available_btn.clicked.connect(self.play_next_available)
        self.retry_btn = self._button("重试", parent=self.stage_panel)
        self.retry_btn.setProperty("pill", True)
        self.retry_btn.setMinimumHeight(28)
        self.retry_btn.clicked.connect(self.retry_current)
        self.favorite_btn = self._button("收藏频道", parent=self.stage_panel)
        self.favorite_btn.setProperty("pill", True)
        self.favorite_btn.setMinimumHeight(28)
        self.favorite_btn.clicked.connect(self.toggle_current_favorite)
        self.resume_last_btn = self._button("恢复上次频道", parent=self.stage_panel)
        self.resume_last_btn.setProperty("pill", True)
        self.resume_last_btn.setMinimumHeight(28)
        self.resume_last_btn.setToolTip("恢复上次收看的频道")
        self.resume_last_btn.clicked.connect(lambda _c=False: self.restore_last_watched_channel(auto_play=True))
        self.resume_last_btn.hide()
        self.diagnostic_btn = self._button("复制诊断", parent=self.stage_panel)
        self.diagnostic_btn.setMinimumHeight(28)
        self.diagnostic_btn.clicked.connect(self.copy_diagnostics)
        for button in (
            self.first_available_btn, self.resume_last_btn, self.reprobe_btn, self.show_all_btn,
            self.next_available_btn, self.retry_btn, self.favorite_btn,
        ):
            self.stage_actions.addWidget(button)
        self.stage_actions.addStretch(1)
        self.stage_actions.addWidget(self.diagnostic_btn)
        panel_layout.addLayout(self.stage_actions)
        player_layout.addWidget(self.stage_panel, 0)

        # Backward-compatible aliases pointing to the single right-stage transport controls
        self.play_btn = self.stage_play_btn
        self.stop_btn = self.stop_back_btn

        self._splitter = splitter
        splitter.setSizes((380, 820))
        self._sync_region_chips(DEFAULT_LIVE_SOURCE_KEY)
        prefs = self._load_prefs()
        self._cached_init_prefs = prefs
        self._hydrate_last_watched_from_prefs(prefs)
        self._hydrate_recent_channels_from_prefs(prefs)
        self.live_proxy_check.blockSignals(True)
        self.live_proxy_check.setChecked(bool(prefs.get("use_live_proxy", False)))
        self.live_proxy_check.blockSignals(False)
        self.hide_dead_check.blockSignals(True)
        self.hide_dead_check.setChecked(bool(prefs.get("hide_dead_channels", False)) if self._auto_probe else False)
        self.hide_dead_check.blockSignals(False)
        self.audio_only_check.blockSignals(True)
        self.audio_only_check.setChecked(bool(prefs.get("audio_only_mode", False)) if self._auto_probe else False)
        self.audio_only_check.blockSignals(False)
        self._sync_live_proxy_ui()
        self._update_left_strategy_summary()
        _bind_theme_changed(self, "_refresh_theme_icons")
        self._refresh_theme_icons()
        self._update_stage_panel()
        self._in_live_init = False

    _LAZY_KEYPAD_OSD_ATTRS = frozenset({"_keypad_osd"})
    _LAZY_STAGE_OSD_ATTRS = frozenset({"_stage_osd"})
    _LAZY_FS_EPG_ATTRS = frozenset({"_fs_epg_bar", "_fs_epg_title_lbl", "_fs_epg_progress_bar"})
    _LAZY_FS_DRAWER_ATTRS = frozenset({
        "_fs_drawer",
        "_fs_title",
        "_fs_close_btn",
        "_fs_search_edit",
        "_fs_search_icon",
        "_fs_channel_list",
    })
    _LAZY_DIR_TAB_ATTRS = frozenset({
        "dir_page",
        "_dir_page",
        "import_name_edit",
        "import_edit",
        "_paste_icon",
        "import_btn",
        "import_local_btn",
        "_dir_scroll",
        "_dir_scroll_content",
        "_dir_scroll_layout",
        "_custom_sources_header",
        "_custom_sources_wrap",
        "_custom_sources_lay",
    })

    def __getattr__(self, name: str):
        d = self.__dict__
        if not d.get("_closed", False) and _qt_valid(self):
            if name in self._LAZY_DIR_TAB_ATTRS:
                if not d.get("_building_dir_tab", False) and "_side_stack" in d:
                    self._ensure_dir_tab()
                    if name in d:
                        return d[name]
            elif name in self._LAZY_KEYPAD_OSD_ATTRS:
                if not d.get("_building_keypad_osd", False):
                    d["_building_keypad_osd"] = True
                    try:
                        self._ensure_keypad_osd()
                    finally:
                        d["_building_keypad_osd"] = False
                    if name in d:
                        return d[name]
            elif name in self._LAZY_STAGE_OSD_ATTRS:
                if not d.get("_building_stage_osd", False):
                    d["_building_stage_osd"] = True
                    try:
                        self._ensure_stage_osd()
                    finally:
                        d["_building_stage_osd"] = False
                    if name in d:
                        return d[name]
            elif name in self._LAZY_FS_EPG_ATTRS:
                if not d.get("_building_fs_epg", False):
                    d["_building_fs_epg"] = True
                    try:
                        self._ensure_fs_epg_bar()
                    finally:
                        d["_building_fs_epg"] = False
                    if name in d:
                        return d[name]
            elif name in self._LAZY_FS_DRAWER_ATTRS:
                if not d.get("_building_fs_drawer", False) and "channel_list" in d:
                    d["_building_fs_drawer"] = True
                    try:
                        self._ensure_fs_drawer()
                    finally:
                        d["_building_fs_drawer"] = False
                    if name in d:
                        return d[name]
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    @property
    def custom_source_store(self) -> LiveCustomSourceStore:
        st = self._custom_source_store
        if st is None:
            st = LiveCustomSourceStore()
            self._custom_source_store = st
        return st

    @custom_source_store.setter
    def custom_source_store(self, value: LiveCustomSourceStore | None) -> None:
        self._custom_source_store = value

    @custom_source_store.deleter
    def custom_source_store(self) -> None:
        self._custom_source_store = None

    @property
    def epg_service(self) -> Any:
        svc = self._epg_service
        if svc is None:
            svc = _lazy_attr("LiveEpgService")()
            self._epg_service = svc
        return svc

    @epg_service.setter
    def epg_service(self, value: Any) -> None:
        self._epg_service = value

    @epg_service.deleter
    def epg_service(self) -> None:
        self._epg_service = None

    def _ensure_dir_tab(self) -> QWidget | None:
        d = self.__dict__
        existing = d.get("_dir_page")
        if _qt_valid(existing):
            return existing
        if d.get("_closed", False) or d.get("_building_dir_tab", False) or not _qt_valid(self):
            return None
        side_stack = d.get("_side_stack")
        if not _qt_valid(side_stack):
            return None
        d["_building_dir_tab"] = True
        try:
            dir_page = QWidget(side_stack)
            dir_lay = QVBoxLayout(dir_page)
            dir_lay.setContentsMargins(0, 0, 0, 0)
            dir_lay.setSpacing(8)

            self.import_name_edit = QLineEdit(dir_page)
            self.import_name_edit.setPlaceholderText("订阅名称（可选）")
            self.import_name_edit.setClearButtonEnabled(True)
            dir_lay.addWidget(self.import_name_edit)
            self.import_edit = QLineEdit(dir_page)
            self.import_edit.setAccessibleName("粘贴公开播放列表地址")
            self.import_edit.setAccessibleDescription("支持 M3U、M3U8 和 TVBox TXT 地址")
            self.import_edit.setToolTip("粘贴公开播放列表地址")
            self._paste_icon = self.import_edit.addAction(_theme_icon("paste"), QLineEdit.LeadingPosition)
            self.import_edit.setClearButtonEnabled(True)
            self.import_edit.returnPressed.connect(self.import_playlist)
            dir_lay.addWidget(self.import_edit)
            import_btn_row = QHBoxLayout()
            import_btn_row.setSpacing(6)
            self.import_btn = self._button("保存订阅源", primary=True, parent=dir_page)
            self.import_btn.clicked.connect(self.import_playlist)
            import_btn_row.addWidget(self.import_btn, 1)
            self.import_local_btn = self._button("导入本地源", parent=dir_page)
            self.import_local_btn.setToolTip("支持M3U/M3U8/TXT，可拖入")
            self.import_local_btn.setAccessibleDescription("支持本地 M3U、M3U8 及 TVBox TXT（#genre#）；可拖入页面导入")
            self.import_local_btn.clicked.connect(self.choose_local_playlist)
            import_btn_row.addWidget(self.import_local_btn)
            dir_lay.addLayout(import_btn_row)

            scroll = QScrollArea(dir_page)
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            scroll_content = QWidget(scroll)
            scroll_layout = QVBoxLayout(scroll_content)
            scroll_layout.setContentsMargins(2, 0, 6, 0)
            scroll_layout.setSpacing(8)
            scroll.setWidget(scroll_content)
            dir_lay.addWidget(scroll, 1)
            self._dir_scroll = scroll
            self._dir_scroll_content = scroll_content
            self._dir_scroll_layout = scroll_layout

            self._custom_sources_header = self._section_title("已保存的订阅源", scroll_content)
            scroll_layout.addWidget(self._custom_sources_header)
            self._custom_sources_wrap = QWidget(scroll_content)
            self._custom_sources_lay = QVBoxLayout(self._custom_sources_wrap)
            self._custom_sources_lay.setContentsMargins(0, 0, 0, 0)
            self._custom_sources_lay.setSpacing(6)
            scroll_layout.addWidget(self._custom_sources_wrap)
            self._custom_sources_header.hide()
            self._custom_sources_wrap.hide()
            side_stack.addWidget(dir_page)
            self._dir_page = dir_page
            self.dir_page = dir_page

            if not d.get("_in_live_init", False) and not d.get("_dpi_sync_pending", False):
                for w in (self.import_btn, self.import_local_btn, self.import_edit, self.import_name_edit):
                    if _qt_valid(w):
                        w.setMinimumHeight(max(28, w.sizeHint().height()))
            self._apply_stage_theme_styles()
            return dir_page
        finally:
            d["_building_dir_tab"] = False

    @property
    def health_store(self) -> LiveHealthStore:
        st = self._health_store
        if st is None:
            st = LiveHealthStore()
            self._health_store = st
        return st

    @health_store.setter
    def health_store(self, value: LiveHealthStore | None) -> None:
        self._health_store = value

    def _start_health_store_preload(self) -> None:
        if self._closed or self._health_store is not None or self._health_store_worker is not None:
            return
        worker = FnWorker(lambda _stop: LiveHealthStore(), abandon=True)
        self._health_store_worker = worker

        def _done(result, err, current=worker) -> None:
            if self._health_store_worker is current:
                self._health_store_worker = None
            release(current)
            if self._closed or err is not None or result is None:
                if result is not None and result is not self._health_store:
                    try:
                        result.close()
                    except (OSError, RuntimeError, ValueError) as exc:
                        _LOG.debug("close discarded health store failed: %s", exc)
                return
            if self._health_store is None:
                self._health_store = result
                if self._channels:
                    self._apply_filters(preserve_scroll=True)
                    self._update_stage_panel()
            elif result is not self._health_store:
                try:
                    result.close()
                except (OSError, RuntimeError, ValueError) as exc:
                    _LOG.debug("close duplicate health store failed: %s", exc)

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        worker.start()

    def _ensure_keypad_osd(self) -> QLabel:
        osd = self.__dict__.get("_keypad_osd")
        if _qt_valid(osd):
            return osd
        osd = QLabel(self)
        osd.setObjectName("studioLiveKeypadOsd")
        osd.setWindowFlags(
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowDoesNotAcceptFocus
            | Qt.WindowTransparentForInput
            | Qt.WindowStaysOnTopHint
        )
        osd.setAttribute(Qt.WA_ShowWithoutActivating, True)
        osd.setFont(mono_font(22.0))
        osd.setAlignment(Qt.AlignCenter)
        osd.hide()
        self.__dict__["_keypad_osd"] = osd
        self._apply_overlay_theme_styles()
        return osd

    def _ensure_stage_osd(self) -> QLabel:
        osd = self.__dict__.get("_stage_osd")
        if _qt_valid(osd):
            return osd
        osd = QLabel(self)
        osd.setObjectName("studioLiveStageOsd")
        osd.setWindowFlags(
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowDoesNotAcceptFocus
            | Qt.WindowTransparentForInput
            | Qt.WindowStaysOnTopHint
        )
        osd.setAttribute(Qt.WA_ShowWithoutActivating, True)
        osd.setAlignment(Qt.AlignCenter)
        osd.setTextFormat(Qt.PlainText)
        osd.hide()
        self.__dict__["_stage_osd"] = osd
        self._apply_overlay_theme_styles()
        return osd

    def _ensure_fs_epg_bar(self) -> QFrame:
        bar = self.__dict__.get("_fs_epg_bar")
        if _qt_valid(bar):
            return bar
        bar = QFrame(self)
        bar.setObjectName("studioLiveFsEpgBar")
        bar.setWindowFlags(
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowDoesNotAcceptFocus
            | Qt.WindowTransparentForInput
            | Qt.WindowStaysOnTopHint
        )
        bar.setAttribute(Qt.WA_ShowWithoutActivating, True)
        fs_epg_lay = QVBoxLayout(bar)
        fs_epg_lay.setContentsMargins(12, 6, 12, 6)
        fs_epg_lay.setSpacing(4)
        title_lbl = QLabel(self._fs_epg_title_text, bar)
        title_lbl.setObjectName("studioLiveFsEpgTitle")
        title_lbl.setProperty("role", "strong")
        title_lbl.setTextFormat(Qt.PlainText)
        title_lbl.setAlignment(Qt.AlignCenter)
        fs_epg_lay.addWidget(title_lbl)
        prog_bar = _EpgProgressBar(bar)
        prog_bar.setMinimumWidth(200)
        prog_bar.set_progress(self._fs_epg_progress_val)
        fs_epg_lay.addWidget(prog_bar)
        bar.hide()
        self.__dict__["_fs_epg_bar"] = bar
        self.__dict__["_fs_epg_title_lbl"] = title_lbl
        self.__dict__["_fs_epg_progress_bar"] = prog_bar
        self._apply_overlay_theme_styles()
        return bar

    def _ensure_fs_drawer(self) -> QFrame:
        drawer = self.__dict__.get("_fs_drawer")
        if _qt_valid(drawer):
            return drawer
        drawer = QFrame(self)
        drawer.setObjectName("studioLiveFsDrawer")
        drawer.setWindowFlags(
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
        )
        drawer.setFocusPolicy(Qt.StrongFocus)
        fsd_lay = QVBoxLayout(drawer)
        fsd_lay.setContentsMargins(12, 10, 12, 10)
        fsd_lay.setSpacing(6)
        fsd_hdr = QHBoxLayout()
        fsd_title = QLabel("频道列表", drawer)
        fsd_title.setProperty("role", "strong")
        fsd_hdr.addWidget(fsd_title, 1)
        close_btn = self._button("", parent=drawer)
        close_btn.setFixedSize(26, 24)
        close_btn.setIcon(_theme_icon("x", "text", 13, fallback="x"))
        close_btn.setIconSize(QSize(13, 13))
        close_btn.setStyleSheet("padding: 0px;")
        close_btn.setAccessibleName("关闭频道列表")
        close_btn.setToolTip("关闭频道列表")
        close_btn.clicked.connect(drawer.hide)
        fsd_hdr.addWidget(close_btn)
        fsd_lay.addLayout(fsd_hdr)
        self._fs_search_edit = QLineEdit(drawer)
        self._fs_search_edit.setAccessibleName("筛选频道")
        fs_search_icon = self._fs_search_edit.addAction(_theme_icon("search"), QLineEdit.LeadingPosition)
        if hasattr(self, "search_edit") and _qt_valid(self.search_edit):
            self._fs_search_edit.setText(self.search_edit.text())
        self._fs_search_edit.textChanged.connect(self.search_edit.setText)
        fsd_lay.addWidget(self._fs_search_edit)
        fs_list = VirtualChannelListView(
            drawer, shared_model=self.channel_list.channel_model
        )
        fs_list.itemClicked.connect(self._play_fs_drawer_item)
        fs_list.itemDoubleClicked.connect(self._play_fs_drawer_item)
        fs_list.favorite_toggled.connect(self._toggle_row_favorite)
        fs_list.channel_hovered.connect(self._on_channel_hovered)
        fs_list.channel_focused.connect(self._on_channel_focused)
        fs_list.zap_requested.connect(self._on_zap_requested)
        fs_list.setContextMenuPolicy(Qt.CustomContextMenu)
        fs_list.customContextMenuRequested.connect(
            lambda pos, lv=fs_list: self._open_channel_context_menu(lv, pos)
        )
        fsd_lay.addWidget(fs_list, 1)
        drawer.installEventFilter(self)
        self._fs_search_edit.installEventFilter(self)
        fs_list.installEventFilter(self)
        drawer.hide()
        self.__dict__["_fs_drawer"] = drawer
        self.__dict__["_fs_title"] = fsd_title
        self.__dict__["_fs_close_btn"] = close_btn
        self.__dict__["_fs_search_icon"] = fs_search_icon
        self.__dict__["_fs_channel_list"] = fs_list
        self._apply_overlay_theme_styles()
        return drawer

    def _apply_overlay_theme_styles(self) -> None:
        qapp = QApplication.instance()
        has_global_qss = bool(
            isinstance(qapp, QApplication) and "QMainWindow#ogStudio" in qapp.styleSheet()
        )
        keypad_osd = self.__dict__.get("_keypad_osd")
        stage_osd = self.__dict__.get("_stage_osd")
        fs_epg_bar = self.__dict__.get("_fs_epg_bar")
        fs_drawer = self.__dict__.get("_fs_drawer")
        fs_title = self.__dict__.get("_fs_title")
        if has_global_qss:
            for w in (keypad_osd, stage_osd, fs_epg_bar, fs_drawer, fs_title):
                if _qt_valid(w) and w.styleSheet():
                    w.setStyleSheet("")
            return
        surface = studio_theme.token("surface")
        surface3 = studio_theme.token("surface3")
        text_col = studio_theme.token("text")
        border_strong = studio_theme.token("border_strong")
        if _qt_valid(keypad_osd):
            keypad_osd.setStyleSheet(
                f"#studioLiveKeypadOsd {{ background: {surface3}; color: {text_col}; "
                f"border: 1px solid {border_strong}; border-radius: 12px; "
                f"padding: 6px 16px; font-weight: 700; }}"
            )
        if _qt_valid(stage_osd):
            stage_osd.setStyleSheet(
                f"#studioLiveStageOsd {{ background: {surface3}; color: {text_col}; "
                f"border: 1px solid {border_strong}; border-radius: 12px; "
                f"padding: 6px 14px; font-weight: 600; }}"
            )
        if _qt_valid(fs_epg_bar):
            fs_epg_bar.setStyleSheet(
                f"#studioLiveFsEpgBar {{ background: {surface3}; color: {text_col}; "
                f"border: 1px solid {border_strong}; border-radius: 8px; }}"
                f"#studioLiveFsEpgTitle {{ color: {text_col}; background: transparent; border: none; font-weight: 600; }}"
            )
        if _qt_valid(fs_drawer):
            fs_drawer.setStyleSheet(
                f"#studioLiveFsDrawer {{ background: {surface}; "
                f"border-right: 1px solid {border_strong}; }}"
            )
        if _qt_valid(fs_title):
            fs_title.setStyleSheet(f"color: {text_col};")

    def _new_single_shot_timer(self, interval_ms: int, slot) -> QTimer:
        tmr = QTimer(self)
        tmr.setSingleShot(True)
        tmr.setInterval(int(interval_ms))
        tmr.timeout.connect(slot)
        return tmr

    def _on_search_text_changed(self, _text: str = "") -> None:
        if self._closed:
            return
        if _qt_valid(getattr(self, "_search_debounce_timer", None)):
            self._search_debounce_timer.start()

    def _on_search_debounce_timeout(self) -> None:
        if self._closed:
            return
        self._apply_filters()

    def _load_prefs(self) -> dict:
        return load_live_prefs() if self._prefs_path is None else load_live_prefs(self._prefs_path)

    def _save_prefs(self, patch: dict) -> bool:
        if isinstance(self._cached_init_prefs, dict) and isinstance(patch, dict):
            self._cached_init_prefs = {**self._cached_init_prefs, **patch}
        return save_live_prefs(patch) if self._prefs_path is None else save_live_prefs(patch, self._prefs_path)

    def _ensure_directory_cards_built(self) -> None:
        if self._directory_cards_built:
            return
        if self._ensure_dir_tab() is None:
            return
        self._directory_cards_built = True
        scroll_content = self.__dict__.get("_dir_scroll_content")
        scroll_layout = self.__dict__.get("_dir_scroll_layout")
        if scroll_content is None or scroll_layout is None:
            return
        self._refresh_custom_sources_ui()
        scroll_layout.addWidget(self._section_title("全球频道分类直达（电视 29 · 电台 29 · 实景 20）", scroll_content))
        fl_modes = _lazy_attr("FAMELACK_MODES")
        fl_cats = _lazy_attr("FAMELACK_CATEGORIES")
        get_fl_counts = _lazy_attr("get_famelack_category_counts")
        for mode_spec in fl_modes:
            card = self._card(scroll_content)
            cl = card.layout()
            hdr = QHBoxLayout()
            hdr.setSpacing(6)
            counts = get_fl_counts(mode_spec.key)
            all_cnt = counts.get("all", 0)
            specs = fl_cats.get(mode_spec.key, ())
            title = QLabel(f"{mode_spec.label} · {len(specs)} 分类（{all_cnt:,}）", card)
            title.setProperty("role", "strong")
            title.setWordWrap(True)
            hdr.addWidget(title, 1)
            open_all_btn = self._button("浏览全部", primary=True, parent=card)
            open_all_btn.setMinimumHeight(24)
            open_all_btn.clicked.connect(
                lambda _c=False, mk=mode_spec.key: self.show_famelack_mode(mk, "all")
            )
            hdr.addWidget(open_all_btn, 0)
            cl.addLayout(hdr)
            desc = QLabel(mode_spec.description, card)
            desc.setWordWrap(True)
            desc.setProperty("role", "muted")
            cl.addWidget(desc)
            grid = QGridLayout()
            grid.setContentsMargins(0, 4, 0, 2)
            grid.setHorizontalSpacing(6)
            grid.setVerticalSpacing(5)
            grid.setColumnStretch(0, 1)
            grid.setColumnStretch(1, 1)
            for idx, cat_spec in enumerate(specs):
                c_cnt = counts.get(cat_spec.slug, 0)
                cbtn = QPushButton(f"{cat_spec.label} ({c_cnt})", card)
                cbtn.setProperty("liveCatChip", True)
                cbtn.setCursor(Qt.PointingHandCursor)
                cbtn.setMinimumWidth(0)
                cbtn.setMinimumHeight(26)
                cbtn.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
                cbtn.setToolTip(f"打开 {mode_spec.label} · {cat_spec.label}（{c_cnt} 个频道）")
                cbtn.clicked.connect(
                    lambda _c=False, mk=mode_spec.key, sl=cat_spec.slug: self.show_famelack_mode(mk, sl)
                )
                self._famelack_dir_category_btns[(mode_spec.key, cat_spec.slug)] = cbtn
                grid.addWidget(cbtn, idx // 2, idx % 2)
            cl.addLayout(grid)
            scroll_layout.addWidget(card)
        scroll_layout.addWidget(self._section_title("全球公开源目录", scroll_content))
        for source in GLOBAL_PUBLIC_SOURCES:
            card = self._source_card(source, scroll_content)
            self._source_cards_map[source.key] = card
            scroll_layout.addWidget(card)
        scroll_layout.addStretch(1)

    @property
    def _source_cards(self) -> dict[str, QFrame]:
        self._ensure_directory_cards_built()
        return self._source_cards_map

    @property
    def is_catalog_loading(self) -> bool:
        return bool(self._is_loading_catalog)

    @property
    def failover_timeout_sec(self) -> float:
        return float(self._failover_timeout_sec)

    def set_failover_timeout(self, timeout_sec: float) -> None:
        self._failover_timeout_sec = max(0.05, float(timeout_sec or DEFAULT_FAILOVER_TIMEOUT_SEC))
        self._failover_watchdog.setInterval(self._compute_watchdog_interval_ms())

    def _compute_watchdog_interval_ms(self) -> int:
        return max(20, min(200, int(round(self._failover_timeout_sec * 200))))

    def _set_catalog_loading(self, active: bool, status_text: str = "") -> None:
        want = bool(active)
        self._is_loading_catalog = want
        if hasattr(self, "loading_pulse_bar"):
            self.loading_pulse_bar.set_loading(want and not self._fullscreen)
        if want and not self._in_source_merge_callback and hasattr(self, "channel_skeleton"):
            self.channel_list_stack.setCurrentWidget(self.channel_skeleton)
        if status_text:
            self._set_status(status_text)

    def _show_failover_banner(self, message: str, *, all_failed: bool = False) -> None:
        if not hasattr(self, "failover_banner"):
            return
        self._failover_banner_timer.stop()
        self.failover_banner_lbl.setText(self._safe_text(message))
        self.failover_reprobe_btn.setVisible(bool(all_failed))
        self.failover_reprobe_btn.setEnabled(bool(all_failed))
        self.failover_banner.setProperty("state", "err" if all_failed else "warn")
        self._apply_stage_theme_styles()
        if not self._closed:
            self.failover_banner.show()
            if not all_failed and not self._page_hidden:
                self._failover_banner_timer.start()

    def _hide_failover_banner(self) -> None:
        self._failover_banner_timer.stop()
        if hasattr(self, "failover_banner"):
            self.failover_banner.hide()
            self.failover_reprobe_btn.hide()

    @property
    def _auto_switched(self) -> bool:
        return self._auto_switch_hops > 0

    @_auto_switched.setter
    def _auto_switched(self, value: bool) -> None:
        self._auto_switch_hops = 1 if value else 0

    @property
    def _prev_channel(self) -> LiveChannel | None:
        return self._previous_played_channel

    @_prev_channel.setter
    def _prev_channel(self, channel: LiveChannel | None) -> None:
        self._previous_played_channel = channel

    def _update_left_strategy_summary(self, *_args) -> None:
        lbl = getattr(self, "_left_strategy_summary_lbl", None)
        if not _qt_valid(lbl):
            return
        bits: list[str] = [
            "自动换台" if (hasattr(self, "auto_failover_check") and self.auto_failover_check.isChecked()) else "手动换台",
            "代理" if (hasattr(self, "live_proxy_check") and self.live_proxy_check.isChecked()) else "直连",
        ]
        if hasattr(self, "audio_only_check") and self.audio_only_check.isChecked():
            bits.append("仅音频")
        if hasattr(self, "hide_dead_check") and self.hide_dead_check.isChecked():
            bits.append("隐藏失效")
        lbl.setText(" · ".join(bits))

    def _toggle_policy_panel(self, checked: bool) -> None:
        if hasattr(self, "_policy_panel"):
            self._policy_panel.setVisible(bool(checked) and not self._fullscreen)
        if hasattr(self, "loading_pulse_bar"):
            self.loading_pulse_bar.setVisible((not self._fullscreen) and self._is_loading_catalog)
        if hasattr(self, "_policy_toggle_btn"):
            role = "accent_fg" if checked else "muted"
            self._policy_toggle_btn.setIcon(_theme_icon("sliders", role, 13, fallback="settings"))

    def _apply_stage_theme_styles(self) -> None:
        if getattr(self, "_closed", False) or not _qt_valid(self):
            return
        qapp = QApplication.instance()
        has_global_qss = bool(
            isinstance(qapp, QApplication) and "QMainWindow#ogStudio" in qapp.styleSheet()
        )
        fb = self.__dict__.get("failover_banner")
        failover_state = str(fb.property("state") or "warn") if _qt_valid(fb) else "warn"
        dir_built = "_dir_scroll_content" in self.__dict__
        stage_sig = (
            has_global_qss,
            studio_theme.name,
            studio_theme.accent_key,
            studio_theme.density,
            int(getattr(studio_theme, "scale_pct", 100) or 100),
            "" if has_global_qss else failover_state,
            False if has_global_qss else dir_built,
        )
        if stage_sig == getattr(self, "_applied_stage_theme_sig", None):
            if has_global_qss and _qt_valid(fb):
                prev_fb_state = getattr(self, "_applied_failover_state", None)
                if prev_fb_state != failover_state:
                    self._applied_failover_state = failover_state
                    st = fb.style()
                    if st is not None:
                        st.unpolish(fb)
                        st.polish(fb)
            return
        self._applied_stage_theme_sig = stage_sig
        self._applied_failover_state = failover_state
        self._apply_overlay_theme_styles()
        if has_global_qss:
            for attr in (
                "epg_panel",
                "stage_ctrl_bar",
                "channel_detail_card",
                "_policy_panel",
                "failover_banner",
                "failover_banner_lbl",
                "recent_filter_pill",
                "favorite_filter_pill",
                "recent_strip_wrap",
                "_catalog_mode_bar",
                "_dir_scroll_content",
            ):
                w = self.__dict__.get(attr)
                if _qt_valid(w) and w.styleSheet():
                    w.setStyleSheet("")
            if _qt_valid(fb):
                st = fb.style()
                if st is not None:
                    st.unpolish(fb)
                    st.polish(fb)
            return
        div = studio_theme.token("divider")
        card2 = studio_theme.token("card2")
        surface3 = studio_theme.token("surface3")
        text_col = studio_theme.token("text")
        border_strong = studio_theme.token("border_strong")
        if hasattr(self, "epg_panel"):
            self.epg_panel.setStyleSheet(
                f"#studioLiveEpgPanel {{ background: transparent; border: none; "
                f"border-top: 1px solid {div}; border-radius: 0px; }}"
            )
        if hasattr(self, "stage_ctrl_bar"):
            card_bg = studio_theme.token("card")
            border_col_sc = studio_theme.token("border")
            hover_col_sc = studio_theme.token("hover")
            accent_col_sc = studio_theme.token("accent")
            track_col_sc = studio_theme.token("track")
            disabled_col_sc = studio_theme.token("disabled")
            self.stage_ctrl_bar.setStyleSheet(
                f"#studioLiveStageCtrlBar {{ background: {card_bg}; border: 1px solid {border_col_sc}; border-radius: 8px; }}"
                f"#studioLiveStageVolSlider::groove:horizontal {{ height: 4px; background: {track_col_sc}; border-radius: 2px; }}"
                f"#studioLiveStageVolSlider::sub-page:horizontal {{ height: 4px; background: {accent_col_sc}; border-radius: 2px; }}"
                f"#studioLiveStageVolSlider::handle:horizontal {{ width: 12px; height: 12px; margin: -4px 0px; "
                f"border-radius: 6px; background: {accent_col_sc}; border: 1px solid {border_strong}; }}"
                f"#studioLiveStageRecallPill {{ background: {card2}; color: {text_col}; "
                f"border: 1px solid {border_col_sc}; border-radius: 13px; padding: 3px 8px; font-weight: 500; }}"
                f"#studioLiveStageRecallPill:hover {{ background: {hover_col_sc}; border-color: {border_strong}; }}"
                f"#studioLiveStageRecallPill:disabled {{ color: {disabled_col_sc}; }}"
                f"#studioLiveStageRoutePill {{ background: {card2}; color: {text_col}; "
                f"border: 1px solid {border_col_sc}; border-radius: 13px; padding: 3px 8px; font-weight: 500; }}"
                f"#studioLiveStageRoutePill:hover {{ background: {hover_col_sc}; border-color: {border_strong}; }}"
            )
        if hasattr(self, "channel_detail_card"):
            self.channel_detail_card.setStyleSheet(
                f"#studioLiveDetailCard {{ background: transparent; border: none; "
                f"border-top: 1px solid {div}; border-radius: 0px; }}"
            )
        if hasattr(self, "_policy_panel"):
            self._policy_panel.setStyleSheet(
                f"#studioLivePolicyPanel {{ background: {card2}; border: 1px solid {div}; border-radius: 8px; }}"
            )
        if hasattr(self, "failover_banner"):
            is_err = self.failover_banner.property("state") == "err"
            banner_bg = studio_theme.token("err_bg" if is_err else "card2")
            banner_edge = studio_theme.token("err" if is_err else "border_strong")
            self.failover_banner.setStyleSheet(
                f"#studioLiveFailoverBanner {{ background: {banner_bg}; color: {text_col}; "
                f"border: 1px solid {banner_edge}; border-radius: 8px; }}"
            )
            if hasattr(self, "failover_banner_lbl"):
                self.failover_banner_lbl.setStyleSheet(f"color: {text_col}; background: transparent; border: none;")
        if hasattr(self, "recent_filter_pill"):
            border_col = studio_theme.token("border")
            hover_col = studio_theme.token("hover")
            accent_col = studio_theme.token("accent")
            accent_bg = studio_theme.token("accent_bg")
            accent_fg = studio_theme.token("accent_fg")
            pill_qss_tpl = (
                "#{oid} {{ background: {card2}; color: {text}; "
                "border: 1px solid {border}; border-radius: 13px; "
                "padding: 4px 10px; font-weight: 500; }}"
                "#{oid}:hover {{ background: {hover}; border-color: {bstrong}; }}"
                "#{oid}:checked {{ background: {abg}; color: {accent}; "
                "border: 1px solid {accent}; font-weight: 600; }}"
            )
            self.recent_filter_pill.setStyleSheet(
                pill_qss_tpl.format(
                    oid="studioLiveRecentPill",
                    card2=card2,
                    text=text_col,
                    border=border_col,
                    hover=hover_col,
                    bstrong=border_strong,
                    abg=accent_bg,
                    accent=accent_col,
                )
            )
            if hasattr(self, "favorite_filter_pill"):
                self.favorite_filter_pill.setStyleSheet(
                    pill_qss_tpl.format(
                        oid="studioLiveFavPill",
                        card2=card2,
                        text=text_col,
                        border=border_col,
                        hover=hover_col,
                        bstrong=border_strong,
                        abg=accent_bg,
                        accent=accent_col,
                    )
                )
            if hasattr(self, "recent_strip_wrap"):
                self.recent_strip_wrap.setStyleSheet(
                    f"#studioLiveRecentStrip {{ background: transparent; border: none; }}"
                    f"#studioLiveRecentStripScroll, #studioLiveRecentStripBar {{ background: transparent; border: none; }}"
                    f"QPushButton[liveRecentChip='true'] {{ background: {card2}; color: {text_col}; "
                    f"border: 1px solid {border_col}; border-radius: 12px; "
                    f"padding: 2px 9px; font-weight: 500; }}"
                    f"QPushButton[liveRecentChip='true']:hover {{ background: {hover_col}; border-color: {border_strong}; }}"
                    f"QPushButton[liveRecentChip='true'][liveRecentActive='true'] {{ background: {accent_col}; "
                    f"color: {accent_fg}; border: 1px solid {accent_col}; font-weight: 600; }}"
                )
            if hasattr(self, "_catalog_mode_bar"):
                self._catalog_mode_bar.setStyleSheet(
                    f"#studioLiveModeBar {{ background: {card2}; border: 1px solid {border_col}; border-radius: 8px; }}"
                    f"QPushButton[liveModeBtn='true'] {{ background: transparent; color: {text_col}; "
                    f"border: none; border-radius: 6px; padding: 3px 6px; font-weight: 500; }}"
                    f"QPushButton[liveModeBtn='true']:hover {{ background: {hover_col}; }}"
                    f"QPushButton[liveModeBtn='true']:checked {{ background: {accent_col}; color: {accent_fg}; font-weight: 600; }}"
                )
            dir_content = self.__dict__.get("_dir_scroll_content")
            if _qt_valid(dir_content):
                dir_content.setStyleSheet(
                    f"QPushButton[liveCatChip='true'] {{ background: {surface3}; color: {text_col}; "
                    f"border: 1px solid {border_strong}; border-radius: 6px; padding: 3px 8px; font-size: 12px; text-align: left; }}"
                    f"QPushButton[liveCatChip='true']:hover {{ background: {hover_col}; border-color: {accent_col}; }}"
                )

    def _refresh_theme_icons(self, *_args) -> None:
        if self._closed or not _qt_valid(self):
            return
        self._search_icon.setIcon(_theme_icon("search"))
        fs_search_icon = self.__dict__.get("_fs_search_icon")
        if _qt_valid(fs_search_icon):
            fs_search_icon.setIcon(_theme_icon("search"))
        paste_icon = self.__dict__.get("_paste_icon")
        if _qt_valid(paste_icon):
            paste_icon.setIcon(_theme_icon("paste"))
        idx = self._side_stack.currentIndex() if hasattr(self, "_side_stack") else 0
        if hasattr(self, "_epg_tab_btn"):
            self._epg_tab_btn.setIcon(_theme_icon("tv", "accent_fg" if idx == 0 else "text", 14, fallback="list"))
        if hasattr(self, "_dir_tab_btn"):
            self._dir_tab_btn.setIcon(_theme_icon("layers", "accent_fg" if idx == 1 else "text", 14, fallback="globe"))
        if hasattr(self, "_policy_toggle_btn"):
            pol_role = "accent_fg" if self._policy_toggle_btn.isChecked() else "muted"
            self._policy_toggle_btn.setIcon(_theme_icon("sliders", pol_role, 13, fallback="settings"))
        if hasattr(self, "recent_filter_pill"):
            rec_role = "accent" if self.recent_filter_pill.isChecked() else "muted"
            self.recent_filter_pill.setIcon(_theme_icon("history", rec_role, 13, fallback="timer"))
        if hasattr(self, "favorite_filter_pill"):
            fav_role = "accent" if self.favorite_filter_pill.isChecked() else "muted"
            self.favorite_filter_pill.setIcon(_theme_icon("star", fav_role, 13, fallback="bolt"))
        if hasattr(self, "famelack_sync_btn"):
            self.famelack_sync_btn.setIcon(_theme_icon("refresh", "text", 13, fallback="globe"))
            self.famelack_sync_btn.setIconSize(QSize(13, 13))
        fs_close_btn = self.__dict__.get("_fs_close_btn")
        if _qt_valid(fs_close_btn):
            fs_close_btn.setIcon(_theme_icon("x", "text", 13, fallback="x"))
        if hasattr(self, "stage_ctrl_bar"):
            self._sync_stage_control_bar()
        feat_chip = self._region_chips.get("featured") if hasattr(self, "_region_chips") else None
        if feat_chip is not None:
            feat_chip.setIcon(_theme_icon("bolt", "accent", 14, fallback="globe"))
        if getattr(self, "_sources_tab_chip", None) is not None:
            self._sources_tab_chip.setIcon(_theme_icon("globe", "text", 14))
        self._apply_stage_theme_styles()
        if hasattr(self, "epg_progress_bar"):
            self.epg_progress_bar.update()
        fs_epg_prog = self.__dict__.get("_fs_epg_progress_bar")
        if _qt_valid(fs_epg_prog):
            fs_epg_prog.update()
        for lv in (getattr(self, "channel_list", None), self.__dict__.get("_fs_channel_list")):
            if _qt_valid(lv) and _qt_valid(lv.viewport()):
                lv.viewport().update()
        if not self._in_live_init and not self.isVisible() and self._dpi_sync_pending:
            return
        self._sync_dpi_control_heights()

    def _sync_dpi_control_heights(self) -> None:
        """Ensure buttons, combos, strip, and header never clip at 150%/200% DPI."""
        if getattr(self, "_closed", False) or not _qt_valid(self):
            return
        if getattr(self, "_in_live_init", False):
            self._dpi_sync_pending = True
            return
        self._dpi_sync_pending = False
        if hasattr(self, "_header"):
            hdr_h = max(26, self._header.sizeHint().height())
            self._header.setMinimumHeight(hdr_h)
        targets = (
            ("_epg_tab_btn", 30),
            ("_dir_tab_btn", 30),
            ("global_search_btn", 30),
            ("famelack_sync_btn", 30),
            ("recent_filter_pill", 28),
            ("favorite_filter_pill", 28),
            ("_policy_toggle_btn", 30),
            ("import_btn", 28),
            ("import_local_btn", 28),
            ("failover_reprobe_btn", 26),
            ("failover_dismiss_btn", 26),
            ("stop_back_btn", 26),
            ("stage_play_btn", 30),
            ("stage_recall_btn", 28),
            ("stage_route_btn", 28),
            ("stage_pip_btn", 28),
            ("stage_fs_btn", 28),
            ("epg_remind_btn", 26),
            ("live_rec_cancel_btn", 26),
            ("live_rec_open_dir_btn", 26),
            ("live_rec_retry_btn", 26),
            ("first_available_btn", 28),
            ("reprobe_btn", 28),
            ("show_all_btn", 28),
            ("next_available_btn", 28),
            ("retry_btn", 28),
            ("favorite_btn", 28),
            ("resume_last_btn", 28),
            ("diagnostic_btn", 28),
        )
        d = self.__dict__
        for attr, base_h in targets:
            btn = d.get(attr)
            if _qt_valid(btn):
                btn.setMinimumHeight(max(base_h, btn.sizeHint().height()))
        for mbtn in d.get("_famelack_mode_btns", {}).values():
            if _qt_valid(mbtn):
                mbtn.setMinimumHeight(max(26, mbtn.sizeHint().height()))
        for inp_attr in (
            "source_region_combo",
            "famelack_category_combo",
            "country_combo",
            "category_combo",
            "availability_combo",
            "search_edit",
            "import_edit",
            "import_name_edit",
        ):
            inp = d.get(inp_attr)
            if _qt_valid(inp):
                inp.setMinimumHeight(max(28, inp.sizeHint().height()))
        max_chip_h = 26
        for chip in getattr(self, "_recent_strip_buttons", ()):
            if _qt_valid(chip):
                ch = max(24, chip.sizeHint().height())
                chip.setMinimumHeight(ch)
                if ch > max_chip_h:
                    max_chip_h = ch
        if hasattr(self, "recent_strip_scroll") and _qt_valid(self.recent_strip_scroll):
            self.recent_strip_scroll.setFixedHeight(max_chip_h + 6)
        if hasattr(self, "stage_mute_btn") and _qt_valid(self.stage_mute_btn):
            play_h = self.stage_play_btn.minimumHeight() if hasattr(self, "stage_play_btn") else 30
            side = max(30, play_h)
            self.stage_mute_btn.setFixedSize(side, side)
        if hasattr(self, "stage_vol_lbl") and _qt_valid(self.stage_vol_lbl):
            vfm = QFontMetrics(self.stage_vol_lbl.font())
            self.stage_vol_lbl.setMinimumWidth(max(36, vfm.horizontalAdvance("100%") + 8))
        if hasattr(self, "_directory") and _qt_valid(self._directory):
            fm = QFontMetrics(self.font())
            need_w = max(340, fm.horizontalAdvance("最近常看收藏置顶已看12台") + 110)
            self._directory.setMinimumWidth(min(480, need_w))
            self._directory.setMaximumWidth(max(500, min(620, need_w + 140)))

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event is None:
            return
        etype = event.type()
        if etype == QEvent.Type.WindowStateChange:
            self._sync_epg_tick_timer_visibility()
        elif etype in {
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
            QEvent.Type.PaletteChange,
        }:
            if self.isVisible() or not self._dpi_sync_pending:
                self._sync_dpi_control_heights()

    def _on_hide_dead_toggled(self, checked: bool) -> None:
        try:
            self._save_prefs({"hide_dead_channels": bool(checked)})
        except (OSError, ValueError, TypeError) as exc:
            _LOG.debug("save hide_dead_channels pref failed: %s", exc)
        self._update_left_strategy_summary()
        self._apply_filters()

    def _current_live_nav_mode(self) -> str:
        if hasattr(self, "_side_stack") and self._side_stack.currentIndex() == 1:
            return "live_sources"
        if hasattr(self, "availability_combo") and self.availability_combo.currentData() == "favorite":
            return "live_fav"
        mode = getattr(self, "_catalog_mode", "curated")
        if mode == "tv":
            return "live_tv"
        if mode == "radio":
            return "live_radio"
        if mode == "webcams":
            return "live_webcams"
        return "live_home"

    def _emit_live_nav_mode(self) -> None:
        if getattr(self, "_closed", False) or getattr(self, "_syncing_nav_mode", False):
            return
        self.live_nav_mode_changed.emit(self._current_live_nav_mode())

    def _sync_favorite_pill_ui(self) -> None:
        if not hasattr(self, "favorite_filter_pill") or not _qt_valid(self.favorite_filter_pill):
            return
        want = (self.availability_combo.currentData() or "all") == "favorite"
        if self.favorite_filter_pill.isChecked() != want:
            self.favorite_filter_pill.blockSignals(True)
            self.favorite_filter_pill.setChecked(want)
            self.favorite_filter_pill.blockSignals(False)
        fav_role = "accent" if want else "muted"
        self.favorite_filter_pill.setIcon(_theme_icon("star", fav_role, 13, fallback="bolt"))

    def _on_favorite_filter_toggled(self, checked: bool) -> None:
        target_mode = "favorite" if checked else "all"
        idx = self.availability_combo.findData(target_mode)
        if idx >= 0 and self.availability_combo.currentIndex() != idx:
            self.availability_combo.setCurrentIndex(idx)
        else:
            self._sync_favorite_pill_ui()
            self._apply_filters(preserve_scroll=False)
            self._emit_live_nav_mode()

    def _on_availability_changed(self, _index: int = -1) -> None:
        if (
            hasattr(self, "recent_filter_pill")
            and self.recent_filter_pill.isChecked()
            and (self.availability_combo.currentData() or "all") != "all"
        ):
            self.recent_filter_pill.blockSignals(True)
            self.recent_filter_pill.setChecked(False)
            self.recent_filter_pill.blockSignals(False)
            self._sync_recent_pill_ui()
        self._sync_favorite_pill_ui()
        self._apply_filters()
        self._emit_live_nav_mode()

    @staticmethod
    def _sanitize_recent_ids(raw_ids) -> list[str]:
        if not isinstance(raw_ids, (list, tuple)):
            return []
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in raw_ids:
            if not isinstance(item, str):
                continue
            key = item.strip()
            if not key or len(key) > 256 or "://" in key or key in seen:
                continue
            seen.add(key)
            cleaned.append(key)
            if len(cleaned) >= MAX_RECENT_CHANNELS:
                break
        return cleaned

    @staticmethod
    def _sanitize_recent_snapshots(raw_items, valid_ids: Sequence[str] | None = None) -> dict[str, dict]:
        if not isinstance(raw_items, (list, tuple)):
            return {}
        allowed = set(valid_ids) if valid_ids is not None else None
        out: dict[str, dict] = {}
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            name = " ".join(str(item.get("name") or "").split())[:120]
            if not key or len(key) > 256 or "://" in key or not name:
                continue
            if allowed is not None and key not in allowed:
                continue
            if key in out:
                continue
            src_type = str(item.get("source_type") or "hls").strip().lower()
            if src_type not in {"hls", "stream", "youtube_live"}:
                continue
            safe_url = ""
            raw_url = str(item.get("url") or "").strip()
            if raw_url:
                try:
                    safe_url = _live_catalog_mod.validate_public_http_url(raw_url, resolve_dns=False)
                except (ValueError, TypeError, _live_catalog_mod.PublicHTTPURLError) as exc:
                    _LOG.debug("skip unsafe recent channel url for %s: %s", key, exc)
                    safe_url = ""
            out[key] = {
                "key": key,
                "name": name,
                "provider": str(item.get("provider") or "Public")[:80],
                "country": str(item.get("country") or "国际")[:48],
                "language": str(item.get("language") or "")[:48],
                "category": str(item.get("category") or "综合频道")[:48],
                "url": safe_url,
                "source_type": src_type,
                "logo": str(item.get("logo") or "")[:256],
                "group": str(item.get("group") or "")[:120],
                "tvg_id": str(item.get("tvg_id") or "")[:120],
            }
            if len(out) >= MAX_RECENT_CHANNELS:
                break
        return out

    def _hydrate_recent_channels_from_prefs(self, prefs: dict | None = None) -> None:
        if self._prefs_path is None and not self._auto_probe:
            self._sync_recent_pill_ui()
            self._rebuild_recent_strip()
            return
        data = prefs if isinstance(prefs, dict) else self._load_prefs()
        self._recent_channel_ids = self._sanitize_recent_ids(data.get("recent_channel_ids"))
        self._recent_channel_snapshots = self._sanitize_recent_snapshots(
            data.get("recent_channels"),
            valid_ids=self._recent_channel_ids,
        )
        self._sync_recent_pill_ui()
        self._rebuild_recent_strip()

    def _sync_recent_pill_ui(self) -> None:
        if hasattr(self, "recent_filter_pill") and _qt_valid(self.recent_filter_pill):
            rec_role = "accent" if self.recent_filter_pill.isChecked() else "muted"
            self.recent_filter_pill.setIcon(_theme_icon("history", rec_role, 13, fallback="timer"))
        if hasattr(self, "recent_count_lbl") and _qt_valid(self.recent_count_lbl):
            cnt = len(self._recent_channel_ids)
            if cnt > 0:
                self.recent_count_lbl.setText(f"已看 {cnt} 台")
                self.recent_count_lbl.show()
            else:
                self.recent_count_lbl.setText("")
                self.recent_count_lbl.hide()

    def _resolve_recent_channel(self, channel_key: str) -> LiveChannel | None:
        if not channel_key:
            return None
        for ch in self._channels:
            if ch.key == channel_key:
                return ch
        snap = self._recent_channel_snapshots.get(channel_key)
        if snap and snap.get("url"):
            try:
                return LiveChannel.from_dict(snap)
            except (TypeError, ValueError, KeyError) as exc:
                _LOG.debug("reconstruct recent channel %s failed: %s", channel_key, exc)
        return None

    def _recent_display_label(self, channel_key: str) -> str:
        ch = self._resolve_recent_channel(channel_key)
        raw_name = ch.name if ch is not None else str((self._recent_channel_snapshots.get(channel_key) or {}).get("name") or channel_key)
        clean = " ".join(str(raw_name or channel_key).split())
        short = clean[:8] + "…" if len(clean) > 8 else clean
        if self.health_store.is_favorite(channel_key):
            return f"★ {short}"
        return short

    def _rebuild_recent_strip(self) -> None:
        if not hasattr(self, "recent_strip_wrap") or not _qt_valid(self.recent_strip_wrap):
            return
        if not hasattr(self, "_recent_strip_lay") or not _qt_valid(self._recent_strip_lay):
            return
        self._recent_strip_buttons.clear()
        clear_layout_safely(self._recent_strip_lay)
        ids = self._recent_channel_ids[:MAX_RECENT_CHANNELS]
        if not ids:
            self._recent_strip_lay.addStretch(1)
            self.recent_strip_wrap.hide()
            return
        active_key = self._current_channel.key if self._current_channel is not None else ""
        anchor_key = self._failover_anchor_channel.key if self._failover_anchor_channel is not None else ""
        max_chip_h = 26
        for key in ids:
            chip = QPushButton(self._recent_display_label(key), self.recent_strip_bar)
            chip.setProperty("liveRecentChip", True)
            chip.setProperty("liveRecentActive", key in {active_key, anchor_key} and bool(active_key))
            chip.setProperty("recentChannelKey", key)
            chip.setCursor(Qt.PointingHandCursor)
            chip.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            chip.setToolTip("播放最近频道")
            chip_h = max(24, chip.sizeHint().height())
            chip.setMinimumHeight(chip_h)
            if chip_h > max_chip_h:
                max_chip_h = chip_h
            chip.clicked.connect(lambda _c=False, k=key: self._play_recent_chip(k))
            self._recent_strip_lay.addWidget(chip, 0)
            self._recent_strip_buttons.append(chip)
        self._recent_strip_lay.addStretch(1)
        if _qt_valid(self.recent_strip_scroll):
            self.recent_strip_scroll.setFixedHeight(max_chip_h + 6)
        self.recent_strip_wrap.setVisible(not self._fullscreen)

    def _play_recent_chip(self, channel_key: str) -> None:
        target = self._resolve_recent_channel(channel_key)
        if target is None:
            self._set_status("该最近频道不在当前目录且无可用地址。")
            return
        self.play_channel(target)
        self.scroll_to_current_channel()

    def recent_channel_ids(self) -> tuple[str, ...]:
        """Return recently tuned channel IDs ordered from most to least recent (up to 12)."""
        return tuple(self._recent_channel_ids)

    def recent_strip_channel_keys(self) -> tuple[str, ...]:
        """Return the channel keys currently rendered as quick-access chips in the recent strip."""
        return tuple(
            str(btn.property("recentChannelKey") or "")
            for btn in self._recent_strip_buttons
            if _qt_valid(btn)
        )

    def pinned_favorite_keys(self) -> tuple[str, ...]:
        """Return sorted pinned favorite channel keys from the atomic health store."""
        return tuple(sorted(self.health_store.favorites()))

    def is_favorite_channel(self, channel_key: str) -> bool:
        return bool(channel_key and self.health_store.is_favorite(channel_key))

    def is_recent_filter_active(self) -> bool:
        return bool(hasattr(self, "recent_filter_pill") and self.recent_filter_pill.isChecked())

    def set_recent_filter_active(self, active: bool) -> None:
        if hasattr(self, "recent_filter_pill"):
            self.recent_filter_pill.setChecked(bool(active))

    def _on_recent_filter_toggled(self, checked: bool) -> None:
        if checked and hasattr(self, "availability_combo") and (self.availability_combo.currentData() or "all") != "all":
            idx = self.availability_combo.findData("all")
            if idx >= 0:
                self.availability_combo.blockSignals(True)
                self.availability_combo.setCurrentIndex(idx)
                self.availability_combo.blockSignals(False)
                self._sync_favorite_pill_ui()
        self._sync_recent_pill_ui()
        self.channel_list.reset_browsing_anchor()
        self._apply_filters(preserve_scroll=False)
        self._emit_live_nav_mode()

    def _record_recent_channel(self, channel: LiveChannel | None) -> None:
        if channel is None:
            return
        persist_ch = self._resolved_source_originals.get(channel.key, channel)
        anchor = self._failover_anchor_channel
        rec_ch = (
            anchor
            if (anchor is not None and anchor in self._channels and persist_ch not in self._channels)
            else persist_ch
        )
        rec_key = str(getattr(rec_ch, "key", "") or "").strip()
        if not rec_key or len(rec_key) > 256 or "://" in rec_key:
            return
        updated = [rec_key] + [k for k in self._recent_channel_ids if k != rec_key]
        self._recent_channel_ids = updated[:MAX_RECENT_CHANNELS]
        safe_url = ""
        try:
            safe_url = _live_catalog_mod.validate_public_http_url(rec_ch.url, resolve_dns=False)
        except (ValueError, TypeError, _live_catalog_mod.PublicHTTPURLError) as exc:
            _LOG.debug("validate recent channel url failed for %s: %s", rec_key, exc)
            safe_url = ""
        self._recent_channel_snapshots[rec_key] = {
            "key": rec_key,
            "name": str(rec_ch.name)[:120],
            "provider": str(rec_ch.provider)[:80],
            "country": str(rec_ch.country)[:48],
            "language": str(rec_ch.language)[:48],
            "category": str(rec_ch.category)[:48],
            "url": safe_url,
            "source_type": str(rec_ch.source_type),
            "logo": str(rec_ch.logo or "")[:256],
            "group": str(rec_ch.group or "")[:120],
            "tvg_id": str(rec_ch.tvg_id or "")[:120],
        }
        keep_set = set(self._recent_channel_ids)
        self._recent_channel_snapshots = {
            k: v for k, v in self._recent_channel_snapshots.items() if k in keep_set
        }
        self._sync_recent_pill_ui()
        self._rebuild_recent_strip()
        if self._prefs_path is not None or self._auto_probe:
            ordered_snaps = [
                self._recent_channel_snapshots[k]
                for k in self._recent_channel_ids
                if k in self._recent_channel_snapshots
            ]
            try:
                self._save_prefs({
                    "recent_channel_ids": list(self._recent_channel_ids),
                    "recent_channels": ordered_snaps,
                })
            except (OSError, ValueError, TypeError) as exc:
                _LOG.debug("save recent_channel_ids pref failed: %s", exc)

    def _switch_side_tab(self, index: int) -> None:
        idx = 1 if index else 0
        if idx == 1:
            self._ensure_dir_tab()
            self._ensure_directory_cards_built()
        want_epg_tier = "primary" if idx == 0 else "ghost"
        want_dir_tier = "primary" if idx == 1 else "ghost"
        if (
            self._side_stack.currentIndex() == idx
            and self._epg_tab_btn.property("tier") == want_epg_tier
            and self._dir_tab_btn.property("tier") == want_dir_tier
        ):
            self._emit_live_nav_mode()
            return
        self._side_stack.setCurrentIndex(idx)
        self._epg_tab_btn.setProperty("tier", want_epg_tier)
        self._dir_tab_btn.setProperty("tier", want_dir_tier)
        if getattr(self, "_sources_tab_chip", None) is not None:
            self._sources_tab_chip.setChecked(idx == 1)
        for btn in (self._epg_tab_btn, self._dir_tab_btn):
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        if hasattr(self, "_epg_tab_btn"):
            self._epg_tab_btn.setIcon(_theme_icon("tv", "accent_fg" if idx == 0 else "text", 14, fallback="list"))
        if hasattr(self, "_dir_tab_btn"):
            self._dir_tab_btn.setIcon(_theme_icon("layers", "accent_fg" if idx == 1 else "text", 14, fallback="globe"))
        self._emit_live_nav_mode()

    def _populate_source_region_combo(self) -> None:
        by_key = {src.key: src for src in GLOBAL_PUBLIC_SOURCES}
        ordered_keys: list[str] = [k for k in _SOURCE_REGION_ORDER if k in by_key]
        for src in GLOBAL_PUBLIC_SOURCES:
            if src.key not in ordered_keys:
                ordered_keys.append(src.key)
        self.source_region_combo.blockSignals(True)
        self.source_region_combo.clear()
        for key in ordered_keys:
            src = by_key[key]
            label = _SOURCE_REGION_LABELS.get(key, src.name)
            self.source_region_combo.addItem(label, key)
        idx = self.source_region_combo.findData(DEFAULT_LIVE_SOURCE_KEY)
        self.source_region_combo.setCurrentIndex(max(0, idx))
        self.source_region_combo.blockSignals(False)

    @staticmethod
    def _source_by_key(key: str) -> LiveSource | None:
        return next((src for src in GLOBAL_PUBLIC_SOURCES if src.key == key), None)

    def _on_source_region_changed(self, _index: int) -> None:
        key = str(self.source_region_combo.currentData() or "").strip()
        if not key:
            return
        src = self._source_by_key(key)
        if src is not None:
            self.load_source(src)

    def _builtin_channels_for_source(self, source_key: str) -> tuple[LiveChannel, ...]:
        if source_key == "featured":
            return FEATURED_LIVE_CHANNELS
        if source_key == "radio":
            return RADIO_COMPANION_CHANNELS
        parsed_fl = _parse_famelack_key(source_key)
        if parsed_fl is not None:
            mode, slug = parsed_fl
            return _lazy_attr("get_famelack_channels")(mode, slug)
        regional_map = getattr(_live_catalog_mod, "REGIONAL_VERIFIED_CHANNELS", REGIONAL_VERIFIED_CHANNELS)
        mainland = getattr(_live_catalog_mod, "MAINLAND_VERIFIED_CHANNELS", MAINLAND_VERIFIED_CHANNELS)
        merged: list[LiveChannel] = []
        seen_urls: set[str] = set()

        def _add_many(items) -> None:
            for ch in items:
                if ch.url and ch.url not in seen_urls:
                    seen_urls.add(ch.url)
                    merged.append(ch)

        if source_key == "cn":
            _add_many(mainland)
        _add_many(regional_map.get(source_key, ()))
        if source_key == "sg":
            _add_many(regional_map.get("my", ()))
        src = self._source_by_key(source_key)
        country_map = {
            "tw": ("台湾",),
            "hk": ("香港",),
            "mo": ("澳门",),
            "cn": ("中国大陆",),
            "sg": ("新加坡",),
            "jp": ("日本",),
            "kr": ("韩国",),
            "us": ("美国",),
            "gb": ("英国",),
            "news": ("国际",),
        }
        wanted = country_map.get(source_key) or ((src.default_country,) if src and src.default_country else ())
        if wanted:
            _add_many(ch for ch in FEATURED_LIVE_CHANNELS if ch.country in wanted)
        return tuple(merged)

    def _sync_region_chips(self, active_key: str) -> None:
        self._active_source_key = active_key
        for key, chip in self._region_chips.items():
            chip.setChecked(key == active_key)
        if hasattr(self, "source_region_combo") and active_key:
            idx = self.source_region_combo.findData(active_key)
            if idx >= 0 and self.source_region_combo.currentIndex() != idx:
                self.source_region_combo.blockSignals(True)
                self.source_region_combo.setCurrentIndex(idx)
                self.source_region_combo.blockSignals(False)

    def _bind_window_state_filter(self) -> None:
        if self._closed or not _qt_valid(self):
            return
        try:
            win = self.window()
        except RuntimeError:
            win = None
        target = win if (_qt_valid(win) and win is not self) else None
        prev = self._watched_window
        if prev is target:
            return
        if _qt_valid(prev):
            try:
                prev.removeEventFilter(self)
            except RuntimeError as exc:
                _LOG.debug("remove window event filter failed: %s", exc)
        self._watched_window = target
        if target is not None:
            try:
                target.installEventFilter(self)
            except RuntimeError as exc:
                _LOG.debug("install window event filter failed: %s", exc)

    def _is_window_minimized(self) -> bool:
        if not _qt_valid(self):
            return True
        if self.isMinimized() or bool(self.windowState() & Qt.WindowMinimized):
            return True
        try:
            win = self.window()
        except RuntimeError:
            return False
        if _qt_valid(win) and win is not self:
            try:
                if win.isMinimized() or bool(win.windowState() & Qt.WindowMinimized):
                    return True
            except RuntimeError:
                return False
        return False

    def _sync_epg_tick_timer_visibility(self) -> None:
        minimized = self._is_window_minimized()
        if minimized:
            if _qt_valid(self._bg_health_timer) and self._bg_health_timer.isActive():
                self._bg_health_paused_for_minimize = True
                self._bg_health_timer.stop()
            for ov_attr in ("_fs_epg_bar", "_fs_drawer", "_keypad_osd", "_stage_osd"):
                ov = self.__dict__.get(ov_attr)
                if _qt_valid(ov):
                    ov.hide()
        if self._closed or self._page_hidden or not self.isVisible() or minimized:
            if _qt_valid(self._epg_tick_timer):
                self._epg_tick_timer.stop()
            fs_epg_bar = self.__dict__.get("_fs_epg_bar")
            if _qt_valid(fs_epg_bar):
                fs_epg_bar.hide()
            return
        if (self._auto_probe or self._bg_health_paused_for_minimize) and _qt_valid(self._bg_health_timer):
            self._bg_health_paused_for_minimize = False
            if not self._bg_health_timer.isActive():
                self._bg_health_timer.start()
        if _qt_valid(self._epg_tick_timer) and not self._epg_tick_timer.isActive():
            self._epg_tick_timer.start()
        self._on_epg_tick()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._closed:
            return
        self._page_hidden = False
        if self._dpi_sync_pending:
            self._sync_dpi_control_heights()
        self._bind_window_state_filter()
        if self._health_store is None and not self._health_store_preload_scheduled:
            self._health_store_preload_scheduled = True
            QTimer.singleShot(0, self, self._start_health_store_preload)
        self._resume_epg_reminders_on_show()
        if self._has_active_recorders():
            if not self._rec_monitor_timer.isActive():
                self._rec_monitor_timer.start()
            self._poll_active_recorders()
        if self._resume_watchdog_on_show:
            self._resume_watchdog_on_show = False
            if (
                self._is_current_playback()
                and not self._is_paused
                and not self._station_all_failed
            ):
                now_mono = monotonic()
                self._attempt_started_at = now_mono
                self._watchdog_last_progress_at = now_mono
                self._failover_watchdog.setInterval(self._compute_watchdog_interval_ms())
                if not self._failover_watchdog.isActive():
                    self._failover_watchdog.start()
        if self._epg_refresh_pending_on_show and self._channels:
            self._epg_refresh_pending_on_show = False
            self._epg_refresh_timer.start()
        if not self._is_window_minimized():
            if not self._epg_tick_timer.isActive():
                self._epg_tick_timer.start()
            self._on_epg_tick()
        else:
            self._epg_tick_timer.stop()
        if self._auto_probe:
            if not self._is_window_minimized() and not self._bg_health_timer.isActive():
                self._bg_health_timer.start()
            elif self._is_window_minimized():
                self._bg_health_paused_for_minimize = True
            if not self._seed_loaded and not self._channels:
                self._seed_loaded = True
                self._set_catalog_loading(True, "正在加载直播频道目录…")
                self._update_stage_panel()
                self._seed_load_timer.start()
                return
        if self._current_channel is None and self._last_watched_channel is not None and self._visible_channels:
            self.restore_last_watched_channel(auto_play=False)

    def _run_deferred_seed_load(self) -> None:
        if self._closed or self._page_hidden or self._channels:
            self._set_catalog_loading(False)
            return
        prefs = self._cached_init_prefs
        self._cached_init_prefs = None
        if prefs is None:
            prefs = self._load_prefs()
            self._hydrate_last_watched_from_prefs(prefs)
        saved_key = str(prefs.get("last_source_key") or "").strip()
        valid_keys = {s.key for s in GLOBAL_PUBLIC_SOURCES}
        parsed_saved_fl = _parse_famelack_key(saved_key)
        if parsed_saved_fl is not None:
            self._set_catalog_loading(False)
            self.show_famelack_mode(parsed_saved_fl[0], parsed_saved_fl[1])
            if self._current_channel is None and self._last_watched_channel is not None:
                self.restore_last_watched_channel(auto_play=False)
            return
        target_key = saved_key if saved_key in valid_keys else DEFAULT_LIVE_SOURCE_KEY
        target_source = self._source_by_key(target_key)
        self._sync_region_chips(target_key)
        seed_channels = self._builtin_channels_for_source(target_key) or FEATURED_LIVE_CHANNELS
        label = _SOURCE_REGION_LABELS.get(target_key, target_source.name if target_source else target_key)
        self._set_catalog_loading(False)
        self.set_channels(
            seed_channels,
            f"已载入「{label}」{len(seed_channels)} 个频道",
        )
        if self._current_channel is None and self._last_watched_channel is not None:
            self.restore_last_watched_channel(auto_play=False)
        if (
            target_source is not None
            and target_key not in {"featured", "radio"}
            and not (os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("OG_LIVE_REMOTE_AUTO") != "1")
        ):
            self._start_source_merge(target_source)

    @staticmethod
    def _button(text: str, *, primary: bool = False, parent=None) -> QPushButton:
        button = QPushButton(text, parent)
        button.setProperty("tier", "primary" if primary else "ghost")
        button.setCursor(Qt.PointingHandCursor)
        return button

    def _section_title(self, text: str, parent) -> QLabel:
        label = QLabel(text, parent)
        label.setProperty("role", "eyebrow")
        return label

    def _card(self, parent) -> QFrame:
        card = QFrame(parent)
        card.setObjectName("studioSurfaceCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(4)
        return card

    def _source_card(self, source: LiveSource, parent) -> QFrame:
        card = self._card(parent)
        layout = card.layout()
        title = QLabel(f"{source.name} · {source.region}", card)
        title.setProperty("role", "strong")
        layout.addWidget(title)
        description = QLabel(source.description, card)
        description.setWordWrap(True)
        description.setProperty("role", "muted")
        layout.addWidget(description)
        load_btn = self._button("加载频道", primary=True, parent=card)
        load_btn.clicked.connect(lambda _checked=False, item=source: self.load_source(item))
        layout.addWidget(load_btn)
        return card

    def _set_status(self, text: str) -> None:
        text = self._safe_text(text)
        self.status_lbl.setText(text)
        self.status_lbl.setToolTip(text)
        self.status_changed.emit(text)

    @staticmethod
    def _safe_text(value, limit=300) -> str:
        text = " ".join(str(value or "").split())
        text = re.sub(r"https?://\S+", "[链接已隐藏]", text, flags=re.IGNORECASE)
        text = re.sub(r"(?i)\b(cookie|set-cookie|authorization)\s*[:=]\s*\S+", r"\1=[已隐藏]", text)
        return text[:limit]

    @staticmethod
    def _format_time(value) -> str:
        try:
            return datetime.fromtimestamp(float(value)).astimezone().strftime("%Y-%m-%d %H:%M:%S") if value else "未检测"
        except (TypeError, ValueError, OverflowError, OSError):
            return "未检测"

    @staticmethod
    def _now() -> float:
        return time()

    @property
    def _workers(self) -> list[FnWorker]:
        return [*self._load_workers, *self._probe_workers]

    def _health(self, channel: LiveChannel):
        return self.health_store.get(channel.key)

    def _active_health(self, channel: LiveChannel | None):
        if channel is None:
            return None
        record = self._health(channel)
        if record is None or record.checked_at <= 0 or record.is_expired():
            return None
        return record

    def _is_available(self, channel: LiveChannel) -> bool:
        if channel.source_type == "youtube_live":
            record = self._active_health(channel)
            return record is None or record.is_candidate()
        record = self._health(channel)
        return bool(record and record.is_candidate())

    def _channel_status(self, channel: LiveChannel):
        record = self._active_health(channel)
        if record is None:
            return LiveHealthStatus.UNKNOWN
        return record.status

    @staticmethod
    def _status_label(status) -> str:
        value = getattr(status, "value", status)
        return {
            "unknown": "未检测", "checking": "未检测", "reachable": "可尝试",
            "verified": "可用", "unstable": "不稳定", "failed": "不可用",
            "restricted": "受限", "auth_required": "需登录",
        }.get(str(value), "未检测")

    def _channel_tooltip(self, channel: LiveChannel) -> str:
        record = self._active_health(channel)
        if record is None:
            if channel.source_type == "youtube_live":
                return "\n".join(filter(None, (channel.name, f"来源：{channel.provider}", "播放方式：原生直连", channel.notes)))
            return "\n".join(filter(None, (channel.name, f"来源：{channel.provider}", "状态：未检测", channel.notes)))
        lines = [channel.name, f"来源：{channel.provider}", f"状态：{self._status_label(record.status)}"]
        lines.append(f"最近检测：{self._format_time(record.checked_at)}")
        if record.latency_ms and record.latency_ms > 0:
            lines.append(f"延迟：{record.latency_ms} ms")
        if record.resolution or record.codec:
            lines.append(f"画面：{record.resolution or '未知'} {record.codec or ''}".strip())
        if record.last_error:
            lines.append(f"错误：{self._safe_text(record.last_error)}")
        if record.bitrate:
            lines.append(f"码率：{record.bitrate}")
        if record.verified_at:
            lines.append(f"最近验证：{self._format_time(record.verified_at)}")
        return "\n".join(lines)

    def load_source(self, source: LiveSource) -> None:
        self._seed_loaded = True
        parsed_fl = _parse_famelack_key(source.key)
        if parsed_fl is not None:
            mode, slug = parsed_fl
            self.show_famelack_mode(mode, slug)
            return
        self._set_catalog_mode_ui("curated")
        self._sync_region_chips(source.key)
        self._switch_side_tab(0)
        if self._auto_probe and source.key:
            try:
                self._save_prefs({"last_source_key": str(source.key)})
            except (OSError, ValueError, TypeError) as exc:
                _LOG.debug("save last_source_key pref failed: %s", exc)
        if source.key == "featured" and load_m3u is _DEFAULT_LOAD_M3U:
            self._cancel_load()
            self._cancel_probe()
            self.set_channels(
                FEATURED_LIVE_CHANNELS,
                f"「{source.name}」已载入 {len(FEATURED_LIVE_CHANNELS)} 个直连频道",
            )
            return
        if source.key == "radio" and load_m3u is _DEFAULT_LOAD_M3U:
            self._cancel_load()
            self._cancel_probe()
            self.set_channels(
                RADIO_COMPANION_CHANNELS,
                f"「{source.name}」已载入 {len(RADIO_COMPANION_CHANNELS)} 个电台频道",
            )
            return
        self._start_source_load(source)

    def _refresh_custom_sources_ui(self) -> None:
        if "_custom_sources_lay" not in self.__dict__:
            if self._ensure_dir_tab() is None:
                return
        if "_custom_sources_lay" not in self.__dict__:
            return
        while self._custom_sources_lay.count():
            it = self._custom_sources_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        items = self.custom_source_store.list_sources()
        self._custom_sources_header.setVisible(bool(items))
        self._custom_sources_wrap.setVisible(bool(items))
        for item in items:
            card = self._card(self._custom_sources_wrap)
            cl = card.layout()
            row = QHBoxLayout()
            row.setSpacing(6)
            lbl = QLabel(item.name, card)
            lbl.setProperty("role", "strong")
            row.addWidget(lbl, 1)
            load_b = self._button("加载", primary=True, parent=card)
            load_b.setMinimumHeight(26)
            load_b.clicked.connect(lambda _c=False, src=item.to_live_source(): self.load_source(src))
            row.addWidget(load_b)
            del_b = self._button("删除", parent=card)
            del_b.setMinimumHeight(26)
            del_b.clicked.connect(lambda _c=False, k=item.key: self._remove_custom_source(k))
            row.addWidget(del_b)
            cl.addLayout(row)
            self._custom_sources_lay.addWidget(card)

    def _remove_custom_source(self, key: str) -> None:
        if self.custom_source_store.remove_source(key):
            self._refresh_custom_sources_ui()
            self._set_status("已删除订阅源")

    def _set_catalog_mode_ui(self, mode: str) -> None:
        norm_mode = mode if mode in {"curated", "tv", "radio", "webcams"} else "curated"
        self._catalog_mode = norm_mode
        for mk, btn in getattr(self, "_famelack_mode_btns", {}).items():
            btn.blockSignals(True)
            btn.setChecked(mk == norm_mode)
            btn.blockSignals(False)
        is_fl = _is_famelack_mode(norm_mode)
        if hasattr(self, "_region_row_wrap"):
            self._region_row_wrap.setVisible(not is_fl)
        if hasattr(self, "_famelack_cat_wrap"):
            self._famelack_cat_wrap.setVisible(is_fl)

    def _populate_famelack_category_combo(self, mode: str, selected_slug: str = "all") -> None:
        combo = getattr(self, "famelack_category_combo", None)
        mode_spec = _lazy_attr("FAMELACK_MODE_MAP").get(mode)
        if combo is None or mode_spec is None:
            return
        counts = _lazy_attr("get_famelack_category_counts")(mode)
        specs = _lazy_attr("FAMELACK_CATEGORIES").get(mode, ())
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(f"{mode_spec.all_label} ({counts.get('all', 0):,})", "all")
        for spec in specs:
            c_cnt = counts.get(spec.slug, 0)
            combo.addItem(f"{spec.label} ({c_cnt:,})", spec.slug)
        idx = combo.findData(selected_slug)
        combo.setCurrentIndex(max(0, idx))
        combo.blockSignals(False)
        self._famelack_category_slug = str(combo.currentData() or "all")

    def _on_catalog_mode_clicked(self, mode: str) -> None:
        if _is_famelack_mode(mode):
            self.show_famelack_mode(mode, "all")
            return
        self.show_home_view()

    def _on_famelack_category_changed(self, _index: int) -> None:
        if not _is_famelack_mode(self._catalog_mode):
            return
        slug = str(self.famelack_category_combo.currentData() or "all").strip() or "all"
        self.show_famelack_mode(self._catalog_mode, slug)

    def show_famelack_mode(self, mode: str, category_slug: str = "all") -> None:
        norm_mode = str(mode or "").strip().lower()
        mode_spec = _lazy_attr("FAMELACK_MODE_MAP").get(norm_mode)
        if mode_spec is None:
            self.show_home_view()
            return
        norm_slug = str(category_slug or "all").strip().lower() or "all"
        if (
            self._catalog_mode == norm_mode
            and self._famelack_category_slug == norm_slug
            and bool(self._channels)
            and self.availability_combo.currentData() != "favorite"
            and not (hasattr(self, "recent_filter_pill") and self.recent_filter_pill.isChecked())
        ):
            self._syncing_nav_mode = True
            try:
                self._switch_side_tab(0)
            finally:
                self._syncing_nav_mode = False
            self._emit_live_nav_mode()
            return
        self._seed_loaded = True
        self._seed_load_timer.stop()
        self._syncing_nav_mode = True
        try:
            self._switch_side_tab(0)
            self._set_catalog_mode_ui(norm_mode)
            self._populate_famelack_category_combo(norm_mode, norm_slug)
            if hasattr(self, "recent_filter_pill") and self.recent_filter_pill.isChecked():
                self.recent_filter_pill.blockSignals(True)
                self.recent_filter_pill.setChecked(False)
                self.recent_filter_pill.blockSignals(False)
                self._sync_recent_pill_ui()
            if self.availability_combo.currentData() == "favorite":
                self.availability_combo.blockSignals(True)
                self.availability_combo.setCurrentIndex(0)
                self.availability_combo.blockSignals(False)
                self._sync_favorite_pill_ui()
            self._active_source_key = (
                f"famelack-{norm_mode}" if self._famelack_category_slug == "all"
                else f"fl-{norm_mode}-{self._famelack_category_slug}"
            )
            self._cancel_load()
            self._cancel_probe()
            channels = _lazy_attr("get_famelack_channels")(norm_mode, self._famelack_category_slug)
            fl_cats = _lazy_attr("FAMELACK_CATEGORIES")
            cat_label = (
                mode_spec.all_label
                if self._famelack_category_slug == "all"
                else next(
                    (s.label for s in fl_cats[norm_mode] if s.slug == self._famelack_category_slug),
                    self._famelack_category_slug,
                )
            )
            self.country_combo.blockSignals(True)
            self.country_combo.setCurrentIndex(0)
            self.country_combo.blockSignals(False)
            self.category_combo.blockSignals(True)
            self.category_combo.setCurrentIndex(0)
            self.category_combo.blockSignals(False)
            self.set_channels(
                channels,
                f"「{mode_spec.label} · {cat_label}」已载入 {len(channels):,} 个全球频道",
            )
        finally:
            self._syncing_nav_mode = False
        self._emit_live_nav_mode()

    def sync_current_famelack_category(self) -> None:
        """Asynchronously refresh the active Famelack mode/category from data.famelack.com."""
        mode = self._catalog_mode
        mode_spec = _lazy_attr("FAMELACK_MODE_MAP").get(mode)
        if mode_spec is None or self._closed:
            return
        slug = self._famelack_category_slug or "all"
        fl_cats = _lazy_attr("FAMELACK_CATEGORIES")
        cat_label = (
            mode_spec.all_label
            if slug == "all"
            else next((s.label for s in fl_cats[mode] if s.slug == slug), slug)
        )
        self._cancel_load()
        self._cancel_probe()
        generation = self._load_generation
        self._set_catalog_loading(True, f"正在在线同步「{mode_spec.label} · {cat_label}」…")
        worker = FnWorker(
            lambda stop: _lazy_attr("fetch_famelack_category_online")(mode, slug, cancel=stop, timeout=12.0),
            abandon=True,
        )
        self._load_workers.append(worker)

        def done(channels, error, current=worker):
            if current in self._load_workers:
                self._load_workers.remove(current)
            release(current)
            if generation != self._load_generation or self._closed:
                return
            self._set_catalog_loading(False)
            if error or not channels:
                fallback = _lazy_attr("get_famelack_channels")(mode, slug)
                if fallback:
                    self._in_source_load_callback = True
                    try:
                        self.set_channels(
                            fallback,
                            f"在线同步失败，已保留本地内置「{mode_spec.label} · {cat_label}」{len(fallback):,} 个频道",
                        )
                    finally:
                        self._in_source_load_callback = False
                else:
                    self._set_status(f"在线同步失败：{self._safe_text(error or '未获取频道')}")
                return
            self._in_source_load_callback = True
            try:
                self.set_channels(
                    channels,
                    f"已同步最新「{mode_spec.label} · {cat_label}」共 {len(channels):,} 个频道",
                )
            finally:
                self._in_source_load_callback = False

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, done, Qt.QueuedConnection)
        worker.start()

    def show_home_view(self) -> None:
        was_famelack = _is_famelack_mode(self._catalog_mode)
        self._syncing_nav_mode = True
        try:
            self._switch_side_tab(0)
            self._set_catalog_mode_ui("curated")
            if hasattr(self, "recent_filter_pill") and self.recent_filter_pill.isChecked():
                self.recent_filter_pill.setChecked(False)
            if self.availability_combo.currentData() == "favorite":
                self.availability_combo.setCurrentIndex(0)
            if was_famelack:
                cur_key = str(self.source_region_combo.currentData() or DEFAULT_LIVE_SOURCE_KEY).strip()
                if _parse_famelack_key(cur_key) is not None:
                    cur_key = DEFAULT_LIVE_SOURCE_KEY
                self._sync_region_chips(cur_key)
                seed_channels = self._builtin_channels_for_source(cur_key) or FEATURED_LIVE_CHANNELS
                label = _SOURCE_REGION_LABELS.get(cur_key, cur_key)
                self.set_channels(seed_channels, f"已切回「{label}」{len(seed_channels)} 个频道")
        finally:
            self._syncing_nav_mode = False
        self._emit_live_nav_mode()

    def show_favorites_view(self) -> None:
        self._syncing_nav_mode = True
        try:
            self._switch_side_tab(0)
            if hasattr(self, "recent_filter_pill") and self.recent_filter_pill.isChecked():
                self.recent_filter_pill.blockSignals(True)
                self.recent_filter_pill.setChecked(False)
                self.recent_filter_pill.blockSignals(False)
                self._sync_recent_pill_ui()
            idx = self.availability_combo.findData("favorite")
            if idx >= 0:
                self.availability_combo.setCurrentIndex(idx)
        finally:
            self._syncing_nav_mode = False
        self._emit_live_nav_mode()

    def show_sources_view(self) -> None:
        self._syncing_nav_mode = True
        try:
            self._switch_side_tab(1)
        finally:
            self._syncing_nav_mode = False
        self._emit_live_nav_mode()

    def _select_live_search_history(self, query: str) -> None:
        self.search_edit.setText(query)
        self._apply_filters()

    def _remove_live_search_history(self, query: str) -> None:
        try:
            shared_search_history_store().remove("live", query)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            _LOG.debug("remove live search history failed: %s", exc)
        self.refresh_search_history()

    def _clear_live_search_history(self) -> None:
        try:
            shared_search_history_store().clear("live")
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            _LOG.debug("clear live search history failed: %s", exc)
        self.refresh_search_history()

    def _commit_live_search_history(self) -> None:
        kw = self.search_edit.text().strip()
        if len(kw) >= 2 and should_record_query(kw):
            try:
                shared_search_history_store().record("live", kw)
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                _LOG.debug("record live search history failed: %s", exc)
            self.refresh_search_history()

    def refresh_search_history(self) -> None:
        if hasattr(self, "search_history_bar"):
            self.search_history_bar.refresh()

    def _sync_fs_search_text(self, text: str) -> None:
        fs_edit = self.__dict__.get("_fs_search_edit")
        if _qt_valid(fs_edit) and fs_edit.text() != text:
            fs_edit.setText(text)

    def search_all_catalogs(self) -> None:
        if _qt_valid(getattr(self, "_search_debounce_timer", None)):
            self._search_debounce_timer.stop()
        raw_kw = self.search_edit.text().strip()
        kw = raw_kw.casefold()
        if not kw:
            return
        if should_record_query(raw_kw):
            try:
                shared_search_history_store().record("live", raw_kw)
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                _LOG.debug("record global live search history failed: %s", exc)
            self.refresh_search_history()
        pool: list[LiveChannel] = []
        seen: set[str] = set()

        def _append_channels(items) -> None:
            for ch in items:
                if isinstance(ch, LiveChannel) and ch.url and ch.url not in seen:
                    seen.add(ch.url)
                    pool.append(ch)

        _append_channels(self._channels)
        _append_channels(FEATURED_LIVE_CHANNELS)
        _append_channels(getattr(_live_catalog_mod, "MAINLAND_VERIFIED_CHANNELS", MAINLAND_VERIFIED_CHANNELS))
        regional_map = getattr(_live_catalog_mod, "REGIONAL_VERIFIED_CHANNELS", REGIONAL_VERIFIED_CHANNELS)
        for region_channels in regional_map.values():
            _append_channels(region_channels)
        _append_channels(RADIO_COMPANION_CHANNELS)

        custom_loader = getattr(self.custom_source_store, "load", None)
        if callable(custom_loader):
            try:
                loaded_custom = custom_loader()
                if isinstance(loaded_custom, (list, tuple)):
                    _append_channels(loaded_custom)
            except (OSError, ValueError, TypeError, LiveCatalogError) as exc:
                _LOG.debug("load custom live sources failed: %s", exc)
        elif hasattr(self.custom_source_store, "list_sources"):
            try:
                _append_channels(self.custom_source_store.list_sources())
            except (OSError, ValueError, TypeError, LiveCatalogError) as exc:
                _LOG.debug("list custom live sources failed: %s", exc)

        # Pre-indexed <16ms search when warm; otherwise warm asynchronously + instant progressive fallback.
        try:
            with _SEARCH_INDEX_LOCK:
                ready_global = _GLOBAL_FAMELACK_INDEX
            if ready_global is not None:
                _append_channels(ready_global.search(raw_kw, limit=600))
            else:
                warm_global_famelack_search_index_async()
                _append_channels(_lazy_attr("search_famelack_channels")(raw_kw, limit=600))
        except (OSError, ValueError, TypeError, LiveCatalogError) as exc:
            _LOG.debug("global famelack indexed search failed, falling back: %s", exc)
            try:
                _append_channels(_lazy_attr("search_famelack_channels")(raw_kw, limit=600))
            except (OSError, ValueError, TypeError, LiveCatalogError) as fallback_exc:
                _LOG.debug("fallback famelack search failed: %s", fallback_exc)

        matched = [ch for ch in pool if _channel_matches_keyword(ch, kw)]
        if matched:
            self._channels = pool
            self._start_search_index_build(pool)
            self._repopulate_filter_combos(pool, reset_selection=True)
            self._apply_filters()
            self._set_status(f"全库搜索「{kw}」命中 {len(self._visible_channels)} 个频道")
        else:
            self._set_status(f"未在全库频道中找到「{kw}」，可切换地区源或导入自定义 M3U。")

    def import_playlist(self) -> None:
        self._seed_loaded = True
        self._sync_region_chips("")
        self._switch_side_tab(0)
        url = self.import_edit.text().strip()
        name_edit = self.__dict__.get("import_name_edit")
        name = name_edit.text().strip() if _qt_valid(name_edit) else ""
        self._start_load(url, name or "自定义 M3U", save_custom=True)

    def choose_local_playlist(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "导入本地直播源 (.m3u / .m3u8 / .txt)",
            "",
            "直播源文件 (*.m3u *.m3u8 *.txt);;所有文件 (*.*)",
        )
        if file_path:
            self.import_local_file_async(file_path)

    def import_local_file(self, file_path: str | Path) -> int:
        path = Path(file_path)
        self._seed_loaded = True
        self._seed_load_timer.stop()
        self._sync_region_chips("")
        self._switch_side_tab(0)
        name_edit = self.__dict__.get("import_name_edit")
        name = name_edit.text().strip() if _qt_valid(name_edit) else ""
        provider = name or path.stem or "本地直播源"
        self._set_catalog_loading(True, f"正在解析本地源「{path.name}」…")
        try:
            channels = load_local_playlist(path, provider=provider)
        except (LiveCatalogError, OSError) as exc:
            self._set_catalog_loading(False)
            self._set_status(f"本地源导入失败：{exc}")
            self._update_stage_panel()
            return 0
        self._cancel_load()
        self._cancel_probe()
        self.set_channels(channels, f"已从本地文件「{path.name}」导入 {len(channels)} 个公开频道")
        return len(channels)

    def import_local_file_async(self, file_path: str | Path) -> None:
        """Asynchronously parse and load a large local M3U/TXT playlist while displaying ShimmerSkeleton."""
        path = Path(file_path)
        self._seed_loaded = True
        self._seed_load_timer.stop()
        self._sync_region_chips("")
        self._switch_side_tab(0)
        name_edit = self.__dict__.get("import_name_edit")
        name = name_edit.text().strip() if _qt_valid(name_edit) else ""
        provider = name or path.stem or "本地直播源"
        self._cancel_load()
        generation = self._load_generation
        self._cancel_probe()
        self._set_catalog_loading(True, f"正在加载本地源「{path.name}」…")
        self.play_btn.setEnabled(False)
        self._update_stage_panel()
        worker = FnWorker(
            lambda _stop, p=path, prov=provider: load_local_playlist(p, provider=prov),
            abandon=True,
        )
        self._load_workers.append(worker)

        def done(channels, error, current=worker):
            if current in self._load_workers:
                self._load_workers.remove(current)
            release(current)
            if generation != self._load_generation or self._closed:
                return
            self._set_catalog_loading(False)
            self.play_btn.setEnabled(True)
            if error or channels is None:
                self._set_status(f"本地源导入失败：{error or '未知错误'}")
                self._update_stage_panel()
                return
            self._in_source_load_callback = True
            try:
                self.set_channels(channels, f"已从本地文件「{path.name}」导入 {len(channels)} 个公开频道")
            finally:
                self._in_source_load_callback = False

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, done, Qt.QueuedConnection)
        worker.start()

    @staticmethod
    def _extract_local_playlist_path(mime_data) -> str:
        if mime_data is None or not mime_data.hasUrls():
            return ""
        for url in mime_data.urls():
            if not url.isLocalFile():
                continue
            local = url.toLocalFile()
            if local and os.path.splitext(local)[1].lower() in {".m3u", ".m3u8", ".txt"}:
                return local
        return ""

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._extract_local_playlist_path(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        local = self._extract_local_playlist_path(event.mimeData())
        if local:
            event.acceptProposedAction()
            self.import_local_file_async(local)
            return
        super().dropEvent(event)

    def _cancel_load(self) -> None:
        self._seed_load_timer.stop()
        self._load_generation += 1
        for worker in list(self._load_workers):
            disconnect_all(worker.done)
            worker.cancel()
            release(worker)
        self._load_workers.clear()
        self._set_catalog_loading(False)
        self.play_btn.setEnabled(True)

    def _cancel_probe(self) -> None:
        self._probe_generation += 1
        self._probe_total = 0
        self._probe_progress = [0]
        with self._probe_pending_lock:
            self._probe_pending.clear()
        self._probe_flushed_keys.clear()
        self._probe_timer.stop()
        for worker in list(self._probe_workers):
            disconnect_all(worker.done)
            worker.cancel()
            release(worker)
        self._probe_workers.clear()

    def _start_source_load(self, source: LiveSource) -> None:
        self._cancel_load()
        generation = self._load_generation
        self._cancel_probe()
        self._set_catalog_loading(True, f"正在加载「{source.name}」频道目录…")
        self.play_btn.setEnabled(False)
        self._update_stage_panel()
        if load_m3u is not _DEFAULT_LOAD_M3U:
            def fn(stop):
                return load_m3u(
                    source.playlist_url, provider=source.name, default_country=source.default_country, cancel=stop
                )
        else:
            def fn(stop):
                return load_source_channels(source, cancel=stop)
        worker = FnWorker(fn, abandon=True)
        self._load_workers.append(worker)

        def done(channels, error, current=worker):
            if current in self._load_workers:
                self._load_workers.remove(current)
            release(current)
            if generation != self._load_generation or self._closed:
                return
            self._set_catalog_loading(False)
            self.play_btn.setEnabled(True)
            if error or channels is None:
                self._set_status(f"目录加载失败：{error or '未知错误'}")
                self._update_stage_panel()
                return
            self._in_source_load_callback = True
            try:
                self.set_channels(channels, f"「{source.name}」已加载 {len(channels)} 个频道")
            finally:
                self._in_source_load_callback = False

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, done, Qt.QueuedConnection)
        worker.start()

    def _start_source_merge(self, source: LiveSource) -> None:
        """Asynchronously merge the full remote catalog into already-rendered built-in channels."""
        self._cancel_load()
        generation = self._load_generation
        if load_m3u is not _DEFAULT_LOAD_M3U:
            def fn(stop):
                return load_m3u(
                    source.playlist_url, provider=source.name, default_country=source.default_country, cancel=stop
                )
        else:
            def fn(stop):
                return load_source_channels(source, cancel=stop)
        worker = FnWorker(fn, abandon=True)
        self._load_workers.append(worker)

        def done(channels, error, current=worker):
            if current in self._load_workers:
                self._load_workers.remove(current)
            release(current)
            if generation != self._load_generation or self._closed or error or not channels:
                return
            merged = list(self._channels)
            seen = {ch.url for ch in merged}
            added = 0
            for ch in channels:
                if ch.url and ch.url not in seen:
                    seen.add(ch.url)
                    merged.append(ch)
                    added += 1
            if added <= 0:
                return
            label = _SOURCE_REGION_LABELS.get(source.key, source.name)
            self._in_source_load_callback = True
            self._in_source_merge_callback = True
            try:
                self.set_channels(merged, f"「{label}」已合并 {len(merged)} 个频道")
            finally:
                self._in_source_merge_callback = False
                self._in_source_load_callback = False

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, done, Qt.QueuedConnection)
        worker.start()

    def _start_load(self, url: str, name: str, default_country: str = "国际", *, save_custom: bool = False) -> None:
        self._cancel_load()
        generation = self._load_generation
        self._cancel_probe()
        self._set_catalog_loading(True, f"正在加载「{name}」公开目录…")
        self.play_btn.setEnabled(False)
        self._update_stage_panel()
        worker = FnWorker(
            lambda stop: load_m3u(url, provider=name, default_country=default_country, cancel=stop),
            abandon=True,
        )
        self._load_workers.append(worker)

        def done(channels, error, current=worker):
            if current in self._load_workers:
                self._load_workers.remove(current)
            release(current)
            if generation != self._load_generation or self._closed:
                return
            self._set_catalog_loading(False)
            self.play_btn.setEnabled(True)
            if error or channels is None:
                self._set_status(f"目录加载失败：{error or '未知错误'}")
                self._update_stage_panel()
                return
            if save_custom and url:
                try:
                    self.custom_source_store.add_source(name, url)
                    if self._directory_cards_built:
                        self._refresh_custom_sources_ui()
                except (OSError, ValueError, TypeError, LiveCatalogError) as exc:
                    _LOG.debug("save custom live source failed: %s", exc)
            self._in_source_load_callback = True
            try:
                self.set_channels(channels, f"「{name}」已加载 {len(channels)} 个频道")
            finally:
                self._in_source_load_callback = False

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, done, Qt.QueuedConnection)
        worker.start()

    def _channel_matches_category(self, item: LiveChannel, category: str) -> bool:
        if not category:
            return True
        is_fl = _is_famelack_mode(self._catalog_mode)
        if is_fl or item.key.startswith("fl-"):
            if item.category == category:
                return True
            if item.group and category in item.group.split(";"):
                return True
            if not is_fl:
                return _normalize_category(item.category, item.name) == category
            return False
        return _normalize_category(item.category, item.name) == category

    def _repopulate_filter_combos(self, values, *, reset_selection: bool = False) -> None:
        previous_country = "" if reset_selection else self.country_combo.currentData()
        previous_category = "" if reset_selection else self.category_combo.currentData()
        if _is_famelack_mode(self._catalog_mode):
            country_counts = Counter(item.country for item in values if item.country)
            priority_idx = {c: i for i, c in enumerate(_lazy_attr("PRIORITY_COUNTRY_ORDER"))}
            countries = sorted(
                country_counts,
                key=lambda c: (0 if c in priority_idx else 1, priority_idx.get(c, 999), -country_counts[c], c),
            )
            mode_cat_order = {
                spec.label: idx
                for idx, spec in enumerate(_lazy_attr("FAMELACK_CATEGORIES").get(self._catalog_mode, ()))
            }
            seen_cats: set[str] = set()
            for item in values:
                if item.group:
                    for part in item.group.split(";"):
                        p = part.strip()
                        if p:
                            seen_cats.add(p)
                elif item.category:
                    seen_cats.add(item.category)
            categories = sorted(seen_cats, key=lambda c: (mode_cat_order.get(c, 999), c))
        else:
            countries = sorted({item.country for item in values})
            std_order = {cat: idx for idx, cat in enumerate(_standard_live_categories())}
            raw_norm_cats = {_normalize_category(item.category, item.name) for item in values}
            categories = sorted(raw_norm_cats, key=lambda c: (std_order.get(c, 999), c))
        for combo, all_label, entries, previous in (
            (self.country_combo, "全部地区", countries, previous_country),
            (self.category_combo, "全部分类", categories, previous_category),
        ):
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(all_label, "")
            for entry in entries:
                combo.addItem(entry, entry)
            index = combo.findData(previous)
            combo.setCurrentIndex(max(0, index))
            combo.blockSignals(False)

    def _cancel_index_build(self) -> None:
        self._search_index_gen += 1
        self._search_index_warming = False
        for worker in list(self._index_workers):
            disconnect_all(worker.done)
            worker.cancel()
            release(worker)
        self._index_workers.clear()

    def _rebuild_search_index(self, values: Sequence[LiveChannel]) -> ChannelSearchIndex:
        is_fl_mode = _is_famelack_mode(self._catalog_mode)
        cached = _lookup_cached_search_index(values, is_fl_mode)
        if cached is not None:
            self._search_index = cached
            self._search_index_warming = False
            return cached
        idx = ChannelSearchIndex(
            values,
            normalize_category_fn=_normalize_category,
            is_famelack_mode=is_fl_mode,
            channel_group_fn=self._channel_group,
        )
        _store_cached_search_index(_search_index_cache_key(values, is_fl_mode), idx)
        self._search_index = idx
        self._search_index_warming = False
        return idx

    def _start_search_index_build(self, values: Sequence[LiveChannel]) -> ChannelSearchIndex | None:
        """Build search index synchronously for tiny lists (<500) and asynchronously off the UI thread for large catalogs."""
        is_fl_mode = _is_famelack_mode(self._catalog_mode)
        n = len(values)
        if n < 500:
            self._cancel_index_build()
            return self._rebuild_search_index(values)
        cached = _lookup_cached_search_index(values, is_fl_mode)
        if cached is not None:
            self._cancel_index_build()
            self._search_index = cached
            self._search_index_warming = False
            return cached
        self._cancel_index_build()
        self._search_index = None
        self._search_index_warming = True
        gen = self._search_index_gen
        snapshot = tuple(values)
        cache_key = _search_index_cache_key(snapshot, is_fl_mode)
        group_fn = self._channel_group

        def _build(stop) -> ChannelSearchIndex:
            return ChannelSearchIndex(
                snapshot,
                normalize_category_fn=_normalize_category,
                is_famelack_mode=is_fl_mode,
                channel_group_fn=group_fn,
                cancel_check=stop,
            )

        worker = FnWorker(_build, abandon=True)
        self._index_workers.append(worker)

        def _done(built, error, current=worker) -> None:
            if current in self._index_workers:
                self._index_workers.remove(current)
            release(current)
            if error or built is None or getattr(built, "cancelled", False):
                if gen == self._search_index_gen:
                    self._search_index_warming = False
                return
            _store_cached_search_index(cache_key, built)
            if gen != self._search_index_gen or self._closed:
                return
            if len(self._channels) != len(built) or (self._channels and built.channels[0] is not self._channels[0]):
                self._search_index_warming = False
                return
            self._search_index = built
            self._search_index_warming = False
            has_active_filter = bool(
                (hasattr(self, "search_edit") and self.search_edit.text().strip())
                or (hasattr(self, "country_combo") and self.country_combo.currentData())
                or (hasattr(self, "category_combo") and self.category_combo.currentData())
            )
            if has_active_filter and not self._page_hidden:
                self._apply_filters(preserve_scroll=True)

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        worker.start()
        return None

    def _ready_search_index(self) -> ChannelSearchIndex | None:
        idx = self._search_index
        is_fl_mode = _is_famelack_mode(self._catalog_mode)
        if idx is not None and len(idx) == len(self._channels) and idx.is_famelack_mode == is_fl_mode:
            if not self._channels or idx.channels[0] is self._channels[0]:
                return idx
        cached = _lookup_cached_search_index(self._channels, is_fl_mode)
        if cached is not None:
            self._search_index = cached
            self._search_index_warming = False
            return cached
        if len(self._channels) < 500:
            return self._rebuild_search_index(self._channels)
        if not self._search_index_warming and not self._closed:
            self._start_search_index_build(self._channels)
        return None

    def _ensure_search_index(self) -> ChannelSearchIndex:
        ready = self._ready_search_index()
        if ready is not None:
            return ready
        return self._rebuild_search_index(self._channels)

    def _progressive_filter_indices(
        self,
        channels: Sequence[LiveChannel],
        keyword: str = "",
        *,
        country: str = "",
        category: str = "",
        allowed_keys: set[str] | frozenset[str] | None = None,
    ) -> list[int]:
        """Instant progressive fallback matcher while the 37k background search index warms."""
        qf = str(keyword or "").strip().casefold()
        qc = _SEARCH_COMPACT_RE.sub("", qf) if qf else ""
        tokens = tuple(t for t in qf.split() if t) if (" " in qf) else ()
        is_fl_mode = _is_famelack_mode(self._catalog_mode)
        out: list[int] = []
        for idx, ch in enumerate(channels):
            if allowed_keys is not None and ch.key not in allowed_keys:
                continue
            if country and ch.country != country:
                continue
            if category:
                if is_fl_mode or ch.key.startswith("fl-"):
                    if ch.category != category and not (ch.group and category in ch.group.split(";")):
                        continue
                elif _normalize_category(ch.category, ch.name) != category:
                    continue
            if not qf:
                out.append(idx)
                continue
            name_low = ch.name.casefold()
            if qf in name_low:
                out.append(idx)
                continue
            meta_low = f"{name_low} {ch.country} {ch.language} {ch.category} {ch.group} {ch.provider} {ch.notes}".casefold()
            if qf in meta_low or (qc and qc != qf and qc in _SEARCH_COMPACT_RE.sub("", meta_low)):
                out.append(idx)
                continue
            if tokens and all(t in meta_low for t in tokens):
                out.append(idx)
                continue
            if len(qc) <= 8 and qc.isascii() and qc.isalnum():
                acr, hz = extract_search_initials(ch.name)
                if qc in acr or qc in hz:
                    out.append(idx)
        return out

    def set_channels(self, channels, message: str = "") -> None:
        self._seed_loaded = True
        self._seed_load_timer.stop()
        if not self._in_source_load_callback:
            self._cancel_load()
        else:
            self._set_catalog_loading(False)
        values = tuple(channels)
        self._channels = list(values)
        is_fl_mode = _is_famelack_mode(self._catalog_mode)
        if len(values) < 500:
            self._start_search_index_build(values)
        else:
            cached_idx = _lookup_cached_search_index(values, is_fl_mode)
            if cached_idx is not None:
                self._cancel_index_build()
                self._search_index = cached_idx
                self._search_index_warming = False
            else:
                self._cancel_index_build()
                self._search_index = None
                self._search_index_warming = True
        self._repopulate_filter_combos(values, reset_selection=False)
        if self._current_channel is not None:
            anchor = self._failover_anchor_channel
            if (
                self._current_channel not in self._channels
                and (anchor is None or anchor not in self._channels)
                and not self._is_current_playback()
                and not self._is_resolving_youtube
            ):
                # Browsing another source must not orphan a stream that is still active.
                self._current_channel = None
        if self._in_source_merge_callback:
            self._apply_filters(preserve_scroll=True)
        else:
            self.channel_list.reset_browsing_anchor()
            self._apply_filters(preserve_scroll=False)
        self._rebuild_recent_strip()
        if message:
            self._set_status(message)
        if len(values) >= 500 and self._search_index is None and not self._closed:
            self._start_search_index_build(values)
        if self._auto_probe:
            if not self._is_current_playback() and not self._is_resolving_youtube:
                self._start_probe()
            if self._epg_auto_refresh_allowed():
                self.epg_service.refresh_async(
                    extra_regions=self._infer_epg_regions(),
                    proxy=self._live_proxy_url(),
                    on_updated=lambda: self._epg_refresh_sig.emit(),
                )

    def _epg_auto_refresh_allowed(self) -> bool:
        if not self._auto_probe or self._closed:
            return False
        if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("OG_LIVE_EPG_AUTO") != "1":
            return False
        return True

    def _infer_epg_regions(self) -> tuple[str, ...]:
        regions: list[str] = []
        key = self._active_source_key
        if key in {"cn", "gb", "us", "ca_au"}:
            regions.append(key)
        countries = {ch.country for ch in self._channels}
        if any(c in countries for c in ("中国", "中国大陆", "内地")) and "cn" not in regions:
            regions.append("cn")
        if "英国" in countries and "gb" not in regions:
            regions.append("gb")
        if "美国" in countries and "us" not in regions:
            regions.append("us")
        if any(c in countries for c in ("澳大利亚", "加拿大", "新西兰")) and "ca_au" not in regions:
            regions.append("ca_au")
        return tuple(regions)

    def _on_epg_refreshed(self) -> None:
        if self._closed or not self._channels:
            return
        if self._page_hidden:
            self._epg_refresh_pending_on_show = True
            return
        self._epg_refresh_timer.start()

    def _flush_epg_refresh(self) -> None:
        if self._closed or self._page_hidden or not self._channels:
            return
        self._apply_filters(preserve_scroll=True, preserve_order=True)

    def _on_logo_ready(self, logo_url: str) -> None:
        if self._closed or not logo_url or self._epg_service is None:
            return
        logos = getattr(self._epg_service, "logos", None)
        if logos is None:
            return
        getter = getattr(logos, "get_mem_bytes", logos.get_cached_bytes)
        logo_bytes = getter(logo_url)
        if not logo_bytes:
            return
        model = getattr(self, "_channel_model", None)
        if model is None or not hasattr(model, "update_logo_for_url"):
            return
        updated_keys = model.update_logo_for_url(logo_url, logo_bytes)
        if updated_keys:
            for list_view in (getattr(self, "channel_list", None), self.__dict__.get("_fs_channel_list")):
                delegate = getattr(list_view, "_delegate", None)
                cache = getattr(delegate, "_logo_cache", None)
                if isinstance(cache, dict):
                    for key in updated_keys:
                        pm = cache.get(key)
                        if pm is not None and pm.isNull():
                            cache.pop(key, None)

    def _matches_availability(self, channel: LiveChannel) -> bool:
        mode = self.availability_combo.currentData() or "all"
        status = self._channel_status(channel)
        if (
            hasattr(self, "hide_dead_check")
            and self.hide_dead_check.isChecked()
            and mode not in {"unavailable", "favorite"}
            and status in {
                LiveHealthStatus.FAILED,
                LiveHealthStatus.RESTRICTED,
                LiveHealthStatus.AUTH_REQUIRED,
            }
        ):
            return False
        if mode == "all":
            return True
        if mode == "favorite":
            return self.health_store.is_favorite(channel.key)
        if mode == "unknown":
            return status in {LiveHealthStatus.UNKNOWN, LiveHealthStatus.CHECKING}
        if mode == "unavailable":
            return status in {
                LiveHealthStatus.UNSTABLE, LiveHealthStatus.FAILED,
                LiveHealthStatus.RESTRICTED, LiveHealthStatus.AUTH_REQUIRED,
            }
        return self._is_available(channel)

    def _channel_sort_key(self, channel: LiveChannel) -> tuple[int, int, int, int]:
        is_fav = 0 if self.health_store.is_favorite(channel.key) else 1
        record = self._active_health(channel)
        if channel.source_type == "youtube_live" and record is None:
            return (is_fav, 2, 0, 0)
        status = self._channel_status(channel)
        rank = _STATUS_SORT_RANK.get(status, 2)
        fail_count = record.fail_count if record is not None else 0
        latency = record.latency_ms if (record is not None and record.latency_ms > 0) else 99_999
        return (is_fav, rank, fail_count, latency)

    def _is_browsing_channel_list(self) -> bool:
        if self.channel_list.is_user_browsing():
            return True
        fs_list = self.__dict__.get("_fs_channel_list")
        return bool(fs_list is not None and fs_list.isVisible() and fs_list.is_user_browsing())

    def _is_scrollbar_dragging(self) -> bool:
        vbar = self.channel_list.verticalScrollBar()
        if vbar is not None and vbar.isSliderDown():
            return True
        fs_list = self.__dict__.get("_fs_channel_list")
        fs_vbar = fs_list.verticalScrollBar() if fs_list is not None else None
        return bool(fs_vbar is not None and fs_vbar.isSliderDown())

    def scroll_to_current_channel(self) -> bool:
        """Explicitly scroll the channel list to reveal the currently playing channel."""
        cur = self._current_channel
        if cur is None:
            return False
        for idx, ch in enumerate(self._visible_channels):
            if ch.key == cur.key:
                model_idx = self._channel_model.index(idx, 0)
                self.channel_list.setCurrentRow(idx)
                self.channel_list.scrollTo(model_idx, self.channel_list.ScrollHint.PositionAtCenter)
                fs_list = self.__dict__.get("_fs_channel_list")
                if fs_list is not None and fs_list.isVisible():
                    fs_list.setCurrentRow(idx)
                    fs_list.scrollTo(model_idx, fs_list.ScrollHint.PositionAtCenter)
                return True
        return False

    def _resort_channels_to_top(self) -> None:
        self.channel_list.reset_browsing_anchor()
        fs_list = self.__dict__.get("_fs_channel_list")
        if fs_list is not None:
            fs_list.reset_browsing_anchor()
        self._apply_filters(preserve_scroll=False, preserve_order=False)

    def _open_channel_context_menu(self, list_view: VirtualChannelListView, pos: QPoint) -> None:
        idx = list_view.indexAt(pos)
        row_obj = self._channel_model.row_at(idx.row()) if idx.isValid() else None
        channel = row_obj.channel if row_obj is not None else None
        menu = QMenu(list_view)
        try:
            if channel is not None:
                menu.addAction("播放此频道").triggered.connect(lambda _c=False, ch=channel: self.play_channel(ch))
                fav_label = "取消收藏" if self.health_store.is_favorite(channel.key) else "收藏频道"
                menu.addAction(fav_label).triggered.connect(lambda _c=False, ch=channel: self.toggle_favorite(ch))
                menu.addSeparator()
            loc_act = menu.addAction("定位当前播放频道")
            has_cur_visible = bool(
                self._current_channel is not None
                and any(ch.key == self._current_channel.key for ch in self._visible_channels)
            )
            loc_act.setEnabled(has_cur_visible)
            loc_act.triggered.connect(lambda _c=False: self.scroll_to_current_channel())
            menu.addAction("按可用性重新排序").triggered.connect(lambda _c=False: self._resort_channels_to_top())
            menu.exec(list_view.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()

    @staticmethod
    def _active_health_from_map(health_map: dict[str, LiveHealth], key: str, now_ts: float) -> LiveHealth | None:
        record = health_map.get(key)
        if record is None or record.checked_at <= 0 or record.expires_at <= now_ts:
            return None
        return record

    def _sort_filtered_fast(
        self,
        channels: list[LiveChannel],
        fav_set: set[str],
        health_map: dict[str, LiveHealth],
        now_ts: float,
    ) -> list[LiveChannel]:
        """Exact O(N) bucket-partitioned equivalent of ``channels.sort(key=self._channel_sort_key)``."""
        if not fav_set and not health_map:
            return channels
        fav_bucket: list[tuple[tuple[int, int, int, int], LiveChannel]] = []
        good_bucket: list[tuple[tuple[int, int, int, int], LiveChannel]] = []
        mid_low_bucket: list[tuple[tuple[int, int, int, int], LiveChannel]] = []
        neutral_bucket: list[LiveChannel] = []
        mid_high_bucket: list[tuple[tuple[int, int, int, int], LiveChannel]] = []
        bad_bucket: list[tuple[tuple[int, int, int, int], LiveChannel]] = []
        rank_map = _STATUS_SORT_RANK
        for ch in channels:
            k = ch.key
            is_fav = k in fav_set
            rec = self._active_health_from_map(health_map, k, now_ts) if health_map else None
            if not is_fav and rec is None:
                neutral_bucket.append(ch)
                continue
            if rec is None:
                sk = (0, 2, 0, 99_999)
                fav_bucket.append((sk, ch))
                continue
            rank = rank_map.get(rec.status, 2)
            fails = rec.fail_count
            lat = rec.latency_ms if rec.latency_ms > 0 else 99_999
            sk = (0 if is_fav else 1, rank, fails, lat)
            if is_fav:
                fav_bucket.append((sk, ch))
            elif rank < 2:
                good_bucket.append((sk, ch))
            elif rank == 2:
                if fails == 0 and lat == 99_999:
                    neutral_bucket.append(ch)
                elif fails == 0:
                    mid_low_bucket.append((sk, ch))
                else:
                    mid_high_bucket.append((sk, ch))
            else:
                bad_bucket.append((sk, ch))
        if fav_bucket:
            fav_bucket.sort(key=lambda pair: pair[0])
        if good_bucket:
            good_bucket.sort(key=lambda pair: pair[0])
        if mid_low_bucket:
            mid_low_bucket.sort(key=lambda pair: pair[0])
        if mid_high_bucket:
            mid_high_bucket.sort(key=lambda pair: pair[0])
        if bad_bucket:
            bad_bucket.sort(key=lambda pair: pair[0])
        out: list[LiveChannel] = [ch for _, ch in fav_bucket]
        out.extend(ch for _, ch in good_bucket)
        out.extend(ch for _, ch in mid_low_bucket)
        out.extend(neutral_bucket)
        out.extend(ch for _, ch in mid_high_bucket)
        out.extend(ch for _, ch in bad_bucket)
        return out

    def _apply_filters(
        self,
        *_args,
        preserve_scroll: bool = False,
        preserve_order: bool = False,
        scroll_to_active: bool = False,
    ) -> None:
        if _qt_valid(getattr(self, "_search_debounce_timer", None)):
            self._search_debounce_timer.stop()
        keyword = self.search_edit.text().strip()
        country = self.country_combo.currentData() or ""
        category = self.category_combo.currentData() or ""
        avail_mode = self.availability_combo.currentData() or "all"
        hide_dead = bool(
            hasattr(self, "hide_dead_check")
            and self.hide_dead_check.isChecked()
            and avail_mode not in {"unavailable", "favorite"}
        )
        recent_active = self.is_recent_filter_active()
        recent_rank = {k: idx for idx, k in enumerate(self._recent_channel_ids)} if recent_active else {}

        if self._health_store is None and self._health_store_worker is not None:
            fav_set: set[str] = set()
            health_map: dict[str, LiveHealth] = {}
        else:
            fav_set = self.health_store.favorites()
            health_map = self.health_store.all()
        now_ts = self._now()

        allowed_keys: set[str] | None = None
        if recent_active:
            allowed_keys = set(recent_rank)
        if avail_mode == "favorite":
            allowed_keys = fav_set if allowed_keys is None else (allowed_keys & fav_set)

        search_idx = self._ready_search_index()
        all_channels = self._channels
        is_full_unfiltered = (
            not keyword
            and not country
            and not category
            and allowed_keys is None
            and avail_mode == "all"
            and not hide_dead
        )
        if is_full_unfiltered:
            filtered = list(all_channels)
        else:
            if search_idx is not None:
                matched_indices = search_idx.query_indices(
                    keyword,
                    country=country,
                    category=category,
                    allowed_keys=allowed_keys,
                )
            else:
                matched_indices = self._progressive_filter_indices(
                    all_channels,
                    keyword,
                    country=country,
                    category=category,
                    allowed_keys=allowed_keys,
                )
            dead_statuses = {
                LiveHealthStatus.FAILED,
                LiveHealthStatus.RESTRICTED,
                LiveHealthStatus.AUTH_REQUIRED,
            }
            unavail_statuses = {
                LiveHealthStatus.UNSTABLE,
                LiveHealthStatus.FAILED,
                LiveHealthStatus.RESTRICTED,
                LiveHealthStatus.AUTH_REQUIRED,
            }
            unknown_statuses = {LiveHealthStatus.UNKNOWN, LiveHealthStatus.CHECKING}

            if avail_mode in {"all", "favorite"} and not hide_dead:
                filtered = [all_channels[i] for i in matched_indices]
            else:
                filtered = []
                for i in matched_indices:
                    ch = all_channels[i]
                    rec = self._active_health_from_map(health_map, ch.key, now_ts) if health_map else None
                    status = rec.status if rec is not None else LiveHealthStatus.UNKNOWN
                    if hide_dead and status in dead_statuses:
                        continue
                    if avail_mode == "all" or avail_mode == "favorite":
                        filtered.append(ch)
                    elif avail_mode == "unknown":
                        if status in unknown_statuses:
                            filtered.append(ch)
                    elif avail_mode == "unavailable":
                        if status in unavail_statuses:
                            filtered.append(ch)
                    else:
                        if ch.source_type == "youtube_live":
                            if rec is None or rec.is_candidate(now_ts):
                                filtered.append(ch)
                        else:
                            raw_rec = health_map.get(ch.key)
                            if raw_rec is not None and raw_rec.is_candidate(now_ts):
                                filtered.append(ch)

        # Preserve visible ordering during background refreshes while user is scrolling/browsing;
        # otherwise apply recency order (when recent filter active) or pinned-favorite + availability ordering.
        keep_order = bool(
            (
                preserve_order
                or (preserve_scroll and (self._is_browsing_channel_list() or self._is_scrollbar_dragging()))
            )
            and self._visible_channels
        )
        if keep_order:
            prev_pos = {ch.key: idx for idx, ch in enumerate(self._visible_channels)}
            existing_part = [ch for ch in filtered if ch.key in prev_pos]
            existing_part.sort(key=lambda ch: prev_pos[ch.key])
            appended_part = [ch for ch in filtered if ch.key not in prev_pos]
            if appended_part:
                if recent_active:
                    appended_part.sort(key=lambda ch: recent_rank.get(ch.key, 9999))
                else:
                    appended_part = self._sort_filtered_fast(appended_part, fav_set, health_map, now_ts)
            filtered = existing_part + appended_part
        elif recent_active:
            filtered.sort(key=lambda ch: recent_rank.get(ch.key, 9999))
        else:
            filtered = self._sort_filtered_fast(filtered, fav_set, health_map, now_ts)

        self._visible_channels = filtered
        raw_selected_key = self._current_channel.key if self._current_channel is not None else ""
        selected_key = raw_selected_key
        if raw_selected_key and self._failover_anchor_channel is not None:
            anchor_k = self._failover_anchor_channel.key
            if anchor_k != raw_selected_key:
                has_raw = any(ch.key == raw_selected_key for ch in self._visible_channels)
                if not has_raw and any(ch.key == anchor_k for ch in self._visible_channels):
                    selected_key = anchor_k

        proxy_url = self._live_proxy_url() if self._auto_probe else None
        is_fl_mode = _is_famelack_mode(self._catalog_mode)
        is_large_famelack = is_fl_mode and len(self._visible_channels) > 200
        active_fl_cat_lbl = (
            _lazy_attr("FAMELACK_CATEGORY_LABEL_MAP").get((self._catalog_mode, self._famelack_category_slug), "")
            if is_fl_mode and self._famelack_category_slug != "all"
            else ""
        )
        group_counts = search_idx.non_fl_group_counts if search_idx is not None else {}
        logo_state: list[Any] = []
        allow_logo_prefetch = self._epg_auto_refresh_allowed()

        def _get_logos_and_getter():
            if not logo_state:
                logos_obj = getattr(self.epg_service, "logos", None)
                getter_fn = (
                    getattr(logos_obj, "get_mem_bytes", logos_obj.get_cached_bytes)
                    if logos_obj is not None
                    else (lambda _u: None)
                )
                logo_state.append((logos_obj, getter_fn))
            return logo_state[0]

        def _build_virtual_row(idx: int, channel: LiveChannel) -> VirtualChannelRow:
            is_yt = channel.source_type == "youtube_live"
            is_fl = channel.key.startswith("fl-")
            rec = self._active_health_from_map(health_map, channel.key, now_ts) if health_map else None
            status_obj = rec.status if rec is not None else LiveHealthStatus.UNKNOWN
            is_yt_ready = is_yt and status_obj == LiveHealthStatus.UNKNOWN
            status_key = "youtube_live" if is_yt_ready else str(getattr(status_obj, "value", status_obj))
            tag = "原生直连" if is_yt_ready else self._status_label(status_obj)
            res = rec.resolution if rec is not None else ""
            has_local_lat = bool(rec is not None and getattr(rec, "has_local_latency", False))
            lat_ms = int(rec.latency_ms or 0) if has_local_lat else 0
            tested_ts = float(rec.tested_at or 0.0) if has_local_lat else 0.0
            skip_epg = is_fl and (
                channel.key.startswith(("fl-radio-", "fl-webcams-")) or (is_large_famelack and idx >= 120)
            )
            if skip_epg:
                epg_now = ""
                epg_progress = -1.0
                epg_start_ts = 0.0
                epg_stop_ts = 0.0
                logo_url = ""
                logo_bytes = None
            else:
                snap = self._get_epg_snapshot(channel, now_ts=now_ts)
                logos, logo_getter = _get_logos_and_getter()
                epg_now = snap.now_playing.title if snap.now_playing is not None else ""
                epg_progress = snap.now_playing.progress_at(now_ts) if snap.now_playing is not None else -1.0
                epg_start_ts = snap.now_playing.start_ts if snap.now_playing is not None else 0.0
                epg_stop_ts = snap.now_playing.stop_ts if snap.now_playing is not None else 0.0
                logo_url = str(snap.logo_url or "")
                logo_bytes = logo_getter(logo_url) if logo_url else None
                if (
                    allow_logo_prefetch
                    and idx < 40
                    and logo_url
                    and logo_bytes is None
                    and logos is not None
                ):
                    logos.prefetch(
                        logo_url,
                        proxy=proxy_url,
                        on_ready=lambda u: self._logo_ready_sig.emit(str(u or "")),
                    )
            needs_proxy = bool(
                getattr(channel, "requires_proxy", False)
                or channel.availability == "proxy_recommended"
                or "需代理" in (channel.notes or "")
            )
            if is_fl:
                line_cnt = 1 if is_yt else (1 + len(getattr(channel, "backup_urls", ()) or ()))
            else:
                extra_backups = self._explicit_backup_channels(channel)
                grp_cnt = int(group_counts.get(self._channel_group(channel), 1))
                if extra_backups:
                    known_urls = {
                        ch.url for ch in self._channels
                        if ch.source_type in {"hls", "stream"} and self._channel_group(ch) == self._channel_group(channel)
                    }
                    known_urls.add(channel.url)
                    extra_unique = sum(1 for b in extra_backups if b.url and b.url not in known_urls)
                    line_cnt = 1 if is_yt else max(1, grp_cnt + extra_unique)
                else:
                    line_cnt = 1 if is_yt else max(1, grp_cnt)
            if is_fl:
                cat_badge = (
                    active_fl_cat_lbl
                    if (active_fl_cat_lbl and active_fl_cat_lbl in (channel.group or channel.category).split(";"))
                    else channel.category
                )
            else:
                cat_badge = _normalize_category(channel.category, channel.name)
            return _LazyChannelRow(
                channel=channel,
                status_key=status_key,
                status_label=tag,
                resolution=res,
                is_favorite=(channel.key in fav_set),
                is_active=(channel.key == selected_key),
                tooltip_fn=self._channel_tooltip,
                epg_now=epg_now,
                epg_progress=epg_progress,
                epg_start_ts=epg_start_ts,
                epg_stop_ts=epg_stop_ts,
                logo_bytes=logo_bytes,
                logo_url=logo_url,
                requires_proxy=needs_proxy,
                line_count=line_cnt,
                category_label=cat_badge,
                latency_ms=lat_ms,
                tested_at=tested_ts,
            )

        precomputed_keys = (
            search_idx._keys
            if (
                search_idx is not None
                and is_full_unfiltered
                and not keep_order
                and not recent_active
                and not fav_set
                and not health_map
            )
            else None
        )
        fs_list = self.__dict__.get("_fs_channel_list")
        fs_scroll = fs_list.snapshot_scroll_state() if (fs_list is not None and preserve_scroll) else (0, "", 0, -1)
        self.channel_list.set_virtual_channels(
            self._visible_channels,
            _build_virtual_row,
            selected_key=selected_key,
            preserve_scroll=preserve_scroll,
            scroll_to_selected=scroll_to_active,
            update_model=True,
            row_keys=precomputed_keys,
        )
        if fs_list is not None and (fs_list.isVisible() or not is_full_unfiltered):
            fs_list.set_virtual_channels(
                self._visible_channels,
                _build_virtual_row,
                selected_key=selected_key,
                preserve_scroll=preserve_scroll,
                scroll_to_selected=scroll_to_active,
                update_model=False,
                row_keys=precomputed_keys,
            )
            if preserve_scroll and not scroll_to_active and fs_scroll[0] > 0:
                fs_list.restore_scroll_state(fs_scroll)
        if self._channels:
            self._set_status(f"显示 {len(self._visible_channels)} / {len(self._channels)} 个频道")
        else:
            self._set_status("选择左侧地区源")
        self._update_stage_panel()

    def selected_channel(self) -> LiveChannel | None:
        item = self.channel_list.currentItem()
        if item is None:
            return None
        return next((channel for channel in self._visible_channels if channel.key == item.data(Qt.UserRole)), None)

    def play_selected(self) -> None:
        channel = self.selected_channel()
        if channel is None:
            self._set_status("选择一个频道")
            return
        self.play_channel(channel)

    def _play_list_item(self, item: QListWidgetItem) -> None:
        channel = next((value for value in self._visible_channels if value.key == item.data(Qt.UserRole)), None)
        if channel is not None:
            self.play_channel(channel)

    def _play_fs_drawer_item(self, item: QListWidgetItem) -> None:
        self._play_list_item(item)
        fs_drawer = self.__dict__.get("_fs_drawer")
        if _qt_valid(fs_drawer):
            fs_drawer.hide()

    def _on_zap_requested(self, step: int) -> None:
        if self._closed or self._page_hidden or not self._visible_channels:
            return
        if int(step) < 0:
            self.play_previous_channel()
        elif int(step) > 0:
            self.play_next_channel()

    def _is_player_actively_playing(self) -> bool:
        player = self._player
        if not _qt_valid(player):
            return False
        is_playing_fn = getattr(player, "is_playing", None)
        if callable(is_playing_fn):
            try:
                return bool(is_playing_fn())
            except RuntimeError:
                return False
        return False

    def _sync_stage_control_bar(self) -> None:
        if self._closed or not hasattr(self, "stage_ctrl_bar") or not _qt_valid(self.stage_ctrl_bar):
            return
        playing = bool(self._current_channel is not None and not self._is_paused and self._is_player_actively_playing())
        if hasattr(self, "stage_play_btn") and _qt_valid(self.stage_play_btn):
            self.stage_play_btn.setText("暂停" if playing else "播放")
            self.stage_play_btn.setIcon(
                _theme_icon("pause" if playing else "play", "accent_fg", 14, fallback="play")
            )
        if hasattr(self, "stage_mute_btn") and _qt_valid(self.stage_mute_btn):
            muted = bool(self._stage_muted)
            if self.stage_mute_btn.isChecked() != muted:
                self.stage_mute_btn.blockSignals(True)
                self.stage_mute_btn.setChecked(muted)
                self.stage_mute_btn.blockSignals(False)
            self.stage_mute_btn.setIcon(
                _theme_icon("volume_mute" if muted else "volume", "text", 15, fallback="volume")
            )
        if hasattr(self, "stage_vol_slider") and _qt_valid(self.stage_vol_slider):
            vol = max(0, min(100, int(self._stage_volume)))
            if self.stage_vol_slider.value() != vol:
                self.stage_vol_slider.blockSignals(True)
                self.stage_vol_slider.setValue(vol)
                self.stage_vol_slider.blockSignals(False)
        if hasattr(self, "stage_vol_lbl") and _qt_valid(self.stage_vol_lbl):
            self.stage_vol_lbl.setText(f"{max(0, min(100, int(self._stage_volume)))}%")
        if hasattr(self, "stage_recall_btn") and _qt_valid(self.stage_recall_btn):
            prev = self._previous_played_channel
            can_recall = bool(
                prev is not None
                and (self._current_channel is None or prev.key != self._current_channel.key)
            )
            self.stage_recall_btn.setEnabled(can_recall)
            self.stage_recall_btn.setIcon(
                _theme_icon("history", "text" if can_recall else "disabled", 13, fallback="timer")
            )
        if hasattr(self, "stage_route_btn") and _qt_valid(self.stage_route_btn):
            cur = self._current_channel
            if cur is not None and cur.source_type in {"hls", "stream"}:
                anchor = self._failover_anchor_channel or cur
                cands = self._station_candidates_for(anchor)
                total = max(1, len(cands))
                if total > 1:
                    cur_idx = 1
                    for i, ch in enumerate(cands, start=1):
                        if ch.key == cur.key or ch.url == cur.url:
                            cur_idx = i
                            break
                    self.stage_route_btn.setText(f"线路 {cur_idx}/{total}")
                else:
                    self.stage_route_btn.setText("切换线路")
            else:
                self.stage_route_btn.setText("切换线路")
            self.stage_route_btn.setIcon(_theme_icon("sync", "text", 13, fallback="globe"))
            self.stage_route_btn.setEnabled(bool(self._channels or self._current_channel is not None))
        if hasattr(self, "stage_pip_btn") and _qt_valid(self.stage_pip_btn):
            self.stage_pip_btn.setIcon(_theme_icon("pip", "text", 14, fallback="pip"))
        if hasattr(self, "stage_fs_btn") and _qt_valid(self.stage_fs_btn):
            self.stage_fs_btn.setText("退出全屏" if self._fullscreen else "全屏")
            self.stage_fs_btn.setIcon(
                _theme_icon("minimize" if self._fullscreen else "maximize", "text", 14, fallback="maximize")
            )

    def toggle_stage_play_pause(self) -> None:
        if self._closed:
            return
        if self._current_channel is not None and _qt_valid(self._player):
            if self._is_player_actively_playing() and not self._is_paused:
                self.pause_if_playing()
                self._sync_stage_control_bar()
                return
            toggle_fn = getattr(self._player, "toggle_play", None)
            if callable(toggle_fn):
                self._is_paused = False
                toggle_fn()
                self._arm_failover_watchdog()
                self._set_status(f"继续播放「{self._current_channel.name}」")
                self._sync_stage_control_bar()
                return
            self.play_channel(self._current_channel)
            return
        if self.selected_channel() is not None:
            self.play_selected()
        elif self._last_watched_channel is not None:
            self.restore_last_watched_channel(auto_play=True)
        else:
            self.play_first_available()

    def _on_stage_mute_clicked(self) -> None:
        if self._syncing_stage_audio:
            return
        self.toggle_mute()

    def toggle_mute(self) -> bool:
        if self._closed:
            return bool(self._stage_muted)
        player = self._player
        self._syncing_stage_audio = True
        try:
            if _qt_valid(player) and callable(getattr(player, "toggle_mute", None)):
                muted = bool(player.toggle_mute())
            elif _qt_valid(player) and _qt_valid(getattr(player, "mute_btn", None)):
                player.mute_btn.toggle()
                muted = bool(player.mute_btn.isChecked())
            else:
                muted = not self._stage_muted
                ao = getattr(player, "_audio_out", None) if _qt_valid(player) else None
                if _qt_valid(ao) and hasattr(ao, "setMuted"):
                    try:
                        ao.setMuted(muted)
                    except RuntimeError as exc:
                        _LOG.debug("set audio muted failed: %s", exc)
            self._stage_muted = bool(muted)
        finally:
            self._syncing_stage_audio = False
        self._sync_stage_control_bar()
        self._set_status("已静音" if self._stage_muted else f"音量 {self._stage_volume}%")
        return self._stage_muted

    def _on_stage_volume_changed(self, value: int) -> None:
        if self._syncing_stage_audio:
            return
        self.set_stage_volume(value)

    def set_stage_volume(self, value: int) -> None:
        vol = max(0, min(100, int(value)))
        self._stage_volume = vol
        if vol > 0 and self._stage_muted:
            self._stage_muted = False
        player = self._player
        self._syncing_stage_audio = True
        try:
            if _qt_valid(player):
                p_slider = getattr(player, "vol_slider", None)
                if _qt_valid(p_slider):
                    if p_slider.value() != vol:
                        p_slider.setValue(vol)
                elif callable(getattr(player, "set_volume", None)):
                    player.set_volume(vol)
                else:
                    ao = getattr(player, "_audio_out", None)
                    if _qt_valid(ao) and hasattr(ao, "setVolume"):
                        try:
                            ao.setVolume(vol / 100.0)
                        except RuntimeError as exc:
                            _LOG.debug("set audio volume failed: %s", exc)
                p_mute = getattr(player, "mute_btn", None)
                if _qt_valid(p_mute) and p_mute.isChecked() != self._stage_muted:
                    p_mute.setChecked(self._stage_muted)
        finally:
            self._syncing_stage_audio = False
        self._sync_stage_control_bar()

    def _sync_stage_volume_from_player(self, value: int) -> None:
        if self._closed or self._syncing_stage_audio:
            return
        self._stage_volume = max(0, min(100, int(value)))
        self._sync_stage_control_bar()

    def _sync_stage_mute_from_player(self, muted: bool) -> None:
        if self._closed or self._syncing_stage_audio:
            return
        self._stage_muted = bool(muted)
        self._sync_stage_control_bar()

    def _switch_to_station_candidate(self, anchor: LiveChannel, target: LiveChannel, index_1based: int, total: int) -> None:
        self._cancel_probe()
        self._cancel_yt_resolve()
        self._failover_anchor_channel = anchor
        all_cands = self._station_candidates_for(anchor)
        self._station_backup_pool = [
            c for c in all_cands
            if c.key != target.key and c.url != target.url and self._is_playable_direct_spec(c)
        ]
        self._station_total_backups = len(self._station_backup_pool)
        self._station_backup_step = 0
        self._auto_switch_hops = 0
        self._station_all_failed = False
        self._tried_keys_in_chain = {target.key}
        self._tried_urls_in_chain = {target.url}
        self._in_auto_failover_switch = False
        self._hide_failover_banner()
        self._play_channel(target, reset_auto=False)
        self._set_status(f"已切换至「{anchor.name}」线路 {index_1based}/{total}")
        self._sync_stage_control_bar()

    def switch_next_route(self) -> bool:
        """Switch directly to the next available route of the current station (or next available channel)."""
        cur = self._current_channel
        if cur is None:
            sel = self.selected_channel()
            if sel is not None:
                self.play_channel(sel)
                return True
            self.play_first_available()
            return self._current_channel is not None
        if cur.source_type in {"hls", "stream"}:
            anchor = self._failover_anchor_channel or cur
            cands = self._station_candidates_for(anchor)
            if len(cands) > 1:
                cur_idx = 0
                for i, ch in enumerate(cands):
                    if ch.key == cur.key or ch.url == cur.url:
                        cur_idx = i
                        break
                nxt_idx = (cur_idx + 1) % len(cands)
                self._switch_to_station_candidate(anchor, cands[nxt_idx], nxt_idx + 1, len(cands))
                return True
        self.play_next_available()
        return self._current_channel is not None

    def _open_stage_route_menu(self, pos: QPoint) -> None:
        cur = self._current_channel
        if cur is None or cur.source_type not in {"hls", "stream"}:
            return
        anchor = self._failover_anchor_channel or cur
        cands = self._station_candidates_for(anchor)
        if len(cands) < 2:
            return
        menu = QMenu(self)
        try:
            for i, cand in enumerate(cands, start=1):
                mark = "✓ " if (cand.key == cur.key or cand.url == cur.url) else ""
                rec = self._active_health(cand)
                lat = f" ({rec.latency_ms}ms)" if (rec is not None and rec.latency_ms > 0) else ""
                act = menu.addAction(f"{mark}线路 {i}{lat}")
                act.triggered.connect(
                    lambda _c=False, a=anchor, t=cand, idx=i, tot=len(cands): self._switch_to_station_candidate(
                        a, t, idx, tot
                    )
                )
            menu.exec(self.stage_route_btn.mapToGlobal(pos))
        finally:
            menu.deleteLater()

    def toggle_fullscreen(self) -> None:
        player = self._player
        if _qt_valid(player) and callable(getattr(player, "toggle_fullscreen", None)):
            player.toggle_fullscreen()
            return
        target = not self._fullscreen
        self.set_fullscreen_mode(target)
        self.fullscreen_requested.emit(target)

    def _install_player_key_filters(self, player) -> None:
        if not _qt_valid(player):
            return
        targets = [player]
        for attr in (
            "_video_widget",
            "_stage_stack",
            "_top_bar",
            "_ctrl_bar",
            "_radio_stage_card",
            "_placeholder",
        ):
            sub = getattr(player, attr, None)
            if _qt_valid(sub):
                targets.append(sub)
        for widget in targets:
            if getattr(widget, "_e15_key_filtered", False):
                continue
            try:
                widget.installEventFilter(self)
                widget._e15_key_filtered = True
            except (RuntimeError, AttributeError) as exc:
                _LOG.debug("install player key filter failed: %s", exc)

    def _connect_player(self) -> None:
        for name, slot in (
            ("live_playback_failed", self._on_live_playback_failed),
            ("status_message", self._set_status),
            ("playback_generation_changed", self._on_player_generation_changed),
            ("live_playback_started", self._on_live_playback_started),
            ("live_media_info_changed", self._on_live_media_info_changed),
            ("previous_channel_requested", self.play_previous_channel),
            ("next_channel_requested", self.play_next_channel),
            ("channel_list_requested", self.show_channel_list),
            ("fullscreen_drawer_requested", self.show_channel_list),
            ("fullscreen_toggled", self._on_player_fullscreen_toggled),
            ("back_to_discover_requested", self.stop_playback),
            ("pip_requested", self.pip_requested.emit),
            ("live_line_selected", self._play_channel_by_key),
            ("live_remux_started", self._on_live_remux_started),
        ):
            signal = getattr(self._player, name, None)
            if signal is not None:
                signal.connect(slot)
        if _qt_valid(self._player):
            self._install_player_key_filters(self._player)
            p_slider = getattr(self._player, "vol_slider", None)
            if _qt_valid(p_slider):
                self._syncing_stage_audio = True
                try:
                    p_slider.setValue(self._stage_volume)
                finally:
                    self._syncing_stage_audio = False
                p_slider.valueChanged.connect(self._sync_stage_volume_from_player)
            p_mute = getattr(self._player, "mute_btn", None)
            if _qt_valid(p_mute):
                self._syncing_stage_audio = True
                try:
                    if p_mute.isChecked() != self._stage_muted:
                        p_mute.setChecked(self._stage_muted)
                finally:
                    self._syncing_stage_audio = False
                p_mute.toggled.connect(self._sync_stage_mute_from_player)
        self._hook_player_error_failover()
        self._hook_player_media_state()
        self._hook_player_recording()
        top_back = getattr(self._player, "top_back_btn", None)
        if top_back is not None:
            top_back.setVisible(bool(self._fullscreen))
        self._sync_stage_control_bar()

    def _has_untried_backup_route(self) -> bool:
        if self._closed or self._is_paused or not self.auto_failover_check.isChecked():
            return False
        if self._station_total_backups <= 0:
            return False
        if self._station_backup_step >= min(MAX_STATION_BACKUP_HOPS, self._station_total_backups):
            return False
        for cand in self._station_backup_pool:
            if (
                cand.key not in self._tried_keys_in_chain
                and cand.url not in self._tried_urls_in_chain
                and self._channel_status(cand) not in {
                    LiveHealthStatus.FAILED,
                    LiveHealthStatus.RESTRICTED,
                    LiveHealthStatus.AUTH_REQUIRED,
                }
            ):
                return True
        return False

    @staticmethod
    def _is_network_or_http_error(err, err_str: str = "") -> bool:
        err_name = str(getattr(err, "name", "") or "").lower()
        if err_name in {"networkerror", "accessdeniederror"}:
            return True
        raw = str(err_str or "").strip()
        if raw and _HTTP_OR_NET_ERROR_RE.search(raw):
            return True
        if raw:
            status, _reason = _lazy_attr("classify_live_failure")(error=raw)
            if status in {
                LiveHealthStatus.RESTRICTED,
                LiveHealthStatus.AUTH_REQUIRED,
                LiveHealthStatus.UNSTABLE,
            }:
                return True
        return False

    @classmethod
    def _is_codec_only_error(cls, err, err_str: str = "") -> bool:
        if cls._is_network_or_http_error(err, err_str):
            return False
        err_name = str(getattr(err, "name", "") or "").lower()
        if "formaterror" in err_name:
            return True
        raw = str(err_str or "").strip()
        return bool(raw and _CODEC_ONLY_ERROR_RE.search(raw))

    def _should_bypass_remux_for_error(self, err, err_str: str = "") -> bool:
        """Bypass 6-10s FFmpeg remux preemption on dead-stream errors when untried backup routes exist."""
        if not self._has_untried_backup_route():
            return False
        if self._is_codec_only_error(err, err_str):
            return False
        return True

    def _hook_player_error_failover(self) -> None:
        player = self._player
        if player is None or getattr(player, "_d08_error_hooked", False):
            return
        orig_on_error = getattr(player, "_on_error", None)
        if not callable(orig_on_error):
            return
        player._d08_error_hooked = True
        player._d08_orig_on_error = orig_on_error

        def _on_error_fast_failover(_err, err_str: str = "") -> None:
            if (
                not self._closed
                and getattr(player, "_live_mode", False)
                and self._should_bypass_remux_for_error(_err, err_str)
            ):
                prev_remux = bool(getattr(player, "_remux_retried", False))
                before_gen = getattr(player, "_playback_generation", None)
                player._remux_retried = True
                try:
                    return orig_on_error(_err, err_str)
                finally:
                    if getattr(player, "_playback_generation", None) == before_gen:
                        player._remux_retried = prev_remux
            return orig_on_error(_err, err_str)

        player._on_error = _on_error_fast_failover  # type: ignore[method-assign]

    def _hook_player_recording(self) -> None:
        player = self._player
        if player is None or getattr(player, "_b12_recording_hooked", False):
            return
        orig_toggle = getattr(player, "toggle_recording", None)
        if not callable(orig_toggle) or not hasattr(player, "stop_recording"):
            return
        player._b12_recording_hooked = True
        orig_is_rec = getattr(player, "is_recording", None)

        def _is_recording_verified() -> bool:
            rec = getattr(player, "_recorder", None)
            if rec is None or getattr(rec, "_b12_finalizing", False):
                return False
            if callable(orig_is_rec):
                return bool(orig_is_rec())
            return bool(getattr(rec, "active", False))

        def _toggle_recording_verified() -> bool:
            if _is_recording_verified():
                player.stop_recording_async()
                return False
            ok = bool(orig_toggle())
            if ok:
                self._last_record_retry_ctx = {"kind": "manual"}
                self._sync_recording_action_buttons(outcome="recording")
                if not self._closed and not self._page_hidden:
                    self._rec_monitor_timer.start()
            return ok

        def _stop_recording_async_verified(*, cancel: bool = False, on_done=None) -> bool:
            rec = getattr(player, "_recorder", None)
            if rec is None or getattr(rec, "_b12_finalizing", False):
                return False
            if hasattr(player, "_record_timer"):
                player._record_timer.stop()
            if hasattr(player, "record_btn"):
                player.record_btn.setText("封装中…" if not cancel else "录制")
            return self._finalize_recorder_async(
                rec,
                prefix="直播录制",
                cancel=cancel,
                retry_ctx={"kind": "manual"},
                player_owner=player,
                on_done=on_done,
            )

        def _stop_recording_verified(*, cancel: bool = False) -> str:
            rec = getattr(player, "_recorder", None)
            if rec is None or getattr(rec, "_b12_finalizing", False):
                return ""
            if getattr(rec, "active", False):
                _stop_recording_async_verified(cancel=cancel)
                return ""
            player._recorder = None
            if hasattr(player, "_record_timer"):
                player._record_timer.stop()
            if hasattr(player, "record_btn"):
                player.record_btn.setText("录制")
            outcome = self._finalize_recorder(
                rec,
                prefix="直播录制",
                cancel=cancel,
                retry_ctx={"kind": "manual"},
            )
            if hasattr(player, "record_toggled"):
                player.record_toggled.emit(False)
            return str(rec.output_path) if outcome in ("completed", "partial") else ""

        player.is_recording = _is_recording_verified  # type: ignore[method-assign]
        player.toggle_recording = _toggle_recording_verified  # type: ignore[method-assign]
        player.stop_recording = _stop_recording_verified  # type: ignore[method-assign]
        player.stop_recording_async = _stop_recording_async_verified  # type: ignore[attr-defined]

    def _unhook_player_media_state(self) -> None:
        mp = getattr(self, "_hooked_mp", None)
        self._hooked_mp = None
        if _qt_valid(mp):
            safe_disconnect(getattr(mp, "playbackStateChanged", None), self._on_live_mp_state_changed)
        self._hooked_error_mp = None

    def _hook_player_media_state(self) -> None:
        if getattr(self, "_closed", False) or not _qt_valid(self._player):
            return
        self._install_player_key_filters(self._player)
        mp = getattr(self._player, "_mp", None)
        if _qt_valid(mp) and mp is not self._hooked_error_mp and hasattr(mp, "errorOccurred"):
            if getattr(self._player, "_d08_error_hooked", False):
                orig_err = getattr(self._player, "_d08_orig_on_error", None)
                if callable(orig_err):
                    safe_disconnect(mp.errorOccurred, orig_err)
                safe_disconnect(mp.errorOccurred, self._player._on_error)
                try:
                    mp.errorOccurred.connect(self._player._on_error)
                    self._hooked_error_mp = mp
                except (RuntimeError, TypeError) as exc:
                    _LOG.debug("rehook player errorOccurred failed: %s", exc)
        if mp is self._hooked_mp:
            return
        self._unhook_player_media_state()
        if _qt_valid(mp) and hasattr(mp, "playbackStateChanged"):
            try:
                mp.playbackStateChanged.connect(self._on_live_mp_state_changed)
                self._hooked_mp = mp
                self._hooked_error_mp = mp if getattr(self._player, "_d08_error_hooked", False) else None
            except (RuntimeError, TypeError) as exc:
                _LOG.debug("hook player media state failed: %s", exc)
                self._hooked_mp = None

    def _on_live_mp_state_changed(self, state) -> None:
        if getattr(self, "_closed", False) or not _qt_valid(self._player):
            return
        try:
            is_playing_fn = getattr(self._player, "is_playing", None)
            playing = (
                bool(is_playing_fn()) if callable(is_playing_fn) else False
            ) or getattr(state, "name", "") == "PlayingState"
        except RuntimeError:
            return
        if playing:
            claim_media_focus("live", self.pause_if_playing)
        self._sync_stage_control_bar()

    def _live_proxy_url(self) -> str | None:
        if not self.live_proxy_check.isChecked():
            return None
        if self._host is None or not hasattr(self._host, "s"):
            return None
        try:
            return self._host.s.proxy_for("live") or None
        except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
            _LOG.debug("resolve live proxy failed: %s", exc)
            return None

    def _sync_live_proxy_ui(self) -> None:
        enabled = self.live_proxy_check.isChecked()
        proxy = self._live_proxy_url() if enabled else ""
        if not enabled:
            tip = "已关闭，直连公网源"
        elif proxy:
            tip = "已启用，仅公网，不绕过付费或DRM"
        else:
            tip = "尚未配置代理，当前直连，可在设置配置"
        self.live_proxy_check.setToolTip(tip)
        self.live_proxy_check.setAccessibleDescription(
            "直播与探活使用软件代理，仅允许公网目标，不绕过付费墙或 DRM。"
            if enabled and proxy else tip
        )

    def _on_live_proxy_toggled(self, checked: bool) -> None:
        try:
            self._save_prefs({"use_live_proxy": bool(checked)})
        except (OSError, ValueError, TypeError) as exc:
            _LOG.debug("save use_live_proxy pref failed: %s", exc)
        self._sync_live_proxy_ui()
        self._update_left_strategy_summary()
        if _qt_valid(self._player) and hasattr(self._player, "set_live_proxy"):
            self._player.set_live_proxy(self._live_proxy_url())
        if self._channels and not self._closed:
            self._start_probe(force=True)

    def _on_audio_only_toggled(self, checked: bool) -> None:
        if self._auto_probe:
            try:
                self._save_prefs({"audio_only_mode": bool(checked)})
            except (OSError, ValueError, TypeError) as exc:
                _LOG.debug("save audio_only_mode pref failed: %s", exc)
        self._update_left_strategy_summary()
        self._sync_audio_only_surface()
        if checked:
            self._set_status("已隐藏画面，继续播放声音")
        else:
            self._set_status("已恢复画面")

    def _sync_audio_only_surface(self) -> None:
        if not hasattr(self, "_audio_only_card"):
            return
        audio_only = hasattr(self, "audio_only_check") and self.audio_only_check.isChecked()
        channel = self._current_channel
        if channel is not None and channel.source_type in {"hls", "stream"} and self._player is not None:
            if audio_only:
                self._audio_only_title.setText(f"正在收听 · {channel.name}")
                snap = self._get_epg_snapshot(channel)
                sub = snap.now_detail_text if snap.now_playing is not None else channel.notes
                self._audio_only_sub.setText(sub)
                self._audio_only_sub.setVisible(bool(sub))
                self.stage.setCurrentWidget(self._audio_only_card)
            else:
                self.stage.setCurrentWidget(self._player)
        elif not audio_only and self.stage.currentWidget() is self._audio_only_card:
            self.stage.setCurrentWidget(self.placeholder)

    def _ensure_player(self):
        if self._player is None:
            from .cinema_player import CinemaPlayerWidget

            self._player = CinemaPlayerWidget(self._host, self.stage, live_mode=True)
            self.stage.addWidget(self._player)
            self._connect_player()
        top_back = getattr(self._player, "top_back_btn", None)
        if top_back is not None:
            top_back.setVisible(bool(self._fullscreen))
        if hasattr(self._player, "set_live_proxy"):
            self._player.set_live_proxy(self._live_proxy_url())
        return self._player

    def _is_radio_channel(self, channel: LiveChannel | None) -> bool:
        if channel is None:
            return False
        if channel.source_type == "youtube_live":
            return False
        key = str(channel.key or "").lower()
        if key.startswith(("fl-radio-", "radio-")):
            return True
        if key.startswith(("fl-webcams-", "fl-tv-")):
            return False
        if self._catalog_mode == "radio":
            return True
        if str(channel.category or "") in {"电台", "广播", "广播电台"}:
            return True
        url_low = str(channel.url or "").lower().split("?", 1)[0]
        if url_low.endswith((".mp3", ".aac", ".aacp", ".ogg", ".oga", ".opus", ".flac", ".pls", ".xspf", ".asx")):
            return True
        return False

    def _cancel_yt_resolve(self) -> None:
        self._play_request_seq += 1
        self._is_resolving_youtube = False
        ev = self._yt_resolve_cancel
        self._yt_resolve_cancel = None
        if ev is not None:
            try:
                ev.set()
            except (AttributeError, RuntimeError) as exc:
                _LOG.debug("set yt resolve cancel event failed: %s", exc)
        for worker in list(self._yt_resolve_workers):
            disconnect_all(worker.done)
            worker.cancel()
            release(worker)
        self._yt_resolve_workers.clear()

    def _on_live_remux_started(self) -> None:
        if self._has_untried_backup_route():
            return
        now = monotonic()
        self._attempt_started_at = now
        self._watchdog_last_progress_at = now

    def play_channel(self, channel: LiveChannel, *, use_cache: bool = True) -> None:
        self._cancel_probe()
        self._cancel_yt_resolve()
        if channel.source_type == "youtube_live" or _is_youtube_url(channel.url):
            self._play_youtube_live_channel(channel, use_cache=use_cache)
            return
        self._play_channel(channel, reset_auto=True)

    def _canonical_history_channel(self, channel: LiveChannel | None) -> LiveChannel | None:
        if channel is None:
            return None
        orig = self._resolved_source_originals.get(channel.key, channel)
        anchor = self._failover_anchor_channel
        if (
            anchor is not None
            and orig.key != anchor.key
            and orig not in self._channels
            and anchor in self._channels
        ):
            return anchor
        return orig

    def _record_previous_channel_transition(
        self,
        previous_active: LiveChannel | None,
        next_channel: LiveChannel | None,
    ) -> None:
        prev = self._canonical_history_channel(previous_active)
        nxt = self._canonical_history_channel(next_channel)
        if prev is not None and nxt is not None and prev.key != nxt.key:
            self._previous_played_channel = prev

    def _play_youtube_live_channel(self, channel: LiveChannel, *, use_cache: bool = True) -> None:
        """Resolve YouTube webcam/TV live URLs to native HLS in background (100% pure-native)."""
        self._record_previous_channel_transition(self._current_channel, channel)
        self.stop_playback(keep_fullscreen=True, _switching=True)
        seq = self._play_request_seq
        cancel_ev = threading.Event()
        self._yt_resolve_cancel = cancel_ev
        self._is_resolving_youtube = True
        self._current_channel = channel
        self._resolved_source_originals[channel.key] = channel
        self._failure_message = ""
        self._media_info = ""
        self._play_started_at = monotonic()
        self._startup_latency = 0.0
        claim_media_focus("live", self.pause_if_playing)

        kind_label = "实景直播流" if str(channel.key or "").startswith("fl-webcams-") else "YouTube 直播流"
        self.stage.setCurrentWidget(self.placeholder)
        self._set_status(f"正在解析{kind_label}「{channel.name}」…")
        self._update_stage_panel()

        proxy_url = self._live_proxy_url()
        target_url = channel.url

        def _fn(stop):
            return _lazy_attr("resolve_youtube_live_hls")(
                target_url,
                proxy=proxy_url,
                timeout_sec=10.0,
                cancel=lambda: bool(cancel_ev.is_set() or stop()),
                use_cache=use_cache,
            )

        worker = FnWorker(_fn, abandon=True)
        self._yt_resolve_workers.append(worker)

        def _done(res, error, current=worker) -> None:
            release(current)
            if not _qt_valid(self):
                return
            if current in self._yt_resolve_workers:
                self._yt_resolve_workers.remove(current)
            if self._closed or seq != self._play_request_seq:
                return
            self._is_resolving_youtube = False
            if not error and res is not None and getattr(res, "ok", False) and getattr(res, "hls_url", ""):
                ua = (getattr(res, "headers", None) or {}).get("User-Agent", "") or channel.user_agent
                resolved_ch = replace(
                    channel,
                    url=str(res.hls_url),
                    source_type="hls",
                    user_agent=ua,
                )
                self._resolved_source_originals[channel.key] = channel
                self._play_channel(resolved_ch, reset_auto=True)
                return
            if not error and res is not None and getattr(res, "offline", False):
                self._failure_message = self._safe_text(
                    str(getattr(res, "error", "") or "该实景/直播当前未开播或已结束")
                )
                self.stage.setCurrentWidget(self.placeholder)
                self._set_status(f"「{channel.name}」{self._failure_message}，可换其他频道或点击重试。")
                self._update_stage_panel()
                return
            err_detail = str(error or getattr(res, "error", "") or "直播流原生解析失败，请稍后重试")
            self._failure_message = self._safe_text(err_detail)
            self.stage.setCurrentWidget(self.placeholder)
            self._set_status(f"「{channel.name}」解析失败：{self._failure_message}，可点击重试或检查网络代理。")
            self._update_stage_panel()

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        worker.start()

    @staticmethod
    def _is_playable_direct_spec(channel: LiveChannel) -> bool:
        if channel.auth_required or channel.premium or channel.availability in {"protected", "needs_auth"}:
            return False
        return channel.source_type in {"hls", "stream"} and bool(str(channel.url or "").strip())

    def _synthesize_backup_channel(
        self,
        anchor: LiveChannel,
        raw_entry: object,
        idx: int,
    ) -> LiveChannel | None:
        if isinstance(raw_entry, LiveChannel):
            return raw_entry if self._is_playable_direct_spec(raw_entry) else None
        bak_url = ""
        bak_key = ""
        bak_name = anchor.name
        lat_hint = 0
        if isinstance(raw_entry, str):
            bak_url = raw_entry.strip()
        elif isinstance(raw_entry, dict):
            bak_url = str(raw_entry.get("url") or "").strip()
            bak_key = str(raw_entry.get("key") or "").strip()
            bak_name = str(raw_entry.get("name") or anchor.name).strip() or anchor.name
            try:
                lat_hint = max(0, int(raw_entry.get("latency_ms") or 0))
            except (TypeError, ValueError):
                lat_hint = 0
        elif isinstance(raw_entry, (tuple, list)) and len(raw_entry) >= 2:
            s0 = str(raw_entry[0] or "").strip()
            s1 = str(raw_entry[1] or "").strip()
            if s0.lower().startswith(("http://", "https://")) and isinstance(raw_entry[1], (int, float)):
                bak_url = s0
                lat_hint = max(0, int(raw_entry[1]))
            elif len(raw_entry) >= 3 and str(raw_entry[2] or "").strip().lower().startswith(("http://", "https://")):
                bak_key = s0
                bak_name = s1 or anchor.name
                bak_url = str(raw_entry[2] or "").strip()
            elif s1.lower().startswith(("http://", "https://")):
                bak_key = s0 if not s0.startswith("线路") else ""
                bak_url = s1
        if not bak_url or bak_url == anchor.url:
            return None
        cache_key = (str(anchor.key), bak_url)
        cached = self._synthetic_backup_channels.get(cache_key)
        if cached is None:
            eff_key = bak_key or f"{anchor.key}#bak{idx}"
            if isinstance(anchor, LiveChannel):
                cached = replace(anchor, key=eff_key, name=bak_name, url=bak_url)
            else:
                cached = LiveChannel(
                    key=eff_key,
                    name=bak_name,
                    provider=str(getattr(anchor, "provider", "Public") or "Public"),
                    country=str(getattr(anchor, "country", "国际") or "国际"),
                    language=str(getattr(anchor, "language", "") or ""),
                    category=str(getattr(anchor, "category", "综合频道") or "综合频道"),
                    url=bak_url,
                    source_type=str(getattr(anchor, "source_type", "hls") or "hls"),
                    referrer=str(getattr(anchor, "referrer", "") or ""),
                    user_agent=str(getattr(anchor, "user_agent", "") or ""),
                )
            self._synthetic_backup_channels[cache_key] = cached
        if lat_hint > 0:
            self._backup_latency_hints[cached.key] = lat_hint
        return cached

    def _explicit_backup_channels(self, anchor: LiveChannel) -> list[LiveChannel]:
        out: list[LiveChannel] = []
        seen_urls: set[str] = {str(anchor.url or "").strip()}
        raw_items: list[object] = []
        for attr in ("backup_urls", "lines"):
            val = getattr(anchor, attr, None)
            if isinstance(val, (list, tuple)):
                raw_items.extend(val)
        for idx, entry in enumerate(raw_items, start=1):
            cand = self._synthesize_backup_channel(anchor, entry, idx)
            if cand is not None and cand.url not in seen_urls:
                seen_urls.add(cand.url)
                out.append(cand)
        return out

    def _station_candidates_for(self, anchor: LiveChannel) -> list[LiveChannel]:
        """Return ``[anchor, *backups]`` deduplicated by URL across explicit ``backup_urls``/``lines`` and group siblings."""
        candidates: list[LiveChannel] = [anchor]
        seen_urls: set[str] = {str(anchor.url or "").strip()}
        for cand in self._explicit_backup_channels(anchor):
            if cand.url not in seen_urls:
                seen_urls.add(cand.url)
                candidates.append(cand)
        if not self._channels:
            return candidates
        group = self._channel_group(anchor)
        if len(self._channels) >= 256:
            search_idx = self._ready_search_index()
            if search_idx is None:
                return candidates
            sibling_indices = search_idx.station_group_indices(
                group,
                self._channel_group,
                self._is_playable_direct_spec,
            )
            for idx in sibling_indices:
                ch = self._channels[idx]
                if ch.key != anchor.key and ch.url not in seen_urls:
                    seen_urls.add(ch.url)
                    candidates.append(ch)
            return candidates
        for ch in self._channels:
            if (
                ch.key != anchor.key
                and self._is_playable_direct_spec(ch)
                and self._channel_group(ch) == group
                and ch.url not in seen_urls
            ):
                seen_urls.add(ch.url)
                candidates.append(ch)
        return candidates

    def _backup_priority_sort_key(self, cand: LiveChannel, pool_index: int) -> tuple[int, int, int]:
        rec = self._active_health(cand)
        hint_lat = int(self._backup_latency_hints.get(cand.key, 0) or getattr(cand, "latency_ms", 0) or 0)
        rec_lat = int(rec.latency_ms or 0) if (rec is not None and rec.latency_ms > 0) else 0
        eff_lat = rec_lat if rec_lat > 0 else (hint_lat if hint_lat > 0 else 99_999)
        status = self._channel_status(cand)
        if status in {LiveHealthStatus.VERIFIED, LiveHealthStatus.REACHABLE} or eff_lat < 99_999:
            tier = 0
        elif status in {LiveHealthStatus.UNKNOWN, LiveHealthStatus.CHECKING}:
            tier = 1
        else:
            tier = 2
        return (tier, eff_lat, pool_index)

    def _is_playback_paused(self) -> bool:
        if self._is_paused or self._player is None:
            return True
        if bool(getattr(self._player, "_user_paused_or_stopped", False)):
            return True
        mp = getattr(self._player, "_mp", None)
        if mp is not None and hasattr(mp, "playbackState"):
            try:
                if getattr(mp.playbackState(), "name", "") == "PausedState":
                    return True
            except RuntimeError:
                return True
        if self._playback_confirmed:
            stalled_attr = bool(getattr(self._player, "stalled", False))
            if not stalled_attr:
                is_playing_fn = getattr(self._player, "is_playing", None)
                if callable(is_playing_fn):
                    try:
                        if not is_playing_fn():
                            return True
                    except RuntimeError:
                        return True
        return False

    def _arm_failover_watchdog(self) -> None:
        now = monotonic()
        self._attempt_started_at = now
        self._watchdog_last_progress_at = now
        self._watchdog_last_pos_ms = None
        self._playback_confirmed = False
        self._is_paused = False
        self._failover_watchdog.setInterval(self._compute_watchdog_interval_ms())
        if not self._closed:
            if self._page_hidden:
                self._resume_watchdog_on_show = True
            else:
                self._failover_watchdog.start()

    def _on_failover_watchdog_tick(self) -> None:
        if self._closed or self._page_hidden or self._station_all_failed or not self._is_current_playback():
            self._failover_watchdog.stop()
            return
        now = monotonic()
        if self._is_playback_paused():
            self._attempt_started_at = now
            self._watchdog_last_progress_at = now
            return
        player = self._player
        active_fn = getattr(player, "is_actively_loading_or_buffering", None)
        remuxing_with_backup = bool(getattr(player, "_remux_retried", False) and self._has_untried_backup_route())
        is_actively_loading = bool(callable(active_fn) and active_fn() and not remuxing_with_backup)
        if not self._playback_confirmed:
            # Dead/unresponsive sources and test doubles time out strictly at _failover_timeout_sec (3.5s);
            # live streams actively receiving HTTP 200 / buffering bytes or remuxing receive grace up to 10s.
            eff_startup_timeout = (
                max(self._failover_timeout_sec, 10.0)
                if is_actively_loading
                else self._failover_timeout_sec
            )
            if (now - self._attempt_started_at) >= eff_startup_timeout:
                self._handle_stream_failure("主源连接超时", is_timeout=True)
            return
        stalled_flag = bool(
            getattr(player, "stalled", False)
            or (callable(getattr(player, "is_stream_stalled", None)) and player.is_stream_stalled())
        )
        pos_fn = getattr(player, "current_position_ms", None)
        has_pos_probe = callable(pos_fn)
        if has_pos_probe and not stalled_flag:
            try:
                cur_pos = int(pos_fn())
            except (RuntimeError, TypeError, ValueError) as exc:
                _LOG.debug("read player position failed: %s", exc)
                cur_pos = -1
            if self._watchdog_last_pos_ms is None or cur_pos != self._watchdog_last_pos_ms:
                self._watchdog_last_pos_ms = cur_pos
                self._watchdog_last_progress_at = now
                return
        if stalled_flag or has_pos_probe:
            eff_mid_timeout = (
                max(self._failover_timeout_sec, 12.0)
                if (not stalled_flag and is_actively_loading)
                else self._failover_timeout_sec
            )
            if (now - self._watchdog_last_progress_at) >= eff_mid_timeout:
                self._handle_stream_failure("主源连接超时", is_timeout=True)

    def _play_channel(self, channel: LiveChannel, *, reset_auto: bool) -> None:
        if channel.auth_required or channel.premium or channel.availability in {"protected", "needs_auth"}:
            self._set_status(f"「{channel.name}」需要登录、合约或付费授权，无法直接播放。")
            return
        if channel.source_type not in {"hls", "stream"} or not channel.url:
            self._set_status("该来源不提供公开可播放直播流。")
            return
        if reset_auto:
            self._cancel_probe()
            self._auto_switch_hops = 0
            self._tried_keys_in_chain.clear()
            self._tried_urls_in_chain.clear()
            self._failover_anchor_channel = channel
            all_cands = self._station_candidates_for(channel)
            self._station_backup_pool = [c for c in all_cands[1:] if self._is_playable_direct_spec(c)]
            self._station_total_backups = len(self._station_backup_pool)
            self._station_backup_step = 0
            self._station_all_failed = False
            self._in_auto_failover_switch = False
            self._hide_failover_banner()
        self._tried_keys_in_chain.add(channel.key)
        self._tried_urls_in_chain.add(channel.url)
        if self._auto_probe and channel.key:
            try:
                self._save_prefs({"last_channel_key": str(channel.key)})
            except (OSError, ValueError, TypeError) as exc:
                _LOG.debug("save last_channel_key pref failed: %s", exc)
        previous_active = self._current_channel
        if reset_auto:
            self._record_previous_channel_transition(previous_active, channel)
        preserve_notice = self._in_auto_failover_switch
        self.stop_playback(keep_fullscreen=True, _switching=True)
        self._current_channel = channel
        self._failure_message = ""
        self._media_info = ""
        self._play_started_at = monotonic()
        self._startup_latency = 0.0
        player = self._ensure_player()
        if hasattr(player, "set_live_mode"):
            player.set_live_mode(True)
        if hasattr(player, "set_live_channel"):
            player.set_live_channel(channel.name)
        if hasattr(player, "set_live_audio_stage"):
            is_radio = self._is_radio_channel(channel)
            radio_sub = " · ".join(p for p in (channel.country, channel.category, channel.provider) if p)
            player.set_live_audio_stage(is_radio, subtitle=radio_sub if is_radio else "")
        if hasattr(player, "set_live_lines"):
            anchor = self._failover_anchor_channel or channel
            same_station = self._station_candidates_for(anchor)
            player.set_live_lines(
                [(ch.key, f"线路{i + 1}") for i, ch in enumerate(same_station)],
                active_key=channel.key,
            )
        episode = PlayEpisode(name="直播", url=channel.url, index=0)
        route = PlayRoute(name=channel.provider, source_id="live", source_name=channel.provider, episodes=(episode,))
        item = CinemaItem(
            key=make_item_key(channel.name, channel.country, channel.url),
            title=channel.name,
            source_id="live",
            source_name=channel.provider,
            routes=(route,),
        )
        headers = {}
        if channel.referrer:
            headers["Referer"] = channel.referrer
        if channel.user_agent:
            headers["User-Agent"] = channel.user_agent
        if hasattr(self, "audio_only_check") and self.audio_only_check.isChecked() and hasattr(self, "_audio_only_card"):
            self._sync_audio_only_surface()
        else:
            self.stage.setCurrentWidget(player)
        started = player.play_episode(item, route, episode, headers=headers)
        self._in_auto_failover_switch = False
        if not preserve_notice or not started:
            self._set_status(
                f"正在连接「{channel.name}」…" if started else f"无法启动「{channel.name}」播放。"
            )
        if started:
            self._record_recent_channel(channel)
            self._arm_failover_watchdog()
            self._hook_player_media_state()
            self._prewarm_top_backup(channel)
            claim_media_focus("live", self.pause_if_playing)
            if self.is_recent_filter_active():
                self._apply_filters(preserve_scroll=True, preserve_order=False)
            try:
                win = self.window()
            except RuntimeError:
                win = None
            pip = getattr(win, "_pip_window", None) if (win is not None and win is not self) else None
            if pip is not None and getattr(pip, "is_active", False) and getattr(pip, "owner_workspace", "") == "live":
                fn = getattr(pip, "set_title", None) or getattr(pip, "update_title", None)
                if callable(fn):
                    fn(channel.name)
            if hasattr(player, "is_dlna_casting") and player.is_dlna_casting():
                player.push_current_to_dlna(channel.url, channel.name)
        else:
            self._on_playback_failed("播放器无法启动")
        self._update_stage_panel()

    def _on_player_generation_changed(self, generation: int) -> None:
        self._player_generation = int(generation)
        if not getattr(self, "_closed", False):
            QTimer.singleShot(0, self, self._hook_player_media_state)

    def _is_current_playback(self, generation: int | None = None) -> bool:
        channel = self._current_channel
        if channel is None or self._player is None:
            return False
        cur_w = self.stage.currentWidget()
        if cur_w is not self._player and (not hasattr(self, "_audio_only_card") or cur_w is not self._audio_only_card):
            return False
        if channel.source_type not in {"hls", "stream"}:
            return False
        return generation is None or int(generation) == self._player_generation

    def _on_live_playback_started(self, generation: int) -> None:
        if self._is_current_playback(generation):
            self._on_playback_started()

    def _on_live_playback_failed(self, generation: int, message: str) -> None:
        if self._is_current_playback(generation):
            self._on_playback_failed(message)

    def _on_live_media_info_changed(self, generation: int, text: str) -> None:
        if self._is_current_playback(generation):
            self._on_media_info_changed(text)

    def prewarm_channel(self, channel: LiveChannel | None) -> str:
        # Only prewarm HLS (.m3u8) TV streams — never open infinite Icecast/MP3 radio streams on hover!
        if (
            channel is None
            or self._closed
            or channel.source_type != "hls"
            or self._is_radio_channel(channel)
            or channel.auth_required
            or channel.premium
            or channel.availability in {"protected", "needs_auth"}
            or not channel.url
        ):
            return ""
        player = self._player
        if player is None or not hasattr(player, "prewarm_live_channel"):
            return ""
        headers: dict[str, str] = {}
        if channel.referrer:
            headers["Referer"] = channel.referrer
        if channel.user_agent:
            headers["User-Agent"] = channel.user_agent
        try:
            result = player.prewarm_live_channel(channel.url, headers=headers)
            return str(result or "")
        except (RuntimeError, OSError, ValueError, TypeError) as exc:
            _LOG.debug("prewarm live channel failed: %s", exc)
            return ""

    def _prewarm_top_backup(self, current: LiveChannel | None = None) -> str:
        """Proactively prewarm the highest-priority untried backup route so failover lands in <1.5s."""
        if self._closed or self._page_hidden or not self._station_backup_pool:
            return ""
        cur_key = current.key if current is not None else ""
        cur_url = current.url if current is not None else ""
        untried_indexed = [
            (idx, cand)
            for idx, cand in enumerate(self._station_backup_pool)
            if cand.key != cur_key
            and cand.url != cur_url
            and cand.key not in self._tried_keys_in_chain
            and cand.url not in self._tried_urls_in_chain
            and self._channel_status(cand) not in {
                LiveHealthStatus.FAILED,
                LiveHealthStatus.RESTRICTED,
                LiveHealthStatus.AUTH_REQUIRED,
            }
        ]
        if not untried_indexed:
            return ""
        untried_indexed.sort(key=lambda pair: self._backup_priority_sort_key(pair[1], pair[0]))
        return self.prewarm_channel(untried_indexed[0][1])

    def _schedule_prewarm(self, channel: LiveChannel | None) -> None:
        if self._closed or self._page_hidden or channel is None:
            return
        if channel is self._current_channel:
            self._hover_prewarm_target = None
            self._hover_prewarm_timer.stop()
            return
        self._hover_prewarm_target = channel
        self._hover_prewarm_timer.start()

    def _on_channel_hovered(self, channel: LiveChannel | None) -> None:
        self._schedule_prewarm(channel)

    def _fire_hover_prewarm(self) -> None:
        target = self._hover_prewarm_target
        self._hover_prewarm_target = None
        if self._closed or self._page_hidden:
            return
        if target is not None and target is not self._current_channel:
            self.prewarm_channel(target)

    def _on_channel_focused(self, channel: LiveChannel | None) -> None:
        if self._closed or channel is None:
            return
        self._focused_channel = channel
        if self._current_channel is None:
            self._update_epg_and_detail_cards()
        if not self._page_hidden and channel is not self._current_channel:
            self._schedule_prewarm(channel)

    def _collect_live_player_metrics(self) -> tuple[str, str, int]:
        res = ""
        codec = ""
        bitrate_bps = 0
        player = self._player
        if _qt_valid(player) and hasattr(player, "current_stream_metrics"):
            try:
                metrics = player.current_stream_metrics() or {}
                res = str(metrics.get("resolution") or metrics.get("resolution_label") or "").strip()
                codec = _normalize_codec_label(str(metrics.get("codec") or ""))
                bitrate_bps = int(
                    metrics.get("bitrate_bps")
                    or metrics.get("selected_bandwidth_bps")
                    or metrics.get("measured_bitrate_bps")
                    or 0
                )
            except (RuntimeError, AttributeError, TypeError, ValueError) as exc:
                _LOG.debug("collect live player metrics failed: %s", exc)
        if not res or not codec:
            parsed_res, parsed_codec = _parse_clean_res_codec(self._media_info)
            if not res and parsed_res:
                res = parsed_res
            if not codec and parsed_codec:
                codec = parsed_codec
        return res, codec, bitrate_bps

    def _sync_live_metrics_to_health(self, channel: LiveChannel, *, refresh_list: bool = False) -> None:
        res, codec, bitrate_bps = self._collect_live_player_metrics()
        if not res and not codec and bitrate_bps <= 0:
            return
        previous = self._health(channel)
        if previous is None or previous.checked_at <= 0:
            return
        new_res = res or previous.resolution
        new_codec = codec or previous.codec
        new_bitrate = bitrate_bps if bitrate_bps > 0 else previous.bitrate
        if new_res == previous.resolution and new_codec == previous.codec and new_bitrate == previous.bitrate:
            return
        res_changed = _normalize_res_label(new_res) != _normalize_res_label(previous.resolution)
        self.health_store.update(
            replace(previous, resolution=new_res, codec=new_codec, bitrate=new_bitrate)
        )
        if refresh_list and res_changed:
            self._apply_filters(preserve_scroll=True, preserve_order=True)

    @staticmethod
    def _migrate_legacy_channel_snapshot(raw: object) -> tuple[dict | None, bool]:
        if not isinstance(raw, dict) or not raw.get("key") or not raw.get("name"):
            return None, False
        migrated = dict(raw)
        src_type = str(migrated.get("source_type") or "").strip().lower()
        url = str(migrated.get("url") or "").strip()
        if src_type not in {"hls", "stream", "youtube_live"}:
            if _is_youtube_url(url):
                migrated["source_type"] = "youtube_live"
                return migrated, True
            return None, True
        return migrated, False

    def _hydrate_last_watched_from_prefs(self, prefs: dict | None = None) -> None:
        data = prefs if isinstance(prefs, dict) else self._load_prefs()
        self._last_watched_hydrated = True
        raw = data.get("last_watched_channel")
        migrated, changed = self._migrate_legacy_channel_snapshot(raw)
        if changed:
            try:
                self._save_prefs({"last_watched_channel": migrated})
            except (OSError, ValueError, TypeError) as exc:
                _LOG.debug("migrate last_watched_channel pref failed: %s", exc)
        if migrated is None:
            self._last_watched_snapshot = None
            return
        self._last_watched_snapshot = migrated
        if self._last_watched_channel is None:
            try:
                self._last_watched_channel = LiveChannel.from_dict(migrated)
            except (TypeError, ValueError, KeyError) as exc:
                _LOG.debug("hydrate last_watched_channel failed: %s", exc)
                self._last_watched_channel = None

    def _record_last_watched_snapshot(self, channel: LiveChannel, watched_at: float) -> dict:
        persist_ch = self._resolved_source_originals.get(channel.key, channel)
        anchor = self._failover_anchor_channel
        rec_key = anchor.key if (anchor is not None and anchor in self._channels and persist_ch not in self._channels) else persist_ch.key
        safe_url = ""
        try:
            safe_url = _live_catalog_mod.validate_public_http_url(persist_ch.url, resolve_dns=False)
        except (ValueError, TypeError, _live_catalog_mod.PublicHTTPURLError) as exc:
            _LOG.debug("validate last_watched url failed: %s", exc)
            safe_url = ""
        snapshot = {
            "key": str(rec_key),
            "active_line_key": str(persist_ch.key),
            "name": str(persist_ch.name),
            "provider": str(persist_ch.provider),
            "country": str(persist_ch.country),
            "language": str(persist_ch.language),
            "category": str(persist_ch.category),
            "url": safe_url,
            "source_type": str(persist_ch.source_type),
            "logo": str(persist_ch.logo or ""),
            "group": str(persist_ch.group or ""),
            "tvg_id": str(persist_ch.tvg_id or ""),
            "source_key": str(self._active_source_key or ""),
            "watched_at": float(watched_at),
        }
        self._last_watched_channel = persist_ch
        self._last_watched_snapshot = dict(snapshot)
        try:
            self._save_prefs({
                "last_channel_key": str(rec_key),
                "last_watched_channel": snapshot,
            })
        except (OSError, ValueError, TypeError) as exc:
            _LOG.debug("save last_watched_channel pref failed: %s", exc)
        return dict(snapshot)

    def last_watched_channel_snapshot(self) -> dict | None:
        """Return a copy of the most recently confirmed watched channel snapshot (for cross-workspace resume)."""
        if self._last_watched_snapshot is None and not self._last_watched_hydrated:
            self._hydrate_last_watched_from_prefs(self._cached_init_prefs)
        return dict(self._last_watched_snapshot) if self._last_watched_snapshot is not None else None

    def last_watched_channel(self) -> LiveChannel | None:
        """Resolve the most recently watched LiveChannel from loaded catalog or persisted snapshot."""
        snap = self.last_watched_channel_snapshot()
        if snap is not None:
            want_keys = (str(snap.get("active_line_key") or ""), str(snap.get("key") or ""))
            for wk in want_keys:
                if wk:
                    found = next((ch for ch in self._channels if ch.key == wk), None)
                    if found is not None:
                        return found
        if self._last_watched_channel is not None:
            return self._last_watched_channel
        if snap is not None and snap.get("url"):
            try:
                return LiveChannel.from_dict(snap)
            except (TypeError, ValueError, KeyError) as exc:
                _LOG.debug("reconstruct last_watched_channel failed: %s", exc)
                return None
        return None

    def restore_last_watched_channel(self, *, auto_play: bool = False) -> LiveChannel | None:
        """Highlight or immediately resume the last successfully watched channel across workspace switches."""
        target = self.last_watched_channel()
        if target is None:
            return None
        snap = self._last_watched_snapshot or {}
        vis_key = str(snap.get("key") or target.key)
        for idx, ch in enumerate(self._visible_channels):
            if ch.key in (target.key, vis_key):
                self._focused_channel = ch
                if not self._is_browsing_channel_list():
                    self.channel_list.setCurrentRow(idx)
                break
        else:
            self._focused_channel = target
        self._update_stage_panel()
        if auto_play:
            self.play_channel(target)
        return target

    def _on_playback_started(self) -> None:
        if not self._is_current_playback():
            return
        channel = self._current_channel
        if channel is None:
            return
        self._playback_confirmed = True
        self._is_paused = False
        now_mono = monotonic()
        self._attempt_started_at = now_mono
        self._watchdog_last_progress_at = now_mono
        claim_media_focus("live", self.pause_if_playing)
        now = self._now()
        previous = self._health(channel)
        live_res, live_codec, live_bitrate = self._collect_live_player_metrics()
        values = {
            "latency_ms": previous.latency_ms if previous is not None else 0,
            "tested_at": previous.tested_at if previous is not None else 0.0,
            "fail_count": 0,
            "last_error": "",
            "resolution": live_res or (previous.resolution if previous is not None else ""),
            "codec": live_codec or (previous.codec if previous is not None else ""),
            "bitrate": live_bitrate or (previous.bitrate if previous is not None else 0),
        }
        self.health_store.update(LiveHealth(
            key=channel.key, status=LiveHealthStatus.VERIFIED, checked_at=now,
            expires_at=now + 600, verified_at=now, **values,
        ))
        self._record_last_watched_snapshot(channel, now)
        self._record_recent_channel(channel)
        self._failure_message = ""
        self._startup_latency = now_mono - self._play_started_at if self._play_started_at else 0.0
        self._apply_filters(preserve_scroll=True, preserve_order=True)
        if self._station_backup_step == 0:
            self._set_status(f"已开始播放「{channel.name}」 · 起播 {self._startup_latency:.1f} 秒")
        # Auto-prewarm 1) first same-station backup and 2) next visible direct channel
        anchor = self._failover_anchor_channel or channel
        backup = next(
            (
                ch for ch in self._station_candidates_for(anchor)
                if ch.key != channel.key
                and ch.url != channel.url
                and self._is_playable_direct_spec(ch)
                and self._channel_status(ch) not in {
                    LiveHealthStatus.FAILED,
                    LiveHealthStatus.RESTRICTED,
                    LiveHealthStatus.AUTH_REQUIRED,
                }
            ),
            None,
        )
        if backup is not None:
            self.prewarm_channel(backup)
        visible = self._visible_channels
        if visible:
            start = (visible.index(channel) + 1) if channel in visible else 0
            for offset in range(len(visible)):
                cand = visible[(start + offset) % len(visible)]
                if (
                    cand.key != channel.key
                    and (backup is None or cand.key != backup.key)
                    and cand.source_type in {"hls", "stream"}
                ):
                    self.prewarm_channel(cand)
                    break

    def _on_media_info_changed(self, text: str) -> None:
        if not self._is_current_playback():
            return
        self._media_info = self._safe_text(text)
        if self._current_channel is not None:
            self._sync_live_metrics_to_health(self._current_channel, refresh_list=True)
        self._update_stage_panel()

    def _on_playback_failed(self, message: str) -> None:
        raw_msg = str(message or "").strip()
        low_msg = raw_msg.lower()
        is_timeout = ("超时" in raw_msg) or ("timeout" in low_msg) or ("timed out" in low_msg)
        self._handle_stream_failure(raw_msg, is_timeout=is_timeout)

    def _handle_stream_failure(self, message: str, *, is_timeout: bool = False) -> None:
        if not self._is_current_playback():
            return
        channel = self._current_channel
        if channel is None:
            self._failover_watchdog.stop()
            self._set_status(f"播放失败：{self._safe_text(message)}。")
            return
        raw_message = str(message or "").strip()
        status, reason = _lazy_attr("classify_live_failure")(error=raw_message)
        if reason == "频道连接失败" and raw_message in {"播放器无法启动", "直播流已结束", "当前频道地址不受支持", "主源连接超时"}:
            clean_msg = raw_message
        else:
            clean_msg = reason or raw_message
        if status not in {LiveHealthStatus.RESTRICTED, LiveHealthStatus.AUTH_REQUIRED}:
            status = LiveHealthStatus.FAILED
        now = self._now()
        previous = self._health(channel)
        prev_fails = previous.fail_count if (previous is not None and not previous.is_expired(now)) else 0
        cooldown = 12 * 60 * 60 if status in {LiveHealthStatus.RESTRICTED, LiveHealthStatus.AUTH_REQUIRED} else 30 * 60
        record = replace(
            previous,
            status=status,
            checked_at=now,
            expires_at=now + cooldown,
            last_error=self._safe_text(clean_msg),
            fail_count=prev_fails + 1,
        ) if previous is not None else LiveHealth(
            key=channel.key, status=status, checked_at=now, expires_at=now + cooldown,
            last_error=self._safe_text(clean_msg), fail_count=1,
        )
        self.health_store.update(record)
        self._failure_message = self._safe_text(clean_msg)
        self._tried_keys_in_chain.add(channel.key)
        self._tried_urls_in_chain.add(channel.url)
        self._apply_filters(preserve_scroll=True, preserve_order=True)

        # Multi-source station rotation: latency-first across backup_urls / lines / same-station lines
        if not self._is_paused and self._station_total_backups > 0:
            if self.auto_failover_check.isChecked() and self._station_backup_step < min(
                MAX_STATION_BACKUP_HOPS, self._station_total_backups
            ):
                untried_indexed = [
                    (idx, cand)
                    for idx, cand in enumerate(self._station_backup_pool)
                    if cand.key not in self._tried_keys_in_chain
                    and cand.url not in self._tried_urls_in_chain
                    and self._channel_status(cand) not in {
                        LiveHealthStatus.FAILED,
                        LiveHealthStatus.RESTRICTED,
                        LiveHealthStatus.AUTH_REQUIRED,
                    }
                ]
                if untried_indexed:
                    untried_indexed.sort(key=lambda pair: self._backup_priority_sort_key(pair[1], pair[0]))
                    next_backup = untried_indexed[0][1]
                    self._station_backup_step += 1
                    self._auto_switch_hops += 1
                    self._tried_keys_in_chain.add(next_backup.key)
                    self._tried_urls_in_chain.add(next_backup.url)
                    notice = (
                        f"主源连接超时，已自动切换至备用源 {self._station_backup_step}/{self._station_total_backups}"
                        if is_timeout
                        else f"主源连接超时，已自动切换至备用源 {self._station_backup_step}/{self._station_total_backups}"
                        if "超时" in clean_msg
                        else f"主源连接异常，已自动切换至备用源 {self._station_backup_step}/{self._station_total_backups}"
                    )
                    self._show_failover_banner(notice, all_failed=False)
                    self._set_status(notice)
                    self._in_auto_failover_switch = True
                    self._play_channel(next_backup, reset_auto=False)
                    return

            # All backup streams for this channel failed: stop deterministically (zero infinite retry loop)
            self._station_all_failed = True
            self._failover_watchdog.stop()
            if self._player is not None:
                try:
                    self._player.stop_playback(keep_fullscreen=self._fullscreen)
                except TypeError:
                    self._player.stop_playback()
            self._player_generation = -1
            if not self._fullscreen and self.stage.currentWidget() is not self.placeholder:
                self.stage.setCurrentWidget(self.placeholder)
            exhausted_msg = (
                f"全部备用源（{self._station_total_backups}/{self._station_total_backups}）"
                f"均连接失败，已停止自动重试，请点击重新测速。"
            )
            self._show_failover_banner(exhausted_msg, all_failed=True)
            self._set_status(exhausted_msg)
            self._update_stage_panel()
            return

        # Single-source channel fallback (preserves cross-channel alternative behavior)
        if self.auto_failover_check.isChecked() and self._auto_switch_hops < MAX_AUTO_SWITCH_HOPS:
            alternative = self._find_alternative(channel)
            if alternative is not None:
                self._auto_switch_hops += 1
                self._tried_keys_in_chain.add(alternative.key)
                self._tried_urls_in_chain.add(alternative.url)
                self._set_status(
                    f"「{channel.name}」播放失败，正在自动换源"
                    f"（{self._auto_switch_hops}/{MAX_AUTO_SWITCH_HOPS}）「{alternative.name}」…"
                )
                self._play_channel(alternative, reset_auto=False)
                return
        self._failover_watchdog.stop()
        self._show_failover_banner(f"播放失败：{self._safe_text(clean_msg)}，可重新测速或换源。", all_failed=True)
        self._set_status(f"播放失败：{self._safe_text(clean_msg)}，可重试或换源。")

    def reprobe_and_recover_station(self) -> None:
        """Reset failure cooldown on the exhausted station's lines and trigger a fresh probe."""
        anchor = self._failover_anchor_channel or self._current_channel or self._last_watched_channel
        self._hide_failover_banner()
        self._station_all_failed = False
        if anchor is not None:
            cands = self._station_candidates_for(anchor)
            now = self._now()
            reset_records = [
                LiveHealth(key=c.key, status=LiveHealthStatus.UNKNOWN, checked_at=0.0, expires_at=0.0, tested_at=0.0)
                for c in cands
            ]
            if hasattr(self.health_store, "update_many"):
                self.health_store.update_many(reset_records)
            else:
                for rec in reset_records:
                    self.health_store.update(rec)
            _ = now
        self.reprobe_channels()

    @staticmethod
    def _channel_group(channel: LiveChannel) -> tuple[str, str]:
        cleaned = _CHANNEL_SUFFIX_RE.sub("", channel.name or "")
        name = re.sub(r"\s+", "", cleaned).casefold()
        return name, channel.country.casefold()

    def _find_alternative(self, failed: LiveChannel) -> LiveChannel | None:
        failed_group = self._channel_group(failed)

        def _eligible_direct(channel: LiveChannel) -> bool:
            if (
                channel.key == failed.key
                or channel.key in self._tried_keys_in_chain
                or channel.url == failed.url
                or channel.url in self._tried_urls_in_chain
                or channel.auth_required
                or channel.premium
            ):
                return False
            if channel.availability in {"protected", "needs_auth"} or channel.source_type not in {"hls", "stream"}:
                return False
            return bool(channel.url)

        # Priority 1: same-station available (VERIFIED / REACHABLE)
        for channel in self._channels:
            if (
                _eligible_direct(channel)
                and channel.url != failed.url
                and self._channel_group(channel) == failed_group
                and self._is_available(channel)
            ):
                return channel
        # Priority 2: same-station UNKNOWN (not failed/restricted/auth_required/unstable)
        for channel in self._channels:
            if (
                _eligible_direct(channel)
                and channel.url != failed.url
                and self._channel_group(channel) == failed_group
                and self._channel_status(channel) == LiveHealthStatus.UNKNOWN
            ):
                return channel
        # Priority 3: same-country available
        for channel in self._channels:
            if (
                _eligible_direct(channel)
                and channel.country == failed.country
                and self._is_available(channel)
            ):
                return channel
        # Priority 4: same-category available
        for channel in self._channels:
            if (
                _eligible_direct(channel)
                and channel.category == failed.category
                and self._is_available(channel)
            ):
                return channel
        # Priority 5: any verified/reachable channel
        for channel in self._channels:
            if _eligible_direct(channel) and self._is_available(channel):
                return channel
        return None

    def play_first_available(self) -> None:
        channel = next(
            (
                item for item in self._visible_channels
                if item.source_type in {"hls", "stream", "youtube_live"} and self._is_available(item)
            ),
            None,
        )
        if channel is None:
            self._set_status("暂无已确认可用的频道，可测速或选择频道试播。")
            return
        self.play_channel(channel)
        self.scroll_to_current_channel()

    def play_next_available(self) -> None:
        if self._current_channel is not None:
            same_station = next(
                (
                    item for item in self._channels
                    if item is not self._current_channel
                    and item.url != self._current_channel.url
                    and item.source_type in {"hls", "stream"}
                    and self._channel_group(item) == self._channel_group(self._current_channel)
                    and self._channel_status(item) not in {LiveHealthStatus.FAILED, LiveHealthStatus.RESTRICTED}
                ),
                None,
            )
            if same_station is not None:
                self.play_channel(same_station)
                self.scroll_to_current_channel()
                return
        channel = self._next_available(self._current_channel)
        if channel is None:
            self._set_status("没有更多已确认可用的频道。")
            return
        self.play_channel(channel)
        self.scroll_to_current_channel()

    def _next_available(self, current: LiveChannel | None) -> LiveChannel | None:
        channels = self._channels
        start = channels.index(current) + 1 if current in channels else 0
        for offset in range(len(channels)):
            channel = channels[(start + offset) % len(channels)]
            if (
                channel is not current
                and channel.source_type in {"hls", "stream", "youtube_live"}
                and self._is_available(channel)
            ):
                return channel
        return None

    def play_previous_channel(self) -> None:
        channels = self._visible_channels
        if not channels:
            return
        start = channels.index(self._current_channel) - 1 if self._current_channel in channels else len(channels) - 1
        for offset in range(len(channels)):
            channel = channels[(start - offset) % len(channels)]
            if channel is not self._current_channel:
                self.play_channel(channel)
                self.scroll_to_current_channel()
                return

    def play_next_channel(self) -> None:
        channels = self._visible_channels
        if not channels:
            return
        start = channels.index(self._current_channel) + 1 if self._current_channel in channels else 0
        target = channels[start % len(channels)]
        if target is self._current_channel:
            return
        self.play_channel(target)
        self.scroll_to_current_channel()

    def _play_channel_by_key(self, key: str) -> None:
        target = next((ch for ch in self._channels if ch.key == key), None)
        if target is None:
            anchor = self._failover_anchor_channel or self._current_channel
            if anchor is not None:
                target = next((ch for ch in self._station_candidates_for(anchor) if ch.key == key), None)
        if target is not None:
            self.play_channel(target)

    def _place_stage_osd(self) -> None:
        osd = self.__dict__.get("_stage_osd")
        if not _qt_valid(osd):
            return
        osd.adjustSize()
        w = max(140, osd.width())
        h = max(34, osd.height())
        local_x = max(12, (self.stage.width() - w) // 2)
        local_y = 54 if self._fullscreen else 18
        fs_epg_bar = self.__dict__.get("_fs_epg_bar")
        if self._fullscreen and _qt_valid(fs_epg_bar) and fs_epg_bar.isVisible():
            bar_bottom = self.stage.mapFromGlobal(
                QPoint(fs_epg_bar.x(), fs_epg_bar.y() + fs_epg_bar.height())
            ).y()
            local_y = max(local_y, bar_bottom + 8)
        gpos = self.stage.mapToGlobal(QPoint(local_x, local_y))
        osd.setGeometry(gpos.x(), gpos.y(), w, h)

    def _hide_stage_osd(self, gen: int | None = None) -> None:
        if gen is not None and gen != self._stage_osd_gen:
            return
        osd = self.__dict__.get("_stage_osd")
        if _qt_valid(osd):
            osd.hide()

    def _show_stage_osd(self, text: str, *, duration_ms: int = 1800) -> None:
        clean = self._safe_text(text, limit=120)
        if not clean or self._closed:
            return
        self._last_stage_osd_text = clean
        self._stage_osd_gen += 1
        gen = self._stage_osd_gen
        osd = self._ensure_stage_osd()
        if _qt_valid(osd):
            osd.setText(clean)
            if not self._page_hidden and self.isVisible() and not self._is_window_minimized():
                self._place_stage_osd()
                osd.show()
                osd.raise_()
                if duration_ms > 0:
                    QTimer.singleShot(duration_ms, self, lambda g=gen: self._hide_stage_osd(g))

    def recall_previous_channel(self) -> bool:
        """Ping-pong recall between the current channel and _previous_played_channel ('回看上一台')."""
        prev = self._previous_played_channel
        if prev is None or (self._current_channel is not None and prev.key == self._current_channel.key):
            self._set_status("暂无可回看的上一台记录。")
            return False
        osd_text = f"回看上一台：{prev.name}"
        self.play_channel(prev)
        self.scroll_to_current_channel()
        self._set_status(osd_text)
        self._show_stage_osd(osd_text, duration_ms=1800)
        self._sync_stage_control_bar()
        return True

    def jump_to_channel_number(self, number: int) -> bool:
        """Jump to 1-based channel number in the visible (filtered) channel list."""
        channels = self._visible_channels
        idx = int(number) - 1
        if 0 <= idx < len(channels):
            target = channels[idx]
            self.play_channel(target)
            self.scroll_to_current_channel()
            self._set_status(f"数字选台 {int(number):03d} · 「{target.name}」")
            return True
        self._set_status(f"未找到 {int(number):03d} 号频道（当前共 {len(channels)} 台）。")
        return False

    def _place_keypad_osd(self) -> None:
        osd = self.__dict__.get("_keypad_osd")
        if not _qt_valid(osd):
            return
        osd.adjustSize()
        w = max(86, osd.width())
        h = max(44, osd.height())
        local_x = max(12, self.stage.width() - w - 18)
        gpos = self.stage.mapToGlobal(QPoint(local_x, 16))
        osd.setGeometry(gpos.x(), gpos.y(), w, h)

    def _commit_keypad_jump(self) -> None:
        buf = self._keypad_buffer
        self._keypad_buffer = ""
        self._keypad_timer.stop()
        osd = self.__dict__.get("_keypad_osd")
        if _qt_valid(osd):
            osd.hide()
        if self._closed or self._page_hidden:
            return
        if buf.isdigit():
            self.jump_to_channel_number(int(buf))

    @staticmethod
    def _is_text_input_focused() -> bool:
        w = QApplication.focusWidget()
        return isinstance(w, (QLineEdit, QTextEdit, QPlainTextEdit))

    def _can_escape_stop_playback(self) -> bool:
        if self._fullscreen or self._closed:
            return False
        if QApplication.activePopupWidget() is not None:
            return False
        fs_drawer = self.__dict__.get("_fs_drawer")
        if _qt_valid(fs_drawer) and fs_drawer.isVisible():
            return False
        if self._is_text_input_focused():
            return False
        try:
            win = self.window()
        except RuntimeError:
            win = None
        if win is not None and win is not self:
            for attr in ("_quick_help", "_cmd_palette", "_workspace_popover", "popover", "drawer", "_db_portal"):
                ov = getattr(win, attr, None)
                if ov is not None:
                    try:
                        if ov.isVisible():
                            return False
                    except RuntimeError:
                        pass
        if self._current_channel is not None:
            return True
        player = self._player
        if player is not None and callable(getattr(player, "is_playing", None)):
            try:
                if player.is_playing():
                    return True
            except RuntimeError:
                pass
        return self.stage.currentWidget() is not self.placeholder

    def event(self, ev) -> bool:  # noqa: N802
        if ev is not None and ev.type() == QEvent.ShortcutOverride:
            mods = ev.modifiers()
            if not (mods & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)):
                key = ev.key()
                fs_drawer = self.__dict__.get("_fs_drawer")
                if key == Qt.Key_Escape and (
                    (_qt_valid(fs_drawer) and fs_drawer.isVisible())
                    or bool(self._keypad_buffer)
                    or self._can_escape_stop_playback()
                ):
                    ev.accept()
                    return True
                if (
                    key == Qt.Key_Backspace
                    and not self._is_text_input_focused()
                    and (bool(self._keypad_buffer) or self._previous_played_channel is not None)
                ):
                    ev.accept()
                    return True
        return super().event(ev)

    def _handle_keypad_key(self, event, *, allow_channel_nav: bool = True) -> bool:
        if self._closed or self._page_hidden:
            return False
        key = event.key()
        mods = event.modifiers()
        if key == Qt.Key_Escape and not (mods & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)):
            fs_drawer = self.__dict__.get("_fs_drawer")
            if _qt_valid(fs_drawer) and fs_drawer.isVisible():
                fs_drawer.hide()
                event.accept()
                return True
            if self._fullscreen:
                self.exit_fullscreen()
                event.accept()
                return True
        if self._is_text_input_focused():
            return False
        if mods & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier):
            return False
        if key == Qt.Key_M:
            if not event.isAutoRepeat():
                self.toggle_mute()
            event.accept()
            return True
        if allow_channel_nav and key == Qt.Key_PageUp:
            self.play_previous_channel()
            event.accept()
            return True
        if allow_channel_nav and key == Qt.Key_PageDown:
            self.play_next_channel()
            event.accept()
            return True
        if Qt.Key_0 <= key <= Qt.Key_9:
            digit = chr(ord("0") + (key - Qt.Key_0))
            if len(self._keypad_buffer) >= 3:
                self._keypad_buffer = digit
            else:
                self._keypad_buffer += digit
            kp_osd = self._ensure_keypad_osd()
            if _qt_valid(kp_osd):
                kp_osd.setText(self._keypad_buffer.zfill(3))
                self._place_keypad_osd()
                kp_osd.show()
                kp_osd.raise_()
            self._keypad_timer.start()
            event.accept()
            return True
        if key in (Qt.Key_Return, Qt.Key_Enter) and self._keypad_buffer:
            self._commit_keypad_jump()
            event.accept()
            return True
        if key == Qt.Key_Escape:
            if self._keypad_buffer:
                self._keypad_buffer = ""
                self._keypad_timer.stop()
                kp_osd = self.__dict__.get("_keypad_osd")
                if _qt_valid(kp_osd):
                    kp_osd.hide()
                event.accept()
                return True
            if self._can_escape_stop_playback():
                self.stop_playback()
                event.accept()
                return True
        if key == Qt.Key_Backspace:
            if self._keypad_buffer:
                self._keypad_buffer = self._keypad_buffer[:-1]
                kp_osd = self.__dict__.get("_keypad_osd")
                if self._keypad_buffer and _qt_valid(kp_osd):
                    kp_osd.setText(self._keypad_buffer.zfill(3))
                    self._place_keypad_osd()
                    self._keypad_timer.start()
                else:
                    self._keypad_timer.stop()
                    if _qt_valid(kp_osd):
                        kp_osd.hide()
                event.accept()
                return True
            if event.isAutoRepeat():
                event.accept()
                return True
            if self._previous_played_channel is not None:
                self.recall_previous_channel()
                event.accept()
                return True
        return False

    def _handle_ctrl_wheel_event(self, event) -> bool:
        if self._closed or self._page_hidden or event is None:
            return False
        if not (event.modifiers() & Qt.ControlModifier):
            return False
        dy = event.angleDelta().y() if hasattr(event, "angleDelta") else 0
        if dy == 0 and hasattr(event, "pixelDelta"):
            dy = event.pixelDelta().y()
        if dy != 0:
            self._on_zap_requested(-1 if dy > 0 else 1)
            event.accept()
            return True
        return False

    def wheelEvent(self, event) -> None:  # noqa: N802
        if self._handle_ctrl_wheel_event(event):
            return
        super().wheelEvent(event)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if event is None:
            return False
        etype = event.type()
        if etype not in _HANDLED_LIVE_FILTER_EVENTS:
            return False
        if self._closed or not _qt_valid(self):
            return False
        if watched is self._watched_window:
            if etype == QEvent.Type.WindowStateChange:
                self._sync_epg_tick_timer_visibility()
            return False

        d = self.__dict__
        fs_drawer = d.get("_fs_drawer")
        fs_search = d.get("_fs_search_edit")
        fs_list = d.get("_fs_channel_list")
        keypad_osd = d.get("_keypad_osd")
        stage_osd = d.get("_stage_osd")
        fs_epg_bar = d.get("_fs_epg_bar")
        player = self._player
        player_top_bar = getattr(player, "_top_bar", None) if _qt_valid(player) else None

        if watched is player_top_bar and etype in (QEvent.Show, QEvent.Hide, QEvent.Resize, QEvent.Move):
            self._sync_fs_epg_bar_visibility()

        stage_w = d.get("stage")
        if watched is stage_w:
            if etype in (QEvent.Resize, QEvent.Move):
                if _qt_valid(fs_drawer) and fs_drawer.isVisible():
                    self._place_fs_drawer()
                if _qt_valid(keypad_osd) and keypad_osd.isVisible():
                    self._place_keypad_osd()
                if _qt_valid(stage_osd) and stage_osd.isVisible():
                    self._place_stage_osd()
                if _qt_valid(fs_epg_bar) and fs_epg_bar.isVisible():
                    self._place_fs_epg_bar()
            elif etype == QEvent.Wheel and self._handle_ctrl_wheel_event(event):
                return True

        if etype not in (QEvent.Wheel, QEvent.ShortcutOverride, QEvent.KeyPress):
            return False

        player_vw = getattr(player, "_video_widget", None) if _qt_valid(player) else None
        player_stage_widgets = tuple(
            w
            for w in (
                player,
                player_vw,
                getattr(player, "_stage_stack", None) if _qt_valid(player) else None,
                player_top_bar,
                getattr(player, "_ctrl_bar", None) if _qt_valid(player) else None,
                getattr(player, "_radio_stage_card", None) if _qt_valid(player) else None,
                getattr(player, "_placeholder", None) if _qt_valid(player) else None,
            )
            if _qt_valid(w)
        )
        local_stage_widgets = tuple(
            w
            for w in (
                stage_w,
                d.get("placeholder"),
                d.get("_audio_only_card"),
                d.get("stage_ctrl_bar"),
                d.get("stage_play_btn"),
                d.get("stage_mute_btn"),
                d.get("stage_vol_slider"),
                d.get("stage_recall_btn"),
                d.get("stage_route_btn"),
                d.get("stage_pip_btn"),
                d.get("stage_fs_btn"),
            )
            if _qt_valid(w)
        )

        if watched in player_stage_widgets or watched in local_stage_widgets:
            if etype == QEvent.Wheel and self._handle_ctrl_wheel_event(event):
                return True
            if etype == QEvent.ShortcutOverride:
                mods = event.modifiers()
                if not (mods & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)):
                    if event.key() == Qt.Key_Escape and _qt_valid(fs_drawer) and fs_drawer.isVisible():
                        event.accept()
                        return True
                    if (
                        event.key() == Qt.Key_Backspace
                        and not self._is_text_input_focused()
                        and (bool(self._keypad_buffer) or self._previous_played_channel is not None)
                    ):
                        event.accept()
                        return True
            if etype == QEvent.KeyPress:
                key = event.key()
                if key == Qt.Key_Escape and _qt_valid(fs_drawer) and fs_drawer.isVisible():
                    fs_drawer.hide()
                    event.accept()
                    return True
                if key == Qt.Key_Backspace and not (
                    event.modifiers() & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)
                ):
                    if self._handle_keypad_key(event):
                        return True
        elif watched in (fs_drawer, fs_search, fs_list):
            if etype == QEvent.Wheel and self._handle_ctrl_wheel_event(event):
                return True
            if etype == QEvent.ShortcutOverride and event.key() == Qt.Key_Escape:
                if _qt_valid(fs_drawer) and fs_drawer.isVisible():
                    event.accept()
                    return True
            if etype == QEvent.KeyPress:
                key = event.key()
                if key == Qt.Key_Escape and _qt_valid(fs_drawer) and fs_drawer.isVisible():
                    fs_drawer.hide()
                    event.accept()
                    return True
                if key in (Qt.Key_Return, Qt.Key_Enter) and watched in (fs_list, fs_search):
                    item = fs_list.currentItem() if _qt_valid(fs_list) else None
                    if item is None and _qt_valid(fs_list) and fs_list.count() > 0:
                        item = fs_list.item(0)
                    if item is not None:
                        self._play_fs_drawer_item(item)
                        event.accept()
                        return True
                if watched is not fs_search and self._handle_keypad_key(event):
                    return True
        elif watched is d.get("channel_list") and etype == QEvent.KeyPress:
            if self._handle_keypad_key(event):
                return True
        return False

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._handle_keypad_key(event):
            return
        super().keyPressEvent(event)

    def _epg_target_channel(self) -> LiveChannel | None:
        if self._current_channel is not None:
            return self._current_channel
        if self._focused_channel is not None and self._focused_channel in self._visible_channels:
            return self._focused_channel
        return self.selected_channel()

    def _on_epg_remind_clicked(self) -> None:
        target = self._epg_target_channel()
        if target is None:
            self._set_status("选择频道后预约下一档节目。")
            return
        snap = self._get_epg_snapshot(target)
        if snap.next_playing is None:
            self._set_status(f"「{target.name}」暂无后续节目单，无法预约。")
            return
        prog = snap.next_playing
        rem_key = f"{target.key}:{int(prog.start_ts)}"
        menu = QMenu(self)
        try:
            act_remind = menu.addAction(f"到点提醒：{prog.title}")
            act_record = menu.addAction(f"到点自动录制 MP4：{prog.title}")
            act_record.setEnabled(target.source_type in {"hls", "stream"} and bool(target.url))
            act_cancel = None
            if rem_key in self._epg_reminders:
                menu.addSeparator()
                act_cancel = menu.addAction("取消当前预约")
            chosen = menu.exec(self.epg_remind_btn.mapToGlobal(QPoint(0, self.epg_remind_btn.height())))
            if chosen is None:
                return
            if chosen is act_cancel:
                self._cancel_epg_reminder(rem_key)
            elif chosen is act_record:
                self.schedule_next_program(target, record=True)
            elif chosen is act_remind:
                self.schedule_next_program(target, record=False)
        finally:
            menu.deleteLater()

    def schedule_next_program(self, channel: LiveChannel | None = None, *, record: bool = False) -> bool:
        """Schedule a QTimer at next_program.start_ts to notify or auto-start LiveMP4Recorder."""
        target = channel if channel is not None else self._epg_target_channel()
        if target is None:
            self._set_status("选择一个频道。")
            return False
        snap = self.epg_service.get_snapshot(target)
        prog = snap.next_playing
        if prog is None:
            self._set_status(f"「{target.name}」暂无后续节目单，无法预约。")
            return False
        rem_key = f"{target.key}:{int(prog.start_ts)}"
        self._cancel_epg_reminder(rem_key, silent=True)
        delay_ms = max(0, min(2_147_483_647, int(round((float(prog.start_ts) - self._now()) * 1000))))
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda k=rem_key: self._on_epg_reminder_fired(k))
        self._epg_reminders[rem_key] = {
            "timer": timer,
            "channel": target,
            "program": prog,
            "record": bool(record),
        }
        if not self._closed and not self._page_hidden:
            timer.start(delay_ms)
        mode_txt = "预约自动录制" if record else "预约提醒"
        slot = prog.format_slot()
        self._set_status(f"已设置{mode_txt}：「{target.name}」{slot} {prog.title}".strip())
        self._update_epg_and_detail_cards()
        return True

    def _cancel_epg_reminder(self, rem_key: str, *, silent: bool = False) -> None:
        entry = self._epg_reminders.pop(rem_key, None)
        if entry is not None:
            timer = entry.get("timer")
            if timer is not None:
                timer.stop()
                timer.deleteLater()
            if not silent:
                self._set_status("已取消节目预约。")
                self._update_epg_and_detail_cards()

    def _on_epg_reminder_fired(self, rem_key: str) -> None:
        entry = self._epg_reminders.pop(rem_key, None)
        if entry is None or self._closed:
            return
        timer = entry.get("timer")
        if timer is not None:
            timer.stop()
            timer.deleteLater()
        channel: LiveChannel = entry["channel"]
        prog = entry["program"]
        record = bool(entry.get("record", False))
        if not record:
            self._set_status(f"预约节目已开始：「{channel.name}」{prog.title}")
            self._update_epg_and_detail_cards()
            return
        self._start_scheduled_recorder_for(channel, prog)
        self._update_epg_and_detail_cards()

    def _start_scheduled_recorder_for(self, channel: LiveChannel, prog) -> bool:
        proxy_url = ""
        proxy_obj = None
        retry_ctx = {"kind": "scheduled", "channel": channel, "program": prog}
        self._last_record_retry_ctx = retry_ctx
        try:
            from ...core.live_ffmpeg_bridge import LiveMP4Recorder, make_live_recording_path

            base_out_dir = getattr(getattr(self._host, "s", None), "out_dir", "") or ""
            out_path = make_live_recording_path(base_out_dir, f"{channel.name}_{prog.title}")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            headers = {}
            if channel.referrer:
                headers["Referer"] = channel.referrer
            if channel.user_agent:
                headers["User-Agent"] = channel.user_agent
            player = self._ensure_player()
            proxy_obj = getattr(player, "_proxy", None)
            if proxy_obj is None or not hasattr(proxy_obj, "register_stream"):
                raise RuntimeError("本地流代理未初始化")
            proxy_url = proxy_obj.register_stream(
                channel.url,
                headers=headers or None,
                clear_seg_cache=False,
                public_only=True,
                trusted_proxy=self._live_proxy_url(),
            )
            if hasattr(proxy_obj, "pin_stream"):
                proxy_obj.pin_stream(proxy_url)
            recorder = LiveMP4Recorder(proxy_url, out_path)
            recorder._proxy_stream_url = proxy_url
            recorder._b12_retry_ctx = retry_ctx
            recorder.start()
            self._scheduled_recorders.append(recorder)
            self._sync_recording_action_buttons(outcome="recording")
            if not self._closed and not self._page_hidden:
                self._rec_monitor_timer.start()
            self._set_status(f"预约录制已启动：「{channel.name}」{prog.title} -> {out_path.name}")
            if prog.stop_ts > self._now():
                stop_ms = max(1000, min(2_147_483_647, int(round((float(prog.stop_ts) - self._now()) * 1000))))
                QTimer.singleShot(
                    stop_ms,
                    self,
                    lambda r=recorder: self._finalize_recorder_async(
                        r,
                        prefix="预约录制",
                        cancel=False,
                        retry_ctx=getattr(r, "_b12_retry_ctx", self._last_record_retry_ctx),
                    ),
                )
            return True
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            if proxy_url and proxy_obj is not None:
                try:
                    if hasattr(proxy_obj, "unpin_stream"):
                        proxy_obj.unpin_stream(proxy_url)
                    if hasattr(proxy_obj, "cancel_stream"):
                        proxy_obj.cancel_stream(proxy_url)
                except (RuntimeError, OSError, AttributeError) as cleanup_exc:
                    _LOG.debug("cleanup scheduled recorder proxy failed: %s", cleanup_exc)
            self._sync_recording_action_buttons(outcome="failed")
            self._set_status(f"预约录制启动失败：{self._safe_text(exc)}")
            return False

    def _sync_recording_action_buttons(self, *, outcome: str, has_file: bool = False) -> None:
        has_active_sched = bool(getattr(self, "_scheduled_recorders", None))
        cancel_btn = getattr(self, "live_rec_cancel_btn", None)
        open_btn = getattr(self, "live_rec_open_dir_btn", None)
        retry_btn = getattr(self, "live_rec_retry_btn", None)
        if cancel_btn is not None:
            show_cancel = outcome == "recording" or has_active_sched
            cancel_btn.setEnabled(show_cancel)
            cancel_btn.setVisible(show_cancel)
        if open_btn is not None:
            show_open = bool(has_file and outcome in ("completed", "partial"))
            open_btn.setEnabled(show_open)
            open_btn.setVisible(show_open)
        if retry_btn is not None:
            has_retry = getattr(self, "_last_record_retry_ctx", None) is not None
            show_retry = bool(has_retry and outcome in ("failed", "partial", "cancelled"))
            retry_btn.setEnabled(show_retry)
            retry_btn.setVisible(show_retry)

    def stop_recording_async(self, *, cancel: bool = False, on_done=None) -> bool:
        """Stop active manual or scheduled live recording completely off the UI thread."""
        player = self._player
        if _qt_valid(player) and getattr(player, "_recorder", None) is not None:
            fn = getattr(player, "stop_recording_async", None)
            if callable(fn):
                return bool(fn(cancel=cancel, on_done=on_done))
            rec = getattr(player, "_recorder", None)
            if rec is not None and not getattr(rec, "_b12_finalizing", False):
                return self._finalize_recorder_async(
                    rec,
                    prefix="直播录制",
                    cancel=cancel,
                    retry_ctx={"kind": "manual"},
                    player_owner=player,
                    on_done=on_done,
                )
        targets = [r for r in list(self._scheduled_recorders) if not getattr(r, "_b12_finalizing", False)]
        if not targets:
            return False
        started_any = False
        for idx, rec in enumerate(targets):
            cb = on_done if idx == len(targets) - 1 else None
            if self._finalize_recorder_async(
                rec,
                prefix="预约录制",
                cancel=cancel,
                retry_ctx=getattr(rec, "_b12_retry_ctx", self._last_record_retry_ctx),
                on_done=cb,
            ):
                started_any = True
        return started_any

    def cancel_scheduled_recording(self, recorder=None) -> bool:
        targets = [recorder] if recorder is not None else list(self._scheduled_recorders)
        if not targets and self._player is not None and getattr(self._player, "_recorder", None) is not None:
            return self.stop_recording_async(cancel=True)
        if not targets:
            return False
        for rec in targets:
            self._finalize_recorder_async(
                rec,
                prefix="预约录制",
                cancel=True,
                retry_ctx=getattr(rec, "_b12_retry_ctx", self._last_record_retry_ctx),
            )
        return True

    def open_last_recording_dir(self) -> bool:
        target = self._last_record_path
        if target is None:
            return False
        folder = target.parent if target.suffix else target
        if not folder.exists():
            return False
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))))

    def retry_last_recording(self) -> bool:
        ctx = self._last_record_retry_ctx
        if not ctx or self._closed:
            return False
        kind = ctx.get("kind")
        if kind == "scheduled":
            ch = ctx.get("channel")
            prog = ctx.get("program")
            if ch is None or prog is None:
                return False
            if float(getattr(prog, "stop_ts", 0.0) or 0.0) <= self._now():
                prog = replace(prog, stop_ts=self._now() + 1800.0)
            return self._start_scheduled_recorder_for(ch, prog)
        if kind == "manual" and self._player is not None:
            if self._player.is_recording():
                return True
            return bool(self._player.toggle_recording())
        return False

    def _poll_active_recorders(self) -> None:
        if self._closed or self._page_hidden:
            self._rec_monitor_timer.stop()
            return
        for rec in list(self._scheduled_recorders):
            if hasattr(rec, "active") and not rec.active and not getattr(rec, "_b12_finalizing", False):
                ctx = getattr(rec, "_b12_retry_ctx", getattr(self, "_last_record_retry_ctx", None))
                self._finalize_recorder_async(rec, prefix="预约录制", cancel=False, retry_ctx=ctx)
        player = self._player
        if player is not None:
            mrec = getattr(player, "_recorder", None)
            if (
                mrec is not None
                and hasattr(mrec, "active")
                and not mrec.active
                and not getattr(mrec, "_b12_finalizing", False)
            ):
                if callable(getattr(player, "stop_recording_async", None)):
                    player.stop_recording_async(cancel=False)
                else:
                    self._finalize_recorder_async(
                        mrec,
                        prefix="直播录制",
                        cancel=False,
                        retry_ctx={"kind": "manual"},
                        player_owner=player,
                    )
        has_sched = any(
            hasattr(r, "active") and r.active and not getattr(r, "_b12_finalizing", False)
            for r in self._scheduled_recorders
        )
        mrec_now = getattr(player, "_recorder", None) if player is not None else None
        has_manual = bool(mrec_now is not None and not getattr(mrec_now, "_b12_finalizing", False))
        if not has_sched and not has_manual:
            self._rec_monitor_timer.stop()

    def _release_scheduled_recorder_proxy(self, recorder) -> None:
        proxy_url = str(getattr(recorder, "_proxy_stream_url", "") or "").strip()
        if not proxy_url:
            return
        recorder._proxy_stream_url = ""
        proxy_obj = getattr(self._player, "_proxy", None) if _qt_valid(self._player) else None
        if proxy_obj is not None:
            try:
                if hasattr(proxy_obj, "unpin_stream"):
                    proxy_obj.unpin_stream(proxy_url)
                if hasattr(proxy_obj, "cancel_stream"):
                    proxy_obj.cancel_stream(proxy_url)
            except (RuntimeError, OSError, AttributeError) as exc:
                _LOG.debug("release scheduled recorder proxy failed: %s", exc)

    def _finalize_recorder(
        self,
        recorder,
        *,
        prefix: str = "预约录制",
        cancel: bool = False,
        retry_ctx: dict | None = None,
    ) -> str:
        from ...core.live_ffmpeg_bridge import probe_mp4_media

        sched = getattr(self, "_scheduled_recorders", None)
        if isinstance(sched, list) and recorder in sched:
            sched.remove(recorder)

        if getattr(recorder, "_b12_finalized", False):
            self._release_scheduled_recorder_proxy(recorder)
            return str(getattr(recorder, "_b12_outcome", "") or "")

        out_path = Path(getattr(recorder, "output_path", ""))
        try:
            try:
                recorder.stop(cancel=cancel)
            except TypeError:
                recorder.stop()
        except (OSError, RuntimeError, ValueError) as exc:
            _LOG.debug("stop recorder during finalize failed: %s", exc)
        finally:
            self._release_scheduled_recorder_proxy(recorder)

        is_cancelled = bool(cancel or getattr(recorder, "cancelled", False))
        rc = getattr(recorder, "returncode", None)
        verify_fn = getattr(recorder, "verify_output", None)
        if callable(verify_fn):
            probe = verify_fn()
        else:
            probe = probe_mp4_media(out_path)

        if is_cancelled:
            outcome = "cancelled"
            if not probe.playable and out_path.is_file():
                try:
                    out_path.unlink(missing_ok=True)
                except OSError:
                    pass
        elif not probe.exists or probe.size_bytes <= 0 or not probe.playable:
            outcome = "failed"
            if out_path.is_file() and probe.size_bytes <= 0:
                try:
                    out_path.unlink(missing_ok=True)
                except OSError:
                    pass
        elif (rc is not None and rc != 0) or not probe.intact:
            outcome = "partial"
        else:
            outcome = "completed"

        try:
            recorder._b12_finalized = True
            recorder._b12_outcome = outcome
        except (AttributeError, TypeError) as exc:
            _LOG.debug("tag recorder finalization failed: %s", exc)

        if retry_ctx is not None:
            self._last_record_retry_ctx = retry_ctx
        elif getattr(self, "_last_record_retry_ctx", None) is None:
            ch = getattr(self, "_current_channel", None) or getattr(self, "_focused_channel", None)
            if ch is not None:
                now_ts = self._now() if hasattr(self, "_now") else time()
                from ...core.live_epg import EpgProgram

                self._last_record_retry_ctx = {
                    "kind": "scheduled",
                    "channel": ch,
                    "program": EpgProgram(title=out_path.stem or ch.name, start_ts=now_ts, stop_ts=now_ts + 1800.0),
                }

        has_usable_file = bool(probe.playable and out_path.is_file())
        if has_usable_file:
            self._last_record_path = out_path
        self._last_record_outcome = outcome

        sync_fn = getattr(self, "_sync_recording_action_buttons", None)
        if callable(sync_fn):
            sync_fn(outcome=outcome, has_file=has_usable_file)

        if not getattr(self, "_closed", False):
            name = out_path.name or "recording.mp4"
            if outcome == "completed":
                self._set_status(f"{prefix}已完成：{name}")
            elif outcome == "partial":
                self._set_status(f"{prefix}部分可用：{name}")
            elif outcome == "cancelled":
                self._set_status(f"已取消{prefix}：{name}")
            else:
                self._set_status(f"{prefix}失败：{name}")
        return outcome

    @staticmethod
    def _stop_and_probe_recorder_off_thread(recorder, *, cancel: bool = False) -> tuple[str, bool, Path]:
        """Run recorder stop (+faststart remux) and MP4 verification off the UI thread."""
        from ...core import live_ffmpeg_bridge as _bridge_mod

        out_path = Path(getattr(recorder, "output_path", ""))
        try:
            async_fn = getattr(recorder, "stop_recording_async", None) or getattr(recorder, "stop_async", None)
            if callable(async_fn):
                try:
                    fut = async_fn(cancel=cancel)
                except TypeError:
                    fut = async_fn()
                if fut is not None and callable(getattr(fut, "result", None)):
                    fut.result()
            elif isinstance(recorder, _bridge_mod.LiveMP4Recorder) and callable(
                getattr(_bridge_mod, "stop_recording_async", None)
            ):
                try:
                    fut = _bridge_mod.stop_recording_async(recorder, cancel=cancel)
                except TypeError:
                    fut = _bridge_mod.stop_recording_async(recorder)
                if fut is not None and callable(getattr(fut, "result", None)):
                    fut.result()
            else:
                try:
                    recorder.stop(cancel=cancel)
                except TypeError:
                    recorder.stop()
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            _LOG.debug("async stop recorder failed: %s", exc)

        is_cancelled = bool(cancel or getattr(recorder, "cancelled", False))
        rc = getattr(recorder, "returncode", None)
        verify_fn = getattr(recorder, "verify_output", None)
        if callable(verify_fn):
            probe = verify_fn()
        else:
            probe = _bridge_mod.probe_mp4_media(out_path)

        if is_cancelled:
            outcome = "cancelled"
            if not probe.playable and out_path.is_file():
                try:
                    out_path.unlink(missing_ok=True)
                except OSError:
                    pass
        elif not probe.exists or probe.size_bytes <= 0 or not probe.playable:
            outcome = "failed"
            if out_path.is_file() and probe.size_bytes <= 0:
                try:
                    out_path.unlink(missing_ok=True)
                except OSError:
                    pass
        elif (rc is not None and rc != 0) or not probe.intact:
            outcome = "partial"
        else:
            outcome = "completed"

        has_usable_file = bool(probe.playable and out_path.is_file())
        return outcome, has_usable_file, out_path

    def _apply_recorder_finalize_result(
        self,
        recorder,
        *,
        outcome: str,
        has_usable_file: bool,
        out_path: Path,
        prefix: str,
        retry_ctx: dict | None,
        player_owner=None,
    ) -> None:
        self._release_scheduled_recorder_proxy(recorder)
        try:
            recorder._b12_finalized = True
            recorder._b12_finalizing = False
            recorder._b12_outcome = outcome
        except (AttributeError, TypeError) as exc:
            _LOG.debug("tag recorder finalization failed: %s", exc)

        if retry_ctx is not None:
            self._last_record_retry_ctx = retry_ctx
        elif getattr(self, "_last_record_retry_ctx", None) is None:
            ch = getattr(self, "_current_channel", None) or getattr(self, "_focused_channel", None)
            if ch is not None:
                now_ts = self._now() if hasattr(self, "_now") else time()
                from ...core.live_epg import EpgProgram

                self._last_record_retry_ctx = {
                    "kind": "scheduled",
                    "channel": ch,
                    "program": EpgProgram(title=out_path.stem or ch.name, start_ts=now_ts, stop_ts=now_ts + 1800.0),
                }

        if has_usable_file:
            self._last_record_path = out_path
        self._last_record_outcome = outcome

        sync_fn = getattr(self, "_sync_recording_action_buttons", None)
        if callable(sync_fn):
            sync_fn(outcome=outcome, has_file=has_usable_file)

        if not getattr(self, "_closed", False):
            name = out_path.name or "recording.mp4"
            if outcome == "completed":
                self._set_status(f"{prefix}已完成：{name}")
            elif outcome == "partial":
                self._set_status(f"{prefix}部分可用：{name}")
            elif outcome == "cancelled":
                self._set_status(f"已取消{prefix}：{name}")
            else:
                self._set_status(f"{prefix}失败：{name}")

        if player_owner is not None and _qt_valid(player_owner):
            if getattr(player_owner, "_recorder", None) is recorder:
                player_owner._recorder = None
            if hasattr(player_owner, "record_btn") and _qt_valid(player_owner.record_btn):
                player_owner.record_btn.setText("录制")
            if hasattr(player_owner, "record_toggled"):
                player_owner.record_toggled.emit(False)

    def _finalize_recorder_async(
        self,
        recorder,
        *,
        prefix: str = "预约录制",
        cancel: bool = False,
        retry_ctx: dict | None = None,
        player_owner=None,
        on_done=None,
    ) -> bool:
        sched = getattr(self, "_scheduled_recorders", None)
        if isinstance(sched, list) and recorder in sched:
            sched.remove(recorder)

        if getattr(recorder, "_b12_finalized", False) or getattr(recorder, "_b12_finalizing", False):
            self._release_scheduled_recorder_proxy(recorder)
            return False

        out_path = Path(getattr(recorder, "output_path", ""))
        try:
            recorder._b12_finalizing = True
            if cancel:
                recorder._b12_finalized = True
                recorder._b12_outcome = "cancelled"
        except (AttributeError, TypeError) as exc:
            _LOG.debug("mark recorder finalizing failed: %s", exc)

        if retry_ctx is not None:
            self._last_record_retry_ctx = retry_ctx
        if cancel:
            self._last_record_outcome = "cancelled"
            sync_fn = getattr(self, "_sync_recording_action_buttons", None)
            if callable(sync_fn):
                sync_fn(outcome="cancelled", has_file=False)
            if not getattr(self, "_closed", False):
                self._set_status(f"已取消{prefix}：{out_path.name or 'recording.mp4'}")
        elif not getattr(self, "_closed", False):
            self._set_status(f"正在完成{prefix}并封装 MP4…")

        worker = FnWorker(
            lambda _stop, r=recorder, c=cancel: self._stop_and_probe_recorder_off_thread(r, cancel=c),
            abandon=True,
        )
        self._record_finalize_workers.append(worker)

        def _done(result, error, current=worker) -> None:
            if current in self._record_finalize_workers:
                self._record_finalize_workers.remove(current)
            release(current)
            if error or not isinstance(result, tuple) or len(result) != 3:
                outcome, has_usable, done_path = ("cancelled" if cancel else "failed", False, out_path)
            else:
                outcome, has_usable, done_path = result
            if self._closed or not _qt_valid(self):
                self._release_scheduled_recorder_proxy(recorder)
                return
            self._apply_recorder_finalize_result(
                recorder,
                outcome=outcome,
                has_usable_file=has_usable,
                out_path=done_path,
                prefix=prefix,
                retry_ctx=retry_ctx,
                player_owner=player_owner,
            )
            if callable(on_done):
                try:
                    on_done(outcome, str(done_path) if has_usable else "")
                except (RuntimeError, TypeError, ValueError) as exc:
                    _LOG.debug("stop_recording_async on_done callback failed: %s", exc)

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        worker.start()
        return True

    def _finish_scheduled_recorder(self, recorder) -> None:
        ctx = getattr(recorder, "_b12_retry_ctx", getattr(self, "_last_record_retry_ctx", None))
        fn = getattr(self, "_finalize_recorder", None)
        if callable(fn):
            fn(recorder, prefix="预约录制", cancel=False, retry_ctx=ctx)
        else:
            LiveHubPage._finalize_recorder(self, recorder, prefix="预约录制", cancel=False, retry_ctx=ctx)

    def _stop_scheduled_recorders(self) -> None:
        if hasattr(self, "_rec_monitor_timer"):
            self._rec_monitor_timer.stop()
        for rem_key in list(self._epg_reminders):
            self._cancel_epg_reminder(rem_key, silent=True)
        for rec in list(self._scheduled_recorders):
            try:
                try:
                    rec.stop(cancel=True)
                except TypeError:
                    rec.stop()
            except (OSError, RuntimeError, ValueError) as exc:
                _LOG.debug("stop scheduled recorder failed: %s", exc)
            finally:
                self._release_scheduled_recorder_proxy(rec)
        self._scheduled_recorders.clear()

    def _place_fs_drawer(self) -> None:
        fs_drawer = self.__dict__.get("_fs_drawer")
        if not _qt_valid(fs_drawer):
            return
        w = min(330, max(240, self.stage.width() // 3))
        h = max(200, self.stage.height())
        gpos = self.stage.mapToGlobal(QPoint(0, 0))
        fs_drawer.setGeometry(gpos.x(), gpos.y(), w, h)

    def _reposition_visible_overlays(self) -> None:
        fs_drawer = self.__dict__.get("_fs_drawer")
        if _qt_valid(fs_drawer) and fs_drawer.isVisible():
            self._place_fs_drawer()
        keypad_osd = self.__dict__.get("_keypad_osd")
        if _qt_valid(keypad_osd) and keypad_osd.isVisible():
            self._place_keypad_osd()
        stage_osd = self.__dict__.get("_stage_osd")
        if _qt_valid(stage_osd) and stage_osd.isVisible():
            self._place_stage_osd()
        fs_epg_bar = self.__dict__.get("_fs_epg_bar")
        if _qt_valid(fs_epg_bar) and fs_epg_bar.isVisible():
            self._place_fs_epg_bar()

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        self._reposition_visible_overlays()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._reposition_visible_overlays()

    def show_channel_list(self) -> None:
        if self._fullscreen:
            drawer = self._ensure_fs_drawer()
            if drawer.isVisible():
                drawer.hide()
            else:
                self._place_fs_drawer()
                drawer.show()
                drawer.raise_()
                drawer.activateWindow()
                self._fs_search_edit.setFocus()
            return
        self._switch_side_tab(0)
        self.search_edit.setFocus()

    def retry_current(self) -> None:
        if self._current_channel is None:
            return
        orig = self._resolved_source_originals.get(self._current_channel.key, self._current_channel)
        if orig.source_type == "youtube_live" or _is_youtube_url(orig.url):
            self.play_channel(orig, use_cache=False)
        else:
            self.play_channel(orig)

    def _has_fresh_health(self, channel: LiveChannel) -> bool:
        record = self.health_store.get(channel.key)
        return bool(record.checked_at > 0 and not record.is_expired())

    def _start_probe(self, *, force: bool = False) -> None:
        self._cancel_probe()
        direct_channels = [ch for ch in self._channels if ch.source_type in {"hls", "stream"}]
        if not direct_channels or self._closed or self._page_hidden:
            return
        if not force:
            # Never re-probe channels whose cached verdict is still valid.
            direct_channels = [ch for ch in direct_channels if not self._has_fresh_health(ch)]
            if not direct_channels:
                self._set_status("现有频道检测结果仍有效。")
                return
        visible = {channel.key for channel in self._visible_channels}
        country = self.country_combo.currentData() or ""
        category = self.category_combo.currentData() or ""
        ordered = sorted(direct_channels, key=lambda item: (
            item.key not in visible,
            bool(country) and item.country != country,
            bool(category) and _normalize_category(item.category, item.name) != category,
            0 if (item.key in _FEATURED_KEYS or "精选" in (item.provider or "")) else 1,
            0 if _PRIORITY_CHANNEL_RE.search(item.name or "") else 1,
            item.name.casefold(),
        ))
        limit = _lazy_attr("MAX_PROBE_CHANNELS") if force else AUTO_PROBE_CHANNELS
        selected = ordered[:limit]
        self._probe_total = len(selected)
        generation = self._probe_generation
        progress = [0]
        self._probe_progress = progress
        pending = self._probe_pending
        pending_lock = self._probe_pending_lock

        def on_result(result):
            progress[0] += 1
            with pending_lock:
                pending.append(result)

        worker = FnWorker(
            lambda stop: _lazy_attr("probe_channels")(
                selected, concurrency=PROBE_CONCURRENCY, timeout=PROBE_TIMEOUT_SEC,
                cancel=stop, on_result=on_result, proxy=self._live_proxy_url(),
            ),
            abandon=True,
        )
        self._probe_workers.append(worker)
        self._set_status(f"正在检测频道可用性：0 / {len(selected)}")
        self._probe_timer.start()
        self._update_stage_panel()

        def done(results, error, current=worker):
            if current in self._probe_workers:
                self._probe_workers.remove(current)
            release(current)
            if generation != self._probe_generation or self._closed:
                return
            self._probe_timer.stop()
            self._flush_probe_results()
            if error or results is None:
                self._probe_total = 0
                self._set_status(f"可用性检测失败：{self._safe_text(error or '未知错误')}")
                self._update_stage_panel()
                return
            # Apply any results that were not already streamed to the store mid-probe.
            remaining = [r for r in results if r.key not in self._probe_flushed_keys]
            if remaining:
                updates = [r.to_health(self.health_store.get(r.key)) for r in remaining]
                if hasattr(self.health_store, "update_many"):
                    self.health_store.update_many(updates)
                else:
                    for item in updates:
                        self.health_store.update(item)
            self._probe_total = 0
            self._apply_filters(preserve_scroll=True)
            available = sum(
                1 for channel in self._channels
                if channel.source_type in {"hls", "stream"} and self._is_available(channel)
            )
            self._set_status(f"检测完成：{len(results)} / {len(selected)}；当前可用 {available} 个频道。")

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, done, Qt.QueuedConnection)
        worker.start()

    def _flush_probe_results(self) -> None:
        """Batch-apply finished probes to the health store and re-sort the list (every 400ms)."""
        with self._probe_pending_lock:
            batch = self._probe_pending[:]
            self._probe_pending.clear()
        if not batch:
            return
        updates = [result.to_health(self.health_store.get(result.key)) for result in batch]
        if hasattr(self.health_store, "update_many"):
            self.health_store.update_many(updates)
        else:
            for item in updates:
                self.health_store.update(item)
        self._probe_flushed_keys.update(result.key for result in batch)
        self._apply_filters(preserve_scroll=True)

    def _refresh_probe_progress(self) -> None:
        self._flush_probe_results()
        if not self._probe_total:
            return
        text = f"正在检测频道可用性：{min(self._probe_progress[0], self._probe_total)} / {self._probe_total}"
        self._set_status(text)
        self._update_stage_panel()

    def _run_bg_health_refresh(self) -> None:
        if (
            not self._auto_probe
            or not self.isVisible()
            or self._page_hidden
            or self._closed
            or self._is_window_minimized()
            or self._probe_workers
            or not self._channels
        ):
            return
        candidates = [
            ch for ch in self._channels
            if ch.source_type in {"hls", "stream"}
            and ch is not self._current_channel
            and not self._has_fresh_health(ch)
        ]
        if not candidates:
            return
        selected = candidates[:BG_HEALTH_BATCH]
        generation = self._probe_generation
        worker = FnWorker(
            lambda stop: _lazy_attr("probe_channels")(
                selected, concurrency=4, timeout=2.5, cancel=stop,
                proxy=self._live_proxy_url(),
            ),
            abandon=True,
        )
        self._probe_workers.append(worker)

        def done(results, error, current=worker):
            if current in self._probe_workers:
                self._probe_workers.remove(current)
            release(current)
            if generation != self._probe_generation or self._closed or error or not results:
                return
            updates = [r.to_health(self.health_store.get(r.key)) for r in results]
            if hasattr(self.health_store, "update_many"):
                self.health_store.update_many(updates)
            else:
                for item in updates:
                    self.health_store.update(item)
            self._apply_filters(preserve_scroll=True, preserve_order=True)

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, done, Qt.QueuedConnection)
        worker.start()

    def _schedule_viewport_probe(self, *_args) -> None:
        if (
            not self._auto_probe
            or self._closed
            or self._page_hidden
            or not self.isVisible()
            or self._probe_workers
            or not self._visible_channels
            or getattr(self.channel_list, "_programmatic_scroll", False)
        ):
            return
        self._viewport_probe_gen += 1
        gen = self._viewport_probe_gen
        QTimer.singleShot(250, self, lambda g=gen: self._on_viewport_probe_due(g))

    def _on_viewport_probe_due(self, gen: int) -> None:
        if gen != self._viewport_probe_gen or self._closed or self._page_hidden:
            return
        self._probe_viewport_unknowns()

    def _probe_viewport_unknowns(self) -> None:
        if (
            not self._auto_probe
            or self._closed
            or self._page_hidden
            or not self.isVisible()
            or self._probe_workers
            or not self._visible_channels
        ):
            return
        total = len(self._visible_channels)
        vp = self.channel_list.viewport()
        first_idx = self.channel_list.indexAt(QPoint(4, 4))
        last_idx = self.channel_list.indexAt(QPoint(4, max(4, vp.height() - 4)))
        start_row = first_idx.row() if first_idx.isValid() else 0
        if last_idx.isValid():
            end_row = last_idx.row()
        else:
            est_rows = max(12, vp.height() // 48 + 2) if vp.height() > 0 else VIEWPORT_PROBE_MAX
            end_row = min(total - 1, start_row + est_rows)
        targets: list[LiveChannel] = []
        for idx in range(max(0, start_row), min(total, end_row + 1)):
            ch = self._visible_channels[idx]
            if (
                ch.source_type in {"hls", "stream"}
                and self._channel_status(ch) == LiveHealthStatus.UNKNOWN
                and not self._has_fresh_health(ch)
            ):
                targets.append(ch)
                if len(targets) >= VIEWPORT_PROBE_MAX:
                    break
        if not targets:
            return
        self._probe_total = len(targets)
        generation = self._probe_generation
        progress = [0]
        self._probe_progress = progress
        pending = self._probe_pending
        pending_lock = self._probe_pending_lock

        def on_result(result):
            progress[0] += 1
            with pending_lock:
                pending.append(result)

        worker = FnWorker(
            lambda stop: _lazy_attr("probe_channels")(
                targets,
                concurrency=min(PROBE_CONCURRENCY, len(targets)),
                timeout=PROBE_TIMEOUT_SEC,
                cancel=stop,
                on_result=on_result,
                proxy=self._live_proxy_url(),
            ),
            abandon=True,
        )
        self._probe_workers.append(worker)
        self._probe_timer.start()

        def done(results, error, current=worker):
            if current in self._probe_workers:
                self._probe_workers.remove(current)
            release(current)
            if generation != self._probe_generation or self._closed:
                return
            self._probe_timer.stop()
            self._flush_probe_results()
            if not error and results:
                remaining = [r for r in results if r.key not in self._probe_flushed_keys]
                if remaining:
                    updates = [r.to_health(self.health_store.get(r.key)) for r in remaining]
                    if hasattr(self.health_store, "update_many"):
                        self.health_store.update_many(updates)
                    else:
                        for item in updates:
                            self.health_store.update(item)
            self._probe_total = 0
            self._apply_filters(preserve_scroll=True, preserve_order=True)

        QObject.connect(worker, SIGNAL("done(PyObject,PyObject)"), self, done, Qt.QueuedConnection)
        worker.start()

    def reprobe_channels(self) -> None:
        self._start_probe(force=True)

    def _clear_sub_filters_keep_favorites(self) -> None:
        if hasattr(self, "_side_stack") and self._side_stack.currentIndex() != 0:
            self._switch_side_tab(0)
        if hasattr(self, "hide_dead_check") and self.hide_dead_check.isChecked():
            self.hide_dead_check.blockSignals(True)
            self.hide_dead_check.setChecked(False)
            self.hide_dead_check.blockSignals(False)
        self.search_edit.clear()
        self.country_combo.setCurrentIndex(0)
        self.category_combo.setCurrentIndex(0)
        self._apply_filters()

    def _clear_sub_filters_keep_recent(self) -> None:
        if hasattr(self, "_side_stack") and self._side_stack.currentIndex() != 0:
            self._switch_side_tab(0)
        if hasattr(self, "hide_dead_check") and self.hide_dead_check.isChecked():
            self.hide_dead_check.blockSignals(True)
            self.hide_dead_check.setChecked(False)
            self.hide_dead_check.blockSignals(False)
        self.search_edit.clear()
        self.country_combo.setCurrentIndex(0)
        self.category_combo.setCurrentIndex(0)
        self._apply_filters()

    def show_all_channels(self) -> None:
        self._syncing_nav_mode = True
        try:
            if hasattr(self, "_side_stack") and self._side_stack.currentIndex() != 0:
                self._switch_side_tab(0)
            if hasattr(self, "recent_filter_pill") and self.recent_filter_pill.isChecked():
                self.recent_filter_pill.blockSignals(True)
                self.recent_filter_pill.setChecked(False)
                self.recent_filter_pill.blockSignals(False)
                self._sync_recent_pill_ui()
            if hasattr(self, "hide_dead_check") and self.hide_dead_check.isChecked():
                self.hide_dead_check.blockSignals(True)
                self.hide_dead_check.setChecked(False)
                self.hide_dead_check.blockSignals(False)
            self.availability_combo.setCurrentIndex(self.availability_combo.findData("all"))
            self._sync_favorite_pill_ui()
            self.search_edit.clear()
            self.country_combo.setCurrentIndex(0)
            self.category_combo.setCurrentIndex(0)
            self._apply_filters()
        finally:
            self._syncing_nav_mode = False
        self._emit_live_nav_mode()

    def _on_live_empty_primary_action(self) -> None:
        mode = getattr(self, "_live_empty_mode", "")
        if mode == "no_channels":
            self.show_sources_view()
        elif mode == "filtered_favorites":
            self._clear_sub_filters_keep_favorites()
        elif mode == "filtered_recent":
            self._clear_sub_filters_keep_recent()
        else:
            self.show_all_channels()

    def _on_live_empty_secondary_action(self) -> None:
        self.show_all_channels()

    def _sync_live_empty_guidance(self) -> tuple[str, str, str]:
        if self._is_loading_catalog and not self._in_source_merge_callback:
            self._live_empty_mode = "loading"
            if hasattr(self, "channel_count_lbl"):
                self.channel_count_lbl.setText("正在加载频道目录…")
                self.channel_count_lbl.setProperty("role", "muted")
            if hasattr(self, "channel_list_stack") and hasattr(self, "channel_skeleton"):
                self.channel_list_stack.setCurrentWidget(self.channel_skeleton)
            if hasattr(self, "placeholder") and hasattr(self.placeholder, "set_guidance"):
                self.placeholder.set_guidance("正在加载频道目录…", "请稍候，频道列表即将就绪", action_text="")
            return "正在加载频道目录…", "请稍候，频道列表即将就绪", ""

        total = len(self._channels)
        visible = len(self._visible_channels)
        recent_active = self.is_recent_filter_active()
        if hasattr(self, "channel_count_lbl"):
            if total > 0:
                prefix = "最近常看" if recent_active else "当前可选"
                self.channel_count_lbl.setText(f"{prefix} {visible} 个 · 共 {total} 个频道")
                self.channel_count_lbl.setProperty("role", "strong" if visible == 0 else "muted")
            else:
                self.channel_count_lbl.setText("当前可选 0 个 · 尚未加载频道源")
                self.channel_count_lbl.setProperty("role", "muted")

        if visible > 0:
            self._live_empty_mode = ""
            if hasattr(self, "channel_list_stack"):
                self.channel_list_stack.setCurrentWidget(self.channel_list)
            if hasattr(self, "placeholder") and hasattr(self.placeholder, "set_guidance"):
                self.placeholder.set_guidance(
                    f"已加载 {total} 个频道（当前可选 {visible} 个）",
                    "选择左侧频道播放",
                    action_text="",
                )
            if hasattr(self, "show_all_btn"):
                self.show_all_btn.setText("显示全部")
            return "", "", ""

        if hasattr(self, "channel_list_stack") and hasattr(self, "channel_empty_state"):
            self.channel_list_stack.setCurrentWidget(self.channel_empty_state)

        avail_mode = str(self.availability_combo.currentData() or "all") if hasattr(self, "availability_combo") else "all"
        search_idx = self._ready_search_index() if total > 0 else None
        if total == 0:
            fav_set: set[str] = self._health_store.favorites() if self._health_store is not None else set()
        elif self._health_store is None and self._health_store_worker is not None:
            fav_set = set()
        else:
            fav_set = self.health_store.favorites()
        if search_idx is not None:
            key_to_idxs = search_idx.key_to_indices
            fav_total = sum(len(key_to_idxs.get(k, ())) for k in fav_set) if fav_set else 0
            recent_in_catalog = (
                sum(len(key_to_idxs.get(k, ())) for k in self._recent_channel_ids)
                if self._recent_channel_ids
                else 0
            )
        else:
            recent_set = set(self._recent_channel_ids)
            fav_total = sum(1 for ch in self._channels if ch.key in fav_set) if fav_set else 0
            recent_in_catalog = sum(1 for ch in self._channels if ch.key in recent_set) if recent_set else 0
        kw = self.search_edit.text().strip() if hasattr(self, "search_edit") else ""
        cat_data = str(self.category_combo.currentData() or "") if hasattr(self, "category_combo") else ""
        cat_label = self.category_combo.currentText().strip() if cat_data else ""
        country_data = str(self.country_combo.currentData() or "") if hasattr(self, "country_combo") else ""
        country_label = self.country_combo.currentText().strip() if country_data else ""

        if total == 0:
            self._live_empty_mode = "no_channels"
            title = "尚未加载频道"
            sub = "当前可选 0 个频道 · 请选择地区频道源或导入自定义订阅"
            act = "选择地区频道源"
            sec = ""
            icon = "tv"
        elif recent_active and recent_in_catalog == 0:
            self._live_empty_mode = "empty_recent"
            title = "暂无最近常看记录"
            sub = f"当前可选 0 个 · 共 {total} 个频道可浏览，播放任意频道后会自动记录"
            act = "浏览全部频道"
            sec = ""
            icon = "history"
        elif recent_active:
            self._live_empty_mode = "filtered_recent"
            title = "当前筛选下没有匹配的最近常看频道"
            sub = f"当前可选 0 个 · 最近常看 {recent_in_catalog} 个 / 共 {total} 个频道"
            act = "查看全部最近常看"
            sec = "浏览全部频道"
            icon = "history"
        elif avail_mode == "favorite" and fav_total == 0:
            self._live_empty_mode = "empty_favorites"
            title = "还没有收藏频道"
            sub = f"当前可选 0 个 · 共 {total} 个频道可浏览，点击频道星标即可加入收藏"
            act = "浏览全部频道"
            sec = ""
            icon = "star"
        elif avail_mode == "favorite":
            self._live_empty_mode = "filtered_favorites"
            title = "当前筛选下没有匹配的收藏频道"
            sub = f"当前可选 0 个 · 已收藏 {fav_total} 个 / 共 {total} 个频道"
            act = "查看全部收藏"
            sec = "浏览全部频道"
            icon = "star"
        elif kw:
            self._live_empty_mode = "filtered_empty"
            title = "没有匹配的频道"
            sub = f"当前可选 0 个 · 共 {total} 个频道，未找到与「{kw}」匹配的频道"
            act = "清空筛选条件"
            sec = ""
            icon = "search"
        else:
            self._live_empty_mode = "scope_empty"
            if cat_label:
                title = f"当前分类「{cat_label}」暂无频道"
            elif country_label:
                title = f"当前地区「{country_label}」暂无频道"
            else:
                title = "当前筛选范围暂无频道"
            sub = f"当前可选 0 个 · 共 {total} 个频道，可切回全部浏览"
            act = "浏览全部频道"
            sec = ""
            icon = "tv"

        if hasattr(self, "channel_empty_state"):
            self.channel_empty_state.set_content(
                title,
                sub,
                icon_name=icon,
                action_text=act,
                secondary_text=sec,
            )
        if hasattr(self, "placeholder") and hasattr(self.placeholder, "set_guidance"):
            self.placeholder.set_guidance(title, sub, action_text=act)
        if hasattr(self, "show_all_btn"):
            self.show_all_btn.setText(act)
        detail = f"当前可选 0 个 · 共 {total} 个频道" if total > 0 else "选择左侧地区源"
        return title, detail, act

    def _toggle_row_favorite(self, channel: LiveChannel) -> None:
        self.channel_list._suppress_auto_scroll = True
        try:
            for index in range(self.channel_list.count()):
                entry = self.channel_list.item(index)
                if entry.data(Qt.UserRole) == channel.key:
                    self.channel_list.setCurrentItem(entry)
                    break
        finally:
            self.channel_list._suppress_auto_scroll = False
        self.toggle_favorite(channel)

    def toggle_favorite(self, channel: LiveChannel) -> None:
        active = self.health_store.toggle_favorite(channel.key)
        self._set_status(f"已{'收藏' if active else '取消收藏'}「{channel.name}」。")
        mode = self.availability_combo.currentData() or "all"
        self._sync_favorite_pill_ui()
        self._rebuild_recent_strip()
        # Preserve row order & scroll position while mid-list browsing; pin immediately when at top of list.
        keep_order = bool(mode != "favorite" and (self._is_browsing_channel_list() or self._is_scrollbar_dragging()))
        self._apply_filters(preserve_scroll=True, preserve_order=keep_order)

    def toggle_current_favorite(self) -> None:
        if self._current_channel is not None:
            self.toggle_favorite(self._current_channel)

    def copy_diagnostics(self) -> None:
        from PySide6.QtWidgets import QApplication

        channel = self._current_channel
        if channel is None:
            return
        record = self._active_health(channel)
        status = self._channel_status(channel)
        latency = f"{record.latency_ms} ms" if (record is not None and record.latency_ms > 0) else "未知"
        lines = [
            f"频道：{channel.name}", f"来源：{channel.provider}",
            f"状态：{self._status_label(status)}",
            f"错误：{self._safe_text(self._failure_message or (record.last_error if record else '') or '无')}",
            f"检测时间：{self._format_time(record.checked_at if record else 0)}",
            f"延迟：{latency}",
        ]
        QApplication.clipboard().setText("\n".join(lines))

    def _compute_channel_health_counts(self) -> tuple[int, int, int]:
        """Compute ``(available, unknown, unavailable)`` in O(min(N, len(health_map))) even at 37,702 channels."""
        channels = self._channels
        total = len(channels)
        if total == 0:
            return 0, 0, 0
        if self._health_store is None and self._health_store_worker is not None:
            health_map: dict[str, LiveHealth] = {}
        else:
            health_map = self.health_store.all()
        now_ts = self._now()
        search_idx = self._ready_search_index()
        if search_idx is None:
            if not health_map:
                yt_cnt = sum(1 for ch in channels if ch.source_type == "youtube_live")
                return yt_cnt, total, 0
            unknown_statuses = {LiveHealthStatus.UNKNOWN, LiveHealthStatus.CHECKING}
            unavail_statuses = {
                LiveHealthStatus.UNSTABLE,
                LiveHealthStatus.FAILED,
                LiveHealthStatus.RESTRICTED,
                LiveHealthStatus.AUTH_REQUIRED,
            }
            available = 0
            unknown = 0
            unavailable = 0
            for ch in channels:
                rec = health_map.get(ch.key)
                active = bool(rec is not None and rec.checked_at > 0 and rec.expires_at > now_ts)
                status = rec.status if active else LiveHealthStatus.UNKNOWN
                if status in unknown_statuses:
                    unknown += 1
                if status in unavail_statuses:
                    unavailable += 1
                if ch.source_type == "youtube_live":
                    if not active or (rec is not None and rec.is_candidate(now_ts)):
                        available += 1
                elif ch.source_type in {"hls", "stream"} and rec is not None and rec.is_candidate(now_ts):
                    available += 1
            return available, unknown, unavailable
        yt_indices = search_idx.youtube_indices
        if not health_map:
            return len(yt_indices), total, 0
        unknown_statuses = {LiveHealthStatus.UNKNOWN, LiveHealthStatus.CHECKING}
        unavail_statuses = {
            LiveHealthStatus.UNSTABLE,
            LiveHealthStatus.FAILED,
            LiveHealthStatus.RESTRICTED,
            LiveHealthStatus.AUTH_REQUIRED,
        }
        # Start with baseline assuming every channel has no record in health_map:
        # all are UNKNOWN; youtube_live channels are available by default.
        available = len(yt_indices)
        unknown = total
        unavailable = 0
        key_to_idxs = search_idx.key_to_indices
        for key, rec in health_map.items():
            idxs = key_to_idxs.get(key)
            if not idxs:
                continue
            active = rec.checked_at > 0 and rec.expires_at > now_ts
            status = rec.status if active else LiveHealthStatus.UNKNOWN
            is_cand = rec.is_candidate(now_ts)
            for idx in idxs:
                ch = channels[idx]
                is_yt = idx in yt_indices
                if status not in unknown_statuses:
                    unknown -= 1
                if status in unavail_statuses:
                    unavailable += 1
                if is_yt:
                    if active and not is_cand:
                        available -= 1
                elif ch.source_type in {"hls", "stream"} and is_cand:
                    available += 1
        return available, unknown, unavailable

    def _update_stage_panel(self) -> None:
        empty_title, empty_detail, _empty_act = self._sync_live_empty_guidance()
        if not hasattr(self, "stage_title"):
            return
        channels = self._channels
        available, unknown, unavailable = self._compute_channel_health_counts()
        current = self._current_channel
        record = self._active_health(current)
        probing = bool(self._probe_workers) and self._probe_total > 0
        if current is not None:
            self.stage_title.setText(f"{current.name}  ·  {current.country}")
            if self._is_resolving_youtube:
                self.stage_detail.setText("状态：正在解析高清直播流…")
            else:
                bits = [f"状态：{self._status_label(self._channel_status(current))}"]
                if self._startup_latency:
                    bits.append(f"起播 {self._startup_latency:.1f}s")
                if record is not None:
                    if record.resolution or record.codec:
                        bits.append(f"{record.resolution or ''} {record.codec or ''}".strip())
                    if record.bitrate:
                        bits.append(f"{record.bitrate // 1000} kbps" if record.bitrate >= 1000 else f"{record.bitrate}")
                    if record.verified_at:
                        bits.append(f"最近验证：{self._format_time(record.verified_at)}")
                    if record.last_error:
                        bits.append(f"原因：{self._safe_text(record.last_error)}")
                if self._media_info:
                    bits.append(self._media_info)
                if self._failure_message:
                    bits.append(self._safe_text(self._failure_message))
                self.stage_detail.setText(" · ".join(bits))
        elif probing:
            self.stage_title.setText("正在后台测速")
            self.stage_detail.setText(
                f"进度 {min(self._probe_progress[0], self._probe_total)} / {self._probe_total} · "
                f"可选择频道播放，可用台将在测速后置顶。"
            )
        elif channels and not self._visible_channels:
            self.stage_title.setText(empty_title or "暂无匹配频道")
            self.stage_detail.setText(empty_detail or f"当前可选 0 个 · 共 {len(channels)} 个频道")
        elif channels:
            self.stage_title.setText(f"已加载 {len(channels)} 个频道")
            self.stage_detail.setText(f"可用 {available} · 未检测 {unknown} · 不可用 {unavailable}")
        else:
            self.stage_title.setText("尚未加载频道")
            self.stage_detail.setText("选择左侧地区源")
        self.first_available_btn.setVisible(
            not probing and current is None and bool(self._visible_channels)
        )
        if hasattr(self, "resume_last_btn"):
            has_resume = (not probing) and (current is None) and (self._last_watched_channel is not None)
            self.resume_last_btn.setVisible(has_resume)
            if has_resume and self._last_watched_channel is not None:
                self.resume_last_btn.setText(f"恢复：{self._last_watched_channel.name[:10]}")
        for button in (self.reprobe_btn, self.show_all_btn):
            button.setVisible(not probing and current is None)
        for button in (self.retry_btn, self.next_available_btn, self.diagnostic_btn):
            button.setVisible(current is not None)
        self.favorite_btn.setVisible(current is not None)
        if hasattr(self, "stop_back_btn"):
            self.stop_back_btn.setVisible(
                current is not None or self.stage.currentWidget() is not self.placeholder
            )
        if current is not None:
            self.favorite_btn.setText("取消收藏" if self.health_store.is_favorite(current.key) else "收藏频道")
        self.reprobe_btn.setEnabled(bool(channels))
        self.first_available_btn.setEnabled(available > 0)
        self.next_available_btn.setEnabled(bool(channels))
        self._sync_stage_control_bar()
        self._update_epg_and_detail_cards()

    def _get_epg_snapshot(self, channel: LiveChannel, *, now_ts: float | None = None):
        ts = self._now() if now_ts is None else float(now_ts)
        svc = self.epg_service
        get_snap = getattr(svc, "get_snapshot", None)
        if not callable(get_snap):
            return SimpleNamespace(
                now_playing=None,
                next_playing=None,
                logo_url=str(getattr(channel, "logo", "") or ""),
                matched_id="",
                has_schedule=False,
                now_detail_text=NO_EPG_TEXT,
                next_detail_text="暂无后续节目",
            )
        try:
            return get_snap(channel, now_ts=ts)
        except TypeError:
            return get_snap(channel)

    @staticmethod
    def _format_epg_remaining(remaining_sec: float) -> str:
        rem = float(remaining_sec or 0.0)
        if rem <= 0.0:
            return ""
        rem_min = max(1, int(math.ceil(rem / 60.0)))
        return f"剩余 {rem_min} 分钟"

    def _place_fs_epg_bar(self) -> None:
        bar = self.__dict__.get("_fs_epg_bar")
        if not _qt_valid(bar):
            return
        bar.adjustSize()
        stage_w = max(240, self.stage.width())
        max_w = max(220, min(520, stage_w - 48))
        w = min(max_w, max(220, bar.sizeHint().width()))
        h = max(34, bar.sizeHint().height())
        local_x = max(12, (stage_w - w) // 2)
        top_offset = 10
        player = self._player
        top_bar = getattr(player, "_top_bar", None) if _qt_valid(player) else None
        if _qt_valid(top_bar) and top_bar.isVisible():
            top_offset = max(10, top_bar.height() + 6)
        gpos = self.stage.mapToGlobal(QPoint(local_x, top_offset))
        bar.setGeometry(gpos.x(), gpos.y(), w, h)

    def _sync_fs_epg_bar_visibility(self) -> None:
        if (
            self._closed
            or self._page_hidden
            or not self.isVisible()
            or self._is_window_minimized()
            or not self._fullscreen
            or not self._fs_epg_has_content
        ):
            bar = self.__dict__.get("_fs_epg_bar")
            if _qt_valid(bar):
                bar.hide()
            return
        player = self._player
        top_bar = getattr(player, "_top_bar", None) if _qt_valid(player) else None
        if _qt_valid(top_bar) and not top_bar.isVisible():
            bar = self.__dict__.get("_fs_epg_bar")
            if _qt_valid(bar):
                bar.hide()
            return
        bar = self._ensure_fs_epg_bar()
        title_lbl = self.__dict__.get("_fs_epg_title_lbl")
        prog_bar = self.__dict__.get("_fs_epg_progress_bar")
        if _qt_valid(title_lbl):
            title_lbl.setText(self._fs_epg_title_text)
        if _qt_valid(prog_bar):
            prog_bar.set_progress(self._fs_epg_progress_val)
        self._place_fs_epg_bar()
        bar.show()
        bar.raise_()

    def _update_fullscreen_epg_bar(
        self,
        target: LiveChannel | None,
        snap,
        *,
        now_ts: float,
    ) -> None:
        now_prog = snap.now_playing if snap is not None else None
        if target is None or now_prog is None:
            self._fs_epg_has_content = False
            self._fs_epg_title_text = ""
            self._fs_epg_progress_val = -1.0
            bar = self.__dict__.get("_fs_epg_bar")
            if _qt_valid(bar):
                title_lbl = self.__dict__.get("_fs_epg_title_lbl")
                prog_bar = self.__dict__.get("_fs_epg_progress_bar")
                if _qt_valid(title_lbl):
                    title_lbl.setText("")
                if _qt_valid(prog_bar):
                    prog_bar.set_progress(-1.0)
                bar.hide()
            return
        rem_txt = self._format_epg_remaining(float(now_prog.stop_ts) - now_ts)
        title_txt = f"{now_prog.title} · {rem_txt}" if rem_txt else now_prog.title
        prog_val = now_prog.progress_at(now_ts)
        self._fs_epg_title_text = title_txt
        self._fs_epg_progress_val = prog_val
        self._fs_epg_has_content = True
        bar = self.__dict__.get("_fs_epg_bar")
        if _qt_valid(bar):
            title_lbl = self.__dict__.get("_fs_epg_title_lbl")
            prog_bar = self.__dict__.get("_fs_epg_progress_bar")
            if _qt_valid(title_lbl):
                title_lbl.setText(title_txt)
            if _qt_valid(prog_bar):
                prog_bar.set_progress(prog_val)
        self._sync_fs_epg_bar_visibility()

    def _on_epg_tick(self) -> None:
        """Visible-only 15s EPG ticker: refreshes remaining minutes, programme rollovers & fullscreen EPG bar."""
        if self._closed or self._page_hidden or not self.isVisible() or self._is_window_minimized():
            if _qt_valid(self._epg_tick_timer):
                self._epg_tick_timer.stop()
            return
        now_ts = self._now()
        self._update_epg_and_detail_cards(now_ts=now_ts)
        model = getattr(self, "_channel_model", None)
        if model is not None and hasattr(model, "update_epg_rows") and self._visible_channels:
            model.update_epg_rows(self._get_epg_snapshot, now_ts)
            for lv in (getattr(self, "channel_list", None), self.__dict__.get("_fs_channel_list")):
                if _qt_valid(lv) and lv.isVisible() and _qt_valid(lv.viewport()):
                    lv.viewport().update()

    def _update_epg_and_detail_cards(self, *, now_ts: float | None = None) -> None:
        if not hasattr(self, "epg_now_lbl"):
            return
        cur_ts = self._now() if now_ts is None else float(now_ts)
        target = self._current_channel
        if target is None:
            focused = self._focused_channel
            if focused is not None and focused in self._visible_channels:
                target = focused
            else:
                target = self.selected_channel()
        if target is None:
            self.epg_now_lbl.setText(f"正在播出 · {NO_EPG_TEXT}")
            self.epg_progress_bar.set_progress(-1.0)
            self.epg_next_lbl.setText("接下来 · 暂无后续节目")
            if hasattr(self, "epg_remind_btn"):
                self.epg_remind_btn.setEnabled(False)
                self.epg_remind_btn.setText("预约提醒 / 录制")
            self.detail_res_lbl.setText("分辨率：--")
            self.detail_bitrate_lbl.setText("码率：--")
            self.detail_latency_lbl.setText("延迟：--")
            self.detail_route_lbl.setText("线路：--")
            self._update_fullscreen_epg_bar(None, None, now_ts=cur_ts)
            return
        is_non_tv = self._is_radio_channel(target) or str(target.key or "").startswith("fl-webcams-")
        if is_non_tv:
            if self._is_radio_channel(target):
                self.epg_now_lbl.setText("正在播出 · 实时电台广播")
            else:
                self.epg_now_lbl.setText("正在播出 · 实时实景镜头")
            self.epg_progress_bar.set_progress(-1.0)
            self.epg_next_lbl.setText("接下来 · 24 小时全天直播")
            if hasattr(self, "epg_remind_btn"):
                self.epg_remind_btn.setEnabled(False)
                self.epg_remind_btn.setText("预约提醒 / 录制")
            self._update_fullscreen_epg_bar(target, None, now_ts=cur_ts)
        else:
            snap = self._get_epg_snapshot(target, now_ts=cur_ts)
            if snap.now_playing is not None:
                prog = snap.now_playing.progress_at(cur_ts)
                rem_txt = self._format_epg_remaining(float(snap.now_playing.stop_ts) - cur_ts)
                now_detail = f"{snap.now_detail_text} · {rem_txt}" if rem_txt else snap.now_detail_text
                self.epg_now_lbl.setText(f"正在播出 · {now_detail}")
                self.epg_progress_bar.set_progress(prog)
            else:
                self.epg_now_lbl.setText(f"正在播出 · {NO_EPG_TEXT}")
                self.epg_progress_bar.set_progress(-1.0)
            self.epg_next_lbl.setText(f"接下来 · {snap.next_detail_text}")
            if hasattr(self, "epg_remind_btn"):
                if snap.next_playing is not None:
                    rem_key = f"{target.key}:{int(snap.next_playing.start_ts)}"
                    scheduled = rem_key in self._epg_reminders
                    self.epg_remind_btn.setEnabled(True)
                    self.epg_remind_btn.setText("已预约 ✓" if scheduled else "预约提醒 / 录制")
                else:
                    self.epg_remind_btn.setEnabled(False)
                    self.epg_remind_btn.setText("预约提醒 / 录制")
            self._update_fullscreen_epg_bar(target, snap, now_ts=cur_ts)

        rec = self._active_health(target)
        # Resolution + codec (strictly clean resolution & codec, never prefetch % or throughput)
        norm_res = _normalize_res_label(rec.resolution) if rec is not None else ""
        codec_txt = _normalize_codec_label(rec.codec) if rec is not None else ""
        live_bitrate_bps = 0
        if target is self._current_channel:
            live_res, live_codec, live_bitrate_bps = self._collect_live_player_metrics()
            if not norm_res and live_res:
                norm_res = _normalize_res_label(live_res)
            if not codec_txt and live_codec:
                codec_txt = _normalize_codec_label(live_codec)
        res_txt = " · ".join(part for part in (norm_res, codec_txt) if part) or "--"
        self.detail_res_lbl.setText(f"分辨率：{res_txt}")

        # Bitrate (prefer live player's decoded Audio/Video bitrate over initial proxy burst measurement)
        bitrate_bps = live_bitrate_bps if (target is self._current_channel and live_bitrate_bps > 0) else 0
        if bitrate_bps <= 0 and rec is not None:
            bitrate_bps = int(rec.bitrate or 0)
        self.detail_bitrate_lbl.setText(f"码率：{_format_bitrate_bps(bitrate_bps)}")

        # Latency + startup
        lat_bits: list[str] = []
        if rec is not None and rec.latency_ms > 0:
            lat_bits.append(f"{rec.latency_ms} ms")
        if target is self._current_channel and self._startup_latency > 0:
            lat_bits.append(f"起播 {self._startup_latency:.1f}s")
        self.detail_latency_lbl.setText(f"延迟：{' · '.join(lat_bits) if lat_bits else '--'}")

        # Route / line + transport
        if target.source_type == "youtube_live":
            transport = "代理" if self._live_proxy_url() else "直连"
            self.detail_route_lbl.setText(f"线路：原生解析 · {transport}")
        else:
            anchor = (
                self._failover_anchor_channel
                if (target is self._current_channel and self._failover_anchor_channel is not None)
                else target
            )
            same_station = self._station_candidates_for(anchor)
            total_lines = max(1, len(same_station))
            line_idx = 1
            for i, ch in enumerate(same_station, start=1):
                if ch.key == target.key or ch.url == target.url:
                    line_idx = i
                    break
            transport = (
                "需代理" if getattr(target, "requires_proxy", False)
                else ("代理" if self._live_proxy_url() else "直连")
            )
            self.detail_route_lbl.setText(f"线路：{line_idx}/{total_lines} · {transport}")

    def set_fullscreen_mode(self, active: bool) -> None:
        active = bool(active)
        self._fullscreen = active
        if not active:
            fs_drawer = self.__dict__.get("_fs_drawer")
            if _qt_valid(fs_drawer):
                fs_drawer.hide()
        for widget in (
            self._header, self._directory, self.channel_list,
            self.source_region_combo, self.search_edit, self.country_combo, self.category_combo, self.availability_combo,
            self._quick_filter_bar, self.recent_filter_pill, self.favorite_filter_pill,
            self.auto_failover_check, self.hide_dead_check, self.live_proxy_check, self.audio_only_check,
        ):
            if _qt_valid(widget):
                widget.setVisible(not active)
        if hasattr(self, "recent_strip_wrap") and _qt_valid(self.recent_strip_wrap):
            self.recent_strip_wrap.setVisible((not active) and bool(self._recent_channel_ids))
        if hasattr(self, "loading_pulse_bar"):
            self.loading_pulse_bar.setVisible((not active) and self._is_loading_catalog)
        if hasattr(self, "_policy_toggle_btn"):
            self._policy_toggle_btn.setVisible(not active)
        if hasattr(self, "_policy_panel"):
            pol_open = bool(getattr(self, "_policy_toggle_btn", None) and self._policy_toggle_btn.isChecked())
            self._policy_panel.setVisible((not active) and pol_open)
        self._region_bar.hide()
        self.status_lbl.setVisible(not active)
        if hasattr(self, "stage_ctrl_bar") and _qt_valid(self.stage_ctrl_bar):
            self.stage_ctrl_bar.setVisible(not active)
        self.stage_panel.setVisible(not active)
        self._sync_stage_control_bar()
        self._root_layout.setContentsMargins(0, 0, 0, 0) if active else self._root_layout.setContentsMargins(16, 8, 16, 10)
        self._root_layout.setSpacing(0 if active else 6)
        if hasattr(self, "_player_layout"):
            self._player_layout.setContentsMargins(0, 0, 0, 0) if active else self._player_layout.setContentsMargins(6, 0, 0, 0)
        player = self._player
        if player is not None:
            if hasattr(player, "set_fullscreen_state") and player.is_fullscreen != active:
                player.set_fullscreen_state(active)
            top_back = getattr(player, "top_back_btn", None)
            if top_back is not None:
                top_back.setVisible(active)
        if active and player is not None:
            self.stage.setCurrentWidget(player)
        self._update_epg_and_detail_cards()
        self._sync_fs_epg_bar_visibility()

    def _on_player_fullscreen_toggled(self, active: bool) -> None:
        if not active:
            self._fullscreen_exit_emitted = True
        self.set_fullscreen_mode(active)
        self.fullscreen_requested.emit(bool(active))

    def exit_fullscreen(self) -> None:
        was_fullscreen = self._fullscreen
        self._fullscreen_exit_emitted = False
        if self._player is not None and hasattr(self._player, "exit_fullscreen"):
            self._player.exit_fullscreen()
        self.set_fullscreen_mode(False)
        if was_fullscreen and not self._fullscreen_exit_emitted:
            self.fullscreen_requested.emit(False)

    def stop_playback(self, *, keep_fullscreen: bool = False, _switching: bool = False) -> None:
        release_media_focus("live")
        self._cancel_yt_resolve()
        self._failover_watchdog.stop()
        self._playback_confirmed = False
        self._is_paused = False
        self._hover_prewarm_timer.stop()
        self._hover_prewarm_target = None
        if not _switching:
            self._hide_failover_banner()
            self._station_all_failed = False
        if _qt_valid(self._player):
            if callable(getattr(self._player, "is_recording", None)) and self._player.is_recording():
                self.stop_recording_async(cancel=False)
            proxy_obj = getattr(self._player, "_proxy", None)
            cancel_fn = getattr(proxy_obj, "cancel_stream", None) if proxy_obj is not None else None
            if callable(cancel_fn):
                seen_urls: set[str] = set()
                for attr in ("_cur_proxy_url", "_base_live_proxy_url"):
                    u = str(getattr(self._player, attr, "") or "").strip()
                    if u and u not in seen_urls:
                        seen_urls.add(u)
                        try:
                            cancel_fn(u)
                        except (RuntimeError, OSError, ValueError) as exc:
                            _LOG.debug("cancel live proxy stream failed: %s", exc)
            try:
                self._player.stop_playback(keep_fullscreen=keep_fullscreen)
            except TypeError:
                self._player.stop_playback()
        stage_changed = False
        if not keep_fullscreen and self.stage.currentWidget() is not self.placeholder:
            self.stage.setCurrentWidget(self.placeholder)
            stage_changed = True
        elif hasattr(self, "_audio_only_card") and self.stage.currentWidget() is self._audio_only_card:
            self.stage.setCurrentWidget(self.placeholder)
            stage_changed = True
        was_active = (
            self._current_channel is not None
            or self._player_generation != -1
            or bool(self._failure_message)
            or stage_changed
        )
        self._player_generation = -1
        self._current_channel = None
        self._failure_message = ""
        if _switching:
            return
        if was_active:
            if not getattr(self, "_closed", False) and self._visible_channels:
                # Drop the "now playing" highlight from the list once playback is stopped.
                self._apply_filters(preserve_scroll=True, preserve_order=True)
            self._set_status("直播已停止。")
            self._update_stage_panel()

    def pause_if_playing(self) -> None:
        if getattr(self, "_closed", False):
            return
        self._is_paused = True
        self._cancel_yt_resolve()
        self._failover_watchdog.stop()
        self._hover_prewarm_timer.stop()
        self._hover_prewarm_target = None
        self._auto_switch_hops = MAX_AUTO_SWITCH_HOPS
        player = getattr(self, "_player", None)
        if not _qt_valid(player):
            return
        for tname in ("_load_watchdog", "_stall_timer", "_save_timer", "_fs_hide_timer", "_boost_hold_timer"):
            tmr = getattr(player, tname, None)
            if _qt_valid(tmr):
                try:
                    tmr.stop()
                except (RuntimeError, AttributeError) as exc:
                    _LOG.debug("stop player timer %s failed: %s", tname, exc)
        try:
            is_playing_fn = getattr(player, "is_playing", None)
            was_playing = bool(callable(is_playing_fn) and is_playing_fn())
            pause_fn = getattr(player, "pause_if_playing", None)
            if callable(pause_fn):
                pause_fn()
                if was_playing:
                    self._set_status("直播已暂停")
            elif was_playing:
                toggle_fn = getattr(player, "toggle_play", None)
                if callable(toggle_fn):
                    toggle_fn()
                self._set_status("直播已暂停")
        except RuntimeError as exc:
            _LOG.debug("pause live player failed: %s", exc)
        self._sync_stage_control_bar()

    def _has_active_pip(self) -> bool:
        if not self._pip_keep_alive or not _qt_valid(self):
            return False
        try:
            win = self.window()
        except RuntimeError:
            return False
        if _qt_valid(win) and win is not self:
            fn = getattr(win, "_is_pip_keeping", None)
            if callable(fn):
                try:
                    return bool(fn("live"))
                except (RuntimeError, TypeError, AttributeError) as exc:
                    _LOG.debug("query pip state failed: %s", exc)
                    return False
        return bool(self._pip_keep_alive)

    def search_keyword(self, keyword: str) -> None:
        self._switch_side_tab(0)
        self.search_edit.setText(keyword)
        self._apply_filters()
        self.search_edit.setFocus()

    def _dismiss_transient_popups(self) -> None:
        """Hide all transient tooltips, menus, OSDs, and drawers before page hide/teardown (0 orphan popups)."""
        if QApplication.instance() is not None:
            try:
                QToolTip.hideText()
            except RuntimeError as exc:
                _LOG.debug("hide tooltip failed: %s", exc)
        for attr in ("_keypad_osd", "_stage_osd", "_fs_epg_bar", "_fs_drawer", "failover_banner"):
            ov = self.__dict__.get(attr)
            if _qt_valid(ov):
                try:
                    ov.hide()
                except RuntimeError as exc:
                    _LOG.debug("hide overlay %s failed: %s", attr, exc)
        if _qt_valid(self):
            try:
                for menu in self.findChildren(QMenu):
                    if _qt_valid(menu):
                        menu.hide()
                        menu.close()
            except RuntimeError as exc:
                _LOG.debug("dismiss child menus failed: %s", exc)
        if _qt_valid(self._player) and not self._has_active_pip():
            for p_attr in ("_osd", "_subtitle_overlay", "_scrub_bubble_popup", "_scrub_bubble"):
                pop = getattr(self._player, p_attr, None)
                if _qt_valid(pop):
                    try:
                        pop.hide()
                    except RuntimeError as exc:
                        _LOG.debug("hide player overlay %s failed: %s", p_attr, exc)

    def _all_page_timers(self) -> tuple[QTimer, ...]:
        """Return all named LiveHubPage QTimers plus any scheduled EPG reminder timers."""
        timers: list[QTimer] = [
            self._probe_timer,
            self._hover_prewarm_timer,
            self._bg_health_timer,
            self._epg_tick_timer,
            self._seed_load_timer,
            self._keypad_timer,
            self._rec_monitor_timer,
            self._failover_watchdog,
            self._failover_banner_timer,
            self._epg_refresh_timer,
        ]
        for entry in self._epg_reminders.values():
            tmr = entry.get("timer")
            if isinstance(tmr, QTimer):
                timers.append(tmr)
        return tuple(timers)

    def _has_active_recorders(self) -> bool:
        if any(getattr(r, "active", False) for r in self._scheduled_recorders):
            return True
        player = self._player
        return bool(player is not None and getattr(player, "_recorder", None) is not None)

    def _stop_all_ui_timers(self) -> None:
        timers = list(self._all_page_timers())
        sdt = getattr(self, "_search_debounce_timer", None)
        if isinstance(sdt, QTimer) and sdt not in timers:
            timers.append(sdt)
        for tmr in timers:
            if not _qt_valid(tmr):
                continue
            try:
                tmr.stop()
            except RuntimeError as exc:
                _LOG.debug("stop ui timer failed: %s", exc)

    def _resume_epg_reminders_on_show(self) -> None:
        if not self._epg_reminders or self._closed:
            return
        now = self._now()
        expired_keys: list[str] = []
        for rem_key, entry in list(self._epg_reminders.items()):
            prog = entry.get("program")
            tmr = entry.get("timer")
            if prog is None or tmr is None:
                expired_keys.append(rem_key)
                continue
            stop_ts = float(getattr(prog, "stop_ts", 0.0) or 0.0)
            start_ts = float(getattr(prog, "start_ts", 0.0) or 0.0)
            if stop_ts > 0.0 and stop_ts <= now:
                expired_keys.append(rem_key)
                continue
            delay_ms = max(0, min(2_147_483_647, int(round((start_ts - now) * 1000))))
            try:
                if not tmr.isActive():
                    tmr.start(delay_ms)
            except RuntimeError:
                expired_keys.append(rem_key)
        for rem_key in expired_keys:
            self._cancel_epg_reminder(rem_key, silent=True)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._page_hidden = True
        self._bg_health_paused_for_minimize = False
        if self._closed:
            super().hideEvent(event)
            return
        if self._seed_load_timer.isActive() and not self._channels:
            self._seed_loaded = False
        if self._epg_refresh_timer.isActive():
            self._epg_refresh_pending_on_show = True
        has_pip = self._has_active_pip()
        if has_pip and (self._failover_watchdog.isActive() or (self._is_current_playback() and not self._is_paused)):
            self._resume_watchdog_on_show = True
        else:
            self._resume_watchdog_on_show = False
        self._keypad_buffer = ""
        self._hover_prewarm_target = None
        self._viewport_probe_gen += 1
        self._stage_osd_gen += 1
        self._stop_all_ui_timers()
        self._cancel_load()
        if not has_pip:
            self.stop_playback()
        self._cancel_probe()
        self._dismiss_transient_popups()
        stop_animations_for(self)
        self._update_stage_panel()
        super().hideEvent(event)

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._page_hidden = True
        self._bg_health_paused_for_minimize = False
        self._epg_refresh_pending_on_show = False
        self._resume_watchdog_on_show = False
        self._unhook_player_media_state()
        if _qt_valid(self._watched_window):
            try:
                self._watched_window.removeEventFilter(self)
            except RuntimeError as exc:
                _LOG.debug("remove window event filter on shutdown failed: %s", exc)
        self._watched_window = None
        release_media_focus("live")
        self._keypad_buffer = ""
        self._hover_prewarm_target = None
        self._viewport_probe_gen += 1
        self._stage_osd_gen += 1
        self._stop_all_ui_timers()
        self._stop_scheduled_recorders()
        if hasattr(self, "loading_pulse_bar"):
            self.loading_pulse_bar.shutdown()
        self._dismiss_transient_popups()
        stop_animations_for(self)
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()
        safe_disconnect(studio_theme.theme_changed, self._refresh_theme_icons)
        hs_wk = self._health_store_worker
        self._health_store_worker = None
        if hs_wk is not None:
            hs_wk.cancel()
            disconnect_all(hs_wk.done)
            release(hs_wk)
        self._cancel_load()
        self._cancel_index_build()
        self._cancel_probe()
        self._cancel_yt_resolve()
        for worker in list(self._record_finalize_workers):
            disconnect_all(worker.done)
            release(worker)
        self._record_finalize_workers.clear()
        self.stop_playback()
        hs = self._health_store
        if hs is not None:
            close_hs = getattr(hs, "close", None)
            if callable(close_hs):
                try:
                    close_hs()
                except (OSError, RuntimeError, ValueError) as exc:
                    _LOG.debug("health_store close on shutdown failed: %s", exc)
        epg_svc = self._epg_service
        if epg_svc is not None:
            shutdown_epg = getattr(epg_svc, "shutdown", None)
            if callable(shutdown_epg):
                try:
                    shutdown_epg()
                except (RuntimeError, OSError) as exc:
                    _LOG.debug("epg_service shutdown failed: %s", exc)
        if _qt_valid(self._player):
            shutdown = getattr(self._player, "shutdown", None)
            if callable(shutdown):
                shutdown()
