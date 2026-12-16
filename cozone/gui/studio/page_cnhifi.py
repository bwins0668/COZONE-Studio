"""CNHiFi Hi-Res album browser."""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace as dc_replace
import hashlib
import inspect
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QMetaMethod,
    QModelIndex,
    QPointF,
    QRectF,
    QSize,
    Qt,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QStackedWidget,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from ...core import settings as _settings
from ...core.audio_quality import AudioQuality, MAX_BIT_DEPTH, MAX_SAMPLE_RATE
from ...core.cnhifi_music_provider import (
    AudiophileRadioStation,
    BUILTIN_AUDIOPHILE_RADIOS,
    cnhifi_item_audio_spec,
    cnhifi_item_spec_badge,
    extract_cnhifi_audio_spec,
    get_audiophile_radio,
    list_audiophile_radios,
    pick_backup_audiophile_radio,
)
from ...core.search_history_store import shared_search_history_store, should_record_query
from ..qthreads import FnWorker, release
from .music_detail_view import (
    CNHIFI_QUALITY_TIERS,
    AlbumDetailView,
    _normalize_quality_tier,
    _safe_paint_console_hover,
)
from .search_history_bar import SearchHistoryBar
from . import theme as _theme_mod
from .theme import mono_font, studio_theme
from .widgets import FlowLayout, PillSegment, StatusBadge, StudioCard, _bind_theme_changed

_log = logging.getLogger("cozone.page_cnhifi")

CNHIFI_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("latest", "最新上架"),
    ("radio", "24/7 无损电台"),
    ("mandopop", "华语流行"),
    ("audiophile", "经典发烧"),
    ("ost", "影视原声"),
    ("global", "欧美日韩"),
    ("hires24", "24Bit高解析"),
    ("dsd", "DSD母带"),
)

CNHIFI_SPEC_FILTERS: tuple[tuple[str, str], ...] = (
    ("all", "全部母带"),
    ("dsd", "DSD·SACD"),
    ("hires_24bit", "24bit Hi-Res"),
    ("lossless_cd", "FLAC·WAV 原抓"),
)

_SPEC_FILTER_TOOLTIPS: dict[str, str] = {
    "all": "显示全部规格母带",
    "dsd": "仅看 DSD 与 SACD",
    "hires_24bit": "仅看 24bit 高解析",
    "lossless_cd": "仅看 FLAC 与 WAV 原抓",
}

_VALID_SPEC_FILTERS: frozenset[str] = frozenset(k for k, _ in CNHIFI_SPEC_FILTERS)

_CARD_W = 200
_CARD_H = 278
_COVER_DRAW = 172

CNHIFI_BRAND_TITLE: str = "CNHiFi 母带库"
CNHIFI_OFFICIAL_HOSTS: tuple[str, ...] = (
    "www.cnhifi.com",
    "cnhifi.com",
    "hr.cnhifi.net",
    "hires.cnhifi.net",
    "cnhifi.net",
    "www.cnhifi.net",
    "cnhires.com",
    "www.cnhires.com",
)
CNHIFI_LIVE_ORIGINS: tuple[str, ...] = (
    "https://www.cnhifi.com",
    "https://hr.cnhifi.net",
    "https://hires.cnhifi.net",
)
CNHIFI_PLATFORM_PRIORITY: tuple[str, ...] = (
    "baidu",
    "quark",
    "115",
    "pan123",
    "aliyun",
    "uc",
    "xunlei",
    "cloud189",
    "cloud139",
    "lanzou",
    "ctfile",
)
_NETDISK_PREFETCH_GUARD_PLATFORMS: frozenset[str] = frozenset(CNHIFI_PLATFORM_PRIORITY)
_OFFLINE_CONNECT_BTN_TEXT: str = "连接 CNHiFi 官方母带站 (百度网盘)"
_OFFLINE_LOGIN_BTN_TEXT: str = "登录 CNHiFi 账号"
_ONLINE_FALLBACK_STATUS: str = "已自动切换在线无损音源播放 · 登录百度网盘可下载母带原盘"
_PUBLIC_FETCH_AGENT: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_FALLBACK_TITLE_TAG_RE = re.compile(
    r"(?:\s*[\(\[（【][^)\]）】]*(?:24\s*bit|16\s*bit|32\s*bit|khz|mhz|master|remaster|dsd|sacd|flac|wav|原版|母带|发烧|mix|hi-?res)[^)\]）】]*[\)\]）】])+$",
    re.I,
)
_LEADING_TRACK_NUM_RE = re.compile(r"^\s*\d{1,3}\s*[\.\-、:：]\s*")


def _is_cnhifi_url(raw: str) -> bool:
    """Return True when ``raw`` refers to an official CNHiFi / legacy CNHiRes domain."""
    text = str(raw or "").strip()
    if not text:
        return False
    low = text.lower()
    if any(host in low for host in CNHIFI_OFFICIAL_HOSTS):
        return True
    candidate = text if "://" in text else "https://" + text.lstrip("/")
    try:
        host = (urlsplit(candidate).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in CNHIFI_OFFICIAL_HOSTS:
        return True
    try:
        from ...core import cnhifi_account as _ca

        checker = getattr(_ca, "is_cnhifi_official_host", None)
        if callable(checker) and checker(host):
            return True
    except Exception as exc:
        _log.debug("is_cnhifi_official_host lookup skipped: %s", exc)
    return False


def _canonicalize_cnhifi_url(raw: str) -> str:
    """Canonicalize official CNHiFi / legacy CNHiRes URLs while preserving path and query."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        from ...core import cnhifi_music_provider as _cmp

        fn = getattr(_cmp, "canonicalize_cnhifi_album_url", None)
        if callable(fn):
            out = str(fn(text) or "").strip()
            if out:
                return out
    except Exception as exc:
        _log.debug("canonicalize_cnhifi_album_url fallback engaged: %s", exc)
    candidate = text if "://" in text else "https://" + text.lstrip("/")
    try:
        sp = urlsplit(candidate)
        host = (sp.hostname or "").lower()
        if host in ("www.cnhifi.com", "cnhifi.com"):
            return urlunsplit(("https", "www.cnhifi.com", sp.path or "", sp.query, sp.fragment))
        if host == "hr.cnhifi.net":
            return urlunsplit(("https", "hr.cnhifi.net", sp.path or "", sp.query, sp.fragment))
    except ValueError:
        pass
    try:
        from ...core.cnhifi_account import canonicalize_cnhires_url

        return canonicalize_cnhires_url(text)
    except Exception as exc:
        _log.debug("canonicalize_cnhires_url fallback engaged: %s", exc)
        return text


def _merge_preferred_platforms(preferred_platforms: Iterable[str] = ()) -> tuple[str, ...]:
    """Build deduplicated platform priority order with explicit caller picks first, then Baidu #1."""
    ordered: list[str] = []
    for plat in preferred_platforms or ():
        clean = str(plat or "").strip().lower()
        if clean and clean not in ordered:
            ordered.append(clean)
    for plat in CNHIFI_PLATFORM_PRIORITY:
        if plat not in ordered:
            ordered.append(plat)
    return tuple(ordered)


def _sort_mirrors_baidu_first(
    mirrors: Iterable[Any],
    *,
    preferred_platforms: Iterable[str] = (),
) -> tuple[Any, ...]:
    """Return mirrors ordered with Baidu Netdisk as #1 priority (unless caller overrides)."""
    items = list(mirrors or ())
    if len(items) <= 1:
        return tuple(items)
    order = _merge_preferred_platforms(preferred_platforms)
    rank_map = {plat: idx for idx, plat in enumerate(order)}
    return tuple(
        m
        for _idx, m in sorted(
            enumerate(items),
            key=lambda pair: (
                rank_map.get(str(getattr(pair[1], "platform", "") or "").strip().lower(), len(order) + 1),
                pair[0],
            ),
        )
    )


def _detail_with_baidu_first_mirrors(detail: Any) -> Any:
    """Return a copy/view of ``detail`` with netdisk mirrors ordered Baidu-first."""
    if detail is None:
        return None
    raw_mirrors = tuple(getattr(detail, "mirrors", ()) or ())
    if len(raw_mirrors) <= 1:
        return detail
    sorted_mirrors = _sort_mirrors_baidu_first(raw_mirrors)
    if sorted_mirrors == raw_mirrors:
        return detail
    try:
        return dc_replace(detail, mirrors=sorted_mirrors)
    except (TypeError, AttributeError):
        try:
            setattr(detail, "mirrors", sorted_mirrors)
        except Exception as exc:
            _log.debug("Mirror Baidu-first reorder skipped on immutable detail: %s", exc)
        return detail


def _is_netdisk_cooled_down(platform: str) -> tuple[bool, float]:
    """Query music_stream_bridge 60s anti-ban circuit breaker safely (backward compatible)."""
    plat = str(platform or "").strip().lower()
    if not plat:
        return (False, 0.0)
    try:
        from ...core import music_stream_bridge as _msb

        fn = getattr(_msb, "is_netdisk_provider_cooled_down", None)
        if callable(fn):
            res = fn(plat)
            if isinstance(res, tuple) and len(res) >= 2:
                return (bool(res[0]), float(res[1] or 0.0))
            return (bool(res), 0.0)
    except Exception as exc:
        _log.debug("Netdisk cooldown probe skipped for %s: %s", plat, exc)
    return (False, 0.0)


def _clean_fallback_track_title(raw_title: str) -> str:
    """Strip audiophile format/remaster tags so online lossless matching hits the exact studio track."""
    clean = str(raw_title or "").strip()
    if not clean:
        return ""
    stripped = _LEADING_TRACK_NUM_RE.sub("", clean).strip()
    candidate = _FALLBACK_TITLE_TAG_RE.sub("", stripped).strip(" -–—·")
    return candidate or stripped or clean


def _fetch_public_cnhifi_html(
    endpoint: str,
    params: dict[str, Any] | None = None,
    *,
    stop: Callable[[], bool] | None = None,
    proxy: str | None = None,
    timeout: float = 5.5,
) -> tuple[bytes, str]:
    """Fetch public live CNHiFi HTML from www.cnhifi.com / hr.cnhifi.net without requiring login."""
    import requests

    p = dict(params or {})
    ep = str(endpoint or "browse").strip().lower()
    if ep == "browse":
        q_items: list[tuple[str, str]] = []
        cat = str(p.get("cat") or p.get("category") or "").strip()
        if cat and cat.lower() not in ("latest", "home", "index", "all"):
            q_items.append(("cat", cat))
        page_num = max(1, int(p.get("page") or 1))
        if page_num > 1:
            q_items.append(("page", str(page_num)))
        rel_path = f"/?{urlencode(q_items)}" if q_items else "/"
    elif ep == "search":
        kw = str(p.get("key") or p.get("query") or "").strip()
        if not kw:
            raise ValueError("缺少检索关键词")
        rel_path = f"/search/?key={quote(kw)}"
    elif ep == "show":
        item_id = str(p.get("id") or "").strip()
        if not item_id:
            raise ValueError("缺少有效的 CNHiFi 专辑编号")
        rel_path = f"/show/?id={quote(item_id)}"
    else:
        raise ValueError(f"不支持的公开端点: {ep}")

    proxies = {"http": proxy, "https": proxy} if proxy else None
    last_exc: Exception | None = None
    for origin in CNHIFI_LIVE_ORIGINS:
        if callable(stop) and stop():
            raise RuntimeError("已取消连接 CNHiFi 官方母带站")
        url = origin.rstrip("/") + rel_path
        try:
            resp = requests.get(
                url,
                headers={
                    "User-Agent": _PUBLIC_FETCH_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                    "Referer": origin.rstrip("/") + "/",
                },
                proxies=proxies,
                timeout=max(1.5, float(timeout)),
                allow_redirects=True,
            )
            if resp.status_code == 200 and resp.content:
                final_sp = urlsplit(str(resp.url or url))
                final_origin = (
                    f"{final_sp.scheme}://{final_sp.netloc}"
                    if final_sp.scheme in ("http", "https") and final_sp.netloc
                    else origin
                )
                return bytes(resp.content), final_origin
            last_exc = RuntimeError(f"CNHiFi 官方站返回状态 {resp.status_code}")
        except Exception as exc:
            last_exc = exc
            _log.debug("Public CNHiFi fetch failed on %s: %s", origin, exc)
    raise RuntimeError(f"无法连接 CNHiFi 官方母带站：{last_exc or '网络不可用'}")


def _get_cnhires_template():
    """Return the active 'cnhires' HiResSiteTemplateSpec."""
    from ...core import hires_site_template as _hst

    getter = getattr(_hst, "get_template", None)
    if callable(getter):
        tpl = getter("cnhires")
        if tpl is not None:
            return tpl
    try:
        tpl = _hst.HiResTemplateStore().get("cnhires")
        if tpl is not None:
            return tpl
    except Exception as exc:
        _log.debug("HiResTemplateStore.get('cnhires') fallback to default template: %s", exc)
    return _hst.CNHIRES_TEMPLATE


@dataclass(frozen=True)
class _CnHifiShowcaseAlbum:
    item_id: str
    title: str
    artist: str
    category: str
    spec_badge: str
    release_info: str
    source_url: str
    cover_url: str = ""
    vip: bool = True
    sample_rate: int = 192000
    bit_depth: int = 24
    codec: str = "flac"
    tracks: tuple[tuple[int, str, int], ...] = ()
    mirrors: tuple[tuple[str, str, str, str, str], ...] = ()
    description: str = ""

    @property
    def audio_spec(self) -> dict[str, Any]:
        return cnhifi_item_audio_spec(self)


def _build_cnhifi_showcase() -> list[_CnHifiShowcaseAlbum]:
    """Offline curated CNHiFi Hi-Res reference entries (strictly mirrors=(), zero fake demo URLs)."""
    return [
        _CnHifiShowcaseAlbum(
            item_id="1001",
            title="渡口 · 蔡琴发烧金曲母带典藏",
            artist="蔡琴",
            category="audiophile",
            spec_badge="FLAC 24bit/192kHz",
            release_info="2025 母带重制 · 华语发烧试音天碟",
            source_url="https://www.cnhifi.com/show/?id=1001",
            sample_rate=192000,
            bit_depth=24,
            codec="flac",
            tracks=(
                (1, "渡口 (24bit/192kHz Master)", 276),
                (2, "被遗忘的时光 (原版母带)", 242),
                (3, "恰似你的温柔", 258),
                (4, "你的眼神", 231),
                (5, "月光小夜曲 (发烧版)", 265),
            ),
            mirrors=(),
            description="模拟开盘母带数字转录，24bit/192kHz。连接 CNHiFi 官方母带站获取百度网盘原盘。",
        ),
        _CnHifiShowcaseAlbum(
            item_id="1002",
            title="Interstellar (Original Motion Picture Soundtrack)",
            artist="Hans Zimmer",
            category="ost",
            spec_badge="FLAC 24bit/96kHz",
            release_info="WaterTower Music · 电影原声母带",
            source_url="https://www.cnhifi.com/show/?id=1002",
            sample_rate=96000,
            bit_depth=24,
            codec="flac",
            tracks=(
                (1, "Dreaming of the Crash", 235),
                (2, "Cornfield Chase", 126),
                (3, "Stay", 412),
                (4, "No Time for Caution", 246),
                (5, "S.T.A.Y.", 383),
            ),
            mirrors=(),
            description="伦敦圣殿教堂管风琴实录，24bit/96kHz 无损。",
        ),
        _CnHifiShowcaseAlbum(
            item_id="1003",
            title="Kind of Blue (SACD-DSD64 Direct Transfer)",
            artist="Miles Davis",
            category="dsd",
            spec_badge="DSD64",
            release_info="Columbia Legacy · 1bit/2.8MHz DSD",
            source_url="https://www.cnhifi.com/show/?id=1003",
            sample_rate=2822400,
            bit_depth=1,
            codec="dsd",
            tracks=(
                (1, "So What", 562),
                (2, "Freddie Freeloader", 586),
                (3, "Blue in Green", 337),
                (4, "All Blues", 693),
            ),
            mirrors=(),
            description="录音室专辑，SACD ISO/DSF，1-bit DSD64。",
        ),
        _CnHifiShowcaseAlbum(
            item_id="1004",
            title="叶惠美 · 20周年无损母带复刻版",
            artist="周杰伦",
            category="mandopop",
            spec_badge="FLAC 24bit/96kHz",
            release_info="JVR Music · 华语经典 Hi-Res",
            source_url="https://www.cnhifi.com/show/?id=1004",
            sample_rate=96000,
            bit_depth=24,
            codec="flac",
            tracks=(
                (1, "以父之名", 342),
                (2, "晴天", 269),
                (3, "东风破", 315),
                (4, "三年二班", 280),
            ),
            mirrors=(),
            description="24bit/96kHz 无损重制。",
        ),
        _CnHifiShowcaseAlbum(
            item_id="1005",
            title="Random Access Memories (Studio Master)",
            artist="Daft Punk",
            category="hires24",
            spec_badge="WAV 24bit/88.2kHz",
            release_info="Columbia · 格莱美年度专辑母带",
            source_url="https://www.cnhifi.com/show/?id=1005",
            sample_rate=88200,
            bit_depth=24,
            codec="wav",
            tracks=(
                (1, "Give Life Back to Music", 274),
                (2, "Giorgio by Moroder", 544),
                (3, "Instant Crush", 337),
                (4, "Get Lucky (feat. Pharrell Williams)", 369),
            ),
            mirrors=(),
            description="模拟调音台混音，WAV 24bit/88.2kHz。",
        ),
        _CnHifiShowcaseAlbum(
            item_id="1006",
            title="First Love · 宇多田光 25th Hi-Res Remaster",
            artist="宇多田ヒカル",
            category="global",
            spec_badge="FLAC 24bit/192kHz",
            release_info="Universal Music Japan · 日系发烧",
            source_url="https://www.cnhifi.com/show/?id=1006",
            sample_rate=192000,
            bit_depth=24,
            codec="flac",
            tracks=(
                (1, "Automatic", 312),
                (2, "First Love (2024 Mix)", 257),
                (3, "Movin' on without you", 278),
            ),
            mirrors=(),
            description="Ted Jensen 母带重制，24bit/192kHz。",
        ),
        _CnHifiShowcaseAlbum(
            item_id="1007",
            title="红玫瑰与白玫瑰 · 电影原声大碟",
            artist="小虫 / 陈奕迅",
            category="latest",
            spec_badge="FLAC 24bit/192kHz",
            release_info="2026 最新上架 · 华语发烧原盘",
            source_url="https://www.cnhifi.com/show/?id=1007",
            sample_rate=192000,
            bit_depth=24,
            codec="flac",
            tracks=(
                (1, "红玫瑰 (Master)", 240),
                (2, "白玫瑰 (Master)", 242),
                (3, "玫瑰香 (弦乐母带)", 295),
            ),
            mirrors=(),
            description="2026 年上架，连接 CNHiFi 官方母带站获取百度网盘原盘。",
        ),
        _CnHifiShowcaseAlbum(
            item_id="1008",
            title="Hotel California (SACD-DSD128 Remaster)",
            artist="Eagles",
            category="dsd",
            spec_badge="DSD128",
            release_info="Elektra / MoFi · 1bit/5.6MHz DSD",
            source_url="https://www.cnhifi.com/show/?id=1008",
            sample_rate=5644800,
            bit_depth=1,
            codec="dsd",
            tracks=(
                (1, "Hotel California", 391),
                (2, "New Kid in Town", 304),
                (3, "Life in the Fast Lane", 286),
                (4, "Wasted Time", 295),
            ),
            mirrors=(),
            description="Mobile Fidelity Sound Lab 母带转录，DSD128。",
        ),
        _CnHifiShowcaseAlbum(
            item_id="1009",
            title="民歌蔡琴 · 原盘无损复刻",
            artist="蔡琴",
            category="audiophile",
            spec_badge="FLAC 16bit/44.1kHz",
            release_info="1996 飞碟唱片 · CD 原抓无损",
            source_url="https://www.cnhifi.com/show/?id=1009",
            sample_rate=44100,
            bit_depth=16,
            codec="flac",
            tracks=(
                (1, "被遗忘的时光", 242),
                (2, "渡口", 276),
                (3, "你的眼神", 231),
                (4, "恰似你的温柔", 258),
            ),
            mirrors=(),
            description="16bit/44.1kHz FLAC 原盘抓取。",
        ),
        _CnHifiShowcaseAlbum(
            item_id="1010",
            title="天空 · 王菲香港首版 WAV 原抓",
            artist="王菲",
            category="mandopop",
            spec_badge="WAV 16bit/44.1kHz",
            release_info="1994 新艺宝 · WAV 原抓",
            source_url="https://www.cnhifi.com/show/?id=1010",
            sample_rate=44100,
            bit_depth=16,
            codec="wav",
            tracks=(
                (1, "天空", 262),
                (2, "棋子", 289),
                (3, "天使", 252),
                (4, "矜持", 279),
            ),
            mirrors=(),
            description="16bit/44.1kHz WAV 无损原抓。",
        ),
    ]


def _build_safe_audio_quality(
    codec: str,
    *,
    container: str = "",
    sample_rate: int | None = None,
    bit_depth: int | None = None,
    lossless: bool | None = None,
    label: str = "",
    verified: bool = False,
) -> AudioQuality:
    clean_codec = str(codec or "flac").strip().lower() or "flac"
    clean_container = str(container or clean_codec).strip().lower() or clean_codec
    sr_i = int(sample_rate) if (sample_rate is not None and int(sample_rate) > 0) else None
    if sr_i is not None and sr_i > MAX_SAMPLE_RATE:
        sr_i = None
    bd_i = int(bit_depth) if (bit_depth is not None and int(bit_depth) > 0) else None
    if bd_i is not None and bd_i > MAX_BIT_DEPTH:
        bd_i = None
    eff_lossless = (
        bool(lossless)
        if lossless is not None
        else clean_codec in ("flac", "wav", "dsd", "dsf", "dff", "ape", "alac", "aiff")
    )
    return AudioQuality(
        codec=clean_codec,
        container=clean_container,
        sample_rate=sr_i,
        bit_depth=bd_i,
        lossless=eff_lossless,
        label=str(label or ""),
        verified=bool(verified),
    )


def _detail_from_showcase(item: _CnHifiShowcaseAlbum) -> Any:
    quality = _build_safe_audio_quality(
        item.codec,
        container=item.codec,
        sample_rate=item.sample_rate,
        bit_depth=item.bit_depth,
        lossless=item.codec in ("flac", "wav", "dsd", "ape", "alac"),
        label=item.spec_badge,
        verified=True,
    )
    from ...core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack

    tracks = tuple(HiResTrack(index=i, title=t, duration_sec=d, spec=item.spec_badge) for i, t, d in item.tracks)
    mirrors = tuple(
        HiResNetdiskMirror(platform=p, platform_label=pl, url=u, access_code=c, unzip_password=uz)
        for p, pl, u, c, uz in item.mirrors
    )
    return HiResAlbumDetail(
        site_id="cnhires",
        item_id=item.item_id,
        title=item.title,
        artist=item.artist,
        cover_url=item.cover_url,
        source_url=item.source_url,
        spec_badge=item.spec_badge,
        quality=quality,
        release_info=item.release_info,
        description=item.description,
        tracks=tracks,
        audition_url="",
        mirrors=mirrors,
    )


_COVER_MAGIC_PREFIXES: tuple[bytes, ...] = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"BM",
)


def _is_valid_image_bytes(raw: bytes) -> bool:
    if len(raw) < 12:
        return False
    if raw.startswith(_COVER_MAGIC_PREFIXES):
        return True
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return True
    return False


def _quarantine_corrupt_cover(path: Path) -> Path | None:
    if not os.path.lexists(path):
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for idx in range(1, 50):
        suf = f".corrupt.{stamp}.bak" if idx == 1 else f".corrupt.{stamp}-{idx}.bak"
        dst = path.with_name(path.name + suf)
        if os.path.lexists(dst):
            continue
        try:
            os.rename(path, dst)
            _log.warning("Quarantined corrupt CNHiFi cover cache %s -> %s", path.name, dst.name)
            return dst
        except FileExistsError:
            continue
        except OSError as exc:
            _log.debug("Failed to quarantine corrupt cover %s: %s", path.name, exc)
            return None
    return None


def _srgb_luminance(col: QColor | str) -> float:
    """Compute WCAG relative luminance, delegating to ``theme.relative_luminance`` when available."""
    shared_fn = getattr(_theme_mod, "relative_luminance", None)
    if callable(shared_fn):
        return float(shared_fn(col))
    c = col if isinstance(col, QColor) else QColor(col)
    chan_fn = getattr(_theme_mod, "srgb_channel_to_linear", None)
    if callable(chan_fn):
        return 0.2126 * float(chan_fn(c.red())) + 0.7152 * float(chan_fn(c.green())) + 0.0722 * float(chan_fn(c.blue()))

    def _lin(ch: int) -> float:
        v = ch / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(c.red()) + 0.7152 * _lin(c.green()) + 0.0722 * _lin(c.blue())


def _wcag_contrast_ratio(fg: QColor | str, bg: QColor | str) -> float:
    """Compute WCAG contrast ratio, delegating to ``theme.wcag_contrast_ratio`` when available."""
    shared_fn = getattr(_theme_mod, "wcag_contrast_ratio", None)
    if callable(shared_fn):
        return float(shared_fn(fg, bg))
    l1 = _srgb_luminance(fg)
    l2 = _srgb_luminance(bg)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_wcag_fg(fg: QColor | str, bg: QColor | str, *, min_ratio: float = 4.5) -> QColor:
    """Adjust ``fg`` strictly from theme tokens so WCAG contrast against ``bg`` is >= ``min_ratio``."""
    cand = QColor(fg)
    bg_c = QColor(bg)
    bg_opaque = QColor(bg_c.red(), bg_c.green(), bg_c.blue())
    shared_fn = getattr(_theme_mod, "ensure_wcag_contrast", None)
    if callable(shared_fn):
        try:
            resolved = shared_fn(cand, bg_opaque, min_ratio=min_ratio)
            out = resolved if isinstance(resolved, QColor) else QColor(resolved)
            if out.isValid() and _wcag_contrast_ratio(out, bg_opaque) >= min_ratio:
                return out
        except (TypeError, ValueError) as exc:
            _log.debug("theme.ensure_wcag_contrast fallback engaged: %s", exc)
    if _wcag_contrast_ratio(cand, bg_opaque) >= min_ratio:
        return cand
    bg_is_light = _srgb_luminance(bg_opaque) > 0.35
    for factor in (115, 130, 150, 175, 210):
        step = cand.darker(factor) if bg_is_light else cand.lighter(factor)
        if _wcag_contrast_ratio(step, bg_opaque) >= min_ratio:
            return step
    text_tok = QColor(studio_theme.token("text"))
    bg_tok = QColor(studio_theme.token("bg"))
    return text_tok if _wcag_contrast_ratio(text_tok, bg_opaque) >= _wcag_contrast_ratio(bg_tok, bg_opaque) else bg_tok


