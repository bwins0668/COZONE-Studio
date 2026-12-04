"""Dark / light theme offscreen (gui/app.py): the two palettes differ and keep WCAG-level contrast, every
semantic colour (status / notice / platform tints) resolves to a palette-aware value in both modes, the
notice bar, task model and library dialog pick those up (and re-pick them on a palette change), and
``theme == "system"`` follows the OS colour scheme at runtime through ``colorSchemeChanged``.

v0.16: the theme moved to gui/theme.py (direction A: tokens -> palette + one generated style sheet); gui/app.py
re-exports the public names, the private ones are read from ``T`` (gui.theme).  The style sheet checks follow the
generated sheet (colours only from the tokens, inputs with an edge of >= 3:1), and the table rows have no stripes."""
from __future__ import annotations

import re

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

from cozone.core import scheduler as S
from cozone.core.library import Library
from cozone.core.models import TaskSpec
from cozone.gui import app as A
from cozone.gui import notice_bar as NB
from cozone.gui import task_model as TM
from cozone.gui import theme as T
from cozone.gui.library_dialog import LibraryDialog
from tests import qt_helpers

MIN_TEXT_CONTRAST = 4.5          # WCAG AA for normal text
MIN_ACCENT_CONTRAST = 3.0        # coloured status words / notice text on the window background


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _restore_light():
    yield
    A.apply_theme("light")


def _pal() -> QPalette:
    return QApplication.instance().palette()


def _status_fg(status: str) -> QColor:
    m = TM.TaskModel()
    st = S.TaskState(spec=TaskSpec(url="https://www.instagram.com/nasa/", platform="instagram", kind="profile",
                                   out_dir="x"))
    st.status = status
    m.upsert(st)
    return m.data(m.index(0, 3), TM.Qt.ForegroundRole)


# ====================================================================== palettes
def test_light_and_dark_palettes_differ_and_have_contrast():
    A.apply_theme("light")
    assert A.current_theme() == "light" and not A.is_dark()
    light = _pal()
    A.apply_theme("dark")
    assert A.current_theme() == "dark" and A.is_dark()
    dark = _pal()
    # Fusion is set once; with a stylesheet active app.style() is Qt's QStyleSheetStyle proxy over it
    # (v0.16: the flag and the luminance helper live in gui/theme.py)
    assert T._fusion_applied
    assert QApplication.instance().style().metaObject().className() in ("QFusionStyle", "QStyleSheetStyle")
    for role in (QPalette.Window, QPalette.Base, QPalette.Button, QPalette.WindowText, QPalette.Text):
        assert light.color(role) != dark.color(role), role
    assert T._luminance(dark.color(QPalette.Window)) < 0.1 < 0.8 < T._luminance(light.color(QPalette.Window))
    for p, name in ((light, "light"), (dark, "dark")):
        assert A.contrast(p.color(QPalette.WindowText), p.color(QPalette.Window)) >= MIN_TEXT_CONTRAST, name
        assert A.contrast(p.color(QPalette.Text), p.color(QPalette.Base)) >= MIN_TEXT_CONTRAST, name
        assert A.contrast(p.color(QPalette.ButtonText), p.color(QPalette.Button)) >= MIN_TEXT_CONTRAST, name
        assert A.contrast(p.color(QPalette.HighlightedText), p.color(QPalette.Highlight)) >= MIN_TEXT_CONTRAST, name
        assert A.contrast(p.color(QPalette.PlaceholderText), p.color(QPalette.Window)) >= MIN_ACCENT_CONTRAST, name
        assert A.contrast(p.color(QPalette.ToolTipText), p.color(QPalette.ToolTipBase)) >= MIN_TEXT_CONTRAST, name
        # disabled text is dimmer than normal text but still visible
        dis = p.color(QPalette.Disabled, QPalette.WindowText)
        assert A.contrast(dis, p.color(QPalette.Window)) < A.contrast(p.color(QPalette.WindowText), p.color(QPalette.Window))
        assert A.contrast(dis, p.color(QPalette.Window)) >= 2.0, name
        # the dark palette's 3D roles must not be the stock light ones (bright frame lines on dark windows)
    assert T._luminance(dark.color(QPalette.Light)) < 0.1 and T._luminance(dark.color(QPalette.Mid)) < 0.1
    assert A.palette_is_dark(dark) and not A.palette_is_dark(light)


