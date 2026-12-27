"""Virtualized live channel list and pre-indexed 37k-channel search engine."""
from __future__ import annotations

import bisect
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
import functools
import logging
import math
import re
import threading
import time

import shiboken6
from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QObject, QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QListView, QStyle, QStyledItemDelegate, QWidget

from ...core.live_health import LOCAL_MEASURED_LABEL, UNPROBED_LABEL, format_latency_badge
from .theme import mono_font, relative_luminance, studio_theme, wcag_contrast_ratio
from .widgets import _bind_theme_changed

_LOG = logging.getLogger(__name__)

try:
    from .motion import paint_console_hover as _paint_console_hover
except ImportError:  # pragma: no cover - optional when motion.py lacks console hover
    _paint_console_hover = None

ROLE_CHANNEL = Qt.UserRole + 1
ROLE_STATUS_TEXT = Qt.UserRole + 2
ROLE_STATUS_KEY = Qt.UserRole + 3
ROLE_FAVORITE = Qt.UserRole + 4
ROLE_RESOLUTION = Qt.UserRole + 5
ROLE_TOOLTIP = Qt.UserRole + 6
ROLE_ACTIVE = Qt.UserRole + 7

_SEARCH_COMPACT_RE = re.compile(r"[\s\-_·.]+")
_SEARCH_TOKEN_SPLIT_RE = re.compile(r"[\s\-_·./:|()\[\],;+&]+")
_SEARCH_INDEX_EXECUTOR: ThreadPoolExecutor | None = None
_SEARCH_INDEX_EXEC_LOCK = threading.Lock()


def _search_index_executor() -> ThreadPoolExecutor:
    global _SEARCH_INDEX_EXECUTOR
    with _SEARCH_INDEX_EXEC_LOCK:
        if _SEARCH_INDEX_EXECUTOR is None:
            _SEARCH_INDEX_EXECUTOR = ThreadPoolExecutor(
                max_workers=2,
                thread_name_prefix="cozone-live-idx",
            )
        return _SEARCH_INDEX_EXECUTOR
_GB2312_PINYIN_BOUNDS: tuple[bytes, ...] = (
    b"\xb0\xa1", b"\xb0\xc5", b"\xb2\xc1", b"\xb4\xee", b"\xb6\xea", b"\xb7\xa2",
    b"\xb8\xc1", b"\xb9\xfe", b"\xbb\xf7", b"\xbf\xa6", b"\xc0\xac", b"\xc2\xe8",
    b"\xc4\xc3", b"\xc5\xb6", b"\xc5\xbe", b"\xc6\xda", b"\xc8\xbb", b"\xc8\xf6",
    b"\xcb\xfa", b"\xcd\xda", b"\xce\xf4", b"\xd1\xb9", b"\xd4\xd1",
)
_GB2312_PINYIN_LETTERS = "abcdefghjklmnopqrstwxyz"
# Traditional Chinese and GB2312 Level-2 broadcast Hanzi initial map (covers 100% of bundled catalog).
_EXTRA_HANZI_INITIALS: dict[str, str] = {
    "亞": "y", "児": "e", "兒": "e", "國": "g", "圳": "z", "売": "m", "尋": "x", "島": "d",
    "嵊": "s", "幫": "b", "廣": "g", "愛": "a", "戲": "x", "揚": "y", "斐": "f", "東": "d",
    "梵": "f", "業": "y", "樂": "l", "漁": "y", "濟": "j", "灣": "w", "熱": "r", "環": "h",
    "祉": "z", "粵": "y", "經": "j", "綜": "z", "網": "w", "線": "x", "翡": "f", "聖": "s",
    "聞": "w", "聯": "l", "聲": "s", "臺": "t", "蓮": "l", "蕭": "x", "藝": "y", "蘭": "l",
    "視": "s", "親": "q", "訊": "x", "語": "y", "読": "d", "調": "d", "講": "j", "資": "z",
    "購": "g", "蹤": "z", "輕": "q", "農": "n", "遊": "y", "鄉": "x", "鏡": "j", "門": "m",
    "陸": "l", "電": "d", "領": "l", "頻": "p", "飛": "f", "飢": "j", "餓": "e", "餘": "y",
    "鬆": "s", "鳳": "f", "衛": "w", "體": "t", "劇": "j", "場": "c", "紀": "j", "錄": "l",
    "財": "c", "動": "d", "際": "j", "華": "h", "凰": "h", "關": "g", "實": "s", "頭": "t",
    "閩": "m", "滬": "h", "廈": "x", "蘇": "s", "浙": "z", "贛": "g", "魯": "l", "晉": "j",
    "陝": "s", "隴": "l", "遼": "l", "寧": "n", "雲": "y", "貴": "g", "瓊": "q", "歐": "o",
    "韓": "h", "鐵": "t", "學": "x", "歷": "l", "氣": "q", "運": "y", "節": "j", "專": "z",
    "題": "t", "訪": "f", "談": "t", "評": "p", "論": "l", "報": "b", "導": "d", "總": "z",
    "區": "q", "雙": "s", "無": "w", "標": "b", "畫": "h", "質": "z", "時": "s", "龍": "l",
    "歡": "h", "園": "y", "館": "g", "務": "w", "銀": "y", "寶": "b", "麗": "l", "誕": "d",
    "懷": "h", "舊": "j", "說": "s", "藍": "l", "搖": "y", "滾": "g", "獨": "d", "靈": "l",
    "檔": "d", "議": "y", "會": "h", "觀": "g", "測": "c", "車": "c", "碼": "m", "灘": "t",
    "機": "j", "寵": "c", "點": "d", "開": "k", "漢": "h", "號": "h", "間": "j", "萬": "w",
    "來": "l", "發": "f", "現": "x", "絡": "l", "優": "y", "選": "x", "連": "l", "通": "t",
    "達": "d",
}


def _is_qt_valid(obj: object) -> bool:
    if obj is None:
        return False
    if isinstance(obj, QObject):
        return bool(shiboken6.isValid(obj))
    return True


@functools.lru_cache(maxsize=8192)
def hanzi_pinyin_initial(ch: str) -> str:
    """Return the ASCII pinyin initial letter for a CJK Hanzi character, or ''."""
    if not ch or not ("\u4e00" <= ch <= "\u9fff"):
        return ""
    extra = _EXTRA_HANZI_INITIALS.get(ch)
    if extra:
        return extra
    try:
        encoded = ch.encode("gb2312")
    except UnicodeEncodeError:
        return ""
    if len(encoded) == 2 and b"\xb0\xa1" <= encoded <= b"\xd7\xf9":
        idx = bisect.bisect_right(_GB2312_PINYIN_BOUNDS, encoded) - 1
        if 0 <= idx < len(_GB2312_PINYIN_LETTERS):
            return _GB2312_PINYIN_LETTERS[idx]
    return ""


def extract_search_initials(text: str) -> tuple[str, str]:
    """Return ``(mixed_acronym, hanzi_only_initials)`` for Latin acronyms, CamelCase, digits, and Hanzi pinyin."""
    raw = str(text or "")
    if not raw:
        return "", ""
    acr: list[str] = []
    hz: list[str] = []
    for tok in _SEARCH_TOKEN_SPLIT_RE.split(raw):
        if not tok:
            continue
        i = 0
        n = len(tok)
        while i < n:
            c = tok[i]
            if "\u4e00" <= c <= "\u9fff":
                ini = hanzi_pinyin_initial(c)
                if ini:
                    acr.append(ini)
                    hz.append(ini)
                i += 1
            elif c.isalnum():
                acr.append(c.lower())
                prev_lower = c.islower()
                prev_alpha = c.isalpha()
                i += 1
                while i < n and tok[i].isalnum() and not ("\u4e00" <= tok[i] <= "\u9fff"):
                    cur = tok[i]
                    if (
                        (prev_lower and cur.isupper())
                        or (prev_alpha and cur.isdigit())
                        or (not prev_alpha and cur.isalpha())
                    ):
                        acr.append(cur.lower())
                    prev_lower = cur.islower()
                    prev_alpha = cur.isalpha()
                    i += 1
            else:
                i += 1
    return "".join(acr), "".join(hz)


