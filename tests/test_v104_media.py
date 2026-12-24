"""Offline regression: V104_FFMPEG must name the candidate's actual executable when testing a build."""
from __future__ import annotations

from contextlib import contextmanager
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QMenu

from cozone.core import live_ffmpeg_bridge as bridge
from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_epg import ChannelEpgSnapshot, EpgProgram
from cozone.gui.studio import page_cinema as cinema
from cozone.gui.studio.page_live import LiveHubPage


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def wait(app, done, seconds=12):
    end = time.monotonic() + seconds
    while not done() and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
    assert done()


def shot(page, name):
    if root := os.getenv("V104_SHOTS"):
        from cozone.gui.studio.theme import build_studio_palette, studio_theme

        app_inst = QApplication.instance()
        prev_app_qss = app_inst.styleSheet() if app_inst is not None else ""
        prev_pal = app_inst.palette() if app_inst is not None else None
        applied_app = False
        if app_inst is not None and not prev_app_qss:
            studio_theme.apply("obsidian", app=app_inst, accent="cobalt")
            app_inst.setPalette(build_studio_palette("obsidian", accent_key="cobalt"))
            applied_app = True
        try:
            QApplication.processEvents()
            out = Path(root) / (name + ".png")
            out.parent.mkdir(parents=True, exist_ok=True)
            assert page.grab().save(str(out))
        finally:
            if applied_app and app_inst is not None:
                if prev_pal is not None:
                    app_inst.setPalette(prev_pal)
                app_inst.setStyleSheet(prev_app_qss)


def ff(exe, *args):
    return subprocess.run([exe, "-nostdin", "-hide_banner", "-loglevel", "error", *args],
                          capture_output=True, check=True, timeout=20,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    exe = os.environ.get("V104_FFMPEG") or bridge.resolve_ffmpeg_exe()
    assert Path(exe).is_file()
    print(bridge.__file__, cinema.__file__, exe, ff(exe, "-version").splitlines()[0])
    root = tmp_path_factory.mktemp("ts")
    source = root / "节目.ts"
    ff(exe, "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30", "-f", "lavfi", "-i", "sine=frequency=420",
       "-t", "3", "-c:v", "mpeg2video", "-b:v", "3M", "-c:a", "aac", "-f", "mpegts", str(source))
    old = root / "old.mp4"
    ff(exe, "-i", str(source), "-t", "2", "-c", "copy", str(old))
    return SimpleNamespace(exe=exe, source=source, old=old.read_bytes())


def decode(media, path, duration):
    assert path.read_bytes()[4:8] == b"ftyp"
    progress = ff(media.exe, "-xerror", "-err_detect", "explode", "-f", "mov", "-i", str(path),
                  "-map", "0:v:0", "-map", "0:a:0", "-abort_on", "empty_output_stream", "-progress", "pipe:1",
                  "-f", "null", "-").decode()
    assert "progress=end" in progress
    assert int(progress.split("out_time_us=")[-1].splitlines()[0]) == pytest.approx(duration * 1e6, abs=150000)


class LocalInput:
    def __init__(self, path):
        self.path = path
        self.events = []

    def register_stream(self, url, **kwargs):
        self.events.append("register")
        return str(self.path)

    def pin_stream(self, url):
        self.events.append("pin")

    def unpin_stream(self, url):
        self.events.append("unpin")

    def cancel_stream(self, url):
        self.events.append("cancel")


@contextmanager
def drip_ts_server(payload: bytes, *, chunk_size: int = 32768, delay_s: float = 0.04, hold_open_s: float = 0.0):
    """Serve MPEG-TS bytes over 127.0.0.1 loopback at controlled pace for real live FFmpeg tests."""
    stop_ev = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.end_headers()
            try:
                for off in range(0, len(payload), chunk_size):
                    if stop_ev.is_set():
                        return
                    self.wfile.write(payload[off : off + chunk_size])
                    self.wfile.flush()
                    if delay_s > 0:
                        stop_ev.wait(delay_s)
                if hold_open_s > 0 and not stop_ev.is_set():
                    stop_ev.wait(hold_open_s)
            except OSError:
                return

        def log_message(self, format, *args):  # noqa: A002
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/stream/live.ts", stop_ev
    finally:
        stop_ev.set()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


@pytest.fixture
def host(tmp_path):
    msgs = []
    return SimpleNamespace(s=SimpleNamespace(out_dir=str(tmp_path), proxy_for=lambda *_: "", live_proxy_url="", proxy=""),
                           msgs=msgs, toast_requested=SimpleNamespace(emit=msgs.append))


def series(*routes, key="series"):
    return CinemaItem(key=key, title="本地测试剧", source_id="direct", source_name="本地", routes=tuple(
        PlayRoute(name=name, source_id=name, source_name=name, episodes=tuple(
            PlayEpisode(f"第{n}集", f"https://example.invalid/{name}/{n}.ts", idx)
            for idx, n in enumerate(nums))) for name, nums in routes))


@pytest.fixture
def watch(app, host):
    page = cinema.CinemaHubPage(host)
    page.set_section("cinema_watch")
    page._cur_item = series(("A", [1, 2]), ("B", [1, 2]))
    page._render_watch_meta(page._cur_item)
    page._populate_routes(page._cur_item, auto_play=False)
    page.resize(1100, 700)
    page.show()
    try:
        yield page
    finally:
        page.shutdown()
        page.close()


@pytest.fixture
def cache(watch, media, monkeypatch):
    proxy = LocalInput(media.source)
    monkeypatch.setattr(bridge, "resolve_ffmpeg_exe", lambda: media.exe)
    for attr in ("register_stream", "pin_stream", "unpin_stream", "cancel_stream"):
        monkeypatch.setattr(watch.player._proxy, attr, getattr(proxy, attr))
    dest = watch._local_cache_path(watch._cur_item, watch._current_episode_obj())
    dest.parent.mkdir(parents=True, exist_ok=True)
    return dest, proxy


def settled(app, page, dest, proxy):
    wait(app, page.local_cache_btn.isEnabled)
    assert page.local_cache_btn.text() == "缓存本集"
    assert hasattr(page, "cancel_cache_btn") and not page.cancel_cache_btn.isVisible()
    assert not list(dest.parent.glob("*.part*"))
    assert not page._cache_recorders and not page._cache_proxy_urls
    assert proxy.events == ["register", "pin", "unpin", "cancel"]
    assert not bridge._ACTIVE_PROCS


def test_a04_v104_ffmpeg_env_and_explicit_mp4_args(media, monkeypatch, tmp_path):
    monkeypatch.setenv("V104_FFMPEG", str(media.exe))
    assert Path(bridge.resolve_ffmpeg_exe()).resolve() == Path(media.exe).resolve()

    monkeypatch.setenv("V104_FFMPEG", str(tmp_path / "nonexistent-ffmpeg.exe"))
    assert bridge.resolve_ffmpeg_exe() == ""

    monkeypatch.delenv("V104_FFMPEG", raising=False)
    fallback_exe = bridge.resolve_ffmpeg_exe()
    assert fallback_exe and Path(fallback_exe).is_file()

    captured_cmds: list[list[str]] = []

    class _DummyPopen:
        def __init__(self, cmd, **_kw):
            captured_cmds.append(list(cmd))
            self.stdin = None
            self.stdout = None
            self.stderr = None
            self.returncode = 0

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(subprocess, "Popen", _DummyPopen)
    part_out = tmp_path / "ep01.mp4.part"
    rec = bridge.LiveMP4Recorder(str(media.source), part_out, ffmpeg_exe=str(media.exe))
    rec.start()
    rec.stop()
    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    assert "-f" in cmd
    f_idx = len(cmd) - 1 - cmd[::-1].index("-f")
    assert cmd[f_idx + 1] == "mp4"
    assert cmd[-1] == str(part_out)
    for expected in (
        "0:v:0?",
        "0:a:0?",
        "copy",
        "aac",
        "128k",
        "+frag_keyframe+empty_moov+default_base_moof",
    ):
        assert expected in cmd


@pytest.mark.parametrize("entry", ["new", "recache", "episode-menu"])
def test_a04_atomic_cache(app, watch, media, host, cache, entry, monkeypatch):
    dest, proxy = cache
    if entry == "new":
        watch.local_cache_btn.click()
    else:
        dest.write_bytes(media.old)
        if entry == "recache":
            watch.recache_current_episode_local()
        else:
            class _AutoMenu(QMenu):
                def exec(self, *_a):
                    act = self.actions()[0]
                    act.trigger()
                    return act

            monkeypatch.setattr(cinema, "QMenu", _AutoMenu)
            watch._open_episode_button_menu(watch.local_cache_btn, 0, watch.pos())
        assert dest.read_bytes() == media.old
    assert not watch.local_cache_btn.isEnabled()
    settled(app, watch, dest, proxy)
    assert "已缓存到本地" in host.msgs[-1]
    assert dest.read_bytes() != media.old
    decode(media, dest, 3)
    shot(watch, "A04-" + entry)


@pytest.mark.parametrize("fault", ["missing", "disconnect", "full", "busy", "timeout", "cancel", "constructor", "pin"])
def test_a04_recache_preserves_playable_original(app, watch, media, cache, host, monkeypatch, tmp_path, fault):
    dest, proxy = cache
    dest.write_bytes(media.old)
    watch._on_progress_snapshot(
        watch._cur_item,
        "A",
        0,
        "第1集",
        watch._cur_item.routes[0].episodes[0].url,
        42_000,
        120_000,
    )
    saved_before = watch._store.get_progress(watch._cur_item.key)
    assert saved_before is not None and saved_before.position_ms == 42_000
    if fault == "missing":
        proxy.path = tmp_path / "missing.ts"
    if fault == "disconnect":
        proxy.path = tmp_path / "cut.ts"
        proxy.path.write_bytes(media.source.read_bytes()[:400123])
    if fault in ("full", "busy"):
        real = os.replace
        attempted = []

        def fail_replace(src, dst):
            if Path(dst) == dest:
                attempted.append(src)
                raise OSError(errno.ENOSPC if fault == "full" else errno.EACCES, fault)
            return real(src, dst)

        monkeypatch.setattr(os, "replace", fail_replace)
    if fault == "timeout":
        monkeypatch.setattr(cinema, "_CACHE_TIMEOUT_SECONDS", 0, raising=False)
    if fault == "constructor":
        monkeypatch.setattr(bridge, "resolve_ffmpeg_exe", lambda: "")
    if fault == "pin":
        def pin(url):
            proxy.pin_stream(url)
            raise OSError("pin error")
        monkeypatch.setattr(watch.player._proxy, "pin_stream", pin)
    watch.recache_current_episode_local()
    if fault == "cancel":
        assert watch.cancel_cache_btn.isVisible() and watch.cancel_cache_btn.isEnabled()
        watch.cancel_cache_btn.click()
    settled(app, watch, dest, proxy)
    assert dest.read_bytes() == media.old
    decode(media, dest, 2)
    assert watch._has_local_cache(watch._cur_item, watch._current_episode_obj()) == dest
    saved_after = watch._store.get_progress(watch._cur_item.key)
    assert saved_after is not None and saved_after.position_ms == 42_000
    assert watch._last_ep_pos_ms == 42_000
    assert not any("已缓存到本地" in msg for msg in host.msgs)
    if fault in ("full", "busy"):
        assert len(attempted) == 1
    if fault in ("timeout", "cancel"):
        assert ("超时" if fault == "timeout" else "取消") in host.msgs[-1]
    if fault == "disconnect":
        watch._render_watch_meta(watch._cur_item)
        watch.player.now_lbl.setText(f"{watch._cur_item.title} · 第1集（旧缓存完好可播）")
        watch.player.state_badge.setText("已缓存可播")
        shot(watch, "A04-fault-preserved")


# ==============================================================================
# B12 · Live recording & scheduled EPG callback real media verification
# ==============================================================================
@pytest.fixture
def live_env(app, host, media, monkeypatch):
    monkeypatch.setattr(bridge, "resolve_ffmpeg_exe", lambda: media.exe)
    page = LiveHubPage(host, auto_probe=False)
    ch = LiveChannel(
        key="ch-b12",
        name="本地综合台",
        provider="local",
        country="中国大陆",
        language="中文",
        category="综合",
        url="https://93.184.216.34/live/ch1.m3u8",
        source_type="hls",
    )
    page._channels = [ch]
    page._current_channel = ch
    page._focused_channel = ch
    player = page._ensure_player()
    proxy = LocalInput(media.source)
    for attr in ("register_stream", "pin_stream", "unpin_stream", "cancel_stream"):
        monkeypatch.setattr(player._proxy, attr, getattr(proxy, attr))
    page.resize(1100, 700)
    page.show()
    try:
        yield page, ch, proxy
    finally:
        page.shutdown()
        page.close()


def _fire_scheduled_recording(page: LiveHubPage, ch: LiveChannel, monkeypatch, *, duration_s: float = 30.0):
    now_ts = time.time()
    prog = EpgProgram(title="整点新闻", start_ts=now_ts + 120.0, stop_ts=now_ts + 120.0 + duration_s)
    monkeypatch.setattr(
        page.epg_service,
        "get_snapshot",
        lambda _c: ChannelEpgSnapshot(now_playing=None, next_playing=prog),
    )
    assert page.schedule_next_program(ch, record=True) is True
    rem_key = f"{ch.key}:{int(prog.start_ts)}"
    page._on_epg_reminder_fired(rem_key)
    assert len(page._scheduled_recorders) == 1
    return page._scheduled_recorders[0]


def test_b12_invalid_input_and_empty_file_never_report_completed(
    app, live_env, tmp_path, monkeypatch
):
    page, ch, proxy = live_env
    statuses: list[str] = []
    page.status_changed.connect(statuses.append)

    # 1. Invalid / missing input -> non-zero FFmpeg exit & no file -> failure, NEVER completed
    proxy.path = tmp_path / "no-such-input.ts"
    rec = _fire_scheduled_recording(page, ch, monkeypatch, duration_s=45.0)
    wait(app, lambda: not rec.active, seconds=8)
    page._finish_scheduled_recorder(rec)
    assert not rec.output_path.exists()
    assert "已完成" not in page.status_lbl.text()
    assert "失败" in page.status_lbl.text()
    assert not any("已完成" in s for s in statuses)
    assert page.live_rec_retry_btn.isVisible() and page.live_rec_retry_btn.isEnabled()
    assert not page.live_rec_open_dir_btn.isVisible()
    shot(page, "B12-failed-invalid")

    # 2. Empty (0-byte) file and unplayable garbage file -> failure, NEVER completed
    for label, raw in (("empty", b""), ("corrupt", b"NOT_AN_MP4" * 400)):
        bad_path = tmp_path / f"{label}.mp4"
        bad_path.write_bytes(raw)
        fake_done = SimpleNamespace(
            output_path=bad_path,
            returncode=0,
            active=False,
            _proxy_stream_url="",
            stop=lambda bp=bad_path: (bp, bp.stat().st_size if bp.exists() else 0, 1.5),
        )
        page._scheduled_recorders.append(fake_done)
        page._finish_scheduled_recorder(fake_done)
        assert "已完成" not in page.status_lbl.text()
        assert "失败" in page.status_lbl.text()
        assert page.live_rec_retry_btn.isVisible() and page.live_rec_retry_btn.isEnabled()
        assert not page.live_rec_open_dir_btn.isVisible()


def test_b12_early_exit_and_late_callback_does_not_overwrite_failure(
    app, live_env, media, tmp_path, monkeypatch
):
    page, ch, proxy = live_env
    proxy.path = tmp_path / "broken-early.ts"
    rec = _fire_scheduled_recording(page, ch, monkeypatch, duration_s=60.0)

    # Early exit monitor must detect FFmpeg termination before scheduled stop_ts
    wait(app, lambda: "失败" in page.status_lbl.text(), seconds=8)
    reported_failure = page.status_lbl.text()
    assert "已完成" not in reported_failure
    assert page.live_rec_retry_btn.isVisible()

    # Late scheduled finish callback fires afterwards -> must NOT overwrite reported failure
    page._finish_scheduled_recorder(rec)
    assert page.status_lbl.text() == reported_failure
    assert "已完成" not in page.status_lbl.text()
    assert page.live_rec_retry_btn.isVisible()

    # Retry button recovers when upstream becomes valid
    proxy.path = media.source
    page.live_rec_retry_btn.click()
    assert len(page._scheduled_recorders) == 1
    retry_rec = page._scheduled_recorders[0]
    wait(app, lambda: not retry_rec.active, seconds=10)
    page._finish_scheduled_recorder(retry_rec)
    assert "已完成" in page.status_lbl.text()
    decode(media, retry_rec.output_path, 3)


def test_b12_disconnect_partial_playable_offers_open_dir_and_retry(
    app, live_env, media, tmp_path, monkeypatch
):
    page, ch, proxy = live_env
    cut = tmp_path / "cut_live.ts"
    cut.write_bytes(media.source.read_bytes()[:400123])
    proxy.path = cut

    opened_urls: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda qurl: (opened_urls.append(qurl.toLocalFile()), True)[1])

    rec = _fire_scheduled_recording(page, ch, monkeypatch, duration_s=60.0)
    wait(app, lambda: not rec.active, seconds=8)
    page._finish_scheduled_recorder(rec)

    assert rec.output_path.is_file() and rec.output_path.stat().st_size > 0
    probe = bridge.probe_mp4_media(rec.output_path, ffmpeg_exe=media.exe)
    assert probe.playable is True
    assert probe.intact is False
    assert "已完成" not in page.status_lbl.text()
    assert "部分可用" in page.status_lbl.text()
    assert page.live_rec_open_dir_btn.isVisible() and page.live_rec_open_dir_btn.isEnabled()
    assert page.live_rec_retry_btn.isVisible() and page.live_rec_retry_btn.isEnabled()
    shot(page, "B12-partial-playable")

    page.live_rec_open_dir_btn.click()
    assert opened_urls and Path(opened_urls[-1]).resolve() == rec.output_path.parent.resolve()


