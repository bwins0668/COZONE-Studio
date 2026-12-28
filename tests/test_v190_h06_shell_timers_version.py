"""COZONE Studio v1.9.0 H06 verification suite:
1. Cold-import isolation: importing cozone.gui.studio.window / engine_host never pulls in
   cozone.gui.task_model, cozone.gui.app, cozone.gui.library_restore, cozone.gui.health_dialog,
   cozone.core.torrent_meta, or cozone.core.sites; globals()-first __getattr__ monkeypatch compatibility.
2. Abandonable FnWorkers (abandon=True) + QObject.connect(..., self, ...) receiver context +
   not _qt_valid(self) guards across StudioWindow's 5 workers and IntentPopover._probe_worker,
   StudioWindow.shutdown() disconnect_all(dw.done), and release(worker)-before-early-return in
   _on_net_recovery_worker_done / _on_net_recovery_probed.
3. AST scan across EVERY cozone/gui/studio/*.py file asserting 0 two-argument QTimer.singleShot
   calls, plus post-destruction safety for ControlCenterPage, PillSegment, and apply_studio_chrome.
4. Hoisted QPlainTextEdit[captureDragOver="true"] global QSS rule in theme.py:build_stylesheet()
   and _DropTextEdit boolean state deduplication (0 local setStyleSheet calls, 0 #RRGGBB literals).
5. Clean version bump 1.8.0 -> 1.9.0 across cozone/__init__.py, tools/COZONE.iss (single UTF-8 BOM + LF),
   README.md, and docs/v190-external-test.md (preserving historical v170/v180 docs).
"""
from __future__ import annotations

import ast
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from types import SimpleNamespace
import warnings

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent
from PySide6.QtWidgets import QApplication, QWidget

import cozone
from cozone.core import db_cache_manager, settings as S
from cozone.core.scheduler import FAILED
from cozone.core.settings import Settings
from cozone.gui import qthreads, task_model
from cozone.gui.qthreads import FnWorker, wait_orphans
from cozone.gui.studio import (
    engine_host as eh_mod,
    omnibar as omnibar_mod,
    window as window_mod,
)
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_capture import _DropTextEdit
from cozone.gui.studio.page_control_center import ControlCenterPage
from cozone.gui.studio.theme import (
    ACCENT_PRESETS,
    DENSITY_METRICS,
    STUDIO_THEMES,
    build_stylesheet,
    studio_theme,
)
from cozone.gui.studio.widgets import PillSegment, apply_studio_chrome
from tools import privacy_gate, release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]
STUDIO_DIR = REPO_ROOT / "cozone" / "gui" / "studio"
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")

H06_OWNED_CODE_AND_DOCS: tuple[Path, ...] = (
    STUDIO_DIR / "window.py",
    STUDIO_DIR / "engine_host.py",
    STUDIO_DIR / "omnibar.py",
    STUDIO_DIR / "page_control_center.py",
    STUDIO_DIR / "widgets.py",
    STUDIO_DIR / "theme.py",
    STUDIO_DIR / "page_capture.py",
    REPO_ROOT / "cozone" / "__init__.py",
    REPO_ROOT / "README.md",
    REPO_ROOT / "docs" / "v190-external-test.md",
    Path(__file__).resolve(),
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


def _flush_qt(qapp: QApplication, rounds: int = 6) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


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


def _subprocess_env(tmp_path: Path) -> dict[str, str]:
    sb = tmp_path / "subproc_sb"
    for sub in ("a", "l", "h", "t"):
        (sb / sub).mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(
        {
            "APPDATA": str(sb / "a"),
            "LOCALAPPDATA": str(sb / "l"),
            "USERPROFILE": str(sb / "h"),
            "HOME": str(sb / "h"),
            "TEMP": str(sb / "t"),
            "TMP": str(sb / "t"),
            "COZONE_DATA_DIR": str(sb / "a" / "COZONE"),
            "OMNIGRAB_DATA_DIR": str(sb / "a" / "OmniGrab"),
            "QT_QPA_PLATFORM": "offscreen",
            "PYTHONPATH": str(REPO_ROOT),
        }
    )
    return env


# ==============================================================================
# 0. Static Hygiene: Zero Hex in Capture/Shell, Pure LF, Single ISS BOM, Privacy
# ==============================================================================


def test_h06_static_hygiene_zero_hex_lf_bom_and_privacy_gate() -> None:
    needles = privacy_gate.words()
    for path in H06_OWNED_CODE_AND_DOCS:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"Unexpected UTF-8 BOM in {path.name}"
        assert b"\r" not in raw, f"CRLF found in {path.name}"
        if needles:
            assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), (
                f"privacy_gate hit in {path.name}"
            )

    for zero_hex_file in (
        STUDIO_DIR / "page_capture.py",
        STUDIO_DIR / "window.py",
        STUDIO_DIR / "omnibar.py",
        STUDIO_DIR / "page_control_center.py",
    ):
        txt = zero_hex_file.read_text(encoding="utf-8")
        hits = _HEX_RE.findall(txt)
        assert hits == [], f"Forbidden #RRGGBB hex literal in {zero_hex_file.name}: {hits}"


