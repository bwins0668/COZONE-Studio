"""6-Family x 24 Full-Genre dynamic exploration matrix widget for the music hub."""
from __future__ import annotations

from dataclasses import dataclass
import importlib
from typing import Any, Sequence

from PySide6.QtCore import QEvent, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeyEvent, QMouseEvent, QPainter, QPainterPath
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .theme import (
    ensure_wcag_contrast,
    resolve_studio_theme,
    resolved_tokens,
    studio_theme,
)
from .widgets import FlowLayout, _bind_theme_changed

ALL_FAMILY_ID = "all"
HIRES_BADGE_TEXT = "Hi-Res 推荐"
RADIO_BUTTON_TEXT = "▶ 电台"
RADIO_BUTTON_TOOLTIP = "开启曲风无损电台"
EXPAND_ALL_TEXT = "展开全部 24 曲风"
COLLAPSE_TEXT = "精简展示"
EXPAND_TOGGLE_TOOLTIP = "切换展开全部曲风"

_HIRES_RECOMMENDED_GENRES: frozenset[str] = frozenset(
    {
        "classical",
        "jazz_blues",
        "audiophile_vocal",
        "chamber_solo",
        "live_soundboard",
    }
)

_COLLAPSED_FEATURED_IDS: tuple[str, ...] = (
    "cpop",
    "cantopop",
    "classical",
    "jazz_blues",
    "audiophile_vocal",
    "rock_metal",
    "folk_acoustic",
    "guofeng_folk",
)


@dataclass(frozen=True)
class MatrixFamilyEntry:
    """Display metadata for a top-level genre family tab."""

    family_id: str
    title_zh: str
    subtitle_zh: str
    genre_ids: tuple[str, ...]
    tooltip: str


@dataclass(frozen=True)
class MatrixGenreEntry:
    """Display metadata for one of the 24 full-catalog music genres."""

    genre_id: str
    family_id: str
    title_zh: str
    short_label: str
    subtitle_zh: str
    hifi_affinity: float

    @property
    def is_hires_recommended(self) -> bool:
        return self.genre_id in _HIRES_RECOMMENDED_GENRES or self.hifi_affinity >= 0.90


GENRE_FAMILIES_FALLBACK: tuple[MatrixFamilyEntry, ...] = (
    MatrixFamilyEntry(
        family_id="pop_region",
        title_zh="流行与地区",
        subtitle_zh="华语、粤语、欧美与日韩独立",
        genre_ids=("cpop", "cantopop", "western_pop", "jpop", "kpop", "indie"),
        tooltip="筛选流行与地区曲风",
    ),
    MatrixFamilyEntry(
        family_id="hifi_instrumental",
        title_zh="发烧与器乐",
        subtitle_zh="古典、爵士、人声试音与现场",
        genre_ids=(
            "classical",
            "jazz_blues",
            "audiophile_vocal",
            "new_age_ambient",
            "chamber_solo",
            "live_soundboard",
        ),
        tooltip="筛选发烧与器乐曲风",
    ),
    MatrixFamilyEntry(
        family_id="rock_groove",
        title_zh="摇滚与律动",
        subtitle_zh="摇滚、民谣、灵魂乐与电子",
        genre_ids=(
            "rock_metal",
            "folk_acoustic",
            "rnb_soul",
            "hiphop",
            "edm_synthwave",
            "city_pop_funk",
        ),
        tooltip="筛选摇滚与律动曲风",
    ),
    MatrixFamilyEntry(
        family_id="eastern_screen",
        title_zh="国风与银幕",
        subtitle_zh="国风民乐、原声配乐与播客",
        genre_ids=(
            "guofeng_folk",
            "gufeng_opera",
            "ost_score",
            "acg_anime",
            "game_ost",
            "podcast",
        ),
        tooltip="筛选国风与银幕曲风",
    ),
)

ALL_24_GENRES_FALLBACK: tuple[MatrixGenreEntry, ...] = (
    # pop_region (6)
    MatrixGenreEntry("cpop", "pop_region", "华语流行", "华语", "国语金曲 · 新声代", 0.62),
    MatrixGenreEntry("cantopop", "pop_region", "粤语港乐", "粤语", "港乐经典 · 醇厚声线", 0.74),
    MatrixGenreEntry("western_pop", "pop_region", "欧美流行", "欧美", "公告牌热单 · 制作精良", 0.68),
    MatrixGenreEntry("jpop", "pop_region", "J-Pop 日音", "日音", "日系编曲 · 细腻清透", 0.72),
    MatrixGenreEntry("kpop", "pop_region", "K-Pop 韩流", "韩流", "舞曲节拍 · 层次分明", 0.60),
    MatrixGenreEntry("indie", "pop_region", "独立音乐", "独立", "独立乐队 · 另类之声", 0.70),
    # hifi_instrumental (6)
    MatrixGenreEntry("classical", "hifi_instrumental", "古典交响", "古典", "管弦编制 · 宽广声场", 0.98),
    MatrixGenreEntry("jazz_blues", "hifi_instrumental", "爵士蓝调", "爵士", "钢琴萨克斯 · 真实临场", 0.95),
    MatrixGenreEntry("audiophile_vocal", "hifi_instrumental", "发烧人声", "人声", "近场结像 · 试音人声", 0.96),
    MatrixGenreEntry("new_age_ambient", "hifi_instrumental", "纯音新世纪", "纯音", "氛围冥想 · 空灵器乐", 0.86),
    MatrixGenreEntry("chamber_solo", "hifi_instrumental", "室内乐独奏", "室内乐", "弦乐独奏 · 泛音清晰", 0.97),
    MatrixGenreEntry("live_soundboard", "hifi_instrumental", "现场无损", "现场", "不插电实录 · 动态饱满", 0.94),
    # rock_groove (6)
    MatrixGenreEntry("rock_metal", "rock_groove", "摇滚金属", "摇滚", "电吉他失真 · 鼓点力量", 0.76),
    MatrixGenreEntry("folk_acoustic", "rock_groove", "民谣原声", "民谣", "木吉他弹唱 · 温暖自然", 0.82),
    MatrixGenreEntry("rnb_soul", "rock_groove", "R&B 灵魂乐", "R&B", "转音律动 · 低频弹性", 0.78),
    MatrixGenreEntry("hiphop", "rock_groove", "说唱嘻哈", "说唱", "节拍韵律 · 强力低音", 0.64),
    MatrixGenreEntry("edm_synthwave", "rock_groove", "电子合成器", "电子", "合成音色 · 空间纵深", 0.75),
    MatrixGenreEntry("city_pop_funk", "rock_groove", "City Pop 放克", "放克", "都市复古 · 贝斯律动", 0.80),
    # eastern_screen (6)
    MatrixGenreEntry("guofeng_folk", "eastern_screen", "国风民乐", "民乐", "古筝二胡 · 丝竹雅韵", 0.88),
    MatrixGenreEntry("gufeng_opera", "eastern_screen", "古风戏腔", "戏腔", "国韵唱腔 · 诗意编曲", 0.74),
    MatrixGenreEntry("ost_score", "eastern_screen", "影视原声", "影视", "银幕配乐 · 恢弘主题", 0.88),
    MatrixGenreEntry("acg_anime", "eastern_screen", "ACG 动漫", "动漫", "番剧主题 · 抒情与燃曲", 0.66),
    MatrixGenreEntry("game_ost", "eastern_screen", "游戏交响", "游戏", "交响织体 · 史诗原声", 0.86),
    MatrixGenreEntry("podcast", "eastern_screen", "有声播客", "播客", "人文对谈 · 清晰人声", 0.40),
)

