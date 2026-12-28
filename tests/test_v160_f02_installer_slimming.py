"""Offline regression suite for v1.7.0 F02 Windows installer slimming & stdlib/POSIX pruning.

Verifies:
1. ``tools/COZONE.iss`` preserves single UTF-8 BOM + pure LF, defines ``[InstallDelete]``
   before ``[Files]`` with the 3 product-owned upgrade cleanup rules (never touching user
   profile directories), excludes ``\\docs\\v*-external-test.md`` from the bundle wildcard,
   keeps ``OmniGrab-native-sources-v0.26.0.zip`` strictly as the final ``[Files]`` entry
   WITHOUT ``nocompression`` for LZMA2 solid deduplication, and passes ``ISCC.exe /O-``.
2. ``COZONE.spec`` remains BOM-free UTF-8 LF, excludes all 21 unused stdlib/POSIX modules,
   keeps ``cozone/core/app_slimmer.py`` frozen tuple lengths synced, evaluates cleanly for
   both ``full`` and ``lite`` variants, and AST-verifies zero runtime imports of those 21
   modules across ``cozone/`` and ``run_cozone.py``.
3. Zero forbidden disclosure tokens and zero privacy-gate hits across all F02 deliverables.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

import pytest

from cozone.core import app_slimmer
from tests.test_v100_win_bundle_slim import _evaluate_cozone_spec
from tools import privacy_gate, release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]
ISS_PATH = REPO_ROOT / "tools" / "COZONE.iss"
SPEC_PATH = REPO_ROOT / "COZONE.spec"
THIS_TEST_PATH = Path(__file__).resolve()

EXPECTED_STDLIB_POSIX_EXCLUDES: tuple[str, ...] = (
    "xmlrpc",
    "curses",
    "wsgiref",
    "cProfile",
    "profile",
    "pstats",
    "timeit",
    "trace",
    "tabnanny",
    "symtable",
    "modulefinder",
    "mailbox",
    "pydoc_data",
    "turtle",
    "turtledemo",
    "multiprocessing.popen_fork",
    "multiprocessing.popen_forkserver",
    "multiprocessing.popen_spawn_posix",
    "multiprocessing.forkserver",
    "multiprocessing.resource_sharer",
    "asyncio.unix_events",
)

EXPECTED_INSTALL_DELETE_RULES: tuple[tuple[str, str], ...] = (
    ("filesandordirs", r"{app}\_internal"),
    ("files", r"{app}\docs\v*-external-test.md"),
    ("files", r"{app}\OmniGrab-native-sources-*.zip"),
)


def _parse_iss_sections(iss_text: str) -> list[tuple[str, list[str]]]:
    """Return ordered ``(section_name_lower, active_lines)`` pairs from an Inno Setup script."""
    sections: list[tuple[str, list[str]]] = []
    current_name: str | None = None
    current_lines: list[str] = []
    for raw_line in iss_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            if current_name is not None:
                sections.append((current_name, current_lines))
            current_name = line[1:-1].strip().lower()
            current_lines = []
            continue
        if current_name is not None:
            current_lines.append(line)
    if current_name is not None:
        sections.append((current_name, current_lines))
    return sections


def _parse_iss_entry(line: str) -> dict[str, str]:
    """Parse semicolon-delimited ``Key: Value`` fields from an Inno Setup section entry."""
    fields: dict[str, str] = {}
    for part in line.split(";"):
        chunk = part.strip()
        if not chunk or ":" not in chunk:
            continue
        key, val = chunk.split(":", 1)
        val = val.strip()
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = val[1:-1]
        fields[key.strip().lower()] = val
    return fields


def _find_iscc() -> Path | None:
    """Locate Inno Setup 6 ``ISCC.exe`` across env vars, PATH, and Windows registry."""
    candidates: list[Path] = []
    env_iscc = os.environ.get("COZONE_ISCC", "").strip()
    if env_iscc:
        candidates.append(Path(env_iscc))
    for base_env in ("LOCALAPPDATA", "ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(base_env, "").strip()
        if base:
            candidates.append(Path(base) / "Programs" / "Inno Setup 6" / "ISCC.exe")
            candidates.append(Path(base) / "Inno Setup 6" / "ISCC.exe")
    user_profile = os.environ.get("USERPROFILE", "").strip()
    if user_profile:
        candidates.append(
            Path(user_profile) / "AppData" / "Local" / "Programs" / "Inno Setup 6" / "ISCC.exe"
        )
    which = shutil.which("ISCC.exe")
    if which:
        candidates.append(Path(which))
    if sys.platform == "win32":
        import winreg

        for root_key in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for subkey in (
                r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Inno Setup 6_is1",
                r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Inno Setup 6_is1",
            ):
                try:
                    with winreg.OpenKey(root_key, subkey) as key:
                        for value_name in ("InstallLocation", "Inno Setup: App Path"):
                            try:
                                install_dir, _ = winreg.QueryValueEx(key, value_name)
                            except OSError:
                                continue
                            if install_dir:
                                candidates.append(Path(install_dir) / "ISCC.exe")
                except OSError:
                    continue
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _matches_excluded_module(name: str, targets: set[str]) -> str | None:
    for mod in targets:
        if name == mod or name.startswith(mod + "."):
            return mod
    return None


# ====================================================================== 1. COZONE.iss


def test_cozone_iss_bom_lf_installdelete_excludes_and_solid_sources() -> None:
    raw = ISS_PATH.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "tools/COZONE.iss must preserve single UTF-8 BOM"
    assert not raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), "tools/COZONE.iss must not double-encode BOM"
    assert b"\r\n" not in raw, "tools/COZONE.iss must preserve pure LF line endings"

    text = raw.decode("utf-8-sig")
    ver_m = re.search(r'(?m)^\s*#define\s+CozoneVersion\s+"([^"]+)"\s*$', text)
    assert ver_m is not None and ver_m.group(1) == "1.10.0"
    slug = ver_m.group(1).replace(".", "")
    assert slug == "1100"
    sections = _parse_iss_sections(text)
    section_names = [name for name, _ in sections]
    section_map = dict(sections)

    assert "installdelete" in section_map, "Missing [InstallDelete] section in tools/COZONE.iss"
    assert "files" in section_map, "Missing [Files] section in tools/COZONE.iss"
    assert section_names.index("installdelete") < section_names.index("files"), (
        "[InstallDelete] must appear before [Files]"
    )

    # Verify all 3 [InstallDelete] rules and confirm zero user-data or root-{app} deletion
    delete_entries = [
        _parse_iss_entry(line)
        for line in section_map["installdelete"]
        if not line.startswith("#")
    ]
    parsed_rules = [
        (entry.get("type", "").lower(), entry.get("name", ""))
        for entry in delete_entries
    ]
    for expected_rule in EXPECTED_INSTALL_DELETE_RULES:
        assert expected_rule in parsed_rules, f"Missing [InstallDelete] rule: {expected_rule}"

    for entry_type, entry_name in parsed_rules:
        low_name = entry_name.lower()
        assert "{userappdata}" not in low_name
        assert "{localappdata}" not in low_name
        assert "%appdata%" not in low_name
        assert "%localappdata%" not in low_name
        assert low_name not in {"{app}", "{app}\\", r"{app}\*"}, (
            f"[InstallDelete] must never wipe root {{app}}: {entry_type} {entry_name}"
        )

    # Verify [Files] Excludes covers \docs\v*-external-test.md
    file_entries = [
        _parse_iss_entry(line)
        for line in section_map["files"]
        if not line.startswith("#") and line.lower().startswith("source:")
    ]
    assert file_entries, "Expected Source entries in [Files]"

    bundle_entry = next(
        (e for e in file_entries if e.get("source") == r"{#CozoneBundle}\*"),
        None,
    )
    assert bundle_entry is not None, "Missing bundle wildcard entry in [Files]"
    excludes_tokens = [tok.strip() for tok in bundle_entry.get("excludes", "").split(",") if tok.strip()]
    assert r"\docs\v*-external-test.md" in excludes_tokens
    assert r"\NOTICE" in excludes_tokens
    assert r"\_internal\cozone\resources\p5_cover_mask.bin" in excludes_tokens
    assert r"\_internal\cozone\resources\famelack_catalog.json.xz" in excludes_tokens

    # Current-version external-test doc is explicitly installed so README links & verify-delivery match
    current_doc_entry = next(
        (e for e in file_entries if e.get("source") == r"{#CozoneBundle}\docs\v{#CozoneVerSlug}-external-test.md"),
        None,
    )
    assert current_doc_entry is not None, "Missing current-version external-test doc [Files] entry"
    assert current_doc_entry.get("destdir") == r"{app}\docs"
    cur_doc_flags = {flag.lower() for flag in current_doc_entry.get("flags", "").split() if flag}
    assert {"ignoreversion", "skipifsourcedoesntexist"} <= cur_doc_flags

    # Verify final [Files] entry is OmniGrab-native-sources-v0.26.0.zip WITHOUT nocompression
    last_entry = file_entries[-1]
    assert last_entry.get("source") == "{#CozoneSources}"
    assert last_entry.get("destdir") == r"{app}\licenses"
    assert last_entry.get("destname") == "OmniGrab-native-sources-v0.26.0.zip"
    flags = {flag.lower() for flag in last_entry.get("flags", "").split() if flag}
    assert "ignoreversion" in flags
    assert "nocompression" not in flags, (
        "Final OmniGrab-native-sources-v0.26.0.zip entry must omit nocompression for solid LZMA2 deduplication"
    )

    # Solid LZMA2 ultra64 directives remain intact
    setup_text = "\n".join(section_map["setup"])
    assert re.search(r"(?im)^Compression=lzma2/ultra64$", setup_text)
    assert re.search(r"(?im)^SolidCompression=yes$", setup_text)
    assert re.search(r"(?im)^LZMADictionarySize=65536$", setup_text)


def test_cozone_iss_iscc_syntax_check_passes(tmp_path: Path) -> None:
    iscc = _find_iscc()
    isl = REPO_ROOT / "tools" / "ChineseSimplified.isl"
    if iscc is None:
        pytest.skip("Inno Setup 6 ISCC.exe is not installed on this host")
    assert isl.is_file(), f"Missing Simplified Chinese translation: {isl}"

    dummy_dist = tmp_path / "dummy_dist"
    (dummy_dist / "docs").mkdir(parents=True)
    (dummy_dist / "_internal").mkdir(parents=True)
    (dummy_dist / "COZONE.exe").write_bytes(b"MZ" + b"\x00" * 64)
    (dummy_dist / "docs" / "v150-external-test.md").write_text("# stale\n", encoding="utf-8")

    dummy_sources = tmp_path / "OmniGrab-native-sources-v0.26.0.zip"
    with zipfile.ZipFile(dummy_sources, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("vendor/placeholder.txt", "gpl-source-placeholder\n")

    out_dir = tmp_path / "inno_out"
    for with_sources in (True, False):
        cmd = [
            str(iscc),
            "/O-",
            "/DCozoneVersion=1.10.0",
            f"/DCozoneOutput={out_dir}",
            f"/DCozoneBundle={dummy_dist}",
            f"/DCozoneLanguage={isl}",
        ]
        if with_sources:
            cmd.extend([
                f"/DNativeSourceZip={dummy_sources}",
                f"/DCozoneSources={dummy_sources}",
            ])
        cmd.append(str(ISS_PATH))

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, (
            f"ISCC /O- failed (with_sources={with_sources}):\n{proc.stdout}\n{proc.stderr}"
        )


# ====================================================================== 2. COZONE.spec


@pytest.mark.parametrize("lite", [False, True], ids=["full", "lite"])
def test_cozone_spec_lf_bom_free_21_excludes_and_variant_evaluation(
    lite: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = SPEC_PATH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "COZONE.spec must remain BOM-free UTF-8"
    assert b"\r\n" not in raw, "COZONE.spec must preserve pure LF line endings"
    source = raw.decode("utf-8")
    tree = ast.parse(source, filename="COZONE.spec")
    compile(tree, "COZONE.spec", "exec")

    # Frozen app_slimmer tuple lengths remain untouched and synchronized
    assert len(app_slimmer.DEV_TOOL_EXCLUDES) == 10
    assert len(app_slimmer.RETIRED_UI_MODULES) == 27
    assert len(app_slimmer.DEAD_RUNTIME_MODULES) == 12
    assert len(app_slimmer.PRUNED_BUNDLE_MODULES) == 39
    assert app_slimmer.measure_bundle_pruning_stats(REPO_ROOT).spec_synced is True

    ns = _evaluate_cozone_spec(tmp_path, monkeypatch, lite=lite)
    excludes = set(ns["excludes"])
    stdlib_posix_tuple = tuple(ns["UNUSED_STDLIB_POSIX_EXCLUDES"])

    assert len(EXPECTED_STDLIB_POSIX_EXCLUDES) == 21
    assert stdlib_posix_tuple == EXPECTED_STDLIB_POSIX_EXCLUDES
    assert len(stdlib_posix_tuple) == len(set(stdlib_posix_tuple)) == 21

    missing = sorted(set(EXPECTED_STDLIB_POSIX_EXCLUDES) - excludes)
    assert missing == [], f"Missing excluded stdlib/POSIX modules ({lite=}): {missing}"
    assert "unittest" not in excludes
    for protected in app_slimmer.PROTECTED_LIVE_RUNTIME_MODULES:
        assert protected not in excludes


def test_zero_runtime_imports_of_21_excluded_stdlib_posix_modules_in_cozone() -> None:
    targets = set(EXPECTED_STDLIB_POSIX_EXCLUDES)
    py_files = [REPO_ROOT / "run_cozone.py", *sorted((REPO_ROOT / "cozone").rglob("*.py"))]
    assert len(py_files) > 50, "Expected full cozone source tree"

    hits: list[tuple[str, int, str, str]] = []
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    matched = _matches_excluded_module(alias.name, targets)
                    if matched is not None:
                        hits.append((rel, node.lineno, "import", alias.name))
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                matched = _matches_excluded_module(node.module, targets)
                if matched is not None:
                    hits.append((rel, node.lineno, "from", node.module))
                for alias in node.names:
                    full = f"{node.module}.{alias.name}"
                    matched_sub = _matches_excluded_module(full, targets)
                    if matched_sub is not None:
                        hits.append((rel, node.lineno, "from-attr", full))
            elif isinstance(node, ast.Call):
                fn = ast.unparse(node.func)
                if fn in {
                    "import_module",
                    "importlib.import_module",
                    "_importlib.import_module",
                    "__import__",
                    "find_spec",
                    "importlib.util.find_spec",
                }:
                    arg0 = node.args[0] if node.args else None
                    for kw in node.keywords:
                        if kw.arg == "name" and arg0 is None:
                            arg0 = kw.value
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                        matched_dyn = _matches_excluded_module(arg0.value, targets)
                        if matched_dyn is not None:
                            hits.append((rel, node.lineno, f"dynamic:{fn}", arg0.value))

    assert hits == [], f"Found runtime imports of excluded stdlib/POSIX modules in cozone/: {hits}"


# ====================================================================== 3. Disclosure & Privacy Gate


def test_f02_deliverables_zero_disclosure_and_privacy_gate(tmp_path: Path) -> None:
    owned = (ISS_PATH, SPEC_PATH, THIS_TEST_PATH)
    staged = tmp_path / "f02_privacy_stage"
    staged.mkdir()

    for path in owned:
        assert path.is_file(), f"Missing F02 deliverable: {path}"
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
        hits = release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text)
        assert hits == [], f"Forbidden disclosure hit(s) in {path.name}: {hits}"
        rel = path.relative_to(REPO_ROOT)
        dst = staged / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)

    needles = privacy_gate.words() or [b"localownercheck"]
    assert privacy_gate.scan_tree(staged, needles) == []

    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(REPO_ROOT / "tools" / "privacy_gate.py"), "--tree", str(staged)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "privacy gate: 0 hits" in proc.stdout
