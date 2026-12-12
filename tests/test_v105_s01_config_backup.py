"""TDD regression & fault-injection suite for COZONE Studio v1.0.5 S01.

Covers:
1. Bidirectional browser_bridge.json & high-entropy bearer token guard (inspect, restore, export).
2. Schema 1/2/3 backward compatibility + ebook_library_state.json + comic_state.json + tasks_readonly_delta.json merge.
3. Read-only SQLite URI / busy_timeout snapshot export & transactional temp-staged restore with WAL/SHM rollback.
4. durable.atomic_export_bytes / atomic_export_text / atomic_write_json with (st_dev, st_ino) protected_paths
   rejection and owned-temp-only cleanup on failure.
"""
from __future__ import annotations

import errno
import hashlib
import inspect
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import zipfile

import pytest

from cozone.core import config_backup, durable
from cozone.core.cinema_models import CinemaItem
from cozone.core.cinema_store import CinemaStore
from cozone.core.comic_models import ComicItem
from cozone.core.comic_store import ComicStore
from cozone.core.ebook_ast import AnnotationItem, BookMetadata
from cozone.core.ebook_store import EbookStore
from cozone.core.legacy_names import LEGACY_APP_NAME
from cozone.core.models import TaskSpec
from cozone.core.music_library_store import MusicLibraryStore
from cozone.core.scheduler import DONE, PAUSED, QUEUED, TaskState


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_task_record(
    tid: str,
    url: str,
    *,
    platform: str = "youtube",
    kind: str = "single",
    status: str = QUEUED,
    out_dir: str = "",
) -> dict:
    spec = TaskSpec(id=tid, url=url, platform=platform, kind=kind, out_dir=out_dir)
    st = TaskState(spec=spec, status=status, ok=1 if status == DONE else 0)
    return st.to_dict()


# ====================================================================== 1. Bidirectional bridge & bearer token guard


def test_browser_bridge_in_forbidden_exact_names_and_excluded_from_export(tmp_path: Path) -> None:
    assert "browser_bridge.json" in config_backup._FORBIDDEN_EXACT_NAMES

    src_dir = tmp_path / "src_profile"
    src_dir.mkdir(parents=True)
    bridge_token = secrets.token_urlsafe(24)
    (src_dir / "settings.json").write_text(
        json.dumps({"theme": "paper", "max_tasks": 4, "bridge_token": bridge_token}),
        encoding="utf-8",
    )
    (src_dir / "browser_bridge.json").write_text(
        json.dumps({"token": bridge_token, "schema": 1}),
        encoding="utf-8",
    )

    cap_zip = tmp_path / "clean_capsule.zip"
    bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
    assert "browser_bridge.json" not in bundle["files"]

    with zipfile.ZipFile(cap_zip, "r") as zf:
        assert set(zf.namelist()) == {"manifest.json", "bundle.json"}
        combined = (zf.read("manifest.json") + b"\n" + zf.read("bundle.json")).decode("utf-8")
        assert "browser_bridge.json" not in combined
        assert bridge_token not in combined


def test_bidirectional_guard_rejects_browser_bridge_in_zip_and_bundle(tmp_path: Path) -> None:
    bridge_token = secrets.token_urlsafe(24)
    dst_dir = tmp_path / "untouched_dst"

    for entry_name in ("browser_bridge.json", "BROWSER_BRIDGE.JSON"):
        evil_zip = tmp_path / f"evil_{entry_name.lower()}.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr(
                "bundle.json",
                json.dumps({"app": "COZONE", "schema": 3, "files": {"settings.json": {"theme": "dark"}}}),
            )
            zf.writestr(entry_name, json.dumps({"token": bridge_token, "schema": 1}))

        with pytest.raises(ValueError):
            config_backup.inspect_backup(evil_zip)
        with pytest.raises(ValueError):
            config_backup.inspect_backup_capsule(evil_zip)
        with pytest.raises(ValueError):
            config_backup.restore_backup(evil_zip, base_dir=dst_dir)
        with pytest.raises(ValueError):
            config_backup.import_migration_capsule(evil_zip, base_dir=dst_dir)

    evil_bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "settings.json": {"theme": "dark"},
            "browser_bridge.json": {"token": bridge_token, "schema": 1},
        },
    }
    with pytest.raises(ValueError):
        config_backup.import_config_bundle(evil_bundle, base_dir=dst_dir)
    with pytest.raises(ValueError):
        config_backup.validate_export_bundle(evil_bundle)
    assert not dst_dir.exists()


