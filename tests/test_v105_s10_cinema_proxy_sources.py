"""COZONE Studio v1.0.5 S10 tests: Cinema proxy drain, poster wall light contrast & sources real-probe separation."""
from __future__ import annotations

import base64
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import struct
import threading
import time
import urllib.request

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from cozone.core.cinema_models import CinemaItem, CinemaSource, PlayEpisode, PlayRoute
from cozone.core.cinema_proxy import LocalCinemaProxy
from cozone.core import cinema_sources
from cozone.core.cinema_sources import (
    CINEMA_PACK_SCHEMA,
    CinemaSourceStore,
    default_cinema_sources,
)
from cozone.gui.studio import cinema_poster_wall, cinema_sources_dialog
from cozone.gui.studio.cinema_poster_wall import (
    _CARD_H,
    _CARD_W,
    _AutoHeightPosterListView,
    _CinemaGridModel,
    _CinemaHeroBanner,
    _CinemaPosterDelegate,
    _PosterCache,
)
from cozone.gui.studio.cinema_sources_dialog import CinemaSourcesPanel
from cozone.gui.studio.theme import TOKENS, studio_theme


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _wait_until(qapp: QApplication, predicate, *, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.015)
    qapp.processEvents()
    return bool(predicate())


def _srgb_to_lin(channel: int) -> float:
    c = channel / 255.0
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def _rel_lum(col: QColor) -> float:
    return (
        0.2126 * _srgb_to_lin(col.red())
        + 0.7152 * _srgb_to_lin(col.green())
        + 0.0722 * _srgb_to_lin(col.blue())
    )


def _composite_over(fg: QColor, bg: QColor) -> QColor:
    a = fg.alpha() / 255.0
    r = int(round(fg.red() * a + bg.red() * (1.0 - a)))
    g = int(round(fg.green() * a + bg.green() * (1.0 - a)))
    b = int(round(fg.blue() * a + bg.blue() * (1.0 - a)))
    return QColor(r, g, b, 255)


