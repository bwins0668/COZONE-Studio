"""v1.0.0 Windows PyInstaller bundle dependency-closure audit & retired UI gate.

Verifies via a static + dynamic AST import-closure analyzer across ``run_cozone.py``,
``cozone/__main__.py`` (all CLI/worker/selfcheck modes), ``cozone/gui/app.py``, and
``cozone/gui/studio/**`` that:
1. Every module listed in ``COZONE.spec``'s ``RETIRED_UI_MODULES`` exists in the
   repository as a valid Python module under ``cozone/gui/`` (no stale names or
   duplicates).
2. Zero modules reachable from shipped runtime entrypoints (tracing both static
   ``import`` / ``from ... import`` statements and dynamic ``importlib.import_module`` /
   ``__import__`` / lazy-export registries) overlap ``RETIRED_UI_MODULES``.
3. ``COZONE.spec`` compiles cleanly and preserves ``build.ps1`` / ``test_frozen_smoke.py``
   invariants across both ``full`` (``OG_LITE=0``) and ``lite`` (``OG_LITE=1``) variants.
"""

from __future__ import annotations

import ast
import builtins
import marshal
import os
import subprocess
import sys
import types
import zlib
from pathlib import Path
from typing import Any

import pytest

import cozone

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "COZONE.spec"


# ====================================================================== AST Import-Closure Engine


def discover_repo_modules(root: Path = ROOT) -> dict[str, Path]:
    """Map dotted module names to source ``.py`` paths for ``run_cozone`` and ``cozone/**``."""
    modules: dict[str, Path] = {}
    entry = root / "run_cozone.py"
    if entry.is_file():
        modules["run_cozone"] = entry
    pkg_root = root / "cozone"
    for path in sorted(pkg_root.rglob("*.py")):
        rel = path.relative_to(root).with_suffix("")
        parts = list(rel.parts)
        mod_name = ".".join(parts[:-1]) if parts[-1] == "__init__" else ".".join(parts)
        modules[mod_name] = path
    return modules


def load_retired_ui_modules(spec_path: Path = SPEC_PATH) -> tuple[str, ...]:
    """Parse ``RETIRED_UI_MODULES`` from ``COZONE.spec`` via AST."""
    tree = ast.parse(spec_path.read_text(encoding="utf-8-sig"), filename=str(spec_path))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "RETIRED_UI_MODULES"
            for target in node.targets
        ):
            value = ast.literal_eval(node.value)
            assert isinstance(value, tuple), "RETIRED_UI_MODULES must be a tuple literal"
            assert all(isinstance(item, str) for item in value)
            return value
    raise AssertionError("RETIRED_UI_MODULES assignment not found in COZONE.spec")


def _is_package(mod: str, modules: dict[str, Path]) -> bool:
    path = modules.get(mod)
    return bool(path is not None and path.name == "__init__.py")


def _package_of(mod: str, modules: dict[str, Path]) -> str:
    if _is_package(mod, modules):
        return mod
    return mod.rsplit(".", 1)[0] if "." in mod else ""


def _resolve_relative(curr_mod: str, modules: dict[str, Path], level: int, module: str | None) -> str:
    parts = curr_mod.split(".")
    if not _is_package(curr_mod, modules):
        parts = parts[:-1]
    if level > 1:
        drop = level - 1
        parts = parts[:-drop] if drop <= len(parts) else []
    if module:
        parts.extend(module.split("."))
    return ".".join(parts)


def _add_module_chain(target: str, modules: dict[str, Path], out: set[str]) -> None:
    if not target:
        return
    parts = target.split(".")
    for idx in range(1, len(parts) + 1):
        prefix = ".".join(parts[:idx])
        if prefix in modules:
            out.add(prefix)


def is_optional_none_import_try(node: ast.Try) -> bool:
    """True when ``try: <single import> except ImportError: <alias = None>``."""
    if len(node.body) != 1 or not isinstance(node.body[0], (ast.Import, ast.ImportFrom)):
        return False
    if len(node.handlers) != 1 or node.orelse or node.finalbody:
        return False
    handler = node.handlers[0]
    if handler.type is None or ast.unparse(handler.type) not in {
        "ImportError",
        "ModuleNotFoundError",
        "(ImportError, ModuleNotFoundError)",
    }:
        return False
    bound_names = {alias.asname or alias.name.split(".")[0] for alias in node.body[0].names}
    if not handler.body:
        return False
    return all(
        isinstance(stmt, ast.Assign)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is None
        and all(isinstance(target, ast.Name) and target.id in bound_names for target in stmt.targets)
        for stmt in handler.body
    )


