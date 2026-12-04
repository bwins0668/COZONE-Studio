<#
.SYNOPSIS
  OmniGrab soak 3: 24 h of a FROZEN COPY of the v0.7.1 full build (OmniGrab.exe --tray), real-use cadence.

.DESCRIPTION
  Same harness as run_soak2.ps1 (WMI-detached exe, %APPDATA% = <soak>\appdata, six anonymous PROBE_PROFILE
  subscriptions, prepare_appdata.py through the Settings API of HEAD, sample.py, checks2.py) with the soak-3 plan:

    copy      robocopy %LOCALAPPDATA%\Temp\og\dist-full\OmniGrab -> <soak>\exe (other agents rebuild dist-full;
              the soak runs ONLY the copy) + --selfcheck must say 0.7.1 / full / webengine
    prepare   free-space gate (>= -MinFreeGB on the download drive), settings + subscriptions, dist manifest
    start     GUI --tray + sampler every -SampleInterval (60 s) for the whole window
    schedule  (hours after start; every phase key is written to <soak>\done.txt, -Phase resume skips those)
              0.5          health check (first daily probe ~2 min after start)
              1/7/13/19    `--cli <douyin profile> --max 2` (starts the signing service) + idle-exit check (idle 600 s (v0.7) / 180 s (v0.8+), from --selfcheck) + 90 s later
              6/12/18      checkpoint: dist manifest, status, backoff, archive, GUI alive (restart + FAIL if it died)
              12           crash: Stop-Process -Force while tasks.json shows RUNNING + a worker (waits <= one interval),
                           descendants gone <= 2 s, restart, crash-watch 600 s; crashfinal at 12.75
              -Hours       end: wait (<= 45 min) for the 2nd daily health probe, then backoff / archive / dash /
                           health / crashfinal / dyservice, graceful --quit (rc 0, gone <= 10 s, no RUNNING,
                           0 leftovers, second --quit rc 1), stop, report
    report    analyze3.py -> <soak>\analysis_final.md

  Repeat with:
    powershell -ExecutionPolicy Bypass -File tests\soak\run_soak3.ps1 -Phase all -Hours 24 -Clean
    (-Phase resume continues a schedule whose orchestrator died; -Phase report only rebuilds the tables)

.NOTES
  Helper scripts use the dev venv %LOCALAPPDATA%\Temp\og\venv.  Never run against the real %APPDATA%.
  Processes are attributed by path (<soak>\exe) and by <soak>\gui.pid only: other agents' OmniGrab / --dy-service
  processes on the same machine are never stopped.
#>
[CmdletBinding()]
param(
    [ValidateSet("copy", "prepare", "start", "sampler", "verify", "backoff", "crash", "crashfinal", "archive", "douyin", "dyservice",
                 "dash", "health", "health2", "checkpoint", "dyidle", "quit", "stop", "all", "resume", "status", "dist", "report")]
    [string]$Phase = "status",
    [string]$Root = "",
    [string]$Exe = "$env:LOCALAPPDATA\Temp\og\soak3\exe\OmniGrab.exe",
    [string]$Source = "$env:LOCALAPPDATA\Temp\og\dist-full\OmniGrab",
    [string]$Soak = "$env:LOCALAPPDATA\Temp\og\soak3",
    [string]$Python = "$env:LOCALAPPDATA\Temp\og\venv\Scripts\python.exe",
    [double]$Hours = 24,
    [double]$CrashAt = 12,
    [string]$DouyinAt = "1,7,13,19",
    [string]$CheckpointAt = "6,12,18",
    [double]$Health2WaitMin = 45,
    [int]$SampleInterval = 60,
    [int]$SubIntervalSec = 1800,
    [int]$ArchiveKeep = 50,
    [int]$ArchiveDays = 30,
    [int]$DefaultMaxItems = 300,
    [double]$MinFreeGB = 40,
    [string]$ExpectVersion = "0.7.1",
    [string]$Subs = "threads,x,tiktok,weibo,bilibili,instagram",
    [string]$ProxyDirect = "weibo,bilibili,douyin",
    [switch]$NoSampler,
    [switch]$Clean
)

$ErrorActionPreference = "Stop"
if (-not $Root) { $Root = (Resolve-Path (Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "..\..")).Path }
$ExeDir = Split-Path -Parent $Exe
$Snap = Join-Path $Soak "src"
$AppData = Join-Path $Soak "appdata"
$OgApp = Join-Path $AppData "OmniGrab"
$Logs = Join-Path $Soak "logs"
$Events = Join-Path $Soak "events.log"
$PidFile = Join-Path $Soak "gui.pid"
$StartFile = Join-Path $Soak "gui_start.txt"
$T0File = Join-Path $Soak "t0.txt"
$SamplerPidFile = Join-Path $Soak "sampler.pid"
$CrashIdsFile = Join-Path $Soak "crash_ids.txt"
$Checks = Join-Path $Root "tests\soak\checks2.py"
$DoneFile = Join-Path $Soak "done.txt"
$Minutes = $Hours * 60
$DouyinProfile = "https://www.douyin.com/user/MS4wLjABAAAAQV_pA5lnyzp587JGcMnybVxpK-T0Ogdqeh-QkDAYfUM"

function Log([string]$msg) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss.fff"), $msg
    Write-Host $line
    # a reader holding events.log open (tail -F, an editor) makes Add-Content throw "used by another process";
    # with $ErrorActionPreference = Stop that killed the whole schedule once -> retry, then give up on the line
    for ($i = 0; $i -lt 30; $i++) {
        try { Add-Content -Path $Events -Value $line -Encoding utf8 -ErrorAction Stop; return } catch { Start-Sleep -Milliseconds 100 }
    }
    Write-Host "!! events.log locked for 3 s, line not written: $line"
}

function Epoch { return [double][DateTimeOffset]::Now.ToUnixTimeMilliseconds() / 1000.0 }

function Set-SoakEnv([switch]$WithSnap) {
    $env:APPDATA = $AppData
    # the snapshot is only for prepare_appdata.py; the frozen exe must not see a PYTHONPATH
    if ($WithSnap) { $env:PYTHONPATH = $Snap } else { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue }
    $env:OG_SUB_INTERVAL_SEC = "$SubIntervalSec"
    $env:PYTHONUTF8 = "1"
}

