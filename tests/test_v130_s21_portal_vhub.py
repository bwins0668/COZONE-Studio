"""COZONE v1.3.0 S21 offline acceptance suite:
- 70-source pool integrity & cross-source quick line switcher (`find_alternate_vhub_sources`)
- Disguised image-header TS tolerance & adaptive Referer/Origin header fallback + SSRF + zero disk leakage
- Strict single-active hover-preview decoder cap with <100ms deterministic teardown
- Theme contrast (>= 4.5:1 in obsidian & alabaster), 0 hardcoded hex, <=20-char tooltips, 0 disclosure hits
- Real offscreen 1260x830 VhubSection renders in obsidian and alabaster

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

from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QEvent, QIODevice, QObject, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QTabWidget, QVBoxLayout, QWidget

from cozone.core import settings, vhub_models, vhub_registry, vhub_resolver
from cozone.core.vhub_models import (
    VhubCatalogPage,
    VhubCategory,
    VhubSiteAdapter,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubVideoItem,
)
from cozone.core.vhub_registry import (
    VhubAlternateSource,
    VhubSourceEntry,
    find_alternate_vhub_sources,
    normalize_vhub_match_code,
    normalize_vhub_match_title,
)
from cozone.core.vhub_resolver import (
    VhubStreamResolver,
    build_adaptive_header_fallbacks,
    detect_disguised_ts_playlist,
    find_ts_sync_offset,
    is_disguised_ts_segment,
    normalize_ts_segment_bytes,
    probe_and_normalize_ts_segment,
    resolve_adaptive_stream_headers,
    strip_disguised_image_ts_header,
    validate_stream_result_ssrf,
)
from cozone.gui.studio import vhub_browser as vb_mod
from cozone.gui.studio import vhub_section as vs_mod
from cozone.gui.studio import vhub_widgets as vw_mod
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.vhub_section import VhubSection
from cozone.gui.studio.vhub_widgets import (
    MAX_ACTIVE_HOVER_PREVIEWS,
    VhubAltSourceStrip,
    active_hover_preview_count,
    stop_all_hover_previews,
)
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parent.parent

OWNED_FILES: tuple[Path, ...] = (
    REPO_ROOT / "cozone/core/vhub_registry.py",
    REPO_ROOT / "cozone/core/vhub_resolver.py",
    REPO_ROOT / "cozone/gui/studio/vhub_section.py",
    REPO_ROOT / "cozone/gui/studio/vhub_widgets.py",
    REPO_ROOT / "tests/test_v130_s21_portal_vhub.py",
)

UI_OWNED_FILES: tuple[Path, ...] = (
    REPO_ROOT / "cozone/gui/studio/vhub_section.py",
    REPO_ROOT / "cozone/gui/studio/vhub_widgets.py",
)

_HEX_COLOR_RE = re.compile(r"""["']#[0-9a-fA-F]{3,8}["']""")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 3) -> None:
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
def _isolated_c21_env(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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
    vhub_registry.reload_registry()
    vhub_registry.health_tracker().reset()
    try:
        yield app_root
    finally:
        stop_all_hover_previews()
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


def _make_ts_payload(packets: int = 4) -> bytes:
    out = bytearray()
    for i in range(packets):
        pkt = bytearray(188)
        pkt[0] = 0x47
        pkt[1] = 0x40 if i == 0 else 0x00
        pkt[2] = 0x11
        pkt[3] = 0x10 | (i & 0x0F)
        for j in range(4, 188):
            pkt[j] = (i * 31 + j) & 0xFF
        out.extend(pkt)
    return bytes(out)


def _make_cover_png(code_label: str, subtitle_label: str, c0_rgb: tuple[int, int, int], c1_rgb: tuple[int, int, int]) -> bytes:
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


class _StubCatalogLoader(QObject):
    loaded = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._seq = 0
        self.calls: list[dict[str, Any]] = []

    def load_async(self, adapter, *, category="", page=1, query="", profile=None, cookies=None) -> str:
        self._seq += 1
        req_id = f"cat-c21-{self._seq}"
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
        self._seq += 1
        req_id = f"stream-c21-{self._seq}"
        self.calls.append({"req_id": req_id, "item": item, "adapter_key": getattr(adapter, "key", "")})
        return req_id

    def cancel(self, request_id: str = "") -> None:
        del request_id

    def shutdown(self) -> None:
        return None


class _StubPlayerBridge(QObject):
    resolve_item_requested = Signal(object)
    playback_started = Signal(object)
    player_closed = Signal()
    fast_maccms_fallback_requested = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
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


# --------------------------------------------------------------------------- 1. Static hygiene & 70 sources intact


def test_70_portal_sources_intact_and_static_hygiene_gates() -> None:
    manageable = vhub_registry.all_manageable_sources()
    active_full = vhub_registry.active_sources(lite_mode=False)
    active_lite = vhub_registry.active_sources(lite_mode=True)

    assert len(manageable) == 70
    assert len(active_full) == 60
    assert len(active_lite) == 58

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
        for top in tree.body:
            if isinstance(top, ast.Import):
                for alias in top.names:
                    assert "QtWebEngine" not in alias.name
            elif isinstance(top, ast.ImportFrom) and top.module:
                assert "QtWebEngine" not in top.module

    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


# --------------------------------------------------------------------------- 2. Cross-source quick line switcher


class _AltMockAdapter(VhubSiteAdapter):
    def __init__(
        self,
        key: str,
        title: str,
        items: tuple[VhubVideoItem, ...],
        *,
        fail: bool = False,
        delay_s: float = 0.0,
    ) -> None:
        self.key = key
        self.title = title
        self.mirrors = (f"https://{key}.example.org/api.php/provide/vod",)
        self.requires_webengine_catalog = False
        self.requires_webengine_stream = False
        self._items = items
        self._fail = fail
        self._delay_s = delay_s
        self.queries: list[str] = []

    def categories(self) -> list[VhubCategory]:
        return [VhubCategory("all", "全部最新")]

    def fetch_catalog(self, category="", page=1, *, query="", session=None, cookies=None, stop=None):
        del category, session, cookies
        self.queries.append(query)
        if self._delay_s > 0:
            time.sleep(self._delay_s)
        if stop is not None and stop():
            return VhubCatalogPage(site_key=self.key, items=(), page=page, has_next=False)
        if self._fail:
            raise ConnectionError(f"{self.key} stalled")
        return VhubCatalogPage(site_key=self.key, items=self._items, page=page, has_next=False)


def test_find_alternate_vhub_sources_matches_code_and_title_skips_stalled_and_ranks_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert normalize_vhub_match_code("【1080P】 syn-204 高清版") == "SYN-204"
    assert normalize_vhub_match_title("【中文字幕】SYN-204 都市夜景纪实 (1080P)", strip_code="SYN-204") == "都市夜景纪实"

    stalled_item = VhubVideoItem(
        site_key="src_stalled",
        video_id="st-1",
        title="【1080P】SYN-204 都市夜景纪实特辑 (中文字幕)",
        url="https://src-stalled.example.org/watch/204",
        cover_url="https://cdn.example.org/st.png",
        code="SYN-204",
    )

    ad_stalled = _AltMockAdapter("src_stalled", "卡顿源", (stalled_item,))
    ad_cooldown = _AltMockAdapter(
        "src_cooldown",
        "冷却源",
        (
            VhubVideoItem(
                site_key="src_cooldown",
                video_id="cd-1",
                title="SYN-204 都市夜景纪实特辑",
                url="https://src-cooldown.example.org/watch/204",
                cover_url="",
                code="SYN-204",
                direct_play_url="https://hls.example.org/cd/204.m3u8",
            ),
        ),
    )
    ad_fast = _AltMockAdapter(
        "src_fast",
        "高速直连源",
        (
            VhubVideoItem(
                site_key="src_fast",
                video_id="fast-204",
                title="[4K] syn-204 都市夜景纪实特辑",
                url="https://src-fast.example.org/watch/204",
                cover_url="",
                direct_play_url="https://hls.example.org/fast/204/index.m3u8",
            ),
            VhubVideoItem(
                site_key="src_fast",
                video_id="fast-ssrf",
                title="SYN-204 内网恶意地址",
                url="http://127.0.0.1:8080/internal",
                cover_url="",
                code="SYN-204",
                direct_play_url="http://169.254.169.254/latest/meta-data",
            ),
        ),
    )
    ad_title = _AltMockAdapter(
        "src_title",
        "标题镜像源",
        (
            VhubVideoItem(
                site_key="src_title",
                video_id="ttl-204",
                title="【高清】山谷晨雾纪实特辑 (双语字幕)",
                url="https://src-title.example.org/watch/fog",
                cover_url="",
                direct_play_url="https://hls.example.org/title/fog/index.m3u8",
            ),
        ),
    )
    ad_slow = _AltMockAdapter(
        "src_slow",
        "备用慢源",
        (
            VhubVideoItem(
                site_key="src_slow",
                video_id="slow-204",
                title="SYN-204 都市夜景纪实特辑",
                url="https://src-slow.example.org/watch/204",
                cover_url="",
                code="SYN-204",
                direct_play_url="https://hls.example.org/slow/204/index.m3u8",
            ),
        ),
    )
    ad_error = _AltMockAdapter("src_error", "异常源", (), fail=True)

    adapters = {a.key: a for a in (ad_stalled, ad_cooldown, ad_fast, ad_title, ad_slow, ad_error)}
    tracker = vhub_registry.health_tracker()
    tracker.reset()
    # Put src_cooldown in cooldown (2 consecutive failures)
    tracker.record_failure("src_cooldown", ad_cooldown.active_base, "timeout")
    tracker.record_failure("src_cooldown", ad_cooldown.active_base, "timeout")
    assert tracker.is_in_cooldown("src_cooldown", ad_cooldown.active_base) is True
    # Fast source has lower latency than slow source
    tracker.record_success("src_fast", ad_fast.active_base, 110)
    tracker.record_success("src_slow", ad_slow.active_base, 720)
    tracker.record_success("src_title", ad_title.active_base, 240)

    entries = [
        VhubSourceEntry(a.key, a.title, "builtin_maccms", True, a.active_base, False, "直连源", tracker.latency_ms(a.key))
        for a in (ad_stalled, ad_cooldown, ad_fast, ad_title, ad_slow, ad_error)
    ]

    monkeypatch.setattr(vhub_registry, "get_adapter", lambda k: adapters.get(k))

    # 1. Code match: excludes src_stalled & src_cooldown, ignores failing src_error & SSRF item, ranks src_fast first
    code_alts = find_alternate_vhub_sources(stalled_item, sources=entries, timeout_s=3.0)
    assert [a.site_key for a in code_alts] == ["src_fast", "src_slow"]
    assert code_alts[0].match_kind == "code"
    assert code_alts[0].item.video_id == "fast-204"
    assert code_alts[0].healthy is True
    assert ad_stalled.queries == []
    assert ad_cooldown.queries == []

    # 2. Title match (when no code is present)
    title_only_item = VhubVideoItem(
        site_key="src_stalled",
        video_id="st-fog",
        title="山谷晨雾纪实特辑 [1080P]",
        url="https://src-stalled.example.org/watch/fog",
        cover_url="",
    )
    title_alts = find_alternate_vhub_sources(title_only_item, sources=entries, timeout_s=3.0)
    assert len(title_alts) == 1
    assert title_alts[0].site_key == "src_title"
    assert title_alts[0].match_kind == "title"
    assert title_alts[0].score >= 0.9


def test_vhub_section_quick_line_switcher_end_to_end_on_stalled_stream(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stalled_item = VhubVideoItem(
        site_key="src_a",
        video_id="a-301",
        title="SYN-301 海岸日落航拍纪实",
        url="https://src-a.example.org/v/301",
        cover_url="",
        duration="24:10",
        badge="1080P",
        code="SYN-301",
    )
    healthy_item = VhubVideoItem(
        site_key="src_b",
        video_id="b-301",
        title="【高清】SYN-301 海岸日落航拍纪实",
        url="https://src-b.example.org/v/301",
        cover_url="",
        duration="24:10",
        badge="1080P",
        code="SYN-301",
        direct_play_url="https://hls.example.org/b/301/index.m3u8",
    )
    ad_a = _AltMockAdapter("src_a", "主源甲", (stalled_item,))
    ad_b = _AltMockAdapter("src_b", "健康备用源乙", (healthy_item,))
    adapters = {"src_a": ad_a, "src_b": ad_b}
    entries = [
        VhubSourceEntry("src_a", "主源甲", "builtin_maccms", True, ad_a.active_base, False, "直连源", 180),
        VhubSourceEntry("src_b", "健康备用源乙", "builtin_maccms", True, ad_b.active_base, False, "直连源", 95),
    ]

    monkeypatch.setattr(vhub_registry, "active_sources", lambda *, lite_mode=False: list(entries))
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda k: adapters.get(k))

    cat_loader = _StubCatalogLoader()
    stream_resolver = _StubStreamResolver()
    player_bridge = _StubPlayerBridge()

    section = VhubSection(
        catalog_loader=cat_loader,
        stream_resolver=stream_resolver,
        player_bridge=player_bridge,
    )
    monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)
    section.resize(1120, 720)
    section.show()
    qapp.processEvents()

    try:
        section._select_source("src_a", force_reload=True)
        cat_loader.loaded.emit(
            cat_loader.calls[-1]["req_id"],
            VhubCatalogPage(site_key="src_a", items=(stalled_item,), page=1),
        )
        qapp.processEvents()

        # Click card on src_a -> stream fails/stalls -> alt_source_btn appears
        section._on_card_clicked(section.card_model.index(0, 0))
        qapp.processEvents()
        stream_resolver.failed.emit(stream_resolver.calls[-1]["req_id"], "连接超时")
        qapp.processEvents()

        assert section.alt_source_btn.isHidden() is False

        # Click 快速换源 -> discovers healthy alternate mirror on src_b and populates VhubAltSourceStrip
        QTest.mouseClick(section.alt_source_btn, Qt.LeftButton)
        assert _wait_until(qapp, lambda: section.alt_source_strip.isVisible() and len(section.alt_source_strip.pill_buttons()) == 1)

        pill = section.alt_source_strip.pill_buttons()[0]
        assert "健康备用源乙" in pill.text()

        # Clicking the alternate pill immediately switches and resolves via src_b's adapter!
        QTest.mouseClick(pill, Qt.LeftButton)
        qapp.processEvents()
        assert stream_resolver.calls[-1]["adapter_key"] == "src_b"
        assert stream_resolver.calls[-1]["item"].site_key == "src_b"

        alt_stream = VhubStreamResult(
            url=healthy_item.direct_play_url,
            is_hls=True,
            candidates=(VhubStreamCandidate(url=healthy_item.direct_play_url, label="1080P", quality="1080P", is_hls=True),),
            title=healthy_item.title,
            code=healthy_item.code,
        )
        stream_resolver.resolved.emit(stream_resolver.calls[-1]["req_id"], alt_stream)
        qapp.processEvents()
        assert len(player_bridge.played) == 1
        assert player_bridge.played[0][0].site_key == "src_b"

        # Escape dismisses alternate strip cleanly
        assert section.handle_escape() is True
        assert section.alt_source_strip.isVisible() is False
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 3. Disguised TS tolerance, adaptive Referer/Origin, SSRF, zero disk leakage


class _MockBytesResp:
    def __init__(self, body: bytes, status_code: int = 200, url: str = "") -> None:
        self._body = body
        self.status_code = status_code
        self.url = url

    def iter_content(self, chunk_size: int = 16384):
        del chunk_size
        yield self._body

    def close(self) -> None:
        return None


class _MockAdaptiveSession:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, *, headers=None, timeout=None, stream=True, allow_redirects=True):
        del timeout, stream, allow_redirects
        hdrs = dict(headers or {})
        self.calls.append((url, hdrs))
        return self._handler(url, hdrs)


