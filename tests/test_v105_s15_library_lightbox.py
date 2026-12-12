"""S15 contract tests: Library 4-theme WCAG palette, Lightbox async teardown/HUD/keys, and Trash safe restore."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QRect, Qt
from PySide6.QtGui import QColor, QImage, QKeyEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QListView, QStyle, QStyleOptionViewItem

from cozone.core import durable
from cozone.core import trash as trash_mod
from cozone.gui.studio.library_lightbox import LightboxOverlay
from cozone.gui.studio.library_model import (
    StudioLibraryDelegate,
    StudioLibraryModel,
    contrast_ratio,
)
from cozone.gui.studio.theme import ACCENT_PRESETS, STUDIO_THEMES, studio_theme
from cozone.gui.thumbs import ThumbLoader
from tests import qt_helpers


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, rounds: int = 6) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(rounds):
        app.processEvents()


def _wait_until(app: QApplication, pred, timeout_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _flush(app, 2)
        if pred():
            return
        time.sleep(0.01)
    _flush(app, 4)
    assert pred()


def _composite_over(fg_bg: QColor, backdrop: QColor) -> QColor:
    """Alpha-composite ``fg_bg`` over opaque ``backdrop`` to evaluate worst-case pill contrast."""
    a = fg_bg.alphaF()
    r = int(round(fg_bg.red() * a + backdrop.red() * (1.0 - a)))
    g = int(round(fg_bg.green() * a + backdrop.green() * (1.0 - a)))
    b = int(round(fg_bg.blue() * a + backdrop.blue() * (1.0 - a)))
    return QColor(r, g, b)


def _make_png(path: Path, color: str, size: tuple[int, int] = (160, 120)) -> Path:
    img = QImage(size[0], size[1], QImage.Format_ARGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "PNG")
    return path


# ====================================================================== 1. library_model 4-theme WCAG cache
def test_library_model_has_zero_hardcoded_hex_or_rgb_qcolors() -> None:
    src_path = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio" / "library_model.py"
    source = src_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    hex_pat = re.compile(r"#[0-9a-fA-F]{3,8}\b")

    hardcoded_hex: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if hex_pat.search(node.value):
                hardcoded_hex.append(f"L{node.lineno}:{node.value!r}")
    assert not hardcoded_hex, f"Hardcoded hex colors remain in library_model.py: {hardcoded_hex}"

    raw_rgb_qcolors: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            if name == "QColor" and len(node.args) >= 3 and all(isinstance(a, ast.Constant) and isinstance(a.value, int) for a in node.args[:3]):
                raw_rgb_qcolors.append(f"L{node.lineno}:{ast.unparse(node)}")
    assert not raw_rgb_qcolors, f"Hardcoded RGB QColor literals remain in library_model.py: {raw_rgb_qcolors}"


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_library_delegate_palette_wcag_contrast_all_4_themes(qapp: QApplication, theme_name: str) -> None:
    prev_theme, prev_accent = studio_theme.name, studio_theme.accent_key
    dl = StudioLibraryDelegate()
    try:
        for accent_key in ACCENT_PRESETS:
            studio_theme.apply(theme_name, app=qapp, accent=accent_key, reduced_motion=True)
            pal = dl.theme_palette()
            assert pal.theme_name == theme_name
            assert pal.accent_key == accent_key

            # Titles & metadata over normal / hover / selected card backgrounds
            for surf_name, bg in (("card", pal.card_bg), ("hover", pal.card_hover_bg), ("sel", pal.card_sel_bg)):
                assert contrast_ratio(pal.text, bg) >= 4.5, f"{theme_name}/{accent_key} text on {surf_name}"
                assert contrast_ratio(pal.muted, bg) >= 4.5, f"{theme_name}/{accent_key} muted on {surf_name}"
                assert contrast_ratio(pal.tag_fg, bg) >= 4.5, f"{theme_name}/{accent_key} tag_fg on {surf_name}"
                assert contrast_ratio(pal.star_fav_list, bg) >= 4.5, f"{theme_name}/{accent_key} star_fav_list on {surf_name}"

            # Thumbnail placeholder over stage, pending skeleton, and compact list thumb box
            assert contrast_ratio(pal.placeholder_fg, pal.stage_bg) >= 4.5
            assert contrast_ratio(pal.placeholder_fg, pal.skeleton_bg) >= 4.5
            assert contrast_ratio(pal.placeholder_fg, pal.list_thumb_bg) >= 4.5

            # Duration/format badge & overlay star pill against BOTH pure black and pure white backdrops
            for backdrop_name, backdrop in (("black", QColor(0, 0, 0)), ("white", QColor(255, 255, 255))):
                comp_bg = _composite_over(pal.badge_bg, backdrop)
                assert contrast_ratio(pal.badge_fg, comp_bg) >= 4.5, f"{theme_name} badge_fg on {backdrop_name}"
                assert contrast_ratio(pal.star_fav_grid, comp_bg) >= 4.5, f"{theme_name} star_fav_grid on {backdrop_name}"
                assert contrast_ratio(pal.star_unfav_grid, comp_bg) >= 4.5, f"{theme_name} star_unfav_grid on {backdrop_name}"

            # "新" badge pill contrast
            assert contrast_ratio(pal.new_fg, pal.new_bg) >= 4.5, f"{theme_name} new_fg on new_bg"
    finally:
        studio_theme.apply(prev_theme, app=qapp, accent=prev_accent, reduced_motion=True)


def test_library_delegate_cache_invalidates_on_theme_and_accent_change(qapp: QApplication) -> None:
    prev_theme, prev_accent = studio_theme.name, studio_theme.accent_key
    dl = StudioLibraryDelegate()
    try:
        studio_theme.apply("obsidian", app=qapp, accent="cobalt", reduced_motion=True)
        p1 = dl.theme_palette()
        p1_again = dl.theme_palette()
        assert p1 is p1_again, "Same (theme, accent) must reuse cached palette object"

        studio_theme.apply("obsidian", app=qapp, accent="violet", reduced_motion=True)
        p2 = dl.theme_palette()
        assert p2 is not p1 and p2.accent_key == "violet"
        assert p2.tag_fg != p1.tag_fg or p2.border_sel != p1.border_sel

        studio_theme.apply("paper", app=qapp, accent="cobalt", reduced_motion=True)
        p3 = dl.theme_palette()
        assert p3 is not p2 and p3.theme_name == "paper"
        assert p3.card_bg.lightness() > 220 and p1.card_bg.lightness() < 40
    finally:
        studio_theme.apply(prev_theme, app=qapp, accent=prev_accent, reduced_motion=True)


def test_library_delegate_paints_grid_and_list_across_all_4_themes(qapp: QApplication) -> None:
    prev_theme, prev_accent = studio_theme.name, studio_theme.accent_key
    loader = ThumbLoader()
    try:
        model = StudioLibraryModel(loader)
        model.reset_rows([
            {
                "id": 1,
                "work_id": "w1",
                "platform": "bilibili",
                "author": "Alice",
                "caption": "Sample video",
                "kinds": "video",
                "duration": 125,
                "favorite": 1,
                "is_new": 1,
                "n_files": 2,
                "size": 4096,
                "tags": "精选,动画",
            },
            {
                "id": 2,
                "work_id": "w2",
                "platform": "pixiv",
                "author": "Bob",
                "caption": "Audio doc",
                "kinds": "audio",
                "favorite": 0,
                "is_new": 0,
                "n_files": 1,
                "size": 2048,
                "tags": "",
            },
        ])
        thumb = QImage(96, 72, QImage.Format_ARGB32)
        thumb.fill(QColor("#2b6cb0"))
        model._on_thumb_ready("1", thumb)

        view = QListView()
        dl = StudioLibraryDelegate(view)
        view.setModel(model)
        view.setItemDelegate(dl)
        try:
            rendered_card_luminance: dict[str, int] = {}
            for theme_name in STUDIO_THEMES:
                studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
                for mode in ("grid", "list"):
                    dl.set_view_mode(mode)
                    for row_i, state in (
                        (0, QStyle.State_Selected | QStyle.State_MouseOver),
                        (1, QStyle.State_Enabled),
                    ):
                        opt = QStyleOptionViewItem()
                        opt.rect = QRect(0, 0, 210 if mode == "grid" else 460, 224 if mode == "grid" else 66)
                        opt.state = state
                        opt.widget = view
                        pix = QPixmap(opt.rect.size())
                        pix.fill(QColor(studio_theme.token("bg")))
                        painter = QPainter(pix)
                        dl.paint(painter, opt, model.index(row_i, 0))
                        painter.end()
                        if mode == "grid" and row_i == 1:
                            # Sample card bottom background area
                            img = pix.toImage()
                            sample = img.pixelColor(opt.rect.width() - 12, opt.rect.height() - 12)
                            rendered_card_luminance[theme_name] = sample.lightness()

            assert rendered_card_luminance["obsidian"] < 60
            assert rendered_card_luminance["midnight"] < 80
            assert rendered_card_luminance["alabaster"] > 200
            assert rendered_card_luminance["paper"] > 200
        finally:
            view.close()
            view.deleteLater()
            _flush(qapp)
    finally:
        loader.shutdown(wait_ms=400)
        studio_theme.apply(prev_theme, app=qapp, accent=prev_accent, reduced_motion=True)


# ====================================================================== 2. LightboxOverlay async gen/teardown/HUD/keys
def test_lightbox_generation_token_drops_stale_async_image_decode(qapp: QApplication, tmp_path: Path) -> None:
    p1 = _make_png(tmp_path / "slow_red.png", "#cc2222")
    p2 = _make_png(tmp_path / "fast_green.png", "#22aa44")

    started_p1 = threading.Event()
    release_p1 = threading.Event()
    cancelled_flags: list[bool] = []

    def controlled_decode(path: str, cancel_evt: threading.Event) -> QImage:
        if os.path.normcase(path) == os.path.normcase(str(p1)):
            started_p1.set()
            release_p1.wait(timeout=3.0)
            cancelled_flags.append(cancel_evt.is_set())
        return QImage(path)

    lb = LightboxOverlay()
    lb._decode_image_fn = controlled_decode
    lb._decode_grace_sec = 0.0
    try:
        lb.resize(960, 640)
        lb.show()
        row1 = {"id": 1, "platform": "x", "work_id": "w1", "author": "A", "caption": "first", "tags": ""}
        row2 = {"id": 2, "platform": "x", "work_id": "w2", "author": "B", "caption": "second", "tags": ""}

        lb.show_row(row1, [{"path": str(p1)}], has_prev=False, has_next=True)
        gen1 = lb._decode_gen
        assert started_p1.wait(timeout=2.0)

        # Rapidly switch to image 2 while image 1 is still decoding
        lb.show_row(row2, [{"path": str(p2)}], has_prev=True, has_next=False)
        gen2 = lb._decode_gen
        assert gen2 > gen1

        _wait_until(qapp, lambda: lb.preview_lbl.has_image)
        pix_after_2 = lb.preview_lbl.source_pixmap()
        assert pix_after_2 is not None
        assert pix_after_2.toImage().pixelColor(10, 10) == QColor("#22aa44")

        # Now let stale decode #1 complete late; it MUST be ignored
        release_p1.set()
        time.sleep(0.05)
        _flush(qapp, 8)

        assert cancelled_flags == [True], "Previous decode cancel event must be set on image switch"
        final_pix = lb.preview_lbl.source_pixmap()
        assert final_pix is not None
        assert final_pix.toImage().pixelColor(10, 10) == QColor("#22aa44"), "Stale gen-1 decode overwrote gen-2!"
    finally:
        release_p1.set()
        lb.shutdown()
        lb.close()
        lb.deleteLater()
        _flush(qapp)


def test_lightbox_hide_close_shutdown_deterministic_teardown_and_isvalid_guard(
    qapp: QApplication, tmp_path: Path
) -> None:
    p1 = _make_png(tmp_path / "f1.png", "#3366cc")
    p2 = _make_png(tmp_path / "f2.png", "#cc6633")

    started = threading.Event()
    release = threading.Event()
    cancel_seen = []

    def blocking_decode(path: str, cancel_evt: threading.Event) -> QImage:
        started.set()
        release.wait(timeout=3.0)
        cancel_seen.append(cancel_evt.is_set())
        return QImage(path)

    lb = LightboxOverlay()
    lb._decode_image_fn = blocking_decode
    lb._decode_grace_sec = 0.0
    lb.resize(960, 640)
    lb.show()
    row = {"id": 10, "platform": "pixiv", "work_id": "w10", "author": "Artist", "caption": "multi", "tags": ""}
    lb.show_row(row, [{"path": str(p1)}, {"path": str(p2)}], has_prev=True, has_next=True)
    assert started.wait(timeout=2.0)

    gen_before_hide = lb._decode_gen
    lb.hide()
    _flush(qapp)
    assert lb._decode_gen > gen_before_hide
    assert not lb._filmstrip_scroll_timer.isActive()

    # Shutdown + deleteLater while late decode is still blocked
    lb.shutdown()
    lb.shutdown()  # idempotent
    lb.close()
    lb.deleteLater()
    _flush(qapp, 6)

    # Unblock worker after widget C++ deletion: must not raise or crash
    release.set()
    time.sleep(0.05)
    _flush(qapp, 8)
    assert cancel_seen == [True]

    # Theme change after shutdown/deletion must also not raise
    studio_theme.apply("alabaster", app=qapp, reduced_motion=True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=True)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_lightbox_4theme_hud_styling_via_bind_theme_changed(
    qapp: QApplication, tmp_path: Path, theme_name: str
) -> None:
    prev_theme = studio_theme.name
    img_path = _make_png(tmp_path / f"hud_{theme_name}.png", "#4f83cc")
    lb = LightboxOverlay()
    try:
        assert callable(getattr(lb, "apply_theme", None))
        assert callable(getattr(lb, "_unbind_theme", None))
        lb.resize(1024, 680)
        lb.show()
        row = {"id": 1, "platform": "x", "work_id": "w1", "author": "Tester", "caption": "HUD", "tags": "tag1"}
        lb.show_row(row, [{"path": str(img_path)}], has_prev=True, has_next=True)
        _wait_until(qapp, lambda: lb.preview_lbl.has_image)

        studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
        _flush(qapp)

        hud_bg = lb._img_tools_bar.hud_fill_color()
        hud_fg = QColor(studio_theme.token("text"))
        assert contrast_ratio(hud_fg, _composite_over(hud_bg, QColor(studio_theme.token("card")))) >= 4.5
        if theme_name in ("obsidian", "midnight"):
            assert hud_bg.lightness() < 70
        else:
            assert hud_bg.lightness() > 200
        # Midnight HUD must carry its blue tint (not hardcoded neutral black (14,14,18))
        if theme_name == "midnight":
            assert hud_bg.blue() > hud_bg.red() + 10
        # Paper HUD must carry warm tint
        if theme_name == "paper":
            assert hud_bg.red() >= hud_bg.blue()
    finally:
        lb.shutdown()
        lb.close()
        lb.deleteLater()
        _flush(qapp)
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=True)


def test_lightbox_keyboard_navigation_esc_left_right_space(qapp: QApplication, tmp_path: Path) -> None:
    img_path = _make_png(tmp_path / "nav.png", "#4477aa")
    lb = LightboxOverlay()
    try:
        lb.resize(960, 640)
        lb.show()
        row = {"id": 1, "platform": "x", "work_id": "w1", "author": "Nav", "caption": "", "tags": ""}
        lb.show_row(row, [{"path": str(img_path)}], has_prev=True, has_next=True)
        _wait_until(qapp, lambda: lb.preview_lbl.has_image)

        events: list[str] = []
        lb.prev_requested.connect(lambda: events.append("prev"))
        lb.next_requested.connect(lambda: events.append("next"))
        lb.closed.connect(lambda: events.append("closed"))

        # Left / Right navigation
        ev_left = QKeyEvent(QEvent.KeyPress, Qt.Key_Left, Qt.NoModifier)
        lb.keyPressEvent(ev_left)
        assert ev_left.isAccepted()
        ev_right = QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier)
        lb.keyPressEvent(ev_right)
        assert ev_right.isAccepted()
        assert events == ["prev", "next"]

        # Space in image mode (no media bar): QuickLook close
        assert not lb._media_bar.isVisible()
        ev_space_img = QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier)
        lb.keyPressEvent(ev_space_img)
        assert ev_space_img.isAccepted()
        assert events == ["prev", "next", "closed"]

        # Space in media mode: toggles play/pause instead of closing
        toggled: list[bool] = []
        lb._toggle_media_play = lambda: toggled.append(True)
        lb._media_bar.show()
        ev_space_media = QKeyEvent(QEvent.KeyPress, Qt.Key_Space, Qt.NoModifier)
        lb.keyPressEvent(ev_space_media)
        assert ev_space_media.isAccepted()
        assert toggled == [True]
        assert events == ["prev", "next", "closed"]

        # Esc always closes
        ev_esc = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        lb.keyPressEvent(ev_esc)
        assert ev_esc.isAccepted()
        assert events == ["prev", "next", "closed", "closed"]
    finally:
        lb.shutdown()
        lb.close()
        lb.deleteLater()
        _flush(qapp)


# ====================================================================== 3. core/trash durable manifest & safe restore
def test_trash_manifest_durable_atomic_json_write_and_recovery(tmp_path: Path) -> None:
    manifest = tmp_path / trash_mod.TRASH_MANIFEST_FILE
    entry1 = {
        "id": "e1",
        "original_path": str(tmp_path / "dl" / "photo.jpg"),
        "trashed_path": str(tmp_path / "bin" / "photo.jpg"),
        "st_dev": 1,
        "st_ino": 100,
        "size": 12,
    }
    trash_mod.record_trash_manifest(manifest, [entry1])
    assert manifest.is_file()
    data = trash_mod.load_trash_manifest(manifest)
    assert len(data["entries"]) == 1 and data["entries"][0]["id"] == "e1"
    assert not list(tmp_path.glob("*.tmp")), "No temp file leftovers after atomic write"

    # Second write keeps durable .bak backup
    entry2 = dict(entry1, id="e2", original_path=str(tmp_path / "dl" / "clip.mp4"))
    trash_mod.record_trash_manifest(manifest, [entry2])
    bak = durable.bak_path(manifest)
    assert bak.is_file()

    # Corrupt main JSON -> load_trash_manifest recovers transparently from .bak
    manifest.write_text("{corrupt truncated json", encoding="utf-8")
    recovered = trash_mod.load_trash_manifest(manifest)
    assert len(recovered["entries"]) == 1 and recovered["entries"][0]["id"] == "e1"


def test_trash_forget_uses_durable_atomic_write_without_shared_tmp_leftover(tmp_path: Path) -> None:
    folder = tmp_path / "author"
    folder.mkdir()
    trash_mod.record_deleted([str(folder / "20250101_W1_1.jpg"), str(folder / "20250101_W2_1.jpg")])
    assert trash_mod.forget_deleted(folder, names=["20250101_W1_1.jpg"]) == 1
    assert not (folder / ".og_deleted.txt.tmp").exists()
    assert not list(folder.glob("*.tmp"))
    recs = trash_mod.deleted_records([str(folder)])
    assert len(recs) == 1 and recs[0]["names"] == ["20250101_W2_1.jpg"]


def test_trash_safe_restore_increments_instead_of_clobbering_newly_created_file(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    bin_dir = tmp_path / "bin"
    dl_dir.mkdir()
    bin_dir.mkdir()

    orig = dl_dir / "photo.jpg"
    trashed = bin_dir / "photo.jpg"
    trashed.write_bytes(b"ORIGINAL_TRASHED_BYTES")

    # A brand new file now occupies the original path with different content & (st_dev, st_ino)
    orig.write_bytes(b"NEWLY_CREATED_FILE_MUST_SURVIVE")
    new_ident = trash_mod.file_identity(orig)
    assert new_ident is not None

    manifest = tmp_path / trash_mod.TRASH_MANIFEST_FILE
    trash_mod.record_trash_manifest(
        manifest,
        [{
            "id": "item-1",
            "original_path": str(orig),
            "trashed_path": str(trashed),
            "st_dev": 0,
            "st_ino": 0,
            "size": len(b"ORIGINAL_TRASHED_BYTES"),
        }],
    )

    # 1) Default safe policy (overwrite=False, rename_on_conflict=True): increments to "photo (2).jpg"
    res = trash_mod.restore_from_manifest(manifest, "item-1")
    assert res["ok"] is True
    assert res["conflict"] is True
    assert res["renamed"] is True
    restored = Path(res["restored_path"])
    assert restored == dl_dir / "photo (2).jpg"
    assert restored.read_bytes() == b"ORIGINAL_TRASHED_BYTES"
    assert orig.read_bytes() == b"NEWLY_CREATED_FILE_MUST_SURVIVE"
    assert trash_mod.file_identity(orig) == new_ident, "Newly created file identity was clobbered!"
    assert not trashed.exists()

    # Manifest persisted durably with restored_path
    loaded = trash_mod.load_trash_manifest(manifest)
    assert loaded["entries"][0]["restored_path"] == str(restored)

    # 2) Second conflict when "photo (2).jpg" also exists -> increments to "photo (3).jpg"
    trashed2 = bin_dir / "photo_v2.jpg"
    trashed2.write_bytes(b"SECOND_TRASHED_BYTES")
    res2 = trash_mod.restore_trashed_file(trashed2, orig, overwrite=False, rename_on_conflict=True)
    assert res2["ok"] is True and Path(res2["restored_path"]) == dl_dir / "photo (3).jpg"
    assert (dl_dir / "photo (3).jpg").read_bytes() == b"SECOND_TRASHED_BYTES"
    assert orig.read_bytes() == b"NEWLY_CREATED_FILE_MUST_SURVIVE"

    # 3) Explicit overwrite=False, rename_on_conflict=False refuses without clobbering
    trashed3 = bin_dir / "photo_v3.jpg"
    trashed3.write_bytes(b"THIRD_TRASHED_BYTES")
    res3 = trash_mod.restore_trashed_file(trashed3, orig, overwrite=False, rename_on_conflict=False)
    assert res3["ok"] is False and res3["status"] == "conflict" and res3["conflict"] is True
    assert orig.read_bytes() == b"NEWLY_CREATED_FILE_MUST_SURVIVE"
    assert trashed3.read_bytes() == b"THIRD_TRASHED_BYTES"

    # 4) When original path is free, restores directly to original_path
    free_orig = dl_dir / "fresh.png"
    free_trashed = bin_dir / "fresh.png"
    free_trashed.write_bytes(b"CLEAN_RESTORE")
    res4 = trash_mod.restore_trashed_file(free_trashed, free_orig)
    assert res4["ok"] is True and res4["renamed"] is False and res4["conflict"] is False
    assert Path(res4["restored_path"]) == free_orig
    assert free_orig.read_bytes() == b"CLEAN_RESTORE"
    assert not free_trashed.exists()
