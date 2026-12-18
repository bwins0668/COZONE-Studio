"""COZONE v0.99.0 Wave-2 comprehensive offline gate suite:
- Gate 1: 20x slow/hung HLS stream exit stress gate (<80ms stop/close, HLS cascade, port==0, fresh _prefetch_pool)
- Gate 2: Titlebar privacy, storage-clean CinemaItem.key, 48-item queue & single-row 720x480 transport gate
- Gate 3: Full-app 4-theme (obsidian/midnight/alabaster/paper) live pixel contrast, anti-slop & zero-timer gate

Strictly 100% offline: uses loopback 127.0.0.1 HTTP servers only, isolates all filesystem/env state
under tmp_path, runs under QT_QPA_PLATFORM=offscreen, and never imports PySide6.QtWebEngine*.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QTimer, Signal
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QWidget,
)

from cozone.core.cinema_models import CinemaItem
from cozone.core.cinema_proxy import LocalCinemaProxy
from cozone.core.javdb_models import JavdbStreamCandidate
from cozone.core.settings import Settings
from cozone.core.vhub_models import VhubStreamCandidate, VhubStreamResult, VhubVideoItem
from cozone.gui.studio import player_tools
from cozone.gui.studio.db_portal import DbPortalOverlay
from cozone.gui.studio.javdb_player_host import JavdbPlayerHost
from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow
from cozone.gui.studio.page_cinema import CinemaHubPage
from cozone.gui.studio.page_live import LiveHubPage
from cozone.gui.studio.page_music import MusicHubPage
from cozone.gui.studio.theme import DARK_THEMES, TOKENS, hi_res_badge_spec, resolve_studio_theme, studio_theme
from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge
from cozone.gui.studio.vhub_section import VhubSection
from cozone.gui.studio.widgets import StudioCard


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _wait_until(app: QApplication, predicate, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from cozone.core import db_credentials, settings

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
    monkeypatch.setattr(
        db_credentials,
        "default_credentials_path",
        lambda: app_root / "db-module" / "c.bin",
    )
    for mod_name in (
        "cozone.gui.studio.cinema_player",
        "cozone.gui.studio.javdb_player_host",
        "cozone.gui.studio.javdb_player_window",
        "cozone.gui.studio.page_cinema",
        "cozone.gui.studio.page_live",
        "cozone.gui.studio.page_music",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)
    return app_root


class _FakeMp(QObject):
    """Lightweight offline QMediaPlayer stub avoiding headless audio/video codec hangs."""

    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos = 0
        self.dur = 3_600_000
        self.paused = False
        self.last_source = ""
        self.playback_rate = 1.0

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:  # noqa: N802
        self.pos = max(0, int(ms))

    def duration(self) -> int:
        return self.dur

    def pause(self) -> None:
        self.paused = True

    def play(self) -> None:
        self.paused = False

    def stop(self) -> None:
        self.pos = 0

    def setSource(self, qurl) -> None:  # noqa: N802
        self.last_source = qurl.toString() if hasattr(qurl, "toString") else str(qurl or "")

    def setPlaybackRate(self, rate: float) -> None:  # noqa: N802
        self.playback_rate = float(rate)

    def hasVideo(self) -> bool:  # noqa: N802
        return True

    def videoSink(self):  # noqa: N802
        return None


def _rel_luminance(col: QColor) -> float:
    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(col.redF()) + 0.7152 * _lin(col.greenF()) + 0.0722 * _lin(col.blueF())


def _wcag_contrast(fg_hex: str, bg_hex: str) -> float:
    l1 = _rel_luminance(QColor(fg_hex))
    l2 = _rel_luminance(QColor(bg_hex))
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _count_cyan_pixels(img: QImage) -> int:
    """Count any #22d3ee / strong-cyan pixels in a rendered QImage."""
    if img.isNull() or img.width() <= 0 or img.height() <= 0:
        return 0
    argb = img.convertToFormat(QImage.Format_ARGB32)
    width = argb.width()
    height = argb.height()
    bpl = argb.bytesPerLine()
    buf = argb.constBits()
    cyan_hits = 0
    # ARGB32 on little-endian Windows is laid out as [B, G, R, A] per 4-byte pixel.
    for y in range(0, height, 2):
        row_off = y * bpl
        row_bytes = bytes(buf[row_off : row_off + width * 4])
        for off in range(0, width * 4, 8):
            b = row_bytes[off]
            g = row_bytes[off + 1]
            r = row_bytes[off + 2]
            a = row_bytes[off + 3]
            if a <= 30:
                continue
            # Catch exact/near #22d3ee (34, 211, 238) and any saturated cyan band.
            if (abs(r - 34) <= 24 and abs(g - 211) <= 24 and abs(b - 238) <= 24) or (
                b >= 170 and g >= 150 and (b - r) >= 90 and (g - r) >= 70
            ):
                cyan_hits += 1
    return cyan_hits


def _rendered_luminance_counts(widget: QWidget) -> tuple[int, int, float, float]:
    """Return (bright_px, dark_px, min_lum, max_lum) inside widget's interior."""
    img = widget.grab().toImage().convertToFormat(QImage.Format_ARGB32)
    w, h = img.width(), img.height()
    assert w >= 8 and h >= 8
    bright = 0
    dark = 0
    min_lum = 1.0
    max_lum = 0.0
    for y in range(2, h - 2):
        for x in range(2, w - 2):
            c = img.pixelColor(x, y)
            if c.alpha() < 200:
                continue
            lum = _rel_luminance(c)
            if lum < min_lum:
                min_lum = lum
            if lum > max_lum:
                max_lum = lum
            if lum >= 0.65:
                bright += 1
            elif lum <= 0.12:
                dark += 1
    return bright, dark, min_lum, max_lum


def _icon_mean_luminance(btn: QPushButton, size: int = 16) -> float:
    icon = btn.icon()
    assert not icon.isNull()
    img = icon.pixmap(size, size).toImage().convertToFormat(QImage.Format_ARGB32)
    lums = [
        _rel_luminance(img.pixelColor(x, y))
        for y in range(img.height())
        for x in range(img.width())
        if img.pixelColor(x, y).alpha() >= 120
    ]
    assert lums, f"Icon for {btn.objectName() or btn.text()!r} rendered zero opaque pixels"
    return sum(lums) / len(lums)


def _active_timers(root: QWidget) -> list[tuple[str, int, bool]]:
    out: list[tuple[str, int, bool]] = []
    for tmr in root.findChildren(QTimer):
        if tmr.isActive():
            owner = tmr.parent().__class__.__name__ if tmr.parent() is not None else "None"
            out.append((owner, int(tmr.interval()), bool(tmr.isSingleShot())))
    return out


# ==============================================================================
# Gate 1 — 20x Slow/Hung HLS Stream Exit Stress Gate
# ==============================================================================


