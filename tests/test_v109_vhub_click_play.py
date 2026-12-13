"""COZONE v1.0.9 offline regression tests: VHub card click-to-play reliability & event isolation.

Covers:
1. ``_on_catalog_loaded`` syncing ``_displayed_query_sig`` and ``_catalog_cache`` AFTER
   ``_rebuild_categories`` mutates ``self._category`` so card clicks are never silently dropped.
2. SWR cache paint (including dynamic category normalization during SWR) and pagination append
   (``_apply_appended_page``) keeping displayed cards reliably clickable.
3. 450ms double-click debounce on in-flight stream resolution: rapid second click (< 450ms) on
   the same resolving card does NOT self-cancel; deliberate click (>= 450ms) cancels cleanly;
   clicking a different card or pressing Esc still switches/cancels immediately.
4. ``VhubCardView``, ``VhubGridSkeleton``, ``VhubSourceBar``, and ``VhubSection`` cleanly emit
   ``clicked`` and accept mouse/wheel/context events so clicks never leak to parent widgets.

Strictly 100% offline: zero network requests, zero QtWebEngine imports, synthetic URLs only.
"""
from __future__ import annotations

import os
import sys
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, Qt, Signal
from PySide6.QtGui import QContextMenuEvent, QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from cozone.core.vhub_models import (
    VhubCatalogPage,
    VhubCategory,
    VhubSiteAdapter,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubVideoItem,
)
from cozone.core.vhub_registry import VhubSourceEntry
from cozone.gui.studio import vhub_browser as vb
from cozone.gui.studio import vhub_section as vs
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.vhub_section import VhubSection


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


class _StubAdapter(VhubSiteAdapter):
    def __init__(
        self,
        key: str,
        title: str,
        base: str,
        *,
        cats: list[VhubCategory] | None = None,
    ) -> None:
        self.key = key
        self.title = title
        self.mirrors = (base,)
        self.requires_webengine_catalog = False
        self.requires_webengine_stream = False
        self._cats = list(cats) if cats is not None else []

    def categories(self) -> list[VhubCategory]:
        return list(self._cats)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        return f"{root}/list?cat={category}&page={page}"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        return f"{root}/search?q={query}&page={page}"


class _FakeCatalogLoader(QObject):
    loaded = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []
        self._seq = 0

    def load_async(self, adapter, *, category="", page=1, query="", profile=None, cookies=None) -> str:
        self._seq += 1
        req_id = f"cat-{self._seq}"
        self.calls.append(
            {
                "req_id": req_id,
                "key": adapter.key,
                "category": category,
                "page": int(page),
                "query": query,
            }
        )
        return req_id

    def cancel(self, request_id: str = "") -> None:
        self.cancelled.append(request_id)

    def shutdown(self) -> None:
        pass


class _FakeStreamResolver(QObject):
    resolved = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []
        self._seq = 0

    def resolve_async(self, item, *, adapter=None, profile=None, cookies=None) -> str:
        self._seq += 1
        req_id = f"stream-{self._seq}"
        self.calls.append(
            {
                "req_id": req_id,
                "item": item,
                "adapter_key": adapter.key if adapter is not None else "",
            }
        )
        return req_id

    def cancel(self, request_id: str = "") -> None:
        self.cancelled.append(request_id)

    def shutdown(self) -> None:
        pass


