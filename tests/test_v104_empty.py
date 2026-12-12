"""C04: empty views, real Studio lifecycle and offline SQLite recovery."""
from __future__ import annotations

from contextlib import contextmanager
import gc
import os
from pathlib import Path
import sqlite3
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from cozone.core import search_history_store as hist_mod
from cozone.core import settings as settings_mod
from cozone.core.library import AsyncIndexer, Library, library_file
from cozone.core.live_catalog import LiveChannel
from cozone.core.search_history_store import SearchHistoryStore
from cozone.core.settings import Settings
import cozone.gui.studio.page_cinema as page_cinema_mod
import cozone.gui.studio.page_live as page_live_mod
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers


def _media(root: Path, work_id: str = "ABC123", author: str = "sample", color: str = "#3b82f6") -> str:
    path = root / "instagram" / author / f"20240101_{work_id}_1.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    img = QImage(32, 32, QImage.Format_RGB32)
    img.fill(QColor(color))
    if not img.save(str(path), "JPG"):
        path.write_bytes(b"offline file for indexing")
    return str(path)


def _await_index(worker: AsyncIndexer) -> None:
    deadline = time.monotonic() + 5
    while worker.processed == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert worker.processed and not worker.errors


def _flush(app: QApplication, ticks: int = 5) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _wait_until(app: QApplication, pred, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _flush(app, 2)
        if pred():
            return
        time.sleep(0.02)
    _flush(app, 3)
    assert pred()


def _maybe_shot(widget: QWidget, filename: str) -> None:
    shots_dir = os.environ.get("V104_SHOTS", "").strip()
    if not shots_dir:
        return
    out = Path(shots_dir)
    out.mkdir(parents=True, exist_ok=True)
    widget.grab().save(str(out / filename))


def _visible_text_blob(root: QWidget) -> str:
    parts: list[str] = []
    for cls in (QLabel, QPushButton):
        for w in root.findChildren(cls):
            if w.isVisible() and w.text().strip():
                parts.append(w.text().strip())
    return "\n".join(parts)


def _offline_channels(count: int = 42) -> tuple[LiveChannel, ...]:
    cats = ("新闻", "综合", "文化")
    countries = ("日本", "中国", "英国")
    items: list[LiveChannel] = []
    for idx in range(count):
        items.append(
            LiveChannel(
                key=f"ch-{idx + 1:02d}",
                name=f"离线频道 {idx + 1:02d}",
                provider="OfflineSeed",
                country=countries[idx % len(countries)],
                language="中文",
                category=cats[idx % len(cats)],
                url=f"https://offline.invalid/live/{idx + 1:02d}.m3u8",
                source_type="hls",
            )
        )
    return tuple(items)


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


@contextmanager
def _open_studio(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    corrupt_db: bool = False,
    seed_works: int = 0,
):
    root = tmp_path / "profile"
    for key in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TEMP", "TMP"):
        sub = root / key.lower()
        sub.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(key, str(sub))
    app_root = root / "appdata" / "COZONE"
    app_root.mkdir(parents=True, exist_ok=True)
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_BT_LOOPBACK", "1")
    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)

    isolated_hist = SearchHistoryStore(base_dir=app_root)
    monkeypatch.setattr(hist_mod, "_SHARED_STORE", isolated_hist)
    monkeypatch.setattr(page_cinema_mod, "fetch_playable_catalog_page", lambda *_a, **_k: ([], [], 0))
    monkeypatch.setattr(page_live_mod, "probe_channels", lambda *_a, **_k: ())
    monkeypatch.setattr(StudioWindow, "_setup_tray", lambda self: None)
    monkeypatch.setattr(StudioWindow, "_setup_browser_bridge", lambda self: None)
    monkeypatch.setattr(StudioWindow, "_setup_net_recovery", lambda self: None)

    for idx in range(seed_works):
        _media(dl_dir, work_id=f"WORK{idx + 1:02d}", author=f"creator_{idx + 1}")

    if seed_works and not corrupt_db:
        seed_lib = Library(library_file())
        try:
            seed_lib.scan(str(dl_dir))
        finally:
            seed_lib.close_all()

    if corrupt_db:
        db_path = Path(library_file())
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db_path.write_bytes(b"not an sqlite database at all " * 40)

    s = Settings(
        out_dir=str(dl_dir),
        auto_update_kernel=False,
        check_updates=False,
        motion_mode="reduced",
        health_probe=False,
        restore_tasks=False,
    )
    win = StudioWindow(s, start_in_tray=False, resume_restored=False)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    win.resize(1280, 800)
    win.show()
    _flush(app)
    try:
        yield win, dl_dir, app_root
    finally:
        dlg = getattr(win, "_restore_dlg", None)
        if dlg is not None:
            try:
                dlg.close()
            except RuntimeError:
                pass
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app)


