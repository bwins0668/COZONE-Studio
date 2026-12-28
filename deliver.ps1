# Delivers one already-built COZONE Setup EXE version on this machine (ZIP-free Windows delivery):
#   1. external-test installer package on the Desktop: <ver>\ COZONE-Setup-win64-v<ver>.exe,
#      SHA256SUMS.txt, 测试说明.txt, 外测说明.md, and 交付回执.json (ZERO .zip files);
#   2. optional local install as the latest version (tools\install_latest.ps1) into %LOCALAPPDATA%\Programs\COZONE,
#      preserving user data and custom aggregation_sources.json;
#   3. desktop shortcut "COZONE 最新版.lnk", read back and asserted;
#   4. end-to-end verification via tools\release_gate.py verify-delivery.
# The build itself is done by build.ps1 (Full-only Setup EXE). Nothing here starts the GUI.
# usage: powershell -NoProfile -ExecutionPolicy Bypass -File deliver.ps1 -Version 1.0.9
#        [-SourceRoot <dir with release\ and dist-full\>] [-NativeSourceCompanion <source companion>]
#        [-InstallRoot <Programs directory>] [-DesktopDir <Desktop directory>] [-NoInstall] [-Force]
# Saved as UTF-8 WITH a BOM: Windows PowerShell 5.1 otherwise reads Chinese literals in the ANSI code page.
param(
    [Parameter(Mandatory = $true)][string]$Version,
    [string]$SourceRoot = "",
    [Alias('NativeSourceZip')]
    [string]$NativeSourceCompanion = "",
    [string]$InstallRoot = "",
    [string]$DesktopDir = "",
    [string]$Python = "",
    [switch]$NoInstall,
    [switch]$IsolatedCopy,
    [switch]$Force
)
$ErrorActionPreference = 'Stop'
if ($Version -notmatch '^\d+\.\d+\.\d+$') { throw "Version must be numeric major.minor.patch" }
if (-not $SourceRoot) { $SourceRoot = Join-Path $env:LOCALAPPDATA 'Temp\og' }
$SourceRoot = [System.IO.Path]::GetFullPath($SourceRoot)
$repo = $PSScriptRoot
$release = Join-Path $SourceRoot 'release'
$setupName = "COZONE-Setup-win64-v$Version.exe"
$setupExe = Join-Path $release $setupName
$winManifest = Join-Path $release 'SHA256SUMS-win64.txt'
$distFolder = Join-Path $SourceRoot 'dist-full\COZONE'

if (-not (Test-Path -LiteralPath $setupExe -PathType Leaf)) { throw "missing build artifact: $setupExe" }
if (-not (Test-Path -LiteralPath $winManifest -PathType Leaf)) { throw "missing Windows checksum manifest: $winManifest" }
if (-not $NoInstall -and -not (Test-Path -LiteralPath (Join-Path $distFolder 'COZONE.exe') -PathType Leaf)) {
    throw "missing full build folder: $distFolder"
}
$newline = [Environment]::NewLine

function Get-Sha256([string]$path) {
    $algo = [System.Security.Cryptography.SHA256]::Create()
    $stream = $null
    try {
        $stream = [System.IO.File]::OpenRead($path)
        return [BitConverter]::ToString($algo.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
        $algo.Dispose()
    }
}

function Assert-ValidPe([string]$path) {
    if (-not [IO.File]::Exists($path)) { throw "missing installer executable: $path" }
    $fi = New-Object System.IO.FileInfo($path)
    if ($fi.Length -lt 68) { throw "installer executable is truncated ($($fi.Length) bytes): $path" }
    $stream = [IO.File]::OpenRead($path)
    try {
        $hdr = New-Object byte[] 64
        if ($stream.Read($hdr, 0, 64) -ne 64) { throw "cannot read DOS header: $path" }
        if ($hdr[0] -ne 0x4D -or $hdr[1] -ne 0x5A) { throw "invalid Windows PE header (missing MZ): $path" }
        $peOffset = [BitConverter]::ToUInt32($hdr, 60)
        if ($peOffset -lt 64 -or ($peOffset + 4) -gt $fi.Length) {
            throw "invalid Windows PE header offset ($peOffset): $path"
        }
        $null = $stream.Seek([int64]$peOffset, [IO.SeekOrigin]::Begin)
        $sig = New-Object byte[] 4
        if ($stream.Read($sig, 0, 4) -ne 4) { throw "cannot read PE signature: $path" }
        if ($sig[0] -ne 0x50 -or $sig[1] -ne 0x45 -or $sig[2] -ne 0x00 -or $sig[3] -ne 0x00) {
            throw "invalid Windows PE header (missing PE signature): $path"
        }
    } finally {
        $stream.Dispose()
    }
}

Assert-ValidPe $setupExe
$setupSha = Get-Sha256 $setupExe

$realDesktop = ([Environment]::GetFolderPath('Desktop')).TrimEnd('\')
$realPrograms = (Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Programs').TrimEnd('\')
$desk = if ($DesktopDir) { [System.IO.Path]::GetFullPath($DesktopDir).TrimEnd('\') } else { $realDesktop }
$dest = ''
if (-not $NoInstall) {
    if (-not $InstallRoot) { $InstallRoot = $realPrograms }
    $InstallRoot = [System.IO.Path]::GetFullPath($InstallRoot).TrimEnd('\')
    $dest = Join-Path $InstallRoot 'COZONE'
}
$useIsolatedCopy = [bool]$IsolatedCopy -or ((-not $NoInstall) -and ($desk -ne $realDesktop) -and ($InstallRoot -ne $realPrograms))

# Resolve and verify NOTICE GPL source companion when explicitly passed or needed for isolated test copy.
# (In production Setup EXE installs, the companion is already embedded inside COZONE-Setup-win64-v<ver>.exe.)
$companionName = 'OmniGrab-native-sources-v0.26.0.zip'
$companionSha = 'f2a433590bb6581308c137d31cda2cac599bde8dd5c530701da2ff9c07c64f8b'
$companion = $NativeSourceCompanion
$explicitCompanion = [bool]$NativeSourceCompanion
if (-not $companion) {
    $companion = @(
        (Join-Path $SourceRoot $companionName),
        (Join-Path $repo "OmniGrab-release-materials\v0.26.0\$companionName"),
        (Join-Path $repo "..\OmniGrab-release-materials\v0.26.0\$companionName"),
        (Join-Path $repo "..\..\OmniGrab-release-materials\v0.26.0\$companionName"),
        (Join-Path $realDesktop "视频全平台\OmniGrab-release-materials\v0.26.0\$companionName")
    ) | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
}
if ($explicitCompanion -or $useIsolatedCopy) {
    if (-not $companion -or -not (Test-Path -LiteralPath $companion -PathType Leaf)) {
        throw "GPL source companion is missing (NOTICE requirement). Pass its path with -NativeSourceCompanion."
    }
    $companion = (Resolve-Path -LiteralPath $companion).Path
    if ((Get-Sha256 $companion) -ne $companionSha) { throw "GPL source companion hash mismatch: $companion" }
} elseif ($companion -and (Test-Path -LiteralPath $companion -PathType Leaf)) {
    $companion = (Resolve-Path -LiteralPath $companion).Path
    if ((Get-Sha256 $companion) -ne $companionSha) { throw "GPL source companion hash mismatch: $companion" }
}

$python = if ($Python) {
    $Python
} elseif ($env:COZONE_PYTHON) {
    $env:COZONE_PYTHON
} elseif (Test-Path -LiteralPath 'D:\og-venv-test\Scripts\python.exe' -PathType Leaf) {
    'D:\og-venv-test\Scripts\python.exe'
} else {
    'python'
}

if (Test-Path -LiteralPath $distFolder -PathType Container) {
    & $python -B -X utf8 (Join-Path $repo 'tools\privacy_gate.py') --tree $distFolder
    if ($LASTEXITCODE -ne 0) { throw "privacy gate refused the build tree (exit $LASTEXITCODE)" }
}

# Shared version manifest preflight: verify release\SHA256SUMS-win64.txt via app_updater before touching Desktop/InstallRoot.
& $python -B -X utf8 (Join-Path $repo 'tools\release_gate.py') verify-manifest --root $SourceRoot --version $Version --variant full
if ($LASTEXITCODE -ne 0) { throw "release manifest verification failed (exit $LASTEXITCODE)" }

$manifestLines = @(Get-Content -LiteralPath $winManifest -Encoding UTF8 | Where-Object { $_.Trim() })
$manifestMatch = $false
foreach ($line in $manifestLines) {
    if ($line -match '^\s*([a-fA-F0-9]{64})\s+\*?(.+?)\s*$') {
        if ((Split-Path -Leaf $Matches[2]) -eq $setupName) {
            if ($Matches[1].ToLowerInvariant() -ne $setupSha) {
                throw "SHA-256 mismatch between $setupName and SHA256SUMS-win64.txt"
            }
            $manifestMatch = $true
        }
    }
}
if (-not $manifestMatch) {
    throw "SHA256SUMS-win64.txt does not contain an entry for $setupName"
}

$vParts = $Version.Split('.')
if ([int]$vParts[0] -ge 1) {
    $docCandidates = @(
        ("docs\v{0}{1}{2}-external-test.md" -f $vParts[0], $vParts[1], $vParts[2]),
        ("docs\v{0}.{1}.{2}-external-test.md" -f $vParts[0], $vParts[1], $vParts[2]),
        ("docs\v{0}{1}{2}-external-test.md" -f $vParts[0], $vParts[1].PadLeft(2, '0'), $vParts[2].PadLeft(2, '0'))
    )
} else {
    $docCandidates = @(
        ("docs\v{0}.{1}.{2}-external-test.md" -f $vParts[0], $vParts[1], $vParts[2]),
        ("docs\v{0}{1}{2}-external-test.md" -f $vParts[0], $vParts[1].PadLeft(2, '0'), $vParts[2]),
        ("docs\v{0}{1}{2}-external-test.md" -f $vParts[0], $vParts[1].PadLeft(2, '0'), $vParts[2].PadLeft(2, '0'))
    )
}
if ([int]$vParts[0] -eq 0 -and [int]$vParts[2] -eq 0) {
    $docCandidates += ("docs\v{0}{1}-external-test.md" -f $vParts[0], $vParts[1].PadLeft(2, '0'))
}
$testDoc = $docCandidates | ForEach-Object { Join-Path $repo $_ } | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if (-not $testDoc) {
    $distExtDoc = Join-Path $distFolder '外测说明.md'
    if (Test-Path -LiteralPath $distExtDoc -PathType Leaf) { $testDoc = $distExtDoc }
}
if (-not $testDoc) {
    throw "versioned external test instructions missing for v$Version (checked: $($docCandidates -join ', '))"
}
$testDocContent = [System.IO.File]::ReadAllText($testDoc, [System.Text.Encoding]::UTF8)
$exactVerPattern = '(?<!\d)(?<!\d\.)v' + [regex]::Escape($Version) + '(?!(?:\.\d|\d))'
if ($testDocContent -notmatch $exactVerPattern) {
    throw "external test instructions version mismatch in ${testDoc}: expected v$Version"
}

if (-not (Test-Path -LiteralPath $desk -PathType Container)) { New-Item -ItemType Directory -Force -Path $desk | Out-Null }
$packRoot = Join-Path $desk 'COZONE 便携测试包'
$packDir = Join-Path $packRoot "v$Version"
$packDirExisted = Test-Path -LiteralPath $packDir
if ($packDirExisted -and -not $Force) {
    throw "Desktop test package directory already exists: $packDir"
}

# ---- 1. ZIP-free Setup EXE test package + 2. hashes + 3. install & release_gate verification ----
New-Item -ItemType Directory -Force -Path $packRoot | Out-Null
if (-not $packDirExisted) {
    New-Item -ItemType Directory -Path $packDir | Out-Null
}
$deliverySucceeded = $false
try {
    # Clear any stale .zip files inside v<Version> so the delivered desktop pack is 100% ZIP-free.
    Get-ChildItem -LiteralPath $packDir -Recurse -File -Filter '*.zip' -ErrorAction SilentlyContinue |
        ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force }

    $packSetupExe = Join-Path $packDir $setupName
    Copy-Item -LiteralPath $setupExe -Destination $packSetupExe -Force
    Copy-Item -LiteralPath $testDoc -Destination (Join-Path $packDir '外测说明.md') -Force

    $guideLines = @(
        "COZONE v$Version 安装与外测说明（简明版）",
        "=========================================",
        "",
        "1. 双击 $setupName 启动官方图形化安装向导，按提示安装到当前用户目录（默认 %LOCALAPPDATA%\Programs\COZONE）。",
        "   - 覆盖升级会自动保留你的个人设置、书架、下载记录与自定义聚合源，不会清除 %APPDATA%\COZONE 中的用户数据。",
        "   - 默认勾选创建桌面快捷方式「COZONE 最新版」，安装后可直接双击打开。",
        "2. 如需隔离测试（不读写日常个人配置、登录数据与下载列表），请在安装目录中双击 Start-COZONE-Test.cmd",
        "   或运行 COZONE.exe --test-profile。",
        "3. 详细测试步骤见同目录的 外测说明.md（覆盖影院、直播、音乐、采集、电子书五大工作台与在线一键更新）。",
        "",
        "校验安装程序完整性（PowerShell，在当前目录执行）：",
        "",
        "  Get-FileHash -LiteralPath .\$setupName -Algorithm SHA256",
        "",
        "结果应与 SHA256SUMS.txt 中对应行的 SHA-256 完全一致。",
        "所需的开源许可与对应源码附件已内置于安装程序，安装后位于安装目录的 licenses 子目录内，无需额外压缩包。",
        "",
        "注意：外部来源可用性取决于站点、账号权限与网络；本程序不绕过付费墙、DRM、人机验证或站点配额。",
        "反馈时请附版本号（v$Version）、安装包文件名（$setupName）、Windows 版本、缩放比例、当前主题、复现步骤与脱敏截图",
        "（删去 Cookie、令牌、账号、提取码、带鉴权参数的链接和私人路径）。"
    )
    $guidePath = Join-Path $packDir '测试说明.txt'
    [System.IO.File]::WriteAllText($guidePath, (($guideLines -join $newline) + $newline), (New-Object System.Text.UTF8Encoding($false)))

    Assert-ValidPe $packSetupExe
    $packSetupSha = Get-Sha256 $packSetupExe
    if ($packSetupSha -ne $setupSha) { throw "copied Setup EXE hash mismatch: $packSetupExe" }
    $packSetupSize = (Get-Item -LiteralPath $packSetupExe).Length

    $sumsPath = Join-Path $packDir 'SHA256SUMS.txt'
    [System.IO.File]::WriteAllText($sumsPath, ("$packSetupSha  $setupName" + $newline), (New-Object System.Text.UTF8Encoding($false)))

    $verification = @()
    foreach ($line in Get-Content -LiteralPath $sumsPath -Encoding UTF8) {
        if (-not $line.Trim()) { continue }
        $parts = $line -split '\s+', 2
        $targetPath = Join-Path $packDir $parts[1]
        Assert-ValidPe $targetPath
        $actual = Get-Sha256 $targetPath
        if ($actual -ne $parts[0]) { throw "hash read-back mismatch: $($parts[1])" }
        $verification += [PSCustomObject]@{
            file = $parts[1]
            size = (Get-Item -LiteralPath $targetPath).Length
            sha256 = $actual
            type = 'setup_exe'
        }
    }

    $remainingZips = @(Get-ChildItem -LiteralPath $packDir -Recurse -File -Filter '*.zip' -ErrorAction SilentlyContinue)
    if ($remainingZips.Count -gt 0) {
        throw "Delivery package must contain zero .zip files; found: $($remainingZips.Name -join ', ')"
    }

    $installedExePath = ''
    $shortcutTarget = ''
    $shortcuts = @()
    if (-not $NoInstall) {
        $installParams = @{
            Installer    = $setupExe
            Version      = $Version
            SourceFolder = $distFolder
            ExpectedHash = $setupSha
            InstallRoot  = $InstallRoot
            DesktopDir   = $desk
        }
        if ($companion) { $installParams.NativeSourceCompanion = $companion }
        if ($useIsolatedCopy) { $installParams.IsolatedCopy = $true }
        & (Join-Path $repo 'tools\install_latest.ps1') @installParams
        $installedExePath = Join-Path $dest 'COZONE.exe'
        $shortcutTarget = $installedExePath
        $shortcuts += [PSCustomObject]@{
            path = (Join-Path $desk 'COZONE 最新版.lnk')
            target = $installedExePath
            working_directory = $dest
        }
    }

    $receiptPath = Join-Path $packDir '交付回执.json'
    $packFiles = @(Get-ChildItem -LiteralPath $packDir -File | Sort-Object Name | Select-Object -ExpandProperty Name)
    if ($packFiles -notcontains '交付回执.json') { $packFiles += '交付回执.json' }
    $result = [ordered]@{
        version = $Version
        packaged_at = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss zzz')
        package_dir = $packDir
        exe = $setupName
        installer_file = $setupName
        size = $packSetupSize
        installer_size = $packSetupSize
        sha256 = $packSetupSha
        installer_sha256 = $packSetupSha
        zip_files = @()
        zero_zip_files = $true
        files = @($packFiles | Sort-Object -Unique)
        archives = $verification
        installed = (-not $NoInstall)
        installed_exe = $installedExePath
        shortcut_target = $shortcutTarget
        shortcuts = $shortcuts
    }
    [System.IO.File]::WriteAllText($receiptPath, (($result | ConvertTo-Json -Depth 6) + $newline), (New-Object System.Text.UTF8Encoding($false)))

    $gateArgs = @((Join-Path $repo 'tools\release_gate.py'), 'verify-delivery', '--version', $Version, '--source-root', $SourceRoot, '--pack-dir', $packDir)
    if ($NoInstall) {
        $gateArgs += '--no-install'
    } else {
        $gateArgs += @('--install-root', $InstallRoot, '--desktop-dir', $desk)
    }
    & $python -B -X utf8 @gateArgs
    if ($LASTEXITCODE -ne 0) { throw "release_gate verify-delivery failed (exit $LASTEXITCODE)" }

    $deliverySucceeded = $true
} finally {
    if (-not $deliverySucceeded -and -not $packDirExisted -and (Test-Path -LiteralPath $packDir)) {
        Remove-Item -LiteralPath $packDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
Write-Host "package: $packDir"
foreach ($row in $result.archives) { Write-Host ("  {0}  {1}  size={2}" -f $row.sha256, $row.file, $row.size) }
if ($result.installed) { Write-Host "installed: $dest" }
foreach ($row in $result.shortcuts) { Write-Host ("shortcut: {0} -> {1}" -f $row.path, $row.target) }
Write-Host 'delivery verified'
