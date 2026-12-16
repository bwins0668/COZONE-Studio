"""v1.1.7 R14 unit tests: 24-Genre Rich Curated Playlists & Official Charts."""
from __future__ import annotations

import ast
from pathlib import Path
import re

import pytest

from cozone.core.free_music_hub import FreePlaylistCard
from cozone.core.music_genre_taxonomy import (
    ALL_24_GENRES,
    GENRE_BY_ID,
    GENRE_ID_ALIASES,
    GENRE_TAXONOMY_24,
    normalize_genre_id,
)
from cozone.core.music_playlists import (
    CURATED_MUSIC_PLAYLISTS,
    CURATED_PLAYLIST_BY_ID,
    CuratedPlaylist,
    GENRE_PLAYLIST_DISCOVERY_MAP,
    MAX_TRACKS,
    Playlist,
    PlaylistCancelled,
    PlaylistError,
    fetch_playlist,
    get_curated_playlist_by_id,
    get_genre_discovery_seeds,
    get_playlists_for_genre,
    parse_ref,
)
from tests.test_v091_copy_guard import BRAND, HYPE, OLD_NAME, text_literals

ROOT = Path(__file__).resolve().parents[1]
PLAYLISTS_FILE = ROOT / "cozone" / "core" / "music_playlists.py"
TAXONOMY_FILE = ROOT / "cozone" / "core" / "music_genre_taxonomy.py"

FORBIDDEN_HARDWARE_RE = re.compile(
    r"HD\s*490|490\s*PRO|HD490|TA-22|xDuoo|cnhires1001demo|CNHiRes\s*\(cnhires\.com\)",
    re.IGNORECASE,
)


def test_genre_taxonomy_24_export_and_integrity():
    assert GENRE_TAXONOMY_24 is ALL_24_GENRES
    assert len(GENRE_TAXONOMY_24) == 24
    ids = [spec.genre_id for spec in GENRE_TAXONOMY_24]
    assert len(set(ids)) == 24
    assert set(ids) == set(GENRE_BY_ID.keys())
    assert set(ids) == set(GENRE_PLAYLIST_DISCOVERY_MAP.keys())


def test_every_one_of_24_genres_has_rich_distinct_playable_playlists():
    counts: dict[str, int] = {}
    for spec in GENRE_TAXONOMY_24:
        playlists = get_playlists_for_genre(spec.genre_id)
        counts[spec.genre_id] = len(playlists)
        assert isinstance(playlists, list)
        assert len(playlists) >= 4, (
            f"Genre {spec.genre_id!r} ({spec.title_zh}) returned only {len(playlists)} playlists (< 4)"
        )
        assert 5 <= len(playlists) <= 8, (
            f"Genre {spec.genre_id!r} ({spec.title_zh}) count {len(playlists)} outside 5..8 target range"
        )

        # Unique titles and IDs within each genre slice
        titles = [pl.title for pl in playlists]
        ids = [pl.playlist_id for pl in playlists]
        assert len(titles) == len(set(titles)), f"Duplicate titles in genre {spec.genre_id}: {titles}"
        assert len(ids) == len(set(ids)), f"Duplicate IDs in genre {spec.genre_id}: {ids}"

        # Primary genre matches must precede secondary cross-genre matches
        seen_secondary = False
        for pl in playlists:
            assert isinstance(pl, CuratedPlaylist)
            assert spec.genre_id in pl.genre_ids
            if pl.genre_ids[0] == spec.genre_id:
                assert not seen_secondary, (
                    f"Primary playlist {pl.playlist_id} appeared after secondary match in {spec.genre_id}"
                )
            else:
                seen_secondary = True

            # Every playlist must be directly playable
            assert pl.is_playable is True
            assert pl.source in {"qq", "wy", "ia_lma", "podcast"}
            assert pl.title.strip()
            assert pl.subtitle.strip()
            assert pl.tags and all(isinstance(t, str) and t.strip() for t in pl.tags)
            assert pl.seed_query.strip()
            has_chart_or_query = (
                (pl.source == "qq" and pl.toplist_id > 0)
                or bool(pl.playlist_url.strip())
                or bool(pl.rss_url.strip())
                or bool(pl.search_query.strip())
                or bool(pl.seed_queries)
            )
            assert has_chart_or_query, f"Playlist {pl.playlist_id} lacks chart/query descriptor"

    assert len(counts) == 24
    assert min(counts.values()) >= 5