_CANONICAL_FAMILY_IDS: tuple[str, ...] = tuple(f.family_id for f in GENRE_FAMILIES_FALLBACK)
_FALLBACK_FAMILY_BY_GENRE: dict[str, str] = {g.genre_id: g.family_id for g in ALL_24_GENRES_FALLBACK}
_FALLBACK_GENRE_BY_ID: dict[str, MatrixGenreEntry] = {g.genre_id: g for g in ALL_24_GENRES_FALLBACK}
_FALLBACK_FAMILY_BY_ID: dict[str, MatrixFamilyEntry] = {f.family_id: f for f in GENRE_FAMILIES_FALLBACK}


def _safe_tooltip(text: str, default: str) -> str:
    clean = str(text or "").strip()
    if not clean:
        return default
    compact = "".join(clean.split())
    if len(compact) <= 20:
        return clean
    return default


def _load_genre_catalog() -> tuple[tuple[MatrixFamilyEntry, ...], tuple[MatrixGenreEntry, ...]]:
    """Lazy-import ALL_24_GENRES & GENRE_FAMILIES from music_genre_taxonomy with exact fallback."""
    try:
        _tax = importlib.import_module("cozone.core.music_genre_taxonomy")
    except Exception:
        return GENRE_FAMILIES_FALLBACK, ALL_24_GENRES_FALLBACK

    raw_genres = getattr(_tax, "ALL_24_GENRES", None)
    raw_families = getattr(_tax, "GENRE_FAMILIES", None)
    if not isinstance(raw_genres, Sequence) or not raw_genres:
        return GENRE_FAMILIES_FALLBACK, ALL_24_GENRES_FALLBACK

    parsed_genres: list[MatrixGenreEntry] = []
    seen_ids: set[str] = set()
    for item in raw_genres:
        gid = str(getattr(item, "genre_id", "") or "").strip()
        if not gid or gid in seen_ids:
            continue
        seen_ids.add(gid)
        fb = _FALLBACK_GENRE_BY_ID.get(gid)
        raw_fid = str(getattr(item, "family_id", "") or "").strip()
        fid = raw_fid if raw_fid in _FALLBACK_FAMILY_BY_ID else _FALLBACK_FAMILY_BY_GENRE.get(gid, "pop_region")
        title_zh = str(getattr(item, "title_zh", "") or (fb.title_zh if fb else gid)).strip()
        short_label = str(getattr(item, "short_label", "") or (fb.short_label if fb else title_zh[:4])).strip()
        subtitle_zh = str(getattr(item, "subtitle_zh", "") or (fb.subtitle_zh if fb else "")).strip()
        try:
            affinity = float(getattr(item, "hifi_affinity", fb.hifi_affinity if fb else 0.7))
        except (TypeError, ValueError):
            affinity = fb.hifi_affinity if fb else 0.7
        parsed_genres.append(
            MatrixGenreEntry(
                genre_id=gid,
                family_id=fid,
                title_zh=title_zh,
                short_label=short_label,
                subtitle_zh=subtitle_zh,
                hifi_affinity=max(0.0, min(1.0, affinity)),
            )
        )

    if len(parsed_genres) < len(ALL_24_GENRES_FALLBACK):
        for fb in ALL_24_GENRES_FALLBACK:
            if fb.genre_id not in seen_ids:
                parsed_genres.append(fb)
                seen_ids.add(fb.genre_id)

    family_meta_by_id: dict[str, Any] = {}
    if isinstance(raw_families, Sequence):
        for fam in raw_families:
            fid = str(getattr(fam, "family_id", "") or "").strip()
            if fid in _FALLBACK_FAMILY_BY_ID:
                family_meta_by_id[fid] = fam

    genres_by_family: dict[str, list[str]] = {fid: [] for fid in _CANONICAL_FAMILY_IDS}
    for g in parsed_genres:
        genres_by_family.setdefault(g.family_id, []).append(g.genre_id)

    parsed_families: list[MatrixFamilyEntry] = []
    for fb_fam in GENRE_FAMILIES_FALLBACK:
        raw_fam = family_meta_by_id.get(fb_fam.family_id)
        title_zh = str(getattr(raw_fam, "title_zh", "") or fb_fam.title_zh).strip()
        subtitle_zh = str(getattr(raw_fam, "subtitle_zh", "") or fb_fam.subtitle_zh).strip()
        gids = tuple(genres_by_family.get(fb_fam.family_id, ()))
        if not gids:
            gids = fb_fam.genre_ids
        parsed_families.append(
            MatrixFamilyEntry(
                family_id=fb_fam.family_id,
                title_zh=title_zh,
                subtitle_zh=subtitle_zh,
                genre_ids=gids,
                tooltip=_safe_tooltip(f"筛选{title_zh}曲风", fb_fam.tooltip),
            )
        )

    return tuple(parsed_families), tuple(parsed_genres)


