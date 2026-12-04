"""Offline unit tests for PornTrexAdapter against real sanitized fixtures (zero network)."""
from __future__ import annotations

from pathlib import Path
import sys
from urllib.parse import urlsplit, urlunsplit

import pytest

from cozone.core.vhub_models import VhubChallengeError, VhubVideoItem
from cozone.core.vhub_sites.porntrex import (
    PornTrexAdapter,
    _kvs_license_token,
    create_adapter,
    decode_kvs_url,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "porntrex_list.html"
DETAIL_FIXTURE = FIXTURES / "porntrex_detail.html"


def _obfuscate_kvs_url(plain_url: str, license_code: str) -> str:
    """Inverse of KVS ``function/0/`` hash permutation for deterministic round-trip tests."""
    parsed = urlsplit(plain_url)
    parts = parsed.path.split("/")
    token = _kvs_license_token(license_code)
    assert len(parts) > 3 and len(parts[3]) >= 32 and len(token) >= 32

    hash_head = parts[3][:32]
    hash_tail = parts[3][32:]
    indices = list(range(32))
    accum = 0
    for src in reversed(range(32)):
        accum += token[src]
        dest = (src + accum) % 32
        indices[src], indices[dest] = indices[dest], indices[src]

    scrambled = [""] * 32
    for out_pos, orig_idx in enumerate(indices):
        scrambled[orig_idx] = hash_head[out_pos]
    parts[3] = "".join(scrambled) + hash_tail
    return "function/0/" + urlunsplit(parsed._replace(path="/".join(parts)))


def test_porntrex_metadata_factory_and_lite_safety() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, PornTrexAdapter)
    assert adapter.key == "porntrex"
    assert adapter.title == "PornTrex"
    assert adapter.mirrors == ("https://www.porntrex.com",)
    assert adapter.active_base == "https://www.porntrex.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False

    # Importing porntrex must never load QtWebEngine modules (100% Lite-safe)
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_porntrex_categories_and_url_builders() -> None:
    adapter = PornTrexAdapter()
    cats = adapter.categories()
    assert [c.key for c in cats] == ["latest", "top-rated", "most-popular", "4k", "asian"]
    assert [c.path_or_tid for c in cats] == [
        "/latest-updates/",
        "/top-rated/",
        "/most-popular/",
        "/categories/4k-porn/",
        "/categories/asian/",
    ]

    # List & pagination URLs
    assert adapter.build_list_url() == "https://www.porntrex.com/latest-updates/"
    assert adapter.build_list_url("latest", page=1) == "https://www.porntrex.com/latest-updates/"
    assert adapter.build_list_url("latest", page=2) == "https://www.porntrex.com/latest-updates/2/"
    assert adapter.build_list_url("top-rated", page=3) == "https://www.porntrex.com/top-rated/3/"
    assert adapter.build_list_url("4k", page=1) == "https://www.porntrex.com/categories/4k-porn/"
    assert adapter.build_list_url("4k", page=4) == "https://www.porntrex.com/categories/4k-porn/4/"
    assert adapter.build_list_url("asian", page=2) == "https://www.porntrex.com/categories/asian/2/"
    assert adapter.build_list_url("/categories/japanese/", page=2) == "https://www.porntrex.com/categories/japanese/2/"
    assert adapter.build_list_url("unknown-key", page=1) == "https://www.porntrex.com/latest-updates/"
    assert (
        adapter.build_list_url("asian", page=2, base="https://mirror.example.org/")
        == "https://mirror.example.org/categories/asian/2/"
    )

    # Search & pagination URLs
    assert adapter.build_search_url("asian") == "https://www.porntrex.com/search/asian/"
    assert adapter.build_search_url("asian", page=3) == "https://www.porntrex.com/search/asian/3/"
    assert adapter.build_search_url("wikki k skin tight", page=2) == (
        "https://www.porntrex.com/search/wikki-k-skin-tight/2/"
    )
    assert adapter.build_search_url("   ", page=2) == "https://www.porntrex.com/latest-updates/2/"
    assert adapter.build_search_url("4K/高清") == "https://www.porntrex.com/search/4K%2F%E9%AB%98%E6%B8%85/"


