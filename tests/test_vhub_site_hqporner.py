"""100% offline unit tests for HQPornerAdapter against real sanitized fixtures (zero network)."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from cozone.core.vhub_models import (
    DEFAULT_DESKTOP_UA,
    VhubChallengeError,
    VhubSiteAdapter,
    VhubVideoItem,
)
from cozone.core.vhub_sites.hqporner import (
    HQPORNER_BASE,
    HQPORNER_CATEGORIES,
    HQPornerAdapter,
    create_adapter,
    extract_embed_url,
    parse_embed_html,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "hqporner_list.html"
DETAIL_FIXTURE = FIXTURES / "hqporner_detail.html"
EMBED_FIXTURE = FIXTURES / "hqporner_embed.html"
MANIFEST_FIXTURE = FIXTURES / "probe_manifest.json"


class _MockResponse:
    def __init__(self, body: bytes, *, url: str, status_code: int = 200, encoding: str = "utf-8") -> None:
        self._body = body
        self.url = url
        self.status_code = status_code
        self.encoding = encoding

    def iter_content(self, chunk_size: int = 65536):
        for offset in range(0, len(self._body), chunk_size):
            yield self._body[offset : offset + chunk_size]

    def close(self) -> None:
        return


def test_hqporner_adapter_metadata_factory_and_lite_safety() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, HQPornerAdapter)
    assert isinstance(adapter, VhubSiteAdapter)
    assert adapter.key == "hqporner"
    assert adapter.title == "HQPorner"
    assert adapter.mirrors == ("https://hqporner.com",)
    assert adapter.active_base == HQPORNER_BASE
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False

    # Must never pull QtWebEngine into sys.modules (Lite-safe).
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_hqporner_categories_and_url_builders_match_manifest() -> None:
    adapter = create_adapter()
    manifest = json.loads(MANIFEST_FIXTURE.read_text(encoding="utf-8"))
    entry = next(c for c in manifest["candidates"] if c["key"] == "hqporner")

    cats = adapter.categories()
    assert len(cats) == len(HQPORNER_CATEGORIES) == len(entry["categories"])
    for cat, expected in zip(cats, entry["categories"], strict=True):
        assert cat.key == expected["key"]
        assert cat.label == expected["label"]
        assert cat.path_or_tid == expected["path_or_tid"]

    # List & pagination URLs
    assert adapter.build_list_url() == "https://hqporner.com/top"
    assert adapter.build_list_url("top", page=1) == "https://hqporner.com/top"
    assert adapter.build_list_url("top", page=2) == "https://hqporner.com/top/2"
    assert adapter.build_list_url("hdporn", page=3) == "https://hqporner.com/hdporn/3"
    assert adapter.build_list_url("4k", page=1) == "https://hqporner.com/category/4k-porn"
    assert adapter.build_list_url("4k", page=4) == "https://hqporner.com/category/4k-porn/4"
    assert adapter.build_list_url("60fps", page=2) == "https://hqporner.com/category/1080p-60fps/2"
    assert adapter.build_list_url("japanese", page=1) == "https://hqporner.com/category/japanese"
    assert adapter.build_list_url("/top/week", page=2) == "https://hqporner.com/top/week/2"
    assert adapter.build_list_url("top", page=2, base="https://hqporner.com/") == "https://hqporner.com/top/2"

    # Search URLs
    assert adapter.build_search_url("asian") == "https://hqporner.com/?q=asian&p=1"
    assert adapter.build_search_url("big tits", page=3) == "https://hqporner.com/?q=big+tits&p=3"
    assert adapter.build_search_url("   ", page=2) == "https://hqporner.com/top/2"

    # Headers match probe_manifest.json (UA-only)
    cov_hdrs = adapter.cover_headers("https://fastporndelivery.hqporner.com/imgs/63/25/eea03f9e1167292_main.jpg")
    assert cov_hdrs["User-Agent"] == DEFAULT_DESKTOP_UA
    assert "Referer" not in cov_hdrs
    st_hdrs = adapter.stream_headers("https://s77.bigcdn.cc/pubs/6b0ec59a914509.47000541/1080.mp4")
    assert st_hdrs == {"User-Agent": DEFAULT_DESKTOP_UA}


def test_hqporner_parse_catalog_html_real_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    adapter = create_adapter()
    html = LIST_FIXTURE.read_text(encoding="utf-8")

    page = adapter.parse_catalog_html(html, base_url="https://hqporner.com/top", page=1)
    assert page.site_key == "hqporner"
    assert page.page == 1
    assert page.has_next is True
    assert len(page.categories) == len(HQPORNER_CATEGORIES)
    assert len(page.items) == 50

    # Unique video URLs & IDs
    urls = [it.url for it in page.items]
    vids = [it.video_id for it in page.items]
    assert len(set(urls)) == 50
    assert len(set(vids)) == 50

    # Verify first 3 items in detail
    first, second, third = page.items[:3]
    assert first.site_key == "hqporner"
    assert first.video_id == "82041"
    assert first.title == "seduced by my stepmom"
    assert first.url == "https://hqporner.com/hdporn/82041-seduced_by_my_stepmom.html"
    assert first.cover_url == "https://fastporndelivery.hqporner.com/imgs/63/25/eea03f9e1167292_main.jpg"
    assert first.duration == "34:25"
    assert first.badge == "HD"
    assert first.cover_headers_dict()["User-Agent"] == DEFAULT_DESKTOP_UA

    assert second.video_id == "82719"
    assert second.title == "how to cum in sleeping stepsister"
    assert second.duration == "37:38"
    assert second.badge == "HD"

    assert third.video_id == "92567"
    assert third.title == "spring cumming!"
    assert third.duration == "40:09"

    # All 50 items must have non-empty title, valid HTTPS URL/cover, duration, and HD/4K badge
    for it in page.items:
        assert it.title
        assert it.url.startswith("https://hqporner.com/hdporn/")
        assert it.cover_url.startswith("https://fastporndelivery.hqporner.com/imgs/")
        assert it.duration
        assert it.badge in {"HD", "4K", "60FPS", "1440P", "1080P"}

    # Verify 4K badge detection on real 4K cards in the fixture
    by_id = {it.video_id: it for it in page.items}
    assert by_id["99052"].badge == "4K"
    assert by_id["90244"].badge == "4K"

    # Verify hour-long duration formatting (1h 10s -> 1:00:10, 2h 1m 13s -> 2:01:13)
    assert by_id["96783"].duration == "1:00:10"
    assert any(it.duration == "2:01:13" for it in page.items)


def test_hqporner_catalog_pagination_last_page_and_edge_cases() -> None:
    adapter = create_adapter()

    # Empty / malformed HTML returns empty page gracefully
    empty = adapter.parse_catalog_html("", page=1)
    assert empty.items == ()
    assert empty.has_next is False

    # Last page (pagination present without Next link) -> has_next=False
    last_page_html = """
    <html><body>
    <!-- Age Verification -->
    <section class="box feature">
      <a href="/hdporn/55555-sample_60fps_clip.html">
        <img id="cover_55555" src="//fastporndelivery.hqporner.com/imgs/1/2/abc_main.jpg" alt="Sample 60FPS Clip" />
      </a>
      <h3 class="meta-data-title"><a href="/hdporn/55555-sample_60fps_clip.html">Sample 60FPS Clip &amp; Fun</a></h3>
      <span class="icon fa-clock-o meta-data">12m 5s</span>
    </section>
    <ul class="actions pagination">
      <li><a href="/top/6" class="button pagi-btn">6</a></li>
      <li><span class="button pagi-btn-alt">7</span></li>
    </ul>
    </body></html>
    """
    page = adapter.parse_catalog_html(last_page_html, page=7)
    assert len(page.items) == 1
    assert page.items[0].video_id == "55555"
    assert page.items[0].title == "Sample 60FPS Clip & Fun"
    assert page.items[0].duration == "12:05"
    assert page.items[0].badge == "60FPS"
    assert page.has_next is False

    # Cloudflare challenge raises VhubChallengeError when 0 cards found
    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.parse_catalog_html(cf_html, page=1)
    assert exc_info.value.kind == "cloudflare"


def test_hqporner_hop1_extract_embed_url_from_detail_fixture() -> None:
    assert DETAIL_FIXTURE.is_file()
    detail_html = DETAIL_FIXTURE.read_text(encoding="utf-8")
    adapter = create_adapter()

    expected_embed = "https://mydaddy.cc/video/d9fc0cdb67638d50ca/"
    assert extract_embed_url(detail_html) == expected_embed
    assert adapter.extract_embed_url(detail_html) == expected_embed

    # Ad iframe alone must be ignored
    ad_only = (
        '<iframe src="https://go.mavrtracktor.com/smartpop/abc"></iframe>'
        '<iframe src="https://a.adtng.com/get/12345"></iframe>'
    )
    assert extract_embed_url(ad_only) == ""

    # Fallback: JS altPlayer/nativePlayer URL when iframe tag is missing
    js_only = "<script>url: '/blocks/altplayer.php?i=//mydaddy.cc/video/abcdef123456/'</script>"
    assert extract_embed_url(js_only) == "https://mydaddy.cc/video/abcdef123456/"

    # Reject forbidden & SSRF URLs inside playerWrapper
    bad_wrapper = (
        '<div id="playerWrapper">'
        '<iframe src="https://instagram.com/embed/123"></iframe>'
        '<iframe src="http://127.0.0.1:8080/video/1"></iframe>'
        "</div>"
    )
    assert extract_embed_url(bad_wrapper) == ""


def test_hqporner_hop2_parse_embed_html_from_embed_fixture() -> None:
    assert EMBED_FIXTURE.is_file()
    embed_html = EMBED_FIXTURE.read_text(encoding="utf-8")
    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="hqporner",
        video_id="82041",
        title="seduced by my stepmom",
        url="https://hqporner.com/hdporn/82041-seduced_by_my_stepmom.html",
        cover_url="https://fastporndelivery.hqporner.com/imgs/63/25/eea03f9e1167292_main.jpg",
    )

    for res in (parse_embed_html(embed_html, item), adapter.parse_embed_html(embed_html, item)):
        assert res is not None
        assert res.url == "https://s77.bigcdn.cc/pubs/6b0ec59a914509.47000541/1080.mp4"
        assert res.is_hls is False
        assert res.headers == {"User-Agent": DEFAULT_DESKTOP_UA}
        assert res.title == "seduced by my stepmom"
        # tile.vtt is a seek thumbnail sprite, not a subtitle track
        assert res.subtitles == ()

        assert len(res.candidates) == 3
        assert [(c.quality, c.label, c.url, c.is_hls) for c in res.candidates] == [
            ("1080P", "1080P", "https://s77.bigcdn.cc/pubs/6b0ec59a914509.47000541/1080.mp4", False),
            ("720P", "720P", "https://s77.bigcdn.cc/pubs/6b0ec59a914509.47000541/720.mp4", False),
            ("360P", "360P", "https://s77.bigcdn.cc/pubs/6b0ec59a914509.47000541/360.mp4", False),
        ]
        # Ensure VAST ad URLs are never included
        assert all("adtng.com" not in c.url for c in res.candidates)


def test_hqporner_parse_embed_html_4k_ordering_and_preview_filtering() -> None:
    adapter = create_adapter()
    synthetic_embed = r"""
    <script>
    $("#jw").html("<video><source src=\"//s99.bigcdn.cc/pubs/xyz/360.mp4\" title=\"360p\" />"
      + "<source src=\"//s99.bigcdn.cc/pubs/xyz/720.mp4\" title=\"720p HD\" />"
      + "<source src=\"//s99.bigcdn.cc/pubs/xyz/2160.mp4\" title=\"2160p 4K\" />"
      + "<source src=\"//s99.bigcdn.cc/pubs/xyz/1080.mp4\" title=\"1080p Full HD\" />"
      + "<source src=\"//s99.bigcdn.cc/pubs/xyz/preview.mp4\" title=\"preview\" />"
      + "<source src=\"https://a.adtng.com/ad/spot.mp4\" title=\"ad\" /></video>");
    </script>
    """
    res = adapter.parse_embed_html(synthetic_embed)
    assert res is not None
    assert res.url == "https://s99.bigcdn.cc/pubs/xyz/2160.mp4"
    assert [c.quality for c in res.candidates] == ["4K", "1080P", "720P", "360P"]
    assert res.preview_url == "https://s99.bigcdn.cc/pubs/xyz/preview.mp4"
    assert all("adtng.com" not in c.url for c in res.candidates)

    # Empty embed returns None
    assert adapter.parse_embed_html("") is None


def test_hqporner_parse_stream_html_behavior() -> None:
    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="hqporner",
        video_id="82041",
        title="seduced by my stepmom",
        url="https://hqporner.com/hdporn/82041-seduced_by_my_stepmom.html",
        cover_url="",
    )

    # Detail HTML only has mydaddy.cc iframe -> returns None (triggers 2nd hop in resolve_stream_static)
    assert adapter.parse_stream_html(DETAIL_FIXTURE.read_text(encoding="utf-8"), item) is None

    # Embed HTML has direct bigcdn.cc MP4s -> resolves directly
    res = adapter.parse_stream_html(EMBED_FIXTURE.read_text(encoding="utf-8"), item)
    assert res is not None
    assert res.url == "https://s77.bigcdn.cc/pubs/6b0ec59a914509.47000541/1080.mp4"

    # Cloudflare challenge raises VhubChallengeError
    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.parse_stream_html(cf_html, item)
    assert exc_info.value.kind == "cloudflare"


def test_hqporner_resolve_stream_static_two_hop_mock_session() -> None:
    detail_bytes = DETAIL_FIXTURE.read_bytes()
    embed_bytes = EMBED_FIXTURE.read_bytes()
    detail_url = "https://hqporner.com/hdporn/82041-seduced_by_my_stepmom.html"
    embed_url = "https://mydaddy.cc/video/d9fc0cdb67638d50ca/"

    class _TwoHopSession:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, str]]] = []

        def get(self, url: str, *, headers=None, **kwargs):
            del kwargs
            hdrs = dict(headers or {})
            self.calls.append((url, hdrs))
            if url == detail_url:
                return _MockResponse(detail_bytes, url=detail_url)
            if url == embed_url:
                return _MockResponse(embed_bytes, url=embed_url)
            raise AssertionError(f"Unexpected HTTP URL: {url}")

    sess = _TwoHopSession()
    adapter = create_adapter()
    # Intentionally leave title blank to verify detail <h1> title fallback
    item = VhubVideoItem(
        site_key="hqporner",
        video_id="82041",
        title="",
        url=detail_url,
        cover_url="https://fastporndelivery.hqporner.com/imgs/63/25/eea03f9e1167292_main.jpg",
    )

    res = adapter.resolve_stream_static(item, session=sess)
    assert res is not None
    assert len(sess.calls) == 2

    # Hop 1: detail page with site root referer
    assert sess.calls[0][0] == detail_url
    assert sess.calls[0][1]["Referer"] == "https://hqporner.com/"
    assert sess.calls[0][1]["User-Agent"] == DEFAULT_DESKTOP_UA

    # Hop 2: mydaddy.cc embed page with detail URL referer
    assert sess.calls[1][0] == embed_url
    assert sess.calls[1][1]["Referer"] == detail_url
    assert sess.calls[1][1]["User-Agent"] == DEFAULT_DESKTOP_UA

    # Final stream result
    assert res.url == "https://s77.bigcdn.cc/pubs/6b0ec59a914509.47000541/1080.mp4"
    assert res.is_hls is False
    assert res.headers == {"User-Agent": DEFAULT_DESKTOP_UA}
    assert res.title == "seduced by my stepmom"
    assert [c.quality for c in res.candidates] == ["1080P", "720P", "360P"]


def test_hqporner_resolve_stream_static_cancel_and_direct_fastpath() -> None:
    adapter = create_adapter()
    detail_url = "https://hqporner.com/hdporn/82041-seduced_by_my_stepmom.html"

    # Direct play URL bypasses all HTTP calls
    class _FailSession:
        def get(self, *args, **kwargs):
            raise AssertionError("Should not perform HTTP GET when direct_play_url is set")

    direct_item = VhubVideoItem(
        site_key="hqporner",
        video_id="82041",
        title="Direct Clip",
        url=detail_url,
        cover_url="",
        direct_play_url="https://s77.bigcdn.cc/pubs/6b0ec59a914509.47000541/1080.mp4",
    )
    direct_res = adapter.resolve_stream_static(direct_item, session=_FailSession())
    assert direct_res is not None
    assert direct_res.url == direct_item.direct_play_url
    assert direct_res.is_hls is False

    # Stop callback aborts before Hop 2
    detail_bytes = DETAIL_FIXTURE.read_bytes()
    cancel_state = {"after_hop1": False}

    class _Hop1Session:
        def __init__(self) -> None:
            self.count = 0

        def get(self, url: str, *, headers=None, **kwargs):
            del headers, kwargs
            self.count += 1
            cancel_state["after_hop1"] = True
            return _MockResponse(detail_bytes, url=url)

    sess = _Hop1Session()
    item = VhubVideoItem(site_key="hqporner", video_id="82041", title="Demo", url=detail_url, cover_url="")
    with pytest.raises(RuntimeError, match="已取消"):
        adapter.resolve_stream_static(item, session=sess, stop=lambda: cancel_state["after_hop1"])
    assert sess.count == 1


def test_hqporner_fetch_catalog_offline_mock_session() -> None:
    list_bytes = LIST_FIXTURE.read_bytes()
    seen_urls: list[str] = []

    class _CatalogSession:
        def get(self, url: str, *, headers=None, **kwargs):
            del headers, kwargs
            seen_urls.append(url)
            return _MockResponse(list_bytes, url=url)

    adapter = create_adapter()
    page = adapter.fetch_catalog(category="top", page=1, session=_CatalogSession())
    assert seen_urls == ["https://hqporner.com/top"]
    assert len(page.items) == 50
    assert page.has_next is True