def _start_hung_hls_server(
    cycles: int,
) -> tuple[
    ThreadingHTTPServer,
    threading.Thread,
    int,
    dict[int, threading.Event],
    dict[int, threading.Event],
    dict[int, threading.Event],
    threading.Event,
]:
    """Start local 127.0.0.1 HLS server serving master->variant->mid-body-hung .ts + pre-header-hung endpoint."""
    seg_entered = {i: threading.Event() for i in range(cycles)}
    preheader_entered = {i: threading.Event() for i in range(cycles)}
    cycle_release = {i: threading.Event() for i in range(cycles)}
    stop_all = threading.Event()

    class _HungHlsHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _fmt, *_args) -> None:
            return

        def _parse_cycle(self) -> tuple[int | None, str]:
            parts = self.path.split("?", 1)[0].strip("/").split("/")
            if len(parts) >= 3 and parts[0] == "c":
                try:
                    return int(parts[1]), "/".join(parts[2:])
                except ValueError:
                    return None, ""
            return None, ""

        def do_GET(self) -> None:  # noqa: N802
            cyc, rel = self._parse_cycle()
            if cyc is None or cyc not in cycle_release:
                self.send_error(404)
                return

            if rel == "master.m3u8":
                body = (
                    b"#EXTM3U\n"
                    b"#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1280x720\n"
                    b"variants/720p.m3u8\n"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return

            if rel == "variants/720p.m3u8":
                body = (
                    b"#EXTM3U\n"
                    b"#EXT-X-VERSION:3\n"
                    b"#EXT-X-TARGETDURATION:6\n"
                    b"#EXTINF:6.0,\n"
                    b"seg000.ts\n"
                    b"#EXTINF:6.0,\n"
                    b"seg001.ts\n"
                    b"#EXT-X-ENDLIST\n"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return

            if rel == "variants/seg000.ts":
                # Deliberately send headers + first chunk, then hang mid-body (BufferedReader.read block).
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Content-Length", "10485760")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write((b"\x47" + b"S" * 187) * 400)
                    self.wfile.flush()
                except OSError:
                    return
                seg_entered[cyc].set()
                ev = cycle_release[cyc]
                deadline = time.monotonic() + 10.0
                while not ev.is_set() and not stop_all.is_set() and time.monotonic() < deadline:
                    ev.wait(timeout=0.05)
                return

            if rel == "preheader_stall.ts":
                # Deliberately hang 10s BEFORE sending HTTP status line.
                preheader_entered[cyc].set()
                ev = cycle_release[cyc]
                deadline = time.monotonic() + 10.0
                while not ev.is_set() and not stop_all.is_set() and time.monotonic() < deadline:
                    ev.wait(timeout=0.05)
                if not stop_all.is_set() and not ev.is_set():
                    try:
                        self.send_response(200)
                        self.send_header("Content-Length", "0")
                        self.send_header("Connection", "close")
                        self.end_headers()
                    except OSError:
                        pass
                return

            self.send_error(404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _HungHlsHandler)
    server.daemon_threads = True
    port = int(server.server_address[1])
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
        name="gate1-hung-hls-srv",
    )
    thread.start()
    return server, thread, port, seg_entered, preheader_entered, cycle_release, stop_all


def test_gate1_20x_slow_hung_hls_exit_stress_under_80ms(qapp: QApplication) -> None:
    """20 consecutive rapid cycles of hung mid-body .ts + pre-header stall must stop/close in <80ms."""
    total_cycles = 20
    server, srv_thread, srv_port, seg_entered, preheader_entered, cycle_release, stop_all = (
        _start_hung_hls_server(total_cycles + 1)
    )

    win = JavdbPlayerWindow(lambda: None)
    fake_mp = _FakeMp(parent=win.player)
    win.player._mp = fake_mp
    # Keep prewarm deterministic so our explicit seg000.ts fetch is guaranteed to hit upstream mid-body stall.
    win.host.player._proxy._prewarm_head_segments = lambda _reg: None  # type: ignore[method-assign]

    timings_ms: list[float] = []
    seen_ports: list[int] = []
    seen_pools: list[int] = []

    try:
        for cycle in range(total_cycles):
            master_url = f"http://127.0.0.1:{srv_port}/c/{cycle}/master.m3u8"
            preheader_up_url = f"http://127.0.0.1:{srv_port}/c/{cycle}/preheader_stall.ts"
            item = CinemaItem(
                key=f"gate1:cyc-{cycle:02d}",
                title=f"GATE-{cycle:03d} 压测条目",
                source_id="javdb",
                source_name="JavDB",
                vod_id=f"GATE-{cycle:03d}",
                remarks=f"GATE-{cycle:03d}",
            )
            cand = JavdbStreamCandidate(
                url=master_url,
                label="主线路",
                kind="full",
                mime="application/vnd.apple.mpegurl",
                quality="1080p",
            )

            assert win.play(item, [cand], headers_for=lambda _u: {}) is True
            qapp.processEvents()

            proxy = win.host.player._proxy
            assert proxy.port > 0, f"cycle {cycle}: proxy did not bind a live port"
            assert proxy.running is True
            seen_ports.append(proxy.port)

            # Verify fresh live _prefetch_pool on every cycle (no RuntimeError after prior stop()).
            pool_id = id(proxy._prefetch_pool)
            if seen_pools:
                assert pool_id != seen_pools[-1], f"cycle {cycle}: _prefetch_pool was not recreated after stop()"
            seen_pools.append(pool_id)
            assert proxy._prefetch_pool.submit(lambda v=cycle: v * 7 + 3).result(timeout=2.0) == cycle * 7 + 3

            root_proxy_url = win.host.player._cur_proxy_url
            assert root_proxy_url.startswith(f"http://127.0.0.1:{proxy.port}/")
            root_tok = proxy._extract_token(root_proxy_url)
            root_reg = proxy._get_stream(root_tok)
            assert root_reg is not None

            # Fetch master.m3u8 -> child variant.m3u8 -> child /seg/<child_tok>/seg000.ts via REAL proxy.
            with urllib.request.urlopen(root_proxy_url, timeout=5.0) as resp:
                master_body = resp.read().decode("utf-8")
            variant_urls = [
                ln.strip() for ln in master_body.splitlines() if ln.strip().startswith("http://127.0.0.1:")
            ]
            assert len(variant_urls) == 1
            variant_url = variant_urls[0]
            child_tok = proxy._extract_token(variant_url)
            assert child_tok and child_tok != root_tok
            child_reg = proxy._get_stream(child_tok)
            assert child_reg is not None
            assert child_reg.root_token == root_tok
            assert child_reg.cancelled is False

            with urllib.request.urlopen(variant_url, timeout=5.0) as resp:
                variant_body = resp.read().decode("utf-8")
            seg_urls = [
                ln.strip() for ln in variant_body.splitlines() if ln.strip().startswith("http://127.0.0.1:")
            ]
            assert len(seg_urls) == 2
            seg0_url = seg_urls[0]
            assert f"/seg/{child_tok}/" in seg0_url

            preheader_proxy_url = proxy.register_stream(
                preheader_up_url,
                clear_seg_cache=False,
                public_only=False,
            )

            seg_got_chunk = threading.Event()
            seg_done = threading.Event()
            preheader_done = threading.Event()

            def _read_midbody_seg(url: str = seg0_url) -> None:
                try:
                    with urllib.request.urlopen(url, timeout=10.0) as r:
                        if r.read(188):
                            seg_got_chunk.set()
                        r.read()
                except BaseException:  # noqa: BLE001
                    pass
                finally:
                    seg_done.set()

            def _read_preheader(url: str = preheader_proxy_url) -> None:
                try:
                    with urllib.request.urlopen(url, timeout=10.0) as r:
                        r.read()
                except BaseException:  # noqa: BLE001
                    pass
                finally:
                    preheader_done.set()

            t_seg = threading.Thread(target=_read_midbody_seg, daemon=True)
            t_pre = threading.Thread(target=_read_preheader, daemon=True)
            t_seg.start()
            t_pre.start()

            assert seg_entered[cycle].wait(timeout=3.0), f"cycle {cycle}: mid-body seg never reached upstream"
            assert seg_got_chunk.wait(timeout=3.0), f"cycle {cycle}: client never received initial TS chunk"
            assert preheader_entered[cycle].wait(timeout=3.0), f"cycle {cycle}: pre-header stall never reached upstream"
            assert not seg_done.is_set(), f"cycle {cycle}: mid-body client exited prematurely"
            assert not preheader_done.is_set(), f"cycle {cycle}: pre-header client exited prematurely"

            # Alternate direct host.stop_playback() and full JavdbPlayerWindow.close() across the 20 cycles.
            t0 = time.monotonic()
            if cycle % 2 == 0:
                win.host.stop_playback()
            else:
                win.close()
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            timings_ms.append(elapsed_ms)

            assert elapsed_ms < 80.0, (
                f"cycle {cycle} ({'stop_playback' if cycle % 2 == 0 else 'win.close'}) "
                f"blocked for {elapsed_ms:.1f}ms (budget <80ms)"
            )
            assert proxy.port == 0, f"cycle {cycle}: proxy.port={proxy.port} (expected 0 immediately on stop)"
            assert proxy.running is False
            assert root_reg.cancelled is True, f"cycle {cycle}: root manifest token not cancelled"
            assert child_reg.cancelled is True, f"cycle {cycle}: child variant token not cascade-cancelled"

            # Both 10s hung loopback sockets must unblock immediately without waiting for upstream timeout.
            assert seg_done.wait(timeout=1.5), f"cycle {cycle}: mid-body .ts client stayed hung after stop"
            assert preheader_done.wait(timeout=1.5), f"cycle {cycle}: pre-header client stayed hung after stop"

            # Release upstream handler threads cleanly after assertions so server threads never pile up.
            cycle_release[cycle].set()
            t_seg.join(timeout=1.0)
            t_pre.join(timeout=1.0)
            qapp.processEvents()

        # Final restart verification after the 20th stop/close: fresh port + live working _prefetch_pool.
        final_port = win.host.player._proxy.start()
        assert final_port > 0
        assert win.host.player._proxy._prefetch_pool.submit(lambda: "pool-ok").result(timeout=2.0) == "pool-ok"
        assert len(timings_ms) == total_cycles
        assert max(timings_ms) < 80.0
    finally:
        stop_all.set()
        for ev in cycle_release.values():
            ev.set()
        win.shutdown()
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=2.0)
        _flush_qt(qapp)


