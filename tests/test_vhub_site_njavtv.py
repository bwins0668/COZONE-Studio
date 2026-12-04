"""Offline unit tests for NjavTvAdapter against real sanitized fixtures (zero network)."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

from cozone.core.vhub_models import (
    DEFAULT_DESKTOP_UA,
    VhubChallengeError,
    VhubVideoItem,
)
from cozone.core.vhub_sites.njavtv import CATEGORIES, NjavTvAdapter, create_adapter

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "njavtv_list.html"
DETAIL_FIXTURE = FIXTURES / "njavtv_detail.html"


def test_njavtv_adapter_metadata_and_factory() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, NjavTvAdapter)
    assert adapter.key == "njavtv"
    assert adapter.title == "nJAV.TV"
    assert adapter.mirrors == ("https://njavtv.com",)
    assert adapter.active_base == "https://njavtv.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_njavtv_adapter_categories_and_urls() -> None:
    adapter = NjavTvAdapter()
    cats = adapter.categories()
    assert tuple(cats) == CATEGORIES
    assert [c.key for c in cats] == ["chinese-subtitle", "new", "today-hot", "weekly-hot"]

    assert adapter.build_list_url() == "https://njavtv.com/dm339/cn/chinese-subtitle"
    assert adapter.build_list_url("chinese-subtitle", page=1) == "https://njavtv.com/dm339/cn/chinese-subtitle"
    assert adapter.build_list_url("chinese-subtitle", page=2) == "https://njavtv.com/dm339/cn/chinese-subtitle?page=2"
    assert adapter.build_list_url("new", page=3) == "https://njavtv.com/cn/new?page=3"
    assert adapter.build_list_url("today-hot") == "https://njavtv.com/cn/today-hot"
    assert adapter.build_list_url("weekly-hot", page=2) == "https://njavtv.com/cn/weekly-hot?page=2"
    assert adapter.build_list_url("/cn/new", page=2) == "https://njavtv.com/cn/new?page=2"
    assert adapter.build_list_url("unknown-cat", page=1) == "https://njavtv.com/dm339/cn/chinese-subtitle"
    assert (
        adapter.build_list_url("new", page=2, base="https://mirror.njavtv.com/")
        == "https://mirror.njavtv.com/cn/new?page=2"
    )

    assert adapter.build_search_url("JULIA") == "https://njavtv.com/cn/search/JULIA"
    assert adapter.build_search_url("HMN 916", page=2) == "https://njavtv.com/cn/search/HMN%20916?page=2"
    assert adapter.build_search_url("中文字幕", page=1) == "https://njavtv.com/cn/search/%E4%B8%AD%E6%96%87%E5%AD%97%E5%B9%95"
    assert adapter.build_search_url("   ", page=2) == "https://njavtv.com/cn/new?page=2"


def test_njavtv_adapter_parse_catalog_html_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    adapter = NjavTvAdapter()
    page = adapter.parse_catalog_html(
        LIST_FIXTURE.read_text(encoding="utf-8"),
        base_url="https://njavtv.com/dm339/cn/chinese-subtitle",
        page=1,
    )
    assert page.site_key == "njavtv"
    assert page.page == 1
    assert len(page.items) == 12
    assert page.has_next is True
    assert len(page.categories) == len(CATEGORIES)

    first = page.items[0]
    assert first.site_key == "njavtv"
    assert first.video_id == "hmn-916-chinese-subtitle"
    assert first.code == "HMN-916"
    assert first.title.startswith("HMN-916 ")
    assert first.url == "https://njavtv.com/cn/hmn-916-chinese-subtitle"
    assert first.cover_url == "https://d.surrit.com/hmn-916-chinese-subtitle/cover-t.jpg"
    assert first.duration == "2:37:54"
    assert first.badge == "中文字幕"
    assert first.preview_url == "https://d.surrit.com/hmn-916-chinese-subtitle/preview.mp4"
    assert first.cover_headers_dict()["User-Agent"] == DEFAULT_DESKTOP_UA

    expected_codes = [
        "HMN-916",
        "IPZZ-963",
        "JUR-914",
        "JUR-108",
        "PPPE-449",
        "START-617",
        "JUR-879",
        "JUR-887",
        "SNOS-378",
        "DSOD-084",
        "DSOD-085",
        "JUR-857",
    ]
    assert [it.code for it in page.items] == expected_codes
    assert all(it.url.startswith("https://njavtv.com/") for it in page.items)
    assert all(it.cover_url.startswith("https://d.surrit.com/") for it in page.items)
    assert all(it.duration for it in page.items)
    assert all(it.badge == "中文字幕" for it in page.items)


def test_njavtv_adapter_parse_catalog_edge_cases() -> None:
    adapter = NjavTvAdapter()

    # Relative URLs, duplicate filtering, template placeholder skipping, and last-page detection
    synthetic_html = """
    <html><body>
      <div class="thumbnail group">
        <a :href="itemUrl(item)">
          <img :data-src="cdnUrl(item)" src="data:image/png;base64,AAAA" alt="template">
        </a>
      </div>
      <div class="thumbnail group">
        <a href="/cn/abc-123-chinese-subtitle">
          <img data-src="//d.surrit.com/abc-123-chinese-subtitle/cover-t.jpg" alt="Fallback &amp; Title">
        </a>
        <span class="absolute bottom-1 left-1">中文字幕</span>
        <span class="absolute bottom-1 right-1">1:12:34</span>
        <a class="text-secondary" href="/cn/abc-123-chinese-subtitle">ABC-123 Real &amp; Clean Title</a>
      </div>
      <div class="thumbnail group">
        <a href="https://njavtv.com/cn/abc-123-chinese-subtitle">
          <img data-src="https://d.surrit.com/abc-123-chinese-subtitle/cover-t.jpg" alt="Duplicate">
        </a>
      </div>
      <div class="thumbnail group">
        <a href="https://exoclick.com/promo">
          <img data-src="https://exoclick.com/banner.jpg" alt="Ad">
        </a>
      </div>
      <nav><span aria-current="page"><span>5</span></span></nav>
    </body></html>
    """
    page = adapter.parse_catalog_html(synthetic_html, base_url="https://njavtv.com/cn/new?page=5", page=5)
    assert page.page == 5
    assert len(page.items) == 1
    assert page.has_next is False
    item = page.items[0]
    assert item.url == "https://njavtv.com/cn/abc-123-chinese-subtitle"
    assert item.cover_url == "https://d.surrit.com/abc-123-chinese-subtitle/cover-t.jpg"
    assert item.title == "ABC-123 Real & Clean Title"
    assert item.code == "ABC-123"
    assert item.duration == "1:12:34"
    assert item.badge == "中文字幕"

    empty_page = adapter.parse_catalog_html("<html><body><p>No results</p></body></html>", page=1)
    assert empty_page.items == ()
    assert empty_page.has_next is False

    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.parse_catalog_html(cf_html, base_url="https://njavtv.com/cn/new")
    assert exc_info.value.kind == "cloudflare"


def test_njavtv_adapter_parse_stream_html_fixture() -> None:
    assert DETAIL_FIXTURE.is_file()
    adapter = NjavTvAdapter()
    item = VhubVideoItem(
        site_key="njavtv",
        video_id="hmn-916-chinese-subtitle",
        title="HMN-916 Demo",
        url="https://njavtv.com/cn/hmn-916-chinese-subtitle",
        cover_url="https://d.surrit.com/hmn-916-chinese-subtitle/cover-t.jpg",
        code="HMN-916",
    )
    res = adapter.parse_stream_html(DETAIL_FIXTURE.read_text(encoding="utf-8"), item)
    assert res is not None
    assert res.url == "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/playlist.m3u8"
    assert res.is_hls is True

    # REQUIRED headers for surrit.com CDN (UA-only returns 403, UA+Referer+Origin returns 200)
    assert res.headers["Referer"] == "https://njavtv.com/"
    assert res.headers["Origin"] == "https://njavtv.com"
    assert res.headers["User-Agent"] == DEFAULT_DESKTOP_UA

    cand_urls = [c.url for c in res.candidates]
    assert cand_urls[0] == "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/playlist.m3u8"
    assert "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/720p/video.m3u8" in cand_urls
    assert all(c.is_hls for c in res.candidates)
    assert res.code == "HMN-916"
    assert res.title == "HMN-916 Demo"

    # Also verify title/code extraction from detail HTML when item omits them
    bare_item = VhubVideoItem(
        site_key="njavtv",
        video_id="hmn-916-chinese-subtitle",
        title="",
        url="https://njavtv.com/cn/hmn-916-chinese-subtitle",
        cover_url="",
    )
    res_bare = adapter.parse_stream_html(DETAIL_FIXTURE.read_text(encoding="utf-8"), bare_item)
    assert res_bare is not None
    assert res_bare.code == "HMN-916"
    assert "HMN-916" in res_bare.title
    assert res_bare.headers["Referer"] == "https://njavtv.com/"


def test_njavtv_adapter_stream_headers_and_fallbacks() -> None:
    adapter = NjavTvAdapter()

    default_hdrs = adapter.stream_headers("https://c.surrit.com/uuid/playlist.m3u8")
    assert default_hdrs == {
        "User-Agent": DEFAULT_DESKTOP_UA,
        "Referer": "https://njavtv.com/",
        "Origin": "https://njavtv.com",
    }

    detail_hdrs = adapter.stream_headers(
        "https://c.surrit.com/uuid/playlist.m3u8",
        referer_url="https://njavtv.com/cn/hmn-916-chinese-subtitle",
    )
    assert detail_hdrs["Referer"] == "https://njavtv.com/"
    assert detail_hdrs["Origin"] == "https://njavtv.com"
    assert detail_hdrs["User-Agent"] == DEFAULT_DESKTOP_UA

    mirror_hdrs = adapter.stream_headers(
        "https://c.surrit.com/uuid/playlist.m3u8",
        referer_url="https://alt.njavtv.com/cn/abc-123",
    )
    assert mirror_hdrs["Referer"] == "https://alt.njavtv.com/"
    assert mirror_hdrs["Origin"] == "https://alt.njavtv.com"

    # Fallback when page embeds unpacked stream directly
    item = VhubVideoItem(
        site_key="njavtv",
        video_id="xyz-001",
        title="XYZ-001 Unpacked",
        url="https://njavtv.com/cn/xyz-001",
        cover_url="",
    )
    unpacked_html = """
    <html><body>
      <script>var hlsUrl = "https://c.surrit.com/11111111-2222-3333-4444-555555555555/playlist.m3u8";</script>
    </body></html>
    """
    res = adapter.parse_stream_html(unpacked_html, item)
    assert res is not None
    assert res.url == "https://c.surrit.com/11111111-2222-3333-4444-555555555555/playlist.m3u8"
    assert res.headers["Referer"] == "https://njavtv.com/"
    assert res.headers["Origin"] == "https://njavtv.com"
    assert res.code == "XYZ-001"

    assert adapter.parse_stream_html("<html><body>No video here</body></html>", item) is None

    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.parse_stream_html(cf_html, item)
    assert exc_info.value.kind == "cloudflare"
    assert exc_info.value.url == item.url


def test_njavtv_adapter_fetch_and_resolve_with_mock_session() -> None:
    list_bytes = LIST_FIXTURE.read_bytes()
    detail_bytes = DETAIL_FIXTURE.read_bytes()

    class _Resp:
        def __init__(self, body: bytes, url: str) -> None:
            self._body = body
            self.status_code = 200
            self.url = url
            self.encoding = "utf-8"

        def iter_content(self, chunk_size: int = 65536):
            del chunk_size
            yield self._body

        def close(self) -> None:
            pass

    class _Sess:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, str]]] = []

        def get(self, url: str, *, headers=None, **kwargs):
            del kwargs
            self.calls.append((url, dict(headers or {})))
            if "chinese-subtitle" in url and "/dm339/" in url:
                return _Resp(list_bytes, url)
            return _Resp(detail_bytes, url)

    sess = _Sess()
    adapter = create_adapter()
    catalog = adapter.fetch_catalog(category="chinese-subtitle", page=1, session=sess)
    assert len(catalog.items) == 12
    assert sess.calls[0][0] == "https://njavtv.com/dm339/cn/chinese-subtitle"

    res = adapter.resolve_stream_static(
        catalog.items[0],
        session=sess,
        cookies={"session_token": "offline_demo"},
    )
    assert res is not None
    assert res.url == "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/playlist.m3u8"
    assert res.headers["Referer"] == "https://njavtv.com/"
    assert res.headers["Origin"] == "https://njavtv.com"
    assert "session_token=offline_demo" in sess.calls[1][1].get("Cookie", "")
