<#
.SYNOPSIS
  OmniGrab unattended-operation soak test (tray mode + automatic subscription updates + health probe).

.DESCRIPTION
  Everything runs from a *snapshot* of the source tree and with %APPDATA% redirected, so the real profile,
  the real browsers and the live (possibly half-edited) source tree are never touched.  Phases:

    prepare  robocopy the tree to <soak>\src, write settings.json / subscriptions.json (prepare_appdata.py)
    start    start `python -X utf8 -m cozone --tray` from the snapshot (OG_SUB_INTERVAL_SEC=600) + the sampler
    verify   print the GUI and its children with ExecutablePath / CommandLine (must run from the snapshot)
    crash    wait for a running --worker child, Stop-Process -Force the GUI, check for orphans, restart the GUI
    second   start a second GUI instance: it must exit at once (single-instance guard)
    douyin   one `--cli <douyin profile> --max 2` run (starts the detached --dy-service), record its pid
    dyservice  report whether the signing service is still alive (idle exit after DEFAULT_IDLE = 600 s (v0.7) / 180 s (v0.8+); v0.8 also releases the hidden page 45 s after the last request: 已释放隐藏页面)
    stop     graceful Stop-Process, then -Force if needed; leftover processes; ERROR / Traceback counts
    all      prepare + start, then sleeps and runs crash at -CrashAt min, douyin at -DouyinAt min, stop at -Minutes

  Every phase appends to <soak>\events.log.  Repeat the whole thing with:

    powershell -ExecutionPolicy Bypass -File tests\soak\run_soak.ps1 -Phase all -Minutes 90

.NOTES
  Needs the dev venv at %LOCALAPPDATA%\Temp\og\venv.  Never run this against the real %APPDATA%.
#>
[CmdletBinding()]
param(
    [ValidateSet("prepare", "start", "sampler", "verify", "crash", "second", "douyin", "dyservice", "stop", "all", "status")]
    [string]$Phase = "status",
    [string]$Root = "",
    [string]$Soak = "$env:LOCALAPPDATA\Temp\og\soak",
    [string]$Python = "$env:LOCALAPPDATA\Temp\og\venv\Scripts\python.exe",
    [double]$Minutes = 90,
    [double]$CrashAt = 45,
    [double]$DouyinAt = 85,
    [int]$SampleInterval = 30,
    [int]$SubIntervalSec = 600,
    [switch]$NoSampler,
    # snapshot = `git archive HEAD` instead of the working tree: use it while other people edit the tree, so findings
    # are attributable to one commit.  The OG_SUB_INTERVAL_SEC hook is in the app since v0.7.0 (gui/main_window.py,
    # gui/mw_subscriptions.py from v0.7.1 on); it is patched in only for an older HEAD.
    [switch]$FromHead
)

$ErrorActionPreference = "Stop"
if (-not $Root) { $Root = (Resolve-Path (Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "..\..")).Path }
$Snap = Join-Path $Soak "src"
$AppData = Join-Path $Soak "appdata"
$OgApp = Join-Path $AppData "OmniGrab"
$Logs = Join-Path $Soak "logs"
$Events = Join-Path $Soak "events.log"
$PidFile = Join-Path $Soak "gui.pid"
$SamplerPidFile = Join-Path $Soak "sampler.pid"
$DouyinProfile = "https://www.douyin.com/user/MS4wLjABAAAAQV_pA5lnyzp587JGcMnybVxpK-T0Ogdqeh-QkDAYfUM"

function Log([string]$msg) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss.fff"), $msg
    Write-Host $line
    Add-Content -Path $Events -Value $line -Encoding utf8
}

function Get-SnapshotPackage {
    if (Test-Path -LiteralPath (Join-Path $Snap "cozone\__init__.py") -PathType Leaf) { return "cozone" }
    if (Test-Path -LiteralPath (Join-Path $Snap "omnigrab\__init__.py") -PathType Leaf) { return "omnigrab" }
    throw "No application package found in $Snap"
}