def test_gate1_root_manifest_cancel_cascades_to_variant_and_seg_tokens_with_http_410() -> None:
    """cancel_stream(root_m3u8) cascades immediately to child variant .m3u8 and active /seg/ sockets."""
    server, srv_thread, srv_port, seg_entered, _pre_entered, cycle_release, stop_all = _start_hung_hls_server(1)
    proxy = LocalCinemaProxy()
    try:
        proxy._prewarm_head_segments = lambda _reg: None  # type: ignore[method-assign]
        root_url = proxy.register_stream(f"http://127.0.0.1:{srv_port}/c/0/master.m3u8", public_only=False)
        root_tok = proxy._extract_token(root_url)

        with urllib.request.urlopen(root_url, timeout=5.0) as resp:
            master_text = resp.read().decode("utf-8")
        variant_url = [
            ln.strip() for ln in master_text.splitlines() if ln.strip().startswith("http://127.0.0.1:")
        ][0]
        child_tok = proxy._extract_token(variant_url)
        child_reg = proxy._get_stream(child_tok)
        assert child_reg is not None and child_reg.root_token == root_tok

        with urllib.request.urlopen(variant_url, timeout=5.0) as resp:
            variant_text = resp.read().decode("utf-8")
        seg_urls = [
            ln.strip() for ln in variant_text.splitlines() if ln.strip().startswith("http://127.0.0.1:")
        ]
        assert len(seg_urls) == 2
        seg0_url, seg1_url = seg_urls
        assert f"/seg/{child_tok}/" in seg0_url

        seg_got_chunk = threading.Event()
        seg_done = threading.Event()

        def _read_seg0() -> None:
            try:
                with urllib.request.urlopen(seg0_url, timeout=10.0) as resp:
                    if resp.read(188):
                        seg_got_chunk.set()
                    resp.read()
            except BaseException:  # noqa: BLE001
                pass
            finally:
                seg_done.set()

        t_seg = threading.Thread(target=_read_seg0, daemon=True)
        t_seg.start()
        assert seg_entered[0].wait(timeout=3.0)
        assert seg_got_chunk.wait(timeout=3.0)
        assert not seg_done.is_set()

        t0 = time.monotonic()
        proxy.cancel_stream(root_url)
        cancel_ms = (time.monotonic() - t0) * 1000.0
        assert cancel_ms < 80.0, f"cancel_stream(root_url) blocked for {cancel_ms:.1f}ms"
        assert seg_done.wait(timeout=1.5), "active /seg/<child>/ fetch did not unblock after root cancel"
        t_seg.join(timeout=1.0)

        root_reg = proxy._get_stream(root_tok)
        assert root_reg is not None and root_reg.cancelled is True
        assert child_reg.cancelled is True

        for follow_url in (variant_url, seg1_url):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(follow_url, timeout=3.0)
            assert exc_info.value.code == 410
    finally:
        stop_all.set()
        cycle_release[0].set()
        proxy.stop()
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=2.0)


