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

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
import hashlib
from html import unescape
import json
import os
from pathlib import Path
import re
import threading
import time
import unicodedata
from urllib.parse import parse_qs, urlencode, urlsplit
import urllib.request
import urllib.error
import zlib

from . import music_playlists
from . import settings as _settings
from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem
from .aggregation_sources import SourceRegistry
from .live_catalog import PublicHTTPURLError, validate_public_http_url
from .music_playback import PlaybackError
from .podcast_provider import validate_podcast_url
from .qing_gateway import QingGateway, QingGatewayError, shared_gateway

QUALITY_TIERS: tuple[tuple[str, str, str], ...] = (
    ("standard", "标准 128k", "128k"),
    ("exhigh", "高品 320k", "320k"),
    ("lossless", "无损 FLAC", "FLAC"),
    ("hires", "Hi-Res 母带", "Hi-Res"),
)

_QUALITY_LADDERS: dict[str, tuple[str, ...]] = {
    "hires": ("hires", "lossless", "exhigh", "standard"),
    "lossless": ("lossless", "exhigh", "standard"),
    "exhigh": ("exhigh", "standard"),
    "standard": ("standard", "exhigh"),
}

_TIER_TIMEOUTS_S: dict[str, float] = {
    "hires": 2.2,
    "lossless": 3.0,
    "exhigh": 3.0,
    "standard": 3.0,
}

_PROVIDER_TO_SOURCE: dict[str, str] = {
    "qing_tx": "qq",
    "qing_wy": "wy",
    "qing_kw": "kw",
    "qing_kg": "kg",
}
_SOURCE_TO_PROVIDER: dict[str, str] = {
    "qq": "qing_tx",
    "wy": "qing_wy",
    "kw": "qing_kw",
    "kg": "qing_kg",
}
_SOURCE_LABELS: dict[str, str] = {
    "qq": "QQ音乐",
    "wy": "网易云",
    "kw": "酷我",
    "kg": "酷狗",
    "podcast": "播客",
}
_SOURCE_RANK: dict[str, int] = {"qq": 0, "wy": 1, "kw": 2, "kg": 3, "podcast": 4}
_FALLBACK_ORDER: tuple[str, ...] = ("qq", "wy", "kw")

_METING_ENDPOINTS: tuple[str, ...] = (
    "https://api.qijieya.cn/meting/",
    "https://api.injahow.cn/meting/",
)
_METING_SERVER_MAP: dict[str, str] = {
    "qq": "tencent",
    "wy": "netease",
    "kw": "kuwo",
    "kg": "kugou",
}
_GDSTUDIO_ENDPOINT = "https://music-api.gdstudio.xyz/api.php"
_QQ_SMARTBOX_ENDPOINT = "https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg"
_IMETO_SEARCH_ENDPOINT = "https://api.i-meto.com/meting/api"
_PER_SOURCE_SEARCH_TIMEOUT_S = 4.5
_FEDERATED_SEARCH_TIMEOUT_S = 5.5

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
    r"\s*[\(\[（【《][^)\]）】》]{1,48}[\)\]）】》]\s*",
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

_COVER_CACHE_TTL_S = 24 * 3600.0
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


@dataclass(frozen=True)
class ResolvedStream:
    url: str
    actual_quality: str
    badge_text: str
    codec: str
    source: str
    source_label: str
    fallback_used: bool = False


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


