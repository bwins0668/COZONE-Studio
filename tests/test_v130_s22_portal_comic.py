"""COZONE v1.3.0 S22 offline verification suite: HiDPI physical-pixel Webtoon strip stitching,
bottom-of-chapter auto-prefetch & transition banner, per-chapter page memory, multi-chapter
bounded LRU texture eviction, slow-CDN bounded retry with mirror fallback & strict SSRF checks.

Strictly 100% offline:
- Socket egress blocked via autouse fixture; zero real network requests.
- Synthetic desensitized mock pages and URLs only.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import socket
import struct
import time
from typing import Any
import zlib

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QCoreApplication,
    QEvent,
    QIODevice,
    QRect,
    Qt,
)
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter
from PySide6.QtWidgets import QApplication

from cozone.core import comic_open_sources as OS
from cozone.core import settings as app_settings
from cozone.core.comic_models import (
    Chapter,
    ChapterPage,
    ComicDetail,
    ComicError,
    ComicItem,
    ComicPage,
    PageRef,
)
from cozone.core.comic_store import ComicStore
from cozone.core.db_cache_manager import reset_shared_portal_cache_manager
from cozone.gui.studio import comic_reader as cr_mod
from cozone.gui.studio import comic_section as cs_mod
from cozone.gui.studio.comic_reader import (
    ComicReader,
    compute_aligned_strip_rects,
    strip_device_pixel_edges,
)
from cozone.gui.studio.comic_section import ComicSection
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parents[1]
OWNED_SOURCE_FILES = (
    REPO_ROOT / "cozone/gui/studio/comic_reader.py",
    REPO_ROOT / "cozone/gui/studio/comic_section.py",
    REPO_ROOT / "cozone/core/comic_open_sources.py",
)
GUI_OWNED_FILES = (
    REPO_ROOT / "cozone/gui/studio/comic_reader.py",
    REPO_ROOT / "cozone/gui/studio/comic_section.py",
)
_HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_RRGGBB_HEX_RE = re.compile(r"#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?\b")
_HYPE_RE = re.compile(
    r"极致|极速|高定|奢华|无缝|智能|一键|全新|沉浸|旗舰|专业级|影院级|主机级|赋能|打造|"
    r"秒播|秒开|丝滑|焕新|强大|轻松|畅享|畅听|闭环|顺手|无感|投喂|母带馆|剧院舞台"
)
GO = lambda: False  # noqa: E731


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst, reduced_motion=True)
    return inst


@pytest.fixture(autouse=True)
def _isolate_env_and_block_network(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_root = tmp_path / "app"
    app_root.mkdir(parents=True, exist_ok=True)
    for idx, var in enumerate(("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TEMP", "TMP")):
        d = tmp_path / f"sbox_{idx}"
        d.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(var, str(d))
    monkeypatch.setattr(app_settings, "app_dir", lambda: app_root)
    reset_shared_portal_cache_manager()

    def _deny_socket(*args: Any, **kwargs: Any):
        raise AssertionError(f"Offline test attempted real network socket connection: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _deny_socket)

    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    try:
        yield app_root
    finally:
        reset_shared_portal_cache_manager()
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=prev_reduced)
        _flush_qt(qapp)


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, pred, *, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.008)
    qapp.processEvents()
    return bool(pred())


def _fast_png(w: int = 24, h: int = 32) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    raw = b"".join(b"\0" + b"\x70" * w for _ in range(h))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _solid_png(w: int, h: int, rgb: tuple[int, int, int]) -> bytes:
    img = QImage(w, h, QImage.Format_RGB32)
    img.fill(QColor(*rgb))
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba.data())


def _story_panel_png(
    w: int,
    h: int,
    *,
    chapter_label: str,
    page_num: int,
    total_pages: int,
    top_rgb: tuple[int, int, int],
    bot_rgb: tuple[int, int, int],
    dark: bool,
) -> bytes:
    img = QImage(w, h, QImage.Format_RGB32)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    grad = QLinearGradient(0.0, 0.0, 0.0, float(h))
    grad.setColorAt(0.0, QColor(*top_rgb))
    grad.setColorAt(1.0, QColor(*bot_rgb))
    p.fillRect(img.rect(), grad)

    frame_bg = QColor(24, 30, 44, 210) if dark else QColor(255, 255, 255, 224)
    frame_edge = QColor(124, 152, 204, 160) if dark else QColor(90, 112, 148, 170)
    ink = QColor(238, 242, 248) if dark else QColor(24, 32, 48)
    sub_ink = QColor(186, 198, 218) if dark else QColor(68, 82, 106)

    margin = 24
    inner_w = max(80, w - margin * 2)
    panel_h = max(60, (h - margin * 3) // 2)
    p.setPen(frame_edge)
    p.setBrush(frame_bg)
    p.drawRoundedRect(margin, margin, inner_w, panel_h, 12, 12)
    p.drawRoundedRect(margin, margin * 2 + panel_h, inner_w, h - margin * 3 - panel_h, 12, 12)

    title_font = QFont()
    title_font.setPointSize(15)
    title_font.setBold(True)
    p.setFont(title_font)
    p.setPen(ink)
    p.drawText(
        QRect(margin + 18, margin + 12, inner_w - 36, panel_h - 24),
        Qt.AlignCenter | Qt.TextWordWrap,
        f"{chapter_label}\n第 {page_num} / {total_pages} 页 · 条漫面板",
    )

    body_font = QFont()
    body_font.setPointSize(11)
    p.setFont(body_font)
    p.setPen(sub_ink)
    p.drawText(
        QRect(margin + 18, margin * 2 + panel_h + 12, inner_w - 36, max(24, h - margin * 3 - panel_h - 24)),
        Qt.AlignCenter | Qt.TextWordWrap,
        f"HiDPI 物理像素对齐拼接测试 · Panel #{page_num:02d}",
    )
    p.end()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba.data())


def _extract_qss_color(qss: str, selector: str, prop: str) -> QColor:
    idx = qss.find(selector)
    assert idx >= 0, f"Selector {selector!r} missing from QSS:\n{qss}"
    end = qss.find("}", idx)
    assert end > idx
    block = qss[idx:end]
    m = re.search(rf"(?<![A-Za-z0-9_-]){re.escape(prop)}\s*:\s*(#[0-9a-fA-F]{{6}})", block)
    assert m is not None, f"Property {prop!r} missing in {selector!r}: {block!r}"
    return QColor(m.group(1))


class _FakeClock:
    def __init__(self, start: float = 50_000.0) -> None:
        self.t = start
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, sec: float) -> None:
        val = max(0.0, float(sec))
        self.slept.append(val)
        self.t += val


class _RouteFakeHttp:
    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes: dict[str, Any] = dict(routes or {})
        self.calls: list[str] = []

    def __call__(
        self,
        method: str,
        url: str,
        *,
        max_bytes: int,
        cancel=None,
        body: bytes | None = None,
        timeout: float = 25.0,
        referer: str = "",
    ) -> tuple[int, dict[str, str], bytes]:
        _ = (method, max_bytes, cancel, body, timeout, referer)
        self.calls.append(url)
        matched = self.routes.get(url)
        if matched is None:
            for key, val in self.routes.items():
                if url.startswith(key) or key in url:
                    matched = val
                    break
        if matched is None:
            raise AssertionError(f"Unrouted offline HTTP request: {url}")
        if callable(matched):
            matched = matched(url)
        if isinstance(matched, Exception):
            raise matched
        status, headers, payload = matched
        if isinstance(payload, (dict, list)):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            hdrs = {"content-type": "application/json", **headers}
        elif isinstance(payload, str):
            raw = payload.encode("utf-8")
            hdrs = dict(headers)
        else:
            raw = bytes(payload)
            hdrs = dict(headers)
        return int(status), hdrs, raw


# =========================================================================== 1. Hygiene & 9-Source Preservation


def test_s22_hygiene_zero_hex_tooltips_copy_guard_and_9_online_sources_preserved() -> None:
    for path in (*OWNED_SOURCE_FILES, Path(__file__).resolve()):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path.name}"
        assert b"\r\n" not in raw, f"CRLF line endings in {path.name}"
        text = raw.decode("utf-8")
        assert FORBIDDEN_DISCLOSURE_RE.findall(text) == [], f"Forbidden disclosure in {path.name}"

    for path in OWNED_SOURCE_FILES:
        src = path.read_text(encoding="utf-8")
        rx = _HEX_LITERAL_RE if path in GUI_OWNED_FILES else _RRGGBB_HEX_RE
        assert rx.findall(src) == [], f"Hardcoded hex literal in {path.name}"
        assert "QtWebEngine" not in src, f"QtWebEngine referenced in {path.name}"

    for path in GUI_OWNED_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not _HYPE_RE.search(node.value), f"Hype copy in {path.name}:{node.lineno}: {node.value!r}"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        compact = re.sub(r"\s+", "", arg.value)
                        assert len(compact) <= 20, f"Tooltip > 20 chars in {path.name}:{node.lineno}: {arg.value!r}"

    specs = OS.online_source_specs()
    assert [sp.key for sp in specs] == [
        "webtoon",
        "mangadex",
        "mangadex_zh",
        "archive_manga",
        "archive_comics",
        "peppercarrot",
        "xkcd",
        "wikimedia_comics",
        "opds_pse",
    ]
    built = OS.build_open_comic_sources()
    assert len(built) == 7
    for src in built.values():
        src.close()


# =========================================================================== 2. HiDPI Physical-Pixel Strip Stitching


@pytest.mark.parametrize("dpr", [1.0, 1.25, 1.5, 1.75, 2.0, 2.25])
def test_compute_aligned_strip_rects_exact_integer_device_pixel_edges_zero_gap_zero_overlap(dpr: float) -> None:
    heights = [333.3, 417.7, 289.1, 512.9, 199.4, 601.6, 377.2, 444.8, 128.6, 711.4] * 12
    widths = [719.3 + (i % 5) * 17.7 for i in range(len(heights))]
    rects = compute_aligned_strip_rects(heights, dpr, widths=widths, viewport_width=1024.0)
    assert len(rects) == len(heights)

    edges = strip_device_pixel_edges(rects, dpr)
    assert edges[0][0] == 0
    for idx, (rect, (top_px, bot_px)) in enumerate(zip(rects, edges)):
        assert not rect.isEmpty()
        assert bot_px > top_px
        assert abs(rect.top() * dpr - top_px) < 1e-6
        assert abs(rect.bottom() * dpr - bot_px) < 1e-6
        assert abs(rect.left() * dpr - round(rect.left() * dpr)) < 1e-6
        assert abs(rect.right() * dpr - round(rect.right() * dpr)) < 1e-6
        if idx > 0:
            prev_top_px, prev_bot_px = edges[idx - 1]
            _ = prev_top_px
            # Exact integer physical-pixel edge sharing: zero gap, zero overlap
            assert prev_bot_px == top_px, f"dpr={dpr} seam between {idx - 1} and {idx}: {prev_bot_px} != {top_px}"
            assert abs(rects[idx - 1].bottom() - rect.top()) < 1e-9

    # Calling with only (heights, dpr) positional args also returns non-empty exact-edge rects
    simple = compute_aligned_strip_rects([101.3, 203.7, 305.5], dpr)
    assert len(simple) == 3
    s_edges = strip_device_pixel_edges(simple, dpr)
    assert s_edges[0][1] == s_edges[1][0]
    assert s_edges[1][1] == s_edges[2][0]
    assert compute_aligned_strip_rects([], dpr) == []


@pytest.mark.parametrize("dpr", [1.25, 1.5])
@pytest.mark.parametrize("theme_name", ["obsidian", "alabaster"])
def test_comic_canvas_fractional_hidpi_strip_paint_zero_1px_horizontal_seam(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    dpr: float,
    theme_name: str,
) -> None:
    """Render real ComicCanvas strip onto a fractional-DPR HiDPI backing QImage and verify 0px bg bleed."""
    studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
    # Bright solid cobalt blue pages contrast sharply with both obsidian (dark) and alabaster (light) bg.
    page_rgb = (40, 112, 224)
    # Awkward aspect ratios produce fractional logical heights under strip width fitting.
    raw_dims = [(640, 211), (640, 237), (640, 199), (640, 263)]
    page_bytes = {i: _solid_png(w, h, page_rgb) for i, (w, h) in enumerate(raw_dims)}
    pages = [PageRef("seam-ch", i, f"p{i}.png") for i in range(len(raw_dims))]

    reader = ComicReader()
    reader.resize(920, 760)
    reader.show()
    _flush_qt(qapp)
    try:
        canvas = reader.canvas
        monkeypatch.setattr(canvas, "devicePixelRatioF", lambda: dpr)
        monkeypatch.setattr(canvas.viewport(), "devicePixelRatioF", lambda: dpr)

        reader.open("条漫缝隙测试", pages, lambda p, _s: page_bytes[p.index], mode="strip")
        assert _wait_until(
            qapp,
            lambda: all(canvas.cached_pixmap(i) is not None and i in canvas._sizes for i in range(len(pages))),
        )
        canvas._relayout()
        _flush_qt(qapp)

        # Verify canvas rects share exact integer device-pixel edges
        c_rects = [r for _i, r in canvas._rects]
        edges = strip_device_pixel_edges(c_rects, dpr)
        for i in range(len(edges) - 1):
            assert edges[i][1] == edges[i + 1][0]

        vp_w = canvas.viewport().width()
        vp_h = canvas.viewport().height()
        img_w = int(round(vp_w * dpr))
        img_h = int(round(vp_h * dpr))
        center_x_px = img_w // 2
        bg_col = studio_theme.color("bg")

        # Test at scroll=0 and awkward fractional-DPR scroll phases (1, 3, 7 logical px)
        for scroll_y in (0, 1, 3, 7):
            if scroll_y <= canvas.verticalScrollBar().maximum():
                canvas.verticalScrollBar().setValue(scroll_y)
                _flush_qt(qapp)
            backing = QImage(img_w, img_h, QImage.Format_ARGB32)
            backing.setDevicePixelRatio(dpr)
            backing.fill(bg_col)
            painter = QPainter(backing)
            canvas._paint_canvas(painter, QRect(0, 0, vp_w, vp_h), dpr)
            painter.end()

            dy_px = int(round(canvas.verticalScrollBar().value() * dpr))
            # Check a +/- 4 physical-pixel band around EVERY visible page junction
            checked_junctions = 0
            for j in range(len(edges) - 1):
                seam_y_px = edges[j][1] - dy_px
                if 6 <= seam_y_px < img_h - 6:
                    checked_junctions += 1
                    for y_probe in range(seam_y_px - 4, seam_y_px + 5):
                        px = backing.pixelColor(center_x_px, y_probe)
                        assert abs(px.red() - page_rgb[0]) <= 3, f"dpr={dpr} y={y_probe} red bleed {px.getRgb()}"
                        assert abs(px.green() - page_rgb[1]) <= 3, f"dpr={dpr} y={y_probe} green bleed {px.getRgb()}"
                        assert abs(px.blue() - page_rgb[2]) <= 3, f"dpr={dpr} y={y_probe} blue bleed {px.getRgb()}"
            assert checked_junctions >= 1, f"Expected visible strip junction at dpr={dpr}, scroll={scroll_y}"
    finally:
        reader.shutdown()
        reader.close()
        reader.deleteLater()
        _flush_qt(qapp)


# =========================================================================== 3. Auto-Prefetch, Per-Chapter Memory & Binge LRU


class _BingeComicSource:
    """Offline multi-chapter Webtoon strip source tracking pages() and read() calls."""

    key = "webtoon"
    title = "WEBTOON 测试源"
    online = True
    reading = "strip"
    right_to_left = False
    category = "today"

    def __init__(self, *, chapter_count: int = 5, pages_per_chapter: int = 16) -> None:
        self.chapter_count = chapter_count
        self.pages_per_chapter = pages_per_chapter
        self.pages_calls: list[str] = []
        self.read_calls: list[tuple[str, int]] = []
        self.item = ComicItem(self.key, "series/binge-1", "星海长卷连载", "", "连载中")
        self._chapter_list = [
            Chapter(f"series/binge-1#{n}", f"第 {n} 话 · 章节 {n}", str(n), "zh-hk", "", pages_per_chapter)
            for n in range(1, chapter_count + 1)
        ]
        self._palette = (
            (38, 66, 118),
            (32, 92, 88),
            (88, 54, 108),
            (116, 68, 42),
            (46, 82, 112),
        )
        self._pngs = [
            _solid_png(320, 460, self._palette[i % len(self._palette)])
            for i in range(len(self._palette))
        ]

    def page_url(self, comic_id: str) -> str:
        return f"https://example.invalid/{comic_id}"

    def search(self, query: str, page: int, cancel) -> ComicPage:
        _ = (query, cancel)
        return ComicPage([self.item], page, False, 1)

    def detail(self, comic_id: str, cancel) -> ComicDetail:
        _ = cancel
        return ComicDetail(self.item, "离线多章条漫测试作品", ("测试作者",), ("条漫",), self.page_url(comic_id))

    def chapters(self, comic_id: str, page: int, cancel) -> ChapterPage:
        _ = (comic_id, cancel)
        return ChapterPage(list(self._chapter_list), page, False, len(self._chapter_list))

    def pages(self, chapter_id: str, cancel) -> list[PageRef]:
        _ = cancel
        self.pages_calls.append(chapter_id)
        return [PageRef(chapter_id, i, f"p{i + 1:02d}.png") for i in range(self.pages_per_chapter)]

    def read(self, page: PageRef, cancel) -> bytes:
        _ = cancel
        self.read_calls.append((page.chapter_id, page.index))
        return self._pngs[page.index % len(self._pngs)]

    def cover(self, url: str, cancel) -> bytes:
        _ = (url, cancel)
        return self._pngs[0]

    def close(self) -> None:
        pass


def test_bottom_prefetch_banner_per_chapter_page_memory_and_multichapter_bounded_lru(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "disk_guard"
    out_dir.mkdir(parents=True, exist_ok=True)
    wt = _BingeComicSource(chapter_count=5, pages_per_chapter=16)
    md = _BingeComicSource(chapter_count=2, pages_per_chapter=6)
    md.key, md.title, md.reading = "mangadex", "MangaDex", "single"
    md.languages, md.merge_languages, md.ratings = ("zh", "zh-hk", "en"), False, ("safe", "suggestive")
    store = ComicStore(tmp_path / "s22_binge.db")
    sec = ComicSection(store=store, online=md, webtoon=wt)
    sec.resize(1040, 720)
    sec.show()
    _flush_qt(qapp)
    try:
        # Enforce tight bounded LRU cache limits across multi-chapter binge reading
        sec.reader.canvas.set_texture_cache_limits(max_pages=8, max_bytes=16 << 20)

        sec._open_item(wt.item)
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 5)

        # Open Chapter 1 (strip mode, 16 pages)
        ch1 = sec.list.item(0).data(cs_mod._DATA)
        ch2 = sec.list.item(1).data(cs_mod._DATA)
        sec._open_chapter_from_list(ch1)
        assert _wait_until(qapp, lambda: sec.stack.currentWidget() is sec.reader and sec._chapter.id == ch1.id)
        assert sec.reader.canvas.mode == "strip"
        assert sec.reader.chapter_prompt_bar.isVisible() is False

        # Read Chapter 1 down to page 5 -> flush -> remember per-chapter page 5
        sec.reader.canvas.goto(5)
        sec.reader.flush()
        assert sec.saved_chapter_page(wt.key, wt.item.id, ch1.id) == 5

        # Scroll to bottom of Chapter 1 (page 15) -> triggers auto-prefetch + shows transition banner with "已预加载"
        sec.reader.canvas.goto(15)
        assert _wait_until(
            qapp,
            lambda: (
                sec._preloaded_chapter is not None
                and sec._preloaded_chapter[1] == ch2.id
                and sec.reader.next_chapter_prefetch_state == "ready"
            ),
        )
        assert sec.reader.chapter_prompt_bar.isVisible() is True
        assert sec.reader.chapter_prompt_badge.text() == "已预加载"
        assert sec.reader.chapter_prompt_badge.property("prefetchState") == "ready"
        assert "第 2 话" in sec.reader.chapter_prompt_label._full
        assert "16 页" in sec.reader.chapter_prompt_label._full
        assert len(sec._preloaded_pages_bytes) == 2
        assert list(out_dir.rglob("*")) == []  # 100% RAM-only preload

        # Record counts right before clicking next-chapter banner
        pages_calls_before = list(wt.pages_calls)
        read_ch2_p0_before = wt.read_calls.count((ch2.id, 0))
        read_ch2_p1_before = wt.read_calls.count((ch2.id, 1))
        assert read_ch2_p0_before == 1 and read_ch2_p1_before == 1

        # Click smooth next-chapter banner button -> switches to ch2 with 0 duplicate pages() or page 0/1 read() calls!
        sec.reader.chapter_prompt_next_btn.click()
        assert _wait_until(
            qapp,
            lambda: (
                sec._chapter is not None
                and sec._chapter.id == ch2.id
                and sec.reader.canvas.cached_pixmap(0) is not None
                and sec.reader.canvas.cached_pixmap(1) is not None
            ),
        )
        assert wt.pages_calls == pages_calls_before
        assert wt.read_calls.count((ch2.id, 0)) == read_ch2_p0_before
        assert wt.read_calls.count((ch2.id, 1)) == read_ch2_p1_before
        assert sec._preloaded_pages_bytes == {}
        assert sec.reader.canvas.current == 0
        assert sec.reader.chapter_prompt_bar.isVisible() is False

        # Save ch2 at page 4 -> step directly to ch3 via top bar (keeping ch2 remembered at page 4!)
        sec.reader.canvas.goto(4)
        sec.reader.flush()
        assert sec.saved_chapter_page(wt.key, wt.item.id, ch2.id) == 4
        assert sec.saved_chapter_page(wt.key, wt.item.id, ch1.id) == 15

        sec.reader.next_chapter.click()
        assert _wait_until(qapp, lambda: sec._chapter is not None and sec._chapter.id == "series/binge-1#3")
        assert sec.saved_chapter_page(wt.key, wt.item.id, ch2.id) == 4

        # Binge through ch3 -> ch4 -> ch5 via bottom banner, checking bounded LRU limits at every step
        for expected_ch_num in (4, 5):
            # Scroll to bottom of current chapter and advance via banner
            sec.reader.canvas.goto(15)
            assert _wait_until(qapp, lambda: sec.reader.chapter_prompt_bar.isVisible())
            sec.reader.chapter_prompt_next_btn.click()
            expected_id = f"series/binge-1#{expected_ch_num}"
            assert _wait_until(qapp, lambda eid=expected_id: sec._chapter is not None and sec._chapter.id == eid)
            for pg in (0, 6, 12, 15):
                sec.reader.canvas.goto(pg)
                assert _wait_until(qapp, lambda p=pg: sec.reader.canvas.cached_pixmap(p) is not None)
                assert sec.reader.canvas.texture_cache_count() <= 8
                assert sec.reader.canvas.texture_cache_bytes() <= (16 << 20)
                assert len(sec.reader.canvas._queue._images) <= 8

        stats = sec.reader.canvas.texture_cache_stats()
        assert stats["chapters_opened"] >= 5
        assert stats["peak_pages"] <= 8
        assert stats["peak_bytes"] <= (16 << 20)
        assert stats["evictions"] > 0

        # Verify per-chapter page memory contract across chapters:
        # Save ch5 at page 9, ch2 was saved at page 4 -> reopening ch2 from chapter list restores EXACT page 4!
        sec.reader.canvas.goto(9)
        sec.reader.flush()
        assert sec.saved_chapter_page(wt.key, wt.item.id, "series/binge-1#5") == 9
        sec._close_reader()
        sec._open_chapter_from_list(ch2)
        assert _wait_until(qapp, lambda: sec.stack.currentWidget() is sec.reader and sec._chapter.id == ch2.id)
        assert sec.reader.canvas.current == 4
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


# =========================================================================== 4. Slow-CDN Retry, Mirror Fallback & Strict SSRF


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "http://127.0.0.1/page.jpg",
        "https://localhost/page.jpg",
        "http://10.0.0.12/page.jpg",
        "http://172.16.0.9/page.jpg",
        "http://192.168.1.25/page.jpg",
        "http://100.64.0.1/page.jpg",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]:8080/page.jpg",
        "http://[::ffff:127.0.0.1]/page.jpg",
        "https://[64:ff9b::10.0.0.1]/page.jpg",
        "http://2130706433/page.jpg",
        "http://0x7f000001/page.jpg",
        "http://0x7f.0.0.1/page.jpg",
        "http://0177.0.0.1/page.jpg",
        "http://127.1/page.jpg",
        "http://metadata/computeMetadata/v1/",
        "https://intranet/opds",
        "https://nas.home.arpa/opds",
        "https://box.localdomain/opds",
        "https://user:pass@cdn.example.org/page.jpg",
        "file:///C:/Windows/win.ini",
        "ftp://cdn.example.org/page.jpg",
    ],
)
def test_strict_ssrf_blocks_obfuscated_private_cgnat_metadata_and_internal_hosts(unsafe_url: str) -> None:
    with pytest.raises(ComicError) as exc:
        OS.validate_public_comic_url(unsafe_url, allow_http=True)
    assert exc.value.kind == "unsafe"


def test_strict_ssrf_dns_resolution_blocks_private_and_mixed_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_gai_private(host: str, port: int, *_a, **_kw):
        if host == "rebind-private.example.org":
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.8", port))]
        if host == "rebind-mixed.example.org":
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port)),
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port)),
            ]
        if host == "public-cdn.example.org":
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]
        raise OSError("unknown host")

    monkeypatch.setattr(socket, "getaddrinfo", _fake_gai_private)

    for bad_host in ("rebind-private.example.org", "rebind-mixed.example.org"):
        with pytest.raises(ComicError) as exc:
            OS.validate_public_comic_url(f"https://{bad_host}/p1.jpg", allow_http=False, resolve_dns=True)
        assert exc.value.kind == "unsafe"

    ok = OS.validate_public_comic_url("https://public-cdn.example.org/p1.jpg", allow_http=False, resolve_dns=True)
    assert ok == "https://public-cdn.example.org/p1.jpg"


def test_bounded_slow_cdn_retry_and_mirror_fallback_across_open_sources() -> None:
    clk = _FakeClock()
    good_png = _fast_png(28, 40)

    # 1. Transient slow-CDN timeout/503 retries and recovers within bounded attempts
    attempts = {"n": 0}

    def _flaky_primary(_url: str):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise ComicError("网络响应超时，可重试", "network")
        if attempts["n"] == 2:
            return (503, {}, b"slow")
        return (200, {"content-type": "image/png"}, good_png)

    net1 = _RouteFakeHttp({"https://imgs.xkcd.com/comics/slow.png": _flaky_primary})
    xk = OS.XkcdSource(http=net1, clock=clk, wall=clk, sleep=clk.sleep, max_retries=2)
    try:
        got = xk._fetch_checked_image("https://imgs.xkcd.com/comics/slow.png", GO, allowed_hosts=xk.ALLOWED_IMG_HOSTS)
        assert got == good_png
        assert attempts["n"] == 3
        assert sum(clk.slept) == pytest.approx(sum(OS.PAGE_CDN_RETRY_BACKOFF_S), abs=1e-6)
    finally:
        xk.close()

    # 2. Hard retry cap + mirror failover on ArchiveMangaSource (IIIF 1400 -> 503 -> IIIF 1000 mirror succeeds!)
    net2 = _RouteFakeHttp(
        {
            "https://archive.org/metadata/slow_arch": (
                200,
                {},
                {"metadata": {"title": "Slow Archive", "imagecount": "1"}, "files": []},
            ),
            "https://iiif.archive.org/iiif/slow_arch/manifest.json": (
                200,
                {},
                {
                    "sequences": [
                        {
                            "canvases": [
                                {
                                    "images": [
                                        {
                                            "resource": {
                                                "@id": "https://iiif.archive.org/image/2/slow_arch/full/1400,/0/default.jpg",
                                                "service": {"@id": "https://iiif.archive.org/image/2/slow_arch"},
                                            }
                                        }
                                    ]
                                }
                            ]
                        }
                    ]
                },
            ),
            "https://iiif.archive.org/image/2/slow_arch/full/1400,/0/default.jpg": (503, {}, b"overloaded"),
            "https://iiif.archive.org/image/2/slow_arch/full/1000,/0/default.jpg": (
                200,
                {"content-type": "image/png"},
                good_png,
            ),
        }
    )
    arch = OS.ArchiveMangaSource(http=net2, clock=clk, wall=clk, sleep=clk.sleep, max_retries=1)
    try:
        refs = arch.pages("slow_arch", GO)
        assert arch.read(refs[0], GO) == good_png
        primary_hits = [u for u in net2.calls if "/full/1400,/" in u]
        mirror_hits = [u for u in net2.calls if "/full/1000,/" in u]
        assert len(primary_hits) == 2  # 1 initial + 1 bounded retry
        assert len(mirror_hits) == 1
    finally:
        arch.close()

    # 3. Wikimedia thumb 504 -> falls back to original full bitmap URL
    net3 = _RouteFakeHttp(
        {
            "https://commons.wikimedia.org/w/api.php?": (
                200,
                {},
                {
                    "query": {
                        "pages": {
                            "1": {
                                "ns": 6,
                                "title": "File:Demo_Comic.png",
                                "imageinfo": [
                                    {
                                        "mime": "image/png",
                                        "thumburl": "https://upload.wikimedia.org/wikipedia/commons/thumb/Demo_Comic.png",
                                        "url": "https://upload.wikimedia.org/wikipedia/commons/Demo_Comic.png",
                                    }
                                ],
                            }
                        }
                    }
                },
            ),
            "https://upload.wikimedia.org/wikipedia/commons/thumb/Demo_Comic.png": (504, {}, b"timeout"),
            "https://upload.wikimedia.org/wikipedia/commons/Demo_Comic.png": (
                200,
                {"content-type": "image/png"},
                good_png,
            ),
        }
    )
    wm = OS.WikimediaComicsSource(http=net3, clock=clk, wall=clk, sleep=clk.sleep, max_retries=1)
    try:
        refs = wm.pages("file:File:Demo_Comic.png", GO)
        assert wm.read(refs[0], GO) == good_png
        assert any("/thumb/Demo_Comic.png" in u for u in net3.calls)
        assert any(u.endswith("/commons/Demo_Comic.png") for u in net3.calls)
    finally:
        wm.close()

    # 4. OPDS-PSE multi-stream mirror fallback + SSRF-blocked mirror never dialed
    opds_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:pse="http://vaemendis.net/opds-pse/ns">
      <entry>
        <id>mirror-book</id>
        <title>镜像回退测试册</title>
        <link rel="http://vaemendis.net/opds-pse/stream" type="image/png"
              href="https://slow-cdn.example.org/books/b1/p/{pageNumber}" pse:count="2"/>
        <link rel="http://vaemendis.net/opds-pse/stream" type="image/png"
              href="https://mirror-cdn.example.org/books/b1/p/{pageNumber}" pse:count="2"/>
      </entry>
    </feed>"""
    net4 = _RouteFakeHttp(
        {
            "https://opds.example.org/feed": (200, {"content-type": "application/atom+xml"}, opds_xml),
            "https://slow-cdn.example.org/books/b1/p/": (408, {}, b"slow"),
            "https://mirror-cdn.example.org/books/b1/p/": (200, {"content-type": "image/png"}, good_png),
        }
    )
    opds = OS.OpdsPseComicSource(
        http=net4,
        clock=clk,
        wall=clk,
        sleep=clk.sleep,
        feed_url="https://opds.example.org/feed",
        max_retries=1,
    )
    try:
        items = opds.search("", 1, GO).items
        ch_id = opds.chapters(items[0].id, 1, GO).chapters[0].id
        refs = opds.pages(ch_id, GO)
        assert opds.read(refs[0], GO) == good_png
        assert len([u for u in net4.calls if "slow-cdn.example.org" in u]) == 2
        assert len([u for u in net4.calls if "mirror-cdn.example.org" in u]) == 1

        # set_mirror_bases rejects loopback / private SSRF mirrors before any network call
        with pytest.raises(ComicError) as bad_m:
            opds.set_mirror_bases(["http://127.0.0.1:9000"])
        assert bad_m.value.kind == "unsafe"

        # Direct mirror helper: unsafe mirror is NEVER dialed; skips unsafe mirror to reach valid public mirror
        net4.calls.clear()
        got = opds._fetch_checked_image_with_fallback(
            [
                "https://slow-cdn.example.org/books/b1/p/1",
                "http://169.254.169.254/latest/meta-data/",
                "http://0x7f000001/evil.png",
                "https://mirror-cdn.example.org/books/b1/p/1",
            ],
            GO,
        )
        assert got == good_png
        assert not any("169.254.169.254" in u or "0x7f000001" in u for u in net4.calls)

        # When ONLY an unsafe mirror follows a failing primary, raises ComicError(..., "unsafe") and never dials it
        net4.calls.clear()
        with pytest.raises(ComicError) as unsafe_only:
            opds._fetch_checked_image_with_fallback(
                [
                    "https://slow-cdn.example.org/books/b1/p/1",
                    "http://127.0.0.1/evil.png",
                ],
                GO,
            )
        assert unsafe_only.value.kind == "unsafe"
        assert not any("127.0.0.1" in u for u in net4.calls)

        # Primary redirect to private metadata IP aborts immediately with "unsafe"
        net4.routes["https://redir-evil.example.org/p0"] = (
            302,
            {"location": "http://169.254.169.254/latest/meta-data/"},
            b"",
        )
        with pytest.raises(ComicError) as redir_exc:
            opds._fetch_checked_image_with_fallback(
                ["https://redir-evil.example.org/p0", "https://mirror-cdn.example.org/books/b1/p/1"],
                GO,
            )
        assert redir_exc.value.kind == "unsafe"
        assert not any("169.254.169.254" in u for u in net4.calls)
    finally:
        opds.close()

    # 5. MangaDexZhSource slow at-home node falls back to official uploads.mangadex.org mirror
    md_ch = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    net5 = _RouteFakeHttp(
        {
            f"https://api.mangadex.org/at-home/server/{md_ch}": (
                200,
                {},
                {
                    "result": "ok",
                    "baseUrl": "https://slow-node.example.org",
                    "chapter": {"hash": "ab" * 16, "data": ["01.png"]},
                },
            ),
            "https://slow-node.example.org/": (503, {}, b"slow node"),
            "https://uploads.mangadex.org/": (200, {"content-type": "image/png"}, good_png),
        }
    )
    md_zh = OS.MangaDexZhSource(http=net5, clock=clk, wall=clk, sleep=clk.sleep, max_retries=1)
    try:
        refs = md_zh.pages(md_ch, GO)
        assert md_zh.read(refs[0], GO) == good_png
        assert any("slow-node.example.org" in u for u in net5.calls)
        assert any("uploads.mangadex.org" in u for u in net5.calls)
    finally:
        md_zh.close()


# =========================================================================== 5. 4-Theme WCAG & 1260x830 Screenshots


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_comic_reader_banner_and_prefetch_badge_4_theme_wcag_contrast(
    qapp: QApplication,
    theme_name: str,
) -> None:
    studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
    reader = ComicReader()
    reader.resize(1260, 830)
    reader.show()
    _flush_qt(qapp)
    try:
        qss = reader.chapter_prompt_bar.styleSheet()
        bar_bg = _extract_qss_color(qss, "#comicNextChapterPrompt {", "background")
        bar_fg = _extract_qss_color(qss, "#comicNextChapterPrompt QLabel {", "color")
        btn_bg = _extract_qss_color(qss, "#comicNextChapterPrompt QPushButton#comicNextChapterBtn {", "background")
        btn_fg = _extract_qss_color(qss, "#comicNextChapterPrompt QPushButton#comicNextChapterBtn {", "color")
        idle_bg = _extract_qss_color(qss, "#comicNextChapterPrompt QLabel#comicNextChapterBadge {", "background")
        idle_fg = _extract_qss_color(qss, "#comicNextChapterPrompt QLabel#comicNextChapterBadge {", "color")
        ready_bg = _extract_qss_color(
            qss, "#comicNextChapterPrompt QLabel#comicNextChapterBadge[prefetchState='ready'] {", "background"
        )
        ready_fg = _extract_qss_color(
            qss, "#comicNextChapterPrompt QLabel#comicNextChapterBadge[prefetchState='ready'] {", "color"
        )
        load_bg = _extract_qss_color(
            qss, "#comicNextChapterPrompt QLabel#comicNextChapterBadge[prefetchState='loading'] {", "background"
        )
        load_fg = _extract_qss_color(
            qss, "#comicNextChapterPrompt QLabel#comicNextChapterBadge[prefetchState='loading'] {", "color"
        )

        assert cr_mod._contrast_ratio(bar_fg, bar_bg) >= 4.5, f"{theme_name} prompt bar"
        assert cr_mod._contrast_ratio(btn_fg, btn_bg) >= 4.5, f"{theme_name} next btn"
        assert cr_mod._contrast_ratio(idle_fg, idle_bg) >= 4.5, f"{theme_name} badge idle"
        assert cr_mod._contrast_ratio(ready_fg, ready_bg) >= 4.5, f"{theme_name} badge ready"
        assert cr_mod._contrast_ratio(load_fg, load_bg) >= 4.5, f"{theme_name} badge loading"
    finally:
        reader.shutdown()
        reader.close()
        reader.deleteLater()
        _flush_qt(qapp)


