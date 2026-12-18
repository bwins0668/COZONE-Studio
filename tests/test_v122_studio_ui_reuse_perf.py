"""v1.22 regression & performance contracts for COZONE Studio UI reuse, smoothness & bug fixes."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QVBoxLayout, QWidget


REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_png_bytes(w: int = 32, h: int = 32, color: tuple[int, int, int] = (40, 120, 210)) -> bytes:
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(*color))
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba.data())


# --------------------------------------------------------------------------- 1. qt_utils & lazy imports


def test_qt_utils_primitives_and_elided_label(qapp) -> None:
    from cozone.gui.studio.qt_utils import (
        ElidedLabel,
        clear_layout_safely,
        is_qt_valid,
        safe_disconnect,
    )

    assert is_qt_valid(None) is False
    w = QWidget()
    assert is_qt_valid(w) is True

    # safe_disconnect should never raise on disconnected or None signals
    safe_disconnect(None)
    calls: list[int] = []
    w.objectNameChanged.connect(lambda _n: calls.append(1))
    safe_disconnect(w.objectNameChanged)
    safe_disconnect(w.objectNameChanged)
    w.setObjectName("after_disconnect")
    assert calls == []

    # clear_layout_safely retires both direct widgets and nested layouts
    lay = QVBoxLayout(w)
    sub = QHBoxLayout()
    lbl_a = QLabel("A", w)
    lbl_b = QLabel("B", w)
    lay.addWidget(lbl_a)
    sub.addWidget(lbl_b)
    lay.addLayout(sub)
    assert lay.count() == 2
    clear_layout_safely(lay)
    assert lay.count() == 0

    # ElidedLabel preserves full text while eliding narrow paint width
    el = ElidedLabel("这是一段非常长用于验证自动省略渲染的标题文本 0123456789", w)
    el.resize(60, 24)
    qapp.processEvents()
    assert el.full_text() == "这是一段非常长用于验证自动省略渲染的标题文本 0123456789"
    assert len(el.text()) <= len(el.full_text())

    w.close()
    w.deleteLater()
    qapp.processEvents()


def test_lazy_imports_no_eager_heavy_modules() -> None:
    """Fresh interpreter checks:
    1) importing widgets does not eagerly import widgets_palette, yet preserves exact identity.
    2) importing search_history_bar does not eagerly import skeleton_views.
    3) importing omnibar does not import legacy cozone.gui.theme.
    4) importing cinema_player does not eagerly import dlna_cast or live_catalog.
    """
    code = r"""
import sys
import cozone.gui.studio.widgets as w
assert "cozone.gui.studio.widgets_palette" not in sys.modules, "widgets eagerly imported widgets_palette"
from cozone.gui.studio import widgets_palette as wp
assert w.GlobalCommandPalette is wp.GlobalCommandPalette
assert w._CommandListHost is wp._CommandListHost

import cozone.gui.studio.search_history_bar as shb
assert "cozone.gui.studio.skeleton_views" not in sys.modules, "search_history_bar eagerly imported skeleton_views"
assert shb.clear_layout_safely is not None

import cozone.gui.studio.omnibar as ob
assert "cozone.gui.theme" not in sys.modules, "omnibar imported legacy cozone.gui.theme"
assert ob is not None

import cozone.gui.studio.cinema_player as cp
assert "cozone.core.dlna_cast" not in sys.modules, "cinema_player eagerly imported dlna_cast"
assert "cozone.core.live_catalog" not in sys.modules, "cinema_player eagerly imported live_catalog"
assert cp is not None
print("OK")
"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "OK" in proc.stdout


# --------------------------------------------------------------------------- 2. BoundedImageDiskCache


