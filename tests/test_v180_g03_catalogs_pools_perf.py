"""v1.8.0 G03 regression tests: comic HTTP session pool cleanup, bounded live search index LRU &
full-sequence snapshot hashing, ebook_hub script pre-filter & builtin template cache & bounded
cancellable cover enrichment, P5VodClient weakref thread-session reaping & 24-session cap, and
lazy aggregation_sources _BUILTIN_KEYS initialization.
"""
from __future__ import annotations

from collections import OrderedDict
import gc
import importlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from typing import Any
import weakref

import pytest
import requests

from cozone.core import (
    aggregation_sources,
    comic_mangadex,
    comic_open_sources,
    comic_webtoon,
    ebook_hub,
    live_catalog,
    vhub_p5_client,
)
from cozone.core.ebook_store import EbookStore
from cozone.core.live_catalog import LiveChannel


# ===========================================================================
# 1. Comic HTTP Session Pool Cleanup (MangaDex, Webtoon, Open Comic Sources)
# ===========================================================================


def _install_close_spy(session: Any, closed_log: list[Any]) -> Any:
    orig_close = session.close

    def _tracked_close() -> None:
        closed_log.append(session)
        orig_close()

    session.close = _tracked_close
    return session


def test_mangadex_http_proxy_rotation_closes_old_session_and_close_cleans_pool() -> None:
    proxy_box: list[str | None] = [None]
    http = comic_mangadex.Http(lambda: proxy_box[0])
    closed_sessions: list[Any] = []

    s1 = _install_close_spy(http._get(), closed_sessions)
    assert http._get() is s1
    assert closed_sessions == []

    proxy_box[0] = "http://127.0.0.1:8080"
    s2 = _install_close_spy(http._get(), closed_sessions)
    assert s2 is not s1
    assert closed_sessions == [s1]

    proxy_box[0] = "http://127.0.0.1:8081"
    s3 = _install_close_spy(http._get(), closed_sessions)
    assert s3 is not s2
    assert closed_sessions == [s1, s2]

    proxy_box[0] = None
    s4 = _install_close_spy(http._get(), closed_sessions)
    assert s4 is not s3
    assert closed_sessions == [s1, s2, s3]

    http.close()
    assert closed_sessions == [s1, s2, s3, s4]
    assert http._session is None
    # Idempotent second close
    http.close()
    assert closed_sessions == [s1, s2, s3, s4]


def test_mangadex_source_owns_http_vs_injected_callable_and_custom_http() -> None:
    # Self-owned Http is closed on MangaDexSource.close()
    src_owned = comic_mangadex.MangaDexSource()
    assert src_owned._owns_http is True
    closed_owned: list[Any] = []
    sess = _install_close_spy(src_owned._http._get(), closed_owned)
    src_owned.close()
    assert closed_owned == [sess]
    assert src_owned._report._closed is True

    # Plain callable injected as `http` (no .close attribute) must never break close()
    def _plain_http(*_args: Any, **_kwargs: Any) -> tuple[int, dict[str, str], bytes]:
        return 200, {}, b'{"result":"ok","data":[]}'

    src_fn = comic_mangadex.MangaDexSource(http=_plain_http)
    assert src_fn._owns_http is False
    src_fn.close()
    assert src_fn._report._closed is True

    # Injected custom Http object with .close() must NOT be closed by non-owning source
    shared_http = comic_mangadex.Http()
    shared_closed: list[Any] = []
    _install_close_spy(shared_http._get(), shared_closed)
    src_shared = comic_mangadex.MangaDexSource(http=shared_http)
    assert src_shared._owns_http is False
    src_shared.close()
    assert shared_closed == []
    shared_http.close()
    assert len(shared_closed) == 1


def test_webtoon_source_close_closes_owned_http_only() -> None:
    wt_owned = comic_webtoon.WebtoonSource()
    assert wt_owned._custom_http is False
    closed_owned: list[Any] = []
    sess = _install_close_spy(wt_owned._http._get(), closed_owned)
    wt_owned.close()
    assert closed_owned == [sess]

    # Custom callable http is untouched and safe
    wt_fn = comic_webtoon.WebtoonSource(http=lambda *_a, **_kw: (200, {}, b""))
    assert wt_fn._custom_http is True
    wt_fn.close()

    # Custom shared Http instance is untouched by WebtoonSource.close()
    ext_http = comic_mangadex.Http()
    ext_closed: list[Any] = []
    _install_close_spy(ext_http._get(), ext_closed)
    wt_shared = comic_webtoon.WebtoonSource(http=ext_http)
    assert wt_shared._custom_http is True
    wt_shared.close()
    assert ext_closed == []
    ext_http.close()
    assert len(ext_closed) == 1


def test_public_comic_http_proxy_rotation_and_all_open_sources_close_pools() -> None:
    proxy_box: list[str | None] = [None]
    p_http = comic_open_sources.PublicComicHttp(lambda: proxy_box[0])
    closed_sessions: list[Any] = []

    s1 = _install_close_spy(p_http._get_session(), closed_sessions)
    proxy_box[0] = "http://127.0.0.1:9090"
    s2 = _install_close_spy(p_http._get_session(), closed_sessions)
    assert s2 is not s1
    assert closed_sessions == [s1]

    p_http.close()
    assert closed_sessions == [s1, s2]
    assert p_http._session is None

    # Every source from build_open_comic_sources() closes its self-owned pool
    sources = comic_open_sources.build_open_comic_sources()
    assert len(sources) == 7
    per_source_closed: dict[str, list[Any]] = {}
    for key, src in sources.items():
        bucket: list[Any] = []
        per_source_closed[key] = bucket
        http_obj = src._http
        getter = getattr(http_obj, "_get_session", None) or getattr(http_obj, "_get", None)
        assert callable(getter), f"{key} missing session getter"
        _install_close_spy(getter(), bucket)
        src.close()
        assert len(bucket) == 1, f"{key} did not close its HTTP session pool"

    # Injected callable http on all 7 open sources never fails on close()
    injected_sources = comic_open_sources.build_open_comic_sources(
        http=lambda *_a, **_kw: (200, {}, b"{}")
    )
    for src in injected_sources.values():
        src.close()


# ===========================================================================
# 2. Live Catalog Bounded OrderedDict LRU (max 4) & Full-Sequence _snapshot_key
# ===========================================================================


def _make_channel(idx: int, *, key: str = "", name: str = "", group: str = "", url: str = "") -> LiveChannel:
    return LiveChannel(
        key=key or f"ch_{idx}",
        name=name or f"Channel {idx}",
        provider="test",
        country="CN",
        language="zh",
        category="news",
        url=url or f"https://stream.example.com/live/{idx}.m3u8",
        source_type="hls",
        group=group or f"Group {idx % 3}",
    )


