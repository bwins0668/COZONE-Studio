"""COZONE v0.98.0 Wave-2 offline gate suite: snappy proxy abort, zero-disk/SQLite paint & zero-grab calm ticks.

Strictly 100% offline: uses loopback TCP servers and local fixtures only, isolates all env/app_dir paths
under ``tmp_path``, cleans up every widget/window/proxy/store/timer, and resets global media focus on teardown.
"""
from __future__ import annotations

import os
from pathlib import Path
import socket
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace
import urllib.request

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QCoreApplication,
    QEvent,
    QIODevice,
    QObject,
    QRect,
    Signal,
)
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QProgressBar,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate env paths & app_dir() under tmp_path, and always reset focus state on teardown."""
    from cozone.core import db_credentials, settings
    from cozone.gui.studio.media_focus import reset_media_focus_for_tests

    app_root = tmp_path / "app"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (app_root, appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: app_root / "db-module" / "c.bin")
    for mod_name in (
        "cozone.gui.studio.window",
        "cozone.gui.studio.cinema_player",
        "cozone.gui.studio.page_cinema",
        "cozone.gui.studio.page_control_center",
        "cozone.gui.studio.page_library",
        "cozone.gui.studio.page_capture",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()


def _make_png_bytes(w: int = 48, h: int = 64, color: str = "#3b82f6") -> bytes:
    img = QImage(w, h, QImage.Format_ARGB32)
    img.fill(QColor(color))
    buf = QByteArray()
    qbuf = QBuffer(buf)
    qbuf.open(QIODevice.WriteOnly)
    img.save(qbuf, "PNG")
    qbuf.close()
    return bytes(buf.data())


class _FakeMp(QObject):
    """Offline in-memory QMediaPlayer stand-in that records stop order."""

    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def __init__(self, call_log: list[str] | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.call_log = call_log if call_log is not None else []
        self.pos = 0
        self.dur = 120_000
        self.stop_calls = 0
        self._state = QMediaPlayer.PlaybackState.PlayingState

    def playbackState(self):  # noqa: N802
        return self._state

    def position(self) -> int:
        return self.pos

    def duration(self) -> int:
        return self.dur

    def play(self) -> None:
        self.call_log.append("mp.play")
        self._state = QMediaPlayer.PlaybackState.PlayingState
        self.playbackStateChanged.emit(self._state)

    def pause(self) -> None:
        self.call_log.append("mp.pause")
        self._state = QMediaPlayer.PlaybackState.PausedState
        self.playbackStateChanged.emit(self._state)

    def stop(self) -> None:
        self.call_log.append("mp.stop")
        self.stop_calls += 1
        self.pos = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self.playbackStateChanged.emit(self._state)

    def setSource(self, _url) -> None:  # noqa: N802
        self.call_log.append("mp.setSource")

    def hasVideo(self) -> bool:  # noqa: N802
        return True


class _FakeStudio(QWidget):
    """Minimal central-surface host for DbPortalOverlay."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._central = QWidget(self)
        self.resize(1280, 820)
        self._central.resize(1280, 820)


# ------------------------------------------------------------------ 1. Proxy <200ms cancel & stop order


