"""v1.4.0 D15 regression suite: GlobalResumeHub full Live last_watched_channel dict alignment.

Covers:
1. Full ``last_watched_channel`` dictionary extraction matching ``LiveHubPage._record_last_watched_snapshot``
   (channel id, active_line_key, name, stream url, backup_urls, category, group, source_key/source_id,
   provider, country, language, logo, tvg_id, source_type, referrer, user_agent, watched_at/timestamp)
   and round-trip ``LiveChannel.from_dict(entry.payload["last_watched_channel"])``.
2. Alias/minimal dict schemas, builtin catalog & ``recent_channels`` hydration, and legacy string /
   ``last_channel_key`` backward compatibility.
3. Malformed JSON / wrong field types tolerance, strict zero-write read-only disk contract,
   zero-DNS SSRF URL sanitization, and private-portal isolation.
4. Real ``LiveHubPage._record_last_watched_snapshot`` -> ``GlobalResumeHub`` persistence handoff and
   cross-workspace ranking via ``watched_at``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sqlite3
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from cozone.core.global_resume_hub import (
    CINEMA_DB_FILENAME,
    LIVE_PREFS_FILENAME,
    GlobalResumeHub,
    ResumeEntry,
    is_private_portal_entry,
)
from cozone.core.live_catalog import FEATURED_LIVE_CHANNELS, LiveChannel
from cozone.core.live_epg import LiveEpgService
from cozone.core.live_health import LiveHealthStore
from cozone.core.settings import Settings
from cozone.gui.studio.page_live import LiveHubPage


def _write_live_prefs(directory: Path, content: object) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / LIVE_PREFS_FILENAME
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
    return path


def test_full_last_watched_channel_dict_alignment_and_live_channel_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Strictly offline: reading live-prefs.json MUST NEVER trigger DNS resolution.
    def _forbid_dns(*_args, **_kwargs):
        raise AssertionError("GlobalResumeHub._read_live_recent must never invoke socket.getaddrinfo")

    monkeypatch.setattr(socket, "getaddrinfo", _forbid_dns)

    prefs_path = _write_live_prefs(
        tmp_path,
        {
            "last_channel_key": "nhk-world",
            "last_source_key": "jp",
            "last_watched_channel": {
                "key": "nhk-world",
                "active_line_key": "nhk-world-line3",
                "name": "NHK World",
                "provider": "NHK",
                "country": "日本",
                "language": "英语",
                "category": "新闻资讯",
                "url": "https://cdn.example.com/live/nhk-l3.m3u8",
                "backup_urls": [
                    "https://bak1.example.com/live/nhk-l1.m3u8",
                    "https://bak2.example.com/live/nhk-l2.m3u8",
                    "https://cdn.example.com/live/nhk-l3.m3u8",  # dup of primary -> deduplicated
                    "https://bak1.example.com/live/nhk-l1.m3u8",  # dup backup -> deduplicated
                ],
                "source_type": "hls",
                "logo": "https://img.example.com/logos/nhk.png",
                "group": "国际新闻",
                "tvg_id": "NHKWorld.jp",
                "source_key": "jp-verified",
                "source_id": "src-jp-01",
                "referrer": "https://ref.example.com/live",
                "user_agent": "COZONE-TestAgent/1.0",
                "watched_at": 1735123456.75,
            },
        },
    )
    raw_before = prefs_path.read_bytes()
    mtime_before = prefs_path.stat().st_mtime_ns

    hub = GlobalResumeHub(tmp_path, local_data_dir=tmp_path)
    entries = hub.list_live_recent(limit=2)
    assert len(entries) == 1

    entry = entries[0]
    assert entry.workspace == "live"
    assert entry.item_id == "nhk-world"
    assert entry.title == "NHK World"
    assert entry.subtitle == "日本 · 新闻资讯"
    assert entry.progress_label == "上次频道"
    assert entry.position_value == pytest.approx(0.0)
    assert entry.updated_at == pytest.approx(1735123456.75)

    p = entry.payload
    # Legacy top-level keys preserved
    assert p["channel_key"] == "nhk-world"
    assert p["channel_name"] == "NHK World"
    assert p["source_key"] == "jp-verified"
    assert p["country"] == "日本"
    assert p["category"] == "新闻资讯"
    assert p["target_page"] == "live_home"

    # Full StudioWindow-ready flat payload keys
    assert p["channel_id"] == "nhk-world"
    assert p["active_line_key"] == "nhk-world-line3"
    assert p["name"] == "NHK World"
    assert p["url"] == "https://cdn.example.com/live/nhk-l3.m3u8"
    assert p["stream_url"] == "https://cdn.example.com/live/nhk-l3.m3u8"
    assert p["backup_urls"] == [
        "https://bak1.example.com/live/nhk-l1.m3u8",
        "https://bak2.example.com/live/nhk-l2.m3u8",
    ]
    assert p["source_type"] == "hls"
    assert p["source_id"] == "src-jp-01"
    assert p["provider"] == "NHK"
    assert p["language"] == "英语"
    assert p["group"] == "国际新闻"
    assert p["logo"] == "https://img.example.com/logos/nhk.png"
    assert p["tvg_id"] == "NHKWorld.jp"
    assert p["watched_at"] == pytest.approx(1735123456.75)
    assert p["timestamp"] == pytest.approx(1735123456.75)

    # Embedded complete last_watched_channel dict
    lwc = p["last_watched_channel"]
    assert isinstance(lwc, dict)
    assert lwc["key"] == "nhk-world"
    assert lwc["active_line_key"] == "nhk-world-line3"
    assert lwc["name"] == "NHK World"
    assert lwc["provider"] == "NHK"
    assert lwc["country"] == "日本"
    assert lwc["language"] == "英语"
    assert lwc["category"] == "新闻资讯"
    assert lwc["url"] == "https://cdn.example.com/live/nhk-l3.m3u8"
    assert lwc["backup_urls"] == [
        "https://bak1.example.com/live/nhk-l1.m3u8",
        "https://bak2.example.com/live/nhk-l2.m3u8",
    ]
    assert lwc["source_type"] == "hls"
    assert lwc["logo"] == "https://img.example.com/logos/nhk.png"
    assert lwc["group"] == "国际新闻"
    assert lwc["tvg_id"] == "NHKWorld.jp"
    assert lwc["source_key"] == "jp-verified"
    assert lwc["source_id"] == "src-jp-01"
    assert lwc["referrer"] == "https://ref.example.com/live"
    assert lwc["user_agent"] == "COZONE-TestAgent/1.0"
    assert lwc["watched_at"] == pytest.approx(1735123456.75)

    # StudioWindow can construct LiveChannel directly from payload["last_watched_channel"]
    ch = LiveChannel.from_dict(lwc)
    assert ch.key == "nhk-world"
    assert ch.name == "NHK World"
    assert ch.url == "https://cdn.example.com/live/nhk-l3.m3u8"
    assert ch.backup_urls == (
        "https://bak1.example.com/live/nhk-l1.m3u8",
        "https://bak2.example.com/live/nhk-l2.m3u8",
    )
    assert ch.source_type == "hls"
    assert ch.logo == "https://img.example.com/logos/nhk.png"
    assert ch.group == "国际新闻"
    assert ch.tvg_id == "NHKWorld.jp"
    assert ch.referrer == "https://ref.example.com/live"
    assert ch.user_agent == "COZONE-TestAgent/1.0"

    # Serialization round-trip and defensive copy isolation
    as_dict = entry.to_dict()
    assert json.loads(json.dumps(as_dict, ensure_ascii=False))["payload"]["last_watched_channel"]["key"] == "nhk-world"
    as_dict["payload"]["last_watched_channel"]["name"] = "MUTATED"
    as_dict["payload"]["backup_urls"].append("https://mutated.example.com/x.m3u8")
    assert entry.payload["last_watched_channel"]["name"] == "NHK World"
    assert len(entry.payload["backup_urls"]) == 2

    # Strictly read-only on disk
    assert prefs_path.read_bytes() == raw_before
    assert prefs_path.stat().st_mtime_ns == mtime_before
    assert sorted(x.name for x in tmp_path.iterdir()) == [LIVE_PREFS_FILENAME]


def test_alias_fields_lines_source_type_inference_and_stale_top_level_isolation(tmp_path: Path) -> None:
    # No top-level last_channel_key; uses id/stream_url/lines/source_id/timestamp aliases.
    # Also includes stale top-level legacy keys belonging to a DIFFERENT channel key.
    _write_live_prefs(
        tmp_path,
        {
            "last_channel_key": "stale-old-channel",
            "last_channel_name": "Stale Channel",
            "last_channel_country": "旧地区",
            "last_channel_category": "旧分类",
            "last_watched_channel": {
                "id": "cctv1-hd",
                "name": "CCTV-1 综合",
                "stream_url": "https://cdn.example.com/cctv1/master.m3u8",
                "lines": [
                    "https://bak1.example.com/cctv1.m3u8",
                    {"url": "https://bak2.example.com/cctv1.m3u8"},
                ],
                "category": "综合",
                "group": "央视频道",
                "source_id": "mainland-custom",
                "logo": "https://img.example.com/cctv1.png",
                "timestamp": 1735200000.0,
            },
        },
    )

    hub = GlobalResumeHub(tmp_path, local_data_dir=tmp_path)
    entries = hub.list_live_recent()
    assert len(entries) == 1
    e = entries[0]
    assert e.item_id == "cctv1-hd"
    assert e.title == "CCTV-1 综合"
    # Stale country from stale-old-channel must NOT bleed into cctv1-hd
    assert e.payload["country"] == ""
    assert e.payload["category"] == "综合"
    assert e.payload["group"] == "央视频道"
    assert e.payload["source_id"] == "mainland-custom"
    assert e.payload["source_key"] == "mainland-custom"
    assert e.payload["url"] == "https://cdn.example.com/cctv1/master.m3u8"
    assert e.payload["source_type"] == "hls"
    assert e.payload["backup_urls"] == [
        "https://bak1.example.com/cctv1.m3u8",
        "https://bak2.example.com/cctv1.m3u8",
    ]
    assert e.payload["logo"] == "https://img.example.com/cctv1.png"
    assert e.updated_at == pytest.approx(1735200000.0)
    assert LiveChannel.from_dict(e.payload["last_watched_channel"]).key == "cctv1-hd"

    # Minimal {name, url} radio stream without explicit key or source_type -> infers "stream"
    radio_dir = tmp_path / "radio"
    _write_live_prefs(
        radio_dir,
        {
            "last_watched_channel": {
                "name": "Groove Salad",
                "url": "https://ice1.somafm.com/groovesalad-128-mp3",
                "group": "Ambient Radio",
            }
        },
    )
    radio_entries = GlobalResumeHub(radio_dir, local_data_dir=radio_dir).list_live_recent()
    assert len(radio_entries) == 1
    re_entry = radio_entries[0]
    assert re_entry.item_id == "Groove Salad"
    assert re_entry.title == "Groove Salad"
    assert re_entry.subtitle == "Ambient Radio"
    assert re_entry.payload["source_type"] == "stream"
    assert re_entry.payload["last_watched_channel"]["url"] == "https://ice1.somafm.com/groovesalad-128-mp3"


def test_legacy_string_and_minimal_fallbacks_with_builtin_and_recent_hydration(tmp_path: Path) -> None:
    # 1) Legacy string last_watched_channel referencing an unknown external key
    d1 = tmp_path / "legacy_str_unknown"
    _write_live_prefs(
        d1,
        {
            "last_watched_channel": "nhk-world-japan",
            "last_channel_name": "NHK World",
            "last_channel_country": "日本",
            "last_channel_category": "新闻资讯",
            "last_source_key": "jp",
            "updated_at": 1900.0,
        },
    )
    e1 = GlobalResumeHub(d1, local_data_dir=d1).list_live_recent()[0]
    assert e1.item_id == "nhk-world-japan"
    assert e1.title == "NHK World"
    assert e1.subtitle == "日本 · 新闻资讯"
    assert e1.updated_at == pytest.approx(1900.0)
    assert e1.payload["channel_key"] == "nhk-world-japan"
    assert e1.payload["source_key"] == "jp"
    assert e1.payload["source_id"] == "jp"
    assert e1.payload["url"] == ""
    assert e1.payload["last_watched_channel"]["key"] == "nhk-world-japan"
    assert e1.payload["last_watched_channel"]["name"] == "NHK World"
    assert LiveChannel.from_dict(e1.payload["last_watched_channel"]).key == "nhk-world-japan"

    # 2) Legacy string last_watched_channel matching a real builtin catalog channel -> hydrates full URL
    builtin_sample = FEATURED_LIVE_CHANNELS[0]
    d2 = tmp_path / "legacy_str_builtin"
    _write_live_prefs(d2, {"last_watched_channel": builtin_sample.key})
    e2 = GlobalResumeHub(d2, local_data_dir=d2).list_live_recent()[0]
    assert e2.item_id == builtin_sample.key
    assert e2.title == builtin_sample.name
    assert e2.payload["url"] == builtin_sample.url
    assert e2.payload["source_type"] == builtin_sample.source_type
    assert e2.payload["country"] == builtin_sample.country
    assert e2.payload["category"] == builtin_sample.category
    assert e2.payload["last_watched_channel"]["url"] == builtin_sample.url
    assert LiveChannel.from_dict(e2.payload["last_watched_channel"]).url == builtin_sample.url

    # 3) Legacy last_channel_key hydrated from persisted recent_channels snapshot
    d3 = tmp_path / "legacy_key_recent"
    _write_live_prefs(
        d3,
        {
            "last_channel_key": "custom-art-tv",
            "last_source_key": "custom",
            "recent_channels": [
                {
                    "key": "custom-art-tv",
                    "name": "艺术频道 HD",
                    "provider": "CustomM3U",
                    "country": "法国",
                    "language": "法语",
                    "category": "文化",
                    "url": "https://cdn.example.com/art-hd.m3u8",
                    "source_type": "hls",
                    "logo": "https://img.example.com/art.png",
                    "group": "欧洲精选",
                    "tvg_id": "Arte.fr",
                }
            ],
            "updated_at": 2500.0,
        },
    )
    e3 = GlobalResumeHub(d3, local_data_dir=d3).list_live_recent()[0]
    assert e3.item_id == "custom-art-tv"
    assert e3.title == "艺术频道 HD"
    assert e3.payload["url"] == "https://cdn.example.com/art-hd.m3u8"
    assert e3.payload["logo"] == "https://img.example.com/art.png"
    assert e3.payload["group"] == "欧洲精选"
    assert e3.payload["last_watched_channel"]["tvg_id"] == "Arte.fr"

    # 4) Legacy YouTube official_web migrates in memory to youtube_live WITHOUT touching disk
    d4 = tmp_path / "legacy_yt_official"
    yt_path = _write_live_prefs(
        d4,
        {
            "last_watched_channel": {
                "key": "fl-webcams-venice",
                "name": "Venice Canal",
                "provider": "Famelack Webcams",
                "country": "意大利",
                "language": "",
                "category": "街景",
                "url": "https://www.youtube-nocookie.com/embed/r8N6IsoIkTk",
                "source_type": "official_web",
                "watched_at": 3100.0,
            }
        },
    )
    before_bytes = yt_path.read_bytes()
    e4 = GlobalResumeHub(d4, local_data_dir=d4).list_live_recent()[0]
    assert e4.payload["source_type"] == "youtube_live"
    assert e4.payload["last_watched_channel"]["source_type"] == "youtube_live"
    assert yt_path.read_bytes() == before_bytes  # strictly read-only

    # 5) Retired non-YouTube official_web snapshot is dropped cleanly WITHOUT touching disk
    d5 = tmp_path / "retired_official"
    ret_path = _write_live_prefs(
        d5,
        {
            "last_channel_key": "jp-nhk-plus",
            "last_watched_channel": {
                "key": "jp-nhk-plus",
                "name": "NHK+",
                "url": "https://plus.nhk.jp/",
                "source_type": "official_web",
            },
        },
    )
    before_ret = ret_path.read_bytes()
    assert GlobalResumeHub(d5, local_data_dir=d5).list_live_recent() == []
    assert ret_path.read_bytes() == before_ret


def test_malformed_json_bad_types_and_ssrf_privacy_guards(tmp_path: Path) -> None:
    # 1) Corrupt JSON / wrong root type / empty file / missing dir
    missing = tmp_path / "does_not_exist"
    assert GlobalResumeHub(missing, local_data_dir=missing).list_live_recent() == []
    assert not missing.exists()

    for idx, bad_payload in enumerate(
        (
            "{truncated json!!!",
            "[]",
            "\"plain string\"",
            "12345",
            "",
            {"last_watched_channel": 98765},
            {"last_watched_channel": True},
            {"last_watched_channel": ["list", "not", "dict"]},
            {"last_watched_channel": {}},
            {"last_watched_channel": {"key": ["bad"], "name": {"nested": 1}}},
            {"last_channel_key": 42},
        )
    ):
        case_dir = tmp_path / f"bad_{idx}"
        _write_live_prefs(case_dir, bad_payload)
        assert GlobalResumeHub(case_dir, local_data_dir=case_dir).list_live_recent() == []

    # 2) Malformed last_watched_channel type still falls back to valid last_channel_key
    fb_dir = tmp_path / "malformed_lwc_fallback"
    _write_live_prefs(
        fb_dir,
        {
            "last_channel_key": "fallback-ch",
            "last_channel_name": "Fallback TV",
            "last_watched_channel": ["corrupt"],
            "updated_at": 1234.0,
        },
    )
    fb_entries = GlobalResumeHub(fb_dir, local_data_dir=fb_dir).list_live_recent()
    assert len(fb_entries) == 1
    assert fb_entries[0].item_id == "fallback-ch"
    assert fb_entries[0].title == "Fallback TV"

    # 3) Bad nested types + non-public SSRF URLs are sanitized without throwing
    ssrf_dir = tmp_path / "ssrf_and_types"
    ssrf_path = _write_live_prefs(
        ssrf_dir,
        {
            "last_watched_channel": {
                "key": "mixed-ch",
                "name": "Mixed Channel",
                "url": "http://127.0.0.1:8080/internal.m3u8",
                "backup_urls": [
                    123,
                    None,
                    "http://192.168.1.5/lan.m3u8",
                    "file:///etc/passwd",
                    "javascript:alert(1)",
                    "https://user:pass@cdn.example.com/secret.m3u8",
                    "https://public-bak.example.com/live.m3u8",
                ],
                "logo": "http://10.0.0.2/logo.png",
                "referrer": "http://localhost/ref",
                "watched_at": True,
                "timestamp": "not-a-number",
                "group": ["not", "a", "string"],
            }
        },
    )
    ssrf_entries = GlobalResumeHub(ssrf_dir, local_data_dir=ssrf_dir).list_live_recent()
    assert len(ssrf_entries) == 1
    se = ssrf_entries[0]
    assert se.payload["url"] == ""
    assert se.payload["logo"] == ""
    assert se.payload["group"] == ""
    assert "referrer" not in se.payload["last_watched_channel"]
    assert se.payload["backup_urls"] == ["https://public-bak.example.com/live.m3u8"]
    # Invalid boolean/string timestamps fall back to file mtime
    assert se.updated_at == pytest.approx(ssrf_path.stat().st_mtime, rel=1e-3)

    # 4) Private portal markers inside last_watched_channel or backup_urls are strictly blocked
    for idx, poison_lwc in enumerate(
        (
            {"key": "javdb-live-1", "name": "Normal", "url": "https://cdn.example.com/a.m3u8"},
            {"key": "ch-1", "name": "Normal", "url": "https://missav.example/live.m3u8"},
            {
                "key": "ch-2",
                "name": "Normal",
                "url": "https://cdn.example.com/a.m3u8",
                "backup_urls": ["https://vhub.example/bak.m3u8"],
            },
            {"key": "ch-3", "name": "Normal", "source_id": "comic_state", "url": "https://cdn.example.com/a.m3u8"},
        )
    ):
        pdir = tmp_path / f"poison_{idx}"
        _write_live_prefs(pdir, {"last_watched_channel": poison_lwc})
        assert GlobalResumeHub(pdir, local_data_dir=pdir).list_live_recent() == []

    # Manually crafted ResumeEntry with private portal hidden inside nested payload["last_watched_channel"]
    nested_poison = ResumeEntry(
        workspace="live",
        item_id="safe-id",
        title="Safe Title",
        subtitle="Safe Sub",
        progress_label="上次频道",
        position_value=0.0,
        updated_at=5000.0,
        payload={
            "target_page": "live_home",
            "last_watched_channel": {
                "key": "safe-id",
                "name": "Safe Title",
                "url": "https://cdn.example.com/safe.m3u8",
                "backup_urls": ["https://javdb.example/hidden.m3u8"],
            },
        },
    )
    assert is_private_portal_entry(nested_poison) is True


def test_live_hub_page_record_snapshot_end_to_end_and_cross_workspace_ranking(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None

    prefs_path = tmp_path / LIVE_PREFS_FILENAME
    host = SimpleNamespace(s=Settings(out_dir=str(tmp_path / "dl")))
    page = LiveHubPage(
        host,
        health_store=LiveHealthStore(tmp_path / "live-health.json"),
        epg_service=LiveEpgService(cache_path=tmp_path / "live-epg.json"),
        prefs_path=prefs_path,
        auto_probe=False,
    )
    try:
        ch = LiveChannel(
            key="e2e-nhk-world",
            name="NHK World E2E",
            provider="NHK Public",
            country="日本",
            language="英语",
            category="新闻",
            url="https://93.184.216.34/nhk-e2e.m3u8",
            source_type="hls",
            logo="https://93.184.216.34/nhk-logo.png",
            group="Global News",
            tvg_id="nhk.e2e",
        )
        page._active_source_key = "jp"
        saved_snap = page._record_last_watched_snapshot(ch, watched_at=8888.5)
        assert saved_snap["key"] == "e2e-nhk-world"
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()

    # Seed an older cinema entry (updated_at = 5000.0) to verify Live watched_at (8888.5) ranks #1
    conn = sqlite3.connect(str(tmp_path / CINEMA_DB_FILENAME))
    conn.execute(
        """
        CREATE TABLE watch_history (
            item_key TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            position_ms INTEGER DEFAULT 0,
            duration_ms INTEGER DEFAULT 0,
            updated_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO watch_history VALUES (?, ?, ?, ?, ?)",
        ("cinema:older", "较早电影", 300_000, 3_600_000, 5000.0),
    )
    conn.commit()
    conn.close()

    hub = GlobalResumeHub(tmp_path, local_data_dir=tmp_path)
    recent = hub.list_recent(limit=3)
    assert [e.workspace for e in recent] == ["live", "cinema"]
    live_entry = recent[0]
    assert live_entry.item_id == "e2e-nhk-world"
    assert live_entry.title == "NHK World E2E"
    assert live_entry.updated_at == pytest.approx(8888.5)
    assert live_entry.payload["url"] == "https://93.184.216.34/nhk-e2e.m3u8"
    assert live_entry.payload["logo"] == "https://93.184.216.34/nhk-logo.png"
    assert live_entry.payload["group"] == "Global News"
    assert live_entry.payload["source_key"] == "jp"
    assert live_entry.payload["source_id"] == "jp"
    reconstructed = LiveChannel.from_dict(live_entry.payload["last_watched_channel"])
    assert reconstructed.key == ch.key
    assert reconstructed.name == ch.name
    assert reconstructed.url == ch.url
    assert reconstructed.logo == ch.logo
    assert reconstructed.group == ch.group
    assert reconstructed.tvg_id == ch.tvg_id
    assert reconstructed.source_type == ch.source_type


