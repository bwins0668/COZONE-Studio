"""COZONE Studio v1.0.5 S04: Reflow Reader atomic export, 4-theme shell sync, paper lock & HiDPI layout."""
from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage
from PySide6.QtWidgets import QAbstractButton, QApplication, QPushButton

from cozone.core import ebook_exporter, ebook_store as ebook_store_mod, settings as settings_mod
from cozone.core.ebook_ast import AnnotationItem
from cozone.core.ebook_importer import import_local_ebooks
from cozone.core.ebook_store import EbookStore
from cozone.gui.studio import ebook_reflow_view as reflow_mod
from cozone.gui.studio import ebook_widgets as widgets_mod
from cozone.gui.studio.ebook_reflow_view import PAPER_THEMES, EbookReflowView
from cozone.gui.studio.ebook_widgets import EbookCatalogCard, EbookCoverWidget
from cozone.gui.studio.theme import STUDIO_THEMES, resolved_tokens, studio_theme
from tests.qt_helpers import qapp

FOUR_THEMES = tuple(STUDIO_THEMES)
_HARDCODED_DARK_HEX = ("#111115", "#17171c", "#16161b", "#0c0c0f")


def _settle(rounds: int = 6) -> None:
    for _ in range(max(1, rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QApplication.processEvents()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rel_luminance(color: QColor) -> float:
    def _ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(color.red()) + 0.7152 * _ch(color.green()) + 0.0722 * _ch(color.blue())


def _contrast_ratio(a: QColor, b: QColor) -> float:
    l1, l2 = _rel_luminance(a), _rel_luminance(b)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _sample_region_bg_and_peak_fg(
    img: QImage,
    x0: int = 0,
    y0: int = 0,
    w: int | None = None,
    h: int | None = None,
) -> tuple[QColor, QColor, float]:
    width = img.width() if w is None else w
    height = img.height() if h is None else h
    x1 = max(0, min(img.width() - 1, x0))
    y1 = max(0, min(img.height() - 1, y0))
    x2 = max(x1 + 1, min(img.width(), x0 + width))
    y2 = max(y1 + 1, min(img.height(), y0 + height))

    counts: dict[int, int] = {}
    for yy in range(y1, y2):
        for xx in range(x1, x2):
            rgb = img.pixel(xx, yy) & 0x00FFFFFF
            counts[rgb] = counts.get(rgb, 0) + 1
    assert counts, "empty sample region"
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


def _dominant_bg(widget, margin: int = 2) -> QColor:
    img = widget.grab().toImage()
    bg, _, _ = _sample_region_bg_and_peak_fg(
        img,
        margin,
        margin,
        max(8, img.width() - margin * 2),
        max(8, img.height() - margin * 2),
    )
    return bg


def _sample_widget_contrast(widget, margin: int = 2) -> tuple[QColor, QColor, float]:
    img = widget.grab().toImage()
    return _sample_region_bg_and_peak_fg(
        img,
        margin,
        margin,
        max(8, img.width() - margin * 2),
        max(8, img.height() - margin * 2),
    )


def _sample_child_contrast(container, child, margin: int = 1) -> tuple[QColor, QColor, float]:
    """Sample a transparent child widget's real composited pixels inside its parent container."""
    img = container.grab().toImage()
    tl = child.mapTo(container, QPoint(0, 0))
    return _sample_region_bg_and_peak_fg(
        img,
        tl.x() + margin,
        tl.y() + margin,
        max(8, child.width() - margin * 2),
        max(8, child.height() - margin * 2),
    )


def _seed_rich_book(store: EbookStore, tmp_path: Path, filename: str = "星海航道日志.txt") -> tuple[object, str, Path]:
    src_path = tmp_path / filename
    paras = [
        f"【航段{i:03d}】深空测绘舰队沿着猎户座旋臂缓步前行，记录第{i:03d}号脉冲星坐标与灯塔航标。"
        for i in range(1, 90)
    ]
    ch2_paras = [
        f"【归航{i:03d}】图书馆穹顶在晨光下缓缓展开，第{i:03d}册星图手稿被整理入离线藏书目录。"
        for i in range(1, 60)
    ]
    content = (
        "第一章 猎户座旋臂观测记\n"
        + "\n".join(paras)
        + "\n第二章 旋臂边缘的图书馆\n"
        + "\n".join(ch2_paras)
        + "\n唯一的章尾标记"
    )
    src_path.write_text(content, encoding="utf-8")
    (bid,) = import_local_ebooks([src_path], store)
    doc = store.load_book_document(bid)
    store.add_annotation(
        AnnotationItem(
            annotation_id="s04_ann_01",
            book_id=bid,
            chapter_index=0,
            chapter_title="第一章 猎户座旋臂观测记",
            page_index=0,
            start_offset=20,
            end_offset=54,
            quote_text="深空测绘舰队沿着猎户座旋臂缓步前行",
            note_text="关键航线坐标摘录，用于验证批注导出与四主题抽屉可读性。",
            color_key="sand",
            created_at=time.time(),
            updated_at=time.time(),
        )
    )
    return doc, bid, src_path


@pytest.fixture
def app(request):
    qt_app = qapp(request)
    for name in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "simsun.ttc"):
        font = Path("C:/Windows/Fonts") / name
        if font.exists():
            QFontDatabase.addApplicationFont(str(font))
    studio_theme.apply("obsidian", app=qt_app, accent="cobalt", density="comfortable", scale=100, reduced_motion=True)
    yield qt_app
    studio_theme.apply("obsidian", app=qt_app, accent="cobalt", density="comfortable", scale=100, reduced_motion=True)


@pytest.fixture
def reader_env(app, tmp_path):
    store = EbookStore(base_dir=tmp_path / "ebook_db")
    doc, bid, src_path = _seed_rich_book(store, tmp_path)
    view = EbookReflowView()
    view.resize(1180, 740)
    view.show()
    view.open_document(doc, book_id=bid, store=store)
    _settle()
    try:
        yield view, store, doc, bid, src_path
    finally:
        view.close()
        view.deleteLater()
        _settle()
        store.close()
        pool = getattr(widgets_mod, "_SHARED_COVER_POOL", None)
        if pool is not None:
            pool.shutdown()


# ---------------------------------------------------------------------------
# Requirement 1: Atomic Note Export, (st_dev, st_ino) Source Protection & ENOSPC
# ---------------------------------------------------------------------------


def test_s04_export_notes_refuses_overwrite_of_source_ebook_hardlink_and_symlink(
    reader_env, tmp_path, monkeypatch
):
    view, _store, _doc, _bid, src_path = reader_env
    orig_sha = _sha256(src_path)

    # 1. Direct target == source ebook path
    res_direct = view.export_notes(src_path, fmt="txt")
    assert res_direct is None
    assert _sha256(src_path) == orig_sha
    assert view.loading_banner.isVisible()
    assert view.last_export_error != ""
    assert "原文件" in view.loading_lbl.text() or "阻止" in view.loading_lbl.text()

    # 2. Hardlink alias sharing identical (st_dev, st_ino) in another folder
    alias_dir = tmp_path / "hardlinks"
    alias_dir.mkdir(parents=True, exist_ok=True)
    hardlink = alias_dir / "linked_notes.md"
    os.link(src_path, hardlink)
    st_src = os.stat(src_path)
    st_hl = os.stat(hardlink)
    assert (st_src.st_dev, st_src.st_ino) == (st_hl.st_dev, st_hl.st_ino)

    res_hl = view.export_notes(hardlink, fmt="md")
    assert res_hl is None
    assert _sha256(src_path) == orig_sha
    assert _sha256(hardlink) == orig_sha
    assert view.loading_banner.isVisible()
    assert view.last_export_error != ""

    # 3. Same protection holds even when primary export_annotations fails into inline fallback
    monkeypatch.setattr(
        ebook_exporter,
        "export_annotations",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("exporter unavailable")),
    )
    res_fallback_hl = view.export_notes(hardlink, fmt="md")
    assert res_fallback_hl is None
    assert _sha256(src_path) == orig_sha
    assert _sha256(hardlink) == orig_sha
    assert view.loading_banner.isVisible()

    # 4. Symlink alias (best-effort if platform permits symlinks)
    sym_path = alias_dir / "symlink_notes.md"
    try:
        os.symlink(str(src_path), str(sym_path))
    except OSError:
        sym_path = None
    if sym_path is not None:
        assert view.export_notes(sym_path, fmt="md") is None
        assert _sha256(src_path) == orig_sha


