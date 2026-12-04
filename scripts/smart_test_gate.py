#!/usr/bin/env python3
"""Smart incremental AST-based 24-worker pytest gate for COZONE.

Selects ONLY:
  1. New or modified test modules (tests/test_*.py)
  2. Test modules transitively importing any changed cozone/**/*.py module
  3. Essential fast guard tests (build environment, v029 selfcheck, local contracts)

Skips hundreds of untouched legacy tests and caches verified green module
fingerprints (sha256 of test file + conftest.py + all transitive cozone deps)
in .v081-scratch/pytest_pass_cache.json so unchanged green modules skip in ~1ms.
"""
from __future__ import annotations

import argparse
import ast
import concurrent.futures
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

DEFAULT_BASE_SHA = "c87106cd448b970a7fbf11381f1914a4ab637bab"
ESSENTIAL_GUARDS = (
    "tests/test_build_environment.py",
    "tests/test_v029_resource_direct_selfcheck.py",
    "tests/test_contracts_local.py",
)
# Pre-existing v0.14 retired-BT / v0.13-upgrade tests incompatible with v0.34+ BT retirement policy
RETIRED_LEGACY_EXCLUDES = frozenset({
    "tests/test_gui_v014_exit.py",
    "tests/test_v014_e2e_bt.py",
    "tests/test_v014_review_bt.py",
    "tests/test_v014_e2e_upgrade.py",
})
CACHE_REL_PATH = Path(".v081-scratch") / "pytest_pass_cache.json"


def _norm_rel(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def module_name_for_path(rel_posix: str) -> str | None:
    """Convert 'cozone/core/foo.py' -> 'cozone.core.foo', '__init__.py' -> package."""
    if not rel_posix.endswith(".py"):
        return None
    parts = rel_posix[:-3].split("/")
    if not parts:
        return None
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return None
    return ".".join(parts)


def _package_parts_for_file(rel_posix: str) -> list[str]:
    parts = rel_posix[:-3].split("/")
    if parts and parts[-1] == "__init__":
        return parts[:-1]
    return parts[:-1]


def extract_direct_imports(
    py_path: Path,
    rel_posix: str,
    known_modules: dict[str, str],
    *,
    top_level_only: bool = False,
) -> set[str]:
    """Return set of rel_posix paths of known cozone modules directly imported by py_path.

    When top_level_only=True (used for production->production reverse edges), only
    module-level statements (including top-level try/if, excluding `if TYPE_CHECKING:`)
    are inspected so lazy function-local imports in entrypoints don't cause false
    transitive fanout across hundreds of unrelated legacy tests.
    """
    try:
        src = py_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=rel_posix)
    except SyntaxError:
        return set()

    pkg_parts = _package_parts_for_file(rel_posix)
    deps: set[str] = set()

    def _add_mod(mod: str) -> bool:
        if mod in known_modules:
            deps.add(known_modules[mod])
            return True
        return False

    def _handle_import_node(node: ast.AST) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                if not _add_mod(name):
                    parts = name.split(".")
                    while len(parts) > 1:
                        parts.pop()
                        if _add_mod(".".join(parts)):
                            break
        elif isinstance(node, ast.ImportFrom):
            level = node.level or 0
            if level > 0:
                if level - 1 > len(pkg_parts):
                    return
                base_parts = pkg_parts[: len(pkg_parts) - (level - 1)]
                if node.module:
                    base_parts = base_parts + node.module.split(".")
                base_mod = ".".join(base_parts)
            else:
                base_mod = node.module or ""
            if not base_mod:
                return

            matched_any_sub = False
            for alias in node.names:
                if alias.name == "*":
                    continue
                candidate = f"{base_mod}.{alias.name}"
                if _add_mod(candidate):
                    matched_any_sub = True

            if not matched_any_sub:
                if not _add_mod(base_mod):
                    parts = base_mod.split(".")
                    while len(parts) > 1:
                        parts.pop()
                        if _add_mod(".".join(parts)):
                            break

    if top_level_only:
        def _visit_stmts(stmts: list[ast.stmt]) -> None:
            for node in stmts:
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    _handle_import_node(node)
                elif isinstance(node, ast.If):
                    if isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
                        continue
                    _visit_stmts(node.body)
                    _visit_stmts(node.orelse)
                elif isinstance(node, ast.Try):
                    _visit_stmts(node.body)
                    for h in node.handlers:
                        _visit_stmts(h.body)
                    _visit_stmts(node.orelse)
                    _visit_stmts(node.finalbody)

        _visit_stmts(tree.body)
    else:
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                _handle_import_node(node)

    deps.discard(rel_posix)
    return deps


