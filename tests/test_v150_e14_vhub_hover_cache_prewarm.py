"""COZONE v1.5.0 E14 offline acceptance suite:
- Preserve warm hover-resolved stream URL & headers in RAM on card click (0 redundant re-resolve, 0 disk leakage)
- Promote in-flight hover pre-resolve & harvest completed results across hover/leave/click transitions
- Wire VhubSection safely (getattr) to standalone player window's next_item_prewarm_requested (Wave 1 & Wave 2)
  to resolve & prewarm the next queued video via prewarm_next_stream in background
- Preserve pooled single muted _VhubHoverPreviewOverlay (0 QAudioOutput) and VhubAltSourceStrip resume forwarding
- Static privacy, zero-hex, WCAG >= 4.5:1 contrast, <=20-char tooltips, and real 1260x830 obsidian/alabaster captures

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
import threading
import time
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QEvent, QIODevice, QObject, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import settings, vhub_models, vhub_registry, vhub_resolver
from cozone.core.cinema_models import CinemaItem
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
    active_hover_preview_count,
    shutdown_hover_preview_pool,
    stop_all_hover_previews,
)
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parent.parent

OWNED_FILES: tuple[Path, ...] = (
    REPO_ROOT / "cozone/gui/studio/vhub_widgets.py",
    REPO_ROOT / "cozone/gui/studio/vhub_section.py",
    REPO_ROOT / "tests/test_v150_e14_vhub_hover_cache_prewarm.py",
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
def _isolated_e14_env(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    for p in root.rglob("*"):
        if p.is_file():
            snap[str(p)] = p.read_bytes()
    return snap


class _StaticResolveAdapter(VhubSiteAdapter):
    def __init__(
        self,
        key: str,
        title: str,
        items: tuple[VhubVideoItem, ...],
        stream_map: dict[str, VhubStreamResult],
        *,
        gate_by_url: dict[str, threading.Event] | None = None,
        started_by_url: dict[str, threading.Event] | None = None,
    ) -> None:
        self.key = key
        self.title = title
        self.mirrors = (f"https://{key}.example.invalid/api.php/provide/vod",)
        self.requires_webengine_catalog = False
        self.requires_webengine_stream = False
        self._items = items
        self._stream_map = dict(stream_map)
        self._gate_by_url = dict(gate_by_url or {})
        self._started_by_url = dict(started_by_url or {})
        self.resolve_calls: list[str] = []
        self.cancelled_calls: list[str] = []

    def categories(self) -> list[VhubCategory]:
        return [VhubCategory("all", "全部最新")]

    def fetch_catalog(self, category="", page=1, *, query="", session=None, cookies=None, stop=None):
        del category, query, session, cookies
        if stop is not None and stop():
            return VhubCatalogPage(site_key=self.key, items=(), page=page, has_next=False)
        return VhubCatalogPage(site_key=self.key, items=self._items, page=page, has_next=False)

    def resolve_stream_static(self, item, *, session=None, cookies=None, stop=None):
        del session, cookies
        self.resolve_calls.append(item.url)
        ev_started = self._started_by_url.get(item.url)
        if ev_started is not None:
            ev_started.set()
        gate = self._gate_by_url.get(item.url)
        if gate is not None:
            deadline = time.monotonic() + 3.0
            while not gate.is_set() and time.monotonic() < deadline:
                if callable(stop) and stop():
                    self.cancelled_calls.append(item.url)
                    return None
                gate.wait(0.01)
        if callable(stop) and stop():
            self.cancelled_calls.append(item.url)
            return None
        return self._stream_map.get(item.url)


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
        req_id = f"cat-e14-{self._seq}"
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
        req_id = f"stream-e14-{self._seq}"
        self.calls.append({"req_id": req_id, "item": item, "adapter_key": getattr(adapter, "key", "")})
        return req_id

    def cancel(self, request_id: str = "") -> None:
        del request_id

    def shutdown(self) -> None:
        return None


class _FakeHoverProxy:
    def __init__(self) -> None:
        self.registered: list[str] = []
        self.cancelled: list[str] = []
        self.trimmed: int = 0
        self.stopped: bool = False

    def register_stream(self, url: str, **_kw: Any) -> str:
        proxied = f"http://127.0.0.1:19991/stream/{len(self.registered)}?src={url}"
        self.registered.append(proxied)
        return proxied

    def cancel_stream(self, proxied_url: str) -> None:
        self.cancelled.append(proxied_url)

    def trim_caches(self) -> None:
        self.trimmed += 1

    def stop(self) -> None:
        self.stopped = True


class _SpyCinemaProxy:
    def __init__(self) -> None:
        self.prewarm_calls: list[dict[str, Any]] = []

    def prewarm_next_stream(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        filter_ads: bool = True,
        ad_strip: bool | None = None,
        public_only: bool = False,
        trusted_proxy: str | None = None,
    ) -> str:
        self.prewarm_calls.append(
            {
                "url": url,
                "headers": dict(headers or {}),
                "proxy": proxy,
                "filter_ads": filter_ads,
                "ad_strip": ad_strip,
                "public_only": public_only,
                "trusted_proxy": trusted_proxy,
            }
        )
        return f"http://127.0.0.1:19888/prewarm/{len(self.prewarm_calls)}.m3u8"


class _SpyStandalonePlayer(QObject):
    def __init__(self, *, with_prewarm_episode: bool = True) -> None:
        super().__init__()
        self._proxy = _SpyCinemaProxy()
        self.prewarm_episode_calls: list[dict[str, Any]] = []
        self._with_prewarm_episode = with_prewarm_episode
        if not with_prewarm_episode:
            self.prewarm_next_episode = None  # type: ignore[assignment]

    def prewarm_next_episode(
        self,
        ep_url: str,
        *,
        headers: dict[str, str] | None = None,
        background: bool = True,
        episode_name: str = "",
    ) -> str:
        self.prewarm_episode_calls.append(
            {
                "url": ep_url,
                "headers": dict(headers or {}),
                "background": bool(background),
                "episode_name": str(episode_name),
            }
        )
        return self._proxy.prewarm_next_stream(ep_url, headers=headers)


class _Wave2PlayerWindow(QObject):
    """Standalone player window stub exposing E13's next_item_prewarm_requested signal."""

    next_item_prewarm_requested = Signal(object)

    def __init__(self, *, with_prewarm_episode: bool = True) -> None:
        super().__init__()
        self.player = _SpyStandalonePlayer(with_prewarm_episode=with_prewarm_episode)
        self._queue: list[CinemaItem] = []
        self._queue_pos: int = 0


class _ZeroArgPrewarmPlayerWindow(QObject):
    """Variant player window emitting 0-arg next_item_prewarm_requested()."""

    next_item_prewarm_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.player = _SpyStandalonePlayer(with_prewarm_episode=False)
        self._queue: list[CinemaItem] = []
        self._queue_pos: int = 0


class _Wave1PlayerWindow(QObject):
    """Wave-1 player window WITHOUT next_item_prewarm_requested attribute."""

    def __init__(self) -> None:
        super().__init__()
        self.player = _SpyStandalonePlayer(with_prewarm_episode=True)
        self._queue: list[CinemaItem] = []
        self._queue_pos: int = 0


class _SpyPlayerBridge(QObject):
    resolve_item_requested = Signal(object)
    playback_started = Signal(object)
    player_closed = Signal()
    fast_maccms_fallback_requested = Signal(str)

    def __init__(
        self,
        *,
        window_factory=None,
        pos_ms: int = 0,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._window_factory = window_factory
        self._window: Any = None
        self.pos_ms = int(pos_ms)
        self.current_item: Any = None
        self._item_by_vod_id: dict[str, Any] = {}
        self.played: list[tuple[Any, Any, int]] = []

    @property
    def player_window(self) -> Any:
        return self._window

    def current_position_ms(self) -> int:
        return int(self.pos_ms)

    def play_stream(self, item, stream, *, queue=(), resume_position_ms: int = 0) -> bool:
        if self._window is None and callable(self._window_factory):
            self._window = self._window_factory()
        self.current_item = item
        self._item_by_vod_id.clear()
        q_items = list(queue or (item,))
        cinema_q: list[CinemaItem] = []
        cur_idx = 0
        for idx, it in enumerate(q_items):
            vid = str(getattr(it, "code", "") or getattr(it, "video_id", "") or f"v{idx}")
            self._item_by_vod_id[vid] = it
            ci = CinemaItem(
                key=f"{getattr(it, 'site_key', '')}:{getattr(it, 'video_id', '')}",
                vod_id=vid,
                title=str(getattr(it, "title", "")),
                source_id=str(getattr(it, "site_key", "")),
                source_name=str(getattr(it, "site_key", "")),
                remarks=str(getattr(it, "code", "")),
                poster_url=str(getattr(it, "cover_url", "")),
                detail_url=str(getattr(it, "url", "")),
            )
            cinema_q.append(ci)
            if getattr(it, "url", "") == getattr(item, "url", ""):
                cur_idx = idx
        if self._window is not None:
            self._window._queue = cinema_q
            self._window._queue_pos = cur_idx
        self.played.append((item, stream, int(resume_position_ms)))
        self.playback_started.emit(item)
        return True

    def stop(self) -> None:
        return None

    def stop_and_close(self) -> None:
        return None

    def shutdown(self) -> None:
        return None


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
            self.video_output: Any = None
            self.source: QUrl = QUrl()
            self.play_calls: int = 0
            self.stop_calls: int = 0
            self.deleted: bool = False
            player_instances.append(self)

        def setAudioOutput(self, ao: Any) -> None:  # noqa: N802
            assert ao is None, "Hover preview must NEVER attach a QAudioOutput!"
            self.audio_output = ao

        def audioOutput(self) -> Any:  # noqa: N802
            return self.audio_output

        def setVideoOutput(self, vw: Any) -> None:  # noqa: N802
            self.video_output = vw

        def setLoops(self, loops: Any) -> None:  # noqa: N802
            del loops

        def setSource(self, url: QUrl) -> None:  # noqa: N802
            self.source = QUrl(url)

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
            self.deleted: bool = False
            widget_instances.append(self)

        def setAspectRatioMode(self, mode: Any) -> None:  # noqa: N802
            del mode

        def deleteLater(self) -> None:  # noqa: N802
            self.deleted = True
            super().deleteLater()

    import PySide6.QtMultimediaWidgets as qmw

    monkeypatch.setattr(vw_mod, "_is_offscreen_qpa", lambda: False)
    monkeypatch.setattr(mp_mod, "multimedia", lambda: (_SpyMediaPlayer, _ForbiddenAudioOutput))
    monkeypatch.setattr(qmw, "QVideoWidget", _SpyVideoWidget)
    return player_instances, audio_instances, widget_instances


# --------------------------------------------------------------------------- 1. Preserve warm hover-resolved cache on card click


def test_hover_previewed_card_click_preserves_ram_cache_skips_reresolve_and_leaks_zero_disk(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert MAX_ACTIVE_HOVER_PREVIEWS == 1
    players, audios, widgets = _install_spy_multimedia(monkeypatch)

    item0 = VhubVideoItem(
        site_key="src_warm",
        video_id="w-001",
        title="SYN-901 悬停缓存点击零重解测试",
        url="https://warm.example.invalid/watch/901/",
        cover_url="",
        duration="18:45",
        badge="1080P",
        code="SYN-901",
        preview_url="https://cdn-warm.example.invalid/previews/901.mp4",
    )
    item1 = VhubVideoItem(
        site_key="src_warm",
        video_id="w-002",
        title="SYN-902 在途悬停解析点击晋升测试",
        url="https://warm.example.invalid/watch/902",
        cover_url="",
        duration="22:10",
        badge="4K",
        code="SYN-902",
        preview_url="https://cdn-warm.example.invalid/previews/902.mp4",
    )
    item2 = VhubVideoItem(
        site_key="src_warm",
        video_id="w-003",
        title="SYN-903 离场前已完结缓存回收测试",
        url="https://warm.example.invalid/watch/903",
        cover_url="",
        duration="15:30",
        badge="1080P",
        code="SYN-903",
    )

    secret_tok_0 = "RAM_ONLY_HOVER_TOK_901"
    secret_tok_1 = "RAM_ONLY_PROMOTE_TOK_902"
    secret_tok_2 = "RAM_ONLY_HARVEST_TOK_903"

    stream0 = VhubStreamResult(
        url=f"https://cdn-warm.example.invalid/hls/901/index.m3u8?token={secret_tok_0}",
        headers={
            "Referer": "https://warm.example.invalid/watch/901/",
            "Origin": "https://warm.example.invalid",
            "X-Warm-Auth": secret_tok_0,
        },
        is_hls=True,
        candidates=(
            VhubStreamCandidate(
                url=f"https://cdn-warm.example.invalid/hls/901/index.m3u8?token={secret_tok_0}",
                label="1080P",
                quality="1080P",
                is_hls=True,
            ),
        ),
        title=item0.title,
        code=item0.code,
    )
    stream1 = VhubStreamResult(
        url=f"https://cdn-warm.example.invalid/hls/902/index.m3u8?token={secret_tok_1}",
        headers={
            "Referer": "https://warm.example.invalid/watch/902",
            "X-Warm-Auth": secret_tok_1,
        },
        is_hls=True,
        candidates=(
            VhubStreamCandidate(
                url=f"https://cdn-warm.example.invalid/hls/902/index.m3u8?token={secret_tok_1}",
                label="4K",
                quality="4K",
                is_hls=True,
            ),
        ),
        title=item1.title,
        code=item1.code,
    )
    stream2 = VhubStreamResult(
        url=f"https://cdn-warm.example.invalid/hls/903/index.m3u8?token={secret_tok_2}",
        headers={"Referer": "https://warm.example.invalid/watch/903"},
        is_hls=True,
        title=item2.title,
        code=item2.code,
    )

    gate_item1 = threading.Event()
    started_item1 = threading.Event()
    ad = _StaticResolveAdapter(
        "src_warm",
        "预解析测试源",
        (item0, item1, item2),
        {item0.url: stream0, item1.url: stream1, item2.url: stream2},
        gate_by_url={item1.url: gate_item1},
        started_by_url={item1.url: started_item1},
    )
    entry = VhubSourceEntry("src_warm", "预解析测试源", "builtin_maccms", True, ad.active_base, False, "直连源", 85)
    monkeypatch.setattr(vhub_registry, "active_sources", lambda *, lite_mode=False: [entry])
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda k: ad if k == "src_warm" else None)

    cat_loader = _StubCatalogLoader()
    stream_resolver = _StubStreamResolver()
    bridge = _SpyPlayerBridge()
    section = VhubSection(
        catalog_loader=cat_loader,
        stream_resolver=stream_resolver,
        player_bridge=bridge,
    )
    monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)
    hover_proxy = _FakeHoverProxy()
    section._hover_preview._proxy = hover_proxy
    section._hover_preresolve_enabled = True
    section._hover_preresolve_timer.setInterval(15)
    section._hover_preview.DELAY_MS = 15
    section._hover_preview._timer.setInterval(15)

    before_disk = _snapshot_tree(tmp_path)

    try:
        section.resize(1260, 830)
        section.show()
        section._select_source("src_warm", force_reload=False)
        section.card_model.set_items((item0, item1, item2))
        section.body_stack.setCurrentWidget(section.card_view)
        section.preview_btn.setChecked(True)
        section.card_view.doItemsLayout()
        _flush_qt(qapp)

        # --- Case 1a: Hover card 0 -> muted preview activates AND hover pre-resolve warms RAM cache ---
        section.card_view._set_hovered_row(0)
        assert _wait_until(
            qapp,
            lambda: section.is_preview_active
            and section.active_preview_row == 0
            and section._get_cached_stream(item0) is not None,
            timeout_s=3.0,
        )
        assert len(players) == 1
        assert len(widgets) == 1
        assert len(audios) == 0
        assert active_hover_preview_count() == 1
        assert section._hover_preview.get_warm_preview(item0) is not None
        assert ad.resolve_calls == [item0.url]

        # Click card 0 while hover preview is active:
        # - Hover preview parks cleanly (<100ms, QUrl(), hidden) WITHOUT trimming proxy cache
        # - Warm RAM stream URL + headers are preserved & passed directly to player_bridge
        # - ZERO redundant stream_resolver.resolve_async calls!
        prev_trim_count = hover_proxy.trimmed
        section._on_card_clicked(section.card_model.index(0, 0))
        qapp.processEvents()

        assert section.is_preview_active is False
        assert active_hover_preview_count() == 0
        assert section._hover_preview.last_teardown_ms < 100.0
        assert players[0].source == QUrl()
        assert widgets[0].isVisible() is False
        assert hover_proxy.trimmed == prev_trim_count, "Card click stop(preserve_cache=True) must not trim warm cache"
        assert section._hover_preview.get_warm_preview(item0) is not None
        assert stream_resolver.calls == [], "Clicking a hover-resolved card must NOT trigger a redundant re-resolve!"
        assert len(bridge.played) == 1
        played_item, played_stream, _resume = bridge.played[0]
        assert played_item.video_id == item0.video_id
        assert played_stream.url == stream0.url
        assert played_stream.headers == stream0.headers
        assert section._get_cached_stream(item0) is not None, "Warm stream entry must remain cached in RAM!"

        # Clicking the same card a second time still hits RAM cache with 0 re-resolve
        section._on_card_clicked(section.card_model.index(0, 0))
        qapp.processEvents()
        assert stream_resolver.calls == []
        assert len(bridge.played) == 2

        # --- Case 1b: In-flight hover pre-resolve on card 1 is PROMOTED on click (not cancelled & restarted!) ---
        section.card_view._set_hovered_row(1)
        assert _wait_until(qapp, lambda: started_item1.is_set(), timeout_s=3.0)
        assert section._hover_preresolve_worker is not None
        assert section._get_cached_stream(item1) is None

        # User clicks card 1 mid-resolve -> promotes existing hover worker instead of cancelling it!
        section._on_card_clicked(section.card_model.index(1, 0))
        qapp.processEvents()
        assert section._hover_preresolve_promoted is not None
        assert section.card_model.resolving_url() == item1.url
        assert stream_resolver.calls == []
        # Even a transient mouse-leave during promoted click must NOT cancel the promoted worker!
        section.card_view._set_hovered_row(-1)
        qapp.processEvents()
        assert section._hover_preresolve_promoted is not None

        # Release the in-flight hover worker -> playback starts directly with 0 redundant resolve_async!
        gate_item1.set()
        assert _wait_until(qapp, lambda: len(bridge.played) == 3, timeout_s=3.0)
        assert ad.cancelled_calls == []
        assert stream_resolver.calls == []
        assert bridge.played[2][0].video_id == item1.video_id
        assert bridge.played[2][1].url == stream1.url
        assert bridge.played[2][1].headers == stream1.headers
        assert section._get_cached_stream(item1) is not None

        # --- Case 1c: Completed hover pre-resolve in ready-box is harvested even if Leave fires before click ---
        ready_key = section._stream_cache_key(item2)
        assert ready_key is not None
        with section._hover_preresolve_lock:
            section._hover_preresolve_ready[ready_key] = (item2, stream2)
        # Simulate Leave firing _cancel_hover_preresolve() before Qt delivers done()
        section._cancel_hover_preresolve()
        assert section._get_cached_stream(item2) is not None
        section._on_card_clicked(section.card_model.index(2, 0))
        qapp.processEvents()
        assert stream_resolver.calls == []
        assert len(bridge.played) == 4
        assert bridge.played[3][1].url == stream2.url

        # --- Case 1d: Strictly RAM-only (ZERO resolved URLs or tokens written to disk!) ---
        after_disk = _snapshot_tree(tmp_path)
        for path_str, payload in after_disk.items():
            prev_payload = before_disk.get(path_str)
            if prev_payload == payload:
                continue
            for token in (secret_tok_0, secret_tok_1, secret_tok_2, "cdn-warm.example.invalid"):
                assert token.encode("utf-8") not in payload, f"Resolved URL leaked to disk: {path_str}"

        # Shutdown clears all RAM caches cleanly
        section.shutdown()
        assert len(section._stream_cache) == 0
        assert section._hover_preview.warm_preview_count == 0
        assert len(audios) == 0
    finally:
        gate_item1.set()
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 2. Wire 85% next_item_prewarm_requested (Wave 1 & Wave 2)


