"""Endless Personal HiFi Radar FM, Daily 30 Lossless Mix, and 24-Genre Radio Scheduler.

Pure-Python 3.12 stdlib controller designed for COZONE's audiophile music hub:
- Four radio modes:
  1. ``personal_radar_fm``: endless refill HiFi radar without repeats.
  2. ``daily_mix_30``: date-seeded deterministic 30-track lossless-first mix with
     explicit manual refresh override.
  3. ``genre_radio:<genre_id>``: dedicated lossless radio for all 24 genres.
  4. ``audiophile_stage_fm``: wide-soundstage, high-dynamic-range audiophile showcase FM.
- Sliding lookahead buffer (``window_size=6``) with bounded, generation-guarded
  background pre-resolution for the next 2 tracks (``prefetch_resolver(track, quality)``),
  strictly cancellation-safe across mode switches, skip pivots, dislikes, and ``shutdown()``.
- Real-time skip adaptation: 2 consecutive fast-skips (``played_ms < 20_000``) within
  the same sub-genre/mood immediately purge matching queued tracks, pivot the lookahead
  queue away from that sub-genre/mood, and log negative feedback to the taste callback.
"""
from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait as wait_futures
from dataclasses import dataclass, field
import datetime
import hashlib
import inspect
import logging
import random
import threading
import time
from typing import Any

from .music_playlists import GENRE_PLAYLIST_DISCOVERY_MAP, get_genre_discovery_seeds

_log = logging.getLogger("cozone.music_smart_radio")

MODE_PERSONAL_RADAR_FM = "personal_radar_fm"
MODE_DAILY_MIX_30 = "daily_mix_30"
MODE_AUDIOPHILE_STAGE_FM = "audiophile_stage_fm"
MODE_GENRE_RADIO_PREFIX = "genre_radio:"

ALL_24_GENRE_IDS: tuple[str, ...] = tuple(GENRE_PLAYLIST_DISCOVERY_MAP.keys())

DEFAULT_WINDOW_SIZE = 6
DEFAULT_PREFETCH_AHEAD = 2
DEFAULT_FAST_SKIP_MS = 20_000
DEFAULT_SKIP_PIVOT_STREAK = 2

RADIO_MODE_SPECS: dict[str, dict[str, str]] = {
    MODE_PERSONAL_RADAR_FM: {
        "mode_id": MODE_PERSONAL_RADAR_FM,
        "title_zh": "私人 HiFi 雷达 FM",
        "subtitle_zh": "无限续航 · 无损优先",
        "default_quality": "hires",
    },
    MODE_DAILY_MIX_30: {
        "mode_id": MODE_DAILY_MIX_30,
        "title_zh": "每日私享 30 首",
        "subtitle_zh": "每日更新 · 无损优先",
        "default_quality": "hires",
    },
    MODE_AUDIOPHILE_STAGE_FM: {
        "mode_id": MODE_AUDIOPHILE_STAGE_FM,
        "title_zh": "高解析宽声场试音电台",
        "subtitle_zh": "高动态 24bit · 开放式大耳试音",
        "default_quality": "hires",
    },
}

_FAMILY_GENRES: dict[str, tuple[str, ...]] = {}
for _gid, _spec in GENRE_PLAYLIST_DISCOVERY_MAP.items():
    _fam = str(_spec.get("family_id") or "other")
    _FAMILY_GENRES[_fam] = (*_FAMILY_GENRES.get(_fam, ()), _gid)

_AUDIOPHILE_STAGE_GENRES: frozenset[str] = frozenset(
    (
        "classical",
        "jazz_blues",
        "audiophile_vocal",
        "new_age_ambient",
        "chamber_solo",
        "live_soundboard",
        "ost_score",
        "game_ost",
        "folk_acoustic",
        "guofeng_folk",
    )
)

_SPAM_MARKERS: tuple[str, ...] = (
    "铃声",
    "伴奏",
    "dj串烧",
    "慢摇",
    "车载",
    "循环百遍",
    "循环十遍",
    "功放音箱",
    "试音音响",
    "试听：",
    "试听:",
)

_EVENT_WEIGHTS: dict[str, float] = {
    "favorite": 4.0,
    "like": 4.0,
    "local_import": 3.5,
    "replay": 3.0,
    "play_complete": 2.2,
    "complete": 2.2,
    "search_click": 1.5,
    "play_partial": 0.8,
    "partial": 0.8,
    "skip": -0.4,
    "fast_skip": -1.8,
    "skip_pivot": -2.5,
    "dislike": -6.0,
}


@dataclass(frozen=True)
class RadioTrack:
    """Normalized track descriptor managed by :class:`SmartHiFiRadioController`."""

    track_id: str
    title: str
    artist: str = ""
    album: str = ""
    genre_id: str = "cpop"
    sub_genre: str = ""
    mood: str = ""
    source: str = "qq"
    rid: str = ""
    cover_url: str = ""
    duration_s: int = 0
    quality_hint: str = "FLAC"
    reason_tag: str = ""
    hifi_stage_score: float = 0.55
    payload: Any = field(default=None, compare=False, repr=False)

    @property
    def adaptation_key(self) -> str:
        return track_adaptation_key(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "genre_id": self.genre_id,
            "sub_genre": self.sub_genre,
            "mood": self.mood,
            "source": self.source,
            "rid": self.rid,
            "cover_url": self.cover_url,
            "duration_s": self.duration_s,
            "quality_hint": self.quality_hint,
            "reason_tag": self.reason_tag,
            "hifi_stage_score": self.hifi_stage_score,
        }


def track_adaptation_key(track: RadioTrack) -> str:
    """Return the sub-genre / mood / genre bucket key used for fast-skip adaptation."""
    sub = str(track.sub_genre or "").strip().lower()
    if sub:
        return f"sub:{sub}"
    mood = str(track.mood or "").strip().lower()
    if mood:
        return f"mood:{mood}"
    genre = str(track.genre_id or "").strip().lower()
    if genre:
        return f"genre:{genre}"
    return ""


def _track_matches_suppressed(track: RadioTrack, suppressed_keys: set[str]) -> bool:
    if not suppressed_keys:
        return False
    primary = track_adaptation_key(track)
    if primary and primary in suppressed_keys:
        return True
    sub = str(track.sub_genre or "").strip().lower()
    if sub and f"sub:{sub}" in suppressed_keys:
        return True
    mood = str(track.mood or "").strip().lower()
    if mood and f"mood:{mood}" in suppressed_keys:
        return True
    genre = str(track.genre_id or "").strip().lower()
    if genre and f"genre:{genre}" in suppressed_keys:
        return True
    return False


def quality_purity_score(quality_hint: str) -> float:
    """Score lossless / Hi-Res audio purity in ``[0.0, 1.0]``."""
    hint = str(quality_hint or "").strip().lower()
    if not hint:
        return 0.45
    if any(tok in hint for tok in ("dsd", "sacd", "jymaster", "master", "192k", "24/192", "母带")):
        return 1.0
    if any(tok in hint for tok in ("hires", "hi-res", "24bit", "24-bit", "24/96", "96k", "sky", "jyeffect")):
        return 0.85
    if any(tok in hint for tok in ("flac", "lossless", "alac", "wav", "ape", "aiff", "wv", "无损")):
        return 0.65
    if any(tok in hint for tok in ("exhigh", "320k", "hq", "高品", "opus", "aac")):
        return 0.25
    if any(tok in hint for tok in ("128k", "standard", "mp3", "标准")):
        return 0.05
    return 0.45


def is_lossless_quality(quality_hint: str) -> bool:
    return quality_purity_score(quality_hint) >= 0.60


def is_spam_track(title: str, artist: str = "") -> bool:
    combined = f"{title} {artist}".lower()
    return any(marker in combined for marker in _SPAM_MARKERS)


def describe_mode(mode_id: str) -> dict[str, Any]:
    """Validate and describe any supported radio mode."""
    raw = str(mode_id or "").strip()
    if raw in RADIO_MODE_SPECS:
        return dict(RADIO_MODE_SPECS[raw])
    if raw.startswith(MODE_GENRE_RADIO_PREFIX):
        genre_id = raw[len(MODE_GENRE_RADIO_PREFIX):].strip().lower()
        seed_info = get_genre_discovery_seeds(genre_id)
        if seed_info is None:
            raise ValueError(f"Unknown genre radio ID: {genre_id!r}")
        title_zh = str(seed_info.get("title_zh") or genre_id)
        return {
            "mode_id": f"{MODE_GENRE_RADIO_PREFIX}{genre_id}",
            "genre_id": genre_id,
            "family_id": str(seed_info.get("family_id") or ""),
            "title_zh": f"{title_zh}无损电台",
            "subtitle_zh": f"{title_zh} · 无损优先",
            "default_quality": str(seed_info.get("quality_preference") or "lossless"),
            "discovery_seeds": seed_info,
        }
    raise ValueError(f"Unsupported radio mode: {mode_id!r}")


_GENRE_TAGGER_LOCK = threading.Lock()
_GENRE_TAGGER_CLS: Any = None
_GENRE_TAGGER_INSTANCE: Any = None

_MAX_DAILY_CACHE_DAYS = 14
_MAX_SESSION_UNPLAYABLE_IDS = 4096


def _get_genre_tagger(tagger_cls: Any) -> Any:
    """Return a cached module-level singleton for ``tagger_cls`` (invalidated if class object changes)."""
    global _GENRE_TAGGER_CLS, _GENRE_TAGGER_INSTANCE
    inst = _GENRE_TAGGER_INSTANCE
    if inst is not None and _GENRE_TAGGER_CLS is tagger_cls:
        return inst
    with _GENRE_TAGGER_LOCK:
        inst = _GENRE_TAGGER_INSTANCE
        if inst is not None and _GENRE_TAGGER_CLS is tagger_cls:
            return inst
        inst = tagger_cls()
        _GENRE_TAGGER_CLS = tagger_cls
        _GENRE_TAGGER_INSTANCE = inst
        return inst


def _reset_genre_tagger_cache() -> None:
    """Clear the cached GenreAcousticTagger singleton (primarily for tests)."""
    global _GENRE_TAGGER_CLS, _GENRE_TAGGER_INSTANCE
    with _GENRE_TAGGER_LOCK:
        _GENRE_TAGGER_CLS = None
        _GENRE_TAGGER_INSTANCE = None


def _lazy_classify_genre(title: str, artist: str, album: str, default_genre: str) -> tuple[str, float]:
    """Use M13 taxonomy tagger when available, otherwise lightweight keyword fallback."""
    try:
        from . import music_genre_taxonomy as _tax  # type: ignore[import-not-found]

        tagger_cls = getattr(_tax, "GenreAcousticTagger", None)
        if tagger_cls is not None:
            vec = _get_genre_tagger(tagger_cls).classify_track(title=title, artist=artist, album=album)
            gid = str(getattr(vec, "primary_genre", "") or "").strip().lower()
            score = float(getattr(vec, "hifi_stage_score", 0.55) or 0.55)
            if gid in GENRE_PLAYLIST_DISCOVERY_MAP:
                return gid, max(0.0, min(1.0, score))
    except Exception:
        pass

    text = f"{title} {artist} {album}".lower()
    keyword_rules: tuple[tuple[str, tuple[str, ...], float], ...] = (
        ("classical", ("symphony", "concerto", "beethoven", "mozart", "mahler", "vivaldi", "tchaikovsky", "karajan", "交响"), 0.94),
        ("chamber_solo", ("cello", "violin", "nocturne", "goldberg", "sonata", "solo", "yo-yo ma", "argerich", "独奏", "室内乐"), 0.92),
        ("jazz_blues", ("jazz", "blues", "miles davis", "bill evans", "norah jones", "diana krall", "chet baker", "爵士"), 0.90),
        ("audiophile_vocal", ("蔡琴", "赵鹏", "陈洁丽", "童丽", "发烧人声", "渡口", "船歌"), 0.93),
        ("live_soundboard", ("unplugged", "soundboard", "hotel california", "concert", "演唱会", "现场"), 0.88),
        ("new_age_ambient", ("ambient", "new age", "坂本龙一", "bandari", "secret garden", "yiruma", "brian eno", "纯音"), 0.87),
        ("edm_synthwave", ("synthwave", "daft punk", "lawa", "kavinsky", "alan walker", "avicii", "edm", "电音", "电子"), 0.72),
        ("city_pop_funk", ("city pop", "plastic love", "stay with me", "vulfpeck", "jamiroquai", "竹内", "山下达郎"), 0.80),
        ("rock_metal", ("pink floyd", "queen", "metallica", "nirvana", "dire straits", "许巍", "摇滚", "金属"), 0.74),
        ("folk_acoustic", ("赵雷", "毛不易", "李健", "朴树", "李宗盛", "民谣", "acoustic"), 0.78),
        ("rnb_soul", ("r&b", "soul", "陶喆", "方大同", "frank ocean", "alicia keys", "daniel caesar"), 0.66),
        ("hiphop", ("hiphop", "hip-hop", "rap", "kendrick", "eminem", "nujabes", "热狗", "gai", "说唱"), 0.56),
        ("cantopop", ("beyond", "张国荣", "张学友", "陈慧娴", "谭咏麟", "富士山下", "粤语"), 0.72),
        ("jpop", ("宇多田光", "米津玄师", "yoasobi", "玉置浩二", "藤井风", "j-pop"), 0.64),
        ("kpop", ("newjeans", "blackpink", "taeyeon", "akmu", "bigbang", "k-pop"), 0.60),
        ("indie", ("万能青年旅店", "草东", "落日飞车", "告五人", "陈粒", "radiohead", "独立"), 0.74),
        ("guofeng_folk", ("琵琶", "古筝", "二胡", "青花瓷", "大鱼", "林海", "谭盾", "国风"), 0.84),
        ("gufeng_opera", ("戏腔", "赤伶", "锦鲤抄", "李玉刚", "银临", "河图", "古风"), 0.70),
        ("game_ost", ("陈致逸", "植松伸夫", "冈部启一", "greenpath", "secunda", "黑神话", "游戏"), 0.86),
        ("acg_anime", ("radwimps", "泽野弘之", "aimer", "lisa", "梶浦由记", "动漫", "acg"), 0.68),
        ("ost_score", ("hans zimmer", "久石让", "morricone", "djawadi", "ost", "原声", "配乐"), 0.89),
        ("podcast", ("播客", "podcast", "故事fm", "内核恐慌", "疯投圈", "忽左忽右"), 0.40),
        ("western_pop", ("adele", "taylor swift", "weeknd", "bruno mars", "billie eilish", "coldplay"), 0.62),
    )
    for gid, tokens, stage_score in keyword_rules:
        if any(tok in text for tok in tokens):
            return gid, stage_score
    fallback = default_genre if default_genre in GENRE_PLAYLIST_DISCOVERY_MAP else "cpop"
    base_stage = 0.82 if fallback in _AUDIOPHILE_STAGE_GENRES else 0.58
    return fallback, base_stage


