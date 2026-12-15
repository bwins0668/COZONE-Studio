"""COZONE Studio v1.1.5 S27 offline tests: VHub infinite scroll, fluency, memory hygiene & helper dedup.

Strictly 100% offline:
- Zero public network access, zero top-level QtWebEngine imports.
- Synthetic generic fixtures only; zero hardcoded #hex QSS literals; <= 20-char tooltips.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any
import warnings

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QCoreApplication,
    QEvent,
    QIODevice,
    QObject,
    QPoint,
    QPointF,
    QRect,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QImage, QKeyEvent, QPainter, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from cozone.core import vhub_registry
from cozone.core.vhub_models import VhubCatalogPage, VhubCategory, VhubSiteAdapter, VhubVideoItem
from cozone.core.vhub_registry import VhubSourceEntry
from cozone.gui.studio import vhub_browser as vb_mod
from cozone.gui.studio import vhub_player_bridge as vpb_mod
from cozone.gui.studio import vhub_section as vs_mod
from cozone.gui.studio import vhub_widgets as vw_mod
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge
from cozone.gui.studio.vhub_section import VhubSection
from cozone.gui.studio.vhub_widgets import (
    VhubCardDelegate,
    VhubCardModel,
    VhubCardView,
    _VhubHoverPreviewOverlay,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
OWNED_PROD_FILES = (
    REPO_ROOT / "cozone/gui/studio/vhub_section.py",
    REPO_ROOT / "cozone/gui/studio/vhub_widgets.py",
    REPO_ROOT / "cozone/gui/studio/vhub_player_bridge.py",
    REPO_ROOT / "cozone/gui/studio/vhub_browser.py",
)
_HEX_LITERAL_RE = re.compile(r"""["']#[0-9a-fA-F]{3,8}["']""")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


@pytest.fixture(autouse=True)
def _restore_theme(qapp: QApplication):
    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    try:
        yield
    finally:
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=prev_reduced)
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, pred, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.015)
    qapp.processEvents()
    return bool(pred())


def _make_cover_img(seed: int, w: int = 320, h: int = 180) -> QImage:
    img = QImage(w, h, QImage.Format_ARGB32)
    img.fill(QColor((40 + seed * 17) % 240, (70 + seed * 29) % 240, (110 + seed * 37) % 240))
    return img


def _make_png_bytes(seed: int, w: int = 160, h: int = 90) -> bytes:
    img = _make_cover_img(seed, w=w, h=h)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


def _make_items(
    site_key: str,
    prefix: str,
    count: int,
    *,
    start: int = 1,
    with_cover: bool = False,
    with_preview: bool = False,
) -> tuple[VhubVideoItem, ...]:
    out = []
    for i in range(start, start + count):
        out.append(
            VhubVideoItem(
                site_key=site_key,
                video_id=f"{prefix}-{i}",
                title=f"{prefix}-{i:03d} 示例视频标题 {i}",
                url=f"https://demo.example.invalid/{site_key}/{prefix}/{i}",
                cover_url=f"https://cdn.example.invalid/{site_key}/{prefix}/{i}.png" if with_cover else "",
                duration="15:00",
                badge="HD" if i % 2 else "中文字幕",
                code=f"{prefix}-{i:03d}",
                preview_url=f"https://cdn.example.invalid/{site_key}/prev/{i}.mp4" if with_preview else "",
            )
        )
    return tuple(out)


class _SpyCatalogLoader(QObject):
    loaded = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def __init__(self) -> None:
        super().__init__()
        self._seq = 0
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []

    def load_async(self, adapter, *, category="", page=1, query="", profile=None, cookies=None) -> str:
        self._seq += 1
        req_id = f"cat-{self._seq}"
        self.calls.append(
            {"req_id": req_id, "key": adapter.key, "category": category, "page": int(page), "query": query}
        )
        return req_id

    def cancel(self, req_id: str = "") -> None:
        self.cancelled.append(req_id)

    def shutdown(self) -> None:
        pass


