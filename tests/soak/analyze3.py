"""Soak 3 (24 h, frozen v0.7.1) tables: everything of analyze.py plus the long-window views.

    python -X utf8 tests\\soak\\analyze3.py --soak %LOCALAPPDATA%\\Temp\\og\\soak3 [--interval 1800] > analysis_final.md

Added on top of analyze.py (imported from the same folder):

* GUI memory per instance: full-window least-squares fit, the same fit without the first 60 min after a (re)start,
  per 6-h segment of the soak clock, the idle private bytes right before every batch (MB per batch, the cleanest
  view of soak-2 N5) and a 7-day extrapolation; an hourly trajectory (private / WS / handles / threads / tasks)
* batches: start, duration, tasks, new files, skipped, failed, per platform duration
* archive / tasks.json / library.db / logs / downloads growth per 6 h; app.log rotation (app.log + .1..3)
* Douyin signing service lifetimes (start, idle exit, peak / idle tree working set) from summary.csv
* rate-limit signatures per platform in the per-task logs; health.json runs; disk free space

Pure standard library.
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze as A  # noqa: E402

f, mean, table, kb, mb, fit = A.f, A.mean, A.table, A.kb, A.mb, A.fit_per_hour
SEG_H = 6


def ep(ts: str) -> float:
    return time.mktime(time.strptime(ts, "%Y-%m-%d %H:%M:%S"))


def dhm(t: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(t)) if t else "-"


def instances(summary: list[dict]) -> list[list[dict]]:
    return A.gui_instances(summary)


def soak_t0(soak: Path, summary: list[dict]) -> float:
    try:
        return float((soak / "t0.txt").read_text("ascii").strip())
    except (OSError, ValueError):
        return ep(summary[0]["ts"]) if summary else 0.0


# ------------------------------------------------------------------------------------------- memory
def section_memory(summary: list[dict], t0: float, batch_starts: list[float]) -> str:
    out = ["## GUI 内存 / 句柄 / 线程（24 h 视角）", ""]
    rows = []
    for inst in instances(summary):
        xs = [ep(r["ts"]) for r in inst]
        if len(xs) < 3:
            continue
        start = xs[0]
        warm = [(x, r) for x, r in zip(xs, inst, strict=True) if x - start >= 3600]
        for key, label in (("gui_private_mb", "私有字节 MB"), ("gui_ws_mb", "工作集 MB"), ("gui_handles", "句柄"), ("gui_threads", "线程")):
            ys = [f(r[key]) for r in inst]
            s_all = fit(xs, ys)
            s_warm = fit([x for x, _ in warm], [f(r[key]) for _, r in warm]) if len(warm) > 2 else 0.0
            rows.append([inst[0]["gui_pid"], f"{(xs[-1] - start) / 3600:.1f} h", label, f"{ys[0]:.1f}", f"{ys[-1]:.1f}",
                         f"{min(ys):.1f} / {max(ys):.1f}", f"{s_all:+.3f} /h", f"{s_warm:+.3f} /h",
                         f"{s_warm * 168:+.1f}" if key == "gui_private_mb" else ""])
    out.append(table(["GUI pid", "时长", "指标", "首个", "最后", "最小 / 最大", "全程拟合", "启动 60 min 后拟合", "外推 7 天（后者 ×168 h）"], rows))

    # per 6-h segment of the soak clock (an instance boundary splits a segment)
    out += ["", f"### 每 {SEG_H} h 分段拟合（启动 / 重启后 60 min 内的点不计）", ""]
    srows = []
    for inst in instances(summary):
        start = ep(inst[0]["ts"])
        segs: dict[int, list[dict]] = defaultdict(list)
        for r in inst:
            x = ep(r["ts"])
            if x - start < 3600:
                continue
            segs[int((x - t0) // (SEG_H * 3600))].append(r)
        for k in sorted(segs):
            rs = segs[k]
            if len(rs) < 10:
                continue
            xs = [ep(r["ts"]) for r in rs]
            pv = [f(r["gui_private_mb"]) for r in rs]
            srows.append([f"{k * SEG_H}–{(k + 1) * SEG_H} h", inst[0]["gui_pid"], len(rs), f"{pv[0]:.1f} → {pv[-1]:.1f}",
                          f"{fit(xs, pv):+.3f}", f"{fit(xs, [f(r['gui_handles']) for r in rs]):+.2f}",
                          f"{min(f(r['gui_handles']) for r in rs):.0f}–{max(f(r['gui_handles']) for r in rs):.0f}",
                          f"{min(f(r['gui_threads']) for r in rs):.0f}–{max(f(r['gui_threads']) for r in rs):.0f}"])
    out.append(table(["分段", "GUI pid", "点数", "私有 MB 首→末", "私有 MB/h", "句柄 /h", "句柄范围", "线程范围"], srows))

    # idle private bytes right before each batch (same instance), MB per batch
    out += ["", "### 每批开始前一刻的空闲私有字节（N5 视角：MB / 批）", ""]
    brows = []
    for inst in instances(summary):
        xs = [ep(r["ts"]) for r in inst]
        start = xs[0]
        pts = []
        for b in batch_starts:
            if not (start + 3600 <= b <= xs[-1]):
                continue
            prev = [r for x, r in zip(xs, inst, strict=True) if x < b - 5]
            if prev:
                pts.append((b, f(prev[-1]["gui_private_mb"]), f(prev[-1]["gui_handles"]), f(prev[-1]["gui_threads"])))
        if len(pts) < 3:
            continue
        idx = list(range(len(pts)))
        per_batch = fit([i * 3600 for i in idx], [p[1] for p in pts])      # slope per "hour" with x = batch index
        per_h = fit([p[0] for p in pts], [p[1] for p in pts])
        brows.append([inst[0]["gui_pid"], len(pts), f"{pts[0][1]:.1f} → {pts[-1][1]:.1f}", f"{per_batch:+.3f}", f"{per_h:+.3f}",
                      f"{per_h * 168:+.1f}", f"{pts[0][2]:.0f} → {pts[-1][2]:.0f}", f"{pts[0][3]:.0f} → {pts[-1][3]:.0f}"])
        out_pts = ", ".join(f"{dhm(p[0])[6:]} {p[1]:.1f}" for p in pts)
        brows.append(["", "", "", "", "", "", "", out_pts[:600]])
    out.append(table(["GUI pid", "批数（启动 60 min 后）", "空闲私有 MB 首→末", "MB / 批", "MB / h", "外推 7 天 MB", "句柄", "线程 / 序列"], brows))

    # hourly trajectory
    out += ["", "### 每小时轨迹（soak 时钟）", ""]
    hrows = []
    if summary:
        end = ep(summary[-1]["ts"])
        h = 0
        while t0 + h * 3600 <= end + 60:
            target = t0 + h * 3600
            r = min(summary, key=lambda r: abs(ep(r["ts"]) - target))
            fin = f(r["tasks_done"]) + f(r["tasks_failed"]) + f(r["tasks_other"]) + f(r.get("archive_lines"))
            hrows.append([f"+{h} h", r["ts"][5:16], r.get("gui_pid") or "-", r.get("gui_private_mb") or "-", r.get("gui_ws_mb") or "-",
                          r.get("gui_handles") or "-", r.get("gui_threads") or "-", f"{f(r.get('gui_cpu_s')):.0f}", int(fin), r["tasks_total"],
                          r.get("archive_lines") or 0, r["dl_files"], f"{f(r['dl_bytes']) / 1e9:.2f}", r.get("disk_free_gb") or "",
                          r.get("app_log_files") or "", kb(r.get("app_logs_total_b") or 0)])
            h += 1
    out.append(table(["时刻", "时间", "GUI", "私有 MB", "WS MB", "句柄", "线程", "CPU s", "已结束任务", "tasks.json", "归档行",
                      "下载文件", "下载 GB", "剩余 GB", "app.log* 个数", "app.log* 大小"], hrows))
    return "\n".join(out)


# ------------------------------------------------------------------------------------------- batches
def batch_list(tasks: dict[str, dict], interval: float) -> list[list[dict]]:
    ts = sorted((t for t in tasks.values() if f(t.get("started"))), key=lambda d: f(d.get("started")))
    batches: list[list[dict]] = []
    for t in ts:
        st = f(t.get("started"))
        if batches and st - f(batches[-1][0].get("started")) < interval * 0.6:
            batches[-1].append(t)
        else:
            batches.append([t])
    return batches


def section_batches(batches: list[list[dict]]) -> str:
    out = ["## 每批自动更新（tasks.json + tasks_archive.jsonl）", ""]
    rows = []
    per_plat: dict[str, list[float]] = defaultdict(list)
    for i, b in enumerate(batches, 1):
        start = min(f(t.get("started")) for t in b)
        end = max(f(t.get("ended")) for t in b)
        st = defaultdict(int)
        for t in b:
            st[t.get("status")] += 1
            if t.get("ended"):
                per_plat[(t.get("spec") or {}).get("platform", "?")].append(f(t.get("ended")) - f(t.get("started")))
        durs = {(t.get("spec") or {}).get("platform", "?")[:2]: f(t.get("ended")) - f(t.get("started")) for t in b if t.get("ended")}
        rows.append([i, dhm(start), f"{end - start:.0f} s" if end >= start else "-", len(b),
                     sum(int(t.get("ok") or 0) for t in b), sum(int(t.get("skip") or 0) for t in b), sum(int(t.get("fail") or 0) for t in b),
                     sum(1 for t in b if t.get("interrupted")), ", ".join(f"{k}={v}" for k, v in sorted(st.items())),
                     " ".join(f"{k}{v:.0f}" for k, v in sorted(durs.items()))])
    out.append(table(["批", "开始", "用时", "任务", "新文件", "已存在", "失败", "中断", "状态", "各平台用时 s"], rows))
    gaps = [min(f(t.get("started")) for t in b2) - min(f(t.get("started")) for t in b1) for b1, b2 in zip(batches, batches[1:], strict=False)]
    if gaps:
        out += ["", "批间隔（min）：" + " ".join(f"{g / 60:.0f}" for g in gaps)]
    out += ["", "各平台任务用时（s）：", ""]
    out.append(table(["平台", "次数", "中位数", "最大", "合计"],
                     [[p, len(v), f"{sorted(v)[len(v) // 2]:.0f}", f"{max(v):.0f}", f"{sum(v):.0f}"] for p, v in sorted(per_plat.items())]))
    return "\n".join(out)


# ------------------------------------------------------------------------------------------- growth
def section_growth(summary: list[dict], t0: float, appdata: Path) -> str:
    out = ["## 每 6 h 增长（文件 / 磁盘）", ""]
    keys = [("tasks_json_b", "tasks.json", kb), ("archive_b", "tasks_archive.jsonl", kb), ("library_db_b", "library.db", kb),
            ("library_wal_b", "library.db-wal", kb), ("logs_total_b", "logs\\ 合计", kb), ("app_logs_total_b", "app.log*", kb),
            ("dl_bytes", "downloads", mb)]
    marks = []
    if summary:
        end = ep(summary[-1]["ts"])
        k = 0
        while t0 + k * SEG_H * 3600 <= end + 60:
            target = t0 + k * SEG_H * 3600
            marks.append((f"+{k * SEG_H} h", min(summary, key=lambda r: abs(ep(r["ts"]) - target))))
            k += 1
        if marks and marks[-1][1] is not summary[-1]:
            marks.append(("结束", summary[-1]))
    rows = []
    for key, label, fmt in keys:
        rows.append([label] + [fmt(r.get(key) or 0) for _, r in marks])
    for key, label in (("tasks_total", "tasks.json 任务数"), ("archive_lines", "归档行数"), ("logs_files", "logs 文件数"),
                       ("dl_files", "下载文件数"), ("part_files", ".part"), ("app_log_files", "app.log* 个数"), ("disk_free_gb", "剩余 GB")):
        rows.append([label] + [r.get(key) or 0 for _, r in marks])
    out.append(table(["项目"] + [m for m, _ in marks], rows))
    # app.log rotation now
    out += ["", "### app.log 轮转（RotatingFileHandler 1 MB × 3）", ""]
    arows = []
    for p in sorted((appdata / "logs").glob("app.log*")):
        try:
            lines = p.read_text("utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        first = lines[0][:19] if lines else ""
        last = lines[-1][:19] if lines else ""
        arows.append([p.name, p.stat().st_size, len(lines), first, last])
    out.append(table(["文件", "字节", "行数", "第一行时间", "最后一行时间"], arows) if arows else "（没有 app.log*）")
    rot = []
    prev = None
    for r in summary:
        v = r.get("app_log_files")
        if v != prev:
            rot.append(f"{r['ts'][5:16]} → {v} 个 / {kb(r.get('app_logs_total_b') or 0)}")
            prev = v
    out += ["", "app.log* 个数变化：" + "；".join(rot[:20])]
    # logger / level histogram of app.log*
    hist = defaultdict(int)
    for p in sorted((appdata / "logs").glob("app.log*")):
        for ln in p.read_text("utf-8", errors="replace").splitlines():
            m = re.match(r"^\S+ \S+ (\w+)\s+([\w.]+):", ln)
            if m:
                hist[(m.group(1), m.group(2))] += 1
    if hist:
        out += ["", table(["级别", "logger", "行数"], [[a, b, n] for (a, b), n in sorted(hist.items(), key=lambda kv: -kv[1])[:20]])]
    return "\n".join(out)


# ------------------------------------------------------------------------------------------- douyin
def section_douyin(summary: list[dict], samples: list[dict], soak: Path, appdata: Path) -> str:
    out = ["## 抖音签名服务（每 6 h 一次 --cli）", ""]
    runs: list[list[dict]] = []
    prev = False
    for r in summary:
        alive = r.get("dy_service_alive") == "1"
        if alive and not prev:
            runs.append([])
        if alive:
            runs[-1].append(r)
        prev = alive
    rows = []
    for rs in runs:
        ws = [f(r.get("dy_tree_ws_mb")) for r in rs]
        idle = ws[2:] if len(ws) > 3 else ws
        pid = rs[0].get("dy_service_pid")
        rows.append([pid, rs[0]["ts"][5:19], rs[-1]["ts"][5:19], f"{(ep(rs[-1]['ts']) - ep(rs[0]['ts'])) / 60:.1f} min", len(rs),
                     f"{max(ws):.0f}", f"{mean(idle):.0f}"])
    out.append(table(["服务 pid", "首个存活采样", "最后存活采样", "存活", "点数", "树工作集峰值 MB", "空转均值 MB"], rows) if rows else "采样期间未见服务存活")
    cli = []
    for p in sorted((soak / "logs").glob("douyin_cli_*.rc")):
        tag = p.stem.replace("douyin_cli_", "")
        n = len([x for x in (soak / "dl_dy" / tag).rglob("*") if x.is_file() and x.suffix not in (".part", ".json")]) if (soak / "dl_dy" / tag).exists() else 0
        cli.append([tag, p.read_text("ascii", errors="replace").strip(), n, (soak / "logs" / f"douyin_cli_{tag}.err").stat().st_size
                    if (soak / "logs" / f"douyin_cli_{tag}.err").exists() else "-"])
    if cli:
        out += ["", table(["--cli 运行", "退出码", "文件", "stderr 字节"], cli)]
    dl = appdata / "logs" / "dy_service.log"
    if dl.exists():
        out += ["", "dy_service.log：", "", "```"] + dl.read_text("utf-8", errors="replace").splitlines()[-20:] + ["```"]
    return "\n".join(out)


# ------------------------------------------------------------------------------------------- rate limits
RL_PATS = {"429": re.compile(r"\b429\b|Too Many Requests", re.I), "412": re.compile(r"\b412\b"), "403": re.compile(r"\b403\b"),
           "-352": re.compile(r"-352"), "rate limit / Waiting": re.compile(r"rate.?limit|Waiting for", re.I),
           "限流 / 风控 / 冷却": re.compile(r"限流|风控|冷却"), "暂缓": re.compile(r"暂缓"), "Traceback": re.compile(r"Traceback")}


def section_ratelimit(appdata: Path) -> str:
    out = ["## 限流 / 平台错误（每任务日志，按平台）", ""]
    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    tasks_hit: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    n_logs: dict[str, int] = defaultdict(int)
    for p in sorted((appdata / "logs").rglob("*.log")):
        if p.parent.name[:2] != "20":
            continue
        parts = p.stem.split("_")
        plat = parts[1] if len(parts) > 2 else "?"
        n_logs[plat] += 1
        try:
            txt = p.read_text("utf-8", errors="replace")
        except OSError:
            continue
        for k, pat in RL_PATS.items():
            c = len(pat.findall(txt))
            if c:
                counts[plat][k] += c
                tasks_hit[plat][k] += 1
    rows = [[pl, n_logs[pl]] + [f"{counts[pl][k]} / {tasks_hit[pl][k]}" if counts[pl][k] else "0" for k in RL_PATS] for pl in sorted(n_logs)]
    out.append(table(["平台", "任务日志"] + list(RL_PATS), rows))
    out += ["", "（格式：命中行次数 / 命中的任务日志数）"]
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--soak", required=True)
    ap.add_argument("--interval", type=float, default=1800.0)
    a = ap.parse_args()
    soak = Path(a.soak)
    appdata = soak / "appdata" / "OmniGrab"
    with open(soak / "summary.csv", encoding="utf-8", newline="") as fh:
        summary = [r for r in csv.DictReader(fh) if r.get("ts")]
    with open(soak / "samples.csv", encoding="utf-8", newline="") as fh:
        samples = list(csv.DictReader(fh))
    events = (soak / "events.log").read_text("utf-8", errors="replace").splitlines() if (soak / "events.log").exists() else []
    tasks = A.load_tasks([soak / "tasks_after_crash.json", appdata / "tasks_archive.jsonl", appdata / "tasks.json"])
    t0 = soak_t0(soak, summary)
    batches = batch_list(tasks, a.interval)
    bstarts = [min(f(t.get("started")) for t in b) for b in batches]
    print(f"# soak 3 数据表（{summary[0]['ts'] if summary else '?'} → {summary[-1]['ts'] if summary else '?'}，{len(summary)} 个采样点，"
          f"soak 起点 {dhm(t0)}，{len(batches)} 批 / {len(tasks)} 个任务）\n")
    for sec in (A.section_phases(events), section_memory(summary, t0, bstarts), A.section_gui(summary), A.section_workers(samples, summary),
                section_batches(batches), section_ratelimit(appdata), section_douyin(summary, samples, soak, appdata),
                A.section_soak2(summary, samples, tasks, appdata), A.section_health(appdata), section_growth(summary, t0, appdata),
                A.section_sizes(summary), A.section_logs(appdata), A.section_events(events)):
        print(sec)
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