# ==============================================================================
# Gate 2 — Titlebar Privacy, Storage Key & 48-Item Queue / Single-Row Transport
# ==============================================================================


def test_gate2_vhub_titlebar_privacy_storage_key_48_item_queue_and_single_row_transport(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-code vhub playback masks OS titlebar, keeps storage-clean keys, renders 48 unclipped rows & 1-row toolbar."""
    play_calls: list[tuple[CinemaItem, str]] = []
    stop_calls: list[bool] = []

    def _mock_play_candidate(
        host_self: JavdbPlayerHost,
        item: CinemaItem,
        candidate=None,
        episode=None,
        *,
        route=None,
        headers=None,
        is_preview: bool = False,
        resume_ms: int = 0,
    ) -> bool:
        if host_self.player._mp is None:
            host_self.player._mp = _FakeMp(parent=host_self.player)
        host_self.player._cur_item = item
        host_self.player._dur_ms = host_self.player._mp.dur
        host_self.player._mp.pos = max(0, int(resume_ms or 0))
        host_self._started = True
        url = getattr(candidate, "url", "") if candidate is not None else ""
        play_calls.append((item, str(url)))
        return True

    def _mock_stop_playback(host_self: JavdbPlayerHost) -> None:
        host_self._started = False
        stop_calls.append(True)

    monkeypatch.setattr(JavdbPlayerHost, "play_candidate", _mock_play_candidate)
    monkeypatch.setattr(JavdbPlayerHost, "stop_playback", _mock_stop_playback)

    non_code_item = VhubVideoItem(
        site_key="xvideos",
        video_id="vid_8899",
        code="",
        title="Fail: explicit long adult title that must never leak to OS titlebar",
        url="https://www.xvideos.com/video.vid_8899/explicit-sample",
        cover_url="",
    )
    queue_48: list[VhubVideoItem] = [non_code_item]
    for i in range(1, 48):
        queue_48.append(
            VhubVideoItem(
                site_key="xvideos" if i % 2 == 0 else "missav",
                video_id=f"vid_queue_{i:03d}",
                code="",
                title=(
                    f"超长无番号聚合测试标题_{i:02d}_验证48项队列绝不裁切移除图标与行按钮"
                    if i % 2 == 0
                    else f"Long-NonCode-Vhub-Queue-Item-{i:02d}-Testing-Viewport-Elide-Behavior"
                ),
                url=f"https://vod.example.invalid/watch/{i:03d}",
                cover_url="",
            )
        )
    assert len(queue_48) == 48

    stream_non_code = VhubStreamResult(
        url="https://cdn.example.invalid/xvideos/vid_8899/master.m3u8",
        is_hls=True,
        candidates=(
            VhubStreamCandidate(
                url="https://cdn.example.invalid/xvideos/vid_8899/1080p.m3u8",
                label="线路 1",
                quality="1080p",
                is_hls=True,
            ),
            VhubStreamCandidate(
                url="https://cdn.example.invalid/xvideos/vid_8899/720p.m3u8",
                label="线路 2",
                quality="720p",
                is_hls=True,
            ),
        ),
    )

    bridge = VhubPlayerBridge(None)
    try:
        assert bridge.play_stream(non_code_item, stream_non_code, queue=queue_48) is True
        win = bridge.player_window
        assert win is not None
        qapp.processEvents()

        # 1. Zero raw title leak on OS titlebar.
        assert win.windowTitle() == "播放窗口"
        assert "Fail:" not in win.windowTitle()
        assert "adult" not in win.windowTitle().lower()

        # 2. Storage-clean CinemaItem.key accepted by player_tools._clean_key, win.resume & win.bookmarks.
        ci = win._item
        assert ci is not None
        cleaned = player_tools._clean_key(ci.key)
        assert cleaned != "" and cleaned == ci.key

        win.resume.put(ci.key, 125_000, 1_800_000)
        assert win.resume.get(ci.key) == 125_000

        assert win.bookmarks.add(ci.key, 45_000) is True
        assert win.bookmarks.list(ci.key) == [45_000]
        win.player._mp.pos = 92_000
        assert win.add_bookmark() is True
        assert win.bookmarks.list(ci.key) == [45_000, 92_000]

        # 3. All 48 queue rows render cleanly inside win.panel without clipping.
        win.resize(1120, 680)
        win.show()
        assert _wait_until(
            qapp,
            lambda: len(win.panel.findChildren(QPushButton, "dbPlayerQueueItem")) == 48,
            timeout_s=4.0,
        )
        qapp.processEvents()
        assert win.panel_shown is True

        vp = win.panel.viewport()
        vp_w = vp.width()
        assert vp_w >= 200

        queue_btns = win.panel.findChildren(QPushButton, "dbPlayerQueueItem")
        remove_btns = win.panel.findChildren(QPushButton, "dbPlayerQueueRemove")
        assert len(queue_btns) == 48
        assert len(remove_btns) == 47

        for btn in queue_btns:
            assert btn.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored
            top_left = btn.mapTo(vp, QPoint(0, 0))
            assert 0 <= top_left.x()
            assert top_left.x() + btn.width() <= vp_w, (
                f"Queue row overflowed panel viewport: {top_left.x() + btn.width()} > {vp_w}"
            )

        for rem in remove_btns:
            assert (rem.size().width(), rem.size().height()) == (26, 26)
            assert rem.text() == ""
            assert not rem.icon().isNull()
            top_left = rem.mapTo(vp, QPoint(0, 0))
            assert 0 <= top_left.x()
            assert top_left.x() + rem.width() <= vp_w, (
                f"Remove button clipped outside viewport: {top_left.x() + rem.width()} > {vp_w}"
            )
            sibling = rem.parentWidget().findChild(QPushButton, "dbPlayerQueueItem")
            assert sibling is not None
            assert sibling.geometry().right() < rem.geometry().left()

        # 4. At 720x480, all 10 standard visible buttons in win.tool_row sit on 1 single row inside rect().
        win.resize(720, 480)
        qapp.processEvents()
        visible_tool_btns = [b for b in win.tool_row.findChildren(QPushButton) if not b.isHidden()]
        assert len(visible_tool_btns) == 10
        ys = [b.geometry().y() for b in visible_tool_btns]
        assert max(ys) - min(ys) <= 4, f"tool_row wrapped at 720x480: ys={ys}"
        for btn in visible_tool_btns:
            assert win.tool_row.rect().contains(btn.geometry()), (
                f"{btn.objectName()} clipped outside tool_row.rect(): {btn.geometry()} vs {win.tool_row.rect()}"
            )

        # 5. Playing an AV-code item shows the clean code on OS titlebar.
        coded_item = VhubVideoItem(
            site_key="missav",
            video_id="dm278/hmn-916",
            code="HMN-916",
            title="HMN-916 Explicit Long Title That Must Not Leak",
            url="https://missav.ws/dm278/hmn-916",
            cover_url="",
        )
        stream_coded = VhubStreamResult(
            url="https://cdn.example.invalid/missav/hmn-916/master.m3u8",
            is_hls=True,
        )
        assert bridge.play_stream(coded_item, stream_coded) is True
        qapp.processEvents()
        assert win.windowTitle() == "HMN-916"
        assert len(play_calls) >= 2
    finally:
        bridge.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# Gate 3 — Full-App 4-Theme Pixel Contrast, Anti-Slop & Zero-Timer Gate
# ==============================================================================


def test_gate3_full_app_four_theme_pixel_contrast_anti_slop_and_timers(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Live 4-theme switch across core pages/overlays: pixel contrast, hi-res badge, primary pill, zero cyan/shadow/timers."""
    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct

    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    studio_theme.apply("obsidian", app=qapp, accent="cobalt", density="comfortable", scale=100)

    music = MusicHubPage(host)
    cinema = CinemaHubPage(host)
    live = LiveHubPage(host, auto_probe=False)
    vhub = VhubSection()
    static_card = StudioCard()
    interactive_card = StudioCard(interactive=True)
    portal_host = QWidget()
    portal_host.resize(1000, 680)
    portal = DbPortalOverlay(portal_host)
    player_win = JavdbPlayerWindow(lambda: None)

    # Host widget for [tier="primary"][pill="true"] cascade verification.
    pill_host = QWidget()
    pill_host.setObjectName("ogStudioRoot")
    pill_lay = QHBoxLayout(pill_host)
    pri_pill_btn = QPushButton("应用", pill_host)
    pri_pill_btn.setProperty("tier", "primary")
    pri_pill_btn.setProperty("pill", True)
    pri_pill_btn.setFixedSize(88, 30)
    pri_pill_tbtn = QToolButton(pill_host)
    pri_pill_tbtn.setText("工具")
    pri_pill_tbtn.setProperty("tier", "primary")
    pri_pill_tbtn.setProperty("pill", True)
    pri_pill_tbtn.setFixedSize(88, 30)
    pill_lay.addWidget(pri_pill_btn)
    pill_lay.addWidget(pri_pill_tbtn)
    shut_done: set[int] = set()

    try:
        # 1. StudioCard default (interactive=False) has zero console hover effect attached.
        assert static_card._console_hover is None
        assert interactive_card._console_hover is not None

        # Populate MusicHubPage track_table & show tracklist subview so play_all_btn & track_table paint offscreen.
        music.track_table.setRowCount(2)
        music._set_table_row(0, "Nocturne in E-Flat", "Chopin", "Nocturnes", "FLAC · 96kHz/24bit", "04:32")
        music._set_table_row(1, "Clair de Lune", "Debussy", "Suite bergamasque", "DSD64", "05:08")
        music.discover_stack.setCurrentIndex(1)
        music.pos_slider.setValue(450)
        music.bar_lyric_lbl.setText("月光洒落在安静的钢琴键上")

        rendered_widgets: list[tuple[str, QWidget]] = [
            ("MusicHubPage", music),
            ("CinemaHubPage", cinema),
            ("LiveHubPage", live),
            ("StudioCard", static_card),
            ("VhubSection", vhub),
            ("DbPortalOverlay", portal),
            ("JavdbPlayerWindow", player_win),
        ]
        for _name, widget in rendered_widgets:
            widget.resize(1000, 680)
            widget.show()
        pill_host.show()
        qapp.processEvents()

        # 2. Live runtime theme switching sequence: 2 canonical themes + legacy aliases normalizing cleanly.
        sequence = ("obsidian", "alabaster", "paper", "midnight", "obsidian")
        hi_res_fg_by_theme: dict[str, str] = {}

        for theme_name in sequence:
            studio_theme.apply(theme_name, app=qapp, accent="cobalt", density="comfortable", scale=100)
            qapp.processEvents()
            resolved_theme = resolve_studio_theme(theme_name)
            assert studio_theme.name == resolved_theme
            is_dark = resolved_theme in DARK_THEMES
            expected_pri_bg = "#ffffff" if is_dark else studio_theme.token("accent").lower()
            expected_text = studio_theme.token("text").lower()
            expected_accent = studio_theme.token("accent").lower()

            # 2a. Music play_all_btn & play_btn pixel contrast (no black-on-black in alabaster/paper!).
            for btn_label, btn in (("play_all_btn", music.play_all_btn), ("play_btn", music.play_btn)):
                bright_px, dark_px, _min_l, _max_l = _rendered_luminance_counts(btn)
                icon_lum = _icon_mean_luminance(btn, size=14 if btn_label == "play_all_btn" else 18)
                if not is_dark:
                    assert dark_px > bright_px, f"{theme_name}/{btn_label}: expected dark #09090b button fill"
                    assert bright_px >= 20, f"{theme_name}/{btn_label}: icon/text invisible on dark fill"
                    assert icon_lum >= 0.80, f"{theme_name}/{btn_label}: icon too dark ({icon_lum:.2f}) on #09090b"
                else:
                    assert bright_px > dark_px, f"{theme_name}/{btn_label}: expected bright #ffffff button fill"
                    assert dark_px >= 20, f"{theme_name}/{btn_label}: icon/text invisible on bright fill"
                    assert icon_lum <= 0.20, f"{theme_name}/{btn_label}: icon too bright ({icon_lum:.2f}) on #ffffff"

            # 2b. track_table / bar_lyric_lbl / pos_slider switch off #F4F4F6 light-on-light values in light themes.
            row0_title_fg = music.track_table.item(0, 1).foreground().color()
            assert row0_title_fg.name().lower() == expected_text
            lyric_qss = music.bar_lyric_lbl.styleSheet().lower()
            slider_qss = music.pos_slider.styleSheet().lower()
            assert expected_text in lyric_qss
            assert expected_accent in slider_qss
            if not is_dark:
                for col_idx in range(music.track_table.columnCount()):
                    cell_item = music.track_table.item(0, col_idx)
                    assert cell_item is not None
                    cell_hex = cell_item.foreground().color().name().lower()
                    assert cell_hex not in ("#f4f4f6", "#f5f5f7")
                    assert _rel_luminance(cell_item.foreground().color()) < 0.35
                assert _rel_luminance(row0_title_fg) < 0.15
                assert "#f4f4f6" not in lyric_qss and "#f5f5f7" not in lyric_qss
                assert "#f4f4f6" not in slider_qss and "#f5f5f7" not in slider_qss
                # Verify rendered lyric label actually paints dark text pixels (not light-on-light).
                _lb, ld, _lmin, _lmax = _rendered_luminance_counts(music.bar_lyric_lbl)
                assert ld >= 12, f"{theme_name}: bar_lyric_lbl painted no dark text pixels"
                # Hero banner paints an obsidian #08080b backdrop, so eyebrow text must stay bright in light themes.
                assert "#f4f4f6" in cinema.hero_banner.eyebrow_lbl.styleSheet().lower()

            # 2c. hi_res_badge_spec("FLAC | 96kHz/24bit") foreground contrasts cleanly on active theme surface.
            spec = hi_res_badge_spec("FLAC | 96kHz/24bit")
            assert spec is not None and spec[0] == "Hi-Res"
            fg_hex = spec[1]
            hi_res_fg_by_theme[resolved_theme] = fg_hex
            surface_hex = TOKENS[resolved_theme]["card"]
            ratio = _wcag_contrast(fg_hex, surface_hex)
            assert ratio >= 4.5, (
                f"hi_res_badge_spec contrast too low in {theme_name!r} (resolved={resolved_theme!r}): "
                f"{fg_hex} on {surface_hex} ({ratio:.2f}:1)"
            )

            # 2d. [tier="primary"][pill="true"] preserves solid pri_bg (not wiped transparent).
            for pw in (pri_pill_btn, pri_pill_tbtn):
                pimg = pw.grab().toImage()
                assert pimg.pixelColor(10, 15).name().lower() == expected_pri_bg, (
                    f"{theme_name}: [tier='primary'][pill='true'] bg was {pimg.pixelColor(10, 15).name()}, "
                    f"expected {expected_pri_bg}"
                )

            # 2e. Zero QGraphicsDropShadowEffect and zero cyan (#22d3ee) pixels across all widget trees.
            for name, widget in rendered_widgets:
                assert widget.findChildren(QGraphicsDropShadowEffect) == [], (
                    f"{theme_name}/{name}: forbidden QGraphicsDropShadowEffect detected"
                )
                frame = widget.grab().toImage()
                assert not frame.isNull()
                cyan_px = _count_cyan_pixels(frame)
                assert cyan_px == 0, f"{theme_name}/{name}: detected {cyan_px} forbidden cyan (#22d3ee) pixels"

        assert hi_res_fg_by_theme["obsidian"].lower() != hi_res_fg_by_theme["alabaster"].lower()

        # 3. Zero stray ticking timers after on_leave() / hide() / close() / shutdown().
        # Start active timers first to prove hide()/on_leave() genuinely stops them.
        music.set_section("music_player")
        qapp.processEvents()
        music.visualizer.set_playing(True)
        qapp.processEvents()
        assert music.visualizer.is_timer_running() is True

        live._bg_health_timer.start()
        live._epg_refresh_timer.start()
        vhub._scroll_cover_timer.start(1000)
        vhub._hover_preresolve_timer.start(1000)
        vhub.skeleton.show()
        qapp.processEvents()

        # Trigger on_leave / hide / close and assert zero stray ticking timers remain.
        vhub.on_leave()
        for widget in (music, cinema, live, vhub, portal):
            widget.hide()
        player_win.close()
        qapp.processEvents()

        for name, widget in (
            ("MusicHubPage", music),
            ("CinemaHubPage", cinema),
            ("LiveHubPage", live),
            ("VhubSection", vhub),
            ("DbPortalOverlay", portal),
            ("JavdbPlayerWindow", player_win),
        ):
            stray = _active_timers(widget)
            assert stray == [], f"{name} leaked ticking timers after on_leave()/hide()/close(): {stray}"

        # Trigger shutdown() across all pages/overlays and confirm zero active timers remain.
        for widget in (music, cinema, live, vhub, portal, player_win):
            widget.shutdown()
            shut_done.add(id(widget))
        qapp.processEvents()
        for name, widget in (
            ("MusicHubPage", music),
            ("CinemaHubPage", cinema),
            ("LiveHubPage", live),
            ("VhubSection", vhub),
            ("DbPortalOverlay", portal),
            ("JavdbPlayerWindow", player_win),
        ):
            stray = _active_timers(widget)
            assert stray == [], f"{name} leaked ticking timers after shutdown(): {stray}"
    finally:
        for widget in (music, cinema, live, vhub, portal, player_win):
            if id(widget) not in shut_done:
                try:
                    widget.shutdown()
                except Exception:  # noqa: BLE001
                    pass
            try:
                widget.close()
                widget.deleteLater()
            except RuntimeError:
                pass
        for extra in (static_card, interactive_card, pill_host, portal_host):
            try:
                extra.close()
                extra.deleteLater()
            except RuntimeError:
                pass
        studio_theme.apply(
            prev_pref,
            app=qapp,
            accent=prev_accent,
            density=prev_density,
            scale=prev_scale,
        )
        _flush_qt(qapp)


def test_gate_zero_webengine_imports_in_main_pytest_process() -> None:
    """Guarantee zero PySide6.QtWebEngine* imports occurred in the main pytest process."""
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules
