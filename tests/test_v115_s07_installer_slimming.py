"""Offline regression suite for v1.1.5 S07 Windows installer slimming & packaging hygiene.

Verifies:
1. ``tools/COZONE.iss`` preserves single UTF-8 BOM, upgrades ``[Setup]`` compression to
   ``lzma2/ultra64`` + ``SolidCompression=yes`` with 64 MB dictionary & 16-thread separate
   process, retains safety directives, and compiles cleanly under Inno Setup 6 (``ISCC /O-``).
2. ``COZONE.spec`` parses cleanly, bundles ``cozone/resources/p5_cover_mask.bin`` when present,
   excludes non-runtime stdlib dev packages (without excluding ``unittest``), drops unused
   ``qt6pdfquick``, and preserves Ebook Scheme 09 ``Qt6Pdf`` / ``Qt6PdfWidgets`` + WebEngine
   PE import-closure guards.
3. ``build.ps1`` preserves UTF-8 BOM, parses cleanly under Windows PowerShell 5.1, and logs
   unpacked ``dist`` MB, final ``COZONE-Setup-win64-v*.exe`` MB, and compression ratio/saved %.
4. Zero forbidden disclosure words and zero privacy-gate hits across all S07 deliverables.
"""
from __future__ import annotations

import ast
import builtins
import importlib.metadata as py_metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import types

import pytest

from tools import privacy_gate, release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = REPO_ROOT / "COZONE.spec"
ISS_PATH = REPO_ROOT / "tools" / "COZONE.iss"
BUILD_PS1_PATH = REPO_ROOT / "build.ps1"
THIS_TEST_PATH = Path(__file__).resolve()

WINDOWS_POWERSHELL5 = (
    Path(os.environ.get("SystemRoot", "C:/Windows"))
    / "System32"
    / "WindowsPowerShell"
    / "v1.0"
    / "powershell.exe"
)
POWERSHELL = shutil.which("powershell.exe") or shutil.which("pwsh")


def _extract_setup_section(iss_text: str) -> dict[str, str]:
    in_setup = False
    directives: dict[str, str] = {}
    for raw_line in iss_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_setup = line.lower() == "[setup]"
            continue
        if in_setup and "=" in line:
            key, val = line.split("=", 1)
            directives[key.strip().lower()] = val.strip()
    return directives


