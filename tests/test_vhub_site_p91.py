"""Offline unit tests for P91Adapter against real sanitized fixtures (zero network)."""
from __future__ import annotations

import ast
import base64
import json
from pathlib import Path
import sys
from urllib.parse import quote

import pytest

from cozone.core.vhub_models import (
    DEFAULT_DESKTOP_UA,
    VhubChallengeError,
    VhubVideoItem,
)
from cozone.core.vhub_sites import p91
from cozone.core.vhub_sites.p91 import (
    ADAPTER,
    P91_CATEGORIES,
    P91Adapter,
    create_adapter,
    decode_strencode,
    decode_strencode2,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "p91_list.html"
DETAIL_FIXTURE = FIXTURES / "p91_detail.html"
PROBE_MANIFEST = FIXTURES / "probe_manifest.json"
ADAPTER_SOURCE = Path(__file__).resolve().parent.parent / "cozone" / "core" / "vhub_sites" / "p91.py"


class _MockResponse:
    def __init__(self, payload: bytes, url: str, status_code: int = 200) -> None:
        self._payload = payload
        self.url = url
        self.status_code = status_code
        self.encoding = "utf-8"

    def iter_content(self, chunk_size: int = 65536):
        del chunk_size
        yield self._payload

    def close(self) -> None:
        return


class _MockSession:
    def __init__(self, payload: bytes, final_url: str = "", status_code: int = 200) -> None:
        self._payload = payload
        self._final_url = final_url
        self._status_code = status_code
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, *, headers=None, **kwargs):
        del kwargs
        hdrs = dict(headers or {})
        self.calls.append((url, hdrs))
        return _MockResponse(self._payload, self._final_url or url, status_code=self._status_code)


def test_p91_adapter_identity_exports_and_manifest_alignment() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, P91Adapter)
    assert isinstance(ADAPTER, P91Adapter)
    assert adapter.key == "p91"
    assert adapter.title == "91porn"
    assert adapter.mirrors == ("https://91porn.com",)
    assert adapter.active_base == "https://91porn.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False

    manifest = json.loads(PROBE_MANIFEST.read_text(encoding="utf-8"))
    entry = next(c for c in manifest["candidates"] if c["key"] == "p91")
    assert tuple(entry["mirrors"]) == adapter.mirrors
    assert entry["title"] == adapter.title
    assert entry["requires_webengine_catalog"] is False
    assert entry["requires_webengine_stream"] is False
    assert [c["key"] for c in entry["categories"]] == [c.key for c in adapter.categories()]
    assert [c["path_or_tid"] for c in entry["categories"]] == [c.path_or_tid for c in adapter.categories()]

    cov_hdrs = adapter.cover_headers("https://1729130453.rsc.cdn77.org/thumb/1263630.jpg")
    assert cov_hdrs["User-Agent"] == entry["cover_headers"]["User-Agent"]
    assert "Referer" not in cov_hdrs

    st_hdrs = adapter.stream_headers("https://la.btc620.com//mp43/1262464.mp4", referer_url="https://91porn.com/")
    assert st_hdrs == entry["stream_headers"]
    assert st_hdrs["User-Agent"] == DEFAULT_DESKTOP_UA


def test_p91_adapter_categories_and_url_builders() -> None:
    adapter = P91Adapter()
    cats = adapter.categories()
    assert len(cats) == len(P91_CATEGORIES) == 5
    assert [c.key for c in cats] == ["rf", "top", "hd", "mf", "long"]

    # List URL builder: defaults, known categories, paging, clamping, base override, custom key/path
    assert adapter.build_list_url() == "https://91porn.com/v.php?category=rf&viewtype=basic&page=1"
    assert adapter.build_list_url("all", page=0) == "https://91porn.com/v.php?category=rf&viewtype=basic&page=1"
    assert adapter.build_list_url("top", page=2) == "https://91porn.com/v.php?category=top&viewtype=basic&page=2"
    assert adapter.build_list_url("hd", page=3) == "https://91porn.com/v.php?category=hd&viewtype=basic&page=3"
    assert adapter.build_list_url("mf", page=1) == "https://91porn.com/v.php?category=mf&viewtype=basic&page=1"
    assert adapter.build_list_url("long", page=5) == "https://91porn.com/v.php?category=long&viewtype=basic&page=5"
    assert (
        adapter.build_list_url("rf", page=4, base="https://mirror.example.org/")
        == "https://mirror.example.org/v.php?category=rf&viewtype=basic&page=4"
    )
    assert (
        adapter.build_list_url("/v.php?category=top&m=-1&viewtype=basic", page=2)
        == "https://91porn.com/v.php?category=top&m=-1&viewtype=basic&page=2"
    )
    assert adapter.build_list_url("longer", page=2) == "https://91porn.com/v.php?category=longer&viewtype=basic&page=2"

    # Search URL builder: CJK encoding, spaces, paging, empty fallback
    assert (
        adapter.build_search_url("黑丝", page=2)
        == "https://91porn.com/search_result.php?search_id=%E9%BB%91%E4%B8%9D&search_type=search_videos&page=2"
    )
    assert (
        adapter.build_search_url("HD 1080p", page=1, base="https://mirror.example.org/")
        == "https://mirror.example.org/search_result.php?search_id=HD%201080p&search_type=search_videos&page=1"
    )
    assert adapter.build_search_url("   ", page=2) == "https://91porn.com/v.php?category=rf&viewtype=basic&page=2"


