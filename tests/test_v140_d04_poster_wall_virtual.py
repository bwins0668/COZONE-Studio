"""COZONE Studio v1.4.0 D04 tests: Zero-SQLite delegate paint & native QListView viewport virtualization.

Verifies:
1. ``_CinemaPosterDelegate.paint()`` performs 0 ``sqlite3.connect`` / ``execute`` calls, 0 lock
   acquisitions, and 0 O(N) regex/curated scans across 200+ paint invocations — reading strictly
   from pre-resolved ``META_ROLE`` fields or injected O(1) in-memory cache dicts.
2. ``_CinemaPosterDelegate.paint()`` p95 latency is strictly sub-millisecond (< 1.0 ms).
3. ``CinemaPosterWall`` and ``JavdbCinemaStage`` use native virtualized ``QListView(IconMode)``
   with ``uniformItemSizes() == True`` and native ``verticalScrollBar()`` without full-height
   expansion inside an outer ``QScrollArea``, painting only visible rows across 2,400+ posters.
4. Public signals, click/selection APIs, hover state, ``QMenu(self)`` + ``deleteLater()``,
   0 hardcoded hex literals, ``setToolTip <= 20`` chars, 0 ``FORBIDDEN_DISCLOSURE_RE`` words in
   user-visible copy, and >= 4.5:1 WCAG contrast in ``obsidian`` & ``alabaster``.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from cozone.core import cinema_curated, cinema_metadata
from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.core.cinema_store import CinemaStore
from cozone.core.javdb_models import JavdbCatalogResult, JavdbPageState
from cozone.gui.studio import cinema_poster_wall, javdb_cinema_stage
from cozone.gui.studio.cinema_poster_wall import (
    _CARD_H,
    _CARD_W,
    CinemaPosterWall,
    _AutoHeightPosterListView,
    _CinemaGridModel,
    _CinemaPosterDelegate,
    _PosterCache,
    _PosterPaintMeta,
    _alpha_composite,
    _wcag_contrast_ratio,
    resolve_poster_wall_palette,
)
from cozone.gui.studio.javdb_cinema_stage import JavdbCinemaStage, _JavdbPosterDelegate
from cozone.gui.studio.theme import TOKENS, studio_theme
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(app: QApplication, rounds: int = 5) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _make_item(
    idx: int,
    *,
    title: str | None = None,
    year: str = "2025",
    category: str = "科幻片",
    area: str = "美国",
    remarks: str = "豆瓣8.8 · 4K中字",
    poster_url: str = "",
    latency_ms: int = 160,
    route_count: int = 3,
    vod_id: str | None = None,
) -> CinemaItem:
    routes = tuple(
        PlayRoute(
            name=f"线路{r + 1}",
            source_id=f"src_{r + 1}",
            source_name=f"片源{r + 1}",
            episodes=(PlayEpisode("正片", f"https://cdn{r + 1}.example.invalid/v{idx}.m3u8", 0),),
            quality="4K" if r == 0 else "1080P",
            latency_ms=latency_ms + r * 45,
        )
        for r in range(route_count)
    )
    return CinemaItem(
        key=f"d04_{idx}|{year}",
        title=title or f"星海航线 {idx:04d}",
        source_id="src_1",
        source_name="片源1",
        vod_id=vod_id or f"v{idx:04d}",
        poster_url=poster_url,
        year=year,
        area=area,
        category=category,
        remarks=remarks,
        routes=routes,
    )


def _seed_poster_pix(cache: _PosterCache, url: str, c1: tuple[int, int, int], c2: tuple[int, int, int], label: str) -> None:
    img = QImage(336, 464, QImage.Format_ARGB32)
    grad = QLinearGradient(0, 0, 336, 464)
    grad.setColorAt(0.0, QColor(*c1))
    grad.setColorAt(1.0, QColor(*c2))
    p = QPainter(img)
    p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing, True)
    p.fillRect(img.rect(), grad)
    p.setPen(QColor(255, 255, 255, 42))
    p.drawEllipse(34, 46, 260, 260)
    p.setFont(QFont("Segoe UI", 18, QFont.Bold))
    p.setPen(QColor(248, 250, 252))
    p.drawText(img.rect().adjusted(20, 40, -20, -40), Qt.AlignCenter | Qt.TextWordWrap, label)
    p.end()
    cache.put_image(url, cinema_poster_wall._scale_crop_qimage(img, 168, 232), dpr=1.0)


# ==============================================================================
# 1. Zero SQLite / Lock / O(N) Regex During 200 Delegate paint() Invocations
# ==============================================================================


def test_d04_zero_sqlite_locks_or_regex_during_200_delegate_paints(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio_theme.bootstrap(qapp, "obsidian")

    connect_calls: list[tuple] = []
    execute_calls: list[str] = []
    lock_acquires: list[int] = []
    real_connect = sqlite3.connect

    class _SpyCursor(sqlite3.Cursor):
        def execute(self, sql, *args, **kwargs):
            execute_calls.append(str(sql))
            return super().execute(sql, *args, **kwargs)

        def executemany(self, sql, *args, **kwargs):
            execute_calls.append(str(sql))
            return super().executemany(sql, *args, **kwargs)

    class _SpyConnection(sqlite3.Connection):
        def cursor(self, *args, **kwargs):
            kwargs.setdefault("factory", _SpyCursor)
            return super().cursor(*args, **kwargs)

        def execute(self, sql, *args, **kwargs):
            execute_calls.append(str(sql))
            return super().execute(sql, *args, **kwargs)

        def executemany(self, sql, *args, **kwargs):
            execute_calls.append(str(sql))
            return super().executemany(sql, *args, **kwargs)

        def executescript(self, sql_script):
            execute_calls.append(str(sql_script))
            return super().executescript(sql_script)

    def _spy_connect(*args, **kwargs):
        connect_calls.append(args)
        kwargs.setdefault("factory", _SpyConnection)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _spy_connect)
    store = CinemaStore(tmp_path / "store")
    store.save_cached_metadata("沙丘2", rating="8.4", summary="测试")

    # Replace store._lock with a spy RLock wrapper so any lock acquisition during paint is caught
    real_rlock = threading.RLock()

    class _SpyLock:
        def __enter__(self):
            lock_acquires.append(1)
            real_rlock.acquire()
            return self

        def __exit__(self, exc_type, exc, tb):
            real_rlock.release()
            return False

        def acquire(self, *args, **kwargs):
            lock_acquires.append(1)
            return real_rlock.acquire(*args, **kwargs)

        def release(self):
            return real_rlock.release()

    store._lock = _SpyLock()  # type: ignore[assignment]

    # Build 200 distinct items (most NOT in store._meta_cache, which previously triggered 200 SQLite SELECTs!)
    cache = _PosterCache(disk_dir=None, max_items=256)
    items = [
        _make_item(
            i,
            title=f"未知新片_{i:03d}",
            remarks="" if i % 2 == 0 else "豆瓣8.9 · 4K中字",
            poster_url=f"https://img.example.invalid/p_{i}.png",
        )
        for i in range(200)
    ]
    _seed_poster_pix(cache, items[0].poster_url, (30, 58, 138), (15, 23, 42), "样片")

    injected_ratings = {items[i].key: "9.2" for i in range(0, 200, 4)}
    injected_meta = {items[i].key: {"rating": "8.6"} for i in range(2, 200, 4)}
    injected_progress = {items[i].key: ("第03集 · 已看 64%", 64) for i in range(0, 200, 10)}

    model = _CinemaGridModel()
    model.set_items(items)
    assert isinstance(model.data(model.index(0, 0), _CinemaGridModel.META_ROLE), _PosterPaintMeta)

    # Even if a legacy caller passes a SQLite-touching rating_lookup_fn, paint() MUST NEVER invoke it!
    legacy_lookup_calls: list[str] = []

    def _legacy_sqlite_lookup(it: CinemaItem) -> str:
        legacy_lookup_calls.append(it.key)
        return cinema_metadata.resolve_rating_badge(it.title, remarks=it.remarks, store=store)

    delegate = _CinemaPosterDelegate(
        cache=cache,
        request_poster_fn=lambda _u: None,
        watchlist_keys_fn=lambda: {items[0].key, items[5].key},
        rating_lookup_fn=_legacy_sqlite_lookup,
        rating_cache=injected_ratings,
        meta_cache=injected_meta,
        progress_cache=injected_progress,
    )

    # Forbid resolve_rating_badge, lookup_curated_rating, and badge formatters during paint()!
    def _forbid(name: str):
        def _boom(*_a, **_kw):
            raise AssertionError(f"{name} must never be called inside _CinemaPosterDelegate.paint()")

        return _boom

    monkeypatch.setattr(cinema_metadata, "resolve_rating_badge", _forbid("cinema_metadata.resolve_rating_badge"))
    monkeypatch.setattr(cinema_poster_wall, "resolve_rating_badge", _forbid("cinema_poster_wall.resolve_rating_badge"))
    monkeypatch.setattr(cinema_curated, "lookup_curated_rating", _forbid("lookup_curated_rating"))
    monkeypatch.setattr(cinema_poster_wall, "format_poster_route_badge", _forbid("format_poster_route_badge"))
    monkeypatch.setattr(cinema_poster_wall, "format_poster_bottom_tag", _forbid("format_poster_bottom_tag"))

    # Reset spy counters right before painting 200 cards
    connect_calls.clear()
    execute_calls.clear()
    lock_acquires.clear()

    canvas = QImage(_CARD_W, _CARD_H, QImage.Format_ARGB32)
    canvas.fill(QColor(TOKENS["obsidian"]["bg"]))
    opt = QStyleOptionViewItem()
    opt.rect = QRect(0, 0, _CARD_W, _CARD_H)

    drawn_texts: list[str] = []

    class _SpyPainter(QPainter):
        def drawText(self, *args, **kwargs):  # noqa: N802
            if args and isinstance(args[-1], str):
                drawn_texts.append(args[-1])
            return super().drawText(*args, **kwargs)

    painter = _SpyPainter(canvas)
    try:
        try:
            for row in range(200):
                delegate.paint(painter, opt, model.index(row, 0))
        finally:
            painter.end()

        assert connect_calls == [], f"sqlite3.connect called during paint(): {connect_calls}"
        assert execute_calls == [], f"sqlite3 execute called during paint(): {execute_calls}"
        assert lock_acquires == [], f"store lock acquired during paint(): {len(lock_acquires)}"
        assert legacy_lookup_calls == [], f"legacy rating_lookup_fn called during paint(): {len(legacy_lookup_calls)}"
        assert "★ 9.2" in drawn_texts
        assert "★ 8.6" in drawn_texts
        assert "★ 8.9" in drawn_texts
        assert any("已看 64%" in t for t in drawn_texts)
    finally:
        store.close()


# ==============================================================================
# 2. Sub-Millisecond Delegate paint() p95 Latency Benchmark
# ==============================================================================


def test_d04_delegate_paint_p95_latency_sub_millisecond(qapp: QApplication) -> None:
    studio_theme.bootstrap(qapp, "obsidian")
    cache = _PosterCache(disk_dir=None, max_items=64)
    poster_url = "https://img.example.invalid/bench_poster.png"
    _seed_poster_pix(cache, poster_url, (49, 46, 129), (15, 23, 42), "BENCH")

    items = [
        _make_item(
            i,
            title=f"星际航行 {i:03d}",
            remarks="豆瓣9.1 · 4K蓝光",
            poster_url=poster_url,
            latency_ms=140 + (i % 5) * 20,
        )
        for i in range(220)
    ]
    model = _CinemaGridModel()
    model.set_items(items)
    wl_keys = {items[0].key, items[3].key}
    delegate = _CinemaPosterDelegate(
        cache=cache,
        request_poster_fn=lambda _u: None,
        watchlist_keys_fn=lambda: wl_keys,
        rating_cache={items[i].key: "9.1" for i in range(220)},
        progress_cache={items[0].key: ("第02集 · 已看 50%", 50)},
    )

    canvas = QImage(_CARD_W, _CARD_H, QImage.Format_ARGB32)
    canvas.fill(QColor(TOKENS["obsidian"]["bg"]))
    opt = QStyleOptionViewItem()
    opt.rect = QRect(0, 0, _CARD_W, _CARD_H)

    painter = QPainter(canvas)
    try:
        # Warm font/glyph rasterizer cache (20 cards)
        for row in range(20):
            delegate.paint(painter, opt, model.index(row, 0))

        # Measure 200 distinct delegate paint() invocations
        samples_ms: list[float] = []
        for row in range(20, 220):
            idx = model.index(row, 0)
            t0 = time.perf_counter()
            delegate.paint(painter, opt, idx)
            samples_ms.append((time.perf_counter() - t0) * 1000.0)
    finally:
        painter.end()

    samples_ms.sort()
    p50_ms = samples_ms[len(samples_ms) // 2]
    p95_ms = samples_ms[int(len(samples_ms) * 0.95)]
    assert p95_ms < 1.0, f"Delegate paint() p95 latency {p95_ms:.3f}ms >= 1.0ms (p50={p50_ms:.3f}ms)"


# ==============================================================================
# 3. Native QListView Viewport Virtualization for 2,400+ Posters (Wall & Stage)
# ==============================================================================


def test_d04_cinema_poster_wall_native_virtualization_2400_posters(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio_theme.bootstrap(qapp, "obsidian")
    host = QWidget()
    host.resize(1260, 830)
    lay = QVBoxLayout(host)
    lay.setContentsMargins(0, 0, 0, 0)

    cache = _PosterCache(disk_dir=None, max_items=64)
    model = _CinemaGridModel(host)
    wall = CinemaPosterWall(host)
    assert CinemaPosterWall is _AutoHeightPosterListView
    assert isinstance(wall, QListView)
    assert wall.viewMode() == QListView.IconMode
    assert wall.uniformItemSizes() is True
    assert wall.verticalScrollBarPolicy() == Qt.ScrollBarAsNeeded
    assert wall.sizePolicy().verticalPolicy() == QSizePolicy.Expanding
    assert host.findChildren(QScrollArea) == []

    painted_rows: list[int] = []

    class _CountingDelegate(_CinemaPosterDelegate):
        def paint(self, painter: QPainter, option, index) -> None:  # noqa: N802
            painted_rows.append(index.row())
            super().paint(painter, option, index)

    delegate = _CountingDelegate(cache, lambda _u: None, lambda: set(), wall)
    wall.setModel(model)
    wall.setItemDelegate(delegate)
    lay.addWidget(wall, 1)

    t0 = time.perf_counter()
    items = [_make_item(i, title=f"虚空编年史 {i:04d}", route_count=2) for i in range(2400)]
    model.set_items(items)
    ingest_ms = (time.perf_counter() - t0) * 1000.0
    assert ingest_ms < 1500.0, f"2400-item model load took {ingest_ms:.1f}ms"

    try:
        host.show()
        _flush_qt(qapp)

        # Must NOT expand to full 2400-card height (~120,000px); viewport stays <= host height!
        assert wall.height() <= 830
        assert wall.viewport().height() <= 830
        assert wall.maximumHeight() > 100_000
        sb = wall.verticalScrollBar()
        assert sb.maximum() > 50_000, f"Expected virtualized scroll range for 2400 cards, got {sb.maximum()}"

        # Calling sync_height() must never lock setFixedHeight(rows * cell_h)
        wall.sync_height()
        assert wall.maximumHeight() > 100_000
        assert wall.height() <= 830

        # Render top frame: ONLY visible rows (~18-24) are painted, NOT 2,400!
        painted_rows.clear()
        top_pix = wall.grab()
        assert not top_pix.isNull()
        top_painted = set(painted_rows)
        assert 1 <= len(top_painted) <= 48, f"Expected O(visible) paints at top, got {len(top_painted)}"
        assert 0 in top_painted
        assert 2399 not in top_painted

        # Scroll to middle (~1200) and render: paints only rows around middle!
        sb.setValue(sb.maximum() // 2)
        _flush_qt(qapp)
        painted_rows.clear()
        mid_pix = wall.grab()
        assert not mid_pix.isNull()
        mid_painted = set(painted_rows)
        assert 1 <= len(mid_painted) <= 48, f"Expected O(visible) paints at mid, got {len(mid_painted)}"
        assert 0 not in mid_painted
        assert 2399 not in mid_painted

        # Scroll to bottom and render: row 2399 is painted, row 0 is NOT!
        sb.setValue(sb.maximum())
        _flush_qt(qapp)
        painted_rows.clear()
        bot_pix = wall.grab()
        assert not bot_pix.isNull()
        bot_painted = set(painted_rows)
        assert 1 <= len(bot_painted) <= 48, f"Expected O(visible) paints at bottom, got {len(bot_painted)}"
        assert 2399 in bot_painted
        assert 0 not in bot_painted

        # Public click / selection / context menu contract intact, QMenu calls deleteLater()
        clicked_rows: list[int] = []
        wall.clicked.connect(lambda idx: clicked_rows.append(idx.row()))
        wall.setCurrentIndex(model.index(2399, 0))
        assert wall.currentIndex().row() == 2399

        deleted_menus: list[QMenu] = []
        seen_actions: list[str] = []

        class _SpyMenu(QMenu):
            def exec(self, *args, **kwargs):  # noqa: A003
                seen_actions.extend(a.text() for a in self.actions() if not a.isSeparator())
                return None

            def deleteLater(self) -> None:  # noqa: N802
                deleted_menus.append(self)
                super().deleteLater()

        monkeypatch.setattr(cinema_poster_wall, "QMenu", _SpyMenu)
        wall.exec_context_menu(QPoint(10, 10), [("播放", lambda: None), ("---", None), ("复制片名", lambda: None)])
        assert len(deleted_menus) == 1
        assert seen_actions == ["播放", "复制片名"]
    finally:
        wall.shutdown()
        host.close()
        host.deleteLater()
        _flush_qt(qapp)


def test_d04_javdb_cinema_stage_native_virtualized_listview_zero_scrollarea_and_qmenu(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio_theme.bootstrap(qapp, "obsidian")
    stage = JavdbCinemaStage()
    stage.resize(1260, 830)
    stage.show()
    _flush_qt(qapp)

    try:
        # Zero outer QScrollArea wrapping the poster grid!
        assert stage.findChildren(QScrollArea) == []
        assert not isinstance(stage._scroll, QScrollArea)
        assert isinstance(stage.grid_view, QListView)
        assert stage.grid_view.parentWidget() is stage._grid_page
        assert stage.grid_view.viewMode() == QListView.IconMode
        assert stage.grid_view.uniformItemSizes() is True
        assert stage.grid_view.verticalScrollBarPolicy() == Qt.ScrollBarAsNeeded
        assert stage.grid_view.sizePolicy().verticalPolicy() == QSizePolicy.Expanding
        assert isinstance(stage.grid_delegate, _JavdbPosterDelegate)

        # Load 2,100 items: stage grid stays bounded at viewport height & virtualizes paints!
        items = tuple(
            CinemaItem(
                key=f"p:{i:04d}",
                title=f"SAMPLE-{i:04d} 观测记录",
                source_id="portal",
                source_name="影库",
                vod_id=f"m{i:04d}",
                remarks="★ 4.6分" if i % 2 == 0 else "2026-06-01",
                detail_url=f"https://example.invalid/v/m{i:04d}",
            )
            for i in range(2100)
        )
        ok = stage.apply_catalog_result(
            JavdbCatalogResult(state=JavdbPageState.OK, items=items, has_next_page=True),
            page=1,
        )
        assert ok is True
        _flush_qt(qapp)

        assert stage.grid_model.rowCount() == 2100
        assert stage.grid_view.height() <= 830
        assert stage.grid_view.viewport().height() <= 830
        assert stage.grid_view.maximumHeight() > 100_000
        sb = stage.grid_view.verticalScrollBar()
        assert sb.maximum() > 40_000

        # Ensure visible scrolls natively via QListView without any QScrollArea
        assert stage.ensure_visible("m2099") is True
        _flush_qt(qapp)
        assert sb.value() > 40_000

        # Context menu QMenu(self) calls deleteLater() and has 0 FORBIDDEN_DISCLOSURE_RE hits
        seen_actions: list[str] = []
        deleted_menus: list[QMenu] = []

        class _SpyStageMenu(QMenu):
            def exec(self, *args, **kwargs):  # noqa: A003
                seen_actions.extend(a.text() for a in self.actions() if not a.isSeparator())
                return None

            def deleteLater(self) -> None:  # noqa: N802
                deleted_menus.append(self)
                super().deleteLater()

        monkeypatch.setattr(javdb_cinema_stage, "QMenu", _SpyStageMenu)
        r_last = stage.grid_view.visualRect(stage.grid_model.index(2099, 0))
        stage._on_grid_context_menu(r_last.center())
        assert len(deleted_menus) == 1
        assert seen_actions == ["查看详情", "复制片名"]
        for act_txt in seen_actions:
            assert not FORBIDDEN_DISCLOSURE_RE.search(act_txt)

        # Zero FORBIDDEN_DISCLOSURE_RE hits across all user-visible widgets in JavdbCinemaStage
        for w in stage.findChildren(QWidget):
            if isinstance(w, (QLabel, QPushButton, QCheckBox, QLineEdit)):
                for val in (w.text(), w.toolTip(), w.accessibleName(), getattr(w, "placeholderText", lambda: "")()):
                    assert not FORBIDDEN_DISCLOSURE_RE.search(val or ""), (
                        f"Disclosure leak on {w.objectName()}: {val!r}"
                    )
    finally:
        stage.shutdown()
        stage.close()
        stage.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 4. Static Hygiene (0 Hex, QMenu.deleteLater, Tooltips <= 20, UTF-8 LF)
#    & Dual-Theme 1260x830 Offscreen Screenshots + >= 4.5:1 WCAG Contrast
# ==============================================================================


def test_d04_static_guards_hex_qmenu_tooltips_and_utf8_lf() -> None:
    targets = [
        _REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_poster_wall.py",
        _REPO_ROOT / "cozone" / "gui" / "studio" / "javdb_cinema_stage.py",
    ]
    for fp in targets:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {fp.name}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {fp.name}"
        src = raw.decode("utf-8")
        assert _HEX_LITERAL_RE.findall(src) == [], f"Hardcoded #hex color found in {fp.name}"

        tree = ast.parse(src)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setToolTip"
                and node.args
                and isinstance(node.args[-1], ast.Constant)
                and isinstance(node.args[-1].value, str)
            ):
                tip = node.args[-1].value
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"{fp.name}:L{node.lineno} tooltip > 20 chars: {tip!r}"

            # Every function creating QMenu(self) must call deleteLater()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                creates_qmenu = any(
                    isinstance(sub, ast.Call)
                    and (
                        (isinstance(sub.func, ast.Name) and sub.func.id == "QMenu")
                        or (isinstance(sub.func, ast.Attribute) and sub.func.attr == "QMenu")
                    )
                    for sub in ast.walk(node)
                )
                if creates_qmenu:
                    has_delete_later = any(
                        isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "deleteLater"
                        for sub in ast.walk(node)
                    )
                    assert has_delete_later, f"{fp.name}:{node.name} creates QMenu without deleteLater()"

    # javdb_cinema_stage.py must not import or instantiate QScrollArea
    stage_src = (_REPO_ROOT / "cozone" / "gui" / "studio" / "javdb_cinema_stage.py").read_text(encoding="utf-8")
    assert "QScrollArea" not in stage_src

    # cinema_poster_wall.py must have zero FORBIDDEN_DISCLOSURE_RE hits
    wall_src = (_REPO_ROOT / "cozone" / "gui" / "studio" / "cinema_poster_wall.py").read_text(encoding="utf-8")
    assert FORBIDDEN_DISCLOSURE_RE.findall(wall_src) == []


def test_d04_obsidian_alabaster_wcag_and_1260x830_screenshots(
    qapp: QApplication, tmp_path: Path
) -> None:
    prev_theme = studio_theme.preference or studio_theme.name
    host = QWidget()
    host.resize(1260, 830)
    lay = QVBoxLayout(host)
    lay.setContentsMargins(18, 16, 18, 16)
    lay.setSpacing(10)

    header = QLabel("影院海报墙 · 原生虚拟滚动（2,000+ 影片）", host)
    header.setTextFormat(Qt.PlainText)
    hf = QFont(header.font())
    hf.setPointSize(15)
    hf.setBold(True)
    header.setFont(hf)
    lay.addWidget(header)

    cache = _PosterCache(disk_dir=None, max_items=128)
    samples = [
        ("沙丘2", "2024", "科幻片", "美国", "豆瓣8.3 · 4K蓝光", 145, 5, (49, 46, 129), (9, 13, 22)),
        ("星际穿越", "2014", "科幻片", "美国", "豆瓣9.4 · 4K原盘", 120, 12, (30, 58, 138), (15, 23, 42)),
        ("繁花", "2024", "国产剧", "中国大陆", "豆瓣8.7 · 共30集", 160, 6, (124, 45, 18), (28, 25, 23)),
        ("三体", "2023", "国产剧", "中国大陆", "豆瓣8.7 · 全30集", 165, 8, (20, 83, 45), (5, 46, 22)),
        ("奥本海默", "2023", "剧情片", "美国", "豆瓣8.8 · 4K中字", 190, 7, (63, 63, 70), (24, 24, 27)),
        ("漫长的季节", "2023", "悬疑剧", "中国大陆", "豆瓣9.4 · 全12集", 155, 9, (30, 41, 59), (15, 23, 42)),
        ("葬送的芙莉莲", "2024", "动漫", "日本", "豆瓣9.1 · 全28集", 132, 6, (17, 94, 89), (4, 47, 46)),
        ("山花烂漫时", "2024", "国产剧", "中国大陆", "豆瓣9.6 · 全23集", 150, 5, (131, 24, 67), (50, 10, 26)),
        ("好东西", "2024", "喜剧片", "中国大陆", "豆瓣9.1 · 4K中字", 172, 4, (113, 63, 18), (38, 20, 8)),
        ("盗梦空间", "2010", "科幻片", "美国", "豆瓣9.4 · 4K蓝光", 128, 10, (15, 23, 42), (3, 7, 18)),
        ("肖申克的救赎", "1994", "剧情片", "美国", "豆瓣9.7 · 4K原盘", 118, 11, (55, 48, 163), (17, 24, 39)),
        ("千与千寻", "2001", "动漫", "日本", "豆瓣9.4 · 4K修复", 142, 7, (6, 95, 70), (6, 42, 32)),
    ]

    items: list[CinemaItem] = []
    for i in range(2000):
        name, yr, cat, area, rem, lat, rcnt, c1, c2 = samples[i % len(samples)]
        url = f"https://img.example.invalid/d04_poster_{i % len(samples)}.png"
        if i < len(samples):
            _seed_poster_pix(cache, url, c1, c2, name)
        title = name if i < len(samples) else f"{name} · 典藏 #{i + 1}"
        items.append(
            _make_item(
                i,
                title=title,
                year=yr,
                category=cat,
                area=area,
                remarks=rem,
                poster_url=url,
                latency_ms=lat,
                route_count=rcnt,
            )
        )

    model = _CinemaGridModel(host)
    model.set_items(items)
    wall = CinemaPosterWall(host)
    wall.setModel(model)
    delegate = _CinemaPosterDelegate(
        cache=cache,
        request_poster_fn=lambda _u: None,
        watchlist_keys_fn=lambda: {items[0].key, items[2].key, items[6].key},
        parent=wall,
        progress_cache={
            items[2].key: ("第03集 · 已看 64%", 64),
            items[3].key: ("第04集 · 已看 92%", 92),
        },
    )
    delegate.set_forced_hover_row(1)
    wall.setItemDelegate(delegate)
    lay.addWidget(wall, 1)

    screen_dir = Path(os.environ.get("COZONE_D04_SCREEN_DIR") or (tmp_path / "screens"))
    screen_dir.mkdir(parents=True, exist_ok=True)

    try:
        for th_name in ("obsidian", "alabaster"):
            studio_theme.apply(th_name, app=qapp)
            pal = resolve_poster_wall_palette(th_name)
            bg = QColor(TOKENS[th_name]["bg"])
            surface = QColor(TOKENS[th_name]["surface"])
            host.setStyleSheet(f"QWidget {{ background: {bg.name()}; color: {pal['title_fg'].name()}; }}")
            header.setStyleSheet(f"color: {pal['title_fg'].name()}; background: transparent;")
            wall.setStyleSheet("QListView { background: transparent; border: none; }")
            wall.apply_theme()

            # Verify >= 4.5:1 WCAG contrast on obsidian & alabaster
            assert _wcag_contrast_ratio(pal["title_fg"], bg) >= 4.5
            assert _wcag_contrast_ratio(pal["subtitle_fg"], bg) >= 4.5
            for backdrop in (QColor(0, 0, 0), QColor(255, 255, 255), bg, surface):
                assert _wcag_contrast_ratio(pal["badge_fg"], _alpha_composite(pal["badge_bg"], backdrop)) >= 4.5
                assert _wcag_contrast_ratio(pal["rating_fg"], _alpha_composite(pal["rating_bg"], backdrop)) >= 4.5
                assert _wcag_contrast_ratio(pal["rating_fg_high"], _alpha_composite(pal["rating_bg_high"], backdrop)) >= 4.5
                assert _wcag_contrast_ratio(pal["resume_fg"], _alpha_composite(pal["resume_bg"], backdrop)) >= 4.5
                assert _wcag_contrast_ratio(pal["tag_fg"], _alpha_composite(pal["tag_bg"], backdrop)) >= 4.5

            host.resize(1260, 830)
            host.show()
            wall.viewport().update()
            _flush_qt(qapp)

            pix = host.grab()
            assert not pix.isNull()
            assert pix.width() == 1260 and pix.height() == 830
            out_fp = screen_dir / f"D04_poster_wall_{th_name}.png"
            assert pix.save(str(out_fp), "PNG") is True
            assert out_fp.is_file() and out_fp.stat().st_size > 15_000
    finally:
        studio_theme.apply(prev_theme, app=qapp)
        wall.shutdown()
        host.close()
        host.deleteLater()
        _flush_qt(qapp)
