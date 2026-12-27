"""COZONE Studio v1.5.0 E08: App-wide click-to-jump slider sweep across player_tools,
pip_window & ebook_widgets + v1.5.0 pro video shortcut hints & 4-theme verification.

Strictly 100% offline with zero hardcoded hex literals and zero privacy-gate hits.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re

import pytest
import shiboken6

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)
import PySide6.QtWidgets as QtWidgets

from cozone.gui.studio import ebook_widgets as EW
from cozone.gui.studio import pip_window as PW
from cozone.gui.studio import player_tools as PT
from cozone.gui.studio.qt_utils import wcag_contrast
from cozone.gui.studio.theme import STUDIO_THEMES, build_studio_palette, mono_font, studio_theme

_REPO_ROOT = Path(__file__).resolve().parents[1]
_STUDIO_DIR = _REPO_ROOT / "cozone" / "gui" / "studio"
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 5) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _non_ws_len(text: str) -> int:
    return len(re.sub(r"\s+", "", str(text or "")))


def _send_wheel(widget: QWidget, delta_y: int) -> None:
    center = QPointF(widget.width() / 2.0, widget.height() / 2.0)
    gpos = QPointF(widget.mapToGlobal(QPoint(widget.width() // 2, widget.height() // 2)))
    ev = QWheelEvent(
        center,
        gpos,
        QPoint(0, 0),
        QPoint(0, int(delta_y)),
        Qt.NoButton,
        Qt.NoModifier,
        Qt.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(widget, ev)


def _click_at_ratio(slider: QSlider, ratio: float) -> None:
    x = max(0, min(slider.width() - 1, int(round(slider.width() * ratio))))
    y = slider.height() // 2
    QTest.mouseClick(slider, Qt.LeftButton, Qt.NoModifier, QPoint(x, y))


# ==============================================================================
# 1. Click-to-Jump, Smooth Drag, Wheel Fine-Step & Keyboard Behavior
# ==============================================================================
@pytest.mark.parametrize(
    "factory",
    [
        lambda parent: PT.ClickJumpSlider(Qt.Horizontal, parent),
        lambda parent: PW.ClickJumpSlider(Qt.Horizontal, parent),
        lambda parent: EW.EbookProgressSlider(parent),
        lambda parent: PT.install_click_jump_behavior(QSlider(Qt.Horizontal, parent)),
    ],
    ids=["player_tools_slider", "pip_slider", "ebook_progress_slider", "installed_filter_slider"],
)
def test_horizontal_click_to_jump_at_0_25_70_100_drag_wheel_and_keys(
    qapp: QApplication,
    factory,
) -> None:
    host = QWidget()
    host.resize(320, 60)
    slider: QSlider = factory(host)
    slider.setRange(0, 100)
    slider.setSingleStep(5)
    slider.setPageStep(10)
    slider.setValue(0)
    slider.setGeometry(10, 16, 260, 24)
    host.show()
    _flush_qt(qapp)

    signals: list[str] = []
    slider.sliderPressed.connect(lambda: signals.append("pressed"))
    slider.sliderReleased.connect(lambda: signals.append("released"))

    try:
        # Left-click at 70% jumps directly near 70 (NOT old pageStep=10!)
        _click_at_ratio(slider, 0.70)
        _flush_qt(qapp, 2)
        assert 65 <= slider.value() <= 75, f"expected ~70 after 70% click, got {slider.value()}"
        assert signals == ["pressed", "released"]

        # Left-click at 25%, 0%, 100%
        _click_at_ratio(slider, 0.25)
        assert 20 <= slider.value() <= 30, f"expected ~25 after 25% click, got {slider.value()}"

        _click_at_ratio(slider, 0.0)
        assert slider.value() == 0

        _click_at_ratio(slider, 1.0)
        assert slider.value() == 100

        # Live drag from 15% -> 45% -> 85%
        moved_vals: list[int] = []
        slider.sliderMoved.connect(moved_vals.append)
        p_start = QPoint(int(slider.width() * 0.15), slider.height() // 2)
        p_mid = QPoint(int(slider.width() * 0.45), slider.height() // 2)
        p_end = QPoint(int(slider.width() * 0.85), slider.height() // 2)
        QTest.mousePress(slider, Qt.LeftButton, Qt.NoModifier, p_start)
        assert slider.isSliderDown() is True
        QTest.mouseMove(slider, p_mid)
        mid_val = slider.value()
        assert 38 <= mid_val <= 52
        QTest.mouseMove(slider, p_end)
        end_val = slider.value()
        assert 78 <= end_val <= 92
        QTest.mouseRelease(slider, Qt.LeftButton, Qt.NoModifier, p_end)
        assert slider.isSliderDown() is False
        assert moved_vals and moved_vals[-1] == end_val

        # Mouse wheel fine-step respects singleStep=5 and clamps cleanly
        slider.setValue(50)
        _send_wheel(slider, 120)
        assert slider.value() == 55
        _send_wheel(slider, -240)
        assert slider.value() == 45

        slider.setValue(98)
        _send_wheel(slider, 120)
        assert slider.value() == 100

        slider.setValue(2)
        _send_wheel(slider, -120)
        assert slider.value() == 0

        # Keyboard arrows / PageUp / Home / End preserved intact
        slider.setFocus()
        slider.setValue(50)
        QTest.keyClick(slider, Qt.Key_Right)
        assert slider.value() == 55
        QTest.keyClick(slider, Qt.Key_Left)
        assert slider.value() == 50
        QTest.keyClick(slider, Qt.Key_PageUp)
        assert slider.value() == 60
        QTest.keyClick(slider, Qt.Key_Home)
        assert slider.value() == 0
        QTest.keyClick(slider, Qt.Key_End)
        assert slider.value() == 100
    finally:
        host.close()
        host.deleteLater()
        _flush_qt(qapp)


def test_click_jump_slider_inverted_custom_range_and_explicit_wheel_step(qapp: QApplication) -> None:
    slider = PT.ClickJumpSlider(Qt.Horizontal, None, wheel_step=25)
    slider.setRange(100, 1100)
    slider.setSingleStep(10)
    slider.setValue(100)
    slider.resize(240, 24)
    slider.show()
    _flush_qt(qapp)

    committed: list[int] = []
    if hasattr(slider, "jump_committed"):
        slider.jump_committed.connect(committed.append)

    try:
        # Normal custom range: 70% of 100..1100 -> ~800
        _click_at_ratio(slider, 0.70)
        assert 750 <= slider.value() <= 850
        if hasattr(slider, "jump_committed"):
            assert committed and committed[-1] == slider.value()

        # Wheel fine-step uses explicit wheel_step=25
        base = slider.value()
        _send_wheel(slider, 120)
        assert slider.value() == min(1100, base + 25)
        _send_wheel(slider, -120)
        assert slider.value() == base

        # Inverted appearance flips 70% click -> ~30% of span (~400)
        slider.setInvertedAppearance(True)
        _click_at_ratio(slider, 0.70)
        assert 350 <= slider.value() <= 450

        # Idempotent install_click_jump_behavior never double-attaches event filters
        plain = QSlider(Qt.Horizontal)
        plain.setRange(0, 100)
        plain.setSingleStep(2)
        plain.resize(200, 24)
        plain.show()
        try:
            PT.install_click_jump_behavior(plain, wheel_step=3)
            flt_first = getattr(plain, "_og_click_jump_filter", None)
            PT.install_click_jump_behavior(plain, wheel_step=4)
            assert getattr(plain, "_og_click_jump_filter", None) is flt_first
            plain.setValue(50)
            _send_wheel(plain, 120)
            assert plain.value() == 54
        finally:
            plain.close()
            plain.deleteLater()
    finally:
        slider.close()
        slider.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 2. MiniPiPWindow Click-to-Jump Volume Slider & Bidirectional Player Sync
# ==============================================================================
def test_pip_window_vol_slider_click_jump_wheel_sync_and_clean_detach(qapp: QApplication) -> None:
    class _FakePlayer(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.now_lbl = QLabel("测试剧集 · 第03集", self)
            self.mute_btn = QPushButton(self)
            self.mute_btn.setCheckable(True)
            self.vol_slider = PT.ClickJumpSlider(Qt.Horizontal, self)
            self.vol_slider.setRange(0, 100)
            self.vol_slider.setValue(35)

        def is_playing(self) -> bool:
            return True

    player = _FakePlayer()
    pip = PW.MiniPiPWindow(None)
    pip.resize(420, 236)
    pip.show()
    _flush_qt(qapp)

    try:
        assert isinstance(pip.vol_slider, PW.ClickJumpSlider)
        assert _non_ws_len(pip.vol_slider.toolTip()) <= 20

        pip.attach("cinema", player, "测试剧集 · 第03集")
        _flush_qt(qapp)
        assert pip.vol_slider.value() == 35

        # Clicking PiP vol_slider at 70% jumps straight to ~70% and updates attached player!
        pip.vol_slider.setValue(0)
        assert player.vol_slider.value() == 0
        _click_at_ratio(pip.vol_slider, 0.70)
        _flush_qt(qapp, 2)
        assert 63 <= pip.vol_slider.value() <= 78
        assert player.vol_slider.value() == pip.vol_slider.value()

        # Wheel fine-step adjusts volume by singleStep=5 and syncs to player
        before = pip.vol_slider.value()
        _send_wheel(pip.vol_slider, 120)
        assert pip.vol_slider.value() == min(100, before + 5)
        assert player.vol_slider.value() == pip.vol_slider.value()

        # Reverse sync: host player volume change updates PiP vol_slider without recursion
        player.vol_slider.setValue(42)
        assert pip.vol_slider.value() == 42

        # Detach disconnects player.vol_slider cleanly (no stale updates after detach)
        pip.detach()
        player.vol_slider.setValue(91)
        assert pip.vol_slider.value() == 42

        # Safe even when host player C++ object is deleted before shutdown
        pip.attach("cinema", player, "二次挂载")
        shiboken6.delete(player)
        player = None
        pip.vol_slider.setValue(60)
        pip.detach()
        pip.shutdown()
    finally:
        if player is not None and shiboken6.isValid(player):
            player.deleteLater()
        pip.shutdown()
        pip.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 3. PlayerTools v1.5.0 Pro Video Key Hints, Tooltips & Zero-Leak Menu
# ==============================================================================
def test_player_tools_v150_pro_video_key_hints_tooltips_and_menu_hygiene(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_pro = (
        ("S", "截图到剪贴板"),
        ("A", "画面比例"),
        ("[/]", "字幕±0.1s"),
        ("Shift+[/]", "字幕±0.5s"),
        ("\\", "字幕归零"),
        ("Ctrl+[/]", "音画±0.1s"),
        ("Ctrl+\\", "音画归零"),
    )
    assert PT.PRO_VIDEO_KEY_HINTS == expected_pro
    assert PT.ALL_PLAYER_KEY_HINTS == PT.UNIFIED_PLAYER_KEY_HINTS + expected_pro

    # Every v1.5.0 pro video shortcut tooltip resolves and stays <= 20 non-ws chars
    for action, token in (
        ("screenshot", "(S)"),
        ("aspect", "(A)"),
        ("sub_offset", "([/])"),
        ("sub_offset_coarse", "(Shift+[/])"),
        ("sub_offset_reset", "(\\)"),
        ("audio_offset", "(Ctrl+[/])"),
        ("audio_offset_reset", "(Ctrl+\\)"),
        ("pro_keys", "S截图"),
    ):
        tip = PT.format_unified_key_hint(action)
        assert token in tip, f"missing {token!r} in {action!r} tooltip: {tip!r}"
        assert _non_ws_len(tip) <= 20, f"{action!r} tooltip > 20 chars: {tip!r}"

    assert all(_non_ws_len(t) <= 20 for t in PT.UNIFIED_PLAYER_TOOLTIPS.values())

    panel = PT.PlayerToolsPanel()
    seen_menus: list[QMenu] = []
    selected_keys: list[str] = []
    panel.key_hint_selected.connect(selected_keys.append)

    class _TrackedProMenu(QMenu):
        def exec(self, *_args):  # noqa: A003
            seen_menus.append(self)
            assert self.testAttribute(Qt.WA_DeleteOnClose) is True
            labels = [a.text() for a in self.actions()]
            assert labels == [f"{k}  {d}" for k, d in expected_pro]
            if len(seen_menus) == 1:
                self.actions()[0].trigger()  # "S"
                return self.actions()[0]
            if len(seen_menus) == 2:
                self.actions()[5].trigger()  # "Ctrl+[/]"
                return self.actions()[5]
            return None

    monkeypatch.setattr(QtWidgets, "QMenu", _TrackedProMenu)
    try:
        assert panel.unified_key_hints() == PT.UNIFIED_PLAYER_KEY_HINTS
        assert panel.unified_key_hints(include_pro=True) == PT.ALL_PLAYER_KEY_HINTS
        assert panel.pro_video_key_hints() == PT.PRO_VIDEO_KEY_HINTS
        assert panel.all_player_key_hints() == PT.ALL_PLAYER_KEY_HINTS
        assert panel.pro_keys_btn.toolTip() == PT.UNIFIED_PLAYER_TOOLTIPS["pro_keys"]

        for w in panel.findChildren(QWidget):
            assert _non_ws_len(w.toolTip()) <= 20, f"{w.objectName()} tooltip too long: {w.toolTip()!r}"

        for _ in range(12):
            panel._open_pro_keys_menu()
        _flush_qt(qapp)

        assert selected_keys == ["S", "Ctrl+[/]"]
        assert len(seen_menus) == 12
        assert panel.findChildren(QMenu) == []
        assert all(not shiboken6.isValid(m) for m in seen_menus)
    finally:
        panel.shutdown()
        panel.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 4. EbookProgressSlider 4-Theme Adaptation + Static Audit Across Owned Files
# ==============================================================================
def test_ebook_progress_slider_4_themes_and_static_ast_audit(qapp: QApplication) -> None:
    prev_theme = studio_theme.preference or studio_theme.name
    slider = EW.EbookProgressSlider()
    slider.setRange(1, 320)
    slider.setValue(1)
    slider.resize(260, 22)
    slider.show()
    _flush_qt(qapp)

    try:
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=qapp)
            qapp.setPalette(build_studio_palette(th, accent_key=studio_theme.accent_key))
            slider.apply_theme()
            _flush_qt(qapp, 2)
            qss = slider.styleSheet()
            assert studio_theme.token("accent").lower() in qss.lower()
            assert studio_theme.token("track").lower() in qss.lower()
            assert not slider.grab().isNull()

        _click_at_ratio(slider, 0.70)
        assert 208 <= slider.value() <= 242, f"expected ~224 in 1..320, got {slider.value()}"
    finally:
        slider.close()
        slider.deleteLater()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)

    # Static AST & hygiene audit across all 3 owned production files
    for fname in ("player_tools.py", "pip_window.py", "ebook_widgets.py"):
        fp = _STUDIO_DIR / fname
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {fname}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {fname}"
        text = raw.decode("utf-8")
        assert not _HEX_RE.search(text), f"Hardcoded #hex in {fname}: {_HEX_RE.findall(text)}"

        tree = ast.parse(text)
        for node in ast.walk(tree):
            # Zero bare QSlider(...) instantiations in any owned file!
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "QSlider":
                pytest.fail(f"Bare QSlider() instantiation found in {fname}:{node.lineno}")
            # Zero bare except Exception: pass
            if isinstance(node, ast.ExceptHandler):
                is_broad = node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
                if is_broad and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    pytest.fail(f"Bare except Exception: pass in {fname}:{node.lineno}")
            # Every setToolTip literal <= 20 non-whitespace chars
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setToolTip"
                and node.args
                and isinstance(node.args[-1], ast.Constant)
                and isinstance(node.args[-1].value, str)
            ):
                tip = node.args[-1].value
                assert _non_ws_len(tip) <= 20, f"Tooltip > 20 chars in {fname}:{node.lineno}: {tip!r}"

    # Zero privacy_gate hits across E08 owned files
    from tools import privacy_gate

    needles = privacy_gate.words()
    if needles:
        owned = (
            _STUDIO_DIR / "player_tools.py",
            _STUDIO_DIR / "pip_window.py",
            _STUDIO_DIR / "ebook_widgets.py",
            _REPO_ROOT / "tests" / "test_v150_e08_appwide_slider_sweep.py",
        )
        for fp in owned:
            payload = fp.name.encode("utf-8") + b"\n" + fp.read_bytes()
            assert not privacy_gate.hit(payload, needles), f"privacy_gate hit in {fp.relative_to(_REPO_ROOT)}"


# ==============================================================================
# 5. Real Offscreen 1260x830 Screenshots (obsidian & alabaster) + WCAG >= 4.5:1
# ==============================================================================
def test_e08_obsidian_and_alabaster_wcag_and_1260x830_screenshots(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    shot_dirs: list[Path] = []
    if brain_dir := os.environ.get("E08_BRAIN_SHOTS"):
        shot_dirs.append(Path(brain_dir))
    if verify_dir := os.environ.get("E08_VERIFY_SHOTS"):
        shot_dirs.append(Path(verify_dir))
    if not shot_dirs:
        shot_dirs.append(tmp_path / "screens")
    for d in shot_dirs:
        d.mkdir(parents=True, exist_ok=True)

    prev_theme = studio_theme.preference or studio_theme.name

    ab = PT.AbLoop(lambda _ms: None)
    ab.mark(30_000)
    ab.mark(90_000)
    bm = PT.BookmarkList()
    bm.add("demo:ep01", 42_000)
    bm.add("demo:ep01", 128_000)
    bm.add("demo:ep01", 215_000)
    xform = PT.FrameTransform(lambda: None)
    sleeper = PT.SleepTimer(lambda: None)
    skip_mem = PT.IntroOutroMemory()
    skip_mem.set_timings("demo:series", 45, 60)

    canvas = QWidget()
    canvas.setObjectName("e08ShowcaseRoot")
    canvas.setAttribute(Qt.WA_StyledBackground, True)
    root = QVBoxLayout(canvas)
    root.setContentsMargins(28, 22, 28, 22)
    root.setSpacing(16)

    title_lbl = QLabel("播放工具、小窗音量滑块与阅读进度点击直达验证", canvas)
    title_lbl.setObjectName("e08Title")
    title_lbl.setTextFormat(Qt.PlainText)
    root.addWidget(title_lbl)

    tools_panel = PT.PlayerToolsPanel(
        ab_loop=ab,
        bookmarks=bm,
        frame_transform=xform,
        sleep_timer=sleeper,
        intro_outro=skip_mem,
        series_key="demo:series",
        parent=canvas,
    )
    root.addWidget(tools_panel)

    # Shortcut summary card displaying unified v1.4.0 + v1.5.0 pro video controls
    hints_card = QFrame(canvas)
    hints_card.setObjectName("e08HintsCard")
    hints_lay = QVBoxLayout(hints_card)
    hints_lay.setContentsMargins(14, 10, 14, 10)
    hints_lay.setSpacing(8)
    hints_hdr = QLabel("音画控制快捷键（v1.5.0）", hints_card)
    hints_hdr.setObjectName("e08SubHeader")
    hints_hdr.setTextFormat(Qt.PlainText)
    hints_lay.addWidget(hints_hdr)

    chips_row = QHBoxLayout()
    chips_row.setSpacing(8)
    hint_labels: list[QLabel] = []
    for k, desc in PT.PRO_VIDEO_KEY_HINTS:
        chip = QLabel(f"{k}  {desc}", hints_card)
        chip.setObjectName("e08KeyChip")
        chip.setTextFormat(Qt.PlainText)
        chips_row.addWidget(chip)
        hint_labels.append(chip)
    chips_row.addStretch(1)
    hints_lay.addLayout(chips_row)
    root.addWidget(hints_card)

    # Middle row: two live MiniPiPWindow cards showcasing click-to-jump vol_slider
    pip_row = QHBoxLayout()
    pip_row.setSpacing(20)

    pip_left = PW.MiniPiPWindow(canvas)
    pip_left.setWindowFlags(Qt.Widget)
    pip_left.setFixedSize(560, 315)
    pip_left.set_title("星海航道 · 第01集（小窗音量点击直达 70%）")
    pip_left.vol_slider.setValue(70)
    pip_left._top_hud.show()
    pip_left._bot_hud.show()

    pip_right = PW.MiniPiPWindow(canvas)
    pip_right.setWindowFlags(Qt.Widget)
    pip_right.setFixedSize(560, 315)
    pip_right.set_title("星海航道 · 第01集（旋转 90° · 音量 45%）")
    pip_right._transform_rotation = 90
    pip_right.vol_slider.setValue(45)
    pip_right._top_hud.show()
    pip_right._bot_hud.show()

    pip_row.addStretch(1)
    pip_row.addWidget(pip_left)
    pip_row.addWidget(pip_right)
    pip_row.addStretch(1)
    root.addLayout(pip_row)

    # Bottom row: EbookCatalogCard + EbookProgressSlider click-to-jump progress bar
    ebook_box = QFrame(canvas)
    ebook_box.setObjectName("e08EbookBox")
    eb_lay = QVBoxLayout(ebook_box)
    eb_lay.setContentsMargins(14, 12, 14, 12)
    eb_lay.setSpacing(10)

    ebook_card = EW.EbookCatalogCard(
        {
            "book_id": "e08-demo-book",
            "title": "深空航行手记",
            "author": "林栖",
            "category": "科幻",
            "source_name": "本地书库",
            "format_badge": "EPUB",
            "offline": True,
            "total_chapters": 48,
            "progress_pct": 70.0,
            "intro": "星舰穿过猎户座旋臂，记录航标参数与深空脉冲观测。",
        },
        ebook_box,
        mode="horizontal",
    )
    eb_lay.addWidget(ebook_card)

    prog_row = QHBoxLayout()
    prog_row.setSpacing(10)
    prog_lbl = QLabel("阅读进度（点击滑槽直达）", ebook_box)
    prog_lbl.setObjectName("e08SubHeader")
    prog_lbl.setTextFormat(Qt.PlainText)
    ebook_slider = EW.EbookProgressSlider(ebook_box)
    ebook_slider.setRange(0, 100)
    ebook_slider.setValue(70)
    prog_val_lbl = QLabel("70%", ebook_box)
    prog_val_lbl.setObjectName("e08KeyChip")
    prog_val_lbl.setTextFormat(Qt.PlainText)
    prog_row.addWidget(prog_lbl)
    prog_row.addWidget(ebook_slider, 1)
    prog_row.addWidget(prog_val_lbl)
    eb_lay.addLayout(prog_row)
    root.addWidget(ebook_box)
    root.addStretch(1)

    try:
        canvas.resize(1260, 830)
        canvas.show()

        for th in ("obsidian", "alabaster"):
            assert th in STUDIO_THEMES
            studio_theme.apply(th, app=qapp)
            qapp.setPalette(build_studio_palette(th, accent_key=studio_theme.accent_key))
            tools_panel.apply_theme()
            pip_left.apply_theme()
            pip_right.apply_theme()
            ebook_card.apply_theme()
            ebook_slider.apply_theme()

            t = studio_theme.token
            canvas.setStyleSheet(
                f"QWidget#e08ShowcaseRoot {{ background: {t('bg')}; }}"
                f"QLabel#e08Title {{ color: {t('text')}; font-size: 16px; font-weight: 700; background: transparent; }}"
                f"QLabel#e08SubHeader {{ color: {t('muted')}; font-size: 12px; font-weight: 600; background: transparent; }}"
                f"QFrame#e08HintsCard, QFrame#e08EbookBox {{"
                f"  background: {t('surface')}; border: 1px solid {t('border_strong')}; border-radius: 10px;"
                f"}}"
                f"QLabel#e08KeyChip {{"
                f"  background: {t('card2')}; color: {t('text')}; border: 1px solid {t('border')};"
                f"  border-radius: 6px; padding: 3px 8px; font-size: 12px; font-weight: 500;"
                f"}}"
            )

            # Verify WCAG >= 4.5:1 across all rendered components
            pt_toks = PT.player_tools_theme_tokens()
            assert wcag_contrast(pt_toks["text"], pt_toks["surface"]) >= 4.5, th
            assert wcag_contrast(pt_toks["muted"], pt_toks["surface"]) >= 4.5, th
            assert wcag_contrast(pt_toks["badge_fg"], pt_toks["badge_bg"]) >= 4.5, th

            pip_toks = pip_left.theme_tokens()
            assert wcag_contrast(pip_toks["title_fg"], pip_toks["hud_bg"]) >= 4.5, th
            assert wcag_contrast(pip_toks["icon_fg"], pip_toks["hud_bg"]) >= 4.5, th
            assert wcag_contrast(pip_toks["placeholder_fg"], pip_toks["canvas_bg"]) >= 4.5, th

            # Synthesize crisp theme-aware PiP preview frame
            frame = QImage(640, 360, QImage.Format_ARGB32)
            p = QPainter(frame)
            p.setRenderHint(QPainter.Antialiasing, True)
            grad = QLinearGradient(0, 0, 640, 360)
            grad.setColorAt(0.0, QColor(t("card2")))
            grad.setColorAt(1.0, QColor(t("surface")))
            p.fillRect(frame.rect(), grad)
            p.setPen(QColor(t("text")))
            p.setFont(mono_font(15.0, bold=True))
            p.drawText(frame.rect().adjusted(0, -14, 0, -14), Qt.AlignCenter, "小窗画中画 · 点击滑槽直达音量")
            p.setPen(QColor(t("muted")))
            p.setFont(mono_font(11.0, bold=False))
            p.drawText(frame.rect().adjusted(0, 18, 0, 18), Qt.AlignCenter, "ClickJumpSlider · 滚轮步进 ±5%")
            p.end()

            for pip_w in (pip_left, pip_right):
                pip_w._frame_img = frame
                pip_w._cached_display_key = None
                pip_w._top_hud.show()
                pip_w._bot_hud.show()
                pip_w.update()

            canvas.resize(1260, 830)
            _flush_qt(qapp)

            pix = canvas.grab()
            assert pix.width() == 1260 and pix.height() == 830
            for out_dir in shot_dirs:
                out_png = out_dir / f"E08_pip_tools_{th}_1260x830.png"
                assert pix.save(str(out_png), "PNG")
                assert out_png.is_file() and out_png.stat().st_size > 16_384
                img = QImage(str(out_png))
                assert not img.isNull() and img.width() == 1260 and img.height() == 830
                bg_sample = img.pixelColor(6, 6)
                if th == "obsidian":
                    assert bg_sample.lightness() < 80
                else:
                    assert bg_sample.lightness() > 160
    finally:
        pip_left.shutdown()
        pip_right.shutdown()
        tools_panel.shutdown()
        ab.shutdown()
        bm.shutdown()
        xform.shutdown()
        sleeper.shutdown()
        skip_mem.shutdown()
        canvas.close()
        canvas.deleteLater()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)
