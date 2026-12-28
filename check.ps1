# COZONE 一条命令的检查（v0.16）：ruff + 像素探针 + 全套离线测试 + 行为差异门禁（默认 300 例）。
#   powershell -File check.ps1                        ruff（ruff.toml：E、F）、tests/visual、pytest -n 10、behaviour_diff --ref <RELEASE_REF>
#   powershell -File check.ps1 --shots                再跑截图门禁：1.0 倍（tests/test_screenshots.py）和 1.5 倍（screenshots.py --scale 1.5）
#   powershell -File check.ps1 -Skip gate,tests       跳过某几步（ruff、visual、tests、gate、shots）
#   powershell -File check.ps1 -Python <python.exe>   默认 %LOCALAPPDATA%\Temp\og\venv\Scripts\python.exe（其次 venv-test）
#   powershell -File check.ps1 -Workers 6             全套测试的 xdist 并行度（默认 10；机器较慢时可降）
# 不联网，不碰 %APPDATA%\COZONE：测试由 tests/conftest.py 隔离，门禁的子进程用各自的临时配置目录，1.5 倍截图在
# %LOCALAPPDATA%\Temp\og\check_shots 下用临时的 APPDATA / USERPROFILE。缺少的部分（tests/visual、--scale）跳过并写明。
# 退出码：0 = 全部通过（跳过的不算失败），1 = 有一步失败，2 = 找不到 Python。
param([switch]$Shots, [string]$Python = "", [string]$Skip = "", [string]$Workers = "10")
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$doShots = $Shots -or ($args -contains "--shots")
if (-not $Workers -or $Workers -notmatch '^\d+$') { throw "Workers must be a number" }
if (-not $Python) {
    # Prefer explicit env override and D:\og-venv-test before legacy C-drive temp venvs.
    $candidates = @()
    if ($env:COZONE_PYTHON) { $candidates += $env:COZONE_PYTHON }
    $candidates += "D:\og-venv-test\Scripts\python.exe"
    $candidates += (Join-Path $env:LOCALAPPDATA "Temp\og\venv\Scripts\python.exe")
    $candidates += (Join-Path $env:LOCALAPPDATA "Temp\og\venv-test\Scripts\python.exe")
    foreach ($path in $candidates) {
        if ($path -and (Test-Path -LiteralPath $path -PathType Leaf)) { $Python = $path; break }
    }
    if (-not $Python) { $Python = "D:\og-venv-test\Scripts\python.exe" }
}
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    Write-Host "找不到 Python：$Python（用 -Python 指定装好测试工具的 python.exe）"
    exit 2
}
# A directory that merely exists is not an environment: verify the tools the checks import before running.
$prevEap = $ErrorActionPreference
$ok = $false
try {
    $ErrorActionPreference = 'Continue'
    & $Python -c "import pytest, ruff, PySide6, PyInstaller" 2>$null
    $ok = ($LASTEXITCODE -eq 0)
} finally {
    $ErrorActionPreference = $prevEap
}
if (-not $ok) {
    Write-Host "Python 环境不完整（需要 pytest、ruff、PySide6、PyInstaller）：$Python"
    exit 2
}
# Keep byte-code out of the repository: it lives in a synced folder, and per-run cache churn there is needless IO.
if (-not $env:PYTHONPYCACHEPREFIX) { $env:PYTHONPYCACHEPREFIX = Join-Path $env:LOCALAPPDATA "Temp\og\pycache" }
$skips = @($Skip -split "," | ForEach-Object { $_.Trim().ToLower() } | Where-Object { $_ })
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$results = [ordered]@{}
$failed = $false

function Note([string]$name, [int]$code, [datetime]$t0) {
    $secs = [int]((Get-Date) - $t0).TotalSeconds
    if ($code -eq 0) {
        $script:results[$name] = "通过（$secs 秒）"
    } else {
        $script:results[$name] = "失败，退出码 $code（$secs 秒）"
        $script:failed = $true
    }
}

function Head([string]$text) {
    Write-Host ""
    Write-Host "==== $text ===="
}

