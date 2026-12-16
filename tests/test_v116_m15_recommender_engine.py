"""Unit tests for M15 hybrid smart music recommender engine."""
from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass
import math
import pathlib
import sys
import types

import pytest

from cozone.core.music_recommender import (
    ALL_24_GENRE_IDS,
    MusicSmartRecommender,
    RecommendationCandidate,
    RecommendedTrackItem,
    ScoreBreakdown,
    ScoringWeights,
    candidate_from_any,
    classify_hifi_tier,
    compute_hifi_purity_bonus,
    cosine_similarity_dicts,
    cosine_similarity_vectors,
    get_builtin_24genre_seed_pool,
    is_spam_track,
)
from tests.test_v091_copy_guard import BRAND, HYPE, OLD_NAME, text_literals


@dataclass
class _MockTasteSnapshot:
    genre_affinity: dict[str, float]
    acoustic_profile: tuple[float, ...] = ()
    artist_affinity: dict[str, float] = None  # type: ignore[assignment]
    bandit_posteriors: dict[str, tuple[float, float]] = None  # type: ignore[assignment]
    disliked_tracks: frozenset[str] = frozenset()
    disliked_artists: frozenset[str] = frozenset()
    recent_track_ids: tuple[str, ...] = ()
    recent_seed_titles: tuple[str, ...] = ()
    event_count: int = 10
    cold_start: bool = False

    def __post_init__(self) -> None:
        if self.artist_affinity is None:
            self.artist_affinity = {}
        if self.bandit_posteriors is None:
            self.bandit_posteriors = {}


def test_builtin_24genre_seed_pool_covers_all_24_genres_with_rich_metadata():
    pool = get_builtin_24genre_seed_pool()
    assert len(pool) >= 96
    genre_counts = Counter(c.genre_id for c in pool)
    assert set(genre_counts.keys()) == set(ALL_24_GENRE_IDS)
    assert len(genre_counts) == 24
    assert all(count >= 4 for count in genre_counts.values())

    track_ids = [c.track_id for c in pool]
    assert len(track_ids) == len(set(track_ids))

    for cand in pool:
        assert cand.title.strip()
        assert cand.artist.strip()
        assert cand.source in {"wy", "kw", "qq"}
        assert cand.source != "ia_hires"
        assert cand.acoustic_vector is not None and len(cand.acoustic_vector) == 8
        assert all(0.0 <= v <= 1.0 for v in cand.acoustic_vector)
        assert not is_spam_track(cand.title, cand.artist, cand.album, cand.duration_s)
        assert HYPE.search(cand.title) is None
        assert OLD_NAME.search(cand.title) is None

    jazz_only = get_builtin_24genre_seed_pool("jazz_blues")
    assert len(jazz_only) >= 4
    assert all(c.genre_id == "jazz_blues" for c in jazz_only)


def test_cosine_taste_alignment_ranks_matching_genre_and_acoustic_highest():
    rec = MusicSmartRecommender(hifi_hardware_boost=False, seed=7)
    taste = _MockTasteSnapshot(
        genre_affinity={"edm_synthwave": 1.0},
        acoustic_profile=(0.44, 0.82, 0.86, 0.52, 0.68, 0.82, 0.48, 0.74),
        bandit_posteriors={g: (2.0, 2.0) for g in ALL_24_GENRE_IDS},
    )
    candidates = [
        RecommendationCandidate("t_edm", "火花", "LAWA", quality_hint="FLAC", genre_id="edm_synthwave"),
        RecommendationCandidate("t_pod", "音频漫谈", "播客主播A", quality_hint="FLAC", genre_id="podcast"),
        RecommendationCandidate("t_opera", "青衣吟", "戏腔歌手A", quality_hint="FLAC", genre_id="gufeng_opera"),
        RecommendationCandidate("t_folk", "木吉他夜曲", "民谣歌手A", quality_hint="FLAC", genre_id="folk_acoustic"),
    ]
    ranked = rec.recommend(candidates, taste=taste, limit=4, exploration_ratio=0.0, seed=7)
    assert ranked[0].track_id == "t_edm"
    assert ranked[0].reason_tag == "延续常听电子氛围"

    bd_edm = rec.score_candidate(candidates[0], taste, thompson_by_genre={g: 0.5 for g in ALL_24_GENRE_IDS})
    bd_pod = rec.score_candidate(candidates[1], taste, thompson_by_genre={g: 0.5 for g in ALL_24_GENRE_IDS})
    assert bd_edm.taste_cosine > 0.95
    assert bd_edm.taste_cosine > bd_pod.taste_cosine + 0.55
    assert bd_edm.total_score > bd_pod.total_score


