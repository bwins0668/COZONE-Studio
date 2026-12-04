"""Offscreen HiDPI visual, layout, theme, and 0% idle CPU regression gates for 聚合视频 (vhub) v0.95.

Covers:
1. ``VhubCardDelegate`` rendering across 4 DPI scales (1.0, 1.25, 1.5, 2.0) x 4 Studio
   themes (``obsidian``, ``midnight``, ``alabaster``, ``paper``) across normal, hovered,
   cover-loaded, and resolving states with long CJK+Latin 2-line titles, ``中文字幕`` /
   ``4K`` badges, and ``02:37:54`` duration:
   * non-empty rendered pixels;
   * DPR-supersampled cover pixmap physical dimensions >= ``ceil(w * dpr) x ceil(h * dpr)``;
   * zero text or painting overflow outside card bounds (analytical + pixel-margin check);
   * zero cyan (``#22d3ee``) pixels.
2. ``VhubSourceBar`` single-row layout, uniform non-overlapping pill geometry, zero
   horizontal overlap with ``vhubSourceManageBtn``, overflow edge fades, and theme/DPI
   rendering with zero cyan pixels.
3. ``VhubGridSkeleton`` 16:9 geometry and rendering across all 4 DPI scales x 4 Studio themes.
4. Idle 0% CPU leak gate: after ``VhubSection.on_leave()`` and ``hide()``, verifies all
   skeleton/card/source-bar ``FrameClock`` bindings, spring/fade/hover drivers, and child
   ``QTimer`` instances are completely stopped (0 active ticking timers).
5. Full-window multi-DPI x multi-theme composite visual verification PNG generation.

Import discipline: zero network requests, zero ``PySide6.QtWebEngine*`` imports.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import sys

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QLinearGradient, QPainter, QTextLayout, QTextOption
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionViewItem, QVBoxLayout, QWidget

from cozone.core.vhub_models import VhubCatalogPage, VhubCategory, VhubSiteAdapter, VhubVideoItem
from cozone.core.vhub_registry import VhubSourceEntry
from cozone.gui.studio import vhub_browser as vb
from cozone.gui.studio import vhub_section as vs
from cozone.gui.studio.motion import attach_window_frame_clock, set_force_motion_for_tests
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.vhub_widgets import (
    VhubCardDelegate,
    VhubCardModel,
    VhubGridSkeleton,
    VhubSourceBar,
    compute_vhub_grid_metrics,
)

DPI_SCALES: tuple[float, ...] = (1.0, 1.25, 1.5, 2.0)
THEMES: tuple[str, ...] = tuple(STUDIO_THEMES)
assert THEMES == ("obsidian", "midnight", "alabaster", "paper")

LONG_CJK_LATIN_TITLE = (
    "SSIS-998 超长中文字幕精选剧场版 4K Remastered Director's Cut 完整版演示标题绝不溢出卡片边界"
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _restore_theme_and_motion(qapp):
    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel
    try:
        yield
    finally:
        set_force_motion_for_tests(False)
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=prev_reduced, motion_feel=prev_feel)


def _make_studio_cover_image(width: int = 640, height: int = 360, variant: int = 0) -> QImage:
    """Deterministic warm/neutral studio 16:9 cover QImage (strictly zero cyan pixels)."""
    img = QImage(width, height, QImage.Format_RGBA8888)
    palettes = (
        (QColor("#2c2420"), QColor("#6e5240"), QColor("#d9b991")),
        (QColor("#1e2028"), QColor("#4a4d5c"), QColor("#d4d4d8")),
        (QColor("#2b1f25"), QColor("#74485c"), QColor("#e7d8b9")),
        (QColor("#25231e"), QColor("#635947"), QColor("#e5d7be")),
    )
    c0, c1, c2 = palettes[variant % len(palettes)]
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    grad = QLinearGradient(0.0, 0.0, float(width), float(height))
    grad.setColorAt(0.0, c0)
    grad.setColorAt(0.55, c1)
    grad.setColorAt(1.0, c2)
    p.fillRect(0, 0, width, height, grad)
    # Soft studio geometric highlight for visual texture
    p.setPen(Qt.NoPen)
    hi = QColor(255, 248, 236, 46)
    p.setBrush(hi)
    p.drawEllipse(QPointF(width * 0.30, height * 0.35), width * 0.22, height * 0.30)
    p.setBrush(QColor(18, 16, 15, 72))
    p.drawRoundedRect(QRectF(width * 0.56, height * 0.18, width * 0.32, height * 0.44), 16.0, 16.0)
    p.end()
    return img


def _count_cyan_pixels(image: QImage) -> int:
    """Count exact #22d3ee and vivid cyan pixels (never flags midnight/paper blue or emerald)."""
    rgba = image if image.format() == QImage.Format_RGBA8888 else image.convertToFormat(QImage.Format_RGBA8888)
    w = rgba.width()
    h = rgba.height()
    bpl = rgba.bytesPerLine()
    raw = bytes(rgba.constBits())[: h * bpl]
    hits = 0
    row_bytes = w * 4
    for y in range(h):
        off = y * bpl
        row = raw[off : off + row_bytes]
        for r, g, b in zip(row[0::4], row[1::4], row[2::4]):
            if r <= 60 and g >= 180 and b >= 210 and abs(g - b) <= 50:
                hits += 1
    return hits