def _version_gated_dead_functions(mod: str, tree: ast.Module, current_version: str) -> set[str]:
    """Identify functions unreachable because ``SUPPORTED_PRODUCT_VERSIONS`` excludes ``current_version``."""
    if mod != "cozone.core.resource_direct_selfcheck":
        return set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "SUPPORTED_PRODUCT_VERSIONS"
            for target in node.targets
        ):
            supported = ast.literal_eval(node.value)
            if isinstance(supported, (tuple, list, set)) and current_version not in supported:
                return {"_execute_main_workflow"}
    return set()


def _resolve_dynamic_string(
    raw: str,
    curr_mod: str,
    modules: dict[str, Path],
    pkg_override: str | None = None,
) -> str:
    if raw.startswith("."):
        level = len(raw) - len(raw.lstrip("."))
        remainder = raw.lstrip(".") or None
        anchor = pkg_override if pkg_override else curr_mod
        if pkg_override and pkg_override in modules:
            parts = pkg_override.split(".")
            if level > 1:
                parts = parts[: -(level - 1)]
            if remainder:
                parts.extend(remainder.split("."))
            return ".".join(parts)
        return _resolve_relative(anchor, modules, level, remainder)
    return raw


def _extract_dict_module_refs(
    dict_node: ast.Dict,
    curr_mod: str,
    modules: dict[str, Path],
    out: set[str],
) -> None:
    """Extract module specs from lazy registries (`MODULE_MAP`, `_LAZY_EXPORTS`, `factories`, `REGISTRY`)."""
    pkg = _package_of(curr_mod, modules)
    for val in dict_node.values:
        cand: str | None = None
        if isinstance(val, ast.Constant) and isinstance(val.value, str):
            raw = val.value
            # Engine registry entries look like "bilibili_engine:BilibiliEngine"
            if ":" in raw and curr_mod == "cozone.engines":
                mod_part = raw.split(":", 1)[0]
                cand = f"{curr_mod}.{mod_part}"
            else:
                cand = _resolve_dynamic_string(raw, curr_mod, modules, pkg_override=pkg or None)
        elif (
            isinstance(val, ast.Tuple)
            and len(val.elts) == 2
            and isinstance(val.elts[0], ast.Constant)
            and isinstance(val.elts[0].value, str)
        ):
            cand = _resolve_dynamic_string(
                val.elts[0].value, curr_mod, modules, pkg_override=pkg or None
            )
        if cand and cand in modules:
            _add_module_chain(cand, modules, out)


