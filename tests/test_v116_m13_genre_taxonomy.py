"""Unit tests for the 24-genre music taxonomy and 8D acoustic tagger (M13)."""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from cozone.core.music_genre_taxonomy import (
    ACOUSTIC_DIM_NAMES,
    ALL_24_GENRES,
    ARTIST_GENRE_GRAPH,
    GENRE_BY_ID,
    GENRE_FAMILIES,
    GENRE_FAMILIES_6,
    GenreAcousticTagger,
    GenreFamilySpec,
    GenreSpec,
    TrackFeatureVector,
    default_tagger,
)
from tests.test_v091_copy_guard import BRAND, HYPE, OLD_NAME, text_literals

ROOT = Path(__file__).resolve().parents[1]
TAXONOMY_FILE = ROOT / "cozone" / "core" / "music_genre_taxonomy.py"

EXPECTED_24_GENRE_IDS = {
    # pop_region
    "cpop",
    "cantopop",
    "western_pop",
    "jpop",
    "kpop",
    "indie",
    # hifi_instrumental
    "classical",
    "jazz_blues",
    "audiophile_vocal",
    "new_age_ambient",
    "chamber_solo",
    "live_soundboard",
    # rock_groove
    "rock_metal",
    "folk_acoustic",
    "rnb_soul",
    "hiphop",
    "edm_synthwave",
    "city_pop_funk",
    # eastern_screen
    "guofeng_folk",
    "gufeng_opera",
    "ost_score",
    "acg_anime",
    "game_ost",
    "podcast",
}


@pytest.fixture(scope="module")
def tagger() -> GenreAcousticTagger:
    return GenreAcousticTagger()


def test_exact_24_unique_genres_and_lookup_integrity():
    assert len(ALL_24_GENRES) == 24
    ids = [spec.genre_id for spec in ALL_24_GENRES]
    assert len(set(ids)) == 24
    assert set(ids) == EXPECTED_24_GENRE_IDS
    assert set(GENRE_BY_ID.keys()) == EXPECTED_24_GENRE_IDS

    for spec in ALL_24_GENRES:
        assert isinstance(spec, GenreSpec)
        assert GENRE_BY_ID[spec.genre_id] is spec
        assert spec.title_zh.strip()
        assert spec.short_label.strip()
        assert spec.subtitle_zh.strip()
        assert 0.0 <= spec.hifi_affinity <= 1.0
        assert len(spec.seed_queries) >= 4
        assert len(spec.keywords) >= 4
        assert len(spec.representative_artists) >= 4


def test_four_and_six_family_partitions_cover_all_24_genres(tagger: GenreAcousticTagger):
    # Canonical 4-tab view (4 families x 6 genres = 24)
    assert len(GENRE_FAMILIES) == 4
    seen_4: list[str] = []
    for fam in GENRE_FAMILIES:
        assert isinstance(fam, GenreFamilySpec)
        assert len(fam.genre_ids) == 6
        seen_4.extend(fam.genre_ids)
        listed = tagger.list_genres_by_family(fam.family_id)
        assert tuple(g.genre_id for g in listed) == fam.genre_ids
        for spec in listed:
            assert spec.family_id == fam.family_id
    assert len(seen_4) == 24 and set(seen_4) == EXPECTED_24_GENRE_IDS

    # 6-family display view (6 families x 4 genres = 24)
    assert len(GENRE_FAMILIES_6) == 6
    seen_6: list[str] = []
    for fam in GENRE_FAMILIES_6:
        assert isinstance(fam, GenreFamilySpec)
        assert len(fam.genre_ids) == 4
        seen_6.extend(fam.genre_ids)
        listed = tagger.list_genres_by_family(fam.family_id)
        assert tuple(g.genre_id for g in listed) == fam.genre_ids
    assert len(seen_6) == 24 and set(seen_6) == EXPECTED_24_GENRE_IDS

    # All & unknown handling
    assert tagger.list_genres_by_family("all") == ALL_24_GENRES
    assert tagger.list_genres_by_family("") == ALL_24_GENRES
    assert tagger.list_genres_by_family("nonexistent_family") == ()


