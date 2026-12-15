"""COZONE Studio v1.1.5 S26 tests: Portal Cache Center UX & helper deduplication."""
from __future__ import annotations

import ast
from collections import namedtuple
import gc
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel, QPushButton, QWidget

from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE
from tests.test_v091_copy_guard import tooltip_violations

REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_STUDIO_THEMES = ("obsidian", "midnight", "alabaster", "paper")
_DiskUsage = namedtuple("_DiskUsage", ("total", "used", "free"))


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, pred, timeout: float = 2.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    qapp.processEvents()
    return bool(pred())


class _FakeManager:
    """Minimal deterministic PortalCacheManager stub for UI tests."""

    def __init__(self, base_dir: Path) -> None:
        from cozone.core.db_cache_manager import PortalCacheSettings

        self._base_dir = Path(base_dir)
        self._base_dir.mkdir(parents=True, exist_ok=True)
        self._settings = PortalCacheSettings(output_dir=str(self._base_dir))
        self._tasks: dict[str, Any] = {}
        self._listeners: list[Any] = []

    def add_task(self, task) -> None:
        self._tasks[task.task_id] = task
        self.emit_event("task_updated", task)

    def remove_task(self, task_id: str, *, delete_files: bool = False) -> bool:
        t = self._tasks.pop(task_id, None)
        if t is None:
            return False
        self.emit_event("task_removed", task_id)
        return True

    def get_settings(self):
        return self._settings

    def update_settings(self, **patch):
        from dataclasses import replace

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
                if t.status != st:
                    continue
            out.append(t)
        return sorted(out, key=lambda item: float(item.updated_at or item.created_at or 0.0), reverse=True)

    def get_task(self, task_id: str):
        return self._tasks.get(task_id)

    def active_count(self) -> int:
        return sum(1 for t in self._tasks.values() if t.status in ("queued", "running"))

    def pause_all(self) -> int:
        return 0

    def resume_all(self) -> int:
        return 0

    def retry_all_failed(self) -> int:
        return 0

    def clear_completed(self, *, delete_files: bool = False) -> int:
        return 0

    def add_listener(self, cb):
        self._listeners.append(cb)

        def _unbind() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _unbind

    def emit_event(self, event: str, payload: Any = None) -> None:
        for cb in list(self._listeners):
            cb(event, payload)


# --------------------------------------------------------------------------- 1. Static hygiene & guardrails


def test_s26_static_hygiene_no_hex_no_webengine_tooltips_and_utf8_lf() -> None:
    owned = (
        REPO_ROOT / "cozone" / "gui" / "studio" / "db_portal.py",
        REPO_ROOT / "cozone" / "gui" / "studio" / "db_cache_drawer.py",
        REPO_ROOT / "cozone" / "core" / "db_cache_manager.py",
        Path(__file__).resolve(),
    )
    for fp in owned:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {fp.name}"
        assert b"\r" not in raw, f"CR/CRLF found in {fp.name}"
        src = raw.decode("utf-8")
        tree = ast.parse(src)
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "QtWebEngine" not in alias.name, f"Top-level QtWebEngine import in {fp.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = str(node.module or "")
                assert "QtWebEngine" not in mod, f"Top-level QtWebEngine import in {fp.name}"

    for gui_name in ("db_portal.py", "db_cache_drawer.py"):
        fp = REPO_ROOT / "cozone" / "gui" / "studio" / gui_name
        src = fp.read_text(encoding="utf-8")
        assert _HEX_COLOR_RE.findall(src) == [], f"Hardcoded hex literal found in {gui_name}"
        assert tooltip_violations(f"studio/{gui_name}", ast.parse(src)) == [], (
            f"Tooltip length > 20 in {gui_name}"
        )

    drawer_src = (REPO_ROOT / "cozone" / "gui" / "studio" / "db_cache_drawer.py").read_text(encoding="utf-8")
    assert "QLineEdit" not in drawer_src
    assert FORBIDDEN_DISCLOSURE_RE.findall(drawer_src) == []
    assert FORBIDDEN_DISCLOSURE_RE.findall(Path(__file__).read_text(encoding="utf-8")) == []


# --------------------------------------------------------------------------- 2. Helper deduplication & aliases


