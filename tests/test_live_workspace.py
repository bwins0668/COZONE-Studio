"""COZONE Live workspace navigation, catalogue and playback routing."""
from __future__ import annotations

import time
import os
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QWidget

from tests.qt_helpers import qapp as _shared_qapp


@pytest.fixture
def qapp(request):
    return _shared_qapp(request)


class _Host:
    def __init__(self):
        self.s = SimpleNamespace(proxy_for=lambda _name: "")

    def analyse_text(self, text):
        return {"count": 0, "text": text}


def _page(qapp, **kwargs):
    from cozone.gui.studio.page_live import LiveHubPage

    kwargs.setdefault("auto_probe", False)
    page = LiveHubPage(_Host(), **kwargs)
    page.resize(1120, 760)
    page.show()
    qapp.processEvents()
    return page


def _wait_until(qapp, predicate, timeout_ms=5000):
    from PySide6.QtTest import QTest

    elapsed = 0
    while not predicate() and elapsed < timeout_ms:
        QTest.qWait(20)
        qapp.processEvents()
        elapsed += 20
    assert predicate()


def _channel(
    key="nhk",
    *,
    name="NHK Public",
    country="日本",
    category="新闻",
    url="https://media.example.com/live.m3u8",
    source_type="hls",
    **kwargs,
):
    from cozone.core.live_catalog import LiveChannel

    return LiveChannel(
        key=key,
        name=name,
        provider="Public",
        country=country,
        language="日语",
        category=category,
        url=url,
        source_type=source_type,
        **kwargs,
    )


def test_live_page_renders_pure_native_global_directory(qapp):
    page = _page(qapp)
    try:
        assert not hasattr(page, "_official_cards")
        assert not hasattr(page, "_browser")
        assert not hasattr(page, "open_official")
        assert page._dir_tab_btn.text() == "来源目录"
        assert {"world-all", "jp", "cn", "kr", "us", "gb", "news", "sports", "documentary", "music"} <= set(page._source_cards)
        assert page.import_edit.placeholderText() == "" and page.import_edit.accessibleName()
        assert page.channel_list.count() == 0
        image = page.grab().toImage()
        assert image.width() >= 900 and image.height() >= 600
        assert len({image.pixelColor(x, y).name() for x in range(0, image.width(), 40) for y in range(0, image.height(), 40)}) >= 4
    finally:
        page.shutdown()
        page.close()


def test_live_catalogue_filters_and_selection(qapp):
    page = _page(qapp)
    try:
        channels = (
            _channel(),
            _channel("bbc", name="BBC News", country="英国", category="新闻"),
            _channel("music", name="Music TV", country="日本", category="音乐"),
        )
        page.set_channels(channels, "loaded")
        page.availability_combo.setCurrentIndex(page.availability_combo.findData("all"))
        assert page.channel_list.count() == 3
        assert page.country_combo.findData("日本") >= 0
        page.search_edit.setText("bbc")
        page._apply_filters()
        assert page.channel_list.count() == 1
        assert page.selected_channel().key == "bbc"
        page.search_edit.clear()
        page._apply_filters()
        page.country_combo.setCurrentIndex(page.country_combo.findData("日本"))
        assert page.channel_list.count() == 2
        page.category_combo.setCurrentIndex(page.category_combo.findData("音乐"))
        assert page.channel_list.count() == 1
        assert page.selected_channel().key == "music"
    finally:
        page.shutdown()
        page.close()


def test_live_loads_m3u_asynchronously_and_reports_failure(qapp, monkeypatch):
    import cozone.gui.studio.page_live as live_module
    from cozone.core.live_catalog import LiveCatalogError

    page = _page(qapp)
    try:
        channels = (_channel(),)
        monkeypatch.setattr(live_module, "load_m3u", lambda *_args, **_kwargs: channels)
        page.availability_combo.setCurrentIndex(page.availability_combo.findData("all"))
        page.load_source(live_module.GLOBAL_PUBLIC_SOURCES[1])
        _wait_until(qapp, lambda: page.channel_list.count() == 1)
        assert "已加载 1 个频道" in page.status_lbl.text()
        assert not page._workers

        def fail(*_args, **_kwargs):
            raise LiveCatalogError("offline fixture")

        monkeypatch.setattr(live_module, "load_m3u", fail)
        page.import_edit.setText("https://example.com/broken.m3u")
        page.import_playlist()
        _wait_until(qapp, lambda: "目录加载失败" in page.status_lbl.text())
        assert "offline fixture" in page.status_lbl.text()
        assert page.play_btn.isEnabled()
    finally:
        page.shutdown()
        page.close()