def test_b12_normal_completion_and_user_cancel(app, live_env, media, monkeypatch):
    page, ch, proxy = live_env
    payload = media.source.read_bytes()

    # 1. Active live stream -> user cancels via UI button -> cancelled state, late callback blocked
    with drip_ts_server(payload, chunk_size=188 * 180, delay_s=0.04) as (live_url, _stop_ev):
        proxy.path = live_url
        rec_cancel = _fire_scheduled_recording(page, ch, monkeypatch, duration_s=60.0)
        wait(app, lambda: rec_cancel.active and page.live_rec_cancel_btn.isVisible(), seconds=5)
        page.live_rec_cancel_btn.click()
        assert "取消" in page.status_lbl.text()
        assert "已完成" not in page.status_lbl.text()
        cancelled_msg = page.status_lbl.text()
        shot(page, "B12-cancelled")
        # Late timer callback must NOT overwrite user cancellation
        page._finish_scheduled_recorder(rec_cancel)
        assert page.status_lbl.text() == cancelled_msg

    # 2. Active live stream -> normal scheduled completion -> clean stop, playable & intact MP4
    with drip_ts_server(payload, chunk_size=188 * 180, delay_s=0.04) as (live_url, _stop_ev):
        proxy.events.clear()
        proxy.path = live_url
        rec_ok = _fire_scheduled_recording(page, ch, monkeypatch, duration_s=60.0)
        wait(
            app,
            lambda: rec_ok.active
            and (
                (rec_ok.part_path.is_file() and rec_ok.part_path.stat().st_size > 200_000)
                or (rec_ok.output_path.is_file() and rec_ok.output_path.stat().st_size > 200_000)
            ),
            seconds=8,
        )
        page._finish_scheduled_recorder(rec_ok)
        assert "预约录制已完成" in page.status_lbl.text()
        assert rec_ok.output_path.is_file()
        probe = bridge.probe_mp4_media(rec_ok.output_path, ffmpeg_exe=media.exe)
        assert probe.playable is True and probe.intact is True
        assert page.live_rec_open_dir_btn.isVisible()
        assert not page.live_rec_retry_btn.isVisible()
        assert proxy.events == ["register", "pin", "unpin", "cancel"]
        shot(page, "B12-completed")


