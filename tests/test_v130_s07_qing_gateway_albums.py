"""v1.3.0 S07 offline verification suite:
1. QingGateway multi-node EWMA latency ranking & 45s soft circuit breaker (open/half-open/closed)
   with immediate zero-stall failover on timeouts and JSON errors.
2. Full multi-batch pagination & hydration for NetEase & QQ Music playlists (>100 / >500 tracks).
3. Hardened Kugou, Kuwo, and Migu official album tracklist & track_number extraction/ordering.
"""
from __future__ import annotations

import json
import socket
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core import qing_gateway as QG
from cozone.core import qing_music_provider as QP
from cozone.core.media_transport import MediaCancelled, MetadataResponse
from cozone.core.qing_gateway import (
    BASES,
    CACHE_TTL_S,
    CIRCUIT_BREAKER_COOLDOWN_S,
    EWMA_ALPHA,
    FAST_TIMEOUT_S,
    MASTER_LEVELS,
    PRIMARY_BASE,
    SOFT_BREAKER_COOLDOWN_S,
    SOURCES,
    QingGateway,
    QingGatewayError,
    normalize_gateway_metadata,
    reset_gateway_circuit_breaker,
    should_trip_gateway_error,
    signed_headers,
)
from cozone.core.qing_music_provider import (
    PLAYLIST_BATCH_SIZE,
    PLAYLIST_MAX_TRACKS,
    QingLineProvider,
    QingMiguProvider,
    extract_track_number,
    fetch_kugou_album_tracks,
    fetch_kuwo_album_tracks,
    fetch_migu_album_tracks,
    fetch_netease_playlist,
    fetch_qing_playlist,
    fetch_qq_playlist,
    reset_qing_circuit_breakers,
)


@pytest.fixture(autouse=True)
def _strict_offline_and_clean_breakers(monkeypatch: pytest.MonkeyPatch):
    """Forbid all real network I/O and isolate circuit breakers per test."""

    def _forbid(*args, **kwargs):
        raise AssertionError(f"S07 offline test attempted real socket/DNS I/O: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid)
    reset_qing_circuit_breakers()
    reset_gateway_circuit_breaker()
    yield
    reset_qing_circuit_breakers()
    reset_gateway_circuit_breaker()


class _RawHTTPResp:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self.status = status

    def read(self, amount: int = -1) -> bytes:
        return self._body if amount is None or amount < 0 else self._body[:amount]

    def close(self) -> None:
        return None


def _json_resp(payload: dict, status: int = 200) -> _RawHTTPResp:
    return _RawHTTPResp(json.dumps(payload).encode("utf-8"), status=status)


# ============================================================================
# 1. QingGateway Multi-Node EWMA Ranking & 45s Soft Circuit Breaker
# ============================================================================


def test_gateway_public_constants_and_legacy_contract_preserved() -> None:
    assert BASES[0] == "https://qt.haitangw.net/v1"
    assert PRIMARY_BASE == "https://qt.haitangw.net/v1"
    assert "https://musicserver.haitangw.cc/v1" in BASES
    assert FAST_TIMEOUT_S == 1.8
    assert CIRCUIT_BREAKER_COOLDOWN_S == 60.0
    assert SOFT_BREAKER_COOLDOWN_S == 45.0
    assert CACHE_TTL_S == 60
    assert 0.0 < EWMA_ALPHA <= 1.0
    assert SOURCES == ("wy", "qq", "kw", "kg", "mg", "bili")
    assert "jymaster" in MASTER_LEVELS
    assert callable(signed_headers)
    assert callable(normalize_gateway_metadata)
    assert should_trip_gateway_error("青听音乐网关返回的数据无法解析") is True


def test_gateway_ewma_ranking_and_qt_healthy_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    qt_base = BASES[0]
    alt_base = BASES[1]
    clock = [1000.0]
    monkeypatch.setattr(QG.time, "monotonic", lambda: clock[0])

    # Simulated per-host latency (seconds) injected into the virtual clock on each call
    host_delays = {
        "qt.haitangw.net": 0.050,
        "musicserver.haitangw.cc": 0.045,
    }
    seen_hosts: list[tuple[str, str]] = []

    class _LatencyOpener:
        def open(self, request, timeout=None):
            _ = timeout
            parsed = urlsplit(request.full_url)
            host = parsed.hostname or ""
            seen_hosts.append((host, parsed.path))
            clock[0] += host_delays[host]
            if parsed.path.endswith("/gateway/ticket"):
                return _json_resp({"ticket": "tk-ewma", "expiresAt": int((time.time() + 3600) * 1000)})
            return _json_resp({"code": 0, "data": {"url": f"https://{host}/audio/ok.flac", "type": "flac"}})

    gw = QingGateway(opener=_LatencyOpener())

    # Cold start prioritizes qt.haitangw.net first
    assert gw.ranked_bases() == (qt_base, alt_base)

    # First resolve hits qt.haitangw.net and records EWMA (~50ms)
    res1 = gw.resolve("wy", "1001", "lossless")
    assert "qt.haitangw.net" in res1["url"]
    assert gw.ewma_latency_ms(qt_base) == pytest.approx(50.0, abs=1.0)
    assert gw.ranked_bases()[0] == qt_base

    # Even if alt_base is slightly faster (45ms vs 50ms), healthy qt stays prioritized
    gw.record_node_latency(alt_base, 45.0)
    assert gw.ranked_bases()[0] == qt_base

    # When qt degrades sharply (EWMA climbs to ~560ms while alt is 45ms), EWMA promotes alt_base!
    for _ in range(8):
        gw.record_node_latency(qt_base, 620.0)
    qt_ewma = gw.ewma_latency_ms(qt_base)
    assert qt_ewma is not None and qt_ewma > 500.0
    assert gw.ranked_bases() == (alt_base, qt_base)

    # Live resolve now routes directly to faster musicserver.haitangw.cc with zero attempt on slow qt
    seen_hosts.clear()
    res2 = gw.resolve("wy", "1002", "lossless")
    assert "musicserver.haitangw.cc" in res2["url"]
    assert seen_hosts == [("musicserver.haitangw.cc", "/v1/music/resolve-url")]

    # Once qt recovers to fast 35ms EWMA, qt.haitangw.net reclaims #1 priority
    for _ in range(12):
        gw.record_node_latency(qt_base, 35.0)
    assert gw.ranked_bases()[0] == qt_base

    health = gw.node_health()
    assert health[qt_base].state == "closed"
    assert health[qt_base].is_primary is True
    assert health[alt_base].state == "closed"
    assert health[alt_base].is_primary is False


@pytest.mark.parametrize("failure_mode", ["timeout", "corrupt_json", "missing_url_json", "missing_code_json"])
def test_gateway_zero_stall_immediate_failover_on_timeout_or_json_error(failure_mode: str) -> None:
    qt_base = BASES[0]
    alt_base = BASES[1]
    resolve_hosts: list[str] = []

    class _FailingPrimaryOpener:
        def open(self, request, timeout=None):
            _ = timeout
            parsed = urlsplit(request.full_url)
            host = parsed.hostname or ""
            if parsed.path.endswith("/gateway/ticket"):
                if host == "qt.haitangw.net" and failure_mode == "timeout":
                    raise TimeoutError("qt ticket timed out")
                if host == "qt.haitangw.net" and failure_mode == "corrupt_json":
                    return _RawHTTPResp(b"<html>502 Bad Gateway</html>", status=200)
                return _json_resp({"ticket": "tk-failover", "expiresAt": int((time.time() + 3600) * 1000)})
            resolve_hosts.append(host)
            if host == "qt.haitangw.net":
                if failure_mode == "timeout":
                    raise TimeoutError("qt resolve timed out")
                if failure_mode == "corrupt_json":
                    return _RawHTTPResp(b"{not valid json", status=200)
                if failure_mode == "missing_url_json":
                    return _json_resp({"code": 0, "data": {"url": ""}})
                if failure_mode == "missing_code_json":
                    return _json_resp({"error": "upstream malformed"})
            return _json_resp({
                "code": 0,
                "data": {"url": "https://cdn.example.test/failover_ok.flac", "type": "flac", "size": 32000000},
            })

    gw = QingGateway(opener=_FailingPrimaryOpener())
    t0 = time.perf_counter()
    res = gw.resolve("wy", "211277", "lossless")
    elapsed = time.perf_counter() - t0

    assert elapsed < 0.25, f"Failover stalled ({elapsed:.3f}s) on {failure_mode}"
    assert res["url"] == "https://cdn.example.test/failover_ok.flac"
    assert gw.node_state(qt_base) == "open"
    assert gw.is_circuit_open(qt_base) is True
    assert gw.node_state(alt_base) == "closed"
    assert gw.is_circuit_open() is False  # Global circuit stays closed because alt_base is healthy!

    # Subsequent call during 45s cooldown must skip qt.haitangw.net with ZERO calls to qt
    resolve_hosts.clear()
    res2 = gw.resolve("wy", "211278", "lossless")
    assert res2["url"] == "https://cdn.example.test/failover_ok.flac"
    assert resolve_hosts == ["musicserver.haitangw.cc"]


def test_gateway_45s_soft_breaker_open_half_open_reopen_and_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    qt_base = BASES[0]
    alt_base = BASES[1]
    clock = [2000.0]
    monkeypatch.setattr(QG.time, "monotonic", lambda: clock[0])

    qt_behavior = {"mode": "timeout"}
    calls: list[tuple[str, str]] = []

    class _ControlledOpener:
        def open(self, request, timeout=None):
            _ = timeout
            parsed = urlsplit(request.full_url)
            host = parsed.hostname or ""
            calls.append((host, parsed.path))
            clock[0] += 0.020
            if parsed.path.endswith("/gateway/ticket"):
                if host == "qt.haitangw.net" and qt_behavior["mode"] == "timeout":
                    raise TimeoutError("timed out")
                return _json_resp({"ticket": "tk-45s", "expiresAt": int((time.time() + 3600) * 1000)})
            if host == "qt.haitangw.net":
                if qt_behavior["mode"] == "timeout":
                    raise TimeoutError("timed out")
                if qt_behavior["mode"] == "bad_json":
                    return _RawHTTPResp(b"not-json-probe-failure", status=200)
                return _json_resp({"code": 0, "data": {"url": "https://cdn.example.test/qt_recovered.flac"}})
            return _json_resp({"code": 0, "data": {"url": "https://cdn.example.test/alt_ok.flac"}})

    gw = QingGateway(opener=_ControlledOpener())

    # t=2000: qt times out -> soft breaker opens for 45s -> alt_base succeeds immediately
    res1 = gw.resolve("qq", "0039MnYb0qxYhV", "lossless")
    assert res1["url"] == "https://cdn.example.test/alt_ok.flac"
    assert gw.node_state(qt_base) == "open"
    assert gw.is_circuit_open(qt_base) is True
    qt_snap = gw.node_health(qt_base)
    assert 44.0 <= qt_snap.remaining_cooldown_s <= SOFT_BREAKER_COOLDOWN_S

    # t=2044 (44s later, still inside 45s window): qt remains OPEN and is skipped completely
    clock[0] = 2044.0
    calls.clear()
    assert gw.node_state(qt_base) == "open"
    res2 = gw.resolve("qq", "002usg9o4GTAKf", "lossless")
    assert res2["url"] == "https://cdn.example.test/alt_ok.flac"
    assert all(host == "musicserver.haitangw.cc" for host, _ in calls)

    # t=2045.5 (> 45s): qt transitions OPEN -> HALF_OPEN and is prioritized for a single probe
    clock[0] = 2045.5
    assert gw.node_state(qt_base) == "half_open"
    assert gw.is_circuit_open(qt_base) is False
    assert gw.ranked_bases() == (qt_base, alt_base)

    # Half-open probe FAILS (bad JSON) -> qt immediately re-opens for another 45s AND fails over to alt_base
    qt_behavior["mode"] = "bad_json"
    calls.clear()
    res3 = gw.resolve("qq", "0009BCJK1nRaad", "lossless")
    assert res3["url"] == "https://cdn.example.test/alt_ok.flac"
    assert [host for host, _ in calls] == ["qt.haitangw.net", "musicserver.haitangw.cc"]
    assert gw.node_state(qt_base) == "open"
    assert gw.node_health(qt_base).consecutive_failures == 2

    # Advance past second 45s window -> HALF_OPEN again -> probe SUCCEEDS -> transitions to CLOSED!
    clock[0] = 2091.5
    assert gw.node_state(qt_base) == "half_open"
    qt_behavior["mode"] = "ok"
    calls.clear()
    res4 = gw.resolve("qq", "001MNqZU3YDLrE", "lossless")
    assert res4["url"] == "https://cdn.example.test/qt_recovered.flac"
    assert calls == [("qt.haitangw.net", "/v1/music/resolve-url")]
    assert gw.node_state(qt_base) == "closed"
    assert gw.node_health(qt_base).consecutive_failures == 0
    assert gw.ewma_latency_ms(qt_base) is not None


# ============================================================================
# 2. Full Multi-Batch Large-Playlist Pagination (NetEase & QQ Music)
# ============================================================================


def _wy_raw_song(song_id: int, idx: int, *, legacy_keys: bool = False) -> dict:
    if legacy_keys:
        return {
            "id": song_id,
            "name": f"网易曲目 {idx:03d}",
            "artists": [{"name": f"歌手{idx % 7}"}],
            "album": {"name": f"专辑{idx % 5}", "picUrl": f"http://p1.music.126.net/wy_{song_id}.jpg"},
            "duration": 210_000 + idx * 100,
        }
    return {
        "id": song_id,
        "name": f"网易曲目 {idx:03d}",
        "ar": [{"name": f"歌手{idx % 7}"}],
        "al": {"name": f"专辑{idx % 5}", "picUrl": f"http://p1.music.126.net/wy_{song_id}.jpg"},
        "dt": 210_000 + idx * 100,
    }


def _qq_raw_song(idx: int) -> dict:
    mid = f"00Q{idx:011d}"
    return {
        "id": 500000 + idx,
        "mid": mid,
        "name": f"QQ曲目 {idx:03d}",
        "singer": [{"name": f"QQ歌手{idx % 9}"}],
        "album": {"name": f"QQ专辑{idx % 4}", "mid": "000I5jJB3blWeN"},
        "interval": 195 + (idx % 60),
    }


def test_netease_250_track_playlist_full_multi_batch_hydration() -> None:
    assert PLAYLIST_BATCH_SIZE == 100
    assert PLAYLIST_MAX_TRACKS >= 1000

    total_tracks = 250
    all_ids = [10000 + i for i in range(1, total_tracks + 1)]
    id_to_idx = {sid: idx for idx, sid in enumerate(all_ids, start=1)}
    batch_sizes_seen: list[int] = []

    def _fetch(url: str, **_kwargs):
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        if parsed.hostname == "music.163.com" and parsed.path == "/api/v6/playlist/detail":
            assert qs["id"] == ["888001"]
            # Real-world NetEase behavior: page 1 only includes first 20 tracks,
            # while trackIds holds all 250 entries.
            payload = {
                "code": 200,
                "playlist": {
                    "name": "250首华语无损大歌单",
                    "creator": {"nickname": "测试策展人"},
                    "coverImgUrl": "http://p1.music.126.net/playlist_cover.jpg",
                    "description": "完整多批水合回归",
                    "trackCount": total_tracks,
                    "tracks": [_wy_raw_song(sid, i) for i, sid in enumerate(all_ids[:20], start=1)],
                    "trackIds": [{"id": sid} for sid in all_ids],
                },
            }
            return MetadataResponse(url, json.dumps(payload).encode("utf-8"), "application/json")
        if parsed.hostname == "music.163.com" and parsed.path == "/api/song/detail":
            req_ids = json.loads(qs["ids"][0])
            batch_sizes_seen.append(len(req_ids))
            # Deliberately reverse returned batch order & mix legacy/v6 schema keys
            legacy = (len(batch_sizes_seen) % 2 == 1)
            songs = [_wy_raw_song(sid, id_to_idx[sid], legacy_keys=legacy) for sid in reversed(req_ids)]
            return MetadataResponse(url, json.dumps({"code": 200, "songs": songs}).encode("utf-8"), "application/json")
        raise AssertionError(f"Unexpected NetEase playlist URL: {url}")

    result = fetch_netease_playlist(
        "https://music.163.com/#/playlist?id=888001",
        fetch=_fetch,
        batch_size=100,
    )
    assert result.source == "wy"
    assert result.playlist_id == "888001"
    assert result.title == "250首华语无损大歌单"
    assert result.creator == "测试策展人"
    assert result.cover_url == "https://p1.music.126.net/playlist_cover.jpg"
    assert result.total == 250
    assert result.track_count == 250
    assert result.truncated is False
    assert batch_sizes_seen == [100, 100, 30]
    assert result.batches_fetched == 4
    # Exact trackIds order preserved despite reversed API responses
    assert [t.item_id for t in result.tracks] == [str(sid) for sid in all_ids]
    assert [extract_track_number(t) for t in result.tracks] == list(range(1, 251))
    assert result.tracks[0].title == "网易曲目 001"
    assert result.tracks[-1].title == "网易曲目 250"


def test_netease_550_track_playlist_exceeds_500_without_truncation() -> None:
    total_tracks = 550
    all_ids = [20000 + i for i in range(1, total_tracks + 1)]
    id_to_idx = {sid: idx for idx, sid in enumerate(all_ids, start=1)}

    def _fetch(url: str, **_kwargs):
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        if parsed.path == "/api/v6/playlist/detail":
            payload = {
                "code": 200,
                "playlist": {
                    "name": "550首超大歌单",
                    "trackCount": total_tracks,
                    "tracks": [_wy_raw_song(sid, i) for i, sid in enumerate(all_ids[:10], start=1)],
                    "trackIds": [{"id": sid} for sid in all_ids],
                },
            }
            return MetadataResponse(url, json.dumps(payload).encode("utf-8"), "application/json")
        if parsed.path == "/api/song/detail":
            req_ids = json.loads(qs["ids"][0])
            songs = [_wy_raw_song(sid, id_to_idx[sid]) for sid in req_ids]
            return MetadataResponse(url, json.dumps({"code": 200, "songs": songs}).encode("utf-8"), "application/json")
        raise AssertionError(f"Unexpected URL: {url}")

    result = fetch_qing_playlist("wy:550001", fetch=_fetch, batch_size=100)
    assert result.track_count == 550
    assert result.total == 550
    assert result.truncated is False
    assert result.batches_fetched == 7  # 1 detail + 6 batches (100*5 + 40)
    assert extract_track_number(result.tracks[549]) == 550


def test_qq_250_track_playlist_full_multi_page_hydration_with_server_page_cap() -> None:
    total_tracks = 250
    all_songs = [_qq_raw_song(i) for i in range(1, total_tracks + 1)]
    begins_seen: list[int] = []

    def _fetch(url: str, **_kwargs):
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        if parsed.hostname == "c.y.qq.com" and parsed.path == "/v8/fcg-bin/fcg_v8_playlist_cp.fcg":
            begin = int((qs.get("song_begin") or ["0"])[0])
            req_num = int((qs.get("song_num") or ["100"])[0])
            begins_seen.append(begin)
            # Simulate QQ server capping each response page at 50 rows even when 100 requested
            page_rows = all_songs[begin:begin + min(req_num, 50)]
            payload = {
                "code": 0,
                "data": {
                    "cdlist": [{
                        "dissname": "QQ 250首分页歌单",
                        "nickname": "QQ精选",
                        "logo": "http://qpic.y.qq.com/qq_cover.jpg",
                        "desc": "分页完整水合",
                        "songnum": total_tracks,
                        "songlist": page_rows,
                    }],
                },
            }
            return MetadataResponse(url, json.dumps(payload).encode("utf-8"), "application/json")
        raise AssertionError(f"Unexpected QQ URL: {url}")

    result = fetch_qq_playlist(
        "https://y.qq.com/n/ryqq/playlist/7707261125",
        fetch=_fetch,
        batch_size=100,
    )
    assert result.source == "tx"
    assert result.playlist_id == "7707261125"
    assert result.title == "QQ 250首分页歌单"
    assert result.cover_url == "https://qpic.y.qq.com/qq_cover.jpg"
    assert result.track_count == 250
    assert result.total == 250
    assert result.truncated is False
    assert begins_seen == [0, 50, 100, 150, 200]
    assert result.batches_fetched == 5
    assert [t.title for t in result.tracks] == [f"QQ曲目 {i:03d}" for i in range(1, 251)]
    assert [extract_track_number(t) for t in result.tracks] == list(range(1, 251))


def test_qq_560_track_playlist_songmid_batched_detail_hydration_fallback() -> None:
    total_tracks = 560
    all_songs = [_qq_raw_song(i) for i in range(1, total_tracks + 1)]
    by_mid = {row["mid"]: row for row in all_songs}
    hydrated_batches: list[int] = []

    def _fetch(url: str, **_kwargs):
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        if parsed.path == "/v8/fcg-bin/fcg_v8_playlist_cp.fcg":
            begin = int((qs.get("song_begin") or ["0"])[0])
            if begin > 0:
                # Simulate QQ endpoint ignoring song_begin / returning empty page 2
                return MetadataResponse(
                    url,
                    json.dumps({"code": 0, "data": {"cdlist": [{"songlist": []}]}}).encode("utf-8"),
                    "application/json",
                )
            # Page 1 truncates songlist to 40 tracks, but exposes all 560 songmids!
            payload = {
                "code": 0,
                "data": {
                    "cdlist": [{
                        "dissname": "QQ 560首水合歌单",
                        "nickname": "大歌单",
                        "songnum": total_tracks,
                        "songlist": all_songs[:40],
                        "songmids": ",".join(row["mid"] for row in all_songs),
                    }],
                },
            }
            return MetadataResponse(url, json.dumps(payload).encode("utf-8"), "application/json")
        if parsed.path == "/v8/fcg-bin/fcg_play_single_song.fcg":
            mids = [m for m in qs["songmid"][0].split(",") if m]
            hydrated_batches.append(len(mids))
            # Return reversed to prove order restoration matches original playlist sequence
            rows = [by_mid[m] for m in reversed(mids)]
            return MetadataResponse(url, json.dumps({"code": 0, "data": rows}).encode("utf-8"), "application/json")
        raise AssertionError(f"Unexpected QQ hydration URL: {url}")

    result = fetch_qing_playlist("qq:999560", fetch=_fetch, batch_size=100)
    assert result.source == "tx"
    assert result.track_count == 560
    assert result.total == 560
    assert result.truncated is False
    assert hydrated_batches == [100, 100, 100, 100, 100, 20]
    assert [t.item_id for t in result.tracks] == [row["mid"] for row in all_songs]
    assert [extract_track_number(t) for t in result.tracks] == list(range(1, 561))


def test_playlist_hydration_stops_immediately_on_cancel() -> None:
    calls = 0
    cancel_flag = {"stop": False}

    def _fetch(url: str, **_kwargs):
        nonlocal calls
        calls += 1
        parsed = urlsplit(url)
        if parsed.path == "/api/v6/playlist/detail":
            return MetadataResponse(
                url,
                json.dumps({
                    "code": 200,
                    "playlist": {
                        "name": "取消测试",
                        "trackCount": 250,
                        "tracks": [_wy_raw_song(1, 1)],
                        "trackIds": [{"id": i} for i in range(1, 251)],
                    },
                }).encode("utf-8"),
                "application/json",
            )
        cancel_flag["stop"] = True
        return MetadataResponse(url, json.dumps({"code": 200, "songs": []}).encode("utf-8"), "application/json")

    with pytest.raises(MediaCancelled):
        fetch_netease_playlist("888999", fetch=_fetch, batch_size=100, cancel=lambda: cancel_flag["stop"])
    assert calls == 2  # Detail + batch 1 only; batch 2 & 3 never fetched


# ============================================================================
# 3. Hardened Kugou, Kuwo, and Migu Official Album Tracklist & Ordering
# ============================================================================


def test_kugou_official_album_search_and_direct_fetch_order_and_track_numbers() -> None:
    shuffled_album_songs = [
        {
            "hash": "3" * 32,
            "filename": "周杰伦 - 简单爱",
            "album_name": "范特西",
            "duration": 270,
            "album_audio_order": 3,
        },
        {
            "hash": "1" * 32,
            "songname": "爱在西元前",
            "singername": "周杰伦",
            "album_name": "范特西",
            "duration": 234,
            "track_number": "01",
        },
        {
            "hash": "4" * 32,
            "songname": "忍者",
            "singername": "周杰伦",
            "album_name": "范特西",
            "duration": 158,
            "trackNum": "4/10",
        },
        {
            "hash": "2" * 32,
            "songname": "爸，我回来了",
            "singername": "周杰伦",
            "album_name": "范特西",
            "duration": 235,
            "index": 2,
        },
    ]

    def _fetch(url: str, **_kwargs):
        parsed = urlsplit(url)
        if parsed.hostname == "songsearch.kugou.com" and parsed.path == "/song_search_v2":
            return MetadataResponse(
                url,
                json.dumps({
                    "status": 1,
                    "data": {
                        "lists": [
                            {
                                "SongName": "爱在西元前",
                                "FileHash": "1" * 32,
                                "SingerName": "周杰伦",
                                "AlbumName": "范特西",
                                "Duration": 234,
                            },
                            {
                                "SongName": "范特西串烧 (翻唱)",
                                "FileHash": "f" * 32,
                                "SingerName": "翻唱歌手",
                                "AlbumName": "翻唱集",
                                "Duration": 180,
                            },
                        ]
                    },
                }).encode("utf-8"),
                "application/json",
            )
        if parsed.hostname == "msearch.kugou.com" and parsed.path == "/api/v3/search/album":
            return MetadataResponse(
                url,
                json.dumps({
                    "status": 1,
                    "data": {
                        "info": [
                            {"albumid": 98765, "albumname": "范特西", "singername": "周杰伦"},
                            {"albumid": 99999, "albumname": "范特西Live精选", "singername": "杂锦"},
                        ]
                    },
                }).encode("utf-8"),
                "application/json",
            )
        if parsed.hostname == "mobilecdn.kugou.com" and parsed.path == "/api/v3/album/song":
            assert parse_qs(parsed.query).get("albumid") == ["98765"]
            return MetadataResponse(
                url,
                json.dumps({"status": 1, "data": {"info": shuffled_album_songs}}).encode("utf-8"),
                "application/json",
            )
        raise AssertionError(f"Unexpected Kugou URL: {url}")

    # Direct album fetch preserves strict track order & track_number metadata
    direct_tracks = fetch_kugou_album_tracks("98765", fetch=_fetch)
    assert [t.title for t in direct_tracks] == ["爱在西元前", "爸，我回来了", "简单爱", "忍者"]
    assert [extract_track_number(t) for t in direct_tracks] == [1, 2, 3, 4]
    assert all("kugou:official_album" in t.evidence for t in direct_tracks)
    assert direct_tracks[2].creators == ("周杰伦",)  # Extracted from "周杰伦 - 简单爱"

    # Full album search (live/expand path) puts ordered official album tracks first & deduplicates
    provider = QingLineProvider(
        source_id="kg",
        provider_id="qing_kg",
        name="小狗源 · 酷狗",
        fetch=_fetch,
        expand_albums=True,
    )
    page = provider.search("周杰伦 范特西", limit=10)
    assert [t.title for t in page.items[:4]] == ["爱在西元前", "爸，我回来了", "简单爱", "忍者"]
    assert [extract_track_number(t) for t in page.items[:4]] == [1, 2, 3, 4]
    assert [t.item_id for t in page.items] == ["1" * 32, "2" * 32, "3" * 32, "4" * 32, "f" * 32]


def test_kuwo_official_album_search_and_direct_fetch_order_and_track_numbers() -> None:
    shuffled_musiclist = [
        {"id": "1004", "name": "晴天", "artist": "周杰伦", "album": "叶惠美", "duration": "269", "TRACKNUM": "03"},
        {"id": "1001", "name": "以父之名", "artist": "周杰伦", "album": "叶惠美", "duration": "342", "track": "1/4"},
        {"id": "1005", "name": "三年二班", "artist": "周杰伦", "album": "叶惠美", "duration": "280", "trackNo": 4},
        {"id": "1002", "name": "懦夫", "artist": "周杰伦", "album": "叶惠美", "duration": "218", "track_number": "2"},
    ]

    def _fetch(url: str, **_kwargs):
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        assert parsed.hostname == "search.kuwo.cn" and parsed.path == "/r.s"
        if qs.get("ft") == ["music"]:
            body = json.dumps({
                "abslist": [
                    {
                        "SONGNAME": "晴天",
                        "ARTIST": "周杰伦",
                        "ALBUM": "叶惠美",
                        "duration": "269",
                        "MUSICRID": "MUSIC_1004",
                    },
                ]
            })
            return MetadataResponse(url, body.encode("utf-8"), "text/plain")
        if qs.get("ft") == ["album"]:
            # Legacy single-quoted JS-literal response typical of Kuwo r.s
            js_literal = "{'albumlist':[{'albumid':'20002','name':'叶惠美','artist':'周杰伦','pic':'120/1/2/yhm.jpg'}]}"
            return MetadataResponse(url, js_literal.encode("utf-8"), "text/plain")
        if qs.get("stype") == ["albuminfo"]:
            assert qs.get("albumid") == ["20002"]
            payload = {"name": "叶惠美", "artist": "周杰伦", "musiclist": shuffled_musiclist}
            return MetadataResponse(url, json.dumps(payload).encode("utf-8"), "application/json")
        raise AssertionError(f"Unexpected Kuwo URL: {url}")

    direct_tracks = fetch_kuwo_album_tracks("20002", fetch=_fetch)
    assert [t.title for t in direct_tracks] == ["以父之名", "懦夫", "晴天", "三年二班"]
    assert [extract_track_number(t) for t in direct_tracks] == [1, 2, 3, 4]
    assert [t.item_id for t in direct_tracks] == ["1001", "1002", "1004", "1005"]
    assert all("kuwo:official_album" in t.evidence for t in direct_tracks)

    provider = QingLineProvider(
        source_id="kw",
        provider_id="qing_kw",
        name="小窝源 · 酷我",
        fetch=_fetch,
        expand_albums=True,
    )
    page = provider.search("周杰伦 叶惠美", limit=10)
    assert [t.title for t in page.items] == ["以父之名", "懦夫", "晴天", "三年二班"]
    assert [extract_track_number(t) for t in page.items] == [1, 2, 3, 4]
    assert all(f"track_number:{i}" in page.items[i - 1].evidence for i in range(1, 5))


def test_migu_official_album_search_multi_disc_ordering_and_track_numbers() -> None:
    # Shuffled multi-disc official album songs (CD2 & CD1 mixed) with 24-bit ZQ Hi-Res tags
    shuffled_migu_album_songs = [
        {
            "copyrightId": "60054702003",
            "name": "外婆",
            "singers": [{"name": "周杰伦"}],
            "albums": [{"name": "七里香"}],
            "duration": 243,
            "discNumber": 2,
            "trackNumber": 1,
            "newRateFormats": [{"formatType": "ZQ", "bitDepth": 24, "sampleRate": 96000}],
        },
        {
            "copyrightId": "60054702002",
            "name": "七里香",
            "singers": [{"name": "周杰伦"}],
            "albums": [{"name": "七里香"}],
            "duration": 299,
            "trackNumber": "CD1-02",
            "newRateFormats": [{"formatType": "ZQ", "bitDepth": 24, "sampleRate": 96000}],
        },
        {
            "copyrightId": "60054702004",
            "name": "园游会",
            "singers": [{"name": "周杰伦"}],
            "albums": [{"name": "七里香"}],
            "duration": 253,
            "discNumber": 2,
            "trackNumber": 2,
            "rateFormats": [{"formatType": "SQ", "fileType": "flac"}],
        },
        {
            "copyrightId": "60054702001",
            "name": "我的地盘",
            "singers": [{"name": "周杰伦"}],
            "albums": [{"name": "七里香"}],
            "duration": 244,
            "discNumber": 1,
            "trackNumber": 1,
            "newRateFormats": [{"formatType": "ZQ", "bitDepth": 24, "sampleRate": 96000}],
        },
    ]

    def _fetch(url: str, **_kwargs):
        parsed = urlsplit(url)
        if parsed.path.endswith("/search_all.do"):
            payload = {
                "songResultData": {
                    "result": [
                        {
                            "copyrightId": "60054702002",
                            "name": "七里香",
                            "singers": [{"name": "周杰伦"}],
                            "albums": [{"name": "七里香"}],
                            "duration": 299,
                        }
                    ]
                },
                "albumResultData": {
                    "result": [
                        {
                            "id": "MGALB7001",
                            "name": "七里香",
                            "singers": [{"name": "周杰伦"}],
                        }
                    ]
                },
            }
            return MetadataResponse(url, json.dumps(payload).encode("utf-8"), "application/json")
        if parsed.path.endswith("/queryAlbumSongs.do"):
            assert parse_qs(parsed.query).get("albumId") == ["MGALB7001"]
            return MetadataResponse(
                url,
                json.dumps({"data": {"songs": shuffled_migu_album_songs}}).encode("utf-8"),
                "application/json",
            )
        raise AssertionError(f"Unexpected Migu URL: {url}")

    provider = QingMiguProvider(fetch=_fetch)
    rows = provider.search_rows("周杰伦 七里香", limit=10)
    assert [r["title"] for r in rows] == ["我的地盘", "七里香", "外婆", "园游会"]
    assert [r["track_number"] for r in rows] == [1, 2, 3, 4]
    assert rows[0]["quality_hint"] == "Hi-Res"
    assert rows[3]["quality_hint"] == "FLAC"

    page = provider.search("周杰伦 七里香", limit=10)
    assert [t.title for t in page.items] == ["我的地盘", "七里香", "外婆", "园游会"]
    assert [extract_track_number(t) for t in page.items] == [1, 2, 3, 4]
    assert all("migu:official_album" in t.evidence for t in page.items)
    assert "migu:zq_24bit" in page.items[0].evidence

    direct_tracks = fetch_migu_album_tracks("MGALB7001", fetch=_fetch)
    assert [t.title for t in direct_tracks] == ["我的地盘", "七里香", "外婆", "园游会"]
    assert [extract_track_number(t) for t in direct_tracks] == [1, 2, 3, 4]


def test_unrelated_album_candidates_do_not_hijack_regular_song_search() -> None:
    def _fetch(url: str, **_kwargs):
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        if parsed.hostname == "search.kuwo.cn" and qs.get("ft") == ["music"]:
            body = json.dumps({
                "abslist": [
                    {
                        "SONGNAME": "十年",
                        "ARTIST": "陈奕迅",
                        "ALBUM": "黑白灰",
                        "duration": "205",
                        "MUSICRID": "MUSIC_55501",
                    }
                ]
            })
            return MetadataResponse(url, body.encode("utf-8"), "text/plain")
        if parsed.hostname == "search.kuwo.cn" and qs.get("ft") == ["album"]:
            # Album name "黑白灰" does NOT match song query "陈奕迅 十年" -> must NOT fetch albuminfo!
            body = json.dumps({"albumlist": [{"albumid": "777", "name": "黑白灰", "artist": "陈奕迅"}]})
            return MetadataResponse(url, body.encode("utf-8"), "text/plain")
        raise AssertionError(f"Should not have expanded unrelated album: {url}")

    provider = QingLineProvider(source_id="kw", provider_id="qing_kw", name="小窝源", fetch=_fetch, expand_albums=True)
    page = provider.search("陈奕迅 十年", limit=5)
    assert len(page.items) == 1
    assert page.items[0].title == "十年"
    assert "kuwo:official_album" not in page.items[0].evidence


def test_gateway_concurrent_half_open_allows_only_single_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    qt_base = BASES[0]
    clock = [3000.0]
    monkeypatch.setattr(QG.time, "monotonic", lambda: clock[0])

    probe_entered = threading.Event()
    release_probe = threading.Event()
    qt_resolve_calls = 0
    alt_resolve_calls = 0
    lock = threading.Lock()

    class _ConcurrentProbeOpener:
        def open(self, request, timeout=None):
            nonlocal qt_resolve_calls, alt_resolve_calls
            _ = timeout
            parsed = urlsplit(request.full_url)
            host = parsed.hostname or ""
            if parsed.path.endswith("/gateway/ticket"):
                return _json_resp({"ticket": "tk-conc", "expiresAt": int((time.time() + 3600) * 1000)})
            if host == "qt.haitangw.net":
                with lock:
                    qt_resolve_calls += 1
                probe_entered.set()
                assert release_probe.wait(timeout=3.0)
                return _json_resp({"code": 0, "data": {"url": "https://cdn.example.test/qt_probe_ok.flac"}})
            with lock:
                alt_resolve_calls += 1
            return _json_resp({"code": 0, "data": {"url": "https://cdn.example.test/alt_parallel.flac"}})

    gw = QingGateway(opener=_ConcurrentProbeOpener())
    # Pre-seed ticket and place qt into open -> advance 46s -> half_open
    gw._ticket = "tk-conc"
    gw._ticket_expiry = time.time() + 3600
    gw.record_node_failure(qt_base, "initial timeout")
    clock[0] = 3046.0
    assert gw.node_state(qt_base) == "half_open"

    results: dict[str, dict] = {}
    errors: list[BaseException] = []

    def _run_t1():
        try:
            results["t1"] = gw.resolve("wy", "501", "lossless")
        except BaseException as exc:
            errors.append(exc)

    def _run_t2():
        try:
            results["t2"] = gw.resolve("wy", "502", "lossless")
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_run_t1)
    t1.start()
    assert probe_entered.wait(timeout=3.0)

    # While t1 holds the single half-open probe on qt, t2 skips qt and routes directly to alt
    t2 = threading.Thread(target=_run_t2)
    t2.start()
    t2.join(timeout=3.0)
    assert not t2.is_alive()
    assert results["t2"]["url"] == "https://cdn.example.test/alt_parallel.flac"

    release_probe.set()
    t1.join(timeout=3.0)
    assert not t1.is_alive()
    assert not errors
    assert results["t1"]["url"] == "https://cdn.example.test/qt_probe_ok.flac"
    assert qt_resolve_calls == 1
    assert alt_resolve_calls == 1
    assert gw.node_state(qt_base) == "closed"


def test_gateway_slices_timeout_budget_for_failover_and_provider_detail_succeeds() -> None:
    observed_timeouts: list[tuple[str, float]] = []

    class _SliceFailoverOpener:
        def open(self, request, timeout=None):
            parsed = urlsplit(request.full_url)
            host = parsed.hostname or ""
            observed_timeouts.append((host, float(timeout)))
            if parsed.path.endswith("/gateway/ticket"):
                if host == "qt.haitangw.net":
                    return _RawHTTPResp(b"corrupt-html-gateway-error", status=200)
                return _json_resp({"ticket": "tk-slice", "expiresAt": int((time.time() + 3600) * 1000)})
            return _json_resp({
                "code": 0,
                "data": {
                    "url": "https://cdn.example.test/provider_failover.flac",
                    "type": "flac",
                    "size": 45_000_000,
                    "sr": 44100,
                    "bit_depth": 16,
                },
            })

    def _fetch(url: str, **_kwargs):
        if urlsplit(url).hostname == QP.HAITANGW_HOST:
            return MetadataResponse(url, json.dumps({"data": {"qualities": []}}).encode("utf-8"), "application/json")
        raise AssertionError(f"Unexpected fallback fetch (gateway should have succeeded): {url}")

    gw = QingGateway(opener=_SliceFailoverOpener())
    # Verify multi-node ticket call slices timeout for node 1 (< total 1.8s)
    res = gw.resolve("wy", "186016", "lossless", timeout=1.8)
    assert res["url"] == "https://cdn.example.test/provider_failover.flac"
    qt_ticket_to = next(to for host, to in observed_timeouts if host == "qt.haitangw.net")
    assert qt_ticket_to <= 0.95

    # End-to-end QingLineProvider.detail() gets FLAC cleanly without tripping HAITANGW_HOST
    from cozone.core.aggregation_models import CatalogItem

    provider = QingLineProvider(source_id="wy", provider_id="qing_wy", name="小云源", fetch=_fetch, gateway=gw)
    item = CatalogItem("qing_wy", "186016", "music", "晴天", creators=("周杰伦",), duration=269)
    opts = provider.detail(item)
    assert any(opt.format == "FLAC" and opt.url == "https://cdn.example.test/provider_failover.flac" for opt in opts)
    assert QP.is_qing_node_tripped(QP.HAITANGW_HOST) is False


def test_qq_250_track_playlist_numeric_songids_and_shc_host_failover() -> None:
    total_tracks = 250
    all_songs = [_qq_raw_song(i) for i in range(1, total_tracks + 1)]
    by_id = {str(row["id"]): row for row in all_songs}
    hosts_used: list[str] = []

    def _fetch(url: str, **_kwargs):
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        hosts_used.append(parsed.hostname or "")
        if parsed.hostname == "c.y.qq.com":
            raise QP.MediaTransportError("c.y.qq.com unreachable")
        if parsed.hostname == "shc.y.qq.com" and parsed.path == "/v8/fcg-bin/fcg_v8_playlist_cp.fcg":
            begin = int((qs.get("song_begin") or ["0"])[0])
            if begin > 0:
                return MetadataResponse(
                    url,
                    json.dumps({"code": 0, "data": {"cdlist": [{"songlist": []}]}}).encode("utf-8"),
                    "application/json",
                )
            payload = {
                "code": 0,
                "data": {
                    "cdlist": [{
                        "dissname": "QQ SHC 250首 songids 歌单",
                        "nickname": "SHC镜像",
                        "songnum": total_tracks,
                        "songlist": all_songs[:30],
                        "songids": ",".join(str(row["id"]) for row in all_songs),
                    }],
                },
            }
            return MetadataResponse(url, json.dumps(payload).encode("utf-8"), "application/json")
        if parsed.hostname == "shc.y.qq.com" and parsed.path == "/v8/fcg-bin/fcg_play_single_song.fcg":
            ids = [i for i in qs["songid"][0].split(",") if i]
            rows = [by_id[i] for i in ids]
            return MetadataResponse(url, json.dumps({"code": 0, "data": rows}).encode("utf-8"), "application/json")
        raise AssertionError(f"Unexpected URL: {url}")

    result = fetch_qq_playlist("880250", fetch=_fetch, batch_size=100)
    assert result.track_count == 250
    assert result.truncated is False
    assert "c.y.qq.com" in hosts_used and "shc.y.qq.com" in hosts_used
    assert [t.item_id for t in result.tracks] == [row["mid"] for row in all_songs]
    assert [extract_track_number(t) for t in result.tracks] == list(range(1, 251))


def test_kugou_unnumbered_album_and_migu_inline_album_preserve_track_numbers() -> None:
    # 1. Kugou album without explicit track numbers preserves official API sequence as 1..3
    def _kg_fetch(url: str, **_kwargs):
        return MetadataResponse(
            url,
            json.dumps({
                "status": 1,
                "data": {
                    "albumname": "八度空间",
                    "singername": "周杰伦",
                    "info": [
                        {"hash": "a" * 32, "songname": "半兽人", "duration": 245},
                        {"hash": "b" * 32, "songname": "半岛铁盒", "duration": 317},
                        {"hash": "c" * 32, "songname": "暗号", "duration": 269},
                    ],
                },
            }).encode("utf-8"),
            "application/json",
        )

    kg_tracks = fetch_kugou_album_tracks("12345", fetch=_kg_fetch)
    assert [t.title for t in kg_tracks] == ["半兽人", "半岛铁盒", "暗号"]
    assert [extract_track_number(t) for t in kg_tracks] == [1, 2, 3]
    assert all(t.album == "八度空间" and t.creators == ("周杰伦",) for t in kg_tracks)

    # 2. Migu search_all.do with inline album songItems expands cleanly without extra request
    migu_calls = 0

    def _mg_fetch(url: str, **_kwargs):
        nonlocal migu_calls
        migu_calls += 1
        payload = {
            "songResultData": {"result": []},
            "albumResultData": {
                "result": [
                    {
                        "id": "MG_INLINE_01",
                        "name": "十一月的萧邦",
                        "singers": [{"name": "周杰伦"}],
                        "songItems": [
                            {"copyrightId": "60054703002", "name": "蓝色风暴", "trackNumber": 2},
                            {"copyrightId": "60054703001", "name": "夜曲", "trackNumber": 1},
                        ],
                    }
                ]
            },
        }
        return MetadataResponse(url, json.dumps(payload).encode("utf-8"), "application/json")

    mg_page = QingMiguProvider(fetch=_mg_fetch).search("周杰伦 十一月的萧邦", limit=10)
    assert migu_calls == 1
    assert [t.title for t in mg_page.items] == ["夜曲", "蓝色风暴"]
    assert [extract_track_number(t) for t in mg_page.items] == [1, 2]
    assert all(t.album == "十一月的萧邦" for t in mg_page.items)