def test_bounded_image_disk_cache_zero_io_get_and_disk_pruning(qapp, tmp_path: Path, monkeypatch) -> None:
    from cozone.gui.studio.cinema_poster_wall import _PosterCache
    from cozone.gui.studio.image_cache import BoundedImageDiskCache
    from cozone.gui.studio.page_cnhifi import _CnHifiCoverCache
    from cozone.gui.studio.page_music import _AlbumCoverCache

    assert issubclass(_PosterCache, BoundedImageDiskCache)
    assert issubclass(_AlbumCoverCache, BoundedImageDiskCache)
    assert issubclass(_CnHifiCoverCache, BoundedImageDiskCache)

    png = _make_png_bytes(64, 64)
    # Pad valid PNG trailing bytes? Use distinct valid PNG payloads around ~600B each and tiny 1.8KB disk cap
    cache_dir = tmp_path / "img_lru"
    cache = BoundedImageDiskCache(
        disk_dir=cache_dir,
        max_items=4,
        max_disk_bytes=1800,
        prune_every_writes=2,
        failure_ttl_s=60.0,
    )

    # Write 8 images (~400-800B each depending on color/size) with staggered mtime
    urls: list[str] = []
    for idx in range(8):
        u = f"https://example.invalid/cover_{idx}.png"
        urls.append(u)
        payload = _make_png_bytes(48, 48, ((idx * 31) % 255, (idx * 67) % 255, (idx * 97) % 255))
        # Ensure each file is ~700 bytes by adding a benign PNG comment chunk? Or just use larger dimensions
        if len(payload) < 500:
            img = QImage(96, 96, QImage.Format.Format_ARGB32)
            for y in range(0, 96, 4):
                for x in range(0, 96, 4):
                    img.setPixelColor(x, y, QColor((x * 3 + idx * 17) % 255, (y * 5 + idx * 11) % 255, 180))
            ba = QByteArray()
            b = QBuffer(ba)
            b.open(QIODevice.OpenModeFlag.WriteOnly)
            img.save(b, "PNG")
            b.close()
            payload = bytes(ba.data())
        assert cache.save_disk_bytes(u, payload) is True
        dp = cache._disk_path(u)
        if dp is not None and dp.is_file():
            ts = time.time() - (20 - idx) * 10
            os.utime(dp, (ts, ts))

    cache._prune_disk()
    remaining_files = [p for p in cache_dir.iterdir() if p.is_file() and not p.name.endswith(".tmp")]
    total_size = sum(p.stat().st_size for p in remaining_files)
    assert total_size <= 1800, f"Disk LRU failed to cap directory: {total_size} > 1800"
    assert len(remaining_files) < 8

    # Zero disk I/O & zero sync scaling on get()
    u_disk = urls[-1]
    assert cache.has_mem(u_disk) is False

    def _forbid_read(*_a, **_kw):
        raise AssertionError("get() must NEVER perform disk I/O")

    monkeypatch.setattr(Path, "read_bytes", _forbid_read)
    assert cache.get(u_disk) is None

    # Negative failure cache
    bad_u = "https://example.invalid/broken.png"
    assert cache.is_failed(bad_u) is False
    cache.mark_failed(bad_u)
    assert cache.is_failed(bad_u) is True

    # put_image populates RAM LRU and clears failure mark
    img = QImage.fromData(png)
    pm = cache.put_image(bad_u, img, dpr=2.0)
    assert pm is not None and not pm.isNull()
    assert cache.is_failed(bad_u) is False
    assert cache.get(bad_u) is pm


# --------------------------------------------------------------------------- 3. Visibility-aware deferred theme refresh


def test_bind_theme_changed_defers_hidden_child_inside_shown_window(qapp) -> None:
    from cozone.gui.studio.theme import studio_theme
    from cozone.gui.studio.widgets import _bind_theme_changed

    orig_theme = studio_theme.name
    calls_shown: list[str] = []
    calls_hidden: list[str] = []
    calls_headless: list[str] = []

    class _Probe(QWidget):
        def __init__(self, log: list[str], parent=None):
            super().__init__(parent)
            self._log = log
            _bind_theme_changed(self, "apply_theme")

        def apply_theme(self) -> None:
            self._log.append(studio_theme.name)

    win = QWidget()
    shown_child = _Probe(calls_shown, win)
    hidden_child = _Probe(calls_hidden, win)
    hidden_child.hide()
    headless_widget = _Probe(calls_headless)  # unshown standalone widget (unit test pattern)

    try:
        win.show()
        shown_child.show()
        qapp.processEvents()

        target = "alabaster" if orig_theme != "alabaster" else "obsidian"
        studio_theme.apply(target)
        qapp.processEvents()

        # Visible child and headless unshown widget both refreshed immediately; hidden child inside shown window deferred!
        assert calls_shown == [target]
        assert calls_headless == [target]
        assert calls_hidden == [], f"Hidden child inside shown window should defer theme refresh, got {calls_hidden}"

        # Showing hidden_child flushes the deferred theme refresh exactly once
        hidden_child.show()
        qapp.processEvents()
        assert calls_hidden == [target]
    finally:
        studio_theme.apply(orig_theme)
        win.close()
        win.deleteLater()
        headless_widget.close()
        headless_widget.deleteLater()
        qapp.processEvents()


