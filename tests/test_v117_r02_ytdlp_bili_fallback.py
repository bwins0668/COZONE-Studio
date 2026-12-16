"""Comprehensive offline, loopback Range proxy, and live tests for v1.1.7 R02.

Covers:
1. Bilibili DASH audio extraction upgrade (`fnval=16` / `4048` nodes: `30251` Hi-Res FLAC >
   `30250` Dolby > `30280` 192k-320k M4A > `30232` 132k M4A > `30216` 64k M4A) and
   yt_dlp Bilibili format priority extraction.
2. Thread-safe localhost loopback HTTP Range audio proxy (`ensure_bili_header_proxy_url` &
   `shutdown_bili_header_proxy`): strict `127.0.0.1:0` bind, random `/stream/<tok>` path,
   `Range` + `Referer: https://www.bilibili.com/` + `User-Agent` injection, `200`/`206`
   chunk streaming, `HEAD` 405->Range fallback, SSRF default protection, and clean thread
   shutdown & restart.
3. Universal `yt_dlp` + Bilibili Hi-Res fallback (`resolve_via_universal_fallback`):
   candidate scoring rejecting `< 65s` shorts/trials and karaoke/cover/reaction/tutorial
   noise, classical symphony extended duration (up to 3600s+ / Mahler Symphony No. 5),
   Chinese audiophile parallel resolution + automatic Bilibili header proxy wrapping,
   20-minute TTL / 256-entry LRU cache with defensive copies & dead-proxy invalidation,
   cancellation support, and direct `BilibiliMusicProvider` backup.
4. Live end-to-end resolution verification for `NewJeans - Ditto` and `周深 - 大鱼`.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

from cozone.core import bilibili_music_provider as bili_mod
from cozone.core import music_ytdlp_fallback as fb_mod
from cozone.core.aggregation_models import CatalogItem, DownloadOption, SearchPage
from cozone.core.audio_quality import AudioQuality
from cozone.core.bilibili_music_provider import (
    BILI_AUDIO_ID_132K,
    BILI_AUDIO_ID_320K,
    BILI_AUDIO_ID_64K,
    BILI_AUDIO_ID_DOLBY,
    BILI_AUDIO_ID_HIRES_FLAC,
    BILI_AUDIO_PRIORITY_IDS,
    BILI_FNVAL_DASH,
    BILI_FNVAL_HIRES_DASH,
    BilibiliMusicError,
    ensure_bili_header_proxy_url,
    extract_bili_ytdlp_audio_stream,
    extract_dash_audio_streams,
    is_bili_cdn_url,
    is_bili_header_proxy_url_active,
    select_best_dash_audio_stream,
    shutdown_bili_header_proxy,
)
from cozone.core.music_ytdlp_fallback import (
    FALLBACK_CACHE_MAX_ENTRIES,
    FALLBACK_CACHE_TTL_S,
    MIN_FULL_TRACK_DURATION_S,
    build_ytdlp_options,
    clear_universal_fallback_cache,
    is_chinese_audiophile_query,
    is_classical_query,
    resolve_via_universal_fallback,
    score_fallback_candidate,
    universal_fallback_cache_stats,
)

_EXPECTED_RESULT_KEYS = {
    "url",
    "codec",
    "actual_quality",
    "badge_text",
    "source",
    "source_label",
    "cover_url",
    "duration_s",
    "headers",
}


@pytest.fixture(autouse=True)
def _isolate_cache_and_proxy():
    clear_universal_fallback_cache()
    shutdown_bili_header_proxy()
    yield
    clear_universal_fallback_cache()
    shutdown_bili_header_proxy()


def _start_mock_bili_cdn(payload: bytes, *, reject_head_with_405: bool = False):
    """Start a local mock Bilibili CDN enforcing Referer + Range 206 semantics."""
    recorded: list[dict[str, str]] = []
    lock = threading.Lock()

    class _MockCDNHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return None

        def _record(self) -> dict[str, str]:
            row = {
                "method": self.command,
                "path": self.path,
                "referer": self.headers.get("Referer") or "",
                "user_agent": self.headers.get("User-Agent") or "",
                "range": self.headers.get("Range") or "",
            }
            with lock:
                recorded.append(row)
            return row

        def _check_bili_headers(self) -> bool:
            ref = self.headers.get("Referer") or ""
            ua = self.headers.get("User-Agent") or ""
            if "bilibili.com" not in ref or not ua.strip():
                body = b"403 Forbidden - missing Bilibili Referer"
                self.send_response(403)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
                return False
            return True

        def do_HEAD(self) -> None:  # noqa: N802
            self._record()
            if not self._check_bili_headers():
                return
            if reject_head_with_405:
                self.send_response(405)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/mp4")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Connection", "close")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            self._record()
            if not self._check_bili_headers():
                return
            rng = self.headers.get("Range") or ""
            m = re.fullmatch(r"bytes=(\d+)-(\d*)", rng.strip())
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else len(payload) - 1
                end = min(end, len(payload) - 1)
                if start > end or start >= len(payload):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(payload)}")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                chunk = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "audio/mp4")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(chunk)
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/mp4")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)

    class _MockServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = _MockServer(("127.0.0.1", 0), _MockCDNHandler)
    port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    return srv, t, f"http://127.0.0.1:{port}/upgcxcode/audio.m4s", recorded


def _stop_mock_server(srv: ThreadingHTTPServer, thread: threading.Thread) -> None:
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=2.0)


# ============================================================================
# 1. Bilibili DASH Audio Extraction Upgrade (`fnval=16` / `4048`)
# ============================================================================


def test_bili_dash_fnval4048_prioritizes_30251_30250_30280_30232():
    assert BILI_FNVAL_DASH == 16
    assert BILI_FNVAL_HIRES_DASH == 4048
    assert BILI_AUDIO_PRIORITY_IDS == (
        BILI_AUDIO_ID_HIRES_FLAC,
        BILI_AUDIO_ID_DOLBY,
        BILI_AUDIO_ID_320K,
        BILI_AUDIO_ID_132K,
        BILI_AUDIO_ID_64K,
    )

    playurl_4048 = {
        "data": {
            "dash": {
                "audio": [
                    {
                        "id": 30232,
                        "codecs": "mp4a.40.2",
                        "bandwidth": 132000,
                        "base_url": "https://upos-sz-mirrorcos.bilivideo.com/132k.m4s",
                    },
                    {
                        "id": 30280,
                        "codecs": "",
                        "mime_type": "audio/mp4",
                        "bandwidth": 318000,
                        "base_url": "https://upos-sz-mirrorcos.bilivideo.com/320k_a.m4s",
                    },
                    {
                        "id": 30280,
                        "codecs": "MP4A.40.2",
                        "bandwidth": 256000,
                        "url": "https://upos-sz-mirrorhw.bilivideo.com/320k_b.m4s",
                    },
                    {
                        "id": 30216,
                        "codecs": "mp4a.40.5",
                        "bandwidth": 64000,
                        "baseUrl": "https://upos-sz-mirrorcos.bilivideo.com/64k.m4s",
                    },
                ],
                "dolby": {
                    "type": 2,
                    "audio": [
                        {
                            "id": 30250,
                            "codecs": "ec-3",
                            "bandwidth": 512000,
                            "baseUrl": "https://upos-sz-mirrorcos.bilivideo.com/dolby.m4s",
                        }
                    ],
                },
                "flac": {
                    "display": True,
                    "audio": {
                        "id": 30251,
                        "codecs": "fLaC",
                        "bandwidth": 1750000,
                        "baseUrl": "https://upos-sz-mirrorcos.bilivideo.com/hires.flac",
                        "backupUrl": ["https://upos-sz-mirrorhw.bilivideo.com/hires.flac"],
                    },
                },
            }
        }
    }

    streams = extract_dash_audio_streams(playurl_4048)
    assert [s["id"] for s in streams] == [30251, 30250, 30280, 30232, 30216]
    best = select_best_dash_audio_stream(playurl_4048)
    assert best is not None and best["id"] == 30251 and best["lossless"] is True and best["codec"] == "flac"

    # Duplicate 30280 rows merge unique CDN backup URLs while preserving highest bandwidth primary
    row_320 = next(s for s in streams if s["id"] == 30280)
    assert row_320["base_url"] == "https://upos-sz-mirrorcos.bilivideo.com/320k_a.m4s"
    assert "https://upos-sz-mirrorhw.bilivideo.com/320k_b.m4s" in row_320["urls"]


def test_bili_ytdlp_audio_stream_selection_priority_and_ssrf_guard():
    entry = {
        "id": "BV1test12345",
        "http_headers": {"Referer": "https://www.bilibili.com/video/BV1test12345"},
        "formats": [
            {"format_id": "30080", "vcodec": "avc1", "acodec": "none", "url": "https://upos-sz-mirrorcos.bilivideo.com/v.m4s"},
            {"format_id": "30216", "vcodec": "none", "acodec": "mp4a.40.5", "abr": 64, "url": "https://upos-sz-mirrorcos.bilivideo.com/64k.m4s"},
            {"format_id": "30232", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 132, "url": "https://upos-sz-mirrorcos.bilivideo.com/132k.m4s"},
            {"format_id": "30280", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 288, "url": "https://upos-sz-mirrorcos.bilivideo.com/320k.m4s"},
            {"format_id": "30250", "vcodec": "none", "acodec": "ec-3", "abr": 512, "url": "https://upos-sz-mirrorcos.bilivideo.com/dolby.m4s"},
            {"format_id": "30251-0", "vcodec": "none", "acodec": "fLaC", "abr": 1680, "url": "https://upos-sz-mirrorcos.bilivideo.com/hires.flac"},
            # SSRF URL with 30251 must be ignored
            {"format_id": "30251", "vcodec": "none", "acodec": "fLaC", "abr": 9999, "url": "https://127.0.0.1/evil.flac"},
        ],
    }
    best = extract_bili_ytdlp_audio_stream(entry)
    assert best is not None
    assert best["id"] == 30251
    assert best["codec"] == "flac"
    assert best["lossless"] is True
    assert best["base_url"] == "https://upos-sz-mirrorcos.bilivideo.com/hires.flac"

    # Drop 30251 -> Dolby 30250 wins; drop 30250 -> 30280 wins; drop 30280 -> 30232 wins
    entry["formats"] = [f for f in entry["formats"] if not f["format_id"].startswith("30251")]
    assert extract_bili_ytdlp_audio_stream(entry)["id"] == 30250
    entry["formats"] = [f for f in entry["formats"] if f["format_id"] != "30250"]
    assert extract_bili_ytdlp_audio_stream(entry)["id"] == 30280
    entry["formats"] = [f for f in entry["formats"] if f["format_id"] != "30280"]
    assert extract_bili_ytdlp_audio_stream(entry)["id"] == 30232


def test_is_bili_cdn_url_detection():
    assert is_bili_cdn_url("https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/audio.m4s") is True
    assert is_bili_cdn_url("https://upos-hz-mirrorakam.akamaized.net/upgcxcode/52/90/audio.m4s") is True
    assert is_bili_cdn_url("https://cn-sh-fx-01-01.bilivideo.cn/upgcxcode/audio.m4s") is True
    assert is_bili_cdn_url("https://rr1---sn-oguelnlz.googlevideo.com/videoplayback?id=1") is False
    assert is_bili_cdn_url("") is False


# ============================================================================
# 2. Bilibili Localhost Loopback HTTP Range Audio Proxy
# ============================================================================


def test_bili_header_proxy_binds_loopback_forwards_range_and_referer_with_206():
    payload = b"\x00\x00\x00\x18ftypisom" + bytes(i % 251 for i in range(131072))
    srv, thread, mock_url, recorded = _start_mock_bili_cdn(payload)
    try:
        # Direct request without Referer fails with HTTP 403 (mirrors real Bilibili UPOS)
        r_direct = requests.get(mock_url, headers={"Range": "bytes=0-63"}, timeout=5)
        assert r_direct.status_code == 403

        proxied_url = ensure_bili_header_proxy_url(mock_url, public_only=False)
        parsed = urlsplit(proxied_url)
        assert parsed.scheme == "http"
        assert parsed.hostname == "127.0.0.1"
        assert parsed.port and parsed.port > 0
        assert re.fullmatch(r"/stream/[A-Za-z0-9_-]{16,}", parsed.path)
        assert is_bili_header_proxy_url_active(proxied_url) is True

        # Idempotent re-wrap returns exact same active proxy URL
        assert ensure_bili_header_proxy_url(proxied_url, public_only=False) == proxied_url

        # 1) Initial Range 0-63 -> 206 Partial Content with Referer + User-Agent injected
        r1 = requests.get(proxied_url, headers={"Range": "bytes=0-63"}, timeout=5)
        assert r1.status_code == 206
        assert r1.content == payload[:64]
        assert r1.headers.get("Content-Range") == f"bytes 0-63/{len(payload)}"
        assert r1.headers.get("Accept-Ranges") == "bytes"
        assert r1.headers.get("Content-Type") == "audio/mp4"

        # 2) Mid-stream seek Range 4096-8191 -> 206 exact slice
        r2 = requests.get(proxied_url, headers={"Range": "bytes=4096-8191"}, timeout=5)
        assert r2.status_code == 206
        assert r2.content == payload[4096:8192]
        assert r2.headers.get("Content-Range") == f"bytes 4096-8191/{len(payload)}"

        # 3) Full GET without Range -> 200 OK full payload
        r3 = requests.get(proxied_url, timeout=5)
        assert r3.status_code == 200
        assert r3.content == payload

        # 4) HEAD request -> 200 OK with full Content-Length and empty body
        r4 = requests.head(proxied_url, timeout=5)
        assert r4.status_code == 200
        assert int(r4.headers.get("Content-Length", "0")) == len(payload)
        assert r4.content == b""

        # 5) Unknown token path -> 404 Not Found
        bad_url = f"http://127.0.0.1:{parsed.port}/stream/nonexistent_token_123456"
        assert requests.get(bad_url, timeout=5).status_code == 404

        # Verify upstream saw injected Referer, User-Agent, and forwarded Range headers
        proxied_reqs = [row for row in recorded if "bilibili.com" in row["referer"]]
        assert len(proxied_reqs) >= 4
        assert proxied_reqs[0]["referer"] == "https://www.bilibili.com/"
        assert "Mozilla/5.0" in proxied_reqs[0]["user_agent"]
        assert proxied_reqs[0]["range"] == "bytes=0-63"
        assert proxied_reqs[1]["range"] == "bytes=4096-8191"
    finally:
        _stop_mock_server(srv, thread)


def test_bili_header_proxy_custom_referer_and_head_405_fallback():
    payload = b"fLaC" + b"\x42" * 4096
    srv, thread, mock_url, recorded = _start_mock_bili_cdn(payload, reject_head_with_405=True)
    try:
        custom_ref = "https://www.bilibili.com/video/BV1Mq4y1U7Lw"
        proxied = ensure_bili_header_proxy_url(
            mock_url,
            headers={"Referer": custom_ref, "User-Agent": "COZONE-Test-UA/1.0"},
            public_only=False,
        )
        # Upstream returns 405 on HEAD -> proxy transparently falls back to Range: bytes=0-0 and reports 200 + full length
        r_head = requests.head(proxied, timeout=5)
        assert r_head.status_code == 200
        assert int(r_head.headers.get("Content-Length", "0")) == len(payload)
        assert any(row["referer"] == custom_ref and row["user_agent"] == "COZONE-Test-UA/1.0" for row in recorded)
    finally:
        _stop_mock_server(srv, thread)


def test_bili_header_proxy_ssrf_blocks_private_loopback_by_default():
    for bad in (
        "",
        "http://127.0.0.1:8080/secret.m4a",
        "https://localhost/secret.m4a",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.1/internal.flac",
        "https://192.168.1.1/lan.flac",
        "https://[::1]/loopback.flac",
        "file:///C:/Windows/win.ini",
        "ftp://upos-sz-mirrorcos.bilivideo.com/a.m4s",
    ):
        with pytest.raises(BilibiliMusicError):
            ensure_bili_header_proxy_url(bad)


def test_bili_header_proxy_thread_safety_and_clean_shutdown_restart():
    urls = [f"https://upos-sz-mirrorcos.bilivideo.com/track_{i}.m4s" for i in range(20)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        proxied = list(pool.map(ensure_bili_header_proxy_url, urls))
    assert len(set(proxied)) == 20
    ports = {urlsplit(u).port for u in proxied}
    assert len(ports) == 1
    first_port = next(iter(ports))
    assert any(t.name == "cozone-bili-header-proxy" and t.is_alive() for t in threading.enumerate())

    # Shutdown cleanly joins listener thread and rejects subsequent connections
    shutdown_bili_header_proxy()
    shutdown_bili_header_proxy()  # idempotent
    assert is_bili_header_proxy_url_active(proxied[0]) is False
    assert not any(t.name == "cozone-bili-header-proxy" and t.is_alive() for t in threading.enumerate())
    with pytest.raises(requests.RequestException):
        requests.get(f"http://127.0.0.1:{first_port}/stream/dead", timeout=1.5)

    # Restart works cleanly after shutdown
    restarted = ensure_bili_header_proxy_url(urls[0])
    assert is_bili_header_proxy_url_active(restarted) is True
    assert any(t.name == "cozone-bili-header-proxy" and t.is_alive() for t in threading.enumerate())


# ============================================================================
# 3. Universal Fallback (`music_ytdlp_fallback.py`) Offline Unit Tests
# ============================================================================


def _install_fake_ytdlp(monkeypatch: pytest.MonkeyPatch, responder):
    calls: list[tuple[str, dict]] = []

    class _FakeYoutubeDL:
        def __init__(self, opts):
            self.opts = dict(opts)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, query, download=False):
            assert download is False
            calls.append((query, dict(self.opts)))
            return responder(query, self.opts)

    monkeypatch.setattr(fb_mod.yt_dlp, "YoutubeDL", _FakeYoutubeDL)
    return calls


def test_build_ytdlp_options_matches_locked_contract():
    opts = build_ytdlp_options(proxy="http://127.0.0.1:7890")
    assert opts["quiet"] is True
    assert opts["no_warnings"] is True
    assert opts["skip_download"] is True
    assert opts["noplaylist"] is True
    assert opts["format"] == "bestaudio[acodec!=none]/bestaudio/best"
    assert opts["socket_timeout"] == 3.5
    assert opts["extract_flat"] is False
    assert opts["proxy"] == "http://127.0.0.1:7890"


def test_candidate_scoring_rejects_under_65s_shorts_and_trial_clips(monkeypatch: pytest.MonkeyPatch):
    for bad_dur in (0, 18, 30, 45, 64):
        entry = {
            "title": "NewJeans - Ditto Official Audio",
            "uploader": "NewJeans - Topic",
            "duration": bad_dur,
            "ext": "webm",
            "acodec": "opus",
            "abr": 140.0,
            "url": "https://rr1---sn.googlevideo.com/videoplayback?id=short",
        }
        assert score_fallback_candidate(entry, title="Ditto", artist="NewJeans") is None

    # Full >= 65s passes
    ok_entry = {
        "title": "NewJeans - Ditto Official Audio",
        "uploader": "NewJeans - Topic",
        "duration": MIN_FULL_TRACK_DURATION_S,
        "ext": "webm",
        "acodec": "opus",
        "abr": 140.0,
        "url": "https://rr1---sn.googlevideo.com/videoplayback?id=full65",
    }
    assert score_fallback_candidate(ok_entry, title="Ditto", artist="NewJeans") is not None

    # End-to-end resolver returns None when only <65s clips exist
    _install_fake_ytdlp(
        monkeypatch,
        lambda _q, _o: {
            "entries": [
                {
                    "title": "NewJeans - Ditto (30s Preview)",
                    "duration": 30,
                    "ext": "m4a",
                    "acodec": "mp4a.40.2",
                    "url": "https://rr1---sn.googlevideo.com/videoplayback?id=30s",
                }
            ]
        },
    )
    assert resolve_via_universal_fallback("Ditto", "NewJeans") is None


def test_candidate_scoring_rejects_karaoke_cover_reaction_tutorial_and_prefers_official_audio(
    monkeypatch: pytest.MonkeyPatch,
):
    noise_entries = [
        {
            "title": "NewJeans - Ditto (Karaoke / Off Vocal Version)",
            "uploader": "Karaoke King",
            "duration": 186,
            "ext": "webm",
            "acodec": "opus",
            "abr": 160.0,
            "url": "https://rr1---sn.googlevideo.com/videoplayback?id=karaoke",
        },
        {
            "title": "NewJeans - Ditto (Acoustic Guitar Cover)",
            "uploader": "Cover Studio",
            "duration": 190,
            "ext": "webm",
            "acodec": "opus",
            "abr": 160.0,
            "url": "https://rr1---sn.googlevideo.com/videoplayback?id=cover",
        },
        {
            "title": "Vocal Coach Reaction to NewJeans Ditto!",
            "uploader": "React Tube",
            "duration": 420,
            "ext": "webm",
            "acodec": "opus",
            "abr": 160.0,
            "url": "https://rr1---sn.googlevideo.com/videoplayback?id=reaction",
        },
        {
            "title": "NewJeans - Ditto Piano Tutorial Synthesia",
            "uploader": "Piano Lessons",
            "duration": 210,
            "ext": "webm",
            "acodec": "opus",
            "abr": 160.0,
            "url": "https://rr1---sn.googlevideo.com/videoplayback?id=tutorial",
        },
        {
            "title": "NewJeans Ditto #shorts",
            "uploader": "Shorts Clip",
            "duration": 42,
            "ext": "webm",
            "acodec": "opus",
            "abr": 160.0,
            "url": "https://rr1---sn.googlevideo.com/videoplayback?id=short",
        },
    ]
    for bad in noise_entries:
        assert score_fallback_candidate(bad, title="Ditto", artist="NewJeans") is None

    official_entry = {
        "title": "NewJeans (뉴진스) 'Ditto' Official Audio",
        "uploader": "NewJeans - Topic",
        "duration": 186,
        "ext": "webm",
        "acodec": "opus",
        "abr": 138.0,
        "thumbnail": "https://i.ytimg.com/vi/ditto123/maxresdefault.jpg",
        "http_headers": {"User-Agent": "Mozilla/5.0"},
        "url": "https://rr1---sn.googlevideo.com/videoplayback?id=official_ditto",
    }

    calls = _install_fake_ytdlp(
        monkeypatch,
        lambda q, _o: {"entries": noise_entries + [official_entry]} if q.startswith("ytsearch2:") else {"entries": []},
    )
    res = resolve_via_universal_fallback("Ditto", "NewJeans", duration_hint_s=186)
    assert res is not None
    assert set(res.keys()) == _EXPECTED_RESULT_KEYS
    assert res["url"] == "https://rr1---sn.googlevideo.com/videoplayback?id=official_ditto"
    assert res["codec"] == "opus"
    assert res["actual_quality"] == "exhigh"
    assert res["source"] == "youtube"
    assert res["duration_s"] == 186
    assert res["cover_url"] == "https://i.ytimg.com/vi/ditto123/maxresdefault.jpg"
    assert len(calls) == 1 and calls[0][0] == "ytsearch2:NewJeans Ditto Official Audio"

    # Explicit user query containing "Cover" is not falsely filtered out
    explicit_cover = {
        "title": "The Killers - Cover Me Official Audio",
        "uploader": "The Killers - Topic",
        "duration": 220,
        "ext": "m4a",
        "acodec": "mp4a.40.2",
        "abr": 256.0,
        "url": "https://rr1---sn.googlevideo.com/videoplayback?id=cover_me",
    }
    assert score_fallback_candidate(explicit_cover, title="Cover Me", artist="The Killers") is not None


def test_classical_symphony_allows_extended_duration_up_to_3600s_and_mahler5(monkeypatch: pytest.MonkeyPatch):
    assert is_classical_query("Symphony No. 5", "Mahler") is True
    assert is_classical_query("Ditto", "NewJeans") is False

    mahler_3500 = {
        "title": "Mahler - Symphony No. 5 (Berlin Philharmonic)",
        "uploader": "Deutsche Grammophon",
        "duration": 3500,
        "ext": "webm",
        "acodec": "opus",
        "abr": 140.0,
        "url": "https://rr1---sn.googlevideo.com/videoplayback?id=mahler3500",
    }
    mahler_4423 = {
        "title": "Mahler - Symphony No.5 - Abbado - Lucerne Festival Orchestra",
        "uploader": "Classical Channel",
        "duration": 4423,
        "ext": "webm",
        "acodec": "opus",
        "abr": 135.0,
        "url": "https://rr1---sn.googlevideo.com/videoplayback?id=mahler4423",
    }
    mahler_too_long = dict(mahler_3500, duration=7200)
    pop_too_long = {
        "title": "NewJeans - Ditto Full Album Loop",
        "uploader": "Loop Channel",
        "duration": 2400,
        "ext": "webm",
        "acodec": "opus",
        "abr": 130.0,
        "url": "https://rr1---sn.googlevideo.com/videoplayback?id=loop",
    }

    assert score_fallback_candidate(mahler_3500, title="Symphony No. 5", artist="Mahler") is not None
    assert score_fallback_candidate(mahler_4423, title="Symphony No. 5", artist="Mahler") is not None
    assert score_fallback_candidate(mahler_too_long, title="Symphony No. 5", artist="Mahler") is None
    assert score_fallback_candidate(pop_too_long, title="Ditto", artist="NewJeans") is None

    _install_fake_ytdlp(monkeypatch, lambda _q, _o: {"entries": [mahler_3500]})
    res = resolve_via_universal_fallback("Symphony No. 5", "Mahler")
    assert res is not None and res["duration_s"] == 3500


def test_chinese_audiophile_parallel_bili_hires_wraps_through_header_proxy(monkeypatch: pytest.MonkeyPatch):
    assert is_chinese_audiophile_query("大鱼", "周深") is True

    yt_entry = {
        "title": "大魚（唱片版）",
        "uploader": "ZhouShen Official",
        "duration": 318,
        "ext": "webm",
        "acodec": "opus",
        "abr": 138.0,
        "url": "https://rr4---sn.googlevideo.com/videoplayback?id=dayu_yt",
    }
    bili_hires_entry = {
        "id": "BV1dayuHiRes",
        "extractor_key": "BiliBili",
        "title": "周深《大鱼》官方原版 Hi-Res 无损",
        "uploader": "HiFi母带馆 Official",
        "duration": 316,
        "thumbnail": "http://i1.hdslb.com/bfs/archive/dayu.jpg",
        "http_headers": {"Referer": "https://www.bilibili.com/video/BV1dayuHiRes"},
        "formats": [
            {
                "format_id": "30280",
                "vcodec": "none",
                "acodec": "mp4a.40.2",
                "abr": 220.0,
                "url": "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/dayu_320.m4s",
            },
            {
                "format_id": "30251",
                "vcodec": "none",
                "acodec": "fLaC",
                "abr": 1680.0,
                "url": "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/dayu_hires.flac",
            },
        ],
    }

    def _respond(query: str, _opts: dict):
        if query.startswith("ytsearch2:"):
            return {"entries": [yt_entry]}
        if query.startswith("bilisearch2:"):
            return {"entries": [bili_hires_entry]}
        return {"entries": []}

    calls = _install_fake_ytdlp(monkeypatch, _respond)
    res = resolve_via_universal_fallback("大鱼", "周深", duration_hint_s=316)
    assert res is not None
    assert set(res.keys()) == _EXPECTED_RESULT_KEYS
    # Both YouTube and Bilibili ran in parallel for Chinese audiophile query
    queried_prefixes = {q.split(":", 1)[0] for q, _ in calls}
    assert queried_prefixes == {"ytsearch2", "bilisearch2"}
    # Bilibili 30251 Hi-Res FLAC won and is wrapped behind localhost loopback header proxy
    assert res["source"] == "bili"
    assert res["codec"] == "flac"
    assert res["actual_quality"] == "hires"
    assert res["url"].startswith("http://127.0.0.1:") and "/stream/" in res["url"]
    assert res["cover_url"] == "https://i1.hdslb.com/bfs/archive/dayu.jpg"
    assert res["duration_s"] == 316
    assert "bilibili.com" in res["headers"].get("Referer", "")


def test_resolution_cache_ttl_lru_256_defensive_copy_and_dead_proxy_invalidation(
    monkeypatch: pytest.MonkeyPatch,
):
    now_box = [1000.0]
    monkeypatch.setattr(fb_mod.time, "monotonic", lambda: now_box[0])

    calls = _install_fake_ytdlp(
        monkeypatch,
        lambda q, _o: {
            "entries": [
                {
                    "title": f"{q} Official Audio",
                    "uploader": "Artist - Topic",
                    "duration": 200,
                    "ext": "webm",
                    "acodec": "opus",
                    "abr": 140.0,
                    "http_headers": {"User-Agent": "UA-1"},
                    "url": "https://rr1---sn.googlevideo.com/videoplayback?id=cached",
                }
            ]
        },
    )

    first = resolve_via_universal_fallback("Ditto", "NewJeans")
    assert first is not None and len(calls) == 1
    # Mutating caller result must never poison cached entry
    first["url"] = "https://mutated.invalid/poison"
    first["headers"]["User-Agent"] = "POISON"

    second = resolve_via_universal_fallback("Ditto", "NewJeans")
    assert second is not None and len(calls) == 1
    assert second["url"] == "https://rr1---sn.googlevideo.com/videoplayback?id=cached"
    assert second["headers"]["User-Agent"] == "UA-1"
    assert universal_fallback_cache_stats()["hits"] >= 1

    # Advance monotonic clock past 20-minute TTL -> cache expires and re-resolves
    now_box[0] += FALLBACK_CACHE_TTL_S + 1.0
    third = resolve_via_universal_fallback("Ditto", "NewJeans")
    assert third is not None and len(calls) == 2

    # Bounded LRU 256 eviction check
    clear_universal_fallback_cache()
    for i in range(FALLBACK_CACHE_MAX_ENTRIES + 8):
        fb_mod._RESOLUTION_CACHE.put(
            (f"song_{i}", "artist", ""),
            {
                "url": f"https://rr1---sn.googlevideo.com/videoplayback?id={i}",
                "codec": "opus",
                "actual_quality": "exhigh",
                "badge_text": "YouTube Opus HQ",
                "source": "youtube",
                "source_label": "YouTube 音频",
                "cover_url": "",
                "duration_s": 200,
                "headers": {},
            },
        )
    stats = universal_fallback_cache_stats()
    assert stats["size"] == FALLBACK_CACHE_MAX_ENTRIES
    assert stats["evictions"] == 8

    # Stale Bilibili proxy URLs are automatically invalidated after proxy shutdown
    clear_universal_fallback_cache()
    bili_proxied = ensure_bili_header_proxy_url("https://upos-sz-mirrorcos.bilivideo.com/cache_test.m4s")
    fb_mod._RESOLUTION_CACHE.put(
        ("cached_bili", "artist", ""),
        {
            "url": bili_proxied,
            "codec": "aac",
            "actual_quality": "exhigh",
            "badge_text": "B站 320k M4A",
            "source": "bili",
            "source_label": "哔哩哔哩",
            "cover_url": "",
            "duration_s": 210,
            "headers": {"Referer": "https://www.bilibili.com/"},
        },
    )
    assert fb_mod._RESOLUTION_CACHE.get(("cached_bili", "artist", "")) is not None
    shutdown_bili_header_proxy()
    assert fb_mod._RESOLUTION_CACHE.get(("cached_bili", "artist", "")) is None


def test_stop_cancellation_and_direct_bili_provider_backup(monkeypatch: pytest.MonkeyPatch):
    calls = _install_fake_ytdlp(monkeypatch, lambda _q, _o: pytest.fail("Should not call yt_dlp when cancelled"))
    assert resolve_via_universal_fallback("Ditto", "NewJeans", stop=lambda: True) is None
    assert not calls

    # When both ytsearch2 and bilisearch2 raise errors, direct BilibiliMusicProvider rescues
    def _boom(_q, _o):
        raise RuntimeError("simulated yt_dlp extractor outage")

    _install_fake_ytdlp(monkeypatch, _boom)

    class _FakeBiliProvider:
        def search(self, query, **_kwargs):
            return SearchPage(
                "bilibili_music",
                (
                    CatalogItem(
                        "bilibili_music",
                        "BV1Mq4y1U7Lw",
                        "music",
                        "周深 大鱼 无损原版",
                        creators=("周深",),
                        duration=315.0,
                        source_url="https://www.bilibili.com/video/BV1Mq4y1U7Lw",
                    ),
                ),
            )

        def detail(self, item, **_kwargs):
            return (
                DownloadOption(
                    "bilibili_music",
                    item.item_id,
                    "cid42-audio-30251",
                    title=item.title,
                    url="https://upos-sz-mirrorcos.bilivideo.com/direct_hires.flac",
                    format="flac",
                    mime="audio/flac",
                    quality=AudioQuality(codec="flac", container="flac", lossless=True, label="Hi-Res FLAC"),
                    availability="public",
                    source_url=item.source_url,
                ),
            )

        def close(self):
            return None

    monkeypatch.setattr(fb_mod, "BilibiliMusicProvider", _FakeBiliProvider)
    res = resolve_via_universal_fallback("大鱼", "周深")
    assert res is not None
    assert res["source"] == "bili"
    assert res["codec"] == "flac"
    assert res["actual_quality"] == "hires"
    assert res["url"].startswith("http://127.0.0.1:") and "/stream/" in res["url"]
    assert res["duration_s"] == 315


# ============================================================================
# 4. Live Resolution Verification (`NewJeans - Ditto` & `周深 - 大鱼`)
# ============================================================================


@pytest.mark.network
def test_live_resolve_newjeans_ditto_and_zhoushen_dayu():
    ditto = resolve_via_universal_fallback("Ditto", "NewJeans", duration_hint_s=186)
    assert ditto is not None, "Live fallback failed to resolve NewJeans - Ditto"
    assert set(ditto.keys()) == _EXPECTED_RESULT_KEYS
    assert ditto["url"].startswith(("http://", "https://"))
    assert ditto["duration_s"] >= MIN_FULL_TRACK_DURATION_S
    assert ditto["codec"] in ("opus", "aac", "flac", "mp3", "m4a", "eac3")

    # Instant cache hit on re-click
    t0 = time.perf_counter()
    ditto_cached = resolve_via_universal_fallback("Ditto", "NewJeans", duration_hint_s=186)
    cache_ms = (time.perf_counter() - t0) * 1000.0
    assert ditto_cached == ditto
    assert cache_ms < 50.0

    dayu = resolve_via_universal_fallback("大鱼", "周深", duration_hint_s=316)
    assert dayu is not None, "Live fallback failed to resolve 周深 - 大鱼"
    assert set(dayu.keys()) == _EXPECTED_RESULT_KEYS
    assert dayu["url"].startswith(("http://", "https://"))
    assert dayu["duration_s"] >= MIN_FULL_TRACK_DURATION_S

    # Verify Range fetch actually streams real audio bytes with 200/206
    for track_res in (ditto, dayu):
        resp = requests.get(track_res["url"], headers={"Range": "bytes=0-63"}, timeout=10)
        assert resp.status_code in (200, 206)
        assert len(resp.content) > 0


@pytest.mark.network
def test_live_bili_header_proxy_streams_real_upos_with_206():
    entries, had_err = fb_mod._extract_ytdlp_entries("bilisearch1:周深 大鱼 Hi-Res 无损")
    if had_err or not entries:
        pytest.skip("Bilibili search transiently unavailable from current IP")
    mat = fb_mod._materialize_candidate(entries[0], source_hint="bili")
    assert mat is not None
    assert mat["source"] == "bili"
    assert mat["url"].startswith("http://127.0.0.1:") and "/stream/" in mat["url"]
    assert mat["duration_s"] >= MIN_FULL_TRACK_DURATION_S

    resp = requests.get(mat["url"], headers={"Range": "bytes=0-63"}, timeout=10)
    assert resp.status_code == 206
    assert len(resp.content) == 64
    assert resp.headers.get("Content-Range", "").startswith("bytes 0-63/")
