"""Independent audit regressions for legacy disk cache and an idle worker's tail.

Actual BMP sources, JPEG cache files and the real image worker are used.  No
thumbnail function, decoded image, source version or worker result is replaced.
"""
from __future__ import annotations

import os
import time

import pytest
from PySide6.QtGui import QColor, QImage, QImageReader
from PySide6.QtWidgets import QApplication

from cozone.gui import thumbs
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _bmp(path, color):
    image = QImage(96, 64, QImage.Format_RGB32)
    image.fill(QColor(color))
    assert image.save(str(path), "BMP")
    return path


def _pump(condition, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    QApplication.processEvents()
    return condition()


def _close(loader):
    worker = loader._worker
    loader.shutdown(wait_ms=5000)
    if worker is not None:
        assert not worker.isRunning(), "the owned image worker must finish before the test leaves"
    loader.deleteLater()
    qt_helpers.flush_deferred_deletes()


def test_legacy_cache_cannot_be_relabelled_as_a_new_source_version(og_tmp, fresh_appdata):
    source = _bmp(og_tmp / "original.bmp", "#ef1010")
    original_version = thumbs.capture_source_version(source)
    original_stat = source.stat()
    original_key = thumbs.source_key(source)
    generated = thumbs.make_thumbnail(source)
    assert generated is not None and generated.pixelColor(0, 0).red() > 200

    # Recreate the old shipped cache format: valid JPEG, old freshness key, no
    # full source identity.  Its image is the actual original source decode.
    generated.setText("SourceVersion", "")
    cache = thumbs.cache_path(source)
    assert generated.save(str(cache), "JPEG", thumbs.JPEG_QUALITY)
    reader = QImageReader(str(cache))
    assert reader.text("Description") == original_key and not reader.text("SourceVersion")
    del reader

    replacement = _bmp(og_tmp / "replacement.bmp", "#1010ef")
    os.utime(replacement, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    assert replacement.stat().st_size == original_stat.st_size
    os.replace(replacement, source)
    current_version = thumbs.capture_source_version(source)
    assert source.stat().st_mtime_ns == original_stat.st_mtime_ns
    assert thumbs.source_key(source) == original_key
    assert current_version != original_version, "the actual replacement must have a different strong identity"
    assert QImage(str(source)).pixelColor(0, 0).blue() > 200

    results = []
    loader = thumbs.ThumbLoader()
    loader.result.connect(results.append)
    try:
        loader.request_preview("legacy-cache-audit", str(source))
        assert loader.wait_idle(5)
        assert len(results) == 1 and results[0].state == "ok"
        assert results[0].version == current_version
        image = results[0].image
        assert image is not None and image.pixelColor(0, 0).blue() > 200, (
            "a JPEG without original full identity must be rebuilt instead of binding its old red pixels "
            "to the replacement's new SourceVersion")
        assert image.pixelColor(0, 0).red() < 40
    finally:
        _close(loader)


def test_single_generation_idle_tail_converges_to_the_disk_cache_limit(og_tmp, fresh_appdata, monkeypatch):
    assert thumbs.CACHE_PRUNE_EVERY == 32, "keep the real default period so this tests the remainder tail"
    monkeypatch.setattr(thumbs, "CACHE_MAX_BYTES", 0)
    source = _bmp(og_tmp / "one-generation.bmp", "#1010ef")
    original_bytes = source.read_bytes()
    loader = thumbs.ThumbLoader()
    images = []
    loader.ready.connect(lambda _key, image: images.append(image))
    try:
        loader.request("idle-tail-audit", str(source))
        assert loader.wait_idle(5)
        assert len(images) == 1 and images[0] is not None
        assert loader.workers_started == 1 and loader._worker.processed == 1

        def idle():
            with loader._worker._cv:
                return loader._worker._current is None and not loader._worker._pending

        assert _pump(idle), "the actual single-generation worker did not become idle"
        assert loader.running, "do not create another worker to get its startup prune"
        assert _pump(lambda: sum(p.stat().st_size for p in thumbs.cache_dir().glob("*.jpg")) == 0), (
            "the idle tail must honor the disk limit even though it never reaches generation 32")
        assert source.read_bytes() == original_bytes, "cache maintenance must preserve the original BMP"
    finally:
        _close(loader)
