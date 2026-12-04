"""Actual isolated library UI for audio, subtitles and documents; no external handlers."""
from __future__ import annotations

import os

import pytest
from PySide6.QtCore import QEvent, QObject, QRect, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from cozone.core.library import KIND_LABELS, Library
from cozone.gui import library_dialog as LD
from cozone.gui import library_previews as LP
from cozone.gui import viewer as V
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_external_actions(app, monkeypatch, fresh_appdata):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("Library type browsing may not start processes or external handlers")

    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("PySide6.QtGui.QDesktopServices.openUrl", forbidden)
    monkeypatch.setattr(os, "startfile", forbidden, raising=False)
    monkeypatch.setattr(os, "system", forbidden)


def _png(path):
    image = QImage(32, 24, QImage.Format_RGB32)
    image.fill(QColor("#3579c6"))
    assert image.save(str(path), "PNG")


@pytest.fixture
def library(og_tmp):
    root = og_tmp / "downloads"
    folder = root / "sites" / "podcast.invalid" / "测试作者"
    folder.mkdir(parents=True)
    for name in (
        "20260101_Audio_1.mp3", "20260101_Audio_2.flac",
        "20260102_Subtitles_1.vtt", "20260102_Subtitles_2.ass",
        "20260103_Document_1.pdf", "20260103_Document_2.epub",
        "20260105_Other_1.bin", "20260106_Mixed_1.mp3",
        "20260106_Mixed_3.vtt", "20260106_Mixed_4.pdf",
    ):
        (folder / name).write_bytes(b"isolated media-type fixture\n")
    _png(folder / "20260104_Image_1.png")
    _png(folder / "20260106_Mixed_2.png")
    lib = Library(og_tmp / "library.sqlite3", fts=False)
    lib.scan(root)
    assert lib.count() == 6 and lib.count_files() == 12
    yield lib, root
    lib.close()


def _close(dialog):
    dialog.shutdown()
    dialog.close()
    dialog.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    QApplication.processEvents()


@pytest.mark.parametrize("kind,wanted", [
    ("audio", {"Audio", "Mixed"}), ("subtitle", {"Subtitles", "Mixed"}),
    ("document", {"Document", "Mixed"}), ("other", {"Other"}),
])
def test_real_library_filters_preserve_chinese_labels_and_stats(library, kind, wanted):
    lib, root = library
    dialog = LD.LibraryDialog(lib, str(root))
    try:
        assert dialog.wait_idle(10)
        assert "音频 3" in dialog.status.text()
        assert "字幕 3" in dialog.status.text()
        assert "文档 3" in dialog.status.text()
        index = dialog.kind.findData(kind)
        assert index >= 0 and dialog.kind.itemText(index) == KIND_LABELS[kind]
        assert dialog.kind.accessibleName() == "内容类型"
        dialog.kind.setCurrentIndex(index)
        dialog.refresh()
        assert dialog.wait_idle(10)
        assert dialog.query()["kind"] == kind
        assert {row["work_id"] for row in dialog.rows} == wanted
        assert dialog.total == len(wanted)
        assert all(KIND_LABELS[kind] in LD._tooltip(row) for row in dialog.rows)
    finally:
        _close(dialog)


class RejectingLoader(QObject):
    ready = Signal(str, object)

    def __init__(self):
        super().__init__()
        self.requests = []

    def cancel_all(self):
        pass

    def request(self, key, path):
        self.requests.append((key, path))
        raise AssertionError("Non-visual library files must never enter a preview decoder")