def test_s04_inline_fallback_writes_via_owned_temp_fsync_and_os_replace(
    reader_env, tmp_path, monkeypatch
):
    view, _store, _doc, _bid, _src_path = reader_env
    out_dir = tmp_path / "notes_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "reading_notes.md"
    target.write_text("legacy notes before update", encoding="utf-8")

    # Force inline fallback path by making primary export_annotations raise RuntimeError
    monkeypatch.setattr(
        ebook_exporter,
        "export_annotations",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("forced fallback")),
    )

    fsync_fds: list[int] = []
    replace_calls: list[tuple[Path, Path]] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd: int) -> None:
        fsync_fds.append(fd)
        real_fsync(fd)

    def spy_replace(src, dst) -> None:
        src_p, dst_p = Path(src), Path(dst)
        assert src_p.parent == dst_p.parent, "temp file must live in same directory as target"
        assert src_p.stat().st_size > 0, "temp file must be non-empty before os.replace"
        replace_calls.append((src_p, dst_p))
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "replace", spy_replace)

    saved = view.export_notes(target, fmt="md")
    assert saved == target
    assert len(fsync_fds) >= 1, "inline fallback must flush and os.fsync temp file"
    assert len(replace_calls) == 1 and replace_calls[0][1] == target
    body = target.read_text(encoding="utf-8")
    assert "深空测绘舰队沿着猎户座旋臂缓步前行" in body
    assert "关键航线坐标摘录" in body
    assert list(out_dir.iterdir()) == [target], "owned temp must be cleaned up after atomic replace"
    assert view.last_export_error == ""


@pytest.mark.parametrize("fail_stage", ["fsync_enospc", "replace_oserror", "primary_enospc"])
def test_s04_export_notes_preserves_existing_target_on_enospc_and_shows_error(
    reader_env, tmp_path, monkeypatch, fail_stage
):
    view, _store, _doc, _bid, _src_path = reader_env
    out_dir = tmp_path / f"fault_{fail_stage}"
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "existing_notes.md"
    original_bytes = b"# Original User Notes\nDO NOT CORRUPT OR TRUNCATE\n"
    target.write_bytes(original_bytes)
    before_sha = _sha256(target)

    # Unrelated sibling temp file must NEVER be deleted by rollback
    foreign_tmp = out_dir / ".existing_notes.md.foreign.tmp"
    foreign_tmp.write_bytes(b"foreign inflight write")

    if fail_stage == "primary_enospc":
        def raise_primary_enospc(*_a, **_kw):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(ebook_exporter, "export_annotations", raise_primary_enospc)
    else:
        monkeypatch.setattr(
            ebook_exporter,
            "export_annotations",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("trigger fallback")),
        )
        if fail_stage == "fsync_enospc":
            def fail_fsync(_fd: int) -> None:
                raise OSError(errno.ENOSPC, "No space left on device")

            monkeypatch.setattr(os, "fsync", fail_fsync)
        elif fail_stage == "replace_oserror":
            def fail_replace(_src, _dst) -> None:
                raise OSError(errno.EACCES, "Access denied during replace")

            monkeypatch.setattr(os, "replace", fail_replace)

    saved = view.export_notes(target, fmt="md")
    assert saved is None
    assert _sha256(target) == before_sha, "existing target bytes must be preserved verbatim on failure"
    assert target.read_bytes() == original_bytes
    assert foreign_tmp.read_bytes() == b"foreign inflight write"
    assert set(out_dir.iterdir()) == {target, foreign_tmp}, "owned temp file must be removed on failure"
    assert view.loading_banner.isVisible(), "clear error feedback banner must be visible on export failure"
    assert view.last_export_error != ""
    if "enospc" in fail_stage:
        assert "空间" in view.loading_lbl.text() or "失败" in view.loading_lbl.text()


# ---------------------------------------------------------------------------
# Requirement 2: Shell UI vs Paper Separation, 4-Theme Live Sync & WCAG >= 4.5:1
# ---------------------------------------------------------------------------


