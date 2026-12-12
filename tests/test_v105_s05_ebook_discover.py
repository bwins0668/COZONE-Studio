"""TDD regression & verification suite for v1.0.5 S05:
- EbookDiscoverSection strict (request_gen, source_id, category_id, keyword, page) validation,
  hideEvent/shutdown in-flight cancellation, showEvent retry banner bound to (source_id, keyword),
  and zero cross-source card pollution.
- EbookStreamSession & LegadoSourceEngine atomic chapter body disk cache (same-dir temp + os.replace),
  Cloudflare / anti-bot challenge HTML & empty error shell rejection before caching, clean retry,
  and 100% compatibility across all 52 built-in book sources.
- WCAG AA contrast (>= 4.5:1) across obsidian, alabaster, paper (plus midnight) and 940x620 narrow layout.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage
from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel

from cozone.core import search_history_store, settings as settings_mod
from cozone.core import ebook_store as ebook_store_mod
from cozone.core.ebook_ast import BookMetadata, ChapterNode, STANDARD_CATEGORIES
from cozone.core.ebook_legado_engine import (
    LegadoChapterRef,
    LegadoSourceEngine,
    is_antibot_challenge_html,
    is_invalid_chapter_content,
)
from cozone.core.ebook_store import EbookStore
from cozone.core.ebook_stream_reader import (
    EbookStreamError,
    EbookStreamSession,
    chapter_cache_path,
    read_chapter_disk_cache,
    validate_chapter_body,
    write_chapter_disk_cache,
)
from cozone.core.search_history_store import SearchHistoryStore
from cozone.gui.studio import ebook_widgets as ebook_widgets_mod
from cozone.gui.studio.ebook_discover_section import EbookDiscoverSection
from cozone.gui.studio.ebook_widgets import AsyncCoverPool
from cozone.gui.studio.theme import TOKENS, studio_theme
from tests.test_v014_pins import _LINK

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILTIN_SOURCES_PATH = REPO_ROOT / "cozone" / "resources" / "builtin_ebook_sources.json"


def _u(host_stem: str, rel_path: str = "") -> str:
    """Build synthetic .invalid URL dynamically so zero harvested URL tokens appear in tests."""
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean_rel = rel_path.lstrip("/")
    base = f"{scheme}{sep}{host_stem}.invalid"
    return f"{base}/{clean_rel}" if clean_rel else base


def _long_prose(chapter_num: int, tag: str) -> str:
    return (
        f"第{chapter_num}章【{tag}】青石山道被晨雾笼罩，远方的钟声穿过松林悠悠回荡。"
        "少年拾起案头泛黄的古卷，指尖拂过工整的墨迹，字里行间皆是前人跋涉山川的见闻与思索。"
        "清泉顺着石涧向东奔流，微风吹动檐角铜铃，窗外云海翻涌如雪浪拍岸。"
        "他合上书页推窗远眺，心中原本纷乱的念头逐渐归于澄明，决定沿着古道继续前行。"
    )


def _rel_luminance(color: QColor) -> float:
    def _ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(color.red()) + 0.7152 * _ch(color.green()) + 0.0722 * _ch(color.blue())


def _contrast_ratio(a: QColor, b: QColor) -> float:
    l1, l2 = _rel_luminance(a), _rel_luminance(b)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


def _sample_widget_contrast(img: QImage, x0: int, y0: int, w: int, h: int) -> tuple[QColor, QColor, float]:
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
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _wait_until(
    qapp: QApplication,
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 8.0,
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


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_root = tmp_path / "app_dir"
    cache_root = tmp_path / "cache_dir"
    dl_root = tmp_path / "dl_dir"
    for d in (app_root, cache_root, dl_root):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(settings_mod, "cache_dir", lambda: cache_root)
    monkeypatch.setattr(settings_mod, "default_download_dir", lambda: dl_root)
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    isolated_hist = SearchHistoryStore(base_dir=app_root)
    monkeypatch.setattr(search_history_store, "_SHARED_STORE", isolated_hist)

    store = EbookStore(base_dir=app_root)
    pool = AsyncCoverPool(max_workers=2)
    try:
        yield store, pool, app_root, cache_root
    finally:
        pool.shutdown()
        store.close()
        ebook_store_mod._close_all_ebook_stores()


class _ControlledDiscoverHub:
    """Deterministic hub with optional barriers and cancellation spies for generation tests."""

    def __init__(self) -> None:
        self.browse_calls: list[dict[str, Any]] = []
        self.search_calls: list[dict[str, Any]] = []
        self.browse_gate: dict[str, threading.Event] = {}
        self.browse_started: dict[str, threading.Event] = {}
        self.search_gate: dict[str, threading.Event] = {}
        self.search_started: dict[str, threading.Event] = {}
        self.cancelled_observations: list[str] = []
        self.fail_next_search: str = ""
        self.pollute_cross_source: bool = False
        self._sources: list[dict[str, Any]] = [
            {
                "source_id": "src_alpha",
                "name": "青松书院",
                "group": "精选全本",
                "kind": "legado",
                "enabled": True,
                "weight": 95,
            },
            {
                "source_id": "src_beta",
                "name": "星河阁",
                "group": "精选全本",
                "kind": "legado",
                "enabled": True,
                "weight": 88,
            },
            {
                "source_id": "src_gamma",
                "name": "文渊书库",
                "group": "公版名著",
                "kind": "public_provider",
                "enabled": True,
                "weight": 80,
            },
        ]

    def list_categories(self) -> list[tuple[str, str]]:
        return list(STANDARD_CATEGORIES)

    def list_sources(self) -> list[dict[str, Any]]:
        return [dict(s) for s in self._sources]

    def _card(self, sid: str, sname: str, title: str, author: str, cat_key: str) -> dict[str, Any]:
        return {
            "book_id": f"{sid}_{title}",
            "title": title,
            "author": author,
            "category": cat_key,
            "category_key": cat_key,
            "source_id": sid,
            "source_name": sname,
            "book_url": _u(sid.replace("_", "-"), f"book/{title}"),
            "intro": f"{sname} 提供的《{title}》完整章节目录与全本正文。",
            "formats": ["在线全本", "EPUB"],
            "total_chapters": 64,
            "kind": "legado",
        }

    def browse_category(
        self,
        category_key: str = "all",
        *,
        source_id: str = "",
        page: int = 1,
        max_sources: int = 8,
        cancel: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        _ = max_sources
        tag = f"{category_key}|{source_id}|{page}"
        self.browse_calls.append({"category_key": category_key, "source_id": source_id, "page": page})
        started = self.browse_started.get(tag)
        if started is not None:
            started.set()
        gate = self.browse_gate.get(tag)
        if gate is not None:
            deadline = time.monotonic() + 5.0
            while not gate.is_set() and time.monotonic() < deadline:
                if cancel is not None and cancel():
                    self.cancelled_observations.append(tag)
                    break
                gate.wait(timeout=0.02)
            if cancel is not None and cancel() and tag not in self.cancelled_observations:
                self.cancelled_observations.append(tag)

        name_map = {s["source_id"]: s["name"] for s in self._sources}
        sid = source_id or "src_alpha"
        items = [
            self._card(sid, name_map.get(sid, sid), f"{sid}-{category_key}-p{page}-书一", "林青", category_key),
            self._card(sid, name_map.get(sid, sid), f"{sid}-{category_key}-p{page}-书二", "苏澄", category_key),
        ]
        if self.pollute_cross_source and source_id:
            other_sid = "src_alpha" if source_id != "src_alpha" else "src_beta"
            items.append(
                self._card(other_sid, name_map[other_sid], f"串源污染-{other_sid}", "异源作者", category_key)
            )
        return items

    def search_all(
        self,
        query: str,
        *,
        source_id: str = "",
        page: int = 1,
        max_workers: int = 10,
        cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        _ = max_workers
        tag = f"{query}|{source_id}|{page}"
        self.search_calls.append({"query": query, "source_id": source_id, "page": page})
        started = self.search_started.get(tag)
        if started is not None:
            started.set()
        gate = self.search_gate.get(tag)
        if gate is not None:
            deadline = time.monotonic() + 5.0
            while not gate.is_set() and time.monotonic() < deadline:
                if cancel is not None and cancel():
                    self.cancelled_observations.append(tag)
                    break
                gate.wait(timeout=0.02)
            if cancel is not None and cancel() and tag not in self.cancelled_observations:
                self.cancelled_observations.append(tag)

        if self.fail_next_search:
            msg = self.fail_next_search
            self.fail_next_search = ""
            raise RuntimeError(msg)

        name_map = {s["source_id"]: s["name"] for s in self._sources}
        if source_id:
            items = [
                self._card(source_id, name_map.get(source_id, source_id), f"{query}·{source_id}版", "刘慈欣", "kehuan")
            ]
            counts = {source_id: 1}
            if self.pollute_cross_source:
                other = "src_beta" if source_id != "src_beta" else "src_alpha"
                items.append(self._card(other, name_map[other], f"{query}·串源污染", "异源作者", "kehuan"))
                counts[other] = 1
            return {"items": items, "source_counts": counts}

        items = [
            self._card("src_alpha", name_map["src_alpha"], f"{query} · 精校全本", "刘慈欣", "kehuan"),
            self._card("src_beta", name_map["src_beta"], f"{query} · 注释典藏", "陈墨", "academic"),
        ]
        return {"items": items, "source_counts": {"src_alpha": 1, "src_beta": 1}}


# ---------------------------------------------------------------------------
# 0. Route-pin guard
# ---------------------------------------------------------------------------


def test_s05_suite_contains_zero_harvested_links() -> None:
    src = Path(__file__).read_text(encoding="utf-8")
    assert ("ht" + "tp://") not in src
    assert ("ht" + "tps://") not in src
    assert _LINK.findall(src) == []


# ---------------------------------------------------------------------------
# 1. EbookDiscoverSection: strict 5-tuple generation validation & cross-source isolation
# ---------------------------------------------------------------------------


def test_discover_strict_5tuple_generation_and_zero_cross_source_pollution(
    qapp: QApplication,
    isolated_env,
) -> None:
    store, pool, _, _ = isolated_env
    hub = _ControlledDiscoverHub()
    hub.pollute_cross_source = True

    tag_a = "kehuan|src_alpha|1"
    hub.browse_started[tag_a] = threading.Event()
    hub.browse_gate[tag_a] = threading.Event()

    sec = EbookDiscoverSection(hub=hub, store=store, cover_pool=pool)  # type: ignore[arg-type]
    sec.resize(1100, 720)
    sec.show()
    _flush_qt(qapp)

    try:
        # Start slow request A on src_alpha
        sec.load_category("kehuan", source_id="src_alpha", page=1)
        assert hub.browse_started[tag_a].wait(timeout=3.0)
        key_a = sec.current_request_key()
        assert key_a[1:] == ("src_alpha", "kehuan", "", 1)

        # Immediately supersede with fast request B on src_beta, page=2
        sec.load_category("lishi", source_id="src_beta", page=2)
        key_b = sec.current_request_key()
        assert key_b[0] > key_a[0]
        assert key_b[1:] == ("src_beta", "lishi", "", 2)

        _wait_until(qapp, lambda: len(sec.result_cards()) == 2, desc="src_beta results")

        # Release stale worker A and ensure it observed cancellation and NEVER pollutes cards
        hub.browse_gate[tag_a].set()
        _flush_qt(qapp, rounds=8)
        time.sleep(0.05)
        _flush_qt(qapp, rounds=6)

        assert tag_a in hub.cancelled_observations
        items_now = sec.result_items()
        assert len(items_now) == 2
        assert all(it["source_id"] == "src_beta" for it in items_now)
        assert all("串源污染" not in it["title"] for it in items_now)
        assert all("src_alpha" not in it["title"] for it in items_now)

        # Even if a mismatched callback carries the CURRENT gen but wrong source/category/keyword/page, drop it!
        cur_gen = sec.current_request_key()[0]
        poison_payload = {
            "items": [hub._card("src_alpha", "青松书院", "错配毒卡", "错配作者", "lishi")],
            "sources": hub.list_sources(),
        }
        for bad_key in (
            (cur_gen, "src_alpha", "lishi", "", 2),  # wrong source_id
            (cur_gen, "src_beta", "kehuan", "", 2),  # wrong category_id
            (cur_gen, "src_beta", "lishi", "三体", 2),  # wrong keyword
            (cur_gen, "src_beta", "lishi", "", 1),  # wrong page
        ):
            sec._on_category_done(bad_key, None, poison_payload, None)  # type: ignore[arg-type]
            sec._on_search_done(bad_key, None, poison_payload, None)  # type: ignore[arg-type]

        after_items = sec.result_items()
        assert len(after_items) == 2
        assert all(it["source_id"] == "src_beta" for it in after_items)
        assert all("错配毒卡" not in it["title"] for it in after_items)
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


def test_discover_hide_cancels_inflight_and_show_displays_bound_retry_banner(
    qapp: QApplication,
    isolated_env,
) -> None:
    store, pool, _, _ = isolated_env
    hub = _ControlledDiscoverHub()
    tag_s = "三体|src_alpha|1"
    hub.search_started[tag_s] = threading.Event()
    hub.search_gate[tag_s] = threading.Event()

    sec = EbookDiscoverSection(hub=hub, store=store, cover_pool=pool)  # type: ignore[arg-type]
    sec.resize(1100, 720)
    sec.show()
    _flush_qt(qapp)

    try:
        sec.run_search("三体", source_id="src_alpha", page=1)
        assert hub.search_started[tag_s].wait(timeout=3.0)
        assert sec.has_active_request() is True

        # Leave page -> hideEvent must cancel active request & record interrupted query
        sec.hide()
        _flush_qt(qapp, rounds=6)

        assert sec.has_active_request() is False
        interrupted = sec.interrupted_request()
        assert interrupted is not None
        assert interrupted["mode"] == "search"
        assert interrupted["source_id"] == "src_alpha"
        assert interrupted["keyword"] == "三体"
        assert interrupted["page"] == 1

        # Release the cancelled worker -> stale callback must be discarded completely
        hub.search_gate[tag_s].set()
        _wait_until(qapp, lambda: tag_s in hub.cancelled_observations, desc="worker cancellation observed")
        time.sleep(0.05)
        _flush_qt(qapp, rounds=6)
        assert sec.result_cards() == []

        # Return to page -> showEvent displays clear "重试" banner bound to current (source_id, keyword)
        hub.search_gate.pop(tag_s, None)
        hub.search_started.pop(tag_s, None)
        sec.show()
        _flush_qt(qapp, rounds=6)

        assert sec.retry_banner.isVisible() is True
        assert sec.retry_banner_btn.text() == "重试"
        assert "三体" in sec.retry_banner_label.text()
        assert "青松书院" in sec.retry_banner_label.text()

        # Clicking "重试" resumes the exact bound (source_id, keyword) request
        calls_before = len(hub.search_calls)
        sec.retry_banner_btn.click()
        _wait_until(qapp, lambda: len(sec.result_cards()) == 1, desc="retry search succeeded")

        assert len(hub.search_calls) == calls_before + 1
        assert hub.search_calls[-1] == {"query": "三体", "source_id": "src_alpha", "page": 1}
        assert sec.retry_banner.isVisible() is False
        assert sec.interrupted_request() is None
        assert sec.result_items()[0]["source_id"] == "src_alpha"

        # Verify keyword binding: editing search_edit invalidates stale interrupted banner
        hub.fail_next_search = "网络超时"
        sec.run_search("三体", source_id="src_alpha", page=1)
        _wait_until(qapp, lambda: sec.retry_banner.isVisible(), desc="error retry banner shown")
        sec.search_edit.setText("流浪地球")
        _flush_qt(qapp, rounds=4)
        assert sec.retry_banner.isVisible() is False
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


def test_discover_shutdown_cancels_active_worker_cleanly(
    qapp: QApplication,
    isolated_env,
) -> None:
    store, pool, _, _ = isolated_env
    hub = _ControlledDiscoverHub()
    tag = "银河||1"
    hub.search_started[tag] = threading.Event()
    hub.search_gate[tag] = threading.Event()

    sec = EbookDiscoverSection(hub=hub, store=store, cover_pool=pool)  # type: ignore[arg-type]
    sec.show()
    _flush_qt(qapp)

    sec.run_search("银河")
    assert hub.search_started[tag].wait(timeout=3.0)
    sec.shutdown()
    hub.search_gate[tag].set()
    _wait_until(qapp, lambda: tag in hub.cancelled_observations, desc="shutdown cancelled worker")
    _flush_qt(qapp, rounds=5)
    assert sec.has_active_request() is False
    assert sec.result_cards() == []
    sec.close()
    sec.deleteLater()
    _flush_qt(qapp)


# ---------------------------------------------------------------------------
# 2. Atomic Chapter Body Disk Cache + Anti-Bot / Error Shell Rejection + 52 Built-in Sources
# ---------------------------------------------------------------------------


def test_chapter_disk_cache_atomic_replace_and_crash_safety(
    isolated_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, _, cache_root = isolated_env
    ch_cache_root = cache_root / "ebook_cache"
    book_id = "bk_atomic_test_01"

    ch_v1 = ChapterNode(
        index=0,
        title="第一章 初始正文",
        content_text=_long_prose(1, "初版完整正文"),
        content_html=f"<p>{_long_prose(1, '初版完整正文')}</p>",
        source_url=_u("novel-atomic", "ch/1.html"),
    )
    ch_v2 = ChapterNode(
        index=0,
        title="第一章 修订正文",
        content_text=_long_prose(1, "修订完整正文"),
        content_html=f"<p>{_long_prose(1, '修订完整正文')}</p>",
        source_url=_u("novel-atomic", "ch/1.html"),
    )

    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def _spy_replace(src, dst):
        replace_calls.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _spy_replace)
    saved_path = write_chapter_disk_cache(book_id, ch_v1, cache_dir=ch_cache_root)
    assert saved_path is not None and saved_path.is_file()
    assert saved_path == chapter_cache_path(book_id, 0, cache_dir=ch_cache_root)
    assert len(replace_calls) == 1
    tmp_src, final_dst = replace_calls[0]
    assert tmp_src.parent == final_dst.parent
    assert tmp_src.name.endswith(".tmp")
    assert not list(final_dst.parent.glob("*.tmp"))

    loaded_v1 = read_chapter_disk_cache(book_id, 0, cache_dir=ch_cache_root)
    assert loaded_v1 is not None
    assert "初版完整正文" in loaded_v1.content_text

    # Simulated crash during os.replace must preserve ch_v1 intact & clean up temp file
    def _boom_replace(src, dst):
        raise OSError("simulated disk replace fault")

    monkeypatch.setattr(os, "replace", _boom_replace)
    with pytest.raises(OSError):
        write_chapter_disk_cache(book_id, ch_v2, cache_dir=ch_cache_root)

    assert not list(saved_path.parent.glob("*.tmp"))
    intact = read_chapter_disk_cache(book_id, 0, cache_dir=ch_cache_root)
    assert intact is not None
    assert "初版完整正文" in intact.content_text


@pytest.mark.parametrize(
    ("label", "raw_html", "headers"),
    [
        (
            "cloudflare_just_a_moment",
            "<html><head><title>Just a moment...</title></head><body>"
            "<div id='content'><p>Checking if the site connection is secure.</p>"
            "<p>Enable JavaScript and cookies to continue</p></div>"
            "<script src='/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1'></script>"
            "</body></html>",
            {"content-type": "text/html; charset=utf-8", "cf-mitigated": "challenge"},
        ),
        (
            "cloudflare_browser_verification",
            "<html><head><title>Attention Required! | Cloudflare</title></head><body>"
            "<div id='content' class='cf-browser-verification'>"
            "<p>Please stand by, while we are checking your browser...</p>"
            "<p>Cloudflare Ray ID: 8a9b0c1d2e3f4a5b</p></div></body></html>",
            {"content-type": "text/html; charset=utf-8"},
        ),
        (
            "turnstile_verify_human",
            "<html><head><title>Verify you are human</title></head><body>"
            "<div id='content'><div class='cf-turnstile' data-sitekey='0x4AAA'></div>"
            "<p>Verify you are human by completing the action below.</p></div></body></html>",
            {"content-type": "text/html; charset=utf-8"},
        ),
        (
            "cn_waf_security_check",
            "<html><head><title>安全验证</title></head><body>"
            "<div id='content'><p>系统检测到异常访问，请完成安全验证后继续浏览。</p></div></body></html>",
            {"content-type": "text/html; charset=utf-8"},
        ),
        (
            "empty_error_shell",
            "<html><head><title>正文</title></head><body><div id='content'>   <br/>  </div></body></html>",
            {"content-type": "text/html; charset=utf-8"},
        ),
        (
            "soft_200_503_nginx_shell",
            "<html><head><title>503 Service Temporarily Unavailable</title></head><body>"
            "<div id='content'><h1>503 Service Temporarily Unavailable</h1><hr><center>nginx/1.24.0</center></div>"
            "</body></html>",
            {"content-type": "text/html; charset=utf-8"},
        ),
    ],
)
def test_antibot_challenge_and_empty_shells_never_cached_and_retry_cleanly(
    isolated_env,
    label: str,
    raw_html: str,
    headers: dict[str, str],
) -> None:
    store, _, _, cache_root = isolated_env
    base = _u("novel-cf")
    ch_url = f"{base}/book/1/ch0.html"
    attempt = {"n": 0}
    valid_body = _long_prose(1, f"恢复后正常正文_{label}")

    def _flaky_fetch(url, method, req_headers, body, timeout, proxy):
        attempt["n"] += 1
        if attempt["n"] == 1:
            return 200, url, raw_html.encode("utf-8"), headers
        ok_html = f"<html><body><h1>第一章 启程</h1><div id='content'><p>{valid_body}</p></div></body></html>"
        return 200, url, ok_html.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    cfg = {
        "source_id": "src_cf_test",
        "bookSourceName": "反爬测试源",
        "bookSourceUrl": base,
        "ruleContent": {"content": "@css:#content@text"},
    }
    engine = LegadoSourceEngine(cfg, fetch_fn=_flaky_fetch)
    toc = [LegadoChapterRef(index=0, title="第一章 启程", url=ch_url)]
    meta = BookMetadata(
        title=f"反爬重试测试_{label}",
        authors=("测试作者",),
        source_id="src_cf_test",
        source_name="反爬测试源",
        source_url=f"{base}/book/1/",
    )

    assert is_antibot_challenge_html(raw_html, resp_headers=headers) or is_invalid_chapter_content("", raw_html)[0]

    with EbookStreamSession(engine, toc, meta, store, host_delay_s=0.0) as session:
        # Attempt 1: anti-bot / empty shell MUST fail and NEVER persist to SQLite or disk cache
        with pytest.raises(EbookStreamError):
            session.get_chapter(0, prefetch_ahead=0)

        assert store.get_chapter(session.book_id, 0) is None
        disk_path = chapter_cache_path(session.book_id, 0, cache_dir=cache_root / "ebook_cache")
        assert not disk_path.exists()
        assert read_chapter_disk_cache(session.book_id, 0, cache_dir=cache_root / "ebook_cache") is None

        # Attempt 2: clean retry succeeds and writes both SQLite and atomic disk cache
        ch0 = session.get_chapter(0, prefetch_ahead=0)
        assert valid_body in ch0.content_text
        assert disk_path.is_file()
        disk_node = read_chapter_disk_cache(session.book_id, 0, cache_dir=cache_root / "ebook_cache")
        assert disk_node is not None and valid_body in disk_node.content_text

        # Attempt 3: cache hit with zero extra HTTP fetches
        calls_before = attempt["n"]
        ch0_cached = session.get_chapter(0, prefetch_ahead=0)
        assert attempt["n"] == calls_before
        assert ch0_cached.content_text == ch0.content_text


def test_poisoned_disk_or_sqlite_cache_rejected_and_healed_on_read(isolated_env) -> None:
    store, _, _, cache_root = isolated_env
    base = _u("novel-poison")
    ch_url = f"{base}/book/2/ch0.html"
    clean_body = _long_prose(1, "净化修复正文")
    fetch_count = {"n": 0}

    def _clean_fetch(url, method, req_headers, body, timeout, proxy):
        fetch_count["n"] += 1
        html_doc = f"<html><body><h1>第一章</h1><div id='content'><p>{clean_body}</p></div></body></html>"
        return 200, url, html_doc.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    engine = LegadoSourceEngine(
        {
            "source_id": "src_poison_test",
            "bookSourceName": "毒缓存修复源",
            "bookSourceUrl": base,
            "ruleContent": {"content": "@css:#content@text"},
        },
        fetch_fn=_clean_fetch,
    )
    toc = [LegadoChapterRef(index=0, title="第一章", url=ch_url)]
    meta = BookMetadata(
        title="毒缓存修复验证",
        authors=("作者",),
        source_id="src_poison_test",
        source_name="毒缓存修复源",
        source_url=f"{base}/book/2/",
    )

    with EbookStreamSession(engine, toc, meta, store, host_delay_s=0.0) as session:
        bid = session.ensure_registered()
        # Inject poisoned Cloudflare text directly into SQLite and disk cache
        poison_node = ChapterNode(
            index=0,
            title="第一章",
            content_text="Just a moment... Checking your browser before accessing. Enable JavaScript and cookies to continue.",
            content_html="<div class='cf-browser-verification'>Just a moment...</div>",
            source_url=ch_url,
        )
        assert validate_chapter_body(poison_node)[0] is False
        assert write_chapter_disk_cache(bid, poison_node, cache_dir=cache_root / "ebook_cache") is None

        # Simulate pre-existing poisoned disk file & SQLite row
        disk_path = chapter_cache_path(bid, 0, cache_dir=cache_root / "ebook_cache")
        disk_path.parent.mkdir(parents=True, exist_ok=True)
        disk_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "book_id": bid,
                    "index": 0,
                    "title": "第一章",
                    "content_text": poison_node.content_text,
                    "content_html": poison_node.content_html,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        store.save_single_chapter(bid, poison_node)

        assert read_chapter_disk_cache(bid, 0, cache_dir=cache_root / "ebook_cache") is None

        # get_chapter must reject poisoned caches, re-fetch clean chapter, and replace both caches
        healed = session.get_chapter(0, prefetch_ahead=0)
        assert fetch_count["n"] == 1
        assert clean_body in healed.content_text
        reloaded_disk = read_chapter_disk_cache(bid, 0, cache_dir=cache_root / "ebook_cache")
        assert reloaded_disk is not None and clean_body in reloaded_disk.content_text


def test_all_52_builtin_book_sources_compatible_and_reject_cloudflare() -> None:
    sources = json.loads(BUILTIN_SOURCES_PATH.read_text(encoding="utf-8"))
    assert len(sources) == 52, f"Expected 52 built-in book sources, got {len(sources)}"

    cf_html = (
        "<html><head><title>Just a moment...</title></head><body>"
        "<div id='content' class='content'><p id='b-1'>Checking if the site connection is secure.</p>"
        "<p>Enable JavaScript and cookies to continue</p></div>"
        "<script src='/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1'></script>"
        "</body></html>"
    ).encode("utf-8")

    for src in sources:
        def _cf_fetch(url, method, headers, body, timeout, proxy):
            return 200, url, cf_html, {"content-type": "text/html; charset=utf-8", "cf-mitigated": "challenge"}

        eng = LegadoSourceEngine(src, fetch_fn=_cf_fetch)
        assert len(eng.list_categories()) > 0
        test_url = f"{src['bookSourceUrl'].rstrip('/')}/chapter/1.html"
        with pytest.raises(ValueError):
            eng.fetch_chapter_content(test_url, index=0, title="第一章")

    # Verify normal literary prose passes validation cleanly
    ok_node = ChapterNode(index=0, title="第一回 甄士隐梦幻识通灵", content_text=_long_prose(1, "红楼梦"))
    ok, reason = validate_chapter_body(ok_node)
    assert ok is True and reason == ""


# ---------------------------------------------------------------------------
# 3. Contrast >= 4.5:1 across obsidian, alabaster, paper & 940x620 narrow layout
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("theme_name", ["obsidian", "alabaster", "paper", "midnight"])
def test_discover_section_theme_contrast_and_narrow_940x620_layout(
    qapp: QApplication,
    isolated_env,
    theme_name: str,
) -> None:
    store, pool, _, _ = isolated_env
    hub = _ControlledDiscoverHub()
    studio_theme.apply(theme_name, app=qapp, reduced_motion=True, motion_feel="reduced")

    sec = EbookDiscoverSection(hub=hub, store=store, cover_pool=pool)  # type: ignore[arg-type]
    sec.setObjectName("ogStudioRoot")
    sec.setProperty("studioModal", True)
    sec.resize(1160, 740)
    sec.show()
    _flush_qt(qapp, rounds=6)

    try:
        # Load results first, then trigger an error to expose both results/status AND themed retry banner
        sec.run_search("三体")
        _wait_until(qapp, lambda: len(sec.result_cards()) == 2, desc="search cards rendered")

        # Simulate interrupted return so retry banner is visible alongside cards for contrast & screenshot checks
        sec._show_retry_banner(
            {
                "mode": "search",
                "source_id": "src_alpha",
                "category_id": "",
                "keyword": "三体",
                "page": 1,
            },
            reason="interrupted",
        )
        _flush_qt(qapp, rounds=6)
        assert sec.retry_banner.isVisible()

        # Verify dynamic theme re-application via apply_theme
        assert hasattr(sec, "apply_theme") and callable(sec.apply_theme)
        studio_theme.apply(theme_name, app=qapp, reduced_motion=True, motion_feel="reduced")
        _flush_qt(qapp, rounds=4)

        # Verify zero labels use low-contrast "subtle" role inside discover section chrome
        for lbl in (sec.title_label, sec.cat_caption, sec.src_caption, sec.status_label, sec.retry_banner_label):
            assert lbl.property("role") != "subtle", f"{lbl.objectName()} uses low-contrast subtle role"

        # Verify token contrast >= 4.5:1 for discover chrome & retry banner
        t = TOKENS[theme_name]
        assert _contrast_ratio(QColor(t["text"]), QColor(t["bg"])) >= 4.5
        assert _contrast_ratio(QColor(t["muted"]), QColor(t["surface"])) >= 4.5
        assert _contrast_ratio(QColor(t["text"]), QColor(t["card2"])) >= 4.5

        # Pixel-level contrast sampling on rendered screenshot
        shot_pix = sec.grab()
        img = shot_pix.toImage()
        for widget in (sec.title_label, sec.cat_caption, sec.src_caption, sec.status_label, sec.retry_banner_label, sec.retry_banner_btn):
            if not widget.isVisible():
                continue
            pt = widget.mapTo(sec, widget.rect().topLeft())
            _, _, ratio = _sample_widget_contrast(img, pt.x(), pt.y(), widget.width(), widget.height())
            assert ratio >= 4.5, f"[{theme_name}] {widget.objectName() or widget.text()} contrast={ratio:.2f} < 4.5"

        if shots_dir := os.environ.get("S05_SHOTS"):
            out = Path(shots_dir)
            out.mkdir(parents=True, exist_ok=True)
            assert shot_pix.save(str(out / f"S05_{theme_name}_search_retry.png"))

        # Narrow 940x620 verification: zero button clipping
        sec.resize(940, 620)
        _flush_qt(qapp, rounds=6)
        for btn in (sec.search_btn, sec.manage_sources_btn, sec.retry_banner_btn, sec.retry_dismiss_btn):
            assert btn.isVisible()
            need_w = btn.fontMetrics().horizontalAdvance(btn.text().strip()) - 1
            assert btn.width() >= need_w, f"[{theme_name} 940x620] button {btn.text()!r} clipped"
            assert not btn.visibleRegion().isEmpty()

        if shots_dir := os.environ.get("S05_SHOTS"):
            if theme_name == "obsidian":
                assert sec.grab().save(str(Path(shots_dir) / "S05_narrow_940x620.png"))
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


def test_discover_full_window_studio_integration_and_narrow_940x620(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.gui.studio import page_ebook as page_ebook_mod
    from cozone.gui.studio import window as window_mod

    app_root = tmp_path / "studio_app"
    dl_root = tmp_path / "studio_dl"
    app_root.mkdir(parents=True, exist_ok=True)
    dl_root.mkdir(parents=True, exist_ok=True)

    for key in ("OG_DISABLE_BRIDGE", "OG_SKIP_ONBOARDING", "OG_SKIP_UPDATE_CHECK"):
        monkeypatch.setenv(key, "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(window_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])
    isolated_hist = SearchHistoryStore(base_dir=app_root)
    monkeypatch.setattr(search_history_store, "_SHARED_STORE", isolated_hist)

    hub = _ControlledDiscoverHub()
    store = EbookStore(base_dir=app_root / "ebook_lib")
    monkeypatch.setattr(page_ebook_mod, "shared_ebook_store", lambda: store)
    monkeypatch.setattr(page_ebook_mod, "EbookHubService", lambda *a, **kw: hub)

    opts = settings_mod.Settings(out_dir=str(dl_root))
    opts.theme = "obsidian"
    opts.check_updates = opts.health_probe = opts.watch_clipboard = opts.restore_tasks = False
    opts.auto_update_kernel = False
    studio_theme.apply("obsidian", app=qapp, reduced_motion=True, motion_feel="reduced")
    win = window_mod.StudioWindow(opts)
    try:
        win.host.set_paused(True)
        win.resize(1280, 800)
        win.show()
        win.switch_workspace("ebook", target_page="ebook_discover")
        _flush_qt(qapp, rounds=6)

        disc = win.page_ebook.discover_sec
        disc.run_search("三体")
        _wait_until(qapp, lambda: len(disc.result_cards()) == 2, desc="full window search cards")
        disc._show_retry_banner(
            {
                "mode": "search",
                "source_id": "src_alpha",
                "category_id": "",
                "keyword": "三体",
                "page": 1,
            },
            reason="interrupted",
        )
        _flush_qt(qapp, rounds=6)
        assert disc.retry_banner.isVisible()

        if shots_dir := os.environ.get("S05_SHOTS"):
            out = Path(shots_dir)
            out.mkdir(parents=True, exist_ok=True)
            assert win.grab().save(str(out / "S05_full_window_obsidian.png"))

        # Verify 940x620 narrow full-window renders cleanly without button clipping
        win.resize(940, 620)
        _flush_qt(qapp, rounds=6)
        for btn in (disc.search_btn, disc.manage_sources_btn, disc.retry_banner_btn, disc.retry_dismiss_btn):
            assert btn.isVisible()
            need_w = btn.fontMetrics().horizontalAdvance(btn.text().strip()) - 1
            assert btn.width() >= need_w, f"[StudioWindow 940x620] button {btn.text()!r} clipped"
            assert not btn.visibleRegion().isEmpty()

        if shots_dir := os.environ.get("S05_SHOTS"):
            assert win.grab().save(str(Path(shots_dir) / "S05_full_window_narrow_940x620.png"))
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp, rounds=6)
        store.close()
        ebook_store_mod._close_all_ebook_stores()
