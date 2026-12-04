"""Soak-test sampler: every N seconds record the OmniGrab GUI process and all its descendants.

No third-party modules (psutil is not in the venv): the process table comes from one
``Get-CimInstance Win32_Process`` call per sample (Name, ParentProcessId, CommandLine, ExecutablePath,
WorkingSetSize, PageFileUsage (~ private bytes, KB), HandleCount, ThreadCount, User/KernelModeTime).

    python -X utf8 tests\\soak\\sample.py --soak <soak dir> --interval 30 --minutes 90

Reads ``<soak>\\gui.pid`` on every sample (run_soak.ps1 rewrites it after a restart) and
``<soak>\\appdata\\OmniGrab\\dy_service.json`` (pid of the detached Douyin signing service).
Writes two CSV files:

* ``samples.csv``  one row per related process per sample
* ``summary.csv``  one row per sample: process counts, GUI metrics, appdata file sizes, download counts
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import time
from pathlib import Path

PS_QUERY = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
    "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,ExecutablePath,CommandLine,"
    "WorkingSetSize,PageFileUsage,HandleCount,ThreadCount,UserModeTime,KernelModeTime,CreationDate "
    "| ConvertTo-Json -Compress -Depth 2"
)

SAMPLE_COLS = ["ts", "elapsed_s", "pid", "ppid", "role", "name", "ws_mb", "private_mb", "handles", "threads",
               "cpu_s", "age_s", "from_snapshot", "cmd"]
SUMMARY_COLS = ["ts", "elapsed_s", "n_related", "n_workers", "n_webengine", "n_dyservice", "n_ffmpeg", "n_other",
                "gui_pid", "gui_ws_mb", "gui_private_mb", "gui_handles", "gui_threads", "gui_cpu_s",
                "workers_ws_mb", "tasks_json_b", "tasks_total", "tasks_queued", "tasks_running", "tasks_done",
                "tasks_failed", "tasks_other", "library_db_b", "library_wal_b", "logs_total_b", "logs_files",
                "app_log_b", "sched_log_b", "health_json_b", "subs_json_b", "settings_json_b", "dl_files",
                "dl_bytes", "part_files", "partjson_files", "dy_service_pid", "dy_service_alive",
                # soak 2 additions (empty in older CSVs)
                "archive_b", "archive_lines", "tasks_paused", "tasks_interrupted", "dy_tree_ws_mb",
                # soak 3 additions: app.log rotation (app.log + app.log.1..3), free space on the download drive,
                # GUI private bytes from the process's own counter (PageFileUsage = commit charge, KB)
                "app_log_files", "app_logs_total_b", "disk_free_gb", "n_cli"]


def ps_processes() -> list[dict]:
    out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", PS_QUERY],
                         capture_output=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    text = out.stdout.decode("utf-8", "replace").strip()
    if not text:
        return []
    data = json.loads(text)
    return data if isinstance(data, list) else [data]


def cim_date_to_epoch(s: str | None) -> float | None:
    # ConvertTo-Json renders CreationDate as "/Date(1762000000000)/"
    if not s:
        return None
    try:
        if s.startswith("/Date("):
            return int(s[6:s.index(")")]) / 1000.0
    except ValueError:
        pass
    return None


SOURCE_PACKAGES = ("cozone", "omnigrab")
EXE_NAMES = ("python", *SOURCE_PACKAGES)     # process names that can be the GUI / worker / cli (source run or frozen build)


def is_app_proc(name: str) -> bool:
    n = (name or "").lower()
    return any(n.startswith(x) for x in EXE_NAMES)


def role_of(name: str, cmd: str) -> str:
    n = (name or "").lower()
    c = cmd or ""
    cl = c.lower()
    if n.startswith("qtwebengine"):
        return "webengine"
    if n.startswith("ffmpeg"):
        return "ffmpeg"
    if n in ("taskkill.exe", "conhost.exe"):
        return n[:-4]
    if "--worker" in c:
        return "worker"
    if "--dy-service" in c:
        return "dyservice"
    if "--cli" in c:
        return "cli"
    if any(package in cl and ("--tray" in cl or f"-m {package}" in cl) for package in SOURCE_PACKAGES):
        return "gui"
    if any(package in cl for package in SOURCE_PACKAGES) and ("--quit" in cl or "--selfcheck" in cl):
        return "cli"
    if n.startswith(SOURCE_PACKAGES) and not cl.strip().endswith(tuple(p + ".exe" for p in SOURCE_PACKAGES)) and "--" not in cl:
        return "gui"           # plain double-click start without flags
    return "other"


def read_int(path: Path) -> int | None:
    try:
        return int(path.read_text("utf-8").strip())
    except (OSError, ValueError):
        return None


def size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def tree_stats(root: Path) -> tuple[int, int, int, int]:
    files = total = part = partjson = 0
    if not root.exists():
        return 0, 0, 0, 0
    for dp, _dn, fn in os.walk(root):
        for f in fn:
            files += 1
            if f.endswith(".part.json"):
                partjson += 1
            elif f.endswith(".part"):
                part += 1
            try:
                total += (Path(dp) / f).stat().st_size
            except OSError:
                pass
    return files, total, part, partjson


def logs_stats(root: Path) -> tuple[int, int]:
    n = total = 0
    if not root.exists():
        return 0, 0
    for dp, _dn, fn in os.walk(root):
        for f in fn:
            n += 1
            try:
                total += (Path(dp) / f).stat().st_size
            except OSError:
                pass
    return n, total


def disk_free_gb(path: Path) -> float | str:
    import shutil
    p = path if path.exists() else path.anchor or path
    try:
        return round(shutil.disk_usage(str(p)).free / 1e9, 2)
    except OSError:
        return ""


def count_lines(path: Path) -> int:
    try:
        with open(path, "rb") as fh:
            return sum(1 for ln in fh if ln.strip())
    except OSError:
        return 0


def task_counts(path: Path) -> dict:
    out = {"tasks_total": 0, "tasks_queued": 0, "tasks_running": 0, "tasks_done": 0, "tasks_failed": 0, "tasks_other": 0,
           "tasks_paused": 0, "tasks_interrupted": 0}
    try:
        data = json.loads(path.read_text("utf-8-sig"))
    except (OSError, ValueError):
        return out
    if not isinstance(data, list):
        return out
    out["tasks_total"] = len(data)
    for d in data:
        st = (d.get("status") if isinstance(d, dict) else "") or ""
        if st == "queued":
            out["tasks_queued"] += 1
        elif st == "running":
            out["tasks_running"] += 1
        elif st == "done":
            out["tasks_done"] += 1
        elif st == "failed":
            out["tasks_failed"] += 1
        elif st == "paused":
            out["tasks_paused"] += 1
        else:
            out["tasks_other"] += 1
        if isinstance(d, dict) and d.get("interrupted"):
            out["tasks_interrupted"] += 1
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--soak", required=True)
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--minutes", type=float, default=90.0)
    ap.add_argument("--snapshot", default=None, help="snapshot / dist dir (default <soak>\\src); flags processes running from it")
    ap.add_argument("--exe-name", default=None, help="frozen build: process name of the GUI (e.g. OmniGrab.exe)")
    a = ap.parse_args()
    if a.exe_name:
        global EXE_NAMES
        EXE_NAMES = tuple(sorted(set(EXE_NAMES) | {a.exe_name.lower().replace(".exe", "")}))

    soak = Path(a.soak)
    snap = Path(a.snapshot) if a.snapshot else soak / "src"
    snap_l = str(snap).lower()
    appdata = soak / "appdata" / "OmniGrab"
    downloads = soak / "downloads"
    samples_f = soak / "samples.csv"
    summary_f = soak / "summary.csv"
    new = not samples_f.exists()
    fs = open(samples_f, "a", newline="", encoding="utf-8")
    fsum = open(summary_f, "a", newline="", encoding="utf-8")
    ws = csv.DictWriter(fs, fieldnames=SAMPLE_COLS)
    wsum = csv.DictWriter(fsum, fieldnames=SUMMARY_COLS)
    if new:
        ws.writeheader()
        wsum.writeheader()
    t0 = time.time()
    deadline = t0 + a.minutes * 60
    n = 0
    while True:
        t_s = time.time()
        try:
            procs = ps_processes()
        except Exception as e:  # noqa: BLE001
            print(f"[sample] process query failed: {e}", file=sys.stderr)
            procs = []
        by_pid = {int(p["ProcessId"]): p for p in procs if p.get("ProcessId") is not None}
        children: dict[int, list[int]] = {}
        for pid, p in by_pid.items():
            children.setdefault(int(p.get("ParentProcessId") or 0), []).append(pid)

        gui_pid = read_int(soak / "gui.pid")
        related: set[int] = set()
        if gui_pid and gui_pid in by_pid:
            stack = [gui_pid]
            while stack:
                cur = stack.pop()
                if cur in related:
                    continue
                related.add(cur)
                stack.extend(children.get(cur, []))
        # anything else that visibly runs from the snapshot (detached dy-service, the --cli run, strays)
        for pid, p in by_pid.items():
            cmd = (p.get("CommandLine") or "")
            exe = (p.get("ExecutablePath") or "")
            if snap_l in cmd.lower() or snap_l in exe.lower():
                related.add(pid)
        dy_pid = None
        dy_alive = 0
        try:
            dy_pid = int(json.loads((appdata / "dy_service.json").read_text("utf-8")).get("pid") or 0) or None
        except (OSError, ValueError, AttributeError):
            pass
        if dy_pid and dy_pid in by_pid and "--dy-service" in (by_pid[dy_pid].get("CommandLine") or ""):
            dy_alive = 1
            stack = [dy_pid]                      # the service + its QtWebEngineProcess children
            while stack:
                cur = stack.pop()
                if cur in related:
                    continue
                related.add(cur)
                stack.extend(children.get(cur, []))
        # also catch a dy-service whose state file is gone but which still runs with our APPDATA: it is a child of
        # a worker (or orphaned) -> the descendant walk / snapshot path covers the first, nothing covers the second
        # except its command line, so flag every --dy-service from our venv when our appdata is referenced
        for pid, p in by_pid.items():
            cmd = p.get("CommandLine") or ""
            if "--dy-service" in cmd and pid not in related and int(p.get("ParentProcessId") or 0) in related:
                related.add(pid)

        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_s))
        elapsed = round(t_s - t0, 1)
        counts = {"worker": 0, "webengine": 0, "dyservice": 0, "ffmpeg": 0, "other": 0, "cli": 0}
        gui_row = None
        workers_ws = 0.0
        dy_tree_ws = 0.0
        # the venv's python.exe is a launcher stub whose child is the real interpreter (same command line):
        # the "GUI process" we measure is the --tray process with the largest working set
        gui_candidates = [pid for pid in related
                          if "--tray" in (by_pid[pid].get("CommandLine") or "") and is_app_proc(by_pid[pid].get("Name") or "")]
        real_gui = max(gui_candidates, key=lambda i: by_pid[i].get("WorkingSetSize") or 0) if gui_candidates else gui_pid
        for pid in sorted(related):
            p = by_pid[pid]
            cmd = p.get("CommandLine") or ""
            role = role_of(p.get("Name") or "", cmd)
            if pid == gui_pid or pid == real_gui:
                role = "gui"
            elif role == "gui":
                role = "gui-launcher"
            if role in counts:
                counts[role] += 1
            elif role != "gui":
                counts["other"] += 1
            created = cim_date_to_epoch(p.get("CreationDate"))
            ws_mb = round((p.get("WorkingSetSize") or 0) / 1048576, 1)
            row = {
                "ts": ts, "elapsed_s": elapsed, "pid": pid, "ppid": p.get("ParentProcessId"), "role": role,
                "name": p.get("Name"), "ws_mb": ws_mb,
                "private_mb": round((p.get("PageFileUsage") or 0) / 1024, 1),
                "handles": p.get("HandleCount"), "threads": p.get("ThreadCount"),
                "cpu_s": round(((p.get("UserModeTime") or 0) + (p.get("KernelModeTime") or 0)) / 1e7, 1),
                "age_s": round(t_s - created, 0) if created else "",
                "from_snapshot": int(snap_l in cmd.lower() or snap_l in (p.get("ExecutablePath") or "").lower()),
                "cmd": cmd.replace("\n", " ")[:160],
            }
            ws.writerow(row)
            if pid == real_gui:
                gui_row = row
            if role == "worker":
                workers_ws += ws_mb
            if role in ("dyservice", "webengine"):
                dy_tree_ws += ws_mb
        fs.flush()

        logs_dir = appdata / "logs"
        n_logs, logs_b = logs_stats(logs_dir)
        dl_files, dl_bytes, part, partjson = tree_stats(downloads)
        tc = task_counts(appdata / "tasks.json")
        app_logs = sorted(logs_dir.glob("app.log*")) if logs_dir.exists() else []
        summ = {
            "ts": ts, "elapsed_s": elapsed, "n_related": len(related), "n_workers": counts["worker"],
            "n_webengine": counts["webengine"], "n_dyservice": counts["dyservice"], "n_ffmpeg": counts["ffmpeg"],
            "n_other": counts["other"], "gui_pid": real_gui if gui_row else "",
            "gui_ws_mb": gui_row["ws_mb"] if gui_row else "", "gui_private_mb": gui_row["private_mb"] if gui_row else "",
            "gui_handles": gui_row["handles"] if gui_row else "", "gui_threads": gui_row["threads"] if gui_row else "",
            "gui_cpu_s": gui_row["cpu_s"] if gui_row else "", "workers_ws_mb": round(workers_ws, 1),
            "tasks_json_b": size(appdata / "tasks.json"), **tc,
            "library_db_b": size(appdata / "library.db"), "library_wal_b": size(appdata / "library.db-wal"),
            "logs_total_b": logs_b, "logs_files": n_logs, "app_log_b": size(logs_dir / "app.log"),
            "sched_log_b": size(logs_dir / "scheduler.log"), "health_json_b": size(appdata / "health.json"),
            "subs_json_b": size(appdata / "subscriptions.json"), "settings_json_b": size(appdata / "settings.json"),
            "dl_files": dl_files, "dl_bytes": dl_bytes, "part_files": part, "partjson_files": partjson,
            "dy_service_pid": dy_pid or "", "dy_service_alive": dy_alive,
            "archive_b": size(appdata / "tasks_archive.jsonl"), "archive_lines": count_lines(appdata / "tasks_archive.jsonl"),
            "dy_tree_ws_mb": round(dy_tree_ws, 1),
            "app_log_files": len(app_logs), "app_logs_total_b": sum(size(x) for x in app_logs),
            "disk_free_gb": disk_free_gb(downloads), "n_cli": counts["cli"],
        }
        wsum.writerow(summ)
        fsum.flush()
        n += 1
        print(f"[{ts}] +{elapsed:>6.0f}s related={len(related)} workers={counts['worker']} webengine={counts['webengine']} "
              f"gui_ws={summ['gui_ws_mb']}MB handles={summ['gui_handles']} tasks={tc['tasks_total']} "
              f"archive={summ['archive_lines']} dl_files={dl_files} part={part}", flush=True)
        if time.time() >= deadline:
            break
        time.sleep(max(0.0, a.interval - (time.time() - t_s)))
    fs.close()
    fsum.close()
    print(f"[sample] done: {n} samples")
    return 0


if __name__ == "__main__":
    sys.exit(main())
