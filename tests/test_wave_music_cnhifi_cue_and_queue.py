"""Comprehensive offline regression tests for Wave 2 (Music Hub, CNHiFi Rolling Stream, CUE & Playlists)."""
from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
import zipfile

import pytest

from cozone.core import cnhifi_account as CA
from cozone.core import cnhifi_music_provider as CMP
from cozone.core import cue_sheet as CS
from cozone.core import music_lyrics as ML
from cozone.core import music_stream_bridge as MSB
from cozone.core import settings as S
from cozone.core.music_library_store import LrcLine, MusicLibraryStore


def _pump_qt(ms: int = 120) -> None:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        return
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)


def _wait_until(pred, *, timeout_s: float = 4.0) -> bool:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if pred():
            return True
        time.sleep(0.015)
    return bool(pred())


class _RangeServer:
    """Offline local 127.0.0.1 HTTP server with configurable Range / Content-Range behaviors."""

    def __init__(self, payload: bytes, *, mode: str = "normal") -> None:
        self.payload = payload
        self.mode = mode  # "normal" | "bad_offset" | "unknown_total_206"
        self.requests: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        self._srv: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.url: str = ""

    def __enter__(self) -> _RangeServer:
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):  # noqa: N802
                rng = self.headers.get("Range", "")
                with outer._lock:
                    outer.requests.append(("GET", rng))
                data = outer.payload
                total = len(data)
                if outer.mode == "bad_offset":
                    # Deliberately return offset 0 regardless of requested Range start
                    chunk = data[: min(256, total)]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes 0-{len(chunk) - 1}/{total}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return

                m = re.match(r"bytes=(\d+)-(\d*)", rng)
                if not m:
                    self.send_response(200)
                    self.send_header("Content-Length", str(total))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                start = int(m.group(1))
                end_str = m.group(2)
                if start >= total:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.end_headers()
                    return

                if outer.mode == "unknown_total_206":
                    # Probe with explicit end returns bytes start-end/* (unknown total);
                    # subsequent open-ended Range returns the full remainder with bytes start-last/*
                    end = min(int(end_str), total - 1) if end_str else total - 1
                    chunk = data[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/*")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return

                end = min(int(end_str), total - 1) if end_str else total - 1
                chunk = data[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = self._srv.server_address[1]
        self.url = f"http://127.0.0.1:{port}/album.zip"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _make_plain_zip_bytes(entries: list[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data, comp in entries:
            zi = zipfile.ZipInfo(name)
            zi.compress_type = comp
            zf.writestr(zi, data)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Active temp file lock, stale temp pruning & dual-track LRU pinning
# ---------------------------------------------------------------------------

def test_active_temp_protection_and_stale_prune(tmp_path: Path) -> None:
    cache_root = tmp_path / "hires_cache"
    job = cache_root / "job_active"
    job.mkdir(parents=True)

    active_slice = job / "track1.slice.zip"
    active_slice.write_bytes(b"in-flight-data")
    fresh_tmp = job / "fresh.tmp"
    fresh_tmp.write_bytes(b"fresh-temp")
    stale_part = job / "stale.part"
    stale_part.write_bytes(b"stale-temp")
    old_mtime = time.time() - 900.0
    os.utime(stale_part, (old_mtime, old_mtime))

    with MSB._track_active_temp(active_slice):
        # Even with prune_stale_temps_after_s=0.0, active temp MUST survive
        MSB.prune_hires_rolling_cache(
            cache_root,
            max_bytes=1024 * 1024,
            prune_stale_temps_after_s=0.0,
        )
        assert active_slice.exists()
        assert not stale_part.exists()
        assert not fresh_tmp.exists()

    # Recreate fresh temp and test default 600s protection window
    fresh_tmp.write_bytes(b"fresh-again")
    stale_part.write_bytes(b"stale-again")
    os.utime(stale_part, (old_mtime, old_mtime))
    MSB.prune_hires_rolling_cache(cache_root, max_bytes=1024 * 1024)
    assert fresh_tmp.exists()
    assert not stale_part.exists()


def test_dual_track_pinning_and_whole_archive_manifest_reextract(tmp_path: Path, monkeypatch) -> None:
    cache_root = tmp_path / "hires_cache"
    job = cache_root / "job_dual"
    job.mkdir(parents=True)

    # Create 3 tracks of 60 KB each; max_bytes=100 KB can only hold 1 unless 2 are pinned!
    t1 = job / "01. Track One.flac"
    t2 = job / "02. Track Two.flac"
    t3 = job / "03. Track Three.flac"
    for idx, p in enumerate((t1, t2, t3)):
        p.write_bytes(b"fLaC" + bytes([idx + 1]) * 60_000)
        os.utime(p, (1_700_000_000 + idx, 1_700_000_000 + idx))

    # Pin BOTH t1 (current) and t2 (prefetched) -> t3 is evicted, t1 & t2 BOTH survive
    MSB.prune_hires_rolling_cache(cache_root, keep_paths=[t1, t2], max_bytes=100_000)
    assert t1.exists()
    assert t2.exists()
    assert not t3.exists()

    # Whole-archive manifest re-extract test:
    # Build a 3-track unencrypted ZIP served over local HTTP, extract track 0 first,
    # delete track 1 to simulate LRU eviction, then ask for track_index=1 -> MUST re-extract track 1!
    t1_bytes = b"fLaC" + b"A" * 8000
    t2_bytes = b"fLaC" + b"B" * 8000
    t3_bytes = b"fLaC" + b"C" * 8000
    zbytes = _make_plain_zip_bytes(
        [
            ("01. First.flac", t1_bytes, zipfile.ZIP_STORED),
            ("02. Second.flac", t2_bytes, zipfile.ZIP_STORED),
            ("03. Third.flac", t3_bytes, zipfile.ZIP_STORED),
        ]
    )
    monkeypatch.setattr(MSB, "default_hires_cache_dir", lambda: tmp_path / "rolling_manifest")

    with _RangeServer(zbytes, mode="normal") as srv:
        res0 = MSB.progressive_unpack_first_track(
            srv.url,
            filename="album_manifest.zip",
            track_index=0,
            max_cache_bytes=10 * 1024 * 1024,
        )
        path0 = Path(str(res0["local_path"]))
        assert path0.name == "01. First.flac"
        assert len(res0["tracks"]) == 3
        manifest_file = path0.parent.parent / "extracted_manifest.json"
        assert manifest_file.exists()
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        assert manifest["count"] == 3

        # Simulate LRU evicting Track 2 and Track 3 while Track 1 remains on disk
        for p in sorted(path0.parent.glob("*.flac")):
            if p != path0:
                p.unlink()
        assert len(list(path0.parent.glob("*.flac"))) == 1

        # Requesting track_index=1 MUST NOT silently clamp to tracks[0] (01. First.flac)!
        res1 = MSB.progressive_unpack_first_track(
            srv.url,
            filename="album_manifest.zip",
            track_index=1,
            extra_keep_paths=(path0,),
            max_cache_bytes=10 * 1024 * 1024,
        )
        path1 = Path(str(res1["local_path"]))
        assert path1.name == "02. Second.flac"
        assert path1.read_bytes() == t2_bytes
        assert path0.exists()  # pinned via extra_keep_paths
        assert len(res1["tracks"]) == 3


# ---------------------------------------------------------------------------
# 2. _download_range_parallel: Content-Range offset validation + 256 KB fix
# ---------------------------------------------------------------------------

def test_download_range_parallel_content_range_validation_and_unbounded_206(tmp_path: Path) -> None:
    # (a) Content-Range mismatch on start > 0 MUST raise ValueError instead of corrupting slice
    data = bytes(range(256)) * 2000  # 512 KB
    with _RangeServer(data, mode="bad_offset") as srv:
        out_bad = tmp_path / "bad.bin"
        with pytest.raises(ValueError, match="Range 起始偏移不匹配"):
            MSB._download_range_parallel(
                [srv.url],
                start=4096,
                end=4096 + 8192,
                out_path=out_bad,
                headers={},
            )

    # (b) end == 0 with 206 Content-Range: bytes 0-262143/* MUST stream past 256 KB to full EOF
    big = os.urandom(410_000)  # > 256 KB
    with _RangeServer(big, mode="unknown_total_206") as srv:
        out_ok = tmp_path / "full.bin"
        written = MSB._download_range_parallel(
            [srv.url],
            start=0,
            end=0,
            out_path=out_ok,
            headers={},
            max_total_bytes=2 * 1024 * 1024,
        )
        assert written == len(big)
        assert hashlib.sha256(out_ok.read_bytes()).hexdigest() == hashlib.sha256(big).hexdigest()
        assert len(srv.requests) >= 2  # initial 256 KB probe + sequential remainder


# ---------------------------------------------------------------------------
# 3. Cached ZIP Central Directory reuse skips EOCD + CD HTTP roundtrips
# ---------------------------------------------------------------------------

def test_zip_cd_cache_reuse_skips_eocd_cd_roundtrips_and_pins_prev(tmp_path: Path, monkeypatch) -> None:
    t1_bytes = b"fLaC" + b"\x11" * 24_000
    t2_bytes = b"fLaC" + b"\x22" * 24_000
    t3_bytes = b"fLaC" + b"\x33" * 24_000
    zbytes = _make_plain_zip_bytes(
        [
            ("CD1/01. Alpha.flac", t1_bytes, zipfile.ZIP_STORED),
            ("CD1/02. Beta.flac", t2_bytes, zipfile.ZIP_DEFLATED),
            ("CD1/03. Gamma.flac", t3_bytes, zipfile.ZIP_STORED),
        ]
    )
    monkeypatch.setattr(MSB, "default_hires_cache_dir", lambda: tmp_path / "cd_cache_root")

    with _RangeServer(zbytes, mode="normal") as srv:
        # Mock netdisk listing + link resolution to serve our local Range server via resolve_direct_hires_stream
        detail = MSB.HiResAlbumDetail(
            site_id="cnhires",
            item_id="cd-test-1",
            title="Symphony",
            artist="Test Orchestra",
            source_url="https://hires.cnhifi.net/show/?id=cd-test-1",
            mirrors=(
                MSB.HiResNetdiskMirror(
                    platform="baidu",
                    platform_label="百度网盘",
                    url="https://pan.baidu.com/s/1DummyShareKey0001",
                    access_code="1234",
                ),
            ),
        )
        fake_file = SimpleNamespace(name="Symphony.zip", size=len(zbytes), path="/Symphony.zip", fid="f1", is_dir=False)
        monkeypatch.setattr(MSB, "has_netdisk_auth", lambda _s, _p: True)
        monkeypatch.setattr(
            MSB,
            "_resolve_cdn_link_with_mirrors",
            lambda *a, **kw: (srv.url, {}, [srv.url]),
        )

        # Track 0: inspects remote EOCD + CD and persists zip_cd_cache.json inside job_dir
        res0 = MSB.resolve_direct_hires_stream(
            detail,
            track_index=0,
            list_files_fn=lambda *a, **kw: SimpleNamespace(files=[fake_file]),
        )
        assert res0["rolling"] is True
        p0 = Path(str(res0["local_path"]))
        assert res0["track"]["name"] == "01. Alpha.flac"
        assert p0.read_bytes() == t1_bytes
        job_dir = Path(str(res0["cache_dir"])).parent
        cd_cache_path = job_dir / "zip_cd_cache.json"
        assert cd_cache_path.exists()

        # Track 1: reuses zip_cd_cache.json -> ZERO inspect_remote_zip_tracks HTTP roundtrips!
        inspect_calls: list[str] = []
        orig_inspect = MSB.inspect_remote_zip_tracks
        monkeypatch.setattr(
            MSB,
            "inspect_remote_zip_tracks",
            lambda *a, **kw: (inspect_calls.append("called"), orig_inspect(*a, **kw))[1],
        )
        srv.requests.clear()
        res1 = MSB.resolve_direct_hires_stream(
            detail,
            track_index=1,
            list_files_fn=lambda *a, **kw: SimpleNamespace(files=[fake_file]),
            extra_keep_paths=(p0,),
        )
        assert res1["rolling"] is True
        p1 = Path(str(res1["local_path"]))
        assert res1["track"]["name"] == "02. Beta.flac"
        assert p1.read_bytes() == t2_bytes
        assert p0.exists()
        assert inspect_calls == []  # Central Directory loaded purely from zip_cd_cache.json!
        assert len(srv.requests) <= 2  # Only Track 1 slice fetched!


# ---------------------------------------------------------------------------
# 4. CNHiFi HTMLParser multi-chunk <script> accumulation
# ---------------------------------------------------------------------------

def test_cnhifi_provider_multichunk_script_accumulation() -> None:
    html = (
        "<html><head><title>专辑</title></head><body>"
        "<h1>测试专辑</h1>"
        "<script>var dl_part = 'https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv';"
        "var code = '提取码: 8k9m'; var unzip = '解压密码：cndsd.com';</script>"
        "</body></html>"
    )
    # Feed HTML in tiny 11-char chunks so <script> content arrives across many handle_data calls
    doc = CMP._Document()
    for i in range(0, len(html), 11):
        doc.feed(html[i : i + 11])
    doc.close()
    assert len(doc.scripts) == 1
    assert "pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv" in doc.scripts[0]
    assert "8k9m" in doc.scripts[0]

    # Full detail metadata extraction also recovers netdisk mirror & password from script
    meta = CMP.extract_detail_metadata(html)
    mirrors = meta["mirrors"]
    assert any("pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv" in str(m.get("url", "")) for m in mirrors)
    baidu_m = [m for m in mirrors if "pan.baidu.com" in str(m.get("url", ""))][0]
    assert baidu_m.get("access_code") == "8k9m"


# ---------------------------------------------------------------------------
# 5. CNHiFi Account: daily quota incremented AFTER pace & DPAPI RAM fallback
# ---------------------------------------------------------------------------

def test_cnhifi_account_daily_quota_after_pace_and_dpapi_ram_fallback(tmp_path: Path, monkeypatch, caplog) -> None:
    from cozone.core import media_transport as T
    from cozone.core import proxy_secrets

    CA._reset_pacing_state()
    CA.invalidate_active()

    now = 1_700_000_000.0
    t_clock = [100.0]

    def _ok_exchange(endpoint, params, state, cancel, deadline, proxy):
        class _Resp:
            url = CA.ORIGIN + "/"
            headers = type("H", (), {"get_all": staticmethod(lambda *a: [])})()
            body = "<html><body>VIP会员中心 会员级别: 永久VIP 退出登录</body></html>".encode("utf-8")

        new_state = state or [{"name": "uid", "value": "u123", "expires": now + 86400}]
        return _Resp(), new_state

    # (a) Cancel during _pace MUST NOT increment daily_requests
    acc_pace = CA.CnhifiAccount(
        root=tmp_path / "pace",
        exchange=_ok_exchange,
        min_interval=5.0,
        jitter=0.0,
        now=lambda: now,
        monotonic=lambda: t_clock[0],
        sleep=lambda s: t_clock.__setitem__(0, t_clock[0] + s),
    )
    acc_pace._state = [{"name": "uid", "value": "u123", "expires": now + 86400}]
    # Seed _LAST_IO_AT so _pace sleeps
    CA._LAST_IO_AT = t_clock[0]
    calls = [0]

    def _cancel_after_first_poll() -> bool:
        calls[0] += 1
        return calls[0] >= 2

    with pytest.raises(T.MediaCancelled):
        acc_pace.fetch("search", {"key": "test"}, cancel=_cancel_after_first_poll, timeout=10, use_cache=False)
    assert acc_pace.daily_requests == 0

    # (b) DPAPI / private_write failure on default-root login logs warning AND keeps active_account() in RAM!
    CA._reset_pacing_state()
    CA.invalidate_active()
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path / "default_app")
    (tmp_path / "default_app").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proxy_secrets, "private_write", lambda _p, _d: (_ for _ in ()).throw(OSError("dpapi fail")))

    acc_ram = CA.CnhifiAccount(
        root=None,
        exchange=_ok_exchange,
        min_interval=0.0,
        jitter=0.0,
        now=lambda: now,
    )
    with caplog.at_level("WARNING", logger="cozone.cnhifi_account"):
        label = acc_ram.login("13800138000", "secret-123")
    assert "138****8000" in label
    assert acc_ram.logged_in is True
    assert CA.active_account() is acc_ram
    assert any("持久化失败" in rec.message for rec in caplog.records)
    CA.invalidate_active()


# ---------------------------------------------------------------------------
# 6. music_lyrics optional proxy -> Session(trust_env=False) + proxies
# ---------------------------------------------------------------------------

def test_music_lyrics_optional_proxy_routing(monkeypatch) -> None:
    import requests

    seen: list[dict] = []

    class _FakeResp:
        status_code = 200
        _payload = json.dumps({"lrc": {"lyric": "[00:01.00]Hello Proxy Lyrics\n[00:05.00]Second Line"}}).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_content(self, chunk_size=16384):
            yield self._payload

    class _FakeSession:
        def __init__(self):
            self.trust_env = True
            self.proxies = {}

        def get(self, url, headers=None, stream=False, timeout=None, allow_redirects=False):
            seen.append({"url": url, "trust_env": self.trust_env, "proxies": dict(self.proxies)})
            return _FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(requests, "Session", _FakeSession)
    lines = ML.fetch_lyrics_for_track(
        "Test Song",
        "Test Artist",
        source="wy",
        rid="12345",
        timeout=2.0,
        proxy="http://127.0.0.1:7890",
    )
    assert len(lines) == 2
    assert lines[0].text == "Hello Proxy Lyrics"
    assert seen, "Expected Session.get to be called with proxy"
    assert all(rec["trust_env"] is False for rec in seen)
    assert all(rec["proxies"] == {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"} for rec in seen)

    # Private target URL MUST still fail closed even when proxy is given
    assert (
        ML._fetch_json_safe(
            "http://127.0.0.1/secret",
            referer="",
            deadline=time.monotonic() + 2.0,
            proxy="http://127.0.0.1:7890",
        )
        is None
    )


# ---------------------------------------------------------------------------
# 7. Pure-Python .cue sheet parser, MusicLibraryStore chapters & FFmpeg split
# ---------------------------------------------------------------------------

def test_cue_sheet_encodings_timestamps_library_scan_and_ffmpeg_split(tmp_path: Path, monkeypatch) -> None:
    # Exact 75 fps conversion
    assert CS.cue_timestamp_to_ms("00:00:00") == 0
    assert CS.cue_timestamp_to_ms("01:02:75") == 63_000
    assert CS.cue_timestamp_to_ms("03:45:37") == (3 * 60 + 45) * 1000 + round(37 * 1000 / 75.0)

    cue_text = (
        'REM GENRE "Classical"\n'
        'REM DATE 2024\n'
        'PERFORMER "陈奕迅"\n'
        'TITLE "浮夸精选"\n'
        'FILE "album_image.wav" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "十年"\n'
        '    PERFORMER "陈奕迅"\n'
        '    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n'
        '    TITLE "富士山下"\n'
        '    PERFORMER "陈奕迅"\n'
        '    INDEX 00 03:20:00\n'
        '    INDEX 01 03:22:30\n'
    )

    # Test UTF-8, UTF-8-SIG, GB18030, UTF-16LE encodings + .wav -> .flac resolution
    for enc in ("utf-8", "utf-8-sig", "gb18030", "utf-16"):
        sub = tmp_path / f"enc_{enc.replace('-', '_')}"
        sub.mkdir()
        flac = sub / "album_image.flac"
        flac.write_bytes(b"fLaC" + b"\x00" * 2048)
        cue_file = sub / "album_image.cue"
        cue_file.write_bytes(cue_text.encode(enc))

        sheet = CS.parse_cue_file(cue_file)
        assert sheet is not None
        assert sheet.title == "浮夸精选"
        assert sheet.performer == "陈奕迅"
        assert sheet.date == "2024"
        assert len(sheet.tracks) == 2
        assert sheet.tracks[0].title == "十年"
        assert sheet.tracks[0].audio_path == flac.resolve()
        assert sheet.tracks[0].start_ms == 0
        # Track 1 ends at Track 2's INDEX 00 pregap (03:20:00), while Track 2 starts at INDEX 01 (03:22:30)
        assert sheet.tracks[0].end_ms == CS.cue_timestamp_to_ms("03:20:00")
        assert sheet.tracks[1].title == "富士山下"
        assert sheet.tracks[1].start_ms == CS.cue_timestamp_to_ms("03:22:30")
        assert sheet.tracks[1].end_ms is None

    # MusicLibraryStore.scan_folders expands .cue virtual chapters and avoids duplicating raw image
    scan_dir = tmp_path / "enc_gb18030"
    store = MusicLibraryStore(tmp_path / "lib.sqlite3")
    try:
        scan_stats = store.scan_folders([scan_dir])
        assert scan_stats["added"] == 2
        tracks = store.list_tracks()
        assert len(tracks) == 2
        assert all(t.is_cue_chapter for t in tracks)
        assert tracks[0].title == "十年"
        assert tracks[0].cue_start_ms == 0
        assert tracks[0].cue_end_ms == CS.cue_timestamp_to_ms("03:20:00")
        assert tracks[1].title == "富士山下"
        assert tracks[1].cue_track_index == 2
    finally:
        store.close()

    # music_stream_bridge.expand_extracted_cue_chapters expands unpacked CUE directories
    chapters = MSB.expand_extracted_cue_chapters(scan_dir)
    assert len(chapters) == 2
    assert chapters[0]["title"] == "十年"
    assert chapters[1]["start_ms"] == CS.cue_timestamp_to_ms("03:22:30")

    # split_cue_track_ffmpeg builds exact lossless FFmpeg invocation and atomically replaces destination
    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd, **kwargs):
        recorded_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"fLaC-SPLIT-OK")
        return SimpleNamespace(returncode=0, stderr=b"", stdout=b"")

    monkeypatch.setattr(CS.subprocess, "run", _fake_run)
    sheet = CS.parse_cue_file(scan_dir / "album_image.cue")
    assert sheet is not None
    out_dir = tmp_path / "split_out"
    out_file1 = CS.split_cue_track_ffmpeg(
        sheet.tracks[0].audio_path,
        sheet.tracks[0],
        out_dir,
        ffmpeg_bin="ffmpeg-test",
    )
    assert out_file1.exists()
    assert out_file1.suffix == ".flac"
    assert out_file1.read_bytes() == b"fLaC-SPLIT-OK"
    assert recorded_cmds and recorded_cmds[0][0] == "ffmpeg-test"
    assert "-c:a" in recorded_cmds[0] and "flac" in recorded_cmds[0]
    assert "-to" in recorded_cmds[0]

    # Track 2 has non-zero start_ms -> FFmpeg invocation MUST pass -ss
    out_file2 = CS.split_cue_track_ffmpeg(
        sheet.tracks[1].audio_path,
        sheet.tracks[1],
        out_dir,
        ffmpeg_bin="ffmpeg-test",
    )
    assert out_file2.exists()
    assert "-ss" in recorded_cmds[1]


# ---------------------------------------------------------------------------
# 8. MusicLibraryStore Custom Playlists SQLite CRUD
# ---------------------------------------------------------------------------

def test_music_library_store_custom_playlists_crud(tmp_path: Path) -> None:
    store = MusicLibraryStore(tmp_path / "playlists.sqlite3")
    try:
        pl = store.create_playlist("深夜发烧")
        pid = pl["id"]
        assert pl["name"] == "深夜发烧"
        assert len(store.list_playlists()) == 1

        assert store.rename_playlist(pid, "深夜 Hi-Res") is True
        assert store.list_playlists()[0]["name"] == "深夜 Hi-Res"

        t1 = {"track_id": "qq:001", "title": "稻香", "artist": "周杰伦", "source": "qq"}
        t2 = {"track_id": "cnhifi:99:0", "title": "渡口", "artist": "蔡琴", "source": "cnhifi"}
        assert store.add_track_to_playlist(pid, t1) is True
        assert store.add_track_to_playlist(pid, t2) is True
        # Duplicate track_id updates without duplicating
        assert store.add_track_to_playlist(pid, t1) is True

        tracks = store.get_playlist_tracks(pid)
        assert [t["track_id"] for t in tracks] == ["qq:001", "cnhifi:99:0"]
        assert store.list_playlists()[0]["track_count"] == 2

        assert store.remove_track_from_playlist(pid, "qq:001") is True
        assert [t["track_id"] for t in store.get_playlist_tracks(pid)] == ["cnhifi:99:0"]

        assert store.delete_playlist(pid) is True
        assert store.list_playlists() == []
        assert store.get_playlist_tracks(pid) == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 9. MusicHubPage GUI: queued workers, session/favorites/download, WAV pipe,
#    lyrics stage, playlists toolbar, CNHiFi lazy queue & CUE playback
# ---------------------------------------------------------------------------

def _make_music_page(tmp_path: Path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from cozone.gui.studio import page_music as PM

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path / "app")
    (tmp_path / "app").mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)

    admitted: list[str] = []
    toasts: list[str] = []

    class _FakeSignal:
        def emit(self, msg: str) -> None:
            toasts.append(str(msg))

    host = SimpleNamespace(
        s=SimpleNamespace(
            out_dir=str(out_dir),
            proxy_for=lambda key: "http://127.0.0.1:7890" if key == "music" else "",
        ),
        admit_text=lambda text: admitted.append(str(text)),
        toast_requested=_FakeSignal(),
        open_accounts=lambda *_a, **_kw: None,
    )
    page = PM.MusicHubPage(host)
    return app, PM, page, host, out_dir, admitted, toasts


def test_music_hub_queued_workers_session_download_wav_lyrics_and_playlists(tmp_path: Path, monkeypatch) -> None:
    _app, PM, page, _host, out_dir, admitted, toasts = _make_music_page(tmp_path, monkeypatch)
    try:
        # 1) All 5 worker spawners execute on GUI main thread via Qt.QueuedConnection
        main_tid = threading.get_ident()
        tids: dict[str, int] = {}
        page._spawn_stream_worker(lambda stop: "s", lambda r, e: tids.__setitem__("stream", threading.get_ident()))
        page._spawn_search_worker(lambda stop: "q", lambda r, e: tids.__setitem__("search", threading.get_ident()))
        page._spawn_lyrics_worker(lambda stop: "l", lambda r, e: tids.__setitem__("lyrics", threading.get_ident()))
        page._spawn_cover_worker(lambda stop: "c", lambda r, e: tids.__setitem__("cover", threading.get_ident()))
        page._spawn_worker(lambda stop: "w", lambda r, e: tids.__setitem__("worker", threading.get_ident()))
        assert _wait_until(lambda: len(tids) == 5, timeout_s=4.0)
        assert all(tid == main_tid for tid in tids.values())

        # 2) Session save/restore & favorites preserve local, podcast, cnhifi (NEVER 127.0.0.1 / hires_cache), qq
        local_audio = tmp_path / "my_song.flac"
        local_audio.write_bytes(b"fLaC" + b"\x00" * 512)
        hires_cache_file = tmp_path / "app" / "cache" / "hires_cache" / "job1" / "01. DSD.flac"
        hires_cache_file.parent.mkdir(parents=True, exist_ok=True)
        hires_cache_file.write_bytes(b"fLaC" + b"\x99" * 512)

        tr_local = PM._MusicQueueTrack(
            track_id="local:1", title="本地曲", artist="作者A", source="local", local_path=str(local_audio)
        )
        tr_pod = PM._MusicQueueTrack(
            track_id="podcast:1",
            title="播客第1集",
            artist="主播B",
            source="podcast",
            url="https://cdn.example.com/ep1.mp3",
        )
        tr_cnhifi = PM._MusicQueueTrack(
            track_id="cnhifi:123:0",
            title="发烧曲1",
            artist="蔡琴",
            album="民歌蔡琴",
            source="cnhifi",
            url="http://127.0.0.1:49999/stream/1",
            local_path=str(hires_cache_file),
            cache_local_path=str(hires_cache_file),
            cnhifi_ref={"album_url": "https://hires.cnhifi.net/show/?id=123", "item_id": "123", "track_index": 0},
            duration_s=240,
        )
        tr_qq = PM._MusicQueueTrack(
            track_id="qq:001xyz",
            title="晴天",
            artist="周杰伦",
            album="叶惠美",
            source="qq",
            duration_s=269,
            free_track=PM.FreeMusicTrack(
                track_id="qq:001xyz",
                source="qq",
                rid="001xyz",
                title="晴天",
                artist="周杰伦",
                album="叶惠美",
                duration_s=269,
            ),
        )

        # Verify serialization contracts
        s_local = page._serialize_session_track(tr_local)
        s_pod = page._serialize_session_track(tr_pod)
        s_cnhifi = page._serialize_session_track(tr_cnhifi)
        s_qq = page._serialize_session_track(tr_qq)
        assert s_local is not None and s_local["local_path"] == str(local_audio)
        assert s_pod is not None and s_pod["url"] == "https://cdn.example.com/ep1.mp3"
        assert s_cnhifi is not None and s_cnhifi["cnhifi_ref"]["item_id"] == "123"
        assert "127.0.0.1" not in json.dumps(s_cnhifi)
        assert "hires_cache" not in json.dumps(s_cnhifi)
        assert set(s_qq.keys()) == {"title", "artist", "album", "source", "song_id", "duration_sec", "cover_url"}

        # Favorite dict roundtrip for CNHiFi strips ephemeral proxy URL and hires_cache
        fav_cnhifi = tr_cnhifi.to_favorite_dict()
        assert "127.0.0.1" not in json.dumps(fav_cnhifi)
        assert "hires_cache" not in json.dumps(fav_cnhifi)
        restored_fav = page._favorite_dict_to_queue_item(fav_cnhifi)
        assert restored_fav.source == "cnhifi" and restored_fav.cnhifi_ref["item_id"] == "123"

        # Save & restore session
        page._queue = [tr_local, tr_pod, tr_cnhifi, tr_qq]
        page._queue_index = 2
        page._save_last_session()
        page._queue = []
        page._queue_index = -1
        assert page._restore_last_session() is True
        assert [t.source for t in page._queue] == ["local", "podcast", "cnhifi", "qq"]
        assert page._queue_index == 2

        # 3) _download_current_track copies existing hires_cache file without overwrite,
        #    and delegates lazy cnhifi track to cnhifi_page.download_from_cnhifi_ref (NEVER admits 127.0.0.1)
        page._queue = [tr_cnhifi]
        page._queue_index = 0
        page._download_current_track()
        copied1 = out_dir / "music" / "01. DSD.flac"
        assert copied1.exists() and copied1.read_bytes() == hires_cache_file.read_bytes()
        # Second download avoids overwrite by creating (2)
        page._download_current_track()
        copied2 = out_dir / "music" / "01. DSD (2).flac"
        assert copied2.exists()
        assert admitted == []

        # Lazy CNHiFi track without local file delegates to CNHiFi netdisk auto-download
        delegated: list[dict] = []
        monkeypatch.setattr(
            page.cnhifi_page,
            "download_from_cnhifi_ref",
            lambda ref, detail=None: delegated.append(dict(ref or {})) or True,
        )
        tr_lazy = PM._MusicQueueTrack(
            track_id="cnhifi:456:1",
            title="懒加载发烧",
            artist="测试",
            source="cnhifi",
            url="http://127.0.0.1:49999/should_not_admit",
            cnhifi_ref={"album_url": "https://hires.cnhifi.net/show/?id=456", "item_id": "456", "track_index": 1},
        )
        page._queue = [tr_lazy]
        page._queue_index = 0
        page._download_current_track()
        assert len(delegated) == 1 and delegated[0]["item_id"] == "456"
        assert admitted == []

        # 4) WAV-pipe duration freeze fix: mp.duration() == 0 falls back to tr.duration_s * 1000
        class _FakePlayer:
            def __init__(self):
                self.pos = 0
                self.seeks: list[int] = []

            def duration(self):
                return 0  # simulates FFmpeg WAV stdout pipe

            def position(self):
                return self.pos

            def setPosition(self, ms: int):
                self.pos = ms
                self.seeks.append(ms)

            def stop(self):
                pass

        fake_mp = _FakePlayer()
        page._player = fake_mp
        page._queue = [tr_cnhifi]
        page._queue_index = 0
        page.dur_lbl.setText("0:00")
        assert page._effective_duration_ms() == 240_000
        page._on_position_changed(65_000)
        assert page.pos_lbl.text() == "1:05"
        assert page.dur_lbl.text() == "4:00"
        assert page.pos_slider.value() > 0

        # 5) Lyrics empty state clears "正在匹配同步歌词…" -> "纯音乐 / 暂无匹配歌词" AND passes proxy
        seen_proxies: list[str | None] = []

        def _fake_fetch_lyrics(title, artist, *, source="", rid="", timeout=4.0, proxy=None):
            seen_proxies.append(proxy)
            return []

        monkeypatch.setattr(PM, "fetch_lyrics_for_track", _fake_fetch_lyrics)
        page._queue = [PM._MusicQueueTrack(track_id="qq:inst1", title="纯音乐曲", artist="乐团", source="qq")]
        page._queue_index = 0
        page._lyrics_loading = True
        page._set_lyrics_lines([])
        assert page.lrc_list.item(0).text() == "正在匹配同步歌词…"
        page._fetch_online_lyrics_if_needed(0, page._queue[0])
        assert _wait_until(lambda: not page._lyrics_loading and page.lrc_list.item(0).text() == "纯音乐 / 暂无匹配歌词")
        assert seen_proxies == ["http://127.0.0.1:7890"]

        # 6) Interactive lyrics stage: click-to-seek, offset +/-0.5s, bilingual toggle, export .lrc
        sample_lrc = [
            LrcLine(time_ms=10_000, text="Hello World\n你好世界"),
            LrcLine(time_ms=25_000, text="Second Line\n第二行"),
        ]
        page._set_lyrics_lines(sample_lrc)
        page._shift_lyrics_offset(500)
        assert page._lrc_offset_ms == 500
        assert page.lrc_offset_lbl.text() == "+0.5s"
        page._on_lyric_item_clicked(page.lrc_list.item(1))
        assert fake_mp.seeks[-1] == 25_500

        page._toggle_lyrics_bilingual(False)
        assert page.lrc_list.item(0).text() == "Hello World"
        page._toggle_lyrics_bilingual(True)
        assert "你好世界" in page.lrc_list.item(0).text()

        exported_lrc = page.export_current_lyrics(tmp_path / "out.lrc")
        assert exported_lrc is not None and exported_lrc.exists()
        lrc_txt = exported_lrc.read_text(encoding="utf-8")
        assert "[00:10.50]Hello World" in lrc_txt and "你好世界" in lrc_txt

        # 7) Custom Playlists UI toolbar
        pl = page.create_user_playlist("试音收藏")
        assert pl is not None
        assert page.add_current_track_to_playlist(pl["id"]) is True
        assert page.fav_list.count() == 1
        assert page.delete_selected_playlist() is True
    finally:
        page.shutdown()


def test_cnhifi_full_album_lazy_queue_and_cue_virtual_playback(tmp_path: Path, monkeypatch) -> None:
    _app, PM, page, _host, _out_dir, _admitted, _toasts = _make_music_page(tmp_path, monkeypatch)
    try:
        # 1) Full-album CNHiFi lazy queue + dual-pinned prefetch + auto-advance lazy resolve
        prefetch_calls: list[dict] = []
        resolve_calls: list[dict] = []

        monkeypatch.setattr(
            page.cnhifi_page,
            "_spawn_prefetch_next",
            lambda detail, cur_idx, **kw: prefetch_calls.append({"idx": cur_idx, **kw}),
        )

        def _fake_resolve_lazy(cnhifi_ref, detail=None, *, preferred_platforms=(), extra_keep_paths=(), stop=None):
            resolve_calls.append({"ref": dict(cnhifi_ref), "keep": tuple(extra_keep_paths)})
            return (
                detail,
                {
                    "ok": True,
                    "stream_url": "http://127.0.0.1:49998/track2",
                    "local_path": str(tmp_path / "track2.flac"),
                    "title": "02. Track Two",
                },
            )

        monkeypatch.setattr(page.cnhifi_page, "resolve_lazy_track", _fake_resolve_lazy)
        started_urls: list[str] = []
        monkeypatch.setattr(
            page,
            "_start_media_source",
            lambda qurl, **kw: started_urls.append(qurl.toString() if hasattr(qurl, "toString") else str(qurl)),
        )

        album_detail = SimpleNamespace(
            item_id="888",
            title="民歌蔡琴",
            artist="蔡琴",
            source_url="https://hires.cnhifi.net/show/?id=888",
            cover_url="",
            spec_badge="FLAC 96kHz/24bit",
            tracks=("01. Track One", "02. Track Two", "03. Track Three"),
        )
        t1_local = str(tmp_path / "track1.flac")
        Path(t1_local).write_bytes(b"fLaC" + b"\x01" * 1024)
        (tmp_path / "track2.flac").write_bytes(b"fLaC" + b"\x02" * 1024)

        page._on_cnhifi_play_stream(
            {
                "url": "http://127.0.0.1:49998/track1",
                "title": "01. Track One",
                "artist": "蔡琴",
                "album": "民歌蔡琴",
                "spec_badge": "FLAC 96kHz/24bit",
                "track_index": 0,
                "album_detail": album_detail,
                "album_tracks": ["01. Track One", "02. Track Two", "03. Track Three"],
                "raw_local_path": t1_local,
                "cnhifi_ref": {"album_url": "https://hires.cnhifi.net/show/?id=888", "item_id": "888", "track_index": 0},
            }
        )
        assert len(page._queue) == 3
        assert page._queue_index == 0
        assert page._queue[1].url == ""  # lazy unresolved track
        assert page._queue[1].cnhifi_ref["track_index"] == 1
        assert started_urls[-1] == "http://127.0.0.1:49998/track1"

        # Advance to track 1 -> lazily resolves track 1 with track 0 pinned, then prefetches track 2!
        page._play_queue_index(1)
        assert _wait_until(lambda: len(resolve_calls) == 1 and len(started_urls) >= 2, timeout_s=4.0)
        assert resolve_calls[0]["ref"]["track_index"] == 1
        assert t1_local in resolve_calls[0]["keep"]
        assert started_urls[-1] == "http://127.0.0.1:49998/track2"
        assert prefetch_calls and prefetch_calls[-1]["idx"] == 2

        # 2) Virtual CUE chapter playback: relative progress, cue_split_btn visibility & end_ms auto-advance
        img_audio = tmp_path / "image.flac"
        img_audio.write_bytes(b"fLaC" + b"\x00" * 1024)
        cue_p = tmp_path / "image.cue"
        cue_p.write_text('FILE "image.flac" WAVE\nTRACK 01 AUDIO\nTITLE "Ch1"\nINDEX 01 00:00:00\n', encoding="utf-8")

        class _CueFakePlayer:
            def __init__(self):
                self.pos = 0
                self.seeks: list[int] = []

            def duration(self):
                return 300_000

            def position(self):
                return self.pos

            def setPosition(self, ms: int):
                self.pos = ms
                self.seeks.append(ms)

            def stop(self):
                pass

        cue_mp = _CueFakePlayer()
        page._player = cue_mp
        page._queue = [
            PM._MusicQueueTrack(
                track_id="cue:1",
                title="Ch1",
                artist="A",
                source="local",
                local_path=str(img_audio),
                duration_s=60,
                cue_path=str(cue_p),
                cue_start_ms=60_000,
                cue_end_ms=120_000,
                cue_track_index=1,
            ),
            PM._MusicQueueTrack(
                track_id="cue:2",
                title="Ch2",
                artist="A",
                source="local",
                local_path=str(img_audio),
                duration_s=60,
                cue_path=str(cue_p),
                cue_start_ms=120_000,
                cue_end_ms=180_000,
                cue_track_index=2,
            ),
        ]
        page._queue_index = 0
        page._cue_advance_guard = None
        page._awaiting_media_load = False
        page._playing_flag = True
        page._user_paused_or_stopped = False
        page.dur_lbl.setText("0:00")
        page._update_now_playing_metadata(page._queue[0])
        assert not page.cue_split_btn.isHidden()

        # Chapter-relative progress: abs 90s inside [60s, 120s] -> displays 0:30 / 1:00
        page._on_position_changed(90_000)
        assert page.pos_lbl.text() == "0:30"
        assert page.dur_lbl.text() == "1:00"

        # Reaching end_ms triggers auto-advance to chapter 2
        advanced_to: list[int] = []
        monkeypatch.setattr(page, "_play_queue_index", lambda i: advanced_to.append(i))
        page._on_position_changed(120_100)
        assert advanced_to == [1]
    finally:
        page.shutdown()


# ---------------------------------------------------------------------------
# 10. page_cnhifi: generation counter cancellation & zero-disk-IO cover peek
# ---------------------------------------------------------------------------

def test_cnhifi_page_generation_cancellation_and_zero_disk_io_cover_peek(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtGui import QImage, QPixmap
    from PySide6.QtWidgets import QApplication
    from cozone.gui.studio import page_cnhifi as PC

    _app = QApplication.instance() or QApplication([])
    cache_dir = tmp_path / "cover_cache"
    cache = PC._CnHifiCoverCache(cache_dir)

    # Write a real PNG on disk under cache key WITHOUT putting into RAM
    img = QImage(32, 32, QImage.Format_ARGB32)
    img.fill(0xFF445566)
    url = "https://example.com/album_cover.png"
    disk_path = cache._disk_path(url)
    assert disk_path is not None
    disk_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(disk_path), "PNG")
    assert disk_path.exists()

    # peek() MUST NOT hit disk (returns None while only on disk!)
    assert cache.peek(url) is None

    # Background worker reads disk bytes -> decode QPixmap -> put() populates RAM -> peek() hits RAM!
    raw = cache.load_disk_bytes(url)
    assert raw is not None and len(raw) > 0
    pix = QPixmap()
    assert pix.loadFromData(raw)
    cache.put(url, pix)
    assert cache.peek(url) is not None

    # Monotonic _browse_gen & _detail_gen suppress stale responses
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path / "cnhifi_app")
    (tmp_path / "cnhifi_app").mkdir(parents=True, exist_ok=True)
    host = SimpleNamespace(
        s=SimpleNamespace(out_dir=str(tmp_path / "dl"), proxy_for=lambda _k: ""),
        admit_text=lambda _t: None,
        toast_requested=SimpleNamespace(emit=lambda _m: None),
    )
    page = PC.CnHifiStandalonePage(host)
    try:
        # Hold callbacks to simulate out-of-order completion
        captured: list[tuple[int, object]] = []

        def _fake_spawn(fn, on_done, *, abandon=False):
            wk = SimpleNamespace(cancel=lambda: None, cancelled=False)
            captured.append((page._browse_gen, on_done))
            return wk

        monkeypatch.setattr(page, "_spawn_worker", _fake_spawn)
        page._browse_live_async("latest", page=1)
        gen1, done1 = captured[-1]
        page._browse_live_async("dsd", page=2)
        gen2, done2 = captured[-1]
        assert gen2 > gen1

        # Deliver newer response first, then stale response -> stale MUST NOT overwrite!
        new_item = SimpleNamespace(item_id="NEW2", title="New DSD Album", artist="Art2", cover_url="", source_url="")
        stale_item = SimpleNamespace(item_id="OLD1", title="Stale Album", artist="Art1", cover_url="", source_url="")
        done2([new_item], None)
        assert page.album_model.rowCount() >= 1 and page.album_model.item_at(0).item_id == "NEW2"
        done1([stale_item], None)
        assert page.album_model.item_at(0).item_id == "NEW2"
    finally:
        page.shutdown()
