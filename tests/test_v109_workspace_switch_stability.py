"""COZONE Studio v1.0.9 stability & responsiveness tests.

Covers:
(a) LocalCinemaProxy.cancel_stream & _close_all_remux active client/upstream socket abort < 200ms,
    plus LiveHubPage.stop_playback proxy-cancel-before-player-stop & abandon=True FnWorker audit.
(b) DbPortalOverlay.park() / park_portal() instant 0ms reopen + 30 rapid workspace switches across
    cinema/live/music/grab/ebook/portal with zero crashes, zero leaked QThreads, and coalesced refreshes.
(c) LoadingPulseBar 3px zero-idle-CPU hide/show, window_frame_clock binding, reduced-motion static bar,
    and theme reactivity.
(d) Standalone Cinema player window (_player_win) not paused on workspace switch while media_focus,
    tray minimize, and shutdown/close still pause/stop cleanly.
"""
from __future__ import annotations

import ast
import os
import socket
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QThread, QTimer, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import settings as S
from cozone.core.cinema_proxy import LocalCinemaProxy
from cozone.gui.studio import db_portal as db_portal_mod
from cozone.gui.studio import motion as motion_mod
from cozone.gui.studio.db_portal import DbPortalOverlay, close_portal, open_portal, park_portal
from cozone.gui.studio.db_section import DbSectionPage, DbSectionProvider, register_db_section, reset_db_sections
from cozone.gui.studio.motion import LoadingPulseBar
from cozone.gui.studio.theme import studio_theme
from cozone.gui.studio.window import StudioWindow

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _make_studio(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StudioWindow:
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("COZONE_NO_DESKTOP_SHORTCUT", "1")
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])
    monkeypatch.setattr("cozone.gui.studio.page_live.load_source_channels", lambda *a, **kw: [])

    opts = S.Settings(str(tmp_path / "settings.json"))
    opts.out_dir = str(tmp_path / "downloads")
    opts.check_updates = False
    opts.health_probe = False
    opts.restore_tasks = False
    opts.auto_update_kernel = False
    opts.onboarding_state = "done"

    win = StudioWindow(opts)
    if getattr(win, "page_cinema", None) is not None:
        win.page_cinema._init_load_timer.stop()
    win.resize(1200, 760)
    win.show()
    _flush_qt(qapp, rounds=2)
    return win


def _teardown_studio(qapp: QApplication, win: StudioWindow) -> None:
    try:
        close_portal(win)
    except Exception:
        pass
    try:
        win.shutdown()
    except Exception:
        pass
    try:
        win.close()
        win.deleteLater()
    except Exception:
        pass
    _flush_qt(qapp, rounds=4)


class _SpyPortalSection(DbSectionPage):
    def __init__(self, key: str = "javdb", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.section_key = key
        self.setObjectName(f"dbSpySection_{key}")
        self.enter_count = 0
        self.leave_count = 0
        self.shutdown_count = 0

    def on_enter(self, params=None) -> None:
        self.enter_count += 1

    def on_leave(self) -> None:
        self.leave_count += 1

    def shutdown(self) -> None:
        self.shutdown_count += 1


# ---------------------------------------------------------------------------
# (a) cinema_proxy.cancel_stream & _close_all_remux socket abort < 200ms
# ---------------------------------------------------------------------------


def test_cinema_proxy_cancel_stream_and_close_all_remux_abort_under_200ms() -> None:
    release_up = threading.Event()
    pre_hit = threading.Event()
    body_hit = threading.Event()
    held_conns: list[socket.socket] = []

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    up_port = srv.getsockname()[1]

    def _handle_up_conn(conn: socket.socket) -> None:
        try:
            conn.settimeout(1.0)
            req = conn.recv(4096)
            if b"/preheader" in req:
                pre_hit.set()
                release_up.wait(timeout=8.0)
            elif b"/midbody" in req:
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: video/mp2t\r\n"
                    b"Content-Length: 4194304\r\n\r\n"
                    + (b"\x47" + b"A" * 187) * 400
                )
                body_hit.set()
                release_up.wait(timeout=8.0)
            else:
                body = b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXT-X-ENDLIST\n"
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/vnd.apple.mpegurl\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + body
                )
        except OSError:
            pass

    def _serve_upstream() -> None:
        srv.settimeout(0.1)
        while not release_up.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            held_conns.append(conn)
            threading.Thread(target=_handle_up_conn, args=(conn,), daemon=True).start()

    t_up = threading.Thread(target=_serve_upstream, daemon=True)
    t_up.start()

    proxy = LocalCinemaProxy()
    keepalive_sock: socket.socket | None = None
    try:
        # 1) Pre-header stall aborted in < 200ms
        pre_url = proxy.register_stream(f"http://127.0.0.1:{up_port}/preheader.m3u8", public_only=False)
        pre_done = threading.Event()

        def _client_pre() -> None:
            try:
                with urllib.request.urlopen(pre_url, timeout=8.0) as r:
                    r.read()
            except BaseException:
                pass
            finally:
                pre_done.set()

        t_pre = threading.Thread(target=_client_pre, daemon=True)
        t_pre.start()
        assert pre_hit.wait(timeout=3.0), "Pre-header upstream request never arrived"
        t0 = time.monotonic()
        proxy.cancel_stream(pre_url)
        assert pre_done.wait(timeout=1.0), "Client read stayed blocked after cancel_stream (pre-header)"
        pre_ms = (time.monotonic() - t0) * 1000.0
        assert pre_ms < 200.0, f"Pre-header cancel_stream took {pre_ms:.1f}ms (expected <200ms)"
        t_pre.join(timeout=1.0)

        # 2) Mid-body stall aborted in < 200ms
        body_url = proxy.register_stream(
            f"http://127.0.0.1:{up_port}/midbody.ts", clear_seg_cache=False, public_only=False
        )
        got_first = threading.Event()
        body_done = threading.Event()

        def _client_body() -> None:
            try:
                with urllib.request.urlopen(body_url, timeout=8.0) as r:
                    if r.read(188):
                        got_first.set()
                    r.read()
            except BaseException:
                pass
            finally:
                body_done.set()

        t_body = threading.Thread(target=_client_body, daemon=True)
        t_body.start()
        assert body_hit.wait(timeout=3.0)
        assert got_first.wait(timeout=3.0)
        t1 = time.monotonic()
        proxy.cancel_stream(body_url)
        assert body_done.wait(timeout=1.0), "Client read stayed blocked after cancel_stream (mid-body)"
        body_ms = (time.monotonic() - t1) * 1000.0
        assert body_ms < 200.0, f"Mid-body cancel_stream took {body_ms:.1f}ms (expected <200ms)"
        t_body.join(timeout=1.0)

        # 3) Keep-alive localhost socket aborted immediately on cancel_stream
        ka_url = proxy.register_stream(
            f"http://127.0.0.1:{up_port}/ok.m3u8", clear_seg_cache=False, public_only=False
        )
        ka_path = "/" + ka_url.split("/", 3)[3]
        keepalive_sock = socket.create_connection(("127.0.0.1", proxy.port), timeout=2.0)
        keepalive_sock.sendall(
            f"GET {ka_path} HTTP/1.1\r\nHost: 127.0.0.1:{proxy.port}\r\nConnection: keep-alive\r\n\r\n".encode("ascii")
        )
        keepalive_sock.settimeout(2.0)
        resp_buf = bytearray()
        while b"#EXT-X-ENDLIST" not in resp_buf:
            piece = keepalive_sock.recv(4096)
            assert piece, "Unexpected early EOF before response body"
            resp_buf.extend(piece)
        assert b"200 OK" in resp_buf
        ka_eof = threading.Event()

        def _wait_ka_eof() -> None:
            assert keepalive_sock is not None
            keepalive_sock.settimeout(3.0)
            try:
                while True:
                    chunk = keepalive_sock.recv(64)
                    if chunk == b"":
                        ka_eof.set()
                        return
            except OSError:
                ka_eof.set()

        t_ka = threading.Thread(target=_wait_ka_eof, daemon=True)
        t_ka.start()
        time.sleep(0.02)
        t2 = time.monotonic()
        proxy.cancel_stream(ka_url)
        assert ka_eof.wait(timeout=1.0), "Keep-alive client socket did not receive EOF on cancel_stream"
        ka_ms = (time.monotonic() - t2) * 1000.0
        assert ka_ms < 200.0, f"Keep-alive cancel_stream took {ka_ms:.1f}ms (expected <200ms)"
        t_ka.join(timeout=1.0)

        # 4) _close_all_remux aborts active remux client socket immediately (< 200ms)
        remux_url = proxy.register_remux_stream(
            f"http://127.0.0.1:{up_port}/remux_src.m3u8", public_only=False
        )
        remux_tok = proxy._extract_token(remux_url)
        srv_pair_a, srv_pair_b = socket.socketpair()
        closed_flags: list[bool] = []
        class _FakeRemux:
            def close(self) -> None:
                closed_flags.append(True)

        try:
            assert proxy._register_client_socket(remux_tok, srv_pair_a) is True
            proxy._register_remux_session(remux_tok, _FakeRemux())
            peer_eof = threading.Event()

            def _read_remux_peer() -> None:
                srv_pair_b.settimeout(3.0)
                try:
                    data = srv_pair_b.recv(16)
                    if data == b"":
                        peer_eof.set()
                except OSError:
                    peer_eof.set()

            t_rmx = threading.Thread(target=_read_remux_peer, daemon=True)
            t_rmx.start()
            time.sleep(0.02)
            t3 = time.monotonic()
            proxy._close_all_remux()
            assert peer_eof.wait(timeout=1.0), "Remux client socket did not unblock on _close_all_remux()"
            rmx_ms = (time.monotonic() - t3) * 1000.0
            assert rmx_ms < 200.0, f"_close_all_remux took {rmx_ms:.1f}ms (expected <200ms)"
            assert closed_flags == [True]
            t_rmx.join(timeout=1.0)
        finally:
            for s in (srv_pair_a, srv_pair_b):
                try:
                    s.close()
                except OSError:
                    pass
    finally:
        release_up.set()
        if keepalive_sock is not None:
            try:
                keepalive_sock.close()
            except OSError:
                pass
        for c in held_conns:
            try:
                c.close()
            except OSError:
                pass
        try:
            srv.close()
        except OSError:
            pass
        assert proxy.shutdown(timeout=3.0) is True
        t_up.join(timeout=1.0)


def test_page_live_stop_playback_cancels_proxy_before_player_stop_and_abandon_true(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # AST audit: every FnWorker(...) call in page_live.py must pass abandon=True
    src = (REPO_ROOT / "cozone" / "gui" / "studio" / "page_live.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "FnWorker"
    ]
    assert len(fn_calls) >= 6
    for call in fn_calls:
        kw_map = {kw.arg: kw.value for kw in call.keywords}
        assert "abandon" in kw_map, f"FnWorker at line {call.lineno} missing abandon=True"
        assert isinstance(kw_map["abandon"], ast.Constant) and kw_map["abandon"].value is True

    # Behavioral check: page_live.stop_playback cancels proxy stream BEFORE self._player.stop_playback
    win = _make_studio(qapp, tmp_path, monkeypatch)
    try:
        live = win._ensure_live_page()
        events: list[str] = []
        fake_proxy = SimpleNamespace(cancel_stream=lambda u: events.append(f"cancel:{u}"))
        fake_player = SimpleNamespace(
            _proxy=fake_proxy,
            _cur_proxy_url="http://127.0.0.1:50001/stream/live_tok/index.m3u8",
            _base_live_proxy_url="http://127.0.0.1:50001/stream/live_tok/index.m3u8",
            stop_playback=lambda **kw: events.append("player.stop_playback"),
        )
        live._player = fake_player
        live.stop_playback()
        assert events == [
            "cancel:http://127.0.0.1:50001/stream/live_tok/index.m3u8",
            "player.stop_playback",
        ]
        live._player = None
    finally:
        _teardown_studio(qapp, win)


# ---------------------------------------------------------------------------
# (b) Portal park/unpark + 30 rapid workspace switches stress test
# ---------------------------------------------------------------------------


def test_portal_park_and_30_rapid_workspace_switches_stability_and_zero_leaks(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[_SpyPortalSection] = []

    def _factory(_portal):
        sec = _SpyPortalSection("javdb")
        created.append(sec)
        return sec

    reset_db_sections()
    register_db_section(
        DbSectionProvider(key="javdb", title="JavDB", icon="film", order=10, enabled=True, factory=_factory)
    )
    win = _make_studio(qapp, tmp_path, monkeypatch)
    try:
        # 1) Park & instant reopen on workspace switch preserves mounted portal & sections
        p1 = open_portal(win)
        _flush_qt(qapp, rounds=2)
        assert isinstance(p1, DbPortalOverlay)
        assert win._db_portal_active is True
        assert len(created) == 1
        assert created[0].enter_count == 1
        assert created[0].leave_count == 0

        win.switch_workspace("grab")
        _flush_qt(qapp, rounds=1)
        assert win._db_portal_active is False
        assert win.findChildren(QWidget, "dbPortal") == []
        assert getattr(win, "_db_portal", None) is p1
        assert p1.isHidden() is True
        assert created[0].leave_count == 1
        assert created[0].shutdown_count == 0

        t_reopen = time.monotonic()
        p2 = open_portal(win)
        reopen_ms = (time.monotonic() - t_reopen) * 1000.0
        assert p2 is p1, "open_portal must reuse parked portal without recreating"
        assert win._db_portal_active is True
        assert p2.isVisible() is True
        assert len(created) == 1, "section factory must NOT re-run on unpark"
        assert created[0].enter_count == 2
        assert reopen_ms < 50.0, f"Unpark reopen took {reopen_ms:.1f}ms"

        # Explicit park_portal() also works directly
        park_portal(win)
        assert win._db_portal_active is False
        assert created[0].leave_count == 2
        assert created[0].shutdown_count == 0

        # 2) Warm up lazy workspaces once so we measure steady-state switch latency cleanly
        for ws in ("cinema", "live", "music", "grab", "ebook"):
            win.switch_workspace(ws)
        for pg_key in ("transfers", "subscriptions", "library", "control"):
            win.switch_page(pg_key)
        _flush_qt(qapp, rounds=2)

        # Spy on page_library / page_transfers refresh coalescing during rapid switches
        lib_refreshes = [0]
        orig_lib_refresh = win.page_library.refresh
        monkeypatch.setattr(
            win.page_library,
            "refresh",
            lambda: (lib_refreshes.__setitem__(0, lib_refreshes[0] + 1), orig_lib_refresh()),
        )

        # 3) 30 rapid switches across cinema / live / music / grab / ebook / portal
        sequence = [
            ("ws", "cinema"),
            ("ws", "live"),
            ("ws", "music"),
            ("ws", "grab"),
            ("page", "transfers"),
            ("page", "library"),
            ("page", "subscriptions"),
            ("page", "control"),
            ("ws", "ebook"),
            ("portal", "open"),
        ] * 3
        assert len(sequence) == 30

        switch_times_ms: list[float] = []
        for kind, target in sequence:
            t_sw = time.monotonic()
            if kind == "ws":
                win.switch_workspace(target)
            elif kind == "page":
                win.switch_page(target)
            else:
                open_portal(win)
            switch_times_ms.append((time.monotonic() - t_sw) * 1000.0)

        # Coalesced refreshes must NOT have executed synchronously while rapidly passing through library
        assert lib_refreshes[0] == 0
        avg_ms = sum(switch_times_ms) / len(switch_times_ms)
        max_ms = max(switch_times_ms)
        assert avg_ms < 40.0, f"Average switch latency too slow: {avg_ms:.2f}ms (max {max_ms:.2f}ms)"
        assert len(created) == 1, "Portal section was unexpectedly destroyed/recreated during rapid switches"

        _flush_qt(qapp, rounds=2)

        # Verify deferred single-shot refresh runs once when staying on library
        win.switch_page("library")
        _flush_qt(qapp, rounds=2)
        assert lib_refreshes[0] == 1

        # 4) Close/shutdown must tear down parked portal cleanly (no double on_leave) and leak 0 QThreads
        win.switch_workspace("cinema")
        assert win._db_portal_active is False
        leaves_before_shutdown = created[0].leave_count
        win.shutdown()
        _flush_qt(qapp, rounds=3)
        assert created[0].shutdown_count == 1
        assert created[0].leave_count == leaves_before_shutdown
        assert win.findChildren(DbPortalOverlay) == []

        running_qthreads = [t for t in win.findChildren(QThread) if t.isRunning()]
        assert running_qthreads == [], f"Leaked running QThreads: {running_qthreads}"
        active_refresh_timer = win._page_refresh_timer.isActive()
        assert active_refresh_timer is False
    finally:
        _teardown_studio(qapp, win)
        reset_db_sections()
        db_portal_mod.register_default_db_sections()


# ---------------------------------------------------------------------------
# (c) LoadingPulseBar idle-0-CPU, FrameClock, reduced motion & theme reactivity
# ---------------------------------------------------------------------------


def test_loading_pulse_bar_zero_idle_cpu_and_reduced_motion(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = _make_studio(qapp, tmp_path, monkeypatch)
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel
    prev_theme = studio_theme.name
    motion_mod.set_force_motion_for_tests(True)
    try:
        # Settle NavRail springs so active_subscribers baseline is strictly 0
        for drv in list((getattr(win.nav_rail, "_og_spring_anims", None) or {}).values()):
            drv.stop(invoke_finished=True)
        _flush_qt(qapp, rounds=1)
        assert win.frame_clock.diagnostics()["active_subscribers"] == 0

        bar = LoadingPulseBar(win._central)
        bar.setGeometry(0, 0, 400, 3)
        assert bar.height() == 3
        assert bar.is_animating is False
        assert win.frame_clock.diagnostics()["active_subscribers"] == 0

        # Show -> subscribes to window_frame_clock
        bar.show()
        _flush_qt(qapp, rounds=1)
        assert bar.is_animating is True
        assert win.frame_clock.diagnostics()["active_subscribers"] == 1

        # Hide -> auto-stops immediately (0% idle CPU)
        bar.hide()
        _flush_qt(qapp, rounds=1)
        assert bar.is_animating is False
        assert win.frame_clock.diagnostics()["active_subscribers"] == 0

        # Show again -> resumes, then reduced motion stops it & paints a static accent bar
        bar.set_loading(True)
        _flush_qt(qapp, rounds=1)
        assert bar.is_animating is True
        assert win.frame_clock.diagnostics()["active_subscribers"] == 1

        studio_theme.apply("obsidian", reduced_motion=True, motion_feel="reduced")
        motion_mod.sync_window_motion_policy(win)
        _flush_qt(qapp, rounds=1)
        assert bar.is_animating is False
        assert win.frame_clock.diagnostics()["active_subscribers"] == 0

        # Verify static subtle accent bar actually renders non-transparent pixels in obsidian & alabaster
        for theme_name in ("obsidian", "alabaster"):
            studio_theme.apply(theme_name, reduced_motion=True, motion_feel="reduced")
            _flush_qt(qapp, rounds=1)
            img = QImage(240, 3, QImage.Format_ARGB32_Premultiplied)
            img.fill(QColor(0, 0, 0, 0))
            bar.resize(240, 3)
            bar.render(img)
            mid_px = img.pixelColor(120, 1)
            assert mid_px.alpha() > 40, f"{theme_name}: reduced-motion static accent bar painted empty"

        bar.shutdown()
        bar.deleteLater()
        _flush_qt(qapp, rounds=2)
        assert win.frame_clock.diagnostics()["active_subscribers"] == 0
    finally:
        motion_mod.set_force_motion_for_tests(False)
        studio_theme.apply(prev_theme, reduced_motion=prev_reduced, motion_feel=prev_feel)
        _teardown_studio(qapp, win)


# ---------------------------------------------------------------------------
# (d) Standalone Cinema window coordination vs tray/shutdown/media_focus
# ---------------------------------------------------------------------------


def test_standalone_cinema_window_survives_workspace_switch_but_pauses_on_focus_tray_shutdown(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = _make_studio(qapp, tmp_path, monkeypatch)
    standalone = QWidget(None, Qt.Window)
    standalone.resize(480, 270)
    try:
        cinema = win._ensure_cinema_page()
        pauses: list[str] = []
        monkeypatch.setattr(cinema, "pause_if_playing", lambda **kw: pauses.append("pause"))

        # 1) With visible standalone _player_win: clicking other workspaces/pages must NOT pause Cinema
        standalone.show()
        _flush_qt(qapp, rounds=1)
        cinema._player_win = standalone
        win.switch_workspace("cinema")
        pauses.clear()

        win.switch_workspace("music")
        win.switch_workspace("grab")
        win.switch_page("control")
        win.switch_workspace("ebook")
        win.switch_workspace("live")
        assert pauses == [], f"Standalone Cinema player was paused on workspace switch: {pauses}"

        # 2) Media focus claimed by Music MUST still pause Cinema
        win._on_media_focus_changed("music")
        assert pauses == ["pause"]

        # 3) Tray minimize / window hide MUST still pause Cinema
        pauses.clear()
        win.s.minimize_to_tray = True
        fake_tray = SimpleNamespace(isVisible=lambda: True, showMessage=lambda *a, **kw: None, hide=lambda: None)
        win._tray = fake_tray
        win.close()  # ignored -> minimizes to tray & hides
        _flush_qt(qapp, rounds=1)
        assert len(pauses) >= 1, "Tray minimize must still pause Cinema"

        # 4) Explicit force close / quit MUST still pause Cinema
        pauses.clear()
        win._force_quit = True
        win.show()
        _flush_qt(qapp, rounds=1)
        win.close()
        _flush_qt(qapp, rounds=1)
        assert len(pauses) >= 1, "Window close/shutdown must still pause Cinema"

        # 5) When _player_win is hidden (no standalone window), workspace switch MUST pause embedded Cinema
        win2 = _make_studio(qapp, tmp_path / "w2", monkeypatch)
        try:
            cinema2 = win2._ensure_cinema_page()
            pauses2: list[str] = []
            monkeypatch.setattr(cinema2, "pause_if_playing", lambda **kw: pauses2.append("pause"))
            standalone.hide()
            cinema2._player_win = standalone
            win2.switch_workspace("cinema")
            pauses2.clear()
            win2.switch_workspace("grab")
            assert pauses2 == ["pause"], "Embedded Cinema (hidden standalone win) must pause on workspace switch"
        finally:
            _teardown_studio(qapp, win2)
    finally:
        standalone.close()
        standalone.deleteLater()
        _teardown_studio(qapp, win)
