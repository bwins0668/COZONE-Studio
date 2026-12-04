"""Offline unit tests for v1.0.0 Cinema Curated Charts, Anime Calendar & Vertical Feeds Hardening.

Guarantees strictly ZERO public network requests while verifying:
- Every Cinema vertical (`curated`, `movie`, `tv`, `anime`, `documentary`, `variety`, `sports`, `short_drama`)
  and `curated` sub-feeds (`all`, `movie_hot`, `movie_top`, `tv_hot`).
- Mon-Sun anime calendar parsing, HTTPS cover upgrade, sparse-day backfill, and secondary failover.
- Host-scoped Referer boundary protection, SSRF rejection, and generic placeholder cover filtering.
- Multi-schema Douban JSON parsers (`/j/search_subjects`, `/j/new_search_subjects`, `/j/chart/top_list`,
  Rexxar `items` & `subject_collection_items`) and non-subject banner card filtering.
- Fast multi-endpoint failover on 403/418/429/5xx/empty payloads, cooldown skipping, `<0.5s` warm cache,
  MacCMS leaf-category fallback, route merging, and zero-empty offline seed fallback.
"""
from __future__ import annotations

import json
from pathlib import Path
import socket
import time
from typing import Any

import pytest
import requests

import cozone.core.cinema_curated as cc
from cozone.core.cinema_curated import (
    BANGUMI_CALENDAR_FALLBACK_URLS,
    BANGUMI_CALENDAR_URL,
    CURATED_CACHE_TTL_SEC,
    DOUBAN_FEED_FALLBACK_URLS,
    DOUBAN_FEED_URLS,
    DOUBAN_REXXAR_VERTICAL_URLS,
    WEEKDAY_LABELS,
    CuratedEntry,
    curated_cover_headers,
    curated_entry_to_cinema_item,
    curated_request_headers,
    extract_rating_from_text,
    fetch_bangumi_calendar,
    fetch_douban_feed,
    fetch_douban_vertical_feed,
    fetch_maccms_vertical_items,
    get_curated_vertical_items,
    is_bangumi_domain,
    is_douban_domain,
    lookup_curated_rating,
    normalize_curated_cover_url,
    parse_bangumi_calendar_json,
    parse_douban_rexxar_json,
    parse_douban_subjects_json,
    reset_curated_runtime_state,
)
from cozone.core.cinema_models import CinemaCategory, CinemaItem, PlayEpisode, PlayRoute
import cozone.core.cinema_providers as cinema_providers
from cozone.core.cinema_sources import CINEMA_VERTICALS, CinemaSource, is_short_drama_item


@pytest.fixture(autouse=True)
def _forbid_any_network_and_reset_state(monkeypatch: pytest.MonkeyPatch):
    """Hard offline barrier: fail immediately if any test attempts a real socket or HTTP request."""
    reset_curated_runtime_state()

    def _blocked_socket(*args: Any, **kwargs: Any):
        raise AssertionError(f"Forbidden network socket call in offline test: {args!r}")

    def _blocked_send(self: Any, request: Any, *args: Any, **kwargs: Any):
        raise AssertionError(f"Forbidden HTTP request in offline test: {getattr(request, 'url', request)!r}")

    monkeypatch.setattr(socket, "create_connection", _blocked_socket)
    monkeypatch.setattr(requests.Session, "send", _blocked_send)
    yield
    reset_curated_runtime_state()