def test_bidirectional_guard_rejects_high_entropy_bearer_tokens_inbound_and_outbound(tmp_path: Path) -> None:
    high_entropy_tok = "xK9pQ2mR7vL4nW8zB3cF6hJ1tY5sD0gA"
    jwt_tok = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyMTIzNDU2In0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    dst_dir = tmp_path / "dst_never_written"

    tainted_bundles = [
        {
            "app": "COZONE",
            "schema": 3,
            "files": {"settings.json": {"theme": "dark", "bearer_token": high_entropy_tok}},
        },
        {
            "app": "COZONE",
            "schema": 3,
            "files": {"live-prefs.json": {"region": "jp", "auth_header": f"Bearer {high_entropy_tok}"}},
        },
        {
            "app": "COZONE",
            "schema": 3,
            "files": {"netdisk_sources.json": {"sources": [{"id": "s1", "token": high_entropy_tok}]}},
        },
        {
            "app": "COZONE",
            "schema": 3,
            "files": {"subscriptions.json": [{"key": "s1", "note": f"jwt={jwt_tok}"}]},
        },
    ]

    for idx, tainted in enumerate(tainted_bundles):
        zpath = tmp_path / f"tainted_{idx}.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("bundle.json", json.dumps(tainted))

        with pytest.raises(ValueError):
            config_backup.inspect_backup(zpath)
        with pytest.raises(ValueError):
            config_backup.restore_backup(zpath, base_dir=dst_dir)
        with pytest.raises(ValueError):
            config_backup.import_config_bundle(tainted, base_dir=dst_dir)
        with pytest.raises(ValueError):
            config_backup.validate_export_bundle(tainted)

    # Extra renamed JSON member inside ZIP containing a high-entropy bearer token must also be rejected
    sneaky_zip = tmp_path / "sneaky_extra.zip"
    with zipfile.ZipFile(sneaky_zip, "w") as zf:
        zf.writestr("bundle.json", json.dumps({"app": "COZONE", "schema": 3, "files": {"settings.json": {"theme": "dark"}}}))
        zf.writestr("bridge_copy.json", json.dumps({"token": high_entropy_tok, "schema": 1}))
    with pytest.raises(ValueError):
        config_backup.inspect_backup(sneaky_zip)
    with pytest.raises(ValueError):
        config_backup.restore_backup(sneaky_zip, base_dir=dst_dir)

    # Outbound export validation: unredacted high-entropy bearer token in live-prefs.json blocks export cleanly
    dirty_src = tmp_path / "dirty_export_src"
    dirty_src.mkdir()
    (dirty_src / "settings.json").write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    (dirty_src / "live-prefs.json").write_text(
        json.dumps({"region": "jp", "authorization": f"Bearer {high_entropy_tok}"}),
        encoding="utf-8",
    )
    out_zip = tmp_path / "must_not_exist.zip"
    with pytest.raises(ValueError):
        config_backup.export_migration_capsule(out_zip, base_dir=dirty_src, include_sensitive=False)
    assert not out_zip.exists()
    assert not dst_dir.exists()

    # Zero false positives on legitimate SHA-256 content hashes in ebook_library_state.json
    clean_bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "ebook_library_state.json": {
                "schema": 1,
                "books": [
                    {
                        "book_id": "bk_9a8b7c6d5e4f3a2b1c0d9e8f",
                        "title": "Dune",
                        "content_sha256": hashlib.sha256(b"chapter one").hexdigest(),
                        "added_at": 1700000000.0,
                    }
                ],
            }
        },
    }
    config_backup.validate_export_bundle(clean_bundle)


# ====================================================================== 2. Schema compatibility & new DB/delta domains


def test_schema_v1_v2_v3_backward_compatibility_lossless(tmp_path: Path) -> None:
    assert config_backup.BACKUP_SCHEMA == 3
    assert config_backup.SUPPORTED_BACKUP_SCHEMAS == frozenset({1, 2, 3})

    # Schema 1 JSON (no schema key, legacy app name)
    v1_path = tmp_path / "v1.json"
    v1_path.write_text(
        json.dumps(
            {
                "app": LEGACY_APP_NAME,
                "version": "0.60.0",
                "exported_at": 1700000001,
                "files": {"settings.json": {"theme": "midnight", "max_tasks": 5}},
            }
        ),
        encoding="utf-8",
    )
    info1 = config_backup.inspect_backup(v1_path)
    assert info1["schema"] == 1
    dst1 = tmp_path / "dst1"
    res1 = config_backup.restore_backup(v1_path, base_dir=dst1)
    assert res1 == {"settings.json": 2}
    assert json.loads((dst1 / "settings.json").read_text(encoding="utf-8"))["theme"] == "midnight"

    # Schema 2 ZIP
    v2_path = tmp_path / "v2.zip"
    with zipfile.ZipFile(v2_path, "w") as zf:
        zf.writestr(
            "bundle.json",
            json.dumps(
                {
                    "app": "COZONE",
                    "schema": 2,
                    "version": "0.99.0",
                    "exported_at": 1700000002,
                    "files": {"settings.json": {"theme": "paper"}, "live_prefs.json": {"region": "jp"}},
                }
            ),
        )
    info2 = config_backup.inspect_backup(v2_path)
    assert info2["schema"] == 2
    dst2 = tmp_path / "dst2"
    res2 = config_backup.restore_backup(v2_path, base_dir=dst2)
    assert res2 == {"settings.json": 1, "live-prefs.json": 1}

    # Unsupported schema versions rejected
    for bad in (0, 4, 99, "3", True):
        with pytest.raises(ValueError, match="schema"):
            config_backup.import_config_bundle(
                {"app": "COZONE", "schema": bad, "files": {"settings.json": {"theme": "dark"}}},
                tmp_path / "bad_schema_dst",
            )
    assert not (tmp_path / "bad_schema_dst").exists()