def test_semantic_colors_resolve_per_theme_with_contrast():
    A.apply_theme("light")
    win_l = _pal().color(QPalette.Window)
    light = {k: A.ui_color(k) for k in A.SEMANTIC_COLORS}
    A.apply_theme("dark")
    win_d = _pal().color(QPalette.Window)
    dark = {k: A.ui_color(k) for k in A.SEMANTIC_COLORS}
    text_like = ["ok", "error", "warn", "running", "muted", "instagram", "x", "threads", "weibo", "bilibili",
                 "douyin", "tiktok"]
    for k in text_like:
        assert light[k].isValid() and dark[k].isValid()
        assert light[k] != dark[k], k
        assert A.contrast(light[k], win_l) >= MIN_ACCENT_CONTRAST, (k, light[k].name(), A.contrast(light[k], win_l))
        assert A.contrast(dark[k], win_d) >= MIN_ACCENT_CONTRAST, (k, dark[k].name(), A.contrast(dark[k], win_d))
    # badge: white text on the accent in both modes; placeholder tile glyph readable on the tile
    for d in (light, dark):
        assert A.contrast(d["badge_fg"], d["badge_bg"]) >= MIN_ACCENT_CONTRAST
        assert A.contrast(d["thumb_fg"], d["thumb_bg"]) >= 2.0
    assert A.ui_color("no-such-colour").isValid() is False
    assert A.ui_hex("ok", dark=True) == A.SEMANTIC_COLORS["ok"][1] and A.ui_hex("ok", dark=False) == A.SEMANTIC_COLORS["ok"][0]
    # v0.16: the sheet is generated per theme from the tokens - every colour it names is a token of that theme
    for theme in ("light", "dark"):
        hexes = {h.lower() for h in re.findall(r"#[0-9a-fA-F]{6}\b", T.stylesheet(theme))}
        tokens = {v.lower() for v in T.TOKENS[theme].values()}
        assert hexes and hexes <= tokens, (theme, sorted(hexes - tokens))
        assert "#255bc0" not in T.stylesheet(theme)


# ====================================================================== widgets pick the colours up
def test_task_model_status_and_platform_colours_follow_theme():
    A.apply_theme("light")
    done_l, fail_l = _status_fg(S.DONE), _status_fg(S.FAILED)
    assert done_l == A.ui_color("ok", dark=False) and fail_l == A.ui_color("error", dark=False)
    m = TM.TaskModel()
    st = S.TaskState(spec=TaskSpec(url="https://x.com/a", platform="x", kind="profile", out_dir="x"))
    m.upsert(st)
    assert m.data(m.index(0, 0), TM.Qt.ForegroundRole) == A.ui_color("x", dark=False)
    assert m.data(m.index(0, 3), TM.Qt.ForegroundRole) is None, "QUEUED has no special colour"
    A.apply_theme("dark")
    assert _status_fg(S.DONE) == A.ui_color("ok", dark=True) != done_l
    assert _status_fg(S.FAILED) == A.ui_color("error", dark=True) != fail_l
    assert _status_fg(S.NEED_LOGIN) == A.ui_color("warn", dark=True)
    assert _status_fg(S.RUNNING) == A.ui_color("running", dark=True)
    assert m.data(m.index(0, 0), TM.Qt.ForegroundRole) == A.ui_color("x", dark=True)
    assert TM.status_color("nope").isValid() is False and TM.platform_color("nope").isValid() is False
    win = _pal().color(QPalette.Window)
    for s in (S.DONE, S.FAILED, S.NEED_LOGIN, S.RUNNING):
        assert A.contrast(_status_fg(s), win) >= MIN_ACCENT_CONTRAST, s


def test_notice_bar_level_colours_follow_theme_and_palette_changes():
    A.apply_theme("light")
    bar = NB.NoticeBar()
    bar.push("plain", level="info")
    assert bar.label.styleSheet() == "" and bar.level == "info"
    bar.push("careful", level="warn")
    assert bar.label.styleSheet() == f"color: {A.ui_hex('warn', dark=False)}"
    bar.push("boom", level="error")
    light_css = bar.label.styleSheet()
    assert light_css == f"color: {A.ui_hex('error', dark=False)}"
    A.apply_theme("dark")
    QApplication.processEvents()
    # the application palette change reaches the widget (hidden widgets get it through changeEvent too)
    bar.changeEvent(QEvent(QEvent.ApplicationPaletteChange))
    assert bar.label.styleSheet() == f"color: {A.ui_hex('error', dark=True)}" != light_css
    assert NB.level_color("info").isValid() is False and NB.level_color("warn") == A.ui_color("warn")
    assert A.contrast(NB.level_color("error"), _pal().color(QPalette.Window)) >= MIN_ACCENT_CONTRAST
    bar.deleteLater()


