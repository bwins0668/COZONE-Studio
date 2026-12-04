"""Real isolated files and SQLite compatibility for expanded library media kinds."""
from __future__ import annotations

import hashlib
from pathlib import Path
import sqlite3

import pytest

from cozone.core import library as L


@pytest.mark.parametrize("suffix,kind", [
    (".mp3", "audio"), (".M4A", "audio"), (".flac", "audio"), (".wav", "audio"),
    (".aac", "audio"), (".ogg", "audio"), (".opus", "audio"), (".weba", "audio"),
    (".vtt", "subtitle"), (".srt", "subtitle"), (".ass", "subtitle"),
    (".ttml", "subtitle"), (".lrc", "subtitle"),
    (".pdf", "document"), (".epub", "document"), (".rtf", "document"),
    (".md", "document"), (".txt", "other"), (".log", "other"),
    (".jpg", "image"), (".mp4", "video"), (".webm", "video"), (".bin", "other"),
])
def test_finished_file_kind_is_explicit_and_unknown_text_stays_other(suffix, kind):
    assert L.kind_of("20260101_example_1" + suffix) == kind


@pytest.mark.parametrize("name", [
    ".og_done.txt", "article.txt", "app.log", "settings.ini", "capture.json", "cache.db",
    "clip.mp4.part", "clip.part-Frag17", "clip.fa.m4a", "clip.fv.m4v",
])
def test_captions_cache_and_incomplete_streams_are_not_new_library_media(name):
    assert not L.is_indexable(name)


def _file(folder: Path, name: str, size: int) -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((name.encode("utf-8") + b"\n")[:1] * size)
    return path


def _tree(root):
    folder = root / "sites" / "fixture.invalid" / "Creator"
    rows = {}
    for kind, suffix, size in (("image", ".jpg", 11), ("video", ".mp4", 23),
                               ("audio", ".wav", 31), ("subtitle", ".vtt", 17),
                               ("document", ".pdf", 29), ("other", ".bin", 7)):
        rows[kind] = _file(folder, f"20260101_{kind}_1{suffix}", size)
    rows["mixed_audio"] = _file(folder, "20260102_mixed_0.mp3", 5)
    rows["mixed_video"] = _file(folder, "20260102_mixed_1.mp4", 101)
    _file(folder, "debug.log", 19)
    _file(folder, "20260102_mixed.fa.m4a", 19)
    _file(folder, "notes.txt", 19)
    return rows


@pytest.mark.parametrize("fts", [False, True])
def test_actual_scan_filters_size_paging_usage_and_preview_source(tmp_path, fts):
    root = tmp_path / "downloads"
    paths = _tree(root)
    lib = L.Library(tmp_path / "library.db", fts=fts)
    try:
        lib.scan(root)
        assert lib.count_files() == 8 and lib.count() == 7
        stats = lib.stats()
        assert {key: stats[key] for key in ("images", "videos", "audios", "subtitles", "documents", "other")} == {
            "images": 1, "videos": 2, "audios": 2, "subtitles": 1, "documents": 1, "other": 1}
        usage = {row["name"]: row for row in lib.usage("kind")}
        assert set(usage) == {"image", "video", "audio", "subtitle", "document", "other"}
        for kind in usage:
            rows = lib.search(kind=kind)
            assert len(rows) == lib.count(kind=kind) == usage[kind]["posts"]
            assert all(row["kinds"] == kind for row in rows)
            assert sum(row["n_files"] for row in rows) == usage[kind]["files"]
            assert sum(row["size"] for row in rows) == usage[kind]["bytes"]
        first = lib.search(kind="audio", sort=L.SORT_SIZE, limit=1)
        second = lib.search(kind="audio", sort=L.SORT_SIZE, limit=1,
                            after=L.page_after(first[0], L.SORT_SIZE))
        assert len(first) == len(second) == 1 and first[0]["id"] != second[0]["id"]
        assert [first[0]["size"], second[0]["size"]] == [31, 5]
        mixed = next(row for row in lib.search() if row["work_id"] == "mixed")
        assert mixed["first_file"] == str(paths["mixed_audio"])
        assert mixed["first_image"] is None and mixed["first_video"] == str(paths["mixed_video"])
        assert lib.row(mixed["id"])["first_video"] == str(paths["mixed_video"])
        assert L.Library is not None and lib.quick_check() == "ok"
    finally:
        lib.close()