def _find_iscc() -> Path | None:
    env_iscc = os.environ.get("COZONE_ISCC", "").strip()
    candidates: list[Path] = []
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
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _evaluate_spec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    lite: bool = False,
    with_p5_mask_file: bool = False,
) -> dict[str, object]:
    """Execute ``COZONE.spec`` inside an isolated stubbed PyInstaller namespace."""
    spec_source = SPEC_PATH.read_text(encoding="utf-8")
    code = compile(spec_source, str(SPEC_PATH), "exec")

    spec_root = tmp_path / "spec_root"
    (spec_root / "cozone" / "resources").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "cozone" / "__init__.py", spec_root / "cozone" / "__init__.py")
    if (REPO_ROOT / "cozone" / "resources" / "builtin_ebook_sources.json").is_file():
        shutil.copy2(
            REPO_ROOT / "cozone" / "resources" / "builtin_ebook_sources.json",
            spec_root / "cozone" / "resources" / "builtin_ebook_sources.json",
        )
    if with_p5_mask_file:
        (spec_root / "cozone" / "resources" / "p5_cover_mask.bin").write_bytes(b"\x55" * 64)

    work_dir = tmp_path / ("work-lite" if lite else "work-full")
    work_dir.mkdir(parents=True, exist_ok=True)
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / "deno.exe").write_bytes(b"MZ-fake-deno")

    monkeypatch.setenv("OG_LITE", "1" if lite else "0")
    monkeypatch.setenv("OG_MEDIA_BACKEND", "ffmpeg")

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
        lambda *a, **kw: types.SimpleNamespace(stdout="deno 2.9.8 (release, x86_64)\n", returncode=0),
    )

    fake_hooks = types.ModuleType("PyInstaller.utils.hooks")
    fake_hooks.collect_submodules = lambda pkg: (
        [
            "cozone",
            "cozone.core",
            "cozone.engines.bt_engine",
            "cozone.engines.bt_session",
            "cozone.gui.studio.page_ebook",
            "cozone.gui.main_window",
        ]
        if pkg == "cozone"
        else [pkg, f"{pkg}.version"]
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
                if not name.startswith("libtorrent")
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
                (str(REPO_ROOT / "cozone/resources/media_observer.js"), "cozone/resources"),
                (str(REPO_ROOT / "cozone/resources/platform-capabilities.json"), "cozone/resources"),
            ]
            mod.is_pinned_runtime_binary = lambda *_a, **_kw: True
            return mod
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _fast_import)

    ns: dict[str, object] = {
        "__name__": "__cozone_spec_s07_test__",
        "SPECPATH": str(spec_root),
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


# ====================================================================== 1. COZONE.iss


def test_cozone_iss_utf8_bom_and_ultra64_solid_compression_directives(tmp_path: Path) -> None:
    raw = ISS_PATH.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "tools/COZONE.iss must preserve UTF-8 BOM (\\xef\\xbb\\xbf)"
    assert not raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), "tools/COZONE.iss must not double-encode BOM"
    assert b"\r\n" not in raw, "tools/COZONE.iss must preserve LF line endings"

    text = raw.decode("utf-8-sig")
    setup = _extract_setup_section(text)

    # Upgraded ultra64 solid compression settings (~45-50% installer reduction, zero feature loss)
    assert setup.get("compression") == "lzma2/ultra64"
    assert setup.get("solidcompression") == "yes"
    assert setup.get("lzmadictionarysize") == "65536"
    assert setup.get("lzmauseseparateprocess") == "yes"
    assert setup.get("lzmanumblockthreads") == "16"

    # Legacy fast/non-solid settings must be retired
    assert "Compression=lzma2/fast" not in text
    assert "SolidCompression=no" not in text

    # Existing installer identity & safety invariants preserved
    assert setup.get("appid") == "COZONE.Desktop.Win64"
    assert setup.get("privilegesrequired") == "lowest"
    assert setup.get("closeapplications") == "force"
    assert setup.get("restartapplications") == "no"
    assert setup.get("setupmutex") == r"Local\COZONE.Desktop.Win64.Setup"
    assert re.search(r'(?m)^\s*#define\s+CozoneVersion\s+"(\d+\.\d+\.\d+)"\s*$', text)

    # If Inno Setup 6 ISCC.exe is present on the host, run syntax-only `/O-` compilation check.
    iscc = _find_iscc()
    isl = REPO_ROOT / "tools" / "ChineseSimplified.isl"
    if iscc is not None and isl.is_file():
        dummy_dist = tmp_path / "dummy_dist"
        dummy_dist.mkdir()
        (dummy_dist / "COZONE.exe").write_bytes(b"MZ" + b"\x00" * 64)
        out_dir = tmp_path / "inno_out"
        proc = subprocess.run(
            [
                str(iscc),
                "/O-",
                "/DCozoneVersion=1.1.5",
                f"/DCozoneOutput={out_dir}",
                f"/DCozoneBundle={dummy_dist}",
                f"/DCozoneLanguage={isl}",
                str(ISS_PATH),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"ISCC /O- syntax check failed:\n{proc.stdout}\n{proc.stderr}"


# ====================================================================== 2. COZONE.spec


def test_cozone_spec_syntax_p5_mask_and_safe_slimming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = SPEC_PATH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "COZONE.spec must remain BOM-free UTF-8"
    assert b"\r\n" not in raw, "COZONE.spec must preserve pure LF line endings"
    source = raw.decode("utf-8")

    # AST parse & bytecode compilation succeed cleanly
    tree = ast.parse(source, filename="COZONE.spec")
    compile(tree, "COZONE.spec", "exec")

    # Explicit conditional rule for cozone/resources/p5_cover_mask.bin
    assert 'if (HERE / "cozone/resources/p5_cover_mask.bin").is_file():' in source
    assert 'datas.append(("cozone/resources/p5_cover_mask.bin", "cozone/resources"))' in source

    # 1) When p5_cover_mask.bin is absent: spec evaluates cleanly without appending missing file
    ns_without = _evaluate_spec(tmp_path / "no_mask", monkeypatch, lite=False, with_p5_mask_file=False)
    assert ("cozone/resources/p5_cover_mask.bin", "cozone/resources") not in ns_without["datas"]

    # 2) When p5_cover_mask.bin is present: spec appends it and _keep preserves it
    ns_with = _evaluate_spec(tmp_path / "with_mask", monkeypatch, lite=False, with_p5_mask_file=True)
    assert ("cozone/resources/p5_cover_mask.bin", "cozone/resources") in ns_with["datas"]
    keep_fn = ns_with["_keep"]
    assert keep_fn(("cozone/resources/p5_cover_mask.bin", "", "DATA")) is True

    # 3) Non-runtime stdlib dev packages excluded; unittest intentionally NOT excluded
    excludes = set(ns_with["excludes"])
    assert {"tkinter", "idlelib", "lib2to3", "ensurepip", "venv"} <= excludes
    assert "unittest" not in excludes

    # 4) Unused qt6pdfquick dropped while Ebook Scheme 09 Qt6Pdf / Qt6PdfWidgets stay 100% intact
    common_drop = set(ns_with["COMMON_DROP"])
    assert "qt6pdfquick" in common_drop
    assert keep_fn(("PySide6/Qt6PdfQuick.dll", "", "BINARY")) is False

    assert "qt6pdf" not in common_drop
    assert "qt6pdfwidgets" not in common_drop
    assert "pyside6/qtpdf" not in common_drop
    for kept_pdf in (
        ("PySide6/QtPdf.pyd", "", "EXTENSION"),
        ("PySide6/QtPdfWidgets.pyd", "", "EXTENSION"),
        ("PySide6/Qt6Pdf.dll", "", "BINARY"),
        ("PySide6/Qt6PdfWidgets.dll", "", "BINARY"),
    ):
        assert keep_fn(kept_pdf) is True, f"_keep must preserve Ebook PDF binary {kept_pdf[0]}"

    # 5) WebEngine PE import-closure guard remains intact
    assert "qt6webenginecore.dll" in ns_with["WEBENGINE_DLLS"]
    assert keep_fn(("PySide6/Qt6WebEngineCore.dll", "", "BINARY")) is True
    assert keep_fn(("PySide6/Qt6PrintSupport.dll", "", "BINARY")) is True
    assert keep_fn(("PySide6/QtPrintSupport.pyd", "", "EXTENSION")) is True


# ====================================================================== 3. build.ps1


def test_build_ps1_bom_syntax_and_installer_ratio_logging(tmp_path: Path) -> None:
    raw = BUILD_PS1_PATH.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "build.ps1 must preserve UTF-8 BOM (\\xef\\xbb\\xbf)"
    assert not raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), "build.ps1 must not double-encode BOM"
    text = raw.decode("utf-8-sig")

    assert "Format-InstallerSizeSummary" in text
    assert "unpacked dist:" in text
    assert "COZONE-Setup-win64-v$version.exe" in text

    ps_exe = str(WINDOWS_POWERSHELL5) if WINDOWS_POWERSHELL5.is_file() else POWERSHELL
    if sys.platform != "win32" or not ps_exe:
        pytest.skip("Windows PowerShell parser unavailable")

    harness = tmp_path / "check_build_ps1.ps1"
    harness.write_text(
        r'''
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:OG_TEST_BUILD, [ref]$tokens, [ref]$errors)
if ($errors.Count -gt 0) {
    $msg = ($errors | ForEach-Object { "$($_.Extent.StartLineNumber): $($_.Message)" }) -join "; "
    throw "build.ps1 syntax errors: $msg"
}
$fn = @($ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq "Format-InstallerSizeSummary"
}, $true))
if ($fn.Count -ne 1) { throw "Missing unique Format-InstallerSizeSummary function in build.ps1" }
Invoke-Expression $fn[0].Extent.Text
$lineNormal = Format-InstallerSizeSummary "COZONE-Setup-win64-v1.1.5.exe" 604.0 290.0
$lineZero = Format-InstallerSizeSummary "COZONE-Setup-win64-v1.1.5.exe" 0.0 0.0
@{
    errors = $errors.Count
    normal = $lineNormal
    zero = $lineZero
} | ConvertTo-Json -Compress
''',
        encoding="utf-8",
    )
    env = dict(os.environ, OG_TEST_BUILD=str(BUILD_PS1_PATH))
    proc = subprocess.run(
        [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["errors"] == 0

    normal = data["normal"]
    assert "COZONE-Setup-win64-v1.1.5.exe" in normal
    assert "604.0 MB" in normal
    assert "290.0 MB" in normal
    assert "48.0%" in normal
    assert "52.0%" in normal

    zero = data["zero"]
    assert "0.0 MB" in zero
    assert "0.0%" in zero


# ====================================================================== 4. Disclosure & Privacy Gate


def test_s07_deliverables_zero_forbidden_disclosure_and_privacy_gate(tmp_path: Path) -> None:
    owned = (SPEC_PATH, ISS_PATH, BUILD_PS1_PATH, THIS_TEST_PATH)
    staged = tmp_path / "s07_privacy_stage"
    staged.mkdir()

    for path in owned:
        assert path.is_file(), f"Missing S07 owned file: {path}"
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

    words_file = tmp_path / "private_words.txt"
    extra = [w.decode("utf-8") for w in needles]
    user_word = os.environ.get("USERNAME", "")
    if len(user_word) >= 4:
        extra.append(user_word)
    words_file.write_text("\n".join(sorted(set(extra or ["localownercheck"]))) + "\n", encoding="utf-8")
    env = dict(os.environ, COZONE_PRIVATE_WORDS=str(words_file))
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(REPO_ROOT / "tools" / "privacy_gate.py"), "--tree", str(staged)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "privacy gate: 0 hits" in proc.stdout
