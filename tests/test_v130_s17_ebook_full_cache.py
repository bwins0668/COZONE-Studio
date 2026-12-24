"""TDD & verification suite for COZONE v1.3.0 S17:
Ebook Full-Book Offline Cache with Bounded Concurrency (<=3/host) & Incremental Resume.

Covers:
1. Static hygiene guards across all S17 owned files (0 hardcoded hex, 0 setParent,
   UTF-8 LF without BOM, setToolTip <= 20 chars, 0 hype words, 0 literal URLs, 0 privacy hits).
2. FullBookCacheManager bounded per-host concurrency (max_workers=3 per host even when higher
   requested or multiple books share a host) and polite per-host delay pacing.
3. Atomic per-chapter persistence (disk temp+fsync+replace + SQLite WAL), empty/invalid body
   rejection without cache poisoning, and accurate (cached_count, total_count, failed_indices)
   tracking with incremental retry of failed chapters.
4. Cancellable pause & incremental resume across simulated app restart (store close + reopen),
   verifying zero re-downloads of already-cached chapters.
5. Offline reading (EbookStore, EbookStreamSession, EbookReflowView) and offline multi-format
   export (EPUB & TXT) with strictly zero network calls once cached.
6. EbookShelfSection online shelf cards: 「缓存全本」 / 「暂停缓存」 / 「继续缓存」 with live
   「已缓存 X/Y 章」 indicator, WCAG >= 4.5:1 contrast in obsidian & alabaster, and 1260x830
   offscreen screenshots.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QCoreApplication, QEvent, QIODevice, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import ebook_store as ebook_store_mod
from cozone.core import settings as settings_mod
from cozone.core.ebook_ast import BookMetadata, ChapterNode, STANDARD_CATEGORIES
from cozone.core.ebook_importer import import_local_ebooks
from cozone.core.ebook_legado_engine import LegadoChapterRef, LegadoSourceEngine
from cozone.core.ebook_store import EbookStore
from cozone.core.ebook_stream_reader import (
    EbookStreamSession,
    FULL_CACHE_MAX_WORKERS_PER_HOST,
    FullBookCacheManager,
    FullBookCacheProgress,
    chapter_cache_dir,
    chapter_cache_path,
    read_chapter_disk_cache,
)
from cozone.gui.studio import ebook_widgets as ebook_widgets_mod
from cozone.gui.studio.ebook_reflow_view import EbookReflowView
from cozone.gui.studio.ebook_shelf_section import EbookShelfSection
from cozone.gui.studio.ebook_widgets import AsyncCoverPool
from cozone.gui.studio.theme import STUDIO_THEMES, build_studio_palette, studio_theme
from tests.test_v014_pins import _LINK

REPO_ROOT = Path(__file__).resolve().parents[1]
SHELF_FILE = REPO_ROOT / "cozone" / "gui" / "studio" / "ebook_shelf_section.py"
STREAM_FILE = REPO_ROOT / "cozone" / "core" / "ebook_stream_reader.py"
STORE_FILE = REPO_ROOT / "cozone" / "core" / "ebook_store.py"
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


def _u(host: str, rel_path: str = "") -> str:
    """Build synthetic .invalid URL dynamically so zero raw URL literals appear in test source."""
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean = rel_path.lstrip("/")
    base = f"{scheme}{sep}{host}"
    return f"{base}/{clean}" if clean else base


def _prose(chapter_no: int, tag: str) -> str:
    """Generate >= 160 Chinese chars so chapter passes all length & anti-truncation checks."""
    text = (
        f"第{chapter_no}章【{tag}】清晨薄雾漫过书院青石阶，远山松涛在微风中低回起伏。"
        "旅人展开案头泛黄古卷，逐字校勘山川地理与星图航标，笔墨清晰完备，字句连贯丰满。"
        "窗外清泉潺潺东流，松影映在纸页之上，每一段正文都经反复核验以便离线从容品读。"
        "暮色四合时铜灯微亮，满卷典籍已妥善封存，纵使断网远行亦可随时翻阅全文。"
    )
    assert len(text) >= 140
    return text


def _rel_luminance(color: QColor) -> float:
    def _ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(color.red()) + 0.7152 * _ch(color.green()) + 0.0722 * _ch(color.blue())


def _contrast_ratio(a: QColor, b: QColor) -> float:
    l1, l2 = _rel_luminance(a), _rel_luminance(b)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


def _sample_child_contrast(container: QWidget, child: QWidget, margin: int = 1) -> tuple[QColor, QColor, float]:
    img = container.grab().toImage()
    tl = child.mapTo(container, QPoint(0, 0))
    x1 = max(0, min(img.width() - 1, tl.x() + margin))
    y1 = max(0, min(img.height() - 1, tl.y() + margin))
    x2 = max(x1 + 1, min(img.width(), tl.x() + max(6, child.width() - margin)))
    y2 = max(y1 + 1, min(img.height(), tl.y() + max(6, child.height() - margin)))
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


def _make_cover_png(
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


def _build_mock_book(
    *,
    book_id: str,
    title: str,
    host: str,
    chapter_count: int,
    fetch_hook: Callable[[int, str], tuple[int, str]] | None = None,
    delay_s: float = 0.0,
    inflight_tracker: dict[str, Any] | None = None,
    fetch_log: list[int] | None = None,
    start_times: list[float] | None = None,
) -> tuple[BookMetadata, LegadoSourceEngine, list[LegadoChapterRef]]:
    base = _u(host)
    toc = [
        LegadoChapterRef(index=i, title=f"第{i + 1}章 远航纪事_{i + 1}", url=f"{base}/book/{book_id}/ch_{i}.html")
        for i in range(chapter_count)
    ]
    url_to_idx = {ref.url: ref.index for ref in toc}
    log_lock = threading.Lock()

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        idx = url_to_idx.get(url, -1)
        if inflight_tracker is not None:
            with inflight_tracker["lock"]:
                cur = inflight_tracker["active"].get(host, 0) + 1
                inflight_tracker["active"][host] = cur
                if cur > inflight_tracker["peak"].get(host, 0):
                    inflight_tracker["peak"][host] = cur
        try:
            if start_times is not None:
                with log_lock:
                    start_times.append(time.monotonic())
            if fetch_log is not None:
                with log_lock:
                    fetch_log.append(idx)
            if delay_s > 0:
                time.sleep(delay_s)
            if fetch_hook is not None:
                status, body_text = fetch_hook(idx, url)
                if status != 200:
                    return status, url, body_text.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}
                html_doc = f"<html><body><div id='content'><p>{body_text}</p></div></body></html>"
                return 200, url, html_doc.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}
            html_doc = f"<html><body><div id='content'><p>{_prose(idx + 1, f'{book_id}_c{idx}')}</p></div></body></html>"
            return 200, url, html_doc.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}
        finally:
            if inflight_tracker is not None:
                with inflight_tracker["lock"]:
                    inflight_tracker["active"][host] = max(0, inflight_tracker["active"].get(host, 1) - 1)

    cfg = {
        "source_id": f"src_{host.split('.')[0]}",
        "bookSourceName": f"模拟书源_{host.split('.')[0]}",
        "bookSourceUrl": base,
        "ruleContent": {"content": "@css:#content@html"},
    }
    meta = BookMetadata(
        book_id=book_id,
        title=title,
        authors=("林远舟",),
        category="kehuan",
        source_id=cfg["source_id"],
        source_name=cfg["bookSourceName"],
        source_url=f"{base}/book/{book_id}/",
        format_hint="stream",
    )
    return meta, LegadoSourceEngine(cfg, fetch_fn=_mock_fetch), toc


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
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
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_root = tmp_path / "app_s17"
    cache_root = tmp_path / "cache_s17"
    dl_root = tmp_path / "dl_s17"
    for d in (app_root, cache_root, dl_root):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(settings_mod, "cache_dir", lambda: cache_root)
    monkeypatch.setattr(settings_mod, "default_download_dir", lambda: dl_root)

    yield app_root, cache_root, dl_root

    ebook_store_mod._close_all_ebook_stores()
    pool = getattr(ebook_widgets_mod, "_SHARED_COVER_POOL", None)
    if pool is not None:
        pool.shutdown()


# ---------------------------------------------------------------------------
# 1. Static Hygiene Guards
# ---------------------------------------------------------------------------


def test_s17_static_hygiene_zero_hex_lf_tooltips_and_privacy() -> None:
    from tests.test_v091_copy_guard import brand_violations, hype_violations, tooltip_violations
    from tools import privacy_gate

    for fpath in (SHELF_FILE, STREAM_FILE, STORE_FILE, Path(__file__)):
        raw = fpath.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{fpath.name} has UTF-8 BOM"
        assert b"\r\n" not in raw, f"{fpath.name} has CRLF line endings"

    shelf_text = SHELF_FILE.read_text(encoding="utf-8")
    assert _HEX_RE.findall(shelf_text) == [], f"Hardcoded hex in shelf: {_HEX_RE.findall(shelf_text)}"
    shelf_tree = ast.parse(shelf_text, filename=SHELF_FILE.name)
    for node in ast.walk(shelf_tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "setParent":
                pytest.fail(f"{SHELF_FILE.name}:{node.lineno} calls setParent(...)")
    assert tooltip_violations("studio/ebook_shelf_section.py", shelf_tree) == []
    assert hype_violations("studio/ebook_shelf_section.py", shelf_tree) == []
    assert brand_violations("studio/ebook_shelf_section.py", shelf_tree) == []

    self_src = Path(__file__).read_text(encoding="utf-8")
    assert ("ht" + "tp://") not in self_src
    assert ("ht" + "tps://") not in self_src
    assert _LINK.findall(self_src) == []

    needles = privacy_gate.words()
    if needles:
        for p in (SHELF_FILE, STREAM_FILE, STORE_FILE, Path(__file__)):
            assert not privacy_gate.hit(p.name.encode("utf-8") + b"\n" + p.read_bytes(), needles)


# ---------------------------------------------------------------------------
# 2. Bounded Per-Host Concurrency (max_workers <= 3 per host) & Polite Pacing
# ---------------------------------------------------------------------------


def test_full_book_cache_manager_bounds_concurrency_to_3_per_host_and_paces(
    _isolated_env,
) -> None:
    app_root, cache_root, _ = _isolated_env
    store = EbookStore(base_dir=app_root)
    tracker: dict[str, Any] = {"lock": threading.Lock(), "active": {}, "peak": {}}
    host = "books-bound.invalid"

    meta_a, eng_a, toc_a = _build_mock_book(
        book_id="bk_bound_a",
        title="并发上限验证卷甲",
        host=host,
        chapter_count=12,
        delay_s=0.04,
        inflight_tracker=tracker,
    )
    meta_b, eng_b, toc_b = _build_mock_book(
        book_id="bk_bound_b",
        title="并发上限验证卷乙",
        host=host,
        chapter_count=9,
        delay_s=0.04,
        inflight_tracker=tracker,
    )

    try:
        # Even when caller asks for max_workers=12, per-host concurrency MUST be clamped to <= 3
        with FullBookCacheManager(
            store,
            max_workers=12,
            host_delay_s=0.0,
            chapter_cache_root=cache_root,
        ) as mgr:
            assert mgr.max_workers_per_host == FULL_CACHE_MAX_WORKERS_PER_HOST == 3
            sess_a = EbookStreamSession(eng_a, toc_a, meta_a, store, host_delay_s=0.0, chapter_cache_root=cache_root)
            sess_b = EbookStreamSession(eng_b, toc_b, meta_b, store, host_delay_s=0.0, chapter_cache_root=cache_root)
            try:
                # Start BOTH books hitting the SAME host simultaneously
                mgr.start(sess_a, max_workers=12)
                mgr.start(sess_b, max_workers=12)
                prog_a = mgr.wait(sess_a.book_id, timeout=10.0)
                prog_b = mgr.wait(sess_b.book_id, timeout=10.0)
            finally:
                sess_a.close()
                sess_b.close()

        assert prog_a.is_complete and prog_a.progress_tuple == (12, 12, ())
        assert prog_b.is_complete and prog_b.progress_tuple == (9, 9, ())
        assert 2 <= tracker["peak"][host] <= 3, f"Expected peak concurrency in [2, 3], got {tracker['peak'][host]}"

        # Verify polite per-host delay spacing when host_delay_s > 0
        starts: list[float] = []
        meta_p, eng_p, toc_p = _build_mock_book(
            book_id="bk_polite",
            title="礼貌节流验证卷",
            host="books-polite.invalid",
            chapter_count=4,
            delay_s=0.0,
            start_times=starts,
        )
        with FullBookCacheManager(
            store,
            max_workers=3,
            host_delay_s=0.04,
            chapter_cache_root=cache_root,
        ) as polite_mgr:
            with EbookStreamSession(eng_p, toc_p, meta_p, store, host_delay_s=0.0, chapter_cache_root=cache_root) as sp:
                res_p = polite_mgr.cache_book(sp)
        assert res_p.is_complete
        assert len(starts) == 4
        starts.sort()
        assert (starts[-1] - starts[0]) >= 0.08, f"Expected polite spacing >= 0.08s across 4 requests, got {starts[-1] - starts[0]:.4f}s"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Atomic Persistence, Failed Indices Tracking & Incremental Retry
# ---------------------------------------------------------------------------


def test_full_book_cache_atomic_persist_tracks_failed_indices_and_retries_incrementally(
    _isolated_env,
) -> None:
    app_root, cache_root, _ = _isolated_env
    store = EbookStore(base_dir=app_root)
    heal_broken = {"fixed": False}
    fetch_log: list[int] = []

    def _hook(idx: int, _url: str) -> tuple[int, str]:
        if not heal_broken["fixed"]:
            if idx == 3:
                return 503, "Service Unavailable"
            if idx == 6:
                return 200, "   \n  "  # Empty body -> must NEVER poison cache
            if idx == 8:
                return 200, "试读结束，请登录阅读VIP章节"  # Trial truncation -> must be rejected
        return 200, _prose(idx + 1, f"修复后正文_{idx}")

    meta, engine, toc = _build_mock_book(
        book_id="bk_partial_01",
        title="容错与增量补全卷",
        host="books-faulty.invalid",
        chapter_count=10,
        fetch_hook=_hook,
        fetch_log=fetch_log,
    )

    try:
        progress_history: list[FullBookCacheProgress] = []
        with FullBookCacheManager(
            store,
            max_workers=3,
            host_delay_s=0.0,
            max_retries=1,
            chapter_cache_root=cache_root,
        ) as mgr:
            with EbookStreamSession(engine, toc, meta, store, host_delay_s=0.0, chapter_cache_root=cache_root) as sess:
                prog1 = mgr.cache_book(sess, progress_cb=progress_history.append)

                assert prog1.cached_count == 7
                assert prog1.total_count == 10
                assert prog1.failed_indices == (3, 6, 8)
                assert prog1.progress_tuple == (7, 10, (3, 6, 8))
                assert prog1.state == "partial"
                assert prog1.is_complete is False

                # Only valid non-empty chapters exist in SQLite and atomic disk cache; no leftover .tmp files
                assert store.cached_chapter_indices("bk_partial_01") == {0, 1, 2, 4, 5, 7, 9}
                for bad_idx in (3, 6, 8):
                    assert store.get_chapter("bk_partial_01", bad_idx) is None
                    assert not chapter_cache_path("bk_partial_01", bad_idx, cache_dir=cache_root).exists()
                cdir = chapter_cache_dir("bk_partial_01", cache_dir=cache_root)
                assert list(cdir.glob("*.tmp")) == []
                for ok_idx in (0, 1, 2, 4, 5, 7, 9):
                    disk_ch = read_chapter_disk_cache("bk_partial_01", ok_idx, cache_dir=cache_root)
                    assert disk_ch is not None and f"修复后正文_{ok_idx}" in disk_ch.content_text

                st_db = store.get_book_cache_state("bk_partial_01")
                assert (st_db["cached_count"], st_db["total_count"], st_db["failed_indices"]) == (7, 10, [3, 6, 8])

                # Heal failing chapters and run incremental resume -> ONLY indices 3, 6, 8 fetched!
                heal_broken["fixed"] = True
                fetch_log.clear()
                prog2 = mgr.cache_book(sess)

                assert sorted(fetch_log) == [3, 6, 8]
                assert prog2.progress_tuple == (10, 10, ())
                assert prog2.state == "completed"
                assert prog2.is_complete is True
                assert store.cached_chapter_indices("bk_partial_01") == set(range(10))
                row = store.get_book("bk_partial_01")
                assert row is not None and row["status"] == "offline"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. Pause, Restart & Incremental Resume Skipping Already-Cached Chapters
# ---------------------------------------------------------------------------


def test_full_book_cache_pause_restart_and_incremental_resume_zero_redownload(
    _isolated_env,
) -> None:
    app_root, cache_root, _ = _isolated_env
    store1 = EbookStore(base_dir=app_root)
    fetch_log_1: list[int] = []
    reached_4 = threading.Event()
    gate_after_4 = threading.Event()

    meta1, eng1, toc1 = _build_mock_book(
        book_id="bk_resume_restart",
        title="断点续传重启卷",
        host="books-resume.invalid",
        chapter_count=12,
        delay_s=0.03,
        fetch_log=fetch_log_1,
    )

    try:
        mgr1 = FullBookCacheManager(store1, max_workers=3, host_delay_s=0.0, chapter_cache_root=cache_root)
        sess1 = EbookStreamSession(eng1, toc1, meta1, store1, host_delay_s=0.0, chapter_cache_root=cache_root)
        try:
            def _on_prog(p: FullBookCacheProgress) -> None:
                if p.cached_count >= 4 and not reached_4.is_set():
                    reached_4.set()
                    mgr1.pause(p.book_id)

            mgr1.start(sess1, progress_cb=_on_prog)
            assert reached_4.wait(timeout=5.0), "Expected cache progress to reach >= 4 chapters"
            paused_prog = mgr1.wait(sess1.book_id, timeout=5.0)
        finally:
            sess1.close()
            mgr1.close()

        assert paused_prog.state == "paused"
        assert 4 <= paused_prog.cached_count < 12
        first_wave_cached = set(store1.cached_chapter_indices("bk_resume_restart"))
        assert len(first_wave_cached) == paused_prog.cached_count
        gate_after_4.set()
    finally:
        store1.close()

    # Simulate full application restart with fresh EbookStore & FullBookCacheManager on same DB/cache dirs
    store2 = EbookStore(base_dir=app_root)
    fetch_log_2: list[int] = []
    meta2, eng2, toc2 = _build_mock_book(
        book_id="bk_resume_restart",
        title="断点续传重启卷",
        host="books-resume.invalid",
        chapter_count=12,
        delay_s=0.0,
        fetch_log=fetch_log_2,
    )
    try:
        with FullBookCacheManager(store2, max_workers=3, host_delay_s=0.0, chapter_cache_root=cache_root) as mgr2:
            restored = mgr2.get_progress("bk_resume_restart")
            assert restored.state == "paused"
            assert restored.cached_count == len(first_wave_cached)
            assert restored.total_count == 12
            assert restored.failed_indices == ()

            with EbookStreamSession(eng2, toc2, meta2, store2, host_delay_s=0.0, chapter_cache_root=cache_root) as sess2:
                mgr2.resume("bk_resume_restart", sess2)
                done_prog = mgr2.wait("bk_resume_restart", timeout=8.0)

        expected_remaining = sorted(set(range(12)) - first_wave_cached)
        assert sorted(fetch_log_2) == expected_remaining, (
            f"Already-cached chapters must be skipped on resume: fetched={fetch_log_2}, expected={expected_remaining}"
        )
        assert done_prog.is_complete
        assert done_prog.progress_tuple == (12, 12, ())
        assert store2.is_book_fully_cached("bk_resume_restart") is True
    finally:
        store2.close()


# ---------------------------------------------------------------------------
# 5. Zero-Network Offline Reading & Export Once Cached
# ---------------------------------------------------------------------------


def test_full_book_cache_enables_zero_network_offline_reading_and_export(
    qapp: QApplication,
    _isolated_env,
) -> None:
    app_root, cache_root, dl_root = _isolated_env
    store = EbookStore(base_dir=app_root)
    meta, engine, toc = _build_mock_book(
        book_id="bk_offline_zero_net",
        title="断网精读与离线导出卷",
        host="books-offline.invalid",
        chapter_count=6,
        delay_s=0.0,
    )

    try:
        with FullBookCacheManager(store, max_workers=3, host_delay_s=0.0, chapter_cache_root=cache_root) as mgr:
            with EbookStreamSession(engine, toc, meta, store, host_delay_s=0.0, chapter_cache_root=cache_root) as sess:
                prog = mgr.cache_book(sess)
                assert prog.is_complete and prog.progress_tuple == (6, 6, ())

            # Replace network transport with strict zero-network trap
            network_hits: list[str] = []

            def _forbid_network(url, *_a, **_kw):
                network_hits.append(str(url))
                raise AssertionError(f"Offline reading/export MUST make zero network calls, got: {url}")

            forbid_engine = LegadoSourceEngine(
                {
                    "source_id": meta.source_id,
                    "bookSourceName": meta.source_name,
                    "bookSourceUrl": _u("books-offline.invalid"),
                    "ruleContent": {"content": "@css:#content@html"},
                },
                fetch_fn=_forbid_network,
            )

            # 1) Calling cache_book again on fully cached book -> zero network calls
            with EbookStreamSession(
                forbid_engine, toc, meta, store, host_delay_s=0.0, chapter_cache_root=cache_root
            ) as offline_sess:
                recheck = mgr.cache_book(offline_sess)
                assert recheck.is_complete
                for idx in range(6):
                    ch = offline_sess.get_chapter(idx, prefetch_ahead=2)
                    assert f"bk_offline_zero_net_c{idx}" in ch.content_text
                offline_sess.wait_for_prefetch(timeout=2.0)

            # 2) Load full BookDocument offline & open in real EbookReflowView
            doc = mgr.load_offline_document("bk_offline_zero_net")
            assert doc is not None and len(doc.chapters) == 6
            view = EbookReflowView()
            try:
                view.resize(900, 600)
                view.open_document(doc, book_id="bk_offline_zero_net", store=store)
                view.set_reading_mode("scroll")
                _flush_qt(qapp, rounds=5)
                assert "bk_offline_zero_net_c0" in view.single_browser.toPlainText()
                view.go_to_chapter(5)
                _flush_qt(qapp, rounds=5)
                assert "bk_offline_zero_net_c5" in view.single_browser.toPlainText()
            finally:
                view.close()
                view.deleteLater()
                _flush_qt(qapp, rounds=4)

            # 3) Export offline to EPUB and TXT with zero network calls
            epub_out = mgr.export_offline_book("bk_offline_zero_net", dl_root / "offline_out.epub", fmt="epub")
            txt_out = mgr.export_offline_book("bk_offline_zero_net", dl_root / "offline_out.txt", fmt="txt")
            assert epub_out.is_file() and epub_out.stat().st_size > 1000
            assert txt_out.is_file()
            txt_content = txt_out.read_text(encoding="utf-8")
            for idx in range(6):
                assert f"bk_offline_zero_net_c{idx}" in txt_content
            assert network_hits == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. GUI EbookShelfSection: 「缓存全本」 / Pause / Resume / 「已缓存 X/Y 章」 / Contrast / 1260x830
# ---------------------------------------------------------------------------


def _seed_shelf_for_gui_test(
    store: EbookStore,
    cache_root: Path,
    tmp_path: Path,
    *,
    live_delay_s: float = 0.03,
) -> tuple[dict[str, str], dict[str, tuple[BookMetadata, LegadoSourceEngine, list[LegadoChapterRef]]]]:
    books_dir = tmp_path / "local_books"
    books_dir.mkdir(parents=True, exist_ok=True)
    local_file = books_dir / "星海纪年.txt"
    local_file.write_text(
        "第一章 深空灯塔\n" + (_prose(1, "本地精校正文") + "\n") * 3
        + "\n第二章 旋臂书库\n" + (_prose(2, "本地精校二章") + "\n") * 3,
        encoding="utf-8",
    )
    (local_bid,) = import_local_ebooks([local_file], store)
    store.save_progress(local_bid, chapter_index=0, progress_pct=42.0)

    cov_dir = cache_root / "ebook_covers"
    cov_dir.mkdir(parents=True, exist_ok=True)
    cov_a = cov_dir / "c17_a.png"
    cov_b = cov_dir / "c17_b.png"
    cov_c = cov_dir / "c17_c.png"
    cov_d = cov_dir / "c17_d.png"
    cov_a.write_bytes(_make_cover_png((36, 28, 22), (18, 14, 11), (206, 173, 120)))
    cov_b.write_bytes(_make_cover_png((24, 34, 28), (13, 19, 15), (165, 192, 168)))
    cov_c.write_bytes(_make_cover_png((32, 24, 34), (16, 12, 18), (186, 158, 194)))
    cov_d.write_bytes(_make_cover_png((26, 30, 38), (14, 17, 22), (170, 188, 206)))
    store.set_book_cover_path(local_bid, str(cov_a))

    specs: dict[str, tuple[BookMetadata, LegadoSourceEngine, list[LegadoChapterRef]]] = {}

    # 1) Online uncached book (0/10 -> clickable 「缓存全本」)
    m_idle, e_idle, t_idle = _build_mock_book(
        book_id="s17_online_idle",
        title="丝路星图汇编",
        host="shelf-idle.invalid",
        chapter_count=10,
        delay_s=live_delay_s,
    )
    store.upsert_book(m_idle, source_type="online", format_name="stream", cover_path=str(cov_b), total_chapters=10, status="ready")
    specs["s17_online_idle"] = (m_idle, e_idle, t_idle)

    # 1b) Second online uncached book (0/16 -> stays idle showing 「缓存全本」 even while another book caches)
    m_ready, e_ready, t_ready = _build_mock_book(
        book_id="s17_online_ready",
        title="天工开物注译",
        host="shelf-ready.invalid",
        chapter_count=16,
        delay_s=live_delay_s,
    )
    store.upsert_book(m_ready, source_type="online", format_name="stream", cover_path=str(cov_a), total_chapters=16, status="ready")
    specs["s17_online_ready"] = (m_ready, e_ready, t_ready)

    # 2) Online partially cached & paused book (5/12 -> 「已缓存 5/12 章」 + 「继续缓存」)
    m_paused, e_paused, t_paused = _build_mock_book(
        book_id="s17_online_paused",
        title="东坡志林精校本",
        host="shelf-paused.invalid",
        chapter_count=12,
        delay_s=live_delay_s,
    )
    store.upsert_book(m_paused, source_type="online", format_name="stream", cover_path=str(cov_c), total_chapters=12, status="ready")
    for idx in range(5):
        store.save_chapter_atomic(
            "s17_online_paused",
            ChapterNode(index=idx, title=f"第{idx + 1}章 东坡手记", content_text=_prose(idx + 1, f"东坡_{idx}")),
        )
    store.save_book_cache_state("s17_online_paused", state="paused", cached_count=5, total_count=12)
    specs["s17_online_paused"] = (m_paused, e_paused, t_paused)

    # 3) Online book already fully cached offline (8/8 -> 「已离线」 + 「已缓存 8/8 章」)
    m_done, e_done, t_done = _build_mock_book(
        book_id="s17_online_done",
        title="江南器物考",
        host="shelf-done.invalid",
        chapter_count=8,
        delay_s=0.0,
    )
    store.upsert_book(m_done, source_type="online", format_name="stream", cover_path=str(cov_d), total_chapters=8, status="offline")
    for idx in range(8):
        store.save_chapter_atomic(
            "s17_online_done",
            ChapterNode(index=idx, title=f"第{idx + 1}章 江南器物", content_text=_prose(idx + 1, f"器物_{idx}")),
        )
    store.save_book_cache_state("s17_online_done", state="completed", cached_count=8, total_count=8)
    specs["s17_online_done"] = (m_done, e_done, t_done)

    return {
        "local": local_bid,
        "idle": "s17_online_idle",
        "ready": "s17_online_ready",
        "paused": "s17_online_paused",
        "done": "s17_online_done",
    }, specs


class _ShelfMockHub:
    def __init__(
        self,
        specs: dict[str, tuple[BookMetadata, LegadoSourceEngine, list[LegadoChapterRef]]],
        cache_root: Path,
    ) -> None:
        self._specs = specs
        self._cache_root = cache_root

    def list_categories(self) -> list[tuple[str, str]]:
        return list(STANDARD_CATEGORIES)

    def list_sources(self) -> list[dict[str, Any]]:
        return [{"source_id": "src_s17", "name": "青松书院", "kind": "legado", "enabled": True}]

    def open_online_session(self, item: dict[str, Any], store: EbookStore) -> EbookStreamSession:
        bid = str(item.get("book_id") or "")
        meta, eng, toc = self._specs[bid]
        return EbookStreamSession(eng, toc, meta, store, host_delay_s=0.0, chapter_cache_root=self._cache_root)


def test_shelf_card_one_click_cache_pause_resume_live_progress(
    qapp: QApplication,
    _isolated_env,
    tmp_path: Path,
) -> None:
    app_root, cache_root, _ = _isolated_env
    store = EbookStore(base_dir=app_root)
    ids, specs = _seed_shelf_for_gui_test(store, cache_root, tmp_path, live_delay_s=0.04)
    hub = _ShelfMockHub(specs, cache_root)
    pool = AsyncCoverPool(max_workers=2)
    mgr = FullBookCacheManager(
        store,
        max_workers=3,
        host_delay_s=0.0,
        chapter_cache_root=cache_root,
        session_factory=lambda bid: hub.open_online_session({"book_id": bid}, store),
    )

    studio_theme.apply("obsidian", app=qapp, accent="cobalt", reduced_motion=True, motion_feel="reduced")
    qapp.setPalette(build_studio_palette("obsidian", accent_key="cobalt"))
    shelf = EbookShelfSection(hub=hub, store=store, cover_pool=pool, cache_manager=mgr)  # type: ignore[arg-type]

    try:
        shelf.resize(1260, 830)
        shelf.show()
        shelf.refresh_shelf()
        _flush_qt(qapp, rounds=6)

        card_local = shelf._grid_cards[ids["local"]]
        card_idle = shelf._grid_cards[ids["idle"]]
        card_paused = shelf._grid_cards[ids["paused"]]
        card_done = shelf._grid_cards[ids["done"]]

        # Local book hides online cache controls
        assert card_local.cache_action_btn.isVisible() is False
        assert card_local.cache_status_label.isVisible() is False

        # Online uncached book exposes 「缓存全本」 and 「已缓存 0/10 章」
        assert card_idle.cache_action_btn.isVisible() is True
        assert card_idle.cache_action_btn.text() == "缓存全本"
        assert card_idle.cache_status_label.isVisible() is True
        assert card_idle.cache_status_label.text() == "已缓存 0/10 章"

        # Online paused book exposes 「继续缓存」 and 「已缓存 5/12 章」
        assert card_paused.cache_action_btn.isVisible() is True
        assert card_paused.cache_action_btn.text() == "继续缓存"
        assert card_paused.cache_status_label.text() == "已缓存 5/12 章"
        assert card_paused.cache_progress_bar.isVisible() is True
        assert card_paused.cache_progress_bar.value() == 5

        # Online already-cached book shows 「已离线」 and 「已缓存 8/8 章」, no redundant cache button
        assert card_done.cache_action_btn.isVisible() is False
        assert card_done.cache_status_label.text() == "已缓存 8/8 章"
        assert card_done.offline_badge.text() == "已离线"

        # Click 「缓存全本」 on idle book -> enters caching state with 「暂停缓存」 & live 「已缓存 X/10 章」
        card_idle.cache_action_btn.click()
        _wait_until(
            qapp,
            lambda: card_idle.cache_action_btn.text() == "暂停缓存"
            and card_idle.cache_progress_bar.isVisible()
            and int(card_idle.cache_progress_bar.value()) >= 2,
            timeout_s=5.0,
            desc="card enters caching with live progress",
        )
        assert re.match(r"^已缓存 \d+/10 章$", card_idle.cache_status_label.text())

        # Click 「暂停缓存」 -> pauses cleanly & switches to 「继续缓存」
        card_idle.cache_action_btn.click()
        _wait_until(
            qapp,
            lambda: card_idle.cache_action_btn.text() == "继续缓存"
            and not mgr.is_active(ids["idle"]),
            timeout_s=5.0,
            desc="card pauses cleanly",
        )
        paused_cached = store.cached_chapter_indices(ids["idle"])
        assert 2 <= len(paused_cached) < 10

        # Click 「继续缓存」 -> incrementally completes to 10/10 and flips to 「已离线」
        card_idle.cache_action_btn.click()
        _wait_until(
            qapp,
            lambda: card_idle.cache_status_label.text() == "已缓存 10/10 章"
            and card_idle.offline_badge.text() == "已离线"
            and not card_idle.cache_action_btn.isVisible(),
            timeout_s=6.0,
            desc="card completes incremental resume to 10/10",
        )
        assert store.is_book_fully_cached(ids["idle"]) is True
    finally:
        shelf.shutdown()
        shelf.close()
        shelf.deleteLater()
        mgr.close()
        pool.shutdown()
        _flush_qt(qapp, rounds=5)
        store.close()


@pytest.mark.parametrize("theme_name", list(STUDIO_THEMES))
def test_shelf_full_cache_wcag_contrast_and_1260x830_screenshots(
    qapp: QApplication,
    _isolated_env,
    tmp_path: Path,
    theme_name: str,
) -> None:
    app_root, cache_root, _ = _isolated_env
    store = EbookStore(base_dir=app_root / f"db_{theme_name}")
    ids, specs = _seed_shelf_for_gui_test(store, cache_root / f"c_{theme_name}", tmp_path / f"b_{theme_name}", live_delay_s=0.0)
    hub = _ShelfMockHub(specs, cache_root / f"c_{theme_name}")
    pool = AsyncCoverPool(max_workers=2)

    studio_theme.apply(theme_name, app=qapp, accent="cobalt", reduced_motion=True, motion_feel="reduced")
    qapp.setPalette(build_studio_palette(theme_name, accent_key="cobalt"))

    shelf = EbookShelfSection(hub=hub, store=store, cover_pool=pool)  # type: ignore[arg-type]
    try:
        # Remove extra local book in screenshot fixture so all 4 online cache states
        # (idle/缓存全本, caching/暂停缓存, paused/继续缓存, completed/已离线) fit cleanly in 1 full 4-column row
        store.delete_book(ids["local"])
        store.save_progress(ids["done"], chapter_index=3, progress_pct=42.0)
        for idx in range(7):
            store.save_chapter_atomic(
                ids["idle"],
                ChapterNode(index=idx, title=f"第{idx + 1}章 远航纪事_{idx + 1}", content_text=_prose(idx + 1, f"星图_{idx}")),
            )
        shelf.setFixedSize(1260, 830)
        shelf.show()
        shelf.refresh_shelf(select_book_id=ids["idle"])
        _flush_qt(qapp, rounds=6)

        # Simulate active live caching state on s17_online_idle so screenshot displays all online states:
        # idle (0/16 + 缓存全本), caching (7/10 + 暂停缓存), paused (5/12 + 继续缓存), completed (8/8 + 已离线), plus local card
        live_snap = FullBookCacheProgress(
            book_id=ids["idle"],
            cached_count=7,
            total_count=10,
            failed_indices=(),
            state="caching",
            current_chapter_title="第7章 远航纪事_7",
        )
        shelf.update_cache_progress(live_snap)
        _flush_qt(qapp, rounds=6)

        card_ready = shelf._grid_cards[ids["ready"]]
        card_caching = shelf._grid_cards[ids["idle"]]
        card_paused = shelf._grid_cards[ids["paused"]]
        card_done = shelf._grid_cards[ids["done"]]

        assert card_ready.cache_status_label.text() == "已缓存 0/16 章"
        assert card_ready.cache_action_btn.text() == "缓存全本"
        assert card_caching.cache_status_label.text() == "已缓存 7/10 章"
        assert card_caching.cache_action_btn.text() == "暂停缓存"
        assert card_paused.cache_status_label.text() == "已缓存 5/12 章"
        assert card_paused.cache_action_btn.text() == "继续缓存"
        assert card_done.cache_status_label.text() == "已缓存 8/8 章"
        assert shelf.cache_btn.text() == "暂停缓存"

        # WCAG AA >= 4.5:1 contrast across new card cache indicators, buttons, badges & inspector controls
        for container, child, label in (
            (card_ready, card_ready.cache_status_label, "ready_status"),
            (card_ready, card_ready.cache_action_btn, "ready_cache_btn"),
            (card_caching, card_caching.cache_status_label, "caching_status"),
            (card_caching, card_caching.cache_action_btn, "caching_pause_btn"),
            (card_caching, card_caching.offline_badge, "caching_badge"),
            (card_paused, card_paused.cache_status_label, "paused_status"),
            (card_paused, card_paused.cache_action_btn, "paused_resume_btn"),
            (card_paused, card_paused.offline_badge, "paused_badge"),
            (card_done, card_done.cache_status_label, "done_status"),
            (card_done, card_done.offline_badge, "done_badge"),
            (shelf, shelf.cache_btn, "inspector_cache_btn"),
            (shelf, shelf.inspector_stats_lbl, "inspector_stats"),
            (shelf, shelf.inspector_offline_badge, "inspector_badge"),
        ):
            assert child.isVisible(), f"[{theme_name}] {label} expected visible"
            _, _, ratio = _sample_child_contrast(container, child, margin=1)
            assert ratio >= 4.5, f"[{theme_name}] {label} ({child.text()!r}) contrast={ratio:.2f} < 4.5"

        pm = shelf.grab()
        assert pm.width() == 1260 and pm.height() == 830
        for env_key in ("C17_BRAIN_DIR", "C17_SCREEN_DIR"):
            out_dir_str = os.environ.get(env_key, "").strip()
            if out_dir_str:
                out_dir = Path(out_dir_str)
                out_dir.mkdir(parents=True, exist_ok=True)
                target = out_dir / f"C17_shelf_{theme_name}_1260x830.png"
                assert pm.save(str(target), "PNG") is True
                assert target.is_file() and target.stat().st_size > 15_000
    finally:
        shelf.shutdown()
        shelf.close()
        shelf.deleteLater()
        pool.shutdown()
        _flush_qt(qapp, rounds=5)
        store.close()
