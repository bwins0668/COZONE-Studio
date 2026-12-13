# Installs the exact locally built COZONE Setup EXE and verifies its executable & desktop shortcut.
# Supports silent Inno Setup install into %LOCALAPPDATA%\Programs\COZONE (or custom -InstallDir/-InstallRoot),
# preserves user custom aggregation_sources.json, and never touches %APPDATA%\COZONE.
# -IsolatedCopy is strictly for offline delivery tests with both DesktopDir and InstallRoot/InstallDir redirected.
# Saved as UTF-8 WITH a BOM (Windows PowerShell 5.1).
param(
    [Parameter(Mandatory = $true)][string]$Installer,
    [Parameter(Mandatory = $true)][string]$Version,
    [string]$SourceFolder = '',
    [string]$ExpectedHash = '',
    [string]$InstallRoot = '',
    [string]$InstallDir = '',
    [string]$DesktopDir = '',
    [Alias('NativeSourceZip')]
    [string]$NativeSourceCompanion = '',
    [switch]$IsolatedCopy
)
$ErrorActionPreference = 'Stop'

function Get-LocalFileSha256([string]$path) {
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

function Assert-ValidPeInstaller([string]$path) {
    if (-not [IO.File]::Exists($path)) {
        throw "Installer executable is missing: $path"
    }
    $fi = New-Object System.IO.FileInfo($path)
    if ($fi.Length -lt 68) {
        throw "Installer executable is truncated ($($fi.Length) bytes): $path"
    }
    $stream = [IO.File]::OpenRead($path)
    try {
        $hdr = New-Object byte[] 64
        if ($stream.Read($hdr, 0, 64) -ne 64) { throw "Cannot read DOS header: $path" }
        if ($hdr[0] -ne 0x4D -or $hdr[1] -ne 0x5A) { throw "Invalid PE executable (missing MZ): $path" }
        $peOffset = [BitConverter]::ToUInt32($hdr, 60)
        if ($peOffset -lt 64 -or ($peOffset + 4) -gt $fi.Length) {
            throw "Invalid PE header offset ($peOffset): $path"
        }
        $null = $stream.Seek([int64]$peOffset, [IO.SeekOrigin]::Begin)
        $sig = New-Object byte[] 4
        if ($stream.Read($sig, 0, 4) -ne 4) { throw "Cannot read PE signature: $path" }
        if ($sig[0] -ne 0x50 -or $sig[1] -ne 0x45 -or $sig[2] -ne 0x00 -or $sig[3] -ne 0x00) {
            throw "Invalid PE executable (missing PE signature): $path"
        }
    } finally {
        $stream.Dispose()
    }
}

$programs = (Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Programs').TrimEnd('\')
$realDesktop = ([Environment]::GetFolderPath('Desktop')).TrimEnd('\')
$defaultDest = Join-Path $programs 'COZONE'

if ($InstallDir) {
    $dest = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\')
    $InstallRoot = (Split-Path -Parent $dest).TrimEnd('\')
} else {
    if (-not $InstallRoot) { $InstallRoot = $programs }
    $InstallRoot = [IO.Path]::GetFullPath($InstallRoot).TrimEnd('\')
    $dest = Join-Path $InstallRoot 'COZONE'
}
if (-not $DesktopDir) { $DesktopDir = $realDesktop }
$DesktopDir = [IO.Path]::GetFullPath($DesktopDir).TrimEnd('\')

$exe = Join-Path $dest 'COZONE.exe'
$link = Join-Path $DesktopDir 'COZONE 最新版.lnk'
$Installer = (Resolve-Path -LiteralPath $Installer).Path
$expectedName = "COZONE-Setup-win64-v$Version.exe"

if ($Version -notmatch '^\d+\.\d+\.\d+$' -or (Split-Path -Leaf $Installer) -ne $expectedName) {
    throw 'Installer name or version mismatch'
}
Assert-ValidPeInstaller $Installer

$actualInstallerHash = Get-LocalFileSha256 $Installer
if ($ExpectedHash) {
    if ($ExpectedHash -notmatch '^[a-fA-F0-9]{64}$' -or $actualInstallerHash -ne $ExpectedHash.ToLowerInvariant()) {
        throw 'Installer name or hash mismatch'
    }
} else {
    $instDir = Split-Path -Parent $Installer
    foreach ($sumName in @('SHA256SUMS-win64.txt', 'SHA256SUMS.txt')) {
        $sumFile = Join-Path $instDir $sumName
        if (-not (Test-Path -LiteralPath $sumFile -PathType Leaf)) { continue }
        foreach ($line in Get-Content -LiteralPath $sumFile -Encoding UTF8) {
            if ($line -match '^\s*([a-fA-F0-9]{64})\s+\*?(.+?)\s*$') {
                $entryName = Split-Path -Leaf $Matches[2]
                if ($entryName -eq $expectedName) {
                    if ($actualInstallerHash -ne $Matches[1].ToLowerInvariant()) {
                        throw "Installer SHA-256 mismatch against ${sumName}: $Installer"
                    }
                    break
                }
            }
        }
        break
    }
}

$sourceExe = ''
if ($SourceFolder) {
    $SourceFolder = (Resolve-Path -LiteralPath $SourceFolder).Path
    $sourceExe = Join-Path $SourceFolder 'COZONE.exe'
    if (-not (Test-Path -LiteralPath $sourceExe -PathType Leaf)) {
        throw "Source folder is missing COZONE.exe: $SourceFolder"
    }
}

if ($IsolatedCopy) {
    if ($DesktopDir -eq $realDesktop -or $dest -eq $defaultDest) {
        throw 'Specify isolated DesktopDir and InstallRoot/InstallDir for tests.'
    }
    if (-not $SourceFolder) {
        throw 'Specify -SourceFolder for isolated copy tests.'
    }
    if (-not $NativeSourceCompanion -or -not (Test-Path -LiteralPath $NativeSourceCompanion -PathType Leaf)) {
        throw 'Specify a verified local companion for isolated tests.'
    }
} elseif ($DesktopDir -ne $realDesktop) {
    throw 'The system installer cannot redirect the desktop. Use -IsolatedCopy with test folders.'
}

foreach ($proc in Get-Process -Name COZONE -ErrorAction SilentlyContinue) {
    if ($proc.Path -and $proc.Path.StartsWith($dest + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw "COZONE is still running (PID $($proc.Id)). Close it before installing."
    }
}

function Invoke-IsolatedCozoneProbe([string]$folder, [string[]]$probeArgs, [string]$label, [int]$timeoutMs) {
    $tmp = Join-Path ([IO.Path]::GetTempPath()) ('cozone-check-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    $saved = @{}
    $envKeys = @('APPDATA', 'LOCALAPPDATA', 'USERPROFILE', 'HOME', 'COZONE_NO_DESKTOP_SHORTCUT')
    try {
        foreach ($key in $envKeys) {
            $saved[$key] = [Environment]::GetEnvironmentVariable($key)
        }
        foreach ($key in @('APPDATA', 'LOCALAPPDATA', 'USERPROFILE', 'HOME')) {
            [Environment]::SetEnvironmentVariable($key, $tmp)
        }
        [Environment]::SetEnvironmentVariable('COZONE_NO_DESKTOP_SHORTCUT', '1')
        $outPath = Join-Path $tmp 'out.txt'
        $errPath = Join-Path $tmp 'err.txt'
        $proc = Start-Process -FilePath (Join-Path $folder 'COZONE.exe') -ArgumentList $probeArgs `
            -WorkingDirectory $folder -PassThru -WindowStyle Hidden `
            -RedirectStandardOutput $outPath -RedirectStandardError $errPath
        $null = $proc.Handle
        if (-not $proc.WaitForExit($timeoutMs)) {
            try { $proc.Kill() } catch {}
            throw "${label} timed out: $folder"
        }
        $proc.Refresh()
        [string]$stdout = Get-Content -LiteralPath $outPath -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
        [string]$stderr = Get-Content -LiteralPath $errPath -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
        if ($stdout) { $stdout = $stdout.Trim() } else { $stdout = '' }
        if ($stderr) { $stderr = $stderr.Trim() } else { $stderr = '' }
        if ($proc.ExitCode -ne 0) {
            throw "${label} failed (exit $($proc.ExitCode)): $folder (stderr: $stderr)"
        }
        if (Test-Path -LiteralPath (Join-Path $tmp 'COZONE')) {
            throw "${label} unexpectedly wrote into %APPDATA%\COZONE: $folder"
        }
        return [PSCustomObject]@{ Stdout = $stdout; Stderr = $stderr; ExitCode = $proc.ExitCode }
    } finally {
        foreach ($key in $saved.Keys) { [Environment]::SetEnvironmentVariable($key, $saved[$key]) }
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Assert-CozoneSelfCheck([string]$folder) {
    $res = Invoke-IsolatedCozoneProbe $folder @('--selfcheck') 'Selfcheck' 90000
    if (-not $res.Stdout) { throw "Selfcheck printed nothing: $folder" }
    $info = $res.Stdout | ConvertFrom-Json
    if ($info.variant -ne 'full' -or -not [bool]$info.webengine -or $info.version -ne $Version) {
        throw "Unusable full build or wrong version: $folder"
    }
}

function Assert-CozoneVersion([string]$folder, [bool]$requireOutput) {
    $res = Invoke-IsolatedCozoneProbe $folder @('--version') 'Version check' 30000
    if ($requireOutput -and -not $res.Stdout) {
        throw "COZONE.exe --version printed nothing: $folder"
    }
    if ($res.Stdout -and $res.Stdout -notmatch [regex]::Escape($Version)) {
        throw "COZONE.exe --version mismatch ('$($res.Stdout)', expected $Version): $folder"
    }
}

# Fail before invoking the installer if the candidate build cannot pass --selfcheck in an empty profile.
if ($SourceFolder) {
    Assert-CozoneSelfCheck $SourceFolder
}

# Preserve user custom sources (aggregation_sources.json) across upgrades; never touch %APPDATA%\COZONE.
$customSourcesFile = Join-Path $dest 'aggregation_sources.json'
$customSourcesBackup = ''
if (Test-Path -LiteralPath $customSourcesFile -PathType Leaf) {
    $customSourcesBackup = Join-Path ([IO.Path]::GetTempPath()) ('cozone-sources-' + [Guid]::NewGuid().ToString('N') + '.json')
    Copy-Item -LiteralPath $customSourcesFile -Destination $customSourcesBackup -Force
}

$linkBak = "$link.bak"
$hadLink = Test-Path -LiteralPath $link -PathType Leaf
if ($hadLink) {
    Copy-Item -LiteralPath $link -Destination $linkBak -Force
}

$stage = ''
$old = ''
$swapped = $false
try {
    if ($IsolatedCopy) {
        # Exercise delivery validation without registering an uninstaller or touching the real shell.
        New-Item -ItemType Directory -Force -Path $InstallRoot, $DesktopDir | Out-Null
        $stage = Join-Path $InstallRoot ("COZONE.new-" + [Guid]::NewGuid().ToString('N'))
        Copy-Item -LiteralPath $SourceFolder -Destination $stage -Recurse
        $licenses = Join-Path $stage 'licenses'
        New-Item -ItemType Directory -Force -Path $licenses | Out-Null
        Copy-Item -LiteralPath $NativeSourceCompanion -Destination (Join-Path $licenses 'OmniGrab-native-sources-v0.26.0.zip') -Force
        if ($customSourcesBackup -and (Test-Path -LiteralPath $customSourcesBackup -PathType Leaf)) {
            Copy-Item -LiteralPath $customSourcesBackup -Destination (Join-Path $stage 'aggregation_sources.json') -Force
        }
        Assert-CozoneSelfCheck $stage
        if (Test-Path -LiteralPath $dest) {
            $old = Join-Path $InstallRoot ("COZONE.prev-" + [Guid]::NewGuid().ToString('N'))
            [IO.Directory]::Move($dest, $old)
        }
        [IO.Directory]::Move($stage, $dest)
        $swapped = $true
        Assert-CozoneSelfCheck $dest
        Assert-CozoneVersion $dest $false
    } else {
        New-Item -ItemType Directory -Force -Path $InstallRoot, $DesktopDir | Out-Null
        $options = @(
            '/CURRENTUSER',
            '/SILENT',
            '/SP-',
            '/NOCANCEL',
            '/CLOSEAPPLICATIONS',
            '/NORESTART',
            '/SUPPRESSMSGBOXES',
            '/NOAUTOSTART',
            '/TASKS=desktopicon',
            ('/DIR="{0}"' -f $dest)
        )
        $setup = Start-Process -FilePath $Installer -ArgumentList $options `
            -WorkingDirectory (Split-Path -Parent $Installer) -WindowStyle Hidden -PassThru -Wait
        if ($setup.ExitCode -ne 0) {
            throw "Inno Setup failed (exit $($setup.ExitCode))"
        }
        if ($customSourcesBackup -and (Test-Path -LiteralPath $customSourcesBackup -PathType Leaf) -and
            -not (Test-Path -LiteralPath $customSourcesFile -PathType Leaf)) {
            Copy-Item -LiteralPath $customSourcesBackup -Destination $customSourcesFile -Force
        }
        Assert-CozoneSelfCheck $dest
        Assert-CozoneVersion $dest $true
    }

    if ($sourceExe -and (Get-LocalFileSha256 $exe) -ne (Get-LocalFileSha256 $sourceExe)) {
        throw "Installed executable does not match the current build: $exe"
    }

    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($link)
    $shortcut.TargetPath = $exe
    $shortcut.WorkingDirectory = $dest
    $shortcut.Arguments = ''
    $shortcut.IconLocation = "$exe,0"
    $shortcut.Description = 'COZONE 最新版'
    $shortcut.Save()

    $read = $shell.CreateShortcut($link)
    if ($read.TargetPath -ne $exe -or $read.WorkingDirectory -ne $dest -or $read.Arguments) {
        throw "Shortcut read-back mismatch: $link"
    }
} catch {
    if ($IsolatedCopy -and $swapped) {
        if (Test-Path -LiteralPath $dest) { Remove-Item -LiteralPath $dest -Recurse -Force -ErrorAction SilentlyContinue }
        if ($old -and (Test-Path -LiteralPath $old)) { [IO.Directory]::Move($old, $dest) }
    }
    if ($hadLink -and (Test-Path -LiteralPath $linkBak -PathType Leaf)) {
        Copy-Item -LiteralPath $linkBak -Destination $link -Force -ErrorAction SilentlyContinue
    } elseif (-not $hadLink -and (Test-Path -LiteralPath $link -PathType Leaf)) {
        Remove-Item -LiteralPath $link -Force -ErrorAction SilentlyContinue
    }
    throw
} finally {
    if ($stage -and (Test-Path -LiteralPath $stage)) {
        Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    }
    if ($customSourcesBackup -and (Test-Path -LiteralPath $customSourcesBackup -PathType Leaf)) {
        Remove-Item -LiteralPath $customSourcesBackup -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $linkBak -PathType Leaf) {
        Remove-Item -LiteralPath $linkBak -Force -ErrorAction SilentlyContinue
    }
}

if ($old -and (Test-Path -LiteralPath $old)) {
    Remove-Item -LiteralPath $old -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host "verified COZONE $Version $exe"
Write-Host "shortcut: $link -> $($read.TargetPath) | working directory: $($read.WorkingDirectory)"
