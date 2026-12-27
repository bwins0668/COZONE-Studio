"""v1.5.0 E06 regression suite: StudioWindow.open_local_video_in_cinema multi-episode
natural-sorted folder handover, real-time file: progress writeback to LibraryPlaybackStore
& live LibraryPage/Lightbox sync, Wave-2 E05 delegation, and static hygiene verification.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QUrl, Signal
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core.cinema_models import adjacent_episode_index
from cozone.core.library import Library, library_file
from cozone.core.settings import Settings, app_dir
from cozone.gui.studio import page_library as page_library_mod
from cozone.gui.studio import window as window_mod
from cozone.gui.studio.page_library import LibraryPlaybackStore
from tests.test_v091_copy_guard import brand_violations, hype_violations, tooltip_violations

REPO_ROOT = Path(__file__).resolve().parents[1]
WINDOW_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "window.py"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


class _FakeCinemaPlayer(QObject):
    progress_snapshot = Signal(object, str, int, str, str, int, int)

    def __init__(self, parent=None):
        super().__init__(parent)


class _FakeCinemaPlayerWindow(QObject):
    closed_by_user = Signal()
    back_requested = Signal()

    def __init__(self, player: _FakeCinemaPlayer, parent=None):
        super().__init__(parent)
        self.player = player
        self._shut = False
        self.is_standalone = True

    def isVisible(self) -> bool:  # noqa: N802
        return True

    def isWindow(self) -> bool:  # noqa: N802
        return True


class _SpyCinemaPage(QWidget):
    fullscreen_requested = Signal(bool)
    download_links_requested = Signal(str)
    watchlist_badge_changed = Signal(int)
    section_changed = Signal(str)
    pip_requested = Signal()

    def __init__(self, _host, parent=None):
        super().__init__(parent)
        self._watch_built = True
        self._pip_keep_alive = False
        self.player = _FakeCinemaPlayer(self)
        self._player_win = _FakeCinemaPlayerWindow(self.player, self)
        self.opened_calls: list[tuple[object, bool, object]] = []
        self.sections: list[str] = []

    def set_section(self, section: str) -> None:
        self.sections.append(section)

    def open_item(self, item, *, auto_play: bool = True, resume_entry=None, **_kwargs) -> None:
        self.opened_calls.append((item, bool(auto_play), resume_entry))

    def pause_if_playing(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


class _FakeLivePage(QWidget):
    fullscreen_requested = Signal(bool)
    live_nav_mode_changed = Signal(str)
    pip_requested = Signal()

    def __init__(self, _host, parent=None):
        super().__init__(parent)
        self._pip_keep_alive = False

    def stop_playback(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


def _make_studio(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    use_real_cinema: bool = False,
) -> window_mod.StudioWindow:
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr(window_mod, "LiveHubPage", _FakeLivePage)
    if not use_real_cinema:
        monkeypatch.setattr(window_mod, "CinemaHubPage", _SpyCinemaPage)
    monkeypatch.setattr(window_mod.StudioWindow, "_setup_tray", lambda _self: None)
    monkeypatch.setattr(window_mod.StudioWindow, "_setup_net_recovery", lambda _self: None)

    s = Settings()
    s.out_dir = str(tmp_path / "dl")
    s.check_updates = False
    win = window_mod.StudioWindow(s, start_in_tray=False, resume_restored=False)
    win.show()
    _flush(qapp)
    return win


def _close_studio(win: window_mod.StudioWindow, qapp: QApplication) -> None:
    win.quit_app(force=True)
    win.deleteLater()
    _flush(qapp)


# ---------------------------------------------------------------------------
# 1. Multi-Episode Natural Sorting & Exact Clicked Episode Index
# ---------------------------------------------------------------------------


def test_open_local_video_scans_and_naturally_sorts_numeric_siblings(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio(qapp, tmp_path, monkeypatch)
    try:
        series_dir = tmp_path / "dl" / "numeric_series"
        series_dir.mkdir(parents=True, exist_ok=True)

        # Create out-of-order numeric files 1..11 plus non-video & split-audio noise
        created: dict[int, Path] = {}
        for n in (10, 2, 11, 1, 3, 9, 4, 8, 5, 7, 6):
            p = series_dir / f"{n}.mp4"
            p.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            created[n] = p
        (series_dir / "cover.jpg").write_bytes(b"\xff\xd8\xff")
        (series_dir / "notes.txt").write_text("ignore", encoding="utf-8")
        (series_dir / "1.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
        (series_dir / "track.flac").write_bytes(b"fLaC")
        (series_dir / "1.og-audio.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
        sub_dir = series_dir / "extras"
        sub_dir.mkdir()
        (sub_dir / "bonus.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")

        ok = win.open_local_video_in_cinema(str(created[3]), resume_ms=0)
        assert ok is True
        assert win._current_workspace == "cinema"
        assert win._current_page == "cinema_watch"
        assert len(win.page_cinema.opened_calls) == 1

        item, auto_play, resume_entry = win.page_cinema.opened_calls[-1]
        assert auto_play is True
        assert item.title == "numeric_series"
        assert len(item.routes) == 1
        eps = item.routes[0].episodes
        assert len(eps) == 11
        expected_order = [created[n].resolve() for n in range(1, 12)]
        assert [Path(QUrl(ep.url).toLocalFile()).resolve() for ep in eps] == expected_order
        assert [ep.url for ep in eps] == [
            QUrl.fromLocalFile(str(p)).toString(QUrl.ComponentFormattingOption.FullyEncoded)
            for p in expected_order
        ]
        assert [ep.index for ep in eps] == list(range(11))
        assert [ep.name for ep in eps] == [str(n) for n in range(1, 12)]

        assert resume_entry is not None
        assert resume_entry.episode_index == 2
        assert resume_entry.episode_name == "3"
        assert resume_entry.episode_url == eps[2].url
        assert resume_entry.position_ms == 0

        # Click Episode 10 -> starts at index 9 with explicit resume_ms
        ok10 = win.open_local_video_in_cinema(str(created[10]), resume_ms=54_321)
        assert ok10 is True
        _item10, _auto10, resume10 = win.page_cinema.opened_calls[-1]
        assert resume10 is not None
        assert resume10.episode_index == 9
        assert resume10.episode_name == "10"
        assert resume10.episode_url == eps[9].url
        assert resume10.position_ms == 54_321
    finally:
        _close_studio(win, qapp)


def test_open_local_video_e01_to_e12_year_collision_and_unicode_paths(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio(qapp, tmp_path, monkeypatch)
    try:
        # 1) E01..E12 mixed video extensions
        ep_dir = tmp_path / "dl" / "SciFi_Show"
        ep_dir.mkdir(parents=True, exist_ok=True)
        ep_paths: list[Path] = []
        for idx in range(1, 13):
            ext = ".mkv" if idx % 3 == 0 else (".webm" if idx % 5 == 0 else ".mp4")
            p = ep_dir / f"E{idx:02d}{ext}"
            p.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            ep_paths.append(p)

        assert win.open_local_video_in_cinema(str(ep_paths[2]), resume_ms=42_500) is True
        item, _auto, resume = win.page_cinema.opened_calls[-1]
        eps = item.routes[0].episodes
        assert len(eps) == 12
        assert [ep.name for ep in eps] == [f"E{i:02d}" for i in range(1, 13)]
        assert resume is not None and resume.episode_index == 2 and resume.position_ms == 42_500
        assert adjacent_episode_index(eps, 2, 1) == 3
        assert adjacent_episode_index(eps, 2, -1) == 1

        # 2) Filenames containing shared year token ('Movie 2025 Part 1..3') stay navigable
        yr_dir = tmp_path / "dl" / "YearCollision"
        yr_dir.mkdir(parents=True, exist_ok=True)
        yr_paths = []
        for idx in (1, 2, 3):
            p = yr_dir / f"Movie 2025 Part {idx}.mp4"
            p.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            yr_paths.append(p)

        assert win.open_local_video_in_cinema(str(yr_paths[1])) is True
        item_yr, _auto_yr, res_yr = win.page_cinema.opened_calls[-1]
        yr_eps = item_yr.routes[0].episodes
        assert len(yr_eps) == 3
        assert res_yr is not None and res_yr.episode_index == 1
        assert adjacent_episode_index(yr_eps, 0, 1) == 1
        assert adjacent_episode_index(yr_eps, 1, 1) == 2
        assert adjacent_episode_index(yr_eps, 1, -1) == 0

        # 3) Unicode & special characters ('#', spaces) round-trip cleanly via QUrl
        cjk_dir = tmp_path / "dl" / "中文合集 #1"
        cjk_dir.mkdir(parents=True, exist_ok=True)
        cjk_files = {}
        for idx in (10, 2, 1):
            p = cjk_dir / f"第{idx}集 #测试.mp4"
            p.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            cjk_files[idx] = p

        assert win.open_local_video_in_cinema(str(cjk_files[2])) is True
        item_cjk, _auto_cjk, res_cjk = win.page_cinema.opened_calls[-1]
        cjk_eps = item_cjk.routes[0].episodes
        assert [Path(QUrl(e.url).toLocalFile()).resolve() for e in cjk_eps] == [
            cjk_files[1].resolve(),
            cjk_files[2].resolve(),
            cjk_files[10].resolve(),
        ]
        assert res_cjk is not None and res_cjk.episode_index == 1
    finally:
        _close_studio(win, qapp)


# ---------------------------------------------------------------------------
# 2. Real CinemaHubPage Episode Index + Live file: Progress Writeback
# ---------------------------------------------------------------------------


def test_real_cinema_hub_opens_episode_3_and_writes_progress_live_to_library(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio(qapp, tmp_path, monkeypatch, use_real_cinema=True)
    try:
        out_dir = Path(win.s.out_dir)
        show_dir = out_dir / "bilibili" / "三体合集"
        show_dir.mkdir(parents=True, exist_ok=True)
        ep_files: list[Path] = []
        for idx in range(1, 7):
            p = show_dir / f"E{idx:02d}.mp4"
            p.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            ep_files.append(p)

        # Register into real Library + LibraryPage with isolated LibraryPlaybackStore
        lib = win.library or Library(library_file())
        if win.library is None:
            win._adopt_library(lib)
        for p in ep_files:
            lib.add_file(p, root=out_dir)

        win.switch_page("library")
        pg_lib = win.page_library
        pg_lib._playback_store = LibraryPlaybackStore(tmp_path)
        pg_lib.refresh()
        _flush(qapp)

        model_notified: list[int] = []
        pg_lib.model.dataChanged.connect(lambda tl, _br, *_a: model_notified.append(tl.row()))

        # Ensure real CinemaHubPage exists and stub only player.play_episode (no real decoder)
        pg_cinema = win._ensure_cinema_page()
        pg_cinema._ensure_watch_view()
        played_eps: list[tuple[object, object, int]] = []
        monkeypatch.setattr(
            pg_cinema.player,
            "play_episode",
            lambda item, route, ep, resume_ms=0, **_kw: (played_eps.append((item, ep, int(resume_ms))), True)[1],
        )

        # Open Episode 3 (index 2) from Library -> Cinema
        assert win.open_local_video_in_cinema(str(ep_files[2]), resume_ms=0) is True
        _flush(qapp)

        assert pg_cinema._cur_item is not None
        assert len(pg_cinema._cur_item.routes[0].episodes) == 6
        assert pg_cinema._cur_ep_idx == 2
        assert len(played_eps) >= 1
        cur_item, started_ep, started_resume = played_eps[-1]
        assert started_ep.index == 2
        assert Path(QUrl(started_ep.url).toLocalFile()).resolve() == ep_files[2].resolve()
        assert started_resume == 0

        # Emit real-time CinemaPlayerWidget progress_snapshot for Episode 3 -> syncs to Library immediately!
        route = cur_item.routes[0]
        ep3 = route.episodes[2]
        ep4 = route.episodes[3]
        pg_cinema.player.progress_snapshot.emit(
            cur_item, route.name, ep3.index, ep3.name, ep3.url, 48_000, 120_000
        )
        _flush(qapp)

        # 1) Live LibraryPage._playback_store updated immediately (Lightbox reads this!)
        assert pg_lib._playback_store.get_resume_ms(str(ep_files[2])) == 48_000
        # 2) Persisted on disk in library_playback.json
        fresh_store = LibraryPlaybackStore(tmp_path)
        assert fresh_store.get_resume_ms(str(ep_files[2])) == 48_000
        # 3) Live LibraryModel emitted dataChanged so visible resume badges repaint immediately
        assert len(model_notified) >= 1

        # Watching Episode 4 writes independently without clobbering Episode 3
        pg_cinema.player.progress_snapshot.emit(
            cur_item, route.name, ep4.index, ep4.name, ep4.url, 72_000, 120_000
        )
        _flush(qapp)
        assert pg_lib._playback_store.get_resume_ms(str(ep_files[2])) == 48_000
        assert pg_lib._playback_store.get_resume_ms(str(ep_files[3])) == 72_000

        # Transient <2000ms snapshot does NOT clobber Episode 4's saved resume position
        pg_cinema.player.progress_snapshot.emit(
            cur_item, route.name, ep4.index, ep4.name, ep4.url, 600, 120_000
        )
        _flush(qapp)
        assert pg_lib._playback_store.get_resume_ms(str(ep_files[3])) == 72_000

        # Online https:// stream snapshot is ignored (never pollutes library_playback.json)
        before_all = pg_lib._playback_store.load_all()
        pg_cinema.player.progress_snapshot.emit(
            cur_item, "在线线路", 0, "第1集", "https://cdn.example.com/live/ep1.m3u8", 60_000, 120_000
        )
        _flush(qapp)
        assert pg_lib._playback_store.load_all() == before_all

        # Re-opening Lightbox on Episode 3 immediately picks up Cinema's live 48_000ms resume position
        assert pg_lib._playback_store.get_resume_ms(str(ep_files[2])) == 48_000
        fake_mp = SimpleNamespace(
            _pos=0,
            setPosition=lambda ms: setattr(fake_mp, "_pos", int(ms)),
            play=lambda: None,
            pause=lambda: None,
            stop=lambda: None,
            position=lambda: fake_mp._pos,
            duration=lambda: 120_000,
        )
        monkeypatch.setattr(pg_lib.lightbox, "_mp", fake_mp, raising=False)
        monkeypatch.setattr(pg_lib.lightbox, "_current_file_path", lambda: str(ep_files[2]))
        pg_lib._attach_lightbox_playback(autoplay=False)
        assert pg_lib._pending_resume_ms == 48_000
        assert fake_mp._pos == 48_000

        # Completing Episode 3 (>= max(dur - 3000, 95%)) marks completed=True & resets resume_ms to 0
        pg_cinema.player.progress_snapshot.emit(
            cur_item, route.name, ep3.index, ep3.name, ep3.url, 118_000, 120_000
        )
        _flush(qapp)
        assert pg_lib._playback_store.get_resume_ms(str(ep_files[2])) == 0
        reloaded = LibraryPlaybackStore(tmp_path).load_all()
        ep3_rec = reloaded[LibraryPlaybackStore.normalize_key(str(ep_files[2]))]
        assert ep3_rec["completed"] is True
        assert ep3_rec["position_ms"] == 0
    finally:
        _close_studio(win, qapp)


def test_file_progress_writeback_before_library_page_init_and_lazy_handoff(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_dir = tmp_path / "app_data_isolated"
    store_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(page_library_mod, "app_dir", lambda: store_dir)
    monkeypatch.setattr(window_mod, "app_dir", lambda: store_dir)

    win = _make_studio(qapp, tmp_path, monkeypatch)
    try:
        assert win._page_library is None
        folder = tmp_path / "dl" / "lazy_show"
        folder.mkdir(parents=True, exist_ok=True)
        ep1 = folder / "E01.mp4"
        ep2 = folder / "E02.mp4"
        ep3 = folder / "E03.mp4"
        for p in (ep1, ep2, ep3):
            p.write_bytes(b"\x00\x00\x00\x18ftypmp42")

        assert win.open_local_video_in_cinema(str(ep3), resume_ms=0) is True
        item, _auto, _res = win.page_cinema.opened_calls[-1]
        ep3_obj = item.routes[0].episodes[2]

        # Emit progress while LibraryPage has NEVER been constructed yet
        win.page_cinema.player.progress_snapshot.emit(
            item, item.routes[0].name, 2, ep3_obj.name, ep3_obj.url, 35_000, 100_000
        )
        _flush(qapp)

        # LibraryPage remains lazily unconstructed!
        assert win._page_library is None
        # Yet library_playback.json on disk already has Episode 3's 35s resume position
        assert (store_dir / "library_playback.json").is_file()
        assert LibraryPlaybackStore(store_dir).get_resume_ms(str(ep3)) == 35_000

        # Re-opening ep3 with resume_ms=0 auto-resumes from stored 35_000ms
        assert win.open_local_video_in_cinema(str(ep3), resume_ms=0) is True
        _item2, _auto2, res2 = win.page_cinema.opened_calls[-1]
        assert res2 is not None and res2.episode_index == 2 and res2.position_ms == 35_000

        # Hydrating LibraryPage flushes & closes _local_playback_store cleanly and sees 35_000ms
        lib_pg = win.page_library
        assert win._local_playback_store is None
        assert lib_pg._playback_store.get_resume_ms(str(ep3)) == 35_000
    finally:
        _close_studio(win, qapp)


# ---------------------------------------------------------------------------
# 3. Wave-2 E05 Delegation, Idempotent Binding & Edge Cases
# ---------------------------------------------------------------------------


def test_wave2_e05_delegation_when_helpers_present(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio(qapp, tmp_path, monkeypatch)
    try:
        folder = tmp_path / "dl" / "wave2_show"
        folder.mkdir(parents=True, exist_ok=True)
        ep1 = folder / "ep01.mp4"
        ep2 = folder / "ep02.mp4"
        ep1.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        ep2.write_bytes(b"\x00\x00\x00\x18ftypmp42")

        collect_calls: list[Path] = []
        record_calls: list[tuple[str, int, int]] = []

        def _fake_collect(path_or_item, *, sibling_paths=None):
            del sibling_paths
            collect_calls.append(Path(path_or_item))
            return ([("第1集 · 开篇", ep1), ("第2集 · 续篇", ep2)], 1)

        def _fake_record(file_url_or_path, pos_ms, dur_ms=0):
            record_calls.append((str(file_url_or_path), int(pos_ms), int(dur_ms)))
            return {"position_ms": int(pos_ms), "duration_ms": int(dur_ms)}

        monkeypatch.setattr(page_library_mod, "collect_sibling_video_episodes", _fake_collect, raising=False)
        monkeypatch.setattr(page_library_mod, "record_library_file_progress", _fake_record, raising=False)

        assert win.open_local_video_in_cinema(str(ep2)) is True
        assert len(collect_calls) == 1
        item, _auto, res = win.page_cinema.opened_calls[-1]
        assert [e.name for e in item.routes[0].episodes] == ["第1集 · 开篇", "第2集 · 续篇"]
        assert res is not None and res.episode_index == 1 and res.episode_name == "第2集 · 续篇"

        # Emit progress -> delegates cleanly to record_library_file_progress
        win.page_cinema.player.progress_snapshot.emit(
            item, item.routes[0].name, 1, "第2集 · 续篇", item.routes[0].episodes[1].url, 22_000, 90_000
        )
        _flush(qapp)
        assert len(record_calls) == 1
        assert os.path.normcase(os.path.abspath(record_calls[0][0])) == os.path.normcase(os.path.abspath(str(ep2)))
        assert record_calls[0][1:] == (22_000, 90_000)
    finally:
        _close_studio(win, qapp)


def test_open_local_video_edge_cases_and_idempotent_binding_and_close_flush(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio(qapp, tmp_path, monkeypatch)
    try:
        assert win.open_local_video_in_cinema("") is False
        assert win.open_local_video_in_cinema(str(tmp_path / "does_not_exist.mp4")) is False

        # Single-file folder retains single-file name & URI compatibility
        single_dir = tmp_path / "dl" / "solo_clip"
        single_dir.mkdir(parents=True, exist_ok=True)
        solo = single_dir / "demo_clip.mp4"
        solo.write_bytes(b"\x00\x00\x00\x18ftypmp42")

        # Accepting file:/// URI input directly works cleanly
        solo_uri = QUrl.fromLocalFile(str(solo.resolve())).toString(QUrl.ComponentFormattingOption.FullyEncoded)
        assert win.open_local_video_in_cinema(solo_uri, resume_ms=12_000) is True
        item, _auto, res = win.page_cinema.opened_calls[-1]
        assert len(item.routes[0].episodes) == 1
        assert item.routes[0].episodes[0].name == "demo_clip.mp4"
        assert item.routes[0].episodes[0].url == solo.resolve().as_uri()
        assert res is not None and res.episode_index == 0 and res.position_ms == 12_000

        # Repeated binding calls never double-connect progress_snapshot
        win._bind_cinema_local_progress_sync(win.page_cinema, force=True)
        win._bind_cinema_local_progress_sync(win.page_cinema, force=True)
        win.open_local_video_in_cinema(str(solo), resume_ms=12_000)

        writes: list[tuple[str, int, int]] = []
        orig_rec = win._record_local_file_playback_progress
        monkeypatch.setattr(
            win,
            "_record_local_file_playback_progress",
            lambda u, p, d=0: (writes.append((u, p, d)), orig_rec(u, p, d))[1],
        )
        win.page_cinema.player.progress_snapshot.emit(
            item, item.routes[0].name, 0, "demo_clip.mp4", solo_uri, 25_000, 90_000
        )
        _flush(qapp)
        assert len(writes) == 1

        # Player window close & back signals trigger store flush cleanly
        flushes: list[int] = []
        monkeypatch.setattr(win, "_flush_local_playback_store", lambda: flushes.append(1))
        win.page_cinema._player_win.closed_by_user.emit()
        win.page_cinema._player_win.back_requested.emit()
        _flush(qapp)
        assert len(flushes) == 2
    finally:
        _close_studio(win, qapp)


# ---------------------------------------------------------------------------
# 4. Static Hygiene Gate for E06 Changes
# ---------------------------------------------------------------------------


def test_e06_window_static_hygiene_no_hex_lf_tooltips_and_no_bare_except() -> None:
    raw = WINDOW_PATH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "window.py must not have UTF-8 BOM"
    assert b"\r\n" not in raw, "window.py must use pure LF line endings"
    src = raw.decode("utf-8")

    hex_hits = re.findall(r"#[0-9a-fA-F]{6}\b", src)
    assert hex_hits == [], f"window.py contains hardcoded hex colors: {hex_hits}"

    tree = ast.parse(src)
    assert tooltip_violations("studio/window.py", tree) == []
    assert hype_violations("studio/window.py", tree) == []
    assert brand_violations("studio/window.py", tree) == []

    e06_fn_names = {
        "_natural_episode_sort_key",
        "_local_file_to_url",
        "_file_url_to_local_path",
        "_label_sibling_video_paths",
        "_scan_sibling_local_videos",
        "_collect_local_video_episodes",
        "_bind_cinema_local_progress_sync",
        "_get_or_create_local_playback_store",
        "_flush_local_playback_store",
        "_get_local_resume_ms",
        "_notify_library_playback_updated",
        "_record_local_file_playback_progress",
        "_on_cinema_progress_snapshot_for_library",
        "open_local_video_in_cinema",
    }
    bare_except_hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in e06_fn_names:
            for sub in ast.walk(node):
                if isinstance(sub, ast.ExceptHandler):
                    is_bare = sub.type is None or (isinstance(sub.type, ast.Name) and sub.type.id == "Exception")
                    if is_bare and len(sub.body) == 1 and isinstance(sub.body[0], ast.Pass):
                        bare_except_hits.append(f"{node.name}:{sub.lineno}")
    assert bare_except_hits == [], f"E06 functions contain bare except pass: {bare_except_hits}"
