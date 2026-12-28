"""Login-free QQ Music / NetEase / Kuwo music discovery, search, and fast stream resolver.

Shared backend contract for the COZONE v0.86.0 free-music streaming UI and QA suite.
- Official QQ Music Toplists (`musicToplist.ToplistInfoServer` `GetDetail`)
- Official NetEase Toplists via :mod:`cozone.core.music_playlists`
- Multi-seed curated audiophile & classic playlists (1 verified original studio match per seed)
- Anti-spam / original-artist deduplication engine (`deduplicate_and_rank_tracks`)
- Curated real playable RSS podcasts (`featured_podcasts`)
- Fast bounded stream resolution (`hires` 2.2s -> `lossless` 3.0s -> `exhigh` 3.0s) via
  :class:`cozone.core.qing_gateway.QingGateway` with cross-provider fallback and
  Meting public gateway secondary fallback.
"""
from __future__ import annotations

import atexit
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import suppress
from dataclasses import dataclass, field, replace
import hashlib
from html import unescape
import importlib
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import threading
import time
import unicodedata
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit, urlunsplit
import urllib.request
import urllib.error
import zlib

import requests
from requests.adapters import HTTPAdapter

from . import durable
from . import music_playlists
from . import settings as _settings
from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem
from .aggregation_sources import SourceRegistry
from .live_catalog import PublicHTTPURLError, validate_public_http_url
from .music_lossless_router import (
    ClusterCandidate,
    HedgedLosslessResolver,
    LOSSLESS_QUALITY_SET,
    MIN_FULL_TRACK_BYTES,
    clear_extra_lossless_resolvers as _clear_global_extra_resolvers,
    invoke_resolver_callable,
    is_netdisk_probe_resolver,  # noqa: F401
    is_rejected_trial_stream,
    is_stream_lossless,
    is_trial_or_invalid_stream_url as _router_is_trial_or_invalid_url,
    list_extra_lossless_resolvers as _list_global_extra_resolvers,
    register_extra_lossless_resolver as _register_global_extra_resolver,
    unregister_extra_lossless_resolver as _unregister_global_extra_resolver,
)
from .music_playback import PlaybackError
from .podcast_provider import validate_podcast_url
from .qing_gateway import QingGateway, QingGatewayError, shared_gateway
from .qing_music_provider import (
    HAITANGW_COOLDOWN_S,  # noqa: F401
    HAITANGW_HOST,
    KUWO_SYCDN_SAN_HOST,
    KUWO_SYCDN_SAN_SUFFIX,
    QING_HTTP_POOL_CONNECTIONS,
    QING_HTTP_POOL_MAXSIZE,
    is_kuwo_sycdn_san_error,
    is_kuwo_sycdn_san_host,
    is_qing_node_tripped,
    is_tls_san_mismatch_error,
    kuwo_sycdn_http_fallback_url,
    normalize_kuwo_sycdn_url,
    reset_qing_circuit_breakers,
    trip_qing_node,
)

MUSIC_HTTP_POOL_CONNECTIONS: int = QING_HTTP_POOL_CONNECTIONS
MUSIC_HTTP_POOL_MAXSIZE: int = QING_HTTP_POOL_MAXSIZE
_DEFAULT_BUILD_OPENER = urllib.request.build_opener
_DEFAULT_FETCH_DOCUMENT = fetch_document
_HUB_SESSION_LOCK = threading.Lock()
_MAX_HUB_SHARED_SESSIONS = 8
_HUB_SHARED_SESSIONS: OrderedDict[str, requests.Session] = OrderedDict()


def _load_pooled_fetch_document():
    """Return ``public_pooled_http.fetch_pooled_document`` when available, else None."""
    mod_name = "cozone.core.public_pooled_http"
    if mod_name in sys.modules:
        mod = sys.modules[mod_name]
        if mod is None:
            return None
        fn = getattr(mod, "fetch_pooled_document", None)
        return fn if callable(fn) else None
    try:
        from .public_pooled_http import fetch_pooled_document
    except ImportError:
        return None
    return fetch_pooled_document if callable(fetch_pooled_document) else None


def _runtime_fetch_document(url: str, **kwargs):
    """Dispatch anonymous document fetches with monkeypatch preservation and pooled fast path."""
    if fetch_document is not _DEFAULT_FETCH_DOCUMENT:
        return fetch_document(url, **kwargs)
    pooled = _load_pooled_fetch_document()
    if pooled is not None:
        return pooled(url, **kwargs)
    return _DEFAULT_FETCH_DOCUMENT(url, **kwargs)

# Preserve 4-tier QUALITY_TIERS for legacy contract assertions (tests/test_v085_pearl_and_music.py);
# expose full 5-tier audiophile ladder (including dsd_master) via HIFI_QUALITY_TIERS.
QUALITY_TIERS: tuple[tuple[str, str, str], ...] = (
    ("standard", "标准 128k", "128k"),
    ("exhigh", "高品 320k", "320k"),
    ("lossless", "无损 FLAC", "FLAC"),
    ("hires", "Hi-Res 母带", "Hi-Res"),
)

HIFI_QUALITY_TIERS: tuple[tuple[str, str, str], ...] = (
    ("standard", "标准 128k", "128k"),
    ("exhigh", "高品 320k", "320k"),
    ("lossless", "无损 FLAC", "FLAC"),
    ("hires", "Hi-Res 母带", "Hi-Res"),
    ("dsd_master", "臻品母带 / DSD", "Master"),
)

_QUALITY_LADDERS: dict[str, tuple[str, ...]] = {
    "dsd_master": ("jymaster", "hires", "lossless", "exhigh", "standard"),
    "jymaster": ("jymaster", "hires", "lossless", "exhigh", "standard"),
    "hires": ("hires", "lossless", "exhigh", "standard"),
    "lossless": ("lossless", "exhigh", "standard"),
    "exhigh": ("exhigh", "standard"),
    "standard": ("standard", "exhigh"),
}

_TIER_TIMEOUTS_S: dict[str, float] = {
    "dsd_master": 3.4,
    "jymaster": 3.4,
    "hires": 3.2,
    "lossless": 3.0,
    "exhigh": 3.0,
    "standard": 3.0,
}

_QING_GATEWAY_TRIP_TOKENS: tuple[str, ...] = (
    "访问券已失效",
    "未发放访问券",
    "暂时不可用",
    "网关请求超时",
    "timed out",
    "timeout",
    "401",
    "403",
    "407",
    "500",
    "502",
    "503",
    "504",
    "520",
    "521",
    "522",
    "523",
    "524",
)

_QING_GATEWAY_BREAK_TOKENS: tuple[str, ...] = (
    *_QING_GATEWAY_TRIP_TOKENS,
    "无法连接青听音乐网关",
)

_PROVIDER_TO_SOURCE: dict[str, str] = {
    "qing_tx": "qq",
    "qing_wy": "wy",
    "qing_kw": "kw",
    "qing_kg": "kg",
    "qing_mg": "mg",
    "deezer_music": "deezer",
    "itunes_music": "itunes",
    "live_music_archive": "ia_lma",
}
_SOURCE_TO_PROVIDER: dict[str, str] = {
    "qq": "qing_tx",
    "wy": "qing_wy",
    "kw": "qing_kw",
    "kg": "qing_kg",
    "mg": "qing_mg",
    "deezer": "deezer_music",
    "itunes": "itunes_music",
    "ia_lma": "live_music_archive",
}
_SOURCE_LABELS: dict[str, str] = {
    "qq": "QQ音乐",
    "wy": "网易云",
    "kw": "酷我",
    "kg": "酷狗",
    "mg": "咪咕音乐",
    "tidal": "TIDAL Hi-Res",
    "qobuz": "Qobuz Hi-Res",
    "meting": "Meting集群",
    "deezer": "Deezer",
    "itunes": "iTunes",
    "ia_lma": "IA 现场无损",
    "ia_hires": "IA Hi-Res",
    "bili": "哔哩哔哩",
    "bilibili": "哔哩哔哩",
    "youtube": "YouTube 音频",
    "yt_dlp": "全网音频",
    "ytdlp": "全网音频",
    "bileizhen": "网易云无损",
    "oiapi": "无损集群",
    "seed": "推荐曲库",
    "recommender": "智能推荐",
    "radio": "私人电台",
    "for_you": "猜你喜欢",
    "podcast": "播客",
}
_SOURCE_RANK: dict[str, int] = {
    "qq": 0,
    "wy": 1,
    "kw": 2,
    "kg": 3,
    "mg": 4,
    "tidal": 4,
    "qobuz": 4,
    "meting": 5,
    "ia_lma": 6,
    "itunes": 7,
    "deezer": 8,
    "podcast": 9,
}
_FALLBACK_ORDER: tuple[str, ...] = ("qq", "wy", "kw", "kg", "mg")
CROSS_PLATFORM_SOURCES: tuple[str, ...] = ("qq", "wy", "kw", "kg", "mg")
_CROSS_PLATFORM_SOURCE_SET: frozenset[str] = frozenset(CROSS_PLATFORM_SOURCES)
CROSS_PLATFORM_DURATION_TOLERANCE_S: int = 3

_METING_ENDPOINTS: tuple[str, ...] = (
    "https://api.qijieya.cn/meting/",
    "https://api.i-meto.com/meting/api",
    "https://api.injahow.cn/meting/",
)
_METING_SERVER_MAP: dict[str, str] = {
    "qq": "tencent",
    "tx": "tencent",
    "tencent": "tencent",
    "wy": "netease",
    "netease": "netease",
    "kw": "kuwo",
    "kuwo": "kuwo",
    "kg": "kugou",
    "kugou": "kugou",
}
_GDSTUDIO_SOURCE_MAP: dict[str, str] = {
    "wy": "netease",
    "qq": "tencent",
    "kw": "kuwo",
    "kg": "kugou",
    "mg": "migu",
    "tidal": "tidal",
    "qobuz": "qobuz",
}
_GDSTUDIO_ENDPOINT = "https://music-api.gdstudio.xyz/api.php"
_QQ_SMARTBOX_ENDPOINT = "https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg"
_IMETO_SEARCH_ENDPOINT = "https://api.i-meto.com/meting/api"
_DEEZER_SEARCH_ENDPOINT = "https://api.deezer.com/search"
_ITUNES_SEARCH_ENDPOINT = "https://itunes.apple.com/search"
_IA_SEARCH_ENDPOINT = "https://archive.org/advancedsearch.php"
_IA_METADATA_ENDPOINT = "https://archive.org/metadata"
_EMPTY_SHELL_MAX_BYTES = 32
GATEWAY_FAILURE_COOLDOWN_S: float = 60.0
_MUSIC_NODE_COOLDOWN_S = GATEWAY_FAILURE_COOLDOWN_S
GDSTUDIO_HOST = "music-api.gdstudio.xyz"
IMETO_HOST = "api.i-meto.com"
KUWO_SEARCH_HOST = "mobi.kuwo.cn"
_SYNTHETIC_RID_PREFIXES: tuple[str, ...] = ("seed_", "bench_", "demo_", "radio_", "rec_")
_SYNTHETIC_SOURCES: frozenset[str] = frozenset({"ia_hires", "seed", "recommender", "radio", "for_you"})
_IA_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,199}$")
_IA_LOOKUP_TIMEOUT_S = 3.5
_SHORT_TRACK_DURATION_LIMIT_S = 65
_SHORT_TRACK_MIN_BYTES = 32_768
_CONTENT_RANGE_TOTAL_RE = re.compile(r"bytes\s+\d+-\d+/(\d+)\b", re.IGNORECASE)
_GATEWAY_STATUS_RE = re.compile(r"(?:HTTP[/\s:]*|status[=:\s]+|error\s+)(401|403|407|5\d\d)\b", re.IGNORECASE)
_PER_SOURCE_SEARCH_TIMEOUT_S = 4.5
_FEDERATED_SEARCH_TIMEOUT_S = 6.0
_FIRST_WAVE_GRACE_S = 3.2

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

_SEPARATORS_RE = re.compile(r"[\W_]+", re.UNICODE)
_PLAYLIST_URL_RE = re.compile(
    r"^(?:(?:wy|wyalbum|qq|qqalbum):|https?://(?:[a-z0-9.-]*\.)?(?:y\.qq\.com|music\.163\.com|163cn\.tv)/)",
    re.IGNORECASE,
)

# Anti-spam & title normalization patterns
_BRACKET_SUFFIX_RE = re.compile(
    r"\s*[\(\[（【《][^(\[（【《)\]）】》]{1,48}[\)\]）】》]\s*",
    re.UNICODE,
)
_TRAILING_NOISE_RE = re.compile(
    r"(?:\s*[-—–|/·]\s*|\s+)(?:"
    r"live|现场版?|3d环绕版?|环绕版?|dj版?|dj舞曲|慢摇|remix|acoustic|instrumental|"
    r"伴奏版?|纯音乐|铃声|片段|翻唱|cover|完整版|高清版|无损版?|hi-?res|"
    r"车载|试音音响|功放音箱|循环.{0,6}遍|唱.{0,6}遍|不出名"
    r").*$",
    re.IGNORECASE | re.UNICODE,
)
_INLINE_NOISE_RE = re.compile(
    r"(?:循环.{0,6}遍|唱.{0,6}遍|3d环绕版?|dj版|伴奏|车载|试音音响|功放音箱|试听[:：]|不出名|翻唱|cover)",
    re.IGNORECASE | re.UNICODE,
)
_HARD_SPAM_MARKERS: tuple[str, ...] = (
    "循环",
    "百遍",
    "四遍",
    "十遍",
    "功放音箱",
    "试音音响",
    "车载",
    "试听：",
    "试听:",
    "不出名",
    "伴奏",
    "铃声",
    "卡点",
    "高潮片段",
    "dj串烧",
)
_SOFT_VARIANT_MARKERS: tuple[str, ...] = (
    "live",
    "现场",
    "翻唱",
    "原唱",
    "cover",
    "dj版",
    "dj舞曲",
    "remix",
    "3d环绕",
    "环绕版",
    "吉他版",
    "钢琴版",
    "纯音乐",
    "片段",
    "加速版",
    "降调版",
    "戏腔版",
    "唢呐版",
    "二胡版",
    "慢摇",
    "串烧",
    "demo",
)

_TRAILING_EDITION_MATCH_RE = re.compile(
    r"\s*[-—–|/·]\s*(?:\d{4}\s*)?(?:remaster(?:ed)?|single\s+version|album\s+version|"
    r"radio\s+edit|deluxe(?:\s+edition)?|bonus(?:\s+track)?|hi-?res|flac|无损版?|完整版|高清版).*$",
    re.IGNORECASE | re.UNICODE,
)
_BRACKET_INNER_MATCH_RE = re.compile(
    r"[\(\[（【《]([^(\[（【《)\]）】》]{1,64})[\)\]）】》]",
    re.UNICODE,
)
_DISTINCT_PART_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:pt\.?|part|vol\.?|mov\.?|movement|no\.?\s*\d|op\.?\s*\d)(?:[^a-z0-9]|$)|"
    r"第[一二三四五六七八九十0-9]+[乐章部集幕篇]",
    re.IGNORECASE | re.UNICODE,
)
_ARTIST_SPLIT_MATCH_RE = re.compile(
    r"\s*(?:/|／|、|&|,|，|;|；|\+|×|\bfeat\.?\b|\bft\.?\b|\bwith\b)\s*",
    re.IGNORECASE | re.UNICODE,
)
_LEADING_THE_RE = re.compile(r"^the\s+", re.IGNORECASE)
_LIVE_ASCII_RE = re.compile(
    r"(?:[\(\[（【《][^)\]）】》]{0,48}(?<![a-z0-9])live(?![a-z0-9])[^)\]）】》]{0,48}[\)\]）】》]"
    r"|(?:\s*[-—–|/·]\s*|\s+)live(?:\s*(?:版|现场|version|at\b.*))?\s*$"
    r"|(?<![a-z0-9])live(?:版|现场)"
    r"|(?<![a-z0-9])unplugged(?![a-z0-9]))",
    re.IGNORECASE | re.UNICODE,
)
_LIVE_CJK_TOKENS: tuple[str, ...] = ("现场", "演唱会", "不插电", "音乐会")
_COVER_ASCII_RE = re.compile(
    r"(?:[\(\[（【《][^)\]）】》]{0,48}(?<![a-z0-9])cover(?![a-z0-9])[^)\]）】》]{0,48}[\)\]）】》]"
    r"|(?:\s*[-—–|/·]\s*|\s+)cover(?:\s*(?:版|version|by\b.*))?\s*$"
    r"|(?<![a-z0-9])cover版"
    r"|(?<![a-z0-9])tribute(?![a-z0-9]))",
    re.IGNORECASE | re.UNICODE,
)
_COVER_CJK_TOKENS: tuple[str, ...] = ("翻唱", "原唱")
_VARIANT_OTHER_ASCII_RE = re.compile(
    r"(?:(?<![a-z0-9])(?:remix|dj|karaoke|instrumental|acoustic|acappella|a\s+cappella|off\s+vocal|nightcore|sped\s+up|slowed)(?![a-z0-9])"
    r"|[\(\[（【《][^)\]）】》]{0,48}(?<![a-z0-9])demo(?![a-z0-9])[^)\]）】》]{0,48}[\)\]）】》]"
    r"|(?:\s*[-—–|/·]\s*|\s+)demo(?:\s*(?:版|version))?\s*$)",
    re.IGNORECASE | re.UNICODE,
)
_VARIANT_OTHER_CJK_TOKENS: tuple[str, ...] = (
    "dj版",
    "dj舞曲",
    "dj串烧",
    "慢摇",
    "串烧",
    "3d环绕",
    "环绕版",
    "电音版",
    "伴奏",
    "纯音乐",
    "消音",
    "吉他版",
    "钢琴版",
    "弹唱",
    "清唱",
    "女声版",
    "男声版",
    "烟嗓版",
    "治愈版",
    "戏腔版",
    "唢呐版",
    "二胡版",
    "加速版",
    "降调版",
    "升调版",
    "铃声",
    "片段",
    "循环",
)
_ALBUM_VARIANT_CJK_TOKENS: tuple[str, ...] = (
    "演唱会",
    "现场版",
    "翻唱",
    "伴奏",
    "dj舞曲",
    "dj串烧",
)
_ARTIST_COVER_CJK_TOKENS: tuple[str, ...] = ("翻唱", "伴奏", "铃声", "原唱")
_ASCII_WORD_RE_CACHE_LOCK = threading.Lock()
_MAX_ASCII_WORD_RE_CACHE = 512
_ASCII_WORD_RE_CACHE: OrderedDict[str, re.Pattern[str]] = OrderedDict()

_COVER_CACHE_TTL_S = 24 * 3600.0
_MAX_COVER_CACHE_ENTRIES = 512
_PER_TIER_TIMEOUT_S = 3.0


@dataclass(frozen=True)
class FreeMusicTrack:
    track_id: str
    source: str
    rid: str
    title: str
    artist: str
    album: str = ""
    duration_s: int = 0
    cover_url: str = ""
    source_label: str = "QQ音乐"
    quality_hint: str = "FLAC"
    candidate_tracks: tuple[FreeMusicTrack, ...] = ()


@dataclass(frozen=True)
class FreePlaylistCard:
    card_id: str
    source: str
    title: str
    subtitle: str
    category: str
    cover_url: str = ""
    badge: str = "免登录即播"
    playlist_url: str = ""
    seed_query: str = ""
    qq_top_id: int = 0
    seed_queries: tuple[str, ...] = ()
    rss_url: str = ""
    genre_id: str = ""


@dataclass(frozen=True)
class ResolvedStream:
    url: str
    actual_quality: str
    badge_text: str
    codec: str
    source: str
    source_label: str
    fallback_used: bool = False
    headers: dict[str, str] = field(default_factory=dict, hash=False)


# 24-Genre Curated Music Taxonomy: (genre_id, zh_label, en_label)
MUSIC_GENRE_TAXONOMY: tuple[tuple[str, str, str], ...] = (
    ("hot_charts", "热歌飙升", "Hot Charts"),
    ("new_releases", "新歌速递", "New Releases"),
    ("audiophile_vocal", "发烧人声", "Audiophile Vocal"),
    ("dsd_master", "母带试音", "DSD / Hi-Res Master"),
    ("classical", "古典交响", "Classical & Symphony"),
    ("chamber_piano", "室内乐与钢琴", "Chamber & Piano"),
    ("jazz", "爵士乐", "Jazz"),
    ("blues_soul", "蓝调与灵魂乐", "Blues & Soul"),
    ("mandopop", "华语流行", "Mandopop"),
    ("cantopop", "粤语经典", "Cantopop"),
    ("guofeng", "国风民乐", "Guofeng & Traditional"),
    ("folk", "民谣原声", "Folk & Acoustic"),
    ("rock", "摇滚乐", "Rock"),
    ("indie_alt", "独立与另类", "Indie & Alternative"),
    ("pop_global", "欧美流行", "Global Pop"),
    ("jpop", "日系流行", "J-Pop"),
    ("kpop", "韩流流行", "K-Pop"),
    ("city_pop", "都市流行 City Pop", "City Pop"),
    ("synthwave", "合成器浪潮", "Synthwave"),
    ("electronic_edm", "电子与舞曲", "Electronic & EDM"),
    ("ambient_lofi", "氛围与轻音乐", "Ambient & Lo-Fi"),
    ("ost_score", "影视与游戏原声", "Film & Game OST"),
    ("acg_anime", "ACG 动漫", "ACG & Anime"),
    ("live_concert", "现场无损音乐会", "Live Lossless Concert"),
)


# Multi-seed curated lists (18-20 iconic distinct artist+song pairs each)
_AUDIOPHILE_SEEDS: tuple[str, ...] = (
    "蔡琴 渡口",
    "Eagles Hotel California",
    "王菲 天空",
    "赵鹏 船歌",
    "陈百强 偏偏喜欢你",
    "童丽 烟花三月",
    "区瑞强 陌上归人",
    "陈洁仪 心动",
    "林子祥 每一个晚上",
    "莫文蔚 阴天",
    "李宗盛 山丘",
    "齐秦 外面的世界",
    "梅艳芳 女人花",
    "张学友 吻别",
    "邓丽君 月亮代表我的心",
    "玉置浩二 行かないで",
    "Norah Jones Don't Know Why",
    "Adele Rolling in the Deep",
    "坂本龙一 Merry Christmas Mr. Lawrence",
    "久石让 Summer",
)

_CANTOPOP_SEEDS: tuple[str, ...] = (
    "Beyond 海阔天空",
    "张学友 遥远的她",
    "张国荣 风继续吹",
    "陈奕迅 富士山下",
    "王菲 约定",
    "陈慧娴 千千阙歌",
    "谭咏麟 讲不出再见",
    "林忆莲 至少还有你",
    "容祖儿 挥着翅膀的女孩",
    "杨千嬅 野孩子",
    "李克勤 红日",
    "陈百强 一生何求",
    "许冠杰 沧海一声笑",
    "谢霆锋 活着VIVA",
    "古巨基 情歌王",
    "郑中基 无赖",
    "林子祥 男儿当自强",
    "Beyond 光辉岁月",
)

_MANDOPOP_SEEDS: tuple[str, ...] = (
    "周杰伦 晴天",
    "林俊杰 江南",
    "陈奕迅 十年",
    "王菲 匆匆那年",
    "孙燕姿 遇见",
    "陶喆 爱很简单",
    "五月天 倔强",
    "梁静茹 勇气",
    "张惠妹 听海",
    "王力宏 唯一",
    "蔡依林 倒带",
    "许嵩 断桥残雪",
    "林宥嘉 说谎",
    "田馥甄 小幸运",
    "薛之谦 演员",
    "毛不易 消愁",
    "周深 大鱼",
    "邓紫棋 泡沫",
)

_OST_SEEDS: tuple[str, ...] = (
    "周深 大鱼",
    "久石让 天空之城",
    "坂本龙一 Merry Christmas Mr. Lawrence",
    "Hans Zimmer Time",
    "RADWIMPS 前前前世",
    "陈奕迅 孤勇者",
    "毛不易 不染",
    "张靓颖 画心",
    "胡歌 六月的雨",
    "林俊杰 醉赤壁",
    "郁可唯 时间煮雨",
    "田馥甄 小幸运",
    "Celine Dion My Heart Will Go On",
    "Ramin Djawadi Light of the Seven",
    "Joe Hisaishi One Summer's Day",
    "周杰伦 不能说的秘密",
    "张碧晨 凉凉",
    "Adele Skyfall",
)


_DSD_MASTER_SEEDS: tuple[str, ...] = (
    "闫学敏 鼓诗",
    "吕思清 梁祝",
    "Dire Straits Brothers in Arms",
    "Eva Cassidy Fields of Gold",
    "Nils Lofgren Keith Don't Go",
    "Patricia Barber Cafe Blue",
    "Diana Krall Temptation",
    "坂本龙一 Energy Flow",
    "马友友 巴赫无伴奏大提琴组曲",
    "张学友 饿狼传说",
    "陈果 偏偏喜欢你",
    "区瑞强 渔舟唱晚",
)

_CLASSICAL_SEEDS: tuple[str, ...] = (
    "Karajan Beethoven Symphony No. 9",
    "Vivaldi Four Seasons Spring",
    "Dvorak Symphony No. 9 New World",
    "Tchaikovsky Swan Lake",
    "Mahler Symphony No. 5 Adagietto",
    "Mozart Requiem Lacrimosa",
    "Rachmaninoff Piano Concerto No. 2",
    "Debussy Clair de Lune",
    "Bach Air on the G String",
    "Elgar Cello Concerto",
    "Ravel Bolero",
    "Holst The Planets Jupiter",
)

_CHAMBER_PIANO_SEEDS: tuple[str, ...] = (
    "Glenn Gould Goldberg Variations",
    "Chopin Nocturne Op. 9 No. 2",
    "Erik Satie Gymnopédie No. 1",
    "Ludovico Einaudi Nuvole Bianche",
    "Yiruma River Flows in You",
    "Yo-Yo Ma Cello Suite No. 1",
    "Keith Jarrett The Köln Concert",
    "Lang Lang Liebestraum",
    "Max Richter Written on the Sky",
    "久石让 菊次郎的夏天",
)

_JAZZ_SEEDS: tuple[str, ...] = (
    "Miles Davis So What",
    "Bill Evans Waltz for Debby",
    "Dave Brubeck Take Five",
    "John Coltrane Blue Train",
    "Chet Baker Almost Blue",
    "Stan Getz The Girl from Ipanema",
    "Diana Krall Fly Me to the Moon",
    "Norah Jones Come Away With Me",
    "Herbie Hancock Cantaloupe Island",
    "Art Blakey Moanin'",
    "Ella Fitzgerald Summertime",
    "Nina Simone My Baby Just Cares for Me",
)

_BLUES_SOUL_SEEDS: tuple[str, ...] = (
    "B.B. King The Thrill Is Gone",
    "Stevie Ray Vaughan Tin Pan Alley",
    "Nina Simone Feeling Good",
    "Ray Charles Georgia on My Mind",
    "Gary Moore Still Got the Blues",
    "Eric Clapton Tears in Heaven",
    "Amy Winehouse Back to Black",
    "Alicia Keys Fallin'",
    "Aretha Franklin Respect",
    "Bill Withers Ain't No Sunshine",
)

_FOLK_SEEDS: tuple[str, ...] = (
    "赵雷 成都",
    "朴树 平凡之路",
    "陈粒 奇妙能力歌",
    "房东的猫 云烟成雨",
    "老狼 同桌的你",
    "许巍 曾经的你",
    "李健 贝加尔湖畔",
    "Simon & Garfunkel The Sound of Silence",
    "Bob Dylan Blowin' in the Wind",
    "Fleet Foxes White Winter Hymnal",
    "Damien Rice The Blower's Daughter",
    "万晓利 狐狸",
)

_ROCK_SEEDS: tuple[str, ...] = (
    "Pink Floyd Wish You Were Here",
    "Queen Bohemian Rhapsody",
    "Nirvana Smells Like Teen Spirit",
    "Radiohead Creep",
    "Led Zeppelin Stairway to Heaven",
    "Guns N' Roses Sweet Child O' Mine",
    "万能青年旅店 杀死那个石家庄人",
    "窦唯 黑梦",
    "唐朝 梦回唐朝",
    "U2 With or Without You",
    "Oasis Wonderwall",
    "Coldplay Fix You",
)

_CITY_POP_SEEDS: tuple[str, ...] = (
    "竹内玛莉亚 Plastic Love",
    "山下达郎 Ride on Time",
    "松原美纪 Stay With Me",
    "杏里 Remember Summer Days",
    "大贯妙子 4:00A.M.",
    "泰叶 Flyday Chinatown",
    "角松敏生 After 5 Crash",
    "菊池桃子 Night Cruising",
    "大桥纯子 Telephone Number",
    "杉山清贵 Summer Suspicion",
)

_SYNTHWAVE_SEEDS: tuple[str, ...] = (
    "Kavinsky Nightcall",
    "The Midnight Sunset",
    "Gunship Tech Noir",
    "FM-84 Running in the Night",
    "Timecop1983 On the Run",
    "M83 Midnight City",
    "Daft Punk Veridis Quo",
    "Carpenter Brut Turbo Killer",
    "Perturbator Future Club",
    "Chromatics Shadow",
)

