"""Memory probe for the shared Douyin signing service (``cozone/engines/dy_service.py``).

Not a pytest test (not named ``test_*``): run it by hand, it needs the network and QtWebEngine.

What it does (the same client calls ``douyin_engine`` makes for a public profile, anonymous only):

1. starts ``python -m cozone --dy-service`` from this source tree with ``APPDATA`` redirected to
   ``%LOCALAPPDATA%\\Temp\\og\\dymem\\appdata`` (never the real one; never a frozen soak copy),
2. ``open(<profile page>)`` + one signed ``/aweme/v1/web/aweme/post/`` page (``get_json``),
3. page-driven listing ``list_begin / list_next`` until ``--scroll-target`` works (or the
   anonymous login wall at ~44), then ``list_end``,
4. samples the service's process tree (the interpreter, its ``QtWebEngineProcess`` children and,
   in a source run, the venv launcher stub) every ``--interval`` s for ``--idle`` s of idle:
   private bytes (commit charge) and working set, summed over the tree,
5. optionally (``--restart``) stops the service and measures a cold restart + ``open`` again
   (= what the next task pays after an idle exit),
6. stops the service it started (``dy_service.stop_service()`` with the same APPDATA).

Variants are selected with ``--env K=V`` (e.g. ``--env QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu"``,
``--env OG_DY_RELEASE=0``), so one script measures every idea in docs/dy_service_memory.md.

    $env:PYTHONPATH = "<root>"
    & $py -X utf8 tests\\tools\\dy_mem_probe.py --label baseline --json-out <file>
    & $py -X utf8 tests\\tools\\dy_mem_probe.py --table <file>          # Markdown table of all runs

Only processes descended from the service this script started are measured or stopped.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASE = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or ".") / "Temp" / "og" / "dymem"

# ====================================================================== process tree (Win32, no psutil)
TH32CS_SNAPPROCESS = 0x2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]


class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t), ("PrivateUsage", ctypes.c_size_t)]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_psapi = ctypes.WinDLL("psapi", use_last_error=True)
_k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
_k32.OpenProcess.restype = wt.HANDLE


def _snapshot() -> dict[int, tuple[int, str]]:
    """pid -> (ppid, exe name)"""
    out: dict[int, tuple[int, str]] = {}
    h = _k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not h or h == wt.HANDLE(-1).value:
        return out
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        ok = _k32.Process32FirstW(h, ctypes.byref(e))
        while ok:
            out[int(e.th32ProcessID)] = (int(e.th32ParentProcessID), e.szExeFile)
            ok = _k32.Process32NextW(h, ctypes.byref(e))
    finally:
        _k32.CloseHandle(h)
    return out


def _proc_info(pid: int):
    """(creation time as FILETIME int, private bytes, working set) or None."""
    h = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        h = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        c, x, k, u = wt.FILETIME(), wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
        if not _k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(x), ctypes.byref(k), ctypes.byref(u)):
            return None
        created = (c.dwHighDateTime << 32) | c.dwLowDateTime
        m = PROCESS_MEMORY_COUNTERS_EX()
        m.cb = ctypes.sizeof(m)
        if not _psapi.GetProcessMemoryInfo(h, ctypes.byref(m), m.cb):
            return created, 0, 0
        return created, int(m.PrivateUsage), int(m.WorkingSetSize)
    finally:
        _k32.CloseHandle(h)


def tree(root: int) -> list[dict]:
    """``root`` and every live descendant (a child must be younger than its parent, so a
    recycled ppid never pulls an unrelated process in)."""
    snap = _snapshot()
    info = {root: _proc_info(root)}
    if info[root] is None:
        return []
    out, todo = [], [root]
    while todo:
        pid = todo.pop()
        inf = info.get(pid) or _proc_info(pid)
        if inf is None:
            continue
        out.append({"pid": pid, "name": snap.get(pid, (0, "?"))[1], "private": inf[1], "ws": inf[2]})
        for cpid, (ppid, _name) in snap.items():
            if ppid == pid and cpid != pid:
                ci = _proc_info(cpid)
                if ci is not None and ci[0] >= inf[0]:
                    info[cpid] = ci
                    todo.append(cpid)
    return out


def mb(n: float) -> float:
    return round(n / (1024 * 1024), 1)


# ====================================================================== probe
def _start_service(env: dict, py: str) -> subprocess.Popen:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen([py, "-X", "utf8", "-m", "cozone", "--dy-service"], cwd=str(ROOT), env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=flags)


def _wait_live(ds, proc: subprocess.Popen, timeout: float = 60.0) -> dict:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        st = ds.live_state()
        if st:
            return st
        if proc.poll() is not None:
            raise RuntimeError(f"service exited with code {proc.returncode}")
        time.sleep(0.1)
    raise RuntimeError("service did not come up")


def _sample(root: int, seconds: float, interval: float, log) -> list[dict]:
    rows = []
    t0 = time.monotonic()
    while True:
        procs = tree(root)
        t = round(time.monotonic() - t0, 1)
        rows.append({"t": t, "n": len(procs), "private": sum(p["private"] for p in procs),
                     "ws": sum(p["ws"] for p in procs), "procs": procs})
        log(f"  idle t={t:5.1f}s procs={len(procs)} private={mb(rows[-1]['private']):7.1f} MB "
            f"ws={mb(rows[-1]['ws']):7.1f} MB")
        if not procs or time.monotonic() - t0 >= seconds:
            break
        time.sleep(max(0.0, interval - ((time.monotonic() - t0) % interval)))
    return rows


def run_probe(a) -> dict:
    base = Path(a.base)
    appdata = base / "appdata"
    appdata.mkdir(parents=True, exist_ok=True)
    os.environ["APPDATA"] = str(appdata)          # before cozone.core.settings is used
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from cozone.core.probe_urls import PROBE_PROFILE
    from cozone.engines import dy_service as ds

    def log(m):
        print(m, flush=True)

    if ds.live_state():
        log("a service is already running for this APPDATA: stopping it first")
        ds.stop_service()
        time.sleep(1.0)

    env = dict(os.environ, APPDATA=str(appdata), PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8",
               OG_DY_IDLE=str(a.service_idle))
    for kv in a.env or []:
        k, _, v = kv.partition("=")
        env[k] = v
    url = a.url or PROBE_PROFILE["douyin"]
    sec_uid = url.rstrip("/").rsplit("/", 1)[-1].split("?")[0]
    res: dict = {"label": a.label, "env": a.env or [], "url": url, "started_at": time.strftime("%Y-%m-%d %H:%M:%S")}

    t0 = time.monotonic()
    proc = _start_service(env, a.python)
    st = _wait_live(ds, proc)
    res["t_live"] = round(time.monotonic() - t0, 2)
    root = proc.pid                                    # source run: venv launcher stub -> interpreter
    log(f"[{a.label}] service live after {res['t_live']} s (launcher pid {root}, service pid {st['pid']})")
    try:
        cl = ds.DyServiceClient(st, log=log)
        t1 = time.monotonic()
        cl.open(f"https://www.douyin.com/user/{sec_uid}")
        res["t_open"] = round(time.monotonic() - t1, 2)
        res["t_ready"] = round(time.monotonic() - t0, 2)
        t1 = time.monotonic()
        cursor, api_ids, pages = "0", set(), 0
        while pages < 6:          # signed API pages like douyin_engine._profile (anonymous: ~44 then empty)
            d = cl.get_json("/aweme/v1/web/aweme/post/", {
                "sec_user_id": sec_uid, "max_cursor": cursor, "locate_query": "false",
                "show_live_replay_strategy": "1", "need_time_list": "1" if cursor == "0" else "0",
                "time_list_query": "0", "whale_cut_token": "", "cut_version": "1",
                "count": "18", "publish_video_strategy_type": "2", "from_user_page": "1"})
            pages += 1
            items = (d or {}).get("aweme_list") or []
            api_ids |= {str(x.get("aweme_id")) for x in items}
            if not items or len(api_ids) >= a.scroll_target or not d.get("has_more") or not d.get("max_cursor"):
                break
            cursor = str(d.get("max_cursor"))
            time.sleep(0.5)
        res["t_api"] = round(time.monotonic() - t1, 2)
        res["api_items"] = len(api_ids)
        res["api_pages"] = pages
        log(f"  open {res['t_open']} s, signed API {res['api_items']} items / {pages} pages in {res['t_api']} s")
        res["after_api"] = {"private": sum(p["private"] for p in tree(root)), "ws": sum(p["ws"] for p in tree(root))}

        seen: set[str] = set()
        t1 = time.monotonic()
        batches = 0
        wall = False
        try:
            b = cl.list_begin(f"https://www.douyin.com/user/{sec_uid}", "user")
            while True:
                batches += 1
                for aw in b.get("items") or []:
                    seen.add(str(aw.get("aweme_id")))
                wall = wall or bool(b.get("login_wall"))
                log(f"  scroll batch {batches}: +{len(b.get('items') or [])} -> {len(seen)} "
                    f"(has_more={b.get('has_more')}, wall={b.get('login_wall')})")
                if len(seen) >= a.scroll_target or not b.get("has_more") or b.get("login_wall") or batches > 12:
                    break
                b = cl.list_next()
        finally:
            cl.list_end()
        res["t_scroll"] = round(time.monotonic() - t1, 2)
        res["scroll_items"] = len(seen)
        res["scroll_wall"] = wall
        procs = tree(root)
        res["after_scroll"] = {"private": sum(p["private"] for p in procs), "ws": sum(p["ws"] for p in procs)}
        log(f"  scroll {len(seen)} items in {res['t_scroll']} s; tree now private "
            f"{mb(res['after_scroll']['private'])} MB, ws {mb(res['after_scroll']['ws'])} MB")
        cl.close()

        rows = _sample(root, a.idle, a.interval, log)
        res["samples"] = [{k: r[k] for k in ("t", "n", "private", "ws")} for r in rows]
        res["last_procs"] = [{k: p[k] for k in ("pid", "name", "private", "ws")} for p in rows[-1]["procs"]]
        tail = [r for r in rows if r["t"] >= a.idle / 2] or rows
        res["idle_private_avg"] = sum(r["private"] for r in tail) / len(tail)
        res["idle_ws_avg"] = sum(r["ws"] for r in tail) / len(tail)
        res["idle_private_max"] = max(r["private"] for r in rows)
        res["idle_ws_max"] = max(r["ws"] for r in rows)
        res["idle_private_last"] = rows[-1]["private"]
        res["idle_ws_last"] = rows[-1]["ws"]
        res["service_alive_after_idle"] = proc.poll() is None
        info = ds.ping(st["port"], st["token"]) or {}
        res["released"] = info.get("n_released")

        if a.after_release:
            # one more signed request after the idle phase (the browser may have been released)
            cl = ds.DyServiceClient(ds.live_state() or st, log=log)
            t1 = time.monotonic()
            cl.open(f"https://www.douyin.com/user/{sec_uid}")
            d = cl.get_json("/aweme/v1/web/aweme/post/", {
                "sec_user_id": sec_uid, "max_cursor": "0", "count": "18", "publish_video_strategy_type": "2",
                "from_user_page": "1", "need_time_list": "1", "cut_version": "1"})
            res["t_after_release"] = round(time.monotonic() - t1, 2)
            res["after_release_items"] = len((d or {}).get("aweme_list") or [])
            log(f"  after idle: open + API {res['after_release_items']} items in {res['t_after_release']} s")
            cl.close()
    finally:
        ds.stop_service(wait=10.0)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            log("  service did not exit after stop_service(): terminating the probe's own process")
            proc.kill()

    if a.restart:
        time.sleep(1.0)
        t0 = time.monotonic()
        proc = _start_service(env, a.python)
        try:
            st = _wait_live(ds, proc)
            res["restart_live"] = round(time.monotonic() - t0, 2)
            cl = ds.DyServiceClient(st, log=log)
            cl.open(f"https://www.douyin.com/user/{sec_uid}")
            d = cl.get_json("/aweme/v1/web/aweme/post/", {
                "sec_user_id": sec_uid, "max_cursor": "0", "count": "18", "publish_video_strategy_type": "2",
                "from_user_page": "1", "need_time_list": "1", "cut_version": "1"})
            res["restart_ready"] = round(time.monotonic() - t0, 2)
            res["restart_items"] = len((d or {}).get("aweme_list") or [])
            log(f"  cold restart: live {res['restart_live']} s, open + API {res['restart_items']} items "
                f"after {res['restart_ready']} s")
            cl.close()
        finally:
            ds.stop_service(wait=10.0)
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
    return res


def table(path: Path) -> str:
    runs = [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]
    hdr = ("| 变体 | 启动→就绪 s | API 条数 | 滚动条数 | 滚动 s | 滚动后私有 / 工作集 MB | 空闲私有 均值 / 末值 MB "
           "| 空闲工作集 均值 / 末值 MB | 空闲后再请求 s | 冷重启→就绪 s |")
    out = [hdr, "|" + "---|" * (hdr.count("|") - 1)]
    for r in runs:
        if "idle_private_avg" not in r:
            continue
        out.append("| {label} | {ready} | {api} | {sc}{wall} | {ts} | {sp} / {sw} | {ipa} / {ipl} | {iwa} / {iwl} "
                   "| {ar} | {rs} |".format(
                       label=r["label"], ready=r.get("t_ready", "?"), api=r.get("api_items", "?"),
                       sc=r.get("scroll_items", "?"), wall=" (墙)" if r.get("scroll_wall") else "",
                       ts=r.get("t_scroll", "?"),
                       sp=mb(r["after_scroll"]["private"]), sw=mb(r["after_scroll"]["ws"]),
                       ipa=mb(r["idle_private_avg"]), ipl=mb(r["idle_private_last"]),
                       iwa=mb(r["idle_ws_avg"]), iwl=mb(r["idle_ws_last"]),
                       ar=(f"{r['t_after_release']} ({r.get('after_release_items')})" if "t_after_release" in r else "—"),
                       rs=(f"{r['restart_ready']} ({r.get('restart_items')})" if "restart_ready" in r else "—")))
    return "\n".join(out)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--label", default="run")
    p.add_argument("--env", action="append", help="K=V for the service process (repeatable)")
    p.add_argument("--url", default="", help="Douyin profile URL (default PROBE_PROFILE['douyin'])")
    p.add_argument("--idle", type=float, default=60.0, help="seconds of idle sampling")
    p.add_argument("--interval", type=float, default=2.0)
    p.add_argument("--scroll-target", type=int, default=40)
    p.add_argument("--service-idle", type=float, default=900.0, help="OG_DY_IDLE for the probed service")
    p.add_argument("--after-release", action="store_true", help="one more open + API call after the idle phase")
    p.add_argument("--restart", action="store_true", help="also measure a cold restart + open + API page")
    p.add_argument("--python", default=sys.executable)
    p.add_argument("--base", default=str(DEFAULT_BASE))
    p.add_argument("--json-out", default="", help="append the result as one JSON line")
    p.add_argument("--table", default="", help="print a Markdown table of a --json-out file and exit")
    a = p.parse_args(argv)
    if a.table:
        print(table(Path(a.table)))
        return 0
    if os.name != "nt":
        print("Windows only")
        return 2
    res = run_probe(a)
    summary = {k: v for k, v in res.items() if k not in ("samples", "last_procs")}
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    for pr in res.get("last_procs", []):
        print(f"  {pr['pid']:>6} {pr['name']:<28} private {mb(pr['private']):7.1f} MB  ws {mb(pr['ws']):7.1f} MB")
    if a.json_out:
        with open(a.json_out, "a", encoding="utf-8") as f:
            f.write(json.dumps(res, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