def test_local_data_dir_live_prefs_resolution_and_window_handoff_contract(tmp_path: Path) -> None:
    app_dir = tmp_path / "roaming_appdata"
    local_dir = tmp_path / "local_appdata"
    app_dir.mkdir(parents=True, exist_ok=True)
    _write_live_prefs(
        local_dir,
        {
            "last_channel_key": "prod-live-1",
            "last_watched_channel": {
                "key": "prod-live-1",
                "active_line_key": "prod-live-1-bak",
                "name": "新闻直连 1080P",
                "provider": "PublicTV",
                "country": "中国香港",
                "language": "粤语",
                "category": "新闻",
                "url": "https://cdn.example.com/hk-news.m3u8",
                "backup_urls": ["https://bak.example.com/hk-news.m3u8"],
                "source_type": "hls",
                "logo": "https://img.example.com/hk.png",
                "group": "港澳频道",
                "tvg_id": "HKNews.hk",
                "source_key": "hk",
                "watched_at": 1735300000.0,
            },
        },
    )

    hub = GlobalResumeHub(app_dir, local_data_dir=local_dir)
    entries = hub.list_live_recent(limit=2)
    assert len(entries) == 1
    data = entries[0].to_dict()
    assert data["workspace"] == "live"
    payload = data["payload"]
    assert payload["target_page"] == "live_home"
    assert payload["channel_key"] == "prod-live-1"
    assert payload["channel_id"] == "prod-live-1"
    assert payload["active_line_key"] == "prod-live-1-bak"
    assert payload["url"] == "https://cdn.example.com/hk-news.m3u8"
    assert payload["stream_url"] == "https://cdn.example.com/hk-news.m3u8"
    assert payload["backup_urls"] == ["https://bak.example.com/hk-news.m3u8"]
    assert payload["category"] == "新闻"
    assert payload["group"] == "港澳频道"
    assert payload["source_id"] == "hk"
    assert payload["logo"] == "https://img.example.com/hk.png"
    assert payload["timestamp"] == pytest.approx(1735300000.0)
    rebuilt = LiveChannel.from_dict(payload["last_watched_channel"])
    assert rebuilt.url == "https://cdn.example.com/hk-news.m3u8"
    assert rebuilt.backup_urls == ("https://bak.example.com/hk-news.m3u8",)
    # Reading from local_data_dir must NOT create live-prefs.json inside app_dir
    assert not (app_dir / LIVE_PREFS_FILENAME).exists()

