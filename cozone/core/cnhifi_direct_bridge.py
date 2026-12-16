"""CNHiFi SACD/DSD/24-bit Direct Master Bridge for Music Hall & Hedged Lossless Router.

Surfaces genuine 24-bit/48kHz-192kHz PCM and native DSD64/128/256/512 SACD masters from
CNHiFi (``hires.cnhifi.net``) into the unified Music Hall homepage, search, and
``HedgedLosslessResolver`` pipeline without blocking when offline or unconfigured:

1. ``parse_master_spec_from_title(text)`` parses Chinese/English audiophile release titles
   and CNHiFi badges (``DSD64/128/256/512``, ``SACD``, ``24bit/192kHz``, ``24/96``,
   ``WAV|48kHz/24bit``, ``FLAC``, ``WAV``, ``APE``, ``WV/WavPack``, ``AIFF``, ``TTA``,
   ``TAK``) into structured audio parameters without false-matching dates or ``24/7``.
2. ``CnHifiDirectMasterBridge`` wraps :class:`CnhifiMusicProvider` (or an injectable mock)
   with a thread-safe bounded 2.0s TTL-cached search, curated/live master showcase, and
   non-blocking ``resolve_master_stream(...)`` backed by :mod:`cozone.core.music_stream_bridge`.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace
import inspect
import logging
from pathlib import Path
import re
import threading
import time
from typing import Callable, Iterable
from urllib.parse import urlsplit

from . import music_stream_bridge as MSB
from .aggregation_models import CatalogItem, DownloadOption
from .audio_quality import AudioQuality
from .cnhifi_account import ORIGIN, canonicalize_cnhires_url
from .cnhifi_music_provider import CnhifiMusicProvider, parse_audio_spec
from .free_music_hub import FreeMusicTrack, ResolvedStream
from .hires_site_template import (
    CNHIRES_TEMPLATE,
    HiResAlbumDetail,
    HiResNetdiskMirror,
    parse_album_detail_with_template,
)

_log = logging.getLogger("cozone.cnhifi_direct_bridge")

DEFAULT_SEARCH_TIMEOUT_S = 2.0
DEFAULT_RESOLVE_TIMEOUT_S = 4.0
DEFAULT_CACHE_TTL_S = 180.0
DEFAULT_DETAIL_CACHE_TTL_S = 600.0
DEFAULT_MAX_CACHE_ENTRIES = 64
DEFAULT_CNHIFI_PLATFORM_ORDER: tuple[str, ...] = (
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

_DSD_BASE_RATE_HZ = 44100
_DSD_MULTIPLIER_TO_RATE: dict[int, int] = {
    64: 64 * _DSD_BASE_RATE_HZ,    # 2,822,400 Hz
    128: 128 * _DSD_BASE_RATE_HZ,  # 5,644,800 Hz
    256: 256 * _DSD_BASE_RATE_HZ,  # 11,289,600 Hz
    512: 512 * _DSD_BASE_RATE_HZ,  # 22,579,200 Hz
    1024: 1024 * _DSD_BASE_RATE_HZ,
}

# Explicit DSD rate label (e.g. DSD64, DSD128, DSD256, DSD512, DSD-128, DSD 256)
_DSD_MULT_RE = re.compile(r"(?<![A-Za-z0-9])DSD[\s_-]*(64|128|256|512|1024)(?![0-9])", re.I)
# DSD MHz frequency hints (2.8MHz, 2.8224MHz, 5.6MHz, 11.2MHz, 22.5MHz, 22.6MHz)
_DSD_MHZ_RE = re.compile(r"(?<![0-9.])(2\.8(?:224)?|5\.6(?:448)?|11\.2(?:896)?|22\.[56](?:792)?)\s*MHz(?![A-Za-z])", re.I)
_DSD_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(?:DSD|DSF|DFF|DSDIFF)(?![A-Za-z0-9])", re.I)
_SACD_RE = re.compile(r"(?<![A-Za-z0-9])SACD(?![A-Za-z0-9])", re.I)
_DXD_RE = re.compile(r"(?<![A-Za-z0-9])DXD(?![A-Za-z0-9])", re.I)
_HIRES_RE = re.compile(r"(?<![A-Za-z0-9])(?:Hi[-_\s]?Res|母带|高解析|臻品母带)(?![A-Za-z0-9])", re.I)

# Bit depth and sample rate patterns
_BIT_RE = re.compile(r"(?<![0-9.])(1|16|20|24|32)\s*(?:-?\s*bits?|位)(?![A-Za-z0-9])", re.I)
_KHZ_RE = re.compile(
    r"(?<![0-9.])(44\.1|48|88\.2|96|176\.4|192|352\.8|384|705\.6|768)\s*k(?:hz)?(?![A-Za-z0-9])",
    re.I,
)
_RAW_HZ_RE = re.compile(
    r"(?<![0-9.])(44100|48000|88200|96000|176400|192000|352800|384000|2822400|5644800|11289600|22579200)\s*hz(?![A-Za-z])",
    re.I,
)
# Shorthand like 24/192, 24/96, 24/88.2, 24/48, 16/44.1 (strictly bounded against dates & 24/7)
_BIT_RATE_SHORT_RE = re.compile(
    r"(?<![0-9/.\-])(16|24|32)\s*[/\\\-]\s*(44\.1|48|88\.2|96|176\.4|192|352\.8|384)(?![0-9/.\-])",
    re.I,
)
_RATE_BIT_SHORT_RE = re.compile(
    r"(?<![0-9/.\-])(44\.1|48|88\.2|96|176\.4|192|352\.8|384)\s*k(?:hz)?\s*[/\\|\-\s]\s*(16|20|24|32)\s*(?:bits?|位)?(?![0-9/.\-])",
    re.I,
)

# Codec extraction (ordered from lossless master codecs down to lossy)
_CODEC_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])FLAC(?![A-Za-z0-9])", re.I), "flac", "FLAC"),
    (re.compile(r"(?<![A-Za-z0-9])WAV(?:E)?(?![A-Za-z0-9])", re.I), "wav", "WAV"),
    (re.compile(r"(?<![A-Za-z0-9])(?:WAVPACK|WV)(?![A-Za-z0-9])", re.I), "wavpack", "WV"),
    (re.compile(r"(?<![A-Za-z0-9])AIFF?(?![A-Za-z0-9])", re.I), "aiff", "AIFF"),
    (re.compile(r"(?<![A-Za-z0-9])APE(?![A-Za-z0-9])", re.I), "ape", "APE"),
    (re.compile(r"(?<![A-Za-z0-9])ALAC(?![A-Za-z0-9])", re.I), "alac", "ALAC"),
    (re.compile(r"(?<![A-Za-z0-9])TTA(?![A-Za-z0-9])", re.I), "tta", "TTA"),
    (re.compile(r"(?<![A-Za-z0-9])TAK(?![A-Za-z0-9])", re.I), "tak", "TAK"),
    (re.compile(r"(?<![A-Za-z0-9])(?:DSF|DFF|DSDIFF|DSD\d*)(?![A-Za-z0-9])", re.I), "dsd", "DSD"),
    (re.compile(r"(?<![A-Za-z0-9])M4A(?![A-Za-z0-9])", re.I), "m4a", "M4A"),
    (re.compile(r"(?<![A-Za-z0-9])AAC(?![A-Za-z0-9])", re.I), "aac", "AAC"),
    (re.compile(r"(?<![A-Za-z0-9])MP3(?![A-Za-z0-9])", re.I), "mp3", "MP3"),
)
_LOSSLESS_CODECS: frozenset[str] = frozenset(
    ("dsd", "flac", "wav", "wavpack", "aiff", "ape", "alac", "tta", "tak")
)
_FILE_SIZE_RE = re.compile(r"(?<![0-9.])(\d+(?:\.\d{1,2})?)\s*(GB|GiB|MB|MiB|KB|KiB)(?![A-Za-z])", re.I)
_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)
_TITLE_SPEC_STRIP_RE = re.compile(
    r"[\(\[（【《][^)\]）】》]{0,64}(?:DSD\d*|SACD|FLAC|WAV|APE|WV|AIFF|24\s*bit|16\s*bit|kHz|MHz|母带|无损|原盘|ISO)[^)\]）】》]{0,64}[\)\]）】》]",
    re.I,
)


def _is_stopped(stop) -> bool:
    if stop is None:
        return False
    if callable(stop):
        return bool(stop())
    is_set = getattr(stop, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    return bool(stop)


def _format_khz(sample_rate_hz: int) -> str:
    if sample_rate_hz <= 0:
        return ""
    khz = sample_rate_hz / 1000.0
    if abs(khz - round(khz)) < 1e-6:
        return f"{int(round(khz))}kHz"
    return f"{khz:.1f}kHz"


def _dsd_label_from_hz(sample_rate_hz: int) -> str:
    if sample_rate_hz >= 20_000_000:
        return "DSD512"
    if sample_rate_hz >= 10_000_000:
        return "DSD256"
    if sample_rate_hz >= 5_000_000:
        return "DSD128"
    if sample_rate_hz >= 2_500_000:
        return "DSD64"
    return ""


def _dsd_label_from_mhz_token(token: str) -> tuple[str, int]:
    low = token.lower()
    if low.startswith("22."):
        return "DSD512", _DSD_MULTIPLIER_TO_RATE[512]
    if low.startswith("11."):
        return "DSD256", _DSD_MULTIPLIER_TO_RATE[256]
    if low.startswith("5.6"):
        return "DSD128", _DSD_MULTIPLIER_TO_RATE[128]
    return "DSD64", _DSD_MULTIPLIER_TO_RATE[64]


def _extract_file_size_text(text: str) -> str:
    m = _FILE_SIZE_RE.search(str(text or ""))
    if not m:
        return ""
    unit = m.group(2).upper().replace("IB", "B")
    return f"{m.group(1)} {unit}"


def parse_master_spec_from_title(text: str) -> dict[str, object]:
    """Extract audiophile master spec (DSD64/128/256, SACD, 24bit/192kHz, FLAC/WAV/APE/WV/AIFF) from a release title."""
    raw = str(text or "").strip()
    empty: dict[str, object] = {
        "codec": "",
        "format_badge": "",
        "sample_rate_hz": 0,
        "bit_depth": 0,
        "is_dsd": False,
        "is_sacd": False,
        "dsd_rate_label": "",
        "is_lossless": False,
        "is_hires": False,
        "tier": "",
    }
    if not raw:
        return empty

    is_sacd = bool(_SACD_RE.search(raw))
    is_dxd = bool(_DXD_RE.search(raw))
    has_hires_word = bool(_HIRES_RE.search(raw))

    # 1. Detect explicit PCM codec (if any) and general codec
    codec = ""
    codec_label = ""
    pcm_codec = ""
    pcm_codec_label = ""
    for pat, c_norm, c_disp in _CODEC_PATTERNS:
        if pat.search(raw):
            if not codec:
                codec, codec_label = c_norm, c_disp
            if c_norm != "dsd" and not pcm_codec:
                pcm_codec, pcm_codec_label = c_norm, c_disp
                break

    # 2. Detect explicit DSD rate / MHz / token
    dsd_rate_label = ""
    dsd_hz = 0
    m_dsd_mult = _DSD_MULT_RE.search(raw)
    if m_dsd_mult:
        mult = int(m_dsd_mult.group(1))
        dsd_rate_label = f"DSD{mult}"
        dsd_hz = _DSD_MULTIPLIER_TO_RATE.get(mult, mult * _DSD_BASE_RATE_HZ)
    else:
        m_dsd_mhz = _DSD_MHZ_RE.search(raw)
        if m_dsd_mhz:
            dsd_rate_label, dsd_hz = _dsd_label_from_mhz_token(m_dsd_mhz.group(1))

    has_dsd_token = bool(_DSD_TOKEN_RE.search(raw))

    # 3. Detect PCM bit depth and sample rate
    bit_depth = 0
    sample_rate_hz = 0

    m_bit = _BIT_RE.search(raw)
    if m_bit:
        bit_depth = int(m_bit.group(1))

    m_khz = _KHZ_RE.search(raw)
    if m_khz:
        sample_rate_hz = int(round(float(m_khz.group(1)) * 1000.0))
    else:
        m_hz = _RAW_HZ_RE.search(raw)
        if m_hz:
            hz_val = int(m_hz.group(1))
            if hz_val >= 2_500_000:
                if not dsd_hz:
                    dsd_hz = hz_val
                    dsd_rate_label = _dsd_label_from_hz(hz_val) or "DSD64"
            else:
                sample_rate_hz = hz_val

    if bit_depth == 0 or sample_rate_hz == 0:
        m_rb = _RATE_BIT_SHORT_RE.search(raw)
        if m_rb:
            if sample_rate_hz == 0:
                sample_rate_hz = int(round(float(m_rb.group(1)) * 1000.0))
            if bit_depth == 0:
                bit_depth = int(m_rb.group(2))

    if bit_depth == 0 or sample_rate_hz == 0:
        m_br = _BIT_RATE_SHORT_RE.search(raw)
        if m_br:
            if bit_depth == 0:
                bit_depth = int(m_br.group(1))
            if sample_rate_hz == 0:
                sample_rate_hz = int(round(float(m_br.group(2)) * 1000.0))

    if is_dxd:
        if sample_rate_hz == 0:
            sample_rate_hz = 352800
        if bit_depth == 0:
            bit_depth = 24

    # 4. Determine whether this release is native DSD vs SACD-sourced PCM transfer
    pcm_transfer_from_sacd = bool(
        is_sacd
        and not dsd_rate_label
        and not has_dsd_token
        and (pcm_codec in _LOSSLESS_CODECS or sample_rate_hz > 0 or bit_depth >= 16)
    )
    is_dsd = bool(dsd_rate_label or has_dsd_token or (is_sacd and not pcm_transfer_from_sacd))

    if is_dsd:
        if not dsd_rate_label:
            dsd_rate_label = "DSD64"
        if not dsd_hz:
            dsd_hz = _DSD_MULTIPLIER_TO_RATE[64]
        sample_rate_hz = dsd_hz
        bit_depth = 1
        codec = "dsd"
        codec_label = "DSD"
    elif pcm_codec:
        codec = pcm_codec
        codec_label = pcm_codec_label

    is_lossless = bool(
        is_dsd
        or codec in _LOSSLESS_CODECS
        or is_dxd
        or (bit_depth >= 24 and sample_rate_hz >= 44100)
        or (has_hires_word and codec not in ("mp3", "aac", "m4a"))
    )
    is_hires = bool(
        is_dsd
        or is_dxd
        or bit_depth >= 24
        or sample_rate_hz > 48000
        or has_hires_word
        or is_sacd
    )

    # 5. Build clean display format_badge
    if is_dsd:
        format_badge = f"SACD {dsd_rate_label}" if is_sacd else dsd_rate_label
    else:
        spec_parts: list[str] = []
        if bit_depth > 0 and sample_rate_hz > 0:
            spec_parts.append(f"{bit_depth}bit/{_format_khz(sample_rate_hz)}")
        elif bit_depth > 0:
            spec_parts.append(f"{bit_depth}bit")
        elif sample_rate_hz > 0:
            spec_parts.append(_format_khz(sample_rate_hz))

        if codec_label and spec_parts:
            format_badge = f"{codec_label} {spec_parts[0]}"
        elif codec_label:
            format_badge = codec_label
        elif is_dxd:
            format_badge = f"DXD {spec_parts[0]}" if spec_parts else "DXD"
        elif spec_parts:
            format_badge = spec_parts[0]
        elif has_hires_word:
            format_badge = "Hi-Res"
        else:
            format_badge = ""

    if is_dsd:
        tier = "dsd_master"
    elif is_hires:
        tier = "hires"
    elif is_lossless:
        tier = "lossless"
    elif codec:
        tier = "standard"
    else:
        tier = ""

    return {
        "codec": codec,
        "format_badge": format_badge,
        "sample_rate_hz": int(sample_rate_hz),
        "bit_depth": int(bit_depth),
        "is_dsd": is_dsd,
        "is_sacd": is_sacd,
        "dsd_rate_label": dsd_rate_label if is_dsd else "",
        "is_lossless": is_lossless,
        "is_hires": is_hires,
        "tier": tier,
    }


@dataclass(frozen=True)
class CnHifiMasterEntry:
    """Structured CNHiFi Hi-Res / SACD / DSD master catalog entry."""

    entry_id: str
    title: str
    artist: str
    album: str
    format_badge: str
    sample_rate_hz: int
    bit_depth: int
    is_dsd: bool
    dsd_rate_label: str
    cover_url: str
    source_url: str
    file_size_text: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "entry_id": self.entry_id,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "format_badge": self.format_badge,
            "sample_rate_hz": self.sample_rate_hz,
            "bit_depth": self.bit_depth,
            "is_dsd": self.is_dsd,
            "dsd_rate_label": self.dsd_rate_label,
            "cover_url": self.cover_url,
            "source_url": self.source_url,
            "file_size_text": self.file_size_text,
        }

    def to_free_music_track(self) -> FreeMusicTrack:
        hint = self.format_badge or self.dsd_rate_label or "Hi-Res"
        return FreeMusicTrack(
            track_id=f"cnhifi:{self.entry_id}",
            source="cnhifi",
            rid=self.entry_id,
            title=self.title,
            artist=self.artist,
            album=self.album or self.title,
            duration_s=0,
            cover_url=self.cover_url,
            source_label="CNHiFi 母带",
            quality_hint=hint,
        )

    def to_catalog_item(self) -> CatalogItem:
        src = canonicalize_cnhires_url(self.source_url) or f"{ORIGIN}/show/?id={self.entry_id}"
        return CatalogItem(
            provider_id="cnhifi_music",
            item_id=self.entry_id,
            kind="music",
            title=self.title,
            creators=(self.artist,) if self.artist else (),
            album=self.album,
            source_url=src,
            description=self.format_badge,
            artwork_url=self.cover_url,
            formats=(self.format_badge,) if self.format_badge else (),
            evidence=("cnhifi:direct_master_bridge",),
        )


@dataclass(frozen=True)
class CnHifiResolvedStream(ResolvedStream):
    """``ResolvedStream``-compatible master stream carrying Hi-Res / DSD / MIME bridge metadata."""

    mode: str = "direct_lossless"
    mime: str = ""
    sample_rate_hz: int = 0
    bit_depth: int = 0
    is_dsd: bool = False
    dsd_rate_label: str = ""
    local_path: str = ""
    headers: tuple[tuple[str, str], ...] = ()
    platform: str = ""
    force_ffmpeg_wav: bool = False


BUILTIN_MASTER_SHOWCASE: tuple[CnHifiMasterEntry, ...] = (
    CnHifiMasterEntry(
        entry_id="1001",
        title="渡口 · 蔡琴发烧金曲母带典藏",
        artist="蔡琴",
        album="民歌蔡琴 (24bit/192kHz Master)",
        format_badge="FLAC 24bit/192kHz",
        sample_rate_hz=192000,
        bit_depth=24,
        is_dsd=False,
        dsd_rate_label="",
        cover_url="",
        source_url="https://hires.cnhifi.net/show/?id=1001",
        file_size_text="1.86 GB",
    ),
    CnHifiMasterEntry(
        entry_id="1003",
        title="Kind of Blue (SACD-DSD64 Direct Transfer)",
        artist="Miles Davis",
        album="Kind of Blue",
        format_badge="SACD DSD64",
        sample_rate_hz=2822400,
        bit_depth=1,
        is_dsd=True,
        dsd_rate_label="DSD64",
        cover_url="",
        source_url="https://hires.cnhifi.net/show/?id=1003",
        file_size_text="2.45 GB",
    ),
    CnHifiMasterEntry(
        entry_id="1002",
        title="Interstellar (Original Motion Picture Soundtrack)",
        artist="Hans Zimmer",
        album="Interstellar",
        format_badge="FLAC 24bit/96kHz",
        sample_rate_hz=96000,
        bit_depth=24,
        is_dsd=False,
        dsd_rate_label="",
        cover_url="",
        source_url="https://hires.cnhifi.net/show/?id=1002",
        file_size_text="1.42 GB",
    ),
    CnHifiMasterEntry(
        entry_id="1006",
        title="Beethoven: Symphony No. 9 in D Minor [DSD128 DSF]",
        artist="Berliner Philharmoniker / Karajan",
        album="Beethoven Symphony No. 9",
        format_badge="DSD128",
        sample_rate_hz=5644800,
        bit_depth=1,
        is_dsd=True,
        dsd_rate_label="DSD128",
        cover_url="",
        source_url="https://hires.cnhifi.net/show/?id=1006",
        file_size_text="4.92 GB",
    ),
    CnHifiMasterEntry(
        entry_id="1007",
        title="Bach: Six Unaccompanied Cello Suites [DSD256 DFF]",
        artist="Yo-Yo Ma",
        album="Inspired by Bach",
        format_badge="DSD256",
        sample_rate_hz=11289600,
        bit_depth=1,
        is_dsd=True,
        dsd_rate_label="DSD256",
        cover_url="",
        source_url="https://hires.cnhifi.net/show/?id=1007",
        file_size_text="7.35 GB",
    ),
    CnHifiMasterEntry(
        entry_id="1004",
        title="叶惠美 · 20周年无损母带复刻版",
        artist="周杰伦",
        album="叶惠美",
        format_badge="FLAC 24bit/96kHz",
        sample_rate_hz=96000,
        bit_depth=24,
        is_dsd=False,
        dsd_rate_label="",
        cover_url="",
        source_url="https://hires.cnhifi.net/show/?id=1004",
        file_size_text="1.15 GB",
    ),
    CnHifiMasterEntry(
        entry_id="1005",
        title="Random Access Memories (Studio Master)",
        artist="Daft Punk",
        album="Random Access Memories",
        format_badge="WAV 24bit/88.2kHz",
        sample_rate_hz=88200,
        bit_depth=24,
        is_dsd=False,
        dsd_rate_label="",
        cover_url="",
        source_url="https://hires.cnhifi.net/show/?id=1005",
        file_size_text="2.38 GB",
    ),
    CnHifiMasterEntry(
        entry_id="1008",
        title="天空 · 日本压片 SACD 原盘",
        artist="王菲",
        album="天空",
        format_badge="SACD DSD64",
        sample_rate_hz=2822400,
        bit_depth=1,
        is_dsd=True,
        dsd_rate_label="DSD64",
        cover_url="",
        source_url="https://hires.cnhifi.net/show/?id=1008",
        file_size_text="2.12 GB",
    ),
    CnHifiMasterEntry(
        entry_id="1009",
        title="Hotel California (1976 Master Tape Transfer)",
        artist="Eagles",
        album="Hotel California",
        format_badge="FLAC 24bit/192kHz",
        sample_rate_hz=192000,
        bit_depth=24,
        is_dsd=False,
        dsd_rate_label="",
        cover_url="",
        source_url="https://hires.cnhifi.net/show/?id=1009",
        file_size_text="1.64 GB",
    ),
    CnHifiMasterEntry(
        entry_id="1010",
        title="Come Away With Me (Analogue Productions SACD)",
        artist="Norah Jones",
        album="Come Away With Me",
        format_badge="SACD DSD64",
        sample_rate_hz=2822400,
        bit_depth=1,
        is_dsd=True,
        dsd_rate_label="DSD64",
        cover_url="",
        source_url="https://hires.cnhifi.net/show/?id=1010",
        file_size_text="1.94 GB",
    ),
    CnHifiMasterEntry(
        entry_id="1011",
        title="坂本龙一 · Playing the Piano [AIFF 24bit/96kHz]",
        artist="Ryuichi Sakamoto",
        album="Playing the Piano",
        format_badge="AIFF 24bit/96kHz",
        sample_rate_hz=96000,
        bit_depth=24,
        is_dsd=False,
        dsd_rate_label="",
        cover_url="",
        source_url="https://hires.cnhifi.net/show/?id=1011",
        file_size_text="1.78 GB",
    ),
    CnHifiMasterEntry(
        entry_id="1012",
        title="赵鹏 · 人声低音炮 闪亮的日子 [WV 24bit/96kHz]",
        artist="赵鹏",
        album="闪亮的日子",
        format_badge="WV 24bit/96kHz",
        sample_rate_hz=96000,
        bit_depth=24,
        is_dsd=False,
        dsd_rate_label="",
        cover_url="",
        source_url="https://hires.cnhifi.net/show/?id=1012",
        file_size_text="1.31 GB",
    ),
)


def _normalize_match_key(text: str) -> str:
    cleaned = _TITLE_SPEC_STRIP_RE.sub(" ", str(text or ""))
    return _NON_WORD_RE.sub("", cleaned).casefold()


def _call_with_accepted_kwargs(fn: Callable, *args, **kwargs):
    try:
        sig = inspect.signature(fn)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if has_var_kw:
            return fn(*args, **kwargs)
        accepted = {k: v for k, v in kwargs.items() if k in sig.parameters}
        return fn(*args, **accepted)
    except (TypeError, ValueError):
        return fn(*args)


def _run_bounded(
    fn: Callable[[Callable[[], bool]], object],
    *,
    timeout_s: float,
    stop=None,
) -> tuple[bool, object, str]:
    """Execute *fn(cancel_cb)* in a daemon thread with strict wall-clock and stop cancellation."""
    if _is_stopped(stop):
        return False, None, "cancelled"
    budget = max(0.02, float(timeout_s))
    inner_cancel = threading.Event()
    done = threading.Event()
    result_box: list[object] = [None]
    err_box: list[BaseException | None] = [None]

    def _cancel_check() -> bool:
        return inner_cancel.is_set() or _is_stopped(stop)

    def _worker() -> None:
        try:
            result_box[0] = fn(_cancel_check)
        except BaseException as exc:  # noqa: BLE001
            err_box[0] = exc
        finally:
            done.set()

    th = threading.Thread(target=_worker, name="cnhifi-bridge-worker", daemon=True)
    th.start()

    deadline = time.monotonic() + budget
    while not done.is_set():
        if _is_stopped(stop):
            inner_cancel.set()
            return False, None, "cancelled"
        rem = deadline - time.monotonic()
        if rem <= 0:
            inner_cancel.set()
            return False, None, "timeout"
        done.wait(timeout=min(0.02, rem))

    if _is_stopped(stop):
        return False, None, "cancelled"
    if err_box[0] is not None:
        return False, None, f"error:{err_box[0]}"
    return True, result_box[0], ""


def _entry_from_raw(raw_item: object) -> CnHifiMasterEntry | None:
    """Normalize a ``CnHifiMasterEntry``, ``CatalogItem``, or ``dict`` into ``CnHifiMasterEntry``."""
    if isinstance(raw_item, CnHifiMasterEntry):
        return raw_item

    if isinstance(raw_item, CatalogItem):
        entry_id = str(raw_item.item_id or "").strip()
        title = str(raw_item.title or "").strip()
        if not entry_id or not title:
            return None
        artist = str(raw_item.creators[0]).strip() if raw_item.creators else ""
        album = str(raw_item.album or "").strip() or title
        fmt_hint = " ".join(str(f) for f in (raw_item.formats or ()) if f)
        ev_spec = " ".join(
            str(ev).split("cnhifi:spec:", 1)[1]
            for ev in (raw_item.evidence or ())
            if isinstance(ev, str) and ev.startswith("cnhifi:spec:")
        )
        spec_source = " ".join(part for part in (fmt_hint, ev_spec, title, raw_item.description) if part)
        spec = parse_master_spec_from_title(spec_source)
        format_badge = str(spec["format_badge"] or fmt_hint or "")
        size_txt = _extract_file_size_text(f"{raw_item.description} {title}")
        source_url = canonicalize_cnhires_url(raw_item.source_url) or f"{ORIGIN}/show/?id={entry_id}"
        return CnHifiMasterEntry(
            entry_id=entry_id,
            title=title,
            artist=artist,
            album=album,
            format_badge=format_badge,
            sample_rate_hz=int(spec["sample_rate_hz"]),
            bit_depth=int(spec["bit_depth"]),
            is_dsd=bool(spec["is_dsd"]),
            dsd_rate_label=str(spec["dsd_rate_label"]),
            cover_url=str(raw_item.artwork_url or "").strip(),
            source_url=source_url,
            file_size_text=size_txt,
        )

    if isinstance(raw_item, dict):
        entry_id = str(raw_item.get("entry_id") or raw_item.get("item_id") or raw_item.get("rid") or raw_item.get("id") or "").strip()
        title = str(raw_item.get("title") or "").strip()
        if not entry_id or not title:
            return None
        artist = str(raw_item.get("artist") or "").strip()
        album = str(raw_item.get("album") or title).strip()
        raw_badge = str(raw_item.get("format_badge") or raw_item.get("spec_badge") or raw_item.get("quality_hint") or "").strip()
        spec = parse_master_spec_from_title(f"{raw_badge} {title}")
        sr = int(raw_item.get("sample_rate_hz") or raw_item.get("sample_rate") or spec["sample_rate_hz"] or 0)
        bd = int(raw_item.get("bit_depth") or spec["bit_depth"] or 0)
        is_dsd = bool(raw_item.get("is_dsd")) if "is_dsd" in raw_item else bool(spec["is_dsd"])
        dsd_lbl = str(raw_item.get("dsd_rate_label") or spec["dsd_rate_label"] or "")
        if is_dsd and not dsd_lbl:
            dsd_lbl = _dsd_label_from_hz(sr) or "DSD64"
        badge = raw_badge or str(spec["format_badge"] or "")
        source_url = canonicalize_cnhires_url(str(raw_item.get("source_url") or "")) or f"{ORIGIN}/show/?id={entry_id}"
        return CnHifiMasterEntry(
            entry_id=entry_id,
            title=title,
            artist=artist,
            album=album,
            format_badge=badge,
            sample_rate_hz=sr,
            bit_depth=bd,
            is_dsd=is_dsd,
            dsd_rate_label=dsd_lbl,
            cover_url=str(raw_item.get("cover_url") or raw_item.get("artwork_url") or "").strip(),
            source_url=source_url,
            file_size_text=str(raw_item.get("file_size_text") or _extract_file_size_text(title)),
        )

    return None


def _is_valid_playable_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        sp = urlsplit(raw)
    except ValueError:
        return False
    if sp.scheme in ("http", "https"):
        return bool(sp.hostname)
    if sp.scheme == "file":
        return bool(sp.path)
    return False


def _normalize_netdisk_platform(platform: str) -> str:
    raw = str(platform or "").strip().lower()
    if not raw:
        return ""
    if raw in ("baidu", "baidupan", "pan.baidu.com", "百度", "百度网盘"):
        return "baidu"
    if raw in ("quark", "pan.quark.cn", "夸克", "夸克网盘"):
        return "quark"
    if raw in ("115", "pan115", "115pan", "115.com", "115网盘"):
        return "115"
    if raw in ("pan123", "123", "123pan", "123云盘"):
        return "pan123"
    if raw in ("aliyun", "alipan", "aliyundrive", "阿里云盘"):
        return "aliyun"
    return raw


def _infer_mirror_platform(mirror: HiResNetdiskMirror) -> str:
    plat = _normalize_netdisk_platform(getattr(mirror, "platform", ""))
    if plat and plat != "netdisk":
        return plat
    host = (urlsplit(str(getattr(mirror, "url", "") or "")).hostname or "").lower()
    if "baidu" in host:
        return "baidu"
    if "quark" in host:
        return "quark"
    if "115" in host:
        return "115"
    if "123" in host:
        return "pan123"
    if "ali" in host:
        return "aliyun"
    return plat


def _is_netdisk_provider_cooled_down(provider: str) -> bool:
    """Lazy-check ``music_stream_bridge.is_netdisk_provider_cooled_down(provider)`` safely."""
    norm = _normalize_netdisk_platform(provider)
    if not norm:
        return False
    checker = None
    try:
        from . import music_stream_bridge as _msb  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        _msb = None
    if MSB is not None and MSB is not _msb:
        checker = getattr(MSB, "is_netdisk_provider_cooled_down", None)
    if not callable(checker) and _msb is not None:
        checker = getattr(_msb, "is_netdisk_provider_cooled_down", None)
    if not callable(checker) and MSB is not None:
        checker = getattr(MSB, "is_netdisk_provider_cooled_down", None)
    if not callable(checker):
        return False
    try:
        res = checker(norm)
    except Exception:  # noqa: BLE001
        return False
    if isinstance(res, (tuple, list)):
        return bool(res[0]) if res else False
    return bool(res)


def _effective_preferred_platforms(
    preferred_platforms: Iterable[str] = (),
    *,
    skip_cooled_down: bool = True,
) -> tuple[str, ...]:
    """Return CNHiFi netdisk platform preference order with ``baidu`` prioritized first."""
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in preferred_platforms or ():
        plat = _normalize_netdisk_platform(str(raw or ""))
        if not plat or plat in seen:
            continue
        if skip_cooled_down and _is_netdisk_provider_cooled_down(plat):
            continue
        seen.add(plat)
        ordered.append(plat)
    for plat in DEFAULT_CNHIFI_PLATFORM_ORDER:
        if plat in seen:
            continue
        if skip_cooled_down and _is_netdisk_provider_cooled_down(plat):
            continue
        seen.add(plat)
        ordered.append(plat)
    return tuple(ordered)


def _filter_and_order_mirrors(
    mirrors: Iterable[HiResNetdiskMirror],
    *,
    preferred_platforms: Iterable[str] = (),
) -> tuple[tuple[HiResNetdiskMirror, ...], tuple[str, ...], tuple[str, ...]]:
    """Filter out cooled-down netdisk providers and sort active mirrors with Baidu first."""
    effective_prefs = _effective_preferred_platforms(preferred_platforms, skip_cooled_down=True)
    pref_idx = {plat: idx for idx, plat in enumerate(effective_prefs)}
    active: list[tuple[int, int, HiResNetdiskMirror]] = []
    skipped: list[str] = []
    for pos, mirror in enumerate(mirrors or ()):
        plat = _infer_mirror_platform(mirror)
        if plat and _is_netdisk_provider_cooled_down(plat):
            skipped.append(plat)
            continue
        rank = pref_idx.get(plat, len(pref_idx) + 100)
        active.append((rank, pos, mirror))
    active.sort(key=lambda row: (row[0], row[1]))
    return tuple(row[2] for row in active), tuple(skipped), effective_prefs


def _is_explicit_cnhifi_target(track: object) -> bool:
    """Return True when *track* is an explicit CNHiFi object rather than a generic hub track."""
    if isinstance(track, (HiResAlbumDetail, CnHifiMasterEntry)):
        return True
    if isinstance(track, CatalogItem):
        return str(track.provider_id or "").strip().lower() in ("cnhifi_music", "cnhifi", "cnhires")
    if isinstance(track, FreeMusicTrack):
        return str(track.source or "").strip().lower() in ("cnhifi", "cnhires")
    if isinstance(track, dict):
        if isinstance(track.get("detail"), HiResAlbumDetail):
            return True
        src = str(track.get("source") or "").strip().lower()
        if src in ("cnhifi", "cnhires"):
            return True
        if not src and str(track.get("entry_id") or track.get("item_id") or "").strip():
            return True
    return False


def _detail_from_download_options(
    entry: CnHifiMasterEntry,
    options: Iterable[DownloadOption],
) -> tuple[HiResAlbumDetail | None, DownloadOption | None]:
    """Extract a direct lossless DownloadOption (if any) and a HiResAlbumDetail from provider.detail() options."""
    mirrors: list[HiResNetdiskMirror] = []
    audition_url = ""
    direct_lossless: DownloadOption | None = None
    spec_badge = entry.format_badge
    quality: AudioQuality | None = None

    for opt in options:
        if not isinstance(opt, DownloadOption):
            continue
        if opt.availability == "needs_auth":
            return None, None
        if opt.availability == "preview" and opt.url and not audition_url:
            audition_url = opt.url
            continue
        if opt.format == "netdisk" and opt.url:
            plat = ""
            pwd = ""
            unzip_pwd = ""
            for ev in opt.evidence or ():
                if ev.startswith("netdisk_platform:"):
                    plat = ev.split(":", 1)[1].strip()
                elif ev.startswith("netdisk_pwd:"):
                    pwd = ev.split(":", 1)[1].strip()
                elif ev.startswith("unzip_pwd:"):
                    unzip_pwd = ev.split(":", 1)[1].strip()
                elif ev.startswith("cnhifi:spec:") and not spec_badge:
                    spec_badge = ev.split("cnhifi:spec:", 1)[1].strip()
            plat = _normalize_netdisk_platform(plat)
            if not plat:
                host = (urlsplit(opt.url).hostname or "").lower()
                if "baidu" in host:
                    plat = "baidu"
                elif "quark" in host:
                    plat = "quark"
                elif "115" in host:
                    plat = "115"
                elif "123" in host:
                    plat = "pan123"
                elif "ali" in host:
                    plat = "aliyun"
                else:
                    plat = "netdisk"
            plat_label = opt.title.split("·", 1)[0].strip() if "·" in opt.title else plat
            mirrors.append(
                HiResNetdiskMirror(
                    platform=plat,
                    platform_label=plat_label,
                    url=opt.url,
                    access_code=pwd,
                    unzip_password=unzip_pwd,
                    note=opt.note,
                )
            )
            if quality is None and opt.quality is not None:
                quality = opt.quality
            continue
        if opt.availability == "public" and opt.url and direct_lossless is None:
            ext = MSB._extract_ext(opt.format or urlsplit(opt.url).path)
            if MSB.is_lossless_audio_ext(ext):
                direct_lossless = opt

    if quality is None and spec_badge:
        quality = parse_audio_spec(spec_badge)

    if not mirrors and not audition_url and direct_lossless is None:
        return None, None

    pref_order = {p: i for i, p in enumerate(DEFAULT_CNHIFI_PLATFORM_ORDER)}
    ordered_mirrors = tuple(
        sorted(
            mirrors,
            key=lambda m: pref_order.get(_infer_mirror_platform(m), len(pref_order) + 100),
        )
    )
    detail = HiResAlbumDetail(
        site_id="cnhires",
        item_id=entry.entry_id,
        title=entry.title,
        artist=entry.artist,
        cover_url=entry.cover_url,
        source_url=entry.source_url,
        spec_badge=spec_badge,
        quality=quality,
        audition_url=audition_url,
        mirrors=ordered_mirrors,
    )
    return detail, direct_lossless


class CnHifiDirectMasterBridge:
    """Cache-backed, strictly bounded bridge from CNHiFi masters to Music Hall & HedgedLosslessResolver."""

    def __init__(
        self,
        provider=None,
        *,
        settings=None,
        cinema_proxy=None,
        staging_dir: Path | None = None,
        search_timeout_s: float = DEFAULT_SEARCH_TIMEOUT_S,
        resolve_timeout_s: float = DEFAULT_RESOLVE_TIMEOUT_S,
        cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
        detail_cache_ttl_s: float = DEFAULT_DETAIL_CACHE_TTL_S,
        max_cache_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
        stream_resolver: Callable | None = None,
        list_files_fn: Callable | None = None,
        resolver_factory: Callable | None = None,
        http_range_get: Callable | None = None,
        download_fn: Callable | None = None,
        allow_audition_fallback: bool = False,
        include_offline_showcase: bool = True,
        auto_probe_on_hub_play: bool = False,
    ) -> None:
        self._provider = provider if provider is not None else CnhifiMusicProvider()
        self._custom_provider = provider is not None
        self._settings = settings
        self._cinema_proxy = cinema_proxy
        self._staging_dir = Path(staging_dir) if staging_dir is not None else None
        self._search_timeout_s = max(0.05, min(float(search_timeout_s), DEFAULT_SEARCH_TIMEOUT_S))
        self._resolve_timeout_s = max(0.05, float(resolve_timeout_s))
        self._cache_ttl_s = max(1.0, float(cache_ttl_s))
        self._detail_cache_ttl_s = max(1.0, float(detail_cache_ttl_s))
        self._max_cache_entries = max(4, int(max_cache_entries))
        self._stream_resolver = stream_resolver
        self._list_files_fn = list_files_fn
        self._resolver_factory = resolver_factory
        self._http_range_get = http_range_get
        self._download_fn = download_fn
        self._allow_audition_fallback = bool(allow_audition_fallback)
        self._include_offline_showcase = bool(include_offline_showcase)
        self._auto_probe_on_hub_play = bool(auto_probe_on_hub_play)

        self._lock = threading.RLock()
        self._search_cache: OrderedDict[str, tuple[float, list[CnHifiMasterEntry]]] = OrderedDict()
        self._showcase_cache: OrderedDict[str, tuple[float, list[CnHifiMasterEntry]]] = OrderedDict()
        self._detail_cache: OrderedDict[str, tuple[float, HiResAlbumDetail]] = OrderedDict()
        self._entry_index: OrderedDict[str, CnHifiMasterEntry] = OrderedDict()
        self._search_hits = 0
        self._search_misses = 0
        self._resolve_hits = 0
        self._resolve_misses = 0
        self._hub_probe_skips = 0
        self._cooldown_skips = 0

    @property
    def provider(self):
        return self._provider

    @property
    def auto_probe_on_hub_play(self) -> bool:
        return self._auto_probe_on_hub_play

    @auto_probe_on_hub_play.setter
    def auto_probe_on_hub_play(self, value: bool) -> None:
        self._auto_probe_on_hub_play = bool(value)

    def is_configured(self) -> bool:
        """Return True when CNHiFi provider/hooks can serve live master lookups without blocking offline."""
        if self._custom_provider or self._stream_resolver is not None:
            return True
        if isinstance(self._provider, CnhifiMusicProvider):
            if self._provider._fetch is not None:
                return True
            try:
                account = self._provider._active_account()
            except Exception:  # noqa: BLE001
                return False
            if account is None or not getattr(account, "logged_in", False):
                return False
            if float(getattr(account, "cooldown_remaining", 0.0) or 0.0) > 0.0:
                return False
            return True
        return True

    def clear_cache(self) -> None:
        with self._lock:
            self._search_cache.clear()
            self._showcase_cache.clear()
            self._detail_cache.clear()
            self._entry_index.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "search_cache_size": len(self._search_cache),
                "showcase_cache_size": len(self._showcase_cache),
                "detail_cache_size": len(self._detail_cache),
                "entry_index_size": len(self._entry_index),
                "search_hits": self._search_hits,
                "search_misses": self._search_misses,
                "resolve_hits": self._resolve_hits,
                "resolve_misses": self._resolve_misses,
                "hub_probe_skips": self._hub_probe_skips,
                "cooldown_skips": self._cooldown_skips,
            }

    def get_cached_entry(self, entry_id: str) -> CnHifiMasterEntry | None:
        key = str(entry_id or "").strip()
        if not key:
            return None
        with self._lock:
            hit = self._entry_index.get(key)
            if hit is not None:
                self._entry_index.move_to_end(key)
            return hit

    def _remember_entries(self, entries: Iterable[CnHifiMasterEntry]) -> None:
        max_idx = self._max_cache_entries * 8
        with self._lock:
            for entry in entries:
                self._entry_index[entry.entry_id] = entry
                self._entry_index.move_to_end(entry.entry_id)
                while len(self._entry_index) > max_idx:
                    self._entry_index.popitem(last=False)

    def _put_lru(self, cache: OrderedDict, key: str, value: object) -> None:
        with self._lock:
            cache[key] = (time.monotonic(), value)
            cache.move_to_end(key)
            while len(cache) > self._max_cache_entries:
                cache.popitem(last=False)

    def _get_lru(self, cache: OrderedDict, key: str, ttl_s: float):
        now = time.monotonic()
        with self._lock:
            row = cache.get(key)
            if row is None:
                return None
            ts, val = row
            if now - ts > ttl_s:
                cache.pop(key, None)
                return None
            cache.move_to_end(key)
            return val

    def _extract_entries_from_page(self, page_or_items: object, *, limit: int) -> list[CnHifiMasterEntry]:
        raw_items = getattr(page_or_items, "items", page_or_items)
        if raw_items is None or isinstance(raw_items, (str, bytes, dict)):
            return []
        out: list[CnHifiMasterEntry] = []
        seen: set[str] = set()
        for raw in raw_items:
            entry = _entry_from_raw(raw)
            if entry is None or entry.entry_id in seen:
                continue
            seen.add(entry.entry_id)
            out.append(entry)
            if len(out) >= limit:
                break
        return out

    def search_master_entries(
        self,
        query: str,
        *,
        limit: int = 12,
        stop=None,
        timeout_s: float | None = None,
    ) -> list[CnHifiMasterEntry]:
        """Search CNHiFi masters with bounded <=2.0s execution, cooperative cancel, and TTL RAM cache."""
        if _is_stopped(stop):
            return []
        clean_q = re.sub(r"\s+", " ", str(query or "")).strip()
        cap = max(0, int(limit or 0))
        if not clean_q or cap <= 0:
            return []

        cache_key = clean_q.casefold()
        cached = self._get_lru(self._search_cache, cache_key, self._cache_ttl_s)
        if cached is not None:
            with self._lock:
                self._search_hits += 1
            return list(cached[:cap])

        if not self.is_configured():
            return []

        search_fn = getattr(self._provider, "search", None)
        if not callable(search_fn):
            return []

        with self._lock:
            self._search_misses += 1

        eff_timeout = (
            min(float(timeout_s), DEFAULT_SEARCH_TIMEOUT_S)
            if timeout_s is not None
            else self._search_timeout_s
        )
        fetch_limit = max(cap, 12)

        def _invoke(cancel_cb: Callable[[], bool]):
            return _call_with_accepted_kwargs(
                search_fn,
                clean_q,
                limit=fetch_limit,
                cancel=cancel_cb,
                stop=cancel_cb,
                timeout=eff_timeout,
            )

        ok, res, reason = _run_bounded(_invoke, timeout_s=eff_timeout, stop=stop)
        if not ok or res is None:
            if reason and reason not in ("cancelled", "timeout"):
                _log.debug("CNHiFi master search failed: %s", reason)
            return []

        entries = self._extract_entries_from_page(res, limit=fetch_limit)
        if entries:
            self._remember_entries(entries)
            self._put_lru(self._search_cache, cache_key, entries)
        elif not getattr(res, "warnings", ()):
            # Cache legitimate empty search responses briefly so repeated queries stay instant
            self._put_lru(self._search_cache, cache_key, [])
        return entries[:cap]

    def search_master_tracks(
        self,
        query: str,
        *,
        limit: int = 12,
        stop=None,
        timeout_s: float | None = None,
    ) -> list[FreeMusicTrack]:
        """Search CNHiFi masters and return Music Hall ``FreeMusicTrack`` items."""
        entries = self.search_master_entries(query, limit=limit, stop=stop, timeout_s=timeout_s)
        return [entry.to_free_music_track() for entry in entries]

    def featured_master_showcase(
        self,
        *,
        limit: int = 12,
        category: str = "latest",
        stop=None,
        timeout_s: float | None = None,
    ) -> list[CnHifiMasterEntry]:
        """Return featured 24-bit/96k-192kHz & DSD64/128/256 masters for the Music Hall showcase."""
        if _is_stopped(stop):
            return []
        cap = max(0, int(limit or 0))
        if cap <= 0:
            return []
        cat_key = str(category or "latest").strip().lower() or "latest"

        cached = self._get_lru(self._showcase_cache, cat_key, self._cache_ttl_s)
        if cached is not None:
            return list(cached[:cap])

        entries: list[CnHifiMasterEntry] = []
        browse_fn = getattr(self._provider, "browse", None)
        if self.is_configured() and callable(browse_fn):
            eff_timeout = (
                min(float(timeout_s), DEFAULT_SEARCH_TIMEOUT_S)
                if timeout_s is not None
                else self._search_timeout_s
            )

            def _invoke(cancel_cb: Callable[[], bool]):
                return _call_with_accepted_kwargs(
                    browse_fn,
                    category=cat_key,
                    limit=max(cap, 12),
                    cancel=cancel_cb,
                    stop=cancel_cb,
                    timeout=eff_timeout,
                )

            ok, res, reason = _run_bounded(_invoke, timeout_s=eff_timeout, stop=stop)
            if ok and res is not None:
                entries = self._extract_entries_from_page(res, limit=max(cap, 12))
            elif reason and reason not in ("cancelled", "timeout"):
                _log.debug("CNHiFi master showcase browse failed: %s", reason)

        if _is_stopped(stop):
            return []

        if entries:
            self._remember_entries(entries)
            self._put_lru(self._showcase_cache, cat_key, entries)
            return entries[:cap]

        if not self._include_offline_showcase:
            return []

        fallback = list(BUILTIN_MASTER_SHOWCASE)
        if cat_key == "dsd":
            fallback = [e for e in fallback if e.is_dsd]
        elif cat_key in ("hires24", "24bit", "pcm"):
            fallback = [e for e in fallback if not e.is_dsd and e.bit_depth >= 24]
        self._remember_entries(fallback)
        return fallback[:cap]

    def _pick_matching_entry(
        self,
        title: str,
        artist: str,
        candidates: Iterable[CnHifiMasterEntry],
    ) -> CnHifiMasterEntry | None:
        want_title = _normalize_match_key(title)
        want_artist = _normalize_match_key(artist)
        if not want_title:
            return None

        best: tuple[tuple[int, int, int, int], CnHifiMasterEntry] | None = None
        for cand in candidates:
            ct = _normalize_match_key(cand.title)
            ca = _normalize_match_key(cand.artist)
            calb = _normalize_match_key(cand.album)
            if not ct:
                continue
            if ct == want_title or calb == want_title:
                title_score = 3
            elif want_title in ct or ct in want_title:
                title_score = 2
            elif want_title in calb:
                title_score = 1
            else:
                continue

            artist_score = 0
            if want_artist:
                if ca == want_artist:
                    artist_score = 3
                elif want_artist in ca or ca in want_artist or want_artist in ct:
                    artist_score = 2
                elif ca:
                    artist_score = -1

            if title_score == 1 and artist_score < 0:
                continue
            rank = (title_score, artist_score, int(cand.is_dsd), cand.sample_rate_hz)
            if best is None or rank > best[0]:
                best = (rank, cand)
        return best[1] if best is not None else None

    def _fetch_detail_for_entry(
        self,
        entry: CnHifiMasterEntry,
        *,
        stop=None,
        timeout_s: float,
    ) -> tuple[HiResAlbumDetail | None, DownloadOption | None]:
        cached_detail = self._get_lru(self._detail_cache, entry.entry_id, self._detail_cache_ttl_s)
        if cached_detail is not None:
            return cached_detail, None

        detail_fn = getattr(self._provider, "detail", None)
        if not callable(detail_fn):
            return None, None
        item = entry.to_catalog_item()

        def _invoke(cancel_cb: Callable[[], bool]):
            return _call_with_accepted_kwargs(
                detail_fn,
                item,
                cancel=cancel_cb,
                stop=cancel_cb,
                timeout=timeout_s,
            )

        ok, raw_detail, reason = _run_bounded(_invoke, timeout_s=timeout_s, stop=stop)
        if not ok or raw_detail is None:
            if reason and reason not in ("cancelled", "timeout"):
                _log.debug("CNHiFi detail lookup failed for %s: %s", entry.entry_id, reason)
            return None, None

        if isinstance(raw_detail, HiResAlbumDetail):
            self._put_lru(self._detail_cache, entry.entry_id, raw_detail)
            return raw_detail, None
        if isinstance(raw_detail, (bytes, str)):
            try:
                parsed = parse_album_detail_with_template(raw_detail, item=item, template=CNHIRES_TEMPLATE)
                self._put_lru(self._detail_cache, entry.entry_id, parsed)
                return parsed, None
            except Exception as exc:  # noqa: BLE001
                _log.debug("CNHiFi detail HTML parse failed: %s", exc)
                return None, None
        if isinstance(raw_detail, (list, tuple)):
            detail, direct_opt = _detail_from_download_options(entry, raw_detail)
            if detail is not None and (detail.mirrors or detail.audition_url):
                self._put_lru(self._detail_cache, entry.entry_id, detail)
            return detail, direct_opt
        return None, None

    def _stream_from_direct_option(
        self,
        entry: CnHifiMasterEntry,
        opt: DownloadOption,
    ) -> CnHifiResolvedStream | None:
        raw_url = str(opt.url or "").strip()
        if not _is_valid_playable_url(raw_url):
            return None
        ext = MSB._extract_ext(opt.format or urlsplit(raw_url).path)
        codec = MSB._normalize_audio_codec_from_ext(ext) or "flac"
        mime = opt.mime or MSB.mime_type_for_audio_ext(ext)
        force_wav = ext in MSB.FFMPEG_WAV_TRANSCODE_EXTS
        play_url = raw_url
        if self._cinema_proxy is not None:
            play_url = MSB._register_with_cinema_proxy(
                self._cinema_proxy,
                raw_url,
                headers={},
                force_ffmpeg_wav=force_wav,
                ext=ext,
            )
        spec = parse_master_spec_from_title(f"{entry.format_badge} {opt.title}")
        is_dsd = bool(entry.is_dsd or codec == "dsd" or spec["is_dsd"])
        sr = entry.sample_rate_hz or int(getattr(opt.quality, "sample_rate", 0) or 0) or int(spec["sample_rate_hz"])
        bd = entry.bit_depth or int(getattr(opt.quality, "bit_depth", 0) or 0) or int(spec["bit_depth"])
        dsd_lbl = entry.dsd_rate_label or str(spec["dsd_rate_label"] or "") or (_dsd_label_from_hz(sr) if is_dsd else "")
        if is_dsd:
            actual_q = "dsd_master"
            badge = dsd_lbl or "DSD"
        elif bd >= 24 or sr > 48000:
            actual_q = "hires"
            badge = entry.format_badge or f"{codec.upper()} {bd}bit/{_format_khz(sr)}".strip()
        else:
            actual_q = "lossless"
            badge = entry.format_badge or f"无损 {codec.upper()}"
        return CnHifiResolvedStream(
            url=play_url,
            actual_quality=actual_q,
            badge_text=badge,
            codec=codec,
            source="cnhifi",
            source_label="CNHiFi 母带",
            fallback_used=False,
            mode="direct_lossless",
            mime=mime,
            sample_rate_hz=sr,
            bit_depth=bd,
            is_dsd=is_dsd,
            dsd_rate_label=dsd_lbl,
            force_ffmpeg_wav=force_wav,
        )

    def _stream_from_bridge_result(
        self,
        res: dict[str, object],
        *,
        entry: CnHifiMasterEntry | None = None,
        detail: HiResAlbumDetail | None = None,
    ) -> CnHifiResolvedStream | None:
        mode = str(res.get("mode") or "")
        if mode == "unavailable":
            return None
        if mode == "audition_fallback" and not self._allow_audition_fallback:
            return None
        stream_url = str(res.get("stream_url") or "").strip()
        if not _is_valid_playable_url(stream_url):
            return None

        track_info = res.get("track") if isinstance(res.get("track"), dict) else {}
        ext = MSB._extract_ext(str(track_info.get("ext") or track_info.get("name") or urlsplit(stream_url).path))
        codec = MSB._normalize_audio_codec_from_ext(ext)
        qual = res.get("quality")
        if not codec and qual is not None:
            codec = str(getattr(qual, "codec", "") or "").lower()
        codec = codec or ("mp3" if mode == "audition_fallback" else "flac")
        mime = str(res.get("mime") or track_info.get("mime") or MSB.mime_type_for_audio_ext(ext or codec))

        spec_hint = " ".join(
            part
            for part in (
                entry.format_badge if entry is not None else "",
                detail.spec_badge if detail is not None else "",
                str(getattr(qual, "label", "") or ""),
                detail.title if detail is not None else "",
            )
            if part
        )
        spec = parse_master_spec_from_title(spec_hint)

        is_dsd = bool(
            codec == "dsd"
            or ext in ("dsf", "dff")
            or (entry is not None and entry.is_dsd)
            or spec["is_dsd"]
        )
        sr = int(
            res.get("sample_rate")
            or (getattr(qual, "sample_rate", 0) or 0)
            or (entry.sample_rate_hz if entry is not None else 0)
            or spec["sample_rate_hz"]
            or 0
        )
        bd = int(
            res.get("bit_depth")
            or (getattr(qual, "bit_depth", 0) or 0)
            or (entry.bit_depth if entry is not None else 0)
            or spec["bit_depth"]
            or 0
        )
        if is_dsd:
            bd = 1
            dsd_lbl = (
                (entry.dsd_rate_label if entry is not None else "")
                or str(spec["dsd_rate_label"] or "")
                or _dsd_label_from_hz(sr)
                or "DSD64"
            )
            if sr <= 0:
                mult_m = _DSD_MULT_RE.search(dsd_lbl)
                sr = _DSD_MULTIPLIER_TO_RATE.get(int(mult_m.group(1)), 2822400) if mult_m else 2822400
        else:
            dsd_lbl = ""

        fallback_used = mode == "audition_fallback"
        if fallback_used:
            actual_q = "standard"
            badge = "CNHiFi 试听"
        elif is_dsd:
            actual_q = "dsd_master"
            badge = (entry.format_badge if entry is not None and entry.is_dsd and entry.format_badge else dsd_lbl)
        elif bd >= 24 or sr > 48000:
            actual_q = "hires"
            badge = (
                (entry.format_badge if entry is not None and entry.format_badge else "")
                or (detail.spec_badge if detail is not None and detail.spec_badge else "")
                or (f"{codec.upper()} {bd}bit/{_format_khz(sr)}" if bd > 0 and sr > 0 else f"Hi-Res {codec.upper()}")
            )
        else:
            actual_q = "lossless"
            badge = (
                (entry.format_badge if entry is not None and entry.format_badge else "")
                or f"无损 {codec.upper()}"
            )

        raw_hdrs = res.get("headers") if isinstance(res.get("headers"), dict) else {}
        hdrs_tuple = tuple((str(k), str(v)) for k, v in raw_hdrs.items())
        return CnHifiResolvedStream(
            url=stream_url,
            actual_quality=actual_q,
            badge_text=badge,
            codec=codec,
            source="cnhifi",
            source_label="CNHiFi 母带",
            fallback_used=fallback_used,
            mode=mode,
            mime=mime,
            sample_rate_hz=sr,
            bit_depth=bd,
            is_dsd=is_dsd,
            dsd_rate_label=dsd_lbl,
            local_path=str(res.get("local_path") or ""),
            headers=hdrs_tuple,
            platform=str(res.get("platform") or ""),
            force_ffmpeg_wav=bool(res.get("force_ffmpeg_wav")),
        )

    def resolve_master_stream(
        self,
        track,
        quality: str = "hires",
        *,
        track_index: int = 0,
        preferred_platforms: Iterable[str] = (),
        stop=None,
        timeout_s: float | None = None,
        explicit_cnhifi_request: bool = False,
    ) -> CnHifiResolvedStream | None:
        """Resolve a playable ``music_stream_bridge`` stream / ``ResolvedStream`` for *track*, or ``None`` fast."""
        _ = quality
        if _is_stopped(stop) or track is None:
            return None

        if not (bool(explicit_cnhifi_request) or self._auto_probe_on_hub_play or _is_explicit_cnhifi_target(track)):
            with self._lock:
                self._hub_probe_skips += 1
            return None

        deadline = time.monotonic() + (
            max(0.05, float(timeout_s)) if timeout_s is not None else self._resolve_timeout_s
        )
        detail: HiResAlbumDetail | None = None
        entry: CnHifiMasterEntry | None = None
        direct_opt: DownloadOption | None = None

        # 1. Inspect caller input shape
        if isinstance(track, HiResAlbumDetail):
            detail = track
        elif isinstance(track, CnHifiMasterEntry):
            entry = track
        elif isinstance(track, CatalogItem):
            entry = _entry_from_raw(track)
        elif isinstance(track, FreeMusicTrack):
            if str(track.source or "").lower() == "cnhifi" and track.rid:
                entry = self.get_cached_entry(track.rid) or _entry_from_raw(
                    {
                        "entry_id": track.rid,
                        "title": track.title,
                        "artist": track.artist,
                        "album": track.album,
                        "format_badge": track.quality_hint,
                        "cover_url": track.cover_url,
                    }
                )
            else:
                if not self.is_configured():
                    with self._lock:
                        self._resolve_misses += 1
                    return None
                rem = deadline - time.monotonic()
                if rem <= 0.02 or _is_stopped(stop):
                    return None
                search_q = f"{track.artist} {track.title}".strip() or track.title
                cands = self.search_master_entries(
                    search_q,
                    limit=6,
                    stop=stop,
                    timeout_s=min(rem, self._search_timeout_s),
                )
                entry = self._pick_matching_entry(track.title, track.artist, cands)
        elif isinstance(track, dict):
            if isinstance(track.get("detail"), HiResAlbumDetail):
                detail = track["detail"]
            else:
                entry = _entry_from_raw(track)
                if entry is None and track.get("title"):
                    if not self.is_configured():
                        with self._lock:
                            self._resolve_misses += 1
                        return None
                    rem = deadline - time.monotonic()
                    if rem <= 0.02 or _is_stopped(stop):
                        return None
                    t_str = str(track.get("title") or "").strip()
                    a_str = str(track.get("artist") or "").strip()
                    cands = self.search_master_entries(
                        f"{a_str} {t_str}".strip(),
                        limit=6,
                        stop=stop,
                        timeout_s=min(rem, self._search_timeout_s),
                    )
                    entry = self._pick_matching_entry(t_str, a_str, cands)

        if detail is None and entry is None:
            with self._lock:
                self._resolve_misses += 1
            return None

        # Fast offline bail-out: never block when default provider isn't logged in and no detail/hooks supplied
        has_bridge_hooks = any(
            hook is not None
            for hook in (self._stream_resolver, self._list_files_fn, self._resolver_factory, self._http_range_get)
        )
        if detail is None and not self.is_configured() and not has_bridge_hooks:
            with self._lock:
                self._resolve_misses += 1
            return None

        # 2. Fetch detail if we only have an entry
        if detail is None and entry is not None:
            rem = deadline - time.monotonic()
            if rem <= 0.02 or _is_stopped(stop):
                return None
            detail, direct_opt = self._fetch_detail_for_entry(entry, stop=stop, timeout_s=rem)

        if direct_opt is not None and entry is not None:
            direct_stream = self._stream_from_direct_option(entry, direct_opt)
            if direct_stream is not None:
                with self._lock:
                    self._resolve_hits += 1
                return direct_stream

        if detail is None:
            with self._lock:
                self._resolve_misses += 1
            return None

        original_had_mirrors = bool(detail.mirrors)
        active_mirrors, skipped_cooled, effective_prefs = _filter_and_order_mirrors(
            detail.mirrors,
            preferred_platforms=preferred_platforms,
        )
        if skipped_cooled:
            with self._lock:
                self._cooldown_skips += len(skipped_cooled)
            _log.debug("CNHiFi bridge skipped cooled-down netdisk providers: %s", ",".join(skipped_cooled))

        if original_had_mirrors and not active_mirrors and not (self._allow_audition_fallback and detail.audition_url):
            with self._lock:
                self._resolve_misses += 1
            return None

        if not active_mirrors and not (self._allow_audition_fallback and detail.audition_url) and self._stream_resolver is None:
            with self._lock:
                self._resolve_misses += 1
            return None

        if active_mirrors != detail.mirrors:
            detail = replace(detail, mirrors=active_mirrors)

        # 3. Resolve playable HTTP Range / cached lossless URL via music_stream_bridge
        rem = deadline - time.monotonic()
        if rem <= 0.02 or _is_stopped(stop):
            return None

        def _invoke_bridge(cancel_cb: Callable[[], bool]):
            if callable(self._stream_resolver):
                return _call_with_accepted_kwargs(
                    self._stream_resolver,
                    detail,
                    track_index=track_index,
                    preferred_platforms=effective_prefs,
                    allow_audition_fallback=self._allow_audition_fallback,
                    settings=self._settings,
                    cinema_proxy=self._cinema_proxy,
                    staging_dir=self._staging_dir,
                    stop=cancel_cb,
                )
            return MSB.resolve_direct_hires_stream(
                detail,
                track_index=track_index,
                preferred_platforms=effective_prefs,
                allow_audition_fallback=self._allow_audition_fallback,
                settings=self._settings,
                cinema_proxy=self._cinema_proxy,
                staging_dir=self._staging_dir,
                stop=cancel_cb,
                list_files_fn=self._list_files_fn,
                resolver_factory=self._resolver_factory,
                http_range_get=self._http_range_get,
                download_fn=self._download_fn,
            )

        ok, bridge_res, reason = _run_bounded(_invoke_bridge, timeout_s=rem, stop=stop)
        if not ok or bridge_res is None:
            if reason and reason not in ("cancelled", "timeout"):
                _log.debug("CNHiFi stream bridge resolve failed: %s", reason)
            with self._lock:
                self._resolve_misses += 1
            return None

        if isinstance(bridge_res, ResolvedStream):
            with self._lock:
                self._resolve_hits += 1
            return bridge_res  # type: ignore[return-value]

        if isinstance(bridge_res, dict):
            resolved = self._stream_from_bridge_result(bridge_res, entry=entry, detail=detail)
            if resolved is not None:
                with self._lock:
                    self._resolve_hits += 1
                return resolved

        with self._lock:
            self._resolve_misses += 1
        return None

    def as_lossless_resolver(
        self,
        *,
        explicit_cnhifi_request: bool = False,
    ) -> Callable[..., CnHifiResolvedStream | None]:
        """Return a pluggable callback compatible with ``HedgedLosslessResolver.register_extra_lossless_resolver``.

        Defaults to a zero-I/O no-op (returning ``None`` immediately) unless
        ``auto_probe_on_hub_play=True`` on this bridge or ``explicit_cnhifi_request=True``
        is supplied, guaranteeing normal Music Hall, 猜你喜欢, Search, and Radio playback
        never trigger Baidu/Quark/115 netdisk probes.
        """
        bound_explicit = bool(explicit_cnhifi_request)

        def _resolver(
            track,
            quality: str = "hires",
            *,
            stop=None,
            explicit_cnhifi_request: bool = False,
        ) -> CnHifiResolvedStream | None:
            is_explicit = bound_explicit or bool(explicit_cnhifi_request)
            if not is_explicit and not self._auto_probe_on_hub_play:
                with self._lock:
                    self._hub_probe_skips += 1
                return None
            return self.resolve_master_stream(
                track,
                quality=quality,
                stop=stop,
                explicit_cnhifi_request=is_explicit,
            )

        return _resolver


__all__ = [
    "BUILTIN_MASTER_SHOWCASE",
    "CnHifiDirectMasterBridge",
    "CnHifiMasterEntry",
    "CnHifiResolvedStream",
    "DEFAULT_CACHE_TTL_S",
    "DEFAULT_CNHIFI_PLATFORM_ORDER",
    "DEFAULT_RESOLVE_TIMEOUT_S",
    "DEFAULT_SEARCH_TIMEOUT_S",
    "parse_master_spec_from_title",
]
