"""Comprehensive offline regression tests for Studio Shell, Ctrl+K Palette, OmniBar,
EngineHost, Lightbox multi-file continuity, MediaFocus library actions, and Library handoffs.
"""
from __future__ import annotations

import os
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt, Signal, QObject
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from cozone.core import cookies as CK, settings as S
from cozone.core.automation_rules import PasswordVaultStore
from cozone.core.intent_probe import IntentPreviewResult
from cozone.core.library import Library, library_file
from cozone.gui.studio import (
    accounts_overlay,
    media_focus as MF,
    page_control_center,
    page_live,
    window as studio_win_mod,
)
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_library import LibraryPlaybackStore
from cozone.gui.studio.theme import studio_theme
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(page_control_center, accounts_overlay, studio_win_mod)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _make_studio_window(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> StudioWindow:
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr(page_live.LiveHubPage, "load_source", lambda *_a, **_k: None)
    monkeypatch.setattr(page_live.LiveHubPage, "_start_source_load", lambda *_a, **_k: None)
    monkeypatch.setattr(page_live.LiveHubPage, "_start_probe", lambda *_a, **_k: None)

    out = tmp_path / "dl"
    out.mkdir(parents=True, exist_ok=True)
    tf = S.tasks_file()
    if tf.exists():
        tf.unlink(missing_ok=True)
    s = S.Settings(out_dir=str(out))
    s.theme = "obsidian"
    s.check_updates = False
    s.auto_update_kernel = False
    s.watch_clipboard = False
    s.minimize_to_tray = False
    s.restore_tasks = False
    win = StudioWindow(s)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    win.host.set_paused(True)
    win.resize(1280, 820)
    win.show()
    _flush(app)
    return win


def _close_win(win: StudioWindow, app: QApplication) -> None:
    win.shutdown()
    win.close()
    win.deleteLater()
    _flush(app, 6)
    qt_helpers.flush_deferred_deletes()


# ---------------------------------------------------------------------------
# 1. Ctrl+K `?` platform semantic entries & `#` library semantic search
# ---------------------------------------------------------------------------

def test_palette_question_mark_platform_no_typeerror_and_late_binding(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    opened_accounts: list[str] = []
    monkeypatch.setattr(win, "open_accounts", lambda pk="": opened_accounts.append(pk))
    monkeypatch.setattr(win.host.s, "cookie_spec", lambda _pk: None)
    try:
        entries = win._palette_semantic_entries("?")
        by_key = {hint: fn for _lbl, hint, fn in entries}
        assert "bilibili" in by_key
        assert "youtube" in by_key

        # Platform with login=True must open accounts for its exact platform key without TypeError
        by_key["bilibili"]()
        _flush(qapp)
        assert win._current_page == "capture"
        assert opened_accounts == ["bilibili"]

        # Platform with login=False and cookie_spec=None must NOT open accounts (verifies no late-binding bug!)
        by_key["youtube"]()
        _flush(qapp)
        assert opened_accounts == ["bilibili"]
    finally:
        _close_win(win, qapp)


def test_palette_hash_library_search_uses_search_api_and_opens_item(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        out_dir = Path(win.s.out_dir)
        post_dir = out_dir / "bilibili" / "导演甲"
        post_dir.mkdir(parents=True, exist_ok=True)
        img_path = post_dir / "20260401_BV999888_1.png"
        img = QImage(32, 32, QImage.Format.Format_ARGB32)
        img.fill(Qt.gray)
        assert img.save(str(img_path), "PNG")
        (post_dir / "20260401_BV999888.txt").write_text(
            "平台: bilibili\n作者: 导演甲\n标题: 星际航行幕后纪录片\n\n精彩幕后花絮\n",
            encoding="utf-8",
        )

        lib = win.library or Library(library_file())
        if win.library is None:
            win._adopt_library(lib)
        lib.add_file(img_path, root=out_dir)

        entries = win._palette_semantic_entries("#星际")
        assert len(entries) >= 1
        lbl0, hint0, fn0 = entries[0]
        assert lbl0.startswith("# 作品库 · ")
        assert "星际航行" in lbl0
        assert "导演甲" in hint0

        # Activating switches to LibraryPage and opens the matched item in Lightbox
        fn0()
        _flush(qapp)
        assert win._current_page == "library"
        assert win.page_library.stage_stack.currentIndex() == 1
        assert win.page_library.lightbox._row is not None
        assert "星际航行" in (win.page_library.lightbox._row.get("caption") or "")
    finally:
        _close_win(win, qapp)


# ---------------------------------------------------------------------------
# 2. OmniBar unknown/sites scrape button, friendly label, token logins, music route
# ---------------------------------------------------------------------------

def test_omnibar_scrape_btn_friendly_label_token_login_and_music_routing(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        win.switch_workspace("grab", target_page="capture")
        _flush(qapp)

        # 1) Generic webpage URL ("unknown") -> shows scrape_web_btn and friendly "网页链接"
        win.omnibar.input.setText("https://example.org/resource-collection/42")
        win.omnibar._emit_analyse()
        _flush(qapp)
        assert win.popover.isVisible()
        assert not win.popover.scrape_web_btn.isHidden()
        assert "网页链接" in win.popover.title_lbl.text()
        assert "unknown" not in win.popover.title_lbl.text().lower()
        assert win.popover.open_music_btn.isHidden()

        # 2) Token login check for pan123 / aliyun
        monkeypatch.setattr(CK, "has_token_login", lambda plat, meta=None: plat == "pan123")
        monkeypatch.setattr(win.host.s, "cookie_spec", lambda _plat: None)
        win.omnibar.input.setText("https://www.123pan.com/s/DemoShare123")
        win.omnibar._emit_analyse()
        _flush(qapp)
        assert not win.popover.login_hint_btn.isHidden()
        assert win.popover.login_hint_btn.text() == "已登录"

        # When mode == "none", must report not logged in
        win.host.s.cookies["pan123"] = {"mode": "none", "file": "", "browser": ""}
        win.omnibar._emit_analyse()
        _flush(qapp)
        assert "未登录" in win.popover.login_hint_btn.text()

        # 3) CNHiFi / QQ / NetEase links in grab workspace -> open_music_btn & Return routes to music
        routed_music: list[str] = []
        win.omnibar.music_search_requested.disconnect(win._search_in_music)
        win.omnibar.music_search_requested.connect(routed_music.append)
        admitted_calls: list[str] = []
        orig_admit = win.host.admit_text
        monkeypatch.setattr(win.host, "admit_text", lambda text, **kw: (admitted_calls.append(text), (0, 0, []))[1])

        for url in (
            "https://hires.cnhifi.net/show/?id=1001",
            "https://www.cnhires.com/album/10001.html",
            "https://y.qq.com/n/ryqq/playlist/123456",
            "https://music.163.com/#/song?id=186016",
        ):
            win.omnibar.input.setText(url)
            win.omnibar._emit_analyse()
            _flush(qapp)
            assert not win.popover.open_music_btn.isHidden(), f"Expected open_music_btn for {url}"
            win.omnibar._on_return()
            _flush(qapp)
            assert routed_music[-1] == url

        assert admitted_calls == []

        # 4) Netdisk share mentioning .flac must NOT be hijacked into music_search_requested (grab OR music ws)
        monkeypatch.setattr(win.host, "admit_text", orig_admit)
        before_music = len(routed_music)
        win.omnibar.input.setText("https://pan.quark.cn/s/abc123def 渡口.flac 提取码: 8k9p")
        win.omnibar._emit_analyse()
        _flush(qapp)
        assert win.popover.open_music_btn.isHidden()
        win.omnibar._on_return()
        _flush(qapp)
        assert len(routed_music) == before_music
        assert win.popover.isVisible()

        win.omnibar.set_workspace_mode("music")
        win.omnibar._emit_analyse()
        _flush(qapp)
        assert win.popover.isVisible()
        assert win.popover.open_music_btn.isHidden()
    finally:
        _close_win(win, qapp)


# ---------------------------------------------------------------------------
# 3. ClipboardBar friendly label, access_code attach & worker cancel/shutdown
# ---------------------------------------------------------------------------

def test_clipboard_bar_friendly_label_access_code_and_shutdown_cleanup(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        # Unknown webpage link -> friendly Chinese "网页链接"
        ok = win.offer_clipboard_text("https://example.org/share-page/7", async_probe=False)
        assert ok is True
        assert "网页链接" in win.clip_bar.msg_lbl.text()
        assert "unknown" not in win.clip_bar.msg_lbl.text().lower()

        # Resolved short link attaches res.access_code to offered text
        def fake_probe(raw_text, **_kw):
            return IntentPreviewResult(
                raw_text=raw_text,
                resolved_url="https://pan.quark.cn/s/resolved999",
                platform="quark",
                kind="single",
                title="精选合集",
                size_text="2.5 GB",
                validity="alive",
                is_netdisk=True,
                access_code="qx99",
                badge_text="有效",
                badge_tone="ok",
            )

        ok2 = win.offer_clipboard_text("https://t.cn/A6ShortDemo", async_probe=True, probe_fn=fake_probe)
        assert ok2 is True
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and "pwd=qx99" not in win.clip_bar._raw:
            _flush(qapp, 2)
            time.sleep(0.02)
        assert "resolved999" in win.clip_bar._raw
        assert "pwd=qx99" in win.clip_bar._raw

        # SubscriptionsPage.shutdown() is called and cancels active _kw_workers cleanly
        subs_pg = win.page_subscriptions
        cancelled_flags: list[str] = []

        class _StubWorker:
            def __init__(self, tag: str):
                self.tag = tag
                self.done = SimpleNamespace(disconnect=lambda: None)

            def cancel(self):
                cancelled_flags.append(self.tag)

            def setParent(self, _p):
                pass

            def isRunning(self):
                return False

            def deleteLater(self):
                pass

        subs_pg._kw_workers.append(_StubWorker("kw1"))  # type: ignore[arg-type]
        win._clip_probe_worker = _StubWorker("clip")
        win._app_update_worker = _StubWorker("upd")
        win._net_recovery_worker = _StubWorker("net")

        win.shutdown()
        assert set(cancelled_flags) >= {"kw1", "clip", "upd", "net"}
        assert subs_pg._shut is True
        assert subs_pg._kw_workers == []
        # Guarded callback after shutdown must be a safe no-op
        subs_pg._on_kw_checked(_StubWorker("late"), ("fake", 1), "")  # type: ignore[arg-type]
    finally:
        _close_win(win, qapp)


# ---------------------------------------------------------------------------
# 4. PiP handoff & close bugs
# ---------------------------------------------------------------------------

def test_pip_cinema_keep_alive_close_stop_and_live_pip_detach(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        cinema = win._ensure_cinema_page()
        live = win._ensure_live_page()
        events: list[str] = []

        fake_sink = SimpleNamespace(videoFrameChanged=SimpleNamespace(connect=lambda _cb: None, disconnect=lambda _cb: None))
        monkeypatch.setattr(cinema.player, "video_sink", lambda: fake_sink)
        monkeypatch.setattr(cinema, "stop_and_cancel_playback", lambda: events.append("cinema:stop"))
        monkeypatch.setattr(cinema, "pause_if_playing", lambda **kw: events.append("cinema:pause"))

        # 1) Detaching Cinema into PiP sets _pip_keep_alive = True
        win.switch_workspace("cinema", target_page="cinema_watch")
        win._toggle_pip("cinema")
        assert cinema._pip_keep_alive is True
        assert win.pip_window.is_active is True
        assert win.pip_window.owner_workspace == "cinema"

        # 2) Closing Cinema PiP after user left cinema_watch calls stop_and_cancel_playback()
        win.switch_workspace("grab", target_page="capture")
        win._on_pip_closed_by_user("cinema")
        assert cinema._pip_keep_alive is False
        assert "cinema:stop" in events

        # 3) Closing Cinema PiP while still on cinema_watch calls pause_if_playing()
        events.clear()
        win.switch_workspace("cinema", target_page="cinema_watch")
        win._toggle_pip("cinema")
        win._on_pip_closed_by_user("cinema")
        assert "cinema:pause" in events
        assert "cinema:stop" not in events

        # 4) Live PiP active -> Cinema starts playback -> Live PiP detaches cleanly & live stops
        live_player = SimpleNamespace(
            video_sink=lambda: fake_sink,
            now_lbl=SimpleNamespace(text=lambda: "CCTV-1"),
            is_playing=lambda: True,
            pause_if_playing=lambda: events.append("live_player:pause"),
        )
        live._player = live_player
        monkeypatch.setattr(live, "stop_playback", lambda: events.append("live:stop"))

        win.switch_workspace("live", target_page="live_home")
        win._toggle_pip("live")
        assert live._pip_keep_alive is True
        assert win.pip_window.is_active is True
        assert win.pip_window.owner_workspace == "live"

        win._on_media_focus_changed("cinema")
        assert win.pip_window.is_active is False
        assert live._pip_keep_alive is False
        assert "live:stop" in events
    finally:
        _close_win(win, qapp)


# ---------------------------------------------------------------------------
# 5. StudioHost manual pwd_edit override, PasswordVault persistence & thread safety
# ---------------------------------------------------------------------------

def test_engine_host_manual_pwd_override_vault_and_shutdown_guard(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    cfg = tmp_path / "settings.json"
    s = S.Settings(str(cfg))
    s.check_updates = False
    s.restore_tasks = False
    s.out_dir = str(tmp_path / "out")

    host = StudioHost(s)
    host.set_paused(True)
    try:
        # 1) Explicit manual_code overrides stale ?pwd=old1 in URL
        added, dup, errs = host.admit_text(
            "https://pan.quark.cn/s/DemoOverride?pwd=old1",
            access_code="new9",
        )
        assert added == 1 and dup == 0 and not errs
        task = next(t for t in host.sched.tasks.values() if "DemoOverride" in t.spec.url)
        assert "pwd=new9" in task.spec.url
        assert "pwd=old1" not in task.spec.url

        # 2) Unpack password is persisted immediately into PasswordVaultStore
        added2, _d2, errs2 = host.admit_text(
            "https://pan.quark.cn/s/DemoVaultShare 解压密码：vault9988"
        )
        assert added2 == 1 and not errs2
        vault = PasswordVaultStore(tmp_path)
        entries = vault.load()
        assert any(e.password == "vault9988" and e.platform == "quark" for e in entries)
        assert "vault9988" in vault.candidates_for(platform="quark")

        # 3) Thread lock & _shut guard on shutdown
        assert hasattr(host, "_sub_lock")
        lib_events: list[int] = []
        host.library_changed.connect(lambda: lib_events.append(1))
        host.shutdown()
        assert host._shut is True
        fake_st = SimpleNamespace(id="t1", spec=SimpleNamespace(platform="bilibili"))
        host._on_file_saved(fake_st, "ok", str(tmp_path / "out" / "a.mp4"))  # type: ignore[arg-type]
        _flush(qapp)
        assert lib_events == []
    finally:
        host.shutdown()


# ---------------------------------------------------------------------------
# 6. Lightbox multi-file resume, NoFocus, theme refresh & media_focus "library"
# ---------------------------------------------------------------------------

class _FakeMediaPlayer(QObject):
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    errorOccurred = Signal(object, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pos = 0
        self._dur = 120_000
        self._state = SimpleNamespace(name="StoppedState")
        self.sources: list[str] = []
        self.seeks: list[int] = []
        self.play_calls = 0
        self.pause_calls = 0
        self.stop_calls = 0

    def setSource(self, qurl):
        self.sources.append(qurl.toLocalFile())

    def setVideoOutput(self, _w):
        pass

    def setPlaybackRate(self, _r):
        pass

    def position(self) -> int:
        return self._pos

    def duration(self) -> int:
        return self._dur

    def setPosition(self, ms: int) -> None:
        self._pos = int(ms)
        self.seeks.append(int(ms))
        self.positionChanged.emit(self._pos)

    def play(self) -> None:
        self.play_calls += 1
        self._state = SimpleNamespace(name="PlayingState")
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self.pause_calls += 1
        self._state = SimpleNamespace(name="PausedState")
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self.stop_calls += 1
        self._pos = 0
        self._state = SimpleNamespace(name="StoppedState")
        self.playbackStateChanged.emit(self._state)

    def playbackState(self):
        return self._state


def test_lightbox_multifile_resume_nofocus_theme_and_library_media_focus(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    MF.reset_media_focus_for_tests()
    assert "library" in MF.MEDIA_FOCUS_OWNERS

    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        out_dir = Path(win.s.out_dir)
        post_dir = out_dir / "bilibili" / "UP多集"
        post_dir.mkdir(parents=True, exist_ok=True)
        ep1 = post_dir / "20260401_BVMulti_1.mp4"
        ep2 = post_dir / "20260401_BVMulti_2.mp4"
        ep1.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        ep2.write_bytes(b"\x00\x00\x00\x18ftypmp42")

        lib = win.library or Library(library_file())
        if win.library is None:
            win._adopt_library(lib)
        lib.add_file(ep1, root=out_dir)
        lib.add_file(ep2, root=out_dir)

        win.switch_page("library")
        pg = win.page_library
        pg._playback_store = LibraryPlaybackStore(tmp_path)
        pg._playback_store.save_position(str(ep2), 45_000, 120_000)

        fake_mp = _FakeMediaPlayer(pg.lightbox)
        pg.lightbox._mp = fake_mp
        pg._hook_lightbox_player(fake_mp)
        monkeypatch.setattr(pg.lightbox, "_ensure_player", lambda: fake_mp)

        pg.refresh()
        assert pg.model.rowCount() >= 1
        pg.open_lightbox(0)
        _flush(qapp)

        # Verify NoFocus on toolbar buttons, slider, and filmstrip buttons
        assert pg.lightbox.back_btn.focusPolicy() == Qt.NoFocus
        assert pg.lightbox._play_btn.focusPolicy() == Qt.NoFocus
        assert pg.lightbox._seek_slider.focusPolicy() == Qt.NoFocus
        assert pg.lightbox.prev_file_btn.focusPolicy() == Qt.NoFocus
        assert pg.lightbox.next_file_btn.focusPolicy() == Qt.NoFocus

        # Record signal ordering on file switch + verify outgoing flush & incoming resume
        order: list[str] = []
        pg.lightbox.about_to_change_file.connect(lambda p: order.append(f"about:{Path(p).name}"))
        orig_stop = pg.lightbox.stop_media

        def _tracked_stop():
            order.append("stop_media")
            orig_stop()

        monkeypatch.setattr(pg.lightbox, "stop_media", _tracked_stop)
        pg.lightbox.file_changed.connect(lambda p: order.append(f"changed:{Path(p).name}"))

        # Simulate ep1 playing at 30_000 ms, then switch to ep2 via _next_file
        fake_mp._dur = 120_000
        pg.lightbox._media_dur_ms = 120_000
        fake_mp._pos = 30_000
        pg.lightbox._next_file()
        _flush(qapp)

        assert order[0] == f"about:{ep1.name}"
        assert "stop_media" in order
        assert order.index(f"about:{ep1.name}") < order.index("stop_media")
        assert order[-1] == f"changed:{ep2.name}"
        # Outgoing ep1 position flushed before stop_media zeroed it!
        assert pg._playback_store.get_resume_ms(str(ep1)) == 30_000
        # Incoming ep2 updated _active_media_path and restored saved 45_000 ms!
        assert os.path.normcase(os.path.abspath(pg._active_media_path)) == os.path.normcase(os.path.abspath(str(ep2)))
        assert 45_000 in fake_mp.seeks

        # Verify media_focus "library" action registration & dispatch
        fake_mp.play()
        assert MF.active_media_owner() == "library"
        assert MF.dispatch_media_action("toggle_mute") is True
        assert pg.lightbox._mute_btn.isChecked() is True
        assert MF.dispatch_media_action("pause") is True
        assert fake_mp.pause_calls >= 1

        # Verify theme refresh updates _play_btn & fav_btn without crashing
        studio_theme.apply("alabaster", app=qapp)
        _flush(qapp)
        assert not pg.lightbox._play_btn.icon().isNull()
        assert not pg.lightbox.fav_btn.icon().isNull()
        studio_theme.apply("obsidian", app=qapp)
        _flush(qapp)

        # Verify _close_lightbox restores focus to gallery view
        pg._close_lightbox()
        _flush(qapp)
        assert pg.stage_stack.currentIndex() == 0
    finally:
        MF.reset_media_focus_for_tests()
        _close_win(win, qapp)


# ---------------------------------------------------------------------------
# 7. New Feature 1: Ctrl+K Universal Intent-Routing, Deep Jumps, Federated Search & Live Transport
# ---------------------------------------------------------------------------

def test_ctrl_k_universal_intent_routing_deep_jumps_federated_and_live_transport(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    MF.reset_media_focus_for_tests()
    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        pal = win.cmd_palette
        transport_log: list[str] = []
        MF.claim_media_focus(
            "cinema",
            lambda: transport_log.append("pause"),
            actions={
                "toggle_play": lambda: transport_log.append("toggle_play"),
                "next": lambda: transport_log.append("next"),
            },
        )

        # 1) Empty query MUST keep top-2 ("影院", "直播") even with active media focus!
        pal.popup()
        _flush(qapp)
        assert pal._entries[0][0] == "影院"
        assert pal._entries[1][0] == "直播"
        all_labels = [lbl for lbl, _h, _fn in pal._entries]
        assert "媒体 · 暂停 / 继续当前播放" in all_labels
        assert "媒体 · 下一曲 / 下一集" in all_labels
        assert "媒体 · 切换小窗画中画" in all_labels

        # Search & activate live transport action
        pal._input.setText("媒体 暂停")
        _flush(qapp)
        assert pal._entries and pal._entries[0][0] == "媒体 · 暂停 / 继续当前播放"
        assert pal.activate_selected() is True
        assert transport_log == ["toggle_play"]

        # 2) Deep-jump commands discoverable via pinyin/CJK aliases
        for query, expected_lbl in (
            ("cnhifi", "音乐 · CNHiFi 专区"),
            ("zzbf", "音乐 · 正在播放"),
            ("bdsc", "音乐 · 本地与收藏"),
            ("zj", "影院 · 追剧与历史"),
            ("wdsc", "直播 · 我的收藏"),
        ):
            pal._rebuild(query)
            labels = [lbl for lbl, _h, _fn in pal._entries]
            assert expected_lbl in labels, f"Expected {expected_lbl!r} for query {query!r}, got {labels}"

        # 3) URL & Share-text universal intent synthesis (top-ranked #0!)
        pal._rebuild("https://hires.cnhifi.net/show/?id=1001")
        assert pal._entries[0][0] == "在 CNHiFi 母带专区打开专辑"

        pal._rebuild("https://y.qq.com/n/ryqq/playlist/999")
        assert pal._entries[0][0] == "在音乐工作区打开链接"

        pal._rebuild("https://pan.quark.cn/s/abc123 提取码: 8k9p 解压码: z123")
        assert pal._entries[0][0] == "立即加入传输队列（自动提取码与解压密码库）"
        assert pal._entries[1][0] == "预览网盘目录并选文件下载…"

        pal._rebuild("magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567")
        assert pal._entries[0][0] == "立即加入传输队列（自动提取码与解压密码库）"

        pal._rebuild("https://example.org/share-post/42")
        assert pal._entries[0][0] == "提取网页内全部网盘 / 磁力分享…"
        assert pal._entries[1][0] == "通用采集下载"

        pal._rebuild("https://live.example.com/hls/ch1.m3u8")
        assert pal._entries[0][0] == "在影院直接播放该流"
        assert pal._entries[1][0] == "前往直播源管理"

        # 4) Free-text cross-workspace federated search
        pal._rebuild("星际穿越")
        fed_labels = [lbl for lbl, _h, _fn in pal._entries]
        assert "在影院搜影片『星际穿越』" in fed_labels
        assert "在音乐 / CNHiFi 搜『星际穿越』" in fed_labels
        assert "全网三源齐搜『星际穿越』" in fed_labels
    finally:
        MF.reset_media_focus_for_tests()
        _close_win(win, qapp)


# ---------------------------------------------------------------------------
# 8. New Feature 2: Library-to-Cinema & Library-to-Music 1-Click Handoff
# ---------------------------------------------------------------------------

def test_library_to_cinema_and_music_one_click_handoff(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    MF.reset_media_focus_for_tests()
    win = _make_studio_window(qapp, tmp_path, monkeypatch)
    try:
        out_dir = Path(win.s.out_dir)
        media_dir = out_dir / "bilibili" / "影音合集"
        media_dir.mkdir(parents=True, exist_ok=True)
        vid_path = media_dir / "20260401_BVVid1_1.mp4"
        aud_path = media_dir / "20260401_BVAud1_1.flac"
        dsf_path = media_dir / "20260401_BVAud1_2.dsf"
        vid_path.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        aud_path.write_bytes(b"fLaC\x00\x00\x00\x22")
        dsf_path.write_bytes(b"DSD \x00\x00\x00\x00")

        lib = win.library or Library(library_file())
        if win.library is None:
            win._adopt_library(lib)
        lib.add_file(vid_path, root=out_dir)
        lib.add_file(aud_path, root=out_dir)
        lib.add_file(dsf_path, root=out_dir)

        win.switch_page("library")
        pg = win.page_library
        pg._playback_store = LibraryPlaybackStore(tmp_path)
        pg._playback_store.save_position(str(vid_path), 18_500, 90_000)
        pg.refresh()

        # Spy on Cinema open_item to verify clean local file:// handoff + resume_ms
        cinema_calls: list[tuple[object, object]] = []
        cinema = win._ensure_cinema_page()
        monkeypatch.setattr(
            cinema,
            "open_item",
            lambda item, auto_play=True, resume_entry=None, **kw: cinema_calls.append((item, resume_entry)),
        )

        # 1) Open video row in Lightbox -> "影院打开" visible, "加入音乐队列" hidden
        vid_row_idx = next(
            i for i, r in enumerate(pg.model.rows) if str(r.get("work_id") or "") == "BVVid1"
        )
        pg.open_lightbox(vid_row_idx)
        _flush(qapp)
        assert not pg.lightbox.open_cinema_btn.isHidden()
        assert pg.lightbox.enqueue_music_btn.isHidden()

        pg.lightbox.open_cinema_btn.click()
        _flush(qapp)
        assert win._current_workspace == "cinema"
        assert win._current_page == "cinema_watch"
        assert len(cinema_calls) == 1
        item, resume_entry = cinema_calls[0]
        assert item.routes[0].episodes[0].url == vid_path.resolve().as_uri()
        assert resume_entry is not None and resume_entry.position_ms == 18_500

        # 2) Open audio row (.flac + .dsf) in Lightbox -> "加入音乐队列" visible, "影院打开" hidden
        win.switch_page("library")
        pg.refresh()
        aud_row_idx = next(
            i for i, r in enumerate(pg.model.rows) if str(r.get("work_id") or "") == "BVAud1"
        )
        pg.open_lightbox(aud_row_idx)
        _flush(qapp)
        assert pg.lightbox.open_cinema_btn.isHidden()
        assert not pg.lightbox.enqueue_music_btn.isHidden()

        # Stub MusicHubPage media playback so offscreen doesn't spawn audio threads
        music = win._ensure_music_page()
        monkeypatch.setattr(music, "_start_media_source", lambda *a, **kw: None)
        monkeypatch.setattr(music, "_fetch_online_lyrics_if_needed", lambda *a, **kw: None)

        pg.lightbox.enqueue_music_btn.click()
        _flush(qapp)
        assert win._current_workspace == "music"
        assert win._current_page == "music_player"
        queued_paths = [os.path.normcase(os.path.abspath(tr.local_path)) for tr in music._queue if tr.local_path]
        assert os.path.normcase(os.path.abspath(str(aud_path))) in queued_paths
        assert os.path.normcase(os.path.abspath(str(dsf_path))) in queued_paths
    finally:
        MF.reset_media_focus_for_tests()
        _close_win(win, qapp)