def extract_module_imports(
    mod: str,
    path: Path,
    modules: dict[str, Path],
    *,
    current_version: str | None = None,
) -> set[str]:
    """Return all static and dynamic ``cozone.*`` / ``run_cozone`` imports from ``path``."""
    version = cozone.__version__ if current_version is None else current_version
    source = path.read_text(encoding="utf-8-sig")
    tree = ast.parse(source, filename=str(path))
    dead_funcs = _version_gated_dead_functions(mod, tree, version)
    targets: set[str] = set()
    curr_pkg = _package_of(mod, modules)

    # Platform descriptor engine specs dynamically loaded by cozone.engines.get_engine
    if mod == "cozone.core.platforms":
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if (
                        kw.arg == "engine"
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                        and ":" in kw.value.value
                    ):
                        eng_mod = kw.value.value.split(":", 1)[0]
                        cand = f"cozone.engines.{eng_mod}"
                        if cand in modules:
                            _add_module_chain(cand, modules, targets)

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in dead_funcs:
            return
        if isinstance(node, ast.If):
            test_code = ast.unparse(node.test)
            if test_code in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}:
                for orelse_stmt in node.orelse:
                    visit(orelse_stmt)
                return
        if isinstance(node, ast.Try) and is_optional_none_import_try(node):
            return

        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in modules or alias.name.startswith("cozone."):
                    _add_module_chain(alias.name, modules, targets)
        elif isinstance(node, ast.ImportFrom):
            base = (
                _resolve_relative(mod, modules, node.level, node.module)
                if node.level > 0
                else (node.module or "")
            )
            if base in modules or base.startswith("cozone"):
                _add_module_chain(base, modules, targets)
                for alias in node.names:
                    if alias.name == "*":
                        prefix = f"{base}."
                        for cand in modules:
                            if cand.startswith(prefix) and "." not in cand[len(prefix) :]:
                                _add_module_chain(cand, modules, targets)
                    else:
                        sub = f"{base}.{alias.name}" if base else alias.name
                        if sub in modules:
                            _add_module_chain(sub, modules, targets)
        elif isinstance(node, ast.Call):
            func_name = ast.unparse(node.func)
            if func_name in {
                "import_module",
                "importlib.import_module",
                "_importlib.import_module",
                "__import__",
                "find_spec",
                "importlib.util.find_spec",
            }:
                arg0 = node.args[0] if node.args else None
                pkg_arg = node.args[1] if len(node.args) >= 2 else None
                for kw in node.keywords:
                    if kw.arg == "name" and arg0 is None:
                        arg0 = kw.value
                    elif kw.arg == "package":
                        pkg_arg = kw.value
                pkg_str: str | None = None
                if isinstance(pkg_arg, ast.Constant) and isinstance(pkg_arg.value, str):
                    pkg_str = pkg_arg.value
                elif isinstance(pkg_arg, ast.Name) and pkg_arg.id == "__package__":
                    pkg_str = curr_pkg
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    resolved = _resolve_dynamic_string(
                        arg0.value, mod, modules, pkg_override=pkg_str
                    )
                    if resolved in modules or resolved.startswith("cozone."):
                        _add_module_chain(resolved, modules, targets)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Dict):
            names: set[str] = set()
            if isinstance(node, ast.Assign):
                names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            elif isinstance(node.target, ast.Name):
                names = {node.target.id}
            if names & {"_LAZY_EXPORTS", "MODULE_MAP", "factories", "REGISTRY"}:
                _extract_dict_module_refs(node.value, mod, modules, targets)

        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return targets


def shipped_seed_modules(modules: dict[str, Path]) -> tuple[str, ...]:
    """Return all shipped runtime entrypoint seeds (`run_cozone`, `__main__`, `app`, `studio/**`)."""
    seeds = ["run_cozone", "cozone.__main__", "cozone.gui.app"]
    seeds.extend(
        sorted(
            name
            for name in modules
            if name == "cozone.gui.studio" or name.startswith("cozone.gui.studio.")
        )
    )
    return tuple(dict.fromkeys(s for s in seeds if s in modules))


def compute_import_closure(
    modules: dict[str, Path],
    seeds: tuple[str, ...] | list[str],
    *,
    current_version: str | None = None,
) -> tuple[set[str], dict[str, set[str]]]:
    """Compute transitive import closure and adjacency map starting from ``seeds``."""
    graph: dict[str, set[str]] = {}
    reachable: set[str] = set()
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
        edges = extract_module_imports(
            mod, modules[mod], modules, current_version=current_version
        )
        graph[mod] = edges
        for dst in edges:
            if dst not in reachable:
                reachable.add(dst)
            if dst not in visited:
                queue.append(dst)
    return reachable, graph


@pytest.fixture(scope="module")
def repo_closure_data():
    modules = discover_repo_modules(ROOT)
    retired = load_retired_ui_modules(SPEC_PATH)
    seeds = shipped_seed_modules(modules)
    reachable, graph = compute_import_closure(modules, seeds)
    return modules, retired, seeds, reachable, graph


# ====================================================================== Contract Gates


