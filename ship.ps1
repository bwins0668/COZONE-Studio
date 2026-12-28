# Ship one COZONE version (Full-only Setup EXE): build from a clean git archive of the commit (no network),
# then hand the Full Setup EXE + SHA256SUMS-win64.txt to deliver.ps1, which creates the desktop test package,
# installs COZONE under %LOCALAPPDATA%\Programs\COZONE, and verifies the desktop shortcut.
# Optional -PublishRelease uploads COZONE-Setup-win64-v<ver>.exe + SHA256SUMS-win64.txt to GitHub Release
# and removes any legacy Windows archive asset if present.
# usage: powershell -NoProfile -ExecutionPolicy Bypass -File ship.ps1 -Version 1.0.9 -Commit <sha>
#        [-Venv <python venv>] [-ReuseBuild] [-PublishRelease [-Repo owner/name]] [-Force]
# Saved as UTF-8 WITH a BOM: Windows PowerShell 5.1 otherwise reads the Chinese path/literal bytes in the
# ANSI code page. The build itself never runs from this script's directory: git archive is the source of
# truth, so nothing uncommitted can leak into a shipped artifact.
param(
    [Parameter(Mandatory = $true)][string]$Version,
    [Parameter(Mandatory = $true)][string]$Commit,
    [string]$Venv = "",
    [Alias('NativeSourceZip')]
    [string]$NativeSourceCompanion = "",
    [switch]$ReuseBuild,
    [switch]$PublishRelease,
    [string]$Repo = "bwins0668/COZONE-Studio",
    [switch]$Force
)
$ErrorActionPreference = 'Stop'
if ($Version -notmatch '^\d+\.\d+\.\d+$') { throw "Version must be numeric major.minor.patch" }
if (-not $Venv) { $Venv = Join-Path $env:LOCALAPPDATA 'Temp\og\venv' }
$py = Join-Path $Venv 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $py -PathType Leaf)) { throw "build venv python is missing: $py (run build.ps1 once or pass -Venv)" }
$repoRoot = $PSScriptRoot
$sha = & git -C $repoRoot rev-parse --verify --end-of-options "$Commit^{commit}"
if ($LASTEXITCODE -ne 0 -or $sha -notmatch '^[0-9a-f]{40,64}$') { throw 'Invalid source commit' }
$out = Join-Path (Join-Path $env:LOCALAPPDATA 'Temp\og') ("pack-$Version-" + $sha.Substring(0, 12))
$src = Join-Path $out 'src'
if (-not $ReuseBuild) {
    if (Test-Path -LiteralPath $out) { throw "Build checkpoint already exists; inspect it before using -ReuseBuild: $out" }
    New-Item -ItemType Directory -Path $src | Out-Null
    $extract = @"
import subprocess, sys, tarfile
with subprocess.Popen(["git", "-C", sys.argv[1], "archive", "--format=tar", sys.argv[2]], stdout=subprocess.PIPE) as proc:
    with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
        archive.extractall(sys.argv[3], filter="data")
    proc.stdout.read()
    raise SystemExit(proc.wait())
"@
    $extract | & $py -X utf8 - $repoRoot $sha $src
    if ($LASTEXITCODE -ne 0) { throw "git archive failed for $sha" }
}
$init = Get-Content -LiteralPath (Join-Path $src 'cozone\__init__.py') -Raw -Encoding UTF8
if ($init -notmatch ('__version__ = "' + [regex]::Escape($Version) + '"')) { throw "commit $sha is not version $Version" }
if (-not $ReuseBuild) {
    # Invoke the archived build.ps1 -Full with the pinned virtual environment.
    $argsBuild = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $src 'build.ps1'),
                   '-Full', '-SkipDependencies', '-Venv', $Venv, '-OutRoot', $out)
    if ($NativeSourceCompanion) { $argsBuild += @('-NativeSourceCompanion', $NativeSourceCompanion) }
    Push-Location $src
    try {
        & powershell @argsBuild
        if ($LASTEXITCODE -ne 0) { throw "build.ps1 failed (exit $LASTEXITCODE)" }
    } finally { Pop-Location }
}