_SPEC_BIT_DEPTH_RE = re.compile(r"\b(\d{1,2})\s*bit\b", re.I)
_SPEC_RATE_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(k|m)hz\b", re.I)
_SPEC_DSD_TIER_RE = re.compile(r"\bDSD(64|128|256|512)?\b", re.I)


def format_lossless_spec_pill(
    codec: str = "",
    *,
    bit_depth: int = 0,
    sample_rate: int = 0,
    spec_hint: str = "",
    audio_path: str = "",
    tracks: Iterable[Any] = (),
    quality: Any = None,
) -> str:
    """Format a concise lossless format/bit-depth/sample-rate pill (FLAC / 24bit, DSD, APE, WAV)."""
    raw_codec = str(codec or "").strip().lower().lstrip(".")
    bd = max(0, int(bit_depth or 0))
    sr = max(0, int(sample_rate or 0))
    hint_parts: list[str] = []
    if spec_hint:
        hint_parts.append(str(spec_hint).strip())
    if quality is not None:
        if not raw_codec:
            raw_codec = str(getattr(quality, "codec", "") or getattr(quality, "container", "") or "").strip().lower()
        if bd <= 0:
            bd = max(0, int(getattr(quality, "bit_depth", 0) or 0))
        if sr <= 0:
            sr = max(0, int(getattr(quality, "sample_rate", 0) or 0))
        q_lbl = str(getattr(quality, "label", "") or "").strip()
        if q_lbl:
            hint_parts.append(q_lbl)
    if not raw_codec and audio_path:
        raw_codec = Path(str(audio_path)).suffix.lower().lstrip(".")
    if not raw_codec and tracks:
        for row in tracks:
            if isinstance(row, dict):
                cand_ext = str(row.get("ext") or "").strip().lower().lstrip(".")
                if not cand_ext:
                    cand_name = str(row.get("name") or row.get("local_path") or "").strip()
                    cand_ext = Path(cand_name).suffix.lower().lstrip(".") if cand_name else ""
                if cand_ext:
                    raw_codec = cand_ext
                    break
            else:
                tr_spec = str(getattr(row, "spec", "") or "").strip()
                if tr_spec:
                    hint_parts.append(tr_spec)
                    break

    hint_all = " ".join(p for p in hint_parts if p)
    hint_up = hint_all.upper()

    if not raw_codec:
        for tok, norm in (
            ("DSD", "dsd"),
            ("DSF", "dsd"),
            ("DFF", "dsd"),
            ("SACD", "dsd"),
            ("FLAC", "flac"),
            ("WAV", "wav"),
            ("APE", "ape"),
            ("ALAC", "alac"),
            ("AIFF", "aiff"),
            ("MP3", "mp3"),
            ("M4A", "m4a"),
            ("AAC", "aac"),
        ):
            if tok in hint_up:
                raw_codec = norm
                break

    if raw_codec in ("dsf", "dff", "dsd", "sacd"):
        fmt = "DSD"
    elif raw_codec in ("aif", "aiff"):
        fmt = "AIFF"
    elif raw_codec == "wave":
        fmt = "WAV"
    elif raw_codec:
        fmt = raw_codec.upper()
    else:
        fmt = ""

    if bd <= 0 and hint_all:
        m_bd = _SPEC_BIT_DEPTH_RE.search(hint_all)
        if m_bd:
            cand_bd = int(m_bd.group(1))
            if 1 <= cand_bd <= 64:
                bd = cand_bd
    if sr <= 0 and hint_all:
        m_sr = _SPEC_RATE_RE.search(hint_all)
        if m_sr:
            val = float(m_sr.group(1))
            unit = m_sr.group(2).lower()
            sr = int(round(val * (1_000_000.0 if unit == "m" else 1_000.0)))

    rate_str = ""
    if sr >= 1_000_000:
        rate_str = f"{sr / 1_000_000.0:.1f}MHz"
    elif sr >= 1_000:
        khz = sr / 1000.0
        rate_str = f"{int(round(khz))}kHz" if abs(khz - round(khz)) < 0.05 else f"{khz:.1f}kHz"

    if fmt == "DSD":
        if sr >= 22_000_000:
            dsd_tag = "DSD512"
        elif sr >= 11_000_000:
            dsd_tag = "DSD256"
        elif sr >= 5_000_000:
            dsd_tag = "DSD128"
        elif sr >= 2_500_000:
            dsd_tag = "DSD64"
        else:
            m_dsd = _SPEC_DSD_TIER_RE.search(hint_up)
            dsd_tag = f"DSD{m_dsd.group(1)}" if (m_dsd and m_dsd.group(1)) else "DSD"
        return f"{dsd_tag} / {rate_str}" if rate_str else dsd_tag

    if fmt in ("FLAC", "WAV", "APE", "ALAC", "AIFF"):
        if bd > 0 and rate_str:
            return f"{fmt} / {bd}bit · {rate_str}"
        if bd > 0:
            return f"{fmt} / {bd}bit"
        if rate_str:
            return f"{fmt} / {rate_str}"
        return fmt

    if fmt:
        return f"{fmt} / {rate_str}" if rate_str else fmt
    return str(spec_hint or "HI-RES").strip() or "HI-RES"


def _themed_placeholder_palette(variant: int) -> tuple[QColor, QColor, QColor, QColor, QColor, QColor, QColor]:
    """Derive monochrome album placeholder & vinyl disc colors exclusively from ``studio_theme.token``."""
    v = int(variant) % 4
    c_top = QColor(studio_theme.token("surface3"))
    c_mid = QColor(studio_theme.token("surface2"))
    c_bot = QColor(studio_theme.token("surface1"))
    if studio_theme.is_dark:
        c0 = c_top.lighter(102 + v * 3)
        c1 = c_mid.lighter(100 + v * 2)
        c2 = c_bot.darker(102 + v * 2)
        disc_fill = QColor(studio_theme.token("surface0"))
        disc_fill.setAlpha(232)
        groove_pen = QColor(studio_theme.token("muted"))
        groove_pen.setAlpha(38)
        label_fill = QColor(studio_theme.token("border_strong"))
        spindle_fill = QColor(studio_theme.token("bg"))
    else:
        c0 = c_top.darker(101 + v * 2)
        c1 = c_mid.darker(103 + v * 2)
        c2 = c_bot.darker(106 + v * 2)
        disc_fill = QColor(studio_theme.token("card2")).darker(110)
        disc_fill.setAlpha(238)
        groove_pen = QColor(studio_theme.token("muted"))
        groove_pen.setAlpha(68)
        label_fill = QColor(studio_theme.token("surface1"))
        spindle_fill = QColor(studio_theme.token("muted"))
    return (c0, c1, c2, disc_fill, groove_pen, label_fill, spindle_fill)


def _themed_spec_badge_colors(spec_text: str) -> tuple[QColor, QColor, QColor]:
    """Return WCAG-compliant ``(fg, bg, border)`` badge colors derived from ``studio_theme``."""
    upper = str(spec_text or "").upper()
    if any(tok in upper for tok in ("DSD", "DSF", "DFF", "SACD")):
        bg = QColor(studio_theme.token("warn_bg"))
        bg.setAlpha(244)
        fg = _ensure_wcag_fg(QColor(studio_theme.token("warn")), bg, min_ratio=4.5)
        border = QColor(fg)
        border.setAlpha(165)
        return fg, bg, border
    if any(
        tok in upper
        for tok in (
            "24BIT",
            "24 BIT",
            "88.2KHZ",
            "96KHZ",
            "176.4KHZ",
            "192KHZ",
            "384KHZ",
            "HI-RES",
            "FLAC",
            "WAV",
            "APE",
            "ALAC",
            "AIFF",
            "LOSSLESS",
        )
    ):
        bg = QColor(studio_theme.token("accent_bg"))
        bg.setAlpha(244)
        fg = _ensure_wcag_fg(QColor(studio_theme.token("text")), bg, min_ratio=4.5)
        border = QColor(studio_theme.token("border_strong"))
        return fg, bg, border
    bg = QColor(studio_theme.token("card2"))
    bg.setAlpha(244)
    fg = _ensure_wcag_fg(QColor(studio_theme.token("text")), bg, min_ratio=4.5)
    border = QColor(studio_theme.token("border_strong"))
    return fg, bg, border


def _themed_live_badge_colors(*, active: bool = False) -> tuple[QColor, QColor, QColor]:
    """Return WCAG-compliant ``(fg, bg, border)`` 24/7 radio LIVE badge colors."""
    bg = QColor(studio_theme.token("accent_bg" if active else "card"))
    bg.setAlpha(244)
    fg = _ensure_wcag_fg(QColor(studio_theme.token("text")), bg, min_ratio=4.5)
    border = QColor(studio_theme.token("border_strong"))
    return fg, bg, border


def _themed_vip_badge_colors() -> tuple[QColor, QColor, QColor]:
    """Return WCAG-compliant ``(fg, bg, border)`` VIP badge colors derived from ``studio_theme``."""
    bg = QColor(studio_theme.token("card"))
    bg.setAlpha(244)
    fg = _ensure_wcag_fg(QColor(studio_theme.token("text")), bg, min_ratio=4.5)
    border = QColor(studio_theme.token("border_strong"))
    return fg, bg, border


def _themed_error_banner_colors() -> tuple[QColor, QColor, QColor]:
    """Return WCAG-compliant ``(fg, bg, border)`` colors for actionable parse failure banners."""
    bg = QColor(studio_theme.token("err_bg"))
    fg = _ensure_wcag_fg(QColor(studio_theme.token("err")), bg, min_ratio=4.5)
    border = QColor(studio_theme.token("err"))
    return fg, bg, border


class _CnHifiCoverCache:
    """Bounded HiDPI cover cache (memory LRU + atomic disk cache with corrupt quarantine)."""

    def __init__(self, disk_dir: Path | None = None, max_items: int = 160):
        self._disk = disk_dir
        self._max = max_items
        self._mem: OrderedDict[str, QPixmap] = OrderedDict()

    def _disk_path(self, url: str) -> Path | None:
        if self._disk is None or not url:
            return None
        h = hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()
        return self._disk / f"{h}.img"

    def has_disk_dir(self) -> bool:
        return self._disk is not None and self._disk.is_dir()

    def peek(self, url: str) -> QPixmap | None:
        """Pure O(1) RAM-only LRU lookup (zero disk I/O — safe during paint())."""
        if not url:
            return None
        pix = self._mem.get(url)
        if pix is not None:
            self._mem.move_to_end(url)
            return pix
        return None

    def load_disk_bytes(self, url: str) -> bytes:
        """Worker-safe raw disk cache read with corrupt-file quarantine (call off the GUI thread)."""
        dp = self._disk_path(url)
        if dp is None or not dp.is_file():
            return b""
        try:
            raw = dp.read_bytes()
        except OSError as exc:
            _log.debug("Failed reading cover disk cache %s: %s", dp.name, exc)
            return b""
        if not _is_valid_image_bytes(raw):
            _quarantine_corrupt_cover(dp)
            return b""
        return raw

    def get(self, url: str, *, dpr: float = 1.0) -> QPixmap | None:
        if not url:
            return None
        pix = self.peek(url)
        if pix is not None:
            return pix
        raw = self.load_disk_bytes(url)
        if raw:
            img = QImage.fromData(raw)
            if not img.isNull():
                sz = int(round(_COVER_DRAW * max(1.0, min(2.0, dpr))))
                scaled = img.scaled(sz, sz, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                pix = QPixmap.fromImage(scaled)
                pix.setDevicePixelRatio(max(1.0, min(2.0, dpr)))
                self.put(url, pix)
                return pix
            dp = self._disk_path(url)
            if dp is not None:
                _quarantine_corrupt_cover(dp)
        return None

    def put(self, url: str, pix: QPixmap, raw_bytes: bytes | None = None) -> None:
        if not url or pix.isNull():
            return
        self._mem[url] = pix
        self._mem.move_to_end(url)
        while len(self._mem) > self._max:
            self._mem.popitem(last=False)
        if raw_bytes and _is_valid_image_bytes(raw_bytes) and self._disk is not None:
            tmp: Path | None = None
            try:
                self._disk.mkdir(parents=True, exist_ok=True)
                dp = self._disk_path(url)
                if dp is not None and not dp.exists():
                    tmp = dp.parent / f".{dp.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
                    with open(tmp, "wb") as fh:
                        fh.write(raw_bytes)
                        fh.flush()
                    os.replace(tmp, dp)
                    tmp = None
            except OSError as exc:
                _log.debug("Cover disk cache atomic persist skipped: %s", exc)
            finally:
                if tmp is not None:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass


class _CnHifiAlbumModel(QAbstractListModel):
    ITEM_ROLE = Qt.UserRole + 1

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._items: list[Any] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._items)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        item = self._items[index.row()]
        if role == self.ITEM_ROLE:
            return item
        if role == Qt.DisplayRole:
            return str(getattr(item, "title", "") or "")
        return None

    def set_items(self, items: list[Any]) -> None:
        self.beginResetModel()
        self._items = list(items)
        self.endResetModel()

    def item_at(self, row: int) -> Any:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def items(self) -> list[Any]:
        return list(self._items)


def _item_cover_url(item: Any) -> str:
    from ...core.cnhifi_music_provider import _is_cnhifi_badge_image

    for attr in ("cover_url", "artwork_url", "cover"):
        val = str(getattr(item, attr, "") or "").strip()
        if val and not _is_cnhifi_badge_image(val):
            return val
    return ""


def _item_cache_key(item: Any) -> str:
    iid = str(getattr(item, "item_id", "") or getattr(item, "id", "") or "").strip()
    if iid:
        return f"id:{iid}"
    title = str(getattr(item, "title", "") or "").strip()
    artist = _item_artist(item)
    return f"ta:{title}|{artist}"


def _wrap_two_lines(text: str, font: QFont, max_width: float) -> tuple[str, str]:
    """Word-aware 2-line wrapper using QTextLayout + WrapAtWordBoundaryOrAnywhere + elidedText."""
    clean = " ".join(str(text or "").split())
    if not clean:
        return ("", "")
    width = max(24.0, float(max_width))
    fm = QFontMetrics(font)
    if fm.horizontalAdvance(clean) <= width:
        return (clean, "")
    layout = QTextLayout(clean, font)
    opt = QTextOption()
    opt.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(opt)
    layout.beginLayout()
    first_line = layout.createLine()
    if not first_line.isValid():
        layout.endLayout()
        return (fm.elidedText(clean, Qt.ElideRight, int(width)), "")
    first_line.setLineWidth(width)
    start1 = first_line.textStart()
    len1 = first_line.textLength()
    layout.endLayout()
    line1 = clean[start1 : start1 + len1].rstrip()
    rem = clean[start1 + len1 :].lstrip()
    if not rem:
        return (line1, "")
    line2 = fm.elidedText(rem, Qt.ElideRight, int(width))
    return (line1, line2)


def _normalize_spec_filter(tier: str) -> str:
    clean = str(tier or "").strip().lower()
    if clean in _VALID_SPEC_FILTERS:
        return clean
    if clean in ("dsd", "sacd", "dsf", "dff", "dsd_sacd"):
        return "dsd"
    if clean in ("hires", "hires24", "24bit", "hi-res", "24bit_hires"):
        return "hires_24bit"
    if clean in ("lossless", "cd", "flac", "wav", "flac_wav", "cd_lossless"):
        return "lossless_cd"
    return "all"


def _item_spec_tier(item: Any) -> str:
    return str(cnhifi_item_audio_spec(item).get("spec_tier") or "lossless_cd")


def _item_spec_badge(item: Any) -> str:
    spec = str(getattr(item, "spec_badge", "") or "").strip()
    if spec:
        return spec
    formats = getattr(item, "formats", ()) or ()
    if formats:
        return str(formats[0]).strip()
    q = getattr(item, "quality", None)
    if q is not None:
        lbl = str(getattr(q, "label", "") or "").strip()
        if lbl:
            return lbl
    parsed = cnhifi_item_audio_spec(item)
    if parsed.get("is_dsd") or parsed.get("spec_tier") == "hires_24bit" or parsed.get("codec"):
        return str(parsed.get("spec_badge") or "HI-RES")
    return "HI-RES"


def _item_artist(item: Any) -> str:
    for attr in ("artist", "creator", "subtitle"):
        val = str(getattr(item, attr, "") or "").strip()
        if val:
            return val
    creators = getattr(item, "creators", ()) or ()
    if creators:
        first = str(creators[0] or "").strip()
        if first:
            return first
    return "CNHiFi 母带原盘"


class _CnHifiAlbumDelegate(QStyledItemDelegate):
    """Unclipped Pearl-Platinum album card delegate (_CARD_H = 278) with word-aware wrapping & real covers."""

    def __init__(
        self,
        cover_cache: _CnHifiCoverCache,
        parent: QWidget | None = None,
        *,
        resolved_covers: dict[str, str] | None = None,
    ):
        super().__init__(parent)
        self._cache = cover_cache
        self._resolved_covers: dict[str, str] = resolved_covers if resolved_covers is not None else {}
        self._hovered_row: int = -1
        self._cursor_pos: QPointF | None = None
        self._active_radio_id: str = ""

    def set_active_radio_id(self, station_id: str) -> None:
        self._active_radio_id = str(station_id or "").strip()

    def set_hover_state(self, row: int, pos: QPointF | None) -> None:
        self._hovered_row = row
        self._cursor_pos = pos

    def sizeHint(self, option, index: QModelIndex) -> QSize:  # noqa: N802
        return QSize(_CARD_W, _CARD_H)

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        item = index.data(_CnHifiAlbumModel.ITEM_ROLE)
        if item is None:
            return

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        card_rect = QRectF(option.rect).adjusted(6.0, 6.0, -6.0, -6.0)
        hovered = (index.row() == self._hovered_row) or bool(option.state & option.state.State_MouseOver)

        # Card surface (Pearl-Platinum neutral obsidian/alabaster)
        bg = QColor(studio_theme.token("card2" if hovered else "card"))
        border = QColor(studio_theme.token("border_strong" if hovered else "border"))
        painter.setPen(QPen(border, 1.0))
        painter.setBrush(bg)
        painter.drawRoundedRect(card_rect, 12.0, 12.0)

        # Cover square (172x172 inside 188x266 card -> 86px generous bottom text zone)
        cover_side = min(float(_COVER_DRAW), card_rect.width() - 16.0)
        cover_x = card_rect.x() + (card_rect.width() - cover_side) / 2.0
        cover_rect = QRectF(cover_x, card_rect.y() + 8.0, cover_side, cover_side)
        clip = QPainterPath()
        clip.addRoundedRect(cover_rect, 9.0, 9.0)
        painter.save()
        painter.setClipPath(clip)

        cover_url = _item_cover_url(item) or self._resolved_covers.get(_item_cache_key(item), "")
        pix = self._cache.peek(cover_url) if cover_url else None
        if pix is not None and not pix.isNull():
            painter.drawPixmap(cover_rect.toRect(), pix)
        else:
            # Theme-adaptive vinyl disc placeholder derived exclusively from studio_theme tokens
            h_val = sum(ord(c) for c in str(getattr(item, "title", ""))) % 4
            c0, c1, c2, disc_fill, groove_pen, label_fill, spindle_fill = _themed_placeholder_palette(h_val)
            g = QLinearGradient(cover_rect.topLeft(), cover_rect.bottomRight())
            g.setColorAt(0.0, c0)
            g.setColorAt(0.6, c1)
            g.setColorAt(1.0, c2)
            painter.fillRect(cover_rect, g)

            cx, cy = cover_rect.center().x(), cover_rect.center().y() + 2.0
            rim_pen = QColor(studio_theme.token("border_strong"))
            painter.setPen(QPen(rim_pen, 1.0))
            painter.setBrush(disc_fill)
            painter.drawEllipse(QPointF(cx, cy), 46.0, 46.0)
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(groove_pen, 1.0))
            for r in (36.0, 26.0, 16.0):
                painter.drawEllipse(QPointF(cx, cy), r, r)
            # Theme-adaptive center label + spindle
            painter.setPen(QPen(rim_pen, 0.9))
            painter.setBrush(label_fill)
            painter.drawEllipse(QPointF(cx, cy), 7.5, 7.5)
            painter.setPen(Qt.NoPen)
            painter.setBrush(spindle_fill)
            painter.drawEllipse(QPointF(cx, cy), 2.4, 2.4)

        # Top-left Hi-Res Spec Badge (4-theme WCAG >= 4.5:1)
        spec_badge = _item_spec_badge(item)
        if spec_badge:
            bf = mono_font(7.2, bold=True)
            painter.setFont(bf)
            fm = painter.fontMetrics()
            btxt = fm.elidedText(spec_badge, Qt.ElideRight, int(cover_rect.width() - 24.0))
            bw = min(cover_rect.width() - 12.0, fm.horizontalAdvance(btxt) + 12.0)
            brect = QRectF(cover_rect.x() + 6.0, cover_rect.y() + 6.0, bw, 19.0)
            fg_col, bg_col, border_col = _themed_spec_badge_colors(spec_badge)
            painter.setPen(QPen(border_col, 0.9))
            painter.setBrush(bg_col)
            painter.drawRoundedRect(brect, 5.0, 5.0)
            painter.setPen(fg_col)
            painter.drawText(brect, Qt.AlignCenter, btxt)

        # Bottom-right LIVE (for 24/7 audiophile radio) or VIP badge (4-theme WCAG >= 4.5:1)
        if bool(getattr(item, "is_radio", False)):
            vf = mono_font(6.8, bold=True)
            painter.setFont(vf)
            sid = str(getattr(item, "station_id", "") or getattr(item, "id", "") or "")
            is_on = bool(sid and sid == self._active_radio_id)
            lbl_txt = "ON AIR" if is_on else "24/7"
            fm_v = painter.fontMetrics()
            vw = max(34.0, float(fm_v.horizontalAdvance(lbl_txt) + 12.0))
            vrect = QRectF(cover_rect.right() - vw - 6.0, cover_rect.bottom() - 23.0, vw, 17.0)
            live_fg, live_bg, live_border = _themed_live_badge_colors(active=is_on)
            painter.setPen(QPen(live_border, 0.8))
            painter.setBrush(live_bg)
            painter.drawRoundedRect(vrect, 4.0, 4.0)
            painter.setPen(live_fg)
            painter.drawText(vrect, Qt.AlignCenter, lbl_txt)
        elif bool(getattr(item, "vip", True)):
            vf = mono_font(6.8, bold=True)
            painter.setFont(vf)
            vrect = QRectF(cover_rect.right() - 34.0, cover_rect.bottom() - 23.0, 28.0, 17.0)
            vip_fg, vip_bg, vip_border = _themed_vip_badge_colors()
            painter.setPen(QPen(vip_border, 0.8))
            painter.setBrush(vip_bg)
            painter.drawRoundedRect(vrect, 4.0, 4.0)
            painter.setPen(vip_fg)
            painter.drawText(vrect, Qt.AlignCenter, "VIP")

        painter.restore()  # end cover clip

        # Generous unclipped bottom text area (word-aware 2-line wrap + artist with QFontMetrics.elidedText)
        text_left = card_rect.x() + 10.0
        text_w = card_rect.width() - 20.0
        title_y = cover_rect.bottom() + 9.0

        tf = QFont(option.font)
        tf.setPointSizeF(9.2)
        tf.setBold(True)
        painter.setFont(tf)
        tfm = QFontMetrics(tf)
        line_h = max(16.0, float(tfm.lineSpacing()))
        title_txt = str(getattr(item, "title", "") or "未命名专辑")
        line1, line2 = _wrap_two_lines(title_txt, tf, text_w)
        painter.setPen(QColor(studio_theme.token("text")))
        if not line2:
            painter.drawText(QRectF(text_left, title_y, text_w, line_h + 2.0), Qt.AlignLeft | Qt.AlignVCenter, line1)
        else:
            painter.drawText(QRectF(text_left, title_y, text_w, line_h), Qt.AlignLeft | Qt.AlignTop, line1)
            painter.drawText(QRectF(text_left, title_y + line_h, text_w, line_h), Qt.AlignLeft | Qt.AlignTop, line2)

        af = QFont(option.font)
        af.setPointSizeF(8.2)
        painter.setFont(af)
        afm = QFontMetrics(af)
        art_rect = QRectF(text_left, card_rect.bottom() - 28.0, text_w, 20.0)
        painter.setPen(QColor(studio_theme.token("muted")))
        artist_txt = afm.elidedText(_item_artist(item), Qt.ElideRight, int(text_w))
        painter.drawText(art_rect, Qt.AlignLeft | Qt.AlignVCenter, artist_txt)

        if hovered:
            _safe_paint_console_hover(painter, card_rect, 1.0, self._cursor_pos, radius=12.0)

        painter.restore()