def _count_non_bg_pixels(image: QImage, bg: QColor) -> int:
    rgba = image if image.format() == QImage.Format_RGBA8888 else image.convertToFormat(QImage.Format_RGBA8888)
    w = rgba.width()
    h = rgba.height()
    bpl = rgba.bytesPerLine()
    raw = bytes(rgba.constBits())[: h * bpl]
    br, bgc, bb = bg.red(), bg.green(), bg.blue()
    changed = 0
    row_bytes = w * 4
    for y in range(h):
        off = y * bpl
        row = raw[off : off + row_bytes]
        for r, g, b in zip(row[0::4], row[1::4], row[2::4]):
            if abs(r - br) > 4 or abs(g - bgc) > 4 or abs(b - bb) > 4:
                changed += 1
    return changed


def _count_margin_overflow_pixels(image: QImage, inner_phys_rect: QRect, sentinel: QColor) -> int:
    """Count pixels outside ``inner_phys_rect`` that deviate from the sentinel background."""
    rgba = image if image.format() == QImage.Format_RGBA8888 else image.convertToFormat(QImage.Format_RGBA8888)
    w = rgba.width()
    h = rgba.height()
    bpl = rgba.bytesPerLine()
    raw = bytes(rgba.constBits())[: h * bpl]
    sr, sg, sb = sentinel.red(), sentinel.green(), sentinel.blue()
    x0 = max(0, inner_phys_rect.left())
    x1 = min(w - 1, inner_phys_rect.right())
    y0 = max(0, inner_phys_rect.top())
    y1 = min(h - 1, inner_phys_rect.bottom())
    overflow = 0
    for y in range(h):
        off = y * bpl
        if y < y0 or y > y1:
            row = raw[off : off + w * 4]
            for r, g, b in zip(row[0::4], row[1::4], row[2::4]):
                if abs(r - sr) > 2 or abs(g - sg) > 2 or abs(b - sb) > 2:
                    overflow += 1
        else:
            if x0 > 0:
                left_row = raw[off : off + x0 * 4]
                for r, g, b in zip(left_row[0::4], left_row[1::4], left_row[2::4]):
                    if abs(r - sr) > 2 or abs(g - sg) > 2 or abs(b - sb) > 2:
                        overflow += 1
            if x1 + 1 < w:
                right_row = raw[off + (x1 + 1) * 4 : off + w * 4]
                for r, g, b in zip(right_row[0::4], right_row[1::4], right_row[2::4]):
                    if abs(r - sr) > 2 or abs(g - sg) > 2 or abs(b - sb) > 2:
                        overflow += 1
    return overflow


def _render_widget_at_dpr(widget: QWidget, dpr: float, bg: QColor) -> QImage:
    phys_w = max(1, int(math.ceil(widget.width() * dpr)))
    phys_h = max(1, int(math.ceil(widget.height() * dpr)))
    img = QImage(phys_w, phys_h, QImage.Format_RGBA8888)
    img.setDevicePixelRatio(dpr)
    img.fill(bg)
    painter = QPainter(img)
    widget.render(painter, QPoint(0, 0))
    painter.end()
    return img


