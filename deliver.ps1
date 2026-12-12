# Delivers one already-built COZONE version on this machine (v0.66+):
#   1. portable external-test package on the Desktop: <ver>\ full ZIP, the GPL source companion
#      (NOTICE requirement), SHA256SUMS.txt, 测试说明.txt and 外测说明.md, all hashes read back;
#   2. optional install as the latest version (tools\install_latest.ps1): the fixed %LOCALAPPDATA%\Programs\COZONE;
#   3. the one fixed desktop shortcut "COZONE 最新版.lnk", read back and asserted;
#   4. a delivery receipt JSON in the package directory.
# The build itself is done by build.ps1 (Full-only). Nothing here starts the GUI.
# usage: powershell -NoProfile -ExecutionPolicy Bypass -File deliver.ps1 -Version 0.66.0
#        [-SourceRoot <dir with release\ and dist-full\>] [-NativeSourceCompanion <source ZIP>]
#        [-InstallRoot <Programs directory>] [-NoInstall]
# Saved as UTF-8 WITH a BOM: Windows PowerShell 5.1 otherwise reads Chinese literals in the ANSI code page.
param(
    [Parameter(Mandatory = $true)][string]$Version,
    [string]$SourceRoot = "",
    [string]$NativeSourceCompanion = "",
    [string]$InstallRoot = "",
    [string]$DesktopDir = "",
    [string]$Python = "",
    [switch]$NoInstall
)
$ErrorActionPreference = 'Stop'
if ($Version -notmatch '^\d+\.\d+\.\d+$') { throw "Version must be numeric major.minor.patch" }
if (-not $SourceRoot) { $SourceRoot = Join-Path $env:LOCALAPPDATA 'Temp\og' }
$SourceRoot = [System.IO.Path]::GetFullPath($SourceRoot)
$repo = $PSScriptRoot
$release = Join-Path $SourceRoot 'release'
$fullZip = Join-Path $release "COZONE-win64-v$Version.zip"
$distFolder = Join-Path $SourceRoot 'dist-full\COZONE'
if (-not (Test-Path -LiteralPath $fullZip -PathType Leaf)) { throw "missing build artifact: $fullZip" }
if (-not $NoInstall -and -not (Test-Path -LiteralPath (Join-Path $distFolder 'COZONE.exe') -PathType Leaf)) {
    throw "missing full build folder: $distFolder"
}
$newline = [Environment]::NewLine

function Get-Sha256([string]$path) {
    $h = Get-FileHash -LiteralPath $path -Algorithm SHA256
    return $h.Hash.ToLowerInvariant()
}

function Assert-Zip([string]$path) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [System.IO.Compression.ZipFile]::OpenRead($path)
    try {
        $count = $zip.Entries.Count
        if ($count -lt 10) { throw "archive has too few members ($count): $path" }
        $hasExe = $false
        foreach ($entry in $zip.Entries) { if ($entry.FullName -like '*COZONE.exe') { $hasExe = $true; break } }
        if (-not $hasExe) { throw "archive has no COZONE.exe member: $path" }
        return $count
    } finally { $zip.Dispose() }
}

# Resolve and verify immutable inputs before creating the desktop or installation directories.
# NOTICE: every portable package that carries the Mihomo runtime must ship the unchanged source companion.
$companionName = 'OmniGrab-native-sources-v0.26.0.zip'
$companion = $NativeSourceCompanion
$realDesktop = [Environment]::GetFolderPath('Desktop')
if (-not $companion) {
    $companion = @(
        (Join-Path $SourceRoot $companionName),
        (Join-Path $repo "OmniGrab-release-materials\v0.26.0\$companionName"),
        (Join-Path $repo "..\OmniGrab-release-materials\v0.26.0\$companionName"),
        (Join-Path $repo "..\..\OmniGrab-release-materials\v0.26.0\$companionName"),
        (Join-Path $realDesktop "视频全平台\OmniGrab-release-materials\v0.26.0\$companionName")
    ) | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
}
if (-not $companion -or -not (Test-Path -LiteralPath $companion -PathType Leaf)) {
    throw "GPL source companion is missing (NOTICE requirement). Pass its path with -NativeSourceCompanion."
}
$companion = (Resolve-Path -LiteralPath $companion).Path
$companionSha = 'f2a433590bb6581308c137d31cda2cac599bde8dd5c530701da2ff9c07c64f8b'
if ((Get-Sha256 $companion) -ne $companionSha) { throw "GPL source companion hash mismatch: $companion" }

