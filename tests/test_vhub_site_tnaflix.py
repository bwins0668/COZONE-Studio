"""Offline unit tests for TnaFlixAdapter against real sanitized fixtures (zero network)."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

from cozone.core.vhub_models import DEFAULT_DESKTOP_UA, VhubChallengeError, VhubVideoItem
from cozone.core.vhub_sites.tnaflix import (
    TNAFLIX_CATEGORIES,
    TnaFlixAdapter,
    create_adapter,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "tnaflix_list.html"
DETAIL_FIXTURE = FIXTURES / "tnaflix_detail.html"

DETAIL_URL = (
    "https://www.tnaflix.com/anal-porn/"
    "Landlady-seduces-Whitney-Wrights-husband-and-caught-them/video9723257"
)


def test_tnaflix_adapter_metadata_and_lite_compatibility() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, TnaFlixAdapter)
    assert adapter.key == "tnaflix"
    assert adapter.title == "TnaFlix"
    assert adapter.mirrors == ("https://www.tnaflix.com",)
    assert adapter.active_base == "https://www.tnaflix.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_tnaflix_categories_and_url_builders() -> None:
    adapter = create_adapter()
    cats = adapter.categories()
    assert [c.key for c in cats] == ["latest", "popular", "top-rated", "hd", "asian"]
    assert len(cats) == len(TNAFLIX_CATEGORIES)

    assert adapter.build_list_url() == "https://www.tnaflix.com/new"
    assert adapter.build_list_url("latest", page=1) == "https://www.tnaflix.com/new"
    assert adapter.build_list_url("latest", page=2) == "https://www.tnaflix.com/new/2"
    assert adapter.build_list_url("popular", page=1) == "https://www.tnaflix.com/featured"
    assert adapter.build_list_url("popular", page=3) == "https://www.tnaflix.com/featured/3"
    assert adapter.build_list_url("top-rated", page=2) == "https://www.tnaflix.com/toprated/2"
    assert adapter.build_list_url("hd", page=1) == "https://www.tnaflix.com/hd-videos"
    assert adapter.build_list_url("asian", page=4) == "https://www.tnaflix.com/asian-porn/4"
    assert adapter.build_list_url("unknown", page=0) == "https://www.tnaflix.com/new"
    assert (
        adapter.build_list_url("/blonde-porn/", page=2, base="https://mirror.tnaflix.com/")
        == "https://mirror.tnaflix.com/blonde-porn/2"
    )

    assert adapter.build_search_url("asian hd") == "https://www.tnaflix.com/search?what=asian+hd"
    assert adapter.build_search_url("asian hd", page=3) == "https://www.tnaflix.com/search?what=asian+hd&page=3"
    assert adapter.build_search_url("   ", page=2) == "https://www.tnaflix.com/new/2"


def test_tnaflix_parse_catalog_html_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    assert LIST_FIXTURE.stat().st_size <= 120 * 1024

    adapter = create_adapter()
    page = adapter.parse_catalog_html(
        LIST_FIXTURE.read_text(encoding="utf-8"),
        base_url="https://www.tnaflix.com/hd-videos",
        page=1,
    )
    assert page.site_key == "tnaflix"
    assert page.page == 1
    assert len(page.items) == 20
    assert page.has_next is True
    assert len(page.categories) == len(TNAFLIX_CATEGORIES)

    first = page.items[0]
    assert first.site_key == "tnaflix"
    assert first.video_id == "4535367"
    assert first.title == "Hot Cleaning Worker"
    assert first.url.startswith("https://www.tnaflix.com/")
    assert "/video4535367" in first.url
    assert first.cover_url.startswith("https://")
    assert "placeholder" not in first.cover_url.lower()
    assert first.duration == "19:41"
    assert first.cover_headers_dict()["User-Agent"] == DEFAULT_DESKTOP_UA

    badges = {it.badge for it in page.items}
    assert "1080p" in badges
    assert "720p" in badges

    for it in page.items:
        assert it.video_id.isdigit()
        assert it.title
        assert it.url.startswith("https://www.tnaflix.com/")
        assert it.cover_url.startswith("https://")
        assert it.duration


def test_tnaflix_catalog_filtering_ssrf_ads_compliance_and_pagination() -> None:
    adapter = create_adapter()
    synthetic_html = """
    <html><body>
      <div class="row video-list">
        <div data-vid="1001" class="col">
          <a class="thumb video-thumb" href="/hd-videos/SSIS-101-4K-Demo/video1001"
             data-trailer="https://cdnl.tnaflix.com/1001/trailer.mp4">
            <img src="/assets/img/video_cover_placeholder.jpg"
                 data-src="//img.tnaflix.com/thumbs/1001.jpg" alt="SSIS-101 4K Demo" />
            <div class="thumb-icon video-duration">14:22</div>
            <div class="thumb-icon max-quality">4K</div>
          </a>
          <a class="video-title" href="/hd-videos/SSIS-101-4K-Demo/video1001">SSIS-101 4K Demo</a>
        </div>
        <!-- Duplicate card -->
        <div data-vid="1001" class="col">
          <a class="thumb" href="/hd-videos/SSIS-101-4K-Demo/video1001">
            <img data-src="https://img.tnaflix.com/thumbs/1001.jpg" />
          </a>
        </div>
        <!-- Local SSRF card must be dropped -->
        <div data-vid="1002" class="col">
          <a class="thumb" href="http://127.0.0.1/bad/video1002">
            <img data-src="https://img.tnaflix.com/thumbs/1002.jpg" />
          </a>
          <a class="video-title" href="http://127.0.0.1/bad/video1002">Local SSRF</a>
        </div>
        <!-- Ad host card must be dropped -->
        <div data-vid="1003" class="col">
          <a class="thumb" href="https://ads.exoclick.com/promo/video1003">
            <img data-src="https://img.tnaflix.com/thumbs/1003.jpg" />
          </a>
          <a class="video-title" href="https://ads.exoclick.com/promo/video1003">Ad Video</a>
        </div>
        <!-- Non-compliant title must be dropped -->
        <div data-vid="1004" class="col">
          <a class="thumb" href="/new/forbidden/video1004">
            <img data-src="https://img.tnaflix.com/thumbs/1004.jpg" />
          </a>
          <a class="video-title" href="/new/forbidden/video1004">偷拍隐藏测试条目</a>
        </div>
      </div>
      <ul class="pagination">
        <li class="page-item active"><span class="page-link">5</span></li>
        <li class="page-item pagination-next disabled"><span class="page-link">Next</span></li>
      </ul>
    </body></html>
    """
    page = adapter.parse_catalog_html(synthetic_html, base_url="https://www.tnaflix.com/new/5", page=5)
    assert page.page == 5
    assert page.has_next is False
    assert len(page.items) == 1

    item = page.items[0]
    assert item.video_id == "1001"
    assert item.url == "https://www.tnaflix.com/hd-videos/SSIS-101-4K-Demo/video1001"
    assert item.cover_url == "https://img.tnaflix.com/thumbs/1001.jpg"
    assert item.preview_url == "https://cdnl.tnaflix.com/1001/trailer.mp4"
    assert item.duration == "14:22"
    assert item.badge == "4K"
    assert item.code == "SSIS-101"


def test_tnaflix_parse_stream_html_fixture_multi_quality_sorted() -> None:
    assert DETAIL_FIXTURE.is_file()
    assert DETAIL_FIXTURE.stat().st_size <= 120 * 1024

    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="tnaflix",
        video_id="9723257",
        title="",
        url=DETAIL_URL,
        cover_url="https://img.tnaflix.com/thumbs/9723257.jpg",
    )
    res = adapter.parse_stream_html(DETAIL_FIXTURE.read_text(encoding="utf-8"), item)
    assert res is not None
    assert res.is_hls is False
    assert [c.quality for c in res.candidates] == ["1080P", "720P", "480P", "360P", "240P", "144P"]
    assert [c.label for c in res.candidates] == ["1080p", "720p", "480p", "360p", "240p", "144p"]
    assert res.url == res.candidates[0].url
    assert "-1080p.mp4" in res.url
    assert res.headers["User-Agent"] == DEFAULT_DESKTOP_UA
    assert res.headers["Referer"] == DETAIL_URL
    assert res.headers["Origin"] == "https://www.tnaflix.com"
    assert "Landlady" in res.title


def test_tnaflix_stream_hls_fallback_and_challenge_detection() -> None:
    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="tnaflix",
        video_id="8800",
        title="HLS Fallback Clip",
        url="https://www.tnaflix.com/hd-videos/hls-fallback/video8800",
        cover_url="",
    )
    # HLS fallback when <source> MP4 tags are absent, ignoring trailer.mp4
    hls_html = """
    <html><body>
      <a data-trailer="https://cdnl.tnaflix.com/8800/trailer.mp4">preview</a>
      <script>
        var playerCfg = { hls: "https://cdnl.tnaflix.com/hls/8800/master.m3u8?token=abc" };
      </script>
    </body></html>
    """
    res = adapter.parse_stream_html(hls_html, item)
    assert res is not None
    assert res.is_hls is True
    assert res.url == "https://cdnl.tnaflix.com/hls/8800/master.m3u8?token=abc"

    # Unsorted MP4 sources must be sorted highest quality first
    unsorted_html = """
    <html><body><video id="video-player">
      <source src="https://cdnl.tnaflix.com/8800/v-240p.mp4" type="video/mp4" size="240">
      <source src="https://cdnl.tnaflix.com/8800/v-1080p.mp4" type="video/mp4" size="1080">
      <source src="https://cdnl.tnaflix.com/8800/v-720p.mp4" type="video/mp4" size="720">
      <source src="https://cdnl.tnaflix.com/8800/v-480p.mp4" type="video/mp4" size="480">
      <source src="https://cdnl.tnaflix.com/8800/v-360p.mp4" type="video/mp4" size="360">
    </video></body></html>
    """
    res2 = adapter.parse_stream_html(unsorted_html, item)
    assert res2 is not None
    assert [c.quality for c in res2.candidates] == ["1080P", "720P", "480P", "360P", "240P"]

    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.parse_stream_html(cf_html, item)
    assert exc_info.value.kind == "cloudflare"


def test_tnaflix_fetch_catalog_and_resolve_stream_with_mock_session() -> None:
    list_bytes = LIST_FIXTURE.read_bytes()
    detail_bytes = DETAIL_FIXTURE.read_bytes()

    class _Resp:
        def __init__(self, body: bytes, final_url: str) -> None:
            self.status_code = 200
            self.url = final_url
            self.encoding = "utf-8"
            self._body = body

        def iter_content(self, chunk_size: int = 65536):
            yield self._body

        def close(self) -> None:
            pass

    class _Sess:
        def __init__(self) -> None:
            self.urls: list[str] = []

        def get(self, url: str, **kwargs):
            self.urls.append(url)
            if "/video" in url:
                return _Resp(detail_bytes, url)
            return _Resp(list_bytes, url)

    sess = _Sess()
    adapter = create_adapter()
    cat_page = adapter.fetch_catalog(category="hd", page=2, session=sess)
    assert len(cat_page.items) == 20
    assert sess.urls[0] == "https://www.tnaflix.com/hd-videos/2"

    stream = adapter.resolve_stream_static(cat_page.items[0], session=sess)
    assert stream is not None
    assert stream.candidates[0].quality == "1080P"
    assert sess.urls[1] == cat_page.items[0].url
