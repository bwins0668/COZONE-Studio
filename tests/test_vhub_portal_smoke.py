"""vhub section smoke (v0.95, offscreen, zero network, zero QtWebEngine).

Verifies the v0.95 native UI and standalone player workflow:
* provider registration in db_portal beside JavDB / 漫画;
* ``has_native_surface() is False`` (restoring portal veil and FadeSlideStack transitions);
* single-row ``VhubSourceBar`` showing strictly active enabled sources (zero dead chips);
* initial ``VhubGridSkeleton`` -> ``VhubCardView`` (16:9 HiDPI cards + DPR-aware covers);
* category / overflow category / search / paging / refresh routing;
* Lite fallback notice on WebEngine-only sources;
* card click -> in-place resolving state -> ``VhubPlayerBridge.play_stream`` handoff;
* click-again and Esc cancellation of in-place stream resolution;
* ``challenge_required`` -> ``VhubGateDialog`` -> ``verified`` auto-retry;
* ``VhubSourceDrawer`` toggle, concurrent latency probe, custom source validation/add/remove;
* zero active animation clocks when idle / left, and zero ``QtWebEngine`` imports.
"""
from __future__ import annotations

import sys
import time
from typing import Any

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QCheckBox, QPushButton

from cozone.core.vhub_models import (
    VhubCatalogPage,
    VhubCategory,
    VhubSiteAdapter,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubVideoItem,
    validate_vhub_url,
)
from cozone.core.vhub_registry import VhubSourceEntry
from cozone.gui.studio import vhub_section as vs
from cozone.gui.studio.db_portal import get_db_section
from cozone.gui.studio.db_section import iter_db_sections, section_has_native_surface
from cozone.gui.studio.vhub_widgets import VhubSourceDrawer

# 1x1 gray PNG for offline cover decoding (zero network)
_TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108020000009077"
    "53de0000000c4944415408d763f8cfc000000301010018dd8db00000000049"
    "454e44ae426082"
)


class _StubAdapter(VhubSiteAdapter):
    def __init__(
        self,
        key: str,
        title: str,
        base: str,
        *,
        req_we_cat: bool = False,
        req_we_stream: bool = False,
        cats: list[VhubCategory] | None = None,
    ) -> None:
        self.key = key
        self.title = title
        self.mirrors = (base,)
        self.requires_webengine_catalog = req_we_cat
        self.requires_webengine_stream = req_we_stream
        self._cats = list(
            cats
            or [
                VhubCategory("new", "最新"),
                VhubCategory("hot", "热门"),
                VhubCategory("sub", "中文字幕"),
            ]
        )

    def categories(self) -> list[VhubCategory]:
        return list(self._cats)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        return f"{root}/{category or 'new'}?page={page}"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        return f"{root}/search?wd={query}&page={page}"


class _FakeCatalogLoader(QObject):
    loaded = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []
        self._seq = 0
        self.shut = False

    def load_async(self, adapter, *, category="", page=1, query="", profile=None, cookies=None) -> str:
        self._seq += 1
        req_id = f"cat-{self._seq}"
        self.calls.append(
            {
                "req_id": req_id,
                "key": adapter.key,
                "category": category,
                "page": page,
                "query": query,
                "profile": profile,
                "cookies": cookies,
            }
        )
        return req_id

    def cancel(self, request_id: str = "") -> None:
        self.cancelled.append(request_id)

    def shutdown(self) -> None:
        self.shut = True


class _FakeStreamResolver(QObject):
    resolved = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []
        self._seq = 0
        self.shut = False

    def resolve_async(self, item, *, adapter=None, profile=None, cookies=None) -> str:
        self._seq += 1
        req_id = f"stream-{self._seq}"
        self.calls.append(
            {
                "req_id": req_id,
                "item": item,
                "adapter_key": adapter.key if adapter is not None else "",
                "profile": profile,
                "cookies": cookies,
            }
        )
        return req_id

    def cancel(self, request_id: str = "") -> None:
        self.cancelled.append(request_id)

    def shutdown(self) -> None:
        self.shut = True


class _FakePlayerBridge(QObject):
    resolve_item_requested = Signal(object)
    playback_started = Signal(object)
    player_closed = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.played: list[tuple[Any, Any, list[Any]]] = []
        self.stopped = False
        self.shut = False

    def play_stream(self, item, stream, *, queue=()) -> bool:
        self.played.append((item, stream, list(queue)))
        self.playback_started.emit(item)
        return True

    def stop(self) -> None:
        self.stopped = True

    def shutdown(self) -> None:
        self.shut = True