_AMBIENT_LOFI_SEEDS: tuple[str, ...] = (
    "Brian Eno An Ending Ascent",
    "Nujabes Aruarian Dance",
    "Max Richter On the Nature of Daylight",
    "Ólafur Arnalds Near Light",
    "Nils Frahm Says",
    "Ryuichi Sakamoto Aqua",
    "Sigur Rós Hoppípolla",
    "班得瑞 雪之梦",
    "Jinsang Affection",
    "Hammock Turning Into Water",
)

_GUOFENG_SEEDS: tuple[str, ...] = (
    "林海 琵琶语",
    "巫娜 禅茶一味",
    "霍尊 卷珠帘",
    "银临 锦鲤抄",
    "河图 倾尽天下",
    "谭盾 卧虎藏龙",
    "邓伟标 空山鸟语",
    "董贞 繁花",
    "许嵩 庐州月",
    "双笙 故梦",
)


_CURATED_CARDS: tuple[FreePlaylistCard, ...] = (
    # --- 12 QQ Music Official Toplists (cover_url="" -> live square top-track HD artwork & quad mosaic) ---
    FreePlaylistCard(
        card_id="qq-hot-top",
        source="qq",
        title="QQ音乐热歌榜",
        subtitle="QQ音乐官方实时热歌 · 全网人气单曲",
        category="hot",
        cover_url="",
        badge="官方热歌榜",
        seed_query="周杰伦 晴天",
        qq_top_id=26,
        seed_queries=_MANDOPOP_SEEDS[:16],
        genre_id="hot_charts",
    ),
    FreePlaylistCard(
        card_id="qq-new-releases",
        source="qq",
        title="QQ音乐新歌榜",
        subtitle="官方每日新歌速递 · FLAC 无损直出",
        category="new",
        cover_url="",
        badge="官方新歌榜",
        seed_query="周深 小美满",
        qq_top_id=27,
        genre_id="new_releases",
    ),
    FreePlaylistCard(
        card_id="qq-soaring-top",
        source="qq",
        title="QQ音乐飙升榜",
        subtitle="24小时热度飙升最快的流行单曲",
        category="hot",
        cover_url="",
        badge="流行飙升榜",
        seed_query="邓紫棋 光年之外",
        qq_top_id=4,
        genre_id="hot_charts",
    ),
    FreePlaylistCard(
        card_id="qq-hk-tw-top",
        source="qq",
        title="港台地区榜",
        subtitle="QQ音乐官方港台热播单曲风向标",
        category="mandopop",
        cover_url="",
        badge="港台官方榜",
        seed_query="陈奕迅 富士山下",
        qq_top_id=59,
        genre_id="cantopop",
    ),
    FreePlaylistCard(
        card_id="qq-mainland-top",
        source="qq",
        title="内地巅峰榜",
        subtitle="内地华语实力唱将与热播金曲",
        category="mandopop",
        cover_url="",
        badge="内地官方榜",
        seed_query="毛不易 消愁",
        qq_top_id=5,
        genre_id="mandopop",
    ),
    FreePlaylistCard(
        card_id="qq-global-pop",
        source="qq",
        title="欧美流行榜",
        subtitle="Billboard / 全球欧美热门单曲官方榜",
        category="pop",
        cover_url="",
        badge="欧美官方榜",
        seed_query="The Weeknd Blinding Lights",
        qq_top_id=3,
        genre_id="pop_global",
    ),
    FreePlaylistCard(
        card_id="qq-jpop-top",
        source="qq",
        title="日本 Oricon/J-Pop 榜",
        subtitle="日系流行与人气单曲实时榜单",
        category="pop",
        cover_url="",
        badge="日系官方榜",
        seed_query="米津玄师 Lemon",
        qq_top_id=17,
        genre_id="jpop",
    ),
    FreePlaylistCard(
        card_id="qq-kpop-top",
        source="qq",
        title="韩国 K-Pop 榜",
        subtitle="韩流热单与人气团体官方榜单",
        category="pop",
        cover_url="",
        badge="韩流官方榜",
        seed_query="IU Blueming",
        qq_top_id=16,
        genre_id="kpop",
    ),
    FreePlaylistCard(
        card_id="qq-film-ost",
        source="qq",
        title="高分影视原声 OST",
        subtitle="QQ音乐影视金曲官方榜 · 热门电影剧集原声",
        category="ost",
        cover_url="",
        badge="影视金曲榜",
        seed_query="Hans Zimmer Time",
        qq_top_id=29,
        seed_queries=_OST_SEEDS,
        genre_id="ost_score",
    ),
    FreePlaylistCard(
        card_id="qq-acg-anime",
        source="qq",
        title="动漫音乐 ACG 榜",
        subtitle="二次元燃曲、动画 OP/ED 官方热榜",
        category="acg",
        cover_url="",
        badge="ACG 官方榜",
        seed_query="YOASOBI Idol",
        qq_top_id=72,
        genre_id="acg_anime",
    ),
    FreePlaylistCard(
        card_id="qq-taiwan-top",
        source="qq",
        title="台湾地区榜",
        subtitle="QQ音乐官方台湾华语流行与独立单曲榜",
        category="mandopop",
        cover_url="",
        badge="台湾官方榜",
        seed_query="告五人 披星戴月的想你",
        qq_top_id=62,
        genre_id="mandopop",
    ),
    FreePlaylistCard(
        card_id="qq-edm-top",
        source="qq",
        title="电音热歌榜",
        subtitle="QQ音乐官方电子舞曲与节奏合成器热榜",
        category="pop",
        cover_url="",
        badge="电音官方榜",
        seed_query="Avicii Wake Me Up",
        qq_top_id=57,
        genre_id="electronic_edm",
    ),
    # --- 6 NetEase Official Toplists ---
    FreePlaylistCard(
        card_id="wy-soaring-top",
        source="wy",
        title="网易云飙升榜",
        subtitle="每日热度上升单曲",
        category="hot",
        cover_url="",
        badge="飙升榜",
        playlist_url="https://music.163.com/playlist?id=19723756",
        seed_query="林俊杰 修炼爱情",
        genre_id="hot_charts",
    ),
    FreePlaylistCard(
        card_id="wy-hot-top",
        source="wy",
        title="网易云热歌榜",
        subtitle="云村全站热播榜 · 实时更新",
        category="hot",
        cover_url="",
        badge="官方热榜",
        playlist_url="https://music.163.com/playlist?id=3778678",
        seed_query="陈奕迅 十年",
        genre_id="hot_charts",
    ),
    FreePlaylistCard(
        card_id="wy-new-top",
        source="wy",
        title="网易云新歌榜",
        subtitle="本周最新上架热门单曲精选",
        category="new",
        cover_url="",
        badge="新歌速递",
        playlist_url="https://music.163.com/playlist?id=3779629",
        seed_query="方大同 特别的人",
        genre_id="new_releases",
    ),
    FreePlaylistCard(
        card_id="wy-original-top",
        source="wy",
        title="网易云原创榜",
        subtitle="华语独立与原创音乐人宝藏佳作",
        category="new",
        cover_url="",
        badge="原创官方榜",
        playlist_url="https://music.163.com/playlist?id=2884035",
        seed_query="草东没有派对 大风吹",
        genre_id="indie_alt",
    ),
    FreePlaylistCard(
        card_id="wy-acg-top",
        source="wy",
        title="云音乐 ACG 音乐榜",
        subtitle="动画 OP/ED 与日系人气单曲",
        category="acg",
        cover_url="",
        badge="ACG 官方榜",
        playlist_url="https://music.163.com/playlist?id=71385702",
        seed_query="RADWIMPS Sparkle",
        genre_id="acg_anime",
    ),
    FreePlaylistCard(
        card_id="wy-guofeng-top",
        source="wy",
        title="国风古典热榜",
        subtitle="古风戏腔、民乐器乐与东方美学单曲",
        category="mandopop",
        cover_url="",
        badge="国风古典",
        playlist_url="https://music.163.com/playlist?id=5059642708",
        seed_query="霍尊 卷珠帘",
        genre_id="guofeng",
    ),
    # --- Curated Audiophile, Classical, Jazz & 24-Genre Multi-Seed Collections ---
    FreePlaylistCard(
        card_id="qq-audiophile-hires",
        source="qq",
        title="发烧试音 · 无损人声",
        subtitle="蔡琴 / 加州旅馆 / 王菲 / 赵鹏 · 20首经典试音母带",
        category="audiophile",
        cover_url="",
        badge="无损试音",
        seed_queries=_AUDIOPHILE_SEEDS,
        genre_id="audiophile_vocal",
    ),
    FreePlaylistCard(
        card_id="hifi-dsd-reference",
        source="qq",
        title="HiFi 试音 · 母带器乐与大动态",
        subtitle="鼓诗 / 梁祝 / Dire Straits / Eva Cassidy · 母带参考曲目",
        category="audiophile",
        cover_url="",
        badge="母带试音",
        seed_queries=_DSD_MASTER_SEEDS,
        genre_id="dsd_master",
    ),
    FreePlaylistCard(
        card_id="hifi-classical-symphony",
        source="qq",
        title="古典交响 · 爱乐名演集",
        subtitle="贝多芬 / 维瓦尔第 / 马勒 / 德沃夏克 · 交响名作选粹",
        category="audiophile",
        cover_url="",
        badge="古典交响",
        seed_queries=_CLASSICAL_SEEDS,
        genre_id="classical",
    ),
    FreePlaylistCard(
        card_id="hifi-chamber-piano",
        source="wy",
        title="室内乐与独奏钢琴 · 静谧声场",
        subtitle="古尔德 / 肖邦 / 萨蒂 / 马友友 · 器乐独奏与室内乐",
        category="audiophile",
        cover_url="",
        badge="钢琴室内乐",
        seed_queries=_CHAMBER_PIANO_SEEDS,
        genre_id="chamber_piano",
    ),
    FreePlaylistCard(
        card_id="hifi-jazz-midnight",
        source="qq",
        title="午夜爵士 · Blue Note 经典",
        subtitle="Miles Davis / Bill Evans / Chet Baker / Diana Krall",
        category="audiophile",
        cover_url="",
        badge="爵士经典",
        seed_queries=_JAZZ_SEEDS,
        genre_id="jazz",
    ),
    FreePlaylistCard(
        card_id="hifi-blues-soul",
        source="wy",
        title="蓝调与灵魂乐 · 质感嗓音",
        subtitle="B.B. King / Stevie Ray Vaughan / Nina Simone / Amy Winehouse",
        category="pop",
        cover_url="",
        badge="蓝调灵魂",
        seed_queries=_BLUES_SOUL_SEEDS,
        genre_id="blues_soul",
    ),
    FreePlaylistCard(
        card_id="qq-cantopop-nights",
        source="qq",
        title="港乐粤语 · 黄金年代",
        subtitle="Beyond / 张学友 / 张国荣 / 陈奕迅 · 经典原声合集",
        category="mandopop",
        cover_url="",
        badge="经典粤语",
        seed_queries=_CANTOPOP_SEEDS,
        genre_id="cantopop",
    ),
    FreePlaylistCard(
        card_id="qq-mandopop-classics",
        source="qq",
        title="华语金曲 · 十年经典",
        subtitle="周杰伦 / 林俊杰 / 陈奕迅 / 孙燕姿 · 高分金曲精选",
        category="mandopop",
        cover_url="",
        badge="华语金曲",
        seed_queries=_MANDOPOP_SEEDS,
        genre_id="mandopop",
    ),
    FreePlaylistCard(
        card_id="hifi-guofeng-instrumental",
        source="wy",
        title="国风器乐 · 古琴琵琶与东方意境",
        subtitle="林海 / 巫娜 / 谭盾 / 银临 · 传统民乐与新国风精选",
        category="mandopop",
        cover_url="",
        badge="国风民乐",
        seed_queries=_GUOFENG_SEEDS,
        genre_id="guofeng",
    ),
    FreePlaylistCard(
        card_id="hifi-folk-acoustic",
        source="wy",
        title="民谣原声 · 木吉他与叙事",
        subtitle="赵雷 / 朴树 / 许巍 / 李健 / Simon & Garfunkel",
        category="mandopop",
        cover_url="",
        badge="民谣原声",
        seed_queries=_FOLK_SEEDS,
        genre_id="folk",
    ),
    FreePlaylistCard(
        card_id="hifi-rock-anthems",
        source="qq",
        title="经典摇滚 · 录音室名作选",
        subtitle="Pink Floyd / Queen / Radiohead / 万能青年旅店",
        category="pop",
        cover_url="",
        badge="摇滚精选",
        seed_queries=_ROCK_SEEDS,
        genre_id="rock",
    ),
    FreePlaylistCard(
        card_id="hifi-city-pop",
        source="wy",
        title="City Pop · 东京霓虹都市流行",
        subtitle="竹内玛莉亚 / 山下达郎 / 松原美纪 / 杏里 · 80年代日系律动",
        category="pop",
        cover_url="",
        badge="City Pop",
        seed_queries=_CITY_POP_SEEDS,
        genre_id="city_pop",
    ),
    FreePlaylistCard(
        card_id="hifi-synthwave-retro",
        source="wy",
        title="Synthwave · 复古合成器夜航",
        subtitle="Kavinsky / The Midnight / Gunship / FM-84 / Daft Punk",
        category="pop",
        cover_url="",
        badge="Synthwave",
        seed_queries=_SYNTHWAVE_SEEDS,
        genre_id="synthwave",
    ),
    FreePlaylistCard(
        card_id="hifi-ambient-lofi",
        source="wy",
        title="氛围轻音乐 · 专注与舒缓",
        subtitle="Brian Eno / Nujabes / Max Richter / Nils Frahm / 坂本龙一",
        category="audiophile",
        cover_url="",
        badge="氛围轻音",
        seed_queries=_AMBIENT_LOFI_SEEDS,
        genre_id="ambient_lofi",
    ),
    FreePlaylistCard(
        card_id="wy-ost-memories",
        source="qq",
        title="银幕经典配乐集",
        subtitle="久石让 / 坂本龙一 / 汉斯·季默 / 华语高分电影原声",
        category="ost",
        cover_url="",
        badge="原声精选",
        seed_queries=_OST_SEEDS,
        genre_id="ost_score",
    ),
    # --- 3 Internet Archive Live Music Archive (FLAC 现场无损音乐会集) ---
    FreePlaylistCard(
        card_id="ia-lma-acoustic-jazz",
        source="ia_lma",
        title="IA 现场无损 · 爵士与不插电音乐会",
        subtitle="Internet Archive Live Music Archive · 授权现场 FLAC 母带",
        category="live_flac",
        cover_url="",
        badge="现场 FLAC 无损",
        seed_query="Acoustic Jazz Trio Live",
        genre_id="live_concert",
    ),
    FreePlaylistCard(
        card_id="ia-lma-classic-rock",
        source="ia_lma",
        title="IA 现场无损 · 传奇摇滚音乐会集",
        subtitle="Grateful Dead / Little Feat / 经典摇滚现场 16/24-bit FLAC",
        category="live_flac",
        cover_url="",
        badge="现场 FLAC 无损",
        seed_query="Grateful Dead Soundboard",
        genre_id="live_concert",
    ),
    FreePlaylistCard(
        card_id="ia-lma-string-bluegrass",
        source="ia_lma",
        title="IA 现场无损 · 器乐民谣与弦乐现场",
        subtitle="Live Music Archive (etree) 现场原声弦乐与器乐独奏",
        category="live_flac",
        cover_url="",
        badge="现场 FLAC 无损",
        seed_query="Bluegrass Acoustic String",
        genre_id="live_concert",
    ),
)


_CURATED_PODCASTS: tuple[FreePlaylistCard, ...] = (
    FreePlaylistCard(
        card_id="pod-kernelpanic",
        source="podcast",
        title="内核恐慌 Kernel Panic",
        subtitle="科技与程序员播客",
        category="podcast",
        cover_url="https://pan.icu/assets/icon@16x.png",
        badge="科技播客 · RSS",
        playlist_url="https://pan.icu/feed",
        rss_url="https://pan.icu/feed",
    ),
    FreePlaylistCard(
        card_id="pod-crazycapital",
        source="podcast",
        title="疯投圈",
        subtitle="投资人聊商业、科技、创业与行业深度观察",
        category="podcast",
        cover_url="https://crazy.capital/assets/icon-square-normal-dark-cn@4x.png",
        badge="商业科技 · RSS",
        playlist_url="https://crazy.capital/feed",
        rss_url="https://crazy.capital/feed",
    ),
    FreePlaylistCard(
        card_id="pod-storyfm",
        source="podcast",
        title="故事FM",
        subtitle="用你的声音，讲述你的故事 · 亲历者口述纪实",
        category="podcast",
        cover_url="https://media-one.wavpub.com/covers/1ebcbf5d-9dd2-4b69-b681-b54c22541cf2/977035cf6ab63b6e.png",
        badge="人文故事 · RSS",
        playlist_url="https://feeds.storyfm.cn/storyfm.xml",
        rss_url="https://feeds.storyfm.cn/storyfm.xml",
    ),
    FreePlaylistCard(
        card_id="pod-etw",
        source="podcast",
        title="声东击西",
        subtitle="跨越中美与全球视角的科技、文化与社会深度对话",
        category="podcast",
        cover_url="https://cdn.fireside.fm/file/fireside-images-2024/podcasts/images/8/8dd8a56f-9636-415a-8c00-f9ca6778e511/cover.jpg?v=4",
        badge="文化社会 · RSS",
        playlist_url="https://feeds.fireside.fm/shengdongjixi/rss",
        rss_url="https://feeds.fireside.fm/shengdongjixi/rss",
    ),
    FreePlaylistCard(
        card_id="pod-jjld",
        source="podcast",
        title="津津乐道",
        subtitle="科技、数码、历史与生活杂谈",
        category="podcast",
        cover_url="https://media-one.wavpub.com/covers/e398876c-8602-4786-a959-468fe32115e7/dacfbc36562d8443.png",
        badge="生活科技 · RSS",
        playlist_url="https://feeds.jjldbk.com/all.xml",
        rss_url="https://feeds.jjldbk.com/all.xml",
    ),
    FreePlaylistCard(
        card_id="pod-anywayfm",
        source="podcast",
        title="Anyway.FM 设计杂谈",
        subtitle="视觉设计、用户体验与互联网产品播客",
        category="podcast",
        badge="设计美学 · RSS",
        playlist_url="https://anyway.fm/rss.xml",
        rss_url="https://anyway.fm/rss.xml",
    ),
    FreePlaylistCard(
        card_id="pod-pythonhunter",
        source="podcast",
        title="捕蛇者说",
        subtitle="编程语言、开源架构与软件工程访谈",
        category="podcast",
        badge="开发工程 · RSS",
        playlist_url="https://pythonhunter.org/feed/audio.xml",
        rss_url="https://pythonhunter.org/feed/audio.xml",
    ),
    FreePlaylistCard(
        card_id="pod-teahour",
        source="podcast",
        title="Teahour",
        subtitle="程序员、创业者与技术社区深度对谈",
        category="podcast",
        badge="极客访谈 · RSS",
        playlist_url="https://feeds.fireside.fm/teahour/rss",
        rss_url="https://feeds.fireside.fm/teahour/rss",
    ),
    FreePlaylistCard(
        card_id="pod-bbc-global",
        source="podcast",
        title="BBC Global News Podcast",
        subtitle="每日两更全球热点新闻与深度现场报道",
        category="podcast",
        cover_url="https://ichef.bbci.co.uk/images/ic/3000x3000/p0pc2j9y.jpg",
        badge="全球新闻 · RSS",
        playlist_url="https://podcasts.files.bbci.co.uk/p02nq0gn.rss",
        rss_url="https://podcasts.files.bbci.co.uk/p02nq0gn.rss",
    ),
    FreePlaylistCard(
        card_id="pod-bbc-6min",
        source="podcast",
        title="BBC 6 Minute English",
        subtitle="6分钟地道英式英语精听 · 每日话题与词汇",
        category="podcast",
        cover_url="https://ichef.bbci.co.uk/images/ic/3000x3000/p0hxqkd0.jpg",
        badge="英语精听 · RSS",
        playlist_url="https://podcasts.files.bbci.co.uk/p02pc9tn.rss",
        rss_url="https://podcasts.files.bbci.co.uk/p02pc9tn.rss",
    ),
    FreePlaylistCard(
        card_id="pod-npr-planetmoney",
        source="podcast",
        title="NPR Planet Money",
        subtitle="用有趣的故事拆解全球经济与金融现象",
        category="podcast",
        cover_url="https://media.npr.org/assets/img/2022/10/24/pm_new_tile_2022_sq-e543deddd0a46a98be481b46e6a72efa6b52236f.jpg?s=1400&c=66&f=jpg",
        badge="经济百科 · RSS",
        playlist_url="https://feeds.npr.org/510289/podcast.xml",
        rss_url="https://feeds.npr.org/510289/podcast.xml",
    ),
    FreePlaylistCard(
        card_id="pod-freakonomics",
        source="podcast",
        title="Freakonomics Radio",
        subtitle="探索日常生活背后隐藏的经济学与行为科学逻辑",
        category="podcast",
        badge="行为经济 · RSS",
        playlist_url="https://feeds.simplecast.com/Y8lFbOT4",
        rss_url="https://feeds.simplecast.com/Y8lFbOT4",
    ),
)

_PODCAST_BACKUP_URLS: dict[str, tuple[str, ...]] = {
    "https://feeds.storyfm.cn/storyfm.xml": ("https://storyfm.cn/feed/episodes",),
    "https://storyfm.cn/feed/episodes": ("https://feeds.storyfm.cn/storyfm.xml",),
    "https://feeds.fireside.fm/shengdongjixi/rss": ("https://etw.fm/rss",),
    "https://etw.fm/rss": ("https://feeds.fireside.fm/shengdongjixi/rss",),
    "https://pythonhunter.org/feed/audio.xml": ("https://pythonhunter.org/episodes/feed.xml",),
    "https://pythonhunter.org/episodes/feed.xml": ("https://pythonhunter.org/feed/audio.xml",),
}


def featured_podcasts() -> list[FreePlaylistCard]:
    """Return curated real public RSS podcast cards with HD covers and playable feeds."""
    return list(_CURATED_PODCASTS)


def featured_live_music_archive() -> list[FreePlaylistCard]:
    """Return curated Internet Archive Live Music Archive (etree FLAC) concert collection cards."""
    return [card for card in _CURATED_CARDS if card.source == "ia_lma"]


def music_genre_taxonomy() -> tuple[tuple[str, str, str], ...]:
    """Return the 24-genre curated catalog taxonomy as ``(genre_id, zh_label, en_label)`` tuples."""
    return MUSIC_GENRE_TAXONOMY


def normalize_meting_server(source_or_server: str | None, *, default: str = "netease") -> str:
    """Map any source/server alias to an explicit Meting ``server`` token (never empty)."""
    raw = str(source_or_server or "").strip().lower()
    mapped = _METING_SERVER_MAP.get(raw)
    if mapped:
        return mapped
    return _METING_SERVER_MAP.get(default, "netease")


def build_meting_request_url(
    base_endpoint: str,
    *,
    server: str | None,
    req_type: str,
    item_id: str,
) -> str:
    """Build a Meting request URL guaranteed to include an explicit ``server=`` parameter."""
    clean_base = str(base_endpoint or "").strip()
    sep = "&" if "?" in clean_base else "?"
    explicit_server = normalize_meting_server(server, default="netease")
    params = {
        "server": explicit_server,
        "type": str(req_type or "search").strip(),
        "id": str(item_id or "").strip(),
    }
    return f"{clean_base}{sep}{urlencode(params)}"


