"""Offline unit tests for JavBangersAdapter against real sanitized fixtures (zero network)."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

from cozone.core.vhub_models import DEFAULT_DESKTOP_UA, VhubChallengeError, VhubVideoItem
from cozone.core.vhub_sites.javbangers import (
    JAVBANGERS_CATEGORIES,
    JavBangersAdapter,
    create_adapter,
    decode_kvs_url,
    parse_kvs_flashvars,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "javbangers_list.html"
DETAIL_FIXTURE = FIXTURES / "javbangers_detail.html"

DETAIL_URL = (
    "https://www.javbangers.com/video/413678/"
    "siro-4924-when-i-heard-that-it-was-a-maid-cafe-clerk-i-thought-it-would-be-moe"
)
STREAM_720P = (
    "https://www.javbangers.com/get_file/4/e9d9788fe414d3aead955cd3cc2e5b8b/"
    "413000/413678/413678_720p.mp4/"
    "?v-acctoken=MTQyMHwyNjAxNDZ8MHw4NzVhNDdjY2M0NTk5ZjYwZTQyOTQwYzhiYmNkM2EwNA5d4962c5b84f73af"
)
STREAM_480P = (
    "https://www.javbangers.com/get_file/4/32978c60d239ed0f60fa3eb41ff6eff4/"
    "413000/413678/413678.mp4/"
    "?v-acctoken=NzgyfDI2MDE0NnwwfDFiMWFmYTkwNDk5MTVkNjJkNTA0YzcwYzNmOWY5Mzkw09f6a83f8fdb1590"
)


def test_javbangers_adapter_metadata_and_lite_compatibility() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, JavBangersAdapter)
    assert adapter.key == "javbangers"
    assert adapter.title == "JavBangers"
    assert adapter.mirrors == ("https://www.javbangers.com",)
    assert adapter.active_base == "https://www.javbangers.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_javbangers_categories_and_url_builders() -> None:
    adapter = create_adapter()
    cats = adapter.categories()
    assert [(c.key, c.label, c.path_or_tid) for c in cats] == [
        ("latest", "最新更新", "/latest-updates/"),
        ("top-rated", "高分精选", "/top-rated/"),
        ("most-popular", "热门排行", "/most-popular/"),
        ("uncensored", "无码专区", "/categories/uncensored/"),
        ("english-sub", "字幕专区", "/categories/english-subtitled/"),
    ]

    assert adapter.build_list_url() == "https://www.javbangers.com/latest-updates/"
    assert adapter.build_list_url("latest", page=1) == "https://www.javbangers.com/latest-updates/"
    assert adapter.build_list_url("latest", page=2) == "https://www.javbangers.com/latest-updates/2/"
    assert adapter.build_list_url("top-rated", page=3) == "https://www.javbangers.com/top-rated/3/"
    assert adapter.build_list_url("uncensored", page=1) == "https://www.javbangers.com/categories/uncensored/"
    assert adapter.build_list_url("uncensored", page=4) == "https://www.javbangers.com/categories/uncensored/4/"
    assert (
        adapter.build_list_url("english-sub", page=1)
        == "https://www.javbangers.com/categories/english-subtitled/"
    )
    assert adapter.build_list_url("unknown-key", page=0) == "https://www.javbangers.com/latest-updates/"
    assert (
        adapter.build_list_url("/categories/busty/", page=2, base="https://mirror.javbangers.com/")
        == "https://mirror.javbangers.com/categories/busty/2/"
    )

    assert adapter.build_search_url("julia") == "https://www.javbangers.com/search/julia/"
    assert adapter.build_search_url("julia", page=2) == "https://www.javbangers.com/search/julia/2/"
    assert adapter.build_search_url("SIRO 4924", page=1) == "https://www.javbangers.com/search/SIRO%204924/"
    assert adapter.build_search_url("   ", page=2) == "https://www.javbangers.com/latest-updates/2/"


def test_javbangers_parse_catalog_html_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    adapter = create_adapter()
    page = adapter.parse_catalog_html(LIST_FIXTURE.read_text(encoding="utf-8"), page=1)

    assert page.site_key == "javbangers"
    assert page.page == 1
    assert len(page.items) == 24
    assert page.has_next is True
    assert len(page.categories) == len(JAVBANGERS_CATEGORIES)

    first = page.items[0]
    assert first.site_key == "javbangers"
    assert first.video_id == "413678"
    assert first.title == "SIRO-4924 When I Heard That It Was A Maid Cafe Clerk, I Thought It Would Be Moe"
    assert first.url == DETAIL_URL
    assert first.cover_url == "https://jav.cdntrex.com/contents/videos_screenshots/413000/413678/300x168/1.jpg"
    assert first.duration == "57:46"
    assert first.badge == "HD"
    assert first.code == "SIRO-4924"
    assert first.preview_url == ""
    assert first.cover_headers_dict()["User-Agent"] == DEFAULT_DESKTOP_UA

    second = page.items[1]
    assert second.video_id == "413676"
    assert second.title == "355OPCYN-359 Sumire"
    assert second.code == "355OPCYN-359"
    assert second.duration == "55:15"

    third = page.items[2]
    assert third.video_id == "413677"
    assert third.code == "598HMT-018"
    assert third.duration == "51:16"

    # All 6 login-locked Private cards in the real fixture must be excluded
    by_id = {it.video_id: it for it in page.items}
    for priv_id in ("413673", "413668", "413663", "413665", "413662", "413643"):
        assert priv_id not in by_id

    # Three-digit minute durations on public cards (e.g. 130:29, 122:29, 147:01) must remain intact
    assert by_id["413658"].duration == "130:29"
    assert by_id["413658"].code == "300NTK-807"
    assert by_id["413648"].duration == "122:29"
    assert by_id["413648"].code == "REAL-815"
    assert by_id["413650"].duration == "147:01"
    assert by_id["413650"].code == "SCOP-793"

    # Non-code English titles must not get false slug codes
    assert by_id["413669"].code == ""
    assert by_id["413666"].code == ""
    assert by_id["413664"].code == ""

    # Never misparse favourite/watch-later tooltip spans as titles
    for it in page.items:
        assert it.title
        assert it.title not in ("Add to Favourites", "Watch Later")
        assert it.url.startswith("https://www.javbangers.com/video/")
        assert it.cover_url.startswith("https://jav.cdntrex.com/")
        assert it.duration
        assert it.badge == "HD"


def test_javbangers_parse_catalog_edge_cases_pagination_preview_and_filtering() -> None:
    adapter = create_adapter()
    synthetic_html = """
    <html><body>
      <div class="video-list">
        <div class="video-item">
          <a href="/video/9001/ipzz-100-demo" title="IPZZ-100 Demo Title" class="thumb"
             data-preview="https://jav.cdntrex.com/contents/videos_screenshots/9000/9001/preview.mp4">
            <img class="cover" src="data:image/gif;base64,R0lGODlhAQABAAAAACw="
                 data-original="//jav.cdntrex.com/contents/videos_screenshots/9000/9001/300x168/1.jpg"
                 alt="IPZZ-100 Demo Title" />
          </a>
          <div class="hd-text-icon">1080p</div>
          <div class="durations">1:02:33</div>
        </div>
        <div class="video-item private">
          <a href="https://www.javbangers.com/video/9002/private-clip" title="Private Clip" class="thumb"
             data-preview="https://jav.cdntrex.com/contents/videos_screenshots/9000/9002/preview.jpg">
            <img class="cover" data-src="https://jav.cdntrex.com/contents/videos_screenshots/9000/9002/300x168/1.jpg" />
          </a>
          <span class="ico-private">Private</span>
          <div class="durations">12:05</div>
        </div>
        <!-- Duplicate URL should be deduplicated -->
        <div class="video-item">
          <a href="/video/9001/ipzz-100-demo" title="Duplicate" class="thumb">
            <img data-original="https://jav.cdntrex.com/contents/videos_screenshots/9000/9001/300x168/1.jpg" />
          </a>
        </div>
        <!-- SSRF / forbidden / album cards must be filtered out -->
        <div class="video-item">
          <a href="http://127.0.0.1/video/9003/local" title="Local SSRF" class="thumb">
            <img data-original="https://jav.cdntrex.com/contents/9003.jpg" />
          </a>
        </div>
        <div class="video-item">
          <a href="https://www.javbangers.com/album/9004/photo-set" title="Photo Album" class="thumb">
            <img data-original="https://albums.cdntrex.com/9004.jpg" />
          </a>
        </div>
        <!-- Non-compliant title must be filtered out -->
        <div class="video-item">
          <a href="https://www.javbangers.com/video/9005/forbidden-item" title="针孔偷拍违规测试" class="thumb">
            <img data-original="https://jav.cdntrex.com/contents/videos_screenshots/9000/9005/300x168/1.jpg" />
          </a>
        </div>
      </div>
      <div class="pagination">
        <ul>
          <li class="page-current"><span>05</span></li>
          <li class="next"><span>Next</span></li>
        </ul>
      </div>
    </body></html>
    """
    page = adapter.parse_catalog_html(synthetic_html, base_url="https://www.javbangers.com/latest-updates/5/", page=5)
    assert page.page == 5
    assert page.has_next is False
    assert len(page.items) == 1

    first = page.items[0]
    assert first.video_id == "9001"
    assert first.url == "https://www.javbangers.com/video/9001/ipzz-100-demo"
    assert first.cover_url == "https://jav.cdntrex.com/contents/videos_screenshots/9000/9001/300x168/1.jpg"
    assert first.preview_url == "https://jav.cdntrex.com/contents/videos_screenshots/9000/9001/preview.mp4"
    assert first.duration == "1:02:33"
    assert first.badge == "1080p"
    assert first.code == "IPZZ-100"
    assert all(it.video_id != "9002" for it in page.items)


def test_javbangers_parse_stream_html_fixture_and_required_referer() -> None:
    assert DETAIL_FIXTURE.is_file()
    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="javbangers",
        video_id="413678",
        title="SIRO-4924 When I Heard That It Was A Maid Cafe Clerk, I Thought It Would Be Moe",
        url=DETAIL_URL,
        cover_url="https://jav.cdntrex.com/contents/videos_screenshots/413000/413678/300x168/1.jpg",
        code="SIRO-4924",
    )

    detail_html = DETAIL_FIXTURE.read_text(encoding="utf-8")
    res = adapter.parse_stream_html(detail_html, item)
    assert res is not None
    assert res.is_hls is False
    assert res.url == STREAM_720P
    assert res.title == item.title
    assert res.code == "SIRO-4924"
    assert res.preview_url == ""

    # Required playback headers (probe proved UA-only=403, UA+Referer=206)
    assert res.headers["Referer"] == DETAIL_URL
    assert res.headers["Origin"] == "https://www.javbangers.com"
    assert res.headers["User-Agent"] == DEFAULT_DESKTOP_UA

    # Multi-quality MP4 candidates sorted highest quality first (720p then 480p)
    assert len(res.candidates) == 2
    assert res.candidates[0].url == STREAM_720P
    assert res.candidates[0].label == "720p"
    assert res.candidates[0].quality == "720P"
    assert res.candidates[0].is_hls is False

    assert res.candidates[1].url == STREAM_480P
    assert res.candidates[1].label == "480p"
    assert res.candidates[1].quality == "480P"
    assert res.candidates[1].is_hls is False

    # Never leak VAST ad URLs or poster preview.mp4.jpg into stream candidates
    for cand in res.candidates:
        assert "xlviirdr" not in cand.url
        assert not cand.url.lower().endswith(".jpg")

    # Even when item.url is empty, canonical link supplies the exact detail Referer
    bare_item = VhubVideoItem(site_key="javbangers", video_id="413678", title="", url="", cover_url="")
    res_bare = adapter.parse_stream_html(detail_html, bare_item)
    assert res_bare is not None
    assert res_bare.headers["Referer"] == DETAIL_URL
    assert res_bare.title == item.title
    assert res_bare.code == "SIRO-4924"


def test_javbangers_kvs_function0_deobfuscation_and_multi_quality_sorting() -> None:
    # Plain URL passes through unchanged
    assert decode_kvs_url(STREAM_720P, "$603825119921245") == STREAM_720P

    # Verify exact KVS function/0/ permutation math with known license_code vectors
    obf_1 = (
        "function/0/https://www.javbangers.com/get_file/4/"
        "32978c60d239ed0f60fa3eb41ff6eff4abcdef0123456789/413000/413678/413678_720p.mp4/?v-acctoken=abc&rnd=123"
    )
    assert decode_kvs_url(obf_1, "$603825119921245") == (
        "https://www.javbangers.com/get_file/4/"
        "e4337e0f943f606bf2ff1addf8c2e690abcdef0123456789/413000/413678/413678_720p.mp4/?v-acctoken=abc&rnd=123"
    )

    obf_2 = (
        "function/0/https://www.javbangers.com/get_file/1/"
        "0123456789abcdef0123456789abcdef99887766/1000/1234/1234_1080p.mp4/?br=1500"
    )
    assert decode_kvs_url(obf_2, "$904512008371625") == (
        "https://www.javbangers.com/get_file/1/"
        "1f6b5779035f2dec8d844e03c19baa6299887766/1000/1234/1234_1080p.mp4/?br=1500"
    )

    # Malformed or missing license_code strips prefix safely without crashing
    assert decode_kvs_url(obf_2, "") == obf_2[len("function/0/") :]
    assert decode_kvs_url(obf_2, "not-a-license") == obf_2[len("function/0/") :]

    # End-to-end parse_stream_html with function/0/ obfuscated multi-quality flashvars
    obf_480 = (
        "function/0/https://www.javbangers.com/get_file/4/"
        "e9d9788fe414d3aead955cd3cc2e5b8b/413000/413678/413678.mp4/"
    )
    obf_1080 = (
        "function/0/https://www.javbangers.com/get_file/4/"
        "32978c60d239ed0f60fa3eb41ff6eff4abcdef0123456789/413000/413678/413678_1080p.mp4/?v-acctoken=tok"
    )
    synthetic_detail = f"""
    <html><head><title>SSIS-001 Demo</title></head><body>
    <script>
      var flashvars = {{
        video_id: '555001',
        video_title: 'SSIS-001 Obfuscated \\'Demo\\' {{KVS}}',
        license_code: '$603825119921245',
        video_url: '{obf_480}',
        video_url_text: '480p',
        video_alt_url: '{obf_1}',
        video_alt_url_text: '720p',
        video_alt_url_hd: '1',
        video_alt_url2: '{obf_1080}',
        video_alt_url2_text: '1080p',
        video_alt_url2_hd: '1',
        video_alt_url3: 'https://www.javbangers.com/login-required/',
        video_alt_url3_text: '4K',
        video_alt_url3_redirect: '1'
      }};
    </script>
    </body></html>
    """
    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="javbangers",
        video_id="555001",
        title="",
        url="https://www.javbangers.com/video/555001/ssis-001-obfuscated-demo",
        cover_url="",
    )
    res = adapter.parse_stream_html(synthetic_detail, item)
    assert res is not None
    assert res.title == "SSIS-001 Obfuscated 'Demo' {KVS}"
    assert res.code == "SSIS-001"
    assert res.headers["Referer"] == item.url
    assert res.headers["User-Agent"] == DEFAULT_DESKTOP_UA
    assert [c.quality for c in res.candidates] == ["1080P", "720P", "480P"]
    assert all(not c.url.startswith("function/0/") for c in res.candidates)
    assert res.url == (
        "https://www.javbangers.com/get_file/4/"
        "e4337e0f943f606bf2ff1addf8c2e690abcdef0123456789/413000/413678/413678_1080p.mp4/?v-acctoken=tok"
    )
    assert res.candidates[2].url == (
        "https://www.javbangers.com/get_file/4/"
        "53159ddedbe9aa8db928c53ec784ce4f/413000/413678/413678.mp4/"
    )


def test_javbangers_flashvars_assignments_and_source_fallback() -> None:
    # Standalone flashvars assignments after object literal
    snippet = """
    <script>
      var flashvars = { video_id: "777", license_code: "$603825119921245" };
      flashvars.video_url = "https://www.javbangers.com/get_file/4/abc/777.mp4/";
      flashvars["video_url_text"] = "480p";
    </script>
    """
    parsed = parse_kvs_flashvars(snippet)
    assert parsed["video_id"] == "777"
    assert parsed["video_url"] == "https://www.javbangers.com/get_file/4/abc/777.mp4/"
    assert parsed["video_url_text"] == "480p"

    # Fallback <video><source> when flashvars is absent
    adapter = create_adapter()
    fallback_html = (
        '<html><body><h1>Fallback Clip</h1>'
        '<video><source src="https://www.javbangers.com/get_file/1/xyz/clip_720p.mp4" type="video/mp4"></video>'
        "</body></html>"
    )
    item = VhubVideoItem(
        site_key="javbangers",
        video_id="778",
        title="Fallback Clip",
        url="https://www.javbangers.com/video/778/fallback-clip",
        cover_url="",
    )
    res = adapter.parse_stream_html(fallback_html, item)
    assert res is not None
    assert res.url == "https://www.javbangers.com/get_file/1/xyz/clip_720p.mp4"
    assert res.candidates[0].quality == "720P"
    assert res.headers["Referer"] == item.url

    assert adapter.parse_stream_html("<html><body><p>no video</p></body></html>", item) is None


def test_javbangers_detects_cloudflare_and_age_gate_challenges() -> None:
    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="javbangers",
        video_id="413678",
        title="Demo",
        url=DETAIL_URL,
        cover_url="",
    )
    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as cf_exc:
        adapter.parse_stream_html(cf_html, item)
    assert cf_exc.value.kind == "cloudflare"
    assert cf_exc.value.url == DETAIL_URL

    age_html = "<html><body><h1>Adult Content Warning</h1><p>I am 18 or older</p></body></html>"
    with pytest.raises(VhubChallengeError) as age_exc:
        adapter.parse_stream_html(age_html, item)
    assert age_exc.value.kind == "age_gate"


def test_javbangers_fetch_catalog_and_resolve_stream_static_with_mock_session() -> None:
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
            self.requests: list[tuple[str, dict[str, str]]] = []

        def get(self, url: str, *, headers=None, **kwargs):
            self.requests.append((url, dict(headers or {})))
            if "/video/" in url:
                return _Resp(detail_bytes, url)
            return _Resp(list_bytes, url)

    sess = _Sess()
    adapter = create_adapter()

    cat_page = adapter.fetch_catalog(category="uncensored", page=2, session=sess)
    assert len(cat_page.items) == 24
    assert cat_page.page == 2
    assert sess.requests[0][0] == "https://www.javbangers.com/categories/uncensored/2/"

    stream_res = adapter.resolve_stream_static(
        cat_page.items[0],
        session=sess,
        cookies={"confirmed": "true"},
    )
    assert stream_res is not None
    assert stream_res.url == STREAM_720P
    assert stream_res.headers["Referer"] == DETAIL_URL
    assert stream_res.headers["User-Agent"] == DEFAULT_DESKTOP_UA
    assert sess.requests[1][0] == DETAIL_URL
    assert "confirmed=true" in sess.requests[1][1].get("Cookie", "")