def test_b12_manual_live_recording_validates_output_and_preserves_retry(
    app, live_env, media, tmp_path
):
    page, ch, proxy = live_env
    player = page._ensure_player()
    player._cur_item = CinemaItem(key=ch.key, title=ch.name, source_id="live", source_name="直播")

    # 1. Invalid live proxy stream -> manual toggle_recording + auto/manual stop must report failure & show retry
    bad_input = tmp_path / "missing_manual_live.ts"
    player._cur_proxy_url = str(bad_input)
    assert player.toggle_recording() is True
    wait(app, lambda: player._recorder is None, seconds=6)
    assert "已完成" not in page.status_lbl.text()
    assert "录制已保存" not in page.status_lbl.text()
    assert "失败" in page.status_lbl.text()
    assert page.live_rec_retry_btn.isVisible() and page.live_rec_retry_btn.isEnabled()

    # 2. Cut/disconnected live stream -> manual stop_recording reports partial playable with open_dir + retry
    cut = tmp_path / "cut_manual_live.ts"
    cut.write_bytes(media.source.read_bytes()[:400123])
    player._cur_proxy_url = str(cut)
    assert player.toggle_recording() is True
    rec = player._recorder
    assert rec is not None
    wait(app, lambda: not rec.active, seconds=6)
    if player._recorder is not None:
        player.stop_recording()
    assert "部分可用" in page.status_lbl.text()
    assert page.live_rec_open_dir_btn.isVisible()
    assert page.live_rec_retry_btn.isVisible()


