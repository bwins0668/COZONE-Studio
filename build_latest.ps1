# One command for every build: build the Full Setup EXE installer, verify checksums, and install as latest.
#   powershell -NoProfile -ExecutionPolicy Bypass -File build_latest.ps1 [-OutRoot D:\cozone-build] [-Venv D:\og-venv-test]
# Builds on D:, with an isolated profile; the result always lands behind Desktop\COZONE 最新版.lnk.
# Saved as UTF-8 WITH a BOM (Windows PowerShell 5.1).
param(
    [string]$OutRoot = 'D:\cozone-build',
    [string]$Venv = 'D:\og-venv-test',
    [string]$InstallRoot = '',
    [string]$DesktopDir = '',
    [Alias('NativeSourceZip')]
    [string]$NativeSourceCompanion = '',
    [switch]$Force
)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$text = [IO.File]::ReadAllText((Join-Path $root 'cozone\__init__.py'))
if ($text -notmatch '__version__\s*=\s*"([^"]+)"') { throw 'version not found' }
$version = $matches[1]
$programs = if ($InstallRoot) { [IO.Path]::GetFullPath($InstallRoot) } else { Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Programs' }
$desk = if ($DesktopDir) { [IO.Path]::GetFullPath($DesktopDir) } else { [Environment]::GetFolderPath('Desktop') }
$names = 'APPDATA', 'LOCALAPPDATA', 'USERPROFILE', 'TEMP', 'TMP', 'TMPDIR', 'PYTHONUTF8'
$saved = @{}
foreach ($n in $names) { $saved[$n] = [Environment]::GetEnvironmentVariable($n) }
foreach ($n in 'a', 'l', 'h', 't') { New-Item -ItemType Directory -Force -Path (Join-Path $OutRoot "env\$n") | Out-Null }
try {
    $env:APPDATA = "$OutRoot\env\a"; $env:LOCALAPPDATA = "$OutRoot\env\l"; $env:USERPROFILE = "$OutRoot\env\h"
    $env:TEMP = "$OutRoot\env\t"; $env:TMP = $env:TEMP; $env:TMPDIR = $env:TEMP; $env:PYTHONUTF8 = '1'
    Remove-Item Env:QT_QPA_PLATFORM, Env:OG_SKIP_ONBOARDING -ErrorAction SilentlyContinue
    $buildArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $root 'build.ps1'), '-Full', '-Venv', $Venv, '-OutRoot', $OutRoot)
    if ($NativeSourceCompanion) { $buildArgs += @('-NativeSourceCompanion', $NativeSourceCompanion) }
    if (Test-Path -LiteralPath (Join-Path $Venv 'Scripts\python.exe') -PathType Leaf) {
        $buildArgs += '-SkipDependencies'
    }
    & powershell @buildArgs
    if ($LASTEXITCODE -ne 0) { throw "build.ps1 failed (exit $LASTEXITCODE); the installed version was not changed" }
} finally {
    foreach ($n in $names) { [Environment]::SetEnvironmentVariable($n, $saved[$n]) }
}
$setup = Join-Path $OutRoot "release\COZONE-Setup-win64-v$version.exe"
$sums = Join-Path $OutRoot 'release\SHA256SUMS-win64.txt'
if (-not (Test-Path -LiteralPath $setup -PathType Leaf)) { throw "missing Setup EXE artifact: $setup" }
if (-not (Test-Path -LiteralPath $sums -PathType Leaf)) { throw "missing Windows checksum manifest: $sums" }
$pyExe = Join-Path $Venv 'Scripts\python.exe'
$deliverArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $root 'deliver.ps1'),
                 '-Version', $version, '-SourceRoot', $OutRoot, '-InstallRoot', $programs, '-DesktopDir', $desk,
                 '-Python', $pyExe)
if ($NativeSourceCompanion) { $deliverArgs += @('-NativeSourceCompanion', $NativeSourceCompanion) }
if ($Force) { $deliverArgs += '-Force' }
& powershell @deliverArgs
if ($LASTEXITCODE -ne 0) { throw "deliver.ps1 failed (exit $LASTEXITCODE); delivery/install gate did not pass" }
Get-FileHash -LiteralPath $setup -Algorithm SHA256 | ForEach-Object { Write-Host ("{0}  {1}" -f $_.Hash.ToLowerInvariant(), (Split-Path -Leaf $_.Path)) }
