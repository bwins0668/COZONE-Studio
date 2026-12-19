"""v1.2.6 regression: restore QingMusic album/song sources and live catalogue fallbacks."""
from __future__ import annotations

import inspect
import json
from urllib.parse import parse_qs, urlsplit

from cozone.core import free_music_hub as H
from cozone.core import qing_gateway as QG
from cozone.core import qing_music_provider as Q
from cozone.core.free_music_hub import FreeMusicTrack, deduplicate_and_rank_tracks
from cozone.core.media_transport import MetadataResponse


_ALBUM_ROWS = [
    ("002usg9o4GTAKf", "爱在西元前", 234),
    ("001mhQbn2eKHiR", "爸，我回来了", 235),
    ("0009BCJK1nRaad", "简单爱", 270),
    ("001MNqZU3YDLrE", "忍者", 158),
    ("0020qX4u2JJRxK", "开不了口", 284),
    ("002YzCdA2Hybr0", "上海一九四三", 195),
    ("000F0lmz1cBq4c", "对不起", 225),
    ("0046grpK0A1l9G", "威廉古堡", 236),
    ("00218ObD0yrANX", "双截棍", 201),
    ("000amRvH3wxv56", "安静", 334),
]


class _QqAlbumFetch:
    """Live-path QQ fixture: shc mirror + smartbox album + album track list."""

    def __init__(self):
        self.calls = []

    def __call__(self, url, **kwargs):
        parts = urlsplit(url)
        self.calls.append(parts.hostname)
        if parts.hostname == "shc.y.qq.com" and parts.path == "/soso/fcgi-bin/client_search_cp":
            body = {"data": {"song": {"list": [{
                "songname": "爱在西元前", "songmid": "002usg9o4GTAKf",
                "albumname": "范特西", "albummid": "000I5jJB3blWeN", "interval": 234,
                "singer": [{"name": "周杰伦"}],
            }]}}}
            return MetadataResponse(url, json.dumps(body).encode(), "application/json")
        if parts.hostname == "c.y.qq.com" and parts.path == "/splcloud/fcgi-bin/smartbox_new.fcg":
            body = {"data": {
                "album": {"itemlist": [{"mid": "000I5jJB3blWeN", "name": "范特西", "singer": "周杰伦"}]},
                "song": {"itemlist": []},
            }}
            return MetadataResponse(url, json.dumps(body).encode(), "application/json")
        if parts.hostname == "c.y.qq.com" and parts.path == "/v8/fcg-bin/fcg_v8_album_info_cp.fcg":
            rows = [{
                "songmid": mid, "songname": name, "albummid": "000I5jJB3blWeN",
                "albumname": "范特西", "interval": dur, "singer": [{"name": "周杰伦"}],
            } for mid, name, dur in _ALBUM_ROWS]
            return MetadataResponse(url, json.dumps({"data": {"list": rows}}).encode(), "application/json")
        raise AssertionError("unexpected request: " + url)


class _KugouFallbackFetch:
    def __init__(self):
        self.calls = []

    def __call__(self, url, **kwargs):
        parts = urlsplit(url)
        self.calls.append((parts.hostname, parts.path))
        if parts.hostname == "songsearch.kugou.com" and parts.path == "/song_search_v2":
            return MetadataResponse(url, json.dumps({"status": 1, "data": {"lists": []}}).encode(),
                                    "application/json")
        if parts.hostname == "msearch.kugou.com" and parts.path == "/api/v3/search/song":
            assert parse_qs(parts.query).get("keyword") == ["周杰伦 范特西"]
            body = {"status": 1, "data": {"info": [{
                "hash": "66b756fb1331807b032ef97f7ba9948e",
                "sqhash": "3573a42b814b38b92042521e8f02d0d2",
                "songname": "爱在西元前", "singername": "周杰伦",
                "album_name": "范特西", "duration": 234,
            }]}}
            return MetadataResponse(url, json.dumps(body).encode(), "text/html;charset=utf-8")
        raise AssertionError("unexpected request: " + url)


def test_qq_live_search_uses_shc_and_expands_album_tracklist():
    fetch = _QqAlbumFetch()
    provider = Q.QingLineProvider(source_id="tx", provider_id="qing_tx", name="fixture", fetch=fetch)
    # Simulate production (non-fixture transport) so the live fallback path runs.
    provider._fixture_transport = False
    page = provider.search("周杰伦 范特西", limit=12)
    assert [item.title for item in page.items] == [name for _, name, _ in _ALBUM_ROWS]
    assert all(item.creators == ("周杰伦",) for item in page.items)
    assert all(item.album == "范特西" for item in page.items)
    assert "shc.y.qq.com" in fetch.calls and "c.y.qq.com" in fetch.calls


def test_kugou_search_falls_back_to_https_mobile_catalogue():
    fetch = _KugouFallbackFetch()
    provider = Q.QingLineProvider(source_id="kg", provider_id="qing_kg", name="fixture", fetch=fetch)
    page = provider.search("周杰伦 范特西", limit=8)
    assert len(page.items) == 1
    item = page.items[0]
    assert (item.title, item.creators, item.album) == ("爱在西元前", ("周杰伦",), "范特西")
    assert item.item_id == "66b756fb1331807b032ef97f7ba9948e"
    assert ("msearch.kugou.com", "/api/v3/search/song") in fetch.calls


def _track(source, title, artist, album, rid):
    return FreeMusicTrack(
        track_id=f"{source}:{rid}", source=source, rid=rid, title=title, artist=artist,
        album=album, duration_s=230, cover_url="https://img.example.test/cover.jpg",
        source_label=source, quality_hint="FLAC",
    )


def test_rank_prefers_official_album_tracks_over_same_name_covers():
    official = _track("qq", "爱在西元前", "周杰伦", "范特西", "002usg9o4GTAKf")
    pod = _track("wy", "泡泡范特西", "KEY.L刘聪", "泡泡范特西", "2706953322")
    junk = _track("kw", "范特西的cp被抓走了", "音箱宝藏", "蛋仔派对", "449961470")
    ranked = deduplicate_and_rank_tracks([junk, pod, official], query="范特西")
    assert ranked[0].track_id == official.track_id

    official_qing = _track("qq", "晴天", "周杰伦", "叶惠美", "0039MnYb0qxYhV")
    cover_qing = _track("wy", "晴天", "Jay", "晴天", "999001")
    ranked_qing = deduplicate_and_rank_tracks([cover_qing, official_qing], query="周杰伦 晴天")
    assert ranked_qing[0].track_id == official_qing.track_id


def test_qing_gateway_prefers_qt_node():
    assert QG.BASES[0] == "https://qt.haitangw.net/v1"
    assert "https://musicserver.haitangw.cc/v1" in QG.BASES


def test_search_timeouts_allow_full_platform_wave():
    assert H._FIRST_WAVE_GRACE_S >= 3.0
    assert H._PER_SOURCE_SEARCH_TIMEOUT_S >= 4.0
    assert H._FEDERATED_SEARCH_TIMEOUT_S >= 6.0
    from cozone.core import music_downloader as MD

    sig = inspect.signature(MD.search_music)
    assert sig.parameters["first_wave_grace_s"].default >= 3.0
    assert sig.parameters["federated_timeout_s"].default >= 6.0


def test_music_page_exposes_source_manager_button():
    from cozone.gui.studio.page_music import MusicHubPage

    source = inspect.getsource(MusicHubPage)
    assert "self.sources_btn" in source
    assert "def _open_music_sources" in source
    assert "AggregationSourcesDialog" in source
