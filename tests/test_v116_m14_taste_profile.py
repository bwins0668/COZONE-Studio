"""Unit & resilience tests for COZONE v1.16 M14 Local Behavioral Ledger & Taste Profile Store."""
from __future__ import annotations

import gc
import json
import math
from pathlib import Path
import shutil
import sqlite3
import threading
import time

import pytest

from cozone.core.music_library_store import LocalMusicTrack, MusicLibraryStore
from cozone.core.music_taste_profile import (
    ACOUSTIC_DIM_NAMES,
    ALL_24_GENRE_IDS,
    BANDIT_PRIOR_ALPHA,
    BANDIT_PRIOR_BETA,
    DEFAULT_ACOUSTIC_PROFILE,
    EVENT_WEIGHTS,
    LONG_TIMESCALE_WEIGHT,
    SHORT_TIMESCALE_WEIGHT,
    TASTE_SUMMARY_SCHEMA,
    TAU_LONG_DAYS,
    TAU_SHORT_DAYS,
    TasteProfileStore,
    UserTasteSnapshot,
    classify_play_event,
    dual_timescale_decay,
)


def _make_local_track(tmp_dir: Path, idx: int = 1, *, title: str = "月光奏鸣曲", artist: str = "Martha Argerich") -> LocalMusicTrack:
    return LocalMusicTrack(
        id=f"loc_{idx:03d}",
        path=str((tmp_dir / f"secret_folder_{idx}" / f"{artist} - {title}.flac").resolve()),
        title=title,
        artist=artist,
        album="Hi-Res Archive",
        codec="flac",
        sample_rate=96000,
        bit_depth=24,
        bitrate=2_304_000,
        duration_sec=240.0,
        size_bytes=52_000_000,
        mtime_ns=1_700_000_000_000_000_000 + idx,
        lossless=True,
    )