def _sample_items(site_key: str = "vod1", count: int = 4) -> list[VhubVideoItem]:
    return [
        VhubVideoItem(
            site_key=site_key,
            video_id=f"vid-{i}",
            title=f"测试视频标题 ABC-{100 + i} 高清完整版中文字幕演示条目",
            url=f"https://vod.example.org/play/{i}",
            cover_url=f"https://cdn.example.org/cover-{i}.jpg",
            duration=f"01:2{i}:30",
            badge="中文字幕" if i % 2 == 0 else "4K",
            code=f"ABC-{100 + i}",
            preview_url=f"https://cdn.example.org/preview-{i}.mp4" if i == 0 else "",
            cover_headers=(("Referer", "https://vod.example.org/"),),
            direct_play_url=f"https://stream.example.org/hls/{i}/index.m3u8",
        )
        for i in range(count)
    ]


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture
def env(qapp, monkeypatch):
    from cozone.gui.studio import vhub_browser as vb

    # Keep WebEngine disabled so zero QtWebEngine modules are ever imported
    monkeypatch.setattr(vs, "webengine_available", lambda: False)
    monkeypatch.setattr(vs, "make_vhub_profile", lambda parent=None: None)
    monkeypatch.setattr(vb, "webengine_available", lambda: False)
    monkeypatch.setattr(vb, "make_vhub_profile", lambda parent=None: None)

    adapters: dict[str, VhubSiteAdapter] = {
        "missav": _StubAdapter("missav", "MissAV", "https://missav.ws", req_we_cat=True, req_we_stream=False),
        "vod1": _StubAdapter("vod1", "极光点播", "https://vod.example.org/api.php/provide/vod/"),
        "web2": _StubAdapter("web2", "公开影视", "https://web2.example.org"),
    }
    entries: list[VhubSourceEntry] = [
        VhubSourceEntry("missav", "MissAV", "builtin_web", True, "https://missav.ws", True, "动态网页源"),
        VhubSourceEntry("vod1", "极光点播", "builtin_maccms", True, "https://vod.example.org/api.php/provide/vod/", False, "直连 JSON"),
        VhubSourceEntry("web2", "公开影视", "builtin_web", True, "https://web2.example.org", False, "直连网页"),
        VhubSourceEntry("off_src", "已关闭源", "builtin_web", False, "https://off.example.org", False, "用户关闭"),
        VhubSourceEntry("mw", "MW", "archived_legacy", False, "", False, "私有接口，无公开入口"),
    ]
    cover_requests: list[tuple[str, dict[str, str] | None]] = []

    def fake_active(*, lite_mode: bool = False) -> list[VhubSourceEntry]:
        out = [e for e in entries if e.enabled and e.kind != "archived_legacy"]
        if lite_mode:
            out = [e for e in out if not e.requires_webengine]
        return out

    def fake_all() -> list[VhubSourceEntry]:
        return list(entries)

    def fake_get_adapter(key: str) -> VhubSiteAdapter | None:
        return adapters.get(key)

    def fake_set_enabled(key: str, enabled: bool) -> None:
        for idx, e in enumerate(entries):
            if e.key == key:
                entries[idx] = VhubSourceEntry(
                    e.key, e.title, e.kind, bool(enabled), e.entry_url, e.requires_webengine, e.reason, e.latency_ms
                )
                return
        raise KeyError(key)

    def fake_add_custom(title: str, url: str, *, kind: str = "auto", key: str | None = None) -> VhubSourceEntry:
        safe = validate_vhub_url(url)
        k = key or f"custom_{len(entries)}"
        resolved_kind = "custom_maccms" if "provide/vod" in safe else "custom_web"
        entry = VhubSourceEntry(k, title, resolved_kind, True, safe, False, "自定义源")
        entries[:] = [e for e in entries if e.key != k] + [entry]
        adapters[k] = _StubAdapter(k, title, safe)
        return entry

    def fake_remove_custom(key: str) -> bool:
        before = len(entries)
        entries[:] = [e for e in entries if e.key != key]
        adapters.pop(key, None)
        return len(entries) != before

    def fake_probe(key: str, **_kw) -> tuple[bool, int, str]:
        return (True, 118, "可用") if key in adapters else (False, 0, "不可达")

    def fake_fetch_cover(url: str, headers=None, stop=None) -> bytes:
        cover_requests.append((url, dict(headers) if headers else None))
        return _TINY_PNG

    monkeypatch.setattr(vs.vhub_registry, "active_sources", fake_active)
    monkeypatch.setattr(vs.vhub_registry, "all_manageable_sources", fake_all)
    monkeypatch.setattr(vs.vhub_registry, "get_adapter", fake_get_adapter)
    monkeypatch.setattr(vs.vhub_registry, "set_source_enabled", fake_set_enabled)
    monkeypatch.setattr(vs.vhub_registry, "add_custom_source", fake_add_custom)
    monkeypatch.setattr(vs.vhub_registry, "remove_custom_source", fake_remove_custom)
    monkeypatch.setattr(vs.vhub_registry, "probe_source_latency", fake_probe)
    monkeypatch.setattr(vs.vhub_registry, "fetch_cover_bytes", fake_fetch_cover)

    cat_loader = _FakeCatalogLoader()
    stream_resolver = _FakeStreamResolver()
    player_bridge = _FakePlayerBridge()

    widget = vs.VhubSection(
        catalog_loader=cat_loader,
        stream_resolver=stream_resolver,
        player_bridge=player_bridge,
    )
    widget.resize(1120, 740)

    yield {
        "widget": widget,
        "cat_loader": cat_loader,
        "stream_resolver": stream_resolver,
        "player_bridge": player_bridge,
        "entries": entries,
        "cover_requests": cover_requests,
    }

    widget.shutdown()
    widget.setParent(None)
    widget.deleteLater()
    qapp.processEvents()


