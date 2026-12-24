"""v1.3.0 S08 offline tests: Aggregate Music Hub cross-platform candidate fallback & overhead cleanup.

Covers:
1. Normalized cross-platform same-song matching (artist + title + duration±3s) across
   QQ / NetEase / Kugou / Kuwo / Migu without erasing per-platform rows for filter pills.
2. Strict cover / live / remix / instrumental non-merging guard (including studio titles
   containing 'Alive', 'Live Forever', 'Demons', 'Discover', and distinct part numbers).
3. Official original artist & album hits outranking covers, remixes, and live recordings
   (v1.2.6 contract preserved alongside per-platform row preservation).
4. Deterministic candidate failover ordering, transparent lossless failover in
   FreeMusicHub.resolve_stream with zero redundant search calls, and SSRF / RS02 rejection.
5. Dead playback-only overhead cleanup (lazy cover cache, cached SSLContext, 64-byte
   direct-audio magic peek in Bileizhen, and public symbol / UTF-8 LF hygiene).
"""
from __future__ import annotations

import io
import json
from pathlib import Path
import socket
from types import ModuleType, SimpleNamespace
import sys
from urllib.parse import parse_qs, urlsplit
import urllib.request

import pytest

from cozone.core import free_music_hub as H
from cozone.core import music_downloader as MD
from cozone.core import music_live_clusters as MLC
from cozone.core.aggregation_models import CatalogItem
from cozone.core.free_music_hub import (
    CROSS_PLATFORM_DURATION_TOLERANCE_S,
    CROSS_PLATFORM_SOURCES,
    FreeMusicHub,
    FreeMusicTrack,
    attach_cross_platform_candidates,
    deduplicate_and_rank_tracks,
    iter_candidate_tracks,
    reset_music_node_breakers,
)
from cozone.core.music_lossless_router import clear_extra_lossless_resolvers
from cozone.core.music_playback import PlaybackError
from cozone.core.qing_gateway import QingGateway, QingGatewayError
from cozone.core.qing_music_provider import reset_qing_circuit_breakers


