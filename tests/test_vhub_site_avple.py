"""Offline unit tests for AvpleAdapter against real sanitized fixtures (zero network)."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys

import pytest

from cozone.core.vhub_models import DEFAULT_DESKTOP_UA, VhubChallengeError, VhubVideoItem
from cozone.core.vhub_sites.avple import (
    CARDS_JS,
    CATEGORIES,
    AvpleAdapter,
    create_adapter,
    extract_detail_metadata,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "avple_list.html"
DETAIL_FIXTURE = FIXTURES / "avple_detail.html"
MANIFEST_FIXTURE = FIXTURES / "probe_manifest.json"


def _manifest_avple() -> dict:
    data = json.loads(MANIFEST_FIXTURE.read_text(encoding="utf-8"))
    for entry in data.get("candidates") or []:
        if entry.get("key") == "avple":
            return entry
    raise AssertionError("avple entry missing from probe_manifest.json")


def test_avple_adapter_metadata_factory_and_lite_import_safety() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, AvpleAdapter)
    assert adapter.key == "avple"
    assert adapter.title == "Avple.TV"
    assert adapter.mirrors == ("https://avple.tv",)
    assert adapter.active_base == "https://avple.tv"
    assert adapter.requires_webengine_catalog is True
    assert adapter.requires_webengine_stream is True
    # Module import must never drag QtWebEngine into sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_avple_adapter_categories_urls_and_manifest_alignment() -> None:
    adapter = create_adapter()
    manifest = _manifest_avple()

    assert adapter.key == manifest["key"]
    assert adapter.title == manifest["title"]
    assert list(adapter.mirrors) == manifest["mirrors"]
    assert adapter.requires_webengine_catalog is manifest["requires_webengine_catalog"]
    assert adapter.requires_webengine_stream is manifest["requires_webengine_stream"]

    cats = adapter.categories()
    assert len(cats) == len(CATEGORIES)
    assert cats[0].key == "home"
    assert cats[0].path_or_tid == "/"
    cat_keys = {c.key for c in cats}
    assert {"home", "latest", "trend", "madou", "hot", "taiwan", "domestic", "fc2ppv", "swag"}.issubset(cat_keys)

    # List & pagination URL builders
    assert adapter.build_list_url() == "https://avple.tv/"
    assert adapter.build_list_url("home", page=1) == "https://avple.tv/"
    assert adapter.build_list_url("home", page=2) == "https://avple.tv/tags/139/2/date"
    assert adapter.build_list_url("latest", page=1) == "https://avple.tv/tags/139/1/date"
    assert adapter.build_list_url("latest", page=3) == "https://avple.tv/tags/139/3/date"
    assert adapter.build_list_url("trend", page=2) == "https://avple.tv/trend/daily/2"
    assert adapter.build_list_url("madou", page=2) == "https://avple.tv/tags/121/2/date"
    # Probe-manifest backwards-compatible alias & raw route support
    assert adapter.build_list_url("chinese-sub", page=1) == "https://avple.tv/tags/121/1/default"
    assert adapter.build_list_url("chinese-sub", page=2) == "https://avple.tv/tags/121/2/default"
    assert adapter.build_list_url("/tags/135/1/date", page=4) == "https://avple.tv/tags/135/4/date"
    assert adapter.build_list_url("madou", page=2, base="https://alt.avple.example/") == (
        "https://alt.avple.example/tags/121/2/date"
    )

    # Search URL builder (matches probe_manifest search_url_template)
    assert adapter.build_search_url("麻豆", page=1) == "https://avple.tv/search?key=%E9%BA%BB%E8%B1%86&page=1"
    assert adapter.build_search_url("SHKD-396", page=2) == "https://avple.tv/search?key=SHKD-396&page=2"
    assert adapter.build_search_url("") == "https://avple.tv/"

    # Cover & stream headers (UA-only verified in probe_manifest.json)
    cov_hdrs = adapter.cover_headers("https://asserts.avple.tv/file/avple-asserts/1796129353692/preview/1.webp")
    assert cov_hdrs["User-Agent"] == manifest["cover_headers"]["User-Agent"]
    assert "Referer" not in cov_hdrs

    st_hdrs = adapter.stream_headers(
        "https://edge.cdnedge.live/hls/6b0ec04ec0f4347f65a0a77b/playlist.m3u8",
        referer_url="https://avple.tv/video/113752400357743",
    )
    assert st_hdrs == {"User-Agent": DEFAULT_DESKTOP_UA}
    assert st_hdrs == manifest["stream_headers"]


def test_avple_parse_catalog_html_real_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    manifest = _manifest_avple()
    adapter = create_adapter()
    html_text = LIST_FIXTURE.read_text(encoding="utf-8")

    page = adapter.parse_catalog_html(html_text, base_url="https://avple.tv/", page=1)
    assert page.site_key == "avple"
    assert page.page == 1
    assert page.has_next is True
    assert len(page.categories) == len(CATEGORIES)
    assert len(page.items) == manifest["catalog_item_count"] == 87

    # All video IDs must be unique and URLs valid public HTTPS URLs
    ids = [it.video_id for it in page.items]
    assert len(ids) == len(set(ids))
    assert all(it.site_key == "avple" for it in page.items)
    assert all(it.url.startswith("https://avple.tv/video/") for it in page.items)
    assert all(it.cover_url.startswith("https://") for it in page.items)
    assert all(it.title for it in page.items)
    assert all(it.badge and len(it.badge) <= 12 for it in page.items)
    assert all(it.cover_headers_dict().get("User-Agent") == DEFAULT_DESKTOP_UA for it in page.items)

    # First 3 cards match probe_manifest sample_items exactly
    for idx, expected in enumerate(manifest["sample_items"]):
        got = page.items[idx]
        assert got.title == expected["title"]
        assert got.url == expected["url"]
        assert got.cover_url == expected["cover_url"]
        assert got.duration == expected["duration"]

    # Check durations (including 3-digit minute durations like 180:12 / 240:58)
    durations = {it.duration for it in page.items if it.duration}
    assert len([it for it in page.items if it.duration]) == 71
    assert "34:57" in durations
    assert "180:12" in durations
    assert "240:58" in durations

    # Check canonical AV code extraction (and no bogus numeric placeholder "10")
    codes = {it.code for it in page.items if it.code}
    assert len(codes) >= 18
    assert {"SHKD-396", "WAAA-063", "TSDS-43136", "XWJ-0001", "FC2PPV-5017142"}.issubset(codes)
    assert "10" not in codes


def test_avple_parse_catalog_html_dom_only_next_data_only_and_pagination() -> None:
    adapter = create_adapter()
    html_text = LIST_FIXTURE.read_text(encoding="utf-8")

    # 1. DOM-only (without __NEXT_DATA__) still parses all 87 cards cleanly
    dom_only = re.sub(
        r"""<script\b[^>]*\bid=["']__NEXT_DATA__["'][^>]*>.*?</script>""",
        "",
        html_text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    page_dom = adapter.parse_catalog_html(dom_only, base_url="https://avple.tv/", page=1)
    assert len(page_dom.items) == 87
    assert page_dom.items[0].title == "海邊搭訕多情女大"
    assert page_dom.items[0].duration == "34:57"
    assert any(it.code == "SHKD-396" for it in page_dom.items)

    # 2. __NEXT_DATA__-only (before client hydration) still parses all 87 cards
    m_nd = re.search(
        r"""<script\b[^>]*\bid=["']__NEXT_DATA__["'][^>]*>.*?</script>""",
        html_text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    assert m_nd is not None
    nd_only = f"<html><body>{m_nd.group(0)}</body></html>"
    page_nd = adapter.parse_catalog_html(nd_only, base_url="https://avple.tv/", page=1)
    assert len(page_nd.items) == 87
    assert page_nd.items[0].video_id == "113752400357743"

    # 3. Tag/search page pagination driven by pageProps.totalPage
    tag_payload = {
        "props": {
            "pageProps": {
                "page": 2,
                "totalPage": 2,
                "data": [
                    {
                        "_id": "200001",
                        "title": "ABCD-123 Test Tag Item",
                        "img_preview": "https://asserts.avple.tv/file/avple-asserts/200001/preview/1.webp",
                        "timeLengh": "45:10",
                        "tags": ["麻豆傳媒", "國產AV"],
                        "code": "ABCD-123",
                    },
                    {
                        "_id": "200002",
                        "title": "Bad Ad Cover Item",
                        "img_preview": "https://ads.exoclick.com/banner.jpg",
                        "timeLengh": "12:00",
                        "tags": ["HD"],
                    },
                ],
            }
        },
        "page": "/tags/[...slug]",
    }
    tag_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(tag_payload)}</script>'
    last_page = adapter.parse_catalog_html(tag_html, base_url="https://avple.tv/tags/121/2/date", page=2)
    assert len(last_page.items) == 1
    assert last_page.items[0].code == "ABCD-123"
    assert last_page.items[0].badge == "麻豆傳媒"
    assert last_page.has_next is False

    # First page with totalPage=2 has_next is True
    first_page = adapter.parse_catalog_html(tag_html, base_url="https://avple.tv/tags/121/1/date", page=1)
    assert first_page.has_next is True

    # Empty HTML returns empty page cleanly
    empty_page = adapter.parse_catalog_html("", page=1)
    assert empty_page.items == ()
    assert empty_page.has_next is False


def test_avple_catalog_js_and_parse_catalog_js() -> None:
    adapter = create_adapter()
    js = adapter.catalog_js()
    assert js == CARDS_JS
    assert "__NEXT_DATA__" in js
    assert "/video/" in js

    # Structured object payload returned by CARDS_JS
    obj_payload = json.dumps(
        {
            "items": [
                {
                    "id": "113752400357743",
                    "url": "/video/113752400357743",
                    "cover": "https://asserts.avple.tv/file/avple-asserts/1796129353692/preview/1.webp",
                    "title": "SHKD-396 Sample Title",
                    "duration": "117:31",
                    "tags": ["4K", "國產AV"],
                    "code": "SHKD-396",
                },
                # Duplicate ID must be skipped
                {
                    "id": "113752400357743",
                    "url": "/video/113752400357743",
                    "cover": "https://asserts.avple.tv/file/avple-asserts/1796129353692/preview/1.webp",
                    "title": "Duplicate",
                },
                # Forbidden / ad / data URLs must be rejected
                {
                    "id": "999001",
                    "url": "https://instagram.com/video/999001",
                    "cover": "https://asserts.avple.tv/file/avple-asserts/1/preview/1.webp",
                    "title": "Forbidden Host",
                },
                {
                    "id": "999002",
                    "url": "/video/999002",
                    "cover": "data:image/png;base64,AAAA",
                    "title": "Data URI Cover",
                },
            ],
            "page": 2,
            "total_page": 5,
            "has_next": True,
        }
    )
    page = adapter.parse_catalog_js(obj_payload, base_url="https://avple.tv/tags/121/2/date", page=2)
    assert page is not None
    assert page.page == 2
    assert page.has_next is True
    assert len(page.items) == 1
    assert page.items[0].url == "https://avple.tv/video/113752400357743"
    assert page.items[0].code == "SHKD-396"
    assert page.items[0].badge == "4K"
    assert page.items[0].duration == "117:31"

    # Plain JSON array payload also supported
    arr_payload = json.dumps(
        [
            {
                "url": "https://avple.tv/video/141546675158504",
                "cover": "https://asserts.avple.tv/file/avple-asserts/1796129286962/preview/1.webp",
                "title": "情如煙花綻放",
                "duration": "43:23",
                "badge": "HD",
            }
        ]
    )
    arr_page = adapter.parse_catalog_js(arr_payload, page=1)
    assert arr_page is not None
    assert len(arr_page.items) == 1
    assert arr_page.items[0].video_id == "141546675158504"
    assert arr_page.items[0].badge == "HD"

    # Empty / malformed payloads return None cleanly
    assert adapter.parse_catalog_js("[]") is None
    assert adapter.parse_catalog_js('{"items": []}') is None
    assert adapter.parse_catalog_js("{bad json") is None
    assert adapter.parse_catalog_js(None) is None


def test_avple_detail_metadata_and_parse_stream_html_real_fixture() -> None:
    assert DETAIL_FIXTURE.is_file()
    adapter = create_adapter()
    detail_html = DETAIL_FIXTURE.read_text(encoding="utf-8")

    # Structured __NEXT_DATA__ detail metadata extraction
    meta = extract_detail_metadata(detail_html)
    assert meta["video_id"] == "113752400357743"
    assert meta["title"] == "海邊搭訕多情女大"
    assert meta["duration"] == "34:57"
    assert meta["cover_url"] == "https://asserts.avple.tv/file/avple-asserts/1796129353692/0/1.webp"
    assert meta["play"] == "hls/6b0ec04ec0f4347f65a0a77b/playlist.m3u8"
    assert meta["play_source_type"] == 12
    assert "國產AV" in meta["tags"]

    # parse_stream_html MUST return None on avple_detail.html because `instance.play`
    # is a bare relative CDN path (requires Tier-2 WebEngine sniffing for *.cdnedge.live),
    # and MUST NOT fabricate https://avple.tv/video/hls/.../playlist.m3u8!
    item = VhubVideoItem(
        site_key="avple",
        video_id="113752400357743",
        title="海邊搭訕多情女大",
        url="https://avple.tv/video/113752400357743",
        cover_url="https://asserts.avple.tv/file/avple-asserts/1796129353692/preview/1.webp",
    )
    assert adapter.parse_stream_html(detail_html, item) is None


def test_avple_parse_stream_html_absolute_urls_and_security_guards() -> None:
    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="avple",
        video_id="113752400357743",
        title="SHKD-396 Demo",
        url="https://avple.tv/video/113752400357743",
        cover_url="",
        code="SHKD-396",
    )

    # 1. Absolute HLS URL inside __NEXT_DATA__ instance.play is extracted statically
    next_abs = {
        "props": {
            "pageProps": {
                "instance": {
                    "_id": "113752400357743",
                    "title": "SHKD-396 Demo",
                    "play": "https://s1.cdnedge.live/hls/6b0ec04ec0f4347f65a0a77b/playlist.m3u8",
                    "play_source_type": 12,
                }
            }
        }
    }
    html_abs = f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_abs)}</script></body></html>'
    res = adapter.parse_stream_html(html_abs, item)
    assert res is not None
    assert res.url == "https://s1.cdnedge.live/hls/6b0ec04ec0f4347f65a0a77b/playlist.m3u8"
    assert res.is_hls is True
    assert res.headers == {"User-Agent": DEFAULT_DESKTOP_UA}
    assert res.code == "SHKD-396"
    assert len(res.candidates) == 1

    # 2. Inline script / <source> absolute cdnedge.live URL is extracted while relative __NEXT_DATA__ play is ignored
    next_rel = {
        "props": {
            "pageProps": {
                "instance": {
                    "_id": "113752400357743",
                    "title": "SHKD-396 Demo",
                    "play": "hls/6b0ec04ec0f4347f65a0a77b/playlist.m3u8",
                }
            }
        }
    }
    html_inline = (
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_rel)}</script>'
        '<script>var hlsUrl = "https://s2.cdnedge.live/hls/6b0ec04ec0f4347f65a0a77b/playlist.m3u8";</script>'
        '<video><source src="https://ads.exoclick.com/ad.mp4"></video>'
    )
    res2 = adapter.parse_stream_html(html_inline, item)
    assert res2 is not None
    assert res2.url == "https://s2.cdnedge.live/hls/6b0ec04ec0f4347f65a0a77b/playlist.m3u8"
    assert all("avple.tv/video/hls/" not in c.url for c in res2.candidates)
    assert all("exoclick" not in c.url for c in res2.candidates)

    # 3. Ad, forbidden, SSRF, and preview-only URLs are rejected
    next_bad = {
        "props": {
            "pageProps": {
                "instance": {
                    "_id": "113752400357743",
                    "play": "https://127.0.0.1/internal/playlist.m3u8",
                }
            }
        }
    }
    html_bad = (
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_bad)}</script>'
        '<video src="https://cdn.example.org/clips/preview.mp4"></video>'
        '<script>var u = "https://instagram.com/reel/secret.m3u8";</script>'
    )
    assert adapter.parse_stream_html(html_bad, item) is None

    # 4. Cloudflare & age-gate challenge detection
    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as cf_exc:
        adapter.parse_stream_html(cf_html, item)
    assert cf_exc.value.kind == "cloudflare"
    assert cf_exc.value.url == item.url

    age_html = "<html><head><title>Warning</title></head><body><div>年满18岁方可访问</div></body></html>"
    with pytest.raises(VhubChallengeError) as age_exc:
        adapter.parse_stream_html(age_html, item)
    assert age_exc.value.kind == "age_gate"