def _resolve_matrix_palette(theme_key: str | None = None) -> dict[str, str]:
    """Resolve WCAG 2.1 (>= 4.5:1) semantic color tokens for the active or requested theme."""
    resolved_key = resolve_studio_theme(theme_key) if theme_key else studio_theme.name
    t = resolved_tokens(resolved_key, studio_theme.accent_key)

    root_bg = t["surface"]
    root_border = t["border"]
    card_bg = t["card"]
    card_hover_bg = t["hover"]
    card_active_bg = t["sel"]
    card_border = t["border"]
    card_border_hover = t["border_strong"]
    card_border_active = t["accent"]

    tab_bg = t["card2"]
    tab_hover_bg = t["hover"]
    tab_active_bg = t["accent"]
    expand_bg = t["card2"]
    expand_hover_bg = t["hover"]

    badge_bg = t["warn_bg"]
    badge_active_bg = t["card2"]
    radio_bg = t["card2"]
    radio_hover_bg = t["accent"]
    radio_active_bg = t["accent"]

    header_fg = ensure_wcag_contrast(t["text"], root_bg, min_ratio=4.6)
    caption_fg = ensure_wcag_contrast(t["muted"], root_bg, min_ratio=4.6)
    tab_fg = ensure_wcag_contrast(t["muted"], (tab_bg, tab_hover_bg), min_ratio=4.6)
    tab_hover_fg = ensure_wcag_contrast(t["text"], tab_hover_bg, min_ratio=4.6)
    tab_active_fg = ensure_wcag_contrast(t["accent_fg"], tab_active_bg, min_ratio=4.6)
    expand_fg = ensure_wcag_contrast(t["text"], (expand_bg, expand_hover_bg), min_ratio=4.6)

    card_title_fg = ensure_wcag_contrast(t["text"], (card_bg, card_hover_bg), min_ratio=4.6)
    card_sub_fg = ensure_wcag_contrast(t["muted"], (card_bg, card_hover_bg), min_ratio=4.6)
    card_active_title_fg = ensure_wcag_contrast(t["text"], card_active_bg, min_ratio=4.6)
    card_active_sub_fg = ensure_wcag_contrast(t["muted"], card_active_bg, min_ratio=4.6)

    badge_fg = ensure_wcag_contrast(t["warn"], (badge_bg, badge_active_bg), min_ratio=4.6)
    badge_border = t["border_strong"]

    radio_fg = ensure_wcag_contrast(t["text"], radio_bg, min_ratio=4.6)
    radio_hover_fg = ensure_wcag_contrast(t["accent_fg"], radio_hover_bg, min_ratio=4.6)
    radio_active_fg = ensure_wcag_contrast(t["accent_fg"], radio_active_bg, min_ratio=4.6)

    return {
        "theme_key": resolved_key,
        "root_bg": root_bg,
        "root_border": root_border,
        "header_fg": header_fg,
        "caption_fg": caption_fg,
        "tab_bg": tab_bg,
        "tab_hover_bg": tab_hover_bg,
        "tab_fg": tab_fg,
        "tab_hover_fg": tab_hover_fg,
        "tab_active_bg": tab_active_bg,
        "tab_active_fg": tab_active_fg,
        "tab_border": t["border"],
        "expand_bg": expand_bg,
        "expand_hover_bg": expand_hover_bg,
        "expand_fg": expand_fg,
        "expand_border": t["border_strong"],
        "card_bg": card_bg,
        "card_hover_bg": card_hover_bg,
        "card_active_bg": card_active_bg,
        "card_border": card_border,
        "card_border_hover": card_border_hover,
        "card_border_active": card_border_active,
        "card_title_fg": card_title_fg,
        "card_sub_fg": card_sub_fg,
        "card_active_title_fg": card_active_title_fg,
        "card_active_sub_fg": card_active_sub_fg,
        "badge_bg": badge_bg,
        "badge_active_bg": badge_active_bg,
        "badge_fg": badge_fg,
        "badge_border": badge_border,
        "radio_bg": radio_bg,
        "radio_hover_bg": radio_hover_bg,
        "radio_active_bg": radio_active_bg,
        "radio_fg": radio_fg,
        "radio_hover_fg": radio_hover_fg,
        "radio_active_fg": radio_active_fg,
        "radio_border": t["border_strong"],
    }


def _scaled_font(base: QFont, *, scale: float = 1.0, weight: QFont.Weight | None = None) -> QFont:
    font = QFont(base)
    pt = base.pointSizeF()
    if pt > 0:
        font.setPointSizeF(round(max(6.5, pt * scale), 2))
    else:
        px = base.pixelSize()
        if px > 0:
            font.setPixelSize(max(9, int(round(px * scale))))
    if weight is not None:
        font.setWeight(weight)
    return font