function Start-Detached([string]$CmdLine, [string]$Cwd, [string]$Out, [string]$Err, [string]$Rc = "") {
    # WMI Win32_Process.Create: the child belongs to WmiPrvSE, outside any Job Object of the calling shell.
    # cmd.exe redirects stdout / stderr and writes the exit code to $Rc.  Returns the cmd.exe pid.
    $envList = [string[]]([System.Environment]::GetEnvironmentVariables().GetEnumerator() | Where-Object { "$($_.Key)" -match '^[A-Za-z_]' } | ForEach-Object { "$($_.Key)=$($_.Value)" })
    $startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0; EnvironmentVariables = $envList }
    $tail = ""
    if ($Rc) { $tail = " & echo %ERRORLEVEL% > `"$Rc`"" }
    $full = "cmd.exe /d /c `"$CmdLine > `"$Out`" 2> `"$Err`"$tail`""
    $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $full; CurrentDirectory = $Cwd; ProcessStartupInformation = $startup }
    if ($r.ReturnValue -ne 0) { throw "Win32_Process.Create failed: $($r.ReturnValue) for $full" }
    return [int]$r.ProcessId
}

function Get-ChildPid([int]$ParentPid, [string]$Marker, [int]$WaitSec = 15) {
    $deadline = (Get-Date).AddSeconds($WaitSec)
    $found = 0
    while ((Get-Date) -lt $deadline) {
        $c = Get-CimInstance Win32_Process -Filter "ParentProcessId = $ParentPid" | Where-Object { "$($_.CommandLine)".Contains($Marker) } | Select-Object -First 1
        if ($c) { $found = [int]$c.ProcessId; break }
        Start-Sleep -Milliseconds 250
    }
    if (-not $found) { return 0 }
    Start-Sleep -Milliseconds 800
    for ($i = 0; $i -lt 3; $i++) {   # venv launcher stub chain (source run only; the exe has none)
        $deeper = Get-CimInstance Win32_Process -Filter "ParentProcessId = $found" | Where-Object { "$($_.CommandLine)".Contains($Marker) } | Select-Object -First 1
        if (-not $deeper) { break }
        $found = [int]$deeper.ProcessId
    }
    return $found
}

function Wait-PidExit([int]$ProcId, [double]$TimeoutSec, [int]$PollMs = 250) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        if (-not (Get-Process -Id $ProcId -ErrorAction SilentlyContinue)) { return $true }
        Start-Sleep -Milliseconds $PollMs
    }
    return -not (Get-Process -Id $ProcId -ErrorAction SilentlyContinue)
}

function Get-Procs {
    Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId, Name, ExecutablePath, CommandLine, WorkingSetSize, HandleCount, ThreadCount
}

function Get-Descendants([int]$ParentPid, $Procs) {
    $out = @()
    $queue = New-Object System.Collections.Queue
    $queue.Enqueue($ParentPid)
    $seen = @{}
    while ($queue.Count) {
        $cur = $queue.Dequeue()
        foreach ($p in $Procs) {
            if ($p.ParentProcessId -eq $cur -and -not $seen.ContainsKey($p.ProcessId)) {
                $seen[$p.ProcessId] = $true
                $out += $p
                $queue.Enqueue($p.ProcessId)
            }
        }
    }
    return $out
}

function Get-GuiPid {
    if (Test-Path $PidFile) {
        $p = [int](Get-Content $PidFile -Raw).Trim()
        if (Get-Process -Id $p -ErrorAction SilentlyContinue) { return $p }
    }
    return 0
}

function Get-Related {
    # the GUI tree + every process running from the dist dir (workers, --cli, --quit, dy-service, QtWebEngine)
    # + the dy-service named in dy_service.json and its children
    $procs = Get-Procs
    $gp = Get-GuiPid
    $rel = @()
    if ($gp) { $rel += ($procs | Where-Object ProcessId -eq $gp); $rel += Get-Descendants $gp $procs }
    $distL = $ExeDir.ToLower()
    foreach ($p in $procs) {
        $cl = "$($p.CommandLine)".ToLower(); $ex = "$($p.ExecutablePath)".ToLower()
        if (($ex.StartsWith($distL) -or $cl.Contains($distL)) -and -not ($rel | Where-Object ProcessId -eq $p.ProcessId)) { $rel += $p }
    }
    $dyFile = Join-Path $OgApp "dy_service.json"
    if (Test-Path $dyFile) {
        try {
            $dy = Get-Content $dyFile -Raw -Encoding UTF8 | ConvertFrom-Json
            $dp = $procs | Where-Object { $_.ProcessId -eq [int]$dy.pid -and "$($_.CommandLine)".Contains("--dy-service") }
            if ($dp) {
                if (-not ($rel | Where-Object ProcessId -eq $dp.ProcessId)) { $rel += $dp }
                foreach ($d in Get-Descendants ([int]$dy.pid) $procs) { if (-not ($rel | Where-Object ProcessId -eq $d.ProcessId)) { $rel += $d } }
            }
        } catch {}
    }
    return $rel
}

function Show-Related($rel) {
    foreach ($p in $rel) {
        $cl = "$($p.CommandLine)"; if ($cl.Length -gt 110) { $cl = $cl.Substring(0, 110) + "..." }
        Log ("    pid {0,6} ppid {1,6} ws {2,6:N0} MB  h {3,5} t {4,3} {5,-22} cmd={6}" -f $p.ProcessId, $p.ParentProcessId,
            ($p.WorkingSetSize / 1MB), $p.HandleCount, $p.ThreadCount, $p.Name, $cl)
    }
}

function Run-Check([string]$Check, [string[]]$Extra = @()) {
    Check-Dist
    Set-SoakEnv
    $args = @("-X", "utf8", $Checks, "--soak", $Soak, $Check) + $Extra
    # decode the child's UTF-8 stdout as UTF-8 (otherwise the Chinese in the check lines reaches events.log as mojibake)
    $prevEnc = [Console]::OutputEncoding
    [Console]::OutputEncoding = [Text.Encoding]::UTF8
    $env:PYTHONIOENCODING = "utf-8"
    try { $out = & $Python @args 2>&1; $rc = $LASTEXITCODE } finally { [Console]::OutputEncoding = $prevEnc }
    foreach ($ln in $out) { Log "  $ln" }
    Log "$Check`: exit code $rc (0=PASS 1=FAIL 2=cannot tell yet)"
    return $rc
}