def test_acoustic_only_taste_alignment_works_without_genre_affinity():
    rec = MusicSmartRecommender(hifi_hardware_boost=False)
    # Acoustic profile targeting classical / orchestral wide soundstage & high DR.
    taste = _MockTasteSnapshot(
        genre_affinity={},
        acoustic_profile=(0.15, 0.98, 0.45, 0.98, 0.98, 0.36, 0.76, 0.98),
    )
    classical = RecommendationCandidate("c1", "Symphony No. 9", "Conductor A", quality_hint="FLAC", genre_id="classical")
    podcast = RecommendationCandidate("p1", "Talk Show", "Host A", quality_hint="FLAC", genre_id="podcast")
    fixed_ts = {g: 0.5 for g in ALL_24_GENRE_IDS}
    bd_c = rec.score_candidate(classical, taste, thompson_by_genre=fixed_ts)
    bd_p = rec.score_candidate(podcast, taste, thompson_by_genre=fixed_ts)
    assert bd_c.taste_cosine > bd_p.taste_cosine
    assert bd_c.total_score > bd_p.total_score


def test_hifi_purity_tier_scores_and_ranking_at_equal_taste():
    assert classify_hifi_tier("DSD128")[0] == pytest.approx(1.0)
    assert classify_hifi_tier("Master 24/192")[0] == pytest.approx(1.0)
    assert classify_hifi_tier("Hi-Res 24/96")[0] == pytest.approx(0.82)
    assert classify_hifi_tier("FLAC Lossless")[0] == pytest.approx(0.62)
    assert classify_hifi_tier("320k HQ")[0] == pytest.approx(0.20)
    assert classify_hifi_tier("128k MP3")[0] == pytest.approx(0.0)

    rec = MusicSmartRecommender(hifi_hardware_boost=True)
    taste = _MockTasteSnapshot(genre_affinity={"jazz_blues": 1.0})
    candidates = [
        RecommendationCandidate("q_128", "Blue Note 1", "Artist A", quality_hint="128k MP3", genre_id="jazz_blues"),
        RecommendationCandidate("q_320", "Blue Note 2", "Artist B", quality_hint="320k", genre_id="jazz_blues"),
        RecommendationCandidate("q_flac", "Blue Note 3", "Artist C", quality_hint="FLAC", genre_id="jazz_blues"),
        RecommendationCandidate("q_hires", "Blue Note 4", "Artist D", quality_hint="Hi-Res 24/96", genre_id="jazz_blues"),
        RecommendationCandidate("q_dsd", "Blue Note 5", "Artist E", quality_hint="DSD128", genre_id="jazz_blues"),
    ]
    ranked = rec.recommend(candidates, taste=taste, limit=5, exploration_ratio=0.0, seed=11)
    assert [item.track_id for item in ranked] == ["q_dsd", "q_hires", "q_flac", "q_320", "q_128"]
    assert ranked[0].score > ranked[1].score > ranked[2].score > ranked[3].score > ranked[4].score
    assert ranked[0].quality_badge == "DSD128"
    assert ranked[1].quality_badge == "Hi-Res 24/96"
    assert ranked[2].quality_badge == "FLAC"
    assert ranked[3].quality_badge == "320k"
    assert ranked[4].quality_badge == "128k"