class GenrePillCard(QFrame):
    """Interactive genre pill card with title, subtitle, optional Hi-Res badge, and radio CTA."""

    clicked = Signal(str)
    radio_requested = Signal(str)

    def __init__(self, spec: MatrixGenreEntry, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._spec = spec
        self._active = False
        self._ideal_min_width: int = 204
        self._palette: dict[str, str] = _resolve_matrix_palette()
        self.setObjectName("genreCard")
        self.setProperty("genreId", spec.genre_id)
        self.setProperty("active", False)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        self.setAccessibleName(f"{spec.title_zh} 曲风卡片")
        self.setToolTip(_safe_tooltip(f"筛选{spec.title_zh}", "筛选该曲风"))

        root = QVBoxLayout(self)
        root.setContentsMargins(13, 10, 11, 10)
        root.setSpacing(6)
        self._root_layout = root

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)

        self.title_label = QLabel(spec.title_zh, self)
        self.title_label.setObjectName("genreCardTitle")
        self.title_label.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        self.title_label.setMinimumWidth(0)
        self.title_label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        self.title_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        top_row.addWidget(self.title_label, 1)

        self.hires_badge = QLabel(HIRES_BADGE_TEXT, self)
        self.hires_badge.setObjectName("genreCardBadge")
        self.hires_badge.setAlignment(Qt.AlignCenter)
        self.hires_badge.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.hires_badge.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.hires_badge.setVisible(spec.is_hires_recommended)
        top_row.addWidget(self.hires_badge, 0, Qt.AlignVCenter)

        root.addLayout(top_row)

        bot_row = QHBoxLayout()
        bot_row.setContentsMargins(0, 0, 0, 0)
        bot_row.setSpacing(8)

        self.subtitle_label = QLabel(spec.subtitle_zh, self)
        self.subtitle_label.setObjectName("genreCardSub")
        self.subtitle_label.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        self.subtitle_label.setMinimumWidth(0)
        self.subtitle_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        self.subtitle_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        bot_row.addWidget(self.subtitle_label, 1)

        self.radio_btn = QPushButton(RADIO_BUTTON_TEXT, self)
        self.radio_btn.setObjectName("genreRadioBtn")
        self.radio_btn.setCursor(Qt.PointingHandCursor)
        self.radio_btn.setFocusPolicy(Qt.StrongFocus)
        self.radio_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.radio_btn.setToolTip(RADIO_BUTTON_TOOLTIP)
        self.radio_btn.setAccessibleName(f"开启{spec.title_zh}无损电台")
        self.radio_btn.clicked.connect(self._on_radio_clicked)
        bot_row.addWidget(self.radio_btn, 0, Qt.AlignVCenter)

        root.addLayout(bot_row)

        self._sync_fonts_and_metrics(self.font())
        self.apply_palette(self._palette)

    @property
    def spec(self) -> MatrixGenreEntry:
        return self._spec

    def is_active(self) -> bool:
        return self._active

    def set_active(self, active: bool) -> None:
        flag = bool(active)
        if self._active == flag:
            return
        self._active = flag
        self.setProperty("active", flag)
        self.apply_palette(self._palette)
        self.update()

    def sync_base_font(self, base_font: QFont) -> None:
        """Apply scaled child fonts and recompute zero-clip QFontMetrics minimums."""
        self._sync_fonts_and_metrics(base_font)

    def _sync_fonts_and_metrics(self, base_font: QFont) -> None:
        title_font = _scaled_font(base_font, scale=1.06, weight=QFont.Weight.DemiBold)
        sub_font = _scaled_font(base_font, scale=0.88, weight=QFont.Weight.Normal)
        badge_font = _scaled_font(base_font, scale=0.80, weight=QFont.Weight.DemiBold)
        btn_font = _scaled_font(base_font, scale=0.86, weight=QFont.Weight.DemiBold)

        self.title_label.setFont(title_font)
        self.subtitle_label.setFont(sub_font)
        self.hires_badge.setFont(badge_font)
        self.radio_btn.setFont(btn_font)

        fm_base = QFontMetrics(base_font)
        fm_title = QFontMetrics(title_font)
        fm_sub = QFontMetrics(sub_font)
        fm_badge = QFontMetrics(badge_font)
        fm_btn = QFontMetrics(btn_font)

        title_h = fm_title.height() + 4
        sub_h = fm_sub.height() + 4
        badge_h = max(22, fm_badge.height() + 8)
        badge_w = fm_badge.horizontalAdvance(HIRES_BADGE_TEXT) + 14
        btn_h = max(26, fm_btn.height() + 10)
        btn_w = fm_btn.horizontalAdvance(RADIO_BUTTON_TEXT) + 18

        self.title_label.setMinimumHeight(title_h)
        self.subtitle_label.setMinimumHeight(sub_h)
        self.hires_badge.setMinimumHeight(badge_h)
        self.hires_badge.setMinimumWidth(badge_w)
        self.radio_btn.setMinimumHeight(btn_h)
        self.radio_btn.setMinimumWidth(btn_w)

        margins = self._root_layout.contentsMargins()
        v_gap = self._root_layout.spacing()
        row1_h = max(title_h, badge_h if self._spec.is_hires_recommended else title_h)
        row2_h = max(sub_h, btn_h)
        content_h = margins.top() + row1_h + v_gap + row2_h + margins.bottom()
        min_h = max(fm_base.height() * 2 + 24, fm_title.height() * 2 + 20, content_h)
        self.setMinimumHeight(min_h)

        title_w = fm_title.horizontalAdvance(self._spec.title_zh)
        top_w = title_w + (badge_w + 8 if self._spec.is_hires_recommended else 0)
        min_sub_w = fm_sub.horizontalAdvance(self._spec.subtitle_zh[:6])
        bot_w = min_sub_w + btn_w + 10
        self._ideal_min_width = max(204, margins.left() + max(top_w, bot_w) + margins.right())
        self.setMinimumWidth(0)
        self._update_subtitle_elide()
        self.updateGeometry()

    def ideal_min_width(self) -> int:
        return self._ideal_min_width

    def _update_subtitle_elide(self) -> None:
        fm_sub = QFontMetrics(self.subtitle_label.font())
        margins = self._root_layout.contentsMargins()
        btn_w = max(self.radio_btn.minimumWidth(), self.radio_btn.sizeHint().width())
        avail = self.width() - margins.left() - margins.right() - btn_w - 10
        if avail >= 40:
            self.subtitle_label.setText(fm_sub.elidedText(self._spec.subtitle_zh, Qt.ElideRight, avail))
        else:
            self.subtitle_label.setText(self._spec.subtitle_zh)

    def apply_palette(self, pal: dict[str, str]) -> None:
        self._palette = dict(pal)
        bg = pal["card_active_bg"] if self._active else pal["card_bg"]
        border = pal["card_border_active"] if self._active else pal["card_border"]
        border_w = "1.5px" if self._active else "1px"
        title_fg = pal["card_active_title_fg"] if self._active else pal["card_title_fg"]
        sub_fg = pal["card_active_sub_fg"] if self._active else pal["card_sub_fg"]
        badge_bg = pal["badge_active_bg"] if self._active else pal["badge_bg"]
        radio_bg = pal["radio_active_bg"] if self._active else pal["radio_bg"]
        radio_fg = pal["radio_active_fg"] if self._active else pal["radio_fg"]
        radio_border = pal["card_border_active"] if self._active else pal["radio_border"]

        self.setStyleSheet(
            f"""
            QFrame#genreCard {{
                background: {bg};
                border: {border_w} solid {border};
                border-radius: 10px;
            }}
            QFrame#genreCard:hover {{
                background: {pal['card_active_bg'] if self._active else pal['card_hover_bg']};
                border-color: {pal['card_border_active'] if self._active else pal['card_border_hover']};
            }}
            QLabel#genreCardTitle {{
                color: {title_fg};
                background: transparent;
                border: none;
            }}
            QLabel#genreCardSub {{
                color: {sub_fg};
                background: transparent;
                border: none;
            }}
            QLabel#genreCardBadge {{
                background: {badge_bg};
                color: {pal['badge_fg']};
                border: 1px solid {pal['badge_border']};
                border-radius: 6px;
                padding: 1px 6px;
            }}
            QPushButton#genreRadioBtn {{
                background: {radio_bg};
                color: {radio_fg};
                border: 1px solid {radio_border};
                border-radius: 7px;
                padding: 2px 8px;
            }}
            QPushButton#genreRadioBtn:hover {{
                background: {pal['radio_hover_bg']};
                color: {pal['radio_hover_fg']};
                border-color: {pal['radio_hover_bg']};
            }}
            QPushButton#genreRadioBtn:pressed {{
                background: {pal['radio_hover_bg']};
                color: {pal['radio_hover_fg']};
            }}
            """
        )

    def _on_radio_clicked(self) -> None:
        self.radio_requested.emit(self._spec.genre_id)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            if not self.radio_btn.geometry().contains(event.position().toPoint()):
                self.clicked.emit(self._spec.genre_id)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.clicked.emit(self._spec.genre_id)
            event.accept()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_subtitle_elide()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.FontChange:
            self._sync_fonts_and_metrics(self.font())

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if not self._active:
            return
        w, h = float(self.width()), float(self.height())
        if w < 24.0 or h < 20.0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        bar = QPainterPath()
        bar.addRoundedRect(QRectF(2.5, 9.0, 3.0, max(10.0, h - 18.0)), 1.5, 1.5)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self._palette["card_border_active"]))
        p.drawPath(bar)
        p.end()


