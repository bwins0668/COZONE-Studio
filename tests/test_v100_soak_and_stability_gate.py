"""COZONE v1.0.0 GA 100-cycle high-frequency soak, leak & stability gate suite.

Gates covered:
1. 100-Cycle Workspace × Theme × Drawer × Toast × Portal Churn Soak:
   - Real ``StudioWindow`` (with offline mocks for background network probes) cycling
     100 rapid iterations across ``cinema``, ``live``, ``music``, ``capture``,
     ``transfers``, ``subscriptions``, ``library``, ``control``, all 4 themes
     (``obsidian``, ``midnight``, ``alabaster``, ``paper``), ``ToastBanner`` flash/clear,
     ``SlideDrawer`` open/dismiss, and ``DbPortalOverlay`` (``vhub`` + ``comic``).
   - Asserts bounded ``studio_theme.theme_changed`` receiver count between cycle 10
     and cycle 100 (``delta <= 2``), ``frame_clock.diagnostics()["active_subscribers"] == 0``
     once settled, and ``0`` active ``QTimer`` instances under ``win`` and all child pages
     after ``close_portal(win)`` + ``win.shutdown()`` + ``win.close()``.
2. 50-Cycle Multi-Surface Media Focus & Proxy Start/Stop Churn Soak:
   - 50 rapid alternating cycles across ``LocalCinemaProxy`` (``start`` ->
     ``register_stream`` -> ``cancel_stream`` -> ``stop``) and ``media_focus``
     (``cinema`` -> ``music`` -> ``live`` -> ``portal`` -> ``pip`` -> ``release``),
     asserting ``port == 0`` after every ``stop``, live recreated ``_prefetch_pool``
     on every ``start``, bounded thread count (``delta <= 4``), and deterministic
     focus cleanup.
3. Concurrent Store & Backup Stability Smoke:
   - Concurrent multi-thread ``CinemaStore`` + ``MusicLibraryStore`` writes/reads +
     config backup snapshot alongside ``StudioWindow`` shutdown, verifying clean
     Windows file-handle release via ``shutil.rmtree`` with zero ``PermissionError``.

Strictly 100% offline: blocks all non-loopback socket connections, isolates all state
under ``tmp_path``, runs under ``QT_QPA_PLATFORM=offscreen``, and never imports
``PySide6.QtWebEngine*`` in the main pytest process.
"""
from __future__ import annotations

import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import SIGNAL, QCoreApplication, QEvent, QTimer
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_proxy import LocalCinemaProxy
from cozone.core.cinema_store import CinemaStore
from cozone.core.comic_models import ComicPage
from cozone.core.config_backup import export_migration_capsule
from cozone.core.music_library_store import LocalMusicTrack, MusicLibraryStore
from cozone.core.settings import Settings
from cozone.core.vhub_models import VhubCatalogPage
from cozone.gui.studio import media_focus as mf
from cozone.gui.studio.db_portal import DbPortalOverlay, close_portal, open_portal
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _theme_changed_receivers() -> int:
    return int(studio_theme.receivers(SIGNAL("theme_changed(QString)")))


def _collect_active_timers(*roots: QWidget | None) -> list[tuple[str, str, int, bool]]:
    active: list[tuple[str, str, int, bool]] = []
    seen_ids: set[int] = set()
    for root in roots:
        if root is None:
            continue
        for tmr in root.findChildren(QTimer):
            tid = id(tmr)
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
            if tmr.isActive():
                parent = tmr.parent()
                owner_cls = parent.__class__.__name__ if parent is not None else "None"
                owner_name = parent.objectName() if parent is not None else ""
                active.append((owner_cls, owner_name, int(tmr.interval()), bool(tmr.isSingleShot())))
    return active


def _patch_app_dir_everywhere(monkeypatch: pytest.MonkeyPatch, app_root: Path) -> None:
    from cozone.core import config_backup, db_credentials, settings, vhub_registry

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(vhub_registry, "app_dir", lambda: app_root)
    monkeypatch.setattr(config_backup, "app_dir", lambda: app_root)
    monkeypatch.setattr(
        db_credentials,
        "default_credentials_path",
        lambda: app_root / "db-module" / "c.bin",
    )
    for mod_name in (
        "cozone.gui.studio.window",
        "cozone.gui.studio.engine_host",
        "cozone.gui.studio.cinema_player",
        "cozone.gui.studio.javdb_player_host",
        "cozone.gui.studio.javdb_player_window",
        "cozone.gui.studio.page_cinema",
        "cozone.gui.studio.page_control_center",
        "cozone.gui.studio.page_library",
        "cozone.gui.studio.page_live",
        "cozone.gui.studio.page_music",
        "cozone.gui.studio.vhub_browser",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)