# --------------------------------------------------------------------------- 4. Cinema bounded streaming + lazy views


def test_cinema_bounded_poster_stream_caps_at_2mb() -> None:
    from cozone.gui.studio.page_cinema import _MAX_POSTER_FETCH_BYTES, _read_bounded_response_bytes

    chunks_consumed = 0

    class _HugeStreamResp:
        def iter_content(self, chunk_size: int = 65536):
            nonlocal chunks_consumed
            assert chunk_size == 65536
            for _ in range(200):  # 200 * 64KB = 12.8 MB if unbounded
                chunks_consumed += 1
                yield b"X" * chunk_size

    data = _read_bounded_response_bytes(_HugeStreamResp(), _MAX_POSTER_FETCH_BYTES)
    assert len(data) == _MAX_POSTER_FETCH_BYTES
    assert chunks_consumed <= (_MAX_POSTER_FETCH_BYTES // 65536) + 1

    # Mock fallback when response only exposes .content
    class _ContentOnlyResp:
        content = b"A" * (_MAX_POSTER_FETCH_BYTES + 12345)

    data2 = _read_bounded_response_bytes(_ContentOnlyResp(), _MAX_POSTER_FETCH_BYTES)
    assert len(data2) == _MAX_POSTER_FETCH_BYTES


def test_cinema_lazy_views_and_single_sources_table_render(qapp, tmp_path: Path, monkeypatch) -> None:
    import cozone.gui.studio.cinema_sources_dialog as csd_mod
    import cozone.gui.studio.page_cinema as page_cinema_mod
    from cozone.gui.studio.page_cinema import CinemaHubPage

    monkeypatch.setattr(page_cinema_mod, "app_dir", lambda: tmp_path)

    render_calls = 0
    orig_render = csd_mod.CinemaSourcesPanel._render_table

    def _counted_render(self, *a, **kw):
        nonlocal render_calls
        render_calls += 1
        return orig_render(self, *a, **kw)

    monkeypatch.setattr(csd_mod.CinemaSourcesPanel, "_render_table", _counted_render)

    pg = CinemaHubPage(None)
    try:
        # Cold start builds Discover ONLY — hidden Watch, Watchlist, and Sources views stay unbuilt!
        assert pg._watch_built is False
        assert pg._watchlist_built is False
        assert pg._sources_built is False
        assert render_calls == 0

        # Switching to Sources builds CinemaSourcesPanel ONCE and renders its table ONCE (not twice!)
        pg.set_section("cinema_sources")
        assert pg._sources_built is True
        assert render_calls == 1, f"Expected single _render_table() on first Sources open, got {render_calls}"

        # Switching to Watchlist lazily builds wl_filter_edit transparently
        pg.set_section("cinema_watchlist")
        assert pg._watchlist_built is True
        assert pg.wl_filter_edit is not None
    finally:
        pg.shutdown()
        pg.close()
        pg.deleteLater()
        qapp.processEvents()


# --------------------------------------------------------------------------- 5. Music mosaic LRU & DPR paint caches


def test_music_acoustic_pixmap_lru_and_mosaic_cap(qapp) -> None:
    from cozone.gui.studio import page_music as pm_mod
    from cozone.gui.studio.page_music import (
        _CARD_MOSAIC_CACHE_MAX,
        _TEXTFREE_ACOUSTIC_CACHE_MAX,
        _paint_textfree_acoustic_pixmap,
    )

    pm1 = _paint_textfree_acoustic_pixmap("seed-alpha", size=128, dark=True)
    pm2 = _paint_textfree_acoustic_pixmap("seed-alpha", size=128, dark=True)
    assert not pm1.isNull()
    assert pm1 is pm2, "_paint_textfree_acoustic_pixmap should hit LRU cache on repeat call"

    for i in range(_TEXTFREE_ACOUSTIC_CACHE_MAX + 12):
        _paint_textfree_acoustic_pixmap(f"seed-bulk-{i}", size=96, dark=True)
    assert len(pm_mod._TEXTFREE_ACOUSTIC_PIXMAP_CACHE) <= _TEXTFREE_ACOUSTIC_CACHE_MAX

    # Exercise _store_card_mosaic_pixmap LRU bound directly without full page audio init
    class _DummyPage:
        _card_mosaic_pixmaps = __import__("collections").OrderedDict()

    dummy = _DummyPage()
    base_pm = QPixmap(16, 16)
    base_pm.fill(QColor(80, 140, 220))
    for i in range(_CARD_MOSAIC_CACHE_MAX + 20):
        pm_mod.MusicHubPage._store_card_mosaic_pixmap(dummy, f"card_{i}", base_pm)
    assert len(dummy._card_mosaic_pixmaps) == _CARD_MOSAIC_CACHE_MAX
    assert "card_0" not in dummy._card_mosaic_pixmaps
    assert f"card_{_CARD_MOSAIC_CACHE_MAX + 19}" in dummy._card_mosaic_pixmaps


def test_music_widgets_cache_scaled_pixmap_across_repaints(qapp) -> None:
    from cozone.gui.studio.music_for_you_section import _TrackCoverThumb
    from cozone.gui.studio.music_hero_carousel import HeroBannerItem, _PeekBannerCard, compute_ambient_palette
    from cozone.gui.studio.music_home_view import _AcousticEmblemTile
    from cozone.gui.studio.theme import resolved_tokens, studio_theme

    class _CountingPixmap(QPixmap):
        def __init__(self, w: int, h: int):
            super().__init__(w, h)
            self.fill(QColor(70, 130, 210))
            self.scale_calls = 0

        def scaled(self, *args, **kwargs):  # type: ignore[override]
            self.scale_calls += 1
            return super().scaled(*args, **kwargs)

    # 1) _TrackCoverThumb
    pm_a = _CountingPixmap(120, 120)
    thumb = _TrackCoverThumb(size_px=44)
    thumb.set_pixmap(pm_a)
    thumb.grab()
    thumb.grab()
    assert pm_a.scale_calls == 1, f"_TrackCoverThumb should cache scaled pixmap across repaints, got {pm_a.scale_calls}"

    # 2) _PeekBannerCard
    pm_b = _CountingPixmap(240, 140)
    peek = _PeekBannerCard("left")
    peek.resize(160, 120)
    toks = resolved_tokens(studio_theme.name, studio_theme.accent_key)
    amb = compute_ambient_palette(QColor(toks["accent"]))
    item = HeroBannerItem(banner_id="hero1", title="Test", subtitle="Sub", badge_text="Tag", cover_url="")
    peek.set_banner(item, pm_b, amb, toks, is_dark=studio_theme.is_dark)
    peek.grab()
    peek.grab()
    assert pm_b.scale_calls == 1, f"_PeekBannerCard should cache scaled pixmap across repaints, got {pm_b.scale_calls}"

    # 3) _AcousticEmblemTile
    pm_c = _CountingPixmap(160, 160)
    tile = _AcousticEmblemTile("test-seed", pixmap=pm_c)
    tile.resize(QSize(56, 56))
    tile.grab()
    tile.grab()
    assert pm_c.scale_calls == 1, f"_AcousticEmblemTile should cache scaled pixmap across repaints, got {pm_c.scale_calls}"
    assert tile._scaled_cache_key is not None and tile._scaled_cache_key[3] >= 1.0

    for w in (thumb, peek, tile):
        w.close()
        w.deleteLater()
    qapp.processEvents()


# --------------------------------------------------------------------------- 6. LibraryModel & Ebook guards + encoding


def test_library_model_fallback_thumb_done_guards_stale_and_shutdown(qapp) -> None:
    from PySide6.QtCore import QObject, Signal
    from cozone.gui.studio.library_model import StudioLibraryModel

    class _FakeLoader(QObject):
        ready = Signal(str, object)

    model = StudioLibraryModel(_FakeLoader())
    img = QImage(16, 16, QImage.Format.Format_ARGB32)
    img.fill(QColor(20, 140, 200))
    try:
        gen_before = model._fallback_gen
        model._reset_async_queues()
        assert model._fallback_gen == gen_before + 1
        # Stale generation callback must return cleanly without ingesting pixmap
        model._on_fallback_thumb_done("101", img, None, gen=gen_before)  # type: ignore[arg-type]
        assert "101" not in model._pix

        # Post-shutdown callback must also no-op cleanly
        model.shutdown()
        assert model._shut is True
        model._on_fallback_thumb_done("102", img, None, gen=model._fallback_gen)  # type: ignore[arg-type]
        assert "102" not in model._pix
    finally:
        model.shutdown()


def test_modified_studio_files_no_bom_pure_lf_and_p5_no_hex() -> None:
    import re

    p5_path = REPO_ROOT / "cozone" / "gui" / "studio" / "db_p5_section.py"
    raw_p5 = p5_path.read_bytes()
    assert not raw_p5.startswith(b"\xef\xbb\xbf"), "db_p5_section.py must not have UTF-8 BOM"
    assert b"\r\n" not in raw_p5, "db_p5_section.py must use pure LF line endings"
    text_p5 = raw_p5.decode("utf-8")
    assert re.findall(r"#[0-9a-fA-F]{6}\b", text_p5) == [], "db_p5_section.py must have ZERO hardcoded #RRGGBB hex colors"

    for rel in (
        "cozone/gui/studio/qt_utils.py",
        "cozone/gui/studio/image_cache.py",
        "cozone/gui/studio/widgets.py",
        "cozone/gui/studio/page_cinema.py",
        "cozone/gui/studio/page_music.py",
        "cozone/gui/studio/page_cnhifi.py",
        "cozone/gui/studio/page_ebook.py",
    ):
        raw = (REPO_ROOT / rel).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel} has UTF-8 BOM"
        assert b"\r\n" not in raw, f"{rel} has CRLF line endings"


