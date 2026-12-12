"""Regression tests for Track 3 audit fixes (base downloader, HLS/MSE, sniff probe, discovery, scheduler)."""
from __future__ import annotations

import base64
from dataclasses import replace
import io
import json
import logging
import os
import sys
import threading
import time

import pytest
import requests

from cozone.core import login_guard as LG
from cozone.core import media_admission as MA
from cozone.core import media_discovery as MD
from cozone.core import media_sniff_probe as MP
from cozone.core import media_transport as MT
from cozone.core import mse_recorder as MR_REC
from cozone.core import mse_remux as MR_MUX
from cozone.core import range_scheduler as RS
from cozone.core import scheduler as S
from cozone.core.errors import ErrorKind, LocalError, RateLimitedError, UnsupportedError
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base
from cozone.engines import media_streams as MS
from tests.site_server import SiteServer, rewrite_transport


# ====================================================================== 1. base.py
def test_load_cookiejar_loads_httponly_cookies_and_sends_them(og_tmp):
    future = int(time.time() + 86400 * 30)
    lines = [
        "# Netscape HTTP Cookie File",
        "",
        f"#HttpOnly_.baidu.com\tTRUE\t/\tTRUE\t{future}\tBDUSS\tbduss-secret",
        "#HttpOnly_.baidu.com\tTRUE\t/\tTRUE\t0\tSTOKEN\tstoken-session",
        f"#httponly_.quark.cn\tTRUE\t/\tTRUE\t{future}\t__pus\tpus-val",
        "#httponly_.quark.cn\tTRUE\t/\tTRUE\t0\t__puus\tpuus-session",
        f".baidu.com\tTRUE\t/\tFALSE\t{future}\tPLAIN\tplain-val",
    ]
    cookie_file = og_tmp / "cookies.txt"
    cookie_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    spec = TaskSpec(url="https://pan.baidu.com/", platform="baidu", kind="single",
                    out_dir=str(og_tmp), cookies={"file": str(cookie_file)}, options=TaskOptions())
    jar = base.load_cookiejar(spec)
    assert jar is not None
    by_name = {ck.name: ck for ck in jar}
    assert set(by_name) == {"BDUSS", "STOKEN", "__pus", "__puus", "PLAIN"}
    for ho_name in ("BDUSS", "STOKEN", "__pus", "__puus"):
        assert by_name[ho_name].has_nonstandard_attr("HttpOnly")
        assert by_name[ho_name].get_nonstandard_attr("HttpOnly") is None
    assert not by_name["PLAIN"].has_nonstandard_attr("HttpOnly")
    assert by_name["STOKEN"].expires is None and by_name["STOKEN"].discard
    assert by_name["__puus"].expires is None and by_name["__puus"].discard

    session = base.make_session(spec)
    baidu_hdr = session.prepare_request(requests.Request("GET", "https://pan.baidu.com/api")).headers.get("Cookie", "")
    assert "BDUSS=bduss-secret" in baidu_hdr
    assert "STOKEN=stoken-session" in baidu_hdr
    assert "PLAIN=plain-val" in baidu_hdr
    quark_hdr = session.prepare_request(requests.Request("GET", "https://drive.quark.cn/api")).headers.get("Cookie", "")
    assert "__pus=pus-val" in quark_hdr
    assert "__puus=puus-session" in quark_hdr


@pytest.mark.parametrize("status,retry_after", [(429, 7), (503, 5)])
def test_fetch_honors_retry_after_on_http_error(tmp_path, monkeypatch, status, retry_after):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    seen_retry_after = []
    monkeypatch.setattr(base, "_retry_sleep", lambda attempt, ra=None: seen_retry_after.append(ra))

    calls = {"n": 0}
    payload = b"hello-retry-after-body" * 64

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return status, {"Retry-After": str(retry_after)}, b"slow down"
        return 200, {"Content-Type": "application/octet-stream"}, payload

    with SiteServer() as server:
        server.add("cdn.test", "/file.bin", handler)
        spec = TaskSpec(url="https://example.com/", platform="bilibili", kind="single",
                        out_dir=str(tmp_path), options=TaskOptions(file_workers=1, chunks=1, timeout=10, sleep=0))
        dl = base.MediaDownloader(spec, Emitter(io.StringIO()))
        target = tmp_path / "file.bin"
        dl.fetch(server.url("cdn.test", "/file.bin"), target)
        dl.pool.shutdown(wait=True)
        assert target.read_bytes() == payload
        assert seen_retry_after == [float(retry_after)]


def test_chunk_honors_retry_after_on_429(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base.MediaDownloader, "CHUNK_MIN", 1024)
    seen_retry_after = []
    monkeypatch.setattr(base, "_retry_sleep", lambda attempt, ra=None: seen_retry_after.append(ra))

    payload = os.urandom(16 * 1024)
    failed_once = {"done": False}

    class _ChunkRetrySession:
        def get(self, url, *, headers=None, stream=False, timeout=None):
            rng = (headers or {}).get("Range", "bytes=0-")
            spec = rng.split("=", 1)[1]
            start_s, _, end_s = spec.partition("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(payload) - 1
            end = min(end, len(payload) - 1)
            resp = requests.Response()
            resp.url = url
            resp._content_consumed = True
            if end_s and not failed_once["done"]:
                failed_once["done"] = True
                resp.status_code = 429
                resp.headers["Retry-After"] = "9"
                resp._content = b"rate limited"
                return resp
            resp.status_code = 206
            resp.headers["Content-Range"] = f"bytes {start}-{end}/{len(payload)}"
            resp._content = payload[start:end + 1]
            return resp

    spec = TaskSpec(url="https://example.com/", platform="bilibili", kind="single",
                    out_dir=str(tmp_path), options=TaskOptions(file_workers=1, chunks=2, timeout=10, sleep=0))
    dl = base.MediaDownloader(spec, Emitter(io.StringIO()))
    dl.session = _ChunkRetrySession()
    target = tmp_path / "chunked.bin"
    dl.fetch("https://cdn.test/chunked.bin", target)
    dl.pool.shutdown(wait=True)
    assert target.read_bytes() == payload
    assert 9.0 in seen_retry_after


def test_link_refresher_tuple_updates_url_and_headers_without_breaking_str(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    payload = b"fresh-token-payload" * 32
    seen_requests = []

    class _RefreshSession:
        def get(self, url, *, headers=None, stream=False, timeout=None):
            hdr = dict(headers or {})
            seen_requests.append((url, hdr))
            resp = requests.Response()
            resp.url = url
            resp._content_consumed = True
            if url.endswith("/old.bin"):
                resp.status_code = 403
                resp._content = b"expired"
                return resp
            if url.endswith("/new.bin") and hdr.get("Authorization") != "Bearer fresh-token":
                resp.status_code = 403
                resp._content = b"bad auth"
                return resp
            resp.status_code = 200
            resp.headers["Content-Length"] = str(len(payload))
            resp._content = payload
            return resp

    spec = TaskSpec(url="https://example.com/", platform="bilibili", kind="single",
                    out_dir=str(tmp_path), options=TaskOptions(file_workers=1, chunks=1, timeout=10, sleep=0))
    dl = base.MediaDownloader(spec, Emitter(io.StringIO()))
    dl.session = _RefreshSession()
    orig_headers = {"Authorization": "Bearer expired", "X-Keep": "yes"}
    target = tmp_path / "tuple.bin"
    dl.fetch("https://cdn.test/old.bin", target, headers=orig_headers,
             refresh=lambda: ("https://cdn.test/new.bin", {"Authorization": "Bearer fresh-token", "X-Extra": "ok"}))
    dl.pool.shutdown(wait=True)
    assert target.read_bytes() == payload
    assert orig_headers == {"Authorization": "Bearer expired", "X-Keep": "yes"}  # caller dict untouched
    assert seen_requests[-1][0] == "https://cdn.test/new.bin"
    assert seen_requests[-1][1].get("Authorization") == "Bearer fresh-token"
    assert seen_requests[-1][1].get("X-Extra") == "ok"
    assert seen_requests[-1][1].get("X-Keep") == "yes"

    # str return remains 100% compatible
    dl2 = base.MediaDownloader(spec, Emitter(io.StringIO()))
    dl2.session = _RefreshSession()
    target2 = tmp_path / "str.bin"
    dl2.fetch("https://cdn.test/old.bin", target2, refresh=lambda: "https://cdn.test/plain.bin")
    dl2.pool.shutdown(wait=True)
    assert target2.read_bytes() == payload


# ====================================================================== 2. media_streams.py
def test_local_hls_playlist_emits_derived_iv_for_every_segment(tmp_path):
    body = (
        "#EXTM3U\n"
        "#EXT-X-TARGETDURATION:2\n"
        "#EXT-X-MEDIA-SEQUENCE:10\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="k.bin"\n'
        "#EXTINF:1.0,\nseg0.ts\n"
        "#EXTINF:1.0,\nseg1.ts\n"
        "#EXTINF:1.0,\nseg2.ts\n"
        "#EXT-X-ENDLIST\n"
    )
    plan = MS.parse_hls_media(body, "https://media.example.test/hls/index.m3u8")
    track = plan.tracks[0]
    key = track.keys[0]
    m3u8 = MS._local_hls_playlist(tmp_path, 0, track, {key: "key0-0.bin"}).read_text(encoding="utf-8")
    key_lines = [line for line in m3u8.splitlines() if line.startswith("#EXT-X-KEY:")]
    assert key_lines == [
        f'#EXT-X-KEY:METHOD=AES-128,URI="key0-0.bin",IV=0x{(10).to_bytes(16, "big").hex()}',
        f'#EXT-X-KEY:METHOD=AES-128,URI="key0-0.bin",IV=0x{(11).to_bytes(16, "big").hex()}',
        f'#EXT-X-KEY:METHOD=AES-128,URI="key0-0.bin",IV=0x{(12).to_bytes(16, "big").hex()}',
    ]


def test_ext_x_map_key_ordering_unencrypted_and_encrypted_init(tmp_path):
    # Case 1: unencrypted init section BEFORE EXT-X-KEY
    unenc_init_body = (
        "#EXTM3U\n"
        "#EXT-X-TARGETDURATION:2\n"
        "#EXT-X-MEDIA-SEQUENCE:5\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        '#EXT-X-KEY:METHOD=AES-128,URI="seg.key"\n'
        "#EXTINF:1.0,\nseg0.m4s\n"
        "#EXTINF:1.0,\nseg1.m4s\n"
        "#EXT-X-ENDLIST\n"
    )
    track1 = MS.parse_hls_media(unenc_init_body, "https://media.example.test/hls/index.m3u8").tracks[0]
    assert track1.init_key is None
    lines1 = MS._local_hls_playlist(tmp_path, 0, track1, {track1.keys[0]: "key0-0.bin"}).read_text("utf-8").splitlines()
    map_idx = next(i for i, ln in enumerate(lines1) if ln.startswith("#EXT-X-MAP:"))
    key_idx = next(i for i, ln in enumerate(lines1) if ln.startswith("#EXT-X-KEY:"))
    assert map_idx < key_idx

    # Case 2: encrypted init section with its own key distinct from segment key
    enc_init_body = (
        "#EXTM3U\n"
        "#EXT-X-TARGETDURATION:2\n"
        "#EXT-X-MEDIA-SEQUENCE:3\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="init.key",IV=0x00000000000000000000000000000001\n'
        '#EXT-X-MAP:URI="init.mp4"\n'
        '#EXT-X-KEY:METHOD=AES-128,URI="seg.key"\n'
        "#EXTINF:1.0,\nseg0.m4s\n"
        "#EXTINF:1.0,\nseg1.m4s\n"
        "#EXT-X-ENDLIST\n"
    )
    track2 = MS.parse_hls_media(enc_init_body, "https://media.example.test/hls/index.m3u8").tracks[0]
    assert track2.init_key == MS.KeySpec("https://media.example.test/hls/init.key", (1).to_bytes(16, "big"))
    key_files = {track2.init_key: "key1-0.bin", track2.keys[0]: "key1-1.bin"}
    lines2 = MS._local_hls_playlist(tmp_path, 1, track2, key_files).read_text("utf-8").splitlines()
    init_key_idx = next(i for i, ln in enumerate(lines2) if 'URI="key1-0.bin"' in ln)
    map_idx2 = next(i for i, ln in enumerate(lines2) if ln.startswith("#EXT-X-MAP:"))
    seg_key_idx = next(i for i, ln in enumerate(lines2) if 'URI="key1-1.bin"' in ln)
    assert init_key_idx < map_idx2 < seg_key_idx


def test_media_streams_engine_translates_transport_and_local_errors(tmp_path, monkeypatch):
    cand = MD.make_candidate("https://media.example.test/v/index.m3u8", kind="hls",
                             source_url="https://media.example.test/", evidence=("dom:video",))
    spec = MA.create_media_spec(cand, str(tmp_path), selected=True, ffmpeg="ffmpeg")

    def run_with(exc):
        monkeypatch.setattr(MS, "download_stream", lambda *a, **kw: (_ for _ in ()).throw(exc))
        em = Emitter(io.StringIO())
        MS.MediaStreamsEngine().run(spec, em)
        return em

    with pytest.raises(LocalError) as exc_local:
        run_with(MT.MediaLocalError("no space", local="disk"))
    assert exc_local.value.local == "disk"

    with pytest.raises(UnsupportedError) as exc_clean:
        run_with(MT.MediaCleanupError("stuck", ownership={"pid": 42}))
    assert getattr(exc_clean.value, "cleanup_uncertain", False) is True
    assert exc_clean.value.ownership == {"pid": 42}

    with pytest.raises(UnsupportedError):
        run_with(MT.MediaTransportError("HTTP 403 forbidden"))

    with pytest.raises(UnsupportedError):
        run_with(MT.MediaTransportError("HTTP 404 not found"))

    with pytest.raises(RateLimitedError):
        run_with(MT.MediaTransportError("HTTP 429 too many requests"))

    em_skip = run_with(FileExistsError("exists"))
    assert em_skip.skip == 1 and em_skip.fail == 0


# ====================================================================== 3. MSE recorder / remux / browser
def _mp4_box(kind: bytes, payload: bytes) -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def _fmp4_init(pad: int = 5000, tag: bytes = b"\x00") -> bytes:
    return _mp4_box(b"ftyp", b"isom" + b"\x00" * 8) + _mp4_box(b"moov", tag * pad)


def _fmp4_media(tag: bytes = b"m", pad: int = 2000) -> bytes:
    return _mp4_box(b"moof", tag * 16) + _mp4_box(b"mdat", tag * pad)


def test_mse_recorder_preserves_trailing_media_and_exact_init_match():
    rec = MR_REC.MSERecorder()
    init = _fmp4_init(5000)
    media1 = _fmp4_media(b"1", 2000)
    media2 = _fmp4_media(b"2", 2000)
    # Combined init + media in one append: both must be kept.
    assert rec.append("v", "video/mp4", init + media1)
    # Repeated init + trailing media: strip duplicate init, still append media2!
    assert rec.append("v", "video/mp4", init + media2)
    # Exact-match check: a shorter init that is a prefix of last_init must NOT be falsely treated as duplicate.
    rec2 = MR_REC.MSERecorder()
    long_init = _fmp4_init(5000) + _mp4_box(b"free", b"x" * 100)
    short_init = _fmp4_init(5000)
    assert long_init.startswith(short_init) and len(short_init) < len(long_init)
    assert rec2.append("v", "video/mp4", long_init)
    assert rec2.append("v", "video/mp4", short_init)  # new run, NOT dropped as prefix duplicate
    assert len(rec2.tracks["v"].runs) == 2

    res = rec.finish()
    assert len(res) == 1
    assert res[0].data == init + media1 + media2


def test_mse_recorder_keeps_per_run_mime_after_change_type():
    rec = MR_REC.MSERecorder()
    mp4_init, mp4_media = _fmp4_init(5000), _fmp4_media(b"a", 12000)
    rec.append("v", "video/mp4", mp4_init)
    rec.append("v", "video/mp4", mp4_media)
    rec.change_type("v", "video/webm")
    webm_init = b"\x1a\x45\xdf\xa3\x84\x00\x00\x00\x00\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff"
    webm_cluster = b"\x1f\x43\xb6\x75" + (5000 | 0x4000).to_bytes(2, "big") + b"w" * 5000
    rec.append("v", "video/webm", webm_init + webm_cluster)
    res = rec.finish()
    assert len(res) == 1
    # Larger MP4 run wins and must keep its own video/mp4 MIME & .mp4 extension!
    assert res[0].mime == "video/mp4"
    assert res[0].extension == "mp4"
    assert res[0].data == mp4_init + mp4_media


def test_mse_remux_hardened_args_case_insensitive_mime_and_cancel(tmp_path, monkeypatch):
    assert MR_MUX._is_video("VIDEO/MP4; codecs=avc1")
    assert MR_MUX._is_audio("AUDIO/MP4; codecs=mp4a")
    assert not MR_MUX._is_video("VIDEO/WEBM")
    assert not MR_MUX._is_audio("AUDIO/WEBM")

    # Capture FFmpeg argv for dual-track merge and verify hardening flags precede EVERY -i
    seen_cmds = []

    class _FakeProc:
        returncode = 0

        def __init__(self, cmd, **kw):
            cmd_list = list(cmd)
            if "-f" in cmd_list and "null" in cmd_list:
                stderr_fh = kw.get("stderr")
                if stderr_fh is not None:
                    stderr_fh.write(b"  Stream #0:0: Video: h264\n  Stream #0:1: Audio: aac\n")
                    stderr_fh.flush()
            else:
                seen_cmds.append(cmd_list)
                MR_MUX.Path(cmd_list[-1]).write_bytes(
                    b"\x00\x00\x00\x10ftypisom\x00\x00\x02\x00"
                    b"\x00\x00\x00\x10moov\x00\x00\x00\x00\x00\x00\x00\x00"
                )

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(MR_MUX.subprocess, "Popen", _FakeProc)
    tracks = [
        MR_REC.TrackResult("v", "VIDEO/MP4", "mp4", b"vdata" * 100, False),
        MR_REC.TrackResult("a", "AUDIO/MP4", "m4a", b"adata" * 100, False),
    ]
    out = MR_MUX.remux_recordings(tracks, tmp_path, ffmpeg="fake-ffmpeg")
    assert len(out) == 1 and out[0].name == "recording.mp4"
    assert len(seen_cmds) == 1
    cmd = seen_cmds[0]
    i_positions = [idx for idx, tok in enumerate(cmd) if tok == "-i"]
    assert len(i_positions) == 2
    for pos in i_positions:
        before = cmd[max(0, pos - 6):pos]
        assert "-protocol_whitelist" in before and "file,pipe" in before
        assert "-enable_drefs" in before and "-use_absolute_path" in before

    # Real child cancellation test using a tiny wrapper script that ignores FFmpeg flags and sleeps
    monkeypatch.undo()
    shim = tmp_path / "slow_ffmpeg.cmd"
    shim.write_text(f'@echo off\r\n"{sys.executable}" -c "import time; time.sleep(10)"\r\n', encoding="utf-8")
    started = time.monotonic()
    cancel_after = started + 0.15
    with pytest.raises(RuntimeError, match="取消"):
        MR_MUX._run(str(shim), ["-i", "dummy"], tmp_path,
                    cancel=lambda: time.monotonic() >= cancel_after, timeout=10.0)
    assert time.monotonic() - started < 4.0


def test_mse_capture_browser_change_type_and_nonblocking_remux(request, tmp_path, monkeypatch):
    from PySide6.QtCore import QTimer
    from cozone.gui import media_capture_browser as B
    from tests import qt_helpers

    app = qt_helpers.qapp(request)
    widget = B.MediaCaptureBrowser()
    try:
        widget._active = True
        widget._mse_token = "tok"
        widget._mse_recorder = MR_REC.MSERecorder()
        widget._mse_recording = True

        def send(sb, mime, raw):
            msg = B.MSE_PREFIX + json.dumps({"v": 1, "token": "tok", "type": "data",
                                             "sb": sb, "mime": mime,
                                             "data": base64.b64encode(raw).decode("ascii")})
            widget._mse_message(msg)

        send("v", "video/mp4", _fmp4_init(5000) + _fmp4_media(b"a", 4000))
        webm_init = b"\x1a\x45\xdf\xa3\x84\x00\x00\x00\x00\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff"
        webm_cluster = b"\x1f\x43\xb6\x75" + (5000 | 0x4000).to_bytes(2, "big") + b"w" * 5000
        send("v", "video/webm", webm_init + webm_cluster)
        # change_type was invoked when MIME switched from video/mp4 -> video/webm
        assert len(widget._mse_recorder.tracks["v"].runs) == 2
        assert widget._mse_recorder.tracks["v"].runs[0].mime == "video/mp4"
        assert widget._mse_recorder.tracks["v"].runs[1].mime == "video/webm"

        # Non-blocking remux: runs off the Qt GUI thread while GUI timers keep firing!
        main_thread = threading.current_thread()
        remux_threads = []
        ticks = []
        fake_out = tmp_path / "out.mp4"
        fake_out.write_bytes(b"ok")

        def slow_remux(results, out_dir, *, cancel=None, **kw):
            remux_threads.append(threading.current_thread())
            time.sleep(0.15)
            return [fake_out]

        monkeypatch.setattr(MR_MUX, "remux_recordings", slow_remux)
        timer = QTimer(widget)
        timer.timeout.connect(lambda: ticks.append(1))
        timer.start(15)
        saved = []
        widget.recording_saved.connect(saved.append)
        paths = widget.stop_recording()
        timer.stop()
        assert paths == [fake_out] and saved == [[fake_out]]
        assert remux_threads and remux_threads[0] is not main_thread
        assert len(ticks) >= 1, "Qt event loop remained responsive during remux"
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()


# ====================================================================== 4. media_sniff_probe.py
def test_probe_candidates_origin_referer_session_close_and_skip_redacted(monkeypatch):
    seen_calls = []
    closed = {"n": 0}

    def fake_fetch(method, url, *, headers=None, range_header=None):
        seen_calls.append((method, url, dict(headers or {}), range_header))
        return MP.FetchReply(200, {"Content-Length": "50000", "Content-Type": "video/mp4"}, b"", url)

    fake_fetch.close = lambda: closed.__setitem__("n", closed["n"] + 1)
    monkeypatch.setattr(MP, "default_fetcher", lambda **kw: fake_fetch)

    normal = MD.make_candidate("https://cdn.example.test/v.mp4", kind="video",
                               source_url="https://page.example.test:8443/watch/99?token=SECRET#frag")
    redacted = MD.MediaCandidate.from_dict(normal.to_dict(redact=True))
    out = MP.probe_candidates([normal, redacted])
    assert len(seen_calls) == 1
    assert seen_calls[0][1] == "https://cdn.example.test/v.mp4"
    assert seen_calls[0][2].get("Referer") == "https://page.example.test:8443/"
    assert "SECRET" not in seen_calls[0][2].get("Referer", "")
    assert closed["n"] == 1
    assert any(c.redacted for c in out)


@pytest.mark.parametrize("bad_url", [
    "http://127.0.0.1/secret.mp4",
    "http://[::1]/secret.mp4",
    "http://169.254.169.254/latest/meta-data",
    "http://10.0.0.5/internal.mp4",
    "http://192.168.1.10/local.mp4",
    "http://172.16.0.2/priv.mp4",
    "http://[::ffff:127.0.0.1]/mapped.mp4",
    "http://localhost/local.mp4",
    "http://2130706433/int-ip.mp4",
    "file:///etc/passwd",
])
def test_default_fetcher_blocks_ssrf_urls(bad_url):
    fetch = MP.default_fetcher(timeout=2)
    try:
        with pytest.raises(ValueError):
            fetch("HEAD", bad_url)
    finally:
        fetch.close()


def test_default_fetcher_blocks_unsafe_redirects_and_aborts_200_on_range(monkeypatch):
    host = "media.example.test"
    with SiteServer() as server:
        rewrite_transport(monkeypatch, server, [host])
        server.add(host, "/to-loopback", lambda req: (302, {"Location": "http://127.0.0.1/secret"}, b""), method="HEAD")
        server.add(host, "/downgrade", lambda req: (302, {"Location": f"http://{host}/plain.mp4"}, b""), method="HEAD")
        server.add(host, "/loop", lambda req: (302, {"Location": f"https://{host}/loop"}, b""), method="HEAD")
        fetch = MP.default_fetcher(timeout=5)
        try:
            with pytest.raises(ValueError):
                fetch("HEAD", f"https://{host}/to-loopback")
            with pytest.raises(ValueError):
                fetch("HEAD", f"https://{host}/downgrade")
            with pytest.raises(ValueError):
                fetch("HEAD", f"https://{host}/loop")
        finally:
            fetch.close()

    # Server ignores Range: bytes=0-0 and answers 200 OK with a large stream -> must NOT read body!
    iter_called = {"n": 0}

    class _FullBody200:
        status_code = 200
        headers = {"Content-Type": "video/mp4"}
        url = f"https://{host}/ignore-range"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_content(self, chunk_size):
            iter_called["n"] += 1
            yield b"Z" * (512 * 1024)

    monkeypatch.setattr(requests.Session, "request", lambda self, *a, **kw: _FullBody200())
    fetch2 = MP.default_fetcher(timeout=5)
    try:
        reply = fetch2("GET", f"https://{host}/ignore-range", range_header="bytes=0-0")
        assert reply.status == 200
        assert reply.body == b""
        assert iter_called["n"] == 0
    finally:
        fetch2.close()


# ====================================================================== 5. media_discovery & media_admission
def test_merge_candidates_reconciles_duration():
    base_c = MD.make_candidate("https://cdn.example/v.mp4", kind="video", evidence=("dom:video",))
    with_dur = replace(base_c, duration=125.5)
    merged, = MD.merge_candidates([base_c, with_dur])
    assert merged.duration == pytest.approx(125.5)

    conflict_a = replace(base_c, duration=10.0)
    conflict_b = replace(base_c, duration=20.0)
    merged_conflict, = MD.merge_candidates([conflict_a, conflict_b, conflict_a])
    assert merged_conflict.duration is None


def test_discovery_and_admission_extensions_aligned():
    for kind in ("image", "video", "audio", "subtitle", "document"):
        disc = {f".{ext}" for ext in MD._EXTENSIONS[kind]}
        adm = MA._EXTENSIONS[kind]
        assert disc == adm, f"mismatch for kind={kind}: disc-adm={disc - adm}, adm-disc={adm - disc}"
    jpe = MD.make_candidate("https://cdn.example/photo.jpe", evidence=("dom:img",))
    assert jpe is not None and jpe.kind == "image"
    assert MA.candidate_filename(jpe).endswith(".jpe")


# ====================================================================== 6. range_scheduler & scheduler
def test_range_scheduler_slow_marks_catches_stalled_zero_speed_chunk():
    sched = RS.ChunkScheduler.from_plan(30 * 1024 * 1024, 3)
    c0, c1, c2 = sched.claim(), sched.claim(), sched.claim()
    c0.speed, c0.runtime = 0.0, 20.0          # stalled 0 B/s past grace period -> MUST be marked
    c1.speed, c1.runtime = 100_000.0, 20.0    # healthy fast chunk
    c2.speed, c2.runtime = 0.0, 1.0           # newly claimed within grace period -> NOT marked yet
    marks = sched.slow_marks(100.0)
    assert marks == [c0]

    # Even when ALL active chunks are stalled at 0 B/s past grace period, they are marked!
    c1.speed = 0.0
    marks_all = sched.slow_marks(100.0)
    assert c0 in marks_all and c1 in marks_all and c2 not in marks_all


def test_scheduler_finish_keyword_need_verify_triggers_hold(monkeypatch, og_tmp, fresh_appdata):
    sched = S.Scheduler(lambda: (1, {}), lambda st: None, auto_retry=lambda: 0)
    sched.set_paused(True)
    try:
        monkeypatch.setattr(S, "classify_message", lambda msg: ErrorKind.NEED_VERIFY)
        spec = TaskSpec(url="https://www.xiaohongshu.com/user/profile/abc", platform="xiaohongshu",
                        kind="profile", out_dir=str(og_tmp), options=TaskOptions())
        st = sched.add(spec)
        st.status = S.RUNNING
        sched._finish(st, ["custom-verify-challenge"], False, kind=None)
        assert st.status == S.NEED_VERIFY
        assert LG.held("xiaohongshu") is not None
    finally:
        sched.shutdown()


def test_scheduler_rate_limit_uses_rate_label_not_raw_sites_prefix(og_tmp, fresh_appdata, caplog):
    sched = S.Scheduler(lambda: (1, {}), lambda st: None, auto_retry=lambda: 0)
    sched.set_paused(True)
    try:
        spec = TaskSpec(url="https://cdn.example.test/video.mp4", platform="sites",
                        kind="single", out_dir=str(og_tmp), options=TaskOptions())
        st = sched.add(spec)
        st.status = S.RUNNING
        with caplog.at_level(logging.WARNING, logger="cozone.scheduler"):
            sched._rate_limit_wait(st, 60.0, cut=True)
            assert "example.test" in st.message
            assert "sites:" not in st.message
            sched._rate_limit_wait(st, 120.0, cut=False)
            sched._finish(st, ["HTTP 429"], False, kind=ErrorKind.RATE_LIMITED)
        logged = "\n".join(rec.getMessage() for rec in caplog.records)
        task_logs = "\n".join(line for _, _, line in st.logs)
        assert "example.test" in logged
        assert "sites:" not in logged
        assert "sites:" not in task_logs
    finally:
        sched.shutdown()


def test_scheduler_pause_rechecks_task_identity_under_lock(og_tmp, fresh_appdata):
    sched = S.Scheduler(lambda: (1, {}), lambda st: None, auto_retry=lambda: 0)
    sched.set_paused(True)
    real_lock = sched._lock
    try:
        spec = TaskSpec(url="https://example.com/a", platform="sites", kind="single",
                        out_dir=str(og_tmp), options=TaskOptions())
        st = sched.add(spec)
        raced = {"done": False}

        class _RacingLock:
            def __enter__(self):
                real_lock.acquire()
                if not raced["done"]:
                    raced["done"] = True
                    # Simulate task deletion/eviction between unlocked .get() and acquiring _lock
                    dict.pop(sched.tasks, st.id, None)
                return self

            def __exit__(self, *args):
                real_lock.release()
                return False

        sched._lock = _RacingLock()
        assert sched.pause(st.id) is False
        assert st.status == S.QUEUED  # evicted TaskState was NOT mutated
    finally:
        sched._lock = real_lock
        sched.shutdown()