def test_live_routes_public_streams_and_blocks_protected_entries(qapp):
    from PySide6.QtWidgets import QWidget

    page = _page(qapp)
    calls = []
    pauses = []

    class Player(QWidget):
        def play_episode(self, item, route, episode, *, headers=None):
            calls.append((item.title, episode.url, headers))
            return True

        def is_playing(self):
            return bool(calls)

        def toggle_play(self):
            pauses.append(True)

        def stop_playback(self):
            pass

    page._player = Player()
    page.stage.addWidget(page._player)
    try:
        page.play_channel(_channel(referrer="https://example.com/", user_agent="LiveFixture/1.0"))
        assert calls == [("NHK Public", "https://media.example.com/live.m3u8", {
            "Referer": "https://example.com/",
            "User-Agent": "LiveFixture/1.0",
        })]
        page.pause_if_playing()
        assert pauses == [True]
        calls.clear()
        page.play_channel(_channel("protected", auth_required=True))
        assert not calls
        assert "登录" in page.status_lbl.text()
    finally:
        page.shutdown()
        page.close()


def test_live_youtube_channel_plays_natively_without_browser(qapp, monkeypatch):
    from cozone.core.live_youtube_resolver import YouTubeLiveResolveResult

    page = _page(qapp)
    player = _install_player(page)
    yt_ch = _channel(
        "yt-news",
        name="ANN News Live",
        url="https://www.youtube.com/@ANNnewsCH/live",
        source_type="youtube_live",
    )
    resolve_calls = []

    def _fake_resolve(url, **kwargs):
        resolve_calls.append((url, kwargs.get("use_cache")))
        if len(resolve_calls) == 1:
            return YouTubeLiveResolveResult(ok=False, error="解析超时")
        return YouTubeLiveResolveResult(
            ok=True,
            hls_url="https://manifest.googlevideo.com/api/manifest/hls_variant/id/TEST1234567/index.m3u8",
            video_id="TEST1234567",
            is_live=True,
        )

    monkeypatch.setattr("cozone.gui.studio.page_live.resolve_youtube_live_hls", _fake_resolve)
    try:
        assert not hasattr(page, "_browser")
        assert not hasattr(page, "_ensure_browser")
        page.play_channel(yt_ch)
        _wait_until(qapp, lambda: not page._is_resolving_youtube)
        assert page.stage.currentWidget() is page.placeholder
        assert "解析超时" in page._failure_message
        assert resolve_calls == [(yt_ch.url, True)]

        # retry_current looks up original YouTube source and re-resolves with use_cache=False
        page.retry_current()
        _wait_until(qapp, lambda: player.playing)
        assert resolve_calls[-1] == (yt_ch.url, False)
        assert page.stage.currentWidget() is player
        page.stop_playback()
        assert page.stage.currentWidget() is page.placeholder
    finally:
        page.shutdown()
        page.close()


def _health(tmp_path, key, status, **kwargs):
    from cozone.core.live_health import LiveHealth, LiveHealthStore

    store = LiveHealthStore(tmp_path / f"{key}.json") if kwargs.pop("new_store", False) else None
    now = time.time()
    record = LiveHealth(
        key=key, status=status, checked_at=now, expires_at=now + 600,
        latency_ms=kwargs.pop("latency_ms", 50), fail_count=kwargs.pop("fail_count", 0),
        last_error=kwargs.pop("last_error", ""), resolution=kwargs.pop("resolution", "1280x720"),
        codec=kwargs.pop("codec", "h264"), bitrate=kwargs.pop("bitrate", 2_000_000),
        verified_at=kwargs.pop("verified_at", None), **kwargs,
    )
    return store, record


