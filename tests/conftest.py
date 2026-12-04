"""Shared pytest set-up for the COZONE test-suite.

* puts the project root on ``sys.path`` so ``import cozone`` works from any cwd
* forces ``QT_QPA_PLATFORM=offscreen`` (no window ever pops up)
* redirects ``%APPDATA%`` to a per-session temp dir *before* ``cozone.core.settings`` can be
  imported, so no test ever reads or writes the real ``%APPDATA%\\COZONE`` (settings.json,
  tasks.json, subscriptions.json, logs, extractors ...)
* v0.13: and ``%USERPROFILE%`` to a per-session temp profile (``SESSION_HOME``): Qt resolves its known folders from it
  (QtWebEngine profiles and caches, GPU shader caches), ``Path.home()`` too (the default download dir); every child
  process the tests start inherits it.  A child interpreter checks Qt's locations at the start and at the end of each
  test process's session (:func:`home_problems`)
* v0.18: ``%LOCALAPPDATA%`` is also inside SESSION_HOME, including every child process. The original location is kept
  solely for the short test/artifact root, so runtime caches can never read the user's real local application data.
* ``--network`` enables the tests marked ``@pytest.mark.network`` (skipped by default)
* short temp dirs under ``%LOCALAPPDATA%\\Temp\\og\\pytest_*`` (long paths are disabled on the
  machine this suite was written on, so the usual deep ``tmp_path`` is avoided for downloads)
* pytest-xdist: ``pytest tests`` runs ``og_numprocesses`` (pytest.ini) workers with one work unit per module
  / per :data:`XDIST_GROUPS` group, slowest first; every worker has its own %APPDATA% / temp dirs (worker id in
  the name); ``-n 0`` = serial
* after every test, :func:`quiesce_leaked_windows` stops the timers and probe threads of MainWindows that
  earlier tests left alive (the root cause of the old test_health flake)
* v0.11: every test runs behind a registry *write* guard (:func:`registry_guard`): the write functions of the real
  ``winreg`` module raise :class:`RegistryWriteBlocked` and the test fails, reads keep working; a test that
  really has to write opts in with ``@pytest.mark.allow_registry_write``
* v0.11: and behind a network guard (:func:`network_guard`): outside the network / network_dry / frozen tests,
  DNS lookups of real names and connections off this machine are refused and fail the test (this process only)
* v0.14: ``OG_BT_LOOPBACK=1`` for the whole session and every child process (BitTorrent on 127.0.0.1 only, the
  production rule of engines/bt_session); ``tests/native_deps.py`` has the skip markers for libtorrent / deno + ejs
* v0.16: the in-process GUI tests run on the application as the app starts it: ``gui.theme.bootstrap`` (Fusion,
  palette, the generated style sheet, the font, the wheel guard) right after ``tests.qt_helpers.qapp`` made or reset
  the shared QApplication (``OG_TEST_BOOTSTRAP=0`` turns it off; skipped, with the reset, while the application still
  looks as the last bootstrap left it); and a Qt 「Could not parse」 style sheet warning fails the test that caused it
  (:func:`qt_style_sheet_guard`)
* v0.16: once a QApplication exists, the garbage collector runs only between tests, on the main thread
  (:func:`pytest_runtest_teardown`)
"""
from __future__ import annotations

import gc
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

pytest_plugins = ["tests.tools.validation_evidence"]

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

GUI_SCRIPTS = Path(__file__).resolve().parent / "gui_scripts"

# v0.26.2 deliberately retires the user-removed built-in BT feature. Exact files
# are excluded before import; this is neither a setup skip nor a passing result.
# The canonical baseline hashes/test names and replacement coverage are recorded
# in retired-bt-manifest.json. Mixed HTTP/Qt/web/contracts remain in collection.
RETIRED_BT_TEST_FILES = (
    'tests/test_bt_engine.py',
    'tests/test_bt_local.py',
    'tests/test_bt_loopback_guard.py',
    'tests/test_bt_metadata_selection.py',
    'tests/test_bt_safety.py',
    'tests/test_bt_storage.py',
    'tests/test_bt_swarm_local.py',
    'tests/test_prefix_dlg_bt.py',
    'tests/test_gui_v014_exit.py',
    'tests/test_v014_e2e_bt.py',
    'tests/test_v014_e2e_bt_gate.py',
    'tests/test_v014_e2e_bt_stop.py',
    'tests/test_v014_review_bt.py',
    'tests/test_v022_tracker_integrity.py',
    'tests/test_v025_bandwidth_bt.py',
    'tests/test_v026_resource_admission.py',
    'tests/test_v026_resource_bt.py',
    'tests/test_v026_resource_workflow.py',
)
collect_ignore = [path.removeprefix("tests/") for path in RETIRED_BT_TEST_FILES]

# Every engine honours TaskOptions.dry_run (v0.6): test_e2e_network.py (--network-dry) and
# test_frozen_smoke.py fail on any file written or a missing ``dry_run`` flag.  Set to False to only
# print a NOTE while an engine is being worked on.  (Exposed through the ``dry_run_strict`` fixture.)
DRY_RUN_STRICT = True

# ---------------------------------------------------------------- environment, at import time
# conftest.py is imported before any test module, i.e. before cozone.core.settings.
os.environ["QT_QPA_PLATFORM"] = "offscreen"
# v0.9 core/visitor.py: no anonymous visitor identity is loaded or saved unless a test turns it on itself
# (monkeypatch.setenv("OG_VISITOR", "1") + its own APPDATA), so one test's cookies never leak into another's
os.environ.setdefault("OG_VISITOR", "0")
# v0.10: a logged-in 小红书 profile is listed in a hidden browser; tests use fakes (or start one themselves)
os.environ.setdefault("OG_XHS_BROWSER", "0")
# v0.64: background intent probes only run automatically when opted in or stubbed in offline tests
os.environ.setdefault("OG_INTENT_PROBE", "0")
_REAL_APPDATA = os.environ.get("APPDATA")
_ORIGINAL_LOCALAPPDATA = os.environ.get("OG_TEST_ORIGINAL_LOCALAPPDATA") or os.environ.get("LOCALAPPDATA")
if _ORIGINAL_LOCALAPPDATA:
    os.environ["OG_TEST_ORIGINAL_LOCALAPPDATA"] = _ORIGINAL_LOCALAPPDATA


def _short_tmp_root() -> Path:
    base = _ORIGINAL_LOCALAPPDATA
    root = Path(base) / "Temp" / "og" if base else Path(tempfile.gettempdir()) / "og"
    root.mkdir(parents=True, exist_ok=True)
    return root


OG_TMP_ROOT = _short_tmp_root()
# pytest-xdist: every worker process imports this conftest itself (PYTEST_XDIST_WORKER = "gw0", "gw1" ... is set
# before), so each worker gets its own session %APPDATA% -- and with it its own settings / tasks / logs and its own
# QLocalServer name (gui/app.py instance_name() hashes app_dir()).  The worker id is part of every temp-dir name so
# a leftover can be traced back to the worker that made it.
XDIST_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "")
_TMP_TAG = f"{XDIST_WORKER}_" if XDIST_WORKER else ""
SESSION_APPDATA = Path(tempfile.mkdtemp(prefix=f"pytest_appdata_{_TMP_TAG}", dir=OG_TMP_ROOT))
os.environ["APPDATA"] = str(SESSION_APPDATA)
# v0.13: the user profile as well (Qt's AppData / cache folders are %USERPROFILE%\AppData\...; with only %APPDATA%
# redirected, tests put QtWebEngine profiles into the real AppData\Roaming\python).  Before PySide6 or cozone is
# imported; a worker overrides the controller's, like %APPDATA%.
SESSION_HOME = Path(tempfile.mkdtemp(prefix=f"pytest_home_{_TMP_TAG}", dir=OG_TMP_ROOT))
for _sub in (("AppData", "Roaming"), ("AppData", "Local"), ("Downloads",)):
    SESSION_HOME.joinpath(*_sub).mkdir(parents=True, exist_ok=True)
_REAL_USERPROFILE = os.environ.get("USERPROFILE")
if _REAL_USERPROFILE and "GIT_CONFIG_GLOBAL" not in os.environ:
    _real_gitconfig = Path(_REAL_USERPROFILE) / ".gitconfig"
    if _real_gitconfig.is_file():
        os.environ["GIT_CONFIG_GLOBAL"] = str(_real_gitconfig)
os.environ["USERPROFILE"] = str(SESSION_HOME)
os.environ["HOME"] = str(SESSION_HOME)
os.environ["LOCALAPPDATA"] = str(SESSION_HOME / "AppData" / "Local")
# v0.44: the temp roots too. Some harnesses export TMPDIR (tempfile prefers it over
# TEMP/TMP); without redirecting it, owned child profiles escape the session root
# and the isolated-child parse guards reject them.
SESSION_TEMP = Path(tempfile.mkdtemp(prefix=f"pytest_temp_{_TMP_TAG}", dir=OG_TMP_ROOT))
os.environ["TEMP"] = str(SESSION_TEMP)
os.environ["TMP"] = str(SESSION_TEMP)
os.environ["TMPDIR"] = str(SESSION_TEMP)
if os.name == "nt":
    system_fonts = Path(os.environ.get("SystemRoot", "C:/Windows")) / "Fonts"
    if system_fonts.is_dir():
        os.environ.setdefault("QT_QPA_FONTDIR", str(system_fonts))
# v0.14: a BitTorrent session started anywhere below the tests (this process or any child: make_child_env and
# run_gui_script copy os.environ) listens and connects on 127.0.0.1 only, without DHT / LSD / UPnP / NAT-PMP and
# bootstrap nodes - the network guard below covers this process's Python sockets only, never libtorrent's
os.environ["OG_BT_LOOPBACK"] = "1"


@pytest.fixture(autouse=True)
def _bt_retirement_contract_default(request):
    """v0.44: the offline suite verifies the retirement-era contracts by default
    (magnets refused, BT absent). Revival contracts opt in with ``pytest.mark.bt_open``
    or ``bt_policy.override_bt_enabled(True)``; spawned children keep the product
    default (open) because an in-process override never crosses a process."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(bool(request.node.get_closest_marker("bt_open")))
    yield
    bt_policy.override_bt_enabled(None)


def _sweep_stale_tmp_dirs(max_age_h: float = 6.0, limit: int = 400) -> None:
    """Delete ``pytest_*`` dirs of *earlier* sessions that their own teardown could not remove: on Windows a
    MainWindow / library dialog that outlived its test keeps ``library.db`` (+ -wal / -shm) open, so ``og_tmp``'s
    rmtree fails silently (thousands accumulated).  Only names this conftest creates, only older than
    ``max_age_h`` (no live run -- another agent's or a parallel one -- is that old), at most ``limit`` per session,
    in a daemon thread so start-up is not delayed."""
    import re
    import threading

    pat = re.compile(r"^pytest_(appdata_|scale_|home_)?(gw\d+_)?[A-Za-z0-9_]{8}$")
    cutoff = time.time() - max_age_h * 3600

    def run() -> None:
        n = 0
        try:
            entries = list(os.scandir(OG_TMP_ROOT))
        except OSError:
            return
        for e in entries:
            if n >= limit:
                break
            try:
                if e.is_dir(follow_symlinks=False) and pat.match(e.name) and e.stat().st_mtime < cutoff:
                    shutil.rmtree(e.path, ignore_errors=True)
                    n += 1
            except OSError:
                continue

    threading.Thread(target=run, name="og-tmp-sweep", daemon=True).start()


if not XDIST_WORKER:
    _sweep_stale_tmp_dirs()


def _redirect_app_dir(mp: pytest.MonkeyPatch, root: Path) -> Path:
    """Point cozone.core.settings.app_dir() under ``root``; robust against a settings module that
    caches the directory at import time (then the function itself is patched)."""
    root.mkdir(parents=True, exist_ok=True)
    mp.setenv("APPDATA", str(root))
    from cozone.core import settings
    from cozone.core.legacy_names import LEGACY_APP_NAME, PRODUCT_NAME

    def _under_root() -> bool:
        try:
            return Path(settings.app_dir()).resolve().is_relative_to(root.resolve())
        except Exception:  # noqa: BLE001
            return False

    if not _under_root():
        target = root / "COZONE"

        def app_dir() -> Path:
            target.mkdir(parents=True, exist_ok=True)
            return target

        mp.setattr(settings, "app_dir", app_dir)
    assert _under_root(), f"settings.app_dir() = {settings.app_dir()} is not under {root}"
    if _REAL_APPDATA:
        # (v0.91 rename: the real legacy profile must stay untouched as well)
        for name in (LEGACY_APP_NAME, PRODUCT_NAME):
            real = Path(_REAL_APPDATA).resolve() / name
            assert Path(settings.app_dir()).resolve() != real, \
                f"tests must never touch the real %APPDATA%{chr(92)}{name}"
    return Path(settings.app_dir())


# ---------------------------------------------------------------- the session's user profile (v0.13)
QT_HOME_LOCATIONS = ("AppDataLocation", "AppLocalDataLocation", "CacheLocation", "GenericCacheLocation",
                     "GenericDataLocation")
_HOME_PROBE = r"""
import json, sys
from pathlib import Path
out = {"Path.home()": str(Path.home())}
from PySide6.QtCore import QCoreApplication, QStandardPaths
app = QCoreApplication([sys.argv[0]])
for name in json.loads(sys.argv[1]):
    out[name] = QStandardPaths.writableLocation(getattr(QStandardPaths.StandardLocation, name))
print("OG_HOME_PROBE " + json.dumps(out))
"""


def _inside(path, root: Path) -> bool:
    try:
        p = os.path.normcase(os.path.abspath(str(path)))
        r = os.path.normcase(os.path.abspath(str(root)))
    except (TypeError, ValueError):
        return False
    return p == r or p.startswith(r.rstrip("\\/") + os.sep)


def home_problems(env: dict | None = None) -> list[str]:
    """Where a child interpreter started like the tests' children (``make_child_env``) puts Qt's AppData / cache
    folders (``QT_HOME_LOCATIONS``) and ``Path.home()``: every one that is not inside ``SESSION_HOME`` (empty = all
    fine).  About 0.3 s (one interpreter with QtCore)."""
    env = make_child_env() if env is None else env
    try:
        locations = () if sys.platform == "darwin" else QT_HOME_LOCATIONS
        p = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", _HOME_PROBE, json.dumps(locations)],
                           env=env, cwd=str(OG_TMP_ROOT), capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [f"the probe interpreter did not run: {e}"]
    line = next((x for x in p.stdout.decode("utf-8", "replace").splitlines() if x.startswith("OG_HOME_PROBE ")), "")
    if not line:
        return [f"the probe interpreter failed (exit {p.returncode}): "
                f"{p.stderr.decode('utf-8', 'replace').strip()[-500:]}"]
    found = json.loads(line[len("OG_HOME_PROBE "):])
    return [f"{k} = {v}" for k, v in found.items() if not _inside(v, SESSION_HOME)]


def _home_guard(when: str) -> None:
    bad = home_problems()
    if os.environ.get("USERPROFILE") != str(SESSION_HOME):
        bad.insert(0, f"%USERPROFILE% = {os.environ.get('USERPROFILE')!r} (a test changed it for good)")
    if bad:
        pytest.fail(f"tests/conftest.py, {when}: the tests' user profile is not the session's temp profile "
                    f"{SESSION_HOME} - Qt / Path.home() would write into a real user profile:\n  " + "\n  ".join(bad),
                    pytrace=False)


def pytest_unconfigure(config: pytest.Config) -> None:
    # (also the controller's: an xdist controller runs no test, so no session fixture cleans up for it)
    shutil.rmtree(SESSION_HOME, ignore_errors=True)
    _remove_qt_message_guard()


# ---------------------------------------------------------------- options / markers
def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--og-validation-phase", choices=("all", "functional", "timing"), default="all",
                     help="all tests, parallel-friendly functional tests, or serial timing/process validation")
    parser.addoption("--network", action="store_true", default=False,
                     help="run the tests marked 'network' (real downloads from public pages; "
                          "Instagram / X / Threads / TikTok also need the system proxy)")
    parser.addoption("--network-dry", action="store_true", default=False,
                     help="run the tests marked 'network_dry': resolve / list every platform's public probe "
                          "link with --dry-run (nothing is downloaded, < 1 min)")
    parser.addoption("--og-fast", action="store_true", default=False,
                     help="daily loop: skip serial timing modules, GUI subprocess shots, and actual-transport tests. "
                          "Does not change the default all/functional/timing release phases.")
    parser.addoption("--og-daily", action="store_true", default=False,
                     help="the curated daily smoke list (DAILY_MODULES): high-value fast core/GUI contracts, serial, "
                          "green in about two minutes. A deliberate whitelist -- new modules join the release phases, "
                          "not this list. Does not change the default all/functional/timing release phases.")
    parser.addoption("--frozen", action="store_true", default=False,
                     help="run the tests marked 'frozen' against the PyInstaller builds in "
                          "%LOCALAPPDATA%\\Temp\\og\\dist-full / dist-lite (build.ps1 -NoZip)")
    parser.addini("og_numprocesses", default="0",
                  help="COZONE: pytest-xdist worker count used when pytest-xdist is installed, no -n is given and "
                       "the run is a whole-directory offline run (see tests/README.md); 0 = serial")


# ---------------------------------------------------------------- pytest-xdist defaults
def _wants_default_parallel(config: pytest.Config) -> bool:
    """Whole-suite offline runs only: not a single file / test id, not under coverage, not --pdb, not one of the
    network / frozen modes (those hit real sites and stay serial unless -n is given explicitly)."""
    if not config.pluginmanager.hasplugin("xdist") or XDIST_WORKER:
        return False
    if getattr(config.option, "numprocesses", None) is not None:      # -n given (also -n 0)
        return False
    if config.option.collectonly or getattr(config.option, "usepdb", False):
        return False
    if any(config.getoption(opt) for opt in _OPT_MARKERS):
        return False
    if config.getoption("og_daily"):
        return False                                                     # the daily list is a verified serial run
    cov = sys.modules.get("coverage")
    if cov is not None and getattr(cov.Coverage, "current", lambda: None)() is not None:
        return False                                                     # README coverage recipe: one process
    args = [a for a in config.args if not a.startswith("-")]
    return all(Path(a.split("::")[0]).is_dir() for a in args)


@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config: pytest.Config) -> None:
    """Runs before pytest-xdist's own ``pytest_cmdline_main`` (conftest hooks are registered later, so they are
    called first): the ini default ``og_numprocesses`` becomes ``-n`` and any parallel run uses
    ``--dist loadgroup`` so the ``xdist_group`` marks of :func:`pytest_collection_modifyitems` are honoured."""
    if not config.pluginmanager.hasplugin("xdist"):
        return
    if XDIST_WORKER:
        # a worker re-parses the *original* command line, so a dist mode chosen here in the controller (default
        # -n, or -n without --dist) is unknown to it; without ``loadgroup`` it would not turn the xdist_group
        # marks into "nodeid@group" and LoadGroupScheduling would see no groups at all
        if os.environ.get("OG_XDIST_DIST") == "loadgroup":
            config.option.loadgroup = True
        return
    if config.getoption("og_validation_phase") == "timing":
        if getattr(config.option, "numprocesses", None) not in (None, 0):
            raise pytest.UsageError("--og-validation-phase=timing must run serially; use -n 0")
        config.option.numprocesses = 0
        config.option.dist = "no"
        os.environ["OG_XDIST_DIST"] = "no"
        return
    if _wants_default_parallel(config):
        raw = str(config.getini("og_numprocesses") or "0").strip()
        n = raw if raw == "auto" else (int(raw) if raw.isdigit() else 0)
        if n:
            config.option.numprocesses = n
    if getattr(config.option, "numprocesses", None) and getattr(config.option, "dist", "no") == "no":
        config.option.dist = "loadgroup"
    os.environ["OG_XDIST_DIST"] = str(getattr(config.option, "dist", "no"))     # inherited by the workers


# option -> (marker, skip reason)
_OPT_MARKERS = {
    "--network": ("network", "network test: run pytest with --network to enable"),
    "--network-dry": ("network_dry", "network probe test: run pytest with --network-dry to enable"),
    "--frozen": ("frozen", "frozen-build test: run pytest with --frozen to enable (needs build.ps1 output)"),
}


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "network: needs internet access; enabled with --network")
    config.addinivalue_line("markers", "network_dry: needs internet access, downloads nothing; "
                                       "enabled with --network-dry")
    config.addinivalue_line("markers", "frozen: runs the PyInstaller exe in dist-full / dist-lite; "
                                       "enabled with --frozen")
    config.addinivalue_line("markers", "scale: library / dialog at OG_SCALE_N posts "
                                       "(default 2000; OG_SCALE_N=50000 for the big run)")
    config.addinivalue_line("markers", "xdist_group(name): tests of one group run in one pytest-xdist worker, "
                                       "one after the other (assigned per module in conftest.py)")
    config.addinivalue_line("markers", "allow_registry_write: this test may write the real Windows registry "
                                       "(lifts the autouse registry_guard; v0.11)")


# pytest-xdist scheduling (``--dist loadgroup``).  Every module is one group by default -- its tests run in file
# order in one worker, so module-scoped fixtures (the shared QApplication + hard-exit plugin, local HTTP
# servers, the 2000-post library of test_scale ...) are built once and order-dependent tests keep their order.
# The modules below share a group across files and therefore never run at the same time as each other:
XDIST_GROUPS = {
    # spawn tests/gui_scripts/*.py GUI children (QtWebEngine, offscreen screenshots): heavy, long timeouts
    "gui_subprocess": ("test_gui_smoke", "test_gui_features", "test_screenshots", "test_dialog_lifetime",
                       "test_login_window_real"),
    # exercise synthetic Run values, guarded registry writes and the autostart setting end to end
    "registry": ("test_autostart", "test_settings_unattended"),
    # wall-clock assertions on throughput ("400 KB at 80 KB/s takes about five seconds", a chunk slower than
    # min_speed switches mirror; v0.14: YouTube's whole-task 5 MB/s limit within +-10 %, a timed kill + resume): they
    # must not compete with each other for the loopback servers and the CPU
    "timing_net": ("test_speed_limit", "test_chunked_download", "test_youtube_speed"),
    # real worker / dy_service child processes killed by timeout or taskkill /T, idle-exit timers (v0.11: the
    # scheduler's 2 s no-event watchdog on real worker processes)
    "timing_proc": ("test_scheduler_cancel", "test_dy_service", "test_dy_service_limits", "test_worker_watchdog",
                    "test_v014_e2e_bt", "test_v014_e2e_bt_stop"),
    # v0.16: the real scheduler and bulk dispatcher on many worker processes, with wall-clock assertions (a stuck
    # platform costs the others at most 1.2x their time; no Instagram start within 2 s of a pause; random kills):
    # each would load the others' measurement (together about 180 s, below the suite's wall time)
    "bulk_procs": ("test_bulk_run_mixed", "test_bulk_run_kills", "test_bulk_dispatch_workers", "test_v016_e2e_bulk"),
}
_GROUP_OF = {mod: group for group, mods in XDIST_GROUPS.items() for mod in mods}
# Theme/render tests need a fresh serial Qt process: legacy GUI fixtures intentionally
# retain native windows to protect running parentless QThreads (see quiesce_leaked_windows).
# Keep every pixel case/assertion; the two validation phases select complementary node sets.
# v0.26 declarations are explicit on both sides so the final inventory can reject
# a newly added module instead of silently treating it as parallel-friendly.
V026_FUNCTIONAL_VALIDATION_MODULES = frozenset({
    "test_v026_legacy_link_composition",
    "test_v026_owned_parse_guard",
    "test_v026_proxy_subscriptions", "test_v026_resource_admission", "test_v026_resource_dates",
    "test_v026_resource_export", "test_v026_resource_rules",
    "test_v026_vendor_assets",
})
V026_TIMING_VALIDATION_MODULES = frozenset({
    "test_v026_browser_bounds", "test_v026_bulk_approval_owner",
    "test_v026_catalog_matrix", "test_v026_catalog_persistence_ui",
    "test_v026_component_review", "test_v026_proxy_core", "test_v026_proxy_dialog",
    "test_v026_controller_bounds", "test_v026_engine_paths", "test_v026_parser_bounds", "test_v026_proxy_secrets",
    "test_v026_resource_browser", "test_v026_resource_bt", "test_v026_resource_catalog_update",
    "test_v026_resource_controller", "test_v026_resource_parse", "test_v026_resource_parsers",
    "test_v026_resource_qr", "test_v026_resource_results", "test_v026_resource_selfcheck",
    "test_v026_resource_store", "test_v026_resource_transport", "test_v026_resource_ui",
    "test_v026_resource_workflow", "test_v026_ui_edges", "test_v026_workspace_preview", "test_v026_workspace_shell",
})
SERIAL_VALIDATION_MODULES = frozenset(
    mod for group in ("timing_net", "timing_proc", "bulk_procs") for mod in XDIST_GROUPS[group]
) | {"test_scale", "test_v014_e2e_upgrade", "test_v016_e2e_upgrade", "test_v018_upgrade_roundtrip",
     "test_v018_e2e", "test_v018_integration_lifecycle", "test_v019_first_use_e2e", "test_v019_path_e2e",
     "test_v019_receipt_e2e", "test_v019_input_pins", "test_visual_theme", "test_theme",
     "test_main_delegates", "test_v027_theme",
     # v0.20 additions exercise real child termination / HTTP partial transfers and theme-global pixel rendering.
     # Classify before the first full candidate run; no existing node moves between the release phases.
     "test_v020_control_e2e", "test_v020_control_process_edges", "test_v020_visual",
     "test_v021_result_events", "test_v021_result_probe_process", "test_v021_result_probe_controller",
     "test_v021_result_ui", "test_v021_result_visual", "test_v021_result_e2e", "test_v021_result_rename_ui",
     "test_v021_receipt_worker_finish", "test_v021_result_reveal_process",
     "test_v021_result_reveal_controller", "test_v021_result_reveal_ui",
     "test_v022_subscription_scope", "test_v022_subscription_update_ui", "test_v022_update_dialog_refresh",
     "test_v022_update_intent_edges", "test_v022_pending_write_edges", "test_v022_subscription_e2e",
     "test_v022_tooltip_literal", "test_v022_undo_write_receipts", "test_v022_tracker_integrity",
     # v0.23 library regressions use real Qt workers, SQLite barriers and image decoding.
     "test_v023_library_scope", "test_v023_library_query", "test_v023_library_preview",
     "test_v023_library_lifecycle", "test_v023_library_query_edges", "test_v023_library_preview_edges",
     "test_v023_library_cache_audit", "test_v023_library_tools", "test_v023_library_tools_edges",
     "test_v023_library_visual",
     # v0.24 uses actual Qt windows, native helpers and isolated child processes.
     "test_v024_platform_support_ui", "test_v024_support_provider", "test_v024_support_visual",
     "test_v024_disabled_task", "test_v024_disabled_task_ui",
     "test_v024_local_kernel_check", "test_v024_local_kernel_controller", "test_v024_local_kernel_frozen",
     "test_v024_kernel_audit",
     # v0.25 real HTTP/SDK/BT, process, timing and Qt evidence stays serial before first collection.
     'test_v025_bandwidth_bt',
     'test_v025_bandwidth_display',
     'test_v025_bandwidth_fragment_ledger',
     'test_v025_bandwidth_fragments',
     'test_v025_bandwidth_lifecycle',
     'test_v025_bandwidth_row_feedback',
     'test_v025_bandwidth_runtime',
     'test_v025_bandwidth_scheduler',
     'test_v025_bandwidth_settings_flow',
     'test_v025_control_recovery',
     'test_v025_download_policy_behavior',
     'test_v025_rate_debt',
     'test_v025_subtitle_budget',
     'test_v025_subtitle_normal_ui',
     'test_v025_tail_runner',
     'test_v025_youtube_subtitles',
     'test_v025_youtube_subtitles_ui',
    } | V026_TIMING_VALIDATION_MODULES
SERIAL_VALIDATION_NODEIDS = frozenset({
    # Global Qt presentation timing needs exclusive cursor/frame-clock delivery.
    "tests/test_v016_g1_filters.py::test_animation_runs_only_for_a_shown_window_with_busy_rows",
    # Actual 150ms Qt timer delivery is checked within the unchanged 220ms wall-clock window.
    "tests/test_v018_repaste.py::test_typing_preview_is_delayed_and_coalesced",
    # These window-restore tests exercise a 10ms retry within their unchanged 60ms window.
    "tests/test_v018_new_platform_hint_review.py::test_a_hidden_window_waits_then_displays_once_without_a_sticky_notice[tray]",
    "tests/test_v018_new_platform_hint_review.py::test_a_hidden_window_waits_then_displays_once_without_a_sticky_notice[minimized]",
})


# The curated daily smoke list (--og-daily): a deliberate whitelist of high-value, fast, verified-green modules
# (core routing/contracts + the GUI contracts we maintain + the viewer). Serial, about two minutes. New modules
# join the release phases (all/functional/timing), NOT this list, so daily stays fast and green by construction.
# Excluded on purpose, kept in the release gate:
#   * test_route_table_v014 -- stale BT-removal contract assertions (still expects 「磁力链接」 wording); update separately.
#   * the two DAILY_EXCLUDE_NODEIDS below -- a 130 s light/dark visual-regression render and a timing-flaky animation case.
DAILY_MODULES = frozenset({
    "test_router", "test_sites_match", "test_errors_mapping", "test_contracts_v014", "test_route_table_v013",
    "test_contracts_v012", "test_marker_model", "test_disk_guard", "test_contracts_local",
    "test_v016_g1_filters", "test_v016_g1_integ", "test_gui_tray_filter", "test_v019_visual_boundaries",
    "test_task_control", "test_v029_resource_direct_selfcheck", "test_selfcheck", "test_viewer",
})
DAILY_EXCLUDE_NODEIDS = frozenset({
    "tests/test_viewer.py::test_viewer_in_light_and_dark_theme",
    "tests/test_v016_g1_filters.py::test_animation_runs_only_for_a_shown_window_with_busy_rows",
})


def xdist_group_for(module_name: str) -> str:
    """Group name of a test module (``tests/test_x.py`` -> ``test_x`` unless it shares a group)."""
    return _GROUP_OF.get(module_name, module_name)


def _group_of_nodeid(nodeid: str) -> str:
    """``tests/test_x.py::test_y[p]`` (or ``...@group`` once xdist's own loadgroup works again) -> group."""
    head, sep, tail = nodeid.rpartition("@")
    if sep and "::" in head and tail.isidentifier():      # not the "@" of a parametrized URL ("...@zuck]")
        return tail
    return xdist_group_for(Path(nodeid.split("::", 1)[0]).stem)


# Group durations of the last parallel run (controller only): the scheduler hands out the slowest groups first
# (longest-processing-time-first), so one 45 s module does not start last and stretch the wall time.
_DURATIONS_FILE = OG_TMP_ROOT / "xdist_group_durations.json"
_group_seconds: dict[str, float] = {}


def _load_group_durations() -> dict[str, float]:
    try:
        d = json.loads(_DURATIONS_FILE.read_text("utf-8"))
        return {str(k): float(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


@pytest.hookimpl(tryfirst=True, optionalhook=True)
def pytest_xdist_make_scheduler(config: pytest.Config, log):
    """``--dist loadgroup`` (the default here) -> one work unit per group of :data:`XDIST_GROUPS` / per module.

    pytest-xdist 3.8's own LoadGroupScheduling is broken on pytest 9.2: it marks a test's group by assigning
    ``item._nodeid``, but pytest 9 builds ``nodeid`` from ``item._id``, so every test lands in its own unit and the
    xdist_group marks are silently ignored.  Grouping by module name in the controller needs no nodeid rewrite."""
    if config.getvalue("dist") != "loadgroup":
        return None
    from collections import OrderedDict

    from xdist.scheduler import LoadScopeScheduling

    weights = _load_group_durations()
    for group, mods in XDIST_GROUPS.items():       # (a group new in this file: its modules' last durations)
        if group not in weights and any(m in weights for m in mods):
            weights[group] = sum(weights.get(m, 0.0) for m in mods)

    class ModuleGroupScheduling(LoadScopeScheduling):
        _sorted = False

        def _split_scope(self, nodeid: str) -> str:
            return _group_of_nodeid(nodeid)

        def _assign_work_unit(self, node) -> None:
            if not self._sorted:                     # first assignment: the queue is complete, order it once
                self._sorted = True
                units = sorted(self.workqueue.items(),
                               key=lambda kv: -(weights.get(kv[0]) or 0.05 * len(kv[1])))
                self.workqueue = OrderedDict(units)
            super()._assign_work_unit(node)

    return ModuleGroupScheduling(config, log)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if not XDIST_WORKER:                             # the controller sees every worker's reports
        g = _group_of_nodeid(report.nodeid)
        _group_seconds[g] = _group_seconds.get(g, 0.0) + float(getattr(report, "duration", 0.0) or 0.0)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if XDIST_WORKER or getattr(session.config.option, "dist", "no") == "no" or not _group_seconds:
        return
    merged = _load_group_durations()
    merged.update({k: round(v, 2) for k, v in _group_seconds.items()})
    tmp = _DURATIONS_FILE.with_name(f"{_DURATIONS_FILE.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(merged, indent=0, sort_keys=True), "utf-8")
        os.replace(tmp, _DURATIONS_FILE)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


@pytest.hookimpl(tryfirst=True)      # before xdist's worker plugin turns the xdist_group marks into "nodeid@group"
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    phase = config.getoption("og_validation_phase")
    if phase != "all":
        selected, deselected = [], []
        for item in items:
            serial = item.path.stem in SERIAL_VALIDATION_MODULES or item.nodeid in SERIAL_VALIDATION_NODEIDS
            (selected if serial == (phase == "timing") else deselected).append(item)
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected
    if config.getoption("og_fast"):
        slow = SERIAL_VALIDATION_MODULES | frozenset(XDIST_GROUPS["gui_subprocess"])
        kept, dropped = [], []
        for item in items:
            stem = Path(str(item.fspath)).stem
            if stem in slow or "actual" in item.name:
                dropped.append(item)
            else:
                kept.append(item)
        if dropped:
            config.hook.pytest_deselected(items=dropped)
        items[:] = kept
    if config.getoption("og_daily"):
        kept, dropped = [], []
        for item in items:
            stem = Path(str(item.fspath)).stem
            if stem in DAILY_MODULES and item.nodeid not in DAILY_EXCLUDE_NODEIDS:
                kept.append(item)
            else:
                dropped.append(item)
        if dropped:
            config.hook.pytest_deselected(items=dropped)
        items[:] = kept
    for opt, (marker, reason) in _OPT_MARKERS.items():
        if config.getoption(opt):
            continue
        skip = pytest.mark.skip(reason=reason)
        for item in items:
            if marker in item.keywords:
                item.add_marker(skip)
    for item in items:
        if item.get_closest_marker("xdist_group") is None:
            item.add_marker(pytest.mark.xdist_group(xdist_group_for(Path(str(item.fspath)).stem)))


# ---------------------------------------------------------------- fixtures
@pytest.fixture(scope="session", autouse=True)
def isolated_appdata() -> Path:
    """Session-wide: %APPDATA% -> a fresh temp dir; verified against cozone.core.settings."""
    mp = pytest.MonkeyPatch()
    app_dir = _redirect_app_dir(mp, SESSION_APPDATA)
    yield app_dir
    mp.undo()
    shutil.rmtree(SESSION_APPDATA, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def isolated_home() -> Path:
    """Session-wide (v0.13): %USERPROFILE% -> ``SESSION_HOME`` (set at import time).  In every process that runs
    tests (the serial run, or each xdist worker - the controller runs none), a child interpreter checks Qt's AppData /
    cache locations and ``Path.home()`` before the first test and after the last one; a location outside the temp
    profile fails the session (every test errors at the start, the last one at the end)."""
    _home_guard("session start")
    yield SESSION_HOME
    try:
        _home_guard("session end")
    finally:
        shutil.rmtree(SESSION_HOME, ignore_errors=True)


def quiesce_leaked_windows(wait_ms: int = 8000) -> int:
    """Stop everything a ``MainWindow`` left behind by an earlier test could still start on its own.

    The in-process GUI modules create a fresh ``MainWindow`` per test and their fixtures shut its scheduler down,
    but the window object itself survives (signal connections keep it alive) together with its QTimers.  Two
    minutes later its ``_health_timer`` finds the daily probe due and starts a *real* HealthProbe thread, whose
    workers are launched through whatever ``scheduler.worker_command`` / ``%APPDATA%`` / environment the test
    running at that moment has patched -- that is how a leaked probe (proxy None, its own out_dir) overwrote the
    spec files of ``test_health::test_probe_results_per_kind_and_dry_run_spec``.  Its ``_save_timer`` likewise
    writes tasks.json into the *current* test's %APPDATA%, and so do its queued change events and 300 ms debounce
    timers (v0.12: the window is marked as after its exit save, ``_exit_saved``, so it never writes the task list or
    the archive again).  Called after every test once the GUI is imported:
    stops all QTimers of every top-level MainWindow, cancels their running probe threads and the orphaned ones.
    The windows themselves are *not* destroyed: deleting them lets Python collect parentless QThreads they still
    reference, and a running QThread destroyed by the GC ends the worker process (Qt's qFatal 「QThread: Destroyed
    while thread is still running」, exit code 0xC0000409, no Python traceback).  Returns the number of probe
    threads that had to be cancelled.
    Never imports PySide6 itself."""
    if "cozone.gui.main_window" not in sys.modules and "cozone.gui.studio.window" not in sys.modules:
        return 0
    if "PySide6.QtWidgets" not in sys.modules:
        return 0
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        return 0
    threads = []
    for w in app.topLevelWidgets():
        is_mw = hasattr(w, "_health_timer")
        is_studio = hasattr(w, "frame_clock") and hasattr(w, "host")
        if not (is_mw or is_studio):
            continue
        try:
            for t in w.findChildren(QTimer):
                t.stop()
            w._exit_saved = True                   # (its late saves would land in the next test's %APPDATA%)
            if is_studio and not getattr(w, "_og_quiesced", False):
                w._og_quiesced = True
                try:
                    w.shutdown()
                except Exception:
                    pass
            th = getattr(w, "_health_thread", None)
            if th is not None and th.isRunning():
                threads.append(th)
        except RuntimeError:                       # C++ object already deleted
            continue
    mw_health = sys.modules.get("cozone.gui.mw_health")
    for th in list(getattr(mw_health, "_ORPHANS", ()) or ()):
        try:
            if th.isRunning():
                threads.append(th)
        except RuntimeError:
            pass
    for th in threads:
        try:
            th.cancel()
        except (RuntimeError, AttributeError):
            pass
    for th in threads:
        try:
            th.wait(wait_ms)
        except RuntimeError:
            pass
    return len(threads)


def settle_orphan_threads(wait_ms: int = 3000) -> int:
    """Let the threads an earlier test released into ``gui.qthreads._ORPHANS`` finish (up to ``wait_ms``) and
    deliver their queued ``finished`` -> drop, so the next test starts with a stable orphan count.

    Without it ``test_qthreads::test_release_running_thread_becomes_orphan_until_finished`` (``before =
    orphans()``, then waits for ``orphans() == before``) saw a *previous* module's orphan finish first and
    asserted while its own thread was still running -- 2 of 3 parallel runs, where the module order per worker
    differs from the serial alphabetical one.  Returns how many orphans are still alive afterwards."""
    qt = sys.modules.get("cozone.gui.qthreads")
    if qt is None or "PySide6.QtWidgets" not in sys.modules or not getattr(qt, "_ORPHANS", None):
        return 0
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    if QApplication.instance() is None:
        return 0
    qt.wait_orphans(wait_ms)

    def finished_but_listed() -> bool:
        for t in list(qt._ORPHANS):
            try:
                if not t.isRunning():
                    return True
            except RuntimeError:
                return True
        return False

    deadline = time.monotonic() + 1.0
    while finished_but_listed() and time.monotonic() < deadline:
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        time.sleep(0.005)
    alive = 0
    for t in list(qt._ORPHANS):
        try:
            alive += bool(t.isRunning())
        except RuntimeError:
            pass
    return alive


# ---------------------------------------------------------------- registry write guard (v0.11 G2)
# what "writing the registry" means for the guard: every winreg function that creates, changes or deletes
# keys / values (reads - OpenKey, QueryValueEx, EnumKey ... - stay available: the system proxy is read in tests)
REGISTRY_WRITE_FUNCS = ("CreateKey", "CreateKeyEx", "DeleteKey", "DeleteKeyEx", "DeleteValue", "SetValue",
                        "SetValueEx", "SaveKey", "LoadKey", "DisableReflectionKey", "EnableReflectionKey")


class RegistryWriteBlocked(AssertionError):
    """A test wrote (or tried to write) the real Windows registry without ``@pytest.mark.allow_registry_write``."""


class RegistryGuard:
    """What :func:`registry_guard` blocked during one test (``attempts``); ``active`` is False for an opted-in
    test or where there is no ``winreg``.  A test that provokes a blocked write on purpose clears ``attempts``."""

    Blocked = RegistryWriteBlocked

    def __init__(self, active: bool):
        self.active = active
        self.attempts: list[str] = []

    def blocker(self, name: str):
        def blocked(*args, **kwargs):
            shown = ", ".join(repr(a) for a in args[1:3])          # the key handle itself says nothing
            self.attempts.append(f"winreg.{name}({shown})")
            raise RegistryWriteBlocked(f"winreg.{name}: tests must not write the real registry "
                                       "(mark the test with @pytest.mark.allow_registry_write if it really has to)")
        return blocked


@pytest.fixture(autouse=True)
def registry_guard(request):
    """Every test: the real ``winreg`` write functions (:data:`REGISTRY_WRITE_FUNCS`) are replaced by blockers.
    A blocked call raises :class:`RegistryWriteBlocked` right away and - even when the code under test swallows
    the exception (core/autostart tolerates registry errors) - fails the test at teardown.  Fakes that tests put
    in place of ``autostart.winreg`` are not affected.  Opt out with ``@pytest.mark.allow_registry_write``."""
    try:
        import winreg
    except ImportError:                        # not Windows: nothing to guard
        yield RegistryGuard(False)
        return
    if request.node.get_closest_marker("allow_registry_write") is not None:
        yield RegistryGuard(False)
        return
    guard = RegistryGuard(True)
    mp = pytest.MonkeyPatch()
    for name in REGISTRY_WRITE_FUNCS:
        if hasattr(winreg, name):
            mp.setattr(winreg, name, guard.blocker(name))
    try:
        yield guard
    finally:
        mp.undo()
    if guard.attempts:
        pytest.fail("test tried to write the real registry: " + "; ".join(guard.attempts[:5]), pytrace=False)


# ---------------------------------------------------------------- network guard (v0.11 integration)
# An offline run must never reach the internet.  In v0.11 a leaked update check (a MainWindow built from
# Settings.load() without check_updates=False starts core/updater 2.5 s later) looked up pypi.org and three package
# mirrors from inside an unrelated test.  While a test without the network / network_dry / frozen marker runs, DNS
# lookups of names other than localhost and connections to non-loopback addresses are refused - the way an offline
# machine answers (``socket.gaierror`` / ``ConnectionRefusedError``) - and the test fails at teardown.  Only this
# process is guarded (worker / GUI child processes are not), and traffic through a *system proxy* on 127.0.0.1
# would pass as loopback (this machine has none; the app's own proxy settings are explicit in the tests).
NETWORK_MARKERS = ("network", "network_dry", "frozen")
_LOOPBACK_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}


def is_loopback_host(host) -> bool:
    """True for localhost names and loopback / unspecified IP literals (what an offline test may use)."""
    import ipaddress

    if host is None:                          # getaddrinfo(None, port): this machine
        return True
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    h = str(host).strip().strip("[]").lower().rstrip(".")
    if h in _LOOPBACK_NAMES or h.endswith(".localhost") or h == "":
        return True
    try:
        ip = ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


class NetworkGuard:
    """Session-wide socket patches; ``attempts`` collects what was refused (with the test and thread it came
    from), ``allowed`` is True while a network-marked test runs."""

    is_loopback = staticmethod(is_loopback_host)    # for tests (conftest itself is not importable a second time)

    def __init__(self):
        self.allowed = False
        self.attempts: list[str] = []
        self.test = ""
        self._undo: list = []

    def _refuse(self, what: str) -> bool:
        if self.allowed:
            return False
        import threading

        self.attempts.append(f"{what} (test {self.test or '?'}, thread {threading.current_thread().name})")
        return True

    def install(self) -> None:
        import socket

        guard = self
        real_getaddrinfo, real_ghbn, real_ghbn_ex = socket.getaddrinfo, socket.gethostbyname, socket.gethostbyname_ex
        real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

        def blocked_name(host) -> socket.gaierror:
            return socket.gaierror(socket.EAI_NONAME, f"blocked by tests/conftest.py: offline test looked up {host!r}")

        def getaddrinfo(host, *a, **k):
            if not is_loopback_host(host) and guard._refuse(f"DNS {host!r}"):
                raise blocked_name(host)
            return real_getaddrinfo(host, *a, **k)

        def gethostbyname(host):
            if not is_loopback_host(host) and guard._refuse(f"DNS {host!r}"):
                raise blocked_name(host)
            return real_ghbn(host)

        def gethostbyname_ex(host):
            if not is_loopback_host(host) and guard._refuse(f"DNS {host!r}"):
                raise blocked_name(host)
            return real_ghbn_ex(host)

        def _target(address):
            return address[0] if isinstance(address, tuple) and address else None

        def connect(self, address):
            host = _target(address)
            if host is not None and not is_loopback_host(host) and guard._refuse(f"connect {address!r}"):
                raise ConnectionRefusedError(10061, f"blocked by tests/conftest.py: offline test connected to "
                                                    f"{address!r}")
            return real_connect(self, address)

        def connect_ex(self, address):
            host = _target(address)
            if host is not None and not is_loopback_host(host) and guard._refuse(f"connect {address!r}"):
                return 10061                  # WSAECONNREFUSED
            return real_connect_ex(self, address)

        for obj, name, new in ((socket, "getaddrinfo", getaddrinfo), (socket, "gethostbyname", gethostbyname),
                               (socket, "gethostbyname_ex", gethostbyname_ex),
                               (socket.socket, "connect", connect), (socket.socket, "connect_ex", connect_ex)):
            self._undo.append((obj, name, getattr(obj, name)))
            setattr(obj, name, new)

    def uninstall(self) -> None:
        for obj, name, old in reversed(self._undo):
            setattr(obj, name, old)
        self._undo.clear()


_NET_GUARD = NetworkGuard()


@pytest.fixture(scope="session", autouse=True)
def _network_guard_installed():
    _NET_GUARD.install()
    yield _NET_GUARD
    _NET_GUARD.uninstall()


@pytest.fixture(autouse=True)
def network_guard(request, _network_guard_installed):
    """Every test without a network / network_dry / frozen marker: no DNS lookup of a real name and no connection
    off this machine (see :class:`NetworkGuard`); a refused attempt - even one the code under test swallowed, or
    one a thread left behind by an earlier test made now - fails the test at teardown.  A test that provokes a
    refused attempt on purpose clears ``attempts`` from the returned guard."""
    guard = _network_guard_installed
    guard.test = request.node.nodeid
    if any(request.node.get_closest_marker(m) is not None for m in NETWORK_MARKERS):
        guard.allowed = True
        try:
            yield guard
        finally:
            guard.allowed = False
        return
    start = len(guard.attempts)
    yield guard
    new = guard.attempts[start:]
    if new:
        pytest.fail("offline test tried to reach the network: " + "; ".join(new[:5]), pytrace=False)


# ---------------------------------------------------------------- v0.16: GUI tests on the real theme (C15)
# ``tests.qt_helpers.qapp`` makes the shared QApplication and puts it back to its pristine state for every module; the
# wrapper below then themes it the way ``gui.app.run_gui`` does (``theme.bootstrap``), so a GUI test sees the style
# sheet, the palette and the font the user sees.  OG_TEST_BOOTSTRAP=0 runs them on the pristine application instead.
GUI_BOOTSTRAP = os.environ.get("OG_TEST_BOOTSTRAP", "1") != "0"
GUI_BOOTSTRAP_THEME = "light"
_BOOTSTRAPPED: tuple | None = None       # how the application looked right after the last bootstrap below


def _app_look(app) -> tuple:
    """What the pristine reset and the bootstrap set: the style object, palette, style sheet, font, theme."""
    import shiboken6
    from PySide6.QtGui import QFont, QPalette

    from cozone.gui import theme

    return (int(shiboken6.getCppPointer(app.style())[0]), QPalette(app.palette()), app.styleSheet(),
            QFont(app.font()), theme._requested, theme._applied)


def _install_gui_bootstrap() -> None:
    from tests import qt_helpers

    orig = qt_helpers.qapp
    if getattr(orig, "og_bootstrap", False):
        return

    def qapp(request):
        global _BOOTSTRAPPED
        qw = sys.modules.get("PySide6.QtWidgets")
        app = qw.QApplication.instance() if qw is not None else None
        if GUI_BOOTSTRAP and app is not None and _BOOTSTRAPPED is not None and _app_look(app) == _BOOTSTRAPPED:
            # still as the last bootstrap left it: the reset and the bootstrap would change nothing, and each of
            # their steps walks every widget the worker still holds (seconds with tens of thousands of them)
            from cozone.gui import guards

            app = orig(request, reset=False)
            guards.install_wheel_guard(app)
            return app
        app = orig(request)
        if GUI_BOOTSTRAP:
            from cozone.gui import theme

            theme.bootstrap(app, GUI_BOOTSTRAP_THEME)
            _BOOTSTRAPPED = _app_look(app)
        return app

    qapp.og_bootstrap = True
    qapp.__doc__ = (orig.__doc__ or "") + "\n\n(v0.16, tests/conftest.py: then ``gui.theme.bootstrap``.)"
    qt_helpers.qapp = qapp


_install_gui_bootstrap()

# Qt reports a broken style sheet only as a warning (「Could not parse application stylesheet」) and silently drops
# every rule after the error.  Once PySide6 is loaded, a message handler collects such warnings (everything Qt says
# still goes to stderr) and the test during which one came fails.
QT_FAIL_MESSAGES = ("Could not parse",)
_QT_BAD: list[str] = []
_qt_handler = None


def _install_qt_message_guard() -> bool:
    """True once the handler is installed (only after PySide6 was imported: conftest never imports it itself)."""
    global _qt_handler
    if _qt_handler is not None:
        return True
    qc = sys.modules.get("PySide6.QtCore")
    if qc is None:
        return False

    def handler(mode, context, message):
        text = str(message)
        if any(m in text for m in QT_FAIL_MESSAGES):
            _QT_BAD.append(text)
        try:
            sys.stderr.write(text + "\n")
        except Exception:  # noqa: BLE001 - a closed stream never breaks Qt
            pass

    _qt_handler = handler
    qc.qInstallMessageHandler(handler)
    return True


def _remove_qt_message_guard() -> None:
    global _qt_handler
    qc = sys.modules.get("PySide6.QtCore")
    if _qt_handler is not None and qc is not None:
        try:
            qc.qInstallMessageHandler(None)
        except Exception:  # noqa: BLE001
            pass
    _qt_handler = None


@pytest.fixture(autouse=True)
def qt_style_sheet_guard():
    """Every test: a Qt 「Could not parse」 style sheet warning while it ran fails it at teardown.  A test that
    provokes one on purpose clears the returned list."""
    _install_qt_message_guard()
    start = len(_QT_BAD)
    yield _QT_BAD
    _install_qt_message_guard()
    new = _QT_BAD[start:]
    del _QT_BAD[start:]
    if new:
        pytest.fail("Qt could not parse a style sheet: " + " | ".join(new[:3]), pytrace=False)


@pytest.fixture(autouse=True)
def _no_leaked_gui_timers():
    """Regression guard for the test_health / test_qthreads flakes (see :func:`quiesce_leaked_windows` and
    :func:`settle_orphan_threads`): what one test leaves running must not act inside the next one."""
    yield
    quiesce_leaked_windows()
    settle_orphan_threads()


# Garbage collection only between tests, on the main thread.  A parentless dialog that a test leaves in a reference
# cycle is freed by the cyclic collector, on whichever thread allocates.  On a worker thread PySide deletes Qt objects
# there or queues the C++ deletes for the main thread, where a widget put into a layout before that layout had a
# parent is deleted twice (with its dialog, then on its own): "Fatal Python error: Aborted" or an access violation
# under "Garbage-collecting" in a later test.  A collection inside a Qt walk over the widgets (the theme re-apply) can
# delete widgets under it, too.
def _qt_app_exists() -> bool:
    qw = sys.modules.get("PySide6.QtWidgets")
    try:
        return qw is not None and qw.QApplication.instance() is not None
    except Exception:  # noqa: BLE001 - never break a test over this
        return False


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_setup(item):
    if _qt_app_exists():
        gc.disable()
    yield
    if _qt_app_exists():                     # (the module's QApplication may have been made just now)
        gc.disable()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item, nextitem):
    yield
    if _qt_app_exists():
        gc.disable()                         # (a test may have switched it on again)
        same_module = nextitem is not None and getattr(nextitem, "module", None) is getattr(item, "module", None)
        gc.collect(1 if same_module else 2)  # the test's own garbage is young; all of it at a module's end


# modules whose local HTTP servers fail on purpose: the downloader's retry back-off (1.5 s x attempt, up to
# 6 s) is the bulk of their run time and is not what they test
_FAST_BACKOFF_MODULES = {"test_downloader", "test_downloader_integrity", "test_chunked_download", "test_gdl_media",
                         "test_quality_caps", "test_dash_pool_shutdown"}


@pytest.fixture(autouse=True)
def _restore_dry_run():
    """v0.14: ``worker.run_worker`` switches ``engines.base.DRY_RUN`` on for its whole process (one task per worker
    process); a test that runs a dry-run spec through it in this process must not leave the next one in dry-run.
    (Nothing is imported here: an unimported engines.base has nothing to restore.)"""
    base = sys.modules.get("cozone.engines.base")
    before = bool(getattr(base, "DRY_RUN", False))
    yield
    base = sys.modules.get("cozone.engines.base")
    if base is not None and getattr(base, "DRY_RUN", False) != before:
        base.DRY_RUN = before


@pytest.fixture(autouse=True)
def _fast_download_backoff(request, monkeypatch):
    mod = getattr(request.module, "__name__", "").rsplit(".", 1)[-1]
    if mod in _FAST_BACKOFF_MODULES:
        from cozone.engines import base as _base

        monkeypatch.setattr(_base, "RETRY_BACKOFF_STEP", 0.02)
        monkeypatch.setattr(_base, "RETRY_BACKOFF_MAX", 0.05)
    yield


# v0.12: after a TRANSIENT attempt the scheduler asks its network probe (a DNS lookup of the platform's host or a TCP
# connection to the proxy, ``scheduler.net_reachable``) whether the network is down -- offline, a real lookup the
# network guard would refuse.  Every test gets a stub that says the network is there; a test that wants it down
# monkeypatches ``scheduler.net_reachable`` itself (that runs later and wins).  These modules drive the real probe
# with stubbed sockets:
_REAL_NET_PROBE_MODULES = {"test_net_wait"}


@pytest.fixture(autouse=True)
def _net_probe_stub(request, monkeypatch):
    mod = getattr(request.module, "__name__", "").rsplit(".", 1)[-1]
    if mod not in _REAL_NET_PROBE_MODULES:
        from cozone.core import scheduler as _scheduler

        monkeypatch.setattr(_scheduler, "net_reachable", lambda target: True)
    yield


_STD_LEVELS =(logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL)


@pytest.fixture(autouse=True)
def _restore_logging_globals():
    """Undo what an in-process gallery-dl run does to the global ``logging`` state.

    ``engines/gdl_runner.run_gallery_dl`` calls ``gallery_dl.output.initialize_logging``, which renames the
    standard level names to lower case, swaps the logger class and adds a stderr handler to the root logger (in
    the app that happens inside a worker process; in tests, inside the pytest process).  After a gdl test every
    later ``record.levelname`` read "warning": ``test_audit2_g1::test_health_done_passes_skipped_platforms_and_
    notices_are_logged`` passed in the serial (alphabetical) order and failed on an xdist worker that had run
    test_gdl_media first."""
    names = {lv: logging.getLevelName(lv) for lv in _STD_LEVELS}
    manager_cls = logging.Logger.manager.loggerClass
    logger_cls = logging.getLoggerClass()
    root = logging.getLogger()
    root_level = root.level
    handlers = list(root.handlers)
    yield
    for lv, name in names.items():
        if logging.getLevelName(lv) != name:
            logging.addLevelName(lv, name)
    logging.Logger.manager.loggerClass = manager_cls
    if logging.getLoggerClass() is not logger_cls:
        logging.setLoggerClass(logger_cls)
    if root.level != root_level:
        root.setLevel(root_level)
    for h in list(root.handlers):
        if h not in handlers and not type(h).__module__.startswith("_pytest"):
            root.removeHandler(h)


@pytest.fixture
def quiesce_gui():
    """:func:`quiesce_leaked_windows` for the test that proves the guard works (test_health.py)."""
    return quiesce_leaked_windows


@pytest.fixture
def dry_run_strict() -> bool:
    """Whether the dry-run tests fail (True) or only report (False) when an engine still writes files."""
    return DRY_RUN_STRICT


@pytest.fixture
def og_tmp() -> Path:
    """A short temp dir under %LOCALAPPDATA%\\Temp\\og\\pytest_* (download / output dir for a test)."""
    p = Path(tempfile.mkdtemp(prefix=f"pytest_{_TMP_TAG}", dir=OG_TMP_ROOT))
    yield p
    shutil.rmtree(p, ignore_errors=True)


@pytest.fixture
def fresh_appdata(monkeypatch: pytest.MonkeyPatch, og_tmp: Path) -> Path:
    """A brand-new %APPDATA% for one test (empty settings / tasks / logs / extractors).
    Returns the app dir (…/COZONE). Worker subprocesses inherit the redirected env."""
    return _redirect_app_dir(monkeypatch, og_tmp / "appdata")


def make_child_env(appdata: Path | str | None = None, **extra: str) -> dict:
    """The environment of a child Python process (worker / GUI script / --cli): this process's (the session's
    %APPDATA% unless ``appdata``, the session's %USERPROFILE%), the project root on PYTHONPATH, offscreen Qt, UTF-8."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if appdata is not None:
        env["APPDATA"] = str(appdata)
        env["OG_TEST_HOME"] = str(appdata)
    env.update(extra)
    return env


@pytest.fixture
def child_env():
    """Build the environment for a child Python process (worker / GUI script / --cli): ``make_child_env``."""
    return make_child_env


@pytest.fixture
def run_gui_script(og_tmp: Path, child_env):
    """Run ``tests/gui_scripts/<name>`` in a child interpreter (offscreen, isolated %APPDATA%).

    GUI code is never imported into the pytest process: Qt's teardown hangs once QtWebEngine has
    been imported, which is why GUI scripts use ``qt_helpers.end_process``.  The child prints a
    marker line on success; the test asserts on exit code + marker."""

    def run(name: str, marker: str, *args: str, timeout: float = 300, env_extra: dict | None = None):
        appdata = og_tmp / "appdata"
        appdata.mkdir(parents=True, exist_ok=True)
        env = child_env(appdata, **(env_extra or {}))
        cmd = [sys.executable, "-X", "utf8", str(GUI_SCRIPTS / name), *args]
        p = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, timeout=timeout)
        out = p.stdout.decode("utf-8", "replace")
        err = p.stderr.decode("utf-8", "replace")
        sys.stdout.write(out)
        if err.strip():
            sys.stderr.write(err)
        assert p.returncode == 0, f"{name} exited with {p.returncode}\n--- stdout ---\n{out}\n--- stderr ---\n{err}"
        assert marker in out, f"{name}: marker {marker!r} missing from stdout:\n{out}"
        return out

    return run