def test_8d_acoustic_centroids_valid_and_distinct():
    assert ACOUSTIC_DIM_NAMES == (
        "vocal_intimacy",
        "soundstage_width",
        "sub_bass_energy",
        "instrumental_purity",
        "dynamic_range",
        "tempo_energy",
        "era_warmth",
        "hires_priority",
    )
    centroids = []
    for spec in ALL_24_GENRES:
        vec = spec.acoustic_centroid
        assert len(vec) == 8
        assert all(isinstance(v, float) and 0.0 <= v <= 1.0 for v in vec)
        assert sum(v * v for v in vec) > 0.0
        centroids.append(vec)
    assert len(set(centroids)) == 24

    # Domain acoustic sanity checks
    classical = GENRE_BY_ID["classical"].acoustic_centroid
    podcast = GENRE_BY_ID["podcast"].acoustic_centroid
    edm = GENRE_BY_ID["edm_synthwave"].acoustic_centroid
    chamber = GENRE_BY_ID["chamber_solo"].acoustic_centroid
    vocal = GENRE_BY_ID["audiophile_vocal"].acoustic_centroid

    assert classical[1] > podcast[1]  # soundstage_width
    assert classical[4] > podcast[4]  # dynamic_range
    assert classical[7] > podcast[7]  # hires_priority
    assert edm[2] > chamber[2]  # sub_bass_energy
    assert vocal[0] > chamber[0]  # vocal_intimacy


def test_builtin_artist_knowledge_graph_coverage_and_required_artists(
    tagger: GenreAcousticTagger,
):
    assert tagger.artist_count() >= 180
    assert len(ARTIST_GENRE_GRAPH) >= 180

    required_artists = (
        "LAWA",
        "周杰伦",
        "陈奕迅",
        "周深",
        "王菲",
        "蔡琴",
        "赵鹏",
        "陈洁丽",
        "林忆莲",
        "张学友",
        "邓紫棋",
        "毛不易",
        "许巍",
        "万能青年旅店",
        "草东没有派对",
        "坂本龙一",
        "久石让",
        "泽野弘之",
        "YOASOBI",
        "米津玄师",
        "宇多田光",
        "Hans Zimmer",
        "Miles Davis",
        "Bill Evans",
        "Norah Jones",
        "Diana Krall",
        "Daft Punk",
        "Pink Floyd",
        "Radiohead",
        "Karajan",
        "Yo-Yo Ma",
        "Martha Argerich",
        "Yuja Wang",
    )
    for artist in required_artists:
        assert artist in ARTIST_GENRE_GRAPH, f"Missing required artist: {artist}"
        genres = ARTIST_GENRE_GRAPH[artist]
        assert genres and all(gid in GENRE_BY_ID for gid in genres)

    # Every one of the 24 genres must be backed by real artists in the graph
    genre_artist_counts: dict[str, int] = {gid: 0 for gid in EXPECTED_24_GENRE_IDS}
    for genres in ARTIST_GENRE_GRAPH.values():
        genre_artist_counts[genres[0]] += 1
    for gid, count in genre_artist_counts.items():
        assert count >= 6, f"Genre {gid} has too few primary artists: {count}"


def test_classify_lawa_huohua_split_and_combined(tagger: GenreAcousticTagger):
    vec = tagger.classify_track("火花", artist="LAWA", quality_hint="FLAC")
    assert isinstance(vec, TrackFeatureVector)
    assert vec.primary_genre == "indie"
    assert "indie" in vec.genre_weights
    assert "cpop" in vec.genre_weights
    assert "edm_synthwave" in vec.genre_weights
    assert sum(vec.genre_weights.values()) == pytest.approx(1.0, abs=1e-3)
    assert len(vec.acoustic_vector) == 8
    assert all(0.0 <= v <= 1.0 for v in vec.acoustic_vector)
    assert 0.0 <= vec.hifi_stage_score <= 1.0

    # Combined "Title - Artist" string with empty artist argument
    combined = tagger.classify_track("火花 - LAWA")
    assert combined.primary_genre == "indie"
    assert "cpop" in combined.genre_weights


@pytest.mark.parametrize(
    ("title", "artist", "album", "expected"),
    [
        ("晴天", "周杰伦", "叶惠美", "cpop"),
        ("消愁", "毛不易", "平凡的一天", "cpop"),
        ("富士山下", "陈奕迅", "What's Going On...?", "cantopop"),
        ("海阔天空", "Beyond", "乐与怒", "cantopop"),
        ("成都", "赵雷", "无法长大", "folk_acoustic"),
        ("十面埋伏", "方锦龙", "国乐大典", "guofeng_folk"),
        ("牵丝戏", "银临", "腐草为萤", "gufeng_opera"),
    ],
)
def test_classify_chinese_and_cantopop_tracks(
    tagger: GenreAcousticTagger,
    title: str,
    artist: str,
    album: str,
    expected: str,
):
    vec = tagger.classify_track(title, artist=artist, album=album)
    assert vec.primary_genre == expected
    assert sum(vec.genre_weights.values()) == pytest.approx(1.0, abs=1e-3)


