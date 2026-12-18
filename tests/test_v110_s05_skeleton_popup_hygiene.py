"""S05 verification suite: 60fps pure-QPainter skeleton views, WaveProgressStrip, motion guards & zero-popup hygiene."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import time

import pytest
import shiboken6

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QImage
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from cozone.gui.studio import motion as M
from cozone.gui.studio import skeleton_views as SV
from cozone.gui.studio.search_history_bar import SearchHistoryBar
from cozone.gui.studio.skeleton_views import (
    SKELETON_PRESETS,
    StudioSkeletonView,
    WaveProgressStrip,
    clear_layout_safely,
    retire_layout_widget,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, ticks: int = 5) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _rel_luminance(col: QColor) -> float:
    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(col.redF()) + 0.7152 * _lin(col.greenF()) + 0.0722 * _lin(col.blueF())


def _wcag_contrast(fg: QColor, bg: QColor) -> float:
    l1, l2 = _rel_luminance(fg), _rel_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _extract_first_qss_color(qss: str, prop: str) -> QColor | None:
    # Match the base rule's color before :hover/:focus pseudo-states
    head = (qss or "").split(":hover", 1)[0].split(":focus", 1)[0]
    pat = re.compile(rf"(?<![-\w]){re.escape(prop)}\s*:\s*(#[0-9a-fA-F]{{3,8}})\b")
    m = pat.search(head)
    if m:
        c = QColor(m.group(1))
        if c.isValid():
            return c
    return None


class _TopLevelPopupInterceptor(QObject):
    """Global QApplication eventFilter catching unexpected top-level QWidget Show events."""

    def __init__(self, allowed_windows: set[int]) -> None:
        super().__init__()
        self._allowed = allowed_windows
        self.unexpected_shows: list[tuple[str, str, str]] = []

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() in (QEvent.Type.Show, QEvent.Type.ShowToParent, QEvent.Type.WindowActivate):
            if isinstance(watched, QWidget) and shiboken6.isValid(watched):
                if watched.isWindow() and id(watched) not in self._allowed:
                    self.unexpected_shows.append(
                        (event.type().name, type(watched).__name__, watched.objectName())
                    )
        return False


@pytest.fixture(autouse=True)
def _restore_studio_theme(qapp: QApplication):
    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel
    prev_font = QFont(qapp.font())
    try:
        yield
    finally:
        M.set_force_motion_for_tests(False)
        qapp.setFont(prev_font)
        studio_theme.apply(
            prev_pref,
            app=qapp,
            accent=prev_accent,
            density=prev_density,
            scale=prev_scale,
            reduced_motion=prev_reduced,
            motion_feel=prev_feel,
        )
        _flush(qapp)


# ---------------------------------------------------------------------------
# 1. SearchHistoryBar 30x Async Refresh Zero-Popup Hygiene & 4-Theme WCAG >= 4.5:1
# ---------------------------------------------------------------------------


def test_search_history_bar_30_async_refreshes_zero_top_level_popups(qapp: QApplication) -> None:
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")
    host = QWidget()
    host.setObjectName("s05PopupGuardHost")
    host.resize(780, 120)
    lay = QVBoxLayout(host)
    bar = SearchHistoryBar(host, max_visible=6)
    lay.addWidget(bar)

    interceptor = _TopLevelPopupInterceptor({id(host)})
    qapp.installEventFilter(interceptor)
    done_flag = [False]
    step = [0]

    def _async_burst() -> None:
        idx = step[0]
        if idx >= 30:
            done_flag[0] = True
            return
        # Mix bursty multi-updates per tick, theme switches, empty states, and single-item deletes
        if idx % 7 == 6:
            bar.set_items([])
        else:
            bar.set_items([f"异步检索词_{idx}_{k}" for k in range((idx % 5) + 1)])
            # Synchronous back-to-back rebuild within same event turn (triggers pending ShowWindowRequest hazard if unhidden)
            bar.set_items([f"高频覆写词_{idx}_{k}" for k in range(4)])
            assert len(bar.findChildren(QPushButton, "studioSearchHistoryPickBtn")) == 4
        if idx % 8 == 4:
            studio_theme.apply(STUDIO_THEMES[(idx // 8) % len(STUDIO_THEMES)], app=qapp)
        step[0] = idx + 1
        QTimer.singleShot(0, _async_burst)

    try:
        host.show()
        bar.set_items(["初始词条A", "初始词条B"])
        _flush(qapp)

        QTimer.singleShot(0, _async_burst)
        deadline = time.perf_counter() + 5.0
        while not done_flag[0] and time.perf_counter() < deadline:
            qapp.processEvents()
        _flush(qapp, 8)

        assert done_flag[0] is True and step[0] == 30
        assert interceptor.unexpected_shows == [], (
            f"Orphan top-level popup windows detected during 30 async refreshes: {interceptor.unexpected_shows[:8]}"
        )
    finally:
        qapp.removeEventFilter(interceptor)
        host.close()
        host.deleteLater()
        _flush(qapp, 6)


def test_retire_layout_widget_and_clear_layout_safely_contract(qapp: QApplication) -> None:
    assert "retire_layout_widget" in SV.__all__
    assert "clear_layout_safely" in SV.__all__

    # Safe no-ops on None and already-deleted C++ widgets
    retire_layout_widget(None, None)
    clear_layout_safely(None)

    dead = QWidget()
    shiboken6.delete(dead)
    retire_layout_widget(dead, None)

    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    host = QWidget()
    host.resize(500, 200)
    outer = QVBoxLayout(host)
    inner = QHBoxLayout()
    outer.addLayout(inner)

    interceptor = _TopLevelPopupInterceptor({id(host)})
    qapp.installEventFilter(interceptor)
    try:
        host.show()
        _flush(qapp)

        created: list[QWidget] = []
        for idx in range(6):
            card = QFrame(host)
            btn = QPushButton(f"操作 {idx}", card)
            M.animate_variant(card, "pulse", 0.0, 1.0, lambda _v: None, duration=300)
            inner.addWidget(card)
            created.append(card)
            assert btn.parentWidget() is card

        # Immediately retire all before processEvents flushes pending ShowWindowRequest
        clear_layout_safely(outer)
        assert outer.count() == 0
        for card in created:
            if shiboken6.isValid(card):
                assert card.isHidden() is True
                assert card.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen) is True

        _flush(qapp, 6)
        assert interceptor.unexpected_shows == []
        assert all(not shiboken6.isValid(card) for card in created)
    finally:
        qapp.removeEventFilter(interceptor)
        host.close()
        host.deleteLater()
        _flush(qapp, 6)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_search_history_bar_four_themes_wcag_contrast_and_tooltip_hygiene(
    qapp: QApplication, theme_name: str
) -> None:
    studio_theme.apply(theme_name, app=qapp, accent="cobalt", density="comfortable", scale=100)
    host = QWidget()
    host.resize(760, 80)
    lay = QVBoxLayout(host)
    bar = SearchHistoryBar(host, max_visible=5)
    lay.addWidget(bar)
    try:
        bar.set_items(["星际穿越原盘", "无损古典交响", "科幻小说合集"])
        host.show()
        _flush(qapp)

        assert bar.isVisible() is True
        lbl = bar.findChild(QLabel)
        picks = bar.findChildren(QPushButton, "studioSearchHistoryPickBtn")
        dels = bar.findChildren(QPushButton, "studioSearchHistoryDelBtn")
        clr = bar.findChild(QPushButton, "studioSearchHistoryClearBtn")
        assert lbl is not None and clr is not None and len(picks) == 3 and len(dels) == 3

        host_bgs = [studio_theme.color("bg"), studio_theme.color("surface"), studio_theme.color("card")]
        chip_bgs = [studio_theme.color("card2"), studio_theme.color("hover")]

        for host_w in (lbl, clr):
            fg = _extract_first_qss_color(host_w.styleSheet(), "color")
            assert fg is not None
            for bg in host_bgs:
                ratio = _wcag_contrast(fg, bg)
                assert ratio >= 4.5, f"[{theme_name}] {host_w.objectName() or 'label'} contrast {ratio:.2f} < 4.5"

        for chip_btn in picks + dels:
            fg = _extract_first_qss_color(chip_btn.styleSheet(), "color")
            assert fg is not None
            for bg in chip_bgs:
                ratio = _wcag_contrast(fg, bg)
                assert ratio >= 4.5, f"[{theme_name}] {chip_btn.objectName()} contrast {ratio:.2f} < 4.5"

        for btn in picks + dels + [clr]:
            assert 0 < len(re.sub(r"\s+", "", btn.toolTip())) <= 20
            assert btn.accessibleName().strip() != ""
    finally:
        host.close()
        host.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 2. StudioSkeletonView: 4 Presets x 4 Themes, Zero Pixmap, Hide Stop & Reduced Motion
# ---------------------------------------------------------------------------


def test_studio_skeleton_view_zero_pixmap_allocation_and_preset_validation(qapp: QApplication) -> None:
    src_path = Path(SV.__file__)
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    banned_pixmap_types = {"QPixmap", "QImage", "QBitmap"}
    referenced = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id in banned_pixmap_types
    }
    assert referenced == set(), f"skeleton_views.py must be pure QPainter zero-bitmap, found: {referenced}"

    with pytest.raises(ValueError):
        StudioSkeletonView(preset="invalid_preset")


@pytest.mark.parametrize("preset", SKELETON_PRESETS)
def test_studio_skeleton_view_timer_stops_on_hide_parent_hide_and_reduced_motion(
    qapp: QApplication, preset: str
) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    host = QWidget()
    host.resize(820, 520)
    lay = QVBoxLayout(host)
    skel = StudioSkeletonView(host, preset=preset, count=8)
    lay.addWidget(skel)

    try:
        # Before show: strictly 0 active timers
        assert skel.timer.isActive() is False
        assert skel.is_animating is False

        # Show under fluid motion (no window FrameClock attached) -> 60fps QTimer runs
        host.show()
        skel.show()
        _flush(qapp)
        assert skel.timer.isActive() is True
        assert skel.is_animating is True

        # Direct hide() -> timer immediately stops (0% background CPU)
        skel.hide()
        _flush(qapp, 2)
        assert skel.timer.isActive() is False
        assert skel.is_animating is False

        # Re-show -> resumes, then hiding ancestor host -> immediately stops via HideToParent/Hide
        skel.show()
        _flush(qapp, 2)
        assert skel.timer.isActive() is True
        host.hide()
        _flush(qapp, 2)
        assert skel.timer.isActive() is False
        assert skel.is_animating is False

        # Re-show host -> resumes, then switch to reduced motion -> stops timer immediately while remaining visible
        host.show()
        _flush(qapp, 2)
        assert skel.timer.isActive() is True

        studio_theme.apply("obsidian", app=qapp, reduced_motion=True, motion_feel="reduced")
        M.sync_window_motion_policy(host)
        _flush(qapp, 2)
        assert skel.isVisible() is True
        assert skel.timer.isActive() is False
        assert skel.is_animating is False

        # Cold show while ALREADY in reduced motion -> 0 timer wakeups from frame 0
        skel.hide()
        _flush(qapp, 1)
        skel.show()
        _flush(qapp, 2)
        assert skel.timer.isActive() is False
        assert skel.is_animating is False

        # Also test motion_feel="reduced" alone (including self-halt within 1 tick even without sync_window_motion_policy)
        studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")
        M.sync_window_motion_policy(host)
        _flush(qapp, 2)
        assert skel.timer.isActive() is True
        studio_theme.apply("obsidian", app=qapp, motion_feel="reduced")
        time.sleep(0.025)
        _flush(qapp, 3)
        assert skel.timer.isActive() is False
        assert skel.is_animating is False

        # With shared Window FrameClock attached: uses FrameClock when visible & drops active_subscribers to 0 on hide
        studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")
        clk = M.attach_window_frame_clock(host, allow_offscreen=True)
        skel._sync_motion_state()
        _flush(qapp, 2)
        assert skel.timer.isActive() is False
        assert skel.is_animating is True
        assert clk.diagnostics()["active_subscribers"] == 1

        skel.hide()
        _flush(qapp, 2)
        assert skel.is_animating is False
        assert clk.diagnostics()["active_subscribers"] == 0
        clk.close()
    finally:
        skel.shutdown()
        host.close()
        host.deleteLater()
        _flush(qapp, 6)


def test_studio_skeleton_view_four_presets_x_four_themes_render_and_export_screenshots(
    qapp: QApplication, tmp_path: Path
) -> None:
    M.set_force_motion_for_tests(True)
    verify_dir = Path(os.environ.get("COZONE_VERIFY_SCREEN_DIR", r"D:\cozone-build\verify-110\screens"))
    write_verify = verify_dir.is_dir()

    theme_center_samples: dict[str, tuple[int, int, int]] = {}

    for theme_name in STUDIO_THEMES:
        studio_theme.apply(theme_name, app=qapp, accent="cobalt", reduced_motion=False, motion_feel="fluid")
        _flush(qapp, 2)

        board = QWidget()
        board.setObjectName("ogStudioRoot")
        board.resize(1280, 820)
        root = QVBoxLayout(board)
        root.setContentsMargins(18, 16, 18, 18)
        root.setSpacing(12)

        wave = WaveProgressStrip(board, show_capsule=True, auto_collapse_ms=5000)
        root.addWidget(wave)

        hist = SearchHistoryBar(board, max_visible=6)
        hist.set_items(["太空漫游 4K", "无损交响乐集", "三体全集 EPUB", "纪录片蓝光"])
        root.addWidget(hist)

        grid = QGridLayout()
        grid.setSpacing(14)
        views: list[StudioSkeletonView] = []
        for idx, preset in enumerate(SKELETON_PRESETS):
            v = StudioSkeletonView(board, preset=preset, count=6)
            v._phase = 0.42
            views.append(v)
            grid.addWidget(v, idx // 2, idx % 2)
        root.addLayout(grid, 1)

        try:
            board.show()
            wave.set_wave_progress(6, 32, 14, elapsed_ms=580)
            _flush(qapp, 4)

            # Verify each individual preset renders non-uniform theme-accurate pixels (both animated & reduced-motion)
            for v in views:
                img = QImage(v.size(), QImage.Format.Format_ARGB32_Premultiplied)
                img.fill(Qt.GlobalColor.transparent)
                v.render(img)
                sampled = {
                    img.pixel(x, y)
                    for x in range(16, max(20, img.width() - 16), 28)
                    for y in range(16, max(20, img.height() - 16), 28)
                }
                assert len(sampled) >= 3, f"[{theme_name}/{v.preset}] skeleton rendered blank/flat image"

            full_img = QImage(board.size(), QImage.Format.Format_ARGB32_Premultiplied)
            full_img.fill(studio_theme.color("bg"))
            board.render(full_img)
            bg_c = full_img.pixelColor(4, 4)
            theme_center_samples[theme_name] = (bg_c.red(), bg_c.green(), bg_c.blue())

            local_png = tmp_path / f"S05_skeleton_{theme_name}.png"
            assert full_img.save(str(local_png)) is True
            assert local_png.is_file() and local_png.stat().st_size > 4000

            if write_verify:
                out_png = verify_dir / f"S05_skeleton_{theme_name}.png"
                assert full_img.save(str(out_png)) is True
                assert out_png.is_file() and out_png.stat().st_size > 4000
        finally:
            wave.shutdown()
            for v in views:
                v.shutdown()
            board.close()
            board.deleteLater()
            _flush(qapp, 5)

    # All active Studio themes must produce distinct background tonalities
    assert len(set(theme_center_samples.values())) == len(STUDIO_THEMES), (
        f"Expected {len(STUDIO_THEMES)} distinct theme renders: {theme_center_samples}"
    )


# ---------------------------------------------------------------------------
# 3. WaveProgressStrip Dual-Wave State Transitions & Smooth Auto-Collapse
# ---------------------------------------------------------------------------


def test_wave_progress_strip_state_transitions_and_smooth_collapse(qapp: QApplication) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    host = QWidget()
    host.resize(680, 120)
    lay = QVBoxLayout(host)
    strip = WaveProgressStrip(host, show_capsule=True, auto_collapse_ms=90)
    lay.addWidget(strip)
    lay.addStretch(1)

    try:
        host.show()
        _flush(qapp)

        # 0. Idle initial state
        assert strip.phase_state == "idle"
        assert strip.isVisible() is False
        assert strip.timer.isActive() is False

        # 1. Initial wave searching (0 found so far)
        strip.set_wave_progress(2, 32, 0, elapsed_ms=180)
        _flush(qapp, 2)
        assert strip.isVisible() is True
        assert strip.phase_state == "searching"
        assert strip.status_text == "正在检索 · 已响应 2/32 源 (0.18s)"
        assert strip.timer.isActive() is True

        # 2. First wave out (6/32 sources responded, found > 0)
        strip.set_wave_progress(6, 32, 18, elapsed_ms=580)
        _flush(qapp, 2)
        assert strip.phase_state == "first_wave"
        assert strip.status_text == "首波已出 · 已响应 6/32 源 (0.58s)"
        assert strip.responded == 6 and strip.total == 32 and strip.found == 18
        assert strip.height() >= 22

        # Render check with capsule visible vs 2px line-only mode
        img_cap = QImage(strip.size(), QImage.Format.Format_ARGB32_Premultiplied)
        img_cap.fill(Qt.GlobalColor.transparent)
        strip.render(img_cap)
        assert img_cap.pixelColor(20, 1).alpha() > 30

        strip.set_capsule_visible(False)
        _flush(qapp, 2)
        assert strip.height() == 2
        strip.set_capsule_visible(True)
        _flush(qapp, 2)
        assert strip.height() >= 22

        # 3. Final wave completed (32/32) -> shimmer loop stops immediately, then smoothly collapses & hides
        strip.set_wave_progress(32, 32, 54, elapsed_ms=1260)
        assert strip.phase_state == "completed"
        assert "检索完成 · 已响应 32/32 源 (1.26s)" in strip.status_text
        assert strip.timer.isActive() is False

        deadline = time.perf_counter() + 2.5
        while strip.isVisible() and time.perf_counter() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        _flush(qapp, 4)

        assert strip.isVisible() is False
        assert strip.maximumHeight() == 0
        assert strip.is_animating is False

        # 4. Reduced motion mode: 0 timers during first_wave and deterministic snap collapse
        studio_theme.apply("alabaster", app=qapp, reduced_motion=True, motion_feel="reduced")
        strip.set_wave_progress(8, 24, 5, elapsed_ms=410)
        _flush(qapp, 2)
        assert strip.isVisible() is True
        assert strip.timer.isActive() is False
        assert strip.is_animating is False
        strip.collapse(animate=True)
        _flush(qapp, 2)
        assert strip.isVisible() is False
        assert strip.maximumHeight() == 0
    finally:
        strip.shutdown()
        host.close()
        host.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 4. motion.py Zero Hardcoded Hex & deleteLater() Lifecycle Hygiene
# ---------------------------------------------------------------------------


def test_motion_and_skeleton_views_zero_hardcoded_hex_colors() -> None:
    hex_pat = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for mod in (M, SV):
        path = Path(mod.__file__)
        hits = [
            f"{path.name}:{lineno}: {m.group(0)}"
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            for m in hex_pat.finditer(line)
        ]
        assert hits == [], f"Hardcoded hex colors must be 0, found: {hits}"


def test_motion_and_skeleton_deletelater_zero_dangling_callbacks_or_runtime_error(qapp: QApplication) -> None:
    M.set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    host = QWidget()
    host.resize(640, 420)
    lay = QVBoxLayout(host)

    shimmer = M.ShimmerSkeleton(host, rows=3, card_height=44)
    pulse = M.LoadingPulseBar(host)
    skel = StudioSkeletonView(host, preset="book_cards", count=4)
    wave = WaveProgressStrip(host, auto_collapse_ms=40)
    box = QWidget(host)
    box.resize(120, 40)
    for w in (shimmer, pulse, skel, wave, box):
        lay.addWidget(w)

    late_callbacks: list[str] = []
    try:
        host.show()
        wave.set_wave_progress(4, 16, 3, elapsed_ms=220)
        _flush(qapp, 3)

        assert shimmer.is_animating() is True
        assert pulse.is_animating is True
        assert skel.is_animating is True
        assert wave.is_animating is True

        M.animate_property(
            box,
            b"geometry",
            QRect(0, 0, 120, 40),
            QRect(20, 20, 140, 50),
            duration=240,
            on_finished=lambda: late_callbacks.append("prop_done"),
        )
        M.animate_variant(
            box,
            "v_del",
            0.0,
            1.0,
            lambda _v: None,
            duration=240,
            on_finished=lambda: late_callbacks.append("var_done"),
        )
        M.schedule_guarded_delay(box, 15, lambda: late_callbacks.append("delay_done"), key="d_del")

        # Call deleteLater() directly while all animations/timers are actively running
        for w in (shimmer, pulse, skel, wave, box):
            w.deleteLater()

        _flush(qapp, 8)
        time.sleep(0.04)
        _flush(qapp, 8)

        assert late_callbacks == [], f"Deleted widgets fired dangling callbacks: {late_callbacks}"
        assert all(not shiboken6.isValid(w) for w in (shimmer, pulse, skel, wave, box))

        # Switching themes after widgets were destroyed must trigger 0 RuntimeError from stale signal slots
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=qapp)
        _flush(qapp, 4)
    finally:
        host.close()
        host.deleteLater()
        _flush(qapp, 6)


def test_s05_files_utf8_lf_and_privacy_gate_zero_hits() -> None:
    from tools import privacy_gate

    repo_root = Path(__file__).resolve().parents[1]
    targets = [
        repo_root / "cozone" / "gui" / "studio" / "skeleton_views.py",
        repo_root / "cozone" / "gui" / "studio" / "motion.py",
        repo_root / "cozone" / "gui" / "studio" / "search_history_bar.py",
        repo_root / "tests" / "test_v110_s05_skeleton_popup_hygiene.py",
    ]
    needles = privacy_gate.words()
    for path in targets:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path.name}"
        assert b"\r" not in raw, f"CRLF/CR found in {path.name}"
        if needles:
            assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), (
                f"Privacy gate hit in {path.name}"
            )