function Check-Dist {
    # the "frozen" build must stay frozen: another build on the same machine emptied 4 data dirs of dist-full
    # (certifi, charset_normalizer, imageio_ffmpeg, assets) at 00:02 of the first soak-2 run -> every requests-based
    # engine failed with "Could not find a suitable TLS CA certificate bundle".  Record a manifest at prepare time and
    # compare it before every phase.
    $manifest = Join-Path $Soak "dist_manifest.txt"
    $now = @(Get-ChildItem $ExeDir -Recurse -File | ForEach-Object { $_.FullName.Substring($ExeDir.Length + 1) + "|" + $_.Length }) | Sort-Object
    if (-not (Test-Path $manifest)) { Set-Content $manifest $now -Encoding utf8; Log "dist: manifest written ($($now.Count) files under $ExeDir)"; return }
    $ref = @(Get-Content $manifest -Encoding utf8)
    $missing = @($ref | Where-Object { $now -notcontains $_ })
    $extra = @($now | Where-Object { $ref -notcontains $_ })
    if ($missing.Count -or $extra.Count) {
        Log "dist: FAIL - frozen build changed: $($missing.Count) file(s) missing / changed, $($extra.Count) new: $(($missing | Select-Object -First 6) -join ', ')"
    } else { Log "dist: PASS - $($now.Count) files unchanged since prepare" }
}

function Get-TasksSummary {
    try {
        $t = Get-Content (Join-Path $OgApp "tasks.json") -Raw -Encoding UTF8 | ConvertFrom-Json
        $g = $t | Group-Object status | ForEach-Object { "$($_.Name)=$($_.Count)" }
        return "$($t.Count) tasks: $($g -join ', ')"
    } catch { return "tasks.json unreadable: $_" }
}

# ------------------------------------------------------------------------------------------------ phases
function Phase-Prepare {
    if (-not (Test-Path $Exe)) { throw "exe not found: $Exe" }
    if ($Clean) {
        foreach ($d in @($AppData, (Join-Path $Soak "downloads"), (Join-Path $Soak "dl_dy"), $Logs)) { if (Test-Path $d) { Remove-Item $d -Recurse -Force } }
        foreach ($f in @("samples.csv", "summary.csv", "events.log", "gui.pid", "sampler.pid", "crash_ids.txt", "gui_start.txt", "tasks_after_crash.json", "t0.txt", "done.txt", "tasks_before_quit.json", "analysis_final.md")) {
            Remove-Item (Join-Path $Soak $f) -ErrorAction SilentlyContinue
        }
    } elseif (Test-Path (Join-Path $OgApp "tasks.json")) { throw "$OgApp already has a tasks.json; use -Clean to start over" }
    New-Item -ItemType Directory -Force $Soak, $AppData, (Join-Path $Soak "downloads"), $Logs, (Join-Path $Soak "dl_dy") | Out-Null
    # disk gate: soak 2's first batch alone wrote 16 GB (600 items); 300 items x 6 profiles + 24 h of increments
    $drive = (Get-Item $Soak).PSDrive
    $freeGB = [math]::Round((Get-PSDrive $drive.Name).Free / 1GB, 1)
    if ($freeGB -lt $MinFreeGB) { throw "prepare: only $freeGB GB free on $($drive.Name): (need >= $MinFreeGB GB) - lower -DefaultMaxItems or free space" }
    Log "prepare: $freeGB GB free on $($drive.Name): (gate $MinFreeGB GB); default_max_items=$DefaultMaxItems archive_keep=$ArchiveKeep interval=$SubIntervalSec s, $Hours h"
    $head = (git -C $Root rev-parse --short HEAD 2>$null)
    $dirty = (git -C $Root status --short 2>$null | Measure-Object -Line).Lines
    $exeItem = Get-Item $Exe
    Log "prepare: exe $Exe  size=$($exeItem.Length) B  mtime=$($exeItem.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'))  FileVersion=$($exeItem.VersionInfo.FileVersion)"
    Log "prepare: HEAD $head (working tree has $dirty modified / untracked entries - irrelevant, the exe is frozen)"
    # snapshot of HEAD only for prepare_appdata.py (Settings / SubscriptionStore API of the same commit)
    if (Test-Path $Snap) { Remove-Item $Snap -Recurse -Force }
    New-Item -ItemType Directory -Force $Snap | Out-Null
    $tar = Join-Path $Soak "head.tar"
    git -C $Root archive --format=tar -o $tar HEAD
    if ($LASTEXITCODE -ne 0) { throw "git archive failed" }
    & tar -xf $tar -C $Snap
    Remove-Item $tar
    foreach ($d in @("tests", "docs")) { if (Test-Path (Join-Path $Snap $d)) { Remove-Item (Join-Path $Snap $d) -Recurse -Force } }
    Log "prepare: git archive HEAD -> $Snap (used only by prepare_appdata.py, never run)"
    Set-SoakEnv
    Remove-Item (Join-Path $Soak "dist_manifest.txt") -ErrorAction SilentlyContinue
    Check-Dist
    # selfcheck of the bundle (version / variant / engines)
    $sc = Join-Path $Logs "selfcheck.out"
    $p = Start-Process -FilePath $Exe -ArgumentList "--selfcheck" -WorkingDirectory $ExeDir -RedirectStandardOutput $sc -RedirectStandardError (Join-Path $Logs "selfcheck.err") -PassThru -Wait -NoNewWindow
    $scText = "$((Get-Content $sc -Raw -ErrorAction SilentlyContinue))".Trim()
    Log "prepare: --selfcheck rc=$($p.ExitCode) $scText"
    try { $scj = $scText | ConvertFrom-Json } catch { throw "prepare: --selfcheck output is not JSON: $scText" }
    if ($scj.version -ne $ExpectVersion -or $scj.variant -ne "full" -or -not $scj.webengine) {
        throw "prepare: wrong build (version=$($scj.version) variant=$($scj.variant) webengine=$($scj.webengine); expected $ExpectVersion / full / true)"
    }
    Log "prepare: selfcheck PASS ($ExpectVersion / full / webengine); exe sha256 $((Get-FileHash $Exe).Hash)"
    Set-SoakEnv -WithSnap
    Push-Location $Snap
    try {
        $args = @("-X", "utf8", (Join-Path $Root "tests\soak\prepare_appdata.py"), "--out", (Join-Path $Soak "downloads"), "--max-tasks", "4",
                  "--subs", $Subs, "--archive-days", "$ArchiveDays", "--archive-keep", "$ArchiveKeep", "--default-max-items", "$DefaultMaxItems")
        if ($ProxyDirect) { $args += @("--proxy-direct", $ProxyDirect) }
        & $Python @args 2>&1 | ForEach-Object { Log "prepare: $_" }
        if ($LASTEXITCODE -ne 0) { throw "prepare_appdata.py failed ($LASTEXITCODE)" }
    } finally { Pop-Location }
}