def test_next_item_prewarm_requested_wave1_safe_and_wave2_background_preresolve_and_prewarm(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = (
        VhubVideoItem(
            site_key="src_q",
            video_id="q-01",
            title="SYN-911 队列第一部",
            url="https://queue.example.invalid/v/911",
            cover_url="",
            duration="30:00",
            badge="1080P",
            code="SYN-911",
        ),
        VhubVideoItem(
            site_key="src_q",
            video_id="q-02",
            title="SYN-912 队列第二部预热目标",
            url="https://queue.example.invalid/v/912",
            cover_url="",
            duration="32:00",
            badge="4K",
            code="SYN-912",
        ),
        VhubVideoItem(
            site_key="src_q",
            video_id="q-03",
            title="SYN-913 队列第三部零参信号目标",
            url="https://queue.example.invalid/v/913",
            cover_url="",
            duration="28:00",
            badge="1080P",
            code="SYN-913",
        ),
        VhubVideoItem(
            site_key="src_q",
            video_id="q-04",
            title="SYN-914 SSRF 阻断目标",
            url="https://queue.example.invalid/v/914",
            cover_url="",
            duration="20:00",
            badge="1080P",
            code="SYN-914",
        ),
    )

    tok_q2 = "RAM_ONLY_PREWARM_Q2_TOK"
    tok_q3 = "RAM_ONLY_PREWARM_Q3_TOK"
    stream_q1 = VhubStreamResult(
        url="https://cdn-q.example.invalid/hls/911/index.m3u8",
        headers={"Referer": "https://queue.example.invalid/v/911"},
        is_hls=True,
        title=items[0].title,
        code=items[0].code,
    )
    stream_q2 = VhubStreamResult(
        url=f"https://cdn-q.example.invalid/hls/912/index.m3u8?token={tok_q2}",
        headers={
            "Referer": "https://queue.example.invalid/v/912",
            "Origin": "https://queue.example.invalid",
            "X-Queue-Auth": tok_q2,
        },
        is_hls=True,
        candidates=(
            VhubStreamCandidate(
                url=f"https://cdn-q.example.invalid/hls/912/index.m3u8?token={tok_q2}",
                label="4K",
                quality="4K",
                is_hls=True,
            ),
        ),
        title=items[1].title,
        code=items[1].code,
    )
    stream_q3 = VhubStreamResult(
        url=f"https://cdn-q.example.invalid/mp4/913.mp4?token={tok_q3}",
        headers={"Referer": "https://queue.example.invalid/v/913"},
        is_hls=False,
        title=items[2].title,
        code=items[2].code,
    )
    stream_ssrf = VhubStreamResult(
        url="http://169.254.169.254/latest/meta-data/index.m3u8",
        headers={},
        is_hls=True,
        title=items[3].title,
        code=items[3].code,
    )

    ad = _StaticResolveAdapter(
        "src_q",
        "队列预热源",
        items,
        {
            items[0].url: stream_q1,
            items[1].url: stream_q2,
            items[2].url: stream_q3,
            items[3].url: stream_ssrf,
        },
    )
    entry = VhubSourceEntry("src_q", "队列预热源", "builtin_maccms", True, ad.active_base, False, "直连源", 75)
    monkeypatch.setattr(vhub_registry, "active_sources", lambda *, lite_mode=False: [entry])
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda k: ad if k == "src_q" else None)

    before_disk = _snapshot_tree(tmp_path)

    # --- Part A: Wave 1 standalone window (no next_item_prewarm_requested attr) works with zero errors ---
    w1_bridge = _SpyPlayerBridge(window_factory=_Wave1PlayerWindow)
    w1_sec = VhubSection(
        catalog_loader=_StubCatalogLoader(),
        stream_resolver=_StubStreamResolver(),
        player_bridge=w1_bridge,
    )
    monkeypatch.setattr(w1_sec.covers, "want", lambda *_a, **_kw: None)
    try:
        w1_sec._select_source("src_q", force_reload=False)
        w1_sec.card_model.set_items(items)
        w1_sec.body_stack.setCurrentWidget(w1_sec.card_view)
        w1_sec._put_cached_stream(items[0], stream_q1)
        w1_sec._on_card_clicked(w1_sec.card_model.index(0, 0))
        qapp.processEvents()
        assert len(w1_bridge.played) == 1
        assert w1_sec._prewarm_bound_signals == []
    finally:
        w1_sec.shutdown()
        w1_sec.close()
        w1_sec.deleteLater()
        _flush_qt(qapp)

    # --- Part B: Wave 2 window with Signal(object) emitting CinemaItem -> background resolve + prewarm_next_stream ---
    w2_bridge = _SpyPlayerBridge(window_factory=lambda: _Wave2PlayerWindow(with_prewarm_episode=True))
    w2_resolver = _StubStreamResolver()
    w2_sec = VhubSection(
        catalog_loader=_StubCatalogLoader(),
        stream_resolver=w2_resolver,
        player_bridge=w2_bridge,
    )
    monkeypatch.setattr(w2_sec.covers, "want", lambda *_a, **_kw: None)
    try:
        w2_sec._select_source("src_q", force_reload=False)
        w2_sec.card_model.set_items(items)
        w2_sec.body_stack.setCurrentWidget(w2_sec.card_view)
        w2_sec._put_cached_stream(items[0], stream_q1)

        # Start item 0 -> lazily creates Wave2PlayerWindow & auto-binds next_item_prewarm_requested once!
        w2_sec._on_card_clicked(w2_sec.card_model.index(0, 0))
        qapp.processEvents()
        win2 = w2_bridge.player_window
        assert win2 is not None
        assert len(w2_sec._prewarm_bound_signals) == 1
        assert len(win2._queue) == 4
        assert win2._queue_pos == 0

        # Calling _bind_player_prewarm_signal again is strictly idempotent (no duplicate connections)
        w2_sec._bind_player_prewarm_signal()
        assert len(w2_sec._prewarm_bound_signals) == 1

        # Simulate 85% progress threshold -> player window emits next_item_prewarm_requested(next_cinema_item)
        next_ci = win2._queue[1]
        win2.next_item_prewarm_requested.emit(next_ci)
        assert _wait_until(
            qapp,
            lambda: len(win2.player._proxy.prewarm_calls) == 1,
            timeout_s=3.0,
        )

        # Verify background resolve cached stream in RAM AND called prewarm_next_stream with exact URL & headers!
        assert ad.resolve_calls == [items[1].url]
        assert w2_sec._get_cached_stream(items[1]) is not None
        assert len(win2.player.prewarm_episode_calls) == 1
        assert win2.player.prewarm_episode_calls[0]["episode_name"] == "", "Must not disclose title in player overlay"
        pw_call = win2.player._proxy.prewarm_calls[0]
        assert pw_call["url"] == stream_q2.url
        assert pw_call["headers"]["Referer"] == "https://queue.example.invalid/v/912"
        assert pw_call["headers"]["Origin"] == "https://queue.example.invalid"
        assert pw_call["headers"]["X-Queue-Auth"] == tok_q2

        # Re-emitting for the same item is deduplicated (no redundant resolve or proxy prewarm!)
        win2.next_item_prewarm_requested.emit(next_ci)
        qapp.processEvents()
        assert ad.resolve_calls == [items[1].url]
        assert len(win2.player._proxy.prewarm_calls) == 1

        # When player reaches end of item 0 and requests item 1 -> 0ms RAM cache hit, 0 resolve_async!
        w2_bridge.resolve_item_requested.emit(items[1])
        qapp.processEvents()
        assert w2_resolver.calls == []
        assert len(w2_bridge.played) == 2
        assert w2_bridge.played[1][0].video_id == items[1].video_id
        assert w2_bridge.played[1][1].url == stream_q2.url

        # SSRF private/metadata URL returned by adapter is NEVER cached or sent to prewarm_next_stream!
        win2.next_item_prewarm_requested.emit(win2._queue[3])
        assert _wait_until(qapp, lambda: items[3].url in ad.resolve_calls, timeout_s=3.0)
        _flush_qt(qapp)
        assert w2_sec._get_cached_stream(items[3]) is None
        assert len(win2.player._proxy.prewarm_calls) == 1

        # Shutdown disconnects next_item_prewarm_requested cleanly
        w2_sec.shutdown()
        assert w2_sec._prewarm_bound_signals == []
        win2.next_item_prewarm_requested.emit(win2._queue[2])
        _flush_qt(qapp)
        assert items[2].url not in ad.resolve_calls
    finally:
        w2_sec.shutdown()
        w2_sec.close()
        w2_sec.deleteLater()
        _flush_qt(qapp)

    # --- Part C: 0-arg Signal() + direct proxy.prewarm_next_stream fallback (no prewarm_next_episode) ---
    w0_bridge = _SpyPlayerBridge(window_factory=_ZeroArgPrewarmPlayerWindow)
    w0_sec = VhubSection(
        catalog_loader=_StubCatalogLoader(),
        stream_resolver=_StubStreamResolver(),
        player_bridge=w0_bridge,
    )
    monkeypatch.setattr(w0_sec.covers, "want", lambda *_a, **_kw: None)
    try:
        w0_sec._select_source("src_q", force_reload=False)
        w0_sec.card_model.set_items(items)
        w0_sec.body_stack.setCurrentWidget(w0_sec.card_view)
        w0_sec._put_cached_stream(items[1], stream_q2)
        w0_sec._on_card_clicked(w0_sec.card_model.index(1, 0))
        qapp.processEvents()
        win0 = w0_bridge.player_window
        assert win0 is not None and win0._queue_pos == 1

        # 0-arg signal resolves win0._queue[win0._queue_pos + 1] == items[2] and calls proxy.prewarm_next_stream!
        win0.next_item_prewarm_requested.emit()
        assert _wait_until(
            qapp,
            lambda: len(win0.player._proxy.prewarm_calls) == 1,
            timeout_s=3.0,
        )
        assert win0.player._proxy.prewarm_calls[0]["url"] == stream_q3.url
        assert win0.player._proxy.prewarm_calls[0]["headers"]["Referer"] == "https://queue.example.invalid/v/913"
    finally:
        w0_sec.shutdown()
        w0_sec.close()
        w0_sec.deleteLater()
        _flush_qt(qapp)

    # Verify ZERO prewarmed URLs/tokens leaked anywhere to disk
    after_disk = _snapshot_tree(tmp_path)
    for path_str, payload in after_disk.items():
        if before_disk.get(path_str) == payload:
            continue
        for token in (tok_q2, tok_q3, "cdn-q.example.invalid"):
            assert token.encode("utf-8") not in payload, f"Prewarmed URL leaked to disk: {path_str}"