@pytest.mark.parametrize(
    ("title", "artist", "album", "expected"),
    [
        ("Cruel Summer", "Taylor Swift", "Lover", "western_pop"),
        ("夜に駆ける", "YOASOBI", "THE BOOK", "jpop"),
        ("Lemon", "米津玄师", "STRAY SHEEP", "jpop"),
        ("First Love", "宇多田光", "First Love", "jpop"),
        ("Ditto", "NewJeans", "OMG", "kpop"),
        ("Ride on Time", "山下达郎", "RIDE ON TIME", "city_pop_funk"),
        ("爱很简单", "陶喆", "David Tao", "rnb_soul"),
        ("HUMBLE.", "Kendrick Lamar", "DAMN.", "hiphop"),
    ],
)
def test_classify_english_japanese_korean_tracks(
    tagger: GenreAcousticTagger,
    title: str,
    artist: str,
    album: str,
    expected: str,
):
    vec = tagger.classify_track(title, artist=artist, album=album)
    assert vec.primary_genre == expected


@pytest.mark.parametrize(
    ("title", "artist", "album", "source", "expected"),
    [
        ("Beethoven: Symphony No. 9 in D Minor, Op. 125", "Karajan", "DG Originals", "", "classical"),
        ("Bach: Cello Suite No. 1 in G Major, BWV 1007", "Yo-Yo Ma", "Inspired by Bach", "", "chamber_solo"),
        ("Chopin: Nocturne Op. 9 No. 2", "Martha Argerich", "Chopin Recital", "", "chamber_solo"),
        ("So What", "Miles Davis", "Kind of Blue", "", "jazz_blues"),
        ("Waltz for Debby", "Bill Evans", "Waltz for Debby", "", "jazz_blues"),
        ("渡口", "蔡琴", "民歌蔡琴", "", "audiophile_vocal"),
        ("船歌", "赵鹏", "人声低音炮", "", "audiophile_vocal"),
        ("Merry Christmas Mr. Lawrence", "坂本龙一", "1996", "", "new_age_ambient"),
        ("Tears in Heaven (MTV Unplugged)", "Eric Clapton", "Unplugged", "", "live_soundboard"),
        ("Scarlet Begonias (Live 1977)", "Grateful Dead", "Cornell 77", "ia_lma", "live_soundboard"),
    ],
)
def test_classify_hifi_classical_jazz_audiophile_chamber_live_ambient(
    tagger: GenreAcousticTagger,
    title: str,
    artist: str,
    album: str,
    source: str,
    expected: str,
):
    vec = tagger.classify_track(title, artist=artist, album=album, source=source)
    assert vec.primary_genre == expected


@pytest.mark.parametrize(
    ("title", "artist", "album", "source", "expected"),
    [
        ("Comfortably Numb", "Pink Floyd", "The Wall", "", "rock_metal"),
        ("Instant Crush", "Daft Punk", "Random Access Memories", "", "edm_synthwave"),
        ("Time", "Hans Zimmer", "Inception (Original Motion Picture Soundtrack)", "", "ost_score"),
        ("天空之城", "久石让", "电影原声带", "", "ost_score"),
        ("aLIEz", "泽野弘之", "ALDNOAH.ZERO OST", "", "acg_anime"),
        ("红莲华 (鬼灭之刃 动画OP)", "LiSA", "LEO-NiNE", "", "acg_anime"),
        ("璃月 Liyue", "陈致逸 / HOYO-MiX", "原神 游戏原声", "", "game_ost"),
        ("第820期 我的二十年音响故事", "故事FM", "故事FM 播客", "podcast", "podcast"),
    ],
)
def test_classify_rock_edm_ost_acg_game_podcast(
    tagger: GenreAcousticTagger,
    title: str,
    artist: str,
    album: str,
    source: str,
    expected: str,
):
    vec = tagger.classify_track(title, artist=artist, album=album, source=source)
    assert vec.primary_genre == expected


