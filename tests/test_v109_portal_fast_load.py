"""COZONE v1.0.9 Portal Fast Load & ShimmerSkeleton offline gate tests.

Strictly 100% offline: zero real network egress, isolated tmp_path environments,
RAM-only portal SWR cache invariants (zero disk cache writes), and deterministic teardown.
"""
from __future__ import annotations

import os
from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

from cozone.core import settings, vhub_registry
from cozone.core.cinema_models import CinemaItem
from cozone.core.comic_models import Chapter, ChapterPage, ComicDetail, ComicItem, ComicPage, PageRef
from cozone.core.comic_store import ComicStore
from cozone.core.javdb_models import JavdbCatalogResult, JavdbPageState
from cozone.core.vhub_models import VhubCatalogPage, VhubCategory, VhubSiteAdapter, VhubVideoItem
from cozone.gui.studio import comic_section as cs_mod
from cozone.gui.studio import javdb_cinema_stage as jcs_mod
from cozone.gui.studio import javdb_web_bridge as jwb_mod
from cozone.gui.studio import javdb_workspace as jws_mod
from cozone.gui.studio import vhub_browser as vb_mod
from cozone.gui.studio import vhub_section as vs_mod
from cozone.gui.studio.motion import ShimmerSkeleton, set_force_motion_for_tests
from cozone.gui.studio.theme import studio_theme


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, pred, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(pred())


@pytest.fixture(autouse=True)
def _offline_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_root = tmp_path / "app"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for d in (app_root, appdata, localappdata, home, temp):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(vhub_registry, "app_dir", lambda: app_root)

    def _deny_socket(*args: Any, **kwargs: Any):
        raise AssertionError(f"Offline test attempted real network egress: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _deny_socket)

    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    set_force_motion_for_tests(False)
    try:
        yield app_root
    finally:
        set_force_motion_for_tests(False)
        studio_theme.apply(prev_theme, reduced_motion=prev_reduced)
        vhub_registry.health_tracker().reset()


def _sample_cinema_items(prefix: str, count: int = 4) -> tuple[CinemaItem, ...]:
    return tuple(
        CinemaItem(
            key=f"demo:{prefix}{i}",
            title=f"DEMO-{prefix}-{i:02d} 样本片目",
            source_id="demo",
            source_name="影库",
            vod_id=f"{prefix}{i}",
            remarks="★ 4.6分",
            detail_url=f"https://portal.example.invalid/v/{prefix}{i}",
        )
        for i in range(1, count + 1)
    )


# --------------------------------------------------------------------------- (a) JavdbCinemaStage ShimmerSkeleton


def test_javdb_cinema_stage_animated_shimmer_skeleton_and_refresh_bar(qapp: QApplication) -> None:
    set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False)
    stage = jcs_mod.JavdbCinemaStage()
    stage.resize(960, 620)
    stage.show()
    qapp.processEvents()
    try:
        assert isinstance(stage.loading_skeleton, ShimmerSkeleton)
        assert stage.stage_body_stack.currentWidget() is stage.empty_state
        assert stage.loading_skeleton.isVisible() is False
        assert stage.loading_skeleton.is_animating() is False

        # Empty grid -> set_loading(True) displays animated ShimmerSkeleton immediately
        stage.set_loading(True, "正在加载目录…")
        qapp.processEvents()
        assert stage.stage_body_stack.currentWidget() is stage.loading_skeleton
        assert stage.loading_skeleton.isVisible() is True
        assert stage.loading_skeleton.is_animating() is True
        assert stage._refresh_bar.isVisible() is False

        # Renders cleanly across dark (obsidian) and light (alabaster) themes
        pix_dark = stage.grab()
        assert not pix_dark.isNull() and pix_dark.width() > 0 and pix_dark.height() > 0
        studio_theme.apply("alabaster", app=qapp, reduced_motion=False)
        qapp.processEvents()
        pix_light = stage.grab()
        assert not pix_light.isNull() and pix_light.toImage() != pix_dark.toImage()

        # set_loading(False) on empty grid hides shimmer skeleton (0% idle CPU)
        stage.set_loading(False)
        qapp.processEvents()
        assert stage.stage_body_stack.currentWidget() is stage.empty_state
        assert stage.loading_skeleton.isVisible() is False
        assert stage.loading_skeleton.is_animating() is False

        # Populated grid -> set_loading(True) keeps items visible with subtle animated loading bar
        items = _sample_cinema_items("a", 4)
        stage.apply_catalog_result(JavdbCatalogResult(state=JavdbPageState.OK, items=items))
        qapp.processEvents()
        assert stage.stage_body_stack.currentIndex() == 1
        assert stage.item_count() == 4

        stage.set_loading(True, "正在刷新目录…")
        qapp.processEvents()
        assert stage.stage_body_stack.currentIndex() == 1
        assert stage.item_count() == 4
        assert stage.loading_skeleton.isVisible() is False
        assert stage._refresh_bar.isVisible() is True
        assert stage._refresh_bar.pulse.is_animating() is True

        stage.set_loading(False)
        qapp.processEvents()
        assert stage._refresh_bar.isVisible() is False
        assert stage._refresh_bar.pulse.is_animating() is False
        assert stage.item_count() == 4
    finally:
        stage.shutdown()
        assert stage.loading_skeleton.is_animating() is False
        assert stage._refresh_bar.pulse.is_animating() is False
        stage.close()
        stage.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- (b) JavdbWorkspace RAM-only SWR cache & <= 2.8s budget


