"""v1.1.5 Slice 3 tests: 2.5D physical skeuomorphic page-curl geometry, renderer, and overlay lifecycle."""
from __future__ import annotations

import math
import time

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from cozone.gui.studio.ebook_page_curl import (
    DEFAULT_PAGE_TURN_STYLE,
    PAGE_TURN_STYLES,
    PageCurlGeometry,
    PageCurlOverlay,
    compute_page_curl_geometry,
    normalize_page_turn_style,
    render_page_curl_frame,
)
from cozone.gui.studio.theme import studio_theme
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _restore_motion_theme():
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel
    studio_theme._reduced_motion = False
    studio_theme._motion_feel = "fluid"
    yield
    studio_theme._reduced_motion = prev_reduced
    studio_theme._motion_feel = prev_feel


def _flush(rounds: int = 4) -> None:
    app = QApplication.instance()
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        if app is not None:
            app.processEvents()


def _wait_until(predicate, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    app = QApplication.instance()
    while time.monotonic() < deadline:
        if predicate():
            return True
        if app is not None:
            app.processEvents()
        time.sleep(0.01)
    return bool(predicate())


def _polygon_area(poly) -> float:
    n = poly.count()
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(n):
        a = poly.at(i)
        b = poly.at((i + 1) % n)
        acc += a.x() * b.y() - b.x() * a.y()
    return 0.5 * abs(acc)


def _make_page_pixmap(
    w: int,
    h: int,
    *,
    stage_bg: str,
    book_rect: QRectF,
    paper_bg: str,
    ink_color: str,
    stripe_phase: int = 0,
    dpr: float = 1.0,
) -> QPixmap:
    pw = int(round(w * dpr))
    ph = int(round(h * dpr))
    img = QImage(pw, ph, QImage.Format_ARGB32_Premultiplied)
    img.setDevicePixelRatio(dpr)
    img.fill(QColor(stage_bg))

    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(paper_bg))
    p.drawRoundedRect(book_rect, 10.0, 10.0)

    # Distinct synthetic horizontal prose lines so before/after pages differ strongly across the spread.
    p.setPen(QPen(QColor(ink_color), 3.0))
    left_x = book_rect.left() + 28.0
    right_x = book_rect.right() - 28.0
    y = book_rect.top() + 34.0 + (stripe_phase * 11.0)
    idx = 0
    while y < book_rect.bottom() - 28.0:
        if (idx + stripe_phase) % 2 == 0:
            p.drawLine(QPointF(left_x, y), QPointF(book_rect.center().x() - 24.0, y))
        else:
            p.drawLine(QPointF(book_rect.center().x() + 24.0, y), QPointF(right_x, y))
        y += 22.0
        idx += 1
    p.end()

    pm = QPixmap.fromImage(img)
    pm.setDevicePixelRatio(dpr)
    return pm


def _render_to_image(
    w: int,
    h: int,
    before_pm: QPixmap,
    after_pm: QPixmap,
    book_rect: QRectF,
    **kwargs,
) -> QImage:
    img = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
    img.fill(Qt.transparent)
    p = QPainter(img)
    try:
        render_page_curl_frame(
            p,
            QRectF(0.0, 0.0, float(w), float(h)),
            before_pm,
            after_pm,
            book_rect,
            **kwargs,
        )
    finally:
        p.end()
    return img


def _diff_pixel_count(a: QImage, b: QImage, *, rect: QRectF | None = None, step: int = 2, tol: int = 3) -> int:
    assert a.size() == b.size()
    x0 = 0 if rect is None else max(0, int(rect.left()))
    y0 = 0 if rect is None else max(0, int(rect.top()))
    x1 = a.width() if rect is None else min(a.width(), int(rect.right()))
    y1 = a.height() if rect is None else min(a.height(), int(rect.bottom()))
    diff = 0
    for y in range(y0, y1, step):
        for x in range(x0, x1, step):
            pa = a.pixelColor(x, y)
            pb = b.pixelColor(x, y)
            if (
                abs(pa.red() - pb.red()) > tol
                or abs(pa.green() - pb.green()) > tol
                or abs(pa.blue() - pb.blue()) > tol
            ):
                diff += 1
    return diff