def test_avple_resolve_stream_static_mock_session_and_direct_url() -> None:
    adapter = create_adapter()
    detail_bytes = DETAIL_FIXTURE.read_bytes()

    class _Resp:
        def __init__(self, body: bytes, status: int = 200) -> None:
            self._body = body
            self.status_code = status
            self.url = "https://avple.tv/video/113752400357743"
            self.encoding = "utf-8"

        def iter_content(self, chunk_size: int = 65536):
            yield self._body

        def close(self) -> None:
            pass

    class _Sess:
        def __init__(self, resp: _Resp) -> None:
            self._resp = resp
            self.seen_headers: dict[str, str] = {}

        def get(self, url: str, *, headers=None, **kwargs):
            self.seen_headers = dict(headers or {})
            return self._resp

    # 1. With real detail fixture HTML, static fetch yields None -> clean Tier-2 fallback
    sess = _Sess(_Resp(detail_bytes, status=200))
    item = VhubVideoItem(
        site_key="avple",
        video_id="113752400357743",
        title="海邊搭訕多情女大",
        url="https://avple.tv/video/113752400357743",
        cover_url="",
    )
    assert adapter.resolve_stream_static(item, session=sess, cookies={"cf_clearance": "demo_tok"}) is None
    assert "cf_clearance=demo_tok" in sess.seen_headers.get("Cookie", "")

    # 2. HTTP 403 Cloudflare response raises VhubChallengeError
    cf_sess = _Sess(_Resp(b"<title>Just a moment...</title>cf-browser-verification", status=403))
    with pytest.raises(VhubChallengeError) as exc_info:
        adapter.resolve_stream_static(item, session=cf_sess)
    assert exc_info.value.kind == "cloudflare"

    # 3. Direct play URL resolves statically with UA-only stream headers
    direct_item = VhubVideoItem(
        site_key="avple",
        video_id="113752400357743",
        title="海邊搭訕多情女大",
        url="https://avple.tv/video/113752400357743",
        cover_url="",
        direct_play_url="https://edge.cdnedge.live/hls/6b0ec04ec0f4347f65a0a77b/playlist.m3u8",
    )
    res = adapter.resolve_stream_static(direct_item)
    assert res is not None
    assert res.url == "https://edge.cdnedge.live/hls/6b0ec04ec0f4347f65a0a77b/playlist.m3u8"
    assert res.is_hls is True
    assert res.headers == {"User-Agent": DEFAULT_DESKTOP_UA}
