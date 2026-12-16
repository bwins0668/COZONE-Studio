"""v1.17 R13 unit tests: live-playable 24-genre seed pool, live chart blending,
neutral audiophile branding, and Smart Radio unplayable circuit-breaker.
"""
from __future__ import annotations

import pathlib
import re

from cozone.core.free_music_hub import FreeMusicTrack
from cozone.core.music_recommender import (
    ALL_24_GENRE_IDS,
    CandidateTrack,
    MusicRecommender,
    MusicSmartRecommender,
    get_builtin_24genre_seed_pool,
    is_spam_track,
    mark_track_unplayable as mark_recommender_track_unplayable,
)
from cozone.core.music_smart_radio import (
    MODE_AUDIOPHILE_STAGE_FM,
    MODE_DAILY_MIX_30,
    MODE_PERSONAL_RADAR_FM,
    RADIO_MODE_SPECS,
    RadioTrack,
    SmartHiFiRadioController,
    SmartRadioSession,
    clear_session_unplayable_tracks,
    describe_mode,
    get_builtin_radio_seed_pool,
    get_session_unplayable_tracks,
    mark_track_unplayable as mark_radio_track_unplayable,
)
from tests.test_v091_copy_guard import HYPE, OLD_NAME

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_BANNED_HARDWARE_RE = re.compile(r"HD\s*490|490\s*PRO|HD490|TA-?22|xDuoo", re.IGNORECASE)


def _sample_live_chart_tracks() -> list[FreeMusicTrack | dict]:
    return [
        FreeMusicTrack(
            track_id="wy:186016",
            source="wy",
            rid="186016",
            title="晴天",
            artist="周杰伦",
            album="叶惠美",
            duration_s=269,
            cover_url="https://p1.music.126.net/live_qingtian.jpg",
            source_label="网易云",
            quality_hint="FLAC",
        ),
        FreeMusicTrack(
            track_id="wy:1974443814",
            source="wy",
            rid="1974443814",
            title="Ditto",
            artist="NewJeans",
            album="OMG",
            duration_s=185,
            cover_url="https://p1.music.126.net/live_ditto.jpg",
            source_label="网易云",
            quality_hint="Hi-Res 24/96",
        ),
        {
            "source": "kw",
            "rid": "228908",
            "title": "孤勇者",
            "artist": "陈奕迅",
            "album": "孤勇者",
            "duration_s": 256,
            "cover_url": "https://img1.kuwo.cn/star/albumcover/500/live_guyongzhe.jpg",
            "quality_hint": "FLAC",
            "genre_id": "cpop",
        },
        {
            "source": "wy",
            "rid": "1407551413",
            "title": "Blinding Lights",
            "artist": "The Weeknd",
            "album": "After Hours",
            "duration_s": 200,
            "cover_url": "https://p1.music.126.net/live_blinding.jpg",
            "quality_hint": "Hi-Res 24/96",
            "genre_id": "western_pop",
        },
        {
            "source": "kw",
            "rid": "7632329",
            "title": "起风了",
            "artist": "买辣椒也用券",
            "album": "起风了",
            "duration_s": 325,
            "cover_url": "https://img1.kuwo.cn/star/albumcover/500/live_qifengle.jpg",
            "quality_hint": "FLAC",
            "genre_id": "cpop",
        },
        FreeMusicTrack(
            track_id="wy:413812448",
            source="wy",
            rid="413812448",
            title="大鱼",
            artist="周深",
            album="大鱼海棠",
            duration_s=313,
            cover_url="https://p1.music.126.net/live_dayu.jpg",
            source_label="网易云",
            quality_hint="Hi-Res 24/96",
        ),
    ]


