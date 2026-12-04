"""v0.16 labelled filter bars (contract C4), shared by the main window and the bulk manager.

``FacetModel`` holds the facets (``Facet``: key, label, live count, a colour dot by role or platform, a badge
such as 「⏸」「限流」「需登录」「休息」) and the selection (an empty set = 「全部」).  ``FacetBar`` shows them as one
labelled row of chips: the visible title (「状态」 / 「平台」), then 「全部 N」 and one chip per facet (dot + name +
count with thousands separators + badge).  Chips that do not fit wrap onto at most ``max_rows`` rows; the rest go
into a 「+N ▾」 menu.  A click selects one facet (a second click on it shows all again), Ctrl+click adds or removes
one (``multi``), a right click asks for the facet's menu (``context_requested``).  ``set_trailing`` puts e.g. the
search box at the right of the first row; ``save_state`` / ``restore_state`` keep the selection between runs.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace

from PySide6.QtCore import QEvent, QObject, QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPalette, QPen
from PySide6.QtWidgets import (QAbstractButton, QApplication, QLabel, QMenu as _QtMenu, QSizePolicy, QStyle,
                               QStyleOptionMenuItem, QWidget)

from . import theme

CHIP_H = 28                 # chip height (px)
CHIP_GAP = 6                # between chips
ROW_GAP = 6                 # between rows of chips
TITLE_GAP = 10              # between the title and the first chip
TRAIL_GAP = 12              # between the last chip of the first row and the trailing widget
PAD = 11                    # inside a chip, left and right


@dataclass(frozen=True)
class Facet:
    """One filter value: ``key`` (what the filter compares), ``label`` (what the chip says), ``count`` (live), a dot
    in the colour of ``role`` (a colour role such as 'error') or of ``platform``, a ``badge`` text after the count,
    a ``tooltip``; a disabled facet cannot be picked."""

    key: str
    label: str
    count: int
    role: str | None = None
    platform: str | None = None
    badge: str = ""
    tooltip: str = ""
    enabled: bool = True


def count_text(n) -> str:
    """A count with thousands separators (「1,830」)."""
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return str(n or "")


class FacetMenu(_QtMenu):
    """Native menu interaction with separately legible labels, counts and warning badges."""

    def paintEvent(self, event):  # noqa: N802 - Qt override
        super().paintEvent(event)
        painter = QPainter(self)
        try:
            for action in self.actions():
                facet = getattr(action, "_facet", None)
                if facet is None:
                    continue
                option = QStyleOptionMenuItem()
                self.initStyleOption(option, action)
                option.rect = self.actionGeometry(action)
                option.text = ""
                option.checkType = QStyleOptionMenuItem.NotCheckable
                option.checked = False
                painter.fillRect(option.rect, theme.token("sel") if option.state & QStyle.State_Selected
                                 else theme.token("surface"))
                self.style().drawControl(QStyle.CE_MenuItem, option, painter, self)
                painter.setFont(option.font)
                metrics = QFontMetrics(option.font)
                count, badge = count_text(facet.count), facet.badge
                x = option.rect.left() + max(16, option.maxIconWidth) + 23
                right = option.rect.right() - 28
                count_width = metrics.horizontalAdvance(count)
                badge_width = metrics.horizontalAdvance(badge) if badge else 0
                label_width = max(20, right - x - count_width - badge_width - 20)
                label = metrics.elidedText(facet.label, Qt.ElideRight, label_width)
                painter.setPen(theme.token("text") if action.isEnabled() else theme.token("disabled"))
                painter.drawText(QRectF(x, option.rect.top(), label_width, option.rect.height()),
                                 Qt.AlignLeft | Qt.AlignVCenter, label)
                x += metrics.horizontalAdvance(label) + 10
                painter.setPen(theme.token("muted"))
                painter.drawText(QRectF(x, option.rect.top(), count_width + 2, option.rect.height()),
                                 Qt.AlignLeft | Qt.AlignVCenter, count)
                x += count_width + 10
                if badge:
                    painter.setPen(theme.token("warn"))
                    painter.drawText(QRectF(x, option.rect.top(), badge_width + 2, option.rect.height()),
                                     Qt.AlignLeft | Qt.AlignVCenter, badge)
                if action.isChecked():
                    painter.setPen(theme.token("accent_text"))
                    painter.drawText(option.rect.adjusted(0, 0, -8, 0), Qt.AlignRight | Qt.AlignVCenter, "✓")
        finally:
            painter.end()


QMenu = FacetMenu


class FacetModel(QObject):
    """The facets of one bar and its selection.  ``changed``: facets or counts changed; ``selection_changed``: the
    selected keys (an empty set = 「全部」)."""

    changed = Signal()
    selection_changed = Signal(frozenset)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._facets: list[Facet] = []
        self._labels: dict[str, str] = {}
        self._sel: frozenset = frozenset()
        self._total: int | None = None
        self._frozen = 0
        self._pending: tuple | None = None

    # ------------------------------------------------------------ facets
    def facets(self) -> list[Facet]:
        """The facets in display order; a selected key without a facet now is listed with count 0 (so it can be
        unselected)."""
        out = list(self._facets)
        have = {f.key for f in out}
        for k in sorted(self._sel - have):
            out.append(Facet(k, self._labels.get(k, k), 0))
        return out

    def facet(self, key: str) -> Facet | None:
        return next((f for f in self.facets() if f.key == key), None)

    def keys(self) -> list[str]:
        return [f.key for f in self.facets()]

    def total(self) -> int:
        """The count of 「全部」: the total given to :meth:`set_facets`, else the sum of the counts."""
        if self._total is not None:
            return self._total
        return sum(max(0, int(f.count or 0)) for f in self._facets)

    def set_facets(self, facets, total: int | None = None) -> None:
        """New facets / counts.  The same keys in the same order update the counts in place; while a bar's menu is
        open (:meth:`freeze`) the order stays and new keys wait until it closes."""
        facets = [f for f in facets if isinstance(f, Facet)]
        for f in facets:
            self._labels[f.key] = f.label
        if self._frozen:
            self._pending = (facets, total)
            new = {f.key: f for f in facets}
            self._facets = [new.get(f.key) or replace(f, count=0) for f in self._facets]
        else:
            self._facets = facets
            self._pending = None
        self._total = None if total is None else max(0, int(total))
        self.changed.emit()

    def freeze(self) -> None:
        self._frozen += 1

    def thaw(self) -> None:
        self._frozen = max(0, self._frozen - 1)
        if not self._frozen and self._pending is not None:
            facets, total = self._pending
            self._pending = None
            self.set_facets(facets, total)

    # ------------------------------------------------------------ selection
    def selection(self) -> frozenset:
        """The selected keys; empty = 「全部」."""
        return self._sel

    def set_selection(self, keys) -> None:
        sel = frozenset(str(k) for k in (keys or ()) if str(k))
        if sel == self._sel:
            return
        self._sel = sel
        self.selection_changed.emit(sel)

    def clear_selection(self) -> None:
        self.set_selection(())

    def pick(self, key: str, *, add: bool = False) -> None:
        """A click on ``key``: only it (a second click on the only selected one shows all again); ``add`` (Ctrl):
        add it to or take it out of the selection."""
        key = str(key)
        if not key:
            self.clear_selection()
        elif add:
            self.set_selection(self._sel - {key} if key in self._sel else self._sel | {key})
        else:
            self.set_selection(() if self._sel == {key} else {key})


# ====================================================================== the chips
class _Chip(QAbstractButton):
    """One pill-shaped chip: [dot] label [count] [badge] [▾]; checked = selected."""

    def __init__(self, bar: FacetBar, key: str, menu: bool = False):
        super().__init__(bar)
        # (no Python reference back to the bar: a wrapper cycle could be collected on another thread)
        self.key, self.menu = key, menu
        self.label, self.count, self.badge = "", "", ""
        self.dot: QColor | None = None
        self._dot_role: tuple[str, str] | None = None
        self.hover = False
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self._w: int | None = None

    def nextCheckState(self):  # noqa: N802 - Qt override: the model decides what is checked
        pass

    def set_content(self, label: str, count: str, badge: str = "", dot=None, tooltip: str = "",
                    enabled: bool = True) -> bool:
        """True when the chip's width may have changed."""
        changed = (label, count, badge, dot) != (self.label, self.count, self.badge, self._dot_role)
        self.label, self.count, self.badge, self._dot_role = label, count, badge, dot
        self.setToolTip(tooltip)
        self.setEnabled(enabled)
        self.setAccessibleName(f"{label} {count}".strip() + (f"（{badge}）" if badge else ""))
        if changed:
            self._w = None
            self.update()
        return changed

    def _fonts(self) -> tuple[QFont, QFont, QFont]:
        f = QFont(self.font())
        fb = QFont(f)
        fb.setWeight(QFont.DemiBold)
        return f, fb, theme.tabular(f)

    def sizeHint(self):  # noqa: N802 - Qt override
        if self._w is None:
            f, fb, fn = self._fonts()
            w = PAD + QFontMetrics(fb).horizontalAdvance(self.label) + PAD
            if self._dot_role is not None:
                w += 14
            if self.count:
                w += 5 + QFontMetrics(fn).horizontalAdvance(self.count)
            if self.badge:
                small = QFont(f)
                small.setPointSizeF(max(1.0, f.pointSizeF() * 0.9))
                w += 6 + QFontMetrics(small).horizontalAdvance(self.badge)
            if self.menu:
                w += 15
            self._w = w
        return QSize(self._w, CHIP_H)

    def minimumSizeHint(self):  # noqa: N802 - Qt override
        return self.sizeHint()

    def changeEvent(self, e):  # noqa: N802 - Qt override
        if e.type() == QEvent.FontChange:
            self._w = None
        super().changeEvent(e)

    def enterEvent(self, e):  # noqa: N802 - Qt override
        self.hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):  # noqa: N802 - Qt override
        self.hover = False
        self.update()
        super().leaveEvent(e)

    def contextMenuEvent(self, e):  # noqa: N802 - Qt override
        if self.key and not self.menu:
            self.parentWidget().context_requested.emit(self.key, e.globalPos())
            e.accept()
            return
        super().contextMenuEvent(e)

    def _dot_color(self) -> QColor | None:
        if self._dot_role is None:
            return None
        kind, value = self._dot_role
        return theme.dot_color(value) if kind == "platform" else theme.role_color(value)

    def paintEvent(self, e):  # noqa: N802 - Qt override
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.Antialiasing, True)
            f, fb, fn = self._fonts()
            r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            on = self.isChecked()
            dark = theme.current() == "dark"
            enabled = self.isEnabled()
            if on:
                p.setPen(QPen(theme.token("accent_text") if dark else theme.token("accent"), 1))
                p.setBrush(theme.token("sel"))
            else:
                p.setPen(QPen(theme.token("border_strong"), 1))
                p.setBrush(theme.token("hover") if (self.hover and enabled) else theme.token("btn"))
            p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
            if self.hasFocus():
                p.setPen(QPen(theme.token("accent_text"), 1.5))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(r.adjusted(1.5, 1.5, -1.5, -1.5), r.height() / 2 - 1.5, r.height() / 2 - 1.5)
            x = float(PAD)
            cy = r.center().y()
            dot = self._dot_color()
            if dot is not None:
                p.setPen(Qt.NoPen)
                p.setBrush(dot if enabled else theme.token("disabled"))
                p.drawEllipse(QRectF(x, cy - 4, 8, 8))
                x += 14
            text = theme.token("text") if enabled else theme.token("disabled")
            font = fb if on else f
            p.setFont(font)
            p.setPen(text)
            # (the width is sized for the bold label; the count follows the label as drawn: the same gap on every chip)
            lw = QFontMetrics(font).horizontalAdvance(self.label)
            p.drawText(QRectF(x, r.top(), lw + 4, r.height()), Qt.AlignVCenter | Qt.AlignLeft, self.label)
            x += lw
            if self.count:
                x += 5
                p.setFont(fn)
                p.setPen(theme.token("accent_text") if on and enabled else (theme.token("muted") if enabled
                                                                             else theme.token("disabled")))
                cw = QFontMetrics(fn).horizontalAdvance(self.count)
                p.drawText(QRectF(x, r.top(), cw + 4, r.height()), Qt.AlignVCenter | Qt.AlignLeft, self.count)
                x += cw
            if self.badge:
                small = QFont(f)
                small.setPointSizeF(max(1.0, f.pointSizeF() * 0.9))
                x += 6
                p.setFont(small)
                p.setPen(theme.token("warn") if enabled else theme.token("disabled"))
                bw = QFontMetrics(small).horizontalAdvance(self.badge)
                p.drawText(QRectF(x, r.top(), bw + 4, r.height()), Qt.AlignVCenter | Qt.AlignLeft, self.badge)
                x += bw
            if self.menu:
                pen = QPen(theme.token("muted"), 1.3)
                pen.setCapStyle(Qt.RoundCap)
                pen.setJoinStyle(Qt.RoundJoin)
                p.setPen(pen)
                p.setBrush(Qt.NoBrush)
                ax, ay = x + 7, cy - 1.5
                p.drawPolyline([QPoint(int(ax), int(ay)), QPoint(int(ax + 3), int(ay + 3)),
                                QPoint(int(ax + 6), int(ay))])
        finally:
            p.end()