# ==============================================================================
# B13 · Cinema per-episode route failover, cross-order matching & progress keep
# ==============================================================================
def _install_player_harness(page, monkeypatch, broken_routes_by_ep: dict[str, set[str]]):
    """Spy player.play_episode with simulated position & controlled per-(route, episode) failures."""
    monkeypatch.setattr(cinema, "verify_stream_url", lambda *_a, **_kw: True)
    calls: list[tuple[str, str, int]] = []
    pos_state = {"ms": 0}

    def fake_current_pos():
        return pos_state["ms"]

    def fake_play_episode(item, route, ep, *, resume_ms=0, **_kwargs):
        calls.append((route.name, ep.name, int(resume_ms or 0)))
        page.player._cur_item = item
        page.player._cur_route = route
        page.player._cur_episode = ep
        page.player._pending_seek_ms = int(resume_ms or 0)
        page.player._last_valid_pos_ms = int(resume_ms or 0)
        pos_state["ms"] = int(resume_ms or 0)
        if route.name in broken_routes_by_ep.get(ep.name, set()):
            page.player.now_lbl.setText(f"{item.title} · {ep.name}")
            page.player.state_badge.setText(f"线路 {route.name} 失败")
            page.player.playback_failed.emit(f"{route.name}:{ep.name} failed")
            return False
        page.player.now_lbl.setText(f"{item.title} · {ep.name}")
        page.player.state_badge.setText(f"正在播放 · 线路 {route.name}")
        page.player._stage_stack.setCurrentIndex(0)
        return True

    page.player.current_position_ms = fake_current_pos
    page.player.play_episode = fake_play_episode
    return calls, pos_state