class _FakePortalApiClient:
    def __init__(self) -> None:
        self.token = ""
        self.closed = False
        self.calls: list[tuple[str, Any]] = []
        self.delay_by_tag: dict[str, float] = {}
        self.gate_by_tag: dict[str, threading.Event] = {}
        self._timeout = 25.0

    def is_closed(self) -> bool:
        return self.closed

    def set_token(self, token: str) -> None:
        self.token = str(token or "")

    def clear_token(self) -> None:
        self.token = ""

    def set_device_uuid(self, _uuid: str) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def _maybe_wait(self, tag: str, cancel_check=None) -> None:
        gate = self.gate_by_tag.get(tag)
        if gate is not None:
            deadline = time.monotonic() + 5.0
            while not gate.is_set() and time.monotonic() < deadline:
                if callable(cancel_check) and cancel_check():
                    return
                time.sleep(0.01)
            return
        delay = float(self.delay_by_tag.get(tag, 0.0) or 0.0)
        if delay > 0:
            end = time.monotonic() + delay
            while time.monotonic() < end:
                if callable(cancel_check) and cancel_check():
                    return
                time.sleep(0.01)

    @staticmethod
    def _payload(prefix: str, page: int = 1) -> dict[str, Any]:
        return {
            "current_page": page,
            "movies": [
                {
                    "id": f"{prefix}{page}m{i}",
                    "number": f"{prefix.upper()}-{page:02d}{i:02d}",
                    "title": f"示例作品 {prefix} P{page}-{i}",
                    "duration": 90 + i,
                    "release_date": "2026-07-01",
                    "score": 4.5,
                }
                for i in range(1, 4)
            ],
        }

    def latest_movies(self, **kwargs):
        tag = f"latest:{kwargs.get('type', 'all')}:{kwargs.get('filter_by', 'all')}:{kwargs.get('page', 1)}"
        self.calls.append(("latest", tag))
        self._maybe_wait(tag, kwargs.get("cancel_check"))
        return self._payload("home", int(kwargs.get("page") or 1))

    def rankings(self, **kwargs):
        tag = "rankings"
        self.calls.append(("rankings", tag))
        self._maybe_wait(tag, kwargs.get("cancel_check"))
        return self._payload("rank", 1)

    def search(self, query: str, page: int = 1, **kwargs):
        tag = f"search:{query}:{page}"
        self.calls.append(("search", tag))
        self._maybe_wait(tag, kwargs.get("cancel_check"))
        return self._payload("qry", page)

    def review_movies(self, kind: str, page: int = 1, **kwargs):
        self.calls.append(("review", kind, page))
        return {"movies": []}