def test_ebook_library_state_roundtrip_and_desensitization(tmp_path: Path) -> None:
    src_dir = tmp_path / "ebook_src"
    dst_dir = tmp_path / "ebook_dst"
    src_dir.mkdir(parents=True)

    estore = EbookStore(base_dir=src_dir)
    try:
        meta = BookMetadata(
            book_id="bk_dune_01",
            title="Dune",
            authors=("Frank Herbert",),
            source_id="custom_src_1",
            source_name="DemoBooks",
            cover_url="https://cdn.example.com/covers/dune.jpg?session_id=SESS_COVER_99&w=400",
            source_url="https://user:pass@books.example.com/book/dune;jsessionid=JID999?cookie=C_VAL&token=T_VAL&id=42",
            category="scifi",
            description="Desert planet epic",
        )
        bid = estore.upsert_book(
            meta,
            source_type="local",
            format_name="epub",
            file_path=r"C:\Users\alice\Documents\MyBooks\dune.epub",
            file_size=123456,
            content_sha256=hashlib.sha256(b"dune-epub-bytes").hexdigest(),
            cover_path="/home/bob/covers/dune.jpg",
            total_chapters=24,
            is_favorite=True,
        )
        estore.save_progress(
            bid,
            chapter_index=5,
            page_index=12,
            total_pages=40,
            char_offset=2048,
            scroll_ratio=0.45,
            progress_pct=27.5,
            layout_mode="single",
            zoom_factor=1.25,
            add_reading_seconds=1800,
        )
        bm_id = estore.add_bookmark(
            bid,
            chapter_index=5,
            page_index=12,
            char_offset=2048,
            title="Chapter 6 Start",
            excerpt="Fear is the mind-killer.",
        )
        ann_id = estore.add_annotation(
            AnnotationItem(
                annotation_id="ann_001",
                book_id=bid,
                chapter_index=5,
                chapter_title="Chapter 6",
                page_index=12,
                start_offset=100,
                end_offset=140,
                quote_text="Fear is the mind-killer.",
                note_text="Key motif in the novel.",
                color_key="sage",
            )
        )
        col_id = estore.create_collection("Sci-Fi Classics", icon="star", sort_order=1)
        estore.add_book_to_collection(col_id, bid)
        estore.set_pref("font_size", "18")
        estore.set_pref("paper_theme", "parchment")
        estore.set_pref("sync_api_token", "SECRET_READER_PREF_TOK")
    finally:
        estore.close()

    # Custom ebook sources + source enabled state
    (src_dir / "custom_ebook_sources.json").write_text(
        json.dumps(
            [
                {
                    "source_id": "legado_demo",
                    "bookSourceName": "Demo Legado",
                    "bookSourceUrl": "https://user:pw@books.example.org/?session=SESS_LEGADO",
                    "searchUrl": (
                        "https://books.example.org/search?q={{key}}&cookie=CK_SECRET&token=TK_SECRET,"
                        '{"headers":{"Cookie":"sid=HDR_COOKIE","Authorization":"Bearer xK9pQ2mR7vL4nW8zB3cF6hJ1tY5sD0gA","User-Agent":"COZONE"}}'
                    ),
                    "header": '{"Cookie":"TOP_COOKIE","User-Agent":"COZONE"}',
                    "loginUrl": "https://books.example.org/login",
                    "cookie": "DIRECT_COOKIE_LEAK",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (src_dir / "ebook_source_state.json").write_text(
        json.dumps({"schema": "cozone.ebook-source-state.v1", "enabled": {"legado_demo": True, "old_src": False}}),
        encoding="utf-8",
    )

    cap_zip = tmp_path / "ebook_capsule.zip"
    bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
    assert "ebook_library_state.json" in bundle["files"]

    serialized = json.dumps(bundle["files"]["ebook_library_state.json"], ensure_ascii=False)
    for leaked in (
        "SESS_COVER_99",
        "JID999",
        "C_VAL",
        "T_VAL",
        "SECRET_READER_PREF_TOK",
        "SESS_LEGADO",
        "CK_SECRET",
        "TK_SECRET",
        "HDR_COOKIE",
        "TOP_COOKIE",
        "DIRECT_COOKIE_LEAK",
        "xK9pQ2mR7vL4nW8zB3cF6hJ1tY5sD0gA",
        "alice",
        "bob",
        r"C:\Users",
        "/home/bob",
    ):
        assert leaked not in serialized, f"Leaked secret/path fragment: {leaked}"

    eb_sec = bundle["files"]["ebook_library_state.json"]
    assert eb_sec["books"][0]["file_path"] == "Documents/MyBooks/dune.epub"
    assert eb_sec["books"][0]["cover_path"] == "covers/dune.jpg"
    assert "w=400" in eb_sec["books"][0]["cover_url"]
    assert "id=42" in eb_sec["books"][0]["source_url"]
    assert "{{key}}" in eb_sec["custom_sources"][0]["searchUrl"]
    assert "loginUrl" not in eb_sec["custom_sources"][0]

    info = config_backup.inspect_backup(cap_zip)
    assert info["sections"]["ebook_library_state.json"] > 0

    restored = config_backup.restore_backup(cap_zip, base_dir=dst_dir)
    assert restored["ebook_library_state.json"] == info["sections"]["ebook_library_state.json"]

    estore2 = EbookStore(base_dir=dst_dir)
    try:
        prog = estore2.get_progress("bk_dune_01")
        assert prog is not None
        assert prog["chapter_index"] == 5
        assert prog["page_index"] == 12
        assert prog["progress_pct"] == pytest.approx(27.5)
        assert prog["layout_mode"] == "single"

        bms = estore2.list_bookmarks("bk_dune_01")
        assert len(bms) == 1 and bms[0]["bookmark_id"] == bm_id
        assert bms[0]["excerpt"] == "Fear is the mind-killer."

        anns = estore2.list_annotations("bk_dune_01")
        assert len(anns) == 1 and anns[0].annotation_id == ann_id
        assert anns[0].note_text == "Key motif in the novel."
        assert anns[0].color_key == "sage"

        cols = estore2.list_collections()
        assert len(cols) == 1 and cols[0]["name"] == "Sci-Fi Classics"
        assert estore2.get_pref("font_size") == "18"
        assert estore2.get_pref("paper_theme") == "parchment"
        assert estore2.get_pref("sync_api_token") == ""
    finally:
        estore2.close()

    restored_sources = json.loads((dst_dir / "custom_ebook_sources.json").read_text(encoding="utf-8"))
    assert len(restored_sources) == 1 and restored_sources[0]["source_id"] == "legado_demo"
    assert "{{key}}" in restored_sources[0]["searchUrl"]
    restored_state = json.loads((dst_dir / "ebook_source_state.json").read_text(encoding="utf-8"))
    assert restored_state["enabled"] == {"legado_demo": True, "old_src": False}


def test_comic_state_roundtrip_and_desensitization(tmp_path: Path) -> None:
    src_dir = tmp_path / "comic_src"
    dst_dir = tmp_path / "comic_dst"
    src_dir.mkdir(parents=True)

    cstore = ComicStore(base=src_dir)
    cstore.add(
        ComicItem(
            source="copymanga",
            id="cm_101",
            title="Star Voyage",
            cover="https://img.example.com/cm101.jpg?token=COMIC_SECRET_TOK&w=300",
            subtitle="Ch 12",
        )
    )
    cstore.save_progress("copymanga", "cm_101", "ch_12", "Chapter 12", 7, 22, "vertical", True)
    cstore.set_spread_offset("copymanga", "cm_101", True)
    cstore.set_latest_marker("copymanga", "cm_101", "ch_15")
    cstore.set_has_update("copymanga", "cm_101", True)
    cstore.set_pref("auth_token", "COMIC_PREF_SECRET")

    cap_zip = tmp_path / "comic_capsule.zip"
    bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
    assert "comic_state.json" in bundle["files"]
    raw_comic = json.dumps(bundle["files"]["comic_state.json"], ensure_ascii=False)
    assert "COMIC_SECRET_TOK" not in raw_comic
    assert "COMIC_PREF_SECRET" not in raw_comic

    info = config_backup.inspect_backup(cap_zip)
    assert info["sections"]["comic_state.json"] == 2  # 1 shelf + 1 progress

    restored = config_backup.restore_backup(cap_zip, base_dir=dst_dir)
    assert restored["comic_state.json"] == info["sections"]["comic_state.json"]

    cstore2 = ComicStore(base=dst_dir)
    assert cstore2.on_shelf("copymanga", "cm_101") is True
    shelf = cstore2.shelf()
    assert len(shelf) == 1 and shelf[0].title == "Star Voyage"
    assert "w=300" in shelf[0].cover and "COMIC_SECRET_TOK" not in shelf[0].cover
    prog = cstore2.progress("copymanga", "cm_101")
    assert prog is not None and prog.chapter == "ch_12" and prog.page == 7 and prog.pages == 22 and prog.rtl is True
    assert cstore2.spread_offset("copymanga", "cm_101") is True
    assert cstore2.latest_marker("copymanga", "cm_101") == "ch_15"
    assert cstore2.has_update("copymanga", "cm_101") is True
    assert cstore2.pref("auth_token") == ""


def test_tasks_readonly_delta_reported_in_summary_and_merged_without_dropping_queued(tmp_path: Path) -> None:
    src_dir = tmp_path / "tasks_src"
    dst_dir = tmp_path / "tasks_dst"
    src_dir.mkdir(parents=True)

    base_tasks = [
        _make_task_record("t_done_1", "https://www.youtube.com/watch?v=done1111111", status=DONE),
        _make_task_record(
            "t_q_base",
            "https://www.youtube.com/watch?v=base2222222&token=BASE_URL_SECRET",
            status=QUEUED,
            out_dir=r"C:\Users\alice\Downloads\COZONE",
        ),
        _make_task_record("t_p_base", "https://www.bilibili.com/video/BV1GJ411x7h7", platform="bilibili", status=PAUSED),
    ]
    delta_tasks = [
        # Duplicate queued URL matching t_q_base -> deduplicated, t_q_base kept
        _make_task_record("t_q_dup", "https://www.youtube.com/watch?v=base2222222", status=QUEUED),
        # Brand new queued task staged while tasks.json was read-only -> MUST NOT BE DROPPED
        _make_task_record(
            "t_q_delta_1",
            "https://www.youtube.com/watch?v=delta333333&session=DELTA_SESS_SECRET",
            status=QUEUED,
            out_dir=r"C:\Users\alice\Downloads\COZONE",
        ),
        _make_task_record(
            "t_q_delta_2",
            "https://www.bilibili.com/video/BV1xx411c7mD",
            platform="bilibili",
            status=QUEUED,
        ),
    ]
    (src_dir / "settings.json").write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    (src_dir / "tasks.json").write_text(json.dumps(base_tasks, ensure_ascii=False), encoding="utf-8")
    (src_dir / "tasks_readonly_delta.json").write_text(json.dumps(delta_tasks, ensure_ascii=False), encoding="utf-8")

    cap_zip = tmp_path / "tasks_capsule.zip"
    bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)

    summary = bundle.get("export_summary")
    assert isinstance(summary, dict)
    assert summary["tasks_readonly_delta_present"] is True
    assert summary["tasks_readonly_delta_file"] == "tasks_readonly_delta.json"
    assert summary["tasks_readonly_delta_count"] == 3
    assert summary["tasks_merged_count"] == 2
    assert summary["tasks_snapshot_count"] == 5
    assert summary["notices"]

    exported_tasks = bundle["files"]["tasks.json"]
    exported_ids = [r["spec"]["id"] for r in exported_tasks]
    assert exported_ids == ["t_done_1", "t_q_base", "t_p_base", "t_q_delta_1", "t_q_delta_2"]
    serialized_tasks = json.dumps(exported_tasks, ensure_ascii=False)
    assert "BASE_URL_SECRET" not in serialized_tasks
    assert "DELTA_SESS_SECRET" not in serialized_tasks
    assert "alice" not in serialized_tasks

    info = config_backup.inspect_backup(cap_zip)
    assert info["export_summary"]["tasks_readonly_delta_present"] is True
    assert info["sections"]["tasks.json"] == 5

    restored = config_backup.restore_backup(cap_zip, base_dir=dst_dir)
    assert restored["tasks.json"] == 5
    disk_tasks = json.loads((dst_dir / "tasks.json").read_text(encoding="utf-8"))
    assert [r["spec"]["id"] for r in disk_tasks] == ["t_done_1", "t_q_base", "t_p_base", "t_q_delta_1", "t_q_delta_2"]


def test_tasks_readonly_delta_alone_without_base_tasks_json(tmp_path: Path) -> None:
    src_dir = tmp_path / "delta_only_src"
    src_dir.mkdir(parents=True)
    delta_tasks = [
        _make_task_record("t_only_1", "https://www.youtube.com/watch?v=only1111111", status=QUEUED),
        _make_task_record("t_only_2", "https://www.youtube.com/watch?v=only2222222", status=QUEUED),
    ]
    (src_dir / "tasks_readonly_delta.json").write_text(json.dumps(delta_tasks), encoding="utf-8")

    bundle = config_backup.export_config_bundle(src_dir, include_sensitive=False)
    assert bundle["export_summary"]["tasks_readonly_delta_present"] is True
    assert bundle["export_summary"]["tasks_merged_count"] == 2
    assert [r["spec"]["id"] for r in bundle["files"]["tasks.json"]] == ["t_only_1", "t_only_2"]


# ====================================================================== 3. Read-only SQLite URI & atomic WAL rollback


def test_readonly_sqlite_uri_and_busy_timeout_snapshot_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_dir = tmp_path / "ro_snap_src"
    src_dir.mkdir(parents=True)

    # Seed all 4 SQLite stores and keep active WAL-mode writer connections open
    cstore = CinemaStore(base_dir=src_dir)
    mstore = MusicLibraryStore(src_dir / "music_library.db")
    estore = EbookStore(base_dir=src_dir)
    comic = ComicStore(base=src_dir)
    try:
        cstore.toggle_watchlist(
            CinemaItem(key="src:v1", source_id="src", source_name="S", vod_id="v1", title="Live WAL Movie")
        )
        mstore.toggle_favorite_track({"track_id": "wy:1", "title": "WAL Song", "artist": "Artist"})
        estore.upsert_book(BookMetadata(book_id="bk_wal", title="WAL Book"))
        estore.save_progress("bk_wal", chapter_index=3, progress_pct=50.0)
        comic.add(ComicItem(source="src", id="c1", title="WAL Comic", cover="", subtitle=""))

        connect_calls: list[tuple[str, bool]] = []
        busy_pragmas: list[str] = []
        orig_connect = sqlite3.connect

        class _SpyConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                object.__setattr__(self, "_inner", inner)

            @property
            def row_factory(self):
                return self._inner.row_factory

            @row_factory.setter
            def row_factory(self, val) -> None:
                self._inner.row_factory = val

            def execute(self, sql, *args, **kwargs):
                if isinstance(sql, str) and "busy_timeout" in sql.lower():
                    busy_pragmas.append(sql)
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

        def _spy_connect(database, *args, **kwargs):
            connect_calls.append((str(database), bool(kwargs.get("uri", False))))
            return _SpyConn(orig_connect(database, *args, **kwargs))

        monkeypatch.setattr(config_backup.sqlite3, "connect", _spy_connect)
        bundle = config_backup.export_config_bundle(src_dir, include_sensitive=False)

        assert "cinema_state.json" in bundle["files"]
        assert "music_library_state.json" in bundle["files"]
        assert "ebook_library_state.json" in bundle["files"]
        assert "comic_state.json" in bundle["files"]

        assert len(connect_calls) == 4
        for target_str, used_uri in connect_calls:
            assert used_uri is True, f"Expected uri=True read-only connect, got: {target_str}"
            assert "mode=ro" in target_str, f"Expected mode=ro in SQLite URI, got: {target_str}"
        assert len(busy_pragmas) >= 4
    finally:
        estore.close()
        mstore.close()
        cstore.close()


def test_restore_corrupt_zip_leaves_existing_config_and_dbs_untouched(tmp_path: Path) -> None:
    dst_dir = tmp_path / "existing_dst"
    dst_dir.mkdir(parents=True)
    settings_p = dst_dir / "settings.json"
    settings_p.write_text(json.dumps({"theme": "obsidian", "max_tasks": 3}), encoding="utf-8")

    estore = EbookStore(base_dir=dst_dir)
    try:
        estore.upsert_book(BookMetadata(book_id="bk_keep", title="Keep Me"))
        estore.save_progress("bk_keep", chapter_index=2, progress_pct=20.0)
    finally:
        estore.close()

    before_settings = _sha256(settings_p)
    before_ebook = _sha256(dst_dir / "ebook_library.db")

    corrupt_zip = tmp_path / "corrupt.zip"
    corrupt_zip.write_bytes(b"PK\x03\x04truncated-corrupt-garbage")
    with pytest.raises(ValueError):
        config_backup.restore_backup(corrupt_zip, base_dir=dst_dir)

    assert _sha256(settings_p) == before_settings
    assert _sha256(dst_dir / "ebook_library.db") == before_ebook
    assert list(dst_dir.glob("*.tmp")) == []
    assert list(dst_dir.glob(".restore-stage.*")) == []


def test_restore_simulated_oserror_rolls_back_json_and_dbs_with_wal_shm_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_dir = tmp_path / "rollback_src"
    dst_dir = tmp_path / "rollback_dst"
    src_dir.mkdir(parents=True)
    dst_dir.mkdir(parents=True)

    # Seed SOURCE capsule with "NEW" state
    (src_dir / "settings.json").write_text(json.dumps({"theme": "paper", "max_tasks": 9}), encoding="utf-8")
    es_src = EbookStore(base_dir=src_dir)
    try:
        es_src.upsert_book(BookMetadata(book_id="bk_new", title="New Book"))
        es_src.save_progress("bk_new", chapter_index=9, progress_pct=90.0)
    finally:
        es_src.close()
    cs_src = ComicStore(base=src_dir)
    cs_src.add(ComicItem(source="s", id="new_c", title="New Comic", cover="", subtitle=""))

    cap_zip = tmp_path / "new_state.zip"
    config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)

    # Seed TARGET profile with "ORIGINAL" state (including uncheckpointed WAL frames on ebook_library.db)
    (dst_dir / "settings.json").write_text(json.dumps({"theme": "obsidian", "max_tasks": 2}), encoding="utf-8")
    es_dst = EbookStore(base_dir=dst_dir)
    try:
        es_dst.upsert_book(BookMetadata(book_id="bk_orig", title="Original Book"))
        es_dst.save_progress("bk_orig", chapter_index=1, progress_pct=11.0)
    finally:
        es_dst.close()
    # Create a real uncheckpointed WAL + SHM crash snapshot on disk (with zero open file handles)
    eb_db = dst_dir / "ebook_library.db"
    eb_wal = dst_dir / "ebook_library.db-wal"
    eb_shm = dst_dir / "ebook_library.db-shm"
    raw_conn = sqlite3.connect(str(eb_db))
    try:
        raw_conn.execute("PRAGMA journal_mode=WAL")
        raw_conn.execute("PRAGMA wal_autocheckpoint=0")
        raw_conn.execute(
            "INSERT OR REPLACE INTO reader_prefs(key, value) VALUES ('wal_only_pref', 'preserve_me')"
        )
        raw_conn.commit()
        assert eb_wal.is_file() and eb_wal.stat().st_size > 0
        snap_db_bytes = eb_db.read_bytes()
        snap_wal_bytes = eb_wal.read_bytes()
        snap_shm_bytes = eb_shm.read_bytes() if eb_shm.is_file() else b""
    finally:
        raw_conn.close()
    # Reinstate uncheckpointed DB + WAL + SHM snapshot so WAL frames live exclusively in -wal
    eb_db.write_bytes(snap_db_bytes)
    eb_wal.write_bytes(snap_wal_bytes)
    if snap_shm_bytes:
        eb_shm.write_bytes(snap_shm_bytes)
    assert eb_wal.is_file() and eb_wal.read_bytes() == snap_wal_bytes

    cs_dst = ComicStore(base=dst_dir)
    cs_dst.add(ComicItem(source="s", id="orig_c", title="Original Comic", cover="", subtitle=""))

    orig_settings_bytes = (dst_dir / "settings.json").read_bytes()

    # Fault-inject OSError(ENOSPC) on the 3rd commit replace into dst_dir (after settings + ebook_library.db)
    orig_replace = os.replace
    commit_hits = 0

    def _failing_replace(src, dst):
        nonlocal commit_hits
        dst_path = Path(dst)
        if dst_path.parent == dst_dir and not dst_path.name.endswith(".bak"):
            commit_hits += 1
            if commit_hits == 3:
                raise OSError(errno.ENOSPC, "No space left on device", str(dst))
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _failing_replace)

    with pytest.raises(OSError) as exc_info:
        config_backup.restore_backup(cap_zip, base_dir=dst_dir)
    assert exc_info.value.errno == errno.ENOSPC
    assert commit_hits >= 3

    # Restore real os.replace for verification reads
    monkeypatch.setattr(os, "replace", orig_replace)

    assert (dst_dir / "settings.json").read_bytes() == orig_settings_bytes
    assert eb_wal.is_file() and eb_wal.read_bytes() == snap_wal_bytes

    es_check = EbookStore(base_dir=dst_dir)
    try:
        assert es_check.get_progress("bk_orig")["chapter_index"] == 1
        assert es_check.get_progress("bk_new") is None
        assert es_check.get_pref("wal_only_pref") == "preserve_me"
    finally:
        es_check.close()

    cs_check = ComicStore(base=dst_dir)
    assert cs_check.on_shelf("s", "orig_c") is True
    assert cs_check.on_shelf("s", "new_c") is False

    assert list(dst_dir.glob("*.tmp")) == []
    assert list(dst_dir.glob(".restore-stage.*")) == []


def test_restore_cleans_stale_wal_shm_residues_on_successful_db_replace(tmp_path: Path) -> None:
    src_dir = tmp_path / "wal_clean_src"
    dst_dir = tmp_path / "wal_clean_dst"
    src_dir.mkdir(parents=True)
    dst_dir.mkdir(parents=True)

    es_src = EbookStore(base_dir=src_dir)
    try:
        es_src.upsert_book(BookMetadata(book_id="bk_fresh", title="Fresh Book"))
        es_src.save_progress("bk_fresh", chapter_index=4, progress_pct=42.0)
    finally:
        es_src.close()

    cap_zip = tmp_path / "wal_clean.zip"
    config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)

    # Plant existing DB + corrupt/stale -wal & -shm sidecars in dst_dir
    es_old = EbookStore(base_dir=dst_dir)
    try:
        es_old.upsert_book(BookMetadata(book_id="bk_old", title="Old Book"))
    finally:
        es_old.close()
    wal_p = dst_dir / "ebook_library.db-wal"
    shm_p = dst_dir / "ebook_library.db-shm"
    wal_p.write_bytes(b"STALE_CORRUPT_WAL_RESIDUE" * 64)
    shm_p.write_bytes(b"\x00" * 32768)

    config_backup.restore_backup(cap_zip, base_dir=dst_dir)

    assert not wal_p.exists()
    assert not shm_p.exists()

    conn = sqlite3.connect(str(dst_dir / "ebook_library.db"))
    try:
        assert conn.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
    finally:
        conn.close()

    es_after = EbookStore(base_dir=dst_dir)
    try:
        prog = es_after.get_progress("bk_fresh")
        assert prog is not None and prog["chapter_index"] == 4
    finally:
        es_after.close()


