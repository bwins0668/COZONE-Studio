"""Offline unit tests for JableAdapter against real sanitized fixtures (zero network)."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys

import pytest

from cozone.core.vhub_models import (
    DEFAULT_DESKTOP_UA,
    VhubChallengeError,
    VhubSiteAdapter,
    VhubVideoItem,
)
from cozone.core.vhub_sites.jable import (
    JABLE_CARDS_JS,
    JABLE_CATEGORIES,
    JableAdapter,
    create_adapter,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
MANIFEST_FIXTURE = FIXTURES / "probe_manifest.json"
LIST_FIXTURE = FIXTURES / "jable_list.html"
DETAIL_FIXTURE = FIXTURES / "jable_detail.html"

EXPECTED_DETAIL_HLS = (
    "https://akuma-trstin.mushroomtrack.com/hls/"
    "naR-nHllnYDZN9Y8vdKtTw/1796140853/63000/63744/63744.m3u8"
)


def _jable_manifest_entry() -> dict:
    manifest = json.loads(MANIFEST_FIXTURE.read_text(encoding="utf-8"))
    for entry in manifest["candidates"]:
        if entry.get("key") == "jable":
            return entry
    raise AssertionError("jable entry missing from probe_manifest.json")


def test_jable_adapter_factory_metadata_and_no_webengine_import() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, JableAdapter)
    assert isinstance(adapter, VhubSiteAdapter)
    assert adapter.key == "jable"
    assert adapter.title == "Jable.TV"
    assert adapter.mirrors == ("https://jable.tv",)
    assert adapter.active_base == "https://jable.tv"
    assert adapter.requires_webengine_catalog is True
    assert adapter.requires_webengine_stream is True
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_jable_adapter_categories_and_urls_match_manifest() -> None:
    entry = _jable_manifest_entry()
    adapter = create_adapter()

    cats = adapter.categories()
    assert len(cats) == len(JABLE_CATEGORIES) == len(entry["categories"])
    assert [
        {"key": c.key, "label": c.label, "path_or_tid": c.path_or_tid}
        for c in cats
    ] == entry["categories"]

    # List & pagination URLs
    assert adapter.build_list_url() == "https://jable.tv/latest-updates/"
    assert adapter.build_list_url("latest-updates", page=1) == "https://jable.tv/latest-updates/"
    assert adapter.build_list_url("latest-updates", page=2) == "https://jable.tv/latest-updates/2/"
    assert adapter.build_list_url("hot", page=1) == "https://jable.tv/hot/"
    assert adapter.build_list_url("hot", page=3) == "https://jable.tv/hot/3/"
    assert adapter.build_list_url("new-release", page=1) == "https://jable.tv/new-release/"
    assert adapter.build_list_url("chinese-subtitle", page=1) == "https://jable.tv/categories/chinese-subtitle/"
    assert adapter.build_list_url("chinese-subtitle", page=4) == "https://jable.tv/categories/chinese-subtitle/4/"
    # Unknown category falls back to default, page <= 0 clamps to 1
    assert adapter.build_list_url("nonexistent", page=0) == "https://jable.tv/latest-updates/"
    assert adapter.build_list_url("hot", page=2, base="https://mirror.jable.tv/") == "https://mirror.jable.tv/hot/2/"

    # Search URLs (page 1 full HTML route, page > 1 KVS async block template)
    assert adapter.build_search_url("DFE-117") == "https://jable.tv/search/DFE-117/"
    assert adapter.build_search_url("DFE 117", page=1) == "https://jable.tv/search/DFE%20117/"
    assert adapter.build_search_url("DFE-117", page=2) == (
        "https://jable.tv/search/DFE-117/"
        "?mode=async&function=get_block&block_id=list_videos_videos_list_search_result&from=2"
    )
    assert adapter.build_search_url("中文字幕", page=3) == (
        "https://jable.tv/search/%E4%B8%AD%E6%96%87%E5%AD%97%E5%B9%95/"
        "?mode=async&function=get_block&block_id=list_videos_videos_list_search_result&from=3"
    )
    assert adapter.build_search_url("", page=1) == "https://jable.tv/latest-updates/"
    assert adapter.build_search_url("   ", page=2) == "https://jable.tv/latest-updates/2/"


def test_jable_adapter_parse_catalog_html_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    entry = _jable_manifest_entry()
    adapter = create_adapter()
    html = LIST_FIXTURE.read_text(encoding="utf-8")

    page = adapter.parse_catalog_html(html, base_url="https://jable.tv/latest-updates/", page=1)
    assert page.site_key == "jable"
    assert page.page == 1
    assert len(page.items) == entry["catalog_item_count"] == 24
    assert page.has_next is True
    assert len(page.categories) == len(JABLE_CATEGORIES)

    # First 3 items match probe_manifest sample_items exactly
    for item, sample in zip(page.items[:3], entry["sample_items"], strict=True):
        assert item.title == sample["title"]
        assert item.url == sample["url"]
        assert item.cover_url == sample["cover_url"]
        assert item.duration == sample["duration"]
        assert item.badge == sample["badge"]

    # Every one of the 24 cards must be clean, non-placeholder, with code & preview_url
    seen_ids: set[str] = set()
    for item in page.items:
        assert item.site_key == "jable"
        assert item.video_id and item.video_id not in seen_ids
        seen_ids.add(item.video_id)
        assert item.url == f"https://jable.tv/videos/{item.video_id}/"
        assert item.cover_url.startswith("https://assets-cdn.jable.tv/contents/videos_screenshots/")
        assert "placeholder" not in item.cover_url.lower()
        assert item.preview_url.startswith("https://assets-cdn.jable.tv/contents/videos_screenshots/")
        assert item.preview_url.endswith("_preview.mp4")
        assert re.match(r"^\d{1,2}:\d{2}(?::\d{2})?$", item.duration)
        assert item.badge == "HD"
        assert item.code == item.video_id.upper()
        cov_hdrs = item.cover_headers_dict()
        assert cov_hdrs["User-Agent"] == DEFAULT_DESKTOP_UA
        assert "Referer" not in cov_hdrs

    # Last page detection on pagination (fixture max page is 1677)
    last_page = adapter.parse_catalog_html(html, base_url="https://jable.tv/latest-updates/1677/", page=1677)
    assert len(last_page.items) == 24
    assert last_page.has_next is False


def test_jable_adapter_parse_catalog_html_filters_ads_placeholders_and_deduplicates() -> None:
    adapter = create_adapter()
    snippet = """
    <div class="row">
      <!-- Real sponsor ad card shape from Jable sidebar -->
      <div class="video-img-box mb-e-20">
        <div class="img-box cover-md">
          <a target="_blank" href="https://t.fluxtrck.site/c1/promo">
            <img class="lazyload" src="https://assets-cdn.jable.tv/assets/images/placeholder-md.jpg"
                 data-src="https://assets-cdn.jable.tv/assets/images/252/427-240-3.gif">
          </a>
        </div>
        <div class="detail">
          <h6 class="title"><a href="https://t.fluxtrck.site/c1/promo">Sponsor Ad</a></h6>
        </div>
      </div>

      <!-- External spoof card with /videos/ path -->
      <div class="video-img-box mb-e-20">
        <div class="img-box">
          <a href="https://ads.exoclick.com/videos/fake-001/">
            <img data-src="https://assets-cdn.jable.tv/contents/videos_screenshots/1/1/320x180/1.jpg">
          </a>
        </div>
        <div class="detail"><h6 class="title"><a href="https://ads.exoclick.com/videos/fake-001/">Fake</a></h6></div>
      </div>

      <!-- Placeholder-only cover without data-src must be skipped -->
      <div class="video-img-box mb-e-20">
        <div class="img-box">
          <a href="https://jable.tv/videos/skip-001/">
            <img src="https://assets-cdn.jable.tv/assets/images/placeholder-md.jpg">
          </a>
        </div>
        <div class="detail"><h6 class="title"><a href="https://jable.tv/videos/skip-001/">SKIP-001 Bad</a></h6></div>
      </div>

      <!-- Genuine relative /s0/videos/ card with custom badge & entity-escaped title -->
      <div class="video-img-box mb-e-20">
        <div class="img-box cover-md">
          <a href="/s0/videos/ssni-123/">
            <img class="lazyload" src="https://assets-cdn.jable.tv/assets/images/placeholder-md.jpg"
                 data-src="https://assets-cdn.jable.tv/contents/videos_screenshots/1000/1234/320x180/1.jpg"
                 data-preview="https://assets-cdn.jable.tv/contents/videos_screenshots/1000/1234/1234_preview.mp4">
            <span class="ribbon-top-left">中文字幕</span>
            <div class="absolute-bottom-right"><span class="label">1:45:10</span></div>
          </a>
        </div>
        <div class="detail">
          <h6 class="title"><a href="/s0/videos/ssni-123/">SSNI-123 A &amp; B Title</a></h6>
        </div>
      </div>

      <!-- Duplicate of ssni-123 via canonical URL must be deduplicated -->
      <div class="video-img-box mb-e-20">
        <div class="img-box cover-md">
          <a href="https://jable.tv/videos/ssni-123/">
            <img data-src="https://assets-cdn.jable.tv/contents/videos_screenshots/1000/1234/320x180/1.jpg">
            <div class="absolute-bottom-right"><span class="label">1:45:10</span></div>
          </a>
        </div>
        <div class="detail">
          <h6 class="title"><a href="https://jable.tv/videos/ssni-123/">SSNI-123 Duplicate</a></h6>
        </div>
      </div>
    </div>
    """
    page = adapter.parse_catalog_html(snippet, base_url="https://jable.tv/latest-updates/", page=1)
    assert len(page.items) == 1
    item = page.items[0]
    assert item.video_id == "ssni-123"
    assert item.url == "https://jable.tv/videos/ssni-123/"
    assert item.title == "SSNI-123 A & B Title"
    assert item.code == "SSNI-123"
    assert item.badge == "中文字幕"
    assert item.duration == "1:45:10"
    assert item.preview_url.endswith("1234_preview.mp4")
    assert page.has_next is False

    # Empty or Cloudflare HTML returns empty page cleanly
    empty_page = adapter.parse_catalog_html("<title>Just a moment...</title>", page=2)
    assert empty_page.items == ()
    assert empty_page.page == 2
    assert empty_page.has_next is False


def test_jable_adapter_catalog_js_and_parse_catalog_js() -> None:
    adapter = create_adapter()
    js = adapter.catalog_js()
    assert js == JABLE_CARDS_JS
    assert ".video-img-box" in js
    assert "data-src" in js
    assert "data-preview" in js
    assert ".pagination" in js

    # Object payload returned by JABLE_CARDS_JS
    obj_payload = json.dumps(
        {
            "items": [
                {
                    "url": "https://jable.tv/s0/videos/dfe-117/",
                    "cover": "https://assets-cdn.jable.tv/contents/videos_screenshots/63000/63744/320x180/1.jpg",
                    "preview": "https://assets-cdn.jable.tv/contents/videos_screenshots/63000/63744/63744_preview.mp4",
                    "title": "DFE-117 請深喉幹我 求你了。 真野祈",
                    "duration": "1:56:05",
                    "badge": "HD",
                },
                {
                    # Ad/forbidden rows must be dropped
                    "url": "https://t.fluxtrck.site/videos/bad-1/",
                    "cover": "https://assets-cdn.jable.tv/assets/images/252/427-240-3.gif",
                    "title": "Ad",
                },
                {
                    # SSRF loopback cover must be dropped
                    "url": "https://jable.tv/videos/bad-2/",
                    "cover": "http://127.0.0.1/cover.jpg",
                    "title": "Bad SSRF",
                },
                {
                    # Placeholder cover must be dropped
                    "url": "https://jable.tv/videos/bad-3/",
                    "cover": "https://assets-cdn.jable.tv/assets/images/placeholder-md.jpg",
                    "title": "Bad Placeholder",
                },
            ],
            "has_next": True,
        },
        ensure_ascii=False,
    )
    page = adapter.parse_catalog_js(obj_payload, base_url="https://jable.tv/latest-updates/", page=2)
    assert page is not None
    assert page.site_key == "jable"
    assert page.page == 2
    assert page.has_next is True
    assert len(page.items) == 1
    first = page.items[0]
    assert first.video_id == "dfe-117"
    assert first.url == "https://jable.tv/videos/dfe-117/"
    assert first.code == "DFE-117"
    assert first.duration == "1:56:05"
    assert first.badge == "HD"
    assert first.preview_url.endswith("63744_preview.mp4")

    # Plain list payload also supported
    list_payload = json.dumps(
        [
            {
                "url": "/videos/waaa-714/",
                "cover_url": "https://assets-cdn.jable.tv/contents/videos_screenshots/63000/63690/320x180/1.jpg",
                "preview_url": "https://assets-cdn.jable.tv/contents/videos_screenshots/63000/63690/63690_preview.mp4",
                "title": "WAAA-714 Sample",
                "duration": "2:07:37",
            }
        ]
    )
    page2 = adapter.parse_catalog_js(list_payload, page=1)
    assert page2 is not None
    assert len(page2.items) == 1
    assert page2.items[0].video_id == "waaa-714"
    assert page2.items[0].code == "WAAA-714"
    assert page2.items[0].badge == "HD"
    assert page2.has_next is False

    # Empty / malformed payloads return None
    assert adapter.parse_catalog_js("[]") is None
    assert adapter.parse_catalog_js('{"items": [], "has_next": false}') is None
    assert adapter.parse_catalog_js("{not-json") is None
    assert adapter.parse_catalog_js(None) is None


def test_jable_adapter_parse_stream_html_fixture() -> None:
    assert DETAIL_FIXTURE.is_file()
    entry = _jable_manifest_entry()
    adapter = create_adapter()
    detail_html = DETAIL_FIXTURE.read_text(encoding="utf-8")

    item = VhubVideoItem(
        site_key="jable",
        video_id="dfe-117",
        title="DFE-117 請深喉幹我 求你了。 真野祈",
        url="https://jable.tv/videos/dfe-117/",
        cover_url="https://assets-cdn.jable.tv/contents/videos_screenshots/63000/63744/320x180/1.jpg",
        duration="1:56:05",
        badge="HD",
        code="DFE-117",
        preview_url="https://assets-cdn.jable.tv/contents/videos_screenshots/63000/63744/63744_preview.mp4",
    )
    res = adapter.parse_stream_html(detail_html, item)
    assert res is not None
    assert res.url == EXPECTED_DETAIL_HLS
    assert res.is_hls is True
    assert res.headers == entry["stream_headers"] == {"User-Agent": DEFAULT_DESKTOP_UA}
    assert res.code == "DFE-117"
    assert res.title == item.title
    assert res.preview_url == item.preview_url

    cand_urls = [c.url for c in res.candidates]
    assert cand_urls == [EXPECTED_DETAIL_HLS]
    # Must never leak Plyr hover thumbnail VTT (.ts), ad splash, or related video previews
    assert all("thumbvtt" not in u for u in cand_urls)
    assert all("exosrv" not in u for u in cand_urls)
    assert all("preview.mp4" not in u for u in cand_urls)

    # Blank item title/code falls back to detail page metadata
    bare_item = VhubVideoItem(
        site_key="jable",
        video_id="dfe-117",
        title="",
        url="https://jable.tv/videos/dfe-117/",
        cover_url="",
    )
    res_bare = adapter.parse_stream_html(detail_html, bare_item)
    assert res_bare is not None
    assert res_bare.url == EXPECTED_DETAIL_HLS
    assert res_bare.title == "DFE-117 請深喉幹我 求你了。 真野祈"
    assert res_bare.code == "DFE-117"


def test_jable_adapter_parse_stream_html_raw_script_only_and_security() -> None:
    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="jable",
        video_id="waaa-714",
        title="WAAA-714 Raw HTML",
        url="https://jable.tv/videos/waaa-714/",
        cover_url="",
    )

    # Raw Tier-1 server HTML (before Plyr JS sets <video src>, with escaped slashes)
    raw_html = r"""
    <!DOCTYPE html>
    <html><head><title>WAAA-714 - Jable.TV</title></head>
    <body>
      <video id="player" playsinline></video>
      <script>
        var hlsUrl = "https:\/\/cdn-01.mushroomtrack.com\/hls\/tok123\/1796999999\/63000\/63690\/63690.m3u8";
        var vttUrl = "https:\/\/cdn-01.mushroomtrack.com\/hls\/tok123\/1796999999\/63000\/63690\/thumbvtt.ts";
      </script>
    </body></html>
    """
    res = adapter.parse_stream_html(raw_html, item)
    assert res is not None
    assert res.url == "https://cdn-01.mushroomtrack.com/hls/tok123/1796999999/63000/63690/63690.m3u8"
    assert res.is_hls is True
    assert res.code == "WAAA-714"
    assert len(res.candidates) == 1

    # Blocked ad / SSRF / forbidden URLs must be rejected
    bad_html = """
    <script>
      var hlsUrl = 'http://127.0.0.1:8080/internal.m3u8';
      var hlsUrl = 'https://ads.exoclick.com/ad/stream.m3u8';
      var hlsUrl = 'https://instagram.com/reel/1/video.m3u8';
      var hlsUrl = 'https://51cg1.com/hls/bad.m3u8';
    </script>
    """
    assert adapter.parse_stream_html(bad_html, item) is None
    assert adapter.parse_stream_html("<html><body>No player here</body></html>", item) is None


def test_jable_adapter_detects_cloudflare_and_age_gate_challenges() -> None:
    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="jable",
        video_id="dfe-117",
        title="DFE-117",
        url="https://jable.tv/videos/dfe-117/",
        cover_url="",
    )

    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as cf_exc:
        adapter.parse_stream_html(cf_html, item)
    assert cf_exc.value.kind == "cloudflare"
    assert cf_exc.value.url == item.url

    age_html = "<html><head><title>Notice</title></head><body><div>已滿18歲請點擊進入</div></body></html>"
    with pytest.raises(VhubChallengeError) as age_exc:
        adapter.parse_stream_html(age_html, item)
    assert age_exc.value.kind == "age_gate"


def test_jable_adapter_tier1_cookie_bearing_http_mock_session() -> None:
    list_bytes = LIST_FIXTURE.read_bytes()
    detail_bytes = DETAIL_FIXTURE.read_bytes()

    class _Resp:
        def __init__(self, body: bytes, url: str, status_code: int = 200) -> None:
            self._body = body
            self.url = url
            self.status_code = status_code
            self.encoding = "utf-8"

        def iter_content(self, chunk_size: int = 65536):
            yield self._body

        def close(self) -> None:
            pass

    class _Sess:
        def __init__(self) -> None:
            self.requests: list[tuple[str, dict[str, str]]] = []

        def get(self, url: str, *, headers=None, **kwargs):
            self.requests.append((url, dict(headers or {})))
            if "/videos/" in url:
                return _Resp(detail_bytes, url)
            if "cf_test" in url:
                return _Resp(b"<title>Just a moment...</title>cloudflare", url, status_code=403)
            return _Resp(list_bytes, url)

    sess = _Sess()
    adapter = create_adapter()

    # 1. Cookie-bearing catalog fetch resolves in Tier 1 without WebEngine
    cat_page = adapter.fetch_catalog(
        category="latest-updates",
        page=1,
        session=sess,
        cookies={"cf_clearance": "sample_token"},
    )
    assert len(cat_page.items) == 24
    assert cat_page.has_next is True
    assert "cf_clearance=sample_token" in sess.requests[-1][1].get("Cookie", "")

    # 2. Cookie-bearing stream resolution extracts mushroomtrack .m3u8 instantaneously in Tier 1
    res = adapter.resolve_stream_static(
        cat_page.items[0],
        session=sess,
        cookies={"cf_clearance": "sample_token"},
    )
    assert res is not None
    assert res.url == EXPECTED_DETAIL_HLS
    assert res.headers == {"User-Agent": DEFAULT_DESKTOP_UA}
    assert "cf_clearance=sample_token" in sess.requests[-1][1].get("Cookie", "")

    # 3. Challenge status on HTTP raises VhubChallengeError so Tier 2 can take over
    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.fetch_catalog(query="cf_test", session=sess)
    assert exc_info.value.kind == "cloudflare"
