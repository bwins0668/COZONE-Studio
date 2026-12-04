"""100% offline unit tests for XHamsterAdapter against sanitized fixtures (zero network)."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys

import pytest

from cozone.core.vhub_models import VhubChallengeError, VhubVideoItem
from cozone.core.vhub_sites.xhamster import CATEGORIES, XHamsterAdapter, create_adapter

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "xhamster_list.html"
DETAIL_FIXTURE = FIXTURES / "xhamster_detail.html"

EXPECTED_HLS_URL = (
    "https://video-nss-a.xhcdn.com/j2ifzYUD1Bxk5FzTGd-eRw==,1796144400/media=hls4/"
    "multi=256x144:144p:,426x240:240p:,854x480:480p:,1280x720:720p:,1920x1080:1080p:/"
    "024/320/852/_TPL_.av1.mp4.m3u8"
)
EXPECTED_MP4_FALLBACK_URL = (
    "https://video5.xhcdn.com/key=gfF8I24qI6-AsG3H8tTzfw,end=1796144400,limit=3/"
    "data=0.0.0.0-dvp/referer=force,.xhcdn.com,.xhamster.com/speed=0/024/320/852/480p.h264.mp4"
)


def test_xhamster_adapter_metadata_and_lite_compatibility() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, XHamsterAdapter)
    assert adapter.key == "xhamster"
    assert adapter.title == "xHamster"
    assert adapter.mirrors == ("https://xhamster.com",)
    assert adapter.active_base == "https://xhamster.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_xhamster_categories_and_url_builders() -> None:
    adapter = XHamsterAdapter()
    cats = adapter.categories()
    assert tuple(cats) == CATEGORIES
    assert [(c.key, c.path_or_tid) for c in cats] == [
        ("trending", "/"),
        ("newest", "/newest"),
        ("best", "/best/weekly"),
        ("4k", "/4k"),
        ("japanese", "/categories/japanese"),
    ]

    assert adapter.build_list_url() == "https://xhamster.com/"
    assert adapter.build_list_url("trending", page=1) == "https://xhamster.com/"
    assert adapter.build_list_url("trending", page=2) == "https://xhamster.com/2"
    assert adapter.build_list_url("newest", page=1) == "https://xhamster.com/newest"
    assert adapter.build_list_url("newest", page=3) == "https://xhamster.com/newest/3"
    assert adapter.build_list_url("best", page=2) == "https://xhamster.com/best/weekly/2"
    assert adapter.build_list_url("4k", page=2) == "https://xhamster.com/4k/2"
    assert adapter.build_list_url("japanese", page=2) == "https://xhamster.com/categories/japanese/2"
    assert adapter.build_list_url("unknown-cat", page=2) == "https://xhamster.com/2"
    assert adapter.build_list_url("/hd?quality=1080p", page=2) == "https://xhamster.com/hd/2?quality=1080p"

    assert adapter.build_search_url("japanese") == "https://xhamster.com/search/japanese"
    assert adapter.build_search_url("asian 4k", page=1) == "https://xhamster.com/search/asian%204k"
    assert adapter.build_search_url("asian 4k", page=3) == "https://xhamster.com/search/asian%204k?page=3"
    assert adapter.build_search_url("   ", page=2) == "https://xhamster.com/2"


def test_xhamster_parse_catalog_html_fixture() -> None:
    assert LIST_FIXTURE.is_file()
    adapter = XHamsterAdapter()
    page = adapter.parse_catalog_html(LIST_FIXTURE.read_text(encoding="utf-8"), page=1)

    assert page.site_key == "xhamster"
    assert page.page == 1
    assert page.has_next is True
    assert len(page.categories) == 5
    assert len(page.items) == 50

    first = page.items[0]
    assert first.site_key == "xhamster"
    assert first.video_id == "24320852"
    assert first.title == "Stepmom Is Too Sexy - S20:E5"
    assert first.url == "https://xhamster.com/videos/stepmom-is-too-sexy-s20-e5-xh2d3s3"
    assert first.cover_url.startswith("https://ic-vt-nss.xhcdn.com/")
    assert "s(w:1280,h:720)" in first.cover_url
    assert first.duration == "21:53"
    assert first.preview_url.endswith(".mp4")
    assert "Chrome/" in first.cover_headers_dict()["User-Agent"]

    second = page.items[1]
    assert second.duration == "05:07"
    assert second.url == (
        "https://xhamster.com/videos/"
        "dick-flash-in-park-uncensored-a-stranger-caught-me-jerking-off-and-helped-me-cum-xhytyGL"
    )

    uhd_items = [it for it in page.items if it.badge == "4K"]
    assert len(uhd_items) == 11
    uhd_by_id = {it.video_id: it for it in uhd_items}
    assert "30811271" in uhd_by_id
    assert uhd_by_id["30811271"].duration == "15:13"

    # Every parsed card has valid metadata and unique URLs
    assert len({it.url for it in page.items}) == len(page.items)
    for it in page.items:
        assert it.title
        assert it.url.startswith("https://xhamster.com/videos/")
        assert it.cover_url.startswith("https://")
        assert it.duration


def test_xhamster_parse_catalog_dom_fallback_and_badges() -> None:
    assert LIST_FIXTURE.is_file()
    raw_html = LIST_FIXTURE.read_text(encoding="utf-8")
    # Remove window.initials script to force DOM fallback path
    dom_only_html = re.sub(
        r"""<script\s+id=["']initials-script["'][^>]*>.*?</script>""",
        "",
        raw_html,
        count=1,
        flags=re.DOTALL | re.IGNORECASE,
    )
    assert "window.initials" not in dom_only_html

    adapter = XHamsterAdapter()
    page = adapter.parse_catalog_html(dom_only_html, page=1)
    assert len(page.items) == 10
    assert page.has_next is True
    assert page.items[0].title == "Stepmom Is Too Sexy - S20:E5"
    assert page.items[0].duration == "21:53"
    assert page.items[0].cover_url.startswith("https://ic-vt-nss.xhcdn.com/")

    # Synthetic searchResult JSON with explicit last-page pagination + HD/VR/4K badges + blocked URLs
    thumbs = [
        {
            "id": 100 + idx,
            "duration": 3665 if idx == 0 else 185,
            "title": f"Sample Video {idx}",
            "videoType": "video",
            "pageURL": f"https://xhamster.com/videos/sample-video-{idx}-xh{idx:04d}",
            "imageURL": f"https://ic-vt-nss.xhcdn.com/a/demo/1280x720.{idx}.webp",
            "isUHD": idx == 0,
            "isHD": idx == 1,
            "isVR": idx == 2,
        }
        for idx in range(12)
    ]
    thumbs.append(
        {
            "id": 999,
            "duration": 60,
            "title": "Blocked Ad",
            "videoType": "video",
            "pageURL": "https://exoclick.com/videos/ad-xh999",
            "imageURL": "https://ic-vt-nss.xhcdn.com/a/demo/ad.webp",
        }
    )
    thumbs.append(
        {
            "id": 998,
            "duration": 60,
            "title": "Private SSRF",
            "videoType": "video",
            "pageURL": "http://127.0.0.1/videos/local-xh998",
            "imageURL": "https://ic-vt-nss.xhcdn.com/a/demo/local.webp",
        }
    )
    synth_initials = {
        "searchResult": {
            "videoThumbProps": thumbs,
            "paginationProps": {"currentPageNumber": 3, "lastPageNumber": 3},
        }
    }
    synth_html = f"<html><body><script>window.initials={json.dumps(synth_initials)};</script></body></html>"
    synth_page = adapter.parse_catalog_html(synth_html, page=3)
    assert len(synth_page.items) == 12
    assert synth_page.has_next is False
    assert synth_page.items[0].duration == "1:01:05"
    assert synth_page.items[0].badge == "4K"
    assert synth_page.items[1].badge == "HD"
    assert synth_page.items[2].badge == "VR"


