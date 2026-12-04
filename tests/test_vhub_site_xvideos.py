"""Offline unit tests for XVideosAdapter against real sanitized fixtures (zero network)."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

from cozone.core.vhub_models import VhubChallengeError, VhubVideoItem
from cozone.core.vhub_sites.xvideos import XVideosAdapter, create_adapter

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "xvideos_list.html"
DETAIL_FIXTURE = FIXTURES / "xvideos_detail.html"


def test_xvideos_adapter_metadata_factory_and_lite_safety() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, XVideosAdapter)
    assert adapter.key == "xvideos"
    assert adapter.title == "XVideos"
    assert adapter.mirrors == ("https://www.xvideos.com",)
    assert adapter.active_base == "https://www.xvideos.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_xvideos_adapter_categories_and_url_builders() -> None:
    adapter = create_adapter()
    cats = adapter.categories()
    assert [(c.key, c.label, c.path_or_tid) for c in cats] == [
        ("home", "推荐热门", "/"),
        ("new", "最新发布", "/new/1"),
        ("best", "精选榜单", "/best"),
        ("japanese", "日系专区", "/?k=japanese"),
        ("hd", "高清专区", "/?k=hd+1080p"),
    ]

    # List URLs & pagination
    assert adapter.build_list_url() == "https://www.xvideos.com/"
    assert adapter.build_list_url("home", page=1) == "https://www.xvideos.com/"
    assert adapter.build_list_url("home", page=2) == "https://www.xvideos.com/new/1"
    assert adapter.build_list_url("home", page=3) == "https://www.xvideos.com/new/2"
    assert adapter.build_list_url("home", page=0) == "https://www.xvideos.com/"
    assert adapter.build_list_url("new", page=1) == "https://www.xvideos.com/new/1"
    assert adapter.build_list_url("new", page=2) == "https://www.xvideos.com/new/2"
    assert adapter.build_list_url("best", page=1) == "https://www.xvideos.com/best"
    assert adapter.build_list_url("best", page=2) == "https://www.xvideos.com/best?p=1"
    assert adapter.build_list_url("japanese", page=1) == "https://www.xvideos.com/?k=japanese"
    assert adapter.build_list_url("japanese", page=2) == "https://www.xvideos.com/?k=japanese&p=1"
    assert adapter.build_list_url("hd", page=1) == "https://www.xvideos.com/?k=hd+1080p"
    assert adapter.build_list_url("hd", page=3) == "https://www.xvideos.com/?k=hd+1080p&p=2"
    assert adapter.build_list_url("unknown_key", page=1) == "https://www.xvideos.com/"
    assert adapter.build_list_url("/c/Asian_Woman-32", page=1) == "https://www.xvideos.com/c/Asian_Woman-32"
    assert adapter.build_list_url("home", page=2, base="https://mirror.xvideos.com/") == "https://mirror.xvideos.com/new/1"

    # Search URLs (0-based p={page_zero})
    assert adapter.build_search_url("japanese", page=1) == "https://www.xvideos.com/?k=japanese&p=0"
    assert adapter.build_search_url("hd 1080p", page=2) == "https://www.xvideos.com/?k=hd+1080p&p=1"
    assert adapter.build_search_url("中文 测试", page=1) == "https://www.xvideos.com/?k=%E4%B8%AD%E6%96%87+%E6%B5%8B%E8%AF%95&p=0"
    assert adapter.build_search_url("   ", page=1) == "https://www.xvideos.com/"


def test_xvideos_adapter_parse_catalog_html_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    adapter = create_adapter()
    html_text = LIST_FIXTURE.read_text(encoding="utf-8")
    page = adapter.parse_catalog_html(html_text, base_url="https://www.xvideos.com/", page=1)

    assert page.site_key == "xvideos"
    assert page.page == 1
    assert page.has_next is True
    assert len(page.categories) == 5
    assert len(page.items) == 47

    # Verify first three items match verified probe_manifest.json entries
    first, second, third = page.items[0], page.items[1], page.items[2]
    assert first.video_id == "oloufabf8c2"
    assert first.title == "THREE OF THE DAWN-A KOREAN LOVE STORY Part 1-Aipornmix(Generated AI)"
    assert (
        first.url
        == "https://www.xvideos.com/video.oloufabf8c2/59904886/0/three_of_the_dawn-a_korean_love_story_part_1-aipornmix_generated_ai_"
    )
    assert first.cover_url == "https://thumb-cdn77.xvideos-cdn.com/c993b5e0-8413-4c32-81f4-02046570a4e4/6/xv_26_t.jpg"
    assert first.duration == "10分钟"
    assert first.badge == "1080p"
    assert first.preview_url.endswith("/preview.mp4")

    assert second.video_id == "olobclp5eb7"
    assert second.title == "WTF!!! HOW OLD IS SHE? 18"
    assert second.duration == "13分钟"
    assert second.badge == "1440p"

    assert third.video_id == "olpcmaa5290"
    assert third.badge == "1080p"

    # Every single parsed card must be clean, concrete, and free of placeholders / raw entities
    badges_seen = {it.badge for it in page.items}
    assert {"1080p", "1440p", "720p"}.issubset(badges_seen)
    for it in page.items:
        assert it.site_key == "xvideos"
        assert it.video_id
        assert it.title
        assert "&ntilde;" not in it.title and "&#039;" not in it.title and "&mdash;" not in it.title
        assert it.url.startswith("https://www.xvideos.com/video.")
        assert "/THUMBNUM/" not in it.url
        assert it.cover_url.startswith("https://")
        assert "THUMBNUM" not in it.cover_url
        assert "lightbox-blank.gif" not in it.cover_url
        assert it.duration
        assert it.preview_url.endswith("/preview.mp4")
        hdrs = it.cover_headers_dict()
        assert "Chrome/" in hdrs["User-Agent"]
        assert "Accept" in hdrs

    # Spot-check a card whose raw HTML had THUMBNUM in both data-src and href
    by_id = {it.video_id: it for it in page.items}
    assert by_id["olpdhupaae6"].cover_url.endswith("/6/xv_1_t.jpg")
    assert "/0/" in by_id["olpdhupaae6"].url
    assert by_id["olkhbim0388"].cover_url.endswith("/6/xv_1_t.jpg")
    assert by_id["olucvhab5b7"].cover_url.endswith("/6/xv_2_t.jpg")  # resolved from data-sfwthumb
    # Spot-check HTML entity decoding on Spanish title
    assert "mañana" in by_id["olpodcc404b"].title


def test_xvideos_adapter_parse_stream_html_fixture() -> None:
    assert DETAIL_FIXTURE.is_file()
    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="xvideos",
        video_id="oloufabf8c2",
        title="THREE OF THE DAWN-A KOREAN LOVE STORY Part 1-Aipornmix(Generated AI)",
        url="https://www.xvideos.com/video.oloufabf8c2/59904886/0/three_of_the_dawn-a_korean_love_story_part_1-aipornmix_generated_ai_",
        cover_url="https://thumb-cdn77.xvideos-cdn.com/c993b5e0-8413-4c32-81f4-02046570a4e4/6/xv_26_t.jpg",
        preview_url="https://thumb-cdn77.xvideos-cdn.com/c993b5e0-8413-4c32-81f4-02046570a4e4/6/preview.mp4",
    )
    html_text = DETAIL_FIXTURE.read_text(encoding="utf-8")
    res = adapter.parse_stream_html(html_text, item)

    assert res is not None
    assert (
        res.url
        == "https://hls-cdn77.xvideos-cdn.com/cwCgXe-PtWYYOzza0cvxVQ==,1796141000/c993b5e0-8413-4c32-81f4-02046570a4e4/6/hls.m3u8"
    )
    assert res.is_hls is True
    assert res.title == item.title
    assert res.preview_url == item.preview_url

    # Verified headers
    assert "Chrome/" in res.headers["User-Agent"]
    assert res.headers["Referer"] == item.url
    assert res.headers["Origin"] == "https://www.xvideos.com"

    # Multi-candidate result: HLS primary + High MP4 fallback (Low == High deduplicated in fixture)
    assert len(res.candidates) == 2
    assert res.candidates[0].url == res.url
    assert res.candidates[0].is_hls is True
    assert res.candidates[1].url.startswith("https://mp4-cdn77.xvideos-cdn.com/")
    assert "mp4_sd.mp4" in res.candidates[1].url
    assert res.candidates[1].is_hls is False
    assert res.candidates[1].quality == "HD"

    # Subtitles parsed from html5player.setSubtitles(...)
    assert len(res.subtitles) == 24
    sub_langs = {s.lang: s for s in res.subtitles}
    assert "zh" in sub_langs
    assert sub_langs["zh"].label == "中文"
    assert "subtitle_zh.vtt" in sub_langs["zh"].url
    assert "en" in sub_langs
    assert "subtitle_en.vtt" in sub_langs["en"].url


def test_xvideos_adapter_parse_stream_html_all_three_distinct_candidates() -> None:
    adapter = create_adapter()
    detail_html = """
    <html><head><title>Sample - XVIDEOS.COM</title></head><body>
    <script>
      html5player.setVideoTitle('SSIS-123 Demo Title');
      html5player.setVideoUrlLow("https:\\/\\/mp4-cdn77.xvideos-cdn.com\\/vid\\/low.mp4?token=1");
      html5player.setVideoUrlHigh("https:\\/\\/mp4-cdn77.xvideos-cdn.com\\/vid\\/high.mp4?token=2");
      html5player.setVideoHLS("https:\\/\\/hls-cdn77.xvideos-cdn.com\\/vid\\/hls.m3u8");
    </script>
    </body></html>
    """
    item = VhubVideoItem(
        site_key="xvideos",
        video_id="demo123",
        title="",
        url="https://www.xvideos.com/video.demo123/sample",
        cover_url="",
    )
    res = adapter.parse_stream_html(detail_html, item)
    assert res is not None
    assert res.url == "https://hls-cdn77.xvideos-cdn.com/vid/hls.m3u8"
    assert res.is_hls is True
    assert res.title == "SSIS-123 Demo Title"
    assert res.code == "SSIS-123"
    assert [(c.url, c.quality, c.is_hls) for c in res.candidates] == [
        ("https://hls-cdn77.xvideos-cdn.com/vid/hls.m3u8", "HD", True),
        ("https://mp4-cdn77.xvideos-cdn.com/vid/high.mp4?token=2", "HD", False),
        ("https://mp4-cdn77.xvideos-cdn.com/vid/low.mp4?token=1", "SD", False),
    ]


def test_xvideos_adapter_parse_stream_mp4_only_and_ld_json_fallback() -> None:
    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="xvideos",
        video_id="mp4only",
        title="MP4 Only Video",
        url="https://www.xvideos.com/video.mp4only/mp4_only",
        cover_url="",
    )

    mp4_html = """
    <script>
      html5player.setVideoUrlHigh('https://mp4-cdn77.xvideos-cdn.com/a/high.mp4');
      html5player.setVideoUrlLow('https://mp4-cdn77.xvideos-cdn.com/a/low.mp4');
    </script>
    """
    res_mp4 = adapter.parse_stream_html(mp4_html, item)
    assert res_mp4 is not None
    assert res_mp4.url == "https://mp4-cdn77.xvideos-cdn.com/a/high.mp4"
    assert res_mp4.is_hls is False
    assert [c.url for c in res_mp4.candidates] == [
        "https://mp4-cdn77.xvideos-cdn.com/a/high.mp4",
        "https://mp4-cdn77.xvideos-cdn.com/a/low.mp4",
    ]

    ld_html = """
    <script type="application/ld+json">
    {"@type":"VideoObject","contentUrl":"https://mp4-cdn77.xvideos-cdn.com/b/sd.mp4"}
    </script>
    """
    res_ld = adapter.parse_stream_html(ld_html, item)
    assert res_ld is not None
    assert res_ld.url == "https://mp4-cdn77.xvideos-cdn.com/b/sd.mp4"
    assert res_ld.is_hls is False


def test_xvideos_adapter_rejects_ads_ssrf_premium_and_handles_empty_or_challenge() -> None:
    adapter = create_adapter()

    # Empty / malformed input
    empty_page = adapter.parse_catalog_html("", page=2)
    assert empty_page.items == ()
    assert empty_page.page == 2
    assert empty_page.has_next is False

    item = VhubVideoItem(
        site_key="xvideos",
        video_id="v1",
        title="Test",
        url="https://www.xvideos.com/video.v1/test",
        cover_url="",
    )
    assert adapter.parse_stream_html("", item) is None
    assert adapter.parse_stream_html("<html><body>no video here</body></html>", item) is None

    # Challenge detection
    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as cf_cat_exc:
        adapter.parse_catalog_html(cf_html, page=1)
    assert cf_cat_exc.value.kind == "cloudflare"

    with pytest.raises(VhubChallengeError) as cf_st_exc:
        adapter.parse_stream_html(cf_html, item)
    assert cf_st_exc.value.kind == "cloudflare"
    assert cf_st_exc.value.url == item.url

    age_html = "<html><body><div>Age verification - I am 18 or older</div></body></html>"
    with pytest.raises(VhubChallengeError) as age_exc:
        adapter.parse_stream_html(age_html, item)
    assert age_exc.value.kind == "age_gate"

    # SSRF / ad domains / premium xvideos.red filtered out
    unsafe_stream_html = """
    <script>
      html5player.setVideoHLS('http://127.0.0.1/internal/hls.m3u8');
      html5player.setVideoUrlHigh('https://exoclick.com/ad/video.mp4');
      html5player.setVideoUrlLow('https://10.0.0.1/private.mp4');
    </script>
    """
    assert adapter.parse_stream_html(unsafe_stream_html, item) is None

    mixed_list_html = """
    <div id="video_ok1" data-eid="ok1" class="thumb-block">
      <div class="thumb"><a href="/video.ok1/sample_one"><img src="https://assets-cdn77.xvideos-cdn.com/img/lightbox/lightbox-blank.gif" data-src="https://thumb-cdn77.xvideos-cdn.com/1/xv_1_t.jpg" /></a><span class="video-hd-mark">4K</span></div>
      <div class="thumb-under"><p class="title"><a href="/video.ok1/sample_one" title="Valid 4K Video">Valid 4K Video</a></p><span class="duration">8分钟</span></div>
    </div>
    <div id="video_ok1" data-eid="ok1" class="thumb-block">
      <div class="thumb"><a href="/video.ok1/sample_one"><img data-src="https://thumb-cdn77.xvideos-cdn.com/1/xv_1_t.jpg" /></a></div>
      <div class="thumb-under"><p class="title"><a href="/video.ok1/sample_one" title="Duplicate Video">Duplicate Video</a></p></div>
    </div>
    <div id="video_red1" data-eid="red1" class="thumb-block">
      <div class="thumb"><a href="https://www.xvideos.red/video.red1/premium"><img data-src="https://thumb-cdn77.xvideos-cdn.com/2/xv_1_t.jpg" /></a></div>
      <div class="thumb-under"><p class="title"><a href="https://www.xvideos.red/video.red1/premium" title="Premium">Premium</a></p></div>
    </div>
    <div id="video_ssrf" data-eid="ssrf" class="thumb-block">
      <div class="thumb"><a href="/video.ssrf/bad"><img data-src="http://192.168.1.1/thumb.jpg" /></a></div>
      <div class="thumb-under"><p class="title"><a href="/video.ssrf/bad" title="SSRF">SSRF</a></p></div>
    </div>
    <div class="pagination"><ul><li><a class="active">1</a></li></ul></div>
    """
    parsed = adapter.parse_catalog_html(mixed_list_html, page=1)
    assert len(parsed.items) == 1
    assert parsed.items[0].video_id == "ok1"
    assert parsed.items[0].badge == "4K"
    assert parsed.has_next is False


def test_xvideos_adapter_offline_fetch_catalog_and_resolve_stream_static() -> None:
    list_bytes = LIST_FIXTURE.read_bytes()
    detail_bytes = DETAIL_FIXTURE.read_bytes()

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
        def __init__(self) -> None:
            self.requests: list[tuple[str, dict[str, str]]] = []

        def get(self, url: str, *, headers=None, **kwargs):
            self.requests.append((url, dict(headers or {})))
            if "/video." in url:
                return _Resp(detail_bytes, url)
            return _Resp(list_bytes, url)

    sess = _Sess()
    adapter = create_adapter()

    catalog = adapter.fetch_catalog(category="home", page=1, session=sess)
    assert len(catalog.items) == 47
    assert sess.requests[0][0] == "https://www.xvideos.com/"
    assert "Chrome/" in sess.requests[0][1]["User-Agent"]

    first_item = catalog.items[0]
    stream = adapter.resolve_stream_static(first_item, session=sess)
    assert stream is not None
    assert stream.is_hls is True
    assert stream.url.endswith("/hls.m3u8")
    assert len(stream.candidates) == 2
    assert sess.requests[1][0] == first_item.url
    assert stream.headers["Referer"] == first_item.url
    assert stream.headers["Origin"] == "https://www.xvideos.com"
