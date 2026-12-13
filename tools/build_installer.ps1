# Build the user-facing Windows installer from the tested Full application.
# Examples:
#   .\tools\build_installer.ps1 -Version 1.0.9 -DistDir D:\cozone-build\dist-full\COZONE -OutDir D:\cozone-build\release -NativeSourceZip D:\cozone-build\OmniGrab-native-sources-v0.26.0.zip
#   .\tools\build_installer.ps1 -OutRoot D:\cozone-build
# Requires Inno Setup 6.3+, a Simplified Chinese translation (UTF-8 BOM), and (for real
# Full bundles carrying the Mihomo runtime) the unchanged NOTICE source companion.
# Saved as UTF-8 WITH a BOM (Windows PowerShell 5.1).
[CmdletBinding()]
param(
    [string]$Version = '',
    [Alias('DistFolder')]
    [string]$DistDir = '',
    [Alias('OutputDir')]
    [string]$OutDir = '',
    [string]$OutRoot = '',
    [Alias('NativeSourceCompanion')]
    [string]$NativeSourceZip = '',
    [string]$Compiler = $env:COZONE_ISCC,
    [string]$ChineseLanguage = $env:COZONE_INNO_CHINESE,
    [string]$Python = $env:COZONE_PYTHON,
    [switch]$SkipBundleChecks,
    [switch]$CheckOnly
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot

$explicitDist = $PSBoundParameters.ContainsKey('DistDir') -and [bool]$DistDir
$explicitOutDir = $PSBoundParameters.ContainsKey('OutDir') -and [bool]$OutDir
if (-not $OutRoot -and (-not $explicitDist -or -not $explicitOutDir)) {
    $OutRoot = 'D:\cozone-build'
}
$effectiveOutRoot = if ($OutRoot) {
    [IO.Path]::GetFullPath($OutRoot)
} elseif ($OutDir) {
    Split-Path -Parent ([IO.Path]::GetFullPath($OutDir))
} else {
    ''
}
if (-not $DistDir) { $DistDir = Join-Path $effectiveOutRoot 'dist-full\COZONE' }
if (-not $OutDir) { $OutDir = Join-Path $effectiveOutRoot 'release' }
$DistDir = (Resolve-Path -LiteralPath $DistDir).Path
$OutDir = [IO.Path]::GetFullPath($OutDir)

if ($Version) {
    $version = $Version.Trim().TrimStart('v', 'V')
} else {
    $init = [IO.File]::ReadAllText((Join-Path $repo 'cozone\__init__.py'))
    if ($init -notmatch '(?m)^__version__\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"') {
        throw 'Invalid COZONE version in cozone\__init__.py'
    }
    $version = $Matches[1]
}
if ($version -notmatch '^\d+\.\d+\.\d+$') {
    throw "Invalid COZONE version (expected major.minor.patch): $version"
}

$name = "COZONE-Setup-win64-v$version.exe"
$sumsName = 'SHA256SUMS-win64.txt'
$sourceName = 'OmniGrab-native-sources-v0.26.0.zip'
$sourceHash = 'f2a433590bb6581308c137d31cda2cac599bde8dd5c530701da2ff9c07c64f8b'

function Get-FileSha256([string]$path) {
    $algo = [System.Security.Cryptography.SHA256]::Create()
    $stream = $null
    try {
        $stream = [IO.File]::OpenRead($path)
        return [BitConverter]::ToString($algo.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
        $algo.Dispose()
    }
}

function Assert-ValidPeExecutable([string]$path) {
    if (-not [IO.File]::Exists($path)) {
        throw "Compiled installer is missing: $path"
    }
    $fileInfo = New-Object System.IO.FileInfo($path)
    if ($fileInfo.Length -lt 68) {
        throw "Compiled installer is empty or truncated ($($fileInfo.Length) bytes): $path"
    }
    $stream = [IO.File]::OpenRead($path)
    try {
        $dosHeader = New-Object byte[] 64
        if ($stream.Read($dosHeader, 0, 64) -ne 64) {
            throw "Unable to read DOS header: $path"
        }
        if ($dosHeader[0] -ne 0x4D -or $dosHeader[1] -ne 0x5A) {
            throw "Invalid PE executable (missing MZ signature): $path"
        }
        $peOffset = [BitConverter]::ToUInt32($dosHeader, 60)
        if ($peOffset -lt 64 -or ($peOffset + 4) -gt $fileInfo.Length) {
            throw "Invalid PE header offset ($peOffset): $path"
        }
        $null = $stream.Seek([int64]$peOffset, [IO.SeekOrigin]::Begin)
        $peSig = New-Object byte[] 4
        if ($stream.Read($peSig, 0, 4) -ne 4) {
            throw "Unable to read PE signature: $path"
        }
        if ($peSig[0] -ne 0x50 -or $peSig[1] -ne 0x45 -or $peSig[2] -ne 0x00 -or $peSig[3] -ne 0x00) {
            throw "Invalid PE executable (missing PE\0\0 signature): $path"
        }
    } finally {
        $stream.Dispose()
    }
}

function Resolve-InstallerInput([string]$label, [string]$given, [string[]]$locations) {
    if ($given) { $locations = @($given) }
    foreach ($path in $locations) {
        if ($path -and (Test-Path -LiteralPath $path -PathType Leaf)) {
            return (Resolve-Path -LiteralPath $path).Path
        }
    }
    $checked = @($locations | Where-Object { $_ }) -join ', '
    throw "Missing $label. Checked: $checked"
}

$pathCompiler = Get-Command ISCC.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
$realLocalAppData = [Environment]::GetFolderPath('LocalApplicationData')
$compilerCandidates = @(
    $(if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe' }),
    $(if ($realLocalAppData) { Join-Path $realLocalAppData 'Programs\Inno Setup 6\ISCC.exe' }),
    $(if (${env:ProgramFiles(x86)}) { Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe' }),
    $(if ($env:ProgramFiles) { Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe' }),
    $(if ($pathCompiler) { $pathCompiler.Source })
)
$Compiler = Resolve-InstallerInput 'Inno Setup compiler (-Compiler)' $Compiler $compilerCandidates
$compilerFolder = Split-Path -Parent $Compiler

$langCandidates = @(
    (Join-Path $PSScriptRoot 'ChineseSimplified.isl'),
    $(if ($effectiveOutRoot) { Join-Path $effectiveOutRoot 'ChineseSimplified.isl' }),
    (Join-Path $compilerFolder 'Languages\ChineseSimplified.isl'),
    (Join-Path $compilerFolder 'Languages\ChineseSimplifiedOfficial.isl')
)
$ChineseLanguage = Resolve-InstallerInput 'Simplified Chinese .isl (-ChineseLanguage)' $ChineseLanguage $langCandidates

if (-not $NativeSourceZip -and $env:COZONE_NATIVE_SOURCES) {
    $NativeSourceZip = $env:COZONE_NATIVE_SOURCES
}
$hasMihomo = @(Get-ChildItem -LiteralPath $DistDir -Recurse -File -Filter 'mihomo*.exe' -ErrorAction SilentlyContinue).Count -gt 0
$requireNativeSource = [bool]$NativeSourceZip -or $hasMihomo -or (-not $explicitDist)
if ($requireNativeSource) {
    $sourceCandidates = @()
    if ($effectiveOutRoot) { $sourceCandidates += (Join-Path $effectiveOutRoot $sourceName) }
    $sourceCandidates += @(
        (Join-Path $repo "OmniGrab-release-materials\v0.26.0\$sourceName"),
        (Join-Path $repo "..\OmniGrab-release-materials\v0.26.0\$sourceName"),
        (Join-Path $repo "..\..\OmniGrab-release-materials\v0.26.0\$sourceName")
    )
    $realDesktop = [Environment]::GetFolderPath('Desktop')
    if ($realDesktop) {
        $sourceCandidates += (Join-Path $realDesktop "视频全平台\OmniGrab-release-materials\v0.26.0\$sourceName")
    }
    $NativeSourceZip = Resolve-InstallerInput 'Mihomo source companion (-NativeSourceZip)' $NativeSourceZip $sourceCandidates
    if ((Get-FileSha256 $NativeSourceZip) -ne $sourceHash) {
        throw "Source companion SHA-256 does not match NOTICE: $NativeSourceZip"
    }
} else {
    $NativeSourceZip = ''
}

if (-not (Test-Path -LiteralPath (Join-Path $DistDir 'COZONE.exe') -PathType Leaf)) {
    throw "Incomplete bundle (missing COZONE.exe): $DistDir"
}
$isFullBundle = (-not $explicitDist) -or (Test-Path -LiteralPath (Join-Path $DistDir '_internal') -PathType Container)
if (-not $SkipBundleChecks -and $isFullBundle) {
    foreach ($file in @('COZONE.exe', '_internal\PySide6\QtWebEngineProcess.exe', 'LICENSE', 'THIRD_PARTY_NOTICES.md')) {
        if (-not (Test-Path -LiteralPath (Join-Path $DistDir $file) -PathType Leaf)) {
            throw "Incomplete Full bundle: $file"
        }
    }
    $selfcheckPath = if ($effectiveOutRoot) { Join-Path $effectiveOutRoot 'selfcheck-full.json' } else { '' }
    if ($selfcheckPath -and (Test-Path -LiteralPath $selfcheckPath -PathType Leaf)) {
        $info = Get-Content -LiteralPath $selfcheckPath -Encoding UTF8 -Raw | ConvertFrom-Json
        if ($info.version -ne $version -or $info.variant -ne 'full' -or -not $info.webengine) {
            throw "Full self-check must match COZONE $version before compiling the installer"
        }
    } elseif (-not $explicitDist) {
        throw "Missing selfcheck-full.json in $effectiveOutRoot"
    }
}

$pythonExe = $Python
if (-not $pythonExe) {
    $pyCmd = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pyCmd) {
        $pythonExe = $pyCmd.Source
    } elseif (Test-Path -LiteralPath 'D:\og-venv-test\Scripts\python.exe' -PathType Leaf) {
        $pythonExe = 'D:\og-venv-test\Scripts\python.exe'
    }
}
if ($pythonExe) {
    & $pythonExe -B -X utf8 (Join-Path $PSScriptRoot 'privacy_gate.py') --tree $DistDir
    if ($LASTEXITCODE -ne 0) { throw "Privacy gate refused the installer payload ($LASTEXITCODE)" }
} elseif (-not $SkipBundleChecks) {
    throw 'Python executable not found for privacy_gate.py (-Python)'
}

# Work in a new sibling directory. A compiler error must leave any existing EXE intact.
$stage = Join-Path $OutDir ('.inno-' + [Guid]::NewGuid().ToString('N'))
$compilerArgs = @(
    '/Q',
    "/DCozoneVersion=$version",
    "/DCozoneOutput=$stage",
    "/DCozoneBundle=$DistDir",
    "/DCozoneLanguage=$ChineseLanguage"
)
if ($NativeSourceZip) {
    $compilerArgs += "/DNativeSourceZip=$NativeSourceZip"
    $compilerArgs += "/DCozoneSources=$NativeSourceZip"
}
$compilerArgs += (Join-Path $PSScriptRoot 'COZONE.iss')

if ($CheckOnly) {
    & $Compiler /O- @compilerArgs
    if ($LASTEXITCODE -ne 0) { throw "Installer script check failed ($LASTEXITCODE)" }
    Write-Host "Verified installer script for COZONE $version (no output)."
    return
}

New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
New-Item -ItemType Directory -Path $stage -Force | Out-Null
$setup = Join-Path $stage $name
$manifest = Join-Path $stage $sumsName
$dest = Join-Path $OutDir $name
$sums = Join-Path $OutDir $sumsName
$digest = ''
try {
    Write-Host "Compiling $name with $Compiler"
    & $Compiler @compilerArgs
    if ($LASTEXITCODE -ne 0) { throw "ISCC failed ($LASTEXITCODE)" }
    Assert-ValidPeExecutable $setup
    $exeBytes = (Get-Item -LiteralPath $setup).Length
    if ($NativeSourceZip -and $exeBytes -le (Get-Item -LiteralPath $NativeSourceZip).Length) {
        throw 'Incomplete setup executable (smaller than embedded source companion)'
    }
    $digest = Get-FileSha256 $setup
    [IO.File]::WriteAllText($manifest, "$digest  $name`n", [Text.Encoding]::ASCII)
    $backup = Join-Path $stage 'previous.exe'
    $hadPrevious = [IO.File]::Exists($dest)
    if ($hadPrevious) { [IO.File]::Replace($setup, $dest, $backup) } else { [IO.File]::Move($setup, $dest) }
    try {
        if ([IO.File]::Exists($sums)) { [IO.File]::Replace($manifest, $sums, (Join-Path $stage 'previous.txt')) }
        else { [IO.File]::Move($manifest, $sums) }
    } catch {
        if ($hadPrevious) { [IO.File]::Replace($backup, $dest, $setup) } else { [IO.File]::Move($dest, $setup) }
        throw
    }
    Write-Host ("Installer: {0} ({1:N0} bytes, {2:N2} MB)" -f $dest, $exeBytes, ($exeBytes / 1MB))
    Write-Host "$digest  $name"
} finally {
    # Retain an interrupted staging area for diagnosis. Never sweep old releases.
    if ([IO.File]::Exists($dest) -and [IO.File]::Exists($sums) -and $digest -and
        [IO.File]::ReadAllText($sums).Trim() -eq "$digest  $name" -and
        (Get-FileSha256 $dest) -eq $digest) {
        foreach ($old in @('previous.exe', 'previous.txt')) {
            $oldFile = Join-Path $stage $old
            if ([IO.File]::Exists($oldFile)) { [IO.File]::Delete($oldFile) }
        }
        [IO.Directory]::Delete($stage)
    }
}
if (-not [IO.File]::Exists($dest) -or [IO.Directory]::Exists($stage)) {
    throw "Installer verification incomplete: $stage"
}
