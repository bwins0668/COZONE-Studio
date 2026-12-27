"""COZONE v1.4.0 D11 offline acceptance suite:
- Pooled single muted QMediaPlayer + QVideoWidget hover preview with ZERO QAudioOutput attached
- Hovering across 10 different cards instantiates QMediaPlayer at most once and QAudioOutput zero times
- Leaving/moving/scrolling/hiding stops and clears source (QUrl()) in <100ms without destroying the pool
- Explicit shutdown() destroys pooled player & widget cleanly
- VhubAltSourceStrip and automatic cross-source switches capture & forward current_position_ms()
- QMenu(self) and QDialog(self) schedule deleteLater() cleanly
- Privacy, zero-hex, WCAG >= 4.5:1 contrast, <=20-char tooltips, and 1260x830 dual-theme screenshots

Strictly 100% offline: zero external network requests, zero top-level QtWebEngine imports,
desensitized synthetic fixtures only.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import socket
import sys
import time
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QEvent, QIODevice, QObject, QPoint, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QTabWidget, QWidget

from cozone.core import settings, vhub_models, vhub_registry, vhub_resolver
from cozone.core.vhub_models import (
    VhubCatalogPage,
    VhubCategory,
    VhubSiteAdapter,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubVideoItem,
)
from cozone.core.vhub_registry import VhubAlternateSource, VhubSourceEntry
from cozone.gui import music_player as mp_mod
from cozone.gui.studio import vhub_browser as vb_mod
from cozone.gui.studio import vhub_section as vs_mod
from cozone.gui.studio import vhub_widgets as vw_mod
from cozone.gui.studio.theme import studio_theme
from cozone.gui.studio.vhub_section import VhubSection
from cozone.gui.studio.vhub_widgets import (
    MAX_ACTIVE_HOVER_PREVIEWS,
    VhubAltSourceStrip,
    active_hover_preview_count,
    shutdown_hover_preview_pool,
    stop_all_hover_previews,
)
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parent.parent

OWNED_FILES: tuple[Path, ...] = (
    REPO_ROOT / "cozone/gui/studio/vhub_widgets.py",
    REPO_ROOT / "cozone/gui/studio/vhub_section.py",
    REPO_ROOT / "tests/test_v140_d11_vhub_hover_pool.py",
)

UI_OWNED_FILES: tuple[Path, ...] = (
    REPO_ROOT / "cozone/gui/studio/vhub_widgets.py",
    REPO_ROOT / "cozone/gui/studio/vhub_section.py",
)

_HEX_COLOR_RE = re.compile(r"""["']#[0-9a-fA-F]{3,8}["']""")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


@pytest.fixture(autouse=True)
def _isolated_d11_env(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_root = tmp_path / "app"
    for env_key in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TEMP", "TMP"):
        d = tmp_path / env_key.lower()
        d.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(env_key, str(d))
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(vhub_registry, "app_dir", lambda: app_root)
    monkeypatch.setattr(vs_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vb_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vhub_resolver, "webengine_available", lambda: False)
    monkeypatch.setattr(vs_mod, "make_vhub_profile", lambda parent=None: None)
    monkeypatch.setattr(vb_mod, "make_vhub_profile", lambda parent=None: None)

    def _block_network(*args: Any, **kwargs: Any):
        raise AssertionError(f"Offline test blocked real socket connection: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _block_network)

    with vhub_models._SETTINGS_CACHE_LOCK:
        vhub_models._SETTINGS_CACHE_KEY = None
        vhub_models._SETTINGS_CACHE_OBJ = None

    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    stop_all_hover_previews()
    shutdown_hover_preview_pool()
    vhub_registry.reload_registry()
    vhub_registry.health_tracker().reset()
    try:
        yield app_root
    finally:
        stop_all_hover_previews()
        shutdown_hover_preview_pool()
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=prev_reduced)
        vhub_registry.health_tracker().reset()
        vhub_registry.reload_registry()
        _flush_qt(qapp)


def _rel_luminance(col: QColor) -> float:
    def _lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(col.redF()) + 0.7152 * _lin(col.greenF()) + 0.0722 * _lin(col.blueF())


def _wcag_ratio(fg: QColor, bg: QColor) -> float:
    l1 = _rel_luminance(fg)
    l2 = _rel_luminance(bg)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _extract_qss_color(qss: str, selector_substr: str, prop: str = "color") -> QColor:
    pat = re.compile(re.escape(selector_substr) + r"[^{]*\{([^}]*)\}", re.IGNORECASE | re.DOTALL)
    m = pat.search(qss)
    assert m is not None, f"Selector {selector_substr!r} missing from QSS:\n{qss}"
    block = m.group(1)
    pm = re.search(rf"(?<![A-Za-z0-9_-]){re.escape(prop)}\s*:\s*(#[0-9a-fA-F]{{3,8}})", block)
    assert pm is not None, f"Property {prop!r} missing from {selector_substr!r}: {block!r}"
    return QColor(pm.group(1))


def _make_cover_png(
    code_label: str,
    subtitle_label: str,
    c0_rgb: tuple[int, int, int],
    c1_rgb: tuple[int, int, int],
) -> bytes:
    img = QImage(640, 360, QImage.Format_ARGB32)
    p = QPainter(img)
    p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing, True)
    grad = QLinearGradient(0, 0, 640, 360)
    grad.setColorAt(0.0, QColor(*c0_rgb))
    grad.setColorAt(1.0, QColor(*c1_rgb))
    p.fillRect(img.rect(), grad)
    p.setPen(QColor(244, 246, 250))
    f1 = QFont()
    f1.setPointSize(24)
    f1.setBold(True)
    p.setFont(f1)
    p.drawText(img.rect().adjusted(24, 0, -24, -36), Qt.AlignCenter, code_label)
    f2 = QFont()
    f2.setPointSize(13)
    p.setFont(f2)
    p.setPen(QColor(215, 224, 236))
    p.drawText(img.rect().adjusted(24, 58, -24, 0), Qt.AlignCenter, subtitle_label)
    p.end()

    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


class _FakeAdapter(VhubSiteAdapter):
    def __init__(self, key: str, title: str, items: tuple[VhubVideoItem, ...]) -> None:
        self.key = key
        self.title = title
        self.mirrors = (f"https://{key}.example.invalid/api.php/provide/vod",)
        self.requires_webengine_catalog = False
        self.requires_webengine_stream = False
        self._items = items

    def categories(self) -> list[VhubCategory]:
        return [VhubCategory("all", "全部最新")]

    def fetch_catalog(self, category="", page=1, *, query="", session=None, cookies=None, stop=None):
        del category, query, session, cookies
        if stop is not None and stop():
            return VhubCatalogPage(site_key=self.key, items=(), page=page, has_next=False)
        return VhubCatalogPage(site_key=self.key, items=self._items, page=page, has_next=False)


class _StubCatalogLoader(QObject):
    loaded = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._seq = 0
        self.calls: list[dict[str, Any]] = []

    def load_async(self, adapter, *, category="", page=1, query="", profile=None, cookies=None) -> str:
        del profile, cookies
        self._seq += 1
        req_id = f"cat-d11-{self._seq}"
        self.calls.append({"req_id": req_id, "key": adapter.key, "category": category, "page": page, "query": query})
        return req_id

    def cancel(self, request_id: str = "") -> None:
        del request_id

    def shutdown(self) -> None:
        return None


class _StubStreamResolver(QObject):
    resolved = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._seq = 0
        self.calls: list[dict[str, Any]] = []

    def resolve_async(self, item, *, adapter=None, profile=None, cookies=None) -> str:
        del profile, cookies
        self._seq += 1
        req_id = f"stream-d11-{self._seq}"
        self.calls.append({"req_id": req_id, "item": item, "adapter_key": getattr(adapter, "key", "")})
        return req_id

    def cancel(self, request_id: str = "") -> None:
        del request_id

    def shutdown(self) -> None:
        return None


class _ResumeAwarePlayerBridge(QObject):
    resolve_item_requested = Signal(object)
    playback_started = Signal(object)
    player_closed = Signal()
    fast_maccms_fallback_requested = Signal(str)

    def __init__(self, *, pos_ms: int = 0, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pos_ms = int(pos_ms)
        self.played: list[tuple[Any, Any, int]] = []

    def current_position_ms(self) -> int:
        return int(self.pos_ms)

    def play_stream(self, item, stream, *, queue=(), resume_position_ms: int = 0) -> bool:
        del queue
        self.played.append((item, stream, int(resume_position_ms)))
        self.playback_started.emit(item)
        return True

    def stop(self) -> None:
        return None

    def stop_and_close(self) -> None:
        return None

    def shutdown(self) -> None:
        return None


class _LegacyFallbackBridge(QObject):
    """Bridge matching pre-D12 signature (no resume_position_ms kwarg) backed by a player window."""

    resolve_item_requested = Signal(object)
    playback_started = Signal(object)
    player_closed = Signal()
    fast_maccms_fallback_requested = Signal(str)

    class _FakePlayer:
        def __init__(self, pos_ms: int) -> None:
            self._pos_ms = pos_ms
            self._pending_seek_ms = 0
            self._last_valid_pos_ms = pos_ms

        def current_position_ms(self) -> int:
            return self._pos_ms

        def last_valid_position_ms(self) -> int:
            return self._last_valid_pos_ms

    class _FakeWindow:
        def __init__(self, pos_ms: int) -> None:
            self.player = _LegacyFallbackBridge._FakePlayer(pos_ms)
            self._last_pos_ms = pos_ms
            self.seek_calls: list[int] = []

        def _set_position(self, ms: int) -> None:
            self._last_pos_ms = int(ms)
            self.seek_calls.append(int(ms))

    def __init__(self, *, pos_ms: int = 0, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.player_window = self._FakeWindow(pos_ms)
        self.played: list[tuple[Any, Any]] = []

    def play_stream(self, item, stream, *, queue=()) -> bool:
        del queue
        self.played.append((item, stream))
        self.playback_started.emit(item)
        return True

    def stop(self) -> None:
        return None

    def stop_and_close(self) -> None:
        return None

    def shutdown(self) -> None:
        return None


# --------------------------------------------------------------------------- 1. Pooled hover preview (10 cards)


def _install_spy_multimedia(monkeypatch: pytest.MonkeyPatch):
    player_instances: list[Any] = []
    audio_instances: list[Any] = []
    widget_instances: list[Any] = []

    class _SpyMediaPlayer(QObject):
        errorOccurred = Signal(object, str)
        mediaStatusChanged = Signal(object)

        class Loops:
            Infinite = -1

        class MediaStatus:
            EndOfMedia = 6

        def __init__(self, parent: QObject | None = None) -> None:
            super().__init__(parent)
            self.audio_output: Any = None
            self.audio_output_calls: list[Any] = []
            self.video_output: Any = None
            self.source: QUrl = QUrl()
            self.source_history: list[str] = []
            self.loops: Any = None
            self.play_calls: int = 0
            self.stop_calls: int = 0
            self.deleted: bool = False
            player_instances.append(self)

        def setAudioOutput(self, ao: Any) -> None:  # noqa: N802
            assert ao is None, "Hover preview must NEVER attach a QAudioOutput!"
            self.audio_output = ao
            self.audio_output_calls.append(ao)

        def audioOutput(self) -> Any:  # noqa: N802
            return self.audio_output

        def setVideoOutput(self, vw: Any) -> None:  # noqa: N802
            self.video_output = vw

        def setLoops(self, loops: Any) -> None:  # noqa: N802
            self.loops = loops

        def setSource(self, url: QUrl) -> None:  # noqa: N802
            self.source = QUrl(url)
            self.source_history.append(self.source.toString())

        def play(self) -> None:
            self.play_calls += 1

        def stop(self) -> None:
            self.stop_calls += 1

        def deleteLater(self) -> None:  # noqa: N802
            self.deleted = True
            super().deleteLater()

    class _ForbiddenAudioOutput(QObject):
        def __init__(self, parent: QObject | None = None) -> None:
            audio_instances.append(self)
            raise AssertionError("QAudioOutput must NEVER be instantiated for hover preview!")

    class _SpyVideoWidget(QWidget):
        def __init__(self, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self.aspect_mode: Any = None
            self.reparent_count: int = 0
            self.deleted: bool = False
            widget_instances.append(self)

        def setAspectRatioMode(self, mode: Any) -> None:  # noqa: N802
            self.aspect_mode = mode

        def setParent(self, parent: QWidget | None, *args: Any) -> None:  # noqa: N802
            self.reparent_count += 1
            super().setParent(parent, *args)

        def deleteLater(self) -> None:  # noqa: N802
            self.deleted = True
            super().deleteLater()

    import PySide6.QtMultimediaWidgets as qmw

    monkeypatch.setattr(vw_mod, "_is_offscreen_qpa", lambda: False)
    monkeypatch.setattr(mp_mod, "multimedia", lambda: (_SpyMediaPlayer, _ForbiddenAudioOutput))
    monkeypatch.setattr(qmw, "QVideoWidget", _SpyVideoWidget)
    return player_instances, audio_instances, widget_instances


class _FakeProxy:
    def __init__(self) -> None:
        self.registered: list[str] = []
        self.cancelled: list[str] = []
        self.trimmed: int = 0
        self.stopped: bool = False

    def register_stream(self, url: str, **_kw: Any) -> str:
        proxied = f"http://127.0.0.1:19999/stream/{len(self.registered)}?src={url}"
        self.registered.append(proxied)
        return proxied

    def cancel_stream(self, proxied_url: str) -> None:
        self.cancelled.append(proxied_url)

    def trim_caches(self) -> None:
        self.trimmed += 1

    def stop(self) -> None:
        self.stopped = True


def test_hover_across_10_cards_reuses_single_player_and_zero_audio_output(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert MAX_ACTIVE_HOVER_PREVIEWS == 1
    players, audios, widgets = _install_spy_multimedia(monkeypatch)

    cards = tuple(
        VhubVideoItem(
            site_key="src_pool",
            video_id=f"p-{i:02d}",
            title=f"SYN-{700 + i} 悬停池化复用测试卡片 {i}",
            url=f"https://pool.example.invalid/watch/{i}",
            cover_url="",
            duration="08:40",
            badge="1080P",
            code=f"SYN-{700 + i}",
            preview_url=f"https://cdn-pool.example.invalid/previews/card_{i}.mp4",
        )
        for i in range(12)
    )
    ad = _FakeAdapter("src_pool", "池化测试源", cards)
    entry = VhubSourceEntry("src_pool", "池化测试源", "builtin_maccms", True, ad.active_base, False, "直连源", 90)
    monkeypatch.setattr(vhub_registry, "active_sources", lambda *, lite_mode=False: [entry])
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda k: ad if k == "src_pool" else None)

    sec1 = VhubSection(
        catalog_loader=_StubCatalogLoader(),
        stream_resolver=_StubStreamResolver(),
        player_bridge=_ResumeAwarePlayerBridge(),
    )
    sec2 = VhubSection(
        catalog_loader=_StubCatalogLoader(),
        stream_resolver=_StubStreamResolver(),
        player_bridge=_ResumeAwarePlayerBridge(),
    )
    monkeypatch.setattr(sec1.covers, "want", lambda *_a, **_kw: None)
    monkeypatch.setattr(sec2.covers, "want", lambda *_a, **_kw: None)
    sec1._hover_preview._proxy = _FakeProxy()
    sec2._hover_preview._proxy = _FakeProxy()

    try:
        for sec in (sec1, sec2):
            sec.resize(1280, 1100)
            sec.show()
        _flush_qt(qapp)
        for sec in (sec1, sec2):
            sec._select_source("src_pool", force_reload=False)
            sec.card_model.set_items(cards)
            sec.body_stack.setCurrentWidget(sec.card_view)
            sec.preview_btn.setChecked(True)
            sec._hover_preview.DELAY_MS = 12
            sec._hover_preview._timer.setInterval(12)
            sec.card_view.doItemsLayout()
        QTest.qWait(25)
        _flush_qt(qapp)

        # Hover across 10 different cards in sequence (with leaves in between)
        for row in range(10):
            sec1.card_view._set_hovered_row(row)
            assert _wait_until(qapp, lambda r=row: sec1.is_preview_active and sec1.active_preview_row == r, timeout_s=2.0)

            # Pooled single QMediaPlayer + QVideoWidget, ZERO QAudioOutput!
            assert len(players) == 1, f"Expected <=1 QMediaPlayer after card {row}, got {len(players)}"
            assert len(widgets) == 1, f"Expected <=1 QVideoWidget after card {row}, got {len(widgets)}"
            assert len(audios) == 0, f"Expected 0 QAudioOutput, got {len(audios)}"
            assert players[0].audioOutput() is None
            assert active_hover_preview_count() == 1
            assert sec1._hover_preview.active_decoder_count == 1
            assert widgets[0].isVisible() is True
            assert widgets[0].parentWidget() is sec1.card_view.viewport()
            assert widgets[0].geometry() == sec1.card_view.cover_rect_for_row(row)
            assert f"card_{row}.mp4" in players[0].source.toString()
            assert players[0].deleted is False
            assert widgets[0].deleted is False

            # Leave card -> stop() + setSource(QUrl()) + hide() in <100ms, pool stays alive
            t0 = time.perf_counter()
            sec1.card_view._set_hovered_row(-1)
            qapp.processEvents()
            leave_ms = (time.perf_counter() - t0) * 1000.0
            assert leave_ms < 100.0, f"Card {row} leave stop took {leave_ms:.2f}ms >= 100ms"
            assert sec1._hover_preview.last_teardown_ms < 100.0
            assert sec1.is_preview_active is False
            assert sec1._hover_preview.active_decoder_count == 0
            assert active_hover_preview_count() == 0
            assert players[0].source == QUrl(), "Leaving a card must clear player source to QUrl()"
            assert players[0].stop_calls >= row + 1
            assert widgets[0].isVisible() is False
            assert players[0].deleted is False
            assert widgets[0].deleted is False

        assert players[0].play_calls == 10
        assert widgets[0].reparent_count == 0, "Moving across cards in the same view must NOT reparent QVideoWidget"

        # Hovering in a second VhubSection reuses the SAME pooled player and reparents the widget cleanly!
        sec2.card_view._set_hovered_row(2)
        assert _wait_until(qapp, lambda: sec2.is_preview_active and sec2.active_preview_row == 2, timeout_s=2.0)
        assert len(players) == 1
        assert len(widgets) == 1
        assert len(audios) == 0
        assert active_hover_preview_count() == 1
        assert widgets[0].parentWidget() is sec2.card_view.viewport()
        assert widgets[0].reparent_count == 1

        # Shutting down sec1 while sec2 is alive keeps the pool intact
        sec1.shutdown()
        assert players[0].deleted is False
        assert widgets[0].deleted is False

        # Shutting down the last live section destroys the pooled QMediaPlayer & QVideoWidget
        sec2.shutdown()
        assert players[0].deleted is True
        assert widgets[0].deleted is True
        assert sec2._hover_preview.has_pooled_player is False
    finally:
        sec1.shutdown()
        sec2.shutdown()
        sec1.close()
        sec2.close()
        sec1.deleteLater()
        sec2.deleteLater()
        _flush_qt(qapp)


def test_hover_leave_scroll_hide_and_tab_switch_stop_and_clear_under_100ms(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    players, audios, widgets = _install_spy_multimedia(monkeypatch)
    cards = tuple(
        VhubVideoItem(
            site_key="src_fast",
            video_id=f"f-{i:02d}",
            title=f"SYN-{750 + i} 离开清源测试 {i}",
            url=f"https://fast.example.invalid/watch/{i}",
            cover_url="",
            duration="09:15",
            badge="HD",
            code=f"SYN-{750 + i}",
            preview_url=f"https://cdn-fast.example.invalid/clips/{i}.mp4",
        )
        for i in range(18)
    )
    ad = _FakeAdapter("src_fast", "快停测试源", cards)
    entry = VhubSourceEntry("src_fast", "快停测试源", "builtin_maccms", True, ad.active_base, False, "直连源", 80)
    monkeypatch.setattr(vhub_registry, "active_sources", lambda *, lite_mode=False: [entry])
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda k: ad if k == "src_fast" else None)

    tabs = QTabWidget()
    tabs.resize(960, 480)
    sec = VhubSection(
        catalog_loader=_StubCatalogLoader(),
        stream_resolver=_StubStreamResolver(),
        player_bridge=_ResumeAwarePlayerBridge(),
    )
    monkeypatch.setattr(sec.covers, "want", lambda *_a, **_kw: None)
    sec._hover_preview._proxy = _FakeProxy()
    tabs.addTab(sec, "视频")
    tabs.addTab(QWidget(), "其他")
    tabs.show()
    qapp.processEvents()

    try:
        sec._select_source("src_fast", force_reload=False)
        sec.card_model.set_items(cards)
        sec.body_stack.setCurrentWidget(sec.card_view)
        sec.preview_btn.setChecked(True)
        sec._hover_preview.DELAY_MS = 12
        sec._hover_preview._timer.setInterval(12)
        sec.card_view.doItemsLayout()
        _flush_qt(qapp)

        def _activate(row: int) -> None:
            sec.card_view._set_hovered_row(row)
            assert _wait_until(qapp, lambda: sec.is_preview_active and sec.active_preview_row == row, timeout_s=2.0)

        def _assert_parked(label: str, elapsed_ms: float) -> None:
            assert elapsed_ms < 100.0, f"{label} took {elapsed_ms:.2f}ms >= 100ms"
            assert sec._hover_preview.last_teardown_ms < 100.0
            assert sec.is_preview_active is False
            assert sec._hover_preview.active_decoder_count == 0
            assert active_hover_preview_count() == 0
            assert players[0].source == QUrl(), f"{label} did not clear player source"
            assert widgets[0].isVisible() is False
            assert players[0].deleted is False

        # 1. Viewport Leave event
        _activate(0)
        t0 = time.perf_counter()
        QCoreApplication.sendEvent(sec.card_view.viewport(), QEvent(QEvent.Leave))
        _assert_parked("viewport leave", (time.perf_counter() - t0) * 1000.0)

        # 2. Scrollbar scroll-out
        _activate(1)
        sb = sec.card_view.verticalScrollBar()
        assert sb.maximum() > 0
        t0 = time.perf_counter()
        sb.setValue(min(sb.maximum(), 140))
        qapp.processEvents()
        _assert_parked("scroll", (time.perf_counter() - t0) * 1000.0)
        sb.setValue(0)
        sec.card_view._set_hovered_row(-1)
        qapp.processEvents()

        # 3. Tab switch
        _activate(0)
        t0 = time.perf_counter()
        tabs.setCurrentIndex(1)
        qapp.processEvents()
        _assert_parked("tab switch", (time.perf_counter() - t0) * 1000.0)

        # 4. Hide event
        tabs.setCurrentIndex(0)
        sec.card_view._set_hovered_row(-1)
        qapp.processEvents()
        _activate(0)
        t0 = time.perf_counter()
        tabs.hide()
        qapp.processEvents()
        _assert_parked("hide", (time.perf_counter() - t0) * 1000.0)

        assert len(players) == 1
        assert len(widgets) == 1
        assert len(audios) == 0
    finally:
        sec.shutdown()
        tabs.close()
        tabs.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 2. VhubAltSourceStrip resume position forwarding


def test_vhub_alt_source_strip_forwards_current_position_ms_standalone_and_end_to_end(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item_a = VhubVideoItem(
        site_key="src_a",
        video_id="a-801",
        title="SYN-801 跨源续播测试片源",
        url="https://src-a.example.invalid/v/801",
        cover_url="",
        duration="42:00",
        badge="1080P",
        code="SYN-801",
    )
    item_b = VhubVideoItem(
        site_key="src_b",
        video_id="b-801",
        title="SYN-801 跨源续播测试片源",
        url="https://src-b.example.invalid/v/801",
        cover_url="",
        duration="42:00",
        badge="1080P",
        code="SYN-801",
        direct_play_url="https://hls-b.example.invalid/801/index.m3u8",
    )
    alt_b = VhubAlternateSource("src_b", "备用直连乙", item_b, "code", 1.0, 92, True)

    # Part A: Standalone VhubAltSourceStrip forwards live & fallback current_position_ms()
    live_pos = [142_500]
    strip = VhubAltSourceStrip(position_provider=lambda: live_pos[0])
    received_at: list[tuple[Any, int]] = []
    received_legacy: list[Any] = []
    strip.alternate_selected_at.connect(lambda a, p: received_at.append((a, p)))
    strip.alternate_selected.connect(lambda a: received_legacy.append(a))
    try:
        strip.set_alternates("SYN-801", [alt_b])
        strip.show()
        qapp.processEvents()
        assert strip.current_position_ms() == 142_500

        # Live position advances before click -> fresher timestamp forwarded
        live_pos[0] = 158_200
        QTest.mouseClick(strip.pill_buttons()[0], Qt.LeftButton)
        qapp.processEvents()
        assert len(received_at) == 1
        assert received_at[0][0] is alt_b
        assert received_at[0][1] == 158_200
        assert strip.last_selected_position_ms == 158_200
        assert len(received_legacy) == 1

        # If live player later stalls/resets to 0, stored snapshot fallback is preserved!
        live_pos[0] = 0
        assert strip.current_position_ms() == 142_500
    finally:
        strip.shutdown()
        strip.close()
        strip.deleteLater()
        _flush_qt(qapp)

    # Part B: End-to-end VhubSection + VhubAltSourceStrip click & automatic cross-source switch
    ad_a = _FakeAdapter("src_a", "主源甲", (item_a,))
    ad_b = _FakeAdapter("src_b", "备用直连乙", (item_b,))
    entries = [
        VhubSourceEntry("src_a", "主源甲", "builtin_maccms", True, ad_a.active_base, False, "直连源", 140),
        VhubSourceEntry("src_b", "备用直连乙", "builtin_maccms", True, ad_b.active_base, False, "直连源", 92),
    ]
    monkeypatch.setattr(vhub_registry, "active_sources", lambda *, lite_mode=False: list(entries))
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda k: {"src_a": ad_a, "src_b": ad_b}.get(k))

    cat_loader = _StubCatalogLoader()
    stream_resolver = _StubStreamResolver()
    bridge = _ResumeAwarePlayerBridge(pos_ms=185_250)
    section = VhubSection(
        catalog_loader=cat_loader,
        stream_resolver=stream_resolver,
        player_bridge=bridge,
    )
    monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)
    section.resize(1120, 720)
    section.show()
    qapp.processEvents()

    try:
        section._select_source("src_a", force_reload=True)
        cat_loader.loaded.emit(
            cat_loader.calls[-1]["req_id"],
            VhubCatalogPage(site_key="src_a", items=(item_a,), page=1),
        )
        qapp.processEvents()
        assert section.current_position_ms() == 185_250

        # 1. User clicks alternate pill on VhubAltSourceStrip -> forwards 185_250ms to play_stream!
        section.apply_alternate_sources(item_a, [alt_b])
        assert section.alt_source_strip.isVisible() is True
        QTest.mouseClick(section.alt_source_strip.pill_buttons()[0], Qt.LeftButton)
        qapp.processEvents()
        assert len(stream_resolver.calls) == 1
        assert stream_resolver.calls[-1]["adapter_key"] == "src_b"

        stream_b = VhubStreamResult(
            url=item_b.direct_play_url,
            is_hls=True,
            candidates=(VhubStreamCandidate(url=item_b.direct_play_url, label="1080P", quality="1080P", is_hls=True),),
            title=item_b.title,
            code=item_b.code,
        )
        stream_resolver.resolved.emit(stream_resolver.calls[-1]["req_id"], stream_b)
        qapp.processEvents()
        assert len(bridge.played) == 1
        assert bridge.played[0][0].site_key == "src_b"
        assert bridge.played[0][2] == 185_250

        # 2. Automatic cross-source switch captures position before player resets to 0
        bridge.pos_ms = 247_800
        section.find_alternate_sources_async(item_a, auto_switch=True)
        bridge.pos_ms = 0  # simulate player stalling/resetting mid-search
        assert _wait_until(qapp, lambda: len(stream_resolver.calls) == 2, timeout_s=3.0)
        stream_resolver.resolved.emit(stream_resolver.calls[-1]["req_id"], stream_b)
        qapp.processEvents()
        assert len(bridge.played) == 2
        assert bridge.played[1][2] == 247_800
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)

    # Part C: Pre-D12 bridge without resume_position_ms kwarg uses player_window fallback seamlessly
    legacy_bridge = _LegacyFallbackBridge(pos_ms=93_400)
    legacy_resolver = _StubStreamResolver()
    sec_legacy = VhubSection(
        catalog_loader=_StubCatalogLoader(),
        stream_resolver=legacy_resolver,
        player_bridge=legacy_bridge,
    )
    monkeypatch.setattr(sec_legacy.covers, "want", lambda *_a, **_kw: None)
    sec_legacy.resize(1024, 640)
    sec_legacy.show()
    qapp.processEvents()
    try:
        assert sec_legacy.current_position_ms() == 93_400
        sec_legacy.apply_alternate_sources(item_a, [alt_b])
        QTest.mouseClick(sec_legacy.alt_source_strip.pill_buttons()[0], Qt.LeftButton)
        qapp.processEvents()
        stream_b = VhubStreamResult(url=item_b.direct_play_url, is_hls=True, title=item_b.title, code=item_b.code)
        legacy_resolver.resolved.emit(legacy_resolver.calls[-1]["req_id"], stream_b)
        qapp.processEvents()
        assert len(legacy_bridge.played) == 1
        assert legacy_bridge.player_window.player._pending_seek_ms == 93_400
        assert legacy_bridge.player_window.seek_calls == [93_400]
    finally:
        sec_legacy.shutdown()
        sec_legacy.close()
        sec_legacy.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 3. QMenu/QDialog deleteLater & static privacy/hygiene


def test_qmenu_qdialog_delete_later_and_static_privacy_gates(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Static hygiene, zero disclosure, zero hex, zero QAudioOutput calls, <=20-char tooltips
    for path in OWNED_FILES:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path.name}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {path.name}"
        text = raw.decode("utf-8")
        assert FORBIDDEN_DISCLOSURE_RE.findall(text) == [], f"Disclosure hit in {path.name}"

    for ui_path in UI_OWNED_FILES:
        text = ui_path.read_text(encoding="utf-8")
        assert _HEX_COLOR_RE.findall(text) == [], f"Hardcoded hex color in {ui_path.name}"
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
                if node.args and isinstance(node.args[-1], ast.Constant) and isinstance(node.args[-1].value, str):
                    tip = re.sub(r"\s+", "", node.args[-1].value)
                    assert len(tip) <= 20, f"Tooltip > 20 chars in {ui_path.name}:{node.lineno}: {tip!r}"
            if ui_path.name == "vhub_widgets.py" and isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id == "QAudioOutput":
                    raise AssertionError(f"QAudioOutput instantiation forbidden in vhub_widgets.py:{node.lineno}")
        for top in tree.body:
            if isinstance(top, ast.Import):
                for alias in top.names:
                    assert "QtWebEngine" not in alias.name
            elif isinstance(top, ast.ImportFrom) and top.module:
                assert "QtWebEngine" not in top.module

    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules

    # 2. Runtime QMenu(self) and QDialog(self) deleteLater verification
    item = VhubVideoItem(
        site_key="src_menu",
        video_id="m-1",
        title="SYN-901 菜单销毁验证",
        url="https://menu.example.invalid/v/1",
        cover_url="",
    )
    ad = _FakeAdapter("src_menu", "菜单源", (item,))
    entry = VhubSourceEntry("src_menu", "菜单源", "builtin_maccms", True, ad.active_base, False, "直连源", 88)
    monkeypatch.setattr(vhub_registry, "active_sources", lambda *, lite_mode=False: [entry])
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda k: ad if k == "src_menu" else None)

    section = VhubSection(
        catalog_loader=_StubCatalogLoader(),
        stream_resolver=_StubStreamResolver(),
        player_bridge=_ResumeAwarePlayerBridge(),
    )
    monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)
    section.resize(960, 600)
    section.show()
    qapp.processEvents()

    menu_destroyed: list[bool] = []
    drawer_destroyed: list[bool] = []
    try:
        section._select_source("src_menu", force_reload=False)
        section.card_model.set_items((item,))
        section.body_stack.setCurrentWidget(section.card_view)
        qapp.processEvents()

        # Context QMenu(self) -> schedules deleteLater on hide
        section._on_card_context_menu(section.card_model.index(0, 0), QPoint(120, 120))
        menu = section._ctx_menu
        assert menu is not None
        menu.destroyed.connect(lambda *_a: menu_destroyed.append(True))
        menu.close()
        _flush_qt(qapp)
        assert menu_destroyed == [True], "Card context QMenu must be destroyed via deleteLater()"

        # VhubSourceDrawer(self) QDialog -> schedules deleteLater on shutdown
        drawer = section.open_source_drawer()
        assert drawer is not None
        drawer.destroyed.connect(lambda *_a: drawer_destroyed.append(True))
        section.shutdown()
        _flush_qt(qapp)
        assert drawer_destroyed == [True], "VhubSourceDrawer QDialog must be destroyed via deleteLater()"
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 4. Dual-theme contrast & 1260x830 screenshots