function Set-SoakEnv {
    $script:SourcePackage = Get-SnapshotPackage
    $env:OG_SOAK_PACKAGE = $SourcePackage
    $env:APPDATA = $AppData
    $env:PYTHONPATH = $Snap
    $env:OG_SUB_INTERVAL_SEC = "$SubIntervalSec"
    $env:PYTHONUTF8 = "1"
}

function Start-Detached([string]$CmdLine, [string]$Cwd, [string]$Out, [string]$Err, [string]$Rc = "") {
    # Create the process through WMI (Win32_Process.Create): it becomes a child of WmiPrvSE, outside any Job
    # Object of the calling shell (an automation host that kills its children on exit would otherwise take
    # the GUI down with it).  cmd.exe does the stdout / stderr redirection and writes the exit code to $Rc.
    # Returns the cmd.exe pid; the real process is its child (see Get-ChildPid).
    # (CreateFlags such as CREATE_NO_WINDOW make Create() fail with 21 "invalid parameter"; ShowWindow = 0 is enough)
    $envList = [string[]]([System.Environment]::GetEnvironmentVariables().GetEnumerator() | Where-Object { "$($_.Key)" -match '^[A-Za-z_]' } | ForEach-Object { "$($_.Key)=$($_.Value)" })
    $startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0; EnvironmentVariables = $envList }
    $tail = ""
    if ($Rc) { $tail = " & echo %ERRORLEVEL% > `"$Rc`"" }
    $full = "cmd.exe /d /c `"$CmdLine > `"$Out`" 2> `"$Err`"$tail`""
    $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $full; CurrentDirectory = $Cwd; ProcessStartupInformation = $startup }
    if ($r.ReturnValue -ne 0) { throw "Win32_Process.Create failed: $($r.ReturnValue) for $full" }
    return [int]$r.ProcessId
}

function Get-ChildPid([int]$ParentPid, [string]$Marker, [int]$WaitSec = 10) {
    # The venv's python.exe is a launcher stub that runs the real interpreter as a *child* with the same command
    # line, so follow the chain to the deepest process carrying $Marker (that is the one to sample / kill).
    $deadline = (Get-Date).AddSeconds($WaitSec)
    $found = 0
    while ((Get-Date) -lt $deadline) {
        $c = Get-CimInstance Win32_Process -Filter "ParentProcessId = $ParentPid" | Where-Object { "$($_.CommandLine)".Contains($Marker) } | Select-Object -First 1
        if ($c) { $found = [int]$c.ProcessId; break }
        Start-Sleep -Milliseconds 300
    }
    if (-not $found) { return 0 }
    Start-Sleep -Milliseconds 1500
    for ($i = 0; $i -lt 3; $i++) {
        $deeper = Get-CimInstance Win32_Process -Filter "ParentProcessId = $found" | Where-Object { "$($_.CommandLine)".Contains($Marker) } | Select-Object -First 1
        if (-not $deeper) { break }
        $found = [int]$deeper.ProcessId
    }
    return $found
}

function Wait-PidExit([int]$ProcId, [int]$TimeoutSec) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        if (-not (Get-Process -Id $ProcId -ErrorAction SilentlyContinue)) { return $true }
        Start-Sleep -Milliseconds 500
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
    # the GUI tree + anything else whose command line / exe points into the snapshot or is a --dy-service
    # started from our APPDATA (its pid is in dy_service.json)
    $procs = Get-Procs
    $gp = Get-GuiPid
    $rel = @()
    if ($gp) { $rel += ($procs | Where-Object ProcessId -eq $gp); $rel += Get-Descendants $gp $procs }
    $snapL = $Snap.ToLower()
    foreach ($p in $procs) {
        $cl = "$($p.CommandLine)".ToLower(); $ex = "$($p.ExecutablePath)".ToLower()
        if (($cl.Contains($snapL) -or $ex.Contains($snapL)) -and -not ($rel | Where-Object ProcessId -eq $p.ProcessId)) { $rel += $p }
    }
    $dyFile = Join-Path $OgApp "dy_service.json"
    if (Test-Path $dyFile) {
        try {
            $dy = Get-Content $dyFile -Raw -Encoding UTF8 | ConvertFrom-Json
            $dp = $procs | Where-Object { $_.ProcessId -eq [int]$dy.pid -and "$($_.CommandLine)".Contains("--dy-service") }
            if ($dp -and -not ($rel | Where-Object ProcessId -eq $dp.ProcessId)) { $rel += $dp }
        } catch {}
    }
    return $rel
}

function Show-Related($rel) {
    foreach ($p in $rel) {
        $cl = "$($p.CommandLine)"; if ($cl.Length -gt 110) { $cl = $cl.Substring(0, 110) + "..." }
        Log ("    pid {0,6} ppid {1,6} ws {2,6:N0} MB  {3,-22} exe={4}  cmd={5}" -f $p.ProcessId, $p.ParentProcessId,
            ($p.WorkingSetSize / 1MB), $p.Name, $p.ExecutablePath, $cl)
    }
}

# ------------------------------------------------------------------------------------------------ phases
function Phase-Prepare {
    New-Item -ItemType Directory -Force $Soak, $Snap, $AppData, (Join-Path $Soak "downloads"), $Logs, (Join-Path $Soak "dl_dy") | Out-Null
    $head = (git -C $Root rev-parse --short HEAD 2>$null)
    $dirty = (git -C $Root status --short 2>$null | Measure-Object -Line).Lines
    if ($FromHead) {
        Log "prepare: git archive HEAD ($head) -> $Snap  (working tree has $dirty modified / untracked entries, ignored)"
        if (Test-Path $Snap) { Remove-Item $Snap -Recurse -Force }
        New-Item -ItemType Directory -Force $Snap | Out-Null
        $tar = Join-Path $Soak "head.tar"
        git -C $Root archive --format=tar -o $tar HEAD
        if ($LASTEXITCODE -ne 0) { throw "git archive failed" }
        & tar -xf $tar -C $Snap
        Remove-Item $tar
        foreach ($d in @("tests", "docs")) { if (Test-Path (Join-Path $Snap $d)) { Remove-Item (Join-Path $Snap $d) -Recurse -Force } }
        # the automatic-update tick lives in gui/mw_subscriptions.py since v0.7.1 (gui/main_window.py before); the
        # OG_SUB_INTERVAL_SEC hook is part of the app since v0.7.0 -> only a pre-v0.7.0 HEAD gets it patched in
        $package = Get-SnapshotPackage
        $mw = Join-Path $Snap "$package\gui\main_window.py"
        $mws = Join-Path $Snap "$package\gui\mw_subscriptions.py"
        $src = [IO.File]::ReadAllText($mw)
        $hasHook = $src.Contains("OG_SUB_INTERVAL_SEC") -or ((Test-Path $mws) -and [IO.File]::ReadAllText($mws).Contains("OG_SUB_INTERVAL_SEC"))
        if ($hasHook) { Log "prepare: HEAD already has the OG_SUB_INTERVAL_SEC hook (no patch, snapshot == HEAD)" }
        else {
            $old = "        if now - float(self.s.sub_last_auto_run or 0.0) < hours * 3600:`n"
            $new = "        interval = hours * 3600`n        try:  # soak / test hook: shorten the interval without changing the saved setting`n            interval = float(os.environ.get(`"OG_SUB_INTERVAL_SEC`") or interval)`n        except ValueError:`n            pass`n        if now - float(self.s.sub_last_auto_run or 0.0) < interval:`n"
            if (-not $src.Contains($old)) { throw "cannot patch the OG_SUB_INTERVAL_SEC hook into $mw (pattern not found)" }
            [IO.File]::WriteAllText($mw, $src.Replace($old, $new), (New-Object Text.UTF8Encoding $false))
            if (-not ($src -match "(?m)^import os")) { Log "prepare: !! main_window.py has no 'import os'; the hook needs it" }
            Log "prepare: patched OG_SUB_INTERVAL_SEC hook into $package/gui/main_window.py (the only change vs HEAD)"
        }
        $note = if ($hasHook) { "snapshot = git archive $head (unchanged)" } else { "snapshot = git archive $head + OG_SUB_INTERVAL_SEC hook in gui/main_window.py (see run_soak.ps1 -FromHead)" }
        Set-Content (Join-Path $Soak "snapshot_vs_HEAD.diff") $note -Encoding utf8
    } else {
        Log "prepare: robocopy $Root -> $Snap"
        & robocopy $Root $Snap /E /XD .git __pycache__ tests docs .pytest_cache .ruff_cache /NFL /NDL /NJH /NJS | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "robocopy failed ($LASTEXITCODE)" }
        Log "prepare: snapshot of the working tree at HEAD $head with $dirty modified / untracked entries"
        git -C $Root diff 2>$null | Out-File (Join-Path $Soak "snapshot_vs_HEAD.diff") -Encoding utf8
    }
    Set-SoakEnv
    Push-Location $Snap
    try {
        & $Python -X utf8 (Join-Path $Root "tests\soak\prepare_appdata.py") --out (Join-Path $Soak "downloads") --max-tasks 4 2>&1 | ForEach-Object { Log "prepare: $_" }
        if ($LASTEXITCODE -ne 0) { throw "prepare_appdata.py failed ($LASTEXITCODE)" }
    } finally { Pop-Location }
}

function Phase-Start {
    Set-SoakEnv
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $out = Join-Path $Logs "gui_$stamp.out"; $err = Join-Path $Logs "gui_$stamp.err"
    $wrapper = Start-Detached "`"$Python`" -X utf8 -m $SourcePackage --tray" $Snap $out $err (Join-Path $Logs "gui_$stamp.rc")
    $gp = Get-ChildPid $wrapper "--tray"
    if (-not $gp) { throw "GUI did not appear under wrapper $wrapper" }
    Set-Content -Path $PidFile -Value $gp -Encoding ascii
    Log "start: GUI pid $gp (wrapper cmd $wrapper)  python -X utf8 -m $SourcePackage --tray; cwd=$Snap; APPDATA=$AppData; OG_SUB_INTERVAL_SEC=$SubIntervalSec"
    if (-not $NoSampler) { Phase-Sampler }
    Start-Sleep -Seconds 8
    Phase-Verify
}