def normalize_radio_track(raw: Any, *, default_genre: str = "cpop", fallback_index: int = 0) -> RadioTrack | None:
    """Normalize a RadioTrack, dict, CatalogItem, FreeMusicTrack, or RecommendedTrackItem."""
    if raw is None:
        return None
    if isinstance(raw, RadioTrack):
        if raw.genre_id in GENRE_PLAYLIST_DISCOVERY_MAP:
            return raw
        inferred, _ = _lazy_classify_genre(raw.title, raw.artist, raw.album, default_genre)
        return RadioTrack(
            track_id=raw.track_id,
            title=raw.title,
            artist=raw.artist,
            album=raw.album,
            genre_id=inferred,
            sub_genre=raw.sub_genre,
            mood=raw.mood,
            source=raw.source,
            rid=raw.rid,
            cover_url=raw.cover_url,
            duration_s=raw.duration_s,
            quality_hint=raw.quality_hint,
            reason_tag=raw.reason_tag,
            hifi_stage_score=raw.hifi_stage_score,
            payload=raw.payload,
        )

    # M15 RecommendedTrackItem wrapper
    if hasattr(raw, "candidate") and getattr(raw, "candidate", None) is not None:
        cand = raw.candidate
        base = normalize_radio_track(cand, default_genre=default_genre, fallback_index=fallback_index)
        if base is None:
            return None
        gid = str(getattr(raw, "genre_id", "") or base.genre_id).strip().lower()
        if gid not in GENRE_PLAYLIST_DISCOVERY_MAP:
            gid = base.genre_id
        return RadioTrack(
            track_id=base.track_id,
            title=base.title,
            artist=base.artist,
            album=base.album,
            genre_id=gid,
            sub_genre=base.sub_genre,
            mood=base.mood,
            source=base.source,
            rid=base.rid,
            cover_url=base.cover_url,
            duration_s=base.duration_s,
            quality_hint=str(getattr(raw, "quality_badge", "") or base.quality_hint),
            reason_tag=str(getattr(raw, "reason_tag", "") or base.reason_tag),
            hifi_stage_score=base.hifi_stage_score,
            payload=raw,
        )

    if isinstance(raw, Mapping):
        title = str(raw.get("title") or raw.get("name") or "").strip()
        if not title:
            return None
        artist_val = raw.get("artist")
        if not artist_val and isinstance(raw.get("creators"), (list, tuple)):
            artist_val = " / ".join(str(x) for x in raw["creators"] if x)
        artist = str(artist_val or "").strip()
        album = str(raw.get("album") or "").strip()
        source = str(raw.get("source") or raw.get("provider_id") or "qq").strip()
        rid = str(raw.get("rid") or raw.get("item_id") or "").strip()
        track_id = str(raw.get("track_id") or raw.get("id") or (f"{source}:{rid}" if rid else f"track:{fallback_index}")).strip()
        genre_raw = str(raw.get("genre_id") or raw.get("genre") or raw.get("primary_genre") or "").strip().lower()
        inferred_genre, inferred_stage = _lazy_classify_genre(title, artist, album, default_genre)
        genre_id = genre_raw if genre_raw in GENRE_PLAYLIST_DISCOVERY_MAP else inferred_genre
        sub_genre = str(raw.get("sub_genre") or raw.get("subgenre") or "").strip()
        mood = str(raw.get("mood") or "").strip()
        cover_url = str(raw.get("cover_url") or raw.get("artwork_url") or "").strip()
        dur_raw = raw.get("duration_s")
        if dur_raw is None and raw.get("duration") is not None:
            dur_raw = raw.get("duration")
        elif dur_raw is None and raw.get("duration_ms") is not None:
            try:
                dur_raw = int(raw["duration_ms"]) // 1000
            except (TypeError, ValueError):
                dur_raw = 0
        try:
            duration_s = max(0, int(float(dur_raw or 0)))
        except (TypeError, ValueError):
            duration_s = 0
        quality_hint = str(raw.get("quality_hint") or raw.get("quality_badge") or raw.get("quality") or "FLAC").strip()
        reason_tag = str(raw.get("reason_tag") or "").strip()
        stage_raw = raw.get("hifi_stage_score")
        try:
            stage_score = max(0.0, min(1.0, float(stage_raw))) if stage_raw is not None else inferred_stage
        except (TypeError, ValueError):
            stage_score = inferred_stage
        return RadioTrack(
            track_id=track_id,
            title=title,
            artist=artist,
            album=album,
            genre_id=genre_id,
            sub_genre=sub_genre,
            mood=mood,
            source=source,
            rid=rid or track_id,
            cover_url=cover_url,
            duration_s=duration_s,
            quality_hint=quality_hint,
            reason_tag=reason_tag,
            hifi_stage_score=stage_score,
            payload=raw.get("payload", raw),
        )

    # Duck-typed object (CatalogItem / FreeMusicTrack / RecommendationCandidate)
    title = str(getattr(raw, "title", "") or getattr(raw, "name", "") or "").strip()
    if not title:
        return None
    creators = getattr(raw, "creators", None)
    artist = str(getattr(raw, "artist", "") or (" / ".join(creators) if isinstance(creators, (list, tuple)) else "")).strip()
    album = str(getattr(raw, "album", "") or "").strip()
    source = str(getattr(raw, "source", "") or getattr(raw, "provider_id", "") or "qq").strip()
    rid = str(getattr(raw, "rid", "") or getattr(raw, "item_id", "") or "").strip()
    track_id = str(getattr(raw, "track_id", "") or (f"{source}:{rid}" if rid else f"track:{fallback_index}")).strip()
    genre_raw = str(getattr(raw, "genre_id", "") or getattr(raw, "genre", "") or "").strip().lower()
    inferred_genre, inferred_stage = _lazy_classify_genre(title, artist, album, default_genre)
    genre_id = genre_raw if genre_raw in GENRE_PLAYLIST_DISCOVERY_MAP else inferred_genre
    sub_genre = str(getattr(raw, "sub_genre", "") or "").strip()
    mood = str(getattr(raw, "mood", "") or "").strip()
    cover_url = str(getattr(raw, "cover_url", "") or getattr(raw, "artwork_url", "") or "").strip()
    dur_val = getattr(raw, "duration_s", None)
    if dur_val is None:
        dur_val = getattr(raw, "duration", 0)
    try:
        duration_s = max(0, int(float(dur_val or 0)))
    except (TypeError, ValueError):
        duration_s = 0
    formats = getattr(raw, "formats", ())
    quality_hint = str(getattr(raw, "quality_hint", "") or getattr(raw, "quality_badge", "") or "").strip()
    if not quality_hint:
        if isinstance(formats, (list, tuple)) and any(str(f).upper() in ("FLAC", "WAV", "DSD", "ALAC") for f in formats):
            quality_hint = "FLAC"
        else:
            quality_hint = "FLAC"
    reason_tag = str(getattr(raw, "reason_tag", "") or "").strip()
    stage_raw = getattr(raw, "hifi_stage_score", None)
    try:
        stage_score = max(0.0, min(1.0, float(stage_raw))) if stage_raw is not None else inferred_stage
    except (TypeError, ValueError):
        stage_score = inferred_stage
    return RadioTrack(
        track_id=track_id,
        title=title,
        artist=artist,
        album=album,
        genre_id=genre_id,
        sub_genre=sub_genre,
        mood=mood,
        source=source,
        rid=rid or track_id,
        cover_url=cover_url,
        duration_s=duration_s,
        quality_hint=quality_hint,
        reason_tag=reason_tag,
        hifi_stage_score=stage_score,
        payload=raw,
    )