def test_porntrex_parse_catalog_html_real_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    adapter = PornTrexAdapter()
    html = LIST_FIXTURE.read_text(encoding="utf-8")
    page = adapter.parse_catalog_html(html, base_url="https://www.porntrex.com/latest-updates/", page=1)

    assert page.site_key == "porntrex"
    assert page.page == 1
    assert page.has_next is True
    assert len(page.categories) == 5
    assert len(page.items) == 85

    # Every item must have a genuine video title (never favourite/watch-later button tooltips)
    for item in page.items:
        assert item.site_key == "porntrex"
        assert item.video_id.isdigit()
        assert item.title
        assert item.title.lower() not in {"add to favourites", "watch later"}
        assert item.url.startswith("https://www.porntrex.com/video/")
        assert item.cover_url.startswith("https://ptx.cdntrex.com/")
        assert item.duration
        assert item.badge
        assert "Chrome/" in item.cover_headers_dict().get("User-Agent", "")

    # Exact verification on first 3 items
    first, second, third = page.items[:3]
    assert first.video_id == "3426867"
    assert first.title == "ALSScan - Wikki K Skin Tight"
    assert first.url == "https://www.porntrex.com/video/3426867/alsscan-wikki-k-skin-tight"
    assert first.cover_url == "https://ptx.cdntrex.com/contents/videos_screenshots/3426000/3426867/300x168/1.jpg?v=3"
    assert first.duration == "16:42"
    assert first.badge == "1080p HD"

    assert second.video_id == "3426865"
    assert second.title == "ALSScan - Trinity Olsen Pedicured BTS 2"
    assert second.duration == "24:35"

    assert third.video_id == "3426781"
    assert third.title == "PrivateSociety - Private Pussy Party 2"
    assert third.duration == "30:53"

    # 3-digit minute duration & AV code extraction on fixture cards
    by_id = {it.video_id: it for it in page.items}
    assert by_id["3426578"].duration == "159:21"
    assert by_id["3426578"].code == "LULU-462"

    # HD / 1440p / 4K badges all represented cleanly
    badges = {it.badge for it in page.items}
    assert "1080p HD" in badges
    assert "720p HD" in badges
    assert "1440p" in badges
    assert any("4K" in b for b in badges)
    assert by_id["3426611"].badge == "4K VR"
    assert by_id["3426611"].code == "URVRSP-625"


def test_porntrex_parse_catalog_html_preview_pagination_and_guards() -> None:
    adapter = PornTrexAdapter()
    synthetic = """
    <div class="video-list">
      <div class="video-preview-screen video-item thumb-item" data-item-id="9001"
           data-preview="//ptx.cdntrex.com/contents/videos_screenshots/9000/9001/preview.mp4">
        <a href="/video/9001/sample-4k-clip" class="thumb">
          <img class="cover lazyload"data-src="//ptx.cdntrex.com/contents/videos_screenshots/9000/9001/300x168/1.jpg"
               alt="Fallback Title" />
        </a>
        <span class="ico-fav-0" title="Add to Favourites"></span>
        <div class="hd-text-icon"><span class="quality">4K</span></div>
        <div class="durations"><i class="fa fa-clock-o"></i> 1:05:12</div>
        <p class="inf"><a href="/video/9001/sample-4k-clip">Sample &amp; 4K Clip</a></p>
      </div>
      <div class="video-preview-screen video-item thumb-item" data-item-id="9002">
        <a href="http://127.0.0.1/video/9002/ssrf-blocked" class="thumb">
          <img class="cover" src="https://ptx.cdntrex.com/9002.jpg" alt="SSRF" />
        </a>
        <p class="inf"><a href="http://127.0.0.1/video/9002/ssrf-blocked">SSRF Blocked</a></p>
      </div>
      <div class="video-preview-screen video-item thumb-item" data-item-id="9003">
        <a href="https://instagram.com/video/9003/forbidden" class="thumb">
          <img class="cover" src="https://ptx.cdntrex.com/9003.jpg" alt="Forbidden" />
        </a>
        <p class="inf"><a href="https://instagram.com/video/9003/forbidden">Forbidden</a></p>
      </div>
      <div class="video-preview-screen video-item thumb-item" data-item-id="9004">
        <a href="https://go.gsrv.dev/video/9004/ad-click" class="thumb">
          <img class="cover" src="https://ptx.cdntrex.com/9004.jpg" alt="Ad" />
        </a>
        <p class="inf"><a href="https://go.gsrv.dev/video/9004/ad-click">Ad Click</a></p>
      </div>
    </div>
    <div class="pagination">
      <ul>
        <li class="page page-playlist" data-max="2"></li>
        <li class="next"><span>Next</span></li>
      </ul>
    </div>
    """
    page = adapter.parse_catalog_html(synthetic, base_url="https://www.porntrex.com/latest-updates/2/", page=2)
    assert len(page.items) == 1
    assert page.has_next is False

    it = page.items[0]
    assert it.video_id == "9001"
    assert it.title == "Sample & 4K Clip"
    assert it.url == "https://www.porntrex.com/video/9001/sample-4k-clip"
    assert it.cover_url == "https://ptx.cdntrex.com/contents/videos_screenshots/9000/9001/300x168/1.jpg"
    assert it.preview_url == "https://ptx.cdntrex.com/contents/videos_screenshots/9000/9001/preview.mp4"
    assert it.duration == "1:05:12"
    assert it.badge == "4K"