function Phase-Sampler {
    if (Get-SamplerAlive) { Log "sampler: already running (pid $(Get-Content $SamplerPidFile -Raw))"; return }
    Set-SoakEnv
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $sout = Join-Path $Logs "sampler_$stamp.out"
    $sw = Start-Detached "`"$Python`" -X utf8 `"$(Join-Path $Root 'tests\soak\sample.py')`" --soak `"$Soak`" --interval $SampleInterval --minutes $Minutes" $Soak $sout (Join-Path $Logs "sampler_$stamp.err")
    $sp = Get-ChildPid $sw "sample.py"
    Set-Content -Path $SamplerPidFile -Value $sp -Encoding ascii
    Log "sampler: pid $sp every $SampleInterval s for $Minutes min -> $Soak\samples.csv / summary.csv"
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
    $bad = $rel | Where-Object { $_.Name -like "python*" -and -not ("$($_.CommandLine)".Contains($Snap) -or "$($_.ExecutablePath)".ToLower().StartsWith($Python.ToLower().Replace("\python.exe", ""))) }
    $live = $rel | Where-Object { "$($_.CommandLine)".Contains($Root) }
    if ($live) { Log "verify: !! a process references the LIVE tree: $($live.CommandLine)" } else { Log "verify: no process references the live tree ($Root)" }
    # python -m cozone finds the package via cwd / PYTHONPATH: confirm by asking the GUI's module path through the same env
    Set-SoakEnv
    Push-Location $Snap
    try { $mod = & $Python -X utf8 -c "import $SourcePackage; print($SourcePackage.__file__)"; Log "verify: import $SourcePackage with the soak env resolves to $mod" } finally { Pop-Location }
}

function Phase-Crash {
    # wait (up to 12 min) for a --worker child of the GUI so the kill happens *during* an automatic update
    $gp = Get-GuiPid
    if (-not $gp) { Log "crash: GUI not running, nothing to kill"; return }
    Log "crash: waiting for a --worker child of GUI $gp (an automatic update in progress) ..."
    $deadline = (Get-Date).AddMinutes(12)
    $workers = @()
    while ((Get-Date) -lt $deadline) {
        $procs = Get-Procs
        $workers = Get-Descendants $gp $procs | Where-Object { "$($_.CommandLine)".Contains("--worker") }
        if ($workers.Count -ge 1) { break }
        Start-Sleep -Seconds 2
    }
    if (-not $workers.Count) { Log "crash: no worker appeared within 12 min; killing anyway" }
    $tasksBefore = Get-Content (Join-Path $OgApp "tasks.json") -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
    $running = @(); try { $running = ($tasksBefore | ConvertFrom-Json) | Where-Object status -eq "running" | ForEach-Object { "$($_.spec.id) $($_.spec.platform)" } } catch {}
    Log "crash: $($workers.Count) worker(s) running: $(($workers | ForEach-Object ProcessId) -join ', '); tasks.json RUNNING before kill: $($running -join '; ')"
    $tree = Get-Descendants $gp (Get-Procs)
    Log "crash: GUI tree before kill ($($tree.Count) descendants):"; Show-Related $tree
    $t0 = Get-Date
    Stop-Process -Id $gp -Force
    Log "crash: Stop-Process -Force GUI $gp issued"
    $orphans = @()
    for ($i = 0; $i -lt 10; $i++) {
        Start-Sleep -Seconds 1
        $alive = @()
        foreach ($p in $tree) { if (Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue) { $alive += $p } }
        Log ("crash: t+{0}s: {1} of {2} former descendants still alive" -f ($i + 1), $alive.Count, $tree.Count)
        $orphans = $alive
        if (-not $alive.Count) { break }
    }
    if ($orphans.Count) { Log "crash: !! ORPHANS after 10 s:"; Show-Related $orphans } else { Log "crash: OK - no --worker / child survived the GUI kill (Job Object kill-on-close held)" }
    $tasksAfter = Get-Content (Join-Path $OgApp "tasks.json") -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
    try {
        $st = ($tasksAfter | ConvertFrom-Json) | Group-Object status | ForEach-Object { "$($_.Name)=$($_.Count)" }
        Log "crash: tasks.json on disk after kill (last autosave): $($st -join ', ')"
    } catch { Log "crash: tasks.json unreadable after kill: $_" }
    Copy-Item (Join-Path $OgApp "tasks.json") (Join-Path $Soak "tasks_after_crash.json") -ErrorAction SilentlyContinue
    Log "crash: restarting the GUI"
    Phase-Start
    Start-Sleep -Seconds 10
    try {
        $st2 = (Get-Content (Join-Path $OgApp "tasks.json") -Raw -Encoding UTF8 | ConvertFrom-Json)
        $g = $st2 | Group-Object status | ForEach-Object { "$($_.Name)=$($_.Count)" }
        Log "crash: tasks.json 10 s after restart: $($g -join ', ')"
        foreach ($t in $st2 | Where-Object { $running -contains "$($_.spec.id) $($_.spec.platform)" }) {
            Log "crash:   formerly RUNNING task $($t.spec.id) [$($t.spec.platform)] -> status=$($t.status) msg='$($t.message)'"
        }
    } catch { Log "crash: cannot read tasks.json after restart: $_" }
    $s = Get-Content (Join-Path $OgApp "settings.json") -Raw -Encoding UTF8 | ConvertFrom-Json
    $next = [DateTimeOffset]::FromUnixTimeSeconds([long]$s.sub_last_auto_run).AddSeconds($SubIntervalSec).ToLocalTime().ToString("HH:mm:ss")
    Log "crash: settings.sub_last_auto_run=$($s.sub_last_auto_run) -> next automatic update expected at ~$next (timer resumes from the saved value)"
}

function Phase-Second {
    Set-SoakEnv
    $gp = Get-GuiPid
    Log "second: starting a second GUI instance while GUI $gp runs (must exit at once)"
    $out = Join-Path $Logs "second_instance.out"; $rc = Join-Path $Logs "second_instance.rc"
    Remove-Item $rc -ErrorAction SilentlyContinue
    $t0 = Get-Date
    $w = Start-Detached "`"$Python`" -X utf8 -m $SourcePackage --tray" $Snap $out (Join-Path $Logs "second_instance.err") $rc
    $exited = Wait-PidExit $w 15
    $dt = ((Get-Date) - $t0).TotalSeconds
    $code = if (Test-Path $rc) { (Get-Content $rc -Raw).Trim() } else { "?" }
    if ($exited) { Log ("second: OK - second instance (wrapper {0}) exited with code {1} after {2:N1} s" -f $w, $code, $dt) }
    else { Log "second: !! second instance wrapper $w still alive after 15 s - killing its tree"; & taskkill /T /F /PID $w | Out-Null }
    # real interpreters only: the cmd.exe wrapper and the venv launcher stub carry the same command line
    $n = (Get-Procs | Where-Object { $_.Name -like "python*" -and "$($_.CommandLine)".Contains("--tray") -and "$($_.CommandLine)".Contains($SourcePackage) -and -not "$($_.ExecutablePath)".ToLower().Contains("env\") }).Count
    Log "second: --tray GUI interpreters now: $n (expected 1; launcher stubs / cmd wrappers not counted)"
}

function Phase-Douyin {
    Set-SoakEnv
    $out = Join-Path $Logs "douyin_cli.out"; $err = Join-Path $Logs "douyin_cli.err"; $rc = Join-Path $Logs "douyin_cli.rc"
    Remove-Item $rc -ErrorAction SilentlyContinue
    Log "douyin: python -m $SourcePackage --cli <douyin profile> --out $Soak\dl_dy --max 2  (starts the --dy-service)"
    $t0 = Get-Date
    $w = Start-Detached "`"$Python`" -X utf8 -m $SourcePackage --cli $DouyinProfile --out `"$(Join-Path $Soak 'dl_dy')`" --max 2" $Snap $out $err $rc
    $exited = Wait-PidExit $w 240
    $code = if (Test-Path $rc) { (Get-Content $rc -Raw).Trim() } else { "?" }
    if ($exited) { Log "douyin: --cli exited with code $code after $([int]((Get-Date) - $t0).TotalSeconds) s" } else { Log "douyin: !! --cli still running after 240 s" }
    Get-Content $err -Tail 12 -ErrorAction SilentlyContinue | ForEach-Object { Log "douyin:   $_" }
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
            $tree = Get-Descendants ([int]$dy.pid) (Get-Procs)
            Log "dyservice: service tree: $($tree.Count) descendant(s) (QtWebEngineProcess expected)"; Show-Related $tree
        }
    } else {
        Log "dyservice: no dy_service.json (service not running / exited and cleaned up)"
    }
    $strays = Get-Procs | Where-Object { "$($_.CommandLine)".Contains("--dy-service") }
    Log "dyservice: --dy-service processes on the machine: $($strays.Count)"
    Show-Related $strays
}