def _install_offline_studio_mocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub background network probes across Studio workspaces & Portal sections."""
    from cozone.core import (
        cinema_curated,
        cinema_providers,
        comic_mangadex,
        comic_webtoon,
        free_music_hub,
    )
    from cozone.gui.studio import (
        db_portal,
        page_cinema,
        page_cnhifi,
        page_live,
        vhub_browser,
        vhub_section,
    )

    orig_live_init = page_live.LiveHubPage.__init__

    def _offline_live_init(self, host_obj, parent=None, **kwargs):
        kwargs["auto_probe"] = False
        return orig_live_init(self, host_obj, parent, **kwargs)

    monkeypatch.setattr(page_live.LiveHubPage, "__init__", _offline_live_init)
    monkeypatch.setattr(cinema_curated, "get_curated_vertical_items", lambda *_a, **_kw: [])
    monkeypatch.setattr(page_cinema, "get_curated_vertical_items", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        cinema_providers,
        "fetch_playable_catalog_page",
        lambda *_a, **_kw: ([], [], False),
    )
    monkeypatch.setattr(
        page_cinema,
        "fetch_playable_catalog_page",
        lambda *_a, **_kw: ([], [], False),
    )
    monkeypatch.setattr(free_music_hub.FreeMusicHub, "featured_cards", lambda _self, _cat="all": [])
    monkeypatch.setattr(
        page_cnhifi.CnHifiStandalonePage,
        "_hydrate_covers_async",
        lambda _self, *_a, **_kw: None,
    )

    # Enforce Lite-safe offline path so WebEngine is never imported in the main process.
    monkeypatch.setattr(vhub_browser, "webengine_available", lambda: False)
    monkeypatch.setattr(vhub_section, "webengine_available", lambda: False)

    def _stub_vhub_load_async(
        loader_self,
        adapter,
        *,
        category: str = "",
        page: int = 1,
        query: str = "",
        profile=None,
        cookies=None,
    ) -> str:
        _ = (category, query, profile, cookies)
        req_id = f"soak-vhub-{int(time.monotonic() * 1_000_000)}"
        site_key = str(getattr(adapter, "key", "demo") or "demo")
        QTimer.singleShot(
            0,
            loader_self,
            lambda r=req_id, k=site_key, p=page: loader_self.loaded.emit(
                r,
                VhubCatalogPage(site_key=k, items=(), page=p, has_next=False),
            ),
        )
        return req_id

    monkeypatch.setattr(vhub_section.VhubCatalogLoader, "load_async", _stub_vhub_load_async)
    monkeypatch.setattr(
        comic_webtoon.WebtoonSource,
        "search",
        lambda _self, _q, page, _stop: ComicPage(items=[], page=page, has_next=False),
    )
    monkeypatch.setattr(
        comic_mangadex.MangaDexSource,
        "search",
        lambda _self, _q, page, _stop: ComicPage(items=[], page=page, has_next=False),
    )
    monkeypatch.setattr(db_portal, "_PORTAL_VEIL_MS", 0)


@pytest.fixture(autouse=True)
def _isolated_offline_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate filesystem/env state, block all non-loopback network, and restore theme/focus."""
    from cozone.core import vhub_registry

    app_root = tmp_path / "app"
    appdata = tmp_path / "ad"
    localappdata = tmp_path / "lad"
    home = tmp_path / "hm"
    temp = tmp_path / "tmp"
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
    monkeypatch.setenv("OG_INTENT_PROBE", "0")

    _patch_app_dir_everywhere(monkeypatch, app_root)

    # Hard offline network guard: allow loopback 127.0.0.1 / ::1 / localhost only.
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    blocked_targets: list[object] = []

    def _check_loopback(address: object) -> None:
        host = address[0] if isinstance(address, tuple) and address else str(address)
        if str(host).strip().lower() not in _LOOPBACK_HOSTS:
            blocked_targets.append(address)
            raise OSError(f"Offline soak gate blocked non-loopback socket connect to {address!r}")

    def _guarded_connect(sock_self: socket.socket, address) -> None:
        _check_loopback(address)
        return real_connect(sock_self, address)

    def _guarded_connect_ex(sock_self: socket.socket, address) -> int:
        _check_loopback(address)
        return real_connect_ex(sock_self, address)

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)

    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct

    mf.reset_media_focus_for_tests()
    vhub_registry.health_tracker().reset()
    try:
        yield app_root, blocked_targets
        assert blocked_targets == [], f"Unexpected public network attempts detected: {blocked_targets!r}"
    finally:
        mf.reset_media_focus_for_tests()
        vhub_registry.health_tracker().reset()
        qapp = QApplication.instance()
        if isinstance(qapp, QApplication):
            studio_theme.apply(
                prev_pref,
                app=qapp,
                accent=prev_accent,
                density=prev_density,
                scale=prev_scale,
            )