_CURATED_CARDS: tuple[FreePlaylistCard, ...] = (
    # --- 10 QQ Music Official Toplists ---
    FreePlaylistCard(
        card_id="qq-hot-top",
        source="qq",
        title="QQ音乐热歌榜",
        subtitle="QQ音乐官方实时热歌 · 全网人气单曲",
        category="hot",
        cover_url="https://y.gtimg.cn/music/photo_new/T003R300x300M000004HBYNq1hWyog.jpg",
        badge="官方热歌榜",
        qq_top_id=26,
        seed_queries=_MANDOPOP_SEEDS[:16],
    ),
    FreePlaylistCard(
        card_id="qq-new-releases",
        source="qq",
        title="QQ音乐新歌榜",
        subtitle="官方每日新歌速递 · FLAC 无损直出",
        category="new",
        cover_url="https://y.gtimg.cn/music/photo_new/T003R300x300M000003YNxlZ1Pgesz.jpg",
        badge="官方新歌榜",
        qq_top_id=27,
    ),
    FreePlaylistCard(
        card_id="qq-soaring-top",
        source="qq",
        title="QQ音乐飙升榜",
        subtitle="24小时热度飙升最快的流行单曲",
        category="hot",
        cover_url="https://y.gtimg.cn/music/photo_new/T003R300x300M000001UIpvk2l4a4r.jpg",
        badge="流行飙升榜",
        qq_top_id=4,
    ),
    FreePlaylistCard(
        card_id="qq-hk-tw-top",
        source="qq",
        title="港台地区榜",
        subtitle="QQ音乐官方港台热播单曲风向标",
        category="mandopop",
        cover_url="https://y.gtimg.cn/music/photo_new/T003R300x300M000002tLtYc18Oqpk.jpg",
        badge="港台官方榜",
        qq_top_id=59,
    ),
    FreePlaylistCard(
        card_id="qq-mainland-top",
        source="qq",
        title="内地巅峰榜",
        subtitle="内地华语实力唱将与热播金曲",
        category="mandopop",
        cover_url="https://y.gtimg.cn/music/photo_new/T003R300x300M000004KkjlE2a0HMn.jpg",
        badge="内地官方榜",
        qq_top_id=5,
    ),
    FreePlaylistCard(
        card_id="qq-global-pop",
        source="qq",
        title="欧美流行榜",
        subtitle="Billboard / 全球欧美热门单曲官方榜",
        category="pop",
        cover_url="https://y.gtimg.cn/music/photo_new/T003R300x300M000003DRViX1NWBMv.jpg",
        badge="欧美官方榜",
        qq_top_id=3,
    ),
    FreePlaylistCard(
        card_id="qq-jpop-top",
        source="qq",
        title="日本 Oricon/J-Pop 榜",
        subtitle="日系流行与人气单曲实时榜单",
        category="pop",
        cover_url="https://y.gtimg.cn/music/photo_new/T003R300x300M000003oAw6425mhZF.jpg",
        badge="日系官方榜",
        qq_top_id=17,
    ),
    FreePlaylistCard(
        card_id="qq-kpop-top",
        source="qq",
        title="韩国 K-Pop 榜",
        subtitle="韩流热单与人气团体官方榜单",
        category="pop",
        cover_url="https://y.gtimg.cn/music/photo_new/T003R300x300M000001b0tGv2z1vzk.jpg",
        badge="韩流官方榜",
        qq_top_id=16,
    ),
    FreePlaylistCard(
        card_id="qq-film-ost",
        source="qq",
        title="高分影视原声 OST",
        subtitle="QQ音乐影视金曲官方榜 · 热门电影剧集原声",
        category="ost",
        cover_url="https://y.gtimg.cn/music/photo_new/T003R300x300M000002JqxlP429Jcv.jpg",
        badge="影视金曲榜",
        qq_top_id=29,
        seed_queries=_OST_SEEDS,
    ),
    FreePlaylistCard(
        card_id="qq-acg-anime",
        source="qq",
        title="动漫音乐 ACG 榜",
        subtitle="二次元燃曲、动画 OP/ED 官方热榜",
        category="acg",
        cover_url="https://y.gtimg.cn/music/photo_new/T003R300x300M000004ShuFM2pRvIa.jpg",
        badge="ACG 官方榜",
        qq_top_id=72,
    ),
    FreePlaylistCard(
        card_id="qq-taiwan-top",
        source="qq",
        title="台湾地区榜",
        subtitle="QQ音乐官方台湾华语流行与独立单曲榜",
        category="mandopop",
        badge="台湾官方榜",
        qq_top_id=62,
    ),
    FreePlaylistCard(
        card_id="qq-edm-top",
        source="qq",
        title="电音热歌榜",
        subtitle="QQ音乐官方电子舞曲与节奏合成器热榜",
        category="pop",
        badge="电音官方榜",
        qq_top_id=57,
    ),
    # --- 6 NetEase Official Toplists ---
    FreePlaylistCard(
        card_id="wy-soaring-top",
        source="wy",
        title="网易云飙升榜",
        subtitle="每日热度上升单曲",
        category="hot",
        badge="飙升榜",
        playlist_url="https://music.163.com/playlist?id=19723756",
    ),
    FreePlaylistCard(
        card_id="wy-hot-top",
        source="wy",
        title="网易云热歌榜",
        subtitle="云村全站热播榜 · 实时更新",
        category="hot",
        badge="官方热榜",
        playlist_url="https://music.163.com/playlist?id=3778678",
    ),
    FreePlaylistCard(
        card_id="wy-new-top",
        source="wy",
        title="网易云新歌榜",
        subtitle="本周最新上架热门单曲精选",
        category="new",
        badge="新歌速递",
        playlist_url="https://music.163.com/playlist?id=3779629",
    ),
    FreePlaylistCard(
        card_id="wy-original-top",
        source="wy",
        title="网易云原创榜",
        subtitle="华语独立与原创音乐人宝藏佳作",
        category="new",
        badge="原创官方榜",
        playlist_url="https://music.163.com/playlist?id=2884035",
    ),
    FreePlaylistCard(
        card_id="wy-acg-top",
        source="wy",
        title="云音乐 ACG 音乐榜",
        subtitle="动画 OP/ED 与日系人气单曲",
        category="acg",
        badge="ACG 官方榜",
        playlist_url="https://music.163.com/playlist?id=71385702",
    ),
    FreePlaylistCard(
        card_id="wy-guofeng-top",
        source="wy",
        title="国风古典热榜",
        subtitle="古风戏腔、民乐器乐与东方美学单曲",
        category="mandopop",
        badge="国风古典",
        playlist_url="https://music.163.com/playlist?id=5059642708",
    ),
    # --- 4 Multi-Seed Curated Audiophile & Classic Lists ---
    FreePlaylistCard(
        card_id="qq-audiophile-hires",
        source="qq",
        title="发烧试音 · 无损人声",
        subtitle="蔡琴 / 加州旅馆 / 王菲 / 赵鹏 · 20首殿堂级试音母带",
        category="audiophile",
        badge="无损试音",
        seed_queries=_AUDIOPHILE_SEEDS,
    ),
    FreePlaylistCard(
        card_id="qq-cantopop-nights",
        source="qq",
        title="港乐粤语 · 黄金年代",
        subtitle="Beyond / 张学友 / 张国荣 / 陈奕迅 · 经典原声合集",
        category="mandopop",
        badge="经典粤语",
        seed_queries=_CANTOPOP_SEEDS,
    ),
    FreePlaylistCard(
        card_id="qq-mandopop-classics",
        source="qq",
        title="华语金曲 · 十年经典",
        subtitle="周杰伦 / 林俊杰 / 陈奕迅 / 孙燕姿 · 高分金曲精选",
        category="mandopop",
        badge="华语金曲",
        seed_queries=_MANDOPOP_SEEDS,
    ),
    FreePlaylistCard(
        card_id="wy-ost-memories",
        source="qq",
        title="银幕经典配乐集",
        subtitle="久石让 / 坂本龙一 / 汉斯·季默 / 华语高分电影原声",
        category="ost",
        badge="原声精选",
        seed_queries=_OST_SEEDS,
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


def _normalize(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return _SEPARATORS_RE.sub("", text)


def _compute_base_title(title: str) -> str:
    """Strip noise suffixes like (Live), (3D环绕版), (DJ版), (伴奏), 循环四遍, 翻唱, cover."""
    raw = unicodedata.normalize("NFKC", str(title or "")).strip()
    if not raw:
        return ""
    cleaned = _BRACKET_SUFFIX_RE.sub(" ", raw)
    cleaned = _TRAILING_NOISE_RE.sub("", cleaned)
    cleaned = _INLINE_NOISE_RE.sub(" ", cleaned)
    norm = _normalize(cleaned)
    return norm if norm else _normalize(raw)


def _has_any_marker(haystack: str, markers: tuple[str, ...], query_lower: str) -> bool:
    for m in markers:
        if m in haystack and m not in query_lower:
            return True
    return False


def deduplicate_and_rank_tracks(
    tracks: list[FreeMusicTrack] | tuple[FreeMusicTrack, ...],
    *,
    query: str = "",
    strict_unique_title: bool = False,
) -> list[FreeMusicTrack]:
    """Anti-spam and original-artist deduplication / ranking engine.

    - Strips noise suffixes ((Live), (3D环绕版), (DJ版), (伴奏), 循环四遍, 翻唱, cover) to compute `base_title`.
    - Filters hard spam markers (循环, 百遍, 功放音箱, 车载, 试听：, 不出名, 伴奏, 铃声) unless requested in `query`.
    - When `strict_unique_title=True` (playlists/charts): allows at most 1 track per normalized `base_title`.
    - When `strict_unique_title=False` (search): ranks original-artist studio versions first,
      deduplicates `(base_title, artist)`, and caps same-title variants at max 2.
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

    def _score(entry: tuple[int, FreeMusicTrack]) -> tuple[float, int]:
        idx, tr = entry
        title_cf = unicodedata.normalize("NFKC", tr.title).casefold()
        artist_cf = unicodedata.normalize("NFKC", tr.artist).casefold()
        full_cf = f"{title_cf} {artist_cf}"
        base = _compute_base_title(tr.title)
        norm_title = _normalize(tr.title)
        norm_artist = _normalize(tr.artist)

        score = 0.0
        # Studio purity bonus (penalize Live / Cover / DJ / 3D / Remix unless requested)
        if not _has_any_marker(full_cf, _SOFT_VARIANT_MARKERS, query_lower):
            score += 30.0
        else:
            score -= 15.0

        # Penalize titles with excessive parenthetical clutter
        if _BRACKET_SUFFIX_RE.search(tr.title):
            score -= 4.0

        # Query alignment bonus (original artist + exact title match)
        if query_tokens:
            artist_hits = sum(1 for tok in query_tokens if tok and norm_artist and (tok in norm_artist or norm_artist in tok))
            title_hits = sum(1 for tok in query_tokens if tok and base and (tok == base or tok in base or base in tok))
            if artist_hits:
                score += 24.0 + min(artist_hits, 3) * 4.0
            if title_hits:
                score += 20.0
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

        # Source priority tiebreaker (QQ > WY > KW > KG)
        score += (5 - _SOURCE_RANK.get(tr.source, 5)) * 1.5
        return (score, -idx)

    # Chart preservation mode: strict_unique_title=True with no search query preserves chart order
    # while selecting the cleanest version per base_title.
    if strict_unique_title and not query_raw:
        best_by_base: dict[str, tuple[int, tuple[float, int], FreeMusicTrack]] = {}
        seen_ids: set[str] = set()
        for idx, tr in working:
            if tr.track_id in seen_ids:
                continue
            seen_ids.add(tr.track_id)
            base = _compute_base_title(tr.title) or tr.track_id
            sc = _score((idx, tr))
            prev = best_by_base.get(base)
            if prev is None:
                best_by_base[base] = (idx, sc, tr)
            else:
                first_idx, prev_sc, _ = prev
                if sc[0] > prev_sc[0]:
                    best_by_base[base] = (first_idx, sc, tr)
        ordered = sorted(best_by_base.values(), key=lambda item: item[0])
        return [item[2] for item in ordered]

    # Ranked mode (search or query-backed selection)
    ranked = sorted(working, key=_score, reverse=True)
    result: list[FreeMusicTrack] = []
    seen_ids: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    title_counts: dict[str, int] = {}
    max_per_title = 1 if strict_unique_title else 2

    for _idx, tr in ranked:
        if tr.track_id in seen_ids:
            continue
        base = _compute_base_title(tr.title)
        norm_artist = _normalize(tr.artist)
        pair = (base, norm_artist)
        if base and pair in seen_pairs:
            continue
        if base and title_counts.get(base, 0) >= max_per_title:
            continue
        seen_ids.add(tr.track_id)
        if base:
            seen_pairs.add(pair)
            title_counts[base] = title_counts.get(base, 0) + 1
        result.append(tr)

    return result


def _is_cancelled(stop) -> bool:
    return bool(callable(stop) and stop())


def _is_valid_stream_url(url: str) -> bool:
    if not isinstance(url, str) or not url or len(url) > 8192 or url != url.strip():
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


def _source_label(source: str) -> str:
    return _SOURCE_LABELS.get(str(source or "").lower(), "QQ音乐")


def _normalize_source(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if s in _PROVIDER_TO_SOURCE:
        return _PROVIDER_TO_SOURCE[s]
    if s == "tx":
        return "qq"
    return s


def _upgrade_cover_url(url: str) -> str:
    s = str(url or "").strip()
    if not s:
        return ""
    if s.startswith("http://"):
        s = "https://" + s[7:]
    if "y.gtimg.cn" in s and "T002R300x300M000" in s:
        s = s.replace("T002R300x300M000", "T002R500x500M000")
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
    duration_s = int(round(item.duration)) if isinstance(item.duration, (int, float)) and item.duration > 0 else 0
    cover_url = _upgrade_cover_url(item.artwork_url)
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
        quality_hint="FLAC",
    )


def _describe_resolved_stream(
    url: str,
    requested_tier: str,
    source: str,
    *,
    fallback_used: bool = False,
) -> ResolvedStream:
    parsed = urlsplit(url)
    haystack = (parsed.path + "?" + parsed.query).lower()
    if ".flac" in haystack or "format$flac" in haystack or "quflac" in haystack:
        codec = "flac"
        lossless = True
    elif ".wav" in haystack:
        codec = "wav"
        lossless = True
    elif ".ape" in haystack:
        codec = "ape"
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
        lossless = requested_tier in ("hires", "lossless")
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
        )

    if lossless:
        if requested_tier == "hires":
            actual_quality = "hires"
            badge_text = "Hi-Res · FLAC" if codec == "flac" else f"Hi-Res · {codec.upper()}"
        else:
            actual_quality = "lossless"
            badge_text = "无损 FLAC" if codec == "flac" else f"无损 {codec.upper()}"
    else:
        if requested_tier in ("hires", "lossless", "exhigh") and "m500" not in haystack:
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
    ):
        self._registry = registry if registry is not None else SourceRegistry("music")
        self._gateway = gateway
        self._proxy = proxy
        self._hydrate_covers = hydrate_covers
        self._cache_path = (
            Path(cache_path)
            if cache_path is not None
            else (_settings.app_dir() / "free_music_covers.json")
        )
        self._cover_lock = threading.Lock()
        self._cover_cache: dict[str, tuple[float, str]] = {}
        self._load_disk_cover_cache()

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

    def _load_disk_cover_cache(self) -> None:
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
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._cache_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _get_cached_cover(self, card_id: str) -> str:
        now = time.time()
        with self._cover_lock:
            entry = self._cover_cache.get(card_id)
            if entry is not None and entry[0] > now:
                return entry[1]
        return ""

    def _set_cached_cover(self, card_id: str, url: str) -> None:
        clean = _upgrade_cover_url(url)
        if not clean:
            return
        with self._cover_lock:
            self._cover_cache[card_id] = (time.time() + _COVER_CACHE_TTL_S, clean)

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

    def featured_cards(self, category: str = "all") -> list[FreePlaylistCard]:
        """Return 18+ curated charts & playlists, hydrating real HD cover URLs with RAM/disk cache."""
        cat = str(category or "all").strip().lower()
        if cat == "podcast":
            return self.featured_podcasts()
        selected = [
            card for card in _CURATED_CARDS
            if cat in ("", "all") or card.category == cat
        ]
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
        resp = fetch_document(
            url,
            cancel=stop,
            timeout=6.0,
            proxy=self._proxy,
            referer="https://y.qq.com/",
            max_bytes=2 * 1024 * 1024,
            user_agent=_UA,
        )
        if getattr(resp, "status", 200) != 200 or not getattr(resp, "body", b""):
            return []
        raw = json.loads(resp.body.decode("utf-8", errors="replace"))
        req0 = raw.get("req_0") if isinstance(raw, dict) else None
        data = req0.get("data") if isinstance(req0, dict) else None
        if not isinstance(data, dict):
            return []

        if card_id:
            top_meta = data.get("data") if isinstance(data.get("data"), dict) else {}
            top_cov = _upgrade_cover_url(
                top_meta.get("frontPicUrl")
                or top_meta.get("mbFrontLogoUrl")
                or top_meta.get("headPicUrl")
                or ""
            )
            if top_cov:
                self._set_cached_cover(card_id, top_cov)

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
        return deduped[:limit]

    def _load_playlist_url(self, url: str, *, limit: int, stop=None) -> list[FreeMusicTrack]:
        loader = getattr(music_playlists, "load_music_playlist", None) or music_playlists.fetch_playlist
        pl = loader(url, proxy=self._proxy, timeout=8.0, cancel=stop)
        tracks: list[FreeMusicTrack] = []
        seen_ids: set[str] = set()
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
        deduped = deduplicate_and_rank_tracks(tracks, strict_unique_title=True)
        return deduped[:limit]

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

        def _resolve_seed(idx: int, seed: str) -> tuple[int, FreeMusicTrack | None]:
            if _is_cancelled(stop):
                return idx, None
            for src in src_order[:2]:
                prov = providers.get(src)
                if prov is None:
                    continue
                try:
                    page = prov.search(seed, limit=6, cancel=stop, timeout=5.0, proxy=self._proxy)
                except Exception:
                    continue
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
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(_resolve_seed, i, s) for i, s in enumerate(seeds)]
            for fut in as_completed(futs):
                try:
                    idx, tr = fut.result()
                    if tr is not None:
                        picked.append((idx, tr))
                except Exception:
                    continue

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

        handlers: list = []
        if self._proxy:
            handlers.append(urllib.request.ProxyHandler({"http": self._proxy, "https": self._proxy}))
        opener = urllib.request.build_opener(*handlers)

        text = ""
        last_exc: Exception | None = None
        for cand_url in candidates:
            if _is_cancelled(stop):
                return []
            try:
                clean_url = validate_podcast_url(cand_url, require_https=False)
                req = urllib.request.Request(
                    clean_url,
                    headers={
                        "User-Agent": _UA,
                        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
                        "Accept-Encoding": "gzip, deflate",
                    },
                )
                with opener.open(req, timeout=6.0) as resp:
                    encoding = str(resp.headers.get("Content-Encoding") or "").strip().lower()
                    raw_bytes = resp.read(640 * 1024)
                if encoding == "gzip":
                    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    raw_bytes = decomp.decompress(raw_bytes, 1536 * 1024)
                elif encoding == "deflate":
                    decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                    raw_bytes = decomp.decompress(raw_bytes, 1536 * 1024)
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

    def _http_json_get(self, url: str, *, referer: str = "", timeout: float = 3.5) -> object:
        headers = {"User-Agent": _UA, "Accept": "application/json, text/plain, */*"}
        if referer:
            headers["Referer"] = referer
        req = urllib.request.Request(url, headers=headers)
        handlers: list = []
        if self._proxy:
            handlers.append(urllib.request.ProxyHandler({"http": self._proxy, "https": self._proxy}))
        opener = urllib.request.build_opener(*handlers)
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(256 * 1024)
        return json.loads(raw.decode("utf-8", errors="replace"))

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

        # 2. Public Meting tencent search supplement
        try:
            mt_url = _IMETO_SEARCH_ENDPOINT + "?" + urlencode(
                {"server": "tencent", "type": "search", "id": q[:128]}
            )
            mt_rows = getter(mt_url, referer="", timeout=3.5)
            if isinstance(mt_rows, list):
                for row in mt_rows:
                    if not isinstance(row, dict) or len(tracks) >= limit:
                        continue
                    raw_u = str(row.get("url") or "")
                    qs = parse_qs(urlsplit(raw_u).query)
                    mid = str((qs.get("id") or [""])[0] or row.get("id") or "").strip()
                    name = str(row.get("title") or row.get("name") or "").strip()
                    artist = str(row.get("author") or row.get("artist") or "").strip()
                    if not re.fullmatch(r"[A-Za-z0-9]{8,32}", mid) or not name or mid in seen_mids:
                        continue
                    seen_mids.add(mid)
                    tracks.append(
                        FreeMusicTrack(
                            track_id=f"qq:{mid}",
                            source="qq",
                            rid=mid,
                            title=name,
                            artist=artist,
                            source_label="QQ音乐",
                            quality_hint="FLAC",
                        )
                    )
        except Exception:
            pass

        return tracks[:limit]

    def search_tracks(
        self,
        keyword: str,
        *,
        source_filter: str = "all",
        limit: int = 36,
        stop=None,
        federated_timeout_s: float | None = None,
    ) -> list[FreeMusicTrack]:
        """Search tracks across QQ/NetEase/Kuwo in parallel with per-adapter timeout isolation."""
        query = str(keyword or "").strip()
        cap = max(1, min(int(limit or 36), 200))
        if not query or _is_cancelled(stop):
            return []

        if _is_playlist_input(query):
            try:
                return self._load_playlist_url(query, limit=cap, stop=stop)
            except Exception:
                return []

        flt = str(source_filter or "all").strip().lower()
        if flt in ("tx", "qing_tx"):
            flt = "qq"
        elif flt == "qing_wy":
            flt = "wy"
        elif flt == "qing_kw":
            flt = "kw"

        if flt in ("qq", "wy", "kw"):
            target_sources = (flt,)
        else:
            target_sources = ("qq", "wy", "kw")

        providers = self._providers_by_source()
        active = [(src, providers[src]) for src in target_sources if src in providers]
        if not active:
            return []

        per_source_limit = min(30, max(12, cap if len(active) == 1 else (cap + 1) // 2))
        by_source: dict[str, list[FreeMusicTrack]] = {src: [] for src, _ in active}
        wall_budget = (
            float(federated_timeout_s)
            if federated_timeout_s is not None
            else _FEDERATED_SEARCH_TIMEOUT_S
        )
        src_timeout = min(_PER_SOURCE_SEARCH_TIMEOUT_S, max(0.5, wall_budget))

        def _query_one(src: str, prov) -> tuple[str, list[FreeMusicTrack]]:
            if _is_cancelled(stop):
                return src, []
            out: list[FreeMusicTrack] = []
            try:
                page = prov.search(
                    query,
                    limit=per_source_limit,
                    cancel=stop,
                    timeout=src_timeout,
                    proxy=self._proxy,
                )
                for item in getattr(page, "items", ()) or ():
                    track = _catalog_item_to_track(item)
                    if track is not None:
                        out.append(track)
            except Exception:
                out = []
            if not out and src == "qq" and self._is_live_builtin_provider(prov):
                out = self._search_qq_fallback(query, limit=per_source_limit, stop=stop)
            return src, out

        if len(active) == 1:
            src, prov = active[0]
            _, rows = _query_one(src, prov)
            by_source[src] = rows
        else:
            pool = ThreadPoolExecutor(max_workers=len(active))
            try:
                futs = {pool.submit(_query_one, src, prov): src for src, prov in active}
                try:
                    for fut in as_completed(futs, timeout=wall_budget):
                        try:
                            src, rows = fut.result()
                            by_source[src] = rows
                        except Exception:
                            continue
                except TimeoutError:
                    pass
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

        ordered_sources = sorted(by_source.keys(), key=lambda s: _SOURCE_RANK.get(s, 99))
        combined: list[FreeMusicTrack] = []
        for src in ordered_sources:
            combined.extend(by_source[src])

        ranked = deduplicate_and_rank_tracks(combined, query=query, strict_unique_title=False)
        return ranked[:cap]

    # ---- stream resolution (fast Hi-Res -> Lossless + Meting/GDStudio secondary fallback) ----

    def _try_resolve_on_source(
        self,
        gateway: QingGateway,
        source: str,
        rid: str,
        ladder: tuple[str, ...],
        *,
        stop=None,
        fallback_used: bool = False,
    ) -> tuple[ResolvedStream | None, str]:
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
                continue
            url = data.get("url") if isinstance(data, dict) else None
            if _is_valid_stream_url(url):
                return (
                    _describe_resolved_stream(
                        url,
                        tier,
                        source,
                        fallback_used=fallback_used,
                    ),
                    "",
                )
            last_err = "网关未返回有效直链"
        return None, last_err

    def _try_resolve_via_meting(
        self,
        source: str,
        rid: str,
        *,
        stop=None,
    ) -> ResolvedStream | None:
        """Secondary public Meting gateway fallback when QingGateway fails or times out."""
        server = _METING_SERVER_MAP.get(source)
        if not server or not rid or _is_cancelled(stop):
            return None

        handlers: list = [_NoRedirectHandler()]
        if self._proxy:
            handlers.append(urllib.request.ProxyHandler({"http": self._proxy, "https": self._proxy}))
        opener = urllib.request.build_opener(*handlers)

        for base in _METING_ENDPOINTS:
            if _is_cancelled(stop):
                raise PlaybackError("已取消解析")
            target = f"{base}?{urlencode({'server': server, 'type': 'url', 'id': str(rid)})}"
            req = urllib.request.Request(target, headers={"User-Agent": _UA})
            stream_url = ""
            try:
                with opener.open(req, timeout=2.5) as resp:
                    ct = str(resp.headers.get("Content-Type") or "").lower()
                    loc = str(resp.headers.get("Location") or "").strip()
                    if _is_valid_stream_url(loc):
                        stream_url = loc
                    elif ct.startswith("audio/"):
                        stream_url = target
                    elif "json" in ct:
                        body = json.loads(resp.read(8192).decode("utf-8", errors="replace"))
                        if isinstance(body, dict) and _is_valid_stream_url(body.get("url", "")):
                            stream_url = str(body["url"]).strip()
            except urllib.error.HTTPError as exc:
                if exc.code in (301, 302, 303, 307, 308) and exc.headers:
                    loc = str(exc.headers.get("Location") or "").strip()
                    if _is_valid_stream_url(loc):
                        stream_url = loc
            except Exception:
                continue

            if _is_valid_stream_url(stream_url):
                return _describe_resolved_stream(
                    stream_url,
                    "exhigh",
                    source,
                    fallback_used=True,
                )
        return None

    def _try_resolve_via_gdstudio(
        self,
        source: str,
        rid: str,
        requested_tier: str = "lossless",
        *,
        stop=None,
        http_get=None,
    ) -> ResolvedStream | None:
        """Public GDStudio API fallback for NetEase tracks (supports FLAC 999 & 320k MP3)."""
        if source != "wy" or not rid or not str(rid).isdigit() or _is_cancelled(stop):
            return None
        getter = http_get or self._http_json_get
        br_ladder = ("999", "320") if requested_tier in ("hires", "lossless") else ("320", "128")
        for br in br_ladder:
            if _is_cancelled(stop):
                raise PlaybackError("已取消解析")
            url = _GDSTUDIO_ENDPOINT + "?" + urlencode(
                {"types": "url", "source": "netease", "id": str(rid), "br": br}
            )
            try:
                payload = getter(url, referer="https://music.gdstudio.xyz/", timeout=2.8)
            except Exception:
                continue
            cand = str(payload.get("url") or "").strip() if isinstance(payload, dict) else ""
            if _is_valid_stream_url(cand):
                tier_hint = "lossless" if br == "999" else ("exhigh" if br == "320" else "standard")
                return _describe_resolved_stream(cand, tier_hint, "wy", fallback_used=True)
        return None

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
    ) -> ResolvedStream:
        """Fast bounded stream resolution (hires 2.2s -> lossless 3.0s) with cross-provider & Meting fallback."""
        if _is_cancelled(stop):
            raise PlaybackError("已取消解析")

        primary_source = _normalize_source(track.source)

        # Direct playback for RSS podcast episodes
        if primary_source == "podcast" and _is_valid_stream_url(track.rid):
            return _describe_resolved_stream(track.rid, "standard", "podcast", fallback_used=False)

        tier_key = str(quality or "lossless").strip().lower()
        ladder = _QUALITY_LADDERS.get(tier_key, _QUALITY_LADDERS["lossless"])
        gateway = self._get_gateway()

        last_err = ""
        if primary_source in ("qq", "wy", "kw", "kg") and track.rid:
            resolved, last_err = self._try_resolve_on_source(
                gateway,
                primary_source,
                track.rid,
                ladder,
                stop=stop,
                fallback_used=False,
            )
            if resolved is not None:
                return resolved

        # Automatic cross-provider fallback via QingGateway: qq -> wy -> kw (excluding primary_source)
        alt_matches: list[tuple[str, str]] = []
        search_q = f"{track.title} {track.artist}".strip()
        if search_q:
            for alt_source in _FALLBACK_ORDER:
                if alt_source == primary_source:
                    continue
                if _is_cancelled(stop):
                    raise PlaybackError("已取消解析")
                candidates = self.search_tracks(search_q, source_filter=alt_source, limit=6, stop=stop)
                match = self._pick_best_match(track, candidates)
                if match is None:
                    continue
                alt_matches.append((alt_source, match.rid))
                resolved, alt_err = self._try_resolve_on_source(
                    gateway,
                    alt_source,
                    match.rid,
                    ladder,
                    stop=stop,
                    fallback_used=True,
                )
                if resolved is not None:
                    return resolved
                if alt_err:
                    last_err = alt_err

        # Secondary stream fallback: Meting + GDStudio Public Gateways (only when QingGateway is real & failed)
        if isinstance(gateway, QingGateway):
            meting_targets: list[tuple[str, str]] = []
            if primary_source in _METING_SERVER_MAP and track.rid:
                meting_targets.append((primary_source, track.rid))
            for alt_src, alt_rid in alt_matches:
                if alt_src in _METING_SERVER_MAP and alt_rid:
                    meting_targets.append((alt_src, alt_rid))
            for m_src, m_rid in meting_targets:
                resolved_m = self._try_resolve_via_meting(m_src, m_rid, stop=stop)
                if resolved_m is not None:
                    return resolved_m
                if m_src == "wy":
                    resolved_gd = self._try_resolve_via_gdstudio(
                        m_src, m_rid, tier_key, stop=stop
                    )
                    if resolved_gd is not None:
                        return resolved_gd

        raise PlaybackError(last_err or "所有免费线路均未能解析出可播放音频直链")


__all__ = [
    "FreeMusicHub",
    "FreeMusicTrack",
    "FreePlaylistCard",
    "QUALITY_TIERS",
    "ResolvedStream",
    "deduplicate_and_rank_tracks",
    "featured_podcasts",
]
