"""Hybrid personalized music recommender engine for COZONE.

Combines multi-signal relevance scoring (24-genre + 8D acoustic cosine taste
alignment, artist affinity, session co-occurrence, HiFi audio purity with
optional open-back headphone soundstage boost, and deterministic Beta Thompson
Sampling), spam / low-quality filtering, dislike & recent fatigue suppression,
and Maximal Marginal Relevance (MMR) diversity re-ranking with ~75% core taste
exploitation and ~25% cross-genre exploration.

Wave 1 standalone-safe: lazily integrates with ``cozone.core.music_genre_taxonomy``
and ``cozone.core.music_taste_profile`` when present, falling back cleanly to
self-contained 24-genre definitions and duck-typed taste snapshots otherwise.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import importlib
import math
import random
import re
import sys
import threading
from typing import Any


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

# Canonical 24-genre metadata matching cozone.core.music_genre_taxonomy.
# Tuple format: (genre_id, family_id, title_zh, short_label, hifi_affinity, acoustic_centroid)
_FALLBACK_24_GENRES: tuple[tuple[str, str, str, str, float, tuple[float, ...]], ...] = (
    # Family: pop_region
    ("cpop", "pop_region", "华语流行", "华语流行", 0.62, (0.84, 0.54, 0.48, 0.44, 0.56, 0.56, 0.64, 0.62)),
    ("cantopop", "pop_region", "粤语港乐", "粤语港乐", 0.72, (0.88, 0.60, 0.44, 0.52, 0.64, 0.48, 0.88, 0.74)),
    ("western_pop", "pop_region", "欧美流行", "欧美流行", 0.64, (0.76, 0.62, 0.68, 0.40, 0.58, 0.72, 0.52, 0.66)),
    ("jpop", "pop_region", "J-Pop 日音", "日音流行", 0.68, (0.78, 0.64, 0.54, 0.56, 0.64, 0.74, 0.58, 0.70)),
    ("kpop", "pop_region", "K-Pop 韩流", "韩流流行", 0.56, (0.70, 0.58, 0.78, 0.34, 0.50, 0.84, 0.36, 0.56)),
    ("indie", "pop_region", "独立音乐", "独立音乐", 0.74, (0.72, 0.72, 0.50, 0.68, 0.72, 0.54, 0.66, 0.74)),
    # Family: hifi_instrumental
    ("classical", "hifi_instrumental", "古典交响", "古典交响", 0.98, (0.16, 0.98, 0.46, 0.98, 0.98, 0.38, 0.76, 0.98)),
    ("jazz_blues", "hifi_instrumental", "爵士蓝调", "爵士蓝调", 0.94, (0.64, 0.88, 0.58, 0.88, 0.90, 0.48, 0.86, 0.94)),
    ("audiophile_vocal", "hifi_instrumental", "发烧人声", "发烧人声", 0.96, (0.96, 0.86, 0.46, 0.82, 0.88, 0.34, 0.84, 0.96)),
    ("new_age_ambient", "hifi_instrumental", "纯音新世纪", "纯音氛围", 0.88, (0.20, 0.92, 0.42, 0.94, 0.82, 0.24, 0.68, 0.88)),
    ("chamber_solo", "hifi_instrumental", "室内乐独奏", "室内独奏", 0.96, (0.14, 0.90, 0.32, 0.98, 0.94, 0.36, 0.78, 0.96)),
    ("live_soundboard", "hifi_instrumental", "现场无损", "现场无损", 0.95, (0.74, 0.96, 0.56, 0.84, 0.92, 0.60, 0.76, 0.95)),
    # Family: rock_groove
    ("rock_metal", "rock_groove", "摇滚金属", "摇滚金属", 0.76, (0.58, 0.74, 0.78, 0.72, 0.74, 0.84, 0.64, 0.76)),
    ("folk_acoustic", "rock_groove", "民谣原声", "民谣原声", 0.82, (0.88, 0.70, 0.36, 0.84, 0.78, 0.40, 0.80, 0.82)),
    ("rnb_soul", "rock_groove", "R&B 灵魂乐", "灵魂节奏", 0.78, (0.86, 0.68, 0.72, 0.58, 0.70, 0.58, 0.74, 0.78)),
    ("hiphop", "rock_groove", "说唱嘻哈", "说唱嘻哈", 0.54, (0.76, 0.46, 0.94, 0.24, 0.46, 0.80, 0.42, 0.50)),
    ("edm_synthwave", "rock_groove", "电子合成器", "电子氛围", 0.72, (0.44, 0.82, 0.86, 0.52, 0.68, 0.82, 0.48, 0.74)),
    ("city_pop_funk", "rock_groove", "City Pop 放克", "都市放克", 0.80, (0.68, 0.76, 0.70, 0.68, 0.74, 0.72, 0.86, 0.80)),
    # Family: eastern_screen
    ("guofeng_folk", "eastern_screen", "国风民乐", "国风民乐", 0.86, (0.46, 0.86, 0.42, 0.92, 0.86, 0.44, 0.82, 0.88)),
    ("gufeng_opera", "eastern_screen", "古风戏腔", "古风戏腔", 0.76, (0.90, 0.74, 0.40, 0.74, 0.76, 0.46, 0.80, 0.76)),
    ("ost_score", "eastern_screen", "影视原声", "影视原声", 0.92, (0.28, 0.94, 0.64, 0.92, 0.94, 0.52, 0.68, 0.94)),
    ("acg_anime", "eastern_screen", "ACG 动漫", "动漫原声", 0.70, (0.76, 0.68, 0.56, 0.62, 0.68, 0.78, 0.52, 0.72)),
    ("game_ost", "eastern_screen", "游戏交响", "游戏交响", 0.90, (0.26, 0.94, 0.66, 0.92, 0.94, 0.62, 0.56, 0.92)),
    ("podcast", "eastern_screen", "有声播客", "有声播客", 0.35, (0.94, 0.30, 0.22, 0.20, 0.44, 0.32, 0.60, 0.30)),
)

ALL_24_GENRE_IDS: tuple[str, ...] = tuple(row[0] for row in _FALLBACK_24_GENRES)
_FALLBACK_GENRE_META: dict[str, dict[str, Any]] = {
    gid: {
        "genre_id": gid,
        "family_id": fam,
        "title_zh": title_zh,
        "short_label": short_label,
        "hifi_affinity": hifi_aff,
        "acoustic_centroid": centroid,
    }
    for gid, fam, title_zh, short_label, hifi_aff, centroid in _FALLBACK_24_GENRES
}

# Concise <= 4 char Chinese labels guaranteed to keep every reason_tag <= 14 chars.
_SHORT_GENRE_LABELS: dict[str, str] = {
    row[0]: row[3] for row in _FALLBACK_24_GENRES
}

_WIDE_STAGE_GENRES: frozenset[str] = frozenset(
    {
        "classical",
        "jazz_blues",
        "audiophile_vocal",
        "new_age_ambient",
        "chamber_solo",
        "live_soundboard",
        "guofeng_folk",
        "ost_score",
        "game_ost",
    }
)

# Lightweight artist & keyword cues used only when music_genre_taxonomy is unavailable.
_FALLBACK_ARTIST_GENRES: dict[str, str] = {
    "周杰伦": "cpop",
    "林俊杰": "cpop",
    "周深": "cpop",
    "王菲": "cpop",
    "邓紫棋": "cpop",
    "毛不易": "cpop",
    "李健": "folk_acoustic",
    "陈奕迅": "cantopop",
    "张学友": "cantopop",
    "林忆莲": "cantopop",
    "张国荣": "cantopop",
    "beyond": "cantopop",
    "taylor swift": "western_pop",
    "adele": "western_pop",
    "billie eilish": "western_pop",
    "the weeknd": "western_pop",
    "yoasobi": "jpop",
    "米津玄师": "jpop",
    "宇多田光": "jpop",
    "aimyon": "jpop",
    "iu": "kpop",
    "newjeans": "kpop",
    "taeyeon": "kpop",
    "万能青年旅店": "indie",
    "草东没有派对": "indie",
    "告五人": "indie",
    "落日飞车": "indie",
    "radiohead": "indie",
    "karajan": "classical",
    "herbert von karajan": "classical",
    "berliner philharmoniker": "classical",
    "gustav mahler": "classical",
    "carlos kleiber": "classical",
    "miles davis": "jazz_blues",
    "bill evans": "jazz_blues",
    "norah jones": "jazz_blues",
    "diana krall": "jazz_blues",
    "chet baker": "jazz_blues",
    "蔡琴": "audiophile_vocal",
    "赵鹏": "audiophile_vocal",
    "陈洁丽": "audiophile_vocal",
    "童丽": "audiophile_vocal",
    "eva cassidy": "audiophile_vocal",
    "坂本龙一": "new_age_ambient",
    "ryuichi sakamoto": "new_age_ambient",
    "brian eno": "new_age_ambient",
    "max richter": "new_age_ambient",
    "nils frahm": "new_age_ambient",
    "yo-yo ma": "chamber_solo",
    "马友友": "chamber_solo",
    "martha argerich": "chamber_solo",
    "yuja wang": "chamber_solo",
    "王羽佳": "chamber_solo",
    "hilary hahn": "chamber_solo",
    "eagles": "live_soundboard",
    "eric clapton": "live_soundboard",
    "grateful dead": "live_soundboard",
    "nirvana": "live_soundboard",
    "pink floyd": "rock_metal",
    "许巍": "rock_metal",
    "窦唯": "rock_metal",
    "queen": "rock_metal",
    "led zeppelin": "rock_metal",
    "陈粒": "folk_acoustic",
    "赵雷": "folk_acoustic",
    "朴树": "folk_acoustic",
    "damien rice": "folk_acoustic",
    "方大同": "rnb_soul",
    "陶喆": "rnb_soul",
    "frank ocean": "rnb_soul",
    "alicia keys": "rnb_soul",
    "d'angelo": "rnb_soul",
    "kendrick lamar": "hiphop",
    "nujabes": "hiphop",
    "eminem": "hiphop",
    "j. cole": "hiphop",
    "lawa": "edm_synthwave",
    "daft punk": "edm_synthwave",
    "kavinsky": "edm_synthwave",
    "the midnight": "edm_synthwave",
    "tycho": "edm_synthwave",
    "山下达郎": "city_pop_funk",
    "tatsuro yamashita": "city_pop_funk",
    "竹内玛莉亚": "city_pop_funk",
    "mariya takeuchi": "city_pop_funk",
    "角松敏生": "city_pop_funk",
    "松原美纪": "city_pop_funk",
    "女子十二乐坊": "guofeng_folk",
    "赵聪": "guofeng_folk",
    "吴蛮": "guofeng_folk",
    "林海": "guofeng_folk",
    "李玉刚": "gufeng_opera",
    "银临": "gufeng_opera",
    "河图": "gufeng_opera",
    "黄诗扶": "gufeng_opera",
    "hans zimmer": "ost_score",
    "久石让": "ost_score",
    "joe hisaishi": "ost_score",
    "ennio morricone": "ost_score",
    "ludwig goransson": "ost_score",
    "泽野弘之": "acg_anime",
    "hiroyuki sawano": "acg_anime",
    "lisa": "acg_anime",
    "aimer": "acg_anime",
    "radwimps": "acg_anime",
    "keiichi okabe": "game_ost",
    "冈部启一": "game_ost",
    "陈致逸": "game_ost",
    "yu-peng chen": "game_ost",
    "翟锦彦": "game_ost",
    "jeremy soule": "game_ost",
    "声动早咖啡": "podcast",
    "故事fm": "podcast",
    "黑水公园": "podcast",
    "忽左忽右": "podcast",
}

_FALLBACK_KEYWORD_GENRES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("classical", ("交响", "协奏", "symphony", "concerto", "philharmonic", "beethoven", "mahler", "bach", "mozart")),
    ("chamber_solo", ("奏鸣曲", "四重奏", "大提琴", "小提琴", "独奏", "sonata", "quartet", "cello", "violin", "nocturne")),
    ("jazz_blues", ("jazz", "blues", "爵士", "蓝调", "bossa", "saxophone", "trio", "swing")),
    ("audiophile_vocal", ("发烧", "人声", "试音", "hifi", "vocal", "渡口", "低音炮", "胆机")),
    ("live_soundboard", ("live", "unplugged", "soundboard", "concert", "现场", "不插电", "演唱会", "实况")),
    ("new_age_ambient", ("ambient", "new age", "piano", "纯音乐", "冥想", "氛围", "轻音乐", "sleep")),
    ("edm_synthwave", ("synthwave", "electronic", "edm", "retrowave", "chillwave", "合成器", "电子", "trance", "house")),
    ("city_pop_funk", ("city pop", "citypop", "funk", "disco", "groove", "boogie", "放克")),
    ("guofeng_folk", ("古筝", "琵琶", "二胡", "笛子", "民乐", "国风", "丝竹", "古琴")),
    ("gufeng_opera", ("戏腔", "京剧", "昆曲", "古风", "赤伶", "青衣", "花旦")),
    ("game_ost", ("黑神话", "原神", "nier", "zelda", "elden ring", "游戏原声", "game ost", "soundtrack game")),
    ("ost_score", ("ost", "soundtrack", "影视原声", "电影配乐", "配乐", "theme from", "score")),
    ("acg_anime", ("anime", "动漫", "二次元", "op", "ed", "进击的巨人", "鬼灭", "你的名字")),
    ("podcast", ("播客", "podcast", "电台节目", "有声", "对谈", "访谈", "vol.", "ep.")),
    ("rock_metal", ("rock", "metal", "摇滚", "金属", "punk", "grunge", "guitar solo")),
    ("folk_acoustic", ("folk", "acoustic", "民谣", "原声吉他", "木吉他")),
    ("rnb_soul", ("r&b", "rnb", "soul", "neo-soul", "灵魂乐")),
    ("hiphop", ("hip-hop", "hiphop", "rap", "说唱", "嘻哈", "cypher", "boom bap")),
    ("cantopop", ("粤语", "港乐", "cantopop", "香港")),
    ("jpop", ("j-pop", "jpop", "日音", "日语")),
    ("kpop", ("k-pop", "kpop", "韩流", "韩语")),
    ("indie", ("indie", "独立", "shoegaze", "dream pop", "post-rock")),
)

# Spam / low-quality patterns (ringtones, karaoke backing tracks, DJ slow-shake mashups, loop bait).
_SPAM_PATTERN = re.compile(
    r"(?:"
    r"铃声|彩铃|手机铃|来电铃|ringtone|ring\s*tone|"
    r"dj\s*慢摇|慢摇|土嗨|车载串烧|车载\s*dj|广场舞|串烧|夜店\s*dj|伤感\s*dj|重低音\s*dj|dj\s*舞曲|"
    r"伴奏|纯伴奏|消音伴奏|卡拉\s*ok|karaoke|off\s*vocal|minus\s*one|backing\s*track|"
    r"循环百遍|百遍循环|单曲循环版|0\.8x|0\.8倍速|1\.2x|倍速版|加速版|减速版|"
    r"全网最火|抖音神曲|网红神曲|试听片段|高潮片段|30秒片段|15秒铃声"
    r")",
    re.IGNORECASE,
)

_WIDE_STAGE_CUE_PATTERN = re.compile(
    r"(?:"
    r"live|unplugged|soundboard|symphony|concerto|quartet|philharmonic|orchestra|"
    r"acoustic|sacd|dsd|binaural|remaster|24bit|192khz|96khz|master|"
    r"交响|协奏|室内乐|管弦|现场|不插电|发烧|试音|母带|实录|原声"
    r")",
    re.IGNORECASE,
)

_ARTIST_SPLIT_PATTERN = re.compile(r"\s*(?:/|、|&|,|，|×|;|feat\.?|ft\.?|with)\s*", re.IGNORECASE)


@dataclass
class RecommendationCandidate:
    """Candidate track entering the hybrid recommender pipeline."""

    track_id: str
    title: str
    artist: str
    album: str = ""
    source: str = "qq"
    rid: str = ""
    cover_url: str = ""
    duration_s: int = 0
    quality_hint: str = "FLAC"
    genre_id: str = ""
    genre_weights: dict[str, float] | None = None
    acoustic_vector: tuple[float, ...] | None = None
    source_obj: Any = None


@dataclass
class RecommendedTrackItem:
    """Ranked recommendation output with explainable Chinese reason and badge."""

    candidate: RecommendationCandidate
    score: float
    genre_id: str
    genre_label: str
    reason_tag: str
    quality_badge: str
    is_exploration: bool = False

    @property
    def track_id(self) -> str:
        return self.candidate.track_id

    @property
    def title(self) -> str:
        return self.candidate.title

    @property
    def artist(self) -> str:
        return self.candidate.artist

    @property
    def album(self) -> str:
        return self.candidate.album

    @property
    def source(self) -> str:
        return self.candidate.source

    @property
    def cover_url(self) -> str:
        return self.candidate.cover_url

    @property
    def payload(self) -> Any:
        return self.candidate.source_obj if self.candidate.source_obj is not None else self.candidate

    def to_dict(self, *, is_favorite: bool = False) -> dict[str, Any]:
        return {
            "track_id": self.candidate.track_id,
            "title": self.candidate.title,
            "artist": self.candidate.artist,
            "album": self.candidate.album,
            "source": self.candidate.source,
            "rid": self.candidate.rid,
            "cover_url": self.candidate.cover_url,
            "duration_s": self.candidate.duration_s,
            "quality_hint": self.candidate.quality_hint,
            "quality_badge": self.quality_badge,
            "genre_id": self.genre_id,
            "genre_label": self.genre_label,
            "reason_tag": self.reason_tag,
            "score": round(self.score, 6),
            "is_exploration": self.is_exploration,
            "is_favorite": bool(is_favorite),
            "payload": self.payload,
        }


@dataclass(frozen=True)
class ScoringWeights:
    """Configurable linear weights for the hybrid relevance score."""

    w_taste: float = 0.34
    w_artist: float = 0.16
    w_cooccur: float = 0.12
    w_hifi: float = 0.22
    w_bandit: float = 0.16


@dataclass(frozen=True)
class ScoreBreakdown:
    """Detailed per-signal breakdown of a candidate's hybrid score."""

    total_score: float
    taste_cosine: float
    artist_affinity: float
    cooccur_score: float
    hifi_purity_bonus: float
    hifi_base_bonus: float
    hardware_stage_bonus: float
    thompson_sample: float
    fatigue_penalty: float
    spam_penalty: float
    is_spam: bool
    genre_id: str
    genre_label: str
    quality_badge: str