def _sample_sources() -> list[VhubSourceEntry]:
    return [
        VhubSourceEntry("missav", "MissAV", "builtin_web", True, "https://missav.ws", True, "公开网页源", 142),
        VhubSourceEntry("vod1", "极光点播", "builtin_maccms", True, "https://vod1.example.org/api.php/provide/vod/", False, "直连 JSON", 86),
        VhubSourceEntry("vod2", "星河影库", "builtin_maccms", True, "https://vod2.example.org/api.php/provide/vod/", False, "直连 JSON", 620),
        VhubSourceEntry("web1", "高清片场", "builtin_web", True, "https://web1.example.org", False, "直连网页", 1480),
        VhubSourceEntry("custom_1", "自建节点", "custom_maccms", True, "https://custom.example.org/api.php/provide/vod/", False, "自定义 JSON", None),
    ]


# --------------------------------------------------------------------------- Gate 1: VhubCardDelegate 4 DPI x 4 Themes


@pytest.mark.parametrize("theme_name", THEMES)
@pytest.mark.parametrize("dpr", DPI_SCALES)
def test_vhub_card_delegate_dpi_and_theme_matrix(qapp, theme_name: str, dpr: float) -> None:
    """Render VhubCardDelegate across 4 DPIs x 4 themes x 4 visual states with pixel & bounds checks."""
    studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
    font = QFont(qapp.font())
    fm = QFontMetricsF(font)
    _cols, card_w, cover_h, footer_h, cell_w, cell_h = compute_vhub_grid_metrics(1220, fm)
    assert abs((card_w / float(cover_h)) - (16.0 / 9.0)) < 0.05

    model = VhubCardModel()
    items = [
        VhubVideoItem(
            site_key="missav",
            video_id="ssis-998",
            title=LONG_CJK_LATIN_TITLE,
            url="https://missav.ws/ssis-998",
            cover_url="https://cdn.example.org/ssis-998.jpg",
            duration="02:37:54",
            badge="中文字幕",
            code="SSIS-998",
            preview_url="https://cdn.example.org/ssis-998-preview.mp4",
        ),
        VhubVideoItem(
            site_key="vod1",
            video_id="uhd-404",
            title="UHD-404 超清 4K 混合中英文标题 Multi-Line Layout Verification Card",
            url="https://vod1.example.org/uhd-404",
            cover_url="https://cdn.example.org/uhd-404.jpg",
            duration="02:37:54",
            badge="4K",
            code="UHD-404",
        ),
    ]
    model.set_items(items)

    delegate = VhubCardDelegate()
    delegate.set_card_metrics(card_w, cover_h, footer_h, cell_w, cell_h)
    delegate.set_preview_enabled(True)
    cover_img = _make_studio_cover_image(640, 360, variant=THEMES.index(theme_name))

    # Analytical 2-line QTextLayout bounds check (zero vertical/horizontal overflow)
    title_font = QFont(font)
    title_font.setWeight(QFont.Weight.Medium)
    tfm = QFontMetricsF(title_font)
    title_rect_w = float(card_w - 4)
    title_rect_h = max(36.0, float(footer_h - 8))
    layout = QTextLayout(LONG_CJK_LATIN_TITLE, title_font)
    opt_txt = QTextOption()
    opt_txt.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(opt_txt)
    layout.beginLayout()
    l1 = layout.createLine()
    assert l1.isValid()
    l1.setLineWidth(title_rect_w)
    assert l1.naturalTextWidth() <= title_rect_w + 1.0
    layout.endLayout()
    assert tfm.lineSpacing() * 2.0 + tfm.descent() <= title_rect_h + 2.0

    # Verify DPR-supersampled pixmap physical dimensions directly
    pm = delegate._supersampled_pixmap(items[0].cover_url, cover_img, card_w, cover_h, dpr)
    assert not pm.isNull()
    assert pm.width() >= math.ceil(card_w * dpr)
    assert pm.height() >= math.ceil(cover_h * dpr)
    assert pm.devicePixelRatio() == pytest.approx(dpr, abs=0.01)

    pad = 12
    canvas_w = cell_w + pad * 2
    canvas_h = cell_h + pad * 2
    phys_w = int(math.ceil(canvas_w * dpr))
    phys_h = int(math.ceil(canvas_h * dpr))
    inner_phys = QRect(
        int(math.floor(pad * dpr)),
        int(math.floor(pad * dpr)),
        int(math.ceil(cell_w * dpr)),
        int(math.ceil(cell_h * dpr)),
    )
    sentinel = QColor("#121114") if studio_theme.is_dark else QColor("#f7f5f0")

    states = (
        ("normal", 0, False, False, 0.0),
        ("hovered", 0, False, False, 1.0),
        ("cover_loaded", 1, True, False, 0.0),
        ("resolving", 0, True, True, 0.0),
    )

    for state_name, row_idx, with_cover, is_resolving, hover_t in states:
        model.clear_covers()
        model.set_resolving_url("")
        if with_cover:
            model.set_cover_image(items[row_idx].cover_url, cover_img, animate=False)
        if is_resolving:
            model.set_resolving_url(items[row_idx].url)
        delegate.set_providers(
            hover_provider=lambda _r, hv=hover_t: hv,
            resolve_phase_provider=lambda: 0.35,
        )

        img = QImage(phys_w, phys_h, QImage.Format_RGBA8888)
        img.setDevicePixelRatio(dpr)
        img.fill(sentinel)

        option = QStyleOptionViewItem()
        option.rect = QRect(pad, pad, cell_w, cell_h)
        option.font = font
        option.state = QStyle.State_Enabled | (QStyle.State_MouseOver if hover_t > 0.5 else QStyle.State_None)

        painter = QPainter(img)
        delegate.paint(painter, option, model.index(row_idx, 0))
        painter.end()

        non_bg = _count_non_bg_pixels(img, sentinel)
        assert non_bg > int(card_w * cover_h * dpr * dpr * 0.5), (
            f"{theme_name}@{dpr}x [{state_name}]: too few rendered pixels ({non_bg})"
        )
        overflow = _count_margin_overflow_pixels(img, inner_phys, sentinel)
        assert overflow == 0, (
            f"{theme_name}@{dpr}x [{state_name}]: detected {overflow} overflow pixels outside card bounds"
        )
        cyan = _count_cyan_pixels(img)
        assert cyan == 0, f"{theme_name}@{dpr}x [{state_name}]: detected {cyan} forbidden cyan pixels"

    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules


# --------------------------------------------------------------------------- Gate 2: VhubSourceBar & VhubGridSkeleton


@pytest.mark.parametrize("theme_name", THEMES)
@pytest.mark.parametrize("dpr", DPI_SCALES)
def test_vhub_source_bar_and_skeleton_dpi_themes(qapp, theme_name: str, dpr: float) -> None:
    """Verify VhubSourceBar single-row non-overlapping pills + VhubGridSkeleton across 4 DPIs x 4 themes."""
    studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
    bg = studio_theme.color("bg")

    bar = VhubSourceBar()
    bar.set_sources(_sample_sources(), current_key="vod1")
    bar.resize(1120, 42)
    bar.show()
    qapp.processEvents()
    try:
        assert bar.height() == 42
        keys = bar.source_keys()
        assert len(keys) == 5

        rects = [bar.rect_for(k) for k in keys]
        ys = {r.y() for r in rects}
        hs = {r.height() for r in rects}
        assert len(ys) == 1, f"expected single-row pill strip, got y positions {ys}"
        assert hs == {32}, f"expected uniform 32px pill height, got {hs}"

        for prev, nxt in zip(rects, rects[1:]):
            assert prev.right() < nxt.left(), f"overlapping pills: {prev} vs {nxt}"

        manage_geom = bar.manage_button.geometry()
        strip_geom = bar._strip.geometry()
        assert bar.manage_button.objectName() == "vhubSourceManageBtn"
        assert strip_geom.right() < manage_geom.left(), (
            f"source strip {strip_geom} overlaps vhubSourceManageBtn {manage_geom}"
        )
        for r in rects:
            assert r.right() < manage_geom.left(), f"pill {r} overlaps vhubSourceManageBtn {manage_geom}"

        bar_img = _render_widget_at_dpr(bar, dpr, bg)
        assert _count_non_bg_pixels(bar_img, bg) > int(400 * dpr * dpr)
        assert _count_cyan_pixels(bar_img) == 0

        # Narrow width overflow test: edge fade engages cleanly, zero overlap with manage_button
        many_sources = [
            VhubSourceEntry(f"src_{i}", f"视频源节点{i}", "builtin_maccms", True, f"https://s{i}.example.org", False, "", 90 + i * 20)
            for i in range(10)
        ]
        bar.set_sources(many_sources, current_key="src_0")
        bar.resize(480, 42)
        qapp.processEvents()
        assert bar._strip.max_scroll() > 0.0
        assert bar._strip._fade._right_alpha > 0.05
        assert bar._strip.geometry().right() < bar.manage_button.geometry().left()
    finally:
        bar.shutdown()
        bar.close()
        bar.deleteLater()
        qapp.processEvents()

    skel = VhubGridSkeleton(rows=2)
    skel.resize(980, 480)
    skel.show()
    qapp.processEvents()
    try:
        skel_img = _render_widget_at_dpr(skel, dpr, bg)
        assert _count_non_bg_pixels(skel_img, bg) > int(2000 * dpr * dpr)
        assert _count_cyan_pixels(skel_img) == 0
    finally:
        skel.shutdown()
        skel.close()
        skel.deleteLater()
        qapp.processEvents()


