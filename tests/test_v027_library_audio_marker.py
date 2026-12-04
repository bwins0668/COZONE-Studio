"""Audio-only container identity across real files, library queries and Viewer Next."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import shutil
import struct
import subprocess
import wave

import pytest

from cozone.core import library as L


@pytest.fixture
def audio_containers(og_tmp):
    spec = importlib.util.find_spec("imageio_ffmpeg")
    assert spec is not None and spec.origin
    binaries = list((Path(spec.origin).parent / "binaries").glob("ffmpeg-*.exe"))
    assert len(binaries) == 1, "Use the one existing production FFmpeg, never install a fixture dependency"
    source = og_tmp / "synthetic.wav"
    with wave.open(str(source), "wb") as output:
        output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        output.writeframes(b"".join(struct.pack("<h", 4000 if i % 40 < 20 else -4000) for i in range(2400)))
    root = og_tmp / "downloads"
    folder = root / "sites" / "fixture.invalid" / "Creator"
    folder.mkdir(parents=True)
    marked, plain = [], []
    for index, (extension, codec) in enumerate((("webm", "libopus"), ("mp4", "aac"), ("mkv", "libopus"))):
        target = folder / f"20260101_audio_{index}.og-audio.{extension}"
        process = subprocess.run([str(binaries[0]), "-hide_banner", "-loglevel", "error", "-nostdin",
                                  "-i", str(source), "-vn", "-c:a", codec, str(target)],
                                 capture_output=True, timeout=15, check=False)
        assert process.returncode == 0, process.stderr.decode("utf-8", errors="replace")
        raw = target.read_bytes()
        assert raw[4:8] == b"ftyp" if extension == "mp4" else raw.startswith(b"\x1aE\xdf\xa3")
        marked.append(target)
        old = folder / f"20260102_video_{index}.{extension}"
        shutil.copyfile(target, old)
        plain.append(old)
    return root, marked, plain


def test_scan_marks_audio_containers_and_preserves_unmarked_legacy_classification(audio_containers, og_tmp):
    root, marked, plain = audio_containers
    lib = L.Library(og_tmp / "library.db", fts=False)
    try:
        lib.scan(root)
        assert {L.kind_of(path) for path in marked} == {"audio"}
        assert {L.kind_of(path) for path in plain} == {"video"}
        assert L.kind_of("Mixed.OG-AUDIO.WEBM") == "audio"
        assert L.kind_of("audio.og-audio.ogv") == L.kind_of("audio.og-audio.mpeg") == "audio"
        assert not L.is_indexable("unfinished.og-audio.webm.part")
        assert lib.count(kind="audio") == lib.count(kind="video") == 1
        assert lib.search(kind="audio")[0]["n_files"] == lib.search(kind="video")[0]["n_files"] == 3
        assert lib.stats()["audios"] == lib.stats()["videos"] == 3
        assert lib.search(kind="audio")[0]["first_video"] is None
        assert lib._conn().execute("PRAGMA user_version").fetchone()[0] == 5
    finally:
        lib.close()


def test_incremental_audio_marker_reclassification_keeps_existing_file_and_item_identity(audio_containers, og_tmp):
    root, marked, _plain = audio_containers
    lib = L.Library(og_tmp / "library.db", fts=False)
    try:
        record = lib.add_file(marked[0], root=root, new=True, src="synthetic-audio")
        lib.set_favorite(record["item_id"], True)
        lib.add_tags(record["item_id"], "keep")
        lib._conn().execute("UPDATE files SET kind='video' WHERE id=?", (record["file_id"],))
        lib._conn().commit()
        refreshed = lib.add_file(marked[0], root=root)
        assert refreshed["file_id"] == record["file_id"] and refreshed["item_id"] == record["item_id"]
        assert not refreshed["new_file"] and not refreshed["new_item"]
        row = lib.search(kind="audio")[0]
        assert row["favorite"] == row["is_new"] == 1 and row["tags"] == "keep"
        assert lib.count(kind="video") == 0
    finally:
        lib.close()


def test_real_marked_audio_library_viewer_next_never_decodes_or_plays(audio_containers, og_tmp, request, monkeypatch):
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtGui import QDesktopServices

    from cozone.gui import library_dialog as LD, library_previews as LP, viewer as V
    from tests import qt_helpers

    app = qt_helpers.qapp(request)
    root, marked, _plain = audio_containers
    lib = L.Library(og_tmp / "library.db", fts=False)
    for path in marked:
        lib.add_file(path, root=root)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Marked audio must not decode, play or open an external application")

    monkeypatch.setattr(V._Decoder, "request", forbidden)
    monkeypatch.setattr(QDesktopServices, "openUrl", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    dialog = LD.LibraryDialog(lib, str(root))
    try:
        assert dialog.wait_idle(10)
        dialog.kind.setCurrentIndex(dialog.kind.findData("audio"))
        dialog.refresh()
        assert dialog.wait_idle(10)
        assert len(dialog.rows) == 1 and dialog.rows[0]["kinds"] == "audio"
        row = dialog.rows[0]
        assert LP.preview_source(row) == ""
        view = dialog.open_viewer(row=row)
        assert view is not None and len(view.pages) == 3
        for index in range(3):
            view.show_file(index)
            assert view.page["kind"] == "audio" and view.player is None
            assert not view.btn_play.isEnabled() and not view.play()
            assert "音频" in view.file_info.text()
            assert not view._play_timer.isActive()
    finally:
        dialog.close()
        dialog.deleteLater()
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        lib.close()