# Curated offline lossless/Hi-Res seed catalog covering all 24 genres (144 tracks total: 6 per genre).
# Each genre has 6 distinct tracks across multiple sub-genres & moods so every genre radio fills
# the full window_size=6 lookahead buffer purely offline and Daily 30 refreshes with high variety.
_BUILTIN_SEED_ROWS: tuple[tuple[str, str, str, str, str, str, str, float, int, str], ...] = (
    # (genre_id, sub_genre, mood, title, artist, album, quality_hint, stage_score, duration_s, reason_tag)
    # 1. cpop (6)
    ("cpop", "mandopop_ballad", "warm", "晴天", "周杰伦", "叶惠美", "FLAC", 0.64, 269, "华语无损经典"),
    ("cpop", "mandopop_ballad", "melancholy", "江南", "林俊杰", "第二天堂", "Hi-Res 24/96", 0.70, 267, "华语 Hi-Res 精选"),
    ("cpop", "mandopop_vocal", "warm", "遇见", "孙燕姿", "The Moment", "FLAC", 0.66, 210, "华语流行无损"),
    ("cpop", "mandopop_modern", "emotional", "泡沫", "邓紫棋", "Xposed", "Hi-Res 24/96", 0.72, 258, "高动态华语人声"),
    ("cpop", "mandopop_classic", "nostalgic", "十年", "陈奕迅", "黑白灰", "FLAC", 0.71, 205, "华语金曲无损"),
    ("cpop", "mandopop_cinema", "airy", "匆匆那年", "王菲", "匆匆那年", "Hi-Res 24/96", 0.74, 241, "华语抒情无损"),
    # 2. cantopop (6)
    ("cantopop", "hk_rock_anthem", "uplifting", "海阔天空", "Beyond", "乐与怒", "Hi-Res 24/96", 0.80, 326, "经典港乐无损"),
    ("cantopop", "hk_ballad", "melancholy", "富士山下", "陈奕迅", "What's Going On...?", "Hi-Res 24/96", 0.78, 259, "粤语高分无损"),
    ("cantopop", "hk_classic", "nostalgic", "风继续吹", "张国荣", "风继续吹", "DSD64", 0.84, 310, "港乐母带典藏"),
    ("cantopop", "hk_vocal", "warm", "千千阙歌", "陈慧娴", "永远是你的朋友", "FLAC", 0.76, 302, "粤语经典无损"),
    ("cantopop", "hk_ballad", "emotional", "遥远的她", "张学友", "Amour 遥远的她", "Hi-Res 24/96", 0.79, 258, "港乐男声无损"),
    ("cantopop", "hk_vocal", "intimate", "至少还有你", "林忆莲", "林忆莲's", "Hi-Res 24/96", 0.81, 272, "港乐人声精选"),
    # 3. western_pop (6)
    ("western_pop", "soul_pop", "dramatic", "Rolling in the Deep", "Adele", "21", "Hi-Res 24/96", 0.76, 228, "欧美高分无损"),
    ("western_pop", "synth_pop", "energetic", "Blinding Lights", "The Weeknd", "After Hours", "Hi-Res 24/96", 0.72, 200, "欧美 Hi-Res 热单"),
    ("western_pop", "alt_pop", "dreamy", "Birds of a Feather", "Billie Eilish", "HIT ME HARD AND SOFT", "Hi-Res 24/96", 0.79, 210, "高解析欧美流行"),
    ("western_pop", "brit_pop", "uplifting", "Viva La Vida", "Coldplay", "Viva La Vida", "FLAC", 0.74, 242, "欧美流行无损"),
    ("western_pop", "pop_anthem", "bright", "Cruel Summer", "Taylor Swift", "Lover", "Hi-Res 24/96", 0.68, 178, "欧美热榜无损"),
    ("western_pop", "pop_ballad", "warm", "Just the Way You Are", "Bruno Mars", "Doo-Wops & Hooligans", "FLAC", 0.70, 220, "欧美流行金曲"),
    # 4. jpop (6)
    ("jpop", "jp_ballad", "nostalgic", "First Love", "宇多田光", "First Love", "Hi-Res 24/96", 0.78, 257, "日音 Hi-Res 精选"),
    ("jpop", "jp_modern", "melancholy", "Lemon", "米津玄师", "STRAY SHEEP", "Hi-Res 24/96", 0.72, 255, "J-Pop 无损推荐"),
    ("jpop", "jp_upbeat", "energetic", "夜に駆ける", "YOASOBI", "THE BOOK", "FLAC", 0.65, 261, "日音人气无损"),
    ("jpop", "jp_vocal", "intimate", "行かないで", "玉置浩二", "玉置浩二 Best", "Master 24/192", 0.88, 378, "日系母带人声"),
    ("jpop", "jp_piano_pop", "emotional", "Pretender", "Official髭男dism", "Traveler", "Hi-Res 24/96", 0.74, 326, "日系流行无损"),
    ("jpop", "jp_soul_pop", "groovy", "死ぬのがいいわ", "藤井风", "HELP EVER HURT NEVER", "Hi-Res 24/96", 0.79, 185, "新锐日音高解析"),
    # 5. kpop (6)
    ("kpop", "kr_ballad", "calm", "Through the Night", "IU", "Palette", "FLAC", 0.72, 253, "韩语抒情无损"),
    ("kpop", "kr_rnb_pop", "dreamy", "Ditto", "NewJeans", "OMG", "Hi-Res 24/96", 0.70, 185, "K-Pop 高解析单曲"),
    ("kpop", "kr_vocal", "emotional", "Fine", "Taeyeon", "My Voice", "FLAC", 0.68, 209, "韩流实力人声"),
    ("kpop", "kr_acoustic", "melancholy", "How can I love the heartbreak", "AKMU", "SAILING", "FLAC", 0.73, 290, "韩系原声流行"),
    ("kpop", "kr_dance_pop", "energetic", "Lovesick Girls", "BLACKPINK", "THE ALBUM", "FLAC", 0.66, 192, "韩流热门无损"),
    ("kpop", "kr_classic_pop", "dramatic", "HARU HARU", "BIGBANG", "Stand Up", "FLAC", 0.67, 255, "韩语经典无损"),
    # 6. indie (6)
    ("indie", "cn_post_rock", "dramatic", "杀死那个石家庄人", "万能青年旅店", "万能青年旅店", "FLAC", 0.82, 344, "独立摇滚无损"),
    ("indie", "tw_indie_rock", "intense", "大风吹", "草东没有派对", "丑奴儿", "FLAC", 0.74, 236, "独立音乐精选"),
    ("indie", "dream_pop", "relaxed", "My Jinji", "落日飞车", "Jinji Kikko", "Hi-Res 24/96", 0.81, 396, "独立迷幻氛围"),
    ("indie", "art_rock", "atmospheric", "Everything In Its Right Place", "Radiohead", "Kid A", "Hi-Res 24/96", 0.85, 251, "独立高解析经典"),
    ("indie", "tw_indie_pop", "warm", "披星戴月的想你", "告五人", "我肯定在几百年前就说过爱你", "FLAC", 0.75, 344, "独立流行无损"),
    ("indie", "cn_indie_folk", "airy", "奇妙能力歌", "陈粒", "如也", "FLAC", 0.77, 253, "独立民谣精选"),
    # 7. classical (6)
    ("classical", "symphony", "grand", "Beethoven Symphony No. 9 - II", "Herbert von Karajan", "Beethoven Symphonies", "Master 24/192", 0.98, 645, "宽声场交响母带"),
    ("classical", "baroque_strings", "bright", "The Four Seasons: Spring", "Vivaldi / Janine Jansen", "The Four Seasons", "Hi-Res 24/96", 0.95, 210, "古典弦乐试音"),
    ("classical", "romantic_orchestra", "expressive", "Symphony No. 5: Adagietto", "Gustav Mahler / Abbado", "Mahler Symphony No. 5", "DSD64", 0.97, 560, "高动态交响臻选"),
    ("classical", "impressionist_piano", "serene", "Clair de Lune", "Claude Debussy / Pollini", "Suite Bergamasque", "Hi-Res 24/96", 0.92, 312, "古典钢琴无损"),
    ("classical", "ballet_suite", "dramatic", "Swan Lake Suite: Scene", "Tchaikovsky / Gergiev", "Swan Lake", "Master 24/192", 0.96, 175, "管弦乐动态母带"),
    ("classical", "piano_concerto", "passionate", "Piano Concerto No. 2 - I", "Rachmaninoff / Ashkenazy", "Piano Concertos", "DSD64", 0.96, 650, "协奏曲宽声场"),
    # 8. jazz_blues (6)
    ("jazz_blues", "modal_jazz", "cool", "So What", "Miles Davis", "Kind of Blue", "Master 24/192", 0.96, 562, "24bit 爵士试音"),
    ("jazz_blues", "piano_trio", "intimate", "Waltz for Debby", "Bill Evans Trio", "Waltz for Debby", "DSD64", 0.97, 420, "宽声场爵士三重奏"),
    ("jazz_blues", "vocal_jazz", "warm", "The Look of Love", "Diana Krall", "The Look of Love", "Hi-Res 24/96", 0.93, 282, "爵士人声 Hi-Res"),
    ("jazz_blues", "cool_jazz", "relaxed", "Take Five", "Dave Brubeck Quartet", "Time Out", "Master 24/192", 0.95, 324, "高动态爵士经典"),
    ("jazz_blues", "soft_jazz_vocal", "gentle", "Don't Know Why", "Norah Jones", "Come Away With Me", "DSD64", 0.94, 186, "爵士人声母带"),
    ("jazz_blues", "trumpet_jazz", "nocturnal", "Autumn Leaves", "Chet Baker", "Chet in Paris", "Hi-Res 24/96", 0.92, 285, "深夜小号爵士"),
    # 9. audiophile_vocal (6)
    ("audiophile_vocal", "cn_hifi_female", "intimate", "渡口", "蔡琴", "民歌蔡琴", "Master 24/192", 0.97, 198, "发烧人声试音"),
    ("audiophile_vocal", "cn_hifi_bass", "warm", "船歌", "赵鹏", "人声低音炮", "DSD64", 0.96, 245, "低频下潜发烧盘"),
    ("audiophile_vocal", "cn_hifi_ethereal", "airy", "天空 (Unplugged)", "王菲", "天空", "Master 24/192", 0.95, 252, "高解析空灵人声"),
    ("audiophile_vocal", "cn_hifi_sweet", "gentle", "一水隔天涯", "陈洁丽", "一水隔天涯", "DSD64", 0.94, 238, "女声结像试音"),
    ("audiophile_vocal", "cn_hifi_silk", "warm", "烟花三月", "童丽", "对话 II", "DSD64", 0.93, 260, "发烧女声无损"),
    ("audiophile_vocal", "cn_hifi_classic", "nostalgic", "月亮代表我的心", "邓丽君", "岛国之情歌", "Master 24/192", 0.95, 208, "经典母带人声"),
    # 10. new_age_ambient (6)
    ("new_age_ambient", "neo_classical", "serene", "Merry Christmas Mr. Lawrence", "坂本龙一", "1996", "Master 24/192", 0.94, 286, "宽声场纯音母带"),
    ("new_age_ambient", "ambient_soundscape", "calm", "An Ending (Ascent)", "Brian Eno", "Apollo", "Hi-Res 24/96", 0.91, 264, "空间氛围纯音"),
    ("new_age_ambient", "celtic_new_age", "gentle", "Song from a Secret Garden", "Secret Garden", "Songs from a Secret Garden", "Hi-Res 24/96", 0.90, 213, "弦乐新世纪无损"),
    ("new_age_ambient", "piano_healing", "calm", "Summer", "久石让", "Kikujiro OST", "Hi-Res 24/96", 0.89, 178, "原声钢琴纯音"),
    ("new_age_ambient", "alpine_new_age", "airy", "Annie's Wonderland", "Bandari", "Wonderland", "FLAC", 0.86, 209, "轻音乐无损精选"),
    ("new_age_ambient", "modern_piano", "gentle", "River Flows in You", "Yiruma", "First Love", "Hi-Res 24/96", 0.88, 190, "纯音钢琴 Hi-Res"),
    # 11. chamber_solo (6)
    ("chamber_solo", "solo_cello", "deep", "Bach Cello Suite No. 1: Prelude", "Yo-Yo Ma", "Six Evolutions", "Master 24/192", 0.96, 155, "大提琴独奏母带"),
    ("chamber_solo", "solo_piano", "expressive", "Chopin Nocturne Op. 9 No. 2", "Martha Argerich", "Chopin Recital", "Hi-Res 24/96", 0.94, 272, "独奏钢琴 Hi-Res"),
    ("chamber_solo", "solo_violin", "crisp", "Bach Violin Partita No. 2", "Hilary Hahn", "Hilary Hahn Plays Bach", "Hi-Res 24/96", 0.95, 240, "小提琴厅堂录音"),
    ("chamber_solo", "baroque_keyboard", "focused", "Goldberg Variations: Aria", "Glenn Gould", "1981 Recording", "DSD64", 0.93, 185, "室内乐经典母带"),
    ("chamber_solo", "virtuoso_piano", "bright", "La Campanella", "Yuja Wang", "Fantasia", "Hi-Res 24/96", 0.95, 285, "高动态钢琴独奏"),
    ("chamber_solo", "solo_violin_caprice", "intense", "Caprice No. 24 in A Minor", "Itzhak Perlman", "Paganini 24 Caprices", "Hi-Res 24/96", 0.94, 265, "小提琴炫技试音"),
    # 12. live_soundboard (6)
    ("live_soundboard", "unplugged_rock", "live_stage", "Hotel California (Live 1994)", "Eagles", "Hell Freezes Over", "Master 24/192", 0.98, 432, "高解析宽声场试音"),
    ("live_soundboard", "unplugged_blues", "intimate", "Tears in Heaven (Unplugged)", "Eric Clapton", "Unplugged", "Hi-Res 24/96", 0.93, 276, "不插电现场母带"),
    ("live_soundboard", "live_guitar", "groovy", "Slow Dancing in a Burning Room (Live)", "John Mayer", "Where the Light Is", "Hi-Res 24/96", 0.92, 290, "洛杉矶现场无损"),
    ("live_soundboard", "live_cantopop", "dramatic", "浮夸 (DUO Live)", "陈奕迅", "DUO Concert", "FLAC", 0.86, 305, "红馆现场无损"),
    ("live_soundboard", "unplugged_grunge", "raw", "The Man Who Sold the World (Unplugged)", "Nirvana", "MTV Unplugged in NY", "Hi-Res 24/96", 0.91, 261, "不插电原声现场"),
    ("live_soundboard", "live_hk_rock", "energetic", "饿狼传说 (Live)", "张学友", "活出生命 Live", "FLAC", 0.87, 278, "现场母带无损"),
    # 13. rock_metal (6)
    ("rock_metal", "prog_rock", "spacious", "Comfortably Numb", "Pink Floyd", "The Wall", "Master 24/192", 0.94, 382, "前卫摇滚母带"),
    ("rock_metal", "classic_rock", "energetic", "Sultans of Swing", "Dire Straits", "Dire Straits", "Master 24/192", 0.93, 348, "发烧吉他摇滚"),
    ("rock_metal", "cn_rock", "uplifting", "蓝莲花", "许巍", "时光·漫步", "FLAC", 0.78, 272, "华语摇滚无损"),
    ("rock_metal", "heavy_metal", "intense", "Nothing Else Matters", "Metallica", "Metallica", "Hi-Res 24/96", 0.85, 388, "金属叙事高动态"),
    ("rock_metal", "opera_rock", "dramatic", "Bohemian Rhapsody", "Queen", "A Night at the Opera", "Master 24/192", 0.92, 355, "殿堂摇滚母带"),
    ("rock_metal", "hk_rock", "uplifting", "光辉岁月", "Beyond", "命运派对", "Hi-Res 24/96", 0.82, 302, "经典港乐摇滚"),
    # 14. folk_acoustic (6)
    ("folk_acoustic", "cn_folk", "warm", "贝加尔湖畔", "李健", "依然", "Hi-Res 24/96", 0.86, 245, "原声民谣 Hi-Res"),
    ("folk_acoustic", "guitar_ballad", "melancholy", "山丘", "李宗盛", "山丘", "FLAC", 0.84, 405, "原声吉他民谣"),
    ("folk_acoustic", "urban_folk", "reflective", "消愁", "毛不易", "平凡的一天", "FLAC", 0.78, 261, "华语民谣无损"),
    ("folk_acoustic", "western_folk", "intimate", "The Sound of Silence", "Simon & Garfunkel", "Sounds of Silence", "Hi-Res 24/96", 0.88, 185, "经典原声民谣"),
    ("folk_acoustic", "city_folk", "nostalgic", "成都", "赵雷", "无法长大", "FLAC", 0.79, 328, "原声弹唱无损"),
    ("folk_acoustic", "road_folk", "uplifting", "平凡之路", "朴树", "猎户星座", "Hi-Res 24/96", 0.82, 301, "民谣摇滚无损"),
    # 15. rnb_soul (6)
    ("rnb_soul", "cn_rnb", "warm", "爱很简单", "陶喆", "David Tao", "FLAC", 0.76, 269, "华语 R&B 经典"),
    ("rnb_soul", "neo_soul", "smooth", "爱爱爱", "方大同", "爱爱爱", "Hi-Res 24/96", 0.80, 212, "灵魂乐无损精选"),
    ("rnb_soul", "alt_rnb", "dreamy", "Pink + White", "Frank Ocean", "Blonde", "Hi-Res 24/96", 0.82, 184, "R&B 空间人声"),
    ("rnb_soul", "classic_soul", "warm", "If I Ain't Got You", "Alicia Keys", "The Diary of Alicia Keys", "Hi-Res 24/96", 0.83, 228, "灵魂钢琴无损"),
    ("rnb_soul", "modern_soul", "intimate", "Best Part", "Daniel Caesar", "Freudian", "Hi-Res 24/96", 0.84, 209, "灵魂乐吉他无损"),
    ("rnb_soul", "cn_soul", "emotional", "说散就散", "袁娅维", "TIARA", "FLAC", 0.77, 242, "华语灵魂人声"),
    # 16. hiphop (6)
    ("hiphop", "west_coast", "intense", "HUMBLE.", "Kendrick Lamar", "DAMN.", "Hi-Res 24/96", 0.68, 177, "说唱高解析低频"),
    ("hiphop", "jazz_hop", "relaxed", "Feather", "Nujabes", "Modal Soul", "FLAC", 0.84, 175, "爵士说唱无损"),
    ("hiphop", "cn_hiphop", "groovy", "差不多先生", "MC HotDog", "差不多先生", "FLAC", 0.62, 238, "华语说唱经典"),
    ("hiphop", "boom_bap", "energetic", "Lose Yourself", "Eminem", "8 Mile OST", "Hi-Res 24/96", 0.70, 326, "硬核嘻哈无损"),
    ("hiphop", "cn_trap_folk", "dramatic", "沧海一声笑 (说唱版)", "GAI", "光宗耀祖", "FLAC", 0.66, 198, "国风说唱无损"),
    ("hiphop", "cn_lyric_rap", "reflective", "亲密爱人 2017", "法老", "生于未来", "FLAC", 0.64, 215, "叙事说唱精选"),
    # 17. edm_synthwave (6)
    ("edm_synthwave", "french_house", "groovy", "Get Lucky", "Daft Punk", "Random Access Memories", "Master 24/192", 0.94, 369, "电子母带参考盘"),
    ("edm_synthwave", "electronic_ambient", "dreamy", "火花", "LAWA", "火花", "Hi-Res 24/96", 0.84, 218, "延续电子氛围"),
    ("edm_synthwave", "retrowave", "nocturnal", "Nightcall", "Kavinsky", "OutRun", "Hi-Res 24/96", 0.82, 258, "合成器夜色氛围"),
    ("edm_synthwave", "progressive_edm", "uplifting", "Wake Me Up", "Avicii", "True", "FLAC", 0.72, 247, "旋律电音无损"),
    ("edm_synthwave", "synth_pop_house", "melancholy", "Instant Crush", "Daft Punk", "Random Access Memories", "Master 24/192", 0.93, 337, "高解析合成器"),
    ("edm_synthwave", "melodic_edm", "atmospheric", "Faded", "Alan Walker", "Different World", "FLAC", 0.71, 212, "旋律电子无损"),
    # 18. city_pop_funk (6)
    ("city_pop_funk", "tokyo_city_pop", "breezy", "Plastic Love", "竹内玛莉亚", "Variety", "Hi-Res 24/96", 0.88, 293, "City Pop 无损"),
    ("city_pop_funk", "vintage_city_pop", "nostalgic", "Stay With Me", "松原美纪", "Pocket Park", "Hi-Res 24/96", 0.86, 312, "80s 都市流行"),
    ("city_pop_funk", "tatsuro_groove", "bright", "Ride on Time", "山下达郎", "RIDE ON TIME", "Master 24/192", 0.90, 355, "日系放克母带"),
    ("city_pop_funk", "modern_funk", "groovy", "Dean Town", "Vulfpeck", "The Beautiful Game", "Hi-Res 24/96", 0.87, 213, "高解析放克律动"),
    ("city_pop_funk", "summer_city_pop", "breezy", "Remember Summer Days", "杏里", "Timely!!", "Hi-Res 24/96", 0.85, 295, "夏日都市放克"),
    ("city_pop_funk", "acid_jazz_funk", "groovy", "Virtual Insanity", "Jamiroquai", "Travelling Without Moving", "Hi-Res 24/96", 0.86, 229, "酸爵士放克无损"),
    # 19. guofeng_folk (6)
    ("guofeng_folk", "pipa_instrumental", "serene", "琵琶语", "林海", "琵琶相", "Master 24/192", 0.95, 290, "国风民乐试音"),
    ("guofeng_folk", "cn_orchestral", "cinematic", "卧虎藏龙", "谭盾 / 马友友", "Crouching Tiger OST", "DSD64", 0.96, 224, "民族器乐宽声场"),
    ("guofeng_folk", "guofeng_vocal", "ethereal", "大鱼", "周深", "大鱼海棠", "Hi-Res 24/96", 0.88, 313, "国风空灵无损"),
    ("guofeng_folk", "guofeng_pop", "graceful", "青花瓷", "周杰伦", "我很忙", "FLAC", 0.78, 239, "国风流行经典"),
    ("guofeng_folk", "pipa_solo", "intense", "十面埋伏", "方锦龙", "国乐大典", "Hi-Res 24/96", 0.93, 275, "琵琶瞬态试音"),
    ("guofeng_folk", "guofeng_ballad", "gentle", "卷珠帘", "霍尊", "天韵·霍尊", "FLAC", 0.82, 265, "东方美学无损"),
    # 20. gufeng_opera (6)
    ("gufeng_opera", "peking_opera_fusion", "dramatic", "新贵妃醉酒", "李玉刚", "新贵妃醉酒", "FLAC", 0.78, 234, "戏腔国风无损"),
    ("gufeng_opera", "opera_ballad", "melancholy", "赤伶", "HITA", "赤伶", "FLAC", 0.76, 268, "古风戏腔精选"),
    ("gufeng_opera", "gufeng_female", "graceful", "锦鲤抄", "银临", "腐草为萤", "FLAC", 0.74, 244, "古风人气无损"),
    ("gufeng_opera", "gufeng_narrative", "epic", "倾尽天下", "河图", "倾尽天下", "FLAC", 0.72, 265, "古风叙事经典"),
    ("gufeng_opera", "gufeng_rain", "melancholy", "清明雨上", "许嵩", "自定义", "FLAC", 0.71, 220, "古风抒情无损"),
    ("gufeng_opera", "opera_pop", "dramatic", "红颜", "胡彦斌", "Music 混合体", "FLAC", 0.75, 226, "古风戏腔金曲"),
    # 21. ost_score (6)
    ("ost_score", "hollywood_score", "epic", "Time", "Hans Zimmer", "Inception OST", "Master 24/192", 0.97, 275, "宽声场影视母带"),
    ("ost_score", "sci_fi_organ", "grand", "Cornfield Chase", "Hans Zimmer", "Interstellar OST", "Hi-Res 24/96", 0.96, 126, "管风琴动态试音"),
    ("ost_score", "anime_cinema", "nostalgic", "天空之城", "久石让", "Laputa OST", "Hi-Res 24/96", 0.92, 236, "银幕配乐无损"),
    ("ost_score", "italian_cinema", "warm", "Cinema Paradiso", "Ennio Morricone", "Cinema Paradiso", "Hi-Res 24/96", 0.94, 188, "经典电影原声"),
    ("ost_score", "tv_chamber_score", "dramatic", "Light of the Seven", "Ramin Djawadi", "Game of Thrones OST", "Hi-Res 24/96", 0.95, 589, "大动态剧集配乐"),
    ("ost_score", "cinema_ballad", "emotional", "My Heart Will Go On", "Celine Dion", "Titanic OST", "Master 24/192", 0.90, 280, "银幕人声母带"),
    # 22. acg_anime (6)
    ("acg_anime", "anime_rock", "energetic", "前前前世", "RADWIMPS", "君の名は。", "Hi-Res 24/96", 0.76, 285, "动漫原声高解析"),
    ("acg_anime", "anime_symphonic", "intense", "aLIEz", "泽野弘之", "ALDNOAH.ZERO", "Hi-Res 24/96", 0.84, 268, "燃系交响 ACG"),
    ("acg_anime", "anime_vocal", "dramatic", "Brave Shine", "Aimer", "DAWN", "Hi-Res 24/96", 0.78, 233, "ACG 实力人声"),
    ("acg_anime", "anime_op", "uplifting", "紅蓮華", "LiSA", "LEO-NiNE", "Hi-Res 24/96", 0.74, 238, "高人气动漫单曲"),
    ("acg_anime", "anime_idol_pop", "energetic", "アイドル", "YOASOBI", "THE BOOK 3", "Hi-Res 24/96", 0.72, 213, "动画主题曲无损"),
    ("acg_anime", "anime_epic_strings", "epic", "Swordland", "梶浦由记", "Sword Art Online OST", "Hi-Res 24/96", 0.86, 196, "ACG 交响配乐"),
    # 23. game_ost (6)
    ("game_ost", "game_symphony", "serene", "璃月 Liyue", "陈致逸 / HOYO-MiX", "皎月云间之梦", "Hi-Res 24/96", 0.95, 275, "游戏交响宽声场"),
    ("game_ost", "jrpg_piano", "nostalgic", "To Zanarkand", "植松伸夫", "Final Fantasy X OST", "Hi-Res 24/96", 0.91, 185, "经典游戏钢琴"),
    ("game_ost", "game_choral", "emotional", "Weight of the World", "冈部启一", "NieR:Automata OST", "Hi-Res 24/96", 0.92, 342, "游戏交响人声"),
    ("game_ost", "indie_game_strings", "calm", "Greenpath", "Christopher Larkin", "Hollow Knight OST", "Hi-Res 24/96", 0.90, 217, "独立游戏弦乐"),
    ("game_ost", "rpg_ambient", "serene", "Secunda", "Jeremy Soule", "Skyrim OST", "Hi-Res 24/96", 0.91, 125, "游戏空间氛围"),
    ("game_ost", "cn_action_score", "epic", "云宫迅音 (黑神话交响版)", "翟锦彦 / 8082Audio", "黑神话：悟空原声", "Master 24/192", 0.95, 240, "国产游戏交响"),
    # 24. podcast (6)
    ("podcast", "tech_talk", "informative", "内核恐慌：音频编码与无损听感", "内核恐慌", "Kernel Panic", "320k", 0.45, 3600, "科技播客精选"),
    ("podcast", "storytelling", "calm", "故事FM：深夜唱片店的故事", "故事FM", "StoryFM", "320k", 0.45, 2100, "纪实有声播客"),
    ("podcast", "business_talk", "informative", "疯投圈：独立音乐与流媒体", "疯投圈", "Crazy Capital", "320k", 0.45, 3300, "深度对谈播客"),
    ("podcast", "culture_talk", "reflective", "忽左忽右：黑胶与 HiFi 历史", "忽左忽右", "JustPod", "320k", 0.45, 2900, "人文播客推荐"),
    ("podcast", "daily_brief", "informative", "声动早咖啡：硬件音频新趋势", "声动早咖啡", "声动活泼", "320k", 0.45, 1200, "商业科技早报"),
    ("podcast", "media_talk", "reflective", "随机波动：声音与记忆空间", "随机波动", "Stochastic Volatility", "320k", 0.45, 3400, "文化对谈播客"),
)

