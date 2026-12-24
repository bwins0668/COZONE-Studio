"""v1.3.0 S01 bundle slimming, dead PYZ pruning, and app_slimmer pruning stats tests.

Verifies:
1. Enhanced AST + dynamic-import reachability analysis (including local string-variable
   ``importlib.import_module`` bindings, ``_LAZY_EXPORTS``, ``MODULE_MAP``, and CLI/selfcheck
   entrypoints) proves every excluded module in ``COZONE.spec`` has zero runtime import path
   and zero unpruned dead ``cozone.*`` modules remain.
2. Every required Studio/CLI runtime module (``page_music``, ``music_downloader``,
   ``qing_music_provider``, ``qing_gateway``, ``free_music_hub``, ``music_live_clusters``,
   ``music_ytdlp_fallback``, ``aggregation_sources_dialog``, ``resource_direct_selfcheck``,
   shared multimedia/audio/config-backup helpers, and full-variant ``libtorrent``/BT) stays
   INCLUDED in ``COZONE.spec`` hidden imports.
3. PySide6 translation ``.qm`` locale filtering and unused plugin drops work cleanly in
   ``COZONE.spec`` without dropping essential runtime plugins or PDF/WebEngine components.
4. ``cozone.core.app_slimmer`` stays synchronized 1:1 with ``COZONE.spec`` and reports
   accurate source, bytecode, and compressed PYZ pruning statistics across real and
   synthetic directories.
5. Pure LF / BOM-free hygiene, zero forbidden disclosure tokens, and 0 privacy-gate hits.
"""

from __future__ import annotations

import ast
import marshal
from pathlib import Path
import subprocess
import sys
import zlib

import pytest

from cozone.core import app_slimmer
from tests.test_v100_win_bundle_slim import (
    _add_module_chain,
    _evaluate_cozone_spec,
    _package_of,
    _resolve_dynamic_string,
    discover_repo_modules,
    extract_module_imports,
    shipped_seed_modules,
)
from tools import privacy_gate, release_gate

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "COZONE.spec"
SLIMMER_PATH = ROOT / "cozone" / "core" / "app_slimmer.py"
THIS_TEST_PATH = Path(__file__).resolve()

NEW_RETIRED_UI_MODULES: tuple[str, ...] = (
    "cozone.gui.capture_guide",
    "cozone.gui.input_controller",
)
NEW_DEAD_RUNTIME_MODULES: tuple[str, ...] = (
    "cozone.core.podcast_rss",
    "cozone.core.site_session_base",
    "cozone.engines.secp256k1",
    "cozone.db_module",
)
NEW_PRUNED_MODULES: tuple[str, ...] = (*NEW_RETIRED_UI_MODULES, *NEW_DEAD_RUNTIME_MODULES)


# ====================================================================== Enhanced Reachability Analyzer


def _extract_var_bound_dynamic_imports(
    mod: str,
    path: Path,
    modules: dict[str, Path],
) -> set[str]:
    """Resolve ``var = 'cozone.x.y'; importlib.import_module(var)`` patterns within scopes."""
    source = path.read_text(encoding="utf-8-sig")
    tree = ast.parse(source, filename=str(path))
    curr_pkg = _package_of(mod, modules)
    extra: set[str] = set()

    def scan_scope(body: list[ast.stmt], inherited: dict[str, str]) -> None:
        bindings = dict(inherited)
        for stmt in body:
            if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        bindings[tgt.id] = stmt.value.value
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                bindings[stmt.target.id] = stmt.value.value

            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Call):
                    fn = ast.unparse(sub.func)
                    if fn in {
                        "import_module",
                        "importlib.import_module",
                        "_importlib.import_module",
                        "__import__",
                        "find_spec",
                        "importlib.util.find_spec",
                    }:
                        arg0 = sub.args[0] if sub.args else None
                        for kw in sub.keywords:
                            if kw.arg == "name" and arg0 is None:
                                arg0 = kw.value
                        if isinstance(arg0, ast.Name) and arg0.id in bindings:
                            resolved = _resolve_dynamic_string(
                                bindings[arg0.id], mod, modules, pkg_override=curr_pkg or None
                            )
                            if resolved in modules:
                                _add_module_chain(resolved, modules, extra)

            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scan_scope(stmt.body, bindings)

    scan_scope(tree.body, {})
    return extra