@pytest.mark.parametrize(
    "b_nums",
    [
        [1, 2],
        [2, 1],
        [0, 1, 2],
    ],
)
def test_b13_per_episode_failover_a1_fail_b1_ok_b2_fail_a2_ok_across_route_orders(
    app, host, monkeypatch, b_nums
):
    page = cinema.CinemaHubPage(host)
    page.set_section("cinema_watch")
    page.resize(1100, 700)
    page.show()
    try:
        # A1 fails, B1 succeeds; B2 fails, A2 succeeds!
        broken = {"第1集": {"A"}, "第2集": {"B"}}
        calls, pos_state = _install_player_harness(page, monkeypatch, broken)

        page._cur_item = series(("A", [1, 2]), ("B", b_nums), key=f"series-b13-order-{b_nums}")
        page._render_watch_meta(page._cur_item)
        page._populate_routes(page._cur_item, auto_play=True)
        wait(app, lambda: len(calls) >= 2, seconds=4)

        assert calls[:2] == [("A", "第1集", 0), ("B", "第1集", 0)]
        assert page._cur_route_idx == 1
        assert page._current_episode_obj().name == "第1集"

        # Watch B1 to 48s, then auto-advance to Episode 2
        pos_state["ms"] = 48_000
        page.player._last_valid_pos_ms = 48_000
        page._on_cinema_mp_pos_changed(48_000)

        page._play_next_episode()
        app.processEvents()

        # Must try B2 at 0ms -> fail -> automatically try A2 at 0ms (NOT blocked by A1 failure, NOT 48s!)
        assert calls[2:] == [("B", "第2集", 0), ("A", "第2集", 0)]
        assert page._cur_route_idx == 0
        assert page._current_episode_obj().name == "第2集"
        if b_nums == [2, 1]:
            shot(page, "B13-a2-recovered")
    finally:
        page.shutdown()
        page.close()


def test_b13_same_episode_failover_keeps_progress_and_next_episode_starts_at_zero(app, host, monkeypatch):
    page = cinema.CinemaHubPage(host)
    page.set_section("cinema_watch")
    page.resize(1100, 700)
    page.show()
    try:
        broken: dict[str, set[str]] = {"第2集": {"B"}}
        calls, pos_state = _install_player_harness(page, monkeypatch, broken)

        page._cur_item = series(("A", [1, 2]), ("B", [2, 1]), key="series-b13-progress")
        page._populate_routes(page._cur_item, auto_play=True)
        wait(app, lambda: len(calls) >= 1, seconds=4)
        assert calls == [("A", "第1集", 0)]

        # Play A1 to 63.5s, then A1 drops mid-playback -> failover to B1 must keep 63_500ms
        pos_state["ms"] = 63_500
        page.player._last_valid_pos_ms = 63_500
        page._on_cinema_mp_pos_changed(63_500)
        page.player.playback_failed.emit("midstream stall")
        assert calls[-1] == ("B", "第1集", 63_500)
        assert page._cur_route_idx == 1
        assert page._current_episode_obj().name == "第1集"

        # B1 reaches 118s and finishes -> auto-advance to Episode 2 -> B2 fails -> A2 must start at 0ms!
        pos_state["ms"] = 118_000
        page.player._last_valid_pos_ms = 118_000
        page._on_cinema_mp_pos_changed(118_000)
        page._play_next_episode()
        assert calls[-2:] == [("B", "第2集", 0), ("A", "第2集", 0)]
    finally:
        page.shutdown()
        page.close()


def test_b13_all_routes_fail_stops_finitely_and_manual_retry_recovers(app, host, monkeypatch):
    page = cinema.CinemaHubPage(host)
    page.set_section("cinema_watch")
    page.resize(1100, 700)
    page.show()
    try:
        broken = {"第1集": {"A", "B", "C"}}
        calls, pos_state = _install_player_harness(page, monkeypatch, broken)

        page._cur_item = series(("A", [1, 2]), ("B", [2, 1]), ("C", [0, 1, 2]), key="series-b13-retry")
        page._render_watch_meta(page._cur_item)
        page._populate_routes(page._cur_item, auto_play=True)
        wait(app, lambda: len(calls) >= 3, seconds=4)

        # Each route tried once for Episode 1 -> finitely stops on friendly error card
        assert calls == [("A", "第1集", 0), ("B", "第1集", 0), ("C", "第1集", 0)]
        assert page.player._stage_stack.currentWidget() is page.player._error_card
        assert page.player._error_retry_btn.isVisible()

        # Extra spurious failure signal must NOT restart loop
        page.player.playback_failed.emit("spurious")
        assert len(calls) == 3
        shot(page, "B13-all-failed-stopped")

        # Route B recovers -> user clicks real UI retry button -> retries finitely and recovers on B1!
        broken["第1集"] = {"A", "C"}
        calls.clear()
        page.player._error_retry_btn.click()
        app.processEvents()
        assert calls == [("A", "第1集", 0), ("B", "第1集", 0)]
        assert page._cur_route_idx == 1
        assert page._current_episode_obj().name == "第1集"
        assert page.player._stage_stack.currentWidget() is not page.player._error_card
        shot(page, "B13-manual-retry-ok")
    finally:
        page.shutdown()
        page.close()
