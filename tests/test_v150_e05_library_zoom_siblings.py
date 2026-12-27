"""v1.5.0 E05 tests: LibraryPage click-to-jump zoom slider, sibling episode collector & local file: progress store."""
from __future__ import annotations

import ast
import json
import math
import os
from pathlib import Path
import re
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QFontMetricsF, QImage, QKeyEvent, QMouseEvent, QTextLayout, QWheelEvent
from PySide6.QtWidgets import QApplication, QSlider

from cozone.core import settings as _settings
from cozone.core.library import Library
from cozone.gui.studio.library_model import contrast_ratio
from cozone.gui.studio.page_library import (
    LIBRARY_PLAYBACK_FILENAME,
    LibraryPage,
    LibraryPlaybackStore,
    _PLAYBACK_STORES,
    _PLAYBACK_STORES_LOCK,
    _FallbackClickJumpSlider,
    collect_sibling_video_episodes,
    find_next_episode_in_folder,
    record_library_file_progress,
)
from cozone.gui.studio.theme import STUDIO_THEMES, ensure_wcag_contrast, studio_theme
from tests import qt_helpers


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, rounds: int = 6) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(rounds):
        app.processEvents()


def _make_png(path: Path, color: str = "#3a70b2", size: tuple[int, int] = (160, 120)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = QImage(size[0], size[1], QImage.Format_RGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "PNG")
    return path


def _make_dummy_video(path: Path, payload: bytes = b"\x00\x00\x00\x18ftypmp42") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


class _FakeSettings:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = str(out_dir)

    def bt_skip_dirs(self) -> tuple[str, ...]:
        return ()


class _FakeHost(QObject):
    library_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, lib: Library | None, out_dir: Path):
        super().__init__()
        self.library = lib
        self._lib_problem = ""
        self.s = _FakeSettings(out_dir)
        self.sched = None
        self.toasts: list[str] = []
        self.toast_requested.connect(self.toasts.append)


def _send_mouse(widget, ev_type: QEvent.Type, pt: QPointF, button: Qt.MouseButton, buttons: Qt.MouseButtons) -> None:
    ev = QMouseEvent(ev_type, pt, widget.mapToGlobal(pt), button, buttons, Qt.NoModifier)
    QApplication.sendEvent(widget, ev)