_TAXONOMY_PROBED = False
_TASTE_PROBED = False


def _lazy_taxonomy_module() -> Any | None:
    global _TAXONOMY_PROBED
    mod = sys.modules.get("cozone.core.music_genre_taxonomy")
    if mod is not None:
        return mod
    if _TAXONOMY_PROBED:
        return None
    _TAXONOMY_PROBED = True
    try:
        return importlib.import_module("cozone.core.music_genre_taxonomy")
    except Exception:
        return None


def _lazy_taste_module() -> Any | None:
    global _TASTE_PROBED
    mod = sys.modules.get("cozone.core.music_taste_profile")
    if mod is not None:
        return mod
    if _TASTE_PROBED:
        return None
    _TASTE_PROBED = True
    try:
        return importlib.import_module("cozone.core.music_taste_profile")
    except Exception:
        return None


def _normalize_text(text: str) -> str:
    return " ".join(str(text or "").strip().lower().split())


def _normalize_artist(artist: str) -> str:
    return _normalize_text(artist)


def _split_artists(artist: str) -> list[str]:
    norm = _normalize_artist(artist)
    if not norm:
        return []
    parts = [p.strip() for p in _ARTIST_SPLIT_PATTERN.split(norm) if p.strip()]
    if norm not in parts:
        parts.insert(0, norm)
    return parts


def _genre_meta(genre_id: str) -> dict[str, Any]:
    tax = _lazy_taxonomy_module()
    if tax is not None:
        by_id = getattr(tax, "GENRE_BY_ID", None)
        if isinstance(by_id, Mapping) and genre_id in by_id:
            spec = by_id[genre_id]
            return {
                "genre_id": genre_id,
                "family_id": str(getattr(spec, "family_id", "")),
                "title_zh": str(getattr(spec, "title_zh", _FALLBACK_GENRE_META.get(genre_id, {}).get("title_zh", genre_id))),
                "short_label": str(getattr(spec, "short_label", _SHORT_GENRE_LABELS.get(genre_id, genre_id))),
                "hifi_affinity": float(getattr(spec, "hifi_affinity", 0.7)),
                "acoustic_centroid": tuple(float(v) for v in getattr(spec, "acoustic_centroid", (0.5,) * 8)),
            }
    return _FALLBACK_GENRE_META.get(genre_id, _FALLBACK_GENRE_META["cpop"])


def _all_genre_ids() -> tuple[str, ...]:
    tax = _lazy_taxonomy_module()
    if tax is not None:
        all_specs = getattr(tax, "ALL_24_GENRES", None)
        if all_specs:
            ids = tuple(str(getattr(s, "genre_id", "")) for s in all_specs if getattr(s, "genre_id", ""))
            if len(ids) == 24:
                return ids
    return ALL_24_GENRE_IDS


def _safe_short_label(genre_id: str) -> str:
    """Return a concise <= 4-char Chinese label so reason_tag always stays <= 14 chars."""
    if genre_id in _SHORT_GENRE_LABELS:
        return _SHORT_GENRE_LABELS[genre_id]
    meta = _genre_meta(genre_id)
    label = str(meta.get("short_label") or meta.get("title_zh") or genre_id).strip()
    return label[:4] if len(label) > 4 else label