def test_s04_shell_syncs_live_across_four_themes_with_wcag_contrast_and_paper_lock(
    app, reader_env
):
    view, store, _doc, _bid, _src_path = reader_env
    view.set_reading_mode("single")
    view.btn_toc.setChecked(True)
    view.drawer_tabs.set_current("toc", emit=True)
    _settle()

    # Default unlocked state follows Studio theme across both Studio themes
    assert view.paper_preset_locked is False

    for theme_name in ("alabaster", "obsidian"):
        studio_theme.apply(theme_name, app=app, accent="cobalt", reduced_motion=True)
        _settle()

        # Zero hardcoded legacy dark hexes; shell frames must follow active theme tokens
        t_cur = resolved_tokens(theme_name, studio_theme.accent_key)
        assert t_cur["surface"].lower() in view.toolbar_card.styleSheet().lower()
        assert t_cur["surface"].lower() in view.drawer_panel.styleSheet().lower()
        assert t_cur["surface"].lower() in view.bottom_bar.styleSheet().lower()
        assert t_cur["bg"].lower() in view.single_container.styleSheet().lower()
        for frame in (
            view.toolbar_card,
            view.loading_banner,
            view.selection_bar,
            view.drawer_panel,
            view.bottom_bar,
            view.single_container,
        ):
            qss_low = frame.styleSheet().lower()
            assert "#111115" not in qss_low, f"[{theme_name}] hardcoded #111115 on {frame.objectName()}"
            assert "#0c0c0f" not in qss_low, f"[{theme_name}] hardcoded #0c0c0f on {frame.objectName()}"
            if theme_name != "obsidian":
                for bad_hex in _HARDCODED_DARK_HEX:
                    assert bad_hex not in qss_low, f"[{theme_name}] hardcoded {bad_hex} on {frame.objectName()}"

        # Unlocked default paper follows Studio theme live
        assert view.paper_theme == theme_name

        # Shell background luminance matches light vs dark Studio theme
        tb_bg = _dominant_bg(view.toolbar_card)
        dr_bg = _dominant_bg(view.drawer_panel)
        bb_bg = _dominant_bg(view.bottom_bar)
        if theme_name == "alabaster":
            assert _rel_luminance(tb_bg) > 0.72, f"[{theme_name}] toolbar stayed dark: {tb_bg.name()}"
            assert _rel_luminance(dr_bg) > 0.72, f"[{theme_name}] drawer stayed dark: {dr_bg.name()}"
            assert _rel_luminance(bb_bg) > 0.72, f"[{theme_name}] bottom bar stayed dark: {bb_bg.name()}"
        else:
            assert _rel_luminance(tb_bg) < 0.12, f"[{theme_name}] toolbar unexpected bg: {tb_bg.name()}"
            assert _rel_luminance(dr_bg) < 0.12, f"[{theme_name}] drawer unexpected bg: {dr_bg.name()}"
            assert _rel_luminance(bb_bg) < 0.12, f"[{theme_name}] bottom bar unexpected bg: {bb_bg.name()}"

        # Rendered WCAG >= 4.5:1 contrast on toolbar title, bottom progress label, TOC drawer, search tab, and body
        _, _, title_cr = _sample_child_contrast(view.toolbar_card, view.title_lbl)
        assert title_cr >= 4.5, f"[{theme_name}] toolbar title contrast {title_cr:.2f} < 4.5"

        _, _, prog_cr = _sample_child_contrast(view.bottom_bar, view.progress_lbl)
        assert prog_cr >= 4.5, f"[{theme_name}] bottom progress contrast {prog_cr:.2f} < 4.5"

        _, _, toc_cr = _sample_widget_contrast(view.toc_list.viewport(), margin=4)
        assert toc_cr >= 4.5, f"[{theme_name}] TOC drawer contrast {toc_cr:.2f} < 4.5"

        _, _, body_cr = _sample_widget_contrast(view.single_browser.viewport(), margin=8)
        assert body_cr >= 4.5, f"[{theme_name}] reading body contrast {body_cr:.2f} < 4.5"

        # Verify full-text search overlay/tab contrast as well
        view.drawer_tabs.set_current("search", emit=True)
        view.search_edit.setText("猎户座")
        assert view._run_fulltext_search() >= 1
        _settle()
        _, _, srch_cnt_cr = _sample_child_contrast(view.drawer_panel, view.search_count_lbl)
        assert srch_cnt_cr >= 4.5, f"[{theme_name}] search count contrast {srch_cnt_cr:.2f} < 4.5"
        _, _, srch_list_cr = _sample_widget_contrast(view.search_results_list.viewport(), margin=4)
        assert srch_list_cr >= 4.5, f"[{theme_name}] search results contrast {srch_list_cr:.2f} < 4.5"
        view.drawer_tabs.set_current("toc", emit=True)
        _settle()

    # Explicitly locked user paper presets (parchment / eye-green / ink-dark) MUST survive live Studio theme switches
    for alias, expected_key, expected_paper_light in (
        ("parchment", "paper", True),
        ("eye-green", "eye_green", True),
        ("ink-dark", "obsidian", False),
    ):
        view.set_paper_theme(alias)
        _settle()
        assert view.paper_preset_locked is True
        assert view.paper_theme == expected_key

        for shell_theme in ("alabaster", "obsidian"):
            studio_theme.apply(shell_theme, app=app, accent="cobalt", reduced_motion=True)
            _settle()
            assert view.paper_theme == expected_key, (
                f"locked paper {expected_key} was clobbered when shell switched to {shell_theme}"
            )
            tb_bg = _dominant_bg(view.toolbar_card)
            paper_bg = _dominant_bg(view.single_browser.viewport(), margin=6)
            if shell_theme == "alabaster":
                assert _rel_luminance(tb_bg) > 0.72
            else:
                assert _rel_luminance(tb_bg) < 0.12
            if expected_paper_light:
                assert _rel_luminance(paper_bg) > 0.68, f"locked light paper {expected_key} darkened: {paper_bg.name()}"
            else:
                assert _rel_luminance(paper_bg) < 0.12, f"locked dark paper {expected_key} lightened: {paper_bg.name()}"

            _, _, locked_body_cr = _sample_widget_contrast(view.single_browser.viewport(), margin=8)
            assert locked_body_cr >= 4.5

    # Unlocking resumes live Studio theme following (legacy alias "paper" normalizes to "alabaster")
    view.set_paper_follow_theme(True)
    assert view.paper_preset_locked is False
    studio_theme.apply("paper", app=app, accent="cobalt", reduced_motion=True)
    _settle()
    assert view.paper_theme == "alabaster"
    assert store.get_pref("paper_theme", "") == ""