# ---------------------------------------------------------------------------
# 1. Style normalization & frozen constants
# ---------------------------------------------------------------------------
def test_style_constants_and_normalize_mappings() -> None:
    assert PAGE_TURN_STYLES == (("curl", "仿真翻页"), ("slide", "平滑滑动"), ("none", "无动画"))
    assert DEFAULT_PAGE_TURN_STYLE == "curl"

    for raw in ("curl", "CURL", "  realistic ", "skeuomorphic", "仿真", "仿真翻页"):
        assert normalize_page_turn_style(raw) == "curl"
    for raw in ("slide", "SLIDE", "smooth", " 滑动 ", "平滑滑动"):
        assert normalize_page_turn_style(raw) == "slide"
    for raw in ("none", "NONE", "off", "instant", "无", "无动画"):
        assert normalize_page_turn_style(raw) == "none"
    for raw in (None, "", "   ", "unknown_mode", "flip3d"):
        assert normalize_page_turn_style(raw) == "curl"


# ---------------------------------------------------------------------------
# 2. Exact 2.5D diagonal/cylindrical fold geometry & reflection invariants
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("touch_y_ratio", [0.18, 0.50, 0.82])
@pytest.mark.parametrize("is_dual_spread", [True, False])
@pytest.mark.parametrize("progress", [0.05, 0.25, 0.50, 0.75, 0.92])
def test_compute_page_curl_geometry_invariants(
    direction: int,
    touch_y_ratio: float,
    is_dual_spread: bool,
    progress: float,
) -> None:
    book = QRectF(40.0, 24.0, 720.0, 520.0)
    geom = compute_page_curl_geometry(
        book,
        progress,
        direction=direction,
        touch_y_ratio=touch_y_ratio,
        is_dual_spread=is_dual_spread,
    )
    assert isinstance(geom, PageCurlGeometry)
    assert geom.book_rect == book
    assert geom.progress == pytest.approx(progress)
    assert geom.direction == direction
    assert geom.is_dual_spread is is_dual_spread

    # Non-empty polygons & valid clipped paths
    assert geom.back_flap_poly.count() >= 3
    assert _polygon_area(geom.back_flap_poly) > 1.0
    assert not geom.uncurled_path.isEmpty()
    assert not geom.revealed_path.isEmpty()
    assert not geom.back_flap_path.isEmpty()

    # Exact isometric 2D reflection matrix: finite entries, det == -1 < 0
    tr = geom.reflect_transform
    vals = (tr.m11(), tr.m12(), tr.m21(), tr.m22(), tr.dx(), tr.dy())
    assert all(math.isfinite(v) for v in vals)
    det = tr.determinant()
    assert det < 0.0
    assert det == pytest.approx(-1.0, abs=1e-6)

    # Reflection maps corner_origin -> corner_peeled and keeps fold endpoints fixed
    mapped_origin = tr.map(geom.corner_origin)
    assert math.hypot(
        mapped_origin.x() - geom.corner_peeled.x(),
        mapped_origin.y() - geom.corner_peeled.y(),
    ) < 1e-4
    for fp in (geom.fold_p1, geom.fold_p2):
        mapped_fp = tr.map(fp)
        assert math.hypot(mapped_fp.x() - fp.x(), mapped_fp.y() - fp.y()) < 1e-3

    # Unit normal and positive shadow widths
    n_len = math.hypot(geom.fold_normal.x(), geom.fold_normal.y())
    assert n_len == pytest.approx(1.0, abs=1e-6)
    assert geom.cast_shadow_width >= 8.0
    assert geom.flap_shadow_width >= 6.0


def test_compute_geometry_corner_biases_and_clamping() -> None:
    book = QRectF(20.0, 20.0, 800.0, 600.0)

    # Progress clamping to [0.001, 0.999] including extreme & NaN inputs
    g_lo = compute_page_curl_geometry(book, -5.0)
    g_hi = compute_page_curl_geometry(book, 9.0)
    g_nan = compute_page_curl_geometry(book, float("nan"))
    assert g_lo.progress == pytest.approx(0.001)
    assert g_hi.progress == pytest.approx(0.999)
    assert g_nan.progress == pytest.approx(0.001)
    assert g_lo.back_flap_poly.count() >= 3
    assert g_hi.back_flap_poly.count() >= 3

    # Mid-edge (0.50) produces a gentler, more vertical cylindrical roll than corner peels (0.18 / 0.82)
    g_mid = compute_page_curl_geometry(book, 0.35, direction=1, touch_y_ratio=0.50)
    g_bot = compute_page_curl_geometry(book, 0.35, direction=1, touch_y_ratio=0.82)
    g_top = compute_page_curl_geometry(book, 0.35, direction=1, touch_y_ratio=0.18)

    mid_dx = abs(g_mid.fold_p2.x() - g_mid.fold_p1.x())
    bot_dx = abs(g_bot.fold_p2.x() - g_bot.fold_p1.x())
    top_dx = abs(g_top.fold_p2.x() - g_top.fold_p1.x())
    assert bot_dx > mid_dx * 3.0
    assert top_dx > mid_dx * 3.0

    # Top corner peels downward (+y lift) from y0; bottom corner peels upward (-y lift) from y1
    assert g_top.corner_origin == QPointF(book.right(), book.top())
    assert g_top.corner_peeled.y() > book.top()
    assert g_bot.corner_origin == QPointF(book.right(), book.bottom())
    assert g_bot.corner_peeled.y() < book.bottom()

    # Extreme skinny card never detaches opposite edge or produces degenerate polygons
    skinny = QRectF(0.0, 0.0, 60.0, 900.0)
    for t in (0.01, 0.25, 0.50, 0.75, 0.99):
        gs = compute_page_curl_geometry(skinny, t, direction=-1, touch_y_ratio=0.88, is_dual_spread=False)
        assert gs.back_flap_poly.count() >= 3
        assert _polygon_area(gs.back_flap_poly) > 0.1
        assert gs.reflect_transform.determinant() == pytest.approx(-1.0, abs=1e-6)


# ---------------------------------------------------------------------------
# 3. Pixel-level verification: light paper, dark paper, slide, HiDPI & bleed-through
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("paper_bg", "paper_border", "ink_before", "ink_after", "stage_bg", "is_dark"),
    [
        ("#f5efe2", "#dfd5c3", "#1c1917", "#2b4a6f", "#eae4d7", False),
        ("#151419", "#2a2a34", "#e4e4e7", "#9ec5fe", "#0c0c0f", True),
    ],
)
def test_render_page_curl_frame_distinct_mid_curl_light_and_dark(
    paper_bg: str,
    paper_border: str,
    ink_before: str,
    ink_after: str,
    stage_bg: str,
    is_dark: bool,
) -> None:
    w, h = 640, 440
    book = QRectF(32.0, 20.0, 576.0, 400.0)
    before_pm = _make_page_pixmap(
        w, h, stage_bg=stage_bg, book_rect=book, paper_bg=paper_bg, ink_color=ink_before, stripe_phase=0
    )
    after_pm = _make_page_pixmap(
        w, h, stage_bg=stage_bg, book_rect=book, paper_bg=paper_bg, ink_color=ink_after, stripe_phase=1
    )
    pure_before = before_pm.toImage().convertToFormat(QImage.Format_ARGB32_Premultiplied)
    pure_after = after_pm.toImage().convertToFormat(QImage.Format_ARGB32_Premultiplied)

    # Endpoints & "none" style
    img_start = _render_to_image(
        w, h, before_pm, after_pm, book, progress=0.0, paper_bg=paper_bg, paper_border=paper_border, is_dark_paper=is_dark
    )
    img_end = _render_to_image(
        w, h, before_pm, after_pm, book, progress=1.0, paper_bg=paper_bg, paper_border=paper_border, is_dark_paper=is_dark
    )
    img_none = _render_to_image(
        w, h, before_pm, after_pm, book, progress=0.5, style="none", paper_bg=paper_bg, paper_border=paper_border, is_dark_paper=is_dark
    )
    assert _diff_pixel_count(img_start, pure_before) == 0
    assert _diff_pixel_count(img_end, pure_after) == 0
    assert _diff_pixel_count(img_none, pure_after) == 0

    # Mid-curl frames (0.25, 0.50, 0.75) are each strongly distinct from pure before, pure after, and each other
    frames = []
    for prog in (0.25, 0.50, 0.75):
        img = _render_to_image(
            w,
            h,
            before_pm,
            after_pm,
            book,
            progress=prog,
            direction=1,
            touch_y_ratio=0.78,
            is_dual_spread=True,
            paper_bg=paper_bg,
            paper_border=paper_border,
            is_dark_paper=is_dark,
            style="curl",
        )
        assert _diff_pixel_count(img, pure_before, rect=book) > 400
        assert _diff_pixel_count(img, pure_after, rect=book) > 400
        frames.append(img)

    assert _diff_pixel_count(frames[0], frames[1], rect=book) > 400
    assert _diff_pixel_count(frames[1], frames[2], rect=book) > 400