def cosine_similarity_vectors(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity in [0.0, 1.0] for two numeric sequences."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b):
        fa = float(a)
        fb = float(b)
        if not (math.isfinite(fa) and math.isfinite(fb)):
            continue
        dot += fa * fb
        norm_a += fa * fa
        norm_b += fb * fb
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    val = dot / math.sqrt(norm_a * norm_b)
    return max(0.0, min(1.0, val))


def cosine_similarity_dicts(dict_a: Mapping[str, float], dict_b: Mapping[str, float]) -> float:
    """Compute cosine similarity in [0.0, 1.0] over sparse non-negative weight maps."""
    if not dict_a or not dict_b:
        return 0.0
    pos_a = {k: float(v) for k, v in dict_a.items() if isinstance(v, (int, float)) and math.isfinite(v) and v > 0.0}
    pos_b = {k: float(v) for k, v in dict_b.items() if isinstance(v, (int, float)) and math.isfinite(v) and v > 0.0}
    if not pos_a or not pos_b:
        return 0.0
    dot = sum(val * pos_b.get(k, 0.0) for k, val in pos_a.items())
    norm_a = math.sqrt(sum(v * v for v in pos_a.values()))
    norm_b = math.sqrt(sum(v * v for v in pos_b.values()))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def is_spam_track(title: str, artist: str = "", album: str = "", duration_s: int = 0) -> bool:
    """Detect low-quality spam tracks (ringtones, karaoke backing tracks, DJ mashups, loop bait)."""
    joined = f"{title or ''} {artist or ''} {album or ''}"
    if _SPAM_PATTERN.search(joined):
        return True
    # Only flag very short clips when an explicit positive duration is provided.
    if isinstance(duration_s, (int, float)) and 0 < duration_s < 35:
        return True
    return False


def classify_hifi_tier(quality_hint: str) -> tuple[float, str, str]:
    """Classify quality_hint into (base_purity_bonus, tier_key, quality_badge).

    Tier scores:
    - DSD / Master 24/192: +1.00
    - Hi-Res 24/96:        +0.82
    - FLAC Lossless:       +0.62
    - 320k HQ:             +0.20
    - 128k lossy:           0.00
    """
    raw = str(quality_hint or "").strip()
    low = raw.lower()
    if not low:
        return 0.15, "standard", "标准"

    # Tier 1: DSD / DXD / Master 24/192 (+1.00)
    if any(tok in low for tok in ("dsd", "dsf", "dff", "sacd", "dxd")):
        m = re.search(r"dsd\s*(64|128|256|512)", low)
        badge = f"DSD{m.group(1)}" if m else "DSD"
        return 1.00, "dsd", badge
    if any(tok in low for tok in ("master", "母带", "192khz", "192k", "24/192", "176.4", "176khz", "jymaster", "atmos", "mqa")):
        badge = "Master 24/192" if ("192" in low or "master" in low or "母带" in low) else "Master"
        return 1.00, "master", badge

    # Tier 2: Hi-Res 24/96 (+0.82)
    if any(tok in low for tok in ("hi-res", "hires", "hi_res", "24/96", "24/88", "24/48", "24bit", "24-bit", "24b", "96khz", "96k", "88.2", "臻品音质", "sq24")):
        badge = "Hi-Res 24/96" if ("96" in low or "24/96" in low) else "Hi-Res"
        return 0.82, "hires", badge

    # Tier 3: FLAC / Lossless (+0.62)
    if any(tok in low for tok in ("flac", "wav", "alac", "ape", "wavpack", "wv", "aiff", "tta", "tak", "lossless", "无损", "sq", "16/44", "16/48", "16bit", "pcm", "cd")):
        if "wav" in low and "wavpack" not in low:
            badge = "WAV"
        elif "alac" in low:
            badge = "ALAC"
        else:
            badge = "FLAC"
        return 0.62, "lossless", badge

    # Tier 4: 320k HQ (+0.20)
    if any(tok in low for tok in ("320", "hq", "exhigh", "高品", "256k", "256kbps", "opus", "ogg 320")):
        return 0.20, "hq320", "320k"

    # Tier 5: 128k / low lossy (0.00)
    if any(tok in low for tok in ("128", "96kbps", "64k", "low", "standard", "标准", "mp3", "aac", "m4a")):
        return 0.00, "lossy128", "128k"

    return 0.15, "standard", "标准"


def compute_hifi_purity_bonus(
    quality_hint: str,
    *,
    acoustic_vector: Sequence[float] | None = None,
    genre_id: str = "",
    title: str = "",
    album: str = "",
    hifi_hardware_boost: bool = True,
) -> tuple[float, str]:
    """Compute HiFi purity bonus plus optional wide-soundstage audiophile boost (高解析宽声场试音).

    Returns ``(total_bonus, quality_badge)``.
    """
    base_bonus, _tier, badge = classify_hifi_tier(quality_hint)
    hw_bonus = _compute_hardware_stage_bonus(
        base_bonus=base_bonus,
        acoustic_vector=acoustic_vector,
        genre_id=genre_id,
        title=title,
        album=album,
        quality_hint=quality_hint,
        enabled=hifi_hardware_boost,
    )
    return base_bonus + hw_bonus, badge


def _compute_hardware_stage_bonus(
    *,
    base_bonus: float,
    acoustic_vector: Sequence[float] | None,
    genre_id: str,
    title: str,
    album: str,
    quality_hint: str,
    enabled: bool,
) -> float:
    """Wide-soundstage & high-dynamic-range audiophile recording bonus (高解析宽声场试音)."""
    if not enabled or base_bonus < 0.60:
        return 0.0

    vec = tuple(acoustic_vector) if acoustic_vector and len(acoustic_vector) == 8 else _genre_meta(genre_id)["acoustic_centroid"]
    soundstage = float(vec[1])
    purity = float(vec[3])
    dynamic_range = float(vec[4])
    hires_prio = float(vec[7])

    stage_index = 0.40 * soundstage + 0.35 * dynamic_range + 0.15 * purity + 0.10 * hires_prio
    bonus = 0.0
    if stage_index > 0.62:
        bonus += 0.22 * min(1.0, (stage_index - 0.62) / 0.34)
    if genre_id in _WIDE_STAGE_GENRES:
        bonus += 0.04
    cue_text = f"{title} {album} {quality_hint}"
    if _WIDE_STAGE_CUE_PATTERN.search(cue_text):
        bonus += 0.04
    # Scale slightly by resolution purity (Hi-Res/DSD showcase dynamic range even more cleanly).
    resolution_factor = 1.0 if base_bonus >= 0.80 else 0.72
    return round(min(0.28, bonus * resolution_factor), 6)


def candidate_from_any(obj: Any) -> RecommendationCandidate:
    """Convert a RecommendationCandidate, dict, or track-like object into RecommendationCandidate."""
    if isinstance(obj, RecommendationCandidate):
        return obj
    if isinstance(obj, Mapping):
        raw_weights = obj.get("genre_weights")
        weights = dict(raw_weights) if isinstance(raw_weights, Mapping) else None
        raw_vec = obj.get("acoustic_vector")
        vec = tuple(float(v) for v in raw_vec) if isinstance(raw_vec, Sequence) and not isinstance(raw_vec, (str, bytes)) else None
        source = str(obj.get("source") or obj.get("provider") or "qq").strip() or "qq"
        rid = str(obj.get("rid") or obj.get("item_id") or "").strip()
        if not rid:
            raw_id = str(obj.get("id") or "").strip()
            if raw_id and raw_id.isdigit():
                rid = raw_id
        track_id = str(obj.get("track_id") or obj.get("item_id") or obj.get("id") or "").strip()
        if not track_id and rid:
            track_id = f"{source}:{rid}"
        raw_dur_s = obj.get("duration_s")
        if raw_dur_s is None:
            raw_dur_ms = obj.get("duration_ms")
            if raw_dur_ms:
                try:
                    raw_dur_s = int(float(raw_dur_ms)) // 1000
                except (TypeError, ValueError):
                    raw_dur_s = 0
            else:
                raw_dur_s = obj.get("duration", 0)
        try:
            duration_s = max(0, int(float(raw_dur_s or 0)))
        except (TypeError, ValueError):
            duration_s = 0
        return RecommendationCandidate(
            track_id=track_id,
            title=str(obj.get("title") or obj.get("name") or "").strip(),
            artist=str(obj.get("artist") or obj.get("creator") or obj.get("singer") or "").strip(),
            album=str(obj.get("album") or "").strip(),
            source=source,
            rid=rid,
            cover_url=str(obj.get("cover_url") or obj.get("artwork_url") or "").strip(),
            duration_s=duration_s,
            quality_hint=str(obj.get("quality_hint") or obj.get("spec_badge") or obj.get("quality") or "FLAC").strip() or "FLAC",
            genre_id=str(obj.get("genre_id") or obj.get("primary_genre") or "").strip(),
            genre_weights=weights,
            acoustic_vector=vec,
            source_obj=obj.get("source_obj", obj),
        )

    source = str(getattr(obj, "source", "") or getattr(obj, "provider", "") or "qq").strip() or "qq"
    rid = str(getattr(obj, "rid", "") or getattr(obj, "item_id", "") or "").strip()
    track_id = str(getattr(obj, "track_id", "") or getattr(obj, "item_id", "") or getattr(obj, "path", "") or "").strip()
    if not track_id and rid:
        track_id = f"{source}:{rid}"
    title = str(getattr(obj, "title", "") or getattr(obj, "name", "") or "").strip()
    artist = str(getattr(obj, "artist", "") or getattr(obj, "creator", "") or "").strip()
    album = str(getattr(obj, "album", "") or "").strip()
    cover_url = str(getattr(obj, "cover_url", "") or getattr(obj, "artwork_url", "") or "").strip()
    dur_s = getattr(obj, "duration_s", None)
    if dur_s is None:
        dur_ms = getattr(obj, "duration_ms", 0) or 0
        try:
            dur_s = int(float(dur_ms)) // 1000 if dur_ms else int(float(getattr(obj, "duration", 0) or 0))
        except (TypeError, ValueError):
            dur_s = 0
    try:
        duration_s = max(0, int(float(dur_s or 0)))
    except (TypeError, ValueError):
        duration_s = 0
    quality_hint = str(getattr(obj, "quality_hint", "") or getattr(obj, "spec_badge", "") or "FLAC").strip() or "FLAC"
    genre_id = str(getattr(obj, "genre_id", "") or getattr(obj, "primary_genre", "") or "").strip()
    return RecommendationCandidate(
        track_id=track_id,
        title=title,
        artist=artist,
        album=album,
        source=source,
        rid=rid,
        cover_url=cover_url,
        duration_s=duration_s,
        quality_hint=quality_hint,
        genre_id=genre_id,
        source_obj=obj,
    )


_LIVE_CHART_MAX_CAPACITY = 240
_SYNTHETIC_RID_PREFIXES: tuple[str, ...] = ("seed_", "seed:", "bench_", "demo_", "radio_", "rec_")
_DEAD_SOURCES: frozenset[str] = frozenset({"ia_hires", "seed", "recommender", "radio", "for_you"})


def _is_real_playable_rid(rid: str, source: str) -> bool:
    src = str(source or "").strip().lower()
    if src in _DEAD_SOURCES:
        return False
    cleaned = str(rid or "").strip()
    if not cleaned:
        return False
    low = cleaned.lower()
    if low.startswith(_SYNTHETIC_RID_PREFIXES):
        return False
    return True


def _is_synthetic_seed_candidate(cand: RecommendationCandidate) -> bool:
    tid = str(cand.track_id or "").strip().lower()
    rid = str(cand.rid or "").strip().lower()
    return tid.startswith("seed:") or rid.startswith("seed_")


@dataclass
class _ExtractedTaste:
    genre_affinity: dict[str, float] = field(default_factory=dict)
    acoustic_profile: tuple[float, ...] = ()
    artist_affinity: dict[str, float] = field(default_factory=dict)
    artist_max_positive: float = 1.0
    bandit_posteriors: dict[str, tuple[float, float]] = field(default_factory=dict)
    disliked_tracks: frozenset[str] = frozenset()
    disliked_artists: frozenset[str] = frozenset()
    recent_track_ids: tuple[str, ...] = ()
    recent_seed_titles: tuple[str, ...] = ()
    cooccurrence_map: dict[str, float] = field(default_factory=dict)
    cold_start: bool = True


def _extract_taste(taste: Any) -> _ExtractedTaste:
    """Safely normalize UserTasteSnapshot, dict, or None into internal fields."""
    if taste is None:
        return _ExtractedTaste()

    def _get(name: str, default: Any) -> Any:
        if isinstance(taste, Mapping):
            return taste.get(name, default)
        return getattr(taste, name, default)

    raw_genres = _get("genre_affinity", {}) or {}
    genre_affinity: dict[str, float] = {}
    if isinstance(raw_genres, Mapping):
        for k, v in raw_genres.items():
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(fv):
                genre_affinity[str(k)] = fv

    raw_acoustic = _get("acoustic_profile", ()) or ()
    acoustic_profile: tuple[float, ...] = ()
    if isinstance(raw_acoustic, Sequence) and not isinstance(raw_acoustic, (str, bytes)) and len(raw_acoustic) == 8:
        vals = tuple(float(v) for v in raw_acoustic)
        if all(math.isfinite(v) for v in vals) and any(v > 0.0 for v in vals):
            acoustic_profile = vals

    raw_artists = _get("artist_affinity", {}) or {}
    artist_affinity: dict[str, float] = {}
    if isinstance(raw_artists, Mapping):
        for k, v in raw_artists.items():
            nk = _normalize_artist(str(k))
            if not nk:
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(fv):
                artist_affinity[nk] = max(artist_affinity.get(nk, -1e9), fv) if nk in artist_affinity else fv
    pos_artist_vals = [v for v in artist_affinity.values() if v > 0.0]
    artist_max_pos = max(1.0, max(pos_artist_vals)) if pos_artist_vals else 1.0

    raw_bandit = _get("bandit_posteriors", {}) or {}
    bandit_posteriors: dict[str, tuple[float, float]] = {}
    if isinstance(raw_bandit, Mapping):
        for gid, pair in raw_bandit.items():
            if isinstance(pair, Sequence) and len(pair) >= 2:
                try:
                    a = max(0.05, float(pair[0]))
                    b = max(0.05, float(pair[1]))
                    if math.isfinite(a) and math.isfinite(b):
                        bandit_posteriors[str(gid)] = (a, b)
                except (TypeError, ValueError):
                    continue

    raw_disliked_tracks = _get("disliked_tracks", ()) or ()
    disliked_tracks = frozenset(str(x).strip() for x in raw_disliked_tracks if str(x).strip())

    raw_disliked_artists = _get("disliked_artists", ()) or ()
    disliked_artists = frozenset(
        part
        for item in raw_disliked_artists
        for part in _split_artists(str(item))
        if part
    )

    raw_recent = _get("recent_track_ids", ()) or ()
    recent_track_ids = tuple(str(x).strip() for x in raw_recent if str(x).strip())

    raw_seeds = _get("recent_seed_titles", ()) or ()
    recent_seed_titles = tuple(_normalize_text(str(x)) for x in raw_seeds if str(x).strip())

    raw_cooc = _get("cooccurrence_scores", None) or _get("cooccurrence", None) or {}
    cooc_map: dict[str, float] = {}
    if isinstance(raw_cooc, Mapping):
        for k, v in raw_cooc.items():
            if isinstance(v, (int, float)) and math.isfinite(v):
                cooc_map[str(k)] = float(v)

    has_positive_taste = any(v > 0.0 for v in genre_affinity.values()) or bool(acoustic_profile) or bool(pos_artist_vals)
    cold_start_raw = _get("cold_start", None)
    cold_start = bool(cold_start_raw) if isinstance(cold_start_raw, bool) else (not has_positive_taste)
    if has_positive_taste and cold_start_raw is None:
        cold_start = False

    return _ExtractedTaste(
        genre_affinity=genre_affinity,
        acoustic_profile=acoustic_profile,
        artist_affinity=artist_affinity,
        artist_max_positive=artist_max_pos,
        bandit_posteriors=bandit_posteriors,
        disliked_tracks=disliked_tracks,
        disliked_artists=disliked_artists,
        recent_track_ids=recent_track_ids,
        recent_seed_titles=recent_seed_titles,
        cooccurrence_map=cooc_map,
        cold_start=cold_start,
    )


class MusicSmartRecommender:
    """Hybrid multi-signal personalized recommender with MMR diversity re-ranking."""

    def __init__(
        self,
        *,
        tagger: Any = None,
        weights: ScoringWeights | None = None,
        lambda_param: float = 0.74,
        exploration_ratio: float = 0.25,
        hifi_hardware_boost: bool = True,
        seed: int | None = None,
    ) -> None:
        self._tagger = tagger
        self.weights = weights or ScoringWeights()
        self.lambda_param = max(0.0, min(1.0, float(lambda_param)))
        self.exploration_ratio = max(0.0, min(0.8, float(exploration_ratio)))
        self.hifi_hardware_boost = bool(hifi_hardware_boost)
        self._rng = random.Random(seed)
        self._state_lock = threading.RLock()
        self._live_chart_candidates: dict[str, RecommendationCandidate] = {}
        self._unplayable_track_ids: set[str] = set()

    @property
    def unplayable_track_ids(self) -> frozenset[str]:
        with self._state_lock:
            return frozenset(self._unplayable_track_ids)

    def is_track_unplayable(self, track_id: str) -> bool:
        tid = str(track_id or "").strip()
        if not tid:
            return False
        with self._state_lock:
            return tid in self._unplayable_track_ids

    def mark_track_unplayable(self, track_id: str) -> None:
        """Exclude an unplayable track for the rest of this recommender session."""
        tid = str(track_id or "").strip()
        if not tid:
            return
        with self._state_lock:
            self._unplayable_track_ids.add(tid)
            removed = self._live_chart_candidates.pop(tid, None)
            if removed is not None and removed.rid:
                self._unplayable_track_ids.add(removed.rid.strip())
            for key in list(self._live_chart_candidates.keys()):
                cand = self._live_chart_candidates[key]
                if cand.rid and cand.rid.strip() == tid:
                    self._live_chart_candidates.pop(key, None)
                    self._unplayable_track_ids.add(cand.track_id.strip())

    def clear_unplayable_tracks(self) -> None:
        with self._state_lock:
            self._unplayable_track_ids.clear()

    def ingest_live_chart_candidates(self, tracks: Sequence[Any] | None) -> int:
        """Ingest live chart tracks (FreeMusicTrack or dicts with real rid + cover_url).

        Safe no-op on empty/None input. Valid non-spam live tracks are converted into
        ``RecommendationCandidate`` entries blended into ``recommend_for_you(...)`` and
        ``recommend(...)`` alongside the 24-genre seed pool.
        """
        if not tracks:
            return 0
        ingested = 0
        with self._state_lock:
            pair_to_tid: dict[tuple[str, str], str] = {
                (_normalize_artist(c.artist), _normalize_text(c.title)): tid
                for tid, c in self._live_chart_candidates.items()
                if c.title
            }
            for item in tracks:
                if item is None or isinstance(item, (str, bytes, int, float)):
                    continue
                try:
                    cand = candidate_from_any(item)
                except Exception:
                    continue
                title = cand.title.strip()
                if not title:
                    continue
                source = str(cand.source or "").strip().lower() or "wy"
                rid = str(cand.rid or "").strip()
                if not _is_real_playable_rid(rid, source):
                    continue
                track_id = str(cand.track_id or "").strip() or f"{source}:{rid}"
                if track_id in self._unplayable_track_ids or rid in self._unplayable_track_ids:
                    continue
                if self.is_spam_candidate(cand):
                    continue

                normalized = RecommendationCandidate(
                    track_id=track_id,
                    title=title,
                    artist=cand.artist.strip(),
                    album=cand.album.strip(),
                    source=source,
                    rid=rid,
                    cover_url=cand.cover_url.strip(),
                    duration_s=max(0, int(cand.duration_s or 0)),
                    quality_hint=cand.quality_hint.strip() or "FLAC",
                    genre_id=cand.genre_id.strip(),
                    genre_weights=dict(cand.genre_weights) if cand.genre_weights else None,
                    acoustic_vector=cand.acoustic_vector,
                    source_obj=cand.source_obj if cand.source_obj is not None else item,
                )

                pair = (_normalize_artist(normalized.artist), _normalize_text(normalized.title))
                existing_tid = pair_to_tid.get(pair) if pair[1] else None
                if existing_tid and existing_tid != track_id and existing_tid in self._live_chart_candidates:
                    prev = self._live_chart_candidates[existing_tid]
                    # Upgrade only if new entry brings artwork or higher audio purity.
                    prev_has_cover = prev.cover_url.startswith(("http://", "https://"))
                    new_has_cover = normalized.cover_url.startswith(("http://", "https://"))
                    if (new_has_cover and not prev_has_cover) or (
                        new_has_cover == prev_has_cover
                        and classify_hifi_tier(normalized.quality_hint)[0] > classify_hifi_tier(prev.quality_hint)[0]
                    ):
                        self._live_chart_candidates.pop(existing_tid, None)
                    else:
                        continue

                prev_same = self._live_chart_candidates.get(track_id)
                if prev_same is not None:
                    if (
                        prev_same.cover_url == normalized.cover_url
                        and prev_same.quality_hint == normalized.quality_hint
                        and prev_same.title == normalized.title
                    ):
                        continue
                    if prev_same.cover_url and not normalized.cover_url:
                        normalized = RecommendationCandidate(
                            track_id=normalized.track_id,
                            title=normalized.title,
                            artist=normalized.artist,
                            album=normalized.album,
                            source=normalized.source,
                            rid=normalized.rid,
                            cover_url=prev_same.cover_url,
                            duration_s=normalized.duration_s or prev_same.duration_s,
                            quality_hint=normalized.quality_hint,
                            genre_id=normalized.genre_id or prev_same.genre_id,
                            genre_weights=normalized.genre_weights or prev_same.genre_weights,
                            acoustic_vector=normalized.acoustic_vector or prev_same.acoustic_vector,
                            source_obj=normalized.source_obj,
                        )
                    self._live_chart_candidates[track_id] = normalized
                    if pair[1]:
                        pair_to_tid[pair] = track_id
                    ingested += 1
                    continue

                self._live_chart_candidates[track_id] = normalized
                if pair[1]:
                    pair_to_tid[pair] = track_id
                ingested += 1

            while len(self._live_chart_candidates) > _LIVE_CHART_MAX_CAPACITY:
                oldest_key = next(iter(self._live_chart_candidates))
                self._live_chart_candidates.pop(oldest_key, None)

        return ingested

    def list_live_chart_candidates(self) -> list[RecommendationCandidate]:
        with self._state_lock:
            return list(self._live_chart_candidates.values())

    def clear_live_chart_candidates(self) -> None:
        with self._state_lock:
            self._live_chart_candidates.clear()

    def _get_tagger(self) -> Any | None:
        if self._tagger is not None:
            return self._tagger
        tax = _lazy_taxonomy_module()
        if tax is not None:
            tagger_cls = getattr(tax, "GenreAcousticTagger", None)
            if callable(tagger_cls):
                try:
                    self._tagger = tagger_cls()
                    return self._tagger
                except Exception:
                    return None
        return None

    def _resolve_features(
        self,
        candidate: RecommendationCandidate,
    ) -> tuple[str, dict[str, float], tuple[float, ...]]:
        """Resolve (primary_genre_id, normalized_genre_weights, 8d_acoustic_vector)."""
        valid_ids = set(_all_genre_ids())
        explicit_gid = candidate.genre_id if candidate.genre_id in valid_ids else ""
        explicit_weights: dict[str, float] | None = None
        if candidate.genre_weights:
            cleaned = {
                str(k): float(v)
                for k, v in candidate.genre_weights.items()
                if str(k) in valid_ids and isinstance(v, (int, float)) and math.isfinite(v) and v > 0.0
            }
            if cleaned:
                explicit_weights = cleaned

        explicit_vec: tuple[float, ...] | None = None
        if candidate.acoustic_vector and len(candidate.acoustic_vector) == 8:
            vals = tuple(max(0.0, min(1.0, float(v))) for v in candidate.acoustic_vector)
            if all(math.isfinite(v) for v in vals):
                explicit_vec = vals

        if explicit_gid and explicit_weights and explicit_vec:
            return explicit_gid, explicit_weights, explicit_vec

        # Try full Wave-1 GenreAcousticTagger when available.
        inferred_gid = ""
        inferred_weights: dict[str, float] = {}
        inferred_vec: tuple[float, ...] | None = None
        if not (explicit_gid and explicit_weights and explicit_vec):
            tagger = self._get_tagger()
            if tagger is not None and hasattr(tagger, "classify_track"):
                try:
                    feat = tagger.classify_track(
                        title=candidate.title,
                        artist=candidate.artist,
                        album=candidate.album,
                        source=candidate.source,
                        quality_hint=candidate.quality_hint,
                        category_hint=explicit_gid,
                    )
                    cand_gid = str(getattr(feat, "primary_genre", "") or "")
                    if cand_gid in valid_ids:
                        inferred_gid = cand_gid
                    raw_w = getattr(feat, "genre_weights", None)
                    if isinstance(raw_w, Mapping):
                        inferred_weights = {
                            str(k): float(v)
                            for k, v in raw_w.items()
                            if str(k) in valid_ids and isinstance(v, (int, float)) and v > 0.0
                        }
                    raw_v = getattr(feat, "acoustic_vector", None)
                    if isinstance(raw_v, Sequence) and len(raw_v) == 8:
                        inferred_vec = tuple(max(0.0, min(1.0, float(v))) for v in raw_v)
                except Exception:
                    pass

        if not inferred_gid:
            inferred_gid = self._fallback_classify_genre(candidate)

        primary_gid = explicit_gid or (
            max(explicit_weights, key=explicit_weights.get) if explicit_weights else inferred_gid
        )
        if primary_gid not in valid_ids:
            primary_gid = "cpop"

        if explicit_weights:
            weights = dict(explicit_weights)
            if explicit_gid and explicit_gid not in weights:
                weights[explicit_gid] = max(weights.values(), default=1.0)
        elif explicit_gid:
            weights = {explicit_gid: 1.0}
            for k, v in inferred_weights.items():
                if k != explicit_gid and v > 0.15:
                    weights[k] = round(v * 0.45, 4)
        elif inferred_weights:
            weights = dict(inferred_weights)
        else:
            weights = {primary_gid: 1.0}

        if explicit_vec:
            acoustic_vec = explicit_vec
        elif explicit_gid:
            acoustic_vec = _genre_meta(explicit_gid)["acoustic_centroid"]
        elif inferred_vec:
            acoustic_vec = inferred_vec
        else:
            acoustic_vec = _blend_acoustic_centroids(weights, primary_gid)

        return primary_gid, weights, acoustic_vec

    def _fallback_classify_genre(self, candidate: RecommendationCandidate) -> str:
        artists = _split_artists(candidate.artist)
        for art in artists:
            if art in _FALLBACK_ARTIST_GENRES:
                return _FALLBACK_ARTIST_GENRES[art]
            for known, gid in _FALLBACK_ARTIST_GENRES.items():
                if len(known) >= 3 and known in art:
                    return gid

        joined = _normalize_text(f"{candidate.title} {candidate.album} {candidate.artist}")
        for gid, keywords in _FALLBACK_KEYWORD_GENRES:
            if any(kw in joined for kw in keywords):
                return gid
        return "cpop"

    def is_spam_candidate(self, candidate: RecommendationCandidate) -> bool:
        return is_spam_track(candidate.title, candidate.artist, candidate.album, candidate.duration_s)

    def sample_genre_bandits(
        self,
        taste: Any = None,
        *,
        seed: int | None = None,
        rng: random.Random | None = None,
    ) -> dict[str, float]:
        """Draw deterministic-seedable Beta(alpha, beta) Thompson samples across all 24 genres."""
        extracted = _extract_taste(taste)
        gen = rng if rng is not None else (random.Random(seed) if seed is not None else self._rng)
        samples: dict[str, float] = {}
        for gid in _all_genre_ids():
            alpha, beta = extracted.bandit_posteriors.get(gid, (1.5, 1.5))
            samples[gid] = gen.betavariate(max(0.05, alpha), max(0.05, beta))
        return samples

    def _compute_taste_cosine(
        self,
        extracted: _ExtractedTaste,
        genre_weights: Mapping[str, float],
        acoustic_vector: tuple[float, ...],
        primary_genre: str,
    ) -> float:
        has_genre = any(v > 0.0 for v in extracted.genre_affinity.values())
        has_acoustic = len(extracted.acoustic_profile) == 8

        if not has_genre and not has_acoustic:
            return 0.50

        genre_cos = cosine_similarity_dicts(genre_weights, extracted.genre_affinity) if has_genre else 0.0
        target_acoustic = extracted.acoustic_profile
        if not has_acoustic and has_genre:
            target_acoustic = _blend_acoustic_centroids(
                {k: v for k, v in extracted.genre_affinity.items() if v > 0.0},
                primary_genre,
            )

        acoustic_cos = cosine_similarity_vectors(acoustic_vector, target_acoustic) if target_acoustic else 0.0

        if has_genre and target_acoustic:
            base = 0.65 * genre_cos + 0.35 * acoustic_cos
        elif has_genre:
            base = genre_cos
        else:
            base = acoustic_cos

        # Negative explicit genre affinity gently lowers alignment.
        neg_val = extracted.genre_affinity.get(primary_genre, 0.0)
        if neg_val < 0.0:
            base = max(0.0, base - min(0.35, abs(neg_val) * 0.25))
        return max(0.0, min(1.0, base))

    def _compute_artist_affinity(self, extracted: _ExtractedTaste, artist: str) -> float:
        if not extracted.artist_affinity:
            return 0.0
        parts = _split_artists(artist)
        best = 0.0
        for part in parts:
            val = extracted.artist_affinity.get(part)
            if val is not None and val > 0.0:
                normed = val / extracted.artist_max_positive
                if normed > best:
                    best = normed
        return max(0.0, min(1.0, best))

    def _compute_cooccur_score(
        self,
        candidate: RecommendationCandidate,
        extracted: _ExtractedTaste,
        cooccurrence_scores: Mapping[str, float] | None,
        cooccurrence_graph: Mapping[str, Mapping[str, float]] | None,
    ) -> float:
        raw = 0.0
        keys = [candidate.track_id]
        if candidate.rid:
            keys.append(candidate.rid)
        norm_title = _normalize_text(candidate.title)
        norm_artist = _normalize_artist(candidate.artist)
        if norm_title:
            keys.append(norm_title)
        if norm_artist and norm_title:
            keys.append(f"{norm_artist}::{norm_title}")

        for mapping in (cooccurrence_scores, extracted.cooccurrence_map):
            if not mapping:
                continue
            for key in keys:
                val = mapping.get(key)
                if isinstance(val, (int, float)) and math.isfinite(val) and val > raw:
                    raw = float(val)

        if cooccurrence_graph:
            seeds = list(extracted.recent_track_ids) + list(extracted.recent_seed_titles)
            for seed_key in seeds:
                neighbors = cooccurrence_graph.get(seed_key)
                if not isinstance(neighbors, Mapping):
                    continue
                for key in keys:
                    val = neighbors.get(key)
                    if isinstance(val, (int, float)) and math.isfinite(val) and val > raw:
                        raw = float(val)

        if raw <= 0.0:
            return 0.0
        if raw <= 1.0:
            return raw
        return raw / (raw + 2.0)

    def _compute_fatigue_penalty(
        self,
        candidate: RecommendationCandidate,
        extracted: _ExtractedTaste,
        primary_genre: str,
        suppressed_genres: frozenset[str],
    ) -> float:
        penalty = 0.0

        # Severe suppression for disliked artists.
        cand_artists = set(_split_artists(candidate.artist))
        if cand_artists & extracted.disliked_artists:
            penalty += 1.25

        # Recency fatigue for just-played tracks.
        if extracted.recent_track_ids:
            recent_ids = extracted.recent_track_ids
            match_idx: int | None = None
            for idx, rid in enumerate(recent_ids):
                if rid == candidate.track_id or (candidate.rid and rid == candidate.rid):
                    match_idx = idx
                    break
            if match_idx is not None:
                penalty += max(0.32, 0.72 * math.exp(-match_idx / 8.0))

        # Session real-time skip-suppressed genres (used by SmartHiFiRadioController).
        if primary_genre in suppressed_genres:
            penalty += 0.85

        return round(penalty, 6)

    def score_candidate(
        self,
        candidate: RecommendationCandidate,
        taste: Any = None,
        *,
        thompson_by_genre: Mapping[str, float] | None = None,
        hifi_hardware_boost: bool | None = None,
        focus_genre_id: str | None = None,
        suppressed_genres: Iterable[str] | None = None,
        cooccurrence_scores: Mapping[str, float] | None = None,
        cooccurrence_graph: Mapping[str, Mapping[str, float]] | None = None,
        rng: random.Random | None = None,
    ) -> ScoreBreakdown:
        """Compute full hybrid score and per-signal breakdown for one candidate."""
        extracted = _extract_taste(taste)
        hw_boost = self.hifi_hardware_boost if hifi_hardware_boost is None else bool(hifi_hardware_boost)
        suppressed = frozenset(str(g) for g in (suppressed_genres or ()) if str(g))

        primary_genre, genre_weights, acoustic_vec = self._resolve_features(candidate)
        meta = _genre_meta(primary_genre)
        genre_label = str(meta["title_zh"])

        taste_cos = self._compute_taste_cosine(extracted, genre_weights, acoustic_vec, primary_genre)
        if focus_genre_id:
            if primary_genre == focus_genre_id:
                taste_cos = min(1.0, max(taste_cos, 0.75) + 0.15)
            elif focus_genre_id in genre_weights:
                taste_cos = min(1.0, taste_cos + 0.20 * genre_weights[focus_genre_id])

        artist_aff = self._compute_artist_affinity(extracted, candidate.artist)
        cooccur = self._compute_cooccur_score(candidate, extracted, cooccurrence_scores, cooccurrence_graph)

        hifi_base, _tier, badge = classify_hifi_tier(candidate.quality_hint)
        hw_stage = _compute_hardware_stage_bonus(
            base_bonus=hifi_base,
            acoustic_vector=acoustic_vec,
            genre_id=primary_genre,
            title=candidate.title,
            album=candidate.album,
            quality_hint=candidate.quality_hint,
            enabled=hw_boost,
        )
        hifi_purity = hifi_base + hw_stage

        if thompson_by_genre is not None and primary_genre in thompson_by_genre:
            ts_val = float(thompson_by_genre[primary_genre])
        else:
            sampled = self.sample_genre_bandits(extracted, rng=rng)
            ts_val = sampled.get(primary_genre, 0.5)

        fatigue = self._compute_fatigue_penalty(candidate, extracted, primary_genre, suppressed)
        is_spam = self.is_spam_candidate(candidate)
        spam_penalty = 1.50 if is_spam else 0.0

        w = self.weights
        total = (
            w.w_taste * taste_cos
            + w.w_artist * artist_aff
            + w.w_cooccur * cooccur
            + w.w_hifi * hifi_purity
            + w.w_bandit * ts_val
            - fatigue
            - spam_penalty
        )
        return ScoreBreakdown(
            total_score=round(total, 6),
            taste_cosine=round(taste_cos, 6),
            artist_affinity=round(artist_aff, 6),
            cooccur_score=round(cooccur, 6),
            hifi_purity_bonus=round(hifi_purity, 6),
            hifi_base_bonus=round(hifi_base, 6),
            hardware_stage_bonus=round(hw_stage, 6),
            thompson_sample=round(ts_val, 6),
            fatigue_penalty=round(fatigue, 6),
            spam_penalty=round(spam_penalty, 6),
            is_spam=is_spam,
            genre_id=primary_genre,
            genre_label=genre_label,
            quality_badge=badge,
        )

    def build_reason_tag(
        self,
        breakdown: ScoreBreakdown,
        *,
        is_exploration: bool = False,
        focus_genre_id: str | None = None,
        hifi_hardware_boost: bool = True,
    ) -> str:
        """Build a concise, explainable Chinese reason tag (strictly <= 14 chars, zero hype)."""
        short = _safe_short_label(breakdown.genre_id)
        if is_exploration:
            tag = f"跨曲风探索 · {short}"
        elif focus_genre_id:
            if hifi_hardware_boost and breakdown.hardware_stage_bonus >= 0.14 and breakdown.hifi_base_bonus >= 0.80:
                tag = "宽声场 Hi-Res 臻选"
            elif breakdown.quality_badge.startswith("DSD"):
                tag = "DSD 原生无损推荐"
            elif breakdown.hifi_base_bonus >= 0.95:
                tag = "24bit 母带推荐"
            else:
                tag = f"{short}专属精选"
        elif breakdown.artist_affinity >= 0.45:
            tag = "常听歌手精选"
        elif breakdown.cooccur_score >= 0.45:
            tag = "近期常听高度契合"
        elif hifi_hardware_boost and breakdown.hardware_stage_bonus >= 0.14 and breakdown.hifi_base_bonus >= 0.80:
            tag = "宽声场 Hi-Res 臻选"
        elif breakdown.quality_badge.startswith("DSD"):
            tag = "DSD 原生无损推荐"
        elif breakdown.hifi_base_bonus >= 0.95:
            tag = "24bit 母带推荐"
        elif breakdown.taste_cosine >= 0.55:
            tag = f"延续常听{short}"
        elif breakdown.hifi_base_bonus >= 0.80:
            tag = "Hi-Res 无损精选"
        elif breakdown.hifi_base_bonus >= 0.60:
            tag = f"{short}无损精选"
        else:
            tag = f"精选{short}"

        return tag[:14]

    def _is_hard_excluded(
        self,
        candidate: RecommendationCandidate,
        disliked_tracks: frozenset[str],
        exclude_ids: frozenset[str],
    ) -> bool:
        keys = {candidate.track_id.strip()}
        if candidate.rid:
            keys.add(candidate.rid.strip())
        norm_title = _normalize_text(candidate.title)
        norm_artist = _normalize_artist(candidate.artist)
        if norm_artist and norm_title:
            keys.add(f"{norm_artist}::{norm_title}")
        keys.discard("")
        if keys & disliked_tracks:
            return True
        if keys & exclude_ids:
            return True
        return False

    def _candidate_similarity(
        self,
        item_a: tuple[RecommendationCandidate, str, dict[str, float], tuple[float, ...], ScoreBreakdown],
        item_b: tuple[RecommendationCandidate, str, dict[str, float], tuple[float, ...], ScoreBreakdown],
    ) -> float:
        cand_a, gid_a, gw_a, vec_a, _ = item_a
        cand_b, gid_b, gw_b, vec_b, _ = item_b

        acoustic_sim = cosine_similarity_vectors(vec_a, vec_b)
        if gid_a == gid_b:
            genre_sim = 1.0
        else:
            fam_a = _genre_meta(gid_a).get("family_id", "")
            fam_b = _genre_meta(gid_b).get("family_id", "")
            gw_sim = cosine_similarity_dicts(gw_a, gw_b)
            genre_sim = max(gw_sim, 0.40 if (fam_a and fam_a == fam_b) else 0.0)

        same_artist = 1.0 if (
            _normalize_artist(cand_a.artist) and _normalize_artist(cand_a.artist) == _normalize_artist(cand_b.artist)
        ) else 0.0
        return 0.45 * acoustic_sim + 0.35 * genre_sim + 0.20 * same_artist

    def _identify_core_genres(
        self,
        extracted: _ExtractedTaste,
        thompson_by_genre: Mapping[str, float],
        available_genres: set[str],
    ) -> set[str]:
        pos_genres = [
            (gid, val)
            for gid, val in extracted.genre_affinity.items()
            if val > 0.0 and gid in available_genres
        ]
        if pos_genres:
            pos_genres.sort(key=lambda kv: (-kv[1], kv[0]))
            max_aff = pos_genres[0][1]
            # Keep user's top affinity genres as core, always reserving room for cross-genre exploration
            # when multiple genres exist in the candidate pool.
            max_core = max(1, min(6, len(available_genres) - 1)) if len(available_genres) > 1 else 1
            core = {
                gid
                for gid, val in pos_genres[:max_core]
                if val >= max_aff * 0.25
            }
            if core:
                return core

        # Cold-start: pick top genres by Thompson draw as core anchors so ~25% stays cross-genre exploration.
        if len(available_genres) <= 1:
            return set(available_genres)
        ranked_avail = sorted(
            available_genres,
            key=lambda g: (-thompson_by_genre.get(g, 0.5), g),
        )
        core_size = max(1, min(6, round(len(ranked_avail) * 0.45)))
        if core_size >= len(ranked_avail):
            core_size = len(ranked_avail) - 1
        return set(ranked_avail[:core_size])

    def _mmr_select(
        self,
        pool: list[tuple[RecommendationCandidate, str, dict[str, float], tuple[float, ...], ScoreBreakdown]],
        *,
        count: int,
        lambda_param: float,
        max_per_artist: int,
        selected_so_far: list[tuple[RecommendationCandidate, str, dict[str, float], tuple[float, ...], ScoreBreakdown]],
        artist_counts: dict[str, int],
        used_track_keys: set[str],
        score_fn: Any = None,
        prefer_new_genres: bool = False,
        seen_genres: set[str] | None = None,
    ) -> list[tuple[RecommendationCandidate, str, dict[str, float], tuple[float, ...], ScoreBreakdown]]:
        if count <= 0 or not pool:
            return []

        remaining = list(pool)
        picked: list[tuple[RecommendationCandidate, str, dict[str, float], tuple[float, ...], ScoreBreakdown]] = []
        active_genres = set(seen_genres or ())

        raw_scores = [
            float(score_fn(entry)) if score_fn is not None else entry[4].total_score
            for entry in remaining
        ]
        min_s = min(raw_scores)
        max_s = max(raw_scores)
        # Keep natural relevance scale when candidate scores are closely clustered
        # so MMR diversity penalty (1 - lambda) meaningfully diversifies near-ties.
        denom = max(max_s - min_s, 0.50)

        def _norm_rel(entry_val: float) -> float:
            return 1.0 - (max_s - entry_val) / denom

        while len(picked) < count and remaining:
            best_idx = -1
            best_mmr = -1e9
            best_tie = ("", "")

            for idx, entry in enumerate(remaining):
                cand, gid, _gw, _vec, _bd = entry
                art_key = _normalize_artist(cand.artist)
                dedup_key = f"{art_key}::{_normalize_text(cand.title)}" if cand.title else cand.track_id
                if cand.track_id in used_track_keys or dedup_key in used_track_keys:
                    continue
                if art_key and artist_counts.get(art_key, 0) >= max_per_artist:
                    continue

                raw_rel = float(score_fn(entry)) if score_fn is not None else entry[4].total_score
                rel = _norm_rel(raw_rel)

                if selected_so_far or picked:
                    all_prev = selected_so_far + picked
                    max_sim = max(self._candidate_similarity(entry, prev) for prev in all_prev)
                else:
                    max_sim = 0.0

                mmr_val = lambda_param * rel - (1.0 - lambda_param) * max_sim
                if prefer_new_genres and gid not in active_genres:
                    mmr_val += 0.18

                tie = (cand.track_id, cand.title)
                if mmr_val > best_mmr + 1e-12 or (abs(mmr_val - best_mmr) <= 1e-12 and tie < best_tie):
                    best_mmr = mmr_val
                    best_idx = idx
                    best_tie = tie

            if best_idx < 0:
                break

            chosen = remaining.pop(best_idx)
            picked.append(chosen)
            cand_c, gid_c, _, _, _ = chosen
            art_key = _normalize_artist(cand_c.artist)
            if art_key:
                artist_counts[art_key] = artist_counts.get(art_key, 0) + 1
            used_track_keys.add(cand_c.track_id)
            if cand_c.title:
                used_track_keys.add(f"{art_key}::{_normalize_text(cand_c.title)}")
            active_genres.add(gid_c)

        return picked

    def recommend(
        self,
        candidates: Sequence[RecommendationCandidate | Mapping[str, Any] | Any] | None = None,
        taste: Any = None,
        limit: int = 12,
        *,
        focus_genre_id: str | None = None,
        exclude_track_ids: Iterable[str] | None = None,
        max_per_artist: int | None = None,
        lambda_param: float | None = None,
        exploration_ratio: float | None = None,
        hifi_hardware_boost: bool | None = None,
        filter_spam: bool = True,
        suppressed_genres: Iterable[str] | None = None,
        cooccurrence_scores: Mapping[str, float] | None = None,
        cooccurrence_graph: Mapping[str, Mapping[str, float]] | None = None,
        seed: int | None = None,
        include_builtin_fallback: bool | None = None,
        include_live_charts: bool | None = None,
    ) -> list[RecommendedTrackItem]:
        """Rank and diversify recommendations using hybrid scoring + MMR + Thompson Sampling."""
        target_limit = max(0, int(limit))
        if target_limit == 0:
            return []

        with self._state_lock:
            live_snapshot = list(self._live_chart_candidates.values())
            unplayable_set = frozenset(self._unplayable_track_ids)

        extracted = _extract_taste(taste)
        eff_lambda = self.lambda_param if lambda_param is None else max(0.0, min(1.0, float(lambda_param)))
        eff_explore = self.exploration_ratio if exploration_ratio is None else max(0.0, min(0.8, float(exploration_ratio)))
        eff_hw_boost = self.hifi_hardware_boost if hifi_hardware_boost is None else bool(hifi_hardware_boost)
        eff_artist_cap = max(1, int(max_per_artist)) if max_per_artist is not None else (1 if target_limit <= 12 else 2)
        exclude_set = frozenset(str(x).strip() for x in (exclude_track_ids or ()) if str(x).strip()) | unplayable_set
        suppressed_set = frozenset(str(g) for g in (suppressed_genres or ()) if str(g))

        # Use built-in 24-genre seed pool when caller passes no candidates or requests fallback.
        use_fallback = (candidates is None) if include_builtin_fallback is None else bool(include_builtin_fallback)
        use_live = bool(live_snapshot) and (
            bool(include_live_charts)
            if include_live_charts is not None
            else (candidates is None or len(candidates) > 0 or use_fallback)
        )

        raw_pool: list[RecommendationCandidate] = []
        live_id_set: set[str] = set()
        live_pairs: set[tuple[str, str]] = set()
        if use_live:
            for lc in live_snapshot:
                raw_pool.append(lc)
                live_id_set.add(lc.track_id)
                if lc.title:
                    live_pairs.add((_normalize_artist(lc.artist), _normalize_text(lc.title)))
        if candidates is not None:
            for raw_item in candidates:
                cand = candidate_from_any(raw_item)
                if (
                    live_pairs
                    and _is_synthetic_seed_candidate(cand)
                    and (_normalize_artist(cand.artist), _normalize_text(cand.title)) in live_pairs
                ):
                    continue
                raw_pool.append(cand)
        if use_fallback:
            for seed_cand in get_builtin_24genre_seed_pool(focus_genre_id if focus_genre_id else None):
                if (
                    live_pairs
                    and (_normalize_artist(seed_cand.artist), _normalize_text(seed_cand.title)) in live_pairs
                ):
                    continue
                raw_pool.append(seed_cand)

        if not raw_pool:
            return []

        rng = random.Random(seed) if seed is not None else self._rng
        thompson_by_genre = self.sample_genre_bandits(extracted, rng=rng)

        # Deduplicate inputs by track_id and apply hard filters (disliked_tracks, exclude_track_ids, spam).
        seen_ids: set[str] = set()
        scored_entries: list[tuple[RecommendationCandidate, str, dict[str, float], tuple[float, ...], ScoreBreakdown]] = []

        for cand in raw_pool:
            if not cand.track_id:
                continue
            if cand.track_id in seen_ids:
                continue
            seen_ids.add(cand.track_id)

            if self._is_hard_excluded(cand, extracted.disliked_tracks, exclude_set):
                continue
            if filter_spam and self.is_spam_candidate(cand):
                continue

            primary_genre, genre_weights, acoustic_vec = self._resolve_features(cand)
            if focus_genre_id and primary_genre != focus_genre_id and genre_weights.get(focus_genre_id, 0.0) < 0.45:
                continue

            breakdown = self.score_candidate(
                cand,
                extracted,
                thompson_by_genre=thompson_by_genre,
                hifi_hardware_boost=eff_hw_boost,
                focus_genre_id=focus_genre_id,
                suppressed_genres=suppressed_set,
                cooccurrence_scores=cooccurrence_scores,
                cooccurrence_graph=cooccurrence_graph,
                rng=rng,
            )
            if cand.track_id in live_id_set and not breakdown.is_spam and breakdown.fatigue_penalty < 0.80:
                has_http_cover = cand.cover_url.startswith(("http://", "https://"))
                live_lift = 0.22 if has_http_cover else 0.12
                breakdown = ScoreBreakdown(
                    total_score=round(breakdown.total_score + live_lift, 6),
                    taste_cosine=breakdown.taste_cosine,
                    artist_affinity=breakdown.artist_affinity,
                    cooccur_score=breakdown.cooccur_score,
                    hifi_purity_bonus=breakdown.hifi_purity_bonus,
                    hifi_base_bonus=breakdown.hifi_base_bonus,
                    hardware_stage_bonus=breakdown.hardware_stage_bonus,
                    thompson_sample=breakdown.thompson_sample,
                    fatigue_penalty=breakdown.fatigue_penalty,
                    spam_penalty=breakdown.spam_penalty,
                    is_spam=breakdown.is_spam,
                    genre_id=breakdown.genre_id,
                    genre_label=breakdown.genre_label,
                    quality_badge=breakdown.quality_badge,
                )
            scored_entries.append((cand, primary_genre, genre_weights, acoustic_vec, breakdown))

        if not scored_entries:
            return []

        # Deterministic pre-sort by total_score desc, track_id asc for tie stability.
        scored_entries.sort(key=lambda e: (-e[4].total_score, e[0].track_id))

        artist_counts: dict[str, int] = {}
        used_track_keys: set[str] = set()

        # Focus-genre radio mode: pure focused MMR ranking with zero off-genre exploration.
        if focus_genre_id:
            chosen = self._mmr_select(
                scored_entries,
                count=target_limit,
                lambda_param=eff_lambda,
                max_per_artist=eff_artist_cap,
                selected_so_far=[],
                artist_counts=artist_counts,
                used_track_keys=used_track_keys,
            )
            return [
                RecommendedTrackItem(
                    candidate=cand,
                    score=bd.total_score,
                    genre_id=bd.genre_id,
                    genre_label=bd.genre_label,
                    reason_tag=self.build_reason_tag(
                        bd,
                        is_exploration=False,
                        focus_genre_id=focus_genre_id,
                        hifi_hardware_boost=eff_hw_boost,
                    ),
                    quality_badge=bd.quality_badge,
                    is_exploration=False,
                )
                for cand, _gid, _gw, _vec, bd in chosen
            ]

        # Standard hybrid "猜你喜欢" mode: ~75% core exploitation + ~25% cross-genre exploration.
        # Keep severely fatigued entries (disliked artists >= 1.25, fast-skip suppressed genres >= 0.85)
        # out of primary buckets so they only appear if literally no clean candidates remain.
        clean_entries = [e for e in scored_entries if e[4].fatigue_penalty < 0.80]
        primary_entries = clean_entries if clean_entries else scored_entries

        available_genres = {entry[1] for entry in primary_entries}
        if eff_explore > 0.0 and target_limit >= 2 and len(available_genres) > 1:
            core_genres = self._identify_core_genres(extracted, thompson_by_genre, available_genres)
            core_pool = [e for e in primary_entries if e[1] in core_genres]
            explore_pool = [e for e in primary_entries if e[1] not in core_genres]
            if explore_pool:
                explore_target = int(round(target_limit * eff_explore))
                if target_limit >= 4:
                    explore_target = max(1, explore_target)
                explore_target = min(explore_target, len(explore_pool), max(1, target_limit - 1))
            else:
                explore_target = 0
                core_pool = list(primary_entries)
        else:
            core_pool = list(primary_entries)
            explore_pool = []
            explore_target = 0

        core_target = target_limit - explore_target

        # Step 1: Select core taste tracks via MMR, ensuring live chart tracks blend naturally
        # alongside 24-genre seeds whenever live chart candidates were ingested.
        core_chosen: list[tuple[RecommendationCandidate, str, dict[str, float], tuple[float, ...], ScoreBreakdown]] = []
        if live_id_set and core_target > 0:
            live_in_core = [e for e in core_pool if e[0].track_id in live_id_set]
            live_pool_for_core = live_in_core if live_in_core else (
                [e for e in primary_entries if e[0].track_id in live_id_set] if extracted.cold_start else []
            )
            if live_pool_for_core:
                has_non_live = any(e[0].track_id not in live_id_set for e in core_pool)
                if has_non_live and core_target >= 2:
                    live_quota = min(len(live_pool_for_core), max(1, core_target // 2))
                else:
                    live_quota = min(len(live_pool_for_core), core_target)
                live_picked = self._mmr_select(
                    live_pool_for_core,
                    count=live_quota,
                    lambda_param=eff_lambda,
                    max_per_artist=eff_artist_cap,
                    selected_so_far=[],
                    artist_counts=artist_counts,
                    used_track_keys=used_track_keys,
                )
                core_chosen.extend(live_picked)

        remaining_core = core_target - len(core_chosen)
        if remaining_core > 0:
            more_core = self._mmr_select(
                core_pool,
                count=remaining_core,
                lambda_param=eff_lambda,
                max_per_artist=eff_artist_cap,
                selected_so_far=core_chosen,
                artist_counts=artist_counts,
                used_track_keys=used_track_keys,
            )
            core_chosen.extend(more_core)

        # Step 2: Select cross-genre exploration tracks via Thompson-weighted MMR.
        def _explore_score(entry: tuple[Any, str, dict[str, float], tuple[float, ...], ScoreBreakdown]) -> float:
            cand_e = entry[0]
            bd = entry[4]
            live_bonus = 0.28 if (cand_e.track_id in live_id_set and not bd.is_spam) else 0.0
            return (
                0.50 * bd.thompson_sample
                + 0.30 * bd.hifi_purity_bonus
                + 0.20 * bd.taste_cosine
                + live_bonus
                - bd.fatigue_penalty
                - bd.spam_penalty
            )

        explore_chosen = self._mmr_select(
            explore_pool,
            count=explore_target,
            lambda_param=min(eff_lambda, 0.70),
            max_per_artist=eff_artist_cap,
            selected_so_far=core_chosen,
            artist_counts=artist_counts,
            used_track_keys=used_track_keys,
            score_fn=_explore_score,
            prefer_new_genres=True,
            seen_genres={e[1] for e in core_chosen},
        )

        # Step 3: If either bucket was constrained (e.g. small candidate pool), top up cleanly.
        # Prefer non-fatigued entries first; keep emergency fatigued fallback separate at the very tail.
        deficit = target_limit - (len(core_chosen) + len(explore_chosen))
        if deficit > 0:
            topup_clean = self._mmr_select(
                primary_entries,
                count=deficit,
                lambda_param=eff_lambda,
                max_per_artist=eff_artist_cap,
                selected_so_far=core_chosen + explore_chosen,
                artist_counts=artist_counts,
                used_track_keys=used_track_keys,
            )
            core_chosen.extend(topup_clean)
            deficit = target_limit - (len(core_chosen) + len(explore_chosen))
        tail_fallback: list[tuple[RecommendationCandidate, str, dict[str, float], tuple[float, ...], ScoreBreakdown]] = []
        if deficit > 0 and primary_entries is not scored_entries:
            tail_fallback = self._mmr_select(
                scored_entries,
                count=deficit,
                lambda_param=eff_lambda,
                max_per_artist=eff_artist_cap,
                selected_so_far=core_chosen + explore_chosen,
                artist_counts=artist_counts,
                used_track_keys=used_track_keys,
            )

        # Step 4: Interleave exploration items naturally (every ~4th slot after top core anchors),
        # keeping any emergency fatigued fallback items strictly at the tail.
        core_items = [
            RecommendedTrackItem(
                candidate=cand,
                score=bd.total_score,
                genre_id=bd.genre_id,
                genre_label=bd.genre_label,
                reason_tag=self.build_reason_tag(
                    bd,
                    is_exploration=False,
                    focus_genre_id=None,
                    hifi_hardware_boost=eff_hw_boost,
                ),
                quality_badge=bd.quality_badge,
                is_exploration=False,
            )
            for cand, _gid, _gw, _vec, bd in core_chosen
        ]
        explore_items = [
            RecommendedTrackItem(
                candidate=cand,
                score=bd.total_score,
                genre_id=bd.genre_id,
                genre_label=bd.genre_label,
                reason_tag=self.build_reason_tag(
                    bd,
                    is_exploration=True,
                    focus_genre_id=None,
                    hifi_hardware_boost=eff_hw_boost,
                ),
                quality_badge=bd.quality_badge,
                is_exploration=True,
            )
            for cand, _gid, _gw, _vec, bd in explore_chosen
        ]
        tail_items = [
            RecommendedTrackItem(
                candidate=cand,
                score=bd.total_score,
                genre_id=bd.genre_id,
                genre_label=bd.genre_label,
                reason_tag=self.build_reason_tag(
                    bd,
                    is_exploration=False,
                    focus_genre_id=None,
                    hifi_hardware_boost=eff_hw_boost,
                ),
                quality_badge=bd.quality_badge,
                is_exploration=False,
            )
            for cand, _gid, _gw, _vec, bd in tail_fallback
        ]

        return _interleave_core_and_exploration(core_items, explore_items) + tail_items

    def recommend_for_you(
        self,
        candidates: Sequence[RecommendationCandidate | Mapping[str, Any] | Any] | None = None,
        taste: Any = None,
        limit: int = 12,
        *,
        focus_genre_id: str | None = None,
        exclude_track_ids: Iterable[str] | None = None,
        max_per_artist: int | None = None,
        lambda_param: float | None = None,
        exploration_ratio: float | None = None,
        hifi_hardware_boost: bool | None = None,
        filter_spam: bool = True,
        suppressed_genres: Iterable[str] | None = None,
        cooccurrence_scores: Mapping[str, float] | None = None,
        cooccurrence_graph: Mapping[str, Mapping[str, float]] | None = None,
        seed: int | None = None,
        include_builtin_fallback: bool | None = None,
        include_live_charts: bool | None = None,
    ) -> list[RecommendedTrackItem]:
        """Recommend personalized '猜你喜欢' tracks blending live charts with 24-genre seeds."""
        return self.recommend(
            candidates,
            taste=taste,
            limit=limit,
            focus_genre_id=focus_genre_id,
            exclude_track_ids=exclude_track_ids,
            max_per_artist=max_per_artist,
            lambda_param=lambda_param,
            exploration_ratio=exploration_ratio,
            hifi_hardware_boost=hifi_hardware_boost,
            filter_spam=filter_spam,
            suppressed_genres=suppressed_genres,
            cooccurrence_scores=cooccurrence_scores,
            cooccurrence_graph=cooccurrence_graph,
            seed=seed,
            include_builtin_fallback=include_builtin_fallback,
            include_live_charts=include_live_charts,
        )


# Public aliases for cross-module ergonomics.
MusicRecommender = MusicSmartRecommender
CandidateTrack = RecommendationCandidate


def mark_track_unplayable(recommender: MusicSmartRecommender, track_id: str) -> None:
    """Module helper forwarding an unplayable track_id into ``recommender``."""
    if recommender is not None and hasattr(recommender, "mark_track_unplayable"):
        recommender.mark_track_unplayable(track_id)


def _blend_acoustic_centroids(weights: Mapping[str, float], fallback_gid: str) -> tuple[float, ...]:
    total = 0.0
    acc = [0.0] * 8
    for gid, w in weights.items():
        if w <= 0.0:
            continue
        vec = _genre_meta(gid)["acoustic_centroid"]
        for i in range(8):
            acc[i] += float(vec[i]) * float(w)
        total += float(w)
    if total <= 1e-9:
        return tuple(float(v) for v in _genre_meta(fallback_gid)["acoustic_centroid"])
    return tuple(round(v / total, 4) for v in acc)


def _interleave_core_and_exploration(
    core: list[RecommendedTrackItem],
    explore: list[RecommendedTrackItem],
) -> list[RecommendedTrackItem]:
    if not explore:
        return list(core)
    if not core:
        return list(explore)
    result: list[RecommendedTrackItem] = []
    c_idx = 0
    e_idx = 0
    # Place 3 core picks then 1 exploration pick while both remain.
    while c_idx < len(core) or e_idx < len(explore):
        for _ in range(3):
            if c_idx < len(core):
                result.append(core[c_idx])
                c_idx += 1
        if e_idx < len(explore):
            result.append(explore[e_idx])
            e_idx += 1
    return result


# ---------------------------------------------------------------------------
# Built-in 24-Genre Curated Audiophile Offline Seed Pool (4 tracks x 24 = 96)
# ---------------------------------------------------------------------------

_CURATED_24_GENRE_SEEDS: tuple[tuple[str, str, str, str, str, int, str], ...] = (
    # (genre_id, title, artist, album, source, duration_s, quality_hint)
    # 1. cpop
    ("cpop", "晴天", "周杰伦", "叶惠美", "qq", 269, "FLAC"),
    ("cpop", "大鱼", "周深", "大鱼海棠原声带", "wy", 313, "Hi-Res 24/96"),
    ("cpop", "江南", "林俊杰", "第二天堂", "qq", 267, "FLAC"),
    ("cpop", "红豆", "王菲", "唱游", "wy", 259, "Hi-Res 24/96"),
    # 2. cantopop
    ("cantopop", "富士山下", "陈奕迅", "What's Going On...?", "qq", 259, "Hi-Res 24/96"),
    ("cantopop", "吻别", "张学友", "吻别", "qq", 306, "Master 24/192"),
    ("cantopop", "至少还有你", "林忆莲", "林忆莲's", "wy", 274, "FLAC"),
    ("cantopop", "海阔天空", "Beyond", "乐与怒", "qq", 326, "Hi-Res 24/96"),
    # 3. western_pop
    ("western_pop", "Blinding Lights", "The Weeknd", "After Hours", "qq", 200, "Hi-Res 24/96"),
    ("western_pop", "Rolling in the Deep", "Adele", "21", "wy", 228, "FLAC"),
    ("western_pop", "Cruel Summer", "Taylor Swift", "Lover", "qq", 178, "Hi-Res 24/96"),
    ("western_pop", "Birds of a Feather", "Billie Eilish", "Hit Me Hard and Soft", "wy", 210, "Master 24/192"),
    # 4. jpop
    ("jpop", "First Love", "宇多田光", "First Love", "qq", 258, "Master 24/192"),
    ("jpop", "Lemon", "米津玄师", "STRAY SHEEP", "wy", 255, "Hi-Res 24/96"),
    ("jpop", "夜に駆ける", "YOASOBI", "THE BOOK", "qq", 261, "Hi-Res 24/96"),
    ("jpop", "マリーゴールド", "Aimyon", "瞬间第六感", "wy", 308, "FLAC"),
    # 5. kpop
    ("kpop", "Through the Night", "IU", "Palette", "qq", 253, "FLAC"),
    ("kpop", "Ditto", "NewJeans", "OMG", "wy", 185, "Hi-Res 24/96"),
    ("kpop", "Fine", "Taeyeon", "My Voice", "qq", 209, "FLAC"),
    ("kpop", "Spring Day", "BTS", "You Never Walk Alone", "wy", 274, "FLAC"),
    # 6. indie
    ("indie", "杀死那个石家庄人", "万能青年旅店", "万能青年旅店", "wy", 344, "FLAC"),
    ("indie", "大风吹", "草东没有派对", "丑奴儿", "wy", 236, "FLAC"),
    ("indie", "My Jinji", "落日飞车", "Jinji Kikko", "qq", 401, "Hi-Res 24/96"),
    ("indie", "Weird Fishes / Arpeggi", "Radiohead", "In Rainbows", "wy", 318, "Hi-Res 24/96"),
    # 7. classical
    ("classical", "Symphony No. 9 in D Minor", "Herbert von Karajan", "Beethoven: 9 Symphonies", "wy", 684, "Master 24/192"),
    ("classical", "Mahler Symphony No. 5: Adagietto", "Berliner Philharmoniker", "Mahler: Symphony No. 5", "wy", 592, "DSD128"),
    ("classical", "Symphony No. 7 in A Major", "Carlos Kleiber", "Beethoven: Symphonies 5 & 7", "wy", 514, "Master 24/192"),
    ("classical", "The Four Seasons: Winter (Largo)", "Anne-Sophie Mutter", "Vivaldi: The Four Seasons", "qq", 142, "Hi-Res 24/96"),
    # 8. jazz_blues
    ("jazz_blues", "So What", "Miles Davis", "Kind of Blue", "wy", 562, "DSD128"),
    ("jazz_blues", "Waltz for Debby", "Bill Evans Trio", "Waltz for Debby", "wy", 418, "Master 24/192"),
    ("jazz_blues", "Come Away with Me", "Norah Jones", "Come Away with Me", "qq", 198, "DSD64"),
    ("jazz_blues", "The Look of Love", "Diana Krall", "The Look of Love", "wy", 281, "Master 24/192"),
    # 9. audiophile_vocal
    ("audiophile_vocal", "渡口", "蔡琴", "民歌蔡琴", "qq", 209, "DSD128"),
    ("audiophile_vocal", "船歌", "赵鹏", "人声低音炮 Vol.1", "qq", 268, "Master 24/192"),
    ("audiophile_vocal", "一水隔天涯", "陈洁丽", "醉花荫", "wy", 244, "Hi-Res 24/96"),
    ("audiophile_vocal", "Fields of Gold", "Eva Cassidy", "Live at Blues Alley", "wy", 282, "Master 24/192"),
    # 10. new_age_ambient
    ("new_age_ambient", "Merry Christmas Mr. Lawrence", "坂本龙一", "Playing the Piano", "qq", 296, "Master 24/192"),
    ("new_age_ambient", "On the Nature of Daylight", "Max Richter", "The Blue Notebooks", "wy", 371, "Hi-Res 24/96"),
    ("new_age_ambient", "An Ending (Ascent)", "Brian Eno", "Apollo", "wy", 264, "Hi-Res 24/96"),
    ("new_age_ambient", "Says", "Nils Frahm", "Spaces", "wy", 498, "Master 24/192"),
    # 11. chamber_solo
    ("chamber_solo", "Bach Cello Suite No. 1: Prelude", "Yo-Yo Ma", "Six Evolutions", "wy", 158, "Master 24/192"),
    ("chamber_solo", "Chopin Piano Concerto No. 1: Romanze", "Martha Argerich", "Chopin: Piano Concertos", "wy", 542, "DSD128"),
    ("chamber_solo", "Rachmaninoff: Prelude in G Minor", "王羽佳", "The Berlin Recital", "qq", 234, "Master 24/192"),
    ("chamber_solo", "Bach Partita No. 2: Chaconne", "Hilary Hahn", "Hilary Hahn Plays Bach", "wy", 872, "Hi-Res 24/96"),
    # 12. live_soundboard
    ("live_soundboard", "Hotel California (Live 1994)", "Eagles", "Hell Freezes Over", "qq", 432, "Master 24/192"),
    ("live_soundboard", "Tears in Heaven (Unplugged)", "Eric Clapton", "Unplugged", "wy", 276, "Hi-Res 24/96"),
    ("live_soundboard", "Scarlet Begonias (Live)", "Grateful Dead", "Cornell 5/8/77", "wy", 548, "Master 24/192"),
    ("live_soundboard", "The Man Who Sold the World (Unplugged)", "Nirvana", "MTV Unplugged in New York", "wy", 261, "Hi-Res 24/96"),
    # 13. rock_metal
    ("rock_metal", "Time", "Pink Floyd", "The Dark Side of the Moon", "wy", 413, "DSD128"),
    ("rock_metal", "蓝莲花", "许巍", "时光·漫步", "qq", 271, "FLAC"),
    ("rock_metal", "Bohemian Rhapsody", "Queen", "A Night at the Opera", "qq", 355, "Master 24/192"),
    ("rock_metal", "Stairway to Heaven", "Led Zeppelin", "Led Zeppelin IV", "wy", 482, "Hi-Res 24/96"),
    # 14. folk_acoustic
    ("folk_acoustic", "奇妙能力歌", "陈粒", "如也", "wy", 253, "FLAC"),
    ("folk_acoustic", "贝加尔湖畔", "李健", "依然", "qq", 244, "Hi-Res 24/96"),
    ("folk_acoustic", "成都", "赵雷", "无法长大", "wy", 328, "FLAC"),
    ("folk_acoustic", "The Blower's Daughter", "Damien Rice", "O", "qq", 284, "Hi-Res 24/96"),
    # 15. rnb_soul
    ("rnb_soul", "爱爱爱", "方大同", "爱爱爱", "qq", 213, "Hi-Res 24/96"),
    ("rnb_soul", "普通朋友", "陶喆", "I'm OK", "qq", 255, "FLAC"),
    ("rnb_soul", "Pink + White", "Frank Ocean", "Blonde", "wy", 184, "Hi-Res 24/96"),
    ("rnb_soul", "If I Ain't Got You", "Alicia Keys", "The Diary of Alicia Keys", "qq", 228, "Hi-Res 24/96"),
    # 16. hiphop
    ("hiphop", "Feather", "Nujabes", "Modal Soul", "wy", 175, "FLAC"),
    ("hiphop", "Alright", "Kendrick Lamar", "To Pimp a Butterfly", "qq", 219, "Hi-Res 24/96"),
    ("hiphop", "Lose Yourself", "Eminem", "8 Mile Soundtrack", "qq", 326, "FLAC"),
    ("hiphop", "Love Yourz", "J. Cole", "2014 Forest Hills Drive", "wy", 211, "FLAC"),
    # 17. edm_synthwave
    ("edm_synthwave", "火花", "LAWA", "火花", "qq", 214, "Hi-Res 24/96"),
    ("edm_synthwave", "Giorgio by Moroder", "Daft Punk", "Random Access Memories", "qq", 544, "Master 24/192"),
    ("edm_synthwave", "Nightcall", "Kavinsky", "OutRun", "wy", 258, "Hi-Res 24/96"),
    ("edm_synthwave", "Sunset", "The Midnight", "Endless Summer", "wy", 276, "FLAC"),
    # 18. city_pop_funk
    ("city_pop_funk", "Plastic Love", "竹内玛莉亚", "Variety", "qq", 293, "Master 24/192"),
    ("city_pop_funk", "Ride on Time", "山下达郎", "Ride on Time", "wy", 355, "Hi-Res 24/96"),
    ("city_pop_funk", "Stay with Me", "松原美纪", "Pocket Park", "qq", 312, "Hi-Res 24/96"),
    ("city_pop_funk", "After 5 Clash", "角松敏生", "After 5 Clash", "wy", 316, "FLAC"),
    # 19. guofeng_folk
    ("guofeng_folk", "春江花月夜", "赵聪", "聆听中国", "kw", 386, "DSD128"),
    ("guofeng_folk", "琵琶语", "林海", "琵琶相", "qq", 292, "Master 24/192"),
    ("guofeng_folk", "奇迹", "女子十二乐坊", "奇迹", "wy", 241, "Hi-Res 24/96"),
    ("guofeng_folk", "高山流水", "吴蛮", "古琴与琵琶对话", "kw", 348, "Master 24/192"),
    # 20. gufeng_opera
    ("gufeng_opera", "清明上河图", "李玉刚", "新贵妃醉酒", "qq", 238, "FLAC"),
    ("gufeng_opera", "锦鲤抄", "银临", "腐草为萤", "wy", 242, "Hi-Res 24/96"),
    ("gufeng_opera", "倾尽天下", "河图", "风起天阑", "wy", 281, "FLAC"),
    ("gufeng_opera", "吹梦到西洲", "黄诗扶", "人间不值得", "qq", 318, "Hi-Res 24/96"),
    # 21. ost_score
    ("ost_score", "Time", "Hans Zimmer", "Inception OST", "qq", 275, "Master 24/192"),
    ("ost_score", "Summer", "久石让", "菊次郎的夏天原声带", "qq", 386, "Master 24/192"),
    ("ost_score", "Playing Love", "Ennio Morricone", "The Legend of 1900 OST", "wy", 271, "Hi-Res 24/96"),
    ("ost_score", "Can You Hear the Music", "Ludwig Goransson", "Oppenheimer OST", "wy", 110, "Master 24/192"),
    # 22. acg_anime
    ("acg_anime", "aLIEz", "泽野弘之", "Aldnoah.Zero OST", "wy", 268, "Hi-Res 24/96"),
    ("acg_anime", "红莲华", "LiSA", "LEO-NiNE", "qq", 238, "Hi-Res 24/96"),
    ("acg_anime", "Sparkle", "RADWIMPS", "你的名字。原声带", "qq", 537, "Hi-Res 24/96"),
    ("acg_anime", "六等星の夜", "Aimer", "Sleepless Nights", "wy", 336, "FLAC"),
    # 23. game_ost
    ("game_ost", "云宫迅音", "翟锦彦", "黑神话：悟空原声集", "kw", 248, "Master 24/192"),
    ("game_ost", "Weight of the World", "Keiichi Okabe", "NieR:Automata OST", "wy", 344, "Hi-Res 24/96"),
    ("game_ost", "璃月 Liyue", "陈致逸", "皎月云间之梦", "qq", 275, "Master 24/192"),
    ("game_ost", "Dragonborn", "Jeremy Soule", "The Elder Scrolls V: Skyrim OST", "wy", 236, "Hi-Res 24/96"),
    # 24. podcast
    ("podcast", "HiFi 声学漫谈：开放式大耳与胆机搭配", "声动早咖啡", "音频科技专栏", "wy", 1320, "320k"),
    ("podcast", "录音室的秘密：模拟母带与高解析数字流", "忽左忽右", "声音人文志", "wy", 1680, "320k"),
    ("podcast", "深夜唱片店：黑胶黄金年代的记忆", "故事FM", "城市声音档案", "qq", 1490, "320k"),
    ("podcast", "电影配乐如何重塑银幕情绪", "黑水公园", "配乐赏析特辑", "qq", 1560, "320k"),
)


def get_builtin_24genre_seed_pool(genre_id: str | None = None) -> list[RecommendationCandidate]:
    """Return a rich offline curated seed pool covering all 24 music genres."""
    result: list[RecommendationCandidate] = []
    per_genre_idx: dict[str, int] = {}
    for gid, title, artist, album, source, duration_s, quality_hint in _CURATED_24_GENRE_SEEDS:
        if genre_id and gid != genre_id:
            continue
        idx = per_genre_idx.get(gid, 0) + 1
        per_genre_idx[gid] = idx
        centroid = _genre_meta(gid)["acoustic_centroid"]
        result.append(
            RecommendationCandidate(
                track_id=f"seed:{gid}:{idx:02d}",
                title=title,
                artist=artist,
                album=album,
                source=source,
                rid=f"seed_{gid}_{idx:02d}",
                cover_url="",
                duration_s=duration_s,
                quality_hint=quality_hint,
                genre_id=gid,
                genre_weights={gid: 1.0},
                acoustic_vector=centroid,
                source_obj=None,
            )
        )
    return result


__all__ = [
    "ACOUSTIC_DIM_NAMES",
    "ALL_24_GENRE_IDS",
    "CandidateTrack",
    "RecommendationCandidate",
    "RecommendedTrackItem",
    "ScoringWeights",
    "ScoreBreakdown",
    "MusicRecommender",
    "MusicSmartRecommender",
    "candidate_from_any",
    "classify_hifi_tier",
    "compute_hifi_purity_bonus",
    "cosine_similarity_dicts",
    "cosine_similarity_vectors",
    "get_builtin_24genre_seed_pool",
    "is_spam_track",
    "mark_track_unplayable",
]
