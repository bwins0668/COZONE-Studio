"""CNHiFi (www.cnhifi.com / hr.cnhifi.net / hires.cnhifi.net) Hi-Res catalog & Baidu-first detail adapter.

Supports both public live catalog/detail browsing (before VIP login) and
authenticated VIP sessions with anti-risk-control safeguards:
- Prioritizes Baidu Netdisk (``DEFAULT_CNHIFI_PLATFORM_ORDER[0] == "baidu"``).
- Never batch-prefetches album detail pages; fetches ``/show/?id=...`` solely when
  the user opens or plays one specific album.
- Separates APlayer audition MP3 streams (``availability='preview'``) from full
  Hi-Res netdisk share packages (``format='netdisk'`` + extracted access/unzip codes),
  and marks VIP-gated extraction codes cleanly with ``vip_required=True``.
"""
from __future__ import annotations

from dataclasses import dataclass
import html
from html.parser import HTMLParser
import re
from typing import Any, Iterable
from urllib.parse import parse_qs, urljoin, urlsplit

from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .audio_quality import AudioQuality
from .cnhifi_account import (
    ALIAS_HOSTS,
    CnhifiAccountError,
    DISPLAY_NAME,
    MIRROR_ORIGINS,
    ORIGIN,
    PUBLIC_ORIGIN,
    active_account,
    canonicalize_cnhires_url,
    fetch_public_cnhifi_page,
    inspect_response_safety,
    is_cnhifi_alias_host,
    is_cnhifi_official_host,
)
from .music_providers import MusicProviderError, _check_cancel, _query_limit

DEFAULT_CNHIFI_PLATFORM_ORDER: tuple[str, ...] = ("baidu", "quark", "115", "pan123", "aliyun")
CNHIFI_VIP_NOTE = "登录 CNHiFi 账号即可自动获取百度网盘提取码"

MAX_BODY_BYTES = 1024 * 1024
MAX_NODES = 30000
MAX_DEPTH = 96
MAX_ITEMS = 30
_IGNORED = frozenset(("script", "style", "svg", "noscript", "template"))
_VOID = frozenset(("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"))
_HIDDEN_INLINE_TAGS = frozenset(("span", "font", "i", "b", "em", "small", "sup", "sub"))
_HIDDEN_STYLE_RE = re.compile(r"(?:display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?:\D|$)|opacity\s*:\s*0(?:\D|$))", re.I)
_HIDDEN_CLASSES = frozenset(("jammer", "hide", "hidden", "d-none", "invisible"))
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]+)\}", re.S)
_CSS_CLASS_SEL_RE = re.compile(r"\.([A-Za-z_][A-Za-z0-9_-]{0,63})")
_BLOCK_BREAK_TAGS = frozenset(("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"))
_SPEC_RE = re.compile(
    r"(?P<codec>WAV|FLAC|DSD\d*|DSF|DFF|APE|ALAC|MP3|AAC)"
    r"(?:[^0-9]*(?P<rate>\d+(?:\.\d+)?)\s*k(?:hz)?)?"
    r"(?:[^0-9]*(?P<bits>\d{2})\s*bit)?",
    re.I,
)
_UNZIP_RE = re.compile(r"默认解压密码[:：]?\s*([A-Za-z0-9._-]{2,32})", re.I)
_SCRIPT_URL_RE = re.compile(r"""https?://[^\s'"<>\\)\]]+""", re.I)
_SCRIPT_INTEREST_MARKERS = (
    "aplayer",
    "audio",
    "pan.",
    "115.com",
    "115cdn.com",
    "anxia.com",
    "123pan",
    "123684",
    "123865",
    "123912",
    "aliyundrive",
    "alipan",
    "cloud.189",
    "caiyun.139",
    "lanzou",
    "ctfile",
    "解压密码",
    "提取码",
    "pwd",
)
_APLAYER_URL_RE = re.compile(r"""url\s*:\s*(['"])(https?://[^'"]+)\1""", re.I)
_APLAYER_NAME_RE = re.compile(r"""name\s*:\s*(['"])([^'"]{1,200})\1""", re.I)
_DURATION_RE = re.compile(r"(?:\b|\(|\[|【)(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\b|\)|\]|】)")
_TRACK_LINE_RE = re.compile(
    r"^\s*(?:(?:CD|DISC)\s*\d+\s*[-_.]?\s*)?0*(\d{1,3})\s*(?:[\.](?!\d)|[、:：\)\]]|\s+-\s+|\s*-\s+)(.+?)\s*$",
    re.I,
)
_TRACK_NOISE_RE = re.compile(
    r"(百度网盘|夸克网盘|阿里云盘|123云盘|迅雷云盘|天翼云盘|蓝奏云|解压密码|提取码|立即下载|VIP会员|退出登录|个人中心|首页|分类)",
    re.I,
)
_RELEASE_RE = re.compile(
    r"(?:发行(?:时间|日期)?|出版(?:时间|公司)?|唱片公司|厂牌|年份|发售日期)[:：]\s*([^<\r\n]{2,64})",
    re.I,
)
_NETDISK_HOST_MAP: dict[str, tuple[str, str]] = {
    "pan.baidu.com": ("baidu", "百度网盘"),
    "yun.baidu.com": ("baidu", "百度网盘"),
    "pan.quark.cn": ("quark", "夸克网盘"),
    "115.com": ("115", "115网盘"),
    "www.115.com": ("115", "115网盘"),
    "115cdn.com": ("115", "115网盘"),
    "anxia.com": ("115", "115网盘"),
    "pan.uc.cn": ("uc", "UC网盘"),
    "www.aliyundrive.com": ("aliyun", "阿里云盘"),
    "aliyundrive.com": ("aliyun", "阿里云盘"),
    "www.alipan.com": ("aliyun", "阿里云盘"),
    "alipan.com": ("aliyun", "阿里云盘"),
    "www.123pan.com": ("pan123", "123云盘"),
    "www.123684.com": ("pan123", "123云盘"),
    "www.123865.com": ("pan123", "123云盘"),
    "www.123912.com": ("pan123", "123云盘"),
    "123pan.com": ("pan123", "123云盘"),
    "pan.xunlei.com": ("xunlei", "迅雷云盘"),
    "cloud.189.cn": ("cloud189", "天翼云盘"),
    "caiyun.139.com": ("cloud139", "移动云盘"),
}
_VIP_GATE_MARKERS: tuple[str, ...] = (
    "当前级别没有下载权限",
    "请先登录",
    "login-required",
    "登录后查看",
    "登录后下载",
    "登录后获取",
    "会员专享下载",
    "VIP专享下载",
    "仅限VIP",
    "升级VIP",
    "VIP可见",
)
_VIP_MASKED_PWD_RE = re.compile(r"提取码[:：]?\s*(?:\*{2,}|请登录|登录可见|VIP)", re.I)
_DIRECT_AUDIO_EXTS = ("flac", "wav", "mp3", "m4a", "aac", "ogg", "opus", "aiff", "ape")
_EXT_MIMES = {
    "flac": "audio/flac",
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "aiff": "audio/aiff",
    "ape": "audio/x-ape",
}


@dataclass(frozen=True)
class AudiophileRadioStation:
    """24/7 direct-streaming lossless FLAC / high-bitrate audiophile internet radio station."""

    station_id: str
    title: str
    broadcaster: str
    url: str
    encoding: str
    codec: str
    lossless: bool
    genre: str
    tags: tuple[str, ...] = ()
    fallback_urls: tuple[str, ...] = ()
    bitrate_kbps: int = 0
    sample_rate: int = 44100
    bit_depth: int = 16
    cover_url: str = ""
    vip: bool = False
    is_radio: bool = True

    @property
    def id(self) -> str:
        return self.station_id

    @property
    def item_id(self) -> str:
        return self.station_id

    @property
    def spec_badge(self) -> str:
        return self.encoding

    @property
    def audio_spec(self) -> dict[str, Any]:
        return cnhifi_item_audio_spec(self)

    @property
    def source_url(self) -> str:
        return self.url

    @property
    def category(self) -> str:
        return "radio"

    @property
    def artist(self) -> str:
        if self.tags:
            return f"{self.broadcaster} · {' / '.join(self.tags[:2])}"
        return self.broadcaster

    @property
    def quality(self) -> AudioQuality:
        low_codec = self.codec.lower()
        return AudioQuality(
            codec=low_codec,
            container="ogg" if low_codec == "flac" and "flacm" in self.url else low_codec,
            sample_rate=self.sample_rate,
            bit_depth=self.bit_depth if self.lossless else None,
            bitrate=(self.bitrate_kbps * 1000) if self.bitrate_kbps > 0 else None,
            lossless=self.lossless,
            label=self.encoding,
            verified=True,
        )

    @property
    def all_stream_urls(self) -> tuple[str, ...]:
        seen: list[str] = []
        for cand in (self.url, *self.fallback_urls):
            clean = str(cand or "").strip()
            if clean and clean not in seen:
                seen.append(clean)
        return tuple(seen)

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.station_id,
            "station_id": self.station_id,
            "item_id": self.station_id,
            "title": self.title,
            "broadcaster": self.broadcaster,
            "artist": self.artist,
            "url": self.url,
            "encoding": self.encoding,
            "spec_badge": self.encoding,
            "codec": self.codec,
            "lossless": self.lossless,
            "genre": self.genre,
            "tags": list(self.tags),
            "fallback_urls": list(self.fallback_urls),
            "bitrate_kbps": self.bitrate_kbps,
            "sample_rate": self.sample_rate,
            "bit_depth": self.bit_depth,
            "cover_url": self.cover_url,
            "vip": self.vip,
            "is_radio": self.is_radio,
        }

    def __getitem__(self, key: str) -> object:
        return self.to_dict()[key]

    def get(self, key: str, default: object = None) -> object:
        return self.to_dict().get(key, default)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in self.to_dict()

    def to_catalog_item(self) -> CatalogItem:
        tag_str = " / ".join(self.tags)
        desc_parts = [p for p in (self.encoding, self.broadcaster, tag_str, "24/7 直连电台") if p]
        return CatalogItem(
            provider_id="cnhifi_music",
            item_id=self.station_id,
            kind="music",
            title=self.title,
            creators=(self.broadcaster,),
            source_url=self.url,
            description=" · ".join(desc_parts),
            artwork_url=self.cover_url,
            formats=(self.encoding,),
            evidence=(
                "cnhifi:audiophile_radio",
                f"cnhifi:codec:{self.codec.lower()}",
                f"cnhifi:genre:{self.genre}",
            ),
        )


