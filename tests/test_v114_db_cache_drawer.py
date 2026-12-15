"""Offline UI & integration tests for PortalCacheDialog and DbPortal cache controls (v1.1.4)."""
from __future__ import annotations

import gc
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QLabel,
    QPushButton,
    QWidget,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_STUDIO_THEMES = ("obsidian", "midnight", "alabaster", "paper")


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, pred, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    qapp.processEvents()
    return bool(pred())


class _FakePortalCacheManager:
    """In-memory PortalCacheManager matching the v1.1.4 contract for deterministic UI tests."""

    def __init__(self, base_dir: Path) -> None:
        from cozone.core.db_cache_manager import PortalCacheSettings, PortalCacheTask

        self._base_dir = Path(base_dir)
        self._base_dir.mkdir(parents=True, exist_ok=True)
        self._settings = PortalCacheSettings(
            output_dir=str(self._base_dir),
            organize_by_section=True,
            max_concurrent_tasks=2,
            segment_workers=8,
            remux_to_mp4=True,
            save_cover_sidecar=True,
            comic_format="cbz",
        )
        self._tasks: dict[str, PortalCacheTask] = {}
        self._listeners: list[Any] = []
        self.calls: list[tuple[str, Any]] = []

    def add_task(self, task) -> None:
        self._tasks[task.task_id] = task
        self.emit_event("task_updated", task)

    def get_settings(self):
        return self._settings

    def update_settings(self, **patch):
        from dataclasses import replace

        self.calls.append(("update_settings", dict(patch)))
        self._settings = replace(self._settings, **patch)
        self.emit_event("settings_changed", self._settings)
        return self._settings

    def effective_output_dir(self, custom_dir: str = "") -> Path:
        raw = str(custom_dir or self._settings.output_dir or "").strip()
        return Path(raw) if raw else self._base_dir

    def list_tasks(self, *, section_key: str = "", status_filter: str = "all"):
        sec = str(section_key or "").strip().lower()
        st = str(status_filter or "all").strip().lower()
        out = []
        for t in self._tasks.values():
            if sec and str(t.section_key).lower() != sec:
                continue
            if st == "active":
                if t.status not in ("queued", "running", "paused"):
                    continue
            elif st != "all":
                if st == "failed":
                    if t.status not in ("failed", "canceled"):
                        continue
                elif t.status != st:
                    continue
            out.append(t)
        return sorted(out, key=lambda item: float(item.updated_at or item.created_at or 0.0), reverse=True)

    def get_task(self, task_id: str):
        return self._tasks.get(task_id)

    def active_count(self) -> int:
        return sum(1 for t in self._tasks.values() if t.status in ("queued", "running"))

    def pause_task(self, task_id: str) -> bool:
        self.calls.append(("pause_task", task_id))
        t = self._tasks.get(task_id)
        if t is None or t.status not in ("queued", "running"):
            return False
        t.status = "paused"
        self.emit_event("task_updated", t)
        return True

    def resume_task(self, task_id: str) -> bool:
        self.calls.append(("resume_task", task_id))
        t = self._tasks.get(task_id)
        if t is None or t.status != "paused":
            return False
        t.status = "running"
        self.emit_event("task_updated", t)
        return True

    def retry_task(self, task_id: str) -> bool:
        self.calls.append(("retry_task", task_id))
        t = self._tasks.get(task_id)
        if t is None or t.status not in ("failed", "canceled"):
            return False
        t.status = "queued"
        t.error = ""
        self.emit_event("task_updated", t)
        return True

    def remove_task(self, task_id: str, *, delete_files: bool = False) -> bool:
        self.calls.append(("remove_task", (task_id, bool(delete_files))))
        t = self._tasks.pop(task_id, None)
        if t is None:
            return False
        if delete_files and t.output_path:
            p = Path(t.output_path)
            if p.is_file():
                p.unlink(missing_ok=True)
        self.emit_event("task_removed", task_id)
        return True

    def pause_all(self) -> int:
        self.calls.append(("pause_all", None))
        n = 0
        for t in self._tasks.values():
            if t.status in ("queued", "running"):
                t.status = "paused"
                n += 1
        if n:
            self.emit_event("batch_paused", n)
        return n

    def resume_all(self) -> int:
        self.calls.append(("resume_all", None))
        n = 0
        for t in self._tasks.values():
            if t.status == "paused":
                t.status = "running"
                n += 1
        if n:
            self.emit_event("batch_resumed", n)
        return n

    def retry_all_failed(self) -> int:
        self.calls.append(("retry_all_failed", None))
        n = 0
        for t in self._tasks.values():
            if t.status in ("failed", "canceled"):
                t.status = "queued"
                t.error = ""
                n += 1
        if n:
            self.emit_event("batch_retried", n)
        return n

    def clear_completed(self, *, delete_files: bool = False) -> int:
        self.calls.append(("clear_completed", bool(delete_files)))
        done_ids = [tid for tid, t in self._tasks.items() if t.status == "completed"]
        for tid in done_ids:
            t = self._tasks.pop(tid)
            if delete_files and t.output_path:
                p = Path(t.output_path)
                if p.is_file():
                    p.unlink(missing_ok=True)
        if done_ids:
            self.emit_event("cleared_completed", len(done_ids))
        return len(done_ids)

    def add_listener(self, cb):
        self._listeners.append(cb)

        def _unbind() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _unbind

    def emit_event(self, event: str, payload: Any = None) -> None:
        for cb in list(self._listeners):
            try:
                cb(event, payload)
            except Exception:
                pass


