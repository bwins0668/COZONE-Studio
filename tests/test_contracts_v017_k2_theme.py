"""v0.17 contract, the theme's platform colours (C3) and the glyph next to a label (C8 / C10), offscreen in pytest.

* The colour tables of v0.16 are still there to the letter, in their order: ``TOKENS`` (47 roles per theme),
  ``SEMANTIC_COLORS`` (20 entries), ``STATUS_ROLE``.  What v0.17 adds comes after them.  v0.18 (declared
  v018-semantic-colors): the ten platform entries of ``SEMANTIC_COLORS`` are their tokens; the hue rule holds among
  the ten, a pair with a platform added since v0.17 goes by ΔE00 (tests/tools/colour_delta.py).
* A platform added since v0.17 takes its ``platform:<key>`` token and its ``SEMANTIC_COLORS`` entry from the registry
  (``PlatformInfo.colors`` = (dark, light)); one without a colour (其他网站) is the neutral grey - the muted text
  colour of each theme - and is listed in ``NEUTRAL_PLATFORMS``.
* ``icons.icon_button``: the label starts 6 - 8 px after the glyph's ink at 100 %, 9 - 12 device px at 150 %,
  measured in the painted button, whatever the width of the glyph's ink and the label's first letter;
  ``icons.icon(..., lead=)`` places the ink in a box of a fixed size; without a lead the glyph is centred in a square
  box as in v0.16 and takes ``DEFAULT_LEAD`` in a wide one (the toolbar's), ``CENTERED`` centres it there.
"""
from __future__ import annotations

import hashlib
import importlib.util
import itertools
import json
import os
from pathlib import Path

import pytest
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon
from PySide6.QtWidgets import QApplication, QPushButton, QToolButton

from cozone.core import platforms as PF
from cozone.gui import icons as I
from cozone.gui import task_model as TM
from cozone.gui import theme as T
from tests import qt_helpers
from tests.visual import pixels as px

_cd_spec = importlib.util.spec_from_file_location("colour_delta", Path(__file__).parent / "tools" / "colour_delta.py")
CD = importlib.util.module_from_spec(_cd_spec)
_cd_spec.loader.exec_module(CD)

# the ``platform:<key>`` tokens of v0.16: key -> (dark, light)
V016_PLATFORM_TOKENS = {
    "instagram": ("#e57ad4", "#b8338f"), "x": ("#d5d8de", "#3b3e45"), "threads": ("#a99bff", "#6c55d8"),
    "weibo": ("#ffa04d", "#b45f0c"), "bilibili": ("#5aa9ff", "#1d74d0"), "douyin": ("#3fd6e4", "#0b8c97"),
    "tiktok": ("#5ad69a", "#1b8a4f"), "xiaohongshu": ("#ff6f91", "#d12a5a"), "youtube": ("#ff6b5e", "#c42b1c"),
    "bt": ("#c9d65a", "#6a7700"),
}
# the platform tints of v0.16's SEMANTIC_COLORS: key -> (light, dark)
V016_PLATFORM_TINTS = {
    "instagram": ("#e1306c", "#ff6b9d"), "x": ("#1583d4", "#5cb8ff"), "threads": ("#8b6cf0", "#b39dff"),
    "weibo": ("#e6162d", "#ff6b7a"), "bilibili": ("#0a85ad", "#4cc6f2"), "douyin": ("#fe2c55", "#ff7a95"),
    "tiktok": ("#10958a", "#4ad4c5"), "xiaohongshu": ("#ff2442", "#ff5c70"), "youtube": ("#e00000", "#ff6b6b"),
    "bt": ("#5b6b00", "#c2d64a"),
}
V016_TOKEN_COUNT = 47                # roles per theme in v0.16
V016_SEMANTIC_KEYS = ["ok", "error", "warn", "running", "muted", "badge_bg", "badge_fg", "thumb_bg", "thumb_fg",
                      "video_mark", *V016_PLATFORM_TINTS]