@pytest.mark.parametrize("direction", [1, -1])
def test_render_slide_mode_produces_distinct_mid_frames(direction: int) -> None:
    w, h = 600, 400
    book = QRectF(30.0, 20.0, 540.0, 360.0)
    before_pm = _make_page_pixmap(
        w, h, stage_bg="#e8e2d5", book_rect=book, paper_bg="#f5efe2", ink_color="#111111", stripe_phase=0
    )
    after_pm = _make_page_pixmap(
        w, h, stage_bg="#e8e2d5", book_rect=book, paper_bg="#edf4ec", ink_color="#18442a", stripe_phase=1
    )
    pure_before = before_pm.toImage().convertToFormat(QImage.Format_ARGB32_Premultiplied)
    pure_after = after_pm.toImage().convertToFormat(QImage.Format_ARGB32_Premultiplied)

    f25 = _render_to_image(w, h, before_pm, after_pm, book, progress=0.25, direction=direction, style="slide")
    f50 = _render_to_image(w, h, before_pm, after_pm, book, progress=0.50, direction=direction, style="slide")
    f75 = _render_to_image(w, h, before_pm, after_pm, book, progress=0.75, direction=direction, style="slide")

    for img in (f25, f50, f75):
        assert _diff_pixel_count(img, pure_before, rect=book) > 400
        assert _diff_pixel_count(img, pure_after, rect=book) > 400
    assert _diff_pixel_count(f25, f75, rect=book) > 400

    # Stage margin outside book_rect must NEVER bleed across the seam inside book_rect during slide
    neon_stage = "#ff00ff"
    b_neon = _make_page_pixmap(
        w, h, stage_bg=neon_stage, book_rect=book, paper_bg="#f5efe2", ink_color="#111111", stripe_phase=0
    )
    a_neon = _make_page_pixmap(
        w, h, stage_bg=neon_stage, book_rect=book, paper_bg="#f5efe2", ink_color="#18442a", stripe_phase=1
    )
    f_mid = _render_to_image(w, h, b_neon, a_neon, book, progress=0.45, direction=direction, style="slide")
    inner = book.adjusted(14.0, 14.0, -14.0, -14.0)
    for y in range(int(inner.top()), int(inner.bottom()), 6):
        for x in range(int(inner.left()), int(inner.right()), 4):
            c = f_mid.pixelColor(x, y)
            assert not (c.red() > 220 and c.green() < 40 and c.blue() > 220), f"stage margin bled at ({x}, {y})"


def test_render_reverse_ink_bleed_through_and_hidpi_pixmap() -> None:
    w, h = 520, 360
    book = QRectF(20.0, 20.0, 480.0, 320.0)

    # Blank paper vs heavily inked right half -> mirrored bleed-through must alter back-flap pixels
    blank_before = _make_page_pixmap(
        w, h, stage_bg="#ece6da", book_rect=book, paper_bg="#f5efe2", ink_color="#f5efe2", dpr=2.0
    )
    inked_before = _make_page_pixmap(
        w, h, stage_bg="#ece6da", book_rect=book, paper_bg="#f5efe2", ink_color="#000000", stripe_phase=1, dpr=2.0
    )
    after_pm = _make_page_pixmap(
        w, h, stage_bg="#ece6da", book_rect=book, paper_bg="#f5efe2", ink_color="#444444", dpr=2.0
    )

    img_blank = _render_to_image(w, h, blank_before, after_pm, book, progress=0.45, direction=1, touch_y_ratio=0.78)
    img_inked = _render_to_image(w, h, inked_before, after_pm, book, progress=0.45, direction=1, touch_y_ratio=0.78)

    geom = compute_page_curl_geometry(book, 0.45, direction=1, touch_y_ratio=0.78)
    flap_bounds = geom.back_flap_path.boundingRect()
    bleed_diffs = _diff_pixel_count(img_blank, img_inked, rect=flap_bounds, step=2, tol=2)
    assert bleed_diffs > 40


