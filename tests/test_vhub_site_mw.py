"""Offline unit tests for MwAdapter (麻豆社 / madou.club) against real sanitized fixtures (zero network)."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

from cozone.core.vhub_models import (
    DEFAULT_DESKTOP_UA,
    VhubChallengeError,
    VhubVideoItem,
    detect_challenge_kind,
)
from cozone.core.vhub_sites.mw import (
    CATEGORIES,
    MwAdapter,
    create_adapter,
    extract_mw_code,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "mw_list.html"
DETAIL_FIXTURE = FIXTURES / "mw_detail.html"
EMBED_FIXTURE = FIXTURES / "mw_embed.html"

_DETAIL_URL = (
    "https://madou.club/"
    "%e5%b7%a8%e4%b9%b3%e7%97%b4%e5%a5%b3%e4%b8%bb%e8%a7%82%e9%95%9c%e5%a4%b4-"
    "%e6%b7%ab%e8%af%ad%e5%b0%84%e7%b2%bejoi.html"
)
_EXPECTED_EMBED_URL = "https://dash.madou.club/share/68ff2021d2f708714780a8c1"
_EXPECTED_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJhY2Nlc3MiOiJ2aWV3IiwiaWF0IjoxNzk2MTMwMTQyLCJleHAiOjE3OTYxMzAyNDJ9."
    "NXEVgedzc3c1sxu0ucmkFag6G367iQOdZDeD9bhXdYw"
)
_EXPECTED_STREAM_URL = f"https://dash.madou.club/videos/68ff2021d2f708714780a8c1/index.m3u8?token={_EXPECTED_JWT}"


class _MockResp:
    def __init__(self, body: bytes, status_code: int = 200, url: str = "") -> None:
        self._body = body
        self.status_code = status_code
        self.url = url
        self.encoding = "utf-8"

    def iter_content(self, chunk_size: int = 65536):
        del chunk_size
        yield self._body

    def close(self) -> None:
        pass


class _MockSession:
    def __init__(self, responder) -> None:
        self._responder = responder
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, *, headers=None, **kwargs):
        del kwargs
        self.calls.append((url, dict(headers or {})))
        return self._responder(url)

    def close(self) -> None:
        pass


def test_mw_adapter_metadata_factory_and_lite_safety() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, MwAdapter)
    assert adapter.key == "mw"
    assert adapter.title == "麻豆社"
    assert adapter.mirrors == ("https://madou.club",)
    assert adapter.active_base == "https://madou.club"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_mw_adapter_categories_and_url_builders() -> None:
    adapter = MwAdapter()
    cats = adapter.categories()
    assert len(cats) == len(CATEGORIES) == 8
    assert [c.key for c in cats] == [
        "latest",
        "md",
        "91cm",
        "guodong",
        "mitao",
        "tianmei",
        "xingkong",
        "hongkongdoll",
    ]
    assert cats[0].label == "最新" and cats[0].path_or_tid == "/"
    assert cats[1].label == "麻豆传媒"
    assert cats[-1].label == "HongKongDoll"

    # List & pagination URLs
    assert adapter.build_list_url() == "https://madou.club/"
    assert adapter.build_list_url("latest", page=1) == "https://madou.club/"
    assert adapter.build_list_url("latest", page=2) == "https://madou.club/page/2"
    assert adapter.build_list_url("latest", page=0) == "https://madou.club/"
    assert adapter.build_list_url("md", page=1) == "https://madou.club/category/%e9%ba%bb%e8%b1%86%e4%bc%a0%e5%aa%92"
    assert adapter.build_list_url("md", page=3) == (
        "https://madou.club/category/%e9%ba%bb%e8%b1%86%e4%bc%a0%e5%aa%92/page/3"
    )
    assert adapter.build_list_url("hongkongdoll", page=2) == "https://madou.club/category/hongkongdoll/page/2"
    assert adapter.build_list_url("unknown-cat", page=2) == "https://madou.club/page/2"
    assert adapter.build_list_url("hongkongdoll", page=1, base="https://mirror.example.org/") == (
        "https://mirror.example.org/category/hongkongdoll"
    )

    # Search URLs
    assert adapter.build_search_url("麻豆", page=1) == "https://madou.club/?s=%E9%BA%BB%E8%B1%86"
    assert adapter.build_search_url("麻豆", page=2) == "https://madou.club/page/2?s=%E9%BA%BB%E8%B1%86"
    assert adapter.build_search_url("MD0362 苏畅", page=1) == "https://madou.club/?s=MD0362%20%E8%8B%8F%E7%95%85"
    assert adapter.build_search_url("", page=2) == "https://madou.club/page/2"


def test_mw_extract_code_patterns() -> None:
    assert extract_mw_code("MD0362 踢爆 演示标题") == "MD0362"
    assert extract_mw_code("MDWP0034 淫行超商 上班偷欢女店员") == "MDWP0034"
    assert extract_mw_code("MD0180-4 夜勤病栋EP4") == "MD0180-4"
    assert extract_mw_code("MDSR0007-1 新婚妻子") == "MDSR0007-1"
    assert extract_mw_code("SZL035 示例") == "SZL035"
    assert extract_mw_code("91CM-123 演示") == "91CM-123"
    assert extract_mw_code("HMN-916 中文字幕") == "HMN-916"
    assert extract_mw_code("兔子先生 樱花妹性爱实录EP34 巨乳肥臀精油按摩") == ""
    assert extract_mw_code("巨乳痴女主观镜头 淫语射精JOI") == ""
    assert extract_mw_code("", slug="cz0006-sample") == "CZ0006"


def test_mw_parse_catalog_html_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    html = LIST_FIXTURE.read_text(encoding="utf-8")
    assert detect_challenge_kind(html) is None

    adapter = MwAdapter()
    page = adapter.parse_catalog_html(html, base_url="https://madou.club/", page=1)

    assert page.site_key == "mw"
    assert page.page == 1
    assert page.has_next is True
    assert len(page.categories) == 8
    assert len(page.items) == 19

    first = page.items[0]
    assert first.site_key == "mw"
    assert first.video_id == "28819"
    assert first.title == "巨乳痴女主观镜头 淫语射精JOI"
    assert first.url == _DETAIL_URL
    assert first.cover_url == "https://madou.club/covers/2025/10/c54836b04bf9c47.jpg"
    assert first.badge == "热门推荐"
    assert first.duration == ""
    assert first.code == ""
    assert first.cover_headers_dict()["User-Agent"] == DEFAULT_DESKTOP_UA

    # Verify HD cover upgrade stripped -240x180 for both .jpg and .png covers
    for item in page.items:
        assert item.url.startswith("https://madou.club/")
        assert item.cover_url.startswith("https://madou.club/covers/")
        assert "-240x180" not in item.cover_url
        assert "thumb.png" not in item.cover_url
        assert item.title
        assert item.badge
        assert item.video_id

    # Verify studio codes extracted from real cards (non-compliant MD0362 card filtered out)
    codes = {it.code for it in page.items if it.code}
    assert "MD0362" not in codes
    expected_codes = {
        "MDWP0034",
        "MD0180-4",
        "SZL035",
        "MDSR0007-1",
        "MD0329",
        "MD0332",
        "MD0240",
        "CZ0006",
        "MD0190-1",
    }
    assert expected_codes <= codes

    # Verify PNG thumbnail upgrade & category tag badge on later cards
    png_cards = [it for it in page.items if it.cover_url.endswith(".png")]
    assert len(png_cards) == 2
    cat_tagged = [it for it in page.items if it.badge == "麻豆导演系列"]
    assert len(cat_tagged) == 4


def test_mw_parse_catalog_html_pagination_duration_and_guards() -> None:
    adapter = MwAdapter()
    html = """
    <html><body>
      <div class="excerpts">
        <article class="excerpt excerpt-c5">
          <a class="thumbnail" href="/md9999-demo.html">
            <img src="https://madou.club/showcase/img/thumb.png" data-src="/covers/2026/01/demo-240x180.jpg">
          </a>
          <h2><a href="/md9999-demo.html">MD9999 离线演示</a></h2>
          <footer>
            <a class="post-like" data-pid="9999"></a>
            <span class="duration">32:15</span>
          </footer>
        </article>
        <article class="excerpt excerpt-c5">
          <a class="thumbnail" href="http://127.0.0.1/ssrf.html">
            <img data-src="https://madou.club/covers/2026/01/bad.jpg">
          </a>
          <h2><a href="http://127.0.0.1/ssrf.html">SSRF 拦截</a></h2>
        </article>
        <article class="excerpt excerpt-c5">
          <a class="thumbnail" href="https://ads.exoclick.com/promo.html">
            <img data-src="https://madou.club/covers/2026/01/ad.jpg">
          </a>
          <h2><a href="https://ads.exoclick.com/promo.html">广告拦截</a></h2>
        </article>
      </div>
      <div class="pagination"><ul>
        <li class="prev-page"><a href="/page/1">上一页</a></li>
        <li class="next-page"></li>
      </ul></div>
    </body></html>
    """
    page = adapter.parse_catalog_html(html, base_url="https://madou.club/page/2", page=2)
    assert page.page == 2
    assert page.has_next is False
    assert len(page.items) == 1
    it = page.items[0]
    assert it.url == "https://madou.club/md9999-demo.html"
    assert it.cover_url == "https://madou.club/covers/2026/01/demo.jpg"
    assert it.duration == "32:15"
    assert it.badge == "中文剧情"
    assert it.code == "MD9999"


def test_mw_hop1_extract_embed_url_from_detail_fixture() -> None:
    assert DETAIL_FIXTURE.is_file()
    detail_html = DETAIL_FIXTURE.read_text(encoding="utf-8")
    assert detect_challenge_kind(detail_html) is None

    adapter = MwAdapter()
    embed_url = adapter.extract_embed_url(detail_html, base_url=_DETAIL_URL)
    assert embed_url == _EXPECTED_EMBED_URL

    # parse_stream_html stays 100% pure/offline and does not emit ad scripts as streams
    item = VhubVideoItem(
        site_key="mw",
        video_id="28819",
        title="巨乳痴女主观镜头 淫语射精JOI",
        url=_DETAIL_URL,
        cover_url="https://madou.club/covers/2025/10/c54836b04bf9c47.jpg",
    )
    assert adapter.parse_stream_html(detail_html, item) is None


def test_mw_hop1_iframe_variants_and_guards() -> None:
    adapter = MwAdapter()
    # Quoted & protocol-relative iframe + ad iframe ignored
    html = """
    <html><body>
      <iframe src="https://ads.exoclick.com/share/fake"></iframe>
      <iframe src="http://127.0.0.1:8080/share/local"></iframe>
      <article class="article-content">
        <iframe src="//dash.madou.club/share/abcdef123456" frameborder="0"></iframe>
      </article>
    </body></html>
    """
    assert adapter.extract_embed_url(html, base_url=_DETAIL_URL) == "https://dash.madou.club/share/abcdef123456"
    assert adapter.extract_embed_url("<html><body>no player</body></html>", base_url=_DETAIL_URL) == ""


def test_mw_hop2_parse_embed_html_fixture() -> None:
    assert EMBED_FIXTURE.is_file()
    embed_html = EMBED_FIXTURE.read_text(encoding="utf-8")
    assert detect_challenge_kind(embed_html) is None

    adapter = MwAdapter()
    item = VhubVideoItem(
        site_key="mw",
        video_id="28819",
        title="巨乳痴女主观镜头 淫语射精JOI",
        url=_DETAIL_URL,
        cover_url="https://madou.club/covers/2025/10/c54836b04bf9c47.jpg",
    )

    # Direct offline call with default embed_base (no embed_url arg)
    res = adapter.parse_embed_html(embed_html, item)
    assert res is not None
    assert res.url == _EXPECTED_STREAM_URL
    assert res.is_hls is True
    assert res.headers["User-Agent"] == DEFAULT_DESKTOP_UA
    assert res.headers["Referer"] == "https://dash.madou.club/"
    assert res.headers["Origin"] == "https://dash.madou.club"
    assert res.title == item.title
    assert len(res.candidates) == 1
    assert res.candidates[0].url == _EXPECTED_STREAM_URL
    assert res.candidates[0].is_hls is True

    # With explicit embed_url + empty item.title fallback
    bare_item = VhubVideoItem(site_key="mw", video_id="28819", title="", url=_DETAIL_URL, cover_url="")
    res2 = adapter.parse_embed_html(embed_html, bare_item, embed_url=_EXPECTED_EMBED_URL)
    assert res2 is not None
    assert res2.url == _EXPECTED_STREAM_URL
    assert res2.headers["Referer"] == _EXPECTED_EMBED_URL
    assert res2.headers["Origin"] == "https://dash.madou.club"
    assert res2.title == "巨乳痴女主观镜头 淫语射精JOI 苏畅"

    # parse_stream_html also resolves embed HTML directly
    res3 = adapter.parse_stream_html(embed_html, item)
    assert res3 is not None
    assert res3.url == _EXPECTED_STREAM_URL


def test_mw_parse_embed_html_edge_cases() -> None:
    adapter = MwAdapter()
    item = VhubVideoItem(site_key="mw", video_id="1", title="MD0001 演示", url=_DETAIL_URL, cover_url="")

    # Empty token -> no '?token=' suffix
    no_tok = """<script>var token = ""; var m3u8 = '/videos/abc/index.m3u8';</script>"""
    r1 = adapter.parse_embed_html(no_tok, item)
    assert r1 is not None
    assert r1.url == "https://dash.madou.club/videos/abc/index.m3u8"
    assert r1.code == "MD0001"

    # Already tokenized m3u8 -> do not duplicate token param
    pre_tok = """<script>var token = "xyz"; var m3u8 = '/videos/abc/index.m3u8?token=xyz';</script>"""
    r2 = adapter.parse_embed_html(pre_tok, item)
    assert r2 is not None
    assert r2.url == "https://dash.madou.club/videos/abc/index.m3u8?token=xyz"

    # DPlayer inline URL fallback without var m3u8
    dp_inline = """<script>new DPlayer({video: {url: 'https://dash.madou.club/videos/xyz/index.m3u8?token=t1'}});</script>"""
    r3 = adapter.parse_embed_html(dp_inline, item)
    assert r3 is not None
    assert r3.url == "https://dash.madou.club/videos/xyz/index.m3u8?token=t1"

    # Forbidden SSRF stream URL rejected
    ssrf_embed = """<script>var token = "t"; var m3u8 = 'http://127.0.0.1/internal/index.m3u8';</script>"""
    assert adapter.parse_embed_html(ssrf_embed, item) is None

    # Blocked page without stream returns None
    assert adapter.parse_embed_html("<script>layer.msg('无权播放此视频');</script>", item) is None


def test_mw_resolve_stream_static_two_hop_mock_session() -> None:
    detail_bytes = DETAIL_FIXTURE.read_bytes()
    embed_bytes = EMBED_FIXTURE.read_bytes()

    def responder(url: str):
        if url == _DETAIL_URL:
            return _MockResp(detail_bytes, 200, url)
        if url == _EXPECTED_EMBED_URL:
            return _MockResp(embed_bytes, 200, url)
        raise AssertionError(f"unexpected URL requested: {url}")

    sess = _MockSession(responder)
    adapter = MwAdapter()
    item = VhubVideoItem(
        site_key="mw",
        video_id="28819",
        title="巨乳痴女主观镜头 淫语射精JOI",
        url=_DETAIL_URL,
        cover_url="https://madou.club/covers/2025/10/c54836b04bf9c47.jpg",
    )

    res = adapter.resolve_stream_static(item, session=sess, cookies={"session_flag": "ok"})
    assert res is not None
    assert res.url == _EXPECTED_STREAM_URL
    assert res.is_hls is True
    assert res.headers["User-Agent"] == DEFAULT_DESKTOP_UA
    assert res.headers["Referer"] == _EXPECTED_EMBED_URL
    assert res.headers["Origin"] == "https://dash.madou.club"

    # Verify exact two-hop request chain and Referer propagation
    assert len(sess.calls) == 2
    hop1_url, hop1_hdrs = sess.calls[0]
    hop2_url, hop2_hdrs = sess.calls[1]
    assert hop1_url == _DETAIL_URL
    assert hop1_hdrs["Referer"] == "https://madou.club/"
    assert "session_flag=ok" in hop1_hdrs.get("Cookie", "")
    assert hop2_url == _EXPECTED_EMBED_URL
    assert hop2_hdrs["Referer"] == _DETAIL_URL
    assert "session_flag=ok" in hop2_hdrs.get("Cookie", "")


def test_mw_resolve_stream_static_fast_path_and_cancellation() -> None:
    adapter = MwAdapter()

    class _NoNetSession:
        def get(self, *args, **kwargs):
            raise AssertionError("network must not be called")

    direct_item = VhubVideoItem(
        site_key="mw",
        video_id="1",
        title="MD0100 Direct",
        url=_DETAIL_URL,
        cover_url="",
        direct_play_url=_EXPECTED_STREAM_URL,
    )
    res = adapter.resolve_stream_static(direct_item, session=_NoNetSession())
    assert res is not None
    assert res.url == _EXPECTED_STREAM_URL

    # Stop callback cancels before hop 2
    detail_bytes = DETAIL_FIXTURE.read_bytes()
    stop_flag = {"cancelled": False}

    def responder(url: str):
        stop_flag["cancelled"] = True
        return _MockResp(detail_bytes, 200, url)

    sess = _MockSession(responder)
    item = VhubVideoItem(site_key="mw", video_id="28819", title="Test", url=_DETAIL_URL, cover_url="")
    with pytest.raises(RuntimeError, match="已取消"):
        adapter.resolve_stream_static(item, session=sess, stop=lambda: stop_flag["cancelled"])
    assert len(sess.calls) == 1


def test_mw_fetch_catalog_mock_session() -> None:
    list_bytes = LIST_FIXTURE.read_bytes()
    sess = _MockSession(lambda u: _MockResp(list_bytes, 200, u))
    adapter = MwAdapter()
    page = adapter.fetch_catalog(category="md", page=2, session=sess)
    assert len(page.items) == 19
    assert page.page == 2
    assert sess.calls[0][0] == "https://madou.club/category/%e9%ba%bb%e8%b1%86%e4%bc%a0%e5%aa%92/page/2"


def test_mw_challenge_detection_and_mirror_compliance() -> None:
    adapter = MwAdapter()
    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    item = VhubVideoItem(site_key="mw", video_id="1", title="Test", url=_DETAIL_URL, cover_url="")

    with pytest.raises(VhubChallengeError) as exc1:
        adapter.parse_catalog_html(cf_html)
    assert exc1.value.kind == "cloudflare"

    with pytest.raises(VhubChallengeError) as exc2:
        adapter.extract_embed_url(cf_html, base_url=_DETAIL_URL)
    assert exc2.value.kind == "cloudflare"

    with pytest.raises(VhubChallengeError) as exc3:
        adapter.parse_embed_html(cf_html, item, embed_url=_EXPECTED_EMBED_URL)
    assert exc3.value.kind == "cloudflare"

    with pytest.raises(VhubChallengeError) as exc4:
        adapter.parse_stream_html(cf_html, item)
    assert exc4.value.kind == "cloudflare"

    with pytest.raises(ValueError):
        MwAdapter(mirrors=("http://127.0.0.1:8080",))
    with pytest.raises(ValueError):
        MwAdapter(mirrors=("https://instagram.com",))