def test_live_availability_filters_and_health_rendering(qapp, tmp_path):
    from cozone.core.live_health import LiveHealthStatus

    store, verified = _health(tmp_path, "nhk", LiveHealthStatus.VERIFIED, new_store=True)
    page = _page(qapp, health_store=store)
    try:
        channels = (_channel(), _channel("unknown"), _channel("failed"), _channel("limited"))
        page.set_channels(channels)
        for key, status in (("failed", LiveHealthStatus.FAILED), ("limited", LiveHealthStatus.RESTRICTED)):
            _, record = _health(tmp_path, key, status, last_error="fixture blocked")
            store.update(record)
        store.update(verified)
        page._apply_filters()
        # Default "智能全部" shows all 4 with verified channel sorted first
        assert page.channel_list.count() == 4
        assert page.channel_list.item(0).data(Qt.UserRole) == "nhk"
        assert "[可用]" in page.channel_list.itemWidget(page.channel_list.item(0)).findChild(QLabel).text()
        assert "1280x720" in page.channel_list.itemWidget(page.channel_list.item(0)).findChild(QLabel).toolTip()
        page.availability_combo.setCurrentIndex(page.availability_combo.findData("available"))
        assert page.channel_list.count() == 1
        page.availability_combo.setCurrentIndex(page.availability_combo.findData("unknown"))
        assert page.channel_list.count() == 1
        assert page.channel_list.item(0).data(Qt.UserRole) == "unknown"
        page.availability_combo.setCurrentIndex(page.availability_combo.findData("unavailable"))
        assert page.channel_list.count() == 2
        page.availability_combo.setCurrentIndex(page.availability_combo.findData("all"))
        assert page.channel_list.count() == 4
        assert "已加载 4 个频道" in page.stage_title.text()
        assert "尚未加载频道" not in page.stage_title.text()
    finally:
        page.shutdown()
        page.close()


def test_live_probe_results_update_store_and_list(qapp, tmp_path, monkeypatch):
    import cozone.gui.studio.page_live as live_module
    from cozone.core.live_health import LiveHealthStatus
    from cozone.core.live_probe import LiveProbeResult

    store, _ = _health(tmp_path, "unused", LiveHealthStatus.UNKNOWN, new_store=True)
    calls = []

    def probe(channels, **kwargs):
        calls.append((channels, kwargs["timeout"], kwargs["concurrency"]))
        return (LiveProbeResult("nhk", LiveHealthStatus.REACHABLE, 42, "ok", "1920x1080", "h264", 3_000_000, time.time()),)

    monkeypatch.setattr(live_module, "probe_channels", probe)
    page = _page(qapp, health_store=store, auto_probe=True)
    try:
        page.set_channels((_channel(),))
        _wait_until(qapp, lambda: not page._workers)
        # v0.83 24-core fast-fail probe budget: 2.5s timeout, 24 parallel workers.
        assert calls and calls[0][1] == 2.5 and calls[0][2] == 24
        assert store.get("nhk").resolution == "1920x1080"
        assert page.channel_list.count() == 1
        assert "[可尝试]" in page.channel_list.itemWidget(page.channel_list.item(0)).findChild(QLabel).text()
        assert "检测完成" in page.status_lbl.text()
    finally:
        page.shutdown()
        page.close()


class _Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, *args):
        for slot in list(self.slots):
            slot(*args)


class _LivePlayer(QWidget):
    def __init__(self):
        super().__init__()
        self.playback_generation_changed = _Signal()
        self.live_playback_started = _Signal()
        self.live_playback_failed = _Signal()
        self.live_media_info_changed = _Signal()
        self.fullscreen_toggled = _Signal()
        self.previous_channel_requested = _Signal()
        self.next_channel_requested = _Signal()
        self.channel_list_requested = _Signal()
        self.status_message = _Signal()
        self.calls = []
        self.playing = False
        self.stop_calls = 0
        self.shutdown_calls = 0
        self.generation = 0
        self.is_fullscreen = False

    def play_episode(self, item, route, episode, *, headers=None):
        self.calls.append((item.title, headers))
        self.playing = True
        self.generation += 1
        self.playback_generation_changed.emit(self.generation)
        return True

    def set_live_mode(self, active):
        self.live_mode = active

    def set_live_channel(self, title):
        self.live_title = title

    def is_live_mode(self):
        return getattr(self, "live_mode", False)

    def is_playing(self):
        return self.playing

    def toggle_play(self):
        self.playing = False

    def stop_playback(self):
        self.stop_calls += 1
        self.playing = False
        self.generation += 1
        self.playback_generation_changed.emit(self.generation)

    def shutdown(self):
        self.shutdown_calls += 1
        self.stop_playback()

    def set_fullscreen_state(self, active):
        self.is_fullscreen = active

    def exit_fullscreen(self):
        self.is_fullscreen = False
        self.fullscreen_toggled.emit(False)


def _install_player(page):
    player = _LivePlayer()
    page._player = player
    page.stage.addWidget(player)
    page._connect_player()
    return player


def test_live_playback_success_marks_verified_and_updates_info(qapp, tmp_path):
    from cozone.core.live_health import LiveHealthStatus

    store, _ = _health(tmp_path, "unused", LiveHealthStatus.UNKNOWN, new_store=True)
    page = _page(qapp, health_store=store)
    player = _install_player(page)
    try:
        page.play_channel(_channel())
        assert player.is_live_mode() and player.live_title == "NHK Public"
        player.live_playback_started.emit(player.generation)
        assert store.get("nhk").status is LiveHealthStatus.VERIFIED
        assert store.get("nhk").verified_at is not None
        assert "已开始播放" in page.status_lbl.text()
        player.live_media_info_changed.emit(player.generation, "1920x1080 · H.264")
        assert "1920x1080" in page.stage_detail.text()
        assert "最近验证" in page.stage_detail.text()
    finally:
        page.shutdown()
        page.close()


