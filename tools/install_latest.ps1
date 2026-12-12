# Installs one full ZIP as THE latest version: a fixed folder and one fixed desktop shortcut, never versioned.
#   %LOCALAPPDATA%\Programs\COZONE\COZONE.exe  <-  Desktop\COZONE 最新版.lnk
# The new copy is unpacked beside the installed one and must pass its selfcheck before the folders are swapped;
# any later failure puts the previous copy back.  User data lives in %APPDATA%\COZONE and is never touched.
# usage: install_latest.ps1 -Zip <COZONE-win64-v*.zip> [-Version x.y.z] [-InstallRoot <dir>] [-DesktopDir <dir>]
# Saved as UTF-8 WITH a BOM (Windows PowerShell 5.1).
param([Parameter(Mandatory = $true)][string]$Zip, [string]$Version = "", [string]$InstallRoot = "", [string]$DesktopDir = "")
$ErrorActionPreference = 'Stop'
if (-not $InstallRoot) { $InstallRoot = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Programs' }
if (-not $DesktopDir) { $DesktopDir = [Environment]::GetFolderPath('Desktop') }
$dest = Join-Path ([IO.Path]::GetFullPath($InstallRoot)) 'COZONE'
$stage = "$dest.new"
$old = "$dest.old"
$exe = Join-Path $dest 'COZONE.exe'

function Test-Copy([string]$folder) {
    # Isolated profile: a selfcheck must not create or migrate the user's own profile.
    $tmp = Join-Path $env:TEMP ('cz-check-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    $saved = @{}
    foreach ($n in 'APPDATA', 'LOCALAPPDATA', 'USERPROFILE') { $saved[$n] = [Environment]::GetEnvironmentVariable($n); Set-Item "Env:$n" $tmp }
    try {
        $p = Start-Process -FilePath (Join-Path $folder 'COZONE.exe') -ArgumentList '--selfcheck' -WorkingDirectory $folder -PassThru -WindowStyle Hidden -RedirectStandardOutput "$tmp\out.json" -RedirectStandardError "$tmp\err.txt"
        $null = $p.Handle
        if (-not $p.WaitForExit(90000)) { & taskkill /PID $p.Id /T /F | Out-Null; throw "selfcheck timed out: $folder" }
        if ($p.ExitCode -ne 0) { throw "selfcheck failed (exit $($p.ExitCode)): $folder" }
        $info = Get-Content -LiteralPath "$tmp\out.json" -Raw -Encoding UTF8 | ConvertFrom-Json
    } finally {
        foreach ($n in $saved.Keys) { Set-Item "Env:$n" $saved[$n] }
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }
    if ($info.variant -ne 'full' -or -not $info.webengine) { throw "not a working full build: $folder" }
    if ($Version -and $info.version -ne $Version) { throw "selfcheck reports $($info.version), expected $Version" }
    return $info
}

if ((Test-Path -LiteralPath $old) -and -not (Test-Path -LiteralPath $dest)) { Move-Item -LiteralPath $old -Destination $dest }
foreach ($p in Get-Process -Name COZONE -ErrorAction SilentlyContinue) {
    if ($p.Path -and $p.Path.StartsWith($dest + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw "COZONE is running (PID $($p.Id)). Close it and run this again; nothing was changed."
    }
}
foreach ($left in $stage, $old) { if (Test-Path -LiteralPath $left) { Remove-Item -LiteralPath $left -Recurse -Force } }
Add-Type -AssemblyName System.IO.Compression.FileSystem
try {
    [IO.Compression.ZipFile]::ExtractToDirectory([IO.Path]::GetFullPath($Zip), $stage, [Text.Encoding]::UTF8)
    $null = Test-Copy (Join-Path $stage 'COZONE')
} catch {
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    throw
}
if (-not (Test-Path -LiteralPath $DesktopDir -PathType Container)) { New-Item -ItemType Directory -Force -Path $DesktopDir | Out-Null }
$DesktopDir = [IO.Path]::GetFullPath($DesktopDir)
$link = Join-Path $DesktopDir 'COZONE 最新版.lnk'
$linkBak = "$link.bak"
$hadLink = Test-Path -LiteralPath $link -PathType Leaf
if ($hadLink) { Copy-Item -LiteralPath $link -Destination $linkBak -Force }

$had = Test-Path -LiteralPath $dest
if ($had) { Move-Item -LiteralPath $dest -Destination $old }
try {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dest) | Out-Null
    Move-Item -LiteralPath (Join-Path $stage 'COZONE') -Destination $dest
    $info = Test-Copy $dest
    $shell = New-Object -ComObject WScript.Shell
    $s = $shell.CreateShortcut($link)
    $s.TargetPath = $exe; $s.WorkingDirectory = $dest; $s.Arguments = ''; $s.IconLocation = "$exe,0"; $s.Description = 'COZONE 最新版'
    $s.Save()
    $read = $shell.CreateShortcut($link)
    if ($read.TargetPath -ne $exe -or $read.WorkingDirectory -ne $dest -or $read.Arguments) { throw "shortcut read-back mismatch: $link" }
} catch {
    if (Test-Path -LiteralPath $dest) { Remove-Item -LiteralPath $dest -Recurse -Force }
    if ($had) { Move-Item -LiteralPath $old -Destination $dest }
    if ($hadLink -and (Test-Path -LiteralPath $linkBak -PathType Leaf)) {
        Move-Item -LiteralPath $linkBak -Destination $link -Force
    } elseif (-not $hadLink -and (Test-Path -LiteralPath $link -PathType Leaf)) {
        Remove-Item -LiteralPath $link -Force -ErrorAction SilentlyContinue
    }
    throw
} finally {
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
}
if ($had) { Remove-Item -LiteralPath $old -Recurse -Force -ErrorAction SilentlyContinue }
if (Test-Path -LiteralPath $linkBak -PathType Leaf) { Remove-Item -LiteralPath $linkBak -Force -ErrorAction SilentlyContinue }
Write-Host "installed $($info.version): $dest"
Write-Host "shortcut: $link -> $($read.TargetPath)"