def test_library_dialog_labels_are_palette_driven(og_tmp):
    A.apply_theme("dark")
    lib = Library(og_tmp / "lib.db")
    dlg = LibraryDialog(lib, lambda: str(og_tmp))
    assert dlg.wait_idle(10)
    assert dlg.status.foregroundRole() == QPalette.PlaceholderText
    assert dlg.count_label.foregroundRole() == QPalette.PlaceholderText
    assert "gray" not in dlg.status.styleSheet() and "gray" not in dlg.count_label.styleSheet()
    assert dlg.hint.styleSheet() == f"color: {A.ui_hex('warn', dark=True)}"
    A.apply_theme("light")
    dlg.changeEvent(QEvent(QEvent.ApplicationPaletteChange))
    assert dlg.hint.styleSheet() == f"color: {A.ui_hex('warn', dark=False)}"
    dlg.close()
    lib.close()


# ====================================================================== v0.7.1 polish rules
def test_polish_palette_rules_disabled_alternate_and_inputs():
    """Disabled text >= 3.5:1 on button / window in both themes, the dark alternate row is a visible step above
    the base, the QSS gives every text input a palette(mid) border (Fusion's own frame is invisible on the dark
    window) and never names the non-existent ``placeholder-text`` QSS role."""
    for theme in ("light", "dark"):
        A.apply_theme(theme)
        p = _pal()
        dis = p.color(QPalette.Disabled, QPalette.ButtonText)
        assert A.contrast(dis, p.color(QPalette.Button)) >= 3.5, (theme, dis.name())
        assert A.contrast(dis, p.color(QPalette.Window)) >= 3.5, (theme, dis.name())
        assert A.contrast(p.color(QPalette.Disabled, QPalette.Text), p.color(QPalette.Base)) >= 3.5, theme
    dark = _pal()
    # v0.16 (direction A): no stripes - rows are told apart by the whole-row hover and the soft selection
    assert dark.color(QPalette.AlternateBase) == dark.color(QPalette.Base), "no alternate row stripes"
    assert A.contrast(dark.color(QPalette.AlternateBase), dark.color(QPalette.Text)) >= 7, "still a dark row colour"
    for theme in ("light", "dark"):
        qss = T.stylesheet(theme)
        win = QColor(T.TOKENS[theme]["bg"])
        assert "placeholder-text" not in qss
        # every text / number box has a frame whose bottom edge stands >= 3:1 out from the window (Fusion's own
        # frame was invisible on the dark window)
        rule = re.search(r"QLineEdit,\s*QPlainTextEdit,\s*QTextEdit\s*\{([^}]*)\}", qss)
        assert rule and "border: 1px solid" in rule.group(1) and "border-bottom-color" in rule.group(1)
        assert re.search(r"QAbstractSpinBox\s*\{[^}]*border-bottom-color", qss)
        assert A.contrast(QColor(T.TOKENS[theme]["edge"]), win) >= 3.0, theme
        assert re.search(r"QAbstractSpinBox QLineEdit[^{]*\{[^}]*border:\s*none", qss), "no double frame in spin boxes"
        dis = re.search(r'QPushButton\[tier="primary"\]:disabled\s*\{([^}]*)\}', qss)
        assert dis and f"color: {T.TOKENS[theme]['disabled']}" in dis.group(1)
    # the failed / warn colours of the tables are the theme's own in dark mode (one red, one amber everywhere)
    from cozone.gui import health_dialog as HD
    from cozone.gui import subscriptions_dialog as SD
    red, amber = SD.status_colors(dark)
    assert red == A.ui_color("error", dark=True) and amber == A.ui_color("warn", dark=True)
    assert HD.status_colors(dark)[1] == A.ui_color("error", dark=True)
    assert A.contrast(A.ui_color("error", dark=True), dark.color(QPalette.Window)) >= 4.5
    assert A.ui_color("error", dark=True).saturation() < QColor("#ff7373").saturation(), "less pink than v0.7.0"