def test_deduplicated_helpers_preserve_aliases_fallback_and_delegation(qapp, monkeypatch) -> None:
    from cozone.gui.studio import db_cache_drawer as drawer_mod
    from cozone.gui.studio import db_portal as portal_mod
    from cozone.gui.studio import section_kit as kit_mod
    from cozone.gui.studio import theme as theme_mod

    for mod in (drawer_mod, portal_mod):
        for attr in ("_relative_luminance", "_contrast_ratio", "_ensure_wcag_contrast", "_qt_valid"):
            assert callable(getattr(mod, attr, None)), f"{mod.__name__}.{attr} missing"

    # Legacy portal aliases stay intact
    assert portal_mod._portal_rel_lum is portal_mod._relative_luminance
    assert portal_mod._portal_contrast is portal_mod._contrast_ratio
    assert callable(portal_mod._portal_ensure_wcag)
    assert hasattr(portal_mod, "shiboken6")

    # Fallback mode (canonical theme/section_kit helpers absent)
    for name in ("relative_luminance", "wcag_contrast_ratio", "ensure_wcag_contrast"):
        monkeypatch.delattr(theme_mod, name, raising=False)
    monkeypatch.delattr(kit_mod, "is_qt_valid", raising=False)

    w = QWidget()
    try:
        assert drawer_mod._qt_valid(None) is False
        assert portal_mod._qt_valid(None) is False
        assert drawer_mod._qt_valid(w) is True
        assert portal_mod._qt_valid(w) is True
    finally:
        w.deleteLater()
        _flush_qt(qapp)

    for th in _STUDIO_THEMES:
        tok = theme_mod.resolved_tokens(th)
        bg_c = QColor(tok["bg"])
        muted_c = QColor(tok["muted"])
        for mod in (drawer_mod, portal_mod):
            lum = mod._relative_luminance(bg_c)
            assert 0.0 <= lum <= 1.0
            adj = mod._ensure_wcag_contrast(muted_c, bg_c, 4.5)
            assert isinstance(adj, QColor)
            assert mod._contrast_ratio(adj, bg_c) >= 4.5
        portal_hex = portal_mod._portal_ensure_wcag(tok["muted"], tok["bg"], 4.5)
        assert portal_mod._contrast_ratio(QColor(portal_hex), bg_c) >= 4.5

    # Delegated mode (canonical theme.* and section_kit.is_qt_valid present with keyword-only min_ratio)
    calls: list[tuple[str, Any]] = []

    def _spy_lum(col):
        calls.append(("lum", col))
        return 0.42

    def _spy_ratio(fg, bg):
        calls.append(("ratio", (fg, bg)))
        return 7.5

    def _spy_ensure(fg, bg, *, min_ratio: float = 4.5, fallback_hex=None):
        calls.append(("ensure", min_ratio))
        return QColor(255, 255, 255) if isinstance(fg, QColor) else QColor(255, 255, 255).name()

    def _spy_valid(obj):
        calls.append(("valid", obj is not None))
        return obj is not None

    monkeypatch.setattr(theme_mod, "relative_luminance", _spy_lum, raising=False)
    monkeypatch.setattr(theme_mod, "wcag_contrast_ratio", _spy_ratio, raising=False)
    monkeypatch.setattr(theme_mod, "ensure_wcag_contrast", _spy_ensure, raising=False)
    monkeypatch.setattr(kit_mod, "is_qt_valid", _spy_valid, raising=False)

    probe_w = QWidget()
    try:
        for mod in (drawer_mod, portal_mod):
            assert mod._relative_luminance(QColor(10, 20, 30)) == pytest.approx(0.42)
            assert mod._contrast_ratio(QColor(255, 255, 255), QColor(0, 0, 0)) == pytest.approx(7.5)
            res = mod._ensure_wcag_contrast(QColor(80, 80, 80), QColor(10, 10, 10), 4.5)
            assert isinstance(res, QColor)
            assert mod._qt_valid(probe_w) is True
        assert ("ensure", 4.5) in calls
        assert ("valid", True) in calls
    finally:
        probe_w.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 3. Target drive free disk space