def test_live_ignores_callbacks_from_previous_playback_attempt(qapp, tmp_path):
    from cozone.core.live_health import LiveHealthStatus

    store, _ = _health(tmp_path, "unused", LiveHealthStatus.UNKNOWN, new_store=True)
    page = _page(qapp, health_store=store)
    player = _install_player(page)
    try:
        page.set_channels((_channel(), _channel("bbc", name="BBC News", country="英国")))
        page.availability_combo.setCurrentIndex(page.availability_combo.findData("all"))
        page.play_channel(_channel())
        stale_generation = player.generation
        page.play_channel(_channel("bbc", name="BBC News", country="英国"))

        player.live_playback_started.emit(stale_generation)
        player.live_playback_failed.emit(stale_generation, "404 not found")
        player.live_media_info_changed.emit(stale_generation, "stale metadata")

        assert store.get("nhk").status is LiveHealthStatus.UNKNOWN
        assert store.get("bbc").status is LiveHealthStatus.UNKNOWN
        assert page._media_info == ""
        assert page._current_channel.key == "bbc"
    finally:
        page.shutdown()
        page.close()


def test_switching_from_youtube_resolve_to_direct_channel_cancels_resolve(qapp, monkeypatch):
    import threading
    from cozone.core.live_youtube_resolver import YouTubeLiveResolveResult

    page = _page(qapp)
    player = _install_player(page)
    gate = threading.Event()

    def _slow_resolve(url, **kwargs):
        gate.wait(timeout=1.0)
        return YouTubeLiveResolveResult(
            ok=True,
            hls_url="https://manifest.googlevideo.com/api/manifest/hls_variant/id/SLOW1234567/index.m3u8",
            video_id="SLOW1234567",
            is_live=True,
        )

    monkeypatch.setattr("cozone.gui.studio.page_live.resolve_youtube_live_hls", _slow_resolve)
    try:
        yt_ch = _channel("yt-slow", name="YT Slow", url="https://www.youtube.com/watch?v=SLOW1234567", source_type="youtube_live")
        page.play_channel(yt_ch)
        assert page._is_resolving_youtube is True

        direct = _channel("direct-fast", name="Direct Fast")
        page.play_channel(direct)
        gate.set()

        assert page._is_resolving_youtube is False
        assert page.stage.currentWidget() is player
        assert player.playing
        assert page._current_channel is direct
    finally:
        gate.set()
        page.shutdown()
        page.close()


def test_live_stop_playback_stops_buffering_player(qapp, tmp_path):
    from cozone.core.live_health import LiveHealthStatus

    store, _ = _health(tmp_path, "unused", LiveHealthStatus.UNKNOWN, new_store=True)
    page = _page(qapp, health_store=store)
    player = _install_player(page)
    try:
        page.play_channel(_channel())
        player.playing = False
        page.stop_playback()
        assert player.stop_calls == 2
        assert page._current_channel is None
    finally:
        page.shutdown()
        page.close()


def test_live_hide_invalidates_loads_stops_playback_and_shutdown_releases_player(qapp):
    from PySide6.QtGui import QHideEvent

    page = _page(qapp)
    player = _install_player(page)
    try:
        page.play_channel(_channel())
        load_generation = page._load_generation

        page.hideEvent(QHideEvent())

        assert page._load_generation == load_generation + 1
        assert page._current_channel is None
        assert player.stop_calls == 2

        page.shutdown()
        assert player.shutdown_calls == 1
    finally:
        page.shutdown()
        page.close()


def test_live_failure_switches_once_to_available_alternative(qapp, tmp_path):
    from cozone.core.live_health import LiveHealthStatus

    store, _ = _health(tmp_path, "unused", LiveHealthStatus.UNKNOWN, new_store=True)
    page = _page(qapp, health_store=store)
    player = _install_player(page)
    try:
        _, backup = _health(tmp_path, "backup", LiveHealthStatus.VERIFIED)
        store.update(backup)
        page.set_channels((_channel(), _channel("backup", name="NHK Backup", url="https://media.example/backup.m3u8")))
        page.play_channel(_channel())
        player.live_playback_failed.emit(player.generation, "403 forbidden")
        assert store.get("nhk").status in {LiveHealthStatus.FAILED, LiveHealthStatus.RESTRICTED}
        assert store.get("nhk").expires_at > time.time()
        assert [call[0] for call in player.calls] == ["NHK Public", "NHK Backup"]
        player.live_playback_failed.emit(player.generation, "404 not found")
        assert len(player.calls) == 2
        assert page._auto_switched
    finally:
        page.shutdown()
        page.close()