def test_c04_stopped_indexer_releases_only_its_connection(og_tmp):
    root = og_tmp / "dl"
    db = og_tmp / "library.db"
    lib = Library(db)
    owner = lib._conn()
    worker = AsyncIndexer(lib, root=lambda: str(root))
    try:
        worker.push(_media(root), attempt=1)
        _await_index(worker)
        assert len(lib._connections) == 2
        worker.stop()
        worker._thread.join(3)
        assert not worker._thread.is_alive()
        assert lib._connections == {owner}
        assert lib.count() == 1
        lib.close()
        assert not lib._connections
        assert not db.with_name(db.name + "-wal").exists()
        db.rename(og_tmp / "closed.db")
    finally:
        worker.stop()
        lib.close_all()


def test_c04_live_empty_favorites_guides_browsing_all_channels(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _open_studio(qapp, tmp_path, monkeypatch) as (win, _dl_dir, _app_root):
        win.switch_page("live_home")
        _flush(qapp)
        page = win.page_live
        assert page is not None
        page._auto_probe = False
        page._cancel_load()
        page._cancel_probe()
        page.set_channels(_offline_channels(42))
        _flush(qapp)
        assert page.channel_list.count() == 42

        win.switch_page("live_fav")
        _flush(qapp)
        assert page.channel_list.count() == 0
        assert len(page._channels) == 42
        assert "选择左侧频道" not in page.placeholder.text()
        assert "选择左侧频道" not in _visible_text_blob(page)
        assert "还没有收藏频道" in page.stage_title.text()
        assert "42" in page.stage_detail.text() and "0" in page.stage_detail.text()
        assert page.channel_list_stack.currentWidget() is page.channel_empty_state

        empty_title = page.channel_empty_state.title_lbl.text()
        empty_sub = page.channel_empty_state.sub_lbl.text()
        btn = page.channel_empty_state.action_btn
        assert "还没有收藏频道" in empty_title
        assert "42" in empty_sub and "0" in empty_sub
        assert btn is not None and btn.isVisible()
        assert btn.text() == "浏览全部频道"

        _maybe_shot(win, "C04-live-empty-favorites.png")

        nav_modes: list[str] = []
        page.live_nav_mode_changed.connect(nav_modes.append)
        btn.click()
        _flush(qapp)

        assert "live_home" in nav_modes
        assert win._current_page == "live_home"
        assert page.availability_combo.currentData() == "all"
        assert page.channel_list_stack.currentWidget() is page.channel_list
        assert page.channel_list.count() == 42


def test_c04_live_filtered_zero_results_and_clear_action(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _open_studio(qapp, tmp_path, monkeypatch) as (win, _dl_dir, _app_root):
        win.switch_page("live_home")
        _flush(qapp)
        page = win.page_live
        assert page is not None
        page._auto_probe = False
        page._cancel_load()
        page._cancel_probe()
        page.set_channels(_offline_channels(42))
        _flush(qapp)

        page.search_edit.setText("完全不存在的关键词XYZ")
        page._apply_filters()
        _flush(qapp)

        assert page.channel_list.count() == 0
        assert "选择左侧频道" not in page.placeholder.text()
        assert "选择左侧频道" not in _visible_text_blob(page)
        assert page.channel_list_stack.currentWidget() is page.channel_empty_state
        empty_title = page.channel_empty_state.title_lbl.text()
        empty_sub = page.channel_empty_state.sub_lbl.text()
        btn = page.channel_empty_state.action_btn

        assert "没有匹配的频道" in empty_title
        assert "还没有收藏频道" not in empty_title
        assert "42" in empty_sub and "0" in empty_sub
        assert btn is not None and btn.isVisible()
        assert btn.text() == "清空筛选条件"

        _maybe_shot(win, "C04-live-filtered-empty.png")

        btn.click()
        _flush(qapp)
        assert page.search_edit.text() == ""
        assert page.channel_list_stack.currentWidget() is page.channel_list
        assert page.channel_list.count() == 42


def test_c04_live_total_has_data_but_current_scope_or_favorite_subfilter_empty(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _open_studio(qapp, tmp_path, monkeypatch) as (win, _dl_dir, _app_root):
        win.switch_page("live_home")
        _flush(qapp)
        page = win.page_live
        assert page is not None
        page._auto_probe = False
        page._cancel_load()
        page._cancel_probe()
        channels = _offline_channels(42)
        page.set_channels(channels)
        _flush(qapp)

        # Case A: total has 42 channels, no search keyword, but current category scope has 0 items
        page.category_combo.addItem("体育", "体育")
        page.category_combo.setCurrentIndex(page.category_combo.findData("体育"))
        page._apply_filters()
        _flush(qapp)

        assert page.channel_list.count() == 0
        assert "选择左侧频道" not in page.placeholder.text()
        assert page.channel_list_stack.currentWidget() is page.channel_empty_state
        scope_title = page.channel_empty_state.title_lbl.text()
        scope_sub = page.channel_empty_state.sub_lbl.text()
        assert "体育" in scope_title and "暂无频道" in scope_title
        assert "还没有收藏频道" not in scope_title
        assert "42" in scope_sub and "0" in scope_sub
        assert page.placeholder.action_btn.isVisible()
        assert page.placeholder.action_btn.text() == "浏览全部频道"

        _maybe_shot(win, "C04-live-category-empty.png")

        page.placeholder.action_btn.click()
        _flush(qapp)
        assert page.channel_list.count() == 42
        assert page.channel_list_stack.currentWidget() is page.channel_list

        # Case B: user has 2 favorites out of 42 channels, enters favorites, then sub-filters to 0
        page.health_store.toggle_favorite(channels[0].key)
        page.health_store.toggle_favorite(channels[1].key)
        page.show_favorites_view()
        _flush(qapp)
        assert page.channel_list.count() == 2

        page.search_edit.setText("子筛选无结果ABC")
        page._apply_filters()
        _flush(qapp)

        assert page.channel_list.count() == 0
        fav_filter_title = page.channel_empty_state.title_lbl.text()
        fav_filter_sub = page.channel_empty_state.sub_lbl.text()
        assert "当前筛选下没有匹配的收藏频道" in fav_filter_title
        assert "2" in fav_filter_sub and "42" in fav_filter_sub
        assert "选择左侧频道" not in page.placeholder.text()
        fav_btn = page.channel_empty_state.action_btn
        assert fav_btn is not None and fav_btn.text() == "查看全部收藏"

        fav_btn.click()
        _flush(qapp)
        assert page.availability_combo.currentData() == "favorite"
        assert page.search_edit.text() == ""
        assert page.channel_list.count() == 2


def test_c04_library_healthy_empty_guides_capture_without_repair_push(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _open_studio(qapp, tmp_path, monkeypatch, corrupt_db=False, seed_works=0) as (win, _dl_dir, _app_root):
        assert win.host.library is not None
        assert not win.host._lib_problem
        win.switch_page("library")
        _flush(qapp)
        page = win.page_library
        page.refresh()
        _flush(qapp)

        assert page.restore_banner.isHidden()
        assert page.gallery_stack.currentWidget() is page.empty_state

        title = page.empty_state.title_lbl.text()
        sub = page.empty_state.sub_lbl.text()
        primary_btn = page.empty_state.action_btn
        sec_btn = page.empty_state.secondary_btn

        assert primary_btn is not None and primary_btn.isVisible()
        combined = "\n".join(
            [
                title,
                sub,
                primary_btn.text(),
                sec_btn.text() if (sec_btn is not None and not sec_btn.isHidden()) else "",
            ]
        )
        for forbidden in ("重建索引", "恢复索引", "修复索引", "损坏"):
            assert forbidden not in combined
        assert "空" in title
        assert primary_btn.text() == "去采集"

        _maybe_shot(win, "C04-library-healthy-empty.png")

        fired: list[bool] = []
        page.open_capture_requested.connect(lambda: fired.append(True))
        primary_btn.click()
        _flush(qapp)

        assert fired == [True]
        assert win._current_page == "capture"


def test_c04_library_filtered_empty_clears_filters_to_restore_works(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _open_studio(qapp, tmp_path, monkeypatch, corrupt_db=False, seed_works=3) as (win, _dl_dir, _app_root):
        win.switch_page("library")
        _flush(qapp)
        page = win.page_library
        page.refresh()
        _flush(qapp)
        assert page.model.rowCount() == 3
        assert page.gallery_stack.currentWidget() is page.view

        page.search_edit.setText("不存在的作品筛选词999")
        page.refresh()
        _flush(qapp)

        assert page.restore_banner.isHidden()
        assert page.gallery_stack.currentWidget() is page.empty_state

        title = page.empty_state.title_lbl.text()
        sub = page.empty_state.sub_lbl.text()
        primary_btn = page.empty_state.action_btn
        sec_btn = page.empty_state.secondary_btn

        assert primary_btn is not None and primary_btn.isVisible()
        assert primary_btn.text() == "清空筛选条件"
        assert "没有匹配" in title
        assert "3" in sub
        sec_txt = sec_btn.text() if (sec_btn is not None and not sec_btn.isHidden()) else ""
        for forbidden in ("重建索引", "恢复索引", "修复索引"):
            assert forbidden not in primary_btn.text()
            assert forbidden not in sec_txt

        _maybe_shot(win, "C04-library-filtered-empty.png")

        primary_btn.click()
        _flush(qapp)
        assert page.search_edit.text() == ""
        assert page.gallery_stack.currentWidget() is page.view
        assert page.model.rowCount() == 3


def test_c04_library_damaged_index_pushes_recovery_and_restores_offline(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    was_gc = gc.isenabled()
    gc.disable()
    try:
        with _open_studio(qapp, tmp_path, monkeypatch, corrupt_db=True, seed_works=2) as (win, _dl_dir, _app_root):
            assert win.host.library is None
            assert win.host._lib_problem
            win.switch_page("library")
            _flush(qapp)
            page = win.page_library
            page.refresh()
            _flush(qapp)

            assert not page.restore_banner.isHidden()
            assert page.gallery_stack.currentWidget() is page.empty_state
            title = page.empty_state.title_lbl.text()
            primary_btn = page.empty_state.action_btn
            assert "索引异常" in title or "索引损坏" in title
            assert primary_btn is not None and primary_btn.isVisible()
            assert primary_btn.text() == "恢复索引"

            _maybe_shot(win, "C04-library-damaged-index.png")

            repaired_clicks: list[bool] = []
            page.repair_index_requested.connect(lambda: repaired_clicks.append(True))
            primary_btn.click()
            _flush(qapp)

            assert repaired_clicks == [True]
            dlg = getattr(win, "_restore_dlg", None)
            assert dlg is not None and dlg.isVisible()

            dlg.btn_go.click()
            _wait_until(qapp, lambda: win.host.library is not None and page.model.rowCount() == 2, timeout_s=10.0)
            assert not win.host._lib_problem
            assert page.restore_banner.isHidden()
            assert page.gallery_stack.currentWidget() is page.view
    finally:
        if was_gc:
            gc.enable()


def test_c04_library_runtime_corruption_switches_to_recovery_state(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _open_studio(qapp, tmp_path, monkeypatch, corrupt_db=False, seed_works=1) as (win, _dl_dir, _app_root):
        win.switch_page("library")
        _flush(qapp)
        page = win.page_library
        page.refresh()
        _flush(qapp)
        assert page.model.rowCount() == 1

        def _raise_corrupt(**_kwargs):
            raise sqlite3.DatabaseError("database disk image is malformed")

        assert win.host.library is not None
        monkeypatch.setattr(win.host.library, "search", _raise_corrupt)
        page.refresh()
        _flush(qapp)

        assert not page.restore_banner.isHidden()
        assert page.gallery_stack.currentWidget() is page.empty_state
        assert "索引异常" in page.empty_state.title_lbl.text() or "索引损坏" in page.empty_state.title_lbl.text()
        assert page.empty_state.action_btn is not None
        assert page.empty_state.action_btn.text() == "恢复索引"