BUILTIN_AUDIOPHILE_RADIOS: tuple[AudiophileRadioStation, ...] = (
    AudiophileRadioStation(
        station_id="rp_main_flac",
        title="Radio Paradise Main Mix (FLAC Lossless)",
        broadcaster="Radio Paradise",
        url="https://stream.radioparadise.com/flacm",
        encoding="FLAC Lossless",
        codec="FLAC",
        lossless=True,
        genre="eclectic",
        tags=("FLAC无损", "综合发烧", "摇滚民谣"),
        fallback_urls=(
            "https://stream.radioparadise.com/flac",
            "https://stream.radioparadise.com/aac-320",
        ),
        bitrate_kbps=1050,
        sample_rate=44100,
        bit_depth=16,
    ),
    AudiophileRadioStation(
        station_id="rp_mellow_flac",
        title="Radio Paradise Mellow Mix (FLAC Lossless)",
        broadcaster="Radio Paradise",
        url="https://stream.radioparadise.com/mellow-flacm",
        encoding="FLAC Lossless",
        codec="FLAC",
        lossless=True,
        genre="chill",
        tags=("FLAC无损", "舒缓人声", "原声吉他"),
        fallback_urls=(
            "https://stream.radioparadise.com/mellow-flac",
            "https://stream.radioparadise.com/mellow-320",
        ),
        bitrate_kbps=980,
        sample_rate=44100,
        bit_depth=16,
    ),
    AudiophileRadioStation(
        station_id="rp_rock_flac",
        title="Radio Paradise Rock Mix (FLAC Lossless)",
        broadcaster="Radio Paradise",
        url="https://stream.radioparadise.com/rock-flacm",
        encoding="FLAC Lossless",
        codec="FLAC",
        lossless=True,
        genre="rock",
        tags=("FLAC无损", "经典摇滚", "动态试音"),
        fallback_urls=(
            "https://stream.radioparadise.com/rock-flac",
            "https://stream.radioparadise.com/rock-320",
        ),
        bitrate_kbps=1120,
        sample_rate=44100,
        bit_depth=16,
    ),
    AudiophileRadioStation(
        station_id="rp_global_flac",
        title="Radio Paradise Global Mix (FLAC Lossless)",
        broadcaster="Radio Paradise",
        url="https://stream.radioparadise.com/global-flacm",
        encoding="FLAC Lossless",
        codec="FLAC",
        lossless=True,
        genre="world",
        tags=("FLAC无损", "世界音乐", "环球发烧"),
        fallback_urls=(
            "https://stream.radioparadise.com/global-flac",
            "https://stream.radioparadise.com/global-320",
        ),
        bitrate_kbps=1020,
        sample_rate=44100,
        bit_depth=16,
    ),
    AudiophileRadioStation(
        station_id="somafm_groovesalad",
        title="SomaFM Groove Salad Ambient",
        broadcaster="SomaFM",
        url="https://ice2.somafm.com/groovesalad-256-mp3",
        encoding="256k Audiophile",
        codec="MP3",
        lossless=False,
        genre="ambient",
        tags=("环境弛放", "电子声场", "256k发烧"),
        fallback_urls=(
            "https://ice4.somafm.com/groovesalad-256-mp3",
            "https://ice1.somafm.com/groovesalad-128-aac",
        ),
        bitrate_kbps=256,
        sample_rate=44100,
        bit_depth=16,
    ),
    AudiophileRadioStation(
        station_id="somafm_dronezone",
        title="SomaFM Drone Zone Atmospheric",
        broadcaster="SomaFM",
        url="https://ice2.somafm.com/dronezone-256-mp3",
        encoding="256k Audiophile",
        codec="MP3",
        lossless=False,
        genre="ambient",
        tags=("深空氛围", "低频声场", "256k发烧"),
        fallback_urls=(
            "https://ice4.somafm.com/dronezone-256-mp3",
            "https://ice1.somafm.com/dronezone-128-aac",
        ),
        bitrate_kbps=256,
        sample_rate=44100,
        bit_depth=16,
    ),
    AudiophileRadioStation(
        station_id="somafm_lush",
        title="SomaFM Lush Vocals",
        broadcaster="SomaFM",
        url="https://ice2.somafm.com/lush-128-aac",
        encoding="128k AAC Audiophile",
        codec="AAC",
        lossless=False,
        genre="chill",
        tags=("柔美女声", "舒缓人声", "AAC发烧"),
        fallback_urls=(
            "https://ice4.somafm.com/lush-128-aac",
            "https://ice1.somafm.com/lush-128-mp3",
        ),
        bitrate_kbps=128,
        sample_rate=44100,
        bit_depth=16,
    ),
    AudiophileRadioStation(
        station_id="somafm_jazz",
        title="SomaFM Sonic Universe Jazz",
        broadcaster="SomaFM",
        url="https://ice2.somafm.com/sonicuniverse-256-mp3",
        encoding="256k Audiophile",
        codec="MP3",
        lossless=False,
        genre="jazz",
        tags=("现代爵士", "铜管器乐", "256k发烧"),
        fallback_urls=(
            "https://ice4.somafm.com/sonicuniverse-256-mp3",
            "https://ice1.somafm.com/sonicuniverse-128-aac",
        ),
        bitrate_kbps=256,
        sample_rate=44100,
        bit_depth=16,
    ),
    AudiophileRadioStation(
        station_id="somafm_folkfwd",
        title="SomaFM Folk Forward",
        broadcaster="SomaFM",
        url="https://ice2.somafm.com/folkfwd-128-mp3",
        encoding="128k Audiophile",
        codec="MP3",
        lossless=False,
        genre="folk",
        tags=("独立民谣", "原声吉他", "民谣发烧"),
        fallback_urls=(
            "https://ice4.somafm.com/folkfwd-128-mp3",
            "https://ice1.somafm.com/folkfwd-128-aac",
        ),
        bitrate_kbps=128,
        sample_rate=44100,
        bit_depth=16,
    ),
    AudiophileRadioStation(
        station_id="somafm_defcon",
        title="SomaFM DEF CON Radio",
        broadcaster="SomaFM",
        url="https://ice2.somafm.com/defcon-256-mp3",
        encoding="256k Audiophile",
        codec="MP3",
        lossless=False,
        genre="electronic",
        tags=("电子合成", "电子声场", "256k发烧"),
        fallback_urls=(
            "https://ice4.somafm.com/defcon-256-mp3",
            "https://ice1.somafm.com/defcon-128-aac",
        ),
        bitrate_kbps=256,
        sample_rate=44100,
        bit_depth=16,
    ),
    AudiophileRadioStation(
        station_id="radio_swiss_classic",
        title="Radio Swiss Classic",
        broadcaster="SRG SSR",
        url="https://stream.srg-ssr.ch/m/rsc_de/mp3_128",
        encoding="128k Audiophile",
        codec="MP3",
        lossless=False,
        genre="classical",
        tags=("瑞士古典", "交响室内乐", "24/7纯乐"),
        fallback_urls=(
            "https://stream.srg-ssr.ch/m/rsc_de/aacp_96",
            "https://stream.srg-ssr.ch/m/rsc_fr/mp3_128",
        ),
        bitrate_kbps=128,
        sample_rate=44100,
        bit_depth=16,
    ),
    AudiophileRadioStation(
        station_id="radio_swiss_jazz",
        title="Radio Swiss Jazz",
        broadcaster="SRG SSR",
        url="https://stream.srg-ssr.ch/m/rsj/mp3_128",
        encoding="128k Audiophile",
        codec="MP3",
        lossless=False,
        genre="jazz",
        tags=("瑞士爵士", "经典蓝调", "24/7纯乐"),
        fallback_urls=(
            "https://stream.srg-ssr.ch/m/rsj/aacp_96",
            "https://ice2.somafm.com/sonicuniverse-256-mp3",
        ),
        bitrate_kbps=128,
        sample_rate=44100,
        bit_depth=16,
    ),
)

_RADIO_BY_ID: dict[str, AudiophileRadioStation] = {r.station_id: r for r in BUILTIN_AUDIOPHILE_RADIOS}
_RADIO_GENRE_AFFINITY: dict[str, tuple[str, ...]] = {
    "eclectic": ("rock", "chill", "world", "folk"),
    "chill": ("ambient", "folk", "eclectic"),
    "rock": ("eclectic", "world", "electronic"),
    "world": ("eclectic", "folk", "chill"),
    "ambient": ("chill", "electronic"),
    "jazz": ("classical", "chill"),
    "folk": ("chill", "eclectic", "world"),
    "electronic": ("ambient", "rock", "eclectic"),
    "classical": ("jazz", "chill", "ambient"),
}


def list_audiophile_radios(
    *,
    genre: str = "",
    lossless_only: bool = False,
) -> tuple[AudiophileRadioStation, ...]:
    """Return built-in 24/7 audiophile radio stations filtered optionally by genre or FLAC lossless tier."""
    want_genre = str(genre or "").strip().lower()
    out: list[AudiophileRadioStation] = []
    for st in BUILTIN_AUDIOPHILE_RADIOS:
        if lossless_only and not st.lossless:
            continue
        if want_genre and st.genre.lower() != want_genre and not any(want_genre in t.lower() for t in st.tags):
            continue
        out.append(st)
    return tuple(out)


def get_audiophile_radio(station_or_id: AudiophileRadioStation | str) -> AudiophileRadioStation | None:
    """Look up a built-in audiophile radio station by ID or primary/fallback stream URL."""
    if isinstance(station_or_id, AudiophileRadioStation):
        return station_or_id
    key = str(station_or_id or "").strip()
    if not key:
        return None
    direct = _RADIO_BY_ID.get(key)
    if direct is not None:
        return direct
    for st in BUILTIN_AUDIOPHILE_RADIOS:
        if key in st.all_stream_urls:
            return st
    return None


def pick_backup_audiophile_radio(
    station_or_id: AudiophileRadioStation | str,
    *,
    failed_urls: Iterable[str] = (),
    exclude_station_ids: Iterable[str] = (),
) -> tuple[AudiophileRadioStation, str] | None:
    """Resolve an automatic reconnect mirror URL or a same-genre backup radio station on stream drop."""
    st = get_audiophile_radio(station_or_id)
    if st is None:
        return None
    failed = {str(u).strip() for u in failed_urls if str(u or "").strip()}
    excluded = {str(sid).strip() for sid in exclude_station_ids if str(sid or "").strip()}

    # 1. Reconnect via un-failed primary or backup mirror URL of the current station first
    if st.station_id not in excluded:
        for cand_url in st.all_stream_urls:
            if cand_url not in failed:
                return (st, cand_url)

    # 2. Switch to highest-affinity peer station sharing genre/style tags with an un-failed stream URL
    excluded.add(st.station_id)
    affinities = _RADIO_GENRE_AFFINITY.get(st.genre.lower(), ())
    src_tags = set(st.tags)
    best: tuple[tuple[int, int, int, int], AudiophileRadioStation, str] | None = None
    for idx, peer in enumerate(BUILTIN_AUDIOPHILE_RADIOS):
        if peer.station_id in excluded:
            continue
        peer_url = next((u for u in peer.all_stream_urls if u not in failed), "")
        if not peer_url:
            continue
        same_genre = 2 if peer.genre.lower() == st.genre.lower() else (1 if peer.genre.lower() in affinities else 0)
        shared_tags = len(src_tags & set(peer.tags))
        same_lossless = 1 if peer.lossless == st.lossless else 0
        rank = (same_genre * 100 + shared_tags * 25, same_lossless * 20 + int(peer.lossless) * 10, peer.bitrate_kbps, -idx)
        if best is None or rank > best[0]:
            best = (rank, peer, peer_url)
    if best is None:
        return None
    return (best[1], best[2])


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict[str, str] | None = None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list = []
        self.parent: _Node | None = None

    def classes(self) -> set[str]:
        return set(self.attrs.get("class", "").split())

    def nodes(self):
        stack = [self]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(child for child in reversed(node.children) if isinstance(child, _Node))

    def text(self, limit: int = 1024, *, exclude_classes: frozenset[str] = frozenset()) -> str:
        values: list[str] = []
        size = 0
        stack = list(reversed(self.children))
        while stack and size < limit * 2:
            child = stack.pop()
            if isinstance(child, str):
                values.append(child[: limit * 2 - size])
                size += len(values[-1])
            elif not (exclude_classes and (child.classes() & exclude_classes)):
                stack.extend(reversed(child.children))
        return re.sub(r"\s+", " ", " ".join(values)).strip()[:limit]


