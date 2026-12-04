"""Offline real-image boundaries for versioned previews and non-destructive checks."""
from __future__ import annotations

import copy
import os
import threading
from pathlib import Path

import pytest
from PySide6.QtGui import QColor, QImage

from cozone.core.library_preview_check import inspect_library_files
from cozone.gui import library_dialog as LD
from cozone.gui import library_previews
from cozone.gui import thumbs
from tests import qt_helpers
from tests.test_v023_library_preview import _assert_blue, _assert_red, _close, _png, _pump, _row


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def isolated_no_external_actions(monkeypatch, fresh_appdata):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("preview edge tests may not launch external handlers or processes")

    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("PySide6.QtGui.QDesktopServices.openUrl", forbidden)
    monkeypatch.setattr(os, "startfile", forbidden, raising=False)
    monkeypatch.setattr(os, "system", forbidden)


def test_known_unchanged_version_reuses_the_real_in_flight_decode(og_tmp, monkeypatch):
    path = _png(og_tmp / "unchanged.png", "#ef1010")
    row = _row(path)
    versions = library_previews.capture_preview_versions([row])
    decoded, release = threading.Event(), threading.Event()
    real = thumbs.get_thumbnail
    calls = []
    expired = threading.Event()

    def gated(src, *args, **kwargs):
        image = real(src, *args, **kwargs)
        calls.append(str(src))
        decoded.set()
        if not release.wait(15):
            expired.set()
        return image

    monkeypatch.setattr(thumbs, "get_thumbnail", gated)
    loader = thumbs.ThumbLoader()
    model = LD._GridModel(loader)
    try:
        model.set_rows([copy.deepcopy(row)])
        model._preview_refresh([row], versions)
        model.pixmap_for(row)
        assert _pump(decoded.is_set), "real decode did not reach the barrier"
        # Apply the same worker-captured version through the public mixin hook.
        # This refresh must not turn the original same-version reuse guarantee
        # into a second decode merely because its request generation advanced.
        model._preview_refresh([row], versions)
        model.pixmap_for(row)
        release.set()
        assert loader.wait_idle(5)
        assert not expired.is_set() and calls == [str(path)]
        _assert_red(model.pixmap_for(row, request=False))
    finally:
        release.set()
        _close(model, loader)


def test_explicit_retry_bypasses_a_valid_but_wrong_disk_thumbnail(og_tmp):
    path = _png(og_tmp / "retry.png", "#1010ef")
    image = thumbs.make_thumbnail(path)
    assert image is not None
    poisoned = QImage(image.size(), QImage.Format_RGB32)
    poisoned.fill(QColor("#ef1010"))
    for key in ("Description", "RequestedSize", "SourceVersion"):
        poisoned.setText(key, image.text(key))
    assert poisoned.save(str(thumbs.cache_path(path)), "JPEG")
    assert thumbs.load_cached(path).pixelColor(0, 0).red() > 200
    source_before = path.read_bytes()
    row = _row(path)
    loader = thumbs.ThumbLoader()
    model = LD._GridModel(loader)
    try:
        model.set_rows([copy.deepcopy(row)])
        model.pixmap_for(row)
        assert loader.wait_idle(5)
        _assert_red(model.pixmap_for(row, request=False))
        assert model.retry_sources([str(path), str(path), str(og_tmp / "not-indexed.png")]) == 1
        assert loader.wait_idle(5)
        _assert_blue(model.pixmap_for(row, request=False))
        assert path.read_bytes() == source_before and model.rows == [row]
        assert thumbs.load_cached(path).pixelColor(0, 0).blue() > 200
    finally:
        _close(model, loader)


def test_failed_preview_memory_is_bounded_after_real_decode_failures(og_tmp, monkeypatch):
    monkeypatch.setattr(library_previews, "FAILED_CACHE", 3)
    rows = []
    for index in range(7):
        path = og_tmp / f"broken-{index}.png"
        path.write_bytes(b"broken PNG " + str(index).encode("ascii"))
        row = _row(path)
        row["id"] += index
        rows.append(row)
    loader = thumbs.ThumbLoader()
    model = LD._GridModel(loader)
    try:
        model.set_rows(copy.deepcopy(rows))
        for row in rows:
            model.pixmap_for(row)
        assert loader.wait_idle(5)
        assert len(model._failed) == 3
        assert sum(model.state_of(row) == "failed" for row in rows) == 3
        assert sum(model.state_of(row) == "pending" for row in rows) == 4
        assert model.rows == rows
        assert not list(thumbs.cache_dir().glob("*.jpg"))
    finally:
        _close(model, loader)


