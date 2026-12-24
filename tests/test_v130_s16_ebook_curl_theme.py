"""COZONE Studio v1.3.0 S16: Ebook 2.5D page-curl dual-theme shading, silent-except cleanup, and rapid turn smoothness."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sqlite3
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage, QKeyEvent, QPainter, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.core import ebook_store as ebook_store_mod
from cozone.core.ebook_ast import BookDocument, BookMetadata, ChapterNode
from cozone.core.ebook_store import EbookStore
from cozone.gui.studio import ebook_reflow_view as reflow_mod
from cozone.gui.studio.ebook_page_curl import (
    PageCurlShading,
    compute_page_curl_geometry,
    derive_page_curl_shading,
    render_page_curl_frame,
)
from cozone.gui.studio.ebook_reflow_view import (
    EXTRA_PAPER_PRESETS,
    PAPER_THEMES,
    EbookReflowView,
    reflow_shell_palette,
)
from cozone.gui.studio.theme import TOKENS, studio_theme
from tests.test_v014_pins import _LINK
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE
from tests.test_v091_copy_guard import hype_violations, tooltip_violations

ROOT = Path(__file__).resolve().parents[1]
STUDIO_DIR = ROOT / "cozone" / "gui" / "studio"
OWNED_FILES = (
    STUDIO_DIR / "ebook_page_curl.py",
    STUDIO_DIR / "ebook_reflow_view.py",
    STUDIO_DIR / "ebook_widgets.py",
)
HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def app(request):
    from tests.qt_helpers import qapp

    qt_app = qapp(request)
    for name in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "simsun.ttc"):
        font = Path("C:/Windows/Fonts") / name
        if font.exists():
            QFontDatabase.addApplicationFont(str(font))
    studio_theme.apply("obsidian", app=qt_app, accent="cobalt", scale=100, reduced_motion=True)
    yield qt_app
    studio_theme.apply("obsidian", app=qt_app, accent="cobalt", scale=100, reduced_motion=True)


def _settle(rounds: int = 6) -> None:
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def _wait_until(predicate, *, timeout_s: float = 2.5) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _settle(2)
        if predicate():
            return True
        time.sleep(0.01)
    _settle(4)
    return bool(predicate())


def _rel_lum(col: QColor) -> float:
    def _lin(ch: int) -> float:
        s = ch / 255.0
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(col.red()) + 0.7152 * _lin(col.green()) + 0.0722 * _lin(col.blue())


def _close_color(a: QColor, b: QColor, tol: int = 10) -> bool:
    return (
        abs(a.red() - b.red()) <= tol
        and abs(a.green() - b.green()) <= tol
        and abs(a.blue() - b.blue()) <= tol
    )


def _make_sample_book(book_id: str = "v130_s16_sample") -> BookDocument:
    ch1 = "\n\n".join(
        f"【观测卷一·第{i:03d}节】星舰沿着猎户座旋臂缓步航行，记录脉冲灯塔周期、纸面光学层次与无接缝翻页过渡数据。"
        for i in range(1, 140)
    )
    ch2 = "\n\n".join(
        f"【归航卷二·第{i:03d}节】暖砂纸面与深邃暗夜各自呈现克制的卷页高光与柔和投影，确保长时阅读自然舒适。"
        for i in range(1, 100)
    )
    return BookDocument(
        metadata=BookMetadata(title="星海光学排版集", authors=("沈栖",), book_id=book_id),
        chapters=[
            ChapterNode(index=0, title="第一章 猎户座旋臂观测记", content_text=ch1),
            ChapterNode(index=1, title="第二章 暖砂与暗夜书页", content_text=ch2),
        ],
    )


def _send_wheel(
    widget,
    delta_y: int,
    *,
    phase: Qt.ScrollPhase = Qt.ScrollPhase.NoScrollPhase,
) -> None:
    pt = QPointF(widget.width() * 0.5, widget.height() * 0.5)
    gpt = QPointF(widget.mapToGlobal(pt.toPoint()))
    ev = QWheelEvent(
        pt,
        gpt,
        QPoint(0, 0),
        QPoint(0, int(delta_y)),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        phase,
        False,
    )
    QCoreApplication.sendEvent(widget, ev)


def _diff_pixels(a: QImage, b: QImage, *, rect: QRectF | None = None, step: int = 2, tol: int = 4) -> int:
    assert a.size() == b.size()
    x0 = 0 if rect is None else max(0, int(rect.left()))
    y0 = 0 if rect is None else max(0, int(rect.top()))
    x1 = a.width() if rect is None else min(a.width(), int(rect.right()))
    y1 = a.height() if rect is None else min(a.height(), int(rect.bottom()))
    count = 0
    for y in range(y0, y1, step):
        for x in range(x0, x1, step):
            pa = a.pixelColor(x, y)
            pb = b.pixelColor(x, y)
            if (
                abs(pa.red() - pb.red()) > tol
                or abs(pa.green() - pb.green()) > tol
                or abs(pa.blue() - pb.blue()) > tol
            ):
                count += 1
    return count


# ===========================================================================
# 1. Zero Hex Literals, Zero Bare except Exception: pass, Shiboken Guards & Hygiene
# ===========================================================================


def test_s16_zero_hex_literals_zero_silent_excepts_and_copy_hygiene() -> None:
    for path in OWNED_FILES:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has UTF-8 BOM"
        assert b"\r\n" not in raw, f"{path.name} has CRLF"
        text = raw.decode("utf-8")
        assert HEX_LITERAL_RE.findall(text) == [], f"{path.name} still contains hex literals"
        assert FORBIDDEN_DISCLOSURE_RE.findall(text) == [], f"{path.name} has forbidden disclosure token"

        tree = ast.parse(text, filename=path.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                tname = ast.unparse(node.type) if node.type is not None else "BARE"
                is_pass = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
                assert not (tname in ("Exception", "BARE") and is_pass), (
                    f"{path.name}:{node.lineno} has bare except Exception: pass"
                )
                assert tname not in ("Exception", "BARE"), (
                    f"{path.name}:{node.lineno} has broad except {tname}"
                )

        assert tooltip_violations(f"studio/{path.name}", tree) == []
        assert hype_violations(f"studio/{path.name}", tree) == []

    # Verify shiboken6.isValid guards are present in ebook_reflow_view.py and ebook_page_curl.py
    reflow_src = (STUDIO_DIR / "ebook_reflow_view.py").read_text(encoding="utf-8")
    curl_src = (STUDIO_DIR / "ebook_page_curl.py").read_text(encoding="utf-8")
    assert "shiboken6.isValid" in reflow_src
    assert "_shiboken6.isValid" in curl_src

    # Self-guard this test file for route pins, disclosure hygiene, and privacy_gate (0 hits)
    test_path = Path(__file__)
    test_src = test_path.read_text(encoding="utf-8")
    assert _LINK.findall(test_src) == []
    assert FORBIDDEN_DISCLOSURE_RE.findall(test_src) == []

    from tools import privacy_gate

    needles = privacy_gate.words()
    if needles:
        for p in (*OWNED_FILES, test_path):
            assert not privacy_gate.hit(p.name.encode("utf-8") + b"\n" + p.read_bytes(), needles), (
                f"privacy_gate hit in {p}"
            )


# ===========================================================================
# 2. Dynamic Dual-Theme 2.5D Curl Shading (Obsidian Dark & Alabaster Soft Sand)
# ===========================================================================


def test_s16_derive_page_curl_shading_follows_obsidian_and_soft_sand_dynamically(app) -> None:
    prev = studio_theme.preference
    try:
        # 1. Obsidian Dark default resolution
        studio_theme.apply("obsidian", app=app, accent="cobalt", reduced_motion=True)
        dark_sh = derive_page_curl_shading()
        assert isinstance(dark_sh, PageCurlShading)
        assert dark_sh.is_dark_paper is True
        assert dark_sh.paper_bg == QColor(TOKENS["obsidian"]["card"])
        assert dark_sh.paper_border == QColor(TOKENS["obsidian"]["border"])
        # Backside lifts subtly above dark paper without turning washed-out or warm-brown
        assert _rel_lum(dark_sh.backside_color) > _rel_lum(dark_sh.paper_bg)
        assert _rel_lum(dark_sh.backside_color) < 0.08
        assert dark_sh.backside_color.blue() >= dark_sh.backside_color.red()
        # Highlight is cool pearl (below stark pure white) and shadow is deep obsidian
        assert max(dark_sh.shadow_color.red(), dark_sh.shadow_color.green(), dark_sh.shadow_color.blue()) <= 16
        assert max(dark_sh.highlight_color.red(), dark_sh.highlight_color.green(), dark_sh.highlight_color.blue()) < 220

        # 2. Alabaster Soft Sand (#E4E1DB stage / #F1EEE9 paper) default resolution
        studio_theme.apply("alabaster", app=app, accent="cobalt", reduced_motion=True)
        sand_sh = derive_page_curl_shading()
        assert sand_sh.is_dark_paper is False
        assert sand_sh.paper_bg == QColor(TOKENS["alabaster"]["card"])
        assert sand_sh.paper_bg.name().lower() == TOKENS["alabaster"]["card"].lower()
        assert sand_sh.paper_border == QColor(TOKENS["alabaster"]["border"])

        # Backside sits smoothly between Soft Sand stage (#E4E1DB) and paper (#F1EEE9)
        stage_lum = _rel_lum(QColor(TOKENS["alabaster"]["bg"]))
        paper_lum = _rel_lum(sand_sh.paper_bg)
        back_lum = _rel_lum(sand_sh.backside_color)
        assert stage_lum - 0.02 <= back_lum < paper_lum
        # Zero pure-white glare on highlight or backside
        assert max(sand_sh.highlight_color.red(), sand_sh.highlight_color.green(), sand_sh.highlight_color.blue()) <= 250
        assert sand_sh.highlight_color.name().lower() != QColor(255, 255, 255).name().lower()
        # Soft Sand shadows are gentler than obsidian Dark shadows
        assert sand_sh.cast_shadow_alpha < dark_sh.cast_shadow_alpha
        assert sand_sh.drop_shadow_alpha < dark_sh.drop_shadow_alpha
        assert sand_sh.slide_shadow_alpha < dark_sh.slide_shadow_alpha

        # 3. Custom locked paper presets keep their own hue temperature
        eye = EXTRA_PAPER_PRESETS["eye_green"]
        eye_sh = derive_page_curl_shading(eye["bg"], eye["border"], is_dark_paper=False)
        assert eye_sh.backside_color.green() > eye_sh.backside_color.red()
        assert eye_sh.backside_color.green() > eye_sh.backside_color.blue()

        # 4. Locked dark paper while shell is alabaster stays dark
        obs_paper = PAPER_THEMES["obsidian"]
        locked_dark = derive_page_curl_shading(obs_paper["bg"], obs_paper["border"], is_dark_paper=True)
        assert locked_dark.is_dark_paper is True
        assert _rel_lum(locked_dark.backside_color) < 0.08
    finally:
        studio_theme.apply(prev or "obsidian", app=app, accent="cobalt", reduced_motion=True)


def test_s16_dual_theme_curl_frames_blend_seamlessly_without_glare_or_stage_bleed(app, tmp_path: Path) -> None:
    prev = studio_theme.preference
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel

    store = EbookStore(base_dir=tmp_path / "curl_blend_db")
    doc = _make_sample_book("v130_s16_blend")
    view = EbookReflowView()
    view.resize(1260, 830)
    view.show()

    try:
        view.open_document(doc, book_id="v130_s16_blend", store=store)
        view.set_reading_mode("dual")
        view.set_page_turn_style("curl")
        _settle()

        for theme_name in ("obsidian", "alabaster"):
            studio_theme.apply(theme_name, app=app, accent="cobalt", scale=100, reduced_motion=False)
            studio_theme._reduced_motion = False
            studio_theme._motion_feel = "fluid"
            view.go_to_chapter(0, target_page=0)
            _settle()

            assert view.paper_theme == theme_name
            before_pm, book_rect, is_dual = view._capture_stage_snapshot()
            assert is_dual is True
            assert view.next_page(animate=False) is True
            _settle()
            after_pm, _, _ = view._capture_stage_snapshot()

            spec = PAPER_THEMES[theme_name]
            is_dark = theme_name == "obsidian"

            # Render deterministic mid-curl frame at progress=0.44
            w, h = view.stage_stack.width(), view.stage_stack.height()
            mid_img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
            mid_img.fill(Qt.GlobalColor.transparent)
            painter = QPainter(mid_img)
            try:
                render_page_curl_frame(
                    painter,
                    QRectF(0.0, 0.0, float(w), float(h)),
                    before_pm,
                    after_pm,
                    book_rect,
                    progress=0.44,
                    direction=1,
                    touch_y_ratio=0.78,
                    is_dual_spread=True,
                    paper_bg=spec["bg"],
                    paper_border=spec["border"],
                    is_dark_paper=is_dark,
                    style="curl",
                )
            finally:
                painter.end()

            before_img = before_pm.toImage().convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
            after_img = after_pm.toImage().convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
            assert _diff_pixels(mid_img, before_img, rect=book_rect) > 500
            assert _diff_pixels(mid_img, after_img, rect=book_rect) > 500

            # Outside book_rect: stage pixels must match exact theme bg with zero seam or bleed
            stage_bg_expected = QColor(TOKENS[theme_name]["bg"])
            assert _close_color(mid_img.pixelColor(4, 4), stage_bg_expected, tol=4), (
                f"[{theme_name}] outer stage pixel {mid_img.pixelColor(4, 4).name()} != {stage_bg_expected.name()}"
            )

            # Inspect pixels strictly inside the curled back-flap polygon
            geom = compute_page_curl_geometry(book_rect, 0.44, direction=1, touch_y_ratio=0.78, is_dual_spread=True)
            flap_rect = geom.back_flap_path.boundingRect()
            flap_lums: list[float] = []
            pure_white_hits = 0
            for yy in range(max(0, int(flap_rect.top()) + 4), min(h, int(flap_rect.bottom()) - 4), 4):
                for xx in range(max(0, int(flap_rect.left()) + 4), min(w, int(flap_rect.right()) - 4), 4):
                    if geom.back_flap_path.contains(QPointF(float(xx), float(yy))):
                        c = mid_img.pixelColor(xx, yy)
                        flap_lums.append(_rel_lum(c))
                        if c.red() >= 253 and c.green() >= 253 and c.blue() >= 253:
                            pure_white_hits += 1
            assert len(flap_lums) > 50
            mean_lum = sum(flap_lums) / len(flap_lums)
            if is_dark:
                assert mean_lum < 0.12, f"obsidian curl flap too bright: mean_lum={mean_lum:.3f}"
                assert pure_white_hits == 0
            else:
                assert 0.50 <= mean_lum <= 0.92, f"alabaster Soft Sand curl flap out of band: mean_lum={mean_lum:.3f}"
                assert pure_white_hits == 0, f"Soft Sand curl flap had {pure_white_hits} pure-white glare pixels"
    finally:
        studio_theme._reduced_motion = prev_reduced
        studio_theme._motion_feel = prev_feel
        studio_theme.apply(prev or "obsidian", app=app, accent="cobalt", scale=100, reduced_motion=True)
        view.close_book()
        view.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()


# ===========================================================================
# 3. Rapid Wheel & Arrow-Key Interruption Without Jitter or Skipped Pages
# ===========================================================================


@pytest.mark.parametrize("mode", ["dual", "single"])
def test_s16_rapid_wheel_and_arrow_keys_interrupt_curl_smoothly_without_skip(
    app, tmp_path: Path, mode: str
) -> None:
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel
    studio_theme._reduced_motion = False
    studio_theme._motion_feel = "fluid"

    store = EbookStore(base_dir=tmp_path / f"rapid_{mode}_db")
    doc = _make_sample_book(f"v130_s16_rapid_{mode}")
    view = EbookReflowView()
    view.resize(1260, 830)
    view.show()

    try:
        view.open_document(doc, book_id=f"v130_s16_rapid_{mode}", store=store)
        view.set_reading_mode(mode)
        view.set_page_turn_style("curl")
        _settle()

        step = 2 if mode == "dual" else 1
        assert view.total_pages >= step * 6
        assert view.current_page_index == 0

        finished_events: list[int] = []
        view.page_curl_overlay.turn_finished.connect(lambda: finished_events.append(1))
        wheel_target = view.spread_canvas if mode == "dual" else view.single_browser.viewport()
        key_target = view.spread_canvas if mode == "dual" else view.single_browser

        # 3a. Rapid discrete wheel burst (4 ticks while curl #1 is in flight) -> exact 4 steps, zero skipped pages
        for i in range(4):
            _send_wheel(wheel_target, -120)
            assert view.current_page_index == (i + 1) * step
            assert view.page_curl_overlay.is_active is True
            assert len(finished_events) == i  # Each new tick cleanly finished the prior in-flight curl

        assert _wait_until(lambda: not view.page_curl_overlay.is_active, timeout_s=2.0)
        assert view.page_curl_overlay.isHidden() is True
        assert view.page_curl_overlay.progress == pytest.approx(1.0)
        assert len(finished_events) == 4
        assert view.current_page_index == 4 * step

        # 3b. Rapid discrete arrow-key backward burst (4 taps while in flight) -> returns cleanly to page 0
        for i in range(4):
            QTest.keyClick(key_target, Qt.Key.Key_Left)
            assert view.current_page_index == (3 - i) * step
        assert _wait_until(lambda: not view.page_curl_overlay.is_active, timeout_s=2.0)
        assert view.current_page_index == 0
        assert view.page_curl_overlay.isHidden() is True
        assert len(finished_events) == 8

        # 3c. Held auto-repeat arrow key interrupts an active curl directly to final state with zero jitter
        QTest.keyClick(key_target, Qt.Key.Key_Right)
        assert view.current_page_index == step
        assert view.page_curl_overlay.is_active is True

        for r in range(3):
            rep_ev = QKeyEvent(
                QEvent.Type.KeyPress,
                Qt.Key.Key_Right,
                Qt.KeyboardModifier.NoModifier,
                "",
                True,
                1,
            )
            QCoreApplication.sendEvent(key_target, rep_ev)
            assert view.current_page_index == (2 + r) * step
            assert view.page_curl_overlay.is_active is False
            assert view.page_curl_overlay.isHidden() is True

        # 3d. High-resolution trackpad micro-wheel events (3 x -40 = -120) accumulate to exactly 1 turn (no skip!)
        start_pg = view.current_page_index
        _send_wheel(wheel_target, -40, phase=Qt.ScrollPhase.ScrollBegin)
        assert view.current_page_index == start_pg
        _send_wheel(wheel_target, -40, phase=Qt.ScrollPhase.ScrollUpdate)
        assert view.current_page_index == start_pg
        _send_wheel(wheel_target, -40, phase=Qt.ScrollPhase.ScrollUpdate)
        assert view.current_page_index == start_pg + step
        _send_wheel(wheel_target, 0, phase=Qt.ScrollPhase.ScrollEnd)
        assert _wait_until(lambda: not view.page_curl_overlay.is_active, timeout_s=2.0)
    finally:
        studio_theme._reduced_motion = prev_reduced
        studio_theme._motion_feel = prev_feel
        view.close_book()
        view.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()


def test_s16_narrow_store_error_handling_and_destroy_mid_curl_safety(app, tmp_path: Path) -> None:
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel
    studio_theme._reduced_motion = False
    studio_theme._motion_feel = "fluid"

    class _FailingStore:
        def get_pref(self, *_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        def set_pref(self, *_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        def get_progress(self, *_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        def save_progress(self, *_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        def get_book(self, *_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        def list_books(self, *_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        def list_bookmarks(self, *_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        def list_annotations(self, *_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        def add_annotation(self, *_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        def cached_chapter_indices(self, *_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

        def list_chapters(self, *_a, **_kw):
            raise sqlite3.OperationalError("database is locked")

    doc = _make_sample_book("v130_s16_failstore")
    view = EbookReflowView()
    view.resize(1260, 830)
    view.show()

    try:
        # All store SQLite errors are caught cleanly by narrow _STORE_ERRORS without crashing UI
        view.open_document(doc, book_id="v130_s16_failstore", store=_FailingStore())
        _settle()
        view.set_font_size(19)
        view.set_paper_theme("alabaster")
        view.set_page_turn_style("curl")
        view.flush_progress()
        assert view.next_page() is True
        assert view.page_curl_overlay.is_active is True

        # Destroy view mid-curl animation -> shiboken6.isValid guards prevent any RuntimeError
        ov_ref = view.page_curl_overlay
        view.close()
        view.deleteLater()
        _settle(10)
        time.sleep(0.06)
        _settle(6)
        assert not shiboken6.isValid(view)
        assert not shiboken6.isValid(ov_ref)
    finally:
        studio_theme._reduced_motion = prev_reduced
        studio_theme._motion_feel = prev_feel


# ===========================================================================
# 4. Offscreen 1260x830 Screenshots (Obsidian Dark & Alabaster Soft Sand Mid-Curl)
# ===========================================================================


def test_s16_capture_1260x830_dual_theme_curl_screenshots(app, tmp_path: Path) -> None:
    prev = studio_theme.preference
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel

    shot_dir_raw = os.environ.get("S16_SHOTS", "").strip()
    shot_dir = Path(shot_dir_raw) if shot_dir_raw else (tmp_path / "s16_shots")
    shot_dir.mkdir(parents=True, exist_ok=True)

    store = EbookStore(base_dir=tmp_path / "shots_db")
    doc = _make_sample_book("v130_s16_shots")
    view = EbookReflowView()
    view.resize(1260, 830)
    view.show()

    try:
        view.open_document(doc, book_id="v130_s16_shots", store=store)
        view.set_reading_mode("dual")
        view.set_page_turn_style("curl")
        _settle()

        for theme_name in ("obsidian", "alabaster"):
            studio_theme.apply(theme_name, app=app, accent="cobalt", scale=100, reduced_motion=False)
            studio_theme._reduced_motion = False
            studio_theme._motion_feel = "fluid"
            view.set_paper_follow_theme(True)
            view.go_to_chapter(0, target_page=0)
            _settle()

            # Grab clean resting spread screenshot at 1260x830
            rest_pm = view.grab()
            assert not rest_pm.isNull() and rest_pm.width() == 1260 and rest_pm.height() == 830
            rest_path = shot_dir / f"C16_reflow_{theme_name}_rest.png"
            assert rest_pm.save(str(rest_path), "PNG") is True
            assert rest_path.stat().st_size > 12_000

            # Trigger an active interactive 2.5D page-curl mid-turn frame (progress=0.42) & capture 1260x830
            before_pm, book_rect, is_dual = view._capture_stage_snapshot()
            assert view.next_page(animate=False) is True
            _settle()
            after_pm, _, _ = view._capture_stage_snapshot()

            spec = PAPER_THEMES[theme_name]
            view._sync_page_curl_overlay_geometry()
            view.page_curl_overlay.begin_drag(
                before_pm,
                after_pm,
                book_rect,
                direction=1,
                is_dual_spread=is_dual,
                touch_y_ratio=0.78,
                paper_bg=spec["bg"],
                paper_border=spec["border"],
                is_dark_paper=(theme_name == "obsidian"),
            )
            view.page_curl_overlay.update_drag(0.42, touch_y_ratio=0.78)
            _settle()

            curl_pm = view.grab()
            assert not curl_pm.isNull() and curl_pm.width() == 1260 and curl_pm.height() == 830
            curl_path = shot_dir / f"C16_reflow_{theme_name}_curl.png"
            assert curl_pm.save(str(curl_path), "PNG") is True
            assert curl_path.stat().st_size > 12_000

            # Active mid-curl capture must differ significantly from resting frame inside stage
            assert _diff_pixels(
                curl_pm.toImage().convertToFormat(QImage.Format.Format_ARGB32_Premultiplied),
                rest_pm.toImage().convertToFormat(QImage.Format.Format_ARGB32_Premultiplied),
            ) > 800

            # Shell WCAG >= 4.5:1 check on active palette
            pal = reflow_shell_palette(theme_name, studio_theme.accent_key)
            assert reflow_mod.contrast_ratio(pal["chrome_text"], pal["chrome_bg"]) >= 4.5
            assert reflow_mod.contrast_ratio(pal["drawer_text"], pal["drawer_bg"]) >= 4.5

            view.page_curl_overlay.finish_immediately()
            _settle()
    finally:
        studio_theme._reduced_motion = prev_reduced
        studio_theme._motion_feel = prev_feel
        studio_theme.apply(prev or "obsidian", app=app, accent="cobalt", scale=100, reduced_motion=True)
        view.close_book()
        view.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()