def test_xhamster_parse_stream_html_fixture() -> None:
    assert DETAIL_FIXTURE.is_file()
    adapter = XHamsterAdapter()
    item = VhubVideoItem(
        site_key="xhamster",
        video_id="24320852",
        title="Stepmom Is Too Sexy - S20:E5",
        url="https://xhamster.com/videos/stepmom-is-too-sexy-s20-e5-xh2d3s3",
        cover_url="https://ic-vt-nss.xhcdn.com/a/demo/2560x1440.214.webp",
    )

    res = adapter.parse_stream_html(DETAIL_FIXTURE.read_text(encoding="utf-8"), item)
    assert res is not None
    assert res.url == EXPECTED_HLS_URL
    assert res.is_hls is True
    assert res.title == "Stepmom Is Too Sexy - S20:E5"
    assert res.headers["Referer"] == item.url
    assert res.headers["Origin"] == "https://xhamster.com"
    assert "Chrome/" in res.headers["User-Agent"]

    # Primary HLS + fallback 480p H.264 MP4 only — zero hover-preview trailer pollution
    assert len(res.candidates) == 2
    assert res.candidates[0].url == EXPECTED_HLS_URL
    assert res.candidates[0].is_hls is True
    assert res.candidates[0].quality == "1080P"
    assert res.candidates[1].url == EXPECTED_MP4_FALLBACK_URL
    assert res.candidates[1].is_hls is False
    assert res.candidates[1].quality == "480P"
    assert all("thumb-v" not in c.url for c in res.candidates)

    assert res.preview_url.startswith("https://thumb-v2.xhcdn.com/")
    assert len(res.subtitles) == 25
    assert res.subtitles[0].lang == "en"
    assert res.subtitles[0].label == "English (original)"
    assert ".vtt" in res.subtitles[0].url