# ---------------------------------------------------------------------------
# 4. PageCurlOverlay lifecycle, drag, rapid re-trigger, reduced motion & destroy
# ---------------------------------------------------------------------------
def test_overlay_start_turn_render_frame_and_rapid_retrigger() -> None:
    host = QWidget()
    host.resize(640, 440)
    host.show()
    _flush()

    overlay = PageCurlOverlay(host)
    assert overlay.testAttribute(Qt.WA_TransparentForMouseEvents)
    assert overlay.testAttribute(Qt.WA_NoSystemBackground)
    assert overlay.styleSheet() == ""
    assert not overlay.is_active
    assert overlay.isHidden()

    book = QRectF(32.0, 20.0, 576.0, 400.0)
    before_pm = _make_page_pixmap(
        640, 440, stage_bg="#ece6da", book_rect=book, paper_bg="#f5efe2", ink_color="#1c1917", stripe_phase=0
    )
    after_pm = _make_page_pixmap(
        640, 440, stage_bg="#ece6da", book_rect=book, paper_bg="#f5efe2", ink_color="#2a4c78", stripe_phase=1
    )

    finished_hits: list[int] = []
    overlay.turn_finished.connect(lambda: finished_hits.append(1))

    # style="none" bypasses cleanly
    assert overlay.start_turn(before_pm, after_pm, book, style="none") is False
    assert not overlay.is_active
    assert overlay.style_mode == "none"
    assert overlay.isHidden()
    assert len(finished_hits) == 0

    # Normal curl turn starts, syncs geometry, renders distinct mid-curl frame
    started = overlay.start_turn(before_pm, after_pm, book, direction=1, style="curl", duration_ms=160)
    assert started is True
    assert overlay.is_active
    assert overlay.style_mode == "curl"
    assert overlay.geometry() == host.rect()
    assert not overlay.isHidden()

    frame = overlay.render_frame_image(0.4)
    assert not frame.isNull()
    assert frame.width() == 640 and frame.height() == 440
    pure_before = before_pm.toImage().convertToFormat(QImage.Format_ARGB32_Premultiplied)
    pure_after = after_pm.toImage().convertToFormat(QImage.Format_ARGB32_Premultiplied)
    assert _diff_pixel_count(frame, pure_before, rect=book) > 400
    assert _diff_pixel_count(frame, pure_after, rect=book) > 400

    # Rapid re-trigger cleanly calls finish_immediately() on turn 1 before starting turn 2
    restarted = overlay.start_turn(before_pm, after_pm, book, direction=-1, style="slide", duration_ms=110)
    assert restarted is True
    assert overlay.is_active
    assert overlay.style_mode == "slide"
    assert len(finished_hits) == 1

    # Explicit finish_immediately() completes turn 2 cleanly and hides overlay
    overlay.finish_immediately()
    assert not overlay.is_active
    assert overlay.isHidden()
    assert len(finished_hits) == 2

    # Idempotent when idle
    overlay.finish_immediately()
    assert len(finished_hits) == 2

    # Natural completion through QVariantAnimation
    assert overlay.start_turn(before_pm, after_pm, book, direction=1, style="curl", duration_ms=65) is True
    assert _wait_until(lambda: not overlay.is_active, timeout_s=1.5)
    assert overlay.isHidden()
    assert overlay.progress == pytest.approx(1.0)
    assert len(finished_hits) == 3

    host.close()
    host.deleteLater()
    _flush()