def test_javdb_workspace_ram_only_swr_cache_eviction_logout_shutdown_and_timeout(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert jws_mod._CATALOG_CACHE_MAX == 24
    assert jws_mod._CATALOG_CACHE_TTL_S == 300.0
    assert jws_mod._INTERACTIVE_CATALOG_TIMEOUT_S <= 2.8

    disk_probe_root = tmp_path / "disk_probe"
    disk_probe_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "app_dir", lambda: disk_probe_root)
    monkeypatch.setattr(jwb_mod, "webengine_available", lambda: False)

    fake_api = _FakePortalApiClient()
    monkeypatch.setattr(jws_mod, "JavdbApiClient", lambda proxy_getter=None: fake_api)
    monkeypatch.setattr(
        jws_mod,
        "JavdbCredentialStore",
        lambda: SimpleNamespace(load_credentials=lambda: None),
    )

    page = jws_mod.JavdbSectionPage()
    ctrl = page._controller
    try:
        # Client and transport timeouts are tightened <= 2.8s on construction
        assert ctrl._catalog_timeout_s <= 2.8
        assert fake_api._timeout <= 2.8
        assert ctrl.transport._timeout <= 2.8

        page.resize(960, 620)
        page.show()
        qapp.processEvents()

        # 1. Cold load "home" -> populates RAM SWR cache
        ctrl._load_catalog("home", keyword="", page=1)
        assert _wait_until(qapp, lambda: ctrl._catalog_worker is None and ctrl.cinema_stage.item_count() == 3)
        home_key = ctrl._catalog_cache_key("home", keyword="", page=1)
        assert home_key in ctrl._catalog_cache

        # 2. Switch to "rankings" -> populates second RAM cache entry
        ctrl._on_category_selected("rankings")
        assert _wait_until(qapp, lambda: ctrl._catalog_worker is None and ctrl.cinema_stage.item_count() == 3)
        assert ctrl.cinema_stage._real_items()[0].vod_id.startswith("rank")

        # 3. Switch back to "home" while backend is gated -> SWR renders cached items in < 20ms with ZERO skeleton flash!
        home_gate = threading.Event()
        fake_api.gate_by_tag["latest:all:all:1"] = home_gate
        t0 = time.perf_counter()
        ctrl._on_category_selected("home")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 20.0, f"SWR cache hit took {elapsed_ms:.2f}ms >= 20ms"
        assert ctrl.cinema_stage.stage_body_stack.currentWidget() is not ctrl.cinema_stage.loading_skeleton
        assert ctrl.cinema_stage.item_count() == 3
        assert ctrl.cinema_stage._real_items()[0].vod_id.startswith("home")
        assert ctrl.cinema_stage._refresh_bar.isVisible() is True

        # Complete quiet background refresh
        home_gate.set()
        assert _wait_until(qapp, lambda: ctrl._catalog_worker is None)
        assert ctrl.cinema_stage._refresh_bar.isVisible() is False
        fake_api.gate_by_tag.clear()

        # 4. Search SWR hit also renders in < 20ms
        ctrl._on_search_submitted("星海")
        assert _wait_until(qapp, lambda: ctrl._catalog_worker is None and ctrl.cinema_stage.item_count() == 3)
        ctrl._on_category_selected("rankings")
        assert _wait_until(qapp, lambda: ctrl._catalog_worker is None)

        search_gate = threading.Event()
        fake_api.gate_by_tag["search:星海:1"] = search_gate
        t1 = time.perf_counter()
        ctrl._on_search_submitted("星海")
        search_hit_ms = (time.perf_counter() - t1) * 1000.0
        assert search_hit_ms < 20.0, f"Search SWR hit took {search_hit_ms:.2f}ms >= 20ms"
        assert ctrl.cinema_stage._real_items()[0].vod_id.startswith("qry")
        search_gate.set()
        assert _wait_until(qapp, lambda: ctrl._catalog_worker is None)
        fake_api.gate_by_tag.clear()

        # 5. Bounded LRU max 24 entries
        sample_res = JavdbCatalogResult(state=JavdbPageState.OK, items=_sample_cinema_items("lru", 2))
        for idx in range(30):
            ctrl._put_cached_catalog(("api", f"cat_{idx}", 1, ""), sample_res)
        assert len(ctrl._catalog_cache) == 24
        assert ("api", "cat_0", 1, "") not in ctrl._catalog_cache
        assert ("api", "cat_29", 1, "") in ctrl._catalog_cache

        # Zero files written to disk by portal catalog/search cache
        assert list(disk_probe_root.rglob("*")) == []

        # 6. Logout wipes RAM SWR cache immediately
        ctrl._on_logout_requested()
        assert len(ctrl._catalog_cache) == 0
        assert len(ctrl._detail_cache) == 0

        # 7. Interactive timeout budget bounds hung cold fetches cleanly
        hung_gate = threading.Event()
        fake_api.gate_by_tag["latest:all:all:9"] = hung_gate
        ctrl.set_catalog_timeout_s(0.25)
        t_to = time.perf_counter()
        ctrl._load_catalog("home", keyword="", page=9)
        assert ctrl.cinema_stage.stage_body_stack.currentWidget() is ctrl.cinema_stage.loading_skeleton
        assert _wait_until(
            qapp,
            lambda: ctrl._catalog_worker is None
            and ctrl.cinema_stage.stage_body_stack.currentWidget() is ctrl.cinema_stage.empty_state,
            timeout_s=2.0,
        )
        timeout_elapsed = time.perf_counter() - t_to
        assert timeout_elapsed < 1.5, f"Interactive timeout took too long: {timeout_elapsed:.2f}s"
        hung_gate.set()

        # 8. Shutdown wipes RAM SWR cache and still writes zero files to disk
        ctrl._put_cached_catalog(("api", "home", 1, ""), sample_res)
        assert len(ctrl._catalog_cache) == 1
        page.shutdown()
        assert len(ctrl._catalog_cache) == 0
        assert list(disk_probe_root.rglob("*")) == []
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- (c) VHub bounded wave & streaming