def test_zero_hardware_model_branding_in_recommender_and_smart_radio():
    rec_src = (_ROOT / "cozone" / "core" / "music_recommender.py").read_text(encoding="utf-8")
    radio_src = (_ROOT / "cozone" / "core" / "music_smart_radio.py").read_text(encoding="utf-8")

    assert _BANNED_HARDWARE_RE.search(rec_src) is None
    assert _BANNED_HARDWARE_RE.search(radio_src) is None
    assert OLD_NAME.search(rec_src) is None
    assert OLD_NAME.search(radio_src) is None

    # Station key stays backward compatible while display title uses universal audiophile copy.
    spec = RADIO_MODE_SPECS[MODE_AUDIOPHILE_STAGE_FM]
    assert MODE_AUDIOPHILE_STAGE_FM == "audiophile_stage_fm"
    assert spec["mode_id"] == "audiophile_stage_fm"
    assert spec["title_zh"] == "高解析宽声场试音电台"
    described = describe_mode("audiophile_stage_fm")
    assert described["title_zh"] == "高解析宽声场试音电台"
    assert _BANNED_HARDWARE_RE.search(described["title_zh"]) is None
    assert _BANNED_HARDWARE_RE.search(described["subtitle_zh"]) is None
    assert HYPE.search(described["title_zh"]) is None
    assert HYPE.search(described["subtitle_zh"]) is None

    # Every built-in radio seed reason tag must be free of hardware model names and hype.
    for track in get_builtin_radio_seed_pool():
        assert _BANNED_HARDWARE_RE.search(track.title) is None
        assert _BANNED_HARDWARE_RE.search(track.reason_tag) is None
        assert HYPE.search(track.reason_tag) is None
        assert len(track.reason_tag) <= 14

    # Runtime recommender outputs also emit zero banned hardware strings.
    rec = MusicRecommender(seed=2026)
    for hw_boost in (True, False):
        items = rec.recommend_for_you(limit=24, hifi_hardware_boost=hw_boost, seed=2026)
        assert len(items) == 24
        for item in items:
            assert _BANNED_HARDWARE_RE.search(item.reason_tag) is None
            assert HYPE.search(item.reason_tag) is None
            assert 1 <= len(item.reason_tag) <= 14


def test_all_24_genre_seeds_are_searchable_studio_sources_with_zero_ia_hires():
    seeds = get_builtin_24genre_seed_pool()
    assert len(seeds) >= 96
    assert {c.genre_id for c in seeds} == set(ALL_24_GENRE_IDS)

    for cand in seeds:
        assert isinstance(cand, CandidateTrack)
        assert cand.source != "ia_hires", f"Dead ia_hires source remained on {cand.track_id}: {cand.title}"
        assert cand.source in {"wy", "kw", "qq"}, f"Unexpected non-studio source {cand.source!r} on {cand.track_id}"
        assert cand.title and cand.title == cand.title.strip()
        assert cand.artist and cand.artist == cand.artist.strip()
        assert cand.album and cand.album == cand.album.strip()
        assert cand.duration_s > 60
        assert not is_spam_track(cand.title, cand.artist, cand.album, cand.duration_s)
        assert "Soundboard" not in cand.title
        assert "（琵琶独奏）" not in cand.title
        assert "（交响重编版）" not in cand.title

        # Each seed must convert cleanly into a playable FreeMusicTrack descriptor.
        ftr = FreeMusicTrack(
            track_id=cand.track_id,
            source=cand.source,
            rid=cand.rid,
            title=cand.title,
            artist=cand.artist,
            album=cand.album,
            duration_s=cand.duration_s,
            cover_url=cand.cover_url,
            quality_hint=cand.quality_hint,
        )
        assert ftr.source in {"wy", "kw", "qq"}
        assert ftr.title and ftr.artist

    # Combined smart radio seed pool must also have zero ia_hires entries.
    radio_pool = get_builtin_radio_seed_pool()
    assert len(radio_pool) >= 144
    assert all(t.source != "ia_hires" for t in radio_pool)
    assert all(t.source in {"wy", "kw", "qq"} for t in radio_pool)