class _Document(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.stack = [self.root]
        self.count = 0
        self.ignored: list[str] = []
        self.scripts: list[str] = []
        self.styles: list[str] = []
        self._in_script = False
        self._in_style = False
        self._script_buf: list[str] = []
        self._script_len: int = 0
        self._style_buf: list[str] = []
        self._style_len: int = 0
        self.og_image: str = ""

    def _flush_script_buf(self) -> None:
        if not self._script_buf:
            return
        full = "".join(self._script_buf)[:65536]
        self._script_buf.clear()
        self._script_len = 0
        if len(self.scripts) >= 32:
            return
        low = full.lower()
        if any(m in low for m in _SCRIPT_INTEREST_MARKERS):
            self.scripts.append(full)

    def _flush_style_buf(self) -> None:
        if not self._style_buf:
            return
        full = "".join(self._style_buf)[:65536]
        self._style_buf.clear()
        self._style_len = 0
        if len(self.styles) < 16:
            self.styles.append(full)

    def close(self) -> None:
        if self._in_script:
            self._in_script = False
            self._flush_script_buf()
        if self._in_style:
            self._in_style = False
            self._flush_style_buf()
        super().close()

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "script":
            self._in_script = True
            self._script_buf.clear()
            self._script_len = 0
        elif tag == "style":
            self._in_style = True
            self._style_buf.clear()
            self._style_len = 0
        if self.ignored:
            if tag in _IGNORED or tag == self.ignored[-1]:
                self.ignored.append(tag)
            return
        if tag in _IGNORED:
            self.ignored.append(tag)
            return
        attr_map = {str(k).lower(): str(v or "")[:4096] for k, v in attrs[:48]}
        if tag in _HIDDEN_INLINE_TAGS and (
            "hidden" in attr_map
            or bool(_HIDDEN_STYLE_RE.search(attr_map.get("style", "")))
            or bool(set(attr_map.get("class", "").lower().split()) & _HIDDEN_CLASSES)
        ):
            self.ignored.append(tag)
            return
        self.count += 1
        if self.count > MAX_NODES or len(self.stack) >= MAX_DEPTH:
            raise MusicProviderError("CNHiFi 页面结构超过处理上限")
        node = _Node(tag, attr_map)
        parent = self.stack[-1]
        node.parent = parent
        parent.children.append(node)
        if tag == "meta" and not self.og_image:
            meta_key = (node.attrs.get("property") or node.attrs.get("name") or "").strip().lower()
            if meta_key == "og:image":
                og_val = node.attrs.get("content", "").strip()
                if og_val:
                    self.og_image = og_val
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "script":
            self._in_script = False
            self._flush_script_buf()
        elif tag == "style":
            self._in_style = False
            self._flush_style_buf()
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
        for idx in range(len(self.stack) - 1, 0, -1):
            if self.stack[idx].tag == tag:
                del self.stack[idx:]
                break

    def handle_data(self, data):
        if self._in_script and data:
            rem = 65536 - self._script_len
            if rem > 0:
                piece = data[:rem]
                self._script_buf.append(piece)
                self._script_len += len(piece)
            return
        if self._in_style and data:
            rem = 65536 - self._style_len
            if rem > 0:
                piece = data[:rem]
                self._style_buf.append(piece)
                self._style_len += len(piece)
            return
        if not self.ignored and data:
            children = self.stack[-1].children
            piece = data[:65536]
            if children and isinstance(children[-1], str) and len(children[-1]) + len(piece) <= 65536:
                children[-1] += piece
            else:
                children.append(piece)


def _extract_hidden_css_classes(styles: list[str]) -> set[str]:
    """Collect CSS class names declared invisible inside <style> blocks (anti-copy UID watermarks)."""
    hidden: set[str] = set()
    if not styles:
        return hidden
    blob = re.sub(r"/\*.*?\*/", "", "\n".join(styles), flags=re.S)
    for m_rule in _CSS_RULE_RE.finditer(blob):
        sel_text, decl_text = m_rule.group(1), m_rule.group(2)
        if not _HIDDEN_STYLE_RE.search(decl_text):
            continue
        for part in sel_text.split(","):
            part = part.strip()
            if not part or ":" in part:
                continue
            for cls in _CSS_CLASS_SEL_RE.findall(part):
                hidden.add(cls.lower())
    return hidden


def _prune_hidden_inline_nodes(root: _Node, hidden_classes: set[str]) -> None:
    """Remove inline watermark nodes matching stylesheet-hidden classes and merge adjacent text."""
    if not hidden_classes:
        return
    stack = [root]
    while stack:
        node = stack.pop()
        if not node.children:
            continue
        new_children: list = []
        for child in node.children:
            if isinstance(child, _Node) and child.tag in _HIDDEN_INLINE_TAGS:
                cls_low = {c.lower() for c in child.classes()}
                if cls_low & hidden_classes:
                    continue
            if isinstance(child, str) and new_children and isinstance(new_children[-1], str):
                new_children[-1] += child
            else:
                new_children.append(child)
                if isinstance(child, _Node):
                    stack.append(child)
        node.children = new_children


def _parse_html_doc(raw: bytes) -> tuple[_Node, list[str], str, str]:
    if not isinstance(raw, bytes) or len(raw) > MAX_BODY_BYTES:
        raise MusicProviderError("CNHiFi 页面体积超过限制")
    text = raw.decode("utf-8", "replace")
    parser = _Document()
    parser.feed(text)
    parser.close()
    hidden_css = _extract_hidden_css_classes(parser.styles)
    if hidden_css:
        _prune_hidden_inline_nodes(parser.root, hidden_css)
    return parser.root, parser.scripts, text, parser.og_image


def _parse_html(raw: bytes) -> tuple[_Node, list[str], str]:
    root, scripts, text, _og = _parse_html_doc(raw)
    return root, scripts, text


_DSD_MULT_HZ: dict[int, int] = {
    64: 2_822_400,
    128: 5_644_800,
    256: 11_289_600,
    512: 22_579_200,
    1024: 45_158_400,
}
_DSD_TIER_RE = re.compile(r"(?<![A-Za-z0-9])DSD\s*[-_/]?\s*(64|128|256|512|1024)?(?![A-Za-z0-9])", re.I)
_DSD_FORMAT_RE = re.compile(r"(?<![A-Za-z0-9])(DSF|DFF|SACD)(?![A-Za-z0-9])", re.I)
_DSD_MHZ_RE = re.compile(r"(?<![0-9])(\d+(?:\.\d+)?)\s*MHz(?![A-Za-z0-9])", re.I)
_DSD_KHZ_RE = re.compile(
    r"(?<![0-9])(2822(?:\.4)?|5644(?:\.8)?|11289(?:\.6)?|22579(?:\.2)?)\s*k(?:hz)?(?![A-Za-z0-9])",
    re.I,
)
_PCM_BIT_DEPTH_RE = re.compile(r"(?<![0-9])(16|24|32)\s*[-_]?\s*bit(?![A-Za-z])", re.I)
_PCM_KHZ_STD_RE = re.compile(
    r"(?<![0-9])(44\.1|48|88\.2|96|176\.4|192|352\.8|384|705\.6|768)\s*k(?:hz)?(?![A-Za-z0-9])",
    re.I,
)
_PCM_KHZ_ANY_RE = re.compile(r"(?<![0-9])(\d+(?:\.\d+)?)\s*kHz(?![A-Za-z0-9])", re.I)
_PCM_COMPACT_BR_RE = re.compile(
    r"(?<![0-9])(?P<bits>16|24|32)\s*[/\-_·]\s*(?P<khz>44\.1|48|88\.2|96|176\.4|192|352\.8|384)(?:\s*k(?:hz)?)?(?![0-9])",
    re.I,
)
_PCM_COMPACT_RB_RE = re.compile(
    r"(?<![0-9])(?P<khz>44\.1|48|88\.2|96|176\.4|192|352\.8|384)\s*(?:k(?:hz)?)?\s*[/\-_·]\s*(?P<bits>16|24|32)(?:\s*bit)?(?![0-9])",
    re.I,
)
_PCM_DXD_RE = re.compile(r"(?<![A-Za-z0-9])DXD(?![A-Za-z0-9])", re.I)
_CODEC_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(FLAC|WAV|WAVE|APE|ALAC|AIFF|AIF|MQA|MP3|AAC|OGG|OPUS|M4A)(?![A-Za-z0-9])",
    re.I,
)
_CD_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(SHM-?CD|XRCD\d*|HQCD|K2HD|UHQCD|BLU-?SPEC|CD)(?![A-Za-z0-9])", re.I)


def _format_khz_badge(sample_rate_hz: int) -> str:
    khz = float(sample_rate_hz) / 1000.0
    if abs(khz - round(khz)) < 0.05:
        return f"{int(round(khz))}kHz"
    return f"{khz:.1f}kHz"


def _dsd_mult_from_hz(sample_rate_hz: int) -> int:
    if sample_rate_hz >= 44_000_000:
        return 1024
    if sample_rate_hz >= 22_000_000:
        return 512
    if sample_rate_hz >= 11_000_000:
        return 256
    if sample_rate_hz >= 5_000_000:
        return 128
    if sample_rate_hz >= 2_500_000:
        return 64
    return 0


def extract_cnhifi_audio_spec(title: str, subtitle: str = "") -> dict[str, Any]:
    """Extract normalized Hi-Res/DSD/CD spec metadata from a CNHiFi title and optional subtitle.

    Returns a dictionary containing:
    - ``spec_tier``: ``"dsd"`` | ``"hires_24bit"`` | ``"lossless_cd"``
    - ``spec_badge``: concise badge (e.g. ``"DSD128"``, ``"DSD64"``, ``"24bit/192kHz"``, ``"24bit/96kHz"``, ``"FLAC"``, ``"WAV"``)
    - ``sample_rate_hz``: integer sample rate in Hz
    - ``bit_depth``: integer bit depth (``1`` for DSD, ``24``/``32`` for Hi-Res PCM, ``16`` for CD)
    - ``is_dsd``: boolean indicating DSD/SACD material
    - ``codec``: normalized lowercase codec token (e.g. ``"dsd"``, ``"flac"``, ``"wav"``, ``""``)
    """
    t_clean = re.sub(r"\s+", " ", str(title or "")).strip()
    s_clean = re.sub(r"\s+", " ", str(subtitle or "")).strip()
    combined = f"{t_clean} {s_clean}".strip()

    # 1. Detect DSD / SACD / DSF / DFF and MHz rates
    dsd_mult = 0
    has_dsd_marker = False
    has_sacd_marker = False
    for m in _DSD_TIER_RE.finditer(combined):
        has_dsd_marker = True
        if m.group(1):
            dsd_mult = max(dsd_mult, int(m.group(1)))
    for m in _DSD_FORMAT_RE.finditer(combined):
        has_dsd_marker = True
        if m.group(1).upper() == "SACD":
            has_sacd_marker = True

    mhz_hz = 0
    for m in _DSD_MHZ_RE.finditer(combined):
        try:
            mhz = float(m.group(1))
        except ValueError:
            continue
        if 2.5 <= mhz <= 50.0:
            has_dsd_marker = True
            cand_mult = _dsd_mult_from_hz(int(round(mhz * 1_000_000.0)))
            if cand_mult:
                dsd_mult = max(dsd_mult, cand_mult)
                mhz_hz = max(mhz_hz, _DSD_MULT_HZ[cand_mult])
    for m in _DSD_KHZ_RE.finditer(combined):
        try:
            khz = float(m.group(1))
        except ValueError:
            continue
        has_dsd_marker = True
        cand_mult = _dsd_mult_from_hz(int(round(khz * 1000.0)))
        if cand_mult:
            dsd_mult = max(dsd_mult, cand_mult)
            mhz_hz = max(mhz_hz, _DSD_MULT_HZ[cand_mult])

    if has_dsd_marker:
        if dsd_mult in _DSD_MULT_HZ:
            hz = _DSD_MULT_HZ[dsd_mult]
            badge = f"DSD{dsd_mult}"
        elif mhz_hz > 0:
            inferred = _dsd_mult_from_hz(mhz_hz)
            hz = _DSD_MULT_HZ.get(inferred, mhz_hz)
            badge = f"DSD{inferred}" if inferred else "DSD"
        elif has_sacd_marker:
            hz = _DSD_MULT_HZ[64]
            badge = "DSD64"
        else:
            hz = _DSD_MULT_HZ[64]
            badge = "DSD"
        return {
            "spec_tier": "dsd",
            "spec_badge": badge,
            "sample_rate_hz": int(hz),
            "bit_depth": 1,
            "is_dsd": True,
            "codec": "dsd",
        }

    # 2. Detect PCM codec, bit depth, and sample rate
    codec = ""
    m_codec = _CODEC_TOKEN_RE.search(combined)
    if m_codec:
        raw_c = m_codec.group(1).lower()
        if raw_c == "wave":
            codec = "wav"
        elif raw_c == "aif":
            codec = "aiff"
        else:
            codec = raw_c

    bit_depth = 0
    sample_rate_hz = 0

    for m in _PCM_COMPACT_BR_RE.finditer(combined):
        bit_depth = max(bit_depth, int(m.group("bits")))
        sample_rate_hz = max(sample_rate_hz, int(round(float(m.group("khz")) * 1000.0)))
    for m in _PCM_COMPACT_RB_RE.finditer(combined):
        bit_depth = max(bit_depth, int(m.group("bits")))
        sample_rate_hz = max(sample_rate_hz, int(round(float(m.group("khz")) * 1000.0)))

    for m in _PCM_BIT_DEPTH_RE.finditer(combined):
        bit_depth = max(bit_depth, int(m.group(1)))

    for m in _PCM_KHZ_STD_RE.finditer(combined):
        sample_rate_hz = max(sample_rate_hz, int(round(float(m.group(1)) * 1000.0)))
    if sample_rate_hz <= 0:
        for m in _PCM_KHZ_ANY_RE.finditer(combined):
            try:
                val = float(m.group(1))
            except ValueError:
                continue
            if 8.0 <= val <= 768.0:
                sample_rate_hz = max(sample_rate_hz, int(round(val * 1000.0)))

    if _PCM_DXD_RE.search(combined):
        bit_depth = max(bit_depth, 24)
        sample_rate_hz = max(sample_rate_hz, 352_800)

    # 3. Classify Hi-Res 24bit+ vs CD Lossless
    if bit_depth >= 24 or sample_rate_hz >= 88_200:
        eff_bits = bit_depth if bit_depth >= 24 else 24
        eff_rate = sample_rate_hz if sample_rate_hz > 0 else 48_000
        if sample_rate_hz > 0:
            badge = f"{eff_bits}bit/{_format_khz_badge(eff_rate)}"
        elif codec:
            badge = f"{codec.upper()} {eff_bits}bit"
        else:
            badge = f"{eff_bits}bit"
        return {
            "spec_tier": "hires_24bit",
            "spec_badge": badge,
            "sample_rate_hz": int(eff_rate),
            "bit_depth": int(eff_bits),
            "is_dsd": False,
            "codec": codec,
        }

    eff_bits = bit_depth if bit_depth > 0 else 16
    eff_rate = sample_rate_hz if sample_rate_hz > 0 else 44_100
    if codec in ("flac", "wav", "ape", "alac", "aiff", "mqa", "mp3", "aac", "ogg", "opus", "m4a"):
        badge = codec.upper()
    elif _CD_TOKEN_RE.search(combined):
        badge = "CD"
    else:
        badge = "LOSSLESS"
    return {
        "spec_tier": "lossless_cd",
        "spec_badge": badge,
        "sample_rate_hz": int(eff_rate),
        "bit_depth": int(eff_bits),
        "is_dsd": False,
        "codec": codec,
    }