def test_overlay_interactive_drag_commit_and_revert() -> None:
    host = QWidget()
    host.resize(600, 400)
    host.show()
    _flush()

    overlay = PageCurlOverlay(host)
    book = QRectF(24.0, 16.0, 552.0, 368.0)
    before_pm = _make_page_pixmap(
        600, 400, stage_bg="#ece6da", book_rect=book, paper_bg="#f5efe2", ink_color="#1c1917", stripe_phase=0
    )
    after_pm = _make_page_pixmap(
        600, 400, stage_bg="#ece6da", book_rect=book, paper_bg="#f5efe2", ink_color="#2a4c78", stripe_phase=1
    )

    done_events: list[int] = []
    overlay.turn_finished.connect(lambda: done_events.append(1))

    # 1. Interactive drag -> commit=True
    overlay.begin_drag(before_pm, after_pm, book, direction=1, is_dual_spread=True, touch_y_ratio=0.80)
    assert overlay.is_active
    assert overlay.geometry() == host.rect()
    overlay.update_drag(0.42, touch_y_ratio=0.72)
    assert overlay.progress == pytest.approx(0.42)
    drag_img = overlay.render_frame_image()
    assert not drag_img.isNull()
    assert _diff_pixel_count(drag_img, before_pm.toImage().convertToFormat(QImage.Format_ARGB32_Premultiplied), rect=book) > 300

    overlay.end_drag(True)
    assert _wait_until(lambda: not overlay.is_active, timeout_s=1.5)
    assert overlay.isHidden()
    assert overlay.progress == pytest.approx(1.0)
    assert len(done_events) == 1

    # 2. Interactive drag -> commit=False with on_revert callback
    reverted: list[int] = []
    overlay.begin_drag(before_pm, after_pm, book, direction=1, is_dual_spread=True, touch_y_ratio=0.78)
    overlay.update_drag(0.16, touch_y_ratio=0.78)
    assert overlay.is_active
    overlay.end_drag(False, on_revert=lambda: reverted.append(1))
    assert _wait_until(lambda: not overlay.is_active, timeout_s=1.5)
    assert overlay.isHidden()
    assert overlay.progress == pytest.approx(0.0)
    assert len(reverted) == 1
    assert len(done_events) == 2

    host.close()
    host.deleteLater()
    _flush()


def test_overlay_reduced_motion_bypass_and_safe_destruction() -> None:
    host = QWidget()
    host.resize(560, 380)
    host.show()
    _flush()

    overlay = PageCurlOverlay(host)
    book = QRectF(20.0, 16.0, 520.0, 348.0)
    before_pm = _make_page_pixmap(
        560, 380, stage_bg="#ece6da", book_rect=book, paper_bg="#f5efe2", ink_color="#1c1917", stripe_phase=0
    )
    after_pm = _make_page_pixmap(
        560, 380, stage_bg="#ece6da", book_rect=book, paper_bg="#f5efe2", ink_color="#2a4c78", stripe_phase=1
    )

    # Reduced motion active: start_turn returns False immediately; end_drag(False) immediately invokes on_revert
    studio_theme._reduced_motion = True
    assert overlay.start_turn(before_pm, after_pm, book, style="curl") is False
    assert not overlay.is_active
    assert overlay.isHidden()

    reverted: list[int] = []
    overlay.begin_drag(before_pm, after_pm, book, direction=1)
    overlay.update_drag(0.15)
    overlay.end_drag(False, on_revert=lambda: reverted.append(1))
    assert reverted == [1]
    assert not overlay.is_active
    assert overlay.isHidden()

    # Also honor motion_feel == "reduced"
    studio_theme._reduced_motion = False
    studio_theme._motion_feel = "reduced"
    assert overlay.start_turn(before_pm, after_pm, book, style="curl") is False

    # Re-enable motion and destroy parent mid-animation -> must not crash or raise
    studio_theme._motion_feel = "fluid"
    assert overlay.start_turn(before_pm, after_pm, book, style="curl", duration_ms=500) is True
    assert overlay.is_active

    host.close()
    host.deleteLater()
    _flush(rounds=8)
    time.sleep(0.08)
    _flush(rounds=4)
    assert not shiboken6.isValid(overlay)