def test_offline_all_eight_verticals_and_subfeeds_never_empty() -> None:
    vertical_ids = [vid for vid, _label in CINEMA_VERTICALS]
    assert vertical_ids == [
        "curated",
        "movie",
        "tv",
        "anime",
        "documentary",
        "variety",
        "sports",
        "short_drama",
    ]

    for vid in vertical_ids:
        items = get_curated_vertical_items(vid)
        assert len(items) >= 8, f"Vertical {vid!r} returned too few items: {len(items)}"
        assert all(isinstance(it, CinemaItem) and it.title and it.category for it in items)
        # Offline seeds intentionally leave poster_url empty so GUI delegates never trigger HTTP fetches in pytest
        assert all(it.poster_url == "" for it in items)
        assert any(extract_rating_from_text(it.remarks) for it in items)
        if vid == "short_drama":
            assert all(is_short_drama_item(it) for it in items)
        else:
            assert all(not is_short_drama_item(it) for it in items)

    for sub_feed in ("all", "movie_hot", "movie_top", "tv_hot"):
        sub_items = get_curated_vertical_items("curated", sub_feed=sub_feed)
        assert len(sub_items) >= 8
        assert all(not is_short_drama_item(it) for it in sub_items)

    # Unknown vertical ID degrades gracefully to curated hot chart
    fallback_items = get_curated_vertical_items("nonexistent_vertical")
    assert len(fallback_items) >= 8

    # Offline page >= 2 returns [] cleanly without network calls
    assert fetch_douban_feed("movie_hot", page=2) == []
    assert fetch_douban_vertical_feed("documentary", page=2) == []
    assert get_curated_vertical_items("anime", page=2) == []


def test_anime_weekday_schedule_mon_through_sun_and_sparse_day_backfill(tmp_path: Path) -> None:
    assert [wd for wd, _ in WEEKDAY_LABELS] == [1, 2, 3, 4, 5, 6, 7]

    cal = fetch_bangumi_calendar()
    assert set(cal.keys()) == {1, 2, 3, 4, 5, 6, 7}
    for wd, label in WEEKDAY_LABELS:
        assert len(cal[wd]) >= 4
        day_items = get_curated_vertical_items("anime", weekday=wd)
        assert len(day_items) >= 4
        assert all(f"{label}更新" in it.remarks for it in day_items)
        assert all(it.source_name == "Bangumi 新番" for it in day_items)

    all_anime = get_curated_vertical_items("anime", weekday=0)
    assert len(all_anime) == sum(len(cal[d]) for d in range(1, 8))
    # Out-of-range weekday gracefully returns full schedule
    assert len(get_curated_vertical_items("anime", weekday=99)) == len(all_anime)

    # Pure Bangumi parser upgrades http://lain.bgm.tv & http://bgm.tv to https://
    raw_bgm = [
        {
            "weekday": {"id": 1, "cn": "星期一"},
            "items": [
                {
                    "name": "Sousou no Frieren",
                    "name_cn": "葬送的芙莉莲 测试篇",
                    "air_date": "2026-01-12",
                    "rating": {"score": 9.24},
                    "images": {"large": "http://lain.bgm.tv/pic/cover/l/aa/bb/12345.jpg"},
                    "summary": "  精灵魔法使的\n北方旅程。 ",
                    "url": "http://bgm.tv/subject/12345",
                }
            ],
        }
    ]
    parsed = parse_bangumi_calendar_json(raw_bgm)
    assert len(parsed[1]) == 1
    assert parsed[2] == []
    e1 = parsed[1][0]
    assert e1.title == "葬送的芙莉莲 测试篇"
    assert e1.rating == "9.2"
    assert e1.year == "2026"
    assert e1.poster_url == "https://lain.bgm.tv/pic/cover/l/aa/bb/12345.jpg"
    assert e1.detail_url == "https://bgm.tv/subject/12345"
    assert e1.summary == "精灵魔法使的 北方旅程。"

    # When upstream returns items only for Monday, fetch_bangumi_calendar backfills Tue-Sun so no day is empty
    full_cal = fetch_bangumi_calendar(base_dir=tmp_path, fetcher=lambda _u, _t, _p: raw_bgm)
    assert full_cal[1][0].title == "葬送的芙莉莲 测试篇"
    for d in range(2, 8):
        assert len(full_cal[d]) >= 4

    # When api.bgm.tv returns None/5xx, secondary anime fallback distributes seasonal anime across all 7 days
    calls: list[str] = []

    def _bgm_down_douban_up(url: str, _timeout: float, _proxy: str | None) -> Any:
        calls.append(url)
        if url == BANGUMI_CALENDAR_URL:
            return None
        return {
            "subject_collection_items": [
                {
                    "id": str(1000 + i),
                    "title": f"新番候选 {i}",
                    "type": "tv",
                    "year": "2026",
                    "rating": {"value": 8.3},
                    "pic": {"large": f"https://img3.doubanio.com/view/photo/l/public/p{1000 + i}.jpg"},
                }
                for i in range(14)
            ]
        }

    fb_cal = fetch_bangumi_calendar(
        base_dir=tmp_path / "fb",
        fetcher=_bgm_down_douban_up,
        force_refresh=True,
    )
    assert calls[0] == BANGUMI_CALENDAR_URL
    assert any(u in calls[1] for u in ("tv_animation", "new_search_subjects"))
    for d in range(1, 8):
        assert len(fb_cal[d]) == 2
        assert all(e.weekday == d and e.category == "动漫" for e in fb_cal[d])