def test_disguised_image_header_ts_tolerance_all_image_wrappers() -> None:
    ts_body = _make_ts_payload(4)
    assert strip_disguised_image_ts_header(ts_body) == ts_body
    assert is_disguised_ts_segment(ts_body) is False
    assert find_ts_sync_offset(ts_body) == 0

    wrappers = (
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 44,
        b"GIF89a\x01\x00\x01\x00\x80\x00\x00" + b"\x00" * 19,
        b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 28,
        b"BM" + b"\x00" * 52,
        b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 24,
    )
    for prefix in wrappers:
        disguised = prefix + ts_body
        assert is_disguised_ts_segment(disguised) is True
        assert find_ts_sync_offset(disguised) == len(prefix)
        cleaned, was_disguised = normalize_ts_segment_bytes(disguised)
        assert was_disguised is True
        assert cleaned == ts_body
        assert cleaned[0] == 0x47 and cleaned[188] == 0x47 and cleaned[376] == 0x47

    # Genuine PNG image without TS packets is untouched
    real_png = _make_cover_png("IMG", "REAL", (20, 30, 40), (40, 60, 80))
    assert is_disguised_ts_segment(real_png) is False
    out_png, was_dis = normalize_ts_segment_bytes(real_png)
    assert was_dis is False and out_png == real_png

    # Playlist detection for disguised image extensions vs standard .ts
    disguised_m3u8 = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\nseg001.png\n#EXTINF:4.0,\nseg002.jpg\n#EXT-X-ENDLIST\n"
    normal_m3u8 = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\nseg001.ts\n#EXT-X-ENDLIST\n"
    assert detect_disguised_ts_playlist(disguised_m3u8) is True
    assert detect_disguised_ts_playlist(normal_m3u8) is False


