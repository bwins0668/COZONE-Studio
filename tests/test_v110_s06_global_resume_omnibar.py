"""v1.1.0 S06 regression suite: GlobalResumeHub, OmniBar instant resume chips & MiniPill 4-theme HiDPI polish."""
from __future__ import annotations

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
    MUSIC_DB_FILENAME,
    MUSIC_SESSION_FILENAME,
    GlobalResumeHub,
    ResumeEntry,
    is_private_portal_entry,
)
from cozone.core.search_history_store import shared_search_history_store
from cozone.gui.studio import motion as M
from cozone.gui.studio.mini_pill import MiniFloatingPill
from cozone.gui.studio.omnibar import OmniBar
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _rel_luminance(col: QColor) -> float:
    def _lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(col.redF()) + 0.7152 * _lin(col.greenF()) + 0.0722 * _lin(col.blueF())


def _wcag_contrast(fg: QColor, bg: QColor) -> float:
    l1, l2 = _rel_luminance(fg), _rel_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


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
    return QColor(studio_theme.token("text"))


def _effective_bg_color(widget: QWidget, default_token: str = "card") -> QColor:
    cur: QWidget | None = widget
    while cur is not None:
        qss_bg = _extract_qss_color(cur.styleSheet(), "background") or _extract_qss_color(
            cur.styleSheet(), "background-color"
        )
        if qss_bg is not None and qss_bg.alpha() >= 200:
            return qss_bg
        if isinstance(cur, QLineEdit):
            return QColor(studio_theme.token("input"))
        if cur.objectName() == "studioTopBar":
            return QColor(studio_theme.token("surface"))
        if cur.objectName() in ("studioPopover", "studioMiniPill"):
            return QColor(studio_theme.token("card"))
        if cur.objectName() == "studioSearchHistoryChip":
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