# --------------------------------------------------------------------------- 3. Static privacy, zero-hex, tooltip & import hygiene


def test_e14_static_privacy_zero_hex_tooltips_and_lite_safety() -> None:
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


# --------------------------------------------------------------------------- 4. Dual-theme WCAG >= 4.5:1 contrast & 1260x830 screenshots


def test_e14_vhub_obsidian_alabaster_contrast_and_1260x830_screenshots(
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
        f"https://cdn.example.invalid/e14/cover-{i}.png": _make_cover_png(
            f"SYN-{901 + i}",
            "1080P HLS · 悬停缓存复用与队列预热",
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
    player_bridge = _SpyPlayerBridge(pos_ms=142_000)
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
                video_id=f"e14-{i}",
                title=f"SYN-{901 + i} 合成测试影片示例 · 悬停缓存复用与队列后台预热演示",
                url=f"https://vod.example.invalid/watch/{901 + i}",
                cover_url=f"https://cdn.example.invalid/e14/cover-{i}.png",
                duration=f"01:{12 + i * 3:02d}:15",
                badge="1080P" if i % 2 == 0 else "4K",
                code=f"SYN-{901 + i}",
                preview_url=f"https://cdn.example.invalid/e14/preview-{i}.mp4",
                direct_play_url=f"https://hls.example.invalid/e14/{901 + i}/index.m3u8",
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
        section.source_bar.set_latency("maccms_shayu", True, 132)
        section.source_bar.set_latency("maccms_fanhao", True, 176)
        section.source_bar.set_latency("maccms_91md", True, 245)
        section.alt_source_btn.show()
        section.state.show()
        section.state.set("悬停流缓存就绪 · 队列下一部后台预热已接入", retry=False)

        sample_alts = [
            VhubAlternateSource("maccms_fanhao", "番号直连", demo_items[0], "code", 1.0, 108, True),
            VhubAlternateSource("maccms_91md", "高速镜像", demo_items[0], "code", 1.0, 162, True),
            VhubAlternateSource("maccms_dadi", "大地备用", demo_items[0], "title", 0.96, 228, True),
        ]
        section.apply_alternate_sources(demo_items[0], sample_alts)
        assert section.alt_source_strip.isVisible() is True
        assert section.alt_source_strip.current_position_ms() == 142_000

        screen_dir_raw = os.environ.get("COZONE_E14_SCREEN_DIR", "").strip()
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

            out_png = screen_dir / f"E14_vhub_{theme_name}_1260x830.png"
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