$python = if ($Python) {
    $Python
} elseif ($env:COZONE_PYTHON) {
    $env:COZONE_PYTHON
} elseif (Test-Path -LiteralPath 'D:\og-venv-test\Scripts\python.exe' -PathType Leaf) {
    'D:\og-venv-test\Scripts\python.exe'
} else {
    'python'
}
& $python -X utf8 (Join-Path $repo 'tools\privacy_gate.py') --zip $fullZip
if ($LASTEXITCODE -ne 0) { throw "privacy gate refused the archive (exit $LASTEXITCODE)" }

# Shared version manifest preflight: verify release\SHA256SUMS-win64.txt via app_updater before touching Desktop/InstallRoot.
& $python -X utf8 (Join-Path $repo 'tools\release_gate.py') verify-manifest --root $SourceRoot --version $Version --variant full
if ($LASTEXITCODE -ne 0) { throw "release manifest verification failed (exit $LASTEXITCODE)" }

$vParts = $Version.Split('.')
$docCandidates = @(
    ("docs\v{0}.{1}.{2}-external-test.md" -f $vParts[0], $vParts[1], $vParts[2]),
    ("docs\v{0}{1}{2}-external-test.md" -f $vParts[0], ($(if ([int]$vParts[0] -eq 0) { $vParts[1].PadLeft(2, '0') } else { $vParts[1] })), $vParts[2]),
    ("docs\v{0}{1}{2}-external-test.md" -f $vParts[0], $vParts[1].PadLeft(2, '0'), $vParts[2].PadLeft(2, '0'))
)
if ([int]$vParts[2] -eq 0) {
    $docCandidates += ("docs\v{0}{1}-external-test.md" -f $vParts[0], $vParts[1].PadLeft(2, '0'))
}
$testDoc = $docCandidates | ForEach-Object { Join-Path $repo $_ } | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if (-not $testDoc) {
    throw "versioned external test instructions missing for v$Version (checked: $($docCandidates -join ', '))"
}

$desk = if ($DesktopDir) { [System.IO.Path]::GetFullPath($DesktopDir) } else { $realDesktop }
if (-not (Test-Path -LiteralPath $desk -PathType Container)) { New-Item -ItemType Directory -Force -Path $desk | Out-Null }
$packRoot = Join-Path $desk 'COZONE 便携测试包'
$packDir = Join-Path $packRoot "v$Version"
if (Test-Path -LiteralPath $packDir) { throw "Desktop test package directory already exists: $packDir" }
if (-not $NoInstall) {
    if (-not $InstallRoot) { $InstallRoot = Join-Path $env:LOCALAPPDATA 'Programs' }
    $InstallRoot = [System.IO.Path]::GetFullPath($InstallRoot)
    $dest = Join-Path $InstallRoot 'COZONE'
}