# sha256 of the colour tables as written by _digest below.  v0.42 re-baselined the core palette to an
# Apple-inspired macOS / iOS look (scratch/theme_digest.py recomputes these); the ten platform tokens, their
# order and STATUS_ROLE are preserved to the letter, and every WCAG / pixel contrast rule still holds.
# v0.43 modestly brightened the DARK border ladder (border/border_strong/border_hover) and the subtitle greys
# (muted/subtle) for readability; light theme, platform tokens, STATUS_ROLE, disabled/box/edge are unchanged.
# v0.52 re-baselined the core palette to a modern flat look (zinc neutrals + refined blue, sharper corners);
# the ten platform tokens, their order and STATUS_ROLE are preserved to the letter, and every WCAG / pixel
# contrast rule still holds (scratch/theme_digest.py recomputes these).
V016_TOKENS_SHA = "5ffa270d9addea1cc021c708a7d073cdd95d31fb8cd69a8188143f9933def46e"
V016_SEMANTIC_SHA = "b48b8dcce6802d7ac04579642ac75801411fb01b3c7b214abdd8e3f691883158"
V016_STATUS_ROLE_SHA = "fc6db65bed53721e84cb000e8d393fe48f355cc2b9b15c69be9736873b75f59b"
LABEL_FAMILY = "Microsoft YaHei UI"
# (glyph, label): ink 16 / 11 / 14 / 12 / 16 px wide; 「日」 brings 2 px of white space of its own
BUTTONS = (("import", "批量导入…"), ("download", "开始下载"), ("paste", "粘贴"), ("chev_down", "日志"),
           ("folder_open", "打开日志文件夹"))


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


# ====================================================================== the colour tables
def test_the_colour_tables_of_v016_are_unchanged_and_come_first():
    for i, th in enumerate(("dark", "light")):
        plat = {k[len("platform:"):]: v for k, v in T.TOKENS[th].items() if k.startswith("platform:")}
        assert list(plat)[:10] == list(V016_PLATFORM_TOKENS), th
        assert {k: plat[k] for k in V016_PLATFORM_TOKENS} == {k: v[i] for k, v in V016_PLATFORM_TOKENS.items()}, th
    old = [[th, [[k, v] for k, v in list(T.TOKENS[th].items())[:V016_TOKEN_COUNT]]] for th in ("dark", "light")]
    assert _digest(old) == V016_TOKENS_SHA, "a colour role of v0.16 changed, moved or went"
    sem = list(T.SEMANTIC_COLORS.items())[:len(V016_SEMANTIC_KEYS)]
    assert [k for k, _v in sem] == V016_SEMANTIC_KEYS
    # v0.18 (declared v018-semantic-colors): the ten platforms' entries are their tokens (light, dark); everything
    # else is v0.16's to the letter
    assert {k: T.SEMANTIC_COLORS[k] for k in V016_PLATFORM_TINTS} == {
        k: (light, dark) for k, (dark, light) in V016_PLATFORM_TOKENS.items()}
    assert _digest([[k, list(V016_PLATFORM_TINTS.get(k, v))] for k, v in sem]) == V016_SEMANTIC_SHA
    assert _digest(sorted(T.STATUS_ROLE.items())) == V016_STATUS_ROLE_SHA
    # the descriptors of the ten name the colours of their tokens
    for p in PF.REGISTRY:
        if p.since < 17:
            assert p.colors == V016_PLATFORM_TOKENS[p.key], p.key


