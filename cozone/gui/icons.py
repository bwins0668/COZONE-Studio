"""v0.16 icons (contract C3): one glyph of the Windows icon font per icon - Segoe Fluent Icons on Windows 11, Segoe
MDL2 Assets on Windows 10, both referenced by name, nothing shipped or downloaded.

* ``icon(name, role='text', size=16, badge=False)``: a QIcon whose engine paints the glyph in the colour of ``role`` at
  paint time, so a theme switch needs no new icons; ``badge`` adds a red dot at the top right (「有新版本」); without
  either font (offscreen tests) the engine paints the matching QStyle standard icon instead.
* ``draw(p, rect, name, color, px=None)``: the glyph straight into a painter.
* v0.17, a glyph next to a label: ``icon_button(btn, name, role='text')`` gives a button its glyph in an icon box that
  keeps 3 px on the glyph's left and the label ``BUTTON_GAP`` px away from the glyph's ink (Qt starts a label 2 px
  after the icon box; a glyph centred in a box 6 px wider left 5 - 9 px, depending on how wide its ink is and on the
  label's first letter).  In a box of a fixed size (the toolbar's) ``icon(..., lead=label_lead(text, font))`` does the
  same: ``lead`` is how far before the right edge of the box the ink ends.  Without a lead the glyph is centred in a
  square box as ever; in a box clearly wider than high - which is there for the label after it - it takes
  ``DEFAULT_LEAD``, and ``lead=CENTERED`` centres it there (a toolbar button without a label).
* ``GLYPHS``: name -> code point, only code points both fonts have.
"""
from __future__ import annotations

import shiboken6
from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetricsF, QIcon, QIconEngine, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QStyle

from . import theme

