"""v1.16 M16 unit tests: SmartHiFiRadioController, Daily 30 Mix, and 24-Genre Discovery Map."""
from __future__ import annotations

from dataclasses import dataclass
import re
import threading

import pytest

from cozone.core.aggregation_models import CatalogItem
from cozone.core.music_playlists import (
    GENRE_PLAYLIST_DISCOVERY_MAP,
    get_genre_discovery_seeds,
    parse_ref,
)
from cozone.core.music_smart_radio import (
    ALL_24_GENRE_IDS,
    MODE_AUDIOPHILE_STAGE_FM,
    MODE_DAILY_MIX_30,
    MODE_PERSONAL_RADAR_FM,
    RADIO_MODE_SPECS,
    RadioTrack,
    SmartHiFiRadioController,
    describe_mode,
    get_builtin_radio_seed_pool,
    is_lossless_quality,
)

EXPECTED_24_GENRES: tuple[str, ...] = (
    "cpop",
    "cantopop",
    "western_pop",
    "jpop",
    "kpop",
    "indie",
    "classical",
    "jazz_blues",
    "audiophile_vocal",
    "new_age_ambient",
    "chamber_solo",
    "live_soundboard",
    "rock_metal",
    "folk_acoustic",
    "rnb_soul",
    "hiphop",
    "edm_synthwave",
    "city_pop_funk",
    "guofeng_folk",
    "gufeng_opera",
    "ost_score",
    "acg_anime",
    "game_ost",
    "podcast",
)

HYPE_RE = re.compile(
    r"极致|极速|高定|奢华|无缝|智能|一键|全新|沉浸|旗舰|专业级|影院级|主机级|赋能|打造|秒播|秒开|"
    r"丝滑|焕新|强大|轻松|畅享|畅听|闭环|顺手|无感|投喂|母带馆|剧院舞台"
)


def _make_track(
    tid: str,
    title: str,
    artist: str,
    *,
    genre_id: str = "cpop",
    sub_genre: str = "",
    mood: str = "",
    quality_hint: str = "FLAC",
    hifi_stage_score: float = 0.70,
) -> RadioTrack:
    return RadioTrack(
        track_id=tid,
        title=title,
        artist=artist,
        genre_id=genre_id,
        sub_genre=sub_genre,
        mood=mood,
        quality_hint=quality_hint,
        hifi_stage_score=hifi_stage_score,
        duration_s=210,
    )


def test_genre_playlist_discovery_map_covers_all_24_genres():
    assert len(GENRE_PLAYLIST_DISCOVERY_MAP) == 24
    assert set(GENRE_PLAYLIST_DISCOVERY_MAP.keys()) == set(EXPECTED_24_GENRES)
    assert set(ALL_24_GENRE_IDS) == set(EXPECTED_24_GENRES)

    for gid in EXPECTED_24_GENRES:
        entry = GENRE_PLAYLIST_DISCOVERY_MAP[gid]
        assert entry["genre_id"] == gid
        assert isinstance(entry["title_zh"], str) and entry["title_zh"].strip()
        netease_refs = entry["netease_playlists"]
        qq_tops = entry["qq_toplists"]
        seeds = entry["search_seeds"]
        assert isinstance(netease_refs, tuple) and len(netease_refs) >= 1
        for ref in netease_refs:
            source, kind, identifier = parse_ref(ref)
            assert source == "wy" and kind == "playlist" and identifier.isdigit()
        assert isinstance(qq_tops, tuple) and len(qq_tops) >= 1
        assert all(isinstance(top_id, int) and top_id > 0 for top_id in qq_tops)
        assert isinstance(seeds, tuple) and len(seeds) >= 4
        assert all(isinstance(q, str) and q.strip() for q in seeds)

        copied = get_genre_discovery_seeds(gid)
        assert copied is not None and copied["genre_id"] == gid

    assert get_genre_discovery_seeds("unknown_genre_xyz") is None