def test_hifi_hardware_boost_rewards_wide_soundstage_high_dr_open_back_recordings():
    # Wide-soundstage classical Hi-Res recording gets wide-soundstage audiophile bonus.
    boosted_on, badge_on = compute_hifi_purity_bonus(
        "Hi-Res 24/96",
        genre_id="classical",
        title="Symphony No. 9 (Live)",
        hifi_hardware_boost=True,
    )
    boosted_off, badge_off = compute_hifi_purity_bonus(
        "Hi-Res 24/96",
        genre_id="classical",
        title="Symphony No. 9 (Live)",
        hifi_hardware_boost=False,
    )
    assert badge_on == badge_off == "Hi-Res 24/96"
    assert boosted_off == pytest.approx(0.82)
    assert boosted_on > boosted_off + 0.15

    # 128k lossy NEVER receives hardware boost even for classical live metadata.
    lossy_on, _ = compute_hifi_purity_bonus(
        "128k MP3",
        genre_id="classical",
        title="Symphony No. 9 (Live)",
        hifi_hardware_boost=True,
    )
    assert lossy_on == pytest.approx(0.0)

    # Compare wide-stage lossless vs narrow-stage lossless at equal resolution.
    wide_score, _ = compute_hifi_purity_bonus("Hi-Res 24/96", genre_id="live_soundboard", hifi_hardware_boost=True)
    narrow_score, _ = compute_hifi_purity_bonus("Hi-Res 24/96", genre_id="hiphop", hifi_hardware_boost=True)
    assert wide_score > narrow_score


def test_artist_affinity_and_cooccurrence_signals_boost_ranking():
    rec = MusicSmartRecommender(hifi_hardware_boost=False)
    taste = _MockTasteSnapshot(
        genre_affinity={"cpop": 0.9},
        artist_affinity={"周深": 6.0},
        recent_track_ids=("seed_prev_01",),
    )
    fav_artist = RecommendationCandidate("t_fav", "灯火里的中国", "周深 / 合唱团", quality_hint="FLAC", genre_id="cpop")
    cooc_track = RecommendationCandidate("t_cooc", "夜航星", "歌手乙", quality_hint="FLAC", genre_id="cpop")
    plain_track = RecommendationCandidate("t_plain", "普通情歌", "歌手丙", quality_hint="FLAC", genre_id="cpop")

    fixed_ts = {g: 0.5 for g in ALL_24_GENRE_IDS}
    cooc_graph = {"seed_prev_01": {"t_cooc": 0.9}}

    bd_fav = rec.score_candidate(fav_artist, taste, thompson_by_genre=fixed_ts, cooccurrence_graph=cooc_graph)
    bd_cooc = rec.score_candidate(cooc_track, taste, thompson_by_genre=fixed_ts, cooccurrence_graph=cooc_graph)
    bd_plain = rec.score_candidate(plain_track, taste, thompson_by_genre=fixed_ts, cooccurrence_graph=cooc_graph)

    assert bd_fav.artist_affinity == pytest.approx(1.0)
    assert bd_cooc.cooccur_score == pytest.approx(0.9)
    assert bd_fav.total_score > bd_plain.total_score
    assert bd_cooc.total_score > bd_plain.total_score
    assert rec.build_reason_tag(bd_fav, hifi_hardware_boost=False) == "常听歌手精选"
    assert rec.build_reason_tag(bd_cooc, hifi_hardware_boost=False) == "近期常听高度契合"


def test_dislike_hard_excludes_tracks_and_severely_suppresses_artists():
    rec = MusicSmartRecommender(seed=42)
    taste = _MockTasteSnapshot(
        genre_affinity={"cpop": 1.0},
        disliked_tracks=frozenset({"t_ban_id", "ban_rid"}),
        disliked_artists=frozenset({"拉黑歌手"}),
    )
    candidates = [
        RecommendationCandidate("t_ban_id", "不想听的歌", "周杰伦", quality_hint="DSD128", genre_id="cpop"),
        RecommendationCandidate("t_ban_rid_holder", "不想听2", "周深", rid="ban_rid", quality_hint="DSD128", genre_id="cpop"),
        RecommendationCandidate("t_ban_art", "神作母带", "拉黑歌手", quality_hint="DSD128", genre_id="cpop"),
        RecommendationCandidate("t_ok_1", "晴天", "周杰伦", quality_hint="FLAC", genre_id="cpop"),
        RecommendationCandidate("t_ok_2", "富士山下", "陈奕迅", quality_hint="FLAC", genre_id="cantopop"),
    ]
    ranked = rec.recommend(candidates, taste=taste, limit=2, seed=42)
    ids = [item.track_id for item in ranked]
    assert "t_ban_id" not in ids
    assert "t_ban_rid_holder" not in ids
    assert "t_ban_art" not in ids
    assert set(ids) == {"t_ok_1", "t_ok_2"}

    # Even if limit exceeds clean tracks, hard-disliked tracks NEVER appear,
    # while disliked artist is severely penalized and pushed to the very end.
    ranked_all = rec.recommend(candidates, taste=taste, limit=5, seed=42)
    all_ids = [item.track_id for item in ranked_all]
    assert "t_ban_id" not in all_ids
    assert "t_ban_rid_holder" not in all_ids
    assert all_ids[-1] == "t_ban_art"
    assert ranked_all[-1].score < 0.0