_BUILTIN_RADIO_POOL: tuple[RadioTrack, ...] = tuple(
    RadioTrack(
        track_id=f"seed:{gid}:{idx:03d}",
        title=title,
        artist=artist,
        album=album,
        genre_id=gid,
        sub_genre=sub_genre,
        mood=mood,
        source="qq",
        rid=f"seed_{gid}_{idx:03d}",
        duration_s=duration_s,
        quality_hint=quality_hint,
        reason_tag=reason_tag,
        hifi_stage_score=stage_score,
    )
    for idx, (gid, sub_genre, mood, title, artist, album, quality_hint, stage_score, duration_s, reason_tag)
    in enumerate(_BUILTIN_SEED_ROWS, start=1)
)


def get_builtin_radio_seed_pool() -> tuple[RadioTrack, ...]:
    """Return curated offline lossless radio seeds across all 24 genres.

    When :mod:`cozone.core.music_recommender` (M15) is merged in the workspace,
    any additional non-duplicate seed tracks from its 24-genre seed pool are
    seamlessly appended after the built-in catalog.
    """
    tracks: list[RadioTrack] = list(_BUILTIN_RADIO_POOL)
    seen_ids = {t.track_id for t in tracks}
    seen_pairs = {(t.title.lower(), t.artist.lower()) for t in tracks}
    try:
        from . import music_recommender as _rec  # type: ignore[import-not-found]

        pool_fn = getattr(_rec, "get_builtin_24genre_seed_pool", None)
        if callable(pool_fn):
            for idx, item in enumerate(pool_fn()):
                normalized = normalize_radio_track(item, fallback_index=10_000 + idx)
                if normalized is None:
                    continue
                pair = (normalized.title.lower(), normalized.artist.lower())
                if normalized.track_id in seen_ids or pair in seen_pairs:
                    continue
                seen_ids.add(normalized.track_id)
                seen_pairs.add(pair)
                tracks.append(normalized)
    except Exception:
        pass
    return tuple(tracks)