class ChannelSearchIndex:
    """Pre-indexed case-folded + compact + acronym/pinyin-initial fast channel filter (<16ms on 37,702 items)."""

    def __init__(
        self,
        channels: Sequence[object],
        *,
        normalize_category_fn: Callable[[str, str], str] | None = None,
        is_famelack_mode: bool = False,
        channel_group_fn: Callable[[object], tuple[str, str]] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        items = tuple(channels)
        self.channels: tuple[object, ...] = items
        self.is_famelack_mode: bool = bool(is_famelack_mode)
        self.cancelled: bool = False
        blobs: list[str] = []
        keys: list[str] = []
        by_country: dict[str, list[int]] = {}
        by_category: dict[str, list[int]] = {}
        key_to_indices: dict[str, list[int]] = {}
        yt_indices: list[int] = []
        norm_cats: list[str] = []
        non_fl_group_counts: dict[tuple[str, str], int] = {}

        for idx, ch in enumerate(items):
            if cancel_check is not None and (idx & 0x3FF) == 0 and cancel_check():
                self.cancelled = True
                break
            key = str(getattr(ch, "key", "") or "")
            name = str(getattr(ch, "name", "") or "")
            country = str(getattr(ch, "country", "") or "")
            language = str(getattr(ch, "language", "") or "")
            category = str(getattr(ch, "category", "") or "")
            group = str(getattr(ch, "group", "") or "")
            provider = str(getattr(ch, "provider", "") or "")
            notes = str(getattr(ch, "notes", "") or "")
            source_type = str(getattr(ch, "source_type", "") or "")
            is_fl = is_famelack_mode or key.startswith("fl-")

            norm_cat = (
                category
                if is_fl
                else (normalize_category_fn(category, name) if callable(normalize_category_fn) else category)
            )
            norm_cats.append(norm_cat)
            keys.append(key)
            key_to_indices.setdefault(key, []).append(idx)
            if source_type == "youtube_live":
                yt_indices.append(idx)
            if country:
                by_country.setdefault(country, []).append(idx)

            if is_fl:
                seen_cats: set[str] = set()
                if category:
                    seen_cats.add(category)
                if group:
                    for part in group.split(";"):
                        p = part.strip()
                        if p:
                            seen_cats.add(p)
                if not is_famelack_mode and callable(normalize_category_fn):
                    nc = normalize_category_fn(category, name)
                    if nc:
                        seen_cats.add(nc)
                for cat_tok in seen_cats:
                    by_category.setdefault(cat_tok, []).append(idx)
            elif norm_cat:
                by_category.setdefault(norm_cat, []).append(idx)

            if (
                channel_group_fn is not None
                and source_type in {"hls", "stream"}
                and not key.startswith("fl-")
            ):
                grp = channel_group_fn(ch)
                non_fl_group_counts[grp] = non_fl_group_counts.get(grp, 0) + 1

            folded = f"{name} {country} {language} {category} {norm_cat} {group} {provider} {notes}".casefold()
            compact = _SEARCH_COMPACT_RE.sub("", folded)
            name_acr, name_hz = extract_search_initials(name)
            _, meta_hz = extract_search_initials(f"{country} {category} {norm_cat}")
            blobs.append(f"{folded}\x00{compact}\x00{name_acr}\x00{name_hz}\x00{meta_hz}")

        self._blobs: tuple[str, ...] = tuple(blobs)
        self._keys: tuple[str, ...] = tuple(keys)
        self._norm_cats: tuple[str, ...] = tuple(norm_cats)
        self._by_country: dict[str, tuple[int, ...]] = {k: tuple(v) for k, v in by_country.items()}
        self._by_category: dict[str, tuple[int, ...]] = {k: tuple(v) for k, v in by_category.items()}
        self._key_to_indices: dict[str, tuple[int, ...]] = {k: tuple(v) for k, v in key_to_indices.items()}
        self._yt_indices: frozenset[int] = frozenset(yt_indices)
        self._non_fl_group_counts: dict[tuple[str, str], int] = non_fl_group_counts
        self._all_indices: tuple[int, ...] = tuple(range(len(items)))
        self._channel_group_fn = channel_group_fn
        self._station_groups: dict[tuple[str, str], tuple[int, ...]] | None = None
        self._bigrams: dict[str, list[int]] | None = None
        if not self.cancelled and len(items) >= 256:
            bigrams: dict[str, list[int]] = {}
            for idx, blob in enumerate(blobs):
                if cancel_check is not None and (idx & 0x3FF) == 0 and cancel_check():
                    self.cancelled = True
                    bigrams = {}
                    break
                seen_bg: set[str] = set()
                for part in blob.split("\x00")[1:]:
                    plen = len(part)
                    if plen >= 2:
                        for p in range(plen - 1):
                            bg = part[p : p + 2]
                            if bg not in seen_bg:
                                seen_bg.add(bg)
                                lst = bigrams.get(bg)
                                if lst is None:
                                    bigrams[bg] = [idx]
                                else:
                                    lst.append(idx)
            self._bigrams = bigrams if not self.cancelled else None
        self._last_scope: tuple[str, str, int] | None = None
        self._last_kw: str = ""
        self._last_result: list[int] | None = None

    @classmethod
    def build_async(
        cls,
        channels: Sequence[object],
        *,
        normalize_category_fn: Callable[[str, str], str] | None = None,
        is_famelack_mode: bool = False,
        channel_group_fn: Callable[[object], tuple[str, str]] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        on_done: Callable[["ChannelSearchIndex"], None] | None = None,
    ) -> Future:
        """Build a ChannelSearchIndex off the UI thread and return its Future."""
        snapshot = tuple(channels)

        def _build() -> ChannelSearchIndex:
            built = cls(
                snapshot,
                normalize_category_fn=normalize_category_fn,
                is_famelack_mode=is_famelack_mode,
                channel_group_fn=channel_group_fn,
                cancel_check=cancel_check,
            )
            if callable(on_done) and not built.cancelled:
                try:
                    on_done(built)
                except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                    _LOG.debug("ChannelSearchIndex.build_async on_done failed: %s", exc)
            return built

        return _search_index_executor().submit(_build)

    def station_group_indices(
        self,
        group_key: tuple[str, str],
        group_fn: Callable[[object], tuple[str, str]],
        playable_fn: Callable[[object], bool],
    ) -> tuple[int, ...]:
        """O(1) cached lookup of direct playable channels sharing a normalized station group."""
        groups = self._station_groups
        if groups is None:
            built: dict[tuple[str, str], list[int]] = {}
            for idx, ch in enumerate(self.channels):
                if playable_fn(ch):
                    built.setdefault(group_fn(ch), []).append(idx)
            groups = {k: tuple(v) for k, v in built.items() if len(v) > 1}
            self._station_groups = groups
        return groups.get(group_key, ())

    def __len__(self) -> int:
        return len(self.channels)

    def normalized_category_at(self, idx: int) -> str:
        return self._norm_cats[idx] if 0 <= idx < len(self._norm_cats) else ""

    @property
    def non_fl_group_counts(self) -> dict[tuple[str, str], int]:
        return self._non_fl_group_counts

    @property
    def key_to_indices(self) -> dict[str, tuple[int, ...]]:
        return self._key_to_indices

    @property
    def youtube_indices(self) -> frozenset[int]:
        return self._yt_indices

    def query_indices(
        self,
        keyword: str = "",
        *,
        country: str = "",
        category: str = "",
        allowed_keys: set[str] | frozenset[str] | None = None,
    ) -> list[int]:
        """Return matching channel indices in catalog order in <16ms across 37,702 channels."""
        n = len(self.channels)
        if n == 0:
            return []

        qf = str(keyword or "").strip().casefold()
        qc = _SEARCH_COMPACT_RE.sub("", qf) if qf else ""
        tokens = tuple(t for t in qf.split() if t) if (" " in qf) else ()

        # Fast-path narrow scope by allowed_keys / country / category before substring scanning.
        candidates: Sequence[int] | None = None
        if allowed_keys is not None:
            if not allowed_keys:
                return []
            idxs: list[int] = []
            kmap = self._key_to_indices
            for k in allowed_keys:
                hit = kmap.get(k)
                if hit:
                    idxs.extend(hit)
            if not idxs:
                return []
            idxs.sort()
            candidates = idxs

        if country:
            c_idxs = self._by_country.get(country)
            if not c_idxs:
                return []
            if candidates is None:
                candidates = c_idxs
            else:
                c_set = set(c_idxs)
                candidates = [i for i in candidates if i in c_set]
                if not candidates:
                    return []

        if category:
            cat_idxs = self._by_category.get(category)
            if not cat_idxs:
                return []
            if candidates is None:
                candidates = cat_idxs
            else:
                cat_set = set(cat_idxs)
                candidates = [i for i in candidates if i in cat_set]
                if not candidates:
                    return []

        if not qf:
            return list(self._all_indices) if candidates is None else list(candidates)

        blobs = self._blobs
        scope_sig = (country, category, 0 if allowed_keys is None else len(allowed_keys))
        use_prefix_cache = (
            allowed_keys is None
            and self._last_scope == scope_sig
            and self._last_result is not None
            and bool(self._last_kw)
            and qf.startswith(self._last_kw)
            and len(tokens) <= 1
        )
        if use_prefix_cache:
            candidates = self._last_result
        elif self._bigrams is not None:
            # Narrow candidates via rarest 2-gram posting list (100% exact: every compact/initial
            # substring of len >= 2 guarantees all its 2-grams exist in the posting map).
            bg_probe = ""
            if not tokens:
                bg_probe = qc
            else:
                compact_toks = [_SEARCH_COMPACT_RE.sub("", t) for t in tokens]
                long_toks = [ct for ct in compact_toks if len(ct) >= 2]
                if long_toks:
                    bg_probe = max(long_toks, key=len)
            if len(bg_probe) >= 2:
                bmap = self._bigrams
                rarest: list[int] | None = None
                rarest_len = n + 1
                for p in range(len(bg_probe) - 1):
                    lst = bmap.get(bg_probe[p : p + 2])
                    if lst is None:
                        if allowed_keys is None and len(tokens) <= 1:
                            self._last_scope = scope_sig
                            self._last_kw = qf
                            self._last_result = []
                        return []
                    llen = len(lst)
                    if llen < rarest_len:
                        rarest = lst
                        rarest_len = llen
                if rarest is not None:
                    if candidates is None:
                        candidates = rarest
                    elif rarest_len < len(candidates):
                        cand_set = set(candidates)
                        candidates = [i for i in rarest if i in cand_set]
                    else:
                        rare_set = set(rarest)
                        candidates = [i for i in candidates if i in rare_set]
                    if not candidates:
                        if allowed_keys is None and len(tokens) <= 1:
                            self._last_scope = scope_sig
                            self._last_kw = qf
                            self._last_result = []
                        return []

        if candidates is None:
            if not tokens and (not qc or qc == qf):
                result = [i for i, b in enumerate(blobs) if qf in b]
            elif not tokens:
                result = [i for i, b in enumerate(blobs) if qf in b or qc in b]
            else:
                result = [
                    i
                    for i, b in enumerate(blobs)
                    if qf in b or (qc and qc in b) or all(t in b for t in tokens)
                ]
        else:
            if not tokens and (not qc or qc == qf):
                result = [i for i in candidates if qf in blobs[i]]
            elif not tokens:
                result = [i for i in candidates if qf in blobs[i] or qc in blobs[i]]
            else:
                result = [
                    i
                    for i in candidates
                    if qf in blobs[i] or (qc and qc in blobs[i]) or all(t in blobs[i] for t in tokens)
                ]

        if allowed_keys is None and len(tokens) <= 1:
            self._last_scope = scope_sig
            self._last_kw = qf
            self._last_result = result
        return result

    def search(
        self,
        keyword: str = "",
        *,
        country: str = "",
        category: str = "",
        allowed_keys: set[str] | frozenset[str] | None = None,
        limit: int | None = None,
    ) -> list[object]:
        """Return matching channel objects in catalog order."""
        idxs = self.query_indices(keyword, country=country, category=category, allowed_keys=allowed_keys)
        if limit is not None and limit >= 0:
            idxs = idxs[:limit]
        chs = self.channels
        return [chs[i] for i in idxs]


@dataclass(frozen=True)
class VirtualChannelRow:
    channel: object
    status_key: str
    status_label: str
    resolution: str
    is_favorite: bool
    is_active: bool
    tooltip: str
    epg_now: str = ""
    epg_progress: float = -1.0
    epg_start_ts: float = 0.0
    epg_stop_ts: float = 0.0
    logo_bytes: bytes | None = None
    requires_proxy: bool = False
    line_count: int = 1
    category_label: str = ""
    latency_ms: int = 0
    tested_at: float = 0.0
    epg_next: str = ""
    epg_remaining_minutes: int | None = None
    epg_remaining_text: str = ""

    @property
    def display_text(self) -> str:
        base = f"[{self.status_label}] {self.channel.name} · {self.channel.country}"
        extras: list[str] = []
        line_cnt = int(getattr(self, "line_count", 1) or 1)
        if line_cnt > 1:
            extras.append(f"{line_cnt}源")
        lat = int(getattr(self, "latency_ms", 0) or 0)
        tested = float(getattr(self, "tested_at", 0.0) or 0.0)
        if tested > 0.0 and lat > 0:
            extras.append(f"{lat}ms")
        if extras:
            return f"{base} ({' · '.join(extras)})"
        return base


def contrast_ratio(fg: QColor, bg: QColor) -> float:
    """Compute WCAG 2.1 contrast ratio between ``fg`` and ``bg`` using shared theme math."""
    return wcag_contrast_ratio(fg, bg)


def _ensure_min_contrast(fg: QColor, bg: QColor, min_ratio: float = 4.6) -> QColor:
    """Adjust ``fg`` lightness along its hue until WCAG contrast against ``bg`` >= ``min_ratio``."""
    if contrast_ratio(fg, bg) >= min_ratio:
        return QColor(fg)
    bg_lum = relative_luminance(bg)
    go_lighter = bg_lum < 0.5
    h = fg.hslHueF()
    s = max(0.0, fg.hslSaturationF())
    cur_l = max(0.0, min(1.0, fg.lightnessF()))
    lo, hi = (cur_l, 1.0) if go_lighter else (0.0, cur_l)
    best: QColor | None = None
    for _ in range(18):
        mid = (lo + hi) * 0.5
        cand = QColor.fromHslF(h if h >= 0.0 else 0.0, s if h >= 0.0 else 0.0, mid)
        if contrast_ratio(cand, bg) >= min_ratio:
            best = cand
            if go_lighter:
                hi = mid
            else:
                lo = mid
        else:
            if go_lighter:
                lo = mid
            else:
                hi = mid
    if best is not None:
        return best
    extreme = QColor(255, 255, 255) if go_lighter else QColor(0, 0, 0)
    if contrast_ratio(extreme, bg) >= min_ratio:
        return extreme
    return QColor(0, 0, 0) if go_lighter else QColor(255, 255, 255)


def _ensure_min_contrast_all(fg: QColor, backgrounds: tuple[QColor, ...], min_ratio: float = 4.6) -> QColor:
    if not backgrounds:
        return QColor(fg)
    adjusted = QColor(fg)
    for _ in range(len(backgrounds) + 1):
        worst_bg = min(backgrounds, key=lambda bg: contrast_ratio(adjusted, bg))
        if contrast_ratio(adjusted, worst_bg) >= min_ratio:
            return adjusted
        adjusted = _ensure_min_contrast(adjusted, worst_bg, min_ratio)
    return adjusted


@dataclass(frozen=True)
class RowLayoutMetrics:
    row_height: int
    min_width: int
    pad_v: int
    line_gap: int
    title_height: int
    epg_height: int
    badge_height: int
    top_slot_height: int
    badge_pad_x: int
    badge_pad_y: int
    title_top: int
    epg_top: int
    progress_top: int
    progress_height: int
    star_width: int
    num_width: int
    tile_width: int
    tile_height: int
    text_left_offset: int
    title_font: QFont
    epg_font: QFont
    badge_font: QFont
    num_font: QFont
    star_font: QFont


class _VirtualItemProxy:
    """Lightweight QListWidgetItem-compatible adapter for VirtualChannelListView."""

    def __init__(self, row_index: int, row: VirtualChannelRow) -> None:
        self._row_index = row_index
        self._row = row

    def data(self, role: int = Qt.UserRole):
        if role == Qt.UserRole:
            return self._row.channel.key
        if role == Qt.DisplayRole:
            return self._row.display_text
        if role == Qt.ToolTipRole:
            return self._row.tooltip
        return None


def _row_visual_equal(a: VirtualChannelRow, b: VirtualChannelRow) -> bool:
    """Compare painted row fields without triggering lazy tooltip evaluation."""
    return (
        getattr(a.channel, "key", None) == getattr(b.channel, "key", None)
        and a.status_key == b.status_key
        and a.status_label == b.status_label
        and a.resolution == b.resolution
        and a.is_favorite == b.is_favorite
        and a.is_active == b.is_active
        and a.epg_now == b.epg_now
        and a.epg_progress == b.epg_progress
        and getattr(a, "epg_start_ts", 0.0) == getattr(b, "epg_start_ts", 0.0)
        and getattr(a, "epg_stop_ts", 0.0) == getattr(b, "epg_stop_ts", 0.0)
        and a.logo_bytes == b.logo_bytes
        and a.requires_proxy == b.requires_proxy
        and a.line_count == b.line_count
        and a.category_label == b.category_label
        and getattr(a, "latency_ms", 0) == getattr(b, "latency_ms", 0)
        and getattr(a, "tested_at", 0.0) == getattr(b, "tested_at", 0.0)
        and getattr(a, "epg_next", "") == getattr(b, "epg_next", "")
        and getattr(a, "epg_remaining_minutes", None) == getattr(b, "epg_remaining_minutes", None)
        and getattr(a, "epg_remaining_text", "") == getattr(b, "epg_remaining_text", "")
    )


def _extract_epg_tick_fields(
    snap: object,
) -> tuple[str, str, float, float, float, int | None, str] | None:
    """Normalize an ActiveProgrammeSnapshot, ChannelEpgSnapshot, or dict into row EPG fields."""
    if snap is None:
        return None
    if isinstance(snap, Mapping):
        raw_now = str(snap.get("current_title", snap.get("epg_now", "")) or "")
        raw_next = str(snap.get("next_title", snap.get("epg_next", "")) or "")
        has_cur_flag = snap.get("has_current")
        active = bool(has_cur_flag) if has_cur_flag is not None else bool(raw_now)
        if not active:
            return ("", raw_next, -1.0, 0.0, 0.0, 0, "")
        start_ts = float(snap.get("start_ts", snap.get("epg_start_ts", 0.0)) or 0.0)
        stop_ts = float(snap.get("stop_ts", snap.get("epg_stop_ts", 0.0)) or 0.0)
        raw_prog = snap.get("progress", snap.get("epg_progress", 0.0))
        progress = max(0.0, min(1.0, float(raw_prog))) if raw_prog is not None and float(raw_prog) >= 0.0 else 0.0
        raw_rem = snap.get("remaining_minutes", snap.get("epg_remaining_minutes"))
        rem_mins = int(raw_rem) if raw_rem is not None else 0
        if rem_mins <= 0 and start_ts > 0.0 and stop_ts > start_ts:
            rem_sec = max(0.0, (1.0 - progress) * (stop_ts - start_ts))
            rem_mins = max(1, math.ceil((rem_sec - 1e-6) / 60.0)) if rem_sec > 0.0 else 0
        rem_text = str(snap.get("remaining_text", snap.get("epg_remaining_text", "")) or "")
        if not rem_text and rem_mins > 0:
            rem_text = f"剩余 {rem_mins} 分钟"
        return (raw_now, raw_next, progress, start_ts, stop_ts, rem_mins, rem_text)

    if hasattr(snap, "current_title"):
        raw_now = str(getattr(snap, "current_title", "") or "")
        raw_next = str(getattr(snap, "next_title", "") or "")
        active = bool(getattr(snap, "has_current", bool(raw_now)))
        if not active:
            return ("", raw_next, -1.0, 0.0, 0.0, 0, "")
        start_ts = float(getattr(snap, "start_ts", 0.0) or 0.0)
        stop_ts = float(getattr(snap, "stop_ts", 0.0) or 0.0)
        raw_prog = getattr(snap, "progress", 0.0)
        progress = max(0.0, min(1.0, float(raw_prog))) if raw_prog is not None and float(raw_prog) >= 0.0 else 0.0
        raw_rem = getattr(snap, "remaining_minutes", 0)
        rem_mins = int(raw_rem) if raw_rem is not None else 0
        rem_text = str(getattr(snap, "remaining_text", "") or "")
        if not rem_text and rem_mins > 0:
            rem_text = f"剩余 {rem_mins} 分钟"
        return (raw_now, raw_next, progress, start_ts, stop_ts, rem_mins, rem_text)

    if hasattr(snap, "now_playing"):
        now_prog = getattr(snap, "now_playing", None)
        next_prog = getattr(snap, "next_playing", None)
        raw_next = str(getattr(next_prog, "title", "") or "") if next_prog is not None else ""
        if now_prog is None:
            return ("", raw_next, -1.0, 0.0, 0.0, 0, "")
        raw_now = str(getattr(now_prog, "title", "") or "")
        start_ts = float(getattr(now_prog, "start_ts", 0.0) or 0.0)
        stop_ts = float(getattr(now_prog, "stop_ts", 0.0) or 0.0)
        progress = max(0.0, min(1.0, float(now_prog.progress_at()))) if hasattr(now_prog, "progress_at") else 0.0
        rem_mins = int(now_prog.remaining_minutes_at()) if hasattr(now_prog, "remaining_minutes_at") else 0
        rem_text = f"剩余 {rem_mins} 分钟" if rem_mins > 0 else ""
        return (raw_now, raw_next, progress, start_ts, stop_ts, rem_mins, rem_text)

    return None


def _apply_epg_fields_to_row(
    row: VirtualChannelRow,
    *,
    epg_now: str,
    epg_next: str,
    epg_progress: float,
    epg_start_ts: float,
    epg_stop_ts: float,
    epg_remaining_minutes: int | None,
    epg_remaining_text: str,
) -> VirtualChannelRow:
    if type(row) is VirtualChannelRow:
        return replace(
            row,
            epg_now=epg_now,
            epg_next=epg_next,
            epg_progress=epg_progress,
            epg_start_ts=epg_start_ts,
            epg_stop_ts=epg_stop_ts,
            epg_remaining_minutes=epg_remaining_minutes,
            epg_remaining_text=epg_remaining_text,
        )
    object.__setattr__(row, "epg_now", epg_now)
    object.__setattr__(row, "epg_next", epg_next)
    object.__setattr__(row, "epg_progress", epg_progress)
    object.__setattr__(row, "epg_start_ts", epg_start_ts)
    object.__setattr__(row, "epg_stop_ts", epg_stop_ts)
    object.__setattr__(row, "epg_remaining_minutes", epg_remaining_minutes)
    object.__setattr__(row, "epg_remaining_text", epg_remaining_text)
    return row


class LiveChannelListModel(QAbstractListModel):
    MAX_VIRTUAL_ROW_CACHE = 2048

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._rows: list[VirtualChannelRow] = []
        self._virtual_channels: list[object] = []
        self._virtual_factory: Callable[[int, object], VirtualChannelRow] | None = None
        self._virtual_cache: OrderedDict[int, VirtualChannelRow] = OrderedDict()
        self._row_keys: list[str] = []
        self._key_to_idx: dict[str, int] | None = None

    def set_rows(self, rows: list[VirtualChannelRow]) -> bool:
        """Replace model rows. Returns True if a structural model reset occurred, False if updated in place."""
        new_rows = list(rows)
        new_keys = [str(getattr(r.channel, "key", "") or "") for r in new_rows]
        was_virtual = self._virtual_factory is not None
        old_rows = self._rows
        if not was_virtual and len(new_rows) == len(old_rows) and self._row_keys == new_keys:
            first_changed = -1
            last_changed = -1
            for idx, (o, n) in enumerate(zip(old_rows, new_rows)):
                if not _row_visual_equal(o, n):
                    if first_changed < 0:
                        first_changed = idx
                    last_changed = idx
            self._rows = new_rows
            if first_changed >= 0:
                self.dataChanged.emit(self.index(first_changed, 0), self.index(last_changed, 0))
            return False
        self.beginResetModel()
        self._virtual_channels = []
        self._virtual_factory = None
        self._virtual_cache.clear()
        self._rows = new_rows
        self._row_keys = new_keys
        self._key_to_idx = None
        self.endResetModel()
        return True

    def set_virtual_channels(
        self,
        channels: Sequence[object],
        row_factory: Callable[[int, object], VirtualChannelRow],
        *,
        row_keys: Sequence[str] | None = None,
    ) -> bool:
        """Bind channels with on-demand row materialization (O(1) viewport cost even at 37,702 rows)."""
        new_channels = list(channels)
        new_keys = list(row_keys) if row_keys is not None else [ch.key for ch in new_channels]
        if self._virtual_factory is not None and self._row_keys == new_keys:
            self._virtual_channels = new_channels
            self._virtual_factory = row_factory
            self._virtual_cache.clear()
            if new_channels:
                self.dataChanged.emit(self.index(0, 0), self.index(len(new_channels) - 1, 0))
            return False
        self.beginResetModel()
        self._rows = []
        self._virtual_channels = new_channels
        self._virtual_factory = row_factory
        self._virtual_cache.clear()
        self._row_keys = new_keys
        self._key_to_idx = None
        self.endResetModel()
        return True

    def key_at(self, idx: int) -> str:
        if 0 <= idx < len(self._row_keys):
            return self._row_keys[idx]
        return ""

    def row_index_for_key(self, key: str) -> int:
        if not key or not self._row_keys:
            return -1
        if self._key_to_idx is None:
            mapping: dict[str, int] = {}
            for idx, k in enumerate(self._row_keys):
                if k and k not in mapping:
                    mapping[k] = idx
            self._key_to_idx = mapping
        return self._key_to_idx.get(key, -1)

    def row_at(self, idx: int) -> VirtualChannelRow | None:
        if self._virtual_factory is not None:
            if not (0 <= idx < len(self._virtual_channels)):
                return None
            cached = self._virtual_cache.get(idx)
            if cached is not None:
                self._virtual_cache.move_to_end(idx)
                return cached
            row = self._virtual_factory(idx, self._virtual_channels[idx])
            self._virtual_cache[idx] = row
            self._virtual_cache.move_to_end(idx)
            while len(self._virtual_cache) > self.MAX_VIRTUAL_ROW_CACHE:
                self._virtual_cache.popitem(last=False)
            return row
        if 0 <= idx < len(self._rows):
            return self._rows[idx]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._virtual_channels) if self._virtual_factory is not None else len(self._rows)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        row_idx = index.row()
        if not (0 <= row_idx < self.rowCount()):
            return None
        if role == Qt.UserRole:
            return self._row_keys[row_idx]
        if role == ROLE_CHANNEL and self._virtual_factory is not None:
            return self._virtual_channels[row_idx]
        row = self.row_at(row_idx)
        if row is None:
            return None
        if role == Qt.DisplayRole:
            return row.display_text
        if role == Qt.ToolTipRole or role == ROLE_TOOLTIP:
            return row.tooltip
        if role == ROLE_CHANNEL:
            return row.channel
        if role == ROLE_STATUS_TEXT:
            return row.status_label
        if role == ROLE_STATUS_KEY:
            return row.status_key
        if role == ROLE_FAVORITE:
            return row.is_favorite
        if role == ROLE_RESOLUTION:
            return row.resolution
        if role == ROLE_ACTIVE:
            return row.is_active
        return None

    def apply_epg_ticks_for_rows(
        self,
        row_indices: Sequence[int],
        epg_snapshots: Mapping[str, object],
    ) -> list[int]:
        """Update EPG progress/title/remaining-minutes strictly in place for ``row_indices`` without model reset."""
        if not row_indices or not epg_snapshots:
            return []
        total = self.rowCount()
        if total <= 0:
            return []
        is_virtual = self._virtual_factory is not None
        updated_rows: list[int] = []

        for row_idx in row_indices:
            if not (0 <= row_idx < total):
                continue
            row_key = self._row_keys[row_idx]
            snap = epg_snapshots.get(row_key)
            row: VirtualChannelRow | None = None
            if snap is None:
                row = self.row_at(row_idx)
                if row is None:
                    continue
                tvg_id = str(getattr(row.channel, "tvg_id", "") or "")
                ch_name = str(getattr(row.channel, "name", "") or "")
                if tvg_id:
                    snap = epg_snapshots.get(tvg_id)
                if snap is None and ch_name:
                    snap = epg_snapshots.get(ch_name)
                if snap is None:
                    continue

            fields = _extract_epg_tick_fields(snap)
            if fields is None:
                continue
            new_now, new_next, new_prog, new_start, new_stop, new_rem_min, new_rem_txt = fields
            if row is None:
                row = self.row_at(row_idx)
                if row is None:
                    continue

            changed = (
                row.epg_now != new_now
                or getattr(row, "epg_next", "") != new_next
                or abs(float(row.epg_progress) - new_prog) > 1e-6
                or float(getattr(row, "epg_start_ts", 0.0) or 0.0) != new_start
                or float(getattr(row, "epg_stop_ts", 0.0) or 0.0) != new_stop
                or getattr(row, "epg_remaining_minutes", None) != new_rem_min
                or getattr(row, "epg_remaining_text", "") != new_rem_txt
            )
            if not changed:
                continue

            new_row = _apply_epg_fields_to_row(
                row,
                epg_now=new_now,
                epg_next=new_next,
                epg_progress=new_prog,
                epg_start_ts=new_start,
                epg_stop_ts=new_stop,
                epg_remaining_minutes=new_rem_min,
                epg_remaining_text=new_rem_txt,
            )
            if is_virtual:
                self._virtual_cache[row_idx] = new_row
                self._virtual_cache.move_to_end(row_idx)
            else:
                self._rows[row_idx] = new_row
            updated_rows.append(row_idx)

        if updated_rows:
            run_start = updated_rows[0]
            run_prev = run_start
            for r_idx in updated_rows[1:]:
                if r_idx == run_prev + 1:
                    run_prev = r_idx
                else:
                    self.dataChanged.emit(self.index(run_start, 0), self.index(run_prev, 0), [Qt.DisplayRole])
                    run_start = run_prev = r_idx
            self.dataChanged.emit(self.index(run_start, 0), self.index(run_prev, 0), [Qt.DisplayRole])
        return updated_rows