def test_personal_radar_fm_endless_refill_without_repeats():
    ctrl = SmartHiFiRadioController(window_size=6)
    try:
        initial = ctrl.start_mode(MODE_PERSONAL_RADAR_FM, quality="hires")
        assert len(initial) == 6
        assert len(ctrl.peek_upcoming(6)) == 6
        assert len(ctrl.peek_upcoming(3)) == 3

        played_ids: list[str] = []
        for _ in range(45):
            track = ctrl.next_track()
            assert track is not None
            played_ids.append(track.track_id)
            assert len(ctrl.peek_upcoming(6)) == 6

        assert len(played_ids) == 45
        assert len(set(played_ids)) == 45
        # Ensure upcoming lookahead does not repeat already-played tracks
        upcoming_ids = {t.track_id for t in ctrl.peek_upcoming(6)}
        assert upcoming_ids.isdisjoint(set(played_ids))
    finally:
        ctrl.shutdown()


def test_personal_radar_fm_dynamic_candidate_provider_refill():
    batch_counter = {"n": 0}

    def provider(mode_id, exclude_ids, suppressed, needed):
        assert mode_id == MODE_PERSONAL_RADAR_FM
        batch_counter["n"] += 1
        b = batch_counter["n"]
        return [
            _make_track(
                f"dyn:{b}:{i}",
                f"Dynamic Track {b}-{i}",
                f"Artist {b}-{i}",
                genre_id=EXPECTED_24_GENRES[(b * 7 + i) % 24],
                sub_genre=f"sg_{(b + i) % 5}",
                quality_hint="Hi-Res 24/96",
            )
            for i in range(max(8, needed))
        ]

    ctrl = SmartHiFiRadioController(
        window_size=6,
        candidate_provider=provider,
        allow_builtin_fallback=False,
    )
    try:
        ctrl.start_mode(MODE_PERSONAL_RADAR_FM, quality="hires")
        seen: list[str] = []
        for _ in range(28):
            t = ctrl.next_track()
            assert t is not None
            assert t.track_id.startswith("dyn:")
            seen.append(t.track_id)
            assert len(ctrl.peek_upcoming(6)) == 6
        assert len(set(seen)) == 28
        assert batch_counter["n"] >= 3
    finally:
        ctrl.shutdown()


def test_daily_mix_30_date_key_determinism_and_lossless_priority():
    c1 = SmartHiFiRadioController()
    c2 = SmartHiFiRadioController()
    try:
        mix_a1 = c1.daily_mix_tracks(date_key="2026-12-16", limit=30)
        mix_a2 = c1.daily_mix_tracks(date_key="2026-12-16", limit=30)
        mix_a3 = c2.daily_mix_tracks(date_key="2026-12-16", limit=30)
        mix_next_day = c1.daily_mix_tracks(date_key="2026-12-17", limit=30)

        assert len(mix_a1) == 30
        assert len({t.track_id for t in mix_a1}) == 30
        assert [t.track_id for t in mix_a1] == [t.track_id for t in mix_a2]
        assert [t.track_id for t in mix_a1] == [t.track_id for t in mix_a3]
        assert [t.track_id for t in mix_a1] != [t.track_id for t in mix_next_day]

        # Lossless priority: built-in lossless/Hi-Res tracks dominate over 320k podcast tracks
        lossless_count = sum(1 for t in mix_a1 if is_lossless_quality(t.quality_hint))
        assert lossless_count >= 28

        # Artist diversity cap: max 2 per artist
        artist_counts: dict[str, int] = {}
        for t in mix_a1:
            artist_counts[t.artist] = artist_counts.get(t.artist, 0) + 1
        assert max(artist_counts.values()) <= 2
    finally:
        c1.shutdown()
        c2.shutdown()


def test_daily_mix_30_manual_refresh_override():
    ctrl = SmartHiFiRadioController()
    try:
        original = ctrl.daily_mix_tracks(date_key="2026-12-16", limit=30)
        refreshed_1 = ctrl.daily_mix_tracks(date_key="2026-12-16", limit=30, refresh=True)
        persisted_after_refresh = ctrl.daily_mix_tracks(date_key="2026-12-16", limit=30)
        refreshed_2 = ctrl.refresh_daily_mix(date_key="2026-12-16", limit=30)

        orig_ids = [t.track_id for t in original]
        ref1_ids = [t.track_id for t in refreshed_1]
        persisted_ids = [t.track_id for t in persisted_after_refresh]
        ref2_ids = [t.track_id for t in refreshed_2]

        assert len(ref1_ids) == 30 and len(set(ref1_ids)) == 30
        assert ref1_ids != orig_ids
        assert set(ref1_ids) != set(orig_ids)
        assert persisted_ids == ref1_ids
        assert ref2_ids != ref1_ids
    finally:
        ctrl.shutdown()


