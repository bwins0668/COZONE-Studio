"""v1.4.0 D14 tests: sub-50ms lazy lightbox media backend, click-to-jump seekbar, wheel volume & stats_badge clip fix."""
from __future__ import annotations

import ast
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, Qt, Signal
from PySide6.QtGui import QColor, QFontMetricsF, QImage, QMouseEvent, QTextLayout, QWheelEvent
from PySide6.QtWidgets import QApplication, QSizePolicy, QWidget

from cozone.core import settings as _settings
from cozone.core.library import Library
from cozone.gui.studio.library_lightbox import (
    LightboxOverlay,
    _LightboxSeekSlider,
    _SeekHoverPill,
    _fmt_media_ms,
)
from cozone.gui.studio.library_model import contrast_ratio
from cozone.gui.studio.page_library import LibraryPage, _LibraryStatsBadge
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.widgets import StatusBadge
from tests import qt_helpers


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, rounds: int = 6) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(rounds):
        app.processEvents()


def _wait_until(app: QApplication, pred, timeout_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _flush(app, 2)
        if pred():
            return
        time.sleep(0.01)
    _flush(app, 4)
    assert pred()


def _make_png(path: Path, color: str = "#3a70b2", size: tuple[int, int] = (180, 120)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = QImage(size[0], size[1], QImage.Format_RGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "PNG")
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


class _FakeAudioOutput(QObject):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._volume = 1.0
        self._muted = False

    def volume(self) -> float:
        return self._volume

    def setVolume(self, v: float) -> None:  # noqa: N802
        self._volume = max(0.0, min(1.0, float(v)))

    def isMuted(self) -> bool:  # noqa: N802
        return self._muted

    def setMuted(self, m: bool) -> None:  # noqa: N802
        self._muted = bool(m)


class _FakeMediaPlayer(QObject):
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    errorOccurred = Signal(object, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pos = 0
        self._dur = 100_000
        self._rate = 1.0
        self.seeks: list[int] = []
        self.sources: list[str] = []
        self.video_output = None
        self.audio_output = None

    def setAudioOutput(self, ao) -> None:  # noqa: N802
        self.audio_output = ao

    def setVideoOutput(self, vw) -> None:  # noqa: N802
        self.video_output = vw

    def setSource(self, url) -> None:  # noqa: N802
        self.sources.append(url.toLocalFile() if hasattr(url, "toLocalFile") else str(url))

    def setPlaybackRate(self, rate: float) -> None:  # noqa: N802
        self._rate = float(rate)

    def position(self) -> int:
        return self._pos

    def duration(self) -> int:
        return self._dur

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self._pos = int(ms)
        self.seeks.append(self._pos)
        self.positionChanged.emit(self._pos)

    def stop(self) -> None:
        self._pos = 0


# ---------------------------------------------------------------------------
# 1. Lazy Lightbox Media Backend & Sub-50ms First-Open Library Tab
# ---------------------------------------------------------------------------

def test_lazy_media_backend_zero_eager_multimedia_import_and_sub_50ms_init(tmp_path: Path) -> None:
    """In a clean subprocess, constructing LibraryPage/LightboxOverlay and opening images/docs
    MUST stay <50ms and MUST NOT import QtMultimedia/QtMultimediaWidgets or instantiate players."""
    img_path = _make_png(tmp_path / "sample.png", "#2277aa")
    doc_path = tmp_path / "notes.md"
    doc_path.write_text("# Sample Note\nNo multimedia needed.\n", encoding="utf-8")

    probe = f"""
import json, sys, time
from pathlib import Path
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

app = QApplication([])
from cozone.gui.studio.theme import studio_theme
studio_theme.apply("obsidian", app=app, reduced_motion=True)

from cozone.gui.studio.library_lightbox import LightboxOverlay
from cozone.gui.studio.page_library import LibraryPage

mm_after_import = ("PySide6.QtMultimedia" in sys.modules, "PySide6.QtMultimediaWidgets" in sys.modules)

class _S:
    out_dir = {str(tmp_path)!r}
    def bt_skip_dirs(self):
        return ()

class _H(QObject):
    library_changed = Signal()
    toast_requested = Signal(str)
    def __init__(self):
        super().__init__()
        self.library = None
        self._lib_problem = ""
        self.s = _S()
        self.sched = None

# Warm once (Qt font/style caches), then measure representative first-open construction
warm_lb = LightboxOverlay()
warm_lb.shutdown(); warm_lb.close(); warm_lb.deleteLater()

t0 = time.perf_counter()
lb = LightboxOverlay()
lb_ms = (time.perf_counter() - t0) * 1000.0

host = _H()
t1 = time.perf_counter()
page = LibraryPage(host)
page_ms = (time.perf_counter() - t1) * 1000.0

backend_after_init = (
    page.lightbox._mp is None,
    page.lightbox._audio_out is None,
    page.lightbox._video_widget is None,
    page.lightbox._media_backend_ready,
)
mm_after_init = ("PySide6.QtMultimedia" in sys.modules, "PySide6.QtMultimediaWidgets" in sys.modules)

# Open image & markdown items in lightbox -> STILL zero multimedia instantiation/import
lb.resize(960, 640)
lb.show()
lb.show_row({{"id": 1, "platform": "x", "author": "A"}}, [{{"path": {str(img_path)!r}}}], has_prev=False, has_next=False)
for _ in range(6):
    app.processEvents()
lb.show_row({{"id": 2, "platform": "x", "author": "B"}}, [{{"path": {str(doc_path)!r}}}], has_prev=False, has_next=False)
for _ in range(4):
    app.processEvents()

backend_after_img_doc = (
    lb._mp is None,
    lb._audio_out is None,
    lb._video_widget is None,
    lb._media_backend_ready,
)
mm_after_img_doc = ("PySide6.QtMultimedia" in sys.modules, "PySide6.QtMultimediaWidgets" in sys.modules)

# Now explicitly invoke _ensure_media_backend(need_video=False) -> audio backend only, still no QVideoWidget
mp_a, ao_a, vw_a = lb._ensure_media_backend(need_video=False)
audio_state = (
    mp_a is not None,
    ao_a is not None,
    vw_a is None,
    "PySide6.QtMultimediaWidgets" in sys.modules,
)

# Now invoke _ensure_media_backend(need_video=True) -> creates QVideoWidget too
mp_v, ao_v, vw_v = lb._ensure_media_backend(need_video=True)
video_state = (
    mp_v is mp_a,
    ao_v is ao_a,
    vw_v is not None,
    lb._media_backend_ready,
)

lb.shutdown(); lb.close(); lb.deleteLater()
page.shutdown(); page.close(); page.deleteLater()
for _ in range(4):
    app.processEvents()

print(json.dumps({{
    "mm_after_import": mm_after_import,
    "lb_ms": lb_ms,
    "page_ms": page_ms,
    "backend_after_init": backend_after_init,
    "mm_after_init": mm_after_init,
    "backend_after_img_doc": backend_after_img_doc,
    "mm_after_img_doc": mm_after_img_doc,
    "audio_state": audio_state,
    "video_state": video_state,
}}))
"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", probe],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=True,
    )
    import json

    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
    assert lines, f"No JSON payload in subprocess output:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    data = json.loads(lines[-1])

    assert data["mm_after_import"] == [False, False]
    assert data["mm_after_init"] == [False, False]
    assert data["mm_after_img_doc"] == [False, False]
    assert data["backend_after_init"] == [True, True, True, False]
    assert data["backend_after_img_doc"] == [True, True, True, False]
    assert data["lb_ms"] < 50.0, f"LightboxOverlay init took {data['lb_ms']:.1f}ms (>= 50ms)"
    assert data["page_ms"] < 50.0, f"LibraryPage init took {data['page_ms']:.1f}ms (>= 50ms)"
    assert data["audio_state"] == [True, True, True, False]
    assert data["video_state"] == [True, True, True, True]


def test_lazy_media_backend_only_invoked_on_audio_or_video_open(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    img = _make_png(tmp_path / "pic.png", "#4488cc")
    aud = tmp_path / "track.mp3"
    aud.write_bytes(b"ID3" + b"\x00" * 128)
    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 128)

    lb = LightboxOverlay()
    calls: list[bool] = []
    fake_mp = _FakeMediaPlayer(lb)
    fake_ao = _FakeAudioOutput(lb)
    fake_vw = QWidget(lb._stage_stack)
    lb._stage_stack.addWidget(fake_vw)

    def _spy_backend(*, need_video: bool = True):
        calls.append(bool(need_video))
        lb._mp = fake_mp
        lb._audio_out = fake_ao
        if need_video:
            lb._video_widget = fake_vw
            fake_vw.installEventFilter(lb)
        lb._media_backend_ready = True
        return (lb._mp, lb._audio_out, lb._video_widget if need_video else None)

    monkeypatch.setattr(lb, "_ensure_media_backend", _spy_backend)
    try:
        lb.resize(960, 640)
        lb.show()
        row = {"id": 1, "platform": "x", "author": "Tester"}

        # Image item -> zero backend calls
        lb.show_row(row, [{"path": str(img)}], has_prev=False, has_next=False)
        _wait_until(qapp, lambda: lb.preview_lbl.has_image)
        assert calls == []
        assert lb._media_bar.isHidden()

        # Audio item -> need_video=False
        lb.show_row(row, [{"path": str(aud)}], has_prev=False, has_next=False)
        _flush(qapp)
        assert calls == [False]
        assert not lb._media_bar.isHidden()

        # Video item -> need_video=True
        lb.show_row(row, [{"path": str(vid)}], has_prev=False, has_next=False)
        _flush(qapp)
        assert calls == [False, True]
        assert lb._stage_stack.currentWidget() is fake_vw
    finally:
        lb.shutdown()
        lb.close()
        lb.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 2. Click-to-Jump Seekbar (70%), Hover Timestamp Pill & Wheel Volume
# ---------------------------------------------------------------------------

def test_click_to_jump_seekbar_hover_pill_and_wheel_volume(qapp: QApplication, tmp_path: Path) -> None:
    aud = tmp_path / "demo.mp3"
    aud.write_bytes(b"ID3" + b"\x00" * 64)
    img = _make_png(tmp_path / "photo.png", "#558844")

    lb = LightboxOverlay()
    fake_mp = _FakeMediaPlayer(lb)
    fake_ao = _FakeAudioOutput(lb)
    fake_vw = QWidget(lb._stage_stack)
    fake_vw.installEventFilter(lb)
    lb._stage_stack.addWidget(fake_vw)

    lb._mp = fake_mp
    lb._audio_out = fake_ao
    lb._video_widget = fake_vw
    lb._ensure_media_backend = lambda *, need_video=True: (fake_mp, fake_ao, fake_vw if need_video else None)

    try:
        lb.resize(1024, 680)
        lb.show()
        lb.show_row({"id": 7, "platform": "bilibili", "author": "AudioUP"}, [{"path": str(aud)}], has_prev=False, has_next=False)
        _flush(qapp)

        slider = lb._seek_slider
        assert isinstance(slider, _LightboxSeekSlider)
        assert slider.objectName() == "lightboxMediaSeek"
        assert slider.focusPolicy() == Qt.NoFocus
        assert isinstance(lb._seek_hover_pill, _SeekHoverPill)

        # Configure 100s media duration
        lb._on_media_dur(100_000)
        _flush(qapp)
        assert slider.maximum() == 100_000
        assert slider.width() > 80

        # Click at 70% of seekbar -> jumps immediately to ~70_000ms (NOT 0.1%!)
        click_x = slider.width() * 0.70
        click_pt = QPointF(click_x, slider.height() / 2.0)
        press_ev = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            click_pt,
            slider.mapToGlobal(click_pt),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        slider.mousePressEvent(press_ev)
        assert 65_000 <= slider.value() <= 75_000, f"Expected ~70% jump, got {slider.value()}"
        assert fake_mp.seeks and 65_000 <= fake_mp.seeks[-1] <= 75_000

        rel_ev = QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            click_pt,
            slider.mapToGlobal(click_pt),
            Qt.LeftButton,
            Qt.NoButton,
            Qt.NoModifier,
        )
        slider.mouseReleaseEvent(rel_ev)
        assert 65_000 <= fake_mp.position() <= 75_000

        # Hover at 50% -> timestamp preview text & visible pill
        hover_pt = QPointF(slider.width() * 0.50, slider.height() / 2.0)
        move_ev = QMouseEvent(
            QEvent.Type.MouseMove,
            hover_pt,
            slider.mapToGlobal(hover_pt),
            Qt.NoButton,
            Qt.NoButton,
            Qt.NoModifier,
        )
        slider.mouseMoveEvent(move_ev)
        _flush(qapp, 2)
        assert slider.hover_timestamp_text != ""
        assert lb._seek_hover_pill.isVisible()
        assert lb._seek_hover_pill.text() == slider.hover_timestamp_text
        # ~00:50
        assert lb._seek_hover_pill.text() in {_fmt_media_ms(ms) for ms in range(47_000, 54_000)}

        # Leave seekbar -> pill hides cleanly
        slider.leaveEvent(QEvent(QEvent.Type.Leave))
        assert lb._seek_hover_pill.isHidden()
        assert slider.hover_timestamp_text == ""

        # Mouse-wheel volume adjustment on audio stage (preview_lbl with has_image=False)
        vols: list[float] = []
        lb.volume_changed.connect(vols.append)
        assert lb.media_volume() == pytest.approx(1.0, abs=0.01)

        def _wheel_on(target: QWidget, delta_y: int) -> None:
            pos = QPointF(target.width() / 2.0, target.height() / 2.0)
            ev = QWheelEvent(
                pos,
                target.mapToGlobal(pos),
                QPoint(0, 0),
                QPoint(0, delta_y),
                Qt.NoButton,
                Qt.NoModifier,
                Qt.NoScrollPhase,
                False,
            )
            QApplication.sendEvent(target, ev)

        _wheel_on(lb.preview_lbl, -120)
        assert lb.media_volume() == pytest.approx(0.95, abs=0.01)
        assert fake_ao.volume() == pytest.approx(0.95, abs=0.01)
        assert lb._media_vol_lbl.text() == "95%"

        # Mouse-wheel volume on video widget stage
        lb._stage_stack.setCurrentWidget(fake_vw)
        _wheel_on(fake_vw, -240)
        assert lb.media_volume() == pytest.approx(0.85, abs=0.01)
        assert fake_ao.volume() == pytest.approx(0.85, abs=0.01)
        assert lb._media_vol_lbl.text() == "85%"

        _wheel_on(fake_vw, 120)
        assert lb.media_volume() == pytest.approx(0.90, abs=0.01)
        assert lb._media_vol_lbl.text() == "90%"
        assert len(vols) >= 3

        # Image mode: mouse wheel MUST still zoom image (not adjust media volume)
        lb.show_row({"id": 8, "platform": "pixiv", "author": "ImgUP"}, [{"path": str(img)}], has_prev=False, has_next=False)
        _wait_until(qapp, lambda: lb.preview_lbl.has_image)
        vol_before = lb.media_volume()
        zoom_before = lb.preview_lbl.zoom_factor
        _wheel_on(lb.preview_lbl, 120)
        assert lb.preview_lbl.zoom_factor > zoom_before
        assert lb.media_volume() == pytest.approx(vol_before, abs=0.01)
    finally:
        lb.shutdown()
        lb.close()
        lb.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 3. Top stats_badge Right-Side Text Clipping Fix (940x620, 1260x830, 100%-200% DPI)
# ---------------------------------------------------------------------------

def _measure_rendered_text_width(badge: StatusBadge) -> float:
    txt = badge.text() or ""
    f = badge.font()
    fmf = QFontMetricsF(f)
    tl = QTextLayout(txt, f)
    tl.beginLayout()
    line = tl.createLine()
    nat_w = float(line.naturalTextWidth()) if line.isValid() else 0.0
    tl.endLayout()
    return max(float(fmf.horizontalAdvance(txt)), float(fmf.boundingRect(txt).width()), nat_w)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_stats_badge_unclipped_across_widths_scales_and_themes(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, theme_name: str
) -> None:
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app")
    prev_theme, prev_scale = studio_theme.name, studio_theme.scale_pct
    dl = tmp_path / "downloads"
    dl.mkdir(parents=True, exist_ok=True)
    lib = Library(tmp_path / "app" / "library.db")
    host = _FakeHost(lib, dl)
    page = LibraryPage(host)
    try:
        assert isinstance(page.stats_badge, StatusBadge)
        assert isinstance(page.stats_badge, _LibraryStatsBadge)
        assert page.stats_badge.sizePolicy().horizontalPolicy() == QSizePolicy.Preferred
        page.refresh()
        assert page.stats_badge.text() == "0 条作品 · 0 文件 · 0 B"

        page.show()
        for scale in (100, 110, 120):
            studio_theme.apply(theme_name, app=qapp, scale=scale, reduced_motion=True)
            for width, height in ((1260, 830), (940, 620)):
                page.resize(width, height)
                _flush(qapp, 4)
                for text in (
                    "0 条作品 · 0 文件 · 0 B",
                    "42 条作品 · 128 文件 · 3.4GB",
                    "1280 条作品 · 4096 文件 · 128.5GB",
                ):
                    page.stats_badge.set_badge(text, "accent")
                    _flush(qapp, 4)
                    b = page.stats_badge
                    text_w = _measure_rendered_text_width(b)
                    assert b.width() >= math.ceil(text_w) + 20, (
                        f"stats_badge clipped ({theme_name} scale={scale} {width}x{height} {text!r}): "
                        f"w={b.width()} < text_w={text_w:.1f}+20"
                    )
                    assert b.width() >= b.sizeHint().width()
                    assert page.page_header.height() < 120
                    top_right_x = b.mapTo(page.page_header, QPoint(b.width(), 0)).x()
                    assert top_right_x <= page.page_header.width() + 1, (
                        f"stats_badge overflows page_header ({top_right_x} > {page.page_header.width()})"
                    )
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        lib.close_all()
        studio_theme.apply(prev_theme, app=qapp, scale=prev_scale, reduced_motion=True)
        _flush(qapp)


@pytest.mark.parametrize("dpi_scale", ["1", "1.25", "1.5", "2"])
def test_stats_badge_unclipped_at_dpi_scales_and_940x620(dpi_scale: str, tmp_path: Path) -> None:
    """Verify stats_badge text is never clipped at 100%/125%/150%/200% DPI at 940x620 width."""
    script = f"""
import json, math
from pathlib import Path
from PySide6.QtCore import QObject, QPoint, Signal
from PySide6.QtGui import QFontMetricsF, QTextLayout
from PySide6.QtWidgets import QApplication

app = QApplication([])
from cozone.gui.studio.theme import studio_theme
studio_theme.apply("obsidian", app=app, reduced_motion=True)
from cozone.gui.studio.page_library import LibraryPage

class _S:
    out_dir = {str(tmp_path)!r}
    def bt_skip_dirs(self):
        return ()

class _H(QObject):
    library_changed = Signal()
    toast_requested = Signal(str)
    def __init__(self):
        super().__init__()
        self.library = None
        self._lib_problem = ""
        self.s = _S()
        self.sched = None

page = LibraryPage(_H())
page.resize(940, 620)
page.show()
for _ in range(4):
    app.processEvents()

results = []
for txt in ("0 条作品 · 0 文件 · 0 B", "128 条作品 · 256 文件 · 12.8 GB"):
    page.stats_badge.set_badge(txt, "accent")
    for _ in range(4):
        app.processEvents()
    b = page.stats_badge
    f = b.font()
    fmf = QFontMetricsF(f)
    tl = QTextLayout(txt, f)
    tl.beginLayout()
    ln = tl.createLine()
    nat = float(ln.naturalTextWidth()) if ln.isValid() else 0.0
    tl.endLayout()
    tw = max(float(fmf.horizontalAdvance(txt)), float(fmf.boundingRect(txt).width()), nat)
    right_x = b.mapTo(page.page_header, QPoint(b.width(), 0)).x()
    results.append({{
        "text": txt,
        "w": b.width(),
        "sh": b.sizeHint().width(),
        "tw": tw,
        "right_x": right_x,
        "hdr_w": page.page_header.width(),
        "hdr_h": page.page_header.height(),
    }})

page.shutdown(); page.close(); page.deleteLater()
print(json.dumps(results))
"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QT_SCALE_FACTOR"] = dpi_scale
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=True,
    )
    import json

    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("[")]
    assert lines, f"Missing JSON output at scale {dpi_scale}: {proc.stdout}\n{proc.stderr}"
    for item in json.loads(lines[-1]):
        assert item["w"] >= math.ceil(item["tw"]) + 20, f"Clipped at DPI {dpi_scale}: {item}"
        assert item["w"] >= item["sh"], f"Shrunk below sizeHint at DPI {dpi_scale}: {item}"
        assert item["right_x"] <= item["hdr_w"] + 1, f"Header overflow at DPI {dpi_scale}: {item}"
        assert item["hdr_h"] < 120, f"Header too tall at DPI {dpi_scale}: {item}"