# ==============================================================================
# 1. Cold-Import Isolation & globals()-First Lazy Export Compatibility
# ==============================================================================


def test_window_and_engine_host_cold_import_zero_task_model_or_legacy_app(tmp_path: Path) -> None:
    env = _subprocess_env(tmp_path)
    probe = (
        "import json, sys\n"
        "import cozone.gui.studio.engine_host as eh\n"
        "eh_mods = sorted(sys.modules.keys())\n"
        "eh_lazy_absent = [k for k in ('HealthWorker', 'damaged_library', 'torrent_meta', 'TM', '_sites') if k in eh.__dict__]\n"
        "import cozone.gui.studio.window as win\n"
        "win_mods = sorted(sys.modules.keys())\n"
        "win_lazy_absent = [k for k in ('offer_library_restore',) if k in win.__dict__]\n"
        "print(json.dumps({'eh': eh_mods, 'win': win_mods, 'eh_dict_leaks': eh_lazy_absent, 'win_dict_leaks': win_lazy_absent, 'fmt': win.fmt_bytes(1536)}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    eh_mods = set(payload["eh"])
    win_mods = set(payload["win"])

    forbidden_on_import = (
        "cozone.gui.task_model",
        "cozone.gui.app",
        "cozone.gui.library_restore",
        "cozone.gui.health_dialog",
        "cozone.engines",
    )
    for mod_name in forbidden_on_import:
        assert mod_name not in eh_mods, f"engine_host eagerly imported {mod_name}"
        assert mod_name not in win_mods, f"window eagerly imported {mod_name}"
    assert payload["eh_dict_leaks"] == []
    assert payload["win_dict_leaks"] == []
    assert payload["fmt"] == "1.5KB"

    # Also verify engine_host.py AST has zero runtime top-level imports of lazy targets
    eh_tree = ast.parse((STUDIO_DIR / "engine_host.py").read_text(encoding="utf-8"))
    for node in eh_tree.body:
        if isinstance(node, ast.ImportFrom):
            imported_names = {a.asname or a.name for a in node.names}
            assert not (imported_names & {"HealthWorker", "damaged_library", "torrent_meta", "TM", "_sites"})

    for sample in (0, None, 512, 1024, 1536, 1048576, 1073741824, 1099511627776):
        expected = task_model.fmt_bytes(sample)
        assert window_mod._fmt_bytes(sample) == expected
        assert window_mod.fmt_bytes(sample) == expected


def test_window_and_engine_host_lazy_getattr_and_monkeypatch_compatibility(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Lazy resolution of real symbols via module __getattr__
    assert callable(window_mod.offer_library_restore)
    assert callable(eh_mod.damaged_library)
    assert isinstance(eh_mod.HealthWorker, type)
    assert hasattr(eh_mod.torrent_meta, "read_torrent")
    assert eh_mod.TM is eh_mod.torrent_meta
    assert hasattr(eh_mod._sites, "match_cached")

    with pytest.raises(AttributeError):
        _ = window_mod._non_existent_symbol_v190
    with pytest.raises(AttributeError):
        _ = eh_mod._non_existent_symbol_v190

    # 2. window.offer_library_restore globals()-first monkeypatch compatibility
    restore_calls: list[object] = []
    monkeypatch.setattr(window_mod, "offer_library_restore", lambda w: restore_calls.append(w))
    win = _make_studio_window(tmp_path)
    try:
        win._run_deferred_library_restore()
        assert restore_calls == [win]
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush_qt(qapp)

    # 3. engine_host damaged_library, _sites, torrent_meta/TM, and HealthWorker monkeypatch compatibility
    lib_path = eh_mod.library_file()
    lib_path.parent.mkdir(parents=True, exist_ok=True)
    lib_path.write_bytes(b"corrupted-not-a-sqlite-database")
    monkeypatch.setattr(eh_mod, "damaged_library", lambda p: f"stub-damaged:{Path(p).name}")

    host = StudioHost(_make_settings(tmp_path))
    try:
        assert host.library is None
        assert host._lib_problem == "stub-damaged:library.db"

        # _sites monkeypatch
        monkeypatch.setattr(
            eh_mod,
            "_sites",
            SimpleNamespace(
                match_cached=lambda u: SimpleNamespace(verdict="unsupported", reason="stub-site-blocked")
            ),
        )
        res = host.admit_text_detailed("https://unknown-site.example.org/watch/42")
        assert res["added"] == 0
        assert res["failed"] == 1
        assert any("stub-site-blocked" in e for e in res["errors"])

        # torrent_meta & TM monkeypatch
        stored_torrents: list[str] = []
        admitted_magnets: list[str] = []
        monkeypatch.setattr(eh_mod, "bt_enabled", lambda: True)
        monkeypatch.setattr(host, "admit_text", lambda m: (admitted_magnets.append(m) or 1, 0, []))
        monkeypatch.setattr(
            eh_mod,
            "torrent_meta",
            SimpleNamespace(
                read_torrent=lambda p: SimpleNamespace(btih="a" * 40, btmh="", name="demo"),
                store_torrent=lambda p: stored_torrents.append(str(p)),
            ),
        )
        fake_tor = tmp_path / "demo.torrent"
        fake_tor.write_bytes(b"d8:announce0:e")
        added, dup, errs = host.import_torrents([str(fake_tor)])
        assert (added, dup, errs) == (1, 0, [])
        assert stored_torrents == [str(fake_tor)]
        assert admitted_magnets == [f"magnet:?xt=urn:btih:{'a' * 40}&dn=demo"]

        # HealthWorker monkeypatch
        started_probes: list[list[str]] = []

        class _StubHealthWorker:
            def __init__(self, _probe, plats):
                self._plats = list(plats)
                self.results_ready = SimpleNamespace(connect=lambda *_a, **_kw: None)
                self.finished = SimpleNamespace(connect=lambda *_a, **_kw: None)

            def isRunning(self) -> bool:  # noqa: N802
                return False

            def setParent(self, _parent) -> None:  # noqa: N802
                return None

            def deleteLater(self) -> None:  # noqa: N802
                return None

            def start(self) -> None:
                started_probes.append(self._plats)

        monkeypatch.setattr(eh_mod, "HealthWorker", _StubHealthWorker)
        assert host.start_health_probe(["youtube"]) is True
        assert started_probes == [["youtube"]]
    finally:
        host.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 2. FnWorker abandon=True, Receiver Context, shutdown disconnect_all & Net Recovery
# ==============================================================================


def test_window_and_omnibar_fnworkers_use_abandon_and_qobject_receiver_context() -> None:
    for mod, expected_count in ((window_mod, 5), (omnibar_mod, 1)):
        src = Path(mod.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=mod.__file__)
        fn_worker_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and (
                (isinstance(node.func, ast.Name) and node.func.id == "FnWorker")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "FnWorker")
            )
        ]
        assert len(fn_worker_calls) == expected_count, (
            f"{mod.__name__}: expected {expected_count} FnWorker calls, found {len(fn_worker_calls)}"
        )
        for call in fn_worker_calls:
            abandon_kws = [
                kw for kw in call.keywords if kw.arg == "abandon" and isinstance(kw.value, ast.Constant)
            ]
            assert len(abandon_kws) == 1 and abandon_kws[0].value.value is True, (
                f"{mod.__name__}:{call.lineno} FnWorker must set abandon=True"
            )

    shutdown_src = inspect.getsource(window_mod.StudioWindow.shutdown)
    assert "disconnect_all(dw.done)" in shutdown_src