def test_recent_track_fatigue_suppresses_just_played_tracks():
    rec = MusicSmartRecommender(hifi_hardware_boost=False)
    taste = _MockTasteSnapshot(
        genre_affinity={"cpop": 1.0},
        recent_track_ids=("t_just_played", "x1", "x2", "x3", "x4", "t_older_recent"),
    )
    c_fresh = RecommendationCandidate("t_fresh", "新鲜单曲", "歌手甲", quality_hint="FLAC", genre_id="cpop")
    c_older = RecommendationCandidate("t_older_recent", "稍早听过", "歌手乙", quality_hint="FLAC", genre_id="cpop")
    c_just = RecommendationCandidate("t_just_played", "刚刚播完", "歌手丙", quality_hint="FLAC", genre_id="cpop")
    fixed_ts = {g: 0.5 for g in ALL_24_GENRE_IDS}

    bd_fresh = rec.score_candidate(c_fresh, taste, thompson_by_genre=fixed_ts)
    bd_older = rec.score_candidate(c_older, taste, thompson_by_genre=fixed_ts)
    bd_just = rec.score_candidate(c_just, taste, thompson_by_genre=fixed_ts)

    assert bd_fresh.fatigue_penalty == 0.0
    assert bd_just.fatigue_penalty > bd_older.fatigue_penalty > 0.0
    assert bd_fresh.total_score > bd_older.total_score > bd_just.total_score

    ranked = rec.recommend([c_just, c_older, c_fresh], taste=taste, limit=3, exploration_ratio=0.0, seed=5)
    assert [it.track_id for it in ranked] == ["t_fresh", "t_older_recent", "t_just_played"]


def test_spam_and_low_quality_guard_filters_and_penalizes_all_spam_types():
    spam_cases = [
        RecommendationCandidate("s1", "最炫手机铃声版", "未知", quality_hint="FLAC", genre_id="cpop"),
        RecommendationCandidate("s2", "夜店DJ慢摇重低音", "DJ小王", quality_hint="FLAC", genre_id="edm_synthwave"),
        RecommendationCandidate("s3", "晴天 (原版伴奏)", "周杰伦", quality_hint="FLAC", genre_id="cpop"),
        RecommendationCandidate("s4", "2026车载串烧精选", "合集", quality_hint="FLAC", genre_id="cpop"),
        RecommendationCandidate("s5", "伤感情歌循环百遍", "网络歌手", quality_hint="FLAC", genre_id="cpop"),
        RecommendationCandidate("s6", "Classic Ringtone Alert", "FX", quality_hint="FLAC", genre_id="western_pop"),
        RecommendationCandidate("s7", "高潮20秒试听", "歌手X", duration_s=20, quality_hint="FLAC", genre_id="cpop"),
    ]
    clean_cases = [
        RecommendationCandidate("ok1", "火花", "LAWA", duration_s=214, quality_hint="Hi-Res 24/96", genre_id="edm_synthwave"),
        RecommendationCandidate("ok2", "Cello Suite No. 1", "Yo-Yo Ma", duration_s=0, quality_hint="Master 24/192", genre_id="chamber_solo"),
    ]

    for cand in spam_cases:
        assert is_spam_track(cand.title, cand.artist, cand.album, cand.duration_s) is True
    for cand in clean_cases:
        assert is_spam_track(cand.title, cand.artist, cand.album, cand.duration_s) is False

    rec = MusicSmartRecommender(seed=42)
    filtered = rec.recommend(spam_cases + clean_cases, limit=10, filter_spam=True, seed=42)
    assert {it.track_id for it in filtered} == {"ok1", "ok2"}

    # With filter_spam=False, spam items still receive severe -1.50 penalty and rank last.
    unfiltered = rec.recommend(spam_cases + clean_cases, limit=9, filter_spam=False, exploration_ratio=0.0, seed=42)
    assert {unfiltered[0].track_id, unfiltered[1].track_id} == {"ok1", "ok2"}
    assert all(item.score < 0.0 for item in unfiltered[2:])