def test_provider_registered() -> None:
    prov = get_db_section("vhub")
    assert prov is not None and prov.enabled
    assert prov.title == "聚合视频"
    keys = [p.key for p in iter_db_sections() if p.enabled]
    # v1.1.3: 聚合视频 is first (portal default); the JavDB section is sealed off
    assert keys[0] == "vhub" and "comic" in keys
    assert "javdb" not in keys


def test_section_has_no_native_surface(env) -> None:
    widget: vs.VhubSection = env["widget"]
    assert widget.has_native_surface() is False
    assert section_has_native_surface(widget) is False


def test_single_row_source_bar_excludes_dead_and_disabled_chips(env) -> None:
    widget: vs.VhubSection = env["widget"]
    bar = widget.source_bar
    keys = bar.source_keys()
    assert keys == ["missav", "vod1", "web2"]
    assert "off_src" not in keys
    assert "mw" not in keys

    ys = set()
    for k in keys:
        btn = bar.button_for(k)
        assert isinstance(btn, QPushButton) and btn.isCheckable()
        assert btn.height() == 32
        ys.add(bar.rect_for(k).y())
    assert len(ys) == 1  # single row!
    assert bar.manage_button.objectName() == "vhubSourceManageBtn"

    bar.set_latency("vod1", True, 125)
    assert bar.is_animating() is False


def test_first_enter_prefers_lite_compatible_source_and_populates_cards(env, qapp) -> None:
    widget: vs.VhubSection = env["widget"]
    cat_loader: _FakeCatalogLoader = env["cat_loader"]
    assert cat_loader.calls == []  # nothing fetched prior to on_enter

    widget.on_enter()
    assert widget.current_source_key == "vod1"  # Lite mode skips WebEngine-only missav first
    assert widget.body_stack.currentWidget() is widget.skeleton
    assert len(cat_loader.calls) == 1
    req = cat_loader.calls[0]
    assert req["key"] == "vod1" and req["page"] == 1

    items = _sample_items("vod1", count=4)
    dyn_cats = (
        VhubCategory("all", "全部"),
        VhubCategory("act", "动作"),
        VhubCategory("doc", "纪录"),
    )
    cat_loader.loaded.emit(
        req["req_id"],
        VhubCatalogPage(site_key="vod1", items=tuple(items), page=1, has_next=True, categories=dyn_cats),
    )

    assert widget.body_stack.currentWidget() is widget.card_view
    assert widget.card_model.rowCount() == 4
    assert "4 条" in widget.state.label.text()
    assert widget.pager.next.isEnabled() is True
    assert widget._seg is not None and list(widget._seg._buttons.keys()) == ["all", "act", "doc"]
    widget.on_leave()