def _make_sample_tasks(base_dir: Path):
    from cozone.core.db_cache_manager import PortalCacheTask

    vid_file = base_dir / "sample_video.mp4"
    vid_file.write_bytes(b"mp4-fixture-data")
    cbz_file = base_dir / "chapter_01.cbz"
    cbz_file.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    return [
        PortalCacheTask(
            task_id="vhub:demo_src:v101",
            section_key="vhub",
            source_key="demo_src",
            item_id="v101",
            title="聚合视频示例片源 01",
            kind="video",
            status="running",
            done_units=18,
            total_units=40,
            bytes_written=25_690_112,
            speed_bps=2_202_009.0,
            progress_pct=45.0,
            created_at=100.0,
            updated_at=500.0,
        ),
        PortalCacheTask(
            task_id="p5vod:p5vod:p202",
            section_key="p5vod",
            source_key="p5vod",
            item_id="p202",
            title="精选专线剧集 02",
            kind="video",
            status="paused",
            done_units=10,
            total_units=30,
            bytes_written=12_582_912,
            progress_pct=33.3,
            created_at=90.0,
            updated_at=400.0,
        ),
        PortalCacheTask(
            task_id="comic:mangadex:c303::ch01",
            section_key="comic",
            source_key="mangadex",
            item_id="c303::ch01",
            title="示例漫画 - 第 01 话",
            kind="comic",
            status="completed",
            output_path=str(cbz_file),
            done_units=24,
            total_units=24,
            bytes_written=8_388_608,
            progress_pct=100.0,
            created_at=80.0,
            updated_at=300.0,
        ),
        PortalCacheTask(
            task_id="vhub:demo_src:v404",
            section_key="vhub",
            source_key="demo_src",
            item_id="v404",
            title="已完成本地影片 04",
            kind="video",
            status="completed",
            output_path=str(vid_file),
            done_units=50,
            total_units=50,
            bytes_written=52_428_800,
            progress_pct=100.0,
            created_at=70.0,
            updated_at=200.0,
        ),
        PortalCacheTask(
            task_id="p5vod:p5vod:p505",
            section_key="p5vod",
            source_key="p5vod",
            item_id="p505",
            title="网络超时示例任务 05",
            kind="video",
            status="failed",
            error="HTTP 503 服务暂不可用",
            done_units=3,
            total_units=25,
            bytes_written=2_097_152,
            progress_pct=12.0,
            created_at=60.0,
            updated_at=100.0,
        ),
    ]


# --------------------------------------------------------------------------- Static hygiene


def test_source_files_zero_hex_pure_utf8_lf_and_no_qlineedit() -> None:
    drawer_path = REPO_ROOT / "cozone" / "gui" / "studio" / "db_cache_drawer.py"
    portal_path = REPO_ROOT / "cozone" / "gui" / "studio" / "db_portal.py"

    for fp in (drawer_path, portal_path):
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {fp.name}"
        assert b"\r" not in raw, f"CRLF/CR found in {fp.name}"
        src = raw.decode("utf-8")
        assert _HEX_COLOR_RE.findall(src) == [], f"Hardcoded hex literal found in {fp.name}"

    drawer_src = drawer_path.read_text(encoding="utf-8")
    assert "QLineEdit" not in drawer_src


# --------------------------------------------------------------------------- Helpers