@pytest.fixture(autouse=True)
def _isolate_env(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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


def _seed_public_workspace_progress(base_dir: Path) -> None:
    base_dir.mkdir(parents=True, exist_ok=True)

    # 1) Cinema: cinema_state.db (updated_at = 3200.0, position = 754s / 2700s -> 12:34 / 45:00)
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

    # 2) Ebook: ebook_library.db (updated_at = 4500.0 -> newest!)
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

    # 3) Music: music_last_session.json (updated_at = 2800.0, active_index = 1 of 4, position_s = 95)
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
                    {"title": "月光奏鸣曲", "artist": "贝多芬", "album": "古典臻选", "source": "wy", "song_id": "202", "duration_sec": 360},
                    {"title": "四季 · 春", "artist": "维瓦尔第", "album": "古典臻选", "source": "wy", "song_id": "303"},
                    {"title": "夜曲", "artist": "肖邦", "album": "钢琴集", "source": "wy", "song_id": "404"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 4) Live: live-prefs.json (updated_at = 1900.0)
    (base_dir / LIVE_PREFS_FILENAME).write_text(
        json.dumps(
            {
                "last_channel_key": "nhk-world-japan",
                "last_channel_name": "NHK World",
                "last_channel_country": "日本",
                "last_channel_category": "新闻资讯",
                "last_source_key": "jp",
                "updated_at": 1900.0,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_zero_hardcoded_hex_colors_in_omnibar_and_minipill() -> None:
    studio_dir = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio"
    hex_pat = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for fname in ("omnibar.py", "mini_pill.py"):
        src = (studio_dir / fname).read_text(encoding="utf-8")
        hits = [
            f"{lineno}: {line.strip()}"
            for lineno, line in enumerate(src.splitlines(), 1)
            if hex_pat.search(line)
        ]
        assert not hits, f"Residual hardcoded hex color(s) in {fname}:\n" + "\n".join(hits)


def test_global_resume_hub_aggregates_and_sorts_across_workspaces_readonly(tmp_path: Path) -> None:
    empty_dir = tmp_path / "nonexistent_profile"
    hub_empty = GlobalResumeHub(empty_dir, local_data_dir=empty_dir)
    assert hub_empty.list_recent(limit=5) == []
    assert hub_empty.latest() is None
    # Zero side effects: reading missing directory must NOT create it
    assert not empty_dir.exists()

    data_dir = tmp_path / "profile"
    _seed_public_workspace_progress(data_dir)
    before_files = sorted(p.name for p in data_dir.iterdir())

    hub = GlobalResumeHub(data_dir, local_data_dir=data_dir)
    top3 = hub.list_recent(limit=3)
    assert [e.workspace for e in top3] == ["ebook", "cinema", "music"]

    # Ebook entry verification
    eb = top3[0]
    assert isinstance(eb, ResumeEntry)
    assert eb.item_id == "book:three-body"
    assert eb.title == "三体全集"
    assert "第五章 科学边界" in eb.subtitle
    assert "刘慈欣" in eb.subtitle
    assert "64%" in eb.progress_label
    assert eb.position_value == pytest.approx(64.0)
    assert eb.updated_at == pytest.approx(4500.0)
    assert eb.payload["chapter_title"] == "第五章 科学边界"

    # Cinema entry verification (exact seconds position_s / duration_s)
    ci = top3[1]
    assert ci.item_id == "cinema:interstellar"
    assert ci.title == "星际穿越"
    assert "第 03 集" in ci.subtitle
    assert ci.progress_label == "12:34 / 45:00"
    assert ci.position_value == pytest.approx(754.0)
    assert ci.payload["position_s"] == pytest.approx(754.0)
    assert ci.payload["duration_s"] == pytest.approx(2700.0)

    # Music entry verification (track & queue offset)
    mu = top3[2]
    assert mu.title == "月光奏鸣曲"
    assert "贝多芬" in mu.subtitle
    assert "队列 2/4" in mu.progress_label
    assert "01:35" in mu.progress_label
    assert mu.payload["active_index"] == 1
    assert mu.payload["queue_length"] == 4

    # All 4 workspaces when limit=5
    all4 = hub.list_recent(limit=5)
    assert [e.workspace for e in all4] == ["ebook", "cinema", "music", "live"]
    assert all4[3].title == "NHK World"
    assert json.loads(json.dumps([e.to_dict() for e in all4]))

    # Music fallback to music_library.db when music_last_session.json is absent
    (data_dir / MUSIC_SESSION_FILENAME).unlink()
    m_conn = sqlite3.connect(str(data_dir / MUSIC_DB_FILENAME))
    m_conn.execute("CREATE TABLE user_playlists (id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at REAL, updated_at REAL)")
    m_conn.execute(
        "CREATE TABLE user_playlist_tracks (playlist_id TEXT, position INTEGER, track_id TEXT, payload_json TEXT, added_at REAL)"
    )
    m_conn.execute("INSERT INTO user_playlists VALUES ('pl1', '深夜无损', 2500.0, 2650.0)")
    m_conn.execute(
        "INSERT INTO user_playlist_tracks VALUES (?, ?, ?, ?, ?)",
        ("pl1", 2, "tr-99", json.dumps({"title": "哥德堡变奏曲", "artist": "古尔德"}), 2650.0),
    )
    m_conn.commit()
    m_conn.close()

    mu_db = hub.list_music_recent(limit=2)
    assert len(mu_db) == 1
    assert mu_db[0].title == "哥德堡变奏曲"
    assert "歌单 3/3" in mu_db[0].progress_label or "歌单 3/" in mu_db[0].progress_label

    # Read-only queries must not leave new stray files behind
    after_files = sorted(p.name for p in data_dir.iterdir() if p.name != MUSIC_DB_FILENAME and p.name != MUSIC_SESSION_FILENAME)
    expected_files = sorted(n for n in before_files if n != MUSIC_SESSION_FILENAME)
    assert after_files == expected_files


def test_global_resume_hub_corrupt_databases_quiet_fallback(tmp_path: Path) -> None:
    corrupt_dir = tmp_path / "corrupt_case"
    corrupt_dir.mkdir(parents=True, exist_ok=True)

    # Corrupt header, truncated file, fake SQLite header with corrupt pages, and malformed JSON
    (corrupt_dir / CINEMA_DB_FILENAME).write_bytes(b"NOT_SQLITE_AT_ALL_CORRUPT_DATA" * 8)
    (corrupt_dir / EBOOK_DB_FILENAME).write_bytes(b"SQLite format 3\x00" + b"\xff\x00\xfe\x13" * 96)
    (corrupt_dir / MUSIC_DB_FILENAME).write_bytes(b"tiny")
    (corrupt_dir / MUSIC_SESSION_FILENAME).write_text("{broken json!!!", encoding="utf-8")
    (corrupt_dir / LIVE_PREFS_FILENAME).write_text("[\"not-a-dict\"]", encoding="utf-8")

    hub = GlobalResumeHub(corrupt_dir, local_data_dir=corrupt_dir)
    assert hub.list_cinema_recent() == []
    assert hub.list_ebook_recent() == []
    assert hub.list_music_recent() == []
    assert hub.list_live_recent() == []
    assert hub.list_recent(limit=5) == []

    # Partial corruption: if music_last_session.json is repaired while DBs remain corrupt, healthy source still works
    (corrupt_dir / MUSIC_SESSION_FILENAME).write_text(
        json.dumps(
            {
                "active_index": 0,
                "updated_at": 5000.0,
                "queue": [{"title": "晴天", "artist": "周杰伦", "source": "qq", "song_id": "777"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    recovered = hub.list_recent(limit=3)
    assert len(recovered) == 1
    assert recovered[0].workspace == "music"
    assert recovered[0].title == "晴天"


def test_privacy_iron_law_zero_private_portal_leakage(qapp: QApplication, tmp_path: Path) -> None:
    priv_dir = tmp_path / "privacy_case"
    _seed_public_workspace_progress(priv_dir)

    # 1) Dedicated comic_state.db / javdb.db / vhub.db with ultra-high timestamps MUST NEVER be opened or returned
    for forbidden_db in ("comic_state.db", "javdb.db", "vhub.db"):
        conn = sqlite3.connect(str(priv_dir / forbidden_db))
        conn.execute("CREATE TABLE watch_history (item_key TEXT, title TEXT, updated_at REAL)")
        conn.execute("INSERT INTO watch_history VALUES ('secret:1', '绝密专享记录', 999999999.0)")
        conn.execute("CREATE TABLE reading_history (comic_id TEXT, title TEXT, updated_at REAL)")
        conn.execute("INSERT INTO reading_history VALUES ('comic:1', '专享漫画记录', 999999999.0)")
        conn.commit()
        conn.close()

    # 2) Even if poison private-portal rows were injected into cinema_state.db or ebook_library.db, they MUST be dropped
    c_conn = sqlite3.connect(str(priv_dir / CINEMA_DB_FILENAME))
    c_conn.execute(
        """
        INSERT INTO watch_history (
            item_key, title, source_id, detail_url, episode_url, position_ms, duration_ms, updated_at
        ) VALUES
            ('javdb:abc-123', 'Private Portal Clip A', 'javdb', 'https://javdb.example/v/1', '', 50000, 100000, 99999999.0),
            ('vhub:xyz-999', 'Private Portal Clip B', 'vhub', 'https://missav.example/v/2', '', 50000, 100000, 99999998.0),
            ('comic:ch-01', 'Private Comic Entry', 'comic_state', '', '', 1000, 5000, 99999997.0)
        """
    )
    c_conn.commit()
    c_conn.close()

    hub = GlobalResumeHub(priv_dir, local_data_dir=priv_dir)
    entries = hub.list_recent(limit=10, per_workspace_limit=10)
    assert entries, "Expected legitimate public workspace entries"
    forbidden_tokens = ("comic", "javdb", "vhub", "missav", "专享", "Private Portal")
    for e in entries:
        assert e.workspace in {"cinema", "ebook", "music", "live"}
        blob = json.dumps(e.to_dict(), ensure_ascii=False).lower()
        for tok in forbidden_tokens:
            assert tok.lower() not in blob, f"Private portal token {tok!r} leaked into ResumeEntry: {blob}"

    # 3) UI boundary: OmniBar & MiniFloatingPill MUST also reject manually crafted private-portal ResumeEntry
    poison_entry = ResumeEntry(
        workspace="comic",
        item_id="comic:secret",
        title="Secret Comic",
        subtitle="Chapter 1",
        progress_label="50%",
        position_value=50.0,
        updated_at=9999999.0,
        payload={"source_id": "comic_state"},
    )
    assert is_private_portal_entry(poison_entry) is True

    host_win = QWidget()
    host_win.resize(940, 620)
    bar = OmniBar(_make_stub_host(tmp_path), host_win)
    pop = bar.attach_popover(host_win)
    pill = MiniFloatingPill(None)
    emitted: list[object] = []
    bar.resume_requested.connect(emitted.append)
    try:
        assert pop.set_resume_entries([poison_entry]) == []
        bar._emit_resume_entry(poison_entry)
        assert emitted == []
        assert pill.set_resume_hint(poison_entry) is False
        assert "Secret" not in pill.sub_lbl.text()
    finally:
        bar.shutdown()
        pill.close()
        pill.deleteLater()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp)


def test_omnibar_empty_click_and_refresh_resume_suggestions_emit_signal(qapp: QApplication, tmp_path: Path) -> None:
    _seed_public_workspace_progress(tmp_path)
    hub = GlobalResumeHub(tmp_path, local_data_dir=tmp_path)

    host_win = QWidget()
    host_win.setObjectName("ogStudioRoot")
    host_win.resize(960, 640)
    bar = OmniBar(_make_stub_host(tmp_path), host_win)
    bar.set_resume_hub(hub)
    bar.setGeometry(0, 0, 960, bar.height())
    bar.set_workspace_mode("grab")
    pop = bar.attach_popover(host_win)
    pop.auto_probe = False

    emitted: list[ResumeEntry] = []
    bar.resume_requested.connect(emitted.append)

    try:
        host_win.show()
        _flush(qapp)

        # 1) Explicit refresh_resume_suggestions() populates top 3 chips & reveals resume_btn
        loaded = bar.refresh_resume_suggestions()
        assert [e.workspace for e in loaded] == ["ebook", "cinema", "music"]
        assert bar.resume_btn.isVisible()
        assert len(bar.resume_chip_buttons()) == 3

        # 2) Clicking empty OmniBar input opens dropdown showing the 3 cross-workspace resume chips
        assert bar.input.text() == ""
        press = QMouseEvent(
            QEvent.MouseButtonPress,
            QPointF(16.0, 12.0),
            QPointF(bar.input.mapToGlobal(QPoint(16, 12))),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        QApplication.sendEvent(bar.input, press)
        _flush(qapp)
        assert pop.isVisible()
        chips = bar.resume_chip_buttons()
        assert len(chips) == 3
        assert all(c.isVisible() for c in chips)

        # Clicking chip #1 (cinema) emits ResumeEntry("cinema") & dismisses popover
        chips[1].click()
        _flush(qapp)
        assert len(emitted) == 1
        assert emitted[0].workspace == "cinema"
        assert emitted[0].title == "星际穿越"
        assert not pop.isVisible()

        # 3) In cinema workspace (where input is hidden), clicking bar.resume_btn performs 1-click direct resume,
        # while bar.resume_menu_btn opens the multi-workspace dropdown & emits on chip click (v1.4.0 D16)
        bar.set_workspace_mode("cinema")
        _flush(qapp)
        assert not bar.input.isVisible()
        assert bar.resume_btn.isVisible()
        assert bar.resume_menu_btn.isVisible()
        bar.resume_btn.click()
        _flush(qapp)
        assert not pop.isVisible()
        assert len(emitted) == 2
        assert emitted[1].workspace == "ebook"
        assert emitted[1].item_id == "book:three-body"
        bar.resume_menu_btn.click()
        _flush(qapp)
        assert pop.isVisible()
        bar.resume_chip_buttons()[0].click()
        _flush(qapp)
        assert len(emitted) == 3
        assert emitted[2].workspace == "ebook"
        assert emitted[2].item_id == "book:three-body"
    finally:
        pop.dismiss()
        bar.shutdown()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 6)


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
@pytest.mark.parametrize("dpi_scale", [1.5, 2.0])
def test_four_themes_hidpi_150_200_zero_clipping_and_wcag_contrast(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    theme_name: str,
    dpi_scale: float,
) -> None:
    _seed_public_workspace_progress(tmp_path)
    hub = GlobalResumeHub(tmp_path, local_data_dir=tmp_path)

    studio_theme.apply(theme_name, app=qapp, accent="cobalt", density="comfortable", scale=100)
    scaled_font = QFont(qapp.font())
    scaled_font.setPointSizeF(round(9.5 * dpi_scale, 2))
    qapp.setFont(scaled_font)
    _flush(qapp)

    avail = QRect(32, 24, 1280, 800)
    fake_screen = SimpleNamespace(availableGeometry=lambda: QRect(avail))
    monkeypatch.setattr("cozone.gui.studio.mini_pill.QGuiApplication.screenAt", lambda _pt: fake_screen)
    monkeypatch.setattr("cozone.gui.studio.mini_pill.QGuiApplication.primaryScreen", lambda: fake_screen)

    host_win = QWidget()
    host_win.setObjectName("ogStudioRoot")
    host_win.resize(940, 620)
    host_obj = _make_stub_host(tmp_path)
    host_obj.sched.total_speed = lambda: 8_400_000.0
    host_obj.sched.tasks = {"t1": SimpleNamespace(status="running")}

    bar = OmniBar(host_obj, host_win)
    bar.set_resume_hub(hub)
    bar.set_compact(True)
    bar.set_workspace_mode("grab")
    bar.apply_theme()
    bar.setGeometry(0, 0, 940, bar.height())
    pop = bar.attach_popover(host_win)
    pop.auto_probe = False

    pill = MiniFloatingPill(None)

    try:
        host_win.show()
        shared_search_history_store().clear("omnibar")
        shared_search_history_store().record("omnibar", "星际穿越蓝光")
        bar.refresh_status()
        entries = bar.refresh_resume_suggestions(limit=3, popup=True)
        assert len(entries) == 3

        pill.move(-250, 9999)
        pill.update_metrics(speed_bps=8_400_000.0, running=2, queued=4, avg_pct=68.0, paused=False)
        pill.show()
        _flush(qapp)

        # Screen boundary clamping check at HiDPI
        assert avail.contains(pill.frameGeometry()), (
            f"[{theme_name}@{dpi_scale}] MiniPill escaped screen bounds: {pill.frameGeometry()} vs {avail}"
        )

        # MiniPill anti-clipping verification across active, paused, and resume-hint badge states
        for state_fn in (
            lambda: pill.update_metrics(speed_bps=8_400_000.0, running=2, queued=4, avg_pct=68.0, paused=False),
            lambda: pill.update_metrics(speed_bps=0.0, running=1, queued=3, avg_pct=40.0, paused=True),
            lambda: (
                pill.update_metrics(speed_bps=0.0, running=0, queued=0, avg_pct=0.0, paused=False),
                pill.set_resume_hint(entries[0]),
            ),
        ):
            state_fn()
            _flush(qapp)
            fit = pill.verify_layout_fit()
            assert all(fit.values()), f"[{theme_name}@{dpi_scale}] MiniPill layout clip detected: {fit}"
            assert avail.contains(pill.frameGeometry())

            for w in pill.findChildren(QWidget):
                if not w.isVisible() or not isinstance(w, (QLabel, QPushButton)):
                    continue
                txt = w.text().strip()
                if not txt:
                    continue
                fg = _effective_fg_color(w)
                bg = _effective_bg_color(w, "card")
                ratio = _wcag_contrast(fg, bg)
                assert ratio >= 4.5, (
                    f"[{theme_name}@{dpi_scale}] MiniPill {w.objectName() or type(w).__name__}({txt!r}) "
                    f"contrast {ratio:.2f} < 4.5 (fg={fg.name()}, bg={bg.name()})"
                )

        # OmniBar 940px controls zero-overlap & zero-clipping check
        bar.setGeometry(0, 0, 940, bar.height())
        _flush(qapp)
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
                f"[{theme_name}@{dpi_scale}] {ctrl.objectName()} overflows 940px OmniBar: {ctrl.geometry()} vs {bar.rect()}"
            )
        for idx, a in enumerate(vis_ctrls):
            for b in vis_ctrls[idx + 1 :]:
                assert not a.geometry().intersects(b.geometry()), (
                    f"[{theme_name}@{dpi_scale}] OmniBar overlap: {a.objectName()} {a.geometry()} vs {b.objectName()} {b.geometry()}"
                )

        # Popover bounds & resume chips zero-clipping + WCAG >= 4.5:1
        assert pop.isVisible()
        assert host_win.rect().contains(pop.geometry()), (
            f"[{theme_name}@{dpi_scale}] Popover overflows 940x620: {pop.geometry()}"
        )
        for chip_btn in bar.resume_chip_buttons():
            fm = QFontMetrics(chip_btn.font())
            req_h = max(fm.height(), fm.boundingRect(chip_btn.text()).height())
            assert chip_btn.contentsRect().height() >= req_h
            assert chip_btn.width() >= fm.horizontalAdvance(chip_btn.text())

        for root_name, root_w, def_tok in (("OmniBar", bar, "surface"), ("IntentPopover", pop, "card")):
            for w in root_w.findChildren(QWidget):
                if not w.isVisible() or not w.isEnabled() or not isinstance(w, (QLabel, QPushButton, QLineEdit)):
                    continue
                txt = w.text().strip() if hasattr(w, "text") else ""
                if isinstance(w, QLineEdit):
                    txt = txt or w.placeholderText().strip()
                if not txt:
                    continue
                fg = _effective_fg_color(w)
                bg = _effective_bg_color(w, def_tok)
                ratio = _wcag_contrast(fg, bg)
                assert ratio >= 4.5, (
                    f"[{theme_name}@{dpi_scale}] {root_name}.{w.objectName() or type(w).__name__}({txt!r}) "
                    f"contrast {ratio:.2f} < 4.5 (fg={fg.name()}, bg={bg.name()})"
                )
    finally:
        pop.dismiss()
        bar.shutdown()
        pill.close()
        pill.deleteLater()
        host_win.close()
        host_win.deleteLater()
        _flush(qapp, 6)


def render_s06_verification_screenshots(qapp: QApplication, data_dir: Path, out_dir: Path) -> tuple[Path, Path]:
    """Render offscreen verification composites for Obsidian & Warm Paper themes."""
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    cjk_family = ""
    for font_file in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simsun.ttc"):
        cand = win_fonts / font_file
        if cand.is_file():
            fid = QFontDatabase.addApplicationFont(str(cand))
            if fid >= 0 and not cjk_family:
                fams = QFontDatabase.applicationFontFamilies(fid)
                if fams:
                    cjk_family = fams[0]

    _seed_public_workspace_progress(data_dir)
    hub = GlobalResumeHub(data_dir, local_data_dir=data_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []

    prev_font = QFont(qapp.font())
    try:
        for theme_key, filename in (
            ("obsidian", "S06_omnibar_obsidian.png"),
            ("paper", "S06_omnibar_paper.png"),
        ):
            studio_theme.apply(theme_key, app=qapp, accent="cobalt", density="comfortable", scale=100)
            hi_font = QFont(cjk_family) if cjk_family else QFont(prev_font)
            hi_font.setPointSizeF(round(9.5 * 1.15, 2))
            qapp.setFont(hi_font)
            _flush(qapp)

            host_win = QWidget()
            host_win.setObjectName("ogStudioRoot")
            host_win.resize(1040, 440)
            host_win.setStyleSheet(f"QWidget#ogStudioRoot {{ background: {studio_theme.token('bg')}; }}")
            host_obj = _make_stub_host(data_dir)
            host_obj.sched.total_speed = lambda: 11_600_000.0
            host_obj.sched.tasks = {"t1": SimpleNamespace(status="running")}

            bar = OmniBar(host_obj, host_win)
            bar.set_resume_hub(hub)
            bar.set_workspace_mode("grab")
            bar.apply_theme()
            bar.setGeometry(0, 0, 1040, bar.height())
            pop = bar.attach_popover(host_win)
            pop.auto_probe = False

            pill = MiniFloatingPill(None)
            try:
                host_win.show()
                shared_search_history_store().clear("omnibar")
                shared_search_history_store().record("omnibar", "三体原声集")
                shared_search_history_store().record("omnibar", "星际穿越 4K")
                bar.refresh_status()
                bar.refresh_resume_suggestions(limit=3, popup=True)

                pill.update_metrics(speed_bps=11_600_000.0, running=2, queued=3, avg_pct=64.0, paused=False)
                pill.show()
                _flush(qapp, 6)

                win_pix = host_win.grab()
                pill_pix = pill.grab()
                canvas = QImage(1040, 440, QImage.Format_ARGB32_Premultiplied)
                canvas.fill(QColor(studio_theme.token("bg")))
                painter = QPainter(canvas)
                painter.drawPixmap(0, 0, win_pix)
                px = max(24, 1040 - pill_pix.width() - 24)
                py = max(bar.height() + 16, 440 - pill_pix.height() - 20)
                painter.drawPixmap(px, py, pill_pix)
                painter.end()

                dest = out_dir / filename
                assert canvas.save(str(dest)), f"Failed to save screenshot {dest}"
                saved.append(dest)
            finally:
                pop.dismiss()
                bar.shutdown()
                pill.close()
                pill.deleteLater()
                host_win.close()
                host_win.deleteLater()
                _flush(qapp, 6)
    finally:
        qapp.setFont(prev_font)

    return (saved[0], saved[1])


def test_s06_offscreen_screenshot_renderer(qapp: QApplication, tmp_path: Path) -> None:
    p_obs, p_pap = render_s06_verification_screenshots(qapp, tmp_path / "seed", tmp_path / "screens")
    assert p_obs.is_file() and p_obs.stat().st_size > 4096
    assert p_pap.is_file() and p_pap.stat().st_size > 4096