def test_mmr_enforces_max_per_artist_cap_for_small_and_large_batches():
    rec = MusicSmartRecommender(seed=99)
    taste = _MockTasteSnapshot(
        genre_affinity={"cpop": 1.0},
        artist_affinity={"周杰伦": 10.0},
    )
    # Flood pool with 8 tracks from the same favorite artist + diverse other artists.
    candidates = [
        RecommendationCandidate(f"jay_{i}", f"曲目 {i}", "周杰伦", quality_hint="Master 24/192", genre_id="cpop")
        for i in range(8)
    ]
    for i in range(18):
        candidates.append(
            RecommendationCandidate(f"other_{i}", f"单曲 {i}", f"独立歌手_{i}", quality_hint="FLAC", genre_id="cpop")
        )

    # Batch <= 12 enforces max_per_artist = 1 automatically.
    small_batch = rec.recommend(candidates, taste=taste, limit=12, exploration_ratio=0.0, seed=99)
    assert len(small_batch) == 12
    small_counts = Counter(item.artist for item in small_batch)
    assert max(small_counts.values()) == 1
    assert small_counts["周杰伦"] == 1

    # Batch > 12 enforces max_per_artist = 2 automatically.
    large_batch = rec.recommend(candidates, taste=taste, limit=18, exploration_ratio=0.0, seed=99)
    assert len(large_batch) == 18
    large_counts = Counter(item.artist for item in large_batch)
    assert max(large_counts.values()) <= 2
    assert large_counts["周杰伦"] == 2


def test_mmr_diversity_reorders_redundant_clones_in_favor_of_diverse_high_relevance():
    rec = MusicSmartRecommender(hifi_hardware_boost=False)
    taste = _MockTasteSnapshot(
        genre_affinity={"cpop": 1.0, "jazz_blues": 0.72, "edm_synthwave": 0.70},
        bandit_posteriors={g: (80.0, 80.0) for g in ALL_24_GENRE_IDS},
    )
    candidates = [
        RecommendationCandidate("c1", "华语甲", "歌手A", quality_hint="FLAC", genre_id="cpop"),
        RecommendationCandidate("c2", "华语乙", "歌手B", quality_hint="FLAC", genre_id="cpop"),
        RecommendationCandidate("c3", "华语丙", "歌手C", quality_hint="FLAC", genre_id="cpop"),
        RecommendationCandidate("j1", "爵士甲", "歌手D", quality_hint="FLAC", genre_id="jazz_blues"),
        RecommendationCandidate("e1", "电子甲", "歌手E", quality_hint="FLAC", genre_id="edm_synthwave"),
    ]
    # Pure greedy (lambda=1.0) clusters all 3 cpop tracks first.
    greedy = rec.recommend(candidates, taste=taste, limit=3, lambda_param=1.0, exploration_ratio=0.0, seed=13)
    # MMR (lambda=0.74) spreads top 3 across all 3 distinct genres/families!
    mmr = rec.recommend(candidates, taste=taste, limit=3, lambda_param=0.74, exploration_ratio=0.0, seed=13)
    assert len({it.genre_id for it in greedy}) == 1
    assert len({it.genre_id for it in mmr}) == 3


