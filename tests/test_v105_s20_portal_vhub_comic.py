"""COZONE v1.0.5 S20 offline tests: VHub bridge/browser/widgets 4-theme & cancellation + Comic Reader bounded LRU cache.

Strictly 100% offline:
- Zero network requests, zero top-level QtWebEngine imports.
- Synthetic generic titles/URLs only (strictly passes copy guard and disclosure gates).
"""
from __future__ import annotations

import logging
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
    QObject,
    QRect,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionViewItem, QVBoxLayout, QWidget

from cozone.core.comic_models import PageRef
from cozone.core.vhub_models import (
    VhubStreamCandidate,
    VhubStreamResult,
    VhubSubtitleTrack,
    VhubVideoItem,
)
from cozone.core.vhub_registry import VhubSourceEntry
from cozone.gui.studio import comic_reader as cr_mod
from cozone.gui.studio import vhub_browser as vb_mod
from cozone.gui.studio import vhub_player_bridge as vpb_mod
from cozone.gui.studio import vhub_widgets as vw_mod
from cozone.gui.studio.comic_reader import ComicCanvas, ComicReader
from cozone.gui.studio.javdb_player_host import JavdbPlayerHost
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.vhub_browser import VhubGateDialog
from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge
from cozone.gui.studio.vhub_widgets import (
    VhubCardDelegate,
    VhubCardModel,
    VhubCardView,
    VhubGridSkeleton,
    VhubSourceBar,
    VhubSourceDrawer,
    _VhubHoverPreviewOverlay,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
WHITELIST_MODULES = (
    REPO_ROOT / "cozone/gui/studio/vhub_player_bridge.py",
    REPO_ROOT / "cozone/gui/studio/vhub_browser.py",
    REPO_ROOT / "cozone/gui/studio/vhub_widgets.py",
    REPO_ROOT / "cozone/gui/studio/comic_reader.py",
)
_HEX_COLOR_RE = re.compile(r"""["']#[0-9a-fA-F]{3,8}["']""")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _restore_theme(qapp: QApplication):
    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    try:
        yield
    finally:
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=prev_reduced)
        qapp.processEvents()


def _flush_qt(qapp: QApplication) -> None:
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
    """Extract hex color value for ``prop`` inside the first QSS block matching ``selector_substr``."""
    pat = re.compile(
        re.escape(selector_substr) + r"[^{]*\{([^}]*)\}",
        re.IGNORECASE | re.DOTALL,
    )
    m = pat.search(qss)
    assert m is not None, f"Selector {selector_substr!r} not found in QSS:\n{qss}"
    block = m.group(1)
    pm = re.search(rf"(?<![A-Za-z0-9_-]){re.escape(prop)}\s*:\s*(#[0-9a-fA-F]{{3,8}})", block)
    assert pm is not None, f"Property {prop!r} not found in block for {selector_substr!r}: {block!r}"
    return QColor(pm.group(1))


def _make_png(w: int, h: int, fill_hex: str, label: str = "", label_hex: str = "#ffffff") -> bytes:
    img = QImage(w, h, QImage.Format_ARGB32)
    img.fill(QColor(fill_hex))
    if label:
        p = QPainter(img)
        p.setPen(QColor(label_hex))
        f = QFont()
        f.setPointSize(16)
        f.setBold(True)
        p.setFont(f)
        p.drawText(img.rect(), Qt.AlignCenter, label)
        p.end()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


def _make_item(idx: int, *, site_key: str = "demo_site", preview_url: str = "") -> VhubVideoItem:
    return VhubVideoItem(
        site_key=site_key,
        video_id=f"vid-{idx}",
        title=f"DEMO-{idx:03d} 示例视频条目标题 {idx}",
        url=f"https://demo-source.example.invalid/watch/{idx}",
        cover_url=f"https://cdn.example.invalid/covers/{idx}.jpg",
        duration="12:34",
        badge="中文字幕" if idx % 2 == 0 else "4K",
        code=f"DEMO-{idx:03d}",
        preview_url=preview_url,
    )


def _make_stream(url: str, *, subtitles: tuple[VhubSubtitleTrack, ...] = ()) -> VhubStreamResult:
    return VhubStreamResult(
        url=url,
        headers={"Referer": "https://demo-source.example.invalid/"},
        is_hls=True,
        subtitles=subtitles,
        candidates=(
            VhubStreamCandidate(url=url, label="主线路", quality="1080P", is_hls=True),
        ),
    )


# --------------------------------------------------------------------------- 1. Static hygiene & theme binding