def _accepts_cancel_arg(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = list(sig.parameters.values())
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
        return False
    return "cancel" in sig.parameters


class SmartHiFiRadioController:
    """Stateful scheduler for Endless Personal HiFi Radar FM, Daily 30, and 24-Genre Radios."""

    def __init__(
        self,
        *,
        window_size: int = DEFAULT_WINDOW_SIZE,
        prefetch_ahead: int = DEFAULT_PREFETCH_AHEAD,
        prefetch_resolver: Callable[[RadioTrack, str], Any] | None = None,
        taste_callback: Callable[[dict[str, Any]], Any] | None = None,
        taste_store: Any = None,
        taste_snapshot: Any = None,
        candidate_provider: Callable[..., Sequence[Any]] | None = None,
        max_prefetch_workers: int = 2,
        fast_skip_threshold_ms: int = DEFAULT_FAST_SKIP_MS,
        consecutive_skip_pivot_count: int = DEFAULT_SKIP_PIVOT_STREAK,
        rng_seed: int | None = None,
        allow_builtin_fallback: bool = True,
    ) -> None:
        self._window_size = max(1, int(window_size))
        self._prefetch_ahead = max(0, min(int(prefetch_ahead), self._window_size))
        self._prefetch_resolver = prefetch_resolver
        self._resolver_wants_cancel = _accepts_cancel_arg(prefetch_resolver) if callable(prefetch_resolver) else False
        self._taste_callback = taste_callback
        self._taste_store = taste_store
        self._taste_snapshot = taste_snapshot
        self._candidate_provider = candidate_provider
        self._max_prefetch_workers = max(1, min(int(max_prefetch_workers), 4))
        self._fast_skip_threshold_ms = max(1, int(fast_skip_threshold_ms))
        self._consecutive_skip_pivot_count = max(1, int(consecutive_skip_pivot_count))
        self._rng = random.Random(rng_seed)
        self._allow_builtin_fallback = bool(allow_builtin_fallback)

        self._lock = threading.RLock()
        self._shutdown_flag = False
        self._generation = 0
        self._cancel_event = threading.Event()
        self._executor: ThreadPoolExecutor | None = None

        self._mode_id: str = ""
        self._mode_meta: dict[str, Any] = {}
        self._quality: str = "hires"

        self._supplied_candidates: list[RadioTrack] = []
        self._active_pool: list[RadioTrack] = []
        self._builtin_pool: tuple[RadioTrack, ...] = get_builtin_radio_seed_pool()
        self._known_tracks: dict[str, RadioTrack] = {t.track_id: t for t in self._builtin_pool}

        self._buffer: list[RadioTrack] = []
        self._current_track: RadioTrack | None = None
        self._played_ids: set[str] = set()
        self._history: list[str] = []

        self._disliked_ids: set[str] = set()
        self._disliked_artists: set[str] = set()
        self._unplayable_ids: set[str] = set()
        self._suppressed_buckets: set[str] = set()

        # Dynamic in-session taste adjustments
        self._genre_bias: dict[str, float] = {}
        self._artist_bias: dict[str, float] = {}
        self._bucket_bias: dict[str, float] = {}

        # Real-time consecutive fast-skip tracking (sub-genre/genre + explicit mood)
        self._skip_streak_bucket: str = ""
        self._skip_streak_count: int = 0
        self._skip_streak_tracks: list[RadioTrack] = []
        self._skip_mood_bucket: str = ""
        self._skip_mood_count: int = 0
        self._pivot_count: int = 0

        # Daily Mix 30 deterministic state + manual refresh overrides (bounded by _MAX_DAILY_CACHE_DAYS)
        self._daily_refresh_nonce: OrderedDict[str, int] = OrderedDict()
        self._daily_mix_cache: OrderedDict[str, list[RadioTrack]] = OrderedDict()
        self._daily_previous_ids: OrderedDict[str, set[str]] = OrderedDict()

        # Bounded background prefetch bookkeeping (generation-guarded)
        self._prefetch_futures: dict[tuple[int, str], Future[Any]] = {}
        self._prefetch_in_flight: set[tuple[int, str]] = set()
        self._prefetched_results: dict[str, Any] = {}
        self._prefetch_errors: int = 0

    # ---- read-only properties ----

    @property
    def window_size(self) -> int:
        return self._window_size

    @property
    def prefetch_ahead(self) -> int:
        return self._prefetch_ahead

    @property
    def current_mode(self) -> str:
        with self._lock:
            return self._mode_id

    @property
    def current_quality(self) -> str:
        with self._lock:
            return self._quality

    @property
    def current_track(self) -> RadioTrack | None:
        with self._lock:
            return self._current_track

    @property
    def is_shutdown(self) -> bool:
        with self._lock:
            return self._shutdown_flag

    @property
    def suppressed_buckets(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._suppressed_buckets)

    @property
    def disliked_track_ids(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._disliked_ids)

    @property
    def unplayable_track_ids(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._unplayable_ids)

    def is_track_unplayable(self, track_id: str) -> bool:
        tid = str(track_id or "").strip()
        if not tid:
            return False
        with self._lock:
            return tid in self._unplayable_ids

    def mark_track_unplayable(self, track_id: str) -> None:
        """Circuit-breaker: exclude ``track_id`` for the rest of this session so it never re-queues."""
        tid = str(track_id or "").strip()
        if not tid:
            return
        with self._lock:
            track = self._lookup_track_locked(tid)
            self._unplayable_ids.add(tid)
            if track is not None:
                if track.track_id:
                    self._unplayable_ids.add(track.track_id)
                if track.rid and track.rid.strip():
                    self._unplayable_ids.add(track.rid.strip())

            # Purge matching tracks immediately from buffer, active pool, prefetches, and daily cache.
            removed_buf_ids: list[str] = []
            kept_buf: list[RadioTrack] = []
            for t in self._buffer:
                if self._is_track_unplayable_locked(t):
                    removed_buf_ids.append(t.track_id)
                else:
                    kept_buf.append(t)
            self._buffer = kept_buf
            self._active_pool = [t for t in self._active_pool if not self._is_track_unplayable_locked(t)]

            for rtid in set(removed_buf_ids) | {tid}:
                self._cancel_stale_track_prefetch_locked(rtid)
                self._invalidate_daily_cache_for_track_locked(rtid)
            if track is not None and track.track_id and track.track_id != tid:
                self._cancel_stale_track_prefetch_locked(track.track_id)
                self._invalidate_daily_cache_for_track_locked(track.track_id)

            if not self._shutdown_flag and self._mode_id:
                self._refill_buffer_locked()
                self._schedule_prefetches_locked()

    def clear_unplayable_tracks(self) -> None:
        """Reset session unplayable circuit-breaker state."""
        with self._lock:
            self._unplayable_ids.clear()

    @property
    def pivot_count(self) -> int:
        with self._lock:
            return self._pivot_count

    def current_mode_info(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._mode_meta)

    # ---- public API ----

    def start_mode(
        self,
        mode_id: str,
        *,
        candidates: Sequence[Any] | None = None,
        quality: str = "hires",
        date_key: str | None = None,
        refresh: bool = False,
    ) -> list[RadioTrack]:
        """Start or switch radio mode, resetting lookahead buffer and cancelling stale prefetches."""
        meta = describe_mode(mode_id)
        normalized_mode = str(meta["mode_id"])
        default_genre = str(meta.get("genre_id") or "cpop")

        with self._lock:
            if self._shutdown_flag:
                raise RuntimeError("SmartHiFiRadioController has been shut down")

            # Cancel any previous generation's prefetches cleanly.
            self._cancel_active_prefetches_locked()
            self._generation += 1
            self._cancel_event = threading.Event()

            self._mode_id = normalized_mode
            self._mode_meta = meta
            self._quality = str(quality or meta.get("default_quality") or "hires").strip().lower()

            self._buffer.clear()
            self._current_track = None
            self._played_ids.clear()
            self._history.clear()
            self._suppressed_buckets.clear()
            self._reset_skip_streak_locked()
            self._prefetched_results.clear()

            explicit_candidates = candidates is not None
            if explicit_candidates:
                norm_list = self._normalize_candidates_locked(candidates, default_genre=default_genre)
                self._supplied_candidates = norm_list
            elif not self._supplied_candidates:
                self._supplied_candidates = []

            if normalized_mode == MODE_DAILY_MIX_30:
                daily = self._build_daily_mix_locked(
                    date_key=date_key,
                    limit=30,
                    refresh=refresh,
                    candidates=candidates,
                )
                self._active_pool = list(daily)
            else:
                self._active_pool = self._prepare_mode_pool_locked(
                    normalized_mode,
                    meta,
                    explicit_candidates=explicit_candidates,
                )

            self._refill_buffer_locked()
            self._schedule_prefetches_locked()
            return list(self._buffer)

    def next_track(self) -> RadioTrack | None:
        """Advance to the next track in the sliding lookahead buffer and replenish."""
        with self._lock:
            if self._shutdown_flag or not self._mode_id:
                return None
            while True:
                if not self._buffer:
                    self._refill_buffer_locked()
                if not self._buffer:
                    return None
                track = self._buffer.pop(0)
                if self._is_track_unplayable_locked(track):
                    self._cancel_stale_track_prefetch_locked(track.track_id)
                    continue
                break
            self._current_track = track
            self._played_ids.add(track.track_id)
            self._history.append(track.track_id)
            self._known_tracks[track.track_id] = track

            self._refill_buffer_locked()
            self._schedule_prefetches_locked()
            return track

    def peek_upcoming(self, n: int = 3) -> list[RadioTrack]:
        """Return up to ``n`` upcoming tracks from the sliding lookahead buffer without advancing."""
        count = max(0, int(n))
        with self._lock:
            if self._shutdown_flag or count == 0:
                return []
            return list(self._buffer[:count])

    def report_feedback(
        self,
        track_id: str,
        event_type: str,
        played_ms: int = 0,
        duration_ms: int = 0,
    ) -> dict[str, Any]:
        """Record playback feedback and execute real-time sub-genre/mood skip adaptation."""
        tid = str(track_id or "").strip()
        raw_event = str(event_type or "").strip().lower()
        played = max(0, int(played_ms or 0))
        duration = max(0, int(duration_ms or 0))

        callbacks_to_emit: list[dict[str, Any]] = []
        pivot_triggered = False
        pivoted_bucket = ""
        removed_from_queue = 0

        with self._lock:
            track = self._lookup_track_locked(tid)
            is_fast_skip = self._classify_fast_skip(raw_event, played, duration)

            if raw_event == "dislike":
                normalized_event = "dislike"
            elif is_fast_skip:
                normalized_event = "fast_skip"
            elif raw_event in ("complete", "play_complete"):
                normalized_event = "play_complete"
            elif raw_event in ("like", "favorite"):
                normalized_event = "favorite"
            elif raw_event == "replay":
                normalized_event = "replay"
            elif raw_event in ("skip", "next", "partial", "play_partial"):
                normalized_event = "play_partial"
            else:
                normalized_event = raw_event or "play_partial"

            weight = _EVENT_WEIGHTS.get(normalized_event, 0.0)
            if normalized_event == "play_partial" and duration > 0:
                ratio = played / max(1, duration)
                weight = 0.8 if ratio >= 0.40 else 0.1

            # Apply affinity updates
            if track is not None:
                self._apply_session_bias_locked(track, weight)

            if normalized_event == "dislike":
                self._disliked_ids.add(tid)
                self._reset_skip_streak_locked()
                if track is not None and track.artist:
                    self._artist_bias[track.artist.lower()] = self._artist_bias.get(track.artist.lower(), 0.0) - 3.0
                removed_from_queue = self._remove_track_from_buffer_locked(tid)
                self._invalidate_daily_cache_for_track_locked(tid)
                if not self._shutdown_flag and self._mode_id:
                    self._refill_buffer_locked()
                    self._schedule_prefetches_locked()
            elif is_fast_skip:
                bucket = track_adaptation_key(track) if track is not None else ""
                explicit_mood = (
                    f"mood:{str(track.mood or '').strip().lower()}"
                    if (track is not None and str(track.mood or "").strip())
                    else ""
                )

                if bucket and bucket == self._skip_streak_bucket:
                    self._skip_streak_count += 1
                    if track is not None:
                        self._skip_streak_tracks.append(track)
                elif bucket:
                    self._skip_streak_bucket = bucket
                    self._skip_streak_count = 1
                    self._skip_streak_tracks = [track] if track is not None else []
                else:
                    self._skip_streak_bucket = ""
                    self._skip_streak_count = 0
                    self._skip_streak_tracks.clear()

                if explicit_mood and explicit_mood == self._skip_mood_bucket:
                    self._skip_mood_count += 1
                elif explicit_mood:
                    self._skip_mood_bucket = explicit_mood
                    self._skip_mood_count = 1
                else:
                    self._skip_mood_bucket = ""
                    self._skip_mood_count = 0

                bucket_hit = bool(bucket and self._skip_streak_count >= self._consecutive_skip_pivot_count)
                mood_hit = bool(explicit_mood and self._skip_mood_count >= self._consecutive_skip_pivot_count)

                if bucket_hit or mood_hit:
                    pivot_triggered = True
                    pivoted_bucket = bucket if bucket_hit else explicit_mood
                    self._pivot_count += 1
                    if bucket_hit:
                        self._suppressed_buckets.add(bucket)
                    if mood_hit:
                        self._suppressed_buckets.add(explicit_mood)

                    # Immediately pivot the upcoming lookahead queue away from the suppressed bucket!
                    removed_from_queue = self._pivot_buffer_away_locked()
                    self._reset_skip_streak_locked()
                    if not self._shutdown_flag and self._mode_id:
                        self._refill_buffer_locked()
                        self._schedule_prefetches_locked()
            else:
                # Non-fast-skip (completion, partial >= 20s, favorite, replay) resets consecutive skip streak.
                self._reset_skip_streak_locked()
                if normalized_event == "favorite" and track is not None:
                    b = track_adaptation_key(track)
                    self._suppressed_buckets.discard(b)

            event_record = self._make_feedback_event_locked(
                track_id=tid,
                track=track,
                event_type=normalized_event,
                played_ms=played,
                duration_ms=duration,
                weight=weight,
                pivot_triggered=pivot_triggered,
                pivoted_bucket=pivoted_bucket,
            )
            callbacks_to_emit.append(event_record)

            if pivot_triggered:
                pivot_record = self._make_feedback_event_locked(
                    track_id=tid,
                    track=track,
                    event_type="skip_pivot",
                    played_ms=played,
                    duration_ms=duration,
                    weight=_EVENT_WEIGHTS["skip_pivot"],
                    pivot_triggered=True,
                    pivoted_bucket=pivoted_bucket,
                )
                callbacks_to_emit.append(pivot_record)

            result = {
                "track_id": tid,
                "event_type": normalized_event,
                "fast_skip": is_fast_skip,
                "consecutive_skips": self._consecutive_skip_pivot_count if pivot_triggered else self._skip_streak_count,
                "pivot_triggered": pivot_triggered,
                "pivoted_bucket": pivoted_bucket,
                "removed_from_queue": removed_from_queue,
                "upcoming_ids": [t.track_id for t in self._buffer],
            }

        for ev in callbacks_to_emit:
            self._emit_taste_event(ev)
        return result

    def dislike_and_replace(self, track_id: str) -> RadioTrack | None:
        """Permanently dislike ``track_id``, log negative taste feedback, and return a fresh replacement."""
        tid = str(track_id or "").strip()
        event_record: dict[str, Any] | None = None
        replacement: RadioTrack | None = None

        with self._lock:
            track = self._lookup_track_locked(tid)
            self._disliked_ids.add(tid)
            self._reset_skip_streak_locked()
            if track is not None:
                self._apply_session_bias_locked(track, _EVENT_WEIGHTS["dislike"])
                if track.artist:
                    self._artist_bias[track.artist.lower()] = self._artist_bias.get(track.artist.lower(), 0.0) - 3.0

            self._invalidate_daily_cache_for_track_locked(tid)
            self._prefetched_results.pop(tid, None)

            # Case A: disliked track is queued inside the lookahead buffer -> swap in place
            idx_in_buf = next((i for i, t in enumerate(self._buffer) if t.track_id == tid), None)
            if idx_in_buf is not None:
                self._buffer.pop(idx_in_buf)
                self._cancel_stale_track_prefetch_locked(tid)
                replacement = self._pick_single_candidate_locked(
                    avoid_artist=track.artist if track is not None else "",
                    avoid_bucket=track_adaptation_key(track) if track is not None else "",
                )
                if replacement is not None:
                    self._buffer.insert(idx_in_buf, replacement)
                self._refill_buffer_locked()
                self._schedule_prefetches_locked()
            # Case B: disliked track is the currently playing track -> advance immediately
            elif self._current_track is not None and self._current_track.track_id == tid:
                self._played_ids.add(tid)
                self._refill_buffer_locked()
                if self._buffer:
                    replacement = self._buffer.pop(0)
                    self._current_track = replacement
                    self._played_ids.add(replacement.track_id)
                    self._history.append(replacement.track_id)
                    self._known_tracks[replacement.track_id] = replacement
                else:
                    self._current_track = None
                self._refill_buffer_locked()
                self._schedule_prefetches_locked()
            # Case C: disliked track is from an external shelf / daily mix -> return fresh replacement
            else:
                replacement = self._pick_single_candidate_locked(
                    avoid_artist=track.artist if track is not None else "",
                    avoid_bucket=track_adaptation_key(track) if track is not None else "",
                )
                if replacement is not None:
                    self._known_tracks[replacement.track_id] = replacement

            event_record = self._make_feedback_event_locked(
                track_id=tid,
                track=track,
                event_type="dislike",
                played_ms=0,
                duration_ms=track.duration_s * 1000 if track is not None else 0,
                weight=_EVENT_WEIGHTS["dislike"],
                pivot_triggered=False,
                pivoted_bucket="",
            )

        if event_record is not None:
            self._emit_taste_event(event_record)
        return replacement

    def daily_mix_tracks(
        self,
        date_key: str | None = None,
        limit: int = 30,
        *,
        refresh: bool = False,
        candidates: Sequence[Any] | None = None,
    ) -> list[RadioTrack]:
        """Return date-seeded deterministic Daily 30 Lossless Mix with manual refresh override."""
        with self._lock:
            return self._build_daily_mix_locked(
                date_key=date_key,
                limit=limit,
                refresh=refresh,
                candidates=candidates,
            )

    def refresh_daily_mix(
        self,
        date_key: str | None = None,
        limit: int = 30,
        *,
        candidates: Sequence[Any] | None = None,
    ) -> list[RadioTrack]:
        """Convenience wrapper for manual Daily 30 refresh override."""
        return self.daily_mix_tracks(date_key=date_key, limit=limit, refresh=True, candidates=candidates)

    def get_prefetched(self, track_id: str) -> Any | None:
        """Return cached background pre-resolution payload for ``track_id`` if ready."""
        with self._lock:
            return self._prefetched_results.get(str(track_id or "").strip())

    def wait_for_prefetch(self, timeout: float = 2.0) -> bool:
        """Wait for in-flight background prefetches of the active generation to settle."""
        with self._lock:
            gen = self._generation
            futures = [fut for (g, _tid), fut in self._prefetch_futures.items() if g == gen]
        if not futures:
            return True
        _done, not_done = wait_futures(futures, timeout=max(0.0, float(timeout)))
        return len(not_done) == 0

    def shutdown(self) -> None:
        """Idempotently cancel pending background prefetches and tear down worker threads safely."""
        with self._lock:
            if self._shutdown_flag:
                return
            self._shutdown_flag = True
            self._cancel_active_prefetches_locked()
            self._generation += 1
            self._buffer.clear()
            self._prefetched_results.clear()
            executor = self._executor
            self._executor = None

        # Shut down executor OUTSIDE self._lock to guarantee zero deadlock with finishing workers.
        if executor is not None:
            try:
                executor.shutdown(wait=True, cancel_futures=True)
            except TypeError:
                executor.shutdown(wait=True)

    # ---- internal helpers ----

    def _classify_fast_skip(self, raw_event: str, played_ms: int, duration_ms: int) -> bool:
        if raw_event == "fast_skip":
            return played_ms < self._fast_skip_threshold_ms
        if raw_event in ("skip", "next"):
            if duration_ms > 0 and played_ms >= int(duration_ms * 0.85):
                return False
            return played_ms < self._fast_skip_threshold_ms
        return False

    def _reset_skip_streak_locked(self) -> None:
        self._skip_streak_bucket = ""
        self._skip_streak_count = 0
        self._skip_streak_tracks.clear()
        self._skip_mood_bucket = ""
        self._skip_mood_count = 0

    def _normalize_candidates_locked(self, items: Sequence[Any], *, default_genre: str) -> list[RadioTrack]:
        out: list[RadioTrack] = []
        seen: set[str] = set()
        for idx, raw in enumerate(items):
            track = normalize_radio_track(raw, default_genre=default_genre, fallback_index=idx)
            if track is None or track.track_id in seen:
                continue
            if is_spam_track(track.title, track.artist):
                continue
            seen.add(track.track_id)
            out.append(track)
            self._known_tracks[track.track_id] = track
        return out

    def _is_track_unplayable_locked(self, track: RadioTrack) -> bool:
        if not self._unplayable_ids:
            return False
        if track.track_id in self._unplayable_ids:
            return True
        if track.rid and track.rid in self._unplayable_ids:
            return True
        return False

    def _lookup_track_locked(self, track_id: str) -> RadioTrack | None:
        if self._current_track is not None and (
            self._current_track.track_id == track_id or (self._current_track.rid and self._current_track.rid == track_id)
        ):
            return self._current_track
        found = self._known_tracks.get(track_id)
        if found is not None:
            return found
        for t in self._buffer:
            if t.track_id == track_id or (t.rid and t.rid == track_id):
                return t
        for t in self._active_pool:
            if t.track_id == track_id or (t.rid and t.rid == track_id):
                return t
        return None

    def _apply_session_bias_locked(self, track: RadioTrack, weight: float) -> None:
        delta = max(-2.5, min(2.5, weight * 0.25))
        if track.genre_id:
            self._genre_bias[track.genre_id] = max(
                -4.0, min(4.0, self._genre_bias.get(track.genre_id, 0.0) + delta)
            )
        if track.artist:
            akey = track.artist.lower()
            self._artist_bias[akey] = max(-4.0, min(4.0, self._artist_bias.get(akey, 0.0) + delta))
        bkey = track_adaptation_key(track)
        if bkey:
            self._bucket_bias[bkey] = max(-4.0, min(4.0, self._bucket_bias.get(bkey, 0.0) + delta))

    def _prepare_mode_pool_locked(
        self,
        mode_id: str,
        meta: Mapping[str, Any],
        *,
        explicit_candidates: bool = False,
    ) -> list[RadioTrack]:
        primary = [t for t in self._supplied_candidates if not self._is_track_unplayable_locked(t)]
        if mode_id.startswith(MODE_GENRE_RADIO_PREFIX):
            target_genre = str(meta.get("genre_id") or "").lower()
            matching_supplied = [t for t in primary if t.genre_id == target_genre]
            if matching_supplied:
                return matching_supplied
            if self._candidate_provider is not None:
                return []
            if self._allow_builtin_fallback:
                return [
                    t for t in self._builtin_pool
                    if t.genre_id == target_genre and not self._is_track_unplayable_locked(t)
                ]
            return []

        if mode_id == MODE_AUDIOPHILE_STAGE_FM:
            pool = [t for t in primary if self._is_audiophile_stage_candidate(t)]
            if pool:
                return pool
            if primary and explicit_candidates:
                return sorted(
                    primary,
                    key=lambda t: (quality_purity_score(t.quality_hint) + t.hifi_stage_score),
                    reverse=True,
                )
            if self._candidate_provider is not None:
                return []
            if self._allow_builtin_fallback:
                return [
                    t for t in self._builtin_pool
                    if self._is_audiophile_stage_candidate(t) and not self._is_track_unplayable_locked(t)
                ]
            return []

        # personal_radar_fm
        if primary:
            return primary
        if self._candidate_provider is not None:
            return []
        if self._allow_builtin_fallback:
            return [t for t in self._builtin_pool if not self._is_track_unplayable_locked(t)]
        return []

    def _is_audiophile_stage_candidate(self, track: RadioTrack) -> bool:
        return (
            is_lossless_quality(track.quality_hint)
            and (track.hifi_stage_score >= 0.72 or track.genre_id in _AUDIOPHILE_STAGE_GENRES)
        )

    def _taste_affinity_score_locked(self, track: RadioTrack) -> float:
        score = 0.0
        snap = self._taste_snapshot
        if snap is not None:
            g_aff = getattr(snap, "genre_affinity", None)
            if isinstance(g_aff, Mapping):
                score += float(g_aff.get(track.genre_id, 0.0)) * 0.45
            a_aff = getattr(snap, "artist_affinity", None)
            if isinstance(a_aff, Mapping) and track.artist:
                score += float(a_aff.get(track.artist, a_aff.get(track.artist.lower(), 0.0))) * 0.35
            disliked_tracks = getattr(snap, "disliked_tracks", ())
            if track.track_id in disliked_tracks:
                score -= 100.0
            disliked_artists = getattr(snap, "disliked_artists", ())
            if track.artist and (track.artist in disliked_artists or track.artist.lower() in disliked_artists):
                score -= 8.0

        score += self._genre_bias.get(track.genre_id, 0.0) * 0.30
        if track.artist:
            score += self._artist_bias.get(track.artist.lower(), 0.0) * 0.25
        score += self._bucket_bias.get(track_adaptation_key(track), 0.0) * 0.35
        return score

    def _score_candidate_locked(self, track: RadioTrack, *, mode_id: str, recent_artists: set[str]) -> float:
        purity = quality_purity_score(track.quality_hint)
        taste = self._taste_affinity_score_locked(track)
        artist_penalty = -0.75 if (track.artist and track.artist.lower() in recent_artists) else 0.0
        if mode_id == MODE_AUDIOPHILE_STAGE_FM:
            stage_bonus = track.hifi_stage_score * 1.4 + (0.35 if track.genre_id in _AUDIOPHILE_STAGE_GENRES else 0.0)
            return purity * 1.25 + stage_bonus + taste * 0.5 + artist_penalty
        return purity * 0.85 + track.hifi_stage_score * 0.30 + taste + artist_penalty

    def _pull_more_from_provider_locked(self, exclude_ids: set[str], needed: int) -> list[RadioTrack]:
        if not callable(self._candidate_provider) or needed <= 0:
            return []
        default_genre = str(self._mode_meta.get("genre_id") or "cpop")
        try:
            raw_batch = self._candidate_provider(
                self._mode_id,
                set(exclude_ids),
                set(self._suppressed_buckets),
                needed,
            )
        except TypeError:
            try:
                raw_batch = self._candidate_provider(self._mode_id, needed)
            except Exception:
                return []
        except Exception:
            return []
        if not raw_batch:
            return []
        normalized = self._normalize_candidates_locked(raw_batch, default_genre=default_genre)
        added: list[RadioTrack] = []
        existing_ids = {t.track_id for t in self._active_pool}
        for track in normalized:
            if self._is_track_unplayable_locked(track):
                continue
            if track.track_id not in existing_ids:
                self._active_pool.append(track)
                existing_ids.add(track.track_id)
                added.append(track)
        return added

    def _fallback_builtin_candidates_locked(self, exclude_ids: set[str]) -> list[RadioTrack]:
        if not self._allow_builtin_fallback:
            return []
        if self._mode_id == MODE_DAILY_MIX_30:
            return []
        if self._mode_id.startswith(MODE_GENRE_RADIO_PREFIX):
            target_genre = str(self._mode_meta.get("genre_id") or "").lower()
            exact = [
                t for t in self._builtin_pool
                if t.genre_id == target_genre
                and t.track_id not in exclude_ids
                and not self._is_track_unplayable_locked(t)
                and not _track_matches_suppressed(t, self._suppressed_buckets)
            ]
            if exact:
                return exact
            # Only pivot to sibling genres in the same musical family when real-time skip
            # suppression explicitly pushed the user away from the target genre's buckets.
            if not self._suppressed_buckets:
                return []
            family_id = str(self._mode_meta.get("family_id") or "")
            siblings = set(_FAMILY_GENRES.get(family_id, ()))
            return [
                t for t in self._builtin_pool
                if t.genre_id in siblings
                and t.track_id not in exclude_ids
                and not self._is_track_unplayable_locked(t)
                and not _track_matches_suppressed(t, self._suppressed_buckets)
            ]
        if self._mode_id == MODE_AUDIOPHILE_STAGE_FM:
            return [
                t for t in self._builtin_pool
                if self._is_audiophile_stage_candidate(t)
                and t.track_id not in exclude_ids
                and not self._is_track_unplayable_locked(t)
                and not _track_matches_suppressed(t, self._suppressed_buckets)
            ]
        # personal_radar_fm
        return [
            t for t in self._builtin_pool
            if t.track_id not in exclude_ids
            and not self._is_track_unplayable_locked(t)
            and not _track_matches_suppressed(t, self._suppressed_buckets)
        ]

    def _refill_buffer_locked(self) -> None:
        if not self._mode_id:
            return
        needed = self._window_size - len(self._buffer)
        if needed <= 0:
            return

        exclude_ids = (
            set(self._played_ids)
            | set(self._disliked_ids)
            | set(self._unplayable_ids)
            | {t.track_id for t in self._buffer}
        )
        if self._current_track is not None:
            exclude_ids.add(self._current_track.track_id)
        if self._taste_snapshot is not None:
            exclude_ids |= set(getattr(self._taste_snapshot, "disliked_tracks", ()))

        def _eligible(pool: Sequence[RadioTrack]) -> list[RadioTrack]:
            return [
                t for t in pool
                if t.track_id not in exclude_ids
                and not self._is_track_unplayable_locked(t)
                and not _track_matches_suppressed(t, self._suppressed_buckets)
            ]

        # For daily_mix_30, preserve the deterministic daily sequence order!
        if self._mode_id == MODE_DAILY_MIX_30:
            for track in _eligible(self._active_pool):
                self._buffer.append(track)
                exclude_ids.add(track.track_id)
                if len(self._buffer) >= self._window_size:
                    break
            return

        while len(self._buffer) < self._window_size:
            candidates = _eligible(self._active_pool)
            if len(candidates) < (self._window_size - len(self._buffer)):
                self._pull_more_from_provider_locked(exclude_ids, max(self._window_size, 8))
                candidates = _eligible(self._active_pool)

            if not candidates:
                candidates = self._fallback_builtin_candidates_locked(exclude_ids)
                if candidates:
                    existing_ids = {t.track_id for t in self._active_pool}
                    for track in candidates:
                        if track.track_id not in existing_ids:
                            self._active_pool.append(track)
                            existing_ids.add(track.track_id)

            if not candidates:
                break

            recent_artists = {
                t.artist.lower()
                for t in ([self._current_track] if self._current_track else []) + self._buffer[-2:]
                if t is not None and t.artist
            }
            best = max(
                candidates,
                key=lambda t: (
                    self._score_candidate_locked(t, mode_id=self._mode_id, recent_artists=recent_artists),
                    t.track_id,
                ),
            )
            self._buffer.append(best)
            exclude_ids.add(best.track_id)
            self._known_tracks[best.track_id] = best

    def _pick_single_candidate_locked(self, *, avoid_artist: str = "", avoid_bucket: str = "") -> RadioTrack | None:
        exclude_ids = (
            set(self._played_ids)
            | set(self._disliked_ids)
            | set(self._unplayable_ids)
            | {t.track_id for t in self._buffer}
        )
        if self._current_track is not None:
            exclude_ids.add(self._current_track.track_id)

        avoid_artist_l = avoid_artist.strip().lower()
        pools: list[Sequence[RadioTrack]] = [self._active_pool, self._supplied_candidates]
        if self._allow_builtin_fallback:
            pools.append(self._builtin_pool)

        if self._candidate_provider is not None:
            self._pull_more_from_provider_locked(exclude_ids, 4)

        best_candidate: RadioTrack | None = None
        best_score = float("-inf")
        seen_checked: set[str] = set()
        for pool in pools:
            for track in pool:
                if track.track_id in exclude_ids or track.track_id in seen_checked:
                    continue
                seen_checked.add(track.track_id)
                if self._is_track_unplayable_locked(track):
                    continue
                if _track_matches_suppressed(track, self._suppressed_buckets):
                    continue
                if self._mode_id.startswith(MODE_GENRE_RADIO_PREFIX):
                    target_g = str(self._mode_meta.get("genre_id") or "")
                    if target_g and track.genre_id != target_g:
                        continue
                score = self._score_candidate_locked(
                    track,
                    mode_id=self._mode_id or MODE_PERSONAL_RADAR_FM,
                    recent_artists={avoid_artist_l} if avoid_artist_l else set(),
                )
                if avoid_bucket and track_adaptation_key(track) == avoid_bucket:
                    score -= 1.2
                if score > best_score:
                    best_score = score
                    best_candidate = track
            if best_candidate is not None:
                break
        return best_candidate

    def _remove_track_from_buffer_locked(self, track_id: str) -> int:
        before = len(self._buffer)
        self._buffer = [t for t in self._buffer if t.track_id != track_id]
        removed = before - len(self._buffer)
        if removed:
            self._cancel_stale_track_prefetch_locked(track_id)
        return removed

    def _pivot_buffer_away_locked(self) -> int:
        kept: list[RadioTrack] = []
        removed_ids: list[str] = []
        for track in self._buffer:
            if _track_matches_suppressed(track, self._suppressed_buckets):
                removed_ids.append(track.track_id)
            else:
                kept.append(track)
        self._buffer = kept
        for rid in removed_ids:
            self._cancel_stale_track_prefetch_locked(rid)
        return len(removed_ids)

    def _invalidate_daily_cache_for_track_locked(self, track_id: str) -> None:
        for dkey in list(self._daily_mix_cache.keys()):
            if any(
                t.track_id == track_id or (t.rid and t.rid == track_id)
                for t in self._daily_mix_cache[dkey]
            ):
                del self._daily_mix_cache[dkey]

    def _build_daily_mix_locked(
        self,
        *,
        date_key: str | None,
        limit: int,
        refresh: bool,
        candidates: Sequence[Any] | None,
    ) -> list[RadioTrack]:
        resolved_date = str(date_key or "").strip() or datetime.date.today().isoformat()
        target_limit = max(1, int(limit))

        if refresh:
            prev_cached = self._daily_mix_cache.get(resolved_date)
            if prev_cached:
                self._daily_previous_ids[resolved_date] = {t.track_id for t in prev_cached}
                self._daily_previous_ids.move_to_end(resolved_date)
                while len(self._daily_previous_ids) > _MAX_DAILY_CACHE_DAYS:
                    self._daily_previous_ids.popitem(last=False)
            self._daily_refresh_nonce[resolved_date] = self._daily_refresh_nonce.get(resolved_date, 0) + 1
            self._daily_refresh_nonce.move_to_end(resolved_date)
            while len(self._daily_refresh_nonce) > _MAX_DAILY_CACHE_DAYS:
                self._daily_refresh_nonce.popitem(last=False)
            self._daily_mix_cache.pop(resolved_date, None)

        nonce = self._daily_refresh_nonce.get(resolved_date, 0)
        if candidates is None and not refresh and resolved_date in self._daily_mix_cache:
            self._daily_mix_cache.move_to_end(resolved_date)
            cached = [
                t for t in self._daily_mix_cache[resolved_date]
                if t.track_id not in self._disliked_ids and not self._is_track_unplayable_locked(t)
            ]
            if len(cached) >= min(target_limit, len(self._daily_mix_cache[resolved_date])):
                return list(cached[:target_limit])

        # Build deduplicated candidate universe in canonical track_id order for strict determinism.
        pool_map: dict[str, RadioTrack] = {}
        source_items: list[RadioTrack] = []
        if candidates is not None:
            source_items = self._normalize_candidates_locked(candidates, default_genre="cpop")
        elif self._supplied_candidates:
            source_items = list(self._supplied_candidates)

        for track in source_items:
            if track.track_id not in self._disliked_ids and not self._is_track_unplayable_locked(track):
                pool_map.setdefault(track.track_id, track)

        if self._allow_builtin_fallback and len(pool_map) < max(target_limit * 2, 60):
            for track in self._builtin_pool:
                if track.track_id not in self._disliked_ids and not self._is_track_unplayable_locked(track):
                    pool_map.setdefault(track.track_id, track)

        canonical_pool = sorted(pool_map.values(), key=lambda t: t.track_id)
        if not canonical_pool:
            return []

        digest = hashlib.sha256(f"cozone:daily_mix_30:{resolved_date}:r{nonce}".encode("utf-8")).digest()
        rng = random.Random(int.from_bytes(digest[:8], "big"))
        prev_ids = self._daily_previous_ids.get(resolved_date, set()) if nonce > 0 else set()

        scored: list[tuple[float, str, RadioTrack]] = []
        for track in canonical_pool:
            purity = quality_purity_score(track.quality_hint)
            taste = self._taste_affinity_score_locked(track)
            jitter = rng.uniform(0.0, 0.55)
            fresh_penalty = -0.65 if track.track_id in prev_ids else 0.0
            total = purity * 1.15 + track.hifi_stage_score * 0.25 + taste * 0.65 + jitter + fresh_penalty
            scored.append((total, track.track_id, track))

        scored.sort(key=lambda item: (-item[0], item[1]))

        # Select with artist diversity cap (max 2 per artist, then relax if pool is tiny).
        selected: list[RadioTrack] = []
        artist_counts: dict[str, int] = {}
        overflow: list[RadioTrack] = []
        for _score, _tid, track in scored:
            akey = track.artist.lower() if track.artist else ""
            if akey and artist_counts.get(akey, 0) >= 2:
                overflow.append(track)
                continue
            selected.append(track)
            if akey:
                artist_counts[akey] = artist_counts.get(akey, 0) + 1
            if len(selected) >= target_limit:
                break

        if len(selected) < target_limit:
            for track in overflow:
                selected.append(track)
                if len(selected) >= target_limit:
                    break

        # Light anti-adjacent-artist pass so back-to-back tracks vary cleanly.
        ordered: list[RadioTrack] = []
        remaining = list(selected)
        while remaining:
            last_artist = ordered[-1].artist.lower() if (ordered and ordered[-1].artist) else ""
            pick_idx = 0
            if last_artist:
                for idx, cand in enumerate(remaining):
                    if cand.artist.lower() != last_artist:
                        pick_idx = idx
                        break
            ordered.append(remaining.pop(pick_idx))

        self._daily_previous_ids[resolved_date] = {t.track_id for t in ordered}
        self._daily_previous_ids.move_to_end(resolved_date)
        while len(self._daily_previous_ids) > _MAX_DAILY_CACHE_DAYS:
            self._daily_previous_ids.popitem(last=False)
        if candidates is None:
            self._daily_mix_cache[resolved_date] = list(ordered)
            self._daily_mix_cache.move_to_end(resolved_date)
            while len(self._daily_mix_cache) > _MAX_DAILY_CACHE_DAYS:
                self._daily_mix_cache.popitem(last=False)
        return list(ordered[:target_limit])

    # ---- bounded background prefetch (generation-guarded & cancellation-safe) ----

    def _ensure_executor_locked(self) -> ThreadPoolExecutor | None:
        if self._shutdown_flag or not callable(self._prefetch_resolver):
            return None
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_prefetch_workers,
                thread_name_prefix="cozone-radio-prefetch",
            )
        return self._executor

    def _cancel_active_prefetches_locked(self) -> None:
        self._cancel_event.set()
        for fut in list(self._prefetch_futures.values()):
            fut.cancel()
        self._prefetch_futures.clear()
        self._prefetch_in_flight.clear()

    def _cancel_stale_track_prefetch_locked(self, track_id: str) -> None:
        self._prefetched_results.pop(track_id, None)
        for key in list(self._prefetch_futures.keys()):
            if key[1] == track_id:
                fut = self._prefetch_futures.pop(key)
                fut.cancel()
                self._prefetch_in_flight.discard(key)

    def _schedule_prefetches_locked(self) -> None:
        if self._shutdown_flag or not callable(self._prefetch_resolver) or self._prefetch_ahead <= 0:
            return
        executor = self._ensure_executor_locked()
        if executor is None:
            return

        gen = self._generation
        cancel_ev = self._cancel_event
        quality = self._quality
        resolver = self._prefetch_resolver
        wants_cancel = self._resolver_wants_cancel

        targets = self._buffer[:self._prefetch_ahead]
        target_ids = {t.track_id for t in targets}

        # Cancel any queued futures in this generation that fell outside the next-2 prefetch window.
        for (fgen, ftid), fut in list(self._prefetch_futures.items()):
            if fgen != gen or (ftid not in target_ids and not fut.done()):
                fut.cancel()
                self._prefetch_futures.pop((fgen, ftid), None)
                self._prefetch_in_flight.discard((fgen, ftid))

        for track in targets:
            if self._is_track_unplayable_locked(track):
                continue
            key = (gen, track.track_id)
            if track.track_id in self._prefetched_results or key in self._prefetch_in_flight:
                continue
            self._prefetch_in_flight.add(key)
            fut = executor.submit(
                self._run_prefetch_task,
                gen,
                cancel_ev,
                track,
                quality,
                resolver,
                wants_cancel,
            )
            self._prefetch_futures[key] = fut

    def _run_prefetch_task(
        self,
        generation: int,
        cancel_ev: threading.Event,
        track: RadioTrack,
        quality: str,
        resolver: Callable[..., Any],
        wants_cancel: bool,
    ) -> Any:
        try:
            if cancel_ev.is_set():
                return None
            with self._lock:
                if self._shutdown_flag or generation != self._generation:
                    return None

            if wants_cancel:
                resolved = resolver(track, quality, cancel=cancel_ev.is_set)
            else:
                resolved = resolver(track, quality)

            with self._lock:
                if (
                    not self._shutdown_flag
                    and not cancel_ev.is_set()
                    and generation == self._generation
                    and not self._is_track_unplayable_locked(track)
                ):
                    self._prefetched_results[track.track_id] = resolved
            return resolved
        except Exception:
            with self._lock:
                self._prefetch_errors += 1
            _log.debug("SmartHiFiRadioController prefetch failed for %s", track.track_id, exc_info=True)
            return None
        finally:
            with self._lock:
                self._prefetch_in_flight.discard((generation, track.track_id))

    # ---- taste feedback emission ----

    def _make_feedback_event_locked(
        self,
        *,
        track_id: str,
        track: RadioTrack | None,
        event_type: str,
        played_ms: int,
        duration_ms: int,
        weight: float,
        pivot_triggered: bool,
        pivoted_bucket: str,
    ) -> dict[str, Any]:
        return {
            "track_id": track_id,
            "title": track.title if track is not None else "",
            "artist": track.artist if track is not None else "",
            "album": track.album if track is not None else "",
            "genre_id": track.genre_id if track is not None else "",
            "sub_genre": track.sub_genre if track is not None else "",
            "mood": track.mood if track is not None else "",
            "event_type": event_type,
            "played_ms": played_ms,
            "duration_ms": duration_ms,
            "weight": float(weight),
            "mode_id": self._mode_id,
            "quality": self._quality,
            "pivot_triggered": pivot_triggered,
            "pivoted_bucket": pivoted_bucket,
            "timestamp": time.time(),
        }

    def _emit_taste_event(self, event: dict[str, Any]) -> None:
        if callable(self._taste_callback):
            try:
                self._taste_callback(event)
            except Exception:
                _log.debug("SmartHiFiRadioController taste_callback error", exc_info=True)
        store = self._taste_store
        if store is not None:
            try:
                if event["event_type"] == "dislike" and hasattr(store, "record_dislike"):
                    store.record_dislike(
                        event["track_id"],
                        artist=event.get("artist", ""),
                        genre_id=event.get("genre_id", ""),
                    )
                elif hasattr(store, "record_play_event"):
                    store.record_play_event(
                        track_id=event["track_id"],
                        title=event.get("title", ""),
                        artist=event.get("artist", ""),
                        album=event.get("album", ""),
                        genre_ids=[event["genre_id"]] if event.get("genre_id") else [],
                        event_type=event["event_type"],
                        played_ms=event.get("played_ms", 0),
                        duration_ms=event.get("duration_ms", 0),
                        quality_tier=event.get("quality", "hires"),
                    )
            except Exception:
                _log.debug("SmartHiFiRadioController taste_store error", exc_info=True)