@pytest.mark.parametrize(
    ("url", "is_db", "is_bgm", "expected_api_ref", "expected_cover_ref"),
    [
        (
            "https://movie.douban.com/j/search_subjects?type=movie",
            True,
            False,
            "https://movie.douban.com/explore",
            "https://movie.douban.com/",
        ),
        (
            "https://movie.douban.com/j/chart/top_list?type=11",
            True,
            False,
            "https://movie.douban.com/chart",
            "https://movie.douban.com/",
        ),
        (
            "https://movie.douban.com/j/new_search_subjects?tags=%E7%BA%AA%E5%BD%95%E7%89%87",
            True,
            False,
            "https://movie.douban.com/tag/",
            "https://movie.douban.com/",
        ),
        (
            "https://m.douban.com/rexxar/api/v2/subject_collection/tv_hot/items",
            True,
            False,
            "https://m.douban.com/tv/",
            "https://movie.douban.com/",
        ),
        (
            "https://m.douban.com/rexxar/api/v2/subject_collection/movie_top250/items",
            True,
            False,
            "https://m.douban.com/movie/",
            "https://movie.douban.com/",
        ),
        (
            "https://img9.doubanio.com/view/photo/s_ratio_poster/public/p1.jpg",
            True,
            False,
            "https://movie.douban.com/",
            "https://movie.douban.com/",
        ),
        (
            "https://api.bgm.tv/calendar",
            False,
            True,
            "https://bgm.tv/",
            "https://bgm.tv/",
        ),
        (
            "https://lain.bgm.tv/pic/cover/l/1c/b4/390200.jpg",
            False,
            True,
            "https://bgm.tv/",
            "https://bgm.tv/",
        ),
        (
            "https://www.rrdynb.com/uploads/poster.jpg",
            False,
            False,
            None,
            "https://www.rrdynb.com/",
        ),
        # Domain-boundary spoofing & path injection vectors MUST NEVER receive Referer
        ("https://douban.com.example.com/j/search_subjects", False, False, None, None),
        ("https://poster.example.com/doubanio.com.jpg", False, False, None, None),
        ("https://evil.example/https://movie.douban.com/j/search_subjects", False, False, None, None),
        ("https://notdouban.com/poster.jpg", False, False, None, None),
        ("https://bgm.tv.example.org/calendar", False, False, None, None),
        ("https://fake-rrdynb.com/poster.jpg", False, False, None, None),
        ("javascript:alert(1)", False, False, None, None),
        ("file:///etc/passwd", False, False, None, None),
    ],
)
def test_referer_domain_boundary_safety(
    url: str,
    is_db: bool,
    is_bgm: bool,
    expected_api_ref: str | None,
    expected_cover_ref: str | None,
) -> None:
    assert is_douban_domain(url) is is_db
    assert is_bangumi_domain(url) is is_bgm

    api_hdrs = curated_request_headers(url)
    assert api_hdrs.get("Referer") == expected_api_ref

    cov_hdrs = curated_cover_headers(url)
    assert cov_hdrs.get("Referer") == expected_cover_ref
    assert cov_hdrs["Accept"].startswith("image/")