def test_live_catalog_search_index_caches_bounded_ordered_dict_lru_max_4() -> None:
    live_catalog.clear_search_index_cache()
    try:
        assert isinstance(live_catalog._SEARCH_INDEX_SNAPSHOTS, OrderedDict)
        assert isinstance(live_catalog._SEARCH_INDEX_FUTURES, OrderedDict)

        catalogs = [
            tuple(_make_channel(i, key=f"cat{c}_ch{i}") for i in range(6))
            for c in range(6)
        ]

        # Insert 4 distinct catalogs: A(0), B(1), C(2), D(3)
        snaps = [live_catalog.build_search_index(cat, use_cache=True) for cat in catalogs[:4]]
        assert len(live_catalog._SEARCH_INDEX_SNAPSHOTS) == 4
        assert len(live_catalog._SEARCH_INDEX_FUTURES) == 4

        key_0 = live_catalog._snapshot_key(catalogs[0])
        key_1 = live_catalog._snapshot_key(catalogs[1])
        key_2 = live_catalog._snapshot_key(catalogs[2])
        key_3 = live_catalog._snapshot_key(catalogs[3])
        key_4 = live_catalog._snapshot_key(catalogs[4])
        key_5 = live_catalog._snapshot_key(catalogs[5])

        # Touch catalog[0] so catalog[1] becomes oldest LRU entry
        hit_0 = live_catalog.build_search_index(catalogs[0], use_cache=True)
        assert hit_0 is snaps[0]

        # Insert catalog[4] via async builder -> evicts catalog[1], keeps catalog[0]
        fut_4 = live_catalog.build_search_index_async(catalogs[4], use_cache=True)
        snap_4 = fut_4.result(timeout=5.0)
        assert len(snap_4.channels) == 6
        assert len(live_catalog._SEARCH_INDEX_SNAPSHOTS) == 4
        assert len(live_catalog._SEARCH_INDEX_FUTURES) == 4
        assert key_1 not in live_catalog._SEARCH_INDEX_SNAPSHOTS
        assert key_1 not in live_catalog._SEARCH_INDEX_FUTURES
        assert key_0 in live_catalog._SEARCH_INDEX_SNAPSHOTS
        assert key_2 in live_catalog._SEARCH_INDEX_SNAPSHOTS

        # Insert catalog[5] -> evicts catalog[2], keeping [3, 0, 4, 5]
        live_catalog.build_search_index(catalogs[5], use_cache=True)
        assert len(live_catalog._SEARCH_INDEX_SNAPSHOTS) == 4
        assert len(live_catalog._SEARCH_INDEX_FUTURES) == 4
        assert key_2 not in live_catalog._SEARCH_INDEX_SNAPSHOTS
        assert list(live_catalog._SEARCH_INDEX_SNAPSHOTS.keys()) == [key_3, key_0, key_4, key_5]
    finally:
        live_catalog.clear_search_index_cache()


def test_live_catalog_snapshot_key_hashes_full_sequence_without_mid_list_collision() -> None:
    live_catalog.clear_search_index_cache()
    try:
        # 10 channels: sampled indices in legacy implementation were 0, 5 (n//2), and 9 (-1).
        # Mutate index 2 (not 0, 5, or 9) across each of (key, name, group, url).
        base = tuple(_make_channel(i) for i in range(10))
        base_key = live_catalog._snapshot_key(base)

        mut_key = list(base)
        mut_key[2] = _make_channel(2, key="ch_2_edited")
        assert live_catalog._snapshot_key(mut_key) != base_key

        mut_name = list(base)
        mut_name[2] = _make_channel(2, name="Edited Mid Name UniqueTokenXYZ")
        assert live_catalog._snapshot_key(mut_name) != base_key

        mut_group = list(base)
        mut_group[2] = _make_channel(2, group="Edited Mid Group")
        assert live_catalog._snapshot_key(mut_group) != base_key

        mut_url = list(base)
        mut_url[2] = _make_channel(2, url="https://stream.example.com/live/2_alt.m3u8")
        assert live_catalog._snapshot_key(mut_url) != base_key

        # Verify search index cache never returns a stale collided index after a mid-list edit
        idx_base = live_catalog.build_search_index(base, use_cache=True)
        assert len(idx_base.search("UniqueTokenXYZ")) == 0

        idx_edited = live_catalog.build_search_index(mut_name, use_cache=True)
        assert idx_edited is not idx_base
        hits = idx_edited.search("UniqueTokenXYZ")
        assert len(hits) == 1 and hits[0].name == "Edited Mid Name UniqueTokenXYZ"
    finally:
        live_catalog.clear_search_index_cache()


# ===========================================================================
# 3. EbookHub Pre-filter Regex, Builtin Template Cache, & 8s Cover Abort
# ===========================================================================


def test_ebook_hub_unsafe_script_prefilter_regex_matches_all_patterns() -> None:
    assert isinstance(ebook_hub._UNSAFE_SCRIPT_ANY_RE, re.Pattern)

    safe_payload = {
        "bookSourceName": "纯净测试书源",
        "bookSourceUrl": "https://books.example.com",
        "ruleSearch": {
            "bookList": "@css:div.result-item",
            "name": "@css:h3.title a@text",
            "bookUrl": "@css:h3.title a@href",
        },
        "ruleToc": {"chapterList": "//ul[@id='list']/li/a", "chapterUrl": "@href"},
        "ruleContent": {"content": "@css:div#content@textNodes"},
    }
    assert ebook_hub._find_unsafe_script_reason(safe_payload) == ""

    unsafe_cases = [
        ({"a": "@js:result"}, "@js"),
        ({"a": ["ok", "<js>1+1</js>"]}, "js"),
        ({"a": {"u": "javascript:alert(1)"}}, "javascript"),
        ({"a": "VBSCRIPT:msgbox(1)"}, "vbscript"),
        ({"a": "中文java.lang.Runtime"}, "java"),
        ({"a": "Packages.java.io.File"}, "Packages"),
        ({"a": "中文eval(payload)"}, "eval"),
        ({"a": "new Function('return 1')"}, "Function"),
    ]
    for sample, expected_token in unsafe_cases:
        reason = ebook_hub._find_unsafe_script_reason(sample)
        assert reason != "", f"Failed to reject unsafe payload: {sample!r}"
        assert expected_token.lower() in reason.lower()


def test_ebook_hub_builtin_legado_template_cache_hits_and_deepcopies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builtin_json = tmp_path / "builtin_sources.json"
    sample_sources = [
        {
            "bookSourceName": "内置源A",
            "bookSourceUrl": "https://alpha-books.example.com",
            "searchUrl": "https://alpha-books.example.com/s?q={{key}}",
            "ruleSearch": {"bookList": "@css:li", "name": "@css:a@text", "bookUrl": "@css:a@href"},
            "ruleToc": {"chapterList": "@css:dd a", "chapterUrl": "@css:a@href"},
            "ruleContent": {"content": "@css:#content@text"},
        }
    ]
    builtin_json.write_text(json.dumps(sample_sources, ensure_ascii=False), encoding="utf-8")

    with ebook_hub._BUILTIN_LEGADO_CACHE_LOCK:
        ebook_hub._BUILTIN_LEGADO_TEMPLATE_CACHE.clear()

    norm_calls = 0
    orig_normalize = ebook_hub._normalize_legado_entry

    def _counted_normalize(*args: Any, **kwargs: Any):
        nonlocal norm_calls
        norm_calls += 1
        return orig_normalize(*args, **kwargs)

    monkeypatch.setattr(ebook_hub, "_normalize_legado_entry", _counted_normalize)

    app_dir_1 = tmp_path / "app1"
    app_dir_1.mkdir()
    hub1 = ebook_hub.EbookHubService(
        builtin_sources_path=builtin_json,
        app_dir_fn=lambda: app_dir_1,
        include_public_providers=False,
        include_extended_legado=True,
    )
    hub1._ensure_loaded()
    first_calls = norm_calls
    assert first_calls >= 1 + len(ebook_hub._EXTENDED_BUILTIN_LEGADO_SOURCES)
    orig_first_name = hub1._builtin_legado[0]["bookSourceName"]
    orig_toc_rule = hub1._builtin_legado[0]["ruleToc"]["chapterList"]

    # Mutate hub1's in-memory dicts (top-level and nested) to verify deepcopy isolation
    hub1._builtin_legado[0]["bookSourceName"] = "CORRUPTED_NAME"
    hub1._builtin_legado[0]["ruleToc"]["chapterList"] = "CORRUPTED_RULE"

    # Second EbookHubService with identical (b_sig, include_extended_legado=True) must hit cache (0 normalize calls)
    norm_calls = 0
    app_dir_2 = tmp_path / "app2"
    app_dir_2.mkdir()
    hub2 = ebook_hub.EbookHubService(
        builtin_sources_path=builtin_json,
        app_dir_fn=lambda: app_dir_2,
        include_public_providers=False,
        include_extended_legado=True,
    )
    hub2._ensure_loaded()
    assert norm_calls == 0
    assert hub2._builtin_legado[0]["bookSourceName"] == orig_first_name
    assert hub2._builtin_legado[0]["ruleToc"]["chapterList"] == orig_toc_rule

    # Different include_extended_legado flag uses a distinct cache key
    hub3 = ebook_hub.EbookHubService(
        builtin_sources_path=builtin_json,
        app_dir_fn=lambda: app_dir_2,
        include_public_providers=False,
        include_extended_legado=False,
    )
    hub3._ensure_loaded()
    assert len(hub3._builtin_legado) == 1


def test_ebook_hub_fallback_cover_finder_enforces_8s_deadline_and_cover_aborted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "ebook_app"
    app_dir.mkdir()
    builtin_json = tmp_path / "cover_sources.json"
    sources_data = [
        {
            "source_id": "legado_primary",
            "bookSourceName": "主书源",
            "bookSourceUrl": "https://primary.example.com",
            "searchUrl": "https://primary.example.com/s?q={{key}}",
            "ruleSearch": {"bookList": "@css:li", "name": "@css:a@text", "bookUrl": "@css:a@href"},
            "ruleToc": {"chapterList": "@css:dd a", "chapterUrl": "@css:a@href"},
            "ruleContent": {"content": "@css:#content@text"},
        },
        *[
            {
                "source_id": f"legado_sib_{i}",
                "bookSourceName": f"慢速兄弟源{i}",
                "bookSourceUrl": f"https://sib{i}.example.com",
                "searchUrl": f"https://sib{i}.example.com/s?q={{key}}",
                "ruleSearch": {"bookList": "@css:li", "name": "@css:a@text", "bookUrl": "@css:a@href"},
                "ruleToc": {"chapterList": "@css:dd a", "chapterUrl": "@css:a@href"},
                "ruleContent": {"content": "@css:#content@text"},
            }
            for i in range(1, 5)
        ],
    ]
    builtin_json.write_text(json.dumps(sources_data, ensure_ascii=False), encoding="utf-8")

    from cozone.core.ebook_ast import BookMetadata
    from cozone.core.ebook_legado_engine import LegadoChapterRef

    fake_clock = [100.0]
    monkeypatch.setattr(ebook_hub, "_mono", lambda: fake_clock[0])

    search_calls: list[tuple[str, float]] = []

    class _StubEngine:
        def __init__(self, sid: str) -> None:
            self.sid = sid
            self.last_status_code = 200
            self.last_error_kind = ""

        def fetch_book_info_and_toc(self, book_url: str, **_kwargs: Any):
            meta = BookMetadata(
                title="雪中悍刀行",
                authors=("烽火戏诸侯",),
                source_id=self.sid,
                source_name="主书源",
                source_url=book_url,
                cover_url="",
            )
            toc = [LegadoChapterRef(index=0, title="第一章 小二上酒", url=f"{book_url}/1.html")]
            return meta, toc

        def fetch_cover_bytes(self, url: str, *, referer: str = "", cancel=None, timeout: float = 5.0) -> bytes:
            _ = (url, referer, timeout)
            if callable(cancel) and cancel():
                return b""
            fake_clock[0] += 3.5
            return b""

        def search(self, query: str, page: int = 1, *, cancel=None, timeout: float = 4.5):
            _ = (query, page)
            if callable(cancel) and cancel():
                return []
            search_calls.append((self.sid, timeout))
            fake_clock[0] += 3.5
            return []

    hub = ebook_hub.EbookHubService(
        builtin_sources_path=builtin_json,
        app_dir_fn=lambda: app_dir,
        fetch_fn=lambda *_a, **_kw: (200, "", b"", {}),
        include_public_providers=False,
        include_extended_legado=False,
    )
    monkeypatch.setattr(hub, "_make_legado_engine", lambda cfg: _StubEngine(cfg["source_id"]))

    captured_resolve_kwargs: dict[str, Any] = {}
    orig_resolve = importlib.import_module("cozone.core.ebook_stream_reader").resolve_and_cache_cover

    def _spy_resolve(meta: Any, **kwargs: Any):
        captured_resolve_kwargs.update(kwargs)
        return orig_resolve(meta, **kwargs)

    monkeypatch.setattr("cozone.core.ebook_stream_reader.resolve_and_cache_cover", _spy_resolve)

    store = EbookStore(tmp_path / "ebook_lib.db")
    try:
        item = {
            "title": "雪中悍刀行",
            "author": "烽火戏诸侯",
            "source_id": "legado_primary",
            "book_url": "https://primary.example.com/book/1",
            "cover_url": "",
            "alternative_hits": [
                {
                    "source_id": "legado_sib_1",
                    "book_url": "https://sib1.example.com/book/1",
                    "cover_url": "https://sib1.example.com/cover1.jpg",
                },
                {
                    "source_id": "legado_sib_2",
                    "book_url": "https://sib2.example.com/book/1",
                    "cover_url": "https://sib2.example.com/cover2.jpg",
                },
                {
                    "source_id": "legado_sib_3",
                    "book_url": "https://sib3.example.com/book/1",
                    "cover_url": "https://sib3.example.com/cover3.jpg",
                },
            ],
        }
        session = hub.open_online_session(item, store)
        # Simulated elapsed time inside _fallback_cover_finder is capped by 8.0s deadline:
        # sib_1 cover URL became primary_meta.cover_url (Stage B +3.5s -> 103.5s);
        # _fallback_cover_finder starts at 103.5s (deadline 111.5s):
        # sib_2 (+3.5s -> 107.0s), sib_3 (+3.5s -> 110.5s, 1.0s left),
        # 1st sibling search gets clamped timeout=1.0s (+3.5s -> 114.0s >= 111.5s),
        # and remaining sibling searches (sib_2, sib_3, sib_4) are aborted by the 8.0s deadline!
        assert len(search_calls) == 1
        assert search_calls[0][1] == pytest.approx(1.0, abs=0.05)

        cancel_pred = captured_resolve_kwargs.get("cancel")
        assert callable(cancel_pred), "resolve_and_cache_cover must receive cancel=_cover_aborted"
        assert cancel_pred() is False

        # Closing the book session immediately trips _cover_aborted() and aborts _fallback_cover_finder
        session.close()
        assert cancel_pred() is True
        start_clock = fake_clock[0]
        assert session._fallback_cover_finder("雪中悍刀行", "烽火戏诸侯") == b""
        assert fake_clock[0] == start_clock
    finally:
        store.close()


# ===========================================================================
# 4. P5VodClient._owned_sessions Weakref Reaping (Thread & FnWorker) & 24 Cap
# ===========================================================================


def test_p5_client_reaps_exited_threads_and_fnworker_qthreads(tmp_path: Path) -> None:
    from PySide6.QtCore import QCoreApplication

    from cozone.gui.qthreads import FnWorker

    _app = QCoreApplication.instance() or QCoreApplication([])

    client = vhub_p5_client.P5VodClient(
        state_path=tmp_path / "db_p5_state.json",
        allow_loopback_for_tests=True,
    )
    closed_sessions: list[requests.Session] = []

    try:
        # 1) Standard Python threading.Thread workers
        def _thread_job() -> None:
            s = client._get_http_session()
            _install_close_spy(s, closed_sessions)

        py_threads = [threading.Thread(target=_thread_job) for _ in range(6)]
        for t in py_threads:
            t.start()
        for t in py_threads:
            t.join(timeout=5.0)

        # Even while `py_threads` list still holds strong Thread references, is_alive() is False,
        # so the next _get_http_session() reaps and closes all 6 exited thread sessions.
        main_sess = _install_close_spy(client._get_http_session(), closed_sessions)
        assert len(closed_sessions) == 6
        assert len(client._owned_sessions) == 1
        ref0, sess0 = client._owned_sessions[0]
        assert isinstance(ref0, weakref.ReferenceType)
        assert sess0 is main_sess

        # 2) Real FnWorker (QThread -> CPython _DummyThread) workers
        fn_closed: list[requests.Session] = []
        for _ in range(5):
            w = FnWorker(lambda _stop: _install_close_spy(client._get_http_session(), fn_closed))
            w.start()
            assert w.wait(5000)
            del w
        gc.collect()

        # Touch _get_http_session() on main thread to finalize any remaining reap check
        assert client._get_http_session() is main_sess
        assert len(fn_closed) == 5, "Exited FnWorker QThread sessions must be reaped and closed"
        assert len(client._owned_sessions) == 1
    finally:
        client.close()
        assert len(client._owned_sessions) == 0


def test_p5_client_enforces_cap_of_24_live_owned_sessions_evicting_oldest(tmp_path: Path) -> None:
    client = vhub_p5_client.P5VodClient(
        state_path=tmp_path / "db_p5_state.json",
        allow_loopback_for_tests=True,
    )
    hold_ev = threading.Event()
    created_in_order: list[requests.Session] = []
    closed_in_order: list[requests.Session] = []
    order_lock = threading.Lock()
    threads: list[threading.Thread] = []

    try:
        for idx in range(30):
            ready_ev = threading.Event()

            def _live_worker(r_ev: threading.Event = ready_ev) -> None:
                s = client._get_http_session()
                with order_lock:
                    _install_close_spy(s, closed_in_order)
                    created_in_order.append(s)
                r_ev.set()
                hold_ev.wait(timeout=10.0)

            t = threading.Thread(target=_live_worker, name=f"p5-live-{idx}", daemon=True)
            threads.append(t)
            t.start()
            assert ready_ev.wait(timeout=5.0)

        assert len(created_in_order) == 30
        assert len(client._owned_sessions) == 24
        # Oldest 6 live sessions (indices 0..5) must have been evicted and closed
        assert closed_in_order == created_in_order[:6]
        remaining_live = [s for _ref, s in client._owned_sessions]
        assert remaining_live == created_in_order[6:]
    finally:
        hold_ev.set()
        for t in threads:
            t.join(timeout=5.0)
        client.close()

    assert len(client._owned_sessions) == 0
    # Every created session (6 evicted + 24 remaining) was closed exactly once
    assert len(closed_in_order) == 30


# ===========================================================================
# 5. Lazy aggregation_sources._BUILTIN_KEYS (Zero Eager qing_music_provider)
# ===========================================================================


def test_aggregation_sources_lazy_builtin_keys_no_eager_qing_import() -> None:
    # 1) Clean subprocess verification: importing aggregation_sources must NOT import qing_music_provider
    #    or populate _BUILTIN_KEYS in module __dict__, while attribute access computes it lazily.
    probe_code = (
        "import sys\n"
        "import cozone.core.aggregation_sources as S\n"
        "assert 'cozone.core.qing_music_provider' not in sys.modules, 'qing_music_provider imported eagerly!'\n"
        "assert '_BUILTIN_KEYS' not in S.__dict__, '_BUILTIN_KEYS computed eagerly at import!'\n"
        "assert S._BUILTIN_KEYS_CACHE is None\n"
        "keys = S._BUILTIN_KEYS\n"
        "assert isinstance(keys, dict) and keys.get('commons_music') == 'music'\n"
        "assert keys.get('gutenberg') == 'ebooks'\n"
        "assert any(k.startswith('qing_') for k in keys)\n"
        "assert 'cozone.core.qing_music_provider' not in sys.modules\n"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=20,
        creationflags=creationflags,
    )
    assert proc.returncode == 0, f"Subprocess lazy-import check failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"

    # 2) In-process reload, __getattr__, and declarative line metadata parity check
    saved_qing = sys.modules.pop("cozone.core.qing_music_provider", None)
    try:
        reloaded = importlib.reload(aggregation_sources)
        assert "cozone.core.qing_music_provider" not in sys.modules
        assert "_BUILTIN_KEYS" not in reloaded.__dict__

        with pytest.raises(AttributeError):
            _ = reloaded._NON_EXISTENT_ATTR_V180

        lazy_keys = reloaded._BUILTIN_KEYS
        assert lazy_keys["commons_music"] == "music"
        assert lazy_keys["wikisource"] == "ebooks"
        assert reloaded._BUILTIN_KEYS is lazy_keys
    finally:
        if saved_qing is not None and "cozone.core.qing_music_provider" not in sys.modules:
            sys.modules["cozone.core.qing_music_provider"] = saved_qing

    from cozone.core.qing_music_provider import LINE_IDS, line_metadata

    assert aggregation_sources._QING_LINE_IDS == LINE_IDS
    for lid in LINE_IDS:
        assert aggregation_sources._QING_LINE_METADATA[lid] == line_metadata(lid)