def test_hybrid_75_25_core_exploitation_and_cross_genre_exploration_across_24_genres():
    rec = MusicSmartRecommender(seed=2026)
    taste = _MockTasteSnapshot(
        genre_affinity={"cpop": 1.0, "cantopop": 0.85, "edm_synthwave": 0.80},
        bandit_posteriors={g: (1.5, 1.5) for g in ALL_24_GENRE_IDS},
    )
    pool = get_builtin_24genre_seed_pool()

    batch20 = rec.recommend(pool, taste=taste, limit=20, seed=2026)
    assert len(batch20) == 20
    explore20 = [it for it in batch20 if it.is_exploration]
    core20 = [it for it in batch20 if not it.is_exploration]
    assert len(core20) == 15  # 75%
    assert len(explore20) == 5  # 25%
    assert all(it.genre_id not in {"cpop", "cantopop", "edm_synthwave"} for it in explore20)
    assert all(it.reason_tag.startswith("跨曲风探索 · ") for it in explore20)

    batch12 = rec.recommend(pool, taste=taste, limit=12, seed=2026)
    assert len(batch12) == 12
    assert sum(1 for it in batch12 if it.is_exploration) == 3  # 25%
    assert sum(1 for it in batch12 if not it.is_exploration) == 9  # 75%

    # Across many deterministic seeds, Thompson Sampling explores broadly across the 24 genres.
    explored_genres: set[str] = set()
    for seed in range(1, 60):
        res = rec.recommend(pool, taste=taste, limit=12, seed=seed)
        explored_genres.update(it.genre_id for it in res if it.is_exploration)
    assert len(explored_genres) >= 12


def test_thompson_sampling_deterministic_seed_reproducibility_and_posterior_shift():
    pool = get_builtin_24genre_seed_pool()
    taste = _MockTasteSnapshot(genre_affinity={"indie": 0.9})

    r1 = MusicSmartRecommender(seed=12345).recommend(pool, taste=taste, limit=12, seed=12345)
    r2 = MusicSmartRecommender(seed=12345).recommend(pool, taste=taste, limit=12, seed=12345)
    assert [(x.track_id, x.score, x.reason_tag, x.is_exploration) for x in r1] == [
        (x.track_id, x.score, x.reason_tag, x.is_exploration) for x in r2
    ]

    # Different seeds produce different Thompson samples across 24 genres.
    s_a = MusicSmartRecommender().sample_genre_bandits(taste, seed=101)
    s_b = MusicSmartRecommender().sample_genre_bandits(taste, seed=202)
    assert set(s_a.keys()) == set(ALL_24_GENRE_IDS)
    assert s_a != s_b

    # High-alpha posterior decisively beats high-beta posterior in expectation.
    skewed = _MockTasteSnapshot(
        genre_affinity={},
        bandit_posteriors={"jazz_blues": (40.0, 1.5), "hiphop": (1.5, 40.0)},
    )
    wins = 0
    for seed in range(30):
        draws = MusicSmartRecommender().sample_genre_bandits(skewed, seed=seed)
        if draws["jazz_blues"] > draws["hiphop"]:
            wins += 1
    assert wins == 30


def test_exclude_track_ids_supports_refresh_batch_and_instant_dislike_replacement():
    rec = MusicSmartRecommender(seed=77)
    taste = _MockTasteSnapshot(genre_affinity={"cpop": 0.8, "jazz_blues": 0.7})
    pool = get_builtin_24genre_seed_pool()

    batch1 = rec.recommend(pool, taste=taste, limit=12, seed=77)
    ids1 = {it.track_id for it in batch1}
    assert len(ids1) == 12

    # "换一批" excludes batch1 completely.
    batch2 = rec.recommend(pool, taste=taste, limit=12, exclude_track_ids=ids1, seed=78)
    ids2 = {it.track_id for it in batch2}
    assert len(ids2) == 12
    assert ids1.isdisjoint(ids2)

    batch3 = rec.recommend(pool, taste=taste, limit=12, exclude_track_ids=ids1 | ids2, seed=79)
    ids3 = {it.track_id for it in batch3}
    assert len(ids3) == 12
    assert (ids1 | ids2).isdisjoint(ids3)

    # Instant "不感兴趣" 1-slot replacement never repeats current shelf or disliked track.
    disliked_id = batch1[0].track_id
    taste_after = _MockTasteSnapshot(
        genre_affinity=taste.genre_affinity,
        disliked_tracks=frozenset({disliked_id}),
    )
    replacement = rec.recommend(pool, taste=taste_after, limit=1, exclude_track_ids=ids1, seed=80)
    assert len(replacement) == 1
    assert replacement[0].track_id not in ids1
    assert replacement[0].track_id != disliked_id