class _WrappingTabHost(QWidget):
    """Height-for-width container wrapping family tab buttons cleanly across narrow widths & DPIs."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._flow = FlowLayout(self, margin=0, spacing=8)
        self.setLayout(self._flow)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)

    def flow_layout(self) -> FlowLayout:
        return self._flow

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return max(30, self._flow.heightForWidth(max(120, width)))

    def sizeHint(self):  # noqa: N802
        w = self.width() if self.width() > 60 else 720
        h = self.heightForWidth(w)
        sh = self._flow.minimumSize()
        sh.setHeight(max(sh.height(), h))
        return sh

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        h = self.heightForWidth(self.width())
        if self.minimumHeight() != h:
            self.setMinimumHeight(h)
            self.updateGeometry()


class _ResponsiveCardGridLayout(QLayout):
    """Uniform-column responsive grid layout that reflows cleanly without locking min width."""

    def __init__(self, parent: QWidget | None = None, *, h_spacing: int = 10, v_spacing: int = 10) -> None:
        super().__init__(parent)
        self._items: list = []
        self._h_spacing = int(h_spacing)
        self._v_spacing = int(v_spacing)
        self._last_cols = 4
        self.setContentsMargins(0, 2, 0, 0)

    def __del__(self) -> None:
        while self._items:
            self.takeAt(0)

    def addItem(self, item) -> None:  # noqa: N802
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):  # noqa: N802
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):  # noqa: N802
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:  # noqa: N802
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._do_layout(QRect(0, 0, max(160, int(width)), 0), apply=False)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        self._do_layout(rect, apply=True)

    @property
    def last_columns(self) -> int:
        return self._last_cols

    def _visible_items(self) -> list:
        out = []
        for item in self._items:
            w = item.widget()
            if w is not None and not w.isHidden():
                out.append(item)
        return out

    def minimumSize(self) -> QSize:  # noqa: N802
        vis = self._visible_items()
        m = self.contentsMargins()
        if not vis:
            return QSize(m.left() + m.right(), m.top() + m.bottom())
        min_w = max((getattr(it.widget(), "ideal_min_width", lambda: 204)() for it in vis), default=204)
        min_h = max((it.widget().minimumHeight() for it in vis), default=72)
        return QSize(min_w + m.left() + m.right(), min_h + m.top() + m.bottom())

    def sizeHint(self) -> QSize:  # noqa: N802
        parent = self.parentWidget()
        w = parent.width() if (parent is not None and parent.width() > 60) else 920
        h = self.heightForWidth(w)
        ms = self.minimumSize()
        return QSize(max(ms.width(), w), max(ms.height(), h))

    def compute_columns(self, avail_width: int, visible_items: list) -> int:
        n = len(visible_items)
        if n <= 1:
            return 1
        min_card_w = max((getattr(it.widget(), "ideal_min_width", lambda: 204)() for it in visible_items), default=204)
        max_fit = max(1, min(4, (avail_width + self._h_spacing) // (min_card_w + self._h_spacing)))
        if n == 6 and max_fit >= 3:
            return 3
        return min(max_fit, n)

    def _do_layout(self, rect: QRect, *, apply: bool) -> int:
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        vis = self._visible_items()
        if not vis:
            if apply:
                self._last_cols = 1
            return m.top() + m.bottom()

        avail_w = max(120, eff.width())
        cols = self.compute_columns(avail_w, vis)
        if apply:
            self._last_cols = cols

        total_gaps = max(0, cols - 1) * self._h_spacing
        base_col_w = max(100, (avail_w - total_gaps) // cols)
        extra_px = max(0, (avail_w - total_gaps) - base_col_w * cols)

        y = eff.y()
        for start in range(0, len(vis), cols):
            row_items = vis[start : start + cols]
            row_h = max(
                max(it.widget().minimumHeight(), it.sizeHint().height())
                for it in row_items
            )
            x = eff.x()
            for c_idx, it in enumerate(row_items):
                cw = base_col_w + (1 if c_idx < extra_px else 0)
                if apply:
                    it.setGeometry(QRect(x, y, cw, row_h))
                x += cw + self._h_spacing
            y += row_h + self._v_spacing

        return (y - self._v_spacing - rect.y()) + m.bottom()


class _ResponsiveGridHost(QWidget):
    """Height-for-width host widget syncing responsive card grid height into parent layouts."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._grid = _ResponsiveCardGridLayout(self, h_spacing=10, v_spacing=10)
        self.setLayout(self._grid)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)

    def grid_layout(self) -> _ResponsiveCardGridLayout:
        return self._grid

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._grid.heightForWidth(max(160, width))

    def sizeHint(self) -> QSize:  # noqa: N802
        w = self.width() if self.width() > 60 else 920
        return QSize(max(240, w), self.heightForWidth(w))

    def sync_height(self, width_override: int = 0) -> None:
        w = width_override if width_override > 60 else (self.width() if self.width() > 60 else 920)
        h = self.heightForWidth(w)
        if self.minimumHeight() != h:
            self.setMinimumHeight(h)
            self.updateGeometry()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.sync_height(self.width())


