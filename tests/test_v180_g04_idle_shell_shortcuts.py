"""COZONE Studio v1.8.0 G04 regression suite:
1. Idle StudioHost._status_timer elimination (0 active 1000ms repeating QTimers after 8+ page switch).
2. StudioWindow.switch_workspace deferred single nav-icon repaint, shutdown() mini_pill/pip_window
   full teardown (stop_animations_for + hide + close + deleteLater), and _on_net_recovery_probed
   QObject receiver context + post-shutdown/destruction guard.
3. OmniBar / IntentPopover netdisk paste zero cozone.engines synchronous import.
4. Player window 6 QShortcuts scoped to Qt.WidgetWithChildrenShortcut + _guard_sc input/shut/closing guard.
5. Deterministic QMenu cleanup via exec_and_cleanup_menu and PortalCacheDialog aboutToHide -> deleteLater.
6. ship.ps1 single UTF-8 BOM & PowerShell 5.1 NativeCommandError guard + check.ps1 stderr probe exit-code 2.
7. Version bump 1.7.0 -> 1.8.0 consistency across cozone/__init__.py, tools/COZONE.iss, and release_gate.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QMenu, QWidget
import shiboken6

import cozone
from cozone.core import db_cache_manager, settings as S
from cozone.core.scheduler import DONE, FAILED
from cozone.core.settings import Settings
from cozone.gui.qthreads import wait_orphans
from cozone.gui.studio import (
    db_cache_drawer,
    javdb_player_window as player_mod,
    netdisk_search_widget,
    netdisk_sources_dialog,
    search_history_bar,
    window as window_mod,
)
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.motion import animate_property
from cozone.gui.studio.theme import studio_theme
from tools import release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


def _flush_qt(qapp: QApplication, rounds: int = 6) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


@pytest.fixture(autouse=True)
def _isolated_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    app_root = tmp_path / "app"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (app_root, appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("COZONE_DATA_DIR", str(appdata / "COZONE"))
    monkeypatch.setenv("OMNIGRAB_DATA_DIR", str(appdata / "OmniGrab"))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")

    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(window_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])
    db_cache_manager.reset_shared_portal_cache_manager()
    try:
        yield app_root
    finally:
        db_cache_manager.reset_shared_portal_cache_manager()


def _make_settings(tmp_path: Path) -> Settings:
    dl = tmp_path / "downloads"
    dl.mkdir(parents=True, exist_ok=True)
    opts = Settings(
        out_dir=str(dl),
        check_updates=False,
        restore_tasks=False,
        auto_update_kernel=False,
    )
    opts.health_probe = False
    return opts


def _make_studio_window(tmp_path: Path) -> window_mod.StudioWindow:
    win = window_mod.StudioWindow(_make_settings(tmp_path))
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    return win


# ==============================================================================
# 1. Idle StudioHost._status_timer & 0 active 1000ms repeating QTimers across 8+ pages
# ==============================================================================


def test_idle_startup_all_pages_switch_zero_active_1000ms_repeating_qtimers(
    qapp: QApplication, tmp_path: Path
) -> None:
    win = _make_studio_window(tmp_path)
    try:
        win.resize(1260, 830)
        win.show()
        _flush_qt(qapp)

        # Traverse all 5 workspaces and all 8+ page views (11 distinct nav targets total).
        for ws in ("cinema", "live", "music", "ebook", "grab"):
            win.switch_workspace(ws)
            _flush_qt(qapp, rounds=3)

        for page_key in (
            "cinema_discover",
            "live_home",
            "music_discover",
            "ebook_discover",
            "capture",
            "discover",
            "sniff",
            "transfers",
            "subscriptions",
            "library",
            "control",
        ):
            win.switch_page(page_key)
            _flush_qt(qapp, rounds=3)

        # Allow any transient status settle tick to complete cleanly.
        if win.host._status_timer.isActive():
            win.host._on_status_tick()
        _flush_qt(qapp, rounds=6)

        assert win.host._idle_status_settled is True
        assert not win.host._status_timer.isActive()

        all_timers = set(win.findChildren(QTimer)) | set(win.host._all_timers())
        active_1000ms_repeating = [
            (t, t.parent().__class__.__name__ if t.parent() is not None else "None")
            for t in all_timers
            if shiboken6.isValid(t) and t.isActive() and not t.isSingleShot() and t.interval() == 1000
        ]
        assert active_1000ms_repeating == [], (
            f"Expected 0 active repeating 1000ms QTimers after idle 8-page switch, got: {active_1000ms_repeating}"
        )
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)


def test_studio_host_paused_and_idle_callbacks_keep_status_timer_stopped(
    qapp: QApplication, tmp_path: Path
) -> None:
    host = StudioHost(_make_settings(tmp_path))
    try:
        _flush_qt(qapp)
        assert host._idle_status_settled is True
        assert not host._status_timer.isActive()

        # Idle notifications/mutations with 0 active/unpaused tasks must NEVER wake _status_timer.
        host._on_bulk_summary({"batches": 0, "ready": 0})
        assert host._idle_status_settled is True
        assert not host._status_timer.isActive()

        host.set_paused(True)
        assert host._idle_status_settled is True
        assert not host._status_timer.isActive()

        host.set_paused(False)
        assert host._idle_status_settled is True
        assert not host._status_timer.isActive()

        host._on_platform_state("youtube")
        assert host._idle_status_settled is True
        assert not host._status_timer.isActive()

        # Admitting a task while scheduler is paused escalates once, then settles to STOPPED
        # even though has_queued=True (because sched.paused is True -> status_active is False).
        host.set_paused(True)
        added, dup, errs = host.admit_text("https://x.com/nasa/status/1900000999")
        assert (added, dup, errs) == (1, 0, [])
        assert host._status_timer.isActive()
        assert host._status_timer.interval() == 1_000
        assert host._save_timer.isActive()

        host._on_status_tick()
        assert host._idle_status_settled is True
        assert not host._status_timer.isActive()
        # save_timer / health_timer still track has_active for queued persistence/maintenance.
        assert host._health_timer.interval() == 60_000

        # Unpausing while a QUEUED task exists immediately wakes _status_timer back to 1000ms.
        host.set_paused(False)
        assert host._idle_status_settled is False
        assert host._status_timer.isActive()
        assert host._status_timer.interval() == 1_000

        # Mark task DONE, settle status timer, then clear_finished / remove_tasks must stay settled.
        tid = next(iter(host.sched.tasks.keys()))
        st = host.sched.tasks[tid]
        st.status = DONE
        st.ended = time.time()
        host._on_task_changed(st)
        host.save_tasks(force=True)
        host._on_status_tick()
        assert not host._status_timer.isActive()

        removed = host.clear_finished()
        assert removed == 1
        assert host._idle_status_settled is True
        assert not host._status_timer.isActive()
    finally:
        host.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 2. StudioWindow switch_workspace single icon refresh, shutdown mini_pill/pip, net recovery guard
# ==============================================================================


def test_switch_workspace_coalesces_nav_icon_refresh_to_single_pass(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = _make_studio_window(tmp_path)
    try:
        orig = win._refresh_nav_icons
        calls: list[str] = []

        def _spy() -> None:
            calls.append(win._current_workspace)
            orig()

        monkeypatch.setattr(win, "_refresh_nav_icons", _spy)
        for ws in ("live", "music", "grab", "ebook", "cinema"):
            calls.clear()
            win.switch_workspace(ws)
            assert len(calls) == 1, f"switch_workspace({ws!r}) called _refresh_nav_icons {len(calls)} times"
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)


def test_studio_window_shutdown_detaches_and_destroys_mini_pill_and_pip_window(
    qapp: QApplication, tmp_path: Path
) -> None:
    win = _make_studio_window(tmp_path)
    pill = win.mini_pill
    pip = win.pip_window
    pill.show()
    pip.show()
    animate_property(pill, b"windowOpacity", 0.5, 1.0, duration=400)
    animate_property(pip, b"windowOpacity", 0.5, 1.0, duration=400)
    _flush_qt(qapp, rounds=2)

    assert win._mini_pill is pill
    assert win._pip_window is pip
    assert shiboken6.isValid(pill)
    assert shiboken6.isValid(pip)

    win.shutdown()
    assert win._mini_pill is None
    assert win._pip_window is None
    assert not pill.isVisible()
    assert not pip.isVisible()

    win.close()
    win.deleteLater()
    _flush_qt(qapp, rounds=8)

    assert not shiboken6.isValid(pill)
    assert not shiboken6.isValid(pip)


def test_net_recovery_probed_receiver_context_and_post_shutdown_destruction_safety(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.10", 443))],
    )
    win = _make_studio_window(tmp_path)
    try:
        win.host.sched.set_paused(True)
        win.host.admit_text("https://x.com/nasa/status/1900000888")
        tid = next(iter(win.host.sched.tasks.keys()))
        st = win.host.sched.tasks[tid]
        st.status = FAILED
        st.message = "connection timed out"
        win.host.sched.set_paused(False)

        retry_calls: list[list[str]] = []
        monkeypatch.setattr(win.host, "retry_tasks", lambda ids: retry_calls.append(list(ids)) or len(ids))

        # Start async worker to verify bound-method Qt receiver connection, then immediately shut down & destroy win.
        win._check_network_recovery()
        wk = win._net_recovery_worker
        assert wk is not None

        win.shutdown()
        # Direct call while _shut=True must be a no-op.
        win._on_net_recovery_probed(None, True, None)
        assert retry_calls == []

        win.close()
        win.deleteLater()
        _flush_qt(qapp, rounds=8)
        assert not shiboken6.isValid(win)

        # Direct call after C++ QWidget destruction must also return cleanly without RuntimeError.
        win._on_net_recovery_probed(None, True, None)
        assert retry_calls == []
    finally:
        wait_orphans(2000)
        _flush_qt(qapp, rounds=4)


# ==============================================================================
# 3. OmniBar paste zero cozone.engines synchronous import
# ==============================================================================


def test_omnibar_netdisk_paste_imports_zero_cozone_engines(
    qapp: QApplication, tmp_path: Path
) -> None:
    # 1. In-process AST verification: omnibar.py has zero references to cozone.engines / ...engines.
    omnibar_src = (REPO_ROOT / "cozone" / "gui" / "studio" / "omnibar.py").read_text(encoding="utf-8")
    tree = ast.parse(omnibar_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "engines" not in alias.name
        elif isinstance(node, ast.ImportFrom):
            assert "engines" not in str(node.module or "")

    # 2. Live StudioWindow OmniBar verification with existing cozone.engines* temporarily evicted.
    win = _make_studio_window(tmp_path)
    assert win.omnibar.popover is not None
    win.omnibar.popover.auto_probe = False
    saved_engines = {
        k: sys.modules.pop(k)
        for k in list(sys.modules)
        if k == "cozone.engines" or k.startswith("cozone.engines.")
    }
    try:
        win.switch_workspace("grab")
        win.omnibar.input.setText("https://pan.baidu.com/s/1abcDEFghiJKL?pwd=k7w9")
        win.omnibar._emit_analyse()
        _flush_qt(qapp, rounds=3)

        assert win.omnibar.popover.pwd_edit.text() == "k7w9"
        leaked = [
            k for k in sys.modules if k == "cozone.engines" or k.startswith("cozone.engines.")
        ]
        assert leaked == [], f"OmniBar paste imported engine modules: {leaked}"
    finally:
        sys.modules.update(saved_engines)
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 4. Player window 6 QShortcuts: WidgetWithChildrenShortcut & _guard_sc input guard
# ==============================================================================


def test_player_window_shortcuts_widget_with_children_scope_and_input_guard(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_shell = QWidget()
    parent_shell.resize(1180, 720)
    parent_f1_hits: list[int] = []
    parent_f1 = QShortcut(QKeySequence("F1"), parent_shell)
    parent_f1.setContext(Qt.WindowShortcut)
    parent_f1.activated.connect(lambda: parent_f1_hits.append(1))
    outside_input = QLineEdit(parent_shell)

    step_calls: list[int] = []
    ab_calls: list[int] = []
    bm_calls: list[int] = []
    monkeypatch.setattr(player_mod.JavdbPlayerWindow, "_step", lambda _self, d: step_calls.append(int(d)))
    monkeypatch.setattr(player_mod.JavdbPlayerWindow, "_on_ab", lambda _self: ab_calls.append(1))
    monkeypatch.setattr(player_mod.JavdbPlayerWindow, "add_bookmark", lambda _self: bm_calls.append(1))
    win = player_mod.JavdbPlayerWindow(lambda: None)

    child_edit = QLineEdit(win.panel)
    try:
        shortcuts = win.findChildren(QShortcut)
        by_seq = {sc.key().toString(): sc for sc in shortcuts}
        for expected_seq in (",", ".", "Ctrl+L", "Ctrl+B", "Ctrl+E", "F1"):
            assert expected_seq in by_seq, f"Missing QShortcut {expected_seq!r}"
            assert by_seq[expected_seq].context() == Qt.WidgetWithChildrenShortcut

        win.resize(960, 600)
        win.show()
        win.panel.show()
        child_edit.show()
        win.activateWindow()
        child_edit.setFocus()
        _flush_qt(qapp, rounds=3)
        assert QApplication.focusWidget() is child_edit

        # Typing ',' and '.' inside focused QLineEdit must enter text and NEVER step frames.
        QTest.keyClicks(child_edit, "1,2.3")
        _flush_qt(qapp, rounds=2)
        assert child_edit.text() == "1,2.3"
        assert step_calls == []

        # Even direct activated signal firing while text input is focused is blocked by _guard_sc.
        for expected_seq in (",", ".", "Ctrl+L", "Ctrl+B", "Ctrl+E", "F1"):
            by_seq[expected_seq].activated.emit()
        assert step_calls == []
        assert ab_calls == []
        assert bm_calls == []
        assert not win.help_card.isVisible()

        # When player widget itself holds focus, all 6 guarded callbacks execute normally.
        child_edit.clearFocus()
        win.player.setFocus()
        _flush_qt(qapp, rounds=2)
        by_seq[","].activated.emit()
        by_seq["."].activated.emit()
        by_seq["Ctrl+L"].activated.emit()
        by_seq["Ctrl+B"].activated.emit()
        by_seq["F1"].activated.emit()
        assert step_calls == [-1, 1]
        assert ab_calls == [1]
        assert bm_calls == [1]
        assert win.help_card.isVisible()
        win.help_card.dismiss()

        # When _closing=True, _guard_sc blocks all callbacks.
        win._closing = True
        by_seq[","].activated.emit()
        by_seq["F1"].activated.emit()
        assert step_calls == [-1, 1]
        assert not win.help_card.isVisible()
        win._closing = False

        # Reparenting inside parent_shell leaves outside_input F1 unambiguous (no WindowShortcut collision).
        win.setParent(parent_shell)
        parent_shell.show()
        win.show()
        parent_shell.activateWindow()
        outside_input.setFocus()
        _flush_qt(qapp, rounds=3)
        QTest.keyClick(outside_input, Qt.Key_F1)
        _flush_qt(qapp, rounds=2)
        assert parent_f1_hits == [1]
        assert not win.help_card.isVisible()
    finally:
        win.shutdown()
        parent_shell.close()
        parent_shell.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 5. Menu cleanup: exec_and_cleanup_menu & PortalCacheDialog aboutToHide -> deleteLater
# ==============================================================================


def test_menu_exec_sites_replaced_and_portal_cache_popup_deletes_on_hide(
    qapp: QApplication, tmp_path: Path
) -> None:
    for mod in (netdisk_search_widget, netdisk_sources_dialog, search_history_bar):
        src = Path(mod.__file__).read_text(encoding="utf-8")
        assert "menu.exec(" not in src, f"Bare menu.exec( remaining in {mod.__name__}"
        assert "exec_and_cleanup_menu(" in src

    class _StubCacheMgr:
        def __init__(self, root: Path, sample_task: db_cache_manager.PortalCacheTask) -> None:
            self._settings = db_cache_manager.PortalCacheSettings(output_dir=str(root))
            self._tasks = {sample_task.task_id: sample_task}

        def get_settings(self):
            return self._settings

        def effective_output_dir(self, custom_dir: str = "") -> Path:
            return Path(custom_dir) if custom_dir else Path(self._settings.output_dir)

        def list_tasks(self, **_kw):
            return list(self._tasks.values())

        def get_task(self, tid: str):
            return self._tasks.get(tid)

        def active_count(self) -> int:
            return 0

        def add_listener(self, _cb):
            return lambda: None

    task = db_cache_manager.PortalCacheTask(
        task_id="vhub:demo_src:vid-1",
        section_key="vhub",
        source_key="demo_src",
        item_id="vid-1",
        title="离线菜单测试样本",
        kind="video",
        status="paused",
        done_units=1,
        total_units=10,
        created_at=100.0,
        updated_at=200.0,
    )
    mgr = _StubCacheMgr(tmp_path / "p_dl", task)
    dlg = db_cache_drawer.PortalCacheDialog(manager=mgr)
    try:
        dlg.resize(860, 560)
        dlg.show()
        dlg.refresh_now()
        _flush_qt(qapp, rounds=3)

        row = dlg._row_widgets[task.task_id]
        dlg._on_row_context_menu(row, QPoint(8, 8), task.task_id)
        menu = dlg._ctx_menu
        assert isinstance(menu, QMenu)
        assert shiboken6.isValid(menu)

        menu.hide()
        _flush_qt(qapp, rounds=6)
        assert dlg._ctx_menu is None
        assert not shiboken6.isValid(menu)
    finally:
        dlg.shutdown()
        dlg.close()
        dlg.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 6. ship.ps1 single UTF-8 BOM + PS 5.1 NativeCommandError guard & check.ps1 stderr probe
# ==============================================================================


def test_ship_ps1_and_check_ps1_single_bom_and_ps51_native_stderr_guards(tmp_path: Path) -> None:
    ship_path = REPO_ROOT / "ship.ps1"
    check_path = REPO_ROOT / "check.ps1"

    ship_raw = ship_path.read_bytes()
    assert ship_raw.startswith(b"\xef\xbb\xbf"), "ship.ps1 must start with a UTF-8 BOM"
    assert not ship_raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), "ship.ps1 must not have a double UTF-8 BOM"
    ship_text = ship_raw.decode("utf-8-sig")
    assert "$ErrorActionPreference = 'Continue'" in ship_text
    assert "$ErrorActionPreference = $prevEap" in ship_text

    check_raw = check_path.read_bytes()
    assert check_raw.startswith(b"\xef\xbb\xbf"), "check.ps1 must start with a UTF-8 BOM"
    assert not check_raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), "check.ps1 must not have a double UTF-8 BOM"
    check_text = check_raw.decode("utf-8-sig")
    assert "$ErrorActionPreference = 'Continue'" in check_text
    assert "$ErrorActionPreference = $prevEap" in check_text

    ps_exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if ps_exe is None:
        pytest.skip("Windows PowerShell is unavailable")

    # 1. Verify PowerShell 5.1 AST parser reports 0 syntax errors on both ship.ps1 and check.ps1.
    parse_cmd = (
        "$errs = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{ship_path}', [ref]$null, [ref]$errs); "
        "if ($errs.Count -gt 0) { throw ($errs | Out-String) }; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{check_path}', [ref]$null, [ref]$errs); "
        "if ($errs.Count -gt 0) { throw ($errs | Out-String) }"
    )
    parsed = subprocess.run(
        [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", parse_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    assert parsed.returncode == 0, f"PowerShell syntax check failed:\n{parsed.stdout}\n{parsed.stderr}"

    # 2. Run check.ps1 against a fake python probe that writes to stderr and exits 1:
    # must NOT throw PS5.1 NativeCommandError (exit 1), and must exit cleanly with code 2.
    fake_py = tmp_path / "fake_bad_python.cmd"
    fake_py.write_text("@echo off\r\necho ModuleNotFoundError: No module named 'PySide6' 1>&2\r\nexit /b 1\r\n", encoding="utf-8")
    probe_proc = subprocess.run(
        [
            ps_exe,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(check_path),
            "-Python",
            str(fake_py),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    assert probe_proc.returncode == 2, (
        f"Expected exit code 2 from check.ps1 on incomplete Python env, got {probe_proc.returncode}:\n"
        f"STDOUT:\n{probe_proc.stdout}\nSTDERR:\n{probe_proc.stderr}"
    )
    assert "NativeCommandError" not in probe_proc.stderr
    assert "Python 环境不完整" in probe_proc.stdout


# ==============================================================================
# 7. Version 1.8.0 consistency across package, Inno Setup .iss, and release_gate
# ==============================================================================


def test_version_1_8_0_consistency_across_package_iss_and_release_gate() -> None:
    assert cozone.__version__ == "1.10.0"
    slug = cozone.__version__.replace(".", "")
    assert slug == "1100"

    iss_path = REPO_ROOT / "tools" / "COZONE.iss"
    iss_raw = iss_path.read_bytes()
    assert iss_raw.startswith(b"\xef\xbb\xbf")
    assert not iss_raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf")
    assert b"\r\n" not in iss_raw
    assert '#define CozoneVersion "1.10.0"' in iss_raw.decode("utf-8-sig")

    res = release_gate.verify_repo_docs(REPO_ROOT, "1.10.0")
    assert res["version"] == "1.10.0"
    assert res["external_test_doc"] == "v1100-external-test.md"
    assert res["broken_links"] == 0
    assert res["forbidden_disclosure_hits"] == 0