def test_live_favorites_and_fullscreen_signal(qapp, tmp_path):
    from cozone.core.live_health import LiveHealthStatus

    store, record = _health(tmp_path, "nhk", LiveHealthStatus.VERIFIED, new_store=True)
    store.update(record)
    page = _page(qapp, health_store=store)
    signals = []
    try:
        page.set_channels((_channel(),))
        player = _install_player(page)
        page.play_channel(_channel())
        page.favorite_btn.click()
        assert store.is_favorite("nhk")
        page.availability_combo.setCurrentIndex(page.availability_combo.findData("favorite"))
        assert page.channel_list.count() == 1
        page.fullscreen_requested.connect(signals.append)
        player.fullscreen_toggled.emit(True)
        assert signals == [True] and page._fullscreen
        assert not page.channel_list.isVisible()
        assert page._root_layout.contentsMargins().left() == 0
        page.exit_fullscreen()
        assert signals == [True, False]
        assert page.channel_list.isVisible()
        assert page.stage.currentWidget() is player
    finally:
        page.shutdown()
        page.close()


def test_live_diagnostics_redact_private_url(qapp, tmp_path):
    from PySide6.QtWidgets import QApplication
    from cozone.core.live_health import LiveHealthStatus

    store, _ = _health(tmp_path, "unused", LiveHealthStatus.UNKNOWN, new_store=True)
    page = _page(qapp, health_store=store)
    try:
        _install_player(page)
        page.play_channel(_channel(url="https://private.example.com/secret-token.m3u8"))
        page._on_playback_failed("failed https://private.example.com/secret-token.m3u8 Cookie=secret")
        page.copy_diagnostics()
        text = QApplication.clipboard().text()
        assert "NHK Public" in text and "状态" in text
        assert "private.example.com" not in text
        assert "secret-token" not in text and "Cookie=secret" not in text
    finally:
        page.shutdown()
        page.close()


def test_studio_live_workspace_is_lazy_and_keyboard_accessible(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_NO_UPDATE_CHECK", "1")

    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from cozone.core.settings import Settings
    import cozone.gui.studio.page_cinema as page_cinema_module
    import cozone.gui.studio.page_live as page_live_module
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(page_cinema_module, "fetch_playable_catalog_page", lambda *_args, **_kwargs: ([], [], 0))
    monkeypatch.setattr(page_live_module, "probe_channels", lambda *_args, **_kwargs: ())
    app = QApplication.instance() or QApplication([])
    settings = Settings()
    settings.out_dir = str(tmp_path)
    window = StudioWindow(settings, start_in_tray=False, resume_restored=False)
    try:
        window.resize(1280, 820)
        window.show()
        app.processEvents()
        assert window.page_live is None
        assert window.workspace_popover._MODULES[1][0] == "live"
        assert window.omnibar._brand_title.text() == "影院"

        QTest.keyClick(window, Qt.Key_2, Qt.ControlModifier | Qt.ShiftModifier)
        app.processEvents()
        assert window._current_workspace == "live"
        assert window._current_page == "live_home"
        assert window.page_live is not None
        assert window.stack.currentWidget() is window.page_live
        assert window.omnibar._brand_title.text() == "直播"
        assert window._nav_buttons["live_home"].isVisible()
        assert not window._nav_buttons["cinema_discover"].isVisible()
        assert not window._nav_buttons["capture"].isVisible()

        window._cycle_workspace()
        assert window._current_workspace == "music"
        window._cycle_workspace()
        assert window._current_workspace == "grab"
        window._cycle_workspace()
        assert window._current_workspace == "ebook"
        window._cycle_workspace()
        assert window._current_workspace == "cinema"
        window._cycle_workspace()
        assert window._current_workspace == "live"
        assert window.page_live.search_edit.hasFocus() is False

        window.omnibar.input.setText("BBC")
        window.omnibar._on_return()
        assert window.page_live.search_edit.text() == "BBC"

        QTest.keyClick(window, Qt.Key_3, Qt.ControlModifier | Qt.ShiftModifier)
        window.switch_workspace("cinema")
        assert window.page_live.pause_if_playing() is None
    finally:
        window.quit_app(force=True)