def _wcag_ratio(fg: QColor, bg: QColor) -> float:
    eff_bg = bg if bg.alpha() == 255 else _composite_over(bg, QColor("#ffffff"))
    eff_fg = fg if fg.alpha() == 255 else _composite_over(fg, eff_bg)
    l1, l2 = _rel_lum(eff_fg), _rel_lum(eff_bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _make_encoded_image(fmt: str, w: int = 32, h: int = 48, color: str = "#3b82f6") -> bytes:
    img = QImage(w, h, QImage.Format_RGB32)
    img.fill(QColor(color))
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    ok = img.save(buf, fmt)
    buf.close()
    assert ok, f"Failed to encode test image as {fmt}"
    return bytes(ba)


def _make_minimal_webp() -> bytes:
    # Minimal valid RIFF/WEBP VP8L lossless 1x1 image payload (consistent RIFF chunk size)
    vp8l_body = b"\x2f\x00\x00\x00\x00\x00\x00\x00"
    chunk = b"VP8L" + struct.pack("<I", len(vp8l_body)) + vp8l_body
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _make_minimal_gif() -> bytes:
    return (
        b"GIF89a"
        b"\x01\x00\x01\x00\x80\x00\x00"
        b"\x00\x00\x00\xff\xff\xff"
        b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00"
        b"\x02\x02\x44\x01\x00\x3b"
    )


# ==============================================================================
# 1. Atomic Validated Source-Pack Export & 4-State Real-Probe Separation
# ==============================================================================


def test_export_pack_atomic_validates_and_preserves_original_on_enospc(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CinemaSourceStore(tmp_path)
    sources = list(default_cinema_sources()[:4])
    dest = tmp_path / "exported_pack.json"

    # 1) Normal atomic export writes valid JSON and leaves 0 temp files
    out_path = store.export_pack_to_file(dest, sources)
    assert out_path == dest
    loaded = json.loads(dest.read_text(encoding="utf-8"))
    assert loaded["schema"] == CINEMA_PACK_SCHEMA
    assert len(loaded["sources"]) == len(sources)
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []

    # 2) On ENOSPC during write/fsync, original destination content is preserved untouched & 0 temp files remain
    sentinel = '{"schema":"cozone.cinema-source-pack.v1","sources":[{"id":"keep_me"}]}'
    dest.write_text(sentinel, encoding="utf-8")

    def _enospc_fsync(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", _enospc_fsync)
    with pytest.raises(OSError) as exc_info:
        store.export_pack_to_file(dest, sources)
    assert exc_info.value.errno == errno.ENOSPC
    assert dest.read_text(encoding="utf-8") == sentinel
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []
    monkeypatch.undo()

    # 3) On os.replace OSError, original destination is preserved & temp file cleaned up
    def _fail_replace(_src, _dst) -> None:
        raise OSError(errno.EACCES, "Access denied")

    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(OSError):
        store.export_pack_to_file(dest, sources)
    assert dest.read_text(encoding="utf-8") == sentinel
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []
    monkeypatch.undo()

    # 4) Dialog _export_to_file delegates to atomic validated export and surfaces error toast without clobbering file
    monkeypatch.setattr(cinema_sources_dialog, "app_dir", lambda: tmp_path)
    panel = CinemaSourcesPanel(None)
    toasts: list[str] = []
    panel.toast_requested.connect(toasts.append)
    try:
        monkeypatch.setattr(
            cinema_sources_dialog.QFileDialog,
            "getSaveFileName",
            staticmethod(lambda *args, **kwargs: (str(dest), "JSON 文件 (*.json)")),
        )
        monkeypatch.setattr(os, "fsync", _enospc_fsync)
        panel._export_to_file()
        assert dest.read_text(encoding="utf-8") == sentinel
        assert toasts and "导出失败" in toasts[-1]
        assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []

        monkeypatch.setattr(os, "fsync", lambda _fd: None)
        panel._export_to_file()
        exported_doc = json.loads(dest.read_text(encoding="utf-8"))
        assert exported_doc["schema"] == CINEMA_PACK_SCHEMA
        assert len(exported_doc["sources"]) == len(panel.current_sources())
        assert toasts[-1] == "片源订阅包已导出"
    finally:
        panel.shutdown()
        panel.deleteLater()
        qapp.processEvents()


def test_four_latency_states_classification_formatting_and_diagnostics(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Core 4-state helpers in cinema_sources.py
    rec_untested = cinema_sources.classify_source_latency()
    rec_measured = cinema_sources.classify_source_latency(probe_result=(True, 142, "可用 · 20 条"))
    rec_cached = cinema_sources.classify_source_latency(cached_latency_ms=385)
    rec_unavail = cinema_sources.classify_source_latency(probe_result=(False, 8000, "超时"))

    assert rec_untested.state == cinema_sources.LATENCY_STATE_UNTESTED
    assert rec_measured.state == cinema_sources.LATENCY_STATE_MEASURED
    assert rec_cached.state == cinema_sources.LATENCY_STATE_CACHED
    assert rec_unavail.state == cinema_sources.LATENCY_STATE_UNAVAILABLE

    assert cinema_sources.format_source_latency(rec_untested) == "未实测"
    assert cinema_sources.format_source_latency(rec_measured) == "本机实测 142 ms"
    assert cinema_sources.format_source_latency(rec_cached) == "缓存 385 ms (待复测)"
    assert cinema_sources.format_source_latency(rec_unavail) == "不可用/超时"

    # Seed 4 sources + cached health for 1 source in isolated sandbox dir
    test_sources = [
        CinemaSource("s_measured", "实测源", "maccms_json", "https://s1.example.org/api", enabled=True),
        CinemaSource("s_cached", "缓存源", "maccms_json", "https://s2.example.org/api", enabled=True),
        CinemaSource("s_unavail", "超时源", "maccms_json", "https://s3.example.org/api", enabled=True),
        CinemaSource("s_untested", "未测源", "maccms_json", "https://s4.example.org/api", enabled=False),
    ]
    store = CinemaSourceStore(tmp_path)
    store.save(test_sources)
    (tmp_path / "cinema_health.json").write_text(
        json.dumps(
            {
                "s_cached": {"ewma_ms": 412.0, "ok_cnt": 3, "fail_cnt": 0, "updated_at": time.time()},
                "s_measured": {"ewma_ms": 950.0, "ok_cnt": 2, "fail_cnt": 0, "updated_at": time.time()},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(cinema_sources_dialog, "app_dir", lambda: tmp_path)
    panel = CinemaSourcesPanel(None)
    try:
        # Initially: s_cached & s_measured show cached state, s_unavail & s_untested show 未实测
        cells_init = {
            panel.table.item(r, 1).text(): panel.table.item(r, 4).text()
            for r in range(panel.table.rowCount())
        }
        assert cells_init["缓存源"] == "缓存 412 ms (待复测)"
        assert cells_init["实测源"] == "缓存 950 ms (待复测)"
        assert cells_init["超时源"] == "未实测"
        assert cells_init["未测源"] == "未实测"

        counts_init = panel.latency_summary()
        assert counts_init["total"] == 4
        assert counts_init["cached"] == 2
        assert counts_init["untested"] == 2
        assert counts_init["measured"] == 0
        assert counts_init["unavailable"] == 0

        # Real-probe s_measured (success) and s_unavail (timeout/fail)
        def _fake_probe(src: CinemaSource, **_kw):
            if src.id == "s_measured":
                return True, 118, "可用 · 实播通过"
            return False, 8000, "连接超时"

        monkeypatch.setattr(cinema_sources_dialog, "probe_cinema_source", _fake_probe)
        panel._probe_one("s_measured")
        panel._probe_one("s_unavail")
        assert _wait_until(
            qapp,
            lambda: "s_measured" in panel._probe_records and "s_unavail" in panel._probe_records,
        )

        cells_after = {
            panel.table.item(r, 1).text(): panel.table.item(r, 4).text()
            for r in range(panel.table.rowCount())
        }
        assert cells_after["实测源"] == "本机实测 118 ms"
        assert cells_after["缓存源"] == "缓存 412 ms (待复测)"
        assert cells_after["超时源"] == "不可用/超时"
        assert cells_after["未测源"] == "未实测"

        counts_after = panel.latency_summary()
        assert counts_after["measured"] == 1
        assert counts_after["cached"] == 1
        assert counts_after["unavailable"] == 1
        assert counts_after["untested"] == 1
        assert (
            counts_after["measured"]
            + counts_after["cached"]
            + counts_after["unavailable"]
            + counts_after["untested"]
            == counts_after["total"]
        )
        summary_text = panel.summary_lbl.text()
        assert "本机实测 1" in summary_text
        assert "缓存 1" in summary_text
        assert "不可用 1" in summary_text
        assert "未实测 1" in summary_text

        # Diagnostics body separates all 4 latency states explicitly (never printing bare "XXms")
        fake_diag = {
            "enabled_sources": 3,
            "total_sources": 4,
            "poster_files": 2,
            "poster_mb": 0.5,
            "resolve_kb": 1.2,
            "db_kb": 12.0,
            "top_nodes": [
                {"id": "s_measured", "name": "实测源", "latency_ms": 118},
                {"id": "s_cached", "name": "缓存源", "latency_ms": 412},
                {"id": "s_unavail", "name": "超时源", "latency_ms": 0},
                {"id": "s_untested", "name": "未测源", "latency_ms": 0},
            ],
        }
        diag_body = panel._format_diagnostics_body(fake_diag)
        assert "实测源：本机实测 118 ms" in diag_body
        assert "缓存源：缓存 412 ms (待复测)" in diag_body
        assert "超时源：不可用/超时" in diag_body
        assert "未测源：未实测" in diag_body
    finally:
        panel.shutdown()
        panel.deleteLater()
        qapp.processEvents()


def test_sources_panel_batch_probe_cancellable_and_ignores_stale_results(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    test_sources = [
        CinemaSource(f"vod_t{i}", f"测试节点{i}", "maccms_json", f"https://t{i}.example.org/api", enabled=True)
        for i in range(10)
    ]
    CinemaSourceStore(tmp_path).save(test_sources)
    monkeypatch.setattr(cinema_sources_dialog, "app_dir", lambda: tmp_path)

    started_ids: list[str] = []
    started_lock = threading.Lock()
    first_done = threading.Event()
    release_blocked = threading.Event()

    def _controlled_probe(src: CinemaSource, **_kw):
        with started_lock:
            started_ids.append(src.id)
        if src.id == "vod_t0":
            first_done.set()
            return True, 95, "可用"
        release_blocked.wait(timeout=4.0)
        return True, 250, "延迟完成"

    monkeypatch.setattr(cinema_sources_dialog, "probe_cinema_source", _controlled_probe)
    panel = CinemaSourcesPanel(None)
    toasts: list[str] = []
    panel.toast_requested.connect(toasts.append)
    try:
        assert hasattr(panel, "cancel_probe_btn")
        assert panel.cancel_probe_btn.isHidden() is True

        panel._probe_all()
        assert panel.is_batch_probing is True
        assert panel.cancel_probe_btn.isHidden() is False

        assert _wait_until(qapp, lambda: "vod_t0" in panel._probe_records, timeout_s=3.0)
        # Cancel mid-batch before queued & blocked workers complete
        panel.cancel_probe()
        assert panel.is_batch_probing is False
        assert panel.cancel_probe_btn.isHidden() is True
        assert panel.probe_btn.isEnabled() is True
        assert panel.probe_btn.text() == "全部测速"

        # Now unblock in-flight workers and flush Qt events: stale results must NOT pollute records
        release_blocked.set()
        time.sleep(0.12)
        qapp.processEvents()
        time.sleep(0.05)
        qapp.processEvents()

        # Only vod_t0 completed before cancel; queued tail items were never started & blocked results were dropped
        assert list(panel._probe_records.keys()) == ["vod_t0"]
        assert len(started_ids) < len(test_sources)
        counts = panel.latency_summary()
        assert counts["measured"] == 1
        assert counts["untested"] == 9
        assert counts["total"] == 10
        assert any("取消" in t for t in toasts)
    finally:
        release_blocked.set()
        panel.shutdown()
        panel.deleteLater()
        qapp.processEvents()


# ==============================================================================
# 2. Poster Cover Atomic Validation & Light-Theme Contrast (>= 4.5:1)
# ==============================================================================


def test_poster_cache_rejects_html_and_truncated_bytes_and_writes_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "posters"
    cache = _PosterCache(disk_dir=cache_dir, max_items=32)

    valid_png = _make_encoded_image("PNG", 36, 54, "#2563eb")
    valid_jpg = _make_encoded_image("JPG", 36, 54, "#16a34a")
    valid_gif = _make_minimal_gif()
    valid_webp = _make_minimal_webp()

    invalid_payloads = [
        ("empty", b""),
        ("html_403", b"<!DOCTYPE html><html><body><h1>403 Forbidden</h1></body></html>"),
        ("html_ws", b"   \n<html><title>Bad Gateway</title></html>"),
        ("json_err", b'{"error": "rate_limited", "code": 429}'),
        ("trunc_png", valid_png[:24]),
        ("trunc_png_no_iend", valid_png[:-12]),
        ("trunc_jpg", valid_jpg[:-8]),
        ("trunc_webp", valid_webp[:-4]),
        ("trunc_gif", valid_gif[:-2]),
        ("fake_magic_short", b"\x89PNG\r\n\x1a\n1234"),
    ]

    for label, bad_bytes in invalid_payloads:
        assert cinema_poster_wall.is_valid_cover_image_bytes(bad_bytes) is False, f"{label} should be rejected"
        url = f"https://img.example.test/{label}.jpg"
        assert cache.save_disk_bytes(url, bad_bytes) is False
        dp = cache._disk_path(url)
        assert dp is not None and not dp.exists(), f"{label} must never be persisted to disk"

    assert list(cache_dir.glob("*.tmp")) == []

    # Valid formats persist atomically with zero lingering .tmp files
    for label, ok_bytes in (
        ("png", valid_png),
        ("jpg", valid_jpg),
        ("gif", valid_gif),
        ("webp", valid_webp),
    ):
        assert cinema_poster_wall.is_valid_cover_image_bytes(ok_bytes) is True, f"{label} should be accepted"
        url = f"https://img.example.test/ok_{label}.img"
        assert cache.save_disk_bytes(url, ok_bytes) is True
        dp = cache._disk_path(url)
        assert dp is not None and dp.is_file() and dp.read_bytes() == ok_bytes
    assert list(cache_dir.glob("*.tmp")) == []

    # Existing valid cache is preserved on ENOSPC/OSError and temp file is cleaned up
    url_keep = "https://img.example.test/keep.png"
    assert cache.save_disk_bytes(url_keep, valid_png) is True
    dp_keep = cache._disk_path(url_keep)
    assert dp_keep is not None

    # Corrupt existing file gets replaced atomically on next valid save, or preserved cleanly on ENOSPC
    url_corrupt = "https://img.example.test/corrupt.png"
    dp_corrupt = cache._disk_path(url_corrupt)
    assert dp_corrupt is not None
    dp_corrupt.write_bytes(b"<html>corrupt</html>")
    assert cache.load_disk_image(url_corrupt) is None
    assert cache.save_disk_bytes(url_corrupt, valid_png) is True
    assert dp_corrupt.read_bytes() == valid_png

    url_fail = "https://img.example.test/enospc.png"
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, "disk full")))
    assert cache.save_disk_bytes(url_fail, valid_png) is False
    dp_fail = cache._disk_path(url_fail)
    assert dp_fail is not None and not dp_fail.exists()
    assert list(cache_dir.glob("*.tmp")) == []


@pytest.mark.parametrize("theme_name", ["alabaster", "paper", "obsidian", "midnight"])
def test_poster_wall_wcag_contrast_and_theme_binding_all_themes(
    qapp: QApplication, theme_name: str
) -> None:
    studio_theme.bootstrap(qapp, theme_name)
    pal = cinema_poster_wall.resolve_poster_wall_palette(theme_name)
    bg = QColor(TOKENS[theme_name]["bg"])
    surface = QColor(TOKENS[theme_name]["surface"])
    card2 = QColor(TOKENS[theme_name]["card2"])

    # Poster title & episode subtitle on page background and card surfaces >= 4.5:1
    assert _wcag_ratio(pal["title_fg"], bg) >= 4.5
    assert _wcag_ratio(pal["title_fg"], surface) >= 4.5
    assert _wcag_ratio(pal["subtitle_fg"], bg) >= 4.5
    assert _wcag_ratio(pal["subtitle_fg"], surface) >= 4.5
    assert _wcag_ratio(pal["placeholder_fg"], card2) >= 4.5
    assert _wcag_ratio(pal["placeholder_fg"], surface) >= 4.5

    # Overlay badges (quality/episode, high rating, normal rating, watchlist star, bottom tag)
    # MUST achieve >= 4.5:1 over BOTH pure white AND pure black poster pixels!
    for backdrop in (QColor("#ffffff"), QColor("#000000"), bg, card2):
        badge_bg = _composite_over(pal["badge_bg"], backdrop)
        assert _wcag_ratio(pal["badge_fg"], badge_bg) >= 4.5

        r_hi_bg = _composite_over(pal["rating_bg_high"], backdrop)
        assert _wcag_ratio(pal["rating_fg_high"], r_hi_bg) >= 4.5

        r_norm_bg = _composite_over(pal["rating_bg"], backdrop)
        assert _wcag_ratio(pal["rating_fg"], r_norm_bg) >= 4.5

        wl_bg = _composite_over(pal["watchlist_bg"], backdrop)
        assert _wcag_ratio(pal["watchlist_fg"], wl_bg) >= 4.5

        tag_bg = _composite_over(pal["tag_bg"], backdrop)
        assert _wcag_ratio(pal["tag_fg"], tag_bg) >= 4.5

    # Hero stage contrast
    hero_bg = pal["hero_bg"]
    assert _wcag_ratio(pal["hero_title_fg"], hero_bg) >= 4.5
    assert _wcag_ratio(pal["hero_desc_fg"], hero_bg) >= 4.5
    assert _wcag_ratio(pal["hero_eyebrow_fg"], hero_bg) >= 4.5
    assert _wcag_ratio(pal["hero_play_fg"], pal["hero_play_bg"]) >= 4.5

    # Exercise live paint of delegate, list view & hero banner with theme binding
    cache = _PosterCache(disk_dir=None, max_items=16)
    rt = PlayRoute("主线", "s1", "S1", (PlayEpisode("第01集", "https://cdn.example.org/1.m3u8", 0),), quality="4K")
    item = CinemaItem(
        key="k_wcag|2026",
        title="繁花似锦测试剧",
        source_id="s1",
        source_name="测试源",
        year="2026",
        category="剧集",
        area="大陆",
        remarks="更新至第16集 · 豆瓣9.1",
        routes=(rt,),
    )
    model = _CinemaGridModel()
    model.set_items([item])
    view = _AutoHeightPosterListView()
    delegate = _CinemaPosterDelegate(
        cache,
        lambda _u: None,
        lambda: {item.key},
        view,
        rating_lookup_fn=lambda _it: "9.1",
    )
    banner = _CinemaHeroBanner(cache, lambda _u: None, lambda: {item.key})
    try:
        view.setModel(model)
        view.setItemDelegate(delegate)
        banner.set_items([item])
        assert hasattr(view, "_unbind_theme")
        assert hasattr(delegate, "_unbind_theme")
        assert hasattr(banner, "_unbind_theme")

        canvas = QImage(_CARD_W, _CARD_H, QImage.Format_ARGB32)
        canvas.fill(bg)
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, _CARD_W, _CARD_H)
        painter = QPainter(canvas)
        try:
            delegate.paint(painter, opt, model.index(0, 0))
        finally:
            painter.end()

        # Title area below poster must have visible contrasting pixels against background
        title_pixels = [
            canvas.pixelColor(x, y)
            for y in range(242, 265)
            for x in range(8, _CARD_W - 8)
            if _wcag_ratio(canvas.pixelColor(x, y), bg) >= 4.5
        ]
        assert len(title_pixels) >= 12, f"{theme_name}: poster title lacks high-contrast pixels on {bg.name()}"

        # Switching themes triggers bound handlers cleanly without RuntimeError
        studio_theme.apply("paper" if theme_name != "paper" else "alabaster")
        qapp.processEvents()
    finally:
        banner.shutdown()
        banner.deleteLater()
        view.deleteLater()
        studio_theme.apply("obsidian")
        qapp.processEvents()


# ==============================================================================
# 3. Proxy Pin/Unpin Generation Eviction & Deterministic shutdown(timeout=...)
# ==============================================================================


def test_proxy_pin_unpin_generation_eviction() -> None:
    proxy = LocalCinemaProxy()
    try:
        u1 = proxy.register_stream("https://93.184.216.34/main.m3u8", public_only=False)
        t1 = proxy._extract_token(u1)
        reg1 = proxy._get_stream(t1)
        assert reg1 is not None
        child1 = proxy._register_child_stream(reg1, "https://93.184.216.34/main_1080.m3u8")

        # Double-pin refcounting: one unpin keeps stream pinned
        root_a = proxy.pin_stream(u1)
        gen1 = proxy.pin_generation(u1)
        root_b = proxy.pin_stream(child1.token)
        gen2 = proxy.pin_generation(u1)
        assert root_a == t1 and root_b == t1
        assert gen2 > gen1 >= 1
        assert proxy.stream_pin_count(u1) == 2

        # Stale generation unpin MUST be ignored
        assert proxy.unpin_stream(u1, generation=gen1) is False
        assert proxy.stream_pin_count(u1) == 2
        assert t1 in proxy._pinned_roots

        # Matching generation decrements refcount from 2 -> 1 (still pinned!)
        assert proxy.unpin_stream(u1, generation=gen2) is False
        assert proxy.stream_pin_count(u1) == 1
        assert t1 in proxy._pinned_roots

        # Flood 75 unpinned streams (>64 capacity): pinned root + child MUST survive
        flood_tokens: list[str] = []
        for i in range(75):
            fu = proxy.register_stream(
                f"https://93.184.216.34/flood_{i}.m3u8",
                clear_seg_cache=False,
                public_only=False,
            )
            flood_tokens.append(proxy._extract_token(fu))
        assert proxy._get_stream(t1) is reg1
        assert proxy._get_stream(child1.token) is child1
        # Oldest flood entries were deterministically evicted and marked cancelled
        assert proxy._get_stream(flood_tokens[0]) is None

        # Final unpin releases pin; subsequent flood evicts t1 cleanly and marks it cancelled
        assert proxy.unpin_stream(u1) is True
        assert proxy.stream_pin_count(u1) == 0
        assert t1 not in proxy._pinned_roots

        # Re-pinning advances generation strictly so old gen2 cannot unpin new gen3
        proxy.pin_stream(u1)
        gen3 = proxy.pin_generation(u1)
        assert gen3 > gen2
        assert proxy.unpin_stream(u1, generation=gen2) is False
        assert t1 in proxy._pinned_roots
        assert proxy.unpin_stream(u1, generation=gen3) is True
        assert t1 not in proxy._pinned_roots

        # Cancelled stream cannot be pinned (prevents stale _pinned_roots leak)
        u_dead = proxy.register_stream(
            "https://93.184.216.34/dead.m3u8",
            clear_seg_cache=False,
            public_only=False,
        )
        t_dead = proxy._extract_token(u_dead)
        proxy.cancel_stream(u_dead)
        assert proxy.pin_stream(u_dead) == ""
        assert t_dead not in proxy._pinned_roots

        # After unpinning u1 and pushing enough new streams, u1 is evicted & cancelled
        reg1.last_access_ts = 0.0
        child1.last_access_ts = 0.0
        for i in range(70):
            proxy.register_stream(
                f"https://93.184.216.34/evict_{i}.m3u8",
                clear_seg_cache=False,
                public_only=False,
            )
        assert proxy._get_stream(t1) is None
        assert reg1.cancelled is True
    finally:
        assert proxy.shutdown(timeout=3.0) is True


def test_proxy_shutdown_deterministic_drain_zero_workers_and_immediate_socket_close() -> None:
    release_upstream = threading.Event()
    upstream_hit = threading.Event()
    prefetch_entered = threading.Event()
    held_up_conns: list[socket.socket] = []

    up_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    up_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    up_srv.bind(("127.0.0.1", 0))
    up_srv.listen(8)
    up_port = up_srv.getsockname()[1]

    def _serve_stalling_upstream() -> None:
        up_srv.settimeout(0.15)
        while not release_upstream.is_set():
            try:
                conn, _addr = up_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            held_up_conns.append(conn)
            try:
                conn.settimeout(1.0)
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: video/mp2t\r\n"
                    b"Content-Length: 4194304\r\n\r\n"
                    + (b"\x47" + b"X" * 187) * 400
                )
            except OSError:
                pass
            upstream_hit.set()
            release_upstream.wait(timeout=8.0)

    t_up = threading.Thread(target=_serve_stalling_upstream, daemon=True)
    t_up.start()

    proxy = LocalCinemaProxy()
    keepalive_sock: socket.socket | None = None
    try:
        stream_url = proxy.register_stream(f"http://127.0.0.1:{up_port}/stall.ts", public_only=False)
        bound_port = proxy.port
        assert bound_port > 0

        # 1) Open an idle keep-alive socket to proxy (spawns a handler worker thread blocked in readline)
        keepalive_sock = socket.create_connection(("127.0.0.1", bound_port), timeout=2.0)

        # 2) Open an active streaming request blocked mid-body
        got_first = threading.Event()
        client_done = threading.Event()

        def _stream_client() -> None:
            try:
                with urllib.request.urlopen(stream_url, timeout=8.0) as resp:
                    if resp.read(188):
                        got_first.set()
                    resp.read()
            except BaseException:  # noqa: BLE001
                pass
            finally:
                client_done.set()

        t_client = threading.Thread(target=_stream_client, daemon=True)
        t_client.start()

        # 3) Submit a prefetch pool job so prefetch threads are alive too
        def _prefetch_task() -> None:
            prefetch_entered.set()
            release_upstream.wait(timeout=0.15)

        proxy._prefetch_pool.submit(_prefetch_task)

        assert upstream_hit.wait(timeout=3.0)
        assert got_first.wait(timeout=3.0)
        assert prefetch_entered.wait(timeout=2.0)
        assert proxy.active_worker_count() >= 1

        # Deterministic shutdown MUST drain all proxy worker/server/prefetch threads and close listening socket!
        drained = proxy.shutdown(timeout=3.0)
        assert drained is True
        assert proxy.running is False
        assert proxy.port == 0
        assert proxy.active_worker_count() == 0
        assert client_done.wait(timeout=1.0)
        t_client.join(timeout=1.0)

        # Listening socket MUST be closed immediately -> TCP connect refused
        with pytest.raises(OSError):
            probe_sock = socket.create_connection(("127.0.0.1", bound_port), timeout=0.5)
            probe_sock.close()

        # Idempotent second shutdown and clean restartability
        assert proxy.shutdown(timeout=1.0) is True
        new_port = proxy.start()
        assert new_port > 0 and proxy.running is True
        assert proxy.shutdown(timeout=2.0) is True
        assert proxy.active_worker_count() == 0
    finally:
        release_upstream.set()
        if keepalive_sock is not None:
            try:
                keepalive_sock.close()
            except OSError:
                pass
        for c in held_up_conns:
            try:
                c.close()
            except OSError:
                pass
        try:
            up_srv.close()
        except OSError:
            pass
        proxy.shutdown(timeout=2.0)
        t_up.join(timeout=1.0)
