"""v0.16 integration errata of the shared files (gui/facets.py, core/notify_policy.py, core/events.py, gui/icons.py).

* A filter chip puts its count the same few pixels after the label on every chip, selected or not: the label was
  measured in the bold font of a selected chip, so an unselected 「Instagram」 had twice the gap of 「微博」.
* The notice of a platform paused automatically (``platform:<p>``) is an important notice: it comes back after a
  routine one.
* ``Emitter.reason`` sends the ``reason`` event exactly as ``errors.tell_reason`` does.
* An icon of ``icons.icon`` that Qt copies on a change (``QIcon.addPixmap`` on a shared copy: Qt asks the engine for
  ``clone()``) keeps painting: PySide left the clone owned by Python, which deleted it at once, and the next paint of
  the copy aborted the process.  Runs in a child process.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QRectF
from PySide6.QtGui import QFont, QFontDatabase, QFontMetrics, QPainter

from cozone.gui import facets as F
from tests import qt_helpers

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


# ====================================================================== facet chips
@pytest.fixture
def segoe():
    """Segoe UI regular + semibold (the offscreen platform has no fonts of its own; removed again afterwards)."""
    fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    files = [fonts / "segoeui.ttf", fonts / "seguisb.ttf"]
    if not all(f.exists() for f in files):
        pytest.skip("no Segoe UI on this machine")
    ids = [QFontDatabase.addApplicationFont(str(f)) for f in files]
    try:
        f = QFont("Segoe UI")
        f.setPointSizeF(9.5)
        yield f
    finally:
        for i in ids:
            if i >= 0:
                QFontDatabase.removeApplicationFont(i)


class _Recorder(QPainter):
    """A QPainter that notes every drawText(rect, flags, text): (left, text, font)."""

    texts: list = []

    def drawText(self, *args):  # noqa: N802 - Qt override
        if len(args) == 3 and isinstance(args[2], str):
            _Recorder.texts.append((QRectF(args[0]).left(), args[2], QFont(self.font())))
        return super().drawText(*args)


def test_every_chip_puts_its_count_the_same_gap_after_the_label(segoe, monkeypatch):
    bold = QFont(segoe)
    bold.setWeight(QFont.DemiBold)
    assert QFontMetrics(bold).horizontalAdvance("Instagram") > QFontMetrics(segoe).horizontalAdvance("Instagram"), \
        "the semibold face is wider: what the gap depended on"
    monkeypatch.setattr(F, "QPainter", _Recorder)
    model = F.FacetModel()
    model.set_facets([F.Facet("instagram", "Instagram", 30000, platform="instagram"),
                      F.Facet("weibo", "微博", 5000, platform="weibo")])
    bar = F.FacetBar("平台", model, multi=True)
    try:
        bar.setFont(segoe)
        bar.resize(900, 40)
        gaps = {}
        for selected in (False, True):
            model.set_selection({"instagram", "weibo"} if selected else ())
            for key, chip in [("全部", bar.all_chip), *bar.chips.items()]:
                width = chip.sizeHint().width()
                _Recorder.texts.clear()
                chip.grab()
                (lx, label, lf), (cx, count, _cf) = _Recorder.texts[:2]
                assert label == chip.label and count == chip.count
                gaps[(key, selected)] = round(cx - lx - QFontMetrics(lf).horizontalAdvance(label), 2)
                assert chip.sizeHint().width() == width, "a chip keeps its width when it is selected"
        assert set(gaps.values()) == {5}, gaps
    finally:
        bar.deleteLater()


# ====================================================================== theme.apply
def test_applying_the_shown_theme_again_repolishes_nothing_a_switch_still_does():
    from PySide6.QtCore import QEvent, QObject
    from PySide6.QtWidgets import QApplication, QPushButton

    from cozone.gui import theme as T

    class Seen(QObject):
        n = 0

        def eventFilter(self, obj, ev):  # noqa: N802 - Qt override
            if ev.type() in (QEvent.StyleChange, QEvent.PaletteChange):
                Seen.n += 1
            return False

    app = QApplication.instance()
    b = QPushButton("x")
    seen = Seen()
    b.installEventFilter(seen)
    try:
        T.apply("light")
        b.ensurePolished()
        Seen.n = 0
        T.apply("light")
        T.apply("light")
        assert Seen.n == 0, "the theme it shows: nothing set again, no widget re-polished"
        T.apply("dark")
        assert Seen.n > 0 and T.is_dark() and app.styleSheet() == T.stylesheet("dark")
        assert app.palette() == T.palette("dark")
        Seen.n = 0
        T.apply("light")
        assert Seen.n > 0 and not T.is_dark() and app.styleSheet() == T.stylesheet("light")
    finally:
        T.apply("light")
        b.removeEventFilter(seen)
        b.deleteLater()


# ====================================================================== important notices
def test_an_automatic_pause_notice_comes_back_after_a_routine_one():
    """The notice of a platform paused automatically (key ``platform:<p>``, 「继续本平台」) is important: a routine
    persistent notice covers it for a while only, and a flood of routine notices never pushes it out of the history."""
    from cozone.gui.mw_safety import PAUSE_SOFT
    from cozone.gui.notice_bar import HISTORY, NoticeBar

    bar = NoticeBar()
    try:
        pause = PAUSE_SOFT.format(label="Instagram", n=1)        # (the product's own wording)
        bar.push(pause, level="warn", key="platform:instagram", counted=False, actions=[("继续本平台", lambda: None)])
        bar.push("今天自动更新 2 批，均无新内容", key="auto:quiet:2026-11-12", counted=False)
        assert bar.current == "今天自动更新 2 批，均无新内容" and bar.sticky == pause
        bar._expire()                                    # (the routine notice's time over the important one)
        assert bar.current == pause and bar.action_labels == ["继续本平台"]
        for i in range(HISTORY + 5):
            bar.push(f"订阅更新：已加入 {i} 个任务", timeout_ms=8000)
        assert pause in bar.texts()
    finally:
        bar.deleteLater()


# ====================================================================== the reason event
def test_the_emitter_tells_a_reason_in_the_shape_tell_reason_sends():
    import io

    from cozone.core import errors, events

    for args in (("soft_block", "Reels"), ("anon_refused", "")):
        own, told = io.StringIO(), io.StringIO()
        events.Emitter(own).reason(*args)
        assert errors.tell_reason(events.Emitter(told), *args) is True
        assert own.getvalue() == told.getvalue()
        ev = events.parse_line(own.getvalue().strip())
        assert ev == ({"t": "reason", "code": args[0], "section": args[1]} if args[1]
                      else {"t": "reason", "code": args[0]})


# ====================================================================== glyph icons copied by Qt
CHILD = r'''
import gc
import os

from PySide6.QtCore import QSize
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import QApplication

app = QApplication([])
from cozone.gui import icons

for r in range(3):
    ic = icons.icon("kernel", badge=True)
    copy = QIcon(ic)
    copy.addPixmap(QPixmap(8, 8))          # changes a shared copy: Qt detaches it through the engine's clone()
    gc.collect()
    assert not copy.pixmap(QSize(16, 16)).isNull()
    del copy                               # Qt deletes the cloned engine
    gc.collect()
    assert not ic.pixmap(QSize(16, 16)).isNull()
assert len(icons._CLONES) <= 2, len(icons._CLONES)
print("OG-ICON-CLONE-OK", flush=True)
os._exit(0)
'''


def test_a_copied_glyph_icon_keeps_painting(child_env, og_tmp):
    env = child_env(og_tmp / "appdata")
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", CHILD], cwd=str(ROOT), env=env, capture_output=True,
                       timeout=120)
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace")
    assert p.returncode == 0 and "OG-ICON-CLONE-OK" in out, f"exit code {p.returncode:#x}\n{out}\n{err[-3000:]}"
