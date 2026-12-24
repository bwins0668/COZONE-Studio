# Builds COZONE into tested application folders and the Windows Setup EXE installer.
#   powershell -File build.ps1          -> COZONE-Setup-win64-v<ver>.exe + SHA256SUMS-win64.txt (完整版, default full-only, with built-in login browser)
#   powershell -File build.ps1 -Full    -> full Setup EXE installer
#   powershell -File build.ps1 -Lite -NoZip -> lite folder only (legacy opt-in, no installer)
#   powershell -File build.ps1 -NoZip   -> build the folder(s) only (alias: -NoInstaller)
# Build dirs live in a short temp path because deep Qt paths exceed Windows' 260-char limit.
# Nothing is written into the repository (it may live in a synced folder): dist/work dirs are
# %LOCALAPPDATA%\Temp\og\dist-<variant> / build-<variant>, installers go to %LOCALAPPDATA%\Temp\og\release\.
# Dependencies are installed from requirements.lock.txt (exact versions) so builds are reproducible;
# requirements.txt stays the loose spec for development.
#   powershell -File build.ps1 -Tag b    -> build into dist-full-b / dist-lite-b (e.g. while a soak test still runs the
#                                          exe from the default folders); installers keep their normal names
# The native dependencies (deno, yt-dlp-ejs, and v0.44 libtorrent for the full variant) come from
# requirements.native.lock.txt, installed with --require-hashes --no-deps, from local wheel folders when there are any:
#   -NativeWheels "<dir>;<dir>"          (default: the subfolders of %LOCALAPPDATA%\Temp\og\dl014 when it exists, else PyPI)
#   -WheelHouse <dir>                    -> requirements.lock.txt from that folder only (an offline build)
#   -Venv <dir> / -OutRoot <dir>         -> another build venv / another folder for dist-*, build-*, release and the
#                                          selfcheck files (defaults: %LOCALAPPDATA%\Temp\og\venv and ...\og)
#   -NativeSourceCompanion <path>        -> path to NOTICE GPL source companion (alias: -NativeSourceZip)
#   -SkipDependencies                  -> verify the existing locked versions; never install packages or create a venv
# Every bundle must pass --native-probe js with an isolated profile.  v0.44: the full bundle carries the built-in
# BT transport (libtorrent + bt_engine / bt_session), the lite bundle excludes it (the runtime gate reports the hint).
param([switch]$Full, [switch]$Lite, [Alias('NoInstaller')][switch]$NoZip, [string]$Tag = "", [string]$NativeWheels = "",
      [string]$WheelHouse = "", [string]$Venv = "", [string]$OutRoot = "", [switch]$SkipDependencies,
      [Alias('NativeSourceZip')][string]$NativeSourceCompanion = "")
$ErrorActionPreference = "Stop"
# Probe runs of the built exe (gui-exit-gate) must never add or repair the user's desktop shortcut.
$env:COZONE_NO_DESKTOP_SHORTCUT = "1"
if ($Tag -and $Tag -notmatch '^[A-Za-z0-9_-]+$') { throw "Tag may only contain letters, digits, underscore and hyphen" }
$root = $PSScriptRoot
$ogHome = Join-Path $env:LOCALAPPDATA "Temp\og"
$og = [System.IO.Path]::GetFullPath($(if ($OutRoot) { $OutRoot } else { $ogHome }))
$venv = $(if ($Venv) { $Venv } else { Join-Path $ogHome "venv" })
$py = Join-Path $venv "Scripts\python.exe"
$release = Join-Path $og "release"
New-Item -ItemType Directory -Force $release | Out-Null

if (-not (Test-Path $py)) {
    if ($SkipDependencies) { throw "-SkipDependencies requires an existing venv: $py" }
    python -m venv $venv
    if (-not $WheelHouse) { & $py -m pip install --upgrade pip }
}
$lock = Join-Path $root "requirements.lock.txt"
if (-not $SkipDependencies -and $WheelHouse) {
    & $py -m pip install -q --no-index --find-links $WheelHouse -r $lock
} elseif (-not $SkipDependencies) {
    & $py -m pip install -q -r $lock
}
if (-not $SkipDependencies -and $LASTEXITCODE -ne 0) { throw "pip install -r requirements.lock.txt failed" }