def test_zero_hardcoded_hex_colors_and_zero_webengine_imports() -> None:
    for path in WHITELIST_MODULES:
        src = path.read_text(encoding="utf-8")
        hits = _HEX_COLOR_RE.findall(src)
        assert hits == [], f"Hardcoded hex colors remain in {path.name}: {hits}"
        assert "_bind_theme_changed" in src, f"{path.name} must bind theme via _bind_theme_changed"
        assert "def apply_theme(" in src, f"{path.name} must expose apply_theme()"

    assert "PySide6.QtWebEngineWidgets" not in sys.modules
    assert "PySide6.QtWebEngineCore" not in sys.modules


# --------------------------------------------------------------------------- 2. VhubPlayerBridge


def test_vhub_player_bridge_4_theme_binding_and_shutdown_unbind(qapp: QApplication, monkeypatch) -> None:
    monkeypatch.setattr(JavdbPlayerHost, "play_candidate", lambda *a, **kw: True)
    monkeypatch.setattr(JavdbPlayerHost, "stop_playback", lambda *a, **kw: None)

    bridge = VhubPlayerBridge(None)
    applied: list[str] = []
    orig_apply = bridge.apply_theme

    def _spy_apply() -> None:
        orig_apply()
        applied.append(studio_theme.name)

    monkeypatch.setattr(bridge, "apply_theme", _spy_apply)
    try:
        assert callable(getattr(bridge, "_unbind_theme", None))
        assert bridge.play_stream(_make_item(1), _make_stream("https://cdn.example.invalid/s1.m3u8")) is True

        for name in STUDIO_THEMES:
            studio_theme.apply(name, app=qapp)
            qapp.processEvents()
        assert set(applied) >= set(STUDIO_THEMES)
        assert bridge.applied_theme_name == STUDIO_THEMES[-1]
    finally:
        bridge.shutdown()
        bridge.shutdown()
        _flush_qt(qapp)

    count_after_shut = len(applied)
    studio_theme.apply("obsidian", app=qapp)
    studio_theme.apply("alabaster", app=qapp)
    qapp.processEvents()
    assert len(applied) == count_after_shut
    assert [t for t in bridge.findChildren(QTimer) if t.isActive()] == []