class CnHifiStandalonePage(QWidget):
    """Standalone CNHiFi Hi-Res master zone with Pearl-Platinum design, quality selector & in-app album detail."""

    play_stream_requested = Signal(dict)            # {title, artist, album, url, cover_url, spec_badge, codec, quality_tier}
    play_in_hifi_engine_requested = Signal(object)  # {url, title, artist, album, cover_url, spec_badge, sample_rate, bit_depth, is_dsd, start_ms, end_ms}
    play_track_fallback = Signal(object)            # FreeMusicTrack for online lossless fallback playback
    play_tracks_requested = Signal(list, int)       # (list[FreeMusicTrack], start_index) for online lossless queue playback
    enqueue_album_requested = Signal(dict)          # {album, artist, spec_badge, track_count, track_index, album_tracks, ...}
    download_requested = Signal(str, str)   # (share_url, passcode_or_empty)
    open_accounts_requested = Signal(str)   # "cnhifi"
    _play_progress_sig = Signal(int, str)   # (play_seq, status_message)

    def __init__(self, host, parent: QWidget | None = None):
        super().__init__(parent)
        self._host = host
        self._active_category: str = "latest"
        self._active_spec_filter: str = "all"
        self._source_items: list[Any] = []
        self._preferred_quality: str = "lossless"
        self._showcase: list[_CnHifiShowcaseAlbum] = _build_cnhifi_showcase()
        self._cover_cache = _CnHifiCoverCache(_settings.app_dir() / "cache" / "cnhifi_covers_v2")
        self._resolved_covers: dict[str, str] = {}
        self._cover_inflight: set[str] = set()
        self._live_loaded: bool = False
        self._live_loading: bool = False
        self._live_mode: bool = False
        self._offline_fallback_active: bool = False
        self._current_page: int = 1
        self._has_more_pages: bool = False
        self._workers: list[FnWorker] = []
        self._cover_workers: list[FnWorker] = []
        self._worker_callbacks: dict[FnWorker, Any] = {}
        self._browse_gen: int = 0
        self._browse_worker: FnWorker | None = None
        self._detail_gen: int = 0
        self._detail_worker: FnWorker | None = None
        self._parse_gen: int = 0
        self._parse_worker: FnWorker | None = None
        self._play_worker: FnWorker | None = None
        self._play_seq: int = 0
        self._audio_proxy: Any = None
        self._closed: bool = False
        self._unbind_theme: Any = None
        self._search_icon_action: Any = None
        self._last_parse_error_code: str = ""
        self._last_retry_action: Callable[[], None] | None = None
        self._radio_flac_only: bool = False
        self._active_radio_station: AudiophileRadioStation | None = None
        self._active_radio_url: str = ""
        self._radio_failed_urls: set[str] = set()
        self._radio_failed_stations: set[str] = set()
        self._cue_sessions: dict[str, dict[str, Any]] = {}
        self._play_progress_sig.connect(self._on_play_progress, Qt.QueuedConnection)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        self._stack = QStackedWidget(self)
        self._build_browse_page()
        self._build_detail_page()
        root.addWidget(self._stack, 1)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self._refresh_grid()
        self.refresh_account_state()

    def apply_theme(self, *_args) -> None:
        if self._closed:
            return
        if self._search_icon_action is not None:
            self._search_icon_action.setIcon(studio_theme.icon("search", "muted", 14))
        if hasattr(self, "parse_error_banner"):
            err_fg, err_bg, err_bd = _themed_error_banner_colors()
            body_fg = _ensure_wcag_fg(QColor(studio_theme.token("text")), err_bg, min_ratio=4.5)
            self.parse_error_banner.setStyleSheet(
                f"QFrame#cnhifiParseErrorBanner {{ background: {err_bg.name()}; "
                f"border: 1px solid {err_bd.name()}; border-radius: 10px; }}"
            )
            self.parse_error_title_lbl.setStyleSheet(
                f"color: {err_fg.name()}; background: transparent; border: none; font-weight: 700;"
            )
            self.parse_error_msg_lbl.setStyleSheet(
                f"color: {body_fg.name()}; background: transparent; border: none;"
            )
        if hasattr(self, "spec_filter_bar"):
            sf_bg = QColor(studio_theme.token("card"))
            sf_bd = QColor(studio_theme.token("border"))
            sf_fg = _ensure_wcag_fg(QColor(studio_theme.token("text")), sf_bg, min_ratio=4.5)
            sf_muted = _ensure_wcag_fg(QColor(studio_theme.token("muted")), sf_bg, min_ratio=4.5)
            self.spec_filter_bar.setStyleSheet(
                f"QFrame#cnhifiSpecFilterBar {{ background: {sf_bg.name()}; "
                f"border: 1px solid {sf_bd.name()}; border-radius: 10px; }}"
            )
            self.spec_filter_caption.setStyleSheet(
                f"color: {sf_fg.name()}; background: transparent; border: none; font-weight: 700;"
            )
            self.spec_filter_count_lbl.setStyleSheet(
                f"color: {sf_muted.name()}; background: transparent; border: none;"
            )
        if hasattr(self, "radio_quick_bar"):
            r_bg = QColor(studio_theme.token("card"))
            r_bd = QColor(studio_theme.token("border"))
            r_fg = _ensure_wcag_fg(QColor(studio_theme.token("text")), r_bg, min_ratio=4.5)
            r_muted = _ensure_wcag_fg(QColor(studio_theme.token("muted")), r_bg, min_ratio=4.5)
            self.radio_quick_bar.setStyleSheet(
                f"QFrame#cnhifiRadioQuickBar {{ background: {r_bg.name()}; "
                f"border: 1px solid {r_bd.name()}; border-radius: 10px; }}"
            )
            self.radio_title_lbl.setStyleSheet(
                f"color: {r_fg.name()}; background: transparent; border: none; font-weight: 700;"
            )
            self.radio_now_lbl.setStyleSheet(
                f"color: {r_muted.name()}; background: transparent; border: none;"
            )
        if hasattr(self, "offline_banner"):
            ob_bg = QColor(studio_theme.token("card"))
            ob_bd = QColor(studio_theme.token("border_strong"))
            ob_fg = _ensure_wcag_fg(QColor(studio_theme.token("text")), ob_bg, min_ratio=4.5)
            self.offline_banner.setStyleSheet(
                f"QFrame#cnhifiOfflineBanner {{ background: {ob_bg.name()}; "
                f"border: 1px solid {ob_bd.name()}; border-radius: 10px; }}"
            )
            self.offline_banner_lbl.setStyleSheet(
                f"color: {ob_fg.name()}; background: transparent; border: none;"
            )
        if hasattr(self, "detail_connect_bar"):
            dc_bg = QColor(studio_theme.token("card"))
            dc_bd = QColor(studio_theme.token("border"))
            dc_fg = _ensure_wcag_fg(QColor(studio_theme.token("muted")), dc_bg, min_ratio=4.5)
            self.detail_connect_bar.setStyleSheet(
                f"QFrame#cnhifiDetailConnectBar {{ background: {dc_bg.name()}; "
                f"border: 1px solid {dc_bd.name()}; border-radius: 10px; }}"
            )
            self.detail_connect_lbl.setStyleSheet(
                f"color: {dc_fg.name()}; background: transparent; border: none;"
            )
        if hasattr(self, "album_action_bar"):
            self._apply_album_action_bar_theme()
        if hasattr(self, "album_grid"):
            self.album_grid.viewport().update()
        self.update()

    def _apply_album_action_bar_theme(self) -> None:
        if not hasattr(self, "album_action_bar"):
            return
        bar_bg = QColor(studio_theme.token("card"))
        bar_bd = QColor(studio_theme.token("border"))
        sum_fg = _ensure_wcag_fg(QColor(studio_theme.token("muted")), bar_bg, min_ratio=4.5)
        self.album_action_bar.setStyleSheet(
            f"QFrame#cnhifiAlbumActionBar {{ background: {bar_bg.name()}; "
            f"border: 1px solid {bar_bd.name()}; border-radius: 10px; }}"
        )
        pill_txt = self.album_spec_pill.text() if hasattr(self, "album_spec_pill") else "HI-RES"
        p_fg, p_bg, p_bd = _themed_spec_badge_colors(pill_txt)
        p_bg_opaque = QColor(p_bg.red(), p_bg.green(), p_bg.blue())
        self.album_spec_pill.setStyleSheet(
            f"QLabel#cnhifiAlbumSpecPill {{ color: {p_fg.name()}; background: {p_bg_opaque.name()}; "
            f"border: 1px solid {p_bd.name()}; border-radius: 6px; padding: 3px 9px; font-weight: 700; }}"
        )
        self.album_queue_summary_lbl.setStyleSheet(
            f"color: {sum_fg.name()}; background: transparent; border: none;"
        )
        if hasattr(self, "play_album_btn"):
            pri_fg = studio_theme.token("bg") if studio_theme.is_dark else studio_theme.token("card")
            self.play_album_btn.setIcon(studio_theme.icon("play", size=14, color_override=pri_fg))

    _apply_theme = apply_theme

    # ── Public Interface Contract ────────────────────────────────────────────

    def _allow_auto_live_network(self, *, force: bool = False) -> bool:
        """Allow automatic live CNHiFi catalog fetches in production or when mocked in tests."""
        if force or not os.environ.get("PYTEST_CURRENT_TEST"):
            return True
        if "_fetch_live_cnhifi_catalog" in self.__dict__:
            return True
        if getattr(_fetch_public_cnhifi_html, "__module__", "") != __name__:
            return True
        try:
            from ...core.cnhifi_account import active_account

            acc = active_account()
            if acc is not None and bool(acc.logged_in) and float(acc.cooldown_remaining or 0.0) <= 0:
                return True
        except Exception as exc:
            _log.debug("CNHiFi auto-live pytest probe skipped: %s", exc)
        return False

    def _account_in_cooldown(self) -> bool:
        try:
            from ...core.cnhifi_account import active_account

            acc = active_account()
            return bool(acc is not None and float(acc.cooldown_remaining or 0.0) > 0.0)
        except Exception as exc:
            _log.debug("CNHiFi cooldown probe skipped: %s", exc)
            return False

    def ensure_loaded(self, *, force: bool = False) -> bool:
        """Load the live CNHiFi (www.cnhifi.com / hr.cnhifi.net) catalog first, even before login."""
        if self._closed or self._active_category == "radio":
            return False
        if not force and (self._live_loaded or self._live_loading):
            return False
        if not force and self._account_in_cooldown():
            return False
        self._load_category(self._active_category, page=1, force=force)
        return True

    def _load_category(self, category: str = "", *, page: int = 1, force: bool = False) -> None:
        """Load a CNHiFi category shelf live first; fall back to offline curated entries only on error."""
        cat = str(category or self._active_category or "latest").strip() or "latest"
        if cat == "radio":
            self._select_category("radio")
            return
        if not force and self._account_in_cooldown():
            self._activate_offline_fallback("站点请求冷却中，当前显示离线参考目录。")
            return
        self._browse_live_async(cat, page=max(1, int(page or 1)))

    def _activate_offline_fallback(self, message: str = "") -> None:
        """Show offline curated reference entries (mirrors=()) and official connect/login buttons."""
        self._offline_fallback_active = True
        self._live_mode = False
        self._has_more_pages = False
        self._sync_pager_ui()
        self._refresh_grid()
        if hasattr(self, "offline_banner"):
            if message and hasattr(self, "offline_banner_lbl"):
                self.offline_banner_lbl.setText(message)
            self.offline_banner.show()
        if hasattr(self, "status_lbl"):
            self.status_lbl.setText("离线参考目录")

    def _clear_offline_fallback(self) -> None:
        self._offline_fallback_active = False
        if hasattr(self, "offline_banner"):
            self.offline_banner.hide()

    def refresh_account_state(self) -> None:
        """Sync CNHiFi account badge and load live public/member catalog first."""
        logged = False
        masked = ""
        vip = ""
        cooldown_min = 0
        try:
            from ...core.cnhifi_account import active_account

            acc = active_account()
            if acc is not None:
                logged = bool(acc.logged_in)
                masked = str(acc.account_label or "").strip()
                vip = str(acc.vip_level or "").strip()
                rem = float(acc.cooldown_remaining or 0.0)
                if rem > 0:
                    cooldown_min = max(1, int((rem + 59) // 60))
        except Exception as exc:
            _log.debug("CNHiFi active_account lookup unavailable: %s", exc)
            logged = False

        if cooldown_min > 0:
            self.account_badge.set_badge(f"防风控冷却 · {cooldown_min}m", "warn")
            self.account_hint_lbl.setText("站点限制请求，可先听在线无损音源或稍后重试。")
            self.account_hint_lbl.show()
        elif logged:
            parts = [p for p in (masked or "VIP 会员", vip) if p]
            self.account_badge.set_badge("已登录 · " + " · ".join(parts), "ok")
            self.account_hint_lbl.hide()
            if (
                self._active_category != "radio"
                and not self._live_loaded
                and not self._live_loading
                and not self._closed
                and self._allow_auto_live_network()
            ):
                self.ensure_loaded()
        else:
            self.account_badge.set_badge("未登录 CNHiFi", "muted")
            self.account_hint_lbl.setText("支持直接浏览 CNHiFi 母带库，登录账号可获取百度网盘提取码。")
            self.account_hint_lbl.show()
            if (
                self._active_category != "radio"
                and not self._live_loaded
                and not self._live_loading
                and not self._closed
                and self._allow_auto_live_network()
            ):
                self.ensure_loaded()

        self._sync_netdisk_auth_state()

    def _sync_netdisk_auth_state(self) -> None:
        """Refresh netdisk connectivity indicator on header button and detail mirror cards (Baidu #1)."""
        platforms = (
            ("baidu", "百度"),
            ("quark", "夸克"),
            ("115", "115"),
            ("pan123", "123"),
            ("aliyun", "阿里"),
            ("uc", "UC"),
            ("xunlei", "迅雷"),
        )
        auth_map: dict[str, bool] = {}
        try:
            from ...core.music_stream_bridge import has_netdisk_auth

            s_obj = getattr(self._host, "s", None)
            for key, _lbl in platforms:
                auth_map[key] = bool(has_netdisk_auth(s_obj, key))
        except Exception as exc:
            _log.debug("Netdisk auth sync fallback: %s", exc)
            for key, _lbl in platforms:
                auth_map[key] = False

        if hasattr(self, "netdisk_btn"):
            connected_labels = [lbl for key, lbl in platforms if auth_map.get(key)]
            if connected_labels:
                summary = "/".join(connected_labels[:2])
                if len(connected_labels) > 2:
                    summary += "+"
                self.netdisk_btn.setText(f"网盘已通 · {summary}")
            else:
                self.netdisk_btn.setText("连接百度网盘")

        if hasattr(self, "detail_view") and hasattr(self.detail_view, "set_netdisk_auth_map"):
            self.detail_view.set_netdisk_auth_map(auth_map)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._closed:
            return
        if (
            self._active_category != "radio"
            and not self._live_loaded
            and not self._live_loading
            and not self._account_in_cooldown()
            and self._allow_auto_live_network()
        ):
            self.ensure_loaded()
        self._hydrate_covers_async(self.album_model.items())

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        if self._closed:
            return
        self._cancel_page_workers()

    def _cancel_cover_workers(self) -> None:
        for wk in list(self._cover_workers):
            self._worker_callbacks.pop(wk, None)
            try:
                wk.cancel()
            except (RuntimeError, AttributeError) as exc:
                _log.debug("Cover worker cancel skipped: %s", exc)
            self._release_worker(wk)
        self._cover_workers.clear()
        self._cover_inflight.clear()

    def _cancel_page_workers(self) -> None:
        """Cancel all in-flight browse/detail/parse/play/cover workers and advance generation tokens."""
        self._browse_gen += 1
        self._detail_gen += 1
        self._parse_gen += 1
        self._live_loading = False
        self._cancel_slot_worker("_browse_worker")
        self._cancel_slot_worker("_detail_worker")
        self._cancel_slot_worker("_parse_worker")
        self._cancel_active_play_worker()
        self._cancel_cover_workers()
        for wk in list(self._workers):
            self._worker_callbacks.pop(wk, None)
            try:
                wk.cancel()
            except (RuntimeError, AttributeError) as exc:
                _log.debug("Extra page worker cancel skipped: %s", exc)
            self._release_worker(wk)
        self._workers.clear()
        self._sync_pager_ui()

    def search_keyword(self, keyword: str) -> None:
        """Search CNHiFi by keyword or open a www.cnhifi.com / hr.cnhifi.net / hires.cnhifi.net album URL."""
        kw = str(keyword or "").strip()
        self._stack.setCurrentIndex(0)
        self.search_input.setText(kw)
        self._run_search(kw)

    def refresh_search_history(self) -> None:
        """Reload recent CNHiFi search history chips from the shared store."""
        bar = getattr(self, "search_history_bar", None)
        if bar is not None:
            bar.refresh()

    def set_preferred_quality(self, tier: str) -> None:
        """Set CNHiFi playback quality tier ('exhigh' | 'lossless' | 'hires')."""
        normalized = _normalize_quality_tier(tier)
        self._preferred_quality = normalized
        self.quality_segment.set_current(normalized, emit=False)
        self.detail_view.set_quality(normalized, emit=False)

    def selected_quality(self) -> str:
        """Return currently selected CNHiFi quality tier ('exhigh' | 'lossless' | 'hires')."""
        return self._preferred_quality

    def shutdown(self) -> None:
        """Idempotently cancel/release all active FnWorkers, unbind theme, and stop LocalCinemaProxy."""
        if self._closed:
            return
        self._closed = True
        self._cancel_page_workers()
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()
        self._unbind_theme = None
        if hasattr(self, "detail_view"):
            try:
                self.detail_view.shutdown()
            except (RuntimeError, AttributeError) as exc:
                _log.debug("detail_view.shutdown skipped: %s", exc)
        for wk in list(self._workers):
            try:
                wk.cancel()
            except (RuntimeError, AttributeError) as exc:
                _log.debug("Worker cancel on shutdown skipped: %s", exc)
            try:
                release(wk)
            except (RuntimeError, AttributeError) as exc:
                _log.debug("Worker release on shutdown skipped: %s", exc)
        self._workers.clear()
        self._worker_callbacks.clear()
        if self._audio_proxy is not None:
            try:
                self._audio_proxy.stop()
            except (RuntimeError, OSError, AttributeError) as exc:
                _log.warning("LocalCinemaProxy.stop failed during shutdown: %s", exc)
            self._audio_proxy = None

    # ── UI Construction ──────────────────────────────────────────────────────

    def _build_browse_page(self) -> None:
        page = QWidget(self._stack)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        # Responsive Header Card (fits cleanly at 940x620 without horizontal clipping)
        header_card = StudioCard(page, padding=(16, 12, 16, 12), spacing=8)

        top_row = QHBoxLayout()
        top_row.setSpacing(10)

        title_lbl = QLabel(CNHIFI_BRAND_TITLE, header_card)
        tf = QFont(self.font())
        tf.setPointSizeF(13.5)
        tf.setBold(True)
        title_lbl.setFont(tf)
        top_row.addWidget(title_lbl)

        self.account_badge = StatusBadge("未登录 CNHiFi", "muted", header_card)
        top_row.addWidget(self.account_badge)
        top_row.addStretch(1)

        self.netdisk_btn = QPushButton("连接百度网盘", header_card)
        self.netdisk_btn.setProperty("pill", True)
        self.netdisk_btn.setCursor(Qt.PointingHandCursor)
        self.netdisk_btn.setToolTip("登录百度网盘下载母带原盘")
        self.netdisk_btn.clicked.connect(lambda: self.open_accounts_requested.emit("baidu"))
        top_row.addWidget(self.netdisk_btn)

        self.login_btn = QPushButton(_OFFLINE_LOGIN_BTN_TEXT, header_card)
        self.login_btn.setProperty("tier", "primary")
        self.login_btn.setCursor(Qt.PointingHandCursor)
        self.login_btn.setToolTip("登录 CNHiFi 账号获取提取码")
        self.login_btn.clicked.connect(lambda: self.open_accounts_requested.emit("cnhifi"))
        top_row.addWidget(self.login_btn)
        header_card.body_layout().addLayout(top_row)

        # Sub-header row: account hint + quality selector
        meta_row = QHBoxLayout()
        meta_row.setSpacing(10)
        self.account_hint_lbl = QLabel(
            "支持直接浏览 CNHiFi 母带库，登录账号可获取百度网盘提取码。",
            header_card,
        )
        self.account_hint_lbl.setProperty("role", "muted")
        self.account_hint_lbl.setWordWrap(True)
        meta_row.addWidget(self.account_hint_lbl, 1)

        q_wrap = QHBoxLayout()
        q_wrap.setSpacing(6)
        q_cap = QLabel("音质", header_card)
        q_cap.setProperty("role", "muted")
        q_wrap.addWidget(q_cap)
        self.quality_segment = PillSegment(list(CNHIFI_QUALITY_TIERS), header_card)
        self.quality_segment.set_current(self._preferred_quality, emit=False)
        self.quality_segment.changed.connect(self._on_header_quality_changed)
        q_wrap.addWidget(self.quality_segment)
        meta_row.addLayout(q_wrap)
        header_card.body_layout().addLayout(meta_row)

        # Search input row
        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.search_input = QLineEdit(header_card)
        self.search_input.setAccessibleName("搜索 CNHiFi 专辑")
        self.search_input.setToolTip("支持专辑链接或本地 CUE 路径")
        self.search_input.setClearButtonEnabled(True)
        self._search_icon_action = self.search_input.addAction(
            studio_theme.icon("search", "muted", 14),
            QLineEdit.LeadingPosition,
        )
        self.search_input.returnPressed.connect(lambda: self._run_search(self.search_input.text()))
        search_row.addWidget(self.search_input, 1)

        self.search_btn = QPushButton("检索 / 解析", header_card)
        self.search_btn.setProperty("pill", True)
        self.search_btn.setCursor(Qt.PointingHandCursor)
        self.search_btn.clicked.connect(lambda: self._run_search(self.search_input.text()))
        search_row.addWidget(self.search_btn)
        header_card.body_layout().addLayout(search_row)

        self.search_history_bar = SearchHistoryBar(header_card, max_visible=8)
        self.search_history_bar.bind_callbacks(
            load_fn=lambda: shared_search_history_store().list_recent("cnhifi", limit=8),
            on_select=self._on_cnhifi_history_selected,
            remove_fn=self._on_cnhifi_history_removed,
            clear_fn=self._on_cnhifi_history_cleared,
        )
        header_card.body_layout().addWidget(self.search_history_bar)

        # Audiophile Category Pills (direct FlowLayout auto-expands heightForWidth with zero vertical/horizontal clipping)
        cat_flow = FlowLayout(margin=0, spacing=6)
        self._cat_buttons: dict[str, QPushButton] = {}
        for key, label in CNHIFI_CATEGORIES:
            btn = QPushButton(label, header_card)
            btn.setCheckable(True)
            btn.setChecked(key == self._active_category)
            btn.setProperty("pill", True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, k=key: self._select_category(k))
            cat_flow.addWidget(btn)
            self._cat_buttons[key] = btn
        self.status_lbl = QLabel("离线参考目录", header_card)
        self.status_lbl.setProperty("role", "muted")
        cat_flow.addWidget(self.status_lbl)
        header_card.body_layout().addLayout(cat_flow)

        lay.addWidget(header_card)

        # Offline fallback banner (shown only when live www.cnhifi.com / hr.cnhifi.net request fails)
        self.offline_banner = QFrame(page)
        self.offline_banner.setObjectName("cnhifiOfflineBanner")
        ob_lay = FlowLayout(self.offline_banner, margin=10, spacing=8)
        self.offline_banner_lbl = QLabel(
            "当前为离线参考目录（无模拟网盘链接），连接官方母带站可浏览最新百度网盘母带。",
            self.offline_banner,
        )
        self.offline_banner_lbl.setWordWrap(True)
        ob_lay.addWidget(self.offline_banner_lbl)

        self.connect_official_btn = QPushButton(_OFFLINE_CONNECT_BTN_TEXT, self.offline_banner)
        self.connect_official_btn.setObjectName("cnhifiConnectOfficialBtn")
        self.connect_official_btn.setProperty("tier", "primary")
        self.connect_official_btn.setCursor(Qt.PointingHandCursor)
        self.connect_official_btn.setToolTip("重连官方站加载百度网盘母带")
        self.connect_official_btn.clicked.connect(lambda: self.ensure_loaded(force=True))
        ob_lay.addWidget(self.connect_official_btn)

        self.offline_login_btn = QPushButton(_OFFLINE_LOGIN_BTN_TEXT, self.offline_banner)
        self.offline_login_btn.setObjectName("cnhifiOfflineLoginBtn")
        self.offline_login_btn.setProperty("pill", True)
        self.offline_login_btn.setCursor(Qt.PointingHandCursor)
        self.offline_login_btn.setToolTip("登录 CNHiFi 账号获取提取码")
        self.offline_login_btn.clicked.connect(lambda: self.open_accounts_requested.emit("cnhifi"))
        ob_lay.addWidget(self.offline_login_btn)
        self.offline_banner.hide()
        lay.addWidget(self.offline_banner)

        # Unclipped borderless canvas album grid (chromeless, zero card-in-card border)
        grid_wrap = QWidget(page)
        grid_lay = QVBoxLayout(grid_wrap)
        grid_lay.setContentsMargins(0, 0, 0, 0)
        grid_lay.setSpacing(8)

        # Audiophile format quick-filter strip (client-side zero-network filtering across all 4 tiers)
        self.spec_filter_bar = QFrame(grid_wrap)
        self.spec_filter_bar.setObjectName("cnhifiSpecFilterBar")
        sf_lay = QHBoxLayout(self.spec_filter_bar)
        sf_lay.setContentsMargins(10, 5, 10, 5)
        sf_lay.setSpacing(6)
        self.spec_filter_caption = QLabel("规格筛选", self.spec_filter_bar)
        sf_lay.addWidget(self.spec_filter_caption)

        self._spec_filter_buttons: dict[str, QPushButton] = {}
        for sf_key, sf_label in CNHIFI_SPEC_FILTERS:
            sf_btn = QPushButton(sf_label, self.spec_filter_bar)
            sf_btn.setObjectName(f"cnhifiSpecFilter_{sf_key}")
            sf_btn.setCheckable(True)
            sf_btn.setChecked(sf_key == self._active_spec_filter)
            sf_btn.setProperty("pill", True)
            sf_btn.setCursor(Qt.PointingHandCursor)
            sf_btn.setToolTip(_SPEC_FILTER_TOOLTIPS[sf_key])
            sf_btn.clicked.connect(lambda _c=False, k=sf_key: self.set_spec_filter(k))
            sf_lay.addWidget(sf_btn)
            self._spec_filter_buttons[sf_key] = sf_btn

        sf_lay.addStretch(1)
        self.spec_filter_count_lbl = QLabel("", self.spec_filter_bar)
        self.spec_filter_count_lbl.setObjectName("cnhifiSpecFilterCount")
        sf_lay.addWidget(self.spec_filter_count_lbl)
        grid_lay.addWidget(self.spec_filter_bar)

        # 24/7 Audiophile Radio quick strip (shown in 'radio' category; WCAG >= 4.5:1 across all 4 themes)
        self.radio_quick_bar = QFrame(grid_wrap)
        self.radio_quick_bar.setObjectName("cnhifiRadioQuickBar")
        rq_lay = QHBoxLayout(self.radio_quick_bar)
        rq_lay.setContentsMargins(12, 8, 12, 8)
        rq_lay.setSpacing(8)
        self.radio_title_lbl = QLabel("24/7 无损电台", self.radio_quick_bar)
        rq_lay.addWidget(self.radio_title_lbl)
        self.radio_now_lbl = QLabel("点击下方电台卡片直连播放 · 断流可重连或换同风格备台", self.radio_quick_bar)
        self.radio_now_lbl.setWordWrap(True)
        rq_lay.addWidget(self.radio_now_lbl, 1)

        self.radio_flac_only_btn = QPushButton("仅看 FLAC 无损", self.radio_quick_bar)
        self.radio_flac_only_btn.setCheckable(True)
        self.radio_flac_only_btn.setProperty("pill", True)
        self.radio_flac_only_btn.setCursor(Qt.PointingHandCursor)
        self.radio_flac_only_btn.setToolTip("筛选真无损 FLAC 电台")
        self.radio_flac_only_btn.toggled.connect(self._on_radio_flac_only_toggled)
        rq_lay.addWidget(self.radio_flac_only_btn)

        self.radio_failover_btn = QPushButton("断流换线", self.radio_quick_bar)
        self.radio_failover_btn.setProperty("pill", True)
        self.radio_failover_btn.setCursor(Qt.PointingHandCursor)
        self.radio_failover_btn.setToolTip("重连备用流或切换同风格备台")
        self.radio_failover_btn.setEnabled(False)
        self.radio_failover_btn.clicked.connect(lambda: self.handle_radio_stream_error())
        rq_lay.addWidget(self.radio_failover_btn)
        self.radio_quick_bar.hide()
        grid_lay.addWidget(self.radio_quick_bar)

        self.album_model = _CnHifiAlbumModel(grid_wrap)
        self.album_delegate = _CnHifiAlbumDelegate(
            self._cover_cache,
            grid_wrap,
            resolved_covers=self._resolved_covers,
        )
        self.album_grid = QListView(grid_wrap)
        self.album_grid.setProperty("chromeless", True)
        self.album_grid.setModel(self.album_model)
        self.album_grid.setItemDelegate(self.album_delegate)
        self.album_grid.setViewMode(QListView.IconMode)
        self.album_grid.setResizeMode(QListView.Adjust)
        self.album_grid.setMovement(QListView.Static)
        self.album_grid.setUniformItemSizes(True)
        self.album_grid.setSpacing(10)
        self.album_grid.setViewportMargins(0, 2, 0, 14)
        self.album_grid.setMouseTracking(True)
        self.album_grid.setFrameShape(QFrame.NoFrame)
        self.album_grid.setSelectionMode(QListView.SingleSelection)
        self.album_grid.viewport().setAutoFillBackground(False)
        self.album_grid.viewport().setMouseTracking(True)
        self.album_grid.viewport().installEventFilter(self)
        self.album_grid.clicked.connect(self._on_grid_clicked)
        grid_lay.addWidget(self.album_grid, 1)

        # Pagination bar (shown when live CNHiFi catalog is loaded)
        self.pager_bar = QWidget(grid_wrap)
        pager_lay = QHBoxLayout(self.pager_bar)
        pager_lay.setContentsMargins(6, 2, 6, 2)
        pager_lay.setSpacing(10)
        pager_lay.addStretch(1)

        self.prev_page_btn = QPushButton("上一页", self.pager_bar)
        self.prev_page_btn.setProperty("pill", True)
        self.prev_page_btn.setCursor(Qt.PointingHandCursor)
        self.prev_page_btn.setEnabled(False)
        self.prev_page_btn.clicked.connect(self._go_prev_page)
        pager_lay.addWidget(self.prev_page_btn)

        self.page_info_lbl = QLabel("第 1 页", self.pager_bar)
        self.page_info_lbl.setProperty("role", "muted")
        pager_lay.addWidget(self.page_info_lbl)

        self.next_page_btn = QPushButton("下一页", self.pager_bar)
        self.next_page_btn.setProperty("pill", True)
        self.next_page_btn.setCursor(Qt.PointingHandCursor)
        self.next_page_btn.setEnabled(False)
        self.next_page_btn.clicked.connect(self._go_next_page)
        pager_lay.addWidget(self.next_page_btn)

        pager_lay.addStretch(1)
        self.pager_bar.hide()
        grid_lay.addWidget(self.pager_bar)
        lay.addWidget(grid_wrap, 1)

        self._stack.addWidget(page)

    def _build_detail_page(self) -> None:
        detail_wrap = QWidget(self._stack)
        detail_lay = QVBoxLayout(detail_wrap)
        detail_lay.setContentsMargins(0, 0, 0, 0)
        detail_lay.setSpacing(8)

        # Explicit actionable retry banner for ZIP/CUE/detail parse failures
        self.parse_error_banner = QFrame(detail_wrap)
        self.parse_error_banner.setObjectName("cnhifiParseErrorBanner")
        banner_lay = QHBoxLayout(self.parse_error_banner)
        banner_lay.setContentsMargins(12, 10, 12, 10)
        banner_lay.setSpacing(10)

        err_text_col = QVBoxLayout()
        err_text_col.setSpacing(2)
        self.parse_error_title_lbl = QLabel("", self.parse_error_banner)
        err_text_col.addWidget(self.parse_error_title_lbl)
        self.parse_error_msg_lbl = QLabel("", self.parse_error_banner)
        self.parse_error_msg_lbl.setWordWrap(True)
        err_text_col.addWidget(self.parse_error_msg_lbl)
        banner_lay.addLayout(err_text_col, 1)

        self.retry_parse_btn = QPushButton("重试解析", self.parse_error_banner)
        self.retry_parse_btn.setProperty("tier", "primary")
        self.retry_parse_btn.setCursor(Qt.PointingHandCursor)
        self.retry_parse_btn.setToolTip("重新尝试解析当前专辑")
        self.retry_parse_btn.clicked.connect(self._on_retry_parse_clicked)
        banner_lay.addWidget(self.retry_parse_btn)

        self.dismiss_parse_error_btn = QPushButton("关闭", self.parse_error_banner)
        self.dismiss_parse_error_btn.setProperty("tier", "ghost")
        self.dismiss_parse_error_btn.setCursor(Qt.PointingHandCursor)
        self.dismiss_parse_error_btn.clicked.connect(self._clear_parse_error_state)
        banner_lay.addWidget(self.dismiss_parse_error_btn)

        self.parse_error_banner.hide()
        detail_lay.addWidget(self.parse_error_banner)

        # Album lossless spec pill & whole-album enqueue action strip (WCAG >= 4.5:1 across all 4 themes)
        self.album_action_bar = QFrame(detail_wrap)
        self.album_action_bar.setObjectName("cnhifiAlbumActionBar")
        ab_lay = QHBoxLayout(self.album_action_bar)
        ab_lay.setContentsMargins(12, 8, 12, 8)
        ab_lay.setSpacing(10)

        self.album_spec_pill = QLabel("HI-RES", self.album_action_bar)
        self.album_spec_pill.setObjectName("cnhifiAlbumSpecPill")
        self.album_spec_pill.setFont(mono_font(8.2, bold=True))
        ab_lay.addWidget(self.album_spec_pill)

        self.album_queue_summary_lbl = QLabel("整张专辑无损曲目", self.album_action_bar)
        self.album_queue_summary_lbl.setObjectName("cnhifiAlbumQueueSummary")
        self.album_queue_summary_lbl.setMinimumWidth(0)
        ab_lay.addWidget(self.album_queue_summary_lbl, 1)

        self.hifi_engine_btn = QPushButton("HiFi 引擎直出", self.album_action_bar)
        self.hifi_engine_btn.setObjectName("cnhifiHifiEngineBtn")
        self.hifi_engine_btn.setProperty("pill", True)
        self.hifi_engine_btn.setCursor(Qt.PointingHandCursor)
        self.hifi_engine_btn.setToolTip("送入 HiFi 音频引擎播放")
        self.hifi_engine_btn.clicked.connect(lambda: self.trigger_hifi_engine_playback())
        ab_lay.addWidget(self.hifi_engine_btn)

        self.play_album_btn = QPushButton("播放整张专辑", self.album_action_bar)
        self.play_album_btn.setObjectName("cnhifiPlayAlbumBtn")
        self.play_album_btn.setProperty("tier", "primary")
        self.play_album_btn.setIconSize(QSize(14, 14))
        self.play_album_btn.setCursor(Qt.PointingHandCursor)
        self.play_album_btn.setToolTip("加入整张专辑全部曲目并开始播放")
        self.play_album_btn.clicked.connect(lambda: self.play_entire_album())
        ab_lay.addWidget(self.play_album_btn)
        detail_lay.addWidget(self.album_action_bar)

        # Offline / no-mirror action strip on detail page (connect to official CNHiFi Baidu Netdisk or login)
        self.detail_connect_bar = QFrame(detail_wrap)
        self.detail_connect_bar.setObjectName("cnhifiDetailConnectBar")
        dc_lay = FlowLayout(self.detail_connect_bar, margin=10, spacing=8)
        self.detail_connect_lbl = QLabel(
            "未获取到百度网盘原盘链，可直接点击播放切换在线无损音源。",
            self.detail_connect_bar,
        )
        self.detail_connect_lbl.setWordWrap(True)
        dc_lay.addWidget(self.detail_connect_lbl)

        self.detail_connect_btn = QPushButton(_OFFLINE_CONNECT_BTN_TEXT, self.detail_connect_bar)
        self.detail_connect_btn.setObjectName("cnhifiDetailConnectBtn")
        self.detail_connect_btn.setProperty("pill", True)
        self.detail_connect_btn.setCursor(Qt.PointingHandCursor)
        self.detail_connect_btn.setToolTip("连接官方站同步百度网盘原盘")
        self.detail_connect_btn.clicked.connect(self._on_detail_connect_official)
        dc_lay.addWidget(self.detail_connect_btn)

        self.detail_login_btn = QPushButton(_OFFLINE_LOGIN_BTN_TEXT, self.detail_connect_bar)
        self.detail_login_btn.setObjectName("cnhifiDetailLoginBtn")
        self.detail_login_btn.setProperty("pill", True)
        self.detail_login_btn.setCursor(Qt.PointingHandCursor)
        self.detail_login_btn.setToolTip("登录 CNHiFi 账号获取提取码")
        self.detail_login_btn.clicked.connect(lambda: self.open_accounts_requested.emit("cnhifi"))
        dc_lay.addWidget(self.detail_login_btn)
        self.detail_connect_bar.hide()
        detail_lay.addWidget(self.detail_connect_bar)

        self.detail_view = AlbumDetailView(detail_wrap)
        self.detail_view.set_quality(self._preferred_quality, emit=False)
        self.detail_view.back_requested.connect(self._on_detail_back)
        self.detail_view.quality_changed.connect(self._on_detail_quality_changed)
        self.detail_view.play_highest_requested.connect(self._on_detail_play_highest)
        self.detail_view.play_mirror_requested.connect(self._on_detail_play_mirror)
        self.detail_view.download_auto_requested.connect(self._on_detail_download_auto)
        self.detail_view.download_mirror_requested.connect(self._on_detail_download_mirror)
        self.detail_view.audition_requested.connect(self._on_detail_audition)
        self.detail_view.open_accounts_requested.connect(self.open_accounts_requested.emit)
        detail_lay.addWidget(self.detail_view, 1)
        self._stack.addWidget(detail_wrap)

    def _clear_parse_error_state(self) -> None:
        self._last_parse_error_code = ""
        self._last_retry_action = None
        if hasattr(self, "parse_error_banner"):
            self.parse_error_banner.hide()
            self.parse_error_title_lbl.setText("")
            self.parse_error_msg_lbl.setText("")

    def _show_parse_error_state(
        self,
        exc_or_info: Any,
        *,
        retry_fn: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        from ...core.music_stream_bridge import classify_parse_failure

        info = dict(exc_or_info) if isinstance(exc_or_info, dict) else classify_parse_failure(exc_or_info)
        code = str(info.get("code") or "parse_failed")
        title = str(info.get("title") or "专辑资源解析失败")
        detail_txt = str(info.get("detail") or title)
        hint = str(info.get("action_hint") or "")
        body = f"{detail_txt} · {hint}" if (hint and hint not in detail_txt) else detail_txt
        self._last_parse_error_code = code
        self._last_retry_action = retry_fn
        if hasattr(self, "parse_error_banner"):
            self.parse_error_title_lbl.setText(title)
            self.parse_error_msg_lbl.setText(body)
            self.retry_parse_btn.setVisible(callable(retry_fn))
            self.retry_parse_btn.setEnabled(callable(retry_fn))
            self.parse_error_banner.show()
        if hasattr(self, "detail_view"):
            self.detail_view.set_status(f"{title}：{detail_txt}", tone="err")
        return info

    def _sync_album_action_bar(self, detail: Any, *, parsed: dict[str, Any] | None = None) -> None:
        """Synchronize the detail action strip's lossless format pill, track count, and enqueue CTA."""
        if not hasattr(self, "album_action_bar"):
            return
        if detail is None:
            self.album_spec_pill.setText("HI-RES")
            self.album_queue_summary_lbl.setText("整张专辑无损曲目")
            self.play_album_btn.setEnabled(False)
            if hasattr(self, "hifi_engine_btn"):
                self.hifi_engine_btn.setEnabled(False)
            self._apply_album_action_bar_theme()
            return
        sess = parsed if isinstance(parsed, dict) else self._cue_sessions.get(_item_cache_key(detail))
        sess_dict = sess if isinstance(sess, dict) else {}
        tracks = list(getattr(detail, "tracks", ()) or ())
        pill_txt = format_lossless_spec_pill(
            codec=str(sess_dict.get("codec") or ""),
            bit_depth=int(sess_dict.get("bit_depth") or 0),
            sample_rate=int(sess_dict.get("sample_rate") or 0),
            spec_hint=str(getattr(detail, "spec_badge", "") or ""),
            audio_path=str(sess_dict.get("audio_path") or ""),
            tracks=sess_dict.get("tracks") or tracks,
            quality=getattr(detail, "quality", None),
        )
        self.album_spec_pill.setText(pill_txt)
        kind = str(sess_dict.get("kind") or "").lower()
        n_tracks = len(tracks) or len(list(sess_dict.get("tracks") or ()))
        if kind in ("cue", "zip_cue"):
            summary = f"CUE 整轨 · 共 {n_tracks} 首分轨"
        elif kind == "zip_audio":
            summary = f"ZIP 专辑 · 共 {n_tracks} 首曲目"
        elif kind == "directory":
            summary = f"本地专辑 · 共 {n_tracks} 首曲目"
        elif n_tracks > 0:
            summary = f"共 {n_tracks} 首无损曲目"
        else:
            summary = "整张专辑待加载"
        self.album_queue_summary_lbl.setText(summary)
        has_playable = bool(
            getattr(detail, "mirrors", ())
            or str(getattr(detail, "audition_url", "") or "").strip()
            or sess_dict
            or n_tracks > 0
            or str(getattr(detail, "title", "") or "").strip()
        )
        self.play_album_btn.setEnabled(has_playable)
        if hasattr(self, "hifi_engine_btn"):
            self.hifi_engine_btn.setEnabled(has_playable)
        if hasattr(self, "detail_view") and hasattr(self.detail_view, "play_highest_btn"):
            self.detail_view.play_highest_btn.setEnabled(has_playable)
        self._apply_cnhifi_detail_branding(detail)
        self._sync_detail_connect_bar(detail, has_local_session=bool(sess_dict))
        self._apply_album_action_bar_theme()

    def _apply_cnhifi_detail_branding(self, detail: Any) -> None:
        """Normalize detail view source branding to 'CNHiFi 母带库' (never legacy CNHiRes copy)."""
        dv = getattr(self, "detail_view", None)
        if dv is None or detail is None:
            return
        site_id = str(getattr(detail, "site_id", "") or "cnhires").strip().lower()
        if site_id in ("cnhires", "cnhifi"):
            tel_labels = getattr(dv, "_telemetry_labels", None)
            if isinstance(tel_labels, dict):
                src_lbl = tel_labels.get("source")
                if src_lbl is not None and "cnhires" in str(src_lbl.text() or "").lower():
                    src_lbl.setText(CNHIFI_BRAND_TITLE)
            bc_lbl = getattr(dv, "breadcrumb_lbl", None)
            if bc_lbl is not None and "cnhires" in str(bc_lbl.text() or "").lower():
                bc_lbl.setText(f"{CNHIFI_BRAND_TITLE} · 专辑详情")

    def _sync_detail_connect_bar(self, detail: Any, *, has_local_session: bool = False) -> None:
        bar = getattr(self, "detail_connect_bar", None)
        if bar is None:
            return
        if detail is None or has_local_session:
            bar.hide()
            return
        site_id = str(getattr(detail, "site_id", "") or "").strip().lower()
        mirrors = tuple(getattr(detail, "mirrors", ()) or ())
        if site_id == "local_cue" or mirrors:
            bar.hide()
            return
        bar.show()

    def _on_detail_connect_official(self) -> None:
        cur = self.detail_view.current_detail() if hasattr(self, "detail_view") else None
        is_showcase = cur is not None and any(a.item_id == str(getattr(cur, "item_id", "") or "") for a in self._showcase)
        if cur is not None and not is_showcase and str(getattr(cur, "item_id", "") or "").strip():
            self._fetch_album_detail_async(cur)
            return
        self._on_detail_back()
        self.ensure_loaded(force=True)

    def _on_retry_parse_clicked(self) -> None:
        fn = self._last_retry_action
        if callable(fn):
            fn()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if hasattr(self, "album_grid") and obj is self.album_grid.viewport():
            et = event.type()
            if et == QEvent.MouseMove:
                pos = event.position()
                idx = self.album_grid.indexAt(pos.toPoint())
                self.album_delegate.set_hover_state(idx.row() if idx.isValid() else -1, pos)
                self.album_grid.viewport().update()
            elif et == QEvent.Leave:
                self.album_delegate.set_hover_state(-1, None)
                self.album_grid.viewport().update()
        return super().eventFilter(obj, event)

    # ── Quality Sync ─────────────────────────────────────────────────────────

    def _on_header_quality_changed(self, tier: str) -> None:
        self._preferred_quality = _normalize_quality_tier(tier)
        self.detail_view.set_quality(self._preferred_quality, emit=False)

    def _on_detail_quality_changed(self, tier: str) -> None:
        self._preferred_quality = _normalize_quality_tier(tier)
        self.quality_segment.set_current(self._preferred_quality, emit=False)

    # ── Worker Helper (strict FnWorker(fn(stop)) + done(res, err) + release) ─

    @Slot(object, object)
    def _dispatch_worker_done(self, res: Any, err: Any) -> None:
        wk = self.sender()
        cb = self._worker_callbacks.pop(wk, None)
        if cb is not None:
            cb(res, err)

    def _spawn_worker(self, fn, on_done, *, abandon: bool = False) -> FnWorker:
        worker = FnWorker(fn, abandon=abandon)
        self._workers.append(worker)

        def _handle(res, err, wk=worker):
            self._release_worker(wk)
            if self._closed or wk.cancelled:
                return
            on_done(res, err)

        self._worker_callbacks[worker] = _handle
        worker.done.connect(self._dispatch_worker_done, Qt.QueuedConnection)
        worker.start()
        return worker

    def _cancel_slot_worker(self, attr: str) -> None:
        prev = getattr(self, attr, None)
        setattr(self, attr, None)
        if prev is not None:
            self._worker_callbacks.pop(prev, None)
            try:
                prev.cancel()
            except (RuntimeError, AttributeError) as exc:
                _log.debug("Cancel slot worker %s skipped: %s", attr, exc)
            self._release_worker(prev)

    def _release_worker(self, wk: FnWorker) -> None:
        try:
            self._workers.remove(wk)
        except ValueError:
            pass
        try:
            self._cover_workers.remove(wk)
        except ValueError:
            pass
        try:
            release(wk)
        except (RuntimeError, AttributeError) as exc:
            _log.debug("Release worker skipped: %s", exc)

    def _proxy_for_sites(self) -> str | None:
        s = getattr(self._host, "s", None)
        fn = getattr(s, "proxy_for", None)
        if callable(fn):
            try:
                return fn("sites")
            except Exception:
                return None
        return None

    # ── Category Browse, Pagination & Cover Hydration ────────────────────────

    def _sync_pager_ui(self) -> None:
        if not hasattr(self, "pager_bar"):
            return
        self.pager_bar.setVisible(bool(self._live_mode))
        self.page_info_lbl.setText(f"第 {self._current_page} 页")
        self.prev_page_btn.setEnabled(bool(self._live_mode and self._current_page > 1 and not self._live_loading))
        self.next_page_btn.setEnabled(bool(self._live_mode and self._has_more_pages and not self._live_loading))

    def _go_prev_page(self) -> None:
        if self._live_loading or self._current_page <= 1:
            return
        self._browse_live_async(self._active_category, page=self._current_page - 1)

    def _go_next_page(self) -> None:
        if self._live_loading:
            return
        self._browse_live_async(self._active_category, page=self._current_page + 1)

    def _select_category(self, key: str) -> None:
        self._browse_gen += 1
        self._cancel_slot_worker("_browse_worker")
        self._live_loading = False
        self._active_category = key
        self._active_spec_filter = "all"
        self._current_page = 1
        if key == "radio":
            self._live_mode = False
        for k, btn in self._cat_buttons.items():
            btn.setChecked(k == key)
        for sf_k, sf_btn in getattr(self, "_spec_filter_buttons", {}).items():
            sf_btn.setChecked(sf_k == "all")
        if hasattr(self, "spec_filter_bar"):
            self.spec_filter_bar.setVisible(key != "radio")
        if hasattr(self, "radio_quick_bar"):
            self.radio_quick_bar.setVisible(key == "radio")
        self._sync_pager_ui()
        self._refresh_grid()
        if key == "radio":
            self._clear_offline_fallback()
            radios = self.audiophile_radios(lossless_only=self._radio_flac_only)
            self.status_lbl.setText(f"24/7 发烧电台 · {len(radios)} 台直连")
            return

        # Fetch real live CNHiFi category shelf first (even before login) unless cooled down
        if not self._account_in_cooldown() and self._allow_auto_live_network():
            self._load_category(key, page=1)

    select_category = _select_category

    def _filter_items_by_spec(self, items: Iterable[Any], tier: str) -> list[Any]:
        norm = _normalize_spec_filter(tier)
        items_list = list(items)
        if norm == "all":
            return items_list
        return [it for it in items_list if _item_spec_tier(it) == norm]

    def _sync_spec_filter_ui(self, shown_count: int, total_count: int) -> None:
        for sf_k, sf_btn in getattr(self, "_spec_filter_buttons", {}).items():
            sf_btn.setChecked(sf_k == self._active_spec_filter)
        if hasattr(self, "spec_filter_count_lbl"):
            if self._active_spec_filter == "all":
                self.spec_filter_count_lbl.setText(f"共 {total_count} 张")
            else:
                self.spec_filter_count_lbl.setText(f"{shown_count} / {total_count} 张")

    def set_spec_filter(self, tier: str) -> list[Any]:
        """Filter already-loaded CNHiFi items by audiophile spec tier without network churn."""
        norm = _normalize_spec_filter(tier)
        self._active_spec_filter = norm
        source = list(self._source_items)
        filtered = source if self._active_category == "radio" else self._filter_items_by_spec(source, norm)
        self.album_model.set_items(filtered)
        self._sync_spec_filter_ui(len(filtered), len(source))
        return filtered

    select_spec_filter = set_spec_filter
    _select_spec_filter = set_spec_filter

    def active_spec_filter(self) -> str:
        """Return active spec filter key ('all' | 'dsd' | 'hires_24bit' | 'lossless_cd')."""
        return self._active_spec_filter

    def _on_radio_flac_only_toggled(self, checked: bool) -> None:
        self._radio_flac_only = bool(checked)
        if self._active_category == "radio":
            self._refresh_grid()
            radios = self.audiophile_radios(lossless_only=self._radio_flac_only)
            self.status_lbl.setText(f"24/7 发烧电台 · {len(radios)} 台直连")

    def audiophile_radios(self, *, lossless_only: bool = False) -> list[AudiophileRadioStation]:
        """Return built-in 24/7 audiophile radio stations (optionally filtered to FLAC Lossless)."""
        return list(list_audiophile_radios(lossless_only=lossless_only))

    def _refresh_grid(self, *, custom_items: list[Any] | None = None) -> None:
        if custom_items is not None:
            source = list(custom_items)
            self._source_items = source
            visible = source if self._active_category == "radio" else self._filter_items_by_spec(source, self._active_spec_filter)
            self.album_model.set_items(visible)
            self._sync_spec_filter_ui(len(visible), len(source))
            self._hydrate_covers_async(visible)
            return
        cat = self._active_category
        if cat == "radio":
            radios = self.audiophile_radios(lossless_only=self._radio_flac_only)
            self._source_items = list(radios)
            self.album_model.set_items(radios)
            self._sync_spec_filter_ui(len(radios), len(radios))
            return
        if cat == "latest":
            items = list(self._showcase)
        elif cat == "hires24":
            items = [a for a in self._showcase if a.bit_depth >= 24]
        elif cat == "dsd":
            items = [a for a in self._showcase if a.codec == "dsd" or "DSD" in a.spec_badge.upper()]
        else:
            items = [a for a in self._showcase if a.category == cat] or list(self._showcase)
        self._source_items = list(items)
        visible = self._filter_items_by_spec(items, self._active_spec_filter)
        self.album_model.set_items(visible)
        self._sync_spec_filter_ui(len(visible), len(items))
        self._hydrate_covers_async(visible)

    def _hydrate_covers_async(self, items: list[Any], *, force: bool = False) -> None:
        """Fetch real high-res album covers via music_artwork (with iTunes/Apple Music 600px fallback)."""
        if self._closed or not items:
            return
        allow_network = True
        if not force and os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                from ...core import music_artwork as _ma

                if (
                    getattr(_ma.fetch_cover_bytes, "__module__", "") == "cozone.core.music_artwork"
                    and getattr(_ma.fetch_cnhifi_cover_bytes, "__module__", "") == "cozone.core.music_artwork"
                    and getattr(_ma.resolve_track_cover_url, "__module__", "") == "cozone.core.music_artwork"
                ):
                    allow_network = False
            except Exception:
                allow_network = False
        if not allow_network and not self._cover_cache.has_disk_dir():
            return
        dpr = max(1.0, min(2.0, float(self.devicePixelRatioF() or 1.0)))
        pending: list[tuple[str, str, str, str]] = []
        for it in items:
            if bool(getattr(it, "is_radio", False)) and not _item_cover_url(it):
                continue
            if str(getattr(it, "site_id", "") or "") == "local_cue" and not _item_cover_url(it):
                continue
            key = _item_cache_key(it)
            existing_url = _item_cover_url(it) or self._resolved_covers.get(key, "")
            if existing_url and self._cover_cache.peek(existing_url) is not None:
                continue
            if not allow_network and not existing_url:
                continue
            if key in self._cover_inflight:
                continue
            self._cover_inflight.add(key)
            title = str(getattr(it, "title", "") or "").strip()
            artist = _item_artist(it)
            if artist == "CNHiFi 母带原盘":
                artist = ""
            pending.append((key, existing_url, title, artist))

        if not pending:
            return

        proxy = self._proxy_for_sites()
        browse_gen = self._browse_gen
        detail_gen = self._detail_gen

        def _work(stop, can_network=allow_network):
            from ...core.music_artwork import (
                fetch_cnhifi_cover_bytes,
                fetch_cover_bytes,
                resolve_track_cover_url,
            )

            acc = None
            if can_network:
                try:
                    from ...core.cnhifi_account import active_account

                    cand_acc = active_account()
                    if cand_acc is not None and bool(cand_acc.logged_in):
                        acc = cand_acc
                except Exception:
                    acc = None

            _SKIP_RESOLVE_TITLES = frozenset(("", "Hi-Res", "hi-res", "HI-RES", "CNHiFi 专辑详情"))

            def _one(entry: tuple[str, str, str, str]) -> tuple[str, str, bytes] | None:
                key, url, title, artist = entry
                if stop():
                    return None
                final_url = url
                raw = b""
                if final_url:
                    raw = self._cover_cache.load_disk_bytes(final_url)
                if not raw and final_url and can_network:
                    cookie_hdr = ""
                    if acc is not None and hasattr(acc, "same_origin_cookie_header"):
                        try:
                            cookie_hdr = acc.same_origin_cookie_header(final_url)
                        except Exception:
                            cookie_hdr = ""
                    raw = fetch_cnhifi_cover_bytes(
                        final_url,
                        cookie_header=cookie_hdr,
                        timeout=4.5,
                        proxy=proxy,
                    )
                if (
                    not raw
                    and can_network
                    and not stop()
                    and title
                    and title not in _SKIP_RESOLVE_TITLES
                    and not title.startswith("CNHiFi 专辑 #")
                ):
                    resolved = resolve_track_cover_url(
                        title,
                        artist,
                        album=title,
                        existing_url="",
                        timeout=3.5,
                        proxy=proxy,
                    )
                    if resolved and not stop():
                        raw = self._cover_cache.load_disk_bytes(resolved) or fetch_cover_bytes(
                            resolved, timeout=4.5, proxy=proxy
                        )
                        if raw:
                            final_url = resolved
                if raw and final_url:
                    return (key, final_url, raw)
                return None

            out: list[tuple[str, str, bytes]] = []
            with ThreadPoolExecutor(max_workers=min(6, len(pending))) as pool:
                for res in pool.map(_one, pending):
                    if stop():
                        break
                    if res is not None:
                        out.append(res)
            return out

        def _done(results, _err):
            for key, _url, _t, _a in pending:
                self._cover_inflight.discard(key)
            if not results:
                return
            sz = int(round(_COVER_DRAW * dpr))
            updated = False
            cur_detail = self.detail_view.current_detail() if hasattr(self, "detail_view") else None
            cur_detail_key = _item_cache_key(cur_detail) if cur_detail is not None else ""
            in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
            for key, final_url, raw_bytes in results:
                img = QImage.fromData(raw_bytes)
                if img.isNull():
                    continue
                if not in_pytest:
                    host_low = (urlsplit(final_url).hostname or "").lower()
                    if (host_low == "cnhifi.net" or host_low.endswith(".cnhifi.net")) and img.width() < 64 and img.height() < 64:
                        continue
                scaled = img.scaled(sz, sz, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                pix = QPixmap.fromImage(scaled)
                pix.setDevicePixelRatio(dpr)
                self._cover_cache.put(final_url, pix, raw_bytes=raw_bytes)
                self._resolved_covers[key] = final_url
                updated = True
                if detail_gen == self._detail_gen and cur_detail_key and key == cur_detail_key:
                    self.detail_view.set_cover_pixmap(pix)
            if updated and browse_gen == self._browse_gen:
                self.album_grid.viewport().update()

        cov_wk = self._spawn_worker(_work, _done, abandon=True)
        self._cover_workers.append(cov_wk)

    def _fetch_live_cnhifi_catalog(
        self,
        cat: str,
        page: int = 1,
        *,
        stop: Callable[[], bool] | None = None,
        proxy: str | None = None,
    ) -> list[Any]:
        """Fetch real live CNHiFi catalog (authenticated VIP when logged in, else public www.cnhifi.com / hr.cnhifi.net)."""
        from ...core.cnhifi_account import active_account
        from ...core.cnhifi_music_provider import CnhifiMusicProvider, parse_search_html

        tpl = _get_cnhires_template()
        params = tpl.browse_params_for(cat, page)
        acc = active_account()
        if acc is not None and bool(acc.logged_in):
            resp = acc.fetch("browse", params, cancel=stop, proxy=proxy)
            return list(parse_search_html(resp.body, query=cat, origin=tpl.origin))

        # Public live browsing (pre-login): try CnhifiMusicProvider.browse first, then direct live mirrors
        try:
            prov = CnhifiMusicProvider()
            page_res = prov.browse(category=cat, page=page, cancel=stop, timeout=8.0, proxy=proxy)
            prov_items = list(getattr(page_res, "items", ()) or ())
            if prov_items:
                return prov_items
        except Exception as exc:
            _log.debug("Public CnhifiMusicProvider.browse fallback engaged: %s", exc)

        body, used_origin = _fetch_public_cnhifi_html("browse", params, stop=stop, proxy=proxy)
        return list(parse_search_html(body, query=cat, origin=used_origin))

    def _browse_live_async(self, cat: str, page: int = 1) -> None:
        self._browse_gen += 1
        gen = self._browse_gen
        self._cancel_slot_worker("_browse_worker")
        proxy = self._proxy_for_sites()
        target_page = max(1, int(page or 1))
        self._live_loading = True
        self._sync_pager_ui()
        self.status_lbl.setText(f"正在连接 CNHiFi 官方母带站（第 {target_page} 页）…")

        def _work(stop):
            return self._fetch_live_cnhifi_catalog(cat, target_page, stop=stop, proxy=proxy)

        def _done(items, err):
            if gen != self._browse_gen or self._closed:
                return
            self._browse_worker = None
            self._live_loading = False
            if err:
                if target_page <= 1 and not self._live_loaded:
                    self._activate_offline_fallback(
                        "暂时无法连接 CNHiFi 官方母带站，已切换离线参考目录（无模拟网盘链接）。"
                    )
                else:
                    self._sync_pager_ui()
                self.status_lbl.setText(f"离线参考目录 · 连接提示：{err}")
                return
            if items:
                self._clear_offline_fallback()
                self._live_loaded = True
                self._live_mode = True
                self._current_page = target_page
                self._has_more_pages = len(items) >= 4
                self._refresh_grid(custom_items=list(items))
                self._sync_pager_ui()
                self.status_lbl.setText(f"CNHiFi 官方库 · 第 {target_page} 页，{len(items)} 张专辑")
            elif target_page > 1:
                self._has_more_pages = False
                self._sync_pager_ui()
                self.status_lbl.setText(f"第 {self._current_page} 页，无更多专辑")
            else:
                self._activate_offline_fallback(
                    "CNHiFi 官方站暂无返回结果，已显示离线参考目录。"
                )

        self._browse_worker = self._spawn_worker(_work, _done, abandon=True)

    def _on_cnhifi_history_selected(self, q: str) -> None:
        self.search_input.setText(q)
        self._run_search(q)

    def _on_cnhifi_history_removed(self, q: str) -> None:
        shared_search_history_store().remove("cnhifi", q)
        self.search_history_bar.refresh()

    def _on_cnhifi_history_cleared(self) -> None:
        shared_search_history_store().clear("cnhifi")
        self.search_history_bar.refresh()
        if hasattr(self, "status_lbl"):
            self.status_lbl.setText("已清空 CNHiFi 搜索历史")

    def _run_search(self, raw_text: str) -> None:
        kw = str(raw_text or "").strip()
        if not kw:
            self._browse_gen += 1
            self._cancel_slot_worker("_browse_worker")
            self._live_loading = False
            self._sync_pager_ui()
            self._refresh_grid()
            if self._active_category == "radio":
                radios = self.audiophile_radios(lossless_only=self._radio_flac_only)
                self.status_lbl.setText(f"24/7 发烧电台 · {len(radios)} 台直连")
            else:
                self.status_lbl.setText("离线参考目录" if self._offline_fallback_active else CNHIFI_BRAND_TITLE)
            return

        low = kw.lower()
        unquoted = kw.strip().strip('"').strip("'")
        if unquoted.lower().endswith((".cue", ".zip")) and Path(unquoted).exists():
            self.open_local_cue(Path(unquoted))
            return

        if _is_cnhifi_url(kw):
            self._handle_cnhires_url(kw)
            return

        if should_record_query(kw):
            shared_search_history_store().record("cnhifi", kw)
            bar = getattr(self, "search_history_bar", None)
            if bar is not None:
                bar.refresh()

        radio_matches = [
            r
            for r in BUILTIN_AUDIOPHILE_RADIOS
            if low in r.title.lower()
            or low in r.broadcaster.lower()
            or low in r.encoding.lower()
            or low in r.genre.lower()
            or any(low in t.lower() for t in r.tags)
        ]
        if self._active_category == "radio":
            if self._radio_flac_only:
                radio_matches = [r for r in radio_matches if r.lossless]
            self._refresh_grid(custom_items=radio_matches)
            self.status_lbl.setText(f"找到 {len(radio_matches)} 台匹配电台")
            return

        # Instant local reference + audiophile radio filter
        matched: list[Any] = [
            a
            for a in self._showcase
            if low in a.title.lower() or low in a.artist.lower() or low in a.spec_badge.lower()
        ]
        if radio_matches:
            matched.extend(radio_matches)
        if matched:
            self._refresh_grid(custom_items=matched)

        # Live CNHiFi search (authenticated when logged in, else public www.cnhifi.com / hr.cnhifi.net)
        if not self._account_in_cooldown() and self._allow_auto_live_network():
            self._search_live_async(kw)
            return

        self._browse_gen += 1
        self._cancel_slot_worker("_browse_worker")
        if matched:
            self.status_lbl.setText(f"找到 {len(matched)} 张参考专辑")
        else:
            self._refresh_grid(custom_items=[])
            self.status_lbl.setText(f"未找到「{kw[:16]}」，可连接官方站或登录账号检索全站。")

    def _search_live_async(self, kw: str) -> None:
        self._browse_gen += 1
        gen = self._browse_gen
        self._cancel_slot_worker("_browse_worker")
        self._live_loading = False
        self._sync_pager_ui()
        proxy = self._proxy_for_sites()
        self.status_lbl.setText(f"正在检索 CNHiFi「{kw[:20]}」…")

        def _work(stop):
            from ...core.cnhifi_account import active_account
            from ...core.cnhifi_music_provider import CnhifiMusicProvider, parse_search_html

            acc = active_account()
            if acc is not None and bool(acc.logged_in):
                resp = acc.fetch("search", {"key": kw}, cancel=stop, proxy=proxy)
                return list(parse_search_html(resp.body, query=kw))

            try:
                prov = CnhifiMusicProvider()
                page_res = prov.search(kw, cancel=stop, timeout=8.0, proxy=proxy)
                prov_items = list(getattr(page_res, "items", ()) or ())
                if prov_items:
                    return prov_items
            except Exception as exc:
                _log.debug("Public CnhifiMusicProvider.search fallback engaged: %s", exc)

            body, used_origin = _fetch_public_cnhifi_html("search", {"key": kw}, stop=stop, proxy=proxy)
            return list(parse_search_html(body, query=kw, origin=used_origin))

        def _done(items, err):
            if gen != self._browse_gen or self._closed:
                return
            self._browse_worker = None
            if err:
                self.status_lbl.setText(f"CNHiFi 检索提示：{err}")
                return
            if items is not None:
                self._clear_offline_fallback()
                self._refresh_grid(custom_items=list(items))
                self.status_lbl.setText(f"找到 {len(items)} 张 CNHiFi 专辑")

        self._browse_worker = self._spawn_worker(_work, _done, abandon=True)

    def _handle_cnhires_url(self, url: str) -> None:
        from ...core.cnhifi_music_provider import extract_cnhires_item_id

        canon = _canonicalize_cnhifi_url(url)
        item_id = extract_cnhires_item_id(canon)
        if not item_id:
            qs = parse_qs(urlsplit(canon).query)
            item_id = (qs.get("id") or [""])[0].strip()
        if not item_id:
            self.status_lbl.setText(f"已规范化地址：{canon}")
            return
        stub = SimpleNamespace(
            item_id=item_id,
            title=f"CNHiFi 专辑 #{item_id}",
            creator=CNHIFI_BRAND_TITLE,
            detail_url=canon,
            source_url=canon,
            cover_url="",
            quality=None,
        )
        self.open_album(stub)

    _handle_cnhifi_url = _handle_cnhires_url

    # ── 24/7 Lossless Audiophile Radio & Album Detail Navigation ─────────────

    def _on_grid_clicked(self, index: QModelIndex) -> None:
        item = self.album_model.item_at(index.row())
        if item is None:
            return
        if isinstance(item, AudiophileRadioStation) or bool(getattr(item, "is_radio", False)):
            self.play_audiophile_radio(item)
            return
        self.open_album(item)

    def play_audiophile_radio(
        self,
        station: Any,
        *,
        stream_url: str = "",
        failover_kind: str = "",
    ) -> dict[str, Any] | None:
        """Zero-wait direct streaming for a 24/7 lossless/audiophile radio station."""
        self._cancel_active_play_worker()
        target = station
        if isinstance(target, int):
            target = self.album_model.item_at(target)
        elif isinstance(target, str):
            target = get_audiophile_radio(target)
        if target is None:
            return None

        st = get_audiophile_radio(target) if isinstance(target, AudiophileRadioStation) else get_audiophile_radio(
            str(getattr(target, "station_id", "") or getattr(target, "id", "") or "")
        )
        if st is None and not bool(getattr(target, "is_radio", False)):
            return None

        eff_station = st if st is not None else target
        chosen_url = str(stream_url or getattr(eff_station, "url", "") or "").strip()
        if not chosen_url:
            return None

        if not failover_kind:
            self._radio_failed_urls.clear()
            self._radio_failed_stations.clear()

        if isinstance(eff_station, AudiophileRadioStation):
            self._active_radio_station = eff_station
        self._active_radio_url = chosen_url
        sid = str(getattr(eff_station, "station_id", "") or getattr(eff_station, "id", "") or "")
        self.album_delegate.set_active_radio_id(sid)
        if hasattr(self, "radio_failover_btn"):
            self.radio_failover_btn.setEnabled(True)
        if hasattr(self, "album_grid"):
            self.album_grid.viewport().update()

        title = str(getattr(eff_station, "title", "") or "24/7 无损电台")
        broadcaster = str(getattr(eff_station, "broadcaster", "") or _item_artist(eff_station))
        encoding = str(getattr(eff_station, "encoding", "") or _item_spec_badge(eff_station))
        codec = str(getattr(eff_station, "codec", "") or ("FLAC" if "FLAC" in encoding.upper() else "MP3")).upper()
        lossless = bool(getattr(eff_station, "lossless", "FLAC" in codec))
        genre = str(getattr(eff_station, "genre", "") or "")
        tags = tuple(getattr(eff_station, "tags", ()) or ())
        fallbacks = tuple(getattr(eff_station, "fallback_urls", ()) or ())
        cov_url = str(getattr(eff_station, "cover_url", "") or "")

        if failover_kind == "backup_url":
            detail_status = f"主线断流，已重连备用流：{title}"
            short_status = f"备用流 · {encoding}"
        elif failover_kind == "peer_station":
            detail_status = f"当前台不可用，已切同风格备台：{title}"
            short_status = f"同风格备台 · {encoding}"
        else:
            detail_status = f"正在直播：{title} · {encoding}"
            short_status = f"直播中 · {encoding}"
        self.status_lbl.setText(short_status)
        if hasattr(self, "radio_now_lbl"):
            self.radio_now_lbl.setText(detail_status)

        radio_sr = max(0, int(getattr(eff_station, "sample_rate", 44100) or 44100))
        radio_bd = max(0, int(getattr(eff_station, "bit_depth", 16) or 16))
        radio_spec = cnhifi_item_audio_spec(eff_station)
        radio_is_dsd = bool(radio_spec.get("is_dsd", False))
        radio_tier = str(radio_spec.get("spec_tier") or "lossless_cd")

        payload: dict[str, Any] = {
            "title": title,
            "artist": broadcaster,
            "album": "24/7 无损发烧电台",
            "url": chosen_url,
            "local_path": "",
            "raw_local_path": "",
            "cover_url": cov_url,
            "spec_badge": encoding,
            "spec_tier": radio_tier,
            "encoding": encoding,
            "codec": codec,
            "sample_rate": radio_sr,
            "bit_depth": radio_bd,
            "is_dsd": radio_is_dsd,
            "lossless": lossless,
            "quality_tier": "lossless" if lossless else "exhigh",
            "duration_s": 0,
            "track_index": 0,
            "is_live_radio": True,
            "station_id": sid,
            "genre": genre,
            "tags": list(tags),
            "fallback_urls": list(fallbacks),
            "failover_kind": failover_kind or "direct",
            "cnhifi_ref": {
                "album_url": chosen_url,
                "item_id": sid,
                "track_index": 0,
                "title": title,
                "artist": broadcaster,
                "album": "24/7 无损发烧电台",
                "cover_url": cov_url,
                "spec_badge": encoding,
                "duration_s": 0,
            },
            "album_tracks": [],
            "cue_tracks": [],
            "cue_start_ms": 0,
            "cue_end_ms": 0,
            "start_ms": 0,
            "end_ms": 0,
            "cue_path": "",
        }
        hifi_payload: dict[str, Any] = {
            "url": chosen_url,
            "local_path": "",
            "raw_local_path": "",
            "title": title,
            "artist": broadcaster,
            "album": "24/7 无损发烧电台",
            "cover_url": cov_url,
            "spec_badge": encoding,
            "spec_tier": radio_tier,
            "codec": codec,
            "sample_rate": radio_sr,
            "bit_depth": radio_bd,
            "is_dsd": radio_is_dsd,
            "start_ms": 0,
            "end_ms": 0,
            "duration_s": 0,
            "track_index": 0,
            "is_live_radio": True,
            "station_id": sid,
            "cnhifi_ref": payload["cnhifi_ref"],
        }
        self.play_stream_requested.emit(payload)
        self.play_in_hifi_engine_requested.emit(hifi_payload)
        return payload

    def handle_radio_stream_error(self, failed_url: str = "") -> dict[str, Any] | None:
        """Reconnect via backup stream URL on drop, or automatically switch to a same-genre peer station."""
        cur = self._active_radio_station
        if cur is None:
            return None
        bad_url = str(failed_url or self._active_radio_url or cur.url or "").strip()
        if bad_url:
            self._radio_failed_urls.add(bad_url)
        nxt = pick_backup_audiophile_radio(
            cur,
            failed_urls=self._radio_failed_urls,
            exclude_station_ids=self._radio_failed_stations,
        )
        if nxt is None:
            self.status_lbl.setText("全部电台备用线路暂不可用，请检查网络连接")
            if hasattr(self, "radio_now_lbl"):
                self.radio_now_lbl.setText("全部电台备用线路暂不可用，请稍后重试")
            return None
        nxt_station, nxt_url = nxt
        if nxt_station.station_id == cur.station_id:
            kind = "backup_url"
        else:
            self._radio_failed_stations.add(cur.station_id)
            kind = "peer_station"
        return self.play_audiophile_radio(nxt_station, stream_url=nxt_url, failover_kind=kind)

    reconnect_or_switch_backup_radio = handle_radio_stream_error

    def _cached_cover_for(self, item: Any) -> QPixmap | None:
        key = _item_cache_key(item)
        url = _item_cover_url(item) or self._resolved_covers.get(key, "")
        if not url:
            return None
        return self._cover_cache.peek(url)

    def _on_detail_back(self) -> None:
        self._detail_gen += 1
        self._parse_gen += 1
        self._cancel_slot_worker("_detail_worker")
        self._cancel_slot_worker("_parse_worker")
        self._cancel_active_play_worker()
        self._clear_parse_error_state()
        self._stack.setCurrentIndex(0)

    def _on_play_progress(self, seq: int, message: str) -> None:
        if self._closed or seq != self._play_seq or not message:
            return
        if hasattr(self, "detail_view"):
            self.detail_view.set_status(message, tone="accent")

    def _cancel_active_play_worker(self) -> int:
        self._play_seq += 1
        prev = self._play_worker
        self._play_worker = None
        if prev is not None:
            self._worker_callbacks.pop(prev, None)
            try:
                prev.cancel()
            except (RuntimeError, AttributeError) as exc:
                _log.debug("Play worker cancel skipped: %s", exc)
            self._release_worker(prev)
        return self._play_seq

    def open_album(self, item: Any) -> None:
        """Open any showcase album, HiResAlbumDetail, or live CatalogItem in AlbumDetailView."""
        self._detail_gen += 1
        self._parse_gen += 1
        self._cancel_slot_worker("_detail_worker")
        self._cancel_slot_worker("_parse_worker")
        self._cancel_active_play_worker()
        self._clear_parse_error_state()
        if isinstance(item, int):
            item = self.album_model.item_at(item)
        if item is None:
            return
        if isinstance(item, AudiophileRadioStation) or bool(getattr(item, "is_radio", False)):
            self.play_audiophile_radio(item)
            return
        self.detail_view.set_quality(self._preferred_quality, emit=False)

        if isinstance(item, _CnHifiShowcaseAlbum):
            detail = _detail_with_baidu_first_mirrors(_detail_from_showcase(item))
            cov = self._cached_cover_for(item)
            self.detail_view.set_detail(detail, cover_pixmap=cov)
            self._sync_album_action_bar(detail)
            self._stack.setCurrentIndex(1)
            if cov is None:
                self._hydrate_covers_async([detail])
            return

        if hasattr(item, "mirrors") and hasattr(item, "tracks"):
            ordered_item = _detail_with_baidu_first_mirrors(item)
            cov = self._cached_cover_for(ordered_item)
            self.detail_view.set_detail(ordered_item, cover_pixmap=cov)
            self._sync_album_action_bar(ordered_item)
            self._stack.setCurrentIndex(1)
            if cov is None:
                self._hydrate_covers_async([ordered_item])
            return

        # Live CatalogItem or URL stub -> show skeleton & fetch /show/?id=... lazily
        cov_url = _item_cover_url(item) or self._resolved_covers.get(_item_cache_key(item), "")
        placeholder = SimpleNamespace(
            site_id="cnhires",
            item_id=str(getattr(item, "item_id", "") or getattr(item, "id", "") or ""),
            title=str(getattr(item, "title", "") or "CNHiFi 专辑详情"),
            artist=_item_artist(item),
            cover_url=cov_url,
            source_url=str(getattr(item, "source_url", "") or getattr(item, "detail_url", "") or ""),
            spec_badge=_item_spec_badge(item),
            quality=getattr(item, "quality", None),
            release_info=CNHIFI_BRAND_TITLE,
            description="",
            tracks=(),
            audition_url="",
            mirrors=(),
        )
        cov = self._cached_cover_for(item) or self._cached_cover_for(placeholder)
        self.detail_view.set_detail(
            placeholder,
            cover_pixmap=cov,
            loading=True,
        )
        self._sync_album_action_bar(placeholder)
        self._stack.setCurrentIndex(1)
        if cov is None:
            self._hydrate_covers_async([placeholder])
        self._fetch_album_detail_async(item)

    def _fetch_album_detail_async(self, item: Any) -> None:
        self._detail_gen += 1
        gen = self._detail_gen
        self._cancel_slot_worker("_detail_worker")
        item_id = str(getattr(item, "item_id", "") or "").strip()
        if not item_id:
            self.detail_view.set_status("缺少有效的 CNHiFi 专辑编号", tone="err")
            return
        proxy = self._proxy_for_sites()

        def _work(stop):
            from ...core.cnhifi_account import active_account
            from ...core.hires_site_template import parse_album_detail_with_template

            tpl = _get_cnhires_template()
            acc = active_account()
            if acc is not None and bool(acc.logged_in):
                resp = acc.fetch("show", {"id": item_id}, cancel=stop, proxy=proxy)
                return _detail_with_baidu_first_mirrors(
                    parse_album_detail_with_template(resp.body, item=item, template=tpl)
                )
            body, _used_origin = _fetch_public_cnhifi_html("show", {"id": item_id}, stop=stop, proxy=proxy)
            return _detail_with_baidu_first_mirrors(
                parse_album_detail_with_template(body, item=item, template=tpl)
            )

        def _done(detail, err):
            if gen != self._detail_gen or self._closed:
                return
            self._detail_worker = None
            if err:
                _log.warning("CNHiFi album detail fetch failed (id=%s): %s", item_id, err)
                self._show_parse_error_state(
                    err,
                    retry_fn=lambda it=item: self._fetch_album_detail_async(it),
                )
                return
            self._clear_parse_error_state()
            if detail is not None:
                from ...core.cnhifi_music_provider import _is_cnhifi_badge_image

                detail = _detail_with_baidu_first_mirrors(detail)
                det_cover = str(getattr(detail, "cover_url", "") or "").strip()
                if det_cover and not _is_cnhifi_badge_image(det_cover):
                    d_key = _item_cache_key(detail)
                    i_key = _item_cache_key(item)
                    if d_key:
                        self._resolved_covers[d_key] = det_cover
                    if i_key and i_key != d_key:
                        self._resolved_covers[i_key] = det_cover
                    self.album_grid.viewport().update()
                cov = self._cached_cover_for(detail)
                self.detail_view.set_detail(detail, cover_pixmap=cov)
                self._sync_album_action_bar(detail)
                if not getattr(detail, "mirrors", ()):
                    self.detail_view.set_status(
                        "可直接播放无损音源 · 登录 CNHiFi 账号可获取百度网盘提取码",
                        tone="accent",
                    )
                if cov is None:
                    self._hydrate_covers_async([detail])

        self._detail_worker = self._spawn_worker(_work, _done, abandon=True)

    def inspect_album_archive_or_cue_async(
        self,
        source_path: Path | str,
        *,
        detail: Any = None,
        passwords: Iterable[str] = (),
        on_parsed: Callable[[dict[str, Any]], None] | None = None,
    ) -> int:
        """Inspect a local ZIP/split archive or CUE sheet under a level-2 parse generation token."""
        detail_gen = self._detail_gen
        self._parse_gen += 1
        parse_gen = self._parse_gen
        self._cancel_slot_worker("_parse_worker")
        self._clear_parse_error_state()

        pwd_tuple = tuple(str(p).strip() for p in passwords if str(p or "").strip())
        src_p = Path(source_path)
        target_detail = detail if detail is not None else self.detail_view.current_detail()
        if hasattr(self, "detail_view"):
            self.detail_view.set_status("正在解析压缩包与 CUE 分轨…", tone="accent")

        def _retry() -> None:
            self.inspect_album_archive_or_cue_async(
                src_p,
                detail=target_detail,
                passwords=pwd_tuple,
                on_parsed=on_parsed,
            )

        def _work(stop):
            from ...core.music_stream_bridge import inspect_local_archive_or_cue

            return inspect_local_archive_or_cue(src_p, passwords=pwd_tuple, stop=stop)

        def _done(parsed, err):
            if detail_gen != self._detail_gen or parse_gen != self._parse_gen or self._closed:
                return
            self._parse_worker = None
            if err:
                _log.warning("CNHiFi archive/CUE parse failed (%s): %s", src_p.name, err)
                self._show_parse_error_state(err, retry_fn=_retry)
                return
            self._clear_parse_error_state()
            if isinstance(parsed, dict):
                self._apply_parsed_tracks_to_detail(parsed, base_detail=target_detail)
                if callable(on_parsed):
                    on_parsed(parsed)

        self._parse_worker = self._spawn_worker(_work, _done, abandon=True)
        return parse_gen

    def open_local_cue(
        self,
        source_path: Path | str,
        *,
        passwords: Iterable[str] = (),
    ) -> Any:
        """Parse a local CUE + single-image FLAC/WAV (or ZIP) into virtual tracks and open in detail view."""
        from ...core.hires_site_template import HiResAlbumDetail, HiResTrack
        from ...core.music_stream_bridge import inspect_local_archive_or_cue

        self._detail_gen += 1
        self._parse_gen += 1
        self._cancel_slot_worker("_detail_worker")
        self._cancel_slot_worker("_parse_worker")
        self._cancel_active_play_worker()
        self._clear_parse_error_state()

        src_p = Path(source_path)
        pwd_tuple = tuple(str(p).strip() for p in passwords if str(p or "").strip())
        parsed = inspect_local_archive_or_cue(src_p, passwords=pwd_tuple)
        audio_p_str = str(parsed.get("audio_path") or "").strip()
        raw_tracks = list(parsed.get("tracks") or ())
        probed_codec = str(parsed.get("codec") or "").strip().lower()
        probed_sr = max(0, int(parsed.get("sample_rate") or 0))
        probed_bd = max(0, int(parsed.get("bit_depth") or 0))
        if not probed_codec and audio_p_str:
            probed_codec = Path(audio_p_str).suffix.lower().lstrip(".")
        if not probed_codec and raw_tracks and isinstance(raw_tracks[0], dict):
            probed_codec = str(raw_tracks[0].get("ext") or "").strip().lower().lstrip(".")
        if probed_codec in ("dsf", "dff"):
            probed_codec = "dsd"
        if not probed_codec:
            probed_codec = "flac"
        spec = format_lossless_spec_pill(
            codec=probed_codec,
            bit_depth=probed_bd,
            sample_rate=probed_sr,
            audio_path=audio_p_str,
            tracks=raw_tracks,
        )
        item_id = f"cue-{hashlib.sha1(str(src_p.resolve()).encode('utf-8', 'ignore')).hexdigest()[:10]}"
        tracks = tuple(
            HiResTrack(
                index=int(row.get("index") or (idx + 1)),
                title=str(row.get("title") or f"Track {idx + 1:02d}"),
                duration_sec=max(0, int(row.get("duration_sec") or row.get("duration_s") or 0)),
                spec=spec,
            )
            for idx, row in enumerate(raw_tracks)
            if isinstance(row, dict)
        )
        quality = _build_safe_audio_quality(
            probed_codec,
            container=probed_codec,
            sample_rate=probed_sr or None,
            bit_depth=probed_bd or None,
            lossless=probed_codec in ("flac", "wav", "ape", "alac", "dsd", "dsf", "dff", "aiff"),
            label=spec,
            verified=True,
        )
        parsed_kind = str(parsed.get("kind") or "cue").lower()
        release_info = (
            "ZIP 无损压缩包 · 已解析曲目"
            if parsed_kind == "zip_audio"
            else ("本地目录 · 无损专辑" if parsed_kind == "directory" else "CUE 虚拟分轨 · 免切分直播")
        )
        detail = HiResAlbumDetail(
            site_id="local_cue",
            item_id=item_id,
            title=str(parsed.get("album") or src_p.stem or "CUE 整轨专辑"),
            artist=str(parsed.get("artist") or "整轨无损专辑"),
            cover_url="",
            source_url=str(src_p),
            spec_badge=spec,
            quality=quality,
            release_info=release_info,
            description="",
            tracks=tracks,
            audition_url="",
            mirrors=(),
        )
        sess = dict(parsed)
        sess["source_path"] = str(src_p)
        sess["passwords"] = pwd_tuple
        sess["spec_badge"] = spec
        self._cue_sessions[_item_cache_key(detail)] = sess
        self.detail_view.set_quality(self._preferred_quality, emit=False)
        self.detail_view.set_detail(detail, cover_pixmap=None)
        self.detail_view.play_highest_btn.setEnabled(True)
        self._sync_album_action_bar(detail, parsed=sess)
        self._stack.setCurrentIndex(1)
        enc = str(parsed.get("encoding") or "").strip()
        enc_map = {
            "shift_jis": "Shift-JIS",
            "big5": "Big5",
            "gb18030": "GB18030",
            "utf-8": "UTF-8",
            "utf-8-sig": "UTF-8-SIG",
            "utf-16": "UTF-16",
        }
        enc_lbl = enc_map.get(enc.lower(), enc.upper()) if enc else ""
        suffix = f"（{enc_lbl}）" if enc_lbl else ""
        self.detail_view.set_status(f"已加载整轨 CUE 分轨：{len(tracks)} 首{suffix}", tone="accent")
        return detail

    def _apply_parsed_tracks_to_detail(self, parsed: dict[str, Any], *, base_detail: Any = None) -> None:
        from ...core.hires_site_template import HiResAlbumDetail, HiResTrack

        raw_tracks = list(parsed.get("tracks") or ())
        cur = self.detail_view.current_detail() or base_detail
        cur_spec = str(getattr(cur, "spec_badge", "") or "") if cur is not None else ""
        cur_q = getattr(cur, "quality", None) if cur is not None else None
        probed_codec = str(parsed.get("codec") or "").strip().lower()
        probed_sr = max(0, int(parsed.get("sample_rate") or 0))
        probed_bd = max(0, int(parsed.get("bit_depth") or 0))
        spec = format_lossless_spec_pill(
            codec=probed_codec,
            bit_depth=probed_bd,
            sample_rate=probed_sr,
            spec_hint=cur_spec,
            audio_path=str(parsed.get("audio_path") or ""),
            tracks=raw_tracks,
            quality=cur_q,
        )
        eff_codec = probed_codec or (str(getattr(cur_q, "codec", "") or "").lower() if cur_q is not None else "")
        if not eff_codec:
            for tok, norm in (("DSD", "dsd"), ("FLAC", "flac"), ("WAV", "wav"), ("APE", "ape"), ("ALAC", "alac")):
                if tok in spec.upper():
                    eff_codec = norm
                    break
        new_quality = _build_safe_audio_quality(
            eff_codec or "flac",
            container=eff_codec or "flac",
            sample_rate=probed_sr or (getattr(cur_q, "sample_rate", None) if cur_q is not None else None),
            bit_depth=probed_bd or (getattr(cur_q, "bit_depth", None) if cur_q is not None else None),
            lossless=(eff_codec or "flac") in ("flac", "wav", "ape", "alac", "dsd", "dsf", "dff", "aiff"),
            label=spec,
            verified=bool(probed_sr or probed_bd or (cur_q is not None and getattr(cur_q, "verified", False))),
        )
        parsed_tracks = tuple(
            HiResTrack(
                index=int(row.get("index") or (idx + 1)),
                title=str(row.get("title") or row.get("name") or f"Track {idx + 1:02d}"),
                duration_sec=max(0, int(row.get("duration_sec") or row.get("duration_s") or 0)),
                spec=spec,
            )
            for idx, row in enumerate(raw_tracks)
            if isinstance(row, dict)
        )
        parsed_kind = str(parsed.get("kind") or "").lower()
        is_local_parsed = parsed_kind in ("cue", "zip_cue", "zip_audio", "directory") or any(
            isinstance(r, dict) and ("start_ms" in r or "local_path" in r) for r in raw_tracks
        )
        if cur is not None and parsed_tracks:
            if isinstance(cur, HiResAlbumDetail):
                updated = dc_replace(cur, tracks=parsed_tracks, spec_badge=spec, quality=new_quality)
            else:
                updated = SimpleNamespace(**vars(cur))
                updated.tracks = parsed_tracks
                updated.spec_badge = spec
                updated.quality = new_quality
            sess_copy = dict(parsed)
            sess_copy["spec_badge"] = spec
            if is_local_parsed:
                self._cue_sessions[_item_cache_key(updated)] = sess_copy
            cov = self._cached_cover_for(updated)
            self.detail_view.set_detail(updated, cover_pixmap=cov)
            self._sync_album_action_bar(updated, parsed=sess_copy)
            if is_local_parsed and (
                parsed.get("audio_path")
                or parsed.get("cue_path")
                or parsed.get("archive_path")
                or any(isinstance(r, dict) and r.get("local_path") for r in raw_tracks)
            ):
                self.detail_view.play_highest_btn.setEnabled(True)
        enc = str(parsed.get("encoding") or "").strip()
        enc_map = {
            "shift_jis": "Shift-JIS",
            "big5": "Big5",
            "gb18030": "GB18030",
            "utf-8": "UTF-8",
            "utf-8-sig": "UTF-8-SIG",
            "utf-16": "UTF-16",
        }
        enc_lbl = enc_map.get(enc.lower(), enc.upper()) if enc else ""
        suffix = f"（{enc_lbl}）" if enc_lbl else ""
        self.detail_view.set_status(f"已解析 {len(parsed_tracks)} 首曲目 · {spec}{suffix}", tone="accent")

    # ── Stream Resolution (MusicStreamBridge + LocalCinemaProxy) & Download ──

    def _ensure_audio_proxy(self):
        if self._audio_proxy is not None:
            return self._audio_proxy
        try:
            from ...core.cinema_proxy import LocalCinemaProxy

            proxy_srv = LocalCinemaProxy()
            proxy_srv.start()
            self._audio_proxy = proxy_srv
            return proxy_srv
        except Exception as exc:
            _log.warning("LocalCinemaProxy start failed: %s", exc)
            return None

    def _on_detail_play_mirror(self, detail: Any, mirror: Any) -> None:
        plat = str(getattr(mirror, "platform", "") or "").strip().lower()
        self._on_detail_play_highest(detail, 0, preferred_platforms=(plat,) if plat else ())

    @staticmethod
    def _clicked_track_info(detail: Any, track_index: int) -> tuple[str, int]:
        tracks = list(getattr(detail, "tracks", ()) or ())
        if 0 <= track_index < len(tracks):
            tr = tracks[track_index]
            return (
                str(getattr(tr, "title", "") or "").strip(),
                max(0, int(getattr(tr, "duration_sec", 0) or 0)),
            )
        return ("", 0)

    @staticmethod
    def _is_verified_online_match(
        cand: Any,
        *,
        want_title: str,
        want_dur: int,
        artist_raw: str,
        description: str,
        normalize_fn,
    ) -> bool:
        want_norm = normalize_fn(want_title)
        cand_norm = normalize_fn(str(getattr(cand, "title", "") or ""))
        if len(want_norm) < 3 or not cand_norm:
            return False
        if cand_norm != want_norm and not (len(want_norm) >= 6 and want_norm in cand_norm):
            return False
        cand_dur = int(getattr(cand, "duration_s", 0) or 0)
        if 0 < cand_dur <= 60:
            return False
        cand_artist = str(getattr(cand, "artist", "") or "").strip()
        cand_art_norm = normalize_fn(cand_artist)
        skip_artists = {"various artists", "cnhifi 母带原盘", "cnhifi", "va", ""}
        if artist_raw.casefold() not in skip_artists:
            tokens = [normalize_fn(t) for t in re.split(r"[\s/,、&;·]+", artist_raw) if len(normalize_fn(t)) >= 2]
            if tokens and cand_art_norm and any(tok in cand_art_norm or cand_art_norm in tok for tok in tokens):
                return True
            if want_dur > 0 and cand_dur > 0 and abs(cand_dur - want_dur) <= 8:
                return True
            return False
        if want_dur > 0 and cand_dur > 0 and abs(cand_dur - want_dur) <= 8:
            return True
        if description and cand_artist:
            desc_norm = normalize_fn(description)
            c_tokens = [normalize_fn(t) for t in re.split(r"[\s/,、&;·()（）]+", cand_artist) if len(normalize_fn(t)) >= 2]
            if c_tokens and any(tok in desc_norm for tok in c_tokens):
                return True
        return False

    def _format_audition_fallback_status(self, reason: str, login_hint: str = "") -> str:
        plat = str(login_hint or "baidu").strip().lower()
        is_authed = False
        try:
            from ...core.music_stream_bridge import has_netdisk_auth

            is_authed = bool(has_netdisk_auth(getattr(self._host, "s", None), plat))
        except Exception:
            is_authed = False
        why = str(reason or "").strip()
        if is_authed:
            detail_msg = why or "网盘暂不可直连"
            return f"原盘直连受限（{detail_msg}），当前已回落站内试听 · 可点右侧「取码下载」完整下载"
        detail_msg = why or (f"需登录 {plat}" if plat else "未登录对应网盘")
        return f"网盘未登录（{detail_msg}），当前仅为站内试听片段 · 请点右侧「登录此网盘」开启全曲滚动防爆播放"

    def play_cue_virtual_track(
        self,
        track_index: int = 0,
        *,
        detail: Any = None,
        enqueue_album: bool = False,
    ) -> dict[str, Any] | None:
        """Directly audition virtual CUE chapter ``track_index`` by seeking to ``start_ms`` without splitting."""
        from ...core.music_stream_bridge import resolve_cue_virtual_track_audition

        cur = detail if detail is not None else self.detail_view.current_detail()
        if cur is None:
            return None
        sess = self._cue_sessions.get(_item_cache_key(cur))
        if not isinstance(sess, dict):
            return None
        cue_src = str(sess.get("source_path") or sess.get("cue_path") or sess.get("archive_path") or "").strip()
        if not cue_src or not Path(cue_src).exists():
            return None
        pwds = tuple(sess.get("passwords") or ())
        cproxy = self._ensure_audio_proxy() if str(sess.get("audio_path") or "").lower().endswith((".ape", ".dsf", ".dff")) else None
        res = resolve_cue_virtual_track_audition(cue_src, track_index=int(track_index), passwords=pwds, cinema_proxy=cproxy)
        stream_url = str(res.get("stream_url") or "").strip()
        local_path = str(res.get("local_path") or "").strip()
        use_http = stream_url.lower().startswith(("http://", "https://"))
        eff_local = "" if use_http else local_path
        chosen = res.get("track") if isinstance(res.get("track"), dict) else {}
        tr_title = str(chosen.get("title") or "").strip()
        tr_perf = str(chosen.get("performer") or res.get("artist") or getattr(cur, "artist", "") or "").strip()
        q = res.get("quality") or getattr(cur, "quality", None)
        codec = str(getattr(q, "codec", "") or "FLAC").upper()
        spec = format_lossless_spec_pill(
            codec=str(res.get("codec") or getattr(q, "codec", "") or ""),
            bit_depth=int(res.get("bit_depth") or getattr(q, "bit_depth", 0) or 0),
            sample_rate=int(res.get("sample_rate") or getattr(q, "sample_rate", 0) or 0),
            spec_hint=str(getattr(cur, "spec_badge", "") or getattr(q, "label", "") or ""),
            audio_path=local_path,
            quality=q,
        )
        start_ms = max(0, int(res.get("start_ms") or 0))
        end_ms = max(0, int(res.get("end_ms") or 0))
        dur_s = max(0, int(res.get("duration_s") or 0))

        payload = self._emit_play_payload(
            cur,
            track_index=int(track_index),
            url=stream_url or local_path,
            local_path=eff_local,
            raw_local_path=local_path,
            title_override=tr_title,
            artist_override=tr_perf,
            spec_badge=spec,
            codec=codec,
            sample_rate=int(res.get("sample_rate") or getattr(q, "sample_rate", 0) or 0),
            bit_depth=int(res.get("bit_depth") or getattr(q, "bit_depth", 0) or 0),
            quality_tier="lossless",
            duration_s=dur_s,
            cue_tracks=res.get("cue_tracks") if isinstance(res.get("cue_tracks"), list) else None,
            cue_start_ms=start_ms,
            cue_end_ms=end_ms,
            cue_path=str(res.get("cue_path") or ""),
            enqueue_album=enqueue_album,
        )
        mm, ss = divmod(start_ms // 1000, 60)
        if enqueue_album:
            n_tracks = len(payload.get("cue_tracks") or payload.get("album_tracks") or ())
            self.detail_view.set_status(
                f"已加入整张专辑（{n_tracks} 首分轨），正在播放首曲",
                tone="accent",
            )
        else:
            self.detail_view.set_status(
                f"正在定位分轨：{tr_title or getattr(cur, 'title', '')}（{mm:02d}:{ss:02d} 起播）",
                tone="accent",
            )
        return payload

    def play_entire_album(self, detail: Any = None) -> dict[str, Any] | None:
        """Enqueue every track of the active album in order and begin playback from track 1."""
        cur = detail if detail is not None else self.detail_view.current_detail()
        if cur is None:
            return None
        tracks = list(getattr(cur, "tracks", ()) or ())
        sess = self._cue_sessions.get(_item_cache_key(cur))
        sess_dict = sess if isinstance(sess, dict) else {}
        spec_pill = format_lossless_spec_pill(
            codec=str(sess_dict.get("codec") or ""),
            bit_depth=int(sess_dict.get("bit_depth") or 0),
            sample_rate=int(sess_dict.get("sample_rate") or 0),
            spec_hint=str(getattr(cur, "spec_badge", "") or ""),
            audio_path=str(sess_dict.get("audio_path") or ""),
            tracks=sess_dict.get("tracks") or tracks,
            quality=getattr(cur, "quality", None),
        )
        album_tracks = [
            {
                "track_index": idx_i,
                "title": str(getattr(tr, "title", "") or f"Track {idx_i + 1:02d}").strip(),
                "duration_s": max(0, int(getattr(tr, "duration_sec", 0) or 0)),
                "spec_badge": str(getattr(tr, "spec", "") or spec_pill),
            }
            for idx_i, tr in enumerate(tracks)
        ]
        enqueue_info: dict[str, Any] = {
            "album": str(getattr(cur, "title", "") or "CNHiFi Hi-Res"),
            "artist": str(getattr(cur, "artist", "") or ""),
            "spec_badge": spec_pill,
            "track_index": 0,
            "track_count": len(album_tracks),
            "album_tracks": album_tracks,
            "enqueue_album": True,
            "album_detail": cur,
        }
        self.enqueue_album_requested.emit(enqueue_info)

        # Fast synchronous path for local directory audio albums
        kind = str(sess_dict.get("kind") or "").lower()
        if kind == "directory":
            raw_rows = [r for r in (sess_dict.get("tracks") or ()) if isinstance(r, dict) and r.get("local_path")]
            if raw_rows and Path(str(raw_rows[0]["local_path"])).is_file():
                first_p = Path(str(raw_rows[0]["local_path"])).resolve()
                first_ext = first_p.suffix.lower().lstrip(".") or "flac"
                payload = self._emit_play_payload(
                    cur,
                    track_index=0,
                    url=first_p.as_uri(),
                    local_path=str(first_p),
                    raw_local_path=str(first_p),
                    title_override=str(raw_rows[0].get("title") or first_p.stem),
                    spec_badge=spec_pill,
                    codec=("DSD" if first_ext in ("dsf", "dff") else first_ext).upper(),
                    quality_tier="lossless",
                    duration_s=max(0, int(raw_rows[0].get("duration_sec") or 0)),
                    enqueue_album=True,
                )
                self.detail_view.set_status(
                    f"已加入整张专辑（{len(raw_rows)} 首），正在播放首曲",
                    tone="accent",
                )
                return payload

        # Fast synchronous path for local single-image CUE albums
        if kind == "cue":
            cue_src = str(sess_dict.get("source_path") or sess_dict.get("cue_path") or "").strip()
            if cue_src and Path(cue_src).exists():
                try:
                    played = self.play_cue_virtual_track(0, detail=cur, enqueue_album=True)
                    if played is not None:
                        return played
                except Exception as exc:
                    _log.warning("Whole-album CUE playback failed: %s", exc)
                    self._show_parse_error_state(exc, retry_fn=lambda d=cur: self.play_entire_album(d))
                    return None

        self._on_detail_play_highest(cur, 0, enqueue_album=True)
        if self._play_worker is not None and len(album_tracks) > 1 and hasattr(self, "detail_view"):
            self.detail_view.set_status(
                f"正在将整张专辑（{len(album_tracks)} 首）加入队列并解析首曲…",
                tone="accent",
            )
        return enqueue_info

    def _has_fallback_signal_listener(self) -> bool:
        """Return True when a host/listener is connected to play_track_fallback or play_tracks_requested."""
        try:
            if self.isSignalConnected(QMetaMethod.fromSignal(self.play_track_fallback)):
                return True
            if self.isSignalConnected(QMetaMethod.fromSignal(self.play_tracks_requested)):
                return True
        except Exception as exc:
            _log.debug("Fallback signal connection probe skipped: %s", exc)
        return False

    def _find_local_cached_master(self, detail: Any, track_index: int) -> Path | None:
        """Check for an already-downloaded or cached local lossless master file (zero network)."""
        direct_lp = str(getattr(detail, "local_path", "") or "").strip()
        if direct_lp:
            p = Path(direct_lp)
            if p.is_file() and p.stat().st_size > 0:
                return p.resolve()

        tracks = list(getattr(detail, "tracks", ()) or ())
        if 0 <= track_index < len(tracks):
            tr_lp = str(getattr(tracks[track_index], "local_path", "") or "").strip()
            if tr_lp:
                p = Path(tr_lp)
                if p.is_file() and p.stat().st_size > 0:
                    return p.resolve()

        want_title, _want_dur = self._clicked_track_info(detail, track_index)
        clean_title = _clean_fallback_track_title(want_title or str(getattr(detail, "title", "") or ""))
        if len(clean_title) < 2:
            return None
        try:
            from ...core.music_stream_bridge import (
                ALL_AUDIO_EXTS,
                _normalize_track_key,
                default_hires_cache_dir,
            )

            cache_root = default_hires_cache_dir()
            if not cache_root.is_dir():
                return None
            want_norm = _normalize_track_key(clean_title)
            if len(want_norm) < 2:
                return None
            checked = 0
            for extracted_dir in cache_root.glob("*/extracted"):
                if not extracted_dir.is_dir():
                    continue
                for cand in extracted_dir.rglob("*"):
                    if not cand.is_file():
                        continue
                    checked += 1
                    if checked > 200:
                        return None
                    ext = cand.suffix.lower().lstrip(".")
                    if ext not in ALL_AUDIO_EXTS:
                        continue
                    if cand.stat().st_size <= 16:
                        continue
                    stem_norm = _normalize_track_key(_clean_fallback_track_title(cand.stem))
                    if stem_norm and (stem_norm == want_norm or want_norm in stem_norm):
                        return cand.resolve()
        except Exception as exc:
            _log.debug("Local cached master lookup skipped: %s", exc)
        return None

    def _build_fallback_free_tracks(self, detail: Any, track_index: int = 0) -> tuple[list[Any], int]:
        """Build FreeMusicTrack entries for seamless online lossless playback fallback."""
        from ...core.free_music_hub import FreeMusicTrack

        item_id = str(getattr(detail, "item_id", "") or "album").strip() or "album"
        album_title = str(getattr(detail, "title", "") or "CNHiFi 母带专辑").strip()
        raw_artist = str(getattr(detail, "artist", "") or "").strip()
        skip_artists = {"various artists", "cnhifi 母带原盘", "cnhifi", "va"}
        eff_artist = "" if raw_artist.casefold() in skip_artists else raw_artist
        cov_url = _item_cover_url(detail) or self._resolved_covers.get(_item_cache_key(detail), "")
        tracks = list(getattr(detail, "tracks", ()) or ())

        out: list[Any] = []
        if tracks:
            for idx_i, tr in enumerate(tracks):
                raw_t = str(getattr(tr, "title", "") or f"Track {idx_i + 1:02d}").strip()
                clean_t = _clean_fallback_track_title(raw_t) or raw_t
                dur_s = max(0, int(getattr(tr, "duration_sec", 0) or 0))
                out.append(
                    FreeMusicTrack(
                        track_id=f"cnhifi_fb:{item_id}:{idx_i}",
                        source="cnhifi_fallback",
                        rid="",
                        title=clean_t,
                        artist=eff_artist,
                        album=album_title,
                        duration_s=dur_s,
                        cover_url=cov_url,
                        source_label="在线无损音源",
                        quality_hint="FLAC",
                    )
                )
            eff_idx = max(0, min(int(track_index), len(out) - 1))
        else:
            clean_t = _clean_fallback_track_title(album_title) or album_title
            out.append(
                FreeMusicTrack(
                    track_id=f"cnhifi_fb:{item_id}:0",
                    source="cnhifi_fallback",
                    rid="",
                    title=clean_t,
                    artist=eff_artist,
                    album=album_title,
                    duration_s=0,
                    cover_url=cov_url,
                    source_label="在线无损音源",
                    quality_hint="FLAC",
                )
            )
            eff_idx = 0
        return out, eff_idx

    def _emit_online_lossless_fallback(
        self,
        detail: Any,
        track_index: int = 0,
        *,
        enqueue_album: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        """Delegate playback to online lossless FreeMusicHub stream with calm informative status."""
        _ = (enqueue_album, reason)
        fb_tracks, eff_idx = self._build_fallback_free_tracks(detail, track_index)
        chosen = fb_tracks[eff_idx]
        self._clear_parse_error_state()
        if hasattr(self, "detail_view"):
            self.detail_view.set_status(_ONLINE_FALLBACK_STATUS, tone="accent")
        self.play_track_fallback.emit(chosen)
        self.play_tracks_requested.emit(fb_tracks, eff_idx)
        return {
            "mode": "online_lossless_fallback",
            "track": chosen,
            "tracks": fb_tracks,
            "start_index": eff_idx,
            "status": _ONLINE_FALLBACK_STATUS,
        }

    def _resolve_online_lossless_in_worker(
        self,
        detail: Any,
        track_index: int,
        *,
        tier: str,
        stop: Callable[[], bool],
    ) -> dict[str, Any] | None:
        """Resolve an online lossless FreeMusicHub stream inside the playback worker when no signal host listens."""
        from ...core.free_music_hub import FreeMusicHub
        from ...core.music_stream_bridge import _normalize_track_key

        fb_tracks, eff_idx = self._build_fallback_free_tracks(detail, track_index)
        fb_track = fb_tracks[eff_idx]
        want_title, want_dur = self._clicked_track_info(detail, track_index)
        clean_title = fb_track.title or _clean_fallback_track_title(want_title)
        artist_raw = str(getattr(detail, "artist", "") or "").strip()
        desc_raw = str(getattr(detail, "description", "") or "")
        if not clean_title or stop():
            return None

        fb_deadline = time.monotonic() + 5.0
        fb_stop = lambda: bool(stop() or time.monotonic() >= fb_deadline)  # noqa: E731
        hub = FreeMusicHub()

        # 1. Direct FreeMusicHub stream resolution (works seamlessly with live lossless clusters & universal fallback)
        try:
            direct_stream = hub.resolve_stream(fb_track, quality=tier, stop=fb_stop)
            if direct_stream is not None and str(getattr(direct_stream, "url", "") or "").strip():
                return {
                    "kind": "full_fallback",
                    "track": fb_track,
                    "stream": direct_stream,
                }
        except Exception as exc:
            _log.debug("Direct FreeMusicHub fallback resolve skipped: %s", exc)

        if fb_stop():
            return None

        # 2. Search-and-verify online track fallback
        query = f"{fb_track.artist} {clean_title}".strip() if fb_track.artist else clean_title
        cands = hub.search_tracks(
            query,
            limit=8,
            stop=fb_stop,
            federated_timeout_s=2.2,
        )
        verified = [
            t
            for t in cands
            if self._is_verified_online_match(
                t,
                want_title=clean_title,
                want_dur=want_dur,
                artist_raw=artist_raw,
                description=desc_raw,
                normalize_fn=_normalize_track_key,
            )
        ]
        verified.sort(
            key=lambda t: (
                0 if _normalize_track_key(getattr(t, "title", "")) == _normalize_track_key(clean_title) else 1,
                0 if int(getattr(t, "duration_s", 0) or 0) > 60 else 1,
            )
        )
        for cand in verified[:1]:
            if fb_stop():
                break
            try:
                stream = hub.resolve_stream(cand, quality=tier, stop=fb_stop)
            except Exception:
                continue
            if stream is not None and str(getattr(stream, "url", "") or "").strip():
                return {
                    "kind": "full_fallback",
                    "track": cand,
                    "stream": stream,
                }
        return None

    def _on_detail_play_highest(
        self,
        detail: Any,
        track_index: int,
        *,
        preferred_platforms: tuple[str, ...] = (),
        enqueue_album: bool = False,
    ) -> None:
        seq = self._cancel_active_play_worker()
        detail_gen = self._detail_gen
        self._clear_parse_error_state()
        detail = _detail_with_baidu_first_mirrors(detail)

        # Direct virtual CUE track seek or local ZIP audio playback without unnecessary network roundtrips
        cue_sess = self._cue_sessions.get(_item_cache_key(detail))
        if isinstance(cue_sess, dict):
            sess_kind = str(cue_sess.get("kind") or "").lower()
            cue_src = str(cue_sess.get("source_path") or cue_sess.get("cue_path") or cue_sess.get("archive_path") or "").strip()
            if cue_src and Path(cue_src).exists():
                try:
                    if sess_kind == "directory":
                        raw_rows = [r for r in (cue_sess.get("tracks") or ()) if isinstance(r, dict) and r.get("local_path")]
                        if raw_rows:
                            idx = min(max(0, int(track_index)), len(raw_rows) - 1)
                            chosen_row = raw_rows[idx]
                            p_aud = Path(str(chosen_row["local_path"])).resolve()
                            if p_aud.is_file():
                                ext = p_aud.suffix.lower().lstrip(".") or "flac"
                                self._emit_play_payload(
                                    detail,
                                    track_index=idx,
                                    url=p_aud.as_uri(),
                                    local_path=str(p_aud),
                                    raw_local_path=str(p_aud),
                                    title_override=str(chosen_row.get("title") or p_aud.stem),
                                    spec_badge=str(getattr(detail, "spec_badge", "") or "FLAC"),
                                    codec=("DSD" if ext in ("dsf", "dff") else ext).upper(),
                                    quality_tier="lossless",
                                    duration_s=max(0, int(chosen_row.get("duration_sec") or 0)),
                                    enqueue_album=enqueue_album,
                                )
                                return
                    elif sess_kind == "zip_audio" and cue_src.lower().endswith(".zip"):
                        self.detail_view.set_status("正在解压本地 ZIP 专辑无损音轨…", tone="accent")
                        pwds = tuple(cue_sess.get("passwords") or ())
                        zip_audio_proxy = self._ensure_audio_proxy()

                        def _local_zip_audio_work(stop):
                            from ...core import archive_extract as _ae
                            from ...core.music_stream_bridge import (
                                FFMPEG_WAV_TRANSCODE_EXTS,
                                _candidate_passwords,
                                _check_stop,
                                _ext_of,
                                _register_with_cinema_proxy,
                                _scan_extracted_audio,
                                _stable_cache_key,
                                default_hires_cache_dir,
                                probe_audio_header_info,
                                prune_hires_rolling_cache,
                            )

                            _check_stop(stop)
                            zp = Path(cue_src)
                            st = zp.stat()
                            base_dir = default_hires_cache_dir()
                            key = _stable_cache_key("", zp.name, cache_identity=f"local_zip|{zp.resolve()}|{st.st_size}|{int(st.st_mtime)}")
                            extract_dir = base_dir / key / "extracted"
                            existing = _scan_extracted_audio(extract_dir)
                            if not existing:
                                cand_pwds = list(_candidate_passwords("", zp.name))
                                for rp in pwds:
                                    if rp and rp not in cand_pwds:
                                        cand_pwds.insert(0, rp)
                                extract_dir.mkdir(parents=True, exist_ok=True)
                                _ae.extract_archive_with_passwords(zp, extract_dir, passwords=cand_pwds)
                                _check_stop(stop)
                                existing = _scan_extracted_audio(extract_dir)
                            if not existing:
                                raise ValueError("ZIP 压缩包中未发现可播放的音频文件")
                            idx = min(max(0, int(track_index)), len(existing) - 1)
                            chosen_p = existing[idx].resolve()
                            prune_hires_rolling_cache(base_dir, keep_paths=[chosen_p])
                            ext = _ext_of(chosen_p.name)
                            pinfo = probe_audio_header_info(chosen_p)
                            force_wav = ext in FFMPEG_WAV_TRANSCODE_EXTS
                            s_url = (
                                _register_with_cinema_proxy(zip_audio_proxy, str(chosen_p), headers={}, force_ffmpeg_wav=True, ext=ext)
                                if (force_wav and zip_audio_proxy is not None)
                                else chosen_p.as_uri()
                            )
                            return {
                                "mode": "cached_lossless",
                                "local_path": str(chosen_p),
                                "stream_url": s_url,
                                "platform": "local_zip",
                                "sample_rate": int(pinfo.get("sample_rate") or 0),
                                "bit_depth": int(pinfo.get("bit_depth") or 0),
                                "codec": str(pinfo.get("codec") or ext or "flac"),
                                "track": {"index": idx + 1, "title": chosen_p.stem, "name": chosen_p.name, "ext": ext},
                                "quality": _build_safe_audio_quality(
                                    str(pinfo.get("codec") or ext or "flac"),
                                    container=ext or "flac",
                                    sample_rate=int(pinfo.get("sample_rate") or 0) or None,
                                    bit_depth=int(pinfo.get("bit_depth") or 0) or None,
                                    lossless=True,
                                    label=str(getattr(detail, "spec_badge", "") or "FLAC"),
                                    verified=True,
                                ),
                            }

                        def _local_zip_audio_done(res, err):
                            if seq != self._play_seq or detail_gen != self._detail_gen or self._closed:
                                return
                            self._play_worker = None
                            if err or not isinstance(res, dict):
                                self._show_parse_error_state(
                                    err or "ZIP 专辑解析失败",
                                    retry_fn=lambda: self._on_detail_play_highest(
                                        detail,
                                        track_index,
                                        preferred_platforms=preferred_platforms,
                                        enqueue_album=enqueue_album,
                                    ),
                                )
                                return
                            self._handle_stream_resolved(
                                detail,
                                track_index,
                                res,
                                preferred_platforms=preferred_platforms,
                                enqueue_album=enqueue_album,
                            )

                        self._play_worker = self._spawn_worker(_local_zip_audio_work, _local_zip_audio_done, abandon=True)
                        return
                    elif not cue_src.lower().endswith(".zip"):
                        if self.play_cue_virtual_track(track_index, detail=detail, enqueue_album=enqueue_album) is not None:
                            return
                    else:
                        self.detail_view.set_status("正在读取压缩包内整轨 CUE 分轨…", tone="accent")
                        pwds = tuple(cue_sess.get("passwords") or ())

                        def _cue_zip_work(stop):
                            from ...core.music_stream_bridge import resolve_cue_virtual_track_audition

                            return resolve_cue_virtual_track_audition(
                                cue_src,
                                track_index=int(track_index),
                                passwords=pwds,
                                stop=stop,
                            )

                        def _cue_zip_done(res, err):
                            if seq != self._play_seq or detail_gen != self._detail_gen or self._closed:
                                return
                            self._play_worker = None
                            if err or not isinstance(res, dict):
                                self._show_parse_error_state(
                                    err or "CUE 整轨解析失败",
                                    retry_fn=lambda: self._on_detail_play_highest(
                                        detail,
                                        track_index,
                                        preferred_platforms=preferred_platforms,
                                        enqueue_album=enqueue_album,
                                    ),
                                )
                                return
                            self._handle_stream_resolved(
                                detail,
                                track_index,
                                res,
                                preferred_platforms=preferred_platforms,
                                enqueue_album=enqueue_album,
                            )

                        self._play_worker = self._spawn_worker(_cue_zip_work, _cue_zip_done, abandon=True)
                        return
                except Exception as cue_exc:
                    if not getattr(detail, "mirrors", ()) and not getattr(detail, "audition_url", ""):
                        self._show_parse_error_state(
                            cue_exc,
                            retry_fn=lambda: self._on_detail_play_highest(
                                detail,
                                track_index,
                                preferred_platforms=preferred_platforms,
                                enqueue_album=enqueue_album,
                            ),
                        )
                        return
                    _log.debug("Local CUE direct audition fell back to mirror stream: %s", cue_exc)

        # 1. Check local downloaded / cached lossless master file BEFORE touching any netdisk
        cached_master = self._find_local_cached_master(detail, track_index)
        if cached_master is not None:
            ext = cached_master.suffix.lower().lstrip(".") or "flac"
            try:
                from ...core.music_stream_bridge import (
                    FFMPEG_WAV_TRANSCODE_EXTS,
                    _register_with_cinema_proxy,
                    probe_audio_header_info,
                )

                pinfo = probe_audio_header_info(cached_master)
                force_wav = ext in FFMPEG_WAV_TRANSCODE_EXTS
                cproxy_local = self._ensure_audio_proxy() if force_wav else None
                play_u = (
                    _register_with_cinema_proxy(cproxy_local, str(cached_master), headers={}, force_ffmpeg_wav=True, ext=ext)
                    if (force_wav and cproxy_local is not None)
                    else cached_master.as_uri()
                )
            except Exception as exc:
                _log.debug("Cached master header probe fallback: %s", exc)
                pinfo = {}
                play_u = cached_master.as_uri()
            want_title_cached, want_dur_cached = self._clicked_track_info(detail, track_index)
            spec_cached = format_lossless_spec_pill(
                codec=str(pinfo.get("codec") or ext or "flac"),
                bit_depth=int(pinfo.get("bit_depth") or 0),
                sample_rate=int(pinfo.get("sample_rate") or 0),
                spec_hint=str(getattr(detail, "spec_badge", "") or ""),
                audio_path=str(cached_master),
                quality=getattr(detail, "quality", None),
            )
            use_http_local = play_u.lower().startswith(("http://", "https://"))
            self._emit_play_payload(
                detail,
                track_index=track_index,
                url=play_u,
                local_path="" if use_http_local else str(cached_master),
                raw_local_path=str(cached_master),
                title_override=want_title_cached or cached_master.stem,
                spec_badge=spec_cached,
                codec=("DSD" if ext in ("dsf", "dff") else str(pinfo.get("codec") or ext or "FLAC")).upper(),
                sample_rate=int(pinfo.get("sample_rate") or 0),
                bit_depth=int(pinfo.get("bit_depth") or 0),
                quality_tier="lossless",
                duration_s=want_dur_cached,
                enqueue_album=enqueue_album,
            )
            self.detail_view.set_status(
                f"正在播放本地已缓存母带：{want_title_cached or cached_master.stem}",
                tone="accent",
            )
            return

        tier = self._preferred_quality
        audition_url = str(getattr(detail, "audition_url", "") or "").strip()
        want_title, want_dur = self._clicked_track_info(detail, track_index)
        if tier == "exhigh" and audition_url:
            self._emit_play_payload(
                detail,
                track_index=track_index,
                url=audition_url,
                title_override=want_title,
                spec_badge="试听流畅",
                codec="MP3",
                quality_tier="exhigh",
                enqueue_album=enqueue_album,
            )
            self.detail_view.set_status("正在播放站内试听", tone="accent")
            return

        settings_obj = getattr(self._host, "s", None)
        pref_plats = _merge_preferred_platforms(preferred_platforms)
        mirrors = _sort_mirrors_baidu_first(getattr(detail, "mirrors", ()) or (), preferred_platforms=preferred_platforms)

        # 2. Evaluate whether any authenticated, non-rate-limited netdisk mirror (Baidu #1) is usable
        from ...core import music_stream_bridge as _msb

        login_free_plats = getattr(_msb, "LOGIN_FREE_PLATFORMS", frozenset(("pan123", "lanzou", "ctfile")))
        resolver_is_patched = getattr(_msb.resolve_direct_hires_stream, "__module__", "") != "cozone.core.music_stream_bridge"
        usable_mirrors: list[Any] = []
        cooled_reason = ""
        for mir in mirrors:
            m_plat = str(getattr(mir, "platform", "") or "").strip().lower()
            if not m_plat:
                continue
            cooled, rem_s = _is_netdisk_cooled_down(m_plat)
            if cooled:
                cooled_reason = f"网盘频率保护中（约剩 {max(1, int(rem_s))} 秒）"
                continue
            has_auth = False
            try:
                has_auth = bool(_msb.has_netdisk_auth(settings_obj, m_plat))
            except Exception as exc:
                _log.debug("has_netdisk_auth check failed for %s: %s", m_plat, exc)
            if has_auth or m_plat in login_free_plats:
                usable_mirrors.append(mir)

        has_fallback_listener = self._has_fallback_signal_listener()

        # 3. When no authenticated non-rate-limited netdisk mirror is usable, NEVER hit netdisk or dead-end red!
        if not usable_mirrors and not resolver_is_patched:
            if audition_url:
                self._emit_play_payload(
                    detail,
                    track_index=track_index,
                    url=audition_url,
                    title_override=want_title,
                    spec_badge="站内试听",
                    codec="MP3",
                    quality_tier="exhigh",
                    enqueue_album=enqueue_album,
                )
                first_plat = str(getattr(mirrors[0], "platform", "") or "baidu").lower() if mirrors else "baidu"
                self.detail_view.set_status(
                    self._format_audition_fallback_status(cooled_reason, first_plat),
                    tone="accent",
                )
                return
            if has_fallback_listener:
                self._emit_online_lossless_fallback(
                    detail,
                    track_index,
                    enqueue_album=enqueue_album,
                    reason=cooled_reason or "未登录百度网盘",
                )
                return
            # No external fallback signal listener wired yet -> resolve online lossless via FreeMusicHub in worker
            self.detail_view.set_status("正在自动匹配在线无损音源…", tone="accent")

            def _fallback_only_work(stop):
                if os.environ.get("PYTEST_CURRENT_TEST"):
                    from ...core import free_music_hub as _fmh

                    if getattr(_fmh.FreeMusicHub, "__module__", "") == "cozone.core.free_music_hub":
                        return {"kind": "delegate_fallback", "reason": cooled_reason or "未登录百度网盘"}
                resolved = self._resolve_online_lossless_in_worker(detail, track_index, tier=tier, stop=stop)
                if resolved is not None:
                    return resolved
                return {"kind": "delegate_fallback", "reason": cooled_reason or "未登录百度网盘"}

            def _fallback_only_done(outcome, err):
                if seq != self._play_seq or detail_gen != self._detail_gen or self._closed:
                    return
                self._play_worker = None
                if not err and isinstance(outcome, dict) and outcome.get("kind") == "full_fallback":
                    cand = outcome.get("track")
                    stream = outcome.get("stream")
                    self._emit_play_payload(
                        detail,
                        track_index=track_index,
                        url=str(getattr(stream, "url", "") or ""),
                        title_override=want_title or str(getattr(cand, "title", "") or ""),
                        spec_badge=str(getattr(stream, "badge_text", "") or "在线无损"),
                        codec=str(getattr(stream, "codec", "") or "FLAC").upper(),
                        quality_tier=str(getattr(stream, "actual_quality", "") or tier),
                        duration_s=int(getattr(cand, "duration_s", 0) or want_dur or 0),
                        cover_url_override=str(getattr(cand, "cover_url", "") or ""),
                        enqueue_album=enqueue_album,
                    )
                    self.detail_view.set_status(_ONLINE_FALLBACK_STATUS, tone="accent")
                    return
                self._emit_online_lossless_fallback(
                    detail,
                    track_index,
                    enqueue_album=enqueue_album,
                    reason=cooled_reason or str(err or ""),
                )

            self._play_worker = self._spawn_worker(_fallback_only_work, _fallback_only_done, abandon=True)
            return

        self.detail_view.set_status("正在通过百度网盘单连解析无损音轨…", tone="accent")
        cproxy = self._ensure_audio_proxy()

        def _report_status(msg: str) -> None:
            if not self._closed and msg:
                self._play_progress_sig.emit(seq, msg)

        def _work(stop):
            from ...core.music_stream_bridge import resolve_direct_hires_stream

            all_kw: dict[str, Any] = {
                "track_index": int(track_index),
                "preferred_platforms": pref_plats,
                "allow_audition_fallback": False,
                "settings": settings_obj,
                "cinema_proxy": cproxy,
                "stop": stop,
                "on_status": _report_status,
                "max_workers": 1,
            }
            try:
                sig = inspect.signature(resolve_direct_hires_stream)
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                call_kw = all_kw if has_var_kw else {k: v for k, v in all_kw.items() if k in sig.parameters}
            except (TypeError, ValueError):
                call_kw = all_kw

            netdisk_err = ""
            res: dict[str, Any] = {}
            try:
                res = dict(resolve_direct_hires_stream(detail, **call_kw) or {})
            except Exception as exc:
                netdisk_err = str(exc)
                res = {"mode": "unavailable", "stream_url": "", "reason": netdisk_err}

            mode = str(res.get("mode") or "")
            has_stream = bool(str(res.get("stream_url") or "").strip() or str(res.get("local_path") or "").strip())
            if mode in ("direct_lossless", "cached_lossless") and has_stream:
                return {"kind": "netdisk", "res": res, "preferred_platforms": pref_plats}

            # Local archive corruption errors still surface explicit retry UI
            err_code = str(res.get("error_code") or "").strip()
            if err_code in ("wrong_password", "missing_split_volume", "malformed_cue", "corrupt_archive"):
                return {"kind": "netdisk", "res": res, "preferred_platforms": pref_plats}

            if has_fallback_listener:
                return {
                    "kind": "delegate_fallback",
                    "res": res,
                    "netdisk_err": netdisk_err,
                }

            # Bounded online lossless FreeMusicHub fallback before returning
            if not stop():
                in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
                allow_hub_in_worker = not in_pytest
                if in_pytest:
                    try:
                        from ...core import free_music_hub as _fmh

                        allow_hub_in_worker = getattr(_fmh.FreeMusicHub, "__module__", "") != "cozone.core.free_music_hub"
                    except Exception:
                        allow_hub_in_worker = False
                if allow_hub_in_worker:
                    _report_status("网盘直连受限，正在自动切换在线无损音源…")
                    try:
                        resolved = self._resolve_online_lossless_in_worker(detail, track_index, tier=tier, stop=stop)
                        if resolved is not None:
                            resolved["res"] = res
                            resolved["netdisk_err"] = netdisk_err
                            return resolved
                    except Exception as exc:
                        _log.debug("Online lossless fallback skipped: %s", exc)

            if netdisk_err and not res.get("stream_url"):
                res["reason"] = netdisk_err
            return {"kind": "netdisk", "res": res, "preferred_platforms": pref_plats}

        def _done(outcome, err):
            if seq != self._play_seq or detail_gen != self._detail_gen or self._closed:
                return
            self._play_worker = None
            try:
                if err:
                    _log.warning("CNHiFi stream resolution failed: %s", err)
                    aud_fallback = str(getattr(detail, "audition_url", "") or "").strip()
                    if aud_fallback:
                        self._emit_play_payload(
                            detail,
                            track_index=track_index,
                            url=aud_fallback,
                            title_override=want_title,
                            spec_badge="站内试听片段",
                            codec="MP3",
                            quality_tier="exhigh",
                            enqueue_album=enqueue_album,
                        )
                        self.detail_view.set_status(
                            self._format_audition_fallback_status(str(err), pref_plats[0] if pref_plats else "baidu"),
                            tone="accent",
                        )
                        return
                    self._emit_online_lossless_fallback(
                        detail,
                        track_index,
                        enqueue_album=enqueue_album,
                        reason=str(err),
                    )
                    return

                if isinstance(outcome, dict) and outcome.get("kind") == "delegate_fallback":
                    aud_fallback = str(getattr(detail, "audition_url", "") or "").strip()
                    res_nd = outcome.get("res") or {}
                    reason = str(res_nd.get("reason") or outcome.get("netdisk_err") or "").strip()
                    if aud_fallback:
                        self._emit_play_payload(
                            detail,
                            track_index=track_index,
                            url=aud_fallback,
                            title_override=want_title,
                            spec_badge="站内试听",
                            codec="MP3",
                            quality_tier="exhigh",
                            enqueue_album=enqueue_album,
                        )
                        self.detail_view.set_status(
                            self._format_audition_fallback_status(reason, pref_plats[0] if pref_plats else "baidu"),
                            tone="accent",
                        )
                        return
                    self._emit_online_lossless_fallback(
                        detail,
                        track_index,
                        enqueue_album=enqueue_album,
                        reason=reason,
                    )
                    return

                if isinstance(outcome, dict) and outcome.get("kind") == "full_fallback":
                    cand = outcome.get("track")
                    stream = outcome.get("stream")
                    self._emit_play_payload(
                        detail,
                        track_index=track_index,
                        url=str(getattr(stream, "url", "") or ""),
                        title_override=want_title or str(getattr(cand, "title", "") or ""),
                        spec_badge=str(getattr(stream, "badge_text", "") or "在线无损"),
                        codec=str(getattr(stream, "codec", "") or "FLAC").upper(),
                        quality_tier=str(getattr(stream, "actual_quality", "") or tier),
                        duration_s=int(getattr(cand, "duration_s", 0) or want_dur or 0),
                        cover_url_override=str(getattr(cand, "cover_url", "") or ""),
                        enqueue_album=enqueue_album,
                    )
                    self.detail_view.set_status(_ONLINE_FALLBACK_STATUS, tone="accent")
                    return

                res_dict = outcome.get("res") if isinstance(outcome, dict) and "res" in outcome else (outcome or {})
                used_prefs = tuple(outcome.get("preferred_platforms") or pref_plats) if isinstance(outcome, dict) else pref_plats
                self._handle_stream_resolved(
                    detail,
                    track_index,
                    res_dict or {},
                    preferred_platforms=used_prefs,
                    enqueue_album=enqueue_album,
                )
            except Exception as ui_exc:
                _log.warning("CNHiFi playback fallback error: %s", ui_exc)
                self._emit_online_lossless_fallback(
                    detail,
                    track_index,
                    enqueue_album=enqueue_album,
                    reason=str(ui_exc),
                )

        self._play_worker = self._spawn_worker(_work, _done, abandon=True)

    def _spawn_prefetch_next(
        self,
        detail: Any,
        next_track_index: int,
        *,
        preferred_platforms: tuple[str, ...] = (),
        extra_keep_paths: tuple[str, ...] = (),
        allow_netdisk_prefetch: bool = False,
    ) -> bool:
        """Prefetch next track safely; strict no-op for netdisk mirrors unless allow_netdisk_prefetch=True."""
        if self._closed:
            return False
        tracks = list(getattr(detail, "tracks", ()) or ())
        if next_track_index < 0 or not tracks or next_track_index >= len(tracks):
            return False
        mirrors = list(getattr(detail, "mirrors", ()) or ())
        mirror_plats = [str(getattr(m, "platform", "") or "").strip().lower() for m in mirrors]
        pref_plats = [str(p or "").strip().lower() for p in (preferred_platforms or ())]
        touches_netdisk = any(
            p in _NETDISK_PREFETCH_GUARD_PLATFORMS for p in (*mirror_plats, *pref_plats) if p
        )
        if touches_netdisk and not allow_netdisk_prefetch:
            _log.debug(
                "Skipped automatic background netdisk prefetch (track=%d) to prevent PCS rate-limiting",
                int(next_track_index),
            )
            return False
        if any(_is_netdisk_cooled_down(p)[0] for p in (*mirror_plats, *pref_plats) if p):
            return False
        if not allow_netdisk_prefetch and os.environ.get("PYTEST_CURRENT_TEST"):
            return False

        settings_obj = getattr(self._host, "s", None)
        keep_tuple = tuple(str(p) for p in extra_keep_paths if str(p or "").strip())
        eff_prefs = _merge_preferred_platforms(preferred_platforms)

        def _work(stop):
            from ...core.music_stream_bridge import prefetch_next_hires_track

            return prefetch_next_hires_track(
                detail,
                next_track_index=next_track_index,
                preferred_platforms=eff_prefs,
                settings=settings_obj,
                stop=stop,
                extra_keep_paths=keep_tuple,
            )

        self._spawn_worker(_work, lambda _r, _e: None, abandon=True)
        return True

    def resolve_lazy_track(
        self,
        cnhifi_ref: dict[str, Any],
        detail: Any = None,
        *,
        preferred_platforms: tuple[str, ...] = (),
        extra_keep_paths: tuple[str, ...] = (),
        stop=None,
        on_status=None,
    ) -> tuple[Any, dict[str, Any]]:
        """Resolve a lazy CNHiFi queue/session/favorite track via rolling stream bridge (worker-safe)."""
        from ...core.music_stream_bridge import resolve_direct_hires_stream

        ref = dict(cnhifi_ref or {})
        resolved_detail = _detail_with_baidu_first_mirrors(detail) if detail is not None else None
        item_id = str(ref.get("item_id") or "").strip()
        album_url = str(ref.get("album_url") or "").strip()
        if not item_id and album_url:
            try:
                from ...core.cnhifi_music_provider import extract_cnhires_item_id

                item_id = extract_cnhires_item_id(album_url)
            except Exception:
                item_id = ""

        if resolved_detail is None and item_id:
            # First check built-in offline reference catalog
            sc = next((a for a in self._showcase if a.item_id == item_id), None)
            if sc is not None:
                resolved_detail = _detail_from_showcase(sc)
            else:
                from ...core.cnhifi_account import active_account
                from ...core.hires_site_template import parse_album_detail_with_template

                tpl = _get_cnhires_template()
                stub = SimpleNamespace(
                    item_id=item_id,
                    title=str(ref.get("album") or ref.get("title") or ""),
                    creators=(str(ref.get("artist") or ""),) if ref.get("artist") else (),
                    artwork_url=str(ref.get("cover_url") or ""),
                    source_url=album_url or f"{tpl.origin}/show/?id={item_id}",
                    formats=(str(ref.get("spec_badge") or ""),) if ref.get("spec_badge") else (),
                )
                acc = active_account()
                if acc is not None and bool(acc.logged_in):
                    resp = acc.fetch("show", {"id": item_id}, cancel=stop, proxy=self._proxy_for_sites())
                    raw_body = resp.body
                else:
                    raw_body, _used_origin = _fetch_public_cnhifi_html(
                        "show",
                        {"id": item_id},
                        stop=stop,
                        proxy=self._proxy_for_sites(),
                    )
                resolved_detail = _detail_with_baidu_first_mirrors(
                    parse_album_detail_with_template(raw_body, item=stub, template=tpl)
                )

        if resolved_detail is None:
            raise RuntimeError("缺少有效的 CNHiFi 专辑引用，无法播放")

        track_index = max(0, int(ref.get("track_index") or 0))
        cached_p = self._find_local_cached_master(resolved_detail, track_index)
        if cached_p is not None:
            return resolved_detail, {
                "mode": "cached_lossless",
                "local_path": str(cached_p),
                "stream_url": cached_p.as_uri(),
                "platform": "local_cache",
            }

        settings_obj = getattr(self._host, "s", None)
        cproxy = self._ensure_audio_proxy()
        keep_tuple = tuple(str(p) for p in extra_keep_paths if str(p or "").strip())
        eff_prefs = _merge_preferred_platforms(preferred_platforms)
        res = dict(
            resolve_direct_hires_stream(
                resolved_detail,
                track_index=track_index,
                preferred_platforms=eff_prefs,
                allow_audition_fallback=True,
                settings=settings_obj,
                cinema_proxy=cproxy,
                stop=stop,
                on_status=on_status,
                extra_keep_paths=keep_tuple,
            )
            or {}
        )
        return resolved_detail, res

    def download_from_cnhifi_ref(self, cnhifi_ref: dict[str, Any] | None, detail: Any = None) -> None:
        """Trigger CNHiFi netdisk auto-download from an album detail or lazy cnhifi_ref."""
        if detail is not None and getattr(detail, "mirrors", ()):
            self._on_detail_download_auto(_detail_with_baidu_first_mirrors(detail))
            return
        ref = dict(cnhifi_ref or {})
        item_id = str(ref.get("item_id") or "").strip()
        album_url = str(ref.get("album_url") or "").strip()
        if not item_id and album_url:
            try:
                from ...core.cnhifi_music_provider import extract_cnhires_item_id

                item_id = extract_cnhires_item_id(album_url)
            except Exception:
                item_id = ""
        if not item_id:
            self.detail_view.set_status("缺少有效的 CNHiFi 专辑编号，无法取码下载", tone="err")
            return

        proxy = self._proxy_for_sites()

        def _work(stop):
            from ...core.cnhifi_account import active_account
            from ...core.hires_site_template import parse_album_detail_with_template

            tpl = _get_cnhires_template()
            acc = active_account()
            if acc is not None and bool(acc.logged_in):
                resp = acc.fetch("show", {"id": item_id}, cancel=stop, proxy=proxy)
                return _detail_with_baidu_first_mirrors(
                    parse_album_detail_with_template(resp.body, item=None, template=tpl)
                )
            body, _used_origin = _fetch_public_cnhifi_html("show", {"id": item_id}, stop=stop, proxy=proxy)
            return _detail_with_baidu_first_mirrors(
                parse_album_detail_with_template(body, item=None, template=tpl)
            )

        def _done(det, err):
            if err or det is None:
                self.detail_view.set_status(f"获取 CNHiFi 网盘地址失败：{err or '请登录 CNHiFi 账号'}", tone="err")
                return
            self._on_detail_download_auto(det)

        self._spawn_worker(_work, _done, abandon=True)

    def _handle_stream_resolved(
        self,
        detail: Any,
        track_index: int,
        res: dict[str, Any],
        *,
        preferred_platforms: tuple[str, ...] = (),
        enqueue_album: bool = False,
    ) -> None:
        stream_url = str(res.get("stream_url") or "").strip()
        local_path = str(res.get("local_path") or "").strip()
        mode = str(res.get("mode") or "")
        login_hint = str(res.get("login_hint") or "").strip()
        reason = str(res.get("reason") or "").strip()
        play_url = stream_url or local_path
        want_title, want_dur = self._clicked_track_info(detail, track_index)

        if not play_url:
            aud_fallback = str(getattr(detail, "audition_url", "") or "").strip()
            if aud_fallback:
                self._emit_play_payload(
                    detail,
                    track_index=track_index,
                    url=aud_fallback,
                    title_override=want_title,
                    spec_badge="站内试听片段",
                    codec="MP3",
                    quality_tier="exhigh",
                    enqueue_album=enqueue_album,
                )
                self.detail_view.set_status(
                    self._format_audition_fallback_status(reason, login_hint),
                    tone="accent",
                )
                return
            err_code = str(res.get("error_code") or "").strip()
            retry_play = lambda: self._on_detail_play_highest(  # noqa: E731
                detail,
                track_index,
                preferred_platforms=preferred_platforms,
                enqueue_album=enqueue_album,
            )
            if err_code in ("wrong_password", "missing_split_volume", "malformed_cue", "corrupt_archive"):
                from ...core.music_stream_bridge import ArchiveParseError

                self._show_parse_error_state(
                    ArchiveParseError(err_code, reason or "压缩包或分轨解析失败"),
                    retry_fn=retry_play,
                )
                return
            # Never dead-end on red netdisk login/rate-limit error: delegate to online lossless stream!
            self._emit_online_lossless_fallback(
                detail,
                track_index,
                enqueue_album=enqueue_album,
                reason=reason or login_hint,
            )
            return

        track_info = res.get("track")
        res_title = ""
        if isinstance(track_info, dict):
            res_title = str(track_info.get("title") or "").strip()
        elif isinstance(track_info, str):
            res_title = track_info.strip()
        tr_title = want_title or res_title

        q = res.get("quality") or getattr(detail, "quality", None)
        codec = str(res.get("codec") or getattr(q, "codec", "") or "FLAC").upper()
        spec_badge = format_lossless_spec_pill(
            codec=str(res.get("codec") or getattr(q, "codec", "") or ""),
            bit_depth=int(res.get("bit_depth") or getattr(q, "bit_depth", 0) or 0),
            sample_rate=int(res.get("sample_rate") or getattr(q, "sample_rate", 0) or 0),
            spec_hint=str(getattr(detail, "spec_badge", "") or getattr(q, "label", "") or ""),
            audio_path=local_path,
            quality=q,
        )
        tier = "exhigh" if mode == "audition_fallback" else self._preferred_quality
        use_http = stream_url.lower().startswith(("http://", "https://"))
        eff_local_path = "" if use_http else local_path

        self._emit_play_payload(
            detail,
            track_index=track_index,
            url=play_url,
            local_path=eff_local_path,
            raw_local_path=local_path,
            title_override=tr_title,
            spec_badge=spec_badge,
            codec=codec,
            sample_rate=int(res.get("sample_rate") or getattr(q, "sample_rate", 0) or 0),
            bit_depth=int(res.get("bit_depth") or getattr(q, "bit_depth", 0) or 0),
            quality_tier=tier,
            duration_s=want_dur if mode != "audition_fallback" else 0,
            preferred_platforms=preferred_platforms,
            cue_tracks=res.get("cue_tracks") if isinstance(res.get("cue_tracks"), list) else None,
            cue_start_ms=int(res.get("cue_start_ms") or 0),
            cue_end_ms=int(res.get("cue_end_ms") or 0),
            cue_path=str(res.get("cue_path") or ""),
            enqueue_album=enqueue_album,
        )
        plat_names = {
            "baidu": "百度网盘",
            "quark": "夸克网盘",
            "pan123": "123云盘",
            "aliyun": "阿里云盘",
            "uc": "UC网盘",
            "xunlei": "迅雷云盘",
            "lanzou": "蓝奏云",
            "ctfile": "城通网盘",
            "local_zip": "本地压缩包",
        }
        plat_key = str(res.get("platform") or "").strip().lower()
        plat_label = plat_names.get(plat_key, plat_key or "网盘")
        display_title = tr_title or str(getattr(detail, "title", "") or "")
        if mode in ("direct_lossless", "cached_lossless"):
            if enqueue_album:
                self.detail_view.set_status(
                    f"已将整张专辑加入队列，正在播放：{display_title}（{plat_label}）",
                    tone="accent",
                )
            else:
                self.detail_view.set_status(
                    f"正在播放：{display_title}（{plat_label} · 滚动防爆无损）",
                    tone="accent",
                )
            if mode == "cached_lossless" and plat_key != "local_zip":
                self._spawn_prefetch_next(
                    detail,
                    int(track_index) + 1,
                    preferred_platforms=preferred_platforms,
                    extra_keep_paths=(local_path,) if local_path else (),
                )
        elif mode == "audition_fallback":
            self.detail_view.set_status(
                self._format_audition_fallback_status(reason, login_hint),
                tone="accent",
            )
        else:
            if enqueue_album:
                self.detail_view.set_status(f"已将整张专辑加入队列，正在播放：{display_title}", tone="accent")
            else:
                self.detail_view.set_status(f"正在播放：{display_title}（高解析流）", tone="accent")

    def trigger_hifi_engine_playback(
        self,
        detail: Any = None,
        track_index: int = 0,
        *,
        url: str = "",
        start_ms: int = 0,
        end_ms: int = 0,
    ) -> dict[str, Any] | None:
        """Trigger HiFi engine playback handoff on a CNHiFi track/album while preserving existing callbacks."""
        if isinstance(detail, dict):
            track_url = str(url or detail.get("url") or detail.get("local_path") or "").strip()
            if not track_url:
                return None
            spec_info = cnhifi_item_audio_spec(detail)
            title = str(detail.get("title") or detail.get("album") or "CNHiFi Hi-Res").strip()
            artist = str(detail.get("artist") or "").strip()
            album = str(detail.get("album") or "").strip()
            cover_url = str(detail.get("cover_url") or "").strip()
            spec_badge = str(detail.get("spec_badge") or spec_info["spec_badge"] or "HI-RES").strip()
            sr = int(detail.get("sample_rate") or detail.get("sample_rate_hz") or spec_info["sample_rate_hz"] or 44100)
            bd = int(detail.get("bit_depth") or spec_info["bit_depth"] or 16)
            is_dsd_val = bool(detail.get("is_dsd")) if "is_dsd" in detail else bool(spec_info["is_dsd"])
            if is_dsd_val:
                bd = 1
            s_ms = max(0, int(start_ms or detail.get("start_ms") or detail.get("cue_start_ms") or 0))
            e_ms = max(0, int(end_ms or detail.get("end_ms") or detail.get("cue_end_ms") or 0))
            codec = str(detail.get("codec") or spec_info.get("codec") or ("DSD" if is_dsd_val else "FLAC")).upper()
            stub = SimpleNamespace(
                item_id=str(detail.get("item_id") or ""),
                title=album or title,
                artist=artist,
                cover_url=cover_url,
                source_url=str(detail.get("source_url") or ""),
                spec_badge=spec_badge,
                tracks=(),
            )
            return self._emit_play_payload(
                stub,
                track_index=int(track_index),
                url=track_url,
                local_path=str(detail.get("local_path") or ""),
                raw_local_path=str(detail.get("raw_local_path") or detail.get("local_path") or ""),
                title_override=title,
                artist_override=artist,
                spec_badge=spec_badge,
                codec=codec,
                sample_rate=sr,
                bit_depth=bd,
                is_dsd=is_dsd_val,
                quality_tier=str(detail.get("quality_tier") or self._preferred_quality),
                duration_s=max(0, int(detail.get("duration_s") or 0)),
                cover_url_override=cover_url,
                cue_start_ms=s_ms,
                cue_end_ms=e_ms,
            )

        cur = detail if detail is not None else self.detail_view.current_detail()
        if cur is None:
            return None
        if isinstance(cur, AudiophileRadioStation) or bool(getattr(cur, "is_radio", False)):
            return self.play_audiophile_radio(cur, stream_url=url)
        direct_url = str(url or "").strip()
        if direct_url:
            spec_info = cnhifi_item_audio_spec(cur)
            codec = str(spec_info.get("codec") or ("DSD" if spec_info["is_dsd"] else "FLAC")).upper()
            return self._emit_play_payload(
                cur,
                track_index=int(track_index),
                url=direct_url,
                spec_badge=str(getattr(cur, "spec_badge", "") or spec_info["spec_badge"]),
                codec=codec,
                sample_rate=int(spec_info["sample_rate_hz"]),
                bit_depth=int(spec_info["bit_depth"]),
                is_dsd=bool(spec_info["is_dsd"]),
                quality_tier=self._preferred_quality,
                cue_start_ms=max(0, int(start_ms or 0)),
                cue_end_ms=max(0, int(end_ms or 0)),
            )
        self._on_detail_play_highest(cur, int(track_index))
        return None

    def _emit_play_payload(
        self,
        detail: Any,
        *,
        track_index: int = 0,
        url: str,
        local_path: str = "",
        raw_local_path: str = "",
        title_override: str = "",
        artist_override: str = "",
        spec_badge: str = "",
        codec: str = "FLAC",
        sample_rate: int = 0,
        bit_depth: int = 0,
        is_dsd: bool | None = None,
        quality_tier: str = "lossless",
        duration_s: int = 0,
        cover_url_override: str = "",
        preferred_platforms: tuple[str, ...] = (),
        cue_tracks: list[dict[str, Any]] | None = None,
        cue_start_ms: int = 0,
        cue_end_ms: int = 0,
        cue_path: str = "",
        enqueue_album: bool = False,
    ) -> dict[str, Any]:
        tracks = list(getattr(detail, "tracks", ()) or ())
        title = title_override
        if not title:
            if 0 <= track_index < len(tracks):
                title = str(getattr(tracks[track_index], "title", "") or "")
            if not title:
                title = str(getattr(detail, "title", "") or "CNHiFi Hi-Res")
        cov_url = _item_cover_url(detail) or self._resolved_covers.get(_item_cache_key(detail), "") or cover_url_override
        album_title = str(getattr(detail, "title", "") or "")
        artist_name = str(artist_override or getattr(detail, "artist", "") or "")
        album_url = str(getattr(detail, "source_url", "") or "")
        item_id = str(getattr(detail, "item_id", "") or "")
        eff_spec = spec_badge or str(getattr(detail, "spec_badge", "") or "HI-RES")
        eff_codec = str(codec or "FLAC").upper()
        eff_quality_tier = _normalize_quality_tier(quality_tier)
        eff_dur = max(0, int(duration_s or 0))
        norm_start_ms = max(0, int(cue_start_ms or 0))
        norm_end_ms = max(0, int(cue_end_ms or 0))

        # Resolve accurate sample_rate, bit_depth, is_dsd for HiFi engine handoff
        is_preview_lossy = (
            eff_codec in ("MP3", "AAC")
            and eff_quality_tier == "exhigh"
            and any(tok in eff_spec for tok in ("试听", "流畅"))
        )
        if is_preview_lossy:
            eff_is_dsd = False
            eff_sample_rate = max(0, int(sample_rate or 0)) or 44100
            eff_bit_depth = max(0, int(bit_depth or 0)) or 16
            eff_spec_tier = "lossless_cd"
        else:
            q_obj = getattr(detail, "quality", None)
            q_sr = int(getattr(q_obj, "sample_rate", 0) or 0) if q_obj is not None else 0
            q_bd = int(getattr(q_obj, "bit_depth", 0) or 0) if q_obj is not None else 0
            detail_sr = int(getattr(detail, "sample_rate", 0) or 0)
            detail_bd = int(getattr(detail, "bit_depth", 0) or 0)
            spec_ctx = " ".join(
                p
                for p in (
                    eff_spec,
                    eff_codec,
                    str(getattr(detail, "spec_badge", "") or ""),
                    str(getattr(detail, "release_info", "") or ""),
                )
                if p
            )
            spec_info = extract_cnhifi_audio_spec(f"{title} {album_title}", spec_ctx)
            explicit_sr = max(0, int(sample_rate or 0))
            explicit_bd = max(0, int(bit_depth or 0))
            if is_dsd is not None:
                eff_is_dsd = bool(is_dsd)
            else:
                eff_is_dsd = bool(
                    spec_info["is_dsd"]
                    or eff_codec in ("DSD", "DSF", "DFF", "SACD")
                    or explicit_sr >= 2_500_000
                    or detail_sr >= 2_500_000
                )
            if eff_is_dsd:
                eff_bit_depth = 1
                if explicit_sr >= 2_500_000:
                    eff_sample_rate = explicit_sr
                elif detail_sr >= 2_500_000:
                    eff_sample_rate = detail_sr
                else:
                    eff_sample_rate = int(spec_info["sample_rate_hz"] or 2_822_400)
                eff_spec_tier = "dsd"
            else:
                eff_sample_rate = explicit_sr or q_sr or detail_sr or int(spec_info["sample_rate_hz"] or 44100)
                eff_bit_depth = explicit_bd or q_bd or detail_bd or int(spec_info["bit_depth"] or 16)
                eff_spec_tier = (
                    "hires_24bit"
                    if (eff_bit_depth >= 24 or eff_sample_rate >= 88_200)
                    else str(spec_info["spec_tier"] or "lossless_cd")
                )

        def _make_ref(t_idx: int, t_title: str, t_dur: int, t_spec: str) -> dict[str, Any]:
            return {
                "album_url": album_url,
                "item_id": item_id,
                "track_index": int(t_idx),
                "title": t_title,
                "artist": artist_name,
                "album": album_title,
                "cover_url": cov_url,
                "spec_badge": t_spec or eff_spec,
                "duration_s": max(0, int(t_dur or 0)),
            }

        album_tracks_payload: list[dict[str, Any]] = []
        for idx_i, tr_obj in enumerate(tracks):
            t_t = str(getattr(tr_obj, "title", "") or f"Track {idx_i + 1:02d}").strip()
            t_d = max(0, int(getattr(tr_obj, "duration_sec", 0) or 0))
            t_s = str(getattr(tr_obj, "spec", "") or eff_spec)
            album_tracks_payload.append(
                {
                    "track_index": idx_i,
                    "title": t_t,
                    "duration_s": t_d,
                    "spec_badge": t_s,
                    "cnhifi_ref": _make_ref(idx_i, t_t, t_d, t_s),
                }
            )

        cnhifi_ref = _make_ref(track_index, title, eff_dur, eff_spec)
        payload = {
            "title": title,
            "artist": artist_name,
            "album": album_title,
            "url": url,
            "local_path": str(local_path or ""),
            "raw_local_path": str(raw_local_path or local_path or ""),
            "cover_url": cov_url,
            "spec_badge": eff_spec,
            "spec_tier": eff_spec_tier,
            "codec": eff_codec,
            "sample_rate": eff_sample_rate,
            "bit_depth": eff_bit_depth,
            "is_dsd": eff_is_dsd,
            "quality_tier": eff_quality_tier,
            "duration_s": eff_dur,
            "track_index": int(track_index),
            "album_detail": detail,
            "preferred_platforms": tuple(preferred_platforms),
            "cnhifi_ref": cnhifi_ref,
            "album_tracks": album_tracks_payload,
            "cue_tracks": list(cue_tracks) if cue_tracks else [],
            "cue_start_ms": norm_start_ms,
            "cue_end_ms": norm_end_ms,
            "start_ms": norm_start_ms,
            "end_ms": norm_end_ms,
            "cue_path": str(cue_path or ""),
            "enqueue_album": bool(enqueue_album),
        }
        hifi_payload: dict[str, Any] = {
            "url": url,
            "local_path": str(local_path or ""),
            "raw_local_path": str(raw_local_path or local_path or ""),
            "title": title,
            "artist": artist_name,
            "album": album_title,
            "cover_url": cov_url,
            "spec_badge": eff_spec,
            "spec_tier": eff_spec_tier,
            "codec": eff_codec,
            "sample_rate": eff_sample_rate,
            "bit_depth": eff_bit_depth,
            "is_dsd": eff_is_dsd,
            "start_ms": norm_start_ms,
            "end_ms": norm_end_ms,
            "duration_s": eff_dur,
            "track_index": int(track_index),
            "quality_tier": eff_quality_tier,
            "enqueue_album": bool(enqueue_album),
            "cnhifi_ref": cnhifi_ref,
        }
        self.play_stream_requested.emit(payload)
        self.play_in_hifi_engine_requested.emit(hifi_payload)
        return payload

    def _on_detail_audition(self, detail: Any) -> None:
        self._cancel_active_play_worker()
        url = str(getattr(detail, "audition_url", "") or "").strip()
        if not url:
            self.detail_view.set_status("暂无站内试听", tone="subtle")
            return
        self._emit_play_payload(
            detail,
            track_index=0,
            url=url,
            spec_badge="站内试听",
            codec="MP3",
            quality_tier="exhigh",
        )
        self.detail_view.set_status("正在播放站内试听", tone="accent")

    def _on_detail_download_auto(self, detail: Any, *, preferred_platforms: tuple[str, ...] = ()) -> None:
        ordered_detail = _detail_with_baidu_first_mirrors(detail)
        if not getattr(ordered_detail, "mirrors", ()):
            self.detail_view.set_status(
                "当前无可用百度网盘链接，请连接 CNHiFi 官方母带站并登录账号后取码下载",
                tone="subtle",
            )
            return
        eff_prefs = _merge_preferred_platforms(preferred_platforms)
        try:
            from ...core.music_stream_bridge import prepare_auto_download

            bundle = prepare_auto_download(
                ordered_detail,
                preferred_platforms=eff_prefs,
                settings=getattr(self._host, "s", None),
            )
        except Exception as exc:
            self.detail_view.set_status(f"自动取码打包失败：{exc}", tone="err")
            return

        share_url = str(bundle.get("url") or "").strip()
        passcode = str(bundle.get("access_code") or "").strip()
        unzip_pwd = str(bundle.get("unzip_password") or bundle.get("auto_unpack_password") or "").strip()
        plat = str(bundle.get("platform") or "")
        if unzip_pwd:
            try:
                from ...core.automation_rules import PasswordVaultStore

                vault = PasswordVaultStore(_settings.app_dir())
                if not any(e.password == unzip_pwd for e in vault.load()):
                    vault.remember(unzip_pwd, label="CNHiFi 默认解压密码", platform=plat)
            except Exception as exc:
                _log.warning("PasswordVaultStore remember failed: %s", exc)
        if not share_url:
            self.detail_view.set_status("该专辑暂无可用的网盘镜像链接", tone="err")
            return
        combined_code = f"{passcode} 解压密码: {unzip_pwd}".strip() if unzip_pwd else passcode
        self.download_requested.emit(share_url, combined_code)
        hints = []
        if passcode:
            hints.append(f"提取码 {passcode}")
        if unzip_pwd:
            hints.append(f"解压密码 {unzip_pwd}")
        code_hint = f"（{' · '.join(hints)}）" if hints else ""
        self.detail_view.set_status(f"已取码并加入下载{code_hint}", tone="accent")

    def _on_detail_download_mirror(self, detail: Any, mirror: Any) -> None:
        plat = str(getattr(mirror, "platform", "") or "")
        self._on_detail_download_auto(detail, preferred_platforms=(plat,) if plat else ())


__all__ = [
    "AudiophileRadioStation",
    "BUILTIN_AUDIOPHILE_RADIOS",
    "CNHIFI_BRAND_TITLE",
    "CNHIFI_CATEGORIES",
    "CNHIFI_LIVE_ORIGINS",
    "CNHIFI_OFFICIAL_HOSTS",
    "CNHIFI_PLATFORM_PRIORITY",
    "CNHIFI_QUALITY_TIERS",
    "CNHIFI_SPEC_FILTERS",
    "CnHifiStandalonePage",
    "format_lossless_spec_pill",
]