# ====================================================================== 4. durable atomic export primitives


def test_durable_atomic_export_bytes_text_json_and_existing_signatures(tmp_path: Path) -> None:
    # Verify existing durable.py public API signatures are 100% unchanged
    assert list(inspect.signature(durable.atomic_write_text).parameters) == [
        "path",
        "text",
        "encoding",
        "keep_bak",
        "retries",
        "max_wait",
    ]
    assert list(inspect.signature(durable.fsync_replace).parameters) == ["tmp", "path"]
    assert list(inspect.signature(durable.read_json).parameters) == ["path", "expect", "retries", "max_wait"]
    assert list(inspect.signature(durable.set_aside).parameters) == ["path"]
    assert list(inspect.signature(durable.quarantine_corrupt_sqlite).parameters) == ["db_path"]

    # atomic_export_bytes
    bin_out = tmp_path / "out.bin"
    validated: list[Path] = []
    res_b = durable.atomic_export_bytes(bin_out, b"\x89PNG\r\n\x1a\npayload", validator=validated.append)
    assert res_b == bin_out
    assert bin_out.read_bytes() == b"\x89PNG\r\n\x1a\npayload"
    assert len(validated) == 1
    assert list(tmp_path.glob("*.tmp")) == []

    # atomic_export_text
    txt_out = tmp_path / "notes.md"
    res_t = durable.atomic_export_text(txt_out, "第一行\n第二行", encoding="utf-8", newline="\r\n")
    assert res_t == txt_out
    assert txt_out.read_bytes() == "第一行\r\n第二行".encode("utf-8")

    # atomic_write_json
    js_out = tmp_path / "state.json"
    durable.atomic_write_json(js_out, {"ok": True, "count": 3})
    assert json.loads(js_out.read_text(encoding="utf-8")) == {"ok": True, "count": 3}
    assert list(tmp_path.glob("*.tmp")) == []