def test_local_cinema_proxy_cancel_stream_unblocks_under_200ms_and_stop_order(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from cozone.core.cinema_proxy import LocalCinemaProxy
    from cozone.core.settings import Settings
    from cozone.gui.studio.cinema_player import CinemaPlayerWidget

    # A. Local loopback upstream server accepts a TCP connection, receives request, and stalls indefinitely.
    accepted = threading.Event()
    release_server = threading.Event()
    held_conns: list[socket.socket] = []

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv_port = srv.getsockname()[1]

    def _stall_server() -> None:
        srv.settimeout(0.5)
        while not release_server.is_set():
            try:
                conn, _addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            held_conns.append(conn)
            try:
                conn.settimeout(0.5)
                conn.recv(4096)
            except OSError:
                pass
            accepted.set()
            release_server.wait(timeout=10.0)

    srv_thread = threading.Thread(target=_stall_server, daemon=True)
    srv_thread.start()

    proxy = LocalCinemaProxy()
    try:
        local_url = proxy.register_stream(f"http://127.0.0.1:{srv_port}/stalled.ts", public_only=False)
        client_done = threading.Event()
        client_err: list[BaseException] = []

        def _client_read() -> None:
            try:
                with urllib.request.urlopen(local_url, timeout=10.0) as resp:
                    resp.read()
            except BaseException as exc:  # noqa: BLE001
                client_err.append(exc)
            finally:
                client_done.set()

        client_thread = threading.Thread(target=_client_read, daemon=True)
        client_thread.start()

        assert accepted.wait(timeout=3.0), "Stalled upstream never received proxy connection"
        # Wait briefly so proxy has registered upstream response & is blocked waiting on headers.
        time.sleep(0.03)
        assert not client_done.is_set()

        t0 = time.monotonic()
        proxy.cancel_stream(local_url)
        assert client_done.wait(timeout=1.5), "Client read did not unblock after cancel_stream()"
        elapsed = time.monotonic() - t0
        assert elapsed < 0.2, f"cancel_stream() took {elapsed * 1000:.1f}ms (expected <200ms)"
        client_thread.join(timeout=1.0)

        # Also test mid-body stall unblock in <200ms (upstream sends 200 OK headers + 16 bytes, then stalls forever).
        body_sent = threading.Event()
        body_release = threading.Event()
        body_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        body_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        body_srv.bind(("127.0.0.1", 0))
        body_srv.listen(4)
        body_port = body_srv.getsockname()[1]

        def _body_stall_server() -> None:
            body_srv.settimeout(0.5)
            while not body_release.is_set():
                try:
                    conn, _addr = body_srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                held_conns.append(conn)
                try:
                    conn.settimeout(0.5)
                    conn.recv(4096)
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: video/mp2t\r\n"
                        b"Content-Length: 10485760\r\n\r\n"
                        + (b"0123456789abcdef" * 8192)
                    )
                except OSError:
                    pass
                body_sent.set()
                body_release.wait(timeout=10.0)

        body_srv_thread = threading.Thread(target=_body_stall_server, daemon=True)
        body_srv_thread.start()
        try:
            body_url = proxy.register_stream(f"http://127.0.0.1:{body_port}/stalled_body.ts", public_only=False)
            body_client_done = threading.Event()
            body_got_first = threading.Event()

            def _body_client() -> None:
                try:
                    with urllib.request.urlopen(body_url, timeout=10.0) as resp:
                        first = resp.read(16)
                        if first:
                            body_got_first.set()
                        resp.read()
                except BaseException:  # noqa: BLE001
                    pass
                finally:
                    body_client_done.set()

            body_client_thread = threading.Thread(target=_body_client, daemon=True)
            body_client_thread.start()
            assert body_sent.wait(timeout=3.0)
            assert body_got_first.wait(timeout=3.0)
            assert not body_client_done.is_set()

            t1 = time.monotonic()
            proxy.cancel_stream(body_url)
            assert body_client_done.wait(timeout=1.5), "Mid-body client read did not unblock after cancel_stream()"
            body_elapsed = time.monotonic() - t1
            assert body_elapsed < 0.2, f"mid-body cancel_stream() took {body_elapsed * 1000:.1f}ms (expected <200ms)"
            body_client_thread.join(timeout=1.0)
        finally:
            body_release.set()
            try:
                body_srv.close()
            except OSError:
                pass
            body_srv_thread.join(timeout=1.0)
    finally:
        release_server.set()
        for c in held_conns:
            try:
                c.close()
            except OSError:
                pass
        try:
            srv.close()
        except OSError:
            pass
        proxy.stop()
        srv_thread.join(timeout=1.0)

    # B. CinemaPlayerWidget.stop_playback() cancels active proxy stream strictly BEFORE mp.stop().
    class _Host:
        def __init__(self) -> None:
            self.s = Settings(out_dir=str(tmp_path / "dl"))

    call_order: list[str] = []
    player = CinemaPlayerWidget(_Host())
    fake_mp = _FakeMp(call_order, parent=player)
    player._mp = fake_mp
    monkeypatch.setattr(
        player._proxy,
        "cancel_stream",
        lambda url="": call_order.append(f"cancel_stream:{url}"),
    )
    try:
        test_proxy_url = "http://127.0.0.1:49152/stream/tok98/index.m3u8"
        player._cur_proxy_url = test_proxy_url
        player.stop_playback()
        qapp.processEvents()

        cancel_idx = next(i for i, entry in enumerate(call_order) if entry == f"cancel_stream:{test_proxy_url}")
        stop_idx = call_order.index("mp.stop")
        assert cancel_idx < stop_idx, f"Expected cancel_stream before mp.stop, got {call_order}"
        assert player._cur_proxy_url == ""
    finally:
        player.shutdown()
        player.close()
        player.deleteLater()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 2. M3U8 origin memoization + private IP rejection