def test_disk_free_space_query_display_low_space_and_fallback(qapp, tmp_path, monkeypatch) -> None:
    from cozone.core.db_cache_manager import PortalCacheManager, query_free_disk_bytes
    from cozone.gui.studio import db_cache_drawer as drawer_mod
    from cozone.gui.studio.db_cache_drawer import PortalCacheDialog

    # Nonexistent nested path walks up to existing parent cleanly
    missing_nested = tmp_path / "does_not_exist_yet" / "sub" / "leaf"
    real_free = query_free_disk_bytes(missing_nested)
    assert isinstance(real_free, int) and real_free >= 0
    assert query_free_disk_bytes("") is None

    # Mock named-tuple disk usage (normal space: 128.4 GB)
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: _DiskUsage(500 * 1024**3, 371 * 1024**3, int(128.44 * 1024**3)),
    )
    mgr = PortalCacheManager(state_path=tmp_path / "state.json", allow_loopback_for_tests=True)
    out_dir = tmp_path / "cache_root"
    out_dir.mkdir()
    mgr.update_settings(output_dir=str(out_dir))

    dlg = PortalCacheDialog(manager=mgr)
    try:
        dlg.resize(880, 580)
        dlg.show()
        qapp.processEvents()

        assert dlg.disk_space_label.objectName() == "dbCacheDiskSpaceLabel"
        assert dlg.disk_space_label.isVisible()
        assert dlg.disk_space_label.text() == "可用空间 128.4 GB"
        assert dlg.disk_space_label.property("lowSpace") is False
        assert mgr.effective_free_disk_bytes() == int(128.44 * 1024**3)

        # Positioned cleanly alongside output_dir_label and before pick_dir_btn with zero overflow
        out_right = dlg.output_dir_label.mapTo(dlg, QPoint(dlg.output_dir_label.width(), 0)).x()
        disk_left = dlg.disk_space_label.mapTo(dlg, QPoint(0, 0)).x()
        disk_right = dlg.disk_space_label.mapTo(dlg, QPoint(dlg.disk_space_label.width(), 0)).x()
        pick_left = dlg.pick_dir_btn.mapTo(dlg, QPoint(0, 0)).x()
        open_right = dlg.open_dir_btn.mapTo(dlg, QPoint(dlg.open_dir_btn.width(), 0)).x()
        assert out_right <= disk_left + 1
        assert disk_right <= pick_left + 1
        assert open_right <= dlg.width()

        # Low space (< 2 GB) via plain 3-tuple mock sets lowSpace=True
        monkeypatch.setattr(shutil, "disk_usage", lambda _p: (100 * 1024**3, 98 * 1024**3, int(1.25 * 1024**3)))
        dlg.refresh_now()
        qapp.processEvents()
        assert dlg.disk_space_label.text() == "可用空间 1.2 GB"
        assert dlg.disk_space_label.property("lowSpace") is True

        # Directory picker updates disk space immediately for newly selected drive/folder
        new_dir = tmp_path / "second_drive"
        new_dir.mkdir()
        monkeypatch.setattr(
            shutil,
            "disk_usage",
            lambda p: _DiskUsage(200 * 1024**3, 150 * 1024**3, int(42.5 * 1024**3))
            if str(new_dir) in str(p)
            else _DiskUsage(100 * 1024**3, 99 * 1024**3, int(1.0 * 1024**3)),
        )
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **kw: str(new_dir))
        dlg.pick_dir_btn.click()
        qapp.processEvents()
        assert dlg.output_dir_label.full_text == str(new_dir)
        assert dlg.disk_space_label.text() == "可用空间 42.5 GB"
        assert dlg.disk_space_label.property("lowSpace") is False

        # Safe fallback when shutil.disk_usage fails
        def _boom(_p):
            raise OSError("device not ready")

        monkeypatch.setattr(shutil, "disk_usage", _boom)
        assert drawer_mod._query_disk_free_bytes(new_dir) is None
        dlg.refresh_now()
        qapp.processEvents()
        assert dlg.disk_space_label.text() == "可用空间 未知"
        assert dlg.disk_space_label.property("lowSpace") is False
    finally:
        dlg.shutdown()
        dlg.close()
        dlg.deleteLater()
        mgr.shutdown()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 4. Section filter pills & 定位文件