def test_pick_portal_cache_directory_persist_and_cancel(qapp, tmp_path, monkeypatch) -> None:
    from cozone.gui.studio.db_cache_drawer import pick_portal_cache_directory

    mgr = _FakePortalCacheManager(tmp_path / "initial")
    target_dir = tmp_path / "chosen_cache"
    target_dir.mkdir()

    # Cancel returns empty string and does not mutate settings
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **kw: "")
    assert pick_portal_cache_directory(None, mgr, persist=True) == ""
    assert mgr.calls == []

    # persist=False returns path without updating manager settings
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **kw: str(target_dir))
    assert pick_portal_cache_directory(None, mgr, persist=False) == str(target_dir)
    assert mgr.calls == []

    # persist=True updates manager settings
    assert pick_portal_cache_directory(None, mgr, persist=True) == str(target_dir)
    assert mgr.effective_output_dir() == target_dir
    assert ("update_settings", {"output_dir": str(target_dir)}) in mgr.calls


def test_open_path_in_explorer_headless_guard_and_win32_flags(tmp_path, monkeypatch) -> None:
    from cozone.gui.studio import db_cache_drawer as mod

    sample_file = tmp_path / "clip.mp4"
    sample_file.write_bytes(b"ok")

    assert mod.open_path_in_explorer("") is False
    assert mod.open_path_in_explorer(tmp_path / "does_not_exist.mp4") is False

    spawned: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: spawned.append((a, kw)))

    # Under offscreen/headless guard, returns True without spawning Explorer
    monkeypatch.setattr(mod, "_is_headless_platform", lambda: True)
    assert mod.open_path_in_explorer(sample_file) is True
    assert spawned == []

    # When not headless on win32, launches explorer.exe /select with CREATE_NO_WINDOW
    if sys.platform == "win32":
        monkeypatch.setattr(mod, "_is_headless_platform", lambda: False)
        assert mod.open_path_in_explorer(sample_file) is True
        assert len(spawned) == 1
        cmd = spawned[0][0][0]
        assert "explorer.exe" in str(cmd).lower()
        assert "/select," in str(cmd)
        assert spawned[0][1].get("creationflags") == getattr(subprocess, "CREATE_NO_WINDOW", 0)


# --------------------------------------------------------------------------- PortalCacheDialog


def test_portal_cache_dialog_four_themes_and_responsive_sizes(qapp, tmp_path) -> None:
    from cozone.gui.studio.db_cache_drawer import PortalCacheDialog
    from cozone.gui.studio.theme import studio_theme

    prev_pref = studio_theme.preference
    mgr = _FakePortalCacheManager(tmp_path / "cache")
    for t in _make_sample_tasks(tmp_path / "cache"):
        mgr.add_task(t)

    dlg = PortalCacheDialog(manager=mgr)
    try:
        for size in ((860, 560), (700, 520), (900, 600)):
            dlg.resize(*size)
            dlg.show()
            qapp.processEvents()
            for th in _STUDIO_THEMES:
                studio_theme.apply(th)
                dlg.apply_theme(th)
                qapp.processEvents()
                assert dlg._active_theme_key == th
                assert dlg.output_dir_label.isVisible()
                assert dlg.pick_dir_btn.isVisible()
                assert dlg.open_dir_btn.isVisible()
                assert dlg.pause_all_btn.isVisible()
                assert dlg.clear_completed_btn.isVisible()
                assert dlg.width() == size[0]
                assert dlg.height() == size[1]
                # Settings buttons stay inside dialog bounds (zero horizontal overflow)
                btn_right = dlg.open_dir_btn.mapTo(dlg, QPoint(dlg.open_dir_btn.width(), 0)).x()
                assert btn_right <= dlg.width()
                clear_right = dlg.clear_completed_btn.mapTo(
                    dlg, QPoint(dlg.clear_completed_btn.width(), 0)
                ).x()
                assert clear_right <= dlg.width()
    finally:
        dlg.shutdown()
        dlg.close()
        dlg.deleteLater()
        _flush_qt(qapp)
        studio_theme.apply(prev_pref)
        qapp.processEvents()