def test_rewrite_m3u8_manifest_memoizes_same_origin_and_rejects_private_segment(
    monkeypatch: pytest.MonkeyPatch,
):
    from cozone.core import cinema_proxy, live_catalog

    def _public_resolver(host: str, port: int):
        if host == "cdn.public.test":
            return ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("93.184.216.34", port)),)
        raise live_catalog.PublicHTTPURLError(f"non-public host: {host}")

    monkeypatch.setattr(live_catalog, "resolve_public_addresses", _public_resolver)

    real_validate = live_catalog.validate_public_http_url
    validate_calls: list[str] = []

    def _spy_validate(url: str, *args, **kwargs):
        validate_calls.append(str(url))
        return real_validate(url, *args, **kwargs)

    monkeypatch.setattr(live_catalog, "validate_public_http_url", _spy_validate)

    # 50 same-origin segments -> validate_public_http_url invoked ONCE.
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:6"]
    for i in range(50):
        lines.append("#EXTINF:6.0,")
        lines.append(f"https://cdn.public.test/hls/seg_{i:03d}.ts")
    lines.append("#EXT-X-ENDLIST")
    manifest = "\n".join(lines) + "\n"

    signed: list[str] = []
    rewritten, has_drm = cinema_proxy.rewrite_m3u8_manifest(
        manifest,
        "https://cdn.public.test/hls/index.m3u8",
        sign_url_fn=lambda u, **_kw: (signed.append(u), f"http://127.0.0.1:9000/seg/{len(signed)}")[1],
        validate_public=True,
    )
    assert has_drm is False
    assert len(signed) == 50
    assert len(validate_calls) == 1, f"Expected 1 origin validation for 50 same-origin segs, got {len(validate_calls)}"
    assert "http://127.0.0.1:9000/seg/50" in rewritten

    # Injecting a private-IP segment MUST still be rejected immediately!
    bad_manifest = manifest.replace(
        "#EXT-X-ENDLIST",
        "#EXTINF:6.0,\nhttp://127.0.0.1:8080/internal-secret.ts\n#EXT-X-ENDLIST",
    )
    with pytest.raises(live_catalog.PublicHTTPURLError):
        cinema_proxy.rewrite_m3u8_manifest(
            bad_manifest,
            "https://cdn.public.test/hls/index.m3u8",
            sign_url_fn=lambda u, **_kw: u,
            validate_public=True,
        )


# ------------------------------------------------------------------ 3. Zero-SQLite / Zero-Disk poster paint & store close


def test_cinema_store_zero_sqlite_connect_and_poster_cache_zero_disk_on_paint(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from cozone.core.cinema_models import CinemaItem
    from cozone.core.cinema_store import CinemaStore
    from cozone.gui.studio.cinema_poster_wall import (
        _CARD_H,
        _CARD_W,
        _CinemaGridModel,
        _CinemaPosterDelegate,
        _PosterCache,
    )

    store_dir = tmp_path / "cinema_store"
    store = CinemaStore(store_dir)
    store.save_cached_metadata("星际穿越", rating="9.4", summary="测试简介")

    poster_dir = tmp_path / "poster_cache"
    cache = _PosterCache(disk_dir=poster_dir, max_items=64)
    poster_url = "https://img.example.invalid/poster-098.png"
    cache.save_disk_bytes(poster_url, _make_png_bytes(64, 96, "#2563eb"))
    disk_file = cache._disk_path(poster_url)
    assert disk_file is not None and disk_file.is_file()
    cache.clear_memory()

    item = CinemaItem(
        key="k_098",
        title="星际穿越",
        source_id="src_1",
        source_name="测试源",
        vod_id="v98",
        poster_url=poster_url,
        remarks="HD",
    )
    model = _CinemaGridModel()
    model.set_items([item])
    requested_urls: list[str] = []
    delegate = _CinemaPosterDelegate(
        cache=cache,
        request_poster_fn=requested_urls.append,
        watchlist_keys_fn=lambda: set(),
        rating_lookup_fn=lambda it: (store.get_cached_metadata(it.title) or {}).get("rating", ""),
    )

    # Spy on sqlite3.connect, Path.is_file (for poster_dir), and QImage.fromData.
    real_connect = sqlite3.connect
    connect_calls: list[str] = []

    def _spy_connect(*args, **kwargs):
        connect_calls.append(str(args[0]) if args else "")
        return real_connect(*args, **kwargs)

    real_is_file = Path.is_file
    disk_is_file_calls: list[Path] = []

    def _spy_is_file(self: Path):
        if poster_dir in self.parents or self == disk_file:
            disk_is_file_calls.append(self)
        return real_is_file(self)

    real_from_data = QImage.fromData
    from_data_calls: list[int] = []

    def _spy_from_data(*args, **kwargs):
        from_data_calls.append(1)
        return real_from_data(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _spy_connect)
    monkeypatch.setattr(Path, "is_file", _spy_is_file)
    monkeypatch.setattr(QImage, "fromData", _spy_from_data)

    try:
        # Repeated get_cached_metadata calls trigger 0 new sqlite3.connect calls.
        for _ in range(15):
            meta = store.get_cached_metadata("星际穿越")
            assert meta is not None and meta["rating"] == "9.4"
            assert store.get_cached_metadata("未知影片缓存未命中") is None

        # _PosterCache.get() performs 0 disk is_file() / QImage decodes even when .img exists on disk.
        assert cache.get(poster_url, dpr=2.0) is None
        assert disk_is_file_calls == []
        assert from_data_calls == []

        # Repeated _CinemaPosterDelegate.paint() triggers 0 sqlite3.connect and 0 disk I/O / QImage decodes.
        canvas = QImage(_CARD_W, _CARD_H, QImage.Format_ARGB32)
        canvas.fill(QColor("#111111"))
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, _CARD_W, _CARD_H)
        idx = model.index(0, 0)
        painter = QPainter(canvas)
        try:
            for _ in range(12):
                delegate.paint(painter, opt, idx)
        finally:
            painter.end()

        assert connect_calls == [], f"Unexpected sqlite3.connect during paint/cache lookup: {connect_calls}"
        assert disk_is_file_calls == [], f"Unexpected disk is_file on GUI thread: {disk_is_file_calls}"
        assert from_data_calls == [], f"Unexpected QImage.fromData on GUI thread: {len(from_data_calls)}"
        assert requested_urls, "Missing RAM poster should request off-thread load"
    finally:
        monkeypatch.undo()

    # Off-thread load_disk_image() decodes the .img cleanly, and store.close() releases SQLite file on Windows.
    decoded = cache.load_disk_image(poster_url, dpr=2.0)
    assert decoded is not None and not decoded.isNull()

    store.close()
    assert store._conn is None
    store.db_path.unlink()
    assert not store.db_path.exists()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(store.db_path) + suffix)
        if sidecar.exists():
            sidecar.unlink()


# ------------------------------------------------------------------ 4. Zero-grab veil, FadeSlideStack & StudioTheme


def test_zero_grab_veil_and_fade_slide_stack_and_theme_motion_only_skip(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
):
    from cozone.gui.studio import db_portal, motion
    from cozone.gui.studio.theme import studio_theme

    grab_calls: list[str] = []
    real_grab = QWidget.grab

    def _spy_grab(self: QWidget, *args, **kwargs):
        grab_calls.append(self.__class__.__name__)
        return real_grab(self, *args, **kwargs)

    monkeypatch.setattr(QWidget, "grab", _spy_grab)
    monkeypatch.setattr(db_portal, "motion_enabled", lambda *_a, **_kw: True)
    monkeypatch.setattr(motion, "motion_enabled", lambda *_a, **_kw: True)

    # A. DbPortalOverlay open & close (_PortalRevealVeil) makes 0 QWidget.grab() calls.
    studio = _FakeStudio()
    studio.show()
    portal = db_portal.DbPortalOverlay(studio)
    portal.resize(1280, 820)
    qapp.processEvents()
    try:
        portal._reveal_open()
        qapp.processEvents()
        portal.request_exit()
        qapp.processEvents()
        assert grab_calls == [], f"_PortalRevealVeil called QWidget.grab(): {grab_calls}"
    finally:
        portal.shutdown()
        studio.close()
        studio.deleteLater()
        _flush_qt(qapp)

    # B. FadeSlideStack switching complex pages (>20 child QWidgets) makes 0 QWidget.grab() calls.
    stack = motion.FadeSlideStack()
    stack.resize(900, 600)
    page_a = QWidget(stack)
    lay_a = QVBoxLayout(page_a)
    for i in range(26):
        lay_a.addWidget(QLabel(f"A-{i}", page_a))
    page_b = QWidget(stack)
    lay_b = QVBoxLayout(page_b)
    for i in range(26):
        lay_b.addWidget(QLabel(f"B-{i}", page_b))
    stack.addWidget(page_a)
    stack.addWidget(page_b)
    stack.show()
    qapp.processEvents()
    try:
        stack.setCurrentIndex(1)
        qapp.processEvents()
        assert stack._last_used_surface_veil is True
        stack.setCurrentIndex(0)
        qapp.processEvents()
        assert stack._last_used_surface_veil is True
        assert grab_calls == [], f"FadeSlideStack called QWidget.grab() on complex pages: {grab_calls}"
    finally:
        stack.close()
        stack.deleteLater()
        _flush_qt(qapp)

    # C. StudioTheme.apply() skips app.setStyleSheet when only motion_feel changes.
    orig_pref = studio_theme._pref
    orig_accent = studio_theme._accent
    orig_density = studio_theme._density
    orig_scale = studio_theme._scale
    orig_feel = studio_theme._motion_feel
    orig_reduced = studio_theme._reduced_motion
    try:
        studio_theme.apply(
            "dark",
            app=qapp,
            accent="graphite",
            density="standard",
            scale=100,
            motion_feel="fluid",
        )
        stylesheet_calls: list[int] = []
        theme_emits: list[str] = []
        real_set_qss = qapp.setStyleSheet
        monkeypatch.setattr(
            qapp,
            "setStyleSheet",
            lambda qss: (stylesheet_calls.append(len(qss)), real_set_qss(qss)),
        )
        studio_theme.theme_changed.connect(theme_emits.append)
        try:
            studio_theme.apply(
                "dark",
                app=qapp,
                accent="graphite",
                density="standard",
                scale=100,
                motion_feel="snappy",
            )
            assert studio_theme.motion_feel == "snappy"
            studio_theme.apply(
                "dark",
                app=qapp,
                accent="graphite",
                density="standard",
                scale=100,
                motion_feel="reduced",
            )
            assert studio_theme.motion_feel == "reduced"
            assert studio_theme.reduced_motion is True
            assert stylesheet_calls == [], f"Expected 0 setStyleSheet calls on motion_feel-only change, got {len(stylesheet_calls)}"
            assert theme_emits == []
        finally:
            try:
                studio_theme.theme_changed.disconnect(theme_emits.append)
            except (RuntimeError, TypeError):
                pass
    finally:
        studio_theme.apply(
            orig_pref,
            app=qapp,
            accent=orig_accent,
            density=orig_density,
            scale=orig_scale,
            reduced_motion=orig_reduced,
            motion_feel=orig_feel,
        )


# ------------------------------------------------------------------ 5. CapturePage reuse & LibraryPage hideEvent