def test_nonvisual_rows_paint_type_badges_without_loader_or_source_stat(library, monkeypatch):
    lib, _root = library
    rows = [row for row in lib.search() if row["work_id"] not in ("Mixed", "Image")]

    def no_source_probe(_path):
        raise AssertionError("Non-visual metadata must not probe a thumbnail source")

    monkeypatch.setattr(LP, "capture_source_version", no_source_probe)
    assert LP.capture_preview_versions(rows) == {}
    loader = RejectingLoader()
    model = LD._GridModel(loader)
    delegate = LD._ThumbDelegate()
    model.set_rows(rows)
    for position, row in enumerate(rows):
        index = model.index(position, 0)
        assert index.data(Qt.DecorationRole) is None
        assert index.data(LD.ROLE_STATE) == "none"
        assert LP.preview_source(row) == LD.thumb_source(row) == ""
        assert LD.type_badge(row) == KIND_LABELS[row["kinds"]]
        assert LD.placeholder_label(row)
        image = QImage(220, 240, QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        option = QStyleOptionViewItem()
        option.rect = QRect(0, 0, 220, 240)
        option.font = QApplication.font()
        option.palette = QApplication.palette()
        painter = QPainter(image)
        try:
            delegate.paint(painter, option, index)
        finally:
            painter.end()
        assert image.pixelColor(20, 20).alpha() > 0
    assert model.requested == 0 and loader.requests == []
    assert model.retry_sources([row["first_file"] for row in rows]) == 0
    model.cancel_previews()
    model.deleteLater()
    delegate.deleteLater()
    loader.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_mixed_visual_source_uses_first_video_without_touching_audio_document():
    row = {"first_file": "first.mp3", "first_video": "later.mp4", "kinds": "audio,video,document"}
    assert LP.preview_source(row) == LD.thumb_source(row) == "later.mp4"
    row["first_image"] = "cover.png"
    row["kinds"] = "image,video,audio,document"
    assert LP.preview_source(row) == LD.thumb_source(row) == "cover.png"


@pytest.mark.parametrize("kinds,filename", [
    ("audio", "speech.webm"), ("document", "misleading.mp4"), ("image,audio", "speech.webm"),
])
def test_declared_nonvisual_kind_wins_over_visual_container_extension(og_tmp, kinds, filename):
    path = og_tmp / filename
    path.write_bytes(b"typed synthetic resource; never decode")
    row = dict(id=71, first_file=str(path), first_image=None, first_video=None, kinds=kinds)
    loader = RejectingLoader()
    model = LD._GridModel(loader)
    try:
        model.set_rows([row])
        assert model.pixmap_for(row) is None
        assert LP.preview_source(row) == LD.thumb_source(row) == ""
        assert model.requested == 0 and loader.requests == []
    finally:
        model.cancel_previews()
        model.deleteLater()
        loader.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_real_viewer_next_files_stays_metadata_only_for_new_kinds(library, monkeypatch):
    lib, root = library
    requested = []
    original = V._Decoder.request

    def visual_only(self, path, kind, target, front=False):
        assert kind in ("image", "video"), "Non-visual Next page attempted decoding"
        requested.append((path, kind))
        return original(self, path, kind, target, front=front)

    monkeypatch.setattr(V._Decoder, "request", visual_only)
    dialog = LD.LibraryDialog(lib, str(root))
    try:
        assert dialog.wait_idle(10)
        row = next(row for row in dialog.rows if row["work_id"] == "Mixed")
        view = dialog.open_viewer(row=row)
        assert view is not None
        assert [page["kind"] for page in view.pages] == ["audio", "image", "subtitle", "document"]
        visited = []
        for position in range(len(view.pages)):
            view.show_file(position)
            visited.append(view.page["kind"])
            if view.page["kind"] != "image":
                assert KIND_LABELS[view.page["kind"]] in view.file_info.text()
                assert "用系统程序打开" in view.canvas.hint
                assert not view.btn_play.isEnabled()
                assert view.btn_open.isEnabled()
                assert view.player is None and not view._play_timer.isActive()
                assert view.windowTitle().startswith("内容详情")
        assert visited == ["audio", "image", "subtitle", "document"]
        assert all(kind == "image" for _path, kind in requested)
    finally:
        _close(dialog)


def test_real_audio_filter_opens_details_without_native_playback(library):
    lib, root = library
    dialog = LD.LibraryDialog(lib, str(root))
    try:
        assert dialog.wait_idle(10)
        dialog.kind.setCurrentIndex(dialog.kind.findData("audio"))
        dialog.refresh()
        assert dialog.wait_idle(10)
        row = next(row for row in dialog.rows if row["work_id"] == "Audio")
        dialog.table.selectRow(dialog.rows.index(row))
        dialog._update_buttons()
        assert dialog.btn_view.text() == "内容详情"
        menu = dialog.build_menu([row])
        assert menu.actions()[0].text() == "内容详情"
        menu.deleteLater()
        view = dialog.open_viewer(row=row)
        assert view is not None and {page["kind"] for page in view.pages} == {"audio"}
        assert view.player is None and not view.btn_play.isEnabled()
        assert not view.play()
        assert view.btn_open.isEnabled()
        assert V.ViewerDialog._media_target(dict(kind="audio", path="one.mp3", live="wrong.mp4")) == ("", False)
    finally:
        _close(dialog)