def test_ingest_live_chart_candidates_noop_validation_and_blending():
    assert MusicRecommender is MusicSmartRecommender
    rec = MusicRecommender(seed=42)

    # Empty / None input is a safe no-op.
    assert rec.ingest_live_chart_candidates([]) == 0
    assert rec.ingest_live_chart_candidates(None) == 0
    assert rec.list_live_chart_candidates() == []

    # Reject malformed, synthetic seed_*, dead ia_hires, and spam items while ingesting valid live tracks.
    mixed_input = [
        None,
        "bad-entry",
        {"title": "", "artist": "X", "source": "wy", "rid": "12345"},
        {"title": "Missing Rid", "artist": "X", "source": "wy", "rid": ""},
        {"title": "Fake Seed", "artist": "X", "source": "wy", "rid": "seed_cpop_01"},
        {"title": "Dead Archive", "artist": "X", "source": "ia_hires", "rid": "ia_999"},
        {"title": "晴天 (原版伴奏)", "artist": "周杰伦", "source": "wy", "rid": "999999", "cover_url": "https://img/x.jpg"},
        *_sample_live_chart_tracks(),
    ]
    count = rec.ingest_live_chart_candidates(mixed_input)
    assert count == 6
    stored = rec.list_live_chart_candidates()
    assert len(stored) == 6
    assert all(isinstance(c, CandidateTrack) for c in stored)
    assert all(c.rid and not c.rid.startswith("seed_") for c in stored)
    assert all(c.cover_url.startswith("https://") for c in stored)
    assert any(c.track_id == "kw:228908" for c in stored)

    # Idempotent re-ingestion returns 0.
    assert rec.ingest_live_chart_candidates(_sample_live_chart_tracks()) == 0

    # Cold-start recommend_for_you blends live chart tracks (real rid + cover_url) alongside 24-genre seeds.
    blended = rec.recommend_for_you(limit=12, seed=42)
    assert len(blended) == 12
    live_ids = {c.track_id for c in stored}
    live_hits = [it for it in blended if it.track_id in live_ids]
    seed_hits = [it for it in blended if it.track_id.startswith("seed:")]
    assert len(live_hits) >= 2, f"Expected live chart tracks blended into For You, got {[it.track_id for it in blended]}"
    assert len(seed_hits) >= 4, f"Expected 24-genre seeds alongside live tracks, got {[it.track_id for it in blended]}"
    assert all(it.cover_url.startswith("https://") for it in live_hits)

    # Live chart track ("晴天" / "周杰伦") supersedes its coverless synthetic seed duplicate.
    qingtian_items = [it for it in blended if it.title == "晴天" and it.artist == "周杰伦"]
    assert len(qingtian_items) <= 1
    if qingtian_items:
        assert qingtian_items[0].track_id == "wy:186016"
        assert qingtian_items[0].cover_url == "https://p1.music.126.net/live_qingtian.jpg"

    # Also verify explicit recommend(get_builtin_24genre_seed_pool(), ...) (PageMusic call pattern) blends live charts.
    page_music_style = rec.recommend(
        get_builtin_24genre_seed_pool(),
        limit=18,
        seed=42,
        include_builtin_fallback=True,
    )
    assert len(page_music_style) == 18
    assert any(it.track_id in live_ids for it in page_music_style)
    assert any(it.track_id.startswith("seed:") for it in page_music_style)

    # Focus-genre mode still filters strictly by target genre (no off-genre live chart leaks).
    jazz_focus = rec.recommend_for_you(limit=4, focus_genre_id="jazz_blues", seed=42)
    assert len(jazz_focus) == 4
    assert all(it.genre_id == "jazz_blues" for it in jazz_focus)

    # Warm-user taste alignment stays intact while live tracks still blend via matching core or exploration.
    warm_taste = {"genre_affinity": {"jazz_blues": 1.0, "cpop": 0.6}, "disliked_tracks": {"wy:186016"}}
    warm_items = rec.recommend_for_you(taste=warm_taste, limit=12, exclude_track_ids={"kw:228908"}, seed=42)
    assert len(warm_items) == 12
    warm_ids = {it.track_id for it in warm_items}
    assert "wy:186016" not in warm_ids  # disliked live track strictly excluded
    assert "kw:228908" not in warm_ids  # excluded live track strictly excluded
    assert any(it.genre_id == "jazz_blues" for it in warm_items)
    assert any(it.track_id in live_ids for it in warm_items)


def test_recommender_unplayable_circuit_breaker_excludes_tracks_for_session():
    rec = MusicRecommender(seed=7)
    rec.ingest_live_chart_candidates(_sample_live_chart_tracks())

    before = rec.recommend_for_you(limit=12, seed=7)
    bad_live = next(it for it in before if it.track_id.startswith(("wy:", "kw:")))
    bad_seed = next(it for it in before if it.track_id.startswith("seed:"))

    rec.mark_track_unplayable(bad_live.track_id)
    mark_recommender_track_unplayable(rec, bad_seed.track_id)
    # Also verify marking by raw rid excludes the corresponding live chart track.
    rec.mark_track_unplayable("1974443814")
    assert rec.is_track_unplayable(bad_live.track_id)
    assert rec.is_track_unplayable(bad_seed.track_id)
    assert rec.is_track_unplayable("wy:1974443814")
    assert bad_live.track_id not in {c.track_id for c in rec.list_live_chart_candidates()}
    assert "wy:1974443814" not in {c.track_id for c in rec.list_live_chart_candidates()}

    # Re-ingesting the failed live track must not resurrect it during the same session.
    rec.ingest_live_chart_candidates(_sample_live_chart_tracks())
    assert bad_live.track_id not in {c.track_id for c in rec.list_live_chart_candidates()}
    assert "wy:1974443814" not in {c.track_id for c in rec.list_live_chart_candidates()}

    for seed in (7, 8, 9):
        after = rec.recommend_for_you(limit=18, seed=seed)
        after_ids = {it.track_id for it in after}
        assert bad_live.track_id not in after_ids
        assert bad_seed.track_id not in after_ids
        assert "wy:1974443814" not in after_ids