@pytest.fixture(autouse=True)
def _strict_offline_isolation(monkeypatch: pytest.MonkeyPatch):
    """Forbid all real network/DNS I/O and isolate global circuit breakers."""

    def _forbid(*args, **kwargs):
        raise AssertionError(f"S08 offline test attempted real socket/DNS I/O: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid)
    reset_music_node_breakers()
    reset_qing_circuit_breakers()
    MLC.reset_live_cluster_breakers()
    clear_extra_lossless_resolvers()
    yield
    reset_music_node_breakers()
    reset_qing_circuit_breakers()
    MLC.reset_live_cluster_breakers()
    clear_extra_lossless_resolvers()


def _mk(
    source: str,
    rid: str,
    title: str,
    artist: str,
    *,
    album: str = "",
    duration_s: int = 240,
    cover_url: str = "https://img.example.test/cover.jpg",
    quality_hint: str = "FLAC",
    candidate_tracks: tuple[FreeMusicTrack, ...] = (),
) -> FreeMusicTrack:
    return FreeMusicTrack(
        track_id=f"{source}:{rid}",
        source=source,
        rid=rid,
        title=title,
        artist=artist,
        album=album,
        duration_s=duration_s,
        cover_url=cover_url,
        source_label=H._source_label(source),
        quality_hint=quality_hint,
        candidate_tracks=candidate_tracks,
    )


class _EmptyRegistry:
    def providers(self):
        return []


class _CountingRegistry:
    def __init__(self, items_by_provider: dict[str, list[CatalogItem]]):
        self.calls: list[tuple[str, str]] = []
        self._provs = []
        for pid, items in items_by_provider.items():
            def _make_search(_pid: str = pid, _items: list[CatalogItem] = items):
                def _search(q: str, *_a, **_kw):
                    self.calls.append((_pid, q))
                    return SimpleNamespace(items=list(_items))
                return _search

            self._provs.append(SimpleNamespace(info=SimpleNamespace(id=pid), search=_make_search()))

    def providers(self):
        return list(self._provs)


# ============================================================================
# 1. Normalized Cross-Platform Matching & Per-Platform Row Preservation
# ============================================================================


def test_attach_cross_platform_candidates_links_all_five_platforms_without_erasing_rows() -> None:
    assert CROSS_PLATFORM_SOURCES == ("qq", "wy", "kw", "kg", "mg")
    assert CROSS_PLATFORM_DURATION_TOLERANCE_S == 3

    # Provide tracks in scrambled order across all 5 aggregate platforms within ±3s
    raw = [
        _mk("mg", "mg001", "晴天", "周杰伦", album="叶惠美", duration_s=266),  # -3s boundary
        _mk("kg", "kg001", "晴天", "周杰伦", album="叶惠美", duration_s=272),  # +3s boundary vs 269
        _mk("kw", "kw001", "晴天", "周杰伦", album="叶惠美", duration_s=269),
        _mk("wy", "186016", "晴天", "周杰伦 (Jay Chou)", album="叶惠美", duration_s=269),
        _mk("qq", "0039MnYb0qxYhV", "晴天", "周杰伦", album="叶惠美", duration_s=269),
    ]

    linked = attach_cross_platform_candidates(raw)

    # Every per-platform row and order is preserved (for platform filter pills!)
    assert [t.track_id for t in linked] == [t.track_id for t in raw]
    assert {t.source for t in linked} == {"qq", "wy", "kw", "kg", "mg"}

    by_src = {t.source: t for t in linked}
    # QQ (269s) matches all 4 peers (269, 269, 272 [+3s], 266 [-3s]) in deterministic failover order!
    assert [c.source for c in by_src["qq"].candidate_tracks] == ["wy", "kw", "kg", "mg"]
    # NetEase (269s) matches qq, kw, kg, mg in deterministic order!
    assert [c.source for c in by_src["wy"].candidate_tracks] == ["qq", "kw", "kg", "mg"]
    # Migu (266s) matches qq (269, diff=3), wy (269, diff=3), kw (269, diff=3), NOT kg (272, diff=6 > 3)!
    assert [c.source for c in by_src["mg"].candidate_tracks] == ["qq", "wy", "kw"]
    # Kugou (272s) matches qq/wy/kw (diff=3), NOT mg (diff=6 > 3)!
    assert [c.source for c in by_src["kg"].candidate_tracks] == ["qq", "wy", "kw"]

    # Every attached candidate is a leaf copy (zero nested candidate_tracks) & hashable & idempotent
    for tr in linked:
        assert isinstance(hash(tr), int)
        for cand in tr.candidate_tracks:
            assert cand.candidate_tracks == ()
            assert cand.source != tr.source
            assert cand.track_id != tr.track_id
    assert attach_cross_platform_candidates(linked) == linked


def test_normalized_matching_handles_unicode_remaster_multi_artist_and_duration_boundary() -> None:
    # 1. Fullwidth NFKC + Remaster edition + "The Eagles" vs "Eagles"
    tr_qq = _mk("qq", "e1", "Ｈｏｔｅｌ　Ｃａｌｉｆｏｒｎｉａ", "Eagles", duration_s=391)
    tr_wy = _mk("wy", "e2", "hotel california (2013 Remaster)", "The Eagles", duration_s=390)
    tr_kw = _mk("kw", "e3", "Hotel California - Remastered", "Eagles", duration_s=394)  # +3s vs qq
    tr_kg_far = _mk("kg", "e4", "Hotel California", "Eagles", duration_s=395)  # +4s vs qq (>3s!)
    linked_hc = attach_cross_platform_candidates([tr_qq, tr_wy, tr_kw, tr_kg_far])
    by_id = {t.track_id: t for t in linked_hc}
    assert [c.source for c in by_id["qq:e1"].candidate_tracks] == ["wy", "kw"]
    assert "kg:e4" not in {c.track_id for c in by_id["qq:e1"].candidate_tracks}

    # 2. Multi-artist order & separator normalization + nested OST bracket stripping
    duet_qq = _mk("qq", "d1", "千里之外", "周杰伦 / 费玉清", duration_s=256)
    duet_wy = _mk("wy", "d2", "千里之外", "费玉清、周杰伦", duration_s=257)
    duet_kw = _mk("kw", "d3", "千里之外", "周杰伦 feat. 费玉清", duration_s=255)
    solo_kg = _mk("kg", "d4", "千里之外", "周杰伦", duration_s=256)  # solo != duet
    linked_duet = attach_cross_platform_candidates([duet_qq, duet_wy, duet_kw, solo_kg])
    duet_map = {t.track_id: t for t in linked_duet}
    assert [c.track_id for c in duet_map["qq:d1"].candidate_tracks] == ["wy:d2", "kw:d3"]
    assert duet_map["kg:d4"].candidate_tracks == ()

    # 3. Nested OST brackets + unknown duration_s=0 match
    fish_qq = _mk("qq", "f1", "大鱼", "周深", duration_s=313)
    fish_wy = _mk("wy", "f2", "大鱼 (动画电影《大鱼海棠》印象曲)", "周深", duration_s=0)
    linked_fish = attach_cross_platform_candidates([fish_qq, fish_wy])
    assert [c.track_id for c in linked_fish[0].candidate_tracks] == ["wy:f2"]
    assert [c.track_id for c in linked_fish[1].candidate_tracks] == ["qq:f1"]

    # 4. Distinct movement/part numbers in brackets MUST NOT collapse or merge!
    mov1 = _mk("qq", "m1", "Symphony No. 5 (Movement 1)", "Berliner Philharmoniker", duration_s=440)
    mov2 = _mk("wy", "m2", "Symphony No. 5 (Movement 2)", "Berliner Philharmoniker", duration_s=440)
    linked_mov = attach_cross_platform_candidates([mov1, mov2])
    assert linked_mov[0].candidate_tracks == ()
    assert linked_mov[1].candidate_tracks == ()

    # 5. Studio titles containing 'Alive', 'Live Forever', 'Demons', 'Discover' MUST merge normally
    for title, artist in (
        ("Alive", "Sia"),
        ("Live Forever", "Oasis"),
        ("Demons", "Imagine Dragons"),
        ("Discover", "Daft Punk"),
    ):
        a = _mk("qq", f"a_{title}", title, artist, duration_s=210)
        b = _mk("wy", f"b_{title}", title, artist, duration_s=211)
        res = attach_cross_platform_candidates([a, b])
        assert [c.track_id for c in res[0].candidate_tracks] == [b.track_id], f"False variant block on {title!r}"

    # 6. Synthetic IDs & non-aggregate preview sources never link as lossless candidates
    real_qq = _mk("qq", "real1", "渡口", "蔡琴", duration_s=248)
    synth_wy = _mk("wy", "seed_01", "渡口", "蔡琴", duration_s=248)
    preview_dz = _mk("deezer", "999", "渡口", "蔡琴", duration_s=248, quality_hint="MP3 试听")
    linked_guard = attach_cross_platform_candidates([real_qq, synth_wy, preview_dz])
    assert linked_guard[0].candidate_tracks == ()
    assert linked_guard[1].candidate_tracks == ()
    assert linked_guard[2].candidate_tracks == ()


# ============================================================================
# 2. Cover / Live / Remix / Instrumental Non-Merging Guard
# ============================================================================


@pytest.mark.parametrize(
    ("variant_title", "variant_artist", "variant_album"),
    [
        ("晴天 (Live)", "周杰伦", "叶惠美"),
        ("晴天 - Live", "周杰伦", "叶惠美"),
        ("晴天 Live", "周杰伦", "叶惠美"),
        ("晴天 (现场版)", "周杰伦", "叶惠美"),
        ("晴天 (Unplugged)", "周杰伦", "叶惠美"),
        ("晴天", "周杰伦", "地表最强演唱会 Live"),
        ("晴天 (Cover)", "周杰伦", "叶惠美"),
        ("晴天 (翻唱)", "周杰伦", "叶惠美"),
        ("晴天 (原唱: 周杰伦)", "小阿七", "热门翻唱"),
        ("晴天", "周杰伦", "热门翻唱合集"),
        ("晴天 (DJ版)", "周杰伦", "叶惠美"),
        ("晴天 (Remix)", "周杰伦", "叶惠美"),
        ("晴天 (伴奏)", "周杰伦", "叶惠美"),
        ("晴天 (Instrumental)", "周杰伦", "叶惠美"),
        ("晴天 (Acoustic)", "周杰伦", "叶惠美"),
        ("晴天 (Demo)", "周杰伦", "叶惠美"),
        ("晴天", "Jay", "晴天"),
    ],
)
def test_cover_live_remix_non_merging_guard_blocks_false_candidate_links(
    variant_title: str,
    variant_artist: str,
    variant_album: str,
) -> None:
    studio_qq = _mk("qq", "0039MnYb0qxYhV", "晴天", "周杰伦", album="叶惠美", duration_s=269)
    variant_wy = _mk("wy", "998877", variant_title, variant_artist, album=variant_album, duration_s=269)

    linked = attach_cross_platform_candidates([studio_qq, variant_wy])
    assert len(linked) == 2
    assert linked[0].candidate_tracks == (), f"Studio track falsely linked with variant {variant_title!r}"
    assert linked[1].candidate_tracks == (), f"Variant {variant_title!r} falsely linked with studio track"


def test_two_live_or_two_cover_tracks_are_never_auto_merged_across_platforms() -> None:
    live_qq = _mk("qq", "l1", "晴天 (Live)", "周杰伦", album="2004无与伦比演唱会", duration_s=280)
    live_wy = _mk("wy", "l2", "晴天 (Live)", "周杰伦", album="2013魔天伦演唱会", duration_s=281)
    cover_qq = _mk("qq", "c1", "晴天 (翻唱)", "小阿七", album="翻唱", duration_s=260)
    cover_wy = _mk("wy", "c2", "晴天 (翻唱)", "小阿七", album="翻唱", duration_s=260)

    linked = attach_cross_platform_candidates([live_qq, live_wy, cover_qq, cover_wy])
    assert all(tr.candidate_tracks == () for tr in linked)


# ============================================================================
# 3. Official Original Artist & Album Over Cover/Remix Ranking + Pill Preservation
# ============================================================================


def test_official_original_artist_and_album_outrank_covers_while_preserving_platform_rows() -> None:
    official_qq = _mk("qq", "0039MnYb0qxYhV", "晴天", "周杰伦", album="叶惠美", duration_s=269)
    official_wy = _mk("wy", "186016", "晴天", "周杰伦", album="叶惠美", duration_s=269)
    official_kg = _mk("kg", "kg_qt", "晴天", "周杰伦", album="叶惠美", duration_s=270)
    official_kw = _mk("kw", "kw_qt", "晴天", "周杰伦", album="叶惠美", duration_s=268)
    official_mg = _mk("mg", "mg_qt", "晴天", "周杰伦", album="叶惠美", duration_s=269)
    dup_qq = _mk("qq", "dup_qq_qt", "晴天", "周杰伦", album="", duration_s=269, cover_url="")  # lower-metadata same-platform duplicate
    cover_orig_tag = _mk("wy", "cov1", "晴天 (原唱: 周杰伦)", "小阿七", album="热门翻唱", duration_s=269)
    cover_alias = _mk("kw", "cov2", "晴天", "Jay", album="晴天", duration_s=269)
    remix_tr = _mk("kg", "rem1", "晴天 (Remix)", "周杰伦", album="热歌Remix", duration_s=269)
    live_tr = _mk("wy", "liv1", "晴天 (Live)", "周杰伦", album="无与伦比演唱会", duration_s=280)

    ranked = deduplicate_and_rank_tracks(
        [cover_orig_tag, remix_tr, live_tr, cover_alias, official_mg, official_kg, dup_qq, official_kw, official_wy, official_qq],
        query="周杰伦 晴天",
        strict_unique_title=False,
    )

    # Top 5 rows are ALL 5 official studio platforms in priority order (QQ > WY > KW > KG > MG)
    assert [t.source for t in ranked[:5]] == ["qq", "wy", "kw", "kg", "mg"]
    assert all(t.artist == "周杰伦" and t.album == "叶惠美" and t.title == "晴天" for t in ranked[:5])

    # Same-platform duplicate on QQ was eliminated
    assert "qq:dup_qq_qt" not in {t.track_id for t in ranked}

    # All 5 official rows have the other 4 official platforms linked as candidates (never covers/live/remix!)
    top_qq = ranked[0]
    assert [c.source for c in top_qq.candidate_tracks] == ["wy", "kw", "kg", "mg"]
    assert not any(c.track_id in {"wy:cov1", "kw:cov2", "kg:rem1", "wy:liv1"} for c in top_qq.candidate_tracks)

    # v1.2.6 exact album contract: official album tracks outrank same-name covers/junk
    album_official = _mk("qq", "002usg9o4GTAKf", "爱在西元前", "周杰伦", album="范特西", duration_s=234)
    album_pod = _mk("wy", "2706953322", "泡泡范特西", "KEY.L刘聪", album="泡泡范特西", duration_s=210)
    album_junk = _mk("kw", "449961470", "范特西的cp被抓走了", "音箱宝藏", album="蛋仔派对", duration_s=190)
    ranked_album = deduplicate_and_rank_tracks([album_junk, album_pod, album_official], query="范特西")
    assert ranked_album[0].track_id == album_official.track_id

    # strict_unique_title=True (charts/playlists) still collapses to 1 row per base_title
    strict = deduplicate_and_rank_tracks([official_wy, official_qq, live_tr], strict_unique_title=True)
    assert len(strict) == 1
    assert strict[0].track_id == official_qq.track_id


# ============================================================================
# 4. Candidate Failover Ordering, Zero Redundant Search & SSRF Guard
# ============================================================================


def test_candidate_failover_ordering_prioritizes_lossless_and_canonical_platform_rank() -> None:
    primary_mg = _mk("mg", "m1", "渡口", "蔡琴", duration_s=248)
    lossy_qq = _mk("qq", "q1", "渡口", "蔡琴", duration_s=248, quality_hint="MP3 128k")
    flac_kg = _mk("kg", "k1", "渡口", "蔡琴", duration_s=248, quality_hint="FLAC")
    flac_wy = _mk("wy", "w1", "渡口", "蔡琴", duration_s=248, quality_hint="Hi-Res")
    flac_kw = _mk("kw", "w2", "渡口", "蔡琴", duration_s=248, quality_hint="FLAC")

    linked = attach_cross_platform_candidates([primary_mg, lossy_qq, flac_kg, flac_wy, flac_kw])
    # Lossless-capable candidates come first in canonical order (wy -> kw -> kg), then lossy-hint qq
    assert [c.source for c in linked[0].candidate_tracks] == ["wy", "kw", "kg", "qq"]

    # iter_candidate_tracks yields primary followed by deduped valid candidates (skipping synthetic/self)
    synthetic = _mk("wy", "seed_bad", "渡口", "蔡琴", duration_s=248)
    custom = _mk(
        "qq",
        "q1",
        "渡口",
        "蔡琴",
        duration_s=248,
        candidate_tracks=(flac_wy, flac_wy, synthetic, flac_kw),
    )
    chain = iter_candidate_tracks(custom)
    assert [t.track_id for t in chain] == ["qq:q1", "wy:w1", "kw:w2"]


def test_search_tracks_preserves_filter_pill_counts_and_transparently_fails_over_without_extra_search(
    tmp_path: Path,
) -> None:
    reg = _CountingRegistry(
        {
            "qing_tx": [CatalogItem("qing_tx", "0039MnYb0qxYhV", "music", "晴天", creators=("周杰伦",), album="叶惠美", duration=269)],
            "qing_wy": [CatalogItem("qing_wy", "186016", "music", "晴天", creators=("周杰伦",), album="叶惠美", duration=269)],
            "qing_kw": [CatalogItem("qing_kw", "778899", "music", "晴天", creators=("周杰伦",), album="叶惠美", duration=269)],
            "qing_kg": [CatalogItem("qing_kg", "kg_hash_01", "music", "晴天", creators=("周杰伦",), album="叶惠美", duration=270)],
            "qing_mg": [CatalogItem("qing_mg", "mg_600547", "music", "晴天", creators=("周杰伦",), album="叶惠美", duration=268)],
        }
    )

    attempts: list[tuple[str, str, str]] = []

    class _FailoverFakeGateway:
        def resolve(self, source: str, rid: str, tier: str, **_kw):
            attempts.append((source, rid, tier))
            # QQ returns only lossy MP3 (no lossless), NetEase fails lossless, Kuwo succeeds with FLAC!
            if source == "qq" and tier == "exhigh":
                return {"url": "https://cdn.example.test/qq_320.mp3"}
            if source == "kw" and tier == "lossless":
                return {"url": "https://cdn.example.test/kw_778899.flac"}
            return {}

    hub = FreeMusicHub(
        registry=reg,
        gateway=_FailoverFakeGateway(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=False,
        enable_live_clusters=False,
        enable_universal_fallback=False,
    )

    # Search via music_downloader.search_music verifies platform filter pill source_counts stay intact!
    search_res = MD.search_music("周杰伦 晴天", hub=hub)
    assert search_res.source_counts == {"qq": 1, "wy": 1, "kw": 1, "kg": 1, "mg": 1}
    primary = search_res.tracks[0]
    assert primary.source == "qq"
    assert [c.source for c in primary.candidate_tracks] == ["wy", "kw", "kg", "mg"]

    # Reset search call counter to prove resolve_stream issues ZERO redundant search calls!
    reg.calls.clear()
    stream = hub.resolve_stream(primary, quality="lossless")

    assert reg.calls == [], f"Expected 0 redundant search calls during candidate failover, got {reg.calls}"
    assert stream.url == "https://cdn.example.test/kw_778899.flac"
    assert stream.source == "kw"
    assert stream.codec == "flac"
    assert stream.actual_quality == "lossless"
    assert stream.fallback_used is True
    # Strict deterministic failover order: qq -> wy -> kw (stopped immediately on kw FLAC hit!)
    assert attempts == [
        ("qq", "0039MnYb0qxYhV", "lossless"),
        ("wy", "186016", "lossless"),
        ("kw", "778899", "lossless"),
    ]


def test_real_qing_gateway_uses_attached_candidates_before_search_and_enforces_ssrf_and_rs02_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reg = _CountingRegistry(
        {
            "qing_wy": [CatalogItem("qing_wy", "186016", "music", "晴天", creators=("周杰伦",), album="叶惠美", duration=269)],
            "qing_kw": [CatalogItem("qing_kw", "778899", "music", "晴天", creators=("周杰伦",), album="叶惠美", duration=269)],
            "qing_kg": [CatalogItem("qing_kg", "kg_01", "music", "晴天", creators=("周杰伦",), album="叶惠美", duration=269)],
        }
    )

    gw_calls: list[tuple[str, str, str]] = []

    class _SsrfAndFailoverQing(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, source: str, rid: str, level: str, *, cancel=None, timeout=12.0, fresh=False):
            _ = (cancel, timeout, fresh)
            gw_calls.append((source, rid, level))
            # Primary QQ returns RS02 18s trial -> must be blocked!
            if source == "qq":
                return {"url": "http://ws.stream.qqmusic.qq.com/RS020039MnYb0qxYhV.mp3"}
            # Candidate #1 (NetEase) returns SSRF private/metadata IP -> must be blocked!
            if source == "wy":
                return {"url": "http://169.254.169.254/latest/meta-data/secret.flac"}
            # Candidate #2 (Kuwo) returns SSRF loopback IP -> must be blocked!
            if source == "kw":
                return {"url": "http://127.0.0.1:8080/internal.flac"}
            # Candidate #3 (Kugou) returns genuine public FLAC -> MUST win!
            if source == "kg" and level == "lossless":
                return {"url": "https://cdn.kugou.example/kg_01_lossless.flac"}
            return {}

    hub = FreeMusicHub(
        registry=reg,
        gateway=_SsrfAndFailoverQing(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=False,
        enable_live_clusters=False,
        enable_universal_fallback=False,
    )
    hub._http_json_get = lambda *_a, **_kw: {}  # type: ignore[method-assign]

    wy_cand = _mk("wy", "186016", "晴天", "周杰伦", album="叶惠美", duration_s=269)
    kw_cand = _mk("kw", "778899", "晴天", "周杰伦", album="叶惠美", duration_s=269)
    kg_cand = _mk("kg", "kg_01", "晴天", "周杰伦", album="叶惠美", duration_s=269)
    primary_qq = _mk(
        "qq",
        "0039MnYb0qxYhV",
        "晴天",
        "周杰伦",
        album="叶惠美",
        duration_s=269,
        candidate_tracks=(wy_cand, kw_cand, kg_cand),
    )

    stream = hub.resolve_stream(primary_qq, quality="lossless")
    assert reg.calls == [], "Attached candidates must satisfy failover without triggering provider search"
    assert stream.url == "https://cdn.kugou.example/kg_01_lossless.flac"
    assert stream.source == "kg"
    assert stream.codec == "flac"
    assert stream.fallback_used is True

    # If ALL candidates return SSRF/private URLs, resolve_stream MUST fail closed!
    class _AllSsrfQing(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, source: str, rid: str, level: str, *, cancel=None, timeout=12.0, fresh=False):
            _ = (source, rid, level, cancel, timeout, fresh)
            return {"url": "http://10.0.0.1/private.flac"}

    class _DeadMetingOpener:
        def open(self, *_a, **_kw):
            raise OSError("meting offline")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: _DeadMetingOpener())
    hub_ssrf = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_AllSsrfQing(),
        cache_path=tmp_path / "covers2.json",
        hydrate_covers=False,
        verify_streams=False,
        enable_live_clusters=False,
        enable_universal_fallback=False,
    )
    hub_ssrf._http_json_get = lambda *_a, **_kw: {"url": "http://192.168.1.50/lan.flac", "br": 999}  # type: ignore[method-assign]
    with pytest.raises(PlaybackError):
        hub_ssrf.resolve_stream(primary_qq, quality="lossless")


def test_live_clusters_reuses_attached_netease_id_when_primary_is_qq(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_cluster_args: list[tuple[str, str]] = []

    fake_mod = ModuleType("cozone.core.music_live_clusters")
    fake_mod.MIN_FULL_TRACK_BYTES = 1_200_000  # type: ignore[attr-defined]
    fake_mod.is_trial_or_invalid_stream_url = lambda _u: False  # type: ignore[attr-defined]
    fake_mod.verify_full_audio_stream = lambda *_a, **_kw: (True, {"total_bytes": 32_000_000, "codec": "flac", "status": 206})  # type: ignore[attr-defined]

    def _fake_live(title, artist="", *, source="", rid="", quality="hires", proxy=None, stop=None):
        _ = (title, artist, quality, proxy, stop)
        seen_cluster_args.append((source, rid))
        return {
            "url": "https://m801.music.126.net/direct_by_wy_id.flac",
            "codec": "flac",
            "actual_quality": "hires",
            "source": "wy",
            "total_bytes": 32_000_000,
        }

    fake_mod.resolve_via_live_lossless_clusters = _fake_live  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cozone.core.music_live_clusters", fake_mod)

    class _UnusedQing(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, *_a, **_kw):
            raise AssertionError("QingGateway should not run after live cluster hit")

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_UnusedQing(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )
    wy_cand = _mk("wy", "186016", "晴天", "周杰伦", duration_s=269)
    qq_primary = _mk("qq", "0039MnYb0qxYhV", "晴天", "周杰伦", duration_s=269, candidate_tracks=(wy_cand,))
    stream = hub.resolve_stream(qq_primary, quality="hires")

    assert seen_cluster_args == [("wy", "186016")]
    assert stream.url == "https://m801.music.126.net/direct_by_wy_id.flac"


# ============================================================================
# 5. Dead Playback-Only Overhead Cleanup & File Hygiene Verification
# ============================================================================


def test_dead_overhead_cleanup_lazy_cover_cache_ssl_reuse_and_bounded_bileizhen_peek(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. FreeMusicHub.__init__ defers disk read of free_music_covers.json until cover cache is accessed
    cache_file = tmp_path / "free_music_covers.json"
    cache_file.write_text(
        json.dumps({"qq-hot-top": {"url": "https://img.example.test/hot.jpg", "expires_at": 9_999_999_999.0}}),
        encoding="utf-8",
    )
    hub = FreeMusicHub(registry=_EmptyRegistry(), cache_path=cache_file, hydrate_covers=False)
    assert hub._cover_cache_loaded is False
    assert hub._cover_cache == {}
    # On explicit cover lookup, lazy load activates cleanly
    assert hub._get_cached_cover("qq-hot-top") == "https://img.example.test/hot.jpg"
    assert hub._cover_cache_loaded is True

    # 2. music_live_clusters._ssl_context() reuses cached SSLContext across calls
    ctx1 = MLC._ssl_context()
    ctx2 = MLC._ssl_context()
    assert ctx1 is ctx2

    # 3. BileizhenNeteaseCluster._query_level_url reads only 64 bytes on direct audio responses (never 64KB!)
    read_sizes: list[int] = []

    class _TrackingDirectAudioResp:
        status = 200
        code = 200
        headers = {"Content-Type": "audio/flac"}
        url = "https://m801.music.126.net/direct_stream.flac"

        def __init__(self):
            self._buf = io.BytesIO(b"fLaC\x00\x00\x00\x22" + b"\x00" * 4096)

        def read(self, n: int = -1) -> bytes:
            read_sizes.append(n)
            return self._buf.read(n)

        def close(self) -> None:
            return None

    monkeypatch.setattr(MLC, "_open_request", lambda *_a, **_kw: _TrackingDirectAudioResp())
    cluster = MLC.BileizhenNeteaseCluster()
    cand_url, _cov, is_outage = cluster._query_level_url("186016", "lossless")
    assert cand_url == "https://m801.music.126.net/direct_stream.flac"
    assert is_outage is False
    assert read_sizes == [MLC._RANGE_PROBE_BYTES], f"Expected single 64B peek, got reads={read_sizes}"

    # 4. UTF-8 LF hygiene across owned files
    for fp in (Path(H.__file__).resolve(), Path(MLC.__file__).resolve(), Path(__file__).resolve()):
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {fp.name}"
        assert b"\r\n" not in raw, f"CRLF line endings in {fp.name}"
        raw.decode("utf-8")