def test_vhub_d11_obsidian_alabaster_contrast_and_1260x830_screenshots(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    palettes = (
        ((30, 41, 59), (15, 23, 42)),
        ((30, 58, 95), (23, 37, 84)),
        ((49, 46, 129), (30, 27, 75)),
        ((19, 78, 74), (4, 47, 46)),
        ((63, 63, 70), (24, 24, 27)),
        ((76, 29, 149), (46, 16, 101)),
        ((31, 41, 55), (17, 24, 39)),
        ((55, 48, 163), (30, 27, 75)),
    )
    cover_pngs = {
        f"https://cdn.example.invalid/d11/cover-{i}.png": _make_cover_png(
            f"SYN-{801 + i}",
            "1080P HLS · 池化预览与跨源续播",
            c0,
            c1,
        )
        for i, (c0, c1) in enumerate(palettes)
    }
    monkeypatch.setattr(
        vs_mod.vhub_registry,
        "fetch_cover_bytes",
        lambda url, headers=None, stop=None, **_kw: cover_pngs.get(url, next(iter(cover_pngs.values()))),
    )

    cat_loader = _StubCatalogLoader()
    stream_resolver = _StubStreamResolver()
    player_bridge = _ResumeAwarePlayerBridge(pos_ms=128_000)
    section = VhubSection(
        catalog_loader=cat_loader,
        stream_resolver=stream_resolver,
        player_bridge=player_bridge,
    )
    monkeypatch.setattr(section, "_open_gate_dialog", lambda *_a, **_kw: None)
    section.resize(1260, 830)
    section.show()
    qapp.processEvents()

    try:
        section.on_enter()
        init_req = cat_loader.calls[-1]["req_id"]
        cur_key = section.current_source_key
        demo_items = tuple(
            VhubVideoItem(
                site_key=cur_key,
                video_id=f"d11-{i}",
                title=f"SYN-{801 + i} 合成测试影片示例 · 悬停静音预览池化与跨源续播演示",
                url=f"https://vod.example.invalid/watch/{801 + i}",
                cover_url=f"https://cdn.example.invalid/d11/cover-{i}.png",
                duration=f"01:{10 + i * 4:02d}:20",
                badge="1080P" if i % 2 == 0 else "4K",
                code=f"SYN-{801 + i}",
                preview_url=f"https://cdn.example.invalid/d11/preview-{i}.mp4",
                direct_play_url=f"https://hls.example.invalid/d11/{801 + i}/index.m3u8",
            )
            for i in range(8)
        )
        demo_cats = (
            VhubCategory("all", "全部最新"),
            VhubCategory("hd", "高清正片"),
            VhubCategory("sub", "双语字幕"),
            VhubCategory("doc", "精选专题"),
        )
        cat_loader.loaded.emit(
            init_req,
            VhubCatalogPage(site_key=cur_key, items=demo_items, page=1, has_next=True, categories=demo_cats),
        )
        assert _wait_until(
            qapp,
            lambda: all(section.card_model.cover_image(it.cover_url) is not None for it in demo_items),
            timeout_s=4.0,
        )

        section.preview_btn.setChecked(True)
        section.source_bar.set_latency("maccms_shayu", True, 145)
        section.source_bar.set_latency("maccms_fanhao", True, 188)
        section.source_bar.set_latency("maccms_91md", True, 260)
        section.alt_source_btn.show()
        section.state.show()
        section.state.set("单实例静音预览池已就绪 · 跨源切换保留当前进度 02:08", retry=False)

        sample_alts = [
            VhubAlternateSource("maccms_fanhao", "番号直连", demo_items[0], "code", 1.0, 112, True),
            VhubAlternateSource("maccms_91md", "高速镜像", demo_items[0], "code", 1.0, 168, True),
            VhubAlternateSource("maccms_dadi", "大地备用", demo_items[0], "title", 0.96, 235, True),
        ]
        section.apply_alternate_sources(demo_items[0], sample_alts)
        assert section.alt_source_strip.isVisible() is True
        assert section.alt_source_strip.current_position_ms() == 128_000

        screen_dir_raw = os.environ.get("COZONE_D11_SCREEN_DIR", "").strip()
        screen_dir = Path(screen_dir_raw) if screen_dir_raw else (tmp_path / "screens")
        screen_dir.mkdir(parents=True, exist_ok=True)

        for theme_name in ("obsidian", "alabaster"):
            studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
            section.apply_theme()
            qapp.processEvents()

            alt_btn_qss = section.alt_source_btn.styleSheet()
            alt_btn_bg = _extract_qss_color(alt_btn_qss, "QPushButton#vhubAltSourceBtn", "background")
            alt_btn_fg = _extract_qss_color(alt_btn_qss, "QPushButton#vhubAltSourceBtn", "color")
            assert _wcag_ratio(alt_btn_fg, alt_btn_bg) >= 4.5, f"{theme_name}: alt_source_btn contrast < 4.5"

            strip_qss = section.alt_source_strip.styleSheet()
            strip_bg = _extract_qss_color(strip_qss, "QFrame#vhubAltSourceStrip", "background")
            strip_lbl_fg = _extract_qss_color(strip_qss, "QLabel#vhubAltSourceLabel", "color")
            pill_bg = _extract_qss_color(strip_qss, 'QPushButton[vhubAltPill="true"]', "background")
            pill_fg = _extract_qss_color(strip_qss, 'QPushButton[vhubAltPill="true"]', "color")
            close_fg = _extract_qss_color(strip_qss, "QPushButton#vhubAltSourceCloseBtn", "color")
            assert _wcag_ratio(strip_lbl_fg, strip_bg) >= 4.5
            assert _wcag_ratio(pill_fg, pill_bg) >= 4.5
            assert _wcag_ratio(close_fg, strip_bg) >= 4.5

            out_png = screen_dir / f"D11_vhub_{theme_name}.png"
            pix = section.grab()
            assert not pix.isNull()
            assert pix.width() == 1260 and pix.height() == 830
            assert pix.save(str(out_png), "PNG") is True
            assert out_png.is_file() and out_png.stat().st_size > 20_000
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)