def test_durable_atomic_export_rejects_same_file_and_hardlink_via_dev_ino(tmp_path: Path) -> None:
    protected = tmp_path / "source_book.epub"
    original_bytes = b"ORIGINAL_PROTECTED_EPUB_CONTENT"
    protected.write_bytes(original_bytes)

    hardlink = tmp_path / "hardlink_alias.epub"
    os.link(protected, hardlink)
    assert os.stat(protected).st_ino == os.stat(hardlink).st_ino

    with pytest.raises((PermissionError, OSError)):
        durable.atomic_export_bytes(protected, b"OVERWRITE", protected_paths=[protected])
    with pytest.raises((PermissionError, OSError)):
        durable.atomic_export_text(protected, "OVERWRITE", protected_paths=[protected])
    with pytest.raises((PermissionError, OSError)):
        durable.atomic_export_bytes(hardlink, b"OVERWRITE_VIA_HARDLINK", protected_paths=[protected])
    with pytest.raises((PermissionError, OSError)):
        durable.atomic_export_text(hardlink, "OVERWRITE_VIA_HARDLINK", protected_paths=[protected])

    assert protected.read_bytes() == original_bytes
    assert hardlink.read_bytes() == original_bytes
    assert list(tmp_path.glob("*.tmp")) == []


def test_durable_atomic_export_rejects_symlink_and_junction_protected_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_dir = tmp_path / "prot_dir"
    src_dir.mkdir()
    protected = src_dir / "master.pdf"
    original_bytes = b"%PDF-1.7\nPROTECTED_SOURCE"
    protected.write_bytes(original_bytes)

    # 1. Real Windows NTFS directory junction pointing to prot_dir (unprivileged on Windows)
    if os.name == "nt":
        import _winapi

        junc_dir = tmp_path / "junc_dir"
        _winapi.CreateJunction(str(src_dir), str(junc_dir))
        try:
            via_junction = junc_dir / "master.pdf"
            with pytest.raises((PermissionError, OSError)):
                durable.atomic_export_bytes(via_junction, b"EVIL", protected_paths=[protected])
            assert protected.read_bytes() == original_bytes
        finally:
            os.rmdir(junc_dir)

    # 2. Real OS symlink if permitted, else simulated symlink resolution via os.stat/realpath
    sym_target = tmp_path / "sym_alias.pdf"
    created_real_symlink = False
    try:
        os.symlink(protected, sym_target)
        created_real_symlink = True
    except OSError:
        created_real_symlink = False

    if created_real_symlink:
        with pytest.raises((PermissionError, OSError)):
            durable.atomic_export_text(sym_target, "EVIL", protected_paths=[protected])
        assert protected.read_bytes() == original_bytes
    else:
        orig_stat = os.stat
        prot_stat = orig_stat(protected)

        def _sim_symlink_stat(path, *args, **kwargs):
            follow = kwargs.get("follow_symlinks", True)
            if os.path.abspath(os.fspath(path)) == os.path.abspath(os.fspath(sym_target)) and follow:
                return prot_stat
            return orig_stat(path, *args, **kwargs)

        monkeypatch.setattr(durable.os, "stat", _sim_symlink_stat)
        with pytest.raises((PermissionError, OSError)):
            durable.atomic_export_text(sym_target, "EVIL", protected_paths=[protected])
        assert protected.read_bytes() == original_bytes


