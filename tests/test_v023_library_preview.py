"""Real PNG / real Qt-worker contracts for refreshed library previews.

These tests exercise the existing grid model and ThumbLoader together.  Only a
barrier around a *real* decode is substituted; no image or completion is faked.
All sources and caches belong to og_tmp/fresh_appdata, and no external handler
or process may be invoked.  This module was prepared without executing Qt.
"""
from __future__ import annotations

import copy
import os
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from cozone.gui import library_dialog as LD
from cozone.gui import qthreads
from cozone.gui import thumbs
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_external_actions(monkeypatch, fresh_appdata):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("PNG preview tests may not invoke a process, Shell or external handler")

    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("PySide6.QtGui.QDesktopServices.openUrl", forbidden)
    monkeypatch.setattr(os, "startfile", forbidden, raising=False)
    monkeypatch.setattr(os, "system", forbidden)


def _pump(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.002)
    return bool(predicate())


def _png(path: Path, color: str, *, width=96, height=64):
    image = QImage(width, height, QImage.Format_RGB32)
    image.fill(QColor(color))
    assert image.save(str(path), "PNG"), path
    decoded = QImage(str(path))
    assert not decoded.isNull()
    assert decoded.pixelColor(width // 2, height // 2).name() == color
    return path


def _replace_png(path: Path, color: str):
    old = path.stat()
    replacement = path.with_name(path.stem + ".replacement.png")
    _png(replacement, color, width=128, height=80)
    # A deterministic, different source version; no filesystem-clock sleep.
    stamp = old.st_mtime_ns + 2_000_000_000
    os.utime(replacement, ns=(stamp, stamp))
    os.replace(replacement, path)
    assert path.stat().st_mtime_ns != old.st_mtime_ns
    assert QImage(str(path)).pixelColor(64, 40).name() == color


def _row(path: Path):
    return dict(id=371, platform="x", author="preview-owner", work_id="preview-owned-post",
                date="20260101", caption="保留原文 <b>caption</b> & 元数据", url="https://x.com/u/status/371",
                first_image=str(path), first_file=str(path), kinds="image", n_files=1,
                size=path.stat().st_size, favorite=1, tags=["保留标签"], is_new=1,
                added_at=1_700_000_000)


def _color(pixmap):
    assert pixmap is not None and not pixmap.isNull(), "a usable refreshed preview must be delivered"
    image = pixmap.toImage()
    return image.pixelColor(image.width() // 2, image.height() // 2)


def _assert_red(pixmap):
    color = _color(pixmap)
    assert color.red() > 200 and color.blue() < 60 and color.green() < 60, color.name()


def _assert_blue(pixmap):
    color = _color(pixmap)
    assert color.blue() > 200 and color.red() < 60 and color.green() < 60, color.name()


def _refresh(model, row, mode):
    # The dialog uses a reset for an explicit refresh and update_rows for a quiet
    # same-order refresh.  The library row itself intentionally stays identical.
    getattr(model, mode)([copy.deepcopy(row)])


def _close(model, loader):
    # A failed assertion must still join the real image worker before Qt owns
    # the objects' deletion.  No hard-exit mechanism substitutes for this check.
    loader.shutdown(wait_ms=5000)
    assert _pump(lambda: not loader.running and qthreads.orphans() == 0), "preview worker did not retire"
    model.deleteLater()
    loader.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)


@pytest.mark.parametrize("refresh_mode", ["set_rows", "update_rows"], ids=["reset", "quiet"])
def test_refresh_replaces_memory_thumbnail_when_real_png_changes(og_tmp, refresh_mode):
    path = _png(og_tmp / "same-path.png", "#ef1010")
    row = _row(path)
    original = copy.deepcopy(row)
    loader = thumbs.ThumbLoader()
    model = LD._GridModel(loader)
    try:
        model.set_rows([copy.deepcopy(row)])
        assert model.pixmap_for(row) is None
        assert loader.wait_idle(5), "initial real PNG decode did not finish"
        _assert_red(model.pixmap_for(row, request=False))
        old_key = thumbs.source_key(path)
        assert thumbs.load_cached(path) is not None

        _replace_png(path, "#1010ef")
        assert thumbs.source_key(path) != old_key
        assert thumbs.load_cached(path) is None, "the existing disk freshness check already rejects the old JPEG"
        _refresh(model, row, refresh_mode)
        model.pixmap_for(row)
        assert loader.wait_idle(5), "replacement real PNG decode did not finish"
        assert row == original and model.rows == [original], "preview refresh must preserve library metadata"
        _assert_blue(model.pixmap_for(row, request=False))
    finally:
        _close(model, loader)


@pytest.mark.parametrize("refresh_mode", ["set_rows", "update_rows"], ids=["reset", "quiet"])
def test_refresh_recovers_after_broken_png_is_repaired(og_tmp, refresh_mode):
    path = og_tmp / "repaired.png"
    path.write_bytes(b"not a PNG: first real decode must fail")
    assert QImage(str(path)).isNull()
    row = _row(path)
    original = copy.deepcopy(row)
    loader = thumbs.ThumbLoader()
    model = LD._GridModel(loader)
    try:
        model.set_rows([copy.deepcopy(row)])
        assert model.pixmap_for(row) is None
        assert loader.wait_idle(5), "initial failed decode did not finish"
        assert model.state_of(row) == "failed"
        assert not thumbs.cache_path(path).exists(), "a decode failure must not create a cached image"

        _replace_png(path, "#1010ef")
        _refresh(model, row, refresh_mode)
        model.pixmap_for(row)
        assert loader.wait_idle(5), "repaired real PNG decode did not finish"
        assert row == original and model.rows == [original], "repair must not rewrite indexed metadata"
        assert model.state_of(row) == "ok", "a former failed path must recover after its source version changes"
        _assert_blue(model.pixmap_for(row, request=False))
    finally:
        _close(model, loader)


def test_cancelled_old_decode_cannot_take_over_replaced_source(og_tmp, monkeypatch):
    path = _png(og_tmp / "late.png", "#ef1010")
    row = _row(path)
    original = copy.deepcopy(row)
    decoded = threading.Event()
    release = threading.Event()
    barrier_expired = threading.Event()
    calls = []
    real_get = thumbs.get_thumbnail

    def hold_first_real_image(src, *args, **kwargs):
        image = real_get(src, *args, **kwargs)
        if str(src) == str(path):
            calls.append(None if image is None else image.pixelColor(0, 0).name())
            if len(calls) == 1:
                # Decode/cache the original PNG first.  The event synchronizes
                # the actual old QImage with replacement, not an invented result.
                decoded.set()
                if not release.wait(15):
                    barrier_expired.set()
        return image

    monkeypatch.setattr(thumbs, "get_thumbnail", hold_first_real_image)
    loader = thumbs.ThumbLoader()
    model = LD._GridModel(loader)
    try:
        model.set_rows([copy.deepcopy(row)])
        assert model.pixmap_for(row) is None
        assert _pump(decoded.is_set), "the real worker did not reach the post-decode barrier"
        assert calls == ["#ef1010"]
        assert model.pixmap_for(row, request=False) is None

        _replace_png(path, "#1010ef")
        # set_rows invokes the real loader.cancel_all, then the same path is
        # requested for the new source while the old decode remains in flight.
        model.set_rows([copy.deepcopy(row)])
        model.pixmap_for(row)
        release.set()
        assert loader.wait_idle(5), "the refreshed source did not finish after releasing the old result"
        assert not barrier_expired.is_set(), "the test barrier expired rather than being released"
        assert row == original and model.rows == [original]
        _assert_blue(model.pixmap_for(row, request=False))
    finally:
        release.set()
        _close(model, loader)