def test_p91_parse_catalog_html_real_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    adapter = P91Adapter()
    html = LIST_FIXTURE.read_text(encoding="utf-8")
    page = adapter.parse_catalog_html(html, base_url="https://91porn.com/v.php?category=rf&viewtype=basic&page=1", page=1)

    assert page.site_key == "p91"
    assert page.page == 1
    assert page.has_next is True
    assert len(page.categories) == 5

    # Real fixture has 24 visible cards (col-lg-3) + 23 CSS-hidden decoys (col-lg-8)
    assert len(page.items) == 24
    video_ids = [it.video_id for it in page.items]
    assert len(set(video_ids)) == 24

    first = page.items[0]
    assert first.site_key == "p91"
    assert first.video_id == "321605287bd62219f122"
    assert first.title == "我女朋友同事知道她私下这么反差吗"
    assert first.url.startswith("https://91porn.com/view_video.php?viewkey=321605287bd62219f122")
    assert first.cover_url == "https://1729130453.rsc.cdn77.org/thumb/1263630.jpg"
    assert first.duration == "00:06:18"
    assert first.badge == "HD"
    assert first.cover_headers_dict()["User-Agent"] == DEFAULT_DESKTOP_UA

    # Verify original + HD combined badge & non-HD cards are faithfully extracted
    badges = {it.video_id: it.badge for it in page.items}
    assert badges["125e7bf652484d694bf9"] == "HD · 原创"
    assert badges["5aba74c82aa48d7b1377"] == ""
    assert all(it.title and it.title != "91porn video" for it in page.items)
    assert all(it.cover_url.startswith("https://") and it.cover_url.endswith(".jpg") for it in page.items)
    assert all(":" in it.duration for it in page.items)


def test_p91_parse_catalog_classic_well_layout_and_last_page() -> None:
    """Sidebar/classic ``well well-sm`` + ``span.video-title`` layout also parses cleanly."""
    adapter = P91Adapter()
    html = """
    <html><body>
      <div class="well well-sm">
        <a href="/view_video.php?viewkey=aaa111bbb222">
          <div class="thumb-overlay">
            <img class="img-responsive" data-original="//cdn.example.org/thumb/1001.jpg" />
            <div class="original-text-icon">91</div>
            <span class="duration">00:12:34</span>
          </div>
          <span class="video-title title-truncate">经典布局标题 &amp; 测试</span>
        </a>
      </div>
      <div style="display: none;">
        <a href="/view_video.php?viewkey=hidden999">
          <img src="https://cdn.example.org/thumb/9999.jpg" />
          <span class="video-title">隐藏干扰卡</span>
        </a>
      </div>
      <div id="paging"><div class="pagingnav"><form><span class="pagingnav">5</span></form></div></div>
    </body></html>
    """
    page = adapter.parse_catalog_html(html, base_url="https://91porn.com/v.php?category=top&page=5", page=5)
    assert page.page == 5
    assert page.has_next is False
    assert len(page.items) == 1
    it = page.items[0]
    assert it.video_id == "aaa111bbb222"
    assert it.title == "经典布局标题 & 测试"
    assert it.url == "https://91porn.com/view_video.php?viewkey=aaa111bbb222"
    assert it.cover_url == "https://cdn.example.org/thumb/1001.jpg"
    assert it.duration == "00:12:34"
    assert it.badge == "原创"


def test_p91_parse_stream_html_real_fixture() -> None:
    assert DETAIL_FIXTURE.is_file()
    adapter = P91Adapter()
    html = DETAIL_FIXTURE.read_text(encoding="utf-8")
    item = VhubVideoItem(
        site_key="p91",
        video_id="c15e2e6dcc23f365f786",
        title="",
        url="https://91porn.com/view_video.php?viewkey=c15e2e6dcc23f365f786&page=5&viewtype=basic&category=rf",
        cover_url="https://1729130453.rsc.cdn77.org/thumb/1262464.jpg",
    )
    res = adapter.parse_stream_html(html, item)
    assert res is not None
    assert res.url.startswith("https://la.btc620.com//mp43/1262464.mp4?st=Ac_qdV3MhMkomXYk5ZmkUg")
    assert res.is_hls is False
    assert res.headers == {"User-Agent": DEFAULT_DESKTOP_UA}
    assert res.title == "真实约会朋友的老婆 两个孩子的妈 片老公出来买菜"

    # Must NEVER include the commented-out decoy <source> or the Kwai preroll ad MP4
    cand_urls = [c.url for c in res.candidates]
    assert cand_urls == [res.url]
    assert all("358999.mp4" not in u for u in cand_urls)
    assert all("kwai.net" not in u and "ad-i18n-dsp" not in u for u in cand_urls)


def test_p91_stream_decoders_and_fallbacks() -> None:
    adapter = P91Adapter()
    item = VhubVideoItem(
        site_key="p91",
        video_id="demo123",
        title="Demo Title",
        url="https://91porn.com/view_video.php?viewkey=demo123",
        cover_url="",
    )

    # 1. Double-encoded strencode2 helper
    raw_tag = "<source src='https://cdn.example.org/hls/123/index.m3u8' type='application/x-mpegURL'>"
    assert decode_strencode2(quote(raw_tag)) == raw_tag
    assert decode_strencode2(quote(quote(raw_tag))) == raw_tag
    assert decode_strencode2("") == ""

    # 2. Legacy strencode(encoded, key) XOR+base64 fallback -> HLS
    key = "k91"
    inner_b64 = base64.b64encode(raw_tag.encode("utf-8"))
    xored = bytes(b ^ key.encode("utf-8")[i % len(key)] for i, b in enumerate(inner_b64))
    enc = base64.b64encode(xored).decode("ascii")
    assert decode_strencode(enc, key) == raw_tag
    assert decode_strencode("!!!not-base64!!!", "k") == ""
    res_xor = adapter.parse_stream_html(f'<script>document.write(strencode("{enc}", "{key}"));</script>', item)
    assert res_xor is not None
    assert res_xor.url == "https://cdn.example.org/hls/123/index.m3u8"
    assert res_xor.is_hls is True
    assert res_xor.title == "Demo Title"

    # 3. Active <video>/<source>/<track> fallback (ignores commented decoy & preroll ad)
    html_source = """
    <video id="player_one">
      <!-- <source src="https://ccm.91p52.com/358999.mp4" type="video/mp4"> -->
      <source src="https://cdn.example.org/mp4hd/999.mp4" type="video/mp4" />
      <track kind="subtitles" srclang="zh" label="中文" src="/subs/999.vtt" />
    </video>
    <script>
      player.preroll({ src: { src: "https://g-br-cdn.kwai.net/bs2/ad-i18n-dsp/ad.mp4", type: "video/mp4" } });
    </script>
    """
    res_src = adapter.parse_stream_html(html_source, item)
    assert res_src is not None
    assert res_src.url == "https://cdn.example.org/mp4hd/999.mp4"
    assert res_src.is_hls is False
    assert len(res_src.subtitles) == 1
    assert res_src.subtitles[0].url == "https://91porn.com/subs/999.vtt"

    # 4. Script direct m3u8 fallback when no strencode2 / <source>
    html_script = """
    <script>
      player.preroll({ src: { src: "https://g-br-cdn.kwai.net/bs2/ad-i18n-dsp/ad.mp4" } });
      var videoSrc = "https://cdn.example.org/vod/720p/stream.m3u8";
    </script>
    """
    res_script = adapter.parse_stream_html(html_script, item)
    assert res_script is not None
    assert res_script.url == "https://cdn.example.org/vod/720p/stream.m3u8"
    assert res_script.is_hls is True

    # 5. Compact page with passive CF JSD beacon + real strencode2 must still succeed
    compact_cf_beacon = (
        f'<script>document.write(strencode2("{quote(raw_tag)}"));</script>'
        '<script>var u="/cdn-cgi/challenge-platform/scripts/jsd/main.js";</script>'
    )
    res_compact = adapter.parse_stream_html(compact_cf_beacon, item)
    assert res_compact is not None
    assert res_compact.url == "https://cdn.example.org/hls/123/index.m3u8"