def test_focus_genre_id_radio_mode_across_all_24_genres():
    rec = MusicSmartRecommender(seed=33)
    taste = _MockTasteSnapshot(genre_affinity={"cpop": 1.0})

    for gid in ALL_24_GENRE_IDS:
        radio = rec.recommend(None, taste=taste, limit=4, focus_genre_id=gid, seed=33)
        assert len(radio) == 4, f"expected 4 built-in seeds for genre radio {gid}"
        assert all(item.genre_id == gid for item in radio)
        assert all(item.is_exploration is False for item in radio)
        assert all(1 <= len(item.reason_tag) <= 14 for item in radio)

    # Unknown genre yields clean empty list without error.
    assert rec.recommend(None, taste=taste, limit=4, focus_genre_id="nonexistent_genre") == []


def test_suppressed_genres_fast_skip_pivot():
    rec = MusicSmartRecommender(seed=19)
    taste = _MockTasteSnapshot(genre_affinity={"edm_synthwave": 1.0, "city_pop_funk": 0.9})
    pool = get_builtin_24genre_seed_pool()

    normal = rec.recommend(pool, taste=taste, limit=8, seed=19)
    assert any(it.genre_id == "edm_synthwave" for it in normal)

    pivoted = rec.recommend(
        pool,
        taste=taste,
        limit=8,
        suppressed_genres={"edm_synthwave"},
        seed=19,
    )
    assert all(it.genre_id != "edm_synthwave" for it in pivoted)


def test_reason_tag_length_limit_and_zero_banned_hype_copy_guard():
    rec = MusicSmartRecommender(seed=55)
    pool = get_builtin_24genre_seed_pool()

    tastes = [
        None,
        _MockTasteSnapshot(genre_affinity={"edm_synthwave": 1.0}, artist_affinity={"LAWA": 5.0}),
        _MockTasteSnapshot(genre_affinity={"classical": 1.0, "jazz_blues": 0.9}, recent_track_ids=("seed:classical:01",)),
        _MockTasteSnapshot(genre_affinity={"podcast": 1.0}),
    ]
    cooc = {"seed:classical:01": {"seed:classical:02": 0.95}}

    collected_tags: set[str] = set()
    for t in tastes:
        for hw in (True, False):
            items = rec.recommend(pool, taste=t, limit=24, hifi_hardware_boost=hw, cooccurrence_graph=cooc, seed=55)
            for item in items:
                collected_tags.add(item.reason_tag)
                assert 1 <= len(item.reason_tag) <= 14, f"reason_tag too long: {item.reason_tag!r}"
                assert HYPE.search(item.reason_tag) is None, f"hype word in reason_tag: {item.reason_tag!r}"
                assert BRAND.search(item.reason_tag) is None, f"brand word in reason_tag: {item.reason_tag!r}"
                assert OLD_NAME.search(item.reason_tag) is None

    for gid in ALL_24_GENRE_IDS:
        for item in rec.recommend(pool, taste=tastes[1], limit=4, focus_genre_id=gid, seed=55):
            collected_tags.add(item.reason_tag)
            assert 1 <= len(item.reason_tag) <= 14
            assert HYPE.search(item.reason_tag) is None

    assert len(collected_tags) >= 8

    # Also verify source AST of cozone/core/music_recommender.py has zero banned hype, hardware model, or legacy name literals.
    src_path = pathlib.Path(__file__).resolve().parents[1] / "cozone" / "core" / "music_recommender.py"
    src_text = src_path.read_text(encoding="utf-8")
    assert OLD_NAME.search(src_text) is None
    assert "HD 490" not in src_text
    assert "TA-22" not in src_text
    assert "xDuoo" not in src_text
    tree = ast.parse(src_text)
    hype_hits = [f"{n.lineno}:{n.value!r}" for n in text_literals(tree) if HYPE.search(n.value)]
    assert not hype_hits, f"hype literals in music_recommender.py: {hype_hits}"


