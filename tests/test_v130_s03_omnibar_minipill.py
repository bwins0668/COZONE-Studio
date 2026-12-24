"""v1.3.0 S03 regression suite: OmniBar & MiniPill retired music-player cleanup,
4 active-surface resume/download shortcuts, dual-theme WCAG >= 4.5:1 contrast,
and 125%/150%/200% HiDPI + 940x620 zero-clipping verification.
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

from PySide6.QtCore import QCoreApplication, QEvent, QRect, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QImage, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)

from cozone.core import settings as S
from cozone.core.global_resume_hub import (
    CINEMA_DB_FILENAME,
    EBOOK_DB_FILENAME,
    LIVE_PREFS_FILENAME,
    MUSIC_SESSION_FILENAME,
    GlobalResumeHub,
    ResumeEntry,
)
from cozone.core.search_history_store import shared_search_history_store
from cozone.gui.studio import motion as M
from cozone.gui.studio.mini_pill import MiniFloatingPill, QuickHelpOverlay
from cozone.gui.studio.omnibar import IntentPopover, OmniBar, WorkspaceSwitcherPopover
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

    def analyse_text(raw: str) -> dict:
        low = raw.strip().lower()
        if "y.qq.com" in low or "music.163.com" in low:
            cand = SimpleNamespace(url=raw.strip(), raw_url=raw, platform="unknown")
            return {
                "count": 1,
                "platforms": ["unknown"],
                "candidates": [cand],
                "needs_netdisk_code": False,
                "restored_count": 0,
            }
        return {"count": 0, "platforms": [], "candidates": [], "needs_netdisk_code": False}

    return SimpleNamespace(
        s=settings_obj,
        sched=sched,
        analyse_text=analyse_text,
        unread_notice_count=lambda: 0,
    )


def _seed_active_surfaces(base_dir: Path, *, include_legacy_music: bool = False) -> None:
    base_dir.mkdir(parents=True, exist_ok=True)
    for fname in (CINEMA_DB_FILENAME, EBOOK_DB_FILENAME, LIVE_PREFS_FILENAME, MUSIC_SESSION_FILENAME):
        (base_dir / fname).unlink(missing_ok=True)

    # 1) Cinema watch resume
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

    # 2) Ebook last chapter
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

    # 3) Live last channel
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

    if include_legacy_music:
        (base_dir / MUSIC_SESSION_FILENAME).write_text(
            json.dumps(
                {
                    "schema": 1,
                    "active_index": 1,
                    "position_s": 95.0,
                    "updated_at": 2800.0,
                    "play_mode": "loop",
                    "queue": [
                        {"title": "序曲", "artist": "久石让", "album": "天空之城", "source": "wy", "song_id": "101"},
                        {"title": "月光奏鸣曲", "artist": "贝多芬", "album": "古典臻选", "source": "wy", "song_id": "202"},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )


@pytest.fixture(autouse=True)
def _restore_theme_and_font(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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


# ---------------------------------------------------------------------------
# 1. Retired Music-Player Cleanup & Backward Compatibility
# ---------------------------------------------------------------------------


def test_omnibar_retires_music_playback_state_and_sanitizes_legacy_entries(
    qapp: QApplication, tmp_path: Path
) -> None:
    _seed_active_surfaces(tmp_path, include_legacy_music=True)
    hub = GlobalResumeHub(tmp_path, local_data_dir=tmp_path)

    host_win = QWidget()
    host_win.resize(1260, 830)
    bar = OmniBar(_make_stub_host(tmp_path), host_win)
    bar.set_resume_hub(hub)
    pop = bar.attach_popover(host_win)
    pop.auto_probe = False

    try:
        loaded = bar.refresh_resume_suggestions(limit=4)
        assert [e.workspace for e in loaded] == ["ebook", "cinema", "live", "music"]

        # Legacy music_last_session entry must render as Music Downloader copy (no player timestamps or 播放中)
        chips = bar.resume_chip_buttons()
        assert len(chips) == 4
        music_chip = chips[3]
        assert "音乐下载" in music_chip.text()
        assert "月光奏鸣曲" in music_chip.text()
        for retired_tok in ("正在播放", "播放中", "音乐播放", "♪", "01:35"):
            assert retired_tok not in music_chip.text(), f"Retired copy {retired_tok!r} leaked into {music_chip.text()!r}"
        assert len(re.sub(r"\s+", "", music_chip.toolTip())) <= 20

        # Backward-compatible sync_music_playback_state never enables retired playing mode on OmniBar
        bar.sync_music_playback_state(playing=True, title="夜曲 - 周杰伦", track_id="legacy-1", invalid=False)
        assert bar._music_playing is False
        assert bar.resume_btn.property("playing") is False
        for retired_tok in ("正在播放", "播放中", "♪"):
            assert retired_tok not in bar.resume_btn.text()

        # Invalid music entry purge still works identically
        bar.sync_music_playback_state(playing=False, title="月光奏鸣曲", track_id="202", invalid=True)
        assert all(e.title != "月光奏鸣曲" for e in bar.resume_entries())
    finally:
        pop.dismiss()
        bar.shutdown()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 2. Four Active Surfaces on "继续上次" Resume Pill & MiniFloatingPill
# ---------------------------------------------------------------------------


def test_four_active_surfaces_and_music_downloader_shortcut_on_omnibar_and_minipill(
    qapp: QApplication, tmp_path: Path
) -> None:
    _seed_active_surfaces(tmp_path, include_legacy_music=True)
    hub = GlobalResumeHub(tmp_path, local_data_dir=tmp_path)

    host_win = QWidget()
    host_win.resize(1260, 830)
    bar = OmniBar(_make_stub_host(tmp_path), host_win)
    bar.set_resume_hub(hub)
    pop = bar.attach_popover(host_win)
    pop.auto_probe = False
    pill = MiniFloatingPill(None)

    emitted: list[ResumeEntry] = []
    bar.resume_requested.connect(emitted.append)

    try:
        host_win.show()
        # Bind active Music Downloader queue shortcut -> replaces retired music_last_session entry and ranks first
        dl_entry = bar.set_music_download_queue(
            active=2,
            queued=3,
            done=4,
            speed_bps=4_400_000.0,
            recent_title="晴天",
            quality_label="无损 FLAC",
            updated_at=5000.0,
        )
        assert dl_entry is not None
        assert dl_entry.workspace == "music"
        assert dl_entry.payload["kind"] == "music_download_queue"
        assert dl_entry.payload["target_page"] == "music_discover"

        loaded = bar.refresh_resume_suggestions(limit=4, popup=True)
        assert [e.workspace for e in loaded] == ["music", "ebook", "cinema", "live"]
        assert bar.resume_btn.isVisible()
        assert "音乐下载" in bar.resume_btn.text()
        assert "2 进行" in bar.resume_btn.text()
        assert "影院续看" in pop.path_lbl.text() and "音乐下载" in pop.path_lbl.text()

        chips = bar.resume_chip_buttons()
        assert len(chips) == 4
        assert "音乐下载" in chips[0].text() and "晴天" in chips[0].text()
        assert "电子书" in chips[1].text() and "三体全集" in chips[1].text()
        assert "影院" in chips[2].text() and "星际穿越" in chips[2].text()
        assert "直播" in chips[3].text() and "NHK World" in chips[3].text()

        # Click Music Downloader shortcut chip -> emits ResumeEntry targeting music_discover
        chips[0].click()
        _flush(qapp)
        assert len(emitted) == 1
        assert emitted[0].workspace == "music"
        assert emitted[0].payload["target_page"] == "music_discover"

        # Clear active music download queue cleanly
        bar.clear_music_download_queue()
        assert bar.music_download_shortcut() is None

        # Private portal & raw playback errors rejected by set_music_download_queue
        assert bar.set_music_download_queue(recent_title="PlaybackError: decode failed") is None
        assert bar.set_music_download_queue(recent_title="javdb secret") is None

        # MiniFloatingPill: active Music Downloader hint retires legacy playback & renders cleanly
        pill.show()
        pill.set_now_playing_hint("旧播放器歌曲", playing=True)
        pill.set_hifi_badge("Bit-Perfect 96k/24b", bit_perfect=True)
        assert pill.set_music_download_hint(
            active=2,
            queued=1,
            done=3,
            speed_bps=3_800_000.0,
            recent_title="渡口",
            quality_label="无损 FLAC",
        ) is True
        _flush(qapp)
        assert pill._music_playing is False
        assert pill.hifi_badge.isHidden()
        assert "↓" in pill.speed_lbl.text()
        assert "音乐" in pill.sub_lbl.text()
        assert pill.state_badge.text() == "音乐下载"
        for retired_tok in ("正在播放", "播放中", "♪"):
            assert retired_tok not in pill.speed_lbl.text()
            assert retired_tok not in pill.sub_lbl.text()

        # Main transfer queue outranks Music Downloader hint
        pill.update_metrics(speed_bps=9_500_000.0, running=1, queued=2, avg_pct=50.0, paused=False)
        assert "1 进行 · 2 排队" in pill.sub_lbl.text()

        # Return main queue to idle + clear active music downloads -> shows recent music download
        pill.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=False)
        pill.set_music_download_hint(done=5, recent_title="晴天")
        assert pill.speed_lbl.text() == "空闲"
        assert "晴天" in pill.sub_lbl.text()
        assert pill.state_badge.text() == "音乐下载"

        # Clear music downloads & verify all 4 active surface ResumeEntries on MiniFloatingPill
        pill.clear_music_download_hint()
        for entry, expect_badge, expect_sub in (
            (loaded[2], "影院", "续看：星际穿越"),
            (loaded[3], "直播", "频道：NHK World"),
            (loaded[1], "电子书", "续读：三体全集"),
            (dl_entry, "音乐下载", "音乐"),
        ):
            assert pill.set_resume_hint(entry) is True
            _flush(qapp)
            assert pill.state_badge.text() == expect_badge
            assert expect_sub in pill.sub_lbl.text()
            assert all(pill.verify_layout_fit().values())

        # set_music_standby(clear_music_resume=True) resets to calm standby
        pill.set_music_standby(clear_music_resume=True)
        assert pill.speed_lbl.text() == "空闲"
        assert pill.state_badge.text() == "待命"
    finally:
        pop.dismiss()
        bar.shutdown()
        pill.close()
        pill.deleteLater()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 3. Static Hygiene: Zero #RRGGBB Hex, Zero CNHiFi, Tooltips <= 20, Copy Guard
# ---------------------------------------------------------------------------


def test_static_zero_hex_zero_cnhifi_tooltips_and_copy_guard() -> None:
    for rel in ("studio/omnibar.py", "studio/mini_pill.py"):
        path = REPO_ROOT / "cozone/gui" / rel
        src = path.read_text(encoding="utf-8-sig")

        hex_hits = [
            f"{ln}: {line.strip()}"
            for ln, line in enumerate(src.splitlines(), 1)
            if _HEX_COLOR_RE.search(line)
        ]
        assert not hex_hits, f"Hardcoded hex literal(s) in {rel}:\n" + "\n".join(hex_hits)
        assert "cnhifi" not in src.lower(), f"Retired CNHiFi reference found in {rel}"

        tree = ast.parse(src)
        assert tooltip_violations(rel, tree) == [], f"Tooltip >20 chars in {rel}"
        assert hype_violations(rel, tree) == [], f"Banned hype copy in {rel}"
        assert brand_violations(rel, tree) == [], f"Disallowed brand copy in {rel}"


# ---------------------------------------------------------------------------
# 4. Dual-Theme (obsidian + alabaster) WCAG >= 4.5:1 & 125%/150%/200% DPI + 940x620
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
@pytest.mark.parametrize("dpi_scale", (1.0, 1.25, 1.5, 2.0))
def test_dual_theme_wcag_and_hidpi_940x620_zero_clipping(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    theme_name: str,
    dpi_scale: float,
) -> None:
    _seed_active_surfaces(tmp_path)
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
    bar.set_compact(True)
    bar.set_workspace_mode("grab")
    bar.apply_theme()
    bar.setGeometry(0, 0, 940, bar.height())
    pop = bar.attach_popover(host_win)
    pop.auto_probe = False
    ws_pop = WorkspaceSwitcherPopover(host_win, bar.workspace_btn)
    help_ov = QuickHelpOverlay(host_win)
    pill = MiniFloatingPill(None)

    try:
        host_win.show()
        shared_search_history_store().clear("omnibar")
        shared_search_history_store().record("omnibar", "周杰伦 无损")
        shared_search_history_store().record("omnibar", "星际穿越")

        bar.set_music_download_queue(
            active=2,
            queued=1,
            done=3,
            speed_bps=4_200_000.0,
            recent_title="晴天",
            quality_label="无损 FLAC",
            updated_at=5000.0,
        )
        entries = bar.refresh_resume_suggestions(limit=4, popup=True)
        assert len(entries) == 4
        bar.refresh_status()
        bar.setGeometry(0, 0, 940, bar.height())
        ws_pop.popup()
        help_ov.popup()
        pill.set_music_download_hint(
            active=2,
            queued=1,
            speed_bps=4_200_000.0,
            recent_title="晴天",
            quality_label="无损 FLAC",
        )
        pill.show()
        _flush(qapp)

        # 1) Runtime tooltip <= 20 non-whitespace chars across all 5 widgets
        for root_w in (bar, pop, ws_pop, help_ov, pill):
            for w in root_w.findChildren(QWidget):
                tip = w.toolTip()
                if tip:
                    assert len(re.sub(r"\s+", "", tip)) <= 20, (
                        f"[{theme_name}@{dpi_scale}] Tooltip > 20 chars on {w.objectName()}: {tip!r}"
                    )

        # 2) WCAG >= 4.5:1 contrast across all 5 components in obsidian & alabaster
        for root_name, root_w, def_bg in (
            ("OmniBar", bar, "surface"),
            ("IntentPopover", pop, "card"),
            ("WorkspaceSwitcherPopover", ws_pop, "card"),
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
                    f"[{theme_name}@{dpi_scale}] {root_name}.{w.objectName() or type(w).__name__}({txt!r}) "
                    f"contrast {ratio:.2f} < 4.5 (fg={fg.name()}, bg={bg.name()})"
                )

        # 3) Zero Chinese text clipping & zero overlap at 940x620 across 100%/125%/150%/200% DPI
        vis_ctrls = [
            w
            for w in (
                bar.rail_btn,
                bar.workspace_btn,
                bar.input,
                bar.resume_btn,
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
                    f"[{theme_name}@{dpi_scale}] OmniBar overlap: {a.geometry()} vs {b.geometry()}"
                )

        for btn in (bar.resume_btn, bar.speed_btn):
            if btn.isVisible():
                fm = QFontMetrics(btn.font())
                req_h = max(fm.height(), fm.boundingRect(btn.text()).height())
                assert btn.contentsRect().height() >= req_h, (
                    f"[{theme_name}@{dpi_scale}] {btn.objectName()} v-clipped: {btn.contentsRect().height()} < {req_h}"
                )

        # All 4 resume chips unclipped & IntentPopover fits within 940x620
        assert host_win.rect().contains(pop.geometry()), (
            f"[{theme_name}@{dpi_scale}] IntentPopover(4 chips) overflows 940x620: {pop.geometry()}"
        )
        for chip_btn in bar.resume_chip_buttons():
            fm = QFontMetrics(chip_btn.font())
            req_h = max(fm.height(), fm.boundingRect(chip_btn.text()).height())
            assert chip_btn.contentsRect().height() >= req_h
            assert chip_btn.width() >= fm.horizontalAdvance(chip_btn.text())

        # MiniFloatingPill zero-clip & screen clamp across active-surface states at 940x620
        for setter in (
            lambda: pill.set_music_download_hint(active=2, queued=1, speed_bps=4_200_000.0, recent_title="晴天", quality_label="无损 FLAC"),
            lambda: (pill.clear_music_download_hint(), pill.set_resume_hint(entries[2])),  # cinema
            lambda: pill.set_resume_hint(entries[3]),  # live
            lambda: pill.set_resume_hint(entries[1]),  # ebook
        ):
            setter()
            _flush(qapp)
            fit = pill.verify_layout_fit()
            assert all(fit.values()), f"[{theme_name}@{dpi_scale}] MiniPill clip: {fit}"
            assert avail.contains(pill.frameGeometry())

        # Music URL analysis state in IntentPopover shows open_music_btn unclipped with >= 4.5:1 contrast
        pop.show_analysis(
            "https://y.qq.com/n/ryqq/playlist/987654",
            host_obj.analyse_text("https://y.qq.com/n/ryqq/playlist/987654"),
            host_obj,
        )
        _flush(qapp)
        assert pop.open_music_btn.isVisible()
        assert host_win.rect().contains(pop.geometry())
        om_fg = _effective_fg_color(pop.open_music_btn)
        om_bg = _effective_bg_color(pop.open_music_btn, "card")
        assert wcag_contrast_ratio(om_fg, om_bg) >= 4.5
    finally:
        ws_pop.dismiss()
        pop.dismiss()
        help_ov.dismiss()
        bar.shutdown()
        pill.close()
        pill.deleteLater()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 6)


# ---------------------------------------------------------------------------
# 5. Offscreen 1260x830 Dual-Theme Screenshot Renderer
# ---------------------------------------------------------------------------


def render_s03_verification_screenshots(
    qapp: QApplication, data_dir: Path, out_dir: Path
) -> tuple[Path, Path]:
    """Render real offscreen 1260x830 dual-theme screenshots of OmniBar + 4-surface Popover + MiniPills."""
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

    _seed_active_surfaces(data_dir)
    hub = GlobalResumeHub(data_dir, local_data_dir=data_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    prev_font = QFont(qapp.font())

    try:
        for theme_key, fname in (
            ("obsidian", "C03_omnibar_minipill_obsidian.png"),
            ("alabaster", "C03_omnibar_minipill_alabaster.png"),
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
            host_obj.sched.total_speed = lambda: 11_600_000.0
            host_obj.sched.tasks = {"t1": SimpleNamespace(status="running")}

            bar = OmniBar(host_obj, host_win)
            bar.set_resume_hub(hub)
            bar.set_nav_rail_visible(False)
            bar.set_workspace_mode("grab")
            bar.set_frameless_controls(True)
            bar.apply_theme()
            bar.setGeometry(0, 0, 1260, bar.height())

            pop = bar.attach_popover(host_win)
            pop.auto_probe = False
            ws_pop = WorkspaceSwitcherPopover(host_win, bar.workspace_btn)

            pills: list[tuple[str, MiniFloatingPill]] = []
            try:
                host_win.show()
                shared_search_history_store().clear("omnibar")
                shared_search_history_store().record("omnibar", "周杰伦 晴天 无损")
                shared_search_history_store().record("omnibar", "星际穿越 4K")
                shared_search_history_store().record("omnibar", "三体全集 EPUB")

                bar.set_music_download_queue(
                    active=2,
                    queued=3,
                    done=5,
                    speed_bps=4_400_000.0,
                    recent_title="晴天",
                    quality_label="无损 FLAC",
                    updated_at=5000.0,
                )
                entries = bar.refresh_resume_suggestions(limit=4, popup=True)
                bar.refresh_status()
                ws_pop.popup()
                # Position WorkspaceSwitcherPopover on left, IntentPopover on center-right so neither overlaps
                ws_pop.move(16, bar.height() + 14)
                pop.move(496, bar.height() + 14)
                _flush(qapp, 6)

                # Build 4 MiniFloatingPill instances showing all 4 active surfaces
                specs = [
                    (
                        "音乐下载 · 活跃并发队列",
                        lambda p: p.set_music_download_hint(
                            active=2,
                            queued=3,
                            done=5,
                            speed_bps=4_400_000.0,
                            recent_title="晴天",
                            quality_label="无损 FLAC",
                        ),
                    ),
                    ("影院 · 续看上次进度", lambda p: p.set_resume_hint(entries[2])),
                    ("直播 · 上次收看频道", lambda p: p.set_resume_hint(entries[3])),
                    ("电子书 · 续读上次章节", lambda p: p.set_resume_hint(entries[1])),
                ]
                for caption, cfg_fn in specs:
                    p = MiniFloatingPill(None)
                    p.move(160, 160)
                    cfg_fn(p)
                    p.show()
                    p._hover_peek = caption.startswith(("影院", "电子书"))
                    p._refresh_status(force=True)
                    p.pause_btn.clearFocus()
                    p.clearFocus()
                    _flush(qapp, 3)
                    assert all(p.verify_layout_fit().values()), f"{theme_key} pill clip: {caption}"
                    pills.append((caption, p))

                win_pix = host_win.grab()
                canvas = QImage(1260, 830, QImage.Format_ARGB32_Premultiplied)
                canvas.fill(QColor(studio_theme.token("bg")))
                painter = QPainter(canvas)
                painter.setRenderHint(QPainter.Antialiasing, True)
                painter.drawPixmap(0, 0, win_pix)

                # Section title & 2x2 MiniFloatingPill showcase grid in lower half
                sec_y = 498
                sec_font = QFont(ui_font)
                sec_font.setPointSizeF(11.0)
                sec_font.setWeight(QFont.Weight.DemiBold)
                painter.setFont(sec_font)
                painter.setPen(QColor(studio_theme.token("text")))
                painter.drawText(28, sec_y, "MiniFloatingPill 四大活跃场景（零废弃播放器状态 · 双主题高对比）")

                cap_font = QFont(ui_font)
                cap_font.setPointSizeF(9.5)
                for idx, (caption, p) in enumerate(pills):
                    col = idx % 2
                    row = idx // 2
                    x = 28 + col * 612
                    y = sec_y + 24 + row * 124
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
                ws_pop.dismiss()
                pop.dismiss()
                bar.shutdown()
                host_win.close()
                host_win.deleteLater()
                _flush(qapp, 6)
    finally:
        qapp.setFont(prev_font)
        _flush(qapp)

    return (saved[0], saved[1])


def test_s03_offscreen_screenshots_render_1260x830_both_themes(
    qapp: QApplication, tmp_path: Path
) -> None:
    obs_path, ala_path = render_s03_verification_screenshots(
        qapp,
        tmp_path / "profile",
        tmp_path / "screens",
    )
    for fp in (obs_path, ala_path):
        assert fp.is_file() and fp.stat().st_size > 8_000
        img = QImage(str(fp))
        assert not img.isNull()
        assert (img.width(), img.height()) == (1260, 830)


def test_s03_owned_files_pass_privacy_gate_zero_hits() -> None:
    from tools import privacy_gate

    needles = privacy_gate.words()
    owned = (
        REPO_ROOT / "cozone/gui/studio/omnibar.py",
        REPO_ROOT / "cozone/gui/studio/mini_pill.py",
        REPO_ROOT / "tests/test_v130_s03_omnibar_minipill.py",
    )
    for path in owned:
        raw = path.read_bytes()
        assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), (
            f"privacy_gate hit in {path.relative_to(REPO_ROOT).as_posix()}"
        )