def test_xhamster_parse_stream_plaintext_initials_sources() -> None:
    adapter = XHamsterAdapter()
    item = VhubVideoItem(
        site_key="xhamster",
        video_id="12345",
        title="",
        url="https://xhamster.com/videos/demo-video-xh12345",
        cover_url="",
    )
    initials = {
        "videoModel": {
            "title": "SSIS-123 Demo Title",
            "trailerURL": "https://thumb-v1.xhcdn.com/a/tok/001/526x298.t.mp4",
        },
        "xplayerSettings": {
            "sources": {
                "hls": {
                    "av1": {"url": "https://video-nss-a.xhcdn.com/hls/demo/master.av1.m3u8"},
                    "h264": {"url": "https://video-nss-a.xhcdn.com/hls/demo/master.h264.m3u8"},
                },
                "standard": {
                    "h264": [
                        {"url": "https://video5.xhcdn.com/mp4/demo/480p.h264.mp4", "quality": "480p"},
                        {"url": "https://video5.xhcdn.com/mp4/demo/1080p.h264.mp4", "quality": "1080p"},
                        {"url": "https://video5.xhcdn.com/mp4/demo/720p.h264.mp4", "quality": "720p"},
                        {"url": "https://exoclick.com/ad/1080p.mp4", "quality": "1080p"},
                        {"url": "http://192.168.1.10/private/1080p.mp4", "quality": "1080p"},
                    ]
                },
            }
        },
    }
    html = f"<html><body><script>window.initials={json.dumps(initials)};</script></body></html>"
    res = adapter.parse_stream_html(html, item)
    assert res is not None
    assert res.url == "https://video-nss-a.xhcdn.com/hls/demo/master.h264.m3u8"
    assert res.is_hls is True
    assert res.title == "SSIS-123 Demo Title"
    assert res.code == "SSIS-123"
    assert res.preview_url == "https://thumb-v1.xhcdn.com/a/tok/001/526x298.t.mp4"
    assert [c.url for c in res.candidates] == [
        "https://video-nss-a.xhcdn.com/hls/demo/master.h264.m3u8",
        "https://video-nss-a.xhcdn.com/hls/demo/master.av1.m3u8",
        "https://video5.xhcdn.com/mp4/demo/1080p.h264.mp4",
        "https://video5.xhcdn.com/mp4/demo/720p.h264.mp4",
        "https://video5.xhcdn.com/mp4/demo/480p.h264.mp4",
    ]


def test_xhamster_parse_stream_mp4_only_and_empty() -> None:
    adapter = XHamsterAdapter()
    item = VhubVideoItem(
        site_key="xhamster",
        video_id="777",
        title="Fallback MP4 Only",
        url="https://xhamster.com/videos/fallback-mp4-xh777",
        cover_url="",
    )
    mp4_html = (
        "<html><body><noscript>"
        '<video src="https://video5.xhcdn.com/000/777/720p.h264.mp4"></video>'
        "</noscript></body></html>"
    )
    res = adapter.parse_stream_html(mp4_html, item)
    assert res is not None
    assert res.url == "https://video5.xhcdn.com/000/777/720p.h264.mp4"
    assert res.is_hls is False
    assert res.candidates[0].quality == "720P"

    # Trailer-only or blank HTML yields None
    trailer_only = '<html><body><video src="https://thumb-v2.xhcdn.com/a/abc/526x298.t.mp4"></video></body></html>'
    assert adapter.parse_stream_html(trailer_only, item) is None
    assert adapter.parse_stream_html("", item) is None


def test_xhamster_detects_challenges() -> None:
    adapter = XHamsterAdapter()
    item = VhubVideoItem(
        site_key="xhamster",
        video_id="24320852",
        title="Demo",
        url="https://xhamster.com/videos/demo-xh2d3s3",
        cover_url="",
    )
    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError) as exc_cat:
        adapter.parse_catalog_html(cf_html, page=1)
    assert exc_cat.value.kind == "cloudflare"

    with pytest.raises(VhubChallengeError) as exc_stream:
        adapter.parse_stream_html(cf_html, item)
    assert exc_stream.value.kind == "cloudflare"
    assert exc_stream.value.url == item.url

    age_html = "<html><head><title>Notice</title></head><body>Are you 18 years or older?</body></html>"
    with pytest.raises(VhubChallengeError) as exc_age:
        adapter.parse_stream_html(age_html, item)
    assert exc_age.value.kind == "age_gate"


def test_xhamster_fetch_catalog_and_resolve_stream_mock_session() -> None:
    list_bytes = LIST_FIXTURE.read_bytes()
    detail_bytes = DETAIL_FIXTURE.read_bytes()

    class _Resp:
        def __init__(self, body: bytes, final_url: str) -> None:
            self.status_code = 200
            self.url = final_url
            self.encoding = "utf-8"
            self._body = body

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
            if "/videos/" in url:
                return _Resp(detail_bytes, url)
            return _Resp(list_bytes, url)

    sess = _Sess()
    adapter = create_adapter()

    catalog = adapter.fetch_catalog(category="4k", page=2, session=sess, cookies={"lang": "en"})
    assert len(catalog.items) == 50
    assert sess.calls[0][0] == "https://xhamster.com/4k/2"
    assert "lang=en" in sess.calls[0][1].get("Cookie", "")

    resolved = adapter.resolve_stream_static(catalog.items[0], session=sess, cookies={"lang": "en"})
    assert resolved is not None
    assert resolved.url == EXPECTED_HLS_URL
    assert resolved.is_hls is True
    assert resolved.headers["Referer"] == catalog.items[0].url
    assert resolved.headers["Origin"] == "https://xhamster.com"
    assert sess.calls[1][0] == catalog.items[0].url