Push-Location $root
try {
    # ---- 1 ruff
    if ($skips -contains "ruff") { $results["ruff"] = "跳过（-Skip）" } else {
        Head "ruff（ruff.toml：E、F）"
        $t0 = Get-Date
        & $Python -m ruff check --config ruff.toml cozone tests tools run_cozone.py
        Note "ruff" $LASTEXITCODE $t0
    }

    # ---- 1.5 privacy gate
    if ($skips -contains "privacy") { $results["隐私门禁"] = "跳过（-Skip）" } else {
        Head "隐私门禁（tools/privacy_gate.py --tree cozone）"
        $t0 = Get-Date
        & $Python -X utf8 tools/privacy_gate.py --tree (Join-Path $root "cozone")
        Note "隐私门禁" $LASTEXITCODE $t0
    }

    # ---- 2 the pixel probes (tests/visual, also part of the whole suite: run first for a quick answer)
    if ($skips -contains "visual") { $results["像素探针 tests/visual"] = "跳过（-Skip）" }
    elseif (-not (Test-Path (Join-Path $root "tests\visual"))) { $results["像素探针 tests/visual"] = "跳过（还没有 tests/visual）" }
    else {
        Head "像素探针 tests/visual"
        $t0 = Get-Date
        & $Python -X utf8 -m pytest tests/visual -q -p no:cacheprovider -n 0
        Note "像素探针 tests/visual" $LASTEXITCODE $t0
    }

    # ---- 3 the whole offline suite
    if ($skips -contains "tests") { $results["全套测试"] = "跳过（-Skip）" } else {
        Head "全套离线测试（tools/run_modules.py --jobs $Workers）"
        $t0 = Get-Date
        $suiteOut = Join-Path $env:TEMP "cozone_check_suite.json"
        & $Python -X utf8 tools/run_modules.py $root $suiteOut --jobs $Workers
        Note "全套测试" $LASTEXITCODE $t0
    }

    # ---- 4 the behaviour-diff gate against this round's reference
    $m = Select-String -Path (Join-Path $root "tests\tools\behaviour_diff.py") -Pattern '^RELEASE_REF = "([0-9a-f]+)"'
    $ref = $(if ($m) { $m.Matches[0].Groups[1].Value } else { "" })
    if ($skips -contains "gate") { $results["行为差异门禁"] = "跳过（-Skip）" }
    elseif (-not $ref) { $results["行为差异门禁"] = "失败（behaviour_diff.py 里没有 RELEASE_REF）"; $failed = $true }
    else {
        Head "行为差异门禁（--ref $ref，每个驱动默认 300 例）"
        $t0 = Get-Date
        $env:PYTHONHASHSEED = "0"
        try {
            & $Python -X utf8 tests/tools/behaviour_diff.py --ref $ref
            Note "行为差异门禁" $LASTEXITCODE $t0
        } finally {
            Remove-Item Env:PYTHONHASHSEED -ErrorAction SilentlyContinue
        }
    }

    # ---- 5 the screenshot gates (--shots)
    if (-not $doShots) { $results["截图门禁"] = "未运行（加 --shots）" }
    elseif ($skips -contains "shots") { $results["截图门禁"] = "跳过（-Skip）" }
    else {
        Head "截图门禁 1.0 倍（tests/test_screenshots.py）"
        $t0 = Get-Date
        $env:OG_SHOTS = "1"
        try {
            & $Python -X utf8 -m pytest tests/test_screenshots.py -q -p no:cacheprovider -n 0
            Note "截图门禁 1.0 倍" $LASTEXITCODE $t0
        } finally {
            Remove-Item Env:OG_SHOTS -ErrorAction SilentlyContinue
        }
        $script150 = Join-Path $root "tests\gui_scripts\screenshots.py"
        if (-not (Select-String -Path $script150 -Pattern "--scale" -SimpleMatch -Quiet)) {
            $results["截图门禁 1.5 倍"] = "跳过（screenshots.py 还没有 --scale）"
        } else {
            Head "截图门禁 1.5 倍（screenshots.py --scale 1.5）"
            $t0 = Get-Date
            $work = Join-Path $env:LOCALAPPDATA "Temp\og\check_shots"
            if (Test-Path $work) { Remove-Item -Recurse -Force $work }
            $out = Join-Path $work "out"
            $saved = @{}
            foreach ($k in "APPDATA", "LOCALAPPDATA", "USERPROFILE", "OG_TEST_HOME") {
                $saved[$k] = [Environment]::GetEnvironmentVariable($k)
            }
            try {
                foreach ($k in "APPDATA", "LOCALAPPDATA", "USERPROFILE", "OG_TEST_HOME") {
                    $dir = Join-Path $work $k.ToLower()
                    New-Item -ItemType Directory -Force $dir | Out-Null
                    [Environment]::SetEnvironmentVariable($k, $dir)
                }
                & $Python -X utf8 tests/gui_scripts/screenshots.py --scale 1.5 --themes light,dark --out $out --no-readme --platform windows
                $code = $LASTEXITCODE
                if ($code -eq 0) {
                    $prevEap = $ErrorActionPreference
                    $ok = $false
                    try {
                        $ErrorActionPreference = 'Continue'
                        & $Python -X utf8 -c "import json,sys; sys.path.insert(0, 'tests'); from test_screenshots import _violations; d = json.load(open(sys.argv[1], encoding='utf-8')); bad = [t + ': ' + v for t, r in d.items() if isinstance(r, dict) and 'results' in r for v in _violations(r['results'])]; print('\n'.join(bad[:60]) if bad else '0 条发现'); sys.exit(1 if bad else 0)" (Join-Path $out "checks@150.json")
                        $ok = ($LASTEXITCODE -eq 0)
                        $code = $(if ($ok) { 0 } else { $LASTEXITCODE })
                    } finally {
                        $ErrorActionPreference = $prevEap
                    }
                }
                Note "截图门禁 1.5 倍" $code $t0
            } finally {
                foreach ($k in $saved.Keys) { [Environment]::SetEnvironmentVariable($k, $saved[$k]) }
            }
        }
    }
} finally {
    Pop-Location
}

Head "结果"
foreach ($k in $results.Keys) { Write-Host ("  {0}：{1}" -f $k, $results[$k]) }
if ($failed) { exit 1 }
exit 0