class _FakePlayerBridge(QObject):
    resolve_item_requested = Signal(object)
    playback_started = Signal(object)
    player_closed = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.played: list[tuple[Any, Any, list[Any]]] = []

    def play_stream(self, item, stream, *, queue=()) -> bool:
        self.played.append((item, stream, list(queue)))
        self.playback_started.emit(item)
        return True

    def stop(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


def _make_items(site_key: str, prefix: str, count: int = 4, *, start_idx: int = 1) -> tuple[VhubVideoItem, ...]:
    return tuple(
        VhubVideoItem(
            site_key=site_key,
            video_id=f"{prefix}-{i}",
            title=f"{prefix}-{i:03d} 示例视频标题",
            url=f"https://demo.example.invalid/{site_key}/{prefix}/{i}",
            cover_url="",
            duration="12:34",
            badge="HD",
            code=f"{prefix}-{i:03d}",
        )
        for i in range(start_idx, start_idx + count)
    )


def _make_stream(url: str) -> VhubStreamResult:
    return VhubStreamResult(
        url=url,
        headers={"Referer": "https://demo.example.invalid/"},
        is_hls=True,
        candidates=(VhubStreamCandidate(url=url, label="HD", quality="1080P", is_hls=True),),
    )


@pytest.fixture
def vhub_harness(qapp: QApplication, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(vs, "webengine_available", lambda: False)
    monkeypatch.setattr(vs, "make_vhub_profile", lambda parent=None: None)
    monkeypatch.setattr(vb, "webengine_available", lambda: False)
    monkeypatch.setattr(vb, "make_vhub_profile", lambda parent=None: None)

    # src_dyn starts with empty initial categories (like MacCMS sources before first fetch)
    # src_norm starts with an initial category key that dyn_cats later replaces/normalizes
    adapters: dict[str, VhubSiteAdapter] = {
        "src_dyn": _StubAdapter("src_dyn", "动态分类源", "https://dyn.example.invalid", cats=[]),
        "src_norm": _StubAdapter(
            "src_norm",
            "重置分类源",
            "https://norm.example.invalid",
            cats=[VhubCategory("legacy_all", "默认")],
        ),
        "src_other": _StubAdapter(
            "src_other",
            "其他视频源",
            "https://other.example.invalid",
            cats=[VhubCategory("new", "最新")],
        ),
    }
    entries = [
        VhubSourceEntry("src_dyn", "动态分类源", "builtin_maccms", True, "https://dyn.example.invalid/api/vod/", False, "直连 JSON"),
        VhubSourceEntry("src_norm", "重置分类源", "builtin_web", True, "https://norm.example.invalid", False, "直连网页"),
        VhubSourceEntry("src_other", "其他视频源", "builtin_web", True, "https://other.example.invalid", False, "直连网页"),
    ]

    monkeypatch.setattr(vs.vhub_registry, "active_sources", lambda *, lite_mode=False: list(entries))
    monkeypatch.setattr(vs.vhub_registry, "all_manageable_sources", lambda: list(entries))
    monkeypatch.setattr(vs.vhub_registry, "get_adapter", lambda key: adapters.get(key))

    cat_loader = _FakeCatalogLoader()
    stream_resolver = _FakeStreamResolver()
    player_bridge = _FakePlayerBridge()

    section = VhubSection(
        catalog_loader=cat_loader,
        stream_resolver=stream_resolver,
        player_bridge=player_bridge,
    )
    monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)
    section.resize(1080, 680)
    section.show()
    qapp.processEvents()

    try:
        yield {
            "section": section,
            "cat_loader": cat_loader,
            "stream_resolver": stream_resolver,
            "player_bridge": player_bridge,
        }
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 1. Dynamic category mutation sync


def test_catalog_loaded_syncs_displayed_sig_after_rebuild_categories_mutates_category(
    vhub_harness: dict[str, Any],
    qapp: QApplication,
) -> None:
    """When _rebuild_categories mutates self._category, displayed sig stays synced and clicks play."""
    section: VhubSection = vhub_harness["section"]
    cat_loader: _FakeCatalogLoader = vhub_harness["cat_loader"]
    stream_resolver: _FakeStreamResolver = vhub_harness["stream_resolver"]
    player_bridge: _FakePlayerBridge = vhub_harness["player_bridge"]

    # Case A: adapter starts with empty categories ("") -> dyn_cats sets self._category = "cat_1"
    section.on_enter()
    qapp.processEvents()
    assert section.current_source_key == "src_dyn"
    assert section._category == ""
    req_a = cat_loader.calls[-1]["req_id"]

    items_a = _make_items("src_dyn", "DYN", count=4)
    dyn_cats_a = (
        VhubCategory("cat_1", "精选"),
        VhubCategory("cat_2", "纪录"),
    )
    cat_loader.loaded.emit(
        req_a,
        VhubCatalogPage(site_key="src_dyn", items=items_a, page=1, has_next=True, categories=dyn_cats_a),
    )
    qapp.processEvents()

    assert section._category == "cat_1"
    assert section._displayed_query_sig == section._current_query_sig()
    assert section._displayed_query_sig == ("src_dyn", "cat_1", 1, "")
    assert section._get_cached_catalog(section._current_query_sig()) is not None

    # Synthetic mouse click on card 0 MUST trigger stream resolution and playback (never silently drop)
    rect0 = section.card_view.visualRect(section.card_model.index(0, 0))
    assert not rect0.isEmpty()
    QTest.mouseClick(section.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
    qapp.processEvents()

    assert len(stream_resolver.calls) == 1
    assert stream_resolver.calls[-1]["item"] == items_a[0]
    assert section.card_model.is_resolving(0) is True

    stream_resolver.resolved.emit(
        stream_resolver.calls[-1]["req_id"],
        _make_stream("https://cdn.example.invalid/dyn/1.m3u8"),
    )
    qapp.processEvents()
    assert len(player_bridge.played) == 1
    assert player_bridge.played[0][0] == items_a[0]

    # Case B: adapter starts with non-empty "legacy_all" -> dyn_cats replaces it with "hot"
    section._select_source("src_norm", force_reload=True)
    qapp.processEvents()
    assert section.current_source_key == "src_norm"
    assert section._category == "legacy_all"
    req_b = cat_loader.calls[-1]["req_id"]

    items_b = _make_items("src_norm", "NORM", count=3)
    dyn_cats_b = (
        VhubCategory("hot", "热门"),
        VhubCategory("sub", "字幕"),
    )
    cat_loader.loaded.emit(
        req_b,
        VhubCatalogPage(site_key="src_norm", items=items_b, page=1, has_next=False, categories=dyn_cats_b),
    )
    qapp.processEvents()

    assert section._category == "hot"
    assert section._displayed_query_sig == section._current_query_sig()
    assert section._displayed_query_sig == ("src_norm", "hot", 1, "")

    rect_b0 = section.card_view.visualRect(section.card_model.index(0, 0))
    assert not rect_b0.isEmpty()
    QTest.mouseClick(section.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect_b0.center())
    qapp.processEvents()
    assert len(stream_resolver.calls) == 2
    assert stream_resolver.calls[-1]["item"] == items_b[0]


# --------------------------------------------------------------------------- 2. SWR & pagination append clickability


def test_swr_refresh_and_pagination_append_keep_cards_clickable(
    vhub_harness: dict[str, Any],
    qapp: QApplication,
) -> None:
    """Cards rendered during SWR refresh (even with category normalization) and pagination append remain clickable."""
    section: VhubSection = vhub_harness["section"]
    cat_loader: _FakeCatalogLoader = vhub_harness["cat_loader"]
    stream_resolver: _FakeStreamResolver = vhub_harness["stream_resolver"]

    section._select_source("src_norm", force_reload=False)
    assert section._category == "legacy_all"

    # Seed cache under pre-normalization key ("src_norm", "legacy_all", 1, "") with categories that
    # normalize self._category -> "cat_fresh" during SWR cache paint.
    p1_items = _make_items("src_norm", "SWR", count=4)
    swr_cats = (
        VhubCategory("cat_fresh", "新鲜"),
        VhubCategory("cat_more", "更多"),
    )
    cached_page = VhubCatalogPage(
        site_key="src_norm",
        items=p1_items,
        page=1,
        has_next=True,
        categories=swr_cats,
    )
    orig_key = section._catalog_cache_key("src_norm", "legacy_all", 1, "")
    section._put_cached_catalog(orig_key, cached_page)

    # Trigger _load_catalog() -> hits SWR cache immediately while revalidation is still in flight
    section._load_catalog()
    qapp.processEvents()

    assert section._category == "cat_fresh"
    assert section._catalog_req_id != ""
    assert section._swr_active_key == section._current_query_sig()
    assert section._displayed_query_sig == section._current_query_sig()
    assert section._req_sig_map[section._catalog_req_id] == section._current_query_sig()
    assert section.body_stack.currentWidget() is section.card_view
    assert section.card_model.rowCount() == 4

    # Clicking a card WHILE SWR background revalidation is still in flight MUST trigger resolution!
    section._on_card_clicked(section.card_model.index(1, 0))
    qapp.processEvents()
    assert len(stream_resolver.calls) == 1
    assert stream_resolver.calls[-1]["item"] == p1_items[1]
    section._cancel_stream_resolve(silent=True)

    # Complete SWR revalidation with updated items -> _displayed_query_sig stays synced
    swr_req = section._catalog_req_id
    cat_loader.loaded.emit(
        swr_req,
        VhubCatalogPage(
            site_key="src_norm",
            items=p1_items,
            page=1,
            has_next=True,
            categories=swr_cats,
        ),
    )
    qapp.processEvents()
    assert section._catalog_req_id == ""
    assert section._displayed_query_sig == section._current_query_sig()

    # Pagination append (page 2) including an item with empty site_key (backfilled) and a wrong-site item (dropped)
    p2_valid = VhubVideoItem(
        site_key="",
        video_id="P2-1",
        title="P2-001 无限滚动追加条目",
        url="https://demo.example.invalid/src_norm/p2/1",
        cover_url="",
        duration="10:00",
    )
    p2_foreign = VhubVideoItem(
        site_key="src_other",
        video_id="FOREIGN-1",
        title="跨源错误条目",
        url="https://demo.example.invalid/src_other/foreign/1",
        cover_url="",
        duration="05:00",
    )
    section._apply_appended_page(
        "src_norm",
        2,
        VhubCatalogPage(site_key="src_norm", items=(p2_valid, p2_foreign), page=2, has_next=False),
    )
    qapp.processEvents()

    assert section._page == 2
    assert section.card_model.rowCount() == 5  # 4 from p1 + 1 valid from p2 (foreign skipped)
    assert section._displayed_query_sig == section._current_query_sig()

    # Click both a page-1 card and the newly appended page-2 card -> both resolve cleanly
    section._on_card_clicked(section.card_model.index(0, 0))
    assert len(stream_resolver.calls) == 2
    assert stream_resolver.calls[-1]["item"] == p1_items[0]

    section._on_card_clicked(section.card_model.index(4, 0))
    assert len(stream_resolver.calls) == 3
    assert stream_resolver.calls[-1]["item"].video_id == "P2-1"
    assert stream_resolver.calls[-1]["item"].site_key == "src_norm"

    # Cross-source safety still enforced when switching to another source during a reload
    section._select_source("src_other", force_reload=True)
    qapp.processEvents()
    assert section.card_model.rowCount() == 0
    section._on_card_clicked(section.card_model.index(0, 0))
    assert len(stream_resolver.calls) == 3


# --------------------------------------------------------------------------- 3. 450ms double-click debounce


def test_double_click_within_450ms_does_not_self_cancel_but_deliberate_click_cancels(
    vhub_harness: dict[str, Any],
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rapid double-click (< 450ms) ignores self-cancel; >= 450ms click cancels; other card/Esc act immediately."""
    section: VhubSection = vhub_harness["section"]
    cat_loader: _FakeCatalogLoader = vhub_harness["cat_loader"]
    stream_resolver: _FakeStreamResolver = vhub_harness["stream_resolver"]

    clock = [1000.0]
    monkeypatch.setattr(vs.time, "monotonic", lambda: clock[0])

    section.on_enter()
    req_id = cat_loader.calls[-1]["req_id"]
    items = _make_items("src_dyn", "DBL", count=3)
    cat_loader.loaded.emit(
        req_id,
        VhubCatalogPage(
            site_key="src_dyn",
            items=items,
            page=1,
            has_next=False,
            categories=(VhubCategory("all", "全部"),),
        ),
    )
    qapp.processEvents()

    idx0 = section.card_model.index(0, 0)
    idx1 = section.card_model.index(1, 0)
    rect0 = section.card_view.visualRect(idx0)
    assert not rect0.isEmpty()

    # 1. First click starts resolution at t=1000.0
    QTest.mouseClick(section.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
    qapp.processEvents()
    assert section.card_model.is_resolving(0) is True
    assert len(stream_resolver.calls) == 1
    req0 = stream_resolver.calls[-1]["req_id"]
    assert section._resolving_started_at == pytest.approx(1000.0)

    # 2. Accidental double-click at +120ms and +440ms MUST NOT cancel resolution
    clock[0] = 1000.12
    QTest.mouseClick(section.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
    qapp.processEvents()
    assert section.card_model.is_resolving(0) is True
    assert stream_resolver.cancelled == []
    assert len(stream_resolver.calls) == 1

    clock[0] = 1000.44
    section._on_card_clicked(idx0)
    assert section.card_model.is_resolving(0) is True
    assert stream_resolver.cancelled == []
    assert len(stream_resolver.calls) == 1

    # 3. Deliberate click at +450ms (>= 0.45s) cancels stream resolution cleanly
    clock[0] = 1000.45
    QTest.mouseClick(section.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
    qapp.processEvents()
    assert section.card_model.is_resolving(0) is False
    assert req0 in stream_resolver.cancelled
    assert section._resolving_started_at == 0.0

    # 4. Clicking a DIFFERENT card within < 450ms switches resolution immediately (not debounced)
    clock[0] = 1005.0
    section._on_card_clicked(idx0)
    req_switch_old = stream_resolver.calls[-1]["req_id"]
    assert section.card_model.is_resolving(0) is True

    clock[0] = 1005.05
    section._on_card_clicked(idx1)
    assert req_switch_old in stream_resolver.cancelled
    assert section.card_model.is_resolving(0) is False
    assert section.card_model.is_resolving(1) is True
    req_esc = stream_resolver.calls[-1]["req_id"]

    # 5. Pressing Esc within < 450ms cancels immediately
    clock[0] = 1005.10
    assert section.handle_escape() is True
    assert section.card_model.is_resolving(1) is False
    assert req_esc in stream_resolver.cancelled


# --------------------------------------------------------------------------- 4. Mouse event acceptance & zero bubbling


def test_card_click_emits_clicked_and_accepts_events_without_leaking_to_parent(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clicks, double-clicks, wheel, and context events inside VhubSection/VhubCardView never leak to parent."""
    monkeypatch.setattr(vs, "webengine_available", lambda: False)
    monkeypatch.setattr(vs, "make_vhub_profile", lambda parent=None: None)
    monkeypatch.setattr(vb, "webengine_available", lambda: False)
    monkeypatch.setattr(vb, "make_vhub_profile", lambda parent=None: None)

    entries = [
        VhubSourceEntry("src_ev", "事件测试源", "builtin_web", True, "https://ev.example.invalid", False, "直连网页"),
    ]
    adapter = _StubAdapter("src_ev", "事件测试源", "https://ev.example.invalid", cats=[VhubCategory("all", "全部")])
    monkeypatch.setattr(vs.vhub_registry, "active_sources", lambda *, lite_mode=False: list(entries))
    monkeypatch.setattr(vs.vhub_registry, "all_manageable_sources", lambda: list(entries))
    monkeypatch.setattr(vs.vhub_registry, "get_adapter", lambda key: adapter if key == "src_ev" else None)

    leaked: list[str] = []

    class _SpyParent(QWidget):
        def mousePressEvent(self, event) -> None:  # noqa: N802
            leaked.append("press")
            super().mousePressEvent(event)

        def mouseReleaseEvent(self, event) -> None:  # noqa: N802
            leaked.append("release")
            super().mouseReleaseEvent(event)

        def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
            leaked.append("dblclick")
            super().mouseDoubleClickEvent(event)

        def wheelEvent(self, event) -> None:  # noqa: N802
            leaked.append("wheel")
            super().wheelEvent(event)

        def contextMenuEvent(self, event) -> None:  # noqa: N802
            leaked.append("context")
            super().contextMenuEvent(event)

    parent = _SpyParent()
    parent.resize(1080, 700)
    lay = QVBoxLayout(parent)
    lay.setContentsMargins(0, 0, 0, 0)

    cat_loader = _FakeCatalogLoader()
    stream_resolver = _FakeStreamResolver()
    player_bridge = _FakePlayerBridge()
    section = VhubSection(
        parent=parent,
        catalog_loader=cat_loader,
        stream_resolver=stream_resolver,
        player_bridge=player_bridge,
    )
    monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)
    lay.addWidget(section)
    parent.show()
    qapp.processEvents()

    prev_theme = studio_theme.name
    try:
        section.on_enter()
        req = cat_loader.calls[-1]["req_id"]
        items = _make_items("src_ev", "EV", count=2)
        cat_loader.loaded.emit(
            req,
            VhubCatalogPage(
                site_key="src_ev",
                items=items,
                page=1,
                has_next=False,
                categories=(VhubCategory("all", "全部"),),
            ),
        )
        qapp.processEvents()

        clicked_rows: list[int] = []
        hovered_rows: list[int] = []
        section.card_view.clicked.connect(lambda idx: clicked_rows.append(idx.row()))
        section.card_view.hovered_row_changed.connect(hovered_rows.append)

        vp = section.card_view.viewport()
        r0 = section.card_view.visualRect(section.card_model.index(0, 0))
        assert not r0.isEmpty()

        # 1. Hover move preserves hovered_row_changed behavior
        QTest.mouseMove(vp, r0.center())
        qapp.processEvents()
        assert section.card_view.hovered_row() == 0
        assert 0 in hovered_rows

        # 2. Explicit pre-ignored press + release on card -> emits clicked, accepts both, 0 leak to parent
        pt_card = QPointF(r0.center())
        ev_press = QMouseEvent(
            QEvent.MouseButtonPress, pt_card, pt_card, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier
        )
        ev_press.ignore()
        QApplication.sendEvent(vp, ev_press)
        ev_rel = QMouseEvent(
            QEvent.MouseButtonRelease, pt_card, pt_card, Qt.LeftButton, Qt.NoButton, Qt.NoModifier
        )
        ev_rel.ignore()
        QApplication.sendEvent(vp, ev_rel)
        qapp.processEvents()

        assert ev_press.isAccepted() is True
        assert ev_rel.isAccepted() is True
        assert clicked_rows == [0]
        assert len(stream_resolver.calls) == 1
        assert leaked == []

        # 3. Click, double-click, wheel, and context menu on empty card-view viewport margin -> accepted, 0 leak
        pt_empty = QPointF(float(vp.width() - 6), float(vp.height() - 6))
        for etype, btn, btns in (
            (QEvent.MouseButtonPress, Qt.LeftButton, Qt.LeftButton),
            (QEvent.MouseButtonRelease, Qt.LeftButton, Qt.NoButton),
            (QEvent.MouseButtonDblClick, Qt.LeftButton, Qt.LeftButton),
        ):
            ev = QMouseEvent(etype, pt_empty, pt_empty, btn, btns, Qt.NoModifier)
            ev.ignore()
            QApplication.sendEvent(vp, ev)
            assert ev.isAccepted() is True

        ev_wheel = QWheelEvent(
            pt_empty, pt_empty, QPoint(0, 0), QPoint(0, -120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False
        )
        ev_wheel.ignore()
        QApplication.sendEvent(vp, ev_wheel)
        assert ev_wheel.isAccepted() is True

        ev_ctx = QContextMenuEvent(
            QContextMenuEvent.Mouse, r0.center(), vp.mapToGlobal(r0.center())
        )
        ev_ctx.ignore()
        QApplication.sendEvent(vp, ev_ctx)
        assert ev_ctx.isAccepted() is True
        assert leaked == []

        # 4. Clicks on VhubSection outer margins, VhubGridSkeleton, and VhubSourceBar -> 0 leak
        QTest.mouseClick(section, Qt.LeftButton, Qt.NoModifier, QPoint(2, 2))
        QTest.mouseClick(section.source_bar, Qt.LeftButton, Qt.NoModifier, QPoint(2, 2))
        section.body_stack.setCurrentWidget(section.skeleton)
        qapp.processEvents()
        QTest.mouseClick(section.skeleton, Qt.LeftButton, Qt.NoModifier, QPoint(40, 40))
        qapp.processEvents()
        assert leaked == []

        # 5. Theme switching remains intact across all 4 Studio themes
        section.body_stack.setCurrentWidget(section.card_view)
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
        assert leaked == []
    finally:
        studio_theme.apply(prev_theme, app=qapp)
        section.shutdown()
        parent.close()
        parent.deleteLater()
        _flush_qt(qapp)

    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules
