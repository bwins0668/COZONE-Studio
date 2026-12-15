"""COZONE Studio v1.1.5 S28 offline tests: P5 infinite-scroll UX & Comic Reader polish.

Strictly 100% offline:
- Zero network requests, zero top-level QtWebEngine imports.
- Isolated sandbox directories via tmp_path and reset_shared_portal_cache_manager().
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QEvent, QIODevice, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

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
from cozone.core.db_cache_manager import (
    PortalCacheManager,
    PortalCacheTask,
    reset_shared_portal_cache_manager,
)
from cozone.core.vhub_models import (
    VhubCatalogPage,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubVideoItem,
)
from cozone.gui.studio import comic_reader as cr_mod
from cozone.gui.studio import comic_section as cs_mod
from cozone.gui.studio import db_p5_section as p5_mod
from cozone.gui.studio.comic_reader import (
    READING_MODE_DOUBLE,
    READING_MODE_FIT_WIDTH,
    READING_MODE_STRIP,
    ComicReader,
)
from cozone.gui.studio.comic_section import ComicSection
from cozone.gui.studio.db_p5_section import (
    LOCAL_DIRECT_PLAY_BADGE,
    SCROLL_STATUS_ALL_LOADED,
    SCROLL_STATUS_MORE,
    DbP5VodSection,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parents[1]
OWNED_SOURCE_FILES = (
    REPO_ROOT / "cozone/gui/studio/db_p5_section.py",
    REPO_ROOT / "cozone/core/vhub_p5_client.py",
    REPO_ROOT / "cozone/gui/studio/comic_section.py",
    REPO_ROOT / "cozone/gui/studio/comic_reader.py",
)
GUI_OWNED_FILES = (
    REPO_ROOT / "cozone/gui/studio/db_p5_section.py",
    REPO_ROOT / "cozone/gui/studio/comic_section.py",
    REPO_ROOT / "cozone/gui/studio/comic_reader.py",
)

_HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_HYPE_RE = re.compile(
    r"极致|极速|高定|奢华|无缝|智能|一键|全新|沉浸|旗舰|专业级|影院级|主机级|赋能|打造|"
    r"秒播|秒开|丝滑|焕新|强大|轻松|畅享|畅听|闭环|顺手|无感|投喂|母带馆|剧院舞台"
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolate_env(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    app_root = tmp_path / "appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(app_settings, "app_dir", lambda: app_root)
    reset_shared_portal_cache_manager()
    try:
        yield app_root
    finally:
        reset_shared_portal_cache_manager()
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=prev_reduced)
        _flush_qt(qapp)


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, *, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


def _make_image_bytes(w: int, h: int, bg_rgb: tuple[int, int, int], label: str = "", fmt: str = "PNG") -> bytes:
    img = QImage(w, h, QImage.Format_RGB32)
    r, g, b = bg_rgb
    img.fill(QColor(r, g, b))
    p = QPainter(img)
    is_light = (0.2126 * r + 0.7152 * g + 0.0722 * b) > 150.0
    inner = QColor(max(0, r - 18), max(0, g - 18), max(0, b - 18)) if is_light else QColor(min(255, r + 24), min(255, g + 24), min(255, b + 28))
    p.fillRect(14, 14, max(1, w - 28), max(1, h - 28), inner)
    if label:
        p.setPen(QColor(24, 30, 42) if is_light else QColor(245, 245, 248))
        f = QFont()
        f.setPointSize(14)
        f.setBold(True)
        p.setFont(f)
        p.drawText(img.rect(), Qt.AlignCenter, label)
    p.end()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, fmt)
    buf.close()
    return bytes(ba.data())


def _extract_qss_color(qss: str, selector: str, prop: str) -> QColor:
    idx = qss.find(selector)
    assert idx >= 0, f"Selector {selector!r} missing from QSS"
    end = qss.find("}", idx)
    assert end > idx
    block = qss[idx:end]
    m = re.search(rf"(?<![A-Za-z0-9_-]){re.escape(prop)}\s*:\s*(#[0-9a-fA-F]{{6}})", block)
    assert m is not None, f"Property {prop!r} missing in {selector!r}: {block!r}"
    return QColor(m.group(1))


# --------------------------------------------------------------------------- 1. Static hygiene & WCAG dedup


def test_static_hygiene_wcag_dedup_copy_guard_and_zero_webengine() -> None:
    for path in (*OWNED_SOURCE_FILES, Path(__file__)):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path.name}"
        assert b"\r\n" not in raw, f"CRLF line endings in {path.name}"
        text = raw.decode("utf-8")
        assert FORBIDDEN_DISCLOSURE_RE.findall(text) == [], f"Disclosure hit in {path.name}"

    for path in OWNED_SOURCE_FILES:
        src = path.read_text(encoding="utf-8")
        assert _HEX_LITERAL_RE.findall(src) == [], f"Hardcoded hex literal in {path.name}"
        assert "QtWebEngine" not in src, f"QtWebEngine referenced in {path.name}"

    for path in GUI_OWNED_FILES:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not _HYPE_RE.search(node.value), f"Hype copy in {path.name}:{node.lineno}: {node.value!r}"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        compact = re.sub(r"\s+", "", arg.value)
                        assert len(compact) <= 20, f"Tooltip > 20 chars in {path.name}:{node.lineno}: {arg.value!r}"

    # comic_reader.py must deduplicate _relative_luminance / _contrast_ratio / _ensure_wcag_contrast
    # (no top-level duplicate def _relative_luminance / def _contrast_ratio) while preserving aliases.
    cr_tree = ast.parse((REPO_ROOT / "cozone/gui/studio/comic_reader.py").read_text(encoding="utf-8"))
    top_defs = {n.name for n in cr_tree.body if isinstance(n, ast.FunctionDef)}
    assert "_relative_luminance" not in top_defs
    assert "_contrast_ratio" not in top_defs
    assert callable(cr_mod._relative_luminance)
    assert callable(cr_mod._contrast_ratio)
    assert callable(cr_mod._ensure_wcag_contrast)

    assert cr_mod._contrast_ratio(QColor(0, 0, 0), QColor(255, 255, 255)) == pytest.approx(21.0, abs=0.05)
    assert cr_mod._contrast_ratio(QColor(128, 128, 128), QColor(128, 128, 128)) == pytest.approx(1.0, abs=0.01)
    nudged = cr_mod._ensure_wcag_contrast(QColor(110, 110, 115), QColor(90, 90, 95), 4.5)
    assert isinstance(nudged, QColor)
    assert cr_mod._contrast_ratio(nudged, QColor(90, 90, 95)) >= 4.5

    assert [m for m in sys.modules if "QtWebEngine" in m] == []


# --------------------------------------------------------------------------- 2. P5 Infinite-Scroll UX & Badges


@dataclass
class _FakeP5Acct:
    oauth_id: str = "1001aaaa2222bbbb3333cccc"
    token: str = "tok_s28_offline"
    nickname: str = "游客_1001"
    user_id: str = "1001"
    coin: int = 120
    host: str = "https://route1.example.invalid"


class _FakePagedP5Client:
    def __init__(self, pages: dict[int, tuple[list[VhubVideoItem], bool, int, int]]) -> None:
        self.hosts = (
            "https://route1.example.invalid",
            "https://route2.example.invalid",
            "https://route3.example.invalid",
        )
        self.active_host = self.hosts[0]
        self.current_account = _FakeP5Acct()
        self._auto_unlock = False
        self.pages = pages
        self.catalog_calls: list[dict[str, Any]] = []
        self.resolve_calls: list[dict[str, Any]] = []
        self.page_gates: dict[int, threading.Event] = {}
        self.page_started: dict[int, threading.Event] = {}
        self.fail_pages: set[int] = set()
        self._cover_palette = (
            (38, 62, 108),
            (32, 86, 82),
            (84, 52, 92),
            (96, 62, 42),
            (46, 74, 96),
            (66, 58, 102),
        )

    @property
    def current_oauth(self) -> str:
        return self.current_account.oauth_id

    def auto_unlock_enabled(self) -> bool:
        return self._auto_unlock

    def set_auto_unlock(self, enabled: bool) -> None:
        self._auto_unlock = bool(enabled)

    def set_preferred_host(self, host: str) -> None:
        self.active_host = str(host)

    def ensure_authenticated(self) -> _FakeP5Acct:
        return self.current_account

    def list_saved_accounts(self) -> list[_FakeP5Acct]:
        return [self.current_account]

    def refresh_account(self) -> _FakeP5Acct:
        return self.current_account

    def fetch_catalog(self, *, mode="all", keyword="", page=1, page_size=48, stop=None):
        self.catalog_calls.append({"mode": mode, "keyword": keyword, "page": page, "page_size": page_size})
        ev_started = self.page_started.get(page)
        if ev_started is not None:
            ev_started.set()
        gate = self.page_gates.get(page)
        if gate is not None:
            while not gate.wait(0.02):
                if callable(stop) and stop():
                    return VhubCatalogPage(site_key="p5vod", items=(), page=page, has_next=False), 1, 0
        if callable(stop) and stop():
            return VhubCatalogPage(site_key="p5vod", items=(), page=page, has_next=False), 1, 0
        if page in self.fail_pages:
            raise RuntimeError("模拟网络波动")
        items, has_next, total_pages, total_count = self.pages.get(page, ([], False, max(1, page), 0))
        return (
            VhubCatalogPage(site_key="p5vod", items=tuple(items), page=page, has_next=has_next),
            total_pages,
            total_count,
        )

    def resolve_stream(self, video_id: str, *, allow_auto_unlock=None, stop=None):
        self.resolve_calls.append({"video_id": video_id, "allow_auto_unlock": allow_auto_unlock})
        url = f"https://cdn.example.invalid/{video_id}/index.m3u8"
        return (
            VhubStreamResult(
                url=url,
                headers={"User-Agent": "okhttp/4.12.0"},
                is_hls=True,
                candidates=(VhubStreamCandidate(url=url, label="高清", quality="HD", is_hls=True),),
                title=f"视频 {video_id}",
            ),
            "full",
        )

    def fetch_cover(self, cover_url: str, *, stop=None) -> bytes:
        idx = sum(ord(ch) for ch in str(cover_url)) % len(self._cover_palette)
        return _make_image_bytes(320, 180, self._cover_palette[idx], f"P5 #{idx + 1}", fmt="PNG")


def _p5_item(vid: str, title: str, badge: str = "免费", dur: str = "24:10") -> VhubVideoItem:
    return VhubVideoItem(
        site_key="p5vod",
        video_id=vid,
        title=title,
        url=f"https://route1.example.invalid/video/{vid}",
        cover_url=f"https://img.example.invalid/p5/{vid}.png",
        duration=dur,
        badge=badge,
        code=vid.upper(),
    )


def _seed_cached_p5_video(mgr: PortalCacheManager, tmp_path: Path, item_id: str, title: str) -> Path:
    out_dir = tmp_path / "p5_cached"
    out_dir.mkdir(parents=True, exist_ok=True)
    mp4 = out_dir / f"{item_id}.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x22" * 64)
    tid = f"p5vod:p5vod:{item_id}"
    now = time.time()
    task = PortalCacheTask(
        task_id=tid,
        section_key="p5vod",
        source_key="p5vod",
        item_id=item_id,
        title=title,
        kind="video",
        status="completed",
        output_path=str(mp4),
        progress_pct=100.0,
        bytes_written=mp4.stat().st_size,
        created_at=now,
        updated_at=now,
    )
    with mgr._lock:
        mgr._tasks[tid] = task
    mgr._save_state()
    return mp4


def test_p5_infinite_scroll_status_pill_transitions_and_trial_filtering(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    p1 = [_p5_item("trial-p1", "试看过滤条目", badge="试看")] + [
        _p5_item(f"p1-{i}", f"第1页示例视频 #{i + 1}", badge="免费" if i % 2 == 0 else "58币")
        for i in range(12)
    ]
    p2 = [
        _p5_item("p1-0", "重复视频应去重", badge="免费"),
        _p5_item("trial-p2", "第2页试看过滤条目", badge="试看"),
        *[_p5_item(f"p2-{i}", f"第2页示例视频 #{i + 1}", badge="已购") for i in range(6)],
    ]
    client = _FakePagedP5Client(
        {
            1: (p1, True, 2, 18),
            2: (p2, False, 2, 18),
        }
    )
    p2_started = threading.Event()
    p2_gate = threading.Event()
    client.page_started[2] = p2_started
    client.page_gates[2] = p2_gate

    mgr = PortalCacheManager(state_path=tmp_path / "p5_pill_state.json", allow_loopback_for_tests=True)
    sec = DbP5VodSection(client=client, cache_manager=mgr)
    sec.resize(720, 420)
    sec.show()
    _flush_qt(qapp)
    try:
        # Before load -> pill & back-to-top hidden
        assert sec.scroll_status_pill.isVisible() is False
        assert sec.back_to_top_btn.isVisible() is False

        sec.on_enter()
        assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view and sec.card_model.rowCount() == 12)
        _flush_qt(qapp)

        # Trial item filtered on page 1; pill prompts scroll to load more
        assert all(it.badge != "试看" for it in sec.card_model.items())
        assert sec.scroll_status_pill.isVisible() is True
        assert sec.scroll_status_pill.text() == SCROLL_STATUS_MORE == "向下滚动自动加载更多"
        assert sec.scroll_status_pill.property("scrollState") == "more"

        # Scroll past threshold -> page 2 loading pill visible with zero skeleton flash
        sb = sec.card_view.verticalScrollBar()
        assert sb.maximum() > 0
        sb.setValue(int(sb.maximum() * 0.85))
        assert _wait_until(qapp, lambda: p2_started.is_set())
        assert sec.body_stack.currentWidget() is sec.card_view
        assert sec.scroll_status_pill.isVisible() is True
        assert sec.scroll_status_pill.text() == "正在加载第 2 页…"
        assert sec.scroll_status_pill.property("scrollState") == "loading"

        # Release page 2 -> deduped + trial filtered + all-loaded pill
        p2_gate.set()
        assert _wait_until(qapp, lambda: sec.card_model.rowCount() == 18 and sec._append_worker is None)
        assert all(it.badge != "试看" for it in sec.card_model.items())
        assert len({it.video_id for it in sec.card_model.items()}) == 18
        assert sec.scroll_status_pill.isVisible() is True
        assert sec.scroll_status_pill.text() == SCROLL_STATUS_ALL_LOADED == "已加载全部内容"
        assert sec.scroll_status_pill.property("scrollState") == "end"
    finally:
        p2_gate.set()
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        mgr.shutdown()
        _flush_qt(qapp)


def test_p5_back_to_top_two_viewport_threshold_and_compact_layout(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    items = [_p5_item(f"v-{i:02d}", f"精选视频条目 #{i + 1}", badge="免费" if i % 3 else "已购") for i in range(42)]
    client = _FakePagedP5Client({1: (items, True, 3, 120), 2: ([], False, 3, 120)})
    mgr = PortalCacheManager(state_path=tmp_path / "p5_btt_state.json", allow_loopback_for_tests=True)
    sec = DbP5VodSection(client=client, cache_manager=mgr)
    sec.resize(940, 620)
    sec.show()
    _flush_qt(qapp)
    try:
        sec.on_enter()
        assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view and sec.card_model.rowCount() == 42)
        _flush_qt(qapp)

        sb = sec.card_view.verticalScrollBar()
        thresh = sec._back_to_top_threshold_px()
        vp_h = sec.card_view.viewport().height()
        assert thresh == max(1, int(round(vp_h * 2.0)))
        assert sb.maximum() > thresh, f"Need >2 viewports scroll range: max={sb.maximum()}, thresh={thresh}"

        # At top and at ~1 viewport: back_to_top_btn stays hidden
        assert sec.back_to_top_btn.isVisible() is False
        sb.setValue(max(1, vp_h))
        _flush_qt(qapp)
        assert sec.back_to_top_btn.isVisible() is False

        # Scroll past 2 viewports (keeping below infinite-scroll 78% threshold or even above)
        sb.setValue(min(sb.maximum(), thresh + 24))
        _flush_qt(qapp)
        assert sec.back_to_top_btn.isVisible() is True
        assert sec.back_to_top_btn.text() == "回到顶部"

        # Verify ALL 5 bottom bar widgets fit cleanly at 940x620 with zero clipping or overlap
        bounds = sec.rect()
        bottom_widgets = [
            sec.scroll_status_pill,
            sec.pager,
            sec.page_spin,
            sec.page_jump_btn,
            sec.back_to_top_btn,
        ]
        rects = []
        for w in bottom_widgets:
            assert w.isVisible(), f"{w.objectName()} should be visible at 940x620"
            r = w.rect().translated(w.mapTo(sec, QPoint(0, 0)))
            assert r.width() > 0 and r.height() > 0
            assert bounds.contains(r), f"{w.objectName()} clipped: {r} vs {bounds}"
            rects.append((w.objectName(), r))
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                assert not rects[i][1].intersects(rects[j][1]), f"Overlap {rects[i][0]} vs {rects[j][0]}"

        # Clicking "回到顶部" resets scroll to 0 and hides the button
        sec.back_to_top_btn.click()
        _flush_qt(qapp)
        assert sb.value() == 0
        assert sec.back_to_top_btn.isVisible() is False
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        mgr.shutdown()
        _flush_qt(qapp)


def test_p5_local_direct_play_badge_and_four_theme_wcag_contrast(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [
        _p5_item("cached-01", "本地已缓存正片 #1", badge="已购"),
        _p5_item("online-02", "在线片库正片 #2", badge="免费"),
    ]
    client = _FakePagedP5Client({1: (items, True, 2, 10)})
    mgr = PortalCacheManager(state_path=tmp_path / "p5_badge_state.json", allow_loopback_for_tests=True)
    cached_file = _seed_cached_p5_video(mgr, tmp_path, "cached-01", "本地已缓存正片 #1")

    bridge = VhubPlayerBridge()
    local_plays: list[str] = []
    monkeypatch.setattr(
        bridge,
        "play_local_file",
        lambda item, local_path, **kw: local_plays.append(str(local_path)) or True,
    )

    sec = DbP5VodSection(client=client, player_bridge=bridge, cache_manager=mgr)
    sec.resize(1020, 660)
    sec.show()
    _flush_qt(qapp)
    try:
        sec.on_enter()
        assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view and sec.card_model.rowCount() == 2)
        _flush_qt(qapp)

        it0 = sec.card_model.item_at(0)
        it1 = sec.card_model.item_at(1)
        assert sec.card_model.is_cached(0) is True
        assert sec.card_model.is_cached(1) is False
        assert sec.cached_badge_for_item(it0) == LOCAL_DIRECT_PLAY_BADGE == "本地直放"
        assert sec.cached_badge_for_item(it1) == ""
        assert callable(sec.card_delegate._site_label_provider)
        assert sec.card_delegate._site_label_provider(it0) == "本地直放"

        # Clicking cached card triggers instant local play with 0 online resolve calls
        sec.card_view.clicked.emit(sec.card_model.index(0, 0))
        _flush_qt(qapp)
        assert local_plays == [str(cached_file)]
        assert client.resolve_calls == []

        # Paint cached card & verify 4-theme WCAG >= 4.5:1 on new pill + back-to-top QSS
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
            _flush_qt(qapp)
            qss = sec.styleSheet()

            pill_bg = _extract_qss_color(qss, "QLabel#dbP5ScrollStatusPill {", "background")
            pill_fg = _extract_qss_color(qss, "QLabel#dbP5ScrollStatusPill {", "color")
            assert cr_mod._contrast_ratio(pill_fg, pill_bg) >= 4.5, f"{theme_name} scroll pill"

            load_bg = _extract_qss_color(qss, 'QLabel#dbP5ScrollStatusPill[scrollState="loading"] {', "background")
            load_fg = _extract_qss_color(qss, 'QLabel#dbP5ScrollStatusPill[scrollState="loading"] {', "color")
            assert cr_mod._contrast_ratio(load_fg, load_bg) >= 4.5, f"{theme_name} scroll pill loading"

            end_bg = _extract_qss_color(qss, 'QLabel#dbP5ScrollStatusPill[scrollState="end"] {', "background")
            end_fg = _extract_qss_color(qss, 'QLabel#dbP5ScrollStatusPill[scrollState="end"] {', "color")
            assert cr_mod._contrast_ratio(end_fg, end_bg) >= 4.5, f"{theme_name} scroll pill end"

            btt_bg = _extract_qss_color(qss, "QPushButton#dbP5BackToTopBtn {", "background")
            btt_fg = _extract_qss_color(qss, "QPushButton#dbP5BackToTopBtn {", "color")
            assert cr_mod._contrast_ratio(btt_fg, btt_bg) >= 4.5, f"{theme_name} back_to_top"

            btt_hbg = _extract_qss_color(qss, "QPushButton#dbP5BackToTopBtn:hover {", "background")
            btt_hfg = _extract_qss_color(qss, "QPushButton#dbP5BackToTopBtn:hover {", "color")
            assert cr_mod._contrast_ratio(btt_hfg, btt_hbg) >= 4.5, f"{theme_name} back_to_top hover"

            pm = QPixmap(320, 240)
            pm.fill(studio_theme.color("bg"))
            painter = QPainter(pm)
            opt = QStyleOptionViewItem()
            opt.rect = pm.rect()
            opt.widget = sec.card_view
            sec.card_delegate.paint(painter, opt, sec.card_model.index(0, 0))
            painter.end()
            assert not pm.isNull()
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        mgr.shutdown()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 3. Comic Reader UX, Ergonomics & B17/LRU


def _comic_pages(ch_id: str, n: int) -> list[PageRef]:
    return [PageRef(ch_id, i, f"p{i + 1}.png") for i in range(n)]


def test_comic_reader_mode_indicator_keyboard_ergonomics_and_4_theme_wcag(qapp: QApplication) -> None:
    tall_img = _make_image_bytes(320, 2400, (44, 62, 96), "TALL")
    std_img = _make_image_bytes(360, 520, (52, 74, 108), "PAGE")

    def _read(page: PageRef, _stop) -> bytes:
        return tall_img if page.index == 0 else std_img

    reader = ComicReader()
    reader.resize(980, 660)
    reader.show()
    _flush_qt(qapp)
    try:
        reader.open(
            "第 1 话 · 阅读器测试",
            _comic_pages("c1", 6),
            _read,
            mode="single",
            fit="width",
            has_next=True,
            next_chapter_title="第 2 话 黎明",
        )
        assert _wait_until(qapp, lambda: 0 in reader.canvas._sizes)

        # 1. Clear reading-mode indicator pill cycles: 适应页宽 -> 双页 -> 条漫 -> 适应页宽
        assert reader.mode_indicator.isVisible() is True
        assert reader.mode_indicator.text() == READING_MODE_FIT_WIDTH == "适应页宽"
        reader.mode_indicator.click()
        assert reader.canvas.mode == "double"
        assert reader.mode_indicator.text() == READING_MODE_DOUBLE == "双页"
        reader.mode_indicator.click()
        assert reader.canvas.mode == "strip"
        assert reader.mode_indicator.text() == READING_MODE_STRIP == "条漫"
        reader.mode_indicator.click()
        assert reader.canvas.mode == "single" and reader.canvas.fit == "width"
        assert reader.mode_indicator.text() == READING_MODE_FIT_WIDTH == "适应页宽"

        # 2. Keyboard ergonomics (Left / Right / Space / Home / End), including focus on non-canvas child
        assert reader.canvas.current == 0
        QTest.keyClick(reader.canvas, Qt.Key_Space)
        assert reader.canvas.current == 0 and reader.canvas.verticalScrollBar().value() > 0

        # Focus directly on reader container -> navigation keys still route cleanly to canvas
        reader.setFocus()
        QTest.keyClick(reader, Qt.Key_Right)
        assert reader.canvas.current == 1
        QTest.keyClick(reader, Qt.Key_Left)
        assert reader.canvas.current == 0
        QTest.keyClick(reader, Qt.Key_End)
        assert reader.canvas.current == 5
        assert reader.chapter_prompt_bar.isVisible() is True
        assert "第 2 话 黎明" in reader.chapter_prompt_label._full
        QTest.keyClick(reader, Qt.Key_Home)
        assert reader.canvas.current == 0
        assert reader.chapter_prompt_bar.isVisible() is False

        # 3. Four-theme WCAG >= 4.5:1 on mode indicator & next-chapter prompt bar
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
            _flush_qt(qapp)
            scrub_qss = reader.scrubber_bar.styleSheet()
            prompt_qss = reader.chapter_prompt_bar.styleSheet()

            mi_bg = _extract_qss_color(scrub_qss, "#comicScrubberBar QPushButton#comicReaderModeIndicator {", "background")
            mi_fg = _extract_qss_color(scrub_qss, "#comicScrubberBar QPushButton#comicReaderModeIndicator {", "color")
            assert cr_mod._contrast_ratio(mi_fg, mi_bg) >= 4.5, f"{theme_name} mode_indicator"

            pr_bg = _extract_qss_color(prompt_qss, "#comicNextChapterPrompt {", "background")
            pr_fg = _extract_qss_color(prompt_qss, "#comicNextChapterPrompt QLabel {", "color")
            assert cr_mod._contrast_ratio(pr_fg, pr_bg) >= 4.5, f"{theme_name} prompt label"

            nb_bg = _extract_qss_color(prompt_qss, "#comicNextChapterPrompt QPushButton#comicNextChapterBtn {", "background")
            nb_fg = _extract_qss_color(prompt_qss, "#comicNextChapterPrompt QPushButton#comicNextChapterBtn {", "color")
            assert cr_mod._contrast_ratio(nb_fg, nb_bg) >= 4.5, f"{theme_name} prompt next btn"
    finally:
        reader.shutdown()
        reader.close()
        reader.deleteLater()
        _flush_qt(qapp)


class _MultiPageFakeComicSource:
    key = "mangadex"
    title = "MangaDex"
    online = True
    reading = "single"
    right_to_left = False

    def __init__(self) -> None:
        self.languages = ("zh", "zh-hk", "en")
        self.merge_languages = False
        self.ratings = ("safe", "suggestive")
        self.category = "latest"
        self.item = ComicItem("mangadex", "book-s28", "星海漫游记", "", "连载中")
        self.ch_pages: dict[int, list[Chapter]] = {
            1: [
                Chapter("ch-1", "第 1 话 启航", "1", "zh", "示例组", 5),
                Chapter("ch-2", "第 2 话 航迹", "2", "zh", "示例组", 5),
            ],
            2: [
                Chapter("ch-3", "第 3 话 终站", "3", "zh", "示例组", 5),
            ],
        }
        self._imgs = [
            _make_image_bytes(320, 460, ((38, 62, 108), (34, 86, 78), (78, 52, 92), (94, 62, 42), (48, 72, 98))[i % 5], f"P{i + 1}")
            for i in range(24)
        ]
        self.page_count_override: dict[str, int] = {}

    def page_url(self, comic_id: str) -> str:
        return f"https://example.invalid/comic/{comic_id}"

    def search(self, query: str, page: int, cancel) -> ComicPage:
        return ComicPage([self.item], page, False, 1)

    def detail(self, comic_id: str, cancel) -> ComicDetail:
        return ComicDetail(self.item, "测试漫画简介", ("示例作者",), ("冒险",), self.page_url(comic_id))

    def chapters(self, comic_id: str, page: int, cancel) -> ChapterPage:
        chs = list(self.ch_pages.get(page, ()))
        return ChapterPage(chs, page, (page + 1) in self.ch_pages, 3)

    def pages(self, chapter_id: str, cancel) -> list[PageRef]:
        cnt = self.page_count_override.get(chapter_id, 5)
        return [PageRef(chapter_id, i, f"{i + 1}.png") for i in range(cnt)]

    def read(self, page: PageRef, cancel) -> bytes:
        return self._imgs[page.index % len(self._imgs)]

    def cover(self, url: str, cancel) -> bytes:
        return self._imgs[0]

    def close(self) -> None:
        pass


def test_comic_next_chapter_prompt_b17_exact_restore_and_bounded_lru_cache(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    md = _MultiPageFakeComicSource()
    wt = _MultiPageFakeComicSource()
    wt.key, wt.title, wt.reading = "webtoon", "WEBTOON", "strip"
    store = ComicStore(tmp_path / "s28_comic.db")
    sec = ComicSection(store=store, online=md, webtoon=wt)
    sec.resize(1020, 680)
    sec.show()
    _flush_qt(qapp)
    try:
        sec._open_item(md.item)
        assert _wait_until(qapp, lambda: sec._worker is None and sec.list.count() == 2)

        # Open ch-1 -> prompt hidden on page 0
        sec._open_chapter_from_list(sec.list.item(0).data(cs_mod._DATA))
        assert _wait_until(qapp, lambda: sec.stack.currentWidget() is sec.reader and sec._chapter.id == "ch-1")
        assert sec.reader.chapter_prompt_bar.isVisible() is False

        # Press End -> reaches page 4 (last page) -> next-chapter prompt shows ch-2 title
        QTest.keyClick(sec.reader.canvas, Qt.Key_End)
        _flush_qt(qapp)
        assert sec.reader.canvas.current == 4
        assert sec.reader.chapter_prompt_bar.isVisible() is True
        assert "第 2 话 航迹" in sec.reader.chapter_prompt_label._full
        assert sec.reader.chapter_prompt_next_btn.isVisible() is True

        # Press Enter -> advances straight to ch-2 and hides prompt on page 0
        QTest.keyClick(sec.reader.canvas, Qt.Key_Return)
        assert _wait_until(qapp, lambda: sec._chapter is not None and sec._chapter.id == "ch-2")
        assert sec.reader.canvas.current == 0
        assert sec.reader.chapter_prompt_bar.isVisible() is False

        # In ch-2 (last chapter of page 1, page 2 exists): End shows prompt -> click button steps cross-page to ch-3
        QTest.keyClick(sec.reader.canvas, Qt.Key_End)
        _flush_qt(qapp)
        assert sec.reader.chapter_prompt_bar.isVisible() is True
        sec.reader.chapter_prompt_next_btn.click()
        assert _wait_until(qapp, lambda: sec._chapter is not None and sec._chapter.id == "ch-3")
        assert sec._chapter_page == 2
        assert sec.reader.next_chapter.isEnabled() is False

        # In final chapter ch-3 (has_next=False): End does not show next button; stepping past end shows end notice + prompt
        QTest.keyClick(sec.reader.canvas, Qt.Key_End)
        _flush_qt(qapp)
        assert sec.reader.chapter_prompt_bar.isVisible() is False
        QTest.keyClick(sec.reader.canvas, Qt.Key_Right)
        _flush_qt(qapp)
        assert sec.reader.notice.text() == "已是最后一页"
        assert sec.reader.chapter_prompt_bar.isVisible() is True
        assert sec.reader.chapter_prompt_next_btn.isVisible() is False
        sec.reader.chapter_prompt_dismiss_btn.click()
        assert sec.reader.chapter_prompt_bar.isVisible() is False

        # v1.0.4 B17 exact chapter-ID page restore across chapter pages:
        # Save progress at ch-3 page index 3, close reader, reload page 1, click read_button -> restores exact ch-3 page 3!
        sec.reader.canvas.goto(3)
        sec.reader.flush()
        sec._close_reader()
        sec._load_chapters(1)
        assert _wait_until(qapp, lambda: sec._worker is None and sec._browse_chapter_page == 1)
        sec.read_button.click()
        assert _wait_until(qapp, lambda: sec.stack.currentWidget() is sec.reader and sec._chapter.id == "ch-3")
        assert sec.reader.canvas.current == 3

        # Fullscreen overlay invariance: chapter_prompt_bar never resizes canvas on fullscreen hover
        sec.reader.set_fullscreen(True)
        _flush_qt(qapp)
        full_sz = sec.reader.canvas.size()
        ev_bot = QMouseEvent(
            QEvent.MouseMove,
            QPointF(120, sec.reader.height() - 6),
            QPointF(120, sec.reader.height() - 6),
            Qt.NoButton,
            Qt.NoButton,
            Qt.NoModifier,
        )
        QApplication.sendEvent(sec.reader.canvas.viewport(), ev_bot)
        _flush_qt(qapp)
        assert sec.reader.canvas.size() == full_sz
        sec.reader.set_fullscreen(False)
        _flush_qt(qapp)

        # Bounded LRU pixmap cache intact under 24-page strip chapter
        md.page_count_override["ch-1"] = 24
        sec.reader.canvas.set_texture_cache_limits(max_pages=6, max_bytes=32 << 20)
        sec._open_chapter(md.ch_pages[1][0], start=0)
        assert _wait_until(qapp, lambda: sec._chapter.id == "ch-1" and len(sec.reader.canvas.pages) == 24)
        sec.reader._configure(mode="strip")
        assert _wait_until(qapp, lambda: sec.reader.canvas.cached_pixmap(0) is not None)
        sec.reader.canvas.goto(20)
        assert _wait_until(qapp, lambda: sec.reader.canvas.cached_pixmap(20) is not None)
        assert sec.reader.canvas.texture_cache_count() <= 6
        assert sec.reader.canvas.cached_pixmap(0) is None
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 4. Offscreen visual proof screenshots


def test_capture_s28_p5_and_comic_reader_screenshots(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    capture = os.environ.get("S28_CAPTURE_SCREENS") == "1"
    out_dirs = [Path(r"D:\cozone-build\verify-115\screens")] if capture else [tmp_path / "screens"]
    brain_dir = os.environ.get("S28_BRAIN_DIR", "").strip()
    if brain_dir:
        out_dirs.append(Path(brain_dir))
    for d in out_dirs:
        d.mkdir(parents=True, exist_ok=True)

    # 1. P5 showcase: 36 items, cached items with "本地直放" badge, scrolled > 2 viewports -> "回到顶部" + status pill
    p5_items = [
        _p5_item(
            f"s28-{i:02d}",
            f"精选片库示例 #{i + 1:02d} · 4K 蓝光正片",
            badge="已购" if i % 4 == 0 else ("免费" if i % 2 == 0 else "58币"),
            dur=f"{32 + (i % 25):02d}:{10 + (i % 45):02d}",
        )
        for i in range(36)
    ]
    p5_client = _FakePagedP5Client({1: (p5_items, True, 5, 180), 2: (p5_items[:6], True, 5, 180)})
    mgr = PortalCacheManager(state_path=tmp_path / "shot_p5_state.json", allow_loopback_for_tests=True)
    # Seed several cards across the scrolled viewport as locally cached so "本地直放" is visible on screen
    for i in range(0, 36, 3):
        _seed_cached_p5_video(mgr, tmp_path, f"s28-{i:02d}", f"精选片库示例 #{i + 1:02d}")

    p5_sec = DbP5VodSection(client=p5_client, cache_manager=mgr)
    p5_sec.resize(1080, 680)
    p5_sec.show()

    # 2. Comic Reader showcase: last page with next-chapter prompt bar + reading-mode indicator pill
    reader = ComicReader()
    reader.resize(1080, 680)
    reader.show()

    captured_pix: dict[str, QPixmap] = {}
    try:
        p5_sec.on_enter()
        assert _wait_until(qapp, lambda: p5_sec.body_stack.currentWidget() is p5_sec.card_view and p5_sec.card_model.rowCount() == 36)
        _flush_qt(qapp)
        # Keep desensitized label text in rendered visual screenshots (no machine temp path)
        p5_sec._cache_dir_label.set_full("缓存目录：默认")

        # Pre-populate covers so cards look rich and crisp
        for idx, it in enumerate(p5_items):
            pal = p5_client._cover_palette[idx % len(p5_client._cover_palette)]
            img = QImage.fromData(_make_image_bytes(480, 270, pal, f"P5 #{idx + 1:02d}"))
            p5_sec.card_model.set_cover_image(it.cover_url, img, animate=False)

        # Scroll past 2 viewports (keeping below 78% infinite-scroll trigger so page 1 stays settled with "向下滚动自动加载更多")
        sb = p5_sec.card_view.verticalScrollBar()
        thresh = p5_sec._back_to_top_threshold_px()
        scroll_pos = min(int(sb.maximum() * 0.72), max(thresh + 16, thresh))
        if scroll_pos < thresh:
            scroll_pos = min(sb.maximum(), thresh + 16)
        sb.setValue(scroll_pos)
        _flush_qt(qapp)
        assert p5_sec.back_to_top_btn.isVisible() is True
        assert p5_sec.scroll_status_pill.isVisible() is True

        for theme_name in ("obsidian", "alabaster"):
            studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
            _flush_qt(qapp)
            p5_sec.card_view.viewport().update()
            _flush_qt(qapp)

            p5_pix = p5_sec.grab()
            assert not p5_pix.isNull()
            captured_pix[f"p5_{theme_name}"] = p5_pix
            for d in out_dirs:
                assert p5_pix.save(str(d / f"S28_p5_{theme_name}.png"), "PNG")

            def _make_comic_panel_bytes(idx: int, dark: bool) -> bytes:
                img = QImage(420, 560, QImage.Format_RGB32)
                bg = QColor(28, 34, 48) if dark else QColor(238, 241, 246)
                panel = QColor(42, 52, 74) if dark else QColor(250, 251, 253)
                ink = QColor(226, 232, 240) if dark else QColor(30, 41, 59)
                border = QColor(86, 102, 132) if dark else QColor(180, 190, 206)
                img.fill(bg)
                p = QPainter(img)
                p.setPen(border)
                p.setBrush(panel)
                p.drawRect(22, 22, 376, 180)
                p.drawRect(22, 218, 180, 150)
                p.drawRect(218, 218, 180, 150)
                p.drawRect(22, 384, 376, 154)
                f = QFont()
                f.setPointSize(16)
                f.setBold(True)
                p.setFont(f)
                p.setPen(ink)
                p.drawText(22, 22, 376, 180, Qt.AlignCenter, f"第 1 话 · 第 {idx + 1} 页")
                f2 = QFont()
                f2.setPointSize(11)
                p.setFont(f2)
                p.drawText(22, 218, 180, 150, Qt.AlignCenter, "PANEL A")
                p.drawText(218, 218, 180, 150, Qt.AlignCenter, "PANEL B")
                p.drawText(22, 384, 376, 154, Qt.AlignCenter, "CHAPTER END")
                p.end()
                ba = QByteArray()
                buf = QBuffer(ba)
                buf.open(QIODevice.WriteOnly)
                img.save(buf, "PNG")
                buf.close()
                return bytes(ba.data())

            is_dark = theme_name == "obsidian"
            reader.open(
                "第 1 话 启航 · 星海漫游记",
                _comic_pages(f"shot-{theme_name}", 6),
                lambda p, _s, d=is_dark: _make_comic_panel_bytes(p.index, d),
                start=5 if is_dark else 4,
                mode="single" if is_dark else "double",
                fit="width" if is_dark else "height",
                spread_offset=(not is_dark),
                has_prev=True,
                has_next=True,
                credit="MangaDex · 示例组",
                next_chapter_title="第 2 话 晨光",
            )
            assert _wait_until(
                qapp,
                lambda: reader.canvas.cached_pixmap(5) is not None
                and (is_dark or reader.canvas.cached_pixmap(4) is not None),
            )
            _flush_qt(qapp)
            assert reader.chapter_prompt_bar.isVisible() is True
            assert reader.mode_indicator.text() == (READING_MODE_FIT_WIDTH if is_dark else READING_MODE_DOUBLE)

            cr_pix = reader.grab()
            assert not cr_pix.isNull()
            captured_pix[f"comic_{theme_name}"] = cr_pix
            for d in out_dirs:
                assert cr_pix.save(str(d / f"S28_comic_reader_{theme_name}.png"), "PNG")

        # 2x2 overview sheet combining obsidian & alabaster P5 + Comic Reader
        w, h = 1080, 680
        gap = 12
        overview = QPixmap(w * 2 + gap * 3, h * 2 + gap * 3)
        overview.fill(QColor(24, 24, 28))
        painter = QPainter(overview)
        painter.drawPixmap(gap, gap, captured_pix["p5_obsidian"])
        painter.drawPixmap(w + gap * 2, gap, captured_pix["p5_alabaster"])
        painter.drawPixmap(gap, h + gap * 2, captured_pix["comic_obsidian"])
        painter.drawPixmap(w + gap * 2, h + gap * 2, captured_pix["comic_alabaster"])
        painter.end()
        for d in out_dirs:
            assert overview.save(str(d / "S28_p5_comic_overview.png"), "PNG")
    finally:
        reader.shutdown()
        reader.close()
        reader.deleteLater()
        p5_sec.shutdown()
        p5_sec.close()
        p5_sec.deleteLater()
        mgr.shutdown()
        _flush_qt(qapp)