def test_kpop_and_key_genres_include_expected_rich_playlists():
    kpop_lists = get_playlists_for_genre("kpop")
    assert len(kpop_lists) >= 5
    kpop_titles = {pl.title for pl in kpop_lists}
    for expected in (
        "韩国 Melon 热歌榜",
        "K-Pop 精选女团主打",
        "K-Pop 男团舞台金曲",
        "韩剧 OST 精选原声",
        "首尔 K-R&B 都市夜曲",
    ):
        assert expected in kpop_titles, f"Missing expected K-Pop playlist: {expected}"

    # Spot-check other showcased genres from user requirements
    for gid in (
        "jpop",
        "city_pop_funk",
        "classical",
        "jazz_blues",
        "indie",
        "guofeng_folk",
        "audiophile_vocal",
        "ost_score",
        "acg_anime",
        "rock_metal",
        "edm_synthwave",
        "live_soundboard",
        "podcast",
    ):
        pls = get_playlists_for_genre(gid)
        assert len(pls) >= 5, f"Genre {gid} has fewer than 5 playlists: {len(pls)}"


def test_curated_catalog_global_uniqueness_and_descriptor_validity():
    assert len(CURATED_MUSIC_PLAYLISTS) >= 120
    ids = [pl.playlist_id for pl in CURATED_MUSIC_PLAYLISTS]
    titles = [pl.title for pl in CURATED_MUSIC_PLAYLISTS]
    assert len(ids) == len(set(ids)), "Global duplicate playlist_id found"
    assert len(titles) == len(set(titles)), "Global duplicate playlist title found"
    assert len(CURATED_PLAYLIST_BY_ID) == len(CURATED_MUSIC_PLAYLISTS)

    for pl in CURATED_MUSIC_PLAYLISTS:
        assert get_curated_playlist_by_id(pl.playlist_id) is pl
        assert pl.card_id == pl.playlist_id
        assert pl.genre_id == pl.genre_ids[0]
        assert all(gid in GENRE_BY_ID for gid in pl.genre_ids), (
            f"Playlist {pl.playlist_id} has unknown genre_id in {pl.genre_ids}"
        )

        if pl.source == "qq" and pl.toplist_id > 0:
            assert pl.qq_top_id == pl.toplist_id
        else:
            assert pl.qq_top_id == 0

        if pl.playlist_url and "music.163.com" in pl.playlist_url:
            src, kind, ident = parse_ref(pl.playlist_url)
            assert src == "wy" and kind == "playlist" and ident.isdigit()

        if pl.source == "podcast":
            assert pl.rss_url.startswith("https://")
            assert pl.playlist_url.startswith("https://")
        elif pl.source in {"qq", "wy"}:
            assert pl.search_query.strip()
            assert len(pl.seed_queries) >= 6, (
                f"Curated playlist {pl.playlist_id} should include >= 6 playable track seeds"
            )
            assert len(set(pl.seed_queries)) == len(pl.seed_queries), (
                f"Duplicate seed queries in {pl.playlist_id}"
            )

        # Must convert cleanly into FreePlaylistCard without losing playable fields
        card = FreePlaylistCard(**pl.to_card_dict())
        assert card.card_id == pl.playlist_id
        assert card.title == pl.title
        assert card.source == pl.source
        assert card.genre_id == pl.genre_id