def test_vhub_player_bridge_rapid_card_switch_cancels_stale_resolvers_and_blocks_hijack(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    played_urls: list[str] = []

    def _fake_play(self, item, candidate=None, episode=None, *, route=None, headers=None, is_preview=False, resume_ms=0):
        played_urls.append(str(getattr(candidate, "url", "")))
        return True

    monkeypatch.setattr(JavdbPlayerHost, "play_candidate", _fake_play)
    monkeypatch.setattr(JavdbPlayerHost, "stop_playback", lambda *a, **kw: None)

    bridge = VhubPlayerBridge(None)
    item_a = _make_item(10)
    item_b = _make_item(20)
    secret_a = "SECRET_TOKEN_ALPHA_9988"
    secret_b = "SECRET_TOKEN_BETA_7766"
    url_a = f"https://cdn.example.invalid/live/a.m3u8?token={secret_a}&sig=SIG_A_111"
    url_b = f"https://cdn.example.invalid/live/b.m3u8?token={secret_b}&sig=SIG_B_222"

    gate_a = threading.Event()
    started_a = threading.Event()
    stop_seen_a: list[bool] = []

    def _resolve_a(stop) -> VhubStreamResult:
        started_a.set()
        gate_a.wait(3.0)
        stop_seen_a.append(bool(stop()))
        return _make_stream(url_a)

    def _resolve_b(stop) -> VhubStreamResult:
        return _make_stream(url_b)

    try:
        with caplog.at_level(logging.DEBUG, logger=vpb_mod.__name__):
            gen_a = bridge.resolve_and_play_async(item_a, _resolve_a, queue=[item_a, item_b], timeout_ms=5000)
            assert started_a.wait(2.0)

            # Rapid card switch to item_b BEFORE item_a finishes
            gen_b = bridge.resolve_and_play_async(item_b, _resolve_b, queue=[item_a, item_b], timeout_ms=5000)
            assert gen_b > gen_a

            assert _wait_until(qapp, lambda: bridge.current_item is item_b)
            assert played_urls == [url_b]

            # Release late item_a worker and also simulate explicit late delivery
            gate_a.set()
            assert _wait_until(qapp, lambda: len(stop_seen_a) == 1)
            assert stop_seen_a == [True], "Card A resolver stop() flag must be signalled on switch"

            assert bridge.play_if_current(gen_a, item_a, _make_stream(url_a)) is False
            assert bridge.play_stream(item_a, _make_stream(url_a), expected_gen=gen_a) is False
            qapp.processEvents()

            # Active video remains item_b, never hijacked by late item_a
            assert bridge.current_item is item_b
            assert played_urls == [url_b]

        # Logs MUST redact sensitive URL tokens
        joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
        assert secret_a not in joined_logs
        assert secret_b not in joined_logs
        assert "SIG_A_111" not in joined_logs
        assert "SIG_B_222" not in joined_logs
    finally:
        gate_a.set()
        bridge.shutdown()
        _flush_qt(qapp)


def test_vhub_player_bridge_gate_close_cancels_pending_resolver_and_timers(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vb_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(JavdbPlayerHost, "play_candidate", lambda *a, **kw: True)
    monkeypatch.setattr(JavdbPlayerHost, "stop_playback", lambda *a, **kw: None)

    bridge = VhubPlayerBridge(None)
    dlg = VhubGateDialog(url="https://demo-source.example.invalid/gate", kind="cloudflare", site_title="Demo")
    gate = threading.Event()
    started = threading.Event()
    stop_observed: list[bool] = []
    custom_canceled: list[bool] = []

    def _slow_resolve(stop) -> VhubStreamResult:
        started.set()
        gate.wait(3.0)
        stop_observed.append(bool(stop()))
        return _make_stream("https://cdn.example.invalid/late.m3u8?token=SHOULD_NOT_PLAY")

    try:
        bridge.attach_gate_dialog(dlg)
        gen = bridge.resolve_and_play_async(_make_item(30), _slow_resolve, timeout_ms=5000)
        bridge.register_pending_cancellation(lambda: custom_canceled.append(True), gen=gen)
        assert started.wait(2.0)

        # Closing verification browser cancels pending stream resolver and timers immediately
        dlg.reject()
        qapp.processEvents()

        assert bridge.playback_generation > gen
        assert custom_canceled == [True]
        assert [t for t in bridge.findChildren(QTimer) if t.isActive()] == []
        assert dlg._poll_timer.isActive() is False

        gate.set()
        assert _wait_until(qapp, lambda: len(stop_observed) == 1)
        assert stop_observed == [True]
        qapp.processEvents()
        assert bridge.current_item is None
    finally:
        gate.set()
        dlg.shutdown()
        dlg.deleteLater()
        bridge.shutdown()
        _flush_qt(qapp)


def test_vhub_url_redaction_strips_credentials_tokens_and_cookies() -> None:
    raw_url = "https://alice:SuperSecret99@cdn.example.invalid/signed-path/master.m3u8?token=TOK_888&sig=SIG_777#frag_555"
    red = vb_mod.redact_sensitive_url(raw_url)
    assert "SuperSecret99" not in red
    assert "TOK_888" not in red
    assert "SIG_777" not in red
    assert "frag_555" not in red
    assert "signed-path" not in red
    assert "cdn.example.invalid" in red
    assert "[redacted]" in red

    text = f"fetch failed for {raw_url} Authorization: Bearer JWT_SECRET_123 Cookie: cf_clearance=CF_SECRET_456"
    red_txt = vb_mod.redact_log_text(text)
    for secret in ("SuperSecret99", "TOK_888", "SIG_777", "JWT_SECRET_123", "CF_SECRET_456"):
        assert secret not in red_txt


# --------------------------------------------------------------------------- 3. VhubGateDialog 4-theme & cancellation


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_vhub_gate_dialog_4_theme_wcag_contrast_and_stale_probe_rejection(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    theme_name: str,
) -> None:
    monkeypatch.setattr(vb_mod, "webengine_available", lambda: False)
    studio_theme.apply(theme_name, app=qapp)
    dlg = VhubGateDialog(url="https://demo-source.example.invalid/a", kind="cloudflare", site_title="Demo")
    verified: list[str] = []
    hook_called: list[bool] = []
    dlg.verified.connect(verified.append)
    try:
        assert callable(getattr(dlg, "_unbind_theme", None))
        qss = dlg.styleSheet()
        bg = _extract_qss_color(qss, "QDialog#vhubGateDialog", "background")
        hint_fg = _extract_qss_color(qss, "QLabel#vhubGateHint", "color")
        done_bg = _extract_qss_color(qss, "QPushButton#vhubGateDone", "background")
        done_fg = _extract_qss_color(qss, "QPushButton#vhubGateDone", "color")
        ghost_fg = _extract_qss_color(qss, "QPushButton#vhubGateReload", "color")

        assert _wcag_ratio(hint_fg, bg) >= 4.5, f"{theme_name}: gate hint contrast < 4.5"
        assert _wcag_ratio(done_fg, done_bg) >= 4.5, f"{theme_name}: gate primary button contrast < 4.5"
        assert _wcag_ratio(ghost_fg, bg) >= 4.5, f"{theme_name}: gate ghost button contrast < 4.5"

        gen1 = dlg.generation
        dlg.register_cancel_hook(lambda: hook_called.append(True))
        assert dlg.load("https://demo-source.example.invalid/b") is True
        assert dlg.generation > gen1

        clean = {
            "title": "Catalog Page",
            "text": "Sample content item " * 20,
            "url": "https://demo-source.example.invalid/a",
            "readyState": "complete",
            "hasTurnstile": False,
            "linkCount": 20,
        }
        # Stale probe from gen1 is dropped
        assert dlg._handle_probe_result(clean, gen=gen1) is False
        assert dlg._handle_probe_result(clean, gen=gen1) is False
        assert verified == []

        # Closing fires registered cancel hook and blocks late urlChanged updates
        dlg.reject()
        assert hook_called == [True]
        before_url = dlg.url
        dlg._on_url_changed(QUrl("https://demo-source.example.invalid/hijack"))
        assert dlg.url == before_url
    finally:
        dlg.shutdown()
        dlg.shutdown()
        dlg.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 4. VhubWidgets 4-theme contrast & lifecycle


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_vhub_widgets_4_theme_wcag_contrast_and_lifecycle(qapp: QApplication, theme_name: str) -> None:
    studio_theme.apply(theme_name, app=qapp, reduced_motion=True)

    # 1. VhubSourceBar pill & latency WCAG contrast
    bar = VhubSourceBar()
    entries = [
        VhubSourceEntry("src_a", "测试源甲", "builtin_maccms", True, "https://a.example.invalid", False, "", 120),
        VhubSourceEntry("src_b", "测试源乙", "builtin_maccms", True, "https://b.example.invalid", False, "", 980),
        VhubSourceEntry("src_c", "测试源丙", "builtin_maccms", True, "https://c.example.invalid", False, "", None),
    ]
    bar.set_sources(entries, current_key="src_a")
    bar.set_latency("src_c", False, None)
    bar.resize(760, 42)
    bar.show()
    qapp.processEvents()
    try:
        assert callable(getattr(bar, "_unbind_theme", None))
        input_bg = studio_theme.color("input")
        active_bg = studio_theme.color("card2" if studio_theme.is_dark else "card")
        for bg in (input_bg, active_bg):
            for ok, ms in ((True, 120), (True, 1200), (True, 3000), (False, None)):
                col = vw_mod._latency_color(ok, ms, bg=bg)
                assert _wcag_ratio(col, bg) >= 4.5, f"{theme_name}: latency ({ok},{ms}) contrast < 4.5"
        pill_checked_fg = vw_mod._pill_text_color(checked=True, hovered=False, bg=active_bg)
        pill_idle_fg = vw_mod._pill_text_color(checked=False, hovered=False, bg=input_bg)
        assert _wcag_ratio(pill_checked_fg, active_bg) >= 4.5
        assert _wcag_ratio(pill_idle_fg, input_bg) >= 4.5
    finally:
        bar.shutdown()
        bar.close()
        bar.deleteLater()
        _flush_qt(qapp)

    # 2. VhubSourceDrawer QSS role contrast & worker cancellation on shutdown
    probe_gate = threading.Event()
    probe_started = threading.Event()

    def _slow_probe(key: str) -> tuple[bool, int, str]:
        probe_started.set()
        probe_gate.wait(2.0)
        return (True, 88, "ok")

    drawer = VhubSourceDrawer(
        list_sources_fn=lambda: list(entries)
        + [VhubSourceEntry("arch_1", "归档源", "archived_legacy", False, "", False, "无公开入口")],
        set_enabled_fn=lambda _k, _e: None,
        add_custom_fn=lambda *_a, **_kw: None,
        remove_custom_fn=lambda _k: None,
        probe_fn=_slow_probe,
        webengine_ok=False,
    )
    lat_updates: list[Any] = []
    drawer.latency_updated.connect(lambda *a: lat_updates.append(a))
    try:
        assert callable(getattr(drawer, "_unbind_theme", None))
        qss = drawer.styleSheet()
        card_bg = studio_theme.color("card")
        for role in ("ok", "warn", "err", "muted", "subtle"):
            fg = _extract_qss_color(qss, f'QLabel[role="{role}"]', "color")
            assert _wcag_ratio(fg, card_bg) >= 4.5, f"{theme_name}: drawer role={role} contrast < 4.5"

        drawer.probe_one("src_a")
        assert probe_started.wait(2.0)
        drawer.shutdown()
        probe_gate.set()
        qapp.processEvents()
        time.sleep(0.05)
        qapp.processEvents()
        assert lat_updates == [], "Late latency probe must not emit after drawer shutdown"
    finally:
        probe_gate.set()
        drawer.shutdown()
        drawer.close()
        drawer.deleteLater()
        _flush_qt(qapp)

    # 3. VhubCardModel generation + VhubCardDelegate scrim contrast + VhubCardView/Skeleton theme binding
    model = VhubCardModel()
    items = [_make_item(1, preview_url="https://cdn.example.invalid/p1.mp4"), _make_item(2, preview_url="https://cdn.example.invalid/p2.mp4")]
    model.set_items(items)
    g0 = model.resolve_generation
    model.set_resolving_url(items[0].url)
    g1 = model.resolve_generation
    assert g1 > g0 and model.is_resolve_generation_current(g1) is True
    model.set_resolving_url(items[1].url)
    g2 = model.resolve_generation
    assert g2 > g1 and model.is_resolve_generation_current(g1) is False
    assert model.clear_resolving_if_generation(g1) is False
    assert model.resolving_url() == items[1].url
    assert model.clear_resolving_if_generation(g2) is True
    assert model.resolving_url() == ""

    delegate = VhubCardDelegate()
    for badge_text in ("中文字幕", "4K", "无码", "HD"):
        bg_c, _edge, fg_c = delegate._badge_palette(badge_text)
        opaque_bg = QColor(bg_c.red(), bg_c.green(), bg_c.blue())
        assert _wcag_ratio(fg_c, opaque_bg) >= 7.0, f"{theme_name}: badge {badge_text} scrim contrast < 7.0"

    view = VhubCardView(model, delegate)
    skel = VhubGridSkeleton(rows=2)
    overlay = _VhubHoverPreviewOverlay(
        view,
        view,
        is_enabled_fn=lambda: True,
        headers_fn=lambda _it: ({}, False),
    )
    try:
        assert callable(getattr(view, "_unbind_theme", None))
        assert callable(getattr(skel, "_unbind_theme", None))
        view.resize(900, 500)
        view.show()
        qapp.processEvents()
        overlay.on_hover_changed(0)
        pending_gen = overlay._pending_gen
        assert overlay.is_pending is True
        overlay.on_hover_changed(-1)
        assert overlay.is_pending is False
        assert overlay._preview_gen > pending_gen
        # Stale timer invocation is inert
        overlay._on_delay_elapsed(gen=pending_gen)
        assert overlay.is_preview_active is False
    finally:
        overlay.shutdown()
        view.shutdown()
        skel.shutdown()
        view.close()
        skel.close()
        view.deleteLater()
        skel.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 5. ComicCanvas & ComicReader


def _comic_pages(chapter_id: str, count: int) -> list[PageRef]:
    return [PageRef(chapter_id, i, f"{chapter_id}:{i}") for i in range(count)]


def test_comic_canvas_bounded_lru_cache_webtoon_strip_evicts_far_pages_and_reloads_on_scroll_zoom(
    qapp: QApplication,
) -> None:
    read_counts: dict[int, int] = {}
    png_cache: dict[int, bytes] = {}

    def _read(page: PageRef, _stop) -> bytes:
        read_counts[page.index] = read_counts.get(page.index, 0) + 1
        data = png_cache.get(page.index)
        if data is None:
            data = _make_png(320, 480, "#273043", f"P{page.index + 1}")
            png_cache[page.index] = data
        return data

    reader = ComicReader()
    reader.resize(840, 680)
    reader.show()
    qapp.processEvents()
    try:
        canvas = reader.canvas
        canvas.set_texture_cache_limits(max_pages=10, max_bytes=32 << 20)
        reader.open("长条漫测试", _comic_pages("strip-ch", 40), _read, mode="strip")

        # Load initial viewport + prefetch window around page 0
        assert _wait_until(qapp, lambda: canvas.cached_pixmap(0) is not None and canvas.cached_pixmap(1) is not None)
        assert canvas.texture_cache_count() <= 10
        assert len(canvas._queue._images) <= 10

        # Scroll down in steps across the 40-page Webtoon strip
        for target in (12, 24, 34):
            canvas.goto(target)
            assert _wait_until(qapp, lambda t=target: canvas.cached_pixmap(t) is not None)
            assert canvas.texture_cache_count() <= 10, f"Texture cache exceeded cap at page {target}"
            assert canvas.texture_cache_bytes() <= (32 << 20)
            assert len(canvas._queue._images) <= 10, f"Queue image cache exceeded cap at page {target}"

        # Far-off page 0 MUST be evicted when viewing page 34
        assert canvas.cached_pixmap(0) is None
        assert canvas._queue.image(0) is None
        assert canvas.cached_pixmap(34) is not None

        # Scrolling back to page 0 reloads smoothly into cache
        canvas.goto(0)
        assert _wait_until(qapp, lambda: canvas.cached_pixmap(0) is not None)
        assert canvas.cached_pixmap(34) is None
        assert canvas.texture_cache_count() <= 10

        # Zooming clears stale-size textures and re-decodes cleanly at new size
        old_decode_size = canvas._decode_size
        canvas.zoom = 1.6
        canvas._redecode()
        assert canvas._decode_size != old_decode_size
        assert _wait_until(qapp, lambda: canvas.cached_pixmap(0) is not None)
        assert canvas.texture_cache_count() <= 10
        # Painting viewport succeeds cleanly
        pix = canvas.viewport().grab()
        assert not pix.isNull()
    finally:
        reader.shutdown()
        reader.close()
        reader.deleteLater()
        _flush_qt(qapp)


def test_comic_canvas_bounded_lru_cache_dual_page_mode(qapp: QApplication) -> None:
    png_bytes = _make_png(280, 400, "#334155", "DP")

    reader = ComicReader()
    reader.resize(960, 680)
    reader.show()
    qapp.processEvents()
    try:
        canvas = reader.canvas
        canvas.set_texture_cache_limits(max_pages=8, max_bytes=32 << 20)
        reader.open("双页模式测试", _comic_pages("double-ch", 30), lambda _p, _s: png_bytes, mode="double", rtl=True)

        assert _wait_until(qapp, lambda: canvas.cached_pixmap(0) is not None)
        for target in (5, 11, 17, 23):
            canvas.goto(target)
            spread = canvas._spread(canvas.current)
            assert _wait_until(qapp, lambda sp=spread: all(canvas.cached_pixmap(i) is not None for i in sp))
            assert canvas.texture_cache_count() <= 8
            assert len(canvas._queue._images) <= 8

        # Far-off cover page 0 evicted while spread [23, 24] is retained
        assert canvas.cached_pixmap(0) is None
        assert canvas.cached_pixmap(23) is not None
        assert canvas.cached_pixmap(24) is not None

        # Jumping back to spread [1, 2] reloads smoothly
        canvas.goto(1)
        assert _wait_until(qapp, lambda: canvas.cached_pixmap(1) is not None and canvas.cached_pixmap(2) is not None)
        assert canvas.cached_pixmap(23) is None
    finally:
        reader.shutdown()
        reader.close()
        reader.deleteLater()
        _flush_qt(qapp)


def test_comic_reader_chapter_switch_generation_tokens_block_late_decodes(qapp: QApplication) -> None:
    red_png = _make_png(220, 320, "#dc2626")
    blue_png = _make_png(300, 400, "#2563eb")

    ch1_gate = threading.Event()
    ch1_started = threading.Event()

    def _read_ch1(page: PageRef, stop) -> bytes:
        ch1_started.set()
        ch1_gate.wait(3.0)
        return red_png

    def _read_ch2(page: PageRef, stop) -> bytes:
        return blue_png

    reader = ComicReader()
    reader.resize(800, 640)
    reader.show()
    qapp.processEvents()
    try:
        reader.open("第 1 话", _comic_pages("ch1", 4), _read_ch1, mode="single")
        gen1 = reader.chapter_generation
        canvas_gen1 = reader.canvas.chapter_generation
        old_queue = reader.canvas._queue
        assert ch1_started.wait(2.0)

        # Immediately switch to Chapter 2 before Chapter 1 finishes decoding
        reader.open("第 2 话", _comic_pages("ch2", 4), _read_ch2, mode="single")
        assert reader.chapter_generation > gen1
        assert reader.canvas.chapter_generation > canvas_gen1

        assert _wait_until(qapp, lambda: reader.canvas.cached_pixmap(0) is not None)

        # Release Chapter 1 worker AND inject synthetic stale callbacks
        ch1_gate.set()
        if old_queue is not None:
            reader.canvas._loaded(0, chapter_gen=canvas_gen1, source_queue=old_queue)
        reader.canvas._loaded(0, chapter_gen=canvas_gen1)
        qapp.processEvents()
        time.sleep(0.05)
        qapp.processEvents()

        # Cached texture for page 0 MUST be Chapter 2 BLUE (never Chapter 1 RED!)
        img0 = reader.canvas.cached_image(0)
        assert img0 is not None
        sample = img0.pixelColor(img0.width() // 2, img0.height() // 2)
        assert sample.blue() > 180 and sample.red() < 80, f"Stale chapter pixel leaked: {sample.name()}"
        assert reader.canvas._sizes.get(0) == (img0.width(), img0.height())
    finally:
        ch1_gate.set()
        reader.shutdown()
        reader.close()
        reader.deleteLater()
        _flush_qt(qapp)


def test_comic_reader_shutdown_tears_down_async_loaders_and_reopen_works(qapp: QApplication) -> None:
    gate = threading.Event()
    started = threading.Event()
    png_bytes = _make_png(200, 300, "#15803d")

    def _slow_read(_page: PageRef, _stop) -> bytes:
        started.set()
        gate.wait(2.0)
        return png_bytes

    reader = ComicReader()
    reader.resize(800, 640)
    reader.show()
    qapp.processEvents()
    try:
        reader.open("停机测试", _comic_pages("shut-ch", 6), _slow_read, mode="strip")
        assert started.wait(2.0)
        reader._save.start()
        reader.canvas._resized.start()
        reader.open_page_jump()

        reader.shutdown()
        qapp.processEvents()

        assert reader.canvas._queue is None
        assert reader.canvas.texture_cache_count() == 0
        assert reader._save.isActive() is False
        assert reader.canvas._resized.isActive() is False
        assert [t for t in reader.findChildren(QTimer) if t.isActive()] == []
        assert reader._jump_popup_visible() is False
        assert reader._unbind_theme is None

        # Releasing slow worker after shutdown must not repopulate cache
        gate.set()
        time.sleep(0.05)
        qapp.processEvents()
        assert reader.canvas.texture_cache_count() == 0

        # Reusable reader re-arms cleanly on subsequent open (B17 contract)
        reader.open("重开章节", _comic_pages("reopen-ch", 4), lambda _p, _s: png_bytes, mode="single")
        assert callable(getattr(reader, "_unbind_theme", None))
        assert _wait_until(qapp, lambda: reader.canvas.cached_pixmap(0) is not None)
    finally:
        gate.set()
        reader.shutdown()
        reader.close()
        reader.deleteLater()
        _flush_qt(qapp)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_comic_reader_4_theme_toolbar_wcag_contrast(qapp: QApplication, theme_name: str) -> None:
    studio_theme.apply(theme_name, app=qapp)
    reader = ComicReader()
    reader.resize(980, 680)
    reader.show()
    qapp.processEvents()
    try:
        assert callable(getattr(reader, "_unbind_theme", None))
        assert callable(getattr(reader.canvas, "_unbind_theme", None))

        reader.open("对比度测试 · 第 1 话", _comic_pages("contrast", 5), lambda _p, _s: _make_png(200, 300, "#475569"), mode="double")
        reader.open_page_jump()
        qapp.processEvents()

        bar_qss = reader.bar.styleSheet()
        scrub_qss = reader.scrubber_bar.styleSheet()
        popup_qss = reader._jump_popup.styleSheet()

        surface_bg = _extract_qss_color(bar_qss, "#comicReaderBar", "background")
        bar_btn_fg = _extract_qss_color(bar_qss, "#comicReaderBar QPushButton", "color")
        bar_checked_bg = _extract_qss_color(bar_qss, "#comicReaderBar QPushButton:checked", "background")
        bar_checked_fg = _extract_qss_color(bar_qss, "#comicReaderBar QPushButton:checked", "color")
        counter_fg = _extract_qss_color(bar_qss, "#comicReaderBar QPushButton#comicReaderCounter", "color")
        combo_bg = _extract_qss_color(bar_qss, "#comicReaderBar QComboBox", "background")
        combo_fg = _extract_qss_color(bar_qss, "#comicReaderBar QComboBox", "color")
        scrub_lbl_fg = _extract_qss_color(scrub_qss, "#comicScrubberBar QLabel", "color")
        popup_go_bg = _extract_qss_color(popup_qss, "#comicPageJumpPopup QPushButton#comicPageJumpGo", "background")
        popup_go_fg = _extract_qss_color(popup_qss, "#comicPageJumpPopup QPushButton#comicPageJumpGo", "color")

        assert _wcag_ratio(bar_btn_fg, surface_bg) >= 4.5, f"{theme_name}: toolbar button contrast < 4.5"
        assert _wcag_ratio(bar_checked_fg, bar_checked_bg) >= 4.5, f"{theme_name}: checked button contrast < 4.5"
        assert _wcag_ratio(counter_fg, surface_bg) >= 4.5, f"{theme_name}: counter contrast < 4.5"
        assert _wcag_ratio(combo_fg, combo_bg) >= 4.5, f"{theme_name}: combo contrast < 4.5"
        assert _wcag_ratio(scrub_lbl_fg, surface_bg) >= 4.5, f"{theme_name}: scrubber label contrast < 4.5"
        assert _wcag_ratio(popup_go_fg, popup_go_bg) >= 4.5, f"{theme_name}: jump popup go contrast < 4.5"

        ph_fg = cr_mod._placeholder_text_color()
        assert _wcag_ratio(ph_fg, studio_theme.color("card2")) >= 4.5, f"{theme_name}: canvas placeholder contrast < 4.5"
    finally:
        reader.shutdown()
        reader.close()
        reader.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 6. Desensitized visual artifacts


def test_capture_desensitized_dark_light_screenshots(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Render desensitized dark/light mock screenshots (writes to tmp_path by default, or verify-105 dir when S20_CAPTURE_SCREENS=1)."""
    out_dir_raw = os.environ.get("S20_SCREENS_DIR", "").strip()
    if os.environ.get("S20_CAPTURE_SCREENS") == "1":
        out_dir = Path(out_dir_raw or r"D:\cozone-build\verify-105\screens")
    elif out_dir_raw:
        out_dir = Path(out_dir_raw)
    else:
        out_dir = tmp_path / "screens"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(vb_mod, "webengine_available", lambda: False)

    for tag, theme_name in (("dark_obsidian", "obsidian"), ("light_alabaster", "alabaster"), ("light_paper", "paper")):
        studio_theme.apply(theme_name, app=qapp, reduced_motion=True)

        # 1. Desensitized VHub widget showcase (source bar + 16:9 card grid)
        host = QWidget()
        host.setStyleSheet(f"background: {studio_theme.token('bg')};")
        lay = QVBoxLayout(host)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        bar = VhubSourceBar(host)
        bar.set_sources(
            [
                VhubSourceEntry("demo_a", "演示源甲", "builtin_maccms", True, "https://a.example.invalid", False, "", 96),
                VhubSourceEntry("demo_b", "演示源乙", "builtin_maccms", True, "https://b.example.invalid", False, "", 540),
                VhubSourceEntry("demo_c", "演示源丙", "builtin_web", True, "https://c.example.invalid", False, "", None),
            ],
            current_key="demo_a",
        )
        bar.set_latency("demo_c", False, None)
        lay.addWidget(bar)

        model = VhubCardModel(host)
        items = [_make_item(i) for i in range(1, 7)]
        model.set_items(items)
        for i, it in enumerate(items):
            img = QImage(480, 270, QImage.Format_ARGB32)
            img.fill(QColor("#2c2420" if i % 2 == 0 else "#252936"))
            p = QPainter(img)
            p.setPen(QColor("#e5e7eb"))
            p.drawRect(14, 14, 452, 242)
            p.drawText(img.rect(), Qt.AlignCenter, f"MOCK CARD #{i + 1}")
            p.end()
            model.set_cover_image(it.cover_url, img, animate=False)
        model.set_resolving_url(items[2].url)
        delegate = VhubCardDelegate(host)
        view = VhubCardView(model, delegate, host)
        lay.addWidget(view, 1)

        host.resize(1040, 660)
        host.show()
        qapp.processEvents()
        try:
            pix = host.grab()
            assert not pix.isNull()
            assert pix.save(str(out_dir / f"S20_vhub_widgets_{tag}.png"), "PNG")
        finally:
            bar.shutdown()
            view.shutdown()
            host.close()
            host.deleteLater()
            _flush_qt(qapp)

        # 2. Desensitized Comic Reader showcase (toolbar + dual/strip canvas + scrubber)
        reader = ComicReader()
        reader.resize(1040, 680)
        reader.show()
        page_png = _make_png(
            420,
            600,
            "#334155" if studio_theme.is_dark else "#e2e8f0",
            "MOCK PAGE",
            label_hex="#f8fafc" if studio_theme.is_dark else "#1e293b",
        )
        reader.open(
            "第 12 话 · 示例漫画标题",
            _comic_pages("mock", 12),
            lambda _p, _s: page_png,
            start=1,
            mode="double",
            has_prev=True,
            has_next=True,
            credit="演示数据源",
        )
        assert _wait_until(qapp, lambda: reader.canvas.cached_pixmap(1) is not None and reader.canvas.cached_pixmap(2) is not None)
        qapp.processEvents()
        try:
            pix = reader.grab()
            assert not pix.isNull()
            assert pix.save(str(out_dir / f"S20_comic_reader_{tag}.png"), "PNG")
        finally:
            reader.shutdown()
            reader.close()
            reader.deleteLater()
            _flush_qt(qapp)