FAMILIES = ("Segoe Fluent Icons", "Segoe MDL2 Assets")
GLYPHS: dict[str, int] = {
    "folder_open": 0xE838, "folder": 0xE8B7, "sync": 0xE895, "library": 0xE8F1, "contact": 0xE77B,
    "settings": 0xE713, "pause": 0xE769, "play": 0xE768, "retry": 0xE72C, "refresh": 0xE72C, "broom": 0xEA99,
    "log": 0xE8A5, "document": 0xE8A5, "health": 0xE95E, "kernel": 0xE950, "more": 0xE712, "search": 0xE721,
    "filter": 0xE71C, "download": 0xE896, "upload": 0xE898, "import": 0xE8B5, "paste": 0xE77F, "sliders": 0xE9E9,
    "warning": 0xE7BA, "error": 0xE783, "info": 0xE946, "check": 0xE73E, "done": 0xE930, "close": 0xE711,
    "clear": 0xE894, "copy": 0xE8C8, "delete": 0xE74D, "link": 0xE71B, "chev_up": 0xE70E, "chev_down": 0xE70D,
    "chev_left": 0xE76B, "chev_right": 0xE76C, "list": 0xE8FD, "grid": 0xE8A9, "star": 0xE734, "star_fill": 0xE735,
    "globe": 0xE774, "video": 0xE714, "picture": 0xE8B9, "clock": 0xE823, "stopwatch": 0xE916, "speed": 0xEC4A,
    "tag": 0xE8EC, "sort": 0xE8CB, "archive": 0xE7B8, "lock": 0xE72E, "people": 0xE716, "calendar": 0xE787,
    "open_file": 0xE8E5, "history": 0xE81C, "monitor": 0xE7F4, "palette": 0xE790, "dot": 0xEA3B,
}
# without the icon fonts: the QStyle picture closest in meaning
FALLBACK: dict[str, QStyle.StandardPixmap] = {
    "folder_open": QStyle.SP_DirOpenIcon, "folder": QStyle.SP_DirIcon, "sync": QStyle.SP_BrowserReload,
    "library": QStyle.SP_FileDialogDetailedView, "contact": QStyle.SP_DialogApplyButton,
    "settings": QStyle.SP_FileDialogContentsView, "pause": QStyle.SP_MediaPause, "play": QStyle.SP_MediaPlay,
    "retry": QStyle.SP_BrowserReload, "refresh": QStyle.SP_BrowserReload, "broom": QStyle.SP_DialogResetButton,
    "log": QStyle.SP_FileIcon, "document": QStyle.SP_FileIcon, "health": QStyle.SP_MessageBoxInformation,
    "kernel": QStyle.SP_ArrowUp, "more": QStyle.SP_ToolBarHorizontalExtensionButton,
    "search": QStyle.SP_FileDialogContentsView, "filter": QStyle.SP_FileDialogListView,
    "download": QStyle.SP_ArrowDown, "upload": QStyle.SP_ArrowUp, "import": QStyle.SP_DialogOpenButton,
    "paste": QStyle.SP_DialogOpenButton, "sliders": QStyle.SP_FileDialogDetailedView,
    "warning": QStyle.SP_MessageBoxWarning, "error": QStyle.SP_MessageBoxCritical,
    "info": QStyle.SP_MessageBoxInformation, "check": QStyle.SP_DialogApplyButton,
    "done": QStyle.SP_DialogApplyButton, "close": QStyle.SP_DialogCloseButton, "clear": QStyle.SP_DialogResetButton,
    "copy": QStyle.SP_FileLinkIcon, "delete": QStyle.SP_TrashIcon, "link": QStyle.SP_FileLinkIcon,
    "chev_up": QStyle.SP_ArrowUp, "chev_down": QStyle.SP_ArrowDown, "chev_left": QStyle.SP_ArrowLeft,
    "chev_right": QStyle.SP_ArrowRight, "list": QStyle.SP_FileDialogListView,
    "grid": QStyle.SP_FileDialogDetailedView, "history": QStyle.SP_BrowserReload,
}
BADGE_SHARE = 0.42              # the badge dot's diameter, as a share of the icon size
# v0.17, a glyph next to a label (module docstring); px at 100 %, at the glyph size of 16 px
GLYPH_PX = 16
BUTTON_ICON_BOX = QSize(22, 16)  # the icon box of a full-width glyph: 3 px on either side (also without the icon font)
BUTTON_LEFT = 3.0               # icon_button: free px on the left of the glyph's ink
BUTTON_GAP = 7.0                # from the glyph's ink to the label's ink (6 - 8 px; 9 - 12 device px at 150 %)
LABEL_OFFSET = 2.0              # where Qt starts a button's label after its icon box (push and tool buttons alike)
LEAD_RANGE = (2.0, 6.0)         # label_lead never leaves this
DEFAULT_LEAD = 4.4              # a wide box whose icon names no lead: a label then starts 6.5 - 7.7 px after the ink
WIDE_BOX = 1.25                 # a box this many times as wide as high (20 x 16 and wider) is "wide": a label follows
CENTERED = -1.0                 # icon(lead=CENTERED): centred also in a wide box
BADGE_OVERHANG = 2.0            # the badge dot reaches this far to the right of a glyph that is placed by a lead
_family: str | None = None
_family_known = False
_CLONES: list = []              # engines handed to Qt by GlyphEngine.clone (kept until Qt deletes them)
_INK: dict = {}                 # (family, code point, px) -> (advance, ink left, ink right)


def family() -> str | None:
    """The icon font this system has (Segoe Fluent Icons, else Segoe MDL2 Assets), None without either."""
    global _family, _family_known
    if not _family_known:
        _family = next((f for f in FAMILIES if QFontDatabase.hasFamily(f)), None)
        _family_known = True
    return _family


def refresh() -> None:
    """Look for the icon fonts again (after an application font was added or removed)."""
    global _family_known
    _family_known = False
    _INK.clear()


def glyph_font(px: float, fam: str | None = None) -> QFont:
    f = QFont(fam or family() or FAMILIES[-1])
    f.setPixelSize(max(1, int(round(px))))
    f.setStyleStrategy(QFont.NoFontMerging)      # never a fallback font's box for a private-use code point
    return f


def _color(color) -> QColor:
    if isinstance(color, QColor):
        return QColor(color)
    s = str(color or "text")
    if s.startswith("#"):
        return QColor(s)
    return theme.role_color(s)


def glyph_ink(name: str, px: float = GLYPH_PX) -> tuple[float, float, float] | None:
    """``(advance, ink left, ink right)`` of glyph ``name`` at ``px`` pixels, x counted from where the glyph starts
    (most glyphs fill their 16 px, a few are 11 - 14 px wide); None without the icon font or the glyph."""
    cp = GLYPHS.get(name)
    fam = family()
    if cp is None or fam is None:
        return None
    font = glyph_font(px, fam)
    key = (fam, cp, font.pixelSize())
    got = _INK.get(key)
    if got is None:
        fm = QFontMetricsF(font)
        box = fm.tightBoundingRect(chr(cp))
        got = _INK[key] = (float(fm.horizontalAdvance(chr(cp))), float(box.left()), float(box.right()))
    return got