# v0.14 native dependencies: exact versions and sha256 only, never their dependencies
$nativeLock = Join-Path $root "requirements.native.lock.txt"
$wheelDirs = @()
if ($NativeWheels) {
    $wheelDirs = @($NativeWheels -split ";" | Where-Object { $_ })
} elseif (Test-Path (Join-Path $ogHome "dl014")) {
    $wheelDirs = @(Get-ChildItem (Join-Path $ogHome "dl014") -Directory | ForEach-Object { $_.FullName })
}
$pipArgs = @("-m", "pip", "install", "-q", "--require-hashes", "--no-deps")
if ($wheelDirs.Count) {
    $pipArgs += "--no-index"
    foreach ($d in $wheelDirs) { $pipArgs += @("--find-links", $d) }
    Write-Host "native wheels from: $($wheelDirs -join ', ')"
}
if ($SkipDependencies) {
    $checkDependencies = @'
import importlib.metadata as metadata
import pathlib, re, sys
problems = []
count = 0
for filename in sys.argv[1:]:
    for line in pathlib.Path(filename).read_text(encoding="utf-8-sig").splitlines():
        match = re.match(r"^\s*([A-Za-z0-9_.-]+)==([^\s;]+)", line)
        if not match:
            continue
        name, expected = match.groups()
        try:
            actual = metadata.version(name)
        except metadata.PackageNotFoundError:
            actual = "missing"
        count += 1
        if actual != expected:
            problems.append(f"{name}: installed {actual}, required {expected}")
if problems:
    raise SystemExit("Existing build environment does not match lock files:\n" + "\n".join(problems))
print(f"Validated {count} locked dependencies; no packages installed")
'@
    # Windows PowerShell 5 rewrites quotes inside native -c arguments. The ASCII Python source travels on
    # stdin instead; lock paths remain separate argv entries, including spaces and Unicode characters.
    $checkDependencies | & $py - $lock $nativeLock
    if ($LASTEXITCODE -ne 0) { throw "Existing dependency validation failed; no packages installed" }
} else {
    & $py @pipArgs -r $nativeLock
    if ($LASTEXITCODE -ne 0) { throw "pip install --require-hashes -r requirements.native.lock.txt failed" }
}
$native = @{}
foreach ($line in Get-Content $nativeLock) {
    if ($line -match '^\s*([A-Za-z0-9_.-]+)==([^\s;]+)') { $native[$Matches[1].ToLower()] = $Matches[2] }
}

$verLine = Get-Content (Join-Path $root "cozone\__init__.py") -Encoding UTF8 | Select-String -Pattern '__version__\s*=\s*"([^"]+)"'
$version = if ($verLine) { $verLine.Matches[0].Groups[1].Value } else { "0.0.0" }

if (-not $Full -and -not $Lite) { $Full = $true; $Lite = $false }
Set-Location $root

