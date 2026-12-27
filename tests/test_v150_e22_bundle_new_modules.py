"""v1.5.0 E22 bundle spec & app_slimmer protection tests for new v1.5.0 live modules.

Verifies:
1. ``cozone.core.public_pooled_http`` and ``cozone.gui.studio.video_viewport`` are explicitly
   declared in ``PROTECTED_LIVE_RUNTIME_MODULES`` and synchronized 1:1 across ``COZONE.spec``,
   ``COZONE-macos.spec``, and ``cozone/core/app_slimmer.py``.
2. All 39 retired/dead modules (27 ``RETIRED_UI_MODULES`` + 12 ``DEAD_RUNTIME_MODULES``) and
   10 ``DEV_TOOL_EXCLUDES`` remain strictly excluded so installer size stays ``< 495 MB``
   (``~489 MB``), with zero overlap against ``PROTECTED_LIVE_RUNTIME_MODULES``.
3. Both ``COZONE.spec`` and ``COZONE-macos.spec`` explicitly protect present v1.5.0 live
   modules in ``hiddenimports`` / ``a.pure`` across ``full`` and ``lite`` variants, and fail
   closed with ``SystemExit`` if a protected module is ever excluded or dropped from ``a.pure``.
4. Full compatibility with ``test_v130_s01_bundle_slim.py``, ``test_v100_win_bundle_slim.py``,
   and ``test_v100_macos_packaging.py`` including AST/dynamic reachability in both Wave-1
   (pre-merge) and Wave-2 (post-merge with optional-fallback callers), with zero top-level
   GUI import in ``cozone.core.app_slimmer``.
5. Pure LF, BOM-free UTF-8 hygiene, zero forbidden disclosure tokens, and 0 privacy-gate hits.
"""

from __future__ import annotations

import ast
import builtins
import importlib.metadata as py_metadata
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import types

import pytest

from cozone.core import app_slimmer
from tests.test_v100_win_bundle_slim import (
    compute_import_closure,
    discover_repo_modules,
    shipped_seed_modules,
)
from tests.test_v130_s01_bundle_slim import compute_enhanced_runtime_closure
from tools import privacy_gate, release_gate

ROOT = Path(__file__).resolve().parents[1]
WIN_SPEC_PATH = ROOT / "COZONE.spec"
MACOS_SPEC_PATH = ROOT / "COZONE-macos.spec"
SLIMMER_PATH = ROOT / "cozone" / "core" / "app_slimmer.py"
THIS_TEST_PATH = Path(__file__).resolve()

EXPECTED_PROTECTED_LIVE: tuple[str, ...] = (
    "cozone.core.public_pooled_http",
    "cozone.gui.studio.video_viewport",
)


# ====================================================================== Spec Evaluation Helpers


def _prepare_v150_spec_root(tmp_path: Path, *, include_new_modules: bool = True) -> Path:
    """Create a minimal spec root directory with optional v1.5.0 live module source files."""
    spec_root = tmp_path / "spec_root"
    (spec_root / "cozone" / "resources").mkdir(parents=True, exist_ok=True)
    (spec_root / "assets").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "cozone" / "__init__.py", spec_root / "cozone" / "__init__.py")
    if (ROOT / "assets" / "cozone.png").is_file():
        shutil.copy2(ROOT / "assets" / "cozone.png", spec_root / "assets" / "cozone.png")
    for res_name in (
        "builtin_ebook_sources.json",
        "p5_cover_mask.bin",
        "famelack_catalog.json.xz",
        "support-summary.json",
    ):
        src = ROOT / "cozone" / "resources" / res_name
        if src.is_file():
            shutil.copy2(src, spec_root / "cozone" / "resources" / res_name)
    if include_new_modules:
        (spec_root / "cozone" / "core").mkdir(parents=True, exist_ok=True)
        (spec_root / "cozone" / "gui" / "studio").mkdir(parents=True, exist_ok=True)
        (spec_root / "cozone" / "core" / "__init__.py").write_text("", encoding="utf-8")
        (spec_root / "cozone" / "gui" / "__init__.py").write_text("", encoding="utf-8")
        (spec_root / "cozone" / "gui" / "studio" / "__init__.py").write_text("", encoding="utf-8")
        (spec_root / "cozone" / "core" / "public_pooled_http.py").write_text(
            "POOL_CONNECTIONS = 64\nPOOL_MAXSIZE = 64\n",
            encoding="utf-8",
        )
        (spec_root / "cozone" / "gui" / "studio" / "video_viewport.py").write_text(
            'ASPECT_MODES = ("fit", "fill", "16:9", "4:3", "21:9")\n',
            encoding="utf-8",
        )
    return spec_root


def _evaluate_spec_file(
    spec_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    lite: bool = False,
    include_new_modules: bool = True,
    collect_includes_protected: bool = False,
    omit_pure_modules: tuple[str, ...] = (),
    source_override: str | None = None,
) -> dict[str, object]:
    """Execute ``COZONE.spec`` or ``COZONE-macos.spec`` in an isolated stubbed PyInstaller namespace."""
    is_macos = "macos" in spec_path.name.lower()
    spec_source = source_override if source_override is not None else spec_path.read_text(encoding="utf-8-sig")
    code = compile(spec_source, str(spec_path), "exec")

    spec_root = _prepare_v150_spec_root(tmp_path, include_new_modules=include_new_modules)
    work_dir = tmp_path / f"work-{'macos' if is_macos else 'win'}-{'lite' if lite else 'full'}"
    work_dir.mkdir(parents=True, exist_ok=True)
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / "deno.exe").write_bytes(b"MZ-fake-deno")
    (scripts_dir / "deno").write_bytes(b"\x7fELF-fake-deno")

    monkeypatch.setenv("OG_LITE", "1" if lite else "0")
    monkeypatch.setenv("OG_MEDIA_BACKEND", "ffmpeg")
    monkeypatch.delenv("COZONE_BUILD_VARIANT", raising=False)
    monkeypatch.delenv("OG_MACOS_ARCH", raising=False)

    real_version = py_metadata.version
    pinned = {"deno": "2.9.8", "yt-dlp-ejs": "0.8.0", "libtorrent": "2.0.15"}

    def fake_version(name: str) -> str:
        key = name.lower().replace("_", "-")
        return pinned.get(key) or real_version(name)

    monkeypatch.setattr(py_metadata, "version", fake_version)
    monkeypatch.setattr(
        sysconfig,
        "get_path",
        lambda key, *a, **kw: str(scripts_dir) if key == "scripts" else "",
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: types.SimpleNamespace(stdout="deno 2.9.8 (release, x86_64)\n", stderr="", returncode=0),
    )

    cozone_collected = [
        "cozone",
        "cozone.core",
        "cozone.core.app_slimmer",
        "cozone.engines.bt_engine",
        "cozone.engines.bt_session",
        "cozone.gui.studio.window",
        "cozone.gui.studio.page_ebook",
        *app_slimmer.RETIRED_UI_MODULES,
        *app_slimmer.DEAD_RUNTIME_MODULES,
    ]
    if collect_includes_protected:
        cozone_collected.extend(EXPECTED_PROTECTED_LIVE)

    fake_hooks = types.ModuleType("PyInstaller.utils.hooks")
    fake_hooks.collect_submodules = lambda pkg: (
        list(cozone_collected) if pkg == "cozone" else [pkg, f"{pkg}.version"]
    )
    fake_hooks.collect_data_files = lambda pkg, **_kw: [(str(scripts_dir), f"{pkg}/data")]
    fake_hooks.copy_metadata = lambda proj: [
        (str(scripts_dir), f"{proj.replace('-', '_')}-{fake_version(proj)}.dist-info")
    ]

    fake_verinfo = types.ModuleType("PyInstaller.utils.win32.versioninfo")
    for cls_name in (
        "FixedFileInfo",
        "StringFileInfo",
        "StringStruct",
        "StringTable",
        "VarFileInfo",
        "VarStruct",
        "VSVersionInfo",
    ):
        setattr(fake_verinfo, cls_name, lambda *a, _n=cls_name, **kw: (_n, a, kw))

    monkeypatch.setitem(sys.modules, "PyInstaller", types.ModuleType("PyInstaller"))
    monkeypatch.setitem(sys.modules, "PyInstaller.utils", types.ModuleType("PyInstaller.utils"))
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.hooks", fake_hooks)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.win32", types.ModuleType("PyInstaller.utils.win32"))
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.win32.versioninfo", fake_verinfo)

    fake_pefile = types.ModuleType("pefile")
    fake_pefile.DIRECTORY_ENTRY = {
        "IMAGE_DIRECTORY_ENTRY_IMPORT": 1,
        "IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT": 13,
    }

    class _FakePE:
        def __init__(self, *_a, **_kw):
            self.DIRECTORY_ENTRY_IMPORT = []
            self.DIRECTORY_ENTRY_DELAY_IMPORT = []

        def parse_data_directories(self, **_kw):
            return None

    fake_pefile.PE = _FakePE
    monkeypatch.setitem(sys.modules, "pefile", fake_pefile)

    fake_py_binary = Path(sys.prefix) / "python312_stub.dll"
    omit_set = set(omit_pure_modules)

    class _FakeAnalysis:
        def __init__(self, scripts, pathex, hiddenimports, datas, excludes, **kwargs):
            self.scripts = list(scripts)
            self.pathex = list(pathex)
            self.hiddenimports = list(hiddenimports)
            self.excludes = list(excludes)
            self.kwargs = kwargs
            self.pure = [
                (name, f"{name}.py", "PYMODULE")
                for name in hiddenimports
                if not name.startswith("libtorrent") and name not in omit_set
            ]
            self.binaries = [("python312.dll", str(fake_py_binary), "BINARY")]
            self.datas = [(dst, src, "DATA") for src, dst in datas]
            if not lite:
                self.binaries.append((r"libtorrent\__init__.pyd", str(fake_py_binary), "EXTENSION"))

    real_import = builtins.__import__

    def _fast_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "v026_native_assets":
            mod = types.ModuleType("v026_native_assets")
            mod.packaging_inputs = lambda _here: [
                (str(ROOT / "cozone/resources/media_observer.js"), "cozone/resources"),
                (str(ROOT / "cozone/resources/platform-capabilities.json"), "cozone/resources"),
            ]
            mod.is_pinned_runtime_binary = lambda *_a, **_kw: True
            return mod
        if name == "make_icns":
            mod = types.ModuleType("make_icns")

            def _fake_write_icns(_src, dst, **_kw):
                dst_path = Path(dst)
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                dst_path.write_bytes(b"icns\x00\x00\x00\x08")
                return dst_path

            mod.write_icns = _fake_write_icns
            return mod
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _fast_import)

    ns: dict[str, object] = {
        "__name__": "__cozone_e22_spec_test__",
        "SPECPATH": str(spec_root),
        "workpath": str(work_dir),
        "Analysis": _FakeAnalysis,
        "PYZ": lambda pure: ("PYZ", len(pure)),
        "EXE": lambda *a, **kw: ("EXE", a, kw),
        "COLLECT": lambda *a, **kw: ("COLLECT", a, kw),
        "BUNDLE": lambda *a, **kw: ("BUNDLE", a, kw),
    }
    saved_sys_path = list(sys.path)
    try:
        exec(code, ns)
    finally:
        sys.path[:] = saved_sys_path
    return ns


# ====================================================================== 1. Cross-File Sync & 39-Module Budget


def test_protected_live_modules_and_39_pruned_modules_synced_across_specs_and_slimmer() -> None:
    win_lists = app_slimmer.load_spec_pruning_lists(WIN_SPEC_PATH)
    mac_lists = app_slimmer.load_spec_pruning_lists(MACOS_SPEC_PATH)

    assert app_slimmer.PROTECTED_LIVE_RUNTIME_MODULES == EXPECTED_PROTECTED_LIVE
    assert win_lists["PROTECTED_LIVE_RUNTIME_MODULES"] == EXPECTED_PROTECTED_LIVE
    assert mac_lists["PROTECTED_LIVE_RUNTIME_MODULES"] == EXPECTED_PROTECTED_LIVE
    assert len(EXPECTED_PROTECTED_LIVE) == len(set(EXPECTED_PROTECTED_LIVE))

    # All 39 retired/dead modules + 10 dev excludes + 1 kept .qm stay strictly synchronized
    assert win_lists["RETIRED_UI_MODULES"] == mac_lists["RETIRED_UI_MODULES"] == app_slimmer.RETIRED_UI_MODULES
    assert win_lists["DEAD_RUNTIME_MODULES"] == mac_lists["DEAD_RUNTIME_MODULES"] == app_slimmer.DEAD_RUNTIME_MODULES
    assert win_lists["DEV_TOOL_EXCLUDES"] == mac_lists["DEV_TOOL_EXCLUDES"] == app_slimmer.DEV_TOOL_EXCLUDES
    assert win_lists["KEEP_QM"] == mac_lists["KEEP_QM"] == app_slimmer.KEPT_QT_TRANSLATIONS
    assert len(app_slimmer.RETIRED_UI_MODULES) == 27
    assert len(app_slimmer.DEAD_RUNTIME_MODULES) == 12
    assert len(app_slimmer.PRUNED_BUNDLE_MODULES) == 39

    # Zero overlap between protected live modules and any excluded list
    all_excluded = (
        *app_slimmer.RETIRED_UI_MODULES,
        *app_slimmer.DEAD_RUNTIME_MODULES,
        *app_slimmer.DEV_TOOL_EXCLUDES,
        "cozone.engines.bt_engine",
        "cozone.engines.bt_session",
        "libtorrent",
    )
    assert app_slimmer.find_protected_module_conflicts(all_excluded) == ()

    # Bundle pruning stats stay synced and preserve full ~550KB+ PYZ savings (< 495 MB installer gate)
    stats = app_slimmer.measure_bundle_pruning_stats(ROOT)
    assert stats.spec_synced is True
    assert stats.total_pruned_modules == 39
    assert stats.existing_module_count == 39
    assert stats.missing_modules == ()
    assert stats.protected_live_modules == EXPECTED_PROTECTED_LIVE
    assert stats.protected_live_conflicts == ()
    assert stats.source_bytes > 1_000_000
    assert stats.pyz_bytes > 550_000
    payload = stats.to_dict()
    assert payload["protected_live_count"] == 2
    assert payload["protected_live_modules"] == list(EXPECTED_PROTECTED_LIVE)
    assert payload["protected_live_conflicts"] == []

    # Cross-spec protection verifier passes cleanly
    report = app_slimmer.verify_spec_bundle_protection(WIN_SPEC_PATH, macos_spec_path=MACOS_SPEC_PATH)
    assert report["ok"] is True
    assert report["windows_synced"] is True
    assert report["macos_synced"] is True
    assert report["cross_spec_synced"] is True
    assert report["conflicts"] == ()
    assert report["retired_ui_count"] == 27
    assert report["dead_runtime_count"] == 12
    assert report["total_pruned_modules"] == 39


# ====================================================================== 2. Windows & macOS Spec Runtime Guards


@pytest.mark.parametrize("spec_path", [WIN_SPEC_PATH, MACOS_SPEC_PATH], ids=["win", "macos"])
@pytest.mark.parametrize("lite", [False, True], ids=["full", "lite"])
@pytest.mark.parametrize("collect_has_them", [False, True], ids=["injected_by_guard", "from_collect"])
def test_specs_protect_v150_live_modules_and_exclude_all_39_pruned_modules(
    spec_path: Path,
    lite: bool,
    collect_has_them: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ns = _evaluate_spec_file(
        spec_path,
        tmp_path,
        monkeypatch,
        lite=lite,
        include_new_modules=True,
        collect_includes_protected=collect_has_them,
    )
    hidden = list(ns["hidden"])
    hidden_set = set(hidden)
    excludes = set(ns["excludes"])
    pure_names = {entry[0] for entry in ns["a"].pure}

    assert ns["PROTECTED_LIVE_RUNTIME_MODULES"] == EXPECTED_PROTECTED_LIVE
    assert ns["_present_protected_live"] == EXPECTED_PROTECTED_LIVE

    for mod in EXPECTED_PROTECTED_LIVE:
        assert mod in hidden_set, f"{spec_path.name} missing protected module from hidden: {mod}"
        assert hidden.count(mod) == 1, f"{spec_path.name} duplicated protected module in hidden: {mod}"
        assert mod in pure_names, f"{spec_path.name} missing protected module from a.pure: {mod}"
        assert mod not in excludes, f"{spec_path.name} excluded protected module: {mod}"

    for pruned in app_slimmer.PRUNED_BUNDLE_MODULES:
        assert pruned in excludes, f"{spec_path.name} missing pruned module from excludes: {pruned}"
        assert not any(h == pruned or h.startswith(pruned + ".") for h in hidden_set), (
            f"{spec_path.name} leaked pruned module into hidden: {pruned}"
        )
        assert not any(p == pruned or p.startswith(pruned + ".") for p in pure_names), (
            f"{spec_path.name} leaked pruned module into a.pure: {pruned}"
        )


@pytest.mark.parametrize("spec_path", [WIN_SPEC_PATH, MACOS_SPEC_PATH], ids=["win", "macos"])
@pytest.mark.parametrize("bad_mod", EXPECTED_PROTECTED_LIVE)
def test_specs_fail_closed_if_protected_module_excluded_or_dropped_from_pyz(
    spec_path: Path,
    bad_mod: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = spec_path.read_text(encoding="utf-8-sig")

    # 1. Accidentally placing a protected live module into DEAD_RUNTIME_MODULES fails closed
    mutated_dead = raw.replace(
        '"cozone.gui.mw_input",',
        f'"cozone.gui.mw_input",\n    "{bad_mod}",',
        1,
    )
    assert mutated_dead != raw
    with pytest.raises(SystemExit, match="protected live runtime module"):
        _evaluate_spec_file(
            spec_path,
            tmp_path / "bad_dead",
            monkeypatch,
            lite=False,
            include_new_modules=True,
            source_override=mutated_dead,
        )

    # 2. Accidentally placing a protected live module directly into excludes fails closed
    mutated_excludes = raw.replace(
        '"tkinter",',
        f'"tkinter", "{bad_mod}",',
        1,
    )
    assert mutated_excludes != raw
    with pytest.raises(SystemExit, match="protected live runtime module"):
        _evaluate_spec_file(
            spec_path,
            tmp_path / "bad_excludes",
            monkeypatch,
            lite=False,
            include_new_modules=True,
            source_override=mutated_excludes,
        )

    # 3. Dropping a present protected live module from a.pure fails closed
    with pytest.raises(SystemExit, match="missing from bundle"):
        _evaluate_spec_file(
            spec_path,
            tmp_path / "bad_pure",
            monkeypatch,
            lite=False,
            include_new_modules=True,
            omit_pure_modules=(bad_mod,),
        )


# ====================================================================== 3. AST / Dynamic Reachability Compatibility


def test_wave2_synthetic_and_repo_ast_reachability_keep_protected_modules_live(tmp_path: Path) -> None:
    # A) Current repo closure remains 100% clean (0 overlap with 39 pruned, 0 unpruned dead)
    repo_mods, repo_reachable, _repo_graph = compute_enhanced_runtime_closure(ROOT)
    all_pruned = set(app_slimmer.PRUNED_BUNDLE_MODULES)
    assert not (repo_reachable & all_pruned)
    assert sorted(set(repo_mods) - repo_reachable - all_pruned) == []
    # In Wave 2 (once E09 & E18 are merged into ROOT), both live modules MUST be reachable
    for mod in EXPECTED_PROTECTED_LIVE:
        if mod in repo_mods:
            assert mod in repo_reachable, f"Wave-2 protected module {mod} not reachable in repo AST closure!"
            assert mod not in all_pruned

    # B) Simulated Wave-2 package tree using real cozone/core/app_slimmer.py + Wave-1 optional-fallback caller
    pkg = tmp_path / "cozone"
    core = pkg / "core"
    gui = pkg / "gui"
    studio = gui / "studio"
    studio.mkdir(parents=True)
    core.mkdir(parents=True)

    (tmp_path / "run_cozone.py").write_text("from cozone.__main__ import main\n", encoding="utf-8")
    (pkg / "__init__.py").write_text('__version__ = "1.5.0"\n', encoding="utf-8")
    (pkg / "__main__.py").write_text("from .gui.app import run_gui\n", encoding="utf-8")
    (core / "__init__.py").write_text("", encoding="utf-8")
    (core / "settings.py").write_text("def app_dir(): return None\n", encoding="utf-8")
    shutil.copy2(SLIMMER_PATH, core / "app_slimmer.py")
    (core / "public_pooled_http.py").write_text(
        "POOL_CONNECTIONS = 64\ndef fetch_pooled_document(url): return url\n",
        encoding="utf-8",
    )
    # Optional-None fallback caller (which test_v100_win_bundle_slim's is_optional_none_import_try skips)
    (core / "live_catalog.py").write_text(
        "try:\n"
        "    from .public_pooled_http import fetch_pooled_document\n"
        "except ImportError:\n"
        "    fetch_pooled_document = None\n",
        encoding="utf-8",
    )
    (gui / "__init__.py").write_text("", encoding="utf-8")
    (gui / "app.py").write_text("from .studio import window\n", encoding="utf-8")
    (studio / "__init__.py").write_text("", encoding="utf-8")
    (studio / "window.py").write_text(
        "from ...core import app_slimmer, live_catalog\n",
        encoding="utf-8",
    )
    (studio / "video_viewport.py").write_text(
        'ASPECT_MODES = ("fit", "fill", "16:9", "4:3", "21:9")\n',
        encoding="utf-8",
    )

    syn_mods = discover_repo_modules(tmp_path)
    syn_seeds = shipped_seed_modules(syn_mods)
    syn_reach_v100, _ = compute_import_closure(syn_mods, syn_seeds, current_version="1.5.0")
    _, syn_reach_v130, _ = compute_enhanced_runtime_closure(tmp_path)

    for mod in EXPECTED_PROTECTED_LIVE:
        assert mod in syn_reach_v100, f"test_v100 closure missed {mod}"
        assert mod in syn_reach_v130, f"test_v130 enhanced closure missed {mod}"
    assert sorted(set(syn_mods) - syn_reach_v130) == []


def test_app_slimmer_import_stays_headless_without_pyside6() -> None:
    code = (
        "import sys, cozone.core.app_slimmer as s; "
        "assert s.PROTECTED_LIVE_RUNTIME_MODULES == ("
        "'cozone.core.public_pooled_http', 'cozone.gui.studio.video_viewport'); "
        "bad = [m for m in sys.modules if m == 'PySide6' or m.startswith('PySide6.') "
        "or m == 'cozone.gui' or m.startswith('cozone.gui.')]; "
        "sys.exit(0 if not bad else 1)"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ====================================================================== 4. app_slimmer Protection Helpers


def test_app_slimmer_protection_helpers_and_drift_detection(tmp_path: Path) -> None:
    assert app_slimmer.is_protected_live_module("cozone.core.public_pooled_http") is True
    assert app_slimmer.is_protected_live_module("cozone.core.public_pooled_http.pool") is True
    assert app_slimmer.is_protected_live_module("cozone.gui.studio.video_viewport") is True
    assert app_slimmer.is_protected_live_module("cozone.gui.main_window") is False
    assert app_slimmer.is_protected_live_module("") is False

    # Conflict detection catches exact, ancestor, and submodule exclusions
    assert app_slimmer.find_protected_module_conflicts(["cozone.core.public_pooled_http"]) == (
        "cozone.core.public_pooled_http",
    )
    assert app_slimmer.find_protected_module_conflicts(["cozone.gui.studio"]) == (
        "cozone.gui.studio.video_viewport",
    )
    assert app_slimmer.find_protected_module_conflicts(["cozone.core.public_pooled_http.adapter"]) == (
        "cozone.core.public_pooled_http",
    )
    assert app_slimmer.find_protected_module_conflicts(app_slimmer.PRUNED_BUNDLE_MODULES) == ()

    # filter_prunable_modules strips protected modules & covering ancestors while keeping retired/dead ones
    filtered = app_slimmer.filter_prunable_modules(
        [
            "cozone.gui.main_window",
            "cozone.core.public_pooled_http",
            "cozone.gui.studio",
            "cozone.gui.studio.video_viewport",
            "cozone.db_module",
            "cozone.gui.main_window",
        ]
    )
    assert filtered == ("cozone.gui.main_window", "cozone.db_module")

    # probe_protected_live_module_specs matches actual presence on disk in both Wave 1 and Wave 2
    probe = app_slimmer.probe_protected_live_module_specs()
    assert set(probe) == set(EXPECTED_PROTECTED_LIVE)
    for mod in EXPECTED_PROTECTED_LIVE:
        expected_present = app_slimmer._module_source_path(ROOT, mod) is not None
        assert probe[mod] is expected_present

    # verify_spec_bundle_protection detects missing PROTECTED_LIVE_RUNTIME_MODULES, conflicts, and Win/macOS drift
    missing_protected_spec = tmp_path / "missing_protected.spec"
    missing_protected_spec.write_text(
        f"RETIRED_UI_MODULES = {app_slimmer.RETIRED_UI_MODULES!r}\n"
        f"DEAD_RUNTIME_MODULES = {app_slimmer.DEAD_RUNTIME_MODULES!r}\n"
        f"DEV_TOOL_EXCLUDES = {app_slimmer.DEV_TOOL_EXCLUDES!r}\n"
        f"KEEP_QM = {app_slimmer.KEPT_QT_TRANSLATIONS!r}\n",
        encoding="utf-8",
    )
    stats_missing = app_slimmer.measure_bundle_pruning_stats(ROOT, spec_path=missing_protected_spec)
    assert stats_missing.spec_synced is False
    report_missing = app_slimmer.verify_spec_bundle_protection(missing_protected_spec)
    assert report_missing["ok"] is False
    assert report_missing["windows_synced"] is False

    conflict_spec = tmp_path / "conflict.spec"
    conflict_spec.write_text(
        f"RETIRED_UI_MODULES = {app_slimmer.RETIRED_UI_MODULES!r}\n"
        f"DEAD_RUNTIME_MODULES = {(*app_slimmer.DEAD_RUNTIME_MODULES, 'cozone.core.public_pooled_http')!r}\n"
        f"DEV_TOOL_EXCLUDES = {app_slimmer.DEV_TOOL_EXCLUDES!r}\n"
        f"PROTECTED_LIVE_RUNTIME_MODULES = {EXPECTED_PROTECTED_LIVE!r}\n"
        f"KEEP_QM = {app_slimmer.KEPT_QT_TRANSLATIONS!r}\n",
        encoding="utf-8",
    )
    stats_conflict = app_slimmer.measure_bundle_pruning_stats(ROOT, spec_path=conflict_spec)
    assert stats_conflict.spec_synced is False
    assert stats_conflict.protected_live_conflicts == ("cozone.core.public_pooled_http",)
    report_conflict = app_slimmer.verify_spec_bundle_protection(WIN_SPEC_PATH, macos_spec_path=conflict_spec)
    assert report_conflict["ok"] is False
    assert report_conflict["windows_synced"] is True
    assert report_conflict["macos_synced"] is False
    assert report_conflict["cross_spec_synced"] is False
    assert report_conflict["conflicts"] == ("cozone.core.public_pooled_http",)


# ====================================================================== 5. Hygiene, Encoding & Privacy Gate


def test_e22_owned_files_lf_encoding_zero_disclosure_and_privacy_gate(tmp_path: Path) -> None:
    owned = (WIN_SPEC_PATH, MACOS_SPEC_PATH, SLIMMER_PATH, THIS_TEST_PATH)
    staged = tmp_path / "e22_privacy_stage"
    staged.mkdir()

    for path in owned:
        assert path.is_file(), f"Missing E22 owned file: {path}"
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must remain BOM-free UTF-8"
        assert b"\r\n" not in raw, f"{path.name} must preserve pure LF line endings"
        text = raw.decode("utf-8")
        hits = release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text)
        assert hits == [], f"Forbidden disclosure hit(s) in {path.name}: {hits}"
        rel = path.relative_to(ROOT)
        dst = staged / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)

    needles = privacy_gate.words() or [b"localownercheck"]
    assert privacy_gate.scan_tree(staged, needles) == []

    words_file = tmp_path / "private_words.txt"
    extra = [w.decode("utf-8") for w in needles]
    user_word = os.environ.get("USERNAME", "")
    if len(user_word) >= 4:
        extra.append(user_word)
    words_file.write_text("\n".join(sorted(set(extra or ["localownercheck"]))) + "\n", encoding="utf-8")
    env = dict(os.environ, COZONE_PRIVATE_WORDS=str(words_file))
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "privacy_gate.py"), "--tree", str(staged)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "privacy gate: 0 hits" in proc.stdout