def test_portal_cache_dialog_filters_settings_actions_and_signals(qapp, tmp_path, monkeypatch) -> None:
    from cozone.gui.studio import db_cache_drawer as mod
    from cozone.gui.studio.db_cache_drawer import PortalCacheDialog

    cache_dir = tmp_path / "cache"
    mgr = _FakePortalCacheManager(cache_dir)
    for t in _make_sample_tasks(cache_dir):
        mgr.add_task(t)

    dlg = PortalCacheDialog(manager=mgr)
    opened_items: list[tuple[str, str, str, str]] = []
    dir_changes: list[str] = []
    revealed: list[str] = []
    dlg.open_item_requested.connect(lambda a, b, c, d: opened_items.append((a, b, c, d)))
    dlg.directory_changed.connect(lambda p: dir_changes.append(p))
    monkeypatch.setattr(mod, "open_path_in_explorer", lambda p: revealed.append(str(p)) or True)

    try:
        dlg.show()
        qapp.processEvents()
        assert len(dlg._row_widgets) == 5

        # Settings controls propagate to manager
        dlg.organize_check.setChecked(False)
        assert mgr.get_settings().organize_by_section is False
        dlg.save_cover_check.setChecked(False)
        assert mgr.get_settings().save_cover_sidecar is False
        dlg.comic_format_combo.setCurrentIndex(dlg.comic_format_combo.findData("folder"))
        assert mgr.get_settings().comic_format == "folder"
        dlg.concurrency_combo.setCurrentIndex(dlg.concurrency_combo.findData(4))
        assert mgr.get_settings().max_concurrent_tasks == 4

        # Pick directory updates label and emits directory_changed
        new_dir = tmp_path / "custom_out"
        new_dir.mkdir()
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **kw: str(new_dir))
        dlg.pick_dir_btn.click()
        qapp.processEvents()
        assert dir_changes == [str(new_dir)]
        assert dlg.output_dir_label.full_text == str(new_dir)

        # Open directory invokes explorer helper
        dlg.open_dir_btn.click()
        assert revealed and Path(revealed[-1]) == new_dir

        # Section filter & status filter + empty state
        dlg.set_section_filter("comic")
        assert list(dlg._row_widgets.keys()) == ["comic:mangadex:c303::ch01"]
        dlg.set_status_filter("failed")
        assert len(dlg._row_widgets) == 0
        empty_lbl = dlg.findChild(QLabel, "dbCacheEmptyLabel")
        assert empty_lbl is not None and "筛选" in empty_lbl.text()

        # Reset filters
        dlg.set_section_filter("")
        dlg.set_status_filter("all")
        assert len(dlg._row_widgets) == 5

        # Per-task actions: pause running, resume paused, retry failed
        row_run = dlg._row_widgets["vhub:demo_src:v101"]
        row_run.findChild(QPushButton, "dbCacheRowPauseBtn").click()
        assert ("pause_task", "vhub:demo_src:v101") in mgr.calls

        row_paused = dlg._row_widgets["p5vod:p5vod:p202"]
        row_paused.findChild(QPushButton, "dbCacheRowResumeBtn").click()
        assert ("resume_task", "p5vod:p5vod:p202") in mgr.calls

        row_failed = dlg._row_widgets["p5vod:p5vod:p505"]
        row_failed.findChild(QPushButton, "dbCacheRowRetryBtn").click()
        assert ("retry_task", "p5vod:p5vod:p505") in mgr.calls

        # Completed comic ("阅读") & video ("播放") emit open_item_requested + reveal
        row_comic = dlg._row_widgets["comic:mangadex:c303::ch01"]
        open_comic_btn = row_comic.findChild(QPushButton, "dbCacheRowOpenBtn")
        assert open_comic_btn.text() == "阅读"
        open_comic_btn.click()
        assert opened_items[-1][0] == "comic"
        assert opened_items[-1][1] == "mangadex"
        assert opened_items[-1][2] == "c303::ch01"

        row_vid = dlg._row_widgets["vhub:demo_src:v404"]
        open_vid_btn = row_vid.findChild(QPushButton, "dbCacheRowOpenBtn")
        assert open_vid_btn.text() == "播放"
        open_vid_btn.click()
        assert opened_items[-1][0] == "vhub"
        row_vid.findChild(QPushButton, "dbCacheRowRevealBtn").click()
        assert revealed[-1].endswith("sample_video.mp4")

        # Remove task respects delete_files_check toggle
        dlg.delete_files_check.setChecked(False)
        dlg._row_widgets["vhub:demo_src:v404"].findChild(QPushButton, "dbCacheRowRemoveBtn").click()
        assert ("remove_task", ("vhub:demo_src:v404", False)) in mgr.calls
        assert (cache_dir / "sample_video.mp4").exists()

        dlg.delete_files_check.setChecked(True)
        dlg._row_widgets["comic:mangadex:c303::ch01"].findChild(QPushButton, "dbCacheRowRemoveBtn").click()
        assert ("remove_task", ("comic:mangadex:c303::ch01", True)) in mgr.calls
        assert not (cache_dir / "chapter_01.cbz").exists()

        # Global batch buttons
        dlg.pause_all_btn.click()
        assert ("pause_all", None) in mgr.calls
        dlg.resume_all_btn.click()
        assert ("resume_all", None) in mgr.calls

        # Re-add failed & completed tasks to verify retry_failed and clear_completed buttons
        from cozone.core.db_cache_manager import PortalCacheTask

        mgr.add_task(
            PortalCacheTask(
                task_id="vhub:demo_src:f_retry",
                section_key="vhub",
                source_key="demo_src",
                item_id="f_retry",
                title="重试测试任务",
                kind="video",
                status="failed",
                error="连接中断",
            )
        )
        mgr.add_task(
            PortalCacheTask(
                task_id="vhub:demo_src:c_clear",
                section_key="vhub",
                source_key="demo_src",
                item_id="c_clear",
                title="清空测试任务",
                kind="video",
                status="completed",
            )
        )
        dlg.refresh_now()
        dlg.retry_failed_btn.click()
        assert ("retry_all_failed", None) in mgr.calls
        dlg.delete_files_check.setChecked(False)
        dlg.clear_completed_btn.click()
        assert ("clear_completed", False) in mgr.calls
    finally:
        dlg.shutdown()
        dlg.close()
        dlg.deleteLater()
        _flush_qt(qapp)