# 1. Schema compatibility & WAL mode
def test_schema_adds_four_taste_tables_without_breaking_music_library(tmp_path: Path) -> None:
    db_path = tmp_path / "music_library.db"
    lib = MusicLibraryStore(db_path)
    try:
        assert lib._conn is not None
        assert str(lib._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"

        tables = {
            str(r[0])
            for r in lib._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        expected_existing = {
            "music_folders",
            "music_tracks",
            "music_prefs",
            "music_favorites",
            "music_cue_tracks",
            "user_playlists",
            "user_playlist_tracks",
        }
        expected_new = {
            "music_taste_events",
            "music_genre_bandit_stats",
            "music_disliked_entities",
            "music_cooccurrence",
        }
        assert expected_existing.issubset(tables)
        assert expected_new.issubset(tables)

        # Verify exact column sets on all 4 new tables
        def _cols(tbl: str) -> list[str]:
            return [str(r[1]) for r in lib._conn.execute(f"PRAGMA table_info({tbl})").fetchall()]

        assert _cols("music_taste_events") == [
            "id", "track_id", "title", "artist", "album", "genre_ids",
            "event_type", "played_ms", "duration_ms", "quality_tier", "weight", "created_at",
        ]
        assert _cols("music_genre_bandit_stats") == [
            "genre_id", "alpha", "beta", "exposures", "updated_at",
        ]
        assert _cols("music_disliked_entities") == [
            "entity_key", "entity_type", "reason", "created_at",
        ]
        assert _cols("music_cooccurrence") == [
            "seed_key", "neighbor_key", "weight", "updated_at",
        ]

        # Existing CRUD remains 100% functional
        trk = _make_local_track(tmp_path, 1)
        lib.upsert_track(trk)
        assert lib.get_track(trk.id) is not None
        assert lib.toggle_favorite_track({"track_id": "qq:fav1", "title": "火花", "artist": "LAWA"}) is True
        pl = lib.create_playlist("夜间无损")
        assert lib.add_track_to_playlist(pl["id"], {"track_id": "qq:fav1", "title": "火花"}) is True
        lib.set_preferred_quality("hires")
        assert lib.get_preferred_quality() == "hires"
    finally:
        lib.close()


# 2. Event weight classification: complete vs partial vs brief vs fast_skip & canonical weights
def test_event_weight_classification_and_fast_skip_boundaries(tmp_path: Path) -> None:
    assert classify_play_event(170_000, 200_000) == ("play_complete", 2.2)
    assert classify_play_event(200_000, 200_000) == ("play_complete", 2.2)
    assert classify_play_event(100_000, 200_000) == ("play_partial", 0.8)
    assert classify_play_event(80_000, 200_000) == ("play_partial", 0.8)
    assert classify_play_event(8_000, 200_000) == ("fast_skip", -1.8)
    assert classify_play_event(19_999, 200_000) == ("fast_skip", -1.8)

    # Not fast_skip when played_ms >= 20_000 OR ratio >= 0.20
    ev_long_symphony, w_sym = classify_play_event(25_000, 300_000)
    assert ev_long_symphony != "fast_skip" and w_sym > 0.0
    ev_short_clip, w_clip = classify_play_event(15_000, 60_000)
    assert ev_short_clip != "fast_skip" and w_clip > 0.0

    # Canonical explicit weights
    assert EVENT_WEIGHTS == {
        "favorite": 4.0,
        "local_import": 3.5,
        "replay": 3.0,
        "play_complete": 2.2,
        "play_partial": 0.8,
        "search_click": 1.5,
        "fast_skip": -1.8,
        "dislike": -6.0,
    }

    with TasteProfileStore(tmp_path / "music_library.db") as store:
        t0 = 1_750_000_000.0
        r_comp = store.record_play_event(
            "qq:comp", title="Symphony No.9", artist="Karajan", genre_ids=["classical"],
            played_ms=190_000, duration_ms=200_000, quality_tier="hires", created_at=t0,
        )
        r_skip = store.record_play_event(
            "qq:skip", title="Club Loop", artist="SkipDJ", genre_ids=["hiphop"],
            played_ms=5_000, duration_ms=200_000, quality_tier="standard", created_at=t0,
        )
        assert r_comp["event_type"] == "play_complete" and r_comp["weight"] == pytest.approx(2.2)
        assert r_skip["event_type"] == "fast_skip" and r_skip["weight"] == pytest.approx(-1.8)

        snap = store.compute_taste_snapshot(now_ts=t0)
        assert snap.genre_affinity["classical"] > 0.0
        assert snap.genre_affinity["hiphop"] < 0.0
        assert snap.genre_affinity["classical"] > abs(snap.genre_affinity["hiphop"])


# 3. Ordering across favorite / local_import / replay / play_complete / search_click / play_partial
def test_positive_event_weight_hierarchy_and_case_folded_artists(tmp_path: Path) -> None:
    t0 = 1_750_000_000.0
    with TasteProfileStore(tmp_path / "music_library.db") as store:
        store.record_play_event("t1", title="Song A", artist="LAWA", genre_ids=["cpop"], event_type="favorite", created_at=t0)
        store.record_play_event("t2", title="Song B", artist="Artist2", genre_ids=["classical"], event_type="local_import", created_at=t0)
        store.record_play_event("t3", title="Song C", artist="Artist3", genre_ids=["jazz_blues"], event_type="replay", created_at=t0)
        store.record_play_event("t4", title="Song D", artist="Artist4", genre_ids=["indie"], event_type="play_complete", created_at=t0)
        store.record_play_event("t5", title="Song E", artist="Artist5", genre_ids=["jpop"], event_type="search_click", created_at=t0)
        store.record_play_event("t6", title="Song F", artist="Artist6", genre_ids=["kpop"], event_type="play_partial", created_at=t0)
        # Case-variant repeat for LAWA should fold into one artist entry
        store.record_play_event("t7", title="Song A2", artist="  lawa ", genre_ids=["cpop"], event_type="play_partial", created_at=t0 + 1.0)

        snap = store.compute_taste_snapshot(now_ts=t0 + 2.0)
        ga = snap.genre_affinity
        assert ga["cpop"] > ga["classical"] > ga["jazz_blues"] > ga["indie"] > ga["jpop"] > ga["kpop"] > 0.0
        lawa_keys = [k for k in snap.artist_affinity if k.lower() == "lawa"]
        assert len(lawa_keys) == 1
        assert snap.artist_affinity[lawa_keys[0]] > snap.artist_affinity["Artist2"]


# 4. Dislike (-6.0), idempotency & undo_dislike restoration
def test_dislike_and_undo_dislike_restores_taste_and_bandit(tmp_path: Path) -> None:
    t0 = 1_750_000_000.0
    with TasteProfileStore(tmp_path / "music_library.db") as store:
        store.record_play_event(
            "qq:good", title="Kind of Blue", artist="Miles Davis", genre_ids=["jazz_blues"],
            event_type="play_complete", created_at=t0,
        )
        before = store.compute_taste_snapshot(now_ts=t0)
        alpha_before, beta_before = before.bandit_posteriors["jazz_blues"]
        assert alpha_before > BANDIT_PRIOR_ALPHA
        assert beta_before == pytest.approx(BANDIT_PRIOR_BETA)

        # Dislike a track (and test idempotent second dislike call)
        res1 = store.record_dislike("qq:bad", artist="NoiseArtist", genre_id="jazz_blues", created_at=t0)
        res2 = store.record_dislike("qq:bad", artist="NoiseArtist", genre_id="jazz_blues", created_at=t0 + 1.0)
        assert res1["weight"] == pytest.approx(-6.0)
        assert res1["track_disliked"] is True and res2["track_disliked"] is True

        disliked = store.compute_taste_snapshot(now_ts=t0 + 2.0)
        assert "qq:bad" in disliked.disliked_tracks
        assert disliked.genre_affinity["jazz_blues"] < 0.0
        _, beta_after = disliked.bandit_posteriors["jazz_blues"]
        assert beta_after > beta_before
        # Idempotent double-dislike did not double-stack beta
        assert beta_after == pytest.approx(BANDIT_PRIOR_BETA + 2.7, abs=1e-4)

        # Undo dislike restores clean positive state & rolls back beta
        assert store.undo_dislike("qq:bad") is True
        assert store.undo_dislike("qq:bad") is False

        restored = store.compute_taste_snapshot(now_ts=t0 + 3.0)
        assert "qq:bad" not in restored.disliked_tracks
        assert restored.genre_affinity["jazz_blues"] > 0.0
        assert restored.bandit_posteriors["jazz_blues"][1] == pytest.approx(BANDIT_PRIOR_BETA, abs=1e-4)


# 5. Artist dislike (explicit + auto-escalation at 2 distinct tracks + auto-lift on undo)
def test_artist_dislike_explicit_and_auto_escalation(tmp_path: Path) -> None:
    t0 = 1_750_000_000.0
    with TasteProfileStore(tmp_path / "music_library.db") as store:
        # 1st track dislike does not yet auto-ban artist
        store.record_dislike("qq:a1", artist="SpamMC", genre_id="hiphop", created_at=t0)
        s1 = store.compute_taste_snapshot(now_ts=t0)
        assert "qq:a1" in s1.disliked_tracks
        assert "SpamMC" not in s1.disliked_artists

        # 2nd distinct track by same artist auto-escalates artist to disliked_artists
        store.record_dislike("qq:a2", artist="SpamMC", genre_id="hiphop", created_at=t0 + 5.0)
        s2 = store.compute_taste_snapshot(now_ts=t0 + 5.0)
        assert {"qq:a1", "qq:a2"}.issubset(s2.disliked_tracks)
        assert "SpamMC" in s2.disliked_artists

        # Undoing one track lifts auto-escalated artist block
        assert store.undo_dislike("qq:a2") is True
        s3 = store.compute_taste_snapshot(now_ts=t0 + 10.0)
        assert "qq:a2" not in s3.disliked_tracks
        assert "SpamMC" not in s3.disliked_artists

        # Explicit artist-only dislike stays until undone
        store.record_dislike("", artist="RingtoneKing", genre_id="hiphop", created_at=t0 + 12.0)
        s4 = store.compute_taste_snapshot(now_ts=t0 + 12.0)
        assert "RingtoneKing" in s4.disliked_artists
        assert store.undo_dislike("", artist="RingtoneKing") is True
        s5 = store.compute_taste_snapshot(now_ts=t0 + 13.0)
        assert "RingtoneKing" not in s5.disliked_artists


# 6. Dual-timescale exponential decay math (14d short 65% + 180d long 35%)
def test_dual_timescale_exponential_decay_exact_math(tmp_path: Path) -> None:
    assert TAU_SHORT_DAYS == 14.0
    assert TAU_LONG_DAYS == 180.0
    assert SHORT_TIMESCALE_WEIGHT == pytest.approx(0.65)
    assert LONG_TIMESCALE_WEIGHT == pytest.approx(0.35)

    assert dual_timescale_decay(0.0) == pytest.approx(1.0)
    assert dual_timescale_decay(-5.0) == pytest.approx(1.0)  # Clock skew clamped
    d14 = 0.65 * math.exp(-1.0) + 0.35 * math.exp(-14.0 / 180.0)
    d60 = 0.65 * math.exp(-60.0 / 14.0) + 0.35 * math.exp(-60.0 / 180.0)
    d180 = 0.65 * math.exp(-180.0 / 14.0) + 0.35 * math.exp(-1.0)
    assert dual_timescale_decay(14.0) == pytest.approx(d14, rel=1e-9)
    assert dual_timescale_decay(60.0) == pytest.approx(d60, rel=1e-9)
    assert dual_timescale_decay(180.0) == pytest.approx(d180, rel=1e-9)
    assert d180 > 0.12  # Long-term memory retains >12% after 180 days

    now = 1_800_000_000.0
    day = 86400.0
    with TasteProfileStore(tmp_path / "music_library.db") as store:
        # Equal +2.2 play_complete weights at 0d, 14d, 60d, 180d ago
        store.record_play_event("t_0d", title="Now", artist="A0", genre_ids=["cpop"], event_type="play_complete", created_at=now)
        store.record_play_event("t_14d", title="2W", artist="A14", genre_ids=["jazz_blues"], event_type="play_complete", created_at=now - 14 * day)
        store.record_play_event("t_60d", title="2M", artist="A60", genre_ids=["rock_metal"], event_type="play_complete", created_at=now - 60 * day)
        store.record_play_event("t_180d", title="6M", artist="A180", genre_ids=["classical"], event_type="play_complete", created_at=now - 180 * day)

        snap = store.compute_taste_snapshot(now_ts=now)
        ga = snap.genre_affinity
        assert ga["jazz_blues"] / ga["cpop"] == pytest.approx(d14, rel=1e-4)
        assert ga["rock_metal"] / ga["cpop"] == pytest.approx(d60, rel=1e-4)
        assert ga["classical"] / ga["cpop"] == pytest.approx(d180, rel=1e-4)
        assert ga["cpop"] > ga["jazz_blues"] > ga["rock_metal"] > ga["classical"] > 0.0


# 7. Thompson Sampling Beta bandit posteriors across all 24 genres
def test_thompson_bandit_alpha_beta_updates_and_all_24_priors(tmp_path: Path) -> None:
    t0 = 1_750_000_000.0
    with TasteProfileStore(tmp_path / "music_library.db") as store:
        snap0 = store.compute_taste_snapshot(now_ts=t0)
        assert len(snap0.bandit_posteriors) == 24
        for gid in ALL_24_GENRE_IDS:
            assert snap0.bandit_posteriors[gid] == (BANDIT_PRIOR_ALPHA, BANDIT_PRIOR_BETA)

        # Positive rewards raise alpha; fast_skip raises beta; multi-genre splits mass cleanly
        store.record_play_event("g1", title="Aria", artist="Artist", genre_ids=["classical"], event_type="favorite", created_at=t0)
        store.record_play_event("g2", title="SkipMe", artist="Artist", genre_ids=["podcast"], event_type="fast_skip", created_at=t0)
        store.record_play_event("g3", title="Hybrid", artist="Artist", genre_ids=["cpop", "indie"], event_type="play_complete", created_at=t0)

        snap1 = store.compute_taste_snapshot(now_ts=t0)
        a_cl, b_cl = snap1.bandit_posteriors["classical"]
        assert a_cl == pytest.approx(BANDIT_PRIOR_ALPHA + 1.8, abs=1e-4)
        assert b_cl == pytest.approx(BANDIT_PRIOR_BETA, abs=1e-4)

        a_pod, b_pod = snap1.bandit_posteriors["podcast"]
        assert a_pod == pytest.approx(BANDIT_PRIOR_ALPHA, abs=1e-4)
        assert b_pod == pytest.approx(BANDIT_PRIOR_BETA + 0.81, abs=1e-4)

        # Multi-genre split: primary gets 65%, secondary gets 35% of +0.99
        a_cp, _ = snap1.bandit_posteriors["cpop"]
        a_in, _ = snap1.bandit_posteriors["indie"]
        assert (a_cp - BANDIT_PRIOR_ALPHA) + (a_in - BANDIT_PRIOR_ALPHA) == pytest.approx(0.99, abs=1e-3)
        assert a_cp > a_in > BANDIT_PRIOR_ALPHA


# 8. Co-occurrence session recording & neighbor querying
def test_cooccurrence_session_sliding_window_and_accumulation(tmp_path: Path) -> None:
    t0 = 1_750_000_000.0
    with TasteProfileStore(tmp_path / "music_library.db") as store:
        # Consecutive duplicate 't2', 't2' collapses; single-track session is a no-op
        assert store.record_cooccurrence_session(["t1"], now_ts=t0) == 0
        edges = store.record_cooccurrence_session(["t1", "t2", "t2", "t3", "t4"], window=2, base_weight=1.0, now_ts=t0)
        assert edges > 0

        neigh_t1 = store.get_cooccurrence_neighbors("t1")
        # t2 is distance 1 (+1.0), t3 is distance 2 (+0.5), t4 is outside window=2
        assert neigh_t1["t2"] == pytest.approx(1.0)
        assert neigh_t1["t3"] == pytest.approx(0.5)
        assert "t4" not in neigh_t1
        assert "t1" not in neigh_t1

        # Symmetric edge check
        neigh_t2 = store.get_cooccurrence_neighbors("t2")
        assert neigh_t2["t1"] == pytest.approx(1.0)
        assert neigh_t2["t3"] == pytest.approx(1.0)

        # Second session accumulates weight
        store.record_cooccurrence_session(["t1", "t3"], window=2, base_weight=1.0, now_ts=t0 + 60.0)
        neigh_t1_after = store.get_cooccurrence_neighbors(["t1"])
        assert neigh_t1_after["t3"] == pytest.approx(1.5)
        assert neigh_t1_after["t2"] == pytest.approx(1.0)


# 9. Cold-start snapshot & pinned_genres override
def test_cold_start_snapshot_and_pinned_genres(tmp_path: Path) -> None:
    with TasteProfileStore(tmp_path / "music_library.db") as store:
        snap_cold = store.compute_taste_snapshot()
        assert isinstance(snap_cold, UserTasteSnapshot)
        assert snap_cold.cold_start is True
        assert snap_cold.event_count == 0
        assert snap_cold.genre_affinity == {}
        assert snap_cold.artist_affinity == {}
        assert snap_cold.acoustic_profile == DEFAULT_ACOUSTIC_PROFILE
        assert len(snap_cold.acoustic_profile) == 8

        # Pinned genres boost genre_affinity & shape acoustic_profile without faking events
        snap_pinned = store.compute_taste_snapshot(pinned_genres=["classical", "audiophile_vocal"])
        assert snap_pinned.cold_start is True
        assert snap_pinned.genre_affinity["classical"] > 0.0
        assert snap_pinned.genre_affinity["audiophile_vocal"] > 0.0
        assert snap_pinned.acoustic_profile[7] > 0.90  # hires_priority high for classical + audiophile vocal


# 10. Cold-start bootstrap from LAWA - 火花 + favorites + search + local tracks (zero config mutation)
def test_cold_start_bootstrap_from_lawa_huohua_and_favorites_readonly_config(tmp_path: Path) -> None:
    # Simulate an existing user config file on disk and ensure bootstrap NEVER modifies it
    cfg_path = tmp_path / "music_last_session.json"
    last_session = {
        "schema": 1,
        "active_index": 0,
        "play_mode": "loop",
        "queue": [
            {
                "title": "火花",
                "artist": "LAWA",
                "album": "火花",
                "source": "qq",
                "song_id": "003lawa_huohua",
                "duration_sec": 212,
                "quality_tier": "lossless",
            },
            {
                "title": "晴天",
                "artist": "周杰伦",
                "album": "叶惠美",
                "source": "qq",
                "song_id": "002jay_qingtian",
                "duration_sec": 269,
            },
        ],
    }
    raw_cfg = json.dumps(last_session, ensure_ascii=False, indent=2)
    cfg_path.write_text(raw_cfg, encoding="utf-8")
    before_mtime = cfg_path.stat().st_mtime_ns

    favorites = [
        {"track_id": "qq:fav_caiqin", "title": "渡口", "artist": "蔡琴", "quality_tier": "hires"},
        {"track_id": "wy:fav_sakamoto", "title": "Merry Christmas Mr. Lawrence", "artist": "坂本龙一", "quality_tier": "hires"},
    ]
    search_queries = ["Bill Evans 爵士钢琴", "Hans Zimmer 交响"]
    local_tracks = [_make_local_track(tmp_path, 9, title="Chopin Nocturne", artist="Martha Argerich")]

    with TasteProfileStore(tmp_path / "music_library.db") as store:
        seeded = store.bootstrap_from_existing_state(
            last_session_dict=last_session,
            favorites=favorites,
            search_queries=search_queries,
            local_tracks=local_tracks,
        )
        assert seeded == 7

        # Idempotent on second call (force=False)
        assert store.bootstrap_from_existing_state(last_session_dict=last_session, favorites=favorites) == 0

        snap = store.compute_taste_snapshot()
        assert snap.cold_start is False
        assert snap.event_count == 7
        assert any(k.lower() == "lawa" for k in snap.artist_affinity)
        assert snap.artist_affinity.get("蔡琴", 0.0) > 0.0
        assert any("火花" in s and "LAWA" in s for s in snap.recent_seed_titles)
        assert "qq:003lawa_huohua" in snap.recent_track_ids
        assert "cpop" in snap.genre_affinity
        assert "audiophile_vocal" in snap.genre_affinity
        assert "jazz_blues" in snap.genre_affinity
        assert "chamber_solo" in snap.genre_affinity or "classical" in snap.genre_affinity

        # Session queue also seeded co-occurrence between 火花 and 晴天
        neigh = store.get_cooccurrence_neighbors("qq:003lawa_huohua")
        assert "qq:002jay_qingtian" in neigh and neigh["qq:002jay_qingtian"] > 0.0

    # User config file was never modified
    assert cfg_path.read_text(encoding="utf-8") == raw_cfg
    assert cfg_path.stat().st_mtime_ns == before_mtime


# 11. 8D Acoustic profile direction & Hi-Res priority boost
def test_acoustic_profile_8d_bounds_and_hires_shift(tmp_path: Path) -> None:
    t0 = 1_750_000_000.0
    with TasteProfileStore(tmp_path / "hifi.db") as store_hifi, TasteProfileStore(tmp_path / "pod.db") as store_pod:
        store_hifi.record_play_event(
            "h1", title="Mahler Symphony No.5", artist="Karajan", genre_ids=["classical"],
            event_type="play_complete", quality_tier="dsd", created_at=t0,
        )
        store_pod.record_play_event(
            "p1", title="Tech Talk Episode 1", artist="Host", genre_ids=["podcast"],
            event_type="play_complete", quality_tier="standard", created_at=t0,
        )
        snap_hifi = store_hifi.compute_taste_snapshot(now_ts=t0)
        snap_pod = store_pod.compute_taste_snapshot(now_ts=t0)

        assert len(snap_hifi.acoustic_profile) == len(ACOUSTIC_DIM_NAMES) == 8
        assert all(0.0 <= v <= 1.0 for v in snap_hifi.acoustic_profile)
        assert all(0.0 <= v <= 1.0 for v in snap_pod.acoustic_profile)

        # Classical DSD should strongly beat podcast on soundstage_width(1), instrumental_purity(3), dynamic_range(4), hires_priority(7)
        assert snap_hifi.acoustic_profile[1] > snap_pod.acoustic_profile[1] + 0.5
        assert snap_hifi.acoustic_profile[3] > snap_pod.acoustic_profile[3] + 0.5
        assert snap_hifi.acoustic_profile[4] > snap_pod.acoustic_profile[4] + 0.4
        assert snap_hifi.acoustic_profile[7] > snap_pod.acoustic_profile[7] + 0.5
        # Podcast should score higher on vocal_intimacy(0)
        assert snap_pod.acoustic_profile[0] > snap_hifi.acoustic_profile[0] + 0.5


# 12. Anonymized summary export privacy audit & import round-trip (M27 backup contract)
def test_export_anonymized_summary_zero_paths_zero_search_logs_and_import_roundtrip(tmp_path: Path) -> None:
    secret_path = r"C:\Users\PrivateAlice\SecretVault\Confidential_24bit.flac"
    secret_query = "private_user_token_9981 email@secret.local 爵士"
    secret_title = "UltraPrivateUnreleasedDemo_XY99"
    secret_artist = "SecretBedroomSinger_ZZ77"

    with TasteProfileStore(tmp_path / "src_music_library.db") as store:
        store.bootstrap_from_existing_state(
            last_session_dict={
                "queue": [
                    {
                        "title": secret_title,
                        "artist": secret_artist,
                        "local_path": secret_path,
                        "url": "https://cdn.example.invalid/stream?token=TOPSECRET",
                        "genre_ids": ["jazz_blues"],
                    }
                ]
            },
            search_queries=[secret_query],
            local_tracks=[
                {
                    "id": "loc_priv",
                    "path": secret_path,
                    "title": secret_title,
                    "artist": secret_artist,
                    "codec": "flac",
                    "bit_depth": 24,
                    "sample_rate": 96000,
                    "lossless": True,
                    "genre_ids": ["classical"],
                }
            ],
        )

        summary = store.export_anonymized_summary()
        assert summary["schema"] == TASTE_SUMMARY_SCHEMA
        assert set(summary.keys()) == {
            "schema", "genre_weights", "bandit_stats", "acoustic_vector",
            "acoustic_dims", "event_count", "cold_start",
        }
        assert len(summary["acoustic_vector"]) == 8
        assert all(gid in ALL_24_GENRE_IDS for gid in summary["genre_weights"])
        assert all(gid in ALL_24_GENRE_IDS for gid in summary["bandit_stats"])

        serialized = json.dumps(summary, ensure_ascii=False)
        for forbidden in (
            "PrivateAlice",
            "SecretVault",
            "Confidential_24bit",
            ".flac",
            "C:\\",
            "TOPSECRET",
            "private_user_token_9981",
            "email@secret.local",
            secret_title,
            secret_artist,
        ):
            assert forbidden not in serialized

    # Import into a fresh store restores bandit posteriors cleanly
    with TasteProfileStore(tmp_path / "dst_music_library.db") as dst:
        assert dst.import_anonymized_summary(summary) is True
        dst_snap = dst.compute_taste_snapshot()
        for gid, stats in summary["bandit_stats"].items():
            assert dst_snap.bandit_posteriors[gid][0] == pytest.approx(stats["alpha"], abs=1e-4)
            assert dst_snap.bandit_posteriors[gid][1] == pytest.approx(stats["beta"], abs=1e-4)
        # Reject invalid schema
        assert dst.import_anonymized_summary({"schema": "wrong.v0", "bandit_stats": {}}) is False


# 13. Shared MusicLibraryStore borrowing vs standalone db_path ownership
def test_shared_music_library_store_stays_open_after_taste_close(tmp_path: Path) -> None:
    db_path = tmp_path / "shared_music_library.db"
    lib = MusicLibraryStore(db_path)
    try:
        taste = TasteProfileStore(lib)
        taste.record_play_event("qq:shared1", title="火花", artist="LAWA", event_type="favorite")
        assert taste.compute_taste_snapshot().event_count == 1

        # Closing borrowed TasteProfileStore must NOT close the caller's MusicLibraryStore
        taste.close()
        with pytest.raises(RuntimeError, match="closed"):
            taste.compute_taste_snapshot()

        lib.set_preferred_quality("hires")
        assert lib.get_preferred_quality() == "hires"
    finally:
        lib.close()


# 14. Legacy music_library.db in-place non-breaking upgrade
def test_legacy_music_library_db_upgrades_additively_preserving_all_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_music_library.db"
    raw_conn = sqlite3.connect(str(db_path))
    try:
        raw_conn.execute("CREATE TABLE music_prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)").close()
        raw_conn.execute("INSERT INTO music_prefs VALUES ('preferred_quality_v086', 'hires', 1700000000.0)").close()
        raw_conn.execute("CREATE TABLE music_favorites (track_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL, favorited_at REAL NOT NULL)").close()
        raw_conn.execute(
            "INSERT INTO music_favorites VALUES ('qq:old1', ?, 1700000000.0)",
            (json.dumps({"track_id": "qq:old1", "title": "火花", "artist": "LAWA"}, ensure_ascii=False),),
        ).close()
        raw_conn.commit()
    finally:
        raw_conn.close()

    with TasteProfileStore(db_path) as taste:
        # Auto-bootstrap reads existing DB favorites when favorites=None
        seeded = taste.bootstrap_from_existing_state()
        assert seeded == 1
        snap = taste.compute_taste_snapshot()
        assert snap.cold_start is False
        assert any(k.lower() == "lawa" for k in snap.artist_affinity)

    lib = MusicLibraryStore(db_path)
    try:
        assert lib.get_preferred_quality() == "hires"
        assert lib.is_favorite("qq:old1") is True
    finally:
        lib.close()


# 15. Multi-threaded concurrent R/W across MusicLibraryStore & TasteProfileStore
def test_multithreaded_concurrent_rw_taste_and_library_zero_locked_errors(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent_music_library.db"
    lib = MusicLibraryStore(db_path)
    shared_taste = TasteProfileStore(lib)
    errors: list[tuple[int, str, str]] = []
    err_lock = threading.Lock()
    n_threads = 10
    barrier = threading.Barrier(n_threads, timeout=15.0)

    def _worker(tid: int) -> None:
        own_taste = TasteProfileStore(db_path) if tid % 2 == 1 else None
        ts = own_taste or shared_taste
        try:
            barrier.wait()
            for step in range(15):
                gid = ALL_24_GENRE_IDS[(tid + step) % len(ALL_24_GENRE_IDS)]
                ts.record_play_event(
                    f"trk_{tid}_{step}",
                    title=f"Track {step}",
                    artist=f"Artist {tid}",
                    genre_ids=[gid],
                    played_ms=180_000 if step % 3 != 0 else 4_000,
                    duration_ms=200_000,
                )
                if step % 4 == 0:
                    ts.record_cooccurrence_session([f"trk_{tid}_{step}", f"trk_{tid}_{step + 1}"])
                if step % 5 == 0:
                    _ = ts.compute_taste_snapshot()
                    lib.toggle_favorite_track({"track_id": f"fav_{step % 4}", "title": f"Fav {step}"})
        except BaseException as exc:  # noqa: BLE001
            with err_lock:
                errors.append((tid, type(exc).__name__, str(exc)))
        finally:
            if own_taste is not None:
                own_taste.close()

    try:
        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30.0)
            assert not t.is_alive()

        assert errors == []
        snap = shared_taste.compute_taste_snapshot()
        assert snap.event_count == n_threads * 15
    finally:
        shared_taste.close()
        lib.close()


# 16. Windows gc.disable() deterministic close + unlink + shutil.rmtree hygiene
def test_windows_gc_disable_deterministic_close_and_rmtree(tmp_path: Path) -> None:
    work_dir = tmp_path / "win_taste_lock_dir"
    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "music_library.db"

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        store = TasteProfileStore(db_path)
        for i in range(6):
            store.record_play_event(
                f"win_t{i}",
                title=f"火花 {i}",
                artist="LAWA",
                genre_ids=["cpop", "indie"],
                played_ms=190_000,
                duration_ms=200_000,
                quality_tier="hires",
            )
        store.record_dislike("win_bad", artist="BadX", genre_id="hiphop")
        store.record_cooccurrence_session(["win_t0", "win_t1", "win_t2"])
        _ = store.compute_taste_snapshot()
        _ = store.export_anonymized_summary()

        assert db_path.is_file()
        # Idempotent deterministic close without GC
        store.close()
        store.close()

        db_path.unlink()
        assert not db_path.exists()
        assert not Path(f"{db_path}-wal").exists()
        assert not Path(f"{db_path}-shm").exists()

        shutil.rmtree(work_dir)
        assert not work_dir.exists()
    finally:
        if was_enabled:
            gc.enable()
