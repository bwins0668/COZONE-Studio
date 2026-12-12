"""A01/B08: isolated real files, SQLite, Studio dialog and its worker."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
import hashlib
import os
from pathlib import Path
import subprocess
import threading
import time

from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QApplication
import pytest

from cozone.core import ebook_exporter as exporter
from cozone.core.ebook_ast import AnnotationItem, BookDocument, BookMetadata, ChapterNode, ExportOptions
from cozone.core.ebook_importer import import_local_ebooks
from cozone.core.ebook_store import EbookStore
from cozone.gui.studio import theme as studio_theme
from cozone.gui.studio.ebook_export_dialog import EbookExportDialog


@pytest.fixture(scope="module")
def app():
    qapp = QApplication.instance() or QApplication([])
    for name in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "seguisb.ttf"):
        font_path = Path("C:/Windows/Fonts") / name
        if font_path.is_file():
            QFontDatabase.addApplicationFont(str(font_path))
    if not qapp.styleSheet():
        qapp.setPalette(studio_theme.build_studio_palette("obsidian"))
        qapp.setStyleSheet(studio_theme.build_studio_qss("obsidian"))
    return qapp


@pytest.fixture
def store(tmp_path, app):
    db = EbookStore(base_dir=tmp_path / "db")
    try:
        yield db
    finally:
        db.close()


def _add(store, path: Path, text: str = "正文原始内容。", *, title: str | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("第一章 阅读\n" + (text + "\n") * 30, encoding="utf-8")
    (bid,) = import_local_ebooks([path], store)
    row = dict(store.get_book(bid) or {})
    if title is not None:
        store.upsert_book(
            BookMetadata(title=title, authors=tuple(row.get("authors") or ()), book_id=bid),
            source_type=str(row.get("source_type") or "local"),
            format_name=str(row.get("format_name") or path.suffix.lstrip(".") or "txt"),
            file_path=str(row.get("file_path") or path),
            file_size=int(row.get("file_size") or path.stat().st_size),
            content_sha256=str(row.get("content_sha256") or ""),
            status=str(row.get("status") or "local"),
        )
        row = dict(store.get_book(bid) or {})
    return row


def _doc(title: str = "测试", text: str = "正文内容。"):
    return BookDocument(
        BookMetadata(title),
        [ChapterNode(0, "第一章", content_text=text * 40)],
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _wait(app, predicate):
    end = time.monotonic() + 15
    while not predicate():
        assert time.monotonic() < end, "export worker timeout"
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()


def _run(app, dialog: EbookExportDialog) -> list[Path]:
    dialog.start_btn.click()
    _wait(app, lambda: dialog._worker is None)
    return dialog.exported_paths()


def _save_shot(app, widget, filename: str) -> None:
    shots_dir = os.getenv("V104_SHOTS")
    if not shots_dir:
        return
    out_dir = Path(shots_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    widget.show()
    widget.adjustSize()
    app.processEvents()
    pix = widget.grab()
    assert not pix.isNull()
    assert pix.save(str(out_dir / filename))


def _make_dir_alias(target_dir: Path, alias_dir: Path) -> None:
    try:
        os.symlink(str(target_dir), str(alias_dir), target_is_directory=True)
        return
    except OSError:
        pass
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(alias_dir), str(target_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0 and alias_dir.exists(), f"mklink /J failed: {proc.stderr or proc.stdout}"


def test_a01_import_same_dir_no_overwrite(app, tmp_path, store):
    source = tmp_path / "test.txt"
    row = _add(store, source)
    before = _sha(source)
    dlg = EbookExportDialog([row], store=store, output_dir=tmp_path, initial_format="txt")
    try:
        paths = _run(app, dlg)
        expected = tmp_path / "test (2).txt"
        assert _sha(source) == before
        assert paths == [expected]
        assert "正文原始内容。" in paths[0].read_text(encoding="utf-8")
        assert dlg.preview_output_paths() == [expected]
        _save_shot(app, dlg, "A01-same-dir-saved.png")
    finally:
        dlg.close()


def test_a01_case_difference_and_source_alias_preserve_original(app, tmp_path, store):
    real_dir = tmp_path / "real_books"
    source = real_dir / "Novel.TXT"
    row = _add(store, source, text="大小写与别名保护原文。", title="novel")
    before = _sha(source)

    # 1. Case-different output target in the same directory ("novel.txt" vs "Novel.TXT")
    dlg_case = EbookExportDialog([row], store=store, output_dir=real_dir, initial_format="txt")
    try:
        saved_case = _run(app, dlg_case)
        assert _sha(source) == before
        assert saved_case == [real_dir / "novel (2).txt"]
        assert "大小写与别名保护原文。" in saved_case[0].read_text(encoding="utf-8")
    finally:
        dlg_case.close()

    # 2. Directory junction / symlink alias pointing to real_dir
    alias_dir = tmp_path / "alias_books"
    _make_dir_alias(real_dir, alias_dir)
    dlg_alias = EbookExportDialog([row], store=store, output_dir=alias_dir, initial_format="txt")
    try:
        saved_alias = _run(app, dlg_alias)
        assert _sha(source) == before
        assert saved_alias == [alias_dir / "novel (3).txt"]
    finally:
        dlg_alias.close()

    # 3. Hardlink alias to source in another directory
    hard_dir = tmp_path / "hard_books"
    hard_dir.mkdir(parents=True, exist_ok=True)
    hard_alias = hard_dir / "novel.txt"
    os.link(source, hard_alias)
    assert _sha(hard_alias) == before

    saved_hard = exporter.export_txt(
        _doc("novel", "硬链接别名另存正文。"),
        hard_alias,
        protected_paths=[source],
    )
    assert _sha(source) == before
    assert _sha(hard_alias) == before
    assert saved_hard == hard_dir / "novel (2).txt"
    assert "硬链接别名另存正文。" in saved_hard.read_text(encoding="utf-8")


@pytest.mark.parametrize("fmt", ["txt", "epub", "pdf", "mobi", "azw3", "html", "fb2", "md", "zip"])
def test_a01_all_writers_preserve_existing_target(tmp_path, fmt, app):
    target = tmp_path / f"book.{fmt}"
    target.write_bytes(b"existing user data")
    before = _sha(target)
    opts = ExportOptions(fmt="md" if fmt == "zip" else fmt)
    saved = exporter.export_book(_doc(), target, options=opts)
    assert _sha(target) == before
    assert saved == tmp_path / f"book (2).{fmt}"
    assert saved.stat().st_size > 64
    assert set(tmp_path.iterdir()) == {target, saved}


@pytest.mark.parametrize("note_fmt", ["md", "txt", "pdf"])
def test_a01_annotations_writers_preserve_existing_target(tmp_path, note_fmt, app):
    target = tmp_path / f"notes.{note_fmt}"
    target.write_bytes(b"existing notes file")
    before = _sha(target)
    ann = AnnotationItem(
        annotation_id="a01_ann_1",
        book_id="bk_notes",
        chapter_index=0,
        chapter_title="第一章",
        quote_text="关键摘录原句",
        note_text="读书批注内容",
    )
    saved = exporter.export_annotations(
        BookMetadata("测试笔记"),
        [ann],
        target,
        fmt=note_fmt,
        options=ExportOptions(fmt=note_fmt),
    )
    assert _sha(target) == before
    assert saved == tmp_path / f"notes (2).{note_fmt}"
    assert saved.stat().st_size > 32
    assert set(tmp_path.iterdir()) == {target, saved}


def test_a01_batch_duplicate_titles_and_protect_later_inputs(app, tmp_path, store):
    ext_dir = tmp_path / "external_src"
    out_dir = tmp_path / "batch_out"
    # Book 1 comes from external_src, but its title is "shared" -> default target hits Book 2's source!
    row1 = _add(store, ext_dir / "book_one.txt", text="第一本异源同题内容。", title="shared")
    # Book 2's actual source file lives inside out_dir / "shared.txt"
    later_source = out_dir / "shared.txt"
    row2 = _add(store, later_source, text="第二本输出目录内原件内容。", title="shared")
    later_before = _sha(later_source)
    # Book 3 also shares the same title "shared"
    doc3 = _doc("shared", "第三本同批重名内容。")

    dlg = EbookExportDialog([row1, row2, doc3], store=store, output_dir=out_dir, initial_format="txt")
    try:
        paths = _run(app, dlg)
        expected = [
            out_dir / "shared (2).txt",
            out_dir / "shared (3).txt",
            out_dir / "shared (4).txt",
        ]
        assert _sha(later_source) == later_before
        assert paths == expected
        assert "第一本异源同题内容。" in paths[0].read_text(encoding="utf-8")
        assert "第二本输出目录内原件内容。" in paths[1].read_text(encoding="utf-8")
        assert "第三本同批重名内容。" in paths[2].read_text(encoding="utf-8")
    finally:
        dlg.close()


def test_a01_concurrent_publish_after_validation(tmp_path, monkeypatch):
    target = tmp_path / "race.txt"
    barrier = threading.Barrier(2, timeout=10)
    validate = exporter.validate_ebook_file

    def together(path, *args, **kw):
        validate(path, *args, **kw)
        barrier.wait()

    monkeypatch.setattr(exporter, "validate_ebook_file", together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        saved = list(pool.map(lambda s: exporter.export_txt(_doc(s), target), ["甲书", "乙书"]))
    assert len(set(saved)) == 2
    for name, path in zip(("甲书", "乙书"), saved, strict=True):
        assert name in path.read_text(encoding="utf-8")
    assert set(tmp_path.iterdir()) == set(saved)


@pytest.mark.parametrize("fault", ["validation", "full", "cancel", "swapped"])
def test_a01_rollback_only_owned_temp(tmp_path, monkeypatch, fault):
    target = tmp_path / "book.txt"
    target.write_bytes(b"untouched source")
    before = _sha(target)
    other = tmp_path / ".book.txt.other.tmp"
    other.write_bytes(b"another export")
    cancel = threading.Event()
    visited = []

    def inject(path, *_args, **_kw):
        visited.append(path)
        if fault == "validation":
            raise ValueError("校验失败")
        if fault == "full":
            raise OSError(errno.ENOSPC, "磁盘空间不足")
        if fault == "swapped":
            path.rename(tmp_path / "moved")
            path.write_bytes(b"foreign replacement")
        cancel.set()

    monkeypatch.setattr(exporter, "validate_ebook_file", inject)
    with pytest.raises((ValueError, OSError)):
        exporter.export_txt(_doc(), target, cancel=cancel.is_set)
    assert _sha(target) == before
    assert other.read_bytes() == b"another export"
    (temp,) = visited
    if fault == "swapped":
        assert temp.read_bytes() == b"foreign replacement"
    else:
        assert set(tmp_path.iterdir()) == {target, other}


@pytest.mark.parametrize("fault", ["enospc", "cancel"])
def test_a01_dialog_cancel_and_enospc_preserve_source_and_foreign_temps(
    app, tmp_path, store, monkeypatch, fault
):
    source = tmp_path / "origin.txt"
    row = _add(store, source, text="对话框异常保护原文。")
    before = _sha(source)
    foreign_tmp = tmp_path / ".origin.txt.foreign.tmp"
    foreign_tmp.write_bytes(b"foreign inflight temp")

    dlg = EbookExportDialog([row], store=store, output_dir=tmp_path, initial_format="txt")
    orig_validate = exporter.validate_ebook_file

    def _hook(path, *args, **kwargs):
        orig_validate(path, *args, **kwargs)
        if fault == "enospc":
            raise OSError(errno.ENOSPC, "磁盘空间不足")
        dlg.cancel_export()

    monkeypatch.setattr(exporter, "validate_ebook_file", _hook)
    try:
        paths = _run(app, dlg)
        assert paths == []
        assert _sha(source) == before
        assert foreign_tmp.read_bytes() == b"foreign inflight temp"
        assert set(tmp_path.iterdir()) == {tmp_path / "db", source, foreign_tmp}
    finally:
        dlg.close()


def test_a01_dialog_output_preview_updates_with_mode_format_and_dir(app, tmp_path, store):
    source = tmp_path / "preview_book.txt"
    row = _add(store, source, text="预览路径联动测试。")
    alt_dir = tmp_path / "other_out"
    alt_dir.mkdir()
    (alt_dir / "preview_book_读书笔记.md").write_text("已有笔记", encoding="utf-8")

    dlg = EbookExportDialog([row], store=store, output_dir=tmp_path, initial_format="txt")
    try:
        expected_txt = tmp_path / "preview_book (2).txt"
        assert dlg.preview_output_paths() == [expected_txt]
        assert "preview_book (2).txt" in dlg.preview_label.text()
        assert str(expected_txt) in dlg.preview_label.text()
        _save_shot(app, dlg, "A01-same-dir-preview.png")

        idx_epub = dlg.format_combo.findData("epub")
        dlg.format_combo.setCurrentIndex(idx_epub)
        app.processEvents()
        assert dlg.preview_output_paths() == [tmp_path / "preview_book.epub"]
        assert "preview_book.epub" in dlg.preview_label.text()

        dlg.mode_segment.set_current("notes", emit=True)
        dlg.output_dir_edit.setText(str(alt_dir))
        app.processEvents()
        assert dlg.preview_output_paths() == [alt_dir / "preview_book_读书笔记 (2).md"]
        assert "preview_book_读书笔记 (2).md" in dlg.preview_label.text()
    finally:
        dlg.close()


def test_b08_batch_full_export_receipts_and_retry_failed_only(app, tmp_path, store, monkeypatch):
    src_dir = tmp_path / "sources"
    out_dir = tmp_path / "out_full"
    row1 = _add(store, src_dir / "first.txt", text="第一本有效书籍正文。")
    missing_src = src_dir / "second.txt"
    row2 = _add(store, missing_src, text="第二本缺失后恢复正文。")
    missing_src.unlink()
    row3 = _add(store, src_dir / "third.txt", text="第三本有效书籍正文。")

    dlg = EbookExportDialog(
        [row1, row2, row3],
        store=store,
        output_dir=out_dir,
        initial_format="txt",
        initial_mode="full",
    )
    try:
        paths_round1 = _run(app, dlg)
        first_out = out_dir / "first.txt"
        third_out = out_dir / "third.txt"
        assert paths_round1 == [first_out, third_out]
        assert first_out.is_file() and third_out.is_file()

        receipts = dlg.book_receipts()
        assert [r.status for r in receipts] == ["succeeded", "failed", "succeeded"]
        assert receipts[0].output_path == first_out and not receipts[0].error
        assert receipts[1].output_path is None and "second" in receipts[1].error
        assert receipts[2].output_path == third_out and not receipts[2].error

        counts = dlg.receipt_counts()
        assert counts["succeeded"] == 2
        assert counts["failed"] == 1
        assert counts["cancelled"] == 0
        assert counts["succeeded"] + counts["failed"] + counts["cancelled"] == counts["total"] == 3
        assert not dlg.retry_failed_btn.isHidden() and dlg.retry_failed_btn.isEnabled()
        _save_shot(app, dlg, "B08-full-partial-failure.png")

        # Freeze timestamps & hashes of succeeded files to prove retry never rewrites them
        fixed_ns = 1_700_000_000_000_000_000
        os.utime(first_out, ns=(fixed_ns, fixed_ns))
        os.utime(third_out, ns=(fixed_ns, fixed_ns))
        first_sig = (_sha(first_out), first_out.stat().st_mtime_ns)
        third_sig = (_sha(third_out), third_out.stat().st_mtime_ns)

        # Restore missing book file and spy on export_book calls
        missing_src.write_text("第一章 阅读\n" + ("第二本缺失后恢复正文。\n" * 30), encoding="utf-8")
        called_titles: list[str] = []
        orig_export_book = exporter.export_book

        def _spy_export_book(doc, *args, **kwargs):
            called_titles.append(doc.metadata.title)
            return orig_export_book(doc, *args, **kwargs)

        monkeypatch.setattr(exporter, "export_book", _spy_export_book)

        dlg.retry_failed_btn.click()
        _wait(app, lambda: dlg._worker is None)

        second_out = out_dir / "second.txt"
        assert called_titles == ["second"]
        assert (_sha(first_out), first_out.stat().st_mtime_ns) == first_sig
        assert (_sha(third_out), third_out.stat().st_mtime_ns) == third_sig
        assert second_out.is_file()
        assert "第二本缺失后恢复正文。" in second_out.read_text(encoding="utf-8")

        assert dlg.exported_paths() == [first_out, second_out, third_out]
        receipts_after = dlg.book_receipts()
        assert [r.status for r in receipts_after] == ["succeeded", "succeeded", "succeeded"]
        counts_after = dlg.receipt_counts()
        assert counts_after["succeeded"] == 3
        assert counts_after["failed"] == 0
        assert counts_after["cancelled"] == 0
        assert counts_after["succeeded"] + counts_after["failed"] + counts_after["cancelled"] == 3
        assert dlg.retry_failed_btn.isHidden() or not dlg.retry_failed_btn.isEnabled()
        _save_shot(app, dlg, "B08-full-retry-completed.png")
    finally:
        dlg.close()


def test_b08_batch_notes_export_receipts_and_retry_failed_only(app, tmp_path, store, monkeypatch):
    src_dir = tmp_path / "notes_sources"
    out_dir = tmp_path / "out_notes"
    row1 = _add(store, src_dir / "alpha.txt", text="甲书正文。")
    row3 = _add(store, src_dir / "gamma.txt", text="丙书正文。")
    store.add_annotation(
        AnnotationItem(
            annotation_id="ann_b08_1",
            book_id=row1["book_id"],
            chapter_index=0,
            chapter_title="第一章",
            quote_text="甲书高亮摘录",
            note_text="甲书读书笔记",
        )
    )
    store.add_annotation(
        AnnotationItem(
            annotation_id="ann_b08_3",
            book_id=row3["book_id"],
            chapter_index=0,
            chapter_title="第一章",
            quote_text="丙书高亮摘录",
            note_text="丙书读书笔记",
        )
    )
    missing_entry = {"title": "乙书缺失", "book_id": "missing_b08_notes"}

    dlg = EbookExportDialog(
        [row1, missing_entry, row3],
        store=store,
        output_dir=out_dir,
        initial_format="md",
        initial_mode="notes",
    )
    try:
        paths_round1 = _run(app, dlg)
        note1 = out_dir / "alpha_读书笔记.md"
        note3 = out_dir / "gamma_读书笔记.md"
        assert paths_round1 == [note1, note3]
        assert "甲书读书笔记" in note1.read_text(encoding="utf-8")
        assert "丙书读书笔记" in note3.read_text(encoding="utf-8")

        receipts = dlg.book_receipts()
        assert [r.status for r in receipts] == ["succeeded", "failed", "succeeded"]
        assert receipts[1].output_path is None and "乙书缺失" in receipts[1].error
        counts = dlg.receipt_counts()
        assert counts["succeeded"] + counts["failed"] + counts["cancelled"] == counts["total"] == 3
        _save_shot(app, dlg, "B08-notes-partial-failure.png")

        fixed_ns = 1_700_000_500_000_000_000
        os.utime(note1, ns=(fixed_ns, fixed_ns))
        os.utime(note3, ns=(fixed_ns, fixed_ns))
        sig1 = (_sha(note1), note1.stat().st_mtime_ns)
        sig3 = (_sha(note3), note3.stat().st_mtime_ns)

        # Register the missing book + annotation in store, then retry only failed items
        beta_file = src_dir / "beta.txt"
        beta_file.write_text("第一章 阅读\n乙书正文。\n", encoding="utf-8")
        store.upsert_book(
            BookMetadata(title="乙书缺失", authors=("作者乙",), book_id="missing_b08_notes"),
            source_type="local",
            format_name="txt",
            file_path=str(beta_file),
            status="local",
        )
        store.add_annotation(
            AnnotationItem(
                annotation_id="ann_b08_2",
                book_id="missing_b08_notes",
                chapter_index=0,
                chapter_title="第一章",
                quote_text="乙书补齐摘录",
                note_text="乙书补齐笔记",
            )
        )

        called_notes: list[str] = []
        orig_export_ann = exporter.export_annotations

        def _spy_export_ann(meta, *args, **kwargs):
            called_notes.append(meta.title)
            return orig_export_ann(meta, *args, **kwargs)

        monkeypatch.setattr(exporter, "export_annotations", _spy_export_ann)

        dlg.retry_failed_btn.click()
        _wait(app, lambda: dlg._worker is None)

        note2 = out_dir / "乙书缺失_读书笔记.md"
        assert called_notes == ["乙书缺失"]
        assert (_sha(note1), note1.stat().st_mtime_ns) == sig1
        assert (_sha(note3), note3.stat().st_mtime_ns) == sig3
        assert "乙书补齐笔记" in note2.read_text(encoding="utf-8")
        assert dlg.exported_paths() == [note1, note2, note3]
        counts_after = dlg.receipt_counts()
        assert counts_after["succeeded"] == 3 and counts_after["failed"] == 0 and counts_after["cancelled"] == 0
    finally:
        dlg.close()


def test_b08_mid_batch_cancel_marks_unprocessed_and_conserves_total(app, tmp_path, store, monkeypatch):
    src_dir = tmp_path / "cancel_sources"
    out_dir = tmp_path / "cancel_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    foreign_tmp = out_dir / ".keep_other_task.tmp"
    foreign_tmp.write_bytes(b"foreign temp must survive")

    row1 = _add(store, src_dir / "b1.txt", text="第一本完成。")
    missing_b2 = src_dir / "b2.txt"
    row2 = _add(store, missing_b2, text="第二本待修复。")
    missing_b2.unlink()
    row3 = _add(store, src_dir / "b3.txt", text="第三本中途取消。")
    row4 = _add(store, src_dir / "b4.txt", text="第四本未启动。")

    dlg = EbookExportDialog([row1, row2, row3, row4], store=store, output_dir=out_dir, initial_format="txt")
    orig_validate = exporter.validate_ebook_file

    def _cancel_during_b3(path, *args, **kwargs):
        orig_validate(path, *args, **kwargs)
        if "b3.txt" in path.name:
            dlg.cancel_export()

    monkeypatch.setattr(exporter, "validate_ebook_file", _cancel_during_b3)
    try:
        paths = _run(app, dlg)
        b1_out = out_dir / "b1.txt"
        assert paths == [b1_out]
        assert foreign_tmp.read_bytes() == b"foreign temp must survive"
        assert set(out_dir.iterdir()) == {b1_out, foreign_tmp}

        receipts = dlg.book_receipts()
        assert [r.status for r in receipts] == ["succeeded", "failed", "cancelled", "cancelled"]
        assert receipts[0].output_path == b1_out
        assert receipts[1].output_path is None and receipts[1].error
        assert receipts[2].output_path is None and receipts[2].error
        assert receipts[3].output_path is None and receipts[3].error

        counts = dlg.receipt_counts()
        assert counts["succeeded"] == 1
        assert counts["failed"] == 1
        assert counts["cancelled"] == 2
        assert counts["succeeded"] + counts["failed"] + counts["cancelled"] == counts["total"] == 4

        # Retry ONLY failed item (Book 2): Book 1 must not be rewritten; cancelled Books 3 & 4 stay unprocessed
        monkeypatch.setattr(exporter, "validate_ebook_file", orig_validate)
        fixed_ns = 1_700_000_900_000_000_000
        os.utime(b1_out, ns=(fixed_ns, fixed_ns))
        b1_sig = (_sha(b1_out), b1_out.stat().st_mtime_ns)
        missing_b2.write_text("第一章 阅读\n" + ("第二本待修复。\n" * 30), encoding="utf-8")

        dlg.retry_failed_btn.click()
        _wait(app, lambda: dlg._worker is None)

        b2_out = out_dir / "b2.txt"
        assert (_sha(b1_out), b1_out.stat().st_mtime_ns) == b1_sig
        assert b2_out.is_file()
        assert dlg.exported_paths() == [b1_out, b2_out]
        receipts_after = dlg.book_receipts()
        assert [r.status for r in receipts_after] == ["succeeded", "succeeded", "cancelled", "cancelled"]
        counts_after = dlg.receipt_counts()
        assert counts_after["succeeded"] == 2
        assert counts_after["failed"] == 0
        assert counts_after["cancelled"] == 2
        assert counts_after["succeeded"] + counts_after["failed"] + counts_after["cancelled"] == 4
    finally:
        dlg.close()