function Phase-Start([switch]$Quick) {
    Set-SoakEnv
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $out = Join-Path $Logs "gui_$stamp.out"; $err = Join-Path $Logs "gui_$stamp.err"
    $t0 = Epoch
    $wrapper = Start-Detached "`"$Exe`" --tray" $ExeDir $out $err (Join-Path $Logs "gui_$stamp.rc")
    $gp = Get-ChildPid $wrapper "--tray"
    if (-not $gp) { throw "GUI did not appear under wrapper $wrapper" }
    Set-Content -Path $PidFile -Value $gp -Encoding ascii
    Set-Content -Path $StartFile -Value ("{0:F3}" -f $t0) -Encoding ascii
    if (-not (Test-Path $T0File)) { Set-Content -Path $T0File -Value ("{0:F3}" -f $t0) -Encoding ascii }   # schedule origin (-Phase resume)
    Log "start: GUI pid $gp (wrapper cmd $wrapper)  $Exe --tray; cwd=$ExeDir; APPDATA=$AppData; OG_SUB_INTERVAL_SEC=$SubIntervalSec"
    if (-not $NoSampler) { Phase-Sampler }
    if (-not $Quick) { Start-Sleep -Seconds 8; Phase-Verify }
}

function Phase-Sampler {
    if (Get-SamplerAlive) { Log "sampler: already running (pid $(Get-Content $SamplerPidFile -Raw))"; return }
    Set-SoakEnv
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $sout = Join-Path $Logs "sampler_$stamp.out"
    $mins = $Minutes + $Health2WaitMin + 30
    $sw = Start-Detached "`"$Python`" -X utf8 `"$(Join-Path $Root 'tests\soak\sample.py')`" --soak `"$Soak`" --interval $SampleInterval --minutes $mins --snapshot `"$ExeDir`" --exe-name OmniGrab.exe" $Soak $sout (Join-Path $Logs "sampler_$stamp.err")
    $sp = Get-ChildPid $sw "sample.py"
    Set-Content -Path $SamplerPidFile -Value $sp -Encoding ascii
    Log "sampler: pid $sp every $SampleInterval s for $mins min -> $Soak\samples.csv / summary.csv"
}

function Get-SamplerAlive {
    if (Test-Path $SamplerPidFile) {
        $sp = [int](Get-Content $SamplerPidFile -Raw).Trim()
        return [bool](Get-Process -Id $sp -ErrorAction SilentlyContinue)
    }
    return $false
}

function Phase-Verify {
    $gp = Get-GuiPid
    if (-not $gp) { Log "verify: GUI is NOT running"; return }
    $rel = Get-Related
    Log "verify: $($rel.Count) related process(es):"
    Show-Related $rel
    $bad = $rel | Where-Object { -not "$($_.ExecutablePath)".ToLower().StartsWith($ExeDir.ToLower()) -and $_.Name -notlike "conhost*" -and $_.Name -notlike "cmd*" -and $_.Name -notlike "python*" }
    if ($bad) { Log "verify: !! process not from the dist dir: $($bad.ExecutablePath)" } else { Log "verify: every related process runs from $ExeDir" }
    $live = $rel | Where-Object { ("$($_.CommandLine)".Contains($Root) -or "$($_.ExecutablePath)".Contains($Root)) -and -not "$($_.CommandLine)".Contains("sample.py") }
    if ($live) { Log "verify: !! a process references the LIVE tree: $($live.CommandLine)" } else { Log "verify: no process references the live tree ($Root)" }
    Log "verify: $(Get-TasksSummary)"
}

function Phase-Backoff { Run-Check "backoff" @("--interval", "$SubIntervalSec") | Out-Null }

function Phase-Crash {
    $gp = Get-GuiPid
    if (-not $gp) { Log "crash: GUI not running, nothing to kill"; return }
    Log "crash: waiting until tasks.json shows RUNNING task(s) AND a --worker child of GUI $gp exists (incremental tasks last 2-40 s) ..."
    # the kill must land while a task is RUNNING *on disk* (autosave every 3 s): that is what the restart turns into
    # QUEUED + interrupted.  Poll fast and kill at once - the first attempt of this phase slept 3 s and the
    # 2-second incremental workers were gone before Stop-Process (nothing interrupted).
    $deadline = (Get-Date).AddSeconds($SubIntervalSec + 300)   # one whole interval: a batch is due somewhere in it
    $workers = @(); $running = @(); $runningTxt = @()
    while ((Get-Date) -lt $deadline) {
        try {
            $tj = Get-Content (Join-Path $OgApp "tasks.json") -Raw -Encoding UTF8 | ConvertFrom-Json
            $run = @($tj | Where-Object status -eq "running")
        } catch { $run = @() }
        if ($run.Count -ge 1) {
            $procs = Get-Procs
            $workers = @(Get-Descendants $gp $procs | Where-Object { "$($_.CommandLine)".Contains("--worker") })
            if ($workers.Count -ge 1) {
                $running = @($run | ForEach-Object { "$($_.spec.id)" })
                $runningTxt = @($run | ForEach-Object { "$($_.spec.id)/$($_.spec.platform) ok=$($_.ok) skip=$($_.skip)" })
                break
            }
        }
        Start-Sleep -Milliseconds 200
    }
    if (-not $workers.Count) { Log "crash: no RUNNING task + worker within $([int](($SubIntervalSec + 300) / 60)) min; killing anyway" }
    $tree = @(Get-Descendants $gp (Get-Procs))
    Log "crash: $($workers.Count) worker(s) running: $(($workers | ForEach-Object ProcessId) -join ', '); tasks.json RUNNING before kill: $($runningTxt -join '; ')"
    Log "crash: GUI tree before kill ($($tree.Count) descendants):"; Show-Related $tree
    $t0 = Get-Date
    Stop-Process -Id $gp -Force
    Log "crash: Stop-Process -Force GUI $gp issued"
    $gone = $null; $orphans = @()
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 250
        $alive = @(); foreach ($p in $tree) { if (Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue) { $alive += $p } }
        $orphans = $alive
        if (-not $alive.Count) { $gone = ((Get-Date) - $t0).TotalSeconds; break }
    }
    if ($orphans.Count) { Log "crash: FAIL - $($orphans.Count) of $($tree.Count) descendants still alive 10 s after the kill:"; Show-Related $orphans }
    else { Log ("crash: {0} - all {1} descendants gone {2:N2} s after the kill (limit 2 s; Job Object kill-on-close)" -f $(if ($gone -le 2) { "PASS" } else { "FAIL" }), $tree.Count, $gone) }
    Log "crash: tasks.json on disk after kill (last autosave): $(Get-TasksSummary)"
    Copy-Item (Join-Path $OgApp "tasks.json") (Join-Path $Soak "tasks_after_crash.json") -ErrorAction SilentlyContinue
    Set-Content $CrashIdsFile ($running -join ",") -Encoding ascii
    Log "crash: restarting the GUI"
    $restart = Epoch
    Phase-Start -Quick
    Run-Check "crash-watch" @("--since", ("{0:F3}" -f $restart), "--ids", ($running -join ","), "--seconds", "600") | Out-Null
    $s = Get-Content (Join-Path $OgApp "settings.json") -Raw -Encoding UTF8 | ConvertFrom-Json
    $next = [DateTimeOffset]::FromUnixTimeSeconds([long]$s.sub_last_auto_run).AddSeconds($SubIntervalSec).ToLocalTime().ToString("HH:mm:ss")
    Log "crash: settings.sub_last_auto_run=$($s.sub_last_auto_run) -> next automatic update expected at ~$next (timer resumes from the saved value)"
    Phase-Verify
}