@pytest.mark.parametrize(
    ("alias", "expected_canonical"),
    [
        ("city_pop", "city_pop_funk"),
        ("City Pop", "city_pop_funk"),
        ("jazz", "jazz_blues"),
        ("guofeng", "guofeng_folk"),
        ("gufeng", "gufeng_opera"),
        ("rock", "rock_metal"),
        ("electronic", "edm_synthwave"),
        ("electronic_edm", "edm_synthwave"),
        ("synthwave", "edm_synthwave"),
        ("mandopop", "cpop"),
        ("folk", "folk_acoustic"),
        ("rnb", "rnb_soul"),
        ("pop_global", "western_pop"),
        ("indie_alt", "indie"),
        ("chamber_piano", "chamber_solo"),
        ("ambient_lofi", "new_age_ambient"),
        ("live_concert", "live_soundboard"),
        ("dsd_master", "audiophile_vocal"),
        ("k-pop", "kpop"),
        ("j-pop", "jpop"),
        ("K-Pop 韩流", "kpop"),
        ("华语流行", "cpop"),
        ("古典交响", "classical"),
    ],
)
def test_genre_aliases_and_labels_resolve_to_rich_playlists(alias: str, expected_canonical: str):
    assert normalize_genre_id(alias) == expected_canonical
    alias_lists = get_playlists_for_genre(alias)
    canon_lists = get_playlists_for_genre(expected_canonical)
    assert len(alias_lists) >= 4
    assert [p.playlist_id for p in alias_lists] == [p.playlist_id for p in canon_lists]


def test_all_empty_and_unknown_genre_handling():
    all_lists = get_playlists_for_genre("all")
    empty_lists = get_playlists_for_genre("")
    assert len(all_lists) == len(CURATED_MUSIC_PLAYLISTS)
    assert [p.playlist_id for p in empty_lists] == [p.playlist_id for p in CURATED_MUSIC_PLAYLISTS]

    assert get_playlists_for_genre("nonexistent_genre_xyz") == []
    assert normalize_genre_id("nonexistent_genre_xyz") == ""
    assert get_curated_playlist_by_id("nonexistent_playlist_xyz") is None

    # Every declared alias must map to a valid canonical genre in GENRE_BY_ID
    for alias, target in GENRE_ID_ALIASES.items():
        assert target in GENRE_BY_ID, f"Alias {alias!r} points to invalid genre {target!r}"


def test_backward_compatible_music_playlists_exports():
    assert MAX_TRACKS == 500
    assert callable(fetch_playlist)
    assert callable(parse_ref)
    assert callable(get_genre_discovery_seeds)
    assert issubclass(PlaylistCancelled, PlaylistError)
    pl = Playlist("wy", "playlist", "3778678", "热歌榜")
    assert pl.source_name == "网易云音乐"
    assert get_genre_discovery_seeds("kpop") is not None


@pytest.mark.parametrize("target_file", [PLAYLISTS_FILE, TAXONOMY_FILE])
def test_zero_forbidden_hardware_hype_brand_or_legacy_strings(target_file: Path):
    source = target_file.read_text(encoding="utf-8-sig")
    tree = ast.parse(source)

    hw_hits = [
        f"line {idx}: {line.strip()}"
        for idx, line in enumerate(source.splitlines(), 1)
        if FORBIDDEN_HARDWARE_RE.search(line)
    ]
    assert not hw_hits, f"Forbidden hardware/model copy in {target_file.name}:\n" + "\n".join(hw_hits)

    hype_hits = [
        f"line {node.lineno}: {node.value!r}"
        for node in text_literals(tree)
        if HYPE.search(node.value)
    ]
    assert not hype_hits, f"Forbidden hype copy in {target_file.name}:\n" + "\n".join(hype_hits)

    brand_hits = [
        f"line {node.lineno}: {node.value!r}"
        for node in text_literals(tree)
        if BRAND.search(node.value)
    ]
    assert not brand_hits, f"Forbidden brand copy in {target_file.name}:\n" + "\n".join(brand_hits)

    legacy_hits = [
        f"line {idx}: {line.strip()}"
        for idx, line in enumerate(source.splitlines(), 1)
        if OLD_NAME.search(line)
    ]
    assert not legacy_hits, f"Legacy name found in {target_file.name}:\n" + "\n".join(legacy_hits)
