"""COZONE v1.0.4 Music regression & verification suite (B09, B10, B11).

All tests run strictly offline under isolated directories and real Qt offscreen widgets
mounted with the ``obsidian`` Studio theme.
"""
from __future__ import annotations

import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import settings as S
from cozone.core.free_music_hub import FreeMusicTrack, ResolvedStream
from cozone.core.music_library_store import LrcLine
from cozone.core.settings import Settings
from cozone.gui.studio import page_music as PM
from cozone.gui.studio.theme import studio_theme
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", app=qapp)
    return qapp


def _pump_until(app: QApplication, pred, *, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if pred():
            return
        time.sleep(0.01)
    app.processEvents()
    if not pred():
        raise TimeoutError("Timed out waiting for Qt async condition")


def _pump_ms(app: QApplication, ms: int = 120) -> None:
    deadline = time.monotonic() + (ms / 1000.0)
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)


def _save_shot(widget, filename: str) -> None:
    shots_dir = os.environ.get("V104_SHOTS", "").strip()
    if not shots_dir:
        return
    out_dir = Path(shots_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance()
    if app is not None:
        studio_theme.apply("obsidian", app=app)
        app.processEvents()
    pix = widget.grab()
    assert not pix.isNull(), f"grab() produced null pixmap for {filename}"
    target = out_dir / filename
    assert pix.save(str(target)), f"Failed to save screenshot {target}"
    assert target.is_file() and target.stat().st_size > 0


def _make_isolated_music_page(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    admit_fn=None,
):
    studio_theme.apply("obsidian", app=app)
    app_root = tmp_path / "appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(PM, "app_dir", lambda: app_root)

    toasts: list[str] = []
    submissions: list[bool] = []
    sources: list[str] = []

    def _default_admit(text: str, **_kw):
        lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
        return (len(lines), 0, [])

    host = SimpleNamespace(
        s=SimpleNamespace(out_dir=str(out_dir), proxy_for=lambda *_a: ""),
        admit_text=admit_fn or _default_admit,
        toast_requested=SimpleNamespace(emit=lambda msg: toasts.append(str(msg))),
        open_accounts=lambda *_a, **_kw: None,
    )
    page = PM.MusicHubPage(host)
    page._prefetch_track_covers = lambda *_a, **_kw: None
    page._prefetch_covers = lambda *_a, **_kw: None

    def _fake_start_media_source(qurl, *, resume_ms: int = 0, autoplay: bool = True, source_key: str = "") -> None:
        _ = resume_ms
        url_s = qurl.toString() if hasattr(qurl, "toString") else str(qurl)
        sources.append(url_s)
        page._active_media_source_key = source_key or url_s
        page._user_paused_or_stopped = not bool(autoplay)
        page._stopped_naturally = False
        page._set_playing_ui(bool(autoplay))

    page._start_media_source = _fake_start_media_source
    page.submitted.connect(lambda: submissions.append(True))
    page.resize(1180, 760)
    page.show()
    app.processEvents()
    return page, host, toasts, submissions, sources


def _make_studio_window_on_music(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    studio_theme.apply("obsidian", app=app)
    app_root = tmp_path / "studio_appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "studio_downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(PM, "app_dir", lambda: app_root)

    settings = Settings()
    settings.out_dir = str(out_dir)
    settings.theme = "obsidian"
    settings.check_updates = False
    settings.auto_update_kernel = False
    settings.watch_clipboard = False
    settings.minimize_to_tray = False
    settings.restore_tasks = False

    win = StudioWindow(settings)
    if win.page_cinema is not None:
        win.page_cinema._init_load_timer.stop()
    win.host.set_paused(True)
    win.resize(1260, 830)
    win.show()
    win.switch_workspace("music", target_page="music_discover")
    app.processEvents()

    page = win.page_music
    assert page is not None
    page._prefetch_track_covers = lambda *_a, **_kw: None
    page._prefetch_covers = lambda *_a, **_kw: None

    toasts: list[str] = []
    submissions: list[bool] = []
    win.host.toast_requested.connect(lambda msg: toasts.append(str(msg)))
    page.submitted.connect(lambda: submissions.append(True))
    return win, page, toasts, submissions


# ============================================================================
# B09: 音乐切曲请求代际与曲目身份校验
# ============================================================================


def test_b09_delayed_resolve_success_does_not_overwrite_same_index_direct_track(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delayed stream & lyrics for A at index 0 must never overwrite direct podcast B at index 0."""
    page, _host, _toasts, _submissions, sources = _make_isolated_music_page(app, tmp_path, monkeypatch)
    stream_started = threading.Event()
    stream_proceed = threading.Event()
    lyrics_started = threading.Event()
    lyrics_proceed = threading.Event()

    def _delayed_resolve(track, quality, *, stop=None):
        _ = (track, quality, stop)
        stream_started.set()
        stream_proceed.wait(4.0)
        return ResolvedStream("https://example.org/A.flac", "lossless", "无损 FLAC", "FLAC", "qq", "QQ音乐")

    def _delayed_lyrics(title, artist, **_kw):
        _ = (title, artist)
        lyrics_started.set()
        lyrics_proceed.wait(4.0)
        return [LrcLine(time_ms=1000, text="迟到的A歌曲歌词")]

    monkeypatch.setattr(page._hub, "resolve_stream", _delayed_resolve)
    monkeypatch.setattr(PM, "fetch_lyrics_for_track", _delayed_lyrics)

    try:
        track_a = FreeMusicTrack("qq:1", "qq", "1", "晴天A", "歌手A", album="专辑A", duration_s=260)
        track_b = PM._MusicQueueTrack(
            track_id="podcast:2",
            title="播客漫游B",
            artist="主播B",
            album="科技周刊",
            source="podcast",
            source_label="播客",
            spec_badge="PODCAST",
            codec="MP3",
            url="https://example.org/B.mp3",
            duration_s=1800,
        )

        page.set_section("music_player")
        page._play_free_track_list([track_a])
        assert stream_started.wait(3.0)
        assert lyrics_started.wait(3.0)

        # Switch immediately to direct podcast B at the SAME queue index 0
        page._tracklist_is_podcast = True
        page._tracklist_podcast_episodes = [track_b]
        page._on_play_all_tracklist()

        assert sources == ["https://example.org/B.mp3"]
        assert page.current_track_summary()[0] == "播客漫游B"
        assert page.is_playing() is True

        # Let delayed A stream & lyrics complete out-of-order
        stream_proceed.set()
        lyrics_proceed.set()
        _pump_until(app, lambda: page._stream_worker is None and page._lyrics_worker is None)
        _pump_ms(app, 80)

        # Player URL, queue track identity, title, lyrics, and playback state must remain B
        assert sources == ["https://example.org/B.mp3"]
        assert page._queue[0].track_id == "podcast:2"
        assert page._queue[0].source == "podcast"
        assert page._queue[0].url == "https://example.org/B.mp3"
        assert page.current_track_summary()[0] == "播客漫游B"
        assert page.stage_title_lbl.text() == "播客漫游B"
        assert "晴天A" not in page.bar_title_lbl.text()
        assert page._lrc_lines == []
        lrc_texts = [page.lrc_list.item(i).text() for i in range(page.lrc_list.count())]
        assert all("迟到的A歌曲歌词" not in t for t in lrc_texts)
        assert page.is_playing() is True

        _save_shot(page, "B09-same-index-switch.png")
    finally:
        stream_proceed.set()
        lyrics_proceed.set()
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_b09_delayed_resolve_error_and_cancel_do_not_corrupt_active_track(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Late error or cancellation from stale resolve A must not stop B or display error banner."""
    page, _host, toasts, _submissions, sources = _make_isolated_music_page(app, tmp_path, monkeypatch)
    page._fetch_online_lyrics_if_needed = lambda *_a, **_kw: None

    err_started = threading.Event()
    err_proceed = threading.Event()
    cancel_started = threading.Event()
    cancel_proceed = threading.Event()
    observed_stop_flags: list[bool] = []

    mode = {"kind": "error"}

    def _resolve(track, quality, *, stop=None):
        _ = (track, quality)
        if mode["kind"] == "error":
            err_started.set()
            err_proceed.wait(4.0)
            raise RuntimeError("上游音源网关超时")
        cancel_started.set()
        cancel_proceed.wait(4.0)
        observed_stop_flags.append(bool(stop and stop()))
        return None

    monkeypatch.setattr(page._hub, "resolve_stream", _resolve)

    try:
        track_a1 = FreeMusicTrack("qq:11", "qq", "11", "慢解析曲A1", "歌手A1")
        track_b1 = PM._MusicQueueTrack(
            track_id="podcast:21",
            title="直连节目B1",
            artist="主播B1",
            source="podcast",
            url="https://example.org/B1.mp3",
        )
        page._play_free_track_list([track_a1])
        assert err_started.wait(3.0)

        page._tracklist_is_podcast = True
        page._tracklist_podcast_episodes = [track_b1]
        page._on_play_all_tracklist()
        toasts.clear()

        err_proceed.set()
        _pump_until(app, lambda: page._stream_worker is None)
        _pump_ms(app, 80)

        assert sources == ["https://example.org/B1.mp3"]
        assert page.is_playing() is True
        assert page.current_track_summary()[0] == "直连节目B1"
        assert "解析失败" not in page.bar_sub_lbl.text()
        assert "解析失败" not in page.stage_telemetry_lbl.text()
        assert all("解析失败" not in t for t in toasts)

        # Now test explicit cancellation visibility during switch from A2 -> direct B2
        mode["kind"] = "cancel"
        track_a2 = FreeMusicTrack("wy:12", "wy", "12", "待取消曲A2", "歌手A2")
        track_b2 = PM._MusicQueueTrack(
            track_id="podcast:22",
            title="直连节目B2",
            artist="主播B2",
            source="podcast",
            url="https://example.org/B2.mp3",
        )
        page._tracklist_is_podcast = False
        page._play_free_track_list([track_a2])
        assert cancel_started.wait(3.0)

        page._tracklist_is_podcast = True
        page._tracklist_podcast_episodes = [track_b2]
        page._on_play_all_tracklist()

        cancel_proceed.set()
        _pump_ms(app, 120)

        assert observed_stop_flags == [True]
        assert sources == ["https://example.org/B1.mp3", "https://example.org/B2.mp3"]
        assert page.current_track_summary()[0] == "直连节目B2"
        assert page.is_playing() is True
    finally:
        err_proceed.set()
        cancel_proceed.set()
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_b09_clear_queue_invalidates_inflight_stream_and_lyrics(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clearing the queue while A is resolving must block late stream & lyrics from starting playback."""
    page, _host, _toasts, _submissions, sources = _make_isolated_music_page(app, tmp_path, monkeypatch)
    s_started = threading.Event()
    s_proceed = threading.Event()
    l_started = threading.Event()
    l_proceed = threading.Event()

    def _resolve(_tr, _q, *, stop=None):
        _ = stop
        s_started.set()
        s_proceed.wait(4.0)
        return ResolvedStream("https://example.org/after_clear.flac", "lossless", "FLAC", "FLAC", "qq", "QQ")

    def _lyrics(*_a, **_kw):
        l_started.set()
        l_proceed.wait(4.0)
        return [LrcLine(time_ms=500, text="清空后不应出现的歌词")]

    monkeypatch.setattr(page._hub, "resolve_stream", _resolve)
    monkeypatch.setattr(PM, "fetch_lyrics_for_track", _lyrics)

    try:
        page.set_section("music_player")
        page._play_free_track_list([FreeMusicTrack("qq:99", "qq", "99", "待清空曲目A", "歌手A")])
        assert s_started.wait(3.0)
        assert l_started.wait(3.0)

        seq_before = page._resolve_seq
        lseq_before = page._lyrics_seq
        page._clear_queue()
        assert page._resolve_seq > seq_before
        assert page._lyrics_seq > lseq_before

        s_proceed.set()
        l_proceed.set()
        _pump_until(app, lambda: page._stream_worker is None and page._lyrics_worker is None)
        _pump_ms(app, 100)

        assert sources == []
        assert page._queue == []
        assert page._queue_index == -1
        assert page.is_playing() is False
        assert page.stage_title_lbl.text() == "未播放"
        assert page._lrc_lines == []

        _save_shot(page, "B09-clear-queue.png")
    finally:
        s_proceed.set()
        l_proceed.set()
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_b09_rapid_switch_a_to_b_to_c_keeps_only_c_stream_and_lyrics(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rapid A -> B -> C (including online -> online -> direct and online -> online -> online) keeps only C."""
    page, _host, _toasts, _submissions, sources = _make_isolated_music_page(app, tmp_path, monkeypatch)

    gates = {
        "1": (threading.Event(), threading.Event()),
        "2": (threading.Event(), threading.Event()),
        "3": (threading.Event(), threading.Event()),
    }
    lrc_gates = {
        "曲A": (threading.Event(), threading.Event()),
        "曲B": (threading.Event(), threading.Event()),
        "曲C": (threading.Event(), threading.Event()),
    }

    def _resolve(track, _q, *, stop=None):
        _ = stop
        started_ev, proceed_ev = gates[track.rid]
        started_ev.set()
        proceed_ev.wait(4.0)
        return ResolvedStream(
            f"https://example.org/{track.rid}.flac",
            "lossless",
            "无损 FLAC",
            "FLAC",
            "qq",
            "QQ音乐",
        )

    def _lyrics(title, _artist, **_kw):
        started_ev, proceed_ev = lrc_gates[title]
        started_ev.set()
        proceed_ev.wait(4.0)
        return [LrcLine(time_ms=1000, text=f"{title}-专属歌词")]

    monkeypatch.setattr(page._hub, "resolve_stream", _resolve)
    monkeypatch.setattr(PM, "fetch_lyrics_for_track", _lyrics)

    try:
        # Phase 1: Rapid A (online) -> B (online) -> C_direct (direct podcast at index 0)
        tr_a = FreeMusicTrack("qq:1", "qq", "1", "曲A", "歌手A")
        tr_b = FreeMusicTrack("qq:2", "qq", "2", "曲B", "歌手B")
        tr_c_direct = PM._MusicQueueTrack(
            track_id="podcast:c0",
            title="直连曲C0",
            artist="主播C0",
            source="podcast",
            url="https://example.org/C0.mp3",
        )

        page._play_free_track_list([tr_a])
        assert gates["1"][0].wait(3.0) and lrc_gates["曲A"][0].wait(3.0)

        page._play_free_track_list([tr_b])
        assert gates["2"][0].wait(3.0) and lrc_gates["曲B"][0].wait(3.0)

        page._tracklist_is_podcast = True
        page._tracklist_podcast_episodes = [tr_c_direct]
        page._on_play_all_tracklist()
        assert sources == ["https://example.org/C0.mp3"]

        # Both B and A arrive late after C_direct is already active
        gates["2"][1].set()
        lrc_gates["曲B"][1].set()
        gates["1"][1].set()
        lrc_gates["曲A"][1].set()
        _pump_until(app, lambda: page._stream_worker is None and page._lyrics_worker is None)
        _pump_ms(app, 80)

        assert sources == ["https://example.org/C0.mp3"]
        assert page._queue[0].url == "https://example.org/C0.mp3"
        assert page.current_track_summary()[0] == "直连曲C0"
        assert page._lrc_lines == []
        assert page.is_playing() is True

        # Phase 2: Rapid A -> B -> C (online) where C resolves first
        gates["1"] = (threading.Event(), threading.Event())
        gates["2"] = (threading.Event(), threading.Event())
        lrc_gates["曲A"] = (threading.Event(), threading.Event())
        lrc_gates["曲B"] = (threading.Event(), threading.Event())
        tr_c = FreeMusicTrack("qq:3", "qq", "3", "曲C", "歌手C")

        page._tracklist_is_podcast = False
        sources.clear()
        page._play_free_track_list([tr_a])
        assert gates["1"][0].wait(3.0)
        page._play_free_track_list([tr_b])
        assert gates["2"][0].wait(3.0)
        page._play_free_track_list([tr_c])
        assert gates["3"][0].wait(3.0) and lrc_gates["曲C"][0].wait(3.0)

        gates["3"][1].set()
        lrc_gates["曲C"][1].set()
        _pump_until(app, lambda: sources == ["https://example.org/3.flac"] and len(page._lrc_lines) == 1)

        gates["2"][1].set()
        lrc_gates["曲B"][1].set()
        gates["1"][1].set()
        lrc_gates["曲A"][1].set()
        _pump_ms(app, 100)

        assert sources == ["https://example.org/3.flac"]
        assert page._queue[0].url == "https://example.org/3.flac"
        assert page.current_track_summary()[0] == "曲C"
        assert [ln.text for ln in page._lrc_lines] == ["曲C-专属歌词"]
        assert page.is_playing() is True
    finally:
        for _, ev in gates.values():
            ev.set()
        for _, ev in lrc_gates.values():
            ev.set()
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_b09_page_shutdown_and_destroy_ignore_late_resolvers(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Late stream/lyrics completions after shutdown + widget destruction must neither crash nor play."""
    page, _host, toasts, _submissions, sources = _make_isolated_music_page(app, tmp_path, monkeypatch)
    s_started = threading.Event()
    s_proceed = threading.Event()
    l_started = threading.Event()
    l_proceed = threading.Event()

    def _resolve(_tr, _q, *, stop=None):
        _ = stop
        s_started.set()
        s_proceed.wait(4.0)
        return ResolvedStream("https://example.org/destroyed.flac", "lossless", "FLAC", "FLAC", "qq", "QQ")

    def _lyrics(*_a, **_kw):
        l_started.set()
        l_proceed.wait(4.0)
        return [LrcLine(time_ms=1000, text="销毁后歌词")]

    monkeypatch.setattr(page._hub, "resolve_stream", _resolve)
    monkeypatch.setattr(PM, "fetch_lyrics_for_track", _lyrics)

    try:
        page._play_free_track_list([FreeMusicTrack("qq:77", "qq", "77", "销毁前曲目", "歌手Z")])
        assert s_started.wait(3.0)
        assert l_started.wait(3.0)

        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()

        s_proceed.set()
        l_proceed.set()
        _pump_ms(app, 160)

        assert sources == []
        assert toasts == []
    finally:
        s_proceed.set()
        l_proceed.set()


# ============================================================================
# B10: 加入当前曲与加入歌单幂等 + 保留心形切换语义 + 未播放提示
# ============================================================================


def test_b10_add_current_to_default_favorites_triple_click_and_restart_idempotent(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clicking '加入当前曲' 3 times on default favorites must keep 1 item across clicks & restart."""
    page, _host, toasts, _submissions, _sources = _make_isolated_music_page(app, tmp_path, monkeypatch)
    track = PM._MusicQueueTrack(
        track_id="qq:101",
        title="夜曲",
        artist="周杰伦",
        album="十一月的萧邦",
        source="qq",
        source_label="QQ音乐",
        free_track=FreeMusicTrack("qq:101", "qq", "101", "夜曲", "周杰伦", album="十一月的萧邦"),
    )

    page2 = None
    try:
        page._queue = [track]
        page._queue_index = 0
        page._update_now_playing_metadata(track)
        page.set_section("music_library")
        app.processEvents()

        counts = [len(page._library_store.list_favorites())]
        for _ in range(3):
            page.pl_add_cur_btn.click()
            app.processEvents()
            counts.append(len(page._library_store.list_favorites()))

        assert counts == [0, 1, 1, 1]
        assert page._current_is_fav is True
        assert page.fav_list.count() == 1
        assert page.fav_list.item(0).data(PM.Qt.UserRole)["track_id"] == "qq:101"
        assert "1 首" in page.fav_stats_lbl.text()
        assert all("移出" not in msg for msg in toasts)
        assert any("已在" in msg for msg in toasts[1:]) or not page.pl_add_cur_btn.isEnabled()

        _save_shot(page, "B10-favorites-idempotent.png")

        # Shut down and restart a fresh MusicHubPage sharing the same isolated SQLite DB
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()

        page2, _host2, _toasts2, _sub2, _src2 = _make_isolated_music_page(app, tmp_path, monkeypatch)
        page2.set_section("music_library")
        app.processEvents()

        assert len(page2._library_store.list_favorites()) == 1
        assert page2.fav_list.count() == 1
        assert page2.fav_list.item(0).data(PM.Qt.UserRole)["track_id"] == "qq:101"

        # Explicit removal action removes the favorite cleanly
        page2.fav_list.setCurrentRow(0)
        app.processEvents()
        assert hasattr(page2, "pl_remove_track_btn") and page2.pl_remove_track_btn.isEnabled()
        page2.pl_remove_track_btn.click()
        app.processEvents()
        assert len(page2._library_store.list_favorites()) == 0
    finally:
        if page2 is not None:
            page2.shutdown()
            page2.close()
            page2.deleteLater()
        elif not page._shut:
            page.shutdown()
            page.close()
            page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_b10_add_current_to_custom_playlist_triple_click_and_restart_idempotent(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clicking '加入当前曲' 3 times on a custom playlist keeps 1 item in SQLite & UI across restart."""
    page, _host, toasts, _submissions, _sources = _make_isolated_music_page(app, tmp_path, monkeypatch)
    track = PM._MusicQueueTrack(
        track_id="wy:202",
        title="稻香",
        artist="周杰伦",
        album="魔杰座",
        source="wy",
        source_label="网易云",
        free_track=FreeMusicTrack("wy:202", "wy", "202", "稻香", "周杰伦", album="魔杰座"),
    )

    page2 = None
    try:
        page._queue = [track]
        page._queue_index = 0
        page._update_now_playing_metadata(track)
        page.set_section("music_library")
        pl = page.create_user_playlist("深夜HiFi精选")
        assert pl is not None
        pid = pl["id"]
        toasts.clear()

        counts = [len(page._library_store.get_playlist_tracks(pid))]
        for _ in range(3):
            page.pl_add_cur_btn.click()
            app.processEvents()
            counts.append(len(page._library_store.get_playlist_tracks(pid)))

        assert counts == [0, 1, 1, 1]
        assert page.fav_list.count() == 1
        assert page.fav_list.item(0).data(PM.Qt.UserRole)["track_id"] == "wy:202"
        assert "1 首" in page.fav_stats_lbl.text()
        assert any("已在" in msg for msg in toasts[1:]) or not page.pl_add_cur_btn.isEnabled()

        _save_shot(page, "B10-custom-playlist-idempotent.png")

        # Restart and verify custom playlist still holds exactly 1 row
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()

        page2, _host2, _toasts2, _sub2, _src2 = _make_isolated_music_page(app, tmp_path, monkeypatch)
        page2.set_section("music_library")
        idx = page2.playlist_combo.findData(pid)
        assert idx >= 1
        page2.playlist_combo.setCurrentIndex(idx)
        app.processEvents()

        assert len(page2._library_store.get_playlist_tracks(pid)) == 1
        assert page2.fav_list.count() == 1
        assert page2.fav_list.item(0).data(PM.Qt.UserRole)["track_id"] == "wy:202"

        # Explicit removal action removes from custom playlist
        page2.fav_list.setCurrentRow(0)
        app.processEvents()
        page2.pl_remove_track_btn.click()
        app.processEvents()
        assert len(page2._library_store.get_playlist_tracks(pid)) == 0
    finally:
        if page2 is not None:
            page2.shutdown()
            page2.close()
            page2.deleteLater()
        elif not page._shut:
            page.shutdown()
            page.close()
            page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_b10_heart_button_keeps_toggle_and_unloaded_state_is_understandable(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bottom-bar heart button keeps toggle semantics while unloaded state shows clear feedback."""
    page, _host, toasts, _submissions, _sources = _make_isolated_music_page(app, tmp_path, monkeypatch)
    try:
        page.set_section("music_library")
        app.processEvents()

        # Unloaded state: visible hint / tooltip must explicitly mention 未播放, and clicking explains why
        hint_text = getattr(page, "pl_cur_hint_lbl", page.bar_sub_lbl).text()
        assert "未播放" in hint_text or "未播放" in page.pl_add_cur_btn.toolTip()
        toasts.clear()
        assert page.add_current_track_to_playlist() is False
        assert toasts and ("没有正在播放" in toasts[-1] or "未播放" in toasts[-1])
        assert len(page._library_store.list_favorites()) == 0

        toasts.clear()
        page.fav_btn.click()
        app.processEvents()
        assert toasts and ("没有正在播放" in toasts[-1] or "未播放" in toasts[-1])

        _save_shot(page, "B10-unloaded-state.png")

        # Load a track and verify heart button actively toggles 0 -> 1 -> 0
        track = PM._MusicQueueTrack(
            track_id="qq:303",
            title="七里香",
            artist="周杰伦",
            source="qq",
            free_track=FreeMusicTrack("qq:303", "qq", "303", "七里香", "周杰伦"),
        )
        page._queue = [track]
        page._queue_index = 0
        page._update_now_playing_metadata(track)
        app.processEvents()

        page.fav_btn.click()
        app.processEvents()
        assert len(page._library_store.list_favorites()) == 1
        assert page._current_is_fav is True

        page.fav_btn.click()
        app.processEvents()
        assert len(page._library_store.list_favorites()) == 0
        assert page._current_is_fav is False
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


# ============================================================================
# B11: 音乐下载按调度器真实回执计数，0 新增不发 submitted 不跳页
# ============================================================================


def test_b11_all_failed_and_all_duplicate_do_not_emit_submitted_or_navigate(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When scheduler returns 0 added (all failed or all duplicate), never emit submitted or jump page."""
    win, page, toasts, submissions = _make_studio_window_on_music(app, tmp_path, monkeypatch)
    tracks = [
        FreeMusicTrack("qq:501", "qq", "501", "测试曲目一", "歌手甲"),
        FreeMusicTrack("qq:502", "qq", "502", "测试曲目二", "歌手乙"),
    ]
    monkeypatch.setattr(
        page._hub,
        "resolve_stream",
        lambda tr, _tier, *, stop=None: ResolvedStream(
            f"https://example.org/{tr.rid}.flac", "lossless", "无损 FLAC", "FLAC", "qq", "QQ音乐"
        ),
    )

    try:
        page.discover_stack.setCurrentIndex(1)
        page._populate_free_tracklist(tracks, title="无损精选测试榜", subtitle="共 2 首")
        app.processEvents()

        # 1) All failed: 2 URLs resolved, but scheduler admits 0 with errors
        monkeypatch.setattr(
            win.host,
            "admit_text",
            lambda *_a, **_kw: (0, 0, ["音频直链鉴权失败", "目标不可达"]),
        )
        toasts.clear()
        submissions.clear()
        page.batch_dl_btn.click()
        _pump_until(app, lambda: page.batch_dl_btn.isEnabled())

        assert submissions == []
        assert win._current_workspace == "music"
        assert win.stack.currentWidget() is page
        assert len(win.sched.tasks) == 0
        assert "已加入下载" not in page.tracklist_sub_lbl.text()
        assert "音频直链鉴权失败" in page.tracklist_sub_lbl.text()
        assert toasts and "音频直链鉴权失败" in toasts[-1]
        assert all("已加入下载" not in t for t in toasts)

        _save_shot(win, "B11-zero-added-no-jump.png")

        # 2) All duplicates: 2 URLs resolved, scheduler returns (0, 2, [])
        monkeypatch.setattr(win.host, "admit_text", lambda *_a, **_kw: (0, 2, []))
        toasts.clear()
        submissions.clear()
        page.batch_dl_btn.click()
        _pump_until(app, lambda: page.batch_dl_btn.isEnabled())

        assert submissions == []
        assert win._current_workspace == "music"
        assert win.stack.currentWidget() is page
        assert len(win.sched.tasks) == 0
        assert "已加入下载" not in page.tracklist_sub_lbl.text()
        assert "2" in page.tracklist_sub_lbl.text() and "队列" in page.tracklist_sub_lbl.text()
        assert toasts and "2" in toasts[-1] and "队列" in toasts[-1]
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_b11_partial_success_and_full_success_count_actual_receipt_and_navigate(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Partial & full success must display scheduler's actual added count (not len(urls)) and jump."""
    win, page, toasts, submissions = _make_studio_window_on_music(app, tmp_path, monkeypatch)
    real_admit_text = win.host.admit_text

    tracks3 = [
        FreeMusicTrack("qq:601", "qq", "601", "部分成功曲1", "歌手甲"),
        FreeMusicTrack("qq:602", "qq", "602", "重复入队曲2", "歌手乙"),
        FreeMusicTrack("qq:603", "qq", "603", "失效直链曲3", "歌手丙"),
    ]
    monkeypatch.setattr(
        page._hub,
        "resolve_stream",
        lambda tr, _tier, *, stop=None: ResolvedStream(
            f"https://example.org/music_{tr.rid}.flac", "lossless", "无损 FLAC", "FLAC", "qq", "QQ音乐"
        ),
    )

    try:
        page.discover_stack.setCurrentIndex(1)
        page._populate_free_tracklist(tracks3, title="部分成功核验歌单", subtitle="共 3 首")
        app.processEvents()

        # 1) Partial success: 3 URLs resolved, scheduler adds only 1 real task, 1 dup, 1 error
        def _partial_admit(text: str, **kw):
            first_line = str(text).splitlines()[0]
            added, _dup, _errs = real_admit_text(first_line, **kw)
            assert added == 1
            return (1, 1, ["第3首链接失效"])

        monkeypatch.setattr(win.host, "admit_text", _partial_admit)
        toasts.clear()
        submissions.clear()
        page.batch_dl_btn.click()
        _pump_until(app, lambda: page.batch_dl_btn.isEnabled())

        assert len(submissions) == 1
        assert win._current_workspace == "grab"
        assert win._current_page == "transfers"
        assert len(win.sched.tasks) == 1
        # Must display 1 首 added (NEVER 3 首 from resolved URLs!), plus duplicate & error reason
        assert "已加入下载：1 首" in page.tracklist_sub_lbl.text()
        assert "已加入下载：3 首" not in page.tracklist_sub_lbl.text()
        assert "第3首链接失效" in page.tracklist_sub_lbl.text()
        assert any("已加入下载：1 首" in t and "第3首链接失效" in t for t in toasts)

        # Switch back to music workspace to capture receipt UI & test full success + real duplicate
        win.switch_workspace("music", target_page="music_discover")
        app.processEvents()
        _save_shot(win, "B11-partial-success-receipt.png")

        # 2) Full success with real EngineHost.admit_text -> 2 new tasks added -> jumps to transfers
        monkeypatch.setattr(win.host, "admit_text", real_admit_text)
        tracks2 = [
            FreeMusicTrack("qq:701", "qq", "701", "全成功曲1", "歌手甲"),
            FreeMusicTrack("qq:702", "qq", "702", "全成功曲2", "歌手乙"),
        ]
        page._populate_free_tracklist(tracks2, title="全部成功核验歌单", subtitle="共 2 首")
        toasts.clear()
        submissions.clear()
        page.batch_dl_btn.click()
        _pump_until(app, lambda: page.batch_dl_btn.isEnabled())

        assert len(submissions) == 1
        assert win._current_page == "transfers"
        assert len(win.sched.tasks) == 3  # 1 earlier + 2 newly added
        assert "已加入下载：2 首" in page.tracklist_sub_lbl.text()

        # Re-submitting the exact same 2 tracks against real scheduler -> (0, 2, []) -> 0 added, NO jump!
        win.switch_workspace("music", target_page="music_discover")
        app.processEvents()
        toasts.clear()
        submissions.clear()
        page.batch_dl_btn.click()
        _pump_until(app, lambda: page.batch_dl_btn.isEnabled())

        assert submissions == []
        assert win._current_workspace == "music"
        assert len(win.sched.tasks) == 3
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_b11_scheduler_exception_stays_on_page_and_retry_recovers(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When scheduler raises an exception, report error with 0 submitted and allow retry recovery."""
    win, page, toasts, submissions = _make_studio_window_on_music(app, tmp_path, monkeypatch)
    real_admit_text = win.host.admit_text
    tracks = [
        FreeMusicTrack("qq:801", "qq", "801", "异常重试曲1", "歌手甲"),
        FreeMusicTrack("qq:802", "qq", "802", "异常重试曲2", "歌手乙"),
    ]
    monkeypatch.setattr(
        page._hub,
        "resolve_stream",
        lambda tr, _tier, *, stop=None: ResolvedStream(
            f"https://example.org/retry_{tr.rid}.flac", "lossless", "无损 FLAC", "FLAC", "qq", "QQ音乐"
        ),
    )

    try:
        page.discover_stack.setCurrentIndex(1)
        page._populate_free_tracklist(tracks, title="异常与重试歌单", subtitle="共 2 首")
        app.processEvents()

        def _raising_admit(*_a, **_kw):
            raise RuntimeError("任务队列处于只读保护")

        monkeypatch.setattr(win.host, "admit_text", _raising_admit)
        toasts.clear()
        submissions.clear()
        page.batch_dl_btn.click()
        _pump_until(app, lambda: page.batch_dl_btn.isEnabled())

        assert submissions == []
        assert win._current_workspace == "music"
        assert win.stack.currentWidget() is page
        assert len(win.sched.tasks) == 0
        assert "任务队列处于只读保护" in page.tracklist_sub_lbl.text()
        assert "已加入下载" not in page.tracklist_sub_lbl.text()
        assert toasts and "任务队列处于只读保护" in toasts[-1]
        assert hasattr(page, "retry_dl_btn") and page.retry_dl_btn.isVisible()

        # Also check CNHiFi download 0-added receipt does not emit submitted
        monkeypatch.setattr(win.host, "admit_text", lambda *_a, **_kw: (0, 0, ["网盘链接已失效"]))
        toasts.clear()
        page._on_cnhifi_download_requested("https://pan.baidu.com/s/1invalid", "abcd")
        assert submissions == []
        assert win._current_workspace == "music"
        assert toasts and "网盘链接已失效" in toasts[-1]

        # Restore real scheduler and click retry_dl_btn -> recovers, admits 2 real tasks, and navigates
        monkeypatch.setattr(win.host, "admit_text", real_admit_text)
        toasts.clear()
        page.retry_dl_btn.click()
        _pump_until(app, lambda: page.batch_dl_btn.isEnabled() and len(submissions) == 1)

        assert len(submissions) == 1
        assert win._current_page == "transfers"
        assert len(win.sched.tasks) == 2
        assert "已加入下载：2 首" in page.tracklist_sub_lbl.text()
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        qt_helpers.flush_deferred_deletes()
