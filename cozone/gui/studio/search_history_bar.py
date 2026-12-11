"""Reusable Pearl-Platinum recent-search pill strip with single-item delete and clear-all."""
from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from .theme import studio_theme
from .widgets import _bind_theme_changed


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
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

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

    def _on_theme_changed(self) -> None:
        try:
            self._rebuild()
        except RuntimeError:
            pass

    def _clear_layout(self) -> None:
        while self._lay.count():
            it = self._lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def _elide_label(self, text: str) -> str:
        if len(text) <= self._max_chip_chars:
            return text
        return f"{text[: self._max_chip_chars - 1]}…"

    def _chip_styles(self) -> tuple[str, str, str, str]:
        card_bg = studio_theme.token("card2")
        hover_bg = studio_theme.token("hover")
        border_col = studio_theme.token("border")
        border_strong = studio_theme.token("border_strong")
        text_col = studio_theme.token("text")
        muted_col = studio_theme.token("muted")
        subtle_col = studio_theme.token("subtle")
        radius = 12 if self._compact else 13
        font_px = 11 if self._compact else 12

        frame_qss = (
            f"QFrame#studioSearchHistoryChip {{ "
            f"background: {card_bg}; border: 1px solid {border_col}; border-radius: {radius}px; }} "
            f"QFrame#studioSearchHistoryChip:hover {{ "
            f"background: {hover_bg}; border-color: {border_strong}; }}"
        )
        pick_qss = (
            f"QPushButton#studioSearchHistoryPickBtn {{ "
            f"background: transparent; border: none; color: {muted_col}; "
            f"font-size: {font_px}px; padding: 0px 2px 0px 8px; }} "
            f"QPushButton#studioSearchHistoryPickBtn:hover {{ color: {text_col}; }}"
        )
        del_qss = (
            f"QPushButton#studioSearchHistoryDelBtn {{ "
            f"background: transparent; border: none; border-radius: 9px; "
            f"color: {subtle_col}; font-size: {font_px}px; padding: 0px; }} "
            f"QPushButton#studioSearchHistoryDelBtn:hover {{ "
            f"background: {border_col}; color: {text_col}; }}"
        )
        clear_qss = (
            f"QPushButton#studioSearchHistoryClearBtn {{ "
            f"background: transparent; border: 1px solid transparent; border-radius: {radius}px; "
            f"color: {subtle_col}; font-size: {font_px}px; padding: 0px 8px; }} "
            f"QPushButton#studioSearchHistoryClearBtn:hover {{ "
            f"background: {hover_bg}; border-color: {border_col}; color: {text_col}; }}"
        )
        return frame_qss, pick_qss, del_qss, clear_qss

    def _open_chip_menu(self, chip: QWidget, query: str, pos: QPoint) -> None:
        menu = QMenu(chip)
        menu.addAction("重新搜索").triggered.connect(lambda _c=False, q=query: self.query_selected.emit(q))
        menu.addAction("删除此条记录").triggered.connect(lambda _c=False, q=query: self.query_removed.emit(q))
        menu.addSeparator()
        menu.addAction("清空搜索历史").triggered.connect(lambda _c=False: self.clear_requested.emit())
        menu.exec(chip.mapToGlobal(pos))

    def _rebuild(self) -> None:
        self._clear_layout()
        if not self._items:
            self.hide()
            return

        chip_h = 24 if self._compact else 26
        del_sz = 18 if self._compact else 20
        frame_qss, pick_qss, del_qss, clear_qss = self._chip_styles()

        lbl = QLabel(self._label_text, self)
        lbl.setProperty("role", "muted")
        lbl.setTextFormat(Qt.PlainText)
        self._lay.addWidget(lbl)

        for kw in self._items:
            chip = QFrame(self)
            chip.setObjectName("studioSearchHistoryChip")
            chip.setProperty("_history_query", kw)
            chip.setFixedHeight(chip_h)
            chip.setStyleSheet(frame_qss)
            chip.setContextMenuPolicy(Qt.CustomContextMenu)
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
            pick_btn.setFixedHeight(chip_h - 2)
            pick_btn.setCursor(Qt.PointingHandCursor)
            pick_btn.setToolTip("点击重新搜索")
            pick_btn.setStyleSheet(pick_qss)
            pick_btn.clicked.connect(lambda _c=False, q=kw: self.query_selected.emit(q))
            clay.addWidget(pick_btn)

            del_btn = QPushButton("×", chip)
            del_btn.setObjectName("studioSearchHistoryDelBtn")
            del_btn.setProperty("_history_query", kw)
            del_btn.setFlat(True)
            del_btn.setAutoDefault(False)
            del_btn.setFixedSize(del_sz, del_sz)
            del_btn.setCursor(Qt.PointingHandCursor)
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
        clr_btn.setFixedHeight(chip_h)
        clr_btn.setCursor(Qt.PointingHandCursor)
        clr_btn.setToolTip("清空当前搜索历史")
        clr_btn.setStyleSheet(clear_qss)
        clr_btn.clicked.connect(lambda _c=False: self.clear_requested.emit())
        self._lay.addWidget(clr_btn)
        self._lay.addStretch(1)

        self.setVisible(not self._suppressed)