def _identities(connection):
    return dict(
        items=[tuple(row) for row in connection.execute("SELECT * FROM items ORDER BY id")],
        files=[tuple(row) for row in connection.execute(
            "SELECT id,item_id,path,size,ext,mtime FROM files ORDER BY id")],
        tags=[tuple(row) for row in connection.execute("SELECT * FROM tags ORDER BY item_id,tag")],
        schema=[tuple(row) for row in connection.execute(
            "SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")])


def test_v4_data_upgrade_preserves_identifiers_user_marks_schema_and_payload(tmp_path):
    root = tmp_path / "downloads"
    folder = root / "sites" / "audio.invalid" / "Creator"
    paths = [_file(folder, "20260101_song_1.m4a", 13), _file(folder, "20260101_song_2.mp3", 17),
             _file(folder, "20260101_song_3.lrc", 19), _file(folder, "20260101_song_4.epub", 23)]
    hashes = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    db = tmp_path / "legacy-v4.db"
    lib = L.Library(db, fts=False)
    for path in paths:
        lib.add_file(path, root=root, new=True, src="fixture-subscription")
    item = lib.search()[0]["id"]
    lib.set_favorite([item], True)
    lib.add_tags([item], "收藏,保留")
    connection = lib._conn()
    connection.execute("UPDATE files SET kind='other'")
    connection.execute("UPDATE files SET kind='video',ext='.M4A' WHERE path=?", (str(paths[0]),))
    connection.execute("PRAGMA user_version=4")
    connection.commit()
    before = _identities(connection)
    lib.close()
    reopened = L.Library(db, fts=False)
    try:
        assert reopened._conn().execute("PRAGMA user_version").fetchone()[0] == L.SCHEMA_VERSION == 5
        assert _identities(reopened._conn()) == before
        assert [row[0] for row in reopened._conn().execute("SELECT kind FROM files ORDER BY id")] == [
            "audio", "audio", "subtitle", "document"]
        row = reopened.search()[0]
        assert row["id"] == item and row["favorite"] == row["is_new"] == 1
        assert row["tags"] == "保留,收藏" and reopened.count_new() == 1
        assert reopened.stats()["audios"] == 2 and reopened.stats()["documents"] == 1
    finally:
        reopened.close()
    assert {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths} == hashes
    again = L.Library(db, fts=False)
    try:
        assert again.revision == 0 and _identities(again._conn()) == before
    finally:
        again.close()


def test_incremental_refresh_corrects_legacy_kind_without_replacing_file_row(tmp_path):
    root = tmp_path / "downloads"
    path = _file(root / "sites" / "audio.invalid" / "Creator", "20260101_song_1.m4a", 29)
    lib = L.Library(tmp_path / "library.db", fts=False)
    try:
        first = lib.add_file(path, root=root)
        lib.set_favorite([first["item_id"]], True)
        lib._conn().execute("UPDATE files SET kind='video',ext='.mp4'")
        lib._conn().commit()
        second = lib.add_file(path, root=root)
        assert second["item_id"] == first["item_id"] and second["file_id"] == first["file_id"]
        assert not second["new_file"] and not second["new_item"]
        assert tuple(lib._conn().execute("SELECT kind,ext FROM files").fetchone()) == ("audio", ".m4a")
        assert lib.search(kind="audio")[0]["favorite"] == 1 and lib.count(kind="video") == 0
    finally:
        lib.close()


def test_failed_data_reclassification_rolls_back_and_retries_without_new_schema(tmp_path):
    root = tmp_path / "downloads"
    path = _file(root / "sites" / "audio.invalid" / "Creator", "20260101_song_1.mp3", 29)
    lib = L.Library(tmp_path / "library.db", fts=False)
    try:
        lib.add_file(path, root=root)
        connection = lib._conn()
        connection.execute("UPDATE files SET kind='other'")
        connection.execute("PRAGMA user_version=4")
        connection.commit()

        def authorizer(action, table, column, database, trigger):
            return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_UPDATE and table == "files" else sqlite3.SQLITE_OK

        connection.set_authorizer(authorizer)
        lib._migrate(connection)
        connection.set_authorizer(None)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4
        assert connection.execute("SELECT kind FROM files").fetchone()[0] == "other"
        lib._migrate(connection)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 5
        assert connection.execute("SELECT kind FROM files").fetchone()[0] == "audio"
    finally:
        lib.close()
