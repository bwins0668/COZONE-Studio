"""COZONE Studio v1.6.0 F01: Real COZONE-Web Dual-Envelope Interop, None Sub-List Tolerance & Snapshot/URL Redaction tests.

100% offline: all filesystem/SQLite state is isolated under ``tmp_path``.
Covers:
1. Real COZONE-Web dual-envelope capsules containing BOTH top-level Web sections AND ``"files": {...}``
   (including ``"music_last_session.json": null`` when ``last_queue`` is ``null``).
2. Top-level authoritative Web conversion winning over stale/lossy ``files`` mirrors, while merging non-None,
   non-conflicting ``files`` entries and never passing ``None`` into section validators.
3. JS epoch millisecond timestamps (> 1e11) normalized to seconds across Cinema, Live, Music, Ebook, and Comic.
4. Faithful mapping of ``ebook_notes``, ``ebook_quotes``, ``ebook_bookmarks``, ``progress_pct`` / ``progressPct`` /
   ``percent``, ``cinema_progress`` / ``cinema_state``, ``live_state`` / ``live_prefs``, ``music_library_state``, and ``settings``.
5. ``None -> []`` sub-list tolerance across watches, sources, rules, playlists, tracks, favorites, bookmarks, notes,
   quotes, channels, recent_channels, watchlist, watch_history, etc.
6. ``favorite_snapshots`` and ``recent_snapshots`` filtering of ``welfare:`` / ``vhub:`` entries and nested URL redaction
   on BOTH export and import.
7. ``_strip_url_secrets`` rejecting ``javascript:``, ``data:``, ``vbscript:`` (case-insensitive, stripping leading
   whitespace/control chars) and stripping sensitive query params + fragments on schemeless/relative URLs.
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import zipfile

import pytest

from cozone.core import config_backup
from cozone.core.cinema_store import CinemaStore
from cozone.core.comic_store import ComicStore
from cozone.core.ebook_store import EbookStore
from cozone.core.live_health import LiveHealthStore
from cozone.core.music_library_store import MusicLibraryStore
from tools import privacy_gate

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_real_web_dual_envelope_capsule() -> dict:
    """Build a realistic dual-envelope capsule matching cozone-web store.exportCapsuleV3()."""
    return {
        "schema_version": 3,
        "schema": 3,
        "app": "COZONE-Web",
        "exported_at": "2026-04-15T08:30:00.000Z",
        "cinema_state": {
            "watch_history": [
                {
                    "id": "src_a:vod_101",
                    "source": "src_a",
                    "vod_id": "vod_101",
                    "title": "三体",
                    "poster": "/api/proxy/image?u=https%3A%2F%2Fimg.example.com%2Ftb.jpg%3Fw%3D400%26token%3DDROP",
                    "episode_title": "第05集",
                    "episode_url": "/api/play?id=101&token=SECRET_EP#frag",
                    "episode_index": 4,
                    "pos_sec": 210.5,
                    "duration_sec": 2700.0,
                    "updated_at": 1776241800000,
                }
            ],
            "watchlist": [
                {
                    "id": "src_a:vod_101",
                    "source": "src_a",
                    "vod_id": "vod_101",
                    "title": "三体",
                    "poster": "https://img.example.com/tb.jpg?pin=1234",
                    "year": "2023",
                    "remarks": "全30集",
                    "added_at": 1776241000000,
                }
            ],
        },
        "cinema_skip_markers": {
            "src_a:vod_101": {
                "introSec": 90,
                "outroSec": 120,
                "updated_at": 1776241700000,
            }
        },
        "live_prefs": {
            "favorites": ["cctv1", "welfare:secret_ch", "vhub:hidden_ch"],
            "favorite_snapshots": {
                "cctv1": {
                    "key": "cctv1",
                    "name": "CCTV-1 综合",
                    "logo": "/api/proxy/image?u=https%3A%2F%2Fimg.example.com%2Fcctv1.png%3Ftoken%3DDROP_LOGO",
                    "url": "/api/live/stream?ch=cctv1&token=SECRET_LIVE&pin=8888#frag",
                    "backup_urls": [
                        "https://bak.example.com/cctv1.m3u8?id=1&sig=DROP_SIG",
                        "javascript:alert(1)",
                    ],
                },
                "welfare:secret_ch": {
                    "name": "Must Drop Welfare",
                    "url": "https://private.example.com/w.m3u8?token=BAD",
                },
                "vhub:hidden_ch": {
                    "name": "Must Drop Vhub",
                    "url": "https://private.example.com/v.m3u8?token=BAD",
                },
            },
            "recent_snapshots": {
                "nhk_world": {
                    "key": "nhk_world",
                    "name": "NHK World",
                    "url": "https://nhk.example.com/live.m3u8?ch=nhk&auth=DROP_AUTH",
                    "meta": {
                        "preview": "/api/preview?id=7&access_token=DROP_ACC#top",
                        "bad_script": "  \tDaTa:text/html,<script>alert(1)</script>",
                    },
                },
                "welfare:rec_drop": {"name": "Welfare Recent"},
                "vhub:rec_drop": {"name": "Vhub Recent"},
            },
            "recent_channels": [
                {
                    "key": "cctv1",
                    "name": "CCTV-1 综合",
                    "region": "cn",
                    "group": "央视",
                    "logo": "/api/proxy/image?u=https%3A%2F%2Fimg.example.com%2Fcctv1.png",
                    "ts": 1776241500000,
                }
            ],
        },
        "live_custom_sources": [],
        "music_library_state": {
            "favorites": [
                {
                    "id": "qq:001ABC",
                    "source": "qq",
                    "rid": "001ABC",
                    "title": "晴天",
                    "artist": "周杰伦",
                    "album": "叶惠美",
                    "cover": "/api/proxy/image?u=https%3A%2F%2Fy.gtimg.cn%2Fqt.jpg",
                    "duration": 269,
                    "added_at": 1776241100000,
                }
            ],
            "playlists": [
                {
                    "id": "pl_focus",
                    "name": "专注歌单",
                    "tracks": None,
                    "created_at": 1776240000000,
                    "updated_at": 1776241200000,
                }
            ],
            "last_queue": None,
        },
        "music_playlists": [],
        "ebook_bookshelf": [
            {
                "book_id": "bk_dune",
                "title": "沙丘",
                "author": "弗兰克·赫伯特",
                "cover_url": "/api/proxy/image?u=https%3A%2F%2Fbooks.example.com%2Fdune.jpg",
                "source_id": "legado_scifi",
                "book_url": "/books/dune?id=42&token=DROP_BK#top",
                "kind": "online",
                "total_chapters": 24,
                "added_at": 1776200000000,
                "updated_at": 1776241600000,
            }
        ],
        "ebook_progress": {
            "bk_dune": {
                "book_id": "bk_dune",
                "chapter_index": 5,
                "total_chapters": 24,
                "scroll_ratio": 0.5,
                "progress_pct": 22.92,
                "updated_at": 1776241650000,
            }
        },
        "ebook_bookmarks": {
            "bk_dune": [
                {
                    "id": "bm_plain_1",
                    "chapter_index": 5,
                    "chapter_title": "第六章",
                    "quote": "恐惧是思维的杀手。",
                    "note": "",
                    "created_at": 1776241660000,
                }
            ]
        },
        "ebook_notes": {
            "bk_dune": [
                {
                    "id": "note_dune_1",
                    "chapter_index": 5,
                    "chapter_title": "第六章",
                    "quote": "香料必须流通。",
                    "note": "政治经济学隐喻",
                    "color_key": "amber",
                    "created_at": 1776241670000,
                    "updated_at": 1776241680000,
                }
            ]
        },
        "ebook_quotes": {
            "bk_dune": [
                {
                    "id": "quote_dune_1",
                    "chapter_index": 6,
                    "chapter_title": "第七章",
                    "quote": "水属于部落。",
                    "color_key": "sage",
                    "created_at": 1776241690000,
                }
            ]
        },
        "ebook_prefs": {
            "paperTheme": "parchment",
            "fontSize": 20,
            "lineHeight": 1.9,
            "readerMode": "curl",
            "pageSpread": "single",
        },
        "settings": {
            "theme": "paper",
            "max_tasks": 6,
        },
        # Dual-envelope desktop mirror emitted by store.exportCapsuleV3(), containing stale/lossy data & null session
        "files": {
            "cinema_state.json": {
                "watch_history": [
                    {
                        "item_key": "stale:999",
                        "title": "Stale Must Not Override Top Level",
                        "updated_at": 1776241800000,
                    }
                ],
                "watchlist": [],
                "series_prefs": [],
            },
            "live-prefs.json": {
                "favorites": ["stale_channel_must_not_win"],
            },
            "live-custom-sources.json": {
                "sources": [],
            },
            "music_library_state.json": {
                "favorites": [],
                "playlists": [],
                "last_queue": None,
            },
            "music_last_session.json": None,
            "ebook_library_state.json": {
                "books": [],
                "reading_progress": [
                    {
                        "book_id": "bk_dune",
                        "chapter_index": 5,
                        "scroll_ratio": 0.5,
                        "progress_pct": 50.0,
                        "updated_at": 1776241650000,
                    }
                ],
                "bookmarks": [
                    {
                        "bookmark_id": "bm_plain_1",
                        "book_id": "bk_dune",
                        "quote": "Lossy File Mirror",
                        "note": "Would Be Lost If Files Won",
                        "created_at": 1776241660000,
                    }
                ],
                "reader_prefs": {"paper_theme": "obsidian"},
            },
            # Non-conflicting section present ONLY in files -> MUST be merged cleanly
            "comic_state.json": {
                "shelf": [
                    {
                        "source": "demo_comic",
                        "id": "cm_1",
                        "title": "星际漫游",
                        "cover": "https://img.example.com/cm1.jpg?token=DROP_CM",
                        "subtitle": "第1话",
                        "added": 1776241750000,
                    }
                ],
                "progress": None,
                "prefs": None,
            },
        },
    }


# ====================================================================== 1. Dual-Envelope Detection & Conversion


def test_real_web_dual_envelope_with_null_last_queue_inspect_and_restore(tmp_path: Path) -> None:
    capsule = _make_real_web_dual_envelope_capsule()

    # _is_web_flat_capsule MUST return True even when "files" is present (case-insensitive app match)
    assert config_backup._is_web_flat_capsule(capsule) is True
    lower_app_capsule = dict(capsule, app="cozone-web")
    assert config_backup._is_web_flat_capsule(lower_app_capsule) is True

    # Pure-flat Web capsule without "files" still detected as True
    pure_flat = {k: v for k, v in capsule.items() if k != "files"}
    assert config_backup._is_web_flat_capsule(pure_flat) is True

    # Desktop bundle with "files" stays False
    assert config_backup._is_web_flat_capsule(
        {"app": "COZONE", "schema": 3, "files": {"settings.json": {"theme": "dark"}}}
    ) is False

    cap_path = tmp_path / "cozone-web-dual-v3.json"
    cap_path.write_text(json.dumps(capsule, ensure_ascii=False, indent=2), encoding="utf-8")

    # Inspect MUST NOT crash on music_last_session.json: null
    info = config_backup.inspect_backup_capsule(cap_path)
    assert info["app"] == "COZONE-Web"
    assert info["schema"] == 3
    assert "music_last_session.json" not in info["sections"]
    assert "live-custom-sources.json" not in info["sections"]
    assert info["sections"]["cinema_state.json"] == 3  # 1 history + 1 watchlist + 1 series_prefs
    assert info["sections"]["settings.json"] == 2
    assert info["sections"]["comic_state.json"] == 1

    dst_dir = tmp_path / "desktop_dst"
    restored = config_backup.restore_backup(cap_path, base_dir=dst_dir)
    assert restored == info["sections"]
    assert not (dst_dir / "music_last_session.json").exists()

    # Verify Cinema: top-level won (not stale:999), JS ms -> seconds, relative URL secret stripped
    cstore = CinemaStore(base_dir=dst_dir)
    try:
        hist = {h.item_key: h for h in cstore.list_history()}
        assert set(hist.keys()) == {"src_a:vod_101"}
        h1 = hist["src_a:vod_101"]
        assert h1.updated_at == pytest.approx(1776241800.0)
        assert h1.poster_url == "https://img.example.com/tb.jpg?w=400"
        assert h1.episode_url == "/api/play?id=101"
        assert h1.position_ms == 210_500
        assert h1.duration_ms == 2_700_000

        wl = {w.item_key: w for w in cstore.list_watchlist()}
        assert set(wl.keys()) == {"src_a:vod_101"}
        assert wl["src_a:vod_101"].poster_url == "https://img.example.com/tb.jpg"
        assert wl["src_a:vod_101"].added_at == pytest.approx(1776241000.0)
    finally:
        cstore.close()

    # Verify Live: top-level won, welfare/vhub dropped from favorites + favorite_snapshots + recent_snapshots,
    # nested URLs & relative URLs redacted, dangerous pseudo-schemes blocked, JS ms normalized
    lp = json.loads((dst_dir / "live-prefs.json").read_text(encoding="utf-8"))
    assert lp["favorites"] == ["cctv1"]
    assert set(lp["favorite_snapshots"].keys()) == {"cctv1"}
    snap_fav = lp["favorite_snapshots"]["cctv1"]
    assert snap_fav["logo"] == "https://img.example.com/cctv1.png"
    assert snap_fav["url"] == "/api/live/stream?ch=cctv1"
    assert snap_fav["backup_urls"] == ["https://bak.example.com/cctv1.m3u8?id=1"]
    assert set(lp["recent_snapshots"].keys()) == {"nhk_world"}
    snap_rec = lp["recent_snapshots"]["nhk_world"]
    assert snap_rec["url"] == "https://nhk.example.com/live.m3u8?ch=nhk"
    assert snap_rec["meta"]["preview"] == "/api/preview?id=7"
    assert snap_rec["meta"]["bad_script"] == ""
    assert lp["recent_channels"][0]["ts"] == pytest.approx(1776241500.0)

    hstore = LiveHealthStore(dst_dir / "live-health.json", flush_delay_sec=0.0)
    try:
        assert hstore.favorites() == {"cctv1"}
    finally:
        hstore.close()

    # Verify Music: favorites + playlist with tracks: None tolerated, JS ms -> seconds
    mstore = MusicLibraryStore(dst_dir / "music_library.db")
    try:
        favs = {f["track_id"]: f for f in mstore.list_favorites()}
        assert set(favs.keys()) == {"tx:001ABC"}
        pls = mstore.list_playlists()
        assert len(pls) == 1
        assert pls[0]["id"] == "pl_focus"
        assert pls[0]["track_count"] == 0
        assert pls[0]["created_at"] == pytest.approx(1776240000.0)
        assert pls[0]["updated_at"] == pytest.approx(1776241200.0)
    finally:
        mstore.close()

    # Verify Ebook: top-level won (progress_pct == 22.92, paper_theme == parchment, JS ms -> seconds,
    # ebook_bookmarks + ebook_notes + ebook_quotes all faithfully mapped!)
    estore = EbookStore(base_dir=dst_dir)
    try:
        dune = estore.get_book("bk_dune")
        assert dune is not None
        assert dune["source_url"] == "/books/dune?id=42"
        assert dune["added_at"] == pytest.approx(1776200000.0)
        assert dune["last_opened_at"] == pytest.approx(1776241650.0)

        prog = estore.get_progress("bk_dune")
        assert prog is not None
        assert prog["progress_pct"] == pytest.approx(22.92)
        assert prog["updated_at"] == pytest.approx(1776241650.0)

        bms = estore.list_bookmarks("bk_dune")
        assert len(bms) == 1
        assert bms[0]["bookmark_id"] == "bm_plain_1"
        assert bms[0]["excerpt"] == "恐惧是思维的杀手。"
        assert bms[0]["created_at"] == pytest.approx(1776241660.0)

        anns = {a.annotation_id: a for a in estore.list_annotations("bk_dune")}
        assert set(anns.keys()) == {"note_dune_1", "quote_dune_1"}
        assert anns["note_dune_1"].quote_text == "香料必须流通。"
        assert anns["note_dune_1"].note_text == "政治经济学隐喻"
        assert anns["note_dune_1"].color_key == "sand"
        assert anns["note_dune_1"].created_at == pytest.approx(1776241670.0)
        assert anns["note_dune_1"].updated_at == pytest.approx(1776241680.0)
        assert anns["quote_dune_1"].quote_text == "水属于部落。"
        assert anns["quote_dune_1"].note_text == ""
        assert anns["quote_dune_1"].color_key == "sage"
        assert anns["quote_dune_1"].created_at == pytest.approx(1776241690.0)

        assert estore.get_pref("paper_theme") == "parchment"
        assert estore.get_pref("font_size") == "20"
    finally:
        estore.close()

    # Verify top-level settings restored
    restored_settings = json.loads((dst_dir / "settings.json").read_text(encoding="utf-8"))
    assert restored_settings["theme"] == "paper"
    assert restored_settings["max_tasks"] == 6

    # Verify non-conflicting comic_state.json merged from files with JS ms normalized
    ccomic = ComicStore(base=dst_dir)
    assert ccomic.on_shelf("demo_comic", "cm_1") is True
    conn = sqlite3.connect(str(dst_dir / "comic_state.db"))
    try:
        added_ts = conn.execute("SELECT added FROM shelf WHERE id = 'cm_1'").fetchone()[0]
        assert added_ts == pytest.approx(1776241750.0)
    finally:
        conn.close()


def test_web_cinema_progress_live_state_and_list_ebook_notes_quotes_variants(tmp_path: Path) -> None:
    """Covers cinema_progress (dict/list), live_state (incl. custom_sources), list-shaped ebook_notes/quotes, and progressPct."""
    capsule = {
        "schema_version": 3,
        "app": "cozone-web",
        "cinema_progress": {
            "src_x:vod_7": {
                "title": "漫长的季节",
                "source": "src_x",
                "vod_id": "vod_7",
                "episode_title": "第08集",
                "episode_index": 7,
                "pos_sec": 600,
                "duration_sec": 3600,
                "updated_at": 1776300000000,
            }
        },
        "live_state": {
            "favorites": ["phoenix_hk"],
            "recent_channels": [
                {"key": "phoenix_hk", "name": "凤凰中文", "ts": 1776300100000},
            ],
            "last_channel_key": "phoenix_hk",
            "custom_sources": [
                {
                    "id": "ls_1",
                    "name": "新闻源",
                    "url": "https://iptv.example.com/news.m3u?token=DROP_LS&fmt=m3u8",
                    "channels": None,
                    "updated_at": 1776300200000,
                }
            ],
        },
        "ebook_progress": [
            {
                "book_id": "bk_alt",
                "title": "银河帝国",
                "chapter_index": 3,
                "total_chapters": 10,
                "scroll_ratio": 0.25,
                "progressPct": 32.5,
                "updated_at": 1776300300000,
            }
        ],
        "ebook_notes": [
            {
                "book_id": "bk_alt",
                "id": "n_list_1",
                "chapter_index": 3,
                "quote_text": "心理史学",
                "content": "核心概念笔记",
                "color_key": "lavender",
                "created_at": 1776300310000,
            }
        ],
        "ebook_quotes": [
            {
                "book_id": "bk_alt",
                "id": "q_list_1",
                "chapter_index": 3,
                "text": "暴力是无能者的最后避难所。",
                "color_key": "clay",
                "created_at": 1776300320000,
            }
        ],
        "files": {
            "music_last_session.json": None,
        },
    }

    dst_dir = tmp_path / "variants_dst"
    restored = config_backup.import_config_bundle(
        capsule,
        base_dir=dst_dir,
        supported_schemas=config_backup.SUPPORTED_CAPSULE_SCHEMAS,
    )
    assert "cinema_state.json" in restored
    assert "live-prefs.json" in restored
    assert "live-custom-sources.json" in restored
    assert "ebook_library_state.json" in restored
    assert "music_last_session.json" not in restored

    cstore = CinemaStore(base_dir=dst_dir)
    try:
        hist = {h.item_key: h for h in cstore.list_history()}
        assert "src_x:vod_7" in hist
        assert hist["src_x:vod_7"].position_ms == 600_000
        assert hist["src_x:vod_7"].updated_at == pytest.approx(1776300000.0)
    finally:
        cstore.close()

    lp = json.loads((dst_dir / "live-prefs.json").read_text(encoding="utf-8"))
    assert lp["favorites"] == ["phoenix_hk"]
    assert lp["last_channel_key"] == "phoenix_hk"
    assert lp["recent_channels"][0]["ts"] == pytest.approx(1776300100.0)

    ls = json.loads((dst_dir / "live-custom-sources.json").read_text(encoding="utf-8"))
    assert ls["sources"][0]["url"] == "https://iptv.example.com/news.m3u?fmt=m3u8"
    assert ls["sources"][0]["updated_at"] == pytest.approx(1776300200.0)

    estore = EbookStore(base_dir=dst_dir)
    try:
        prog = estore.get_progress("bk_alt")
        assert prog is not None
        assert prog["progress_pct"] == pytest.approx(32.5)
        assert prog["updated_at"] == pytest.approx(1776300300.0)
        anns = {a.annotation_id: a for a in estore.list_annotations("bk_alt")}
        assert set(anns.keys()) == {"n_list_1", "q_list_1"}
        assert anns["n_list_1"].note_text == "核心概念笔记"
        assert anns["n_list_1"].quote_text == "心理史学"
        assert anns["q_list_1"].quote_text == "暴力是无能者的最后避难所。"
        assert anns["q_list_1"].color_key == "clay"
    finally:
        estore.close()


def test_dual_envelope_zip_and_security_guards_inside_files(tmp_path: Path) -> None:
    """Dual-envelope ZIP restores cleanly, while forbidden filenames inside files are still rejected."""
    capsule = _make_real_web_dual_envelope_capsule()
    cap_zip = tmp_path / "dual_web.zip"
    with zipfile.ZipFile(cap_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("cozone-web-v3.json", json.dumps(capsule, ensure_ascii=False))

    info = config_backup.inspect_backup_capsule(cap_zip)
    assert info["app"] == "COZONE-Web"
    assert "music_last_session.json" not in info["sections"]

    dst = tmp_path / "dual_zip_dst"
    assert config_backup.restore_backup(cap_zip, base_dir=dst) == info["sections"]

    # Forbidden artifact hidden inside dual-envelope "files" MUST still be rejected
    evil = dict(capsule)
    evil["files"] = dict(capsule["files"], **{"browser_bridge.json": {"token": "abc"}})
    with pytest.raises(ValueError, match="受禁止"):
        config_backup.import_config_bundle(evil, base_dir=tmp_path / "never_created")
    assert not (tmp_path / "never_created").exists()


def test_empty_dual_envelope_web_capsule_and_non_null_last_queue_precedence(tmp_path: Path) -> None:
    """Empty dual-envelope Web capsule inspects at 0 items & refuses restore; non-null last_queue converts cleanly."""
    empty_dual = {
        "schema_version": 3,
        "schema": 3,
        "app": "COZONE-Web",
        "exported_at": "2026-04-15T08:30:00.000Z",
        "cinema_state": {"watch_history": [], "watchlist": []},
        "live_prefs": {"favorites": [], "favorite_snapshots": {}, "recent_channels": []},
        "live_custom_sources": [],
        "music_library_state": {"favorites": [], "playlists": [], "last_queue": None},
        "music_playlists": [],
        "ebook_bookshelf": [],
        "ebook_progress": {},
        "ebook_bookmarks": {},
        "cinema_skip_markers": {},
        "files": {
            "cinema_state.json": {"watch_history": [], "watchlist": [], "series_prefs": []},
            "live-prefs.json": {"favorites": [], "favorite_snapshots": {}, "recent_channels": []},
            "live-custom-sources.json": {"sources": []},
            "music_library_state.json": {"favorites": [], "playlists": [], "last_queue": None},
            "music_last_session.json": None,
            "ebook_library_state.json": {"books": [], "reading_progress": [], "bookmarks": [], "reader_prefs": {}},
        },
    }
    empty_path = tmp_path / "empty_dual.json"
    empty_path.write_text(json.dumps(empty_dual), encoding="utf-8")
    empty_info = config_backup.inspect_backup_capsule(empty_path)
    assert empty_info["total_items"] == 0
    assert empty_info["sections"] == {}
    untouched = tmp_path / "empty_untouched"
    with pytest.raises(ValueError):
        config_backup.restore_backup(empty_path, base_dir=untouched)
    assert not untouched.exists()

    # Non-null last_queue in dual-envelope: top-level wins & JS ms updated_at normalized
    with_queue = {
        "schema_version": 3,
        "schema": 3,
        "app": "COZONE-Web",
        "music_library_state": {
            "favorites": [],
            "playlists": [],
            "last_queue": {
                "tracks": [{"id": "qq:009", "source": "qq", "rid": "009", "title": "夜曲", "artist": "周杰伦"}],
                "currentIndex": 0,
                "positionSec": 42.5,
                "updated_at": 1776241900000,
            },
        },
        "files": {
            "music_last_session.json": {
                "queue": [{"id": "stale:1", "title": "Stale"}],
                "updated_at": 1776241999000,
            }
        },
    }
    q_dst = tmp_path / "with_queue_dst"
    res = config_backup.import_config_bundle(
        with_queue,
        base_dir=q_dst,
        supported_schemas=config_backup.SUPPORTED_CAPSULE_SCHEMAS,
    )
    assert res == {"music_last_session.json": 1}
    sess = json.loads((q_dst / "music_last_session.json").read_text(encoding="utf-8"))
    assert sess["queue"][0]["track_id"] == "tx:009"
    assert sess["updated_at"] == pytest.approx(1776241900.0)
    assert sess["position_s"] == pytest.approx(42.5)


# ====================================================================== 2. None Sub-List Tolerance


def test_none_sublists_normalized_to_empty_list_across_sections(tmp_path: Path) -> None:
    bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "keyword_watches.json": {"schema": 1, "watches": None},
            "netdisk_sources.json": {"schema": 1, "sources": None},
            "automation_rules.json": {"schema": 1, "rules": None},
            "custom_music_sources.json": {"schema": 1, "sources": None},
            "aggregation_sources.json": {"schema": 1, "sources": None},
            "music_downloader_prefs.json": {
                "default_quality": "lossless",
                "custom_sources": None,
                "sources": None,
                "enabled_sources": None,
            },
            "music_library_state.json": {
                "schema": 1,
                "favorites": None,
                "playlists": [{"id": "p_null", "name": "Null Tracks PL", "tracks": None}],
                "prefs": {"quality": "lossless"},
            },
            "music_last_session.json": {
                "schema": 1,
                "queue": None,
                "tracks": None,
                "play_mode": "loop",
                "updated_at": 1776241800000,
            },
            "cinema_state.json": {
                "watch_history": None,
                "watchlist": None,
                "series_prefs": None,
            },
            "ebook_library_state.json": {
                "schema": 1,
                "books": None,
                "reading_progress": None,
                "bookmarks": None,
                "annotations": None,
                "notes": None,
                "quotes": None,
                "collections": None,
                "book_collection_map": None,
                "custom_sources": None,
                "reader_prefs": {"paper_theme": "paper"},
                "source_enabled": None,
            },
            "live-prefs.json": {
                "region": "cn",
                "favorites": None,
                "recent_channels": None,
                "favorite_snapshots": None,
                "recent_snapshots": None,
            },
            "live-custom-sources.json": {
                "version": 1,
                "sources": None,
            },
            "subscriptions.json": {
                "subscriptions": None,
            },
            "comic_state.json": {
                "schema": 1,
                "shelf": None,
                "progress": None,
                "prefs": {"mode": "vertical"},
            },
        },
    }

    dst = tmp_path / "none_lists_dst"
    restored = config_backup.import_config_bundle(bundle, base_dir=dst)
    assert "keyword_watches.json" in restored
    assert "netdisk_sources.json" in restored
    assert "automation_rules.json" in restored

    assert json.loads((dst / "keyword_watches.json").read_text(encoding="utf-8"))["watches"] == []
    assert json.loads((dst / "netdisk_sources.json").read_text(encoding="utf-8"))["sources"] == []
    assert json.loads((dst / "automation_rules.json").read_text(encoding="utf-8"))["rules"] == []
    assert json.loads((dst / "custom_music_sources.json").read_text(encoding="utf-8"))["sources"] == []
    assert json.loads((dst / "aggregation_sources.json").read_text(encoding="utf-8"))["sources"] == []
    assert json.loads((dst / "live-custom-sources.json").read_text(encoding="utf-8"))["sources"] == []
    assert json.loads((dst / "subscriptions.json").read_text(encoding="utf-8"))["subscriptions"] == []

    lp = json.loads((dst / "live-prefs.json").read_text(encoding="utf-8"))
    assert lp["favorites"] == []
    assert lp["recent_channels"] == []

    ms = json.loads((dst / "music_last_session.json").read_text(encoding="utf-8"))
    assert ms["queue"] == []
    assert ms["tracks"] == []
    assert ms["updated_at"] == pytest.approx(1776241800.0)

    mdp = json.loads((dst / "music_downloader_prefs.json").read_text(encoding="utf-8"))
    assert mdp["custom_sources"] == []
    assert mdp["sources"] == []
    assert mdp["enabled_sources"] == []

    # Wrong non-None scalar types (e.g. string instead of list) MUST still fail validation
    for bad_section, bad_payload in (
        ("keyword_watches.json", {"watches": "not_a_list"}),
        ("netdisk_sources.json", {"sources": "not_a_list"}),
        ("automation_rules.json", {"rules": "not_a_list"}),
        ("cinema_state.json", {"watch_history": "not_a_list"}),
    ):
        with pytest.raises(ValueError):
            config_backup.import_config_bundle(
                {"app": "COZONE", "schema": 3, "files": {bad_section: bad_payload}},
                base_dir=tmp_path / "never_written_bad",
            )
    assert not (tmp_path / "never_written_bad").exists()


# ====================================================================== 3. Snapshot Export & Import Redaction + _strip_url_secrets


def test_live_snapshots_welfare_vhub_filtering_and_nested_url_redaction_on_export_and_import(tmp_path: Path) -> None:
    src_dir = tmp_path / "snap_src"
    dst_dir = tmp_path / "snap_dst"
    src_dir.mkdir()

    raw_live_prefs = {
        "region": "cn",
        "favorites": ["cctv1", "welfare:fav_drop", "vhub:fav_drop"],
        "favorite_snapshots": {
            "cctv1": {
                "key": "cctv1",
                "name": "CCTV-1",
                "logo": "/api/proxy/image?u=https%3A%2F%2Fimg.example.com%2Fcctv1.png%3Ftoken%3DDROP_IMG",
                "url": "https://user:pass@live.example.com/cctv1.m3u8?id=1&token=DROP_TOK&pin=9999#frag",
                "stream_url": "/api/play?id=1&secret=DROP_SEC&key=DROP_KEY#hash",
                "backup_urls": [
                    "https://bak.example.com/1.m3u8?id=2&auth=DROP_AUTH",
                    "/rel/bak.m3u8?ch=1&access_token=DROP_ACC#f",
                    "javascript:alert(1)",
                    "vbscript:msgbox(1)",
                ],
                "nested": {
                    "epg_url": "https://epg.example.com/e.xml?day=1&password=DROP_PW",
                    "rel_link": "/api/epg?day=1&sig=DROP_SIG#sec",
                    "xss": "data:text/html,<script>1</script>",
                },
            },
            "welfare:chan_a": {
                "name": "Welfare Secret Channel",
                "url": "https://welfare.example.com/a?token=DROP_W",
            },
            "vhub:chan_b": {
                "name": "Vhub Secret Channel",
                "url": "https://vhub.example.com/b?token=DROP_V",
            },
            "alias_welfare": {
                "source": "welfare",
                "name": "Tagged Welfare",
                "url": "https://w2.example.com/x",
            },
        },
        "recent_snapshots": {
            "nhk_world": {
                "key": "nhk_world",
                "name": "NHK World",
                "url": "/api/live/nhk?id=9&token=DROP_REC_TOK&pin=4321#top",
                "logo": "https://img.example.com/nhk.png?api_key=DROP_APIKEY&w=200",
            },
            "welfare:rec_1": {"name": "Welfare Recent Drop"},
            "vhub:rec_2": {"name": "Vhub Recent Drop"},
            "tagged_vhub": {"key": "vhub:rec_3", "name": "Vhub Tagged Drop"},
        },
    }
    (src_dir / "live-prefs.json").write_text(json.dumps(raw_live_prefs, ensure_ascii=False), encoding="utf-8")

    # 1. Export check
    cap_zip = tmp_path / "snapshots.zip"
    bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
    serialized = json.dumps(bundle, ensure_ascii=False)
    for forbidden in (
        "welfare:",
        "vhub:",
        "Welfare Secret",
        "Vhub Secret",
        "Tagged Welfare",
        "Welfare Recent",
        "Vhub Recent",
        "Vhub Tagged",
        "DROP_IMG",
        "DROP_TOK",
        "DROP_SEC",
        "DROP_KEY",
        "DROP_AUTH",
        "DROP_ACC",
        "DROP_PW",
        "DROP_SIG",
        "DROP_REC_TOK",
        "DROP_APIKEY",
        "user:pass",
        "9999",
        "4321",
        "javascript:",
        "vbscript:",
        "data:text/html",
    ):
        assert forbidden not in serialized, f"Export leaked {forbidden!r}"

    exp_lp = bundle["files"]["live-prefs.json"]
    assert exp_lp["favorites"] == ["cctv1"]
    assert set(exp_lp["favorite_snapshots"].keys()) == {"cctv1"}
    exp_c1 = exp_lp["favorite_snapshots"]["cctv1"]
    assert exp_c1["logo"] == "https://img.example.com/cctv1.png"
    assert exp_c1["url"] == "https://live.example.com/cctv1.m3u8?id=1"
    assert exp_c1["stream_url"] == "/api/play?id=1"
    assert exp_c1["backup_urls"] == [
        "https://bak.example.com/1.m3u8?id=2",
        "/rel/bak.m3u8?ch=1",
    ]
    assert exp_c1["nested"]["epg_url"] == "https://epg.example.com/e.xml?day=1"
    assert exp_c1["nested"]["rel_link"] == "/api/epg?day=1"
    assert exp_c1["nested"]["xss"] == ""

    assert set(exp_lp["recent_snapshots"].keys()) == {"nhk_world"}
    exp_nhk = exp_lp["recent_snapshots"]["nhk_world"]
    assert exp_nhk["url"] == "/api/live/nhk?id=9"
    assert exp_nhk["logo"] == "https://img.example.com/nhk.png?w=200"

    # 2. Direct import check (raw untrusted bundle bypassing export)
    direct_bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "live-prefs.json": raw_live_prefs,
        },
    }
    config_backup.import_config_bundle(direct_bundle, base_dir=dst_dir)
    imp_text = (dst_dir / "live-prefs.json").read_text(encoding="utf-8")
    for forbidden in (
        "welfare:",
        "vhub:",
        "DROP_IMG",
        "DROP_TOK",
        "DROP_SEC",
        "DROP_KEY",
        "DROP_AUTH",
        "DROP_ACC",
        "DROP_PW",
        "DROP_SIG",
        "DROP_REC_TOK",
        "DROP_APIKEY",
        "javascript:",
        "vbscript:",
        "data:text/html",
    ):
        assert forbidden not in imp_text, f"Import leaked {forbidden!r}"

    imp_lp = json.loads(imp_text)
    assert set(imp_lp["favorite_snapshots"].keys()) == {"cctv1"}
    assert set(imp_lp["recent_snapshots"].keys()) == {"nhk_world"}
    assert imp_lp["favorite_snapshots"]["cctv1"]["stream_url"] == "/api/play?id=1"
    assert imp_lp["recent_snapshots"]["nhk_world"]["url"] == "/api/live/nhk?id=9"


@pytest.mark.parametrize(
    "dangerous_url",
    [
        "javascript:alert(1)",
        "JAVASCRIPT:alert(1)",
        "  \t\r\nJaVaScRiPt:void(0)",
        "\x00\x01\x1f javascript:alert(document.cookie)",
        "java\tscript:alert(1)",
        "java\nscript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "DATA:image/svg+xml;base64,PHN2Zz4=",
        " \x0b data:text/plain;base64,SGk=",
        "vbscript:MsgBox(1)",
        "  \x00VbScRiPt:CreateObject('WScript.Shell')",
        "\u00a0\tjavascript:alert(1)",
        "file:///etc/passwd",
        "  \tFILE:///C:/Windows/win.ini",
    ],
)
def test_strip_url_secrets_rejects_dangerous_pseudo_schemes(dangerous_url: str) -> None:
    assert config_backup._strip_url_secrets(dangerous_url) == ""


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("/api/play?id=1&token=secret#frag", "/api/play?id=1"),
        (
            "/api/play?id=1&token=t&key=k&auth=a&sig=s&password=p&pin=1234&secret=x&access_token=y#frag",
            "/api/play?id=1",
        ),
        ("api/play?id=2&pin=9999&auth=drop&page=3#top", "api/play?id=2&page=3"),
        ("//cdn.example.com/stream.m3u8?id=5&token=secret#h", "//cdn.example.com/stream.m3u8?id=5"),
        ("//user:pass@cdn.example.com:8443/live?id=5&key=drop", "//cdn.example.com:8443/live?id=5"),
        ("/api/play;jsessionid=SECRET_SID?id=1&token=drop#frag", "/api/play?id=1"),
        ("?id=9&token=secret&pin=0000", "?id=9"),
        ("/api/play?token=only_secret#frag", "/api/play"),
        ("https://example.com/watch?id=1&pin=1234&token=sec#frag", "https://example.com/watch?id=1"),
    ],
)
def test_strip_url_secrets_sanitizes_relative_and_schemeless_urls(raw_url: str, expected: str) -> None:
    assert config_backup._strip_url_secrets(raw_url) == expected


def test_strip_url_secrets_relative_preserve_braces_and_options() -> None:
    assert (
        config_backup._strip_url_secrets("/search?q={{key}}&token=drop#frag", preserve_braces=True)
        == "/search?q={{key}}"
    )
    assert config_backup._strip_url_secrets("/api/play?id=1&other=2#frag", strip_all_query=True) == "/api/play"
    assert (
        config_backup._strip_url_secrets(
            "/api/play?id=1&other=2&token=drop#frag",
            allowed_query_keys=frozenset({"id"}),
        )
        == "/api/play?id=1"
    )


def test_f01_owned_files_utf8_lf_zero_bom_and_zero_privacy_hits() -> None:
    needles = privacy_gate.words()
    for path in (REPO_ROOT / "cozone" / "core" / "config_backup.py", Path(__file__).resolve()):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path.name}"
        assert b"\r\n" not in raw and b"\r" not in raw, f"CR/CRLF forbidden in {path.name}"
        assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), f"Privacy hit in {path.name}"