function Phase-CrashFinal {
    $ids = if (Test-Path $CrashIdsFile) { (Get-Content $CrashIdsFile -Raw).Trim() } else { "" }
    if (-not $ids) { Log "crashfinal: no crash ids recorded"; return }
    Run-Check "crash-final" @("--ids", $ids) | Out-Null
}

function Phase-Archive { Run-Check "archive" @("--keep", "$ArchiveKeep") | Out-Null }

function Phase-Douyin([string]$Tag = "") {
    Set-SoakEnv
    if (-not $Tag) { $Tag = Get-Date -Format "HHmmss" }
    $out = Join-Path $Logs "douyin_cli_$Tag.out"; $err = Join-Path $Logs "douyin_cli_$Tag.err"; $rc = Join-Path $Logs "douyin_cli_$Tag.rc"
    Remove-Item $rc -ErrorAction SilentlyContinue
    $dl = Join-Path (Join-Path $Soak "dl_dy") $Tag
    New-Item -ItemType Directory -Force $dl | Out-Null
    Log "douyin[$Tag]: $Exe --cli <douyin profile> --out $dl --max 2  (starts the --dy-service)"
    $t0 = Get-Date
    $w = Start-Detached "`"$Exe`" --cli $DouyinProfile --out `"$dl`" --max 2" $ExeDir $out $err $rc
    $exited = Wait-PidExit $w 300 1000
    $code = if (Test-Path $rc) { (Get-Content $rc -Raw).Trim() } else { "?" }
    if ($exited) { Log "douyin[$Tag]: --cli exited with code $code after $([int]((Get-Date) - $t0).TotalSeconds) s" } else { Log "douyin[$Tag]: !! --cli still running after 300 s" }
    foreach ($f in @($out, $err)) { Get-Content $f -Tail 10 -Encoding UTF8 -ErrorAction SilentlyContinue | ForEach-Object { Log "douyin:   $_" } }
    $n = (Get-ChildItem $dl -Recurse -File -ErrorAction SilentlyContinue | Where-Object { $_.Extension -ne ".part" -and $_.Extension -ne ".json" }).Count
    Log "douyin[$Tag]: files in $dl`: $n"
    $dyLog = Join-Path $OgApp "logs\dy_service.log"
    if (Test-Path $dyLog) { Get-Content $dyLog -Tail 4 -Encoding UTF8 | ForEach-Object { Log "douyin:   dy_service.log: $_" } }
    Phase-DyService
}

function Phase-DyService {
    $dyFile = Join-Path $OgApp "dy_service.json"
    if (Test-Path $dyFile) {
        $dy = Get-Content $dyFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $alive = Get-Process -Id $dy.pid -ErrorAction SilentlyContinue
        $started = [DateTimeOffset]::FromUnixTimeSeconds([long]$dy.started).ToLocalTime().ToString("HH:mm:ss")
        Log "dyservice: dy_service.json pid=$($dy.pid) port=$($dy.port) started=$started alive=$([bool]$alive)"
        if ($alive) {
            $procs = Get-Procs
            $me = $procs | Where-Object ProcessId -eq ([int]$dy.pid)
            $tree = @(Get-Descendants ([int]$dy.pid) $procs)
            $ws = (($me.WorkingSetSize + ($tree | Measure-Object WorkingSetSize -Sum).Sum) / 1MB)
            Log ("dyservice: service tree: {0} descendant(s), working set total {1:N0} MB" -f $tree.Count, $ws); Show-Related (@($me) + $tree)
        }
    } else {
        Log "dyservice: no dy_service.json (service not running / exited and cleaned up)"
    }
    $dyLog = Join-Path $OgApp "logs\dy_service.log"
    if (Test-Path $dyLog) { Get-Content $dyLog -Tail 2 -Encoding UTF8 | ForEach-Object { Log "dyservice:   dy_service.log: $_" } }
    $strays = @(Get-Procs | Where-Object { "$($_.CommandLine)".Contains("--dy-service") })
    Log "dyservice: --dy-service processes on the machine: $($strays.Count)"
    Show-Related $strays
}

function Get-DyIdleSec {
    # idle exit of the Douyin signing service: 600 s up to v0.7, 180 s from v0.8 (v0.8 also releases the hidden
    # browser page 45 s after the last request, dy_service.log 「已释放隐藏页面」); OG_DY_IDLE overrides both
    if ($env:OG_DY_IDLE) { return [int]$env:OG_DY_IDLE }
    $v = $ExpectVersion
    try { $v = (Get-Content (Join-Path $Logs "selfcheck.out") -Raw | ConvertFrom-Json).version } catch {}
    try { if ([version]($v -replace '[^0-9.].*$', '') -ge [version]"0.8") { return 180 } } catch {}
    return 600
}

