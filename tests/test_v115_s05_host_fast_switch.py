"""v1.1.5 S05 regression & fast-switch test suite: StudioHost timer backoff, O(1) notice cache & GlobalResumeHub."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import global_resume_hub as GRH
from cozone.core import settings as S
from cozone.core.global_resume_hub import (
    CINEMA_DB_FILENAME,
    EBOOK_DB_FILENAME,
    LIVE_PREFS_FILENAME,
    MUSIC_SESSION_FILENAME,
    GlobalResumeHub,
    ResumeEntry,
    is_accidental_video_click,
    is_private_portal_entry,
)
from cozone.core.scheduler import DONE, QUEUED, RUNNING
from cozone.core.settings import Settings, tasks_file
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.omnibar import OmniBar


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, ticks: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()


def _make_settings(tmp_path: Path, *, check_updates: bool = False) -> Settings:
    dl = tmp_path / "downloads"
    dl.mkdir(parents=True, exist_ok=True)
    return Settings(
        out_dir=str(dl),
        check_updates=check_updates,
        restore_tasks=True,
        auto_update_kernel=False,
    )


def _seed_workspace_dbs(
    base_dir: Path,
    *,
    cinema_rows: list[tuple[str, str, int, int, float]] | None = None,
    include_ebook: bool = True,
    include_music: bool = True,
    include_live: bool = True,
) -> None:
    base_dir.mkdir(parents=True, exist_ok=True)

    if cinema_rows is not None:
        c_conn = sqlite3.connect(str(base_dir / CINEMA_DB_FILENAME))
        c_conn.execute(
            """
            CREATE TABLE watch_history (
                item_key TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                source_id TEXT DEFAULT 'pub_vod',
                vod_id TEXT DEFAULT '100',
                route_name TEXT DEFAULT '高清专线',
                episode_index INTEGER DEFAULT 0,
                episode_name TEXT DEFAULT '第 01 集',
                episode_url TEXT DEFAULT 'https://media.example.com/ep1.m3u8',
                position_ms INTEGER DEFAULT 0,
                duration_ms INTEGER DEFAULT 0,
                updated_at REAL NOT NULL
            )
            """
        )
        for item_key, title, pos_ms, dur_ms, updated_at in cinema_rows:
            c_conn.execute(
                """
                INSERT INTO watch_history (
                    item_key, title, position_ms, duration_ms, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (item_key, title, pos_ms, dur_ms, updated_at),
            )
        c_conn.commit()
        c_conn.close()

    if include_ebook:
        e_conn = sqlite3.connect(str(base_dir / EBOOK_DB_FILENAME))
        e_conn.execute(
            """
            CREATE TABLE books (
                book_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                authors_json TEXT NOT NULL DEFAULT '[]',
                provider_id TEXT NOT NULL DEFAULT 'local',
                source_url TEXT NOT NULL DEFAULT '',
                format TEXT NOT NULL DEFAULT 'epub',
                total_chapters INTEGER NOT NULL DEFAULT 10,
                added_at REAL NOT NULL,
                last_opened_at REAL NOT NULL DEFAULT 0.0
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
            "INSERT INTO books VALUES (?, ?, ?, 'local', '', 'epub', 20, 1000.0, 4200.0)",
            ("book:dune", "沙丘", json.dumps(["弗兰克·赫伯特"])),
        )
        e_conn.execute(
            "INSERT INTO reading_progress VALUES (?, 3, 1, 12, 640, 0.35, 48.0, 4200.0)",
            ("book:dune",),
        )
        e_conn.commit()
        e_conn.close()

    if include_music:
        (base_dir / MUSIC_SESSION_FILENAME).write_text(
            json.dumps(
                {
                    "schema": 1,
                    "active_index": 0,
                    "position_s": 62.0,
                    "updated_at": 3100.0,
                    "queue": [
                        {"title": "稻香", "artist": "周杰伦", "album": "魔杰座", "source": "qq", "song_id": "m-1"}
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    if include_live:
        (base_dir / LIVE_PREFS_FILENAME).write_text(
            json.dumps(
                {
                    "last_channel_key": "nhk-world-japan",
                    "last_channel_name": "NHK World",
                    "last_channel_country": "日本",
                    "last_channel_category": "新闻",
                    "updated_at": 2100.0,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )


# ====================================================================== 1. StudioHost 7-timer audit & backoff


def test_studio_host_idle_timer_backoff_coalescing_and_active_escalation(
    qapp: QApplication, fresh_appdata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = StudioHost(_make_settings(tmp_path, check_updates=False))
    host.sched.set_paused(True)
    try:
        # Audit all 7 QTimers when scheduler has 0 running/queued tasks and clean persistence state.
        timers = host._all_timers()
        assert len(timers) == 7

        assert not host._status_timer.isActive()
        assert host._status_timer.interval() >= 15_000
        assert not host._save_timer.isActive()
        assert host._save_timer.interval() >= 15_000
        # _auto_timer is coalesced into _health_timer rather than ticking redundantly.
        assert not host._auto_timer.isActive()
        assert host._health_timer.isActive()
        assert host._health_timer.interval() >= 180_000
        assert not host._update_timer.isActive()
        assert not host._tasks_updated_timer.isActive()
        assert not host._settings_save_timer.isActive()

        # Verify wakeups/hour drop sharply (>95% reduction vs legacy 4920 wakeups/hr).
        wakeups_per_hour = sum(3_600_000.0 / max(1, t.interval()) for t in timers if t.isActive())
        assert wakeups_per_hour <= 30.0

        # Admitting a task immediately escalates status/save/maintenance timers to active cadence.
        added, dup, errs = host.admit_text("https://x.com/nasa/status/1900000001")
        assert (added, dup, errs) == (1, 0, [])
        assert host._status_timer.isActive()
        assert host._status_timer.interval() == 1_000
        assert host._save_timer.isActive()
        assert host._save_timer.interval() == 3_000
        assert not host._auto_timer.isActive()
        assert host._health_timer.isActive()
        assert host._health_timer.interval() == 60_000

        # Finishing + flushing + settling returns all periodic polling back to idle backoff.
        tid = next(iter(host.sched.tasks.keys()))
        st = host.sched.tasks[tid]
        st.status = DONE
        st.ended = time.time()
        host._on_task_changed(st)
        host.save_tasks(force=True)
        host._on_status_tick()

        assert host._idle_status_settled is True
        assert not host._status_timer.isActive()
        assert host._status_timer.interval() >= 15_000
        assert not host._save_timer.isActive()
        assert host._save_timer.interval() >= 15_000
        assert not host._auto_timer.isActive()
        assert host._health_timer.interval() >= 180_000

        # Coalesced maintenance tick invokes both _auto_sub_tick (when scheduled subs exist) and _health_tick.
        calls: list[str] = []
        monkeypatch.setattr(host, "_has_scheduled_subscriptions", lambda: True)
        monkeypatch.setattr(host, "_auto_sub_tick", lambda: calls.append("auto"))
        monkeypatch.setattr(host, "_health_tick", lambda: calls.append("health"))
        host._on_maintenance_tick()
        assert calls == ["auto", "health"]
        assert host._health_timer.interval() == 60_000
    finally:
        host.shutdown()
        _flush(qapp)


def test_studio_host_shutdown_stops_all_seven_timers_including_exit_saved_path(
    qapp: QApplication, fresh_appdata, tmp_path: Path
) -> None:
    # 1) Normal shutdown stops every active timer among all 7 QTimers cleanly.
    host = StudioHost(_make_settings(tmp_path, check_updates=True))
    host.sched.set_paused(True)
    host.admit_text("https://x.com/nasa/status/1900000002")
    host._schedule_tasks_updated()
    host.save_settings_debounced(500)
    assert any(t.isActive() for t in host._all_timers())

    host.shutdown()
    assert len(host._all_timers()) == 7
    assert all(not t.isActive() for t in host._all_timers())
    # Calling shutdown() twice is cleanly idempotent.
    host.shutdown()
    assert all(not t.isActive() for t in host._all_timers())

    # 2) Even if _exit_saved was pre-set (e.g. crash-simulation test teardown), shutdown still stops all timers.
    host2 = StudioHost(_make_settings(tmp_path, check_updates=True))
    host2.sched.set_paused(True)
    host2.admit_text("https://x.com/nasa/status/1900000003")
    assert host2._status_timer.isActive()
    host2._exit_saved = True
    host2.shutdown()
    assert all(not t.isActive() for t in host2._all_timers())
    # Finish releasing scheduler/library cleanly after test.
    host2._exit_saved = False
    host2.shutdown()
    _flush(qapp)


# ====================================================================== 2. O(1) unread_notice_count cache


def test_unread_notice_count_cache_o1_and_invalidation_during_omnibar_refresh(
    qapp: QApplication, fresh_appdata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = StudioHost(_make_settings(tmp_path, check_updates=False))
    host.sched.set_paused(True)
    win = QWidget()
    bar = OmniBar(host, win)
    try:
        # Initial empty state is cached as 0.
        assert host.unread_notice_count() == 0
        assert host._unread_notice_count_cache == 0

        # Add notices -> cache invalidated -> recomputed once -> cached O(1).
        host.notify("First alert", title="测试", level="warn", key="k1")
        assert host._unread_notice_count_cache is None
        assert host.unread_notice_count() == 1
        assert host._unread_notice_count_cache == 1

        host.notify("Second alert", title="测试", level="info", key="k2")
        assert host._unread_notice_count_cache is None
        assert host.unread_notice_count() == 2
        assert host._unread_notice_count_cache == 2

        # Repeated OmniBar.refresh_status() calls (simulating rapid tab switches) do 0 list scans and 0 SQLite hits.
        iter_count = 0

        class _CountingList(list):
            def __iter__(self):
                nonlocal iter_count
                iter_count += 1
                return super().__iter__()

        host._notifications = _CountingList(host._notifications)

        sqlite_hits = 0
        orig_connect = sqlite3.connect

        def _spy_connect(*a, **kw):
            nonlocal sqlite_hits
            sqlite_hits += 1
            return orig_connect(*a, **kw)

        monkeypatch.setattr(sqlite3, "connect", _spy_connect)

        for _ in range(40):
            bar.refresh_status()

        assert iter_count == 0, "Cached unread_notice_count() must be O(1) without scanning _notifications"
        assert sqlite_hits == 0, "OmniBar.refresh_status() must never hit SQLite"
        assert bar.notify_btn.text().strip() == "2"

        # Single mark_notice_read invalidates cache and updates count accurately.
        first_id = host.notifications[0].id
        assert host.mark_notice_read(first_id) is True
        assert host._unread_notice_count_cache is None
        assert host.unread_notice_count() == 1

        # Re-notifying an existing read key marks it unread again and invalidates cache.
        host.notify("Updated alert", title="测试", level="warn", key="k2")
        assert host._unread_notice_count_cache is None
        assert host.unread_notice_count() == 2

        # Dismiss by key invalidates cache.
        host._dismiss_notice_by_key("k1")
        assert host._unread_notice_count_cache is None
        assert host.unread_notice_count() == 1

        # mark_all_notices_read invalidates cache -> 0.
        host.mark_all_notices_read()
        assert host._unread_notice_count_cache is None
        assert host.unread_notice_count() == 0

        # Add again then clear_notices invalidates cache -> 0.
        host.notify("Third alert", title="测试", level="info", key="k3")
        assert host.unread_notice_count() == 1
        assert host.clear_notices() >= 1
        assert host._unread_notice_count_cache is None
        assert host.unread_notice_count() == 0
    finally:
        bar.shutdown()
        win.close()
        win.deleteLater()
        host.shutdown()
        _flush(qapp)


# ====================================================================== 3. GlobalResumeHub snapshot cache


def test_global_resume_hub_snapshot_cache_zero_disk_reads_and_invalidation(
    qapp: QApplication, fresh_appdata, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "profile"
    _seed_workspace_dbs(
        data_dir,
        cinema_rows=[("cinema:arrival", "降临", 600_000, 3_600_000, 3800.0)],
    )
    before_files = sorted(p.name for p in data_dir.iterdir())

    now_box = [100.0]
    hub = GlobalResumeHub(
        data_dir,
        local_data_dir=data_dir,
        cache_ttl_s=5.0,
        clock=lambda: now_box[0],
    )

    disk_reads = {"sqlite": 0, "json": 0, "header": 0}
    orig_sql = GRH._open_readonly_sqlite_uri
    orig_json = GRH._read_bounded_json_dict
    orig_hdr = GRH._has_valid_sqlite_header

    def _spy_sql(*a, **kw):
        disk_reads["sqlite"] += 1
        return orig_sql(*a, **kw)

    def _spy_json(*a, **kw):
        disk_reads["json"] += 1
        return orig_json(*a, **kw)

    def _spy_hdr(*a, **kw):
        disk_reads["header"] += 1
        return orig_hdr(*a, **kw)

    monkeypatch.setattr(GRH, "_open_readonly_sqlite_uri", _spy_sql)
    monkeypatch.setattr(GRH, "_read_bounded_json_dict", _spy_json)
    monkeypatch.setattr(GRH, "_has_valid_sqlite_header", _spy_hdr)

    # 1) Cold call warms snapshot cache.
    top3 = hub.list_recent(limit=3)
    assert [e.workspace for e in top3] == ["ebook", "cinema", "music"]
    cold_total = sum(disk_reads.values())
    assert cold_total > 0

    # 2) Hot-path repeated calls (OmniBar/tab refresh, varying limit, latest()) do ZERO synchronous disk reads!
    disk_reads["sqlite"] = disk_reads["json"] = disk_reads["header"] = 0
    for _ in range(25):
        assert [e.workspace for e in hub.list_recent(limit=3)] == ["ebook", "cinema", "music"]
        assert [e.workspace for e in hub.list_recent(limit=5)] == ["ebook", "cinema", "music", "live"]
        assert hub.latest() is not None and hub.latest().workspace == "ebook"
    assert sum(disk_reads.values()) == 0, f"Expected 0 hot-path disk reads, got {disk_reads}"

    # 2b) OmniBar workspace/tab switching calling refresh_resume_suggestions() hits snapshot cache with 0 disk reads.
    stub_host = StudioHost(_make_settings(tmp_path / "omni_host", check_updates=False))
    stub_host.sched.set_paused(True)
    win = QWidget()
    bar = OmniBar(stub_host, win)
    bar.set_resume_hub(hub)
    try:
        disk_reads["sqlite"] = disk_reads["json"] = disk_reads["header"] = 0
        for ws in ("cinema", "live", "music", "ebook", "grab") * 4:
            bar.set_workspace_mode(ws)
            bar.refresh_status()
            entries = bar.refresh_resume_suggestions(limit=3, popup=False)
            assert [e.workspace for e in entries] == ["ebook", "cinema", "music"]
        assert sum(disk_reads.values()) == 0, f"OmniBar tab-switch hot path touched disk: {disk_reads}"
    finally:
        bar.shutdown()
        win.close()
        win.deleteLater()
        stub_host.shutdown()
        _flush(qapp)

    # 3) record() invalidates cache immediately and surfaces the new entry (then caches again with 0 hot-path reads).
    new_music = ResumeEntry(
        workspace="music",
        item_id="m-live-99",
        title="夜的第七章",
        subtitle="周杰伦",
        progress_label="队列 1/1 · 01:20",
        position_value=80.0,
        updated_at=9000.0,
        payload={"position_s": 80.0},
    )
    assert hub.record(new_music) is True
    after_rec = hub.list_recent(limit=3)
    assert after_rec[0].item_id == "m-live-99"
    assert sum(disk_reads.values()) > 0

    disk_reads["sqlite"] = disk_reads["json"] = disk_reads["header"] = 0
    assert hub.list_recent(limit=3)[0].item_id == "m-live-99"
    assert sum(disk_reads.values()) == 0

    # 4) remove() invalidates cache and hides the entry without mutating disk.
    assert hub.remove("music", "m-live-99") is True
    after_rem = hub.list_recent(limit=3)
    assert all(e.item_id != "m-live-99" for e in after_rem)

    # 5) clear() resets overlays and invalidates cache.
    hub.clear()
    disk_reads["sqlite"] = disk_reads["json"] = disk_reads["header"] = 0
    assert [e.workspace for e in hub.list_recent(limit=3)] == ["ebook", "cinema", "music"]
    assert sum(disk_reads.values()) > 0

    # 6) Short TTL expiry triggers automatic reload without explicit invalidate.
    disk_reads["sqlite"] = disk_reads["json"] = disk_reads["header"] = 0
    now_box[0] += 4.9
    hub.list_recent(limit=3)
    assert sum(disk_reads.values()) == 0

    now_box[0] += 0.2  # total +5.1s > 5.0s TTL
    hub.list_recent(limit=3)
    assert sum(disk_reads.values()) > 0

    # Zero side effects on disk: no files created or modified.
    assert sorted(p.name for p in data_dir.iterdir()) == before_files


# ====================================================================== 4. Accidental sub-2% video click filtering


def test_accidental_video_click_filtering_preserves_meaningful_explicit_nonvideo_and_privacy(
    tmp_path: Path,
) -> None:
    # A. Direct boundary classification checks for is_accidental_video_click
    def _cinema(item_id: str, pos_ms: int, dur_ms: int, *, explicit: bool = False, updated_at: float = 5000.0) -> ResumeEntry:
        payload = {"position_ms": pos_ms, "duration_ms": dur_ms}
        if explicit:
            payload["explicit"] = True
        return ResumeEntry(
            workspace="cinema",
            item_id=item_id,
            title=f"片名-{item_id}",
            subtitle="第 1 集",
            progress_label="00:05",
            position_value=pos_ms / 1000.0,
            updated_at=updated_at,
            payload=payload,
        )

    assert is_accidental_video_click(_cinema("a0", 0, 2_700_000)) is True
    assert is_accidental_video_click(_cinema("a1", 5_000, 2_700_000)) is True
    assert is_accidental_video_click(_cinema("a2", 14_999, 1_000_000)) is True  # 1.4999% < 2% and < 15s
    assert is_accidental_video_click(_cinema("m1", 15_000, 1_000_000)) is False  # == 15s threshold
    assert is_accidental_video_click(_cinema("m2", 10_000, 500_000)) is False  # == 2.0% threshold
    assert is_accidental_video_click(_cinema("m3", 5_000, 100_000)) is False  # 5.0% >= 2%
    assert is_accidental_video_click(_cinema("m4", 20_000, 0)) is False  # unknown duration, >= 15s
    assert is_accidental_video_click(_cinema("e1", 2_000, 2_700_000, explicit=True)) is False  # explicit preserved

    # Payload variants using position_s/duration_s or explicit progress_pct
    sec_acc = ResumeEntry("cinema", "s1", "秒级误点", "第 1 集", "00:04", 4.0, 5000.0, {"position_s": 4.0, "duration_s": 1800.0})
    pct_acc = ResumeEntry("cinema", "p1", "低占比误点", "第 1 集", "00:10", 10.0, 5000.0, {"position_ms": 10_000, "progress_pct": 1.5})
    pct_ok = ResumeEntry("cinema", "p2", "短片有效", "第 1 集", "00:10", 10.0, 5000.0, {"position_ms": 10_000, "progress_pct": 2.5})
    assert is_accidental_video_click(sec_acc) is True
    assert is_accidental_video_click(pct_acc) is True
    assert is_accidental_video_click(pct_ok) is False

    live_entry = ResumeEntry("live", "ch-1", "NHK", "新闻", "上次频道", 0.0, 1000.0, {})
    ebook_zero = ResumeEntry("ebook", "bk-1", "零进度书", "第一章", "0%", 0.0, 1000.0, {"progress_pct": 0.0})
    assert is_accidental_video_click(live_entry) is False
    assert is_accidental_video_click(ebook_zero) is False

    # B. Even when 4 accidental video clicks have the newest timestamps in cinema_state.db,
    #    the real watched movie + meaningful ebook/music surface ahead and accidental clicks are skipped.
    mixed_dir = tmp_path / "mixed"
    _seed_workspace_dbs(
        mixed_dir,
        cinema_rows=[
            ("cinema:acc1", "误点片1", 2_000, 2_700_000, 9900.0),
            ("cinema:acc2", "误点片2", 4_000, 2_700_000, 9800.0),
            ("cinema:acc3", "误点片3", 8_000, 3_600_000, 9700.0),
            ("cinema:acc4", "误点片4", 12_000, 3_600_000, 9600.0),
            ("cinema:real", "盗梦空间", 900_000, 5_400_000, 3900.0),
        ],
        include_ebook=True,
        include_music=True,
        include_live=False,
    )
    hub_mixed = GlobalResumeHub(mixed_dir, local_data_dir=mixed_dir)
    top3 = hub_mixed.list_recent(limit=3)
    assert [e.item_id for e in top3] == ["book:dune", "cinema:real", "m-1"]

    # Even with only 1 meaningful entry (ebook) + 1 newer accidental click, limit=3 skips the accidental click.
    one_meaningful_dir = tmp_path / "one_meaningful"
    _seed_workspace_dbs(
        one_meaningful_dir,
        cinema_rows=[("cinema:acc_only", "误点视频", 3_000, 2_700_000, 9999.0)],
        include_ebook=True,
        include_music=False,
        include_live=False,
    )
    hub_one = GlobalResumeHub(one_meaningful_dir, local_data_dir=one_meaningful_dir)
    res_one = hub_one.list_recent(limit=3)
    assert [e.item_id for e in res_one] == ["book:dune"]

    # C. Explicit video entry with <15s and <2% is NEVER hidden even alongside meaningful entries or alone.
    explicit_dir = tmp_path / "explicit_only"
    hub_exp = GlobalResumeHub(explicit_dir, local_data_dir=explicit_dir)
    assert hub_exp.record(_cinema("exp_vid", 2_000, 2_700_000, updated_at=8000.0), explicit=True) is True
    assert [e.item_id for e in hub_exp.list_recent(limit=3)] == ["exp_vid"]

    # D. Single non-video entry (e.g. live with position_value=0) is NEVER hidden.
    live_only_dir = tmp_path / "live_only"
    _seed_workspace_dbs(live_only_dir, cinema_rows=None, include_ebook=False, include_music=False, include_live=True)
    hub_live = GlobalResumeHub(live_only_dir, local_data_dir=live_only_dir)
    assert [e.workspace for e in hub_live.list_recent(limit=3)] == ["live"]

    # E. Sole accidental click (when zero meaningful entries exist anywhere) falls back gracefully rather than disappearing.
    acc_only_dir = tmp_path / "acc_only"
    _seed_workspace_dbs(
        acc_only_dir,
        cinema_rows=[("cinema:sole_click", "刚点开影片", 3_000, 2_700_000, 5000.0)],
        include_ebook=False,
        include_music=False,
        include_live=False,
    )
    hub_acc = GlobalResumeHub(acc_only_dir, local_data_dir=acc_only_dir)
    assert [e.item_id for e in hub_acc.list_recent(limit=3)] == ["cinema:sole_click"]

    # F. Privacy iron law: private portal entries are strictly blocked even if explicit=True or sole entry.
    poison_entries = [
        ResumeEntry("comic", "comic:1", "Private Comic", "Ch1", "50%", 50.0, 99999.0, {"explicit": True}),
        ResumeEntry(
            "cinema",
            "javdb:xyz",
            "Private Video",
            "Ep1",
            "10:00 / 30:00",
            600.0,
            99999.0,
            {"source_id": "javdb", "position_ms": 600_000, "duration_ms": 1_800_000, "explicit": True},
        ),
        ResumeEntry(
            "cinema",
            "item:missav",
            "Hidden",
            "Ep1",
            "10:00",
            600.0,
            99999.0,
            {"detail_url": "https://missav.example/v/1", "explicit": True},
        ),
    ]
    priv_dir = tmp_path / "priv_guard"
    hub_priv = GlobalResumeHub(priv_dir, local_data_dir=priv_dir)
    for poison in poison_entries:
        assert is_private_portal_entry(poison) is True
        assert hub_priv.record(poison, explicit=True) is False
    assert hub_priv.list_recent(limit=5) == []
    assert hub_priv.latest() is None