class LiveChannelDelegate(QStyledItemDelegate):
    """4-theme WCAG-safe and HiDPI-aware custom row renderer (zero QWidget allocations)."""

    ROW_HEIGHT = 48
    STAR_WIDTH = 30
    MAX_LOGO_CACHE = 128
    MAX_SCALED_LOGO_CACHE = 256

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._logo_cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._scaled_logo_cache: OrderedDict[tuple[int, int, int, float], QPixmap] = OrderedDict()
        self._palette_sig: tuple[str, str] | None = None
        self._palette_cache: dict[str, QColor] = {}
        self._metrics_key: tuple[str, float, int] | None = None
        self._metrics_cache: RowLayoutMetrics | None = None

    def invalidate_theme_cache(self) -> None:
        self._palette_sig = None
        self._palette_cache = {}
        self._metrics_key = None
        self._metrics_cache = None

    @staticmethod
    def _semantic_badge_pair(
        fg_token: str,
        bg_token: str,
        fallback_hue_deg: float,
        is_dark: bool,
    ) -> tuple[QColor, QColor]:
        tok_fg = studio_theme.color(fg_token)
        tok_bg = studio_theme.color(bg_token)
        if tok_fg.hslSaturationF() < 0.18:
            hue = (fallback_hue_deg % 360.0) / 360.0
            if is_dark:
                fg = QColor.fromHslF(hue, 0.72, 0.68)
                bg = QColor.fromHslF(hue, 0.48, 0.14)
            else:
                fg = QColor.fromHslF(hue, 0.78, 0.27)
                bg = QColor.fromHslF(hue, 0.58, 0.93)
        else:
            fg = QColor(tok_fg)
            bg = QColor(tok_bg)
        fg = _ensure_min_contrast(fg, bg, 4.7)
        return fg, bg

    def resolved_palette(self) -> dict[str, QColor]:
        """Resolve all painted row/badge colors dynamically from ``studio_theme`` with WCAG >= 4.5:1."""
        sig = (studio_theme.name, studio_theme.accent_key)
        if self._palette_sig == sig and self._palette_cache:
            return self._palette_cache

        is_dark = bool(studio_theme.is_dark)
        row_bg = studio_theme.color("card")
        hover_bg = studio_theme.color("hover")
        selected_bg = studio_theme.color("sel")
        active_bg = studio_theme.color("accent_bg")
        card2_bg = studio_theme.color("card2")
        all_row_bgs = (row_bg, hover_bg, selected_bg, active_bg)

        title_fg = _ensure_min_contrast_all(studio_theme.color("text"), all_row_bgs, 4.6)
        dead_title_fg = _ensure_min_contrast_all(studio_theme.color("muted"), all_row_bgs, 4.6)
        epg_fg = _ensure_min_contrast_all(studio_theme.color("muted"), all_row_bgs, 4.6)
        epg_empty_fg = _ensure_min_contrast_all(studio_theme.color("subtle"), all_row_bgs, 4.6)
        accent_fg = _ensure_min_contrast_all(studio_theme.color("accent"), all_row_bgs, 4.6)
        num_fg = _ensure_min_contrast_all(studio_theme.color("subtle"), all_row_bgs, 4.6)
        monogram_fg = _ensure_min_contrast(studio_theme.color("muted"), card2_bg, 4.6)

        fast_fg, fast_bg = self._semantic_badge_pair("ok", "ok_bg", 148.0, is_dark)
        medium_fg, medium_bg = self._semantic_badge_pair("warn", "warn_bg", 36.0, is_dark)
        slow_fg, slow_bg = self._semantic_badge_pair("err", "err_bg", 354.0, is_dark)
        unprobed_bg = QColor(card2_bg)
        unprobed_fg = _ensure_min_contrast(studio_theme.color("muted"), unprobed_bg, 4.6)
        badge_4k_bg = QColor(active_bg)
        badge_4k_fg = _ensure_min_contrast(studio_theme.color("accent"), badge_4k_bg, 4.6)
        sources_bg = QColor(active_bg if not is_dark else card2_bg)
        sources_fg = _ensure_min_contrast(studio_theme.color("accent"), sources_bg, 4.7)
        fav_bg = QColor(active_bg)
        fav_fg = _ensure_min_contrast(studio_theme.color("accent"), fav_bg, 4.7)
        epg_rem_bg = QColor(active_bg if not is_dark else card2_bg)
        epg_rem_fg = _ensure_min_contrast_all(studio_theme.color("muted"), (epg_rem_bg, *all_row_bgs), 4.7)
        epg_rem_soon_fg, epg_rem_soon_bg = self._semantic_badge_pair("warn", "warn_bg", 36.0, is_dark)
        epg_rem_soon_fg = _ensure_min_contrast_all(epg_rem_soon_fg, (epg_rem_soon_bg, *all_row_bgs), 4.7)
        track_col = studio_theme.color("track")
        epg_progress_fill = _ensure_min_contrast_all(
            studio_theme.color("accent"),
            (*all_row_bgs, track_col),
            4.6,
        )

        pal = {
            "row_bg": row_bg,
            "hover_bg": hover_bg,
            "selected_bg": selected_bg,
            "active_bg": active_bg,
            "card2_bg": card2_bg,
            "border_strong": studio_theme.color("border_strong"),
            "accent": studio_theme.color("accent"),
            "accent_fg": accent_fg,
            "title_fg": title_fg,
            "dead_title_fg": dead_title_fg,
            "epg_fg": epg_fg,
            "epg_empty_fg": epg_empty_fg,
            "num_fg": num_fg,
            "monogram_fg": monogram_fg,
            "star_inactive_fg": epg_empty_fg,
            "track": track_col,
            "epg_progress_track": track_col,
            "epg_progress_fill": epg_progress_fill,
            "dot_ok": fast_fg,
            "dot_reachable": epg_fg,
            "dot_dead": slow_fg,
            "dot_unknown": epg_empty_fg,
            "latency_fast_fg": fast_fg,
            "latency_fast_bg": fast_bg,
            "latency_medium_fg": medium_fg,
            "latency_medium_bg": medium_bg,
            "latency_slow_fg": slow_fg,
            "latency_slow_bg": slow_bg,
            "latency_unprobed_fg": unprobed_fg,
            "latency_unprobed_bg": unprobed_bg,
            "badge_4k_fg": badge_4k_fg,
            "badge_4k_bg": badge_4k_bg,
            "badge_sources_fg": sources_fg,
            "badge_sources_bg": sources_bg,
            "badge_fav_fg": fav_fg,
            "badge_fav_bg": fav_bg,
            "badge_epg_rem_fg": epg_rem_fg,
            "badge_epg_rem_bg": epg_rem_bg,
            "badge_epg_rem_soon_fg": epg_rem_soon_fg,
            "badge_epg_rem_soon_bg": epg_rem_soon_bg,
        }
        self._palette_sig = sig
        self._palette_cache = pal
        return pal

    def source_badge_spec(
        self,
        row: VirtualChannelRow,
        palette: dict[str, QColor] | None = None,
    ) -> tuple[str, QColor, QColor] | None:
        """Return ``(label, fg_color, bg_color)`` for multi-source channels (e.g. ``'3源'``), or None."""
        line_cnt = int(getattr(row, "line_count", 1) or 1)
        if line_cnt <= 1:
            return None
        pal = palette if palette is not None else self.resolved_palette()
        return f"{line_cnt}源", pal["badge_sources_fg"], pal["badge_sources_bg"]

    def latency_badge_spec(
        self,
        row: VirtualChannelRow,
        palette: dict[str, QColor] | None = None,
    ) -> tuple[str, str, QColor, QColor] | None:
        """Return ``(label, tier, fg_color, bg_color)`` for a row's latency badge, or None if not shown."""
        pal = palette if palette is not None else self.resolved_palette()
        lat = int(getattr(row, "latency_ms", 0) or 0)
        tested = float(getattr(row, "tested_at", 0.0) or 0.0)
        if tested > 0.0 and lat > 0:
            text, tier = format_latency_badge(lat, tested)
            if tier == "fast":
                return text, tier, pal["latency_fast_fg"], pal["latency_fast_bg"]
            if tier == "medium":
                return text, tier, pal["latency_medium_fg"], pal["latency_medium_bg"]
            return text, tier, pal["latency_slow_fg"], pal["latency_slow_bg"]
        if row.status_key in {"unknown", "checking"}:
            return UNPROBED_LABEL, "unprobed", pal["latency_unprobed_fg"], pal["latency_unprobed_bg"]
        return None

    def remaining_badge_spec(
        self,
        row: VirtualChannelRow,
        palette: dict[str, QColor] | None = None,
        *,
        now_ts: float | None = None,
    ) -> tuple[str, int, QColor, QColor] | None:
        """Return ``(label, remaining_minutes, fg_color, bg_color)`` for active EPG remaining time, or None."""
        pal = palette if palette is not None else self.resolved_palette()
        raw_rem = getattr(row, "epg_remaining_minutes", None)
        raw_txt = str(getattr(row, "epg_remaining_text", "") or "").strip()
        rem_mins = 0
        text = ""

        if raw_rem is not None:
            rem_mins = int(raw_rem)
            if rem_mins <= 0:
                return None
            text = raw_txt or f"剩余 {rem_mins} 分钟"
        elif raw_txt:
            m = re.search(r"\d+", raw_txt)
            rem_mins = int(m.group(0)) if m else 1
            if rem_mins <= 0:
                return None
            text = raw_txt
        else:
            start_ts = float(getattr(row, "epg_start_ts", 0.0) or 0.0)
            stop_ts = float(getattr(row, "epg_stop_ts", 0.0) or 0.0)
            if start_ts > 0.0 and stop_ts > start_ts:
                now = time.time() if now_ts is None else float(now_ts)
                if start_ts <= now < stop_ts:
                    rem_sec = stop_ts - now
                    rem_mins = max(1, math.ceil((rem_sec - 1e-6) / 60.0))
                    text = f"剩余 {rem_mins} 分钟"

        if rem_mins <= 0 or not text:
            return None
        if rem_mins <= 5:
            return text, rem_mins, pal["badge_epg_rem_soon_fg"], pal["badge_epg_rem_soon_bg"]
        return text, rem_mins, pal["badge_epg_rem_fg"], pal["badge_epg_rem_bg"]

    def compute_metrics(self, base_font: QFont | None = None) -> RowLayoutMetrics:
        """Compute HiDPI-safe vertical & horizontal layout metrics directly from ``QFontMetrics``."""
        src_font = QFont(base_font) if isinstance(base_font, QFont) else QFont(QApplication.font())
        base_pt = src_font.pointSizeF()
        if base_pt <= 0:
            px_sz = src_font.pixelSize()
            base_pt = (px_sz * 72.0 / 96.0) if px_sz > 0 else 9.5
            src_font.setPointSizeF(base_pt)
        key = (src_font.family(), round(base_pt, 2), src_font.pixelSize())
        if self._metrics_key == key and self._metrics_cache is not None:
            return self._metrics_cache

        title_font = QFont(src_font)
        title_font.setPointSizeF(base_pt)
        title_fm = QFontMetrics(title_font)

        epg_font = QFont(src_font)
        epg_font.setPointSizeF(max(7.8, round(base_pt * 0.88, 2)))
        epg_fm = QFontMetrics(epg_font)

        badge_font = QFont(src_font)
        badge_font.setPointSizeF(max(7.5, round(base_pt * 0.82, 2)))
        badge_font.setWeight(QFont.DemiBold)
        badge_fm = QFontMetrics(badge_font)

        num_font = mono_font(max(7.8, round(base_pt * 0.82, 2)))
        num_fm = QFontMetrics(num_font)

        star_font = QFont(src_font)
        star_font.setPointSizeF(max(10.0, round(base_pt + 1.0, 2)))
        star_fm = QFontMetrics(star_font)

        title_h = max(title_fm.height(), title_fm.boundingRect("中央电视台综合频道·中国Ag").height()) + 2
        epg_text_h = max(epg_fm.height(), epg_fm.boundingRect("新闻资讯 · 3源 · 本机实测 · 跨夜报道Ag").height()) + 2
        badge_pad_y = max(2, round(badge_fm.height() * 0.16))
        badge_pad_x = max(6, round(badge_fm.height() * 0.42))
        badge_glyph_h = max(badge_fm.height(), badge_fm.boundingRect("未测速1450ms3源4K剩余 120 分钟").height())
        badge_h = badge_glyph_h + 2 * badge_pad_y
        epg_h = max(epg_text_h, badge_h)
        top_slot_h = max(title_h, badge_h)

        pad_v = max(4, round(title_fm.height() * 0.20))
        line_gap = max(2, round(epg_fm.height() * 0.14))
        progress_gap = max(3, round(epg_fm.height() * 0.18))
        progress_h = 2
        bottom_pad = max(3, pad_v - 1)

        # Coordinates relative to inner rect (option.rect.adjusted(2, 1, -2, -1))
        title_top = 1 + pad_v
        epg_top = title_top + top_slot_h + line_gap
        progress_top = epg_top + epg_h + progress_gap
        row_height = max(self.ROW_HEIGHT, progress_top + progress_h + bottom_pad + 1)

        num_width = max(26, num_fm.horizontalAdvance("000") + 6)
        tile_width = max(26, round(title_fm.height() * 1.45))
        tile_height = max(18, min(top_slot_h + epg_h - 4, round(title_fm.height() * 1.05)))
        star_width = max(self.STAR_WIDTH, star_fm.horizontalAdvance("★") + 14)
        text_left_offset = 14 + num_width + 4 + tile_width + 6
        rem_sample_w = (
            max(badge_fm.horizontalAdvance("剩余 120 分钟"), badge_fm.boundingRect("剩余 120 分钟").width())
            + 2 * badge_pad_x
        )

        metrics = RowLayoutMetrics(
            row_height=row_height,
            min_width=max(260, text_left_offset + star_width + rem_sample_w + 80),
            pad_v=pad_v,
            line_gap=line_gap,
            title_height=title_h,
            epg_height=epg_h,
            badge_height=badge_h,
            top_slot_height=top_slot_h,
            badge_pad_x=badge_pad_x,
            badge_pad_y=badge_pad_y,
            title_top=title_top,
            epg_top=epg_top,
            progress_top=progress_top,
            progress_height=progress_h,
            star_width=star_width,
            num_width=num_width,
            tile_width=tile_width,
            tile_height=tile_height,
            text_left_offset=text_left_offset,
            title_font=title_font,
            epg_font=epg_font,
            badge_font=badge_font,
            num_font=num_font,
            star_font=star_font,
        )
        self._metrics_key = key
        self._metrics_cache = metrics
        return metrics

    def _resolve_logo_pixmap(self, key: str, raw: bytes | None) -> QPixmap | None:
        if not key:
            return None
        cached = self._logo_cache.get(key)
        if cached is not None:
            self._logo_cache.move_to_end(key)
            return None if cached.isNull() else cached
        if not raw:
            return None
        pm = QPixmap()
        ok = pm.loadFromData(raw)
        stored = pm if (ok and not pm.isNull()) else QPixmap()
        self._logo_cache[key] = stored
        self._logo_cache.move_to_end(key)
        while len(self._logo_cache) > self.MAX_LOGO_CACHE:
            self._logo_cache.popitem(last=False)
        return None if stored.isNull() else stored

    def _resolve_scaled_logo_pixmap(
        self,
        pm: QPixmap,
        target_w: int,
        target_h: int,
        dpr: float = 1.0,
    ) -> QPixmap:
        w = max(12, int(target_w))
        h = max(10, int(target_h))
        dpr_r = round(max(1.0, float(dpr or 1.0)), 2)
        cache_key = (int(pm.cacheKey()), w, h, dpr_r)
        cached = self._scaled_logo_cache.get(cache_key)
        if cached is not None:
            self._scaled_logo_cache.move_to_end(cache_key)
            return cached
        px_w = max(12, int(round(w * dpr_r)))
        px_h = max(10, int(round(h * dpr_r)))
        scaled = pm.scaled(
            px_w,
            px_h,
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
        if dpr_r > 1.0 and not scaled.isNull():
            scaled.setDevicePixelRatio(dpr_r)
        self._scaled_logo_cache[cache_key] = scaled
        self._scaled_logo_cache.move_to_end(cache_key)
        while len(self._scaled_logo_cache) > self.MAX_SCALED_LOGO_CACHE:
            self._scaled_logo_cache.popitem(last=False)
        return scaled

    @staticmethod
    def resolve_epg_progress(row: VirtualChannelRow, *, now_ts: float | None = None) -> float:
        """Compute elapsed EPG progress in [0.0, 1.0] from start/end timestamps or explicit ratio, else -1.0."""
        start_ts = float(getattr(row, "epg_start_ts", 0.0) or 0.0)
        stop_ts = float(getattr(row, "epg_stop_ts", 0.0) or 0.0)
        explicit = float(getattr(row, "epg_progress", -1.0))
        if now_ts is not None:
            if start_ts > 0.0 and stop_ts > start_ts:
                return max(0.0, min(1.0, (float(now_ts) - start_ts) / (stop_ts - start_ts)))
            return explicit if 0.0 <= explicit <= 1.0 else -1.0
        has_tick_rem = (
            getattr(row, "epg_remaining_minutes", None) is not None
            or bool(getattr(row, "epg_remaining_text", ""))
        )
        if has_tick_rem:
            return explicit if 0.0 <= explicit <= 1.0 else -1.0
        if start_ts > 0.0 and stop_ts > start_ts:
            return max(0.0, min(1.0, (time.time() - start_ts) / (stop_ts - start_ts)))
        if 0.0 <= explicit <= 1.0:
            return explicit
        return -1.0

    def remaining_badge_rect(
        self,
        option_rect: QRect,
        row: VirtualChannelRow,
        metrics: RowLayoutMetrics | None = None,
        *,
        now_ts: float | None = None,
        spec: tuple[str, int, QColor, QColor] | None = None,
    ) -> QRect | None:
        """Return the HiDPI-safe bounding rect of the Row-2 remaining-minute badge pill, or None."""
        rem_spec = spec if spec is not None else self.remaining_badge_spec(row, now_ts=now_ts)
        if rem_spec is None:
            return None
        rem_text = rem_spec[0]
        m = metrics if metrics is not None else self.compute_metrics()
        inner = option_rect.adjusted(2, 1, -2, -1)
        star_left = inner.right() - m.star_width
        num_right = inner.left() + 14 + m.num_width - 1
        tile_right = num_right + 4 + m.tile_width - 1
        text_left = tile_right + 6
        epg_right = star_left - 6
        badge_fm = QFontMetrics(m.badge_font)
        rem_text_w = max(badge_fm.horizontalAdvance(rem_text), badge_fm.boundingRect(rem_text).width())
        rem_w = rem_text_w + 2 * m.badge_pad_x
        if epg_right - rem_w <= text_left + 44:
            return None
        epg_y = option_rect.top() + m.epg_top
        rem_y = epg_y + max(0, (m.epg_height - m.badge_height) // 2)
        return QRect(epg_right - rem_w, rem_y, rem_w, m.badge_height)

    @staticmethod
    def epg_progress_bar_rect(option_rect: QRect, metrics: RowLayoutMetrics) -> QRect:
        """Return the bottom 2px EPG progress bar geometry aligned with the channel text column."""
        inner = option_rect.adjusted(2, 1, -2, -1)
        star_left = inner.right() - metrics.star_width
        num_right = inner.left() + 14 + metrics.num_width - 1
        tile_right = num_right + 4 + metrics.tile_width - 1
        text_left = tile_right + 6
        bar_w = max(40, star_left - 6 - text_left)
        bar_y = option_rect.top() + metrics.progress_top
        return QRect(text_left, bar_y, bar_w, metrics.progress_height)

    def sizeHint(self, option, _index) -> QSize:  # noqa: N802
        font = option.font if option is not None else None
        metrics = self.compute_metrics(font)
        return QSize(metrics.min_width, metrics.row_height)

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        row: VirtualChannelRow | None = index.model().row_at(index.row()) if hasattr(index.model(), "row_at") else None
        if row is None:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        pal = self.resolved_palette()
        metrics = self.compute_metrics(option.font)

        rect = option.rect.adjusted(2, 1, -2, -1)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        is_dead_row = row.status_key in {"failed", "restricted", "auth_required"}

        if row.is_active or selected:
            bg = QColor(pal["active_bg"] if row.is_active else pal["selected_bg"])
            border = QColor(pal["accent"] if row.is_active else pal["border_strong"])
            border.setAlpha(72 if row.is_active else 96)
            painter.setBrush(bg)
            painter.setPen(QPen(border, 1))
            painter.drawRoundedRect(rect, 6, 6)
            if row.is_active:
                painter.setBrush(pal["accent"])
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(
                    QRectF(rect.left() + 1.0, rect.top() + 8.0, 2.0, max(12.0, rect.height() - 16.0)),
                    1.0,
                    1.0,
                )
            if _paint_console_hover is not None:
                try:
                    _paint_console_hover(
                        painter,
                        QRectF(rect),
                        0.85 if hovered else 0.45,
                        None,
                        pressed=False,
                        focused=selected,
                        radius=6.0,
                    )
                except (RuntimeError, TypeError, ValueError) as exc:
                    _LOG.debug("paint_console_hover active failed: %s", exc)
        elif hovered:
            painter.setBrush(pal["hover_bg"])
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(rect, 6, 6)
            if _paint_console_hover is not None:
                try:
                    _paint_console_hover(
                        painter,
                        QRectF(rect),
                        1.0,
                        None,
                        pressed=False,
                        focused=False,
                        radius=6.0,
                    )
                except (RuntimeError, TypeError, ValueError) as exc:
                    _LOG.debug("paint_console_hover hover failed: %s", exc)

        # Theme-aware status dot
        dot_cx = rect.left() + 8
        dot_cy = rect.center().y()
        if row.status_key in {"verified", "youtube_live"}:
            painter.setBrush(pal["dot_ok"])
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPoint(dot_cx, dot_cy), 3.0, 3.0)
        elif row.status_key == "reachable":
            painter.setBrush(pal["dot_reachable"])
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPoint(dot_cx, dot_cy), 3.0, 3.0)
        elif row.status_key in {"unstable", "failed", "restricted", "auth_required"}:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(pal["dot_dead"], 1.2))
            painter.drawEllipse(QPoint(dot_cx, dot_cy), 2.8, 2.8)
        else:
            painter.setBrush(pal["dot_unknown"])
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPoint(dot_cx, dot_cy), 2.8, 2.8)

        # Tabular 3-digit channel number (001..999)
        num_idx = index.row() + 1
        num_text = f"{num_idx:03d}" if num_idx <= 999 else str(num_idx)
        num_rect = QRect(rect.left() + 14, rect.top(), metrics.num_width, rect.height())
        nf = QFont(metrics.num_font)
        nf.setWeight(QFont.DemiBold if row.is_active else QFont.Normal)
        painter.setFont(nf)
        painter.setPen(pal["accent_fg"] if row.is_active else pal["num_fg"])
        painter.drawText(num_rect, Qt.AlignCenter, num_text)

        # Tonal station logo tile scaled to font metrics
        tile_x = num_rect.right() + 4
        tile_y = rect.center().y() - metrics.tile_height // 2
        tile_rect = QRect(tile_x, tile_y, metrics.tile_width, metrics.tile_height)
        painter.setBrush(pal["card2_bg"])
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(tile_rect, 4, 4)
        pm = self._resolve_logo_pixmap(str(getattr(row.channel, "key", "") or ""), row.logo_bytes)
        if pm is not None:
            dev = painter.device()
            dpr = float(dev.devicePixelRatioF()) if (dev is not None and hasattr(dev, "devicePixelRatioF")) else 1.0
            scaled = self._resolve_scaled_logo_pixmap(
                pm,
                max(12, metrics.tile_width - 2),
                max(10, metrics.tile_height - 2),
                dpr,
            )
            logical_sz = scaled.deviceIndependentSize()
            sw = int(round(logical_sz.width())) if logical_sz.width() > 0 else scaled.width()
            sh = int(round(logical_sz.height())) if logical_sz.height() > 0 else scaled.height()
            px = tile_rect.x() + (tile_rect.width() - sw) // 2
            py = tile_rect.y() + (tile_rect.height() - sh) // 2
            painter.drawPixmap(px, py, scaled)
        else:
            monogram = re.sub(r"\s+", "", str(getattr(row.channel, "name", "") or ""))[:2].upper() or "TV"
            mf = QFont(metrics.badge_font)
            painter.setFont(mf)
            painter.setPen(pal["monogram_fg"])
            painter.drawText(tile_rect, Qt.AlignCenter, monogram)

        # Star hit-zone on far right (pinned favorites get a high-contrast tonal star badge)
        star_rect = QRect(rect.right() - metrics.star_width, rect.top(), metrics.star_width, rect.height())
        if row.is_favorite:
            star_sz = min(metrics.star_width - 4, rect.height() - 10)
            star_pill = QRect(
                star_rect.center().x() - star_sz // 2,
                star_rect.center().y() - star_sz // 2,
                star_sz,
                star_sz,
            )
            painter.setBrush(pal["badge_fav_bg"])
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(star_pill, 5, 5)
            painter.setFont(metrics.star_font)
            painter.setPen(pal["badge_fav_fg"])
            painter.drawText(star_rect, Qt.AlignCenter, "★")
        else:
            painter.setFont(metrics.star_font)
            painter.setPen(pal["star_inactive_fg"])
            painter.drawText(star_rect, Qt.AlignCenter, "☆")

        right_edge = star_rect.left() - 4
        top_y = option.rect.top() + metrics.title_top
        badge_y = top_y + max(0, (metrics.top_slot_height - metrics.badge_height) // 2)
        badge_fm = QFontMetrics(metrics.badge_font)

        # Semantic green/amber/red measured latency badge or unprobed pill
        lat_spec = self.latency_badge_spec(row, pal)
        if lat_spec is not None and rect.width() >= 220:
            lat_text, _tier, lat_fg, lat_bg = lat_spec
            lat_w = badge_fm.horizontalAdvance(lat_text) + 2 * metrics.badge_pad_x
            if right_edge - lat_w > tile_rect.right() + 68:
                lat_rect = QRect(right_edge - lat_w, badge_y, lat_w, metrics.badge_height)
                painter.setBrush(lat_bg)
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(lat_rect, 4, 4)
                painter.setFont(metrics.badge_font)
                painter.setPen(lat_fg)
                painter.drawText(lat_rect, Qt.AlignCenter, lat_text)
                right_edge = lat_rect.left() - 5

        # Multi-source corner pill badge (e.g. "3源") before latency badge
        src_spec = self.source_badge_spec(row, pal)
        if src_spec is not None and rect.width() >= 210:
            src_text, src_fg, src_bg = src_spec
            sw = badge_fm.horizontalAdvance(src_text) + 2 * metrics.badge_pad_x
            if right_edge - sw > tile_rect.right() + 56:
                srect = QRect(right_edge - sw, badge_y, sw, metrics.badge_height)
                painter.setBrush(src_bg)
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(srect, 4, 4)
                painter.setFont(metrics.badge_font)
                painter.setPen(src_fg)
                painter.drawText(srect, Qt.AlignCenter, src_text)
                right_edge = srect.left() - 5

        # Optional 4K badge before source/latency badges
        res_low = str(row.resolution or "").lower()
        if "2160" in res_low or "4k" in res_low:
            bw = badge_fm.horizontalAdvance("4K") + 2 * metrics.badge_pad_x
            if right_edge - bw > tile_rect.right() + 56:
                brect = QRect(right_edge - bw, badge_y, bw, metrics.badge_height)
                painter.setBrush(pal["badge_4k_bg"])
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(brect, 4, 4)
                painter.setFont(metrics.badge_font)
                painter.setPen(pal["badge_4k_fg"])
                painter.drawText(brect, Qt.AlignCenter, "4K")
                right_edge = brect.left() - 5

        text_left = tile_rect.right() + 6
        text_width = max(40, right_edge - text_left)

        # Top text line: channel name + country (HiDPI-sized, never clips CJK glyphs)
        top_rect = QRect(text_left, top_y, text_width, metrics.top_slot_height)
        tf = QFont(metrics.title_font)
        tf.setWeight(QFont.DemiBold if row.is_active else QFont.Normal)
        painter.setFont(tf)
        painter.setPen(pal["dead_title_fg"] if (is_dead_row and not row.is_active) else pal["title_fg"])
        title_str = f"{row.channel.name} · {row.channel.country}" if row.channel.country else str(row.channel.name)
        elided_title = QFontMetrics(tf).elidedText(title_str, Qt.ElideRight, top_rect.width())
        painter.drawText(top_rect, Qt.AlignVCenter | Qt.AlignLeft, elided_title)

        # Second text line: dot-separated WCAG-safe metadata (分类 · 3源 · 本机实测 · EPG)
        meta_bits: list[str] = []
        cat_txt = str(row.category_label or "").strip()
        if cat_txt:
            meta_bits.append(cat_txt)
        if int(getattr(row, "line_count", 1) or 1) > 1:
            meta_bits.append(f"{int(row.line_count)}源")
        if int(getattr(row, "latency_ms", 0) or 0) > 0 and float(getattr(row, "tested_at", 0.0) or 0.0) > 0.0:
            meta_bits.append(LOCAL_MEASURED_LABEL)
        if row.requires_proxy:
            meta_bits.append("需代理")
        elif row.status_key == "youtube_live":
            meta_bits.append("原生直连")
        has_epg = bool(row.epg_now and row.epg_now != "暂无节目单")
        epg_next = str(getattr(row, "epg_next", "") or "").strip()
        if has_epg:
            meta_bits.append(row.epg_now)
        elif epg_next:
            meta_bits.append(f"即将：{epg_next}")
        sub_text = " · ".join(meta_bits) if meta_bits else "暂无节目单"

        epg_y = option.rect.top() + metrics.epg_top
        epg_text_right = star_rect.left() - 6
        rem_spec = self.remaining_badge_spec(row, pal)
        if rem_spec is not None:
            rem_rect = self.remaining_badge_rect(option.rect, row, metrics, spec=rem_spec)
            if rem_rect is not None:
                rem_text, _rem_mins, rem_fg, rem_bg = rem_spec
                painter.setBrush(rem_bg)
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(rem_rect, 4, 4)
                painter.setFont(metrics.badge_font)
                painter.setPen(rem_fg)
                painter.drawText(rem_rect, Qt.AlignCenter, rem_text)
                epg_text_right = rem_rect.left() - 6

        epg_rect = QRect(text_left, epg_y, max(40, epg_text_right - text_left), metrics.epg_height)
        painter.setFont(metrics.epg_font)
        painter.setPen(pal["epg_fg"] if (has_epg or meta_bits) else pal["epg_empty_fg"])
        elided_sub = QFontMetrics(metrics.epg_font).elidedText(sub_text, Qt.ElideRight, epg_rect.width())
        painter.drawText(epg_rect, Qt.AlignVCenter | Qt.AlignLeft, elided_sub)

        # Bottom subtle 2px elapsed EPG program progress bar when start/end timestamps or progress are available
        epg_prog = self.resolve_epg_progress(row)
        if 0.0 <= epg_prog <= 1.0:
            bar_rect = self.epg_progress_bar_rect(option.rect, metrics)
            painter.setPen(Qt.NoPen)
            painter.setBrush(pal["epg_progress_track"])
            painter.drawRoundedRect(bar_rect, 1, 1)
            fill_w = int(round(bar_rect.width() * epg_prog))
            if fill_w > 0:
                painter.setBrush(pal["epg_progress_fill"])
                painter.drawRoundedRect(
                    QRect(bar_rect.x(), bar_rect.y(), min(bar_rect.width(), max(2, fill_w)), bar_rect.height()),
                    1,
                    1,
                )

        painter.restore()


class VirtualChannelListView(QListView):
    """Drop-in virtualized QListView with QListWidget-compatible helper API and star click hit-test."""

    itemClicked = Signal(object)
    itemDoubleClicked = Signal(object)
    favorite_toggled = Signal(object)  # LiveChannel
    channel_hovered = Signal(object)   # LiveChannel
    channel_focused = Signal(object)   # LiveChannel
    zap_requested = Signal(int)        # -1 = previous channel, +1 = next channel

    def __init__(self, parent: QWidget | None = None, *, shared_model: LiveChannelListModel | None = None) -> None:
        super().__init__(parent)
        self._suppress_auto_scroll = False
        self._programmatic_scroll = False
        self._last_user_scroll_ts = 0.0
        self._compat_widgets: dict[int, QWidget] = {}
        self._last_hover_row = -1
        self._model = shared_model if shared_model is not None else LiveChannelListModel(self)
        self.setModel(self._model)
        self._delegate = LiveChannelDelegate(self)
        self.setItemDelegate(self._delegate)
        self.setUniformItemSizes(True)
        self.setMouseTracking(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListView.ScrollPerPixel)
        self.setSelectionMode(QListView.SingleSelection)
        self.verticalScrollBar().sliderPressed.connect(self._mark_user_scroll)
        self.verticalScrollBar().sliderMoved.connect(self._mark_user_scroll)
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def current_row_height(self) -> int:
        return self._delegate.compute_metrics(self.font()).row_height

    def apply_theme(self) -> None:
        self._theme_dirty = False
        self._applied_theme_sig = (studio_theme.name, studio_theme.accent_key)
        self._delegate.invalidate_theme_cache()
        row_h = self.current_row_height()
        vbar = self.verticalScrollBar()
        if vbar is not None:
            vbar.setSingleStep(row_h)
        self.scheduleDelayedItemsLayout()
        if self.viewport() is not None:
            self.viewport().update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if getattr(self, "_theme_dirty", False):
            self.apply_theme()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event is None:
            return
        et = event.type()
        if et == QEvent.Type.FontChange:
            if self.isVisible():
                self.apply_theme()
            else:
                self._theme_dirty = True
                self._delegate.invalidate_theme_cache()
        elif et in (QEvent.Type.StyleChange, QEvent.Type.PaletteChange):
            cur_sig = (studio_theme.name, studio_theme.accent_key)
            if cur_sig != getattr(self, "_applied_theme_sig", None):
                if self.isVisible():
                    self._applied_theme_sig = cur_sig
                    self._delegate.invalidate_theme_cache()
                    if self.viewport() is not None:
                        self.viewport().update()
                else:
                    self._theme_dirty = True
                    self._delegate.invalidate_theme_cache()

    @property
    def channel_model(self) -> LiveChannelListModel:
        return self._model

    def _mark_user_scroll(self, *_args) -> None:
        self._last_user_scroll_ts = time.monotonic()

    def is_user_browsing(self, *, window_sec: float = 4.0) -> bool:
        """True while the user has scrolled away from the top, is dragging the scrollbar, or just scrolled."""
        vbar = self.verticalScrollBar()
        if vbar is not None and (vbar.value() > 0 or vbar.isSliderDown()):
            return True
        return self._last_user_scroll_ts > 0.0 and (time.monotonic() - self._last_user_scroll_ts) < window_sec

    def reset_browsing_anchor(self) -> None:
        """Explicitly return scroll to top (used on user filter/region changes)."""
        self._last_user_scroll_ts = 0.0
        vbar = self.verticalScrollBar()
        if vbar is None:
            return
        self._programmatic_scroll = True
        prev_block = vbar.blockSignals(True)
        try:
            vbar.setValue(0)
        finally:
            vbar.blockSignals(prev_block)
            self._programmatic_scroll = False

    def scrollTo(self, index: QModelIndex, hint=QListView.EnsureVisible) -> None:  # noqa: N802
        if getattr(self, "_suppress_auto_scroll", False):
            return
        super().scrollTo(index, hint)

    def wheelEvent(self, event) -> None:  # noqa: N802
        if event is not None and (event.modifiers() & Qt.ControlModifier):
            dy = event.angleDelta().y()
            if dy == 0 and hasattr(event, "pixelDelta"):
                dy = event.pixelDelta().y()
            if dy != 0:
                self.zap_requested.emit(-1 if dy > 0 else 1)
                event.accept()
                return
        self._last_user_scroll_ts = time.monotonic()
        super().wheelEvent(event)

    def _clear_compat_widgets(self) -> None:
        if not self._compat_widgets:
            return
        widgets = list(self._compat_widgets.values())
        self._compat_widgets.clear()
        for w in widgets:
            if not _is_qt_valid(w):
                continue
            try:
                w.hide()
                w.setParent(None)
                w.deleteLater()
            except RuntimeError as exc:
                _LOG.debug("clear_compat_widgets failed: %s", exc)

    def _effective_row_pitch(self) -> int:
        if self._model.rowCount() >= 2:
            r0 = self.visualRect(self._model.index(0, 0))
            r1 = self.visualRect(self._model.index(1, 0))
            if r0.isValid() and r1.isValid() and r1.top() > r0.top():
                return int(r1.top() - r0.top())
        return self.current_row_height()

    def snapshot_scroll_state(self) -> tuple[int, str, int, int]:
        """Capture (vbar_px, top_visible_channel_key, top_row_y_offset, top_row_index) prior to a list update."""
        vbar = self.verticalScrollBar()
        val = int(vbar.value()) if vbar is not None else 0
        first_idx = self.indexAt(QPoint(4, 4))
        if first_idx.isValid():
            row_idx = int(first_idx.row())
            row = self._model.row_at(row_idx)
            anchor_key = str(getattr(row.channel, "key", "") or "") if row is not None else ""
            top_offset = int(self.visualRect(first_idx).top())
            return (val, anchor_key, top_offset, row_idx)
        return (val, "", 0, -1)

    def restore_scroll_state(self, state: tuple[int, str, int] | tuple[int, str, int, int]) -> None:
        """Restore vertical scroll position anchored to the previously top-visible channel."""
        vbar = self.verticalScrollBar()
        if vbar is None:
            return
        if vbar.maximum() == 0 and self._model.rowCount() > 0:
            self.doItemsLayout()
        if len(state) >= 4:
            saved_val, anchor_key, top_offset, saved_idx = state[0], state[1], state[2], state[3]
        else:
            saved_val, anchor_key, top_offset = state[0], state[1], state[2]
            saved_idx = -1
        pitch = self._effective_row_pitch()
        target_val = 0
        if saved_val > 0:
            if anchor_key:
                idx = self._model.row_index_for_key(anchor_key)
                if idx >= 0:
                    if self.verticalScrollMode() == QListView.ScrollPerPixel:
                        if saved_idx >= 0:
                            if idx == saved_idx:
                                target_val = saved_val
                            else:
                                target_val = max(0, saved_val + (idx - saved_idx) * pitch)
                        else:
                            target_val = max(0, idx * pitch - top_offset)
                    else:
                        target_val = idx
                else:
                    target_val = saved_val
            else:
                target_val = saved_val
            target_val = max(0, min(target_val, int(vbar.maximum())))
        self._programmatic_scroll = True
        prev_block = vbar.blockSignals(True)
        try:
            if vbar.value() != target_val:
                vbar.setValue(target_val)
        finally:
            vbar.blockSignals(prev_block)
            self._programmatic_scroll = False

    def _apply_model_update(
        self,
        *,
        apply_fn: Callable[[], bool] | None,
        selected_key: str = "",
        preserve_scroll: bool = True,
        scroll_to_selected: bool = False,
        update_model: bool = True,
    ) -> None:
        self._clear_compat_widgets()
        scroll_state = self.snapshot_scroll_state() if preserve_scroll else (0, "", 0, -1)
        saved_vbar_val = scroll_state[0]
        cur_row = self.currentRow()
        prev_current_key = self._model.key_at(cur_row) if cur_row >= 0 else ""

        reset_occurred = False
        vbar = self.verticalScrollBar()
        lock_in_place = bool(preserve_scroll and not scroll_to_selected and vbar is not None)
        self._suppress_auto_scroll = not scroll_to_selected
        try:
            if update_model and callable(apply_fn):
                reset_occurred = bool(apply_fn())
            if reset_occurred or not preserve_scroll:
                self._last_hover_row = -1

            target_key = selected_key or (prev_current_key if preserve_scroll else "")
            matched_idx = self._model.row_index_for_key(target_key) if target_key else -1

            if matched_idx >= 0:
                if reset_occurred or self.currentRow() != matched_idx:
                    self.setCurrentRow(matched_idx)
            elif self._model.rowCount() > 0:
                at_top = vbar is None or (saved_vbar_val == 0 and not vbar.isSliderDown())
                if not preserve_scroll or (at_top and self.currentRow() < 0):
                    self.setCurrentRow(0)
        finally:
            self._suppress_auto_scroll = False

        if scroll_to_selected and selected_key:
            sel_idx = self._model.row_index_for_key(selected_key)
            if sel_idx >= 0:
                self.scrollTo(self._model.index(sel_idx, 0), QListView.PositionAtCenter)
        elif preserve_scroll:
            if not reset_occurred and lock_in_place and vbar is not None:
                if vbar.value() != saved_vbar_val:
                    self._programmatic_scroll = True
                    prev_block = vbar.blockSignals(True)
                    try:
                        vbar.setValue(max(0, min(saved_vbar_val, int(vbar.maximum()))))
                    finally:
                        vbar.blockSignals(prev_block)
                        self._programmatic_scroll = False
            elif reset_occurred or (vbar is not None and vbar.value() != saved_vbar_val):
                self.restore_scroll_state(scroll_state)
        else:
            self.reset_browsing_anchor()

    def set_rows(
        self,
        rows: list[VirtualChannelRow],
        selected_key: str = "",
        *,
        preserve_scroll: bool = True,
        scroll_to_selected: bool = False,
        update_model: bool = True,
    ) -> None:
        self._apply_model_update(
            apply_fn=lambda: self._model.set_rows(rows),
            selected_key=selected_key,
            preserve_scroll=preserve_scroll,
            scroll_to_selected=scroll_to_selected,
            update_model=update_model,
        )

    def set_virtual_channels(
        self,
        channels: Sequence[object],
        row_factory: Callable[[int, object], VirtualChannelRow],
        selected_key: str = "",
        *,
        preserve_scroll: bool = True,
        scroll_to_selected: bool = False,
        update_model: bool = True,
        row_keys: Sequence[str] | None = None,
    ) -> None:
        self._apply_model_update(
            apply_fn=lambda: self._model.set_virtual_channels(channels, row_factory, row_keys=row_keys),
            selected_key=selected_key,
            preserve_scroll=preserve_scroll,
            scroll_to_selected=scroll_to_selected,
            update_model=update_model,
        )

    def visible_row_range(self) -> tuple[int, int]:
        """Return inclusive ``(first_row, last_row)`` currently intersecting the viewport, or ``(-1, -1)``."""
        total = self._model.rowCount()
        if total <= 0:
            return (-1, -1)
        vp = self.viewport()
        if vp is None:
            return (-1, -1)
        vp_rect = vp.rect()
        vp_h = vp_rect.height()
        if vp_h <= 0:
            return (-1, -1)
        top_idx = self.indexAt(QPoint(4, 1))
        if not top_idx.isValid():
            top_idx = self.indexAt(QPoint(4, min(4, max(0, vp_h - 1))))
        if top_idx.isValid():
            first_row = int(top_idx.row())
            bot_idx = self.indexAt(QPoint(4, max(1, vp_h - 2)))
            last_row = int(bot_idx.row()) if bot_idx.isValid() else (total - 1)
            return (max(0, first_row), min(total - 1, max(first_row, last_row)))
        vbar = self.verticalScrollBar()
        scroll_px = int(vbar.value()) if vbar is not None else 0
        pitch = max(1, self._effective_row_pitch())
        first_row = max(0, min(total - 1, scroll_px // pitch))
        vis_count = max(1, (vp_h + pitch - 1) // pitch + 1)
        last_row = min(total - 1, first_row + vis_count - 1)
        return (first_row, last_row)

    def visible_channel_keys(self) -> list[str]:
        """Return channel keys for rows currently visible in the viewport."""
        first_row, last_row = self.visible_row_range()
        if first_row < 0 or last_row < first_row:
            return []
        keys: list[str] = []
        for idx in range(first_row, last_row + 1):
            k = self._model.key_at(idx)
            if k:
                keys.append(k)
        return keys

    def refresh_visible_epg_ticks(self, epg_snapshots: Mapping[str, object] | None) -> int:
        """Repaint visible rows' EPG progress bars and remaining-minute badges in place with zero scroll jump."""
        if not epg_snapshots or self._model.rowCount() <= 0:
            return 0
        first_row, last_row = self.visible_row_range()
        if first_row < 0 or last_row < first_row:
            return 0

        vbar = self.verticalScrollBar()
        saved_vbar = int(vbar.value()) if vbar is not None else 0
        visible_indices = range(first_row, last_row + 1)

        prev_suppress = self._suppress_auto_scroll
        self._suppress_auto_scroll = True
        try:
            updated_rows = self._model.apply_epg_ticks_for_rows(visible_indices, epg_snapshots)
        finally:
            self._suppress_auto_scroll = prev_suppress

        if updated_rows:
            vp = self.viewport()
            if vp is not None:
                dirty_rect = QRect()
                for row_idx in updated_rows:
                    r = self.visualRect(self._model.index(row_idx, 0))
                    if r.isValid():
                        dirty_rect = r if dirty_rect.isNull() else dirty_rect.united(r)
                if not dirty_rect.isNull():
                    vp.update(dirty_rect)
                else:
                    vp.update()

        if vbar is not None and int(vbar.value()) != saved_vbar:
            self._programmatic_scroll = True
            prev_block = vbar.blockSignals(True)
            try:
                vbar.setValue(max(0, min(saved_vbar, int(vbar.maximum()))))
            finally:
                vbar.blockSignals(prev_block)
                self._programmatic_scroll = False

        return len(updated_rows)

    def clear(self) -> None:
        self._clear_compat_widgets()
        self._last_hover_row = -1
        self._model.set_rows([])

    def count(self) -> int:
        return self._model.rowCount()

    def currentRow(self) -> int:  # noqa: N802
        idx = self.currentIndex()
        return idx.row() if idx.isValid() else -1

    def setCurrentRow(self, row: int) -> None:  # noqa: N802
        if 0 <= row < self.count():
            self.setCurrentIndex(self._model.index(row, 0))
        else:
            self.clearSelection()

    def item(self, row: int) -> _VirtualItemProxy | None:
        r = self._model.row_at(row)
        return _VirtualItemProxy(row, r) if r is not None else None

    def currentItem(self) -> _VirtualItemProxy | None:  # noqa: N802
        return self.item(self.currentRow())

    def setCurrentItem(self, proxy: _VirtualItemProxy | None) -> None:  # noqa: N802
        if proxy is not None:
            self.setCurrentRow(proxy._row_index)

    def itemWidget(self, proxy: _VirtualItemProxy | None) -> QWidget | None:  # noqa: N802
        """On-demand compatibility shim for tests inspecting QLabel text/toolTip."""
        if proxy is None:
            return None
        w = self._compat_widgets.get(proxy._row_index)
        if w is None:
            w = QWidget(self)
            w.hide()
            lbl = QLabel(proxy._row.display_text, w)
            lbl.setToolTip(proxy._row.tooltip)
            self._compat_widgets[proxy._row_index] = w
        return w

    def _is_star_hit(self, pos: QPoint, index: QModelIndex) -> bool:
        rect = self.visualRect(index)
        star_w = self._delegate.compute_metrics(self.font()).star_width
        return pos.x() >= rect.right() - star_w - 4

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        idx = self.indexAt(pos)
        if idx.isValid():
            if idx.row() != self._last_hover_row:
                self._last_hover_row = idx.row()
                row = self._model.row_at(idx.row())
                if row is not None:
                    self.channel_hovered.emit(row.channel)
        else:
            self._last_hover_row = -1
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._last_hover_row = -1
        super().leaveEvent(event)

    def currentChanged(self, current: QModelIndex, previous: QModelIndex) -> None:  # noqa: N802
        super().currentChanged(current, previous)
        if current.isValid():
            row = self._model.row_at(current.row())
            if row is not None:
                self.channel_focused.emit(row.channel)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            idx = self.indexAt(pos)
            if idx.isValid():
                row = self._model.row_at(idx.row())
                if row is not None and self._is_star_hit(pos, idx):
                    self.setCurrentRow(idx.row())
                    self.favorite_toggled.emit(row.channel)
                    event.accept()
                    return
                super().mousePressEvent(event)
                proxy = self.item(idx.row())
                if proxy is not None:
                    self.itemClicked.emit(proxy)
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            idx = self.indexAt(pos)
            if idx.isValid() and not self._is_star_hit(pos, idx):
                proxy = self.item(idx.row())
                if proxy is not None:
                    self.itemDoubleClicked.emit(proxy)
                    event.accept()
                    return
        super().mouseDoubleClickEvent(event)