def compute_enhanced_runtime_closure(
    root: Path = ROOT,
) -> tuple[dict[str, Path], set[str], dict[str, set[str]]]:
    """Compute full static + dynamic (literal & variable-bound) import closure from shipped seeds."""
    modules = discover_repo_modules(root)
    seeds = shipped_seed_modules(modules)
    reachable: set[str] = set()
    graph: dict[str, set[str]] = {}
    queue = list(seeds)
    for seed in seeds:
        _add_module_chain(seed, modules, reachable)
    queue.extend(sorted(reachable))

    visited: set[str] = set()
    while queue:
        mod = queue.pop()
        if mod in visited or mod not in modules:
            continue
        visited.add(mod)
        edges = extract_module_imports(mod, modules[mod], modules)
        edges |= _extract_var_bound_dynamic_imports(mod, modules[mod], modules)
        graph[mod] = edges
        for dst in edges:
            if dst not in reachable:
                reachable.add(dst)
            if dst not in visited:
                queue.append(dst)
    return modules, reachable, graph


@pytest.fixture(scope="module")
def enhanced_closure():
    return compute_enhanced_runtime_closure(ROOT)


# ====================================================================== 1. Dead PYZ Pruning & Reachability


def test_every_pruned_and_newly_excluded_module_has_zero_runtime_import_path(enhanced_closure) -> None:
    modules, reachable, graph = enhanced_closure
    spec_lists = app_slimmer.load_spec_pruning_lists(SPEC_PATH)
    retired = spec_lists["RETIRED_UI_MODULES"]
    dead = spec_lists["DEAD_RUNTIME_MODULES"]

    # Newly added v1.3.0 S01 modules are registered in the expected groups
    for mod in NEW_RETIRED_UI_MODULES:
        assert mod in retired, f"missing newly retired UI module in COZONE.spec: {mod}"
    for mod in NEW_DEAD_RUNTIME_MODULES:
        assert mod in dead, f"missing newly pruned dead module in COZONE.spec: {mod}"

    # No duplicates and no overlap between RETIRED_UI_MODULES and DEAD_RUNTIME_MODULES
    assert len(retired) == len(set(retired))
    assert len(dead) == len(set(dead))
    assert not (set(retired) & set(dead))

    # Every pruned module still exists as a source .py file (legacy tests import them) and is 100% unreachable
    all_pruned = (*retired, *dead)
    for mod in all_pruned:
        assert mod in modules and modules[mod].is_file(), f"pruned module missing from source repo: {mod}"
        if mod in reachable:
            importers = sorted(src for src, dsts in graph.items() if mod in dsts)
            pytest.fail(f"Pruned module {mod} is runtime-reachable via {importers}")

    # Zero unpruned runtime-unreachable modules remain across the entire cozone package
    unpruned_dead = sorted(set(modules) - reachable - set(all_pruned))
    assert unpruned_dead == [], f"Found unpruned runtime-unreachable modules: {unpruned_dead}"


def test_dynamic_local_variable_music_modules_remain_reachable(enhanced_closure) -> None:
    _modules, reachable, graph = enhanced_closure
    # Dynamically loaded via importlib.import_module(mod_name) in free_music_hub & music_lossless_router
    assert "cozone.core.music_live_clusters" in reachable
    assert "cozone.core.music_ytdlp_fallback" in reachable
    assert "cozone.core.music_live_clusters" in graph["cozone.core.free_music_hub"]
    assert "cozone.core.music_live_clusters" in graph["cozone.core.music_lossless_router"]
    assert "cozone.core.music_ytdlp_fallback" in graph["cozone.core.free_music_hub"]


# ====================================================================== 2. Required Runtime Modules & Spec Filters