def _send_wheel(widget, delta_y: int) -> None:
    pos = QPointF(widget.width() / 2.0, widget.height() / 2.0)
    ev = QWheelEvent(
        pos,
        widget.mapToGlobal(pos),
        QPoint(0, 0),
        QPoint(0, delta_y),
        Qt.NoButton,
        Qt.NoModifier,
        Qt.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(widget, ev)


# ---------------------------------------------------------------------------
# 1. LibraryPage Top-Bar Zoom Slider: Click-to-Jump, Drag, Wheel & Keys
# ---------------------------------------------------------------------------

def test_library_page_tile_slider_click_to_jump_drag_wheel_and_keys(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app")
    dl = tmp_path / "downloads"
    dl.mkdir(parents=True, exist_ok=True)
    lib = Library(tmp_path / "app" / "library.db")
    host = _FakeHost(lib, dl)
    page = LibraryPage(host)
    try:
        page.resize(1260, 830)
        page.show()
        _flush(qapp)

        # Verify every horizontal QSlider in LibraryPage supports click-to-jump
        horiz_sliders = [
            s for s in page.findChildren(QSlider)
            if s.orientation() == Qt.Horizontal
        ]
        assert page.tile_slider in horiz_sliders

        slider = page.tile_slider
        assert slider.minimum() == 150
        assert slider.maximum() == 260
        assert slider.singleStep() >= 1
        span = slider.maximum() - slider.minimum()

        # Start at minimum (150); clicking at 70% MUST jump directly to ~70% (NOT 150+pageStep=160!)
        slider.setValue(slider.minimum())
        _flush(qapp, 2)

        pressed_cnt = [0]
        released_cnt = [0]
        moved_vals: list[int] = []
        changed_vals: list[int] = []
        slider.sliderPressed.connect(lambda: pressed_cnt.__setitem__(0, pressed_cnt[0] + 1))
        slider.sliderReleased.connect(lambda: released_cnt.__setitem__(0, released_cnt[0] + 1))
        slider.sliderMoved.connect(moved_vals.append)
        slider.valueChanged.connect(changed_vals.append)

        pt70 = QPointF(slider.width() * 0.70, slider.height() / 2.0)
        _send_mouse(slider, QEvent.Type.MouseButtonPress, pt70, Qt.LeftButton, Qt.LeftButton)
        _flush(qapp, 2)

        expected_70 = slider.minimum() + int(round(span * 0.70))
        assert abs(slider.value() - expected_70) <= int(round(span * 0.12)), (
            f"Expected click-to-jump near ~70% ({expected_70}), got {slider.value()} (old pageStep drift?)"
        )
        assert slider.value() > slider.minimum() + slider.pageStep() + 25
        assert page.delegate._tile_w == slider.value()
        assert slider.isSliderDown() is True
        assert pressed_cnt[0] == 1
        assert moved_vals and moved_vals[-1] == slider.value()

        # Live drag to 25% -> tracks smoothly
        pt25 = QPointF(slider.width() * 0.25, slider.height() / 2.0)
        _send_mouse(slider, QEvent.Type.MouseMove, pt25, Qt.NoButton, Qt.LeftButton)
        _flush(qapp, 2)
        expected_25 = slider.minimum() + int(round(span * 0.25))
        assert abs(slider.value() - expected_25) <= int(round(span * 0.12))
        assert page.delegate._tile_w == slider.value()

        # Release emits sliderReleased & clears sliderDown
        _send_mouse(slider, QEvent.Type.MouseButtonRelease, pt25, Qt.LeftButton, Qt.NoButton)
        _flush(qapp, 2)
        assert slider.isSliderDown() is False
        assert released_cnt[0] == 1

        # Extremes: 0% -> minimum, 100% -> maximum
        _send_mouse(slider, QEvent.Type.MouseButtonPress, QPointF(0.0, slider.height() / 2.0), Qt.LeftButton, Qt.LeftButton)
        _send_mouse(slider, QEvent.Type.MouseButtonRelease, QPointF(0.0, slider.height() / 2.0), Qt.LeftButton, Qt.NoButton)
        assert slider.value() == slider.minimum()

        _send_mouse(slider, QEvent.Type.MouseButtonPress, QPointF(float(slider.width()), slider.height() / 2.0), Qt.LeftButton, Qt.LeftButton)
        _send_mouse(slider, QEvent.Type.MouseButtonRelease, QPointF(float(slider.width()), slider.height() / 2.0), Qt.LeftButton, Qt.NoButton)
        assert slider.value() == slider.maximum()

        # Right-click must NOT jump
        slider.setValue(180)
        _send_mouse(slider, QEvent.Type.MouseButtonPress, pt70, Qt.RightButton, Qt.RightButton)
        _send_mouse(slider, QEvent.Type.MouseButtonRelease, pt70, Qt.RightButton, Qt.NoButton)
        assert slider.value() == 180

        # Mouse wheel fine-step respects singleStep() & updates delegate tile width
        step = slider.singleStep()
        _send_wheel(slider, 120)
        assert slider.value() == 180 + step
        assert page.delegate._tile_w == 180 + step

        _send_wheel(slider, -240)
        assert slider.value() == 180 - step
        assert page.delegate._tile_w == 180 - step

        # Wheel clamping at range bounds
        slider.setValue(slider.maximum())
        _send_wheel(slider, 120)
        assert slider.value() == slider.maximum()
        slider.setValue(slider.minimum())
        _send_wheel(slider, -120)
        assert slider.value() == slider.minimum()

        # Keyboard Home/End/Right/Left preserved
        slider.setValue(180)
        QApplication.sendEvent(slider, QKeyEvent(QEvent.Type.KeyPress, Qt.Key_Right, Qt.NoModifier))
        assert slider.value() == 180 + step
        QApplication.sendEvent(slider, QKeyEvent(QEvent.Type.KeyPress, Qt.Key_End, Qt.NoModifier))
        assert slider.value() == slider.maximum()
        QApplication.sendEvent(slider, QKeyEvent(QEvent.Type.KeyPress, Qt.Key_Home, Qt.NoModifier))
        assert slider.value() == slider.minimum()
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        lib.close_all()
        _flush(qapp)


def test_fallback_click_jump_slider_precision_and_inverted_controls(qapp: QApplication) -> None:
    slider = _FallbackClickJumpSlider(Qt.Horizontal, wheel_step=4)
    slider.setRange(0, 1000)
    slider.resize(240, 24)
    slider.show()
    _flush(qapp, 2)
    try:
        # Wide slider click at 70% lands within ±3%
        pt70 = QPointF(slider.width() * 0.70, slider.height() / 2.0)
        _send_mouse(slider, QEvent.Type.MouseButtonPress, pt70, Qt.LeftButton, Qt.LeftButton)
        _send_mouse(slider, QEvent.Type.MouseButtonRelease, pt70, Qt.LeftButton, Qt.NoButton)
        assert 670 <= slider.value() <= 730

        # Custom wheel_step=4
        before = slider.value()
        _send_wheel(slider, 120)
        assert slider.value() == before + 4

        # Inverted controls reverses wheel direction
        slider.setInvertedControls(True)
        _send_wheel(slider, 120)
        assert slider.value() == before
    finally:
        slider.close()
        slider.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 2. Natural-Sort Sibling Video Discovery Helper
# ---------------------------------------------------------------------------

def test_collect_sibling_video_episodes_natural_numeric_and_ep_sort(tmp_path: Path) -> None:
    # 1..12 numeric filenames + non-video clutter + decoy directory named .mp4
    num_dir = tmp_path / "series_num"
    for n in (10, 2, 1, 12, 3, 11, 4):
        _make_dummy_video(num_dir / f"{n}.mp4")
    (num_dir / "cover.png").write_bytes(b"png")
    (num_dir / "1.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
    (num_dir / "notes.json").write_text("{}", encoding="utf-8")
    (num_dir / "decoy_folder.mp4").mkdir()

    episodes, active_idx = collect_sibling_video_episodes(num_dir / "10.mp4")
    labels = [lbl for lbl, _p in episodes]
    names = [p.name for _lbl, p in episodes]
    assert names == ["1.mp4", "2.mp4", "3.mp4", "4.mp4", "10.mp4", "11.mp4", "12.mp4"]
    assert labels == ["1", "2", "3", "4", "10", "11", "12"]
    assert active_idx == 4
    assert episodes[active_idx][1] == (num_dir / "10.mp4").resolve()

    # EP01..EP12 mixed case & extensions + duplicate stem disambiguation
    ep_dir = tmp_path / "anime_ep"
    for fname in ("EP12.mp4", "EP02.mkv", "ep1.mp4", "EP10.webm", "EP03.mov", "EP02.mp4", "thumb.jpg", "ost.flac"):
        _make_dummy_video(ep_dir / fname) if fname.endswith((".mp4", ".mkv", ".webm", ".mov")) else (
            (ep_dir / fname).write_bytes(b"x")
        )

    ep_list, idx = collect_sibling_video_episodes(ep_dir / "EP10.webm")
    assert [p.name for _lbl, p in ep_list] == [
        "ep1.mp4",
        "EP02.mkv",
        "EP02.mp4",
        "EP03.mov",
        "EP10.webm",
        "EP12.mp4",
    ]
    # Duplicate stem EP02 disambiguates using full filename; unique stems stay clean
    assert [lbl for lbl, _p in ep_list] == ["ep1", "EP02.mkv", "EP02.mp4", "EP03", "EP10", "EP12"]
    assert idx == 4

    # find_next_episode_in_folder uses the exact same natural order
    assert Path(find_next_episode_in_folder(str(ep_dir / "EP03.mov")) or "").name == "EP10.webm"
    assert Path(find_next_episode_in_folder(str(ep_dir / "EP10.webm")) or "").name == "EP12.mp4"
    assert find_next_episode_in_folder(str(ep_dir / "EP12.mp4")) is None


def test_collect_sibling_video_episodes_inputs_uri_item_dict_and_explicit_siblings(tmp_path: Path) -> None:
    cjk_dir = tmp_path / "剧集 合集"
    p1 = _make_dummy_video(cjk_dir / "第1集 开篇.mp4")
    p2 = _make_dummy_video(cjk_dir / "第2集 展开.mp4")
    p10 = _make_dummy_video(cjk_dir / "第10集 尾声.mp4")
    cover = _make_png(cjk_dir / "cover.png")

    # 1) file: URI with percent-encoded spaces & Chinese characters
    uri_p2 = p2.resolve().as_uri()
    eps, active_idx = collect_sibling_video_episodes(uri_p2)
    assert [p.name for _, p in eps] == [p1.name, p2.name, p10.name]
    assert active_idx == 1

    # 2) QUrl.fromLocalFile
    eps_q, idx_q = collect_sibling_video_episodes(QUrl.fromLocalFile(str(p10)))
    assert len(eps_q) == 3 and idx_q == 2

    # 3) Library item mapping with first_video
    item_row = {"id": 42, "first_file": str(cover), "first_video": str(p2), "folder": str(cjk_dir)}
    eps_item, idx_item = collect_sibling_video_episodes(item_row)
    assert len(eps_item) == 3 and idx_item == 1

    # 4) Library item mapping with only cover in first_file & folder -> defaults active_index to 0
    item_cover_only = {"id": 43, "first_file": str(cover), "folder": str(cjk_dir)}
    eps_cov, idx_cov = collect_sibling_video_episodes(item_cover_only)
    assert len(eps_cov) == 3 and idx_cov == 0

    # 5) Directory path directly -> active_index == 0
    eps_dir, idx_dir = collect_sibling_video_episodes(cjk_dir)
    assert len(eps_dir) == 3 and idx_dir == 0

    # 6) Explicit sibling_paths (mixed dicts & Paths + non-video filtered out + deduplicated)
    explicit = [
        {"path": str(p10)},
        {"path": str(cover)},
        p1,
        str(p10),  # duplicate
        {"path": str(cjk_dir / "deleted_ep99.mp4")},  # missing file skipped when real files exist
    ]
    eps_exp, idx_exp = collect_sibling_video_episodes(p2, sibling_paths=explicit)
    assert [p.name for _, p in eps_exp] == [p1.name, p2.name, p10.name]
    assert idx_exp == 1

    # 7) Empty / remote URL / missing folder return ([], -1)
    assert collect_sibling_video_episodes(None) == ([], -1)
    assert collect_sibling_video_episodes("") == ([], -1)
    assert collect_sibling_video_episodes("https://example.com/stream.m3u8") == ([], -1)
    assert collect_sibling_video_episodes(tmp_path / "nope" / "missing.mp4") == ([], -1)


# ---------------------------------------------------------------------------
# 3. LibraryPlaybackStore.record_local_file_progress & record_library_file_progress
# ---------------------------------------------------------------------------

def test_record_local_file_progress_and_live_weakset_realtime_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_root = tmp_path / "app_cfg"
    monkeypatch.setattr(_settings, "app_dir", lambda: app_root)

    vid_dir = tmp_path / "本地 视频"
    ep3 = _make_dummy_video(vid_dir / "EP03 精彩片段.mp4")
    ep3_uri = ep3.resolve().as_uri()
    ep3_qurl = QUrl.fromLocalFile(str(ep3)).toString()

    # Create two live stores pointing to the same app_dir with slow debounce (5s) to prove RAM sync is immediate
    store_a = LibraryPlaybackStore(flush_delay_sec=5.0)
    store_b = LibraryPlaybackStore(flush_delay_sec=5.0)
    other_store = LibraryPlaybackStore(base_dir=tmp_path / "other_cfg", flush_delay_sec=0.0)
    events_a: list[dict] = []
    events_b: list[dict] = []
    store_a.add_listener(events_a.append)
    store_b.add_listener(events_b.append)
    try:
        # Remote URLs and empty/malformed file URIs MUST be ignored cleanly
        assert record_library_file_progress("https://cdn.example.com/live.m3u8", 30_000, 120_000) is None
        assert record_library_file_progress("http://127.0.0.1:8080/a.mp4", 30_000, 120_000) is None
        assert record_library_file_progress("rtmp://live.example.com/app", 30_000, 120_000) is None
        assert record_library_file_progress("file:///", 30_000, 120_000) is None
        assert record_library_file_progress("", 30_000, 120_000) is None
        assert not (app_root / LIBRARY_PLAYBACK_FILENAME).exists()

        # Sync via file: URI with flush_now=True -> BOTH live stores update immediately & disk JSON is written
        rec = record_library_file_progress(ep3_uri, 64_500, 240_000, flush_now=True)
        assert rec is not None
        assert rec["position_ms"] == 64_500
        assert rec["duration_ms"] == 240_000
        assert rec["completed"] is False

        assert store_a.get_resume_ms(str(ep3)) == 64_500
        assert store_b.get_resume_ms(str(ep3)) == 64_500
        assert store_b.get_resume_ms(ep3_qurl) == 64_500
        assert other_store.get_resume_ms(str(ep3)) == 0  # isolated base_dir untouched
        assert len(events_a) == 1 and events_a[0]["position_ms"] == 64_500
        assert len(events_b) == 1 and events_b[0]["position_ms"] == 64_500

        disk_file = app_root / LIBRARY_PLAYBACK_FILENAME
        assert disk_file.is_file()
        disk_payload = json.loads(disk_file.read_text(encoding="utf-8"))
        assert disk_payload["version"] == 1
        assert LibraryPlaybackStore.normalize_key(str(ep3)) in disk_payload["items"]

        # Direct call on store_b with QUrl string + fragment also syncs store_a in real time!
        rec2 = store_b.record_local_file_progress(ep3_qurl + "#t=90", 91_200, 240_000, flush_now=True)
        assert rec2 is not None and rec2["position_ms"] == 91_200
        assert store_a.get_resume_ms(str(ep3)) == 91_200
        assert store_a.get_record(ep3)["position_ms"] == 91_200

        # Completion (>=95% or within 3s of end) resets resume_ms to 0 across all live stores
        rec_done = record_library_file_progress(QUrl.fromLocalFile(str(ep3)), 238_000, 240_000, flush_now=True)
        assert rec_done is not None and rec_done["completed"] is True and rec_done["position_ms"] == 0
        assert store_a.get_resume_ms(str(ep3)) == 0
        assert store_b.get_resume_ms(str(ep3)) == 0
    finally:
        store_a.remove_listener(events_a.append)
        store_b.remove_listener(events_b.append)
        store_a.close()
        store_b.close()
        other_store.close()


def test_record_library_file_progress_cold_disk_write_and_library_page_handoff(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_root = tmp_path / "cold_app"
    monkeypatch.setattr(_settings, "app_dir", lambda: app_root)
    ep1 = _make_dummy_video(tmp_path / "downloads" / "EP01.mp4")

    # 1) Cold call with ZERO live stores for app_root -> writes library_playback.json atomically and cleans weakset
    rec = record_library_file_progress(ep1.resolve().as_uri(), 42_000, 180_000)
    assert rec is not None and rec["position_ms"] == 42_000
    assert (app_root / LIBRARY_PLAYBACK_FILENAME).is_file()
    with _PLAYBACK_STORES_LOCK:
        leftover = [
            st for st in _PLAYBACK_STORES
            if os.path.normcase(os.path.abspath(str(st.path)))
            == os.path.normcase(os.path.abspath(str(app_root / LIBRARY_PLAYBACK_FILENAME)))
        ]
    assert leftover == []

    # 2) Opening LibraryPage picks up persisted progress AND receives live updates from Cinema!
    lib = Library(app_root / "library.db")
    host = _FakeHost(lib, tmp_path / "downloads")
    page = LibraryPage(host)
    try:
        assert page._playback_store.get_resume_ms(str(ep1)) == 42_000

        # Cinema updates progress while LibraryPage is live -> page._playback_store updates immediately
        rec2 = record_library_file_progress(ep1.resolve().as_uri(), 77_000, 180_000)
        assert rec2 is not None and rec2["position_ms"] == 77_000
        assert page._playback_store.get_resume_ms(str(ep1)) == 77_000

        # Handoff signal emits the updated 77_000ms resume timestamp
        emitted: list[tuple[str, int]] = []
        page.open_in_cinema_requested.connect(lambda p, ms: emitted.append((p, ms)))
        page._handoff_to_cinema(str(ep1))
        assert emitted == [(str(ep1), 77_000)]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        lib.close_all()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 4. E05 Static Hygiene, Zero Raw Horizontal QSlider, Contrast & Stats Badge
# ---------------------------------------------------------------------------

def test_e05_hygiene_zero_raw_qslider_zero_hex_tooltips_and_wcag(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page_file = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio" / "page_library.py"
    src = page_file.read_text(encoding="utf-8")
    tree = ast.parse(src)
    hex_pat = re.compile(r"#[0-9a-fA-F]{3,8}\b")

    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            is_bare_or_exc = node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
            is_pass_only = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
            assert not (is_bare_or_exc and is_pass_only), f"Bare/silent except pass at line {node.lineno}"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not hex_pat.search(node.value), f"Hardcoded hex literal at line {node.lineno}: {node.value!r}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "QSlider":
                raise AssertionError(f"Raw QSlider instantiation at line {node.lineno}; use click-to-jump slider")
            if isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
                if node.args and isinstance(node.args[-1], ast.Constant) and isinstance(node.args[-1].value, str):
                    tip = node.args[-1].value
                    assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip > 20 chars at line {node.lineno}: {tip!r}"

    # Verify both obsidian & alabaster WCAG >= 4.5:1 contrast & unclipped stats_badge
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app")
    prev_theme = studio_theme.name
    lib = Library(tmp_path / "app" / "library.db")
    host = _FakeHost(lib, tmp_path / "downloads")
    page = LibraryPage(host)
    try:
        page.resize(1260, 830)
        page.show()
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
            page.stats_badge.set_badge("24 条作品 · 72 文件 · 4.2 GB", "accent")
            _flush(qapp, 4)

            badge = page.stats_badge
            fmf = QFontMetricsF(badge.font())
            tl = QTextLayout(badge.text(), badge.font())
            tl.beginLayout()
            ln = tl.createLine()
            nat_w = float(ln.naturalTextWidth()) if ln.isValid() else 0.0
            tl.endLayout()
            tw = max(float(fmf.horizontalAdvance(badge.text())), float(fmf.boundingRect(badge.text()).width()), nat_w)
            assert badge.width() >= math.ceil(tw) + 20, f"stats_badge clipped in {theme_name}"

            card_bg = QColor(studio_theme.token("card"))
            text_fg = QColor(ensure_wcag_contrast(studio_theme.token("text"), studio_theme.token("card"), min_ratio=4.5))
            muted_fg = QColor(ensure_wcag_contrast(studio_theme.token("muted"), studio_theme.token("card"), min_ratio=4.5))
            assert contrast_ratio(text_fg, card_bg) >= 4.5
            assert contrast_ratio(muted_fg, card_bg) >= 4.5
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        lib.close_all()
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=True)
        _flush(qapp)