# Alias matching cross-module SmartRadioSession contract.
SmartRadioSession = SmartHiFiRadioController

_SESSION_UNPLAYABLE_LOCK = threading.RLock()
_SESSION_UNPLAYABLE_IDS: set[str] = set()
_SESSION_UNPLAYABLE_ORDER: deque[str] = deque()


def mark_track_unplayable(
    target: SmartHiFiRadioController | str,
    track_id: str | None = None,
) -> None:
    """Mark a track unplayable on a radio session (or record in module session registry)."""
    if isinstance(target, SmartHiFiRadioController):
        if track_id:
            target.mark_track_unplayable(track_id)
        return
    if hasattr(target, "mark_track_unplayable") and track_id is not None:
        target.mark_track_unplayable(track_id)
        return
    tid = str(target or "").strip()
    if tid:
        with _SESSION_UNPLAYABLE_LOCK:
            if tid not in _SESSION_UNPLAYABLE_IDS:
                _SESSION_UNPLAYABLE_IDS.add(tid)
                _SESSION_UNPLAYABLE_ORDER.append(tid)
                while len(_SESSION_UNPLAYABLE_IDS) > _MAX_SESSION_UNPLAYABLE_IDS and _SESSION_UNPLAYABLE_ORDER:
                    oldest = _SESSION_UNPLAYABLE_ORDER.popleft()
                    _SESSION_UNPLAYABLE_IDS.discard(oldest)


