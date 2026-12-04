"""Offline unit tests for YouPornAdapter against sanitized fixtures (zero network)."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

from cozone.core.vhub_models import DEFAULT_DESKTOP_UA, VhubChallengeError, VhubVideoItem
from cozone.core.vhub_sites.youporn import (
    YOUPORN_CATEGORIES,
    YouPornAdapter,
    create_adapter,
    extract_media_endpoints,
    parse_media_json,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "youporn_list.html"
DETAIL_FIXTURE = FIXTURES / "youporn_detail.html"
HLS_JSON_FIXTURE = FIXTURES / "youporn_hls.json"

DETAIL_URL = "https://www.youporn.com/watch/313900001/studio-hd-showcase-clip-1/"


def test_youporn_adapter_metadata_and_lite_compatibility() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, YouPornAdapter)
    assert adapter.key == "youporn"
    assert adapter.title == "YouPorn"
    assert adapter.mirrors == ("https://www.youporn.com",)
    assert adapter.active_base == "https://www.youporn.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules

    cov_hdrs = adapter.cover_headers("https://pix-cdn77.ypncdn.com/thumb.jpg")
    assert cov_hdrs["Referer"] == "https://www.youporn.com/"
    assert "image/avif" not in cov_hdrs["Accept"]


def test_youporn_categories_and_url_builders() -> None:
    adapter = create_adapter()
    cats = adapter.categories()
    assert [c.key for c in cats] == ["latest", "top-rated", "most-viewed", "hd", "japanese"]
    assert len(cats) == len(YOUPORN_CATEGORIES)

    assert adapter.build_list_url() == "https://www.youporn.com/browse/time/"
    assert adapter.build_list_url("latest", page=1) == "https://www.youporn.com/browse/time/"
    assert adapter.build_list_url("latest", page=2) == "https://www.youporn.com/browse/time/?page=2"
    assert adapter.build_list_url("top-rated", page=3) == "https://www.youporn.com/top_rated/?page=3"
    assert adapter.build_list_url("most-viewed", page=1) == "https://www.youporn.com/most_viewed/"
    assert adapter.build_list_url("hd", page=2) == "https://www.youporn.com/category/hd/?page=2"
    assert adapter.build_list_url("japanese", page=1) == "https://www.youporn.com/category/japanese/"
    assert adapter.build_list_url("unknown", page=0) == "https://www.youporn.com/browse/time/"

    assert adapter.build_search_url("japanese hd") == "https://www.youporn.com/search/?query=japanese+hd"
    assert adapter.build_search_url("japanese hd", page=3) == "https://www.youporn.com/search/?query=japanese+hd&page=3"
    assert adapter.build_search_url("   ", page=2) == "https://www.youporn.com/browse/time/?page=2"


def test_youporn_parse_catalog_html_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    assert LIST_FIXTURE.stat().st_size <= 512 * 1024

    adapter = create_adapter()
    page = adapter.parse_catalog_html(
        LIST_FIXTURE.read_text(encoding="utf-8"),
        base_url="https://www.youporn.com/browse/time/",
        page=1,
    )
    assert page.site_key == "youporn"
    assert page.page == 1
    assert len(page.items) == 20
    assert page.has_next is True
    assert len(page.categories) == len(YOUPORN_CATEGORIES)

    first = page.items[0]
    assert first.site_key == "youporn"
    assert first.video_id == "313900001"
    assert first.code == "IPZZ-301"
    assert first.url == DETAIL_URL
    assert first.cover_url.startswith("https://pix-cdn77.ypncdn.com/")
    assert first.preview_url.startswith("https://ev-ph.ypncdn.com/")
    assert first.duration == "11:07"
    assert first.badge == "HD"
    assert first.cover_headers_dict()["User-Agent"] == DEFAULT_DESKTOP_UA
    assert first.cover_headers_dict()["Referer"] == "https://www.youporn.com/"


def test_youporn_catalog_filtering_ads_ssrf_and_compliance() -> None:
    adapter = create_adapter()
    synthetic_html = """
    <html><body>
      <article class="video-box" data-video-id="90001">
        <ins class="adsbytrafficjunky"></ins>
        <a href="/watch/90001/ad-slot/"><img data-src="https://pix-cdn77.ypncdn.com/90001.jpg" /></a>
      </article>
      <article class="video-box" data-video-id="90002">
        <a href="/watch/90002/valid-4k-clip/">
          <img data-src="https://pix-cdn77.ypncdn.com/90002.jpg" alt="SSIS-520 4K Valid Clip" />
          <span class="video-best-resolution">4K</span>
          <div class="video-duration"><span>18:45</span></div>
        </a>
      </article>
      <article class="video-box" data-video-id="90003">
        <a href="http://127.0.0.1/watch/90003/ssrf/">
          <img data-src="https://pix-cdn77.ypncdn.com/90003.jpg" alt="SSRF Clip" />
        </a>
      </article>
      <article class="video-box" data-video-id="90004">
        <a href="/watch/90004/bad-compliance/">
          <img data-src="https://pix-cdn77.ypncdn.com/90004.jpg" alt="针孔偷拍违规条目" />
        </a>
      </article>
      <nav id="pagination" class="tm_w_pagination">
        <a href="javascript:void(0)" aria-disabled="true" aria-label="Next page">Next</a>
      </nav>
    </body></html>
    """
    page = adapter.parse_catalog_html(synthetic_html, base_url="https://www.youporn.com/browse/time/?page=4", page=4)
    assert page.page == 4
    assert page.has_next is False
    assert [it.video_id for it in page.items] == ["90002"]
    assert page.items[0].badge == "4K"
    assert page.items[0].code == "SSIS-520"
    assert page.items[0].duration == "18:45"


def test_youporn_two_hop_detail_and_mock_session_fallback() -> None:
    detail_html = DETAIL_FIXTURE.read_text(encoding="utf-8")
    endpoints = extract_media_endpoints(detail_html)
    assert endpoints == [
        ("hls", "https://www.youporn.com/media/hls/?s=SANITIZED_HLS_TOKEN"),
        ("mp4", "https://www.youporn.com/media/mp4/?s=SANITIZED_MP4_TOKEN"),
    ]

    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="youporn",
        video_id="313900001",
        title="IPZZ-301 Studio HD Showcase Clip 1",
        url=DETAIL_URL,
        cover_url="https://pix-cdn77.ypncdn.com/thumb.jpg",
    )
    assert adapter.parse_stream_html(detail_html, item) is None

    hls_res = adapter.parse_media_json(HLS_JSON_FIXTURE.read_text(encoding="utf-8"), item)
    assert hls_res is not None
    assert hls_res.is_hls is True
    assert [c.quality for c in hls_res.candidates] == ["1080P", "720P", "480P"]
    assert "1080P_4000K_313900001.mp4/master.m3u8" in hls_res.url
    assert hls_res.headers["Referer"] == DETAIL_URL
    assert hls_res.headers["Origin"] == "https://www.youporn.com"

    # Mock session test: Hop 1 + Hop 2 HLS, plus MP4 fallback when HLS returns []
    mp4_bytes = (
        b'[{"format":"mp4","quality":"720","videoUrl":"https://ev-ph.ypncdn.com/videos/720p.mp4"},'
        b'{"format":"mp4","quality":"480","videoUrl":"http://127.0.0.1/ssrf.mp4"}]'
    )

    class _Resp:
        def __init__(self, body: bytes, url: str) -> None:
            self.status_code = 200
            self.url = url
            self.encoding = "utf-8"
            self._body = body

        def iter_content(self, chunk_size: int = 65536):
            yield self._body

        def close(self) -> None:
            pass

    class _Sess:
        def __init__(self, *, empty_hls: bool = False) -> None:
            self.empty_hls = empty_hls
            self.urls: list[str] = []

        def get(self, url: str, **_kw):
            self.urls.append(url)
            if "/media/hls" in url:
                return _Resp(b"[]" if self.empty_hls else HLS_JSON_FIXTURE.read_bytes(), url)
            if "/media/mp4" in url:
                return _Resp(mp4_bytes, url)
            return _Resp(DETAIL_FIXTURE.read_bytes(), url)

    sess_ok = _Sess(empty_hls=False)
    res_ok = adapter.resolve_stream_static(item, session=sess_ok)
    assert res_ok is not None and res_ok.is_hls is True
    assert res_ok.candidates[0].quality == "1080P"

    sess_fb = _Sess(empty_hls=True)
    res_fb = adapter.resolve_stream_static(item, session=sess_fb)
    assert res_fb is not None and res_fb.is_hls is False
    assert [c.url for c in res_fb.candidates] == ["https://ev-ph.ypncdn.com/videos/720p.mp4"]

    # Direct embedded mediaDefinition without /media/ indirection + Cloudflare detection
    direct_res = parse_media_json(
        [{"format": "hls", "height": 1080, "videoUrl": "https://ev-h.ypncdn.com/v/master.m3u8"}]
    )
    assert direct_res is not None and direct_res.candidates[0].quality == "1080P"

    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.parse_stream_html(cf_html, item)
    assert exc_info.value.kind == "cloudflare"
