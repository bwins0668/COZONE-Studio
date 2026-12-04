"""The Windows release builder excludes unrelated DLLs from PATH and restores its caller's environment."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("powershell.exe") or shutil.which("pwsh")
WINDOWS_POWERSHELL5 = Path(os.environ.get("SystemRoot", "C:/Windows")) / \
    "System32/WindowsPowerShell/v1.0/powershell.exe"


def _skip_dependencies_probe_script():
    return r'''
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:OG_TEST_BUILD, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw "build.ps1 does not parse" }
$branches = @($ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.IfStatementAst] -and
    $n.Clauses[0].Item1.Extent.Text -match '^\s*\(?\s*\$SkipDependencies\s*\)?\s*$' -and
    $n.Clauses[0].Item2.Extent.Text.Contains('$checkDependencies')
}, $true))
if ($branches.Count -ne 1) { throw "missing unique SkipDependencies validation branch" }
$statements = @($branches[0].Clauses[0].Item2.Statements)
if ($statements.Count -ne 3) { throw "validation branch must contain exactly three statements" }
$commands = @($statements | ForEach-Object { $_.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.CommandAst]
}, $true) })
if ($commands.Count -ne 1 -or $commands[0].CommandElements[0].Extent.Text -ne '$py' -or
    $commands[0].CommandElements[1].Extent.Text -notin @('-', '-c')) {
    throw "only the real Python validator may run; no pip or sub-build command allowed"
}
function pip { throw "forbidden pip action" }
function python { throw "forbidden venv/install action" }
function Invoke-PyInstaller { throw "forbidden sub-build action" }
function Start-Process { throw "forbidden process launch" }
$py = $env:OG_TEST_PY
$lock = $env:OG_TEST_LOCK
$nativeLock = $env:OG_TEST_NATIVE_LOCK
$SkipDependencies = $true
$global:LASTEXITCODE = 0
"@@BUILD_BRANCH " + (@{ ps_major = $PSVersionTable.PSVersion.Major; statements = $statements.Count
    native_commands = $commands.Count; python_mode = $commands[0].CommandElements[1].Extent.Text } |
    ConvertTo-Json -Compress)
# Execute only this branch's real statements. Never dot-source the builder or invoke its install/else branch.
Invoke-Expression $statements[0].Extent.Text
[System.IO.File]::WriteAllText($env:OG_TEST_CHECKER, $checkDependencies, [System.Text.Encoding]::ASCII)
Invoke-Expression $statements[1].Extent.Text
Invoke-Expression $statements[2].Extent.Text
"@@BUILD_BRANCH_DONE"
'''


@pytest.mark.skipif(sys.platform != "win32" or not WINDOWS_POWERSHELL5.is_file(), reason="Windows PowerShell 5")
@pytest.mark.parametrize("outcome", ["match", "mismatch"])
def test_skip_dependencies_branch_checks_real_metadata_with_unicode_space_lock_paths(outcome, og_tmp):
    build_python = Path(os.environ.get("OG_TEST_BUILD_PYTHON", sys.executable)).resolve()
    assert build_python.is_file(), f"build interpreter is unavailable: {build_python}"
    metadata = subprocess.run(
        [str(build_python), "-I", "-c", "import json,platform,sys; import importlib.metadata as m; "
         "print(json.dumps(dict(executable=sys.executable,python=platform.python_version(),requests=m.version('requests'))))"],
        capture_output=True, check=True, timeout=30,
    )
    build_runtime = json.loads(metadata.stdout)
    print(f"Build interpreter metadata: {build_runtime}")
    folder = og_tmp / "空 格 依赖锁"
    folder.mkdir()
    lock, native = folder / "requirements 中文.lock.txt", folder / "requirements 原生 空格.lock.txt"
    text = (ROOT / "requirements.lock.txt").read_text("utf-8-sig")
    if outcome == "mismatch":
        text, count = re.subn(r"(?m)^requests==[^\s;]+", "requests==0.0.0", text)
        assert count == 1
    lock.write_text(text, encoding="utf-8-sig")
    native.write_bytes((ROOT / "requirements.native.lock.txt").read_bytes())
    harness = og_tmp / "skip_dependencies.ps1"
    harness.write_text(_skip_dependencies_probe_script(), encoding="utf-8")
    env = dict(os.environ, OG_TEST_BUILD=str(ROOT / "build.ps1"), OG_TEST_PY=str(build_python),
               OG_TEST_LOCK=str(lock), OG_TEST_NATIVE_LOCK=str(native), OG_TEST_CHECKER=str(og_tmp / "checker.py"),
               PIP_NO_INDEX="1", PIP_NO_INPUT="1")
    command = [str(WINDOWS_POWERSHELL5), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", str(harness)]
    process = subprocess.run(command, env=env, capture_output=True, timeout=30,
                             creationflags=subprocess.CREATE_NO_WINDOW)
    (og_tmp / "stdout.bin").write_bytes(process.stdout)
    (og_tmp / "stderr.bin").write_bytes(process.stderr)
    stdout, stderr = (part.decode("utf-8", "replace") for part in (process.stdout, process.stderr))
    print(f"PowerShell5 {outcome} exit={process.returncode}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}")
    header = next(line.removeprefix("@@BUILD_BRANCH ") for line in stdout.splitlines()
                  if line.startswith("@@BUILD_BRANCH "))
    info = json.loads(header)
    assert info["ps_major"] == 5 and info["statements"] == 3 and info["native_commands"] == 1
    assert "forbidden" not in stdout + stderr
    if outcome == "match":
        assert process.returncode == 0, stdout + stderr
        assert "Validated 18 locked dependencies; no packages installed" in stdout
        assert "@@BUILD_BRANCH_DONE" in stdout
    else:
        assert process.returncode != 0
        assert "Existing build environment does not match lock files" in stdout + stderr
        diagnostic = f"requests: installed {build_runtime['requests']}, required 0.0.0"
        assert diagnostic in stdout + stderr
        assert "@@BUILD_BRANCH_DONE" not in stdout


@pytest.mark.skipif(sys.platform != "win32" or not POWERSHELL, reason="Windows release builder")
@pytest.mark.parametrize("outcome", ["ok", "nonzero", "throw"])
def test_pyinstaller_excludes_foreign_dll_paths_and_always_restores_path(outcome, og_tmp):
    # Load only the real function's AST, so the test neither installs dependencies nor builds a bundle. A mock
    # Python command captures what the actual PyInstaller invocation would inherit, including failure paths.
    harness = og_tmp / "build_env.ps1"
    harness.write_text(r'''
$ErrorActionPreference = "Stop"
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:OG_TEST_BUILD, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw "build.ps1 does not parse" }
$functions = @($ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq "Invoke-PyInstaller"
}, $true))
if ($functions.Count -ne 1) { throw "missing Invoke-PyInstaller" }
Invoke-Expression $functions[0].Extent.Text
function Build-Python {
    if ($args[0] -eq "-I") {
        $global:LASTEXITCODE = 0
        return $env:OG_TEST_BASE
    }
    $script:seenPath = $env:PATH
    $script:seenArgs = @($args)
    if ($env:OG_TEST_OUTCOME -eq "throw") { throw "simulated build failure" }
    $global:LASTEXITCODE = $(if ($env:OG_TEST_OUTCOME -eq "nonzero") { 7 } else { 0 })
}
$py = Join-Path $env:OG_TEST_VENV "Scripts\Build-Python"
# A function with the absolute command name lets the real wrapper use a realistic Python Scripts directory.
Set-Item -LiteralPath ("Function:" + $py) -Value (Get-Item Function:Build-Python).ScriptBlock
$before = $env:PATH
$errorText = $null
try { Invoke-PyInstaller "test-dist" "test-work" } catch { $errorText = $_.Exception.Message }
@{ before = $before; after = $env:PATH; seen = $script:seenPath; args = $script:seenArgs; error = $errorText } |
    ConvertTo-Json -Compress
''', encoding="utf-8")
    venv = og_tmp / "build venv"
    foreign = og_tmp / "foreign-dlls"
    env = dict(os.environ, OG_TEST_BUILD=str(ROOT / "build.ps1"), OG_TEST_BASE=sys.base_prefix,
               OG_TEST_VENV=str(venv), OG_TEST_OUTCOME=outcome,
               PATH=str(foreign) + os.pathsep + os.environ.get("PATH", ""))
    command = [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)]
    p = subprocess.run(command, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=30)
    assert p.returncode == 0, p.stdout + p.stderr
    result = json.loads(p.stdout)
    assert result["before"] == result["after"] == env["PATH"]
    expected = [venv / "Scripts", Path(sys.base_prefix), Path(sys.base_prefix) / "DLLs",
                Path(os.environ["SystemRoot"]) / "System32", Path(os.environ["SystemRoot"])]
    assert [os.path.normcase(p) for p in result["seen"].split(os.pathsep)] == [
        os.path.normcase(str(p)) for p in expected]
    assert str(foreign) not in result["seen"]
    assert result["args"] == ["-m", "PyInstaller", "COZONE.spec", "--noconfirm", "--clean",
                              "--distpath", "test-dist", "--workpath", "test-work"]
    if outcome == "ok":
        assert result["error"] is None
    else:
        expected_error = "PyInstaller failed" if outcome == "nonzero" else "simulated build failure"
        assert result["error"] and expected_error in result["error"]


@pytest.mark.skipif(sys.platform != "win32" or not POWERSHELL, reason="Windows release builder")
@pytest.mark.parametrize("outcome", ["ok", "failed", "empty", "invalid", "timeout", "wait_error", "launch_error"])
def test_bundle_probe_has_a_deadline_and_only_stops_its_own_process_tree(outcome, og_tmp):
    # Fake process handles exercise the actual builder function without sleeping for its 120-second deadline or
    # terminating any real process. The fake timeout still checks both taskkill's /PID /T /F and bounded cleanup.
    harness = og_tmp / "probe_env.ps1"
    harness.write_text(r'''
$ErrorActionPreference = "Stop"
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:OG_TEST_BUILD, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw "build.ps1 does not parse" }
$functions = @($ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq "Invoke-BundleProbe"
}, $true))
if ($functions.Count -ne 1) { throw "missing Invoke-BundleProbe" }
Invoke-Expression $functions[0].Extent.Text
$script:started = @(); $script:waits = @(); $script:refreshed = $false; $script:retained = $false
function Start-Process {
    param($FilePath, $ArgumentList, $WindowStyle, [switch]$PassThru, $RedirectStandardOutput,
          $RedirectStandardError, $ErrorAction, [switch]$Wait)
    $script:started += @{ file = $FilePath; args = @($ArgumentList); style = $WindowStyle; wait = [bool]$Wait }
    if ($FilePath -like "*taskkill.exe") {
        $killer = [PSCustomObject]@{ Id = 654 }
        $killer | Add-Member ScriptMethod WaitForExit {
            param($ms)
            $script:waits += $ms
            $script:probe.HasExited = $true
            return $true
        }
        return $killer
    }
    if ($env:OG_TEST_CASE -eq "launch_error") { throw "fake launch error" }
    $text = switch ($env:OG_TEST_CASE) {
        "empty" { "" }
        "invalid" { "not JSON" }
        default { '{"ok":true,"note":""}' }
    }
    Set-Content -LiteralPath $RedirectStandardOutput -Value $text -NoNewline -Encoding ASCII
    Set-Content -LiteralPath $RedirectStandardError -Value "fake probe stderr" -NoNewline -Encoding ASCII
    $script:probe = [PSCustomObject]@{
        Id = 321; ExitCode = $(if ($env:OG_TEST_CASE -eq "failed") { 6 } else { 0 })
        HasExited = $env:OG_TEST_CASE -notin @("timeout", "wait_error")
    }
    $script:probe | Add-Member ScriptProperty Handle { $script:retained = $true; return 42 }
    $script:probe | Add-Member ScriptMethod WaitForExit {
        param($ms)
        if (-not $script:retained) { throw "PassThru handle not retained" }
        $script:waits += $ms
        if ($env:OG_TEST_CASE -eq "wait_error" -and -not $this.HasExited) { throw "fake wait error" }
        return $this.HasExited
    }
    $script:probe | Add-Member ScriptMethod Refresh { $script:refreshed = $true }
    return $script:probe
}
$errorText = $null; $result = $null
try {
    $result = Invoke-BundleProbe "probe.exe" @("--native-probe", "bt") `
        (Join-Path $env:OG_TEST_TMP "out.json") (Join-Path $env:OG_TEST_TMP "err.txt") "native-probe bt full" 120
} catch { $errorText = $_.Exception.Message }
@{ started = @($script:started); waits = @($script:waits); refreshed = $script:refreshed
   error = $errorText; result = $result } | ConvertTo-Json -Depth 6 -Compress
''', encoding="utf-8")
    env = dict(os.environ, OG_TEST_BUILD=str(ROOT / "build.ps1"), OG_TEST_TMP=str(og_tmp), OG_TEST_CASE=outcome)
    command = [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)]
    p = subprocess.run(command, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=30)
    assert p.returncode == 0, p.stdout + p.stderr
    result = json.loads(p.stdout)
    started = result["started"]
    assert started[0] == {"file": "probe.exe", "args": ["--native-probe", "bt"], "style": "Hidden", "wait": False}
    assert all(not c["wait"] and c["style"] == "Hidden" for c in started)
    if outcome == "launch_error":
        assert not result["waits"]
    else:
        assert result["waits"][0] == 120000
    if outcome in ("timeout", "wait_error"):
        assert len(started) == 2
        assert Path(started[1]["file"]) == Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        assert started[1]["args"] == ["/PID", "321", "/T", "/F"]
        assert result["waits"] == [120000, 10000, 5000]
    else:
        assert len(started) == 1
    if outcome == "ok":
        assert result["error"] is None and result["result"]["Info"]["ok"] is True
        assert result["result"]["ExitCode"] == 0 and result["refreshed"] is True
    else:
        error = result["error"]
        assert error and "native-probe bt full" in error
        expected = {"failed": "exit code 6", "empty": "printed nothing", "invalid": "invalid JSON",
                    "timeout": "timed out after 120 seconds", "wait_error": "fake wait error",
                    "launch_error": "fake launch error"}[outcome]
        assert expected in error, error
        if outcome in ("failed", "empty", "invalid"):
            assert "fake probe stderr" in error


@pytest.mark.skipif(sys.platform != "win32" or not POWERSHELL, reason="Windows release builder")
def test_a_real_short_probe_keeps_its_exit_code_on_windows_powershell(og_tmp):
    # PassThru + WaitForExit can report a null ExitCode in Windows PowerShell 5 unless the process handle was
    # retained before waiting. A tiny real child catches that API behaviour, without loading the app or its DLLs.
    tiny = og_tmp / "tiny.py"
    tiny.write_text('print(\'{"ok":true}\')\n', encoding="utf-8")
    harness = og_tmp / "real_probe.ps1"
    harness.write_text(r'''
$ErrorActionPreference = "Stop"
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:OG_TEST_BUILD, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw "build.ps1 does not parse" }
$fn = $ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq "Invoke-BundleProbe"
}, $true)
Invoke-Expression $fn[0].Extent.Text
Invoke-BundleProbe $env:OG_TEST_PY @("-X", "utf8", $env:OG_TEST_TINY) `
    (Join-Path $env:OG_TEST_TMP "out.json") (Join-Path $env:OG_TEST_TMP "err.txt") "tiny real process" 30 |
    ConvertTo-Json -Depth 4 -Compress
''', encoding="utf-8")
    env = dict(os.environ, OG_TEST_BUILD=str(ROOT / "build.ps1"), OG_TEST_PY=sys.executable,
               OG_TEST_TINY=str(tiny), OG_TEST_TMP=str(og_tmp))
    command = [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)]
    p = subprocess.run(command, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=40)
    assert p.returncode == 0, p.stdout + p.stderr
    result = json.loads(p.stdout)
    assert result["ExitCode"] == 0 and result["Info"]["ok"] is True, result