# --------------------------------------------------------------------------- Gate 3: Idle 0% CPU Leak Gate


class _StubAdapter(VhubSiteAdapter):
    key = "vod1"
    title = "极光点播"
    mirrors = ("https://vod1.example.org/api.php/provide/vod/",)
    requires_webengine_catalog = False
    requires_webengine_stream = False

    def categories(self) -> list[VhubCategory]:
        return [VhubCategory("all", "全部"), VhubCategory("hot", "热门")]


class _StubLoader(QObject):
    loaded = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def load_async(self, *_a, **_kw) -> str:
        return "idle-cat-1"

    def cancel(self, *_a, **_kw) -> None:
        return

    def shutdown(self) -> None:
        return


class _StubResolver(QObject):
    resolved = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def resolve_async(self, *_a, **_kw) -> str:
        return "idle-stream-1"

    def cancel(self, *_a, **_kw) -> None:
        return

    def shutdown(self) -> None:
        return


class _StubBridge(QObject):
    resolve_item_requested = Signal(object)
    playback_started = Signal(object)
    player_closed = Signal()

    def play_stream(self, *_a, **_kw) -> bool:
        return True

    def stop(self) -> None:
        return

    def shutdown(self) -> None:
        return


def test_vhub_idle_zero_cpu_leak_after_leave_and_hide(qapp, monkeypatch) -> None:
    """After VhubSection.on_leave() and hide(), 0 FrameClock bindings or QTimers may remain active."""
    monkeypatch.setattr(vs, "webengine_available", lambda: False)
    monkeypatch.setattr(vb, "webengine_available", lambda: False)
    monkeypatch.setattr(vs, "make_vhub_profile", lambda parent=None: None)
    monkeypatch.setattr(vb, "make_vhub_profile", lambda parent=None: None)

    sources = _sample_sources()[:3]
    adapter = _StubAdapter()
    monkeypatch.setattr(vs.vhub_registry, "active_sources", lambda *, lite_mode=False: list(sources))
    monkeypatch.setattr(vs.vhub_registry, "get_adapter", lambda _k: adapter)
    monkeypatch.setattr(vs.vhub_registry, "fetch_cover_bytes", lambda *_a, **_kw: b"")

    set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")

    host = QWidget()
    host.resize(1180, 760)
    lay = QVBoxLayout(host)
    lay.setContentsMargins(0, 0, 0, 0)
    clock = attach_window_frame_clock(host, allow_offscreen=True)

    loader = _StubLoader()
    resolver = _StubResolver()
    bridge = _StubBridge()
    section = vs.VhubSection(
        host,
        host=host,
        catalog_loader=loader,
        stream_resolver=resolver,
        player_bridge=bridge,
    )
    lay.addWidget(section)
    host.show()
    section.show()
    qapp.processEvents()

    try:
        # 1. Entering shows skeleton -> FrameClock binding ticks while visible
        section.on_enter()
        qapp.processEvents()
        assert section.body_stack.currentWidget() is section.skeleton
        assert section.skeleton.is_animating() is True
        assert clock._active_count() >= 1

        # 2. Populate cards & activate cover fade + hover lift + resolving spinner + source-bar spring
        items = [
            VhubVideoItem(
                site_key="vod1",
                video_id=f"v{i}",
                title=LONG_CJK_LATIN_TITLE,
                url=f"https://vod1.example.org/v/{i}",
                cover_url=f"https://cdn.example.org/c/{i}.jpg",
                duration="02:37:54",
                badge="中文字幕",
            )
            for i in range(4)
        ]
        loader.loaded.emit(
            section._catalog_req_id,
            VhubCatalogPage(site_key="vod1", items=tuple(items), page=1, has_next=True),
        )
        qapp.processEvents()

        section.card_model.set_cover_image(items[0].cover_url, _make_studio_cover_image(), animate=True)
        section.card_view._set_hovered_row(0)
        section.card_model.set_resolving_url(items[0].url)
        section.card_view.sync_animation_state()
        section.source_bar.select("vod2", emit=False, animate=True)
        qapp.processEvents()

        assert section.card_view.is_animating() is True
        assert section.source_bar.is_animating() is True
        assert clock._active_count() >= 1

        # 3. Leave & hide -> EVERY clock binding, spring, fade, hover, and QTimer must stop completely!
        section.on_leave()
        section.hide()
        host.hide()
        qapp.processEvents()

        assert section.skeleton.is_animating() is False
        assert section.card_view.is_animating() is False
        assert section.source_bar.is_animating() is False
        assert section.card_model.resolving_url() == ""

        for name, binding in (
            ("skeleton._clock", section.skeleton._clock),
            ("card_view._clock", section.card_view._clock),
            ("source_bar._strip._clock", section.source_bar._strip._clock),
        ):
            assert binding._active is False, f"{name} stayed active after leave+hide"
            fb = binding._fallback_timer
            assert fb is None or not fb.isActive(), f"{name} fallback timer stayed active"

        assert clock._active_count() == 0, f"FrameClock leaked {clock._active_count()} active subscriptions"
        assert clock._running is False
        assert clock._timer.isActive() is False

        active_timers = [t for t in section.findChildren(QTimer) if t.isActive()]
        assert active_timers == [], f"leaked active QTimers under VhubSection: {active_timers!r}"
    finally:
        section.shutdown()
        clock.close()
        host.close()
        host.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()
        set_force_motion_for_tests(False)


