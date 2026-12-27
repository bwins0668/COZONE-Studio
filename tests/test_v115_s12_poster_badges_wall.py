"""COZONE Studio v1.1.5 S12 tests: Poster corner badge dedup, viewport-clipped repaints & sources filter ergonomics."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QRect, QSize, Qt
from PySide6.QtGui import QColor, QImage, QKeyEvent, QPainter, QRegion
from PySide6.QtWidgets import (
    QApplication,
    QListView,
    QPushButton,
    QScrollArea,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from cozone.core.cinema_models import CinemaItem, CinemaSource, PlayEpisode, PlayRoute
from cozone.core.cinema_sources import CinemaSourceStore
from cozone.gui.studio import cinema_poster_wall, cinema_sources_dialog
from cozone.gui.studio.cinema_poster_wall import (
    _CARD_H,
    _CARD_W,
    _AutoHeightPosterListView,
    _CinemaGridModel,
    _CinemaPosterDelegate,
    _PosterCache,
    _alpha_composite,
    _ensure_wcag_contrast,
    _relative_luminance,
    _wcag_contrast_ratio,
    format_poster_bottom_tag,
    format_poster_route_badge,
)
from cozone.gui.studio.cinema_sources_dialog import (
    CinemaSourcesPanel,
    resolve_sources_panel_palette,
)
from cozone.gui.studio.theme import STUDIO_THEMES, TOKENS, studio_theme


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 4) -> None:
    for _ in range(rounds):
        qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, *, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.015)
    qapp.processEvents()
    return bool(predicate())


def _make_item(
    idx: int,
    *,
    title: str = "",
    category: str = "电影",
    year: str = "",
    remarks: str = "",
    area: str = "",
    playable_routes: int = 0,
    quality: str = "4K",
    poster_url: str = "",
) -> CinemaItem:
    routes: tuple[PlayRoute, ...] = ()
    if playable_routes > 0:
        routes = tuple(
            PlayRoute(
                name=f"线路{r + 1}",
                source_id=f"src_{r + 1}",
                source_name=f"片源{r + 1}",
                episodes=(PlayEpisode("正片", f"https://cdn.example.org/{idx}_{r}.m3u8", 0),),
                quality=quality if r == 0 else "1080P",
            )
            for r in range(playable_routes)
        )
    return CinemaItem(
        key=f"s12_{idx}|{year or 'na'}",
        title=title or f"示例影片 {idx}",
        source_id="src_cat",
        source_name="片单站",
        poster_url=poster_url,
        year=year,
        area=area,
        category=category,
        remarks=remarks,
        routes=routes,
    )


# ==============================================================================
# 1. Duplicate Corner Badge Deduplication (`format_poster_bottom_tag` + Paint)
# ==============================================================================


def test_format_poster_bottom_tag_deduplicates_category_and_picks_non_overlapping_meta() -> None:
    # Defect case: catalog movie with only category="电影" -> top="电影", bottom MUST be "" (no duplicate pill!)
    bare_movie = _make_item(1, category="电影")
    top_bare = format_poster_route_badge(bare_movie)
    assert top_bare == "电影"
    assert format_poster_bottom_tag(bare_movie, top_bare) == ""
    assert format_poster_bottom_tag(bare_movie) == ""

    # Movie with year only -> bottom shows "2025", NEVER "2025 · 电影"
    yr_movie = _make_item(2, category="电影", year="2025")
    assert format_poster_route_badge(yr_movie) == "电影"
    assert format_poster_bottom_tag(yr_movie, "电影") == "2025"

    # Movie with year + quality + area -> bottom picks non-overlapping year + short quality badge
    rich_movie = _make_item(3, category="电影", year="2025", remarks="HD1080P中字", area="美国 / 英国")
    assert format_poster_bottom_tag(rich_movie, "电影") == "2025 · 1080P"

    # Movie without year, with 4K remarks + area -> bottom picks "4K · 日本"
    q_area_movie = _make_item(4, category="电影", remarks="4K超清", area="日本")
    assert format_poster_bottom_tag(q_area_movie, "电影") == "4K · 日本"

    # Movie with area only (multi-region) -> clean primary region without repeating "电影"
    area_movie = _make_item(5, category="电影", area="中国香港 / 美国")
    assert format_poster_bottom_tag(area_movie, "电影") == "中国香港"

    # Top badge contains category as substring ("精选电影" contains "电影") -> category skipped!
    assert format_poster_bottom_tag(bare_movie, "精选电影") == ""
    assert format_poster_bottom_tag(yr_movie, "精选电影") == "2025"

    # Remarks-only card where top badge is "4K" -> quality "4K" is NOT repeated in bottom tag
    q_only = _make_item(6, category="", remarks="4K")
    assert format_poster_route_badge(q_only) == "4K"
    assert format_poster_bottom_tag(q_only, "4K") == ""

    # Remarks-only "HD" card -> synonym "高清" skipped, falls back to non-overlapping area "英国"
    hd_card = _make_item(7, category="", remarks="HD", area="英国")
    assert format_poster_route_badge(hd_card) == "HD"
    assert format_poster_bottom_tag(hd_card, "HD") == "英国"

    # Playable movie with routes: top is "4K · 6条线路", does NOT contain "电影" -> bottom keeps "2024 · 电影"
    playable_movie = _make_item(8, category="电影", year="2024", remarks="4K", area="美国", playable_routes=6)
    top_play = format_poster_route_badge(playable_movie)
    assert top_play == "4K · 6条线路"
    assert format_poster_bottom_tag(playable_movie, top_play) == "2024 · 电影"


def test_delegate_paint_never_draws_duplicate_movie_badge(qapp: QApplication) -> None:
    studio_theme.bootstrap(qapp, "obsidian")
    cache = _PosterCache(disk_dir=None, max_items=16)
    items = [
        _make_item(1, title="荒野机器人", category="电影"),
        _make_item(2, title="沙丘2", category="电影", year="2025", remarks="4K中字", area="美国"),
        _make_item(3, title="星际穿越", category="电影", year="2014", playable_routes=6, quality="4K"),
    ]
    model = _CinemaGridModel()
    model.set_items(items)
    delegate = _CinemaPosterDelegate(cache, lambda _u: None, lambda: set())

    class _SpyPainter(QPainter):
        def __init__(self, device) -> None:
            super().__init__(device)
            self.drawn: list[tuple[QRect, str]] = []

        def drawText(self, *args, **kwargs):  # noqa: N802
            if args:
                text_arg = args[-1]
                rect_arg = args[0]
                if isinstance(text_arg, str) and hasattr(rect_arg, "toRect"):
                    self.drawn.append((rect_arg.toRect(), text_arg))
                elif isinstance(text_arg, str) and isinstance(rect_arg, QRect):
                    self.drawn.append((rect_arg, text_arg))
            return super().drawText(*args, **kwargs)

    def _paint_and_collect(row: int) -> list[tuple[QRect, str]]:
        canvas = QImage(_CARD_W, _CARD_H, QImage.Format_ARGB32)
        canvas.fill(QColor(TOKENS["obsidian"]["bg"]))
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, _CARD_W, _CARD_H)
        sp = _SpyPainter(canvas)
        try:
            delegate.paint(sp, opt, model.index(row, 0))
        finally:
            sp.end()
        return sp.drawn

    # Card 0: bare catalog movie -> "电影" drawn ONCE (top-left only), zero bottom-right pill!
    drawn0 = _paint_and_collect(0)
    movie_draws0 = [r for r, t in drawn0 if "电影" in t]
    assert len(movie_draws0) == 1
    assert movie_draws0[0].top() < 60
    bottom_corner_draws0 = [t for r, t in drawn0 if 160 <= r.top() <= 238 and r.left() >= 40]
    assert bottom_corner_draws0 == []

    # Card 1: catalog movie with year+4K -> top-left "电影", bottom-right "2025 · 4K" (zero duplicate "电影")
    drawn1 = _paint_and_collect(1)
    assert sum(1 for _r, t in drawn1 if "电影" in t) == 1
    assert any(t == "2025 · 4K" and r.top() >= 180 for r, t in drawn1)

    # Card 2: playable 6-route 4K movie -> top-left "4K · 6条线路", bottom-right "2014 · 电影"
    drawn2 = _paint_and_collect(2)
    assert any("4K" in t and "6条线路" in t and r.top() < 60 for r, t in drawn2)
    assert any(t == "2014 · 电影" and r.top() >= 180 for r, t in drawn2)


# ==============================================================================
# 2. Viewport-Clipped Poster Repaints & Slimmed WCAG Aliases
# ==============================================================================


def test_poster_wall_repaints_only_rows_intersecting_visible_viewport(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    sa = QScrollArea()
    sa.setWidgetResizable(True)
    sa.resize(620, 420)
    inner = QWidget()
    lay = QVBoxLayout(inner)
    lay.setContentsMargins(0, 0, 0, 0)

    cache = _PosterCache(disk_dir=None, max_items=64)
    model = _CinemaGridModel(inner)
    wall = _AutoHeightPosterListView(inner)
    wall.setViewMode(QListView.IconMode)
    wall.setResizeMode(QListView.Adjust)
    wall.setMovement(QListView.Static)
    wall.setUniformItemSizes(True)
    wall.setGridSize(QSize(_CARD_W + 6, _CARD_H + 6))
    wall.setModel(model)
    delegate = _CinemaPosterDelegate(cache, lambda _u: None, lambda: set(), wall)
    wall.setItemDelegate(delegate)
    lay.addWidget(wall)
    sa.setWidget(inner)

    items = [
        _make_item(i, title=f"海报{i}", poster_url=f"https://img.example.test/p_{i}.jpg")
        for i in range(36)
    ]
    model.set_items(items)
    wall.sync_height()
    sa.show()
    _flush_qt(qapp)

    try:
        vis_rect = wall.visible_viewport_rect()
        assert vis_rect.isValid() and not vis_rect.isEmpty()
        assert vis_rect.height() <= 430
        # v1.4.0 D04: native virtualized QListView keeps bounded viewport height with internal scroll range
        assert wall.viewport().height() <= 800
        assert wall.verticalScrollBar().maximum() > 1000

        vis_rows = wall.visible_row_indices()
        assert 0 in vis_rows
        assert 35 not in vis_rows

        vp = wall.viewport()
        real_update = vp.update
        update_args: list[object] = []

        def _spy_update(*args):
            update_args.append(args)
            return real_update(*args)

        monkeypatch.setattr(vp, "update", _spy_update)

        # Off-screen poster load (row 35) MUST NOT schedule any viewport repaint!
        update_args.clear()
        model.notify_urls_loaded({items[35].poster_url})
        assert update_args == [], f"Off-viewport row triggered vp.update: {update_args}"

        # Visible poster load (row 0) MUST schedule a targeted viewport repaint intersecting row 0!
        update_args.clear()
        model.notify_urls_loaded({items[0].poster_url})
        assert len(update_args) == 1
        arg0 = update_args[0][0]
        assert isinstance(arg0, (QRect, QRegion))
        row0_rect = wall.visualRect(model.index(0, 0))
        if isinstance(arg0, QRect):
            assert arg0.intersects(row0_rect)
        else:
            assert arg0.intersects(row0_rect)

        # Multi-row batch containing both visible & offscreen rows repaints ONLY intersecting rows
        update_args.clear()
        repainted = wall.repaint_visible_rows([0, 1, 34, 35])
        assert 0 in repainted
        assert 34 not in repainted and 35 not in repainted
        assert len(update_args) == 1

        # Scroll down to bottom: now row 35 IS visible and row 0 is NOT!
        sb = wall.verticalScrollBar()
        sb.setValue(sb.maximum())
        _flush_qt(qapp)
        update_args.clear()
        repainted_bottom = wall.repaint_visible_rows([0, 35])
        assert repainted_bottom == [35]
        assert len(update_args) == 1
    finally:
        wall.shutdown()
        sa.close()
        sa.deleteLater()
        _flush_qt(qapp)


def test_wcag_helper_aliases_fallback_and_theme_delegation(monkeypatch: pytest.MonkeyPatch) -> None:
    # Module aliases exist and compute accurate WCAG ratios with alpha compositing
    assert abs(_relative_luminance(QColor(0, 0, 0)) - 0.0) < 1e-6
    assert abs(_relative_luminance(QColor(255, 255, 255)) - 1.0) < 1e-6
    assert abs(_wcag_contrast_ratio(QColor(255, 255, 255), QColor(0, 0, 0)) - 21.0) < 0.01

    semi_dark = QColor(10, 10, 12, 232)
    comp = _alpha_composite(semi_dark, QColor(255, 255, 255))
    assert comp.alpha() == 255 and comp.red() < 50

    fixed = _ensure_wcag_contrast(QColor(110, 110, 120), (QColor(255, 255, 255), QColor(244, 244, 245)))
    assert _wcag_contrast_ratio(fixed, QColor(255, 255, 255)) >= 4.5
    assert _wcag_contrast_ratio(fixed, QColor(244, 244, 245)) >= 4.5

    # Verify delegation path when studio.theme exports canonical WCAG helpers
    calls: list[str] = []

    def _fake_lum(c):
        calls.append("lum")
        qc = c if isinstance(c, QColor) else QColor(c)
        return 1.0 if qc.red() > 128 else 0.0

    def _fake_ratio(fg, bg):
        calls.append("ratio")
        return 21.0 if fg != bg else 1.0

    def _fake_ensure(fg, bgs, *, min_ratio=4.5):
        calls.append("ensure")
        return QColor(255, 255, 255)

    monkeypatch.setattr(cinema_poster_wall, "_theme_relative_luminance", _fake_lum)
    monkeypatch.setattr(cinema_poster_wall, "_theme_wcag_contrast_ratio", _fake_ratio)
    monkeypatch.setattr(cinema_poster_wall, "_theme_ensure_wcag_contrast", _fake_ensure)

    assert _relative_luminance(QColor(255, 255, 255)) == 1.0
    assert _wcag_contrast_ratio(QColor(255, 255, 255), QColor(0, 0, 0)) == 21.0
    ens = _ensure_wcag_contrast(QColor(100, 100, 100), (QColor(0, 0, 0),))
    assert ens == QColor(255, 255, 255)
    assert {"lum", "ratio", "ensure"}.issubset(set(calls))


# ==============================================================================
# 3. CinemaSourcesPanel Quick Keyword & Status Filter Ergonomics + 4-Theme WCAG
# ==============================================================================


def test_sources_panel_keyword_status_filters_and_4theme_wcag(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prev_theme = studio_theme.preference or studio_theme.name
    seed_sources = [
        CinemaSource("cat_douban", "精选片单站", "rrdynb_catalog", "https://cat.example.org/list", enabled=True, role="catalog", note="热播目录"),
        CinemaSource("vod_xml_fast", "量子XML快线", "maccms_xml", "https://xml.lzzy.example.org/api/at/xml/", enabled=True, role="resolver", note="高速直连"),
        CinemaSource("vod_json_fast", "非凡JSON线", "maccms_json", "https://ffzy.example.org/api.php/provide/vod/", enabled=True, role="resolver", note="稳定清晰"),
        CinemaSource("vod_slow", "海外慢速线", "maccms_json", "https://slow.example.org/api.php/provide/vod/", enabled=True, role="resolver", note="备用线路"),
        CinemaSource("vod_dead", "超时故障线", "maccms_json", "https://dead.example.org/api.php/provide/vod/", enabled=True, role="resolver", note="待修复"),
    ]
    CinemaSourceStore(tmp_path).save(seed_sources)
    (tmp_path / "cinema_health.json").write_text(
        json.dumps({"vod_json_fast": {"ewma_ms": 480.0, "ok_cnt": 5, "fail_cnt": 0, "updated_at": time.time()}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cinema_sources_dialog, "app_dir", lambda: tmp_path)
    lat_map = {
        "vod_xml_fast": (True, 180, "XML 正常"),
        "vod_slow": (True, 1680, "可用偏慢"),
        "vod_dead": (False, 8000, "连接超时"),
    }
    monkeypatch.setattr(cinema_sources_dialog, "probe_cinema_source", lambda src, **_kw: lat_map[src.id])

    panel = CinemaSourcesPanel(None)
    try:
        panel.resize(980, 580)
        panel.show()
        _flush_qt(qapp)

        # Quick keyword filter ergonomics checks
        assert panel.filter_edit.placeholderText() == ""
        assert bool(panel.filter_edit.accessibleName().strip())
        assert panel.filter_edit.isClearButtonEnabled() is True
        assert panel.reset_filter_btn.isHidden() is True
        assert panel.empty_filter_lbl.isHidden() is True

        for sid in ("vod_xml_fast", "vod_slow", "vod_dead"):
            panel._probe_one(sid)
        assert _wait_until(qapp, lambda: len(panel._probe_records) == 3)

        # Live status pill counts reflect actual states
        counts = panel.health_filter_counts()
        assert counts == {"all": 5, "fast": 2, "available": 3, "cooldown": 1}
        assert "(2)" in panel._health_filter_btns["fast"].text()
        assert "(1)" in panel._health_filter_btns["cooldown"].text()

        # Keyword filter matches protocol, endpoint, name & multi-token queries case-insensitively
        panel.set_keyword_filter("xml")
        assert [panel.table.item(r, 1).text() for r in range(panel.table.rowCount())] == ["量子XML快线"]
        assert panel.reset_filter_btn.isHidden() is False
        assert "显示 1/5 源" in panel.summary_lbl.text()

        panel.set_keyword_filter("ffzy 稳定")
        assert [panel.table.item(r, 1).text() for r in range(panel.table.rowCount())] == ["非凡JSON线"]

        # Non-matching keyword surfaces inline empty-filter hint; Escape clears filter cleanly!
        panel.set_keyword_filter("不存在的关键词xyz")
        assert panel.table.rowCount() == 0
        assert panel.empty_filter_lbl.isHidden() is False

        esc_ev = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        QApplication.sendEvent(panel.filter_edit, esc_ev)
        _flush_qt(qapp)
        assert panel.keyword_filter() == ""
        assert panel.table.rowCount() == 5
        assert panel.empty_filter_lbl.isHidden() is True
        assert panel.reset_filter_btn.isHidden() is True

        # Combined role + health + keyword filtering & one-click reset_filters()
        panel.set_role_filter("vod")
        panel.set_health_filter("fast")
        assert {panel.table.item(r, 1).text() for r in range(panel.table.rowCount())} == {"量子XML快线", "非凡JSON线"}
        assert panel.reset_filter_btn.isHidden() is False

        panel.reset_filter_btn.click()
        _flush_qt(qapp)
        assert panel.table.rowCount() == 5
        assert panel.reset_filter_btn.isHidden() is True

        # 4-theme WCAG >= 4.5:1 verification across bg/surface/card/hover/sel & card2
        for th_name in STUDIO_THEMES:
            studio_theme.apply(th_name, app=qapp)
            _flush_qt(qapp)
            pal = resolve_sources_panel_palette(th_name)
            for bg_key in ("bg", "surface", "card", "hover", "sel"):
                for fg_key in ("text_fg", "muted_fg", "ok_fg", "warn_fg", "err_fg"):
                    ratio = _wcag_contrast_ratio(pal[fg_key], pal[bg_key])
                    assert ratio >= 4.5, f"{th_name}: {fg_key} on {bg_key} = {ratio:.2f} < 4.5"
            assert _wcag_contrast_ratio(pal["empty_fg"], pal["card2"]) >= 4.5
            for r in range(panel.table.rowCount()):
                for c in (1, 2, 3, 4):
                    fg_c = panel.table.item(r, c).foreground().color()
                    assert _wcag_contrast_ratio(fg_c, pal["surface"]) >= 4.5
                    assert _wcag_contrast_ratio(fg_c, pal["sel"]) >= 4.5

        for btn in panel.findChildren(QPushButton):
            assert len(re.sub(r"\s+", "", btn.toolTip() or "")) <= 20
        assert len(re.sub(r"\s+", "", panel.filter_edit.toolTip() or "")) <= 20
    finally:
        studio_theme.apply(prev_theme, app=qapp)
        panel.shutdown()
        panel.close()
        panel.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 4. Zero #hex QSS, Tooltip <= 20 chars & Pure UTF-8 LF Static Guards
# ==============================================================================


def test_s12_zero_hex_qss_tooltip_cap_and_utf8_lf() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    targets = [
        repo_root / "cozone" / "gui" / "studio" / "cinema_poster_wall.py",
        repo_root / "cozone" / "gui" / "studio" / "cinema_sources_dialog.py",
        repo_root / "tests" / "test_v115_s12_poster_badges_wall.py",
    ]
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for fp in targets:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {fp.name}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {fp.name}"
        text = raw.decode("utf-8")
        if fp.parent.name == "studio":
            tree = ast.parse(text)
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    assert not hex_re.search(node.value), f"Hardcoded #hex in {fp.name}:{node.lineno}: {node.value!r}"
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "setToolTip"
                    and node.args
                    and isinstance(node.args[-1], ast.Constant)
                    and isinstance(node.args[-1].value, str)
                ):
                    tip = node.args[-1].value
                    assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip >20 chars in {fp.name}:{node.lineno}: {tip!r}"
