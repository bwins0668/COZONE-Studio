"""Phase checks of soak 2 (v0.7 paths), run by run_soak2.ps1 at fixed times; every line is appended to events.log.

    python -X utf8 tests\\soak\\checks2.py --soak <soak2 dir> <check> [options]

checks (each prints ``<check>: PASS|FAIL|INFO - ...`` lines, exit code 0 = PASS, 1 = FAIL, 2 = cannot tell; the
last line of a check is its verdict and always agrees with the exit code: PASS = 0, FAIL = 1, INFO "cannot tell" = 2):

  backoff        Bilibili anonymous listing fails with 412 every batch -> after fail_streak >= 2 the subscription
                 must be skipped by the automatic updater (10 min x 2^streak, max 6 h) and retried afterwards;
                 no batch inside a backoff window yet -> cannot tell (never a PASS that tested nothing)
  crash-watch    right after the restart: poll tasks.json until it is rewritten by the new instance and report the
                 first state of the formerly RUNNING tasks (QUEUED / RUNNING, ok=0, interrupted=true), then their
                 final state (interrupted=false, log line 上次运行被中断…)
  archive        tasks_archive.jsonl vs tasks.json: finished tasks beyond archive_keep are archived, no task lost,
                 every id in exactly one file, no unfinished task archived
  dash           per-task logs: Threads / Instagram DASH merges succeeded ([Merger] 已合并为) vs the soak-1 failure
                 高清视频合并失败 … 改下载普通画质 (must be 0)
  health         health.json: every run covers all platforms (or records them as skipped), runs >= 0.9 x 24 h apart,
                 none before GUI start + START_DELAY, and a run of this GUI instance is written at most
                 MAX_PROBE_WALL after it became due (soak 1 F8: a probe waited 13 min for busy platforms)
  dyservice      dy_service.log: the Douyin signing service is configured to exit after the idle time of the
                 version under test (600 s up to v0.7.x, 180 s from v0.8; ``--idle`` / OG_DY_IDLE override) and an
                 idle exit happened no earlier than that after its last activity (and, when v0.8's 已释放隐藏页面
                 line dates the last request, no later than 120 s after the idle time)
  quit-verify    after ``OmniGrab.exe --quit``: tasks.json has no RUNNING entry, interrupted / queued counts
  ids            print the task ids and statuses in tasks.json (helper for the crash phase)

Pure standard library; reads the appdata of the soak only.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

BACKOFF_BASE = 600.0
BACKOFF_MAX = 6 * 3600.0
BACKOFF_FROM_STREAK = 2
START_DELAY = 120.0          # core/health.py START_DELAY
HEALTH_INTERVAL = 24 * 3600.0  # core/health.py INTERVAL
PROBE_PLATFORMS = ("bilibili", "douyin", "instagram", "threads", "tiktok", "weibo", "x")
HEALTH_TICK = 60.0           # gui/mw_health.py HEALTH_TICK_MS: how often a due probe is noticed
PROBE_TIMEOUT = 60.0         # core/health.py TIMEOUT (per platform)
PROBE_PARALLEL = 2           # core/health.py PARALLEL
BUSY_WAIT = 120.0            # core/health.py BUSY_WAIT (all busy platforms together)
# the longest a run may take from becoming due to being written: one tick, every platform running into its timeout
# in PARALLEL lanes, the whole busy budget, one minute of slack
MAX_PROBE_WALL = (HEALTH_TICK + math.ceil(len(PROBE_PLATFORMS) / PROBE_PARALLEL) * PROBE_TIMEOUT + BUSY_WAIT + 60.0)
DY_IDLE_V07 = 600.0          # engines/dy_service.py DEFAULT_IDLE up to v0.7.x
DY_IDLE_V08 = 180.0          # ... from v0.8
DY_EXIT_SLACK = 120.0        # an idle exit may come this much later than the idle time (service tick, worker exit)
DASH_OK = "[Merger] 已合并为"
DASH_FAIL = "高清视频合并失败"
INTERRUPTED_LOG = "上次运行被中断"
BACKOFF_NOTICE = "暂缓重试"
VERDICT_WORD = {0: "PASS", 1: "FAIL", 2: "INFO"}


def hms(t: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(t)) if t else "-"


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text("utf-8-sig"))
    except (OSError, ValueError):
        return default


def load_tasks(appdata: Path) -> list[dict]:
    data = load_json(appdata / "tasks.json", [])
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def load_archive(appdata: Path) -> list[dict]:
    out = []
    try:
        with open(appdata / "tasks_archive.jsonl", encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    d = json.loads(ln)
                except ValueError:
                    out.append({"_bad": ln[:80]})
                    continue
                if isinstance(d, dict):
                    out.append(d)
    except OSError:
        pass
    return out


def tid(d: dict) -> str:
    sp = d.get("spec") if isinstance(d.get("spec"), dict) else {}
    return str(d.get("id") or sp.get("id") or "")


def plat(d: dict) -> str:
    sp = d.get("spec") if isinstance(d.get("spec"), dict) else {}
    return str(sp.get("platform") or "")


def task_logs(appdata: Path) -> list[Path]:
    logs = appdata / "logs"
    return sorted(p for p in logs.rglob("*.log") if re.match(r"^\d{4}-\d{2}-\d{2}$", p.parent.name))


def log_id(p: Path) -> str:
    m = re.match(r"^\d{6}_(.+)_([0-9a-f]{6,})\.log$", p.name)
    return m.group(2) if m else ""


def app_log_lines(appdata: Path) -> list[str]:
    out = []
    for p in sorted((appdata / "logs").glob("app.log*")):
        try:
            out += p.read_text("utf-8", errors="replace").splitlines()
        except OSError:
            pass
    return out


def backoff_seconds(sub: dict) -> float:
    streak = int(sub.get("fail_streak") or 0)
    if sub.get("last_ok", True) or streak < BACKOFF_FROM_STREAK:
        return 0.0
    return min(BACKOFF_MAX, BACKOFF_BASE * (2 ** streak))


def say(check: str, verdict: str, msg: str) -> None:
    print(f"{check}: {verdict} - {msg}", flush=True)


def verdict(check: str, code: int, msg: str) -> int:
    """Print the check's final verdict line and return the matching exit code (they can never disagree):
    0 -> PASS, 1 -> FAIL, 2 -> INFO "cannot tell"."""
    say(check, VERDICT_WORD[code], msg if code != 2 or msg.startswith("cannot tell") else "cannot tell: " + msg)
    return code


# ------------------------------------------------------------------------------------------- checks
def check_backoff(appdata: Path, interval: float) -> int:
    subs = load_json(appdata / "subscriptions.json", [])
    if isinstance(subs, dict):
        subs = subs.get("subscriptions") or subs.get("items") or list(subs.values())
    bili = next((s for s in subs if isinstance(s, dict) and s.get("platform") == "bilibili"), None)
    if bili is None:
        return verdict("backoff", 1, "no bilibili subscription in subscriptions.json (the scenario needs it)")
    streak = int(bili.get("fail_streak") or 0)
    wait = backoff_seconds(bili)
    last_run = float(bili.get("last_run") or 0.0)
    say("backoff", "INFO", f"bilibili fail_streak={streak} last_ok={bili.get('last_ok')} last_error_kind={bili.get('last_error_kind')!r} "
                           f"last_run={hms(last_run)} backoff={wait / 60:.0f} min -> next attempt not before {hms(last_run + wait) if wait else 'next tick'}")
    tasks = load_tasks(appdata) + load_archive(appdata)
    bt = sorted((float(t.get("started") or 0.0), t.get("status"), t.get("retries"), str(t.get("message") or "")[:60])
                for t in tasks if plat(t) == "bilibili" and t.get("started"))
    all_starts = sorted(float(t.get("started") or 0.0) for t in tasks if t.get("started"))
    # batches = clusters of task starts (gap > interval/2 begins a new one)
    batches: list[list[float]] = []
    for s in all_starts:
        if batches and s - batches[-1][0] < interval * 0.75:
            batches[-1].append(s)
        else:
            batches.append([s])
    rows = []
    for i, b in enumerate(batches, 1):
        b_start, b_end = b[0], b[0] + interval * 0.75
        had = [x for x in bt if b_start - 5 <= x[0] < b_end]
        rows.append((i, hms(b_start), len(b), "bilibili ran" if had else "bilibili skipped"))
    for r in rows:
        say("backoff", "INFO", f"batch {r[0]} @ {r[1]}: {r[2]} tasks, {r[3]}")
    notices = [ln for ln in app_log_lines(appdata) if BACKOFF_NOTICE in ln]
    for ln in notices[-6:]:
        say("backoff", "INFO", "app.log: " + ln.strip()[:160])
    attempts = [r for r in rows if r[3] == "bilibili ran"]
    skipped = [r for r in rows if r[3] == "bilibili skipped"]
    if streak < BACKOFF_FROM_STREAK:
        return verdict("backoff", 2, f"fail_streak {streak} < {BACKOFF_FROM_STREAK}: backoff not expected yet "
                                     f"({len(attempts)} attempts, {len(skipped)} skipped batches)")
    # expectation: once the streak reached 2 (after the 2nd failed batch) every batch that starts inside the backoff
    # window skips bilibili.  PASS needs at least one such batch (else nothing was tested yet: cannot tell) and no
    # bilibili start inside any window.
    fails = [x for x in bt if x[1] in ("failed", "need_login")]
    violations = []
    windows: list[tuple[float, float]] = []
    for k in range(BACKOFF_FROM_STREAK - 1, len(fails)):
        fail_t = fails[k][0]
        # streak after this failure = k+1; the task ended a bit later, but the window starts at last_run (= ended)
        w = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** (k + 1)))
        windows.append((fail_t + 60, fail_t + w - 120))
        later = [x for x in bt if fail_t + 60 < x[0] < fail_t + w - 120]
        for x in later:
            violations.append(f"bilibili started {hms(x[0])} inside the {w / 60:.0f} min window after the failure "
                              f"at {hms(fail_t)}")
    inside = [b for b in batches if any(a < b[0] < z for a, z in windows)]
    if violations:
        for v in violations[:-1]:
            say("backoff", "FAIL", v)
        return verdict("backoff", 1, violations[-1])
    if not inside:
        return verdict("backoff", 2, f"fail_streak {streak} but no batch started inside a backoff window yet "
                                     f"({len(attempts)} attempts, {len(skipped)} skipped batches)")
    return verdict("backoff", 0, f"{len(attempts)} bilibili attempts, {len(skipped)} batches skipped it, "
                                 f"{len(notices)} 暂缓重试 notices in app.log, no start inside a backoff window")


def check_crash_watch(appdata: Path, since: float, ids: list[str], seconds: float) -> int:
    path = appdata / "tasks.json"
    deadline = time.time() + seconds
    first: dict[str, dict] = {}
    final: dict[str, dict] = {}
    rewritten_at = None
    while time.time() < deadline:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0
        if mtime > since:
            if rewritten_at is None:
                rewritten_at = time.time()
                say("crash-watch", "INFO", f"tasks.json first rewritten by the new instance at {hms(mtime)} (+{mtime - since:.1f} s after restart)")
            tasks = {tid(t): t for t in load_tasks(appdata)}
            for i in ids:
                t = tasks.get(i)
                if t is None:
                    continue
                if i not in first:
                    first[i] = dict(t)
                    say("crash-watch", "INFO", f"first state of {i} [{plat(t)}]: status={t.get('status')} ok={t.get('ok')} skip={t.get('skip')} "
                                               f"interrupted={t.get('interrupted')} msg={str(t.get('message') or '')[:50]!r}")
                final[i] = dict(t)
            if ids and all(final.get(i, {}).get("status") in ("done", "failed", "canceled", "need_login") for i in ids):
                break
        time.sleep(0.2)
    rc = 0
    for i in ids:
        f0, f1 = first.get(i), final.get(i)
        if f0 is None:
            say("crash-watch", "FAIL", f"{i}: never seen in tasks.json after the restart (archived? deleted?)")
            rc = 1
            continue
        ok_first = f0.get("status") in ("queued", "running") and int(f0.get("ok") or 0) == 0 and f0.get("interrupted") is True
        say("crash-watch", "PASS" if ok_first else "FAIL",
            f"{i}: first state after restart status={f0.get('status')} ok={f0.get('ok')} interrupted={f0.get('interrupted')} "
            f"(expected queued/running, ok=0, interrupted=true)")
        if not ok_first:
            rc = 1
        if f1.get("status") in ("done", "failed", "canceled", "need_login"):
            fin_ok = f1.get("interrupted") is False if f1.get("status") == "done" else True
            say("crash-watch", "PASS" if fin_ok else "FAIL",
                f"{i}: final status={f1.get('status')} ok={f1.get('ok')} skip={f1.get('skip')} interrupted={f1.get('interrupted')} "
                f"msg={str(f1.get('message') or '')[:70]!r}")
            if not fin_ok:
                rc = 1
        else:
            say("crash-watch", "INFO", f"{i}: still {f1.get('status')} after {seconds:.0f} s (interrupted={f1.get('interrupted')}); re-check with crash-final")
    rc = max(rc, check_interrupted_logs(appdata, ids))
    return rc


def check_interrupted_logs(appdata: Path, ids: list[str]) -> int:
    """Per id: PASS when any of its log files (one is written per attempt / per 任务结束) has the 上次运行被中断 line."""
    rc = 0
    with_line: dict[str, list[str]] = defaultdict(list)
    without: dict[str, list[str]] = defaultdict(list)
    for p in task_logs(appdata):
        i = log_id(p)
        if i in ids:
            try:
                text = p.read_text("utf-8", errors="replace")
            except OSError:
                continue
            (with_line if INTERRUPTED_LOG in text else without)[i].append(p.name)
    for i in ids:
        if with_line.get(i):
            say("crash-watch", "PASS", f"{i}: log {with_line[i][-1]} has the 「{INTERRUPTED_LOG}…」 line"
                + (f" ({len(without[i])} earlier log file(s) of the killed attempt without it: {without[i]})" if without.get(i) else ""))
        elif without.get(i):
            say("crash-watch", "INFO", f"{i}: {len(without[i])} log file(s) but none has the 「{INTERRUPTED_LOG}」 line yet (task still running?): {without[i]}")
            rc = max(rc, 2)
        else:
            say("crash-watch", "INFO", f"{i}: no per-task log yet (written when the task ends); re-check with crash-final")
            rc = max(rc, 2)
    return rc


def check_crash_final(appdata: Path, ids: list[str]) -> int:
    tasks = {tid(t): t for t in load_tasks(appdata) + load_archive(appdata)}
    rc = 0
    for i in ids:
        t = tasks.get(i)
        if t is None:
            say("crash-final", "FAIL", f"{i}: not in tasks.json nor the archive")
            rc = 1
            continue
        if t.get("status") in ("queued", "running", "paused"):
            say("crash-final", "INFO", f"{i} [{plat(t)}]: still {t.get('status')} (ok={t.get('ok')} skip={t.get('skip')} interrupted={t.get('interrupted')}) - re-check later")
            rc = max(rc, 2)
            continue
        ok = t.get("status") in ("done", "failed", "need_login") and (t.get("interrupted") is False or t.get("status") != "done")
        say("crash-final", "PASS" if ok else "FAIL",
            f"{i} [{plat(t)}]: status={t.get('status')} ok={t.get('ok')} skip={t.get('skip')} interrupted={t.get('interrupted')} "
            f"retries={t.get('retries')} msg={str(t.get('message') or '')[:70]!r}")
        if not ok:
            rc = 1
    return max(rc, check_interrupted_logs(appdata, ids)) if rc == 0 else rc


def check_archive(appdata: Path, keep: int) -> int:
    tasks = load_tasks(appdata)
    arch = load_archive(appdata)
    bad = [a for a in arch if "_bad" in a]
    arch = [a for a in arch if "_bad" not in a]
    t_ids = [tid(t) for t in tasks]
    a_ids = [tid(a) for a in arch]
    both = set(t_ids) & set(a_ids)
    dup_a = {i for i in a_ids if a_ids.count(i) > 1}
    unfinished_archived = [a for a in arch if a.get("status") in ("queued", "running", "paused")]
    finished_in_tasks = [t for t in tasks if t.get("status") in ("done", "failed", "canceled", "need_login")]
    log_ids = {log_id(p) for p in task_logs(appdata)} - {""}
    lost = log_ids - set(t_ids) - set(a_ids)
    size = (appdata / "tasks_archive.jsonl").stat().st_size if (appdata / "tasks_archive.jsonl").exists() else 0
    say("archive", "INFO", f"tasks.json: {len(tasks)} tasks ({len(finished_in_tasks)} finished, "
                           f"{(appdata / 'tasks.json').stat().st_size if (appdata / 'tasks.json').exists() else 0} B); "
                           f"tasks_archive.jsonl: {len(arch)} lines ({size} B, {size // max(1, len(arch))} B/line), {len(bad)} unparsable")
    by_plat = defaultdict(int)
    for a in arch:
        by_plat[plat(a)] += 1
    say("archive", "INFO", "archived per platform: " + ", ".join(f"{k}={v}" for k, v in sorted(by_plat.items())))
    if arch:
        stamps = [float(a.get("archived_at") or 0) for a in arch]
        say("archive", "INFO", f"archived_at {hms(min(stamps))} … {hms(max(stamps))}; statuses: "
                               + ", ".join(f"{k}={v}" for k, v in sorted(defaultdict(int, {s: sum(1 for a in arch if a.get('status') == s) for s in {a.get('status') for a in arch}}).items())))
    rc = 0
    if not arch:
        say("archive", "FAIL", "archive is empty")
        rc = 1
    if len(finished_in_tasks) > keep:
        say("archive", "FAIL", f"{len(finished_in_tasks)} finished tasks in tasks.json > archive_keep={keep}")
        rc = 1
    else:
        say("archive", "PASS", f"{len(finished_in_tasks)} finished tasks kept in tasks.json <= archive_keep={keep}")
    if both:
        say("archive", "FAIL", f"{len(both)} id(s) in BOTH files: {sorted(both)[:5]}")
        rc = 1
    else:
        say("archive", "PASS", "no id appears in both tasks.json and the archive")
    if dup_a:
        say("archive", "FAIL", f"{len(dup_a)} id(s) archived more than once: {sorted(dup_a)[:5]}")
        rc = 1
    if unfinished_archived:
        say("archive", "FAIL", f"{len(unfinished_archived)} unfinished task(s) archived: {[tid(a) for a in unfinished_archived][:5]}")
        rc = 1
    else:
        say("archive", "PASS", "no queued / running / paused task was archived")
    if lost:
        say("archive", "FAIL", f"{len(lost)} task id(s) have a log but are in neither file: {sorted(lost)[:5]}")
        rc = 1
    else:
        say("archive", "PASS", f"every one of the {len(log_ids)} task ids with a log file is in exactly one of the two files")
    if bad:
        say("archive", "FAIL", f"{len(bad)} unparsable archive line(s)")
        rc = 1
    return rc


def check_dash(appdata: Path) -> int:
    ok = fail = 0
    per_plat: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    fails = []
    for p in task_logs(appdata):
        m = re.match(r"^\d{6}_([a-z]+)_", p.name)
        platform = m.group(1) if m else "?"
        try:
            text = p.read_text("utf-8", errors="replace")
        except OSError:
            continue
        n_ok = text.count(DASH_OK)
        n_fail = text.count(DASH_FAIL)
        ok += n_ok
        fail += n_fail
        per_plat[platform][0] += n_ok
        per_plat[platform][1] += n_fail
        for ln in text.splitlines():
            if DASH_FAIL in ln:
                fails.append(f"{p.name}: {ln.strip()[:140]}")
    say("dash", "INFO", f"DASH merges succeeded ({DASH_OK}): {ok}; failed ({DASH_FAIL}): {fail}; per platform: "
                        + ", ".join(f"{k} ok={v[0]} fail={v[1]}" for k, v in sorted(per_plat.items()) if v != [0, 0]))
    for ln in fails[:10]:
        say("dash", "INFO", ln)
    if fail:
        say("dash", "FAIL", f"{fail} silent downgrade(s) to 普通画质 (soak-1 F3 still present)")
        return 1
    if ok == 0:
        say("dash", "INFO", "no DASH merge happened at all (no Threads / Instagram video downloaded?) - cannot judge F3")
        return 2
    say("dash", "PASS", f"{ok} DASH merges, 0 downgrades")
    return 0


_DY_START = re.compile(r"^(\d{2}):(\d{2}):(\d{2}) 抖音签名服务已启动 .*\(pid (\d+), 空闲 (\d+)s 后退出\)")
_DY_RELEASE = re.compile(r"^(\d{2}):(\d{2}):(\d{2}) 空闲 (\d+)s，已释放隐藏页面")
_DY_EXIT = re.compile(r"^(\d{2}):(\d{2}):(\d{2}) 抖音签名服务退出 \(([^,)]+)")


def expected_dy_idle(version: str) -> float | None:
    """Idle exit of the Douyin signing service for an OmniGrab version: 600 s up to v0.7.x, 180 s from v0.8
    (None when the version cannot be read)."""
    nums = [int(x) for x in re.findall(r"\d+", str(version or ""))[:2]]
    if not nums:
        return None
    return DY_IDLE_V08 if tuple(nums + [0])[:2] >= (0, 8) else DY_IDLE_V07


def soak_version(soak: Path) -> str:
    """Version under test: the frozen build's --selfcheck output (run_soak3.ps1 writes logs/selfcheck.out), else
    the source snapshot's ``cozone/__init__.py``."""
    sc = load_json(soak / "logs" / "selfcheck.out", {})
    if isinstance(sc, dict) and sc.get("version"):
        return str(sc["version"])
    try:
        src = soak / "src"
        init = src / "cozone" / "__init__.py"
        if not init.is_file():
            init = src / "omnigrab" / "__init__.py"
        init = init.read_text("utf-8")
        m = re.search(r"__version__\s*=\s*['\"]([^'\"]+)", init)
    except OSError:
        m = None
    return m.group(1) if m else ""


def dy_lifetimes(lines: list[str]) -> list[dict]:
    """Service runs in dy_service.log: {start, pid, idle, releases: [(t, after)], exit, reason} (seconds of the day,
    continued past midnight)."""
    out: list[dict] = []
    day, prev = 0.0, -1.0
    for ln in lines:
        m = _DY_START.match(ln) or _DY_RELEASE.match(ln) or _DY_EXIT.match(ln)
        if not m:
            continue
        t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + day
        if t < prev:
            day += 86400
            t += 86400
        prev = t
        if m.re is _DY_START:
            out.append({"start": t, "pid": m.group(4), "idle": float(m.group(5)), "releases": [], "exit": None,
                        "reason": ""})
        elif out and out[-1]["exit"] is None:
            if m.re is _DY_RELEASE:
                out[-1]["releases"].append((t, float(m.group(4))))
            else:
                out[-1]["exit"], out[-1]["reason"] = t, m.group(4).strip()
    return out


def check_dyservice(appdata: Path, version: str = "", idle: float = 0.0) -> int:
    """Douyin signing service idle exit (see the module docstring).  ``idle`` (OG_DY_IDLE of the run) overrides the
    version rule."""
    expected = float(idle) if idle else expected_dy_idle(version)
    if expected is None:
        return verdict("dyservice", 2, "version under test unknown (pass --version or --idle)")
    say("dyservice", "INFO", f"expected idle exit after {expected:.0f} s without requests "
                             f"({'override' if idle else 'v' + str(version)})")
    try:
        lines = (appdata / "logs" / "dy_service.log").read_text("utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    runs = dy_lifetimes(lines)
    if not runs:
        return verdict("dyservice", 2, "no signing-service start in dy_service.log")
    fails: list[str] = []
    verified = 0
    for r in runs:
        tag = f"pid {r['pid']} started {time.strftime('%H:%M:%S', time.gmtime(r['start'] % 86400))}"
        if abs(r["idle"] - expected) > 0.5:
            fails.append(f"{tag}: configured to exit after {r['idle']:.0f} s idle, expected {expected:.0f} s")
            continue
        if r["exit"] is None:
            say("dyservice", "INFO", f"{tag}: no exit line (still running, or killed without a log line)")
            continue
        life = r["exit"] - r["start"]
        if r["reason"] != "idle":
            say("dyservice", "INFO", f"{tag}: exited ({r['reason']}) after {life:.0f} s - not an idle exit")
            continue
        if life < expected - 2:
            fails.append(f"{tag}: idle exit {life:.0f} s after start, before its idle time of {expected:.0f} s")
            continue
        if r["releases"]:
            t_rel, after = r["releases"][-1]
            quiet = r["exit"] - (t_rel - after)          # since the last request (the page is released `after` s later)
            if quiet < expected - 5 or quiet > expected + DY_EXIT_SLACK:
                fails.append(f"{tag}: idle exit {quiet:.0f} s after the last request, expected {expected:.0f} s "
                             f"(+{DY_EXIT_SLACK:.0f} s at most)")
                continue
            say("dyservice", "INFO", f"{tag}: idle exit {quiet:.0f} s after the last request ({life:.0f} s alive)")
        else:
            say("dyservice", "INFO", f"{tag}: idle exit after {life:.0f} s alive (>= {expected:.0f} s)")
        verified += 1
    if fails:
        for f in fails[:-1]:
            say("dyservice", "FAIL", f)
        return verdict("dyservice", 1, fails[-1])
    if not verified:
        return verdict("dyservice", 2, f"{len(runs)} service run(s), none ended with an idle exit yet")
    return verdict("dyservice", 0, f"{verified} idle exit(s) after {expected:.0f} s, as expected")


def check_health(appdata: Path, gui_start: float) -> int:
    """Daily probe: PASS when every recorded run covers all probe platforms (a platform left out must be listed
    in the run's ``skipped``), consecutive runs are >= 0.9 x INTERVAL apart (no re-run after a restart, no
    double run), no run was written before GUI start + START_DELAY, and every run of this GUI instance was
    written at most ``MAX_PROBE_WALL`` after it became due (due = max(GUI start + START_DELAY, previous run +
    INTERVAL); soak 1 F8 waited 13 min for busy platforms).  No run yet -> 2 (cannot tell)."""
    data = load_json(appdata / "health.json", {})
    runs = data.get("runs", []) if isinstance(data, dict) else []
    if not runs:
        return verdict("health", 2, "health.json has no run yet")
    fails: list[str] = []
    prev_at = None
    walls: list[float] = []
    for run in runs:
        at = float(run.get("at") or 0)
        res = run.get("results", {}) or {}
        skipped = sorted(run.get("skipped") or [])
        total_elapsed = sum(float(r.get("elapsed") or 0) for r in res.values())
        if gui_start and at >= gui_start:
            due = max(gui_start + START_DELAY, (prev_at + HEALTH_INTERVAL) if prev_at is not None else 0.0)
            wall = at - due
            walls.append(wall)
            when = f"wall {wall / 60:.1f} min after it became due at {hms(due)}"
            if wall > MAX_PROBE_WALL:
                fails.append(f"run {hms(at)} written {wall / 60:.1f} min after it became due at {hms(due)} "
                             f"(limit {MAX_PROBE_WALL / 60:.0f} min: tick + {len(PROBE_PLATFORMS)} probes x "
                             f"{PROBE_TIMEOUT:.0f} s in {PROBE_PARALLEL} lanes + busy wait {BUSY_WAIT:.0f} s)")
        else:
            when = "written by an earlier GUI instance" if gui_start else "[gui start unknown]"
        say("health", "INFO", f"run written {hms(at)}: {len(res)} platforms, probe work {total_elapsed:.1f} s, {when}")
        for p, r in sorted(res.items()):
            say("health", "INFO", f"  {p:10s} {'正常' if r.get('ok') else '失败'} {float(r.get('elapsed') or 0):.1f} s "
                                  f"kind={r.get('kind') or ''!r} {str(r.get('msg') or '')[:60]}")
        missing = sorted(set(PROBE_PLATFORMS) - set(res))
        if skipped:
            say("health", "INFO", f"  skipped as busy (recorded in the run): {skipped}")
        unexplained = [p for p in missing if p not in skipped]
        if not res:
            fails.append(f"run {hms(at)} has no result at all")
        elif unexplained:
            fails.append(f"run {hms(at)}: no result and no 'skipped' entry for {unexplained}")
        if prev_at is not None and at - prev_at < HEALTH_INTERVAL * 0.9:
            fails.append(f"run {hms(at)} only {(at - prev_at) / 3600:.1f} h after the previous one "
                         f"(interval {HEALTH_INTERVAL / 3600:.0f} h)")
        prev_at = at
    last_at = float(runs[-1].get("at") or 0)
    if gui_start and gui_start <= last_at < gui_start + START_DELAY:
        fails.append(f"run {hms(last_at)} written before GUI start + {START_DELAY:.0f} s")
    say("health", "INFO", f"notified={data.get('notified')}")
    if fails:
        for f in fails[:-1]:
            say("health", "FAIL", f)
        return verdict("health", 1, fails[-1])
    walls_txt = f"; this instance's runs written {max(walls) / 60:.1f} min after due at most" if walls else ""
    return verdict("health", 0, f"{len(runs)} run(s); every run covers all {len(PROBE_PLATFORMS)} platforms (or "
                                f"records them as skipped); runs >= {HEALTH_INTERVAL * 0.9 / 3600:.1f} h apart"
                                f"{walls_txt}")


def check_quit_verify(appdata: Path) -> int:
    tasks = load_tasks(appdata)
    st = defaultdict(int)
    for t in tasks:
        st[t.get("status")] += 1
    inter = [tid(t) for t in tasks if t.get("interrupted")]
    say("quit-verify", "INFO", f"tasks.json after --quit: {len(tasks)} tasks: " + ", ".join(f"{k}={v}" for k, v in sorted(st.items()))
                               + f"; interrupted=true: {len(inter)} {inter[:6]}")
    if st.get("running"):
        say("quit-verify", "FAIL", f"{st['running']} RUNNING entry(ies) left in tasks.json")
        return 1
    say("quit-verify", "PASS", "no RUNNING entry in tasks.json (shutdown() re-queued / saved)")
    return 0


def cmd_ids(appdata: Path) -> int:
    for t in load_tasks(appdata):
        print(f"{tid(t)} {plat(t)} {t.get('status')} ok={t.get('ok')} interrupted={t.get('interrupted')} started={hms(float(t.get('started') or 0))}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--soak", required=True)
    ap.add_argument("check", choices=["backoff", "crash-watch", "crash-final", "archive", "dash", "health",
                                      "dyservice", "quit-verify", "ids"])
    ap.add_argument("--interval", type=float, default=600.0, help="OG_SUB_INTERVAL_SEC")
    ap.add_argument("--since", type=float, default=0.0, help="crash-watch: epoch of the restart")
    ap.add_argument("--ids", default="", help="crash-watch / crash-final: comma list of task ids")
    ap.add_argument("--seconds", type=float, default=90.0, help="crash-watch: how long to poll")
    ap.add_argument("--keep", type=int, default=20, help="archive: Settings.archive_keep")
    ap.add_argument("--gui-start", type=float, default=0.0, help="health: epoch of the GUI start")
    ap.add_argument("--version", default="", help="dyservice: OmniGrab version under test (default: logs/selfcheck.out "
                                                  "or src/cozone/__init__.py of the soak dir)")
    ap.add_argument("--idle", type=float, default=0.0, help="dyservice: OG_DY_IDLE of the run (overrides --version)")
    a = ap.parse_args()
    appdata = Path(a.soak) / "appdata" / "OmniGrab"
    if a.check == "dyservice":
        return check_dyservice(appdata, a.version or soak_version(Path(a.soak)), a.idle)
    ids = [x.strip() for x in a.ids.split(",") if x.strip()]
    if a.check == "backoff":
        return check_backoff(appdata, a.interval)
    if a.check == "crash-watch":
        return check_crash_watch(appdata, a.since, ids, a.seconds)
    if a.check == "crash-final":
        return check_crash_final(appdata, ids)
    if a.check == "archive":
        return check_archive(appdata, a.keep)
    if a.check == "dash":
        return check_dash(appdata)
    if a.check == "health":
        return check_health(appdata, a.gui_start)
    if a.check == "quit-verify":
        return check_quit_verify(appdata)
    if a.check == "ids":
        return cmd_ids(appdata)
    return 2


if __name__ == "__main__":
    sys.exit(main())
