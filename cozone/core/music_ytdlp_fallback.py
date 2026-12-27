"""Universal zero-fail full-track audio fallback powered by in-process yt_dlp + Bilibili Hi-Res.

Resolves playable full-length audio streams when primary domestic lossless music clusters
miss or are region-locked:

1. Query 1 (YouTube Official Audio): ``ytsearch2:{artist} {title} Official Audio`` with smart
   candidate scoring that rejects ``< 65s`` shorts/previews as well as karaoke, cover,
   reaction, and tutorial noise, while allowing extended durations up to 3600s+ for
   classical symphonies and concertos (e.g. Mahler Symphony No. 5).
2. Query 2 (Bilibili Hi-Res / DASH Audio): ``bilisearch2:{artist} {title} Hi-Res 无损``
   (run in parallel with Query 1 for Chinese / audiophile tracks, or as automatic fallback
   otherwise, with direct :class:`BilibiliMusicProvider` backup if ``bilisearch`` errors).
   All Bilibili CDN URLs are automatically wrapped via
   :func:`cozone.core.bilibili_music_provider.ensure_bili_header_proxy_url` so
   ``QMediaPlayer`` and FFmpeg stream Bilibili DASH audio with zero HTTP 403 errors.
3. Thread-safe in-memory resolution cache (20-minute TTL, bounded 256-entry LRU) so
   re-selecting a track starts instantaneously.
"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
import math
import re
import threading
import time
from typing import Any, Callable
import unicodedata
from urllib.parse import urlsplit

class _LazyYtDlpProxy:
    """Zero-startup-cost proxy that imports ``yt_dlp`` only on first attribute access.

    Keeps GUI/module import free of ``yt_dlp`` (~277 ms / ~40 MB) while remaining
    100% compatible with ``monkeypatch.setattr(module.yt_dlp, "YoutubeDL", ...)``.
    """

    def __init__(self) -> None:
        object.__setattr__(self, "_mod", None)

    def _load(self) -> Any:
        mod = object.__getattribute__(self, "_mod")
        if mod is None:
            import yt_dlp as _yt_dlp

            mod = _yt_dlp
            object.__setattr__(self, "_mod", mod)
        return mod

    def __getattr__(self, name: str) -> Any:
        return getattr(self._load(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        # Store overrides on the proxy itself so pytest monkeypatch.undo() never
        # deletes attributes from the real yt_dlp module.
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        object.__delattr__(self, name)


yt_dlp: Any = _LazyYtDlpProxy()

from .bilibili_music_provider import (
    BILI_AUDIO_ID_320K,
    BILI_AUDIO_ID_DOLBY,
    BILI_AUDIO_ID_HIRES_FLAC,
    BilibiliMusicProvider,
    ensure_bili_header_proxy_url,
    extract_bili_ytdlp_audio_stream,
    is_bili_cdn_url,
    is_bili_header_proxy_url_active,
    is_safe_public_media_url,
)
from .live_catalog import PublicHTTPURLError, validate_public_http_url

MIN_FULL_TRACK_DURATION_S: int = 65
MAX_STANDARD_DURATION_S: int = 1200
MAX_CLASSICAL_DURATION_S: int = 5400
FALLBACK_CACHE_TTL_S: float = 20 * 60.0
FALLBACK_CACHE_MAX_ENTRIES: int = 256
DEFAULT_SOCKET_TIMEOUT_S: float = 3.5

_STRONG_MATCH_SCORE_THRESHOLD: float = 70.0
_MIN_ACCEPTABLE_SCORE: float = 10.0

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")

# Compact Traditional -> Simplified Chinese map covering common music/artist titles
# (e.g. 大魚 -> 大鱼, 唱片版, 鄧麗君 -> 邓丽君, 周杰倫 -> 周杰伦, 陳奕迅 -> 陈奕迅).
_T2S_TABLE = str.maketrans(
    "魚愛夢風雲聲聽樂淚說為這來時間後無損華國粵經典錄專輯場現雙飛開關門問紅藍綠黃點線萬億歲遠離別錯過還讓給從對會個們見東長廣慶歡邊鳥馬龍鳳櫻煙燈書畫詞詩語話記憶島陽陰電視頻試驗實體發燒環繞節奏琴鋼獨齊陳張劉楊趙吳鄭孫謝鄧許譚羅梁葉蘇盧蔣韓馮蕭鍾麥歐區偉傑倫榮學麗韻凱輝駒強賢嫻蓮儀蔚艷鋒澤駿瑤潔瑋軒",
    "鱼爱梦风云声听乐泪说为这来时间后无损华国粤经典录专辑场现双飞开关门问红蓝绿黄点线万亿岁远离别错过还让给从对会个们见东长广庆欢边鸟马龙凤樱烟灯书画词诗语话记忆岛阳阴电视频试验实体发烧环绕节奏琴钢独齐陈张刘杨赵吴郑孙谢邓许谭罗梁叶苏卢蒋韩冯萧钟麦欧区伟杰伦荣学丽韵凯辉驹强贤娴莲仪蔚艳锋泽骏瑶洁玮轩",
)

_CLASSICAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:"
        r"symphon(?:y|ie|ies)|concerto|sonat[ae]|nocturne|pr[eé]lude|requiem|overture|"
        r"etude|[eé]tude|quartet|quintet|sextet|octet|rhapsody|cantata|oratorio|opera|"
        r"adagio|allegro|andante|largo|presto|scherzo|minuet|bol[eé]ro|fantasia|fugue|"
        r"opus|op\.|bwv|kv\.?|k\.\s*\d+|hob\.|rv\.?\s*\d+|"
        r"mahler|beethoven|mozart|bach|chopin|tchaikovsky|brahms|debussy|ravel|"
        r"vivaldi|rachmanin(?:off|ov)|schubert|schumann|dvo[rř][aá]k|shostakovich|"
        r"stravinsky|wagner|verdi|puccini|handel|haydn|liszt|mendelssohn|sibelius|"
        r"elgar|holst|prokofiev|bruckner|berlioz|strauss|paganini|satie|bart[oó]k|"
        r"philharmonic|symphony orchestra|sinfonie"
        r")\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:交响曲|交響曲|协奏曲|協奏曲|奏鸣曲|奏鳴曲|夜曲|前奏曲|安魂曲|序曲|狂想曲|赋格|賦格|组曲|組曲|"
        r"弦乐四重奏|马勒|馬勒|贝多芬|貝多芬|莫扎特|巴赫|肖邦|蕭邦|柴可夫斯基|勃拉姆斯|德彪西|拉威尔|拉威爾|维瓦尔第|拉赫玛尼诺夫|舒伯特|舒曼|德沃夏克|肖斯塔科维奇|瓦格纳|威尔第|普契尼|海顿|李斯特|西贝柳斯)"
    ),
)

_CHINESE_AUDIOPHILE_RE = re.compile(
    r"(?:hi-?res|hires|无损|無損|母带|母帶|发烧|發燒|试音|試音|flac|dsd|hifi|"
    r"周深|蔡琴|王菲|陈奕迅|周杰伦|林俊杰|邓丽君|张学友|赵鹏|童丽|区瑞强|陈百强|李宗盛|beyond|毛不易|邓紫棋)",
    re.IGNORECASE,
)

# Hard-rejected noise markers (unless explicitly present in the user's query).
_HARD_NOISE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("karaoke", re.compile(r"(?:\bkaraoke\b|卡拉\s*ok|\boff\s*vocal\b|\bno\s*vocal\b|\bbacking\s*track\b|纯伴奏|伴奏版?|消音版?)", re.IGNORECASE)),
    ("instrumental", re.compile(r"(?:\binstrumental\b|纯音乐版)", re.IGNORECASE)),
    ("cover", re.compile(r"(?:\bcover(?:ed|s)?\b|翻唱|弹唱|自弹自唱|钢琴翻弹|吉他弹唱|fingerstyle)", re.IGNORECASE)),
    ("reaction", re.compile(r"(?:\breact(?:ion|s|ing)?\b|初听反应|初次反应|反应视频|乐评解说|听歌反应)", re.IGNORECASE)),
    ("tutorial", re.compile(r"(?:\btutorial\b|\blesson\b|\bhow\s+to\s+play\b|\bsynthesia\b|\bchords?\s+tutorial\b|\bguitar\s+tabs?\b|教学视频|指弹教学|钢琴教学|吉他教学|教程|扒谱)", re.IGNORECASE)),
    ("shorts", re.compile(r"(?:#shorts\b|\bshort\s+clip\b|\btiktok\s+version\b|\b1\s*hour\b|\b10\s*hours?\b|1小时循环|循环播放\d+小时)", re.IGNORECASE)),
)

# Soft penalties (demoted below studio/official audio, not hard-rejected on their own).
_SOFT_NOISE_PENALTIES: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("remix", re.compile(r"(?:\bremix\b|\bmashup\b|\bbootleg\b|\bnightcore\b|\bslowed\b|\bsped\s*up\b|\b8d\s*audio\b|3d环绕|dj版|dj舞曲|慢摇|加速版|降调版|升调版)", re.IGNORECASE), 60.0),
    ("speaker_rec", re.compile(r"(?:录音棚大声听|试音室|音箱实录|音响实录|功放音箱|车载试音|现场实拍|饭拍|\bfancam\b|直拍|\bteaser\b|\btrailer\b|\bpreview\b|\bsnippet\b|预告|试听)", re.IGNORECASE), 65.0),
    ("live", re.compile(r"(?:\blive\b|\bunplugged\b|现场版?|演唱会|音乐节|震撼全场|纯享版|舞台|晚会|春晚)", re.IGNORECASE), 18.0),
)

_STUDIO_EXACT_RE = re.compile(
    r"(?:\bofficial\s+audio\b|唱片版|录音室版|官方音频|官方原版|studio\s+version|provided\s+to\s+youtube)",
    re.IGNORECASE,
)

_OFFICIAL_AUDIO_RE = re.compile(
    r"(?:\bofficial\s+audio\b|\bofficial\s+lyric\b|\bofficial\s+music\b|\bofficial\b|"
    r"唱片版|录音室版|原版|官方音频|官方原版|完整版|provided\s+to\s+youtube|\bvevo\b)",
    re.IGNORECASE,
)

_OFFICIAL_LABEL_CHANNELS: frozenset[str] = frozenset({
    "hybe labels",
    "ador",
    "smtown",
    "jyp entertainment",
    "yg entertainment",
    "stone music entertainment",
    "1thek",
    "sony music",
    "universal music",
    "warner music",
    "atlantic records",
    "deutsche grammophon",
    "decca classics",
    "sony classical",
})

_UPGRADE_HTTPS_THUMB_HOSTS = (
    ".hdslb.com",
    ".ytimg.com",
    ".ggpht.com",
    ".googleusercontent.com",
)


class _NullYtdlpLogger:
    """Silent logger preventing yt_dlp from printing to stdout/stderr."""

    def debug(self, msg: str) -> None:
        return None

    def info(self, msg: str) -> None:
        return None

    def warning(self, msg: str) -> None:
        return None

    def error(self, msg: str) -> None:
        return None


def _is_stopped(stop: Callable[[], bool] | None) -> bool:
    return bool(callable(stop) and stop())


def _normalize_text(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).translate(_T2S_TABLE)
    return _WHITESPACE_RE.sub(" ", text).strip().casefold()


def _compact_alnum(value: object) -> str:
    return _NON_ALNUM_RE.sub("", _normalize_text(value))


def _text_tokens(value: object) -> list[str]:
    norm = _normalize_text(value)
    if not norm:
        return []
    raw_tokens = [tok for tok in _NON_ALNUM_RE.split(norm) if tok]
    tokens: list[str] = []
    for tok in raw_tokens:
        if _CJK_CHAR_RE.search(tok) and len(tok) > 1:
            tokens.append(tok)
            for ch in tok:
                if _CJK_CHAR_RE.match(ch):
                    tokens.append(ch)
        else:
            tokens.append(tok)
    return tokens


def _normalize_cover_url(entry: dict[str, Any]) -> str:
    cand = entry.get("thumbnail")
    if not isinstance(cand, str) or not cand.strip():
        thumbs = entry.get("thumbnails")
        if isinstance(thumbs, list):
            for row in reversed(thumbs):
                if isinstance(row, dict) and isinstance(row.get("url"), str) and row["url"].strip():
                    cand = row["url"].strip()
                    break
    if not isinstance(cand, str):
        return ""
    url = cand.strip()
    if not url or len(url) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    host = parts.hostname.rstrip(".").lower()
    if parts.scheme == "http" and any(host.endswith(suf) for suf in _UPGRADE_HTTPS_THUMB_HOSTS):
        url = "https://" + url[len("http://"):]
    return url


def _sanitize_public_headers(raw_headers: object) -> dict[str, str]:
    if not isinstance(raw_headers, dict):
        return {}
    out: dict[str, str] = {}
    for key in ("Referer", "User-Agent", "Origin"):
        for k, v in raw_headers.items():
            if isinstance(k, str) and k.lower() == key.lower() and isinstance(v, str):
                val = v.strip()
                if val and len(val) <= 1024 and not any(ord(c) < 32 or ord(c) == 127 for c in val):
                    out[key] = val
                    break
    return out


def is_classical_query(title: str, artist: str = "", duration_hint_s: int = 0) -> bool:
    """Return True if the query appears to be classical/symphonic or long-form (>= 600s)."""
    try:
        if int(duration_hint_s or 0) >= 600:
            return True
    except (TypeError, ValueError):
        pass
    combined = f"{artist} {title}".strip()
    if not combined:
        return False
    return any(pat.search(combined) for pat in _CLASSICAL_PATTERNS)


def is_chinese_audiophile_query(title: str, artist: str = "") -> bool:
    """Return True if the query is Chinese or audiophile-oriented (runs Bilibili in parallel)."""
    combined = f"{artist} {title}".strip()
    if not combined:
        return False
    return bool(_CJK_CHAR_RE.search(combined) or _CHINESE_AUDIOPHILE_RE.search(combined))


def build_ytdlp_options(
    *,
    proxy: str | None = None,
    socket_timeout: float = DEFAULT_SOCKET_TIMEOUT_S,
) -> dict[str, Any]:
    """Build standard in-process yt_dlp.YoutubeDL options for audio-only metadata resolution."""
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "format": "bestaudio[acodec!=none]/bestaudio/best",
        "socket_timeout": max(1.0, float(socket_timeout)),
        "extract_flat": False,
        "logger": _NullYtdlpLogger(),
        "retries": 1,
        "extractor_retries": 1,
    }
    clean_proxy = str(proxy or "").strip()
    if clean_proxy:
        opts["proxy"] = clean_proxy
    return opts


def _is_entry_bilibili(entry: dict[str, Any], source_hint: str = "") -> bool:
    if source_hint.lower() in ("bili", "bilibili"):
        return True
    for key in ("extractor", "extractor_key", "ie_key"):
        val = str(entry.get(key) or "").lower()
        if "bili" in val:
            return True
    webpage = str(entry.get("webpage_url") or "")
    if "bilibili.com" in webpage.lower():
        return True
    return is_bili_cdn_url(entry.get("url"))


def _extract_direct_url_and_meta(
    entry: dict[str, Any],
    *,
    is_bili: bool,
) -> dict[str, Any] | None:
    """Extract the highest-quality direct playable audio URL + codec/quality metadata from an entry."""
    if is_bili:
        bili_best = extract_bili_ytdlp_audio_stream(entry)
        if bili_best is not None:
            audio_id = int(bili_best.get("id") or 0)
            abr = float(bili_best.get("abr") or 0.0)
            codec = str(bili_best.get("codec") or "aac").lower()
            if audio_id == BILI_AUDIO_ID_HIRES_FLAC or codec == "flac":
                actual_q = "hires"
                badge = "B站 Hi-Res FLAC"
            elif audio_id == BILI_AUDIO_ID_DOLBY or codec in ("eac3", "ac3"):
                actual_q = "exhigh"
                badge = "B站 杜比音轨"
            elif audio_id == BILI_AUDIO_ID_320K or abr >= 170.0:
                actual_q = "exhigh"
                if abr >= 240.0 or (audio_id == BILI_AUDIO_ID_320K and abr <= 0.0):
                    badge = "B站 320k M4A"
                else:
                    badge = f"B站 {int(round(abr))}k M4A"
            else:
                actual_q = "standard"
                badge = "B站 132k M4A"
            headers = _sanitize_public_headers(bili_best.get("headers") or entry.get("http_headers"))
            headers.setdefault("Referer", "https://www.bilibili.com/")
            return {
                "raw_url": bili_best["base_url"],
                "codec": codec,
                "actual_quality": actual_q,
                "badge_text": badge,
                "source": "bili",
                "source_label": "哔哩哔哩",
                "abr": abr,
                "audio_id": audio_id,
                "lossless": bool(bili_best.get("lossless")),
                "headers": headers,
            }

    # Generic / YouTube extraction
    selected_fmt: dict[str, Any] | None = None
    raw_url = str(entry.get("url") or "").strip()
    protocol = str(entry.get("protocol") or "").lower()
    is_manifest_url = ".m3u8" in raw_url.lower() or "m3u8" in protocol

    formats = entry.get("formats")
    if isinstance(formats, list) and (not raw_url or is_manifest_url):
        audio_candidates: list[tuple[int, float, dict[str, Any]]] = []
        for fmt in formats:
            if not isinstance(fmt, dict):
                continue
            f_url = str(fmt.get("url") or "").strip()
            if not f_url.startswith(("http://", "https://")):
                continue
            f_proto = str(fmt.get("protocol") or "").lower()
            if ".m3u8" in f_url.lower() or "m3u8" in f_proto or "dash" in f_proto and ".mpd" in f_url.lower():
                continue
            acodec = str(fmt.get("acodec") or "").strip().lower()
            vcodec = str(fmt.get("vcodec") or "").strip().lower()
            if acodec == "none":
                continue
            is_audio_only = vcodec in ("", "none")
            try:
                abr = float(fmt.get("abr") or fmt.get("tbr") or 0.0)
                if not math.isfinite(abr) or abr < 0:
                    abr = 0.0
            except (TypeError, ValueError):
                abr = 0.0
            codec_bonus = 2 if "flac" in acodec else (1 if ("opus" in acodec or "mp4a" in acodec) else 0)
            audio_candidates.append(((10 if is_audio_only else 0) + codec_bonus, abr, fmt))
        if audio_candidates:
            audio_candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)
            selected_fmt = audio_candidates[0][2]

    src_row = selected_fmt if selected_fmt is not None else entry
    url = str(src_row.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return None
    try:
        validate_public_http_url(url, resolve_dns=False)
    except PublicHTTPURLError:
        return None

    acodec_raw = str(src_row.get("acodec") or entry.get("acodec") or "").strip().lower()
    ext_raw = str(src_row.get("ext") or entry.get("ext") or "").strip().lower()
    try:
        abr = float(src_row.get("abr") or entry.get("abr") or src_row.get("tbr") or entry.get("tbr") or 0.0)
        if not math.isfinite(abr) or abr < 0:
            abr = 0.0
    except (TypeError, ValueError):
        abr = 0.0

    if "flac" in acodec_raw or ext_raw == "flac":
        codec = "flac"
        actual_q = "lossless"
        badge = "YouTube FLAC"
        lossless = True
    elif "opus" in acodec_raw or ext_raw == "webm":
        codec = "opus"
        actual_q = "exhigh" if abr >= 110.0 else "standard"
        badge = "YouTube Opus HQ" if abr >= 110.0 else "YouTube Opus"
        lossless = False
    elif "mp4a" in acodec_raw or "aac" in acodec_raw or ext_raw == "m4a":
        codec = "aac"
        actual_q = "exhigh" if abr >= 192.0 else "standard"
        badge = "YouTube M4A HQ" if abr >= 192.0 else "YouTube M4A"
        lossless = False
    elif "mp3" in acodec_raw or ext_raw == "mp3":
        codec = "mp3"
        actual_q = "exhigh" if abr >= 256.0 else "standard"
        badge = "YouTube MP3"
        lossless = False
    else:
        codec = ext_raw or "aac"
        actual_q = "exhigh" if abr >= 192.0 else "standard"
        badge = "YouTube 音频"
        lossless = False

    headers = _sanitize_public_headers(src_row.get("http_headers") or entry.get("http_headers"))
    is_actually_bili = is_bili or is_bili_cdn_url(url)
    return {
        "raw_url": url,
        "codec": codec,
        "actual_quality": actual_q,
        "badge_text": badge if not is_actually_bili else "B站 高品 M4A",
        "source": "bili" if is_actually_bili else "youtube",
        "source_label": "哔哩哔哩" if is_actually_bili else "YouTube 音频",
        "abr": abr,
        "audio_id": 0,
        "lossless": lossless,
        "headers": headers,
    }


def _parse_duration_s(entry: dict[str, Any]) -> int:
    raw = entry.get("duration")
    if isinstance(raw, bool) or raw is None:
        return 0
    if isinstance(raw, (int, float)):
        if math.isfinite(raw) and raw > 0:
            return int(round(raw))
        return 0
    if isinstance(raw, str) and re.fullmatch(r"\d{1,5}(?::\d{1,2}){1,2}", raw.strip()):
        total = 0
        for piece in raw.strip().split(":"):
            total = total * 60 + int(piece)
        return total
    return 0


def score_fallback_candidate(
    entry: dict[str, Any],
    *,
    title: str,
    artist: str = "",
    duration_hint_s: int = 0,
    source_hint: str = "",
) -> float | None:
    """Score a yt_dlp search candidate; return ``None`` when hard-rejected.

    Hard rejections:
    - Missing/unsafe URL or live stream.
    - Duration ``< 65s`` (blocks 18s/30s trial clips and YouTube Shorts).
    - Duration exceeding ceiling (``1200s`` standard; ``5400s`` for classical / >600s hints).
    - Unrequested karaoke / instrumental / cover / reaction / tutorial / shorts noise.
    - Zero title relevance against the requested track title.
    """
    if not isinstance(entry, dict):
        return None
    if entry.get("is_live") is True or str(entry.get("live_status") or "").lower() == "is_live":
        return None

    duration_s = _parse_duration_s(entry)
    if duration_s < MIN_FULL_TRACK_DURATION_S:
        return None

    classical = is_classical_query(title, artist, duration_hint_s)
    if classical:
        max_dur = MAX_CLASSICAL_DURATION_S
    elif duration_hint_s and duration_hint_s > 0:
        max_dur = max(MAX_STANDARD_DURATION_S, int(duration_hint_s * 1.8) + 120)
    else:
        max_dur = MAX_STANDARD_DURATION_S
    if duration_s > max_dur:
        return None

    is_bili = _is_entry_bilibili(entry, source_hint=source_hint)
    stream_meta = _extract_direct_url_and_meta(entry, is_bili=is_bili)
    if stream_meta is None:
        return None

    cand_title_raw = str(entry.get("title") or "").strip()
    cand_uploader_raw = str(entry.get("uploader") or entry.get("channel") or entry.get("artist") or "").strip()
    cand_title_norm = _normalize_text(cand_title_raw)
    cand_uploader_norm = _normalize_text(cand_uploader_raw)
    cand_combined = f"{cand_title_norm} {cand_uploader_norm}".strip()
    query_combined = _normalize_text(f"{artist} {title}")

    # Hard noise filter: skip karaoke/cover/reaction/tutorial/shorts unless user explicitly asked for them.
    for _name, pat in _HARD_NOISE_PATTERNS:
        if pat.search(cand_title_raw) and not pat.search(query_combined):
            return None

    # Title relevance check (must have meaningful overlap with requested title or artist+title).
    title_compact = _compact_alnum(title)
    cand_title_compact = _compact_alnum(cand_title_raw)
    cand_all_compact = _compact_alnum(cand_combined)
    artist_compact = _compact_alnum(artist)

    score = 0.0
    title_matched = False
    if title_compact:
        if title_compact in cand_title_compact:
            score += 55.0
            title_matched = True
        else:
            t_tokens = [tok for tok in _text_tokens(title) if len(tok) >= 2 or _CJK_CHAR_RE.match(tok)]
            if t_tokens:
                hits = sum(1 for tok in t_tokens if tok in cand_title_norm)
                ratio = hits / len(t_tokens)
                if ratio >= 0.5:
                    score += 42.0 * ratio
                    title_matched = True
                elif artist_compact and artist_compact in cand_all_compact and ratio >= 0.34:
                    score += 30.0 * ratio
                    title_matched = True
        if not title_matched:
            return None
    elif artist_compact:
        if artist_compact in cand_all_compact:
            score += 40.0
        else:
            return None

    # Artist relevance bonus (title or channel/uploader).
    if artist_compact:
        if artist_compact in cand_all_compact:
            score += 30.0
        else:
            a_tokens = [tok for tok in _text_tokens(artist) if len(tok) >= 2 or _CJK_CHAR_RE.match(tok)]
            if a_tokens:
                a_hits = sum(1 for tok in a_tokens if tok in cand_combined)
                if a_hits > 0:
                    score += 22.0 * (a_hits / len(a_tokens))

    # Official studio audio & Art Track channel bonuses.
    if cand_uploader_raw.endswith(" - Topic") or cand_uploader_norm.endswith("- topic"):
        score += 45.0
    elif cand_uploader_norm in _OFFICIAL_LABEL_CHANNELS:
        score += 32.0
    if _STUDIO_EXACT_RE.search(cand_title_raw):
        score += 35.0
    elif _OFFICIAL_AUDIO_RE.search(cand_title_raw) or "official" in cand_uploader_norm:
        score += 24.0

    # Soft noise penalties (unless explicitly requested).
    for _label, pat, penalty in _SOFT_NOISE_PENALTIES:
        if pat.search(cand_title_raw) and not pat.search(query_combined):
            score -= penalty

    # Duration hint proximity.
    if duration_hint_s and duration_hint_s >= MIN_FULL_TRACK_DURATION_S:
        diff = abs(duration_s - int(duration_hint_s))
        if diff <= 8:
            score += 25.0
        elif diff <= 20:
            score += 12.0
        elif diff > 90 and not classical:
            score -= 22.0

    # Audio quality & bitrate tie-breaking bonus.
    if stream_meta["lossless"]:
        score += 28.0
    elif stream_meta["codec"] in ("eac3", "ac3"):
        score += 16.0
    elif stream_meta["codec"] == "opus" and stream_meta["abr"] >= 110.0:
        score += 12.0
    elif stream_meta["abr"] >= 240.0:
        score += 14.0
    elif stream_meta["abr"] >= 128.0:
        score += 8.0

    if score < _MIN_ACCEPTABLE_SCORE:
        return None
    return score


def _materialize_candidate(
    entry: dict[str, Any],
    *,
    source_hint: str = "",
    proxy: str | None = None,
) -> dict[str, Any] | None:
    duration_s = _parse_duration_s(entry)
    if duration_s < MIN_FULL_TRACK_DURATION_S:
        return None
    is_bili = _is_entry_bilibili(entry, source_hint=source_hint)
    meta = _extract_direct_url_and_meta(entry, is_bili=is_bili)
    if meta is None:
        return None

    raw_url = meta["raw_url"]
    headers = dict(meta["headers"])
    final_url = raw_url
    if meta["source"] == "bili" or is_bili_cdn_url(raw_url):
        headers.setdefault("Referer", "https://www.bilibili.com/")
        final_url = ensure_bili_header_proxy_url(raw_url, headers=headers, proxy=proxy)

    if not final_url:
        return None

    return {
        "url": final_url,
        "codec": str(meta["codec"]),
        "actual_quality": str(meta["actual_quality"]),
        "badge_text": str(meta["badge_text"]),
        "source": str(meta["source"]),
        "source_label": str(meta["source_label"]),
        "cover_url": _normalize_cover_url(entry),
        "duration_s": int(duration_s),
        "headers": headers,
    }


def _extract_ytdlp_entries(
    query: str,
    *,
    proxy: str | None = None,
    stop: Callable[[], bool] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Run in-process yt_dlp.YoutubeDL.extract_info and return ``(entries, had_error)``."""
    if _is_stopped(stop):
        return [], False
    opts = build_ytdlp_options(proxy=proxy, socket_timeout=DEFAULT_SOCKET_TIMEOUT_S)
    try:
        mod = yt_dlp
        if mod is None:
            raise RuntimeError("yt_dlp unavailable")
        with mod.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(query, download=False)
    except Exception:
        return [], True
    if _is_stopped(stop) or not isinstance(info, dict):
        return [], False
    raw_entries = info.get("entries")
    if isinstance(raw_entries, list):
        entries = [row for row in raw_entries if isinstance(row, dict)]
    elif info.get("url") or info.get("formats"):
        entries = [info]
    else:
        entries = []
    return entries, False


def _resolve_via_bili_provider_direct(
    title: str,
    artist: str = "",
    *,
    duration_hint_s: int = 0,
    proxy: str | None = None,
    stop: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    """Direct BilibiliMusicProvider search + detail backup when bilisearch via yt_dlp fails."""
    if _is_stopped(stop):
        return None
    query = f"{artist} {title}".strip() if artist else title.strip()
    if not query:
        return None
    provider = BilibiliMusicProvider()
    try:
        page = provider.search(query, limit=5, cancel=stop, timeout=6, proxy=proxy)
        candidates: list[tuple[float, Any]] = []
        title_compact = _compact_alnum(title)
        for item in page.items:
            if _is_stopped(stop):
                return None
            dur = int(round(item.duration or 0))
            if dur < MIN_FULL_TRACK_DURATION_S:
                continue
            cand_compact = _compact_alnum(item.title)
            if title_compact and title_compact not in cand_compact:
                continue
            # Reject obvious karaoke/cover/reaction/tutorial titles
            query_norm = _normalize_text(query)
            if any(pat.search(item.title) and not pat.search(query_norm) for _n, pat in _HARD_NOISE_PATTERNS):
                continue
            diff_pen = abs(dur - duration_hint_s) * 0.1 if duration_hint_s >= MIN_FULL_TRACK_DURATION_S else 0.0
            candidates.append((100.0 - diff_pen, item))
        if not candidates:
            return None
        candidates.sort(key=lambda row: row[0], reverse=True)
        best_item = candidates[0][1]
        options = provider.detail(best_item, cancel=stop, timeout=6, proxy=proxy)
        for opt in options:
            if not opt.downloadable or not is_safe_public_media_url(opt.url):
                continue
            headers = {"Referer": "https://www.bilibili.com/"}
            proxied = ensure_bili_header_proxy_url(opt.url, headers=headers, proxy=proxy)
            q = opt.quality
            is_lossless = bool(q is not None and q.lossless)
            codec = str(q.codec if q is not None else opt.format or "aac").lower()
            if is_lossless or codec == "flac":
                actual_q, badge = "hires", "B站 Hi-Res FLAC"
            elif codec in ("eac3", "ac3"):
                actual_q, badge = "exhigh", "B站 杜比音轨"
            elif q is not None and (q.bitrate or 0) >= 180000:
                actual_q, badge = "exhigh", "B站 320k M4A"
            else:
                actual_q, badge = "standard", "B站 132k M4A"
            return {
                "url": proxied,
                "codec": codec,
                "actual_quality": actual_q,
                "badge_text": badge,
                "source": "bili",
                "source_label": "哔哩哔哩",
                "cover_url": "",
                "duration_s": int(round(best_item.duration or 0)),
                "headers": headers,
            }
    except Exception:
        return None
    finally:
        provider.close()
    return None


def _build_queries(title: str, artist: str) -> tuple[str, str]:
    clean_title = _WHITESPACE_RE.sub(" ", str(title or "")).strip()
    clean_artist = _WHITESPACE_RE.sub(" ", str(artist or "")).strip()
    if clean_artist and clean_title:
        if _compact_alnum(clean_artist) and _compact_alnum(clean_artist) in _compact_alnum(clean_title):
            base = clean_title
        else:
            base = f"{clean_artist} {clean_title}"
    else:
        base = clean_title or clean_artist
    yt_query = f"ytsearch2:{base} Official Audio"
    bili_query = f"bilisearch2:{base} Hi-Res 无损"
    return yt_query, bili_query


def _pick_best_scored(
    candidates: list[tuple[dict[str, Any], str]],
    *,
    title: str,
    artist: str,
    duration_hint_s: int,
) -> tuple[float, dict[str, Any], str] | None:
    best: tuple[float, dict[str, Any], str] | None = None
    for entry, source_hint in candidates:
        sc = score_fallback_candidate(
            entry,
            title=title,
            artist=artist,
            duration_hint_s=duration_hint_s,
            source_hint=source_hint,
        )
        if sc is None:
            continue
        if best is None or sc > best[0]:
            best = (sc, entry, source_hint)
    return best


class _FallbackResolutionCache:
    """Thread-safe bounded LRU cache with monotonic TTL for universal fallback resolutions."""

    def __init__(
        self,
        *,
        max_entries: int = FALLBACK_CACHE_MAX_ENTRIES,
        ttl_s: float = FALLBACK_CACHE_TTL_S,
    ) -> None:
        self._lock = threading.RLock()
        self._max_entries = max(1, int(max_entries))
        self._ttl_s = max(1.0, float(ttl_s))
        self._entries: OrderedDict[tuple[str, str, str], tuple[float, dict[str, Any]]] = OrderedDict()
        self._hits = 0
        self._misses = 0
        self._evictions = 0

    @staticmethod
    def _clone(payload: dict[str, Any]) -> dict[str, Any]:
        cloned = dict(payload)
        cloned["headers"] = dict(payload.get("headers") or {})
        return cloned

    def get(self, key: tuple[str, str, str]) -> dict[str, Any] | None:
        now = time.monotonic()
        with self._lock:
            row = self._entries.get(key)
            if row is None:
                self._misses += 1
                return None
            expires_at, payload = row
            if now >= expires_at:
                self._entries.pop(key, None)
                self._misses += 1
                return None
            url = str(payload.get("url") or "")
            if url.startswith("http://127.0.0.1:") and not is_bili_header_proxy_url_active(url):
                self._entries.pop(key, None)
                self._misses += 1
                return None
            self._entries.move_to_end(key)
            self._hits += 1
            return self._clone(payload)

    def put(self, key: tuple[str, str, str], payload: dict[str, Any]) -> None:
        now = time.monotonic()
        with self._lock:
            self._entries[key] = (now + self._ttl_s, self._clone(payload))
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
                self._evictions += 1

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._hits = 0
            self._misses = 0
            self._evictions = 0

    def stats(self) -> dict[str, int]:
        now = time.monotonic()
        with self._lock:
            expired = [k for k, (exp, _p) in self._entries.items() if now >= exp]
            for k in expired:
                self._entries.pop(k, None)
            return {
                "size": len(self._entries),
                "max_entries": self._max_entries,
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
            }


_RESOLUTION_CACHE = _FallbackResolutionCache()


def clear_universal_fallback_cache() -> None:
    """Clear the in-memory universal fallback resolution cache."""
    _RESOLUTION_CACHE.clear()


def universal_fallback_cache_stats() -> dict[str, int]:
    """Return current cache size, hits, misses, and eviction telemetry."""
    return _RESOLUTION_CACHE.stats()


def resolve_via_universal_fallback(
    title: str,
    artist: str = "",
    *,
    duration_hint_s: int = 0,
    proxy: str | None = None,
    stop: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    """Resolve a playable full-length audio stream via in-process yt_dlp + Bilibili Hi-Res.

    Returns a standardized dict:
    ``{"url", "codec", "actual_quality", "badge_text", "source", "source_label",
       "cover_url", "duration_s", "headers"}``
    or ``None`` when cancelled or no valid full-length (>= 65s) candidate is found.
    """
    clean_title = _WHITESPACE_RE.sub(" ", str(title or "")).strip()
    clean_artist = _WHITESPACE_RE.sub(" ", str(artist or "")).strip()
    if not clean_title and not clean_artist:
        return None
    if _is_stopped(stop):
        return None

    clean_proxy = str(proxy or "").strip() or None
    cache_key = (_normalize_text(clean_title), _normalize_text(clean_artist), clean_proxy or "")
    cached = _RESOLUTION_CACHE.get(cache_key)
    if cached is not None:
        return cached

    yt_query, bili_query = _build_queries(clean_title, clean_artist)
    run_parallel = is_chinese_audiophile_query(clean_title, clean_artist)

    scored_pool: list[tuple[dict[str, Any], str]] = []
    bili_had_error = False

    if run_parallel:
        pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="cozone-ytdlp-fb")
        try:
            futs = {
                pool.submit(_extract_ytdlp_entries, yt_query, proxy=clean_proxy, stop=stop): "youtube",
                pool.submit(_extract_ytdlp_entries, bili_query, proxy=clean_proxy, stop=stop): "bili",
            }
            for fut in as_completed(futs):
                src_hint = futs[fut]
                if _is_stopped(stop):
                    break
                try:
                    entries, had_err = fut.result()
                except Exception:
                    entries, had_err = [], True
                if src_hint == "bili" and had_err:
                    bili_had_error = True
                for entry in entries:
                    scored_pool.append((entry, src_hint))
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    else:
        yt_entries, _yt_err = _extract_ytdlp_entries(yt_query, proxy=clean_proxy, stop=stop)
        for entry in yt_entries:
            scored_pool.append((entry, "youtube"))
        best_yt = _pick_best_scored(
            scored_pool,
            title=clean_title,
            artist=clean_artist,
            duration_hint_s=duration_hint_s,
        )
        if best_yt is None or best_yt[0] < _STRONG_MATCH_SCORE_THRESHOLD:
            if not _is_stopped(stop):
                bili_entries, bili_had_error = _extract_ytdlp_entries(bili_query, proxy=clean_proxy, stop=stop)
                for entry in bili_entries:
                    scored_pool.append((entry, "bili"))

    if _is_stopped(stop):
        return None

    winner = _pick_best_scored(
        scored_pool,
        title=clean_title,
        artist=clean_artist,
        duration_hint_s=duration_hint_s,
    )

    result: dict[str, Any] | None = None
    if winner is not None:
        _best_score, best_entry, best_src_hint = winner
        result = _materialize_candidate(best_entry, source_hint=best_src_hint, proxy=clean_proxy)

    if result is None and bili_had_error and not _is_stopped(stop):
        result = _resolve_via_bili_provider_direct(
            clean_title,
            clean_artist,
            duration_hint_s=duration_hint_s,
            proxy=clean_proxy,
            stop=stop,
        )

    if result is None or not result.get("url") or int(result.get("duration_s") or 0) < MIN_FULL_TRACK_DURATION_S:
        return None

    _RESOLUTION_CACHE.put(cache_key, result)
    return _FallbackResolutionCache._clone(result)


__all__ = [
    "DEFAULT_SOCKET_TIMEOUT_S",
    "FALLBACK_CACHE_MAX_ENTRIES",
    "FALLBACK_CACHE_TTL_S",
    "MAX_CLASSICAL_DURATION_S",
    "MAX_STANDARD_DURATION_S",
    "MIN_FULL_TRACK_DURATION_S",
    "build_ytdlp_options",
    "clear_universal_fallback_cache",
    "is_chinese_audiophile_query",
    "is_classical_query",
    "resolve_via_universal_fallback",
    "score_fallback_candidate",
    "universal_fallback_cache_stats",
]
