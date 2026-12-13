"""Regression & verification suite for v1.0.9 Ebook fast search, SWR cache, shimmer UI & QThread safety.

Covers:
(a) 20 slow/hanging mock sources + 3 fast sources in EbookHubService.search_all(..., fast_budget_s=0.6):
    returns and streams fast hits in < 1.0s without blocking on stragglers, penalizes stragglers in
    _source_latency_ema so fast sources execute first on subsequent calls, and never drops built-in sources.
(b) EbookHubService.browse_category SWR disk cache (ebook_discover_cache.json) atomic roundtrip,
    zero tokens/credentials persisted, warm load < 50ms, and < 1.0s bounded budget under hanging sources.
(c) EbookDiscoverSection animated ShimmerSkeleton during loading (0 idle CPU after hide),
    progressive on_partial streaming with live status ("正在检索书源… 已响应 X/Y · 已找到 N 本"),
    strict 5-tuple stale-generation rejection, and warm SWR cache instant render.
(d) AST verification of zero parented FnWorker(..., self) calls in page_ebook.py / ebook_widgets.py /
    ebook_export_dialog.py, zero blocking .wait() teardown in ebook_export_dialog.py, plus rapid
    close/destroy stress tests on AsyncCoverPool, EbookExportDialog, and EbookHubPage.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QVariantAnimation
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QApplication

from cozone.core import ebook_store as ebook_store_mod
from cozone.core import search_history_store, settings as settings_mod
from cozone.core.ebook_ast import BookDocument, BookMetadata, ChapterNode, STANDARD_CATEGORIES
from cozone.core.ebook_hub import DISCOVER_CACHE_FILENAME, EbookHubService
from cozone.core.ebook_store import EbookStore
from cozone.core.search_history_store import SearchHistoryStore
from cozone.gui.studio import motion as motion_mod
from cozone.gui.studio.ebook_discover_section import EbookDiscoverSection
from cozone.gui.studio.ebook_export_dialog import EbookExportDialog
from cozone.gui.studio.ebook_widgets import AsyncCoverPool
from cozone.gui.studio.motion import ShimmerSkeleton
from cozone.gui.studio.page_ebook import EbookHubPage
from cozone.gui.studio.theme import studio_theme

REPO_ROOT = Path(__file__).resolve().parents[1]


def _u(host_stem: str, rel_path: str = "") -> str:
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean_rel = rel_path.lstrip("/")
    base = f"{scheme}{sep}{host_stem}.invalid"
    return f"{base}/{clean_rel}" if clean_rel else base


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    for name in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf"):
        font_path = Path("C:/Windows/Fonts") / name
        if font_path.exists():
            QFontDatabase.addApplicationFont(str(font_path))
    return app


def _flush_qt(qapp: QApplication, rounds: int = 5) -> None:
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _wait_until(
    qapp: QApplication,
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 5.0,
    desc: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _flush_qt(qapp, rounds=2)
        if predicate():
            return
        time.sleep(0.015)
    _flush_qt(qapp, rounds=4)
    assert predicate(), f"Timed out waiting for {desc}"


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_root = tmp_path / "app_dir"
    cache_root = tmp_path / "cache_dir"
    dl_root = tmp_path / "dl_dir"
    for d in (app_root, cache_root, dl_root):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(settings_mod, "cache_dir", lambda: cache_root)
    monkeypatch.setattr(settings_mod, "default_download_dir", lambda: dl_root)
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    isolated_hist = SearchHistoryStore(base_dir=app_root)
    monkeypatch.setattr(search_history_store, "_SHARED_STORE", isolated_hist)

    store = EbookStore(base_dir=app_root)
    pool = AsyncCoverPool(max_workers=2)
    try:
        yield store, pool, app_root, cache_root
    finally:
        pool.shutdown()
        store.close()
        ebook_store_mod._close_all_ebook_stores()


def _make_legado_source(sid: str, name: str, *, weight: int = 60, latency_ms: int | None = None) -> dict[str, Any]:
    base = _u(sid.replace("_", "-"))
    entry: dict[str, Any] = {
        "source_id": sid,
        "bookSourceName": name,
        "bookSourceGroup": "测试书源",
        "bookSourceUrl": base,
        "enabled": True,
        "weight": weight,
        "searchUrl": "/search?q={{key}}&page={{page}}",
        "categories": [
            {"name": "科幻悬疑", "standard_cat": "kehuan", "url": f"{base}/cat/kehuan"},
            {"name": "古典名著", "standard_cat": "classic", "url": f"{base}/cat/classic"},
        ],
        "ruleSearch": {
            "bookList": "@css:div.book",
            "name": "@css:a.title@text",
            "author": "@css:span.author@text",
            "bookUrl": "@css:a.title@href",
            "intro": "@css:p.intro@text",
        },
        "ruleExplore": {
            "bookList": "@css:div.book",
            "name": "@css:a.title@text",
            "author": "@css:span.author@text",
            "bookUrl": "@css:a.title@href",
            "intro": "@css:p.intro@text",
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
    if latency_ms is not None:
        entry["latency_ms"] = latency_ms
    return entry


def _html_books(books: list[tuple[str, str, str]]) -> bytes:
    rows = []
    for title, author, href in books:
        rows.append(
            f"<div class='book'><a class='title' href='{href}'>{title}</a>"
            f"<span class='author'>{author}</span>"
            f"<p class='intro'>完整全本：{title}，作者{author}。</p></div>"
        )
    return ("<html><body>" + "".join(rows) + "</body></html>").encode("utf-8")


# ---------------------------------------------------------------------------
# (a) Bounded fast search under 20 hanging slow sources + 3 fast sources
# ---------------------------------------------------------------------------


def test_search_all_fast_budget_streams_fast_hits_without_blocking_on_20_stragglers(
    tmp_path: Path,
) -> None:
    sources: list[dict[str, Any]] = []
    for i in range(20):
        sources.append(_make_legado_source(f"slow_src_{i:02d}", f"慢源{i:02d}", weight=90 - i, latency_ms=500))
    for j in range(3):
        sources.append(_make_legado_source(f"fast_src_{j:02d}", f"快源{j:02d}", weight=70 - j, latency_ms=80))

    builtin_path = tmp_path / "builtin_sources.json"
    builtin_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")
    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True, exist_ok=True)

    release_slow = threading.Event()
    call_order: list[str] = []
    order_lock = threading.Lock()

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        with order_lock:
            call_order.append(url)
        if "slow-src-" in url:
            # Simulate severely slow/hanging remote hosts (10s unless released after test)
            release_slow.wait(timeout=10.0)
            return 200, url, _html_books([("迟到书目", "慢作者", "/book/late")]), {"content-type": "text/html"}
        tag = url.split("://", 1)[1].split(".", 1)[0]
        html = _html_books([
            (f"三体·{tag}卷一", "刘慈欣", f"/book/{tag}/1"),
            (f"三体·{tag}卷二", "刘慈欣", f"/book/{tag}/2"),
        ])
        time.sleep(0.03)
        return 200, url, html, {"content-type": "text/html; charset=utf-8"}

    hub = EbookHubService(
        builtin_sources_path=builtin_path,
        app_dir_fn=lambda: app_dir,
        fetch_fn=_mock_fetch,
        include_public_providers=False,
    )

    partials: list[tuple[float, int, int, int]] = []
    t0 = time.perf_counter()
    try:
        def _on_partial(items: list[dict], counts: dict[str, int], responded: int, total: int) -> None:
            _ = counts
            partials.append((time.perf_counter() - t0, len(items), responded, total))

        res = hub.search_all("三体", on_partial=_on_partial, fast_budget_s=0.6)
        elapsed = time.perf_counter() - t0

        assert elapsed < 1.0, f"search_all blocked on stragglers: {elapsed:.3f}s"
        assert len(res["items"]) == 6
        assert all("fast_src_" in it["source_id"] for it in res["items"])
        assert partials, "expected at least one progressive on_partial callback"
        first_dt, first_count, first_resp, first_tot = partials[0]
        assert first_dt < 0.55, f"first partial too slow: {first_dt:.3f}s"
        assert first_count >= 4
        assert first_resp >= 2 and first_tot == 23

        # Verify EMA latency recorded fast sources well below penalized stragglers
        fast_ema = hub._source_latency_ema.get("fast_src_00")
        assert fast_ema is not None and fast_ema < 500.0
        penalized_slows = [
            hub._source_latency_ema[f"slow_src_{i:02d}"]
            for i in range(20)
            if f"slow_src_{i:02d}" in hub._source_latency_ema
        ]
        assert penalized_slows and min(penalized_slows) >= 5000.0

        # Next search must rank fast sources ahead of penalized slow sources
        with order_lock:
            call_order.clear()
        res2 = hub.search_all("三体", fast_budget_s=0.35)
        assert len(res2["items"]) == 6
        with hub._lock:
            fast_key = hub._source_exec_sort_key_locked("fast_src_00", weight=70)
            slow_key = hub._source_exec_sort_key_locked("slow_src_00", weight=90)
        assert fast_key < slow_key, f"fast source should rank before penalized slow source: {fast_key} vs {slow_key}"
    finally:
        release_slow.set()


# ---------------------------------------------------------------------------
# (b) browse_category SWR disk cache roundtrip & < 1.0s bounded budget
# ---------------------------------------------------------------------------


def test_browse_category_swr_disk_cache_roundtrip_and_bounded_budget(tmp_path: Path) -> None:
    sources = [
        _make_legado_source("cat_fast_1", "迅捷书城", weight=95, latency_ms=60),
        _make_legado_source("cat_fast_2", "清风文库", weight=90, latency_ms=90),
        _make_legado_source("cat_slow_1", "超时书站1", weight=85, latency_ms=200),
        _make_legado_source("cat_slow_2", "超时书站2", weight=80, latency_ms=220),
        _make_legado_source("cat_slow_3", "超时书站3", weight=75, latency_ms=240),
    ]
    builtin_path = tmp_path / "builtin_cat.json"
    builtin_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")
    app_dir = tmp_path / "app_cat"
    app_dir.mkdir(parents=True, exist_ok=True)

    release_slow = threading.Event()
    fetch_calls = {"n": 0}

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        fetch_calls["n"] += 1
        if "cat-slow-" in url:
            release_slow.wait(timeout=10.0)
            return 200, url, _html_books([("超慢书籍", "慢作者", "/book/s")]), {"content-type": "text/html"}
        tag = "f1" if "cat-fast-1" in url else "f2"
        html = _html_books([
            (f"星际航路_{tag}", "林深", f"/book/{tag}/1"),
            (f"时间尽头_{tag}", "苏澄", f"/book/{tag}/2"),
        ])
        return 200, url, html, {"content-type": "text/html; charset=utf-8"}

    try:
        hub = EbookHubService(
            builtin_sources_path=builtin_path,
            app_dir_fn=lambda: app_dir,
            fetch_fn=_mock_fetch,
            include_public_providers=False,
        )

        # Cold browse with hanging stragglers finishes in < 1.0s under fast_budget_s=0.55
        t0 = time.perf_counter()
        cold_items = hub.browse_category("kehuan", max_sources=5, fast_budget_s=0.55)
        cold_dt = time.perf_counter() - t0
        assert cold_dt < 1.0, f"browse_category blocked on stragglers: {cold_dt:.3f}s"
        assert len(cold_items) == 4

        # Verify atomic SWR disk cache file exists & contains zero credentials/tokens
        cache_path = app_dir / DISCOVER_CACHE_FILENAME
        assert cache_path.is_file()
        raw_cache_text = cache_path.read_text(encoding="utf-8")
        assert "cookie" not in raw_cache_text.lower()
        assert "authorization" not in raw_cache_text.lower()
        assert "token" not in raw_cache_text.lower()
        parsed_cache = json.loads(raw_cache_text)
        assert parsed_cache["schema"] == "cozone.ebook-discover-cache.v1"
        assert "kehuan||1" in parsed_cache["entries"]

        # Warm browse on a brand new EbookHubService instance reads disk cache in < 50ms with zero fetches
        calls_before = fetch_calls["n"]
        hub2 = EbookHubService(
            builtin_sources_path=builtin_path,
            app_dir_fn=lambda: app_dir,
            fetch_fn=_mock_fetch,
            include_public_providers=False,
        )
        t1 = time.perf_counter()
        warm_items = hub2.browse_category("kehuan", max_sources=5, fast_budget_s=0.55)
        warm_dt = time.perf_counter() - t1
        assert warm_dt < 0.05, f"warm SWR cache read too slow: {warm_dt * 1000:.1f}ms"
        assert fetch_calls["n"] == calls_before
        assert [it["title"] for it in warm_items] == [it["title"] for it in cold_items]

        # Disabling a source filters its cards out of warm cache immediately
        hub2.set_source_enabled("cat_fast_1", False)
        filtered_cached = hub2.get_cached_category("kehuan")
        assert filtered_cached is not None
        assert all(it["source_id"] != "cat_fast_1" for it in filtered_cached)
    finally:
        release_slow.set()


# ---------------------------------------------------------------------------
# (c) EbookDiscoverSection animated ShimmerSkeleton & progressive on_partial streaming
# ---------------------------------------------------------------------------


class _StreamingDiscoverHub:
    """Controlled hub supporting progressive on_partial, barriers, and warm cache."""

    def __init__(self) -> None:
        self.search_started: dict[str, threading.Event] = {}
        self.search_gate: dict[str, threading.Event] = {}
        self.partial_emitted: dict[str, threading.Event] = {}
        self.cached_categories: dict[str, list[dict[str, Any]]] = {}
        self.browse_started: dict[str, threading.Event] = {}
        self.browse_gate: dict[str, threading.Event] = {}
        self._sources = [
            {"source_id": "src_fast", "name": "青松书院", "group": "精选全本", "kind": "legado", "enabled": True, "weight": 95},
            {"source_id": "src_slow", "name": "星河阁", "group": "精选全本", "kind": "legado", "enabled": True, "weight": 85},
        ]

    def list_categories(self) -> list[tuple[str, str]]:
        return list(STANDARD_CATEGORIES)

    def list_sources(self) -> list[dict[str, Any]]:
        return [dict(s) for s in self._sources]

    def get_cached_category(self, category_key: str = "all", *, source_id: str = "", page: int = 1) -> list[dict[str, Any]] | None:
        key = f"{category_key}|{source_id}|{page}"
        items = self.cached_categories.get(key)
        return [dict(it) for it in items] if items else None

    @staticmethod
    def _card(sid: str, sname: str, title: str, author: str) -> dict[str, Any]:
        return {
            "book_id": f"{sid}_{title}",
            "title": title,
            "author": author,
            "category": "科幻悬疑",
            "category_key": "kehuan",
            "source_id": sid,
            "source_name": sname,
            "book_url": _u(sid.replace("_", "-"), f"book/{title}"),
            "intro": f"{sname} 提供的《{title}》精校全本目录与正文。",
            "formats": ["在线全本", "EPUB"],
            "total_chapters": 80,
            "kind": "legado",
        }

    def browse_category(
        self,
        category_key: str = "all",
        *,
        source_id: str = "",
        page: int = 1,
        max_sources: int = 8,
        cancel=None,
        on_partial=None,
        use_cache: bool = True,
    ) -> list[dict[str, Any]]:
        _ = (max_sources, use_cache)
        tag = f"{category_key}|{source_id}|{page}"
        if tag in self.browse_started:
            self.browse_started[tag].set()
        if tag in self.browse_gate:
            deadline = time.monotonic() + 5.0
            while not self.browse_gate[tag].is_set() and time.monotonic() < deadline:
                if cancel is not None and cancel():
                    return []
                self.browse_gate[tag].wait(timeout=0.02)
        sid = source_id or "src_fast"
        items = [self._card(sid, "青松书院", f"最新刷新-{category_key}", "林青")]
        if on_partial is not None and not (cancel and cancel()):
            on_partial(items, {sid: 1}, 1, 2)
        return items

    def search_all(
        self,
        query: str,
        *,
        source_id: str = "",
        page: int = 1,
        max_workers: int = 24,
        cancel=None,
        on_partial=None,
    ) -> dict[str, Any]:
        _ = max_workers
        tag = f"{query}|{source_id}|{page}"
        if tag in self.search_started:
            self.search_started[tag].set()

        # First emit partial fast result before gating
        sid_fast = source_id or "src_fast"
        first_cards = [
            self._card(sid_fast, "青松书院", f"{query}·首波精校", "刘慈欣"),
            self._card(sid_fast, "青松书院", f"{query}·首波典藏", "刘慈欣"),
        ]
        if on_partial is not None and not (cancel and cancel()):
            on_partial(first_cards, {sid_fast: 2}, 1, 4)
            if tag in self.partial_emitted:
                self.partial_emitted[tag].set()

        if tag in self.search_gate:
            deadline = time.monotonic() + 5.0
            while not self.search_gate[tag].is_set() and time.monotonic() < deadline:
                if cancel is not None and cancel():
                    return {"items": [], "source_counts": {}}
                self.search_gate[tag].wait(timeout=0.02)

        all_cards = list(first_cards)
        if not source_id:
            all_cards.append(self._card("src_slow", "星河阁", f"{query}·次波补充", "陈墨"))
            return {"items": all_cards, "source_counts": {"src_fast": 2, "src_slow": 1}}
        return {"items": all_cards, "source_counts": {source_id: 2}}


def test_discover_section_animated_shimmer_progressive_stream_and_stale_guard(
    qapp: QApplication,
    isolated_env,
) -> None:
    store, pool, _, _ = isolated_env
    hub = _StreamingDiscoverHub()

    tag_cat = "kehuan||1"
    hub.browse_started[tag_cat] = threading.Event()
    hub.browse_gate[tag_cat] = threading.Event()

    tag_search = "三体||1"
    hub.search_started[tag_search] = threading.Event()
    hub.search_gate[tag_search] = threading.Event()
    hub.partial_emitted[tag_search] = threading.Event()

    studio_theme.apply("obsidian", app=qapp, reduced_motion=False, motion_feel="fluid")
    motion_mod.set_force_motion_for_tests(True)
    sec = EbookDiscoverSection(hub=hub, store=store, cover_pool=pool)  # type: ignore[arg-type]
    sec.resize(1120, 720)
    sec.show()
    _flush_qt(qapp, rounds=5)

    try:
        # 1. Cold category load immediately shows animated ShimmerSkeleton inside content_stack
        sec.load_category("kehuan")
        assert hub.browse_started[tag_cat].wait(timeout=3.0)
        _flush_qt(qapp, rounds=4)

        assert isinstance(sec.loading_skeleton, ShimmerSkeleton)
        assert sec.content_stack.currentWidget() is sec.loading_skeleton
        assert sec.loading_skeleton.isVisible() is True
        assert sec.loading_skeleton._anim.state() == QVariantAnimation.Running

        # 2. Supersede with streaming search -> partial results arrive BEFORE final completion
        sec.run_search("三体")
        assert hub.search_started[tag_search].wait(timeout=3.0)
        assert hub.partial_emitted[tag_search].wait(timeout=3.0)
        _wait_until(qapp, lambda: len(sec.result_cards()) == 2, desc="progressive partial cards rendered")

        # ShimmerSkeleton must be hidden & stopped (0% idle CPU) once cards stream in
        assert sec.content_stack.currentWidget() is sec.scroll_area
        assert sec.loading_skeleton.isVisible() is False
        assert sec.loading_skeleton._anim.state() != QVariantAnimation.Running
        assert "正在检索书源… 已响应 1/4 · 已找到 2 本" in sec.status_label.text()

        # Inject stale/mismatched partial payloads -> MUST be strictly rejected!
        cur_gen = sec.current_request_key()[0]
        poison = [hub._card("src_slow", "星河阁", "陈旧毒卡", "毒作者")]
        for bad_key in (
            (cur_gen - 1, "", "", "三体", 1),
            (cur_gen, "src_slow", "", "三体", 1),
            (cur_gen, "", "kehuan", "三体", 1),
            (cur_gen, "", "", "流浪地球", 1),
            (cur_gen, "", "", "三体", 2),
        ):
            sec._on_partial_results(bad_key, "search", poison, {"src_slow": 1}, 2, 4)
        assert all("陈旧毒卡" not in it["title"] for it in sec.result_items())

        # Release search gate -> final 3rd card arrives cleanly
        hub.search_gate[tag_search].set()
        hub.browse_gate[tag_cat].set()
        _wait_until(qapp, lambda: len(sec.result_cards()) == 3, desc="final search cards rendered")
        assert all("最新刷新" not in it["title"] for it in sec.result_items())

        # 3. Warm SWR cache renders cards immediately (< 50ms) without showing skeleton
        hub.cached_categories["classic||1"] = [
            hub._card("src_fast", "青松书院", "红楼梦·缓存秒显", "曹雪芹"),
        ]
        tag_cls = "classic||1"
        hub.browse_started[tag_cls] = threading.Event()
        hub.browse_gate[tag_cls] = threading.Event()
        t_warm = time.perf_counter()
        sec.load_category("classic")
        warm_ui_dt = time.perf_counter() - t_warm
        assert warm_ui_dt < 0.05
        assert sec.content_stack.currentWidget() is sec.scroll_area
        assert len(sec.result_cards()) == 1
        assert sec.result_items()[0]["title"] == "红楼梦·缓存秒显"

        # Silent background refresh updates the card once it completes
        assert hub.browse_started[tag_cls].wait(timeout=3.0)
        hub.browse_gate[tag_cls].set()
        _wait_until(
            qapp,
            lambda: sec.result_items() and sec.result_items()[0]["title"] == "最新刷新-classic",
            desc="silent background SWR refresh",
        )
    finally:
        motion_mod.set_force_motion_for_tests(False)
        studio_theme.apply("obsidian", app=qapp, reduced_motion=True, motion_feel="reduced")
        hub.browse_gate.get(tag_cat, threading.Event()).set()
        hub.search_gate.get(tag_search, threading.Event()).set()
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


# ---------------------------------------------------------------------------
# (d) Zero parented FnWorker AST guard + rapid close/destroy QThread stress test
# ---------------------------------------------------------------------------


def test_ast_zero_parented_fnworkers_and_zero_blocking_wait_teardown() -> None:
    targets = [
        REPO_ROOT / "cozone" / "gui" / "studio" / "page_ebook.py",
        REPO_ROOT / "cozone" / "gui" / "studio" / "ebook_widgets.py",
        REPO_ROOT / "cozone" / "gui" / "studio" / "ebook_export_dialog.py",
        REPO_ROOT / "cozone" / "gui" / "studio" / "ebook_discover_section.py",
    ]
    violations: list[str] = []
    fnworker_count = 0

    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func_name = node.func.id if isinstance(node.func, ast.Name) else (
                node.func.attr if isinstance(node.func, ast.Attribute) else ""
            )
            if func_name != "FnWorker":
                continue
            fnworker_count += 1
            # Check positional parent arg (2nd arg)
            if len(node.args) >= 2:
                arg2 = node.args[1]
                if not (isinstance(arg2, ast.Constant) and arg2.value is None):
                    violations.append(f"{path.name}:{node.lineno}: positional parent={ast.unparse(arg2)}")
            # Check keyword parent arg
            for kw in node.keywords:
                if kw.arg == "parent":
                    if not (isinstance(kw.value, ast.Constant) and kw.value.value is None):
                        violations.append(f"{path.name}:{node.lineno}: keyword parent={ast.unparse(kw.value)}")

    assert fnworker_count >= 12, f"Expected >= 12 FnWorker calls across ebook studio modules, found {fnworker_count}"
    assert not violations, "Parented FnWorker calls found:\n" + "\n".join(violations)

    # Also verify ebook_export_dialog.py never calls blocking .wait(...) in reject/closeEvent
    exp_tree = ast.parse((REPO_ROOT / "cozone" / "gui" / "studio" / "ebook_export_dialog.py").read_text(encoding="utf-8-sig"))
    for node in ast.walk(exp_tree):
        if isinstance(node, ast.FunctionDef) and node.name in ("reject", "closeEvent", "shutdown"):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "wait":
                    pytest.fail(f"Blocking .wait() found in EbookExportDialog.{node.name} at line {sub.lineno}")


def test_rapid_close_destroy_stress_with_inflight_workers_zero_qthread_abort(
    qapp: QApplication,
    isolated_env,
) -> None:
    store, _, app_root, _ = isolated_env
    gate = threading.Event()
    started = threading.Event()

    class _SlowStressHub:
        def list_categories(self):
            return list(STANDARD_CATEGORIES)

        def list_sources(self):
            return [
                {
                    "source_id": "slow_probe",
                    "name": "压测书源",
                    "group": "测试",
                    "kind": "legado",
                    "enabled": True,
                    "weight": 80,
                }
            ]

        def probe_sources_health(self, source_ids=None, *, max_workers=12, cancel=None):
            _ = (source_ids, max_workers)
            started.set()
            deadline = time.monotonic() + 3.0
            while not gate.is_set() and time.monotonic() < deadline:
                if cancel is not None and cancel():
                    break
                gate.wait(timeout=0.02)
            return {}

    # 1. Rapid close/destroy stress on AsyncCoverPool with inflight cover worker
    cover_started = threading.Event()

    def _slow_finder(*_a, **_kw):
        cover_started.set()
        gate.wait(timeout=3.0)
        return b""

    for idx in range(4):
        cover_started.clear()
        pool = AsyncCoverPool(max_workers=2)
        from cozone.gui.studio.ebook_widgets import EbookCoverWidget

        cov = EbookCoverWidget()
        pool.bind_widget(
            cov,
            {"book_id": f"stress_cov_{idx}", "title": "压测封面", "author": "作者", "cover_url": ""},
            fallback_cover_finder=_slow_finder,
        )
        assert cover_started.wait(timeout=3.0)
        assert len(pool._inflight) == 1
        if idx % 2 == 0:
            pool.shutdown()
        cov.deleteLater()
        pool.deleteLater()
        _flush_qt(qapp, rounds=4)

    # 2. Rapid close/destroy stress on EbookHubPage with inflight probe worker (with & without shutdown)
    for idx in range(3):
        started.clear()
        page = EbookHubPage(store=store, hub=_SlowStressHub())  # type: ignore[arg-type]
        page.probe_sources_health()
        assert started.wait(timeout=3.0)
        assert len(page._active_workers) >= 1
        if idx % 2 == 0:
            page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp, rounds=4)

    # 3. Rapid reject/closeEvent stress on EbookExportDialog while export worker is active
    doc = BookDocument(
        metadata=BookMetadata(title="导出压测书", authors=("测试作者",), book_id="stress_exp_1"),
        chapters=[ChapterNode(index=0, title="第一章", content_text="压测正文。" * 40)],
    )
    dlg = EbookExportDialog([doc], store=store, output_dir=app_root / "exp_out", initial_format="txt")
    t_close = time.perf_counter()
    dlg.start_export()
    _flush_qt(qapp, rounds=1)
    dlg.reject()
    close_dt = time.perf_counter() - t_close
    assert close_dt < 0.5, f"EbookExportDialog.reject() blocked teardown: {close_dt:.3f}s"
    dlg.deleteLater()
    _flush_qt(qapp, rounds=4)

    gate.set()
    _flush_qt(qapp, rounds=4)