def test_category_search_paging_and_refresh_routing(env) -> None:
    widget: vs.VhubSection = env["widget"]
    cat_loader: _FakeCatalogLoader = env["cat_loader"]
    widget.on_enter()
    cat_loader.calls.clear()

    widget._on_page(2)
    assert cat_loader.calls[-1]["page"] == 2

    widget._on_category_changed("hot")
    assert cat_loader.calls[-1]["category"] == "hot"
    assert cat_loader.calls[-1]["page"] == 1

    widget.search_edit.setText("ABC-101")
    widget._on_search()
    assert cat_loader.calls[-1]["query"] == "ABC-101"
    assert cat_loader.calls[-1]["page"] == 1

    widget._on_refresh()
    assert len(cat_loader.calls) == 4
    widget.on_leave()


def test_lite_notice_on_webengine_only_source(env) -> None:
    widget: vs.VhubSection = env["widget"]
    cat_loader: _FakeCatalogLoader = env["cat_loader"]
    widget.on_enter()
    cat_loader.calls.clear()

    widget.source_bar.select("missav", emit=True)
    assert widget.current_source_key == "missav"
    assert cat_loader.calls == []  # never fires loader for WebEngine-only source on Lite
    assert widget.body_stack.currentWidget() is widget.empty_state
    assert "完整版" in widget.empty_state.title_lbl.text()
    assert widget.empty_state.action_btn is not None
    widget.on_leave()


def test_card_click_resolves_and_launches_native_player_with_queue(env, qapp) -> None:
    widget: vs.VhubSection = env["widget"]
    cat_loader: _FakeCatalogLoader = env["cat_loader"]
    stream_resolver: _FakeStreamResolver = env["stream_resolver"]
    player_bridge: _FakePlayerBridge = env["player_bridge"]
    cover_requests: list = env["cover_requests"]

    widget.on_enter()
    req_id = cat_loader.calls[-1]["req_id"]
    items = _sample_items("vod1", count=4)
    cat_loader.loaded.emit(
        req_id,
        VhubCatalogPage(site_key="vod1", items=tuple(items), page=1, has_next=False),
    )

    # Bounded wait for offline cover PictureQueue decoding
    deadline = time.monotonic() + 5.0
    while widget.card_model.cover_image(items[1].cover_url) is None and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.03)
    assert widget.card_model.cover_image(items[1].cover_url) is not None
    assert any(hdrs and hdrs.get("Referer") == "https://vod.example.org/" for _u, hdrs in cover_requests)

    # Click card #1 -> enters in-place resolving state
    idx1 = widget.card_model.index(1, 0)
    widget._on_card_clicked(idx1)
    assert widget.card_model.is_resolving(1) is True
    assert len(stream_resolver.calls) == 1
    sreq = stream_resolver.calls[-1]
    assert sreq["item"] == items[1]

    # Resolve succeeds -> launches standalone native player with queue
    stream = VhubStreamResult(
        url=items[1].direct_play_url,
        headers={"Referer": "https://vod.example.org/"},
        is_hls=True,
        candidates=(VhubStreamCandidate(url=items[1].direct_play_url, label="HD", quality="HD", is_hls=True),),
        title=items[1].title,
        code=items[1].code,
    )
    stream_resolver.resolved.emit(sreq["req_id"], stream)
    assert widget.card_model.is_resolving(1) is False
    assert len(player_bridge.played) == 1
    played_item, played_stream, played_queue = player_bridge.played[0]
    assert played_item == items[1]
    assert played_stream == stream
    assert len(played_queue) == 4
    widget.on_leave()


def test_click_again_and_escape_cancel_resolving(env) -> None:
    widget: vs.VhubSection = env["widget"]
    cat_loader: _FakeCatalogLoader = env["cat_loader"]
    stream_resolver: _FakeStreamResolver = env["stream_resolver"]

    widget.on_enter()
    items = _sample_items("vod1", count=3)
    cat_loader.loaded.emit(
        cat_loader.calls[-1]["req_id"],
        VhubCatalogPage(site_key="vod1", items=tuple(items), page=1, has_next=False),
    )

    idx0 = widget.card_model.index(0, 0)
    widget._on_card_clicked(idx0)
    req0 = stream_resolver.calls[-1]["req_id"]
    assert widget.card_model.is_resolving(0) is True

    # Rapid double-click (< 450ms) on the resolving card does NOT self-cancel
    widget._on_card_clicked(idx0)
    assert widget.card_model.is_resolving(0) is True
    assert req0 not in stream_resolver.cancelled

    # Deliberate second click (>= 450ms) cancels stream resolution cleanly
    widget._resolving_started_at -= 0.5
    widget._on_card_clicked(idx0)
    assert widget.card_model.is_resolving(0) is False
    assert req0 in stream_resolver.cancelled

    # Pressing Escape while resolving cancels and consumes Escape
    idx1 = widget.card_model.index(1, 0)
    widget._on_card_clicked(idx1)
    req1 = stream_resolver.calls[-1]["req_id"]
    assert widget.handle_escape() is True
    assert widget.card_model.is_resolving(1) is False
    assert req1 in stream_resolver.cancelled

    # Pressing Escape when idle returns False so portal can close
    assert widget.handle_escape() is False
    widget.on_leave()