def test_retired_ui_modules_exist_and_have_no_duplicates_or_stale_names(repo_closure_data):
    modules, retired, _seeds, _reachable, _graph = repo_closure_data
    assert len(retired) >= 25, f"expected expanded RETIRED_UI_MODULES, got {len(retired)}"
    assert len(retired) == len(set(retired)), "duplicate module in RETIRED_UI_MODULES"
    assert "cozone.gui.ui" not in retired, "stale non-existent cozone.gui.ui must not remain"

    missing = [mod for mod in retired if mod not in modules or not modules[mod].is_file()]
    assert not missing, f"non-existent modules in RETIRED_UI_MODULES: {missing}"
    non_gui = [mod for mod in retired if not mod.startswith("cozone.gui.")]
    assert not non_gui, f"RETIRED_UI_MODULES must only target cozone.gui.*: {non_gui}"

    src_bytes = sum(modules[mod].stat().st_size for mod in retired)
    pyc_bytes = sum(
        len(
            marshal.dumps(
                compile(
                    modules[mod].read_text(encoding="utf-8-sig"),
                    mod.replace(".", "/") + ".py",
                    "exec",
                    optimize=2,
                )
            )
        )
        for mod in retired
    )
    pyz_bytes = sum(
        len(
            zlib.compress(
                marshal.dumps(
                    compile(
                        modules[mod].read_text(encoding="utf-8-sig"),
                        mod.replace(".", "/") + ".py",
                        "exec",
                        optimize=2,
                    )
                ),
                6,
            )
        )
        for mod in retired
    )
    assert src_bytes >= 950_000, f"expected >= 950 KB retired source, got {src_bytes}"
    assert pyc_bytes >= 1_250_000, f"expected >= 1.25 MB retired bytecode, got {pyc_bytes}"
    assert pyz_bytes >= 500_000, f"expected >= 500 KB retired PYZ payload, got {pyz_bytes}"


def test_zero_reachable_modules_overlap_retired_ui_modules(repo_closure_data):
    _modules, retired, _seeds, reachable, graph = repo_closure_data
    retired_set = set(retired)

    direct_overlap = sorted(
        mod
        for mod in reachable
        if mod in retired_set or any(mod.startswith(old + ".") for old in retired_set)
    )
    if direct_overlap:
        importers = {
            bad: sorted(src for src, dsts in graph.items() if bad in dsts)
            for bad in direct_overlap
        }
        pytest.fail(
            f"Shipped import closure overlaps RETIRED_UI_MODULES: {direct_overlap}; "
            f"importers={importers}"
        )


def test_closure_covers_all_cli_entrypoints_dynamic_registries_and_shared_helpers(
    repo_closure_data,
):
    _modules, retired, _seeds, reachable, _graph = repo_closure_data
    retired_set = set(retired)

    # 1. CLI / helper sub-entrypoints dispatched from cozone/__main__.py
    expected_cli_targets = {
        "cozone.core.external_test_profile",
        "cozone.core.worker",
        "cozone.core.worker_proc",
        "cozone.core.updater",
        "cozone.engines.dy_service",
        "cozone.core.media_transport",
        "cozone.core.resource_selfcheck_worker",
        "cozone.core.resource_parse_worker",
        "cozone.core.resource_browser_worker",
        "cozone.core.resource_regex_worker",
        "cozone.core.resource_fetch_worker",
        "cozone.core.resource_bt",
        "cozone.core.local_kernel_check_worker",
        "cozone.core.result_reveal_worker",
        "cozone.core.result_probe_worker",
        "cozone.core.path_preview_worker",
        "cozone.core.qing_gateway",
        "cozone.core.qing_music_provider",
    }
    assert expected_cli_targets <= reachable

    # 2. Dynamically imported engines, aggregation providers, and Studio lazy pages/sections
    expected_dynamic_targets = {
        "cozone.engines.bilibili_engine",
        "cozone.engines.youtube_engine",
        "cozone.engines.douyin_engine",
        "cozone.core.book_providers",
        "cozone.core.ebook_exporter",
        "cozone.core.ebook_hub",
        "cozone.core.ebook_store",
        "cozone.core.opds_provider",
        "cozone.core.wikisource_provider",
        "cozone.gui.studio.accounts_overlay",
        "cozone.gui.studio.ebook_discover_section",
        "cozone.gui.studio.ebook_export_dialog",
        "cozone.gui.studio.ebook_pdf_view",
        "cozone.gui.studio.ebook_reflow_view",
        "cozone.gui.studio.ebook_shelf_section",
        "cozone.gui.studio.ebook_widgets",
        "cozone.gui.studio.page_capture",
        "cozone.gui.studio.page_control_center",
        "cozone.gui.studio.page_discover",
        "cozone.gui.studio.page_ebook",
        "cozone.gui.studio.page_library",
        "cozone.gui.studio.page_live",
        "cozone.gui.studio.page_sniff",
        "cozone.gui.studio.page_subscriptions",
        "cozone.gui.studio.page_transfers",
        "cozone.gui.studio.javdb_workspace",
        "cozone.gui.studio.comic_section",
        "cozone.gui.studio.vhub_section",
    }
    assert expected_dynamic_targets <= reachable

    # 3. Shared non-Studio GUI helpers imported by Studio / app.py / selfcheck MUST NOT be retired
    shared_gui_helpers = {
        "cozone.gui.task_model",
        "cozone.gui.library_restore",
        "cozone.gui.resource_search_dialog",
        "cozone.gui.simple_collection",
        "cozone.gui.ebook_workspace",
        "cozone.gui.cookie_dialog",
        "cozone.gui.cnhifi_login_dialog",
        "cozone.gui.bt_files_dialog",
        "cozone.gui.viewer_media",
        "cozone.gui.qthreads",
        "cozone.gui.thumbs",
        "cozone.gui.mw_health",
        "cozone.gui.mw_input",
        "cozone.gui.mw_resource_search",
        "cozone.gui.media_capabilities_dialog",
    }
    assert not (shared_gui_helpers & retired_set)
    # Every shared helper imported by Studio/app/selfcheck (all except standalone cookie/capabilities/detached mw_input)
    assert (
        shared_gui_helpers
        - {"cozone.gui.cookie_dialog", "cozone.gui.media_capabilities_dialog", "cozone.gui.mw_input"}
    ) <= reachable