def test_vhub_federated_search_streams_fast_sites_and_bounds_stragglers(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert vs_mod._CATALOG_WATCHDOG_DEFAULT_MS <= 2_800
    assert vs_mod._FEDERATED_WAVE_BUDGET_S <= 2.8

    # Preserve all VHub built-in sources (34 core + 26 v1.1.0 expanded = 60 full / 58 Lite)
    vhub_registry.reload_registry()
    assert len(vhub_registry.active_sources(lite_mode=False)) == 60
    assert len(vhub_registry.active_sources(lite_mode=True)) == 58

    set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False)

    fast_gate = threading.Event()
    straggler_release = threading.Event()
    straggler_stops: list[bool] = []

    class _WaveAdapter(VhubSiteAdapter):
        def __init__(self, key: str, title: str, *, fast: bool, delay_s: float = 0.0) -> None:
            self.key = key
            self.title = title
            self.mirrors = (f"https://{key}.example.invalid",)
            self.requires_webengine_catalog = False
            self.requires_webengine_stream = False
            self._fast = fast
            self._delay_s = delay_s

        def categories(self) -> list[VhubCategory]:
            return [VhubCategory("all", "最新")]

        def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
            return f"{(base or self.active_base).rstrip('/')}/list?p={page}"

        def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
            return f"{(base or self.active_base).rstrip('/')}/search?q={query}&p={page}"

        def fetch_catalog(self, category="", page=1, *, query="", session=None, cookies=None, stop=None):
            _ = (category, session, cookies)
            if self._fast:
                fast_gate.wait(2.0)
                if self._delay_s > 0:
                    time.sleep(self._delay_s)
                item = VhubVideoItem(
                    site_key=self.key,
                    video_id=f"{self.key}-1",
                    title=f"快速源 {self.title} 命中 {query}",
                    url=f"https://{self.key}.example.invalid/watch/1",
                    cover_url="",
                    duration="10:00",
                    badge="HD",
                )
                return VhubCatalogPage(site_key=self.key, items=(item,), page=page, has_next=False)

            # Hung straggler: waits up to 8s unless released
            straggler_release.wait(8.0)
            straggler_stops.append(bool(callable(stop) and stop()))
            return VhubCatalogPage(site_key=self.key, items=(), page=page, has_next=False)

    adapters = [
        _WaveAdapter("fast_a", "快源甲", fast=True, delay_s=0.0),
        _WaveAdapter("fast_b", "快源乙", fast=True, delay_s=0.05),
        _WaveAdapter("slow_c", "慢源丙", fast=False),
        _WaveAdapter("slow_d", "慢源丁", fast=False),
    ]

    monkeypatch.setattr(vhub_registry, "_BUILTIN_REGS", {})
    monkeypatch.setattr(vhub_registry, "_CUSTOM_ADAPTER_CACHE", {})
    monkeypatch.setattr(vhub_registry, "create_builtin_adapters", lambda: list(adapters))
    vhub_registry.health_tracker().reset()
    monkeypatch.setattr(vs_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vb_mod, "webengine_available", lambda: False)

    section = vs_mod.VhubSection()
    monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)
    try:
        section.resize(960, 620)
        section.show()
        section._select_source("fast_a", force_reload=False)
        section.set_federated_budget_s(0.45)
        section.set_catalog_timeout_ms(1_500)

        section.search_scope_btn.setChecked(True)
        section.search_edit.setText("星辰")
        t_start = time.perf_counter()
        section._on_search()
        qapp.processEvents()

        # Existing VhubGridSkeleton stays visible & animated until first card arrives
        assert section.body_stack.currentWidget() is section.skeleton
        assert section.skeleton.isVisible() is True
        assert section.skeleton.is_animating() is True

        # Release fast sites -> cards stream into the grid immediately while stragglers are still hung
        fast_gate.set()
        assert _wait_until(qapp, lambda: section.card_model.rowCount() >= 2, timeout_s=1.5)
        first_wave_s = time.perf_counter() - t_start
        assert first_wave_s < 0.8
        assert section.body_stack.currentWidget() is section.card_view
        assert section.skeleton.is_animating() is False

        # Total interactive wave completes cleanly under deadline without blocking on 8s stragglers
        assert _wait_until(
            qapp,
            lambda: section._fed_worker is None and section._catalog_req_id == "",
            timeout_s=2.0,
        )
        total_wave_s = time.perf_counter() - t_start
        assert total_wave_s < 1.5, f"Federated wave blocked on stragglers ({total_wave_s:.2f}s)"
        assert section.body_stack.currentWidget() is section.card_view
        assert section.card_model.rowCount() == 2
        keys_loaded = {it.site_key for it in section.card_model.items()}
        assert keys_loaded == {"fast_a", "fast_b"}
    finally:
        fast_gate.set()
        straggler_release.set()
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- (d) ComicSection ShimmerSkeleton & RAM SWR cache


class _ControllableComicSource:
    def __init__(self, key: str, title: str) -> None:
        self.key = key
        self.title = title
        self.online = True
        self.reading = "strip" if key == "webtoon" else "single"
        self.right_to_left = key != "webtoon"
        self.category = "today" if key == "webtoon" else "latest"
        self.languages = ("zh", "zh-hk", "en")
        self.merge_languages = False
        self.ratings = ("safe", "suggestive")
        self.calls: list[tuple] = []
        self.search_gate: threading.Event | None = None
        self.chapter_gate: threading.Event | None = None

    def search(self, query: str, page: int, cancel) -> ComicPage:
        self.calls.append(("search", query, page, self.category))
        gate = self.search_gate
        if gate is not None:
            deadline = time.monotonic() + 5.0
            while not gate.is_set() and time.monotonic() < deadline:
                if callable(cancel) and cancel():
                    break
                time.sleep(0.01)
        items = [
            ComicItem(self.key, f"{self.key}/b/{page}-{i}", f"{self.title} 作品 P{page}-{i}", "", "奇幻")
            for i in range(1, 5)
        ]
        return ComicPage(items, page, page < 3, 12)

    def detail(self, comic_id: str, cancel) -> ComicDetail:
        self.calls.append(("detail", comic_id))
        return ComicDetail(ComicItem(self.key, comic_id, f"详情 {comic_id}"), "离线简介", ("作者甲",), ("标签",))

    def chapters(self, comic_id: str, page: int, cancel) -> ChapterPage:
        self.calls.append(("chapters", comic_id, page))
        gate = self.chapter_gate
        if gate is not None:
            deadline = time.monotonic() + 5.0
            while not gate.is_set() and time.monotonic() < deadline:
                if callable(cancel) and cancel():
                    break
                time.sleep(0.01)
        rows = [Chapter(f"{comic_id}#{n}", f"第 {n} 话", str(n)) for n in range(1, 4)]
        return ChapterPage(rows, page, False, len(rows))

    def pages(self, ch_id: str, cancel) -> list[PageRef]:
        return [PageRef(ch_id, 0, "0.png")]

    def read(self, _page, _cancel) -> bytes:
        return b""

    def cover(self, _url: str, _cancel) -> bytes:
        return b""

    def close(self) -> None:
        pass


def test_comic_section_shimmer_skeleton_ram_swr_cache_and_timeout(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cs_mod._PAGE_CACHE_MAX == 24
    assert cs_mod._INTERACTIVE_TIMEOUT_S <= 2.8

    set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False)

    wt = _ControllableComicSource("webtoon", "WEBTOON")
    md = _ControllableComicSource("mangadex", "MangaDex")
    db_dir = tmp_path / "comic_db"
    store = ComicStore(db_dir)
    section = cs_mod.ComicSection(store=store, online=md, webtoon=wt)
    monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)
    section.resize(980, 640)
    section.show()
    qapp.processEvents()
    try:
        assert isinstance(section.browse_skeleton, ShimmerSkeleton)
        assert isinstance(section.chapter_skeleton, ShimmerSkeleton)

        # 1. Cold _load_page displays animated ShimmerSkeleton (NOT static "正在加载…")
        load_gate = threading.Event()
        wt.search_gate = load_gate
        section.on_enter()
        qapp.processEvents()
        assert section.body.currentWidget() is section.browse_skeleton
        assert section.browse_skeleton.isVisible() is True
        assert section.browse_skeleton.is_animating() is True
        assert section.empty.title_lbl.text() != "正在加载…"

        # Renders cleanly in obsidian & alabaster
        pix_dark = section.grab()
        studio_theme.apply("alabaster", app=qapp, reduced_motion=False)
        qapp.processEvents()
        pix_light = section.grab()
        assert not pix_dark.isNull() and not pix_light.isNull()
        assert pix_dark.toImage() != pix_light.toImage()

        load_gate.set()
        wt.search_gate = None
        assert _wait_until(qapp, lambda: section._worker is None and section.grid.count() == 4)
        assert section.body.currentWidget() is section.grid
        assert section.browse_skeleton.is_animating() is False

        # 2. Search displays animated ShimmerSkeleton while loading
        search_gate = threading.Event()
        wt.search_gate = search_gate
        section.search.setText("星河")
        section._search(1)
        qapp.processEvents()
        assert section.body.currentWidget() is section.browse_skeleton
        assert section.browse_skeleton.is_animating() is True
        search_gate.set()
        wt.search_gate = None
        assert _wait_until(qapp, lambda: section._worker is None and section.grid.count() == 4)
        assert section.body.currentWidget() is section.grid

        # 3. Chapter list loading displays animated ShimmerSkeleton
        ch_gate = threading.Event()
        wt.chapter_gate = ch_gate
        item0 = section.grid.item(0).data(cs_mod._DATA)
        section._open_item(item0, read=False)
        qapp.processEvents()
        assert section.chapter_body.currentWidget() is section.chapter_skeleton
        assert section.chapter_skeleton.isVisible() is True
        assert section.chapter_skeleton.is_animating() is True
        ch_gate.set()
        wt.chapter_gate = None
        assert _wait_until(qapp, lambda: section._worker is None and section.list.count() == 3)
        assert section.chapter_body.currentWidget() is section.list
        assert section.chapter_skeleton.is_animating() is False

        section._back_to_browse()
        qapp.processEvents()

        # 4. RAM-only SWR page cache hits in < 20ms with ZERO skeleton flash & ZERO extra disk files
        files_before = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
        section.search.clear()
        section._search(1)
        assert _wait_until(qapp, lambda: section._worker is None)
        section._load_page(2)
        assert _wait_until(qapp, lambda: section._worker is None and section.pager.page == 2)

        swr_gate = threading.Event()
        wt.search_gate = swr_gate
        t0 = time.perf_counter()
        section._load_page(1)
        swr_ms = (time.perf_counter() - t0) * 1000.0
        assert swr_ms < 20.0, f"Comic SWR cache hit took {swr_ms:.2f}ms >= 20ms"
        assert section.body.currentWidget() is section.grid
        assert section.pager.page == 1
        assert section.grid.count() == 4
        swr_gate.set()
        wt.search_gate = None
        assert _wait_until(qapp, lambda: section._worker is None)

        # Bounded max 24 entries LRU in RAM only
        dummy_page = ComicPage([ComicItem("webtoon", "w/x/1", "测试")], 1, False, 1)
        for idx in range(30):
            section._put_cached_page(("webtoon", "today", "", "", idx + 10, ""), dummy_page)
        assert len(section._page_cache) == 24
        files_after = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
        assert files_after == files_before, f"Unexpected disk files written by RAM SWR cache: {files_after - files_before}"

        # 5. Interactive catalog timeout bounds hung requests cleanly
        hung_gate = threading.Event()
        wt.search_gate = hung_gate
        section.set_interactive_timeout_s(0.25)
        t_to = time.perf_counter()
        section._load_page(99)
        assert section.body.currentWidget() is section.browse_skeleton
        assert _wait_until(
            qapp,
            lambda: section._worker is None and section.state.button.isVisible(),
            timeout_s=2.0,
        )
        assert (time.perf_counter() - t_to) < 1.5
        assert section.body.currentWidget() is section.empty
        assert section.browse_skeleton.is_animating() is False
        hung_gate.set()
        wt.search_gate = None

        # 6. Shutdown clears RAM SWR cache completely
        section.shutdown()
        assert len(section._page_cache) == 0
        assert len(section._pages) == 0
        assert section.browse_skeleton.is_animating() is False
        assert section.chapter_skeleton.is_animating() is False
    finally:
        wt.search_gate = None
        wt.chapter_gate = None
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)