def test_quality_hint_and_hifi_stage_score_ordering(tagger: GenreAcousticTagger):
    dsd_classical = tagger.classify_track(
        "Beethoven Symphony No. 9",
        artist="Karajan",
        quality_hint="DSD64 1bit/2.8MHz",
    )
    hires_vocal = tagger.classify_track(
        "渡口",
        artist="蔡琴",
        quality_hint="Hi-Res 24bit/96kHz",
    )
    mp3_podcast = tagger.classify_track(
        "EP.42 每周新闻对谈",
        artist="声动早咖啡",
        source="podcast",
        quality_hint="128k MP3",
    )
    assert dsd_classical.hifi_stage_score > mp3_podcast.hifi_stage_score + 0.45
    assert hires_vocal.hifi_stage_score > mp3_podcast.hifi_stage_score + 0.40

    # Same track across quality tiers
    q_dsd = tagger.classify_track("So What", artist="Miles Davis", quality_hint="DSD128")
    q_hires = tagger.classify_track("So What", artist="Miles Davis", quality_hint="Hi-Res 24bit/96kHz")
    q_flac = tagger.classify_track("So What", artist="Miles Davis", quality_hint="FLAC 16bit")
    q_mp3 = tagger.classify_track("So What", artist="Miles Davis", quality_hint="128k MP3")
    assert 0.0 <= q_mp3.hifi_stage_score < q_flac.hifi_stage_score <= q_hires.hifi_stage_score <= q_dsd.hifi_stage_score <= 1.0
    assert q_mp3.acoustic_vector[7] < q_flac.acoustic_vector[7] <= q_dsd.acoustic_vector[7] <= 1.0


def test_category_and_source_hints_disambiguate_unknown_tracks(
    tagger: GenreAcousticTagger,
):
    assert tagger.classify_track("Midnight Improv #7", category_hint="jazz_blues").primary_genre == "jazz_blues"
    assert tagger.classify_track("试音曲目 01", category_hint="audiophile").primary_genre == "audiophile_vocal"
    assert tagger.classify_track("Sunday Talk", source="podcast").primary_genre == "podcast"
    assert tagger.classify_track("Concert Recording 1998", source="ia_lma").primary_genre == "live_soundboard"


def test_word_boundary_safety_avoids_short_token_false_positives(
    tagger: GenreAcousticTagger,
):
    # "Eve" inside "Christmas Eve" must not trigger ACG artist Eve
    xmas = tagger.classify_track("Christmas Eve")
    assert xmas.primary_genre != "acg_anime"

    # "Sia" inside "Fantasia" must not falsely match Sia when Opus cue is present
    fantasia = tagger.classify_track("Fantasia in C Minor, K. 475")
    assert fantasia.primary_genre in {"classical", "chamber_solo"}

    # "Vol. 2" on a music album must NOT trigger podcast episode detection
    vol_album = tagger.classify_track("发烧人声试音天碟 Vol. 2")
    assert vol_album.primary_genre == "audiophile_vocal"

    # "Air" in Bach title must remain classical
    bach_air = tagger.classify_track("Air on the G String, BWV 1068", artist="Bach")
    assert bach_air.primary_genre in {"classical", "chamber_solo"}


def test_cosine_similarity_bounds_symmetry_and_semantics(tagger: GenreAcousticTagger):
    classical_1 = tagger.classify_track("Beethoven Symphony No. 9", artist="Karajan")
    classical_2 = tagger.classify_track("Mozart Symphony No. 40", artist="Berlin Philharmonic")
    chamber = tagger.classify_track("Bach Cello Suite No. 1", artist="Yo-Yo Ma")
    podcast = tagger.classify_track("第108期 深度对话", artist="故事FM", source="podcast")
    cpop = tagger.classify_track("晴天", artist="周杰伦")
    cantopop = tagger.classify_track("富士山下", artist="陈奕迅")

    # Identity & symmetry
    assert tagger.cosine_similarity(classical_1, classical_1) == pytest.approx(1.0, abs=1e-6)
    sim_ab = tagger.cosine_similarity(classical_1, chamber)
    sim_ba = tagger.cosine_similarity(chamber, classical_1)
    assert sim_ab == pytest.approx(sim_ba, abs=1e-6)

    # Semantic ordering
    sim_same = tagger.cosine_similarity(classical_1, classical_2)
    sim_near = tagger.cosine_similarity(classical_1, chamber)
    sim_far = tagger.cosine_similarity(classical_1, podcast)
    assert sim_same > sim_near > sim_far

    # Pop sibling closer than pop vs classical
    assert tagger.cosine_similarity(cpop, cantopop) > tagger.cosine_similarity(cpop, classical_1)

    # All 24 centroids pairwise stay strictly in [0.0, 1.0]
    for a in ALL_24_GENRES:
        va = TrackFeatureVector(a.genre_id, {a.genre_id: 1.0}, a.acoustic_centroid, a.hifi_affinity)
        for b in ALL_24_GENRES:
            vb = TrackFeatureVector(b.genre_id, {b.genre_id: 1.0}, b.acoustic_centroid, b.hifi_affinity)
            s = tagger.cosine_similarity(va, vb)
            assert 0.0 <= s <= 1.0