def test_portal_cache_dialog_thread_marshalling_no_rogue_popups_and_shutdown(qapp, tmp_path) -> None:
    from cozone.core.db_cache_manager import PortalCacheTask
    from cozone.gui.studio.db_cache_drawer import PortalCacheDialog
    from cozone.gui.studio.theme import studio_theme

    prev_pref = studio_theme.preference
    mgr = _FakePortalCacheManager(tmp_path / "cache")
    for t in _make_sample_tasks(tmp_path / "cache"):
        mgr.add_task(t)

    dlg = PortalCacheDialog(manager=mgr)
    try:
        dlg.show()
        qapp.processEvents()
        assert len(mgr._listeners) == 1

        # Repeatedly rebuild task list rows across filters -> 0 rogue top-level popups
        for sec in ("vhub", "p5vod", "comic", "", "vhub", ""):
            dlg.set_section_filter(sec)
            qapp.processEvents()
        visible_top = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
        assert visible_top == [dlg], f"Unexpected rogue top-level widgets: {visible_top}"

        # Background thread emits manager update -> marshalled cleanly to GUI thread
        def _bg_emit() -> None:
            mgr.add_task(
                PortalCacheTask(
                    task_id="vhub:demo_src:v999",
                    section_key="vhub",
                    source_key="demo_src",
                    item_id="v999",
                    title="后台线程新增任务",
                    kind="video",
                    status="queued",
                    created_at=999.0,
                    updated_at=999.0,
                )
            )

        th = threading.Thread(target=_bg_emit)
        th.start()
        th.join(timeout=2.0)
        assert _wait_until(qapp, lambda: "vhub:demo_src:v999" in dlg._row_widgets, timeout=2.0)

        # shutdown() cleanly unbinds listener, stops timer, and disconnects theme signal
        dlg.shutdown()
        assert mgr._listeners == []
        assert not dlg._refresh_timer.isActive()
        dlg.close()
        dlg.deleteLater()
        _flush_qt(qapp)
        del dlg
        gc.collect()

        # Subsequent theme switches & manager events must not raise
        studio_theme.apply("alabaster")
        studio_theme.apply("obsidian")
        mgr.emit_event("task_updated", None)
        qapp.processEvents()
    finally:
        studio_theme.apply(prev_pref)
        qapp.processEvents()


# --------------------------------------------------------------------------- DbPortalBar & DbPortalOverlay