def test_idle_progress_bar_is_a_visible_trough():
    """v0.16 (direction A): a queued task's bar is the empty 6 px track (theme.track_color), visible on the row in both
    themes, with no 「0%」 next to it (task_display.progress_text is '' while queued)."""
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtWidgets import QStyleOptionViewItem

    for theme in ("light", "dark"):
        A.apply_theme(theme)
        m = TM.TaskModel()
        st = S.TaskState(spec=TaskSpec(url="https://x.com/a", platform="x", kind="profile", out_dir="x"))
        st.status = S.QUEUED
        m.upsert(st)
        row = T.token("surface")
        img = QImage(200, 32, QImage.Format_RGB32)
        img.fill(row)
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 200, 32)
        opt.palette = _pal()
        opt.font = QApplication.font()
        p = QPainter(img)
        TM.ProgressDelegate().paint(p, opt, m.index(0, TM.COL_PROGRESS))
        p.end()
        bar, slot = TM.progress_layout(opt.rect)
        mid = QColor(img.pixel(int(bar.center().x()), 16))
        assert mid == T.track_color(), (theme, mid.name(), T.track_color().name())
        assert A.contrast(mid, row) > 1.2, (theme, "the empty track must stand out from the row")
        text = {img.pixel(x, y) for x in range(int(slot.left()) + 1, int(slot.right())) for y in range(4, 28)}
        assert text == {row.rgb()}, (theme, "no 0% next to an idle bar")


# ====================================================================== follow the OS at runtime
def test_system_theme_follows_color_scheme_changes(monkeypatch):
    # (v0.16: the OS scheme hook lives in gui/theme.py)
    monkeypatch.setattr(T, "_system_is_dark", lambda: False)
    A.apply_theme("system")
    assert A.current_theme() == "system" and not A.is_dark()
    assert T._scheme_hooked or getattr(QApplication.instance().styleHints(), "colorSchemeChanged", None) is None
    # the OS switches to dark: the hook re-applies palette + QSS
    monkeypatch.setattr(T, "_system_is_dark", lambda: True)
    T._on_scheme_changed(None)
    assert A.is_dark() and A.current_theme() == "system"
    monkeypatch.setattr(T, "_system_is_dark", lambda: False)
    T._on_scheme_changed(None)
    assert not A.is_dark()
    # an explicit theme ignores OS changes
    A.apply_theme("dark")
    monkeypatch.setattr(T, "_system_is_dark", lambda: False)
    T._on_scheme_changed(None)
    assert A.is_dark() and A.current_theme() == "dark"
    A.apply_theme("light")
    monkeypatch.setattr(T, "_system_is_dark", lambda: True)
    T._on_scheme_changed(None)
    assert not A.is_dark()
    # unknown value falls back to system; resolve_dark is pure
    A.apply_theme("neon")
    assert A.current_theme() == "system"
    assert A.resolve_dark("dark") and not A.resolve_dark("light") and A.resolve_dark("system") is True


# ====================================================================== 静音 / 循环 switches (ui-5)
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_media_switches_show_hover_and_press_like_any_button(theme):
    """The switch style (a border for the 「✓ 静音」 / 「✓ 循环」 accent fill) made Qt draw them from the style sheet,
    which had no hover / pressed rule: hovering or pressing an unchecked switch changed nothing."""
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QEnterEvent

    from cozone.gui import viewer as V

    A.apply_theme(theme)
    app = QApplication.instance()
    c = V._Controls()
    c.resize(640, 40)
    c.show()
    for _ in range(3):
        app.processEvents()

    def look(b):
        app.processEvents()
        return b.grab().toImage()

    def hover(b, on: bool):
        if on:
            app.sendEvent(b, QEnterEvent(QPointF(3, 3), QPointF(3, 3), QPointF(3, 3)))
        else:
            app.sendEvent(b, QEvent(QEvent.Leave))
        b.setAttribute(Qt.WA_UnderMouse, on)
        b.update()

    try:
        for b in (c.btn_mute, c.btn_loop):
            for checked in (False, True):
                b.setChecked(checked)
                base = look(b)
                hover(b, True)
                hovered = look(b)
                hover(b, False)
                b.setDown(True)
                pressed = look(b)
                b.setDown(False)
                assert hovered != base, (theme, b.text(), "hover")
                assert pressed != base, (theme, b.text(), "pressed")
            b.setChecked(False)
            off = look(b)
            b.setChecked(True)
            assert look(b) != off, "on and off still differ"
    finally:
        c.close()
        c.deleteLater()
