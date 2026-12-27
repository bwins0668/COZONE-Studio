"""Offline unit & UI wiring tests for COZONE v1.0.0 Complete Redacted Configuration Capsule (Schema v3)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import struct
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QFileDialog

import cozone
from cozone.core import config_backup, settings as settings_mod, vhub_registry
from cozone.core.cinema_models import CinemaItem
from cozone.core.cinema_store import CinemaStore
from cozone.core.keyword_watch import KeywordWatchStore
from cozone.core.legacy_names import LEGACY_APP_NAME
from cozone.core.music_favorites import Favorite, PlaylistFavorites, SCHEMA as PLAYLIST_FAV_SCHEMA
from cozone.core.music_library_store import LocalMusicTrack, MusicLibraryStore
from cozone.core.settings import Settings
from cozone.gui.studio import page_control_center
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_control_center import ControlCenterPage
from cozone.gui.studio.theme import studio_theme
from cozone.gui.studio.widgets import StudioCard
from tests import qt_helpers

qt_helpers.silence_message_boxes(page_control_center)


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _isolated_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setattr(page_control_center.autostart, "set_enabled", lambda *_a, **_k: True)
    return appdata / "COZONE"


def _seed_full_source_profile(src_dir: Path, raw_audio_dir: Path) -> None:
    src_dir.mkdir(parents=True, exist_ok=True)
    raw_audio_dir.mkdir(parents=True, exist_ok=True)

    # 1. Settings (including sensitive proxy & custom proxy credentials that must be redacted)
    (src_dir / "settings.json").write_text(
        json.dumps(
            {
                "theme": "paper",
                "ui_accent": "amber",
                "ui_density": "compact",
                "ui_scale": 110,
                "motion_mode": "reduced",
                "max_tasks": 8,
                "proxy": "http://proxy_user:SECRET_PROXY_PASS@127.0.0.1:7890",
                "proxy_policy": {"youtube": "custom", "bilibili": "direct"},
                "proxy_custom": {
                    "youtube": "http://yt_user:SECRET_YT_PASS@198.51.100.25:8080?token=SECRET_QTOK",
                    "bilibili": "",
                },
                "cookie_secret": "SECRET_COOKIE_SETTING",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 2. Cinema SQLite state + custom cinema sources
    cstore = CinemaStore(base_dir=src_dir)
    try:
        item = CinemaItem(
            key="demo_vod:vod_101",
            source_id="demo_vod",
            source_name="DemoVOD",
            vod_id="vod_101",
            title="Interstellar Odyssey",
            poster_url="https://img.example.com/poster.jpg?token=SECRET_IMG_TOK&w=400",
            detail_url="https://vod.example.com/api.php/provide/vod/?ac=detail&ids=101&auth=SECRET_AUTH",
            category="Sci-Fi",
            year="2026",
            remarks="HD",
        )
        cstore.record_progress(
            item,
            route_name="RouteA",
            episode_index=2,
            episode_name="EP03",
            episode_url="https://cdn.example.com/hls/ep03.m3u8?token=SECRET_HLS_TOK",
            position_ms=145_000,
            duration_ms=2_700_000,
        )
        cstore.toggle_watchlist(item)
    finally:
        cstore.close()

    (src_dir / "cinema_sources.json").write_text(
        json.dumps({"sources": [{"id": "csrc_1", "name": "PublicVOD", "api": "https://vod.example.com/api.php/provide/vod/"}]}),
        encoding="utf-8",
    )

    # 3. Live TV prefs & custom sources
    (src_dir / "live-prefs.json").write_text(
        json.dumps({"region": "jp", "favorites": ["nhk_world", "tokyo_mx"]}),
        encoding="utf-8",
    )
    (src_dir / "live-custom-sources.json").write_text(
        json.dumps(
            {
                "sources": [
                    {
                        "id": "live_1",
                        "name": "News Live",
                        "url": "https://live.example.com/playlist.m3u8?token=SECRET_LIVE_TOK&fmt=hls",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # 4. Vhub modules & vhub custom sources (strip userinfo & query tokens, keep MacCMS ac=detail)
    (src_dir / "vhub_modules.json").write_text(
        json.dumps(
            {
                "missav": {"enabled": False, "note": "Paused"},
                "av91": {
                    "enabled": True,
                    "entry_url": "https://vip:SECRET_VHUB_PASS@vod1.example.org/api.php/provide/vod/?ac=detail&token=SECRET_VHUB_TOK#top",
                    "note": "Custom VOD",
                },
                "playback_history": {"secret": "MUST_DROP"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (src_dir / "vhub_sources.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "toggles": {"eporner": True, "p91": False},
                "custom_sources": [
                    {
                        "key": "custom_vod_alpha",
                        "title": "Alpha VOD",
                        "url": "https://admin:SECRET_ALPHA@alpha.example.net/api.php/provide/vod/?ac=list&sig=SECRET_SIG",
                        "kind": "custom_maccms",
                        "enabled": True,
                        "cookies": "SECRET_CUSTOM_COOKIE",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 5. MusicLibraryStore (favorites + quality + user playlists, plus local raw audio that MUST be excluded)
    raw_flac = raw_audio_dir / "local_master.flac"
    raw_flac.write_bytes(b"fLaC\x00\x00\x00\x22")
    mstore = MusicLibraryStore(src_dir / "music_library.db")
    try:
        mstore.add_folder(raw_audio_dir)
        mstore.upsert_track(
            LocalMusicTrack(
                id="local_raw_01",
                path=str(raw_flac),
                title="Local Raw Master",
                artist="Studio Artist",
                album="Private Disk",
                codec="flac",
                sample_rate=96000,
                bit_depth=24,
                lossless=True,
                lrc_path=str(raw_audio_dir / "local_master.lrc"),
                cover_path=str(raw_audio_dir / "cover.jpg"),
            )
        )
        mstore.set_preferred_quality("hires")
        mstore.toggle_favorite_track(
            {
                "track_id": "wy:song_9001",
                "title": "Blue Horizon",
                "artist": "Aurora",
                "album": "Skyline",
                "source": "wy",
                "duration_sec": 242.5,
                "cover_url": "https://music.example.com/cover1.jpg?token=SECRET_COV_TOK&param=300y300",
                "stream_url": "https://cdn.example.com/ephemeral.flac?auth=SECRET_STREAM",
                "path": str(raw_flac),
            }
        )
        mstore.toggle_favorite_track(
            {
                "track_id": "tx:song_9002",
                "title": "Night Train",
                "artist": "Metro",
                "album": "Midnight",
                "source": "tx",
                "duration_sec": 198.0,
            }
        )
        # Also store a custom user playlist inside music_prefs
        with mstore._lock:
            mstore._conn.execute(
                "INSERT OR REPLACE INTO music_prefs(key, value, updated_at) VALUES (?, ?, ?)",
                (
                    "user_playlists_v1",
                    json.dumps(
                        [
                            {
                                "id": "upl_coding",
                                "title": "Late Night Coding",
                                "tracks": [
                                    {
                                        "track_id": "wy:song_9001",
                                        "title": "Blue Horizon",
                                        "artist": "Aurora",
                                        "path": str(raw_flac),
                                        "stream_url": "https://cdn.example.com/signed.mp3?sig=SECRET",
                                    }
                                ],
                            }
                        ],
                        ensure_ascii=False,
                    ),
                    1700000000.0,
                ),
            )
            mstore._conn.commit()
    finally:
        mstore.close()

    # Online saved playlist favorites (PlaylistFavorites)
    (src_dir / "music_playlist_favorites.json").write_text(
        json.dumps(
            {
                "schema": PLAYLIST_FAV_SCHEMA,
                "favorites": [
                    Favorite(
                        source="wy",
                        kind="playlist",
                        playlist_id="887766",
                        title=" Synthwave Essentials",
                        creator="Curator",
                        cover_url="https://music.example.com/pl.jpg",
                        ref="wy:887766",
                        added_at=1700000100.0,
                        downloaded=("s1", "s2"),
                    ).to_dict()
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 6. Redacted last music session queue
    (src_dir / "music_last_session.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "active_index": 0,
                "queue": [
                    {
                        "title": "Blue Horizon",
                        "artist": "Aurora",
                        "album": "Skyline",
                        "source": "wy",
                        "song_id": "9001",
                        "duration_sec": 242.5,
                        "cover_url": "https://music.example.com/c.jpg?sign=SECRET_SIGN&size=200",
                        "stream_url": "https://cdn.example.com/signed.flac?token=SECRET_STREAM_2",
                        "path": str(raw_flac),
                        "cookies": "MUSIC_U=SECRET_MUSIC_COOKIE",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 7. Netdisk keyword watches + netdisk/subscription/automation files
    kw_store = KeywordWatchStore(base_dir=src_dir)
    kw_store.add_keyword("Linux ISO 2026", format_filter="iso")
    kw_store.add_keyword("OpenCourseWare", auto_download=False)

    (src_dir / "netdisk_sources.json").write_text(
        json.dumps(
            {
                "schema": 3,
                "sources": [
                    {
                        "id": "nd_1",
                        "name": "PanSearch",
                        "kind": "pansou_api",
                        "endpoint": "https://pan.example.com/api/search?token=SECRET_ND_URL_TOK&q={keyword}",
                        "token": "SECRET_ND_BEARER",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (src_dir / "subscriptions.json").write_text(
        json.dumps([{"key": "bilibili:12345", "url": "https://space.bilibili.com/12345"}]),
        encoding="utf-8",
    )
    (src_dir / "automation_rules.json").write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "id": "r1",
                        "name": "Auto Remux",
                        "action": "remux_mp4",
                        "webhook_url": "https://hooks.example.com/notify?secret=SECRET_HOOK",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )


def test_v100_full_capsule_roundtrip_all_sections_and_inspect(tmp_path: Path) -> None:
    src_dir = tmp_path / "src_profile"
    raw_audio_dir = tmp_path / "raw_audio"
    dst_dir = tmp_path / "dst_profile"
    cap_zip = tmp_path / "capsules" / "v100_full.zip"

    _seed_full_source_profile(src_dir, raw_audio_dir)

    assert config_backup.BACKUP_SCHEMA == 3
    bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
    assert cap_zip.is_file()
    assert bundle["schema"] == 3
    assert bundle["app"] == "COZONE"
    assert bundle["version"] == cozone.__version__
    assert bundle["redacted"] is True
    # Zero leftover .tmp files next to destination archive
    assert list(cap_zip.parent.glob("*.tmp")) == []

    # Inspect capsule metadata & per-section counts without touching disk
    info = config_backup.inspect_backup_capsule(cap_zip)
    assert info["version"] == cozone.__version__
    assert info["schema"] == 3
    assert info["created_at"] > 0
    sec = info["sections"]
    assert sec["cinema_state.json"] == 2  # 1 watch_history + 1 watchlist
    assert sec["cinema_sources.json"] == 1
    assert sec["live-prefs.json"] == 2
    assert sec["live-custom-sources.json"] == 1
    assert sec["vhub_modules.json"] == 2  # missav + av91 ('playback_history' dropped)
    assert sec["vhub_sources.json"] == 3  # 2 toggles + 1 custom source
    assert sec["music_library_state.json"] == 4  # 2 favorites + 2 playlists (custom + PlaylistFavorites)
    assert sec["music_playlist_favorites.json"] == 1
    assert sec["music_last_session.json"] == 1
    assert sec["keyword_watches.json"] == 2
    assert sec["netdisk_sources.json"] == 1
    assert sec["subscriptions.json"] == 1
    assert sec["automation_rules.json"] == 1
    assert info["total_items"] == sum(sec.values())

    # Restore into clean destination profile (preserving existing local out_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    keep_dl = str(tmp_path / "keep_downloads")
    (dst_dir / "settings.json").write_text(json.dumps({"out_dir": keep_dl}), encoding="utf-8")

    restored = config_backup.import_migration_capsule(cap_zip, base_dir=dst_dir)
    assert restored == sec
    assert list(dst_dir.glob("*.tmp")) == []

    # Verify Settings merged & proxy passwords/tokens stripped
    merged_settings = json.loads((dst_dir / "settings.json").read_text(encoding="utf-8"))
    assert merged_settings["out_dir"] == keep_dl
    assert merged_settings["theme"] == "paper"
    assert merged_settings["ui_accent"] == "amber"
    assert merged_settings["max_tasks"] == 8
    assert "proxy" not in merged_settings
    assert "cookie_secret" not in merged_settings
    assert merged_settings["proxy_custom"]["youtube"] == "http://198.51.100.25:8080"

    # Verify Cinema SQLite history & watchlist restored with query tokens stripped
    cstore2 = CinemaStore(base_dir=dst_dir)
    try:
        hist = cstore2.list_history()
        wl = cstore2.list_watchlist()
        assert len(hist) == 1 and hist[0].title == "Interstellar Odyssey"
        assert hist[0].position_ms == 145_000
        assert "SECRET_" not in hist[0].episode_url and "SECRET_" not in hist[0].detail_url
        assert "ac=detail" in hist[0].detail_url and "ids=101" in hist[0].detail_url
        assert len(wl) == 1 and wl[0].vod_id == "vod_101"
    finally:
        cstore2.close()

    # Verify Vhub overrides & custom sources restored with userinfo/tokens stripped and ac= kept
    vhub_mods = json.loads((dst_dir / "vhub_modules.json").read_text(encoding="utf-8"))
    assert "playback_history" not in vhub_mods
    assert vhub_mods["missav"]["enabled"] is False
    assert vhub_mods["av91"]["entry_url"] == "https://vod1.example.org/api.php/provide/vod/?ac=detail"

    vhub_srcs = json.loads((dst_dir / "vhub_sources.json").read_text(encoding="utf-8"))
    assert vhub_srcs["toggles"] == {"eporner": True, "p91": False}
    assert len(vhub_srcs["custom_sources"]) == 1
    assert vhub_srcs["custom_sources"][0]["url"] == "https://alpha.example.net/api.php/provide/vod/?ac=list"
    assert "cookies" not in vhub_srcs["custom_sources"][0]

    # Verify MusicLibraryStore favorites & playlists restored while local raw audio tracks/folders EXCLUDED
    mstore2 = MusicLibraryStore(dst_dir / "music_library.db")
    try:
        assert mstore2.get_preferred_quality() == "hires"
        assert mstore2.is_favorite("wy:song_9001") is True
        assert mstore2.is_favorite("tx:song_9002") is True
        favs = mstore2.list_favorites()
        assert {f["track_id"] for f in favs} == {"wy:song_9001", "tx:song_9002"}
        for fav in favs:
            assert "path" not in fav and "stream_url" not in fav
            assert "SECRET_" not in json.dumps(fav)
        # Raw local audio tracks and folders must NEVER be migrated
        assert mstore2.stats()["total"] == 0
        assert mstore2.list_folders() == []
        # Custom user playlist restored into authoritative user_playlists table (no legacy zombie pref)
        pls = mstore2.list_playlists()
        assert len(pls) == 1 and pls[0]["name"] == "Late Night Coding"
        ptracks = mstore2.get_playlist_tracks(pls[0]["id"])
        assert len(ptracks) == 1
        assert "path" not in ptracks[0] and "stream_url" not in ptracks[0]
        mig_row = mstore2._conn.execute(
            "SELECT value FROM music_prefs WHERE key = 'user_playlists_table_migrated_v1'"
        ).fetchone()
        assert mig_row is not None and mig_row["value"] == "1"
        legacy_row = mstore2._conn.execute(
            "SELECT value FROM music_prefs WHERE key = 'user_playlists_v1'"
        ).fetchone()
        assert legacy_row is None
    finally:
        mstore2.close()

    pf_restored = PlaylistFavorites(dst_dir).list()
    assert len(pf_restored) == 1 and pf_restored[0].playlist_id == "887766"

    # Verify music_last_session.json redacted & restored
    last_sess = json.loads((dst_dir / "music_last_session.json").read_text(encoding="utf-8"))
    assert last_sess["active_index"] == 0
    assert len(last_sess["queue"]) == 1
    q0 = last_sess["queue"][0]
    assert q0["title"] == "Blue Horizon" and q0["song_id"] == "9001"
    assert "stream_url" not in q0 and "path" not in q0 and "cookies" not in q0
    assert q0["cover_url"] == "https://music.example.com/c.jpg?size=200"

    # Verify KeywordWatchStore restored
    watches = KeywordWatchStore(base_dir=dst_dir).load()
    assert {w.keyword for w in watches} == {"Linux ISO 2026", "OpenCourseWare"}

    # Clean file handle verification on Windows (zero SQLite lock)
    shutil.rmtree(dst_dir)
    shutil.rmtree(src_dir)


def test_schema_v1_and_v2_backward_compatibility_and_invalid_schema_rejection(tmp_path: Path) -> None:
    # 1. Legacy Schema v1 JSON bundle (no schema field + legacy app name)
    v1_json = tmp_path / "legacy_v1.json"
    v1_payload = {
        "app": LEGACY_APP_NAME,
        "version": "0.60.0",
        "exported_at": 1701000000,
        "files": {
            "settings.json": {"max_tasks": 6, "theme": "midnight"},
            "subscriptions.json": [{"key": "bilibili:99", "url": "https://space.bilibili.com/99"}],
        },
    }
    v1_json.write_text(json.dumps(v1_payload), encoding="utf-8")

    info_v1 = config_backup.inspect_backup_capsule(v1_json)
    assert info_v1["schema"] == 1
    assert info_v1["version"] == "0.60.0"
    assert info_v1["created_at"] == 1701000000
    assert info_v1["sections"] == {"settings.json": 2, "subscriptions.json": 1}

    dst_v1 = tmp_path / "dst_v1"
    assert config_backup.import_migration_capsule(v1_json, dst_v1) == {"settings.json": 2, "subscriptions.json": 1}
    assert json.loads((dst_v1 / "settings.json").read_text(encoding="utf-8"))["theme"] == "midnight"

    # 2. Schema v2 .zip capsule (uses exported_at without created_at, live_prefs underscore alias)
    v2_zip = tmp_path / "capsule_v2.zip"
    v2_bundle = {
        "schema": 2,
        "app": "COZONE",
        "version": "0.99.0",
        "exported_at": 1702000000,
        "redacted": True,
        "files": {
            "settings.json": {"max_tasks": 4, "ui_accent": "emerald"},
            "live_prefs.json": {"region": "tw"},
            "cinema_state.json": {
                "watch_history": [
                    {
                        "item_key": "src:v2_item",
                        "title": "V2 Movie",
                        "poster_url": "",
                        "source_id": "src",
                        "vod_id": "v2_item",
                        "detail_url": "",
                        "route_name": "R1",
                        "episode_index": 0,
                        "episode_name": "Full",
                        "episode_url": "https://cdn.example.com/v2.m3u8",
                        "position_ms": 60_000,
                        "duration_ms": 3_600_000,
                        "updated_at": 1702000000.0,
                    }
                ],
                "watchlist": [],
                "series_prefs": [],
            },
        },
    }
    with zipfile.ZipFile(v2_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps({"app": "COZONE", "schema": 2, "version": "0.99.0", "exported_at": 1702000000}))
        zf.writestr("bundle.json", json.dumps(v2_bundle))

    info_v2 = config_backup.inspect_backup_capsule(v2_zip)
    assert info_v2["schema"] == 2
    assert info_v2["version"] == "0.99.0"
    assert info_v2["created_at"] == 1702000000
    assert info_v2["sections"] == {"settings.json": 2, "live-prefs.json": 1, "cinema_state.json": 1}

    dst_v2 = tmp_path / "dst_v2"
    restored_v2 = config_backup.import_migration_capsule(v2_zip, dst_v2)
    assert restored_v2 == {"settings.json": 2, "live-prefs.json": 1, "cinema_state.json": 1}
    assert (dst_v2 / "live-prefs.json").is_file()

    # 3. Future / malformed schema versions must be rejected cleanly
    for bad_schema in (99, 0, -1, "3", True):
        bad = {**v2_bundle, "schema": bad_schema}
        with pytest.raises(ValueError, match="schema"):
            config_backup.import_config_bundle(bad, tmp_path / "never_written")
    assert not (tmp_path / "never_written").exists()


def test_zero_credential_and_forbidden_artifact_leakage(tmp_path: Path) -> None:
    src_dir = tmp_path / "dirty_src"
    src_dir.mkdir(parents=True)

    # Plant every forbidden secret file & directory alongside valid config
    (src_dir / "settings.json").write_text(
        json.dumps(
            {
                "theme": "dark",
                "proxy": "socks5://u:LEAK_SECRET_01@127.0.0.1:1080",
                "proxy_custom": {"x": "http://u:LEAK_SECRET_02@203.0.113.5:8080"},
                "api_token": "LEAK_SECRET_03",
                "cookies": {"bilibili": "LEAK_SECRET_04"},
            }
        ),
        encoding="utf-8",
    )
    (src_dir / "cookies.txt").write_text("LEAK_SECRET_COOKIE_ROOT", encoding="utf-8")
    (src_dir / "cookies_bilibili.txt").write_text("LEAK_SECRET_COOKIE_BILI", encoding="utf-8")
    (src_dir / "cookies").mkdir()
    (src_dir / "cookies" / "youtube.txt").write_text("LEAK_SECRET_COOKIE_DIR", encoding="utf-8")
    (src_dir / "javdb_credentials.bin").write_bytes(b"LEAK_SECRET_JAVDB_CRED")
    (src_dir / "db-module").mkdir()
    (src_dir / "db-module" / "javdb_credentials.bin").write_bytes(b"LEAK_SECRET_JAVDB_SUB")
    (src_dir / "proxy_secrets.bin").write_bytes(b"LEAK_SECRET_PROXY_BIN")
    (src_dir / "proxy_secrets.json").write_text('{"secret":"LEAK_SECRET_PROXY_JSON"}', encoding="utf-8")
    (src_dir / "db_bookmarks.json").write_text('[{"code":"LEAK_SECRET_BOOKMARK"}]', encoding="utf-8")
    (src_dir / "password_vault.json").write_text('{"entries":["LEAK_SECRET_VAULT"]}', encoding="utf-8")
    (src_dir / "vhub_web").mkdir()
    (src_dir / "vhub_web" / "Cookies").write_bytes(b"LEAK_SECRET_VHUB_WEB_COOKIES")
    (src_dir / "vhub_web" / "History").write_bytes(b"LEAK_SECRET_VHUB_WEB_HISTORY")

    cap_zip = tmp_path / "clean_export.zip"
    config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)

    with zipfile.ZipFile(cap_zip, "r") as zf:
        names = set(zf.namelist())
        assert names == {"manifest.json", "bundle.json"}
        combined = (zf.read("manifest.json") + b"\n" + zf.read("bundle.json")).decode("utf-8")
        assert "LEAK_SECRET_" not in combined
        for forbidden in ("cookies", "javdb_credentials", "proxy_secrets", "db_bookmarks", "vhub_web", "password_vault"):
            assert forbidden not in combined

    # Attempt to import archives containing forbidden entries in ZIP or bundle["files"] -> must reject
    for forbidden_entry in (
        "cookies.txt",
        "cookies/bili.txt",
        "javdb_credentials.bin",
        "proxy_secrets.json",
        "db_bookmarks.json",
        "vhub_web/Cookies",
        "password_vault.json",
    ):
        evil_zip = tmp_path / f"evil_{ forbidden_entry.replace('/', '_') }.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("bundle.json", json.dumps({"app": "COZONE", "schema": 3, "files": {"settings.json": {"max_tasks": 2}}}))
            zf.writestr(forbidden_entry, b"secret")
        with pytest.raises(ValueError):
            config_backup.inspect_backup_capsule(evil_zip)
        with pytest.raises(ValueError):
            config_backup.import_migration_capsule(evil_zip, tmp_path / "evil_dst")

        evil_bundle = {
            "app": "COZONE",
            "schema": 3,
            "files": {
                "settings.json": {"max_tasks": 2},
                forbidden_entry.split("/")[-1]: {"leak": 1},
            },
        }
        with pytest.raises(ValueError):
            config_backup.import_config_bundle(evil_bundle, tmp_path / "evil_dst")

    assert not (tmp_path / "evil_dst").exists()


def test_zipslip_symlink_entry_limit_zipbomb_and_atomic_schema_validation(tmp_path: Path) -> None:
    valid_bundle_bytes = json.dumps(
        {"app": "COZONE", "schema": 3, "files": {"settings.json": {"max_tasks": 4}}}
    ).encode("utf-8")

    # 1. ZipSlip path traversal, absolute paths, drive letters, backslashes & subdirectories
    for unsafe_name in (
        "../outside.json",
        "sub/../../outside.json",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "sub\\bundle.json",
        "./bundle.json",
    ):
        zpath = tmp_path / "zipslip.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("bundle.json", valid_bundle_bytes)
            zi = zipfile.ZipInfo("x.json")
            zi.filename = unsafe_name
            zf.writestr(zi, b"{}")
        with pytest.raises(ValueError):
            config_backup.inspect_backup_capsule(zpath)
        with pytest.raises(ValueError):
            config_backup.import_migration_capsule(zpath, tmp_path / "out_slip")

    # 2. Symlink entry inside ZIP (POSIX S_IFLNK) & Windows Reparse Point
    sym_zip = tmp_path / "symlink.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zf.writestr("bundle.json", valid_bundle_bytes)
        zi = zipfile.ZipInfo("link_target.json")
        zi.create_system = 3
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, b"/etc/passwd")
    with pytest.raises(ValueError, match="符号链接"):
        config_backup.inspect_backup_capsule(sym_zip)

    reparse_zip = tmp_path / "reparse.zip"
    with zipfile.ZipFile(reparse_zip, "w") as zf:
        zf.writestr("bundle.json", valid_bundle_bytes)
        zi = zipfile.ZipInfo("junction.json")
        zi.create_system = 0
        zi.external_attr = 0x400
        zf.writestr(zi, b"{}")
    with pytest.raises(ValueError, match="重解析点"):
        config_backup.inspect_backup_capsule(reparse_zip)

    # 3. Entry count > 64 rejection
    many_zip = tmp_path / "too_many_entries.zip"
    with zipfile.ZipFile(many_zip, "w") as zf:
        zf.writestr("bundle.json", valid_bundle_bytes)
        for idx in range(64):  # 1 + 64 = 65 > 64
            zf.writestr(f"extra_{idx}.json", b"{}")
    with pytest.raises(ValueError, match="64"):
        config_backup.inspect_backup_capsule(many_zip)

    # 4. Uncompressed ZipBomb > 32 MiB (compresses to ~34 KB on disk, expands to 33 MiB)
    bomb_zip = tmp_path / "bomb_33mb.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bundle.json", valid_bundle_bytes)
        zf.writestr("padding.json", b"\x00" * (33 * 1024 * 1024))
    assert bomb_zip.stat().st_size < 256 * 1024
    with pytest.raises(ValueError, match="32 MiB"):
        config_backup.inspect_backup_capsule(bomb_zip)
    with pytest.raises(ValueError, match="32 MiB"):
        config_backup.import_migration_capsule(bomb_zip, tmp_path / "out_bomb")

    # 5. Multi-entry cumulative bomb (2 x 17 MiB = 34 MiB > 32 MiB) & tampered-header bomb
    multi_bomb_zip = tmp_path / "multi_bomb_34mb.zip"
    with zipfile.ZipFile(multi_bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bundle.json", valid_bundle_bytes)
        zf.writestr("part1.json", b"\x00" * (17 * 1024 * 1024))
        zf.writestr("part2.json", b"\x00" * (17 * 1024 * 1024))
    with pytest.raises(ValueError, match="32 MiB"):
        config_backup.inspect_backup_capsule(multi_bomb_zip)

    spoof_zip = tmp_path / "spoof_bomb.zip"
    raw_bomb = bytearray(bomb_zip.read_bytes())
    declared_33mb = struct.pack("<I", 33 * 1024 * 1024)
    fake_tiny = struct.pack("<I", 16)
    assert declared_33mb in raw_bomb
    spoof_zip.write_bytes(bytes(raw_bomb).replace(declared_33mb, fake_tiny))
    with pytest.raises(ValueError):
        config_backup.inspect_backup_capsule(spoof_zip)

    # 6. Pre-overwrite JSON schema validation atomicity (later invalid section prevents earlier section write)
    atomic_dst = tmp_path / "atomic_dst"
    atomic_dst.mkdir()
    (atomic_dst / "settings.json").write_text(json.dumps({"max_tasks": 3}), encoding="utf-8")

    partial_bad_bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "settings.json": {"max_tasks": 16},
            "cinema_state.json": {"watch_history": "NOT_A_LIST"},
        },
    }
    with pytest.raises(ValueError, match="watch_history"):
        config_backup.import_config_bundle(partial_bad_bundle, atomic_dst)
    assert json.loads((atomic_dst / "settings.json").read_text(encoding="utf-8")) == {"max_tasks": 3}

    # Forbidden SSRF / compliance URL in vhub_modules.json also fails schema validation before writing
    ssrf_vhub_bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "settings.json": {"max_tasks": 16},
            "vhub_modules.json": {"av91": {"enabled": True, "entry_url": "https://instagram.com/forbidden"}},
        },
    }
    with pytest.raises(ValueError):
        config_backup.import_config_bundle(ssrf_vhub_bundle, atomic_dst)
    assert json.loads((atomic_dst / "settings.json").read_text(encoding="utf-8")) == {"max_tasks": 3}


def test_control_center_export_and_import_capsule_live_reload_and_locks(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prev_theme = (
        studio_theme.preference or studio_theme.name,
        studio_theme.accent_key,
        studio_theme.density,
        studio_theme.scale_pct,
        studio_theme.reduced_motion,
        studio_theme.motion_feel,
    )
    src_profile = tmp_path / "cc_src_profile"
    dst_profile = tmp_path / "cc_dst_profile"
    raw_audio = tmp_path / "cc_raw_audio"
    _seed_full_source_profile(src_profile, raw_audio)

    monkeypatch.setattr(settings_mod, "app_dir", lambda: src_profile)
    monkeypatch.setattr(vhub_registry, "sources_path", lambda: dst_profile / "vhub_sources.json")

    host = StudioHost(Settings(out_dir=str(tmp_path / "downloads"), theme="dark", max_tasks=2, auto_update_kernel=False))
    host.set_paused(True)
    toasts: list[str] = []
    host.toast_requested.connect(toasts.append)
    saved_signals: list[bool] = []
    page = ControlCenterPage(host)
    page.settings_saved.connect(lambda: saved_signals.append(True))

    try:
        # 1. Direct export_config_capsule(target_path) (used by GlobalCommandPalette & tests)
        capsule_path = tmp_path / "exported_from_cc.zip"
        out = page.export_config_capsule(capsule_path)
        assert out == capsule_path and capsule_path.is_file()
        assert any("已导出脱敏配置包" in t for t in toasts)

        # 2. Switch active app_dir to clean dst_profile and verify live reload on import_config_capsule
        dst_profile.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(settings_mod, "app_dir", lambda: dst_profile)
        studio_theme.apply("dark", accent="cobalt", density="comfortable", scale=100, reduced_motion=False, motion_feel="fluid")
        assert studio_theme.name == "obsidian"
        toasts.clear()
        saved_signals.clear()

        restored = page.import_config_capsule(capsule_path)
        assert "settings.json" in restored
        assert "cinema_state.json" in restored
        assert "music_library_state.json" in restored
        assert "vhub_modules.json" in restored
        assert "keyword_watches.json" in restored

        # Live reload checks: Settings object updated in-place (preserving out_dir) + theme applied + UI widgets synced
        assert host.s.out_dir == str(tmp_path / "downloads")
        assert host.s.theme == "paper"
        assert host.s.ui_accent == "amber"
        assert host.s.ui_density == "compact"
        assert host.s.ui_scale == 110
        assert host.s.motion_mode == "reduced"
        assert host.s.max_tasks == 8
        assert studio_theme.name == "alabaster"
        assert studio_theme.accent_key == "amber"
        assert page.max_tasks_spin.value() == 8
        assert page.theme_combo.currentData() == "light"
        assert page._dirty is False
        assert len(saved_signals) == 1
        assert any("已恢复" in t and "常规设置" in t and "设置与主题已生效" in t for t in toasts)

        # 3. Interactive QFileDialog fallback (target_path=None / source_path=None) + invalid file toast
        dlg_zip = tmp_path / "dialog_export.zip"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(dlg_zip), "ZIP (*.zip)"))
        assert page.export_config_capsule(None) == dlg_zip and dlg_zip.is_file()

        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_a, **_k: (str(dlg_zip), "ZIP (*.zip)"))
        assert "settings.json" in page.import_config_capsule(None)

        bad_file = tmp_path / "corrupt.zip"
        bad_file.write_bytes(b"not-a-valid-zip")
        toasts.clear()
        assert page.import_config_capsule(bad_file) == {}
        assert any("恢复失败" in t for t in toasts)

        # 4. Control Center search keyword & shutdown() theme-disconnect locks preserved
        page._on_search("配置备份")
        cards = [c for sec_page in page._section_pages.values() for c in sec_page.findChildren(StudioCard)]
        assert any(bool(c.property("search_hit")) for c in cards)
        page._on_search("")
        assert not any(bool(c.property("search_hit")) for c in cards)

        page.shutdown()
        assert page._shut is True and page._theme_unbind is None
        studio_theme.apply("dark", accent="cobalt")
        assert page.theme_combo.currentData() == "light"  # disconnected cleanly after shutdown
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        qapp.processEvents()
        qt_helpers.flush_deferred_deletes()
        studio_theme.apply(
            prev_theme[0],
            accent=prev_theme[1],
            density=prev_theme[2],
            scale=prev_theme[3],
            reduced_motion=prev_theme[4],
            motion_feel=prev_theme[5],
        )


def test_windows_ntfs_junction_and_reparse_point_rejection_across_export_and_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    clean_src = tmp_path / "clean_src"
    clean_src.mkdir()
    (clean_src / "settings.json").write_text(json.dumps({"max_tasks": 5, "theme": "dark"}), encoding="utf-8")

    clean_cap = tmp_path / "clean_cap.zip"
    config_backup.export_migration_capsule(clean_cap, base_dir=clean_src)
    assert clean_cap.is_file()

    # 1. Real unprivileged Windows NTFS directory junction (_winapi.CreateJunction) across root, src, dest & subdirs
    if os.name == "nt":
        import _winapi

        outside_dir = tmp_path / "outside_target"
        outside_dir.mkdir()
        (outside_dir / "settings.json").write_text(json.dumps({"max_tasks": 99}), encoding="utf-8")
        outside_cap = outside_dir / "outside_cap.zip"
        shutil.copyfile(clean_cap, outside_cap)

        junc = tmp_path / "ntfs_junction"
        _winapi.CreateJunction(str(outside_dir), str(junc))
        try:
            assert junc.is_symlink() is False
            assert junc.is_junction() is True
            assert bool(os.lstat(junc).st_file_attributes & 0x400) is True

            # Export must reject junction base_dir, nested subdir under junction, and junction dest/parent
            with pytest.raises(ValueError, match="联接|重解析点|链接"):
                config_backup.export_config_bundle(junc)
            with pytest.raises(ValueError, match="联接|重解析点|链接"):
                config_backup.export_config_bundle(junc / "sub")
            with pytest.raises(ValueError, match="联接|重解析点|链接"):
                config_backup.export_migration_capsule(junc / "leaked.zip", base_dir=clean_src)
            with pytest.raises(ValueError, match="联接|重解析点|链接"):
                config_backup.export_migration_capsule(junc / "nested" / "leaked.zip", base_dir=clean_src)
            assert not (outside_dir / "leaked.zip").exists()
            assert not (outside_dir / "nested").exists()

            # Inspect & import must reject junction src AND junction target base_dir / nested subdir
            with pytest.raises(ValueError, match="联接|重解析点|链接"):
                config_backup.inspect_backup_capsule(junc / "outside_cap.zip")
            with pytest.raises(ValueError, match="联接|重解析点|链接"):
                config_backup.import_migration_capsule(junc / "outside_cap.zip", tmp_path / "safe_dst")
            with pytest.raises(ValueError, match="联接|重解析点|链接"):
                config_backup.import_migration_capsule(clean_cap, junc)
            with pytest.raises(ValueError, match="联接|重解析点|链接"):
                config_backup.import_migration_capsule(clean_cap, junc / "sub")

            # Outside directory remained untouched (max_tasks still 99)
            assert json.loads((outside_dir / "settings.json").read_text(encoding="utf-8")) == {"max_tasks": 99}
        finally:
            os.rmdir(junc)

    # 2. Cross-platform FILE_ATTRIBUTE_REPARSE_POINT (0x400) check on file & DB target paths
    sim_dst = tmp_path / "sim_reparse_dst"
    sim_dst.mkdir()
    flagged_target = os.path.abspath(os.fspath(sim_dst / "settings.json"))
    orig_lstat = os.lstat

    def _fake_lstat(p, *args, **kwargs):
        if os.path.abspath(os.fspath(p)) == flagged_target:
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_file_attributes=0x400, st_reparse_tag=0)
        return orig_lstat(p, *args, **kwargs)

    monkeypatch.setattr(config_backup.os, "lstat", _fake_lstat)
    assert config_backup._read_json(sim_dst / "settings.json") is None
    with pytest.raises(ValueError, match="重解析点"):
        config_backup.import_migration_capsule(clean_cap, sim_dst)
    assert not (sim_dst / "settings.json").exists()

