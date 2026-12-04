"""Offline unit tests for EpornerAdapter against real sanitized fixtures (zero network)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core.vhub_models import DEFAULT_DESKTOP_UA, VhubChallengeError, VhubVideoItem
from cozone.core.vhub_sites.eporner import (
    EPORNER_CATEGORIES,
    EpornerAdapter,
    build_xhr_url,
    compute_xhr_hash,
    create_adapter,
    extract_xhr_params,
    parse_catalog_json,
    parse_xhr_json,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "eporner_list.json"
DETAIL_FIXTURE = FIXTURES / "eporner_detail.html"
XHR_FIXTURE = FIXTURES / "eporner_xhr.json"


class _MockResp:
    def __init__(self, body: bytes | str, *, status_code: int = 200, url: str = "") -> None:
        self._bytes = body.encode("utf-8") if isinstance(body, str) else body
        self.status_code = status_code
        self.url = url
        self.encoding = "utf-8"

    def iter_content(self, chunk_size: int = 65536):
        del chunk_size
        yield self._bytes

    def close(self) -> None:
        pass


class _MockSession:
    def __init__(self, responder) -> None:
        self._responder = responder
        self.requests: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, *, headers=None, **kwargs):
        del kwargs
        hdrs = dict(headers or {})
        self.requests.append((url, hdrs))
        return self._responder(url, hdrs)

    def close(self) -> None:
        pass


def _ref_base36(val: int) -> str:
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    if val == 0:
        return "0"
    out: list[str] = []
    while val:
        val, rem = divmod(val, 36)
        out.append(chars[rem])
    return "".join(reversed(out))


def test_adapter_metadata_factory_and_lite_safety() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, EpornerAdapter)
    assert adapter.key == "eporner"
    assert adapter.title == "Eporner"
    assert adapter.mirrors == ("https://www.eporner.com",)
    assert adapter.active_base == "https://www.eporner.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules

    with pytest.raises(ValueError):
        EpornerAdapter(mirrors=("http://127.0.0.1:8080",))
    with pytest.raises(ValueError):
        EpornerAdapter(mirrors=("https://www.instagram.com",))
    with pytest.raises(ValueError):
        EpornerAdapter(mirrors=("",))


def test_categories_and_url_builders() -> None:
    adapter = create_adapter()
    cats = adapter.categories()
    assert tuple(cats) == EPORNER_CATEGORIES
    assert [c.key for c in cats] == [
        "top-weekly",
        "latest",
        "top-rated",
        "most-popular",
        "japanese",
        "4k",
    ]

    # Default / top-weekly list URL
    u_default = adapter.build_list_url()
    sp = urlsplit(u_default)
    qs = parse_qs(sp.query)
    assert sp.scheme == "https"
    assert sp.netloc == "www.eporner.com"
    assert sp.path == "/api/v2/video/search/"
    assert qs == {
        "per_page": ["24"],
        "page": ["1"],
        "thumbsize": ["big"],
        "order": ["top-weekly"],
        "format": ["json"],
    }

    # Query-backed category with pagination
    u_jp = adapter.build_list_url("japanese", page=3)
    qs_jp = parse_qs(urlsplit(u_jp).query)
    assert qs_jp["query"] == ["japanese"]
    assert qs_jp["order"] == ["top-weekly"]
    assert qs_jp["page"] == ["3"]

    u_4k = adapter.build_list_url("4k", page=0)
    qs_4k = parse_qs(urlsplit(u_4k).query)
    assert qs_4k["query"] == ["4k"]
    assert qs_4k["page"] == ["1"]

    # Extra ordering + unknown fallback
    assert parse_qs(urlsplit(adapter.build_list_url("top-monthly", page=2)).query)["order"] == ["top-monthly"]
    assert parse_qs(urlsplit(adapter.build_list_url("unknown-tab")).query)["order"] == ["top-weekly"]

    # Search URL
    u_search = adapter.build_search_url("asian 4k", page=2)
    sp_s = urlsplit(u_search)
    qs_s = parse_qs(sp_s.query)
    assert sp_s.path == "/api/v2/video/search/"
    assert qs_s == {
        "per_page": ["24"],
        "page": ["2"],
        "thumbsize": ["big"],
        "query": ["asian 4k"],
        "format": ["json"],
    }

    # Empty search falls back to top-weekly
    qs_empty = parse_qs(urlsplit(adapter.build_search_url("   ", page=1)).query)
    assert qs_empty["order"] == ["top-weekly"]
    assert "query" not in qs_empty


def test_parse_catalog_json_real_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    raw_text = LIST_FIXTURE.read_text(encoding="utf-8")
    page = parse_catalog_json(raw_text)

    assert page.site_key == "eporner"
    assert page.page == 1
    assert page.has_next is True
    assert len(page.categories) == 6
    assert len(page.items) == 24

    first = page.items[0]
    assert first.site_key == "eporner"
    assert first.video_id == "MLzSE1mYmkS"
    assert first.title == "Ourdream | Busty Asian And Her Friend FUCK This Lucky Guy (FFM)"
    assert first.url == "https://www.eporner.com/video-MLzSE1mYmkS/ourdream-busty-asian-and-her-friend-fuck-this-lucky-guy-ffm/"
    assert first.cover_url == "https://static-ca-cdn.eporner.com/thumbs/static4/1/18/189/18927046/8_360.jpg"
    assert first.duration == "12:50"
    assert first.badge == "HD"
    assert first.cover_headers_dict()["User-Agent"] == DEFAULT_DESKTOP_UA

    assert page.items[1].video_id == "mDsKJtc2jQt"
    assert page.items[1].duration == "2:28"
    assert page.items[2].video_id == "QoU864fbY8v"
    assert page.items[2].duration == "7:40"

    # Every parsed item must have valid URL, non-empty cover & duration
    for item in page.items:
        assert item.url.startswith("https://www.eporner.com/video-")
        assert item.cover_url.startswith("https://")
        assert item.cover_url.endswith("_360.jpg")
        assert item.duration
        assert item.cover_headers_dict()["User-Agent"]

    # Adapter parse_catalog_html delegates to JSON parser identically
    adapter = create_adapter()
    via_html = adapter.parse_catalog_html(raw_text, page=1)
    assert via_html == page


def test_parse_catalog_json_badges_pagination_and_security() -> None:
    payload = {
        "page": 3,
        "per_page": 24,
        "total_pages": 3,
        "total_count": 50,
        "videos": [
            {
                "id": "vid4k001",
                "title": "SSIS-888 <b>Ultra</b> 4K Demo &amp; Test",
                "keywords": "4k, japanese, uhd",
                "rate": "3.50",
                "url": "/video-vid4k001/ultra-4k-demo/",
                "length_sec": 3725,
                "length_min": "",
                "thumbs": [
                    {"size": "medium", "width": 320, "height": 180, "src": "https://static-ca-cdn.eporner.com/small.jpg"},
                    {"size": "big", "width": 640, "height": 360, "src": "https://static-ca-cdn.eporner.com/big_360.jpg"},
                ],
            },
            {
                "id": "vidSD002",
                "title": "Standard Clip",
                "keywords": "amateur, homemade",
                "rate": "2.90",
                "url": "https://www.eporner.com/video-vidSD002/standard-clip/",
                "length_sec": 95,
                "length_min": "0:00",
                "default_thumb": {"size": "big", "width": 640, "height": 360, "src": "https://static-ca-cdn.eporner.com/sd.jpg"},
            },
            {
                "id": "vid4k001",
                "title": "Duplicate ID should be skipped",
                "url": "https://www.eporner.com/video-vid4k001/dup/",
            },
            {
                "id": "badLoopback",
                "title": "SSRF blocked",
                "url": "http://127.0.0.1/video-bad/",
            },
            {
                "id": "badInsta",
                "title": "Compliance blocked",
                "url": "https://www.instagram.com/reel/abc/",
            },
            {
                "id": "badAd",
                "title": "Ad blocked",
                "url": "https://syndication.exoclick.com/video/123/",
            },
        ],
    }

    page = parse_catalog_json("\ufeff" + json.dumps(payload))
    assert page.page == 3
    assert page.has_next is False
    assert len(page.items) == 2

    item_4k = page.items[0]
    assert item_4k.video_id == "vid4k001"
    assert item_4k.title == "SSIS-888 Ultra 4K Demo & Test"
    assert item_4k.code == "SSIS-888"
    assert item_4k.badge == "4K"
    assert item_4k.duration == "1:02:05"
    assert item_4k.url == "https://www.eporner.com/video-vid4k001/ultra-4k-demo/"
    assert item_4k.cover_url == "https://static-ca-cdn.eporner.com/big_360.jpg"

    item_sd = page.items[1]
    assert item_sd.video_id == "vidSD002"
    assert item_sd.badge == ""
    assert item_sd.duration == "1:35"

    # Empty string & empty videos list
    empty_page = parse_catalog_json("   ", page=2)
    assert empty_page.items == ()
    assert empty_page.page == 2
    assert empty_page.has_next is False

    no_vids = parse_catalog_json({"videos": [], "total_pages": 10, "page": 1})
    assert no_vids.items == ()
    assert no_vids.has_next is False

    with pytest.raises(ValueError):
        parse_catalog_json("[1, 2, 3]")


def test_extract_xhr_params_and_compute_xhr_hash() -> None:
    assert DETAIL_FIXTURE.is_file()
    detail_html = DETAIL_FIXTURE.read_text(encoding="utf-8")

    extracted = extract_xhr_params(detail_html)
    assert extracted == ("MLzSE1mYmkS", "c44872a7482f099471e2a7f11929f1ac")
    vid, raw_hash = extracted

    expected_b36 = "".join(_ref_base36(int(raw_hash[i : i + 8], 16)) for i in range(0, 32, 8))
    b36 = compute_xhr_hash(raw_hash)
    assert b36 == expected_b36
    assert b36 == compute_xhr_hash(raw_hash.upper() + "  ")

    xhr_url = build_xhr_url(vid, b36)
    assert xhr_url == (
        f"https://www.eporner.com/xhr/video/{vid}"
        f"?hash={b36}&domain=www.eporner.com&fallback=false&embed=false&supportedFormats=hls,mp4"
    )

    # Edge cases for compute_xhr_hash
    assert compute_xhr_hash("0" * 32) == "0000"
    assert compute_xhr_hash("ffffffff" * 4) == "1z141z3" * 4
    for bad in ("", "abc", "g" * 32, "a" * 31, "a" * 33):
        with pytest.raises(ValueError):
            compute_xhr_hash(bad)

    # Fallback variants & non-matching user.hash
    embed_html = '<script>EP.user.hash="00000000000000000000000000000000"; var vid = "AbCdEf12345"; var hash = "0123456789ABCDEF0123456789abcdef";</script>'
    assert extract_xhr_params(embed_html) == ("AbCdEf12345", "0123456789abcdef0123456789abcdef")

    dbl_quote_html = 'EP.video.player.vid = "XYZ98765432"; EP.video.player.hash = "deadbeef00112233445566778899aabb";'
    assert extract_xhr_params(dbl_quote_html) == ("XYZ98765432", "deadbeef00112233445566778899aabb")

    assert extract_xhr_params("<html><body>EP.user.hash=false;</body></html>") is None
    assert extract_xhr_params("") is None


def test_parse_xhr_json_real_fixture() -> None:
    assert XHR_FIXTURE.is_file()
    xhr_text = XHR_FIXTURE.read_text(encoding="utf-8")
    item = VhubVideoItem(
        site_key="eporner",
        video_id="MLzSE1mYmkS",
        title="Ourdream | Busty Asian And Her Friend FUCK This Lucky Guy (FFM)",
        url="https://www.eporner.com/video-MLzSE1mYmkS/ourdream-busty-asian-and-her-friend-fuck-this-lucky-guy-ffm/",
        cover_url="https://static-ca-cdn.eporner.com/thumbs/static4/1/18/189/18927046/8_360.jpg",
    )

    res = parse_xhr_json(xhr_text, item)
    assert res is not None
    assert res.is_hls is True
    assert res.url.startswith("https://dash-s3-c50-ca-cdn.eporner.com/hls/v3/18927046-")
    assert "master.m3u8" in res.url
    assert res.headers == {"User-Agent": DEFAULT_DESKTOP_UA}
    assert res.title == item.title
    # tiles.vtt is seekbar thumbnail sprites, NOT subtitles
    assert res.subtitles == ()

    # 1 adaptive HLS + 5 MP4 variants sorted descending (1080P -> 720P -> 480P -> 360P -> 240P)
    assert len(res.candidates) == 6
    assert res.candidates[0].is_hls is True
    assert res.candidates[0].url == res.url
    assert res.candidates[0].label == "自适应 HLS"

    mp4_cands = res.candidates[1:]
    assert all(not c.is_hls for c in mp4_cands)
    assert [c.quality for c in mp4_cands] == ["1080P", "720P", "480P", "360P", "240P"]
    assert mp4_cands[0].url.endswith("18927046-1080p.mp4")
    assert mp4_cands[1].url.endswith("18927046-720p.mp4")
    assert mp4_cands[4].url.endswith("18927046-240p.mp4")


def test_parse_xhr_json_edge_cases_and_security() -> None:
    # MP4-only with 4K 60fps, 4K 30fps, 1080p, AV1, and blocked SSRF/ad/forbidden entries
    mp4_only = {
        "available": True,
        "sources": {
            "mp4": {
                "720p HD": {"labelShort": "720p", "src": "https://cdn.eporner.com/v-720p.mp4"},
                "2160p 4K": {"labelShort": "4K", "src": "https://cdn.eporner.com/v-2160p.mp4"},
                "2160p(60) 4K": {"labelShort": "4K 60fps", "src": "https://cdn.eporner.com/v-2160p60.mp4"},
                "bad_ssrf": {"labelShort": "1080p", "src": "http://127.0.0.1/internal-1080p.mp4"},
                "bad_insta": {"labelShort": "1080p", "src": "https://scontent.cdninstagram.com/x.mp4"},
                "bad_ad": {"labelShort": "1080p", "src": "https://cdn.exoclick.com/ad-1080p.mp4"},
            },
            "av1": {
                "1080p HD": {"labelShort": "1080p", "src": "https://cdn.eporner.com/v-1080p-av1.mp4"},
            },
        },
    }
    res = parse_xhr_json(mp4_only)
    assert res is not None
    assert res.is_hls is False
    assert res.url == "https://cdn.eporner.com/v-2160p60.mp4"
    assert [c.url for c in res.candidates] == [
        "https://cdn.eporner.com/v-2160p60.mp4",
        "https://cdn.eporner.com/v-2160p.mp4",
        "https://cdn.eporner.com/v-720p.mp4",
        "https://cdn.eporner.com/v-1080p-av1.mp4",
    ]
    assert res.candidates[0].quality == "4K"
    assert "60fps" in res.candidates[0].label

    assert parse_xhr_json({"available": False, "sources": mp4_only["sources"]}) is None
    assert parse_xhr_json({"available": True, "sources": {}}) is None
    assert parse_xhr_json("not valid json") is None
    assert parse_xhr_json("") is None


def test_fetch_catalog_and_resolve_stream_static_offline_e2e() -> None:
    list_bytes = LIST_FIXTURE.read_bytes()
    detail_bytes = DETAIL_FIXTURE.read_bytes()
    xhr_bytes = XHR_FIXTURE.read_bytes()

    expected_b36 = compute_xhr_hash("c44872a7482f099471e2a7f11929f1ac")

    def responder(url: str, headers: dict[str, str]):
        del headers
        if "/api/v2/video/search/" in url:
            return _MockResp(list_bytes, status_code=200, url=url)
        if "/video-MLzSE1mYmkS/" in url:
            return _MockResp(detail_bytes, status_code=200, url=url)
        if "/xhr/video/MLzSE1mYmkS" in url:
            return _MockResp(xhr_bytes, status_code=200, url=url)
        raise AssertionError(f"Unexpected URL requested: {url}")

    sess = _MockSession(responder)
    adapter = create_adapter()

    # 1. Catalog fetch via JSON API
    catalog = adapter.fetch_catalog(category="top-weekly", page=1, session=sess)
    assert len(catalog.items) == 24
    assert catalog.has_next is True
    assert len(sess.requests) == 1
    assert "/api/v2/video/search/" in sess.requests[0][0]

    # 2. Stream resolution via detail HTML -> base36 hash -> /xhr/video/{vid}
    first_item = catalog.items[0]
    stream = adapter.resolve_stream_static(
        first_item,
        session=sess,
        cookies={"ep_demo": "ok"},
    )
    assert stream is not None
    assert stream.is_hls is True
    assert "master.m3u8" in stream.url
    assert len(stream.candidates) == 6
    assert stream.headers == {"User-Agent": DEFAULT_DESKTOP_UA}
    assert stream.title == first_item.title

    assert len(sess.requests) == 3
    detail_req_url, detail_req_hdrs = sess.requests[1]
    xhr_req_url, xhr_req_hdrs = sess.requests[2]
    assert detail_req_url == first_item.url
    assert "ep_demo=ok" in detail_req_hdrs.get("Cookie", "")
    assert xhr_req_url == (
        f"https://www.eporner.com/xhr/video/MLzSE1mYmkS"
        f"?hash={expected_b36}&domain=www.eporner.com&fallback=false&embed=false&supportedFormats=hls,mp4"
    )
    assert xhr_req_hdrs.get("Referer") == first_item.url
    assert "ep_demo=ok" in xhr_req_hdrs.get("Cookie", "")


def test_resolve_stream_static_failures_challenge_and_direct_fast_path() -> None:
    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="eporner",
        video_id="MLzSE1mYmkS",
        title="Sample",
        url="https://www.eporner.com/video-MLzSE1mYmkS/sample/",
        cover_url="",
    )

    # Missing vid/hash in detail HTML -> returns None without issuing XHR call
    sess_no_params = _MockSession(lambda url, _h: _MockResp("<html><body>no player</body></html>", url=url))
    assert adapter.resolve_stream_static(item, session=sess_no_params) is None
    assert len(sess_no_params.requests) == 1

    # Cloudflare challenge raises VhubChallengeError
    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    sess_cf = _MockSession(lambda url, _h: _MockResp(cf_html, status_code=403, url=url))
    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.resolve_stream_static(item, session=sess_cf)
    assert exc_info.value.kind == "cloudflare"

    # Cancellation stops before hitting network
    class _ForbiddenSession:
        def get(self, *args, **kwargs):
            raise AssertionError("network must not be called")

    with pytest.raises(RuntimeError):
        adapter.resolve_stream_static(item, session=_ForbiddenSession(), stop=lambda: True)

    # direct_play_url fast path skips HTTP completely
    direct_item = VhubVideoItem(
        site_key="eporner",
        video_id="direct1",
        title="Direct Item",
        url="https://www.eporner.com/video-direct1/",
        cover_url="",
        direct_play_url="https://cdn.eporner.com/direct/master.m3u8",
    )
    direct_res = adapter.resolve_stream_static(direct_item, session=_ForbiddenSession())
    assert direct_res is not None
    assert direct_res.url == "https://cdn.eporner.com/direct/master.m3u8"
    assert direct_res.is_hls is True