def cnhifi_item_audio_spec(item: Any) -> dict[str, Any]:
    """Non-breaking audio spec helper for any CNHiFi catalog card, showcase album, radio, detail, or dict."""
    if item is None:
        return extract_cnhifi_audio_spec("", "")
    if isinstance(item, str):
        return extract_cnhifi_audio_spec(item, "")

    is_map = isinstance(item, dict)
    get_val = (lambda k, d=None: item.get(k, d)) if is_map else (lambda k, d=None: getattr(item, k, d))

    title = str(get_val("title", "") or "").strip()
    sub_parts: list[str] = []
    for key in ("spec_badge", "encoding", "subtitle", "release_info", "description"):
        val = str(get_val(key, "") or "").strip()
        if val:
            sub_parts.append(val)
    formats = get_val("formats", ()) or ()
    if isinstance(formats, (list, tuple)):
        for fmt in formats:
            s_fmt = str(fmt or "").strip()
            if s_fmt:
                sub_parts.append(s_fmt)
    evidence = get_val("evidence", ()) or ()
    if isinstance(evidence, (list, tuple)):
        for ev in evidence:
            s_ev = str(ev or "").strip()
            if s_ev.startswith("cnhifi:spec:"):
                sub_parts.append(s_ev[len("cnhifi:spec:") :].strip())
    q = get_val("quality", None)
    if q is not None:
        q_lbl = str(getattr(q, "label", "") or "").strip()
        if q_lbl:
            sub_parts.append(q_lbl)

    spec = extract_cnhifi_audio_spec(title, " ".join(sub_parts))

    # Reconcile explicit structured fields when provided on item/quality (e.g. Showcase, Radio, Detail)
    raw_codec = str(get_val("codec", "") or (getattr(q, "codec", "") if q is not None else "") or "").strip().lower()
    raw_sr = int(get_val("sample_rate_hz", 0) or get_val("sample_rate", 0) or (getattr(q, "sample_rate", 0) if q is not None else 0) or 0)
    raw_bd = int(get_val("bit_depth", 0) or (getattr(q, "bit_depth", 0) if q is not None else 0) or 0)
    raw_dsd = get_val("is_dsd", None)

    if raw_dsd is True or raw_codec in ("dsd", "dsf", "dff", "sacd") or raw_sr >= 2_500_000:
        mult = _dsd_mult_from_hz(raw_sr) if raw_sr >= 2_500_000 else _dsd_mult_from_hz(int(spec["sample_rate_hz"]))
        hz = _DSD_MULT_HZ.get(mult, raw_sr or int(spec["sample_rate_hz"]) or _DSD_MULT_HZ[64])
        badge = f"DSD{mult}" if mult else (spec["spec_badge"] if spec["is_dsd"] else "DSD")
        return {
            "spec_tier": "dsd",
            "spec_badge": badge,
            "sample_rate_hz": int(hz),
            "bit_depth": 1,
            "is_dsd": True,
            "codec": "dsd",
        }

    if not spec["is_dsd"]:
        if raw_bd >= 24 or raw_sr >= 88_200:
            eff_bd = max(raw_bd, int(spec["bit_depth"]) if spec["spec_tier"] == "hires_24bit" else 0) or 24
            eff_sr = max(raw_sr, int(spec["sample_rate_hz"]) if spec["spec_tier"] == "hires_24bit" else 0) or 48_000
            spec["spec_tier"] = "hires_24bit"
            spec["bit_depth"] = int(eff_bd)
            spec["sample_rate_hz"] = int(eff_sr)
            spec["spec_badge"] = f"{eff_bd}bit/{_format_khz_badge(eff_sr)}"
        else:
            if raw_sr > 0 and spec["sample_rate_hz"] == 44_100:
                spec["sample_rate_hz"] = int(raw_sr)
            if raw_bd > 0 and spec["bit_depth"] == 16:
                spec["bit_depth"] = int(raw_bd)
        if raw_codec and not spec["codec"]:
            spec["codec"] = raw_codec
            if spec["spec_tier"] == "lossless_cd" and spec["spec_badge"] in ("LOSSLESS", "CD"):
                spec["spec_badge"] = raw_codec.upper()

    return spec


def cnhifi_item_spec_badge(item: Any) -> str:
    """Return a concise spec badge for any CNHiFi catalog card/item."""
    return str(cnhifi_item_audio_spec(item).get("spec_badge") or "LOSSLESS")


def parse_audio_spec(spec_text: str) -> AudioQuality | None:
    """Parse badge like 'WAV|48kHz/24bit' or 'FLAC|96kHz/24bit' or 'DSD64' into AudioQuality."""
    clean = re.sub(r"\s+", " ", str(spec_text or "")).strip()
    if not clean:
        return None
    m = _SPEC_RE.search(clean)
    if not m:
        return None
    raw_codec = m.group("codec").lower()
    codec = "dsd" if raw_codec.startswith("dsd") or raw_codec in ("dsf", "dff") else raw_codec
    rate = None
    if m.group("rate"):
        try:
            rate = int(round(float(m.group("rate")) * 1000))
        except ValueError:
            rate = None
    bits = None
    if m.group("bits"):
        try:
            bits = int(m.group("bits"))
        except ValueError:
            bits = None
    lossless = codec in ("wav", "flac", "dsd", "ape", "alac")
    return AudioQuality(
        codec=codec,
        container=codec,
        sample_rate=rate,
        bit_depth=bits,
        lossless=lossless,
        label=clean[:64],
        verified=False,
    )


def _netdisk_platform(url: str) -> tuple[str, str] | None:
    try:
        sp = urlsplit(str(url or "").strip())
    except ValueError:
        return None
    if sp.scheme not in ("http", "https") or not sp.hostname:
        return None
    host = sp.hostname.lower()
    if host in _NETDISK_HOST_MAP:
        return _NETDISK_HOST_MAP[host]
    if "lanzou" in host:
        return ("lanzou", "蓝奏云")
    if "ctfile" in host:
        return ("ctfile", "城通网盘")
    return None


def _platform_rank(platform: str, platform_order: tuple[str, ...] = DEFAULT_CNHIFI_PLATFORM_ORDER) -> int:
    key = str(platform or "").strip().lower()
    try:
        return platform_order.index(key)
    except ValueError:
        return len(platform_order)


def sort_cnhifi_mirrors(
    mirrors: Iterable[Any],
    *,
    platform_order: tuple[str, ...] = DEFAULT_CNHIFI_PLATFORM_ORDER,
) -> list[Any]:
    """Stably rank CNHiFi netdisk mirrors with Baidu Netdisk (#1) prioritized."""
    def _key(entry: Any) -> int:
        if isinstance(entry, dict):
            plat = str(entry.get("platform") or "")
        else:
            plat = str(getattr(entry, "platform", "") or "")
        return _platform_rank(plat, platform_order)

    return sorted(mirrors, key=_key)


def _abs_url(href: str, origin: str = PUBLIC_ORIGIN) -> str:
    raw = str(href or "").strip()
    if not raw or raw.startswith(("#", "javascript:", "mailto:")):
        return ""
    base = canonicalize_cnhires_url(origin) or PUBLIC_ORIGIN
    joined = urljoin(base.rstrip("/") + "/", raw)
    try:
        sp = urlsplit(joined)
        if sp.scheme in ("http", "https") and sp.hostname:
            return canonicalize_cnhires_url(joined)
    except ValueError:
        pass
    return ""


def _origin_from_url(url: str, fallback: str = PUBLIC_ORIGIN) -> str:
    raw = str(url or "").strip()
    if raw:
        try:
            sp = urlsplit(raw)
            host = (sp.hostname or "").lower()
            if sp.scheme.lower() in ("http", "https") and is_cnhifi_official_host(host):
                if host == "cnhifi.com":
                    host = "www.cnhifi.com"
                return f"https://{host}"
        except ValueError:
            pass
    return fallback


def extract_cnhires_item_id(url: str) -> str:
    """Canonicalize a CNHiFi / CNHiRes album URL (or ``./show/?id=...``) and extract its validated item id."""
    canon = canonicalize_cnhires_url(url)
    if not canon:
        return ""
    try:
        sp = urlsplit(canon)
    except ValueError:
        return ""
    host = (sp.hostname or "").lower()
    if not (is_cnhifi_official_host(host) or is_cnhifi_alias_host(host)):
        return ""
    ids = parse_qs(sp.query).get("id") or []
    item_id = ids[0].strip() if ids else ""
    return item_id if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item_id) else ""