def label_lead(text: str, font: QFont | None = None) -> float:
    """For a glyph in an icon box followed by the label ``text`` (drawn in ``font``, default: the application font):
    how many px before the right edge of the box the glyph's ink must end so that the label's ink starts
    ``BUTTON_GAP`` px after it.  Qt starts the label ``LABEL_OFFSET`` px after the box, and the first letter brings
    white space of its own (「日」 2 px, most others next to none)."""
    ch = str(text or "").replace("&", "").strip()[:1]
    bearing = 0.0
    if ch:
        if font is None:
            font = QApplication.font()
        bearing = max(0.0, float(QFontMetricsF(font).tightBoundingRect(ch).left()))
    return max(LEAD_RANGE[0], min(LEAD_RANGE[1], BUTTON_GAP - LABEL_OFFSET - bearing))


def draw(p: QPainter, rect, name: str, color, px: float | None = None, lead: float | None = None) -> bool:
    """Paint glyph ``name`` in ``rect`` in ``color`` (a QColor, '#rrggbb' or a colour role): centred, or with
    ``lead`` (px at a 16 px glyph, scaled with it) between its ink and the right edge of ``rect`` - a glyph that has
    a label after it (:func:`label_lead`).  False when there is no icon font or no such glyph (nothing painted)."""
    cp = GLYPHS.get(name)
    fam = family()
    if cp is None or fam is None:
        return False
    r = QRectF(rect)
    p.save()
    try:
        p.setRenderHint(QPainter.TextAntialiasing, True)
        font = glyph_font(px or min(r.width(), r.height()), fam)
        p.setFont(font)
        p.setPen(_color(color))
        ink = glyph_ink(name, font.pixelSize()) if lead is not None else None
        if ink is None:
            p.drawText(r, Qt.AlignCenter, chr(cp))
        else:
            adv, _left, right = ink
            x = r.right() - float(lead) * font.pixelSize() / GLYPH_PX - right
            p.drawText(QRectF(x, r.top(), adv, r.height()), Qt.AlignCenter | Qt.TextDontClip, chr(cp))
    finally:
        p.restore()
    return True


def _draw_badge(p: QPainter, r: QRectF) -> None:
    d = max(4.0, min(r.width(), r.height()) * BADGE_SHARE)
    dot = QRectF(r.right() - d, r.top(), d, d)
    p.save()
    try:
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(theme.token("error_fill"))
        p.drawEllipse(dot)
    finally:
        p.restore()