class _NoopStreamResolver(QObject):
    resolved = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def resolve_async(self, *_a, **_kw) -> str:
        return "stream-noop"

    def cancel(self, *_a, **_kw) -> None:
        pass

    def shutdown(self) -> None:
        pass


class _NoopPlayerBridge(QObject):
    resolve_item_requested = Signal(object)
    playback_started = Signal(object)
    player_closed = Signal()

    def play_stream(self, *_a, **_kw) -> bool:
        return True

    def stop(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


# --------------------------------------------------------------------------- 1. Static hygiene & 34+ sources


def test_static_hygiene_sources_intact_and_zero_webengine_imports() -> None:
    for path in OWNED_PROD_FILES:
        src = path.read_text(encoding="utf-8")
        assert _HEX_LITERAL_RE.findall(src) == [], f"Hardcoded hex literal found in {path.name}"
        tree = ast.parse(src)
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "QtWebEngine" not in alias.name, f"Top-level WebEngine import in {path.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert "QtWebEngine" not in node.module, f"Top-level WebEngine import in {path.name}"

    # Verify vhub_player_bridge no longer defines a duplicate _safe_disconnect function
    bridge_tree = ast.parse((REPO_ROOT / "cozone/gui/studio/vhub_player_bridge.py").read_text(encoding="utf-8"))
    top_defs = {n.name for n in bridge_tree.body if isinstance(n, ast.FunctionDef)}
    assert "_safe_disconnect" not in top_defs
    assert callable(vpb_mod._safe_disconnect)
    assert callable(vb_mod._safe_disconnect)
    assert callable(vw_mod._safe_disconnect)
    assert callable(vs_mod._safe_disconnect)
    assert callable(vb_mod._ensure_wcag_contrast)
    assert callable(vw_mod._ensure_wcag_contrast)
    assert callable(vs_mod._ensure_wcag_contrast)

    # All 34+ VHub sources remain intact
    vhub_registry.reload_registry()
    active = vhub_registry.active_sources(lite_mode=False)
    assert len(active) >= 34, f"Expected >= 34 active VHub sources, got {len(active)}"

    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules


# --------------------------------------------------------------------------- 2. Helper deduplication & fallback


def test_wcag_contrast_and_safe_disconnect_delegation_and_fallback(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A. Fallback path works cleanly across all 4 themes & preserves alpha
    monkeypatch.setattr(vb_mod, "_theme_ensure_wcag_contrast", None)
    monkeypatch.setattr(vb_mod, "_theme_relative_luminance", None)
    monkeypatch.setattr(vb_mod, "_theme_wcag_contrast_ratio", None)
    for name in STUDIO_THEMES:
        studio_theme.apply(name, app=qapp)
        bg = studio_theme.color("card")
        low_contrast_fg = QColor(bg.red(), bg.green(), bg.blue(), 200)
        nudged = vb_mod._ensure_wcag_contrast(low_contrast_fg, bg, 4.5)
        assert isinstance(nudged, QColor)
        assert nudged.alpha() == 200
        assert vb_mod._contrast_ratio(nudged, bg) >= 4.5

    # B. Delegation path invokes canonical theme helper when present
    delegated_calls: list[tuple[QColor, QColor, float]] = []

    def _stub_theme_ensure(fg, bg, *, min_ratio=4.5, fallback_hex=None):
        delegated_calls.append((QColor(fg), QColor(bg), float(min_ratio)))
        return QColor(250, 250, 250)

    monkeypatch.setattr(vb_mod, "_theme_ensure_wcag_contrast", _stub_theme_ensure)
    res = vb_mod._ensure_wcag_contrast(QColor(20, 20, 20, 180), QColor(10, 10, 10), 7.0)
    assert len(delegated_calls) == 1
    assert delegated_calls[0][2] == 7.0
    assert res.red() == 250 and res.alpha() == 180

    # C. _safe_disconnect disconnects cleanly and suppresses RuntimeWarning on empty signals
    class _SigHost(QObject):
        ping = Signal(int)

    host = _SigHost()
    seen: list[int] = []
    host.ping.connect(seen.append)
    host.ping.emit(1)
    assert seen == [1]

    monkeypatch.setattr(vb_mod, "_kit_safe_disconnect", None)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        vb_mod._safe_disconnect(host.ping, seen.append)
        vb_mod._safe_disconnect(host.ping, seen.append)
        vb_mod._safe_disconnect(None)
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]
    host.ping.emit(2)
    assert seen == [1]

    # D. _safe_disconnect delegates to section_kit when present
    kit_calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(vb_mod, "_kit_safe_disconnect", lambda sig, slot=None: kit_calls.append((sig, slot)))
    vb_mod._safe_disconnect(host.ping, seen.append)
    assert kit_calls == [(host.ping, seen.append)]


# --------------------------------------------------------------------------- 3. Infinite scroll & manual pager


def test_vhub_infinite_scroll_threshold_dedup_and_manual_pager_intact(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vs_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vb_mod, "webengine_available", lambda: False)

    page1 = _make_items("src_scroll", "P1", 12)
    page2_dup = page1[0]
    page2_fresh = _make_items("src_scroll", "P2", 6)
    bg_calls: list[int] = []

    class _PagedAdapter(VhubSiteAdapter):
        key = "src_scroll"
        title = "滚动测试源"
        mirrors = ("https://demo.example.invalid",)
        requires_webengine_catalog = False
        requires_webengine_stream = False

        def categories(self) -> list[VhubCategory]:
            return [VhubCategory("all", "全部")]

        def fetch_catalog(self, category="", page=1, *, query="", session=None, cookies=None, stop=None):
            bg_calls.append(int(page))
            if int(page) == 2:
                return VhubCatalogPage(
                    site_key=self.key,
                    items=(page2_dup, *page2_fresh),
                    page=2,
                    has_next=False,
                )
            return VhubCatalogPage(site_key=self.key, items=page1, page=1, has_next=True)

    adapter = _PagedAdapter()
    entry = VhubSourceEntry(adapter.key, adapter.title, "builtin_maccms", True, "https://demo.example.invalid/api", False, "")
    monkeypatch.setattr(vhub_registry, "active_sources", lambda *, lite_mode=False: [entry])
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda k: adapter if k == adapter.key else None)

    loader = _SpyCatalogLoader()
    sec = VhubSection(catalog_loader=loader, stream_resolver=_NoopStreamResolver(), player_bridge=_NoopPlayerBridge())
    monkeypatch.setattr(sec.covers, "want", lambda *_a, **_kw: None)
    sec.resize(640, 380)
    sec.show()
    try:
        sec._select_source(adapter.key, force_reload=True)
        req1 = loader.calls[-1]["req_id"]
        loader.loaded.emit(req1, VhubCatalogPage(site_key=adapter.key, items=page1, page=1, has_next=True))
        _flush_qt(qapp)

        assert sec.body_stack.currentWidget() is sec.card_view
        assert sec.card_model.rowCount() == 12
        assert sec.pager.isVisible()
        assert sec.pager.label.text() == "第 1 页"
        assert sec.pager.prev.isEnabled() is False
        assert sec.pager.next.isEnabled() is True

        sec.card_view.doItemsLayout()
        qapp.processEvents()
        sb = sec.card_view.verticalScrollBar()
        assert sb.maximum() > 0

        # Scroll past 78% threshold -> smooth append without skeleton flash
        target_val = max(1, int(sb.maximum() * 0.85))
        sb.setValue(target_val)
        assert sec.body_stack.currentWidget() is sec.card_view
        assert _wait_until(qapp, lambda: sec.card_model.rowCount() == 18 and sec._append_worker is None)

        assert bg_calls == [2]
        assert len({it.video_id for it in sec.card_model.items()}) == 18
        assert sec._page == 2
        assert sec._has_next is False
        assert sec.pager.page == 2
        assert sec.pager.label.text() == "第 2 页"
        assert sec.pager.prev.isEnabled() is True
        assert sec.pager.next.isEnabled() is False
        assert sb.value() > 0
        assert "已加载全部 18 条" in sec.state.label.text()

        # Scrolling to bottom after has_next=False triggers zero additional fetches
        sb.setValue(sb.maximum())
        _flush_qt(qapp)
        assert bg_calls == [2]

        # Manual pager `< 上一页` still works intact!
        prev_loader_calls = len(loader.calls)
        QTest.mouseClick(sec.pager.prev, Qt.LeftButton)
        qapp.processEvents()
        assert len(loader.calls) == prev_loader_calls + 1
        assert loader.calls[-1]["page"] == 1
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


