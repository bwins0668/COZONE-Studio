"""gui/thumbs.py offline: cache layout + freshness key, image down-scaling through QImageReader, the
ffmpeg video frame (skipped when the bundled ffmpeg is missing), the placeholder path when ffmpeg
fails, pruning, and the background ThumbLoader (ready signal, cancellation, restart after shutdown).
Everything is written under ``og_tmp`` / ``fresh_appdata``; the real %APPDATA% is never touched."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtGui import QColor, QImage, QImageReader
from PySide6.QtWidgets import QApplication

from cozone.gui import qthreads as QT
from cozone.gui import thumbs as T
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _png(path: Path, w: int, h: int, color: str = "#2f6fde", alpha: bool = False) -> Path:
    img = QImage(w, h, QImage.Format_ARGB32 if alpha else QImage.Format_RGB32)
    img.fill(QColor(color) if not alpha else QColor(0, 0, 0, 0))
    if alpha:
        for y in range(h // 2):
            for x in range(w // 2):
                img.setPixelColor(x, y, QColor(color))
    assert img.save(str(path), "PNG")
    return path


def _tiny_video(path: Path) -> Path | None:
    exe = T.find_ffmpeg()
    if not exe:
        return None
    cmd = [exe, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=64x48:d=2:r=10",
           "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", str(path)]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=60, creationflags=T._CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    return path if p.returncode == 0 and path.is_file() and path.stat().st_size > 0 else None


def _desc(cache_file: Path) -> tuple[bytes, str]:
    """(format, Description text) of a cached thumbnail; the reader is closed before returning so the
    file can be replaced afterwards (Windows keeps an open file locked)."""
    r = QImageReader(str(cache_file))
    out = (bytes(r.format()), r.text("Description"))
    del r
    return out


def _pump(cond, timeout=15.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def _alive(t) -> bool:
    """``isRunning()`` that reads False once the (released) QThread has been deleted."""
    try:
        return t.isRunning()
    except RuntimeError:
        return False


# ====================================================================== cache + images
def test_cache_path_and_key(fresh_appdata, og_tmp):
    src = _png(og_tmp / "a.png", 10, 10)
    cp = T.cache_path(src)
    assert cp.parent == fresh_appdata / "thumbs" and cp.suffix == ".jpg" and len(cp.stem) == 40
    assert T.cache_path(str(src)) == cp and T.cache_path(og_tmp / "b.png") != cp
    key = T.source_key(src)
    st = os.stat(src)
    assert key == f"og|{st.st_mtime_ns}|{st.st_size}"
    assert T.source_key(og_tmp / "missing.png") is None
    isolated_root = Path(os.environ['OG_TEST_ORIGINAL_LOCALAPPDATA']) / 'Temp' / 'og'
    assert cp.resolve().is_relative_to(isolated_root.resolve())
    assert cp.resolve().is_relative_to(Path(os.environ['APPDATA']).resolve())


def test_make_thumbnail_scales_caches_and_invalidates(fresh_appdata, og_tmp):
    src = _png(og_tmp / "big.png", 1600, 900)
    assert T.load_cached(src) is None
    img = T.make_thumbnail(src)
    assert img is not None and (img.width(), img.height()) == (192, 108)
    cp = T.cache_path(src)
    assert cp.is_file()
    assert _desc(cp) == (b"jpeg", T.source_key(src))
    cached = T.load_cached(src)
    assert cached is not None and cached.size() == img.size()
    # same content from the cache through get_thumbnail (no regeneration: the file's mtime is untouched)
    m0 = cp.stat().st_mtime_ns
    assert T.get_thumbnail(src) is not None and cp.stat().st_mtime_ns == m0
    # the source changes (size + mtime) -> the cached entry is stale and gets rebuilt
    time.sleep(0.02)
    _png(src, 300, 600, "#d64545")
    assert T.load_cached(src) is None
    img2 = T.get_thumbnail(src)
    assert img2 is not None and (img2.width(), img2.height()) == (96, 192)
    assert _desc(cp)[1] == T.source_key(src)
    # small images are not upscaled; alpha is flattened onto white (JPEG has no alpha)
    small = _png(og_tmp / "small.png", 40, 30, alpha=True)
    s = T.make_thumbnail(small)
    assert s is not None and (s.width(), s.height()) == (40, 30) and not s.hasAlphaChannel()
    assert s.pixelColor(35, 25).red() > 240, "transparent area becomes white"
    # garbage / unknown files: nothing cached, None returned
    junk = og_tmp / "junk.jpg"
    junk.write_bytes(b"j" * 1000)
    assert T.make_thumbnail(junk) is None and not T.cache_path(junk).exists()
    assert T.make_thumbnail(og_tmp / "nope.png") is None


def test_video_frame_through_ffmpeg(fresh_appdata, og_tmp):
    vid = _tiny_video(og_tmp / "clip.mp4")
    if vid is None:
        pytest.skip("bundled ffmpeg (imageio-ffmpeg) not available")
    img = T.make_thumbnail(vid)
    assert img is not None and img.width() <= 192 and img.height() <= 192 and img.width() > img.height()
    c = img.pixelColor(img.width() // 2, img.height() // 2)
    assert c.red() > 150 and c.green() < 90 and c.blue() < 90, c.name()
    assert T.cache_path(vid).is_file() and T.load_cached(vid) is not None
    assert not list(fresh_appdata.glob("thumbs/*.part.jpg")), "ffmpeg temp frame removed"


def test_video_without_ffmpeg_gives_placeholder_state(fresh_appdata, og_tmp, monkeypatch):
    fake = og_tmp / "fake.mp4"
    fake.write_bytes(b"m" * 5000)
    monkeypatch.setattr(T, "find_ffmpeg", lambda: None)
    assert T.make_thumbnail(fake) is None and not T.cache_path(fake).exists()
    # a broken file with a real ffmpeg fails cleanly too (and leaves no temp file)
    monkeypatch.undo()
    if T.find_ffmpeg():
        assert T.make_thumbnail(fake) is None and not T.cache_path(fake).exists()
        assert not list(fresh_appdata.glob("thumbs/*.part.jpg"))


def test_prune_cache(fresh_appdata, og_tmp):
    for i in range(6):
        src = _png(og_tmp / f"p{i}.png", 200, 200)
        assert T.make_thumbnail(src) is not None
        os.utime(T.cache_path(src), (1_600_000_000 + i, 1_600_000_000 + i))
    files = sorted(T.cache_dir().glob("*.jpg"), key=lambda p: p.stat().st_mtime)
    assert len(files) == 6
    total = sum(p.stat().st_size for p in files)
    removed = T.prune_cache(max_bytes=total - 1)
    assert removed >= 1 and not files[0].exists() and files[-1].exists(), "oldest first"
    assert T.prune_cache(max_bytes=10 ** 9) == 0


# ====================================================================== background loader
def test_thumb_loader_delivers_cancels_and_restarts(fresh_appdata, og_tmp):
    a = _png(og_tmp / "a.png", 400, 300)
    b = _png(og_tmp / "b.png", 300, 400)
    bad = og_tmp / "bad.jpg"
    bad.write_bytes(b"x" * 10)
    loader = T.ThumbLoader()
    got: dict = {}
    loader.ready.connect(lambda k, img: got.__setitem__(k, img))
    loader.request("a", str(a))
    loader.request("a", str(a))                      # duplicate request is folded
    loader.request("b", str(b))
    loader.request("bad", str(bad))
    assert loader.pending == 3
    assert loader.wait_idle(20), "worker did not drain"
    assert set(got) == {"a", "b", "bad"}
    assert got["a"].width() == 192 and got["b"].height() == 192 and got["bad"] is None
    assert T.cache_path(a).is_file() and T.cache_path(b).is_file()
    # cancellation: queued work is dropped and nothing stale is delivered
    got.clear()
    big = [_png(og_tmp / f"c{i}.png", 600, 600) for i in range(12)]
    for i, p in enumerate(big):
        loader.request(f"c{i}", str(p))
    loader.cancel_all()
    assert loader.pending == 0
    t0 = time.time()
    while time.time() - t0 < 0.6:
        QApplication.processEvents()
        time.sleep(0.01)
    assert not got, "results of a cancelled generation must not arrive"
    # a request after cancel_all works again
    loader.request("c0", str(big[0]))
    assert loader.wait_idle(20) and got.get("c0") is not None
    # shutdown retires the worker without blocking (v0.7.1: it is handed to qthreads.release and deleted
    # once finished); a later request starts a fresh one (dialog closed and reopened)
    old = loader._worker
    loader.shutdown()
    assert loader._worker is None and loader.workers_started == 1
    assert _pump(lambda: not _alive(old) and not QT.orphans(), 10), "the retired worker ends on its own"
    got.clear()
    loader.request("b", str(b))
    assert loader.workers_started == 2 and loader.running
    assert loader.wait_idle(20) and got["b"] is not None
    loader.shutdown(wait_ms=5000)
    assert not loader.running and not QT.orphans()


def test_loader_shutdown_never_blocks_and_releases_the_thread(fresh_appdata, og_tmp, monkeypatch):
    """A2: ffmpeg on a big video can hold the worker for FFMPEG_TIMEOUT seconds; shutdown() used to
    wait(2000) and the dialog was deleted anyway -> qFatal.  Now shutdown returns at once, the thread is an
    orphan until it finishes, and nothing is destroyed while running."""
    gate = {"release": False}
    real = T.get_thumbnail

    def slow(src, ffmpeg=None):
        t0 = time.monotonic()
        while not gate["release"] and time.monotonic() - t0 < 20:
            time.sleep(0.02)
        return real(src, ffmpeg=ffmpeg)

    monkeypatch.setattr(T, "get_thumbnail", slow)
    a = _png(og_tmp / "a.png", 300, 200)
    loader = T.ThumbLoader()
    got: list = []
    loader.ready.connect(lambda k, img: got.append(k))
    loader.request("a", str(a))
    assert _pump(lambda: loader._worker._current == "a", 10), "worker is busy with a"
    w = loader._worker
    t0 = time.monotonic()
    loader.shutdown()
    assert time.monotonic() - t0 < 0.5, "shutdown must not wait for the busy worker"
    assert loader._worker is None and w.isRunning() and QT.orphans() == 1
    assert w.parent() is None, "an orphan has no Qt parent (its owner may be deleted now)"
    gate["release"] = True
    assert _pump(lambda: not _alive(w) and QT.orphans() == 0, 10), "orphan drained on finished"
    _pump(lambda: False, 0.2)
    assert got == [], "a result after stop() is never delivered"


def test_cancel_all_keeps_the_in_flight_key(fresh_appdata, og_tmp, monkeypatch):
    """C8②: the index changes every 3 s during a download -> set_rows -> cancel_all; the thumbnail that is
    being generated right then used to be discarded and generated a second time when the same tile asked
    again.  Now the in-flight result is delivered to the re-request and get_thumbnail runs once."""
    calls: list = []
    gate = {"release": False}
    real = T.get_thumbnail

    def counting(src, ffmpeg=None):
        calls.append(src)
        t0 = time.monotonic()
        while not gate["release"] and time.monotonic() - t0 < 20:
            time.sleep(0.02)
        return real(src, ffmpeg=ffmpeg)

    monkeypatch.setattr(T, "get_thumbnail", counting)
    a = _png(og_tmp / "a.png", 300, 200)
    b = _png(og_tmp / "b.png", 200, 300)
    loader = T.ThumbLoader()
    got: list = []
    loader.ready.connect(lambda k, img: got.append((k, img is not None)))
    loader.request("a", str(a))
    loader.request("b", str(b))
    assert _pump(lambda: len(calls) == 1, 10)
    in_flight = loader._worker._current
    loader.cancel_all()                                  # drops the queued one, keeps the running one
    assert loader.pending == 0
    loader.request(in_flight, str(a if in_flight == "a" else b))
    gate["release"] = True
    assert loader.wait_idle(20)
    assert got == [(in_flight, True)] and calls == [str(a if in_flight == "a" else b)], (got, calls)
    loader.shutdown(wait_ms=5000)


def test_stop_kills_a_running_ffmpeg(fresh_appdata, og_tmp, monkeypatch):
    """A2 (ffmpeg half): _Worker.stop() kills the frame extraction instead of waiting up to 25 s for it."""
    fake_vid = og_tmp / "big.mp4"
    fake_vid.write_bytes(b"m" * 5000)
    monkeypatch.setattr(T, "find_ffmpeg", lambda: sys.executable)
    monkeypatch.setattr(T, "_ffmpeg_cmd",
                        lambda exe, ss, path, vf, out: [exe, "-c", "import time; time.sleep(30)"])
    loader = T.ThumbLoader()
    loader.request("v", str(fake_vid))
    assert _pump(lambda: bool(T._PROCS), 10), "the (fake) ffmpeg started"
    w = loader._worker
    t0 = time.monotonic()
    loader.shutdown()
    assert time.monotonic() - t0 < 0.5
    assert _pump(lambda: not _alive(w), 10), "killing ffmpeg ends the worker at once"
    assert time.monotonic() - t0 < 5 and not T._PROCS and not QT.orphans()
    assert not T.cache_path(fake_vid).exists(), "a killed extraction caches nothing"
