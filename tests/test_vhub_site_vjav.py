"""Offline unit tests for VJavAdapter against sanitized fixtures (zero network)."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from cozone.core.vhub_models import DEFAULT_DESKTOP_UA, VhubChallengeError, VhubVideoItem
from cozone.core.vhub_sites.vjav import (
    VJAV_CATEGORIES,
    VJavAdapter,
    create_adapter,
    decode_tubecorporate_url,
    parse_videofile_json,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "vjav_list.json"
VIDEOFILE_FIXTURE = FIXTURES / "vjav_videofile.json"


def test_vjav_adapter_metadata_and_lite_compatibility() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, VJavAdapter)
    assert adapter.key == "vjav"
    assert adapter.title == "VJAV"
    assert adapter.mirrors == ("https://vjav.com",)
    assert adapter.active_base == "https://vjav.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_vjav_categories_and_url_builders() -> None:
    adapter = create_adapter()
    cats = adapter.categories()
    assert [c.key for c in cats] == ["latest", "top-rated", "most-popular", "japanese", "hd", "longest"]
    assert len(cats) == len(VJAV_CATEGORIES)

    assert adapter.build_list_url() == "https://vjav.com/api/json/videos2/86400/str/latest-updates/24/..1.json"
    assert (
        adapter.build_list_url("top-rated", page=3)
        == "https://vjav.com/api/json/videos2/86400/str/top-rated/24/..3.json"
    )
    assert (
        adapter.build_list_url("japanese", page=2)
        == "https://vjav.com/api/json/videos2/86400/str/latest-updates/24/categories.japanese.2.all.json"
    )
    assert (
        adapter.build_list_url("hd", page=1)
        == "https://vjav.com/api/json/videos2/86400/str/latest-updates/24/categories.hd.1.all.json"
    )
    assert (
        adapter.build_search_url("SONE-201", page=2)
        == "https://vjav.com/api/json/videos2/259200/str/relevance/24/search..2.json?s=SONE-201"
    )
    assert (
        adapter.build_search_url("  ", page=2)
        == "https://vjav.com/api/json/videos2/86400/str/latest-updates/24/..2.json"
    )
    assert adapter.build_videofile_url("998801") == "https://vjav.com/api/videofile.php?video_id=998801&lifetime=8640000"


def test_vjav_parse_catalog_json_fixture_and_compliance_filtering() -> None:
    assert LIST_FIXTURE.is_file()
    assert LIST_FIXTURE.stat().st_size <= 512 * 1024

    adapter = create_adapter()
    page = adapter.parse_catalog_json(LIST_FIXTURE.read_text(encoding="utf-8"), page=1)
    assert page.site_key == "vjav"
    assert page.page == 1
    assert len(page.items) == 16
    assert page.has_next is True

    first = page.items[0]
    assert first.video_id == "998801"
    assert first.code == "SONE-201"
    assert first.badge == "1080P"
    assert first.duration == "46:20"
    assert first.url == "https://vjav.com/videos/998801/sone-201-studio-japanese-feature-1/"
    assert first.cover_url.startswith("https://tn.vjav.com/")
    assert first.cover_headers_dict()["Referer"] == "https://vjav.com/"
    assert first.cover_headers_dict()["User-Agent"] == DEFAULT_DESKTOP_UA

    # Private, SSRF, and non-compliant rows are strictly excluded
    mixed = {
        "total_count": 4,
        "videos": [
            {
                "video_id": "1001",
                "is_private": 0,
                "title": "FSDSS-800 Public Valid Clip",
                "dir": "fsdss-800",
                "duration": "3665",
                "is_vr": 1,
                "scr": "https://tn.vjav.com/1001.jpg",
            },
            {
                "video_id": "1002",
                "is_private": 1,
                "title": "Locked Private Clip",
                "dir": "locked",
                "scr": "https://tn.vjav.com/1002.jpg",
            },
            {
                "video_id": "1003",
                "is_private": 0,
                "title": "未成年违规词测试",
                "dir": "bad",
                "scr": "https://tn.vjav.com/1003.jpg",
            },
            {
                "video_id": "1004",
                "is_private": 0,
                "title": "SSRF Cover Clip",
                "dir": "ssrf",
                "scr": "http://127.0.0.1/1004.jpg",
            },
        ],
    }
    filtered = adapter.parse_catalog_json(json.dumps(mixed), page=1)
    assert filtered.has_next is False
    assert [it.video_id for it in filtered.items] == ["1001"]
    assert filtered.items[0].duration == "1:01:05"
    assert filtered.items[0].badge == "VR"
    assert filtered.items[0].code == "FSDSS-800"


def test_vjav_cyrillic_base64_stream_decoding_and_mock_session() -> None:
    assert VIDEOFILE_FIXTURE.is_file()
    raw_rows = json.loads(VIDEOFILE_FIXTURE.read_text(encoding="utf-8"))
    decoded_first = decode_tubecorporate_url(raw_rows[0]["video_url"])
    assert decoded_first.startswith("/get_file/3/")
    assert "998801_hq.mp4" in decoded_first

    adapter = create_adapter()
    item = VhubVideoItem(
        site_key="vjav",
        video_id="998801",
        title="SONE-201 Studio Japanese Feature 1",
        url="https://vjav.com/videos/998801/sone-201-studio-japanese-feature-1/",
        cover_url="https://tn.vjav.com/998801.jpg",
        code="SONE-201",
    )
    res = parse_videofile_json(raw_rows, item, headers=adapter.stream_headers("", referer_url=item.url))
    assert res is not None
    assert res.is_hls is False
    assert [c.quality for c in res.candidates] == ["1080P", "720P", "480P"]
    assert "998801_fhd.mp4" in res.url
    assert res.headers["Referer"] == item.url
    assert res.headers["Origin"] == "https://vjav.com"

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
            self.urls: list[str] = []

        def get(self, url: str, **_kw):
            self.urls.append(url)
            if "videofile.php" in url:
                return _Resp(VIDEOFILE_FIXTURE.read_bytes(), url)
            return _Resp(LIST_FIXTURE.read_bytes(), url)

    sess = _Sess()
    cat = adapter.fetch_catalog(category="japanese", page=1, session=sess)
    assert len(cat.items) == 16
    resolved = adapter.resolve_stream_static(cat.items[0], session=sess)
    assert resolved is not None
    assert resolved.candidates[0].quality == "1080P"
    assert any("videofile.php?video_id=998801" in u for u in sess.urls)

    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError):
        adapter.parse_catalog_html(cf_html, page=1)
