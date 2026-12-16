"""v1.1.7 R06 TDD suite: Baidu Netdisk anti-ban governor, single-connection streaming & 60s circuit breaker."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import zipfile

import pytest

from cozone.core import music_stream_bridge as MSB
from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack
from cozone.engines.netdisk import NetdiskFile


@pytest.fixture(autouse=True)
def _clean_antiban_state():
    """Ensure every test starts and ends with clean cooldown, session cache, and pacing state."""
    MSB.reset_netdisk_antiban_state()
    MSB.clear_chunk_buffer_cache()
    yield
    MSB.reset_netdisk_antiban_state()
    MSB.clear_chunk_buffer_cache()


def _make_stored_zip(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


class _RecordingRangeServer:
    """Thread-safe local HTTP Range server recording concurrency, request ranges, and hit counts."""

    def __init__(
        self,
        payload: bytes,
        *,
        status_override: int | None = None,
        error_body: bytes = b"",
        content_type: str = "application/octet-stream",
        delay_s: float = 0.0,
    ) -> None:
        self.payload = payload
        self.status_override = status_override
        self.error_body = error_body
        self.content_type = content_type
        self.delay_s = delay_s
        self.requests: list[dict[str, object]] = []
        self.inflight = 0
        self.peak_inflight = 0
        self._lock = threading.Lock()
        self._srv: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    def __enter__(self) -> "_RecordingRangeServer":
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):  # noqa: N802
                rng = self.headers.get("Range", "")
                with outer._lock:
                    outer.inflight += 1
                    if outer.inflight > outer.peak_inflight:
                        outer.peak_inflight = outer.inflight
                    outer.requests.append({"path": self.path, "range": rng})
                try:
                    if outer.delay_s > 0:
                        time.sleep(outer.delay_s)
                    if outer.status_override is not None:
                        self.send_response(outer.status_override)
                        self.send_header("Content-Type", outer.content_type)
                        self.send_header("Content-Length", str(len(outer.error_body)))
                        self.end_headers()
                        if outer.error_body:
                            self.wfile.write(outer.error_body)
                        return
                    total = len(outer.payload)
                    if rng.startswith("bytes="):
                        spec = rng[6:].strip()
                        if spec.startswith("-"):
                            start = max(0, total - int(spec[1:]))
                            end = total - 1
                        else:
                            s_p, e_p = spec.split("-", 1)
                            start = int(s_p)
                            end = min(int(e_p) if e_p else total - 1, total - 1)
                        chunk = outer.payload[start : end + 1]
                        self.send_response(206)
                        self.send_header("Content-Type", outer.content_type)
                        self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.send_header("Accept-Ranges", "bytes")
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", outer.content_type)
                    self.send_header("Content-Length", str(total))
                    self.end_headers()
                    self.wfile.write(outer.payload)
                finally:
                    with outer._lock:
                        outer.inflight -= 1

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()

    def url(self, path: str = "/album.zip") -> str:
        return f"http://127.0.0.1:{self.port}{path}"


# ---------------------------------------------------------------------------
# 1. Single-Connection Gentle Sequential Streaming (max_workers == 1)
# ---------------------------------------------------------------------------


def test_netdisk_host_detection_and_forced_single_worker():
    host_cases = [
        ("https://pan.baidu.com/s/1abc?pwd=1234", "baidu"),
        ("https://d.pcs.baidu.com/rest/2.0/pcs/file?method=locatedownload", "baidu"),
        ("https://allall01.baidupcs.com/file/abc123?sign=xyz", "baidu"),
        ("https://qdall01.baidupcs.com/file/def456", "baidu"),
        ("https://pan.quark.cn/s/9876543210ab", "quark"),
        ("https://dl-pc-zb.quark.cn/download/file.flac", "quark"),
        ("https://115.com/s/sw3abcd1234", "115"),
        ("https://cdnfdfs.115cdn.com/file/master.zip", "115"),
        ("https://www.aliyundrive.com/s/abc123", "aliyun"),
        ("https://www.alipan.com/s/xyz789", "aliyun"),
        ("https://cn-beijing-data.aliyundrive.net/dl/track.flac", "aliyun"),
        ("https://www.123pan.com/s/demo-123", "pan123"),
        ("https://vip.123pan.cn/12345/album.zip", "pan123"),
        ("https://www.123684.com/s/demo", "pan123"),
    ]
    for url, expected in host_cases:
        assert MSB.infer_netdisk_provider_from_url(url) == expected, url
        assert MSB.effective_netdisk_max_workers([url], requested_workers=16) == 1, url
        assert MSB.effective_netdisk_max_workers([url], requested_workers=4) == 1, url

    # Explicit provider forces max_workers=1 even on local loopback/CDN proxy URLs
    for prov in ("baidu", "quark", "115", "aliyun", "pan123"):
        assert MSB.effective_netdisk_max_workers(["http://127.0.0.1:9999/f.zip"], provider=prov, requested_workers=16) == 1

    # Generic non-netdisk mirrors preserve multi-worker capability
    assert MSB.infer_netdisk_provider_from_url("http://127.0.0.1:8080/album.zip") == ""
    assert MSB.effective_netdisk_max_workers(["http://127.0.0.1:8080/album.zip"], requested_workers=8) == 8


def test_baidu_stream_enforces_single_connection_and_gentle_2_to_4mb_reads(tmp_path: Path, monkeypatch):
    # ~9.5 MiB track triggers multiple gentle sequential Range reads (> 4 MiB)
    track_bytes = b"fLaC" + (b"\x5a\xa5\x3c\xc3" * (2_490_000))  # ~9.96 MB
    zip_bytes = _make_stored_zip([("01. Symphony.flac", track_bytes)])

    def _forbid_thread_pool(*_a, **_kw):
        raise AssertionError("ThreadPoolExecutor must NEVER be spawned for Baidu Netdisk streams!")

    monkeypatch.setattr(MSB, "ThreadPoolExecutor", _forbid_thread_pool)

    with _RecordingRangeServer(zip_bytes, delay_s=0.02) as srv:
        ztracks = MSB.inspect_remote_zip_tracks(srv.url("/m0/album.zip"), file_size=len(zip_bytes), provider="baidu")
        srv.requests.clear()
        srv.peak_inflight = 0

        res = MSB.unpack_single_zip_track_via_range(
            srv.url("/m0/album.zip"),
            ztracks,
            track_index=0,
            filename="album.zip",
            mirror_urls=[srv.url("/m0/album.zip"), srv.url("/m1/album.zip"), srv.url("/m2/album.zip")],
            staging_dir=tmp_path / "staging",
            max_workers=16,  # Caller asks for 16 -> anti-ban governor MUST clamp to 1!
            provider="baidu",
        )

        assert res["mode"] == "cached_lossless"
        assert res["complete"] is True
        out_path = Path(str(res["local_path"]))
        assert out_path.read_bytes() == track_bytes
        assert MSB.is_local_cache_complete(out_path) is True

        # Strictly single connection (peak concurrency == 1) and single mirror path (no mirror burst)
        assert srv.peak_inflight == 1
        assert {str(r["path"]) for r in srv.requests} == {"/m0/album.zip"}

        # Inspect Range read sizes after initial 256 KiB probe: strictly sequential and within 2 MB - 4 MB
        parsed_ranges: list[tuple[int, int]] = []
        for req in srv.requests:
            rng = str(req["range"])
            assert rng.startswith("bytes=")
            s_p, e_p = rng[6:].split("-", 1)
            parsed_ranges.append((int(s_p), int(e_p)))

        assert len(parsed_ranges) >= 4  # 256 KiB probe + >=3 gentle sequential segments
        for prev, curr in zip(parsed_ranges, parsed_ranges[1:]):
            assert curr[0] == prev[1] + 1, f"Non-sequential Range reads: {parsed_ranges}"

        body_segments = parsed_ranges[1:]
        full_segments = body_segments[:-1]
        assert full_segments, "Expected multiple gentle 2-4 MB sequential reads"
        for s_off, e_off in full_segments:
            seg_len = e_off - s_off + 1
            assert MSB.NETDISK_GENTLE_MIN_SEG_BYTES <= seg_len <= MSB.NETDISK_GENTLE_MAX_SEG_BYTES
        last_len = body_segments[-1][1] - body_segments[-1][0] + 1
        assert 0 < last_len <= MSB.NETDISK_GENTLE_MAX_SEG_BYTES


# ---------------------------------------------------------------------------
# 2. Per-Provider Token-Bucket Minimum Pacing (>= 0.65s Default, Configurable)
# ---------------------------------------------------------------------------


def test_per_provider_token_bucket_pacing_default_and_configurable():
    assert MSB.DEFAULT_NETDISK_API_PACING_S >= 0.65
    assert MSB.get_netdisk_api_pacing_interval("baidu") >= 0.65

    # Configure a crisp test pacing interval for deterministic fast verification
    MSB.set_netdisk_api_pacing_interval(0.12, "baidu")
    MSB.set_netdisk_api_pacing_interval(0.0, "quark")
    assert MSB.get_netdisk_api_pacing_interval("baidu") == pytest.approx(0.12)
    assert MSB.get_netdisk_api_pacing_interval("quark") == pytest.approx(0.0)

    call_times: list[float] = []

    def _list_spy(url, pwd, **_kw):
        call_times.append(time.monotonic())
        return SimpleNamespace(files=[NetdiskFile(fid="1", name="01. Track.flac", size=1024)])

    # 3 distinct Baidu share URLs -> pacing enforces >= ~0.12s spacing between remote calls
    for idx in range(3):
        MSB._call_list_files(
            _list_spy,
            f"https://pan.baidu.com/s/1pacing{idx}",
            "abcd",
            platform="baidu",
            use_session_cache=False,
        )

    assert len(call_times) == 3
    gap1 = call_times[1] - call_times[0]
    gap2 = call_times[2] - call_times[1]
    assert gap1 >= 0.095, f"First pacing gap too small: {gap1:.4f}s"
    assert gap2 >= 0.095, f"Second pacing gap too small: {gap2:.4f}s"

    # Independent provider (quark) is NOT stalled by baidu's pacing bucket
    t0 = time.monotonic()
    MSB._call_list_files(
        _list_spy,
        "https://pan.quark.cn/s/fastquark",
        "",
        platform="quark",
        use_session_cache=False,
    )
    assert (time.monotonic() - t0) < 0.08

    # Stop event aborts pacing wait promptly
    MSB.set_netdisk_api_pacing_interval(5.0, "baidu")
    MSB._call_list_files(
        _list_spy,
        "https://pan.baidu.com/s/1stopseed",
        "",
        platform="baidu",
        use_session_cache=False,
    )
    stop_ev = threading.Event()
    threading.Timer(0.05, stop_ev.set).start()
    t_stop = time.monotonic()
    with pytest.raises(RuntimeError, match="已取消"):
        MSB._call_list_files(
            _list_spy,
            "https://pan.baidu.com/s/1stopwait",
            "",
            platform="baidu",
            stop=stop_ev,
            use_session_cache=False,
        )
    assert (time.monotonic() - t_stop) < 0.5

    MSB.reset_netdisk_pacing()
    assert MSB.get_netdisk_api_pacing_interval("baidu") == pytest.approx(MSB.DEFAULT_NETDISK_API_PACING_S)


# ---------------------------------------------------------------------------
# 3. 10-Minute Share & dlink Session Cache (Zero Duplicate API Calls)
# ---------------------------------------------------------------------------


def test_ten_minute_share_and_dlink_session_cache_across_album_tracks(tmp_path: Path, monkeypatch):
    assert MSB.NETDISK_SESSION_CACHE_TTL_S == 600.0
    MSB.set_netdisk_api_pacing_interval(0.01)

    t1 = b"fLaC-TRACK-01-" + b"\x11" * 16384
    t2 = b"fLaC-TRACK-02-" + b"\x22" * 16384
    t3 = b"fLaC-TRACK-03-" + b"\x33" * 16384
    zip_bytes = _make_stored_zip(
        [
            ("01. Dawn.flac", t1),
            ("02. Noon.flac", t2),
            ("03. Dusk.flac", t3),
        ]
    )

    api_counts = {"list_files": 0, "open_session": 0, "download_link": 0}
    zip_file = NetdiskFile(fid="99001", name="MasterAlbum.zip", size=len(zip_bytes))

    def _shared_list_files(_url, _pwd, **_kw):
        api_counts["list_files"] += 1
        return SimpleNamespace(files=[zip_file])

    with _RecordingRangeServer(zip_bytes) as srv:

        class _SpyResolver:
            def open_session(self, url, pwd):
                api_counts["open_session"] += 1
                return {"url": url, "pwd": pwd}

            def download_link(self, _share, _file):
                api_counts["download_link"] += 1
                return {"url": srv.url("/MasterAlbum.zip"), "headers": {"User-Agent": "netdisk"}}

        def _shared_resolver_factory(_plat, _url, _http):
            return _SpyResolver()

        detail = HiResAlbumDetail(
            site_id="cnhifi",
            item_id="alb-10m",
            title="Three Movements",
            artist="Ensemble",
            tracks=(
                HiResTrack(index=1, title="Dawn"),
                HiResTrack(index=2, title="Noon"),
                HiResTrack(index=3, title="Dusk"),
            ),
            mirrors=(
                HiResNetdiskMirror(
                    platform="baidu",
                    platform_label="百度网盘",
                    url="https://pan.baidu.com/s/1AlbumCacheKey?pwd=ab12",
                    access_code="ab12",
                ),
            ),
        )
        staging = tmp_path / "album_cache"
        fake_settings = SimpleNamespace(
            cookie_spec=lambda p: {"mode": "file", "file": "baidu.txt"} if p == "baidu" else None,
            proxy_for=lambda _p: None,
        )

        # Play Tracks 0, 1, 2 sequentially from the same CNHiFi Baidu album
        for idx, expected_bytes in enumerate((t1, t2, t3)):
            res = MSB.resolve_direct_hires_stream(
                detail,
                track_index=idx,
                allow_audition_fallback=False,
                settings=fake_settings,
                staging_dir=staging,
                list_files_fn=_shared_list_files,
                resolver_factory=_shared_resolver_factory,
            )
            assert res["mode"] == "cached_lossless"
            assert res["complete"] is True
            assert Path(str(res["local_path"])).read_bytes() == expected_bytes

        # ONLY ONE share/list call and ONLY ONE open_session + download_link call across all 3 tracks!
        assert api_counts == {"list_files": 1, "open_session": 1, "download_link": 1}
        stats = MSB.get_netdisk_session_cache_stats()
        assert stats["list_hits"] >= 2
        assert stats["dlink_hits"] >= 2

        # Canonical URL key: calling with bare share URL + access_code="ab12" hits the SAME cache entry
        MSB._call_list_files(
            _shared_list_files,
            "https://pan.baidu.com/s/1AlbumCacheKey",
            "ab12",
            cookie_spec={"mode": "file", "file": "baidu.txt"},
            platform="baidu",
        )
        assert api_counts["list_files"] == 1

        # Simulate 10-minute (600s) TTL expiration -> cache expires and refreshes
        real_mono = time.monotonic
        monkeypatch.setattr(MSB.time, "monotonic", lambda: real_mono() + 605.0)
        MSB._call_list_files(
            _shared_list_files,
            "https://pan.baidu.com/s/1AlbumCacheKey?pwd=ab12",
            "ab12",
            cookie_spec={"mode": "file", "file": "baidu.txt"},
            platform="baidu",
        )
        assert api_counts["list_files"] == 2


def test_ten_minute_session_cache_for_unpacked_direct_tracks():
    MSB.set_netdisk_api_pacing_interval(0.0)
    counts = {"list": 0, "dlink": 0}
    files = [
        NetdiskFile(fid="f1", name="01. Song A.flac", size=20_000_000),
        NetdiskFile(fid="f2", name="02. Song B.flac", size=22_000_000),
    ]

    def _list_fn(_u, _p, **_kw):
        counts["list"] += 1
        return SimpleNamespace(files=files)

    class _Resolver:
        def open_session(self, url, pwd):
            return (url, pwd)

        def download_link(self, _share, target_file):
            counts["dlink"] += 1
            return {"url": f"https://allall01.baidupcs.com/file/{target_file.fid}.flac", "headers": {}}

    def _factory(_plat, _u, _h):
        return _Resolver()

    detail = HiResAlbumDetail(
        site_id="cnhifi",
        item_id="unpacked-1",
        title="Unpacked Album",
        artist="Artist",
        tracks=(HiResTrack(1, "Song A"), HiResTrack(2, "Song B")),
        mirrors=(
            HiResNetdiskMirror(
                platform="baidu",
                platform_label="百度网盘",
                url="https://pan.baidu.com/s/1UnpackedShare",
                access_code="9988",
            ),
        ),
    )

    r0 = MSB.resolve_direct_hires_stream(detail, track_index=0, list_files_fn=_list_fn, resolver_factory=_factory)
    r1 = MSB.resolve_direct_hires_stream(detail, track_index=1, list_files_fn=_list_fn, resolver_factory=_factory)
    r0_again = MSB.resolve_direct_hires_stream(detail, track_index=0, list_files_fn=_list_fn, resolver_factory=_factory)

    assert r0["mode"] == "direct_lossless" and r0["stream_url"].endswith("f1.flac")
    assert r1["mode"] == "direct_lossless" and r1["stream_url"].endswith("f2.flac")
    assert r0_again["stream_url"] == r0["stream_url"]
    assert counts["list"] == 1
    assert counts["dlink"] == 2  # f1 once, f2 once; replay of f1 hit 10-min dlink cache!


# ---------------------------------------------------------------------------
# 4. Download-Once Local Persistence & Atomic Completion Marker
# ---------------------------------------------------------------------------


def test_download_once_local_cache_hit_skips_baidu_even_during_cooldown(tmp_path: Path):
    MSB.set_netdisk_api_pacing_interval(0.0)
    t1 = b"fLaC-LOCAL-PERSIST-" + b"\x77" * 24576
    zip_bytes = _make_stored_zip([("01. Forever Local.flac", t1)])
    zip_file = NetdiskFile(fid="loc1", name="Persist.zip", size=len(zip_bytes))

    with _RecordingRangeServer(zip_bytes) as srv:
        detail = HiResAlbumDetail(
            site_id="cnhifi",
            item_id="persist-1",
            title="Persist Album",
            artist="Artist",
            tracks=(HiResTrack(1, "Forever Local"),),
            mirrors=(
                HiResNetdiskMirror(
                    platform="baidu",
                    platform_label="百度网盘",
                    url="https://pan.baidu.com/s/1LocalPersistShare",
                    access_code="abcd",
                ),
            ),
        )
        staging = tmp_path / "persist_cache"

        class _OnceResolver:
            def open_session(self, u, p):
                return (u, p)

            def download_link(self, _s, _f):
                return {"url": srv.url("/Persist.zip"), "headers": {}}

        first = MSB.resolve_direct_hires_stream(
            detail,
            track_index=0,
            staging_dir=staging,
            list_files_fn=lambda *_a, **_kw: SimpleNamespace(files=[zip_file]),
            resolver_factory=lambda *_a, **_kw: _OnceResolver(),
        )
        assert first["mode"] == "cached_lossless"
        assert first["cache_hit"] is False
        assert first["complete"] is True
        cached_path = Path(str(first["local_path"]))
        assert cached_path.read_bytes() == t1
        assert MSB.is_local_cache_complete(cached_path) is True
        marker_path = cached_path.with_name(cached_path.name + ".complete.json")
        assert marker_path.is_file()
        marker_data = json.loads(marker_path.read_text(encoding="utf-8"))
        assert marker_data["complete"] is True
        assert marker_data["size"] == len(t1)

        # Now clear in-memory session cache AND trip Baidu 60s cooldown AND forbid any network/API call!
        MSB.clear_netdisk_session_cache()
        MSB.trip_netdisk_provider_cooldown("baidu", 60.0, reason="simulated cooldown")
        srv.requests.clear()

        def _forbid(*_a, **_kw):
            raise AssertionError("Replay of completed local track must NEVER hit Baidu Netdisk!")

        replay = MSB.resolve_direct_hires_stream(
            detail,
            track_index=0,
            staging_dir=staging,
            list_files_fn=_forbid,
            resolver_factory=_forbid,
        )
        assert replay["mode"] == "cached_lossless"
        assert replay["cache_hit"] is True
        assert replay["complete"] is True
        assert Path(str(replay["local_path"])) == cached_path
        assert srv.requests == []

    # Incomplete/truncated file without matching completion marker MUST NOT report complete
    partial = tmp_path / "partial.flac"
    partial.write_bytes(b"fLaC" + b"\x00" * 100)
    assert MSB.is_local_cache_complete(partial) is False
    MSB.mark_local_cache_complete(partial)
    assert MSB.is_local_cache_complete(partial) is True
    partial.write_bytes(b"fLaC" + b"\x00" * 50)  # truncated after mark
    assert MSB.is_local_cache_complete(partial) is False


def test_cache_direct_audio_once_persists_and_serves_locally(tmp_path: Path):
    flac_data = b"fLaC-DIRECT-ONCE-" + (b"\x44" * 65536)
    with _RecordingRangeServer(flac_data) as srv:
        staging = tmp_path / "direct_once"
        r1 = MSB.cache_direct_audio_once(
            srv.url("/01. Direct.flac"),
            "01. Direct.flac",
            provider="baidu",
            share_url="https://pan.baidu.com/s/1DirectOnceShare",
            cache_identity="baidu|direct|1",
            staging_dir=staging,
            known_size=len(flac_data),
        )
        assert r1["cache_hit"] is False
        assert r1["complete"] is True
        assert Path(str(r1["local_path"])).read_bytes() == flac_data
        assert srv.peak_inflight == 1
        hits_after_first = len(srv.requests)
        assert hits_after_first >= 1

        # Second call hits completed local cache with ZERO HTTP requests even under 60s cooldown
        MSB.trip_netdisk_provider_cooldown("baidu", 60.0, reason="cooldown")
        r2 = MSB.cache_direct_audio_once(
            srv.url("/01. Direct.flac"),
            "01. Direct.flac",
            provider="baidu",
            share_url="https://pan.baidu.com/s/1DirectOnceShare",
            cache_identity="baidu|direct|1",
            staging_dir=staging,
            known_size=len(flac_data),
        )
        assert r2["cache_hit"] is True
        assert r2["complete"] is True
        assert len(srv.requests) == hits_after_first


# ---------------------------------------------------------------------------
# 5. Instant 60-Second Anti-Ban Circuit Breaker (Zero Retry Storm)
# ---------------------------------------------------------------------------


def test_cooldown_helpers_thread_safety_and_expiry(monkeypatch):
    assert MSB.is_netdisk_provider_cooled_down("baidu") == (False, 0.0)
    MSB.trip_netdisk_provider_cooldown("baidu", 60.0, reason="HTTP 429")
    cooled, rem = MSB.is_netdisk_provider_cooled_down("baidu")
    assert cooled is True
    assert 55.0 < rem <= 60.0
    assert MSB.get_netdisk_cooldown_reason("baidu") == "HTTP 429"
    assert MSB.is_netdisk_provider_cooled_down("quark") == (False, 0.0)

    # Concurrent threads checking/tripping never raise or corrupt state
    errors: list[BaseException] = []

    def _worker(idx: int):
        try:
            for _ in range(30):
                MSB.trip_netdisk_provider_cooldown(f"prov{idx % 3}", 30.0, reason="stress")
                c, r = MSB.is_netdisk_provider_cooled_down(f"prov{idx % 3}")
                assert c is True and r > 0.0
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=5.0)
    assert not errors

    MSB.reset_netdisk_cooldowns()
    assert MSB.is_netdisk_provider_cooled_down("baidu") == (False, 0.0)

    # Cooldown auto-expires cleanly after 60s
    base_now = time.monotonic()
    clock = [base_now]
    monkeypatch.setattr(MSB.time, "monotonic", lambda: clock[0])
    MSB.trip_netdisk_provider_cooldown("baidu", 60.0, reason="expire_test")
    assert MSB.is_netdisk_provider_cooled_down("baidu")[0] is True
    clock[0] = base_now + 60.5
    assert MSB.is_netdisk_provider_cooled_down("baidu") == (False, 0.0)


@pytest.mark.parametrize(
    "trigger_kind,status_code,error_body,exc_msg",
    [
        ("http_403", 403, b"Forbidden", ""),
        ("http_429", 429, b"Too Many Requests", ""),
        ("errno_-6", None, b"", '获取目录失败（errno=-6）'),
        ("errno_110", None, b"", '{"errno": 110, "errmsg": "Access token invalid"}'),
        ("errno_31045", None, b"", "Baidu PCS error errno=31045"),
        ("errno_31326", None, b"", '{"errno": 31326, "error_msg": "anti hotlink"}'),
        ("errno_31360", None, b"", "locatedownload failed errno=31360"),
        ("errno_9019", None, b"", '{"errno": 9019}'),
        ("kw_pinfan", None, b"", "当前请求过于频繁，请稍后再试"),
        ("kw_shouxian", None, b"", "账号直连受限"),
        ("kw_fengkong", None, b"", "百度网盘触发风控拦截"),
        ("kw_yanzhengma", None, b"", "需要输入验证码"),
        ("kw_ratelimit", None, b"", "API rate limit exceeded"),
        ("http_body_errno_31326", 400, b'{"errno": 31326, "errmsg": "anti-leech"}', ""),
        ("http_body_pinfan", 500, "访问过于频繁".encode("utf-8"), ""),
    ],
)
def test_circuit_breaker_trips_instantly_with_zero_retry_storm(
    tmp_path: Path,
    trigger_kind: str,
    status_code: int | None,
    error_body: bytes,
    exc_msg: str,
):
    MSB.set_netdisk_api_pacing_interval(0.0)
    expected_msg = "百度网盘触发频率保护（已暂停直连 60 秒），将自动切换在线无损播放或使用本地缓存"

    detail = HiResAlbumDetail(
        site_id="cnhifi",
        item_id=f"rl-{trigger_kind}",
        title="Protected Album",
        artist="Artist",
        tracks=(HiResTrack(1, "Track 1"),),
        mirrors=(
            HiResNetdiskMirror(
                platform="baidu",
                platform_label="百度网盘",
                url=f"https://pan.baidu.com/s/1RL_{trigger_kind}",
                access_code="abcd",
            ),
        ),
    )

    # Keep proxy=None for local test Range server; multi-proxy non-retry is verified separately below
    fake_settings = SimpleNamespace(
        cookie_spec=lambda p: {"mode": "file", "file": "b.txt"} if p == "baidu" else None,
        proxy_for=lambda _p: None,
        proxy_policy={"baidu": "global"},
    )

    if status_code is not None:
        # HTTP 403/429 or error body returned by remote Range server during ZIP inspection/slicing
        zip_file = NetdiskFile(fid="z1", name="Protected.zip", size=50_000_000)
        list_calls = {"n": 0}

        def _list_ok(_u, _p, **_kw):
            list_calls["n"] += 1
            return SimpleNamespace(files=[zip_file])

        with _RecordingRangeServer(
            b"",
            status_override=status_code,
            error_body=error_body,
            content_type="application/json",
        ) as srv:

            class _LinkResolver:
                def open_session(self, u, p):
                    return (u, p)

                def download_link(self, _s, _f):
                    return {
                        "url": srv.url("/Protected.zip"),
                        "headers": {},
                        "mirrors": (srv.url("/m1.zip"), srv.url("/m2.zip")),
                    }

            res = MSB.resolve_direct_hires_stream(
                detail,
                allow_audition_fallback=False,
                settings=fake_settings,
                staging_dir=tmp_path / f"st_{trigger_kind}",
                list_files_fn=_list_ok,
                resolver_factory=lambda *_a, **_kw: _LinkResolver(),
            )
            # ZERO retry storm: EXACTLY 1 HTTP hit (no bytes=-65536 retry, no full-ZIP fallback, no proxy retry!)
            assert len(srv.requests) == 1, f"{trigger_kind} caused retry storm: {srv.requests}"
    else:
        # API/resolver error raising Baidu errno or risk-control Chinese/English keywords
        api_hits = {"n": 0}

        def _failing_list(_u, _p, **_kw):
            api_hits["n"] += 1
            raise RuntimeError(exc_msg)

        res = MSB.resolve_direct_hires_stream(
            detail,
            allow_audition_fallback=False,
            settings=fake_settings,
            staging_dir=tmp_path / f"st_{trigger_kind}",
            list_files_fn=_failing_list,
        )
        # ZERO retry storm: EXACTLY 1 API attempt!
        assert api_hits["n"] == 1, f"{trigger_kind} retried API {api_hits['n']} times!"

    # Breaker is immediately active for 60s
    cooled, rem = MSB.is_netdisk_provider_cooled_down("baidu")
    assert cooled is True
    assert 55.0 < rem <= 60.0

    # Clean structured dict with rate_limited=True and exact friendly message
    assert res["mode"] == "unavailable"
    assert res["rate_limited"] is True
    assert res["error_code"] == "rate_limited"
    assert res["reason"] == expected_msg
    assert float(res["cooldown_remaining_s"]) > 50.0

    # Subsequent call during cooldown makes ZERO calls to Baidu!
    followup_hits = {"n": 0}

    def _forbidden_during_cooldown(*_a, **_kw):
        followup_hits["n"] += 1
        raise AssertionError("Must NOT call Baidu during 60s cooldown!")

    res2 = MSB.resolve_direct_hires_stream(
        detail,
        allow_audition_fallback=False,
        settings=fake_settings,
        staging_dir=tmp_path / f"st_{trigger_kind}",
        list_files_fn=_forbidden_during_cooldown,
        resolver_factory=_forbidden_during_cooldown,
    )
    assert followup_hits["n"] == 0
    assert res2["mode"] == "unavailable"
    assert res2["rate_limited"] is True
    assert res2["reason"] == expected_msg


def test_cooldown_falls_back_cleanly_to_audition_or_healthy_secondary_mirror(tmp_path: Path):
    MSB.set_netdisk_api_pacing_interval(0.0)
    MSB.trip_netdisk_provider_cooldown("baidu", 60.0, reason="HTTP 429")

    # (a) With audition_url -> clean audition_fallback preserving rate_limited=True
    detail_aud = HiResAlbumDetail(
        site_id="cnhifi",
        item_id="aud-rl",
        title="Audition Album",
        artist="Artist",
        audition_url="https://example.invalid/preview.mp3",
        mirrors=(
            HiResNetdiskMirror(
                platform="baidu",
                platform_label="百度网盘",
                url="https://pan.baidu.com/s/1CooledBaidu",
                access_code="1234",
            ),
        ),
    )
    res_aud = MSB.resolve_direct_hires_stream(
        detail_aud,
        allow_audition_fallback=True,
        staging_dir=tmp_path / "aud_cache",
        list_files_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not call baidu")),
    )
    assert res_aud["mode"] == "audition_fallback"
    assert res_aud["rate_limited"] is True
    assert "百度网盘触发频率保护" in str(res_aud["reason"])

    # (b) With healthy secondary mirror (pan123) -> skips cooled-down Baidu and plays pan123!
    detail_multi = HiResAlbumDetail(
        site_id="cnhifi",
        item_id="multi-rl",
        title="Multi Mirror",
        artist="Artist",
        mirrors=(
            HiResNetdiskMirror(
                platform="baidu",
                platform_label="百度网盘",
                url="https://pan.baidu.com/s/1CooledBaidu2",
                access_code="1234",
            ),
            HiResNetdiskMirror(
                platform="pan123",
                platform_label="123云盘",
                url="https://www.123pan.com/s/healthy123",
                access_code="5678",
            ),
        ),
    )
    called_urls: list[str] = []

    def _list_multi(u, _p, **_kw):
        called_urls.append(u)
        return SimpleNamespace(files=[NetdiskFile(fid="ok1", name="01. Clean.flac", size=10_000_000)])

    class _HealthyResolver:
        def open_session(self, u, p):
            return (u, p)

        def download_link(self, _s, _f):
            return {"url": "https://cdn.example.invalid/clean.flac", "headers": {}}

    res_multi = MSB.resolve_direct_hires_stream(
        detail_multi,
        preferred_platforms=("baidu", "pan123"),
        staging_dir=tmp_path / "multi_cache",
        list_files_fn=_list_multi,
        resolver_factory=lambda *_a, **_kw: _HealthyResolver(),
    )
    assert res_multi["mode"] == "direct_lossless"
    assert res_multi["platform"] == "pan123"
    assert called_urls == ["https://www.123pan.com/s/healthy123"]

    # classify_parse_failure classifies NetdiskRateLimitError cleanly
    classified = MSB.classify_parse_failure(MSB.NetdiskRateLimitError("baidu", 60.0, reason="HTTP 429"))
    assert classified["code"] == "rate_limited"
    assert classified["retryable"] is False
    assert classified["rate_limited"] is True


def test_download_range_parallel_trips_breaker_on_midstream_429_with_zero_retry(tmp_path: Path):
    # First 256 KiB probe succeeds, then second sequential Range read hits HTTP 429 -> ZERO retries!
    total = 3 * 1024 * 1024
    hits = {"n": 0}
    lock = threading.Lock()

    class _Midstream429Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):  # noqa: N802
            with lock:
                hits["n"] += 1
                call_no = hits["n"]
            if call_no == 1:
                chunk = b"PK\x03\x04" + b"\x11" * (256 * 1024 - 4)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 0-{len(chunk) - 1}/{total}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            body = b'{"errno": 31326, "errmsg": "rate limit"}'
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Midstream429Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        out_p = tmp_path / "mid429.bin"
        with pytest.raises(MSB.NetdiskRateLimitError) as exc_info:
            MSB._download_range_parallel(
                [f"http://127.0.0.1:{port}/file.zip"],
                start=0,
                end=total,
                out_path=out_p,
                expect_sig=b"PK\x03\x04",
                max_workers=16,
                provider="baidu",
            )
        assert exc_info.value.rate_limited is True
        assert exc_info.value.status_code == 429
        assert "百度网盘触发频率保护" in str(exc_info.value)
        # Exactly 2 HTTP calls total: 1 initial probe + 1 failing segment (ZERO retries, ZERO recovery loop!)
        assert hits["n"] == 2
        assert not out_p.exists()
        assert MSB.is_netdisk_provider_cooled_down("baidu")[0] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_circuit_breaker_skips_secondary_proxy_candidate_on_rate_limit(tmp_path: Path, monkeypatch):
    """When proxy_candidates=[None, 'http://127.0.0.1:7890'], a 429 on direct MUST NOT retry via proxy."""
    MSB.set_netdisk_api_pacing_interval(0.0)
    seen_proxies: list[str | None] = []

    def _fake_list_share(url, pwd="", *, proxy=None, **_kw):
        seen_proxies.append(proxy)
        raise RuntimeError("HTTP 429 Too Many Requests")

    monkeypatch.setattr(MSB.netdisk_preview, "list_share_files", _fake_list_share)
    monkeypatch.setattr(MSB, "has_netdisk_auth", lambda _s, _p: True)

    detail = HiResAlbumDetail(
        site_id="cnhifi",
        item_id="proxy-rl",
        title="Proxy No-Retry Album",
        artist="Artist",
        mirrors=(
            HiResNetdiskMirror(
                platform="baidu",
                platform_label="百度网盘",
                url="https://pan.baidu.com/s/1ProxyNoRetry",
                access_code="1234",
            ),
        ),
    )
    settings_with_proxy = SimpleNamespace(
        cookie_spec=lambda p: {"mode": "file", "file": "b.txt"} if p == "baidu" else None,
        proxy_for=lambda _p: "http://127.0.0.1:7890",
        proxy_policy={"baidu": "global"},
    )
    res = MSB.resolve_direct_hires_stream(
        detail,
        allow_audition_fallback=False,
        settings=settings_with_proxy,
        staging_dir=tmp_path / "proxy_rl_cache",
    )
    assert seen_proxies == [None], f"Retried via proxy after rate-limit: {seen_proxies}"
    assert res["rate_limited"] is True
    assert res["error_code"] == "rate_limited"
    assert MSB.is_netdisk_provider_cooled_down("baidu")[0] is True


def test_music_stream_bridge_utf8_lf_hygiene():
    raw = Path(MSB.__file__).resolve().read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    raw.decode("utf-8")