def test_smart_radio_mark_track_unplayable_circuit_breaker_prevents_failure_loops():
    assert SmartRadioSession is SmartHiFiRadioController

    # 1. Immediately removes queued unplayable track, clears prefetch, refills lookahead, and never repeats.
    prefetched_calls: list[str] = []

    def resolver(track: RadioTrack, quality: str):
        prefetched_calls.append(track.track_id)
        return {"url": f"https://stream.example/{track.track_id}.flac", "quality": quality}

    session = SmartRadioSession(window_size=6, prefetch_ahead=2, prefetch_resolver=resolver)
    try:
        initial = session.start_mode(MODE_PERSONAL_RADAR_FM, quality="hires")
        assert len(initial) == 6
        assert session.wait_for_prefetch(timeout=2.0) is True

        broken_upcoming = initial[0]
        assert session.get_prefetched(broken_upcoming.track_id) is not None

        session.mark_track_unplayable(broken_upcoming.track_id)
        assert session.is_track_unplayable(broken_upcoming.track_id)
        assert broken_upcoming.track_id in session.unplayable_track_ids
        assert session.get_prefetched(broken_upcoming.track_id) is None

        # Lookahead buffer is immediately purged and replenished back to window_size=6.
        after_upcoming = session.peek_upcoming(6)
        assert len(after_upcoming) == 6
        assert broken_upcoming.track_id not in {t.track_id for t in after_upcoming}

        # Advance 35 tracks -> broken track must never appear.
        played = []
        for _ in range(35):
            tr = session.next_track()
            assert tr is not None
            played.append(tr.track_id)
        assert broken_upcoming.track_id not in played

        # Switching modes keeps unplayable tracks excluded for the entire session.
        also_broken = played[0]
        mark_radio_track_unplayable(session, also_broken)
        stage_queue = session.start_mode(MODE_AUDIOPHILE_STAGE_FM, quality="hires")
        assert broken_upcoming.track_id not in {t.track_id for t in stage_queue}
        assert also_broken not in {t.track_id for t in stage_queue}

        # Daily 30 Mix also excludes unplayable tracks for the rest of the session.
        daily = session.daily_mix_tracks(date_key="2026-12-16", limit=30)
        daily_ids = {t.track_id for t in daily}
        assert broken_upcoming.track_id not in daily_ids
        assert also_broken not in daily_ids

        session.start_mode(MODE_DAILY_MIX_30, date_key="2026-12-16")
        daily_first = session.peek_upcoming(6)[0]
        session.mark_track_unplayable(daily_first.track_id)
        assert daily_first.track_id not in {t.track_id for t in session.peek_upcoming(6)}
        assert daily_first.track_id not in {t.track_id for t in session.daily_mix_tracks(date_key="2026-12-16", limit=30)}
    finally:
        session.shutdown()


def test_smart_radio_circuit_breaker_stops_cleanly_when_provider_loops_dead_tracks():
    dead_track = RadioTrack(
        track_id="wy:dead_404",
        title="Broken Stream",
        artist="Dead Artist",
        genre_id="cpop",
        source="wy",
        rid="dead_404",
        quality_hint="FLAC",
    )
    good_track = RadioTrack(
        track_id="wy:good_200",
        title="Working Stream",
        artist="Live Artist",
        genre_id="cpop",
        source="wy",
        rid="good_200",
        quality_hint="FLAC",
    )

    # Misbehaving provider that always returns the dead track even when excluded.
    def looping_provider(mode_id, exclude_ids, suppressed, needed):
        return [dead_track, good_track]

    session = SmartRadioSession(
        window_size=2,
        candidate_provider=looping_provider,
        allow_builtin_fallback=False,
    )
    try:
        session.start_mode(MODE_PERSONAL_RADAR_FM, quality="hires")
        session.mark_track_unplayable(dead_track.track_id)

        upcoming = session.peek_upcoming(4)
        assert all(t.track_id != dead_track.track_id for t in upcoming)

        first = session.next_track()
        assert first is not None and first.track_id == good_track.track_id

        # Once all remaining tracks are played or unplayable, next_track returns None (zero loop).
        assert session.next_track() is None
    finally:
        session.shutdown()

    # Module-level standalone session helper records and clears cleanly without leaking.
    clear_session_unplayable_tracks()
    mark_radio_track_unplayable("wy:standalone_dead")
    assert "wy:standalone_dead" in get_session_unplayable_tracks()
    clear_session_unplayable_tracks()
    assert "wy:standalone_dead" not in get_session_unplayable_tracks()