function Phase-DyIdleCheck {
    $idle = Get-DyIdleSec
    Log "dyservice: idle exit expected after $idle s without requests"
    Phase-DyService
    $dyFile = Join-Path $OgApp "dy_service.json"
    $mine = @(Get-Procs | Where-Object { "$($_.CommandLine)".Contains("--dy-service") -and "$($_.ExecutablePath)".ToLower().StartsWith($ExeDir.ToLower()) })
    $dyLog = Join-Path $OgApp "logs\dy_service.log"
    $released = if (Test-Path $dyLog) { @(Select-String -Path $dyLog -Pattern "已释放隐藏页面").Count } else { 0 }
    if (-not (Test-Path $dyFile) -and -not $mine.Count) { Log "dyservice: PASS - service gone and dy_service.json removed ($idle s idle rule; 已释放隐藏页面 lines so far: $released)" }
    else { Log "dyservice: FAIL - still alive / state file present $([int]$idle + 90) s after the --cli run (pids: $(($mine | ForEach-Object ProcessId) -join ', '))" }
    # dy_service.log: configured idle = 600 s (v0.7.x) / 180 s (v0.8+) of the build under test (logs\selfcheck.out), and
    # the idle exit came that long after the last request (checks2.py dyservice)
    $extra = @(); if ($env:OG_DY_IDLE) { $extra = @("--idle", "$env:OG_DY_IDLE") }
    Run-Check "dyservice" $extra | Out-Null
}

function Phase-Dash { Run-Check "dash" | Out-Null }

function Phase-Health {
    $gs = if (Test-Path $StartFile) { (Get-Content $StartFile -Raw).Trim() } else { "0" }
    Run-Check "health" @("--gui-start", $gs) | Out-Null
}

function Invoke-Quit([string]$Tag) {
    Set-SoakEnv
    $out = Join-Path $Logs "quit_$Tag.out"
    $t0 = Get-Date
    $p = Start-Process -FilePath $Exe -ArgumentList "--quit" -WorkingDirectory $ExeDir -RedirectStandardOutput $out -RedirectStandardError (Join-Path $Logs "quit_$Tag.err") -PassThru -NoNewWindow
    $null = $p.Handle      # cache the handle, otherwise .ExitCode is $null for a process that exits quickly (first run lost the code)
    if (-not $p.WaitForExit(30000)) { Log "quit: !! --quit ($Tag) still running after 30 s"; $p.Kill(); return -1 }
    $p.Refresh()
    $code = $p.ExitCode
    if ($null -eq $code) { $code = -2; Log "quit: !! --quit ($Tag) exit code unavailable" }
    Log ("quit: --quit ({0}) exit code {1} after {2:N1} s" -f $Tag, $code, ((Get-Date) - $t0).TotalSeconds)
    return [int]$code
}

function Phase-Quit {
    $gp = Get-GuiPid
    if (-not $gp) { Log "quit: GUI not running (pid file stale) - testing --quit against no instance only"; $rc = Invoke-Quit "none"; Log "quit: $(if ($rc -eq 1) { 'PASS' } else { 'FAIL' }) - --quit without an instance returned $rc (expected 1)"; return }
    $tree = @(Get-Descendants $gp (Get-Procs))
    Log "quit: GUI $gp with $($tree.Count) descendant(s) before --quit; $(Get-TasksSummary)"
    Copy-Item (Join-Path $OgApp "tasks.json") (Join-Path $Soak "tasks_before_quit.json") -ErrorAction SilentlyContinue
    $t0 = Get-Date
    $rc = Invoke-Quit "first"
    $exited = Wait-PidExit $gp 10
    $dt = ((Get-Date) - $t0).TotalSeconds
    Log ("quit: {0} - --quit returned {1} (expected 0); GUI {2} exited within 10 s: {3} ({4:N1} s)" -f $(if ($rc -eq 0 -and $exited) { "PASS" } else { "FAIL" }), $rc, $gp, $exited, $dt)
    if (-not $exited) {
        Log "quit: GUI still alive 10 s after --quit -> waiting another 20 s"
        $exited = Wait-PidExit $gp 20
        Log "quit: exited after 30 s total: $exited"
    }
    Start-Sleep -Seconds 3
    $left = @(); foreach ($t in $tree) { if (Get-Process -Id $t.ProcessId -ErrorAction SilentlyContinue) { $left += $t } }
    if ($left.Count) { Log "quit: FAIL - $($left.Count) former descendant(s) still alive:"; Show-Related $left } else { Log "quit: PASS - no former descendant survived" }
    $rel = @(Get-Related | Where-Object { $_.Name -notlike "cmd*" -and $_.Name -notlike "conhost*" -and -not "$($_.CommandLine)".Contains("sample.py") })
    $strays = @($rel | Where-Object { $c = "$($_.CommandLine)"; $c.Contains("--worker") -or $c.Contains("--dy-service") -or $_.Name -like "QtWebEngine*" -or $_.Name -like "python*" })
    Log "quit: $(if ($rel.Count -eq 0) { 'PASS' } else { 'FAIL' }) - leftover OmniGrab-related processes: $($rel.Count) (workers / dy-service / QtWebEngine / python among them: $($strays.Count))"
    Show-Related $rel
    Run-Check "quit-verify" | Out-Null
    $rc2 = Invoke-Quit "second"
    Log "quit: $(if ($rc2 -eq 1) { 'PASS' } else { 'FAIL' }) - second --quit returned $rc2 (expected 1: no instance)"
    $dyFile = Join-Path $OgApp "dy_service.json"
    Log "quit: dy_service.json exists after quit: $(Test-Path $dyFile)"
}