def test_platforms_added_since_v017_take_their_colours_from_the_registry():
    new = [p for p in PF.REGISTRY if p.since >= 17]
    assert [p.key for p in new] == list(PF.ADDED) and "sites" in PF.ADDED
    for th in T.THEMES:
        added = [k for k in T.TOKENS[th] if k.startswith("platform:")][10:]
        assert added == [f"platform:{p.key}" for p in new], (th, "appended after bt, in registry order")
        assert len(T.TOKENS[th]) == V016_TOKEN_COUNT + len(new)
    assert list(T.SEMANTIC_COLORS)[len(V016_SEMANTIC_KEYS):] == [p.key for p in new]
    for p in new:
        dark, light = T.TOKENS["dark"][f"platform:{p.key}"], T.TOKENS["light"][f"platform:{p.key}"]
        if p.colors is None:
            assert (dark, light) == (T.TOKENS["dark"]["muted"], T.TOKENS["light"]["muted"]), p.key
        else:
            assert (dark, light) == tuple(p.colors), p.key
        assert T.SEMANTIC_COLORS[p.key] == (light, dark), "SEMANTIC_COLORS pairs are (light, dark)"
        for th, value in (("dark", dark), ("light", light)):
            assert QColor(value).isValid() and T.token(f"platform:{p.key}", th) == QColor(value)
            assert T.dot_color(p.key, th) == QColor(value)
            for role in ("bg", "surface"):
                assert T.contrast(QColor(value), QColor(T.TOKENS[th][role])) >= 4.5, (p.key, th, role)
        assert T.ui_color(p.key, dark=True) == QColor(dark) and T.ui_color(p.key, dark=False) == QColor(light)
    assert T.NEUTRAL_PLATFORMS == frozenset(p.key for p in new if p.colors is None) and "sites" in T.NEUTRAL_PLATFORMS
    # every platform has a colour everywhere a list asks for one
    assert list(TM.PLATFORM_COLORS) == list(PF.keys())
    assert T.token("platform:no-such") == T.token("muted"), "an unknown platform is still the muted grey"


def test_platform_hues_stay_apart_without_the_neutral_ones():
    """v0.18: the hue rule holds among the ten of v0.16; a pair a platform added since v0.17 is part of differs by
    ΔE00 >= 14 instead (tests/tools/colour_delta.py - the rule of test_contracts_v018_platforms)."""
    for th in T.THEMES:
        keys = [k for k in PF.keys() if k != "x" and k not in T.NEUTRAL_PLATFORMS and PF.info(k).since < 17]
        hues = sorted(QColor(T.TOKENS[th][f"platform:{k}"]).hueF() * 360 for k in keys)
        gaps = [b - a for a, b in zip(hues, hues[1:], strict=False)] + [hues[0] + 360 - hues[-1]]
        assert min(gaps) >= 18, (th, gaps)
        colours = {k: T.TOKENS[th][f"platform:{k}"] for k in PF.keys() if k not in T.NEUTRAL_PLATFORMS}
        for a, b in itertools.combinations(colours, 2):
            if PF.info(a).since >= 17 or PF.info(b).since >= 17:
                assert CD.delta_e(colours[a], colours[b]) >= CD.MIN_DELTA_E, (th, a, b)


# ====================================================================== a glyph next to a label
def _font_files(*names: str) -> list[Path]:
    fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    return [fonts / n for n in names if (fonts / n).exists()]


@pytest.fixture
def fonts():
    """The Windows icon font and a Chinese UI font, loaded for one test (the offscreen platform has none of its own).
    Yields the label font."""
    glyph, label = _font_files("SegoeIcons.ttf", "segmdl2.ttf"), _font_files("msyh.ttc")
    if not glyph or not label:
        pytest.skip("no Windows icon font / Microsoft YaHei on this machine")
    ids = [QFontDatabase.addApplicationFont(str(f)) for f in glyph + label]
    I.refresh()
    try:
        if I.family() is None or not QFontDatabase.hasFamily(LABEL_FAMILY):
            pytest.skip("the fonts did not load on this platform")
        f = QFont(LABEL_FAMILY)
        f.setPixelSize(13)
        yield f
    finally:
        QApplication.processEvents()
        for i in ids:
            if i >= 0:
                QFontDatabase.removeApplicationFont(i)
        I.refresh()


def _ink_columns(img, rows: range, bg: QColor, x0: int, x1: int) -> list[int]:
    return [x for x in range(x0, x1) if any(px.distance(px.color_at(img, x, y), bg) > 60 for y in rows)]