def test_capture_c22_comic_reader_1260x830_obsidian_and_alabaster_screenshots(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    capture = os.environ.get("C22_CAPTURE_SCREENS") == "1"
    out_dirs = [Path(r"D:\cozone-build\verify-130\screens")] if capture else [tmp_path / "screens"]
    brain_dir = os.environ.get("C22_BRAIN_DIR", "").strip()
    if brain_dir:
        out_dirs.append(Path(brain_dir))
    for d in out_dirs:
        d.mkdir(parents=True, exist_ok=True)

    reader = ComicReader()
    reader.resize(1260, 830)
    reader.show()
    _flush_qt(qapp)
    captured = {}
    try:
        for theme_name in ("obsidian", "alabaster"):
            is_dark = theme_name == "obsidian"
            studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
            reader.resize(1260, 830)
            _flush_qt(qapp)

            palettes = (
                ((30, 54, 98), (18, 34, 68)) if is_dark else ((206, 222, 244), (184, 206, 236)),
                ((26, 72, 74), (18, 46, 56)) if is_dark else ((196, 232, 224), (178, 218, 212)),
                ((58, 42, 86), (34, 24, 58)) if is_dark else ((220, 212, 242), (202, 192, 232)),
                ((76, 50, 38), (44, 30, 26)) if is_dark else ((242, 224, 204), (228, 204, 182)),
            )
            page_map = {
                idx: _story_panel_png(
                    860,
                    360,
                    chapter_label="第 12 话 星海航迹 · 示例长卷",
                    page_num=idx + 1,
                    total_pages=4,
                    top_rgb=palettes[idx][0],
                    bot_rgb=palettes[idx][1],
                    dark=is_dark,
                )
                for idx in range(4)
            }
            refs = [PageRef(f"shot-{theme_name}", i, f"p{i + 1}.png") for i in range(4)]
            reader.open(
                "第 12 话 星海航迹 · 示例长卷",
                refs,
                lambda p, _s, pm=page_map: pm[p.index],
                start=0,
                mode="strip",
                credit="WEBTOON · 官方示例源",
                has_prev=True,
                has_next=True,
                next_chapter_title="第 13 话 拂晓航线",
            )
            assert _wait_until(
                qapp,
                lambda: all(reader.canvas.cached_pixmap(i) is not None and i in reader.canvas._sizes for i in range(4)),
                timeout_s=5.0,
            )
            # Scroll to bottom of strip so consecutive panels + preloaded next-chapter banner + 4/4 scrubber align cleanly
            sb = reader.canvas.verticalScrollBar()
            sb.setValue(sb.maximum())
            reader.set_next_chapter_prefetch("ready", title="第 13 话 拂晓航线", page_count=18, warmed_pages=2)
            _flush_qt(qapp)

            assert reader.counter.text() == "4 / 4"
            assert reader.chapter_prompt_bar.isVisible() is True
            assert reader.chapter_prompt_badge.text() == "已预加载"
            assert reader.mode_indicator.text() == "条漫"

            pix = reader.grab()
            assert not pix.isNull()
            assert pix.width() == 1260 and pix.height() == 830
            captured[theme_name] = pix
            fname = f"C22_comic_reader_{theme_name}.png"
            for d in out_dirs:
                out_file = d / fname
                assert pix.save(str(out_file), "PNG")
                assert out_file.is_file() and out_file.stat().st_size > 20_000

        assert captured["obsidian"].toImage() != captured["alabaster"].toImage()
    finally:
        reader.shutdown()
        reader.close()
        reader.deleteLater()
        _flush_qt(qapp)