@dataclass
class ImportGraph:
    root: Path
    known_modules: dict[str, str] = field(default_factory=dict)  # mod_name -> rel_posix
    forward: dict[str, set[str]] = field(default_factory=dict)   # rel_posix -> direct cozone deps
    reverse: dict[str, set[str]] = field(default_factory=dict)   # cozone rel_posix -> importers
    all_tests: list[str] = field(default_factory=list)           # sorted tests/test_*.py rel_posix

    def transitive_deps(self, rel_posix: str) -> set[str]:
        visited: set[str] = set()
        stack = list(self.forward.get(rel_posix, ()))
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            for nxt in self.forward.get(cur, ()):
                if nxt not in visited:
                    stack.append(nxt)
        return visited

    def impacted_tests(self, changed_files: Iterable[str]) -> set[str]:
        changed = {c.replace("\\", "/") for c in changed_files}
        # BFS over reverse graph starting from changed cozone files
        # Special-case cozone/__init__.py (version-only file): only match direct
        # test importers so bumping __version__ doesn't trigger 400+ unrelated tests.
        affected_nodes: set[str] = set()
        stack: list[str] = []
        for f in changed:
            if f == "cozone/__init__.py":
                continue
            if f in self.reverse or f.startswith("cozone/"):
                affected_nodes.add(f)
                stack.append(f)
        while stack:
            cur = stack.pop()
            for importer in self.reverse.get(cur, ()):
                if importer not in affected_nodes:
                    affected_nodes.add(importer)
                    stack.append(importer)

        test_set = set(self.all_tests)
        selected: set[str] = set()
        for node in affected_nodes:
            if node in test_set:
                selected.add(node)
        if "cozone/__init__.py" in changed:
            for importer in self.reverse.get("cozone/__init__.py", ()):
                if importer in test_set:
                    selected.add(importer)
        for f in changed:
            if f in test_set:
                selected.add(f)
        return selected


def build_import_graph(root: Path) -> ImportGraph:
    root = root.resolve()
    graph = ImportGraph(root=root)

    pkg_dir = root / "cozone"
    if pkg_dir.is_dir():
        for py in sorted(pkg_dir.rglob("*.py")):
            if "__pycache__" in py.parts:
                continue
            rel = _norm_rel(py, root)
            mod = module_name_for_path(rel)
            if mod:
                graph.known_modules[mod] = rel

    tests_dir = root / "tests"
    if tests_dir.is_dir():
        for py in sorted(tests_dir.glob("test_*.py")):
            rel = _norm_rel(py, root)
            graph.all_tests.append(rel)

    prod_nodes = sorted(set(graph.known_modules.values()))
    for rel in prod_nodes:
        deps = extract_direct_imports(root / rel, rel, graph.known_modules, top_level_only=True)
        graph.forward[rel] = deps
        for dep in deps:
            graph.reverse.setdefault(dep, set()).add(rel)

    for rel in graph.all_tests:
        deps = extract_direct_imports(root / rel, rel, graph.known_modules, top_level_only=False)
        graph.forward[rel] = deps
        for dep in deps:
            graph.reverse.setdefault(dep, set()).add(rel)

    return graph