def test_one_continuous_worker_prunes_actual_disk_cache_after_more_generations(og_tmp, monkeypatch):
    monkeypatch.setattr(thumbs, "CACHE_MAX_BYTES", 0)
    monkeypatch.setattr(thumbs, "CACHE_PRUNE_EVERY", 2)
    paths = [_png(og_tmp / f"cache-{index}.png", "#1010ef") for index in range(4)]
    loader = thumbs.ThumbLoader()
    delivered = []
    loader.ready.connect(lambda key, image: delivered.append((key, image is not None)))
    try:
        for index, path in enumerate(paths):
            loader.request(str(index), str(path))
        assert loader.wait_idle(5)
        assert len(delivered) == 4 and all(ok for _, ok in delivered)
        assert loader.workers_started == 1 and loader.running
        assert sum(path.stat().st_size for path in thumbs.cache_dir().glob("*.jpg")) == 0
        assert all(path.is_file() for path in paths), "cache pruning must not touch original PNGs"
    finally:
        loader.shutdown(wait_ms=5000)
        from cozone.gui import qthreads
        assert _pump(lambda: not loader.running and qthreads.orphans() == 0)
        loader.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_inspection_decodes_images_but_only_claims_readability_for_video(og_tmp, fresh_appdata):
    good = _png(og_tmp / "good.png", "#1010ef")
    bad = og_tmp / "bad.png"
    bad.write_bytes(b"not a PNG")
    video = og_tmp / "video.mp4"
    video.write_bytes(b"readable bytes are not proof of a playable video")
    missing = og_tmp / "missing.png"
    records = tuple(dict(item_id=80 + index, path=str(path), kind=kind, size=0, mtime=0)
                    for index, (path, kind) in enumerate([(good, "image"), (bad, "image"),
                                                          (video, "video"), (missing, "image")]))
    original = copy.deepcopy(records)
    source_bytes = {str(path): path.read_bytes() for path in (good, bad, video)}
    progress = []
    assert not (fresh_appdata / "thumbs").exists()
    result = inspect_library_files(records, progress=lambda *args: progress.append(args))
    assert (result.total, result.checked, result.cancelled) == (4, 4, False)
    assert (result.ok, result.decoded_images, result.readable_other) == (2, 1, 1)
    assert {(issue.item_id, issue.path, issue.state) for issue in result.issues} == {
        (81, str(bad), "decode_failed"), (83, str(missing), "missing")}
    assert result.issues_total == 2 and result.issues_truncated == 0
    assert progress == [(i + 1, 4, record["path"]) for i, record in enumerate(records)]
    assert records == original
    assert source_bytes == {path: Path(path).read_bytes() for path in source_bytes}
    assert not missing.exists() and not (fresh_appdata / "thumbs").exists()


def test_inspection_cancellation_and_issue_detail_limit_are_explicit(og_tmp, monkeypatch):
    from cozone.core import library_preview_check as checks

    records = tuple(dict(item_id=i, path=str(og_tmp / f"missing-{i}.png"), kind="image") for i in range(5))
    monkeypatch.setattr(checks, "MAX_ISSUES", 2)
    complete = inspect_library_files(records)
    assert (complete.total, complete.checked, complete.issues_total, complete.issues_truncated) == (5, 5, 5, 3)
    assert len(complete.issues) == 2
    done = []
    partial = inspect_library_files(records, cancelled=lambda: len(done) >= 1,
                                    progress=lambda *args: done.append(args))
    assert (partial.total, partial.checked, partial.cancelled) == (5, 1, True)
    assert len(partial.issues) == 1 and partial.issues_total == 1 and partial.issues_truncated == 0