def test_challenge_opens_gate_and_verified_auto_retries(env) -> None:
    widget: vs.VhubSection = env["widget"]
    cat_loader: _FakeCatalogLoader = env["cat_loader"]
    stream_resolver: _FakeStreamResolver = env["stream_resolver"]

    widget.on_enter()
    items = _sample_items("vod1", count=2)
    cat_loader.loaded.emit(
        cat_loader.calls[-1]["req_id"],
        VhubCatalogPage(site_key="vod1", items=tuple(items), page=1, has_next=False),
    )

    widget._on_card_clicked(widget.card_model.index(0, 0))
    req0 = stream_resolver.calls[-1]["req_id"]
    stream_resolver.challenge_required.emit(req0, items[0].url, "cloudflare")

    assert widget._gate_dialog is not None
    assert not widget.verify_btn.isHidden()

    # Completing verification hides verify button and automatically retries stream resolution
    widget._gate_dialog.verified.emit(items[0].url)
    assert widget.verify_btn.isHidden()
    assert len(stream_resolver.calls) == 2
    assert stream_resolver.calls[-1]["item"] == items[0]
    widget.on_leave()


def test_failure_shows_retry_button(env) -> None:
    widget: vs.VhubSection = env["widget"]
    cat_loader: _FakeCatalogLoader = env["cat_loader"]
    widget.on_enter()
    req0 = cat_loader.calls[-1]["req_id"]
    cat_loader.failed.emit(req0, "连接超时")
    assert "连接超时" in widget.state.label.text()
    assert not widget.state.button.isHidden()

    widget._on_retry()
    assert len(cat_loader.calls) == 2
    widget.on_leave()


def test_source_drawer_manage_validate_probe_and_escape(env, qapp) -> None:
    widget: vs.VhubSection = env["widget"]
    widget.on_enter()

    drawer: VhubSourceDrawer = widget.open_source_drawer()
    assert drawer.isVisible()
    assert widget.handle_escape() is True
    assert not drawer.isVisible()

    # Re-open and test validation error on private/forbidden URL
    drawer = widget.open_source_drawer()
    drawer.name_edit.setText("内网测试")
    drawer.url_edit.setText("http://127.0.0.1/api.php/provide/vod/")
    drawer.add_btn.click()
    assert not drawer.error_lbl.isHidden() and drawer.error_lbl.text()

    # Add valid custom MacCMS source
    drawer.name_edit.setText("我的点播")
    drawer.url_edit.setText("https://myvod.example.org/api.php/provide/vod/")
    drawer.add_btn.click()
    assert drawer.error_lbl.isHidden()
    assert any(k.startswith("custom_") for k in widget.source_bar.source_keys())

    # Disable an active source via checkbox -> removed from active VhubSourceBar
    chk = drawer.findChild(QCheckBox, "vhubToggle_web2")
    assert chk is not None and chk.isChecked()
    chk.setChecked(False)
    assert "web2" not in widget.source_bar.source_keys()

    # Probe latency off-thread -> updates latency label
    drawer.probe_one("vod1")
    deadline = time.monotonic() + 5.0
    while drawer._latency_labels["vod1"].text() in ("--", "测速中…") and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.03)
    assert "118 ms" in drawer._latency_labels["vod1"].text()
    drawer.close()
    widget.on_leave()


def test_idle_zero_active_animations_on_leave(env) -> None:
    widget: vs.VhubSection = env["widget"]
    widget.on_enter()
    widget.on_leave()
    assert widget.source_bar.is_animating() is False
    assert widget.card_view.is_animating() is False
    assert widget.skeleton.is_animating() is False


def test_smoke_never_imports_webengine() -> None:
    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules
