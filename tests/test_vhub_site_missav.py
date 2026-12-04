"""Offline unit tests for MissAvAdapter against real sanitized fixtures (zero network)."""
from __future__ import annotations

from pathlib import Path

import pytest

from cozone.core import vhub_missav
from cozone.core.vhub_models import VhubChallengeError, VhubVideoItem
from cozone.core.vhub_sites.missav import MissAvAdapter

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "missav_list.html"
DETAIL_FIXTURE = FIXTURES / "missav_detail.html"


def test_missav_adapter_urls_and_categories() -> None:
    adapter = MissAvAdapter()
    assert adapter.key == "missav"
    assert adapter.title == "MissAV"
    assert adapter.mirrors == (
        "https://missav.live",
        "https://missav123.com",
        "https://missav.ws",
        "https://missav.ai",
    )
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False

    cats = adapter.categories()
    assert cats[0].key == "chinese-subtitle"
    assert adapter.build_list_url("chinese-subtitle", page=2) == "https://missav.live/dm278/chinese-subtitle?page=2"
    # Fixed search route /search/{keyword}, while legacy vhub_missav.search_url stays untouched
    assert adapter.build_search_url("HMN 916") == "https://missav.live/search/HMN%20916"
    assert adapter.build_search_url("HMN-916", page=2) == "https://missav.live/search/HMN-916?page=2"
    assert vhub_missav.search_url("中文 字") == "https://missav.ws/search?q=%E4%B8%AD%E6%96%87%20%E5%AD%97"

    # stream_headers ALWAYS includes Referer + Origin + User-Agent even with empty referer_url
    default_hdrs = adapter.stream_headers("https://c.surrit.com/abc/playlist.m3u8")
    assert default_hdrs["Referer"] == "https://missav.live/"
    assert default_hdrs["Origin"] == "https://missav.live"
    assert "Chrome/" in default_hdrs["User-Agent"]


def test_missav_adapter_parse_catalog_html_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    adapter = MissAvAdapter()
    page = adapter.parse_catalog_html(LIST_FIXTURE.read_text(encoding="utf-8"), page=1)
    assert page.site_key == "missav"
    assert page.page == 1
    assert 10 <= len(page.items) <= 36
    assert page.has_next is True
    assert len(page.categories) == len(vhub_missav.CATEGORIES)

    first = page.items[0]
    assert first.site_key == "missav"
    assert first.url.startswith("https://missav.ws/")
    assert first.cover_url.startswith("https://d.surrit.com/")
    assert first.duration
    assert first.badge
    assert first.cover_headers_dict()["User-Agent"]


def test_missav_adapter_parse_catalog_js() -> None:
    adapter = MissAvAdapter()
    assert adapter.catalog_js() == vhub_missav.CARDS_JS
    payload = (
        '[{"url":"https://missav.ws/hmn-916-chinese-subtitle",'
        '"cover":"https://d.surrit.com/hmn-916-chinese-subtitle/cover-t.jpg",'
        '"preview":"https://d.surrit.com/hmn-916-chinese-subtitle/preview.mp4",'
        '"title":"HMN-916 Sample","duration":"2:37:54","badge":"中文字幕"}]'
    )
    page = adapter.parse_catalog_js(payload, page=2)
    assert page is not None
    assert page.page == 2
    assert len(page.items) == 1
    assert page.items[0].code == "HMN-916"
    assert page.items[0].preview_url.endswith("preview.mp4")
    assert adapter.parse_catalog_js("[]") is None


def test_missav_adapter_parse_stream_html_fixture() -> None:
    assert DETAIL_FIXTURE.is_file()
    adapter = MissAvAdapter()
    item = VhubVideoItem(
        site_key="missav",
        video_id="hmn-916-chinese-subtitle",
        title="HMN-916 Demo",
        url="https://missav.ws/hmn-916-chinese-subtitle",
        cover_url="https://d.surrit.com/hmn-916-chinese-subtitle/cover-t.jpg",
        code="HMN-916",
    )
    res = adapter.parse_stream_html(DETAIL_FIXTURE.read_text(encoding="utf-8"), item)
    assert res is not None
    assert res.url == "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/playlist.m3u8"
    assert res.is_hls is True
    assert res.headers["Referer"] == "https://missav.ws/hmn-916-chinese-subtitle"
    assert res.headers["Origin"] == "https://missav.ws"
    assert "Chrome/" in res.headers["User-Agent"]
    cand_urls = [c.url for c in res.candidates]
    assert "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/720p/video.m3u8" in cand_urls
    assert res.code == "HMN-916"


def test_missav_adapter_detects_cloudflare_challenge() -> None:
    adapter = MissAvAdapter()
    item = VhubVideoItem(
        site_key="missav",
        video_id="hmn-916",
        title="HMN-916",
        url="https://missav.ws/hmn-916",
        cover_url="",
    )
    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.parse_stream_html(cf_html, item)
    assert exc_info.value.kind == "cloudflare"
    assert exc_info.value.url == item.url


def test_missav_adapter_resolve_stream_static_with_mock_session() -> None:
    html_bytes = DETAIL_FIXTURE.read_bytes()

    class _Resp:
        status_code = 200
        url = "https://missav.ws/hmn-916-chinese-subtitle"
        encoding = "utf-8"

        def iter_content(self, chunk_size: int = 65536):
            yield html_bytes

        def close(self) -> None:
            pass

    class _Sess:
        def __init__(self) -> None:
            self.seen_headers: dict[str, str] = {}

        def get(self, url: str, *, headers=None, **kwargs):
            self.seen_headers = dict(headers or {})
            return _Resp()

    sess = _Sess()
    adapter = MissAvAdapter()
    item = VhubVideoItem(
        site_key="missav",
        video_id="hmn-916-chinese-subtitle",
        title="HMN-916",
        url="https://missav.ws/hmn-916-chinese-subtitle",
        cover_url="",
    )
    res = adapter.resolve_stream_static(item, session=sess, cookies={"cf_clearance": "demo_cookie"})
    assert res is not None
    assert res.url == "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/playlist.m3u8"
    assert "cf_clearance=demo_cookie" in sess.seen_headers.get("Cookie", "")


def test_missav_catalog_mirror_failover_on_cf_challenge() -> None:
    list_bytes = LIST_FIXTURE.read_bytes()
    cf_bytes = b"<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"

    class _Resp:
        def __init__(self, data: bytes, status: int, url: str) -> None:
            self._data = data
            self.status_code = status
            self.url = url
            self.encoding = "utf-8"

        def iter_content(self, chunk_size: int = 65536):
            yield self._data

        def close(self) -> None:
            pass

    class _FailoverSess:
        def __init__(self) -> None:
            self.urls: list[str] = []

        def get(self, url: str, **kwargs):
            self.urls.append(url)
            if "missav.live" in url:
                return _Resp(cf_bytes, 403, url)
            return _Resp(list_bytes, 200, url)

    sess = _FailoverSess()
    adapter = MissAvAdapter()
    page = adapter.fetch_catalog("chinese-subtitle", page=1, session=sess)
    assert len(page.items) >= 10
    assert any("missav.live" in u for u in sess.urls)
    assert any("missav123.com" in u for u in sess.urls)

    # When every mirror hits CF challenge, VhubChallengeError propagates for Tier-2 WebEngine fallback
    class _AllCfSess:
        def get(self, url: str, **kwargs):
            return _Resp(cf_bytes, 403, url)

    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.fetch_catalog("chinese-subtitle", page=1, session=_AllCfSess())
    assert exc_info.value.kind == "cloudflare"
