from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from cozone.core import live_probe
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_health import LiveHealth, LiveHealthStatus
from cozone.core.live_probe import MAX_PROBE_CHANNELS, LiveProbeResult, probe_channel, probe_channels


def channel(key="one", url="https://example.com/live.ts", **kwargs):
    return LiveChannel(
        key=key, name=key, provider="test", country="测试", language="中文", category="测试",
        url=url, source_type=kwargs.pop("source_type", "stream"), **kwargs,
    )


def response(body=b"", status=200, content_type="video/mp2t", url="", **kwargs):
    return SimpleNamespace(status=status, body=body, content_type=content_type, url=url, **kwargs)


def ts_prefix(packets=2):
    packet = b"\x47\x41\x01\x10\xff" + b"\x00" * 183
    return packet * packets


TS_PREFIX = ts_prefix()


def test_probe_result_to_health_ttl_and_failure_count():
    now = 1_800_000_000.0
    previous = LiveHealth("one", LiveHealthStatus.VERIFIED, now - 1, now + 100, fail_count=2, verified_at=now - 2)
    result = LiveProbeResult("one", LiveHealthStatus.FAILED, 12, "连接失败", checked_at=now)
    record = result.to_health(previous)
    assert record.fail_count == 3
    assert record.last_error == "连接失败"
    assert record.expires_at == now + 30 * 60
    assert record.verified_at == now - 2
    recovered = LiveProbeResult("one", LiveHealthStatus.REACHABLE, checked_at=now).to_health(record)
    assert recovered.fail_count == 0 and recovered.last_error == ""
    assert recovered.expires_at == now + 15 * 60
    for status, ttl in (
        (LiveHealthStatus.VERIFIED, 600), (LiveHealthStatus.RESTRICTED, 43_200),
        (LiveHealthStatus.AUTH_REQUIRED, 43_200),
    ):
        assert LiveProbeResult("one", status, checked_at=now).to_health().expires_at == now + ttl


def test_non_hls_success_is_bounded_and_sends_channel_headers(monkeypatch):
    calls = []

    def fake(url, **kwargs):
        calls.append((url, kwargs))
        return response(TS_PREFIX, url=url)

    monkeypatch.setattr(live_probe, "fetch_document", fake)
    item = channel(referrer="https://example.com/watch", user_agent="COZONE-Test")
    result = probe_channel(item, timeout=3)
    assert result.status == LiveHealthStatus.REACHABLE
    assert result.message == ""
    assert result.latency_ms >= 1
    url, kwargs = calls[0]
    assert url == item.url
    assert kwargs["referer"] == item.referrer
    assert kwargs["user_agent"] == "COZONE-Test"
    assert kwargs["timeout"] == 3
    assert 0 < kwargs["max_bytes"] <= 1024 * 1024


def test_non_hls_html_and_empty_responses_fail(monkeypatch):
    monkeypatch.setattr(live_probe, "fetch_document", lambda *a, **k: response(
        b"<!DOCTYPE html><html>login</html>", content_type="text/html",
    ))
    assert probe_channel(channel()).status == LiveHealthStatus.FAILED
    monkeypatch.setattr(live_probe, "fetch_document", lambda *a, **k: response(b""))
    result = probe_channel(channel())
    assert result.status == LiveHealthStatus.FAILED
    assert "为空" in result.message


@pytest.mark.parametrize(("body", "content_type"), [
    (b"service unavailable", "text/plain"),
    (b'{"error":"denied"}', "application/json"),
    (b"upstream gateway error", "application/octet-stream"),
])
def test_non_media_200_responses_are_not_reachable(monkeypatch, body, content_type):
    monkeypatch.setattr(live_probe, "fetch_document", lambda *a, **k: response(body, content_type=content_type))
    result = probe_channel(channel())
    assert result.status == LiveHealthStatus.FAILED
    assert "媒体" in result.message


def test_binary_metadata_response_requires_a_valid_media_prefix(monkeypatch):
    monkeypatch.setattr(live_probe, "fetch_document", lambda *a, **k: response(
        TS_PREFIX, content_type="video/mp2t", body_truncated=True,
    ))
    assert probe_channel(channel()).status == LiveHealthStatus.REACHABLE


@pytest.mark.parametrize("body", [
    b"", b"GERROR", b"aaaftyp", '{"频道":"测试"}'.encode("utf-8"),
])
@pytest.mark.parametrize("truncated", [False, True])
def test_declared_media_mime_never_validates_textual_or_empty_prefix(monkeypatch, body, truncated):
    monkeypatch.setattr(live_probe, "fetch_document", lambda *a, **k: response(
        body, content_type="video/mp2t", body_truncated=truncated,
    ))
    result = probe_channel(channel())
    assert result.status == LiveHealthStatus.FAILED
    assert "媒体" in result.message


@pytest.mark.parametrize("body", [
    ts_prefix(),
    b"\x00\x00\x00\x00" + ts_prefix(1) + b"\x00\x00\x00\x00" + ts_prefix(1),
    b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00",
    b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2",
    bytes.fromhex("1a45dfa39f4286810142f7810142f2810442f381084282847765626d4287810442858102"),
    b"OggS\x00\x02" + b"\x00" * 8 + b"abcd1234" + b"\x00" * 4 + b"\x01\x08OpusHead",
    b"fLaC\x80\x00\x00\x22" + b"\x00" * 34,
    b"ID3\x04\x00\x00\x00\x00\x00\x00",
    b"\xff\xfb\x90\x00" + b"\x00" * 413,
])
def test_structural_media_prefixes_are_accepted(body):
    assert live_probe._looks_like_media(body), body[:16]


@pytest.mark.parametrize("body", [
    b"OggS", b"fLaC", b"ID3", b"RIFF", b"\xff\xfb",
    b"\x00\x00\x00\x08ftyp", b"\x00\x00\x00\xffftyp" + b"x" * 247,
])
def test_magic_without_container_or_audio_structure_is_rejected(body):
    assert not live_probe._looks_like_media(body)


def test_hls_master_selects_highest_variant_and_resolves_relative_uris(monkeypatch):
    calls = []

    def fake(url, **kwargs):
        calls.append(url)
        if url == "https://example.com/master.m3u8":
            return response(
                b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=640x360,CODECS=\"avc1.low\"\nlow/index.m3u8\n"
                b"#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1920x1080,CODECS=\"hvc1.high\"\nhigh/index.m3u8\n",
                content_type="application/vnd.apple.mpegurl", url="https://cdn.example/master.m3u8",
            )
        if url == "https://cdn.example/high/index.m3u8":
            return response(b"#EXTM3U\n#EXTINF:4,\nsegments/one.ts\n", url=url)
        assert url == "https://cdn.example/high/segments/one.ts", calls
        return response(TS_PREFIX, url=url)

    monkeypatch.setattr(live_probe, "fetch_document", fake)
    result = probe_channel(channel(url="https://example.com/master.m3u8", source_type="hls"))
    assert result.status == LiveHealthStatus.REACHABLE, result.message
    assert result.resolution == "1920x1080"
    assert result.codec == "hvc1.high"
    assert result.bitrate == 2_000_000
    assert calls == [
        "https://example.com/master.m3u8", "https://cdn.example/high/index.m3u8",
        "https://cdn.example/high/segments/one.ts",
    ]


def test_hls_media_playlist_reads_first_segment_after_extinf(monkeypatch):
    calls = []

    def fake(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            return response(
                b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nfirst.ts\n#EXTINF:4,\nsecond.ts\n",
                content_type="audio/mpegurl", url=url,
            )
        return response(TS_PREFIX, url=url)

    monkeypatch.setattr(live_probe, "fetch_document", fake)
    result = probe_channel(channel(url="https://example.com/live.m3u8"))
    assert result.status == LiveHealthStatus.REACHABLE, result.message
    assert calls == ["https://example.com/live.m3u8", "https://example.com/first.ts"]


def test_hls_html_error_page_is_not_reachable(monkeypatch):
    monkeypatch.setattr(live_probe, "fetch_document", lambda *a, **k: response(
        b"<html><body>access denied</body></html>", content_type="text/html",
    ))
    assert probe_channel(channel(url="https://example.com/live.m3u8")).status == LiveHealthStatus.FAILED


def test_hls_text_error_segment_is_not_reachable(monkeypatch):
    calls = []

    def fake(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            return response(b"#EXTM3U\n#EXTINF:4,\nfirst.ts\n", content_type="application/vnd.apple.mpegurl", url=url)
        return response(b"segment temporarily unavailable", content_type="text/plain", url=url)

    monkeypatch.setattr(live_probe, "fetch_document", fake)
    result = probe_channel(channel(url="https://example.com/live.m3u8"))
    assert result.status == LiveHealthStatus.FAILED
    assert "媒体" in result.message


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"auth_required": True}, LiveHealthStatus.AUTH_REQUIRED),
        ({"availability": "needs_auth"}, LiveHealthStatus.AUTH_REQUIRED),
        ({"premium": True}, LiveHealthStatus.RESTRICTED),
        ({"availability": "protected"}, LiveHealthStatus.RESTRICTED),
        ({"source_type": "protected"}, LiveHealthStatus.RESTRICTED),
    ],
)
def test_protected_channels_never_make_requests(monkeypatch, options, expected):
    def forbidden(*args, **kwargs):
        raise AssertionError("network must not be used")

    monkeypatch.setattr(live_probe, "fetch_document", forbidden)
    assert probe_channel(channel(**options)).status == expected


@pytest.mark.parametrize(("status", "expected"), [
    (401, LiveHealthStatus.AUTH_REQUIRED), (403, LiveHealthStatus.RESTRICTED),
    (451, LiveHealthStatus.RESTRICTED), (404, LiveHealthStatus.FAILED), (503, LiveHealthStatus.FAILED),
])
def test_http_status_failures(monkeypatch, status, expected):
    monkeypatch.setattr(live_probe, "fetch_document", lambda *a, **k: response(status=status))
    assert probe_channel(channel()).status == expected


def test_transport_http_exception_is_classified(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("媒体返回HTTP 403")

    monkeypatch.setattr(live_probe, "fetch_document", broken)
    assert probe_channel(channel()).status == LiveHealthStatus.RESTRICTED


def test_all_network_exceptions_become_results(monkeypatch):
    def broken(*args, **kwargs):
        raise TimeoutError("timed out https://secret.example")

    monkeypatch.setattr(live_probe, "fetch_document", broken)
    result = probe_channel(channel())
    assert result.status == LiveHealthStatus.FAILED
    assert "超时" in result.message
    assert "secret.example" not in result.message


def test_cancel_before_probe_makes_no_request(monkeypatch):
    monkeypatch.setattr(live_probe, "fetch_document", lambda *a, **k: pytest.fail("unexpected request"))
    result = probe_channel(channel(), cancel=lambda: True)
    assert result.status == LiveHealthStatus.FAILED
    assert "取消" in result.message


def test_cancel_after_fetch_stops_follow_up_requests(monkeypatch):
    cancelled = threading.Event()
    calls = []

    def fake(url, **kwargs):
        calls.append(url)
        cancelled.set()
        return response(b"#EXTM3U\n#EXTINF:4,\none.ts\n", content_type="application/vnd.apple.mpegurl", url=url)

    monkeypatch.setattr(live_probe, "fetch_document", fake)
    result = probe_channel(channel(url="https://example.com/live.m3u8"), cancel=cancelled.is_set)
    assert result.status == LiveHealthStatus.FAILED
    assert "取消" in result.message
    assert len(calls) == 1


def test_batch_limits_concurrency_clamps_workers_and_preserves_order(monkeypatch):
    lock = threading.Lock()
    active = maximum = 0

    def fake(url, **kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return response(TS_PREFIX, url=url)

    monkeypatch.setattr(live_probe, "fetch_document", fake)
    items = [channel(str(index), f"https://host{index}.example/live.ts") for index in range(12)]
    results = probe_channels(items, concurrency=99)
    assert [item.key for item in results] == [item.key for item in items]
    assert 1 <= maximum <= 8
    assert MAX_PROBE_CHANNELS == 80


def test_batch_never_exceeds_one_active_probe_per_domain(monkeypatch):
    lock = threading.Lock()
    active = maximum = 0

    def fake(url, **kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return response(TS_PREFIX, url=url)

    monkeypatch.setattr(live_probe, "fetch_document", fake)
    items = [channel(str(index), f"https://same.example/{index}.ts") for index in range(5)]
    assert len(probe_channels(items, concurrency=4)) == 5
    assert maximum == 1


def test_batch_cancellation_skips_network_and_callback_errors_are_isolated(monkeypatch):
    calls = []
    monkeypatch.setattr(live_probe, "fetch_document", lambda *a, **k: calls.append(a))
    results = probe_channels([channel("a"), channel("b")], cancel=lambda: True)
    assert len(results) == 2
    assert all(item.status == LiveHealthStatus.FAILED and "取消" in item.message for item in results)
    assert calls == []

    def broken_callback(result):
        raise RuntimeError("UI callback failed")

    results = probe_channels([channel()], concurrency=0, on_result=broken_callback)
    assert len(results) == 1