class MusicGenreMatrixWidget(QFrame):
    """6-Family x 24 Full-Genre exploration matrix with family tabs, expand toggle & radio buttons."""

    genre_selected = Signal(str)
    genre_radio_requested = Signal(str)
    family_changed = Signal(str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        expanded: bool = False,
        initial_genre: str = "",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("genreMatrix")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)

        self._families, self._genres = _load_genre_catalog()
        self._genre_by_id: dict[str, MatrixGenreEntry] = {g.genre_id: g for g in self._genres}
        self._family_by_id: dict[str, MatrixFamilyEntry] = {f.family_id: f for f in self._families}

        self._active_family: str = ALL_FAMILY_ID
        self._active_genre: str = initial_genre if initial_genre in self._genre_by_id else ""
        self._expanded: bool = bool(expanded)
        self._current_cols: int = 0
        self._theme_key: str | None = None
        self._palette: dict[str, str] = _resolve_matrix_palette()

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 16)
        root.setSpacing(12)
        self._root_layout = root

        # Header row: title + caption on left, collapse/expand toggle on right
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(10)

        header_text = QVBoxLayout()
        header_text.setContentsMargins(0, 0, 0, 0)
        header_text.setSpacing(2)

        self.header_title = QLabel("全曲风探索", self)
        self.header_title.setObjectName("genreHeaderTitle")
        self.header_title.setMinimumWidth(0)
        header_text.addWidget(self.header_title)

        self.header_caption = QLabel(f"覆盖 {len(self._genres)} 种主流与发烧曲风，按流派筛选或直达无损电台", self)
        self.header_caption.setObjectName("genreHeaderCaption")
        self.header_caption.setMinimumWidth(0)
        self.header_caption.setWordWrap(True)
        header_text.addWidget(self.header_caption)

        header_row.addLayout(header_text, 1)

        self.expand_toggle_btn = QPushButton(self)
        self.expand_toggle_btn.setObjectName("genreExpandBtn")
        self.expand_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.expand_toggle_btn.setFocusPolicy(Qt.StrongFocus)
        self.expand_toggle_btn.setToolTip(EXPAND_TOGGLE_TOOLTIP)
        self.expand_toggle_btn.setAccessibleName("展开或收起全部 24 曲风")
        self.expand_toggle_btn.clicked.connect(self._on_expand_toggle_clicked)
        header_row.addWidget(self.expand_toggle_btn, 0, Qt.AlignTop)

        root.addLayout(header_row)

        # Family tab row
        self._tab_host = _WrappingTabHost(self)
        self._tab_host.setObjectName("genreTabRow")
        self._tab_group = QButtonGroup(self)
        self._tab_group.setExclusive(True)
        self._tab_buttons: dict[str, QPushButton] = {}

        all_btn = self._create_family_tab(
            ALL_FAMILY_ID,
            f"全部曲风 ({len(self._genres)})",
            "浏览全部 24 种曲风",
        )
        all_btn.setChecked(True)
        for fam in self._families:
            self._create_family_tab(fam.family_id, fam.title_zh, fam.tooltip)

        root.addWidget(self._tab_host)

        # Responsive card grid
        self._grid_host = _ResponsiveGridHost(self)
        self._grid_host.setObjectName("genreGridHost")
        self._grid_layout = self._grid_host.grid_layout()
        root.addWidget(self._grid_host)

        self._cards: dict[str, GenrePillCard] = {}
        for spec in self._genres:
            card = GenrePillCard(spec, self._grid_host)
            card.clicked.connect(self._on_card_clicked)
            card.radio_requested.connect(self._on_card_radio_requested)
            self._cards[spec.genre_id] = card
            self._grid_layout.addWidget(card)

        if self._active_genre and self._active_genre in self._cards:
            self._cards[self._active_genre].set_active(True)

        self._sync_expand_button()
        self._sync_metrics()
        self._rebuild_grid(force=True)
        self.apply_theme()
        _bind_theme_changed(self, "apply_theme")

    def _create_family_tab(self, family_id: str, label: str, tooltip: str) -> QPushButton:
        btn = QPushButton(label, self._tab_host)
        btn.setObjectName("genreTabBtn")
        btn.setProperty("familyId", family_id)
        btn.setCheckable(True)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setFocusPolicy(Qt.StrongFocus)
        btn.setToolTip(_safe_tooltip(tooltip, "筛选曲风大类"))
        btn.setAccessibleName(f"{label} 曲风分类")
        self._tab_group.addButton(btn)
        btn.clicked.connect(lambda _checked=False, fid=family_id: self._on_family_tab_clicked(fid))
        self._tab_host.flow_layout().addWidget(btn)
        self._tab_buttons[family_id] = btn
        return btn

    def _on_family_tab_clicked(self, family_id: str) -> None:
        self.set_active_family(family_id, emit=True)

    def _on_expand_toggle_clicked(self) -> None:
        if self._active_family != ALL_FAMILY_ID and not self._expanded:
            self.set_active_family(ALL_FAMILY_ID, emit=True)
            self.set_expanded(True)
            return
        self.set_expanded(not self._expanded)

    def _on_card_clicked(self, genre_id: str) -> None:
        self.set_active_genre(genre_id)
        self.genre_selected.emit(genre_id)

    def _on_card_radio_requested(self, genre_id: str) -> None:
        self.set_active_genre(genre_id)
        self.genre_radio_requested.emit(genre_id)

    def _visible_specs(self) -> tuple[MatrixGenreEntry, ...]:
        if self._active_family != ALL_FAMILY_ID:
            fam = self._family_by_id.get(self._active_family)
            if fam is not None:
                return tuple(
                    self._genre_by_id[gid]
                    for gid in fam.genre_ids
                    if gid in self._genre_by_id
                )
        if self._expanded:
            return self._genres

        featured: list[MatrixGenreEntry] = [
            self._genre_by_id[gid]
            for gid in _COLLAPSED_FEATURED_IDS
            if gid in self._genre_by_id
        ]
        if self._active_genre and self._active_genre in self._genre_by_id:
            if not any(g.genre_id == self._active_genre for g in featured):
                if featured:
                    featured[-1] = self._genre_by_id[self._active_genre]
                else:
                    featured.append(self._genre_by_id[self._active_genre])
        return tuple(featured)

    def _rebuild_grid(self, *, force: bool = False) -> None:
        specs = self._visible_specs()
        visible_ids = {s.genre_id for s in specs}

        changed = force
        for gid, card in self._cards.items():
            want_vis = gid in visible_ids
            if card.isHidden() == want_vis:
                card.setVisible(want_vis)
                changed = True

        margins = self._root_layout.contentsMargins()
        avail_w = max(240, self.width() - margins.left() - margins.right()) if self.width() > 60 else 920
        vis_items = self._grid_layout._visible_items()
        cols = self._grid_layout.compute_columns(avail_w, vis_items)
        self._current_cols = cols

        if changed:
            self._grid_layout.invalidate()
        self._grid_host.sync_height(avail_w)
        self._grid_layout.activate()
        self._grid_host.updateGeometry()
        self.updateGeometry()

    def _sync_expand_button(self) -> None:
        text = COLLAPSE_TEXT if self._expanded else EXPAND_ALL_TEXT
        self.expand_toggle_btn.setText(text)
        icon_name = "chevron_up" if self._expanded else "chevron_down"
        fg = self._palette.get("expand_fg", studio_theme.token("text"))
        self.expand_toggle_btn.setIcon(studio_theme.icon(icon_name, color_override=fg, size=14))
        fm = QFontMetrics(self.expand_toggle_btn.font())
        self.expand_toggle_btn.setMinimumHeight(max(30, fm.height() + 12))
        self.expand_toggle_btn.setMinimumWidth(fm.horizontalAdvance(text) + 40)

    def _sync_metrics(self) -> None:
        base = self.font()
        title_font = _scaled_font(base, scale=1.18, weight=QFont.Weight.Bold)
        caption_font = _scaled_font(base, scale=0.90, weight=QFont.Weight.Normal)
        tab_font = _scaled_font(base, scale=0.94, weight=QFont.Weight.DemiBold)
        expand_font = _scaled_font(base, scale=0.92, weight=QFont.Weight.DemiBold)

        self.header_title.setFont(title_font)
        self.header_caption.setFont(caption_font)
        self.expand_toggle_btn.setFont(expand_font)

        fm_title = QFontMetrics(title_font)
        fm_caption = QFontMetrics(caption_font)
        self.header_title.setMinimumHeight(fm_title.height() + 4)
        self.header_caption.setMinimumHeight(fm_caption.height() + 4)

        fm_tab = QFontMetrics(tab_font)
        tab_h = max(30, fm_tab.height() + 12)
        for btn in self._tab_buttons.values():
            btn.setFont(tab_font)
            btn.setMinimumHeight(tab_h)
            btn.setMinimumWidth(fm_tab.horizontalAdvance(btn.text()) + 24)

        self._sync_expand_button()

        for card in self._cards.values():
            card.sync_base_font(base)

        self._tab_host.flow_layout().invalidate()
        tab_w = self._tab_host.width() if self._tab_host.width() > 60 else max(360, self.width() - 32)
        self._tab_host.setMinimumHeight(self._tab_host.heightForWidth(tab_w))
        self._tab_host.updateGeometry()
        self._rebuild_grid(force=True)

    # ---- Public API ----

    def set_active_genre(self, genre_id: str) -> None:
        """Highlight ``genre_id`` (or clear selection when empty)."""
        clean = str(genre_id or "").strip()
        if clean and clean not in self._genre_by_id:
            return
        prev = self._active_genre
        self._active_genre = clean
        if prev and prev in self._cards and prev != clean:
            self._cards[prev].set_active(False)
        if clean and clean in self._cards:
            self._cards[clean].set_active(True)
        if self._active_family == ALL_FAMILY_ID and not self._expanded:
            self._rebuild_grid(force=True)

    def active_genre(self) -> str:
        """Return currently selected genre ID, or empty string if none selected."""
        return self._active_genre

    def set_expanded(self, expanded: bool) -> None:
        """Toggle between compact showcase and full 24-genre view."""
        flag = bool(expanded)
        if self._expanded == flag and self._active_family == ALL_FAMILY_ID:
            self._sync_expand_button()
            return
        self._expanded = flag
        if flag and self._active_family != ALL_FAMILY_ID:
            self.set_active_family(ALL_FAMILY_ID, emit=False)
        self._sync_expand_button()
        self._rebuild_grid(force=True)

    def is_expanded(self) -> bool:
        return self._expanded

    def set_active_family(self, family_id: str, *, emit: bool = False) -> None:
        """Switch active top family tab (``'all'`` or one of the 4 family IDs)."""
        fid = str(family_id or ALL_FAMILY_ID).strip()
        if fid != ALL_FAMILY_ID and fid not in self._family_by_id:
            return
        changed = fid != self._active_family
        self._active_family = fid
        btn = self._tab_buttons.get(fid)
        if btn is not None and not btn.isChecked():
            btn.setChecked(True)
        self._rebuild_grid(force=True)
        if emit and changed:
            self.family_changed.emit(fid)

    def active_family(self) -> str:
        return self._active_family

    def genre_ids(self) -> tuple[str, ...]:
        return tuple(g.genre_id for g in self._genres)

    def visible_genre_ids(self) -> tuple[str, ...]:
        return tuple(s.genre_id for s in self._visible_specs())

    def family_ids(self) -> tuple[str, ...]:
        return (ALL_FAMILY_ID,) + tuple(f.family_id for f in self._families)

    def card_for_genre(self, genre_id: str) -> GenrePillCard | None:
        return self._cards.get(genre_id)

    def genre_title(self, genre_id: str) -> str:
        spec = self._genre_by_id.get(str(genre_id or "").strip())
        return spec.title_zh if spec is not None else ""

    def genre_id_for_title(self, title: str) -> str:
        clean = str(title or "").strip()
        if not clean:
            return ""
        for spec in self._genres:
            if spec.title_zh == clean or spec.short_label == clean:
                return spec.genre_id
        return ""

    def tab_button(self, family_id: str) -> QPushButton | None:
        return self._tab_buttons.get(family_id)

    def palette_tokens(self) -> dict[str, str]:
        return dict(self._palette)

    def apply_theme(self, theme_key: str | None = None) -> None:
        """Re-apply semantic design tokens for ``theme_key`` (or active theme)."""
        self._theme_key = resolve_studio_theme(theme_key) if theme_key else studio_theme.name
        pal = _resolve_matrix_palette(self._theme_key)
        self._palette = pal

        self.setStyleSheet(
            f"""
            QFrame#genreMatrix {{
                background: {pal['root_bg']};
                border: 1px solid {pal['root_border']};
                border-radius: 12px;
            }}
            QLabel#genreHeaderTitle {{
                color: {pal['header_fg']};
                background: transparent;
                border: none;
            }}
            QLabel#genreHeaderCaption {{
                color: {pal['caption_fg']};
                background: transparent;
                border: none;
            }}
            QPushButton#genreExpandBtn {{
                background: {pal['expand_bg']};
                color: {pal['expand_fg']};
                border: 1px solid {pal['expand_border']};
                border-radius: 8px;
                padding: 4px 12px;
            }}
            QPushButton#genreExpandBtn:hover {{
                background: {pal['expand_hover_bg']};
                border-color: {pal['card_border_active']};
            }}
            QPushButton#genreTabBtn {{
                background: {pal['tab_bg']};
                color: {pal['tab_fg']};
                border: 1px solid {pal['tab_border']};
                border-radius: 14px;
                padding: 4px 14px;
            }}
            QPushButton#genreTabBtn:hover {{
                background: {pal['tab_hover_bg']};
                color: {pal['tab_hover_fg']};
                border-color: {pal['card_border_hover']};
            }}
            QPushButton#genreTabBtn:checked {{
                background: {pal['tab_active_bg']};
                color: {pal['tab_active_fg']};
                border-color: {pal['tab_active_bg']};
            }}
            """
        )
        self._sync_expand_button()
        for card in self._cards.values():
            card.apply_palette(pal)
        self.update()

    # ---- Qt Events ----

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._rebuild_grid(force=False)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.FontChange:
            self._sync_metrics()


__all__ = [
    "ALL_24_GENRES_FALLBACK",
    "ALL_FAMILY_ID",
    "COLLAPSE_TEXT",
    "EXPAND_ALL_TEXT",
    "GENRE_FAMILIES_FALLBACK",
    "GenrePillCard",
    "HIRES_BADGE_TEXT",
    "MatrixFamilyEntry",
    "MatrixGenreEntry",
    "MusicGenreMatrixWidget",
    "RADIO_BUTTON_TEXT",
    "RADIO_BUTTON_TOOLTIP",
]