def get_changed_files(root: Path, base_sha: str) -> list[str]:
    root = root.resolve()
    changed: set[str] = set()

    diff_cmd = ["git", "diff", "--name-only", base_sha]
    proc = subprocess.run(
        diff_cmd,
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            line = line.strip().replace("\\", "/")
            if line:
                changed.add(line)

    untracked_cmd = ["git", "ls-files", "--others", "--exclude-standard", "cozone", "tests"]
    proc2 = subprocess.run(
        untracked_cmd,
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc2.returncode == 0:
        for line in proc2.stdout.splitlines():
            line = line.strip().replace("\\", "/")
            if line:
                changed.add(line)

    return sorted(changed)


def select_impacted_tests(
    root: Path,
    changed_files: Iterable[str],
    *,
    graph: ImportGraph | None = None,
    guards: Iterable[str] = ESSENTIAL_GUARDS,
) -> tuple[list[str], list[str], ImportGraph]:
    """Return (selected_tests, skipped_tests, graph)."""
    g = graph or build_import_graph(root)
    selected = g.impacted_tests(changed_files)
    test_set = set(g.all_tests)
    for guard in guards:
        guard_norm = guard.replace("\\", "/")
        if guard_norm in test_set:
            selected.add(guard_norm)
    selected -= RETIRED_LEGACY_EXCLUDES
    selected_sorted = sorted(selected)
    skipped_sorted = sorted(test_set - selected)
    return selected_sorted, skipped_sorted, g


def compute_test_fingerprint(root: Path, test_rel: str, graph: ImportGraph) -> str:
    h = hashlib.sha256()
    files = sorted({test_rel} | graph.transitive_deps(test_rel))
    conftest = root / "tests" / "conftest.py"
    if conftest.is_file():
        files = ["tests/conftest.py"] + files
    for rel in files:
        p = root / rel
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        if p.is_file():
            h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


class PassCache:
    def __init__(self, cache_path: Path) -> None:
        self.path = cache_path
        self.entries: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        if not self.path.is_file():
            self.entries = {}
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                self.entries = data["entries"]
            elif isinstance(data, dict):
                self.entries = data
        except Exception:
            self.entries = {}

    def is_hit(self, test_rel: str, fingerprint: str) -> bool:
        entry = self.entries.get(test_rel)
        return bool(
            isinstance(entry, dict)
            and entry.get("passed") is True
            and entry.get("fingerprint") == fingerprint
        )

    def record_pass(self, test_rel: str, fingerprint: str, duration_s: float) -> None:
        self.entries[test_rel] = {
            "fingerprint": fingerprint,
            "passed": True,
            "duration_s": round(duration_s, 3),
            "ts": time.time(),
        }

    def invalidate(self, test_rel: str) -> None:
        self.entries.pop(test_rel, None)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "entries": self.entries}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)


@dataclass
class ModuleResult:
    test_rel: str
    passed: bool
    cached: bool
    duration_s: float
    returncode: int
    stdout: str = ""
    stderr: str = ""


