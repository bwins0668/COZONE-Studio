"""v1.3.0 S20 tests: Library Grid silent-except cleanup, <16ms instant multi-filter bar, folder relink & orphan cleanup."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import shutil
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QLabel

from cozone.core import durable, settings as _settings
from cozone.core.library import Library
from cozone.gui.qthreads import wait_orphans
from cozone.gui.studio import (
    library_lightbox as lb_mod,
    library_model as lm_mod,
    page_library as pl_mod,
)
from cozone.gui.studio.library_lightbox import LightboxOverlay
from cozone.gui.studio.library_model import (
    EXISTENCE_FILTERS,
    MEDIA_KIND_FILTERS,
    SIZE_BUCKET_FILTERS,
    SIZE_BUCKET_LARGE_MAX,
    SIZE_BUCKET_MEDIUM_MAX,
    SIZE_BUCKET_SMALL_MAX,
    StudioLibraryDelegate,
    StudioLibraryModel,
    apply_missing_file_relinks,
    apply_orphan_record_cleanup,
    classify_row_media_mask,
    classify_size_bucket,
    contrast_ratio,
    filter_library_rows,
    plan_missing_file_relinks,
    plan_orphan_record_cleanup,
)
from cozone.gui.studio.page_library import LibraryPage, _qt_is_valid
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.thumbs import ThumbLoader
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(qapp: QApplication, rounds: int = 6) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(rounds):
        qapp.processEvents()


def _wait_until(qapp: QApplication, pred, timeout_s: float = 4.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _flush(qapp, 2)
        if pred():
            return
        time.sleep(0.01)
    _flush(qapp, 4)
    assert pred()


def _make_png(path: Path, color: str = "#3a70b2", size: tuple[int, int] = (96, 72)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = QImage(size[0], size[1], QImage.Format_RGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "PNG")
    return path


def _composite_over(fg: QColor, backdrop: QColor) -> QColor:
    a = fg.alphaF()
    return QColor(
        int(round(fg.red() * a + backdrop.red() * (1.0 - a))),
        int(round(fg.green() * a + backdrop.green() * (1.0 - a))),
        int(round(fg.blue() * a + backdrop.blue() * (1.0 - a))),
    )


class _FakeSettings:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = str(out_dir)

    def bt_skip_dirs(self) -> tuple[str, ...]:
        return ()


class _FakeHost(QObject):
    library_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, lib: Library | None, out_dir: Path):
        super().__init__()
        self.library = lib
        self._lib_problem = ""
        self.s = _FakeSettings(out_dir)
        self.sched = None
        self.toasts: list[str] = []
        self.toast_requested.connect(self.toasts.append)


# ---------------------------------------------------------------------------
# 1. Zero bare `except Exception: pass`, explicit shiboken6.isValid, hex/tip/contrast
# ---------------------------------------------------------------------------

def test_zero_silent_except_pass_and_shiboken_guards_in_library_modules(app: QApplication) -> None:
    root = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio"
    for fname in ("page_library.py", "library_model.py", "library_lightbox.py"):
        src = (root / fname).read_text(encoding="utf-8")
        tree = ast.parse(src)
        silent_hits: list[int] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                is_bare_or_exc = node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
                is_pass_only = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
                if is_bare_or_exc and is_pass_only:
                    silent_hits.append(node.lineno)
        assert not silent_hits, f"Bare/silent except Exception: pass remains in {fname}: {silent_hits}"

    page_src = (root / "page_library.py").read_text(encoding="utf-8")
    assert "shiboken6" in page_src and ".isValid(" in page_src
    assert "logging.getLogger(__name__)" in page_src

    assert _qt_is_valid(None) is False
    assert _qt_is_valid(object()) is True
    lbl = QLabel("probe")
    assert _qt_is_valid(lbl) is True
    lbl.deleteLater()
    _flush(app, 6)
    assert _qt_is_valid(lbl) is False


def test_zero_hardcoded_hex_tooltips_le_20_and_wcag_contrast_both_themes(app: QApplication) -> None:
    root = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio"
    hex_pat = re.compile(r"#[0-9a-fA-F]{3,8}\b")

    for fname in ("page_library.py", "library_model.py", "library_lightbox.py"):
        src = (root / fname).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not hex_pat.search(node.value), f"Hardcoded hex literal in {fname}:{node.lineno}: {node.value!r}"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
                if node.args and isinstance(node.args[-1], ast.Constant) and isinstance(node.args[-1].value, str):
                    tip = node.args[-1].value
                    assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip > 20 chars in {fname}:{node.lineno}: {tip!r}"

    prev_theme = studio_theme.name
    dl = StudioLibraryDelegate()
    lb = LightboxOverlay()
    try:
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=app, reduced_motion=True)
            pal = dl.theme_palette()
            # Soft Sand / Obsidian card surfaces >= 4.5:1
            for bg in (pal.card_bg, pal.card_hover_bg, pal.card_sel_bg):
                assert contrast_ratio(pal.text, bg) >= 4.5
                assert contrast_ratio(pal.muted, bg) >= 4.5
                assert contrast_ratio(pal.tag_fg, bg) >= 4.5

            # Lightbox HUD bar labels & buttons >= 4.5:1
            lb.apply_theme()
            hud_eff = _composite_over(lb._media_bar.hud_fill_color(), QColor(studio_theme.token("card")))
            assert contrast_ratio(QColor(studio_theme.token("text")), hud_eff) >= 4.5
            assert contrast_ratio(QColor(studio_theme.token("muted")), hud_eff) >= 4.5
    finally:
        lb.shutdown()
        lb.close()
        lb.deleteLater()
        studio_theme.apply(prev_theme, app=app, reduced_motion=True)
        _flush(app)


# ---------------------------------------------------------------------------
# 2. <16ms In-Memory Multi-Dimension Filtering on 2,500+ Items
# ---------------------------------------------------------------------------

def _build_synthetic_rows(count: int = 2500) -> tuple[list[dict], dict[str, bool]]:
    kinds_spec = [
        ("video", ".mp4", "video"),
        ("audio", ".flac", "audio"),
        ("image", ".png", "image"),
        ("ebook", ".epub", "document"),
        ("archive", ".zip", "other"),
    ]
    sizes_spec = [
        ("small", 2 * 1024 * 1024),
        ("medium", 42 * 1024 * 1024),
        ("large", 320 * 1024 * 1024),
        ("huge", 2 * 1024 * 1024 * 1024),
    ]
    rows: list[dict] = []
    exists_map: dict[str, bool] = {}
    for i in range(count):
        mk_key, ext, db_kind = kinds_spec[i % len(kinds_spec)]
        _sb_key, sz = sizes_spec[(i // len(kinds_spec)) % len(sizes_spec)]
        local_ok = (i % 4) != 0  # 75% exists, 25% missing
        fpath = f"D:/mock_lib/p{i % 5}/author_{i % 30}/20260101_W{i:05d}_1{ext}"
        exists_map[fpath] = local_ok
        rows.append(
            {
                "id": i + 1,
                "work_id": f"W{i:05d}",
                "platform": "bilibili",
                "author": f"Author{i % 30}",
                "caption": f"Sample {mk_key} #{i}",
                "kinds": db_kind,
                "first_file": fpath,
                "first_image": fpath if mk_key == "image" else None,
                "first_video": fpath if mk_key == "video" else None,
                "size": sz,
                "n_files": 1,
                "favorite": 1 if (i % 7 == 0) else 0,
                "is_new": 0,
                "tags": "",
            }
        )
    return rows, exists_map


def test_instant_multi_filter_under_16ms_on_2500_items(app: QApplication, monkeypatch) -> None:
    rows, exists_map = _build_synthetic_rows(2500)
    assert classify_size_bucket(SIZE_BUCKET_SMALL_MAX - 1) == "small"
    assert classify_size_bucket(SIZE_BUCKET_SMALL_MAX) == "medium"
    assert classify_size_bucket(SIZE_BUCKET_MEDIUM_MAX) == "large"
    assert classify_size_bucket(SIZE_BUCKET_LARGE_MAX) == "huge"
    assert classify_row_media_mask(rows[3]) != 0  # .epub
    assert classify_row_media_mask(rows[4]) != 0  # .zip

    loader = ThumbLoader()
    model = StudioLibraryModel(loader)
    try:
        model.set_defer_thumb_requests(True)
        for p, ok in exists_map.items():
            model.set_file_exists_cached(p, ok)
        model.reset_rows(rows, has_more=False)
        assert model.rowCount() == 2500
        assert model.source_row_count() == 2500

        # Ensure ZERO filesystem I/O occurs during in-memory filtering
        def _forbid_fs(*_args, **_kwargs):
            raise AssertionError("In-memory multi-filter must perform zero filesystem I/O")

        monkeypatch.setattr(os.path, "exists", _forbid_fs)
        monkeypatch.setattr(os.path, "isfile", _forbid_fs)
        monkeypatch.setattr(os, "stat", _forbid_fs)

        # Warm up + verify exact counts & <16ms wall-clock budget across all dimensions
        queries = [
            dict(media_kind="video", size_bucket="all", existence="all"),
            dict(media_kind="audio", size_bucket="all", existence="all"),
            dict(media_kind="image", size_bucket="all", existence="all"),
            dict(media_kind="ebook", size_bucket="all", existence="all"),
            dict(media_kind="archive", size_bucket="all", existence="all"),
            dict(media_kind="video", size_bucket="large", existence="exists"),
            dict(media_kind="archive", size_bucket="huge", existence="missing"),
            dict(media_kind="all", size_bucket="medium", existence="missing"),
            dict(media_kind="all", size_bucket="all", existence="all"),
        ]
        for q in queries:
            expected = filter_library_rows(
                rows,
                media_kind=q["media_kind"],
                size_bucket=q["size_bucket"],
                existence=q["existence"],
                exists_lookup=exists_map.get,
            )
            t0 = time.perf_counter()
            matched = model.set_filters(**q)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert matched == len(expected) == model.rowCount(), f"Mismatch for {q}"
            assert model.last_filter_ms < 16.0, f"Filter compute exceeded 16ms ({model.last_filter_ms:.2f}ms) for {q}"
            assert elapsed_ms < 16.0, f"Model reset + filter exceeded 16ms ({elapsed_ms:.2f}ms) for {q}"
    finally:
        monkeypatch.undo()
        model.shutdown()
        loader.shutdown(wait_ms=400)
        _flush(app)


def test_library_page_instant_filter_bar_ui_and_zero_sql_roundtrip(
    app: QApplication, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app")
    dl = tmp_path / "downloads"
    lib = Library(tmp_path / "app" / "library.db")

    f_vid = dl / "bilibili" / "CreatorA" / "20260401_VID1_1.mp4"
    f_aud = dl / "bilibili" / "CreatorA" / "20260402_AUD1_1.flac"
    f_img = _make_png(dl / "pixiv" / "ArtistB" / "20260403_IMG1_1.png")
    f_ebk = dl / "sites" / "books.invalid" / "AuthorC" / "20260404_EBK1_1.epub"
    f_arc = dl / "sites" / "pack.invalid" / "AuthorD" / "20260405_ARC1_1.zip"
    f_gone = dl / "bilibili" / "CreatorE" / "20260406_GONE1_1.mp4"

    for p, payload in (
        (f_vid, b"\x00\x00\x00\x18ftypmp42" + b"v" * 2048),
        (f_aud, b"fLaC" + b"a" * 1024),
        (f_ebk, b"PK\x03\x04" + b"e" * 1024),
        (f_arc, b"PK\x03\x04" + b"z" * 1024),
        (f_gone, b"\x00\x00\x00\x18ftypmp42" + b"g" * 512),
    ):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)

    for p in (f_vid, f_aud, f_img, f_ebk, f_arc, f_gone):
        assert lib.add_file(p, root=dl) is not None

    # Adjust stored file sizes in SQLite so each size bucket is exercised cleanly
    with lib._wlock:
        c = lib._conn()
        with c:
            c.execute("UPDATE files SET size = ? WHERE path = ?", (25 * 1024 * 1024, str(f_vid)))
            c.execute("UPDATE files SET size = ? WHERE path = ?", (250 * 1024 * 1024, str(f_arc)))
            c.execute("UPDATE files SET size = ? WHERE path = ?", (1500 * 1024 * 1024, str(f_gone)))
        lib.revision += 1

    # Remove f_gone from disk to exercise local-existence filter
    f_gone.unlink()

    host = _FakeHost(lib, dl)
    page = LibraryPage(host)
    try:
        page.refresh()
        assert page.model.rowCount() == 6
        assert [k for k, _lbl in MEDIA_KIND_FILTERS] == ["all", "video", "audio", "image", "ebook", "archive"]
        assert set(page.media_kind_buttons.keys()) == {"all", "video", "audio", "image", "ebook", "archive"}
        assert page.size_bucket_cb.count() == len(SIZE_BUCKET_FILTERS)
        assert page.existence_cb.count() == len(EXISTENCE_FILTERS)

        # Spy on lib.search to prove instant filter bar performs ZERO SQLite queries
        sql_calls: list[dict] = []
        orig_search = lib.search

        def _spy_search(*a, **kw):
            sql_calls.append(kw)
            return orig_search(*a, **kw)

        monkeypatch.setattr(lib, "search", _spy_search)

        page.media_kind_buttons["ebook"].click()
        assert [r["work_id"] for r in page.model.rows] == ["EBK1"]
        assert page.instant_filter_reset_btn.isVisible() or not page.instant_filter_reset_btn.isHidden()

        page.media_kind_buttons["archive"].click()
        assert [r["work_id"] for r in page.model.rows] == ["ARC1"]

        page.media_kind_buttons["video"].click()
        assert {r["work_id"] for r in page.model.rows} == {"VID1", "GONE1"}

        # Combine video + medium size bucket -> only VID1 (25MB)
        page.size_bucket_cb.setCurrentIndex(page.size_bucket_cb.findData("medium"))
        assert [r["work_id"] for r in page.model.rows] == ["VID1"]

        # Switch to all kinds + all sizes + missing existence -> triggers background probe -> only GONE1
        page.media_kind_buttons["all"].click()
        page.size_bucket_cb.setCurrentIndex(0)
        page.existence_cb.setCurrentIndex(page.existence_cb.findData("missing"))
        _wait_until(app, lambda: [r["work_id"] for r in page.model.rows] == ["GONE1"])

        # Switch to local exists -> 5 surviving items
        page.existence_cb.setCurrentIndex(page.existence_cb.findData("exists"))
        _wait_until(app, lambda: page.model.rowCount() == 5)
        assert "GONE1" not in {r["work_id"] for r in page.model.rows}

        # Reset filter bar -> back to all 6 items, still ZERO SQLite calls!
        page.instant_filter_reset_btn.click()
        assert page.model.rowCount() == 6
        assert sql_calls == [], f"Instant filter bar unexpectedly executed SQLite search: {sql_calls}"
    finally:
        monkeypatch.undo()
        page.shutdown()
        page.close()
        page.deleteLater()
        lib.close_all()
        _flush(app)
        assert wait_orphans(timeout_ms=3000) is True


# ---------------------------------------------------------------------------
# 3. Safe Batch Missing-File Folder Relink (Filename + Exact Byte Size, Dry-Run)
# ---------------------------------------------------------------------------

def test_plan_missing_file_relinks_filename_exact_size_dry_run_and_ambiguity(tmp_path: Path) -> None:
    new_root = tmp_path / "relocated_drive"
    (new_root / "videos").mkdir(parents=True)
    (new_root / "art").mkdir(parents=True)
    (new_root / "dup_a").mkdir(parents=True)
    (new_root / "dup_b").mkdir(parents=True)
    (new_root / "books").mkdir(parents=True)

    f_clip = new_root / "videos" / "20260401_CLIP1_1.mp4"
    f_clip.write_bytes(b"V" * 128)

    f_cover = new_root / "art" / "cover_art.png"
    f_cover.write_bytes(b"P" * 64)

    f_mismatch = new_root / "art" / "wrong_size.jpg"
    f_mismatch.write_bytes(b"X" * 205)  # expected 200 -> MUST NOT match

    (new_root / "dup_a" / "shared.mp3").write_bytes(b"M" * 96)
    (new_root / "dup_b" / "shared.mp3").write_bytes(b"N" * 96)  # same name + exact 96 bytes -> ambiguous

    (new_root / "books" / "collide.epub").write_bytes(b"E" * 80)  # two missing records want this single file

    missing_items = [
        {"item_id": 1, "file_id": 11, "path": "Z:/old/v/20260401_CLIP1_1.mp4", "size": 128},
        {"item_id": 2, "file_id": 12, "path": "Z:/old/a/COVER_ART.PNG", "size": 64},
        {"item_id": 3, "file_id": 13, "path": "Z:/old/a/wrong_size.jpg", "size": 200},
        {"item_id": 4, "file_id": 14, "path": "Z:/old/m/shared.mp3", "size": 96},
        {"item_id": 5, "file_id": 15, "path": "Z:/old/b1/collide.epub", "size": 80},
        {"item_id": 6, "file_id": 16, "path": "Z:/old/b2/collide.epub", "size": 80},
        {"item_id": 7, "file_id": 17, "path": "Z:/old/z/missing_forever.zip", "size": 512},
    ]

    plan = plan_missing_file_relinks(missing_items, new_root)
    assert plan.dry_run is True
    assert plan.invalid_root is False
    assert plan.total_missing == 7

    matched_by_id = {m.item_id: m for m in plan.matched}
    assert set(matched_by_id.keys()) == {1, 2}
    assert Path(matched_by_id[1].new_path) == f_clip
    assert Path(matched_by_id[2].new_path) == f_cover

    amb_by_id = {s.item_id: s for s in plan.ambiguous}
    assert set(amb_by_id.keys()) == {4, 5, 6}
    assert amb_by_id[4].reason == "multiple_candidates" and len(amb_by_id[4].candidates) == 2
    assert amb_by_id[5].reason == "target_collision"
    assert amb_by_id[6].reason == "target_collision"

    unm_by_id = {s.item_id: s for s in plan.unmatched}
    assert set(unm_by_id.keys()) == {3, 7}
    assert unm_by_id[3].reason == "size_mismatch"
    assert unm_by_id[7].reason == "not_found"

    txt = plan.summary_text()
    assert "预检完成" in txt
    assert "可安全重链 2 个" in txt
    assert "冲突跳过 3 个" in txt
    assert "未匹配 2 个" in txt

    # Invalid root returns a safe dry-run plan without raising
    bad_plan = plan_missing_file_relinks(missing_items, tmp_path / "does_not_exist")
    assert bad_plan.invalid_root is True
    assert bad_plan.matched == ()
    assert len(bad_plan.unmatched) == 7


def test_apply_missing_file_relinks_preserves_metadata_and_creates_backup(
    app: QApplication, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app")
    old_root = tmp_path / "old_downloads"
    new_root = tmp_path / "new_downloads"
    lib = Library(tmp_path / "app" / "library.db")

    p1 = _make_png(old_root / "pixiv" / "Alice" / "20260401_REL1_1.png", color="#2266aa")
    p2 = old_root / "bilibili" / "Bob" / "20260402_REL2_1.mp4"
    p2.parent.mkdir(parents=True, exist_ok=True)
    p2.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"b" * 333)
    p3 = old_root / "bilibili" / "Carl" / "20260403_GONE3_1.mp4"
    p3.parent.mkdir(parents=True, exist_ok=True)
    p3.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"c" * 444)

    r1 = lib.add_file(p1, root=old_root)
    r2 = lib.add_file(p2, root=old_root)
    r3 = lib.add_file(p3, root=old_root)
    assert r1 and r2 and r3

    lib.set_favorite([r1["item_id"]], on=True)
    lib.add_tags([r1["item_id"]], ["精选", "归档"])
    lib.mark_new([r2["item_id"]], src="sub:bob")

    # Relocate p1 & p2 to new_root; delete p3
    moved_p1 = new_root / "pixiv" / "Alice" / p1.name
    moved_p2 = new_root / "moved_videos" / "Bob" / p2.name
    moved_p1.parent.mkdir(parents=True, exist_ok=True)
    moved_p2.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(p1), str(moved_p1))
    shutil.move(str(p2), str(moved_p2))
    p3.unlink()

    host = _FakeHost(lib, old_root)
    page = LibraryPage(host)
    try:
        # 1) Dry-run leaves DB untouched
        plan, dry_receipt = page.relink_missing_files(new_root, apply=False)
        assert dry_receipt is None
        assert len(plan.matched) == 2
        assert len(plan.unmatched) == 1
        assert Path(lib.files_of(r1["item_id"])[0]["path"]) == p1

        # 2) Apply updates DB transactionally, creates backup, preserves favorite/tags/is_new
        plan2, receipt = page.relink_missing_files(new_root, apply=True)
        assert receipt is not None
        assert receipt["relinked_files"] == 2
        assert receipt["relinked_items"] == 2
        assert receipt["skipped"] == 1
        assert receipt["conflicts"] == 0
        assert receipt["backup"] and Path(receipt["backup"]).is_file()

        row1 = lib.row(r1["item_id"])
        row2 = lib.row(r2["item_id"])
        assert row1 is not None and Path(row1["first_file"]) == moved_p1
        assert Path(row1["folder"]) == moved_p1.parent
        assert int(row1["favorite"]) == 1
        assert set(lib.tags_of(r1["item_id"])) == {"精选", "归档"}

        assert row2 is not None and Path(row2["first_file"]) == moved_p2
        assert Path(row2["folder"]) == moved_p2.parent
        assert int(row2["is_new"]) == 1
        assert lib.new_counts().get("sub:bob") == 1
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        lib.close_all()
        _flush(app)


# ---------------------------------------------------------------------------
# 4. Safe Orphan-Record Cleanup (Dry-Run + Dangling Empty Items, Zero Disk Deletes)
# ---------------------------------------------------------------------------

def test_safe_orphan_record_cleanup_dry_run_and_dangling_items_never_deletes_files(
    app: QApplication, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app")
    dl = tmp_path / "downloads"
    lib = Library(tmp_path / "app" / "library.db")

    keep_1 = _make_png(dl / "pixiv" / "A" / "20260401_KEEP1_1.png")
    keep_2 = _make_png(dl / "pixiv" / "A" / "20260402_KEEP2_1.png")
    stale_1 = _make_png(dl / "pixiv" / "B" / "20260403_STALE1_1.png")

    for p in (keep_1, keep_2, stale_1):
        assert lib.add_file(p, root=dl) is not None

    keep_bytes = {p: p.read_bytes() for p in (keep_1, keep_2)}
    keep_idents = {p: durable._file_identity(p) for p in (keep_1, keep_2)}

    # Externally remove stale_1 and inject a dangling empty item row (0 rows in files)
    stale_1.unlink()
    with lib._wlock:
        c = lib._conn()
        with c:
            c.execute(
                "INSERT INTO items(platform, author, work_id, date, url, caption, folder, added_at) "
                "VALUES ('pixiv', 'Ghost', 'DANGLING1', '20260404', '', 'orphan', ?, 1000.0)",
                (str(dl / "pixiv" / "Ghost"),),
            )
        lib.revision += 1

    host = _FakeHost(lib, dl)
    page = LibraryPage(host)
    try:
        def _forbid_delete(*args, **kwargs):
            raise AssertionError(f"Orphan cleanup must NEVER delete real files on disk: {args}")

        monkeypatch.setattr(os, "unlink", _forbid_delete)
        monkeypatch.setattr(os, "remove", _forbid_delete)
        monkeypatch.setattr(Path, "unlink", _forbid_delete)
        monkeypatch.setattr(pl_mod.trash, "trash_posts", _forbid_delete)

        # Dry-run inspects both missing-file item AND dangling empty item without mutating DB
        plan = plan_orphan_record_cleanup(lib)
        assert len(plan.missing_files) == 1
        assert len(plan.orphan_item_ids) == 1
        assert len(plan.dangling_empty_item_ids) == 1
        dry = page.clean_missing_records(dry_run=True)
        assert dry["dry_run"] == 1
        assert dry["items"] == 2
        assert dry["dangling_items"] == 1
        assert len(lib.item_ids()) == 4  # unchanged after dry-run (3 with files + 1 dangling)

        # Apply cleanup -> removes both stale_1 item & dangling item, zero disk deletions
        res = page.clean_missing_records()
        assert res["items"] == 2
        assert res["files"] == 1
        assert len(lib.item_ids()) == 2
        assert lib.count() == 2
        assert page.model.rowCount() == 2

        for p, raw in keep_bytes.items():
            assert p.is_file() and p.read_bytes() == raw
            assert durable._file_identity(p) == keep_idents[p]
    finally:
        monkeypatch.undo()
        page.shutdown()
        page.close()
        page.deleteLater()
        lib.close_all()
        _flush(app)


# ---------------------------------------------------------------------------
# 5. Teardown & Deleted-Qt-Object Safety (Zero RuntimeError leaks)
# ---------------------------------------------------------------------------

def test_shutdown_and_deleted_widget_guards_no_runtime_errors(
    app: QApplication, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path / "app")
    dl = tmp_path / "downloads"
    lib = Library(tmp_path / "app" / "library.db")
    host = _FakeHost(lib, dl)
    page = LibraryPage(host)
    try:
        # Simulate deleted child QObject assigned to _viewer and _mp
        dead_viewer = QLabel("dead_viewer")
        dead_viewer.deleteLater()
        dead_mp = QObject()
        dead_mp.deleteLater()
        _flush(app, 6)

        page._viewer = dead_viewer  # type: ignore[assignment]
        page.lightbox._mp = dead_mp
        page._active_media_path = str(dl / "x.mp4")

        # None of these may raise RuntimeError even with deleted C++ Qt objects
        page.pause_lightbox_playback()
        page.stop_lightbox_playback()
        page._on_theme_changed()
        page.shutdown()
        page.shutdown()  # idempotent
    finally:
        page.close()
        page.deleteLater()
        lib.close_all()
        _flush(app)
