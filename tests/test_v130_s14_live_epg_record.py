"""COZONE Studio v1.3.0 S14 regression suite:
Live Multi-Timezone EPG Alignment & Crash-Safe Fragmented MP4 Recording.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import struct
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from cozone.core import live_epg, live_ffmpeg_bridge as bridge
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_epg import (
    LiveEpgService,
    NowNextProgress,
    parse_xmltv_bytes,
    parse_xmltv_timestamp,
)
from cozone.core.live_ffmpeg_bridge import (
    WIN_CREATE_NO_WINDOW,
    LiveFFmpegRemuxSession,
    LiveMP4Recorder,
    ffmpeg_creationflags,
    inspect_mp4_boxes,
    is_faststart_mp4,
    probe_mp4_media,
    resolve_ffmpeg_exe,
    salvage_partial_mp4,
)

ROOT = Path(__file__).resolve().parents[1]


def _fmt_offset(ts: float, offset_hours: int, offset_minutes: int = 0, *, colon: bool = False) -> str:
    tz = timezone(timedelta(hours=offset_hours, minutes=offset_minutes))
    dt = datetime.fromtimestamp(ts, tz=tz)
    sign = "+" if (offset_hours > 0 or (offset_hours == 0 and offset_minutes >= 0)) else "-"
    total_min = abs(offset_hours * 60 + offset_minutes)
    hh, mm = divmod(total_min, 60)
    sep = ":" if colon else ""
    return f"{dt.strftime('%Y%m%d%H%M%S')} {sign}{hh:02d}{sep}{mm:02d}"


def _sample_xml_utc(now_ts: float, *, cid: str = "nhk.jp", name: str = "NHK World", title: str = "World News") -> bytes:
    st = datetime.fromtimestamp(now_ts - 600, tz=timezone.utc).strftime("%Y%m%d%H%M%S Z")
    en = datetime.fromtimestamp(now_ts + 1200, tz=timezone.utc).strftime("%Y%m%d%H%M%S Z")
    nx = datetime.fromtimestamp(now_ts + 3000, tz=timezone.utc).strftime("%Y%m%d%H%M%S Z")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<tv>"
        f'<channel id="{cid}"><display-name>{name}</display-name></channel>'
        f'<programme start="{st}" stop="{en}" channel="{cid}"><title>{title}</title></programme>'
        f'<programme start="{en}" stop="{nx}" channel="{cid}"><title>{title} Next</title></programme>'
        "</tv>"
    ).encode("utf-8")


# ---------------------------------------------------------------------------
# 1. Multi-Timezone XMLTV Timestamp Hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_ts",
    [
        "20261210200000 +0800",
        "20261210070000 -0500",
        "20261210120000 Z",
        "20261210120000Z",
        "20261210120000 z",
        "20261210120000 UTC",
        "20261210120000 GMT",
        "20261210210000 +09:00",
        "20261210210000+09:00",
        "20261210210000 +09 : 00",
        "20261210073000 -04:30",
        "20261210173000 +0530",
        "20261210174500 +05:45",
        "20261211020000 +14:00",
        "20261210000000 -1200",
        "20261210200000 UTC+08:00",
        "20261210200000 GMT+0800",
        "20261210070000 UTC-5",
        "20261210200000 +08",
        "20261210200000 +800",
        "20261210200000 +8:00",
        "20261210070000 \u221205:00",
        "202612102000 +0800",
        "2026-12-10T21:00:00+09:00",
        "2026-12-10 12:00:00Z",
        "20261209250000 -1100",
        "20261210115960 Z",
    ],
)
def test_parse_xmltv_timestamp_multi_timezone_variants(raw_ts: str) -> None:
    expected = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    assert parse_xmltv_timestamp(raw_ts) == pytest.approx(expected)


def test_parse_xmltv_timestamp_fractional_and_late_night_broadcast() -> None:
    expected_frac = datetime(2026, 12, 10, 12, 0, 0, 500000, tzinfo=timezone.utc).timestamp()
    assert parse_xmltv_timestamp("20261210200000.500 +0800") == pytest.approx(expected_frac)

    # Japanese 25:30 +09:00 == next day 01:30 +09:00 == 2026-12-09 16:30 UTC
    expected_jp = datetime(2026, 12, 9, 16, 30, 0, tzinfo=timezone.utc).timestamp()
    assert parse_xmltv_timestamp("20261209253000 +09:00") == pytest.approx(expected_jp)


@pytest.mark.parametrize(
    "raw_ts",
    [
        "20261210120000",
        "20261210120000   ",
        "20261210120000 +9999",
        "20261210120000 +25:00",
        "20261210120000 -15:00",
        "20261210120000 +14:30",
        "20261210120000 +08:75",
        "20261210120000 +0860",
        "20261210120000 INVALID",
        "20261210120000 BADTZ",
        "20261210120000 ???",
        "20261210120000 +-0800",
        "20261210120000 0800",
        "20261210120000+bad",
    ],
)
def test_parse_xmltv_timestamp_missing_or_malformed_tz_graceful_fallback(raw_ts: str) -> None:
    expected_utc = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    assert parse_xmltv_timestamp(raw_ts) == pytest.approx(expected_utc)

    # Custom fallback timezone is respected when timezone is missing or malformed
    tz_plus8 = timezone(timedelta(hours=8))
    expected_plus8 = datetime(2026, 12, 10, 4, 0, 0, tzinfo=timezone.utc).timestamp()
    assert parse_xmltv_timestamp(raw_ts, default_tz=tz_plus8) == pytest.approx(expected_plus8)


@pytest.mark.parametrize(
    "bad_ts",
    [
        "",
        "   ",
        "not-a-timestamp",
        "20261301120000 +0000",
        "20260230120000 Z",
        "20261210990000 +0800",
        "20261210120000999",
    ],
)
def test_parse_xmltv_timestamp_rejects_invalid_datetime(bad_ts: str) -> None:
    assert parse_xmltv_timestamp(bad_ts) is None


# ---------------------------------------------------------------------------
# 2. Multi-Timezone Ingestion & now_and_next_progress(channel_id, now=...)
# ---------------------------------------------------------------------------


def test_now_and_next_progress_multi_timezone_alignment_and_exact_ratio(tmp_path: Path) -> None:
    # Base UTC anchor: 2026-12-10 16:00:00 UTC
    base_utc = datetime(2026, 12, 10, 16, 0, 0, tzinfo=timezone.utc).timestamp()

    # Channel 1 (+0800 cross-midnight):
    #   Prog A: 15:30..16:30 UTC (23:30..00:30 +0800) -> 3600s span
    #   Prog B: 16:30..17:30 UTC (00:30..01:30 +0800)
    # Channel 2 (mixed -0500 start, +09:00 stop, Z next):
    #   Prog X: 15:00..17:00 UTC (10:00 -0500 .. 02:00 +09:00) -> 7200s span
    #   Prog Y: 17:30..18:30 UTC (gap of 30m between X and Y)
    # Channel 3 (missing & malformed timezone fallback -> UTC):
    #   Prog M: 15:40..16:20 UTC (start missing tz, stop has +9999 malformed tz) -> 2400s span
    xml_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<channel id="tw.news"><display-name>台北跨夜新闻</display-name></channel>'
        '<channel id="intl.mix"><display-name>Global Mix</display-name></channel>'
        '<channel id="fallback.utc"><display-name>UTC Fallback TV</display-name></channel>'
        f'<programme start="{_fmt_offset(base_utc - 1800, 8)}" stop="{_fmt_offset(base_utc + 1800, 8)}" channel="tw.news">'
        "<title>零点连线</title></programme>"
        f'<programme start="{_fmt_offset(base_utc + 1800, 8)}" stop="{_fmt_offset(base_utc + 5400, 8)}" channel="tw.news">'
        "<title>深度财经</title></programme>"
        f'<programme start="{_fmt_offset(base_utc - 3600, -5)}" stop="{_fmt_offset(base_utc + 3600, 9, colon=True)}" channel="intl.mix">'
        "<title>Global Summit</title></programme>"
        '<programme start="20261210173000 Z" stop="20261210183000 Z" channel="intl.mix">'
        "<title>Late Briefing</title></programme>"
        '<programme start="20261210154000" stop="20261210162000 +9999" channel="fallback.utc">'
        "<title>Graceful Fallback Show</title></programme>"
        "</tv>"
    ).encode("utf-8")

    chans, progs = parse_xmltv_bytes(xml_bytes, now_ts=base_utc)
    assert set(progs.keys()) == {"tw.news", "intl.mix", "fallback.utc"}
    assert len(chans) == 3

    svc = LiveEpgService(cache_path=tmp_path / "epg-s14.json", logo_dir=tmp_path / "logos")
    try:
        assert svc.ingest_xmltv_bytes(xml_bytes, feed_key="s14", now_ts=base_utc) == 3

        # Exact midpoint (50%) on +0800 cross-midnight channel using float epoch
        res = svc.now_and_next_progress("tw.news", now=base_utc)
        assert isinstance(res, NowNextProgress)
        cur, nxt, ratio = res
        assert cur is not None and cur.title == "零点连线"
        assert nxt is not None and nxt.title == "深度财经"
        assert ratio == pytest.approx(0.5)
        assert 0.0 <= ratio <= 1.0

        # Exact start (0.0) and quarter (0.25) and three-quarter (0.75) boundaries
        assert svc.now_and_next_progress("tw.news", now=base_utc - 1800).progress == pytest.approx(0.0)
        assert svc.now_and_next_progress("tw.news", now=base_utc - 900).progress == pytest.approx(0.25)
        assert svc.now_and_next_progress("tw.news", now=base_utc + 900).progress == pytest.approx(0.75)

        # Exact handoff at stop_ts == next.start_ts transitions cleanly to next programme at progress 0.0
        cur2, nxt2, ratio2 = svc.now_and_next_progress("tw.news", now=base_utc + 1800)
        assert cur2 is not None and cur2.title == "深度财经"
        assert nxt2 is None
        assert ratio2 == pytest.approx(0.0)

        # Timezone-aware datetime input (+09:00) aligns identically to UTC epoch
        dt_jst = datetime.fromtimestamp(base_utc, tz=timezone(timedelta(hours=9)))
        cur_m, nxt_m, ratio_m = svc.now_and_next_progress("INTL.MIX", now=dt_jst)
        assert cur_m is not None and cur_m.title == "Global Summit"
        assert nxt_m is not None and nxt_m.title == "Late Briefing"
        assert ratio_m == pytest.approx(0.5)

        # Gap between programmes: current=None, next_program=Late Briefing, progress=0.0
        cur_gap, nxt_gap, ratio_gap = svc.now_and_next_progress("intl.mix", now=base_utc + 4200)
        assert cur_gap is None
        assert nxt_gap is not None and nxt_gap.title == "Late Briefing"
        assert ratio_gap == 0.0

        # Before first programme & after last programme
        cur_pre, nxt_pre, ratio_pre = svc.now_and_next_progress("tw.news", now=base_utc - 3600)
        assert cur_pre is None and nxt_pre is not None and nxt_pre.title == "零点连线" and ratio_pre == 0.0

        cur_post, nxt_post, ratio_post = svc.now_and_next_progress("tw.news", now=base_utc + 9000)
        assert cur_post is None and nxt_post is None and ratio_post == 0.0

        # Fallback UTC channel parsed from missing + malformed timezone
        cur_fb, nxt_fb, ratio_fb = svc.now_and_next_progress("fallback.utc", now="20261210160000 Z")
        assert cur_fb is not None and cur_fb.title == "Graceful Fallback Show"
        assert nxt_fb is None
        assert ratio_fb == pytest.approx(0.5)

        # Also works via display name and LiveChannel object, and unknown channel returns (None, None, 0.0)
        cur_name, _, ratio_name = svc.now_and_next_progress("台北跨夜新闻", now=base_utc)
        assert cur_name is not None and cur_name.title == "零点连线" and ratio_name == pytest.approx(0.5)

        ch_obj = LiveChannel(
            key="tw-1",
            name="台北跨夜新闻",
            provider="Test",
            country="台湾",
            language="中文",
            category="新闻",
            url="https://93.184.216.34/tw.m3u8",
            source_type="hls",
        )
        assert svc.now_and_next_progress(ch_obj, now=base_utc).progress == pytest.approx(0.5)
        assert svc.now_and_next_progress("nonexistent.channel", now=base_utc) == (None, None, 0.0)
    finally:
        svc.shutdown()


# ---------------------------------------------------------------------------
# 3. Failed Upstream Refreshes Preserve Atomic EPG Disk Cache Intact
# ---------------------------------------------------------------------------


def test_failed_upstream_refreshes_preserve_atomic_epg_cache_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_ts = float(int(time.time()))
    cache_path = tmp_path / "live-epg-cache.json"
    feed_url = "https://93.184.216.34/s14-guide.xml.gz"
    backup_url = "https://93.184.216.34/s14-backup.xml.gz"

    svc = LiveEpgService(
        cache_path=cache_path,
        logo_dir=tmp_path / "logos",
        guides=(("s14_main", feed_url),),
    )
    try:
        valid_gz = gzip.compress(_sample_xml_utc(now_ts, cid="nhk.jp", name="NHK World", title="Prime Broadcast"))
        monkeypatch.setattr(svc, "_fetch_feed_bytes", lambda *_a, **_k: valid_gz)
        counts = svc.refresh_feeds_sync(force=True, now_ts=now_ts)
        assert counts["s14_main"] == 1
        assert cache_path.is_file()
        assert list(cache_path.parent.glob("*.tmp")) == []

        baseline_bytes = cache_path.read_bytes()
        baseline_mtime = cache_path.stat().st_mtime_ns

        failure_scenarios = [
            ("http_503", lambda *_a, **_k: (_ for _ in ()).throw(OSError("EPG upstream HTTP 503"))),
            ("timeout", lambda *_a, **_k: (_ for _ in ()).throw(TimeoutError("EPG feed download timed out"))),
            ("empty_body", lambda *_a, **_k: b""),
            ("corrupt_gzip", lambda *_a, **_k: b"\x1f\x8b\x08\x00corrupt-gzip-payload"),
            ("truncated_xml", lambda *_a, **_k: b'<?xml version="1.0"?><tv><programme start="2026'),
            (
                "dtd_xxe",
                lambda *_a, **_k: b'<?xml version="1.0"?><!DOCTYPE tv SYSTEM "http://evil.example/x.dtd"><tv/>',
            ),
            ("empty_schedule", lambda *_a, **_k: b'<?xml version="1.0"?><tv><channel id="a"/></tv>'),
        ]

        for label, fetcher in failure_scenarios:
            monkeypatch.setattr(svc, "_fetch_feed_bytes", fetcher)
            res_counts = svc.refresh_feeds_sync(force=True, now_ts=now_ts)
            assert res_counts["s14_main"] == 0, f"Expected 0 ingested on {label}"
            assert cache_path.read_bytes() == baseline_bytes, f"Disk cache altered on {label}"
            assert cache_path.stat().st_mtime_ns == baseline_mtime, f"Disk cache rewritten on {label}"
            assert list(cache_path.parent.glob("*.tmp")) == [], f"Temp file leaked on {label}"
            status = svc.last_refresh_status()
            assert status.state == "failed", f"Expected failed state on {label}, got {status.state}"
            assert status.cache_saved is False
            assert status.cache_preserved is True
            cur, nxt, ratio = svc.now_and_next_progress("nhk.jp", now=now_ts)
            assert cur is not None and cur.title == "Prime Broadcast"
            assert nxt is not None and nxt.title == "Prime Broadcast Next"
            assert ratio == pytest.approx(600.0 / 1800.0)

        # Multi-mirror race where all mirrors fail must also preserve cache intact
        monkeypatch.setattr(svc, "_fetch_feed_bytes", lambda *_a, **_k: (_ for _ in ()).throw(OSError("all mirrors down")))
        cnt, ok = svc.race_epg_mirrors("s14_main", [feed_url, backup_url], now_ts=now_ts)
        assert cnt == 0 and ok is False
        assert cache_path.read_bytes() == baseline_bytes
        assert svc.feed_diagnostics()["s14_main"]["cache_preserved"] is True

        # Simulated os.replace failure during save_cache() must keep existing cache untouched and clean .tmp
        def _boom_replace(_src, _dst):
            raise OSError("disk full during atomic replace")

        monkeypatch.setattr(live_epg.os, "replace", _boom_replace)
        assert svc.save_cache(now_ts=now_ts) is False
        assert cache_path.read_bytes() == baseline_bytes
        assert list(cache_path.parent.glob("*.tmp")) == []
        assert svc.last_refresh_status().cache_preserved is True
        assert "disk full" in svc.last_cache_error
        monkeypatch.undo()

        # Reloading from disk verifies preserved cache is completely readable and accurate
        reloaded = LiveEpgService(cache_path=cache_path, logo_dir=tmp_path / "logos")
        try:
            reloaded.wait_for_cache(timeout=2.0)
            cur_r, nxt_r, ratio_r = reloaded.now_and_next_progress("nhk.jp", now=now_ts)
            assert cur_r is not None and cur_r.title == "Prime Broadcast"
            assert nxt_r is not None and nxt_r.title == "Prime Broadcast Next"
            assert ratio_r == pytest.approx(600.0 / 1800.0)
        finally:
            reloaded.shutdown()
    finally:
        svc.shutdown()


# ---------------------------------------------------------------------------
# 4. Crash-Safe Fragmented MP4 Recording, +faststart Remux, Salvage & CREATE_NO_WINDOW
# ---------------------------------------------------------------------------


def test_ffmpeg_bridge_all_subprocesses_enforce_create_no_window_and_part_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Static AST audit: EVERY subprocess.Popen and subprocess.run in live_ffmpeg_bridge.py sets creationflags
    src = (ROOT / "cozone" / "core" / "live_ffmpeg_bridge.py").read_text("utf-8")
    tree = ast.parse(src)
    subproc_calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess":
                if node.func.attr in {"Popen", "run", "call", "check_call", "check_output"}:
                    kw_names = {kw.arg for kw in node.keywords}
                    subproc_calls.append((node.lineno, node.func.attr, kw_names))
    assert len(subproc_calls) >= 5, f"Expected >= 5 subprocess calls, found {subproc_calls}"
    for lineno, fn_name, kw_names in subproc_calls:
        assert "creationflags" in kw_names, f"subprocess.{fn_name} at line {lineno} missing creationflags"

    if os.name == "nt":
        assert ffmpeg_creationflags() & WIN_CREATE_NO_WINDOW == WIN_CREATE_NO_WINDOW

    # Verify LiveMP4Recorder uses .part staging with +frag_keyframe+empty_moov, and never double-suffixes .part
    captured_popen: list[tuple[list[str], dict]] = []

    class _MockPopen:
        def __init__(self, cmd, **kwargs) -> None:
            captured_popen.append((list(cmd), dict(kwargs)))
            self.stdin = SimpleNamespace(write=lambda _b: 2, flush=lambda: None, close=lambda: None)
            self.stdout = None
            self.stderr = None
            self.returncode = 0

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = 1

    monkeypatch.setattr(bridge.subprocess, "Popen", _MockPopen)

    mp4_target = tmp_path / "show.mp4"
    rec = LiveMP4Recorder("https://93.184.216.34/live.m3u8", mp4_target, ffmpeg_exe="ffmpeg-mock")
    assert rec.part_path == tmp_path / "show.mp4.part"
    rec.start()
    cmd, kw = captured_popen[-1]
    assert cmd[-1] == str(tmp_path / "show.mp4.part")
    assert "-movflags" in cmd
    movflags_val = cmd[cmd.index("-movflags") + 1]
    assert "+frag_keyframe+empty_moov" in movflags_val
    if os.name == "nt":
        assert kw.get("creationflags", 0) & WIN_CREATE_NO_WINDOW == WIN_CREATE_NO_WINDOW
    rec.stop()

    # Caller-managed .part target stays single .part (no .part.part)
    caller_part = tmp_path / "ep01.mp4.part"
    rec_part = LiveMP4Recorder("https://93.184.216.34/ep01.m3u8", caller_part, ffmpeg_exe="ffmpeg-mock")
    assert rec_part.part_path == caller_part
    rec_part.start()
    assert captured_popen[-1][0][-1] == str(caller_part)
    rec_part.stop()

    # LiveFFmpegRemuxSession also passes CREATE_NO_WINDOW
    remux = LiveFFmpegRemuxSession("https://93.184.216.34/live.m3u8", public_only=False, ffmpeg_exe="ffmpeg-mock")
    if os.name == "nt":
        assert captured_popen[-1][1].get("creationflags", 0) & WIN_CREATE_NO_WINDOW == WIN_CREATE_NO_WINDOW
    remux.close()


@pytest.fixture(scope="module")
def synthetic_ts_fixture(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, Path]:
    exe = resolve_ffmpeg_exe()
    assert exe and Path(exe).is_file(), "Bundled FFmpeg executable must be available for S14 E2E tests"
    td = tmp_path_factory.mktemp("s14_ffmpeg_fixture")
    src_ts = td / "synthetic_live.ts"
    cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=320x180:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=44100",
        "-t",
        "4.0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        "15",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-f",
        "mpegts",
        str(src_ts),
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=30, creationflags=ffmpeg_creationflags())
    assert res.returncode == 0 and src_ts.is_file() and src_ts.stat().st_size > 32768
    return exe, src_ts


def _start_drip_server(ts_bytes: bytes, *, drop_after_bytes: int | None = None):
    stop_ev = threading.Event()
    drop_served = {"done": False}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if "drop" in self.path and drop_after_bytes is not None:
                if drop_served["done"]:
                    # Upstream stays down after mid-stream drop so FFmpeg reconnect terminates
                    self.send_response(503)
                    self.end_headers()
                    return
                drop_served["done"] = True
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.end_headers()
                chunk = 188 * 24
                sent = 0
                try:
                    while sent < drop_after_bytes and not stop_ev.is_set():
                        piece = ts_bytes[sent : min(drop_after_bytes, sent + chunk)]
                        if not piece:
                            break
                        self.wfile.write(piece)
                        self.wfile.flush()
                        sent += len(piece)
                        stop_ev.wait(0.015)
                except OSError:
                    pass
                # Abruptly drop upstream connection mid-stream
                try:
                    self.connection.close()
                except OSError:
                    pass
                return

            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.end_headers()
            chunk = 188 * 24
            try:
                while not stop_ev.is_set():
                    for off in range(0, len(ts_bytes), chunk):
                        if stop_ev.is_set():
                            return
                        self.wfile.write(ts_bytes[off : off + chunk])
                        self.wfile.flush()
                        stop_ev.wait(0.012)
            except OSError:
                return

        def log_message(self, fmt: str, *args) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    return srv, th, stop_ev


def test_real_ffmpeg_graceful_stop_stages_part_and_remuxes_faststart_atomically(
    synthetic_ts_fixture: tuple[str, Path], tmp_path: Path
) -> None:
    exe, src_ts = synthetic_ts_fixture
    ts_bytes = src_ts.read_bytes()
    srv, th, stop_ev = _start_drip_server(ts_bytes)
    try:
        live_url = f"http://127.0.0.1:{srv.server_address[1]}/stream/graceful.ts"
        target_mp4 = tmp_path / "graceful_capture.mp4"
        rec = LiveMP4Recorder(live_url, target_mp4, ffmpeg_exe=exe)
        rec.start()

        # Wait for fragmented MP4 .part to grow while target .mp4 is NOT yet published
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if rec.part_path.is_file() and rec.part_path.stat().st_size >= 32768:
                break
            time.sleep(0.05)

        assert rec.active is True
        assert rec.part_path.is_file() and rec.part_path.stat().st_size >= 32768
        assert not target_mp4.exists(), "Target MP4 must not be exposed before atomic finalization"
        part_boxes = inspect_mp4_boxes(rec.part_path)
        assert "ftyp" in part_boxes and "moov" in part_boxes and "moof" in part_boxes

        out_path, final_size, dur = rec.stop()
        assert out_path == target_mp4
        assert final_size > 16384 and dur > 0.0
        assert rec.flushed_cleanly is True
        assert rec.faststart_remuxed is True
        assert rec.salvaged_partial is False
        assert rec.finalization_mode == "faststart_remux"
        assert target_mp4.is_file()
        assert not rec.part_path.exists(), ".part temp file must be removed after atomic publish"
        assert list(tmp_path.glob("*.tmp")) == []
        assert is_faststart_mp4(target_mp4) is True, f"Expected +faststart layout, got {inspect_mp4_boxes(target_mp4)}"

        if os.name == "nt":
            assert rec.creationflags_used & WIN_CREATE_NO_WINDOW == WIN_CREATE_NO_WINDOW
            assert rec.remux_creationflags_used & WIN_CREATE_NO_WINDOW == WIN_CREATE_NO_WINDOW

        probe = probe_mp4_media(target_mp4, ffmpeg_exe=exe)
        assert probe.ok is True, f"Faststart MP4 failed probe: {probe}"
        assert probe.has_video and probe.has_audio and probe.duration_us > 0

        # Idempotent second stop() must preserve finalized MP4 intact
        out2, sz2, _ = rec.stop()
        assert out2 == target_mp4 and sz2 == final_size and target_mp4.is_file()
    finally:
        stop_ev.set()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_real_ffmpeg_abrupt_kill_salvages_playable_fragmented_part_cleanly(
    synthetic_ts_fixture: tuple[str, Path], tmp_path: Path
) -> None:
    exe, src_ts = synthetic_ts_fixture
    ts_bytes = src_ts.read_bytes()
    srv, th, stop_ev = _start_drip_server(ts_bytes)
    try:
        live_url = f"http://127.0.0.1:{srv.server_address[1]}/stream/abrupt.ts"
        target_mp4 = tmp_path / "abrupt_kill_salvage.mp4"
        rec = LiveMP4Recorder(live_url, target_mp4, ffmpeg_exe=exe)
        rec.start()

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if rec.part_path.is_file() and rec.part_path.stat().st_size >= 40000:
                break
            time.sleep(0.05)

        assert rec.active is True
        assert not target_mp4.exists()

        # Abruptly kill FFmpeg subprocess mid-recording (simulating hard crash / TerminateProcess)
        proc = rec._proc
        assert proc is not None
        proc.kill()
        proc.wait(timeout=3.0)

        out_path, salvaged_size, _ = rec.stop()
        assert out_path == target_mp4
        assert salvaged_size > 16384
        assert rec.exited_before_stop is True
        assert rec.salvaged_partial is True
        assert rec.finalization_mode == "salvaged_part"
        assert target_mp4.is_file()
        assert not rec.part_path.exists()
        assert list(tmp_path.glob("*.tmp")) == []

        probe = probe_mp4_media(target_mp4, ffmpeg_exe=exe)
        assert probe.playable is True, f"Salvaged MP4 after abrupt kill not playable: {probe}"
        assert probe.has_video and probe.duration_us > 0
    finally:
        stop_ev.set()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_real_ffmpeg_upstream_drop_mid_stream_salvages_playable_mp4(
    synthetic_ts_fixture: tuple[str, Path], tmp_path: Path
) -> None:
    exe, src_ts = synthetic_ts_fixture
    ts_bytes = src_ts.read_bytes()
    # Drop after ~60% of the synthetic TS bytes (non-188 aligned to mimic brutal mid-packet drop)
    drop_bytes = int(len(ts_bytes) * 0.6) + 53
    srv, th, stop_ev = _start_drip_server(ts_bytes, drop_after_bytes=drop_bytes)
    try:
        live_url = f"http://127.0.0.1:{srv.server_address[1]}/stream/drop.ts"
        target_mp4 = tmp_path / "upstream_drop_salvage.mp4"
        rec = LiveMP4Recorder(live_url, target_mp4, ffmpeg_exe=exe)
        rec.start()

        # Wait until FFmpeg detects upstream disconnect and exits
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and rec.active:
            time.sleep(0.05)
        assert rec.active is False

        out_path, salvaged_size, _ = rec.stop()
        assert out_path == target_mp4
        assert salvaged_size > 8192
        assert rec.exited_before_stop is True
        assert rec.salvaged_partial is True
        assert rec.finalization_mode == "salvaged_part"
        assert target_mp4.is_file()
        assert not rec.part_path.exists()

        probe = probe_mp4_media(target_mp4, ffmpeg_exe=exe)
        assert probe.playable is True, f"Salvaged MP4 after upstream drop not playable: {probe}"
        assert probe.has_video and probe.duration_us > 0
    finally:
        stop_ev.set()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_salvage_partial_mp4_trims_corrupt_tail_and_deletes_unplayable_stub(
    synthetic_ts_fixture: tuple[str, Path], tmp_path: Path
) -> None:
    exe, src_ts = synthetic_ts_fixture
    # Capture a genuine fragmented .part directly
    raw_part = tmp_path / "crashed.mp4.part"
    cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src_ts),
        "-map",
        "0:v:0?",
        "-map",
        "0:a:0?",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-flush_packets",
        "1",
        "-movflags",
        "+frag_keyframe+empty_moov+default_base_moof",
        "-f",
        "mp4",
        str(raw_part),
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=20, creationflags=ffmpeg_creationflags())
    assert res.returncode == 0 and raw_part.is_file()
    clean_size = raw_part.stat().st_size

    # Append simulated mid-write crash tail: complete orphan moof + truncated mdat claiming 64KiB
    fake_moof = struct.pack(">I4s", 16, b"moof") + b"\x00" * 8
    truncated_mdat = struct.pack(">I4s", 65536, b"mdat") + b"\xab" * 512
    raw_part.write_bytes(raw_part.read_bytes() + fake_moof + truncated_mdat)
    assert raw_part.stat().st_size > clean_size

    recovered_mp4 = tmp_path / "crashed.mp4"
    out_path, sz = salvage_partial_mp4(recovered_mp4)
    assert out_path == recovered_mp4
    assert sz == clean_size
    assert recovered_mp4.is_file()
    assert not raw_part.exists()
    probe = probe_mp4_media(recovered_mp4, ffmpeg_exe=exe)
    assert probe.playable is True and probe.has_video and probe.duration_us > 0

    # Corrupt unplayable stub (header only, zero mdat) MUST be deleted, never published as corrupt MP4
    bad_mp4 = tmp_path / "unplayable.mp4"
    bad_part = tmp_path / "unplayable.mp4.part"
    bad_part.write_bytes(struct.pack(">I4s", 24, b"ftyp") + b"isom" + b"\x00" * 12 + b"\xff" * 2048)
    out_bad, sz_bad = salvage_partial_mp4(bad_mp4)
    assert out_bad == bad_mp4 and sz_bad == 0
    assert not bad_part.exists() and not bad_mp4.exists()


def test_graceful_stop_remux_failure_falls_back_to_playable_part_salvage(
    synthetic_ts_fixture: tuple[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe, src_ts = synthetic_ts_fixture
    target_mp4 = tmp_path / "remux_fallback.mp4"
    rec = LiveMP4Recorder(src_ts.as_uri(), target_mp4, ffmpeg_exe=exe)
    rec.start()

    # Wait for finite source capture to complete cleanly into .part
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and rec.active:
        time.sleep(0.05)

    # Simulate remux subprocess failure -> must fall back cleanly to salvaging playable .part
    monkeypatch.setattr(
        bridge,
        "_remux_mp4_faststart",
        lambda *_a, **_k: (False, 0, ffmpeg_creationflags()),
    )
    out_path, sz, _ = rec.stop()
    monkeypatch.undo()

    assert out_path == target_mp4 and sz > 16384
    assert rec.faststart_remuxed is False
    assert rec.salvaged_partial is True
    assert rec.finalization_mode == "salvaged_part"
    assert target_mp4.is_file() and not rec.part_path.exists()
    probe = probe_mp4_media(target_mp4, ffmpeg_exe=exe)
    assert probe.playable is True and probe.has_video and probe.duration_us > 0


def test_s14_owned_files_utf8_lf_and_privacy_gate_zero_hits(tmp_path: Path) -> None:
    import shutil
    import sys
    from tools import privacy_gate

    owned = [
        ROOT / "cozone" / "core" / "live_epg.py",
        ROOT / "cozone" / "core" / "live_ffmpeg_bridge.py",
        ROOT / "tests" / "test_v130_s14_live_epg_record.py",
    ]
    staged = tmp_path / "s14_privacy_stage"
    staged.mkdir(parents=True, exist_ok=True)
    needles = privacy_gate.words()
    for p in owned:
        raw = p.read_bytes()
        assert b"\r\n" not in raw, f"Expected LF-only line endings in {p.name}"
        raw.decode("utf-8")
        if needles:
            assert not privacy_gate.hit(p.name.encode("utf-8") + b"\n" + raw, needles), f"privacy hit in {p.name}"
        shutil.copy2(p, staged / p.name)

    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "privacy_gate.py"), "--tree", str(staged)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        creationflags=ffmpeg_creationflags(),
    )
    assert proc.returncode == 0, f"privacy_gate failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "0 hits" in proc.stdout