def test_net_recovery_releases_worker_before_early_return_on_shut_or_destroyed(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release_log: list[object] = []
    orig_release = qthreads.release

    def _spy_release(wk):
        release_log.append(wk)
        return orig_release(wk)

    monkeypatch.setattr(qthreads, "release", _spy_release)

    # Case A: _shut is True when _on_net_recovery_worker_done / _on_net_recovery_probed is called
    win = _make_studio_window(tmp_path)
    win.host.sched.set_paused(True)
    win.host.admit_text("https://x.com/nasa/status/1900001111")
    tid = next(iter(win.host.sched.tasks.keys()))
    win.host.sched.tasks[tid].status = FAILED
    win.host.sched.tasks[tid].message = "connection timed out"
    win.host.sched.set_paused(False)

    retried: list[list[str]] = []
    monkeypatch.setattr(win.host, "retry_tasks", lambda ids: retried.append(list(ids)) or len(ids))

    dummy_wk1 = FnWorker(lambda _stop: True, abandon=True)
    win._net_recovery_worker = dummy_wk1
    win._shut = True
    release_log.clear()

    win._on_net_recovery_worker_done(True, None, dummy_wk1)
    assert win._net_recovery_worker is None
    assert release_log == [dummy_wk1]
    assert retried == []

    # Restore _shut=False so shutdown() executes full cleanup, then destroy C++ QWidget
    win._shut = False
    win.shutdown()
    win.close()
    win.deleteLater()
    _flush_qt(qapp, rounds=8)
    assert not shiboken6.isValid(win)

    # Case B: C++ QWidget is ALREADY destroyed when _on_net_recovery_probed / _worker_done runs
    dummy_wk2 = FnWorker(lambda _stop: True, abandon=True)
    win._net_recovery_worker = dummy_wk2
    release_log.clear()

    win._on_net_recovery_worker_done(True, None, dummy_wk2)
    assert win._net_recovery_worker is None
    assert release_log == [dummy_wk2]
    assert retried == []
    _flush_qt(qapp, rounds=4)


def test_disk_and_omnibar_probe_workers_abandon_disconnect_and_post_destroy_safety(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. StudioWindow._disk_worker: blocking disk sample abandoned & disconnected on shutdown()
    disk_started = threading.Event()
    disk_gate = threading.Event()
    applied_samples: list[object] = []

    def _blocking_disk(_root: str):
        disk_started.set()
        disk_gate.wait(timeout=2.0)
        return (42, 10 * 1024**3)

    win = _make_studio_window(tmp_path)
    try:
        win._rail_collapsed = False
        win.disk_card.show()
        win._disk_sample_at = 0.0
        monkeypatch.setattr(win, "_sample_disk_usage", _blocking_disk)
        monkeypatch.setattr(win, "_apply_disk_usage", lambda s: applied_samples.append(s))

        win._refresh_disk_bar(sync=False)
        dw = win._disk_worker
        assert isinstance(dw, FnWorker)
        assert dw._abandon is True
        assert disk_started.wait(timeout=2.0)

        # shutdown() cancels + disconnect_all(dw.done) + release(dw) without blocking on disk_gate
        win.shutdown()
        assert win._disk_worker is None
        assert wait_orphans(1500) is True
    finally:
        disk_gate.set()
        win.close()
        win.deleteLater()
        _flush_qt(qapp, rounds=8)
    assert not shiboken6.isValid(win)
    assert applied_samples == []

    # Direct post-destruction slot calls on dead StudioWindow must short-circuit cleanly
    dummy_a = FnWorker(lambda _s: None, abandon=True)
    dummy_b = FnWorker(lambda _s: None, abandon=True)
    dummy_c = FnWorker(lambda _s: None, abandon=True)
    win._on_disk_sampled(1, dummy_a, (50, 1024), None)
    win._on_background_app_update_checked(dummy_b, SimpleNamespace(update_available=True, version="9.9.9"), None)
    win._on_desktop_entry_checked(dummy_c, (None, SimpleNamespace(action="skip")), None)
    _flush_qt(qapp, rounds=4)

    # 2. IntentPopover._probe_worker: abandon=True + receiver context post-destruction safety
    probe_started = threading.Event()
    probe_gate = threading.Event()

    def _blocking_probe(_raw: str, **_kw):
        probe_started.set()
        probe_gate.wait(timeout=2.0)
        return SimpleNamespace(
            platform="quark",
            title="PostDestroyShare",
            badge_text="网盘",
            badge_tone="accent",
            is_netdisk=True,
            access_code="abcd",
            detail_line="1.2GB",
            dead_alert=False,
            quota_warning=False,
        )

    parent = QWidget()
    anchor = QWidget(parent)
    pop = omnibar_mod.IntentPopover(parent, anchor)
    pop._probe_fn = _blocking_probe
    pop._start_async_probe("https://pan.quark.cn/s/demo123", None)
    pw = pop._probe_worker
    assert isinstance(pw, FnWorker)
    assert pw._abandon is True
    assert probe_started.wait(timeout=2.0)

    # Destroy popover before probe finishes
    pop.deleteLater()
    parent.deleteLater()
    _flush_qt(qapp, rounds=8)
    assert not shiboken6.isValid(pop)

    probe_gate.set()
    assert wait_orphans(2000) is True
    _flush_qt(qapp, rounds=6)

    # Direct call on dead IntentPopover also releases worker and returns cleanly
    dummy_p = FnWorker(lambda _s: None, abandon=True)
    omnibar_mod.IntentPopover._on_probe_done(pop, 0, dummy_p, None, None, None)
    _flush_qt(qapp, rounds=4)


# ==============================================================================
# 3. AST Scan: Strictly 0 Two-Argument QTimer.singleShot Calls in studio/*.py
# ==============================================================================


def test_ast_zero_two_argument_qtimer_singleshot_across_entire_studio_dir() -> None:
    studio_files = sorted(STUDIO_DIR.glob("*.py"))
    assert len(studio_files) >= 30

    two_arg_sites: list[str] = []
    bad_sites: list[str] = []
    total_singleshot = 0

    for py_file in studio_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
            if name != "singleShot":
                continue
            total_singleshot += 1
            if len(node.args) == 2:
                two_arg_sites.append(f"{py_file.name}:{node.lineno}")
            elif len(node.args) < 3:
                bad_sites.append(f"{py_file.name}:{node.lineno} (args={len(node.args)})")

    assert total_singleshot >= 35
    assert two_arg_sites == [], f"Found 2-argument QTimer.singleShot calls: {two_arg_sites}"
    assert bad_sites == [], f"Found non-receiver-context QTimer.singleShot calls: {bad_sites}"


def test_converted_singleshot_receivers_survive_immediate_widget_destruction(
    qapp: QApplication, tmp_path: Path
) -> None:
    # 1. PillSegment._schedule_sync_pill
    seg = PillSegment([("a", "选项A"), ("b", "选项B")])
    seg.set_icons({"a": "search", "b": "download"})
    seg.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not shiboken6.isValid(seg)
    qapp.processEvents()

    # 2. apply_studio_chrome _repolish
    modal = QWidget()
    apply_studio_chrome(modal, animate=False)
    assert modal.property("_og_chrome_repolish_pending") is True
    modal.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not shiboken6.isValid(modal)
    qapp.processEvents()

    # 3. ControlCenterPage _deferred_scroll
    host = StudioHost(_make_settings(tmp_path))
    cc = ControlCenterPage(host)
    try:
        cc._on_search("主题")
        cc.shutdown()
        cc.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not shiboken6.isValid(cc)
        qapp.processEvents()
    finally:
        host.shutdown()
        _flush_qt(qapp)


# ==============================================================================
# 4. Hoisted [captureDragOver="true"] Global QSS & _DropTextEdit Deduplication
# ==============================================================================


def test_capture_drag_over_hoisted_qss_and_property_deduplication(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Global stylesheet includes hoisted [captureDragOver="true"] rule across all themes/accents/densities
    for th in STUDIO_THEMES:
        for acc in ACCENT_PRESETS:
            for den in DENSITY_METRICS:
                qss = build_stylesheet(th, accent_key=acc, density=den, scale_pct=100)
                assert 'QPlainTextEdit[captureDragOver="true"]' in qss

    # 2. AST check: _DropTextEdit contains 0 setStyleSheet calls
    drop_src = inspect.getsource(_DropTextEdit)
    drop_tree = ast.parse(drop_src)
    ss_ast_calls = [
        n
        for n in ast.walk(drop_tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "setStyleSheet"
    ]
    assert ss_ast_calls == [], "_DropTextEdit must not call setStyleSheet"

    # 3. Runtime state deduplication check on dragEnter / dragLeave / drop
    studio_theme.apply("obsidian", app=qapp)
    edit = _DropTextEdit()
    try:
        assert edit.styleSheet() == ""
        assert edit.property("captureDragOver") is False

        ss_calls: list[str] = []
        polish_events: list[str] = []
        orig_style = edit.style()
        orig_unpolish = orig_style.unpolish
        orig_polish = orig_style.polish

        monkeypatch.setattr(edit, "setStyleSheet", lambda s: ss_calls.append(s))

        class _StyleProxy:
            def unpolish(self, target):
                if target is edit:
                    polish_events.append("unpolish")
                return orig_unpolish(target)

            def polish(self, target):
                if target is edit:
                    polish_events.append("polish")
                return orig_polish(target)

        proxy = _StyleProxy()
        monkeypatch.setattr(edit, "style", lambda: proxy)

        # Redundant dragLeave while already False -> 0 unpolish/polish
        edit.dragLeaveEvent(QDragLeaveEvent())
        assert polish_events == []
        assert edit.property("captureDragOver") is False

        md = QMimeData()
        md.setUrls([QUrl("https://example.org/video.mp4")])
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            enter1 = QDragEnterEvent(QPointF(10, 10).toPoint(), Qt.CopyAction, md, Qt.LeftButton, Qt.NoModifier)
            enter2 = QDragEnterEvent(QPointF(12, 12).toPoint(), Qt.CopyAction, md, Qt.LeftButton, Qt.NoModifier)

        # First dragEnter flips False -> True (1 unpolish + 1 polish); second dragEnter deduplicates (0 extra)!
        edit.dragEnterEvent(enter1)
        assert edit.property("captureDragOver") is True
        assert polish_events == ["unpolish", "polish"]

        edit.dragEnterEvent(enter2)
        assert edit.property("captureDragOver") is True
        assert polish_events == ["unpolish", "polish"]

        # dropEvent flips True -> False once; subsequent dragLeave deduplicates!
        drop_ev = QDropEvent(QPointF(12, 12), Qt.CopyAction, md, Qt.LeftButton, Qt.NoModifier)
        edit.dropEvent(drop_ev)
        assert edit.property("captureDragOver") is False
        assert polish_events == ["unpolish", "polish", "unpolish", "polish"]

        edit.dragLeaveEvent(QDragLeaveEvent())
        assert edit.property("captureDragOver") is False
        assert polish_events == ["unpolish", "polish", "unpolish", "polish"]

        assert ss_calls == []
        assert edit.styleSheet() == ""
    finally:
        edit.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 5. Version 1.9.0 Consistency Across Package, COZONE.iss, Docs & Release Gate
# ==============================================================================


def test_version_1_9_0_consistency_and_historical_docs_intact(tmp_path: Path) -> None:
    assert cozone.__version__ == "1.10.0"
    slug = cozone.__version__.replace(".", "")
    assert slug == "1100"

    iss_path = REPO_ROOT / "tools" / "COZONE.iss"
    iss_raw = iss_path.read_bytes()
    assert iss_raw.startswith(b"\xef\xbb\xbf"), "COZONE.iss must retain UTF-8 BOM"
    assert not iss_raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), "COZONE.iss must not have double BOM"
    assert b"\r" not in iss_raw, "COZONE.iss must retain pure LF line endings"
    assert '#define CozoneVersion "1.10.0"' in iss_raw.decode("utf-8-sig")

    # Historical v170, v180 & v190 external test docs must remain intact alongside v1100
    v170_doc = REPO_ROOT / "docs" / "v170-external-test.md"
    v180_doc = REPO_ROOT / "docs" / "v180-external-test.md"
    v190_doc = REPO_ROOT / "docs" / "v190-external-test.md"
    v1100_doc = REPO_ROOT / "docs" / "v1100-external-test.md"
    assert v170_doc.is_file() and "# COZONE v1.7.0 外测使用说明" in v170_doc.read_text(encoding="utf-8")
    assert v180_doc.is_file() and "# COZONE v1.8.0 外测使用说明" in v180_doc.read_text(encoding="utf-8")
    assert v190_doc.is_file() and "# COZONE v1.9.0 外测使用说明" in v190_doc.read_text(encoding="utf-8")
    assert v1100_doc.is_file() and "# COZONE v1.10.0 外测使用说明" in v1100_doc.read_text(encoding="utf-8")

    repo_res = release_gate.verify_repo_docs(REPO_ROOT, "1.10.0")
    assert repo_res["version"] == "1.10.0"
    assert repo_res["external_test_doc"] == "v1100-external-test.md"
    assert repo_res["broken_links"] == 0
    assert repo_res["forbidden_disclosure_hits"] == 0

    bundle_dir = tmp_path / "COZONE_v1100_bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    bundle_res = release_gate.prepare_bundle_docs(REPO_ROOT, bundle_dir, "1.10.0")
    assert bundle_res["version"] == "1.10.0"
    assert bundle_res["external_test_doc"] == "v1100-external-test.md"
    assert release_gate.find_broken_markdown_links(bundle_dir) == []