function Phase-Stop {
    $gp = Get-GuiPid
    if ($gp) {
        $tree = @(Get-Descendants $gp (Get-Procs))
        Log "stop: GUI $gp still running with $($tree.Count) descendant(s) -> Stop-Process"
        try { Stop-Process -Id $gp -ErrorAction Stop } catch { Log "stop: Stop-Process raised: $_" }
        $exited = Wait-PidExit $gp 20
        if (-not $exited) { Stop-Process -Id $gp -Force; Wait-PidExit $gp 10 | Out-Null; Log "stop: GUI killed with -Force" } else { Log "stop: GUI gone after Stop-Process" }
        Start-Sleep -Seconds 3
        $left = @(); foreach ($t in $tree) { if (Get-Process -Id $t.ProcessId -ErrorAction SilentlyContinue) { $left += $t } }
        if ($left.Count) { Log "stop: !! $($left.Count) former descendant(s) still alive:"; Show-Related $left } else { Log "stop: no former descendant survived" }
    } else { Log "stop: GUI not running" }
    $rel = @(Get-Related | Where-Object { $_.Name -notlike "cmd*" -and $_.Name -notlike "conhost*" -and -not "$($_.CommandLine)".Contains("sample.py") })
    Log "stop: leftover OmniGrab-related processes: $($rel.Count)"
    Show-Related $rel
    # log sweep
    $logdir = Join-Path $OgApp "logs"
    foreach ($f in @("app.log", "scheduler.log", "dy_service.log")) {
        $fp = Join-Path $logdir $f
        if (Test-Path $fp) {
            $n = (Get-Content $fp | Measure-Object -Line).Lines
            $e = (Select-String -Path $fp -Pattern "ERROR|Traceback" -AllMatches | Measure-Object).Count
            Log "stop: $f  lines=$n  ERROR/Traceback lines=$e  size=$((Get-Item $fp).Length) B"
        } else { Log "stop: $f does not exist" }
    }
    $taskLogs = @(Get-ChildItem $logdir -Recurse -File -Include *.log -ErrorAction SilentlyContinue | Where-Object { $_.Directory.Name -match '^\d{4}-\d{2}-\d{2}$' })
    $errLines = 0; $tb = 0
    foreach ($f in $taskLogs) { $errLines += (Select-String -Path $f.FullName -Pattern "\[error\]" | Measure-Object).Count; $tb += (Select-String -Path $f.FullName -Pattern "Traceback" | Measure-Object).Count }
    Log "stop: per-task logs: $($taskLogs.Count) files, [error] lines=$errLines, Traceback lines=$tb"
    foreach ($f in Get-ChildItem $Logs -Filter "gui_*.err") { Log "stop: $($f.Name) = $($f.Length) B" }
    $parts = @(Get-ChildItem (Join-Path $Soak "downloads") -Recurse -File -Include *.part -ErrorAction SilentlyContinue)
    Log "stop: orphan .part files in downloads: $($parts.Count) ($(($parts | Measure-Object Length -Sum).Sum / 1MB) MB)"
    foreach ($p in $parts | Select-Object -First 8) { Log "stop:   $($p.FullName.Substring($Soak.Length)) $([int]($p.Length / 1MB)) MB mtime=$($p.LastWriteTime.ToString('HH:mm:ss'))" }
    if (Get-SamplerAlive) { $sp = [int](Get-Content $SamplerPidFile -Raw).Trim(); & taskkill /T /F /PID $sp | Out-Null; Log "stop: sampler $sp stopped" }
}

function Phase-Status {
    $gp = Get-GuiPid
    Log "status: GUI pid=$gp sampler alive=$(Get-SamplerAlive); $(Get-TasksSummary)"
    Show-Related (Get-Related)
    $s = Get-Content (Join-Path $Soak "summary.csv") -Tail 1 -ErrorAction SilentlyContinue
    if ($s) { Log "status: last sample: $s" }
}

function Phase-Copy {
    # freeze: other agents rebuild dist-full during the run -> the soak only ever runs this private copy
    if (-not (Test-Path (Join-Path $Source "OmniGrab.exe"))) { throw "copy: no build at $Source" }
    if (Test-Path $ExeDir) {
        if ((Get-Process -ErrorAction SilentlyContinue | Where-Object { "$($_.Path)".ToLower().StartsWith($ExeDir.ToLower()) })) { throw "copy: $ExeDir is in use" }
    }
    & robocopy $Source $ExeDir /E /NFL /NDL /NJH /NJS | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "copy: robocopy failed ($LASTEXITCODE)" }
    $a = (Get-FileHash (Join-Path $Source "OmniGrab.exe")).Hash; $b = (Get-FileHash $Exe).Hash
    Log "copy: $Source -> $ExeDir ($(@(Get-ChildItem $ExeDir -Recurse -File).Count) files); exe sha256 source=$a copy=$b $(if ($a -eq $b) { 'PASS' } else { 'FAIL' })"
}

function Phase-Health2 {
    # the daily probe runs ~2 min after start and then every 24 h (core/health.py INTERVAL, written at the END of a run):
    # wait up to -Health2WaitMin for the second run so the 24 h repeat itself is observed
    $deadline = (Get-Date).AddMinutes($Health2WaitMin)
    $n = 0
    while ((Get-Date) -lt $deadline) {
        try { $h = Get-Content (Join-Path $OgApp "health.json") -Raw -Encoding UTF8 | ConvertFrom-Json; $n = @($h.runs).Count } catch { $n = 0 }
        if ($n -ge 2) { break }
        if (-not (Get-GuiPid)) { break }
        Start-Sleep -Seconds 30
    }
    $first = if ($n -ge 1) { [DateTimeOffset]::FromUnixTimeSeconds([long]$h.runs[0].at).ToLocalTime().ToString("MM-dd HH:mm:ss") } else { "-" }
    Log "health2: health.json has $n run(s) (first written $first); $(if ($n -ge 2) { 'PASS - the 24 h repeat ran' } else { "INFO - no 2nd run within $Health2WaitMin min of the end" })"
}