function Phase-Stop {
    $gp = Get-GuiPid
    if ($gp) {
        $tree = Get-Descendants $gp (Get-Procs)
        Log "stop: GUI $gp with $($tree.Count) descendant(s)"
        $p = Get-Process -Id $gp
        # 1) WM_CLOSE to the main window (a tray-hidden window has no MainWindowHandle -> returns False;
        #    with minimize_to_tray the window would only hide anyway)
        $wm = $false
        try { $wm = $p.CloseMainWindow() } catch { Log "stop: CloseMainWindow raised: $_" }
        Log "stop: CloseMainWindow() -> $wm (MainWindowHandle=$($p.MainWindowHandle))"
        $exited = $false
        if ($wm) { $exited = Wait-PidExit $gp 15; Log "stop: exited after WM_CLOSE: $exited" }
        # 2) Stop-Process without -Force (PowerShell still uses TerminateProcess; -Force only skips the prompt
        #    for other users' processes, so for our own process both are a hard kill)
        if (-not $exited) {
            try { Stop-Process -Id $gp -ErrorAction Stop } catch { Log "stop: Stop-Process (no -Force) raised: $_" }
            $exited = Wait-PidExit $gp 20
            if ($exited) { Log "stop: GUI gone after Stop-Process (no -Force)" }
        }
        if (-not $exited) {
            Log "stop: GUI still alive 20 s after Stop-Process -> Stop-Process -Force"
            Stop-Process -Id $gp -Force; Wait-PidExit $gp 10 | Out-Null
            Log "stop: GUI killed with -Force"
        }
        Start-Sleep -Seconds 5
        $left = @(); foreach ($t in $tree) { if (Get-Process -Id $t.ProcessId -ErrorAction SilentlyContinue) { $left += $t } }
        if ($left.Count) { Log "stop: !! $($left.Count) former descendant(s) still alive:"; Show-Related $left } else { Log "stop: no former descendant survived" }
    } else { Log "stop: GUI not running" }
    $rel = Get-Related
    $strays = Get-Procs | Where-Object { $c = "$($_.CommandLine)"; ($c.Contains("--worker") -or $c.Contains("--dy-service") -or $_.Name -like "QtWebEngine*") -and ($rel | Where-Object ProcessId -eq $_.ProcessId) }
    Log "stop: leftover OmniGrab-related processes: $($rel.Count) (workers / dy-service / QtWebEngine among them: $($strays.Count))"
    Show-Related $rel
    # log sweep
    $logdir = Join-Path $OgApp "logs"
    foreach ($f in @("app.log", "scheduler.log")) {
        $fp = Join-Path $logdir $f
        if (Test-Path $fp) {
            $n = (Get-Content $fp | Measure-Object -Line).Lines
            $e = (Select-String -Path $fp -Pattern "ERROR|Traceback" -AllMatches | Measure-Object).Count
            Log "stop: $f  lines=$n  ERROR/Traceback lines=$e  size=$((Get-Item $fp).Length) B"
        } else { Log "stop: $f does not exist" }
    }
    $taskLogs = Get-ChildItem $logdir -Recurse -File -Include *.log | Where-Object { $_.Directory.Name -match '^\d{4}-\d{2}-\d{2}$' }
    $errLines = 0; $tb = 0
    foreach ($f in $taskLogs) { $errLines += (Select-String -Path $f.FullName -Pattern "\[error\]" | Measure-Object).Count; $tb += (Select-String -Path $f.FullName -Pattern "Traceback" | Measure-Object).Count }
    Log "stop: per-task logs: $($taskLogs.Count) files, [error] lines=$errLines, Traceback lines=$tb"
    if (Get-SamplerAlive) { $sp = [int](Get-Content $SamplerPidFile -Raw).Trim(); & taskkill /T /F /PID $sp | Out-Null; Log "stop: sampler $sp stopped" }
}

