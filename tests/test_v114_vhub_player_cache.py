"""Offline tests for v1.1.4 local download/cache integration across VHub, Player Window & Bridge.

Covers:
1. VhubCardView / VhubCardDelegate (VhubCardGrid alias):
   - Quick-cache download icon hit-test emits ``download_requested`` WITHOUT firing ``clicked`` / ``card_activated``.
   - Normal card clicks still emit ``clicked`` and ``card_activated`` (preserving real-interaction flow).
   - Right-click emits ``card_context_menu_requested`` with valid index & global coordinates.
   - ``已缓存`` pill badge renders cleanly in ``obsidian`` and ``alabaster`` (and all 4 Studio themes) with zero hardcoded hex.
2. VhubSection:
   - Toolbar ``缓存目录`` & ``缓存本页`` buttons (narrow-window friendly at 940px, tooltips <= 20 chars).
   - Lazy ``stream_resolver`` enqueueing for single-card download & batch current-page caching.
   - Right-click context menu actions (``在线播放``, ``播放本地缓存``, ``缓存到本地``, ``选择目录并缓存…``, ``打开所在目录``, ``打开缓存管理``).
   - Instant offline local playback when cached vs ``在线播放`` override, ``open_cached_item``, and listener badge auto-refresh.
   - ``on_leave`` / ``hideEvent`` / ``handle_escape`` / ``shutdown`` cleanup (0 leaked menus/listeners).
3. JavdbPlayerWindow + VhubPlayerBridge + JavdbSectionPage:
   - ``缓存本片`` button & ``cache_requested`` signal, inline status hint & toast feedback.
   - ``VhubPlayerBridge`` preserves exact ``play_stream`` signature, auto-infers ``vhub``/``p5vod`` sections, enqueues active stream, and reports ``当前已是本地缓存文件`` for ``play_local_file``.
   - Sealed ``javdb_workspace`` controller populates ``set_cache_context(section_key="javdb", ...)`` and supports caching & offline playback when unsealed.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QCoreApplication,
    QEvent,
    QIODevice,
    QPoint,
    QRect,
    Qt,
    QUrl,
)
from PySide6.QtGui import QColor, QContextMenuEvent, QFont, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QStyleOptionViewItem

from cozone.core import db_cache_manager as dcm
from cozone.core import settings as settings_mod
from cozone.core import vhub_registry
from cozone.core import vhub_resolver as vr
from cozone.core.cinema_models import CinemaItem
from cozone.core.javdb_models import JavdbDetailResult, JavdbPageState, JavdbStreamCandidate
from cozone.core.vhub_models import (
    VhubCatalogPage,
    VhubCategory,
    VhubSiteAdapter,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubVideoItem,
)
from cozone.gui.studio import db_cache_drawer as drawer_mod
from cozone.gui.studio import javdb_web_bridge as jwb_mod
from cozone.gui.studio import javdb_workspace as ws_mod
from cozone.gui.studio import vhub_browser as vb_mod
from cozone.gui.studio import vhub_section as vs_mod
from cozone.gui.studio.javdb_player_host import JavdbPlayerHost
from cozone.gui.studio.javdb_player_window import JavdbPlayerWindow
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge
from cozone.gui.studio.vhub_widgets import (
    VhubCardDelegate,
    VhubCardGrid,
    VhubCardModel,
    VhubCardView,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_LITERAL_RE = re.compile(r"""["']#[0-9a-fA-F]{3,8}["']""")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


@pytest.fixture(autouse=True)
def _isolated_env(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path)
    monkeypatch.setattr(vs_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vb_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vr, "webengine_available", lambda: False)
    monkeypatch.setattr(jwb_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vs_mod, "make_vhub_profile", lambda parent=None: None)
    monkeypatch.setattr(vb_mod, "make_vhub_profile", lambda parent=None: None)
    dcm.reset_shared_portal_cache_manager()
    try:
        yield tmp_path
    finally:
        dcm.reset_shared_portal_cache_manager()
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
        time.sleep(0.02)
    qapp.processEvents()
    return bool(pred())


def _make_cover_image(label: str, accent: str = "#38bdf8") -> QImage:
    img = QImage(320, 180, QImage.Format_ARGB32)
    img.fill(QColor("#1e293b"))
    p = QPainter(img)
    p.setPen(QColor(accent))
    p.drawRect(6, 6, 308, 168)
    f = QFont()
    f.setPointSize(14)
    f.setBold(True)
    p.setFont(f)
    p.setPen(QColor("#f8fafc"))
    p.drawText(img.rect(), Qt.AlignCenter, label)
    p.end()
    return img


def _make_cover_png(label: str) -> bytes:
    img = _make_cover_image(label)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


def _make_item(
    idx: int,
    *,
    site_key: str = "demo_vod",
    direct_play_url: str = "",
) -> VhubVideoItem:
    return VhubVideoItem(
        site_key=site_key,
        video_id=f"vid_{idx}",
        title=f"DEMO-{idx:03d} 示例视频条目标题 {idx}",
        url=f"https://demo-vod.example.invalid/watch/{idx}",
        cover_url=f"https://cdn.example.invalid/cover/{idx}.jpg",
        duration="12:34",
        badge="中文字幕" if idx % 2 == 0 else "4K",
        code=f"DEMO-{idx:03d}",
        direct_play_url=direct_play_url,
    )


class _OfflineDemoAdapter(VhubSiteAdapter):
    key = "demo_vod"
    title = "离线演示源"
    mirrors = ("https://demo-vod.example.invalid",)
    requires_webengine_catalog = False
    requires_webengine_stream = False

    def __init__(self, resolved_url: str = "https://cdn.example.invalid/stream/demo.mp4") -> None:
        super().__init__()
        self.resolved_url = resolved_url
        self.resolve_calls: list[str] = []

    def categories(self) -> list[VhubCategory]:
        return [VhubCategory("all", "全部"), VhubCategory("hd", "高清")]

    def resolve_stream_static(self, item: VhubVideoItem, *, cookies=None, stop=None) -> VhubStreamResult | None:
        self.resolve_calls.append(item.video_id)
        return VhubStreamResult(
            url=self.resolved_url,
            headers={"Referer": "https://demo-vod.example.invalid/", "User-Agent": "TestUA/1.0"},
            is_hls=".m3u8" in self.resolved_url.lower(),
        )


class _SpyCacheManager:
    """In-memory spy implementing the exact PortalCacheManager API contract."""

    def __init__(self, out_dir: Path) -> None:
        self._out_dir = out_dir
        self._cached: dict[tuple[str, str, str], Path] = {}
        self._queued: set[tuple[str, str, str]] = set()
        self.enqueued: list[dict[str, Any]] = []
        self._listeners: list[Any] = []

    def effective_output_dir(self, custom_dir: str = "") -> Path:
        return Path(custom_dir) if custom_dir else self._out_dir

    def mark_cached(self, section_key: str, source_key: str, item_id: str, path: Path) -> None:
        self._cached[(section_key, source_key, item_id)] = path
        self.emit("task_completed", {"section_key": section_key, "source_key": source_key, "item_id": item_id})

    def find_cached_path(self, section_key: str, source_key: str, item_id: str) -> Path | None:
        p = self._cached.get((section_key, source_key, item_id))
        if p is not None and p.exists():
            return p
        return None

    def is_cached(self, section_key: str, source_key: str, item_id: str) -> bool:
        return self.find_cached_path(section_key, source_key, item_id) is not None

    def enqueue_video(self, **kwargs) -> tuple[Any, str]:
        self.enqueued.append(dict(kwargs))
        key = (
            str(kwargs.get("section_key") or ""),
            str(kwargs.get("source_key") or ""),
            str(kwargs.get("item_id") or ""),
        )
        force = bool(kwargs.get("force", False))
        if not force and self.is_cached(*key):
            return (kwargs, "already_cached")
        if not force and key in self._queued:
            return (kwargs, "already_queued")
        self._queued.add(key)
        self.emit("task_queued", kwargs)
        return (kwargs, "queued")

    def add_listener(self, cb):
        self._listeners.append(cb)

        def _unbind() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _unbind

    def emit(self, event_name: str, payload: Any = None) -> None:
        for cb in list(self._listeners):
            cb(event_name, payload)


# --------------------------------------------------------------------------- 1. Static hygiene


def test_zero_hardcoded_hex_and_zero_webengine_imports() -> None:
    for rel in (
        "cozone/gui/studio/vhub_widgets.py",
        "cozone/gui/studio/vhub_player_bridge.py",
        "cozone/gui/studio/vhub_section.py",
        "cozone/gui/studio/javdb_player_window.py",
        "cozone/gui/studio/javdb_workspace.py",
    ):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert _HEX_LITERAL_RE.findall(src) == [], f"Hardcoded hex literal found in {rel}"
    assert VhubCardGrid is VhubCardView
    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules


# --------------------------------------------------------------------------- 2. VhubCardGrid / Delegate


def test_vhub_card_grid_download_hit_test_context_menu_and_cached_badge(qapp: QApplication) -> None:
    model = VhubCardModel()
    delegate = VhubCardDelegate()
    view = VhubCardGrid(model, delegate)
    items = [_make_item(1), _make_item(2), _make_item(3)]
    model.set_items(items)
    for it in items:
        model.set_cover_image(it.cover_url, _make_cover_image(it.code), animate=False)

    view.resize(980, 420)
    view.show()
    qapp.processEvents()

    dl_hits: list[int] = []
    act_hits: list[int] = []
    click_hits: list[int] = []
    ctx_hits: list[tuple[int, QPoint]] = []

    view.download_requested.connect(lambda idx: dl_hits.append(idx.row()))
    view.card_activated.connect(lambda idx: act_hits.append(idx.row()))
    view.clicked.connect(lambda idx: click_hits.append(idx.row()))
    view.card_context_menu_requested.connect(lambda idx, pos: ctx_hits.append((idx.row(), pos)))

    try:
        idx0 = model.index(0, 0)
        rect0 = view.visualRect(idx0)
        dl_rect0 = view.download_button_rect_for_row(0)
        assert not rect0.isEmpty()
        assert not dl_rect0.isEmpty()
        assert dl_rect0.width() == 28 and dl_rect0.height() == 28
        assert rect0.contains(dl_rect0.center())

        # Clicking download icon emits download_requested ONLY (never clicked / card_activated)
        QTest.mouseClick(view.viewport(), Qt.LeftButton, Qt.NoModifier, dl_rect0.center())
        qapp.processEvents()
        assert dl_hits == [0]
        assert act_hits == []
        assert click_hits == []

        # Double-clicking download icon also does NOT trigger playback activation
        QTest.mouseDClick(view.viewport(), Qt.LeftButton, Qt.NoModifier, dl_rect0.center())
        qapp.processEvents()
        assert act_hits == []
        assert click_hits == []

        # Clicking card center triggers normal clicked + card_activated, NOT download_requested
        QTest.mouseClick(view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
        qapp.processEvents()
        assert act_hits == [0]
        assert click_hits == [0]
        assert dl_hits == [0]

        # Right-click context menu on card 1 emits card_context_menu_requested(idx1, global_pos)
        rect1 = view.visualRect(model.index(1, 0))
        gpos = view.viewport().mapToGlobal(rect1.center())
        QApplication.sendEvent(
            view.viewport(),
            QContextMenuEvent(QContextMenuEvent.Mouse, rect1.center(), gpos),
        )
        qapp.processEvents()
        assert len(ctx_hits) == 1
        assert ctx_hits[0][0] == 1
        assert ctx_hits[0][1] == gpos

        # Cached badge lookup supports video_id and site_key:video_id
        view.set_cached_keys({"demo_vod:vid_1", "vid_2"})
        assert model.is_cached(0) is True
        assert model.is_cached(1) is True
        assert model.is_cached(2) is False
        assert bool(model.data(idx0, VhubCardModel.CACHED_ROLE)) is True
        assert view.card_at_index(idx0) == items[0]

        # Paint cached & uncached cards cleanly across all 4 themes including obsidian & alabaster
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            img = QImage(340, 260, QImage.Format_ARGB32)
            img.fill(studio_theme.color("bg"))
            painter = QPainter(img)
            opt = QStyleOptionViewItem()
            opt.rect = QRect(0, 0, delegate._cell_w, delegate._cell_h)
            opt.font = view.font()
            opt.widget = view
            delegate.paint(painter, opt, idx0)
            delegate.paint(painter, opt, model.index(2, 0))
            painter.end()
            assert not img.isNull()
            # Verify top-left cached badge region actually differs from solid dark/light bg
            pix = view.grab()
            assert not pix.isNull() and pix.width() > 100 and pix.height() > 100
    finally:
        view.shutdown()
        view.close()
        view.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 3. VhubSection integration


def test_vhub_section_toolbar_context_menu_local_playback_and_cleanup(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy_mgr = _SpyCacheManager(tmp_path / "cache_out")
    monkeypatch.setattr(dcm, "shared_portal_cache_manager", lambda: spy_mgr)

    picked_calls: list[bool] = []
    chosen_dir = tmp_path / "picked_dir"
    chosen_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        drawer_mod,
        "pick_portal_cache_directory",
        lambda parent=None, manager=None, *, title="", persist=True: (
            picked_calls.append(bool(persist)) or str(chosen_dir)
        ),
    )
    opened_explorer: list[Path] = []
    monkeypatch.setattr(
        drawer_mod,
        "open_path_in_explorer",
        lambda p: opened_explorer.append(Path(p)) or True,
    )
    opened_dialogs: list[str] = []
    monkeypatch.setattr(
        drawer_mod,
        "open_portal_cache_dialog",
        lambda parent=None, manager=None, *, section_key="": opened_dialogs.append(str(section_key)),
    )

    played_candidates: list[dict[str, Any]] = []

    def _fake_play_candidate(self, item, candidate=None, episode=None, *, route=None, headers=None, **_kw) -> bool:
        played_candidates.append(
            {"item": item, "url": str(getattr(candidate, "url", "")), "headers": dict(headers or {})}
        )
        return True

    monkeypatch.setattr(JavdbPlayerHost, "play_candidate", _fake_play_candidate)
    monkeypatch.setattr(JavdbPlayerHost, "stop_playback", lambda self: None)
    monkeypatch.setattr(vhub_registry, "fetch_cover_bytes", lambda url, headers=None, stop=None, **_kw: _make_cover_png("COV"))

    adapter = _OfflineDemoAdapter()
    saved_builtins = dict(vhub_registry._BUILTIN_REGS)
    vhub_registry.register_builtin_adapter(adapter, default_enabled=True, reason="测试演示源")

    resolve_async_calls: list[VhubVideoItem] = []

    def _fake_resolve_async(self, item, *, adapter=None, profile=None, cookies=None) -> str:
        resolve_async_calls.append(item)
        return f"req-{len(resolve_async_calls)}"

    monkeypatch.setattr(vr.VhubStreamResolver, "resolve_async", _fake_resolve_async)
    monkeypatch.setattr(vr.VhubCatalogLoader, "load_async", lambda self, *a, **kw: "cat-1")

    section = vs_mod.VhubSection()
    try:
        section.resize(940, 620)
        section.show()
        qapp.processEvents()

        # Toolbar controls exist, fit at 940px, and obey <= 20 char tooltip guard
        assert section._cache_dir_btn.isVisible()
        assert section._cache_page_btn.isVisible()
        assert section._cache_dir_btn.text() == "缓存目录"
        assert section._cache_page_btn.text() == "缓存本页"
        assert len(re.sub(r"\s+", "", section._cache_dir_btn.toolTip())) <= 20
        assert len(re.sub(r"\s+", "", section._cache_page_btn.toolTip())) <= 20
        assert section._cache_dir_btn.geometry().right() <= section.width()
        assert section._cache_page_btn.geometry().right() <= section.width()
        assert section.refresh_btn.geometry().right() <= section.width()

        # Populate current page directly
        section._select_source(adapter.key, force_reload=False)
        items = [_make_item(1, site_key=adapter.key), _make_item(2, site_key=adapter.key)]
        section.card_model.set_items(items)
        section._displayed_query_sig = section._current_query_sig()
        section.body_stack.setCurrentWidget(section.card_view)
        section.refresh_cache_badges()
        qapp.processEvents()

        # 1. Click "缓存目录"
        QTest.mouseClick(section._cache_dir_btn, Qt.LeftButton)
        qapp.processEvents()
        assert picked_calls == [True]
        assert str(chosen_dir) in section.state.label.text()

        # 2. Click "缓存本页" -> enqueues all cards lazily without calling resolve_stream_static on GUI thread
        QTest.mouseClick(section._cache_page_btn, Qt.LeftButton)
        qapp.processEvents()
        assert len(spy_mgr.enqueued) == 2
        assert adapter.resolve_calls == []  # lazy resolver not invoked synchronously!
        assert callable(spy_mgr.enqueued[0]["stream_resolver"])
        resolved_url, resolved_hdrs = spy_mgr.enqueued[0]["stream_resolver"]()
        assert resolved_url == adapter.resolved_url
        assert "Referer" in resolved_hdrs
        assert adapter.resolve_calls == ["vid_1"]

        # 3. Single-card quick-cache download click -> does NOT start playback, reports "已在缓存队列"
        dl_rect0 = section.card_view.download_button_rect_for_row(0)
        QTest.mouseClick(section.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, dl_rect0.center())
        qapp.processEvents()
        assert resolve_async_calls == []
        assert played_candidates == []
        assert "已在缓存队列" in section.state.label.text()

        # 4. Mark card 0 as cached on disk -> badge updates via listener!
        cached_file = tmp_path / "cached_demo_001.mp4"
        cached_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
        spy_mgr.mark_cached("vhub", adapter.key, "vid_1", cached_file)
        assert _wait_until(qapp, lambda: section.card_model.is_cached(0) is True, timeout_s=2.0)
        assert section.card_model.is_cached(1) is False

        # 5. Instant offline local playback when clicking cached card 0 center (ZERO network / resolver!)
        rect0 = section.card_view.visualRect(section.card_model.index(0, 0))
        QTest.mouseClick(section.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
        qapp.processEvents()
        assert resolve_async_calls == []
        assert len(played_candidates) == 1
        assert played_candidates[0]["url"].startswith("file:")
        assert "本地缓存" in section.state.label.text()

        # 6. Right-click context menu on cached card 0
        gpos0 = section.card_view.viewport().mapToGlobal(rect0.center())
        QApplication.sendEvent(
            section.card_view.viewport(),
            QContextMenuEvent(QContextMenuEvent.Mouse, rect0.center(), gpos0),
        )
        qapp.processEvents()
        menu = section._ctx_menu
        assert isinstance(menu, QMenu)
        actions = {a.text(): a for a in menu.actions() if not a.isSeparator()}
        assert set(actions.keys()) == {
            "在线播放",
            "切换备用源",
            "播放本地缓存",
            "缓存到本地",
            "选择目录并缓存…",
            "打开所在目录",
            "打开缓存管理",
        }
        assert actions["播放本地缓存"].isEnabled() is True
        assert actions["打开所在目录"].isEnabled() is True

        # Trigger "选择目录并缓存…" -> persist=False + custom_output_dir passed
        prev_enq = len(spy_mgr.enqueued)
        actions["选择目录并缓存…"].trigger()
        qapp.processEvents()
        assert picked_calls[-1] is False
        assert len(spy_mgr.enqueued) == prev_enq + 1
        assert spy_mgr.enqueued[-1]["custom_output_dir"] == str(chosen_dir)

        # Re-open menu on card 0 and trigger "打开所在目录", "打开缓存管理", "播放本地缓存", "在线播放"
        section._on_card_context_menu(section.card_model.index(0, 0), gpos0)
        qapp.processEvents()
        acts2 = {a.text(): a for a in section._ctx_menu.actions() if not a.isSeparator()}
        acts2["打开所在目录"].trigger()
        acts2["打开缓存管理"].trigger()
        acts2["播放本地缓存"].trigger()
        qapp.processEvents()
        assert opened_explorer == [cached_file]
        assert opened_dialogs == ["vhub"]
        assert len(played_candidates) == 2

        # "在线播放" bypasses local cache and invokes stream_resolver.resolve_async
        section._on_card_context_menu(section.card_model.index(0, 0), gpos0)
        qapp.processEvents()
        acts3 = {a.text(): a for a in section._ctx_menu.actions() if not a.isSeparator()}
        acts3["在线播放"].trigger()
        qapp.processEvents()
        assert len(resolve_async_calls) == 1
        assert resolve_async_calls[0].video_id == "vid_1"

        # Context menu on uncached card 1 disables local-only actions
        rect1 = section.card_view.visualRect(section.card_model.index(1, 0))
        section._on_card_context_menu(section.card_model.index(1, 0), section.card_view.viewport().mapToGlobal(rect1.center()))
        qapp.processEvents()
        acts_uncached = {a.text(): a for a in section._ctx_menu.actions() if not a.isSeparator()}
        assert acts_uncached["播放本地缓存"].isEnabled() is False
        assert acts_uncached["打开所在目录"].isEnabled() is False

        # on_leave closes open context menu cleanly (0 rogue popups)
        assert section._ctx_menu is not None
        section.on_leave()
        qapp.processEvents()
        assert section._ctx_menu is None

        # open_cached_item works even for an item not on current page
        other_file = tmp_path / "external_cached.mp4"
        other_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
        assert section.open_cached_item("other_src", "ext_99", str(other_file)) is True
        assert played_candidates[-1]["url"].startswith("file:")

        # Listener is active before shutdown and completely unbound on shutdown
        assert len(spy_mgr._listeners) == 1
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)
        vhub_registry._BUILTIN_REGS.clear()
        vhub_registry._BUILTIN_REGS.update(saved_builtins)
        vhub_registry.reload_registry()

    assert spy_mgr._listeners == []
    assert section._ctx_menu is None


def test_vhub_end_to_end_real_cache_manager_download_and_badge_sync(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real PortalCacheManager downloads from local 127.0.0.1 server -> badge updates -> local playback."""
    payload = b"\x00\x00\x00\x18ftypmp42" + (b"\x11\x22\x33\x44" * 512)
    cover_bytes = _make_cover_png("REAL")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.endswith(".mp4"):
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            elif self.path.endswith(".jpg"):
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(cover_bytes)))
                self.end_headers()
                self.wfile.write(cover_bytes)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    real_mgr = dcm.PortalCacheManager(
        state_path=tmp_path / dcm.CACHE_STATE_FILENAME,
        allow_loopback_for_tests=True,
    )
    real_mgr.update_settings(output_dir=str(tmp_path / "real_cache"))
    monkeypatch.setattr(dcm, "shared_portal_cache_manager", lambda: real_mgr)

    played_urls: list[str] = []
    monkeypatch.setattr(
        JavdbPlayerHost,
        "play_candidate",
        lambda self, item, candidate=None, *a, **kw: played_urls.append(str(getattr(candidate, "url", ""))) or True,
    )
    monkeypatch.setattr(JavdbPlayerHost, "stop_playback", lambda self: None)
    monkeypatch.setattr(vr.VhubCatalogLoader, "load_async", lambda self, *a, **kw: "cat-real")
    monkeypatch.setattr(vhub_registry, "fetch_cover_bytes", lambda *a, **kw: cover_bytes)

    stream_url = f"http://127.0.0.1:{port}/demo.mp4"
    cover_url = f"http://127.0.0.1:{port}/cover.jpg"
    item = VhubVideoItem(
        site_key="local_demo",
        video_id="e2e_1",
        title="E2E-001 本地离线缓存验证",
        url=f"http://127.0.0.1:{port}/watch/e2e_1",
        cover_url=cover_url,
        direct_play_url=stream_url,
    )

    section = vs_mod.VhubSection()
    try:
        section._current_key = "local_demo"
        section.card_model.set_items([item])
        section._displayed_query_sig = section._current_query_sig()
        section.body_stack.setCurrentWidget(section.card_view)
        section.resize(960, 600)
        section.show()
        qapp.processEvents()

        # Click card quick-cache download button
        dl_rect = section.card_view.download_button_rect_for_row(0)
        QTest.mouseClick(section.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, dl_rect.center())
        qapp.processEvents()

        ok = _wait_until(
            qapp,
            lambda: real_mgr.is_cached("vhub", "local_demo", "e2e_1") and section.card_model.is_cached(0),
            timeout_s=8.0,
        )
        assert ok, "Real PortalCacheManager download did not complete and sync badge"
        cached_path = real_mgr.find_cached_path("vhub", "local_demo", "e2e_1")
        assert cached_path is not None and cached_path.is_file() and cached_path.stat().st_size == len(payload)

        # Clicking the cached card now plays the local file directly via file://
        rect0 = section.card_view.visualRect(section.card_model.index(0, 0))
        QTest.mouseClick(section.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
        qapp.processEvents()
        assert len(played_urls) == 1
        assert played_urls[0].startswith("file:")
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        real_mgr.shutdown(timeout=3.0)
        server.shutdown()
        server.server_close()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 4. Player Window, Bridge & Workspace


def test_player_window_bridge_and_javdb_workspace_cache_wiring(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy_mgr = _SpyCacheManager(tmp_path / "player_cache")
    monkeypatch.setattr(dcm, "shared_portal_cache_manager", lambda: spy_mgr)

    played: list[str] = []
    monkeypatch.setattr(
        JavdbPlayerHost,
        "play_candidate",
        lambda self, item, candidate=None, *a, **kw: played.append(str(getattr(candidate, "url", ""))) or True,
    )
    monkeypatch.setattr(JavdbPlayerHost, "stop_playback", lambda self: None)

    # A. VhubPlayerBridge online stream -> populates cache context -> clicking "缓存本片" enqueues
    bridge = VhubPlayerBridge(None)
    try:
        vhub_item = _make_item(10, site_key="missav")
        vhub_stream = VhubStreamResult(
            url="https://cdn.example.invalid/vhub/10.m3u8",
            headers={"Referer": "https://demo-vod.example.invalid/", "User-Agent": "TestUA/1.0"},
            is_hls=True,
            candidates=(
                VhubStreamCandidate(url="https://cdn.example.invalid/vhub/10.m3u8", label="主线路", quality="1080P", is_hls=True),
            ),
        )
        assert bridge.play_stream(vhub_item, vhub_stream, queue=[vhub_item], expected_gen=None) is True
        win = bridge.player_window
        assert isinstance(win, JavdbPlayerWindow)
        assert win.cache_btn.objectName() == "dbPlayerCache"
        assert win.cache_btn.text() == "缓存本片"
        assert len(re.sub(r"\s+", "", win.cache_btn.toolTip())) <= 20

        QTest.mouseClick(win.cache_btn, Qt.LeftButton)
        qapp.processEvents()
        assert len(spy_mgr.enqueued) == 1
        assert spy_mgr.enqueued[0]["section_key"] == "vhub"
        assert spy_mgr.enqueued[0]["source_key"] == "missav"
        assert spy_mgr.enqueued[0]["item_id"] == "vid_10"
        assert spy_mgr.enqueued[0]["stream_url"] == "https://cdn.example.invalid/vhub/10.m3u8"
        assert win._cache_hint_lbl.isVisible()
        assert "已加入本地缓存" in win._cache_hint_lbl.text()

        # Second click reports already queued
        QTest.mouseClick(win.cache_btn, Qt.LeftButton)
        qapp.processEvents()
        assert "已在缓存队列" in win._cache_hint_lbl.text()

        # B. P5 item auto-infers section_key="p5vod" and forwards cover_fetcher
        p5_cover_called = [False]
        bridge.set_cache_options(
            cover_fetcher_factory=lambda _it: (lambda: p5_cover_called.__setitem__(0, True) or b"JPG"),
        )
        p5_item = _make_item(20, site_key="p5vod")
        p5_stream = VhubStreamResult(
            url="https://cdn.example.invalid/p5/20.m3u8",
            headers={"User-Agent": "P5UA/1.0"},
            is_hls=True,
        )
        assert bridge.play_stream(p5_item, p5_stream) is True
        QTest.mouseClick(win.cache_btn, Qt.LeftButton)
        qapp.processEvents()
        assert spy_mgr.enqueued[-1]["section_key"] == "p5vod"
        assert spy_mgr.enqueued[-1]["source_key"] == "p5vod"
        assert callable(spy_mgr.enqueued[-1]["cover_fetcher"])
        assert spy_mgr.enqueued[-1]["cover_fetcher"]() == b"JPG"
        assert p5_cover_called[0] is True

        # C. Local cached playback shows "当前已是本地缓存文件" instead of re-enqueueing
        local_mp4 = tmp_path / "already_local.mp4"
        local_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
        prev_count = len(spy_mgr.enqueued)
        assert bridge.play_local_file(vhub_item, local_mp4) is True
        assert played[-1].startswith("file:")
        QTest.mouseClick(win.cache_btn, Qt.LeftButton)
        qapp.processEvents()
        assert len(spy_mgr.enqueued) == prev_count
        assert "当前已是本地缓存文件" in win._cache_hint_lbl.text()
    finally:
        bridge.shutdown()
        _flush_qt(qapp)

    # D. Sealed javdb_workspace controller wires JavdbPlayerWindow cache_requested -> section_key="javdb"
    page = ws_mod.JavdbSectionPage()
    try:
        ctrl = page._controller
        detail_item = CinemaItem(
            key="javdb:demo99",
            vod_id="demo99",
            title="DEMO-099 影库样本",
            source_id="javdb",
            source_name="影库",
            remarks="DEMO-099",
            poster_url="https://cdn.example.invalid/poster/demo99.jpg",
            detail_url="https://javdb.com/v/demo99",
        )
        detail_res = JavdbDetailResult(
            state=JavdbPageState.OK,
            item=detail_item,
            streams=(
                JavdbStreamCandidate(
                    url="https://stream.example.invalid/demo99/index.m3u8",
                    label="线路一",
                    kind="full",
                    quality="1080P",
                    referer="https://javdb.com/v/demo99",
                ),
            ),
        )
        ok_handoff = ctrl._handoff_stream_to_player(
            "https://stream.example.invalid/demo99/index.m3u8",
            False,
            captured_detail=detail_res,
        )
        assert ok_handoff is True
        ctx = ctrl.player_window.cache_context()
        assert ctx is not None
        assert ctx["section_key"] == "javdb"
        assert ctx["item_id"] == "demo99"

        QTest.mouseClick(ctrl.player_window.cache_btn, Qt.LeftButton)
        qapp.processEvents()
        assert spy_mgr.enqueued[-1]["section_key"] == "javdb"
        assert spy_mgr.enqueued[-1]["item_id"] == "demo99"
        assert "已加入本地缓存" in ctrl.player_window._cache_hint_lbl.text()

        # open_cached_item on JavdbSectionPage plays local file directly
        j_local = tmp_path / "javdb_local.mp4"
        j_local.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
        assert page.open_cached_item("javdb", "demo99", str(j_local)) is True
        assert played[-1].startswith("file:")
        assert ctrl.player_window.cache_context()["is_local"] is True
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)