def test_porntrex_parse_stream_html_real_fixture() -> None:
    assert DETAIL_FIXTURE.is_file()
    adapter = PornTrexAdapter()
    html = DETAIL_FIXTURE.read_text(encoding="utf-8")
    item = VhubVideoItem(
        site_key="porntrex",
        video_id="3426867",
        title="",
        url="https://www.porntrex.com/video/3426867/alsscan-wikki-k-skin-tight",
        cover_url="https://ptx.cdntrex.com/contents/videos_screenshots/3426000/3426867/300x168/1.jpg?v=3",
    )

    res = adapter.parse_stream_html(html, item)
    assert res is not None
    assert res.title == "ALSScan - Wikki K Skin Tight"
    assert res.is_hls is False
    # preview.jpg / preview.mp4.jpg are images, never video preview_url or stream candidates
    assert res.preview_url == ""

    assert len(res.candidates) == 3
    assert [c.quality for c in res.candidates] == ["1080P", "720P", "480P"]
    assert [c.label for c in res.candidates] == ["1080p FHD", "720p HD", "480p"]
    assert all(c.is_hls is False for c in res.candidates)

    expected_1080 = (
        "https://www.porntrex.com/get_file/12/"
        "5ef2d1e8efa689550e0f86154a0b915675eef0d5ea/3426000/3426867/3426867_1080p.mp4/"
    )
    expected_720 = (
        "https://www.porntrex.com/get_file/12/"
        "873b4e56b0ddae3b79e0fcf43906745a3fb6b20245/3426000/3426867/3426867_720p.mp4/"
    )
    expected_480 = (
        "https://www.porntrex.com/get_file/12/"
        "caddc19402758489fe2af001f841e49e7c746fd945/3426000/3426867/3426867.mp4/"
    )
    assert res.url == expected_1080
    assert [c.url for c in res.candidates] == [expected_1080, expected_720, expected_480]

    # Verified stream headers
    assert "Chrome/" in res.headers["User-Agent"]
    assert res.headers["Referer"] == item.url
    assert res.headers["Origin"] == "https://www.porntrex.com"


@pytest.mark.parametrize("license_code", ["$535555517668914", "$102030405060708", "$9081726354453627"])
def test_decode_kvs_url_round_trip_and_passthrough(license_code: str) -> None:
    plain = (
        "https://www.porntrex.com/get_file/12/"
        "5ef2d1e8efa689550e0f86154a0b915675eef0d5ea/3426000/3426867/3426867_1080p.mp4/"
    )
    obfuscated = _obfuscate_kvs_url(plain, license_code)
    assert obfuscated.startswith("function/0/https://www.porntrex.com/get_file/12/")
    assert obfuscated[len("function/0/") :] != plain

    decoded = decode_kvs_url(obfuscated, license_code)
    assert decoded == plain

    # Non-obfuscated URL passes through unchanged
    assert decode_kvs_url(plain, license_code) == plain
    # Missing/invalid license code degrades cleanly without raising
    assert decode_kvs_url("function/0/https://www.porntrex.com/get_file/12/short/1.mp4/", "") == (
        "https://www.porntrex.com/get_file/12/short/1.mp4/"
    )