def test_daily_mix_30_start_mode_streams_daily_list():
    ctrl = SmartHiFiRadioController(window_size=6)
    try:
        expected = ctrl.daily_mix_tracks(date_key="2026-12-16", limit=30)
        ctrl.start_mode(MODE_DAILY_MIX_30, date_key="2026-12-16", quality="hires")
        assert [t.track_id for t in ctrl.peek_upcoming(6)] == [t.track_id for t in expected[:6]]

        streamed = []
        for _ in range(30):
            t = ctrl.next_track()
            assert t is not None
            streamed.append(t.track_id)
        assert streamed == [t.track_id for t in expected]
        assert ctrl.next_track() is None
    finally:
        ctrl.shutdown()


def test_all_24_genre_radios_and_invalid_mode_rejection():
    ctrl = SmartHiFiRadioController(window_size=6)
    try:
        for gid in EXPECTED_24_GENRES:
            mode = f"genre_radio:{gid}"
            meta = describe_mode(mode)
            assert meta["genre_id"] == gid
            assert meta["discovery_seeds"]["genre_id"] == gid
            upcoming = ctrl.start_mode(mode)
            assert len(upcoming) == 6
            assert all(t.genre_id == gid for t in upcoming)

        with pytest.raises(ValueError):
            ctrl.start_mode("genre_radio:not_a_real_genre")
        with pytest.raises(ValueError):
            ctrl.start_mode("unknown_mode_xyz")
    finally:
        ctrl.shutdown()


def test_audiophile_stage_fm_prioritizes_wide_stage_lossless_recordings():
    mixed_pool = [
        _make_track(f"mp3:{i}", f"LoFi Pop {i}", f"Popper {i}", genre_id="cpop", quality_hint="128k MP3", hifi_stage_score=0.30)
        for i in range(10)
    ] + [
        _make_track(
            f"stage:{i}",
            f"Master Hall {i}",
            f"Orchestra {i}",
            genre_id="classical" if i % 2 == 0 else "jazz_blues",
            sub_genre="symphony" if i % 2 == 0 else "piano_trio",
            quality_hint="Master 24/192" if i % 2 == 0 else "DSD64",
            hifi_stage_score=0.95,
        )
        for i in range(8)
    ]

    ctrl = SmartHiFiRadioController(window_size=6, allow_builtin_fallback=False)
    try:
        ctrl.start_mode(MODE_AUDIOPHILE_STAGE_FM, candidates=mixed_pool, quality="hires")
        upcoming = ctrl.peek_upcoming(6)
        assert len(upcoming) == 6
        assert all(t.track_id.startswith("stage:") for t in upcoming)
        assert all(is_lossless_quality(t.quality_hint) and t.hifi_stage_score >= 0.90 for t in upcoming)
    finally:
        ctrl.shutdown()


def test_two_consecutive_fast_skips_in_same_subgenre_trigger_immediate_pivot():
    events: list[dict] = []
    # Give high quality to dubstep so dubstep initially dominates the top of the lookahead queue.
    candidates = [
        _make_track(
            f"dub:{i}",
            f"Dubstep Drop {i}",
            f"BassDJ {i}",
            genre_id="edm_synthwave",
            sub_genre="dubstep",
            mood="intense",
            quality_hint="Master 24/192",
            hifi_stage_score=0.95,
        )
        for i in range(8)
    ] + [
        _make_track(
            f"jazz:{i}",
            f"Midnight Trio {i}",
            f"Jazz Quartet {i}",
            genre_id="jazz_blues",
            sub_genre="cool_jazz",
            mood="relaxed",
            quality_hint="FLAC",
            hifi_stage_score=0.80,
        )
        for i in range(8)
    ]

    ctrl = SmartHiFiRadioController(
        window_size=6,
        taste_callback=events.append,
        allow_builtin_fallback=False,
    )
    try:
        ctrl.start_mode(MODE_PERSONAL_RADAR_FM, candidates=candidates, quality="hires")
        # Before skipping, top tracks are dubstep
        assert all(t.sub_genre == "dubstep" for t in ctrl.peek_upcoming(6))

        first = ctrl.next_track()
        assert first is not None and first.sub_genre == "dubstep"
        res1 = ctrl.report_feedback(first.track_id, "skip", played_ms=5_000, duration_ms=210_000)
        assert res1["fast_skip"] is True
        assert res1["pivot_triggered"] is False
        assert res1["consecutive_skips"] == 1
        assert any(e["track_id"] == first.track_id and e["weight"] < 0 for e in events)

        second = ctrl.next_track()
        assert second is not None and second.sub_genre == "dubstep"
        res2 = ctrl.report_feedback(second.track_id, "skip", played_ms=12_000, duration_ms=210_000)
        assert res2["fast_skip"] is True
        assert res2["pivot_triggered"] is True
        assert res2["pivoted_bucket"] == "sub:dubstep"
        assert res2["removed_from_queue"] >= 1
        assert "sub:dubstep" in ctrl.suppressed_buckets
        assert ctrl.pivot_count == 1

        # Upcoming lookahead queue immediately pivoted completely away from dubstep!
        pivoted_upcoming = ctrl.peek_upcoming(6)
        assert len(pivoted_upcoming) == 6
        assert all(t.sub_genre != "dubstep" for t in pivoted_upcoming)
        assert all(t.sub_genre == "cool_jazz" for t in pivoted_upcoming)

        # Taste callback received negative feedback for fast skips + pivot event
        assert any(e["event_type"] == "skip_pivot" and e["pivot_triggered"] and e["weight"] < 0 for e in events)
    finally:
        ctrl.shutdown()


def test_two_consecutive_fast_skips_same_mood_across_subgenres_triggers_pivot():
    events: list[dict] = []
    candidates = [
        _make_track("m1", "Heavy 1", "Band A", genre_id="rock_metal", sub_genre="thrash_metal", mood="aggressive", quality_hint="Master 24/192", hifi_stage_score=0.98),
        _make_track("m2", "Hard 2", "DJ B", genre_id="edm_synthwave", sub_genre="hardstyle", mood="aggressive", quality_hint="Master 24/192", hifi_stage_score=0.97),
        _make_track("m3", "Punk 3", "Band C", genre_id="rock_metal", sub_genre="hardcore_punk", mood="aggressive", quality_hint="Master 24/192", hifi_stage_score=0.96),
    ] + [
        _make_track(f"calm:{i}", f"Piano {i}", f"Pianist {i}", genre_id="new_age_ambient", sub_genre="piano_healing", mood="calm", quality_hint="FLAC", hifi_stage_score=0.80)
        for i in range(6)
    ]

    ctrl = SmartHiFiRadioController(window_size=6, taste_callback=events.append, allow_builtin_fallback=False)
    try:
        ctrl.start_mode(MODE_PERSONAL_RADAR_FM, candidates=candidates)
        t1 = ctrl.next_track()
        t2 = ctrl.next_track()
        assert t1 is not None and t2 is not None
        assert t1.sub_genre != t2.sub_genre and t1.mood == t2.mood == "aggressive"

        r1 = ctrl.report_feedback(t1.track_id, "skip", played_ms=3_000, duration_ms=180_000)
        assert r1["pivot_triggered"] is False
        r2 = ctrl.report_feedback(t2.track_id, "skip", played_ms=4_500, duration_ms=180_000)
        assert r2["pivot_triggered"] is True
        assert "mood:aggressive" in ctrl.suppressed_buckets

        upcoming = ctrl.peek_upcoming(6)
        assert len(upcoming) == 6
        assert all(t.mood != "aggressive" for t in upcoming)
    finally:
        ctrl.shutdown()