class GlyphEngine(QIconEngine):
    """One glyph at any size and device pixel ratio, coloured when it is painted (the theme of that moment)."""

    def __init__(self, name: str, role: str = "text", size: int = 16, badge: bool = False,
                 lead: float | None = None):
        super().__init__()
        self.name, self.role, self.size, self.badge = str(name), role, int(size), bool(badge)
        self.lead = None if lead is None else float(lead)       # (v0.17: see lead_in)

    def lead_in(self, r: QRectF) -> float | None:
        """Where the glyph sits in the box ``r``: None = centred, else the px (at a 16 px glyph) between its ink and
        the right edge.  Its own lead; without one, ``DEFAULT_LEAD`` in a wide box (a label follows the icon)."""
        if self.lead is not None:
            return None if self.lead < 0 else self.lead
        return DEFAULT_LEAD if r.height() > 0 and r.width() >= r.height() * WIDE_BOX else None

    def _paint_into(self, p: QPainter, rect: QRect, mode) -> None:
        r = QRectF(rect)
        color = theme.token("disabled") if mode == QIcon.Disabled else _color(self.role)
        lead = self.lead_in(r)
        if not draw(p, r, self.name, color, lead=lead):
            lead = None
            sp = FALLBACK.get(self.name, QStyle.SP_FileIcon)
            app = QApplication.instance()
            if app is not None:
                # No icon font: tint the style's picture to a single ink so the fallback stays monochrome
                # (the colour emoji / Fusion pictures read as dated next to the flat theme).
                ic = app.style().standardIcon(sp)
                pm = ic.pixmap(QSize(max(1, int(r.width())), max(1, int(r.height()))))
                mono = QPixmap(pm.size())
                mono.fill(Qt.transparent)
                mp = QPainter(mono)
                mp.drawPixmap(0, 0, pm)
                mp.setCompositionMode(QPainter.CompositionMode_SourceIn)
                mp.fillRect(mono.rect(), color)
                mp.end()
                target = QRect(0, 0, mono.width(), mono.height())
                target.moveCenter(r.toRect().center())
                p.drawPixmap(target, mono)
        if self.badge:
            if lead is not None:                 # (the dot sits on the glyph's corner, not on the box's)
                k = min(r.width(), r.height()) / GLYPH_PX
                r = QRectF(r.left(), r.top(), max(1.0, r.width() - (lead - BADGE_OVERHANG) * k), r.height())
            _draw_badge(p, r)

    def paint(self, painter, rect, mode, state):  # noqa: ARG002 - Qt override
        self._paint_into(painter, QRect(rect), mode)

    def pixmap(self, size, mode, state):  # noqa: ARG002 - Qt override
        pm = QPixmap(QSize(max(1, size.width()), max(1, size.height())))
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        try:
            self._paint_into(p, QRect(QPoint(0, 0), pm.size()), mode)
        finally:
            p.end()
        return pm

    def scaledPixmap(self, size, mode, state, scale):  # noqa: N802, ARG002 - Qt override
        s = max(1.0, float(scale or 1.0))
        pm = QPixmap(QSize(max(1, round(size.width() * s)), max(1, round(size.height() * s))))
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        try:
            self._paint_into(p, QRect(QPoint(0, 0), pm.size()), mode)
        finally:
            p.end()
        pm.setDevicePixelRatio(s)
        return pm

    def availableSizes(self, mode=QIcon.Normal, state=QIcon.Off):  # noqa: N802, ARG002 - Qt override
        return [QSize(self.size, self.size)]

    def key(self) -> str:
        return "og_glyph"

    def clone(self):
        # Qt keeps the clone (a copied icon that changes), but PySide leaves it owned by Python: without a reference
        # here it is deleted at once and the copy's next paint aborts.  Held until Qt deletes it (no longer valid).
        _CLONES[:] = [e for e in _CLONES if shiboken6.isValid(e)]
        e = GlyphEngine(self.name, self.role, self.size, self.badge, self.lead)
        _CLONES.append(e)
        return e


def icon(name: str, *, role: str = "text", size: int = 16, badge: bool = False, lead: float | None = None) -> QIcon:
    """The icon ``name`` (:data:`GLYPHS`) in the colour of ``role`` (a colour role such as 'text', 'muted', 'accent',
    or '#rrggbb'), with a red dot at its top right when ``badge``.  ``lead`` (v0.17) says where the glyph sits in an
    icon box wider than itself, which is the box of a button with a label after the icon (the toolbar's): the
    glyph's ink ends that many px before the right edge of the box (:func:`label_lead` gives the number for one
    label); None = ``DEFAULT_LEAD`` in such a wide box, centred in a square one; ``CENTERED`` = centred in any box
    (a button without a label)."""
    return QIcon(GlyphEngine(name, role, size, badge, lead))


def icon_button(btn, name: str, *, role: str = "text") -> None:
    """Give ``btn`` - a QPushButton or QToolButton that shows its label next to its icon - the glyph ``name`` in the
    colour of ``role`` and the icon box that goes with it: ``BUTTON_LEFT`` px free on the left of the glyph's ink, and
    as much on its right as puts the label ``BUTTON_GAP`` px after the ink (with a 16 x 16 box the label touched the
    glyph).  A full-width glyph gets about :data:`BUTTON_ICON_BOX`; that is also the box without the icon font, where
    the style's own picture is centred in it.  Call it once the button has its text."""
    text = str(btn.text() or "").strip()
    ink = glyph_ink(name) if text else None
    if ink is None or not 4.0 <= ink[2] - ink[1] <= GLYPH_PX + 1.0:
        btn.setIcon(icon(name, role=role))
        btn.setIconSize(BUTTON_ICON_BOX)
        return
    lead = label_lead(text, btn.font())
    btn.setIcon(icon(name, role=role, lead=lead))
    btn.setIconSize(QSize(round(BUTTON_LEFT + (ink[2] - ink[1]) + lead), GLYPH_PX))