def ensure_meting_server_param(url: str, *, default_server: str = "netease") -> str:
    """Ensure an existing Meting URL explicitly carries ``server=<netease|tencent|kuwo|kugou>``."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    current_srv = (qs.get("server") or [""])[0].strip().lower()
    if current_srv in ("netease", "tencent", "kuwo", "kugou"):
        return raw
    explicit_srv = normalize_meting_server(current_srv or default_server, default=default_server)
    ordered_pairs: list[tuple[str, str]] = [("server", explicit_srv)]
    for k, vals in qs.items():
        if k.lower() == "server":
            continue
        for v in vals:
            ordered_pairs.append((k, v))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(ordered_pairs), parsed.fragment))


def _node_key_from_endpoint(endpoint_or_host: str) -> str:
    raw = str(endpoint_or_host or "").strip().lower()
    if "://" in raw:
        return (urlsplit(raw).hostname or raw).lower().rstrip(".")
    return raw.rstrip(".")


def is_music_node_tripped(endpoint_or_host: str) -> bool:
    """Return True if a Meting / GDStudio / Haitangw node is currently circuit-broken."""
    return is_qing_node_tripped(_node_key_from_endpoint(endpoint_or_host))


def trip_music_node(endpoint_or_host: str, *, cooldown_s: float = _MUSIC_NODE_COOLDOWN_S) -> None:
    """Trip fast cooldown circuit breaker for an unhealthy (403/5xx/empty-shell) music node."""
    trip_qing_node(_node_key_from_endpoint(endpoint_or_host), cooldown_s=cooldown_s)


def reset_music_node_breakers() -> None:
    """Reset all music node cooldown circuit breakers (Qing/Haitangw/Meting/GDStudio)."""
    reset_qing_circuit_breakers()


def _is_empty_shell_payload(raw_bytes: bytes, *, expect_json_collection: bool = False) -> bool:
    """Detect <= 24-32 byte empty shells (such as injahow missing-server 24B empty/hint payloads)."""
    stripped = raw_bytes.strip()
    if not stripped:
        return True
    if len(stripped) <= _EMPTY_SHELL_MAX_BYTES:
        if stripped in (b"[]", b"{}", b"null", b'""'):
            return True
        try:
            parsed = json.loads(stripped.decode("utf-8", errors="replace"))
        except ValueError:
            return True
        if not parsed:
            return True
        if isinstance(parsed, dict) and ("error" in parsed or "msg" in parsed or "message" in parsed) and not parsed.get("url"):
            return True
    if expect_json_collection and stripped in (b"[]", b"{}"):
        return True
    return False


def _normalize(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return _SEPARATORS_RE.sub("", text)


def _strip_brackets_bounded(raw: str, *, preserve_distinct_parts: bool = False) -> str:
    cleaned = raw
    for _ in range(3):
        if preserve_distinct_parts:
            def _repl(match: re.Match[str]) -> str:
                inner = match.group(1)
                if _DISTINCT_PART_RE.search(inner):
                    return match.group(0)
                return " "

            nxt = _BRACKET_INNER_MATCH_RE.sub(_repl, cleaned)
        else:
            nxt = _BRACKET_SUFFIX_RE.sub(" ", cleaned)
        if nxt == cleaned:
            break
        cleaned = nxt
    return cleaned


def _compute_base_title(title: str) -> str:
    """Strip noise suffixes like (Live), (3D环绕版), (DJ版), (伴奏), 循环四遍, 翻唱, cover."""
    raw = unicodedata.normalize("NFKC", str(title or "")).strip()
    if not raw:
        return ""
    cleaned = _strip_brackets_bounded(raw, preserve_distinct_parts=False)
    cleaned = _TRAILING_NOISE_RE.sub("", cleaned)
    cleaned = _TRAILING_EDITION_MATCH_RE.sub("", cleaned)
    cleaned = _INLINE_NOISE_RE.sub(" ", cleaned)
    norm = _normalize(cleaned)
    return norm if norm else _normalize(raw)


def _contains_marker_token(haystack: str, marker: str) -> bool:
    if marker.isascii():
        with _ASCII_WORD_RE_CACHE_LOCK:
            pat = _ASCII_WORD_RE_CACHE.get(marker)
            if pat is not None:
                _ASCII_WORD_RE_CACHE.move_to_end(marker)
        if pat is None:
            pat = re.compile(rf"(?<![a-z0-9]){re.escape(marker)}(?![a-z0-9])", re.IGNORECASE)
            with _ASCII_WORD_RE_CACHE_LOCK:
                existing = _ASCII_WORD_RE_CACHE.get(marker)
                if existing is not None:
                    pat = existing
                    _ASCII_WORD_RE_CACHE.move_to_end(marker)
                else:
                    _ASCII_WORD_RE_CACHE[marker] = pat
                    _ASCII_WORD_RE_CACHE.move_to_end(marker)
                    while len(_ASCII_WORD_RE_CACHE) > _MAX_ASCII_WORD_RE_CACHE:
                        _ASCII_WORD_RE_CACHE.popitem(last=False)
        return bool(pat.search(haystack))
    return marker in haystack


def _has_any_marker(haystack: str, markers: tuple[str, ...], query_lower: str) -> bool:
    for m in markers:
        if m == "live":
            if _LIVE_ASCII_RE.search(haystack) and not _contains_marker_token(query_lower, "live"):
                return True
            continue
        if m == "cover":
            if _COVER_ASCII_RE.search(haystack) and not _contains_marker_token(query_lower, "cover"):
                return True
            continue
        if _contains_marker_token(haystack, m) and not _contains_marker_token(query_lower, m):
            return True
    return False


def _is_non_mergeable_variant(track: FreeMusicTrack) -> bool:
    """Guardrail: return True for covers, live recordings, remixes, DJ edits, instrumentals, or altered cuts."""
    title_cf = unicodedata.normalize("NFKC", str(track.title or "")).casefold()
    if (
        _LIVE_ASCII_RE.search(title_cf)
        or any(tok in title_cf for tok in _LIVE_CJK_TOKENS)
        or _COVER_ASCII_RE.search(title_cf)
        or any(tok in title_cf for tok in _COVER_CJK_TOKENS)
        or _VARIANT_OTHER_ASCII_RE.search(title_cf)
        or any(tok in title_cf for tok in _VARIANT_OTHER_CJK_TOKENS)
    ):
        return True
    album_cf = unicodedata.normalize("NFKC", str(track.album or "")).casefold()
    if album_cf and (
        any(tok in album_cf for tok in _ALBUM_VARIANT_CJK_TOKENS)
        or _LIVE_ASCII_RE.search(album_cf)
        or _COVER_ASCII_RE.search(album_cf)
    ):
        return True
    artist_cf = unicodedata.normalize("NFKC", str(track.artist or "")).casefold()
    if artist_cf and (
        any(tok in artist_cf for tok in _ARTIST_COVER_CJK_TOKENS)
        or _COVER_ASCII_RE.search(artist_cf)
    ):
        return True
    return False


def _normalize_match_title(title: str) -> str:
    """Normalize a studio song title for cross-platform matching without losing part/movement numbers."""
    raw = unicodedata.normalize("NFKC", str(title or "")).strip()
    if not raw:
        return ""
    cleaned = _strip_brackets_bounded(raw, preserve_distinct_parts=True)
    cleaned = _TRAILING_EDITION_MATCH_RE.sub("", cleaned)
    norm = _normalize(cleaned)
    return norm if norm else _normalize(raw)


def _normalize_artist_slots(artist: str) -> tuple[frozenset[str], ...]:
    """Split and normalize artist string into per-artist alias sets (handling separators, aliases, and 'The ')."""
    raw = unicodedata.normalize("NFKC", str(artist or "")).strip()
    if not raw:
        return ()
    slots: list[frozenset[str]] = []
    seen_slots: set[frozenset[str]] = set()
    for chunk in _ARTIST_SPLIT_MATCH_RE.split(raw):
        part = chunk.strip()
        if not part:
            continue
        aliases: set[str] = set()
        for inner in _BRACKET_INNER_MATCH_RE.findall(part):
            for sub in _ARTIST_SPLIT_MATCH_RE.split(inner):
                tok = _normalize(sub)
                if tok:
                    aliases.add(tok)
                stripped_the = _LEADING_THE_RE.sub("", sub.strip())
                tok_the = _normalize(stripped_the)
                if tok_the:
                    aliases.add(tok_the)
        main = _BRACKET_INNER_MATCH_RE.sub(" ", part).strip()
        main_tok = _normalize(main)
        if main_tok:
            aliases.add(main_tok)
        main_no_the = _normalize(_LEADING_THE_RE.sub("", main))
        if main_no_the:
            aliases.add(main_no_the)
        if aliases:
            slot = frozenset(aliases)
            if slot not in seen_slots:
                seen_slots.add(slot)
                slots.append(slot)
    return tuple(slots)


def _artists_match_for_cross_platform(
    slots_a: tuple[frozenset[str], ...],
    slots_b: tuple[frozenset[str], ...],
) -> bool:
    """Return True when two normalized artist-slot tuples match 1-to-1 regardless of order."""
    if not slots_a or not slots_b or len(slots_a) != len(slots_b):
        return False
    n = len(slots_a)
    if n == 1:
        return bool(slots_a[0] & slots_b[0])
    used = [False] * n

    def _bt(idx: int) -> bool:
        if idx == n:
            return True
        sa = slots_a[idx]
        for j in range(n):
            if not used[j] and (sa & slots_b[j]):
                used[j] = True
                if _bt(idx + 1):
                    return True
                used[j] = False
        return False

    return _bt(0)


def _strip_track_candidates(track: FreeMusicTrack) -> FreeMusicTrack:
    return replace(track, candidate_tracks=()) if track.candidate_tracks else track


def _hint_is_lossless(quality_hint: str) -> bool:
    low = str(quality_hint or "").strip().lower()
    return any(tok in low for tok in ("flac", "hi-res", "hires", "dsd", "master", "wav", "无损", "母带"))


def attach_cross_platform_candidates(
    tracks: list[FreeMusicTrack] | tuple[FreeMusicTrack, ...],
    *,
    duration_tolerance_s: int = CROSS_PLATFORM_DURATION_TOLERANCE_S,
) -> list[FreeMusicTrack]:
    """Attach normalized cross-platform same-song candidates without erasing per-platform rows.

    Matches studio tracks across QQ / NetEase / Kugou / Kuwo / Migu by normalized
    ``artist + title + duration±3s``. Preserves every input row and its order so
    platform filter pills keep all per-platform rows intact, while linking leaf
    cross-platform candidate copies (``candidate_tracks``) in deterministic failover
    order (lossless-capable first, then QQ -> NetEase -> Kuwo -> Kugou -> Migu).
    """
    items = [t for t in (tracks or ()) if isinstance(t, FreeMusicTrack)]
    if not items:
        return []

    tol = max(0, int(duration_tolerance_s))
    n = len(items)
    srcs: list[str] = [""] * n
    eligible: list[bool] = [False] * n
    core_titles: list[str] = [""] * n
    artist_slots_list: list[tuple[frozenset[str], ...]] = [()] * n
    leaves: list[FreeMusicTrack] = [_strip_track_candidates(tr) for tr in items]
    buckets: dict[str, list[int]] = {}

    for i, tr in enumerate(items):
        src = _normalize_source(tr.source)
        srcs[i] = src
        if src not in _CROSS_PLATFORM_SOURCE_SET or is_synthetic_track_id(src, tr.rid):
            continue
        if _is_non_mergeable_variant(tr):
            continue
        ct = _normalize_match_title(tr.title)
        slots = _normalize_artist_slots(tr.artist) if ct else ()
        if not ct or not slots:
            continue
        eligible[i] = True
        core_titles[i] = ct
        artist_slots_list[i] = slots
        buckets.setdefault(ct, []).append(i)

    out: list[FreeMusicTrack] = []
    for i, tr in enumerate(items):
        if not eligible[i]:
            out.append(tr)
            continue

        src = srcs[i]
        slots = artist_slots_list[i]
        dur_a = int(tr.duration_s or 0)
        best_by_source: dict[str, tuple[tuple[int, int, int, int], FreeMusicTrack]] = {}

        for j in buckets.get(core_titles[i], ()):
            if j == i:
                continue
            other = items[j]
            other_src = srcs[j]
            if other_src == src or other.track_id == tr.track_id:
                continue
            if not _artists_match_for_cross_platform(slots, artist_slots_list[j]):
                continue
            dur_b = int(other.duration_s or 0)
            if dur_a > 0 and dur_b > 0 and abs(dur_a - dur_b) > tol:
                continue
            dur_diff = abs(dur_a - dur_b) if (dur_a > 0 and dur_b > 0) else (tol + 1)
            lossless_pref = 0 if _hint_is_lossless(other.quality_hint) else 1
            meta_neg = -(int(bool(other.cover_url)) + int(bool(other.album)) + int(dur_b > 0))
            intra_key = (lossless_pref, dur_diff, meta_neg, j)
            prev = best_by_source.get(other_src)
            if prev is None or intra_key < prev[0]:
                best_by_source[other_src] = (intra_key, leaves[j])

        # Preserve any valid pre-attached cross-platform candidates for sources not already matched
        for existing_idx, existing_cand in enumerate(getattr(tr, "candidate_tracks", ()) or ()):
            if not isinstance(existing_cand, FreeMusicTrack):
                continue
            c_src = _normalize_source(existing_cand.source)
            if (
                c_src not in _CROSS_PLATFORM_SOURCE_SET
                or c_src == src
                or c_src in best_by_source
                or existing_cand.track_id == tr.track_id
                or is_synthetic_track_id(c_src, existing_cand.rid)
                or _is_non_mergeable_variant(existing_cand)
            ):
                continue
            dur_b = int(existing_cand.duration_s or 0)
            if dur_a > 0 and dur_b > 0 and abs(dur_a - dur_b) > tol:
                continue
            dur_diff = abs(dur_a - dur_b) if (dur_a > 0 and dur_b > 0) else (tol + 1)
            lossless_pref = 0 if _hint_is_lossless(existing_cand.quality_hint) else 1
            meta_neg = -(int(bool(existing_cand.cover_url)) + int(bool(existing_cand.album)) + int(dur_b > 0))
            best_by_source[c_src] = (
                (lossless_pref, dur_diff, meta_neg, n + existing_idx),
                _strip_track_candidates(existing_cand),
            )

        ordered_cands = tuple(
            cand
            for _src, (_key, cand) in sorted(
                best_by_source.items(),
                key=lambda kv: (
                    kv[1][0][0],  # lossless-capable hint first
                    _SOURCE_RANK.get(kv[0], 99),  # canonical platform failover order qq->wy->kw->kg->mg
                    kv[1][0][1],  # closer duration
                    kv[1][0][2],  # richer metadata
                    kv[1][0][3],  # original index tiebreaker
                ),
            )
        )
        if ordered_cands != tr.candidate_tracks:
            out.append(replace(tr, candidate_tracks=ordered_cands))
        else:
            out.append(tr)

    return out


def iter_candidate_tracks(track: FreeMusicTrack) -> tuple[FreeMusicTrack, ...]:
    """Return ``(track, *attached_cross_platform_candidates)`` deduplicated for failover iteration."""
    if not isinstance(track, FreeMusicTrack):
        return ()
    out: list[FreeMusicTrack] = [track]
    seen_ids: set[str] = {track.track_id}
    seen_pairs: set[tuple[str, str]] = {
        (_normalize_source(track.source), str(track.rid or "").strip())
    }
    for cand in getattr(track, "candidate_tracks", ()) or ():
        if not isinstance(cand, FreeMusicTrack):
            continue
        c_src = _normalize_source(cand.source)
        c_rid = str(cand.rid or "").strip()
        if not c_rid or is_synthetic_track_id(c_src, c_rid):
            continue
        if cand.track_id in seen_ids or (c_src, c_rid) in seen_pairs:
            continue
        seen_ids.add(cand.track_id)
        seen_pairs.add((c_src, c_rid))
        out.append(cand)
    return tuple(out)


def deduplicate_and_rank_tracks(
    tracks: list[FreeMusicTrack] | tuple[FreeMusicTrack, ...],
    *,
    query: str = "",
    strict_unique_title: bool = False,
    attach_candidates: bool | None = None,
) -> list[FreeMusicTrack]:
    """Anti-spam and original-artist deduplication / ranking engine.

    - Strips noise suffixes ((Live), (3D环绕版), (DJ版), (伴奏), 循环四遍, 翻唱, cover) to compute `base_title`.
    - Filters hard spam markers (循环, 百遍, 功放音箱, 车载, 试听：, 不出名, 伴奏, 铃声) unless requested in `query`.
    - When `strict_unique_title=True` (playlists/charts): allows at most 1 track per normalized `base_title`.
    - When `strict_unique_title=False` (search): ranks official original-artist/album studio versions first,
      deduplicates same-platform `(source, base_title, artist)` rows while preserving per-platform rows
      across QQ/NetEase/Kugou/Kuwo/Migu for platform filter pills, caps distinct cover artists per title
      at max 2, and attaches normalized cross-platform `candidate_tracks`.
    """
    items = [t for t in (tracks or ()) if isinstance(t, FreeMusicTrack)]
    if not items:
        return []

    query_raw = unicodedata.normalize("NFKC", str(query or "")).strip()
    query_lower = query_raw.casefold()
    query_tokens = [_normalize(tok) for tok in re.split(r"[\s/,、&+]+", query_raw) if len(_normalize(tok)) >= 1]

    # Step 1: Filter hard spam (unless explicitly requested in query).
    non_spam: list[tuple[int, FreeMusicTrack]] = []
    spam_fallback: list[tuple[int, FreeMusicTrack]] = []
    for idx, tr in enumerate(items):
        haystack = unicodedata.normalize("NFKC", f"{tr.title} {tr.artist} {tr.album}").casefold()
        if _has_any_marker(haystack, _HARD_SPAM_MARKERS, query_lower):
            spam_fallback.append((idx, tr))
        else:
            non_spam.append((idx, tr))

    working = non_spam if non_spam else spam_fallback

    # Precompute normalized keys & scores once per track (eliminates duplicate NFKC/regex passes).
    scored: list[tuple[tuple[float, int], int, FreeMusicTrack, str, str]] = []
    for idx, tr in working:
        title_cf = unicodedata.normalize("NFKC", tr.title).casefold()
        artist_cf = unicodedata.normalize("NFKC", tr.artist).casefold()
        full_cf = f"{title_cf} {artist_cf}"
        base = _compute_base_title(tr.title)
        norm_title = _normalize(tr.title)
        norm_artist = _normalize(tr.artist)
        norm_album = _normalize(tr.album or "")

        score = 0.0
        # Studio purity bonus (penalize Live / Cover / DJ / 3D / Remix unless requested)
        if not _has_any_marker(full_cf, _SOFT_VARIANT_MARKERS, query_lower):
            score += 30.0
        else:
            score -= 15.0

        # Penalize titles with excessive parenthetical clutter
        if _BRACKET_SUFFIX_RE.search(tr.title):
            score -= 4.0

        # Query alignment bonus (original artist + exact title + exact official album match)
        if query_tokens:
            artist_hits = sum(1 for tok in query_tokens if tok and norm_artist and (tok in norm_artist or norm_artist in tok))
            title_hits = sum(1 for tok in query_tokens if tok and base and (tok == base or tok in base or base in tok))
            album_hits = sum(1 for tok in query_tokens if tok and norm_album and (tok in norm_album or norm_album in tok))
            if artist_hits:
                score += 52.0 + min(artist_hits, 3) * 4.0
            if title_hits:
                score += 20.0
            if album_hits:
                score += 14.0 + min(album_hits, 3) * 3.0
            # A query token exactly equal to the album name (e.g. 范特西 vs 依然范特西)
            # marks the official album release; rank its studio tracks above covers/junk.
            if norm_album and any(tok == norm_album for tok in query_tokens):
                score += 30.0
            if base and base == norm_title and title_hits:
                score += 6.0

        # Metadata quality
        if tr.cover_url:
            score += 6.0
        if tr.duration_s >= 90:
            score += 4.0
        elif 0 < tr.duration_s < 45:
            score -= 12.0  # Likely ringtone/preview snippet
        if tr.album:
            score += 3.0

        # Source priority tiebreaker (QQ > WY > KW > KG > MG)
        score += (5 - _SOURCE_RANK.get(tr.source, 5)) * 1.5
        scored.append(((score, -idx), idx, tr, base, norm_artist))

    # Chart preservation mode: strict_unique_title=True with no search query preserves chart order
    # while selecting the cleanest version per base_title.
    if strict_unique_title and not query_raw:
        best_by_base: dict[str, tuple[int, tuple[float, int], FreeMusicTrack]] = {}
        seen_ids: set[str] = set()
        for sc, idx, tr, base, _norm_artist in scored:
            if tr.track_id in seen_ids:
                continue
            seen_ids.add(tr.track_id)
            key = base or tr.track_id
            prev = best_by_base.get(key)
            if prev is None:
                best_by_base[key] = (idx, sc, tr)
            else:
                first_idx, prev_sc, _ = prev
                if sc[0] > prev_sc[0]:
                    best_by_base[key] = (first_idx, sc, tr)
        ordered = sorted(best_by_base.values(), key=lambda item: item[0])
        res = [item[2] for item in ordered]
        return attach_cross_platform_candidates(res) if attach_candidates is True else res

    # Ranked mode (search or query-backed selection)
    scored.sort(key=lambda item: item[0], reverse=True)
    result: list[FreeMusicTrack] = []
    seen_ids: set[str] = set()
    if strict_unique_title:
        seen_pairs: set[tuple[str, str]] = set()
        title_counts: dict[str, int] = {}
        for _sc, _idx, tr, base, norm_artist in scored:
            if tr.track_id in seen_ids:
                continue
            pair = (base, norm_artist)
            if base and pair in seen_pairs:
                continue
            if base and title_counts.get(base, 0) >= 1:
                continue
            seen_ids.add(tr.track_id)
            if base:
                seen_pairs.add(pair)
                title_counts[base] = title_counts.get(base, 0) + 1
            result.append(tr)
    else:
        seen_source_pairs: set[tuple[str, str, str]] = set()
        title_artists: dict[str, set[str]] = {}
        max_artists_per_title = 2
        for _sc, _idx, tr, base, norm_artist in scored:
            if tr.track_id in seen_ids:
                continue
            norm_src = _normalize_source(tr.source)
            src_pair = (norm_src, base, norm_artist)
            if base and src_pair in seen_source_pairs:
                continue
            if base:
                artist_key = norm_artist or tr.track_id
                artists_seen = title_artists.get(base)
                if artists_seen is not None and artist_key not in artists_seen and len(artists_seen) >= max_artists_per_title:
                    continue
                if artists_seen is None:
                    title_artists[base] = {artist_key}
                else:
                    artists_seen.add(artist_key)
                seen_source_pairs.add(src_pair)
            seen_ids.add(tr.track_id)
            result.append(tr)

    do_attach = (not strict_unique_title) if attach_candidates is None else bool(attach_candidates)
    return attach_cross_platform_candidates(result) if do_attach else result


def _is_cancelled(stop) -> bool:
    return bool(callable(stop) and stop())


def _load_live_clusters_module():
    mod_name = "cozone.core.music_live_clusters"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    try:
        return importlib.import_module(mod_name)
    except Exception:
        return None


def _load_ytdlp_fallback_module():
    mod_name = "cozone.core.music_ytdlp_fallback"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    try:
        return importlib.import_module(mod_name)
    except Exception:
        return None


def _get_min_full_track_bytes() -> int:
    mod = _load_live_clusters_module()
    if mod is not None:
        val = getattr(mod, "MIN_FULL_TRACK_BYTES", None)
        if isinstance(val, int) and val > 0:
            return val
    return MIN_FULL_TRACK_BYTES


def is_trial_or_invalid_stream_url(url: str) -> bool:
    """Return True for empty, malformed, /404, or QQ RS02 18s trial stream URLs."""
    return _router_is_trial_or_invalid_url(url)


def is_synthetic_track_id(source: str, rid: str) -> bool:
    """Return True when (source, rid) is a synthetic seed/radio/recommender/ia_hires ID."""
    src = _normalize_source(source)
    clean_rid = str(rid or "").strip()
    if not clean_rid:
        return True
    if clean_rid.lower().startswith(_SYNTHETIC_RID_PREFIXES):
        return True
    if src in _SYNTHETIC_SOURCES:
        return True
    return False


def _is_real_ia_identifier(rid: str) -> bool:
    clean_rid = str(rid or "").strip()
    if not clean_rid:
        return False
    low = clean_rid.lower()
    if low.startswith(("http://", "https://")) or low.startswith(_SYNTHETIC_RID_PREFIXES):
        return False
    return bool(_IA_IDENTIFIER_RE.fullmatch(clean_rid))


def _min_bytes_for_track(track: FreeMusicTrack | None) -> int:
    base_min = _get_min_full_track_bytes()
    if track is not None:
        dur = int(getattr(track, "duration_s", 0) or 0)
        if 0 < dur < _SHORT_TRACK_DURATION_LIMIT_S:
            return max(_SHORT_TRACK_MIN_BYTES, min(base_min, dur * 8_000))
    return base_min


def _coerce_headers(raw_headers: object) -> dict[str, str]:
    if not raw_headers:
        return {}
    if isinstance(raw_headers, dict):
        return {str(k): str(v) for k, v in raw_headers.items() if k is not None and v is not None}
    try:
        return {str(k): str(v) for k, v in raw_headers}  # type: ignore[union-attr]
    except Exception:
        return {}


def _detect_audio_magic(prefix: bytes) -> str:
    if not prefix or len(prefix) < 4:
        return ""
    stripped = prefix.lstrip()
    if stripped.startswith((b"<html", b"<!doc", b"<!DOC", b"<HTML", b"<head", b"<?xml", b"{", b"[")):
        return ""
    if prefix.startswith(b"fLaC"):
        return "flac"
    if prefix.startswith(b"ID3"):
        return "mp3"
    if prefix[0] == 0xFF and (prefix[1] & 0xE0) == 0xE0:
        return "mp3"
    if len(prefix) >= 12 and prefix[4:8] == b"ftyp":
        return "m4a"
    if prefix.startswith(b"OggS"):
        return "ogg"
    if prefix.startswith(b"RIFF"):
        return "wav"
    if prefix.startswith(b"FORM"):
        return "aiff"
    if prefix.startswith(b"DSD "):
        return "dsf"
    if prefix.startswith(b"FRM8"):
        return "dff"
    if prefix.startswith(b"wvpk"):
        return "wv"
    if prefix.startswith(b"MAC "):
        return "ape"
    if prefix.startswith(b"\x1a\x45\xdf\xa3"):
        return "opus"
    return ""


def _extract_gateway_http_status(exc: BaseException | None) -> int | None:
    if exc is None:
        return None
    for attr in ("code", "status", "status_code"):
        val = getattr(exc, attr, None)
        if type(val) is int and 100 <= val <= 599:
            return val
    resp = getattr(exc, "response", None)
    if resp is not None:
        val = getattr(resp, "status_code", None) or getattr(resp, "status", None)
        if type(val) is int and 100 <= val <= 599:
            return val
    msg = str(exc or "").strip()
    if msg.isdigit() and len(msg) == 3:
        code = int(msg)
        if 100 <= code <= 599:
            return code
    m = _GATEWAY_STATUS_RE.search(msg)
    if m:
        return int(m.group(1))
    return None


def _is_gateway_circuit_trip_status(status: int | None) -> bool:
    if type(status) is not int:
        return False
    return status in (401, 403, 407) or (500 <= status < 600)


def build_music_hub_session(*, proxy: str | None = None, user_agent: str = _UA) -> requests.Session:
    """Create a strict-TLS keep-alive :class:`requests.Session` with 96-slot HTTPAdapter pools."""
    session = requests.Session()
    session.trust_env = False
    session.verify = True
    session.headers.update({
        "User-Agent": user_agent or _UA,
        "Connection": "keep-alive",
    })
    http_adapter = HTTPAdapter(
        pool_connections=MUSIC_HTTP_POOL_CONNECTIONS,
        pool_maxsize=MUSIC_HTTP_POOL_MAXSIZE,
    )
    https_adapter = HTTPAdapter(
        pool_connections=MUSIC_HTTP_POOL_CONNECTIONS,
        pool_maxsize=MUSIC_HTTP_POOL_MAXSIZE,
    )
    session.mount("http://", http_adapter)
    session.mount("https://", https_adapter)
    clean_proxy = str(proxy or "").strip()
    if clean_proxy:
        session.proxies = {"http": clean_proxy, "https": clean_proxy}
    return session


def get_music_hub_session(proxy: str | None = None) -> requests.Session:
    """Return a shared, thread-safe keep-alive :class:`requests.Session` (pool=96, bounded max=8) keyed by proxy."""
    key = str(proxy or "").strip()
    evicted: list[requests.Session] = []
    with _HUB_SESSION_LOCK:
        sess = _HUB_SHARED_SESSIONS.get(key)
        if sess is not None:
            _HUB_SHARED_SESSIONS.move_to_end(key)
            return sess
        sess = build_music_hub_session(proxy=key or None)
        _HUB_SHARED_SESSIONS[key] = sess
        _HUB_SHARED_SESSIONS.move_to_end(key)
        while len(_HUB_SHARED_SESSIONS) > _MAX_HUB_SHARED_SESSIONS:
            _old_key, old_sess = _HUB_SHARED_SESSIONS.popitem(last=False)
            evicted.append(old_sess)
    for old_sess in evicted:
        with suppress(Exception):
            old_sess.close()
    return sess


def close_music_hub_sessions() -> int:
    """Close and drain all shared FreeMusicHub keep-alive sessions."""
    with _HUB_SESSION_LOCK:
        sessions = list(_HUB_SHARED_SESSIONS.values())
        _HUB_SHARED_SESSIONS.clear()
    for sess in sessions:
        with suppress(Exception):
            sess.close()
    return len(sessions)


atexit.register(close_music_hub_sessions)


def _is_gateway_timeout_exc(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    if isinstance(exc, (TimeoutError, socket.timeout, requests.exceptions.Timeout)):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return True
    low = str(exc or "").lower()
    return any(tok in low for tok in ("timed out", "timeout", "网关请求超时", "超过总时限"))


def _should_trip_gateway_host_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    if _is_gateway_timeout_exc(exc):
        return True
    if _is_gateway_circuit_trip_status(_extract_gateway_http_status(exc)):
        return True
    return False


def _probe_audio_url_fallback(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    min_bytes: int = MIN_FULL_TRACK_BYTES,
    timeout: float = 2.5,
    session: requests.Session | None = None,
) -> tuple[bool, dict[str, object]]:
    """Pooled HTTP ``Range: bytes=0-63`` audio verifier with targeted ``*.sycdn.kuwo.cn`` SAN guard."""
    if is_trial_or_invalid_stream_url(url) or not _is_valid_extra_resolver_url(url):
        return False, {"total_bytes": 0, "codec": "", "content_type": "", "status": 0}
    allow_loopback = not _is_valid_stream_url(url)
    req_headers: dict[str, str] = {"User-Agent": _UA, "Range": "bytes=0-63"}
    if headers:
        for k, v in headers.items():
            if k and v is not None:
                req_headers[str(k)] = str(v)

    def _validate_target(target_url: str) -> bool:
        if is_trial_or_invalid_stream_url(target_url):
            return False
        return _is_valid_extra_resolver_url(target_url) if allow_loopback else _is_valid_stream_url(target_url)

    use_legacy_opener = session is None and urllib.request.build_opener is not _DEFAULT_BUILD_OPENER
    current_url = url.strip()
    kuwo_san_retried: set[str] = set()
    used_kuwo_san_fallback = False

    if use_legacy_opener:
        handlers: list = []
        if proxy and not allow_loopback:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        opener = urllib.request.build_opener(*handlers)
        for _attempt in range(2):
            if not _validate_target(current_url):
                return False, {"total_bytes": 0, "codec": "", "content_type": "", "status": 0}
            req = urllib.request.Request(current_url, headers=req_headers)
            try:
                with opener.open(req, timeout=timeout) as resp:
                    status = int(getattr(resp, "status", 200) or 200)
                    ct = str(resp.headers.get("Content-Type") or "").strip().lower()
                    if status not in (200, 206):
                        return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
                    if any(bad_ct in ct for bad_ct in ("text/html", "application/json", "application/xml", "text/xml")):
                        return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
                    prefix = resp.read(64) or b""
                    if not prefix:
                        return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
                    total_bytes = 0
                    cr = str(resp.headers.get("Content-Range") or "").strip()
                    m_cr = _CONTENT_RANGE_TOTAL_RE.search(cr)
                    if m_cr:
                        total_bytes = int(m_cr.group(1))
                    elif status == 200:
                        cl = str(resp.headers.get("Content-Length") or "").strip()
                        if cl.isdigit():
                            total_bytes = int(cl)
                            if total_bytes == 0:
                                return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
                    if total_bytes > 0 and total_bytes < max(0, int(min_bytes)):
                        return False, {"total_bytes": total_bytes, "codec": "", "content_type": ct, "status": status}
                    codec = _detect_audio_magic(prefix)
                    if not codec:
                        return False, {"total_bytes": total_bytes, "codec": "", "content_type": ct, "status": status}
                    meta: dict[str, object] = {
                        "total_bytes": total_bytes,
                        "codec": codec,
                        "content_type": ct,
                        "status": status,
                    }
                    if used_kuwo_san_fallback:
                        meta["resolved_url"] = current_url
                        meta["kuwo_san_fallback"] = True
                    return True, meta
            except urllib.error.HTTPError as exc:
                return False, {"total_bytes": 0, "codec": "", "content_type": "", "status": int(exc.code)}
            except Exception as exc:
                if is_kuwo_sycdn_san_error(current_url, exc):
                    fb_url = kuwo_sycdn_http_fallback_url(current_url)
                    if fb_url and fb_url not in kuwo_san_retried:
                        kuwo_san_retried.add(fb_url)
                        current_url = fb_url
                        used_kuwo_san_fallback = True
                        continue
                    return False, {
                        "total_bytes": 0,
                        "codec": "",
                        "content_type": "",
                        "status": 0,
                        "reason": "kuwo_sycdn_san_fallback_failed",
                        "kuwo_san_fallback": True,
                    }
                if is_tls_san_mismatch_error(exc):
                    return False, {
                        "total_bytes": 0,
                        "codec": "",
                        "content_type": "",
                        "status": 0,
                        "reason": "ssl_error",
                    }
                return False, {"total_bytes": 0, "codec": "", "content_type": "", "status": 0}
        return False, {"total_bytes": 0, "codec": "", "content_type": "", "status": 0}

    sess = session if session is not None else get_music_hub_session(None if allow_loopback else proxy)
    for _hop in range(5):
        if not _validate_target(current_url):
            return False, {"total_bytes": 0, "codec": "", "content_type": "", "status": 0}
        try:
            resp = sess.get(
                current_url,
                headers=req_headers,
                timeout=timeout,
                allow_redirects=False,
                stream=True,
            )
        except (requests.exceptions.SSLError, ssl.SSLError) as ssl_exc:
            if is_kuwo_sycdn_san_error(current_url, ssl_exc):
                fb_url = kuwo_sycdn_http_fallback_url(current_url)
                if fb_url and fb_url not in kuwo_san_retried:
                    kuwo_san_retried.add(fb_url)
                    current_url = fb_url
                    used_kuwo_san_fallback = True
                    continue
                return False, {
                    "total_bytes": 0,
                    "codec": "",
                    "content_type": "",
                    "status": 0,
                    "reason": "kuwo_sycdn_san_fallback_failed",
                    "kuwo_san_fallback": True,
                }
            return False, {
                "total_bytes": 0,
                "codec": "",
                "content_type": "",
                "status": 0,
                "reason": "ssl_error",
            }
        except requests.HTTPError as exc:
            st = int(getattr(getattr(exc, "response", None), "status_code", 0) or 0)
            return False, {"total_bytes": 0, "codec": "", "content_type": "", "status": st}
        except Exception as exc:
            if is_kuwo_sycdn_san_error(current_url, exc):
                fb_url = kuwo_sycdn_http_fallback_url(current_url)
                if fb_url and fb_url not in kuwo_san_retried:
                    kuwo_san_retried.add(fb_url)
                    current_url = fb_url
                    used_kuwo_san_fallback = True
                    continue
                return False, {
                    "total_bytes": 0,
                    "codec": "",
                    "content_type": "",
                    "status": 0,
                    "reason": "kuwo_sycdn_san_fallback_failed",
                    "kuwo_san_fallback": True,
                }
            if is_tls_san_mismatch_error(exc):
                return False, {
                    "total_bytes": 0,
                    "codec": "",
                    "content_type": "",
                    "status": 0,
                    "reason": "ssl_error",
                }
            return False, {"total_bytes": 0, "codec": "", "content_type": "", "status": 0}

        try:
            status = int(getattr(resp, "status_code", getattr(resp, "status", 200)) or 200)
            ct = str(resp.headers.get("Content-Type") or "").strip().lower()
            if status in (301, 302, 303, 307, 308):
                loc = str(resp.headers.get("Location") or "").strip()
                if not loc:
                    return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
                next_url = urljoin(current_url, loc)
                if not _validate_target(next_url):
                    return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
                current_url = next_url
                continue
            if status not in (200, 206):
                return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
            if any(bad_ct in ct for bad_ct in ("text/html", "application/json", "application/xml", "text/xml")):
                return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
            prefix_buf = bytearray()
            iter_fn = getattr(resp, "iter_content", None)
            if callable(iter_fn):
                for chunk in iter_fn(chunk_size=64):
                    if not chunk:
                        continue
                    prefix_buf.extend(chunk)
                    if len(prefix_buf) >= 64:
                        break
            else:
                raw_chunk = resp.content[:64] if hasattr(resp, "content") else resp.read(64)
                if raw_chunk:
                    prefix_buf.extend(raw_chunk)
            prefix = bytes(prefix_buf[:64])
            if not prefix:
                return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
            total_bytes = 0
            cr = str(resp.headers.get("Content-Range") or "").strip()
            m_cr = _CONTENT_RANGE_TOTAL_RE.search(cr)
            if m_cr:
                total_bytes = int(m_cr.group(1))
            elif status == 200:
                cl = str(resp.headers.get("Content-Length") or "").strip()
                if cl.isdigit():
                    total_bytes = int(cl)
                    if total_bytes == 0:
                        return False, {"total_bytes": 0, "codec": "", "content_type": ct, "status": status}
            if total_bytes > 0 and total_bytes < max(0, int(min_bytes)):
                return False, {"total_bytes": total_bytes, "codec": "", "content_type": ct, "status": status}
            codec = _detect_audio_magic(prefix)
            if not codec:
                return False, {"total_bytes": total_bytes, "codec": "", "content_type": ct, "status": status}
            meta = {
                "total_bytes": total_bytes,
                "codec": codec,
                "content_type": ct,
                "status": status,
            }
            if used_kuwo_san_fallback:
                meta["resolved_url"] = current_url
                meta["kuwo_san_fallback"] = True
            elif current_url != url.strip():
                meta["resolved_url"] = current_url
            return True, meta
        finally:
            with suppress(Exception):
                resp.close()

    return False, {"total_bytes": 0, "codec": "", "content_type": "", "status": 0}


def _is_valid_stream_url(url: str) -> bool:
    if is_trial_or_invalid_stream_url(url):
        return False
    try:
        validate_public_http_url(url, resolve_dns=False)
        parsed = urlsplit(url)
    except (PublicHTTPURLError, ValueError):
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if parsed.path.rstrip("/") == "/404":
        return False
    return True


def _is_valid_extra_resolver_url(url: str) -> bool:
    """Validate URLs returned by trusted in-process extra lossless resolvers (e.g. CNHiFi/Bili bridge).

    Accepts any public HTTP(S) URL validated by :func:`_is_valid_stream_url`, plus strict
    local ``http://127.0.0.1:<ephemeral_port>/...`` stream-bridge URLs (no credentials,
    port >= 1024) so local HTTP Range proxies plug in seamlessly without weakening SSRF
    protection on remote gateways.
    """
    if is_trial_or_invalid_stream_url(url):
        return False
    if _is_valid_stream_url(url):
        return True
    if not isinstance(url, str) or not url or len(url) > 8192 or url != url.strip():
        return False
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme == "http"
        and (parsed.hostname or "").lower() == "127.0.0.1"
        and port is not None
        and 1024 <= port <= 65535
        and not parsed.username
        and not parsed.password
        and parsed.path.startswith("/")
        and parsed.path.rstrip("/") != "/404"
    ):
        return True
    return False


def _is_qing_gateway_trip_error(exc: Exception | None, err_msg: str) -> bool:
    """Return True if a QingGateway failure should immediately trip HAITANGW_HOST cooldown."""
    if _should_trip_gateway_host_error(exc):
        return True
    msg = str(err_msg or "")
    low = msg.lower()
    if any(tok in low for tok in _QING_GATEWAY_TRIP_TOKENS):
        return True
    try:
        from . import qing_gateway as _qg
        checker = getattr(_qg, "should_trip_gateway_error", None)
        if callable(checker) and checker(msg):
            return True
    except Exception:
        pass
    return False


def _is_qing_gateway_break_error(exc: Exception | None, err_msg: str) -> bool:
    if _is_qing_gateway_trip_error(exc, err_msg):
        return True
    low = str(err_msg or "").lower()
    return any(tok in low for tok in _QING_GATEWAY_BREAK_TOKENS)


def _source_label(source: str) -> str:
    return _SOURCE_LABELS.get(str(source or "").lower(), "QQ音乐")


def _normalize_source(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if s in _PROVIDER_TO_SOURCE:
        return _PROVIDER_TO_SOURCE[s]
    if s in ("tx", "tencent"):
        return "qq"
    if s == "netease":
        return "wy"
    if s == "kuwo":
        return "kw"
    if s == "kugou":
        return "kg"
    if s == "migu":
        return "mg"
    return s


def _upgrade_cover_url(url: str) -> str:
    s = str(url or "").strip()
    if not s:
        return ""
    if s.startswith("http://"):
        s = "https://" + s[7:]
    if "y.gtimg.cn" in s and "T002R300x300M000" in s:
        s = s.replace("T002R300x300M000", "T002R500x500M000")
    if "mzstatic.com" in s:
        s = re.sub(r"/[0-9]{2,4}x[0-9]{2,4}bb\.", "/600x600bb.", s)
    return s


def _catalog_item_to_track(item: CatalogItem) -> FreeMusicTrack | None:
    if not isinstance(item, CatalogItem):
        return None
    source = _normalize_source(item.provider_id)
    if source not in _SOURCE_LABELS:
        return None
    rid = str(item.item_id or "").strip()
    title = str(item.title or "").strip()
    if not rid or not title:
        return None
    artist = " / ".join(str(c).strip() for c in (item.creators or ()) if str(c).strip())
    duration_s = (
        int(item.duration)
        if isinstance(item.duration, (int, float)) and not isinstance(item.duration, bool) and item.duration > 0
        else 0
    )
    cover_url = _upgrade_cover_url(item.artwork_url)
    hint = "AAC 试听" if source == "itunes" else ("MP3 试听" if source == "deezer" else "FLAC")
    return FreeMusicTrack(
        track_id=f"{source}:{rid}",
        source=source,
        rid=rid,
        title=title,
        artist=artist,
        album=str(item.album or "").strip(),
        duration_s=duration_s,
        cover_url=cover_url,
        source_label=_source_label(source),
        quality_hint=hint,
    )


def _describe_resolved_stream(
    url: str,
    requested_tier: str,
    source: str,
    *,
    fallback_used: bool = False,
    headers: dict[str, str] | None = None,
) -> ResolvedStream:
    parsed = urlsplit(url)
    hdrs = _coerce_headers(headers)
    haystack = (parsed.path + "?" + parsed.query).lower()
    if ".dsf" in haystack:
        codec = "dsf"
        lossless = True
    elif ".dff" in haystack:
        codec = "dff"
        lossless = True
    elif ".flac" in haystack or "format$flac" in haystack or "quflac" in haystack:
        codec = "flac"
        lossless = True
    elif ".wav" in haystack:
        codec = "wav"
        lossless = True
    elif ".wv" in haystack:
        codec = "wv"
        lossless = True
    elif ".ape" in haystack:
        codec = "ape"
        lossless = True
    elif ".aiff" in haystack or ".aif" in haystack:
        codec = "aiff"
        lossless = True
    elif ".alac" in haystack:
        codec = "alac"
        lossless = True
    elif ".tta" in haystack:
        codec = "tta"
        lossless = True
    elif ".tak" in haystack:
        codec = "tak"
        lossless = True
    elif ".m4a" in haystack or ".aac" in haystack or "format$aac" in haystack:
        codec = "aac"
        lossless = False
    elif ".ogg" in haystack or ".opus" in haystack:
        codec = "ogg"
        lossless = False
    elif ".mp3" in haystack or "m500" in haystack or "m800" in haystack:
        codec = "mp3"
        lossless = False
    else:
        lossless = requested_tier in LOSSLESS_QUALITY_SET
        codec = "flac" if lossless else "mp3"

    if source == "podcast":
        return ResolvedStream(
            url=url,
            actual_quality="standard",
            badge_text=f"播客 · {codec.upper()}",
            codec=codec,
            source="podcast",
            source_label="播客",
            fallback_used=fallback_used,
            headers=hdrs,
        )

    if lossless:
        if codec in ("dsf", "dff") or requested_tier == "dsd_master":
            actual_quality = "dsd_master"
            badge_text = (
                f"DSD 母带 · {codec.upper()}"
                if codec in ("dsf", "dff")
                else f"臻品母带 · {codec.upper()}"
            )
        elif requested_tier == "jymaster":
            actual_quality = "jymaster"
            badge_text = "臻品母带 · FLAC" if codec == "flac" else f"臻品母带 · {codec.upper()}"
        elif requested_tier == "hires":
            actual_quality = "hires"
            badge_text = "Hi-Res · FLAC" if codec == "flac" else f"Hi-Res · {codec.upper()}"
        else:
            actual_quality = "lossless"
            badge_text = "无损 FLAC" if codec == "flac" else f"无损 {codec.upper()}"
    else:
        if requested_tier in ("dsd_master", "jymaster", "hires", "lossless", "exhigh") and "m500" not in haystack:
            actual_quality = "exhigh"
            badge_text = "高品 320k"
        else:
            actual_quality = "standard"
            badge_text = "标准 128k"

    return ResolvedStream(
        url=url,
        actual_quality=actual_quality,
        badge_text=badge_text,
        codec=codec,
        source=source,
        source_label=_source_label(source),
        fallback_used=fallback_used,
        headers=hdrs,
    )


def _is_playlist_input(text: str) -> bool:
    return bool(_PLAYLIST_URL_RE.match(str(text or "").strip()))


def _parse_itunes_duration(raw: str) -> int:
    s = str(raw or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    parts = s.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return 0


def _strip_xml_tags(raw: str) -> str:
    text = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", str(raw or ""), flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(unescape(text).split()).strip()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _DualClassOrInstanceMethod:
    """Descriptor allowing a method to be called on either ``FreeMusicHub`` or a hub instance."""

    def __init__(self, instance_fn, class_fn):
        self._instance_fn = instance_fn
        self._class_fn = class_fn

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self._class_fn
        return lambda *args, **kwargs: self._instance_fn(obj, *args, **kwargs)


class FreeMusicHub:
    """Facade for login-free QQ/NetEase/Kuwo discovery, search, and fast stream resolution."""

    def __init__(
        self,
        *,
        registry: SourceRegistry | None = None,
        gateway: QingGateway | None = None,
        proxy: str | None = None,
        cache_path: Path | None = None,
        hydrate_covers: bool = True,
        lossless_router: HedgedLosslessResolver | None = None,
        verify_streams: bool | None = None,
        enable_live_clusters: bool | None = None,
        enable_universal_fallback: bool | None = None,
        http_session: requests.Session | None = None,
    ):
        self._registry = registry if registry is not None else SourceRegistry("music")
        self._gateway = gateway
        self._proxy = proxy
        self._hydrate_covers = hydrate_covers
        self._verify_streams = verify_streams
        self._enable_live_clusters = enable_live_clusters
        self._enable_universal_fallback = enable_universal_fallback
        self._custom_http_session = http_session
        self._http_session = http_session if http_session is not None else get_music_hub_session(proxy)
        self._cache_path = (
            Path(cache_path)
            if cache_path is not None
            else (_settings.app_dir() / "free_music_covers.json")
        )
        self._cover_lock = threading.Lock()
        self._cover_cache: dict[str, tuple[float, str]] = {}
        self._cover_cache_loaded = False
        self._preview_lock = threading.Lock()
        self._preview_urls: dict[str, str] = {}
        self._lossless_router = (
            lossless_router if lossless_router is not None else HedgedLosslessResolver()
        )

    @property
    def http_session(self) -> requests.Session:
        """Return the hub's pooled 96-slot keep-alive :class:`requests.Session`."""
        return self._get_http_session()

    def _get_http_session(self) -> requests.Session:
        if self._custom_http_session is not None:
            return self._custom_http_session
        sess = self._http_session
        if sess is None:
            sess = self._http_session = get_music_hub_session(self._proxy)
        return sess

    def _use_legacy_opener(self) -> bool:
        return self._custom_http_session is None and urllib.request.build_opener is not _DEFAULT_BUILD_OPENER

    def _get_http_session_for_probe(self, *, loopback: bool = False) -> requests.Session | None:
        if self._custom_http_session is not None:
            return self._custom_http_session
        if urllib.request.build_opener is not _DEFAULT_BUILD_OPENER:
            return None
        if loopback:
            return get_music_hub_session(None)
        return self._get_http_session()

    @property
    def lossless_router(self) -> HedgedLosslessResolver:
        """Return the :class:`HedgedLosslessResolver` instance backing lossless stream racing."""
        return self._lossless_router

    def lossless_telemetry(self) -> dict[str, dict[str, object]]:
        """Return per-cluster EWMA latency & lossless-hit-rate telemetry snapshot."""
        return self._lossless_router.telemetry_snapshot()

    def _inst_register_extra_lossless_resolver(
        self,
        name: str,
        fn,
        *,
        priority: int = 0,
        is_netdisk_probe: bool | None = None,
    ) -> None:
        self._lossless_router.register_extra_lossless_resolver(
            name,
            fn,
            priority=priority,
            is_netdisk_probe=is_netdisk_probe,
        )

    def _inst_unregister_extra_lossless_resolver(self, name: str) -> bool:
        return self._lossless_router.unregister_extra_lossless_resolver(name)

    def _inst_list_extra_lossless_resolvers(self) -> tuple[str, ...]:
        return self._lossless_router.list_extra_lossless_resolvers()

    def _inst_clear_extra_lossless_resolvers(self) -> None:
        self._lossless_router.clear_extra_lossless_resolvers()

    register_extra_lossless_resolver = _DualClassOrInstanceMethod(
        _inst_register_extra_lossless_resolver,
        _register_global_extra_resolver,
    )
    unregister_extra_lossless_resolver = _DualClassOrInstanceMethod(
        _inst_unregister_extra_lossless_resolver,
        _unregister_global_extra_resolver,
    )
    list_extra_lossless_resolvers = _DualClassOrInstanceMethod(
        _inst_list_extra_lossless_resolvers,
        _list_global_extra_resolvers,
    )
    clear_extra_lossless_resolvers = _DualClassOrInstanceMethod(
        _inst_clear_extra_lossless_resolvers,
        _clear_global_extra_resolvers,
    )

    def _get_gateway(self) -> QingGateway:
        if self._gateway is not None:
            return self._gateway
        return shared_gateway(self._proxy)

    def _providers_by_source(self) -> dict[str, object]:
        mapping: dict[str, object] = {}
        try:
            providers = self._registry.providers()
        except Exception:
            providers = ()
        for prov in providers:
            pid = getattr(getattr(prov, "info", None), "id", "")
            src = _PROVIDER_TO_SOURCE.get(pid)
            if src:
                mapping[src] = prov
        return mapping

    # ---- cover RAM + disk cache ----

    def _ensure_cover_cache_loaded(self) -> None:
        if self._cover_cache_loaded:
            return
        self._load_disk_cover_cache()

    def _load_disk_cover_cache(self) -> None:
        with self._cover_lock:
            self._cover_cache_loaded = True
        try:
            if not self._cache_path.is_file():
                return
            raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            now = time.time()
            loaded: dict[str, tuple[float, str]] = {}
            for card_id, entry in raw.items():
                if not isinstance(entry, dict):
                    continue
                url = _upgrade_cover_url(entry.get("url", ""))
                exp = float(entry.get("expires_at", 0.0) or 0.0)
                if url and exp > now:
                    loaded[str(card_id)] = (exp, url)
            with self._cover_lock:
                self._cover_cache.update(loaded)
                while len(self._cover_cache) > _MAX_COVER_CACHE_ENTRIES:
                    self._cover_cache.pop(next(iter(self._cover_cache)))
        except Exception:
            pass

    def _save_disk_cover_cache(self) -> None:
        try:
            with self._cover_lock:
                now = time.time()
                payload = {
                    cid: {"url": url, "expires_at": exp}
                    for cid, (exp, url) in self._cover_cache.items()
                    if url and exp > now
                }
            durable.atomic_write_text(
                self._cache_path,
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _get_cached_cover(self, card_id: str) -> str:
        self._ensure_cover_cache_loaded()
        now = time.time()
        with self._cover_lock:
            entry = self._cover_cache.get(card_id)
            if entry is not None and entry[0] > now:
                return entry[1]
        return ""

    def _set_cached_cover(self, card_id: str, url: str) -> None:
        self._ensure_cover_cache_loaded()
        clean = _upgrade_cover_url(url)
        if not clean:
            return
        with self._cover_lock:
            self._cover_cache[card_id] = (time.time() + _COVER_CACHE_TTL_S, clean)
            while len(self._cover_cache) > _MAX_COVER_CACHE_ENTRIES:
                self._cover_cache.pop(next(iter(self._cover_cache)))

    def _hydrate_single_cover(self, card: FreePlaylistCard, providers: dict[str, object]) -> str:
        if card.cover_url:
            return _upgrade_cover_url(card.cover_url)
        # Try first seed_query (multi-seed cards) or title
        query = (card.seed_queries[0] if card.seed_queries else (card.seed_query or card.title)).strip()
        pref_sources = [card.source] + [s for s in ("qq", "wy", "kw") if s != card.source]
        for src in pref_sources:
            prov = providers.get(src)
            if prov is None:
                continue
            try:
                page = prov.search(query, limit=3, timeout=2.2, proxy=self._proxy)
                for item in getattr(page, "items", ()) or ():
                    cover = _upgrade_cover_url(getattr(item, "artwork_url", ""))
                    if cover:
                        return cover
            except Exception:
                continue
        return ""

    # ---- public discovery API ----

    def featured_podcasts(self) -> list[FreePlaylistCard]:
        """Return curated real public RSS podcast cards with HD covers and playable RSS feeds."""
        return featured_podcasts()

    def featured_live_music_archive(self) -> list[FreePlaylistCard]:
        """Return curated Internet Archive Live Music Archive (FLAC live concert) cards."""
        return featured_live_music_archive()

    def featured_cards(self, category: str = "all") -> list[FreePlaylistCard]:
        """Return 24-genre curated charts & playlists, hydrating real HD cover URLs with RAM/disk cache."""
        cat = str(category or "all").strip().lower()
        if cat == "podcast":
            return self.featured_podcasts()
        if cat in ("lma", "live", "archive_flac"):
            cat = "live_flac"
        if cat in ("", "all"):
            selected = list(_CURATED_CARDS)
        else:
            selected = [card for card in _CURATED_CARDS if card.category == cat]
            if not selected:
                selected = [card for card in _CURATED_CARDS if card.genre_id == cat]
        if not selected:
            selected = list(_CURATED_CARDS)

        offline_test = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        result: list[FreePlaylistCard] = []
        to_hydrate: list[tuple[int, FreePlaylistCard]] = []
        for idx, card in enumerate(selected):
            if offline_test:
                # Avoid triggering background CDN DNS lookups in offline pytest GUI tests.
                result.append(replace(card, cover_url=""))
                continue
            cached = self._get_cached_cover(card.card_id)
            if cached:
                result.append(replace(card, cover_url=cached))
            elif card.cover_url:
                result.append(replace(card, cover_url=_upgrade_cover_url(card.cover_url)))
            else:
                result.append(card)
                if self._hydrate_covers:
                    to_hydrate.append((idx, card))

        if to_hydrate:
            providers = self._providers_by_source()
            if providers:
                updated = False
                max_workers = min(3, len(to_hydrate))
                pool = ThreadPoolExecutor(max_workers=max_workers)
                try:
                    future_map = {
                        pool.submit(self._hydrate_single_cover, card, providers): (idx, card)
                        for idx, card in to_hydrate
                    }
                    try:
                        for fut in as_completed(future_map, timeout=2.5):
                            idx, card = future_map[fut]
                            try:
                                url = fut.result()
                            except Exception:
                                url = ""
                            if url:
                                self._set_cached_cover(card.card_id, url)
                                result[idx] = replace(card, cover_url=url)
                                updated = True
                    except TimeoutError:
                        pass
                finally:
                    pool.shutdown(wait=False, cancel_futures=True)
                if updated:
                    self._save_disk_cover_cache()

        return result

    def featured_cards_by_genre(self, genre_id: str = "all") -> list[FreePlaylistCard]:
        """Return curated playlist cards matching a genre ID from :data:`MUSIC_GENRE_TAXONOMY`."""
        gid = str(genre_id or "all").strip().lower()
        if gid in ("", "all"):
            return self.featured_cards("all")
        matched = [card for card in _CURATED_CARDS if card.genre_id == gid]
        if not matched:
            return self.featured_cards(gid)
        offline_test = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        out: list[FreePlaylistCard] = []
        for card in matched:
            if offline_test:
                out.append(replace(card, cover_url=""))
            else:
                cached = self._get_cached_cover(card.card_id)
                out.append(replace(card, cover_url=cached or _upgrade_cover_url(card.cover_url)))
        return out

    # ---- official QQ Toplist, NetEase playlist, multi-seed & RSS podcast loaders ----

    def _load_qq_toplist(
        self,
        top_id: int,
        *,
        limit: int = 30,
        stop=None,
        card_id: str = "",
    ) -> list[FreeMusicTrack]:
        if _is_cancelled(stop) or int(top_id or 0) <= 0:
            return []
        fetch_num = min(100, max(int(limit or 30) * 2, 40))
        payload = {
            "comm": {"ct": 24, "cv": 0},
            "req_0": {
                "module": "musicToplist.ToplistInfoServer",
                "method": "GetDetail",
                "param": {"topId": int(top_id), "offset": 0, "num": fetch_num},
            },
        }
        url = "https://u.y.qq.com/cgi-bin/musicu.fcg?" + urlencode(
            {"format": "json", "data": json.dumps(payload, separators=(",", ":"), ensure_ascii=False)}
        )
        if self._custom_http_session is None and not self._use_legacy_opener():
            resp = _runtime_fetch_document(
                url,
                cancel=stop,
                timeout=6.0,
                proxy=self._proxy,
                referer="https://y.qq.com/",
                max_bytes=2 * 1024 * 1024,
                user_agent=_UA,
            )
            if (
                getattr(resp, "status", 200) != 200
                or getattr(resp, "body_truncated", False)
                or not getattr(resp, "body", b"")
            ):
                return []
            raw_bytes = resp.body
        else:
            raw_bytes = self._http_raw_get(
                url,
                referer="https://y.qq.com/",
                timeout=6.0,
                max_bytes=2 * 1024 * 1024,
            )
            if not raw_bytes:
                return []
        raw = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        req0 = raw.get("req_0") if isinstance(raw, dict) else None
        data = req0.get("data") if isinstance(req0, dict) else None
        if not isinstance(data, dict):
            return []

        banner_cov = ""
        if card_id:
            top_meta = data.get("data") if isinstance(data.get("data"), dict) else {}
            cand_cov = _upgrade_cover_url(
                top_meta.get("frontPicUrl")
                or top_meta.get("mbFrontLogoUrl")
                or top_meta.get("headPicUrl")
                or ""
            )
            # Avoid caching cropped/shared T003R300x300 chart banners; prefer square T002R500x500 top-track art below.
            if cand_cov and "T003R300x300" not in cand_cov:
                banner_cov = cand_cov

        songs = data.get("songInfoList")
        if not isinstance(songs, list):
            return []

        tracks: list[FreeMusicTrack] = []
        for s in songs:
            if not isinstance(s, dict):
                continue
            mid = str(s.get("mid") or "").strip()
            name = str(s.get("name") or s.get("title") or "").strip()
            if not mid or not name:
                continue
            singers = s.get("singer") if isinstance(s.get("singer"), list) else []
            artist = " / ".join(
                str(sg.get("name") or "").strip()
                for sg in singers
                if isinstance(sg, dict) and str(sg.get("name") or "").strip()
            )
            album_obj = s.get("album") if isinstance(s.get("album"), dict) else {}
            album_name = str(album_obj.get("name") or "").strip()
            album_mid = str(album_obj.get("mid") or album_obj.get("pmid") or "").strip()
            cover_url = (
                f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{album_mid}.jpg"
                if re.fullmatch(r"[A-Za-z0-9]{8,32}", album_mid)
                else ""
            )
            interval = s.get("interval")
            duration_s = int(interval) if isinstance(interval, (int, float)) and interval > 0 else 0
            tracks.append(
                FreeMusicTrack(
                    track_id=f"qq:{mid}",
                    source="qq",
                    rid=mid,
                    title=name,
                    artist=artist,
                    album=album_name,
                    duration_s=duration_s,
                    cover_url=cover_url,
                    source_label="QQ音乐",
                    quality_hint="FLAC",
                )
            )
        deduped = deduplicate_and_rank_tracks(tracks, strict_unique_title=True)
        if card_id:
            square_top_cov = next((t.cover_url for t in deduped if t.cover_url), "")
            if square_top_cov:
                self._set_cached_cover(card_id, square_top_cov)
            elif banner_cov:
                self._set_cached_cover(card_id, banner_cov)
        return deduped[:limit]

    def _load_playlist_url(self, url: str, *, limit: int, stop=None, http_get=None) -> list[FreeMusicTrack]:
        loader = getattr(music_playlists, "load_music_playlist", None) or music_playlists.fetch_playlist
        tracks: list[FreeMusicTrack] = []
        seen_ids: set[str] = set()
        try:
            pl = loader(url, proxy=self._proxy, timeout=8.0, cancel=stop)
            raw_items = getattr(pl, "tracks", ()) if not isinstance(pl, (list, tuple)) else pl
            for item in raw_items:
                if isinstance(item, FreeMusicTrack):
                    track = item
                else:
                    track = _catalog_item_to_track(item)
                if track is None or track.track_id in seen_ids:
                    continue
                seen_ids.add(track.track_id)
                tracks.append(track)
        except Exception:
            tracks = []
            if _is_cancelled(stop):
                return []

        if not tracks:
            try:
                src_ref, kind_ref, pl_id = music_playlists.parse_ref(url)
                if kind_ref == "playlist" and pl_id:
                    meting_srv = "netease" if src_ref == "wy" else "tencent"
                    tracks = self._load_playlist_via_meting(
                        meting_srv,
                        pl_id,
                        limit=limit * 2,
                        stop=stop,
                        http_get=http_get,
                    )
            except Exception:
                tracks = []

        deduped = deduplicate_and_rank_tracks(tracks, strict_unique_title=True)
        return deduped[:limit]

    def _fetch_meting_rows(
        self,
        *,
        server: str,
        req_type: str,
        item_id: str,
        stop=None,
        http_get=None,
        timeout: float = 2.4,
        endpoints: tuple[str, ...] | None = None,
    ) -> list[dict]:
        """Query the multi-node Meting pool with explicit ``server``, 403/5xx & <=32B empty-shell failover."""
        explicit_server = normalize_meting_server(server, default="netease")
        clean_id = str(item_id or "").strip()
        if not clean_id or _is_cancelled(stop):
            return []

        pool_Order = tuple(dict.fromkeys(endpoints or _METING_ENDPOINTS))
        empty_shell_hosts: list[str] = []
        for base in pool_Order:
            if _is_cancelled(stop):
                return []
            if is_music_node_tripped(base):
                continue
            target_url = build_meting_request_url(
                base,
                server=explicit_server,
                req_type=req_type,
                item_id=clean_id,
            )
            try:
                if http_get is not None:
                    payload = http_get(target_url, referer=base, timeout=timeout)
                    if isinstance(payload, (bytes, bytearray)):
                        raw_b = bytes(payload)
                        if _is_empty_shell_payload(raw_b, expect_json_collection=(req_type == "playlist")):
                            if req_type == "playlist":
                                trip_music_node(base)
                            else:
                                empty_shell_hosts.append(base)
                            continue
                        payload = json.loads(raw_b.decode("utf-8", errors="replace"))
                    elif isinstance(payload, str):
                        raw_b = payload.encode("utf-8", errors="replace")
                        if _is_empty_shell_payload(raw_b, expect_json_collection=(req_type == "playlist")):
                            if req_type == "playlist":
                                trip_music_node(base)
                            else:
                                empty_shell_hosts.append(base)
                            continue
                        payload = json.loads(payload)
                else:
                    raw_b = self._http_raw_get(target_url, referer=base, timeout=timeout)
                    if _is_empty_shell_payload(raw_b, expect_json_collection=(req_type == "playlist")):
                        if req_type == "playlist":
                            trip_music_node(base)
                        else:
                            empty_shell_hosts.append(base)
                        continue
                    payload = json.loads(raw_b.decode("utf-8", errors="replace"))
            except urllib.error.HTTPError as exc:
                if _is_gateway_circuit_trip_status(int(exc.code)):
                    trip_music_node(base, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                continue
            except Exception as exc:
                if _should_trip_gateway_host_error(exc):
                    trip_music_node(base, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                continue

            if isinstance(payload, list) and payload:
                rows = [r for r in payload if isinstance(r, dict)]
                if rows:
                    for bad_host in empty_shell_hosts:
                        trip_music_node(bad_host)
                    return rows
            if req_type == "playlist":
                trip_music_node(base)
            else:
                empty_shell_hosts.append(base)
        return []

    def _meting_rows_to_tracks(
        self,
        rows: list[dict],
        *,
        server: str,
        limit: int = 30,
    ) -> list[FreeMusicTrack]:
        explicit_server = normalize_meting_server(server, default="netease")
        src_map = {"tencent": "qq", "netease": "wy", "kuwo": "kw", "kugou": "kg"}
        src = src_map.get(explicit_server, "wy")
        label = _source_label(src)
        out: list[FreeMusicTrack] = []
        seen_rids: set[str] = set()
        for row in rows:
            if not isinstance(row, dict) or len(out) >= limit:
                break
            raw_u = str(row.get("url") or "").strip()
            qs = parse_qs(urlsplit(raw_u).query) if raw_u else {}
            rid = str((qs.get("id") or [""])[0] or row.get("id") or row.get("songid") or "").strip()
            name = str(row.get("title") or row.get("name") or "").strip()
            artist_val = row.get("author") or row.get("artist") or ""
            if isinstance(artist_val, list):
                artist = " / ".join(str(x).strip() for x in artist_val if str(x).strip())
            else:
                artist = str(artist_val).strip()
            if not rid or not name or rid in seen_rids:
                continue
            if src == "qq" and not re.fullmatch(r"[A-Za-z0-9]{8,32}", rid):
                continue
            if src == "wy" and not rid.isdigit():
                continue
            seen_rids.add(rid)
            pic = str(row.get("pic") or row.get("cover") or "").strip()
            cover_url = _upgrade_cover_url(pic) if pic.startswith(("http://", "https://")) and "type=pic" not in pic else ""
            out.append(
                FreeMusicTrack(
                    track_id=f"{src}:{rid}",
                    source=src,
                    rid=rid,
                    title=name,
                    artist=artist,
                    album=str(row.get("album") or "").strip(),
                    cover_url=cover_url,
                    source_label=label,
                    quality_hint="FLAC",
                )
            )
        return out

    def _load_playlist_via_meting(
        self,
        server: str,
        playlist_id: str,
        *,
        limit: int = 30,
        stop=None,
        http_get=None,
    ) -> list[FreeMusicTrack]:
        rows = self._fetch_meting_rows(
            server=server,
            req_type="playlist",
            item_id=playlist_id,
            stop=stop,
            http_get=http_get,
            timeout=2.6,
        )
        return self._meting_rows_to_tracks(rows, server=server, limit=limit)

    def _load_multi_seed_tracks(
        self,
        seeds: tuple[str, ...],
        *,
        preferred_source: str = "qq",
        limit: int = 30,
        stop=None,
    ) -> list[FreeMusicTrack]:
        """Resolve a curated list of distinct Artist+Song seeds, taking ONLY #1 original studio match per seed."""
        if not seeds or _is_cancelled(stop):
            return []
        providers = self._providers_by_source()
        if not providers:
            return []
        pref = _normalize_source(preferred_source)
        # Prefer wy/qq for multi-seed studio lookup (fast, 100% HD covers); cap workers <= 3
        # so we never saturate aggregation_http's 4-slot physical request semaphore.
        src_order = [s for s in ("wy", pref, "qq", "kw") if s in providers]
        src_order = list(dict.fromkeys(src_order))
        if not src_order:
            return []

        seed_cancel_ev = threading.Event()

        def _seed_cancelled() -> bool:
            return seed_cancel_ev.is_set() or _is_cancelled(stop)

        def _resolve_seed(idx: int, seed: str) -> tuple[int, FreeMusicTrack | None]:
            if _seed_cancelled():
                return idx, None
            for src in src_order[:2]:
                if _seed_cancelled():
                    return idx, None
                prov = providers.get(src)
                if prov is None:
                    continue
                try:
                    page = prov.search(seed, limit=6, cancel=_seed_cancelled, timeout=5.0, proxy=self._proxy)
                except Exception:
                    continue
                if _seed_cancelled():
                    return idx, None
                raw_tracks: list[FreeMusicTrack] = []
                for item in getattr(page, "items", ()) or ():
                    tr = _catalog_item_to_track(item)
                    if tr is not None:
                        raw_tracks.append(tr)
                if not raw_tracks:
                    continue
                ranked = deduplicate_and_rank_tracks(raw_tracks, query=seed, strict_unique_title=True)
                if ranked:
                    return idx, ranked[0]
            return idx, None

        picked: list[tuple[int, FreeMusicTrack]] = []
        max_workers = min(3, len(seeds))
        pool = ThreadPoolExecutor(max_workers=max_workers)
        pending = set()
        try:
            pending = {pool.submit(_resolve_seed, i, s) for i, s in enumerate(seeds)}
            while pending:
                if _is_cancelled(stop) or len(picked) >= limit:
                    seed_cancel_ev.set()
                    break
                slice_to = 0.05 if stop is not None else 1.0
                done, pending = wait(pending, timeout=slice_to, return_when=FIRST_COMPLETED)
                if not done:
                    continue
                for fut in done:
                    try:
                        idx, tr = fut.result()
                        if tr is not None:
                            picked.append((idx, tr))
                    except Exception:
                        continue
        finally:
            seed_cancel_ev.set()
            for fut in pending:
                fut.cancel()
            pool.shutdown(wait=False, cancel_futures=True)

        if _is_cancelled(stop):
            return []
        picked.sort(key=lambda pair: pair[0])
        ordered_tracks = [tr for _i, tr in picked]
        deduped = deduplicate_and_rank_tracks(ordered_tracks, strict_unique_title=True)
        return deduped[:limit]

    def _load_podcast_rss(
        self,
        card: FreePlaylistCard,
        *,
        limit: int = 30,
        stop=None,
    ) -> list[FreeMusicTrack]:
        """Parse latest playable episodes from a public RSS podcast feed (bounded read with backup failover)."""
        rss_url = (card.rss_url or card.playlist_url or "").strip()
        if not rss_url or _is_cancelled(stop):
            return []
        candidates = [rss_url]
        for alt in _PODCAST_BACKUP_URLS.get(rss_url, ()):
            if alt not in candidates:
                candidates.append(alt)

        use_legacy_opener = self._use_legacy_opener()
        opener = None
        if use_legacy_opener:
            handlers: list = []
            if self._proxy:
                handlers.append(urllib.request.ProxyHandler({"http": self._proxy, "https": self._proxy}))
            opener = urllib.request.build_opener(*handlers)
        else:
            sess = self._get_http_session()

        text = ""
        last_exc: Exception | None = None
        for cand_url in candidates:
            if _is_cancelled(stop):
                return []
            try:
                clean_url = validate_podcast_url(cand_url, require_https=False)
                rss_headers = {
                    "User-Agent": _UA,
                    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
                    "Accept-Encoding": "gzip, deflate",
                }
                if use_legacy_opener and opener is not None:
                    req = urllib.request.Request(clean_url, headers=rss_headers)
                    with opener.open(req, timeout=6.0) as resp:
                        encoding = str(resp.headers.get("Content-Encoding") or "").strip().lower()
                        raw_bytes = resp.read(640 * 1024)
                    if encoding == "gzip":
                        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                        raw_bytes = decomp.decompress(raw_bytes, 1536 * 1024)
                    elif encoding == "deflate":
                        decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                        raw_bytes = decomp.decompress(raw_bytes, 1536 * 1024)
                else:
                    with sess.get(clean_url, headers=rss_headers, timeout=6.0, stream=True) as resp:
                        status = int(getattr(resp, "status_code", 200) or 200)
                        if status >= 400:
                            raise requests.HTTPError(f"HTTP {status}", response=resp)
                        buf = bytearray()
                        for chunk in resp.iter_content(chunk_size=16384):
                            if not chunk:
                                continue
                            buf.extend(chunk)
                            if len(buf) >= 1536 * 1024:
                                del buf[1536 * 1024:]
                                break
                        raw_bytes = bytes(buf)
                text = raw_bytes.decode("utf-8", errors="replace")
                if "<item" in text.lower() or "<entry" in text.lower():
                    break
            except Exception as exc:
                last_exc = exc
                continue

        if not text:
            if last_exc is not None:
                raise last_exc
            return []

        # Extract channel-level cover fallback
        channel_cover = _upgrade_cover_url(card.cover_url)
        if not channel_cover:
            m_cov = (
                re.search(r"<itunes:image[^>]+href=[\"']([^\"']+)[\"']", text[:16384], re.I)
                or re.search(r"<image>.*?<url>\s*([^<\s]+)\s*</url>", text[:16384], re.I | re.S)
            )
            if m_cov:
                channel_cover = _upgrade_cover_url(m_cov.group(1))

        tracks: list[FreeMusicTrack] = []
        seen_urls: set[str] = set()
        item_blocks = list(re.finditer(r"<(?:item|entry)\b[^>]*>(.*?)</(?:item|entry)>", text, re.I | re.S))
        for m_item in item_blocks:
            if _is_cancelled(stop) or len(tracks) >= limit:
                break
            block = m_item.group(1)
            audio_raw = ""
            m_enc = re.search(r"<enclosure\b([^>]+)/?>", block, re.I)
            if m_enc:
                m_url = re.search(r"\burl=[\"']([^\"']+)[\"']", m_enc.group(1), re.I)
                if m_url:
                    audio_raw = m_url.group(1)
            if not audio_raw:
                m_atom = re.search(
                    r"<link\b[^>]*rel=[\"']enclosure[\"'][^>]*href=[\"']([^\"']+)[\"']",
                    block,
                    re.I,
                )
                if m_atom:
                    audio_raw = m_atom.group(1)
            if not audio_raw:
                continue
            audio_url = unescape(audio_raw).strip()
            try:
                audio_url = validate_podcast_url(audio_url, require_https=False)
            except ValueError:
                continue
            if audio_url in seen_urls:
                continue
            seen_urls.add(audio_url)

            m_title = re.search(r"<title(?:\b[^>]*)?>(.*?)</title>", block, re.I | re.S)
            ep_title = _strip_xml_tags(m_title.group(1)) if m_title else f"{card.title} 单集 {len(tracks) + 1}"
            if not ep_title:
                continue

            m_dur = re.search(r"<itunes:duration>(.*?)</itunes:duration>", block, re.I | re.S)
            duration_s = _parse_itunes_duration(_strip_xml_tags(m_dur.group(1))) if m_dur else 0

            m_ep_img = re.search(r"<itunes:image[^>]+href=[\"']([^\"']+)[\"']", block, re.I)
            ep_cover = _upgrade_cover_url(m_ep_img.group(1)) if m_ep_img else channel_cover

            digest = hashlib.sha1(audio_url.encode("utf-8", errors="ignore")).hexdigest()[:16]
            tracks.append(
                FreeMusicTrack(
                    track_id=f"podcast:{digest}",
                    source="podcast",
                    rid=audio_url,
                    title=ep_title[:160],
                    artist=card.title,
                    album=card.subtitle[:80] if card.subtitle else card.title,
                    duration_s=duration_s,
                    cover_url=ep_cover,
                    source_label="播客",
                    quality_hint="MP3",
                )
            )
        return tracks

    def load_card_tracks(
        self,
        card: FreePlaylistCard,
        *,
        limit: int = 30,
        stop=None,
    ) -> list[FreeMusicTrack]:
        """Load tracks for a curated chart, playlist, multi-seed list, or RSS podcast card."""
        cap = max(1, min(int(limit or 30), 200))
        if _is_cancelled(stop):
            return []

        # 1. Public RSS Podcast card
        if card.source == "podcast" or card.rss_url:
            try:
                tracks = self._load_podcast_rss(card, limit=cap, stop=stop)
                if tracks:
                    if not card.cover_url and tracks[0].cover_url:
                        self._set_cached_cover(card.card_id, tracks[0].cover_url)
                    return tracks
            except Exception:
                if _is_cancelled(stop):
                    return []
            return []

        # 1b. Internet Archive Live Music Archive (FLAC live concert collections)
        if card.source == "ia_lma":
            try:
                tracks = self._load_lma_card_tracks(card, limit=cap, stop=stop)
                if tracks:
                    if not card.cover_url and tracks[0].cover_url:
                        self._set_cached_cover(card.card_id, tracks[0].cover_url)
                    return tracks
            except Exception:
                if _is_cancelled(stop):
                    return []
            return []

        # 2. Official QQ Music Toplist API
        if card.qq_top_id > 0:
            try:
                tracks = self._load_qq_toplist(
                    card.qq_top_id,
                    limit=cap,
                    stop=stop,
                    card_id=card.card_id,
                )
                if tracks:
                    if not self._get_cached_cover(card.card_id) and tracks[0].cover_url:
                        self._set_cached_cover(card.card_id, tracks[0].cover_url)
                    return tracks
            except Exception:
                if _is_cancelled(stop):
                    return []

        # 3. Official NetEase / QQ Playlist URL
        if card.playlist_url:
            try:
                tracks = self._load_playlist_url(card.playlist_url, limit=cap, stop=stop)
                if tracks:
                    if not card.cover_url and tracks[0].cover_url:
                        self._set_cached_cover(card.card_id, tracks[0].cover_url)
                    return tracks
            except Exception:
                if _is_cancelled(stop):
                    return []

        # 4. Multi-seed curated list (takes ONLY #1 verified original studio match per seed)
        if card.seed_queries:
            try:
                tracks = self._load_multi_seed_tracks(
                    card.seed_queries,
                    preferred_source=card.source,
                    limit=cap,
                    stop=stop,
                )
                if tracks:
                    if not self._get_cached_cover(card.card_id) and tracks[0].cover_url:
                        self._set_cached_cover(card.card_id, tracks[0].cover_url)
                    return tracks
            except Exception:
                if _is_cancelled(stop):
                    return []

        # 5. Legacy single-seed fallback (strict unique title!)
        query = (card.seed_query or card.title).strip()
        if not query:
            return []
        raw_tracks = self.search_tracks(query, source_filter="all", limit=cap * 2, stop=stop)
        tracks = deduplicate_and_rank_tracks(raw_tracks, query=query, strict_unique_title=True)[:cap]
        if tracks and tracks[0].cover_url and not self._get_cached_cover(card.card_id):
            self._set_cached_cover(card.card_id, tracks[0].cover_url)
        return tracks

    @staticmethod
    def _is_live_builtin_provider(prov: object) -> bool:
        return (
            prov.__class__.__name__ == "QingLineProvider"
            and not getattr(prov, "_fixture_transport", False)
            and not bool(os.environ.get("PYTEST_CURRENT_TEST"))
        )

    def _http_raw_get(self, url: str, *, referer: str = "", timeout: float = 2.8, max_bytes: int = 384 * 1024) -> bytes:
        headers = {"User-Agent": _UA, "Accept": "application/json, text/plain, */*"}
        if referer:
            headers["Referer"] = referer
        current_url = url
        kuwo_retried: set[str] = set()
        if self._use_legacy_opener():
            handlers: list = []
            if self._proxy:
                handlers.append(urllib.request.ProxyHandler({"http": self._proxy, "https": self._proxy}))
            opener = urllib.request.build_opener(*handlers)
            for _attempt in range(2):
                req = urllib.request.Request(current_url, headers=headers)
                try:
                    with opener.open(req, timeout=timeout) as resp:
                        status = int(getattr(resp, "status", 200) or 200)
                        if _is_gateway_circuit_trip_status(status):
                            trip_music_node(current_url, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                            raise urllib.error.HTTPError(current_url, status, "Upstream Error", resp.headers, None)
                        return resp.read(max_bytes)
                except urllib.error.HTTPError as exc:
                    if _is_gateway_circuit_trip_status(int(exc.code)):
                        trip_music_node(current_url, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                    raise
                except Exception as exc:
                    if is_kuwo_sycdn_san_error(current_url, exc):
                        fb_url = kuwo_sycdn_http_fallback_url(current_url)
                        if fb_url and fb_url not in kuwo_retried:
                            kuwo_retried.add(fb_url)
                            current_url = fb_url
                            continue
                    if _should_trip_gateway_host_error(exc):
                        trip_music_node(current_url, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                    raise

        sess = self._get_http_session()
        for _attempt in range(2):
            try:
                with sess.get(current_url, headers=headers, timeout=timeout, stream=True) as resp:
                    status = int(getattr(resp, "status_code", getattr(resp, "status", 200)) or 200)
                    if _is_gateway_circuit_trip_status(status):
                        trip_music_node(current_url, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                        raise requests.HTTPError(f"HTTP {status}", response=resp)
                    if status >= 400:
                        raise requests.HTTPError(f"HTTP {status}", response=resp)
                    buf = bytearray()
                    iter_fn = getattr(resp, "iter_content", None)
                    if callable(iter_fn):
                        for chunk in iter_fn(chunk_size=16384):
                            if not chunk:
                                continue
                            buf.extend(chunk)
                            if len(buf) >= max_bytes:
                                del buf[max_bytes:]
                                break
                    else:
                        raw_body = resp.content[:max_bytes] if hasattr(resp, "content") else resp.read(max_bytes)
                        if raw_body:
                            buf.extend(raw_body)
                    return bytes(buf)
            except (requests.exceptions.SSLError, ssl.SSLError) as ssl_exc:
                if is_kuwo_sycdn_san_error(current_url, ssl_exc):
                    fb_url = kuwo_sycdn_http_fallback_url(current_url)
                    if fb_url and fb_url not in kuwo_retried:
                        kuwo_retried.add(fb_url)
                        current_url = fb_url
                        continue
                raise
            except requests.HTTPError as exc:
                st = _extract_gateway_http_status(exc)
                if _is_gateway_circuit_trip_status(st):
                    trip_music_node(current_url, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                raise
            except Exception as exc:
                if is_kuwo_sycdn_san_error(current_url, exc):
                    fb_url = kuwo_sycdn_http_fallback_url(current_url)
                    if fb_url and fb_url not in kuwo_retried:
                        kuwo_retried.add(fb_url)
                        current_url = fb_url
                        continue
                if _should_trip_gateway_host_error(exc):
                    trip_music_node(current_url, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                raise
        return b""

    def _http_json_get(self, url: str, *, referer: str = "", timeout: float = 3.5) -> object:
        raw = self._http_raw_get(url, referer=referer, timeout=timeout, max_bytes=256 * 1024)
        return json.loads(raw.decode("utf-8", errors="replace"))

    def _remember_preview_url(self, track_id: str, url: str) -> None:
        if not track_id or not _is_valid_stream_url(url):
            return
        with self._preview_lock:
            if len(self._preview_urls) > 2048:
                self._preview_urls.clear()
            self._preview_urls[track_id] = url

    def _get_preview_url(self, track_id: str) -> str:
        with self._preview_lock:
            return self._preview_urls.get(track_id, "")

    def search_public_metadata(
        self,
        query: str,
        *,
        sources: tuple[str, ...] = ("deezer", "itunes"),
        limit: int = 10,
        stop=None,
        http_get=None,
    ) -> list[FreeMusicTrack]:
        """Query Deezer Public Search (858ms) & iTunes High-Res Metadata for artwork, duration & preview fallback."""
        q = str(query or "").strip()
        if not q or _is_cancelled(stop):
            return []
        getter = http_get or self._http_json_get
        cap = max(1, min(int(limit or 10), 30))
        tracks: list[FreeMusicTrack] = []

        if "deezer" in sources and not is_music_node_tripped(_DEEZER_SEARCH_ENDPOINT) and not _is_cancelled(stop):
            try:
                dz_url = _DEEZER_SEARCH_ENDPOINT + "?" + urlencode({"q": q[:128], "limit": cap})
                dz_data = getter(dz_url, referer="https://www.deezer.com/", timeout=2.2)
                for row in (dz_data.get("data") or []) if isinstance(dz_data, dict) else ():
                    if not isinstance(row, dict):
                        continue
                    tid = str(row.get("id") or "").strip()
                    title = str(row.get("title") or row.get("title_short") or "").strip()
                    if not tid.isdigit() or not title:
                        continue
                    artist_obj = row.get("artist") if isinstance(row.get("artist"), dict) else {}
                    album_obj = row.get("album") if isinstance(row.get("album"), dict) else {}
                    artist = str(artist_obj.get("name") or "").strip()
                    album = str(album_obj.get("title") or "").strip()
                    cov = _upgrade_cover_url(
                        album_obj.get("cover_xl")
                        or album_obj.get("cover_big")
                        or album_obj.get("cover_medium")
                        or artist_obj.get("picture_xl")
                        or ""
                    )
                    dur_val = row.get("duration")
                    dur_s = int(dur_val) if isinstance(dur_val, (int, float)) and dur_val > 0 else 0
                    preview = str(row.get("preview") or "").strip()
                    full_id = f"deezer:{tid}"
                    if _is_valid_stream_url(preview):
                        self._remember_preview_url(full_id, preview)
                    tracks.append(
                        FreeMusicTrack(
                            track_id=full_id,
                            source="deezer",
                            rid=tid,
                            title=title,
                            artist=artist,
                            album=album,
                            duration_s=dur_s,
                            cover_url=cov,
                            source_label="Deezer",
                            quality_hint="MP3 试听",
                        )
                    )
            except Exception:
                pass

        if "itunes" in sources and not is_music_node_tripped(_ITUNES_SEARCH_ENDPOINT) and not _is_cancelled(stop):
            try:
                it_url = _ITUNES_SEARCH_ENDPOINT + "?" + urlencode(
                    {"term": q[:128], "media": "music", "entity": "song", "limit": cap}
                )
                it_data = getter(it_url, referer="https://music.apple.com/", timeout=2.4)
                for row in (it_data.get("results") or []) if isinstance(it_data, dict) else ():
                    if not isinstance(row, dict):
                        continue
                    tid = str(row.get("trackId") or "").strip()
                    title = str(row.get("trackName") or row.get("trackCensoredName") or "").strip()
                    if not tid.isdigit() or not title:
                        continue
                    artist = str(row.get("artistName") or "").strip()
                    album = str(row.get("collectionName") or "").strip()
                    cov = _upgrade_cover_url(row.get("artworkUrl100") or row.get("artworkUrl60") or "")
                    dur_ms = row.get("trackTimeMillis")
                    dur_s = (
                        int(dur_ms) // 1000
                        if isinstance(dur_ms, (int, float)) and not isinstance(dur_ms, bool) and dur_ms > 0
                        else 0
                    )
                    preview = str(row.get("previewUrl") or "").strip()
                    full_id = f"itunes:{tid}"
                    if _is_valid_stream_url(preview):
                        self._remember_preview_url(full_id, preview)
                    tracks.append(
                        FreeMusicTrack(
                            track_id=full_id,
                            source="itunes",
                            rid=tid,
                            title=title,
                            artist=artist,
                            album=album,
                            duration_s=dur_s,
                            cover_url=cov,
                            source_label="iTunes",
                            quality_hint="AAC 试听",
                        )
                    )
            except Exception:
                pass

        return tracks

    @staticmethod
    def _enrich_tracks_with_public_metadata(
        primary_tracks: list[FreeMusicTrack],
        metadata_tracks: list[FreeMusicTrack],
    ) -> list[FreeMusicTrack]:
        """Backfill missing HD cover_url, album, and duration_s from Deezer / iTunes matches."""
        if not primary_tracks or not metadata_tracks:
            return primary_tracks
        by_pair: dict[tuple[str, str], FreeMusicTrack] = {}
        by_title: dict[str, FreeMusicTrack] = {}
        for m in metadata_tracks:
            bt = _compute_base_title(m.title)
            na = _normalize(m.artist)
            if not bt:
                continue
            if na and (bt, na) not in by_pair:
                by_pair[(bt, na)] = m
            if bt not in by_title:
                by_title[bt] = m

        enriched: list[FreeMusicTrack] = []
        for tr in primary_tracks:
            if tr.cover_url and tr.album and tr.duration_s > 0:
                enriched.append(tr)
                continue
            bt = _compute_base_title(tr.title)
            na = _normalize(tr.artist)
            ref = by_pair.get((bt, na)) if (bt and na) else None
            if ref is None and bt:
                cand = by_title.get(bt)
                if cand is not None:
                    ca = _normalize(cand.artist)
                    if not na or not ca or na in ca or ca in na:
                        ref = cand
            if ref is None:
                enriched.append(tr)
                continue
            enriched.append(
                replace(
                    tr,
                    cover_url=tr.cover_url or ref.cover_url,
                    album=tr.album or ref.album,
                    duration_s=tr.duration_s if tr.duration_s > 0 else ref.duration_s,
                )
            )
        return enriched

    def _load_lma_card_tracks(
        self,
        card: FreePlaylistCard,
        *,
        limit: int = 30,
        stop=None,
        http_get=None,
    ) -> list[FreeMusicTrack]:
        """Load real playable FLAC live concert tracks from Internet Archive Live Music Archive (collection:etree)."""
        q = (card.seed_query or card.title or "Acoustic Live").strip()
        if not q or _is_cancelled(stop):
            return []
        getter = http_get or self._http_json_get
        literal = '"' + q.replace("\\", "\\\\").replace('"', '\\"') + '"'
        ia_q = (
            f"collection:(etree) AND mediatype:audio "
            f"AND (title:({literal}) OR creator:({literal}) OR subject:({literal})) "
            f"AND (format:Flac OR format:\"24bit Flac\")"
        )
        search_url = _IA_SEARCH_ENDPOINT + "?" + urlencode(
            [
                ("q", ia_q),
                ("rows", 4),
                ("page", 1),
                ("output", "json"),
                ("fl[]", "identifier"),
                ("fl[]", "title"),
                ("fl[]", "creator"),
            ]
        )
        search_data = getter(search_url, referer="https://archive.org/", timeout=4.0)
        docs = ((search_data.get("response") or {}).get("docs") or []) if isinstance(search_data, dict) else []
        tracks: list[FreeMusicTrack] = []
        seen_urls: set[str] = set()
        for doc in docs[:4]:
            if _is_cancelled(stop) or len(tracks) >= limit:
                break
            if not isinstance(doc, dict):
                continue
            ident = str(doc.get("identifier") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}", ident):
                continue
            show_title = str(doc.get("title") or ident).strip()
            creator_raw = doc.get("creator")
            if isinstance(creator_raw, list):
                artist = " / ".join(str(c).strip() for c in creator_raw if str(c).strip())
            else:
                artist = str(creator_raw or "Live Music Archive").strip()
            cover_url = f"https://archive.org/services/img/{quote(ident, safe='')}"
            try:
                meta_data = getter(
                    f"{_IA_METADATA_ENDPOINT}/{quote(ident, safe='')}",
                    referer="https://archive.org/",
                    timeout=4.0,
                )
            except Exception:
                continue
            if not isinstance(meta_data, dict):
                continue
            files = meta_data.get("files") if isinstance(meta_data.get("files"), list) else []
            # Prefer original .flac files first, then .mp3 fallback if needed
            flac_files = [
                f for f in files
                if isinstance(f, dict) and str(f.get("name") or "").lower().endswith(".flac")
            ]
            chosen_files = flac_files or [
                f for f in files
                if isinstance(f, dict) and str(f.get("name") or "").lower().endswith(".mp3")
            ]
            for fobj in chosen_files:
                if len(tracks) >= limit:
                    break
                fname = str(fobj.get("name") or "").strip()
                if not fname or ".." in fname or "\\" in fname or fname.startswith("/"):
                    continue
                encoded_parts = "/".join(quote(part, safe="") for part in fname.split("/") if part)
                dl_url = f"https://archive.org/download/{quote(ident, safe='')}/{encoded_parts}"
                if not _is_valid_stream_url(dl_url) or dl_url in seen_urls:
                    continue
                seen_urls.add(dl_url)
                t_title = str(fobj.get("title") or Path(fname).stem).strip() or Path(fname).stem
                raw_len = str(fobj.get("length") or "").strip()
                dur_s = _parse_itunes_duration(raw_len.split(".")[0]) if raw_len else 0
                is_flac = fname.lower().endswith(".flac")
                digest = hashlib.sha1(dl_url.encode("utf-8", errors="ignore")).hexdigest()[:16]
                tracks.append(
                    FreeMusicTrack(
                        track_id=f"ia_lma:{digest}",
                        source="ia_lma",
                        rid=dl_url,
                        title=t_title[:160],
                        artist=artist[:120],
                        album=show_title[:120],
                        duration_s=dur_s,
                        cover_url=cover_url,
                        source_label="IA 现场无损",
                        quality_hint="FLAC" if is_flac else "MP3",
                    )
                )
        return tracks

    def _search_qq_fallback(
        self,
        query: str,
        *,
        limit: int = 20,
        stop=None,
        http_get=None,
    ) -> list[FreeMusicTrack]:
        """Fallback QQ Music catalogue search via smartbox + public Meting index when musicu returns empty."""
        q = str(query or "").strip()
        if not q or _is_cancelled(stop):
            return []
        getter = http_get or self._http_json_get
        tracks: list[FreeMusicTrack] = []
        seen_mids: set[str] = set()

        # 1. Fast QQ smartbox_new.fcg (~280ms)
        try:
            sb_url = _QQ_SMARTBOX_ENDPOINT + "?" + urlencode(
                {"key": q[:128], "format": "json", "inCharset": "utf8", "outCharset": "utf-8"}
            )
            sb_data = getter(sb_url, referer="https://y.qq.com/", timeout=3.0)
            data_obj = sb_data.get("data") if isinstance(sb_data, dict) else None
            album_items = (
                ((data_obj.get("album") or {}).get("itemlist") or [])
                if isinstance(data_obj, dict)
                else []
            )
            singer_cover: dict[str, tuple[str, str]] = {}
            for alb in album_items:
                if not isinstance(alb, dict):
                    continue
                amid = str(alb.get("mid") or "").strip()
                aname = str(alb.get("name") or "").strip()
                asinger = str(alb.get("singer") or "").strip()
                if re.fullmatch(r"[A-Za-z0-9]{8,32}", amid):
                    cov = f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{amid}.jpg"
                    if asinger and asinger not in singer_cover:
                        singer_cover[asinger] = (aname, cov)
            song_items = (
                ((data_obj.get("song") or {}).get("itemlist") or [])
                if isinstance(data_obj, dict)
                else []
            )
            for row in song_items:
                if not isinstance(row, dict) or len(tracks) >= limit:
                    continue
                mid = str(row.get("mid") or "").strip()
                name = str(row.get("name") or "").strip()
                singer = str(row.get("singer") or "").strip()
                if not re.fullmatch(r"[A-Za-z0-9]{8,32}", mid) or not name or mid in seen_mids:
                    continue
                seen_mids.add(mid)
                alb_name, cov_url = singer_cover.get(singer, ("", ""))
                tracks.append(
                    FreeMusicTrack(
                        track_id=f"qq:{mid}",
                        source="qq",
                        rid=mid,
                        title=name,
                        artist=singer,
                        album=alb_name,
                        cover_url=cov_url,
                        source_label="QQ音乐",
                        quality_hint="FLAC",
                    )
                )
        except Exception:
            pass

        if len(tracks) >= min(limit, 8) or _is_cancelled(stop):
            return tracks[:limit]

        # 2. Public Meting multi-node tencent search supplement (explicit server=tencent)
        mt_rows = self._fetch_meting_rows(
            server="tencent",
            req_type="search",
            item_id=q[:128],
            stop=stop,
            http_get=getter,
            timeout=2.6,
            endpoints=(_IMETO_SEARCH_ENDPOINT, *_METING_ENDPOINTS),
        )
        for tr in self._meting_rows_to_tracks(mt_rows, server="tencent", limit=limit):
            if len(tracks) >= limit:
                break
            if tr.rid in seen_mids:
                continue
            seen_mids.add(tr.rid)
            tracks.append(tr)

        return tracks[:limit]

    def search_tracks(
        self,
        keyword: str,
        *,
        source_filter: str = "all",
        limit: int = 36,
        stop=None,
        federated_timeout_s: float | None = None,
        first_wave_grace_s: float | None = None,
        on_first_wave=None,
        http_get=None,
    ) -> list[FreeMusicTrack]:
        """Search tracks across 5+ active sources in parallel with <1.0s first-wave fast return."""
        query = str(keyword or "").strip()
        cap = max(1, min(int(limit or 36), 200))
        if not query or _is_cancelled(stop):
            return []

        if _is_playlist_input(query):
            try:
                return self._load_playlist_url(query, limit=cap, stop=stop, http_get=http_get)
            except Exception:
                return []

        flt = _normalize_source(source_filter or "all")
        if flt in ("lma", "live_flac", "archive_flac"):
            flt = "ia_lma"

        if flt in ("deezer", "itunes"):
            providers = self._providers_by_source()
            if flt not in providers:
                direct_meta = self.search_public_metadata(
                    query, sources=(flt,), limit=cap, stop=stop, http_get=http_get
                )
                return deduplicate_and_rank_tracks(direct_meta, query=query, strict_unique_title=False)[:cap]

        if flt == "meting":
            mt_rows = self._fetch_meting_rows(
                server="netease",
                req_type="search",
                item_id=query[:128],
                stop=stop,
                http_get=http_get,
                timeout=2.4,
            )
            mt_tracks = self._meting_rows_to_tracks(mt_rows, server="netease", limit=cap)
            return deduplicate_and_rank_tracks(mt_tracks, query=query, strict_unique_title=False)[:cap]

        if flt in ("qq", "wy", "kw", "kg", "mg", "deezer", "itunes", "ia_lma"):
            target_sources: tuple[str, ...] = (flt,)
        else:
            target_sources = ("qq", "wy", "kw", "kg", "mg", "ia_lma", "itunes", "deezer")

        providers = self._providers_by_source()
        active: list[tuple[str, object]] = [(src, providers[src]) for src in target_sources if src in providers]

        has_live_builtin = any(self._is_live_builtin_provider(prov) for _, prov in active)
        # Skip eager playback-only 30s preview lanes (Deezer/iTunes) & redundant Meting search
        # when primary full-track providers are active; keep explicit http_get & empty-result failover.
        include_live_extras = (flt in ("", "all")) and (
            http_get is not None or (has_live_builtin and not active)
        )

        if not active and not include_live_extras:
            return []

        total_lanes = len(active) + (2 if include_live_extras else 0)
        per_source_limit = min(30, max(12, cap if total_lanes <= 1 else (cap + 1) // 2))
        by_source: dict[str, list[FreeMusicTrack]] = {src: [] for src, _ in active}
        metadata_supplement: list[FreeMusicTrack] = []
        wall_budget = (
            float(federated_timeout_s)
            if federated_timeout_s is not None
            else _FEDERATED_SEARCH_TIMEOUT_S
        )
        grace_s = (
            max(0.05, float(first_wave_grace_s))
            if first_wave_grace_s is not None
            else _FIRST_WAVE_GRACE_S
        )
        src_timeout = min(_PER_SOURCE_SEARCH_TIMEOUT_S, max(0.35, wall_budget))

        lane_cancel_ev = threading.Event()

        def _lane_cancelled() -> bool:
            return lane_cancel_ev.is_set() or _is_cancelled(stop)

        def _query_one(src: str, prov) -> tuple[str, list[FreeMusicTrack]]:
            if _lane_cancelled():
                return src, []
            if src == "kw" and is_music_node_tripped(KUWO_SEARCH_HOST):
                return src, []
            out: list[FreeMusicTrack] = []
            try:
                page = prov.search(
                    query,
                    limit=per_source_limit,
                    cancel=_lane_cancelled,
                    timeout=src_timeout,
                    proxy=self._proxy,
                )
                for item in getattr(page, "items", ()) or ():
                    if _lane_cancelled():
                        break
                    track = _catalog_item_to_track(item)
                    if track is not None:
                        out.append(track)
            except Exception as exc:
                if src == "kw" and _should_trip_gateway_host_error(exc):
                    trip_music_node(KUWO_SEARCH_HOST, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                out = []
            if (
                not out
                and not _lane_cancelled()
                and src == "qq"
                and (self._is_live_builtin_provider(prov) or http_get is not None)
            ):
                out = self._search_qq_fallback(query, limit=per_source_limit, stop=_lane_cancelled, http_get=http_get)
            return src, out

        def _query_meting_lane() -> tuple[str, list[FreeMusicTrack]]:
            if _lane_cancelled():
                return "meting", []
            rows = self._fetch_meting_rows(
                server="netease",
                req_type="search",
                item_id=query[:128],
                stop=_lane_cancelled,
                http_get=http_get,
                timeout=min(2.2, src_timeout),
            )
            return "meting", self._meting_rows_to_tracks(rows, server="netease", limit=per_source_limit)

        def _query_public_meta_lane() -> tuple[str, list[FreeMusicTrack]]:
            if _lane_cancelled():
                return "__meta__", []
            rows = self.search_public_metadata(
                query,
                sources=("deezer", "itunes"),
                limit=min(10, per_source_limit),
                stop=_lane_cancelled,
                http_get=http_get,
            )
            return "__meta__", rows

        if total_lanes == 1 and len(active) == 1:
            src, prov = active[0]
            _, rows = _query_one(src, prov)
            by_source[src] = rows
        else:
            pool = ThreadPoolExecutor(max_workers=max(2, min(10, total_lanes)))
            pending = set()
            try:
                futs = {pool.submit(_query_one, src, prov): src for src, prov in active}
                if include_live_extras:
                    by_source.setdefault("meting", [])
                    futs[pool.submit(_query_meting_lane)] = "meting"
                    futs[pool.submit(_query_public_meta_lane)] = "__meta__"

                pending = set(futs.keys())
                meta_lane_names = (
                    frozenset(("__meta__", "deezer", "itunes"))
                    if flt not in ("deezer", "itunes")
                    else frozenset(("__meta__",))
                )
                primary_futs = {fut for fut, s_name in futs.items() if s_name not in meta_lane_names}
                if not primary_futs:
                    primary_futs = set(futs.keys())

                hard_deadline = time.monotonic() + wall_budget
                effective_deadline = hard_deadline
                first_wave_emitted = False
                non_empty_primary_sources = 0
                collected_primary_tracks = 0
                primary_tracks_missing_meta = 0
                min_sources_for_quorum = min(2, max(1, len(primary_futs)))

                while pending:
                    now = time.monotonic()
                    rem = effective_deadline - now
                    if rem <= 0 or _is_cancelled(stop):
                        lane_cancel_ev.set()
                        break
                    wait_to = min(rem, 0.04) if stop is not None else rem
                    done, pending = wait(pending, timeout=wait_to, return_when=FIRST_COMPLETED)
                    if not done:
                        if _is_cancelled(stop) or time.monotonic() >= effective_deadline:
                            lane_cancel_ev.set()
                            break
                        continue
                    for fut in done:
                        try:
                            src, rows = fut.result()
                        except Exception:
                            continue
                        if src == "__meta__":
                            metadata_supplement.extend(rows)
                            continue
                        by_source[src] = rows
                        if rows and fut in primary_futs:
                            non_empty_primary_sources += 1
                            collected_primary_tracks += len(rows)
                            primary_tracks_missing_meta += sum(
                                1 for tr in rows if not (tr.cover_url and tr.album and tr.duration_s > 0)
                            )

                    if not first_wave_emitted and collected_primary_tracks > 0:
                        first_wave_emitted = True
                        if callable(on_first_wave):
                            try:
                                snapshot: list[FreeMusicTrack] = []
                                for s_key in sorted(by_source.keys(), key=lambda s: _SOURCE_RANK.get(s, 99)):
                                    snapshot.extend(by_source[s_key])
                                on_first_wave(
                                    deduplicate_and_rank_tracks(snapshot, query=query, strict_unique_title=False)[:cap]
                                )
                            except Exception:
                                pass

                    pending_primary = pending & primary_futs
                    if not pending_primary and collected_primary_tracks > 0:
                        lane_cancel_ev.set()
                        break

                    if non_empty_primary_sources >= min_sources_for_quorum or collected_primary_tracks >= min(cap, 10):
                        grace_deadline = time.monotonic() + min(grace_s, wall_budget)
                        if grace_deadline < effective_deadline:
                            effective_deadline = grace_deadline
            finally:
                lane_cancel_ev.set()
                for fut in pending:
                    fut.cancel()
                pool.shutdown(wait=False, cancel_futures=True)

        if _is_cancelled(stop):
            return []

        # Separate primary full-stream sources from public preview/metadata sources
        meta_pool = list(metadata_supplement)
        for m_src in ("itunes", "deezer"):
            if m_src in by_source and flt not in ("itunes", "deezer"):
                meta_pool.extend(by_source[m_src])

        ordered_sources = sorted(by_source.keys(), key=lambda s: _SOURCE_RANK.get(s, 99))
        primary_combined: list[FreeMusicTrack] = []
        preview_combined: list[FreeMusicTrack] = []
        for src in ordered_sources:
            if src in ("itunes", "deezer") and flt not in ("itunes", "deezer"):
                preview_combined.extend(by_source[src])
            else:
                primary_combined.extend(by_source[src])

        if not primary_combined and flt in ("", "all") and has_live_builtin and not include_live_extras and not _is_cancelled(stop):
            # All primary full-track providers missed: on-demand Meting failover only when needed.
            try:
                fallback_rows = self._fetch_meting_rows(
                    server="netease",
                    req_type="search",
                    item_id=query[:128],
                    stop=stop,
                    http_get=http_get,
                    timeout=min(2.2, src_timeout),
                )
                primary_combined.extend(
                    self._meting_rows_to_tracks(fallback_rows, server="netease", limit=per_source_limit)
                )
            except Exception:
                pass

        if primary_combined:
            combined = (
                self._enrich_tracks_with_public_metadata(primary_combined, meta_pool)
                if meta_pool
                else primary_combined
            )
        else:
            combined = preview_combined or list(metadata_supplement)

        ranked = deduplicate_and_rank_tracks(
            combined,
            query=query,
            strict_unique_title=False,
            attach_candidates=True,
        )
        return ranked[:cap]

    # ---- stream verification, live clusters, synthetic-ID bypass & universal fallback ----

    def _should_probe_stream(self, verify_streams: bool | None = None) -> bool:
        if verify_streams is not None:
            return bool(verify_streams)
        if self._verify_streams is not None:
            return bool(self._verify_streams)
        if not os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("COZONE_LIVE_AUDIT") == "1":
            return True
        if "_probe_audio_url" in self.__dict__ or type(self)._probe_audio_url is not FreeMusicHub._probe_audio_url:
            return True
        mod = _load_live_clusters_module()
        if mod is not None:
            fn = getattr(mod, "verify_full_audio_stream", None)
            if callable(fn) and (
                getattr(mod, "__file__", None) is None
                or getattr(fn, "__module__", "") != "cozone.core.music_live_clusters"
            ):
                return True
        return False

    def _should_use_live_clusters(self) -> bool:
        if self._enable_live_clusters is not None:
            return bool(self._enable_live_clusters)
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            return True
        if self._gateway is None:
            return True
        if (
            "_resolve_live_clusters" in self.__dict__
            or type(self)._resolve_live_clusters is not FreeMusicHub._resolve_live_clusters
        ):
            return True
        mod = sys.modules.get("cozone.core.music_live_clusters")
        if mod is not None:
            fn = getattr(mod, "resolve_via_live_lossless_clusters", None)
            if callable(fn) and (
                getattr(mod, "__file__", None) is None
                or getattr(fn, "__module__", "") != "cozone.core.music_live_clusters"
            ):
                return True
        return False

    def _should_use_universal_fallback(self) -> bool:
        if self._enable_universal_fallback is not None:
            return bool(self._enable_universal_fallback)
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            return True
        if self._gateway is None:
            return True
        if (
            "_resolve_universal_fallback" in self.__dict__
            or type(self)._resolve_universal_fallback is not FreeMusicHub._resolve_universal_fallback
        ):
            return True
        mod = sys.modules.get("cozone.core.music_ytdlp_fallback")
        if mod is not None:
            fn = getattr(mod, "resolve_via_universal_fallback", None)
            if callable(fn) and (
                getattr(mod, "__file__", None) is None
                or getattr(fn, "__module__", "") != "cozone.core.music_ytdlp_fallback"
            ):
                return True
        return False

    def _probe_audio_url(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        min_bytes: int | None = None,
        timeout: float = 2.5,
    ) -> tuple[bool, dict[str, object]]:
        """Probe stream URL with HTTP Range bytes=0-63, rejecting RS02/404/0B/trial clips."""
        threshold = _get_min_full_track_bytes() if min_bytes is None else max(0, int(min_bytes))
        if is_trial_or_invalid_stream_url(url) or not _is_valid_extra_resolver_url(url):
            return False, {"total_bytes": 0, "codec": "", "content_type": "", "status": 0}
        # Trusted local loopback proxies (127.0.0.1:<ephemeral>) must bypass both public-only
        # remote cluster verifiers and any external HTTP proxy.
        if not _is_valid_stream_url(url):
            return _probe_audio_url_fallback(
                url,
                headers=headers,
                proxy=None,
                min_bytes=threshold,
                timeout=timeout,
                session=self._get_http_session_for_probe(loopback=True),
            )
        mod = _load_live_clusters_module()
        if mod is not None and self._custom_http_session is None:
            verifier = getattr(mod, "verify_full_audio_stream", None)
            mocked_verifier = callable(verifier) and (
                getattr(mod, "__file__", None) is None
                or getattr(verifier, "__module__", "") != "cozone.core.music_live_clusters"
            )
            if mocked_verifier:
                try:
                    ok, meta = verifier(
                        url,
                        headers=headers,
                        proxy=self._proxy,
                        min_bytes=threshold,
                        timeout=timeout,
                    )
                    meta_dict = dict(meta) if isinstance(meta, dict) else {}
                except Exception as exc:
                    if is_kuwo_sycdn_san_error(url, exc):
                        fb_url = kuwo_sycdn_http_fallback_url(url)
                        if fb_url:
                            with suppress(Exception):
                                fb_ok, fb_meta = verifier(
                                    fb_url,
                                    headers=headers,
                                    proxy=self._proxy,
                                    min_bytes=threshold,
                                    timeout=timeout,
                                )
                                fb_dict = dict(fb_meta) if isinstance(fb_meta, dict) else {}
                                if fb_ok:
                                    fb_dict["resolved_url"] = fb_url
                                    fb_dict["kuwo_san_fallback"] = True
                                    return True, fb_dict
                        return False, {
                            "total_bytes": 0,
                            "codec": "",
                            "content_type": "",
                            "status": 0,
                            "reason": "kuwo_sycdn_san_fallback_failed",
                            "kuwo_san_fallback": True,
                        }
                    reason = "ssl_error" if is_tls_san_mismatch_error(exc) else "probe_error"
                    return False, {"total_bytes": 0, "codec": "", "content_type": "", "status": 0, "reason": reason}
                if ok:
                    return True, meta_dict
                if (
                    int(meta_dict.get("status") or 0) == 0
                    and url.strip().lower().startswith("https://")
                    and is_kuwo_sycdn_san_host(url)
                ):
                    fb_url = kuwo_sycdn_http_fallback_url(url)
                    if fb_url:
                        with suppress(Exception):
                            fb_ok, fb_meta = verifier(
                                fb_url,
                                headers=headers,
                                proxy=self._proxy,
                                min_bytes=threshold,
                                timeout=timeout,
                            )
                            fb_dict = dict(fb_meta) if isinstance(fb_meta, dict) else {}
                            if fb_ok:
                                fb_dict["resolved_url"] = fb_url
                                fb_dict["kuwo_san_fallback"] = True
                                return True, fb_dict
                return False, meta_dict
        return _probe_audio_url_fallback(
            url,
            headers=headers,
            proxy=self._proxy,
            min_bytes=threshold,
            timeout=timeout,
            session=self._get_http_session_for_probe(),
        )

    def _verify_stream(
        self,
        stream: ResolvedStream | None,
        *,
        track: FreeMusicTrack | None = None,
        allow_loopback: bool = False,
        force_probe: bool = False,
        declared_size_bytes: int | None = None,
        verify_streams: bool | None = None,
        stop=None,
    ) -> ResolvedStream | None:
        """Strictly reject RS02 18s trial clips, /404, 0-byte, and <1.2MB VIP previews."""
        if stream is None or _is_cancelled(stop):
            return None
        url = str(getattr(stream, "url", "") or "").strip()
        if is_trial_or_invalid_stream_url(url):
            return None
        if allow_loopback:
            if not _is_valid_extra_resolver_url(url):
                return None
        else:
            if not _is_valid_stream_url(url):
                return None

        min_bytes = _min_bytes_for_track(track)
        if declared_size_bytes is not None and not isinstance(declared_size_bytes, bool):
            try:
                sz = int(declared_size_bytes)
            except (TypeError, ValueError):
                sz = None
            if sz is not None and 0 <= sz < min_bytes:
                return None

        if force_probe or self._should_probe_stream(verify_streams):
            hdrs = _coerce_headers(getattr(stream, "headers", None))
            ok, meta = self._probe_audio_url(url, headers=hdrs, min_bytes=min_bytes, timeout=2.5)
            if not ok:
                return None
            if isinstance(meta, dict):
                st = meta.get("status")
                if isinstance(st, int) and st not in (0, 200, 206):
                    return None
                tb = meta.get("total_bytes")
                if isinstance(tb, (int, float)) and not isinstance(tb, bool):
                    tb_int = int(tb)
                    if 0 < tb_int < min_bytes:
                        return None
                    if st == 200 and tb_int == 0 and meta.get("reason") == "empty_body":
                        return None
                resolved_url = str(meta.get("resolved_url") or "").strip()
                if resolved_url and resolved_url != url:
                    if is_trial_or_invalid_stream_url(resolved_url):
                        return None
                    valid_fb = (
                        _is_valid_extra_resolver_url(resolved_url)
                        if allow_loopback
                        else _is_valid_stream_url(resolved_url)
                    )
                    if not valid_fb:
                        return None
                    stream = replace(stream, url=resolved_url)
        return stream

    def _normalize_cluster_dict(
        self,
        raw: object,
        requested_tier: str,
        default_source: str,
        *,
        fallback_used: bool = True,
        allow_loopback: bool = False,
    ) -> tuple[ResolvedStream | None, int | None]:
        if raw is None:
            return None, None
        if isinstance(raw, ResolvedStream):
            valid = _is_valid_extra_resolver_url(raw.url) if allow_loopback else _is_valid_stream_url(raw.url)
            return (raw, None) if valid else (None, None)
        if not isinstance(raw, dict):
            return None, None
        url = str(raw.get("url") or raw.get("stream_url") or "").strip()
        valid = _is_valid_extra_resolver_url(url) if allow_loopback else _is_valid_stream_url(url)
        if not valid:
            return None, None
        hdrs = _coerce_headers(raw.get("headers"))
        src = _normalize_source(str(raw.get("source") or default_source or "wy"))
        req_q = str(raw.get("actual_quality") or raw.get("quality") or requested_tier or "lossless").strip().lower()
        if raw.get("is_dsd"):
            req_q = "dsd_master"
        desc = _describe_resolved_stream(
            url,
            req_q,
            src,
            fallback_used=bool(raw.get("fallback_used", fallback_used)),
            headers=hdrs,
        )
        codec = str(raw.get("codec") or desc.codec).strip().lower()
        badge = str(raw.get("badge_text") or raw.get("spec_badge") or desc.badge_text).strip()
        src_label = str(raw.get("source_label") or _source_label(src)).strip()
        actual_q = req_q if req_q in ("dsd_master", "jymaster", "hires", "lossless", "exhigh", "standard") else desc.actual_quality
        if codec in ("mp3", "aac", "m4a", "ogg", "opus") and actual_q in LOSSLESS_QUALITY_SET:
            actual_q = "exhigh"
        declared_sz: int | None = None
        for k in ("total_bytes", "size_bytes"):
            val = raw.get(k)
            if val is not None and not isinstance(val, bool):
                try:
                    declared_sz = int(val)
                    break
                except (TypeError, ValueError):
                    pass
        stream = ResolvedStream(
            url=url,
            actual_quality=actual_q,
            badge_text=badge,
            codec=codec,
            source=src,
            source_label=src_label,
            fallback_used=bool(raw.get("fallback_used", fallback_used)),
            headers=hdrs,
        )
        return stream, declared_sz

    def _resolve_live_clusters(
        self,
        track: FreeMusicTrack,
        quality: str,
        *,
        use_rid: bool = True,
        stop=None,
    ) -> dict[str, object] | ResolvedStream | None:
        mod = _load_live_clusters_module()
        if mod is None:
            return None
        fn = getattr(mod, "resolve_via_live_lossless_clusters", None)
        if not callable(fn):
            return None
        src = _normalize_source(track.source) if use_rid else ""
        rid = str(track.rid or "").strip() if use_rid else ""
        if is_synthetic_track_id(src, rid):
            src, rid = "", ""
        # Reuse a verified numeric NetEase ID from attached candidates when primary isn't NetEase
        # so Bileizhen & OiAPI Music_163 skip extra find_netease_id() network round-trips.
        if use_rid and src != "wy":
            for cand in getattr(track, "candidate_tracks", ()) or ():
                if not isinstance(cand, FreeMusicTrack):
                    continue
                c_src = _normalize_source(cand.source)
                c_rid = str(cand.rid or "").strip()
                if c_src == "wy" and c_rid.isascii() and c_rid.isdigit() and not is_synthetic_track_id(c_src, c_rid):
                    src, rid = "wy", c_rid
                    break
        try:
            return fn(
                track.title,
                track.artist,
                source=src,
                rid=rid,
                quality=quality,
                proxy=self._proxy,
                stop=stop,
            )
        except Exception:
            return None

    def _try_resolve_via_live_clusters(
        self,
        track: FreeMusicTrack,
        quality: str,
        *,
        use_rid: bool = True,
        stop=None,
        verify_streams: bool | None = None,
    ) -> ResolvedStream | None:
        if _is_cancelled(stop):
            return None
        raw = self._resolve_live_clusters(track, quality, use_rid=use_rid, stop=stop)
        if raw is None or _is_cancelled(stop):
            return None
        stream, declared_sz = self._normalize_cluster_dict(
            raw,
            quality,
            _normalize_source(track.source) or "wy",
            fallback_used=True,
            allow_loopback=False,
        )
        return self._verify_stream(
            stream,
            track=track,
            allow_loopback=False,
            declared_size_bytes=declared_sz,
            verify_streams=verify_streams,
            stop=stop,
        )

    def _resolve_universal_fallback(
        self,
        track: FreeMusicTrack,
        *,
        stop=None,
    ) -> dict[str, object] | ResolvedStream | None:
        mod = _load_ytdlp_fallback_module()
        if mod is None:
            return None
        fn = getattr(mod, "resolve_via_universal_fallback", None)
        if not callable(fn):
            return None
        try:
            return fn(
                track.title,
                track.artist,
                duration_hint_s=int(getattr(track, "duration_s", 0) or 0),
                proxy=self._proxy,
                stop=stop,
            )
        except Exception:
            return None

    def _try_resolve_via_universal_fallback(
        self,
        track: FreeMusicTrack,
        *,
        stop=None,
        verify_streams: bool | None = None,
    ) -> ResolvedStream | None:
        if _is_cancelled(stop):
            return None
        if not (str(track.title or "").strip() or str(track.artist or "").strip()):
            return None
        raw = self._resolve_universal_fallback(track, stop=stop)
        if raw is None or _is_cancelled(stop):
            return None
        stream, declared_sz = self._normalize_cluster_dict(
            raw,
            "exhigh",
            "yt_dlp",
            fallback_used=True,
            allow_loopback=True,
        )
        return self._verify_stream(
            stream,
            track=track,
            allow_loopback=True,
            declared_size_bytes=declared_sz,
            verify_streams=verify_streams,
            stop=stop,
        )

    def _resolve_ia_identifier(
        self,
        ident: str,
        *,
        title: str = "",
        source: str = "ia_hires",
        timeout: float = _IA_LOOKUP_TIMEOUT_S,
        stop=None,
        track: FreeMusicTrack | None = None,
        verify_streams: bool | None = None,
    ) -> ResolvedStream | None:
        """Resolve a real Internet Archive identifier to a verified FLAC/WAV/MP3 stream with fast timeout."""
        clean_id = str(ident or "").strip()
        if not _is_real_ia_identifier(clean_id) or _is_cancelled(stop):
            return None
        if is_music_node_tripped(_IA_METADATA_ENDPOINT):
            return None
        meta_url = f"{_IA_METADATA_ENDPOINT}/{quote(clean_id, safe='')}"
        try:
            meta = self._http_json_get(meta_url, referer="https://archive.org/", timeout=timeout)
        except Exception as exc:
            if _should_trip_gateway_host_error(exc):
                trip_music_node(_IA_METADATA_ENDPOINT, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
            return None
        if not isinstance(meta, dict) or _is_cancelled(stop):
            return None
        files = meta.get("files") if isinstance(meta.get("files"), list) else []
        want_title = _compute_base_title(title) if title else ""
        candidates: list[tuple[int, int, str, str, int | None]] = []
        for idx, fobj in enumerate(files):
            if not isinstance(fobj, dict):
                continue
            fname = str(fobj.get("name") or "").strip()
            if not fname or ".." in fname or "\\" in fname or fname.startswith("/"):
                continue
            low_f = fname.lower()
            if low_f.endswith(".flac"):
                ext_rank = 3
                tier = "hires" if ("24" in low_f or "24bit" in str(fobj.get("format") or "").lower()) else "lossless"
            elif low_f.endswith(".wav"):
                ext_rank = 2
                tier = "hires" if "24" in low_f else "lossless"
            elif low_f.endswith(".mp3"):
                ext_rank = 1
                tier = "exhigh"
            else:
                continue
            ftitle = _compute_base_title(str(fobj.get("title") or Path(fname).stem))
            title_bonus = 2 if (want_title and ftitle == want_title) else (1 if (want_title and want_title in ftitle) else 0)
            sz_val: int | None = None
            raw_sz = fobj.get("size")
            if isinstance(raw_sz, (int, float)) and not isinstance(raw_sz, bool):
                sz_val = int(raw_sz)
            elif isinstance(raw_sz, str) and raw_sz.strip().isdigit():
                sz_val = int(raw_sz.strip())
            candidates.append((ext_rank, title_bonus, fname, tier, sz_val))
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for _ext_rank, _tb, fname, tier, sz_val in candidates[:6]:
            if _is_cancelled(stop):
                return None
            encoded_parts = "/".join(quote(part, safe="") for part in fname.split("/") if part)
            dl_url = f"https://archive.org/download/{quote(clean_id, safe='')}/{encoded_parts}"
            if not _is_valid_stream_url(dl_url):
                continue
            cand_stream = _describe_resolved_stream(dl_url, tier, source, fallback_used=False)
            verified = self._verify_stream(
                cand_stream,
                track=track,
                declared_size_bytes=sz_val,
                verify_streams=verify_streams,
                stop=stop,
            )
            if verified is not None:
                return verified
        return None

    def _quick_search_real_ids(
        self,
        track: FreeMusicTrack,
        *,
        sources: tuple[str, ...] = ("wy", "kw"),
        stop=None,
    ) -> list[tuple[str, str]]:
        """Fast parallel search-to-real-ID lookup on wy/kw for synthetic-ID tracks."""
        search_q = f"{track.title} {track.artist}".strip()
        if not search_q or _is_cancelled(stop):
            return []
        providers = self._providers_by_source()
        active_srcs = [
            s for s in sources
            if s in providers and not (s == "kw" and is_music_node_tripped(KUWO_SEARCH_HOST))
        ]
        if not active_srcs:
            return []

        def _search_one(src: str) -> tuple[str, str] | None:
            if _is_cancelled(stop):
                return None
            try:
                cands = self.search_tracks(
                    search_q,
                    source_filter=src,
                    limit=6,
                    stop=stop,
                    federated_timeout_s=2.2,
                )
            except Exception:
                return None
            real_cands = [c for c in cands if not is_synthetic_track_id(c.source, c.rid)]
            match = self._pick_best_match(track, real_cands)
            if match is None or is_synthetic_track_id(match.source, match.rid):
                return None
            return (src, match.rid)

        if len(active_srcs) == 1:
            hit = _search_one(active_srcs[0])
            return [hit] if hit is not None else []

        found: list[tuple[str, str]] = []
        pool = ThreadPoolExecutor(max_workers=len(active_srcs), thread_name_prefix="cozone-synth-search")
        try:
            futs = [pool.submit(_search_one, s) for s in active_srcs]
            for fut in futs:
                if _is_cancelled(stop):
                    break
                try:
                    res = fut.result(timeout=2.5)
                except Exception:
                    res = None
                if res is not None:
                    found.append(res)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return found

    def _resolve_synthetic_via_quick_search(
        self,
        track: FreeMusicTrack,
        tier_key: str,
        *,
        ladder: tuple[str, ...],
        gateway: QingGateway,
        is_real_qing: bool,
        skip_qing_gateway: bool,
        stop=None,
        verify_streams: bool | None = None,
    ) -> ResolvedStream | None:
        if _is_cancelled(stop):
            return None
        matches = self._quick_search_real_ids(track, sources=("wy", "kw"), stop=stop)
        if not matches or _is_cancelled(stop):
            return None
        is_lossless_req = tier_key in LOSSLESS_QUALITY_SET
        lossless_ladder = tuple(t for t in ladder if t in LOSSLESS_QUALITY_SET)
        best_lossy: ResolvedStream | None = None

        for real_src, real_rid in matches:
            if _is_cancelled(stop):
                return None
            if not is_real_qing:
                res, _err = self._try_resolve_on_source(
                    gateway,
                    real_src,
                    real_rid,
                    ladder,
                    stop=stop,
                    fallback_used=True,
                    track=track,
                    verify_streams=verify_streams,
                )
                if res is not None:
                    if not is_lossless_req or is_stream_lossless(res):
                        return res
                    if best_lossy is None:
                        best_lossy = res
                continue

            if not skip_qing_gateway and not is_music_node_tripped(HAITANGW_HOST):
                q_ladder = lossless_ladder if is_lossless_req else ladder
                res_q, _err = self._try_resolve_on_source(
                    gateway,
                    real_src,
                    real_rid,
                    q_ladder,
                    stop=stop,
                    fallback_used=True,
                    track=track,
                    verify_streams=verify_streams,
                )
                if res_q is not None:
                    if not is_lossless_req or is_stream_lossless(res_q):
                        return res_q
                    if best_lossy is None:
                        best_lossy = res_q
                if is_music_node_tripped(HAITANGW_HOST):
                    skip_qing_gateway = True

            if real_src in _GDSTUDIO_SOURCE_MAP and not is_music_node_tripped(_GDSTUDIO_ENDPOINT):
                res_gd = self._try_resolve_via_gdstudio(
                    real_src,
                    real_rid,
                    tier_key,
                    stop=stop,
                    lossless_only=is_lossless_req,
                    lossy_only=(not is_lossless_req),
                    track=track,
                    verify_streams=verify_streams,
                )
                if res_gd is not None:
                    if not is_lossless_req or is_stream_lossless(res_gd):
                        return res_gd
                    if best_lossy is None:
                        best_lossy = res_gd

        if best_lossy is not None:
            return best_lossy

        for real_src, real_rid in matches:
            if _is_cancelled(stop):
                return None
            if real_src in _METING_SERVER_MAP:
                res_m = self._try_resolve_via_meting(
                    real_src,
                    real_rid,
                    stop=stop,
                    track=track,
                    verify_streams=verify_streams,
                )
                if res_m is not None:
                    return res_m
        return None

    def _resolve_synthetic_track(
        self,
        track: FreeMusicTrack,
        primary_source: str,
        clean_rid: str,
        tier_key: str,
        *,
        ladder: tuple[str, ...],
        gateway: QingGateway,
        is_real_qing: bool,
        skip_qing_gateway: bool,
        allow_netdisk_probe: bool = False,
        verify_streams: bool | None = None,
        stop=None,
    ) -> ResolvedStream:
        """0ms fake-seed bypass: (a) real IA id -> (b) live clusters || quick wy/kw search -> (c) universal fallback."""
        is_lossless_req = tier_key in LOSSLESS_QUALITY_SET
        min_bytes = _min_bytes_for_track(track)

        # (a) Real Internet Archive identifier lookup (NOT seed_*!) with fast 3.5s timeout
        if primary_source in ("ia_lma", "ia_hires") and _is_real_ia_identifier(clean_rid):
            ia_stream = self._resolve_ia_identifier(
                clean_rid,
                title=track.title,
                source=primary_source,
                timeout=_IA_LOOKUP_TIMEOUT_S,
                stop=stop,
                track=track,
                verify_streams=verify_streams,
            )
            if _is_cancelled(stop):
                raise PlaybackError("已取消解析")
            if ia_stream is not None:
                return ia_stream

        best_lossy: ResolvedStream | None = None

        # Optional extra resolvers ONLY if opted-in (never auto netdisk probe when allow_netdisk_probe=False)
        if is_lossless_req:
            extra_specs = self._lossless_router.get_extra_resolvers(include_netdisk_probes=allow_netdisk_probe)
            if extra_specs:
                extra_candidates = [
                    ClusterCandidate(
                        cluster=f"extra:{spec.name}",
                        fn=(
                            lambda s=None, _fn=spec.fn: invoke_resolver_callable(
                                _fn,
                                track=track,
                                quality=tier_key,
                                stop=s,
                            )
                        ),
                        priority=spec.priority,
                        lossless_capable=True,
                    )
                    for spec in extra_specs
                ]
                ex_ll, ex_ly = self._lossless_router.race_lossless(
                    extra_candidates,
                    requested_tier=tier_key,
                    stop=stop,
                    min_bytes=min_bytes,
                    normalize_result=lambda cname, raw: self._verify_stream(
                        self._normalize_extra_stream(cname, raw, tier_key, primary_source),
                        track=track,
                        allow_loopback=True,
                        verify_streams=verify_streams,
                        stop=stop,
                    ),
                )
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                if ex_ll is not None:
                    return ex_ll
                if ex_ly is not None:
                    best_lossy = ex_ly

        # (b) Race live title+artist lossless clusters in parallel with quick search-to-real-ID (wy/kw)
        race_candidates: list[ClusterCandidate] = [
            ClusterCandidate(
                cluster="live_clusters:title_artist",
                fn=lambda s=None: self._try_resolve_via_live_clusters(
                    track,
                    tier_key,
                    use_rid=False,
                    stop=s,
                    verify_streams=verify_streams,
                ),
                priority=5,
                lossless_capable=True,
            ),
            ClusterCandidate(
                cluster="quick_search:wy_kw",
                fn=lambda s=None: self._resolve_synthetic_via_quick_search(
                    track,
                    tier_key,
                    ladder=ladder,
                    gateway=gateway,
                    is_real_qing=is_real_qing,
                    skip_qing_gateway=skip_qing_gateway,
                    stop=s,
                    verify_streams=verify_streams,
                ),
                priority=10,
                lossless_capable=True,
            ),
        ]
        raced_lossless, raced_lossy = self._lossless_router.race_lossless(
            race_candidates,
            requested_tier=tier_key,
            stop=stop,
            hedge_delay_s=0.0,
            timeout_s=7.5,
            min_bytes=min_bytes,
        )
        if _is_cancelled(stop):
            raise PlaybackError("已取消解析")
        if raced_lossless is not None:
            return raced_lossless
        if raced_lossy is not None:
            if not is_lossless_req:
                return raced_lossy
            if best_lossy is None:
                best_lossy = raced_lossy

        # (c) Seamless cascade to universal fallback (yt_dlp + Bilibili Hi-Res loopback proxy)
        uni_stream = self._try_resolve_via_universal_fallback(
            track,
            stop=stop,
            verify_streams=verify_streams,
        )
        if _is_cancelled(stop):
            raise PlaybackError("已取消解析")
        if uni_stream is not None:
            if is_stream_lossless(uni_stream) or best_lossy is None:
                return uni_stream

        if best_lossy is not None:
            return best_lossy

        raise PlaybackError("所有免费线路均未能解析出可播放音频直链")

    # ---- stream resolution (strict lossless-first hedged router + Meting/GDStudio fallback) ----

    def _normalize_extra_stream(
        self,
        resolver_name: str,
        raw: object,
        requested_tier: str,
        default_source: str,
    ) -> ResolvedStream | None:
        if raw is None:
            return None
        if isinstance(raw, ResolvedStream):
            return raw if _is_valid_extra_resolver_url(raw.url) else None
        fallback_src = _normalize_source(default_source) or "qq"
        if isinstance(raw, str):
            url = raw.strip()
            if not _is_valid_extra_resolver_url(url):
                return None
            return _describe_resolved_stream(url, requested_tier, fallback_src, fallback_used=True)
        if isinstance(raw, dict):
            url = str(raw.get("url") or raw.get("stream_url") or "").strip()
            if not _is_valid_extra_resolver_url(url):
                return None
            if is_rejected_trial_stream(raw):
                return None
            hdrs = _coerce_headers(raw.get("headers"))
            src = _normalize_source(str(raw.get("source") or fallback_src))
            req_q = str(raw.get("actual_quality") or raw.get("quality") or requested_tier).strip().lower()
            if raw.get("is_dsd"):
                req_q = "dsd_master"
            desc = _describe_resolved_stream(
                url, req_q, src, fallback_used=bool(raw.get("fallback_used", True)), headers=hdrs
            )
            codec = str(raw.get("codec") or desc.codec).strip().lower()
            badge = str(raw.get("badge_text") or raw.get("spec_badge") or desc.badge_text).strip()
            src_label = str(raw.get("source_label") or _source_label(src)).strip()
            actual_q = req_q if req_q in LOSSLESS_QUALITY_SET else desc.actual_quality
            return ResolvedStream(
                url=url,
                actual_quality=actual_q,
                badge_text=badge,
                codec=codec,
                source=src,
                source_label=src_label,
                fallback_used=bool(raw.get("fallback_used", True)),
                headers=hdrs,
            )
        url = str(getattr(raw, "url", "") or getattr(raw, "stream_url", "") or "").strip()
        if not _is_valid_extra_resolver_url(url):
            return None
        if is_rejected_trial_stream(raw):
            return None
        hdrs = _coerce_headers(getattr(raw, "headers", None))
        src = _normalize_source(str(getattr(raw, "source", "") or fallback_src))
        req_q = str(
            getattr(raw, "actual_quality", "") or getattr(raw, "quality", "") or requested_tier
        ).strip().lower()
        if getattr(raw, "is_dsd", False):
            req_q = "dsd_master"
        desc = _describe_resolved_stream(
            url, req_q, src, fallback_used=bool(getattr(raw, "fallback_used", True)), headers=hdrs
        )
        codec = str(getattr(raw, "codec", "") or desc.codec).strip().lower()
        badge = str(getattr(raw, "badge_text", "") or getattr(raw, "spec_badge", "") or desc.badge_text).strip()
        src_label = str(getattr(raw, "source_label", "") or _source_label(src)).strip()
        actual_q = req_q if req_q in LOSSLESS_QUALITY_SET else desc.actual_quality
        return ResolvedStream(
            url=url,
            actual_quality=actual_q,
            badge_text=badge,
            codec=codec,
            source=src,
            source_label=src_label,
            fallback_used=bool(getattr(raw, "fallback_used", True)),
            headers=hdrs,
        )

    def _try_resolve_on_source(
        self,
        gateway: QingGateway,
        source: str,
        rid: str,
        ladder: tuple[str, ...],
        *,
        stop=None,
        fallback_used: bool = False,
        track: FreeMusicTrack | None = None,
        verify_streams: bool | None = None,
    ) -> tuple[ResolvedStream | None, str]:
        is_real_qing = isinstance(gateway, QingGateway)
        if is_real_qing and is_music_node_tripped(HAITANGW_HOST):
            return None, "青听网关节点冷却跳过"
        last_err = ""
        for tier in ladder:
            if _is_cancelled(stop):
                raise PlaybackError("已取消解析")
            tier_timeout = _TIER_TIMEOUTS_S.get(tier, _PER_TIER_TIMEOUT_S)
            try:
                data = gateway.resolve(
                    source,
                    rid,
                    tier,
                    cancel=stop,
                    timeout=tier_timeout,
                )
            except (QingGatewayError, Exception) as exc:
                last_err = str(exc)
                if source == "kw" and is_tls_san_mismatch_error(exc):
                    # Kuwo *.sycdn.kuwo.cn TLS SAN failure is CDN-local: never poison HAITANGW_HOST.
                    continue
                should_trip = _is_qing_gateway_trip_error(exc, last_err)
                should_break = should_trip or _is_qing_gateway_break_error(exc, last_err)
                if is_real_qing and should_break:
                    if should_trip:
                        trip_music_node(HAITANGW_HOST, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                    break
                if should_trip and isinstance(exc, (QingGatewayError, TimeoutError)):
                    trip_music_node(HAITANGW_HOST, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                    break
                continue
            url = data.get("url") if isinstance(data, dict) else None
            if isinstance(url, str) and is_kuwo_sycdn_san_host(url):
                url = normalize_kuwo_sycdn_url(url)
            if _is_valid_stream_url(url):
                declared_sz: int | None = None
                if isinstance(data, dict):
                    raw_sz = data.get("size_bytes")
                    if raw_sz is None and data.get("size") == 0:
                        raw_sz = 0
                    if raw_sz is not None and not isinstance(raw_sz, bool):
                        try:
                            declared_sz = int(raw_sz)
                        except (TypeError, ValueError):
                            declared_sz = None
                cand_stream = _describe_resolved_stream(
                    url,
                    tier,
                    source,
                    fallback_used=fallback_used,
                )
                verified = self._verify_stream(
                    cand_stream,
                    track=track,
                    declared_size_bytes=declared_sz,
                    verify_streams=verify_streams,
                    stop=stop,
                )
                if verified is not None:
                    return verified, ""
                last_err = "网关返回试听或无效直链已拦截"
                continue
            last_err = "网关未返回有效直链"
        return None, last_err

    def _try_resolve_via_meting(
        self,
        source: str,
        rid: str,
        *,
        stop=None,
        track: FreeMusicTrack | None = None,
        verify_streams: bool | None = None,
    ) -> ResolvedStream | None:
        """Secondary multi-node Meting gateway fallback with explicit ``server`` and 401/403/407/5xx/empty breaker."""
        if source not in _METING_SERVER_MAP or not rid or _is_cancelled(stop):
            return None
        server = normalize_meting_server(source, default="netease")

        use_legacy_opener = self._use_legacy_opener()
        opener = None
        if use_legacy_opener:
            handlers: list = [_NoRedirectHandler()]
            if self._proxy:
                handlers.append(urllib.request.ProxyHandler({"http": self._proxy, "https": self._proxy}))
            opener = urllib.request.build_opener(*handlers)
        else:
            sess = self._get_http_session()

        for base in _METING_ENDPOINTS:
            if _is_cancelled(stop):
                raise PlaybackError("已取消解析")
            if is_music_node_tripped(base):
                continue
            target = build_meting_request_url(base, server=server, req_type="url", item_id=str(rid))
            stream_url = ""
            if use_legacy_opener and opener is not None:
                req = urllib.request.Request(target, headers={"User-Agent": _UA})
                try:
                    with opener.open(req, timeout=2.2) as resp:
                        status = int(getattr(resp, "status", 200) or 200)
                        if _is_gateway_circuit_trip_status(status):
                            trip_music_node(base, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                            continue
                        ct = str(resp.headers.get("Content-Type") or "").lower()
                        loc = str(resp.headers.get("Location") or "").strip()
                        if _is_valid_stream_url(loc):
                            stream_url = loc
                        elif ct.startswith("audio/"):
                            stream_url = target
                        else:
                            raw_body = resp.read(8192)
                            if _is_empty_shell_payload(raw_body):
                                trip_music_node(base, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                                continue
                            if "json" in ct or raw_body.lstrip().startswith(b"{"):
                                body = json.loads(raw_body.decode("utf-8", errors="replace"))
                                if isinstance(body, dict) and _is_valid_stream_url(body.get("url", "")):
                                    stream_url = str(body["url"]).strip()
                except urllib.error.HTTPError as exc:
                    if exc.code in (301, 302, 303, 307, 308) and exc.headers:
                        loc = str(exc.headers.get("Location") or "").strip()
                        if _is_valid_stream_url(loc):
                            stream_url = loc
                    elif _is_gateway_circuit_trip_status(int(exc.code)):
                        trip_music_node(base, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                except Exception as exc:
                    if _should_trip_gateway_host_error(exc):
                        trip_music_node(base, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                    continue
            else:
                try:
                    with sess.get(
                        target,
                        headers={"User-Agent": _UA},
                        timeout=2.2,
                        allow_redirects=False,
                        stream=True,
                    ) as resp:
                        status = int(getattr(resp, "status_code", getattr(resp, "status", 200)) or 200)
                        if status in (301, 302, 303, 307, 308):
                            loc = str(resp.headers.get("Location") or "").strip()
                            if _is_valid_stream_url(loc):
                                stream_url = loc
                        elif _is_gateway_circuit_trip_status(status):
                            trip_music_node(base, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                            continue
                        else:
                            ct = str(resp.headers.get("Content-Type") or "").lower()
                            loc = str(resp.headers.get("Location") or "").strip()
                            if _is_valid_stream_url(loc):
                                stream_url = loc
                            elif ct.startswith("audio/"):
                                stream_url = target
                            else:
                                raw_buf = bytearray()
                                iter_fn = getattr(resp, "iter_content", None)
                                if callable(iter_fn):
                                    for chunk in iter_fn(chunk_size=4096):
                                        if not chunk:
                                            continue
                                        raw_buf.extend(chunk)
                                        if len(raw_buf) >= 8192:
                                            del raw_buf[8192:]
                                            break
                                else:
                                    raw_chunk = resp.content[:8192] if hasattr(resp, "content") else resp.read(8192)
                                    if raw_chunk:
                                        raw_buf.extend(raw_chunk)
                                raw_body = bytes(raw_buf)
                                if _is_empty_shell_payload(raw_body):
                                    trip_music_node(base, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                                    continue
                                if "json" in ct or raw_body.lstrip().startswith(b"{"):
                                    body = json.loads(raw_body.decode("utf-8", errors="replace"))
                                    if isinstance(body, dict) and _is_valid_stream_url(body.get("url", "")):
                                        stream_url = str(body["url"]).strip()
                except requests.HTTPError as exc:
                    st = _extract_gateway_http_status(exc)
                    if _is_gateway_circuit_trip_status(st):
                        trip_music_node(base, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                    continue
                except Exception as exc:
                    if _should_trip_gateway_host_error(exc):
                        trip_music_node(base, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                    continue

            if stream_url and is_kuwo_sycdn_san_host(stream_url):
                stream_url = normalize_kuwo_sycdn_url(stream_url)
            if _is_valid_stream_url(stream_url):
                cand_stream = _describe_resolved_stream(
                    stream_url,
                    "exhigh",
                    source,
                    fallback_used=True,
                )
                verified = self._verify_stream(
                    cand_stream,
                    track=track,
                    verify_streams=verify_streams,
                    stop=stop,
                )
                if verified is not None:
                    return verified
        return None

    def _try_resolve_via_gdstudio(
        self,
        source: str,
        rid: str,
        requested_tier: str = "lossless",
        *,
        stop=None,
        http_get=None,
        lossless_only: bool = False,
        lossy_only: bool = False,
        track: FreeMusicTrack | None = None,
        verify_streams: bool | None = None,
    ) -> ResolvedStream | None:
        """Public GDStudio API fallback supporting multi-quality lossless ladder (999/740/320)."""
        gd_source = _GDSTUDIO_SOURCE_MAP.get(source)
        if not gd_source or not rid or _is_cancelled(stop):
            return None
        if source == "wy" and not str(rid).isdigit():
            return None
        if is_music_node_tripped(_GDSTUDIO_ENDPOINT):
            return None
        getter = http_get or self._http_json_get
        req_tier = str(requested_tier or "lossless").strip().lower()
        if lossless_only:
            br_ladder: tuple[str, ...] = ("999", "740")
        elif lossy_only:
            br_ladder = ("320", "192", "128")
        elif req_tier in LOSSLESS_QUALITY_SET:
            br_ladder = ("999", "740", "320")
        else:
            br_ladder = ("320", "192", "128")
        for br in br_ladder:
            if _is_cancelled(stop):
                raise PlaybackError("已取消解析")
            if is_music_node_tripped(_GDSTUDIO_ENDPOINT):
                break
            url = _GDSTUDIO_ENDPOINT + "?" + urlencode(
                {"types": "url", "source": gd_source, "id": str(rid), "br": br}
            )
            try:
                payload = getter(url, referer="https://music.gdstudio.xyz/", timeout=2.5)
            except Exception as exc:
                if _should_trip_gateway_host_error(exc):
                    trip_music_node(_GDSTUDIO_ENDPOINT, cooldown_s=GATEWAY_FAILURE_COOLDOWN_S)
                    break
                continue
            cand = str(payload.get("url") or "").strip() if isinstance(payload, dict) else ""
            if cand and is_kuwo_sycdn_san_host(cand):
                cand = normalize_kuwo_sycdn_url(cand)
            if not _is_valid_stream_url(cand):
                continue
            raw_br = payload.get("br") if isinstance(payload, dict) else None
            resp_br = 0
            if isinstance(raw_br, (int, float)):
                resp_br = int(raw_br)
            elif isinstance(raw_br, str) and raw_br.strip().isdigit():
                resp_br = int(raw_br.strip())
            resp_type = str(
                (payload.get("type") or payload.get("format") or payload.get("codec") or "")
                if isinstance(payload, dict)
                else ""
            ).strip().lower()
            cand_lower = cand.lower()
            url_is_lossless = any(
                tok in cand_lower
                for tok in (
                    ".dsf",
                    ".dff",
                    ".flac",
                    ".wav",
                    ".ape",
                    ".wv",
                    ".aiff",
                    ".aif",
                    ".alac",
                    "format$flac",
                    "quflac",
                )
            )
            url_is_lossy = any(
                tok in cand_lower
                for tok in (".mp3", ".m4a", ".aac", ".ogg", ".opus", "format$aac", "m500", "m800")
            )
            payload_indicates_hires_or_flac = (
                url_is_lossless
                or "flac" in resp_type
                or "hires" in resp_type
                or "hi-res" in resp_type
                or resp_br >= 999
                or "hires" in cand_lower
                or "hi-res" in cand_lower
            )
            if br == "999":
                if url_is_lossy or (0 < resp_br <= 320 and not url_is_lossless):
                    tier_hint = "exhigh" if (resp_br >= 256 or not resp_br) else "standard"
                elif req_tier in ("dsd_master", "jymaster", "hires") and payload_indicates_hires_or_flac:
                    tier_hint = "hires"
                else:
                    tier_hint = "lossless"
            elif br == "740":
                if url_is_lossy or (0 < resp_br <= 320 and not url_is_lossless):
                    tier_hint = "exhigh" if (resp_br >= 256 or not resp_br) else "standard"
                else:
                    tier_hint = "lossless"
            elif br == "320":
                tier_hint = "exhigh"
            else:
                tier_hint = "standard"

            declared_sz: int | None = None
            if isinstance(payload, dict):
                raw_sz = payload.get("size_bytes")
                if raw_sz is None:
                    raw_sz = payload.get("total_bytes")
                if raw_sz is None and payload.get("size") == 0:
                    raw_sz = 0
                if raw_sz is not None and not isinstance(raw_sz, bool):
                    try:
                        declared_sz = int(raw_sz)
                    except (TypeError, ValueError):
                        declared_sz = None

            stream = _describe_resolved_stream(cand, tier_hint, source, fallback_used=True)
            if lossless_only and not is_stream_lossless(stream):
                continue
            verified = self._verify_stream(
                stream,
                track=track,
                declared_size_bytes=declared_sz,
                verify_streams=verify_streams,
                stop=stop,
            )
            if verified is None:
                continue
            return verified
        return None

    @staticmethod
    def _attached_cross_platform_candidates(
        track: FreeMusicTrack,
        primary_source: str,
        primary_rid: str,
    ) -> list[tuple[str, str, FreeMusicTrack]]:
        """Extract ordered, deduplicated, non-synthetic cross-platform candidates from ``track.candidate_tracks``."""
        out: list[tuple[str, str, FreeMusicTrack]] = []
        seen_pairs: set[tuple[str, str]] = {(primary_source, primary_rid)}
        seen_ids: set[str] = {track.track_id}
        for cand in getattr(track, "candidate_tracks", ()) or ():
            if not isinstance(cand, FreeMusicTrack):
                continue
            c_src = _normalize_source(cand.source)
            c_rid = str(cand.rid or "").strip()
            if c_src not in _CROSS_PLATFORM_SOURCE_SET or not c_rid:
                continue
            if is_synthetic_track_id(c_src, c_rid):
                continue
            if cand.track_id in seen_ids or (c_src, c_rid) in seen_pairs:
                continue
            seen_ids.add(cand.track_id)
            seen_pairs.add((c_src, c_rid))
            out.append((c_src, c_rid, cand))
        return out

    def _pick_best_match(self, target: FreeMusicTrack, candidates: list[FreeMusicTrack]) -> FreeMusicTrack | None:
        if not candidates:
            return None
        want_title = _compute_base_title(target.title)
        want_artist = _normalize(target.artist)

        def _score(cand: FreeMusicTrack) -> tuple[int, int, int]:
            ct = _compute_base_title(cand.title)
            ca = _normalize(cand.artist)
            title_exact = 2 if (want_title and ct == want_title) else (1 if (want_title and want_title in ct) else 0)
            artist_hit = 0
            if want_artist and ca:
                if ca == want_artist or want_artist in ca or ca in want_artist:
                    artist_hit = 2
                else:
                    tokens = [t for t in re.split(r"[\s/,、&]+", target.artist) if len(_normalize(t)) >= 2]
                    if any(_normalize(t) in ca for t in tokens):
                        artist_hit = 1
            dur_close = 1 if (target.duration_s > 0 and cand.duration_s > 0 and abs(target.duration_s - cand.duration_s) <= 8) else 0
            return (title_exact, artist_hit, dur_close)

        best = max(candidates, key=_score)
        best_score = _score(best)
        if best_score[0] > 0:
            return best
        return candidates[0]

    def resolve_stream(
        self,
        track: FreeMusicTrack,
        quality: str = "lossless",
        *,
        stop=None,
        allow_netdisk_probe: bool = False,
        verify_streams: bool | None = None,
    ) -> ResolvedStream:
        """Strict lossless-first bounded stream resolution with synthetic-ID bypass, live clusters & universal fallback."""
        if _is_cancelled(stop):
            raise PlaybackError("已取消解析")

        primary_source = _normalize_source(track.source)
        clean_rid = str(track.rid or "").strip()

        # Direct playback for RSS podcast episodes & Internet Archive direct FLAC/WAV URLs
        if primary_source == "podcast":
            if _is_valid_stream_url(clean_rid):
                pod_stream = _describe_resolved_stream(clean_rid, "standard", "podcast", fallback_used=False)
                verified_pod = self._verify_stream(
                    pod_stream,
                    track=track,
                    verify_streams=verify_streams,
                    stop=stop,
                )
                if verified_pod is not None:
                    return verified_pod
            raise PlaybackError("播客音频直链无效或不可播放")

        if primary_source in ("ia_lma", "ia_hires") and _is_valid_stream_url(clean_rid):
            ia_tier = "lossless" if ".flac" in clean_rid.lower() or ".wav" in clean_rid.lower() else "exhigh"
            ia_stream = _describe_resolved_stream(clean_rid, ia_tier, primary_source, fallback_used=False)
            verified_ia = self._verify_stream(
                ia_stream,
                track=track,
                verify_streams=verify_streams,
                stop=stop,
            )
            if verified_ia is not None:
                return verified_ia

        tier_key = str(quality or "lossless").strip().lower()
        ladder = _QUALITY_LADDERS.get(tier_key, _QUALITY_LADDERS["lossless"])
        is_lossless_req = tier_key in LOSSLESS_QUALITY_SET
        min_bytes = _min_bytes_for_track(track)
        gateway = self._get_gateway()
        is_real_qing = isinstance(gateway, QingGateway)
        was_tripped_before = is_music_node_tripped(HAITANGW_HOST)
        skip_qing_gateway = is_real_qing and was_tripped_before

        # 0ms Synthetic / Fake-Seed / ia_hires Bypass (never query primary provider with fake ID!)
        if is_synthetic_track_id(primary_source, clean_rid):
            return self._resolve_synthetic_track(
                track,
                primary_source,
                clean_rid,
                tier_key,
                ladder=ladder,
                gateway=gateway,
                is_real_qing=is_real_qing,
                skip_qing_gateway=skip_qing_gateway,
                allow_netdisk_probe=allow_netdisk_probe,
                verify_streams=verify_streams,
                stop=stop,
            )

        last_err = ""
        best_lossy_candidate: ResolvedStream | None = None
        use_live_clusters = self._should_use_live_clusters()
        use_universal_fallback = self._should_use_universal_fallback()
        attached_candidates = self._attached_cross_platform_candidates(track, primary_source, clean_rid)
        attached_sources = {c_src for c_src, _c_rid, _c_tr in attached_candidates}
        lossless_ladder = tuple(t for t in ladder if t in LOSSLESS_QUALITY_SET)
        lossy_ladder = tuple(t for t in ladder if t not in LOSSLESS_QUALITY_SET)

        # Phase 1A: Pluggable extra lossless/master resolvers (NEVER auto netdisk probe unless opted in!)
        if is_lossless_req:
            extra_specs = self._lossless_router.get_extra_resolvers(
                include_netdisk_probes=allow_netdisk_probe
            )
            if extra_specs:
                extra_candidates = [
                    ClusterCandidate(
                        cluster=f"extra:{spec.name}",
                        fn=(
                            lambda s=None, _fn=spec.fn: invoke_resolver_callable(
                                _fn,
                                track=track,
                                quality=tier_key,
                                stop=s,
                            )
                        ),
                        priority=spec.priority,
                        lossless_capable=True,
                    )
                    for spec in extra_specs
                ]
                extra_lossless, extra_lossy = self._lossless_router.race_lossless(
                    extra_candidates,
                    requested_tier=tier_key,
                    stop=stop,
                    min_bytes=min_bytes,
                    normalize_result=lambda cname, raw: self._verify_stream(
                        self._normalize_extra_stream(cname, raw, tier_key, primary_source),
                        track=track,
                        allow_loopback=True,
                        verify_streams=verify_streams,
                        stop=stop,
                    ),
                )
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                if extra_lossless is not None:
                    return extra_lossless
                if extra_lossy is not None and best_lossy_candidate is None:
                    best_lossy_candidate = extra_lossy

        # Non-QingGateway test doubles (e.g. _FakeGateway): preserve full ladder semantics
        # while transparently failing over across attached cross-platform candidates on lossless miss.
        if not is_real_qing:
            if attached_candidates and is_lossless_req:
                # 1. Primary lossless tiers first
                if not skip_qing_gateway and primary_source in _CROSS_PLATFORM_SOURCE_SET and clean_rid:
                    resolved, last_err = self._try_resolve_on_source(
                        gateway,
                        primary_source,
                        clean_rid,
                        lossless_ladder,
                        stop=stop,
                        fallback_used=False,
                        track=track,
                        verify_streams=verify_streams,
                    )
                    if resolved is not None:
                        if is_stream_lossless(resolved):
                            return resolved
                        if best_lossy_candidate is None:
                            best_lossy_candidate = resolved
                    if (not was_tripped_before and is_music_node_tripped(HAITANGW_HOST)) or (
                        "无法连接青听音乐网关" in last_err
                    ):
                        skip_qing_gateway = True

                # 2. Attached cross-platform candidates lossless tiers in deterministic order (0 search calls)
                if not skip_qing_gateway:
                    for cand_src, cand_rid, cand_tr in attached_candidates:
                        if _is_cancelled(stop):
                            raise PlaybackError("已取消解析")
                        resolved, alt_err = self._try_resolve_on_source(
                            gateway,
                            cand_src,
                            cand_rid,
                            lossless_ladder,
                            stop=stop,
                            fallback_used=True,
                            track=cand_tr,
                            verify_streams=verify_streams,
                        )
                        if resolved is not None:
                            if is_stream_lossless(resolved):
                                return resolved
                            if best_lossy_candidate is None:
                                best_lossy_candidate = resolved
                        if alt_err:
                            last_err = alt_err
                        if (not was_tripped_before and is_music_node_tripped(HAITANGW_HOST)) or (
                            "无法连接青听音乐网关" in alt_err
                        ):
                            skip_qing_gateway = True
                            break

                # 3. Remaining unvisited platforms (if any) via on-demand search
                searched_alt: list[tuple[str, str]] = []
                search_q = f"{track.title} {track.artist}".strip()
                if search_q and not skip_qing_gateway:
                    for alt_source in _FALLBACK_ORDER:
                        if alt_source == primary_source or alt_source in attached_sources:
                            continue
                        if _is_cancelled(stop):
                            raise PlaybackError("已取消解析")
                        candidates = self.search_tracks(search_q, source_filter=alt_source, limit=6, stop=stop)
                        match = self._pick_best_match(track, candidates)
                        if match is None or is_synthetic_track_id(alt_source, match.rid):
                            continue
                        searched_alt.append((alt_source, match.rid))
                        resolved, alt_err = self._try_resolve_on_source(
                            gateway,
                            alt_source,
                            match.rid,
                            lossless_ladder,
                            stop=stop,
                            fallback_used=True,
                            track=match,
                            verify_streams=verify_streams,
                        )
                        if resolved is not None:
                            if is_stream_lossless(resolved):
                                return resolved
                            if best_lossy_candidate is None:
                                best_lossy_candidate = resolved
                        if alt_err:
                            last_err = alt_err
                        if (not was_tripped_before and is_music_node_tripped(HAITANGW_HOST)) or (
                            "无法连接青听音乐网关" in alt_err
                        ):
                            skip_qing_gateway = True
                            break

                # 4. Lossy fallback ONLY after primary + all attached/remaining lossless attempts failed
                if not skip_qing_gateway and lossy_ladder:
                    if primary_source in _CROSS_PLATFORM_SOURCE_SET and clean_rid:
                        resolved, q_err = self._try_resolve_on_source(
                            gateway,
                            primary_source,
                            clean_rid,
                            lossy_ladder,
                            stop=stop,
                            fallback_used=False,
                            track=track,
                            verify_streams=verify_streams,
                        )
                        if resolved is not None:
                            return resolved
                        if q_err:
                            last_err = q_err
                    for cand_src, cand_rid, cand_tr in attached_candidates:
                        if _is_cancelled(stop):
                            raise PlaybackError("已取消解析")
                        resolved, alt_err = self._try_resolve_on_source(
                            gateway,
                            cand_src,
                            cand_rid,
                            lossy_ladder,
                            stop=stop,
                            fallback_used=True,
                            track=cand_tr,
                            verify_streams=verify_streams,
                        )
                        if resolved is not None:
                            return resolved
                        if alt_err:
                            last_err = alt_err
                    for alt_src, alt_rid in searched_alt:
                        if _is_cancelled(stop):
                            raise PlaybackError("已取消解析")
                        resolved, alt_err = self._try_resolve_on_source(
                            gateway,
                            alt_src,
                            alt_rid,
                            lossy_ladder,
                            stop=stop,
                            fallback_used=True,
                            track=track,
                            verify_streams=verify_streams,
                        )
                        if resolved is not None:
                            return resolved
                        if alt_err:
                            last_err = alt_err
            else:
                if not skip_qing_gateway and primary_source in _CROSS_PLATFORM_SOURCE_SET and clean_rid:
                    resolved, last_err = self._try_resolve_on_source(
                        gateway,
                        primary_source,
                        clean_rid,
                        ladder,
                        stop=stop,
                        fallback_used=False,
                        track=track,
                        verify_streams=verify_streams,
                    )
                    if resolved is not None:
                        return resolved
                    if (not was_tripped_before and is_music_node_tripped(HAITANGW_HOST)) or (
                        "无法连接青听音乐网关" in last_err
                    ):
                        skip_qing_gateway = True

                if attached_candidates and not skip_qing_gateway:
                    for cand_src, cand_rid, cand_tr in attached_candidates:
                        if _is_cancelled(stop):
                            raise PlaybackError("已取消解析")
                        resolved, alt_err = self._try_resolve_on_source(
                            gateway,
                            cand_src,
                            cand_rid,
                            ladder,
                            stop=stop,
                            fallback_used=True,
                            track=cand_tr,
                            verify_streams=verify_streams,
                        )
                        if resolved is not None:
                            return resolved
                        if alt_err:
                            last_err = alt_err
                        if (not was_tripped_before and is_music_node_tripped(HAITANGW_HOST)) or (
                            "无法连接青听音乐网关" in alt_err
                        ):
                            skip_qing_gateway = True
                            break

                search_q = f"{track.title} {track.artist}".strip()
                if search_q and not skip_qing_gateway:
                    for alt_source in _FALLBACK_ORDER:
                        if alt_source == primary_source or alt_source in attached_sources:
                            continue
                        if _is_cancelled(stop):
                            raise PlaybackError("已取消解析")
                        candidates = self.search_tracks(search_q, source_filter=alt_source, limit=6, stop=stop)
                        match = self._pick_best_match(track, candidates)
                        if match is None:
                            continue
                        resolved, alt_err = self._try_resolve_on_source(
                            gateway,
                            alt_source,
                            match.rid,
                            ladder,
                            stop=stop,
                            fallback_used=True,
                            track=track,
                            verify_streams=verify_streams,
                        )
                        if resolved is not None:
                            return resolved
                        if alt_err:
                            last_err = alt_err
                        if (not was_tripped_before and is_music_node_tripped(HAITANGW_HOST)) or (
                            "无法连接青听音乐网关" in alt_err
                        ):
                            skip_qing_gateway = True
                            break

            if use_live_clusters:
                live_hit = self._try_resolve_via_live_clusters(
                    track,
                    tier_key,
                    use_rid=True,
                    stop=stop,
                    verify_streams=verify_streams,
                )
                if live_hit is not None:
                    if not is_lossless_req or is_stream_lossless(live_hit):
                        return live_hit
                    if best_lossy_candidate is None:
                        best_lossy_candidate = live_hit

            if best_lossy_candidate is not None:
                return best_lossy_candidate

            if use_universal_fallback:
                uni_hit = self._try_resolve_via_universal_fallback(
                    track,
                    stop=stop,
                    verify_streams=verify_streams,
                )
                if uni_hit is not None:
                    return uni_hit

            if primary_source in ("deezer", "itunes"):
                preview_url = self._get_preview_url(track.track_id)
                if not preview_url and _is_valid_stream_url(clean_rid):
                    preview_url = clean_rid
                if _is_valid_stream_url(preview_url):
                    codec = "aac" if primary_source == "itunes" else "mp3"
                    return ResolvedStream(
                        url=preview_url,
                        actual_quality="standard",
                        badge_text=f"试听 · {codec.upper()}",
                        codec=codec,
                        source=primary_source,
                        source_label=_source_label(primary_source),
                        fallback_used=True,
                    )
            raise PlaybackError(last_err or "所有免费线路均未能解析出可播放音频直链")

        # Real QingGateway path
        alt_matches: list[tuple[str, str]] = []
        search_q = f"{track.title} {track.artist}".strip()

        def _race_alt_lossless_targets(targets: list[tuple[str, str]]) -> tuple[ResolvedStream | None, ResolvedStream | None]:
            alt_cluster_cands: list[ClusterCandidate] = []
            for idx, (alt_src, alt_rid) in enumerate(targets):
                base_prio = 10 + idx * 2
                if not skip_qing_gateway and alt_src in _CROSS_PLATFORM_SOURCE_SET:
                    def _make_qing_alt(src_arg: str = alt_src, rid_arg: str = alt_rid):
                        def _run(s=None):
                            res_alt, _err = self._try_resolve_on_source(
                                gateway,
                                src_arg,
                                rid_arg,
                                lossless_ladder,
                                stop=s,
                                fallback_used=True,
                                track=track,
                                verify_streams=verify_streams,
                            )
                            return res_alt
                        return _run

                    alt_cluster_cands.append(
                        ClusterCandidate(
                            cluster=f"qing:{alt_src}",
                            fn=_make_qing_alt(),
                            priority=base_prio,
                            lossless_capable=True,
                        )
                    )
                if alt_src in _GDSTUDIO_SOURCE_MAP and not is_music_node_tripped(_GDSTUDIO_ENDPOINT):
                    def _make_gd_alt(src_arg: str = alt_src, rid_arg: str = alt_rid):
                        def _run(s=None):
                            return self._try_resolve_via_gdstudio(
                                src_arg,
                                rid_arg,
                                tier_key,
                                stop=s,
                                lossless_only=True,
                                track=track,
                                verify_streams=verify_streams,
                            )
                        return _run

                    alt_cluster_cands.append(
                        ClusterCandidate(
                            cluster=f"gdstudio:{_GDSTUDIO_SOURCE_MAP[alt_src]}",
                            fn=_make_gd_alt(),
                            priority=base_prio + 1,
                            lossless_capable=True,
                        )
                    )
            if not alt_cluster_cands:
                return None, None
            return self._lossless_router.race_lossless(
                alt_cluster_cands,
                requested_tier=tier_key,
                stop=stop,
                min_bytes=min_bytes,
            )

        if is_lossless_req:
            # Phase 1B: Live-verified lossless clusters priority (BileizhenNeteaseCluster + OiapiLosslessCluster)
            if use_live_clusters:
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                lc_lossless, lc_lossy = self._lossless_router.race_lossless(
                    [
                        ClusterCandidate(
                            cluster=f"live_clusters:{primary_source or 'any'}",
                            fn=lambda s=None: self._try_resolve_via_live_clusters(
                                track,
                                tier_key,
                                use_rid=True,
                                stop=s,
                                verify_streams=verify_streams,
                            ),
                            priority=5,
                            lossless_capable=True,
                        )
                    ],
                    requested_tier=tier_key,
                    stop=stop,
                    min_bytes=min_bytes,
                )
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                if lc_lossless is not None:
                    return lc_lossless
                if lc_lossy is not None and best_lossy_candidate is None:
                    best_lossy_candidate = lc_lossy

            # Phase 1C: Healthy QingGateway lossless-only ladder on primary source
            if not skip_qing_gateway and primary_source in ("qq", "wy", "kw", "kg", "mg") and clean_rid:
                t0_q = time.perf_counter()
                resolved, last_err = self._try_resolve_on_source(
                    gateway,
                    primary_source,
                    clean_rid,
                    lossless_ladder,
                    stop=stop,
                    fallback_used=False,
                    track=track,
                    verify_streams=verify_streams,
                )
                dt_q_ms = (time.perf_counter() - t0_q) * 1000.0
                if resolved is not None:
                    q_is_lossless = is_stream_lossless(resolved)
                    self._lossless_router.record_outcome(
                        f"qing:{primary_source}",
                        latency_ms=dt_q_ms,
                        success=True,
                        lossless=q_is_lossless,
                    )
                    if q_is_lossless:
                        return resolved
                    if best_lossy_candidate is None:
                        best_lossy_candidate = resolved
                else:
                    q_timed_out = any(
                        tok in last_err.lower() for tok in ("网关请求超时", "timed out", "timeout")
                    )
                    self._lossless_router.record_outcome(
                        f"qing:{primary_source}",
                        latency_ms=dt_q_ms,
                        success=False,
                        lossless=False,
                        timed_out=q_timed_out,
                        error=last_err,
                        transport_error=q_timed_out or is_music_node_tripped(HAITANGW_HOST),
                    )
                if is_music_node_tripped(HAITANGW_HOST) or "无法连接青听音乐网关" in last_err:
                    skip_qing_gateway = True

            # Phase 1D: Primary GDStudio lossless cluster (br=999/740 ONLY) BEFORE alt search & Meting
            if primary_source in _GDSTUDIO_SOURCE_MAP and clean_rid and not is_music_node_tripped(_GDSTUDIO_ENDPOINT):
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                gd_label = f"gdstudio:{_GDSTUDIO_SOURCE_MAP[primary_source]}"
                gd_lossless, gd_lossy = self._lossless_router.race_lossless(
                    [
                        ClusterCandidate(
                            cluster=gd_label,
                            fn=lambda s=None: self._try_resolve_via_gdstudio(
                                primary_source,
                                clean_rid,
                                tier_key,
                                stop=s,
                                lossless_only=True,
                                track=track,
                                verify_streams=verify_streams,
                            ),
                            priority=15,
                            lossless_capable=True,
                        )
                    ],
                    requested_tier=tier_key,
                    stop=stop,
                    min_bytes=min_bytes,
                )
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                if gd_lossless is not None:
                    return gd_lossless
                if gd_lossy is not None and best_lossy_candidate is None:
                    best_lossy_candidate = gd_lossy

            # Phase 1E-1: Fast lossless failover over attached cross-platform candidates (0 search calls)
            if attached_candidates:
                attached_pairs = [(c_src, c_rid) for c_src, c_rid, _c_tr in attached_candidates]
                alt_matches.extend(attached_pairs)
                att_lossless, att_lossy = _race_alt_lossless_targets(attached_pairs)
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                if att_lossless is not None:
                    return att_lossless
                if att_lossy is not None and best_lossy_candidate is None:
                    best_lossy_candidate = att_lossy
                if is_music_node_tripped(HAITANGW_HOST):
                    skip_qing_gateway = True

            # Phase 1E-2: On-demand search & lossless racing ONLY for remaining unvisited platforms
            searched_pairs: list[tuple[str, str]] = []
            if search_q:
                for alt_source in _FALLBACK_ORDER:
                    if alt_source == primary_source or alt_source in attached_sources:
                        continue
                    if alt_source == "kw" and is_music_node_tripped(KUWO_SEARCH_HOST):
                        continue
                    if _is_cancelled(stop):
                        raise PlaybackError("已取消解析")
                    candidates = self.search_tracks(search_q, source_filter=alt_source, limit=6, stop=stop)
                    match = self._pick_best_match(track, candidates)
                    if match is None or is_synthetic_track_id(alt_source, match.rid):
                        continue
                    searched_pairs.append((alt_source, match.rid))
                    alt_matches.append((alt_source, match.rid))

            if searched_pairs:
                alt_lossless, alt_lossy = _race_alt_lossless_targets(searched_pairs)
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                if alt_lossless is not None:
                    return alt_lossless
                if alt_lossy is not None and best_lossy_candidate is None:
                    best_lossy_candidate = alt_lossy
                if is_music_node_tripped(HAITANGW_HOST):
                    skip_qing_gateway = True

            # Phase 2: Lossy fallback (ONLY reached after ALL lossless clusters returned no lossless stream)
            if best_lossy_candidate is not None:
                return best_lossy_candidate

            if not skip_qing_gateway and lossy_ladder:
                if primary_source in ("qq", "wy", "kw", "kg", "mg") and clean_rid:
                    resolved, q_err = self._try_resolve_on_source(
                        gateway,
                        primary_source,
                        clean_rid,
                        lossy_ladder,
                        stop=stop,
                        fallback_used=False,
                        track=track,
                        verify_streams=verify_streams,
                    )
                    if resolved is not None:
                        return resolved
                    if q_err:
                        last_err = q_err
                    if is_music_node_tripped(HAITANGW_HOST) or "无法连接青听音乐网关" in q_err:
                        skip_qing_gateway = True
                if not skip_qing_gateway:
                    for alt_src, alt_rid in alt_matches:
                        if alt_src not in ("qq", "wy", "kw", "kg", "mg"):
                            continue
                        resolved, alt_err = self._try_resolve_on_source(
                            gateway,
                            alt_src,
                            alt_rid,
                            lossy_ladder,
                            stop=stop,
                            fallback_used=True,
                            track=track,
                            verify_streams=verify_streams,
                        )
                        if resolved is not None:
                            return resolved
                        if alt_err:
                            last_err = alt_err
                        if is_music_node_tripped(HAITANGW_HOST) or "无法连接青听音乐网关" in alt_err:
                            skip_qing_gateway = True
                            break

            meting_targets: list[tuple[str, str]] = []
            gd_lossy_targets: list[tuple[str, str]] = []
            if clean_rid:
                if primary_source in _METING_SERVER_MAP:
                    meting_targets.append((primary_source, clean_rid))
                if primary_source in _GDSTUDIO_SOURCE_MAP:
                    gd_lossy_targets.append((primary_source, clean_rid))
            for alt_src, alt_rid in alt_matches:
                if alt_rid:
                    if alt_src in _METING_SERVER_MAP:
                        meting_targets.append((alt_src, alt_rid))
                    if alt_src in _GDSTUDIO_SOURCE_MAP:
                        gd_lossy_targets.append((alt_src, alt_rid))

            for m_src, m_rid in meting_targets:
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                resolved_m = self._try_resolve_via_meting(
                    m_src,
                    m_rid,
                    stop=stop,
                    track=track,
                    verify_streams=verify_streams,
                )
                if resolved_m is not None:
                    return resolved_m

            for g_src, g_rid in gd_lossy_targets:
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                if is_music_node_tripped(_GDSTUDIO_ENDPOINT):
                    break
                resolved_gd = self._try_resolve_via_gdstudio(
                    g_src,
                    g_rid,
                    "exhigh",
                    stop=stop,
                    lossy_only=True,
                    track=track,
                    verify_streams=verify_streams,
                )
                if resolved_gd is not None:
                    return resolved_gd
        else:
            # Non-lossless request (exhigh / standard)
            if use_live_clusters:
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                live_hit = self._try_resolve_via_live_clusters(
                    track,
                    tier_key,
                    use_rid=True,
                    stop=stop,
                    verify_streams=verify_streams,
                )
                if live_hit is not None:
                    return live_hit

            if not skip_qing_gateway and primary_source in ("qq", "wy", "kw", "kg", "mg") and clean_rid:
                resolved, last_err = self._try_resolve_on_source(
                    gateway,
                    primary_source,
                    clean_rid,
                    ladder,
                    stop=stop,
                    fallback_used=False,
                    track=track,
                    verify_streams=verify_streams,
                )
                if resolved is not None:
                    return resolved
                if is_music_node_tripped(HAITANGW_HOST) or "无法连接青听音乐网关" in last_err:
                    skip_qing_gateway = True

            if attached_candidates:
                for cand_src, cand_rid, cand_tr in attached_candidates:
                    alt_matches.append((cand_src, cand_rid))
                    if skip_qing_gateway:
                        continue
                    if _is_cancelled(stop):
                        raise PlaybackError("已取消解析")
                    resolved, alt_err = self._try_resolve_on_source(
                        gateway,
                        cand_src,
                        cand_rid,
                        ladder,
                        stop=stop,
                        fallback_used=True,
                        track=cand_tr,
                        verify_streams=verify_streams,
                    )
                    if resolved is not None:
                        return resolved
                    if alt_err:
                        last_err = alt_err
                    if is_music_node_tripped(HAITANGW_HOST) or "无法连接青听音乐网关" in alt_err:
                        skip_qing_gateway = True

            if search_q:
                for alt_source in _FALLBACK_ORDER:
                    if alt_source == primary_source or alt_source in attached_sources:
                        continue
                    if alt_source == "kw" and is_music_node_tripped(KUWO_SEARCH_HOST):
                        continue
                    if _is_cancelled(stop):
                        raise PlaybackError("已取消解析")
                    candidates = self.search_tracks(search_q, source_filter=alt_source, limit=6, stop=stop)
                    match = self._pick_best_match(track, candidates)
                    if match is None or is_synthetic_track_id(alt_source, match.rid):
                        continue
                    alt_matches.append((alt_source, match.rid))
                    if skip_qing_gateway:
                        continue
                    resolved, alt_err = self._try_resolve_on_source(
                        gateway,
                        alt_source,
                        match.rid,
                        ladder,
                        stop=stop,
                        fallback_used=True,
                        track=track,
                        verify_streams=verify_streams,
                    )
                    if resolved is not None:
                        return resolved
                    if alt_err:
                        last_err = alt_err
                    if is_music_node_tripped(HAITANGW_HOST) or "无法连接青听音乐网关" in alt_err:
                        skip_qing_gateway = True

            secondary_targets: list[tuple[str, str]] = []
            if primary_source in _METING_SERVER_MAP or primary_source in _GDSTUDIO_SOURCE_MAP:
                if clean_rid:
                    secondary_targets.append((primary_source, clean_rid))
            for alt_src, alt_rid in alt_matches:
                if alt_rid and (alt_src in _METING_SERVER_MAP or alt_src in _GDSTUDIO_SOURCE_MAP):
                    secondary_targets.append((alt_src, alt_rid))
            for s_src, s_rid in secondary_targets:
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                if s_src in _METING_SERVER_MAP:
                    resolved_m = self._try_resolve_via_meting(
                        s_src,
                        s_rid,
                        stop=stop,
                        track=track,
                        verify_streams=verify_streams,
                    )
                    if resolved_m is not None:
                        return resolved_m
                if s_src in _GDSTUDIO_SOURCE_MAP and not is_music_node_tripped(_GDSTUDIO_ENDPOINT):
                    resolved_gd = self._try_resolve_via_gdstudio(
                        s_src,
                        s_rid,
                        tier_key,
                        stop=stop,
                        lossy_only=True,
                        track=track,
                        verify_streams=verify_streams,
                    )
                    if resolved_gd is not None:
                        return resolved_gd

        # Phase 3: Seamless cascade to universal fallback (yt_dlp + Bilibili Hi-Res loopback proxy)
        if use_universal_fallback:
            uni_stream = self._try_resolve_via_universal_fallback(
                track,
                stop=stop,
                verify_streams=verify_streams,
            )
            if _is_cancelled(stop):
                raise PlaybackError("已取消解析")
            if uni_stream is not None:
                return uni_stream

        # Phase 4: Public preview stream fallback ONLY for explicit Deezer / iTunes tracks
        if primary_source in ("deezer", "itunes"):
            preview_url = self._get_preview_url(track.track_id)
            if not preview_url and _is_valid_stream_url(clean_rid):
                preview_url = clean_rid
            if _is_valid_stream_url(preview_url):
                codec = "aac" if primary_source == "itunes" else "mp3"
                return ResolvedStream(
                    url=preview_url,
                    actual_quality="standard",
                    badge_text=f"试听 · {codec.upper()}",
                    codec=codec,
                    source=primary_source,
                    source_label=_source_label(primary_source),
                    fallback_used=True,
                )

        raise PlaybackError(last_err or "所有免费线路均未能解析出可播放音频直链")


__all__ = [
    "CROSS_PLATFORM_DURATION_TOLERANCE_S",
    "CROSS_PLATFORM_SOURCES",
    "FreeMusicHub",
    "FreeMusicTrack",
    "FreePlaylistCard",
    "GATEWAY_FAILURE_COOLDOWN_S",
    "GDSTUDIO_HOST",
    "HIFI_QUALITY_TIERS",
    "HedgedLosslessResolver",
    "IMETO_HOST",
    "KUWO_SEARCH_HOST",
    "KUWO_SYCDN_SAN_HOST",
    "KUWO_SYCDN_SAN_SUFFIX",
    "MIN_FULL_TRACK_BYTES",
    "MUSIC_GENRE_TAXONOMY",
    "MUSIC_HTTP_POOL_CONNECTIONS",
    "MUSIC_HTTP_POOL_MAXSIZE",
    "QUALITY_TIERS",
    "ResolvedStream",
    "attach_cross_platform_candidates",
    "build_meting_request_url",
    "build_music_hub_session",
    "close_music_hub_sessions",
    "deduplicate_and_rank_tracks",
    "ensure_meting_server_param",
    "featured_live_music_archive",
    "featured_podcasts",
    "get_music_hub_session",
    "is_kuwo_sycdn_san_error",
    "is_kuwo_sycdn_san_host",
    "is_music_node_tripped",
    "is_synthetic_track_id",
    "is_tls_san_mismatch_error",
    "is_trial_or_invalid_stream_url",
    "iter_candidate_tracks",
    "kuwo_sycdn_http_fallback_url",
    "music_genre_taxonomy",
    "normalize_kuwo_sycdn_url",
    "normalize_meting_server",
    "reset_music_node_breakers",
    "trip_music_node",
]
