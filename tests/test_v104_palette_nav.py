"""v1.0.4 comprehensive regression & screenshot tests for A05, B01, B16, C05, and C06."""
from __future__ import annotations

import os
from pathlib import Path
import time
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

from cozone.core import durable as durable_mod
from cozone.core import search_history_store as hist_mod
from cozone.core import settings as settings_mod
from cozone.core.cinema_store import CinemaStore
from cozone.core.models import TaskSpec
from cozone.core.task_state import TaskState
from tests import qt_helpers
from cozone.core.search_history_store import (
    PUBLIC_SCOPES,
    SCOPE_LABELS,
    SearchHistoryStore,
)
from cozone.core.settings import Settings
import cozone.gui.studio.page_cinema as page_cinema_mod
import cozone.gui.studio.page_live as page_live_mod
from cozone.gui.studio.window import StudioWindow


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


@pytest.fixture()
def studio_env(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = qapp
    root = tmp_path / "profile"
    for key in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TEMP", "TMP"):
        sub = root / key.lower()
        sub.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(key, str(sub))
    app_root = root / "appdata" / "COZONE"
    app_root.mkdir(parents=True, exist_ok=True)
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

    s = Settings(
        out_dir=str(tmp_path / "downloads"),
        auto_update_kernel=False,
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
        yield app, win, isolated_hist, app_root
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app)


def _maybe_shot(widget, filename: str) -> None:
    shots_dir = os.environ.get("V104_SHOTS", "").strip()
    if not shots_dir:
        return
    out = Path(shots_dir)
    out.mkdir(parents=True, exist_ok=True)
    widget.grab().save(str(out / filename))


def test_a05_history_queries_default_safe_and_two_step_confirm_defaults_cancel(studio_env) -> None:
    app, win, history, _app_root = studio_env
    history.record("cinema", "Solaris")
    history.record("ebook", "Dune")
    before = list(history.list_global_recent())
    assert len(before) == 2

    pal = win.cmd_palette
    for q in ("", "历史", "记录", "搜索历史"):
        win._popup_cmd_palette()
        pal._input.setText(q)
        _flush(app)
        assert pal._entries, f"Expected matches for {q!r}"
        top_label = pal._entries[pal._selected_idx][0]
        assert "清空" not in top_label, f"Query {q!r} defaulted to destructive {top_label!r}"
        if q:
            QTest.keyClick(pal._input, Qt.Key_Return)
            _flush(app)
            assert history.list_global_recent() == before
        else:
            pal.dismiss()

    # Rapid double-Enter hits default Cancel (#0) and preserves data
    win._popup_cmd_palette()
    pal._input.setText("清空搜索")
    _flush(app)
    clear_idx = next(i for i, (lbl, _h, _fn) in enumerate(pal._entries) if "清空" in lbl)
    pal._selected_idx = clear_idx
    QTest.keyClick(pal._input, Qt.Key_Return)
    _flush(app)
    assert pal.isVisible()
    assert "取消" in pal._entries[pal._selected_idx][0]
    assert any("保留播放历史与收藏" in lbl for lbl, _h, _fn in pal._entries)
    _maybe_shot(win, "A05-palette-confirm.png")

    QTest.keyClick(pal._input, Qt.Key_Return)
    _flush(app)
    assert not pal.isVisible()
    assert history.list_global_recent() == before
    assert all("清空" not in lbl for lbl in pal.recent_commands)

    # Escape inside confirmation also cancels without side effects
    win._popup_cmd_palette()
    pal._input.setText("清空搜索")
    _flush(app)
    pal._selected_idx = next(i for i, (lbl, _h, _fn) in enumerate(pal._entries) if "清空" in lbl)
    QTest.keyClick(pal._input, Qt.Key_Return)
    _flush(app)
    QTest.keyClick(pal._input, Qt.Key_Escape)
    _flush(app)
    assert history.list_global_recent() == before

    # Deliberate Down arrow -> Enter confirms wipe; never promotes destructive entry in MRU
    win._popup_cmd_palette()
    pal._input.setText("清空搜索")
    _flush(app)
    pal._selected_idx = next(i for i, (lbl, _h, _fn) in enumerate(pal._entries) if "清空" in lbl)
    QTest.keyClick(pal._input, Qt.Key_Return)
    _flush(app)
    QTest.keyClick(pal._input, Qt.Key_Down)
    _flush(app)
    assert "确认清空" in pal._entries[pal._selected_idx][0]
    QTest.keyClick(pal._input, Qt.Key_Return)
    _flush(app)
    assert history.list_global_recent() == []
    assert all("清空" not in lbl for lbl in pal.recent_commands)

    # Mouse click on confirmation row also works
    history.record("music", "Goldberg")
    assert len(history.list_global_recent()) == 1
    win._popup_cmd_palette()
    pal._input.setText("清空搜索")
    _flush(app)
    clear_row = next(i for i, (lbl, _h, _fn) in enumerate(pal._entries) if "清空" in lbl)
    QTest.mouseClick(pal._row_btns[clear_row], Qt.LeftButton)
    _flush(app)
    assert pal.isVisible()
    assert len(history.list_global_recent()) == 1
    confirm_row = next(i for i, (lbl, _h, _fn) in enumerate(pal._entries) if "确认清空" in lbl)
    QTest.mouseClick(pal._row_btns[confirm_row], Qt.LeftButton)
    _flush(app)
    assert history.list_global_recent() == []


def test_a05_storage_write_failure_rolls_back_memory_and_reports_failed_scope(studio_env) -> None:
    _app, win, history, app_root = studio_env
    history.record("cinema", "Interstellar")
    disk_before = SearchHistoryStore(base_dir=history.path.parent).list_global_recent()
    assert disk_before == [("cinema", "Interstellar")]

    with patch.object(durable_mod, "atomic_write_text", side_effect=OSError("disk write denied")), \
            patch.object(win.toast, "flash") as flash_mock:
        win.clear_all_search_histories()

    assert history.list_global_recent() == [("cinema", "Interstellar")]
    assert SearchHistoryStore(base_dir=history.path.parent).list_global_recent() == [("cinema", "Interstellar")]
    flashed_msgs = " ".join(str(c.args[0]) for c in flash_mock.call_args_list if c.args)
    assert "已清空全站搜索历史" not in flashed_msgs
    assert "失败" in flashed_msgs and "各工作台搜索记录" in flashed_msgs

    cstore = CinemaStore(base_dir=app_root)
    cstore.record_search("Blade Runner")
    cstore.close()
    with patch.object(CinemaStore, "clear_search_history", side_effect=OSError("sqlite locked")), \
            patch.object(win.toast, "flash") as flash_mock2:
        win.clear_all_search_histories()

    flashed_msgs2 = " ".join(str(c.args[0]) for c in flash_mock2.call_args_list if c.args)
    assert "已清空全站搜索历史" not in flashed_msgs2
    assert "影院搜索记录" in flashed_msgs2


@pytest.mark.parametrize(
    ("query", "expected_tab", "expected_filter"),
    [
        ("!常规与外观", 0, ""),
        ("!网络与策略", 1, ""),
        ("!引擎与 BT", 2, ""),
        ("!清理与健康", 3, ""),
        ("!general", 0, ""),
        ("!network", 1, ""),
        ("!engines", 2, ""),
        ("!health", 3, ""),
        ("!代理", 1, "代理"),
    ],
)
def test_b01_palette_settings_jump_clears_residual_filter_and_keeps_focus_visible(
    studio_env,
    query: str,
    expected_tab: int,
    expected_filter: str,
) -> None:
    app, win, _history, _root = studio_env
    win.switch_page("control")
    win.page_control.search_box.setText("zzzz_residual_no_match")
    _flush(app)
    assert win.page_control.search_empty.isVisible()

    win._popup_cmd_palette()
    pal = win.cmd_palette
    pal._input.setText(query)
    _flush(app)
    assert pal._entries, f"No palette entries for {query!r}"
    QTest.keyClick(pal._input, Qt.Key_Return)
    _flush(app)

    page = win.page_control
    assert win._current_page == "control"
    assert page.stack.currentIndex() == expected_tab
    assert page.search_box.text() == expected_filter
    assert not page.search_empty.isVisible(), f"{query!r} landed on empty state"
    fw = app.focusWidget()
    assert fw is not None and fw.isVisible()
    if query == "!网络与策略":
        _maybe_shot(win, "B01-control-network-jump.png")


def test_b16_ctrl_f_and_escape_focus_across_all_five_workspaces(studio_env) -> None:
    app, win, _history, _root = studio_env

    win.switch_workspace("cinema", target_page="cinema_watchlist")
    _flush(app)
    win._focus_page_search()
    _flush(app)
    fw = app.focusWidget()
    assert fw is win.page_cinema.wl_filter_edit and fw.isVisible()
    QTest.keyClicks(fw, "watchlistkw")
    assert win.page_cinema.wl_filter_edit.text() == "watchlistkw"
    _maybe_shot(win, "B16-cinema-watchlist-focus.png")

    win.switch_workspace("cinema", target_page="cinema_sources")
    _flush(app)
    win._focus_page_search()
    _flush(app)
    assert win._current_page == "cinema_discover"
    assert app.focusWidget() is win.page_cinema.search_edit and app.focusWidget().isVisible()

    win.switch_workspace("live", target_page="live_sources")
    _flush(app)
    win._focus_page_search()
    _flush(app)
    assert win._current_page == "live_home"
    assert app.focusWidget() is win.page_live.search_edit and app.focusWidget().isVisible()

    win.switch_workspace("music", target_page="music_library")
    _flush(app)
    music = win.page_music
    music._on_lib_subtab_changed("local")
    _flush(app)
    music.lib_add_dir_btn.setFocus()
    win._focus_page_search()
    _flush(app)
    fw = app.focusWidget()
    assert fw is music.lib_search and fw.isVisible()
    QTest.keyClicks(fw, "lossless")
    assert music.lib_search.text() == "lossless"
    _maybe_shot(win, "B16-music-local-focus.png")

    win.switch_workspace("music", target_page="music_player")
    _flush(app)
    win._focus_page_search()
    _flush(app)
    assert win._current_page == "music_discover"
    assert app.focusWidget() is music.search_input and app.focusWidget().isVisible()

    for sec in ("ebook_discover", "ebook_shelf", "ebook_sources", "ebook_reader"):
        win.switch_workspace("ebook", target_page=sec)
        _flush(app)
        win._focus_page_search()
        _flush(app)
        fw = app.focusWidget()
        assert fw is not None and fw.isVisible(), f"Focus invisible after Ctrl+F in {sec}"

    win.switch_page("control")
    _flush(app)
    win._focus_page_search()
    _flush(app)
    assert app.focusWidget() is win.page_control.search_box and app.focusWidget().isVisible()

    win._popup_cmd_palette()
    _flush(app)
    assert app.focusWidget() is win.cmd_palette._input
    QTest.keyClick(win.cmd_palette._input, Qt.Key_Escape)
    _flush(app)
    assert app.focusWidget() is win.page_control.search_box

    win._toggle_quick_help()
    _flush(app)
    assert win.quick_help.isVisible()
    win._handle_escape()
    _flush(app)
    assert not win.quick_help.isVisible()
    assert app.focusWidget() is win.page_control.search_box


def test_c05_quick_help_context_and_unified_unpicked_cinema_guard(studio_env) -> None:
    app, win, _history, _root = studio_env
    assert win._quick_help is None

    win.switch_workspace("cinema", target_page="cinema_discover")
    _flush(app)
    assert getattr(win.page_cinema, "_cur_item", None) is None
    with patch.object(win.toast, "flash") as flash_mock:
        win._switch_workspace_nav_index(2)
        _flush(app)
    assert win._current_workspace == "cinema"
    assert win._current_page == "cinema_discover"
    assert any("请先在片库选择影片" in str(c.args[0]) for c in flash_mock.call_args_list if c.args)

    for ws_key, expected_title in (
        ("cinema", "影院"),
        ("live", "直播"),
        ("music", "音乐"),
        ("grab", "采集"),
        ("ebook", "电子书"),
    ):
        win.switch_workspace(ws_key)
        _flush(app)
        win.quick_help.popup()
        _flush(app)
        assert win.quick_help.isVisible()
        assert expected_title in win.quick_help._ws_title_lbl.text()
        texts = " | ".join(lbl.text() for lbl in win.quick_help.findChildren(QLabel))
        assert "Ctrl + Shift + 1 ~ 5" in texts
        assert "Ctrl + 1 ~ 6" in texts
        assert "Ctrl + 7" in texts
        assert "Ctrl + K" in texts
        assert "Ctrl + F" in texts
        for name in ("影院", "直播", "音乐", "采集", "电子书"):
            assert name in texts
        if ws_key == "cinema":
            _maybe_shot(win, "C05-quick-help-f1.png")
        win.quick_help.dismiss()
        _flush(app)


def test_c06_task_search_matches_before_limit_and_disambiguates_duplicates(studio_env) -> None:
    app, win, history, root = studio_env
    dl_dir = str(root / "dl")
    fake_tasks: dict[str, TaskState] = {}
    for i in range(1, 221):
        tid = f"t{i:04d}"
        fake_tasks[tid] = TaskState(
            spec=TaskSpec(url=f"https://example.invalid/{i}", platform="bilibili", kind="single", out_dir=dl_dir, id=tid),
            status="queued" if i % 2 else "running",
            cur_name=f"archive_episode_{i:04d}.mkv",
        )
    fake_tasks["dup_alpha1"] = TaskState(
        spec=TaskSpec(url="https://example.invalid/a", platform="bilibili", kind="single", out_dir=dl_dir, id="dup_alpha1"),
        status="running",
        cur_name="同名合集资源.mp4",
    )
    fake_tasks["dup_bravo2"] = TaskState(
        spec=TaskSpec(url="https://example.invalid/b", platform="baidu", kind="single", out_dir=dl_dir, id="dup_bravo2"),
        status="paused",
        cur_name="同名合集资源.mp4",
    )

    located: list[str] = []
    transfers_pg = win.page_transfers
    with patch.dict(win.sched.tasks, fake_tasks, clear=True), \
            patch.object(transfers_pg, "locate_task", side_effect=lambda tid: located.append(tid)):
        pal = win.cmd_palette
        win._popup_cmd_palette()

        t0 = time.perf_counter()
        pal._input.setText("@archive_episode_0001")
        _flush(app)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 250.0
        labels = [lbl for lbl, _h, _fn in pal._entries]
        assert any("archive_episode_0001.mkv" in lbl for lbl in labels), f"First task missing: {labels}"
        assert any("查看全部任务" in lbl and "222" in lbl for lbl in labels), f"Summary row missing: {labels}"

        pal._selected_idx = next(i for i, (lbl, _h, _fn) in enumerate(pal._entries) if "0001" in lbl)
        QTest.keyClick(pal._input, Qt.Key_Return)
        _flush(app)
        assert located == ["t0001"]

        win._popup_cmd_palette()
        pal._input.setText("@archive_episode_0220")
        _flush(app)
        assert any("archive_episode_0220.mkv" in lbl for lbl, _h, _fn in pal._entries)

        pal._input.setText("@同名合集资源")
        _flush(app)
        dup_rows = [(i, lbl, hint) for i, (lbl, hint, _fn) in enumerate(pal._entries) if "同名合集资源" in lbl]
        assert len(dup_rows) == 2, f"Expected both duplicate tasks, got {dup_rows}"
        assert dup_rows[0][1] != dup_rows[1][1], "Duplicate task labels must be disambiguated"
        bravo_idx = next(i for i, lbl, _h in dup_rows if "bravo2" in lbl)
        pal._selected_idx = bravo_idx
        pal._apply_selection_style(animate=False)
        _maybe_shot(win, "C06-palette-task-search.png")
        pal._selected_idx = bravo_idx
        ev_ret = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier)
        QApplication.sendEvent(pal._input, ev_ret)
        _flush(app)
        assert located[-1] == "dup_bravo2"

        # Also verify selecting the second duplicate task ("alpha1") via Down arrow + Return
        win._popup_cmd_palette()
        pal._input.setText("@同名合集资源")
        _flush(app)
        alpha_idx = next(i for i, (lbl, _h, _fn) in enumerate(pal._entries) if "alpha1" in lbl)
        for _ in range(alpha_idx):
            QApplication.sendEvent(pal._input, QKeyEvent(QEvent.KeyPress, Qt.Key_Down, Qt.NoModifier))
        QApplication.sendEvent(pal._input, QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier))
        _flush(app)
        assert located[-1] == "dup_alpha1"

    assert "discover" in PUBLIC_SCOPES
    assert "搜源" in SCOPE_LABELS.get("discover", "")
    history.record("discover", "黑客帝国4K")
    win._popup_cmd_palette()
    win.cmd_palette._input.setText("黑客帝国")
    _flush(app)
    idx = next(
        (i for i, (lbl, hint, _fn) in enumerate(win.cmd_palette._entries) if "最近搜索" in lbl and "搜源" in hint),
        -1,
    )
    assert idx >= 0
    win.cmd_palette._selected_idx = idx
    QApplication.sendEvent(win.cmd_palette._input, QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier))
    _flush(app)
    assert win._current_page == "discover"
    assert win.page_discover.fed_input.text() == "黑客帝国4K"
