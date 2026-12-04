"""Offline unit tests for MacCmsVodAdapter (zero network, Lite-safe)."""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core import vhub_registry as vr
from cozone.core.vhub_models import VhubVideoItem
from cozone.core.vhub_sites.maccms import MacCmsVodAdapter

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"

_SAMPLE_DETAIL_JSON = {
    "code": 1,
    "msg": "数据列表",
    "page": 1,
    "pagecount": 5,
    "limit": "20",
    "total": 100,
    "class": [
        {"type_id": 1, "type_name": "热门精选"},
        {"type_id": 2, "type_name": "中文字幕"},
        {"type_id": 3, "type_name": "4K 超清"},
    ],
    "list": [
        {
            "vod_id": 1001,
            "vod_name": "SSIS-888 演示视频 <b>高清</b>",
            "type_id": 2,
            "type_name": "中文字幕",
            "vod_pic": "https://img.example.org/covers/1001.jpg",
            "vod_remarks": "HD中字",
            "vod_duration": "3725",
            "vod_play_from": "m3u8line$$$mp4line",
            "vod_play_url": (
                "正片$https://stream.example.org/hls/1001/index.m3u8"
                "#备用$https://stream2.example.org/hls/1001/index.m3u8"
                "$$$"
                "高清MP4$https://stream.example.org/mp4/1001.mp4"
            ),
        },
        {
            "vod_id": 1002,
            "vod_name": "无效分享页条目",
            "type_id": 1,
            "type_name": "热门精选",
            "vod_pic": "https://img.example.org/covers/1002.jpg",
            "vod_remarks": "外链",
            "vod_play_from": "web",
            "vod_play_url": "播放$https://share.example.org/watch/1002.html",
        },
        {
            "vod_id": 1003,
            "vod_name": "违规地址拦截测试",
            "type_id": 1,
            "type_name": "热门精选",
            "vod_pic": "https://img.example.org/covers/1003.jpg",
            "vod_play_from": "bad",
            "vod_play_url": "线路1$http://127.0.0.1/internal.m3u8#线路2$https://scontent.cdninstagram.com/a.mp4",
        },
    ],
}


def test_url_builders_preserve_query_params() -> None:
    adapter = MacCmsVodAdapter(
        key="vod_test",
        title="测试源",
        api_url="https://vod.example.org/api.php/provide/vod/?at=json",
    )
    assert adapter.requires_webengine_catalog is False
    assert adapter.requires_webengine_stream is False

    list_u = adapter.build_list_url(category="2", page=3)
    qs = parse_qs(urlsplit(list_u).query)
    assert qs["at"] == ["json"]
    assert qs["ac"] == ["detail"]
    assert qs["pg"] == ["3"]
    assert qs["t"] == ["2"]

    search_u = adapter.build_search_url("SSIS", page=2)
    qs_s = parse_qs(urlsplit(search_u).query)
    assert qs_s["wd"] == ["SSIS"]
    assert qs_s["pg"] == ["2"]


def test_parse_catalog_json_multi_route_and_direct_play() -> None:
    adapter = MacCmsVodAdapter(
        key="vod_test",
        title="测试片库",
        api_url="https://vod.example.org/api.php/provide/vod/",
    )
    page = adapter.parse_catalog_json(_SAMPLE_DETAIL_JSON, page=1)
    assert page.site_key == "vod_test"
    assert page.page == 1
    assert page.has_next is True

    # Dynamic categories parsed and cached on adapter
    cat_keys = [c.key for c in page.categories]
    assert cat_keys == ["all", "1", "2", "3"]
    assert [c.label for c in adapter.categories()] == ["全部最新", "热门精选", "中文字幕", "4K 超清"]

    # Unplayable HTML-link item and SSRF/Instagram item were both filtered out!
    assert len(page.items) == 1
    item = page.items[0]
    assert item.video_id == "1001"
    assert item.title == "SSIS-888 演示视频 高清"
    assert item.code == "SSIS-888"
    assert item.duration == "1:02:05"
    assert item.badge == "HD中字"
    assert item.direct_play_url == "https://stream.example.org/hls/1001/index.m3u8"
    assert len(item.extra_play_urls) == 2

    # Fast path: resolve_stream_static must NOT perform any HTTP request when direct_play_url is present
    class _ForbiddenSession:
        def get(self, *args, **kwargs):
            raise AssertionError("direct_play_url must resolve without network calls")

    stream = adapter.resolve_stream_static(item, session=_ForbiddenSession())
    assert stream is not None
    assert stream.url == "https://stream.example.org/hls/1001/index.m3u8"
    assert stream.is_hls is True
    assert len(stream.candidates) == 3
    assert stream.candidates[2].url == "https://stream.example.org/mp4/1001.mp4"
    assert stream.candidates[2].is_hls is False


class _MockResp:
    def __init__(self, payload: dict | str, status_code: int = 200, url: str = "") -> None:
        text = json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else payload
        self._bytes = text.encode("utf-8")
        self.status_code = status_code
        self.url = url
        self.encoding = "utf-8"

    def iter_content(self, chunk_size: int = 65536):
        yield self._bytes

    def close(self) -> None:
        pass


class _MockSession:
    def __init__(self, responder) -> None:
        self._responder = responder
        self.urls: list[str] = []

    def get(self, url: str, **kwargs):
        self.urls.append(url)
        return self._responder(url)

    def close(self) -> None:
        pass