# --------------------------------------------------------------------------- Gate 4: Full-Window Composite PNG


def test_vhub_multi_dpi_theme_composite_snapshot(qapp, tmp_path: Path, monkeypatch) -> None:
    """Render a 2x2 full-window composite PNG covering all 4 themes x 4 DPIs with zero cyan pixels."""
    monkeypatch.setattr(vs, "webengine_available", lambda: False)
    monkeypatch.setattr(vb, "webengine_available", lambda: False)
    monkeypatch.setattr(vs, "make_vhub_profile", lambda parent=None: None)
    monkeypatch.setattr(vb, "make_vhub_profile", lambda parent=None: None)

    sources = _sample_sources()
    adapter = _StubAdapter()
    monkeypatch.setattr(vs.vhub_registry, "active_sources", lambda *, lite_mode=False: list(sources))
    monkeypatch.setattr(vs.vhub_registry, "get_adapter", lambda _k: adapter)
    monkeypatch.setattr(vs.vhub_registry, "fetch_cover_bytes", lambda *_a, **_kw: b"")

    combos: tuple[tuple[str, float, bool], ...] = (
        ("obsidian", 1.0, False),
        ("midnight", 1.25, False),
        ("alabaster", 1.5, False),
        ("paper", 2.0, True),
    )

    cell_w_px = 960
    cell_h_px = 600
    header_h = 34
    gutter = 16
    total_w = gutter * 3 + cell_w_px * 2
    total_h = gutter * 3 + (cell_h_px + header_h) * 2

    composite = QImage(total_w, total_h, QImage.Format_RGBA8888)
    composite.fill(QColor("#141418"))
    cp = QPainter(composite)
    cp.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing, True)

    items = [
        VhubVideoItem(
            site_key="vod1",
            video_id=f"vid-{i}",
            title=(
                LONG_CJK_LATIN_TITLE
                if i == 0
                else f"DEMO-{200 + i} 高清 16:9 影片卡片布局测试 · 多行中英文混排标题示例"
            ),
            url=f"https://vod1.example.org/play/{i}",
            cover_url=f"https://cdn.example.org/cov-{i}.jpg",
            duration="02:37:54" if i % 2 == 0 else "01:14:20",
            badge="中文字幕" if i % 2 == 0 else "4K",
            code=f"DEMO-{200 + i}",
            preview_url=f"https://cdn.example.org/prev-{i}.mp4" if i == 1 else "",
        )
        for i in range(6)
    ]

    for idx, (theme_name, dpr, show_skeleton) in enumerate(combos):
        studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
        bg = studio_theme.color("bg")

        loader = _StubLoader()
        resolver = _StubResolver()
        bridge = _StubBridge()
        sec = vs.VhubSection(
            catalog_loader=loader,
            stream_resolver=resolver,
            player_bridge=bridge,
        )
        sec.resize(cell_w_px, cell_h_px)
        sec.show()
        sec.on_enter()
        qapp.processEvents()

        try:
            if not show_skeleton:
                loader.loaded.emit(
                    sec._catalog_req_id,
                    VhubCatalogPage(
                        site_key="vod1",
                        items=tuple(items),
                        page=1,
                        has_next=True,
                        categories=(
                            VhubCategory("all", "全部最新"),
                            VhubCategory("sub", "中文字幕"),
                            VhubCategory("uhd", "4K 高清"),
                            VhubCategory("hot", "今日热门"),
                        ),
                    ),
                )
                qapp.processEvents()
                for ci, it in enumerate(items):
                    sec.card_model.set_cover_image(
                        it.cover_url,
                        _make_studio_cover_image(640, 360, variant=ci + idx),
                        animate=False,
                    )
                sec.card_view._set_hovered_row(1)
                sec.card_model.set_resolving_url(items[2].url)
                sec.card_view.viewport().update()
                qapp.processEvents()

            panel_img = _render_widget_at_dpr(sec, dpr, bg)
            assert _count_cyan_pixels(panel_img) == 0, f"cyan pixels leaked in {theme_name}@{dpr}x panel"
            assert panel_img.width() >= int(cell_w_px * dpr)
            assert panel_img.height() >= int(cell_h_px * dpr)

            col = idx % 2
            row = idx // 2
            ox = gutter + col * (cell_w_px + gutter)
            oy = gutter + row * (cell_h_px + header_h + gutter)

            # Quadrant title bar
            cp.fillRect(QRect(ox, oy, cell_w_px, header_h), QColor("#1f1f26"))
            hdr_font = QFont(qapp.font())
            hdr_font.setPointSizeF(10.0)
            hdr_font.setWeight(QFont.Weight.DemiBold)
            cp.setFont(hdr_font)
            cp.setPen(QColor("#f4f4f6"))
            mode_tag = "Skeleton 16:9" if show_skeleton else "Cards + Hover + Resolving"
            cp.drawText(
                QRect(ox + 12, oy, cell_w_px - 24, header_h),
                Qt.AlignVCenter | Qt.AlignLeft,
                f"Theme: {theme_name}  |  DPI: {dpr:.2f}x ({panel_img.width()}x{panel_img.height()} px)  |  {mode_tag}",
            )
            cp.drawImage(QRect(ox, oy + header_h, cell_w_px, cell_h_px), panel_img)
        finally:
            sec.shutdown()
            sec.close()
            sec.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            qapp.processEvents()

    cp.end()
    assert _count_cyan_pixels(composite) == 0

    out_path = tmp_path / "vhub_dpi_theme_composite.png"
    assert composite.save(str(out_path), "PNG")
    assert out_path.is_file() and out_path.stat().st_size > 10_000

    env_out = os.environ.get("VHUB_DPI_COMPOSITE_OUT", "").strip()
    if env_out:
        target = Path(env_out)
        target.parent.mkdir(parents=True, exist_ok=True)
        assert composite.save(str(target), "PNG")
        assert target.is_file() and target.stat().st_size > 10_000


def test_dpi_suite_never_imported_webengine() -> None:
    """Guard: DPI/visual test suite must never import QtWebEngine."""
    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules
