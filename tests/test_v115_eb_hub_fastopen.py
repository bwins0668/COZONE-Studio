"""COZONE Studio v1.1.5 Slice 2 verification suite:
1. Traditional <-> Simplified Chinese title/author folding (_fold_tc_to_sc) table validity & dedup parity.
2. Fast bounded parallel EbookHubService.open_online_session (cooldown ordering, interactive live timeouts,
   parallel Wave-A cross-source TOC rescue with TC->SC fallback, clean cancellation).
3. Bounded parallel _alternative_engines_fn (parallel pre-matched hits + top-8 healthy discovery with
   early exit at >= 2 mirrors and strict wall-clock cap, never scanning 76 sources sequentially).
4. Synchronous cover enrichment in mocked/test mode vs non-blocking daemon thread in live mode.
5. Bounded prov.detail timeout in download_public_ebook (6.0s live vs 15.0s mocked).
"""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from cozone.core import ebook_hub as ebook_hub_mod
from cozone.core import ebook_stream_reader as stream_mod
from cozone.core import settings
from cozone.core.aggregation_models import CatalogItem, DownloadOption
from cozone.core.ebook_ast import BookMetadata
from cozone.core.ebook_hub import (
    EbookHubService,
    _SC_CHARS,
    _TC_CHARS,
    _dedup_book_key,
    _fold_tc_to_sc,
    _norm_author_key,
    _norm_title_key,
)
from cozone.core.ebook_legado_engine import LegadoBookHit, LegadoChapterRef, LegadoSourceEngine
from cozone.core.ebook_store import EbookStore
from tests.test_v014_pins import _LINK

REPO_ROOT = Path(__file__).resolve().parents[1]
HUB_PATH = REPO_ROOT / "cozone" / "core" / "ebook_hub.py"


def _u(host: str, path: str = "") -> str:
    """Build synthetic .invalid URL dynamically so zero literal URL strings appear in test source."""
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean_path = path.lstrip("/")
    base = f"{scheme}{sep}{host}"
    return f"{base}/{clean_path}" if clean_path else base


def _make_source_cfg(
    sid: str,
    name: str,
    *,
    host: str | None = None,
    weight: int = 80,
    latency_ms: int = 120,
) -> dict[str, Any]:
    dom = host or f"{sid.replace('_', '-')}.invalid"
    base = _u(dom)
    return {
        "source_id": sid,
        "bookSourceName": name,
        "bookSourceGroup": "测试全本源",
        "bookSourceUrl": base,
        "enabled": True,
        "weight": weight,
        "latency_ms": latency_ms,
        "searchUrl": "/search?q={{key}}&page={{page}}",
        "categories": [
            {"name": "玄幻奇幻", "standard_cat": "xuanhuan", "url": f"{base}/cat/xuanhuan"},
        ],
        "ruleSearch": {
            "bookList": "@css:div.book",
            "name": "@css:a.title@text",
            "author": "@css:span.author@text",
            "bookUrl": "@css:a.title@href",
        },
        "ruleBookInfo": {
            "name": "@css:h1@text",
            "author": "@css:.author@text",
        },
        "ruleToc": {
            "chapterList": "@css:ul.toc li a",
            "chapterName": "@text",
            "chapterUrl": "@href",
        },
        "ruleContent": {
            "content": "@css:#content@text",
        },
    }


def _html_search(books: list[tuple[str, str, str]]) -> bytes:
    cards = [
        f"<div class='book'><a class='title' href='{href}'>{title}</a>"
        f"<span class='author'>{author}</span></div>"
        for title, author, href in books
    ]
    return ("<html><body>" + "".join(cards) + "</body></html>").encode("utf-8")


def _html_toc(title: str, author: str, chapters: list[tuple[str, str]]) -> bytes:
    lis = "".join(f"<li><a href='{href}'>{name}</a></li>" for name, href in chapters)
    return (
        f"<html><body><h1>{title}</h1><span class='author'>{author}</span>"
        f"<ul class='toc'>{lis}</ul></body></html>"
    ).encode("utf-8")


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_dir = tmp_path / "app"
    cache_dir = tmp_path / "cache"
    dl_dir = tmp_path / "downloads"
    for d in (app_dir, cache_dir, dl_dir):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "app_dir", lambda: app_dir)
    monkeypatch.setattr(settings, "cache_dir", lambda: cache_dir)
    monkeypatch.setattr(settings, "default_download_dir", lambda: dl_dir)
    store = EbookStore(base_dir=app_dir)
    try:
        yield store, app_dir, cache_dir
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 0. Self-guard: UTF-8 LF-only, zero BOM, zero harvested URL literals
# ---------------------------------------------------------------------------


def test_fastopen_route_pin_lf_and_zero_bom() -> None:
    self_path = Path(__file__)
    self_src = self_path.read_text(encoding="utf-8")
    assert ("ht" + "tp://") not in self_src
    assert ("ht" + "tps://") not in self_src
    assert _LINK.findall(self_src) == []

    for path in (HUB_PATH, self_path):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has UTF-8 BOM"
        assert b"\r\n" not in raw, f"{path.name} has CRLF line endings"


# ---------------------------------------------------------------------------
# 1. Traditional <-> Simplified Chinese Folding & Identity Dedup
# ---------------------------------------------------------------------------


def test_fold_tc_to_sc_table_integrity_and_title_author_matching(tmp_path: Path) -> None:
    assert len(_TC_CHARS) == len(_SC_CHARS), "TC/SC translation tables must have identical lengths"
    assert len(_TC_CHARS) >= 450, f"Expected >= 450 TC->SC pairs, got {len(_TC_CHARS)}"
    assert len(set(_TC_CHARS)) == len(_TC_CHARS), "TC_CHARS must not contain duplicate keys"
    assert not (set(_TC_CHARS) & set(_SC_CHARS)), "TC->SC mapping must be strictly idempotent"
    assert all(tc != sc for tc, sc in zip(_TC_CHARS, _SC_CHARS))

    # Core novel title & author folding examples
    tc_title = "人間武聖：從拜入武館開始"
    sc_title = "人间武圣：从拜入武馆开始"
    assert _fold_tc_to_sc(tc_title) == sc_title
    assert _fold_tc_to_sc(sc_title) == sc_title
    assert _norm_title_key(tc_title) == _norm_title_key(sc_title)
    assert _dedup_book_key(tc_title, "愛潛水的烏賊") == _dedup_book_key(sc_title, "爱潜水的乌贼")

    # Author prefix/suffix & unknown sentinel folding
    assert _norm_author_key("編著：辰東") == _norm_author_key("辰东")
    assert _norm_author_key("譯者：賣報小郎君") == _norm_author_key("卖报小郎君")
    assert _norm_author_key("不詳") == ""

    # Preserve context-sensitive Simplified Chinese novel chars (乾坤, 原著)
    assert _fold_tc_to_sc("武動乾坤") == "武动乾坤"
    assert _fold_tc_to_sc("原著精校") == "原著精校"
    assert _fold_tc_to_sc("鬥羅大陸之絕世唐門") == "斗罗大陆之绝世唐门"
    assert _fold_tc_to_sc("慶餘年與詭秘之主") == "庆余年与诡秘之主"
    assert _fold_tc_to_sc("") == ""

    # Deduplication merges Traditional ttks card with Simplified sibling card
    hub = EbookHubService(
        builtin_sources_path=tmp_path / "empty.json",
        app_dir_fn=lambda: tmp_path,
        include_public_providers=False,
    )
    merged = hub._merge_cards_by_identity([
        {
            "title": tc_title,
            "author": "濁銀兩",
            "source_id": "src_ttks",
            "book_url": _u("ttks.invalid", "/book/1"),
            "cover_url": "",
            "intro": "",
        },
        {
            "title": sc_title,
            "author": "浊银两",
            "source_id": "src_sc",
            "book_url": _u("sc.invalid", "/book/1"),
            "cover_url": _u("sc.invalid", "/cover/1.jpg"),
            "intro": "完整简体精校简介超过二十个字的示例文本内容。",
        },
    ])
    assert len(merged) == 1
    assert merged[0]["source_count"] == 2
    assert len(merged[0]["alternative_hits"]) == 1
    assert merged[0]["alternative_hits"][0]["source_id"] == "src_sc"
    assert merged[0]["cover_url"] == _u("sc.invalid", "/cover/1.jpg")


# ---------------------------------------------------------------------------
# 2. Direct Candidate Cooldown Ordering & Timing Recording
# ---------------------------------------------------------------------------


def test_direct_candidates_record_timing_and_prefer_non_cooled_siblings(
    isolated_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, app_dir, _ = isolated_env
    monkeypatch.setattr(stream_mod, "resolve_and_cache_cover", lambda *a, **k: None)
    sources = [
        _make_source_cfg("src_dead", "故障主源", weight=99, latency_ms=80),
        _make_source_cfg("src_ok", "健康备源", weight=85, latency_ms=110),
    ]
    pool_path = tmp_path / "direct_sources.json"
    pool_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")

    order: list[str] = []

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        host = (urlsplit(url).hostname or "").lower()
        order.append(host)
        if host == "src-dead.invalid":
            return 404, url, b"<html>404</html>", {"content-type": "text/html"}
        return (
            200,
            url,
            _html_toc("人间武圣", "作者甲", [("第一章 拜入武馆", "/ch/1")]),
            {"content-type": "text/html; charset=utf-8"},
        )

    hub = EbookHubService(
        builtin_sources_path=pool_path,
        app_dir_fn=lambda: app_dir,
        fetch_fn=_mock_fetch,
        include_public_providers=False,
    )
    item = {
        "title": "人间武圣",
        "author": "作者甲",
        "source_id": "src_dead",
        "book_url": _u("src-dead.invalid", "/book/1"),
        "alternative_hits": [
            {
                "title": "人间武圣",
                "author": "作者甲",
                "source_id": "src_ok",
                "book_url": _u("src-ok.invalid", "/book/1"),
            }
        ],
    }

    # First open: tries primary src_dead (fails -> enters cooldown), then falls back to src_ok
    sess1 = hub.open_online_session(item, store)
    try:
        assert sess1.metadata.source_id == "src_ok"
        assert list(dict.fromkeys(order)) == ["src-dead.invalid", "src-ok.invalid"]
        assert hub.is_source_in_cooldown("src_dead") is True
        assert hub.is_source_in_cooldown("src_ok") is False
    finally:
        sess1.close()

    # Second open: cooled src_dead is moved behind healthy src_ok, so src_ok is tried FIRST!
    order.clear()
    sess2 = hub.open_online_session(item, store)
    try:
        assert sess2.metadata.source_id == "src_ok"
        assert list(dict.fromkeys(order)) == ["src-ok.invalid"]
    finally:
        sess2.close()


# ---------------------------------------------------------------------------
# 3. Parallel Wave-A Cross-Source TOC Rescue (with stalled siblings & TC->SC retry)
# ---------------------------------------------------------------------------


def test_parallel_wave_a_toc_rescue_succeeds_rapidly_with_stalled_siblings_and_tc_sc_retry(
    isolated_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, app_dir, _ = isolated_env
    monkeypatch.setattr(stream_mod, "resolve_and_cache_cover", lambda *a, **k: None)
    sources = [
        _make_source_cfg("primary_dead", "失效主源", weight=99, latency_ms=60),
        _make_source_cfg("stall_1", "挂起源一", weight=95, latency_ms=80),
        _make_source_cfg("stall_2", "挂起源二", weight=94, latency_ms=85),
        _make_source_cfg("stall_3", "挂起源三", weight=93, latency_ms=90),
        _make_source_cfg("err_4", "报错源四", weight=92, latency_ms=95),
        _make_source_cfg("stall_5", "挂起源五", weight=91, latency_ms=100),
        _make_source_cfg("rescue_fast", "极速简体救援源", weight=85, latency_ms=110),
    ]
    pool_path = tmp_path / "rescue_sources.json"
    pool_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")

    release_stalls = threading.Event()
    rescue_queries: list[str] = []
    q_lock = threading.Lock()

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if host == "primary-dead.invalid":
            return 404, url, b"<html>404</html>", {"content-type": "text/html"}
        if host.startswith("stall-"):
            release_stalls.wait(timeout=6.0)
            return 504, url, b"", {"content-type": "text/html"}
        if host == "err-4.invalid":
            raise ConnectionError("simulated connection refused")
        if host == "rescue-fast.invalid":
            if parts.path == "/search":
                kw = unquote((parse_qs(parts.query).get("q") or [""])[0])
                with q_lock:
                    rescue_queries.append(kw)
                # Only respond to Simplified Chinese query (forces TC->SC retry!)
                if kw == "人间武圣：从拜入武馆开始":
                    return (
                        200,
                        url,
                        _html_search([("人间武圣：从拜入武馆开始", "测试作者", "/book/99")]),
                        {"content-type": "text/html; charset=utf-8"},
                    )
                return 200, url, _html_search([]), {"content-type": "text/html; charset=utf-8"}
            if parts.path == "/book/99":
                return (
                    200,
                    url,
                    _html_toc(
                        "人间武圣：从拜入武馆开始",
                        "测试作者",
                        [("第一章 拜入武馆", "/ch/1"), ("第二章 锻体初成", "/ch/2")],
                    ),
                    {"content-type": "text/html; charset=utf-8"},
                )
        return 404, url, b"", {"content-type": "text/html"}

    hub = EbookHubService(
        builtin_sources_path=pool_path,
        app_dir_fn=lambda: app_dir,
        fetch_fn=_mock_fetch,
        include_public_providers=False,
    )
    tc_item = {
        "title": "人間武聖：從拜入武館開始",
        "author": "測試作者",
        "source_id": "primary_dead",
        "book_url": _u("primary-dead.invalid", "/book/1"),
    }

    t0 = time.perf_counter()
    try:
        sess = hub.open_online_session(tc_item, store)
        dt = time.perf_counter() - t0
        try:
            assert sess.metadata.source_id == "rescue_fast"
            assert len(sess.toc) == 2
            assert dt < 1.5, f"Parallel TOC rescue stalled on slow siblings ({dt:.2f}s)"
            with q_lock:
                assert "人間武聖：從拜入武館開始" in rescue_queries
                assert "人间武圣：从拜入武馆开始" in rescue_queries
        finally:
            sess.close()
    finally:
        release_stalls.set()


# ---------------------------------------------------------------------------
# 4. Bounded Parallel _alternative_engines_fn (never scans all 20/76 serially)
# ---------------------------------------------------------------------------


def test_alternative_engines_fn_bounded_parallel_with_20_slow_sources_and_tc_first_query(
    isolated_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, app_dir, _ = isolated_env
    monkeypatch.setattr(stream_mod, "resolve_and_cache_cover", lambda *a, **k: None)
    sources = [_make_source_cfg("primary_tc", "繁体主源", weight=99, latency_ms=50)]
    # 2 fast healthy mirrors + 20 slow/failing sources (total 23 sources)
    sources.append(_make_source_cfg("fast_bak_1", "快备源一", weight=95, latency_ms=70))
    sources.append(_make_source_cfg("fast_bak_2", "快备源二", weight=94, latency_ms=75))
    for i in range(1, 21):
        sources.append(_make_source_cfg(f"slow_s{i:02d}", f"慢源{i}", weight=90 - i, latency_ms=100 + i * 10))
    pool_path = tmp_path / "alt_sources.json"
    pool_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")

    release_slow = threading.Event()
    queried_hosts: set[str] = set()
    first_queries_by_host: dict[str, list[str]] = {}
    lock = threading.Lock()

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if host == "primary-tc.invalid":
            return (
                200,
                url,
                _html_toc("人間武聖：從拜入武館開始", "測試作者", [("第一章 開端", "/ch/1")]),
                {"content-type": "text/html; charset=utf-8"},
            )
        with lock:
            queried_hosts.add(host)
        if host.startswith("slow-s"):
            release_slow.wait(timeout=6.0)
            return 503, url, b"<html>503</html>", {"content-type": "text/html"}
        if host in ("fast-bak-1.invalid", "fast-bak-2.invalid"):
            if parts.path == "/search":
                kw = unquote((parse_qs(parts.query).get("q") or [""])[0])
                with lock:
                    first_queries_by_host.setdefault(host, []).append(kw)
                return (
                    200,
                    url,
                    _html_search([("人间武圣：从拜入武馆开始", "测试作者", "/b/ok")]),
                    {"content-type": "text/html; charset=utf-8"},
                )
            if parts.path == "/b/ok":
                return (
                    200,
                    url,
                    _html_toc("人间武圣：从拜入武馆开始", "测试作者", [("第一章 开端", "/ch/1")]),
                    {"content-type": "text/html; charset=utf-8"},
                )
        return 404, url, b"", {"content-type": "text/html"}

    hub = EbookHubService(
        builtin_sources_path=pool_path,
        app_dir_fn=lambda: app_dir,
        fetch_fn=_mock_fetch,
        include_public_providers=False,
    )
    item = {
        "title": "人間武聖：從拜入武館開始",
        "author": "測試作者",
        "source_id": "primary_tc",
        "book_url": _u("primary-tc.invalid", "/book/1"),
    }

    try:
        sess = hub.open_online_session(item, store)
        try:
            alt_fn = sess._alternative_engines_fn
            assert callable(alt_fn)
            t0 = time.perf_counter()
            backups = alt_fn()
            dt = time.perf_counter() - t0
            assert len(backups) == 2
            assert dt < 1.5, f"_alternative_engines_fn took {dt:.2f}s (expected fast early exit)"
            with lock:
                # Top-8 cap means at most 8 discovery sources can ever be touched (never all 22!)
                assert len(queried_hosts) <= 8
                # Traditional title queries folded Simplified Chinese FIRST
                for host in ("fast-bak-1.invalid", "fast-bak-2.invalid"):
                    assert first_queries_by_host[host][0] == "人间武圣：从拜入武馆开始"
        finally:
            sess.close()
    finally:
        release_slow.set()


def test_alternative_engines_fn_strict_live_budget_when_all_20_sources_hang(
    isolated_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, app_dir, _ = isolated_env
    sources = [_make_source_cfg("primary_ok", "健康主源", weight=99, latency_ms=50)]
    for i in range(1, 21):
        sources.append(_make_source_cfg(f"hang_{i:02d}", f"挂起源{i}", weight=90 - i, latency_ms=80 + i * 5))
    pool_path = tmp_path / "hang20.json"
    pool_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")

    # Simulate live mode (no PYTEST_CURRENT_TEST, fetch_fn=None) while stubbing engine instances
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(stream_mod, "resolve_and_cache_cover", lambda *a, **k: None)

    release_hang = threading.Event()
    probed_sids: list[str] = []
    probe_lock = threading.Lock()

    class _FakeEngine:
        def __init__(self, sid: str) -> None:
            self.source_id = sid
            self.source_name = sid

        def fetch_book_info_and_toc(self, url: str, fallback_hit=None, cancel=None, timeout: float = 15.0):
            _ = (url, fallback_hit, cancel, timeout)
            if self.source_id == "primary_ok":
                return (
                    BookMetadata(title="星河长夜", authors=("作者",), source_id=self.source_id),
                    [LegadoChapterRef(index=0, title="第一章", url=_u("primary-ok.invalid", "/c/1"))],
                )
            release_hang.wait(timeout=10.0)
            return BookMetadata(title="星河长夜"), []

        def search(self, keyword: str, page: int = 1, cancel=None, timeout: float = 6.0):
            _ = (keyword, page, timeout)
            with probe_lock:
                probed_sids.append(self.source_id)
            # Wait until cancel or release_hang (simulating stalled remote sites)
            for _ in range(100):
                if (cancel and cancel()) or release_hang.is_set():
                    raise InterruptedError("cancelled")
                time.sleep(0.05)
            return []

    hub = EbookHubService(
        builtin_sources_path=pool_path,
        app_dir_fn=lambda: app_dir,
        fetch_fn=None,
        provider_fetch=None,
        include_public_providers=False,
    )
    monkeypatch.setattr(
        hub,
        "_make_interactive_legado_engine",
        lambda cfg, **kwargs: _FakeEngine(cfg["source_id"]),
    )

    try:
        sess = hub.open_online_session(
            {
                "title": "星河长夜",
                "author": "作者",
                "source_id": "primary_ok",
                "book_url": _u("primary-ok.invalid", "/b/1"),
            },
            store,
        )
        try:
            t0 = time.perf_counter()
            backups = sess._alternative_engines_fn()
            dt = time.perf_counter() - t0
            assert backups == []
            assert dt < 4.0, f"Live _alternative_engines_fn exceeded bounded 2.5s budget ({dt:.2f}s)"
            with probe_lock:
                assert len(probed_sids) <= 8, f"Expected <= 8 sources probed, got {len(probed_sids)}"
        finally:
            sess.close()
    finally:
        release_hang.set()


# ---------------------------------------------------------------------------
# 5. Clean Cancellation (pre-cancelled & mid-flight rescue cancellation)
# ---------------------------------------------------------------------------


def test_open_online_session_cancel_pre_and_mid_flight(
    isolated_env,
    tmp_path: Path,
) -> None:
    store, app_dir, _ = isolated_env
    sources = [
        _make_source_cfg("dead_p", "失败主源", weight=99, latency_ms=50),
        _make_source_cfg("slow_r1", "慢救援一", weight=90, latency_ms=80),
        _make_source_cfg("slow_r2", "慢救援二", weight=89, latency_ms=90),
    ]
    pool_path = tmp_path / "cancel_sources.json"
    pool_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")

    fetch_count = {"n": 0}
    rescue_started = threading.Event()
    release_all = threading.Event()

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        fetch_count["n"] += 1
        host = (urlsplit(url).hostname or "").lower()
        if host == "dead-p.invalid":
            return 404, url, b"<html>404</html>", {"content-type": "text/html"}
        rescue_started.set()
        release_all.wait(timeout=6.0)
        return 200, url, _html_search([]), {"content-type": "text/html"}

    hub = EbookHubService(
        builtin_sources_path=pool_path,
        app_dir_fn=lambda: app_dir,
        fetch_fn=_mock_fetch,
        include_public_providers=False,
    )
    item = {
        "title": "取消测试书",
        "author": "作者",
        "source_id": "dead_p",
        "book_url": _u("dead-p.invalid", "/b/1"),
    }

    # Case A: Pre-cancelled callable raises InterruptedError immediately with zero network fetches
    with pytest.raises(InterruptedError):
        hub.open_online_session(item, store, cancel=lambda: True)
    assert fetch_count["n"] == 0
    assert hub.is_source_in_cooldown("dead_p") is False

    # Case B: Mid-flight cancel event interrupts stalled parallel rescue promptly
    cancel_ev = threading.Event()

    def _trigger_cancel() -> None:
        if rescue_started.wait(timeout=2.0):
            time.sleep(0.05)
            cancel_ev.set()

    canceller = threading.Thread(target=_trigger_cancel, daemon=True)
    canceller.start()
    t0 = time.perf_counter()
    try:
        with pytest.raises(InterruptedError):
            hub.open_online_session(item, store, cancel=cancel_ev)
        dt = time.perf_counter() - t0
        assert dt < 1.2, f"Cancelled open_online_session stalled for {dt:.2f}s"
    finally:
        release_all.set()
        canceller.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 6. Cover Enrichment: Synchronous in Non-Live Mode vs Async Daemon in Live Mode
#    + Live Engine Probe _fetch_fn Detachment + download_public_ebook Timeout
# ---------------------------------------------------------------------------


def test_cover_enrichment_sync_in_mocked_mode_and_nonblocking_in_live_mode(
    isolated_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, app_dir, _ = isolated_env
    sources = [_make_source_cfg("cov_src", "封面测试源", weight=90, latency_ms=60)]
    pool_path = tmp_path / "cov_src.json"
    pool_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")

    # Part A: Non-live mocked mode runs resolve_and_cache_cover synchronously before returning
    sync_events: list[str] = []

    def _fake_cover_sync(*args, **kwargs):
        _ = (args, kwargs)
        time.sleep(0.05)
        sync_events.append("cover_done")
        return None

    monkeypatch.setattr(stream_mod, "resolve_and_cache_cover", _fake_cover_sync)

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        return (
            200,
            url,
            _html_toc("封面同步书", "作者", [("第一章", "/ch/1")]),
            {"content-type": "text/html; charset=utf-8"},
        )

    hub_mock = EbookHubService(
        builtin_sources_path=pool_path,
        app_dir_fn=lambda: app_dir,
        fetch_fn=_mock_fetch,
        include_public_providers=False,
    )
    sess_mock = hub_mock.open_online_session(
        {
            "title": "封面同步书",
            "author": "作者",
            "source_id": "cov_src",
            "book_url": _u("cov-src.invalid", "/b/1"),
        },
        store,
    )
    try:
        assert sync_events == ["cover_done"], "Non-live mode must keep cover enrichment synchronous"
    finally:
        sess_mock.close()

    # Part B: Live mode dispatches cover enrichment on daemon thread & detaches transient probe _fetch_fn
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    bg_started = threading.Event()
    bg_finished = threading.Event()
    bg_thread_info: dict[str, Any] = {}

    def _fake_cover_live(*args, **kwargs):
        _ = (args, kwargs)
        cur = threading.current_thread()
        bg_thread_info["name"] = cur.name
        bg_thread_info["daemon"] = cur.daemon
        bg_started.set()
        time.sleep(0.45)
        bg_finished.set()
        return None

    monkeypatch.setattr(stream_mod, "resolve_and_cache_cover", _fake_cover_live)

    interactive_kwargs_seen: list[dict[str, Any]] = []
    toc_timeouts_seen: list[float] = []

    hub_live = EbookHubService(
        builtin_sources_path=pool_path,
        app_dir_fn=lambda: app_dir,
        fetch_fn=None,
        provider_fetch=None,
        include_public_providers=False,
    )

    def _spy_make_interactive(cfg, **kwargs):
        interactive_kwargs_seen.append(dict(kwargs))
        eng = LegadoSourceEngine(cfg, fetch_fn=None)
        # Simulate _make_interactive_legado_engine attaching a transient probe _fetch_fn
        eng._fetch_fn = lambda url, m, h, b, to, p: (
            toc_timeouts_seen.append(float(to)) or True,
            200,
            url,
            _html_toc("封面异步书", "作者", [("第一章", "/ch/1")]),
            {"content-type": "text/html; charset=utf-8"},
        )[1:]
        return eng

    monkeypatch.setattr(hub_live, "_make_interactive_legado_engine", _spy_make_interactive)

    t0 = time.perf_counter()
    sess_live = hub_live.open_online_session(
        {
            "title": "封面异步书",
            "author": "作者",
            "source_id": "cov_src",
            "book_url": _u("cov-src.invalid", "/b/1"),
        },
        store,
    )
    open_dt = time.perf_counter() - t0
    try:
        assert open_dt < 0.30, f"Live open_online_session blocked on cover enrichment ({open_dt:.2f}s)"
        assert interactive_kwargs_seen, "Live mode must construct engine via _make_interactive_legado_engine"
        assert interactive_kwargs_seen[0]["connect_timeout"] == pytest.approx(1.4)
        assert interactive_kwargs_seen[0]["read_timeout"] == pytest.approx(3.0)
        assert toc_timeouts_seen and toc_timeouts_seen[0] == pytest.approx(3.6)
        # Long-lived session engine must have transient probe _fetch_fn cleared so future chapter reads don't expire!
        assert getattr(sess_live.engine, "_fetch_fn", "sentinel") is None
        assert bg_started.wait(timeout=1.5), "Background cover thread did not start"
        assert bg_thread_info.get("name") == "ebook-cover-enrich"
        assert bg_thread_info.get("daemon") is True
        assert bg_finished.wait(timeout=2.0)
    finally:
        sess_live.close()


def test_download_public_ebook_bounds_detail_timeout_in_live_vs_mocked_mode(
    isolated_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, app_dir, _ = isolated_env
    seen_timeouts: list[float] = []

    class _StubProvider:
        info = type("Info", (), {"homepage": _u("pub.invalid")})()

        def detail(self, cat_item, *, cancel=None, timeout: float = 15.0, proxy=None):
            _ = (cat_item, cancel, proxy)
            seen_timeouts.append(float(timeout))
            return [
                DownloadOption(
                    provider_id="stub_pub",
                    item_id="b1",
                    option_id="opt1",
                    title="EPUB",
                    format="epub",
                    availability="public",
                    url=_u("pub.invalid", "/book.epub"),
                    source_url=_u("pub.invalid", "/book"),
                )
            ]

    monkeypatch.setattr(
        stream_mod,
        "download_whole_file_book",
        lambda url, meta, st, **kw: ("book-1", tmp_path / "book.epub"),
    )

    hub = EbookHubService(
        builtin_sources_path=tmp_path / "empty.json",
        app_dir_fn=lambda: app_dir,
        fetch_fn=None,
        provider_fetch=None,
        include_public_providers=False,
    )
    hub._public_providers["stub_pub"] = _StubProvider()
    item = {
        "source_id": "stub_pub",
        "source_name": "测试公版源",
        "title": "公版测试书",
        "authors": ["作者"],
        "book_url": _u("pub.invalid", "/book"),
        "catalog_item": CatalogItem(
            provider_id="stub_pub",
            item_id="b1",
            kind="ebooks",
            title="公版测试书",
            creators=("作者",),
            source_url=_u("pub.invalid", "/book"),
        ).to_dict(),
    }

    # Non-live (PYTEST_CURRENT_TEST present): timeout == 15.0
    hub.download_public_ebook(item, store)
    assert seen_timeouts[-1] == pytest.approx(15.0)

    # Live (PYTEST_CURRENT_TEST cleared, fetch_fn=None, provider_fetch=None): timeout == 6.0
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    hub.download_public_ebook(item, store)
    assert seen_timeouts[-1] == pytest.approx(6.0)


def test_alternative_engines_fn_resolves_prematched_hits_in_parallel_and_skips_failed_primary(
    isolated_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, app_dir, _ = isolated_env
    monkeypatch.setattr(stream_mod, "resolve_and_cache_cover", lambda *a, **k: None)
    sources = [
        _make_source_cfg("dead_main", "失效主源", weight=99, latency_ms=50),
        _make_source_cfg("ok_main", "接管主源", weight=95, latency_ms=60),
        _make_source_cfg("pre_hang", "挂起备源", weight=94, latency_ms=70),
        _make_source_cfg("pre_fast_1", "快备源一", weight=93, latency_ms=75),
        _make_source_cfg("pre_fast_2", "快备源二", weight=92, latency_ms=80),
        _make_source_cfg("pre_fast_3", "快备源三", weight=91, latency_ms=85),
    ]
    pool_path = tmp_path / "pre_alt.json"
    pool_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")

    release_hang = threading.Event()
    dead_hits = {"n": 0}

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        host = (urlsplit(url).hostname or "").lower()
        if host == "dead-main.invalid":
            dead_hits["n"] += 1
            return 404, url, b"<html>404</html>", {"content-type": "text/html"}
        if host == "pre-hang.invalid":
            release_hang.wait(timeout=6.0)
            return 504, url, b"", {"content-type": "text/html"}
        return (
            200,
            url,
            _html_toc("并发备源书", "作者", [("第一章", "/ch/1")]),
            {"content-type": "text/html; charset=utf-8"},
        )

    hub = EbookHubService(
        builtin_sources_path=pool_path,
        app_dir_fn=lambda: app_dir,
        fetch_fn=_mock_fetch,
        include_public_providers=False,
    )
    item = {
        "title": "并发备源书",
        "author": "作者",
        "source_id": "dead_main",
        "book_url": _u("dead-main.invalid", "/b/1"),
        "alternative_hits": [
            {"title": "并发备源书", "author": "作者", "source_id": "ok_main", "book_url": _u("ok-main.invalid", "/b/1")},
            {"title": "并发备源书", "author": "作者", "source_id": "pre_hang", "book_url": _u("pre-hang.invalid", "/b/1")},
            {"title": "并发备源书", "author": "作者", "source_id": "pre_fast_1", "book_url": _u("pre-fast-1.invalid", "/b/1")},
            {"title": "并发备源书", "author": "作者", "source_id": "pre_fast_2", "book_url": _u("pre-fast-2.invalid", "/b/1")},
            {"title": "并发备源书", "author": "作者", "source_id": "pre_fast_3", "book_url": _u("pre-fast-3.invalid", "/b/1")},
        ],
    }

    try:
        sess = hub.open_online_session(item, store)
        try:
            assert sess.metadata.source_id == "ok_main"
            dead_before = dead_hits["n"]
            t0 = time.perf_counter()
            backups = sess._alternative_engines_fn()
            dt = time.perf_counter() - t0
            assert len(backups) == 3
            assert dt < 1.5, f"Parallel pre-matched backup resolution stalled ({dt:.2f}s)"
            # Already-failed dead_main was NOT re-queried by _alternative_engines_fn
            assert dead_hits["n"] == dead_before
        finally:
            sess.close()
    finally:
        release_hang.set()