def test_section_filter_pills_include_detail_and_reveal_file_action(qapp, tmp_path, monkeypatch) -> None:
    from cozone.core.db_cache_manager import SECTION_FILTER_ALIASES, PortalCacheManager, PortalCacheTask
    from cozone.gui.studio import db_cache_drawer as drawer_mod
    from cozone.gui.studio.db_cache_drawer import PortalCacheDialog

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    vid_file = cache_dir / "movie.mp4"
    vid_file.write_bytes(b"video-bytes")
    detail_file = cache_dir / "detail_clip.mp4"
    detail_file.write_bytes(b"detail-bytes")
    missing_file = cache_dir / "moved_away.mp4"

    mgr = _FakeManager(cache_dir)
    alias_keys = sorted(SECTION_FILTER_ALIASES["detail"] - {"detail"})
    assert alias_keys, "Expected detail filter alias in SECTION_FILTER_ALIASES"
    alias_sec = alias_keys[0]

    tasks = [
        PortalCacheTask(
            task_id="vhub:src1:v1",
            section_key="vhub",
            source_key="src1",
            item_id="v1",
            title="聚合视频已完成",
            kind="video",
            status="completed",
            output_path=str(vid_file),
            bytes_written=10_485_760,
            progress_pct=100.0,
            updated_at=500.0,
        ),
        PortalCacheTask(
            task_id="p5vod:p5vod:p1",
            section_key="p5vod",
            source_key="p5vod",
            item_id="p1",
            title="精选专线下载中",
            kind="video",
            status="running",
            done_units=12,
            total_units=30,
            progress_pct=40.0,
            updated_at=400.0,
        ),
        PortalCacheTask(
            task_id="comic:src2:c1",
            section_key="comic",
            source_key="src2",
            item_id="c1",
            title="漫画已完成",
            kind="comic",
            status="completed",
            output_path=str(missing_file),
            done_units=20,
            total_units=20,
            progress_pct=100.0,
            updated_at=300.0,
        ),
        PortalCacheTask(
            task_id="detail:detail:d1",
            section_key="detail",
            source_key="detail",
            item_id="d1",
            title="详情页本地缓存",
            kind="video",
            status="completed",
            output_path=str(detail_file),
            bytes_written=31_457_280,
            progress_pct=100.0,
            updated_at=200.0,
        ),
        PortalCacheTask(
            task_id=f"{alias_sec}:{alias_sec}:d2",
            section_key=alias_sec,
            source_key=alias_sec,
            item_id="d2",
            title="影库详情缓存",
            kind="video",
            status="paused",
            progress_pct=25.0,
            updated_at=100.0,
        ),
    ]
    for t in tasks:
        mgr.add_task(t)

    revealed: list[str] = []
    real_open = drawer_mod.open_path_in_explorer

    def _spy_open(p):
        ok = real_open(p)
        if ok:
            revealed.append(str(p))
        return ok

    monkeypatch.setattr(drawer_mod, "open_path_in_explorer", _spy_open)

    dlg = PortalCacheDialog(manager=mgr)
    try:
        dlg.resize(700, 520)
        dlg.show()
        qapp.processEvents()

        # Verify exact 5 section filter pills
        seg_buttons = dlg.section_segment._buttons
        assert list(seg_buttons.keys()) == ["", "vhub", "p5vod", "comic", "detail"]
        assert [seg_buttons[k].text() for k in seg_buttons] == ["全部", "聚合视频", "精选专线", "漫画", "详情"]

        # Verify filter_row fits within 700px width without overflow
        status_right = dlg.status_segment.mapTo(dlg, QPoint(dlg.status_segment.width(), 0)).x()
        sec_right = dlg.section_segment.mapTo(dlg, QPoint(dlg.section_segment.width(), 0)).x()
        status_left = dlg.status_segment.mapTo(dlg, QPoint(0, 0)).x()
        assert sec_right <= status_left + 1
        assert status_right <= dlg.width()

        # Click "详情" pill -> matches both "detail" and aliased detail tasks
        seg_buttons["detail"].click()
        qapp.processEvents()
        assert dlg._section_filter == "detail"
        assert set(dlg._row_widgets.keys()) == {"detail:detail:d1", f"{alias_sec}:{alias_sec}:d2"}

        # Alias section key passed to set_section_filter normalizes to "detail" pill
        dlg.set_section_filter("")
        dlg.set_section_filter(alias_sec)
        assert dlg._section_filter == "detail"

        # Zero FORBIDDEN_DISCLOSURE_RE hits across every rendered label/button/tooltip in dialog
        for widget in dlg.findChildren(QWidget):
            for getter in ("text", "toolTip", "accessibleName"):
                fn = getattr(widget, getter, None)
                if callable(fn):
                    val = str(fn() or "")
                    assert not FORBIDDEN_DISCLOSURE_RE.search(val), f"Disclosure leak in {widget.objectName()}: {val!r}"

        # Reset to "全部" and verify completed rows have "定位文件" action
        seg_buttons[""].click()
        qapp.processEvents()
        assert len(dlg._row_widgets) == 5

        row_vid = dlg._row_widgets["vhub:src1:v1"]
        reveal_btn = row_vid.findChild(QPushButton, "dbCacheRowRevealBtn")
        assert reveal_btn is not None
        assert reveal_btn.text() == "定位文件"
        reveal_btn.click()
        assert revealed and Path(revealed[-1]) == vid_file

        # Completed row whose file was moved falls back safely to parent/output dir without crashing
        row_comic = dlg._row_widgets["comic:src2:c1"]
        comic_reveal = row_comic.findChild(QPushButton, "dbCacheRowRevealBtn")
        assert comic_reveal is not None and comic_reveal.text() == "定位文件"
        comic_reveal.click()
        assert revealed and Path(revealed[-1]) == cache_dir

        # Running row does NOT show "定位文件"
        row_run = dlg._row_widgets["p5vod:p5vod:p1"]
        assert row_run.findChild(QPushButton, "dbCacheRowRevealBtn") is None
    finally:
        dlg.shutdown()
        dlg.close()
        dlg.deleteLater()
        _flush_qt(qapp)

    # Verify real PortalCacheManager.list_tasks(section_key="detail") matches both keys
    real_mgr = PortalCacheManager(state_path=tmp_path / "real_filter.json", allow_loopback_for_tests=True)
    try:
        with real_mgr._lock:
            real_mgr._tasks["detail:d:1"] = PortalCacheTask(
                task_id="detail:d:1",
                section_key="detail",
                source_key="d",
                item_id="1",
                title="Detail 1",
                kind="video",
                status="completed",
            )
            real_mgr._tasks[f"{alias_sec}:a:2"] = PortalCacheTask(
                task_id=f"{alias_sec}:a:2",
                section_key=alias_sec,
                source_key="a",
                item_id="2",
                title="Detail 2",
                kind="video",
                status="paused",
            )
            real_mgr._tasks["vhub:v:3"] = PortalCacheTask(
                task_id="vhub:v:3",
                section_key="vhub",
                source_key="v",
                item_id="3",
                title="Vhub 3",
                kind="video",
                status="paused",
            )
        detail_ids = {t.task_id for t in real_mgr.list_tasks(section_key="detail")}
        assert detail_ids == {"detail:d:1", f"{alias_sec}:a:2"}
    finally:
        real_mgr.shutdown()