def test_fetch_catalog_category_discovery_and_detail_fallback() -> None:
    detail_no_class = {
        "code": 1,
        "page": 1,
        "pagecount": 1,
        "list": [
            {
                "vod_id": 55,
                "vod_name": "无分类头测试片",
                "vod_pic": "/covers/55.jpg",
                "vod_play_from": "m3u8",
                "vod_play_url": "高清$https://cdn.example.org/55/playlist.m3u8",
            }
        ],
    }
    list_with_class = {
        "code": 1,
        "class": [{"type_id": 9, "type_name": "动画"}],
        "list": [],
    }

    def responder(url: str):
        if "ac=list" in url:
            return _MockResp(list_with_class, 200, url)
        return _MockResp(detail_no_class, 200, url)

    sess = _MockSession(responder)
    adapter = MacCmsVodAdapter(
        key="vod_cat",
        title="Cat Test",
        api_url="https://vod.example.org/api.php/provide/vod/",
    )
    page = adapter.fetch_catalog(page=1, session=sess)
    assert len(page.items) == 1
    assert page.items[0].cover_url == "https://vod.example.org/covers/55.jpg"
    assert [c.key for c in page.categories] == ["all", "9"]
    assert any("ac=list" in u for u in sess.urls)

    # Detail fallback when item has no direct_play_url yet
    bare_item = VhubVideoItem(
        site_key="vod_cat",
        video_id="55",
        title="无分类头测试片",
        url="https://vod.example.org/api.php/provide/vod/?ac=detail&ids=55",
        cover_url="",
        direct_play_url="",
    )
    stream = adapter.resolve_stream_static(bare_item, session=sess)
    assert stream is not None
    assert stream.url == "https://cdn.example.org/55/playlist.m3u8"


def test_maccms_rejects_forbidden_endpoint() -> None:
    with pytest.raises(ValueError):
        MacCmsVodAdapter(key="bad", title="Bad", api_url="http://127.0.0.1/api.php/provide/vod/")
    with pytest.raises(ValueError):
        MacCmsVodAdapter(key="bad2", title="Bad2", api_url="https://instagram.com/api.php/provide/vod/")


def test_real_fixture_maccms_shayu_list_and_detail() -> None:
    list_path = FIXTURES / "maccms_shayu_list.json"
    detail_path = FIXTURES / "maccms_shayu_detail.json"
    assert list_path.is_file() and detail_path.is_file()

    adapter = MacCmsVodAdapter(
        key="maccms_shayu",
        title="鲨鱼资源",
        api_url="https://shayuapi.com/api.php/provide/vod/",
    )

    # ac=list carries all 22 categories and 20 items
    list_page = adapter.parse_catalog_json(list_path.read_text(encoding="utf-8"), page=1)
    assert list_page.site_key == "maccms_shayu"
    assert len(list_page.items) == 20
    assert list_page.has_next is True
    assert len(list_page.categories) == 23  # "all" + 22 upstream categories
    assert list_page.categories[0].key == "all"

    # ac=detail carries 20 items with direct .m3u8 vod_play_url (zero extra detail fetch)
    detail_page = adapter.parse_catalog_json(detail_path.read_text(encoding="utf-8"), page=1)
    assert len(detail_page.items) == 20
    first = detail_page.items[0]
    assert first.direct_play_url.endswith(".m3u8")
    assert first.cover_url.startswith("https://")
    assert first.code == "SODS-076"

    class _NoNetSession:
        def get(self, *args, **kwargs):
            raise AssertionError("direct_play_url must not hit network")

    stream = adapter.resolve_stream_static(first, session=_NoNetSession())
    assert stream is not None
    assert stream.url == first.direct_play_url
    assert stream.is_hls is True
    assert stream.headers.get("User-Agent")


def test_real_fixture_maccms_kxgav_json_php_list_and_detail(tmp_path, monkeypatch) -> None:
    list_path = FIXTURES / "maccms_kxgav_list.json"
    detail_path = FIXTURES / "maccms_kxgav_detail.json"
    assert list_path.is_file() and detail_path.is_file()

    api_url = "https://www.kxgav.com/api/json.php"
    adapter = MacCmsVodAdapter(
        key="maccms_kxgav",
        title="开心果资源",
        api_url=api_url,
    )
    assert "ac=detail" in adapter.build_list_url(page=2)
    assert "pg=2" in adapter.build_list_url(page=2)
    assert "wd=STAR" in adapter.build_search_url("STAR", page=1)

    # Both list & detail fixtures on kxgav /api/json.php return direct bare .m3u8 URLs
    list_page = adapter.parse_catalog_json(list_path.read_text(encoding="utf-8"), page=1)
    detail_page = adapter.parse_catalog_json(detail_path.read_text(encoding="utf-8"), page=1)
    assert len(list_page.items) >= 10
    assert len(detail_page.items) >= 10
    assert list_page.has_next is True

    first = detail_page.items[0]
    assert first.direct_play_url.startswith("https://") and first.direct_play_url.endswith(".m3u8")
    assert first.cover_url.startswith("https://")

    class _NoNetSession:
        def get(self, *args, **kwargs):
            raise AssertionError("direct_play_url must not hit network")

    stream = adapter.resolve_stream_static(first, session=_NoNetSession())
    assert stream is not None
    assert stream.url == first.direct_play_url
    assert stream.is_hls is True

    # Verify /api/json.php is auto-detected as custom_maccms in registry too
    monkeypatch.setattr(vr, "sources_path", lambda: tmp_path / "vhub_sources.json")
    vr.reload_registry()
    entry = vr.add_custom_source("开心果自定义", api_url)
    assert entry.kind == "custom_maccms"
    assert entry.requires_webengine is False
    vr.remove_custom_source(entry.key)