def test_durable_atomic_export_owned_temp_only_cleanup_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "report.txt"
    target.write_text("KEEP_ORIGINAL", encoding="utf-8")
    unrelated_tmp = tmp_path / ".unrelated_other.tmp"
    unrelated_tmp.write_text("DO_NOT_TOUCH", encoding="utf-8")

    # Case A: ENOSPC during os.replace -> removes ONLY our owned temp file
    def _enospc_replace(src, dst):
        raise OSError(errno.ENOSPC, "No space left on device", str(dst))

    monkeypatch.setattr(durable.os, "replace", _enospc_replace)
    with pytest.raises(OSError) as exc_info:
        durable.atomic_export_text(target, "NEW_CONTENT")
    assert exc_info.value.errno == errno.ENOSPC
    assert target.read_text(encoding="utf-8") == "KEEP_ORIGINAL"
    assert unrelated_tmp.is_file() and unrelated_tmp.read_text(encoding="utf-8") == "DO_NOT_TOUCH"
    assert [p.name for p in tmp_path.glob("*.tmp")] == [".unrelated_other.tmp"]

    # Case B: External replacement of temp path with different inode -> abort & DO NOT unlink swapped file
    monkeypatch.undo()
    swapped_paths: list[Path] = []

    def _swap_temp_inode(tmp_p: Path) -> None:
        swapped_paths.append(tmp_p)
        tmp_p.unlink()
        tmp_p.write_bytes(b"EXTERNAL_PROCESS_FILE")

    with pytest.raises(OSError) as swap_exc:
        durable.atomic_export_bytes(target, b"MY_EXPORT", validator=_swap_temp_inode)
    assert swap_exc.value.errno == errno.EEXIST
    assert len(swapped_paths) == 1
    assert swapped_paths[0].is_file() and swapped_paths[0].read_bytes() == b"EXTERNAL_PROCESS_FILE"
    assert target.read_text(encoding="utf-8") == "KEEP_ORIGINAL"


