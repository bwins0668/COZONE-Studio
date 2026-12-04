"""Offline unit tests for RedTubeAdapter against real sanitized fixtures (zero network)."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

from cozone.core.vhub_models import DEFAULT_DESKTOP_UA, VhubChallengeError, VhubVideoItem
from cozone.core.vhub_sites.redtube import (
    REDTUBE_CATEGORIES,
    RedTubeAdapter,
    create_adapter,
    extract_media_endpoints,
    parse_media_json,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "redtube_list.html"
DETAIL_FIXTURE = FIXTURES / "redtube_detail.html"
HLS_JSON_FIXTURE = FIXTURES / "redtube_hls.json"

DETAIL_URL = "https://www.redtube.com/190266711"


def test_redtube_adapter_metadata_and_lite_compatibility() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, RedTubeAdapter)
    assert adapter.key == "redtube"
    assert adapter.title == "RedTube"
    assert adapter.mirrors == ("https://www.redtube.com",)
    assert adapter.active_base == "https://www.redtube.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_redtube_categories_and_url_builders() -> None:
    adapter = create_adapter()
    cats = adapter.categories()
    assert [c.key for c in cats] == ["newest", "top", "mostviewed", "hd", "japanese"]
    assert len(cats) == len(REDTUBE_CATEGORIES)

    assert adapter.build_list_url() == "https://www.redtube.com/newest"
    assert adapter.build_list_url("newest", page=1) == "https://www.redtube.com/newest"
    assert adapter.build_list_url("newest", page=2) == "https://www.redtube.com/newest?page=2"
    assert adapter.build_list_url("top", page=3) == "https://www.redtube.com/top?page=3"
    assert adapter.build_list_url("mostviewed", page=1) == "https://www.redtube.com/mostviewed"
    assert adapter.build_list_url("hd", page=2) == "https://www.redtube.com/redtube/hd?page=2"
    assert adapter.build_list_url("japanese", page=1) == "https://www.redtube.com/redtube/japanese"
    assert adapter.build_list_url("unknown", page=0) == "https://www.redtube.com/newest"
    assert (
        adapter.build_list_url("/redtube/asian", page=2, base="https://mirror.redtube.com/")
        == "https://mirror.redtube.com/redtube/asian?page=2"
    )

    assert adapter.build_search_url("japanese hd") == "https://www.redtube.com/?search=japanese+hd"
    assert adapter.build_search_url("japanese hd", page=3) == "https://www.redtube.com/?search=japanese+hd&page=3"
    assert adapter.build_search_url("   ", page=2) == "https://www.redtube.com/newest?page=2"


def test_redtube_parse_catalog_html_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    assert LIST_FIXTURE.stat().st_size <= 120 * 1024

    adapter = create_adapter()
    page = adapter.parse_catalog_html(
        LIST_FIXTURE.read_text(encoding="utf-8"),
        base_url="https://www.redtube.com/newest",
        page=1,
    )
    assert page.site_key == "redtube"
    assert page.page == 1
    assert len(page.items) == 20
    assert page.has_next is True
    assert len(page.categories) == len(REDTUBE_CATEGORIES)

    first = page.items[0]
    assert first.site_key == "redtube"
    assert first.video_id == "189963151"
    assert first.url == "https://www.redtube.com/189963151"
    assert first.cover_url.startswith("https://")
    assert not first.cover_url.startswith("data:")
    assert first.duration == "10:48"
    assert first.cover_headers_dict()["User-Agent"] == DEFAULT_DESKTOP_UA

    for it in page.items:
        assert it.video_id.isdigit()
        assert it.title
        assert it.url == f"https://www.redtube.com/{it.video_id}"
        assert it.cover_url.startswith("https://")
        assert it.duration


def test_redtube_catalog_filtering_ssrf_ads_compliance_and_badges() -> None:
    adapter = create_adapter()
    synthetic_html = """
    <html><body>
      <ul class="video_listing">
        <li class="videoblock_list" data-video-id="555001">
          <a class="video_link" href="/555001" data-video-id="555001">
            <img src="data:image/png;base64,AAA"
                 data-src="//ei-ph.rdtcdn.com/videos/555001/thumb.jpg"
                 data-mediabook="https://ev-ph.rdtcdn.com/videos/555001/360P_fb.mp4"
                 alt="IPZZ-200 Studio HD Scene" />
            <div class="duration">
              <span class="hd-video">HD</span>
              <span class="video-properties tm_video_duration">22:15</span>
            </div>
          </a>
          <a class="video-title-text" href="/555001" title="IPZZ-200 Studio HD Scene">IPZZ-200 Studio HD Scene</a>
        </li>
        <!-- Duplicate video ID -->
        <li class="videoblock_list" data-video-id="555001">
          <a class="video_link" href="/555001">
            <img data-src="https://ei-ph.rdtcdn.com/videos/555001/thumb.jpg" />
          </a>
        </li>
        <!-- SSRF local URL -->
        <li class="videoblock_list" data-video-id="555002">
          <a class="video_link" href="http://127.0.0.1/555002">
            <img data-src="https://ei-ph.rdtcdn.com/videos/555002/thumb.jpg" />
          </a>
          <a class="video-title-text" href="http://127.0.0.1/555002">Local SSRF</a>
        </li>
        <!-- Ad URL -->
        <li class="videoblock_list" data-video-id="555003">
          <a class="video_link" href="https://ads.trafficjunky.net/555003">
            <img data-src="https://ei-ph.rdtcdn.com/videos/555003/thumb.jpg" />
          </a>
          <a class="video-title-text" href="https://ads.trafficjunky.net/555003">Ad Card</a>
        </li>
        <!-- Non-compliant title -->
        <li class="videoblock_list" data-video-id="555004">
          <a class="video_link" href="/555004">
            <img data-src="https://ei-ph.rdtcdn.com/videos/555004/thumb.jpg" />
          </a>
          <a class="video-title-text" href="/555004">针孔偷拍违规测试</a>
        </li>
      </ul>
      <div id="w_pagination">
        <div class="w_pagination_next btn_disabled"><span>NEXT</span></div>
      </div>
    </body></html>
    """
    page = adapter.parse_catalog_html(synthetic_html, base_url="https://www.redtube.com/newest?page=5", page=5)
    assert page.page == 5
    assert page.has_next is False
    assert len(page.items) == 1

    item = page.items[0]
    assert item.video_id == "555001"
    assert item.url == "https://www.redtube.com/555001"
    assert item.cover_url == "https://ei-ph.rdtcdn.com/videos/555001/thumb.jpg"
    assert item.preview_url == "https://ev-ph.rdtcdn.com/videos/555001/360P_fb.mp4"
    assert item.duration == "22:15"
    assert item.badge == "HD"
    assert item.code == "IPZZ-200"


def test_redtube_two_hop_detail_and_hls_json_fixtures() -> None:
    assert DETAIL_FIXTURE.is_file()
    assert DETAIL_FIXTURE.stat().st_size <= 120 * 1024
    assert HLS_JSON_FIXTURE.is_file()
    assert HLS_JSON_FIXTURE.stat().st_size <= 32 * 1024

    detail_html = DETAIL_FIXTURE.read_text(encoding="utf-8")
    endpoints = extract_media_endpoints(detail_html)
    assert endpoints == [
        ("hls", "https://www.redtube.com/media/hls?s=SANITIZED_HLS_TOKEN"),
        ("mp4", "https://www.redtube.com/media/mp4?s=SANITIZED_MP4_TOKEN"),
    ]

    item = VhubVideoItem(
        site_key="redtube",
        video_id="190266711",
        title="Japanese Amateur Studio Scene",
        url=DETAIL_URL,
        cover_url="https://ei-ph.rdtcdn.com/videos/202404/25/451553981/thumbs_5/14.jpg",
    )
    adapter = create_adapter()
    # parse_stream_html returns None when 2-hop /media/hls endpoint must be fetched
    assert adapter.parse_stream_html(detail_html, item) is None

    hls_res = adapter.parse_media_json(HLS_JSON_FIXTURE.read_text(encoding="utf-8"), item)
    assert hls_res is not None
    assert hls_res.is_hls is True
    assert [c.quality for c in hls_res.candidates] == ["720P", "480P", "240P"]
    assert all(c.is_hls for c in hls_res.candidates)
    assert "720P_4000K_451553981.mp4/master.m3u8" in hls_res.url
    assert hls_res.headers["Referer"] == DETAIL_URL
    assert hls_res.headers["Origin"] == "https://www.redtube.com"
    assert hls_res.headers["User-Agent"] == DEFAULT_DESKTOP_UA


def test_redtube_parse_media_json_height_only_sorting_and_direct_fallback() -> None:
    # Unordered height-only JSON array (no "quality" key) + SSRF entry must sort highest first
    raw = [
        {"format": "hls", "height": 480, "videoUrl": "https://cdn.rdtcdn.com/v/480/master.m3u8"},
        {"format": "hls", "height": 1080, "videoUrl": "https://cdn.rdtcdn.com/v/1080/master.m3u8"},
        {"format": "hls", "height": 720, "videoUrl": "https://cdn.rdtcdn.com/v/720/master.m3u8"},
        {"format": "mp4", "height": 720, "videoUrl": "http://127.0.0.1/ssrf.mp4"},
    ]
    res = parse_media_json(raw)
    assert res is not None
    assert [c.quality for c in res.candidates] == ["1080P", "720P", "480P"]
    assert res.url == "https://cdn.rdtcdn.com/v/1080/master.m3u8"

    # Direct media fallback when detail HTML directly embeds playable URLs (no /media/ hop)
    adapter = create_adapter()
    direct_html = """
    <html><head><title>Direct Demo - RedTube</title></head><body>
      <h1>Direct Demo</h1>
      <script>
        var cfg = {
          mediaDefinition: [
            {"format":"mp4","quality":"480","videoUrl":"https:\\/\\/ev-ph.rdtcdn.com\\/v\\/480p.mp4"},
            {"format":"hls","quality":"1080","videoUrl":"https:\\/\\/iv-h-ph.rdtcdn.com\\/v\\/1080p\\/master.m3u8"}
          ],
          duration: 300
        };
      </script>
    </body></html>
    """
    item = VhubVideoItem(site_key="redtube", video_id="777", title="", url="https://www.redtube.com/777", cover_url="")
    direct_res = adapter.parse_stream_html(direct_html, item)
    assert direct_res is not None
    assert direct_res.is_hls is True
    assert direct_res.title == "Direct Demo"
    assert [c.quality for c in direct_res.candidates] == ["1080P", "480P"]

    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.parse_stream_html(cf_html, item)
    assert exc_info.value.kind == "cloudflare"


def test_redtube_resolve_stream_static_two_hop_and_mp4_fallback() -> None:
    list_bytes = LIST_FIXTURE.read_bytes()
    detail_bytes = DETAIL_FIXTURE.read_bytes()
    hls_bytes = HLS_JSON_FIXTURE.read_bytes()
    mp4_bytes = (
        b'[{"format":"mp4","quality":"720","videoUrl":"https://ev-ph.rdtcdn.com/videos/720p.mp4"},'
        b'{"format":"mp4","quality":"480","videoUrl":"https://ev-ph.rdtcdn.com/videos/480p.mp4"}]'
    )

    class _Resp:
        def __init__(self, body: bytes, final_url: str, status: int = 200) -> None:
            self.status_code = status
            self.url = final_url
            self.encoding = "utf-8"
            self._body = body

        def iter_content(self, chunk_size: int = 65536):
            yield self._body

        def close(self) -> None:
            pass

    class _Sess:
        def __init__(self, *, fail_hls: bool = False) -> None:
            self.urls: list[str] = []
            self.fail_hls = fail_hls

        def get(self, url: str, **kwargs):
            self.urls.append(url)
            if "/media/hls" in url:
                if self.fail_hls:
                    return _Resp(b"[]", url, status=200)
                return _Resp(hls_bytes, url)
            if "/media/mp4" in url:
                return _Resp(mp4_bytes, url)
            if url.rstrip("/").rsplit("/", 1)[-1].isdigit():
                return _Resp(detail_bytes, url)
            return _Resp(list_bytes, url)

    adapter = create_adapter()
    sess = _Sess(fail_hls=False)
    cat_page = adapter.fetch_catalog(category="japanese", page=2, session=sess)
    assert len(cat_page.items) == 20
    assert sess.urls[0] == "https://www.redtube.com/redtube/japanese?page=2"

    stream = adapter.resolve_stream_static(cat_page.items[0], session=sess)
    assert stream is not None
    assert stream.is_hls is True
    assert stream.candidates[0].quality == "720P"
    assert len(sess.urls) == 3  # catalog + detail + /media/hls (zero extra /media/mp4 call)
    assert "/media/hls?s=SANITIZED_HLS_TOKEN" in sess.urls[2]

    # When /media/hls returns empty array, automatically falls back to /media/mp4
    sess_fb = _Sess(fail_hls=True)
    stream_fb = adapter.resolve_stream_static(cat_page.items[0], session=sess_fb)
    assert stream_fb is not None
    assert stream_fb.is_hls is False
    assert stream_fb.url == "https://ev-ph.rdtcdn.com/videos/720p.mp4"
    assert [c.quality for c in stream_fb.candidates] == ["720P", "480P"]
    assert any("/media/mp4" in u for u in sess_fb.urls)