def test_cold_start_and_empty_or_malformed_inputs_resilience():
    rec = MusicSmartRecommender(seed=1)

    # Cold start with built-in pool renders crisp diverse tracks immediately.
    cold_items = rec.recommend(limit=9, seed=1)
    assert len(cold_items) == 9
    assert all(isinstance(it, RecommendedTrackItem) for it in cold_items)
    assert all(math.isfinite(it.score) for it in cold_items)

    # Empty explicit candidates and limit=0.
    assert rec.recommend([], limit=10) == []
    assert rec.recommend(None, limit=0) == []

    # Malformed taste dict (NaN, negative/zero Beta params, bad acoustic dims).
    corrupt_taste = {
        "genre_affinity": {"cpop": float("nan"), "jazz_blues": float("inf"), "rock_metal": 0.8},
        "acoustic_profile": (1.0, 2.0),  # wrong length -> safely ignored
        "bandit_posteriors": {"rock_metal": (0.0, -3.0), "jazz_blues": ("bad", 2.0)},
        "disliked_tracks": None,
        "disliked_artists": None,
    }
    res = rec.recommend(None, taste=corrupt_taste, limit=6, seed=1)
    assert len(res) == 6
    assert all(math.isfinite(it.score) for it in res)

    # Vector & dict cosine safety on empty/zero/mismatch.
    assert cosine_similarity_vectors((), ()) == 0.0
    assert cosine_similarity_vectors((0.0, 0.0), (1.0, 1.0)) == 0.0
    assert cosine_similarity_vectors((1.0,), (1.0, 2.0)) == 0.0
    assert cosine_similarity_dicts({}, {"cpop": 1.0}) == 0.0


def test_duck_typed_m13_taxonomy_and_m18_ui_dict_integration(monkeypatch):
    # Inject a lightweight M13-compatible taxonomy module to verify lazy seamless integration.
    fake_tax = types.ModuleType("cozone.core.music_genre_taxonomy")

    @dataclass
    class _FakeVec:
        primary_genre: str
        genre_weights: dict[str, float]
        acoustic_vector: tuple[float, ...]
        hifi_stage_score: float = 0.85

    class _FakeTagger:
        calls = 0

        def classify_track(self, title="", artist="", album="", source="", quality_hint="", category_hint=""):
            _FakeTagger.calls += 1
            if "synth" in title.lower():
                return _FakeVec("edm_synthwave", {"edm_synthwave": 1.0}, (0.4, 0.8, 0.9, 0.5, 0.7, 0.8, 0.5, 0.8))
            return _FakeVec("jazz_blues", {"jazz_blues": 1.0}, (0.6, 0.9, 0.6, 0.9, 0.9, 0.5, 0.8, 0.9))

    fake_tax.GenreAcousticTagger = _FakeTagger  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cozone.core.music_genre_taxonomy", fake_tax)

    rec = MusicSmartRecommender(seed=42)
    raw_dict_cand = {
        "track_id": "ext_1",
        "title": "Midnight Synth Runner",
        "artist": "Neon Pulse",
        "quality_hint": "Hi-Res 24/96",
        "cover_url": "https://example.invalid/cover.jpg",
    }
    cand = candidate_from_any(raw_dict_cand)
    assert isinstance(cand, RecommendationCandidate)
    items = rec.recommend([raw_dict_cand], taste={"genre_affinity": {"edm_synthwave": 1.0}}, limit=1, seed=42)
    assert _FakeTagger.calls >= 1
    assert len(items) == 1
    assert items[0].genre_id == "edm_synthwave"

    ui_dict = items[0].to_dict(is_favorite=True)
    for key in ("track_id", "title", "artist", "quality_badge", "reason_tag", "cover_url", "is_favorite", "payload"):
        assert key in ui_dict
    assert ui_dict["is_favorite"] is True
    assert ui_dict["cover_url"] == "https://example.invalid/cover.jpg"


def test_duplicate_title_artist_across_platforms_deduplicated():
    rec = MusicSmartRecommender(seed=8)
    taste = _MockTasteSnapshot(genre_affinity={"cpop": 1.0})
    candidates = [
        RecommendationCandidate("qq_001", "晴天", "周杰伦", source="qq", quality_hint="Hi-Res 24/96", genre_id="cpop"),
        RecommendationCandidate("wy_999", "晴天", "周杰伦", source="wy", quality_hint="FLAC", genre_id="cpop"),
        RecommendationCandidate("qq_002", "大鱼", "周深", source="qq", quality_hint="Hi-Res 24/96", genre_id="cpop"),
    ]
    ranked = rec.recommend(candidates, taste=taste, limit=3, max_per_artist=2, exploration_ratio=0.0, seed=8)
    assert [it.track_id for it in ranked] == ["qq_001", "qq_002"]