def canonicalize_cnhifi_album_url(url: str, *, origin: str = PUBLIC_ORIGIN) -> str:
    """Canonicalize any official CNHiFi / CNHiRes album URL or relative ``./show/?id=...`` link.

    Accepts ``www.cnhifi.com``, ``cnhifi.com``, ``hr.cnhifi.net``, ``hires.cnhifi.net``,
    ``cnhifi.net``, ``www.cnhifi.net``, ``cnhires.com``, ``www.cnhires.com``, and relative
    ``./show/?id=...`` / ``/show/?id=...`` paths. Returns ``""`` for non-CNHiFi hosts or invalid IDs.
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    item_id = extract_cnhires_item_id(raw)
    if not item_id:
        return ""
    host = ""
    if "://" in raw:
        try:
            host = (urlsplit(raw).hostname or "").lower()
        except ValueError:
            host = ""
    elif not raw.startswith(("./", "/", "show/?", "show?")):
        try:
            host = (urlsplit("https://" + raw.lstrip("/")).hostname or "").lower()
        except ValueError:
            host = ""
    if host in ("www.cnhifi.com", "cnhifi.com"):
        target_origin = "https://www.cnhifi.com"
    elif host == "hr.cnhifi.net":
        target_origin = "https://hr.cnhifi.net"
    else:
        target_origin = _origin_from_url(origin, fallback=PUBLIC_ORIGIN)
    return f"{target_origin}/show/?id={item_id}"


def _detect_vip_download_gate(root: _Node, raw_text: str) -> bool:
    """Detect whether the detail page gates Baidu/netdisk download links or extraction codes behind VIP login."""
    if any(marker in raw_text for marker in _VIP_GATE_MARKERS):
        return True
    if _VIP_MASKED_PWD_RE.search(raw_text):
        return True
    for node in root.nodes():
        cls = {c.lower() for c in node.classes()}
        if "login-required" in cls or "downshow" in cls:
            return True
        if "download_btn" in cls or "download" in cls:
            txt = node.text(limit=240)
            if any(marker in txt for marker in _VIP_GATE_MARKERS):
                return True
            anchors = [a for a in node.nodes() if a.tag == "a"]
            if anchors and all("/user/" in a.attrs.get("href", "").lower() for a in anchors):
                return True
    return False


def _parse_duration_sec(text: str) -> tuple[int, str]:
    """Extract (duration_sec, remaining_text) from a track line containing MM:SS or H:MM:SS."""
    m = _DURATION_RE.search(text)
    if not m:
        return 0, text
    p1, p2, p3 = m.group(1), m.group(2), m.group(3)
    if p3 is not None:
        sec = int(p1) * 3600 + int(p2) * 60 + int(p3)
    else:
        sec = int(p1) * 60 + int(p2)
    cleaned = (text[: m.start()] + " " + text[m.end() :]).strip()
    cleaned = re.sub(r"[\s\-–—]+$", "", cleaned).strip()
    return sec, cleaned


def _clean_track_candidate(raw_title: str, *, default_index: int) -> dict[str, object] | None:
    line = re.sub(r"\s+", " ", html.unescape(str(raw_title or ""))).strip()
    if not line or len(line) < 2 or len(line) > 220:
        return None
    if _TRACK_NOISE_RE.search(line):
        return None
    idx = default_index
    title = line
    m_line = _TRACK_LINE_RE.match(line)
    if m_line:
        idx = int(m_line.group(1))
        title = m_line.group(2).strip()
    spec = ""
    m_spec = _SPEC_RE.search(title)
    if m_spec:
        spec = m_spec.group(0).strip()
    duration_sec, title = _parse_duration_sec(title)
    title = re.sub(r"\s+", " ", title).strip(" -–—·|")
    if not title or len(title) < 1 or _TRACK_NOISE_RE.search(title):
        return None
    return {
        "index": max(1, int(idx)),
        "title": title[:180],
        "duration_sec": max(0, int(duration_sec)),
        "spec": spec[:48],
    }


def _extract_tracks_from_root(root: _Node, raw_text: str) -> list[dict[str, object]]:
    """Extract album tracklist from <table>, <li>, or numbered lines in detail HTML."""
    tracks: list[dict[str, object]] = []
    seen_titles: set[str] = set()

    def _add(entry: dict[str, object] | None) -> None:
        if entry is None:
            return
        key = str(entry["title"]).lower()
        if key in seen_titles:
            return
        seen_titles.add(key)
        tracks.append(entry)

    # 1. Table rows (<tr> with <td> cells)
    for node in root.nodes():
        if node.tag != "table":
            continue
        row_tracks: list[dict[str, object]] = []
        for tr in node.nodes():
            if tr.tag != "tr":
                continue
            cells = [c.text(limit=180) for c in tr.children if isinstance(c, _Node) and c.tag in ("td", "th")]
            cells = [c for c in cells if c]
            if len(cells) < 2:
                continue
            joined = " ".join(cells)
            if _TRACK_NOISE_RE.search(joined):
                continue
            first = cells[0].strip().rstrip(".、:")
            if first.isdigit() and 1 <= int(first) <= 200:
                idx = int(first)
                title_part = cells[1]
                rest = " ".join(cells[2:])
                dur, _ = _parse_duration_sec(rest or title_part)
                if dur == 0:
                    dur, title_part = _parse_duration_sec(title_part)
                spec_m = _SPEC_RE.search(rest or title_part)
                entry = _clean_track_candidate(title_part, default_index=idx)
                if entry is not None:
                    if dur and not entry["duration_sec"]:
                        entry["duration_sec"] = dur
                    if spec_m and not entry["spec"]:
                        entry["spec"] = spec_m.group(0).strip()[:48]
                    row_tracks.append(entry)
        if row_tracks:
            for e in row_tracks:
                _add(e)
            if tracks:
                return tracks[:200]

    # 2. List items (<li> inside <ul> / <ol>)
    _NAV_CLASS_HINTS = ("nav", "menu", "header", "footer", "download", "btn", "breadcrumb", "pager", "page")
    _TRACK_CLASS_HINTS = ("track", "song", "qumu", "music", "playlist", "miaoshu", "detail", "content", "list")
    for list_node in root.nodes():
        if list_node.tag not in ("ul", "ol"):
            continue
        cls_id = (list_node.attrs.get("class", "") + " " + list_node.attrs.get("id", "")).lower()
        if any(h in cls_id for h in _NAV_CLASS_HINTS):
            continue
        has_track_hint = any(h in cls_id for h in _TRACK_CLASS_HINTS) or list_node.tag == "ol"
        li_items = [c for c in list_node.children if isinstance(c, _Node) and c.tag == "li"]
        if not li_items:
            continue
        numbered_hits = 0
        parsed_li: list[dict[str, object]] = []
        for pos, li in enumerate(li_items, start=1):
            # Skip nav links pointing to site pages
            anchors = [a for a in li.nodes() if a.tag == "a"]
            if anchors and any("/show/" in a.attrs.get("href", "") or "/user/" in a.attrs.get("href", "") for a in anchors):
                continue
            txt = li.text(limit=220)
            if not txt or _TRACK_NOISE_RE.search(txt):
                continue
            is_numbered = _TRACK_LINE_RE.match(txt) is not None
            if is_numbered:
                numbered_hits += 1
            if is_numbered or has_track_hint:
                entry = _clean_track_candidate(txt, default_index=pos)
                if entry is not None:
                    parsed_li.append(entry)
        if parsed_li and (numbered_hits >= 1 or (has_track_hint and len(parsed_li) >= 2)):
            for e in parsed_li:
                _add(e)
            if tracks:
                return tracks[:200]

    # 3. Numbered lines extracted from the sanitized DOM tree (hidden watermarks already dropped, entities unescaped)
    buf_parts: list[str] = []
    stack: list[object] = list(reversed(root.children))
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            buf_parts.append(cur)
        elif isinstance(cur, _Node):
            if cur.tag == "br":
                buf_parts.append("\n")
            elif cur.tag in _BLOCK_BREAK_TAGS:
                buf_parts.append("\n")
                stack.append("\n")
                stack.extend(reversed(cur.children))
            else:
                stack.extend(reversed(cur.children))
    text_blocks: list[str] = []
    for line in "".join(buf_parts).splitlines():
        s = re.sub(r"\s+", " ", html.unescape(line)).strip()
        if s and _TRACK_LINE_RE.match(s):
            text_blocks.append(s)
    if text_blocks:
        for pos, line in enumerate(text_blocks, start=1):
            _add(_clean_track_candidate(line, default_index=pos))
    return tracks[:200]


def extract_tracklist_from_html(raw: bytes | str) -> list[dict[str, object]]:
    """Public helper to extract tracklist entries from detail HTML."""
    raw_bytes = raw.encode("utf-8", "replace") if isinstance(raw, str) else raw
    root, _scripts, raw_text = _parse_html(raw_bytes)
    return _extract_tracks_from_root(root, raw_text)


def extract_detail_metadata(
    raw: bytes | str,
    item: CatalogItem | None = None,
    *,
    origin: str = PUBLIC_ORIGIN,
) -> dict[str, object]:
    """Extract structured album metadata, tracklist, audition stream, and Baidu-first netdisk mirrors."""
    raw_bytes = raw.encode("utf-8", "replace") if isinstance(raw, str) else raw
    canon_origin = canonicalize_cnhires_url(origin) or PUBLIC_ORIGIN
    safety = inspect_response_safety(raw_bytes, endpoint="show")
    if safety in ("rate_limit", "captcha"):
        raise CnhifiAccountError("检测到 CNHiFi 风控或安全验证，已暂停获取详情。", code=safety)
    if safety == "logged_out":
        lo_title = getattr(item, "title", "") if item is not None else ""
        lo_spec = item.formats[0] if item is not None and getattr(item, "formats", ()) else ""
        return {
            "safety": "logged_out",
            "title": lo_title,
            "artist": (item.creators[0] if item is not None and getattr(item, "creators", ()) else ""),
            "cover_url": getattr(item, "artwork_url", "") if item is not None else "",
            "source_url": canonicalize_cnhires_url(getattr(item, "source_url", "")) if item is not None else "",
            "spec_badge": lo_spec,
            "audio_spec": extract_cnhifi_audio_spec(lo_title, lo_spec),
            "quality": None,
            "release_info": "",
            "description": "",
            "tracks": [],
            "audition_url": "",
            "unzip_password": "",
            "mirrors": [],
            "vip_required": True,
            "vip_note": CNHIFI_VIP_NOTE,
        }

    root, scripts, raw_text, og_image = _parse_html_doc(raw_bytes)
    name_node = next((n for n in root.nodes() if "details_name" in n.classes()), None)
    spec_node = next((n for n in root.nodes() if "biaoshi" in n.classes()), None)
    from_node = next((n for n in root.nodes() if "from" in n.classes()), None)
    desc_node = next((n for n in root.nodes() if "details_miaoshu" in n.classes()), None)
    copy_node = next((n for n in root.nodes() if n.tag == "input" and n.attrs.get("id") == "copy"), None)

    album_title = (
        name_node.text(limit=240)
        if name_node is not None
        else (getattr(item, "title", "") if item is not None else "")
    )
    artist = (
        from_node.text(limit=128)
        if from_node is not None
        else (item.creators[0] if item is not None and getattr(item, "creators", ()) else "")
    )
    spec = (
        spec_node.text(limit=64)
        if spec_node is not None
        else (item.formats[0] if item is not None and getattr(item, "formats", ()) else "")
    )
    quality = parse_audio_spec(spec)

    _cover_node, detail_cover = _extract_best_cover_url(root, canon_origin, og_image=og_image)
    fallback_cover = getattr(item, "artwork_url", "") if item is not None else ""
    if detail_cover:
        cover_url = detail_cover
    elif fallback_cover and not _is_cnhifi_badge_image(fallback_cover):
        cover_url = fallback_cover
    else:
        cover_url = ""

    description = desc_node.text(limit=1200) if desc_node is not None else ""
    m_rel = _RELEASE_RE.search(raw_text)
    release_info = re.sub(r"\s+", " ", m_rel.group(1)).strip() if m_rel else ""
    if not release_info:
        rel_parts: list[str] = []
        for n in root.nodes():
            if "xx2_item" in n.classes():
                txt = n.text(limit=96)
                for key in ("发布:", "发布：", "公司:", "公司：", "发行:"):
                    if key in txt:
                        val_part = txt.split(key, 1)[1].strip()
                        if val_part:
                            rel_parts.append(txt)
                        break
        if rel_parts:
            release_info = " · ".join(rel_parts[:2])[:128]

    unzip_pwd = copy_node.attrs.get("value", "").strip()[:64] if copy_node is not None else ""
    if not unzip_pwd:
        m_unzip = _UNZIP_RE.search(raw_text)
        if m_unzip:
            unzip_pwd = m_unzip.group(1).strip()
    if not unzip_pwd:
        for script_body in scripts:
            m_unzip = _UNZIP_RE.search(script_body)
            if m_unzip:
                unzip_pwd = m_unzip.group(1).strip()
                break

    vip_gated = _detect_vip_download_gate(root, raw_text)
    mirrors: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    from ..engines.netdisk import pwd_from_query, text_pwd, text_unpack_pwd

    if not unzip_pwd:
        for script_body in scripts:
            cand_uz = text_unpack_pwd(script_body)
            if cand_uz:
                unzip_pwd = cand_uz
                break

    for node in root.nodes():
        if node.tag != "a":
            continue
        href = _abs_url(node.attrs.get("href", ""), canon_origin)
        if not href or href in seen_urls:
            continue
        nd = _netdisk_platform(href)
        if nd is None:
            continue
        seen_urls.add(href)
        plat, plat_label = nd
        anchor_txt = node.text(limit=120)
        pwd = pwd_from_query(href) or text_pwd(anchor_txt)
        mirror_vip_req = bool(vip_gated and not pwd)
        note_parts = [f"提取码 {pwd}" if pwd else (CNHIFI_VIP_NOTE if mirror_vip_req else "需核实是否免密")]
        if unzip_pwd:
            note_parts.append(f"默认解压密码 {unzip_pwd}")
        mirrors.append(
            {
                "platform": plat,
                "platform_label": plat_label,
                "url": href,
                "access_code": pwd,
                "unzip_password": unzip_pwd,
                "note": " · ".join(note_parts),
                "vip_required": mirror_vip_req,
            }
        )

    # Also scan complete accumulated <script> blocks for JS-embedded netdisk URLs/passwords
    for script_body in scripts:
        for m_su in _SCRIPT_URL_RE.finditer(script_body):
            href = _abs_url(m_su.group(0).rstrip(".,;"), canon_origin)
            if not href or href in seen_urls:
                continue
            nd = _netdisk_platform(href)
            if nd is None:
                continue
            seen_urls.add(href)
            plat, plat_label = nd
            ctx_slice = script_body[max(0, m_su.start() - 60) : min(len(script_body), m_su.end() + 120)]
            pwd = pwd_from_query(href) or text_pwd(ctx_slice)
            mirror_vip_req = bool(vip_gated and not pwd)
            note_parts = [f"提取码 {pwd}" if pwd else (CNHIFI_VIP_NOTE if mirror_vip_req else "需核实是否免密")]
            if unzip_pwd:
                note_parts.append(f"默认解压密码 {unzip_pwd}")
            mirrors.append(
                {
                    "platform": plat,
                    "platform_label": plat_label,
                    "url": href,
                    "access_code": pwd,
                    "unzip_password": unzip_pwd,
                    "note": " · ".join(note_parts),
                    "vip_required": mirror_vip_req,
                }
            )

    mirrors = sort_cnhifi_mirrors(mirrors)
    vip_required = bool(vip_gated and (not mirrors or any(m.get("vip_required") for m in mirrors)))

    audition_url = ""
    for script_body in scripts:
        m_url = _APLAYER_URL_RE.search(script_body)
        if m_url:
            cand = _abs_url(m_url.group(2), canon_origin)
            if cand:
                audition_url = cand
                break

    tracks = _extract_tracks_from_root(root, raw_text)
    source_url = canonicalize_cnhires_url(getattr(item, "source_url", "")) if item is not None else ""
    if not source_url and item is not None and getattr(item, "item_id", ""):
        source_url = f"{canon_origin}/show/?id={item.item_id}"

    return {
        "safety": None,
        "title": album_title,
        "artist": artist,
        "cover_url": cover_url,
        "source_url": source_url,
        "spec_badge": spec,
        "audio_spec": extract_cnhifi_audio_spec(album_title, spec),
        "quality": quality,
        "release_info": release_info,
        "description": description,
        "tracks": tracks,
        "audition_url": audition_url,
        "unzip_password": unzip_pwd,
        "mirrors": mirrors,
        "vip_required": vip_required,
        "vip_note": CNHIFI_VIP_NOTE if vip_required else "",
    }


_BADGE_ALT_WORDS = frozenset((
    "hi-res",
    "hires",
    "hi res",
    "hi-res audio",
    "hr",
    "vip",
    "svip",
    "专享",
    "免费",
    "logo",
    "icon",
    "badge",
))
_BADGE_ALT_RE = re.compile(r"^hi[-_\s]?res(\s*audio)?$", re.I)
_BADGE_ATTR_HINTS = (
    "badge",
    "icon",
    "logo",
    "vip",
    "qrcode",
    "avatar",
    "emoji",
    "hr-icon",
    "hires-tag",
)
_BADGE_STEMS = frozenset((
    "hr",
    "hires",
    "hi-res",
    "hi_res",
    "vip",
    "svip",
    "logo",
    "icon",
    "qrcode",
    "avatar",
    "loading",
    "lazy",
    "placeholder",
    "default",
    "blank",
    "spacer",
    "badge",
))
_BADGE_STEM_COMPOUND_RE = re.compile(r"^(?:hi[-_]?res|hr|vip|svip)[-_]?(?:icon|badge|tag|logo)$", re.I)
_BADGE_PATH_HINTS = ("/logo", "/icon", "/qrcode", "/avatar", "/loading")
_PSEUDO_TITLES = frozenset((
    "hi-res",
    "hires",
    "hi res",
    "hr",
    "vip",
    "svip",
    "专享",
    "免费",
    "立即下载",
    "查看详情",
    "cover",
    "封面",
))
_COVER_LAZY_ATTRS = (
    "data-original",
    "data-src",
    "data-lazy-src",
    "lay-src",
    "data-url",
    "data-echo",
    "data-img",
    "data-cover",
    "data-bg",
    "src",
    "srcset",
)
_COVER_CONTAINER_HINTS = (
    "details_img",
    "zhuanji_img",
    "cover",
    "album",
    "pic",
    "thumb",
    "fengmian",
    "tuijian_item",
)
_LIST_WRAPPER_HINTS = ("list", "grid", "row", "container", "wrapper", "content", "main", "page", "wrap")
_BG_URL_RE = re.compile(r"""background(?:-image)?\s*:\s*[^;]*?url\(\s*['"]?([^'")\s]+)['"]?\s*\)""", re.I)
_DIM_NUM_RE = re.compile(r"^\s*(\d{1,4})(?:\s*px)?\s*$", re.I)
_SRCSET_WIDTH_RE = re.compile(r"^(\d+)w$", re.I)
_SRCSET_DENSITY_RE = re.compile(r"^(\d+(?:\.\d+)?)x$", re.I)
_TITLE_CLASS_PRIORITY = ("zhuanji_title", "album_title", "details_name", "title", "name")
_ARTIST_CLASS_PRIORITY = ("zhuanji_zz", "artist", "singer", "author", "from", "zz")
_SPEC_CLASS_PRIORITY = ("bm", "inbm", "biaoshi", "spec")


def _is_cnhifi_badge_image(url: str, img_node: _Node | None = None) -> bool:
    """Detect tiny HR/VIP/logo badge icons without false-positiving on ``hires.*`` hostnames."""
    if img_node is not None:
        alt = re.sub(r"\s+", " ", str(img_node.attrs.get("alt", "") or "")).strip().casefold()
        if alt and (alt in _BADGE_ALT_WORDS or _BADGE_ALT_RE.match(alt)):
            return True
        cls_id = (str(img_node.attrs.get("class", "") or "") + " " + str(img_node.attrs.get("id", "") or "")).lower()
        if any(h in cls_id for h in _BADGE_ATTR_HINTS):
            return True
        for dim_attr in ("width", "height"):
            dim_m = _DIM_NUM_RE.match(str(img_node.attrs.get(dim_attr, "") or ""))
            if dim_m:
                val = int(dim_m.group(1))
                if 1 <= val <= 79:
                    return True

    raw_url = str(url or "").strip()
    if raw_url:
        try:
            path_low = (urlsplit(raw_url).path or "").lower()
        except ValueError:
            path_low = ""
        if path_low:
            if any(h in path_low for h in _BADGE_PATH_HINTS):
                return True
            filename = path_low.rsplit("/", 1)[-1]
            stem = filename.rsplit(".", 1)[0] if "." in filename else filename
            if stem in _BADGE_STEMS or _BADGE_STEM_COMPOUND_RE.match(stem):
                return True
    return False


def _pick_srcset_url(raw: str) -> str:
    """Pick the highest-width (or first) candidate URL from an HTML srcset attribute."""
    best_url = ""
    best_rank = (-1, -1.0)
    for part in str(raw or "").split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        cand_url = tokens[0].strip()
        if not cand_url or cand_url.lower().startswith("data:"):
            continue
        rank = (0, 0.0)
        if len(tokens) >= 2:
            desc = tokens[1].strip()
            mw = _SRCSET_WIDTH_RE.match(desc)
            if mw:
                rank = (2, float(int(mw.group(1))))
            else:
                mx = _SRCSET_DENSITY_RE.match(desc)
                if mx:
                    rank = (1, float(mx.group(1)))
        if not best_url or rank > best_rank:
            best_url = cand_url
            best_rank = rank
    return best_url


def _node_in_cover_container(node: _Node, stop_at: _Node | None = None) -> bool:
    cur: _Node | None = node
    for _ in range(7):
        if cur is None:
            break
        cls_id = (cur.attrs.get("class", "") + " " + cur.attrs.get("id", "")).lower()
        if any(h in cls_id for h in _COVER_CONTAINER_HINTS):
            return True
        if cur is stop_at:
            break
        cur = cur.parent
    return False


def _score_cover_url(url: str, node: _Node | None, scope: _Node, *, is_og: bool = False, is_lazy: bool = False) -> int:
    score = 35 if is_og else 10
    if is_lazy:
        score += 5
    if node is not None and _node_in_cover_container(node, scope):
        score += 50
    try:
        sp = urlsplit(url)
        host_low = (sp.hostname or "").lower()
        path_low = (sp.path or "").lower()
    except ValueError:
        host_low = ""
        path_low = ""
    if (
        any(h in host_low for h in ("myqcloud.com", "aliyuncs.com", "qiniucdn", "cos."))
        or any(p in path_low for p in ("/upload", "/cover", "/pic"))
        or path_low.endswith(".webp")
    ):
        score += 40
    return score


def _extract_best_cover_url(scope: _Node, origin: str, *, og_image: str = "") -> tuple[_Node | None, str]:
    """Select the highest-scoring non-badge album cover inside ``scope``."""
    best: tuple[int, int, _Node | None, str] | None = None
    order = 0

    def _consider(raw_val: str, img_node: _Node | None, ctx_node: _Node | None, *, is_og: bool = False, is_lazy: bool = False) -> None:
        nonlocal best, order
        cand = str(raw_val or "").strip()
        if not cand or cand.lower().startswith("data:"):
            return
        resolved = _abs_url(cand, origin)
        if not resolved or _is_cnhifi_badge_image(resolved, img_node):
            return
        sc = _score_cover_url(resolved, ctx_node, scope, is_og=is_og, is_lazy=is_lazy)
        order += 1
        key = (sc, -order)
        if best is None or key > (best[0], best[1]):
            best = (sc, -order, img_node, resolved)

    for n in scope.nodes():
        if n.tag == "img":
            for attr in _COVER_LAZY_ATTRS:
                raw = str(n.attrs.get(attr, "") or "").strip()
                if not raw:
                    continue
                if attr == "srcset":
                    raw = _pick_srcset_url(raw)
                _consider(raw, n, n, is_lazy=(attr not in ("src", "srcset")))
        style_val = str(n.attrs.get("style", "") or "")
        if style_val and "url(" in style_val.lower():
            for m_bg in _BG_URL_RE.finditer(style_val):
                _consider(m_bg.group(1), None, n, is_lazy=True)
        for bg_attr in ("data-bg", "data-background"):
            if n.tag == "img" and bg_attr == "data-bg":
                continue
            bg_val = str(n.attrs.get(bg_attr, "") or "").strip()
            if bg_val:
                _consider(bg_val, None, n, is_lazy=True)

    if og_image:
        _consider(og_image, None, None, is_og=True)

    if best is None:
        return None, ""
    return best[2], best[3]


def _extract_img_cover(node: _Node, origin: str) -> tuple[_Node | None, str]:
    """Find best album cover inside a card node (delegates to ``_extract_best_cover_url``)."""
    return _extract_best_cover_url(node, origin)


def _is_pseudo_title(text: str) -> bool:
    clean = re.sub(r"\s+", " ", str(text or "")).strip(" -–—·|[]【】()")
    if not clean:
        return True
    low = clean.casefold()
    return low in _PSEUDO_TITLES or _BADGE_ALT_RE.match(low) is not None


def _anchor_item_id(node: _Node, canon_origin: str) -> str:
    if node.tag != "a":
        return ""
    classes = node.classes()
    href = node.attrs.get("href", "").strip()
    href_low = href.lower()
    if "tuijian_item" not in classes and "/show/" not in href_low and "show/?" not in href_low:
        return ""
    abs_href = _abs_url(href, canon_origin)
    parsed = urlsplit(abs_href or href)
    item_ids = parse_qs(parsed.query).get("id") or []
    item_id = item_ids[0].strip() if item_ids else ""
    if not item_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item_id):
        return ""
    return item_id


def _subtree_has_other_id(node: _Node, target_id: str, anchor_ids: dict[int, str]) -> bool:
    for desc in node.nodes():
        aid = anchor_ids.get(id(desc))
        if aid and aid != target_id:
            return True
    return False


def _is_list_wrapper(node: _Node) -> bool:
    if node.tag in ("ul", "ol", "table", "tbody", "thead", "section", "main", "nav", "header", "footer", "body", "html", "root"):
        return True
    tokens = set(re.split(r"[\s_-]+", (node.attrs.get("class", "") + " " + node.attrs.get("id", "")).lower()))
    return bool(tokens & set(_LIST_WRAPPER_HINTS))


def _resolve_single_anchor_card(anchor: _Node, item_id: str, anchor_ids: dict[int, str]) -> _Node:
    """Climb from one item anchor to its enclosing single-album card container."""
    card = anchor
    hops = 0
    while card.parent is not None and hops < 4:
        parent = card.parent
        if parent.tag in ("root", "body", "html"):
            break
        if _subtree_has_other_id(parent, item_id, anchor_ids):
            break
        if _is_list_wrapper(parent):
            break
        card = parent
        hops += 1
    return card


def _score_card_richness(card: _Node, origin: str) -> tuple[int, int]:
    """Prefer rich cover cards (tuijian_item / cover + artist + title) over text-only ranking rows."""
    score = 0
    if "tuijian_item" in card.classes():
        score += 100
    for n in card.nodes():
        cls = n.classes()
        if "tuijian_item" in cls:
            score += 60
        if "zhuanji_title" in cls:
            score += 40
        if "zhuanji_zz" in cls:
            score += 30
        if "bm" in cls:
            score += 15
    _img, cov = _extract_best_cover_url(card, origin)
    if cov:
        score += 80
    return (score, 1 if cov else 0)


def _resolve_card_node(anchors: list[_Node], item_id: str, anchor_ids: dict[int, str], *, origin: str = PUBLIC_ORIGIN) -> _Node:
    """Climb from the item's anchor(s) to the richest enclosing single-album card container."""
    if len(anchors) == 1:
        return _resolve_single_anchor_card(anchors[0], item_id, anchor_ids)

    # First check whether sibling anchors actually belong to the same enclosing card (e.g. cover <a> + title <a>).
    ancestors: list[_Node] = []
    cur: _Node | None = anchors[0]
    while cur is not None:
        ancestors.append(cur)
        cur = cur.parent
    anc_set = {id(a): idx for idx, a in enumerate(ancestors)}
    best_idx = 0
    for other in anchors[1:]:
        cur = other
        while cur is not None and id(cur) not in anc_set:
            cur = cur.parent
        if cur is None:
            continue
        cand_idx = anc_set[id(cur)]
        if cand_idx > best_idx and cur.tag not in ("root", "body", "html"):
            if not _subtree_has_other_id(cur, item_id, anchor_ids):
                best_idx = cand_idx
    if best_idx > 0:
        return _resolve_single_anchor_card(ancestors[best_idx], item_id, anchor_ids)

    # Anchors live in separate page sections (e.g. top-10 text list + tuijian_item cover grid): pick the richest!
    candidates = [_resolve_single_anchor_card(a, item_id, anchor_ids) for a in anchors]
    return max(candidates, key=lambda c: _score_card_richness(c, origin))