def test_export_migration_capsule_oserror_preserves_existing_zip_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_dir = tmp_path / "exp_src"
    src_dir.mkdir()
    (src_dir / "settings.json").write_text(json.dumps({"theme": "paper"}), encoding="utf-8")

    dest_zip = tmp_path / "existing_capsule.zip"
    config_backup.export_migration_capsule(dest_zip, base_dir=src_dir, include_sensitive=False)
    before_sha = _sha256(dest_zip)

    def _fail_replace(src, dst):
        raise OSError(errno.ENOSPC, "No space left on device", str(dst))

    monkeypatch.setattr(durable.os, "replace", _fail_replace)
    with pytest.raises(OSError):
        config_backup.export_migration_capsule(dest_zip, base_dir=src_dir, include_sensitive=False)

    assert _sha256(dest_zip) == before_sha
    assert list(tmp_path.glob("*.tmp")) == []


def test_no_owner_username_in_s01_code_and_tests() -> None:
    owner = (os.environ.get("USERNAME") or "").strip().lower()
    if len(owner) < 4:
        pytest.skip("Short or unset USERNAME")
    repo_root = Path(__file__).resolve().parents[1]
    for rel in (
        "cozone/core/config_backup.py",
        "cozone/core/durable.py",
        "tests/test_v105_s01_config_backup.py",
    ):
        text = (repo_root / rel).read_text(encoding="utf-8").lower()
        assert owner not in text, f"Owner username leaked into {rel}"
