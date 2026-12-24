"""COZONE Studio v1.30 S13 offline regression suite.

Covers:
1. YouTube/webcam HLS manifest expiry epoch parsing (`?expire=...`, `/expire/.../`, ms epoch, invalid forms).
2. Pre-expiry proactive refresh (5-minute default margin, cache eviction, sync & timer-driven refresher).
3. Bounded 8-worker concurrent active-category probe pool (`probe_active_category`, `ProbeCancelToken`).
4. Strict SSRF public-IP validation (loopback, IPv6 ::1, localhost, RFC1918, metadata IP, DNS rebinding, HLS segment SSRF).
5. Stream liveness & latency ranking (fastest mirrors float up, unreachable/restricted/SSRF channels demote cleanly).
6. Atomic JSON health persistence (immediate atomic swap even with deferred flush_delay, failure rollback, LF/UTF-8 hygiene).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from cozone.core import live_catalog, live_health, live_probe, live_youtube_resolver
from cozone.core.live_catalog import (
    FEATURED_LIVE_CHANNELS,
    MAINLAND_VERIFIED_CHANNELS,
    LiveChannel,
    all_builtin_live_channels,
    best_mirror_for_channel,
    filter_active_category_channels,
    ordered_backup_urls_for_channel,
    rank_channels_by_health,
)
from cozone.core.live_health import LiveHealth, LiveHealthStatus, LiveHealthStore
from cozone.core.live_probe import (
    ACTIVE_CATEGORY_PROBE_WORKERS,
    LiveProbeResult,
    ProbeCancelToken,
    probe_active_category,
    probe_channel,
)
from cozone.core.live_youtube_resolver import (
    DEFAULT_PROACTIVE_REFRESH_MARGIN_SEC,
    YouTubeHlsProactiveRefresher,
    YouTubeLiveResolveResult,
    clear_youtube_resolve_cache,
    extract_hls_expiry_epoch,
    needs_proactive_refresh,
    next_proactive_refresh_delay,
    refresh_youtube_live_hls_if_needed,
    resolve_youtube_live_hls,
    seconds_until_hls_expiry,
)

ROOT = Path(__file__).resolve().parents[1]
TS_PREFIX = (b"\x47\x41\x01\x10\xff" + b"\x00" * 183) * 2


def _ch(
    key: str,
    url: str,
    *,
    name: str | None = None,
    category: str = "新闻资讯",
    country: str = "日本",
    source_type: str = "hls",
) -> LiveChannel:
    return LiveChannel(
        key=key,
        name=name or key,
        provider="S13Test",
        country=country,
        language="中文",
        category=category,
        url=url,
        source_type=source_type,
    )


# ---------------------------------------------------------------------------
# 1. HLS expiry query & path parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://rr1---sn-abc.googlevideo.com/videoplayback?sparams=expire,ei&expire=1765432100&ei=xyz",
            1765432100.0,
        ),
        (
            "https://manifest.googlevideo.com/api/manifest/hls_variant/expire/1765432199/ei/xyz/playlist/index.m3u8",
            1765432199.0,
        ),
        (
            "https://manifest.googlevideo.com/api/manifest/hls_playlist/source/yt_live_broadcast/expire/1765432250",
            1765432250.0,
        ),
        (
            "https://cdn.example.com/live/cam.m3u8?EXPIRE=1765432300&token=abc",
            1765432300.0,
        ),
        (
            "https://cdn.example.com/live/cam.m3u8?expires=1765432400&sig=ok",
            1765432400.0,
        ),
        (
            "https://cdn.example.com/live/expire=1765432500/index.m3u8",
            1765432500.0,
        ),
        (
            "https://manifest.googlevideo.com/api/manifest/hls_variant%2Fexpire%2F1765432600%2Findex.m3u8",
            1765432600.0,
        ),
        (
            "https://cdn.example.com/live/cam.m3u8?expire=1765432700000",
            1765432700.0,
        ),
        # `expire` takes precedence over `expires` if both appear
        (
            "https://cdn.example.com/live/cam.m3u8?expires=1765439999&expire=1765432800",
            1765432800.0,
        ),
    ],
)
def test_extract_hls_expiry_epoch_parses_query_and_path_formats(url: str, expected: float) -> None:
    assert extract_hls_expiry_epoch(url) == pytest.approx(expected)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "not-a-url",
        "file:///expire/1765432100/index.m3u8",
        "ftp://example.com/live.m3u8?expire=1765432100",
        "https://manifest.googlevideo.com/api/manifest/hls_variant/id/abc/index.m3u8",
        "https://rr1---sn.googlevideo.com/videoplayback?sparams=expire,ei&ei=xyz",
        "https://cdn.example.com/live.m3u8?expire=notanumber",
        "https://cdn.example.com/live.m3u8?expire=300",
        "https://cdn.example.com/live.m3u8?expire=-1765432100",
        "https://cdn.example.com/expire/not_digits/index.m3u8",
    ],
)
def test_extract_hls_expiry_epoch_returns_none_for_missing_or_invalid(url: str) -> None:
    assert extract_hls_expiry_epoch(url) is None


# ---------------------------------------------------------------------------
# 2. Pre-expiry proactive refresh (5-minute window + refresher + cache awareness)
# ---------------------------------------------------------------------------


def test_needs_proactive_refresh_default_5min_boundary_and_delays() -> None:
    assert DEFAULT_PROACTIVE_REFRESH_MARGIN_SEC == 300.0
    expiry = 1_765_000_600.0
    path_url = f"https://manifest.googlevideo.com/api/manifest/hls_variant/expire/{int(expiry)}/index.m3u8"
    query_url = f"https://rr2---sn.googlevideo.com/videoplayback?expire={int(expiry)}&mime=video/mp4"
    static_url = "https://93.184.216.34/live/no_expiry.m3u8"

    for url in (path_url, query_url):
        assert seconds_until_hls_expiry(url, now=expiry - 301.0) == pytest.approx(301.0)
        assert needs_proactive_refresh(url, now=expiry - 301.0) is False
        assert next_proactive_refresh_delay(url, now=expiry - 301.0) == pytest.approx(1.0)

        # Exactly 5 minutes (300s) before expiry triggers proactive refresh
        assert needs_proactive_refresh(url, now=expiry - 300.0) is True
        assert next_proactive_refresh_delay(url, now=expiry - 300.0) == pytest.approx(0.0)

        # Inside 5-minute window and past expiry both trigger refresh
        assert needs_proactive_refresh(url, now=expiry - 60.0) is True
        assert needs_proactive_refresh(url, now=expiry + 120.0) is True

        # Custom margin respected
        assert needs_proactive_refresh(url, margin_seconds=60.0, now=expiry - 90.0) is False
        assert needs_proactive_refresh(url, margin_seconds=60.0, now=expiry - 60.0) is True

    # Non-expiring static HLS stream never triggers spurious refresh
    assert seconds_until_hls_expiry(static_url, now=expiry) is None
    assert needs_proactive_refresh(static_url, now=expiry) is False
    assert next_proactive_refresh_delay(static_url, now=expiry) is None


def test_proactive_refresh_helper_skips_fresh_and_refreshes_near_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_youtube_resolve_cache()
    now = 1_765_000_000.0
    source_url = "https://www.youtube-nocookie.com/embed/r8N6IsoIkTk"
    fresh_hls = f"https://manifest.googlevideo.com/api/manifest/hls_variant/expire/{int(now + 1800)}/index.m3u8"
    expiring_hls = f"https://manifest.googlevideo.com/api/manifest/hls_variant/expire/{int(now + 240)}/index.m3u8"
    renewed_hls = f"https://manifest.googlevideo.com/api/manifest/hls_variant/expire/{int(now + 21600)}/index.m3u8"

    resolve_calls: list[tuple[str, bool]] = []

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            resolve_calls.append((url, download))
            return {
                "id": "r8N6IsoIkTk",
                "title": "Venice 4K Webcam",
                "is_live": True,
                "live_status": "is_live",
                "manifest_url": renewed_hls,
            }

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _FakeYDL)
    monkeypatch.setattr(live_youtube_resolver.live_catalog, "validate_public_http_url", lambda u, **kw: u)

    # 1. Fresh HLS URL (> 5 min left): zero upstream calls, returns None
    assert refresh_youtube_live_hls_if_needed(source_url, fresh_hls, now=now) is None
    assert resolve_calls == []

    # 2. Expiring HLS URL (240s left <= 300s margin): bypasses cache and fetches renewed URL
    res = refresh_youtube_live_hls_if_needed(source_url, expiring_hls, now=now)
    assert res is not None and res.ok is True
    assert res.hls_url == renewed_hls
    assert res.expires_at == pytest.approx(now + 21600)
    assert res.needs_refresh(now=now) is False
    assert res.needs_refresh(now=now + 21600 - 300) is True
    assert len(resolve_calls) == 1

    # 3. Cancelled token short-circuits without calling upstream
    cancel_ev = threading.Event()
    cancel_ev.set()
    res_cancel = refresh_youtube_live_hls_if_needed(source_url, expiring_hls, now=now, cancel=cancel_ev)
    assert res_cancel is not None and res_cancel.ok is False and "取消" in res_cancel.error
    assert len(resolve_calls) == 1

    # 4. Custom resolver returning loopback SSRF URL is rejected (using real validate_public_http_url)
    monkeypatch.undo()
    res_ssrf = refresh_youtube_live_hls_if_needed(
        source_url,
        expiring_hls,
        now=now,
        resolver=lambda *_a, **_kw: YouTubeLiveResolveResult(
            ok=True,
            hls_url="http://127.0.0.1:8080/expire/1765999999/index.m3u8",
            video_id="r8N6IsoIkTk",
            is_live=True,
        ),
    )
    assert res_ssrf is not None and res_ssrf.ok is False and "安全" in res_ssrf.error


def test_resolve_youtube_live_hls_evicts_cached_entry_before_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_youtube_resolve_cache()
    base_now = time.time()
    # First resolution returns a URL expiring in 3600s (cached), second returns +7200s
    urls = [
        f"https://manifest.googlevideo.com/api/manifest/hls_variant/expire/{int(base_now + 3600)}/index.m3u8",
        f"https://manifest.googlevideo.com/api/manifest/hls_variant/expire/{int(base_now + 7200)}/index.m3u8",
    ]
    call_idx = [0]

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            u = urls[min(call_idx[0], len(urls) - 1)]
            call_idx[0] += 1
            return {"id": "CAMEXPIRE01", "title": "Shibuya Live", "is_live": True, "manifest_url": u}

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _FakeYDL)
    monkeypatch.setattr(live_youtube_resolver.live_catalog, "validate_public_http_url", lambda u, **kw: u)

    r1 = resolve_youtube_live_hls("https://www.youtube.com/watch?v=CAMEXPIRE01", use_cache=True)
    assert r1.ok is True and r1.hls_url == urls[0]
    assert r1.expires_at == pytest.approx(int(base_now + 3600))
    assert call_idx[0] == 1

    # Immediate second call hits cache
    r2 = resolve_youtube_live_hls("https://www.youtube.com/watch?v=CAMEXPIRE01", use_cache=True)
    assert r2.ok is True and r2.hls_url == urls[0]
    assert call_idx[0] == 1

    # Advance wall clock to 200s before expiry (inside 5-min proactive refresh window) -> cache auto-evicts!
    monkeypatch.setattr(live_youtube_resolver.time, "time", lambda: base_now + 3400.0)
    r3 = resolve_youtube_live_hls("https://www.youtube.com/watch?v=CAMEXPIRE01", use_cache=True)
    assert r3.ok is True and r3.hls_url == urls[1]
    assert call_idx[0] == 2


def test_youtube_hls_proactive_refresher_sync_and_timer_lifecycle() -> None:
    t0 = 1_765_000_000.0
    hls_v1 = f"https://manifest.googlevideo.com/api/manifest/hls_variant/expire/{int(t0 + 1800)}/v1/index.m3u8"
    hls_v2 = f"https://manifest.googlevideo.com/api/manifest/hls_variant/expire/{int(t0 + 7200)}/v2/index.m3u8"
    hls_v3 = f"https://manifest.googlevideo.com/api/manifest/hls_variant/expire/{int(t0 + 14400)}/v3/index.m3u8"
    queue = [hls_v2, hls_v3]

    def _fake_resolver(source_url, **kwargs):
        assert kwargs.get("use_cache") is False
        nxt = queue.pop(0)
        return YouTubeLiveResolveResult(ok=True, hls_url=nxt, video_id="WEBCAM00001", is_live=True)

    refresher = YouTubeHlsProactiveRefresher(
        "https://www.youtube-nocookie.com/embed/WEBCAM00001",
        hls_v1,
        margin_seconds=300.0,
        resolver=_fake_resolver,
        min_reschedule_sec=5.0,
    )
    try:
        assert refresher.current_expiry_epoch == pytest.approx(t0 + 1800)
        assert refresher.needs_refresh(now=t0 + 1000) is False
        assert refresher.refresh_if_needed(now=t0 + 1000) is None
        assert refresher.refresh_count == 0

        # Enter 5-min window -> sync refresh swaps to v2
        res1 = refresher.refresh_if_needed(now=t0 + 1550)
        assert res1 is not None and res1.ok is True and res1.hls_url == hls_v2
        assert refresher.current_hls_url == hls_v2
        assert refresher.current_expiry_epoch == pytest.approx(t0 + 7200)
        assert refresher.refresh_count == 1

        # Background timer fires when clock is 0.03s before v2's refresh deadline
        refreshed_ev = threading.Event()
        seen: list[str] = []
        clock_val = [t0 + 7200 - 300.0 - 0.03]

        def _now_fn() -> float:
            # Advance clock into the refresh window right after timer arming
            val = clock_val[0]
            clock_val[0] = t0 + 7200 - 295.0
            return val

        armed = refresher.start(
            on_refreshed=lambda r: (seen.append(r.hls_url), refreshed_ev.set()),
            now_fn=_now_fn,
        )
        assert armed is True
        assert refreshed_ev.wait(timeout=3.0)
        assert seen == [hls_v3]
        assert refresher.current_hls_url == hls_v3
        assert refresher.refresh_count == 2
    finally:
        refresher.stop()
        assert refresher.is_stopped is True
        # Post-stop calls are clean no-ops
        assert refresher.refresh_if_needed(now=t0 + 999_999) is None


# ---------------------------------------------------------------------------
# 3. Bounded 8-worker concurrent active-category probe & cancellation
# ---------------------------------------------------------------------------


def test_probe_active_category_caps_workers_at_8_and_filters_category() -> None:
    assert ACTIVE_CATEGORY_PROBE_WORKERS == 8

    lock = threading.Lock()
    active = 0
    peak = 0
    probed_keys: list[str] = []

    channels = [
        _ch(f"news-{i:02d}", f"https://93.184.216.{10 + i}/live.ts", category="新闻", source_type="stream")
        for i in range(24)
    ] + [
        _ch("sports-01", "https://93.184.216.90/sports.ts", category="体育赛事", source_type="stream"),
        _ch(
            "yt-cam-01",
            "https://www.youtube-nocookie.com/embed/r8N6IsoIkTk",
            category="新闻资讯",
            source_type="youtube_live",
        ),
    ]

    def _fake_probe(ch: LiveChannel, *, cancel=None) -> LiveProbeResult:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            probed_keys.append(ch.key)
        time.sleep(0.025)
        with lock:
            active -= 1
        return LiveProbeResult(key=ch.key, status=LiveHealthStatus.REACHABLE, latency_ms=50)

    # Requesting 64 workers MUST clamp strictly to <= 8
    report = probe_active_category(
        channels,
        category="新闻资讯",
        max_workers=64,
        probe_fn=_fake_probe,
    )
    assert report.cancelled is False
    assert report.probed_count == 24
    assert report.reachable_count == 24
    assert report.failed_count == 0
    assert "sports-01" not in probed_keys
    assert "yt-cam-01" not in probed_keys
    assert 2 <= peak <= ACTIVE_CATEGORY_PROBE_WORKERS, f"Expected 2..8 concurrent workers, got {peak}"


def test_probe_active_category_cancellation_token_stops_queued_work_and_preserves_health(tmp_path: Path) -> None:
    now = 1_850_000_000.0
    health_path = tmp_path / "cancel-health.json"
    store = LiveHealthStore(health_path)
    store.record_probe("ch-00", status=LiveHealthStatus.VERIFIED, latency_ms=40, tested_at=now, ttl_sec=900)
    before_json = health_path.read_text(encoding="utf-8")

    channels = [
        _ch(f"ch-{i:02d}", f"https://93.184.216.{10 + i}/live.ts", category="综合频道", source_type="stream")
        for i in range(30)
    ]

    # 1. Already-cancelled ProbeCancelToken performs 0 probes
    pre_token = ProbeCancelToken()
    pre_token.cancel()
    called_pre: list[str] = []
    pre_report = probe_active_category(
        channels,
        category="综合频道",
        cancel=pre_token,
        health_store=store,
        probe_fn=lambda ch: (called_pre.append(ch.key), LiveProbeResult(ch.key, LiveHealthStatus.REACHABLE, 10))[1],
    )
    assert pre_report.cancelled is True
    assert pre_report.probed_count == 0
    assert pre_report.persisted is False
    assert called_pre == []

    # 2. Mid-flight cancellation via ProbeCancelToken halts remaining queued channels promptly
    mid_token = ProbeCancelToken()
    started_keys: list[str] = []
    started_lock = threading.Lock()

    def _slow_probe(ch: LiveChannel, *, cancel=None) -> LiveProbeResult:
        with started_lock:
            started_keys.append(ch.key)
            if len(started_keys) >= 3:
                mid_token.cancel()
        for _ in range(10):
            if cancel is not None and cancel():
                return LiveProbeResult(ch.key, LiveHealthStatus.FAILED, latency_ms=0, message="已取消检测")
            time.sleep(0.01)
        return LiveProbeResult(ch.key, LiveHealthStatus.REACHABLE, latency_ms=60, checked_at=now)

    mid_report = probe_active_category(
        channels,
        category="综合频道",
        max_workers=4,
        cancel=mid_token,
        health_store=store,
        now=now,
        probe_fn=_slow_probe,
    )
    assert mid_report.cancelled is True
    assert mid_report.persisted is False
    assert len(started_keys) < len(channels), f"Cancellation failed to stop remaining channels: {len(started_keys)}"
    # Existing verified health on disk must remain untouched by aborted probe
    assert health_path.read_text(encoding="utf-8") == before_json
    assert store.get("ch-00").status == LiveHealthStatus.VERIFIED


# ---------------------------------------------------------------------------
# 4. Strict SSRF public-IP validation & loopback rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/live.m3u8",
        "http://127.0.0.1:8080/live.ts",
        "http://[::1]:8000/live.m3u8",
        "http://localhost/live.m3u8",
        "http://sub.localhost/live.m3u8",
        "http://10.0.0.12/live.m3u8",
        "http://192.168.1.50/live.ts",
        "http://172.16.0.5/live.ts",
        "http://169.254.169.254/latest/meta-data",
        "http://[::ffff:127.0.0.1]/live.ts",
        "file:///etc/passwd",
    ],
)
def test_ssrf_loopback_and_private_urls_rejected_before_network(
    bad_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    network_calls: list[str] = []

    def _forbidden_fetch(url, **kwargs):
        network_calls.append(url)
        raise AssertionError(f"SSRF URL must never reach fetch_document: {url}")

    monkeypatch.setattr(live_probe, "fetch_document", _forbidden_fetch)

    ch = _ch("evil-ssrf", bad_url, category="新闻资讯")
    single = probe_channel(ch, resolve_dns=True)
    assert single.status == LiveHealthStatus.FAILED
    assert single.latency_ms == 0
    assert network_calls == []

    report = probe_active_category([ch], category="新闻资讯", resolve_dns=True)
    assert report.probed_count == 1
    assert report.failed_count == 1
    assert report.reachable_count == 0
    assert report.skipped_ssrf_keys == ("evil-ssrf",)
    assert network_calls == []


def test_ssrf_dns_rebinding_and_hls_loopback_segment_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Hostname resolving via DNS to 127.0.0.1 or mixed [public, RFC1918] is strictly rejected
    def _fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "loopback.rebind.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))]
        if host == "mixed.rebind.test":
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port)),
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.8", port)),
            ]
        raise socket.gaierror("offline")

    monkeypatch.setattr(live_catalog.socket, "getaddrinfo", _fake_getaddrinfo)
    fetched: list[str] = []
    monkeypatch.setattr(live_probe, "fetch_document", lambda u, **kw: (fetched.append(u), None)[1])

    report = probe_active_category(
        [
            _ch("rebind-1", "https://loopback.rebind.test/live.m3u8", category="新闻资讯"),
            _ch("rebind-2", "https://mixed.rebind.test/live.m3u8", category="新闻资讯"),
        ],
        category="新闻资讯",
        resolve_dns=True,
    )
    assert set(report.skipped_ssrf_keys) == {"rebind-1", "rebind-2"}
    assert report.failed_count == 2
    assert fetched == []

    # 2. Public HLS manifest pointing to a loopback segment is rejected before segment fetch
    seg_calls: list[str] = []

    def _playlist_with_loopback_seg(url, **kwargs):
        seg_calls.append(url)
        if url == "https://93.184.216.34/live.m3u8":
            return SimpleNamespace(
                status=200,
                url=url,
                content_type="application/vnd.apple.mpegurl",
                body=b"#EXTM3U\n#EXTINF:4,\nhttp://127.0.0.1:9999/internal.ts\n",
            )
        raise AssertionError(f"Loopback HLS segment must never be fetched: {url}")

    monkeypatch.setattr(live_probe, "fetch_document", _playlist_with_loopback_seg)
    res = probe_channel(_ch("hls-ssrf-seg", "https://93.184.216.34/live.m3u8"), resolve_dns=True)
    assert res.status == LiveHealthStatus.FAILED
    assert "公开地址" in res.message
    assert seg_calls == ["https://93.184.216.34/live.m3u8"]


# ---------------------------------------------------------------------------
# 5. Liveness & latency ranking (fastest mirrors float up, unreachable demote)
# ---------------------------------------------------------------------------


def test_probe_active_category_ranks_fastest_mirrors_up_and_demotes_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_850_000_000.0
    health_path = tmp_path / "ranked-health.json"
    # Explicitly test production deferred flush_delay_sec=30.0 to prove atomic immediate save!
    store = LiveHealthStore(health_path, flush_delay_sec=30.0)
    try:
        ch_dead_primary = _ch("nhk-1", "https://93.184.216.10/nhk.m3u8", name="NHK World", category="新闻资讯")
        ch_slow_mirror = _ch("nhk-2", "https://93.184.216.11/nhk.m3u8", name="NHK World 线路2", category="新闻资讯")
        ch_fast_mirror = _ch("nhk-3", "https://93.184.216.12/nhk.m3u8", name="NHK World 线路3", category="新闻资讯")
        ch_med_other = _ch("bbc-1", "https://93.184.216.13/bbc.m3u8", name="BBC News", category="新闻资讯")
        ch_restricted = _ch("geo-1", "https://93.184.216.14/geo.m3u8", name="Geo News", category="新闻资讯")
        ch_ssrf = _ch("ssrf-1", "http://127.0.0.1/local.m3u8", name="Loopback Trap", category="新闻资讯")
        ch_other_cat = _ch("sport-1", "https://93.184.216.15/sport.m3u8", name="Sports 1", category="体育赛事")

        synthetic = {
            "nhk-1": LiveProbeResult("nhk-1", LiveHealthStatus.FAILED, latency_ms=20, message="频道不存在或已下线", checked_at=now),
            "nhk-2": LiveProbeResult("nhk-2", LiveHealthStatus.REACHABLE, latency_ms=480, checked_at=now),
            "nhk-3": LiveProbeResult("nhk-3", LiveHealthStatus.REACHABLE, latency_ms=45, checked_at=now),
            "bbc-1": LiveProbeResult("bbc-1", LiveHealthStatus.VERIFIED, latency_ms=175, checked_at=now),
            "geo-1": LiveProbeResult("geo-1", LiveHealthStatus.RESTRICTED, latency_ms=30, message="内容受地区或权限限制", checked_at=now),
        }

        catalog = [ch_dead_primary, ch_slow_mirror, ch_med_other, ch_restricted, ch_ssrf, ch_fast_mirror, ch_other_cat]
        report = probe_active_category(
            catalog,
            category="新闻资讯",
            max_workers=8,
            health_store=store,
            now=now,
            probe_fn=lambda ch: synthetic[ch.key],
        )

        assert report.cancelled is False
        assert report.persisted is True
        assert report.skipped_ssrf_keys == ("ssrf-1",)
        assert report.probed_count == 6
        assert report.reachable_count == 3
        assert report.failed_count == 3

        # Fastest mirror floats to #1, healthy channels ordered by latency, unreachable/SSRF/restricted demoted to tail
        ranked_keys = [ch.key for ch in report.ranked_channels]
        assert ranked_keys[:3] == ["nhk-3", "bbc-1", "nhk-2"]
        assert set(ranked_keys[3:]) == {"nhk-1", "ssrf-1", "geo-1"}
        assert ranked_keys[-1] == "geo-1"  # RESTRICTED sinks even below FAILED

        # Sibling mirror helpers immediately surface fastest NHK mirror (nhk-3) first & dead primary last
        assert best_mirror_for_channel(ch_dead_primary, store, channels=catalog, now=now).key == "nhk-3"
        assert ordered_backup_urls_for_channel(ch_dead_primary, store, catalog=catalog, now=now) == (
            ch_fast_mirror.url,
            ch_slow_mirror.url,
            ch_dead_primary.url,
        )

        # Atomic JSON persisted immediately despite flush_delay_sec=30.0 (zero .tmp, pure UTF-8 LF)
        assert health_path.is_file()
        assert list(tmp_path.glob("*.tmp")) == []
        raw_bytes = health_path.read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" not in raw_bytes
        parsed = json.loads(raw_bytes.decode("utf-8"))
        assert parsed["records"]["nhk-3"]["latency_ms"] == 45
        assert parsed["records"]["nhk-1"]["status"] == "failed"

        # Fresh LiveHealthStore reload reproduces identical ranking
        reloaded = LiveHealthStore(health_path)
        reloaded_ranked = [
            ch.key
            for ch in rank_channels_by_health(
                filter_active_category_channels(catalog, "新闻资讯"),
                health_store=reloaded,
                now=now,
            )
        ]
        assert reloaded_ranked == ranked_keys
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. Atomic persistence rollback on replace failure & catalog integrity / LF hygiene
# ---------------------------------------------------------------------------


def test_atomic_health_save_preserves_previous_file_on_replace_error_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_850_000_000.0
    health_path = tmp_path / "atomic-probe.json"
    store = LiveHealthStore(health_path, flush_delay_sec=10.0)
    try:
        ch_a = _ch("a", "https://93.184.216.20/a.ts", source_type="stream")
        ch_b = _ch("b", "https://93.184.216.21/b.ts", source_type="stream")

        rep1 = probe_active_category(
            [ch_a],
            health_store=store,
            now=now,
            probe_fn=lambda ch: LiveProbeResult(ch.key, LiveHealthStatus.REACHABLE, latency_ms=55, checked_at=now),
        )
        assert rep1.persisted is True
        snapshot_before = health_path.read_text(encoding="utf-8")

        # Inject atomic replace failure: previous valid JSON stays intact, zero .tmp leftovers, persisted=False
        orig_replace = live_health.os.replace
        monkeypatch.setattr(
            live_health.os,
            "replace",
            lambda _s, _d: (_ for _ in ()).throw(OSError("simulated disk replace failure")),
        )
        rep2 = probe_active_category(
            [ch_b],
            health_store=store,
            now=now + 5,
            probe_fn=lambda ch: LiveProbeResult(ch.key, LiveHealthStatus.REACHABLE, latency_ms=88, checked_at=now + 5),
        )
        assert rep2.persisted is False
        assert store.last_write_error != ""
        assert health_path.read_text(encoding="utf-8") == snapshot_before
        assert list(tmp_path.glob("*.tmp")) == []

        # Once disk recovers, save_atomic() commits both records cleanly
        monkeypatch.setattr(live_health.os, "replace", orig_replace)
        assert store.save_atomic() is True
        assert store.last_write_error == ""
        reloaded = LiveHealthStore(health_path)
        assert reloaded.get("a").latency_ms == 55
        assert reloaded.get("b").latency_ms == 88
    finally:
        store.close()


def test_probe_active_category_end_to_end_via_probe_channel_and_event_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_850_000_000.0
    delays = {
        "https://93.184.216.30/slow.ts": 0.06,
        "https://93.184.216.31/fast.ts": 0.005,
        "https://93.184.216.32/dead.ts": 0.005,
    }

    def _fake_fetch(url, **kwargs):
        time.sleep(delays.get(url, 0.005))
        if url.endswith("dead.ts"):
            return SimpleNamespace(status=404, body=b"", content_type="text/plain", url=url)
        return SimpleNamespace(status=200, body=TS_PREFIX, content_type="video/mp2t", url=url)

    monkeypatch.setattr(live_probe, "fetch_document", _fake_fetch)
    store = LiveHealthStore(tmp_path / "e2e-health.json")
    try:
        ch_slow = _ch("e2e-slow", "https://93.184.216.30/slow.ts", name="CCTV-1 综合", category="综合频道", source_type="stream")
        ch_dead = _ch("e2e-dead", "https://93.184.216.32/dead.ts", name="CCTV-1 综合 线路2", category="综合频道", source_type="stream")
        ch_fast = _ch("e2e-fast", "https://93.184.216.31/fast.ts", name="CCTV-1 综合 线路3", category="综合频道", source_type="stream")
        ch_loopback = _ch("e2e-ssrf", "http://127.0.0.1/trap.ts", name="CCTV-1 综合 线路4", category="综合频道", source_type="stream")

        ev = threading.Event()
        report = probe_active_category(
            [ch_dead, ch_slow, ch_loopback, ch_fast],
            category="综合频道",
            max_workers=8,
            cancel=ev,
            health_store=store,
            resolve_dns=True,
            now=now,
        )
        assert report.cancelled is False
        assert report.persisted is True
        assert report.reachable_count == 2
        assert report.failed_count == 2
        assert report.skipped_ssrf_keys == ("e2e-ssrf",)
        # Fastest reachable floats above slower reachable; unreachable/SSRF sink to bottom
        ranked_keys = [ch.key for ch in report.ranked_channels]
        assert ranked_keys[0] == "e2e-fast"
        assert ranked_keys[1] == "e2e-slow"
        assert set(ranked_keys[2:]) == {"e2e-dead", "e2e-ssrf"}
    finally:
        store.close()


def test_builtin_live_channels_intact_and_s13_files_pure_utf8_lf() -> None:
    # Ensure zero pre-configured built-in channels were removed
    assert len(MAINLAND_VERIFIED_CHANNELS) >= 50
    assert len(FEATURED_LIVE_CHANNELS) >= 30
    assert len(all_builtin_live_channels()) >= 100

    # Pure UTF-8 LF (zero BOM, zero CRLF) across all S13 target files
    targets = (
        ROOT / "cozone" / "core" / "live_catalog.py",
        ROOT / "cozone" / "core" / "live_youtube_resolver.py",
        ROOT / "cozone" / "core" / "live_health.py",
        ROOT / "cozone" / "core" / "live_probe.py",
        ROOT / "tests" / "test_v130_s13_live_catalog_probe.py",
    )
    for path in targets:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {path}"
        raw.decode("utf-8")