def test_late_skip_or_completion_or_different_subgenre_does_not_pivot():
    candidates = [
        _make_track(f"a:{i}", f"A{i}", f"ArtistA{i}", genre_id="rock_metal", sub_genre="prog_rock", mood="spacious", quality_hint="Master 24/192", hifi_stage_score=0.95)
        for i in range(6)
    ] + [
        _make_track(f"b:{i}", f"B{i}", f"ArtistB{i}", genre_id="folk_acoustic", sub_genre="cn_folk", mood="warm", quality_hint="FLAC", hifi_stage_score=0.80)
        for i in range(6)
    ]
    ctrl = SmartHiFiRadioController(window_size=6, allow_builtin_fallback=False)
    try:
        ctrl.start_mode(MODE_PERSONAL_RADAR_FM, candidates=candidates)
        t1 = ctrl.next_track()
        t2 = ctrl.next_track()
        t3 = ctrl.next_track()
        assert t1 and t2 and t3

        # Fast-skip t1 (< 20s)
        r1 = ctrl.report_feedback(t1.track_id, "skip", played_ms=8_000, duration_ms=200_000)
        assert r1["fast_skip"] is True and r1["pivot_triggered"] is False

        # Late skip t2 (>= 20s) resets streak
        r2 = ctrl.report_feedback(t2.track_id, "skip", played_ms=25_000, duration_ms=200_000)
        assert r2["fast_skip"] is False and r2["pivot_triggered"] is False and r2["consecutive_skips"] == 0

        # Fast-skip t3 starts fresh streak of 1 -> still no pivot!
        r3 = ctrl.report_feedback(t3.track_id, "skip", played_ms=7_000, duration_ms=200_000)
        assert r3["fast_skip"] is True and r3["pivot_triggered"] is False and r3["consecutive_skips"] == 1
        assert ctrl.pivot_count == 0

        # Different sub-genre fast-skip resets streak to new bucket -> no pivot!
        b0 = candidates[6]
        r4 = ctrl.report_feedback(b0.track_id, "skip", played_ms=4_000, duration_ms=200_000)
        assert r4["fast_skip"] is True and r4["pivot_triggered"] is False and r4["consecutive_skips"] == 1
        assert ctrl.pivot_count == 0
    finally:
        ctrl.shutdown()


def test_dislike_and_replace_for_queued_current_and_daily_mix():
    events: list[dict] = []
    ctrl = SmartHiFiRadioController(window_size=6, taste_callback=events.append)
    try:
        ctrl.start_mode(MODE_PERSONAL_RADAR_FM, quality="hires")
        before_queue = ctrl.peek_upcoming(6)
        target_queued = before_queue[2]

        replacement = ctrl.dislike_and_replace(target_queued.track_id)
        assert replacement is not None
        assert replacement.track_id != target_queued.track_id
        assert target_queued.track_id in ctrl.disliked_track_ids

        after_queue = ctrl.peek_upcoming(6)
        assert len(after_queue) == 6
        assert target_queued.track_id not in {t.track_id for t in after_queue}
        assert after_queue[2].track_id == replacement.track_id
        assert any(e["track_id"] == target_queued.track_id and e["event_type"] == "dislike" and e["weight"] <= -6.0 for e in events)

        # Disliking currently playing track immediately advances to a new replacement
        playing = ctrl.next_track()
        assert playing is not None
        next_playing = ctrl.dislike_and_replace(playing.track_id)
        assert next_playing is not None
        assert next_playing.track_id != playing.track_id
        assert ctrl.current_track is not None and ctrl.current_track.track_id == next_playing.track_id

        # Disliked tracks never appear in Daily 30 Mix either
        daily = ctrl.daily_mix_tracks(date_key="2026-12-16", limit=30)
        daily_ids = {t.track_id for t in daily}
        assert target_queued.track_id not in daily_ids
        assert playing.track_id not in daily_ids
    finally:
        ctrl.shutdown()


def test_background_prefetch_resolves_next_2_tracks_and_slides():
    resolved_calls: list[tuple[str, str]] = []
    call_lock = threading.Lock()

    def resolver(track: RadioTrack, quality: str):
        with call_lock:
            resolved_calls.append((track.track_id, quality))
        return {"url": f"https://stream.example/{track.track_id}.{quality}.flac", "quality": quality}

    ctrl = SmartHiFiRadioController(window_size=6, prefetch_ahead=2, prefetch_resolver=resolver)
    try:
        ctrl.start_mode(MODE_PERSONAL_RADAR_FM, quality="hires")
        assert ctrl.wait_for_prefetch(timeout=3.0) is True

        upcoming = ctrl.peek_upcoming(6)
        assert len(upcoming) == 6
        with call_lock:
            assert len(resolved_calls) == 2
            assert set(resolved_calls) == {(upcoming[0].track_id, "hires"), (upcoming[1].track_id, "hires")}
        assert ctrl.get_prefetched(upcoming[0].track_id)["quality"] == "hires"
        assert ctrl.get_prefetched(upcoming[1].track_id)["quality"] == "hires"
        assert ctrl.get_prefetched(upcoming[2].track_id) is None

        # Advancing by 1 keeps upcoming[1] cached and prefetches newly promoted upcoming[2]
        popped = ctrl.next_track()
        assert popped is not None and popped.track_id == upcoming[0].track_id
        assert ctrl.wait_for_prefetch(timeout=3.0) is True

        new_upcoming = ctrl.peek_upcoming(6)
        assert new_upcoming[0].track_id == upcoming[1].track_id
        assert new_upcoming[1].track_id == upcoming[2].track_id
        with call_lock:
            assert len(resolved_calls) == 3
            assert resolved_calls[2] == (upcoming[2].track_id, "hires")
        assert ctrl.get_prefetched(upcoming[2].track_id) is not None
    finally:
        ctrl.shutdown()