def test_parse_stream_html_obfuscated_multi_quality_480p_to_4k_and_redirects() -> None:
    adapter = PornTrexAdapter()
    lic = "$535555517668914"
    urls = {
        "480p": "https://www.porntrex.com/get_file/12/a1111111111111111111111111111111aaaa000001/3426000/3426867/3426867.mp4/",
        "720p": "https://www.porntrex.com/get_file/12/b2222222222222222222222222222222bbbb000002/3426000/3426867/3426867_720p.mp4/",
        "1080p": "https://www.porntrex.com/get_file/12/c3333333333333333333333333333333cccc000003/3426000/3426867/3426867_1080p.mp4/",
        "1440p": "https://www.porntrex.com/get_file/12/d4444444444444444444444444444444dddd000004/3426000/3426867/3426867_1440p.mp4/",
        "2160p": "https://www.porntrex.com/get_file/12/e5555555555555555555555555555555eeee000005/3426000/3426867/3426867_2160p.mp4/",
    }
    html = f"""
    <html><body><script>
    var flashvars = {{
      video_id: '3426867',
      video_title: 'Ultra 4K Demo Scene',
      license_code: '{lic}',
      video_url: '{_obfuscate_kvs_url(urls["480p"], lic)}',
      video_url_text: '480p',
      video_alt_url: '{_obfuscate_kvs_url(urls["720p"], lic)}',
      video_alt_url_text: '720p HD',
      video_alt_url2: '{_obfuscate_kvs_url(urls["1080p"], lic)}',
      video_alt_url2_text: '1080p FHD',
      video_alt_url3: '{_obfuscate_kvs_url(urls["1440p"], lic)}',
      video_alt_url3_text: '1440p 2K',
      video_alt_url4: '{_obfuscate_kvs_url(urls["2160p"], lic)}',
      video_alt_url4_text: '2160p 4K',
      video_alt_url5: 'https://www.porntrex.com/signup/',
      video_alt_url5_text: 'VIP 8K',
      video_alt_url5_redirect: '1',
      video_alt_url6: 'http://127.0.0.1/internal.mp4',
      video_alt_url7: 'https://cdninstagram.com/forbidden.mp4',
      adv_pre_vast: 'https://go.gsrv.dev/vast.go?spaceid=1'
    }};
    </script></body></html>
    """
    item = VhubVideoItem(
        site_key="porntrex",
        video_id="3426867",
        title="Ultra 4K Demo Scene",
        url="https://www.porntrex.com/video/3426867/ultra-4k-demo-scene",
        cover_url="",
    )
    res = adapter.parse_stream_html(html, item)
    assert res is not None
    assert [c.quality for c in res.candidates] == ["4K", "1440P", "1080P", "720P", "480P"]
    assert [c.label for c in res.candidates] == ["2160p 4K", "1440p 2K", "1080p FHD", "720p HD", "480p"]
    assert [c.url for c in res.candidates] == [
        urls["2160p"],
        urls["1440p"],
        urls["1080p"],
        urls["720p"],
        urls["480p"],
    ]
    assert res.url == urls["2160p"]
    assert res.is_hls is False


def test_porntrex_detects_cloudflare_challenge() -> None:
    adapter = PornTrexAdapter()
    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    item = VhubVideoItem(
        site_key="porntrex",
        video_id="3426867",
        title="Demo",
        url="https://www.porntrex.com/video/3426867/demo",
        cover_url="",
    )
    with pytest.raises(VhubChallengeError) as exc_cat:
        adapter.parse_catalog_html(cf_html, base_url="https://www.porntrex.com/latest-updates/")
    assert exc_cat.value.kind == "cloudflare"

    with pytest.raises(VhubChallengeError) as exc_st:
        adapter.parse_stream_html(cf_html, item)
    assert exc_st.value.kind == "cloudflare"
    assert exc_st.value.url == item.url


def test_porntrex_fetch_catalog_and_resolve_stream_static_offline_session() -> None:
    list_bytes = LIST_FIXTURE.read_bytes()
    detail_bytes = DETAIL_FIXTURE.read_bytes()

    class _MockResp:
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

    class _MockSession:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, str]]] = []

        def get(self, url: str, *, headers=None, **kwargs):
            del kwargs
            self.calls.append((url, dict(headers or {})))
            if "/video/" in url:
                return _MockResp(detail_bytes, url)
            return _MockResp(list_bytes, url)

    sess = _MockSession()
    adapter = create_adapter()

    cat_page = adapter.fetch_catalog(category="4k", page=2, session=sess)
    assert len(cat_page.items) == 85
    assert cat_page.page == 2
    assert sess.calls[0][0] == "https://www.porntrex.com/categories/4k-porn/2/"
    assert "Chrome/" in sess.calls[0][1].get("User-Agent", "")

    first_item = cat_page.items[0]
    stream = adapter.resolve_stream_static(first_item, session=sess, cookies={"pt_pref": "hd"})
    assert stream is not None
    assert stream.is_hls is False
    assert stream.url.endswith("/3426867_1080p.mp4/")
    assert len(stream.candidates) == 3
    assert sess.calls[1][0] == first_item.url
    assert "pt_pref=hd" in sess.calls[1][1].get("Cookie", "")
