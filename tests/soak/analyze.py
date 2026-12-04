"""Turn a soak run (summary.csv / samples.csv / appdata / events.log) into Markdown tables.

    python -X utf8 tests\\soak\\analyze.py --soak <soak dir>  > report_tables.md

Pure standard library.  Sections: GUI memory / handles / threads (first 5 min vs last 5 min, least-squares
slope per hour, per GUI instance), worker peaks, automatic update batches (from tasks.json: new / skipped /
failed files per task and per batch), health.json, file-size growth (tasks.json, library.db, logs),
rate-limit / error signatures in the per-task logs and app.log / scheduler.log.

soak 2 (frozen exe, v0.7) additions: tasks_archive.jsonl is merged into the task table (final state of archived
tasks), handle growth per finished task, archive growth, interrupted-task recovery, subscription backoff events,
DASH merge counts, dy-service tree memory while idle, and the PASS / FAIL lines of the phase checks (events.log).
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import time
from collections import defaultdict
from pathlib import Path


def f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def fit_per_hour(xs: list[float], ys: list[float]) -> float:
    """Least-squares slope of ys over xs (seconds) expressed per hour."""
    n = len(xs)
    if n < 2:
        return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / sxx * 3600


def mean(v):
    v = list(v)
    return sum(v) / len(v) if v else 0.0


def hms(t: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(t)) if t else "-"


def mb(b) -> str:
    return f"{f(b) / 1048576:.2f} MB"


def kb(b) -> str:
    return f"{f(b) / 1024:.1f} KB"


def table(headers: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c) for c in r) + " |")
    return "\n".join(out)


def gui_instances(summary: list[dict]) -> list[list[dict]]:
    """Split the summary rows into runs of one GUI pid (restart = new instance)."""
    runs: list[list[dict]] = []
    cur_pid = None
    for r in summary:
        pid = r.get("gui_pid") or ""
        if not pid:
            continue
        if pid != cur_pid:
            runs.append([])
            cur_pid = pid
        runs[-1].append(r)
    return runs


def section_gui(summary: list[dict]) -> str:
    out = ["## GUI 进程：内存 / 句柄 / 线程", ""]
    rows = []
    for inst in gui_instances(summary):
        t0 = f(inst[0]["elapsed_s"])
        xs = [f(r["elapsed_s"]) - t0 for r in inst]
        dur = xs[-1] if xs else 0
        first = [r for r in inst if f(r["elapsed_s"]) - t0 <= 300]
        last = [r for r in inst if f(r["elapsed_s"]) - t0 >= dur - 300]
        for key, label, scale in (("gui_ws_mb", "工作集 MB", 1), ("gui_private_mb", "私有字节 MB", 1),
                                  ("gui_handles", "句柄数", 1), ("gui_threads", "线程数", 1)):
            ys = [f(r[key]) * scale for r in inst]
            rows.append([inst[0]["gui_pid"], f"{dur / 60:.0f} min", label,
                         f"{mean(f(r[key]) for r in first):.1f}", f"{mean(f(r[key]) for r in last):.1f}",
                         f"{min(ys):.1f} / {max(ys):.1f}", f"{fit_per_hour(xs, ys):+.2f} /h"])
    out.append(table(["GUI pid", "时长", "指标", "前 5 min 均值", "后 5 min 均值", "最小 / 最大", "线性拟合斜率"], rows))
    # handles per finished task (finished = done + failed + other in tasks.json + archived lines)
    out += ["", "句柄增长 / 已完成任务（soak-1 F9：每任务 +5）：", ""]
    hrows = []
    for inst in gui_instances(summary):
        def fin(r):
            return f(r["tasks_done"]) + f(r["tasks_failed"]) + f(r["tasks_other"]) + f(r.get("archive_lines"))
        # baseline = 15 min after the instance started (startup + the first batch after a (re)start allocate a few
        # hundred handles: 470 -> 781 in soak 2; what matters is the slope while incremental batches finish)
        base = [r for r in inst if f(r["elapsed_s"]) - f(inst[0]["elapsed_s"]) >= 900] or \
               [r for r in inst if f(r["elapsed_s"]) - f(inst[0]["elapsed_s"]) >= 120] or inst
        h0, h1 = f(base[0]["gui_handles"]), f(inst[-1]["gui_handles"])
        n0, n1 = fin(base[0]), fin(inst[-1])
        hrows.append([inst[0]["gui_pid"], f"{h0:.0f} → {h1:.0f} ({h1 - h0:+.0f})", f"{n0:.0f} → {n1:.0f} ({n1 - n0:+.0f})",
                      f"{(h1 - h0) / (n1 - n0):+.1f}" if n1 > n0 else "-",
                      f"{f(base[0]['gui_threads']):.0f} → {f(inst[-1]['gui_threads']):.0f}"])
    out.append(table(["GUI pid", "句柄（启动 15 min 后 → 结束）", "已完成任务数（含归档）", "句柄 / 任务", "线程"], hrows))
    # CPU
    out.append("")
    cpu_rows = []
    for inst in gui_instances(summary):
        c0, c1 = f(inst[0]["gui_cpu_s"]), f(inst[-1]["gui_cpu_s"])
        dur = f(inst[-1]["elapsed_s"]) - f(inst[0]["elapsed_s"])
        cpu_rows.append([inst[0]["gui_pid"], f"{c1 - c0:.1f} s", f"{dur:.0f} s", f"{(c1 - c0) / dur * 100 if dur else 0:.2f} %"])
    out.append(table(["GUI pid", "CPU 时间", "墙钟", "平均占用（单核）"], cpu_rows))
    return "\n".join(out)


def real_workers(rows: list[dict]) -> list[dict]:
    """Worker rows that are real interpreters (the venv launcher stub has the same command line but its child is
    the real worker: drop every worker that is the parent of another worker row)."""
    workers = [r for r in rows if r["role"] == "worker"]
    parents = {r["ppid"] for r in workers}
    return [r for r in workers if r["pid"] not in parents]


def section_workers(samples: list[dict], summary: list[dict]) -> str:
    out = ["## worker 子进程", ""]
    by_ts: dict[str, list[dict]] = defaultdict(list)
    for r in samples:
        by_ts[r["ts"]].append(r)
    peak = 0
    peak_ts = ""
    peak_ws = 0.0
    max_single = 0.0
    busy_samples = 0
    n_conhost = 0
    stubs = 0
    worker_pids: set[str] = set()
    for ts, rows in by_ts.items():
        rw = real_workers(rows)
        worker_pids.update(r["pid"] for r in rw)
        if rw:
            busy_samples += 1
        if len(rw) > peak:
            peak, peak_ts = len(rw), ts
        tot = sum(f(r["ws_mb"]) for r in rw)
        peak_ws = max(peak_ws, tot)
        max_single = max([max_single] + [f(r["ws_mb"]) for r in rw])
        n_conhost = max(n_conhost, sum(1 for r in rows if r["role"] == "conhost"))
        stubs = max(stubs, sum(1 for r in rows if r["role"] == "worker") - len(rw))
    out.append(table(["指标", "值"], [
        ["采样点总数", len(by_ts)],
        ["有 worker 在跑的采样点", f"{busy_samples} ({busy_samples / max(1, len(by_ts)) * 100:.0f} %)"],
        ["并发 worker 峰值（真实解释器）", f"{peak} @ {peak_ts}"],
        ["worker 工作集合计峰值", f"{peak_ws:.0f} MB"],
        ["单个 worker 工作集峰值", f"{max_single:.0f} MB"],
        ["采样到的不同 worker pid 数", len(worker_pids)],
        ["同时存在的 venv 启动器桩 / conhost 峰值", f"{stubs} / {n_conhost}"],
    ]))
    other = sorted({(r["role"], r["name"]) for r in samples if r["role"] not in ("gui", "gui-launcher", "worker", "conhost")})
    if other:
        out += ["", "其它相关进程（角色, 名称）: " + ", ".join(f"{a}/{b}" for a, b in other)]
    return "\n".join(out)


def load_tasks(paths: list[Path]) -> dict[str, dict]:
    tasks: dict[str, dict] = {}
    for p in paths:
        if p.suffix == ".jsonl":            # tasks_archive.jsonl: one task per line (final state of archived tasks)
            data = []
            try:
                for ln in p.read_text("utf-8", errors="replace").splitlines():
                    ln = ln.strip()
                    if ln:
                        try:
                            data.append(json.loads(ln))
                        except ValueError:
                            pass
            except OSError:
                continue
        else:
            try:
                data = json.loads(p.read_text("utf-8-sig"))
            except (OSError, ValueError):
                continue
        for d in data if isinstance(data, list) else []:
            tid = d.get("id") or (d.get("spec") or {}).get("id") if isinstance(d, dict) else None
            if tid:
                tasks[tid] = d            # later files win (final state)
    return tasks


def section_batches(tasks: dict[str, dict], events: list[str]) -> str:
    out = ["## 订阅自动更新批次（tasks.json）", ""]
    ts = sorted(tasks.values(), key=lambda d: f(d.get("started")) or f(d.get("ended")) or 0)
    # batches: tasks whose start lies within 9 minutes of the batch's first start
    batches: list[list[dict]] = []
    for t in ts:
        st = f(t.get("started"))
        if batches and st - f(batches[-1][0].get("started")) < 540:
            batches[-1].append(t)
        else:
            batches.append([t])
    rows = []
    for i, b in enumerate(batches, 1):
        start = min(f(t.get("started")) for t in b)
        end = max(f(t.get("ended")) for t in b)
        plats = ",".join(sorted({t["spec"]["platform"][:2] for t in b}))
        status = defaultdict(int)
        for t in b:
            status[t.get("status")] += 1
        rows.append([i, hms(start), f"{end - start:.0f} s" if end >= start else "-", len(b), plats,
                     sum(int(t.get("ok") or 0) for t in b), sum(int(t.get("skip") or 0) for t in b),
                     sum(int(t.get("fail") or 0) for t in b), sum(int(t.get("retries") or 0) for t in b),
                     sum(1 for t in b if t.get("incomplete")),
                     ", ".join(f"{k}={v}" for k, v in sorted(status.items()))])
    out.append(table(["批次", "开始", "批次用时", "任务", "平台", "新文件(ok)", "已存在(skip)", "失败(fail)", "重试", "不完整", "状态"], rows))
    out += ["", "### 每个任务", ""]
    trows = []
    for t in ts:
        sp = t.get("spec", {})
        trows.append([hms(f(t.get("started"))), sp.get("platform"), t.get("status"), t.get("ok"), t.get("skip"), t.get("fail"),
                      t.get("retries"), f"{f(t.get('ended')) - f(t.get('started')):.0f} s" if t.get("ended") else "-",
                      t.get("error_kind") or "", "是" if t.get("interrupted") else "", "归档" if t.get("archived_at") else "",
                      str(t.get("message") or "")[:70].replace("|", "/")])
    out.append(table(["开始", "平台", "状态", "ok", "skip", "fail", "重试", "用时", "错误类型", "中断", "位置", "消息"], trows))
    return "\n".join(out)


def section_health(appdata: Path) -> str:
    out = ["## 平台健康探测（health.json）", ""]
    try:
        data = json.loads((appdata / "health.json").read_text("utf-8-sig"))
    except (OSError, ValueError):
        return "\n".join(out + ["health.json 不存在或无法解析"])
    rows = []
    for run in data.get("runs", []):
        for p, r in sorted(run.get("results", {}).items()):
            rows.append([hms(f(run.get("at"))), p, "正常" if r.get("ok") else "失败", r.get("kind") or "", f"{f(r.get('elapsed')):.1f} s",
                         str(r.get("msg") or "")[:80].replace("|", "/")])
    out.append(table(["探测时间", "平台", "结果", "错误类型", "耗时", "消息"], rows))
    out.append("")
    out.append(f"notified: {data.get('notified')}")
    return "\n".join(out)


def section_sizes(summary: list[dict]) -> str:
    out = ["## 文件增长（appdata / 下载目录）", ""]
    if not summary:
        return "\n".join(out + ["无数据"])
    first, last = summary[0], summary[-1]
    hours = (f(last["elapsed_s"]) - f(first["elapsed_s"])) / 3600 or 1
    rows = []
    for key, label, fmt in (("tasks_json_b", "tasks.json", kb), ("library_db_b", "library.db", kb), ("library_wal_b", "library.db-wal", kb),
                            ("logs_total_b", "logs\\ 合计", kb), ("app_log_b", "logs\\app.log", kb), ("sched_log_b", "logs\\scheduler.log", kb),
                            ("health_json_b", "health.json", kb), ("subs_json_b", "subscriptions.json", kb), ("settings_json_b", "settings.json", kb),
                            ("archive_b", "tasks_archive.jsonl", kb), ("dl_bytes", "downloads\\ 字节", mb)):
        a, b = f(first[key]), f(last[key])
        rows.append([label, fmt(a), fmt(b), fmt(b - a), fmt((b - a) / hours) + "/h"])
    for key, label in (("logs_files", "logs\\ 文件数"), ("dl_files", "downloads\\ 文件数"), ("tasks_total", "tasks.json 任务数"),
                       ("archive_lines", "tasks_archive.jsonl 行数"), ("part_files", ".part 文件"), ("partjson_files", ".part.json 文件")):
        a, b = f(first[key]), f(last[key])
        rows.append([label, int(a), int(b), int(b - a), f"{(b - a) / hours:.1f}/h"])
    out.append(table(["项目", "开始", "结束", "增量", "速率"], rows))
    # tasks.json per sample where tasks_total changed
    out += ["", "### tasks.json 随批次的增长", ""]
    rows = []
    prev = None
    for r in summary:
        key = (r["tasks_total"], r["tasks_json_b"], r.get("archive_lines"))
        if key != prev:
            rows.append([r["ts"], r["tasks_total"], r["tasks_done"], r["tasks_failed"], r["tasks_queued"], r["tasks_running"], kb(r["tasks_json_b"]),
                         f"{f(r['tasks_json_b']) / max(1, f(r['tasks_total'])):.0f} B", r.get("archive_lines") or "", kb(r.get("archive_b") or 0)])
            prev = key
    out.append(table(["时间", "任务数", "done", "failed", "queued", "running", "大小", "每任务", "归档行数", "归档大小"], rows[-45:]))
    return "\n".join(out)


def section_logs(appdata: Path) -> str:
    out = ["## 日志扫描", ""]
    logs = appdata / "logs"
    rows = []
    pats = {"ERROR": re.compile(r"\bERROR\b"), "Traceback": re.compile(r"Traceback"), "429/412/限流": re.compile(r"\b429\b|\b412\b|限流|rate.?limit", re.I),
            "WARNING": re.compile(r"\bWARNING\b"), "[error]": re.compile(r"\[error\]")}
    task_logs = sorted(p for p in logs.rglob("*.log") if p.parent.name[:2] == "20")
    for name, files in (("app.log*", sorted(logs.glob("app.log*"))), ("scheduler.log", [logs / "scheduler.log"]), (f"每任务日志 ({len(task_logs)} 个)", task_logs)):
        counts = defaultdict(int)
        lines = 0
        size = 0
        for fp in files:
            try:
                text = fp.read_text("utf-8", errors="replace")
            except OSError:
                continue
            size += fp.stat().st_size
            for line in text.splitlines():
                lines += 1
                for k, pat in pats.items():
                    if pat.search(line):
                        counts[k] += 1
        rows.append([name, lines, kb(size)] + [counts[k] for k in pats])
    out.append(table(["文件", "行数", "大小"] + list(pats), rows))
    # distinct error messages in task logs
    sig = defaultdict(int)
    for fp in task_logs:
        try:
            for line in fp.read_text("utf-8", errors="replace").splitlines():
                if "[error]" in line or "[warn]" in line or "限流" in line or "429" in line:
                    msg = re.sub(r"^\d\d:\d\d:\d\d ", "", line)
                    msg = re.sub(r"\d{6,}", "N", msg)[:110]
                    sig[msg] += 1
        except OSError:
            pass
    if sig:
        out += ["", "### 每任务日志中的 error / warn 行（去重，次数）", ""]
        out.append(table(["次数", "内容"], [[n, m.replace("|", "/")] for m, n in sorted(sig.items(), key=lambda kv: -kv[1])[:40]]))
    for name in ("app.log", "scheduler.log"):
        fp = logs / name
        if fp.exists():
            lines = fp.read_text("utf-8", errors="replace").splitlines()
            out += ["", f"### {name}（{len(lines)} 行，尾 25 行）", "", "```"] + [ln[:200] for ln in lines[-25:]] + ["```"]
    return "\n".join(out)


def section_events(events: list[str]) -> str:
    keep = [ln for ln in events if any(k in ln for k in ("crash:", "second:", "douyin:", "dyservice:", "stop:", "start:", "quit:", "fixup", "prepare: git",
                                                         "prepare: patched", "prepare: robocopy", "prepare: exe", "prepare: --selfcheck", "prepare: proxy_for",
                                                         "prepare: effective", "----"))
            and "    pid" not in ln]
    return "\n".join(["## events.log（节选）", "", "```"] + [ln[:230] for ln in keep] + ["```"])


def section_phases(events: list[str]) -> str:
    """PASS / FAIL lines of the soak-2 phase checks (run_soak2.ps1 -> checks2.py) in time order."""
    out = ["## 阶段检查结论（events.log 中的 PASS / FAIL）", ""]
    rows = []
    pat = re.compile(r"^(\S+ \S+) +(?:(\w[\w-]*): )?(PASS|FAIL) - (.*)$")
    for ln in events:
        m = pat.match(ln.strip())
        if m:
            rows.append([m.group(1)[11:19], m.group(2) or "", m.group(3), m.group(4)[:150].replace("|", "/")])
    if not rows:
        return "\n".join(out + ["（无 PASS / FAIL 行：不是 soak-2 运行）"])
    out.append(table(["时间", "检查", "结论", "说明"], rows))
    n_pass = sum(1 for r in rows if r[2] == "PASS")
    n_fail = sum(1 for r in rows if r[2] == "FAIL")
    out += ["", f"PASS {n_pass} / FAIL {n_fail}"]
    return "\n".join(out)


def section_soak2(summary: list[dict], samples: list[dict], tasks: dict[str, dict], appdata: Path) -> str:
    out = ["## v0.7 路径：归档 / 中断恢复 / 订阅退避 / DASH / 签名服务内存", ""]
    # archive growth
    arch = [(r["ts"], int(f(r.get("archive_lines"))), f(r.get("archive_b")), int(f(r["tasks_total"]))) for r in summary if r.get("archive_lines")]
    if arch:
        first_nonzero = next((a for a in arch if a[1] > 0), None)
        half = arch[len(arch) // 2:]
        out.append(f"- 归档：首次归档 {first_nonzero[0] if first_nonzero else '-'}；结束时 {arch[-1][1]} 行 / {kb(arch[-1][2])}（{arch[-1][2] / max(1, arch[-1][1]):.0f} B/行），"
                   f"tasks.json 任务数后半程 {min(a[3] for a in half)}–{max(a[3] for a in half)}")
    else:
        out.append("- 归档：summary.csv 没有 archive_lines 列（soak-1 数据）")
    # interrupted tasks
    inter = [t for t in tasks.values() if t.get("interrupted") or "中断" in str(t.get("message") or "")]
    logs = appdata / "logs"
    inter_logs = []
    ok = fail = 0
    for p in sorted(logs.rglob("*.log")):
        if p.parent.name[:2] != "20":
            continue
        try:
            txt = p.read_text("utf-8", errors="replace")
        except OSError:
            continue
        if "上次运行被中断" in txt:
            inter_logs.append(p.name)
        ok += txt.count("[Merger] 已合并为")
        fail += txt.count("高清视频合并失败")
    out.append(f"- 中断恢复：tasks.json / 归档里 interrupted=true 或消息含「中断」的任务 {len(inter)} 个（结束时应为 0）；"
               f"任务日志里有「上次运行被中断：本次忽略「只补新内容」」的日志 {len(inter_logs)} 个：{', '.join(inter_logs[:6])}")
    # backoff: bilibili attempts vs batches
    bili = sorted((f(t.get("started")), t.get("status"), t.get("retries")) for t in tasks.values()
                  if (t.get("spec") or {}).get("platform") == "bilibili" and t.get("started"))
    starts = sorted(f(t.get("started")) for t in tasks.values() if t.get("started"))
    batches = []
    for st in starts:
        if batches and st - batches[-1] < 450:
            continue
        batches.append(st)
    out.append(f"- B 站订阅退避：{len(batches)} 轮自动更新中 B 站任务只启动了 {len(bili)} 次（{', '.join(hms(b[0]) for b in bili)}），"
               f"其余 {len(batches) - len(bili)} 轮被「暂缓重试」跳过")
    out.append(f"- DASH 高清合并：成功 {ok} 次（[Merger] 已合并为），静默降级 {fail} 次（高清视频合并失败…改下载普通画质；soak-1 为 7）")
    # dy-service tree memory
    dy = [r for r in summary if r.get("dy_service_alive") == "1"]
    if dy:
        ws = [f(r.get("dy_tree_ws_mb")) for r in dy]
        idle = ws[2:] if len(ws) > 3 else ws
        out.append(f"- 抖音签名服务：存活 {len(dy)} 个采样点（{dy[0]['ts'][11:]} → {dy[-1]['ts'][11:]}），进程树工作集峰值 {max(ws):.0f} MB，"
                   f"空转均值 {mean(idle):.0f} MB（soak-1 ≈ 940 MB）")
        by_role = defaultdict(float)
        for r in samples:
            if r["ts"] == dy[-1]["ts"] and r["role"] in ("dyservice", "webengine"):
                k = f"{r['role']}/{r['name']}/{r['pid']}"
                by_role[k] = max(by_role[k], f(r["ws_mb"]))
        if by_role:
            out.append("  - 最后一个存活采样点的进程：" + ", ".join(f"{k} {v:.0f} MB" for k, v in by_role.items()))
    else:
        out.append("- 抖音签名服务：采样期间未见存活（或 soak-1 数据）")
    app = sorted((appdata / "logs").glob("app.log*"))
    n_lines = sum(len(p.read_text("utf-8", errors="replace").splitlines()) for p in app if p.exists())
    out.append(f"- app.log：{n_lines} 行（soak-1 F10：0 行）")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--soak", required=True)
    a = ap.parse_args()
    soak = Path(a.soak)
    appdata = soak / "appdata" / "OmniGrab"
    with open(soak / "summary.csv", encoding="utf-8", newline="") as fh:
        summary = list(csv.DictReader(fh))
    with open(soak / "samples.csv", encoding="utf-8", newline="") as fh:
        samples = list(csv.DictReader(fh))
    events = (soak / "events.log").read_text("utf-8", errors="replace").splitlines() if (soak / "events.log").exists() else []
    tasks = load_tasks([soak / "tasks_after_crash.json", appdata / "tasks_archive.jsonl", appdata / "tasks.json"])
    print(f"# soak 数据表（{summary[0]['ts'] if summary else '?'} → {summary[-1]['ts'] if summary else '?'}，{len(summary)} 个采样点）\n")
    for sec in (section_phases(events), section_gui(summary), section_workers(samples, summary), section_batches(tasks, events),
                section_soak2(summary, samples, tasks, appdata), section_health(appdata),
                section_sizes(summary), section_logs(appdata), section_events(events)):
        print(sec)
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