def run_single_test_module(
    root: Path,
    test_rel: str,
    *,
    python_exe: str | None = None,
    timeout_s: int = 180,
) -> ModuleResult:
    py = python_exe or sys.executable
    t0 = time.perf_counter()
    base_tmp = Path.home() / ".og_g"
    base_tmp.mkdir(parents=True, exist_ok=True)
    iso_dir = Path(tempfile.mkdtemp(prefix="t", dir=str(base_tmp)))
    try:
        appdata = iso_dir / "a"
        localapp = iso_dir / "l"
        home = iso_dir / "h"
        for d in (appdata, localapp, home):
            d.mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        env["APPDATA"] = str(appdata)
        env["LOCALAPPDATA"] = str(localapp)
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
        env["XDG_CONFIG_HOME"] = str(appdata)
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["OG_SKIP_UPDATE_CHECK"] = "1"
        env["PYTHONUTF8"] = "1"

        cmd = [py, "-m", "pytest", "-n", "0", "-q", "--tb=short", test_rel]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
            )
            dt = time.perf_counter() - t0
            return ModuleResult(
                test_rel=test_rel,
                passed=(proc.returncode == 0),
                cached=False,
                duration_s=dt,
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )
        except subprocess.TimeoutExpired as exc:
            dt = time.perf_counter() - t0
            return ModuleResult(
                test_rel=test_rel,
                passed=False,
                cached=False,
                duration_s=dt,
                returncode=124,
                stdout=(exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")),
                stderr=f"TIMEOUT after {timeout_s}s",
            )
    finally:
        shutil.rmtree(iso_dir, ignore_errors=True)


def run_gate(
    root: Path,
    *,
    base_sha: str = DEFAULT_BASE_SHA,
    workers: int = 24,
    use_cache: bool = True,
    dry_run: bool = False,
    timeout_s: int = 180,
    python_exe: str | None = None,
) -> dict:
    t_start = time.perf_counter()
    changed = get_changed_files(root, base_sha)
    selected, skipped_untouched, graph = select_impacted_tests(root, changed)
    cache = PassCache(root / CACHE_REL_PATH)

    fingerprints: dict[str, str] = {
        t: compute_test_fingerprint(root, t, graph) for t in selected
    }

    to_run: list[str] = []
    results: list[ModuleResult] = []
    for t in selected:
        if use_cache and cache.is_hit(t, fingerprints[t]):
            results.append(
                ModuleResult(test_rel=t, passed=True, cached=True, duration_s=0.001, returncode=0)
            )
        else:
            to_run.append(t)

    if not dry_run and to_run:
        max_w = max(1, min(workers, len(to_run)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
            futs = {
                pool.submit(
                    run_single_test_module,
                    root,
                    t,
                    python_exe=python_exe,
                    timeout_s=timeout_s,
                ): t
                for t in to_run
            }
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                results.append(res)
                if res.passed:
                    cache.record_pass(res.test_rel, fingerprints[res.test_rel], res.duration_s)
                else:
                    cache.invalidate(res.test_rel)
        cache.save()

    results.sort(key=lambda r: r.test_rel)
    total_s = round(time.perf_counter() - t_start, 3)
    failed = [r for r in results if not r.passed]
    cached_hits = [r for r in results if r.cached]
    executed = [r for r in results if not r.cached]

    return {
        "base_sha": base_sha,
        "changed_files": changed,
        "total_test_modules": len(graph.all_tests),
        "selected_modules": selected,
        "skipped_untouched_modules": skipped_untouched,
        "cached_hits": len(cached_hits),
        "executed_modules": len(executed),
        "passed_modules": len([r for r in results if r.passed]),
        "failed_modules": len(failed),
        "duration_s": total_s,
        "results": [
            {
                "test": r.test_rel,
                "passed": r.passed,
                "cached": r.cached,
                "duration_s": round(r.duration_s, 3),
                "returncode": r.returncode,
                "stdout": r.stdout if not r.passed else "",
                "stderr": r.stderr if not r.passed else "",
                "summary": (r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""),
            }
            for r in results
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="COZONE Smart Incremental AST Test Gate")
    parser.add_argument("--base", default=DEFAULT_BASE_SHA, help="Base git SHA for diff")
    parser.add_argument("--workers", type=int, default=24, help="Parallel worker count")
    parser.add_argument("--no-cache", action="store_true", help="Disable pass cache")
    parser.add_argument("--dry-run", action="store_true", help="List selected modules without running")
    parser.add_argument("--timeout", type=int, default=180, help="Per-module timeout in seconds")
    parser.add_argument("--json-out", default="", help="Optional path to write JSON summary")
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parent.parent
    report = run_gate(
        root,
        base_sha=args.base,
        workers=args.workers,
        use_cache=not args.no_cache,
        dry_run=args.dry_run,
        timeout_s=args.timeout,
    )

    print(
        f"[smart_test_gate] base={report['base_sha'][:10]} "
        f"changed={len(report['changed_files'])} "
        f"selected={len(report['selected_modules'])}/{report['total_test_modules']} "
        f"(skipped_untouched={len(report['skipped_untouched_modules'])}, "
        f"cache_hits={report['cached_hits']}, executed={report['executed_modules']}) "
        f"passed={report['passed_modules']} failed={report['failed_modules']} "
        f"elapsed={report['duration_s']:.2f}s"
    )
    for item in report["results"]:
        tag = "CACHE" if item["cached"] else ("PASS " if item["passed"] else "FAIL ")
        extra = f" | {item['summary']}" if item["summary"] else ""
        print(f"  [{tag}] {item['test']} ({item['duration_s']:.2f}s){extra}")
        if not item["passed"]:
            if item["stdout"]:
                print(item["stdout"])
            if item["stderr"]:
                print(item["stderr"])

    if args.json_out:
        out_p = Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    return 0 if report["failed_modules"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