def test_closure_analyzer_detects_static_relative_and_dynamic_imports_on_synthetic_pkg(tmp_path):
    pkg = tmp_path / "cozone"
    gui = pkg / "gui"
    studio = gui / "studio"
    studio.mkdir(parents=True)

    (tmp_path / "run_cozone.py").write_text("from cozone.__main__ import main\n", encoding="utf-8")
    (pkg / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (pkg / "__main__.py").write_text(
        "import importlib\n"
        "from .gui.app import run_gui\n"
        "def f():\n"
        '    importlib.import_module("cozone.gui.dyn_target")\n',
        encoding="utf-8",
    )
    (gui / "__init__.py").write_text("", encoding="utf-8")
    (gui / "app.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from . import tc_only\n"
        "try:\n"
        "    from .optional_retired import helper\n"
        "except ImportError:\n"
        "    helper = None\n"
        "from .studio import window\n",
        encoding="utf-8",
    )
    (gui / "dyn_target.py").write_text("x = 1\n", encoding="utf-8")
    (gui / "tc_only.py").write_text("x = 1\n", encoding="utf-8")
    (gui / "optional_retired.py").write_text("def helper(): pass\n", encoding="utf-8")
    (gui / "dunder_target.py").write_text("x = 1\n", encoding="utf-8")
    (gui / "lazy_target.py").write_text("class W: pass\n", encoding="utf-8")
    (gui / "unreached_legacy.py").write_text("x = 1\n", encoding="utf-8")
    (studio / "__init__.py").write_text("", encoding="utf-8")
    (studio / "window.py").write_text(
        "import importlib\n"
        '_LAZY_EXPORTS = {"W": ("..lazy_target", "W")}\n'
        "def g():\n"
        '    __import__("cozone.gui.dunder_target")\n',
        encoding="utf-8",
    )

    mods = discover_repo_modules(tmp_path)
    seeds = shipped_seed_modules(mods)
    reach, _ = compute_import_closure(mods, seeds, current_version="1.0.0")

    assert "cozone.gui.dyn_target" in reach
    assert "cozone.gui.dunder_target" in reach
    assert "cozone.gui.lazy_target" in reach
    assert "cozone.gui.tc_only" not in reach
    assert "cozone.gui.optional_retired" not in reach
    assert "cozone.gui.unreached_legacy" not in reach


# ====================================================================== COZONE.spec Variant Verification


def _evaluate_cozone_spec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    lite: bool,
    injected_bt_leak: bool = False,
    omit_full_bt: bool = False,
) -> dict[str, object]:
    """Compile and execute ``COZONE.spec`` in an isolated stubbed PyInstaller namespace."""
    spec_source = SPEC_PATH.read_text(encoding="utf-8-sig")
    code = compile(spec_source, str(SPEC_PATH), "exec")

    work_dir = tmp_path / ("work-lite" if lite else "work-full")
    work_dir.mkdir(parents=True, exist_ok=True)
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    fake_deno = scripts_dir / "deno.exe"
    fake_deno.write_bytes(b"MZ-fake-deno")

    monkeypatch.setenv("OG_LITE", "1" if lite else "0")
    monkeypatch.setenv("OG_MEDIA_BACKEND", "ffmpeg")

    import importlib.metadata as py_metadata
    import sysconfig

    real_version = py_metadata.version
    pinned_versions = {"deno": "2.9.8", "yt-dlp-ejs": "0.8.0", "libtorrent": "2.0.15"}

    def fake_version(name: str) -> str:
        key = name.lower().replace("_", "-")
        if key in pinned_versions:
            return pinned_versions[key]
        return real_version(name)

    monkeypatch.setattr(py_metadata, "version", fake_version)
    monkeypatch.setattr(
        sysconfig,
        "get_path",
        lambda key, *a, **kw: str(scripts_dir) if key == "scripts" else "",
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: types.SimpleNamespace(stdout="deno 2.9.8 (release, x86_64)\n", returncode=0),
    )

    repo_mods = discover_repo_modules(ROOT)
    cozone_submodules = sorted(m for m in repo_mods if m == "cozone" or m.startswith("cozone."))

    fake_hooks = types.ModuleType("PyInstaller.utils.hooks")
    fake_hooks.collect_submodules = lambda pkg: (
        list(cozone_submodules) if pkg == "cozone" else [pkg, f"{pkg}.version"]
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

    fake_pyi = types.ModuleType("PyInstaller")
    fake_pyi_utils = types.ModuleType("PyInstaller.utils")
    fake_pyi_win32 = types.ModuleType("PyInstaller.utils.win32")
    monkeypatch.setitem(sys.modules, "PyInstaller", fake_pyi)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils", fake_pyi_utils)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.hooks", fake_hooks)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.win32", fake_pyi_win32)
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

    class _FakeAnalysis:
        def __init__(self, scripts, pathex, hiddenimports, datas, excludes, **kwargs):
            self.scripts = list(scripts)
            self.pathex = list(pathex)
            self.hiddenimports = list(hiddenimports)
            self.excludes = list(excludes)
            self.kwargs = kwargs
            self.pure = [(name, f"{name}.py", "PYMODULE") for name in hiddenimports if not name.startswith("libtorrent")]
            self.binaries = [("python312.dll", str(fake_py_binary), "BINARY")]
            self.datas = [(dst, src, "DATA") for src, dst in datas]
            if not lite and not omit_full_bt:
                self.binaries.append((r"libtorrent\__init__.pyd", str(fake_py_binary), "EXTENSION"))
            if lite and injected_bt_leak:
                self.pure.append(("cozone.engines.bt_engine", "bt_engine.py", "PYMODULE"))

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
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _fast_import)

    ns: dict[str, object] = {
        "__name__": "__cozone_spec_test__",
        "SPECPATH": str(ROOT),
        "workpath": str(work_dir),
        "Analysis": _FakeAnalysis,
        "PYZ": lambda pure: ("PYZ", len(pure)),
        "EXE": lambda *a, **kw: ("EXE", a, kw),
        "COLLECT": lambda *a, **kw: ("COLLECT", a, kw),
    }
    saved_sys_path = list(sys.path)
    try:
        exec(code, ns)
    finally:
        sys.path[:] = saved_sys_path
    return ns


