"""Offline unit tests for TxxxAdapter against sanitized fixtures (zero network)."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

from cozone.core.vhub_models import VhubChallengeError, VhubVideoItem
from cozone.core.vhub_sites.txxx import (
    TXXX_CATEGORIES,
    TxxxAdapter,
    create_adapter,
    parse_videofile_json,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "txxx_list.json"
VIDEOFILE_FIXTURE = FIXTURES / "txxx_videofile.json"


def test_txxx_adapter_metadata_and_url_builders() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, TxxxAdapter)
    assert adapter.key == "txxx"
    assert adapter.title == "TXXX"
    assert adapter.mirrors == ("https://txxx.com",)
    assert adapter.active_base == "https://txxx.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules

    cats = adapter.categories()
    assert [c.key for c in cats] == ["latest", "top-rated", "most-popular", "hd", "japanese", "longest"]
    assert len(cats) == len(TXXX_CATEGORIES)

    assert adapter.build_list_url() == "https://txxx.com/api/json/videos2/86400/str/latest-updates/24/..1.json"
    assert (
        adapter.build_list_url("japanese", page=2)
        == "https://txxx.com/api/json/videos2/86400/str/latest-updates/24/categories.japanese.2.all.json"
    )
    assert (
        adapter.build_search_url("4k studio", page=3)
        == "https://txxx.com/api/json/videos2/259200/str/relevance/24/search..3.json?s=4k+studio"
    )


def test_txxx_parse_catalog_and_4k_stream_fixtures() -> None:
    assert LIST_FIXTURE.is_file() and VIDEOFILE_FIXTURE.is_file()
    assert LIST_FIXTURE.stat().st_size <= 512 * 1024
    assert VIDEOFILE_FIXTURE.stat().st_size <= 512 * 1024

    adapter = create_adapter()
    page = adapter.parse_catalog_json(LIST_FIXTURE.read_text(encoding="utf-8"), page=1)
    assert page.site_key == "txxx"
    assert len(page.items) == 16
    assert page.has_next is True

    first = page.items[0]
    assert first.video_id == "18500001"
    assert first.code == "MIDA-501"
    assert first.badge == "4K"
    assert first.url == "https://txxx.com/videos/18500001/cinema-production-episode-1/"
    assert first.cover_url.startswith("https://tn.txxx.com/")
    assert first.cover_headers_dict()["Referer"] == "https://txxx.com/"

    res = parse_videofile_json(
        VIDEOFILE_FIXTURE.read_text(encoding="utf-8"),
        first,
        headers=adapter.stream_headers("", referer_url=first.url),
    )
    assert res is not None
    assert res.is_hls is False
    assert [c.quality for c in res.candidates] == ["4K", "720P", "480P"]
    assert res.url.startswith("https://txxx.com/get_file/25/")
    assert "18500001_4k.mp4" in res.url
    assert res.headers["Referer"] == first.url
    assert res.headers["Origin"] == "https://txxx.com"

    cf_item = VhubVideoItem(
        site_key="txxx",
        video_id="18500001",
        title="MIDA-501",
        url=first.url,
        cover_url=first.cover_url,
    )
    with pytest.raises(VhubChallengeError):
        adapter.parse_stream_html(
            "<html><head><title>Just a moment...</title></head><body>cf-turnstile</body></html>",
            cf_item,
        )