# ---- 1. portable test package + 2. hashes + 3. install & release_gate verification ---------------
New-Item -ItemType Directory -Force -Path $packRoot | Out-Null
New-Item -ItemType Directory -Path $packDir | Out-Null
$deliverySucceeded = $false
try {
    Copy-Item -LiteralPath $fullZip -Destination (Join-Path $packDir (Split-Path -Leaf $fullZip))
    Copy-Item -LiteralPath $companion -Destination (Join-Path $packDir $companionName)
    Copy-Item -LiteralPath $testDoc -Destination (Join-Path $packDir '外测说明.md') -Force

    $guideLines = @(
        "COZONE v$Version 便携外测说明（简明版）",
        "=====================================",
        "",
        "1. 把 ZIP 解压到一个可写目录，进入解压出的 COZONE 文件夹。",
        "2. 双击 Start-COZONE-Test.cmd 启动隔离测试实例（不读写你日常使用的设置、下载目录与登录数据）；",
        "   也可以直接运行 COZONE.exe 使用默认配置。",
        "3. 详细测试步骤见同目录的 外测说明.md（与包内 COZONE 文件夹中的外测说明.md 相同，覆盖影院、直播、音乐、采集、电子书五大工作台）。",
        "",
        "校验 ZIP 完整性（PowerShell，把文件名换成实际路径）：",
        "",
        "  Get-FileHash -LiteralPath .\COZONE-win64-v$Version.zip -Algorithm SHA256",
        "",
        "结果应与 SHA256SUMS.txt 中对应行的 SHA-256 完全一致。",
        "OmniGrab-native-sources-v0.26.0.zip 是 Mihomo 运行时的 GPL-3.0 对应源码附件，按 NOTICE 要求随包分发；",
        "运行程序本身不需要它，请一并保留。",
        "",
        "注意：外部来源可用性取决于站点、账号权限与网络；本包不绕过付费墙、DRM、人机验证或站点配额。",
        "反馈时请附版本号（v$Version）、Windows 版本、缩放比例、当前主题、复现步骤与脱敏截图（删去 Cookie、令牌、账号、提取码、",
        "带鉴权参数的链接和私人路径）。"
    )
    $guidePath = Join-Path $packDir '测试说明.txt'
    [System.IO.File]::WriteAllText($guidePath, (($guideLines -join $newline) + $newline), (New-Object System.Text.UTF8Encoding($false)))

    $sums = New-Object System.Collections.Generic.List[string]
    foreach ($file in (Get-ChildItem -LiteralPath $packDir -File -Filter '*.zip' | Sort-Object Name)) {
        $sums.Add(((Get-Sha256 $file.FullName) + '  ' + $file.Name))
    }
    $sumsPath = Join-Path $packDir 'SHA256SUMS.txt'
    [System.IO.File]::WriteAllText($sumsPath, (($sums -join $newline) + $newline), (New-Object System.Text.UTF8Encoding($false)))
    $verification = @()
    foreach ($line in Get-Content -LiteralPath $sumsPath -Encoding UTF8) {
        if (-not $line.Trim()) { continue }
        $parts = $line -split '\s+', 2
        $actual = Get-Sha256 (Join-Path $packDir $parts[1])
        if ($actual -ne $parts[0]) { throw "hash read-back mismatch: $($parts[1])" }
        $entries = $null
        if ($parts[1] -like 'COZONE-win64*.zip') { $entries = Assert-Zip (Join-Path $packDir $parts[1]) }
        $verification += [PSCustomObject]@{ file = $parts[1]; sha256 = $actual; zip_entries = $entries }
    }

    $result = [ordered]@{
        version = $Version
        packaged_at = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss zzz')
        package_dir = $packDir
        files = @(Get-ChildItem -LiteralPath $packDir -File | Select-Object -ExpandProperty Name)
        archives = $verification
        installed = $false
        shortcuts = @()
    }
    if (-not $NoInstall) {
        & (Join-Path $repo 'tools\install_latest.ps1') -Zip $fullZip -Version $Version -InstallRoot $InstallRoot -DesktopDir $desk
        $result.installed = $true
        $result.shortcuts += [PSCustomObject]@{ path = (Join-Path $desk 'COZONE 最新版.lnk'); target = (Join-Path $dest 'COZONE.exe'); working_directory = $dest }
    }

    $gateArgs = @((Join-Path $repo 'tools\release_gate.py'), 'verify-delivery', '--version', $Version, '--source-root', $SourceRoot, '--pack-dir', $packDir)
    if ($NoInstall) {
        $gateArgs += '--no-install'
    } else {
        $gateArgs += @('--install-root', $InstallRoot, '--desktop-dir', $desk)
    }
    & $python -X utf8 @gateArgs
    if ($LASTEXITCODE -ne 0) { throw "release_gate verify-delivery failed (exit $LASTEXITCODE)" }

    $receiptPath = Join-Path $packDir '交付回执.json'
    [System.IO.File]::WriteAllText($receiptPath, ($result | ConvertTo-Json -Depth 6), (New-Object System.Text.UTF8Encoding($false)))
    $deliverySucceeded = $true
} finally {
    if (-not $deliverySucceeded -and (Test-Path -LiteralPath $packDir)) {
        Remove-Item -LiteralPath $packDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
Write-Host "package: $packDir"
foreach ($row in $result.archives) { Write-Host ("  {0}  {1}  entries={2}" -f $row.sha256, $row.file, $row.zip_entries) }
if ($result.installed) { Write-Host "installed: $dest" }
foreach ($row in $result.shortcuts) { Write-Host ("shortcut: {0} -> {1}" -f $row.path, $row.target) }
Write-Host 'delivery verified'
