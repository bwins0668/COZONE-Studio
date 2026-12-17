"""Regression tests for non-destructive configuration capsule export and restore."""
from contextlib import closing
import errno
import json
import os
from pathlib import Path
import sqlite3
import zipfile

import pytest

from cozone.core import config_backup as backup
from cozone.core.ebook_ast import AnnotationItem, BookMetadata, ChapterNode
from cozone.core.ebook_store import EbookStore


def _bundle(files):
    return {"app": "COZONE", "schema": 3, "files": files}


def test_restore_same_book_keeps_offline_chapters_local_paths_and_new_notes(tmp_path):
    """The capsule omits chapter bodies and redacts paths even in a same-machine round trip."""
    root = tmp_path / "library"
    book_path = root / "books" / "local.txt"
    cover_path = root / "covers" / "local.png"
    with closing(EbookStore(base_dir=root)) as store:
        bid = store.upsert_book(
            BookMetadata(book_id="local", title="Original"),
            source_type="local", file_path=str(book_path), file_size=24,
            format_name="txt", cover_path=str(cover_path), is_favorite=True,
        )
        store.save_single_chapter(bid, ChapterNode(0, "First", content_text="Offline chapter"))
        store.add_bookmark(bid, title="Old")
        collection_id = store.create_collection("Reading")
        store.add_book_to_collection(collection_id, bid)
    capsule = tmp_path / "snapshot.zip"
    bundle = backup.export_migration_capsule(capsule, base_dir=root)
    section = bundle["files"]["ebook_library_state.json"]
    assert "book_chapters" not in section
    assert section["books"][0]["file_path"] != str(book_path)

    with closing(EbookStore(base_dir=root)) as store:
        store.add_bookmark(bid, title="New")
        store.add_annotation(AnnotationItem("a1", bid, 0, note_text="Keep me"))
        store.save_progress(bid, page_index=7)
        other = store.upsert_book(BookMetadata(book_id="other", title="Other"))
        store.add_book_to_collection(collection_id, other)

    for _ in range(2):
        backup.import_migration_capsule(capsule, base_dir=root)
        with closing(EbookStore(base_dir=root)) as store:
            assert store.get_chapter(bid, 0).content_text == "Offline chapter"
            assert store.get_book(bid)["file_path"] == str(book_path)
            assert store.get_book(bid)["cover_path"] == str(cover_path)
            assert store.get_progress(bid)["page_index"] == 7
            assert sorted(b["title"] for b in store.list_bookmarks(bid)) == ["New", "Old"]
            assert [a.note_text for a in store.list_annotations(bid)] == ["Keep me"]
            assert store.list_collections()[0]["book_count"] == 2


def test_legacy_partial_book_updates_only_supplied_fields(tmp_path):
    with closing(EbookStore(base_dir=tmp_path)) as store:
        store.upsert_book(BookMetadata(book_id="x", title="Old"), is_favorite=True, total_chapters=55)
    state = {"books": [{"book_id": "x", "title": "New"}]}
    backup.import_config_bundle(_bundle({"ebook_library_state.json": state}), tmp_path)
    with closing(EbookStore(base_dir=tmp_path)) as store:
        book = store.get_book("x")
        assert book["title"] == "New"
        assert book["is_favorite"]
        assert book["total_chapters"] == 55


@pytest.mark.parametrize("problem", ["corrupt", "read_error"])
def test_existing_database_snapshot_failure_aborts_before_any_replacement(tmp_path, monkeypatch, problem):
    cfg = tmp_path / "settings.json"
    cfg.write_bytes(b'{"theme":"obsidian"}')
    db = tmp_path / backup.EBOOK_LIBRARY_DB_FILENAME
    if problem == "corrupt":
        db.write_bytes(b"unreadable database with potentially recoverable content")
    else:
        with closing(EbookStore(base_dir=tmp_path)) as store:
            store.upsert_book(BookMetadata(book_id="keep", title="Precious"))

        def fail_open(path):
            assert path == db
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(backup, "_connect_sqlite_readonly", fail_open)

    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    bundle = _bundle({
        "settings.json": {"theme": "paper"},
        "ebook_library_state.json": {"reader_prefs": {"font_size": "22"}},
    })
    with pytest.raises((OSError, ValueError), match=db.name):
        backup.import_config_bundle(bundle, tmp_path)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before
    assert not list(tmp_path.glob(".restore-stage.*"))


def test_failed_rollback_retains_the_unrestored_original(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    tasks = tmp_path / "tasks.json"
    initial = b'{"theme":"obsidian"}'
    settings.write_bytes(initial)
    tasks.write_bytes(b'[{"task_id":"keep"}]')
    original_replace = os.replace

    def interrupt_commit_and_rollback(src, dst):
        if Path(dst) == tasks or (Path(dst) == settings and "_rollback" in Path(src).parts):
            raise OSError(errno.EIO, "I/O error")
        return original_replace(src, dst)

    monkeypatch.setattr(os, "replace", interrupt_commit_and_rollback)
    bundle = _bundle({"settings.json": {"theme": "paper"}, "tasks.json": []})
    with pytest.raises(OSError, match="回滚") as exc:
        backup.import_config_bundle(bundle, tmp_path)
    assert tasks.read_bytes() == b'[{"task_id":"keep"}]'
    snapshots = list(tmp_path.rglob("json_*_settings.json"))
    assert len(snapshots) == 1
    assert snapshots[0].read_bytes() == initial
    assert str(snapshots[0].parent) in str(exc.value)


@pytest.mark.parametrize("suffix", [".zip", ".json"])
def test_export_too_large_for_restore_preserves_previous_capsule(tmp_path, monkeypatch, suffix):
    source = tmp_path / "profile"
    source.mkdir()
    dest = tmp_path / f"existing{suffix}"
    (source / "settings.json").write_text('{"theme":"paper"}', encoding="utf-8")
    backup.export_migration_capsule(dest, base_dir=source)
    previous = dest.read_bytes()
    monkeypatch.setattr(backup, "MAX_ZIP_UNCOMPRESSED_BYTES", 4096)
    (source / "settings.json").write_text(json.dumps({"large": "x" * 8192}), encoding="utf-8")
    with pytest.raises(ValueError, match="上限"):
        backup.export_migration_capsule(dest, base_dir=source)
    assert dest.read_bytes() == previous
    assert backup.inspect_backup_capsule(dest)["sections"]["settings.json"] == 1


def test_duplicate_capsule_data_rejected_before_restore(tmp_path):
    capsule = tmp_path / "ambiguous.zip"
    with zipfile.ZipFile(capsule, "w") as zf:
        zf.writestr("bundle.json", json.dumps(_bundle({"settings.json": {"theme": "paper"}})))
        with pytest.warns(UserWarning, match="Duplicate"):
            zf.writestr("bundle.json", json.dumps(_bundle({"settings.json": {"theme": "midnight"}})))
    with pytest.raises(ValueError, match="重复"):
        backup.inspect_backup_capsule(capsule)
    with pytest.raises(ValueError, match="重复"):
        backup.import_migration_capsule(capsule, base_dir=tmp_path / "new")
    assert not (tmp_path / "new").exists()