def test_ssrf_and_cover_url_sanitization() -> None:
    # Private/loopback/non-HTTP URLs are rejected before touching any HTTP session
    for bad_url in (
        "http://127.0.0.1:8080/api",
        "http://localhost/j/search_subjects",
        "http://192.168.1.10/api",
        "http://10.0.0.5/calendar",
        "file:///C:/Windows/win.ini",
        "",
    ):
        assert cc._default_json_fetcher(bad_url, timeout=1.0) is None

    # Cover URL sanitizer strips placeholders, upgrades HTTP on Douban/Bangumi CDNs, drops unsafe schemes
    assert (
        normalize_curated_cover_url("http://lain.bgm.tv/pic/cover/l/1c/b4/390200.jpg")
        == "https://lain.bgm.tv/pic/cover/l/1c/b4/390200.jpg"
    )
    assert (
        normalize_curated_cover_url("//img3.doubanio.com/view/photo/s_ratio_poster/public/p123.jpg")
        == "https://img3.doubanio.com/view/photo/s_ratio_poster/public/p123.jpg"
    )
    assert normalize_curated_cover_url("https://asset.doubanio.com/cuphead/movie-static/pics/movie_default_large.png") == ""
    assert normalize_curated_cover_url("https://img3.doubanio.com/img/files/file-1543903952.png") == ""
    assert normalize_curated_cover_url("javascript:evil()") == ""
    assert normalize_curated_cover_url("data:image/png;base64,AAAA") == ""


def test_douban_multi_schema_parsers_and_rexxar_banner_filtering() -> None:
    # 1. Legacy /j/search_subjects (`subjects`)
    sub_entries = parse_douban_subjects_json(
        {
            "subjects": [
                {
                    "id": "35811064",
                    "title": "欢迎来龙餐馆",
                    "rate": "8.7",
                    "cover": "http://img3.doubanio.com/view/photo/s_ratio_poster/public/p2935109312.jpg",
                }
            ]
        },
        "movie_hot",
    )
    assert len(sub_entries) == 1
    assert sub_entries[0].rating == "8.7"
    assert sub_entries[0].poster_url.startswith("https://img3.doubanio.com/")
    assert sub_entries[0].detail_url == "https://movie.douban.com/subject/35811064/"

    # 2. /j/new_search_subjects (`data` with directors & casts summary synthesis)
    new_sub = parse_douban_rexxar_json(
        {
            "data": [
                {
                    "id": "37100984",
                    "title": "后会友期",
                    "rate": "8.7",
                    "cover": "https://img3.doubanio.com/view/photo/s_ratio_poster/public/p2936933522.jpg",
                    "directors": ["赵文海"],
                    "casts": ["李维嘉", "张泉灵", "苏醒"],
                }
            ]
        },
        "variety",
        default_category="综艺",
    )
    assert len(new_sub) == 1
    assert new_sub[0].category == "综艺"
    assert "赵文海" in new_sub[0].summary and "李维嘉" in new_sub[0].summary

    # 3. /j/chart/top_list (`list` payload with placeholder cover stripped)
    chart_entries = parse_douban_rexxar_json(
        [
            {
                "id": "1292052",
                "title": "肖申克的救赎",
                "score": "9.7",
                "release_date": "1994-09-10",
                "regions": ["美国"],
                "types": ["犯罪", "剧情"],
                "actors": ["蒂姆·罗宾斯", "摩根·弗里曼"],
                "cover_url": "https://asset.doubanio.com/cuphead/movie-static/pics/movie_default_large.png",
            }
        ],
        "movie_top",
    )
    assert len(chart_entries) == 1
    assert chart_entries[0].year == "1994"
    assert chart_entries[0].area == "美国"
    assert chart_entries[0].rating == "9.7"
    assert chart_entries[0].poster_url == ""

    # 4. Rexxar `items` & `subject_collection_items` + filtering out editorial chart/collection banners
    rexxar_entries = parse_douban_rexxar_json(
        {
            "items": [
                {
                    "id": "film_genre_52",
                    "title": "评分最高运动片",
                    "type": "chart",
                    "uri": "douban://douban.com/subject_collection/film_genre_52",
                },
                {
                    "id": "doulist_1",
                    "title": "年度片单合集",
                    "type": "movie",
                    "uri": "douban://douban.com/doulist/12345",
                },
                {
                    "id": "26387939",
                    "title": "摔跤吧！爸爸",
                    "type": "movie",
                    "card_subtitle": "2016 / 印度 / 剧情 传记 运动",
                    "rating": {"value": 9.0},
                    "pic": {"large": "https://img3.doubanio.com/view/photo/m_ratio_poster/public/p2401676338.jpg"},
                },
            ]
        },
        "sports",
        default_category="体育",
    )
    assert [e.title for e in rexxar_entries] == ["摔跤吧！爸爸"]
    assert rexxar_entries[0].year == "2016"
    assert rexxar_entries[0].area == "印度"
    assert rexxar_entries[0].rating == "9.0"