def test_background_prefetch_cancellation_safe_on_mode_switch():
    mode_a_started = threading.Event()
    release_mode_a = threading.Event()
    mode_a_ids: set[str] = set()

    def slow_resolver(track: RadioTrack, quality: str):
        if track.track_id in mode_a_ids:
            mode_a_started.set()
            release_mode_a.wait(timeout=3.0)
            return {"stale": True, "track_id": track.track_id}
        return {"stale": False, "track_id": track.track_id, "quality": quality}

    mode_a_candidates = [
        _make_track(f"modeA:{i}", f"A Song {i}", f"Artist {i}", genre_id="hiphop", quality_hint="FLAC")
        for i in range(6)
    ]
    mode_b_candidates = [
        _make_track(f"modeB:{i}", f"B Symphony {i}", f"Orch {i}", genre_id="classical", quality_hint="Master 24/192", hifi_stage_score=0.96)
        for i in range(6)
    ]
    mode_a_ids.update(t.track_id for t in mode_a_candidates)

    ctrl = SmartHiFiRadioController(window_size=6, prefetch_ahead=2, prefetch_resolver=slow_resolver, allow_builtin_fallback=False)
    try:
        ctrl.start_mode(MODE_PERSONAL_RADAR_FM, candidates=mode_a_candidates, quality="lossless")
        assert mode_a_started.wait(timeout=2.0)

        # Switch mode while mode A's prefetch is still blocked in flight
        ctrl.start_mode(MODE_AUDIOPHILE_STAGE_FM, candidates=mode_b_candidates, quality="hires")
        release_mode_a.set()
        assert ctrl.wait_for_prefetch(timeout=3.0) is True

        # Old mode's stale results must be discarded; new mode's next 2 tracks must be cached
        for old_id in mode_a_ids:
            assert ctrl.get_prefetched(old_id) is None
        new_upcoming = ctrl.peek_upcoming(2)
        assert len(new_upcoming) == 2
        for t in new_upcoming:
            cached = ctrl.get_prefetched(t.track_id)
            assert cached is not None and cached["stale"] is False and cached["quality"] == "hires"
    finally:
        release_mode_a.set()
        ctrl.shutdown()


def test_background_prefetch_clean_shutdown_and_error_resilience():
    entered = threading.Event()
    release = threading.Event()

    def flaky_resolver(track: RadioTrack, quality: str):
        entered.set()
        if track.track_id.endswith(":0"):
            release.wait(timeout=0.15)
            return {"ok": True}
        raise RuntimeError("simulated transient network failure")

    candidates = [
        _make_track(f"shut:{i}", f"Track {i}", f"Artist {i}", genre_id="cpop", quality_hint="FLAC")
        for i in range(6)
    ]
    ctrl = SmartHiFiRadioController(window_size=6, prefetch_ahead=2, prefetch_resolver=flaky_resolver, allow_builtin_fallback=False)
    ctrl.start_mode(MODE_PERSONAL_RADAR_FM, candidates=candidates, quality="hires")
    entered.wait(timeout=1.0)
    release.set()

    # Shutdown must complete cleanly without deadlock and be idempotent
    ctrl.shutdown()
    ctrl.shutdown()
    assert ctrl.is_shutdown is True
    assert ctrl.peek_upcoming(3) == []
    assert ctrl.next_track() is None
    with pytest.raises(RuntimeError):
        ctrl.start_mode(MODE_PERSONAL_RADAR_FM)


