"""Local privacy-first behavioral ledger & dual-timescale music taste profile store.

Persists listening behavior, Thompson Sampling genre bandit posteriors,
disliked entities, and session co-occurrence edges inside ``music_library.db``
(SQLite WAL mode) with zero cloud telemetry and strict anonymized summary
export for configuration backups.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Sequence, TypeVar

from .music_library_store import (
    MusicLibraryStore,
    _exec,
    _query_all,
    _query_one,
)

_T = TypeVar("_T")

TASTE_SUMMARY_SCHEMA = "cozone.music-taste-summary.v1"

ACOUSTIC_DIM_NAMES: tuple[str, ...] = (
    "vocal_intimacy",
    "soundstage_width",
    "sub_bass_energy",
    "instrumental_purity",
    "dynamic_range",
    "tempo_energy",
    "era_warmth",
    "hires_priority",
)

DEFAULT_ACOUSTIC_PROFILE: tuple[float, ...] = (
    0.5,
    0.5,
    0.5,
    0.5,
    0.5,
    0.5,
    0.5,
    0.65,
)

# Canonical 24 music genres aligned with cozone.core.music_genre_taxonomy (6 families x 24 genres).
ALL_24_GENRE_IDS: tuple[str, ...] = (
    # pop_region
    "cpop",
    "cantopop",
    "western_pop",
    "jpop",
    "kpop",
    "indie",
    # hifi_instrumental
    "classical",
    "jazz_blues",
    "audiophile_vocal",
    "new_age_ambient",
    "chamber_solo",
    "live_soundboard",
    # rock_groove
    "rock_metal",
    "folk_acoustic",
    "rnb_soul",
    "hiphop",
    "edm_synthwave",
    "city_pop_funk",
    # eastern_screen
    "guofeng_folk",
    "gufeng_opera",
    "ost_score",
    "acg_anime",
    "game_ost",
    "podcast",
)

VALID_GENRE_IDS: frozenset[str] = frozenset(ALL_24_GENRE_IDS)

# Built-in 8D acoustic centroids used as fallback when music_genre_taxonomy is not loaded.
_FALLBACK_GENRE_CENTROIDS: dict[str, tuple[float, ...]] = {
    "cpop": (0.82, 0.52, 0.45, 0.35, 0.48, 0.56, 0.62, 0.65),
    "cantopop": (0.85, 0.56, 0.40, 0.42, 0.54, 0.50, 0.80, 0.72),
    "western_pop": (0.76, 0.58, 0.62, 0.32, 0.46, 0.68, 0.48, 0.64),
    "jpop": (0.74, 0.58, 0.50, 0.42, 0.52, 0.72, 0.52, 0.70),
    "kpop": (0.72, 0.55, 0.74, 0.25, 0.44, 0.82, 0.38, 0.60),
    "indie": (0.70, 0.66, 0.46, 0.58, 0.64, 0.54, 0.65, 0.74),
    "classical": (0.12, 0.96, 0.48, 0.98, 0.96, 0.42, 0.76, 0.98),
    "jazz_blues": (0.56, 0.86, 0.55, 0.85, 0.88, 0.52, 0.86, 0.94),
    "audiophile_vocal": (0.96, 0.82, 0.42, 0.78, 0.86, 0.34, 0.84, 0.96),
    "new_age_ambient": (0.20, 0.90, 0.44, 0.88, 0.80, 0.24, 0.72, 0.88),
    "chamber_solo": (0.15, 0.84, 0.32, 0.96, 0.92, 0.38, 0.82, 0.95),
    "live_soundboard": (0.68, 0.94, 0.58, 0.80, 0.90, 0.62, 0.78, 0.96),
    "rock_metal": (0.58, 0.72, 0.76, 0.52, 0.62, 0.86, 0.56, 0.76),
    "folk_acoustic": (0.84, 0.68, 0.34, 0.82, 0.76, 0.42, 0.84, 0.84),
    "rnb_soul": (0.86, 0.64, 0.68, 0.46, 0.60, 0.58, 0.74, 0.74),
    "hiphop": (0.74, 0.48, 0.90, 0.20, 0.42, 0.76, 0.40, 0.55),
    "edm_synthwave": (0.36, 0.78, 0.86, 0.40, 0.64, 0.82, 0.44, 0.78),
    "city_pop_funk": (0.70, 0.72, 0.64, 0.56, 0.66, 0.70, 0.88, 0.80),
    "guofeng_folk": (0.62, 0.82, 0.40, 0.86, 0.78, 0.44, 0.84, 0.88),
    "gufeng_opera": (0.88, 0.76, 0.36, 0.72, 0.70, 0.46, 0.82, 0.82),
    "ost_score": (0.28, 0.94, 0.66, 0.90, 0.92, 0.54, 0.68, 0.94),
    "acg_anime": (0.74, 0.66, 0.56, 0.48, 0.58, 0.78, 0.46, 0.72),
    "game_ost": (0.24, 0.92, 0.64, 0.86, 0.88, 0.66, 0.56, 0.90),
    "podcast": (0.94, 0.25, 0.18, 0.15, 0.35, 0.30, 0.50, 0.25),
}

# Lightweight built-in artist & keyword rules when music_genre_taxonomy is unavailable.
_FALLBACK_ARTIST_GENRES: dict[str, tuple[str, ...]] = {
    "lawa": ("cpop", "indie", "edm_synthwave"),
    "周杰伦": ("cpop", "rnb_soul"),
    "jay chou": ("cpop", "rnb_soul"),
    "陈奕迅": ("cantopop", "cpop"),
    "eason chan": ("cantopop", "cpop"),
    "张学友": ("cantopop", "audiophile_vocal"),
    "王菲": ("cantopop", "cpop", "indie"),
    "林忆莲": ("cantopop", "audiophile_vocal"),
    "邓紫棋": ("cpop", "rock_metal"),
    "周深": ("cpop", "gufeng_opera", "ost_score"),
    "毛不易": ("cpop", "folk_acoustic"),
    "蔡琴": ("audiophile_vocal", "cpop"),
    "赵鹏": ("audiophile_vocal", "folk_acoustic"),
    "陈洁丽": ("audiophile_vocal", "cantopop"),
    "许巍": ("rock_metal", "folk_acoustic"),
    "万能青年旅店": ("rock_metal", "indie"),
    "草东没有派对": ("rock_metal", "indie"),
    "坂本龙一": ("new_age_ambient", "chamber_solo", "ost_score"),
    "ryuichi sakamoto": ("new_age_ambient", "chamber_solo", "ost_score"),
    "久石让": ("ost_score", "classical"),
    "joe hisaishi": ("ost_score", "classical"),
    "泽野弘之": ("acg_anime", "ost_score"),
    "yoasobi": ("jpop", "acg_anime"),
    "米津玄师": ("jpop", "indie"),
    "宇多田光": ("jpop", "rnb_soul"),
    "hans zimmer": ("ost_score", "classical"),
    "miles davis": ("jazz_blues",),
    "bill evans": ("jazz_blues", "chamber_solo"),
    "norah jones": ("jazz_blues", "audiophile_vocal"),
    "diana krall": ("jazz_blues", "audiophile_vocal"),
    "daft punk": ("edm_synthwave", "city_pop_funk"),
    "pink floyd": ("rock_metal", "live_soundboard"),
    "radiohead": ("indie", "rock_metal"),
    "karajan": ("classical",),
    "yo-yo ma": ("chamber_solo", "classical"),
    "martha argerich": ("chamber_solo", "classical"),
    "yuja wang": ("chamber_solo", "classical"),
}

_FALLBACK_KEYWORD_GENRES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("podcast", ("podcast", "播客", "电台访谈", "有声书", "talk show")),
    ("classical", ("symphony", "concerto", "philharmonic", "交响", "协奏曲", "古典", "beethoven", "mozart", "bach", "chopin", "mahler", "tchaikovsky")),
    ("chamber_solo", ("sonata", "quartet", "cello", "violin solo", "piano solo", "室内乐", "独奏", "大提琴", "小提琴", "钢琴曲")),
    ("jazz_blues", ("jazz", "blues", "bebop", "bossa", "爵士", "蓝调", "萨克斯", "saxophone")),
    ("audiophile_vocal", ("发烧人声", "试音", "hifi人声", "人声测试", "渡口", "加州旅馆", "audiophile vocal")),
    ("live_soundboard", ("soundboard", "unplugged", "live at", "现场版", "演唱会", "live 24bit")),
    ("new_age_ambient", ("ambient", "new age", "meditation", "纯音乐", "新世纪", "冥想", "白噪音", "氛围音乐")),
    ("edm_synthwave", ("synthwave", "electronic", "edm", "techno", "trance", "house", "电子", "合成器", "赛博")),
    ("city_pop_funk", ("city pop", "citypop", "funk", "disco", "放克", "复古都市")),
    ("hiphop", ("hiphop", "hip-hop", "rap", "trap", "说唱", "嘻哈")),
    ("rnb_soul", ("r&b", "rnb", "soul", "灵魂乐")),
    ("rock_metal", ("rock", "metal", "punk", "grunge", "摇滚", "金属", "乐队")),
    ("folk_acoustic", ("folk", "acoustic", "民谣", "木吉他", "原声吉他")),
    ("guofeng_folk", ("国风", "民乐", "古筝", "二胡", "笛子", "琵琶")),
    ("gufeng_opera", ("古风", "戏腔", "京韵", "昆曲")),
    ("game_ost", ("game ost", "游戏原声", "原神", "黑神话", "final fantasy", "elden ring", "nier")),
    ("acg_anime", ("acg", "anime", "动漫", "番剧", "op", "ed", "vocaloid")),
    ("ost_score", ("ost", "soundtrack", "score", "影视原声", "配乐", "电影原声")),
    ("cantopop", ("粤语", "港乐", "cantopop", "香港")),
    ("jpop", ("jpop", "j-pop", "日音", "日语")),
    ("kpop", ("kpop", "k-pop", "韩流", "韩语")),
    ("indie", ("indie", "shoegaze", "dream pop", "独立音乐", "火花")),
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# Behavioral event weights
EVENT_WEIGHTS: dict[str, float] = {
    "favorite": 4.0,
    "local_import": 3.5,
    "replay": 3.0,
    "play_complete": 2.2,
    "play_partial": 0.8,
    "search_click": 1.5,
    "fast_skip": -1.8,
    "dislike": -6.0,
}

# Dual-timescale exponential decay parameters
TAU_SHORT_DAYS: float = 14.0
TAU_LONG_DAYS: float = 180.0
SHORT_TIMESCALE_WEIGHT: float = 0.65
LONG_TIMESCALE_WEIGHT: float = 0.35

# Thompson Sampling Beta prior parameters
BANDIT_PRIOR_ALPHA: float = 1.5
BANDIT_PRIOR_BETA: float = 1.5

# Normalization floor preserving single-event proportionality & decay ratios while bounding [-1, 1]
_AFFINITY_NORM_FLOOR: float = 6.0
_PINNED_GENRE_RAW_BOOST: float = 3.0
_AUTO_ARTIST_DISLIKE_THRESHOLD: int = 2
_ARTIST_DISLIKE_PREFIX: str = "artist:"
_MAX_COOCCURRENCE_SESSION_LEN: int = 100
_MAX_EVENTS_SCAN: int = 20_000
MAX_TASTE_EVENTS: int = 20_000
MAX_COOCCURRENCE_EDGES: int = 20_000
MAX_DISLIKED_ENTITIES: int = 4_096

_CACHED_TAGGER: Any = None
_CACHED_TAXONOMY_CHECKED: bool = False
_CACHED_TAXONOMY_CENTROIDS: dict[str, tuple[float, ...]] | None = None


@dataclass(frozen=True)
class UserTasteSnapshot:
    genre_affinity: dict[str, float]
    acoustic_profile: tuple[float, ...]
    artist_affinity: dict[str, float]
    bandit_posteriors: dict[str, tuple[float, float]]
    disliked_tracks: frozenset[str]
    disliked_artists: frozenset[str]
    recent_track_ids: tuple[str, ...]
    recent_seed_titles: tuple[str, ...]
    event_count: int
    cold_start: bool


def dual_timescale_decay(
    age_days: float,
    *,
    tau_short: float = TAU_SHORT_DAYS,
    tau_long: float = TAU_LONG_DAYS,
    short_weight: float = SHORT_TIMESCALE_WEIGHT,
    long_weight: float = LONG_TIMESCALE_WEIGHT,
) -> float:
    """Compute dual-timescale exponential decay: 0.65 * exp(-age/14d) + 0.35 * exp(-age/180d)."""
    age = max(0.0, float(age_days))
    ts = max(1e-6, float(tau_short))
    tl = max(1e-6, float(tau_long))
    return float(short_weight) * math.exp(-age / ts) + float(long_weight) * math.exp(-age / tl)


def classify_play_event(
    played_ms: int = 0,
    duration_ms: int = 0,
    *,
    event_type: str = "",
) -> tuple[str, float]:
    """Resolve canonical behavioral event_type and weight from explicit type or play ratio."""
    explicit = str(event_type or "").strip().lower()
    if explicit and explicit not in ("auto", "play"):
        if explicit in EVENT_WEIGHTS:
            return explicit, float(EVENT_WEIGHTS[explicit])
        if explicit == "play_brief":
            return "play_brief", 0.2

    p = max(0, int(played_ms or 0))
    d = max(0, int(duration_ms or 0))
    if d > 0:
        ratio = p / float(d)
        if ratio >= 0.85:
            return "play_complete", float(EVENT_WEIGHTS["play_complete"])
        if ratio >= 0.40:
            return "play_partial", float(EVENT_WEIGHTS["play_partial"])
        if p < 20_000 and ratio < 0.20:
            return "fast_skip", float(EVENT_WEIGHTS["fast_skip"])
        return "play_brief", 0.2

    if p >= 120_000:
        return "play_complete", float(EVENT_WEIGHTS["play_complete"])
    if p >= 30_000:
        return "play_partial", float(EVENT_WEIGHTS["play_partial"])
    if 0 < p < 20_000:
        return "fast_skip", float(EVENT_WEIGHTS["fast_skip"])
    return "play_brief", 0.0


def _load_taxonomy_bridge() -> tuple[Any, dict[str, tuple[float, ...]]]:
    """Lazily load cozone.core.music_genre_taxonomy when merged; otherwise use built-in fallback."""
    global _CACHED_TAGGER, _CACHED_TAXONOMY_CHECKED, _CACHED_TAXONOMY_CENTROIDS
    if _CACHED_TAXONOMY_CHECKED:
        return _CACHED_TAGGER, (_CACHED_TAXONOMY_CENTROIDS or _FALLBACK_GENRE_CENTROIDS)
    _CACHED_TAXONOMY_CHECKED = True
    try:
        from . import music_genre_taxonomy as _tax  # type: ignore[import-not-found]

        tagger_cls = getattr(_tax, "GenreAcousticTagger", None)
        genre_by_id = getattr(_tax, "GENRE_BY_ID", None)
        if tagger_cls is not None:
            _CACHED_TAGGER = tagger_cls()
        if isinstance(genre_by_id, dict) and genre_by_id:
            centroids: dict[str, tuple[float, ...]] = dict(_FALLBACK_GENRE_CENTROIDS)
            for gid, spec in genre_by_id.items():
                vec = getattr(spec, "acoustic_centroid", None)
                if isinstance(vec, (tuple, list)) and len(vec) == len(ACOUSTIC_DIM_NAMES):
                    centroids[str(gid)] = tuple(max(0.0, min(1.0, float(v))) for v in vec)
            _CACHED_TAXONOMY_CENTROIDS = centroids
    except Exception:
        _CACHED_TAGGER = None
        _CACHED_TAXONOMY_CENTROIDS = None
    return _CACHED_TAGGER, (_CACHED_TAXONOMY_CENTROIDS or _FALLBACK_GENRE_CENTROIDS)


def _normalize_genre_ids(raw: Sequence[str] | str | None) -> tuple[str, ...]:
    if raw is None:
        return ()
    tokens: list[str] = []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ()
        if text.startswith("[") and text.endswith("]"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    tokens.extend(str(x) for x in parsed)
                else:
                    tokens.append(text)
            except ValueError:
                tokens.extend(re.split(r"[,;|/\s]+", text))
        else:
            tokens.extend(re.split(r"[,;|/\s]+", text))
    else:
        for item in raw:
            if item is not None:
                tokens.append(str(item))
    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        g = tok.strip().lower()
        if g and g in VALID_GENRE_IDS and g not in seen:
            seen.add(g)
            out.append(g)
    return tuple(out)


def _infer_genres(
    title: str = "",
    artist: str = "",
    album: str = "",
    quality_tier: str = "",
    explicit_genre_ids: Sequence[str] | str | None = None,
) -> tuple[str, ...]:
    explicit = _normalize_genre_ids(explicit_genre_ids)
    if explicit:
        return explicit

    tagger, _centroids = _load_taxonomy_bridge()
    if tagger is not None and hasattr(tagger, "classify_track"):
        try:
            vec = tagger.classify_track(
                title=title,
                artist=artist,
                album=album,
                quality_hint=quality_tier,
            )
            ranked: list[str] = []
            primary = str(getattr(vec, "primary_genre", "") or "").strip().lower()
            if primary in VALID_GENRE_IDS:
                ranked.append(primary)
            gweights = getattr(vec, "genre_weights", None)
            if isinstance(gweights, dict):
                for gid, sc in sorted(gweights.items(), key=lambda kv: float(kv[1]), reverse=True):
                    g = str(gid).strip().lower()
                    if g in VALID_GENRE_IDS and g not in ranked and float(sc) >= 0.18:
                        ranked.append(g)
                        if len(ranked) >= 3:
                            break
            if ranked:
                return tuple(ranked)
        except Exception:
            pass

    # Self-contained fallback classifier
    artist_norm = " ".join(str(artist or "").strip().lower().split())
    combined = f"{title} {artist} {album}".strip().lower()
    found: list[str] = []

    if artist_norm:
        for known_artist, gids in _FALLBACK_ARTIST_GENRES.items():
            if artist_norm == known_artist or known_artist in artist_norm:
                for g in gids:
                    if g not in found:
                        found.append(g)
                break

    if combined:
        for gid, keywords in _FALLBACK_KEYWORD_GENRES:
            if any(kw in combined for kw in keywords):
                if gid not in found:
                    found.append(gid)
                if len(found) >= 3:
                    break

    if not found:
        if _CJK_RE.search(combined):
            found.append("cpop")
        elif combined:
            found.append("western_pop")

    return tuple(found[:3])


def _genre_shares(genre_ids: Sequence[str]) -> list[tuple[str, float]]:
    clean = [g for g in genre_ids if g in VALID_GENRE_IDS]
    if not clean:
        return []
    if len(clean) == 1:
        return [(clean[0], 1.0)]
    rest_share = 0.35 / float(len(clean) - 1)
    return [(clean[0], 0.65)] + [(g, rest_share) for g in clean[1:]]


def _acoustic_for_genres(genre_ids: Sequence[str], quality_tier: str = "") -> tuple[float, ...]:
    _tagger, centroids = _load_taxonomy_bridge()
    shares = _genre_shares(genre_ids)
    if not shares:
        base = list(DEFAULT_ACOUSTIC_PROFILE)
    else:
        acc = [0.0] * len(ACOUSTIC_DIM_NAMES)
        total_s = 0.0
        for gid, share in shares:
            vec = centroids.get(gid, DEFAULT_ACOUSTIC_PROFILE)
            for i in range(len(ACOUSTIC_DIM_NAMES)):
                acc[i] += share * vec[i]
            total_s += share
        base = [acc[i] / total_s for i in range(len(ACOUSTIC_DIM_NAMES))] if total_s > 0 else list(DEFAULT_ACOUSTIC_PROFILE)

    qt = str(quality_tier or "").strip().lower()
    if qt in ("dsd", "dsd64", "dsd128", "dsd256", "master", "hires", "hi-res"):
        base[7] = min(1.0, base[7] + 0.12)
    elif qt in ("lossless", "flac", "wav", "alac", "ape"):
        base[7] = min(1.0, base[7] + 0.06)

    return tuple(max(0.0, min(1.0, float(v))) for v in base)


def _normalize_affinity_map(raw: dict[str, float], *, floor: float = _AFFINITY_NORM_FLOOR) -> dict[str, float]:
    if not raw:
        return {}
    max_abs = max((abs(v) for v in raw.values()), default=0.0)
    denom = max(float(floor), max_abs)
    if denom <= 0.0:
        return {}
    return {k: round(v / denom, 6) for k, v in raw.items() if abs(v) > 1e-9}


def _norm_artist(artist: str) -> str:
    return " ".join(str(artist or "").strip().split())


def _bandit_deltas_for_weight(weight: float) -> tuple[float, float]:
    w = float(weight)
    if w > 0.0:
        return round(min(2.0, max(0.1, w * 0.45)), 4), 0.0
    if w < 0.0:
        return 0.0, round(min(3.0, max(0.2, abs(w) * 0.45)), 4)
    return 0.0, 0.0


def _infer_quality_tier_from_obj(obj: Any) -> str:
    if isinstance(obj, dict):
        qt = str(obj.get("quality_tier") or obj.get("quality_hint") or "").strip().lower()
        if qt:
            return qt
        codec = str(obj.get("codec") or "").strip().lower()
        bit_depth = int(obj.get("bit_depth") or 0)
        sample_rate = int(obj.get("sample_rate") or 0)
        lossless = bool(obj.get("lossless"))
    else:
        codec = str(getattr(obj, "codec", "") or "").strip().lower()
        bit_depth = int(getattr(obj, "bit_depth", 0) or 0)
        sample_rate = int(getattr(obj, "sample_rate", 0) or 0)
        lossless = bool(getattr(obj, "lossless", False))
    if codec in ("dsd", "dsf", "dff"):
        return "dsd"
    if lossless and (bit_depth >= 24 or sample_rate > 48000):
        return "hires"
    if lossless or codec in ("flac", "wav", "alac", "ape", "aiff"):
        return "lossless"
    return "standard" if codec else ""


def _resolve_synthetic_track_id(track_id: str, title: str, artist: str, source: str = "", song_id: str = "") -> str:
    tid = str(track_id or "").strip()
    if tid:
        return tid
    src = str(source or "").strip().lower()
    sid = str(song_id or "").strip()
    if src and sid:
        return f"{src}:{sid}"
    seed = f"{str(title or '').strip().lower()}|{str(artist or '').strip().lower()}"
    if not seed.strip("|"):
        return ""
    return "tr_" + hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:16]


class TasteProfileStore:
    """Privacy-first SQLite WAL behavioral ledger & dual-timescale taste profile store.

    Accepts either a ``db_path`` (sharing ``music_library.db``) or an existing
    :class:`MusicLibraryStore` instance. All SQLite cursors are deterministically
    closed and owned connections flush WAL on :meth:`close` for Windows safety.
    """

    def __init__(
        self,
        store_or_path: MusicLibraryStore | Path | str | None = None,
        *,
        db_path: Path | str | None = None,
        library_store: MusicLibraryStore | None = None,
    ) -> None:
        if library_store is None and isinstance(store_or_path, MusicLibraryStore):
            library_store = store_or_path
        elif db_path is None and store_or_path is not None and not isinstance(store_or_path, MusicLibraryStore):
            db_path = store_or_path

        if library_store is not None:
            self._library_store: MusicLibraryStore | None = library_store
            self._owns_library_store = False
            self.db_path = library_store.db_path
        else:
            self._library_store = MusicLibraryStore(db_path)
            self._owns_library_store = True
            self.db_path = self._library_store.db_path
        self._closed = False
        self._ensure_taste_schema()

    def _run_locked(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        store = self._library_store
        if store is None or self._closed:
            raise RuntimeError("TasteProfileStore is closed")
        return store._run_locked(fn)

    def _ensure_taste_schema(self) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                _exec(
                    conn,
                    """
                    CREATE TABLE IF NOT EXISTS music_taste_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        track_id TEXT,
                        title TEXT,
                        artist TEXT,
                        album TEXT,
                        genre_ids TEXT,
                        event_type TEXT,
                        played_ms INTEGER,
                        duration_ms INTEGER,
                        quality_tier TEXT,
                        weight REAL,
                        created_at REAL
                    )
                    """,
                )
                _exec(
                    conn,
                    "CREATE INDEX IF NOT EXISTS idx_music_taste_events_created ON music_taste_events(created_at DESC)",
                )
                _exec(
                    conn,
                    "CREATE INDEX IF NOT EXISTS idx_music_taste_events_track ON music_taste_events(track_id, created_at DESC)",
                )
                _exec(
                    conn,
                    """
                    CREATE TABLE IF NOT EXISTS music_genre_bandit_stats (
                        genre_id TEXT PRIMARY KEY,
                        alpha REAL NOT NULL DEFAULT 1.5,
                        beta REAL NOT NULL DEFAULT 1.5,
                        exposures INTEGER NOT NULL DEFAULT 0,
                        updated_at REAL
                    )
                    """,
                )
                _exec(
                    conn,
                    """
                    CREATE TABLE IF NOT EXISTS music_disliked_entities (
                        entity_key TEXT PRIMARY KEY,
                        entity_type TEXT,
                        reason TEXT,
                        created_at REAL
                    )
                    """,
                )
                _exec(
                    conn,
                    """
                    CREATE TABLE IF NOT EXISTS music_cooccurrence (
                        seed_key TEXT,
                        neighbor_key TEXT,
                        weight REAL,
                        updated_at REAL,
                        PRIMARY KEY(seed_key, neighbor_key)
                    )
                    """,
                )
                _exec(
                    conn,
                    "CREATE INDEX IF NOT EXISTS idx_music_cooccurrence_seed ON music_cooccurrence(seed_key, weight DESC)",
                )

        self._run_locked(_op)

    @staticmethod
    def _prune_events_conn(conn: sqlite3.Connection, max_rows: int | None = None) -> int:
        cap = max(1, int(MAX_TASTE_EVENTS if max_rows is None else max_rows))
        cnt_row = _query_one(conn, "SELECT COUNT(*) AS n FROM music_taste_events")
        total = int(cnt_row[0] or 0) if cnt_row is not None else 0
        if total <= cap:
            return 0
        cur = conn.execute(
            """
            DELETE FROM music_taste_events
            WHERE id NOT IN (
                SELECT id FROM music_taste_events
                ORDER BY created_at DESC, id DESC
                LIMIT ?
            )
            """,
            (cap,),
        )
        try:
            return max(0, int(cur.rowcount or 0))
        finally:
            cur.close()

    @staticmethod
    def _prune_cooccurrence_conn(conn: sqlite3.Connection, max_rows: int | None = None) -> int:
        cap = max(1, int(MAX_COOCCURRENCE_EDGES if max_rows is None else max_rows))
        cnt_row = _query_one(conn, "SELECT COUNT(*) AS n FROM music_cooccurrence")
        total = int(cnt_row[0] or 0) if cnt_row is not None else 0
        if total <= cap:
            return 0
        cur = conn.execute(
            """
            DELETE FROM music_cooccurrence
            WHERE rowid NOT IN (
                SELECT rowid FROM music_cooccurrence
                ORDER BY weight DESC, updated_at DESC, rowid DESC
                LIMIT ?
            )
            """,
            (cap,),
        )
        try:
            return max(0, int(cur.rowcount or 0))
        finally:
            cur.close()

    @staticmethod
    def _prune_disliked_conn(conn: sqlite3.Connection, max_rows: int | None = None) -> int:
        cap = max(1, int(MAX_DISLIKED_ENTITIES if max_rows is None else max_rows))
        cnt_row = _query_one(conn, "SELECT COUNT(*) AS n FROM music_disliked_entities")
        total = int(cnt_row[0] or 0) if cnt_row is not None else 0
        if total <= cap:
            return 0
        cur = conn.execute(
            """
            DELETE FROM music_disliked_entities
            WHERE entity_key NOT IN (
                SELECT entity_key FROM music_disliked_entities
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
            )
            """,
            (cap,),
        )
        try:
            return max(0, int(cur.rowcount or 0))
        finally:
            cur.close()

    def prune_tables(
        self,
        *,
        max_events: int | None = None,
        max_cooccurrence: int | None = None,
        max_disliked: int | None = None,
    ) -> dict[str, int]:
        """Prune behavioral ledger, co-occurrence edges, and disliked entities to bounded capacities."""
        def _op(conn: sqlite3.Connection) -> dict[str, int]:
            with conn:
                return {
                    "events_pruned": self._prune_events_conn(conn, max_rows=max_events),
                    "cooccurrence_pruned": self._prune_cooccurrence_conn(conn, max_rows=max_cooccurrence),
                    "disliked_pruned": self._prune_disliked_conn(conn, max_rows=max_disliked),
                }

        return self._run_locked(_op)

    @staticmethod
    def _update_bandit_conn(
        conn: sqlite3.Connection,
        genre_ids: Sequence[str],
        weight: float,
        now: float,
    ) -> None:
        delta_a, delta_b = _bandit_deltas_for_weight(weight)
        if delta_a == 0.0 and delta_b == 0.0:
            return
        for gid, share in _genre_shares(genre_ids):
            da = round(delta_a * share, 6)
            db = round(delta_b * share, 6)
            _exec(
                conn,
                """
                INSERT INTO music_genre_bandit_stats(genre_id, alpha, beta, exposures, updated_at)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(genre_id) DO UPDATE SET
                    alpha = MAX(0.5, music_genre_bandit_stats.alpha + ?),
                    beta = MAX(0.5, music_genre_bandit_stats.beta + ?),
                    exposures = music_genre_bandit_stats.exposures + 1,
                    updated_at = excluded.updated_at
                """,
                (gid, BANDIT_PRIOR_ALPHA + da, BANDIT_PRIOR_BETA + db, now, da, db),
            )

    def record_play_event(
        self,
        track_id: str,
        title: str = "",
        artist: str = "",
        album: str = "",
        genre_ids: Sequence[str] | str | None = None,
        event_type: str = "",
        played_ms: int = 0,
        duration_ms: int = 0,
        quality_tier: str = "",
        *,
        weight: float | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        """Record a listening / interaction event and update genre Thompson bandit stats."""
        clean_title = str(title or "").strip()
        clean_artist = _norm_artist(artist)
        clean_album = str(album or "").strip()
        tid = _resolve_synthetic_track_id(track_id, clean_title, clean_artist)
        resolved_type, resolved_weight = classify_play_event(
            played_ms=played_ms,
            duration_ms=duration_ms,
            event_type=event_type,
        )
        if weight is not None:
            resolved_weight = float(weight)

        p_ms = max(0, int(played_ms or 0))
        d_ms = max(0, int(duration_ms or 0))
        q_tier = str(quality_tier or "").strip().lower()
        genres = _infer_genres(
            title=clean_title,
            artist=clean_artist,
            album=clean_album,
            quality_tier=q_tier,
            explicit_genre_ids=genre_ids,
        )
        genre_csv = ",".join(genres)
        ts = float(time.time() if created_at is None else created_at)

        def _op(conn: sqlite3.Connection) -> int:
            with conn:
                cur = conn.execute(
                    """
                    INSERT INTO music_taste_events(
                        track_id, title, artist, album, genre_ids,
                        event_type, played_ms, duration_ms, quality_tier, weight, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tid,
                        clean_title,
                        clean_artist,
                        clean_album,
                        genre_csv,
                        resolved_type,
                        p_ms,
                        d_ms,
                        q_tier,
                        resolved_weight,
                        ts,
                    ),
                )
                try:
                    row_id = int(cur.lastrowid or 0)
                finally:
                    cur.close()
                self._update_bandit_conn(conn, genres, resolved_weight, ts)
                self._prune_events_conn(conn)
                return row_id

        row_id = self._run_locked(_op)
        return {
            "id": row_id,
            "track_id": tid,
            "event_type": resolved_type,
            "weight": resolved_weight,
            "genre_ids": list(genres),
            "created_at": ts,
        }

    def record_dislike(
        self,
        track_id: str,
        artist: str = "",
        genre_id: str = "",
        *,
        title: str = "",
        reason: str = "user_dislike",
        dislike_artist: bool = False,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        """Record a strong dislike (-6.0) for a track and/or artist and update bandit regret."""
        tid = str(track_id or "").strip()
        clean_artist = _norm_artist(artist)
        clean_title = str(title or "").strip()
        clean_reason = str(reason or "user_dislike").strip() or "user_dislike"
        genres = _infer_genres(
            title=clean_title,
            artist=clean_artist,
            explicit_genre_ids=genre_id,
        )
        genre_csv = ",".join(genres)
        weight = float(EVENT_WEIGHTS["dislike"])
        ts = float(time.time() if created_at is None else created_at)

        def _op(conn: sqlite3.Connection) -> tuple[bool, bool]:
            track_saved = False
            artist_saved = False
            already_disliked_track = False
            with conn:
                if tid:
                    existing_track = _query_one(
                        conn,
                        "SELECT 1 FROM music_disliked_entities WHERE entity_key = ? AND entity_type = 'track' LIMIT 1",
                        (tid,),
                    )
                    already_disliked_track = existing_track is not None
                    _exec(
                        conn,
                        """
                        INSERT INTO music_disliked_entities(entity_key, entity_type, reason, created_at)
                        VALUES (?, 'track', ?, ?)
                        ON CONFLICT(entity_key) DO UPDATE SET
                            reason = excluded.reason,
                            created_at = excluded.created_at
                        """,
                        (tid, clean_reason, ts),
                    )
                    track_saved = True

                if not already_disliked_track:
                    _exec(
                        conn,
                        """
                        INSERT INTO music_taste_events(
                            track_id, title, artist, album, genre_ids,
                            event_type, played_ms, duration_ms, quality_tier, weight, created_at
                        ) VALUES (?, ?, ?, '', ?, 'dislike', 0, 0, '', ?, ?)
                        """,
                        (tid, clean_title, clean_artist, genre_csv, weight, ts),
                    )
                    self._update_bandit_conn(conn, genres, weight, ts)

                if clean_artist:
                    should_add_artist = bool(dislike_artist or not tid)
                    artist_reason = clean_reason
                    if not should_add_artist:
                        cnt_row = _query_one(
                            conn,
                            """
                            SELECT COUNT(DISTINCT track_id) AS n
                            FROM music_taste_events
                            WHERE event_type = 'dislike'
                              AND track_id != ''
                              AND LOWER(artist) = LOWER(?)
                            """,
                            (clean_artist,),
                        )
                        if cnt_row is not None and int(cnt_row["n"] or 0) >= _AUTO_ARTIST_DISLIKE_THRESHOLD:
                            should_add_artist = True
                            artist_reason = "auto_repeated_dislike"
                    if should_add_artist:
                        existing_artist = _query_one(
                            conn,
                            """
                            SELECT entity_key, reason
                            FROM music_disliked_entities
                            WHERE entity_type = 'artist'
                              AND LOWER(entity_key) = LOWER(?)
                            LIMIT 1
                            """,
                            (f"{_ARTIST_DISLIKE_PREFIX}{clean_artist}",),
                        )
                        if existing_artist is not None:
                            keep_reason = (
                                str(existing_artist["reason"])
                                if str(existing_artist["reason"]) != "auto_repeated_dislike"
                                and artist_reason == "auto_repeated_dislike"
                                else artist_reason
                            )
                            _exec(
                                conn,
                                "UPDATE music_disliked_entities SET reason = ?, created_at = ? WHERE entity_key = ?",
                                (keep_reason, ts, str(existing_artist["entity_key"])),
                            )
                        else:
                            _exec(
                                conn,
                                """
                                INSERT INTO music_disliked_entities(entity_key, entity_type, reason, created_at)
                                VALUES (?, 'artist', ?, ?)
                                """,
                                (f"{_ARTIST_DISLIKE_PREFIX}{clean_artist}", artist_reason, ts),
                            )
                        artist_saved = True
                self._prune_events_conn(conn)
                self._prune_disliked_conn(conn)
            return track_saved, artist_saved

        track_saved, artist_saved = self._run_locked(_op)
        return {
            "track_id": tid,
            "artist": clean_artist,
            "genre_ids": list(genres),
            "weight": weight,
            "track_disliked": track_saved,
            "artist_disliked": artist_saved,
            "created_at": ts,
        }

    def undo_dislike(self, track_id: str, *, artist: str = "") -> bool:
        """Undo a track (or artist) dislike, removing the negative event and softening bandit beta."""
        tid = str(track_id or "").strip()
        clean_artist = _norm_artist(artist)
        if not tid and not clean_artist:
            return False

        def _op(conn: sqlite3.Connection) -> bool:
            changed = False
            now = time.time()
            with conn:
                affected_artists: set[str] = set()
                if tid:
                    ev_rows = _query_all(
                        conn,
                        """
                        SELECT id, artist, genre_ids, weight
                        FROM music_taste_events
                        WHERE track_id = ? AND event_type = 'dislike'
                        """,
                        (tid,),
                    )
                    for r in ev_rows:
                        ev_artist = _norm_artist(str(r["artist"] or ""))
                        if ev_artist:
                            affected_artists.add(ev_artist)
                        genres = _normalize_genre_ids(str(r["genre_ids"] or ""))
                        _da, delta_b = _bandit_deltas_for_weight(float(r["weight"] or EVENT_WEIGHTS["dislike"]))
                        for gid, share in _genre_shares(genres):
                            rb = round(delta_b * share, 6)
                            _exec(
                                conn,
                                """
                                UPDATE music_genre_bandit_stats
                                SET beta = MAX(?, beta - ?),
                                    exposures = MAX(0, exposures - 1),
                                    updated_at = ?
                                WHERE genre_id = ?
                                """,
                                (BANDIT_PRIOR_BETA, rb, now, gid),
                            )
                    if ev_rows:
                        _exec(
                            conn,
                            "DELETE FROM music_taste_events WHERE track_id = ? AND event_type = 'dislike'",
                            (tid,),
                        )
                        changed = True

                    cur = conn.execute(
                        "DELETE FROM music_disliked_entities WHERE entity_key = ? AND entity_type = 'track'",
                        (tid,),
                    )
                    try:
                        if int(cur.rowcount or 0) > 0:
                            changed = True
                    finally:
                        cur.close()

                # Lift any auto-escalated artist dislikes that dropped below threshold
                for art in affected_artists:
                    cnt_row = _query_one(
                        conn,
                        """
                        SELECT COUNT(DISTINCT track_id) AS n
                        FROM music_taste_events
                        WHERE event_type = 'dislike'
                          AND track_id != ''
                          AND LOWER(artist) = LOWER(?)
                        """,
                        (art,),
                    )
                    remaining = int(cnt_row["n"] or 0) if cnt_row is not None else 0
                    if remaining < _AUTO_ARTIST_DISLIKE_THRESHOLD:
                        cur_a = conn.execute(
                            """
                            DELETE FROM music_disliked_entities
                            WHERE entity_type = 'artist'
                              AND reason = 'auto_repeated_dislike'
                              AND LOWER(entity_key) = LOWER(?)
                            """,
                            (f"{_ARTIST_DISLIKE_PREFIX}{art}",),
                        )
                        try:
                            if int(cur_a.rowcount or 0) > 0:
                                changed = True
                        finally:
                            cur_a.close()

                # Explicit artist undo (if caller passed artist=... or passed an artist name directly)
                target_artist = clean_artist or (tid if not changed else "")
                if target_artist:
                    cur_art = conn.execute(
                        """
                        DELETE FROM music_disliked_entities
                        WHERE entity_type = 'artist'
                          AND (LOWER(entity_key) = LOWER(?) OR LOWER(entity_key) = LOWER(?))
                        """,
                        (f"{_ARTIST_DISLIKE_PREFIX}{target_artist}", target_artist),
                    )
                    try:
                        if int(cur_art.rowcount or 0) > 0:
                            changed = True
                    finally:
                        cur_art.close()

            return changed

        return self._run_locked(_op)

    def record_cooccurrence_session(
        self,
        track_keys: Sequence[str],
        *,
        window: int = 4,
        base_weight: float = 1.0,
        now_ts: float | None = None,
    ) -> int:
        """Record symmetric sliding-window co-occurrence edges for a listening session."""
        cleaned: list[str] = []
        for raw in track_keys:
            key = str(raw or "").strip()
            if not key:
                continue
            if cleaned and cleaned[-1] == key:
                continue
            cleaned.append(key)
        if len(cleaned) < 2:
            return 0
        if len(cleaned) > _MAX_COOCCURRENCE_SESSION_LEN:
            cleaned = cleaned[-_MAX_COOCCURRENCE_SESSION_LEN:]

        win = max(1, int(window))
        bw = max(0.01, float(base_weight))
        pair_deltas: dict[tuple[str, str], float] = {}
        n = len(cleaned)
        for i in range(n):
            a = cleaned[i]
            upper = min(n, i + win + 1)
            for j in range(i + 1, upper):
                b = cleaned[j]
                if a == b:
                    continue
                delta = bw / float(j - i)
                pair_deltas[(a, b)] = pair_deltas.get((a, b), 0.0) + delta
                pair_deltas[(b, a)] = pair_deltas.get((b, a), 0.0) + delta

        if not pair_deltas:
            return 0

        ts = float(time.time() if now_ts is None else now_ts)

        def _op(conn: sqlite3.Connection) -> int:
            with conn:
                for (seed_k, neigh_k), w_delta in pair_deltas.items():
                    _exec(
                        conn,
                        """
                        INSERT INTO music_cooccurrence(seed_key, neighbor_key, weight, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(seed_key, neighbor_key) DO UPDATE SET
                            weight = music_cooccurrence.weight + excluded.weight,
                            updated_at = excluded.updated_at
                        """,
                        (seed_k, neigh_k, round(w_delta, 6), ts),
                    )
                self._prune_cooccurrence_conn(conn)
            return len(pair_deltas)

        return self._run_locked(_op)

    def get_cooccurrence_neighbors(
        self,
        seed_keys: Sequence[str] | str,
        *,
        limit: int = 20,
    ) -> dict[str, float]:
        """Return aggregated co-occurrence neighbor weights for one or more seed track keys."""
        if isinstance(seed_keys, str):
            seeds = [seed_keys.strip()] if seed_keys.strip() else []
        else:
            seeds = [str(k).strip() for k in seed_keys if str(k or "").strip()]
        if not seeds:
            return {}
        unique_seeds = list(dict.fromkeys(seeds))[:64]
        placeholders = ",".join("?" for _ in unique_seeds)
        cap = max(1, int(limit))

        def _op(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return _query_all(
                conn,
                f"""
                SELECT neighbor_key, SUM(weight) AS total_weight
                FROM music_cooccurrence
                WHERE seed_key IN ({placeholders})
                  AND neighbor_key NOT IN ({placeholders})
                GROUP BY neighbor_key
                ORDER BY total_weight DESC, neighbor_key ASC
                LIMIT ?
                """,
                [*unique_seeds, *unique_seeds, cap],
            )

        rows = self._run_locked(_op)
        return {str(r["neighbor_key"]): round(float(r["total_weight"] or 0.0), 6) for r in rows}

    def _event_count(self) -> int:
        row = self._run_locked(lambda conn: _query_one(conn, "SELECT COUNT(*) AS n FROM music_taste_events"))
        return int(row["n"] or 0) if row is not None else 0

    def bootstrap_from_existing_state(
        self,
        last_session_dict: dict[str, Any] | None = None,
        favorites: Sequence[Any] | None = None,
        search_queries: Sequence[str] | None = None,
        local_tracks: Sequence[Any] | None = None,
        *,
        now_ts: float | None = None,
        force: bool = False,
    ) -> int:
        """Seed initial taste profile from existing session/favorites/search/library without touching config files."""
        if not force and self._event_count() > 0:
            return 0

        ts = float(time.time() if now_ts is None else now_ts)
        seeded = 0

        # Read-only fallback to existing MusicLibraryStore favorites/tracks when explicitly omitted (None).
        if favorites is None and self._library_store is not None:
            try:
                favorites = self._library_store.list_favorites()
            except Exception:
                favorites = ()
        if local_tracks is None and self._library_store is not None:
            try:
                local_tracks = self._library_store.list_tracks(limit=200)
            except Exception:
                local_tracks = ()

        session_keys: list[str] = []

        # 1. Last session dict (e.g. music_last_session.json -> LAWA - 火花)
        if isinstance(last_session_dict, dict):
            queue_items: list[dict[str, Any]] = []
            for list_key in ("queue", "tracks", "items"):
                raw_list = last_session_dict.get(list_key)
                if isinstance(raw_list, list):
                    queue_items.extend(item for item in raw_list if isinstance(item, dict))
                    break
            for single_key in ("current", "active_track", "track"):
                single = last_session_dict.get(single_key)
                if isinstance(single, dict):
                    if single not in queue_items:
                        queue_items.insert(0, single)
            if not queue_items and (last_session_dict.get("title") or last_session_dict.get("artist")):
                queue_items.append(last_session_dict)

            active_idx = int(last_session_dict.get("active_index") or 0)
            if active_idx < 0 or active_idx >= len(queue_items):
                active_idx = 0

            for idx, item in enumerate(queue_items[:50]):
                title = str(item.get("title") or "").strip()
                artist = _norm_artist(str(item.get("artist") or ""))
                album = str(item.get("album") or "").strip()
                if not title and not artist:
                    continue
                tid = _resolve_synthetic_track_id(
                    str(item.get("track_id") or item.get("id") or ""),
                    title,
                    artist,
                    source=str(item.get("source") or ""),
                    song_id=str(item.get("song_id") or item.get("rid") or ""),
                )
                dur_sec = float(item.get("duration_sec") or item.get("duration_s") or 0.0)
                dur_ms = max(0, int(round(dur_sec * 1000.0))) if dur_sec > 0 else 210_000
                is_active = idx == active_idx
                ev_type = "play_complete" if is_active else "play_partial"
                played_ms = int(dur_ms * (0.92 if is_active else 0.55))
                self.record_play_event(
                    tid,
                    title=title,
                    artist=artist,
                    album=album,
                    genre_ids=item.get("genre_ids") or item.get("genre_id"),
                    event_type=ev_type,
                    played_ms=played_ms,
                    duration_ms=dur_ms,
                    quality_tier=_infer_quality_tier_from_obj(item),
                    created_at=ts - (0.0 if is_active else float(idx + 1)),
                )
                if tid:
                    session_keys.append(tid)
                seeded += 1

        if len(session_keys) >= 2:
            self.record_cooccurrence_session(session_keys, now_ts=ts)

        # 2. Favorites (track dicts or Favorite/LocalMusicTrack objects)
        if favorites:
            for idx, fav in enumerate(list(favorites)[:200]):
                if isinstance(fav, dict):
                    title = str(fav.get("title") or "").strip()
                    artist = _norm_artist(str(fav.get("artist") or fav.get("creator") or ""))
                    album = str(fav.get("album") or "").strip()
                    tid = _resolve_synthetic_track_id(
                        str(fav.get("track_id") or fav.get("id") or ""),
                        title,
                        artist,
                        source=str(fav.get("source") or ""),
                        song_id=str(fav.get("song_id") or fav.get("rid") or ""),
                    )
                    explicit_genres = fav.get("genre_ids") or fav.get("genre_id")
                    q_tier = _infer_quality_tier_from_obj(fav)
                else:
                    title = str(getattr(fav, "title", "") or "").strip()
                    artist = _norm_artist(str(getattr(fav, "artist", "") or getattr(fav, "creator", "") or ""))
                    album = str(getattr(fav, "album", "") or "").strip()
                    tid = _resolve_synthetic_track_id(
                        str(getattr(fav, "track_id", "") or getattr(fav, "id", "") or ""),
                        title,
                        artist,
                    )
                    explicit_genres = getattr(fav, "genre_ids", None)
                    q_tier = _infer_quality_tier_from_obj(fav)
                if not title and not artist and not explicit_genres:
                    continue
                self.record_play_event(
                    tid,
                    title=title,
                    artist=artist,
                    album=album,
                    genre_ids=explicit_genres,
                    event_type="favorite",
                    quality_tier=q_tier,
                    created_at=ts - float(idx) * 0.5,
                )
                seeded += 1

        # 3. Search queries (privacy-safe: store inferred genres/artist only, NEVER raw search text)
        if search_queries:
            for idx, raw_q in enumerate(list(search_queries)[:100]):
                query = str(raw_q or "").strip()
                if not query:
                    continue
                genres = _infer_genres(title=query, artist=query)
                matched_artist = ""
                q_lower = query.lower()
                for known_artist in _FALLBACK_ARTIST_GENRES:
                    if known_artist in q_lower:
                        matched_artist = known_artist.upper() if known_artist == "lawa" else known_artist
                        break
                if not genres and not matched_artist:
                    continue
                syn_tid = "search_" + hashlib.sha1(q_lower.encode("utf-8", errors="ignore")).hexdigest()[:12]
                self.record_play_event(
                    syn_tid,
                    title="",
                    artist=matched_artist,
                    album="",
                    genre_ids=genres,
                    event_type="search_click",
                    created_at=ts - float(idx) * 0.5,
                )
                seeded += 1

        # 4. Local library tracks (privacy-safe: metadata & quality tier only, NEVER local file paths)
        if local_tracks:
            for idx, tr in enumerate(list(local_tracks)[:200]):
                if isinstance(tr, dict):
                    title = str(tr.get("title") or "").strip()
                    artist = _norm_artist(str(tr.get("artist") or ""))
                    album = str(tr.get("album") or "").strip()
                    tid = _resolve_synthetic_track_id(str(tr.get("id") or tr.get("track_id") or ""), title, artist)
                    dur_sec = float(tr.get("duration_sec") or tr.get("duration_s") or 0.0)
                    explicit_genres = tr.get("genre_ids") or tr.get("genre_id")
                else:
                    title = str(getattr(tr, "title", "") or "").strip()
                    artist = _norm_artist(str(getattr(tr, "artist", "") or ""))
                    album = str(getattr(tr, "album", "") or "").strip()
                    tid = _resolve_synthetic_track_id(str(getattr(tr, "id", "") or ""), title, artist)
                    dur_sec = float(getattr(tr, "duration_sec", 0.0) or 0.0)
                    explicit_genres = getattr(tr, "genre_ids", None)
                if not title and not artist:
                    continue
                self.record_play_event(
                    tid,
                    title=title,
                    artist=artist,
                    album=album,
                    genre_ids=explicit_genres,
                    event_type="local_import",
                    duration_ms=max(0, int(round(dur_sec * 1000.0))),
                    quality_tier=_infer_quality_tier_from_obj(tr),
                    created_at=ts - float(idx) * 0.5,
                )
                seeded += 1

        return seeded

    def compute_taste_snapshot(
        self,
        *,
        now_ts: float | None = None,
        pinned_genres: Sequence[str] = (),
        recent_limit: int = 50,
        seed_title_limit: int = 20,
    ) -> UserTasteSnapshot:
        """Compute dual-timescale decayed taste snapshot across all local behavioral tables."""
        now = float(time.time() if now_ts is None else now_ts)
        pinned = _normalize_genre_ids(pinned_genres)

        def _read_all(
            conn: sqlite3.Connection,
        ) -> tuple[int, list[sqlite3.Row], list[sqlite3.Row], list[sqlite3.Row]]:
            cnt_row = _query_one(conn, "SELECT COUNT(*) AS n FROM music_taste_events")
            total_events = int(cnt_row["n"] or 0) if cnt_row is not None else 0
            ev_rows = _query_all(
                conn,
                """
                SELECT track_id, title, artist, album, genre_ids, event_type,
                       played_ms, duration_ms, quality_tier, weight, created_at
                FROM music_taste_events
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (_MAX_EVENTS_SCAN,),
            )
            bandit_rows = _query_all(
                conn,
                "SELECT genre_id, alpha, beta, exposures FROM music_genre_bandit_stats",
            )
            dislike_rows = _query_all(
                conn,
                "SELECT entity_key, entity_type FROM music_disliked_entities",
            )
            return total_events, ev_rows, bandit_rows, dislike_rows

        total_events, ev_rows, bandit_rows, dislike_rows = self._run_locked(_read_all)

        disliked_tracks_set: set[str] = set()
        disliked_artists_set: set[str] = set()
        for r in dislike_rows:
            ek = str(r["entity_key"] or "").strip()
            et = str(r["entity_type"] or "").strip().lower()
            if not ek:
                continue
            if et == "artist":
                if ek.lower().startswith(_ARTIST_DISLIKE_PREFIX):
                    ek = ek[len(_ARTIST_DISLIKE_PREFIX):].strip()
                if ek:
                    disliked_artists_set.add(ek)
            else:
                disliked_tracks_set.add(ek)

        raw_genre: dict[str, float] = {}
        raw_artist_by_fold: dict[str, float] = {}
        artist_display_by_fold: dict[str, str] = {}
        acoustic_acc = [0.0] * len(ACOUSTIC_DIM_NAMES)
        acoustic_weight_sum = 0.0

        recent_track_ids: list[str] = []
        seen_recent_tracks: set[str] = set()
        recent_seed_titles: list[str] = []
        seen_seed_titles: set[str] = set()
        disliked_artists_fold = {a.casefold() for a in disliked_artists_set}

        for r in ev_rows:
            tid = str(r["track_id"] or "").strip()
            title = str(r["title"] or "").strip()
            artist = _norm_artist(str(r["artist"] or ""))
            ev_type = str(r["event_type"] or "").strip().lower()
            q_tier = str(r["quality_tier"] or "").strip().lower()
            w = float(r["weight"] or 0.0)
            created = float(r["created_at"] or now)
            age_days = max(0.0, (now - created) / 86400.0)
            decay = dual_timescale_decay(age_days)
            eff = w * decay

            genres = _normalize_genre_ids(str(r["genre_ids"] or ""))
            if not genres and (title or artist):
                genres = _infer_genres(title=title, artist=artist, album=str(r["album"] or ""), quality_tier=q_tier)

            for gid, share in _genre_shares(genres):
                raw_genre[gid] = raw_genre.get(gid, 0.0) + eff * share

            if artist:
                afold = artist.casefold()
                if afold not in artist_display_by_fold:
                    artist_display_by_fold[afold] = artist
                raw_artist_by_fold[afold] = raw_artist_by_fold.get(afold, 0.0) + eff

            if eff > 0.0 and genres:
                avec = _acoustic_for_genres(genres, quality_tier=q_tier)
                for i in range(len(ACOUSTIC_DIM_NAMES)):
                    acoustic_acc[i] += eff * avec[i]
                acoustic_weight_sum += eff

            if tid and ev_type != "dislike" and not tid.startswith("search_"):
                if tid not in seen_recent_tracks and len(recent_track_ids) < max(1, int(recent_limit)):
                    seen_recent_tracks.add(tid)
                    recent_track_ids.append(tid)

            if (
                title
                and w > 0.0
                and ev_type not in ("dislike", "fast_skip")
                and tid not in disliked_tracks_set
                and (not artist or artist.casefold() not in disliked_artists_fold)
            ):
                seed_label = f"{title} - {artist}" if artist else title
                seed_fold = seed_label.casefold()
                if seed_fold not in seen_seed_titles and len(recent_seed_titles) < max(1, int(seed_title_limit)):
                    seen_seed_titles.add(seed_fold)
                    recent_seed_titles.append(seed_label)

        # Apply explicit pinned genre preferences
        for pg in pinned:
            raw_genre[pg] = raw_genre.get(pg, 0.0) + _PINNED_GENRE_RAW_BOOST
            avec = _acoustic_for_genres((pg,))
            for i in range(len(ACOUSTIC_DIM_NAMES)):
                acoustic_acc[i] += _PINNED_GENRE_RAW_BOOST * avec[i]
            acoustic_weight_sum += _PINNED_GENRE_RAW_BOOST

        genre_affinity = _normalize_affinity_map(raw_genre)
        artist_raw_named = {
            artist_display_by_fold[afold]: val
            for afold, val in raw_artist_by_fold.items()
        }
        artist_affinity = _normalize_affinity_map(artist_raw_named)

        if acoustic_weight_sum > 0.0:
            acoustic_profile = tuple(
                round(max(0.0, min(1.0, acoustic_acc[i] / acoustic_weight_sum)), 4)
                for i in range(len(ACOUSTIC_DIM_NAMES))
            )
        else:
            acoustic_profile = DEFAULT_ACOUSTIC_PROFILE

        bandit_posteriors: dict[str, tuple[float, float]] = {
            gid: (BANDIT_PRIOR_ALPHA, BANDIT_PRIOR_BETA)
            for gid in ALL_24_GENRE_IDS
        }
        for r in bandit_rows:
            gid = str(r["genre_id"] or "").strip().lower()
            if gid in VALID_GENRE_IDS:
                a = max(0.5, float(r["alpha"] if r["alpha"] is not None else BANDIT_PRIOR_ALPHA))
                b = max(0.5, float(r["beta"] if r["beta"] is not None else BANDIT_PRIOR_BETA))
                bandit_posteriors[gid] = (round(a, 4), round(b, 4))

        return UserTasteSnapshot(
            genre_affinity=genre_affinity,
            acoustic_profile=acoustic_profile,
            artist_affinity=artist_affinity,
            bandit_posteriors=bandit_posteriors,
            disliked_tracks=frozenset(disliked_tracks_set),
            disliked_artists=frozenset(disliked_artists_set),
            recent_track_ids=tuple(recent_track_ids),
            recent_seed_titles=tuple(recent_seed_titles),
            event_count=total_events,
            cold_start=(total_events == 0),
        )

    def export_anonymized_summary(self, *, now_ts: float | None = None) -> dict[str, Any]:
        """Export strictly anonymized taste summary for M27 config backup.

        Contains ONLY canonical genre weights, Thompson bandit statistics, and the
        8D acoustic vector — ZERO file paths, ZERO search logs, ZERO track titles,
        and ZERO artist names.
        """
        snap = self.compute_taste_snapshot(now_ts=now_ts)
        bandit_rows = self._run_locked(
            lambda conn: _query_all(
                conn,
                "SELECT genre_id, alpha, beta, exposures FROM music_genre_bandit_stats",
            )
        )
        exposures_map: dict[str, int] = {}
        for r in bandit_rows:
            gid = str(r["genre_id"] or "").strip().lower()
            if gid in VALID_GENRE_IDS:
                exposures_map[gid] = max(0, int(r["exposures"] or 0))

        bandit_stats: dict[str, dict[str, float | int]] = {}
        for gid in ALL_24_GENRE_IDS:
            alpha, beta = snap.bandit_posteriors.get(gid, (BANDIT_PRIOR_ALPHA, BANDIT_PRIOR_BETA))
            exp_cnt = exposures_map.get(gid, 0)
            if exp_cnt > 0 or abs(alpha - BANDIT_PRIOR_ALPHA) > 1e-6 or abs(beta - BANDIT_PRIOR_BETA) > 1e-6:
                bandit_stats[gid] = {
                    "alpha": round(float(alpha), 4),
                    "beta": round(float(beta), 4),
                    "exposures": exp_cnt,
                }

        genre_weights = {
            gid: round(float(val), 4)
            for gid, val in sorted(snap.genre_affinity.items())
            if gid in VALID_GENRE_IDS
        }

        return {
            "schema": TASTE_SUMMARY_SCHEMA,
            "genre_weights": genre_weights,
            "bandit_stats": bandit_stats,
            "acoustic_vector": [round(max(0.0, min(1.0, float(v))), 4) for v in snap.acoustic_profile],
            "acoustic_dims": list(ACOUSTIC_DIM_NAMES),
            "event_count": int(snap.event_count),
            "cold_start": bool(snap.cold_start),
        }

    def import_anonymized_summary(self, summary: dict[str, Any], *, now_ts: float | None = None) -> bool:
        """Restore anonymized bandit statistics from a validated M27 config backup summary."""
        if not isinstance(summary, dict):
            return False
        if str(summary.get("schema") or "") != TASTE_SUMMARY_SCHEMA:
            return False
        raw_bandit = summary.get("bandit_stats")
        if not isinstance(raw_bandit, dict):
            return False
        ts = float(time.time() if now_ts is None else now_ts)
        cleaned: list[tuple[str, float, float, int]] = []
        for raw_gid, stats in raw_bandit.items():
            gid = str(raw_gid or "").strip().lower()
            if gid not in VALID_GENRE_IDS or not isinstance(stats, dict):
                continue
            try:
                alpha = max(0.5, min(10_000.0, float(stats.get("alpha", BANDIT_PRIOR_ALPHA))))
                beta = max(0.5, min(10_000.0, float(stats.get("beta", BANDIT_PRIOR_BETA))))
                exposures = max(0, min(1_000_000, int(stats.get("exposures", 0))))
            except (TypeError, ValueError):
                continue
            cleaned.append((gid, alpha, beta, exposures))

        def _op(conn: sqlite3.Connection) -> None:
            with conn:
                for gid, alpha, beta, exposures in cleaned:
                    _exec(
                        conn,
                        """
                        INSERT INTO music_genre_bandit_stats(genre_id, alpha, beta, exposures, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(genre_id) DO UPDATE SET
                            alpha = excluded.alpha,
                            beta = excluded.beta,
                            exposures = excluded.exposures,
                            updated_at = excluded.updated_at
                        """,
                        (gid, alpha, beta, exposures, ts),
                    )

        self._run_locked(_op)
        return True

    def close(self, *, close_shared: bool = False) -> None:
        """Deterministically close owned SQLite connection & flush WAL (Windows handle-lock safe)."""
        if self._closed:
            return
        self._closed = True
        store = self._library_store
        self._library_store = None
        if store is not None and (self._owns_library_store or close_shared):
            store.close()

    def __enter__(self) -> TasteProfileStore:
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            if getattr(self, "_owns_library_store", False):
                self.close()
        except Exception:
            pass