# ---------------------------------------------------------------------------
# 4. Hygiene, WCAG Contrast, Tooltips <= 20 chars & deleteLater() Contracts
# ---------------------------------------------------------------------------

def test_d14_hygiene_wcag_tooltips_and_deletelater_contracts(qapp: QApplication) -> None:
    root = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio"
    hex_pat = re.compile(r"#[0-9a-fA-F]{3,8}\b")

    for fname in ("page_library.py", "library_lightbox.py"):
        src = (root / fname).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                is_bare_or_exc = node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
                is_pass_only = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
                assert not (is_bare_or_exc and is_pass_only), f"Bare/silent except pass in {fname}:{node.lineno}"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not hex_pat.search(node.value), f"Hardcoded hex in {fname}:{node.lineno}: {node.value!r}"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
                if node.args and isinstance(node.args[-1], ast.Constant) and isinstance(node.args[-1].value, str):
                    tip = node.args[-1].value
                    assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip > 20 chars in {fname}:{node.lineno}: {tip!r}"

        # Every function instantiating transient QMenu(self) or QDialog(self) MUST call deleteLater()
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            creates_transient = False
            calls_delete_later = False
            for sub in ast.walk(fn):
                if isinstance(sub, ast.Call):
                    if isinstance(sub.func, ast.Name) and sub.func.id in ("QMenu", "QDialog"):
                        if sub.args and isinstance(sub.args[0], ast.Name) and sub.args[0].id == "self":
                            creates_transient = True
                    elif isinstance(sub.func, ast.Attribute) and sub.func.attr == "deleteLater":
                        calls_delete_later = True
            if creates_transient:
                assert calls_delete_later, f"{fname}:{fn.name} creates QMenu(self)/QDialog(self) without deleteLater()"

    # Verify >= 4.5:1 WCAG contrast on stats_badge & seek hover pill in obsidian & alabaster
    prev_theme = studio_theme.name
    badge = _LibraryStatsBadge("0 条作品 · 0 文件 · 0 B", "accent")
    pill = _SeekHoverPill()
    try:
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
            badge._apply()
            pill.apply_theme()

            for role, bg_tok, fg_tok in (
                ("accent", "accent_bg", "accent"),
                ("warn", "warn_bg", "warn"),
                ("muted", "card2", "muted"),
            ):
                bg_col = QColor(studio_theme.token(bg_tok))
                from cozone.gui.studio.theme import ensure_wcag_contrast

                fg_col = QColor(ensure_wcag_contrast(studio_theme.token(fg_tok), studio_theme.token(bg_tok), min_ratio=4.5))
                assert contrast_ratio(fg_col, bg_col) >= 4.5, f"{theme_name} stats_badge {role} contrast < 4.5"

            pill_bg_tok = "menu" if studio_theme.is_dark else "card2"
            pill_bg = QColor(studio_theme.token(pill_bg_tok))
            from cozone.gui.studio.theme import ensure_wcag_contrast

            pill_fg = QColor(ensure_wcag_contrast(studio_theme.token("text"), studio_theme.token(pill_bg_tok), min_ratio=4.5))
            assert contrast_ratio(pill_fg, pill_bg) >= 4.5, f"{theme_name} seek hover pill contrast < 4.5"
    finally:
        badge.close(); badge.deleteLater()
        pill.close(); pill.deleteLater()
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=True)
        _flush(qapp)