def test_fast_failover_on_403_418_5xx_cooldown_and_stale_or_seed_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert set(DOUBAN_FEED_FALLBACK_URLS) == {"movie_hot", "movie_top", "tv_hot"}
    assert set(DOUBAN_REXXAR_VERTICAL_URLS) == {"documentary", "variety", "sports", "short_drama"}
    assert len(BANGUMI_CALENDAR_FALLBACK_URLS) >= 2

    # 1. HTTP 418 / 503 on _default_json_fetcher immediately marks endpoint cooldown & returns None
    class _FakeResp:
        def __init__(self, status_code: int, payload: Any = None):
            self.status_code = status_code
            self._payload = payload

        def json(self) -> Any:
            return self._payload

        def close(self) -> None:
            return None

    class _FakeSession:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get(self, url: str, *, headers: dict[str, str], timeout: tuple[float, float]) -> _FakeResp:
            self.calls.append(url)
            assert "Referer" in headers
            assert timeout[0] <= 2.5 and timeout[1] <= 4.6
            if len(self.calls) == 1:
                return _FakeResp(418)  # Douban anti-bot 418
            return _FakeResp(
                200,
                {"subjects": [{"id": "101", "title": "灾备切换成功影片", "rate": "8.8", "cover": ""}]},
            )

    fake_sess = _FakeSession()
    monkeypatch.setattr(cc, "_get_curated_session", lambda _proxy=None: fake_sess)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    t0 = time.perf_counter()
    recovered = fetch_douban_feed("movie_hot", base_dir=tmp_path / "c1")
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.25
    assert [e.title for e in recovered] == ["灾备切换成功影片"]
    assert len(fake_sess.calls) == 2
    assert cc._is_endpoint_cooled_down(DOUBAN_FEED_URLS["movie_hot"]) is True

    # 2. Multi-endpoint failover on vertical feed when primary raises TimeoutError & second returns empty 200
    v_calls: list[str] = []

    def _flaky_vertical_fetcher(url: str, _to: float, _prx: str | None) -> Any:
        v_calls.append(url)
        if len(v_calls) == 1:
            raise TimeoutError("upstream read timed out")
        if len(v_calls) == 2:
            return {"data": []}
        return [{"id": "999", "title": "纪录片第三备源命中", "score": "9.3", "release_date": "2025-05-01"}]

    doc_entries = fetch_douban_vertical_feed(
        "documentary",
        base_dir=tmp_path / "c2",
        fetcher=_flaky_vertical_fetcher,
    )
    assert len(v_calls) == 3
    assert [e.title for e in doc_entries] == ["纪录片第三备源命中"]

    # 3. Stale cache (>6h old) serves gracefully when all upstream endpoints return 503/None
    stale_dir = tmp_path / "stale"
    stale_dir.mkdir(parents=True, exist_ok=True)
    expired_ts = time.time() - (CURATED_CACHE_TTL_SEC + 7200)
    (stale_dir / cc.CURATED_CACHE_FILENAME).write_text(
        json.dumps(
            {
                "schema": 1,
                "feeds": {
                    "tv_hot": {
                        "ts": expired_ts,
                        "items": [{"title": "过期缓存兜底剧集", "rating": "9.1", "category": "剧集", "feed_key": "tv_hot"}],
                    },
                    "vertical:variety:p1": {
                        "ts": expired_ts,
                        "items": [{"title": "过期缓存兜底综艺", "rating": "8.9", "category": "综艺", "feed_key": "variety"}],
                    },
                },
                "calendar": {
                    "ts": expired_ts,
                    "days": {
                        "3": [{"title": "过期缓存周三新番", "rating": "8.7", "category": "动漫", "weekday": 3, "feed_key": "anime_calendar"}]
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert [e.title for e in fetch_douban_feed("tv_hot", base_dir=stale_dir, fetcher=lambda *_: None)] == [
        "过期缓存兜底剧集"
    ]
    assert [e.title for e in fetch_douban_vertical_feed("variety", base_dir=stale_dir, fetcher=lambda *_: None)] == [
        "过期缓存兜底综艺"
    ]
    stale_cal = fetch_bangumi_calendar(base_dir=stale_dir, fetcher=lambda *_: None)
    assert stale_cal[3][0].title == "过期缓存周三新番"
    assert all(len(stale_cal[d]) >= 1 for d in range(1, 8))

    # 4. Total upstream outage with empty disk cache STILL guarantees zero empty verticals
    empty_dir = tmp_path / "empty_outage"
    for vid, _ in CINEMA_VERTICALS:
        out_items = get_curated_vertical_items(vid, base_dir=empty_dir, fetcher=lambda *_: None)
        assert len(out_items) >= 8, f"Vertical {vid!r} came back empty on total upstream failure!"


def test_warm_cache_resolves_all_verticals_under_half_second(tmp_path: Path) -> None:
    # Populate fresh 6h cache across all feeds, verticals, MacCMS verticals, and anime calendar
    for fk in ("movie_hot", "movie_top", "tv_hot"):
        fetch_douban_feed(
            fk,
            base_dir=tmp_path,
            fetcher=lambda _u, _t, _p, k=fk: {
                "subjects": [{"id": "1", "title": f"缓存片单_{k}", "rate": "8.6", "cover": ""}]
            },
        )
    for vid in ("documentary", "variety", "sports", "short_drama"):
        fetch_douban_vertical_feed(
            vid,
            base_dir=tmp_path,
            fetcher=lambda _u, _t, _p, v=vid: {
                "data": [{"id": "2", "title": f"缓存专栏_{v}", "rate": "8.5", "cover": ""}]
            },
        )
    fetch_bangumi_calendar(
        base_dir=tmp_path,
        fetcher=lambda _u, _t, _p: [
            {"weekday": {"id": d}, "items": [{"name_cn": f"缓存新番_周{d}", "rating": {"score": 8.8}}]}
            for d in range(1, 8)
        ],
    )

    def _must_not_fetch(*_args: Any) -> Any:
        raise AssertionError("Warm cache read must NOT invoke upstream fetcher!")

    t0 = time.perf_counter()
    for vid, _ in CINEMA_VERTICALS:
        items = get_curated_vertical_items(vid, base_dir=tmp_path, fetcher=_must_not_fetch)
        assert len(items) >= 1
    for wd in range(1, 8):
        wd_items = get_curated_vertical_items("anime", weekday=wd, base_dir=tmp_path, fetcher=_must_not_fetch)
        assert wd_items[0].title == f"缓存新番_周{wd}"
    total_warm_sec = time.perf_counter() - t0
    assert total_warm_sec < 0.5, f"Warm cache took {total_warm_sec:.3f}s (expected < 0.5s)"


def test_maccms_leaf_category_fallback_and_vertical_route_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vod_src = CinemaSource(
        id="vod_mock",
        name="测试源",
        kind="maccms_json",
        endpoint="https://vod.example.com/api.php/provide/vod/",
        role="both",
    )
    route = (
        PlayRoute(
            "测试源 · m3u8",
            "vod_mock",
            "测试源",
            (PlayEpisode("第01期", "https://cdn.example.com/ep1.m3u8", 0),),
            quality="1080P",
        ),
    )
    cat_queries: list[str] = []

    def _fake_catalog(_src: CinemaSource, *, category: str = "", page: int = 1, **_kw: Any):
        cat_queries.append(category)
        if category == "":
            # Realistic MacCMS v10 layout: parent "3:综艺" + leaf "25:大陆综艺"
            return [], [
                CinemaCategory(id="3", name="综艺"),
                CinemaCategory(id="25", name="大陆综艺"),
                CinemaCategory(id="30", name="短剧"),
            ]
        if category == "3":
            return [], []
        if category == "25":
            return [
                CinemaItem(
                    key="xiren|2024",
                    title="喜人奇妙夜",
                    source_id=vod_src.id,
                    source_name=vod_src.name,
                    year="2024",
                    category="综艺",
                    poster_url="https://cdn.example.com/xiren.jpg",
                    routes=route,
                ),
                CinemaItem(
                    key="extra_var|2025",
                    title="旅行新篇$加更版",
                    source_id=vod_src.id,
                    source_name=vod_src.name,
                    year="2025",
                    category="综艺",
                    routes=route,
                ),
            ], []
        return [], []

    monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _fake_catalog)

    mc_items = fetch_maccms_vertical_items("variety", sources=[vod_src], base_dir=tmp_path)
    assert "25" in cat_queries
    assert len(mc_items) == 2
    assert any(it.title == "旅行新篇 · 加更版" and it.playable for it in mc_items)

    # Douban + MacCMS route hydration in get_curated_vertical_items
    merged_variety = get_curated_vertical_items(
        "variety",
        base_dir=tmp_path / "m1",
        sources=[vod_src],
        fetcher=lambda _u, _t, _p: {
            "data": [{"id": "36863578", "title": "喜人奇妙夜", "rate": "8.4", "cover": ""}]
        },
    )
    top_item = merged_variety[0]
    assert top_item.title == "喜人奇妙夜"
    assert top_item.playable is True
    assert top_item.poster_url == "https://cdn.example.com/xiren.jpg"
    assert "豆瓣 8.4" in top_item.remarks

    # When Douban fails completely (403/None) while MacCMS is alive, live playable MacCMS items lead first
    mc_led = get_curated_vertical_items(
        "variety",
        base_dir=tmp_path / "m2",
        sources=[vod_src],
        fetcher=lambda *_: None,
    )
    assert mc_led[0].playable is True


def test_rating_extraction_and_curated_index_lookup() -> None:
    assert extract_rating_from_text("豆瓣 9.4 · 高分经典") == "9.4"
    assert extract_rating_from_text("BGM 8.8 · 周五更新") == "8.8"
    assert extract_rating_from_text("★ 10.0") == "10.0"
    assert extract_rating_from_text("更新至第12集") == ""
    assert extract_rating_from_text("评分 0.3") == ""

    assert lookup_curated_rating("肖申克的救赎") == "9.7"
    assert lookup_curated_rating("漫长的季节") == "9.4"
    assert lookup_curated_rating("") == ""

    custom = curated_entry_to_cinema_item(
        CuratedEntry("冷门高分纪录片", "9.3", "2026", "", "纪录片", "中国大陆", "纪实影像", 0, "documentary")
    )
    assert "豆瓣 9.3 · 人文纪实" == custom.remarks
    assert lookup_curated_rating("冷门高分纪录片") == "9.3"
