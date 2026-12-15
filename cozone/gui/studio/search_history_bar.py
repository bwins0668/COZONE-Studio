"""Reusable Pearl-Platinum recent-search pill strip with single-item delete and clear-all."""
from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from . import theme as _theme_mod
from .motion import _qt_valid
from .skeleton_views import clear_layout_safely
from .theme import studio_theme
from .widgets import _bind_theme_changed


def _to_qcolor(col: QColor | str) -> QColor:
    return col if isinstance(col, QColor) else QColor(str(col or ""))


def _rel_luminance(col: QColor | str) -> float:
    fn = getattr(_theme_mod, "relative_luminance", None)
    if callable(fn):
        try:
            return float(fn(col))
        except Exception:
            pass
    c = _to_qcolor(col)

    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(c.redF()) + 0.7152 * _lin(c.greenF()) + 0.0722 * _lin(c.blueF())


def _wcag_contrast(fg: QColor | str, bg: QColor | str) -> float:
    fn = getattr(_theme_mod, "wcag_contrast_ratio", None)
    if callable(fn):
        try:
            return float(fn(fg, bg))
        except Exception:
            pass
    l1, l2 = _rel_luminance(fg), _rel_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


_contrast_ratio = _wcag_contrast


def _ensure_multi_bg_contrast(
    fg_hex: str,
    bg_hexes: Sequence[str],
    *,
    min_ratio: float = 4.5,
    fallback_hex: str = "",
) -> str:
    """Return a foreground hex color guaranteeing WCAG >= ``min_ratio`` against all ``bg_hexes``."""
    bgs = [QColor(h) for h in bg_hexes if QColor(h).isValid()]
    fg = QColor(fg_hex)
    if not bgs:
        return fg.name() if fg.isValid() else QColor(255, 255, 255).name()
    fn = getattr(_theme_mod, "ensure_wcag_contrast", None)
    if callable(fn):
        try:
            res = fn(
                fg_hex,
                tuple(bg.name() for bg in bgs),
                min_ratio=min_ratio,
                fallback_hex=fallback_hex or None,
            )
            cand = res if isinstance(res, QColor) else QColor(str(res))
            if cand.isValid() and all(_wcag_contrast(cand, bg) >= min_ratio for bg in bgs):
                return cand.name()
        except Exception:
            pass
    if fg.isValid() and all(_wcag_contrast(fg, bg) >= min_ratio for bg in bgs):
        return fg.name()
    if fallback_hex:
        fb = QColor(fallback_hex)
        if fb.isValid() and all(_wcag_contrast(fb, bg) >= min_ratio for bg in bgs):
            return fb.name()
    light = QColor(255, 255, 255)
    dark = QColor(9, 9, 11)
    min_light = min(_wcag_contrast(light, bg) for bg in bgs)
    min_dark = min(_wcag_contrast(dark, bg) for bg in bgs)
    return light.name() if min_light >= min_dark else dark.name()


def _ensure_min_contrast(fg_hex: str, bg_hex: str, *, minimum: float = 4.5) -> str:
    """Return a foreground hex color achieving at least ``minimum`` WCAG contrast against ``bg_hex``."""
    fg = QColor(fg_hex)
    bg = QColor(bg_hex)
    if fg.isValid() and bg.isValid() and _wcag_contrast(fg, bg) >= minimum:
        return fg.name()
    fn = getattr(_theme_mod, "ensure_wcag_contrast", None)
    if callable(fn):
        try:
            res = fn(fg_hex, bg_hex, min_ratio=minimum, fallback_hex=studio_theme.token("text"))
            cand = res if isinstance(res, QColor) else QColor(str(res))
            if cand.isValid() and bg.isValid() and _wcag_contrast(cand, bg) >= minimum:
                return cand.name()
        except Exception:
            pass
    if fg.isValid() and bg.isValid():
        bg_dark = _rel_luminance(bg) < 0.35
        cur = QColor(fg)
        for _ in range(10):
            cur = cur.lighter(115) if bg_dark else cur.darker(115)
            if _wcag_contrast(cur, bg) >= minimum:
                return cur.name()
    return _ensure_multi_bg_contrast(fg_hex, (bg_hex,), min_ratio=minimum, fallback_hex=studio_theme.token("text"))


class SearchHistoryBar(QWidget):
    """Compact Pearl-Platinum horizontal strip showing recent search chips with inline delete."""

    query_selected = Signal(str)
    query_removed = Signal(str)
    clear_requested = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        label_text: str = "最近搜索：",
        clear_text: str = "清空",
        max_visible: int = 8,
        max_chip_chars: int = 18,
        compact: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("studioSearchHistoryBar")
        self.setAccessibleName("最近搜索记录")
        self._label_text = str(label_text or "最近搜索：")
        self._clear_text = str(clear_text or "清空")
        self._max_visible = max(1, int(max_visible or 8))
        self._max_chip_chars = max(4, int(max_chip_chars or 18))
        self._compact = bool(compact)
        self._suppressed = False
        self._items: list[str] = []
        self._load_fn: Callable[[], Sequence[str]] | None = None
        self._bound_callbacks = False

        self._lay = QHBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(5 if self._compact else 6)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        _bind_theme_changed(self, "_on_theme_changed")
        self.hide()

    def bind_callbacks(
        self,
        *,
        load_fn: Callable[[], Sequence[str]],
        on_select: Callable[[str], object],
        remove_fn: Callable[[str], object],
        clear_fn: Callable[[], object],
    ) -> None:
        """Bind store & page callbacks once so ``refresh()`` keeps the bar synchronized."""
        self._load_fn = load_fn
        if not self._bound_callbacks:
            self._bound_callbacks = True
            self.query_selected.connect(on_select)
            self.query_removed.connect(remove_fn)
            self.clear_requested.connect(clear_fn)
        self.refresh()

    def refresh(self) -> None:
        """Reload items via the bound ``load_fn`` (if any) and re-render."""
        if callable(self._load_fn):
            try:
                loaded = list(self._load_fn() or ())
            except Exception:
                loaded = []
            self.set_items(loaded)
        else:
            self._rebuild()

    def set_suppressed(self, suppressed: bool) -> None:
        """Temporarily suppress visibility (e.g. when a sub-tab does not use search)."""
        self._suppressed = bool(suppressed)
        self.setVisible((not self._suppressed) and bool(self._items))

    def chip_queries(self) -> list[str]:
        """Return currently displayed raw search queries in order."""
        return list(self._items)

    def set_items(self, queries: Sequence[str]) -> None:
        """Update displayed recent search queries and toggle visibility automatically."""
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in queries or ():
            q = str(raw or "").strip()
            if not q:
                continue
            cf = q.casefold()
            if cf in seen:
                continue
            seen.add(cf)
            cleaned.append(q)
            if len(cleaned) >= self._max_visible:
                break
        self._items = cleaned
        self._rebuild()

    def apply_theme(self) -> None:
        if not _qt_valid(self):
            return
        self._rebuild()

    def _on_theme_changed(self) -> None:
        try:
            self.apply_theme()
        except RuntimeError:
            pass

    def _clear_layout(self) -> None:
        clear_layout_safely(self._lay)

    def _elide_label(self, text: str) -> str:
        if len(text) <= self._max_chip_chars:
            return text
        return f"{text[: self._max_chip_chars - 1]}…"

    def _chip_metrics_and_font(self) -> tuple[QFont, float, int, int]:
        app = QApplication.instance()
        ui_font = QFont(app.font()) if isinstance(app, QApplication) else QFont(self.font())
        base_pt = ui_font.pointSizeF() if ui_font.pointSizeF() > 0 else 9.5
        chip_pt = round(max(8.4 if self._compact else 8.8, base_pt * (0.90 if self._compact else 0.94)), 1)
        chip_font = QFont(ui_font)
        chip_font.setPointSizeF(chip_pt)
        fm = QFontMetrics(chip_font)
        text_h = max(fm.height(), fm.boundingRect("最近搜索中文Agqy×").height())
        base_h = 24 if self._compact else 26
        chip_h = max(base_h, text_h + 8)
        del_sz = max(18 if self._compact else 20, chip_h - 6)
        return chip_font, chip_pt, chip_h, del_sz

    def _chip_styles(self, chip_pt: float, chip_h: int, del_sz: int) -> tuple[str, str, str, str, str]:
        bg_hex = studio_theme.token("bg")
        surface_hex = studio_theme.token("surface")
        card_hex = studio_theme.token("card")
        card_bg = studio_theme.token("card2")
        hover_bg = studio_theme.token("hover")
        border_col = studio_theme.token("border")
        border_strong = studio_theme.token("border_strong")
        accent_col = studio_theme.token("accent")
        raw_text = studio_theme.token("text")
        raw_muted = studio_theme.token("muted")

        host_bgs = (bg_hex, surface_hex, card_hex)
        chip_bgs = (card_bg, hover_bg)

        host_text = _ensure_multi_bg_contrast(raw_text, host_bgs)
        host_muted = _ensure_multi_bg_contrast(raw_muted, host_bgs, fallback_hex=host_text)
        chip_text = _ensure_multi_bg_contrast(raw_text, chip_bgs)
        chip_muted = _ensure_multi_bg_contrast(raw_muted, chip_bgs, fallback_hex=chip_text)
        del_fg = _ensure_multi_bg_contrast(raw_muted, (card_bg, hover_bg, border_col), fallback_hex=chip_text)

        radius = max(12 if self._compact else 13, chip_h // 2)
        del_rad = max(9, del_sz // 2)

        lbl_qss = f"color: {host_muted}; background: transparent;"
        frame_qss = (
            f"QFrame#studioSearchHistoryChip {{ "
            f"background: {card_bg}; border: 1px solid {border_col}; border-radius: {radius}px; }} "
            f"QFrame#studioSearchHistoryChip:hover {{ "
            f"background: {hover_bg}; border-color: {border_strong}; }}"
        )
        pick_qss = (
            f"QPushButton#studioSearchHistoryPickBtn {{ "
            f"background: transparent; border: none; color: {chip_muted}; "
            f"font-size: {chip_pt}pt; padding: 0px 3px 0px 8px; }} "
            f"QPushButton#studioSearchHistoryPickBtn:hover {{ color: {chip_text}; }} "
            f"QPushButton#studioSearchHistoryPickBtn:focus {{ color: {chip_text}; }}"
        )
        del_qss = (
            f"QPushButton#studioSearchHistoryDelBtn {{ "
            f"background: transparent; border: none; border-radius: {del_rad}px; "
            f"color: {del_fg}; font-size: {chip_pt}pt; padding: 0px; }} "
            f"QPushButton#studioSearchHistoryDelBtn:hover {{ "
            f"background: {border_col}; color: {chip_text}; }} "
            f"QPushButton#studioSearchHistoryDelBtn:focus {{ "
            f"border: 1px solid {accent_col}; color: {chip_text}; }}"
        )
        clear_qss = (
            f"QPushButton#studioSearchHistoryClearBtn {{ "
            f"background: transparent; border: 1px solid transparent; border-radius: {radius}px; "
            f"color: {host_muted}; font-size: {chip_pt}pt; padding: 0px 8px; }} "
            f"QPushButton#studioSearchHistoryClearBtn:hover {{ "
            f"background: {hover_bg}; border-color: {border_col}; color: {host_text}; }} "
            f"QPushButton#studioSearchHistoryClearBtn:focus {{ "
            f"border-color: {accent_col}; color: {host_text}; }}"
        )
        return lbl_qss, frame_qss, pick_qss, del_qss, clear_qss

    def _open_chip_menu(self, chip: QWidget, query: str, pos: QPoint) -> None:
        if not _qt_valid(chip):
            return
        menu = QMenu(chip)
        menu.addAction("重新搜索").triggered.connect(lambda _c=False, q=query: self.query_selected.emit(q))
        menu.addAction("删除此条记录").triggered.connect(lambda _c=False, q=query: self.query_removed.emit(q))
        menu.addSeparator()
        menu.addAction("清空搜索历史").triggered.connect(lambda _c=False: self.clear_requested.emit())
        menu.exec(chip.mapToGlobal(pos))

    def _rebuild(self) -> None:
        if not _qt_valid(self):
            return
        was_updates = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        try:
            self._clear_layout()
            if not self._items:
                self.hide()
                return

            chip_font, chip_pt, chip_h, del_sz = self._chip_metrics_and_font()
            lbl_qss, frame_qss, pick_qss, del_qss, clear_qss = self._chip_styles(chip_pt, chip_h, del_sz)

            lbl = QLabel(self._label_text, self)
            lbl.setProperty("role", "muted")
            lbl.setTextFormat(Qt.TextFormat.PlainText)
            lbl.setFont(chip_font)
            lbl.setStyleSheet(lbl_qss)
            self._lay.addWidget(lbl)

            for kw in self._items:
                chip = QFrame(self)
                chip.setObjectName("studioSearchHistoryChip")
                chip.setProperty("_history_query", kw)
                chip.setFixedHeight(chip_h)
                chip.setStyleSheet(frame_qss)
                chip.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
                chip.customContextMenuRequested.connect(
                    lambda pos, w=chip, q=kw: self._open_chip_menu(w, q, pos)
                )
                clay = QHBoxLayout(chip)
                clay.setContentsMargins(0, 0, 3, 0)
                clay.setSpacing(1)

                pick_btn = QPushButton(self._elide_label(kw), chip)
                pick_btn.setObjectName("studioSearchHistoryPickBtn")
                pick_btn.setProperty("_history_query", kw)
                pick_btn.setFlat(True)
                pick_btn.setAutoDefault(False)
                pick_btn.setFont(chip_font)
                pick_btn.setFixedHeight(chip_h - 2)
                pick_btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                pick_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                pick_btn.setToolTip("点击重新搜索")
                pick_btn.setAccessibleName(f"搜索历史 {kw}")
                pick_btn.setStyleSheet(pick_qss)
                pick_btn.clicked.connect(lambda _c=False, q=kw: self.query_selected.emit(q))
                clay.addWidget(pick_btn)

                del_btn = QPushButton("×", chip)
                del_btn.setObjectName("studioSearchHistoryDelBtn")
                del_btn.setProperty("_history_query", kw)
                del_btn.setFlat(True)
                del_btn.setAutoDefault(False)
                del_btn.setFont(chip_font)
                del_btn.setFixedSize(del_sz, del_sz)
                del_btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                del_btn.setToolTip("删除此条记录")
                del_btn.setAccessibleName(f"删除 {kw}")
                del_btn.setStyleSheet(del_qss)
                del_btn.clicked.connect(lambda _c=False, q=kw: self.query_removed.emit(q))
                clay.addWidget(del_btn)

                self._lay.addWidget(chip)

            clr_btn = QPushButton(self._clear_text, self)
            clr_btn.setObjectName("studioSearchHistoryClearBtn")
            clr_btn.setProperty("tier", "ghost")
            clr_btn.setAutoDefault(False)
            clr_btn.setFont(chip_font)
            clr_btn.setFixedHeight(chip_h)
            clr_btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            clr_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            clr_btn.setToolTip("清空当前搜索历史")
            clr_btn.setAccessibleName(self._clear_text)
            clr_btn.setStyleSheet(clear_qss)
            clr_btn.clicked.connect(lambda _c=False: self.clear_requested.emit())
            self._lay.addWidget(clr_btn)
            self._lay.addStretch(1)

            self.setVisible(not self._suppressed)
        finally:
            self.setUpdatesEnabled(was_updates)
