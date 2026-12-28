"""COZONE Studio v1.9.0 H04 regression suite:
- LiveLogoStore & LiveEpgService `_closed` session leak prevention, outside-lock LRU session
  eviction close, and `durable._replace` retry resilience on transient Windows sharing violations.
- `page_live` cold-import decoupling (`live_probe`, `live_youtube_resolver`, `live_epg`,
  `famelack_catalog` moved to module `__getattr__` + `globals()`-first lookup, `NO_EPG_TEXT`
  inlined) with 100% `monkeypatch.setattr(page_live, ...)` compatibility.
- Lazy `@property` `epg_service` & `custom_source_store` (getter/setter/deleter + no-op
  `shutdown()` when uninstantiated), deferred hidden Tab 1 (`dir_page` + `_LAZY_DIR_TAB_ATTRS`
  on-demand realization without `__init__` or post-`shutdown()` recursion), single `_load_prefs()`
  on init + cold seed load, and deferred `_sync_dpi_control_heights()` until first `showEvent`
  (or explicit post-init call).
- `LiveHubPage.eventFilter` O(1) `_HANDLED_LIVE_FILTER_EVENTS` fast-path before `shiboken6.isValid`.
- Minimized window `_bg_health_timer` pause, `_run_bg_health_refresh()` guard, floating `Qt.Tool`
  overlay hiding (`_fs_drawer`, `_keypad_osd`, `_stage_osd`), and cadence restoration on unminimize.
- `_yt_resolve_workers` Qt receiver-context connection + `release(worker)` + `_qt_valid(self)` guard.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMainWindow, QWidget

from cozone.core import cinema_proxy, durable, live_catalog, live_epg
from cozone.core.live_catalog import LiveChannel
from cozone.core.live_epg import LiveEpgService, LiveLogoStore
from cozone.core.live_health import LiveHealthStore, save_live_prefs
from cozone.gui import qthreads
from cozone.gui.studio import page_live as PL
from cozone.gui.studio.page_live import LiveHubPage
from tests import qt_helpers
from tools import privacy_gate

ROOT = Path(__file__).resolve().parents[1]
OWNED_FILES = (
    ROOT / "cozone" / "core" / "live_epg.py",
    ROOT / "cozone" / "gui" / "studio" / "page_live.py",
    Path(__file__).resolve(),
)


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, ticks: int = 6) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _wait_until(app: QApplication, predicate, timeout_ms: int = 4000) -> None:
    elapsed = 0
    while not predicate() and elapsed < timeout_ms:
        QTest.qWait(15)
        app.processEvents()
        elapsed += 15
    assert predicate()


class _FakeHost:
    def __init__(self, out_dir: str = "") -> None:
        self.s = SimpleNamespace(proxy_for=lambda _name: "", out_dir=out_dir)

    def analyse_text(self, text: str) -> dict:
        return {"count": 0, "text": text}


def _make_channel(
    key: str = "nhk_hd",
    name: str = "NHK World",
    *,
    url: str = "https://93.184.216.34/live/nhk.m3u8",
    source_type: str = "hls",
    country: str = "日本",
    category: str = "新闻资讯",
) -> LiveChannel:
    return LiveChannel(
        key=key,
        name=name,
        provider="Public",
        country=country,
        language="日语",
        category=category,
        url=url,
        source_type=source_type,
    )


# ---------------------------------------------------------------------------
# 0. Static Hygiene: LF/No-BOM, Privacy Gate & Zero Bare Lazy Globals in AST
# ---------------------------------------------------------------------------


def test_v190_h04_static_hygiene_and_ast_guards() -> None:
    needles = privacy_gate.words()
    for path in OWNED_FILES:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {path.name}"
        assert b"\r" not in raw, f"CRLF found in {path.name}"
        if needles:
            assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), (
                f"privacy_gate hit in {path.name}"
            )

    # Verify live_epg.py has zero bare os.replace calls (must use durable._replace)
    epg_tree = ast.parse((ROOT / "cozone" / "core" / "live_epg.py").read_text(encoding="utf-8"))
    bare_os_replace = [
        node.lineno
        for node in ast.walk(epg_tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "os"
        and node.func.attr == "replace"
    ]
    assert bare_os_replace == [], f"Bare os.replace found in live_epg.py at lines: {bare_os_replace}"

    # Verify page_live.py has zero bare references to lazy-exported module symbols
    pl_tree = ast.parse((ROOT / "cozone" / "gui" / "studio" / "page_live.py").read_text(encoding="utf-8"))
    lazy_keys = set(PL._LAZY_MODULE_ATTRS)
    bare_lazy_refs = [
        (node.lineno, node.id)
        for node in ast.walk(pl_tree)
        if isinstance(node, ast.Name) and node.id in lazy_keys
    ]
    assert bare_lazy_refs == [], f"Bare lazy symbol references in page_live.py: {bare_lazy_refs}"


# ---------------------------------------------------------------------------
# 1. LiveLogoStore & LiveEpgService: _closed Leak Guard, Outside-Lock LRU
#    Session Eviction & durable._replace Sharing-Violation Retry
# ---------------------------------------------------------------------------


def test_live_logo_store_and_epg_service_closed_session_leak_prevention_and_lru_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live_catalog, "validate_public_http_url", lambda u, **_kw: u)

    created_sessions: list[object] = []

    class _SpySession:
        def __init__(self, proxy_url: str = "") -> None:
            self.proxy_url = proxy_url
            self.trust_env = True
            self.cookies = SimpleNamespace(set_policy=lambda _p: None)
            self.closed = False
            self.closed_while_locked: bool | None = None
            self.owner_lock: threading.Lock | None = None
            created_sessions.append(self)

        def mount(self, _prefix: str, _adapter: object) -> None:
            return None

        def close(self) -> None:
            if self.owner_lock is not None:
                self.closed_while_locked = self.owner_lock.locked()
            self.closed = True

    monkeypatch.setattr(cinema_proxy, "_PublicSession", lambda: _SpySession(""))
    monkeypatch.setattr(cinema_proxy, "_PublicProxiedSession", lambda p: _SpySession(p))

    # A) LiveLogoStore: outside-lock LRU eviction + post-shutdown _closed leak prevention
    logo_store = LiveLogoStore(tmp_path / "logos")
    try:
        direct = logo_store._get_session(None)
        direct.owner_lock = logo_store._session_lock
        proxied_list = []
        for idx in range(6):
            ps = logo_store._get_session(f"http://127.0.0.1:808{idx}")
            ps.owner_lock = logo_store._session_lock
            proxied_list.append(ps)
        # Re-assign owner_lock before eviction check by adding two more proxies
        for ps in proxied_list:
            ps.owner_lock = logo_store._session_lock
        for idx in (6, 7):
            ps = logo_store._get_session(f"http://127.0.0.1:808{idx}")
            ps.owner_lock = logo_store._session_lock
            proxied_list.append(ps)

        assert len(logo_store._proxied_sessions) == 4
        evicted_logo = [s for s in proxied_list[:4] if s.closed]
        assert len(evicted_logo) >= 2
        # Evicted sessions wrapped with owner_lock MUST have been closed OUTSIDE _session_lock
        assert proxied_list[2].closed is True
        assert proxied_list[2].closed_while_locked is False
        assert proxied_list[3].closed is True
        assert proxied_list[3].closed_while_locked is False
    finally:
        logo_store.shutdown()

    assert logo_store._closed is True
    assert logo_store._direct_session is None
    assert len(logo_store._proxied_sessions) == 0

    # Late worker thread calling _get_session after shutdown() MUST raise and NOT recreate sessions
    before_cnt = len(created_sessions)
    with pytest.raises((RuntimeError, InterruptedError)):
        logo_store._get_session(None)
    with pytest.raises((RuntimeError, InterruptedError)):
        logo_store._get_session("http://127.0.0.1:9090")
    assert logo_store._direct_session is None
    assert len(logo_store._proxied_sessions) == 0
    assert len(created_sessions) == before_cnt

    # prefetch() after shutdown() must early-return without queuing or inflight mutation
    ready_hits: list[str] = []
    logo_store.prefetch("https://93.184.216.34/icon.png", on_ready=ready_hits.append)
    assert logo_store._inflight == set()
    assert ready_hits == []

    # B) LiveEpgService: outside-lock LRU eviction + post-shutdown _get_session guard
    svc = LiveEpgService(
        cache_path=tmp_path / "epg-cache.json",
        logo_dir=tmp_path / "svc-logos",
        cache_load_defer_sec=0.0,
    )
    svc.wait_for_cache(timeout=2.0)
    epg_proxied = []
    for idx in range(svc._MAX_PROXIED_SESSIONS + 3):
        s = svc._get_session(f"http://127.0.0.1:91{idx:02d}")
        s.owner_lock = svc._session_lock
        epg_proxied.append(s)
        for prev in epg_proxied:
            prev.owner_lock = svc._session_lock

    assert len(svc._proxied_sessions) == svc._MAX_PROXIED_SESSIONS
    assert epg_proxied[1].closed is True
    assert epg_proxied[1].closed_while_locked is False

    svc.shutdown()
    assert svc._closed is True
    assert svc.logos._closed is True
    assert svc._direct_session is None
    assert len(svc._proxied_sessions) == 0

    before_epg_cnt = len(created_sessions)
    with pytest.raises((RuntimeError, InterruptedError)):
        svc._get_session(None)
    with pytest.raises((RuntimeError, InterruptedError)):
        svc._get_session("http://127.0.0.1:9999")
    assert svc._direct_session is None
    assert len(svc._proxied_sessions) == 0
    assert len(created_sessions) == before_epg_cnt


def test_live_epg_and_logo_disk_writes_retry_via_durable_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(durable, "_sleep", sleeps.append)

    real_os_replace = os.replace
    busy_remaining = [2]

    def _flaky_busy_replace(src, dst) -> None:
        if busy_remaining[0] > 0:
            busy_remaining[0] -= 1
            err = PermissionError("sharing violation")
            err.winerror = 32
            raise err
        real_os_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_busy_replace)

    # 1) LiveLogoStore._put_disk retries transient PermissionError via durable._replace
    store = LiveLogoStore(tmp_path / "logos-durable")
    try:
        url = "https://93.184.216.34/station.png"
        payload = b"\x89PNG\r\n\x1a\nfake-logo"
        store._put_disk(url, payload)
        disk_fp = store.cache_dir / store._disk_name(url)
        assert disk_fp.read_bytes() == payload
        assert busy_remaining[0] == 0
        assert len(sleeps) == 2
        assert list(store.cache_dir.glob("*.tmp")) == []
    finally:
        store.shutdown()

    # 2) LiveEpgService.save_cache retries transient PermissionError via durable._replace
    busy_remaining[0] = 2
    sleeps.clear()
    now_ts = 1_760_000_000.0
    xmltv = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b"<tv><channel id=\"nhk.jp\"><display-name>NHK World</display-name></channel>"
        b'<programme start="20251009080000 +0000" stop="20251009100000 +0000" channel="nhk.jp">'
        b"<title>Newsline</title></programme></tv>"
    )
    cache_fp = tmp_path / "epg-durable.json"
    svc = LiveEpgService(cache_path=cache_fp, logo_dir=tmp_path / "epg-logos", cache_load_defer_sec=0.0)
    try:
        svc.wait_for_cache(timeout=2.0)
        assert svc.ingest_xmltv_bytes(xmltv, now_ts=now_ts) == 1
        assert svc.save_cache(now_ts=now_ts) is True
        assert cache_fp.is_file()
        assert busy_remaining[0] == 0
        assert len(sleeps) == 2
        assert list(cache_fp.parent.glob("*.tmp")) == []
    finally:
        svc.shutdown()


# ---------------------------------------------------------------------------
# 2. page_live Cold-Import Isolation + Module __getattr__ & monkeypatch Compat
# ---------------------------------------------------------------------------


def test_page_live_cold_import_skips_heavy_core_modules_and_supports_monkeypatch(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe_code = (
        "import json, sys; "
        "import cozone.gui.studio.page_live as pl; "
        "lazy_mods = ("
        "'cozone.core.live_probe', "
        "'cozone.core.live_youtube_resolver', "
        "'cozone.core.live_epg', "
        "'cozone.core.famelack_catalog'"
        "); "
        "loaded_on_import = [m for m in lazy_mods if m in sys.modules]; "
        "from PySide6.QtWidgets import QApplication; "
        "from types import SimpleNamespace; "
        "app = QApplication.instance() or QApplication([]); "
        "host = SimpleNamespace(s=SimpleNamespace(proxy_for=lambda _n: '')); "
        "page = pl.LiveHubPage(host, auto_probe=False); "
        "loaded_on_init = [m for m in lazy_mods if m in sys.modules]; "
        "no_epg = pl.NO_EPG_TEXT; "
        "page.shutdown(); "
        "loaded_on_shutdown = [m for m in lazy_mods if m in sys.modules]; "
        "print(json.dumps({"
        "'on_import': loaded_on_import, "
        "'on_init': loaded_on_init, "
        "'on_shutdown': loaded_on_shutdown, "
        "'no_epg': no_epg"
        "}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    import json

    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert report["on_import"] == []
    assert report["on_init"] == []
    assert report["on_shutdown"] == []
    assert report["no_epg"] == "暂无节目单"
    assert PL.NO_EPG_TEXT == live_epg.NO_EPG_TEXT == "暂无节目单"

    # Module __getattr__ resolves all lazy exports & raises AttributeError for unknown names
    for sym in PL._LAZY_MODULE_ATTRS:
        assert getattr(PL, sym) is not None
    with pytest.raises(AttributeError):
        _ = PL.__getattr__("NON_EXISTENT_H04_ATTR")

    # globals()-first lookup honors monkeypatch.setattr(page_live, ...) across probe / yt / epg / famelack
    probe_hits: list[int] = []
    monkeypatch.setattr(PL, "probe_channels", lambda chans, **_kw: (probe_hits.append(len(chans)), [])[1])
    monkeypatch.setattr(
        PL,
        "classify_live_failure",
        lambda error="": (PL.LiveHealthStatus.RESTRICTED, f"custom:{error}"),
    )
    yt_hits: list[str] = []
    monkeypatch.setattr(PL, "is_youtube_live_url", lambda u: str(u).startswith("https://yt.example/"))
    monkeypatch.setattr(
        PL,
        "resolve_youtube_live_hls",
        lambda u, **_kw: (yt_hits.append(u), SimpleNamespace(ok=False, offline=True, error="休播测试"))[1],
    )

    store = LiveHealthStore(tmp_path / "mp-health.json")
    page = LiveHubPage(
        _FakeHost(),
        health_store=store,
        auto_probe=False,
        prefs_path=tmp_path / "mp-prefs.json",
    )
    try:
        assert page._is_network_or_http_error(None, "403") is True
        page.set_channels((_make_channel("c1", "Channel 1"),), "loaded")
        page.show()
        _flush(qapp)
        page.reprobe_channels()
        _wait_until(qapp, lambda: not page._probe_workers and len(probe_hits) == 1)
        assert probe_hits == [1]

        yt_ch = _make_channel("yt1", "Custom YT", url="https://yt.example/live1", source_type="stream")
        page.play_channel(yt_ch)
        _wait_until(qapp, lambda: not page._is_resolving_youtube)
        assert yt_hits == ["https://yt.example/live1"]
        assert "休播测试" in page._failure_message
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        store.close()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 3. Lazy epg_service / custom_source_store / dir_page (_LAZY_DIR_TAB_ATTRS),
#    Single _load_prefs() & Deferred _sync_dpi_control_heights()
# ---------------------------------------------------------------------------


def test_lazy_epg_custom_sources_dir_tab_single_load_prefs_and_deferred_dpi_sync(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefs_fp = tmp_path / "cold-prefs.json"
    save_live_prefs({"last_source_key": "featured", "use_live_proxy": False}, prefs_fp)

    load_prefs_calls: list[int] = []
    orig_load_prefs = LiveHubPage._load_prefs

    def _spy_load_prefs(self) -> dict:
        load_prefs_calls.append(1)
        return orig_load_prefs(self)

    monkeypatch.setattr(LiveHubPage, "_load_prefs", _spy_load_prefs)

    epg_inits: list[LiveEpgService] = []

    def _fake_epg_cls() -> LiveEpgService:
        inst = LiveEpgService(
            cache_path=tmp_path / "lazy-epg.json",
            logo_dir=tmp_path / "lazy-logos",
            cache_load_defer_sec=0.0,
        )
        epg_inits.append(inst)
        return inst

    custom_inits: list[object] = []
    real_cs_cls = PL.LiveCustomSourceStore

    def _fake_cs_cls():
        inst = real_cs_cls(tmp_path / "lazy-custom.json")
        custom_inits.append(inst)
        return inst

    monkeypatch.setattr(PL, "LiveEpgService", _fake_epg_cls)
    monkeypatch.setattr(PL, "LiveCustomSourceStore", _fake_cs_cls)

    store = LiveHealthStore(tmp_path / "cold-health.json")
    page = LiveHubPage(
        _FakeHost(),
        health_store=store,
        auto_probe=True,
        prefs_path=prefs_fp,
    )
    monkeypatch.setattr(PL, "probe_channels", lambda *_a, **_kw: [])
    try:
        # 1) Immediately after __init__:
        # - _load_prefs() called exactly once
        # - _dpi_sync_pending is True (deferred layout sizing)
        # - _epg_service and _custom_source_store are None (0 eager instantiations)
        # - Tab 1 (dir_page) is NOT built (_side_stack has only Tab 0)
        assert len(load_prefs_calls) == 1
        assert page.last_watched_channel_snapshot() is None
        assert len(load_prefs_calls) == 1, "last_watched_channel_snapshot must not re-read prefs after init"
        assert page._dpi_sync_pending is True
        assert page._epg_service is None and epg_inits == []
        assert page._custom_source_store is None and custom_inits == []
        assert page._side_stack.count() == 1
        for attr in LiveHubPage._LAZY_DIR_TAB_ATTRS:
            assert attr not in page.__dict__, f"Tab 1 attr {attr} must not be built during __init__"

        # Theme refresh while still hidden keeps Tab 1 unbuilt and DPI sync deferred
        page._refresh_theme_icons()
        assert page._dpi_sync_pending is True
        assert "_dir_page" not in page.__dict__

        # 2) First showEvent runs deferred _sync_dpi_control_heights() and reuses cached prefs in seed load
        page.resize(1160, 760)
        page.show()
        _flush(qapp)
        assert page._dpi_sync_pending is False
        # Still 0 Tab 1 widgets after showEvent + _sync_dpi_control_heights()!
        assert page._side_stack.count() == 1
        assert "_dir_page" not in page.__dict__
        assert page._custom_source_store is None and custom_inits == []

        _wait_until(qapp, lambda: len(page._channels) > 0)
        assert len(load_prefs_calls) == 1, "Deferred seed load must reuse init prefs without duplicate disk read"

        # 3) Accessing any _LAZY_DIR_TAB_ATTRS attribute realizes Tab 1 seamlessly on demand
        assert page.import_edit.accessibleName() == "粘贴公开播放列表地址"
        assert page._side_stack.count() == 2
        for attr in ("dir_page", "_dir_page", "import_name_edit", "import_btn", "import_local_btn"):
            assert attr in page.__dict__

        # 4) Lazy @property getter / setter / deleter for custom_source_store and epg_service
        cs = page.custom_source_store
        assert len(custom_inits) == 1 and page._custom_source_store is cs
        mock_cs = SimpleNamespace(list_sources=lambda: [])
        page.custom_source_store = mock_cs  # type: ignore[assignment]
        assert page.custom_source_store is mock_cs
        del page.custom_source_store
        assert page._custom_source_store is None

        epg = page.epg_service
        assert len(epg_inits) == 1 and page._epg_service is epg
        mock_epg_closed: list[int] = []
        mock_epg = SimpleNamespace(shutdown=lambda: mock_epg_closed.append(1))
        page.epg_service = mock_epg
        assert page.epg_service is mock_epg

        page.shutdown()
        assert mock_epg_closed == [1]
    finally:
        for inst in epg_inits:
            inst.shutdown()
        page.shutdown()
        page.close()
        page.deleteLater()
        store.close()
        _flush(qapp)

    # 5) Explicit post-init _sync_dpi_control_heights(), show_sources_view() realization,
    #    and post-shutdown __getattr__ safety (no recursion, no widget creation, no epg_service init)
    epg_inits.clear()
    store2 = LiveHealthStore(tmp_path / "cold-health2.json")
    page2 = LiveHubPage(_FakeHost(), health_store=store2, auto_probe=False, prefs_path=tmp_path / "p2.json")
    try:
        assert page2._dpi_sync_pending is True
        page2._sync_dpi_control_heights()
        assert page2._dpi_sync_pending is False
        assert "_dir_page" not in page2.__dict__

        # Shutdown while epg_service is None and dir_page is unbuilt
        page2.shutdown()
        assert epg_inits == [], "shutdown() must NOT instantiate lazy epg_service"
        assert "_dir_page" not in page2.__dict__
        with pytest.raises(AttributeError):
            _ = page2.import_edit
        assert "_dir_page" not in page2.__dict__
    finally:
        page2.close()
        page2.deleteLater()
        store2.close()
        _flush(qapp)

    # 6) show_sources_view() realizes Tab 1 + directory cards on demand
    store3 = LiveHealthStore(tmp_path / "cold-health3.json")
    page3 = LiveHubPage(_FakeHost(), health_store=store3, auto_probe=False, prefs_path=tmp_path / "p3.json")
    try:
        assert page3._side_stack.count() == 1
        page3.show_sources_view()
        assert page3._side_stack.count() == 2
        assert page3._side_stack.currentIndex() == 1
        assert page3._directory_cards_built is True
    finally:
        page3.shutdown()
        page3.close()
        page3.deleteLater()
        store3.close()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 4. eventFilter Fast-Path: Unhandled Events Return Before shiboken6.isValid
# ---------------------------------------------------------------------------


def test_live_event_filter_fast_path_skips_shiboken_validation_on_unhandled_events(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LiveHealthStore(tmp_path / "ef-health.json")
    page = LiveHubPage(_FakeHost(), health_store=store, auto_probe=False, prefs_path=tmp_path / "ef-prefs.json")
    try:
        valid_calls: list[object] = []
        real_is_valid = shiboken6.isValid

        def _spy_is_valid(obj: object) -> bool:
            valid_calls.append(obj)
            return real_is_valid(obj)

        monkeypatch.setattr(shiboken6, "isValid", _spy_is_valid)

        for etype in (
            QEvent.Type.MouseMove,
            QEvent.Type.HoverMove,
            QEvent.Type.Paint,
            QEvent.Type.UpdateRequest,
            QEvent.Type.Timer,
            QEvent.Type.Enter,
            QEvent.Type.Leave,
        ):
            ev = QEvent(etype)
            assert page.eventFilter(page.stage, ev) is False
        assert valid_calls == [], f"Unhandled events invoked shiboken6.isValid: {valid_calls}"

        # Handled KeyPress (numeric keypad digit on channel_list) still routes cleanly
        key_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key_5, Qt.NoModifier, "5")
        assert page.eventFilter(page.channel_list, key_ev) is True
        assert page._keypad_buffer == "5"
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        store.close()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 5. Minimized Window: Pause _bg_health_timer & Hide Floating Overlays
# ---------------------------------------------------------------------------


def test_minimized_window_pauses_bg_health_timer_hides_overlays_and_restores_on_unminimize(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe_batches: list[int] = []
    monkeypatch.setattr(PL, "probe_channels", lambda chans, **_kw: (probe_batches.append(len(chans)), [])[1])

    win = QMainWindow()
    store = LiveHealthStore(tmp_path / "min-health.json")
    page = LiveHubPage(
        _FakeHost(),
        win,
        health_store=store,
        auto_probe=True,
        prefs_path=tmp_path / "min-prefs.json",
    )
    win.setCentralWidget(page)
    try:
        page.set_channels((_make_channel("ch_a", "Channel A"), _make_channel("ch_b", "Channel B")), "loaded")
        win.resize(1180, 760)
        win.show()
        _flush(qapp)
        _wait_until(qapp, lambda: not page._probe_workers)
        probe_batches.clear()

        assert page._bg_health_timer.isActive() is True

        # Materialize and show the 3 floating Qt.Tool overlays (_fs_drawer, _keypad_osd, _stage_osd)
        drawer = page._ensure_fs_drawer()
        keypad = page._ensure_keypad_osd()
        stage_osd = page._ensure_stage_osd()
        for ov in (drawer, keypad, stage_osd):
            ov.show()
        _flush(qapp)
        assert drawer.isVisible() and keypad.isVisible() and stage_osd.isVisible()

        # Minimize main window -> _bg_health_timer pauses, overlays hide, _run_bg_health_refresh no-ops
        win.setWindowState(Qt.WindowMinimized)
        QApplication.sendEvent(win, QEvent(QEvent.Type.WindowStateChange))
        _flush(qapp)

        assert page._is_window_minimized() is True
        assert page._bg_health_timer.isActive() is False
        assert drawer.isVisible() is False
        assert keypad.isVisible() is False
        assert stage_osd.isVisible() is False

        page._run_bg_health_refresh()
        assert page._probe_workers == []
        assert probe_batches == []

        # Restore main window -> _bg_health_timer cadence resumes
        win.setWindowState(Qt.WindowNoState)
        win.showNormal()
        QApplication.sendEvent(win, QEvent(QEvent.Type.WindowStateChange))
        _flush(qapp)

        assert page._is_window_minimized() is False
        assert page._bg_health_timer.isActive() is True
    finally:
        page.shutdown()
        win.close()
        win.deleteLater()
        store.close()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 6. _yt_resolve_workers Qt Receiver-Context Safety & Post-Delete Release
# ---------------------------------------------------------------------------


def test_yt_resolve_workers_receiver_context_post_destruction_safety(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    released_workers: list[object] = []
    real_release = PL.release

    def _spy_release(w):
        released_workers.append(w)
        return real_release(w)

    monkeypatch.setattr(PL, "release", _spy_release)

    # Phase A: Normal receiver-bound completion hands resolved HLS to _play_channel and calls release(w)
    played_resolved: list[LiveChannel] = []
    monkeypatch.setattr(
        PL,
        "resolve_youtube_live_hls",
        lambda _u, **_kw: SimpleNamespace(
            ok=True,
            hls_url="https://93.184.216.34/live-ok.m3u8",
            headers={"User-Agent": "CustomLiveUA/2.0"},
        ),
    )
    store_ok = LiveHealthStore(tmp_path / "yt-ok-health.json")
    page_ok = LiveHubPage(
        _FakeHost(),
        health_store=store_ok,
        auto_probe=False,
        prefs_path=tmp_path / "yt-ok-prefs.json",
    )
    monkeypatch.setattr(page_ok, "_play_channel", lambda ch, **_kw: played_resolved.append(ch))
    try:
        yt_ok = _make_channel(
            "yt_ok",
            "NHK Live YT",
            url="https://www.youtube.com/watch?v=abcdefghijk",
            source_type="youtube_live",
        )
        page_ok.play_channel(yt_ok)
        _wait_until(qapp, lambda: len(played_resolved) == 1 and not page_ok._yt_resolve_workers)
        assert played_resolved[0].url == "https://93.184.216.34/live-ok.m3u8"
        assert played_resolved[0].source_type == "hls"
        assert played_resolved[0].user_agent == "CustomLiveUA/2.0"
        assert len(released_workers) >= 1
    finally:
        page_ok.shutdown()
        page_ok.close()
        page_ok.deleteLater()
        store_ok.close()
        _flush(qapp)

    # Phase B: Abrupt C++ destruction while worker is mid-flight -> 0 RuntimeError, clean teardown
    started_ev = threading.Event()
    finish_ev = threading.Event()

    def _blocking_resolve(_url: str, **_kw):
        started_ev.set()
        finish_ev.wait(timeout=3.0)
        return SimpleNamespace(
            ok=True,
            hls_url="https://93.184.216.34/resolved.m3u8",
            headers={"User-Agent": "TestUA/1.0"},
        )

    monkeypatch.setattr(PL, "resolve_youtube_live_hls", _blocking_resolve)

    store = LiveHealthStore(tmp_path / "yt-health.json")
    host_parent = QWidget()
    page = LiveHubPage(
        _FakeHost(),
        host_parent,
        health_store=store,
        auto_probe=False,
        prefs_path=tmp_path / "yt-prefs.json",
    )
    yt_ch = _make_channel(
        "yt_cam",
        "Tokyo Live Cam",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        source_type="youtube_live",
    )
    page.play_channel(yt_ch)
    assert started_ev.wait(timeout=2.0)
    assert len(page._yt_resolve_workers) == 1
    worker = page._yt_resolve_workers[0]

    # Destroy the C++ LiveHubPage WITHOUT calling shutdown() first to simulate abrupt parent teardown
    # while worker is mid-flight, then allow worker to emit done(res, err).
    host_parent.deleteLater()
    _flush(qapp, ticks=10)
    assert not shiboken6.isValid(page)

    finish_ev.set()
    assert worker.wait(3000)
    qthreads.release(worker)
    _flush(qapp, ticks=10)
    assert qthreads.wait_orphans(2000) is True
    assert qthreads.orphans() == 0
    store.close()