# --------------------------------------------------------------------------- 5. Live DbPortal active badge


def test_db_portal_live_active_download_badge_and_midpoint_drag(qapp, tmp_path, monkeypatch) -> None:
    from cozone.core import db_cache_manager as mgr_mod
    from cozone.core.db_cache_manager import PortalCacheTask
    from cozone.gui.studio import db_cache_drawer as drawer_mod
    from cozone.gui.studio import db_portal as portal_mod
    from cozone.gui.studio.db_section import DbSectionProvider, register_db_section, reset_db_sections
    from cozone.gui.studio.theme import studio_theme

    prev_pref = studio_theme.preference
    fake_mgr = _FakeManager(tmp_path / "portal_cache")
    monkeypatch.setattr(mgr_mod, "shared_portal_cache_manager", lambda: fake_mgr)
    monkeypatch.setattr(drawer_mod, "shared_portal_cache_manager", lambda: fake_mgr)

    class _StubHost(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self._central = self
            self.resize(1260, 800)

    reset_db_sections()
    register_db_section(
        DbSectionProvider(key="vhub", title="聚合视频", icon="tv", order=10, factory=lambda _p: QWidget())
    )
    register_db_section(
        DbSectionProvider(key="p5vod", title="精选专线", icon="play", order=20, factory=lambda _p: QWidget())
    )
    register_db_section(
        DbSectionProvider(key="comic", title="漫画", icon="book", order=30, factory=lambda _p: QWidget())
    )

    host = _StubHost()
    host.show()
    qapp.processEvents()
    try:
        portal = portal_mod.open_portal(host)
        qapp.processEvents()

        # Idle state: "本地缓存" with activeBadge=False
        assert portal.portal_bar.cache_btn.text() == "本地缓存"
        assert portal.portal_bar.cache_active_count() == 0
        assert portal.portal_bar.cache_btn.property("activeBadge") is False

        # Background thread adds 2 active tasks -> live badge updates to "本地缓存 (2)"
        def _bg_enqueue_two() -> None:
            fake_mgr.add_task(
                PortalCacheTask(
                    task_id="vhub:s:1",
                    section_key="vhub",
                    source_key="s",
                    item_id="1",
                    title="T1",
                    kind="video",
                    status="running",
                )
            )
            fake_mgr.add_task(
                PortalCacheTask(
                    task_id="p5vod:p5vod:2",
                    section_key="p5vod",
                    source_key="p5vod",
                    item_id="2",
                    title="T2",
                    kind="video",
                    status="queued",
                )
            )

        t = threading.Thread(target=_bg_enqueue_two)
        t.start()
        t.join(timeout=2.0)
        assert _wait_until(qapp, lambda: portal.portal_bar.cache_btn.text() == "本地缓存 (2)", timeout=2.0)
        assert portal.portal_bar.cache_active_count() == 2
        assert portal.portal_bar.cache_btn.property("activeBadge") is True
        assert len(re.sub(r"\s+", "", portal.portal_bar.cache_btn.toolTip())) <= 20

        # High-frequency task_progress ticks with unchanged count do not spam setText
        orig_set_text = portal.portal_bar.cache_btn.setText
        set_text_calls: list[str] = []
        monkeypatch.setattr(
            portal.portal_bar.cache_btn,
            "setText",
            lambda txt: (set_text_calls.append(txt), orig_set_text(txt)),
        )
        for _ in range(10):
            fake_mgr.emit_event("task_progress", None)
        qapp.processEvents()
        assert set_text_calls == []
        monkeypatch.setattr(portal.portal_bar.cache_btn, "setText", orig_set_text)

        # Midpoint drag invariant holds even with active double-digit count badge across themes
        portal.portal_bar.set_cache_active_count(12)
        for th in _STUDIO_THEMES:
            studio_theme.apply(th)
            qapp.processEvents()
            for width in (940, 1260):
                host.resize(width, 800)
                qapp.processEvents()
                bar = portal.portal_bar
                seg_r = bar.segment.geometry().right()
                exit_l = bar.exit_btn.geometry().left()
                mid_x = (seg_r + exit_l) // 2
                mid_pt = QPoint(mid_x, bar.rect().center().y())
                assert bar.is_drag_region(mid_pt) is True
                assert bar.is_drag_region(bar.cache_btn.geometry().center()) is False

        # Tasks complete -> returns cleanly to idle "本地缓存"
        fake_mgr.get_task("vhub:s:1").status = "completed"
        fake_mgr.get_task("p5vod:p5vod:2").status = "completed"
        fake_mgr.emit_event("task_updated", None)
        assert _wait_until(qapp, lambda: portal.portal_bar.cache_btn.text() == "本地缓存", timeout=2.0)
        assert portal.portal_bar.cache_active_count() == 0
        assert portal.portal_bar.cache_btn.property("activeBadge") is False

        portal_mod.close_portal(host)
        _flush_qt(qapp)
        gc.collect()
        assert fake_mgr._listeners == []
        assert [w for w in QApplication.topLevelWidgets() if w.isVisible()] == [host]
    finally:
        portal_mod.close_portal(host)
        host.close()
        host.deleteLater()
        _flush_qt(qapp)
        reset_db_sections()
        portal_mod.register_default_db_sections()
        studio_theme.apply(prev_pref)
        qapp.processEvents()