function Phase-Checkpoint([string]$Tag) {
    Check-Dist
    $gp = Get-GuiPid
    if (-not $gp) {
        Log "checkpoint[$Tag]: FAIL - GUI is not running (unexpected exit) -> restarting it to keep the soak going"
        foreach ($f in Get-ChildItem $Logs -Filter "gui_*.err" | Sort-Object LastWriteTime | Select-Object -Last 1) { Get-Content $f.FullName -Tail 20 -ErrorAction SilentlyContinue | ForEach-Object { Log "checkpoint:   $($f.Name): $_" } }
        Phase-Start -Quick
    }
    if (-not (Get-SamplerAlive)) { Log "checkpoint[$Tag]: sampler not alive -> restarting it"; Phase-Sampler }
    $freeGB = [math]::Round((Get-PSDrive ((Get-Item $Soak).PSDrive.Name)).Free / 1GB, 1)
    $dl = Get-ChildItem (Join-Path $Soak "downloads") -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum
    Log ("checkpoint[{0}]: GUI pid {1}; {2}; downloads {3} files / {4:N2} GB; free {5} GB" -f $Tag, (Get-GuiPid), (Get-TasksSummary), $dl.Count, ($dl.Sum / 1GB), $freeGB)
    if ($freeGB -lt 10) { Log "checkpoint[$Tag]: !! less than 10 GB free" }
    Phase-Status
    Run-Check "backoff" @("--interval", "$SubIntervalSec") | Out-Null
    Run-Check "archive" @("--keep", "$ArchiveKeep") | Out-Null
}

function Phase-Report {
    $out = Join-Path $Soak "analysis_final.md"
    $prevEnc = [Console]::OutputEncoding; [Console]::OutputEncoding = [Text.Encoding]::UTF8; $env:PYTHONIOENCODING = "utf-8"
    try { & $Python -X utf8 (Join-Path $Root "tests\soak\analyze3.py") --soak $Soak --interval $SubIntervalSec 2>&1 | Out-File $out -Encoding utf8 } finally { [Console]::OutputEncoding = $prevEnc }
    Log "report: $out ($((Get-Item $out).Length) B)"
}

function Is-Done([string]$Key) { return (Test-Path $DoneFile) -and (@(Get-Content $DoneFile -Encoding ascii) -contains $Key) }
function Mark-Done([string]$Key) { Add-Content -Path $DoneFile -Value $Key -Encoding ascii }

function Wait-Until([double]$Min, [datetime]$T0) {
    while (((Get-Date) - $T0).TotalMinutes -lt $Min) { Start-Sleep -Seconds 30 }
}

function Get-Plan {
    # (minute, key, scriptblock) sorted by minute; keys are stable so -Phase resume can skip what already ran
    $plan = @()
    $plan += [pscustomobject]@{ At = 30; Key = "health0"; Run = { Phase-Health } }
    foreach ($h in ($DouyinAt -split "," | Where-Object { $_.Trim() } | ForEach-Object { [double]$_ })) {
        $tag = "h{0:00}" -f $h
        $plan += [pscustomobject]@{ At = $h * 60; Key = "douyin_$tag"; Run = [scriptblock]::Create("Phase-Douyin '$tag'") }
        $plan += [pscustomobject]@{ At = $h * 60 + 1 + ((Get-DyIdleSec) + 90) / 60; Key = "dyservice_$tag"; Run = { Phase-DyIdleCheck } }
    }
    foreach ($h in ($CheckpointAt -split "," | Where-Object { $_.Trim() } | ForEach-Object { [double]$_ })) {
        $tag = "h{0:00}" -f $h
        $plan += [pscustomobject]@{ At = $h * 60 - 1; Key = "checkpoint_$tag"; Run = [scriptblock]::Create("Phase-Checkpoint '$tag'") }
    }
    $plan += [pscustomobject]@{ At = $CrashAt * 60; Key = "crash"; Run = { Phase-Crash; Phase-Health } }
    $plan += [pscustomobject]@{ At = $CrashAt * 60 + 45; Key = "crashfinal"; Run = { Phase-CrashFinal } }
    $plan += [pscustomobject]@{ At = $Minutes; Key = "end"; Run = {
        Phase-Health2
        Run-Check "backoff" @("--interval", "$SubIntervalSec") | Out-Null; Phase-Archive; Phase-Dash; Phase-Health; Phase-CrashFinal; Phase-DyService; Check-Dist
        Phase-Quit
        Phase-Stop
        Phase-Report } }
    return $plan | Sort-Object At
}

function Run-Schedule([datetime]$t0) {
    foreach ($step in Get-Plan) {
        if (Is-Done $step.Key) { continue }
        Wait-Until $step.At $t0
        Log ("---- phase {0} @ +{1:N1} h" -f $step.Key, ((Get-Date) - $t0).TotalHours)
        try { & $step.Run } catch { Log "!! phase $($step.Key) threw: $_" }
        Mark-Done $step.Key
    }
    Log "---- schedule complete"
}

# ------------------------------------------------------------------------------------------------ main
New-Item -ItemType Directory -Force $Soak, $Logs | Out-Null
switch ($Phase) {
    "copy" { Phase-Copy }
    "prepare" { Phase-Prepare }
    "start" { Phase-Start }
    "sampler" { Phase-Sampler }
    "verify" { Phase-Verify }
    "dist" { Check-Dist }
    "backoff" { Phase-Backoff }
    "crash" { Phase-Crash }
    "crashfinal" { Phase-CrashFinal }
    "archive" { Phase-Archive }
    "douyin" { Phase-Douyin }
    "dyservice" { Phase-DyService }
    "dyidle" { Phase-DyIdleCheck }
    "dash" { Phase-Dash }
    "health" { Phase-Health }
    "health2" { Phase-Health2 }
    "checkpoint" { Phase-Checkpoint "manual" }
    "quit" { Phase-Quit }
    "stop" { Phase-Stop }
    "status" { Phase-Status }
    "report" { Phase-Report }
    "all" {
        if (-not (Test-Path $Exe)) { Phase-Copy }
        Phase-Prepare
        $t0 = Get-Date
        Phase-Start
        Run-Schedule $t0
    }
    "resume" {
        # continue the schedule of a run whose orchestrator died: steps listed in done.txt are skipped, due ones run at once
        $f = if (Test-Path $T0File) { $T0File } else { $StartFile }
        $t0 = [DateTimeOffset]::FromUnixTimeMilliseconds([long]([double](Get-Content $f -Raw).Trim() * 1000)).ToLocalTime().DateTime
        Log "resume: schedule origin $($t0.ToString('MM-dd HH:mm:ss')) (from $(Split-Path -Leaf $f)), now +$([int]((Get-Date) - $t0).TotalMinutes) min; GUI pid $(Get-GuiPid), sampler alive=$(Get-SamplerAlive)"
        if (-not (Get-GuiPid)) { Log "resume: GUI not running -> start"; Phase-Start -Quick }
        if (-not (Get-SamplerAlive)) { Phase-Sampler }
        Run-Schedule $t0
    }
}