def test_db_portal_bar_placement_badge_and_midpoint_drag_invariant(qapp) -> None:
    from cozone.gui.studio.db_portal import DbPortalBar, iter_db_sections

    bar = DbPortalBar(iter_db_sections())
    try:
        for width in (1260, 940):
            bar.resize(width, 48)
            bar.show()
            qapp.processEvents()

            assert bar.cache_dir_btn.objectName() == "dbPortalCacheDir"
            assert bar.cache_btn.objectName() == "dbPortalCacheBtn"
            assert bar.cache_dir_btn.text() == "缓存目录"
            assert bar.cache_btn.text() == "本地缓存"

            seg_geom = bar.segment.geometry()
            dir_geom = bar.cache_dir_btn.geometry()
            cache_geom = bar.cache_btn.geometry()
            exit_geom = bar.exit_btn.geometry()

            # Cache buttons sit AFTER the stretch and IMMEDIATELY BEFORE exit_btn
            assert seg_geom.right() < dir_geom.left()
            assert dir_geom.right() <= cache_geom.left()
            assert cache_geom.right() <= exit_geom.left()

            # Critical midpoint invariant from test_vhub_real_interaction.py:235-240
            mid_x = (seg_geom.right() + exit_geom.left()) // 2
            mid_pt = QPoint(mid_x, bar.rect().center().y())
            assert mid_x < dir_geom.left(), f"mid_x={mid_x} collided with cache_dir_btn.left()={dir_geom.left()}"
            assert bar.childAt(mid_pt) is None
            assert bar.is_drag_region(mid_pt) is True

            # Interactive cache buttons must NEVER be hijacked as drag region
            for btn in (bar.cache_dir_btn, bar.cache_btn, bar.exit_btn):
                btn_center = btn.mapTo(bar, btn.rect().center())
                assert bar.is_drag_region(btn_center) is False

        # Signal emissions & badge updates
        hits: list[str] = []
        bar.cache_dir_requested.connect(lambda: hits.append("dir"))
        bar.cache_drawer_requested.connect(lambda: hits.append("drawer"))
        bar.cache_dir_btn.click()
        bar.cache_btn.click()
        assert hits == ["dir", "drawer"]

        bar.set_cache_active_count(3)
        assert bar.cache_btn.text() == "本地缓存 (3)"
        assert bar.cache_btn.property("activeBadge") is True
        bar.set_cache_active_count(0)
        assert bar.cache_btn.text() == "本地缓存"
        assert bar.cache_btn.property("activeBadge") is False
    finally:
        bar.close()
        bar.deleteLater()
        _flush_qt(qapp)