def test_vhub_underfilled_wheel_and_key_pull_retry_cancel_and_empty_streak(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vs_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vb_mod, "webengine_available", lambda: False)

    fail_p3 = {"enabled": True}
    p4_started = threading.Event()
    p4_gate = threading.Event()
    p4_stop_seen: list[bool] = []
    fetch_pages: list[tuple[str, int]] = []

    p1 = _make_items("src_a", "A1", 3)
    p2 = _make_items("src_a", "A2", 3)
    p3 = _make_items("src_a", "A3", 3)
    p4 = _make_items("src_a", "A4", 3)

    class _UnderfillAdapter(VhubSiteAdapter):
        def __init__(self, key: str, title: str, cats: list[VhubCategory]) -> None:
            self.key = key
            self.title = title
            self.mirrors = (f"https://{key}.example.invalid",)
            self.requires_webengine_catalog = False
            self.requires_webengine_stream = False
            self._cats = cats

        def categories(self) -> list[VhubCategory]:
            return list(self._cats)

        def fetch_catalog(self, category="", page=1, *, query="", session=None, cookies=None, stop=None):
            fetch_pages.append((category, int(page)))
            if int(page) == 2:
                return VhubCatalogPage(site_key=self.key, items=p2, page=2, has_next=True)
            if int(page) == 3:
                if fail_p3["enabled"]:
                    raise RuntimeError("HTTP 502 https://cdn.example.invalid/p3?token=SECRET_APPEND_TOK")
                return VhubCatalogPage(site_key=self.key, items=p3, page=3, has_next=True)
            if int(page) == 4:
                p4_started.set()
                p4_gate.wait(3.0)
                p4_stop_seen.append(bool(callable(stop) and stop()))
                return VhubCatalogPage(site_key=self.key, items=p4, page=4, has_next=True)
            # Duplicate-only pages for streak test
            return VhubCatalogPage(site_key=self.key, items=p1, page=int(page), has_next=True)

    ad_a = _UnderfillAdapter("src_a", "源甲", [VhubCategory("c1", "分类一"), VhubCategory("c2", "分类二")])
    ad_b = _UnderfillAdapter("src_b", "源乙", [VhubCategory("all", "全部")])
    entries = [
        VhubSourceEntry("src_a", "源甲", "builtin_maccms", True, "https://src_a.example.invalid", False, ""),
        VhubSourceEntry("src_b", "源乙", "builtin_maccms", True, "https://src_b.example.invalid", False, ""),
    ]
    monkeypatch.setattr(vhub_registry, "active_sources", lambda *, lite_mode=False: list(entries))
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda k: {"src_a": ad_a, "src_b": ad_b}.get(k))

    loader = _SpyCatalogLoader()
    sec = VhubSection(catalog_loader=loader, stream_resolver=_NoopStreamResolver(), player_bridge=_NoopPlayerBridge())
    monkeypatch.setattr(sec.covers, "want", lambda *_a, **_kw: None)
    # Large viewport so 3 cards do not overflow (sb.maximum() == 0)
    sec.resize(1100, 760)
    sec.show()
    try:
        sec._select_source("src_a", force_reload=True)
        loader.loaded.emit(
            loader.calls[-1]["req_id"],
            VhubCatalogPage(site_key="src_a", items=p1, page=1, has_next=True),
        )
        _flush_qt(qapp)

        sb = sec.card_view.verticalScrollBar()
        assert sb.maximum() == 0, "Expected underfilled viewport for 3 cards at 1100x760"

        # 1. Downward wheel pull on underfilled viewport appends page 2
        vp = sec.card_view.viewport()
        pos = QPointF(vp.rect().center())
        gpos = QPointF(vp.mapToGlobal(vp.rect().center()))
        wheel_down = QWheelEvent(pos, gpos, QPoint(0, 0), QPoint(0, -120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        QApplication.sendEvent(vp, wheel_down)
        assert _wait_until(qapp, lambda: sec.card_model.rowCount() == 6 and sec._append_worker is None)
        assert sec._page == 2
        assert sec.pager.page == 2

        # 2. Key_PageDown at bottom triggers page 3 -> failure preserves 6 cards, redacts token, offers Retry
        key_pgdn = QKeyEvent(QEvent.KeyPress, Qt.Key_PageDown, Qt.NoModifier)
        QApplication.sendEvent(sec.card_view, key_pgdn)
        assert _wait_until(qapp, lambda: sec._append_worker is None and "加载下一页失败" in sec.state.label.text())
        assert sec.body_stack.currentWidget() is sec.card_view
        assert sec.card_model.rowCount() == 6
        assert sec.state.button.isVisible()
        assert "SECRET_APPEND_TOK" not in sec.state.label.text()

        # 3. Inline Retry recovers page 3 cleanly (6 -> 9)
        fail_p3["enabled"] = False
        sec.state.button.click()
        assert _wait_until(qapp, lambda: sec.card_model.rowCount() == 9 and sec._append_worker is None)
        assert sec._page == 3
        assert sec.pager.page == 3

        # 4. In-flight page 4 append cancelled cleanly on category switch -> zero leaked A4 cards
        sb.setValue(sb.maximum())
        _flush_qt(qapp)
        wheel_down4 = QWheelEvent(pos, gpos, QPoint(0, 0), QPoint(0, -120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        QApplication.sendEvent(vp, wheel_down4)
        assert _wait_until(qapp, lambda: p4_started.is_set())
        sec._on_category_changed("c2")
        p4_gate.set()
        assert _wait_until(qapp, lambda: len(p4_stop_seen) == 1)
        assert p4_stop_seen == [True]

        c2_items = _make_items("src_a", "C2", 2)
        loader.loaded.emit(
            loader.calls[-1]["req_id"],
            VhubCatalogPage(site_key="src_a", items=c2_items, page=1, has_next=True),
        )
        _flush_qt(qapp)
        assert [it.video_id for it in sec.card_model.items()] == ["C2-1", "C2-2"]

        # 5. Consecutive duplicate-only pages cap via _MAX_EMPTY_APPEND_STREAK (2) -> stops has_next
        sec._apply_appended_page("src_a", 2, VhubCatalogPage(site_key="src_a", items=c2_items, page=2, has_next=True))
        assert sec._empty_append_streak == 1 and sec._has_next is True
        sec._apply_appended_page("src_a", 3, VhubCatalogPage(site_key="src_a", items=c2_items, page=3, has_next=True))
        assert sec._empty_append_streak == 2 and sec._has_next is False
        assert sec.pager.next.isEnabled() is False
    finally:
        p4_gate.set()
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 4. Bounded LRU cover caches


def test_vhub_widgets_bounded_lru_cover_pixmap_and_image_caps(qapp: QApplication) -> None:
    model = VhubCardModel()
    delegate = VhubCardDelegate()
    assert delegate._MAX_PIXMAP_CACHE <= 128
    assert delegate._MAX_PIXMAP_BYTES <= (48 << 20)
    assert model._MAX_COVERS <= 160

    delegate.set_pixmap_cache_limits(max_items=5, max_bytes=32 << 20)
    model.set_cover_cache_limits(max_items=6, max_bytes=32 << 20)

    items = _make_items("lru_src", "LRU", 10, with_cover=True)
    model.set_items(items)
    for i, it in enumerate(items):
        model.set_cover_image(it.cover_url, _make_cover_img(i), animate=False)

    # Model enforces max_items=6 and retains most recent 6 (indices 4..9), evicting 0..3
    assert model.cover_cache_count() == 6
    assert model.cover_cache_bytes() > 0
    assert model.cover_image(items[0].cover_url) is None
    assert model.cover_image(items[4].cover_url) is not None  # promotes index 4 to MRU!
    # Adding one more evicts index 5 (oldest), NOT promoted index 4
    model.set_cover_image(items[0].cover_url, _make_cover_img(99), animate=False)
    assert model.cover_cache_count() == 6
    assert model.cover_image(items[4].cover_url) is not None
    assert model.cover_image(items[5].cover_url) is None

    # Delegate enforces bounded LRU cap on supersampled decoded cover pixmaps
    canvas = QImage(340, 260, QImage.Format_ARGB32)
    opt = QStyleOptionViewItem()
    opt.rect = QRect(0, 0, delegate._cell_w, delegate._cell_h)
    painter = QPainter(canvas)
    try:
        for i in range(8):
            url = f"https://cdn.example.invalid/lru/{i}.png"
            delegate._supersampled_pixmap(url, _make_cover_img(i), 296, 167, 1.5)
            assert delegate.pixmap_cache_count() <= 5
        # Promote url #3 (currently oldest of 3..7) then insert #8 -> #4 evicted, #3 kept
        delegate._supersampled_pixmap("https://cdn.example.invalid/lru/3.png", _make_cover_img(3), 296, 167, 1.5)
        delegate._supersampled_pixmap("https://cdn.example.invalid/lru/8.png", _make_cover_img(8), 296, 167, 1.5)
        assert delegate.pixmap_cache_count() == 5
        cached_urls = {k[0] for k in delegate._pixmap_cache}
        assert "https://cdn.example.invalid/lru/3.png" in cached_urls
        assert "https://cdn.example.invalid/lru/4.png" not in cached_urls
        assert delegate.pixmap_cache_bytes() > 0

        # Tight byte cap enforces eviction cleanly
        one_pm_bytes = delegate.pixmap_cache_bytes() // max(1, delegate.pixmap_cache_count())
        delegate.set_pixmap_cache_limits(max_bytes=int(one_pm_bytes * 2.2))
        assert delegate.pixmap_cache_count() <= 2
        assert delegate.pixmap_cache_bytes() <= int(one_pm_bytes * 2.2)

        # Metric resize clears stale-dimension pixmaps immediately
        delegate.set_card_metrics(320, 180, 58, 332, 252)
        assert delegate.pixmap_cache_count() == 0
        assert delegate.pixmap_cache_bytes() == 0

        # prune_pixmap_cache drops unkept URLs only
        delegate.set_pixmap_cache_limits(max_items=10, max_bytes=32 << 20)
        delegate._supersampled_pixmap("https://keep.example/1.png", _make_cover_img(1), 320, 180, 1.0)
        delegate._supersampled_pixmap("https://drop.example/2.png", _make_cover_img(2), 320, 180, 1.0)
        removed = delegate.prune_pixmap_cache({"https://keep.example/1.png"})
        assert removed == 1
        assert delegate.pixmap_cache_count() == 1
    finally:
        painter.end()

    # prune_covers releases unkept QImages cleanly
    model.prune_covers({items[4].cover_url})
    assert model.cover_cache_count() == 1


# --------------------------------------------------------------------------- 5. Hover preview timer immediate stop


def test_hover_preview_timer_stops_immediately_on_scroll_wheel_leave_and_hide(qapp: QApplication) -> None:
    model = VhubCardModel()
    items = _make_items("prev_src", "PRV", 18, with_preview=True)
    model.set_items(items)
    delegate = VhubCardDelegate()
    view = VhubCardView(model, delegate)
    overlay = _VhubHoverPreviewOverlay(
        view,
        view,
        is_enabled_fn=lambda: True,
        headers_fn=lambda _it: ({}, False),
    )
    try:
        view.resize(640, 360)
        view.show()
        qapp.processEvents()
        sb = view.verticalScrollBar()
        assert sb.maximum() > 0

        # 1. Scrollbar valueChanged stops pending timer in 0ms
        overlay.on_hover_changed(0)
        assert overlay._timer.isActive() is True and overlay.is_pending is True
        sb.setValue(48)
        assert overlay._timer.isActive() is False and overlay.is_pending is False

        # 2. Wheel event stops pending timer in 0ms even at boundary
        sb.setValue(0)
        overlay.on_hover_changed(0)
        assert overlay._timer.isActive() is True
        vp = view.viewport()
        wheel = QWheelEvent(
            QPointF(vp.rect().center()),
            QPointF(vp.mapToGlobal(vp.rect().center())),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(vp, wheel)
        assert overlay._timer.isActive() is False and overlay.is_pending is False

        # 3. Leave event stops pending timer in 0ms
        overlay.on_hover_changed(0)
        assert overlay._timer.isActive() is True
        QCoreApplication.sendEvent(vp, QEvent(QEvent.Leave))
        assert overlay._timer.isActive() is False and overlay.is_pending is False

        # 4. Hide event stops pending timer in 0ms (even if hovered_row was -1)
        view._hovered_row = -1
        overlay.on_hover_changed(0)
        assert overlay._timer.isActive() is True
        view.hide()
        assert overlay._timer.isActive() is False and overlay.is_pending is False
    finally:
        overlay.shutdown()
        assert [t for t in overlay.findChildren(QTimer) if t.isActive()] == []
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 6. Cancel stale cover decode on switch


def test_stale_cover_decode_cancelled_and_pruned_on_source_and_category_switch(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vs_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vb_mod, "webengine_available", lambda: False)

    png_a = _make_png_bytes(1)
    png_b = _make_png_bytes(2)
    gate_a = threading.Event()
    started_a = threading.Event()
    stop_flags_a: list[bool] = []

    def _fake_fetch_cover(url: str, headers=None, stop=None, **_kw) -> bytes:
        if "/src_a/" in url:
            started_a.set()
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                if callable(stop) and stop():
                    stop_flags_a.append(True)
                    return b""
                if gate_a.wait(0.02):
                    break
            stop_flags_a.append(bool(callable(stop) and stop()))
            return png_a
        return png_b

    monkeypatch.setattr(vhub_registry, "fetch_cover_bytes", _fake_fetch_cover)

    class _SimpleAdapter(VhubSiteAdapter):
        def __init__(self, key: str, title: str, cats: list[VhubCategory]) -> None:
            self.key = key
            self.title = title
            self.mirrors = (f"https://{key}.example.invalid",)
            self.requires_webengine_catalog = False
            self.requires_webengine_stream = False
            self._cats = cats

        def categories(self) -> list[VhubCategory]:
            return list(self._cats)

    ad_a = _SimpleAdapter("src_a", "源甲", [VhubCategory("c1", "分类一"), VhubCategory("c2", "分类二")])
    ad_b = _SimpleAdapter("src_b", "源乙", [VhubCategory("all", "全部")])
    entries = [
        VhubSourceEntry("src_a", "源甲", "builtin_maccms", True, "https://src_a.example.invalid", False, ""),
        VhubSourceEntry("src_b", "源乙", "builtin_maccms", True, "https://src_b.example.invalid", False, ""),
    ]
    monkeypatch.setattr(vhub_registry, "active_sources", lambda *, lite_mode=False: list(entries))
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda k: {"src_a": ad_a, "src_b": ad_b}.get(k))

    loader = _SpyCatalogLoader()
    sec = VhubSection(catalog_loader=loader, stream_resolver=_NoopStreamResolver(), player_bridge=_NoopPlayerBridge())
    sec.resize(960, 560)
    sec.show()
    try:
        items_a = _make_items("src_a", "A", 4, with_cover=True)
        items_b = _make_items("src_b", "B", 4, with_cover=True)

        # Load Source A -> starts off-thread cover decode jobs
        sec._select_source("src_a", force_reload=True)
        loader.loaded.emit(
            loader.calls[-1]["req_id"],
            VhubCatalogPage(site_key="src_a", items=items_a, page=1, has_next=False),
        )
        assert _wait_until(qapp, lambda: started_a.is_set(), timeout_s=3.0)
        assert len(sec.covers._running) >= 1

        # Seed a decoded pixmap for Source A to prove cache pruning on switch
        sec.card_delegate._supersampled_pixmap(items_a[0].cover_url, _make_cover_img(1), 296, 167, 1.0)
        assert sec.card_delegate.pixmap_cache_count() == 1

        # Switch to Source B while Source A cover jobs are still in flight
        gen_before = sec._cover_gen
        sec._select_source("src_b", force_reload=True)
        assert sec._cover_gen > gen_before
        assert len(sec.covers._running) == 0
        assert len(sec.covers._waiting) == 0
        assert sec.card_delegate.pixmap_cache_count() == 0
        assert sec.card_model.cover_cache_count() == 0
        assert _wait_until(qapp, lambda: bool(stop_flags_a) and all(stop_flags_a), timeout_s=3.0)

        # Load Source B -> its covers decode cleanly while late Source A ready signal is dropped!
        loader.loaded.emit(
            loader.calls[-1]["req_id"],
            VhubCatalogPage(site_key="src_b", items=items_b, page=1, has_next=False),
        )
        assert _wait_until(qapp, lambda: sec.card_model.cover_image(items_b[0].cover_url) is not None, timeout_s=4.0)

        # Synthetic stale ready signal for Source A is rejected by _on_cover_ready
        stale_key = sec._cover_key_for(items_a[0])
        sec.covers._images[stale_key] = _make_cover_img(77)
        sec._on_cover_ready(stale_key)
        assert sec.card_model.cover_image(items_a[0].cover_url) is None

        # Category switch on Source A cancels pending cover jobs and prunes previous category pixmaps
        started_a.clear()
        stop_flags_a.clear()
        sec._select_source("src_a", force_reload=True)
        loader.loaded.emit(
            loader.calls[-1]["req_id"],
            VhubCatalogPage(site_key="src_a", items=items_a, page=1, has_next=False),
        )
        assert _wait_until(qapp, lambda: started_a.is_set(), timeout_s=3.0)
        sec.card_delegate._supersampled_pixmap(items_a[0].cover_url, _make_cover_img(2), 296, 167, 1.0)
        gen_cat = sec._cover_gen
        sec._on_category_changed("c2")
        assert sec._cover_gen > gen_cat
        assert len(sec.covers._running) == 0
        assert sec.card_delegate.pixmap_cache_count() == 0
        assert _wait_until(qapp, lambda: bool(stop_flags_a) and all(stop_flags_a), timeout_s=3.0)
    finally:
        gate_a.set()
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 7. Player bridge tracked-item LRU cap


def test_vhub_player_bridge_bounds_tracked_items_and_protects_current(qapp: QApplication) -> None:
    bridge = VhubPlayerBridge(None)
    try:
        items = _make_items("cap_src", "CAP", vpb_mod._MAX_TRACKED_ITEMS + 60)
        bridge._current_item = items[0]
        cur_vod = bridge._allocate_vod_id(items[0])
        for it in items[1:]:
            bridge._allocate_vod_id(it)
        assert len(bridge._item_by_vod_id) <= vpb_mod._MAX_TRACKED_ITEMS
        assert len(bridge._vod_id_by_identity) <= vpb_mod._MAX_TRACKED_ITEMS
        assert cur_vod in bridge._item_by_vod_id
        assert bridge._item_by_vod_id[cur_vod] is items[0]
    finally:
        bridge.shutdown()
        _flush_qt(qapp)