def _extract_card_title(card_node: _Node, card_anchors: list[_Node], cover_img: _Node | None) -> str:
    exclude = frozenset(("vipzs", "newlistxuh", "inbm"))
    for cls_name in _TITLE_CLASS_PRIORITY:
        for n in card_node.nodes():
            if cls_name in n.classes():
                cand = n.text(limit=240, exclude_classes=exclude)
                if not _is_pseudo_title(cand):
                    return cand
    for htag in ("h1", "h2", "h3", "h4", "h5"):
        for n in card_node.nodes():
            if n.tag == htag:
                cand = n.text(limit=240, exclude_classes=exclude)
                if not _is_pseudo_title(cand):
                    return cand
    for a in card_anchors:
        cand_attr = re.sub(r"\s+", " ", a.attrs.get("title", "")).strip()[:240]
        if not _is_pseudo_title(cand_attr):
            return cand_attr
    for a in card_anchors:
        cand_txt = a.text(limit=240, exclude_classes=frozenset(("vipzs", "img-badge", "bm", "inbm", "newlistxuh")))
        if not _is_pseudo_title(cand_txt):
            return cand_txt
    if cover_img is not None and not _is_cnhifi_badge_image("", cover_img):
        alt = re.sub(r"\s+", " ", cover_img.attrs.get("alt", "")).strip()[:240]
        if not _is_pseudo_title(alt):
            return alt
    for n in card_node.nodes():
        if n.tag == "img" and not _is_cnhifi_badge_image("", n):
            alt = re.sub(r"\s+", " ", n.attrs.get("alt", "")).strip()[:240]
            if not _is_pseudo_title(alt):
                return alt
    fallback = card_node.text(limit=200, exclude_classes=frozenset(("vipzs", "img-badge", "bm", "inbm", "newlistxuh")))
    return "" if _is_pseudo_title(fallback) else fallback


def parse_search_html(raw: bytes, *, query: str = "", origin: str = PUBLIC_ORIGIN) -> list[CatalogItem]:
    """Extract CNHiFi search/browse album cards from public or authenticated HTML."""
    canon_origin = canonicalize_cnhires_url(origin) or PUBLIC_ORIGIN
    safety = inspect_response_safety(raw, endpoint="search")
    if safety in ("rate_limit", "captcha"):
        raise CnhifiAccountError("检测到 CNHiFi 风控或安全验证，已暂停检索。", code=safety)
    if safety == "logged_out":
        raise CnhifiAccountError("CNHiFi 登录会话已失效，请重新登录后再检索。", code="logged_out")

    root, _scripts, _text = _parse_html(raw)
    groups: dict[str, list[_Node]] = {}
    anchor_ids: dict[int, str] = {}
    for node in root.nodes():
        item_id = _anchor_item_id(node, canon_origin)
        if not item_id:
            continue
        anchor_ids[id(node)] = item_id
        groups.setdefault(item_id, []).append(node)

    items: list[CatalogItem] = []
    for item_id, anchors in groups.items():
        card_node = _resolve_card_node(anchors, item_id, anchor_ids, origin=canon_origin)
        card_anchors = [n for n in card_node.nodes() if anchor_ids.get(id(n)) == item_id] or [anchors[0]]

        img_node, cover_url = _extract_best_cover_url(card_node, canon_origin)
        title = _extract_card_title(card_node, card_anchors, img_node)
        if not title:
            continue

        artist = ""
        for cls_name in _ARTIST_CLASS_PRIORITY:
            artist_node = next((n for n in card_node.nodes() if cls_name in n.classes()), None)
            if artist_node is not None:
                artist = artist_node.text(limit=128)
                if artist:
                    break
        if not artist and " - " in title:
            left, right = title.split(" - ", 1)
            if left.strip() and right.strip() and len(left.strip()) <= 64:
                artist = left.strip()
                title = right.strip()

        spec = ""
        for cls_name in _SPEC_CLASS_PRIORITY:
            spec_node = next((n for n in card_node.nodes() if cls_name in n.classes()), None)
            if spec_node is not None:
                spec = spec_node.text(limit=64)
                if spec:
                    break
        if not spec:
            m_spec = _SPEC_RE.search(card_node.text(limit=512))
            if m_spec:
                spec = m_spec.group(0).strip()[:64]

        vip_node = next((n for n in card_node.nodes() if "vipzs" in n.classes()), None)
        free_node = next((n for n in card_node.nodes() if "img-badge" in n.classes()), None)
        is_free = free_node is not None and "免费" in free_node.text(limit=20)
        if not is_free and vip_node is not None:
            tier_label = "VIP 会员专享"
        else:
            tier_label = "免费资源" if is_free else "VIP 会员专享"
        show_url = _abs_url(f"/show/?id={item_id}", canon_origin)

        tier = "free" if is_free else "vip"
        parsed_spec = extract_cnhifi_audio_spec(title, spec)
        desc_parts = [p for p in (spec, tier_label, "百度网盘 Hi-Res 原盘下载") if p]
        evidence = ["cnhifi:vip_catalog", f"cnhifi:tier:{tier}", f"cnhifi:spec_tier:{parsed_spec['spec_tier']}"]
        if spec:
            evidence.append(f"cnhifi:spec:{spec}")

        items.append(
            CatalogItem(
                provider_id="cnhifi_music",
                item_id=item_id,
                kind="music",
                title=title,
                creators=(artist,) if artist else (),
                source_url=show_url,
                description=" · ".join(desc_parts),
                artwork_url=cover_url,
                formats=(spec,) if spec else (),
                evidence=tuple(evidence),
            )
        )
        if len(items) >= MAX_ITEMS:
            break
    return items


def parse_detail_html(raw: bytes, item: CatalogItem, *, origin: str = PUBLIC_ORIGIN) -> tuple[DownloadOption, ...]:
    """Parse /show/?id=... into Baidu-first netdisk Hi-Res options and APlayer preview streams."""
    safety = inspect_response_safety(raw, endpoint="show")
    if safety in ("rate_limit", "captcha"):
        raise CnhifiAccountError("检测到 CNHiFi 风控或安全验证，已暂停获取详情。", code=safety)
    if safety == "logged_out":
        return (
            DownloadOption(
                provider_id=item.provider_id,
                item_id=item.item_id,
                option_id="needs-auth",
                title=item.title,
                availability="needs_auth",
                source_url=item.source_url,
                evidence=("cnhifi:vip_required", "netdisk_platform:baidu"),
                note=CNHIFI_VIP_NOTE,
                recording_id=item.item_id,
            ),
        )

    root, scripts, raw_text = _parse_html(raw)
    name_node = next((n for n in root.nodes() if "details_name" in n.classes()), None)
    spec_node = next((n for n in root.nodes() if "biaoshi" in n.classes()), None)
    copy_node = next((n for n in root.nodes() if n.tag == "input" and n.attrs.get("id") == "copy"), None)

    album_title = name_node.text(limit=240) if name_node is not None else item.title
    spec = spec_node.text(limit=64) if spec_node is not None else (item.formats[0] if item.formats else "")
    quality = parse_audio_spec(spec)
    unzip_pwd = copy_node.attrs.get("value", "").strip()[:64] if copy_node is not None else ""
    if not unzip_pwd:
        m_unzip = _UNZIP_RE.search(raw_text)
        if m_unzip:
            unzip_pwd = m_unzip.group(1).strip()

    vip_gated = _detect_vip_download_gate(root, raw_text)
    netdisk_entries: list[tuple[str, DownloadOption]] = []
    direct_options: list[DownloadOption] = []
    preview_options: list[DownloadOption] = []
    seen_urls: set[str] = set()

    # 1. Extract Netdisk share links (primary lossless album delivery on CNHiFi — Baidu #1)
    for idx, node in enumerate(root.nodes()):
        if node.tag != "a":
            continue
        href = _abs_url(node.attrs.get("href", ""), origin)
        if not href or href in seen_urls:
            continue
        nd = _netdisk_platform(href)
        if nd is not None:
            from ..engines.netdisk import pwd_from_query, text_pwd

            seen_urls.add(href)
            plat, plat_label = nd
            anchor_txt = node.text(limit=120)
            pwd = pwd_from_query(href) or text_pwd(anchor_txt)
            mirror_vip_req = bool(vip_gated and not pwd)
            note_parts = [f"提取码 {pwd}" if pwd else (CNHIFI_VIP_NOTE if mirror_vip_req else "需核实是否免密")]
            if unzip_pwd:
                note_parts.append(f"默认解压密码 {unzip_pwd}")
            ev = ["cnhifi:netdisk", f"netdisk_platform:{plat}"]
            if pwd:
                ev.append(f"netdisk_pwd:{pwd}")
            if mirror_vip_req:
                ev.append("cnhifi:vip_required")
            if unzip_pwd:
                ev.append(f"unzip_pwd:{unzip_pwd}")
            if spec:
                ev.append(f"cnhifi:spec:{spec}")
            netdisk_entries.append(
                (
                    plat,
                    DownloadOption(
                        provider_id=item.provider_id,
                        item_id=item.item_id,
                        option_id=f"netdisk-{plat}-{idx}",
                        title=f"{plat_label} · {spec or album_title}"[:240],
                        url=href,
                        format="netdisk",
                        mime="application/x-cozone-netdisk",
                        quality=quality,
                        availability="public",
                        source_url=item.source_url,
                        is_original=True,
                        evidence=tuple(ev),
                        note=" · ".join(note_parts),
                        recording_id=item.item_id,
                    ),
                )
            )
            continue

        # Rare direct audio anchor
        path_low = urlsplit(href).path.lower()
        ext = next((e for e in _DIRECT_AUDIO_EXTS if path_low.endswith("." + e)), "")
        if ext and "/user/" not in path_low:
            seen_urls.add(href)
            direct_options.append(
                DownloadOption(
                    provider_id=item.provider_id,
                    item_id=item.item_id,
                    option_id=f"direct-{ext}-{idx}",
                    title=album_title,
                    url=href,
                    format=ext,
                    mime=_EXT_MIMES.get(ext, "audio/mpeg"),
                    quality=quality,
                    availability="public",
                    source_url=item.source_url,
                    is_original=True,
                    evidence=("cnhifi:direct_audio",),
                    recording_id=item.item_id,
                )
            )

    # 1b. Scan complete accumulated <script> blocks for JS-embedded netdisk links
    from ..engines.netdisk import pwd_from_query, text_pwd, text_unpack_pwd

    if not unzip_pwd:
        for script_body in scripts:
            cand_uz = text_unpack_pwd(script_body)
            if cand_uz:
                unzip_pwd = cand_uz
                break
    for script_idx, script_body in enumerate(scripts):
        for m_idx, m_su in enumerate(_SCRIPT_URL_RE.finditer(script_body)):
            href = _abs_url(m_su.group(0).rstrip(".,;"), origin)
            if not href or href in seen_urls:
                continue
            nd = _netdisk_platform(href)
            if nd is None:
                continue
            seen_urls.add(href)
            plat, plat_label = nd
            ctx_slice = script_body[max(0, m_su.start() - 60) : min(len(script_body), m_su.end() + 120)]
            pwd = pwd_from_query(href) or text_pwd(ctx_slice)
            mirror_vip_req = bool(vip_gated and not pwd)
            note_parts = [f"提取码 {pwd}" if pwd else (CNHIFI_VIP_NOTE if mirror_vip_req else "需核实是否免密")]
            if unzip_pwd:
                note_parts.append(f"默认解压密码 {unzip_pwd}")
            ev = ["cnhifi:netdisk", f"netdisk_platform:{plat}"]
            if pwd:
                ev.append(f"netdisk_pwd:{pwd}")
            if mirror_vip_req:
                ev.append("cnhifi:vip_required")
            if unzip_pwd:
                ev.append(f"unzip_pwd:{unzip_pwd}")
            if spec:
                ev.append(f"cnhifi:spec:{spec}")
            netdisk_entries.append(
                (
                    plat,
                    DownloadOption(
                        provider_id=item.provider_id,
                        item_id=item.item_id,
                        option_id=f"netdisk-js-{plat}-{script_idx}-{m_idx}",
                        title=f"{plat_label} · {spec or album_title}"[:240],
                        url=href,
                        format="netdisk",
                        mime="application/x-cozone-netdisk",
                        quality=quality,
                        availability="public",
                        source_url=item.source_url,
                        is_original=True,
                        evidence=tuple(ev),
                        note=" · ".join(note_parts),
                        recording_id=item.item_id,
                    ),
                )
            )

    # 2. Extract APlayer audition stream (preview playback only, never lossless download)
    for script_idx, script_body in enumerate(scripts):
        m_url = _APLAYER_URL_RE.search(script_body)
        if not m_url:
            continue
        audition_url = _abs_url(m_url.group(2), origin)
        if not audition_url or audition_url in seen_urls:
            continue
        seen_urls.add(audition_url)
        m_name = _APLAYER_NAME_RE.search(script_body)
        track_name = m_name.group(2).strip() if m_name else album_title
        path_low = urlsplit(audition_url).path.lower()
        ext = next((e for e in _DIRECT_AUDIO_EXTS if path_low.endswith("." + e)), "mp3")
        preview_options.append(
            DownloadOption(
                provider_id=item.provider_id,
                item_id=item.item_id,
                option_id=f"audition-{script_idx}",
                title=track_name,
                url=audition_url,
                format=ext,
                mime=_EXT_MIMES.get(ext, "audio/mpeg"),
                quality=AudioQuality(codec=ext, container=ext, lossless=False, label="站内试听", verified=False),
                availability="preview",
                source_url=item.source_url,
                is_original=False,
                evidence=("cnhifi:audition_stream", "source:preview_only"),
                note="站内试听音轨（完整 Hi-Res 原盘请通过上方百度网盘选项下载）",
                recording_id=item.item_id,
            )
        )

    netdisk_entries.sort(key=lambda pair: _platform_rank(pair[0]))
    options: list[DownloadOption] = [opt for _plat, opt in netdisk_entries]
    options.extend(direct_options)
    options.extend(preview_options)

    if not netdisk_entries and not direct_options and vip_gated:
        options.append(
            DownloadOption(
                provider_id=item.provider_id,
                item_id=item.item_id,
                option_id="needs-auth",
                title=album_title,
                availability="needs_auth",
                source_url=item.source_url,
                evidence=("cnhifi:vip_required", "netdisk_platform:baidu"),
                note=CNHIFI_VIP_NOTE,
                recording_id=item.item_id,
            )
        )

    if not options:
        return (
            DownloadOption(
                provider_id=item.provider_id,
                item_id=item.item_id,
                option_id="unavailable",
                title=album_title,
                availability="unavailable",
                source_url=item.source_url,
                note="该页面暂未解析到网盘或直接音频地址，可能需VIP或站方调整了下载结构。",
                recording_id=item.item_id,
            ),
        )
    return tuple(options)