@pytest.mark.parametrize("lite", [False, True], ids=["full", "lite"])
def test_cozone_spec_compiles_and_preserves_variant_invariants(
    lite: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ns = _evaluate_cozone_spec(tmp_path, monkeypatch, lite=lite)
    analysis = ns["a"]
    retired = ns["RETIRED_UI_MODULES"]
    hidden = set(ns["hidden"])
    excludes = set(ns["excludes"])

    # 1. Every RETIRED_UI_MODULES entry is excluded from hiddenimports and listed in excludes
    for mod in retired:
        assert mod in excludes
        assert not any(h == mod or h.startswith(mod + ".") for h in hidden), mod

    # 2. Variant marker cozone_variant.txt matches build.ps1 / test_frozen_smoke.py expectations
    marker = Path(ns["_marker"])
    assert marker.is_file()
    assert marker.read_text(encoding="utf-8") == ("lite" if lite else "full")
    assert any(
        os.path.basename(src) == "cozone_variant.txt" and dst == "."
        for src, dst in ns["datas"]
    )

    # 3. Native YouTube solver (deno + yt_dlp_ejs) is present in both variants
    assert {"yt_dlp_ejs", "yt_dlp_ejs.yt.solver", "socks"} <= hidden
    assert any(os.path.basename(src) == "deno.exe" and dst == "deno" for src, dst in ns["datas"])
    assert any(os.path.basename(src) == "VERSION" and dst == "deno" for src, dst in ns["datas"])

    # 4. Built-in BT transport & WebEngine variant split
    bt_mods = {"libtorrent", "cozone.engines.bt_engine", "cozone.engines.bt_session"}
    webengine_excludes = {
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebChannel",
    }
    if lite:
        assert not (bt_mods & hidden)
        assert bt_mods <= excludes
        assert webengine_excludes <= excludes
        assert ns["WEBENGINE_DLLS"] == set()
    else:
        assert bt_mods <= hidden
        assert not (bt_mods & excludes)
        assert not (webengine_excludes & excludes)
        assert "qt6webenginecore.dll" in ns["WEBENGINE_DLLS"]
    # 5. Ebook workspace & Scheme 09 vector PDF reading (QtPdf / QtPdfWidgets) intentionally enabled
    assert "cozone.gui.studio.page_ebook" in hidden
    assert "cozone.gui.studio.page_ebook" not in excludes
    qtpdf_mods = {"PySide6.QtPdf", "PySide6.QtPdfWidgets"}
    assert not (qtpdf_mods & excludes)
    common_drop = set(ns["COMMON_DROP"])
    assert "qt6pdf" not in common_drop
    assert "pyside6/qtpdf" not in common_drop
    keep_fn = ns["_keep"]
    for qtpdf_entry in (
        ("PySide6/QtPdf.pyd", "", "EXTENSION"),
        ("PySide6/QtPdfWidgets.pyd", "", "EXTENSION"),
        ("Qt6Pdf.dll", "", "BINARY"),
        ("Qt6PdfWidgets.dll", "", "BINARY"),
    ):
        assert keep_fn(qtpdf_entry) is True, f"_keep unexpectedly dropped {qtpdf_entry[0]}"
    if (ROOT / "cozone/resources/builtin_ebook_sources.json").is_file():
        assert ("cozone/resources/builtin_ebook_sources.json", "cozone/resources") in ns["datas"]

    assert analysis.kwargs["optimize"] == 2


def test_cozone_spec_bt_guards_fail_closed_on_leak_or_missing_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    with pytest.raises(SystemExit, match="retired BT transport was collected into lite"):
        _evaluate_cozone_spec(tmp_path, monkeypatch, lite=True, injected_bt_leak=True)

    with pytest.raises(SystemExit, match="full build is missing the built-in BT transport"):
        _evaluate_cozone_spec(tmp_path, monkeypatch, lite=False, omit_full_bt=True)


def test_cozone_spec_tier1_slimming_rules_and_dead_module_reachability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ns: dict[str, Any] = _evaluate_cozone_spec(tmp_path, monkeypatch, lite=False)
    dead_mods = tuple(ns["DEAD_RUNTIME_MODULES"])
    dev_excludes = set(ns["DEV_TOOL_EXCLUDES"])
    hidden = set(ns["hidden"])
    excludes = set(ns["excludes"])
    keep_fn = ns["_keep"]

    # 1. Every DEAD_RUNTIME_MODULES entry exists in repo, is unreachable from shipped entrypoints,
    #    and is excluded from hiddenimports and excludes.
    repo_mods = discover_repo_modules(ROOT)
    reachable, _ = compute_import_closure(repo_mods, shipped_seed_modules(repo_mods))
    for mod in dead_mods:
        assert mod in repo_mods, f"DEAD_RUNTIME_MODULES entry missing from repo: {mod}"
        assert mod not in reachable, f"DEAD_RUNTIME_MODULES entry is runtime-reachable: {mod}"
        assert mod in excludes
        assert not any(h == mod or h.startswith(mod + ".") for h in hidden), mod

    # 2. Build/dev tooling & unused CLI entrypoints excluded; yt_dlp.update kept (imported at yt_dlp top level)
    expected_dev = {
        "PyInstaller",
        "pefile",
        "packaging",
        "altgraph",
        "win32ctypes",
        "ordlookup",
        "yt_dlp.__pyinstaller",
        "yt_dlp.__main__",
        "gallery_dl.update",
        "gallery_dl.__main__",
    }
    assert expected_dev <= dev_excludes
    assert expected_dev <= excludes
    assert "yt_dlp.update" not in excludes

    # 3. famelack_catalog.json.xz bundled instead of .json.gz when .xz exists
    assert ("cozone/resources/famelack_catalog.json.xz", "cozone/resources") in ns["datas"]
    assert ("cozone/resources/famelack_catalog.json.gz", "cozone/resources") not in ns["datas"]

    # 4. opengl32sw.dll, qmodernwindowsstyle.dll, and unused .qm translations dropped;
    #    qtbase_zh_CN.qm and qtwebengine_locales/{en-US,zh-CN}.pak kept
    assert keep_fn(("PySide6/opengl32sw.dll", "", "BINARY")) is False
    assert keep_fn(("PySide6/plugins/styles/qmodernwindowsstyle.dll", "", "BINARY")) is False
    assert keep_fn(("PySide6/translations/qtbase_zh_CN.qm", "", "DATA")) is True
    assert keep_fn(("PySide6/translations/qtbase_zh_TW.qm", "", "DATA")) is False
    assert keep_fn(("PySide6/translations/qtwebengine_zh_CN.qm", "", "DATA")) is False
    assert keep_fn(("PySide6/translations/qt_en.qm", "", "DATA")) is False
    assert keep_fn(("PySide6/translations/qtwebengine_locales/en-US.pak", "", "DATA")) is True
    assert keep_fn(("PySide6/translations/qtwebengine_locales/zh-CN.pak", "", "DATA")) is True
    assert keep_fn(("PySide6/translations/qtwebengine_locales/fr.pak", "", "DATA")) is False

    # 5. MSVC CRT deduplication keeps one newest copy per DLL at _internal/ root
    dedupe = ns["_dedupe_msvc_crt"]
    py_dir = tmp_path / "py"
    venv_dir = tmp_path / "venv"
    sample = [
        ("VCRUNTIME140.dll", str(py_dir / "VCRUNTIME140.dll"), "BINARY"),
        ("PySide6/VCRUNTIME140.dll", str(venv_dir / "PySide6" / "VCRUNTIME140.dll"), "BINARY"),
        ("shiboken6/VCRUNTIME140.dll", str(venv_dir / "shiboken6" / "VCRUNTIME140.dll"), "BINARY"),
        ("PySide6/MSVCP140.dll", str(venv_dir / "PySide6" / "MSVCP140.dll"), "BINARY"),
        ("shiboken6/MSVCP140.dll", str(venv_dir / "shiboken6" / "MSVCP140.dll"), "BINARY"),
        ("VCRUNTIME140_1.dll", str(py_dir / "VCRUNTIME140_1.dll"), "BINARY"),
        ("PySide6/VCRUNTIME140_1.dll", str(venv_dir / "PySide6" / "VCRUNTIME140_1.dll"), "BINARY"),
        ("python312.dll", str(py_dir / "python312.dll"), "BINARY"),
    ]
    out = dedupe(sample)
    by_name = {entry[0]: entry[1] for entry in out}
    assert len(out) == 4
    assert by_name["VCRUNTIME140.dll"] == str(venv_dir / "PySide6" / "VCRUNTIME140.dll")
    assert by_name["MSVCP140.dll"] == str(venv_dir / "PySide6" / "MSVCP140.dll")
    assert by_name["VCRUNTIME140_1.dll"] == str(venv_dir / "PySide6" / "VCRUNTIME140_1.dll")
    assert by_name["python312.dll"] == str(py_dir / "python312.dll")
