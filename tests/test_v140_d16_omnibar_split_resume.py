"""v1.4.0 D16 regression suite: OmniBar split resume button, compact cmd_btn restore,
empty-queue paused guard, MiniFloatingPill click-to-resume payload emission,
QuickHelpOverlay unified M/B/X/C/Z shortcut hints, dual-theme WCAG >= 4.5:1,
HiDPI 125%/150%/200% + 940x620 zero-clipping, and 1260x830 visual verification.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QImage, QMouseEvent, QPainter
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QWidget

from cozone.core import settings as S
from cozone.core.global_resume_hub import (
    CINEMA_DB_FILENAME,
    EBOOK_DB_FILENAME,
    LIVE_PREFS_FILENAME,
    GlobalResumeHub,
    ResumeEntry,
)
from cozone.core.search_history_store import shared_search_history_store
from cozone.gui.studio import motion as M
from cozone.gui.studio.mini_pill import MiniFloatingPill, QuickHelpOverlay
from cozone.gui.studio.omnibar import OmniBar
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme, wcag_contrast_ratio
from tests.test_v091_copy_guard import brand_violations, hype_violations, tooltip_violations

REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _extract_qss_color(qss: str, prop: str) -> QColor | None:
    pat = re.compile(rf"(?<![-\w]){re.escape(prop)}\s*:\s*([^;}}]+)")
    matches = pat.findall(qss or "")
    for raw in reversed(matches):
        val = raw.strip()
        if val.startswith("#"):
            c = QColor(val)
            if c.isValid():
                return c
    return None


def _effective_fg_color(widget: QWidget) -> QColor:
    qss_col = _extract_qss_color(widget.styleSheet(), "color")
    if qss_col is not None:
        return qss_col
    role = str(widget.property("role") or "").strip()
    if role == "muted":
        return QColor(studio_theme.token("muted"))
    if role in ("subtle", "heading"):
        return QColor(studio_theme.token("subtle"))
    if role in ("err", "danger", "err_strong"):
        return QColor(studio_theme.token("err"))
    if role in ("warn", "warn_strong"):
        return QColor(studio_theme.token("warn"))
    if role == "ok":
        return QColor(studio_theme.token("ok"))
    if isinstance(widget, QPushButton):
        tier = str(widget.property("tier") or "").strip()
        if tier == "primary":
            return QColor(studio_theme.token("accent_fg"))
        if tier == "ghost" or bool(widget.property("pill")):
            return QColor(studio_theme.token("muted"))
    return QColor(studio_theme.token("text"))


def _effective_bg_color(widget: QWidget, default_token: str = "card") -> QColor:
    cur: QWidget | None = widget
    while cur is not None:
        qss_bg = _extract_qss_color(cur.styleSheet(), "background") or _extract_qss_color(
            cur.styleSheet(), "background-color"
        )
        if qss_bg is not None and qss_bg.alpha() >= 200:
            return qss_bg
        if isinstance(cur, QPushButton):
            tier = str(cur.property("tier") or "").strip()
            if tier == "primary":
                return QColor(studio_theme.token("accent"))
            if (
                tier not in ("ghost", "win", "win_close")
                and not bool(cur.property("pill"))
                and cur.objectName()
                not in (
                    "studioWorkspaceBtn",
                    "studioWorkspaceItem",
                    "studioSearchHistoryPickBtn",
                    "studioSearchHistoryDelBtn",
                    "studioSearchHistoryClearBtn",
                )
            ):
                return QColor(studio_theme.token("card2"))
        if isinstance(cur, QLineEdit):
            return QColor(studio_theme.token("input"))
        if cur.objectName() == "studioTopBar":
            return QColor(studio_theme.token("surface"))
        if cur.objectName() in ("studioPopover", "studioWorkspacePopover", "studioMiniPill", "studioModalCard"):
            return QColor(studio_theme.token("card"))
        if cur.objectName() in ("studioHelpContextBox", "studioSearchHistoryChip"):
            return QColor(studio_theme.token("card2"))
        cur = cur.parentWidget()
    return QColor(studio_theme.token(default_token))


def _make_stub_host(tmp_path: Path):
    sched = SimpleNamespace(
        paused=False,
        tasks={},
        total_speed=lambda: 0.0,
    )
    settings_obj = S.Settings(out_dir=str(tmp_path / "dl"))
    return SimpleNamespace(
        s=settings_obj,
        sched=sched,
        analyse_text=lambda _raw: {"count": 0, "platforms": [], "candidates": [], "needs_netdisk_code": False},
        unread_notice_count=lambda: 0,
    )


def _seed_workspaces(base_dir: Path) -> None:
    base_dir.mkdir(parents=True, exist_ok=True)
    for fname in (CINEMA_DB_FILENAME, EBOOK_DB_FILENAME, LIVE_PREFS_FILENAME):
        (base_dir / fname).unlink(missing_ok=True)

    c_conn = sqlite3.connect(str(base_dir / CINEMA_DB_FILENAME))
    c_conn.execute(
        """
        CREATE TABLE watch_history (
            item_key TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            poster_url TEXT DEFAULT '',
            source_id TEXT DEFAULT '',
            vod_id TEXT DEFAULT '',
            detail_url TEXT DEFAULT '',
            route_name TEXT DEFAULT '',
            episode_index INTEGER DEFAULT 0,
            episode_name TEXT DEFAULT '',
            episode_url TEXT DEFAULT '',
            position_ms INTEGER DEFAULT 0,
            duration_ms INTEGER DEFAULT 0,
            updated_at REAL NOT NULL
        )
        """
    )
    c_conn.execute(
        """
        INSERT INTO watch_history (
            item_key, title, source_id, vod_id, route_name,
            episode_index, episode_name, episode_url, position_ms, duration_ms, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "cinema:interstellar",
            "星际穿越",
            "pub_vod",
            "10086",
            "蓝光专线",
            2,
            "第 03 集",
            "https://media.example.com/ep3.m3u8",
            754_000,
            2_700_000,
            3200.0,
        ),
    )
    c_conn.commit()
    c_conn.close()

    e_conn = sqlite3.connect(str(base_dir / EBOOK_DB_FILENAME))
    e_conn.execute(
        """
        CREATE TABLE books (
            book_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            authors_json TEXT NOT NULL DEFAULT '[]',
            provider_id TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL DEFAULT '',
            format TEXT NOT NULL DEFAULT 'epub',
            total_chapters INTEGER NOT NULL DEFAULT 12,
            added_at REAL NOT NULL,
            last_opened_at REAL NOT NULL DEFAULT 0.0
        )
        """
    )
    e_conn.execute(
        """
        CREATE TABLE book_chapters (
            book_id TEXT NOT NULL,
            chapter_index INTEGER NOT NULL,
            title TEXT NOT NULL,
            PRIMARY KEY (book_id, chapter_index)
        )
        """
    )
    e_conn.execute(
        """
        CREATE TABLE reading_progress (
            book_id TEXT PRIMARY KEY,
            chapter_index INTEGER NOT NULL DEFAULT 0,
            page_index INTEGER NOT NULL DEFAULT 0,
            total_pages INTEGER NOT NULL DEFAULT 0,
            char_offset INTEGER NOT NULL DEFAULT 0,
            scroll_ratio REAL NOT NULL DEFAULT 0.0,
            progress_pct REAL NOT NULL DEFAULT 0.0,
            updated_at REAL NOT NULL
        )
        """
    )
    e_conn.execute(
        "INSERT INTO books VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("book:three-body", "三体全集", json.dumps(["刘慈欣"]), "local", "", "epub", 36, 1000.0, 4400.0),
    )
    e_conn.execute(
        "INSERT INTO book_chapters VALUES (?, ?, ?)",
        ("book:three-body", 4, "第五章 科学边界"),
    )
    e_conn.execute(
        "INSERT INTO reading_progress VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("book:three-body", 4, 2, 18, 1280, 0.42, 64.0, 4500.0),
    )
    e_conn.commit()
    e_conn.close()

    (base_dir / LIVE_PREFS_FILENAME).write_text(
        json.dumps(
            {
                "last_channel_key": "nhk-world-japan",
                "last_channel_name": "NHK World",
                "last_channel_country": "日本",
                "last_channel_category": "新闻资讯",
                "last_source_key": "jp",
                "updated_at": 2900.0,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


@pytest.fixture(autouse=True)
def _restore_env(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    prev_pref = studio_theme.preference
    prev_accent = studio_theme.accent_key
    prev_density = studio_theme.density
    prev_scale = studio_theme.scale_pct
    prev_reduced = studio_theme.reduced_motion
    prev_feel = studio_theme.motion_feel
    prev_font = QFont(qapp.font())
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    try:
        yield
    finally:
        M.set_force_motion_for_tests(False)
        qapp.setFont(prev_font)
        studio_theme.apply(
            prev_pref,
            app=qapp,
            accent=prev_accent,
            density=prev_density,
            scale=prev_scale,
            reduced_motion=prev_reduced,
            motion_feel=prev_feel,
        )
        _flush(qapp)


def _send_mouse_click(widget: QWidget, local_pt: QPoint | None = None) -> None:
    pt = local_pt if local_pt is not None else QPoint(widget.width() // 2, widget.height() // 2)
    gpt = widget.mapToGlobal(pt)
    press = QMouseEvent(
        QEvent.MouseButtonPress,
        QPointF(pt),
        QPointF(gpt),
        Qt.LeftButton,
        Qt.LeftButton,
        Qt.NoModifier,
    )
    release = QMouseEvent(
        QEvent.MouseButtonRelease,
        QPointF(pt),
        QPointF(gpt),
        Qt.LeftButton,
        Qt.NoButton,
        Qt.NoModifier,
    )
    QApplication.sendEvent(widget, press)
    QApplication.sendEvent(widget, release)


# ---------------------------------------------------------------------------
# 1. OmniBar Split-Action Resume Control
# ---------------------------------------------------------------------------


def test_omnibar_split_resume_direct_click_and_dropdown_popover(
    qapp: QApplication, tmp_path: Path
) -> None:
    _seed_workspaces(tmp_path)
    hub = GlobalResumeHub(tmp_path, local_data_dir=tmp_path)

    host_win = QWidget()
    host_win.resize(1260, 830)
    bar = OmniBar(_make_stub_host(tmp_path), host_win)
    bar.set_resume_hub(hub)
    bar.setGeometry(0, 0, 1260, bar.height())
    pop = bar.attach_popover(host_win)
    pop.auto_probe = False

    emitted: list[ResumeEntry] = []
    bar.resume_requested.connect(emitted.append)

    try:
        host_win.show()
        _flush(qapp)

        # Hidden when no resume entries exist yet
        assert bar.resume_btn.objectName() == "studioOmniResumeBtn"
        assert bar.resume_menu_btn.objectName() == "studioOmniResumeMenuBtn"
        assert bar.resume_btn.isHidden() is True
        assert bar.resume_menu_btn.isHidden() is True

        # Bind active music download + load 3 persisted workspaces => 4 active surfaces
        bar.set_music_download_queue(
            active=2,
            queued=1,
            done=4,
            speed_bps=4_400_000.0,
            recent_title="晴天",
            quality_label="无损 FLAC",
            updated_at=5000.0,
        )
        loaded = bar.refresh_resume_suggestions(limit=4, popup=False)
        assert [e.workspace for e in loaded] == ["music", "ebook", "cinema", "live"]
        _flush(qapp)

        # Both halves of the split control are visible, flush, non-overlapping, and inside bar
        assert bar.resume_btn.isVisible() is True
        assert bar.resume_menu_btn.isVisible() is True
        assert bar.rect().contains(bar.resume_btn.geometry())
        assert bar.rect().contains(bar.resume_menu_btn.geometry())
        assert not bar.resume_btn.geometry().intersects(bar.resume_menu_btn.geometry())
        assert bar.resume_menu_btn.geometry().left() == bar.resume_btn.geometry().right() + 1

        # 1) Clicking primary area IMMEDIATELY emits direct resume for most recent item without opening popover
        bar.resume_btn.click()
        _flush(qapp)
        assert not pop.isVisible()
        assert len(emitted) == 1
        assert emitted[0].workspace == "music"
        assert emitted[0].payload["target_page"] == "music_discover"

        # Clear music queue -> top entry becomes ebook ("三体全集"), 1-click jumps straight to ebook
        bar.clear_music_download_queue()
        bar.refresh_resume_suggestions(limit=4, popup=False)
        _flush(qapp)
        bar.resume_btn.click()
        _flush(qapp)
        assert not pop.isVisible()
        assert len(emitted) == 2
        assert emitted[1].workspace == "ebook"
        assert emitted[1].item_id == "book:three-body"

        # 2) Clicking compact right-hand dropdown chevron opens full multi-workspace resume history popover
        bar.resume_menu_btn.click()
        _flush(qapp)
        assert pop.isVisible() is True
        chips = bar.resume_chip_buttons()
        assert len(chips) == 3
        assert [c.property("_resume_workspace") for c in chips] == ["ebook", "cinema", "live"]

        # Clicking cinema chip inside popover emits cinema entry & dismisses popover
        chips[1].click()
        _flush(qapp)
        assert not pop.isVisible()
        assert len(emitted) == 3
        assert emitted[2].workspace == "cinema"
        assert emitted[2].title == "星际穿越"

        # 3) Clicking resume_menu_btn toggles popover open & closed cleanly (no eventFilter race)
        bar.resume_menu_btn.click()
        _flush(qapp)
        assert pop.isVisible() is True
        bar.resume_menu_btn.click()
        _flush(qapp)
        assert pop.isVisible() is False

        # 4) If popover is open and user clicks primary resume_btn, it dismisses popover AND resumes immediately
        bar.resume_menu_btn.click()
        _flush(qapp)
        assert pop.isVisible() is True
        bar.resume_btn.click()
        _flush(qapp)
        assert pop.isVisible() is False
        assert len(emitted) == 4
        assert emitted[3].workspace == "ebook"
    finally:
        pop.dismiss()
        bar.shutdown()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 2. OmniBar.set_compact(False) Restores cmd_btn (Ctrl+K)
# ---------------------------------------------------------------------------


def test_omnibar_set_compact_restores_cmd_btn_visibility(qapp: QApplication, tmp_path: Path) -> None:
    host_win = QWidget()
    host_win.resize(1260, 830)
    bar = OmniBar(_make_stub_host(tmp_path), host_win)
    bar.setGeometry(0, 0, 1260, bar.height())

    palette_hits: list[int] = []
    bar.command_palette_clicked.connect(lambda: palette_hits.append(1))

    try:
        host_win.show()
        _flush(qapp)

        assert bar.cmd_btn.isVisible() is True
        assert "K" in bar.cmd_btn.text()

        # Enter compact mode -> cmd_btn hides
        bar.set_compact(True)
        _flush(qapp)
        assert bar.cmd_btn.isHidden() is True
        assert bar.cmd_btn.isVisible() is False

        # Exit compact mode -> cmd_btn is properly restored to visible!
        bar.set_compact(False)
        _flush(qapp)
        assert bar.cmd_btn.isHidden() is False
        assert bar.cmd_btn.isVisible() is True

        # Interactive click fires command_palette_clicked
        bar.cmd_btn.click()
        _flush(qapp)
        assert palette_hits == [1]

        # Works identically in grab workspace alongside input + split resume button
        bar.set_workspace_mode("grab")
        bar.set_compact(True)
        _flush(qapp)
        assert bar.cmd_btn.isVisible() is False
        bar.set_compact(False)
        _flush(qapp)
        assert bar.cmd_btn.isVisible() is True
        assert bar.rect().contains(bar.cmd_btn.geometry())
    finally:
        bar.shutdown()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 3. Empty-Queue Paused Fix (queued == 0 and running == 0)
# ---------------------------------------------------------------------------


def test_empty_queue_never_displays_paused_banner_on_omnibar_or_minipill(
    qapp: QApplication, tmp_path: Path
) -> None:
    host_win = QWidget()
    host_win.resize(1260, 830)
    host_obj = _make_stub_host(tmp_path)
    bar = OmniBar(host_obj, host_win)
    bar.setGeometry(0, 0, 1260, bar.height())
    pill = MiniFloatingPill(None)

    try:
        host_win.show()
        pill.show()

        # Case A: paused=True with empty tasks dict (queued == 0, running == 0)
        host_obj.sched.paused = True
        host_obj.sched.tasks = {}
        for compact in (False, True):
            bar.set_compact(compact)
            bar.refresh_status()
            _flush(qapp)
            assert bar.speed_btn.isHidden() is True
            assert "队列已暂停，可继续" not in bar.speed_btn.text()
            assert "已暂停" not in bar.speed_btn.text()

        # Case B: paused=True with only done/failed tasks (still queued == 0, running == 0)
        host_obj.sched.tasks = {
            "d1": SimpleNamespace(status="done"),
            "f1": SimpleNamespace(status="failed"),
        }
        bar.set_compact(False)
        bar.refresh_status()
        _flush(qapp)
        assert bar.speed_btn.isHidden() is True
        assert "队列已暂停，可继续" not in bar.speed_btn.text()

        # Case C: paused=True with queued > 0 -> DOES display paused status
        host_obj.sched.tasks["q1"] = SimpleNamespace(status="queued")
        bar.set_compact(False)
        bar.refresh_status()
        _flush(qapp)
        assert bar.speed_btn.isVisible() is True
        assert bar.speed_btn.text() == "队列已暂停，可继续"

        bar.set_compact(True)
        bar.refresh_status()
        _flush(qapp)
        assert bar.speed_btn.isVisible() is True
        assert bar.speed_btn.text() == "已暂停"

        # Case D: paused=True with running > 0 -> DOES display paused status
        host_obj.sched.tasks = {"r1": SimpleNamespace(status="running")}
        bar.set_compact(False)
        bar.refresh_status()
        _flush(qapp)
        assert bar.speed_btn.isVisible() is True
        assert bar.speed_btn.text() == "队列已暂停，可继续"

        # MiniFloatingPill also never displays "队列已暂停" for empty queue
        pill.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=True)
        _flush(qapp)
        assert "队列已暂停" not in pill.speed_lbl.text()
        assert pill.state_badge.text() == "待命"

        pill.update_metrics(speed_bps=0.0, running=0, queued=2, avg_pct=0.0, paused=True)
        _flush(qapp)
        assert pill.speed_lbl.text() == "队列已暂停"
        assert pill.state_badge.text() == "已暂停"
    finally:
        bar.shutdown()
        pill.close()
        pill.deleteLater()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 4. MiniFloatingPill.resume_requested Click Emission & QuickHelpOverlay Hints
# ---------------------------------------------------------------------------


def test_minipill_resume_requested_emits_on_click_and_ignores_drag(
    qapp: QApplication, tmp_path: Path
) -> None:
    cinema_entry = ResumeEntry(
        workspace="cinema",
        item_id="cinema:interstellar",
        title="星际穿越",
        subtitle="第 03 集",
        progress_label="12:34 / 45:00",
        position_value=754_000.0,
        updated_at=3200.0,
        payload={"item_key": "cinema:interstellar", "title": "星际穿越", "episode_index": 2},
    )
    ebook_entry = ResumeEntry(
        workspace="ebook",
        item_id="book:three-body",
        title="三体全集",
        subtitle="第五章 科学边界",
        progress_label="64%",
        position_value=64.0,
        updated_at=4500.0,
        payload={"book_id": "book:three-body", "chapter_index": 4},
    )
    poison_entry = ResumeEntry(
        workspace="comic",
        item_id="comic:secret",
        title="Secret",
        subtitle="",
        progress_label="50%",
        position_value=50.0,
        updated_at=9999.0,
        payload={"source_id": "comic_state"},
    )

    pill = MiniFloatingPill(None)
    emitted: list[ResumeEntry] = []
    restored: list[int] = []
    paused: list[int] = []
    pill.resume_requested.connect(emitted.append)
    pill.restore_requested.connect(lambda: restored.append(1))
    pill.toggle_pause_requested.connect(lambda: paused.append(1))

    try:
        pill.move(120, 120)
        pill.show()
        _flush(qapp)

        # Idle pill with no target -> click does not emit resume_requested
        assert pill.current_resume_target() is None
        assert pill.resume_btn.isHidden() is True
        _send_mouse_click(pill, QPoint(90, pill.height() // 2))
        _flush(qapp)
        assert emitted == []

        # 1) Bind cinema resume hint -> click on pill body emits cinema ResumeEntry
        assert pill.set_resume_hint(cinema_entry) is True
        _flush(qapp)
        assert pill.resume_btn.isVisible() is True
        _send_mouse_click(pill, QPoint(90, pill.height() // 2))
        _flush(qapp)
        assert len(emitted) == 1
        assert emitted[0] is cinema_entry
        assert emitted[0].payload["item_key"] == "cinema:interstellar"

        # 2) Clicking pill.resume_btn directly emits ebook entry once
        assert pill.set_resume_hint(ebook_entry) is True
        _flush(qapp)
        pill.resume_btn.click()
        _flush(qapp)
        assert len(emitted) == 2
        assert emitted[1] is ebook_entry
        assert emitted[1].payload["book_id"] == "book:three-body"

        # 3) Clicking sub_lbl propagates to pill and emits ebook entry
        _send_mouse_click(pill.sub_lbl)
        _flush(qapp)
        assert len(emitted) == 3
        assert emitted[2] is ebook_entry

        # 4) Dragging the pill (>20px) moves it and MUST NOT emit resume_requested
        start_local = QPoint(90, pill.height() // 2)
        start_global = pill.mapToGlobal(start_local)
        moved_global = start_global + QPoint(40, 24)
        QApplication.sendEvent(
            pill,
            QMouseEvent(
                QEvent.MouseButtonPress,
                QPointF(start_local),
                QPointF(start_global),
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            ),
        )
        QApplication.sendEvent(
            pill,
            QMouseEvent(
                QEvent.MouseMove,
                QPointF(start_local + QPoint(40, 24)),
                QPointF(moved_global),
                Qt.NoButton,
                Qt.LeftButton,
                Qt.NoModifier,
            ),
        )
        QApplication.sendEvent(
            pill,
            QMouseEvent(
                QEvent.MouseButtonRelease,
                QPointF(start_local),
                QPointF(moved_global),
                Qt.LeftButton,
                Qt.NoButton,
                Qt.NoModifier,
            ),
        )
        _flush(qapp)
        assert len(emitted) == 3

        # 5) Clicking pause_btn / restore_btn does NOT emit resume_requested
        pill.pause_btn.click()
        pill.restore_btn.click()
        _flush(qapp)
        assert paused == [1]
        assert restored == [1]
        assert len(emitted) == 3

        # 6) Active music download hint builds & emits music_discover ResumeEntry payload
        pill.set_resume_hint(None)
        assert pill.set_music_download_hint(
            active=2,
            queued=1,
            done=3,
            speed_bps=3_600_000.0,
            recent_title="晴天",
            quality_label="无损 FLAC",
        ) is True
        _flush(qapp)
        assert pill.resume_btn.isVisible() is True
        _send_mouse_click(pill, QPoint(90, pill.height() // 2))
        _flush(qapp)
        assert len(emitted) == 4
        assert emitted[3].workspace == "music"
        assert emitted[3].payload["kind"] == "music_download_queue"
        assert emitted[3].payload["target_page"] == "music_discover"
        assert emitted[3].payload["active"] == 2

        # 7) Poisoned private-portal entry rejected and emits nothing
        pill.clear_music_download_hint()
        assert pill.set_resume_hint(poison_entry) is False
        _flush(qapp)
        assert pill.resume_btn.isHidden() is True
        _send_mouse_click(pill, QPoint(90, pill.height() // 2))
        _flush(qapp)
        assert len(emitted) == 4
    finally:
        pill.close()
        pill.deleteLater()
        _flush(qapp, 6)


def test_quick_help_overlay_unified_shortcuts_m_b_xcz(qapp: QApplication) -> None:
    host_win = QWidget()
    host_win.resize(1260, 830)
    help_ov = QuickHelpOverlay(host_win)
    try:
        host_win.show()
        help_ov.popup()
        _flush(qapp)

        rows = {
            k.text().strip(): d.text().strip()
            for k, d in zip(help_ov._key_lbls, help_ov._desc_lbls)
        }
        assert "M" in rows and "静音" in rows["M"]
        assert "B" in rows and "书签" in rows["B"]
        xcz_keys = [k for k in rows if "X" in k and "C" in k and "Z" in k]
        assert xcz_keys, f"Expected unified X/C/Z speed hint in QuickHelpOverlay rows: {rows}"
        assert "倍速" in rows[xcz_keys[0]]

        # Context hints reflect unified shortcuts for cinema, live, and ebook
        for ws, expected_tokens in (
            ("cinema", ("M", "静音", "B", "书签", "X/C/Z", "倍速")),
            ("live", ("M", "静音")),
            ("ebook", ("B", "书签")),
        ):
            host_win._current_workspace = ws
            help_ov.refresh_context()
            tip_text = help_ov._ws_tip_lbl.text()
            for tok in expected_tokens:
                assert tok in tip_text, f"[{ws}] Missing {tok!r} in context tip: {tip_text!r}"
    finally:
        help_ov.dismiss()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 5. Static Hygiene, Dual-Theme WCAG >= 4.5:1 & 125%/150%/200% DPI Zero-Clip
# ---------------------------------------------------------------------------


def test_d16_static_hygiene_zero_hex_tooltips_and_copy_guard() -> None:
    for rel in ("studio/omnibar.py", "studio/mini_pill.py"):
        path = REPO_ROOT / "cozone/gui" / rel
        src = path.read_text(encoding="utf-8-sig")
        hex_hits = [
            f"{ln}: {line.strip()}"
            for ln, line in enumerate(src.splitlines(), 1)
            if _HEX_COLOR_RE.search(line)
        ]
        assert not hex_hits, f"Hardcoded hex literal(s) in {rel}:\n" + "\n".join(hex_hits)
        tree = ast.parse(src)
        assert tooltip_violations(rel, tree) == [], f"Tooltip >20 chars in {rel}"
        assert hype_violations(rel, tree) == [], f"Banned hype copy in {rel}"
        assert brand_violations(rel, tree) == [], f"Disallowed brand copy in {rel}"


@pytest.mark.parametrize("theme_name", ("obsidian", "alabaster"))
@pytest.mark.parametrize("dpi_scale", (1.25, 1.5, 2.0))
def test_d16_dual_theme_wcag_and_hidpi_zero_clipping(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    theme_name: str,
    dpi_scale: float,
) -> None:
    _seed_workspaces(tmp_path)
    hub = GlobalResumeHub(tmp_path, local_data_dir=tmp_path)

    studio_theme.apply(theme_name, app=qapp, accent="cobalt", density="comfortable", scale=100)
    scaled_font = QFont(qapp.font())
    scaled_font.setPointSizeF(round(9.5 * dpi_scale, 2))
    qapp.setFont(scaled_font)
    _flush(qapp)

    avail = QRect(0, 0, 940, 620)
    fake_screen = SimpleNamespace(availableGeometry=lambda: QRect(avail))
    monkeypatch.setattr("cozone.gui.studio.mini_pill.QGuiApplication.screenAt", lambda _pt: fake_screen)
    monkeypatch.setattr("cozone.gui.studio.mini_pill.QGuiApplication.primaryScreen", lambda: fake_screen)

    host_win = QWidget()
    host_win.setObjectName("ogStudioRoot")
    host_win.resize(940, 620)
    host_obj = _make_stub_host(tmp_path)
    host_obj.sched.total_speed = lambda: 6_400_000.0
    host_obj.sched.tasks = {"t1": SimpleNamespace(status="running")}

    bar = OmniBar(host_obj, host_win)
    bar.set_resume_hub(hub)
    bar.set_workspace_mode("grab")
    bar.set_compact(True)
    bar.apply_theme()
    bar.setGeometry(0, 0, 940, bar.height())
    pop = bar.attach_popover(host_win)
    pop.auto_probe = False
    help_ov = QuickHelpOverlay(host_win)
    pill = MiniFloatingPill(None)

    try:
        host_win.show()
        shared_search_history_store().clear("omnibar")
        shared_search_history_store().record("omnibar", "星际穿越 4K")
        bar.set_music_download_queue(
            active=2,
            queued=1,
            done=3,
            speed_bps=4_200_000.0,
            recent_title="晴天",
            quality_label="无损 FLAC",
            updated_at=5000.0,
        )
        entries = bar.refresh_resume_suggestions(limit=4, popup=False)
        bar.resume_menu_btn.click()
        bar.refresh_status()
        bar.setGeometry(0, 0, 940, bar.height())
        help_ov.popup()
        pill.set_resume_hint(entries[2])  # cinema
        pill.show()
        _flush(qapp)

        # Runtime tooltip length <= 20 non-whitespace chars
        for root_w in (bar, pop, help_ov, pill):
            for w in root_w.findChildren(QWidget):
                tip = w.toolTip()
                if tip:
                    assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip >20 on {w.objectName()}: {tip!r}"

        # Split resume buttons & bar controls fit 940px with zero overlap and zero clipping
        vis_ctrls = [
            w
            for w in (
                bar.rail_btn,
                bar.workspace_btn,
                bar.input,
                bar.cmd_btn,
                bar.resume_btn,
                bar.resume_menu_btn,
                bar.speed_btn,
                bar.mini_btn,
                bar.help_btn,
                bar.theme_btn,
            )
            if w.isVisible()
        ]
        for ctrl in vis_ctrls:
            assert bar.rect().contains(ctrl.geometry()), (
                f"[{theme_name}@{dpi_scale}] {ctrl.objectName()} overflows 940px bar: {ctrl.geometry()}"
            )
        for i, a in enumerate(vis_ctrls):
            for b in vis_ctrls[i + 1 :]:
                assert not a.geometry().intersects(b.geometry()), (
                    f"[{theme_name}@{dpi_scale}] overlap: {a.objectName()} vs {b.objectName()}"
                )

        # Also check restored cmd_btn fit at 1260px non-compact
        host_win.resize(1260, 830)
        bar.set_compact(False)
        bar.setGeometry(0, 0, 1260, bar.height())
        _flush(qapp)
        assert bar.cmd_btn.isVisible() is True
        assert bar.rect().contains(bar.cmd_btn.geometry())
        cmd_fm = QFontMetrics(bar.cmd_btn.font())
        assert bar.cmd_btn.contentsRect().height() >= max(cmd_fm.height(), cmd_fm.boundingRect(bar.cmd_btn.text()).height())

        # WCAG >= 4.5:1 across OmniBar (including cmd_btn + resume_btn), Popover, QuickHelpOverlay, MiniFloatingPill
        for root_name, root_w, def_bg in (
            ("OmniBar", bar, "surface"),
            ("IntentPopover", pop, "card"),
            ("QuickHelpOverlay", help_ov, "card"),
            ("MiniFloatingPill", pill, "card"),
        ):
            for w in root_w.findChildren(QWidget):
                if not w.isVisible() or not w.isEnabled() or not isinstance(w, (QLabel, QPushButton, QLineEdit)):
                    continue
                txt = w.text().strip() if hasattr(w, "text") else ""
                if isinstance(w, QLineEdit):
                    txt = txt or w.placeholderText().strip()
                if not txt:
                    continue
                fg = _effective_fg_color(w)
                bg = _effective_bg_color(w, def_bg)
                ratio = wcag_contrast_ratio(fg, bg)
                assert ratio >= 4.5, (
                    f"[{theme_name}@{dpi_scale}] {root_name}.{w.objectName()}({txt!r}) "
                    f"contrast {ratio:.2f} < 4.5 (fg={fg.name()}, bg={bg.name()})"
                )

        # MiniFloatingPill zero-clip & screen containment with 4th resume_btn visible
        fit = pill.verify_layout_fit()
        assert all(fit.values()), f"[{theme_name}@{dpi_scale}] MiniPill clip: {fit}"
        assert avail.contains(pill.frameGeometry())
    finally:
        pop.dismiss()
        help_ov.dismiss()
        bar.shutdown()
        pill.close()
        pill.deleteLater()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 6. Offscreen 1260x830 Dual-Theme Screenshot Renderer
# ---------------------------------------------------------------------------


def render_d16_verification_screenshots(
    qapp: QApplication, data_dir: Path, out_dir: Path
) -> tuple[Path, Path]:
    """Render real offscreen 1260x830 obsidian & alabaster screenshots of OmniBar + MiniPill + QuickHelp."""
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    cjk_family = ""
    for font_file in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf"):
        cand = win_fonts / font_file
        if cand.is_file():
            fid = QFontDatabase.addApplicationFont(str(cand))
            if fid >= 0 and not cjk_family:
                fams = QFontDatabase.applicationFontFamilies(fid)
                if fams:
                    cjk_family = fams[0]

    _seed_workspaces(data_dir)
    hub = GlobalResumeHub(data_dir, local_data_dir=data_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    prev_font = QFont(qapp.font())

    try:
        for theme_key, fname in (
            ("obsidian", "D16_omnibar_minipill_obsidian.png"),
            ("alabaster", "D16_omnibar_minipill_alabaster.png"),
        ):
            studio_theme.apply(theme_key, app=qapp, accent="cobalt", density="comfortable", scale=100)
            ui_font = QFont(cjk_family) if cjk_family else QFont(prev_font)
            ui_font.setPointSizeF(10.0)
            qapp.setFont(ui_font)
            _flush(qapp)

            host_win = QWidget()
            host_win.setObjectName("ogStudioRoot")
            host_win.resize(1260, 830)
            host_win.setStyleSheet(f"QWidget#ogStudioRoot {{ background: {studio_theme.token('bg')}; }}")
            host_obj = _make_stub_host(data_dir)
            # Simulate paused=True with empty queue to verify empty-queue guard keeps speed_btn hidden
            host_obj.sched.paused = True
            host_obj.sched.tasks = {}

            bar = OmniBar(host_obj, host_win)
            bar.set_resume_hub(hub)
            bar.set_nav_rail_visible(False)
            bar.set_workspace_mode("grab")
            bar.set_compact(True)
            bar.set_compact(False)  # Restore cmd_btn (Ctrl K)
            bar.set_frameless_controls(True)
            bar.apply_theme()
            bar.setGeometry(0, 0, 1260, bar.height())

            pop = bar.attach_popover(host_win)
            pop.auto_probe = False

            help_host = QWidget()
            help_host.resize(620, 488)
            help_host.setStyleSheet(f"background: {studio_theme.token('bg')};")
            help_host._current_workspace = "cinema"
            help_ov = QuickHelpOverlay(help_host)

            pills: list[tuple[str, MiniFloatingPill]] = []
            try:
                host_win.show()
                help_host.show()
                shared_search_history_store().clear("omnibar")
                shared_search_history_store().record("omnibar", "星际穿越 4K")
                shared_search_history_store().record("omnibar", "三体全集 EPUB")

                bar.set_music_download_queue(
                    active=2,
                    queued=1,
                    done=5,
                    speed_bps=4_400_000.0,
                    recent_title="晴天",
                    quality_label="无损 FLAC",
                    updated_at=5000.0,
                )
                entries = bar.refresh_resume_suggestions(limit=4, popup=False)
                bar.refresh_status()
                assert bar.cmd_btn.isVisible() is True
                assert bar.resume_btn.isVisible() is True
                assert bar.resume_menu_btn.isVisible() is True
                assert bar.speed_btn.isHidden() is True

                bar.resume_menu_btn.click()
                pop.move(630, bar.height() + 14)
                help_ov.popup()
                help_ov.setGeometry(10, 10, 600, 468)
                _flush(qapp, 6)

                specs = [
                    (
                        "音乐下载 · 点击直达队列",
                        lambda p: p.set_music_download_hint(
                            active=2,
                            queued=1,
                            done=5,
                            speed_bps=4_400_000.0,
                            recent_title="晴天",
                            quality_label="无损 FLAC",
                        ),
                    ),
                    ("影院续看 · 点击恢复播放", lambda p: p.set_resume_hint(entries[2])),
                    ("电子书续读 · 点击回到章节", lambda p: p.set_resume_hint(entries[1])),
                    ("空队列暂停态 · 保持冷静待命", lambda p: p.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=True)),
                ]
                for caption, cfg_fn in specs:
                    p = MiniFloatingPill(None)
                    p.move(140, 140)
                    cfg_fn(p)
                    p.show()
                    p.setFocus()
                    for b in (p.resume_btn, p.pause_btn, p.restore_btn, p._close_btn):
                        b.clearFocus()
                    _flush(qapp, 3)
                    assert all(p.verify_layout_fit().values()), f"{theme_key} pill clip: {caption}"
                    pills.append((caption, p))

                win_pix = host_win.grab()
                help_pix = help_ov.grab()
                canvas = QImage(1260, 830, QImage.Format_ARGB32_Premultiplied)
                canvas.fill(QColor(studio_theme.token("bg")))
                painter = QPainter(canvas)
                painter.setRenderHint(QPainter.Antialiasing, True)
                painter.drawPixmap(0, 0, win_pix)
                painter.drawPixmap(18, bar.height() + 14, help_pix)

                sec_y = 562
                sec_font = QFont(ui_font)
                sec_font.setPointSizeF(11.0)
                sec_font.setWeight(QFont.Weight.DemiBold)
                painter.setFont(sec_font)
                painter.setPen(QColor(studio_theme.token("text")))
                painter.drawText(
                    28,
                    sec_y,
                    "D16 · 分体继续上次 + Ctrl K 恢复 + 空队列守卫 + MiniFloatingPill 点击续播 + 统一快捷键",
                )

                cap_font = QFont(ui_font)
                cap_font.setPointSizeF(9.5)
                for idx, (caption, p) in enumerate(pills):
                    col = idx % 2
                    row = idx // 2
                    x = 28 + col * 612
                    y = sec_y + 18 + row * 114
                    painter.setFont(cap_font)
                    painter.setPen(QColor(studio_theme.token("muted")))
                    painter.drawText(x + 4, y + 16, caption)
                    painter.drawPixmap(x, y + 26, p.grab())

                painter.end()
                dest = out_dir / fname
                assert canvas.width() == 1260 and canvas.height() == 830
                assert canvas.save(str(dest)), f"Failed to save screenshot {dest}"
                saved.append(dest)
            finally:
                for _cap, p in pills:
                    p.close()
                    p.deleteLater()
                help_ov.dismiss()
                help_host.close()
                help_host.deleteLater()
                pop.dismiss()
                bar.shutdown()
                host_win.close()
                host_win.deleteLater()
                _flush(qapp, 6)
    finally:
        qapp.setFont(prev_font)
        _flush(qapp)

    return (saved[0], saved[1])


def test_d16_offscreen_screenshots_render_1260x830_both_themes(
    qapp: QApplication, tmp_path: Path
) -> None:
    obs_path, ala_path = render_d16_verification_screenshots(
        qapp,
        tmp_path / "profile",
        tmp_path / "screens",
    )
    for fp in (obs_path, ala_path):
        assert fp.is_file() and fp.stat().st_size > 8_000
        img = QImage(str(fp))
        assert not img.isNull()
        assert (img.width(), img.height()) == (1260, 830)


def test_d16_owned_files_pass_privacy_gate_zero_hits() -> None:
    from tools import privacy_gate

    needles = privacy_gate.words()
    owned = (
        REPO_ROOT / "cozone/gui/studio/omnibar.py",
        REPO_ROOT / "cozone/gui/studio/mini_pill.py",
        REPO_ROOT / "tests/test_v140_d16_omnibar_split_resume.py",
    )
    for path in owned:
        raw = path.read_bytes()
        assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), (
            f"privacy_gate hit in {path.relative_to(REPO_ROOT).as_posix()}"
        )