class CnhifiMusicProvider:
    """CNHiFi Hi-Res catalog & Baidu-first netdisk provider (supports public live browsing + VIP cookies)."""

    info = ProviderInfo(
        id="cnhifi_music",
        name=DISPLAY_NAME,
        kind="music",
        homepage=PUBLIC_ORIGIN + "/",
        description="支持公开浏览 CNHiFi (www.cnhifi.com / hr.cnhifi.net) Hi-Res WAV/FLAC/DSD 母带专辑，百度网盘原盘优先；登录本人账号自动获取全部提取码。",
    )

    def __init__(self, fetch=None, account=None, *, allow_public_search: bool = False, **config):
        if config:
            raise MusicProviderError("CNHiFi 音乐源不接受外部自定义字段")
        if fetch is not None and not callable(fetch):
            raise MusicProviderError("CNHiFi 传输回调无效")
        self._fetch = fetch
        self._account = account
        self._allow_public_search = bool(allow_public_search)

    def _active_account(self):
        return self._account if self._account is not None else active_account()

    def search(
        self,
        query,
        *,
        cursor="",
        limit=25,
        cancel=None,
        timeout=25,
        proxy=None,
        allow_public: bool | None = None,
    ) -> SearchPage:
        _check_cancel(cancel)
        query, limit = _query_limit(query, limit)
        if not query:
            return SearchPage(self.info.id, warnings=("请输入歌手、专辑或曲名进行 CNHiFi 检索。",))
        if len(query) > 160:
            return SearchPage(self.info.id, warnings=("关键词过长，已跳过 CNHiFi 检索。",))

        use_public = self._allow_public_search if allow_public is None else bool(allow_public)
        try:
            if self._fetch is not None:
                resp = self._fetch("search", {"key": query}, cancel=cancel, timeout=timeout, proxy=proxy)
            else:
                account = self._active_account()
                if account is not None and account.logged_in:
                    if account.cooldown_remaining > 0:
                        mins = max(1, int((account.cooldown_remaining + 59) // 60))
                        return SearchPage(
                            self.info.id,
                            warnings=(f"CNHiFi 处于防风控安全冷却中（约剩 {mins} 分钟），本轮已跳过检索以保护账号。",),
                        )
                    resp = account.fetch("search", {"key": query}, cancel=cancel, timeout=timeout, proxy=proxy)
                elif use_public:
                    resp = fetch_public_cnhifi_page(
                        "search", {"key": query}, mirrors=MIRROR_ORIGINS, cancel=cancel, timeout=timeout, proxy=proxy
                    )
                else:
                    # Zero HTTP requests in background global MusicWorkspace search when unauthenticated
                    return SearchPage(
                        self.info.id,
                        warnings=("CNHiFi（母带库）尚未登录；点击「CNHiFi 账号」登录后可同步检索高解析原盘。",),
                    )
            resp_origin = _origin_from_url(getattr(resp, "url", ""), fallback=PUBLIC_ORIGIN)
            items = parse_search_html(resp.body, query=query, origin=resp_origin)
        except CnhifiAccountError as exc:
            return SearchPage(self.info.id, warnings=(str(exc),))

        capped = tuple(items[: min(limit, MAX_ITEMS)])
        return SearchPage(self.info.id, capped, "", (), len(items) > len(capped))

    def browse(
        self,
        *,
        category: str = "",
        page: int = 1,
        limit: int = 25,
        cancel=None,
        timeout: float = 25,
        proxy=None,
    ) -> SearchPage:
        """Browse CNHiFi homepage or category shelf (works live publicly even before VIP login)."""
        _check_cancel(cancel)
        params: dict[str, object] = {}
        cat = str(category or "").strip()
        if cat.lower() in ("radio", "radio_hires", "audiophile_radio"):
            radio_items = tuple(r.to_catalog_item() for r in BUILTIN_AUDIOPHILE_RADIOS[: max(1, int(limit))])
            return SearchPage(self.info.id, radio_items, "", (), len(BUILTIN_AUDIOPHILE_RADIOS) > len(radio_items))
        if cat and cat.lower() not in ("latest", "home", "index", "all"):
            params["cat"] = cat
        if page and int(page) > 1:
            params["page"] = int(page)
        try:
            if self._fetch is not None:
                resp = self._fetch("browse", params, cancel=cancel, timeout=timeout, proxy=proxy)
            else:
                account = self._active_account()
                if account is not None and account.logged_in:
                    if account.cooldown_remaining > 0:
                        mins = max(1, int((account.cooldown_remaining + 59) // 60))
                        return SearchPage(
                            self.info.id,
                            warnings=(f"CNHiFi 处于防风控安全冷却中（约剩 {mins} 分钟），本轮已跳过浏览以保护账号。",),
                        )
                    resp = account.fetch("browse", params, cancel=cancel, timeout=timeout, proxy=proxy)
                else:
                    # Public live catalog browsing on www.cnhifi.com -> hr.cnhifi.net even before VIP login
                    resp = fetch_public_cnhifi_page(
                        "browse", params, mirrors=MIRROR_ORIGINS, cancel=cancel, timeout=timeout, proxy=proxy
                    )
            resp_origin = _origin_from_url(getattr(resp, "url", ""), fallback=PUBLIC_ORIGIN)
            items = parse_search_html(resp.body, query=cat, origin=resp_origin)
        except CnhifiAccountError as exc:
            return SearchPage(self.info.id, warnings=(str(exc),))

        capped = tuple(items[: min(max(1, int(limit)), MAX_ITEMS)])
        return SearchPage(self.info.id, capped, "", (), len(items) > len(capped))

    def detail(self, item: CatalogItem, *, cancel=None, timeout=25, proxy=None) -> tuple[DownloadOption, ...]:
        _check_cancel(cancel)
        if not isinstance(item, CatalogItem) or item.provider_id != self.info.id or item.kind != "music" or item.redacted:
            raise MusicProviderError("CNHiFi 条目身份无效")
        try:
            if self._fetch is not None:
                resp = self._fetch("show", {"id": item.item_id}, cancel=cancel, timeout=timeout, proxy=proxy)
            else:
                account = self._active_account()
                if account is not None and account.logged_in:
                    resp = account.fetch("show", {"id": item.item_id}, cancel=cancel, timeout=timeout, proxy=proxy)
                else:
                    try:
                        resp = fetch_public_cnhifi_page(
                            "show",
                            {"id": item.item_id},
                            mirrors=MIRROR_ORIGINS,
                            cancel=cancel,
                            timeout=timeout,
                            proxy=proxy,
                        )
                    except CnhifiAccountError:
                        return (
                            DownloadOption(
                                provider_id=self.info.id,
                                item_id=item.item_id,
                                option_id="needs-auth",
                                title=item.title,
                                availability="needs_auth",
                                source_url=item.source_url,
                                evidence=("cnhifi:vip_required", "netdisk_platform:baidu"),
                                note=CNHIFI_VIP_NOTE,
                                recording_id=item.item_id,
                            ),
                        )
            resp_origin = _origin_from_url(getattr(resp, "url", ""), fallback=PUBLIC_ORIGIN)
            return parse_detail_html(resp.body, item, origin=resp_origin)
        except CnhifiAccountError as exc:
            raise MusicProviderError(str(exc)) from None

    def detail_metadata(
        self,
        item_or_id: CatalogItem | str,
        *,
        cancel=None,
        timeout: float = 25,
        proxy=None,
    ) -> dict[str, object]:
        """Fetch and parse full structured album metadata (works live publicly even before VIP login)."""
        _check_cancel(cancel)
        if isinstance(item_or_id, CatalogItem):
            item: CatalogItem | None = item_or_id
            item_id = item_or_id.item_id
        else:
            raw = str(item_or_id or "").strip()
            item = None
            item_id = extract_cnhires_item_id(raw) or raw
        if not item_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item_id):
            raise MusicProviderError("CNHiFi 专辑编号无效")
        try:
            if self._fetch is not None:
                resp = self._fetch("show", {"id": item_id}, cancel=cancel, timeout=timeout, proxy=proxy)
            else:
                account = self._active_account()
                if account is not None and account.logged_in:
                    resp = account.fetch("show", {"id": item_id}, cancel=cancel, timeout=timeout, proxy=proxy)
                else:
                    resp = fetch_public_cnhifi_page(
                        "show",
                        {"id": item_id},
                        mirrors=MIRROR_ORIGINS,
                        cancel=cancel,
                        timeout=timeout,
                        proxy=proxy,
                    )
            resp_origin = _origin_from_url(getattr(resp, "url", ""), fallback=PUBLIC_ORIGIN)
            meta = extract_detail_metadata(resp.body, item=item, origin=resp_origin)
            if not meta.get("source_url"):
                meta["source_url"] = f"{resp_origin}/show/?id={item_id}"
            return meta
        except CnhifiAccountError as exc:
            raise MusicProviderError(str(exc)) from None


CnHifiMusicProvider = CnhifiMusicProvider


__all__ = [
    "AudiophileRadioStation",
    "BUILTIN_AUDIOPHILE_RADIOS",
    "CNHIFI_VIP_NOTE",
    "CnHifiMusicProvider",
    "CnhifiMusicProvider",
    "DEFAULT_CNHIFI_PLATFORM_ORDER",
    "canonicalize_cnhifi_album_url",
    "canonicalize_cnhires_url",
    "cnhifi_item_audio_spec",
    "cnhifi_item_spec_badge",
    "extract_cnhifi_audio_spec",
    "extract_cnhires_item_id",
    "extract_detail_metadata",
    "extract_tracklist_from_html",
    "get_audiophile_radio",
    "list_audiophile_radios",
    "parse_audio_spec",
    "parse_detail_html",
    "parse_search_html",
    "pick_backup_audiophile_radio",
    "sort_cnhifi_mirrors",
]