$releaseDir = Join-Path $out 'release'
$setupName = "COZONE-Setup-win64-v$Version.exe"
$setupExe = Join-Path $releaseDir $setupName
$sumsPath = Join-Path $releaseDir 'SHA256SUMS-win64.txt'
if (-not (Test-Path -LiteralPath $setupExe -PathType Leaf)) { throw "missing Setup EXE artifact: $setupExe" }
if (-not (Test-Path -LiteralPath $sumsPath -PathType Leaf)) { throw "missing Windows checksum manifest: $sumsPath" }
$expectedDigest = (Get-FileHash -LiteralPath $setupExe -Algorithm SHA256).Hash.ToLowerInvariant()
$sumsText = (Get-Content -LiteralPath $sumsPath -Raw -Encoding UTF8).Trim()
if ($sumsText -ne "$expectedDigest  $setupName") {
    throw "Windows checksum manifest mismatch in ${sumsPath}"
}
$strayArchives = @(Get-ChildItem -LiteralPath $releaseDir -File -Filter '*.zip' -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '^COZONE-win64' })
if ($strayArchives.Count -gt 0) {
    throw "Legacy Windows archive found in release directory: $($strayArchives.Name -join ', ')"
}

$deliverParams = @{
    Version    = $Version
    SourceRoot = $out
    Python     = $py
}
if ($NativeSourceCompanion) { $deliverParams.NativeSourceCompanion = $NativeSourceCompanion }
if ($Force) { $deliverParams.Force = $true }
& (Join-Path $src 'deliver.ps1') @deliverParams
if ($LASTEXITCODE -ne 0) { throw "deliver.ps1 failed (exit $LASTEXITCODE)" }

if ($PublishRelease) {
    $ghCmd = Get-Command gh -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $ghCmd) { throw 'GitHub CLI (gh) is required when -PublishRelease is specified' }
    $tagName = "v$Version"
    $prevEap = $ErrorActionPreference
    $ok = $false
    try {
        $ErrorActionPreference = 'Continue'
        & $ghCmd.Source release view $tagName --repo $Repo *> $null
        $ok = ($LASTEXITCODE -eq 0)
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($ok) {
        & $ghCmd.Source release upload $tagName $setupExe $sumsPath --repo $Repo --clobber
        if ($LASTEXITCODE -ne 0) { throw "gh release upload failed for $tagName" }
    } else {
        & $ghCmd.Source release create $tagName $setupExe $sumsPath --repo $Repo --title $tagName --notes ''
        if ($LASTEXITCODE -ne 0) { throw "gh release create failed for $tagName" }
    }
    $prevEap = $ErrorActionPreference
    $ok = $false
    $assetsJson = $null
    try {
        $ErrorActionPreference = 'Continue'
        $assetsJson = & $ghCmd.Source release view $tagName --repo $Repo --json assets 2>$null
        $ok = ($LASTEXITCODE -eq 0)
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($ok -and $assetsJson) {
        $relObj = $assetsJson | ConvertFrom-Json
        foreach ($asset in @($relObj.assets)) {
            if ($asset.name -match '^COZONE-win64(?:-[A-Za-z0-9]+)?-v[0-9]+\.[0-9]+\.[0-9]+\.zip$') {
                & $ghCmd.Source release delete-asset $tagName $asset.name --repo $Repo --yes
                if ($LASTEXITCODE -ne 0) { throw "Failed to remove legacy release asset: $($asset.name)" }
                Write-Host "Removed legacy release asset: $($asset.name)"
            }
        }
    }
    Write-Host "Published $setupName + SHA256SUMS-win64.txt to $Repo ($tagName)"
}