function Phase-Status {
    $gp = Get-GuiPid
    Log "status: GUI pid=$gp sampler alive=$(Get-SamplerAlive)"
    Show-Related (Get-Related)
    $s = Get-Content (Join-Path $Soak "summary.csv") -Tail 1 -ErrorAction SilentlyContinue
    if ($s) { Log "status: last sample: $s" }
}

# ------------------------------------------------------------------------------------------------ main
New-Item -ItemType Directory -Force $Soak, $Logs | Out-Null
switch ($Phase) {
    "prepare" { Phase-Prepare }
    "start" { Phase-Start }
    "sampler" { Phase-Sampler }
    "verify" { Phase-Verify }
    "crash" { Phase-Crash }
    "second" { Phase-Second }
    "douyin" { Phase-Douyin }
    "dyservice" { Phase-DyService }
    "stop" { Phase-Stop }
    "status" { Phase-Status }
    "all" {
        Phase-Prepare
        $t0 = Get-Date
        Phase-Start
        while (((Get-Date) - $t0).TotalMinutes -lt $CrashAt) { Start-Sleep -Seconds 30 }
        Phase-Crash
        Phase-Second
        while (((Get-Date) - $t0).TotalMinutes -lt $DouyinAt) { Start-Sleep -Seconds 30 }
        Phase-Douyin
        while (((Get-Date) - $t0).TotalMinutes -lt $Minutes) { Start-Sleep -Seconds 30 }
        Phase-DyService
        Phase-Stop
    }
}
