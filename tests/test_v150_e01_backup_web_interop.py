"""COZONE v1.5.0 E01: Desktop Backup Gap Fixes & Bidirectional COZONE-Web Schema v3 Capsule Interop tests.

100% offline: all filesystem/SQLite state is isolated under ``tmp_path``.
Covers:
1. Desktop LiveHealthStore.favorites() merge on export & atomic restore back into LiveHealthStore + live-prefs.json.
2. Desktop user_playlists JOIN user_playlist_tracks (ORDER BY position ASC) complete export & restore + multi-hop idempotency.
3. Native COZONE-Web Schema v3 .json and .zip capsule inspection & lossless restore across Cinema, Live, Music, and Ebook.
4. Timestamp normalization (ms >= 1e11 -> s, ISO-8601), /api/proxy/image?u= unwrapping, tx <-> qq provider normalization,
   ebook note-split (annotations vs bookmarks, 'amber' -> 'sand'), and bidirectional forbidden-secret/proto-pollution guards.
"""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import secrets
import sqlite3
import zipfile

import pytest

from cozone.core import config_backup
from cozone.core.cinema_store import CinemaStore
from cozone.core.ebook_store import EbookStore
from cozone.core.global_resume_hub import GlobalResumeHub
from cozone.core.legacy_names import LEGACY_APP_NAME
from cozone.core.live_health import LiveHealthStatus, LiveHealthStore
from cozone.core.music_library_store import MusicLibraryStore
from tools import privacy_gate

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_full_web_v3_capsule() -> dict:
    """Build a realistic COZONE-Web Schema v3 capsule matching cozone-web store.js exportCapsuleV3()."""
    return {
        "schema_version": 3,
        "app": "COZONE-Web",
        "exported_at": "2026-04-15T08:30:00.000Z",
        "cinema_state": {
            "watch_history": [
                {
                    "id": "src_a:vod_101",
                    "source": "src_a",
                    "vod_id": "vod_101",
                    "title": "三体",
                    "poster": "/api/proxy/image?u=https%3A%2F%2Fimg.example.com%2Fposters%2Fthreebody.jpg%3Fw%3D400%26token%3Ddrop",
                    "episode_title": "第05集",
                    "episode_url": "https://cdn.example.com/hls/tb_ep05.m3u8?sig=dropme",
                    "episode_index": 4,
                    "pos_sec": 123.45,
                    "duration_sec": 2700.5,
                    "completed": False,
                    "updated_at": 1713169800000,
                },
                {
                    "id": "src_b:vod_202",
                    "source": "src_b",
                    "vod_id": "vod_202",
                    "title": "流浪地球2",
                    "poster": "https://cozone.pages.dev/api/proxy/image?u=https%3A%2F%2Fcdn.example.net%2Fwandering.webp",
                    "episode_title": "HD国语",
                    "episode_index": 0,
                    "pos_sec": 3600,
                    "duration_sec": 10380,
                    "updated_at": 1713169200.0,
                },
                {
                    "id": "welfare:secret_99",
                    "source": "welfare",
                    "vod_id": "secret_99",
                    "title": "Must Be Filtered",
                    "pos_sec": 10,
                    "duration_sec": 100,
                    "updated_at": 1713169999000,
                },
            ],
            "watchlist": [
                {
                    "id": "src_a:vod_101",
                    "source": "src_a",
                    "vod_id": "vod_101",
                    "title": "三体",
                    "poster": "/api/proxy/image?u=https%3A%2F%2Fimg.example.com%2Fposters%2Fthreebody.jpg",
                    "year": "2023",
                    "rating": "8.7",
                    "remarks": "全30集",
                    "genre": "科幻",
                    "added_at": 1713169000000,
                },
                {
                    "id": "src_c:vod_303",
                    "source": "src_c",
                    "vod_id": "vod_303",
                    "title": "繁花",
                    "poster": "https://img.example.com/blossoms.jpg",
                    "year": "2024",
                    "remarks": "更新至24集",
                    "genre": "剧情",
                    "added_at": 1713168000000,
                },
            ],
        },
        "cinema_skip_markers": {
            "src_a:vod_101": {
                "introSec": 90,
                "outroSec": 125,
                "updated_at": 1713169900000,
            },
            "src_c:vod_303": {
                "intro_sec": 45,
                "outro_sec": 60,
                "updated_at": 1713169950000,
            },
        },
        "live_prefs": {
            "favorites": ["cctv1", "nhk_world", "cctv1"],
            "recent_channels": [
                {
                    "key": "cctv1",
                    "name": "CCTV-1 综合",
                    "region": "cn",
                    "group": "央视",
                    "logo": "/api/proxy/image?u=https%3A%2F%2Fimg.example.com%2Fcctv1.png",
                    "ts": 1713169500000,
                },
                {
                    "key": "nhk_world",
                    "name": "NHK World",
                    "region": "jp",
                    "group": "国际新闻",
                    "logo": "https://img.example.com/nhk.png",
                    "ts": 1713169400000,
                },
            ],
            "last_channel_key": "cctv1",
        },
        "live_custom_sources": [
            {
                "id": "web_custom_iptv_1",
                "name": "自建精选频道",
                "channels": [
                    {
                        "key": "web_custom_iptv_1:news4k",
                        "name": "国际新闻 4K",
                        "category": "新闻",
                        "region": "custom",
                        "url": "https://live.example.com/news4k.m3u8?fmt=hls&sig=drop",
                        "logo": "/api/proxy/image?u=https%3A%2F%2Fimg.example.com%2Fnews4k.png",
                        "backup_urls": [
                            "https://backup.example.com/news4k.m3u8",
                            "file:///etc/passwd",
                        ],
                    },
                    {
                        "key": "web_custom_iptv_1:docu",
                        "name": "纪录片频道",
                        "category": "纪录",
                        "region": "custom",
                        "url": "https://live.example.com/docu.m3u8",
                        "logo": "",
                        "backup_urls": [],
                    },
                ],
                "updated_at": 1713169300000,
            },
            {
                "id": "web_m3u_sub_2",
                "name": "Public M3U",
                "url": "https://iptv.example.org/public.m3u?fmt=m3u8",
                "updated_at": 1713169250000,
            },
        ],
        "music_library_state": {
            "favorites": [
                {
                    "id": "qq:001ABC",
                    "source": "qq",
                    "rid": "001ABC",
                    "title": "晴天",
                    "artist": "周杰伦",
                    "album": "叶惠美",
                    "cover": "/api/proxy/image?u=https%3A%2F%2Fy.gtimg.cn%2Fcover_qingtian.jpg",
                    "duration": 269,
                    "quality": "lossless",
                    "added_at": 1713169100000,
                },
                {
                    "id": "wy:186016",
                    "source": "wy",
                    "rid": "186016",
                    "title": "夜曲",
                    "artist": "周杰伦",
                    "album": "十一月的萧邦",
                    "cover": "https://p1.music.example.com/yequ.jpg",
                    "duration": 226,
                    "added_at": 1713169050000,
                },
                {
                    "track_id": "tx:009WRAP",
                    "favorited_at": 1713169000000,
                    "payload": {
                        "track_id": "tx:009WRAP",
                        "source": "tx",
                        "rid": "009WRAP",
                        "title": "稻香",
                        "artist": "周杰伦",
                        "album": "魔杰座",
                        "cover_url": "https://y.gtimg.cn/daoxiang.jpg",
                        "duration_sec": 223.0,
                    },
                },
            ],
            "last_queue": {
                "tracks": [
                    {
                        "id": "qq:001ABC",
                        "source": "qq",
                        "rid": "001ABC",
                        "title": "晴天",
                        "artist": "周杰伦",
                        "album": "叶惠美",
                        "cover": "/api/proxy/image?u=https%3A%2F%2Fy.gtimg.cn%2Fcover_qingtian.jpg",
                        "duration": 269,
                    },
                    {
                        "id": "wy:186016",
                        "source": "wy",
                        "rid": "186016",
                        "title": "夜曲",
                        "artist": "周杰伦",
                        "album": "十一月的萧邦",
                        "cover": "https://p1.music.example.com/yequ.jpg",
                        "duration": 226,
                    },
                ],
                "currentIndex": 1,
                "currentId": "wy:186016",
                "currentRid": "186016",
                "quality": "hires",
                "mode": "shuffle",
                "positionSec": 74.5,
                "updated_at": 1713169600000,
            },
        },
        "music_playlists": [
            {
                "id": "web_pl_focus",
                "name": "专注编程歌单",
                "created_at": 1713160000000,
                "updated_at": 1713169700000,
                "tracks": [
                    {
                        "id": "qq:001ABC",
                        "source": "qq",
                        "rid": "001ABC",
                        "title": "晴天",
                        "artist": "周杰伦",
                        "album": "叶惠美",
                        "cover": "/api/proxy/image?u=https%3A%2F%2Fy.gtimg.cn%2Fcover_qingtian.jpg",
                        "duration": 269,
                        "added_at": 1713165000000,
                    },
                    {
                        "id": "wy:186016",
                        "source": "wy",
                        "rid": "186016",
                        "title": "夜曲",
                        "artist": "周杰伦",
                        "album": "十一月的萧邦",
                        "duration": 226,
                        "added_at": 1713166000000,
                    },
                ],
            }
        ],
        "ebook_bookshelf": [
            {
                "book_id": "bk_web_dune",
                "title": "沙丘",
                "author": "弗兰克·赫伯特",
                "cover_url": "/api/proxy/image?u=https%3A%2F%2Fbooks.example.com%2Fdune.jpg",
                "source_id": "legado_scifi",
                "source_name": "科幻书库",
                "book_url": "https://books.example.com/dune?sid=dropme&id=1",
                "kind": "online",
                "item_id": "rmt_dune",
                "format": "epub",
                "category": "kehuan",
                "description": "厄拉科斯星球的史诗传奇",
                "total_chapters": 24,
                "added_at": 1713100000000,
                "updated_at": 1713168500000,
            },
            {
                "book_id": "bk_web_local_notes",
                "title": "本地笔记集",
                "author": "自著",
                "cover_url": "",
                "source_id": "local",
                "book_url": "",
                "kind": "local",
                "item_id": "",
                "format": "txt",
                "is_local": True,
                "total_chapters": 10,
                "added_at": 1713110000000,
                "updated_at": 1713160000000,
            },
        ],
        "ebook_progress": {
            "bk_web_dune": {
                "book_id": "bk_web_dune",
                "title": "沙丘",
                "author": "弗兰克·赫伯特",
                "cover_url": "/api/proxy/image?u=https%3A%2F%2Fbooks.example.com%2Fdune.jpg",
                "source_id": "legado_scifi",
                "book_url": "https://books.example.com/dune?id=1",
                "kind": "online",
                "item_id": "rmt_dune",
                "chapter_index": 5,
                "chapter_title": "第六章 沙漠行军",
                "total_chapters": 24,
                "scroll_ratio": 0.5,
                "updated_at": 1713169750000,
            },
            "bk_progress_only": {
                "book_id": "bk_progress_only",
                "title": "基地",
                "author": "阿西莫夫",
                "cover_url": "https://books.example.com/foundation.jpg",
                "source_id": "legado_scifi",
                "book_url": "https://books.example.com/foundation",
                "kind": "online",
                "item_id": "rmt_fnd",
                "chapter_index": 2,
                "chapter_title": "第三章 百科全书学者",
                "total_chapters": 10,
                "scroll_ratio": 0.2,
                "updated_at": 1713169700000,
            },
        },
        "ebook_bookmarks": {
            "bk_web_dune": [
                {
                    "id": "bm_plain_1",
                    "chapter_index": 5,
                    "chapter_title": "第六章 沙漠行军",
                    "quote": "恐惧是思维的杀手。",
                    "note": "",
                    "color_key": "amber",
                    "created_at": 1713169710000,
                },
                {
                    "id": "ann_note_amber",
                    "chapter_index": 5,
                    "chapter_title": "第六章 沙漠行军",
                    "quote": "香料必须流通。",
                    "note": "全书核心隐喻",
                    "color_key": "amber",
                    "created_at": 1713169720000,
                },
                {
                    "id": "ann_note_sage",
                    "chapter_index": 6,
                    "chapter_title": "第七章 弗雷曼人",
                    "quote": "水属于部落。",
                    "note": "生态世界观伏笔",
                    "color_key": "sage",
                    "created_at": 1713169730000,
                },
            ]
        },
        "ebook_prefs": {
            "paperTheme": "parchment",
            "fontSize": 20,
            "lineHeight": 1.9,
            "maxWidth": 800,
            "fontFamily": "kaiti",
            "readerMode": "curl",
            "pageSpread": "single",
        },
    }