@pytest.mark.parametrize("lite", [False, True], ids=["full", "lite"])
def test_required_studio_cli_runtime_modules_stay_included_in_spec(
    lite: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ns = _evaluate_cozone_spec(tmp_path, monkeypatch, lite=lite)
    hidden = set(ns["hidden"])
    excludes = set(ns["excludes"])

    # Every newly pruned module is excluded from hiddenimports and present in excludes
    for mod in NEW_PRUNED_MODULES:
        assert mod in excludes, f"{mod} missing from COZONE.spec excludes"
        assert not any(h == mod or h.startswith(mod + ".") for h in hidden), f"{mod} leaked into hiddenimports"

    # Required Studio / Music / CLI / Selfcheck runtime modules MUST remain included
    required_both_variants = {
        "cozone.gui.studio.window",
        "cozone.gui.studio.page_music",
        "cozone.gui.studio.page_discover",
        "cozone.gui.studio.page_library",
        "cozone.gui.studio.page_cinema",
        "cozone.gui.studio.page_live",
        "cozone.gui.studio.page_ebook",
        "cozone.gui.studio.page_control_center",
        "cozone.core.music_downloader",
        "cozone.core.qing_music_provider",
        "cozone.core.qing_gateway",
        "cozone.core.free_music_hub",
        "cozone.core.music_live_clusters",
        "cozone.core.music_ytdlp_fallback",
        "cozone.core.music_lossless_router",
        "cozone.core.podcast_provider",
        "cozone.core.resource_direct_selfcheck",
        "cozone.core.app_slimmer",
        "cozone.gui.aggregation_sources_dialog",
        # Verified active runtime shared helpers & config-backup/diagnostics dependencies
        "cozone.gui.audio_routing",
        "cozone.gui.music_player",
        "cozone.gui.music_workspace",
        "cozone.gui.music_playlist_loader",
        "cozone.gui.library_dialog",
        "cozone.gui.mw_health",
        "cozone.gui.mw_resource_search",
        "cozone.core.music_playlists",
        "cozone.core.music_genre_taxonomy",
        "cozone.core.music_taste_profile",
        "cozone.core.music_library_store",
        "cozone.core.music_playback",
        "cozone.core.music_favorites",
        "cozone.core.cue_sheet",
    }
    missing = sorted(required_both_variants - hidden)
    assert not missing, f"Required runtime modules missing from hiddenimports ({lite=}): {missing}"
    wrongly_excluded = sorted(required_both_variants & excludes)
    assert not wrongly_excluded, f"Required runtime modules found in excludes ({lite=}): {wrongly_excluded}"

    # BT / libtorrent stays included in full and excluded in lite
    bt_mods = {"libtorrent", "cozone.engines.bt_engine", "cozone.engines.bt_session"}
    if lite:
        assert not (bt_mods & hidden)
        assert bt_mods <= excludes
    else:
        assert bt_mods <= hidden
        assert not (bt_mods & excludes)


def test_pyside6_translation_and_unused_plugin_filters_in_spec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ns = _evaluate_cozone_spec(tmp_path, monkeypatch, lite=False)
    keep_fn = ns["_keep"]

    # Translations: keep only qtbase_zh_CN.qm (strictly aligned with app.py & test_v100_win_bundle_slim.py)
    assert ns["KEEP_QM"] == ("qtbase_zh_cn.qm",)
    assert keep_fn(("PySide6/translations/qtbase_zh_CN.qm", "", "DATA")) is True
    for dropped_qm in (
        "PySide6/translations/qtbase_fr.qm",
        "PySide6/translations/qtbase_de.qm",
        "PySide6/translations/qtbase_ja.qm",
        "PySide6/translations/qtbase_zh_TW.qm",
        "PySide6/translations/qt_en.qm",
        "PySide6/translations/qtwebengine_zh_CN.qm",
        "PySide6/translations/designer_zh_CN.qm",
    ):
        assert keep_fn((dropped_qm, "", "DATA")) is False, f"expected unused translation dropped: {dropped_qm}"

    # Unused PySide6 plugin subdirectories dropped by COMMON_DROP
    for dropped_plugin in (
        "PySide6/plugins/geoservices/qtgeoservices_osm.dll",
        "PySide6/plugins/geoservices/qtgeoservices_itemsoverlay.dll",
        "PySide6/plugins/scxmldatamodel/qscxmlecmascriptdatamodel.dll",
        "PySide6/plugins/vectorimageformats/qlottievectorimage.dll",
        "PySide6/plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll",
    ):
        assert keep_fn((dropped_plugin, "", "BINARY")) is False, f"expected unused plugin dropped: {dropped_plugin}"

    # Essential runtime plugins and PDF/WebEngine DLLs stay preserved
    for kept_bin in (
        "PySide6/plugins/platforms/qwindows.dll",
        "PySide6/plugins/multimedia/ffmpegmediaplugin.dll",
        "PySide6/plugins/imageformats/qjpeg.dll",
        "PySide6/plugins/imageformats/qwebp.dll",
        "PySide6/plugins/iconengines/qsvgicon.dll",
        "PySide6/Qt6Pdf.dll",
        "PySide6/Qt6PdfWidgets.dll",
        "PySide6/Qt6WebEngineCore.dll",
    ):
        assert keep_fn((kept_bin, "", "BINARY")) is True, f"expected essential binary kept: {kept_bin}"


# ====================================================================== 3. app_slimmer Sync & Pruning Stats


def test_app_slimmer_sync_with_spec_and_accurate_pruning_stats(tmp_path: Path) -> None:
    spec_lists = app_slimmer.load_spec_pruning_lists(SPEC_PATH)
    assert spec_lists["RETIRED_UI_MODULES"] == app_slimmer.RETIRED_UI_MODULES
    assert spec_lists["DEAD_RUNTIME_MODULES"] == app_slimmer.DEAD_RUNTIME_MODULES
    assert spec_lists["DEV_TOOL_EXCLUDES"] == app_slimmer.DEV_TOOL_EXCLUDES
    assert spec_lists["KEEP_QM"] == app_slimmer.KEPT_QT_TRANSLATIONS
    assert app_slimmer.PRUNED_BUNDLE_MODULES == (
        *app_slimmer.RETIRED_UI_MODULES,
        *app_slimmer.DEAD_RUNTIME_MODULES,
    )

    stats = app_slimmer.measure_bundle_pruning_stats(ROOT)
    assert isinstance(stats, app_slimmer.BundlePruningStats)
    assert stats.spec_synced is True
    assert stats.retired_ui_count == len(app_slimmer.RETIRED_UI_MODULES) == 27
    assert stats.dead_runtime_count == len(app_slimmer.DEAD_RUNTIME_MODULES) == 12
    assert stats.dev_tool_exclude_count == len(app_slimmer.DEV_TOOL_EXCLUDES) == 10
    assert stats.total_pruned_modules == 39
    assert stats.existing_module_count == 39
    assert stats.missing_modules == ()

    # Cross-check exact source, optimize=2 bytecode, and zlib PYZ byte totals
    repo_mods = discover_repo_modules(ROOT)
    expected_src = 0
    expected_pyc = 0
    expected_pyz = 0
    for mod in app_slimmer.PRUNED_BUNDLE_MODULES:
        raw = repo_mods[mod].read_bytes()
        expected_src += len(raw)
        code = compile(raw.decode("utf-8-sig"), mod.replace(".", "/") + ".py", "exec", optimize=2)
        pyc = marshal.dumps(code)
        expected_pyc += len(pyc)
        expected_pyz += len(zlib.compress(pyc, 6))

    assert stats.source_bytes == expected_src
    assert stats.bytecode_bytes == expected_pyc
    assert stats.pyz_bytes == expected_pyz
    assert stats.source_kb == round(expected_src / 1024.0, 2)
    assert stats.bytecode_kb == round(expected_pyc / 1024.0, 2)
    assert stats.pyz_kb == round(expected_pyz / 1024.0, 2)
    assert stats.source_bytes > 1_000_000
    assert stats.pyz_bytes > 550_000

    payload = stats.to_dict()
    assert payload["total_pruned_modules"] == 39
    assert payload["existing_module_count"] == 39
    assert payload["pyz_bytes"] == expected_pyz
    assert payload["spec_synced"] is True
    assert payload["kept_qm_files"] == ["qtbase_zh_cn.qm"]

    # Frozen / non-source directory without COZONE.spec reports cleanly without raising
    empty_install = tmp_path / "frozen_dir"
    empty_install.mkdir()
    frozen_stats = app_slimmer.measure_bundle_pruning_stats(empty_install)
    assert frozen_stats.spec_synced is None
    assert frozen_stats.total_pruned_modules == 39
    assert frozen_stats.existing_module_count == 0
    assert len(frozen_stats.missing_modules) == 39
    assert frozen_stats.source_bytes == 0
    assert frozen_stats.pyz_bytes == 0

    # Spec drift is accurately detected
    drifted_spec = tmp_path / "drifted.spec"
    drifted_spec.write_text(
        'RETIRED_UI_MODULES = ("cozone.gui.main_window",)\n'
        'DEAD_RUNTIME_MODULES = ()\n'
        'DEV_TOOL_EXCLUDES = ()\n'
        'KEEP_QM = ("qtbase_zh_cn.qm",)\n',
        encoding="utf-8",
    )
    drifted_stats = app_slimmer.measure_bundle_pruning_stats(ROOT, spec_path=drifted_spec)
    assert drifted_stats.spec_synced is False


# ====================================================================== 4. Hygiene & Privacy Gate


def test_s01_owned_files_encoding_disclosure_and_privacy_gate(tmp_path: Path) -> None:
    owned = (SPEC_PATH, SLIMMER_PATH, THIS_TEST_PATH)
    spec_raw = SPEC_PATH.read_bytes()
    assert not spec_raw.startswith(b"\xef\xbb\xbf"), "COZONE.spec must remain BOM-free UTF-8"
    assert b"\r\n" not in spec_raw, "COZONE.spec must preserve pure LF line endings"

    staged = tmp_path / "s01_privacy_stage"
    staged.mkdir()
    for path in owned:
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
        hits = release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text)
        assert hits == [], f"Forbidden disclosure hit(s) in {path.name}: {hits}"
        rel = path.relative_to(ROOT)
        dst = staged / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)

    needles = privacy_gate.words() or [b"localownercheck"]
    assert privacy_gate.scan_tree(staged, needles) == []

    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(ROOT / "tools" / "privacy_gate.py"), "--tree", str(staged)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "privacy gate: 0 hits" in proc.stdout