def test_all_theme_accent_pairs_guarantee_wcag_aa_accent_fg_and_delegate_theme_bind(qapp) -> None:
    from PySide6.QtCore import QObject
    from cozone.gui.studio.theme import (
        ACCENT_LABELS,
        STUDIO_THEMES,
        resolved_tokens,
        studio_theme,
        wcag_contrast_ratio,
    )
    from cozone.gui.studio.widgets import _bind_theme_changed

    # Every one of the 4 themes x 6 accents must guarantee >= 4.5:1 contrast for accent_fg on accent
    for th in STUDIO_THEMES:
        for ac in ACCENT_LABELS:
            tok = resolved_tokens(th, ac)
            ratio = wcag_contrast_ratio(tok["accent_fg"], tok["accent"])
            assert ratio >= 4.5, f"{th}/{ac}: accent_fg={tok['accent_fg']} on accent={tok['accent']} ratio={ratio:.2f}"

    # Non-QWidget QObject (e.g. QStyledItemDelegate) bound via _bind_theme_changed must never raise AttributeError
    calls: list[int] = []

    class _DelegateLike(QObject):
        def on_theme(self) -> None:
            calls.append(1)

    d = _DelegateLike()
    _bind_theme_changed(d, "on_theme")
    try:
        studio_theme.theme_changed.emit("midnight")
        assert calls == [1]
    finally:
        unbind = getattr(d, "_unbind_theme", None)
        if callable(unbind):
            unbind()
