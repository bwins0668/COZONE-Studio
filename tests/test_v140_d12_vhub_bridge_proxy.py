"""COZONE v1.4.0 D12 offline tests: zero global Qt proxy pollution in vhub_browser and cross-source resume forwarding.

Strictly 100% offline:
- Zero network requests, zero top-level QtWebEngine imports.
- Synthetic clean URLs and titles only.
"""
from __future__ import annotations

import ast
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
from types import ModuleType
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer, QUrl
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkProxyFactory, QNetworkProxyQuery
from PySide6.QtWidgets import QApplication

from cozone.core.vhub_models import (
    VhubStreamCandidate,
    VhubStreamResult,
    VhubSubtitleTrack,
    VhubVideoItem,
)
from cozone.gui.studio import vhub_browser as vb_mod
from cozone.gui.studio import vhub_player_bridge as vpb_mod
from cozone.gui.studio.vhub_browser import VhubGateDialog
from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge
from tools.release_gate import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parent.parent
VHUB_BROWSER_PATH = REPO_ROOT / "cozone/gui/studio/vhub_browser.py"
VHUB_BRIDGE_PATH = REPO_ROOT / "cozone/gui/studio/vhub_player_bridge.py"
THIS_TEST_PATH = Path(__file__).resolve()

_HEX_COLOR_RE = re.compile(r"""["']#[0-9a-fA-F]{3,8}["']""")
_FORBIDDEN_GLOBAL_PROXY_APIS = frozenset(
    {
        "setApplicationProxyFactory",
        "setApplicationProxy",
        "setUseSystemConfiguration",
    }
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


def _make_item(idx: int, *, site_key: str = "src_alpha", code: str = "") -> VhubVideoItem:
    tag = code or f"DEMO-{idx:03d}"
    return VhubVideoItem(
        site_key=site_key,
        video_id=f"{site_key}-vid-{idx}",
        title=f"{tag} 示例视频样本 {idx}",
        url=f"https://{site_key}.example.invalid/watch/{idx}",
        cover_url=f"https://cdn.example.invalid/covers/{site_key}/{idx}.jpg",
        duration="25:00",
        badge="HD",
        code=tag,
    )


def _make_stream(
    url: str,
    *,
    is_hls: bool = True,
    subtitles: tuple[VhubSubtitleTrack, ...] = (),
) -> VhubStreamResult:
    return VhubStreamResult(
        url=url,
        headers={"Referer": "https://src-alpha.example.invalid/"},
        is_hls=is_hls,
        subtitles=subtitles,
        candidates=(
            VhubStreamCandidate(url=url, label="主线路", quality="1080P", is_hls=is_hls),
        ),
    )


# --------------------------------------------------------------------------- 1. AST & static hygiene


def test_vhub_browser_ast_zero_global_proxy_mutation_and_hygiene() -> None:
    browser_raw = VHUB_BROWSER_PATH.read_bytes()
    bridge_raw = VHUB_BRIDGE_PATH.read_bytes()
    test_raw = THIS_TEST_PATH.read_bytes()

    for label, raw in (
        ("vhub_browser.py", browser_raw),
        ("vhub_player_bridge.py", bridge_raw),
        (THIS_TEST_PATH.name, test_raw),
    ):
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {label}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {label}"

    browser_src = browser_raw.decode("utf-8")
    bridge_src = bridge_raw.decode("utf-8")
    test_src = test_raw.decode("utf-8")

    # Zero global Qt proxy factory mutation in vhub_browser.py (AST + literal text)
    browser_tree = ast.parse(browser_src)
    for node in ast.walk(browser_tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in _FORBIDDEN_GLOBAL_PROXY_APIS, (
                f"Global proxy API {node.attr} forbidden in vhub_browser.py:{node.lineno}"
            )
        elif isinstance(node, ast.Name):
            assert node.id not in _FORBIDDEN_GLOBAL_PROXY_APIS, (
                f"Global proxy identifier {node.id} forbidden in vhub_browser.py:{node.lineno}"
            )
    for api_name in _FORBIDDEN_GLOBAL_PROXY_APIS:
        assert api_name not in browser_src, f"{api_name} must not appear in vhub_browser.py"

    # Preserve lazy QtWebEngine import (zero top-level QtWebEngine imports)
    for label, src in (("vhub_browser.py", browser_src), ("vhub_player_bridge.py", bridge_src)):
        tree = ast.parse(src)
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    assert "QtWebEngine" not in alias.name, f"Top-level QtWebEngine import in {label}"
            elif isinstance(stmt, ast.ImportFrom) and stmt.module:
                assert "QtWebEngine" not in stmt.module, f"Top-level QtWebEngine import in {label}"
        assert _HEX_COLOR_RE.findall(src) == [], f"Hardcoded hex literal found in {label}"
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
                if node.args and isinstance(node.args[-1], ast.Constant) and isinstance(node.args[-1].value, str):
                    tip = re.sub(r"\s+", "", node.args[-1].value)
                    assert len(tip) <= 20, f"Tooltip > 20 chars in {label}:{node.lineno}: {tip!r}"

    # Strict privacy disclosure gate on vhub_browser.py and this test module
    assert FORBIDDEN_DISCLOSURE_RE.findall(browser_src) == []
    assert FORBIDDEN_DISCLOSURE_RE.findall(test_src) == []
    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


# --------------------------------------------------------------------------- 2. Runtime proxy isolation


def test_vhub_browser_runtime_never_calls_global_proxy_mutators(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_global_proxy(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("Global Qt application proxy mutation is strictly forbidden")

    monkeypatch.setattr(QNetworkProxyFactory, "setApplicationProxyFactory", staticmethod(_forbid_global_proxy))
    monkeypatch.setattr(QNetworkProxyFactory, "setUseSystemConfiguration", staticmethod(_forbid_global_proxy))
    monkeypatch.setattr(QNetworkProxy, "setApplicationProxy", staticmethod(_forbid_global_proxy))

    try:
        # 1. Parsing & scoped factory routing (external proxied, loopback bypassed)
        parsed_http = vb_mod.build_vhub_network_proxy("http://alice:pw99@127.0.0.1:7890")
        assert parsed_http is not None
        assert parsed_http.type() == QNetworkProxy.ProxyType.HttpProxy
        assert parsed_http.hostName() == "127.0.0.1"
        assert parsed_http.port() == 7890
        assert parsed_http.user() == "alice"
        assert parsed_http.password() == "pw99"

        parsed_socks = vb_mod.build_vhub_network_proxy("socks5h://127.0.0.1:1080")
        assert parsed_socks is not None
        assert parsed_socks.type() == QNetworkProxy.ProxyType.Socks5Proxy
        assert parsed_socks.port() == 1080

        assert vb_mod.build_vhub_network_proxy("") is None
        assert vb_mod.build_vhub_network_proxy("ftp://127.0.0.1:2121") is None
        assert vb_mod.build_vhub_network_proxy("http://127.0.0.1:70000") is None

        # 2. _apply_vhub_network_proxy updates scoped state only; global query remains unpolluted
        assert vb_mod._apply_vhub_network_proxy("http://127.0.0.1:7892") is True
        assert vb_mod.resolve_vhub_proxy_for_url("https://cdn.example.invalid/hls/master.m3u8").port() == 7892
        assert vb_mod.resolve_vhub_proxy_for_url("http://127.0.0.1:49152/stream/a.ts").type() == QNetworkProxy.ProxyType.NoProxy
        assert vb_mod.resolve_vhub_proxy_for_url("http://localhost:8080/live.m3u8").type() == QNetworkProxy.ProxyType.NoProxy
        assert vb_mod.resolve_vhub_proxy_for_url("http://[::1]:9000/seg.ts").type() == QNetworkProxy.ProxyType.NoProxy

        global_res = QNetworkProxyFactory.proxyForQuery(QNetworkProxyQuery(QUrl("https://cdn.example.invalid/")))
        assert all(p.port() != 7892 for p in global_res)

        assert vb_mod._apply_vhub_network_proxy("") is False
        assert vb_mod.resolve_vhub_proxy_for_url("https://cdn.example.invalid/hls/master.m3u8").type() == QNetworkProxy.ProxyType.NoProxy

        # 3. Scoped QNetworkAccessManager isolation: other workspaces stay completely untouched
        nam_vhub = QNetworkAccessManager()
        nam_cinema = QNetworkAccessManager()
        try:
            assert vb_mod.apply_scoped_vhub_proxy(nam_vhub, "http://127.0.0.1:7895") is True
            assert nam_vhub.proxyFactory() is not None
            assert nam_cinema.proxyFactory() is None

            ext = nam_vhub.proxyFactory().queryProxy(QNetworkProxyQuery(QUrl("https://cdn.example.invalid/v.m3u8")))
            loc = nam_vhub.proxyFactory().queryProxy(QNetworkProxyQuery(QUrl("http://127.0.0.1:49152/v.ts")))
            assert ext and ext[0].type() == QNetworkProxy.ProxyType.HttpProxy and ext[0].port() == 7895
            assert loc and loc[0].type() == QNetworkProxy.ProxyType.NoProxy

            # Updating and clearing scoped manager never touches global stack or sibling manager
            assert vb_mod.apply_scoped_vhub_proxy(nam_vhub, "socks5://127.0.0.1:1081") is True
            ext2 = nam_vhub.proxyFactory().queryProxy(QNetworkProxyQuery(QUrl("https://cdn.example.invalid/v.m3u8")))
            assert ext2 and ext2[0].type() == QNetworkProxy.ProxyType.Socks5Proxy and ext2[0].port() == 1081
            assert nam_cinema.proxyFactory() is None

            assert vb_mod.apply_scoped_vhub_proxy(nam_vhub, "") is False
            assert nam_vhub.proxyFactory() is None
        finally:
            nam_vhub.deleteLater()
            nam_cinema.deleteLater()
            _flush_qt(qapp)

        # 4. make_vhub_profile attaches profile-local proxy without calling global proxy APIs
        class _FakeProfile(QObject):
            def __init__(self, name: str, parent: QObject | None = None) -> None:
                super().__init__(parent)
                self.name = name
                self.ua = ""
                self.storage = ""
                self.cache = ""

            def setHttpUserAgent(self, ua: str) -> None:  # noqa: N802
                self.ua = ua

            def setPersistentStoragePath(self, path: str) -> None:  # noqa: N802
                self.storage = path

            def setCachePath(self, path: str) -> None:  # noqa: N802
                self.cache = path

        fake_core = ModuleType("PySide6.QtWebEngineCore")
        fake_core.QWebEngineProfile = _FakeProfile  # type: ignore[attr-defined]
        fake_widgets = ModuleType("PySide6.QtWebEngineWidgets")

        with monkeypatch.context() as mp:
            mp.setitem(sys.modules, "PySide6.QtWebEngineCore", fake_core)
            mp.setitem(sys.modules, "PySide6.QtWebEngineWidgets", fake_widgets)
            mp.delenv("PYTEST_CURRENT_TEST", raising=False)
            mp.delenv("VHUB_SMOKE_APP_DIR", raising=False)
            mp.delenv("QTWEBENGINE_CHROMIUM_FLAGS", raising=False)
            mp.setattr(vb_mod, "app_dir", lambda: tmp_path)
            mp.setattr(vb_mod, "get_vhub_proxy_url", lambda: "http://127.0.0.1:7899")

            profile = vb_mod.make_vhub_profile()
            assert isinstance(profile, _FakeProfile)
            assert profile.name == vb_mod.PROFILE_NAME
            assert getattr(profile, "_vhub_proxy_factory", None) is not None
            assert vb_mod.resolve_vhub_proxy_for_url("https://cdn.example.invalid/a.m3u8", profile=profile).port() == 7899
            assert (
                vb_mod.resolve_vhub_proxy_for_url("http://127.0.0.1:50000/a.ts", profile=profile).type()
                == QNetworkProxy.ProxyType.NoProxy
            )
            profile.deleteLater()
            _flush_qt(qapp)
    finally:
        vb_mod._reset_vhub_network_proxy()


# --------------------------------------------------------------------------- 3. Cross-source resume forwarding


def test_bridge_cross_source_switch_forwards_resume_position_ms(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[dict[str, Any]] = []
    fake_live_pos = [0]

    bridge = VhubPlayerBridge(None)
    try:
        win = bridge._ensure_window()
        host_cls = type(win.host)

        def _fake_play_candidate(
            self,
            item,
            candidate=None,
            episode=None,
            *,
            route=None,
            headers=None,
            is_preview=False,
            resume_ms=0,
        ) -> bool:
            del self, episode, route
            recorded.append(
                {
                    "vod_id": str(getattr(item, "vod_id", "")),
                    "url": str(getattr(candidate, "url", "")),
                    "headers": dict(headers or {}),
                    "is_preview": bool(is_preview),
                    "resume_ms": int(resume_ms),
                }
            )
            return True

        monkeypatch.setattr(host_cls, "play_candidate", _fake_play_candidate)
        monkeypatch.setattr(host_cls, "stop_playback", lambda self: None)
        monkeypatch.setattr(win.player, "current_position_ms", lambda: int(fake_live_pos[0]))

        item_a = _make_item(1, site_key="src_alpha", code="DEMO-101")
        item_b = _make_item(2, site_key="src_beta", code="DEMO-101")
        item_c = _make_item(3, site_key="src_gamma", code="DEMO-101")
        item_d = _make_item(4, site_key="src_delta", code="DEMO-101")
        item_e = _make_item(5, site_key="src_eps", code="DEMO-101")
        item_f = _make_item(6, site_key="src_zeta", code="DEMO-101")
        item_g = _make_item(7, site_key="src_other", code="DEMO-202")

        # 1. Initial start at 0ms
        assert bridge.play_stream(item_a, _make_stream("https://src-a.example.invalid/1.m3u8")) is True
        assert recorded[-1]["resume_ms"] == 0
        assert bridge.last_resume_position_ms == 0

        # 2. Explicit cross-source play_stream(..., resume_position_ms=94_250)
        fake_live_pos[0] = 94_250
        win._last_pos_ms = 94_250
        assert bridge.current_position_ms() == 94_250
        assert (
            bridge.play_stream(
                item_b,
                _make_stream("https://src-b.example.invalid/2.m3u8"),
                resume_position_ms=94_250,
            )
            is True
        )
        assert recorded[-1]["url"] == "https://src-b.example.invalid/2.m3u8"
        assert recorded[-1]["resume_ms"] == 94_250
        assert win._last_pos_ms == 94_250
        assert bridge.last_resume_position_ms == 94_250

        # 3. switch_source_stream automatically captures live playback position
        fake_live_pos[0] = 142_800
        win._last_pos_ms = 142_800
        assert bridge.switch_source_stream(item_c, _make_stream("https://src-c.example.invalid/3.m3u8")) is True
        assert recorded[-1]["url"] == "https://src-c.example.invalid/3.m3u8"
        assert recorded[-1]["resume_ms"] == 142_800
        assert bridge.current_item is item_c

        # 4. Async resolve_and_play_async forwards explicit resume_position_ms
        bridge.resolve_and_play_async(
            item_d,
            lambda _stop: _make_stream("https://src-d.example.invalid/4.m3u8"),
            timeout_ms=5000,
            resume_position_ms=215_400,
        )
        assert _wait_until(qapp, lambda: bridge.current_item is item_d)
        assert recorded[-1]["url"] == "https://src-d.example.invalid/4.m3u8"
        assert recorded[-1]["resume_ms"] == 215_400

        # 5. Async switch_source_async preserves live playback timestamp
        fake_live_pos[0] = 310_000
        win._last_pos_ms = 310_000
        bridge.switch_source_async(
            item_e,
            lambda _stop: _make_stream("https://src-e.example.invalid/5.m3u8"),
            timeout_ms=5000,
        )
        assert _wait_until(qapp, lambda: bridge.current_item is item_e)
        assert recorded[-1]["url"] == "https://src-e.example.invalid/5.m3u8"
        assert recorded[-1]["resume_ms"] == 310_000

        # 6. play_if_current forwards resume_position_ms and rejects stale generation
        gen_f = bridge.begin_resolve_generation(item_f)
        assert (
            bridge.play_if_current(
                gen_f,
                item_f,
                _make_stream("https://src-f.example.invalid/6.m3u8"),
                resume_position_ms=55_000,
            )
            is True
        )
        assert recorded[-1]["resume_ms"] == 55_000
        assert (
            bridge.play_if_current(
                gen_f,
                item_f,
                _make_stream("https://src-f.example.invalid/stale.m3u8"),
                resume_position_ms=99_000,
            )
            is False
        )
        assert recorded[-1]["url"] == "https://src-f.example.invalid/6.m3u8"

        # 7. play_local_file forwards resume_position_ms cleanly
        local_mp4 = tmp_path / "cached_demo.mp4"
        local_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
        assert bridge.play_local_file(item_f, local_mp4, resume_position_ms=73_100) is True
        assert recorded[-1]["url"].startswith("file:")
        assert recorded[-1]["resume_ms"] == 73_100

        # 8. Normal new play (no resume_position_ms) and negative input clamp cleanly to 0
        assert bridge.play_stream(item_g, _make_stream("https://src-g.example.invalid/7.m3u8")) is True
        assert recorded[-1]["resume_ms"] == 0
        assert (
            bridge.play_stream(
                item_g,
                _make_stream("https://src-g.example.invalid/8.m3u8"),
                resume_position_ms=-1200,
            )
            is True
        )
        assert recorded[-1]["resume_ms"] == 0
    finally:
        bridge.shutdown()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 4. Deterministic shutdown


def test_bridge_shutdown_deterministic_timer_worker_and_gate_cleanup(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vb_mod, "webengine_available", lambda: False)

    bridge = VhubPlayerBridge(None)
    dlg = VhubGateDialog(url="https://demo-source.example.invalid/gate", kind="cloudflare", site_title="Demo")

    resolve_started = threading.Event()
    resolve_release = threading.Event()
    resolve_stopped: list[bool] = []

    sub_started = threading.Event()
    sub_release = threading.Event()
    sub_called: list[bool] = []
    cancel_hook_calls: list[bool] = []
    started_items: list[Any] = []

    def _slow_resolve(stop) -> VhubStreamResult:
        resolve_started.set()
        resolve_release.wait(3.0)
        resolve_stopped.append(bool(stop()))
        return _make_stream("https://cdn.example.invalid/late.m3u8?token=SHOULD_NOT_RUN")

    def _slow_sub_fetch(url: str, *, source_name: str = "", proxy: str | None = None) -> Any:
        del url, source_name, proxy
        sub_started.set()
        sub_release.wait(3.0)
        sub_called.append(True)
        return None

    try:
        win = bridge._ensure_window()
        host_cls = type(win.host)
        monkeypatch.setattr(host_cls, "play_candidate", lambda *a, **kw: True)
        monkeypatch.setattr(host_cls, "stop_playback", lambda *a, **kw: None)

        bridge.playback_started.connect(started_items.append)
        bridge.attach_gate_dialog(dlg)
        bridge._subtitle_fetcher = _slow_sub_fetch

        # Start both an active subtitle worker and an active async resolver + timeout timer
        gen = bridge.resolve_and_play_async(
            _make_item(40),
            _slow_resolve,
            timeout_ms=10_000,
            resume_position_ms=48_000,
        )
        bridge.register_pending_cancellation(lambda: cancel_hook_calls.append(True), gen=gen)
        bridge._start_subtitle_download(win, "https://cdn.example.invalid/sub.vtt?token=SUB_TOK", "中文", gen)

        assert resolve_started.wait(2.0)
        assert sub_started.wait(2.0)
        assert bridge._resolve_timer.isActive() is True
        assert bridge._resolve_worker is not None
        assert bridge._sub_worker is not None

        # Deterministic idempotent shutdown tears down timers, workers, hooks, gates, and window
        bridge.shutdown()
        bridge.shutdown()
        qapp.processEvents()

        assert bridge._shut is True
        assert bridge._resolve_timer.isActive() is False
        assert [t for t in bridge.findChildren(QTimer) if t.isActive()] == []
        assert bridge._resolve_worker is None
        assert bridge._sub_worker is None
        assert bridge.player_window is None
        assert bridge.current_item is None
        assert bridge.last_resume_position_ms == 0
        assert bridge._attached_gates == []
        assert bridge._unbind_theme is None
        assert cancel_hook_calls == [True]

        # Post-shutdown calls are strictly no-ops
        assert bridge.play_stream(_make_item(41), _make_stream("https://cdn.example.invalid/no.m3u8")) is False
        assert bridge.switch_source_stream(_make_item(41), _make_stream("https://cdn.example.invalid/no.m3u8")) is False
        assert bridge.current_position_ms() == 0

        # Releasing background threads after shutdown never starts playback or timers
        resolve_release.set()
        sub_release.set()
        assert _wait_until(qapp, lambda: len(resolve_stopped) == 1)
        assert resolve_stopped == [True]
        _flush_qt(qapp)
        assert started_items == []
        assert bridge.current_item is None
        assert [t for t in bridge.findChildren(QTimer) if t.isActive()] == []
    finally:
        resolve_release.set()
        sub_release.set()
        dlg.shutdown()
        dlg.deleteLater()
        bridge.shutdown()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 5. Log token scrubbing


def test_bridge_and_browser_log_redaction_scrubs_tokens_and_secrets(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. Direct redaction checks for HTTP(S), SOCKS5, local paths, and secret key-values
    http_url = "https://bob:TopSecret99@cdn.example.invalid/signed-tok/master.m3u8?token=TOK_A1&sig=SIG_B2&hmac=HM_C3#frag4"
    socks_url = "socks5h://proxyuser:SocksSecret88@127.0.0.1:1080/route?token=STOK_9"
    red_http = vb_mod.redact_sensitive_url(http_url)
    red_socks = vb_mod.redact_sensitive_url(socks_url)
    assert "cdn.example.invalid" in red_http and "[redacted]" in red_http
    assert "socks5h://127.0.0.1:1080/[redacted]" == red_socks
    assert vb_mod.redact_sensitive_url("file:///C:/Users/private/clip.mp4") == "[local-path]"
    assert vb_mod.redact_sensitive_url(r"C:\Users\private\clip.mp4") == "[local-path]"

    combined = (
        f"err {http_url} via {socks_url} Authorization: Bearer JWT_SECRET_77 "
        "Cookie: cf_clearance=CF_CLEAR_66 api_key=API_KEY_55 hdnts=HDNTS_44"
    )
    red_combined = vb_mod.redact_log_text(combined)
    for secret in (
        "TopSecret99",
        "signed-tok",
        "TOK_A1",
        "SIG_B2",
        "HM_C3",
        "frag4",
        "SocksSecret88",
        "STOK_9",
        "JWT_SECRET_77",
        "CF_CLEAR_66",
        "API_KEY_55",
        "HDNTS_44",
    ):
        assert secret not in red_combined, f"Secret leaked in redact_log_text: {secret}"

    # 2. Live VhubPlayerBridge logging across start, failure, stale drop, resolve error, and local file
    bridge = VhubPlayerBridge(None)
    allow_start = [True]
    try:
        win = bridge._ensure_window()
        host_cls = type(win.host)
        monkeypatch.setattr(host_cls, "play_candidate", lambda *a, **kw: bool(allow_start[0]))
        monkeypatch.setattr(host_cls, "stop_playback", lambda *a, **kw: None)

        item = _make_item(88)
        local_mp4 = tmp_path / "secret_local_filename_999.mp4"
        local_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)

        with caplog.at_level(logging.DEBUG, logger=vpb_mod.__name__):
            # Successful play with tokenized URL
            assert (
                bridge.play_stream(
                    item,
                    _make_stream("https://cdn.example.invalid/live/a.m3u8?token=PLAY_TOK_111&sig=PLAY_SIG_222"),
                    resume_position_ms=12_000,
                )
                is True
            )
            # Failed play start with credentialed URL
            allow_start[0] = False
            assert (
                bridge.play_stream(
                    item,
                    _make_stream("https://alice:FailPass88@cdn.example.invalid/priv/b.m3u8?token=FAIL_TOK_333"),
                )
                is False
            )
            allow_start[0] = True
            # Stale generation drop
            assert (
                bridge.play_stream(
                    item,
                    _make_stream("https://cdn.example.invalid/priv/c.m3u8?token=STALE_TOK_444"),
                    expected_gen=0,
                )
                is False
            )
            # Local file play
            assert bridge.play_local_file(item, local_mp4, resume_position_ms=3_000) is True

            # Async resolve raising exception carrying tokenized URL + proxy password + Bearer token
            done_err = threading.Event()

            def _boom(_stop):
                try:
                    raise RuntimeError(
                        "upstream https://u:ErrPass77@cdn.example.invalid/x.m3u8?token=ERR_TOK_555 "
                        "proxy=socks5://a:SocksPass66@127.0.0.1:1080 Authorization: Bearer BEARER_777"
                    )
                finally:
                    done_err.set()

            bridge.resolve_and_play_async(item, _boom, timeout_ms=5000)
            assert done_err.wait(2.0)
            assert _wait_until(qapp, lambda: bridge._resolve_worker is None)

        joined = "\n".join(rec.getMessage() for rec in caplog.records)
        assert joined.strip() != "", "Expected bridge debug logs to be emitted"
        assert "[redacted]" in joined
        assert "[local-path]" in joined
        for leaked in (
            "PLAY_TOK_111",
            "PLAY_SIG_222",
            "FailPass88",
            "FAIL_TOK_333",
            "STALE_TOK_444",
            "secret_local_filename_999",
            "ErrPass77",
            "ERR_TOK_555",
            "SocksPass66",
            "BEARER_777",
        ):
            assert leaked not in joined, f"Sensitive token leaked into bridge logs: {leaked}"
    finally:
        bridge.shutdown()
        _flush_qt(qapp)