# ==============================================================================
# Gate 1 — 100-Cycle Workspace × Theme × Drawer × Toast × Portal Churn Soak
# ==============================================================================


def test_gate1_100_cycle_workspace_theme_drawer_toast_and_portal_churn_soak(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolated_offline_env,
) -> None:
    """100 rapid cycles across 8 workspaces/pages, 4 themes, drawer, toasts & portal leak zero receivers/timers."""
    from cozone.gui.studio import db_portal, window as window_mod

    app_root, blocked_targets = _isolated_offline_env
    _install_offline_studio_mocks(monkeypatch)
    monkeypatch.setattr(window_mod, "app_dir", lambda: app_root)
    db_portal._remember_section("vhub")

    opts = Settings(out_dir=str(tmp_path / "downloads"))
    opts.check_updates = False
    opts.health_probe = False
    opts.restore_tasks = False

    win = window_mod.StudioWindow(opts)
    win.resize(960, 620)
    win.show()
    _flush_qt(qapp)

    workspace_targets: tuple[tuple[str, str], ...] = (
        ("ws", "cinema"),
        ("ws", "live"),
        ("ws", "music"),
        ("page", "capture"),
        ("page", "transfers"),
        ("page", "subscriptions"),
        ("page", "library"),
        ("page", "control"),
    )
    # Cycle all 4 Studio themes (obsidian, midnight, alabaster, paper) + post-hydration switches.
    full_theme_cycles: frozenset[int] = frozenset({2, 4, 6, 8, 52, 96})
    portal_open_cycles: frozenset[int] = frozenset({5, 22, 40, 58, 76, 94})
    visited_targets: set[str] = set()
    applied_themes: list[str] = []
    portal_cycles = 0
    theme_idx = 0
    recv_cycle_10 = -1
    recv_cycle_100 = -1

    try:
        for cycle in range(1, 101):
            mode, key = workspace_targets[(cycle - 1) % len(workspace_targets)]
            if mode == "ws":
                win.switch_workspace(key)
            else:
                win.switch_page(key)
            visited_targets.add(key)

            if cycle in full_theme_cycles:
                th_name = STUDIO_THEMES[theme_idx % len(STUDIO_THEMES)]
                theme_idx += 1
                resolved = studio_theme.apply(th_name, app=qapp)
                applied_themes.append(resolved)

            # Flash & clear toast stack
            win.toast.flash(f"稳定性巡检提示 {cycle}", duration_ms=2400)
            assert win.toast.active_count >= 1
            if cycle % 2 == 0:
                win.toast.clear()
                assert win.toast.active_count == 0

            # Open & close SlideDrawer with transient content widget
            drawer_body = QLabel(f"抽屉检视详情 {cycle}")
            win.drawer.show_content(f"详情 {cycle}", drawer_body)
            assert win.drawer.isVisible() is True
            win.drawer.dismiss()
            assert win.drawer.isVisible() is False

            # Open DbPortalOverlay, switch across both vhub & comic, and close_portal
            if cycle in portal_open_cycles:
                portal = open_portal(win)
                assert isinstance(portal, DbPortalOverlay)
                assert portal.isVisible() is True
                if portal_cycles % 2 == 0:
                    assert portal.switch_section("vhub") is True
                    assert portal.active_section_key() == "vhub"
                    assert portal.switch_section("comic") is True
                    assert portal.active_section_key() == "comic"
                else:
                    assert portal.switch_section("comic") is True
                    assert portal.active_section_key() == "comic"
                    assert portal.switch_section("vhub") is True
                    assert portal.active_section_key() == "vhub"
                close_portal(win)
                assert portal.isVisible() is False
                _flush_qt(qapp, rounds=1)
                assert win._db_portal_active is False
                portal_cycles += 1

            if cycle in (10, 100):
                win.toast.clear()
                win.drawer.dismiss()
                close_portal(win)
                _flush_qt(qapp, rounds=4)
                gc.collect()
                _flush_qt(qapp, rounds=2)
                if cycle == 10:
                    recv_cycle_10 = _theme_changed_receivers()
                else:
                    recv_cycle_100 = _theme_changed_receivers()
            elif cycle % 5 == 0:
                _flush_qt(qapp, rounds=1)

        # Verify all 8 workspaces/pages, all 4 themes, and 6 full portal cycles executed.
        assert visited_targets == {
            "cinema",
            "live",
            "music",
            "capture",
            "transfers",
            "subscriptions",
            "library",
            "control",
        }
        assert set(applied_themes) == set(STUDIO_THEMES)
        assert len(applied_themes) == 6
        assert portal_cycles == 6

        # 1a. studio_theme.theme_changed receiver count must not grow unboundedly (delta <= 2).
        assert recv_cycle_10 > 0
        receiver_delta = recv_cycle_100 - recv_cycle_10
        assert receiver_delta <= 2, (
            f"theme_changed receivers leaked: cycle10={recv_cycle_10}, "
            f"cycle100={recv_cycle_100}, delta={receiver_delta}"
        )

        # 1b. Also verify live FrameClock subscription activates while toast is visible and settles back to 0 when idle.
        win.toast.flash("时钟存活验证", duration_ms=1500)
        _flush_qt(qapp, rounds=2)
        assert win.toast.isVisible() is True
        win.toast._bar_clock.set_active(True)
        assert win.frame_clock.diagnostics()["active_subscribers"] >= 1
        win.toast.clear()
        _flush_qt(qapp, rounds=3)
        clock_diag = win.frame_clock.diagnostics()
        assert clock_diag["active_subscribers"] == 0, f"Leaked active FrameClock subscribers: {clock_diag}"

        # 1c. After close_portal(win) + win.shutdown() + win.close(), 0 active QTimers remain!
        close_portal(win)
        win.shutdown()
        win.close()
        _flush_qt(qapp, rounds=4)

        child_pages: list[QWidget | None] = [
            win,
            win.page_cinema,
            win.page_live,
            win.page_music,
            *win._pages.values(),
        ]
        stray_timers = _collect_active_timers(*child_pages)
        assert stray_timers == [], f"Active QTimer leak after shutdown/close: {stray_timers}"
        assert blocked_targets == []
    finally:
        close_portal(win)
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp, rounds=4)
        gc.collect()


# ==============================================================================
# Gate 2 — 50-Cycle Multi-Surface Media Focus & Proxy Start/Stop Churn Soak
# ==============================================================================


def _start_loopback_media_server() -> tuple[ThreadingHTTPServer, threading.Thread, int]:
    """Start fast local 127.0.0.1 HTTP server serving synthetic HLS playlists & TS chunks."""

    class _MediaHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path.endswith(".m3u8"):
                body = (
                    b"#EXTM3U\n"
                    b"#EXT-X-VERSION:3\n"
                    b"#EXT-X-TARGETDURATION:4\n"
                    b"#EXTINF:4.0,\n"
                    b"seg0.ts\n"
                    b"#EXT-X-ENDLIST\n"
                )
                ctype = "application/vnd.apple.mpegurl"
            else:
                body = (b"\x47" + b"M" * 187) * 8
                ctype = "video/mp2t"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _MediaHandler)
    server.daemon_threads = True
    port = int(server.server_address[1])
    srv_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.02},
        daemon=True,
        name="soak-loopback-hls",
    )
    srv_thread.start()
    return server, srv_thread, port


def test_gate2_50_cycle_media_focus_and_proxy_start_stop_churn_soak() -> None:
    """50 alternating cycles across LocalCinemaProxy & media_focus keep port==0, fresh pools & bounded threads."""
    server, srv_thread, up_port = _start_loopback_media_server()
    proxy = LocalCinemaProxy()
    proxy._prewarm_head_segments = lambda _reg: None  # type: ignore[method-assign]

    focus_events: list[str | None] = []
    unsub = mf.subscribe_focus_changed(focus_events.append)
    pause_counts: dict[str, int] = {
        "cinema": 0,
        "music": 0,
        "live": 0,
        "portal": 0,
        "pip": 0,
    }

    gc.collect()
    baseline_threads = threading.active_count()
    prev_pool_obj: object | None = None

    register_actions_fn = getattr(mf, "register_media_actions", None)
    dispatch_action_fn = getattr(mf, "dispatch_media_action", None)
    action_hits = 0

    def _bump_action() -> None:
        nonlocal action_hits
        action_hits += 1

    try:
        for cycle in range(50):
            # ---- A. LocalCinemaProxy: start -> register_stream -> cancel_stream -> stop ----
            bound_port = proxy.start()
            assert bound_port > 0, f"cycle {cycle}: proxy.start() returned {bound_port}"
            assert proxy.running is True

            cur_pool = proxy._prefetch_pool
            assert cur_pool is not None
            if prev_pool_obj is not None:
                assert cur_pool is not prev_pool_obj, f"cycle {cycle}: _prefetch_pool was not recreated after stop()"
            prev_pool_obj = cur_pool
            assert cur_pool.submit(lambda c=cycle: c + 100).result(timeout=2.0) == cycle + 100

            up_url = (
                f"http://127.0.0.1:{up_port}/c/{cycle}/index.m3u8"
                if cycle % 2 == 0
                else f"http://127.0.0.1:{up_port}/c/{cycle}/clip.ts"
            )
            proxy_url = proxy.register_stream(up_url, public_only=False)
            assert proxy_url.startswith(f"http://127.0.0.1:{bound_port}/")
            tok = proxy._extract_token(proxy_url)
            reg = proxy._get_stream(tok)
            assert reg is not None and reg.cancelled is False

            # Exercise real loopback HTTP proxy pass-through + HTTP 410 post-cancel check every 5th cycle.
            if cycle % 5 == 0:
                with urllib.request.urlopen(proxy_url, timeout=3.0) as resp:
                    payload = resp.read()
                assert len(payload) > 0

            proxy.cancel_stream(proxy_url)
            assert reg.cancelled is True

            if cycle % 5 == 0:
                with pytest.raises(urllib.error.HTTPError) as exc_info:
                    urllib.request.urlopen(proxy_url, timeout=3.0)
                assert exc_info.value.code == 410

            proxy.stop()
            assert proxy.port == 0, f"cycle {cycle}: proxy.port={proxy.port} after stop()"
            assert proxy.running is False

            # ---- B. media_focus: cinema -> music -> live -> portal -> pip -> release ----
            mf.claim_media_focus("cinema", lambda: pause_counts.__setitem__("cinema", pause_counts["cinema"] + 1))
            assert mf.active_media_owner() == "cinema"

            if callable(register_actions_fn) and callable(dispatch_action_fn):
                register_actions_fn("cinema", {"toggle_play": _bump_action})
                assert dispatch_action_fn("toggle_play") is True

            mf.claim_media_focus("music", lambda: pause_counts.__setitem__("music", pause_counts["music"] + 1))
            assert mf.active_media_owner() == "music"

            mf.claim_media_focus("live", lambda: pause_counts.__setitem__("live", pause_counts["live"] + 1))
            assert mf.active_media_owner() == "live"

            mf.claim_media_focus("portal", lambda: pause_counts.__setitem__("portal", pause_counts["portal"] + 1))
            assert mf.active_media_owner() == "portal"

            # Alternate standalone PiP (pauses portal) and aliased PiP (alias_of="portal", preserves portal).
            if cycle % 2 == 0:
                mf.claim_media_focus("pip", lambda: pause_counts.__setitem__("pip", pause_counts["pip"] + 1))
            else:
                mf.claim_media_focus(
                    "pip",
                    lambda: pause_counts.__setitem__("pip", pause_counts["pip"] + 1),
                    alias_of="portal",
                )
            assert mf.active_media_owner() == "pip"

            mf.release_media_focus("pip")
            assert mf.active_media_owner() is None

        # Verify deterministic pause counts across all 50 cycles:
        # cinema->music (50x), music->live (50x), live->portal (50x), portal->pip (25x non-aliased), pip released (0x).
        assert pause_counts["cinema"] == 50
        assert pause_counts["music"] == 50
        assert pause_counts["live"] == 50
        assert pause_counts["portal"] == 25
        assert pause_counts["pip"] == 0
        assert focus_events[-1] is None
        if callable(register_actions_fn) and callable(dispatch_action_fn):
            assert action_hits == 50
            assert dispatch_action_fn("toggle_play") is False

        # Unsubscribe focus listener & verify zero residual notifications.
        unsub()
        events_len = len(focus_events)
        mf.claim_media_focus("cinema", None)
        mf.release_media_focus("cinema")
        assert len(focus_events) == events_len
        assert mf.active_media_owner() is None

        # Thread count must stay strictly bounded after 50 proxy + pool start/stop cycles (delta <= 4).
        gc.collect()
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and (threading.active_count() - baseline_threads) > 4:
            time.sleep(0.02)
        thread_delta = threading.active_count() - baseline_threads
        assert thread_delta <= 4, (
            f"Thread leak after 50 proxy/focus churn cycles: baseline={baseline_threads}, "
            f"after={threading.active_count()}, delta={thread_delta}"
        )
    finally:
        unsub()
        proxy.stop()
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=2.0)


# ==============================================================================
# Gate 3 — Concurrent Store & Backup Stability Smoke (Windows rmtree Clean)
# ==============================================================================


def test_gate3_concurrent_store_and_backup_stability_windows_handle_release(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent CinemaStore + MusicLibraryStore + backup capsule + StudioWindow shutdown release all file handles."""
    from cozone.gui.studio import window as window_mod

    # Dedicated sub-tree deleted explicitly via shutil.rmtree(..., ignore_errors=False) inside the test!
    smoke_root = tmp_path / "win_rmtree_gate"
    app_root = smoke_root / "app"
    dl_root = smoke_root / "downloads"
    for sub in ("app", "appdata", "localappdata", "home", "temp", "downloads"):
        (smoke_root / sub).mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(smoke_root / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(smoke_root / "localappdata"))
    monkeypatch.setenv("USERPROFILE", str(smoke_root / "home"))
    monkeypatch.setenv("HOME", str(smoke_root / "home"))
    monkeypatch.setenv("TEMP", str(smoke_root / "temp"))
    monkeypatch.setenv("TMP", str(smoke_root / "temp"))

    _patch_app_dir_everywhere(monkeypatch, app_root)
    _install_offline_studio_mocks(monkeypatch)
    monkeypatch.setattr(window_mod, "app_dir", lambda: app_root)

    opts = Settings(out_dir=str(dl_root))
    opts.check_updates = False
    opts.health_probe = False
    opts.restore_tasks = False
    opts.save()

    win: window_mod.StudioWindow | None = window_mod.StudioWindow(opts)
    # Hydrate SQLite-backed workspaces on StudioWindow (Cinema, Music, Library, Control Center)
    win.switch_workspace("cinema")
    win.switch_workspace("music")
    win.switch_page("library")
    win.switch_page("control")
    _flush_qt(qapp, rounds=3)

    cinema_store: CinemaStore | None = CinemaStore(base_dir=app_root)
    music_store: MusicLibraryStore | None = MusicLibraryStore(db_path=app_root / "music_library.db")

    start_barrier = threading.Barrier(4)
    stop_flag = threading.Event()
    worker_errors: list[BaseException] = []
    capsule_zip = smoke_root / "capsule_smoke.zip"

    def _cinema_worker(worker_id: int) -> None:
        try:
            start_barrier.wait(timeout=5.0)
            idx = 0
            while not stop_flag.is_set() or idx < 24:
                item = CinemaItem(
                    key=f"soak_cin_{worker_id}_{idx % 12}",
                    title=f"并发压测剧集 {worker_id}-{idx}",
                    source_id="src_demo",
                    source_name="示例源",
                    vod_id=f"vod_{worker_id}_{idx}",
                    remarks="全12集",
                    routes=(
                        PlayRoute(
                            name="主线",
                            source_id="src_demo",
                            source_name="示例源",
                            episodes=(
                                PlayEpisode(
                                    name="第01集",
                                    url="https://vod.example.invalid/ep1.m3u8",
                                    index=0,
                                ),
                            ),
                        ),
                    ),
                )
                assert cinema_store is not None
                cinema_store.record_progress(
                    item,
                    route_name="主线",
                    episode_index=0,
                    episode_name="第01集",
                    episode_url="https://vod.example.invalid/ep1.m3u8",
                    position_ms=(idx + 1) * 5_000,
                    duration_ms=1_800_000,
                )
                cinema_store.toggle_watchlist(item)
                _ = cinema_store.list_watchlist()
                _ = cinema_store.count_updates()
                idx += 1
                if idx >= 40:
                    break
        except BaseException as exc:  # noqa: BLE001
            worker_errors.append(exc)

    def _music_worker(worker_id: int) -> None:
        try:
            start_barrier.wait(timeout=5.0)
            idx = 0
            tiers = ("standard", "exhigh", "lossless", "hires")
            while not stop_flag.is_set() or idx < 24:
                track = LocalMusicTrack(
                    id=f"trk_{worker_id}_{idx % 12:02d}",
                    path=str(dl_root / f"track_{worker_id}_{idx % 12:02d}.flac"),
                    title=f"并发测试曲目 {worker_id}-{idx}",
                    artist="测试乐手",
                    album="测试专辑",
                    codec="flac",
                    sample_rate=96_000,
                    bit_depth=24,
                    duration_sec=210.5,
                    lossless=True,
                    added_at=time.time(),
                )
                assert music_store is not None
                music_store.upsert_track(track)
                music_store.toggle_favorite_track(
                    {
                        "track_id": f"fav_{worker_id}_{idx % 10}",
                        "title": track.title,
                        "artist": track.artist,
                        "source": "local",
                    }
                )
                music_store.set_preferred_quality(tiers[idx % len(tiers)])
                _ = music_store.list_tracks(limit=20)
                _ = music_store.list_favorites()
                _ = music_store.stats()
                idx += 1
                if idx >= 40:
                    break
        except BaseException as exc:  # noqa: BLE001
            worker_errors.append(exc)

    def _backup_reader_worker() -> None:
        try:
            start_barrier.wait(timeout=5.0)
            for round_idx in range(6):
                target = smoke_root / f"capsule_{round_idx}.zip"
                bundle = export_migration_capsule(target, base_dir=app_root)
                assert bundle.get("app") == "COZONE"
                assert target.is_file()
            shutil.copyfile(smoke_root / "capsule_5.zip", capsule_zip)
        except BaseException as exc:  # noqa: BLE001
            worker_errors.append(exc)

    threads = [
        threading.Thread(target=_cinema_worker, args=(1,), daemon=True, name="soak-cinema-db"),
        threading.Thread(target=_music_worker, args=(1,), daemon=True, name="soak-music-db"),
        threading.Thread(target=_backup_reader_worker, daemon=True, name="soak-backup-zip"),
    ]
    for th in threads:
        th.start()

    # Release barrier so all 3 store/backup threads hammer SQLite concurrently while StudioWindow shuts down!
    start_barrier.wait(timeout=5.0)
    for _ in range(6):
        qapp.processEvents()
        time.sleep(0.01)

    assert win is not None
    win.shutdown()
    win.close()
    win.deleteLater()
    win = None
    _flush_qt(qapp, rounds=5)

    stop_flag.set()
    for th in threads:
        th.join(timeout=5.0)
        assert not th.is_alive(), f"Store worker thread {th.name} hung"

    assert worker_errors == [], f"Concurrent store/backup worker errors: {worker_errors!r}"
    assert capsule_zip.is_file()

    # Deterministically close explicit store instances, flush Qt & GC, then verify Windows rmtree succeeds!
    assert cinema_store is not None and music_store is not None
    assert len(music_store.list_tracks(limit=50)) > 0
    cinema_store.close()
    music_store.close()
    cinema_store = None
    music_store = None

    _flush_qt(qapp, rounds=4)
    gc.collect()

    # Critical Windows file-handle assertion: zero PermissionError on immediate directory tree removal!
    shutil.rmtree(smoke_root, ignore_errors=False)
    assert not smoke_root.exists()


def test_gate4_zero_webengine_imports_in_main_pytest_process() -> None:
    """Guarantee zero PySide6.QtWebEngine* modules were imported in the main pytest process."""
    leaked = [name for name in sys.modules if name.startswith("PySide6.QtWebEngine")]
    assert leaked == [], f"Forbidden WebEngine imports in main pytest process: {leaked}"
