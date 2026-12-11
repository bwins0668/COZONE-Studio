# Ship one COZONE version (Full-only): build from a clean git archive of the commit (no network), then hand the
# Full build output to deliver.ps1, which creates the desktop portable test package, installs the full
# variant under %LOCALAPPDATA%\Programs\COZONE and refreshes/reads back the desktop shortcut.
# usage: powershell -NoProfile -ExecutionPolicy Bypass -File ship.ps1 -Version 0.66.0 -Commit <sha>
#        [-Venv <python venv>] [-ReuseBuild]      (reuse an existing checkpoint and just re-deliver)
# Saved as UTF-8 WITH a BOM: Windows PowerShell 5.1 otherwise reads the Chinese path/literal bytes in the
# ANSI code page. The build itself never runs from this script's directory: git archive is the source of
# truth, so nothing uncommitted can leak into a shipped artifact.
param(
    [Parameter(Mandatory = $true)][string]$Version,
    [Parameter(Mandatory = $true)][string]$Commit,
    [string]$Venv = "",
    [switch]$ReuseBuild
)
$ErrorActionPreference = 'Stop'
if ($Version -notmatch '^\d+\.\d+\.\d+$') { throw "Version must be numeric major.minor.patch" }
if (-not $Venv) { $Venv = Join-Path $env:LOCALAPPDATA 'Temp\og\venv' }
$py = Join-Path $Venv 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $py -PathType Leaf)) { throw "build venv python is missing: $py (run build.ps1 once or pass -Venv)" }
$repo = $PSScriptRoot
$parts = $Version.Split('.')
$tag = 'pack' + $parts[0] + $parts[1].PadLeft(2, '0')
$out = Join-Path (Join-Path $env:LOCALAPPDATA 'Temp\og') $tag

if (-not $ReuseBuild) {
    if (Test-Path -LiteralPath $out) { throw "build checkpoint already exists (pass -ReuseBuild to re-deliver it): $out" }
    New-Item -ItemType Directory -Path (Join-Path $out 'src') | Out-Null
    # A zip read back with UTF-8 names: Windows' own tar.exe cannot write the Chinese file names.
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $srcZip = Join-Path $out 'src.zip'
    & git -C $repo archive --format=zip -o $srcZip $Commit
    if ($LASTEXITCODE -ne 0) { throw "git archive failed for $Commit" }
    [System.IO.Compression.ZipFile]::ExtractToDirectory($srcZip, (Join-Path $out 'src'), [System.Text.Encoding]::UTF8)
    Remove-Item -LiteralPath $srcZip -Force
    $initPath = Join-Path $out 'src\cozone\__init__.py'
    if (-not (Test-Path -LiteralPath $initPath -PathType Leaf)) {
        # Older commits are built from their own source archive.
        $initPath = Join-Path $out 'src\cozone\__init__.py'
    }
    $init = Get-Content -LiteralPath $initPath -Raw -Encoding UTF8
    if ($init -notmatch ('__version__ = "' + [regex]::Escape($Version) + '"')) { throw "commit $Commit is not version $Version" }
    $env:PIP_NO_INDEX = '1'
    $env:PIP_DISABLE_PIP_VERSION_CHECK = '1'
    $log = Join-Path $out 'build.log'
    Push-Location (Join-Path $out 'src')
    $ErrorActionPreference = 'Continue'
    & cmd /c "powershell -NoProfile -ExecutionPolicy Bypass -File build.ps1 -Full -SkipDependencies -Venv ""$Venv"" -OutRoot ""$out"" > ""$log"" 2>&1"
    $code = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    Pop-Location
    if ($code -ne 0) { throw "build.ps1 failed (exit $code), see $log" }
    Get-Content -LiteralPath $log | Select-String -Pattern '^(selfcheck|native-probe|Zip:|Built )' | ForEach-Object { $_.Line.Substring(0, [Math]::Min(220, $_.Line.Length)) }
}

$zip = Join-Path (Join-Path $out 'release') "COZONE-win64-v$Version.zip"
if (-not (Test-Path -LiteralPath $zip -PathType Leaf)) { throw "release zip missing: $zip" }
& (Join-Path $repo 'deliver.ps1') -Version $Version -SourceRoot $out
if ($LASTEXITCODE -ne 0) { throw "deliver.ps1 failed (exit $LASTEXITCODE)" }