def test_p91_fetch_catalog_and_resolve_stream_static_headers_and_cookies() -> None:
    adapter = P91Adapter()

    # Catalog HTTP call sends Accept-Language: zh-CN,zh;q=0.9 and Cookie: language=cn_CN
    list_sess = _MockSession(LIST_FIXTURE.read_bytes())
    page = adapter.fetch_catalog(category="rf", page=1, session=list_sess, cookies={"extra": "1"})
    assert len(page.items) == 24
    assert len(list_sess.calls) == 1
    req_url, req_hdrs = list_sess.calls[0]
    assert req_url == "https://91porn.com/v.php?category=rf&viewtype=basic&page=1"
    assert "zh-CN,zh;q=0.9" in req_hdrs.get("Accept-Language", "")
    assert "language=cn_CN" in req_hdrs.get("Cookie", "")
    assert "extra=1" in req_hdrs.get("Cookie", "")

    # Search HTTP call routes to search_result.php
    search_sess = _MockSession(LIST_FIXTURE.read_bytes())
    adapter.fetch_catalog(query="黑丝", page=2, session=search_sess)
    assert search_sess.calls[0][0] == (
        "https://91porn.com/search_result.php?search_id=%E9%BB%91%E4%B8%9D&search_type=search_videos&page=2"
    )

    # Detail HTTP call sends language=cn_CN + Accept-Language and decodes strencode2
    detail_sess = _MockSession(DETAIL_FIXTURE.read_bytes())
    item = page.items[0]
    res = adapter.resolve_stream_static(item, session=detail_sess)
    assert res is not None
    assert res.url.startswith("https://la.btc620.com//mp43/1262464.mp4")
    assert res.is_hls is False
    assert "zh-CN,zh;q=0.9" in detail_sess.calls[0][1].get("Accept-Language", "")
    assert "language=cn_CN" in detail_sess.calls[0][1].get("Cookie", "")


def test_p91_resilience_empty_login_gate_challenge_and_ssrf_guards() -> None:
    adapter = P91Adapter()
    item = VhubVideoItem(
        site_key="p91",
        video_id="v1",
        title="Test",
        url="https://91porn.com/view_video.php?viewkey=v1",
        cover_url="",
    )

    # Empty / malformed HTML never crashes
    empty_page = adapter.parse_catalog_html("", page=1)
    assert empty_page.items == ()
    assert empty_page.has_next is False
    assert adapter.parse_catalog_html("<div><a href='broken", page=1).items == ()
    assert adapter.parse_stream_html("", item) is None
    assert adapter.parse_stream_html("<html><body>no player</body></html>", item) is None

    # Login-gated page with only commented <source> + preroll ad returns None
    login_gated = """
    <html><body>
      <div>作为游客，你每天只可观看10个视频，请登录。</div>
      <video id="player_one">
        <!-- <source src="https://ccm.91p52.com/358999.mp4" type="video/mp4"> -->
      </video>
      <script>
        player.preroll({ src: { src: "https://g-br-cdn.kwai.net/bs2/ad-i18n-dsp/ad.mp4", type: "video/mp4" } });
      </script>
    </body></html>
    """
    assert adapter.parse_stream_html(login_gated, item) is None

    # Preview-only clip returns None
    preview_only = '<video><source src="https://cdn.example.org/clips/preview.mp4" type="video/mp4"></video>'
    assert adapter.parse_stream_html(preview_only, item) is None

    # Cloudflare challenge page without stream raises VhubChallengeError
    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.parse_stream_html(cf_html, item)
    assert exc_info.value.kind == "cloudflare"
    assert exc_info.value.url == item.url

    # SSRF & compliance URLs in catalog and detail are stripped
    ssrf_catalog = """
    <a href="http://127.0.0.1/view_video.php?viewkey=local1">
      <img src="https://cdn.example.org/thumb/1.jpg" /><bdi>Local</bdi>
    </a>
    <a href="https://instagram.com/view_video.php?viewkey=ig1">
      <img src="https://cdn.example.org/thumb/2.jpg" /><bdi>IG</bdi>
    </a>
    <a href="https://51cg1.com/view_video.php?viewkey=bad1">
      <img src="https://cdn.example.org/thumb/3.jpg" /><bdi>Bad</bdi>
    </a>
    """
    assert adapter.parse_catalog_html(ssrf_catalog).items == ()

    ssrf_stream = quote("<source src='http://10.0.0.1/internal.mp4' type='video/mp4'>")
    assert adapter.parse_stream_html(f'<script>document.write(strencode2("{ssrf_stream}"));</script>', item) is None


def test_p91_zero_webengine_and_pure_stdlib_discipline() -> None:
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "bs4" not in sys.modules
    assert "lxml" not in sys.modules
    assert p91.__name__ == "cozone.core.vhub_sites.p91"

    tree = ast.parse(ADAPTER_SOURCE.read_text(encoding="utf-8"), filename=str(ADAPTER_SOURCE))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    for mod in imported:
        low = mod.lower()
        assert "qtwebengine" not in low
        assert not low.startswith(("pyside6", "bs4", "lxml"))
