"""COZONE Studio v1.5.0 E02 regression suite.

Covers:
1. LiveHealthStore atomic favorites sync API (`favorites`, `export_favorites`, `set_favorites`, `merge_favorites`)
   preserving channel latency/health metrics and rolling back cleanly on atomic replace failure.
2. LiveCustomSourceStore Web-origin inline-channel custom live sources alongside M3U URL sources:
   persistence, lossless reload, materialization into `LiveChannel`, deduplication, SSRF/malformed filtering,
   and transactional atomic persistence.
"""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time

import pytest

from cozone.core import live_health, live_sources_store
from cozone.core.live_catalog import LiveChannel, PublicHTTPURLError
from cozone.core.live_health import LiveHealth, LiveHealthStatus, LiveHealthStore
from cozone.core.live_sources_store import (
    MAX_CUSTOM_SOURCES,
    CustomLiveSource,
    LiveCustomSourceStore,
    sanitize_inline_channel,
    sanitize_inline_channels,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_860_000_000.0


# ---------------------------------------------------------------------------
# 1. LiveHealthStore favorites sync API & health metric preservation
# ---------------------------------------------------------------------------


def test_live_health_favorites_export_merge_replace_roundtrip(tmp_path: Path) -> None:
    health_path = tmp_path / "live-health.json"
    # Use a long deferred flush delay to prove set_favorites/merge_favorites commit atomically right away.
    store = LiveHealthStore(health_path, flush_delay_sec=30.0)
    try:
        assert store.favorites() == set()
        assert store.export_favorites() == []

        # Replace with messy input: duplicates, whitespace, blank strings, non-strings
        count = store.set_favorites(["  cn-cctv1-1 ", "nhk-world", "cn-cctv1-1", "", "   ", None, 42])  # type: ignore[list-item]
        assert count == 2
        assert isinstance(store.favorites(), set)
        assert store.favorites() == {"cn-cctv1-1", "nhk-world"}
        assert store.export_favorites() == ["cn-cctv1-1", "nhk-world"]
        assert health_path.is_file()
        assert list(tmp_path.glob("*.tmp")) == []

        # Reload verifies atomic persistence despite flush_delay_sec=30.0
        reloaded_1 = LiveHealthStore(health_path)
        assert reloaded_1.favorites() == {"cn-cctv1-1", "nhk-world"}
        assert reloaded_1.export_favorites() == ["cn-cctv1-1", "nhk-world"]

        # merge_favorites keeps existing keys and appends new deduplicated keys
        merged_count = store.merge_favorites(["nhk-world", "bbc-news", "tvbs-news", "bbc-news"])
        assert merged_count == 4
        assert store.favorites() == {"bbc-news", "cn-cctv1-1", "nhk-world", "tvbs-news"}
        assert LiveHealthStore(health_path).favorites() == {"bbc-news", "cn-cctv1-1", "nhk-world", "tvbs-news"}

        # set_favorites(..., merge=True) is equivalent to merge_favorites
        merged_count_2 = store.set_favorites(["tvbs-news", "ftv-news"], merge=True)
        assert merged_count_2 == 5
        assert LiveHealthStore(health_path).favorites() == {
            "bbc-news",
            "cn-cctv1-1",
            "ftv-news",
            "nhk-world",
            "tvbs-news",
        }

        # set_favorites(..., merge=False) replaces existing favorites cleanly
        replaced_count = store.set_favorites(["only-one", "only-two"], merge=False)
        assert replaced_count == 2
        assert store.favorites() == {"only-one", "only-two"}
        assert LiveHealthStore(health_path).favorites() == {"only-one", "only-two"}

        # Clearing favorites with empty list persists cleanly
        assert store.set_favorites([]) == 0
        assert store.favorites() == set()
        assert LiveHealthStore(health_path).favorites() == set()

        # Passing bare str or bytes raises TypeError instead of splitting into characters
        with pytest.raises(TypeError):
            store.set_favorites("cn-cctv1-1")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            store.merge_favorites(b"cn-cctv1-1")  # type: ignore[arg-type]
    finally:
        store.close()


def test_live_health_favorites_preserve_latency_metrics_and_atomic_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    health_path = tmp_path / "metrics-health.json"
    store = LiveHealthStore(health_path, flush_delay_sec=30.0)
    try:
        # Seed channel metrics (buffered in memory due to flush_delay_sec=30.0)
        rec_fast = store.record_probe(
            "cn-cctv1-1",
            status=LiveHealthStatus.VERIFIED,
            latency_ms=68,
            tested_at=NOW,
            ttl_sec=900,
            resolution="1920x1080",
            codec="h264",
            bitrate=4_500_000,
        )
        rec_fail = store.record_probe(
            "dead-ch",
            status=LiveHealthStatus.FAILED,
            latency_ms=0,
            tested_at=NOW + 1,
            ttl_sec=300,
            last_error="频道连接失败",
        )

        # Sync favorites (including a raw URL which MUST be hashed, never written verbatim)
        raw_secret_url = "https://secret.example.invalid/stream.m3u8?token=SUPERSECRET"
        assert store.set_favorites(["cn-cctv1-1", raw_secret_url]) == 2
        assert store.merge_favorites(["nhk-world"]) == 3

        raw_bytes = health_path.read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" not in raw_bytes
        raw_text = raw_bytes.decode("utf-8")
        assert "secret.example.invalid" not in raw_text
        assert "SUPERSECRET" not in raw_text

        reloaded = LiveHealthStore(health_path)
        assert reloaded.get("cn-cctv1-1") == rec_fast
        assert reloaded.get("dead-ch") == rec_fail
        assert reloaded.get("cn-cctv1-1").latency_ms == 68
        assert reloaded.get("cn-cctv1-1").tested_at == pytest.approx(NOW)
        assert reloaded.get("cn-cctv1-1").resolution == "1920x1080"
        assert reloaded.is_favorite("cn-cctv1-1") is True
        assert reloaded.is_favorite("nhk-world") is True

        # Replace favorites to empty: existing health metrics MUST remain completely intact
        assert store.set_favorites([], merge=False) == 0
        reloaded_after_clear = LiveHealthStore(health_path)
        assert reloaded_after_clear.favorites() == set()
        assert reloaded_after_clear.get("cn-cctv1-1") == rec_fast
        assert reloaded_after_clear.get("dead-ch") == rec_fail

        # Inject atomic replace failure: prior valid JSON remains untouched & zero .tmp leaks
        snapshot_before = health_path.read_text(encoding="utf-8")
        orig_replace = live_health.os.replace
        monkeypatch.setattr(
            live_health.os,
            "replace",
            lambda _src, _dst: (_ for _ in ()).throw(OSError("simulated replace error")),
        )
        assert store.merge_favorites(["after-fail"]) == 1
        assert store.last_write_error != ""
        assert health_path.read_text(encoding="utf-8") == snapshot_before
        assert list(tmp_path.glob("*.tmp")) == []

        # Recovery on next save_atomic commits both metrics and new favorite cleanly
        monkeypatch.setattr(live_health.os, "replace", orig_replace)
        assert store.save_atomic() is True
        assert store.last_write_error == ""
        recovered = LiveHealthStore(health_path)
        assert recovered.favorites() == {"after-fail"}
        assert recovered.get("cn-cctv1-1") == rec_fast
    finally:
        store.close()


def test_live_health_favorites_bound_and_concurrent_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Bound enforcement
    bound_path = tmp_path / "bound-health.json"
    monkeypatch.setattr(live_health, "MAX_HEALTH_RECORDS", 5)
    store_b = LiveHealthStore(bound_path)
    try:
        assert store_b.set_favorites([f"k-{i}" for i in range(10)]) == 5
        assert len(store_b.favorites()) == 5
        assert store_b.merge_favorites(["extra-1", "extra-2"]) == 5
        assert len(LiveHealthStore(bound_path).favorites()) == 5
    finally:
        store_b.close()
    monkeypatch.undo()

    # 2. Concurrent probe updates + favorites merges never clobber one another
    conc_path = tmp_path / "concurrent-health.json"
    store_c = LiveHealthStore(conc_path, flush_delay_sec=0.0)
    errors: list[BaseException] = []

    def _probe_worker() -> None:
        try:
            for idx in range(20):
                store_c.record_probe(
                    f"probe-{idx}",
                    status=LiveHealthStatus.REACHABLE,
                    latency_ms=40 + idx,
                    tested_at=NOW + idx,
                )
        except BaseException as exc:  # noqa: BLE001 - asserted empty below
            errors.append(exc)

    def _fav_worker() -> None:
        try:
            for idx in range(20):
                store_c.merge_favorites([f"fav-{idx}"])
        except BaseException as exc:  # noqa: BLE001 - asserted empty below
            errors.append(exc)

    t1 = threading.Thread(target=_probe_worker)
    t2 = threading.Thread(target=_fav_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    store_c.close()

    assert errors == []
    reloaded = LiveHealthStore(conc_path)
    assert len(reloaded.all()) == 20
    assert reloaded.favorites() == {f"fav-{i}" for i in range(20)}
    assert list(tmp_path.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# 2. LiveCustomSourceStore Web inline-channel sources + M3U coexistence
# ---------------------------------------------------------------------------


def test_inline_source_add_persist_reload_and_materialize_channels(tmp_path: Path) -> None:
    store_path = tmp_path / "live-custom-sources.json"
    store = LiveCustomSourceStore(store_path)

    # Coexist standard M3U URL source alongside Web inline-channel source
    m3u_src = store.add_source("公开台湾 M3U", "https://93.184.216.34/tw.m3u", added_at=NOW)
    assert m3u_src.is_inline is False
    assert m3u_src.channels == ()
    assert m3u_src.to_live_channels() == ()
    assert m3u_src.to_live_source().playlist_url == "https://93.184.216.34/tw.m3u"

    inline_src = store.add_inline_source(
        "Web 导入电视包",
        [
            {
                "key": "web-nhk-1",
                "name": "NHK World Japan",
                "url": "https://93.184.216.34/nhk/index.m3u8",
                "group": "新闻资讯;国际",
                "logo": "/api/proxy/image?u=https%3A%2F%2F93.184.216.34%2Flogos%2Fnhk.png",
                "tvg_id": "NHKWorld.jp",
                "region": "jp",
                "language": "英语",
                "backup_urls": [
                    "https://93.184.216.35/nhk/backup.m3u8",
                    "https://93.184.216.34/nhk/index.m3u8",  # duplicate of primary -> dropped
                    "http://127.0.0.1/bad-backup.m3u8",      # SSRF backup -> dropped
                ],
                "referrer": "https://93.184.216.34/",
                "user_agent": "COZONE-Test/1.5",
                "notes": "高清直播",
            },
            {
                "name": "CCTV-1 综合",
                "url": "https://93.184.216.36/cctv1.ts",
                "category": "综合频道",
                "region": "custom",  # Web default 'custom' maps cleanly to '国际'
                "tvg-id": "CCTV1.cn",
                "tvg-logo": "https://93.184.216.36/cctv1.png",
            },
            {
                "name": "Shibuya Live Cam",
                "url": "https://www.youtube.com/watch?v=r8N6IsoIkTk",
                "group": "实景漫游",
                "country": "jp",
            },
        ],
        key="custom_web_pack_1",
        added_at=int((NOW + 10) * 1000),  # Web ms timestamp normalized to seconds
    )

    assert inline_src.key == "custom_web_pack_1"
    assert inline_src.url == ""
    assert inline_src.is_inline is True
    assert inline_src.channel_count == 3
    assert inline_src.added_at == pytest.approx(NOW + 10)

    # Pure UTF-8 LF JSON on disk, zero .tmp leftovers
    raw_bytes = store_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw_bytes
    assert list(tmp_path.glob("*.tmp")) == []
    disk_json = json.loads(raw_bytes.decode("utf-8"))
    assert disk_json["version"] == 1
    assert len(disk_json["sources"]) == 2
    by_key = {row["key"]: row for row in disk_json["sources"]}
    assert "channels" not in by_key[m3u_src.key]
    assert len(by_key["custom_web_pack_1"]["channels"]) == 3

    # Reload from disk and verify exact lossless roundtrip
    reloaded = LiveCustomSourceStore(store_path)
    sources = reloaded.list_sources()
    assert [s.key for s in sources] == ["custom_web_pack_1", m3u_src.key]
    loaded_inline = reloaded.get_source("custom_web_pack_1")
    assert loaded_inline == inline_src
    assert loaded_inline is not None
    assert "内联 3 个公开频道" in loaded_inline.to_live_source().description

    # Materialize LiveChannel objects
    channels = loaded_inline.to_live_channels()
    assert len(channels) == 3
    assert all(isinstance(ch, LiveChannel) for ch in channels)

    ch_nhk, ch_cctv, ch_yt = channels
    assert ch_nhk.key == "web-nhk-1"
    assert ch_nhk.name == "NHK World Japan"
    assert ch_nhk.provider == "Web 导入电视包"
    assert ch_nhk.country == "日本"
    assert ch_nhk.language == "英语"
    assert ch_nhk.group == "新闻资讯;国际"
    assert ch_nhk.category == "新闻资讯"
    assert ch_nhk.logo == "https://93.184.216.34/logos/nhk.png"
    assert ch_nhk.tvg_id == "NHKWorld.jp"
    assert ch_nhk.source_type == "hls"
    assert ch_nhk.backup_urls == ("https://93.184.216.35/nhk/backup.m3u8",)
    assert ch_nhk.referrer == "https://93.184.216.34/"
    assert ch_nhk.user_agent == "COZONE-Test/1.5"

    assert ch_cctv.key.startswith("live-")
    assert ch_cctv.country == "国际"
    assert ch_cctv.category == "综合频道"
    assert ch_cctv.tvg_id == "CCTV1.cn"
    assert ch_cctv.logo == "https://93.184.216.36/cctv1.png"
    assert ch_cctv.source_type == "stream"

    assert ch_yt.source_type == "youtube_live"
    assert "YouTube" in ch_yt.notes

    # Store-level materialize_channels() and load() expose materialized inline channels
    assert reloaded.materialize_channels("custom_web_pack_1") == channels
    assert reloaded.materialize_channels(m3u_src.key) == ()
    assert reloaded.load() == list(channels)


def test_inline_source_deduplication_within_and_across_sources(tmp_path: Path) -> None:
    store = LiveCustomSourceStore(tmp_path / "dedup-sources.json")

    # 1. Intra-source deduplication (whitespace + host/scheme case variants) merges missing metadata & backups
    src = store.add_inline_source(
        "去重测试源",
        [
            {
                "name": "Channel A",
                "url": "  https://CDN.Example.ORG/live/a.m3u8  ",
                "backup_urls": ["https://93.184.216.34/b1.m3u8"],
            },
            {
                "name": "Channel A Duplicate",
                "url": "HTTPS://cdn.example.org:443/live/a.m3u8",
                "group": "综合",
                "logo": "https://93.184.216.34/a.png",
                "tvg_id": "chA.id",
                "backup_urls": ["https://93.184.216.34/b1.m3u8", "https://93.184.216.35/b2.m3u8"],
            },
            {
                "name": "Channel B",
                "url": "https://93.184.216.36/b.m3u8",
            },
        ],
        added_at=NOW,
    )
    assert src.channel_count == 2
    assert src.channels[0]["name"] == "Channel A"
    assert src.channels[0]["group"] == "综合"
    assert src.channels[0]["logo"] == "https://93.184.216.34/a.png"
    assert src.channels[0]["tvg_id"] == "chA.id"
    assert src.channels[0]["backup_urls"] == [
        "https://93.184.216.34/b1.m3u8",
        "https://93.184.216.35/b2.m3u8",
    ]

    # 2. Re-adding identical inline source without explicit key deduplicates via deterministic key
    src_repeat = store.add_inline_source(
        "去重测试源",
        [
            {"name": "Channel B", "url": "https://93.184.216.36/b.m3u8"},
            {"name": "Channel A", "url": "https://CDN.Example.ORG/live/a.m3u8"},
        ],
        added_at=NOW + 5,
    )
    assert src_repeat.key == src.key
    assert len(store.list_sources()) == 1

    # 3. Second inline source sharing Channel B URL & same explicit key collides cleanly on cross-source materialize
    store.add_inline_source(
        "第二内联源",
        [
            {"key": "shared-key", "name": "Channel B Copy", "url": "https://93.184.216.36/b.m3u8"},
            {"key": "shared-key", "name": "Channel C", "url": "https://93.184.216.37/c.m3u8"},
        ],
        key="second_inline",
        added_at=NOW + 20,
    )
    all_channels = store.materialize_channels()
    assert len(all_channels) == 3
    assert len({ch.url.casefold() for ch in all_channels}) == 3
    assert len({ch.key for ch in all_channels}) == 3

    # 4. import_sources deduplicates M3U URLs across different Web/Desktop keys & supports merge=False
    store.add_source("Desktop M3U", "https://93.184.216.34/shared.m3u", added_at=NOW + 30)
    imported = store.import_sources(
        [
            {"id": "web_m3u_1", "name": "Web M3U Renamed", "url": "https://93.184.216.34/shared.m3u"},
            {"id": "web_m3u_dup", "name": "Web M3U Dup", "url": "https://93.184.216.34/shared.m3u"},
            {"id": "web_inline_new", "name": "Web Inline", "channels": [{"name": "D", "url": "https://93.184.216.38/d.m3u8"}]},
            {"id": "ssrf_bad", "name": "Bad", "url": "http://127.0.0.1/evil.m3u"},
        ],
        merge=True,
    )
    assert imported == 2
    m3u_matches = [s for s in store.list_sources() if s.url == "https://93.184.216.34/shared.m3u"]
    assert len(m3u_matches) == 1
    assert m3u_matches[0].name == "Web M3U Dup"

    # Replace mode (merge=False) drops prior sources and keeps only valid imported ones
    replaced = store.import_sources(
        {"sources": [{"id": "only_web", "name": "Only Web", "channels": [{"name": "Z", "url": "https://93.184.216.39/z.m3u8"}]}]},
        merge=False,
    )
    assert replaced == 1
    assert [s.key for s in store.list_sources()] == ["only_web"]


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "not-a-url",
        "file:///etc/passwd",
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "data:text/plain;base64,SGVsbG8=",
        "ftp://93.184.216.34/live.m3u8",
        "rtsp://93.184.216.34/live",
        "http://127.0.0.1/live.m3u8",
        "http://127.0.0.1:8080/live.ts",
        "http://[::1]:8000/live.m3u8",
        "http://[fe80::1]/live.m3u8",
        "http://[fc00::1]/live.m3u8",
        "http://[::ffff:127.0.0.1]/live.ts",
        "http://[::ffff:10.0.0.1]/live.ts",
        "http://[64:ff9b::127.0.0.1]/live.ts",
        "http://localhost/live.m3u8",
        "http://sub.localhost/live.m3u8",
        "http://nas.local/live.m3u8",
        "http://router.lan/live.m3u8",
        "http://svc.internal/live.m3u8",
        "http://10.0.0.12/live.m3u8",
        "http://172.16.0.5/live.ts",
        "http://192.168.1.50/live.ts",
        "http://169.254.169.254/latest/meta-data",
        "http://0.0.0.0/live.ts",
        "http://127.1/live.m3u8",
        "http://2130706433/live.m3u8",
        "http://0x7f000001/live.m3u8",
        "http://0177.0.0.1/live.m3u8",
        "https://user:secret@93.184.216.34/live.m3u8",
        "https://93.184.216.34/live.m3u8\r\nX-Injected: 1",
    ],
)
def test_inline_channel_and_source_ssrf_url_rejection(bad_url: str, tmp_path: Path) -> None:
    assert sanitize_inline_channel({"name": "Evil", "url": bad_url}) is None
    store = LiveCustomSourceStore(tmp_path / "ssrf.json")
    with pytest.raises(PublicHTTPURLError):
        store.add_source("Evil M3U", bad_url)
    with pytest.raises(PublicHTTPURLError):
        store.add_inline_source("Evil Inline", [{"name": "Evil", "url": bad_url}])
    assert store.list_sources() == []


def test_inline_source_filters_mixed_ssrf_malformed_and_sensitive_fields(tmp_path: Path) -> None:
    store = LiveCustomSourceStore(tmp_path / "mixed.json")

    raw_channels = [
        None,
        123,
        "https://93.184.216.34/bare-string.m3u8",
        {},
        {"name": "Missing URL"},
        {"name": "File Scheme", "url": "file:///etc/passwd"},
        {"name": "Loopback", "url": "http://127.0.0.1:9000/cam.m3u8"},
        {"name": "Private LAN", "url": "http://192.168.1.2/cam.m3u8"},
        {"name": "Metadata", "url": "http://169.254.169.254/latest/meta-data"},
        {
            # Web fallback raw-URL key MUST NOT persist raw URL in key field
            "key": "Safe TV:https://93.184.216.34/safe.m3u8",
            "name": "Safe Public TV",
            "url": "https://93.184.216.34/safe.m3u8",
            "group": "新闻",
            "logo": "/api/proxy/image?u=http%3A%2F%2F127.0.0.1%2Fprivate-logo.png",  # SSRF proxy logo -> stripped
            "referrer": "file:///C:/secret.html",                                  # bad referrer -> stripped
            "tvg_id": "safe.tv",
            "cookies": "session=SECRET_COOKIE",
            "token": "SECRET_TOKEN",
            "headers": {"Authorization": "Bearer SECRET"},
            "__proto__": {"polluted": True},
            "local_path": "C:/secret/file.m3u",
        },
    ]

    cleaned = sanitize_inline_channels(raw_channels)
    assert len(cleaned) == 1
    entry = cleaned[0]
    assert entry["name"] == "Safe Public TV"
    assert entry["url"] == "https://93.184.216.34/safe.m3u8"
    assert entry["logo"] == ""
    assert "key" not in entry
    assert "referrer" not in entry
    for forbidden in ("cookies", "token", "headers", "__proto__", "local_path"):
        assert forbidden not in entry

    saved = store.add_inline_source("混合净化源", raw_channels, added_at=NOW)
    assert saved.channel_count == 1
    disk_text = (tmp_path / "mixed.json").read_text(encoding="utf-8")
    for leak in ("127.0.0.1", "192.168.1.2", "169.254.169.254", "file://", "SECRET_COOKIE", "SECRET_TOKEN", "polluted"):
        assert leak not in disk_text

    # Non-list / malformed channels argument rejected cleanly
    with pytest.raises(PublicHTTPURLError):
        store.add_inline_source("Invalid Channels", "not-a-list")  # type: ignore[arg-type]
    with pytest.raises(PublicHTTPURLError):
        store.upsert_source({"name": "Empty", "url": "", "channels": []})


def test_web_flat_array_disk_load_cap_and_atomic_write_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Raw COZONE-Web flat JSON array written directly to disk loads cleanly with SSRF filtered out
    web_path = tmp_path / "live-custom-sources.json"
    web_payload = [
        {
            "id": "web_src_valid",
            "name": "网页端直播源",
            "updated_at": int(NOW * 1000),
            "channels": [
                {"name": "Public 1", "url": "https://93.184.216.34/p1.m3u8", "group": "综合"},
                {"name": "Blocked Loopback", "url": "http://127.0.0.1/secret.m3u8"},
            ],
        },
        {
            "id": "web_src_all_bad",
            "name": "全恶意源",
            "updated_at": int((NOW + 1) * 1000),
            "channels": [
                {"name": "Local File", "url": "file:///etc/hosts"},
                {"name": "Private", "url": "http://10.0.0.1/live.m3u8"},
            ],
        },
    ]
    web_path.write_text(json.dumps(web_payload, ensure_ascii=False), encoding="utf-8")

    store = LiveCustomSourceStore(web_path)
    loaded = store.list_sources()
    assert [s.key for s in loaded] == ["web_src_valid"]
    assert loaded[0].channel_count == 1
    assert loaded[0].added_at == pytest.approx(NOW)
    assert len(store.load()) == 1
    assert store.load()[0].name == "Public 1"

    # 2. Transactional atomic rollback: if os.replace fails, disk AND memory stay unchanged & 0 .tmp leak
    store.add_source("Stable M3U", "https://93.184.216.34/stable.m3u", added_at=NOW + 2)
    before_disk = web_path.read_text(encoding="utf-8")
    before_keys = [s.key for s in store.list_sources()]

    orig_replace = live_sources_store.os.replace
    monkeypatch.setattr(
        live_sources_store.os,
        "replace",
        lambda _src, _dst: (_ for _ in ()).throw(OSError("simulated disk full")),
    )
    with pytest.raises(OSError):
        store.add_inline_source("Failed Add", [{"name": "X", "url": "https://93.184.216.35/x.m3u8"}])
    with pytest.raises(OSError):
        store.remove_source("web_src_valid")

    assert web_path.read_text(encoding="utf-8") == before_disk
    assert [s.key for s in store.list_sources()] == before_keys
    assert list(tmp_path.glob("*.tmp")) == []

    monkeypatch.setattr(live_sources_store.os, "replace", orig_replace)
    assert store.remove_source("web_src_valid") is True
    assert len(LiveCustomSourceStore(web_path).list_sources()) == 1

    # 3. MAX_CUSTOM_SOURCES bound enforcement
    cap_path = tmp_path / "cap.json"
    monkeypatch.setattr(live_sources_store, "MAX_CUSTOM_SOURCES", 3)
    cap_store = LiveCustomSourceStore(cap_path)
    for i in range(5):
        cap_store.add_inline_source(
            f"Source {i}",
            [{"name": f"Ch {i}", "url": f"https://93.184.216.{40 + i}/live.m3u8"}],
            key=f"src-{i}",
            added_at=NOW + i,
        )
    assert [s.key for s in cap_store.list_sources()] == ["src-4", "src-3", "src-2"]
    assert len(LiveCustomSourceStore(cap_path).list_sources()) == 3
    monkeypatch.undo()
    assert MAX_CUSTOM_SOURCES == 64


def test_e02_target_files_pure_utf8_lf_and_privacy_gate_zero_hits(tmp_path: Path) -> None:
    import shutil
    from tools import privacy_gate

    targets = (
        ROOT / "cozone" / "core" / "live_health.py",
        ROOT / "cozone" / "core" / "live_sources_store.py",
        ROOT / "tests" / "test_v150_e02_live_favorites_inline_sources.py",
    )
    staged = tmp_path / "staged"
    staged.mkdir()
    needles = privacy_gate.words() or [b"localownercheck"]
    for path in targets:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {path}"
        raw.decode("utf-8")
        assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), f"privacy hit in {path.name}"
        shutil.copy2(path, staged / path.name)
    assert privacy_gate.scan_tree(staged, needles) == []