def test_cosine_similarity_dict_mixed_and_zero_inputs(tagger: GenreAcousticTagger):
    # Plain genre-weight dicts
    assert tagger.cosine_similarity({"classical": 0.8, "jazz_blues": 0.2}, {"classical": 0.8, "jazz_blues": 0.2}) == pytest.approx(1.0, abs=1e-6)
    assert tagger.cosine_similarity({"classical": 1.0}, {"hiphop": 1.0}) == 0.0

    # Mixed TrackFeatureVector + plain dict and structured dict
    jazz_vec = tagger.classify_track("So What", artist="Miles Davis")
    assert tagger.cosine_similarity(jazz_vec, {"jazz_blues": 1.0}) > 0.75
    assert tagger.cosine_similarity(jazz_vec, jazz_vec.to_dict()) == pytest.approx(1.0, abs=1e-6)

    # Edge cases: empty / zero / negative weights never crash and stay in [0.0, 1.0]
    assert tagger.cosine_similarity({}, {}) == 0.0
    assert tagger.cosine_similarity({"classical": 0.0}, {"classical": 1.0}) == 0.0
    neg_sim = tagger.cosine_similarity({"classical": -1.0}, {"classical": 1.0})
    assert 0.0 <= neg_sim <= 1.0


@pytest.mark.parametrize(
    ("title", "artist", "expected_set"),
    [
        ("", "", EXPECTED_24_GENRE_IDS),
        ("   ---   ", "", EXPECTED_24_GENRE_IDS),
        ("Zxqv Blarg 9000", "Unregistered Artist X", {"western_pop", "indie", "rock_metal"}),
        ("未知的神秘旋律", "不知名音乐人", {"cpop", "indie", "folk_acoustic"}),
        ("みちのメロディ", "しらないかしゅ", {"jpop", "acg_anime", "city_pop_funk"}),
        ("알 수 없는 노래", "모르는 가수", {"kpop", "western_pop", "indie"}),
    ],
)
def test_unknown_and_empty_tracks_safe_fallback(
    tagger: GenreAcousticTagger,
    title: str,
    artist: str,
    expected_set: set[str],
):
    vec = tagger.classify_track(title, artist=artist)
    assert vec.primary_genre in expected_set
    assert vec.primary_genre in GENRE_BY_ID
    assert vec.genre_weights
    assert all(gid in GENRE_BY_ID and 0.0 <= w <= 1.0 for gid, w in vec.genre_weights.items())
    assert sum(vec.genre_weights.values()) == pytest.approx(1.0, abs=1e-3)
    assert len(vec.acoustic_vector) == 8
    assert all(0.0 <= v <= 1.0 for v in vec.acoustic_vector)
    assert 0.0 <= vec.hifi_stage_score <= 1.0


def test_track_feature_vector_serialization_and_default_singleton():
    t1 = default_tagger()
    t2 = default_tagger()
    assert t1 is t2
    vec = t1.classify_track("火花", artist="LAWA")
    payload = vec.to_dict()
    encoded = json.dumps(payload, ensure_ascii=False)
    decoded = json.loads(encoded)
    assert decoded["primary_genre"] == vec.primary_genre
    assert len(decoded["acoustic_vector"]) == 8
    assert decoded["hifi_stage_score"] == vec.hifi_stage_score


def test_every_genre_representative_artist_maps_back_to_genre(
    tagger: GenreAcousticTagger,
):
    for spec in ALL_24_GENRES:
        hits = 0
        for artist in spec.representative_artists:
            vec = tagger.classify_track("代表曲目", artist=artist)
            if vec.primary_genre == spec.genre_id or spec.genre_id in vec.genre_weights:
                hits += 1
        assert hits == len(spec.representative_artists), (
            f"Genre {spec.genre_id} had representative artist(s) not mapping back"
        )


def test_zero_forbidden_hype_brand_or_legacy_copy():
    source = TAXONOMY_FILE.read_text(encoding="utf-8-sig")
    tree = ast.parse(source)

    hype_hits = [
        f"line {node.lineno}: {node.value!r}"
        for node in text_literals(tree)
        if HYPE.search(node.value)
    ]
    assert not hype_hits, "Forbidden hype copy found:\n" + "\n".join(hype_hits)

    brand_hits = [
        f"line {node.lineno}: {node.value!r}"
        for node in text_literals(tree)
        if BRAND.search(node.value)
    ]
    assert not brand_hits, "Forbidden brand copy found:\n" + "\n".join(brand_hits)

    legacy_hits = [
        f"line {idx}: {line}"
        for idx, line in enumerate(source.splitlines(), 1)
        if OLD_NAME.search(line)
    ]
    assert not legacy_hits, "Legacy name found:\n" + "\n".join(legacy_hits)