# ====================================================================== 1. Desktop Gap Fix: LiveHealthStore Favorites


def test_desktop_live_health_favorites_merge_export_and_restore_roundtrip(tmp_path: Path) -> None:
    src_dir = tmp_path / "live_src"
    dst_dir = tmp_path / "live_dst"
    src_dir.mkdir(parents=True)

    # Seed live-prefs.json with partial favorites + live-health.json with additional favorites & health probes
    (src_dir / "live-prefs.json").write_text(
        json.dumps({"region": "cn", "favorites": ["cctv1", "shared_ch", "cctv1"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    hsrc = LiveHealthStore(src_dir / "live-health.json", flush_delay_sec=0.0)
    try:
        hsrc.toggle_favorite("shared_ch")
        hsrc.toggle_favorite("nhk_world")
        hsrc.toggle_favorite("hbo_hd")
        hsrc.record_probe("cctv1", status=LiveHealthStatus.VERIFIED, latency_ms=120, tested_at=1700000000.0)
    finally:
        hsrc.close()

    cap_zip = tmp_path / "live_favs_capsule.zip"
    bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
    exported_favs = bundle["files"]["live-prefs.json"]["favorites"]
    assert exported_favs == ["cctv1", "shared_ch", "hbo_hd", "nhk_world"]

    # Restore into clean destination -> BOTH live-prefs.json AND LiveHealthStore have all 4 favorites
    info = config_backup.inspect_backup_capsule(cap_zip)
    restored = config_backup.restore_backup(cap_zip, base_dir=dst_dir)
    assert restored == info["sections"]

    dst_prefs = json.loads((dst_dir / "live-prefs.json").read_text(encoding="utf-8"))
    assert dst_prefs["region"] == "cn"
    assert dst_prefs["favorites"] == ["cctv1", "shared_ch", "hbo_hd", "nhk_world"]

    hdst = LiveHealthStore(dst_dir / "live-health.json", flush_delay_sec=0.0)
    try:
        assert hdst.favorites() == {"cctv1", "shared_ch", "hbo_hd", "nhk_world"}
    finally:
        hdst.close()

    # Restore into destination that ALREADY has health probe records + existing favorite -> preserves probes & merges favs
    dst_existing = tmp_path / "live_dst_existing"
    dst_existing.mkdir()
    hexist = LiveHealthStore(dst_existing / "live-health.json", flush_delay_sec=0.0)
    try:
        hexist.toggle_favorite("local_fav_keep")
        hexist.record_probe("probe_keep", status=LiveHealthStatus.VERIFIED, latency_ms=88, tested_at=1700000500.0)
    finally:
        hexist.close()

    config_backup.restore_backup(cap_zip, base_dir=dst_existing)
    hcheck = LiveHealthStore(dst_existing / "live-health.json", flush_delay_sec=0.0)
    try:
        assert hcheck.favorites() == {"local_fav_keep", "cctv1", "shared_ch", "hbo_hd", "nhk_world"}
        rec = hcheck.get("probe_keep")
        assert rec.status == LiveHealthStatus.VERIFIED
        assert rec.latency_ms == 88
    finally:
        hcheck.close()


def test_desktop_live_health_favorites_only_without_live_prefs_file_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_dir = tmp_path / "health_only_src"
    dst_dir = tmp_path / "health_only_dst"
    src_dir.mkdir()

    # No live-prefs.json on source; favorites live exclusively inside LiveHealthStore
    hsrc = LiveHealthStore(src_dir / "live-health.json", flush_delay_sec=0.0)
    try:
        hsrc.toggle_favorite("only_in_health_b")
        hsrc.toggle_favorite("only_in_health_a")
    finally:
        hsrc.close()
    assert not (src_dir / "live-prefs.json").exists()

    cap_zip = tmp_path / "health_only.zip"
    bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
    assert bundle["files"]["live-prefs.json"] == {"favorites": ["only_in_health_a", "only_in_health_b"]}

    config_backup.restore_backup(cap_zip, base_dir=dst_dir)
    hdst = LiveHealthStore(dst_dir / "live-health.json", flush_delay_sec=0.0)
    try:
        assert hdst.favorites() == {"only_in_health_a", "only_in_health_b"}
    finally:
        hdst.close()

    # Rollback safety: simulated ENOSPC after live-health.json swap rolls back live-health.json cleanly
    rb_dst = tmp_path / "live_rb_dst"
    rb_dst.mkdir()
    hrb = LiveHealthStore(rb_dst / "live-health.json", flush_delay_sec=0.0)
    try:
        hrb.toggle_favorite("orig_fav")
    finally:
        hrb.close()
    orig_health_bytes = (rb_dst / "live-health.json").read_bytes()

    (src_dir / "settings.json").write_text(json.dumps({"theme": "paper"}), encoding="utf-8")
    cap_rb = tmp_path / "live_rb.zip"
    config_backup.export_migration_capsule(cap_rb, base_dir=src_dir, include_sensitive=False)

    orig_replace = os.replace

    def _fail_on_live_health(src, dst):
        if Path(dst) == rb_dst / "live-health.json" and "_rollback" not in Path(src).parts:
            raise OSError(errno.ENOSPC, "No space left", str(dst))
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_on_live_health)
    with pytest.raises(OSError) as exc_info:
        config_backup.restore_backup(cap_rb, base_dir=rb_dst)
    assert exc_info.value.errno == errno.ENOSPC
    monkeypatch.setattr(os, "replace", orig_replace)

    assert (rb_dst / "live-health.json").read_bytes() == orig_health_bytes
    assert not (rb_dst / "settings.json").exists()


# ====================================================================== 2. Desktop Gap Fix: Music Playlists & Tracks


def test_desktop_music_user_playlists_and_tracks_join_order_roundtrip_and_multihop(tmp_path: Path) -> None:
    src_dir = tmp_path / "music_src"
    dst_dir = tmp_path / "music_dst"
    hop2_dir = tmp_path / "music_hop2"
    src_dir.mkdir()

    mstore = MusicLibraryStore(src_dir / "music_library.db")
    try:
        pl_main = mstore.create_playlist("Morning Lo-Fi")
        pl_empty = mstore.create_playlist("Empty Queue")
        pid_main = pl_main["id"]
        pid_empty = pl_empty["id"]

        # Add tracks in specific non-alphabetical order, delete middle track, then add another so positions have a gap
        mstore.add_track_to_playlist(
            pid_main,
            {
                "track_id": "wy:z_first",
                "source": "wy",
                "title": "First Track",
                "artist": "Alpha",
                "album": "Dawn",
                "duration_sec": 210.5,
                "cover_url": "https://music.example.com/c1.jpg?token=DROP_TOK&w=300",
                "stream_url": "https://cdn.example.com/signed1.flac?auth=DROP_AUTH",
                "path": r"C:\Users\private_user\Music\first.flac",
            },
        )
        mstore.add_track_to_playlist(
            pid_main,
            {"track_id": "wy:temp_remove", "source": "wy", "title": "Removed", "artist": "X"},
        )
        mstore.add_track_to_playlist(
            pid_main,
            {
                "track_id": "tx:a_second",
                "source": "tx",
                "title": "Second Track",
                "artist": "Beta",
                "album": "Noon",
                "duration_sec": 185.0,
            },
        )
        mstore.remove_track_from_playlist(pid_main, "wy:temp_remove")
        mstore.add_track_to_playlist(
            pid_main,
            {
                "track_id": "wy:m_third",
                "source": "wy",
                "title": "Third Track",
                "artist": "Gamma",
                "album": "Dusk",
                "duration_sec": 240.0,
            },
        )
    finally:
        mstore.close()

    cap1 = tmp_path / "music_pl_1.zip"
    bundle1 = config_backup.export_migration_capsule(cap1, base_dir=src_dir, include_sensitive=False)
    exported_pls = bundle1["files"]["music_library_state.json"]["playlists"]
    by_id = {p["id"]: p for p in exported_pls}
    assert set(by_id.keys()) == {pid_main, pid_empty}
    assert [t["track_id"] for t in by_id[pid_main]["tracks"]] == ["wy:z_first", "tx:a_second", "wy:m_third"]
    assert by_id[pid_empty]["tracks"] == []

    serialized = json.dumps(bundle1, ensure_ascii=False)
    for leaked in ("DROP_TOK", "DROP_AUTH", "private_user", "first.flac", "signed1.flac"):
        assert leaked not in serialized

    info1 = config_backup.inspect_backup_capsule(cap1)
    restored1 = config_backup.restore_backup(cap1, base_dir=dst_dir)
    assert restored1 == info1["sections"]

    # Verify BOTH SQLite tables (user_playlists + user_playlist_tracks) via MusicLibraryStore AND raw SQL
    mstore2 = MusicLibraryStore(dst_dir / "music_library.db")
    try:
        pls2 = {p["id"]: p for p in mstore2.list_playlists()}
        assert set(pls2.keys()) == {pid_main, pid_empty}
        assert pls2[pid_main]["name"] == "Morning Lo-Fi"
        assert pls2[pid_main]["track_count"] == 3
        assert pls2[pid_empty]["name"] == "Empty Queue"
        assert pls2[pid_empty]["track_count"] == 0

        tracks2 = mstore2.get_playlist_tracks(pid_main)
        assert [t["track_id"] for t in tracks2] == ["wy:z_first", "tx:a_second", "wy:m_third"]
        assert tracks2[0]["title"] == "First Track"
        assert tracks2[0]["cover_url"] == "https://music.example.com/c1.jpg?w=300"
        assert "path" not in tracks2[0] and "stream_url" not in tracks2[0]
    finally:
        mstore2.close()

    conn = sqlite3.connect(str(dst_dir / "music_library.db"))
    try:
        pos_rows = conn.execute(
            "SELECT position, track_id FROM user_playlist_tracks WHERE playlist_id = ? ORDER BY position ASC",
            (pid_main,),
        ).fetchall()
        assert pos_rows == [(0, "wy:z_first"), (1, "tx:a_second"), (2, "wy:m_third")]
    finally:
        conn.close()

    # Second hop export -> restore must NOT duplicate playlists (user_playlists vs music_prefs dedup)
    cap2 = tmp_path / "music_pl_2.zip"
    bundle2 = config_backup.export_migration_capsule(cap2, base_dir=dst_dir, include_sensitive=False)
    assert len(bundle2["files"]["music_library_state.json"]["playlists"]) == 2
    config_backup.restore_backup(cap2, base_dir=hop2_dir)

    mstore3 = MusicLibraryStore(hop2_dir / "music_library.db")
    try:
        assert len(mstore3.list_playlists()) == 2
        assert [t["track_id"] for t in mstore3.get_playlist_tracks(pid_main)] == [
            "wy:z_first",
            "tx:a_second",
            "wy:m_third",
        ]
    finally:
        mstore3.close()


# ====================================================================== 3. Native COZONE-Web Schema v3 Interop


def test_cozone_web_schema_v3_json_capsule_full_inspect_and_restore(tmp_path: Path) -> None:
    web_capsule = _make_full_web_v3_capsule()
    cap_json = tmp_path / "cozone-web-v3.json"
    cap_json.write_text(json.dumps(web_capsule, ensure_ascii=False, indent=2), encoding="utf-8")

    # 1. Inspect without writing to disk
    info = config_backup.inspect_backup_capsule(cap_json)
    assert info["app"] == "COZONE-Web"
    assert info["schema"] == 3
    # 2026-04-15T08:30:00.000Z == 1776241800 UTC
    assert info["created_at"] == 1776241800
    assert info["exported_at"] == 1776241800
    sec = info["sections"]
    assert sec["cinema_state.json"] == 6  # 2 watch_history (welfare dropped) + 2 watchlist + 2 series_prefs
    assert sec["live-prefs.json"] == 4  # favorites, recent_channels, recent_channel_ids, last_channel_key
    assert sec["live-custom-sources.json"] == 2
    assert sec["music_library_state.json"] == 4  # 3 favorites + 1 custom playlist
    assert sec["music_last_session.json"] == 2  # 2 queue tracks
    # 3 books (2 shelf + 1 progress-only) + 2 progress + 1 bookmark + 2 annotations = 8
    assert sec["ebook_library_state.json"] == 8
    assert info["total_items"] == sum(sec.values())

    # 2. Restore into clean Desktop profile
    dst_dir = tmp_path / "desktop_restored"
    restored = config_backup.restore_backup(cap_json, base_dir=dst_dir)
    assert restored == sec

    # --- Verify Cinema SQLite tables & fields ---
    cstore = CinemaStore(base_dir=dst_dir)
    try:
        hist = {h.item_key: h for h in cstore.list_history()}
        assert set(hist.keys()) == {"src_a:vod_101", "src_b:vod_202"}
        assert "welfare:secret_99" not in hist

        h1 = hist["src_a:vod_101"]
        assert h1.title == "三体"
        assert h1.source_id == "src_a"
        assert h1.vod_id == "vod_101"
        assert h1.poster_url == "https://img.example.com/posters/threebody.jpg?w=400"
        assert h1.episode_name == "第05集"
        assert h1.episode_index == 4
        assert h1.episode_url == "https://cdn.example.com/hls/tb_ep05.m3u8"
        assert h1.position_ms == 123_450
        assert h1.duration_ms == 2_700_500
        assert h1.updated_at == pytest.approx(1713169800.0)

        h2 = hist["src_b:vod_202"]
        assert h2.poster_url == "https://cdn.example.net/wandering.webp"
        assert h2.position_ms == 3_600_000
        assert h2.duration_ms == 10_380_000
        assert h2.updated_at == pytest.approx(1713169200.0)

        wl = {w.item_key: w for w in cstore.list_watchlist()}
        assert set(wl.keys()) == {"src_a:vod_101", "src_c:vod_303"}
        w1 = wl["src_a:vod_101"]
        assert w1.source_id == "src_a"
        assert w1.poster_url == "https://img.example.com/posters/threebody.jpg"
        assert w1.category == "科幻"
        assert w1.year == "2023"
        assert w1.last_remarks == "全30集"
        assert w1.latest_remarks == "全30集"
        assert w1.added_at == pytest.approx(1713169000.0)
    finally:
        cstore.close()

    cconn = sqlite3.connect(str(dst_dir / "cinema_state.db"))
    cconn.row_factory = sqlite3.Row
    try:
        sp_rows = {
            str(r["item_key"]): dict(r)
            for r in cconn.execute("SELECT * FROM series_prefs").fetchall()
        }
        assert set(sp_rows.keys()) == {"src_a:vod_101", "src_c:vod_303"}
        assert sp_rows["src_a:vod_101"]["skip_intro_sec"] == 90
        assert sp_rows["src_a:vod_101"]["skip_outro_sec"] == 125
        assert sp_rows["src_a:vod_101"]["updated_at"] == pytest.approx(1713169900.0)
        assert sp_rows["src_c:vod_303"]["skip_intro_sec"] == 45
        assert sp_rows["src_c:vod_303"]["skip_outro_sec"] == 60
        assert sp_rows["src_c:vod_303"]["updated_at"] == pytest.approx(1713169950.0)
    finally:
        cconn.close()

    # --- Verify Live prefs, LiveHealthStore favorites & inline-channel custom sources ---
    live_prefs = json.loads((dst_dir / "live-prefs.json").read_text(encoding="utf-8"))
    assert live_prefs["favorites"] == ["cctv1", "nhk_world"]
    assert live_prefs["last_channel_key"] == "cctv1"
    assert live_prefs["recent_channel_ids"] == ["cctv1", "nhk_world"]
    assert len(live_prefs["recent_channels"]) == 2
    assert live_prefs["recent_channels"][0]["logo"] == "https://img.example.com/cctv1.png"
    assert live_prefs["recent_channels"][0]["ts"] == pytest.approx(1713169500.0)

    hstore = LiveHealthStore(dst_dir / "live-health.json", flush_delay_sec=0.0)
    try:
        assert hstore.favorites() == {"cctv1", "nhk_world"}
    finally:
        hstore.close()

    live_custom = json.loads((dst_dir / "live-custom-sources.json").read_text(encoding="utf-8"))
    assert live_custom["version"] == 1
    assert len(live_custom["sources"]) == 2
    inline_src = live_custom["sources"][0]
    assert inline_src["id"] == "web_custom_iptv_1"
    assert inline_src["name"] == "自建精选频道"
    assert inline_src["updated_at"] == pytest.approx(1713169300.0)
    assert len(inline_src["channels"]) == 2
    ch0 = inline_src["channels"][0]
    assert ch0["url"] == "https://live.example.com/news4k.m3u8?fmt=hls"
    assert ch0["logo"] == "https://img.example.com/news4k.png"
    assert ch0["backup_urls"] == ["https://backup.example.com/news4k.m3u8"]
    assert live_custom["sources"][1]["url"] == "https://iptv.example.org/public.m3u?fmt=m3u8"

    # --- Verify Music SQLite favorites, user_playlists, user_playlist_tracks & music_last_session.json ---
    mstore = MusicLibraryStore(dst_dir / "music_library.db")
    try:
        favs = {f["track_id"]: f for f in mstore.list_favorites()}
        assert set(favs.keys()) == {"tx:001ABC", "wy:186016", "tx:009WRAP"}
        assert favs["tx:001ABC"]["source"] == "tx"
        assert favs["tx:001ABC"]["rid"] == "001ABC"
        assert favs["tx:001ABC"]["cover_url"] == "https://y.gtimg.cn/cover_qingtian.jpg"
        assert favs["tx:001ABC"]["duration_sec"] == pytest.approx(269.0)
        assert favs["tx:009WRAP"]["title"] == "稻香"

        pls = mstore.list_playlists()
        assert len(pls) == 1
        assert pls[0]["id"] == "web_pl_focus"
        assert pls[0]["name"] == "专注编程歌单"
        assert pls[0]["track_count"] == 2
        assert pls[0]["created_at"] == pytest.approx(1713160000.0)
        assert pls[0]["updated_at"] == pytest.approx(1713169700.0)

        pl_tracks = mstore.get_playlist_tracks("web_pl_focus")
        assert [t["track_id"] for t in pl_tracks] == ["tx:001ABC", "wy:186016"]
        assert pl_tracks[0]["source"] == "tx"
        assert pl_tracks[0]["cover_url"] == "https://y.gtimg.cn/cover_qingtian.jpg"
    finally:
        mstore.close()

    mconn = sqlite3.connect(str(dst_dir / "music_library.db"))
    try:
        fav_ts = mconn.execute(
            "SELECT favorited_at FROM music_favorites WHERE track_id = ?", ("tx:001ABC",)
        ).fetchone()[0]
        assert fav_ts == pytest.approx(1713169100.0)
    finally:
        mconn.close()

    last_sess = json.loads((dst_dir / "music_last_session.json").read_text(encoding="utf-8"))
    assert last_sess["active_index"] == 1
    assert last_sess["play_mode"] == "shuffle"
    assert last_sess["quality"] == "hires"
    assert last_sess["position_s"] == pytest.approx(74.5)
    assert last_sess["updated_at"] == pytest.approx(1713169600.0)
    assert [t["track_id"] for t in last_sess["queue"]] == ["tx:001ABC", "wy:186016"]
    assert last_sess["queue"][0]["source"] == "tx"
    assert last_sess["queue"][0]["cover_url"] == "https://y.gtimg.cn/cover_qingtian.jpg"

    # GlobalResumeHub can immediately read BOTH restored music_last_session.json AND user_playlist_tracks
    hub = GlobalResumeHub(app_data_dir=dst_dir, local_data_dir=dst_dir)
    music_recent = hub.list_music_recent(limit=4)
    sess_entries = [e for e in music_recent if e.payload.get("origin") == "music_last_session.json"]
    db_entries = [e for e in music_recent if e.payload.get("origin") == "music_library.db"]
    assert len(sess_entries) == 1
    assert sess_entries[0].title == "夜曲"
    assert sess_entries[0].payload["position_s"] == pytest.approx(74.5)
    assert len(db_entries) >= 1
    assert db_entries[0].title == "晴天"
    assert db_entries[0].payload["playlist_name"] == "专注编程歌单"

    # --- Verify Ebook SQLite books, reading_progress, bookmarks, annotations & reader_prefs ---
    estore = EbookStore(base_dir=dst_dir)
    try:
        dune = estore.get_book("bk_web_dune")
        assert dune is not None
        assert dune["title"] == "沙丘"
        assert dune["authors"] == ["弗兰克·赫伯特"]
        assert dune["provider_id"] == "legado_scifi"
        assert dune["source_name"] == "科幻书库"
        assert dune["remote_id"] == "rmt_dune"
        assert dune["cover_url"] == "https://books.example.com/dune.jpg"
        assert dune["source_url"] == "https://books.example.com/dune?id=1"
        assert dune["total_chapters"] == 24
        assert dune["added_at"] == pytest.approx(1713100000.0)
        assert dune["last_opened_at"] == pytest.approx(1713169750.0)

        local_bk = estore.get_book("bk_web_local_notes")
        assert local_bk is not None and local_bk["source_type"] == "local"

        fnd = estore.get_book("bk_progress_only")
        assert fnd is not None
        assert fnd["title"] == "基地"
        assert fnd["authors"] == ["阿西莫夫"]
        assert fnd["cover_url"] == "https://books.example.com/foundation.jpg"

        prog = estore.get_progress("bk_web_dune")
        assert prog is not None
        assert prog["chapter_index"] == 5
        assert prog["scroll_ratio"] == pytest.approx(0.5)
        # (5 + 0.5) / 24 * 100 = 22.92
        assert prog["progress_pct"] == pytest.approx(22.92)
        assert prog["layout_mode"] == "single"
        assert prog["updated_at"] == pytest.approx(1713169750.0)

        bms = estore.list_bookmarks("bk_web_dune")
        assert len(bms) == 1
        assert bms[0]["bookmark_id"] == "bm_plain_1"
        assert bms[0]["title"] == "第六章 沙漠行军"
        assert bms[0]["excerpt"] == "恐惧是思维的杀手。"
        assert bms[0]["created_at"] == pytest.approx(1713169710.0)

        anns = {a.annotation_id: a for a in estore.list_annotations("bk_web_dune")}
        assert set(anns.keys()) == {"ann_note_amber", "ann_note_sage"}
        assert anns["ann_note_amber"].quote_text == "香料必须流通。"
        assert anns["ann_note_amber"].note_text == "全书核心隐喻"
        assert anns["ann_note_amber"].color_key == "sand"
        assert anns["ann_note_amber"].chapter_title == "第六章 沙漠行军"
        assert anns["ann_note_amber"].created_at == pytest.approx(1713169720.0)
        assert anns["ann_note_sage"].color_key == "sage"
        assert anns["ann_note_sage"].note_text == "生态世界观伏笔"

        assert estore.get_pref("paper_theme") == "parchment"
        assert estore.get_pref("font_size") == "20"
        assert estore.get_pref("reader_font_px") == "20"
        assert estore.get_pref("line_height") == "1.9"
        assert estore.get_pref("max_width") == "800"
        assert estore.get_pref("font_family") == "kaiti"
        assert estore.get_pref("reader_font_label") == "楷体"
        assert estore.get_pref("reader_mode") == "curl"
        assert estore.get_pref("reader_turn_style") == "curl"
        assert estore.get_pref("page_spread") == "single"
    finally:
        estore.close()


def test_cozone_web_schema_v3_zip_capsule_variants_and_roundtrip_to_desktop(tmp_path: Path) -> None:
    web_capsule = _make_full_web_v3_capsule()

    # Variant A: Web capsule wrapped in .zip as bundle.json
    zip_a = tmp_path / "web_bundle.zip"
    with zipfile.ZipFile(zip_a, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bundle.json", json.dumps(web_capsule, ensure_ascii=False))

    info_a = config_backup.inspect_backup_capsule(zip_a)
    assert info_a["app"] == "COZONE-Web"
    assert info_a["schema"] == 3
    dst_a = tmp_path / "dst_zip_a"
    assert config_backup.restore_backup(zip_a, base_dir=dst_a) == info_a["sections"]

    # Variant B: User zipped raw cozone-web-backup.json directly without renaming to bundle.json
    zip_b = tmp_path / "web_raw_named.zip"
    with zipfile.ZipFile(zip_b, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("cozone-web-backup-2026.json", json.dumps(web_capsule, ensure_ascii=False))

    info_b = config_backup.inspect_backup_capsule(zip_b)
    assert info_b["app"] == "COZONE-Web"
    assert info_b["sections"] == info_a["sections"]
    dst_b = tmp_path / "dst_zip_b"
    assert config_backup.restore_backup(zip_b, base_dir=dst_b) == info_b["sections"]

    # Re-exporting from Desktop restored profile preserves Web inline live channels, Live favorites & music playlists
    re_export_zip = tmp_path / "desktop_reexport.zip"
    re_bundle = config_backup.export_migration_capsule(re_export_zip, base_dir=dst_a, include_sensitive=False)
    assert re_bundle["app"] == "COZONE"
    assert re_bundle["schema"] == 3
    assert set(re_bundle["files"]["live-prefs.json"]["favorites"]) == {"cctv1", "nhk_world"}
    assert len(re_bundle["files"]["live-custom-sources.json"]["sources"][0]["channels"]) == 2
    assert len(re_bundle["files"]["music_library_state.json"]["playlists"][0]["tracks"]) == 2


# ====================================================================== 4. Guards, Edge Cases & Static Hygiene


def test_cozone_web_security_guards_and_backward_compat(tmp_path: Path) -> None:
    dst_untouched = tmp_path / "must_not_exist"

    # 1. Forbidden artifact keys rejected on Web flat capsule
    for bad_key in ("browser_bridge.json", "db_cache_state.json", "password_vault.json"):
        bad = {
            "schema_version": 3,
            "app": "COZONE-Web",
            "live_prefs": {"favorites": ["cctv1"]},
            bad_key: {"secret": "x"},
        }
        with pytest.raises(ValueError):
            config_backup.import_config_bundle(bad, base_dir=dst_untouched)

    # 2. High-entropy bearer tokens & JWT rejected on Web flat capsule
    high_tok = "xK9pQ2mR7vL4nW8zB3cF6hJ1tY5sD0gA"
    tainted_web = {
        "schema_version": 3,
        "app": "COZONE-Web",
        "live_prefs": {"favorites": ["cctv1"], "auth_header": f"Bearer {high_tok}"},
    }
    tainted_path = tmp_path / "tainted_web.json"
    tainted_path.write_text(json.dumps(tainted_web), encoding="utf-8")
    with pytest.raises(ValueError):
        config_backup.inspect_backup_capsule(tainted_path)
    with pytest.raises(ValueError):
        config_backup.restore_backup(tainted_path, base_dir=dst_untouched)

    # 3. Prototype pollution keys rejected
    for proto_key in ("__proto__", "constructor", "prototype"):
        raw_text = (
            '{"schema_version":3,"app":"COZONE-Web",'
            f'"ebook_prefs":{{"{proto_key}":{{"polluted":true}}}}}}'
        )
        proto_path = tmp_path / f"proto_{proto_key}.json"
        proto_path.write_text(raw_text, encoding="utf-8")
        with pytest.raises(ValueError, match="原型污染"):
            config_backup.inspect_backup_capsule(proto_path)
        with pytest.raises(ValueError, match="原型污染"):
            config_backup.restore_backup(proto_path, base_dir=dst_untouched)

    # 4. Invalid schema_version rejected
    for bad_sv in (0, -1, 5, 99, "3", True, None):
        bad_sv_path = tmp_path / f"bad_sv_{str(bad_sv)}.json"
        bad_sv_path.write_text(
            json.dumps({"schema_version": bad_sv, "app": "COZONE-Web", "live_prefs": {"favorites": ["c1"]}}),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="schema"):
            config_backup.inspect_backup_capsule(bad_sv_path)
        with pytest.raises(ValueError, match="schema"):
            config_backup.restore_backup(bad_sv_path, base_dir=dst_untouched)

    # 5. Empty COZONE-Web capsule inspects cleanly with 0 items, refuses restore without creating dst dir
    empty_web = tmp_path / "empty_web.json"
    empty_web.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "app": "COZONE-Web",
                "exported_at": 1713169800000,
                "cinema_state": {"watch_history": [], "watchlist": []},
                "live_prefs": {"favorites": []},
                "live_custom_sources": [],
                "music_library_state": {"favorites": [], "last_queue": None},
                "ebook_bookshelf": [],
                "ebook_progress": {},
                "ebook_bookmarks": {},
                "cinema_skip_markers": {},
            }
        ),
        encoding="utf-8",
    )
    empty_info = config_backup.inspect_backup_capsule(empty_web)
    assert empty_info["app"] == "COZONE-Web"
    assert empty_info["schema"] == 3
    assert empty_info["created_at"] == 1713169800
    assert empty_info["total_items"] == 0
    with pytest.raises(ValueError):
        config_backup.restore_backup(empty_web, base_dir=dst_untouched)

    assert not dst_untouched.exists()

    # 6. Timestamp normalization boundary check (ts >= 1e11 -> ms/1000, < 1e11 -> seconds)
    assert config_backup._normalize_timestamp_sec(1e11) == pytest.approx(1e8)
    assert config_backup._normalize_timestamp_sec(1713169800123) == pytest.approx(1713169800.123)
    assert config_backup._normalize_timestamp_sec(1713169800) == pytest.approx(1713169800.0)
    assert config_backup._normalize_timestamp_sec(0) == 0.0
    assert config_backup._normalize_timestamp_sec("2026-04-15T08:30:00Z") == pytest.approx(1776241800.0)

    # 6b. Bidirectional tx <-> qq provider code & track ID normalization
    assert config_backup._normalize_music_provider_code("qq") == "tx"
    assert config_backup._normalize_music_provider_code("qing_tx") == "tx"
    assert config_backup._normalize_music_provider_code("tx", to_web=True) == "qq"
    assert config_backup._normalize_music_track_id("qq:001MID") == "tx:001MID"
    assert config_backup._normalize_music_track_id("tx:001MID", to_web=True) == "qq:001MID"

    # 7. Legacy Desktop app name still accepted
    v1_dst = tmp_path / "legacy_ok"
    assert config_backup.import_config_bundle(
        {"app": LEGACY_APP_NAME, "files": {"settings.json": {"theme": "dark"}}},
        base_dir=v1_dst,
    ) == {"settings.json": 1}


def test_e01_owned_files_utf8_lf_zero_bom_and_zero_privacy_hits() -> None:
    needles = privacy_gate.words()
    for path in (REPO_ROOT / "cozone" / "core" / "config_backup.py", Path(__file__).resolve()):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path.name}"
        assert b"\r\n" not in raw and b"\r" not in raw, f"CR/CRLF forbidden in {path.name}"
        assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), f"Privacy hit in {path.name}"