def test_s04_cold_start_and_ebook_widgets_cards_four_theme_wcag_contrast(app, tmp_path):
    sample_item = {
        "book_id": "card_s04_1",
        "title": "星海编年史：四主题卡片对比度测试卷",
        "author": "林深",
        "category": "科幻悬疑",
        "source_name": "本地藏书",
        "intro": "验证电子书卡片在四套主题实时切换与冷启动下的清晰度与对比度。",
        "formats": ["EPUB", "PDF"],
        "total_chapters": 24,
        "offline": True,
        "progress_pct": 45.0,
    }

    for theme_name in FOUR_THEMES:
        studio_theme.apply(theme_name, app=app, accent="cobalt", reduced_motion=True)
        _settle()

        # Cold-start EbookReflowView initializes shell & unlocked paper to current theme
        rv = EbookReflowView()
        rv.resize(940, 620)
        rv.show()
        _settle()
        try:
            assert rv.paper_theme == theme_name
            tb_bg = _dominant_bg(rv.toolbar_card)
            if theme_name == "alabaster":
                assert _rel_luminance(tb_bg) > 0.72
            else:
                assert _rel_luminance(tb_bg) < 0.12
        finally:
            rv.close()
            rv.deleteLater()
            _settle()

        # EbookCatalogCard (horizontal + grid) contrast >= 4.5:1 across both Studio themes
        card = EbookCatalogCard(sample_item, mode="horizontal")
        card.resize(620, 152)
        card.show()
        _settle()
        try:
            card_bg = _dominant_bg(card, margin=4)
            if theme_name == "alabaster":
                assert _rel_luminance(card_bg) > 0.75, f"[{theme_name}] card bg too dark: {card_bg.name()}"
            else:
                assert _rel_luminance(card_bg) < 0.15, f"[{theme_name}] card bg too light: {card_bg.name()}"

            for lbl in (card.title_label, card.author_label, card.intro_label):
                _, _, ratio = _sample_child_contrast(card, lbl, margin=1)
                assert ratio >= 4.5, f"[{theme_name}] card label {lbl.text()!r} contrast {ratio:.2f} < 4.5"

            # Verify token pair for card text/muted/primary icon contrast
            t = resolved_tokens(theme_name, studio_theme.accent_key)
            assert _contrast_ratio(QColor(t["text"]), QColor(t["card"])) >= 4.5
            assert _contrast_ratio(QColor(t["muted"]), QColor(t["card"])) >= 4.5

            # Live theme switch on existing EbookCatalogCard
            next_theme = "alabaster" if theme_name == "obsidian" else "obsidian"
            studio_theme.apply(next_theme, app=app, accent="cobalt", reduced_motion=True)
            _settle()
            new_bg = _dominant_bg(card, margin=4)
            if next_theme == "alabaster":
                assert _rel_luminance(new_bg) > 0.75
            else:
                assert _rel_luminance(new_bg) < 0.15
            studio_theme.apply(theme_name, app=app, accent="cobalt", reduced_motion=True)
            _settle()
        finally:
            card.close()
            card.deleteLater()
            _settle()

        # EbookCoverWidget responds cleanly to theme changes without crashing
        cov = EbookCoverWidget(title="测试书名", author="作者", format_badge="EPUB", offline=True, size=(96, 134))
        cov.show()
        _settle()
        try:
            pm = cov.grab()
            assert not pm.isNull() and pm.width() == 96 and pm.height() == 134
        finally:
            cov.close()
            cov.deleteLater()
            _settle()


# ---------------------------------------------------------------------------
# Requirement 3 & 4: v1.0.4 Contract Preservation, 940x620 Drawer & HiDPI Layout
# ---------------------------------------------------------------------------


def test_s04_940x620_drawer_hidpi_layout_and_v104_contracts_preserved(app, reader_env):
    view, store, doc, bid, _src_path = reader_env

    # 1. Verify B06/B07 contracts hold across live theme switches and drawer toggles
    view.resize(940, 620)
    view.set_reading_mode("single")
    _settle()
    initial_pages = view.total_pages
    assert initial_pages >= 2
    assert view.next_page() is True
    anchor_before = view._current_char_offset()
    assert anchor_before > 0

    # Switch theme live -> anchor and pagination remain intact without dropping text
    studio_theme.apply("alabaster", app=app, accent="cobalt", reduced_motion=True)
    _settle()
    assert view.single_browser.verticalScrollBar().maximum() == 0
    assert view._current_char_offset() >= anchor_before - 10

    # Toggle drawer open at 940x620 across all 4 tabs and verify zero clipping/overlap
    view.btn_toc.setChecked(True)
    _settle()
    assert view.drawer_panel.isVisible()
    for tab_key in ("toc", "bookmarks", "annotations", "search"):
        view.drawer_tabs.set_current(tab_key, emit=True)
        _settle()
        drawer_w = view.drawer_panel.width()
        tab_btns = [b for b in view.drawer_tabs.findChildren(QPushButton) if b.isVisible()]
        assert len(tab_btns) == 4
        for idx, btn in enumerate(tab_btns):
            g = btn.geometry()
            assert g.left() >= 0 and g.right() <= view.drawer_tabs.width()
            need_w = btn.fontMetrics().horizontalAdvance(btn.text())
            assert btn.width() >= need_w, f"drawer tab {btn.text()!r} clipped: {btn.width()} < {need_w}"
            for other in tab_btns[idx + 1 :]:
                assert not g.intersects(other.geometry()), f"drawer tabs overlap: {btn.text()} vs {other.text()}"
        assert view.drawer_tabs.width() <= drawer_w

    # Dual mode at 940x620 falls back cleanly to single while drawer narrows stage < 860, then restores dual on close
    view.set_reading_mode("dual")
    _settle()
    assert view.preferred_reading_mode == "dual"
    assert view.reading_mode == "single"
    view.btn_toc.setChecked(False)
    _settle()
    assert view.reading_mode == "dual"

    # HiDPI 120% UI scale at 940x620: toolbar and bottom swatches stay unclipped
    studio_theme.apply("alabaster", app=app, accent="cobalt", scale=120, reduced_motion=True)
    _settle()
    for sw in view.theme_swatches.values():
        if sw.isVisible():
            need_sw = sw.fontMetrics().horizontalAdvance(sw.text()) + 20
            assert sw.width() >= need_sw, f"swatch {sw.text()!r} clipped at 120% scale: {sw.width()} < {need_sw}"
    for btn in view.toolbar_card.findChildren(QAbstractButton):
        if btn.isVisible() and btn.text().strip():
            g = btn.geometry()
            assert g.left() >= 0 and g.right() <= view.toolbar_card.width()

    # Restore 100% scale & verify dual bookmarks + empty state signals still fire cleanly
    studio_theme.apply("obsidian", app=app, accent="cobalt", scale=100, reduced_motion=True)
    _settle()
    assert view.toggle_bookmark() is True
    assert len(store.list_bookmarks(bid)) == 1

    shelf_hits: list[int] = []
    discover_hits: list[int] = []
    view.go_shelf_requested.connect(lambda: shelf_hits.append(1))
    view.go_discover_requested.connect(lambda: discover_hits.append(1))
    view.close_book()
    _settle()
    assert view.stage_stack.currentWidget() is view.empty_state
    view.btn_empty_go_shelf.click()
    view.btn_empty_go_discover.click()
    assert len(shelf_hits) == 1 and len(discover_hits) == 1