def test_db_portal_overlay_cache_integration_and_zero_leaked_windows(qapp, tmp_path, monkeypatch) -> None:
    from cozone.core import db_cache_manager as mgr_mod
    from cozone.core.db_cache_manager import PortalCacheTask
    from cozone.gui.studio import db_cache_drawer as drawer_mod
    from cozone.gui.studio import db_portal as portal_mod
    from cozone.gui.studio.db_section import (
        DbSectionProvider,
        register_db_section,
        reset_db_sections,
    )

    fake_mgr = _FakePortalCacheManager(tmp_path / "portal_cache")
    monkeypatch.setattr(mgr_mod, "shared_portal_cache_manager", lambda: fake_mgr)
    monkeypatch.setattr(drawer_mod, "shared_portal_cache_manager", lambda: fake_mgr)

    section_events: list[tuple[str, Any]] = []

    class _StubSection(QWidget):
        def __init__(self, key: str) -> None:
            super().__init__()
            self._key = key

        def refresh_cache_dir_hint(self, new_dir: str) -> None:
            section_events.append(("dir_hint", (self._key, new_dir)))

        def refresh_cache_badges(self) -> None:
            section_events.append(("badges", self._key))

        def open_cached_item(self, source_key: str, item_id: str, output_path: str) -> None:
            section_events.append(("open_cached", (self._key, source_key, item_id, output_path)))

    class _HostWin(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self._central = self
            self.resize(1260, 800)

    reset_db_sections()
    register_db_section(
        DbSectionProvider(key="vhub", title="聚合视频", icon="tv", order=10, factory=lambda _p: _StubSection("vhub"))
    )
    register_db_section(
        DbSectionProvider(key="comic", title="漫画", icon="book", order=20, factory=lambda _p: _StubSection("comic"))
    )

    host = _HostWin()
    host.show()
    qapp.processEvents()
    try:
        portal = portal_mod.open_portal(host)
        qapp.processEvents()
        assert len(fake_mgr._listeners) == 1
        assert portal.portal_bar.cache_btn.text() == "本地缓存"

        # Background manager event updates top-bar badge count live
        def _bg_add() -> None:
            fake_mgr.add_task(
                PortalCacheTask(
                    task_id="comic:mangadex:c1::ch1",
                    section_key="comic",
                    source_key="mangadex",
                    item_id="c1::ch1",
                    title="测试漫画",
                    kind="comic",
                    status="running",
                )
            )

        th = threading.Thread(target=_bg_add)
        th.start()
        th.join(timeout=2.0)
        assert _wait_until(qapp, lambda: portal.portal_bar.cache_btn.text() == "本地缓存 (1)", timeout=2.0)

        # Top-bar cache_dir_btn picks directory & notifies active section
        picked_dir = tmp_path / "picked_cache"
        picked_dir.mkdir()
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **kw: str(picked_dir))
        portal.portal_bar.cache_dir_btn.click()
        qapp.processEvents()
        assert ("dir_hint", ("vhub", str(picked_dir))) in section_events
        assert ("badges", "vhub") in section_events

        # Top-bar cache_btn opens & reuses single PortalCacheDialog instance
        portal.portal_bar.cache_btn.click()
        qapp.processEvents()
        dlg1 = portal._cache_dialog
        assert dlg1 is not None and dlg1.isVisible()

        # Calling open_portal_cache_dialog from a child section reuses the same portal dialog
        vhub_page = portal._sections["vhub"]
        dlg2 = drawer_mod.open_portal_cache_dialog(vhub_page, section_key="comic")
        assert dlg2 is dlg1
        assert dlg1._section_filter == "comic"

        # Emitting open_item_requested switches to comic section and calls open_cached_item
        dlg1.open_item_requested.emit("comic", "mangadex", "c1::ch1", str(tmp_path / "ch1.cbz"))
        qapp.processEvents()
        assert portal.active_section_key() == "comic"
        assert ("open_cached", ("comic", "mangadex", "c1::ch1", str(tmp_path / "ch1.cbz"))) in section_events

        # close_portal cleans up dialog and unbinds manager listener with 0 leaked windows
        portal_mod.close_portal(host)
        _flush_qt(qapp)
        assert fake_mgr._listeners == []
        visible_top = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
        assert visible_top == [host], f"Leaked visible top-level windows: {visible_top}"
    finally:
        portal_mod.close_portal(host)
        host.close()
        host.deleteLater()
        _flush_qt(qapp)
        reset_db_sections()
        portal_mod.register_default_db_sections()


def test_portal_cache_dialog_with_real_manager_and_wcag_tokens(qapp, tmp_path) -> None:
    from PySide6.QtGui import QColor

    from cozone.core.db_cache_manager import PortalCacheManager
    from cozone.gui.studio.db_cache_drawer import (
        PortalCacheDialog,
        _contrast_ratio,
        _ensure_wcag_contrast,
    )
    from cozone.gui.studio.theme import resolved_tokens

    # Verify WCAG >= 4.5:1 across all 4 studio themes
    for th in _STUDIO_THEMES:
        tok = resolved_tokens(th)
        for fg_key, bg_key in (
            ("text", "bg"),
            ("muted", "bg"),
            ("text", "card"),
            ("muted", "card"),
            ("accent", "accent_bg"),
            ("ok", "ok_bg"),
            ("warn", "warn_bg"),
            ("err", "err_bg"),
            ("accent_fg", "accent"),
        ):
            fg = _ensure_wcag_contrast(QColor(tok[fg_key]), QColor(tok[bg_key]), 4.5)
            assert _contrast_ratio(fg, QColor(tok[bg_key])) >= 4.5, f"{th}: {fg_key} on {bg_key}"

    real_mgr = PortalCacheManager(
        state_path=tmp_path / "db_cache_state.json",
        allow_loopback_for_tests=True,
    )
    dlg = PortalCacheDialog(manager=real_mgr)
    try:
        dlg.show()
        qapp.processEvents()
        out_dir = tmp_path / "real_out"
        out_dir.mkdir()
        real_mgr.update_settings(output_dir=str(out_dir), organize_by_section=False, comic_format="folder")
        assert _wait_until(qapp, lambda: dlg.output_dir_label.full_text == str(out_dir), timeout=2.0)
        assert dlg.organize_check.isChecked() is False
        assert dlg.comic_format_combo.currentData() == "folder"
    finally:
        dlg.shutdown()
        dlg.close()
        dlg.deleteLater()
        real_mgr.shutdown()
        _flush_qt(qapp)
