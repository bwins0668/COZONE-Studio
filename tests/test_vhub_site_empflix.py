"""Offline unit tests for EmpFlixAdapter against sanitized fixtures (zero network)."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

from cozone.core.vhub_models import DEFAULT_DESKTOP_UA, VhubChallengeError
from cozone.core.vhub_sites.empflix import (
    EMPFLIX_CATEGORIES,
    EmpFlixAdapter,
    create_adapter,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
LIST_FIXTURE = FIXTURES / "empflix_list.html"
DETAIL_FIXTURE = FIXTURES / "empflix_detail.html"

DETAIL_URL = "https://www.empflix.com/asian-porn/empflix-studio-feature-1/video3825501"


def test_empflix_adapter_metadata_and_url_builders() -> None:
    adapter = create_adapter()
    assert isinstance(adapter, EmpFlixAdapter)
    assert adapter.key == "empflix"
    assert adapter.title == "EmpFlix"
    assert adapter.mirrors == ("https://www.empflix.com",)
    assert adapter.active_base == "https://www.empflix.com"
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules

    cats = adapter.categories()
    assert [c.key for c in cats] == ["latest", "popular", "top-rated", "asian", "amateur"]
    assert len(cats) == len(EMPFLIX_CATEGORIES)

    assert adapter.build_list_url() == "https://www.empflix.com/new"
    assert adapter.build_list_url("latest", page=2) == "https://www.empflix.com/new/2"
    assert adapter.build_list_url("popular", page=1) == "https://www.empflix.com/featured"
    assert adapter.build_list_url("top-rated", page=3) == "https://www.empflix.com/toprated/3"
    assert adapter.build_list_url("asian", page=2) == "https://www.empflix.com/asian-porn/2"
    assert adapter.build_list_url("amateur", page=1) == "https://www.empflix.com/amateur-porn"

    assert adapter.build_search_url("japanese hd") == "https://www.empflix.com/search?what=japanese+hd"
    assert adapter.build_search_url("japanese hd", page=2) == "https://www.empflix.com/search?what=japanese+hd&page=2"
    assert adapter.build_search_url("  ", page=2) == "https://www.empflix.com/new/2"


def test_empflix_parse_catalog_and_stream_fixtures() -> None:
    assert LIST_FIXTURE.is_file() and DETAIL_FIXTURE.is_file()
    assert LIST_FIXTURE.stat().st_size <= 512 * 1024
    assert DETAIL_FIXTURE.stat().st_size <= 512 * 1024

    adapter = create_adapter()
    page = adapter.parse_catalog_html(
        LIST_FIXTURE.read_text(encoding="utf-8"),
        base_url="https://www.empflix.com/new",
        page=1,
    )
    assert page.site_key == "empflix"
    assert len(page.items) == 20
    assert page.has_next is True

    first = page.items[0]
    assert first.video_id == "3825501"
    assert first.code == "JUR-101"
    assert first.url == DETAIL_URL
    assert first.cover_url.startswith("https://cdnl.empflix.com/thumb/")
    assert first.preview_url.startswith("https://cdnl.empflix.com/227/38/25/3825501/trailer.mp4")
    assert first.badge == "1080p"
    assert first.duration == "9:11"
    assert first.cover_headers_dict()["User-Agent"] == DEFAULT_DESKTOP_UA
    assert first.cover_headers_dict()["Referer"] == "https://www.empflix.com/"

    stream = adapter.parse_stream_html(DETAIL_FIXTURE.read_text(encoding="utf-8"), first)
    assert stream is not None
    assert stream.is_hls is False
    assert [c.quality for c in stream.candidates] == ["1080P", "720P", "480P", "360P"]
    assert "-1080p.mp4" in stream.url
    assert stream.headers["Referer"] == DETAIL_URL
    assert stream.headers["Origin"] == "https://www.empflix.com"


def test_empflix_filtering_ssrf_ads_compliance_and_challenge() -> None:
    adapter = create_adapter()
    synthetic_html = """
    <html><body>
      <div data-vid="5001">
        <a class="video-thumb" href="/asian-porn/valid-4k/video5001">
          <img src="/assets/img/video_cover_placeholder.jpg"
               data-src="https://cdnl.empflix.com/thumb/5001.jpg" alt="START-150 Valid 4K" />
          <div class="video-duration">15:30</div>
          <div class="max-quality">4K</div>
        </a>
        <a class="video-title" href="/asian-porn/valid-4k/video5001">START-150 Valid 4K</a>
      </div>
      <div data-vid="5002">
        <a class="video-thumb" href="http://127.0.0.1/ssrf/video5002">
          <img data-src="https://cdnl.empflix.com/thumb/5002.jpg" />
        </a>
      </div>
      <div data-vid="5003">
        <a class="video-thumb" href="https://ads.exoclick.com/ad/video5003">
          <img data-src="https://cdnl.empflix.com/thumb/5003.jpg" />
        </a>
      </div>
      <div data-vid="5004">
        <a class="video-thumb" href="/new/bad/video5004">
          <img data-src="https://cdnl.empflix.com/thumb/5004.jpg" />
        </a>
        <a class="video-title" href="/new/bad/video5004">偷拍针孔违规测试</a>
      </div>
      <ul class="pagination">
        <li class="page-item pagination-next disabled"><span>Next</span></li>
      </ul>
    </body></html>
    """
    page = adapter.parse_catalog_html(synthetic_html, base_url="https://www.empflix.com/new/3", page=3)
    assert page.has_next is False
    assert [it.video_id for it in page.items] == ["5001"]
    assert page.items[0].badge == "4K"
    assert page.items[0].code == "START-150"

    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    with pytest.raises(VhubChallengeError):
        adapter.parse_stream_html(cf_html, page.items[0])