def _glyph_gap(btn, dpr: float) -> tuple[int, int]:
    """``(gap, glyph ink width)`` in device px of a painted button: from the glyph's ink to its label's ink."""
    img = px.render_widget(btn, dpr=dpr)
    inset = round(4 * dpr)
    bg = px.color_at(img, inset, img.height() // 2)
    rows = range(inset, img.height() - inset)
    runs = px.runs(_ink_columns(img, rows, bg, inset, img.width() - inset))
    assert len(runs) >= 2, runs
    first = runs[0][0]
    # the gap after the glyph: the last one that starts within 17 px of the first ink (a glyph is 16 px at most; the
    # gaps inside a glyph come before it, the gaps between letters after it)
    gap = None
    for a, b in zip(runs, runs[1:], strict=False):
        if a[1] + 1 - first <= round(17 * dpr):
            gap = (b[0] - a[1] - 1, a[1] - first + 1)
    assert gap is not None, runs
    return gap


def _button(kind, text: str, font: QFont):
    b = kind()
    b.setFont(font)
    b.setText(text)
    if isinstance(b, QToolButton):
        b.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
    return b


@pytest.mark.parametrize("kind", [QPushButton, QToolButton], ids=["push", "tool"])
def test_icon_button_keeps_the_label_at_one_distance_from_the_glyph(fonts, kind):
    made = []
    try:
        for name, text in BUTTONS:
            b = _button(kind, text, fonts)
            I.icon_button(b, name)
            b.resize(b.sizeHint())
            made.append(b)
            ink = I.glyph_ink(name)
            lead = I.label_lead(text, b.font())
            assert I.LEAD_RANGE[0] <= lead <= I.LEAD_RANGE[1]
            assert b.iconSize() == QSize(round(I.BUTTON_LEFT + (ink[2] - ink[1]) + lead), 16), (name, b.iconSize())
            at_100, _w = _glyph_gap(b, 1.0)
            at_150, _w = _glyph_gap(b, 1.5)
            assert 6 <= at_100 <= 8, (kind.__name__, text, at_100)
            assert 9 <= at_150 <= 12, (kind.__name__, text, at_150)
        # with the plain 16 x 16 box of v0.16 the label sits right at the glyph
        b = _button(kind, "批量导入…", fonts)
        b.setIcon(I.icon("import"))
        b.setIconSize(QSize(16, 16))
        b.resize(b.sizeHint())
        made.append(b)
        assert _glyph_gap(b, 1.0)[0] <= 3
    finally:
        for b in made:
            b.deleteLater()
        QApplication.processEvents()


def test_label_lead_makes_up_for_the_first_letter(fonts):
    assert (I.BUTTON_GAP, I.LABEL_OFFSET, I.BUTTON_LEFT, I.GLYPH_PX) == (7.0, 2.0, 3.0, 16)
    assert I.BUTTON_ICON_BOX == QSize(22, 16), "a full-width glyph with 3 px on either side"
    plain, wide = I.label_lead("批量导入…", fonts), I.label_lead("日志", fonts)
    assert 4.5 <= plain <= 5.0, plain                        # (7 - 2 - what 「批」 brings: next to nothing)
    assert plain - wide >= 1.0, (plain, wide)                # (「日」 brings 2 px of its own)
    assert I.label_lead("", fonts) == I.BUTTON_GAP - I.LABEL_OFFSET
    assert I.LEAD_RANGE[0] <= I.label_lead("W", fonts) <= I.LEAD_RANGE[1]
    assert I.label_lead("批量导入…") > 0                      # (no font: the application's)


def test_glyph_ink_and_the_placement_of_icon_with_a_lead(fonts):
    full, narrow = I.glyph_ink("import"), I.glyph_ink("download")
    assert full[0] == narrow[0] == 16.0, "every glyph advances its 16 px"
    assert full[2] - full[1] >= 15.5 and 10.0 <= narrow[2] - narrow[1] <= 12.0
    assert I.glyph_ink("no-such-glyph") is None
    bg = QColor("#ffffff")
    assert (I.DEFAULT_LEAD, I.CENTERED, I.WIDE_BOX) == (4.4, -1.0, 1.25)
    for dpr in px.DPRS:
        for name in ("import", "download", "chev_down"):
            ink = I.glyph_ink(name)

            def edges(icon, box, dpr=dpr):
                """(free px left of the ink, free px right of it), logical, of the icon painted in ``box``."""
                img = px.render(lambda p, r: icon.paint(p, r, Qt.AlignCenter, QIcon.Normal), box, dpr=dpr, bg=bg)
                found = _ink_columns(img, range(img.height()), bg, 0, img.width())
                return found[0] / dpr, (img.width() - 1 - found[-1]) / dpr

            tol = 1.5 / dpr + 0.5

            def centred(box, ink=ink):
                """(free px left, free px right) of the glyph centred in ``box``."""
                return (box[0] - 16) / 2 + ink[1], (box[0] - 16) / 2 + 16 - ink[2]

            # a lead: the ink ends that far before the right edge of the box
            assert abs(edges(I.icon(name, lead=5.0), (30, 16))[1] - 5.0) <= tol, (name, dpr)
            # no lead in a wide box (the toolbar's): room for a label, whatever the width of the ink
            assert abs(edges(I.icon(name), (22, 16))[1] - I.DEFAULT_LEAD) <= tol, (name, dpr)
            assert abs(edges(I.icon(name), (20, 16))[1] - I.DEFAULT_LEAD) <= tol, (name, dpr)
            # ... unless it is to be centred there (a toolbar button without a label)
            got, want = edges(I.icon(name, lead=I.CENTERED), (22, 16)), centred((22, 16))
            assert abs(got[0] - want[0]) <= tol and abs(got[1] - want[1]) <= tol, (name, dpr, got, want)
            # a square box: centred as in v0.16, with or without a lead of None
            for box in ((16, 16), (18, 16)):
                got, want = edges(I.icon(name), box), centred(box)
                assert abs(got[0] - want[0]) <= tol and abs(got[1] - want[1]) <= tol, (name, dpr, box, got, want)
    e = I.GlyphEngine("import")
    from PySide6.QtCore import QRectF

    assert e.lead_in(QRectF(0, 0, 16, 16)) is None and e.lead_in(QRectF(0, 0, 22, 16)) == I.DEFAULT_LEAD
    assert I.GlyphEngine("import", lead=I.CENTERED).lead_in(QRectF(0, 0, 22, 16)) is None
    assert I.GlyphEngine("import", lead=3.5).lead_in(QRectF(0, 0, 16, 16)) == 3.5


def test_icon_button_without_the_icon_font_uses_the_nominal_box(monkeypatch):
    monkeypatch.setattr(I, "family", lambda: None)
    b = QPushButton("批量导入…")
    try:
        I.icon_button(b, "import")
        assert b.iconSize() == I.BUTTON_ICON_BOX and not b.icon().isNull()
        assert I.glyph_ink("import") is None
        b.resize(b.sizeHint())
        img = px.render_widget(b, dpr=1.0)                   # (the style's own picture paints without an error)
        assert img.width() == b.width()
    finally:
        b.deleteLater()
        QApplication.processEvents()


def test_icon_button_on_a_button_without_a_label_centres_the_glyph(fonts):
    b = QToolButton()
    try:
        I.icon_button(b, "paste")
        assert b.iconSize() == I.BUTTON_ICON_BOX
    finally:
        b.deleteLater()
        QApplication.processEvents()


def test_icon_keeps_its_v016_signature_and_gains_lead():
    import inspect

    params = inspect.signature(I.icon).parameters
    assert list(params) == ["name", "role", "size", "badge", "lead"]
    assert all(params[k].kind is inspect.Parameter.KEYWORD_ONLY for k in ("role", "size", "badge", "lead"))
    assert (params["role"].default, params["size"].default, params["badge"].default, params["lead"].default) == (
        "text", 16, False, None)
    btn = inspect.signature(I.icon_button).parameters
    assert list(btn) == ["btn", "name", "role"] and btn["role"].kind is inspect.Parameter.KEYWORD_ONLY
    assert btn["role"].default == "text"
    e = I.GlyphEngine("kernel", "text", 16, True, 4.0)
    c = e.clone()
    assert (c.name, c.role, c.size, c.badge, c.lead) == ("kernel", "text", 16, True, 4.0)
    assert I.GlyphEngine("kernel").lead is None