class FacetBar(QWidget):
    """A labelled row of filter chips for one :class:`FacetModel` (module docstring)."""

    context_requested = Signal(str, QPoint)

    def __init__(self, title: str, model: FacetModel, *, multi: bool, all_label: str = "全部", max_rows: int = 2,
                 parent: QWidget | None = None):
        super().__init__(parent)
        self.model = model
        self.multi = bool(multi)
        self.all_label = all_label
        self.max_rows = max(1, int(max_rows))
        self.title_label = QLabel(title, self)
        self.title_label.setForegroundRole(QPalette.PlaceholderText)
        self.title_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.setAccessibleName(title)
        self.all_chip = _Chip(self, "")
        self.all_chip.clicked.connect(lambda: self.model.clear_selection())
        self.more_chip = _Chip(self, "+", menu=True)
        self.more_chip.clicked.connect(self._open_menu)
        self.more_chip.hide()
        self.chips: dict[str, _Chip] = {}
        self.hidden_keys: list[str] = []
        self._trailing: QWidget | None = None
        self._menu: QMenu | None = None
        sp = QSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        sp.setHeightForWidth(True)
        self.setSizePolicy(sp)
        model.changed.connect(self._sync)
        # (bound methods only: Qt drops them with the bar, also when the model lives on)
        model.selection_changed.connect(self._selection_changed)
        self._sync()

    # ------------------------------------------------------------ API
    @property
    def title(self) -> str:
        return self.title_label.text()

    def set_trailing(self, widget: QWidget | None) -> None:
        """Put ``widget`` (the search box, a combo …) at the right end of the first row."""
        if self._trailing is not None and self._trailing is not widget:
            self._trailing.hide()
            self._trailing.setParent(None)
        self._trailing = widget
        if widget is not None:
            widget.setParent(self)
            widget.show()
        self._relayout()

    def trailing(self) -> QWidget | None:
        return self._trailing

    def save_state(self) -> str:
        """The selection as a short JSON text (for ui_state.ini)."""
        return json.dumps({"v": 1, "sel": sorted(self.model.selection())}, ensure_ascii=False)

    def restore_state(self, state) -> bool:
        """Select what :meth:`save_state` saved; False (selection unchanged) for anything unreadable."""
        try:
            data = json.loads(str(state or ""))
            sel = data.get("sel") if isinstance(data, dict) else None
            if not isinstance(sel, list) or not all(isinstance(k, str) for k in sel):
                return False
        except (TypeError, ValueError):
            return False
        if not self.multi and len(sel) > 1:
            sel = sel[:1]
        self.model.set_selection(sel)
        return True

    def visible_keys(self) -> list[str]:
        """The facet keys shown as chips now (the others are in the 「+N」 menu)."""
        return [k for k, c in self.chips.items() if c.isVisible()]

    # ------------------------------------------------------------ chips
    def _sync(self) -> None:
        facets = self.model.facets()
        keys = [f.key for f in facets]
        widths = False
        for k in list(self.chips):
            if k not in keys:
                c = self.chips.pop(k)
                c.hide()
                c.deleteLater()
                widths = True
        for f in facets:
            c = self.chips.get(f.key)
            if c is None:
                c = _Chip(self, f.key)
                c.clicked.connect(lambda _=False, key=f.key: self._clicked(key))
                self.chips[f.key] = c
                widths = True
            dot = ("platform", f.platform) if f.platform else (("role", f.role) if f.role else None)
            widths |= c.set_content(f.label, count_text(f.count), f.badge, dot, f.tooltip, f.enabled)
        if list(self.chips) != keys:                       # dict order = display order
            self.chips = {k: self.chips[k] for k in keys}
            widths = True
        widths |= self.all_chip.set_content(self.all_label, count_text(self.model.total()))
        self._sync_checks()
        if widths:
            self._relayout()

    def _selection_changed(self, _keys=None) -> None:
        self._sync_checks()
        self._relayout()

    def _sync_checks(self) -> None:
        sel = self.model.selection()
        self.all_chip.setChecked(not sel)
        for k, c in self.chips.items():
            c.setChecked(k in sel)
        self.more_chip.setChecked(any(k in sel for k in self.hidden_keys))

    def _clicked(self, key: str) -> None:
        add = self.multi and bool(QApplication.keyboardModifiers() & Qt.ControlModifier)
        self.model.pick(key, add=add)

    def _open_menu(self) -> None:
        if not self.hidden_keys:
            return
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        for k in self.hidden_keys:
            f = self.model.facet(k)
            if f is None:
                continue
            text = f"{f.label}  {count_text(f.count)}" + (f"  {f.badge}" if f.badge else "")
            a = menu.addAction(text)
            a._facet = f
            a.setData(k)
            if f.platform:
                a.setIcon(theme.mark_icon(f.platform))
            a.setCheckable(True)
            a.setChecked(k in self.model.selection())
            a.setEnabled(f.enabled)
            if f.tooltip:
                a.setToolTip(f.tooltip)
            a.triggered.connect(lambda _=False, key=k: self._clicked(key))
        self._menu = menu
        menu.installEventFilter(self)
        self.model.freeze()
        try:
            menu.exec(self.more_chip.mapToGlobal(QPoint(0, self.more_chip.height())))
        finally:
            self._menu = None
            self.model.thaw()
            menu.deleteLater()

    def eventFilter(self, watched, event):  # noqa: N802 - Qt override
        if watched is self._menu and event.type() == QEvent.ContextMenu:
            action = watched.actionAt(event.pos())
            if action is not None and action.data():
                self.context_requested.emit(str(action.data()), event.globalPos())
                event.accept()
                return True
        return super().eventFilter(watched, event)

    def _more_content(self, hidden: list[str]) -> tuple[str, str, str]:
        facets = [self.model.facet(k) for k in hidden]
        facets = [f for f in facets if f is not None]
        selected = [f.label for f in facets if f.key in self.model.selection()]
        label = (selected[0] + " " if selected else "") + f"+{len(hidden)}"
        important = next((f for f in sorted(facets, key=self._keep_priority, reverse=True) if f.badge), None)
        badge = important.badge if important else ""
        tip = "\n".join(f"{f.label} · {count_text(f.count)}" + (f" · {f.badge}" if f.badge else "") for f in facets)
        return label, badge, tip

    def _keep_priority(self, f: Facet) -> tuple:
        badge = f.badge or ""
        severity = (5 if "验证" in badge else 4 if "登录" in badge else
                    3 if "暂停" in badge or "⏸" in badge else 2 if badge else 0)
        return (f.key in self.model.selection(), severity, max(0, f.count), -self.model.keys().index(f.key))

    def _more_width(self, hidden: list[str]) -> int:
        label, badge, _tip = self._more_content(hidden)
        f, fb, _fn = self.more_chip._fonts()
        width = PAD * 2 + QFontMetrics(fb).horizontalAdvance(label) + 15
        if badge:
            small = QFont(f)
            small.setPointSizeF(max(1.0, f.pointSizeF() * 0.9))
            width += 6 + QFontMetrics(small).horizontalAdvance(badge)
        return width

    # ------------------------------------------------------------ geometry
    def _title_w(self) -> int:
        return self.title_label.sizeHint().width()

    def _trail_size(self) -> QSize:
        t = self._trailing
        if t is None or t.isHidden():
            return QSize(0, 0)
        s = t.sizeHint().expandedTo(t.minimumSizeHint()).expandedTo(t.minimumSize())
        return s.boundedTo(t.maximumSize())

    def _plan(self, width: int) -> tuple[list[tuple[_Chip, int, int]], list[str], int, int, tuple[int, int] | None]:
        """Where every chip goes for ``width``: ([(chip, x, row)], hidden keys, rows used, height of row 0, the
        (x, row) of the 「+N」 chip or None)."""
        x0 = self._title_w() + TITLE_GAP
        trail = self._trail_size()
        row0_h = max(CHIP_H, trail.height())
        rights = [width - (trail.width() + TRAIL_GAP if trail.width() else 0)] + [width] * (self.max_rows - 1)
        keys = list(self.chips)
        hidden_set: set[str] = set()
        removable = sorted((self.model.facet(k) for k in keys), key=self._keep_priority)
        while True:
            hidden = [k for k in keys if k in hidden_set]
            placed: list[tuple[_Chip, int, int]] = []
            row, x = 0, x0
            overflow = False
            more_at = None
            items = [self.all_chip] + [self.chips[k] for k in keys if k not in hidden_set]
            widths = [(c, c.sizeHint().width()) for c in items]
            if hidden:
                widths.append((None, self._more_width(hidden)))
            for c, w in widths:
                while x + w > rights[row] and x > x0 and row < self.max_rows - 1:
                    row, x = row + 1, x0
                if x + w > rights[row] and x > x0:
                    overflow = True
                    break
                if c is None:
                    more_at = (x, row)
                else:
                    placed.append((c, x, row))
                x += w + CHIP_GAP
            if not overflow:
                break
            candidate = next((f for f in removable if f.key not in hidden_set), None)
            if candidate is None:
                # Below the minimum useful width all choices remain reachable in the overflow menu.
                placed = [(self.all_chip, x0, 0)]
                more_at = (x0 + self.all_chip.sizeHint().width() + CHIP_GAP, 0)
                break
            hidden_set.add(candidate.key)
        rows = max([r for _c, _x, r in placed] + ([more_at[1]] if more_at else [0])) + 1
        return placed, hidden, rows, row0_h, more_at

    def _height_for(self, rows: int, row0_h: int) -> int:
        return row0_h + (rows - 1) * (CHIP_H + ROW_GAP)

    def hasHeightForWidth(self) -> bool:  # noqa: N802 - Qt override
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - Qt override
        _placed, _hidden, rows, row0_h, _more = self._plan(max(1, width))
        return self._height_for(rows, row0_h)

    def sizeHint(self):  # noqa: N802 - Qt override
        w = self._title_w() + TITLE_GAP + sum(c.sizeHint().width() + CHIP_GAP for c in
                                              [self.all_chip, *self.chips.values()])
        t = self._trail_size()
        if t.width():
            w += TRAIL_GAP + t.width()
        return QSize(w, max(CHIP_H, t.height()))

    def minimumSizeHint(self):  # noqa: N802 - Qt override
        t = self._trail_size()
        w = self._title_w() + TITLE_GAP + self.all_chip.sizeHint().width() + CHIP_GAP + 60
        return QSize(w + (TRAIL_GAP + t.width() if t.width() else 0), max(CHIP_H, t.height()))

    def resizeEvent(self, e):  # noqa: N802 - Qt override
        super().resizeEvent(e)
        self._relayout()

    def showEvent(self, e):  # noqa: N802 - Qt override
        super().showEvent(e)
        self._relayout()

    @staticmethod
    def _row_y(row: int, row0_h: int) -> int:
        return (row0_h - CHIP_H) // 2 if row == 0 else row0_h + ROW_GAP + (row - 1) * (CHIP_H + ROW_GAP)

    def _relayout(self) -> None:
        width = max(1, self.width())
        placed, hidden, rows, row0_h, more_at = self._plan(width)
        self.hidden_keys = hidden
        label, badge, tip = self._more_content(hidden)
        self.more_chip.set_content(label, "", badge=badge, tooltip=tip)
        self._sync_checks()
        tw = self._title_w()
        self.title_label.setGeometry(0, 0, tw, row0_h)
        shown = set()
        for c, x, row in placed:
            c.setGeometry(x, self._row_y(row, row0_h), c.sizeHint().width(), CHIP_H)
            c.show()
            shown.add(c)
        for c in [self.all_chip, *self.chips.values()]:
            if c not in shown:
                c.hide()
        if more_at is not None:
            x, row = more_at
            self.more_chip.setGeometry(x, self._row_y(row, row0_h), self.more_chip.sizeHint().width(), CHIP_H)
            self.more_chip.show()
            self.more_chip.raise_()
        else:
            self.more_chip.hide()
        t = self._trail_size()
        if self._trailing is not None and t.width():
            self._trailing.setGeometry(width - t.width(), (row0_h - t.height()) // 2, t.width(), t.height())
        self._sync_checks()
        h = self._height_for(rows, row0_h)
        if self.minimumHeight() != h or self.maximumHeight() != h:
            self.setFixedHeight(h)
            self.updateGeometry()