def test_capture_queue_widget_reuse_and_library_hide_stops_lightbox(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from cozone.core.scheduler import RUNNING
    from cozone.core.settings import Settings
    from cozone.gui.studio.media_focus import active_media_owner, claim_media_focus
    from cozone.gui.studio.page_capture import CapturePage
    from cozone.gui.studio.page_library import LibraryPage

    # A. CapturePage._refresh_live_queue_card() reuses row widgets across progress ticks without recreating QProgressBars.
    t1 = SimpleNamespace(
        id="task-1",
        status=RUNNING,
        title="合成采集任务 1",
        spec=SimpleNamespace(url="https://video.example.invalid/1", title="合成采集任务 1"),
        cur_done=10 * 1024 * 1024,
        cur_total=100 * 1024 * 1024,
        done=0,
        total=1,
        speed=1_500_000.0,
        message="",
        created_at=100.0,
        updated_at=200.0,
    )
    t2 = SimpleNamespace(
        id="task-2",
        status=RUNNING,
        title="合成采集任务 2",
        spec=SimpleNamespace(url="https://video.example.invalid/2", title="合成采集任务 2"),
        cur_done=20 * 1024 * 1024,
        cur_total=100 * 1024 * 1024,
        done=0,
        total=1,
        speed=2_000_000.0,
        message="",
        created_at=99.0,
        updated_at=199.0,
    )

    class _FakeHost(QObject):
        tasks_updated = Signal()
        settings_changed = Signal()
        library_changed = Signal()

        def __init__(self) -> None:
            super().__init__()
            self.s = Settings(out_dir=str(tmp_path / "dl"))
            self.sched = SimpleNamespace(paused=False, tasks={"task-1": t1, "task-2": t2})
            self.lib = None
            self.library = None
            self._lib_problem = None

    host = _FakeHost()
    capture = CapturePage(host)
    capture.resize(1100, 760)
    capture.show()
    qapp.processEvents()
    try:
        capture._refresh_live_queue_card()
        qapp.processEvents()
        initial_bars = [slot["bar"] for slot in capture._queue_row_slots if not slot["frame"].isHidden()]
        assert len(initial_bars) == 2
        initial_bar_ids = [id(b) for b in initial_bars]
        initial_frame_ids = [id(slot["frame"]) for slot in capture._queue_row_slots[:2]]
        assert all(isinstance(b, QProgressBar) for b in initial_bars)
        assert initial_bars[0].value() == 10
        assert initial_bars[1].value() == 20

        # Simulate 5 consecutive progress ticks: object identities MUST stay identical while values update.
        for step in (30, 50, 70, 85, 95):
            t1.cur_done = step * 1024 * 1024
            t1.speed = 2_000_000.0 + step * 10_000.0
            t2.cur_done = min(99, step + 4) * 1024 * 1024
            capture._refresh_live_queue_card()
            qapp.processEvents()
            cur_bars = [slot["bar"] for slot in capture._queue_row_slots if not slot["frame"].isHidden()]
            assert [id(b) for b in cur_bars] == initial_bar_ids
            assert [id(slot["frame"]) for slot in capture._queue_row_slots[:2]] == initial_frame_ids
            assert cur_bars[0].value() == step
            assert cur_bars[1].value() == min(99, step + 4)
    finally:
        capture.shutdown()
        capture.close()
        capture.deleteLater()
        _flush_qt(qapp)

    # B. LibraryPage stops active lightbox media on hideEvent().
    lib_page = LibraryPage(host)
    lib_page.resize(1100, 760)
    lib_page.show()
    qapp.processEvents()
    try:
        lb = lib_page.lightbox
        fake_mp = _FakeMp(parent=lb)
        lb._mp = fake_mp
        lib_page._active_media_path = str(tmp_path / "dl" / "demo.mp4")
        claim_media_focus("library", lib_page.pause_lightbox_playback)
        stop_media_calls: list[int] = []
        orig_stop_media = lb.stop_media

        def _spy_stop_media() -> None:
            stop_media_calls.append(1)
            orig_stop_media()

        monkeypatch.setattr(lb, "stop_media", _spy_stop_media)
        assert fake_mp.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        assert active_media_owner() == "library"

        lib_page.hide()
        qapp.processEvents()
        assert len(stop_media_calls) >= 1
        assert fake_mp.stop_calls >= 1
        assert fake_mp.playbackState() == QMediaPlayer.PlaybackState.StoppedState
        assert active_media_owner() != "library"
    finally:
        lib_page.shutdown()
        lib_page.close()
        lib_page.deleteLater()
        _flush_qt(qapp)