function Invoke-BundleProbe([string]$exe, [string[]]$probeArgs, [string]$outFile, [string]$errFile,
                            [string]$label, [int]$timeoutSeconds) {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    try {
        $p = Start-Process -FilePath $exe -ArgumentList $probeArgs -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput $outFile -RedirectStandardError $errFile -ErrorAction Stop
        # Windows PowerShell 5's PassThru object otherwise loses ExitCode when the process exits before it has
        # opened a handle (WaitForExit alone is insufficient). Retain this process's handle before waiting.
        $null = $p.Handle
    } catch {
        throw "${label} could not start: $($_.Exception.Message)"
    }
    $finished = $false
    $waitError = ""
    try { $finished = $p.WaitForExit($timeoutSeconds * 1000) } catch { $waitError = $_.Exception.Message }
    if (-not $finished) {
        $stopError = ""
        if (-not $p.HasExited) {
            try {
                # This handle belongs to the process started above. Never stop by executable name: another build,
                # a soak or the user's GUI may be running the same exe. taskkill /T also ends this probe's children
                # and works on Windows PowerShell 5 (Process.Kill(bool) does not).
                $killer = Start-Process -FilePath (Join-Path $env:SystemRoot "System32\taskkill.exe") `
                    -ArgumentList @("/PID", [string]$p.Id, "/T", "/F") -WindowStyle Hidden -PassThru -ErrorAction Stop
                if (-not $killer.WaitForExit(10000)) {
                    Stop-Process -InputObject $killer -Force -ErrorAction SilentlyContinue
                    $stopError = "; terminating the probe tree timed out"
                } elseif (-not $p.WaitForExit(5000)) {
                    $stopError = "; the probe tree did not exit after taskkill"
                }
            } catch { $stopError = "; terminating the probe tree failed: $($_.Exception.Message)" }
        }
        if ($waitError) { throw "${label} wait failed: ${waitError}${stopError}" }
        throw "${label} timed out after ${timeoutSeconds} seconds${stopError}"
    }
    $sw.Stop()
    $p.Refresh()
    # Get-Content -Raw returns null for a zero-byte file on Windows PowerShell 5: guard before calling .Trim().
    [string]$json = Get-Content -LiteralPath $outFile -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
    [string]$stderr = Get-Content -LiteralPath $errFile -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
    if ($json) { $json = $json.Trim() }
    if ($stderr) { $stderr = $stderr.Trim() }
    if ($p.ExitCode -ne 0) { throw "${label} failed with exit code $($p.ExitCode) (stdout: $json; stderr: $stderr)" }
    if (-not $json) { throw "${label} printed nothing (stderr: $stderr)" }
    try { $info = $json | ConvertFrom-Json -ErrorAction Stop } catch {
        throw "${label} printed invalid JSON: $($_.Exception.Message) (stdout: $json; stderr: $stderr)"
    }
    return [PSCustomObject]@{ Info = $info; Json = $json; ExitCode = $p.ExitCode; Seconds = $sw.Elapsed.TotalSeconds }
}

function Test-SelfCheck([string]$folder, [string]$name) {
    # Run-time proof that the bundle delivers what its variant promises (a file list is not one: in
    # v0.5.1 every DLL was "present" yet ``import PySide6.QtWebEngineWidgets`` failed in the full build).
    # COZONE.exe is a windowed exe, so its stdout only reaches us through a redirect.  --selfcheck
    # starts no Qt application and no child process. The wrapper also bounds a blocked native import.
    $exe = Join-Path $folder "COZONE.exe"
    $outFile = Join-Path $og "selfcheck-$name.json"
    $errFile = Join-Path $og "selfcheck-$name.err"
    $result = Invoke-BundleProbe $exe @("--selfcheck") $outFile $errFile "selfcheck $name" 30
    Write-Host ("selfcheck {0} ({1:N1} s, exit {2}): {3}" -f $name, $result.Seconds, $result.ExitCode, $result.Json)
    $info = $result.Info
    if ($info.variant -ne $name) { throw "selfcheck ${name}: bundle reports variant '$($info.variant)'" }
    $wantWebEngine = ($name -eq "full")
    if ([bool]$info.webengine -ne $wantWebEngine) { throw "selfcheck ${name}: webengine=$($info.webengine), expected $wantWebEngine" }
    if ($info.version -ne $version) { throw "selfcheck ${name}: bundle reports version '$($info.version)', building $version" }
    # v0.11 in-app video playback: both variants carry QtMultimedia and exactly the backend the spec kept.  Without
    # it nothing fails visibly - 大图浏览 just hands every video to the system player.
    $wantMedia = $(if ($env:OG_MEDIA_BACKEND) { $env:OG_MEDIA_BACKEND.Trim().ToLower() } else { "ffmpeg" })
    if ($info.multimedia -ne $wantMedia) { throw "selfcheck ${name}: multimedia=$($info.multimedia), expected $wantMedia" }
    if ($result.Seconds -gt 10) { Write-Warning "selfcheck ${name} took $($result.Seconds) s (expected < 3 s warm)" }
    # v0.14: the native parts, as files (the probes below load them).  v0.44: the BT transport itself is verified
    # per variant in Test-NativeFiles; __main__'s selfcheck field still reports the retirement value pending its own
    # revival, so only the resource-search promise is asserted here.
    if ($info.resource_search -ne $true) {
        throw "selfcheck ${name}: expected resource search to stay available"
    }
    if ($info.static_media_discovery -isnot [bool] -or $info.static_media_discovery -ne $true) {
        throw "selfcheck ${name}: static media discovery is unavailable"
    }
    if ($info.browser_media_capture -isnot [bool] -or $info.browser_media_capture -ne $wantWebEngine) {
        throw "selfcheck ${name}: browser media capture differs from the bundle variant"
    }
    $wantMediaTypes = @("audio", "dash", "document", "hls", "image", "subtitle", "video")
    $actualMediaTypes = @($info.media_types)
    if ($actualMediaTypes.Count -ne $wantMediaTypes.Count -or
        @($actualMediaTypes | Where-Object { $_ -isnot [string] }).Count -ne 0 -or
        @(Compare-Object -ReferenceObject $wantMediaTypes -DifferenceObject @($actualMediaTypes | Sort-Object -Unique) -CaseSensitive).Count -ne 0) {
        throw "selfcheck ${name}: expected actual media discovery for the seven reviewed types"
    }
    foreach ($capability in @("music_aggregation", "ebook_aggregation", "lossless_selection")) {
        $capabilityValue = $info.$capability
        if ($capabilityValue -isnot [bool] -or $capabilityValue -ne $true) {
            throw "selfcheck ${name}: collection capability '$capability' is unavailable"
        }
    }
    if ($info.yt_dlp_ejs -ne $native["yt-dlp-ejs"]) { throw "selfcheck ${name}: yt_dlp_ejs=$($info.yt_dlp_ejs), expected $($native['yt-dlp-ejs'])" }
    if (-not $info.js_runtime.ok -or $info.js_runtime.version -ne $native["deno"]) { throw "selfcheck ${name}: js_runtime $($info.js_runtime | ConvertTo-Json -Compress), expected deno $($native['deno'])" }
}

function Test-NativeProbe([string]$folder, [string]$name, [string]$part) {
    # v0.14: one native part loaded for real (COZONE.exe --native-probe <part>), with a temporary %APPDATA% and
    # %USERPROFILE%: the bundled deno running the bundled yt-dlp-ejs scripts. A failure stops the build.
    $exe = Join-Path $folder "COZONE.exe"
    $outFile = Join-Path $og "probe-$part-$name.json"
    $errFile = Join-Path $og "probe-$part-$name.err"
    $tmp = Join-Path $og ("probe-$part-$name-env-" + [Guid]::NewGuid().ToString('N'))
    $resolvedProbe = [System.IO.Path]::GetFullPath($tmp)
    $resolvedRoot = $og.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
    if (-not $resolvedProbe.StartsWith($resolvedRoot, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Probe directory escaped build output: $resolvedProbe"
    }
    New-Item -ItemType Directory -Force (Join-Path $tmp "appdata"), (Join-Path $tmp "home") | Out-Null
    $saved = @{ APPDATA = $env:APPDATA; USERPROFILE = $env:USERPROFILE; LOCALAPPDATA = $env:LOCALAPPDATA }
    try {
        $env:APPDATA = Join-Path $tmp "appdata"; $env:USERPROFILE = Join-Path $tmp "home"
        $env:LOCALAPPDATA = Join-Path $tmp "home\AppData\Local"
        New-Item -ItemType Directory -Force $env:LOCALAPPDATA | Out-Null
        $result = Invoke-BundleProbe $exe @("--native-probe", $part) $outFile $errFile "native-probe $part $name" 120
    } finally {
        $env:APPDATA = $saved.APPDATA; $env:USERPROFILE = $saved.USERPROFILE
        $env:LOCALAPPDATA = $saved.LOCALAPPDATA
    }
    Write-Host ("native-probe {0} {1} ({2:N1} s, exit {3}): {4}" -f $part, $name, $result.Seconds, $result.ExitCode, $result.Json)
    $info = $result.Info
    if (-not $info.ok) { throw "native-probe ${part} ${name} failed (exit $($result.ExitCode)): $($info.note)" }
    if (Test-Path (Join-Path $tmp "appdata\COZONE")) { throw "native-probe ${part} ${name} wrote into %APPDATA%\COZONE" }
    Remove-Item -LiteralPath $resolvedProbe -Recurse -Force -ErrorAction SilentlyContinue
}

function Get-ReviewedFileSha256([string]$path) {
    # The isolated build intentionally has no optional PowerShell module path.
    # Stream raw bytes through the in-box .NET implementation rather than relying on Get-FileHash.
    $algorithm = [System.Security.Cryptography.SHA256]::Create()
    $stream = $null
    try {
        $stream = [System.IO.File]::OpenRead($path)
        return [BitConverter]::ToString($algorithm.ComputeHash($stream)).Replace("-", "").ToLowerInvariant()
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
        $algorithm.Dispose()
    }
}

function Test-NativeFiles([string]$folder, [string]$name) {
    # Native YouTube files and reviewed media assets; v0.44: the built-in BT transport is present in full, absent
    # in lite (files and the embedded Python archive both).
    $int = Join-Path $folder "_internal"
    $need = @("deno\deno.exe", "deno\VERSION", "yt_dlp_ejs\yt\solver\core.min.js", "yt_dlp_ejs\yt\solver\lib.min.js")
    $missing = $need | Where-Object { -not (Test-Path (Join-Path $int $_)) }
    if ($missing) { throw "${name} build is missing: $($missing -join ', ')" }
    if ($name -eq "full") {
        $ltMeta = Join-Path $int "libtorrent-$($native['libtorrent']).dist-info"
        if (-not (Test-Path -LiteralPath $ltMeta -PathType Container)) {
            throw "full build is missing libtorrent-$($native['libtorrent']).dist-info (requirements.native.lock.txt)"
        }
    }
    foreach ($relative in @("cozone\resources\media_observer.js", "cozone\resources\platform-capabilities.json")) {
        $source = Join-Path $root $relative
        $bundled = Join-Path $int $relative
        if (-not (Test-Path -LiteralPath $source -PathType Leaf) -or -not (Test-Path -LiteralPath $bundled -PathType Leaf)) {
            throw "${name} build is missing a reviewed media asset: $relative"
        }
        if ((Get-ReviewedFileSha256 $source) -ne (Get-ReviewedFileSha256 $bundled)) {
            throw "${name} build changed a reviewed media asset: $relative"
        }
    }
    $ver = (Get-Content (Join-Path $int "deno\VERSION") -Raw).Trim()
    if ($ver -ne $native["deno"]) { throw "${name}: deno\VERSION says '$ver', expected $($native['deno'])" }
    $pyBase = ([string](& $py -I -c "import sys; print(sys.base_prefix)")).Trim()
    $gitSsl = @("libssl-3-x64.dll", "libcrypto-3-x64.dll") | Where-Object {
        $bundled = Join-Path $int $_
        if (-not (Test-Path -LiteralPath $bundled -PathType Leaf)) { return $false }
        $pyDll = Join-Path (Join-Path $pyBase "DLLs") $_
        if (-not (Test-Path -LiteralPath $pyDll -PathType Leaf)) { return $true }
        return (Get-ReviewedFileSha256 $bundled) -ne (Get-ReviewedFileSha256 $pyDll)
    }
    if ($gitSsl) { throw "${name} build bundles non-Python OpenSSL from PATH again: $($gitSsl -join ', ')" }
    $btCheck = @'
from pathlib import Path
import sys
from PyInstaller.archive.readers import CArchiveReader
root = Path(sys.argv[1])
lite = sys.argv[2] == "lite"
bt_modules = {"libtorrent", "cozone.engines.bt_engine", "cozone.engines.bt_session"}
files = list(root.rglob("*"))
bt_files = [str(path.relative_to(root)) for path in files if "libtorrent" in str(path.relative_to(root)).lower()
            or path.name.lower().split(".")[0] in ("bt_engine", "bt_session")]
archive = CArchiveReader(str(root / "COZONE.exe"))
pyz_names = [name for name in archive.toc if name.lower().endswith(".pyz")]
if len(pyz_names) != 1:
    raise SystemExit("Exactly one embedded Python archive is required for built-in BT verification")
pyz = archive.open_embedded_archive(pyz_names[0])
names = set(pyz.toc)
def present(old):
    return any(name == old or name.startswith(old + ".") for name in names)
if lite:
    if bt_files:
        raise SystemExit("Retired BT package files in lite bundle: " + repr(bt_files))
    bad_modules = [old for old in sorted(bt_modules) if present(old)]
    if bad_modules:
        raise SystemExit("Retired BT modules in lite bundle: " + repr(bad_modules))
    print("Verified built-in BT transport absent from lite bundle files and embedded Python archive")
else:
    if not bt_files:
        raise SystemExit("Full bundle is missing the libtorrent package files")
    # libtorrent is a compiled .pyd: it travels as a binary file, not in the pure-Python PYZ.
    missing = [old for old in sorted(bt_modules)
               if not present(old) and not (old == "libtorrent" and bt_files)]
    if missing:
        raise SystemExit("Full bundle is missing built-in BT modules: " + repr(missing))
    print("Verified built-in BT transport present in full bundle files and embedded Python archive")
'@
    $btCheck | & $py -I -B -X utf8 - $folder $name
    if ($LASTEXITCODE -ne 0) { throw "${name} bundle built-in BT transport check failed" }
}

function Invoke-PyInstaller([string]$dist, [string]$work) {
    $pythonBase = [string](& $py -I -c "import sys; print(sys.base_prefix)")
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $pythonBase.Trim() -PathType Container)) {
        throw "Cannot locate the build Python's base directory"
    }
    $pythonBase = $pythonBase.Trim()
    $savedPath = $env:PATH
    $savedPyzLevel = $env:PYINSTALLER_ZLIB_COMPRESSION_LEVEL
    try {
        # PyInstaller searches PATH for DLLs. Editor runtimes, Git and other apps can supply unrelated copies
        # (including api-ms-win-* shims) which must never enter a release. The spec still rejects foreign binaries.
        $env:PATH = @([IO.Path]::GetFullPath((Split-Path -Parent $py)), $pythonBase,
                      (Join-Path $pythonBase "DLLs"), (Join-Path $env:SystemRoot "System32"), $env:SystemRoot) -join ";"
        # Store PYZ entries at zlib level 0 so Inno Setup's LZMA2 Ultra64 64 MB solid dictionary compresses all
        # bytecode jointly (~10+ MB smaller Setup EXE and zero inflate overhead at runtime).
        if ([string]::IsNullOrWhiteSpace($env:PYINSTALLER_ZLIB_COMPRESSION_LEVEL)) {
            $env:PYINSTALLER_ZLIB_COMPRESSION_LEVEL = "0"
        }
        & $py -m PyInstaller COZONE.spec --noconfirm --clean --distpath $dist --workpath $work
        if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed for $dist" }
    } finally {
        $env:PATH = $savedPath
        if ($null -eq $savedPyzLevel) {
            Remove-Item Env:PYINSTALLER_ZLIB_COMPRESSION_LEVEL -ErrorAction SilentlyContinue
        } else {
            $env:PYINSTALLER_ZLIB_COMPRESSION_LEVEL = $savedPyzLevel
        }
    }
}

function Format-InstallerSizeSummary([string]$setupExe, [double]$unpackedMb, [double]$installerMb) {
    $ratioPct = if ($unpackedMb -gt 0) { ($installerMb / $unpackedMb) * 100.0 } else { 0.0 }
    $savedPct = if ($unpackedMb -gt 0) { (1.0 - ($installerMb / $unpackedMb)) * 100.0 } else { 0.0 }
    return ("Setup EXE: {0}  (unpacked dist: {1:N1} MB -> installer: {2:N1} MB, ratio: {3:N1}%, saved: {4:N1}%)" -f `
        $setupExe, $unpackedMb, $installerMb, $ratioPct, $savedPct)
}

function Build-Variant([string]$name, [bool]$lite) {
    $env:OG_LITE = $(if ($lite) { "1" } else { "0" })
    $suffix = $(if ($Tag) { "-$Tag" } else { "" })
    $dist = Join-Path $og "dist-$name$suffix"
    $work = Join-Path $og "build-$name$suffix"
    # PyInstaller empties the target folder before it fails on a locked file: a build over a RUNNING copy
    # (soak test, the user's own instance) would strip its data dirs mid-flight (soak 2 finding N1b).
    $target = (Join-Path $dist "COZONE\COZONE.exe").ToLower()
    $running = Get-CimInstance Win32_Process -Filter "Name='COZONE.exe'" |
        Where-Object { $_.ExecutablePath -and $_.ExecutablePath.ToLower() -eq $target }
    if ($running) { throw "$target is running (pid $($running.ProcessId -join ', ')): quit it first or build with -Tag <x>" }
    Invoke-PyInstaller $dist $work
    $folder = Join-Path $dist "COZONE"
    # Release documentation, Start-COZONE-Test.cmd, exact versioned 外测说明.md, and relative Markdown link
    # hygiene are prepared and verified centrally by tools\release_gate.py before measuring folder size.
    & $py -X utf8 (Join-Path $root "tools\release_gate.py") prepare-docs --repo $root --bundle $folder --version $version
    if ($LASTEXITCODE -ne 0) { throw "release_gate prepare-docs failed for $folder" }
    $files = Get-ChildItem $folder -Recurse -File
    $size = ($files | Measure-Object Length -Sum).Sum / 1MB
    Write-Host ("Built {0}: {1}  (folder {2:N0} MB, {3} files)" -f $name, $folder, $size, $files.Count)
    if (-not $lite) {
        # The full build must be able to load QtWebEngine: Qt6WebEngineCore/Widgets link against Qml, Quick,
        # QuickWidgets, Positioning and PrintSupport DLLs that the spec otherwise drops.  A missing one does
        # not fail the build, it silently turns the full build into the lite one at run time.
        $qt = Join-Path $folder "_internal\PySide6"
        $need = @("Qt6WebEngineCore.dll", "Qt6WebEngineWidgets.dll", "Qt6WebChannel.dll", "Qt6Qml.dll",
                  "Qt6Quick.dll", "Qt6QuickWidgets.dll", "Qt6Positioning.dll", "Qt6PrintSupport.dll",
                  "QtPrintSupport.pyd", "QtWebEngineProcess.exe", "resources\qtwebengine_resources.pak")
        $missing = $need | Where-Object { -not (Test-Path (Join-Path $qt $_)) }
        if ($missing) { throw "full build is missing WebEngine dependencies: $($missing -join ', ')" }
    }
    Test-NativeFiles $folder $name
    Test-SelfCheck $folder $name
    Test-NativeProbe $folder $name "js"
    # Clean GUI launch + --quit exit gate: prevents any missing-module teardown crash from ever shipping!
    $guiExe = Join-Path $folder "COZONE.exe"
    $tp = Start-Process -FilePath $guiExe -ArgumentList "--test-profile" -WorkingDirectory $folder -PassThru
    Start-Sleep -Seconds 2
    $qProc = $null
    for ($attempt = 0; $attempt -lt 15; $attempt++) {
        Start-Sleep -Seconds 1
        if ($tp.HasExited) { break }
        $qProc = Start-Process -FilePath $guiExe -ArgumentList "--test-profile","--quit" -WorkingDirectory $folder -Wait -PassThru
        if ($qProc.ExitCode -eq 0 -or $tp.WaitForExit(1500)) { break }
    }
    $quitCode = if ($qProc) { $qProc.ExitCode } else { -1 }
    $cleanExited = $tp.WaitForExit(15000)
    if ($null -eq $qProc -or -not $cleanExited -or $tp.ExitCode -ne 0) {
        try { $tp.Kill() } catch {}
        throw "gui-exit-gate ${name}: clean exit failed (quit_exit=$quitCode, exited=$cleanExited, gui_exit=$(if ($cleanExited) { $tp.ExitCode } else { 'TIMEOUT' }))"
    }
    Write-Host ("gui-exit-gate {0}: passed (exit 0)" -f $name)
    & $py -B -X utf8 (Join-Path $root "tools\privacy_gate.py") --tree $folder
    if ($LASTEXITCODE -ne 0) { throw "privacy_gate refused built dist tree for ${name} (exit $LASTEXITCODE)" }
    if ($NoZip) { return }
    if ($lite) { throw "Windows Setup installer supports Full variant only (pass -NoZip to build lite dist folder only)" }

    # Permanently retire same-version Windows ZIP artifacts from release\ before compiling the Setup EXE.
    $staleArchivePattern = '^COZONE-win64(?:-[A-Za-z0-9]+)?-v' + [regex]::Escape($version) + '\.zip$'
    Get-ChildItem -LiteralPath $release -File -Filter '*.zip' -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match $staleArchivePattern } |
        ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force }

    $installerArgs = @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass',
        '-File', (Join-Path $root 'tools\build_installer.ps1'),
        '-Version', $version,
        '-DistDir', $folder,
        '-OutDir', $release,
        '-OutRoot', $og,
        '-Python', $py
    )
    $resolvedNativeZip = $NativeSourceCompanion
    if (-not $resolvedNativeZip) {
        $candidateNativeZip = Join-Path $og 'OmniGrab-native-sources-v0.26.0.zip'
        if (Test-Path -LiteralPath $candidateNativeZip -PathType Leaf) {
            $resolvedNativeZip = $candidateNativeZip
        }
    }
    if ($resolvedNativeZip) {
        $installerArgs += @('-NativeSourceZip', $resolvedNativeZip)
    }
    & powershell @installerArgs
    if ($LASTEXITCODE -ne 0) { throw "build_installer.ps1 failed for $folder (exit $LASTEXITCODE)" }

    $setupExe = Join-Path $release "COZONE-Setup-win64-v$version.exe"
    if (-not (Test-Path -LiteralPath $setupExe -PathType Leaf)) {
        throw "Expected Windows Setup EXE was not produced: $setupExe"
    }
    $setupMb = (Get-Item -LiteralPath $setupExe).Length / 1MB
    Write-Host (Format-InstallerSizeSummary -setupExe $setupExe -unpackedMb $size -installerMb $setupMb)
}

if ($Full) { Build-Variant "full" $false }
if ($Lite) { Build-Variant "lite" $true }
Remove-Item Env:OG_LITE -ErrorAction SilentlyContinue
if (-not $NoZip) {
    $manifestArgs = @((Join-Path $root "tools\release_gate.py"), "manifest", "--root", $og, "--version", $version, "--variant", "full")
    if ($Tag) { $manifestArgs += @("--tag", $Tag) }
    & $py -B -X utf8 @manifestArgs
    if ($LASTEXITCODE -ne 0) { throw "release_gate manifest generation/verification failed" }
}
Write-Host "Release folder: $release"