def test_s04_render_offscreen_four_theme_and_narrow_drawer_screenshots(app, tmp_path):
    shot_dir_raw = os.environ.get("S04_SHOTS", "").strip()
    shot_dir = Path(shot_dir_raw) if shot_dir_raw else (tmp_path / "s04_shots")
    shot_dir.mkdir(parents=True, exist_ok=True)

    store = EbookStore(base_dir=tmp_path / "shot_db")
    doc, bid, _src = _seed_rich_book(store, tmp_path, filename="远航观测手记.txt")
    view = EbookReflowView()
    try:
        view.resize(1280, 800)
        view.show()
        view.open_document(doc, book_id=bid, store=store)
        view.set_reading_mode("dual")
        view.toggle_bookmark()
        _settle()

        # 1. Four-theme full-window shots (shell + theme-following default paper)
        for theme_name in FOUR_THEMES:
            studio_theme.apply(theme_name, app=app, accent="cobalt", reduced_motion=True)
            _settle()
            pm = view.grab()
            assert not pm.isNull() and pm.width() == 1280 and pm.height() == 800
            out = shot_dir / f"S04_theme_{theme_name}.png"
            assert pm.save(str(out), "PNG") is True
            assert out.is_file() and out.stat().st_size > 10_000

        # 2. Locked paper preset (parchment / eye-green) under contrasting shell theme
        studio_theme.apply("obsidian", app=app, accent="cobalt", reduced_motion=True)
        view.set_paper_theme("eye-green")
        _settle()
        out_locked = shot_dir / "S04_locked_eyegreen_on_obsidian.png"
        assert view.grab().save(str(out_locked), "PNG") is True
        assert out_locked.is_file() and out_locked.stat().st_size > 10_000

        # 3. 940x620 narrow window with drawer open (TOC / search) on light Soft Sand alabaster theme
        view.set_paper_follow_theme(True)
        studio_theme.apply("alabaster", app=app, accent="cobalt", reduced_motion=True)
        view.resize(940, 620)
        view.btn_toc.setChecked(True)
        view.drawer_tabs.set_current("search", emit=True)
        view.search_edit.setText("猎户座")
        view._run_fulltext_search()
        _settle()
        out_drawer = shot_dir / "S04_drawer_940x620_alabaster.png"
        assert view.grab().save(str(out_drawer), "PNG") is True
        assert out_drawer.is_file() and out_drawer.stat().st_size > 10_000
    finally:
        view.close()
        view.deleteLater()
        _settle()
        store.close()
        ebook_store_mod._close_all_ebook_stores()