def test_duck_typed_catalog_item_dict_and_spam_filtering():
    items = [
        CatalogItem(
            "qing_wy",
            "1001",
            "music",
            "渡口",
            creators=("蔡琴",),
            album="民歌蔡琴",
            duration=198.0,
            formats=("FLAC", "MP3"),
        ),
        {
            "track_id": "qq:2002",
            "title": "So What",
            "artist": "Miles Davis",
            "genre_id": "jazz_blues",
            "sub_genre": "modal_jazz",
            "quality_hint": "Master 24/192",
            "duration_ms": 562_000,
        },
        # Spam items must be filtered out automatically
        {"track_id": "spam:1", "title": "渡口 铃声 车载", "artist": "杂锦", "genre_id": "audiophile_vocal"},
        {"track_id": "spam:2", "title": "晴天 伴奏", "artist": "伴奏网", "genre_id": "cpop"},
    ]
    ctrl = SmartHiFiRadioController(window_size=6, allow_builtin_fallback=False)
    try:
        queued = ctrl.start_mode(MODE_PERSONAL_RADAR_FM, candidates=items, quality="hires")
        assert len(queued) == 2
        by_id = {t.track_id: t for t in queued}
        assert "qing_wy:1001" in by_id
        assert by_id["qing_wy:1001"].genre_id == "audiophile_vocal"
        assert by_id["qing_wy:1001"].artist == "蔡琴"
        assert isinstance(by_id["qing_wy:1001"].payload, CatalogItem)
        assert "qq:2002" in by_id and by_id["qq:2002"].duration_s == 562
    finally:
        ctrl.shutdown()


def test_taste_snapshot_affinity_and_taste_store_forwarding():
    @dataclass
    class FakeTasteSnapshot:
        genre_affinity: dict[str, float]
        artist_affinity: dict[str, float]
        disliked_tracks: frozenset[str]
        disliked_artists: frozenset[str]

    class FakeTasteStore:
        def __init__(self) -> None:
            self.play_events: list[dict] = []
            self.dislikes: list[tuple[str, str, str]] = []

        def record_play_event(self, **kwargs) -> None:
            self.play_events.append(kwargs)

        def record_dislike(self, track_id: str, artist: str = "", genre_id: str = "") -> None:
            self.dislikes.append((track_id, artist, genre_id))

    store = FakeTasteStore()
    snapshot = FakeTasteSnapshot(
        genre_affinity={"edm_synthwave": 3.5},
        artist_affinity={"LAWA": 4.0},
        disliked_tracks=frozenset({"blocked:1"}),
        disliked_artists=frozenset(),
    )
    candidates = [
        _make_track("blocked:1", "Blocked", "LAWA", genre_id="edm_synthwave", quality_hint="Master 24/192"),
        _make_track("fav:1", "火花", "LAWA", genre_id="edm_synthwave", sub_genre="electronic_ambient", quality_hint="FLAC"),
        _make_track("other:1", "Generic Song", "Unknown", genre_id="cpop", quality_hint="FLAC"),
    ]
    ctrl = SmartHiFiRadioController(
        window_size=6,
        taste_snapshot=snapshot,
        taste_store=store,
        allow_builtin_fallback=False,
    )
    try:
        upcoming = ctrl.start_mode(MODE_PERSONAL_RADAR_FM, candidates=candidates)
        ids = [t.track_id for t in upcoming]
        assert "blocked:1" not in ids
        assert ids[0] == "fav:1"

        t = ctrl.next_track()
        assert t is not None and t.track_id == "fav:1"
        ctrl.report_feedback(t.track_id, "play_complete", played_ms=215_000, duration_ms=218_000)
        assert len(store.play_events) == 1 and store.play_events[0]["event_type"] == "play_complete"

        ctrl.dislike_and_replace("other:1")
        assert len(store.dislikes) == 1 and store.dislikes[0][0] == "other:1"
    finally:
        ctrl.shutdown()


def test_builtin_seed_pool_and_copy_guard_compliance():
    pool = get_builtin_radio_seed_pool()
    assert len(pool) >= 144
    covered_genres = {t.genre_id for t in pool}
    assert covered_genres == set(EXPECTED_24_GENRES)

    for entry in GENRE_PLAYLIST_DISCOVERY_MAP.values():
        assert not HYPE_RE.search(str(entry["title_zh"])), f"Banned hype word in {entry['title_zh']}"
    for spec in RADIO_MODE_SPECS.values():
        assert not HYPE_RE.search(spec["title_zh"])
        assert not HYPE_RE.search(spec["subtitle_zh"])
    for track in pool:
        assert len(track.reason_tag) <= 14, f"Reason tag too long: {track.reason_tag!r}"
        assert not HYPE_RE.search(track.reason_tag), f"Banned hype word in {track.reason_tag!r}"
