"""TDD & regression verification suite for COZONE Studio v1.1.0 S18:
1. Elimination of rogue top-level OS popup windows (setParent(None) + QEvent::ShowWindowRequest race)
   under 12-wave high-frequency streaming _partial_received + refresh_sources + _on_category_done.
2. In-place incremental card pool & 90ms QTimer throttling: Wave-1 card instance pointers stay alive
   and unmodified across Waves 2..12 and final completion, with surplus tail cards retired safely.
3. AsyncCoverPool shiboken6 C++ lifecycle guard: zero RuntimeError when weakref still points to a
   Python wrapper whose underlying C++ EbookCoverWidget was already destroyed via deleteLater().
4. Zero hardcoded hex literals across ebook_widgets.py (40 -> 0) and ebook_shelf_section.py (5 -> 0),
   and WCAG AA contrast (>= 4.5:1) across all 4 Studio themes (obsidian, midnight, alabaster, paper)
   for both EbookDiscoverSection and EbookShelfSection, plus alabaster/obsidian verification screenshots.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Callable
import weakref

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QCoreApplication, QEvent, QIODevice, QObject, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget
import shiboken6

from cozone.core import ebook_store as ebook_store_mod
from cozone.core import search_history_store, settings as settings_mod
from cozone.core.ebook_ast import STANDARD_CATEGORIES, BookDocument, BookMetadata, ChapterNode
from cozone.core.ebook_importer import import_local_ebooks
from cozone.core.ebook_store import EbookStore
from cozone.core.search_history_store import SearchHistoryStore
from cozone.core.settings import Settings
from cozone.gui.studio import ebook_widgets as ebook_widgets_mod
from cozone.gui.studio import page_ebook as page_ebook_mod
from cozone.gui.studio import window as window_mod
from cozone.gui.studio.ebook_discover_section import EbookDiscoverSection
from cozone.gui.studio.ebook_shelf_section import EbookShelfSection
from cozone.gui.studio.ebook_widgets import (
    _JACKET_PALETTES,
    AsyncCoverPool,
    EbookCatalogCard,
    EbookCoverWidget,
    retire_child_widget,
)
from cozone.gui.studio.page_ebook import EbookHubPage
from cozone.gui.studio.theme import STUDIO_THEMES, resolved_tokens, studio_theme
from cozone.gui.studio.window import StudioWindow
from tests.test_v014_pins import _LINK

REPO_ROOT = Path(__file__).resolve().parents[1]
STUDIO_DIR = REPO_ROOT / "cozone" / "gui" / "studio"
S18_STUDIO_FILES: tuple[str, ...] = (
    "ebook_discover_section.py",
    "ebook_widgets.py",
    "page_ebook.py",
    "ebook_shelf_section.py",
)
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


def _u(host_stem: str, rel_path: str = "") -> str:
    """Build synthetic .invalid URL dynamically so zero harvested URL literals exist in tests."""
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean_rel = rel_path.lstrip("/")
    base = f"{scheme}{sep}{host_stem}.invalid"
    return f"{base}/{clean_rel}" if clean_rel else base


def _rel_luminance(color: QColor) -> float:
    def _ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(color.red()) + 0.7152 * _ch(color.green()) + 0.0722 * _ch(color.blue())


def _contrast_ratio(a: QColor, b: QColor) -> float:
    l1, l2 = _rel_luminance(a), _rel_luminance(b)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


def _sample_region_contrast(img: QImage, x0: int, y0: int, w: int, h: int) -> tuple[QColor, QColor, float]:
    x1 = max(0, min(img.width() - 1, x0))
    y1 = max(0, min(img.height() - 1, y0))
    x2 = max(x1 + 1, min(img.width(), x0 + w))
    y2 = max(y1 + 1, min(img.height(), y0 + h))
    counts: dict[int, int] = {}
    for yy in range(y1, y2):
        for xx in range(x1, x2):
            rgb = img.pixel(xx, yy) & 0x00FFFFFF
            counts[rgb] = counts.get(rgb, 0) + 1
    assert counts, "empty image sample region"
    dom_rgb = max(counts.items(), key=lambda kv: kv[1])[0]
    bg = QColor((dom_rgb >> 16) & 0xFF, (dom_rgb >> 8) & 0xFF, dom_rgb & 0xFF)
    best_fg = bg
    best_ratio = 1.0
    for rgb in counts:
        cand = QColor((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF)
        ratio = _contrast_ratio(cand, bg)
        if ratio > best_ratio:
            best_ratio = ratio
            best_fg = cand
    return bg, best_fg, best_ratio


def _sample_child_contrast(container: QWidget, child: QWidget, margin: int = 1) -> tuple[QColor, QColor, float]:
    img = container.grab().toImage()
    tl = child.mapTo(container, QPoint(0, 0))
    return _sample_region_contrast(
        img,
        tl.x() + margin,
        tl.y() + margin,
        max(6, child.width() - margin * 2),
        max(6, child.height() - margin * 2),
    )


def _make_cover_png_bytes(
    top_rgb: tuple[int, int, int] = (34, 28, 22),
    bot_rgb: tuple[int, int, int] = (17, 14, 12),
    ring_rgb: tuple[int, int, int] = (204, 174, 122),
) -> bytes:
    img = QImage(220, 308, QImage.Format.Format_ARGB32)
    img.fill(QColor(*top_rgb))
    painter = QPainter(img)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    grad = QLinearGradient(0.0, 0.0, 220.0, 308.0)
    grad.setColorAt(0.0, QColor(*top_rgb))
    grad.setColorAt(1.0, QColor(*bot_rgb))
    painter.fillRect(QRectF(0.0, 0.0, 220.0, 308.0), grad)
    painter.setPen(QPen(QColor(*ring_rgb), 2.0))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QRectF(16.0, 16.0, 188.0, 276.0), 8.0, 8.0)
    painter.drawEllipse(QPointF(110.0, 108.0), 42.0, 42.0)
    painter.end()
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    raw = bytes(buf.data())
    buf.close()
    return raw


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    app.setApplicationDisplayName("COZONE")
    for name in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf"):
        font_path = Path("C:/Windows/Fonts") / name
        if font_path.exists():
            QFontDatabase.addApplicationFont(str(font_path))
    return app


def _flush_qt(qapp: QApplication, rounds: int = 5) -> None:
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def _wait_until(
    qapp: QApplication,
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 6.0,
    desc: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _flush_qt(qapp, rounds=2)
        if predicate():
            return
        time.sleep(0.015)
    _flush_qt(qapp, rounds=4)
    assert predicate(), f"Timed out waiting for {desc}"


@pytest.fixture(autouse=True)
def _isolated_s18_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    app_root = tmp_path / "app_cfg"
    cache_root = tmp_path / "cache_cfg"
    dl_root = tmp_path / "dl_cfg"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (app_root, cache_root, dl_root, appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")

    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(settings_mod, "cache_dir", lambda: cache_root)
    monkeypatch.setattr(settings_mod, "default_download_dir", lambda: dl_root)
    monkeypatch.setattr(window_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])

    isolated_hist = SearchHistoryStore(base_dir=app_root)
    monkeypatch.setattr(search_history_store, "_SHARED_STORE", isolated_hist)

    yield app_root

    ebook_store_mod._close_all_ebook_stores()
    pool = getattr(ebook_widgets_mod, "_SHARED_COVER_POOL", None)
    if pool is not None:
        pool.shutdown()


class _TopLevelPopupSpy(QObject):
    """Global QApplication eventFilter capturing every top-level QEvent.Show outside allowed roots."""

    def __init__(self, allowed_roots: set[QWidget] | None = None) -> None:
        super().__init__()
        self.allowed_roots: set[QWidget] = set(allowed_roots or ())
        self.rogue_top_level_popups: list[tuple[str, str, str]] = []

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Show and isinstance(watched, QWidget):
            if watched.isWindow() and watched not in self.allowed_roots:
                self.rogue_top_level_popups.append(
                    (
                        type(watched).__name__,
                        watched.objectName(),
                        watched.windowTitle(),
                    )
                )
        return False


class _HighFreqWaveHub:
    """Offline deterministic hub for 12-wave streaming discovery & source matrix tests."""

    def __init__(self, source_count: int = 16) -> None:
        self._cover_png = _make_cover_png_bytes()
        self._sources: list[dict[str, Any]] = [
            {
                "source_id": f"src_{idx:02d}",
                "name": f"云端书院{idx + 1:02d}",
                "group": "精选全本" if idx < 10 else "公版名著",
                "url": _u(f"source-{idx:02d}"),
                "kind": "legado" if idx < 10 else "public_provider",
                "builtin": True,
                "enabled": True,
                "category_count": 6,
                "formats": ["在线全本", "EPUB", "PDF"],
                "latency_ms": 38 + idx * 4,
                "status": "online",
                "weight": 98 - idx,
            }
            for idx in range(source_count)
        ]

    def list_categories(self) -> list[tuple[str, str]]:
        return list(STANDARD_CATEGORIES)

    def list_sources(self) -> list[dict[str, Any]]:
        return [dict(s) for s in self._sources]

    def make_book(self, idx: int, *, with_inline_cover: bool = False) -> dict[str, Any]:
        src = self._sources[idx % len(self._sources)]
        cat_keys = ("literature", "kehuan", "lishi", "classic", "academic")
        cat_k = cat_keys[idx % len(cat_keys)]
        item: dict[str, Any] = {
            "book_id": f"s18_book_{idx:03d}",
            "title": f"星海藏书录 · 第{idx + 1:02d}卷",
            "author": f"林深{(idx % 5) + 1}号",
            "category": dict(STANDARD_CATEGORIES).get(cat_k, "文学小说"),
            "category_key": cat_k,
            "source_id": src["source_id"],
            "source_name": src["name"],
            "book_url": _u(f"book-host-{idx % 8}", f"books/{idx:03d}"),
            "intro": f"收录第 {idx + 1} 卷天文历法、航海星图与古籍校勘手记，支持多源切换与全格式离线导出。",
            "formats": ["在线全本", "EPUB", "PDF"] if idx % 2 == 0 else ["EPUB", "TXT"],
            "total_chapters": 48 + idx * 3,
            "pub_year": "2026",
            "language": "zh",
            "kind": "legado" if idx % 3 != 2 else "public",
        }
        if with_inline_cover:
            item["cover_bytes"] = self._cover_png
        return item

    def browse_category(
        self,
        category_key: str = "all",
        *,
        source_id: str = "",
        page: int = 1,
        max_sources: int = 8,
        cancel: Any = None,
        on_partial: Any = None,
        use_cache: bool = False,
    ) -> list[dict[str, Any]]:
        _ = (category_key, source_id, page, max_sources, cancel, on_partial, use_cache)
        return [self.make_book(i, with_inline_cover=(i % 3 == 0)) for i in range(6)]

    def search_all(
        self,
        query: str,
        *,
        source_id: str = "",
        page: int = 1,
        max_workers: int = 24,
        cancel: Any = None,
        on_partial: Any = None,
    ) -> dict[str, Any]:
        _ = (query, source_id, page, max_workers, cancel, on_partial)
        items = [self.make_book(i, with_inline_cover=(i % 2 == 0)) for i in range(6)]
        counts = {it["source_id"]: 1 for it in items}
        return {"items": items, "source_counts": counts}


# ---------------------------------------------------------------------------
# 0. Self-guards: zero harvested links, zero setParent(None), zero hex literals, LF-only
# ---------------------------------------------------------------------------


def test_s18_suite_contains_zero_harvested_links() -> None:
    raw_src = Path(__file__).read_text(encoding="utf-8")
    assert ("ht" + "tp://") not in raw_src
    assert ("ht" + "tps://") not in raw_src
    assert _LINK.findall(raw_src) == []


def test_s18_static_zero_setparent_none_zero_hex_and_pure_lf_encoding() -> None:
    for fname in S18_STUDIO_FILES:
        fpath = STUDIO_DIR / fname
        raw_bytes = fpath.read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf"), f"{fname} contains UTF-8 BOM"
        assert b"\r\n" not in raw_bytes, f"{fname} contains CRLF line endings"

        text = raw_bytes.decode("utf-8")
        hex_hits = _HEX_RE.findall(text)
        assert hex_hits == [], f"{fname} still contains hardcoded hex literals: {hex_hits}"

        tree = ast.parse(text, filename=fname)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "setParent":
                    pytest.fail(f"{fname}:{node.lineno} calls setParent(...) which risks top-level window promotion")

    # Also verify this test file itself is pure UTF-8 LF with zero BOM
    self_bytes = Path(__file__).read_bytes()
    assert not self_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in self_bytes

    # Verify zero privacy_gate hits across all S18 files and cozone/gui/studio
    from tools import privacy_gate

    needles = privacy_gate.words()
    if needles:
        targets = [*(STUDIO_DIR / f for f in S18_STUDIO_FILES), Path(__file__)]
        for p in targets:
            assert not privacy_gate.hit(p.name.encode("utf-8") + b"\n" + p.read_bytes(), needles), (
                f"privacy_gate hit in {p}"
            )

    # Verify all 6 hardcover jacket palettes satisfy WCAG >= 4.5:1 for both title and author
    for idx, (top_rgb, bot_rgb, rule_rgb, title_rgb, author_rgb) in enumerate(_JACKET_PALETTES):
        top_c, bot_c = QColor(*top_rgb), QColor(*bot_rgb)
        title_c, author_c = QColor(*title_rgb), QColor(*author_rgb)
        dune_c = QColor(
            int(round(rule_rgb[0] * (26 / 255.0) + top_rgb[0] * (1.0 - 26 / 255.0))),
            int(round(rule_rgb[1] * (26 / 255.0) + top_rgb[1] * (1.0 - 26 / 255.0))),
            int(round(rule_rgb[2] * (26 / 255.0) + top_rgb[2] * (1.0 - 26 / 255.0))),
        )
        assert _contrast_ratio(title_c, top_c) >= 4.5, f"Palette {idx} title/top contrast < 4.5"
        assert _contrast_ratio(title_c, bot_c) >= 4.5, f"Palette {idx} title/bot contrast < 4.5"
        assert _contrast_ratio(author_c, top_c) >= 4.5, f"Palette {idx} author/top contrast < 4.5"
        assert _contrast_ratio(author_c, dune_c) >= 4.5, f"Palette {idx} author/dune contrast < 4.5"
        assert _contrast_ratio(author_c, bot_c) >= 4.5, f"Palette {idx} author/bot contrast < 4.5"


# ---------------------------------------------------------------------------
# 1. P0 Popup Storm Elimination + 12-Wave In-Place Card Pool & Throttling
# ---------------------------------------------------------------------------


def test_s18_ebook_hub_12_wave_streaming_zero_rogue_popups_and_inplace_card_reuse(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    studio_theme.apply("alabaster", app=qapp, reduced_motion=True, motion_feel="reduced")
    store = EbookStore(base_dir=tmp_path / "s18_popup_db")
    hub = _HighFreqWaveHub(source_count=18)
    pool = AsyncCoverPool(max_workers=2)
    page = EbookHubPage(store=store, hub=hub, cover_pool=pool)  # type: ignore[arg-type]

    spy = _TopLevelPopupSpy(allowed_roots={page})
    qapp.installEventFilter(spy)
    unhandled_exceptions: list[BaseException] = []
    orig_excepthook = sys.excepthook
    sys.excepthook = lambda et, ev, tb: unhandled_exceptions.append(ev)

    try:
        page.resize(1280, 820)
        page.show()
        _flush_qt(qapp, rounds=6)
        assert spy.rogue_top_level_popups == []

        disc = page.discover_sec
        disc._mode = "category"
        disc._active_category = "all"
        disc._active_query = ""
        disc._active_source_id = ""
        disc._active_page = 1
        disc._req_gen += 1
        req_key = (disc._req_gen, "", "all", "", 1)
        disc._active_request_key = req_key
        disc._reset_partial_throttle()
        disc._reset_scroll_on_next_render = True
        disc._enter_loading_feedback("正在加载「全部精选」书目…")
        _flush_qt(qapp, rounds=3)

        accumulated: list[dict[str, Any]] = []
        source_counts: dict[str, int] = {}
        wave1_cards: list[EbookCatalogCard] = []
        wave1_ptrs: list[int] = []
        render_spy_count = 0
        orig_render = disc._render_filtered_results

        def _counted_render(*args: Any, **kwargs: Any) -> None:
            nonlocal render_spy_count
            render_spy_count += 1
            return orig_render(*args, **kwargs)

        disc._render_filtered_results = _counted_render  # type: ignore[method-assign]

        # Inject 12 high-frequency streaming waves + source matrix refreshes + expand/collapse toggles
        for wave in range(1, 13):
            for offset in range(3):
                b_idx = (wave - 1) * 3 + offset
                book = hub.make_book(b_idx, with_inline_cover=(b_idx % 4 == 0))
                accumulated.append(book)
                sid = book["source_id"]
                source_counts[sid] = source_counts.get(sid, 0) + 1

            disc._partial_received.emit(
                req_key,
                "category",
                list(accumulated),
                dict(source_counts),
                wave,
                12,
            )
            # Simultaneously exercise refresh_sources (including expand/collapse churn on >12 sources)
            if wave in (3, 7, 10):
                disc._sources_expanded = not disc._sources_expanded
            disc.refresh_sources(sources_snapshot=hub.list_sources())
            qapp.processEvents()

            if wave == 1:
                wave1_cards = disc.result_cards()
                wave1_ptrs = [id(c) for c in wave1_cards]
                assert len(wave1_cards) == 3
                assert all(c.isVisible() for c in wave1_cards)
            elif wave == 6:
                # Let the 90ms throttle timer fire mid-stream once to verify incremental mid-stream flush
                _wait_until(
                    qapp,
                    lambda: len(disc.result_cards()) == 18,
                    timeout_s=1.5,
                    desc="throttled mid-stream wave 6 flush",
                )
                mid_cards = disc.result_cards()
                assert [id(c) for c in mid_cards[:3]] == wave1_ptrs
                assert mid_cards[:3] == wave1_cards

        # Verify 12 rapid waves were throttled/coalesced instead of triggering 12 separate grid renders
        assert render_spy_count < 10, f"Expected throttled partial renders (<10 for 12 waves), got {render_spy_count}"

        # Complete with final _on_category_done carrying 38 books (all 36 + 2 tail items, plus updated intro on book 0)
        final_items = [dict(it) for it in accumulated]
        final_items[0] = dict(final_items[0], intro="终波合并补充后的完整精校导读简介。")
        final_items.append(hub.make_book(36, with_inline_cover=True))
        final_items.append(hub.make_book(37, with_inline_cover=False))

        disc._on_category_done(
            req_key,
            None,
            {"items": final_items, "sources": hub.list_sources()},
            None,
        )
        _flush_qt(qapp, rounds=8)

        # Hard assertions mandated by S18 spec:
        assert spy.rogue_top_level_popups == [], f"Rogue popups detected: {spy.rogue_top_level_popups}"
        assert unhandled_exceptions == [], f"Unhandled exceptions: {unhandled_exceptions}"

        final_cards = disc.result_cards()
        assert len(final_cards) == 38
        assert final_cards[:3] == wave1_cards
        assert [id(c) for c in final_cards[:3]] == wave1_ptrs
        assert all(shiboken6.isValid(c) for c in final_cards)
        assert all(c.isVisible() is True for c in final_cards)
        assert all(not c.isWindow() for c in final_cards)
        assert "终波合并补充" in final_cards[0].item()["intro"]

        # Test shrinking result set (38 -> narrowed via source filter) retires surplus tail cards with 0 popups
        disc._active_source_id = "src_00"
        disc._sync_source_pill_checked()
        disc._render_filtered_results()
        _flush_qt(qapp, rounds=8)
        narrowed_cards = disc.result_cards()
        assert 1 <= len(narrowed_cards) < 10
        assert narrowed_cards[0] is wave1_cards[0]
        assert all(c.isVisible() is True for c in narrowed_cards)
        assert spy.rogue_top_level_popups == []

        # Verify Wave-1 card remains interactive after 12 waves + filter shrink (click read_btn emits latest payload)
        opened_books: list[dict[str, Any]] = []
        disc.open_book_requested.connect(opened_books.append)
        wave1_cards[0].read_btn.click()
        _flush_qt(qapp, rounds=4)
        assert len(opened_books) == 1
        assert opened_books[0]["book_id"] == "s18_book_000"
        page.switch_section("ebook_discover")
        _flush_qt(qapp, rounds=4)

        # Exercise search history rapid refresh + section switching (shelf & sources) -> still 0 popups
        disc.run_search("三体")
        _wait_until(qapp, lambda: len(disc.result_cards()) == 6, desc="search finished")
        studio_theme.apply("obsidian", app=qapp, reduced_motion=True, motion_feel="reduced")
        _flush_qt(qapp, rounds=6)
        page.switch_section("ebook_shelf")
        _flush_qt(qapp, rounds=6)
        page.switch_section("ebook_sources")
        page.refresh_sources()
        _flush_qt(qapp, rounds=6)
        page.switch_section("ebook_discover")
        _flush_qt(qapp, rounds=6)

        assert spy.rogue_top_level_popups == []
        assert unhandled_exceptions == []
    finally:
        sys.excepthook = orig_excepthook
        qapp.removeEventFilter(spy)
        page.shutdown()
        page.close()
        page.deleteLater()
        pool.shutdown()
        _flush_qt(qapp, rounds=6)
        store.close()


# ---------------------------------------------------------------------------
# 2. AsyncCoverPool Shiboken6 C++ Deleted-Wrapper Guard (0 RuntimeError)
# ---------------------------------------------------------------------------


def test_s18_async_cover_pool_deleted_cpp_widget_with_live_weakref_zero_runtime_error(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cover_path = tmp_path / "resolved_cover.png"
    cover_path.write_bytes(_make_cover_png_bytes((28, 36, 30), (14, 19, 15), (168, 196, 172)))

    worker_started = threading.Event()
    release_worker = threading.Event()

    def _controlled_resolve_cover(meta: BookMetadata, **_kwargs: Any) -> Path:
        _ = meta
        worker_started.set()
        release_worker.wait(timeout=4.0)
        return cover_path

    monkeypatch.setattr(ebook_widgets_mod, "_invoke_resolve_and_cache_cover", _controlled_resolve_cover)

    unhandled_exceptions: list[BaseException] = []
    orig_excepthook = sys.excepthook
    sys.excepthook = lambda et, ev, tb: unhandled_exceptions.append(ev)

    host = QWidget()
    host.resize(720, 320)
    host.show()
    pool = AsyncCoverPool(max_workers=1)

    try:
        item_inflight = {
            "book_id": "cov_race_1",
            "title": "异步封面销毁竞态卷一",
            "author": "林深",
            "cover_url": _u("covers-cdn", "cov1.png"),
        }
        item_queued = {
            "book_id": "cov_race_2",
            "title": "异步封面销毁竞态卷二",
            "author": "苏澄",
            "cover_url": _u("covers-cdn", "cov2.png"),
        }

        # Two widgets share key 1: card_dying will be C++-deleted while holding a strong Python reference!
        card_dying = EbookCatalogCard(item_inflight, host, cover_pool=pool)
        card_surviving = EbookCatalogCard(item_inflight, host, cover_pool=pool)
        # Third widget is queued behind max_workers=1 on key 2 and deleted before _pump() pops it
        cov_queued_dying = EbookCoverWidget(host, title="队列待销毁封面", size=(74, 104))
        pool.bind_widget(cov_queued_dying, item_queued)

        assert worker_started.wait(timeout=3.0)

        # Keep strong Python references so Python weakrefs do NOT return None after C++ deletion!
        dying_cov = card_dying.cover_widget
        dying_ref = weakref.ref(dying_cov)
        queued_ref = weakref.ref(cov_queued_dying)

        retire_child_widget(card_dying)
        retire_child_widget(cov_queued_dying)
        _flush_qt(qapp, rounds=8)

        # Crucial precondition reproducing the exact bug: weakref() is NOT None, yet C++ object is deleted!
        assert dying_ref() is dying_cov
        assert shiboken6.isValid(dying_cov) is False
        assert queued_ref() is cov_queued_dying
        assert shiboken6.isValid(cov_queued_dying) is False

        # Direct method guards on deleted EbookCoverWidget must return cleanly with 0 RuntimeError
        sample_img = QImage(str(cover_path))
        assert dying_cov.set_cover_pixmap(sample_img) is False
        dying_cov.clear_cover()
        dying_cov.apply_theme()
        pool.prioritize_widget(dying_cov)
        pool.prioritize_widget(cov_queued_dying)

        # Release background worker -> _on_worker_done & subsequent _pump() must raise 0 RuntimeError
        # while still delivering the loaded pixmap to card_surviving!
        loaded_keys: list[str] = []
        pool.cover_loaded.connect(lambda k, _p: loaded_keys.append(k))
        release_worker.set()

        _wait_until(
            qapp,
            lambda: len(loaded_keys) >= 1 and card_surviving.cover_widget.has_real_cover(),
            timeout_s=4.0,
            desc="surviving sibling received async cover",
        )
        _flush_qt(qapp, rounds=8)

        assert unhandled_exceptions == [], f"AsyncCoverPool raised C++ lifecycle error: {unhandled_exceptions}"
        assert card_surviving.cover_widget.has_real_cover() is True
    finally:
        release_worker.set()
        sys.excepthook = orig_excepthook
        pool.shutdown()
        host.close()
        host.deleteLater()
        _flush_qt(qapp, rounds=6)


# ---------------------------------------------------------------------------
# 3. Four-Theme WCAG >= 4.5:1 Contrast (Discover + Shelf) & Verification Screenshots
# ---------------------------------------------------------------------------


def _seed_shelf_books(store: EbookStore, tmp_path: Path) -> list[str]:
    book_files: list[Path] = []
    specs = (
        ("星海纪年_离线精校本.txt", "第一章 深空观测站\n" + ("脉冲星导航信标穿越大麦哲伦星云。\n" * 50)),
        ("江南器物考_典藏卷.txt", "第一章 水乡书院考\n" + ("古镇藏书楼在春雨中静立百年。\n" * 50)),
    )
    for fname, body in specs:
        fp = tmp_path / fname
        fp.write_text(body, encoding="utf-8")
        book_files.append(fp)
    ids = import_local_ebooks(book_files, store)
    if ids:
        store.save_progress(ids[0], chapter_index=0, page_index=1, progress_pct=42.0)
        store.set_favorite(ids[0], True)

    # Also register an online partially-cached streaming book so both offline & online shelf states render
    online_doc = BookDocument(
        metadata=BookMetadata(
            title="丝路星图汇编",
            authors=("周明轩",),
            book_id="s18_shelf_online_01",
            category="lishi",
            source_id="src_01",
            source_name="云端书院02",
            source_url=_u("source-01", "books/silu"),
            format_hint="stream",
        ),
        chapters=[
            ChapterNode(index=0, title="第一章 敦煌残卷星表", content_text="河西走廊观测记录。" * 25),
            ChapterNode(index=1, title="第二章 浑天仪考辨", content_text="历法推演详注。" * 25),
        ],
    )
    store.upsert_book(online_doc.metadata, source_type="online", status="reading", total_chapters=12)
    store.save_single_chapter("s18_shelf_online_01", online_doc.chapters[0])
    store.save_progress("s18_shelf_online_01", chapter_index=0, page_index=0, progress_pct=18.0)
    return [*ids, "s18_shelf_online_01"]


@pytest.mark.parametrize("theme_name", list(STUDIO_THEMES))
def test_s18_four_themes_discover_and_shelf_wcag_contrast_and_screenshots(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    theme_name: str,
) -> None:
    app_root = tmp_path / f"studio_{theme_name}"
    dl_root = tmp_path / f"dl_{theme_name}"
    app_root.mkdir(parents=True, exist_ok=True)
    dl_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(window_mod, "app_dir", lambda: app_root)

    store = EbookStore(base_dir=app_root / "ebook_lib")
    _seed_shelf_books(store, tmp_path)
    hub = _HighFreqWaveHub(source_count=10)
    monkeypatch.setattr(page_ebook_mod, "shared_ebook_store", lambda: store)
    monkeypatch.setattr(page_ebook_mod, "EbookHubService", lambda *a, **kw: hub)

    opts = Settings(out_dir=str(dl_root))
    opts.theme = theme_name
    opts.check_updates = opts.health_probe = opts.watch_clipboard = opts.restore_tasks = False
    opts.auto_update_kernel = False

    studio_theme.apply(theme_name, app=qapp, accent="cobalt", reduced_motion=True, motion_feel="reduced")
    win = StudioWindow(opts)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    win.host.set_paused(True)

    spy = _TopLevelPopupSpy(allowed_roots={win})
    qapp.installEventFilter(spy)

    try:
        win.resize(1440, 900)
        win.show()
        win.switch_workspace("ebook", target_page="ebook_discover")
        _flush_qt(qapp, rounds=6)

        page: EbookHubPage = win.page_ebook
        disc: EbookDiscoverSection = page.discover_sec
        disc.load_category("all")
        _wait_until(qapp, lambda: len(disc.result_cards()) == 6, desc=f"{theme_name} discover cards")
        _flush_qt(qapp, rounds=6)

        assert spy.rogue_top_level_popups == []
        cards = disc.result_cards()
        assert len(cards) == 6
        assert all(c.isVisible() for c in cards)

        # 1. Token & rendered pixel WCAG >= 4.5:1 contrast audit on EbookDiscoverSection
        toks = resolved_tokens(theme_name, studio_theme.accent_key)
        assert _contrast_ratio(QColor(toks["text"]), QColor(toks["bg"])) >= 4.5
        assert _contrast_ratio(QColor(toks["text"]), QColor(toks["card"])) >= 4.5
        assert _contrast_ratio(QColor(toks["muted"]), QColor(toks["card"])) >= 4.5
        assert _contrast_ratio(QColor(toks["muted"]), QColor(toks["surface"])) >= 4.5

        for hdr_w in (disc.title_label, disc.cat_caption, disc.src_caption, disc.status_label, disc.search_btn):
            assert hdr_w.isVisible()
            _, _, ratio = _sample_child_contrast(disc, hdr_w, margin=1)
            assert ratio >= 4.5, f"[{theme_name}] discover {hdr_w.objectName() or hdr_w.text()} contrast={ratio:.2f} < 4.5"

        card0 = cards[0]
        for card_child in (card0.title_label, card0.author_label, card0.intro_label, card0.read_btn, card0.cache_btn):
            assert card_child.isVisible()
            _, _, ratio = _sample_child_contrast(card0, card_child, margin=1)
            assert ratio >= 4.5, f"[{theme_name}] catalog card child {card_child.text()!r} contrast={ratio:.2f} < 4.5"

        # Save alabaster & obsidian discover screenshots when requested (or to tmp_path)
        shot_dir_env = os.environ.get("S18_SCREENSHOT_DIR", "").strip()
        shot_dir = Path(shot_dir_env) if shot_dir_env else (tmp_path / "screens")
        shot_dir.mkdir(parents=True, exist_ok=True)
        if theme_name in ("alabaster", "obsidian"):
            disc_shot = shot_dir / f"S18_discover_{theme_name}.png"
            pm = win.grab()
            assert not pm.isNull() and pm.width() == 1440 and pm.height() == 900
            assert pm.save(str(disc_shot), "PNG") is True
            assert disc_shot.is_file() and disc_shot.stat().st_size > 20_000

        # 2. Switch to EbookShelfSection and verify 4-theme WCAG >= 4.5:1 contrast across grid + right inspector
        win.switch_workspace("ebook", target_page="ebook_shelf")
        _flush_qt(qapp, rounds=8)
        shelf: EbookShelfSection = page.shelf_sec
        shelf.refresh_shelf()
        _flush_qt(qapp, rounds=6)

        assert spy.rogue_top_level_popups == []
        assert len(shelf._grid_cards) == 3
        assert shelf.inspector_stack.currentIndex() == 1

        for shelf_w in (
            shelf.title_label,
            shelf.count_badge,
            shelf.drop_bar.hint_label,
            shelf.inspector_title_lbl,
            shelf.inspector_author_lbl,
            shelf.inspector_stats_lbl,
            shelf.toc_hint_lbl,
            shelf.read_btn,
        ):
            assert shelf_w.isVisible()
            _, _, ratio = _sample_child_contrast(shelf, shelf_w, margin=1)
            assert ratio >= 4.5, f"[{theme_name}] shelf widget {shelf_w.text()!r} contrast={ratio:.2f} < 4.5"

        for gcard in shelf._grid_cards.values():
            assert gcard.isVisible()
            for gchild in (gcard.title_label, gcard.author_label, gcard.progress_label):
                _, _, ratio = _sample_child_contrast(gcard, gchild, margin=1)
                assert ratio >= 4.5, f"[{theme_name}] shelf grid card {gchild.text()!r} contrast={ratio:.2f} < 4.5"

        toc_vp = shelf.toc_list.viewport()
        toc_img = toc_vp.grab().toImage()
        _, _, toc_ratio = _sample_region_contrast(toc_img, 4, 2, max(12, toc_img.width() - 8), min(42, toc_img.height() - 4))
        assert toc_ratio >= 4.5, f"[{theme_name}] shelf TOC list contrast={toc_ratio:.2f} < 4.5"

        if theme_name in ("alabaster", "obsidian"):
            shelf_shot = shot_dir / f"S18_shelf_{theme_name}.png"
            pm_shelf = win.grab()
            assert pm_shelf.save(str(shelf_shot), "PNG") is True
            assert shelf_shot.is_file() and shelf_shot.stat().st_size > 20_000
    finally:
        qapp.removeEventFilter(spy)
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp, rounds=6)
        store.close()
        ebook_store_mod._close_all_ebook_stores()