def test_adaptive_referer_origin_fallback_ssrf_enforcement_and_zero_disk_leakage(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    stream_url = "https://cdn-media.example.org/hls/abc/index.m3u8?token=MEM_ONLY_TOK_9911"
    referer_url = "https://portal-site.example.org/watch/abc"

    # 1. SSRF public-IP validation rejects private/loopback/metadata/forbidden targets immediately
    for bad_url in (
        "http://127.0.0.1:8080/live.m3u8",
        "http://localhost/live.m3u8",
        "http://10.0.0.1/live.m3u8",
        "http://192.168.1.5/live.m3u8",
        "http://169.254.169.254/latest/meta-data/",
        "https://instagram.com/reel/abc.m3u8",
        "https://51cg1.com/stream.m3u8",
    ):
        with pytest.raises(ValueError):
            build_adaptive_header_fallbacks(bad_url)
        with pytest.raises(ValueError):
            resolve_adaptive_stream_headers(bad_url)

    # 2. Cross-origin Cookie & Authorization stripped on cross-origin stream
    profiles = build_adaptive_header_fallbacks(
        stream_url,
        referer_url=referer_url,
        base_headers={"Cookie": "sid=SECRET_COOKIE", "Authorization": "Bearer SECRET_JWT"},
    )
    assert len(profiles) >= 4
    assert profiles[0]["Referer"] == referer_url
    assert profiles[0]["Origin"] == "https://portal-site.example.org"
    assert all("Cookie" not in p and "Authorization" not in p for p in profiles)
    assert "Referer" not in profiles[-1] and "Origin" not in profiles[-1]

    # 3. Adaptive fallback succeeds when CDN rejects page Referer & root Referer with 403, accepts self-origin
    disguised_playlist = b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nchunk_01.png\n"

    def _cdn_handler(url: str, hdrs: dict[str, str]) -> _MockBytesResp:
        ref = hdrs.get("Referer", "")
        if ref == "https://cdn-media.example.org/":
            return _MockBytesResp(disguised_playlist, 200, url)
        return _MockBytesResp(b"forbidden", 403, url)

    sess = _MockAdaptiveSession(_cdn_handler)
    winning_hdrs, info = resolve_adaptive_stream_headers(
        stream_url,
        referer_url=referer_url,
        session=sess,
    )
    assert len(sess.calls) == 3
    assert winning_hdrs["Referer"] == "https://cdn-media.example.org/"
    assert winning_hdrs["Origin"] == "https://cdn-media.example.org"
    assert info["disguised_ts"] is True
    assert info["fallback_index"] == 2
    assert info["in_memory_only"] is True

    # 4. Adaptive fallback also succeeds on UA-only (no Referer/Origin) for disguised PNG-wrapped TS segment
    ts_clean = _make_ts_payload(3)
    png_wrapped_ts = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32 + ts_clean

    def _seg_handler(url: str, hdrs: dict[str, str]) -> _MockBytesResp:
        if "Referer" in hdrs or "Origin" in hdrs:
            return _MockBytesResp(b"hotlink blocked", 403, url)
        return _MockBytesResp(png_wrapped_ts, 200, url)

    seg_sess = _MockAdaptiveSession(_seg_handler)
    norm_bytes, seg_hdrs, was_dis = probe_and_normalize_ts_segment(
        "https://cdn-media.example.org/hls/abc/chunk_01.png?token=MEM_ONLY_SEG_5522",
        referer_url=referer_url,
        session=seg_sess,
    )
    assert was_dis is True
    assert norm_bytes == ts_clean
    assert "Referer" not in seg_hdrs and "Origin" not in seg_hdrs

    # 5. Redirect-based SSRF is rejected
    redir_sess = _MockAdaptiveSession(
        lambda _u, _h: _MockBytesResp(b"#EXTM3U", 200, "http://169.254.169.254/latest/meta-data/")
    )
    with pytest.raises(ValueError):
        resolve_adaptive_stream_headers(stream_url, session=redir_sess)

    # 6. VhubStreamResolver rejects SSRF stream result from adapter & leaks ZERO resolved URLs to disk
    def _snapshot_tree(root: Path) -> dict[str, bytes]:
        snap: dict[str, bytes] = {}
        for p in root.rglob("*"):
            if p.is_file():
                snap[str(p)] = p.read_bytes()
        return snap

    before_files = _snapshot_tree(tmp_path)

    class _SsrfLeakAdapter(VhubSiteAdapter):
        key = "ssrf_test"
        title = "SSRF测试"
        mirrors = ("https://ssrf-test.example.org",)

        def resolve_stream_static(self, item, *, session=None, cookies=None, stop=None):
            del item, session, cookies, stop
            return VhubStreamResult(
                url="http://169.254.169.254/latest/meta-data/index.m3u8",
                is_hls=True,
            )

    class _CleanMemAdapter(VhubSiteAdapter):
        key = "mem_test"
        title = "内存流测试"
        mirrors = ("https://mem-test.example.org",)

        def resolve_stream_static(self, item, *, session=None, cookies=None, stop=None):
            del item, session, cookies, stop
            return VhubStreamResult(
                url="https://cdn-mem.example.org/live/stream.m3u8?token=MEM_ONLY_SECRET_7744",
                is_hls=True,
                candidates=(
                    VhubStreamCandidate(
                        url="https://cdn-mem.example.org/live/stream.m3u8?token=MEM_ONLY_SECRET_7744",
                        label="1080P",
                        quality="1080P",
                        is_hls=True,
                    ),
                ),
            )

    resolver = VhubStreamResolver()
    resolved_list: list[VhubStreamResult] = []
    failed_list: list[str] = []
    resolver.resolved.connect(lambda _rid, res: resolved_list.append(res))
    resolver.failed.connect(lambda _rid, msg: failed_list.append(msg))
    try:
        ssrf_item = VhubVideoItem("ssrf_test", "1", "SSRF", "https://ssrf-test.example.org/v/1", "")
        resolver.resolve_async(ssrf_item, adapter=_SsrfLeakAdapter())
        assert _wait_until(qapp, lambda: len(failed_list) == 1)
        assert resolved_list == []

        mem_item = VhubVideoItem("mem_test", "2", "MEM", "https://mem-test.example.org/v/2", "")
        resolver.resolve_async(mem_item, adapter=_CleanMemAdapter())
        assert _wait_until(qapp, lambda: len(resolved_list) == 1)
        assert resolver.in_memory_cache_size() == 1
        assert validate_stream_result_ssrf(resolved_list[0]).url == resolved_list[0].url
    finally:
        resolver.shutdown()
        assert resolver.in_memory_cache_size() == 0

    after_files = _snapshot_tree(tmp_path)
    assert after_files == before_files, "Resolved stream URLs must never touch disk"
    for content in after_files.values():
        assert b"MEM_ONLY_SECRET_7744" not in content
        assert b"MEM_ONLY_TOK_9911" not in content
        assert b"MEM_ONLY_SEG_5522" not in content


# --------------------------------------------------------------------------- 4. Strict single-active hover-preview cap & <100ms teardown


def test_single_active_hover_preview_cap_and_sub_100ms_deterministic_teardown(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert MAX_ACTIVE_HOVER_PREVIEWS == 1

    many_items = tuple(
        VhubVideoItem(
            site_key="src_prev",
            video_id=f"prv-{i:02d}",
            title=f"SYN-{400 + i} 悬停预览测试条目 {i}",
            url=f"https://prev.example.invalid/watch/{i}",
            cover_url="",
            duration="12:00",
            badge="HD",
            code=f"SYN-{400 + i}",
            preview_url=f"https://cdn-prev.example.invalid/clips/{i}.mp4",
        )
        for i in range(18)
    )
    ad = _AltMockAdapter("src_prev", "预览测试源", many_items)
    entry = VhubSourceEntry("src_prev", "预览测试源", "builtin_maccms", True, ad.active_base, False, "直连源", 120)
    monkeypatch.setattr(vhub_registry, "active_sources", lambda *, lite_mode=False: [entry])
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda k: ad if k == "src_prev" else None)

    tabs = QTabWidget()
    tabs.resize(960, 480)

    sec_a = VhubSection(
        catalog_loader=_StubCatalogLoader(),
        stream_resolver=_StubStreamResolver(),
        player_bridge=_StubPlayerBridge(),
    )
    sec_b = VhubSection(
        catalog_loader=_StubCatalogLoader(),
        stream_resolver=_StubStreamResolver(),
        player_bridge=_StubPlayerBridge(),
    )
    monkeypatch.setattr(sec_a.covers, "want", lambda *_a, **_kw: None)
    monkeypatch.setattr(sec_b.covers, "want", lambda *_a, **_kw: None)

    tabs.addTab(sec_a, "源页 A")
    tabs.addTab(QWidget(), "空白页")

    sec_b.resize(960, 480)
    tabs.show()
    sec_b.show()
    qapp.processEvents()

    try:
        for sec in (sec_a, sec_b):
            sec._select_source("src_prev", force_reload=False)
            sec.card_model.set_items(many_items)
            sec.body_stack.setCurrentWidget(sec.card_view)
            sec.preview_btn.setChecked(True)
            sec._hover_preview._timer.setInterval(25)
            sec._hover_preview.DELAY_MS = 25
            sec.card_view.doItemsLayout()
        _flush_qt(qapp)

        def _activate(sec: VhubSection, row: int) -> None:
            sec.card_view._set_hovered_row(row)
            assert _wait_until(qapp, lambda: sec.is_preview_active, timeout_s=2.0)
            assert sec.active_preview_row == row

        # 1. Global single-active cap across two live sections: activating sec_b tears down sec_a immediately!
        _activate(sec_a, 0)
        assert active_hover_preview_count() == 1
        assert sec_a._hover_preview.active_decoder_count == 1
        assert sec_b._hover_preview.active_decoder_count == 0

        _activate(sec_b, 1)
        assert active_hover_preview_count() == 1
        assert sec_b.is_preview_active is True
        assert sec_b._hover_preview.active_decoder_count == 1
        assert sec_a.is_preview_active is False
        assert sec_a._hover_preview.active_decoder_count == 0

        # 2. Scroll-out deterministic teardown (<100ms)
        t0 = time.perf_counter()
        sb_b = sec_b.card_view.verticalScrollBar()
        assert sb_b.maximum() > 0
        sb_b.setValue(min(sb_b.maximum(), 140))
        qapp.processEvents()
        scroll_ms = (time.perf_counter() - t0) * 1000.0
        assert scroll_ms < 100.0, f"Scroll-out teardown took {scroll_ms:.2f}ms >= 100ms"
        assert sec_b.is_preview_active is False
        assert sec_b._hover_preview.active_decoder_count == 0
        assert sec_b._hover_preview.last_teardown_ms < 100.0
        assert active_hover_preview_count() == 0
        sb_b.setValue(0)
        sec_b.card_view._set_hovered_row(-1)
        qapp.processEvents()

        # 3. hideEvent deterministic teardown (<100ms)
        _activate(sec_b, 0)
        assert active_hover_preview_count() == 1
        t0 = time.perf_counter()
        sec_b.hide()
        qapp.processEvents()
        hide_ms = (time.perf_counter() - t0) * 1000.0
        assert hide_ms < 100.0, f"hideEvent teardown took {hide_ms:.2f}ms >= 100ms"
        assert sec_b.is_preview_active is False
        assert sec_b._hover_preview.active_decoder_count == 0
        assert sec_b._hover_preview.last_teardown_ms < 100.0
        assert active_hover_preview_count() == 0

        # 4. Tab switch deterministic teardown (<100ms)
        sec_a.card_view._set_hovered_row(-1)
        tabs.setCurrentIndex(0)
        qapp.processEvents()
        _activate(sec_a, 0)
        assert active_hover_preview_count() == 1
        t0 = time.perf_counter()
        tabs.setCurrentIndex(1)
        qapp.processEvents()
        tab_ms = (time.perf_counter() - t0) * 1000.0
        assert tab_ms < 100.0, f"Tab switch teardown took {tab_ms:.2f}ms >= 100ms"
        assert sec_a.is_preview_active is False
        assert sec_a._hover_preview.active_decoder_count == 0
        assert sec_a._hover_preview.last_teardown_ms < 100.0
        assert active_hover_preview_count() == 0
    finally:
        sec_a.shutdown()
        sec_b.shutdown()
        tabs.close()
        sec_b.close()
        tabs.deleteLater()
        sec_b.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 5. Contrast & 1260x830 screenshots


def test_vhub_obsidian_alabaster_contrast_and_1260x830_screenshots(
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
        f"https://cdn.example.invalid/c21/cover-{i}.png": _make_cover_png(
            f"SYN-{501 + i}",
            "1080P HLS · 多源直连示例",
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
    player_bridge = _StubPlayerBridge()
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
                video_id=f"c21-{i}",
                title=f"SYN-{501 + i} 合成测试影片示例条目 · 跨源健康镜像切换演示",
                url=f"https://vod.example.invalid/watch/{501 + i}",
                cover_url=f"https://cdn.example.invalid/c21/cover-{i}.png",
                duration=f"01:{12 + i * 5:02d}:30",
                badge="1080P" if i % 2 == 0 else "4K",
                code=f"SYN-{501 + i}",
                direct_play_url=f"https://hls.example.invalid/c21/{501 + i}/index.m3u8",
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

        # Show cross-source quick line switcher strip and latency pills for visual & contrast audit
        section.source_bar.set_latency("maccms_shayu", True, 185)
        section.source_bar.set_latency("maccms_fanhao", True, 210)
        section.source_bar.set_latency("maccms_91md", True, 340)
        section.alt_source_btn.show()
        section.state.show()
        section.state.set("70 源池已就绪（60 活跃直连 · 单预览解码上限 · 跨源快速切换）", retry=False)

        sample_alts = [
            VhubAlternateSource("maccms_fanhao", "番号直连", demo_items[0], "code", 1.0, 118, True),
            VhubAlternateSource("maccms_91md", "高速镜像", demo_items[0], "code", 1.0, 184, True),
            VhubAlternateSource("maccms_dadi", "大地备用", demo_items[0], "title", 0.96, 260, True),
        ]
        section.apply_alternate_sources(demo_items[0], sample_alts)
        assert section.alt_source_strip.isVisible() is True

        screen_dir_raw = os.environ.get("COZONE_C21_SCREEN_DIR", "").strip()
        screen_dir = Path(screen_dir_raw) if screen_dir_raw else (tmp_path / "screens")
        screen_dir.mkdir(parents=True, exist_ok=True)

        for theme_name in ("obsidian", "alabaster"):
            studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
            section.apply_theme()
            qapp.processEvents()

            # Contrast >= 4.5:1 on VhubSection alt_source_btn & VhubAltSourceStrip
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
            assert _wcag_ratio(strip_lbl_fg, strip_bg) >= 4.5, f"{theme_name}: alt strip label contrast < 4.5"
            assert _wcag_ratio(pill_fg, pill_bg) >= 4.5, f"{theme_name}: alt strip pill contrast < 4.5"
            assert _wcag_ratio(close_fg, strip_bg) >= 4.5, f"{theme_name}: alt strip close contrast < 4.5"

            out_png = screen_dir / f"C21_vhub_{theme_name}.png"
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