def get_session_unplayable_tracks() -> frozenset[str]:
    with _SESSION_UNPLAYABLE_LOCK:
        return frozenset(_SESSION_UNPLAYABLE_IDS)


def clear_session_unplayable_tracks() -> None:
    with _SESSION_UNPLAYABLE_LOCK:
        _SESSION_UNPLAYABLE_IDS.clear()
        _SESSION_UNPLAYABLE_ORDER.clear()


__all__ = [
    "ALL_24_GENRE_IDS",
    "DEFAULT_FAST_SKIP_MS",
    "DEFAULT_PREFETCH_AHEAD",
    "DEFAULT_SKIP_PIVOT_STREAK",
    "DEFAULT_WINDOW_SIZE",
    "MODE_AUDIOPHILE_STAGE_FM",
    "MODE_DAILY_MIX_30",
    "MODE_GENRE_RADIO_PREFIX",
    "MODE_PERSONAL_RADAR_FM",
    "RADIO_MODE_SPECS",
    "RadioTrack",
    "SmartHiFiRadioController",
    "SmartRadioSession",
    "clear_session_unplayable_tracks",
    "describe_mode",
    "get_builtin_radio_seed_pool",
    "get_session_unplayable_tracks",
    "is_lossless_quality",
    "is_spam_track",
    "mark_track_unplayable",
    "normalize_radio_track",
    "quality_purity_score",
    "track_adaptation_key",
]
