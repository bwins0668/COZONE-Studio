"""Fast soak (v0.9): does the GUI process grow per subscription batch?  ~100 automatic batches in < 30 min,
no network, one command with an exit status.  Replaces the 24-hour soak for this question (which would have
seen 48 batches).

    python -X utf8 tests\\soak\\fast_soak.py                       # HEAD, 100 batches, every 12 s
    python -X utf8 tests\\soak\\fast_soak.py --ref <commit> --batches 100 --interval 12
    python -X utf8 tests\\soak\\fast_soak.py --analyze <work dir>  # rebuild the verdict / report of a run
    python -X utf8 tests\\soak\\fast_soak.py --src . --bt 2 --bt-mb 16   # v0.14: + a BT batch (127.0.0.1 only)

Exit status: 0 PASS (no growth beyond the criterion) | 1 FAIL (leak) | 2 inconclusive (the run did not complete:
GUI died, batches missing, a task failed) | 3 harness error.

How (all under ``--work``, default ``%LOCALAPPDATA%\\Temp\\og\\fastsoak\\<time>``):

* ``git archive <ref>`` -> ``src`` (never the live working tree: other people edit it while this runs);
* ``appdata`` (APPDATA) prepared through the snapshot's own Settings / SubscriptionStore API: 6 subscriptions
  (one per platform except 抖音), automatic updates on, health probes / update checks / tray balloons off,
  ``archive_keep`` small so the task list reaches its steady size after a few batches;
* ``inject\\sitecustomize.py`` (= ``fast_soak_site.py``) on PYTHONPATH: workers run a fake engine (each task
  "lists" ~1 s, every 5th run of a subscription adds 1-2 posts of 3 small files + caption), the GUI ticks every
  second with ``OG_SUB_INTERVAL_SEC`` = ``--interval`` and records idle metrics at every batch start
  (``gui_batches.jsonl``: gc'd private bytes, handles, GDI / USER objects, threads, Qt objects, tracemalloc
  traced bytes from batch 10) plus a tracemalloc snapshot right before the growth window and at its end;
* ``python -m cozone --tray`` from the snapshot (real Windows platform plugin, hidden in the tray) +
  ``sample.py`` every 5 s; after batch ``--batches`` + 1 started and finished: ``--quit``, then the analysis.
* every child runs with ``OG_BT_LOOPBACK=1`` (v0.14): a BitTorrent session of the soak never leaves 127.0.0.1.
* ``--bt N`` (v0.14, a tree with BT: ``--src`` of the working tree or a v0.14+ ``--ref``): ``bt_soak_seed.py`` runs
  a 127.0.0.1 tracker and loopback seeders (``<work>\\bt``); at every automatic batch the GUI also adds N new magnets
  of ``--bt-mb`` MiB each through its input box (real BT engine in the workers; DHT / 本地发现 / UPnP off, the 须知
  confirmed, no file list).  The run is inconclusive when a BT task fails or fewer than (added - N) of them finished.

Criterion (``CRITERIA``): over the records taken after 20 .. N completed batches (warm-up excluded) the
least-squares slope per batch of private bytes <= 50 KB, handles <= 0.2, GDI and USER objects <= 0.1 each;
threads and main-window QObjects (median of the last 5 vs the first 5 records) +2 / +10 at most; Python heap:
blocks smaller than 256 KB alive at the last snapshot minus those at the first one, per batch, <= 10 KB (big
single blocks are left out: a dict / list table that is reallocated while tracing -- e.g. the interpreter's
interned-string dict -- shows up as a whole "new" block even though the old one was freed).  When the snapshots
show such a big block appearing, the single largest one-batch step of private bytes (if it is at least half that
size) is discounted from the private-bytes slope -- once, reported with the raw slope (on HEAD of v0.8 the
interned-string table doubled once around batch 83: +1.9 MB in one batch).  Any metric over its limit = leak
(exit 1).  The report lists the largest tracemalloc growth by traceback either way.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tarfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
SITE = HERE / "fast_soak_site.py"
SAMPLER = HERE / "sample.py"

# one fake subscription per platform (抖音 left out: its signing service is a separate scenario)
SUBSCRIPTIONS = [
    ("instagram", "https://www.instagram.com/og_soak_ig/"),
    ("x", "https://x.com/og_soak_x"),
    ("threads", "https://www.threads.com/@og_soak_th"),
    ("tiktok", "https://www.tiktok.com/@og_soak_tt"),
    ("weibo", "https://weibo.com/u/7000000001"),
    ("bilibili", "https://space.bilibili.com/700000001"),
]

WARMUP = 20                       # completed batches excluded from the growth window
# metric -> (label, unit scale, limit, kind): "slope" = least-squares slope per batch (in unit),
# "delta" = median of the last 5 records minus median of the first 5 (in unit)
CRITERIA = {
    "private_b": ("私有字节", 1024.0, 50.0, "slope", "KB / 批"),
    "handles": ("句柄", 1.0, 0.2, "slope", "个 / 批"),
    "gdi": ("GDI 对象", 1.0, 0.1, "slope", "个 / 批"),
    "user": ("USER 对象", 1.0, 0.1, "slope", "个 / 批"),
    "py_threads": ("Python 线程", 1.0, 2.0, "delta", "个（末 5 批 − 首 5 批）"),
    "qt_objects": ("主窗口 QObject", 1.0, 10.0, "delta", "个（末 5 批 − 首 5 批）"),
}
# Python heap from the two tracemalloc snapshots (see the module docstring)
PY_SMALL_LIMIT_KB = 10.0
BIG_BLOCK = 256 * 1024
INFO = {
    "traced_b": ("Python 堆（tracemalloc 总量，含大块）", 1024.0, "KB / 批"),
    "gc_objects": ("gc 对象", 1.0, "个 / 批"),
    "ws_b": ("工作集", 1024.0, "KB / 批"),
    "qt_widgets": ("Qt 控件", 1.0, "个 / 批"),
    "sched_tasks": ("调度器任务数", 1.0, "个 / 批"),
}

PREPARE = r"""
import json, sys
from cozone.core.settings import Settings, app_dir
from cozone.core.subscriptions import SubscriptionStore
cfg = json.loads(sys.argv[1])
s = Settings()
s.out_dir = cfg["out"]
s.sub_auto_hours = 1
s.sub_last_auto_run = 0.0
s.health_probe = False
s.check_updates = False
if hasattr(s, "auto_update_kernel"):
    s.auto_update_kernel = False
s.tray_notify = cfg["balloons"]
s.minimize_to_tray = True
s.max_tasks = 6
s.incremental = True
s.stop_on_existing = 10
s.restore_tasks = True
s.autostart = False
if hasattr(s, "archive_keep"):
    s.archive_keep = cfg["archive_keep"]
if cfg.get("bt"):
    try:
        from cozone.gui.bt_notice import NOTICE_VERSION
    except Exception:
        NOTICE_VERSION = 1
    s.bt_dht = s.bt_lsd = s.bt_upnp = False
    s.bt_pick_files = s.bt_keep_awake = False
    s.bt_notice_ack = NOTICE_VERSION
    s.limits["bt"] = max(2, int(cfg["bt"]))
s.save()
store = SubscriptionStore.load()
for p, url in cfg["subs"]:
    sub, created = store.add(url, name=f"soak-{p}")
    if sub is None:
        raise SystemExit(f"not subscribable: {url}")
print(json.dumps({"appdata": str(app_dir()), "subs": len(store)}))
"""


# ---------------------------------------------------------------- analysis (pure: tests/test_fast_soak.py)
def ols_slope(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / sxx


def load_jsonl(path: Path) -> list[dict]:
    out = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def batch_records(events: list[dict]) -> list[dict]:
    """``batch`` records by batch number (the last record of a number wins), with ``done`` = completed batches
    before the measurement (record k is taken when batch k starts, i.e. after k - 1 batches)."""
    by: dict[int, dict] = {}
    for e in events:
        if e.get("event") == "batch" and isinstance(e.get("batch"), int):
            by[e["batch"]] = dict(e, done=e["batch"] - 1)
    return [by[k] for k in sorted(by)]


def evaluate(records: list[dict], batches: int, warmup: int = WARMUP, py_small: dict | None = None) -> dict:
    """-> {"verdict": PASS | FAIL | INCONCLUSIVE, "rows": [...], "reasons": [...], "window": (a, b), "n": n}.
    ``py_small``: :func:`tracemalloc_growth`'s ``small`` ({"per_batch_kb", "first_kb", "last_kb"}) or None."""
    window = [r for r in records if warmup <= r["done"] <= batches]
    reasons: list[str] = []
    rows: list[dict] = []
    if not records or records[-1]["done"] < batches:
        got = records[-1]["done"] if records else 0
        reasons.append(f"只完成了 {got} / {batches} 批")
    if len(window) < max(10, (batches - warmup) // 2):
        reasons.append(f"增长窗口只有 {len(window)} 个记录")
    fail = []
    for key, (label, scale, limit, kind, unit) in CRITERIA.items():
        pts = [(r["done"], r[key]) for r in window if isinstance(r.get(key), (int, float))]
        if len(pts) < 5:
            rows.append({"key": key, "label": label, "value": None, "limit": limit, "unit": unit, "ok": None,
                         "first": None, "last": None})
            continue
        xs, ys = [p[0] for p in pts], [p[1] / scale for p in pts]
        first, last = statistics.median(ys[:5]), statistics.median(ys[-5:])
        value = ols_slope(xs, ys) if kind == "slope" else last - first
        row = {"key": key, "label": label, "value": value, "limit": limit, "unit": unit, "first": first,
               "last": last, "kind": kind}
        one_off = float((py_small or {}).get("big_new_kb") or 0.0)
        if key == "private_b" and one_off >= BIG_BLOCK / 1024:
            # a single big block that tracemalloc saw appear (the interned-string dict doubling once, ...) shows up
            # as one step of about its size: discount that one step, report it, judge the rest
            d, i = max((ys[j + 1] - ys[j], j) for j in range(len(ys) - 1))
            if d >= 0.5 * one_off:
                cut = min(d, one_off)
                row.update(raw=value, value=ols_slope(xs, ys[:i + 1] + [y - cut for y in ys[i + 1:]]),
                           note=f"已扣除完成第 {xs[i + 1]} 批时 {cut:.0f} KB 的一次性跳变（快照中新出现的 ≥ 256 KB "
                                f"单块），未扣除时 {value:+.2f} KB / 批")
                value = row["value"]
        ok = value <= limit
        row["ok"] = ok
        rows.append(row)
        if not ok:
            fail.append(f"{label} {value:+.2f} {unit} > {limit}")
    label = "Python 堆小块（< 256 KB，首末快照）"
    if py_small and py_small.get("per_batch_kb") is not None:
        value = float(py_small["per_batch_kb"])
        ok = value <= PY_SMALL_LIMIT_KB
        rows.append({"key": "py_small", "label": label, "value": value, "limit": PY_SMALL_LIMIT_KB,
                     "unit": "KB / 批", "ok": ok, "first": py_small.get("first_kb"),
                     "last": py_small.get("last_kb"), "kind": "snapshot"})
        if not ok:
            fail.append(f"{label} {value:+.2f} KB / 批 > {PY_SMALL_LIMIT_KB}")
    else:
        rows.append({"key": "py_small", "label": label, "value": None, "limit": PY_SMALL_LIMIT_KB,
                     "unit": "KB / 批", "ok": None, "first": None, "last": None, "kind": "snapshot"})
    for key, (label, scale, unit) in INFO.items():
        pts = [(r["done"], r[key]) for r in window if isinstance(r.get(key), (int, float))]
        if len(pts) >= 5:
            xs, ys = [p[0] for p in pts], [p[1] / scale for p in pts]
            rows.append({"key": key, "label": label, "value": ols_slope(xs, ys), "limit": None, "unit": unit,
                         "ok": None, "first": statistics.median(ys[:5]), "last": statistics.median(ys[-5:]),
                         "kind": "slope"})
    # a run that did not get through its batches cannot convict or acquit (warm-up growth dominates a short window)
    verdict = "INCONCLUSIVE" if reasons else ("FAIL" if fail else "PASS")
    return {"verdict": verdict, "rows": rows, "reasons": fail + reasons,
            "window": (window[0]["done"], window[-1]["done"]) if window else None, "n": len(window)}


def _snap_batch(path: Path) -> int | None:
    try:
        return int(path.stem.rsplit("_", 1)[1])
    except (IndexError, ValueError):
        return None


def tracemalloc_growth(snap_dir: Path, top: int = 12) -> dict:
    """Largest growth between the first and the last dumped snapshot (by traceback), per interval (by line), and
    ``small``: bytes in blocks < ``BIG_BLOCK`` at the last snapshot minus the first, per batch in between."""
    import tracemalloc

    files = sorted(snap_dir.glob("snap_*.pickle"))
    out: dict = {"snapshots": [f.name for f in files], "total": [], "intervals": [], "small": None, "big": []}
    if len(files) < 2:
        return out
    flt = [tracemalloc.Filter(False, tracemalloc.__file__), tracemalloc.Filter(False, "<frozen importlib._bootstrap>"),
           tracemalloc.Filter(False, "<frozen importlib._bootstrap_external>"), tracemalloc.Filter(False, "<unknown>"),
           tracemalloc.Filter(False, "*sitecustomize.py")]
    snaps = [tracemalloc.Snapshot.load(str(f)).filter_traces(flt) for f in files]
    b0, b1 = _snap_batch(files[0]), _snap_batch(files[-1])
    small = [sum(t.size for t in s.traces if t.size < BIG_BLOCK) for s in (snaps[0], snaps[-1])]
    if b0 is not None and b1 is not None and b1 > b0:
        out["small"] = {"per_batch_kb": (small[1] - small[0]) / 1024 / (b1 - b0), "first_kb": small[0] / 1024,
                        "last_kb": small[1] / 1024, "batches": b1 - b0}
    big0 = sum(t.size for t in snaps[0].traces if t.size >= BIG_BLOCK)
    out["big"] = [{"size_kb": t.size / 1024, "where": f"{t.traceback[-1].filename}:{t.traceback[-1].lineno}"}
                  for t in snaps[-1].traces if t.size >= BIG_BLOCK]
    out["big_first_kb"] = big0 / 1024
    if out["small"] is not None:
        out["small"]["big_new_kb"] = max(0.0, sum(b["size_kb"] for b in out["big"]) - big0 / 1024)

    def fmt_tb(tb) -> list[str]:
        lines = []
        for fr in list(tb)[-6:]:
            fn = fr.filename.replace("\\", "/")
            for marker, prefix in (("/src/cozone/", "cozone/"), ("/src/omnigrab/", "cozone/"), ("/inject/", "soak:"), ("/site-packages/", ""),
                                   ("/Lib/", "")):
                if marker in fn:
                    fn = prefix + fn.split(marker, 1)[1]
                    break
            lines.append(f"{fn}:{fr.lineno}")
        return lines

    for st in snaps[-1].compare_to(snaps[0], "traceback")[:top]:
        out["total"].append({"size_kb": st.size_diff / 1024, "count": st.count_diff, "tb": fmt_tb(st.traceback)})
    for a, b, fa, fb in zip(snaps, snaps[1:], files, files[1:], strict=False):
        stats = b.compare_to(a, "lineno")[:5]
        out["intervals"].append({"from": fa.stem, "to": fb.stem,
                                 "top": [{"size_kb": s.size_diff / 1024, "count": s.count_diff,
                                          "where": fmt_tb(s.traceback)[-1] if len(s.traceback) else "?"}
                                         for s in stats]})
    return out


def sampler_summary(summary_csv: Path) -> dict:
    out: dict = {}
    try:
        rows = list(csv.DictReader(io.StringIO(summary_csv.read_text(encoding="utf-8", errors="replace"))))
    except OSError:
        return out

    def col(name):
        vals = []
        for r in rows:
            try:
                vals.append(float(r.get(name) or ""))
            except ValueError:
                pass
        return vals

    for name in ("gui_private_mb", "gui_ws_mb", "gui_handles", "gui_threads", "n_workers", "dl_files"):
        v = col(name)
        if v:
            out[name] = (min(v), max(v), v[0], v[-1])
    out["samples"] = len(rows)
    return out


def write_report(work: Path, meta: dict, result: dict, growth: dict, timing: dict, sampler: dict,
                 workers: dict, path: Path) -> None:
    def num(v, nd=2):
        return "–" if v is None else f"{v:+.{nd}f}" if isinstance(v, float) else str(v)

    win = result["window"] or ("–", "–")
    platform_mode = "离屏 offscreen" if meta.get("offscreen") else "真实 Windows 平台插件、托盘隐藏"
    copied = str(meta.get("sha", "")).startswith("(copy of")      # --src: a copy of a working tree, no commit
    title = f"源码副本 {meta.get('version') or ''}".rstrip() if copied else \
        f"{meta.get('ref')}（{meta.get('sha', '')[:9]}）"
    tested = (f"`{meta.get('ref')}` 的副本（--src，未提交的工作区）" if copied
              else f"`git archive {meta.get('ref')}` 快照")
    lines = [f"# 快速 soak：{title} — {result['verdict']}", ""]
    lines += [
        f"- 时间：{meta.get('started')} → {meta.get('ended')}（{meta.get('minutes', 0):.1f} 分钟），"
        f"工作目录 `{work}`",
        f"- 被测：{tested}，`python -m cozone --tray`（{platform_mode}），"
        f"独立 APPDATA；{len(SUBSCRIPTIONS)} 个订阅（{'、'.join(p for p, _ in SUBSCRIPTIONS)}），"
        f"自动更新间隔 {meta.get('interval')} 秒，假引擎（不联网：每个任务约 1 秒列表，每个订阅每 "
        f"{meta.get('new_every')} 次运行新增 1–2 个作品 × 3 个小文件 + 文案）",
        f"- 批次：计划 {meta.get('batches')} 批，记录 {timing.get('records', 0)} 个批前空闲点，"
        f"完成 {timing.get('done', 0)} 批；每批耗时中位数 {timing.get('median_s', 0):.1f} 秒"
        f"（最长 {timing.get('max_s', 0):.1f} 秒）；任务 {workers.get('runs', 0)} 个，"
        f"新增作品 {workers.get('new_posts', 0)} 个；退出：{meta.get('quit', '–')}",
    ]
    if workers.get("bt"):
        bt = workers["bt"]
        states = "，".join(f"{k} {v}" for k, v in sorted(bt["status"].items())) or "–"
        lines.append(f"- BT 批次：每批 {meta.get('bt')} 个磁力（各 {meta.get('bt_mb')} MiB，127.0.0.1 上的 Tracker 和"
                     f"做种进程），共请求 {bt['magnets']} 个、加入 {bt['added']} 个；结束时 BT 任务：{states}")
    lines += [
        f"- 判定窗口：完成 {win[0]}–{win[1]} 批后的 {result['n']} 个空闲点"
        f"（前 {meta.get('warmup', WARMUP)} 批为预热，不计）",
        "",
        "## 判定",
        "",
        "| 指标 | 首 5 点中位数 | 末 5 点中位数 | 增长 | 上限 | 结论 |",
        "|---|---|---|---|---|---|",
    ]
    for r in result["rows"]:
        if r["limit"] is None:
            continue
        unit_first = " MB" if r["key"] in ("private_b", "traced_b", "py_small") else ""
        scale = 1024.0 if unit_first else 1.0
        first = None if r["first"] is None else r["first"] / scale
        last = None if r["last"] is None else r["last"] / scale
        verdict = "–" if r["ok"] is None else ("通过" if r["ok"] else "**超限**")
        lines.append(f"| {r['label']} | {'–' if first is None else f'{first:.2f}{unit_first}'} | "
                     f"{'–' if last is None else f'{last:.2f}{unit_first}'} | {num(r['value'])} {r['unit']} | "
                     f"{r['limit']} | {verdict} |")
    for r in result["rows"]:
        if r.get("note"):
            lines += ["", f"{r['label']}：{r['note']}。"]
    lines += ["", "（Python 堆小块一行的「首 / 末」是两个快照里 < 256 KB 的分配总量。）", "",
              "参考（不参与判定）：", "", "| 指标 | 首 5 点中位数 | 末 5 点中位数 | 斜率 |", "|---|---|---|---|"]
    for r in result["rows"]:
        if r["limit"] is not None:
            continue
        lines.append(f"| {r['label']} | {r['first']:.1f} | {r['last']:.1f} | {num(r['value'])} {r['unit']} |")
    why = "（" + "；".join(result["reasons"]) + "）" if result["reasons"] else ""
    lines += ["", f"**结论：{result['verdict']}**{why}", ""]
    lines += ["## tracemalloc：首个与最后一个快照之间增长最多的分配（按调用栈）", ""]
    if growth.get("total"):
        lines.append(f"快照：{', '.join(growth['snapshots'])}（tracemalloc 从第 {meta.get('trace_from')} 批开始记录）")
        lines.append("")
        for i, g in enumerate(growth["total"], 1):
            lines.append(f"{i}. {g['size_kb']:+.1f} KB，{g['count']:+d} 块 — " + " ← ".join(reversed(g["tb"])))
        lines += ["", "按行汇总增长最多的位置：", ""]
        for iv in growth["intervals"]:
            tops = "；".join(f"{t['where']} {t['size_kb']:+.1f} KB" for t in iv["top"][:3])
            lines.append(f"- {iv['from']} → {iv['to']}：{tops}")
        if growth.get("big"):
            bigs = "；".join(f"{b['where'].replace(chr(92), '/').rsplit('/', 1)[-1]} {b['size_kb']:.0f} KB"
                            for b in growth["big"][:5])
            lines += ["", f"≥ 256 KB 的单块（不计入判定；首个快照中共 {growth.get('big_first_kb', 0):.0f} KB）："
                      f"{bigs}"]
    else:
        lines.append("（没有两个以上的快照）")
    lines += ["", "## 采样器（sample.py，每 5 秒）", ""]
    names = {"gui_private_mb": "GUI 私有 MB", "gui_ws_mb": "GUI 工作集 MB", "gui_handles": "GUI 句柄",
             "gui_threads": "GUI 线程", "n_workers": "worker 进程数", "dl_files": "下载目录文件数"}
    lines += ["| 指标 | 最小 | 最大 | 首个 | 最后 |", "|---|---|---|---|---|"]
    for k, label in names.items():
        if k in sampler:
            mn, mx, f, la = sampler[k]
            lines.append(f"| {label} | {mn:g} | {mx:g} | {f:g} | {la:g} |")
    lines += ["", f"采样点 {sampler.get('samples', 0)} 个。原始数据：`gui_batches.jsonl`、`workers.jsonl`、"
              "`summary.csv`、`samples.csv`、`tracemalloc/`、`gui.log`。", "",
              "复现：`python -X utf8 tests\\soak\\fast_soak.py --ref <提交> --batches "
              f"{meta.get('batches')} --interval {meta.get('interval')}`"
              "（退出码 0 = 通过，1 = 泄漏，2 = 无法判断）。", ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def analyze(work: Path, report: Path | None = None) -> int:
    meta = json.loads((work / "soak.json").read_text(encoding="utf-8"))
    events = load_jsonl(work / "gui_batches.jsonl")
    records = batch_records(events)
    batches = int(meta["batches"])
    growth = tracemalloc_growth(work / "tracemalloc")
    result = evaluate(records, batches, int(meta.get("warmup", WARMUP)), growth.get("small"))
    starts = {e["batch"]: e["t"] for e in events if e.get("event") == "batch" and isinstance(e.get("batch"), int)}
    dones = {e["batch"]: e["t"] for e in events if e.get("event") == "done" and isinstance(e.get("batch"), int)}
    durs = [dones[b] - starts[b] for b in dones if b in starts]
    timing = {"records": len(records), "done": len(dones), "median_s": statistics.median(durs) if durs else 0.0,
              "max_s": max(durs) if durs else 0.0}
    wk = load_jsonl(work / "workers.jsonl")
    workers = {"runs": len(wk), "new_posts": sum(int(w.get("new_posts") or 0) for w in wk)}
    if meta.get("failed_tasks"):
        result["reasons"].append(f"{meta['failed_tasks']} 个任务失败")
        if result["verdict"] == "PASS":
            result["verdict"] = "INCONCLUSIVE"
    if meta.get("gui_died"):
        result["reasons"].append("GUI 进程提前退出")
        if result["verdict"] == "PASS":
            result["verdict"] = "INCONCLUSIVE"
    if int(meta.get("bt") or 0) > 0:
        workers["bt"] = bt_summary(work)
        why = bt_reasons(workers["bt"], int(meta["bt"]))
        result["reasons"] += why
        if why and result["verdict"] == "PASS":
            result["verdict"] = "INCONCLUSIVE"
    sampler = sampler_summary(work / "summary.csv")
    out = report or (work / "report.md")
    write_report(work, meta, result, growth, timing, sampler, workers, out)
    (work / "verdict.json").write_text(json.dumps({"verdict": result["verdict"], "reasons": result["reasons"],
                                                   "rows": result["rows"], "timing": timing, "workers": workers},
                                                  ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[fast-soak] {result['verdict']}  " + "; ".join(result["reasons"]))
    for r in result["rows"]:
        if r["value"] is not None:
            limit = f"  (limit {r['limit']})" if r["limit"] is not None else ""
            print(f"  {r['label']:24s} {r['value']:+10.3f} {r['unit']}{limit}")
    print(f"[fast-soak] report: {out}")
    return {"PASS": 0, "FAIL": 1}.get(result["verdict"], 2)


# ---------------------------------------------------------------- the run
def _env(work: Path, src: Path, a) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("OG_") and k.upper() != "PYTHONPATH"}
    # Standalone runs do not import conftest. Isolate Qt caches and Path.home as well as settings.
    profile = work.resolve() / "profile"
    for folder in (profile / "AppData" / "Roaming", profile / "AppData" / "Local", profile / "Downloads"):
        folder.mkdir(parents=True, exist_ok=True)
    env.update({
        "APPDATA": str(work / "appdata"), "PYTHONPATH": os.pathsep.join([str(src), str(work / "inject")]),
        "USERPROFILE": str(profile), "LOCALAPPDATA": str(profile / "AppData" / "Local"),
        "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "OG_SOAK_DIR": str(work), "OG_VISITOR": "0",
        "OG_SUB_INTERVAL_SEC": str(a.interval), "OG_SOAK_TICK_MS": "1000", "OG_SOAK_NEW_EVERY": str(a.new_every),
        "OG_SOAK_TRACE_FROM": str(a.trace_from), "OG_SOAK_SNAP_AT": f"{a.warmup},{a.batches + 1}",
        "OG_BT_LOOPBACK": "1",            # (v0.14: every BT session of the soak stays on 127.0.0.1)
    })
    if getattr(a, "bt", 0) > 0:
        env.update({"OG_SOAK_BT": str(a.bt), "OG_SOAK_BT_DIR": str(work / "bt")})
    if a.offscreen:
        env["QT_QPA_PLATFORM"] = "offscreen"
    if os.name == "nt":
        fonts = Path(env.get("SystemRoot", "C:/Windows")) / "Fonts"
        if fonts.is_dir():
            env["QT_QPA_FONTDIR"] = str(fonts)
    return env


def _src_package(src: Path) -> str:
    return next((name for name in ("cozone", "omnigrab") if (src / name / "__init__.py").is_file()),
                "cozone")


def _src_version(src: Path) -> str:
    """``v<__version__>`` of the snapshot / copy under test ('' when it cannot be read)."""
    try:
        text = (src / _src_package(src) / "__init__.py").read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r"__version__\s*=\s*['\"]([^'\"]+)['\"]", text)
    return f"v{m.group(1)}" if m else ""


def _snapshot(ref: str, dest: Path) -> str:
    git = ["git", "-C", str(REPO)]
    sha = subprocess.run(git + ["rev-parse", ref], capture_output=True, text=True, check=True).stdout.strip()
    data = subprocess.run(git + ["archive", "--format=tar", sha], capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        tf.extractall(dest, filter="data")
    return sha


def _kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)


def _failed_tasks(appdata: Path) -> int:
    try:
        data = json.loads((appdata / "OmniGrab" / "tasks.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data = []
    n = sum(1 for d in data if isinstance(d, dict) and d.get("status") in ("failed", "need_login"))
    for line in load_jsonl(appdata / "OmniGrab" / "tasks_archive.jsonl"):
        if line.get("status") in ("failed", "need_login"):
            n += 1
    return n


def bt_summary(work: Path) -> dict:
    """``--bt``: the magnets the GUI asked for and added (``bt`` lines of gui_batches.jsonl), the BT tasks by status at
    the end (tasks.json + tasks_archive.jsonl) and the hook's errors."""
    events = load_jsonl(work / "gui_batches.jsonl")
    out = {"magnets": sum(int(e.get("magnets") or 0) for e in events if e.get("event") == "bt"),
           "added": sum(int(e.get("added") or 0) for e in events if e.get("event") == "bt"),
           "errors": [str(e.get("error")) for e in events if e.get("event") == "bt_error"], "status": {}}
    app = work / "appdata" / "OmniGrab"
    try:
        data = json.loads((app / "tasks.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data = []
    for d in (data if isinstance(data, list) else []) + load_jsonl(app / "tasks_archive.jsonl"):
        if isinstance(d, dict) and isinstance(d.get("spec"), dict) and d["spec"].get("platform") == "bt":
            out["status"][str(d.get("status"))] = out["status"].get(str(d.get("status")), 0) + 1
    return out


def bt_reasons(bt: dict, per_batch: int) -> list[str]:
    """Why a ``--bt`` run cannot pass: a hook error, a failed BT task, or fewer finished than added minus one batch
    (the last batch may still run at --quit)."""
    out = [f"BT：{e}" for e in bt["errors"][:3]]
    failed = sum(n for s, n in bt["status"].items() if s in ("failed", "need_login", "canceled"))
    if failed:
        out.append(f"{failed} 个 BT 任务没有完成（失败 / 取消）")
    done = int(bt["status"].get("done", 0))
    if bt["added"] == 0 or done < bt["added"] - per_batch:
        out.append(f"BT 任务只完成 {done} / {bt['added']} 个")
    return out


SEEDER = HERE / "bt_soak_seed.py"


def _start_seeder(py: str, work: Path, src: Path, env: dict, a):
    """``--bt``: the seeding helper, run in the tree under test (its tests/bt_local.py and session factory).
    -> (process, its output file, '') or (None, None, why)."""
    if not (src / "tests" / "bt_local.py").is_file() or not (src / _src_package(src) / "engines" / "bt_session.py").is_file():
        return None, None, "--bt needs a tree with BT (v0.14+): tests/bt_local.py is missing"
    bt = work / "bt"
    bt.mkdir(parents=True, exist_ok=True)
    out = open(work / "bt_seed.out", "w", encoding="utf-8")
    proc = subprocess.Popen([py, "-X", "utf8", str(SEEDER), "--dir", str(bt), "--count", str(a.bt), "--mb",
                             str(a.bt_mb), "--parent", str(os.getpid())], cwd=str(src),
                            env={**env, "PYTHONPATH": str(src), "OG_SOAK_DIR": ""}, stdout=out,
                            stderr=subprocess.STDOUT)
    t0 = time.time()
    while time.time() - t0 < 60 and proc.poll() is None:
        if (bt / "tracker.json").is_file():
            return proc, out, ""
        time.sleep(0.2)
    _kill_tree(proc.pid)
    out.close()
    return None, None, f"the BT seeding helper did not start (see {work / 'bt_seed.out'})"


def _stop_seeder(work: Path, proc, out) -> None:
    if proc is None:
        return
    try:
        (work / "bt" / "stop").write_text("", encoding="utf-8")
        proc.wait(20)
    except (OSError, subprocess.TimeoutExpired):
        _kill_tree(proc.pid)
    if out is not None:
        out.close()


def run(a) -> int:
    py = sys.executable
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Temp" / "og" / "fastsoak"
    work = Path(a.work) if a.work else base / stamp
    if work.exists():
        if not a.clean:
            print(f"[fast-soak] {work} exists (use --clean)", file=sys.stderr)
            return 3
        shutil.rmtree(work)
    (work / "inject").mkdir(parents=True)
    src = work / "src"
    if a.src:
        shutil.copytree(a.src, src, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
        sha = "(copy of " + str(a.src) + ")"
    else:
        src.mkdir()
        sha = _snapshot(a.ref, src)
    shutil.copy2(SITE, work / "inject" / "sitecustomize.py")
    package = _src_package(src)
    env = {**_env(work, src, a), "OG_SOAK_PACKAGE": package}
    meta = {"ref": a.ref if not a.src else str(a.src), "sha": sha, "batches": a.batches, "interval": a.interval,
            "new_every": a.new_every, "trace_from": a.trace_from, "warmup": a.warmup,
            "archive_keep": a.archive_keep, "offscreen": bool(a.offscreen),
            "started": time.strftime("%Y-%m-%d %H:%M:%S"), "python": py, "version": _src_version(src)}
    if a.bt > 0:
        meta.update({"bt": a.bt, "bt_mb": a.bt_mb})
    (work / "soak.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    cfg = {"out": str(work / "downloads"), "balloons": bool(a.balloons), "archive_keep": a.archive_keep,
           "subs": SUBSCRIPTIONS, "bt": a.bt}
    prep = subprocess.run([py, "-X", "utf8", "-c", PREPARE.replace("cozone.", package + "."), json.dumps(cfg)], cwd=str(src), capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          env={**env, "OG_SOAK_DIR": ""})            # no injection while preparing
    print(prep.stdout.strip() or prep.stderr.strip())
    if prep.returncode != 0:
        print(prep.stderr, file=sys.stderr)
        return 3
    seed = seed_out = None
    if a.bt > 0:
        seed, seed_out, why = _start_seeder(py, work, src, env, a)
        if seed is None:
            print(f"[fast-soak] {why}", file=sys.stderr)
            return 3
    t0 = time.time()
    gui_log = open(work / "gui.log", "w", encoding="utf-8")
    gui = subprocess.Popen([py, "-X", "utf8", "-m", package, "--tray"], cwd=str(src), env=env,
                           stdout=gui_log, stderr=subprocess.STDOUT)
    (work / "gui.pid").write_text(str(gui.pid), encoding="utf-8")
    budget_min = (a.batches + 2) * a.interval / 60.0 + 3
    sampler_log = open(work / "sampler.log", "w", encoding="utf-8")
    sampler = subprocess.Popen([py, "-X", "utf8", str(SAMPLER), "--soak", str(work), "--interval", "5",
                                "--minutes", f"{budget_min + 2:.1f}", "--snapshot", str(src)],
                               cwd=str(work), stdout=sampler_log, stderr=subprocess.STDOUT,
                               env={k: v for k, v in env.items() if k != "PYTHONPATH"})
    target = a.batches + 1                 # record k is taken when batch k starts: N batches done at record N + 1
    deadline = t0 + budget_min * 60 + 120
    rc_gui_died = False
    last_print = -1
    try:
        while True:
            time.sleep(2)
            events = load_jsonl(work / "gui_batches.jsonl")
            started = max((e["batch"] for e in events if e.get("event") == "batch"), default=0)
            done = max((e["batch"] for e in events if e.get("event") == "done"), default=0)
            if started // 10 != last_print:
                last_print = started // 10
                mins = (time.time() - t0) / 60
                print(f"[fast-soak] +{mins:5.1f} min  batch {started} started, {done} done", flush=True)
            if done >= target or started > target:     # (no "done" lines: one more batch started = finished)
                break
            if gui.poll() is not None:
                rc_gui_died = True
                print(f"[fast-soak] GUI exited early (rc {gui.returncode})", file=sys.stderr)
                break
            if time.time() > deadline or (started == 0 and time.time() - t0 > 180):
                print("[fast-soak] timeout", file=sys.stderr)
                break
    finally:
        if gui.poll() is None:
            q = subprocess.run([py, "-X", "utf8", "-m", package, "--quit"], cwd=str(src),
                               env={**env, "OG_SOAK_DIR": ""}, capture_output=True, text=True)
            try:
                gui.wait(30)
            except subprocess.TimeoutExpired:
                meta["quit"] = f"--quit rc {q.returncode}, still running after 30 s: killed"
                _kill_tree(gui.pid)
            else:
                meta["quit"] = f"--quit rc {q.returncode}, GUI rc {gui.returncode}"
        _kill_tree(sampler.pid)
        _stop_seeder(work, seed, seed_out)
        gui_log.close()
        sampler_log.close()
    meta.update({"ended": time.strftime("%Y-%m-%d %H:%M:%S"), "minutes": (time.time() - t0) / 60.0,
                 "gui_died": rc_gui_died, "failed_tasks": _failed_tasks(work / "appdata")})
    (work / "soak.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    report = None if a.no_report else (Path(a.report) if a.report else
                                       REPO / "docs" / "soak" / f"{time.strftime('%Y-%m-%d')}-fast-soak-{sha[:7]}.md")
    return analyze(work, report)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--ref", default="HEAD", help="git ref to snapshot (default HEAD)")
    ap.add_argument("--src", default="", help="use a copy of this source tree instead of git archive")
    ap.add_argument("--work", default="", help="work dir (default %%LOCALAPPDATA%%\\Temp\\og\\fastsoak\\<time>)")
    ap.add_argument("--clean", action="store_true", help="delete --work first if it exists")
    ap.add_argument("--batches", type=int, default=100)
    ap.add_argument("--interval", type=float, default=12.0, help="seconds between automatic batches")
    ap.add_argument("--new-every", type=int, default=5, help="a subscription finds new posts every N-th run")
    ap.add_argument("--trace-from", type=int, default=10, help="batch at which tracemalloc starts")
    ap.add_argument("--warmup", type=int, default=WARMUP, help="completed batches left out of the growth window")
    ap.add_argument("--archive-keep", type=int, default=24, help="Settings.archive_keep (steady task list)")
    ap.add_argument("--balloons", action="store_true", help="keep tray balloons on (off: no pop-ups on the desktop)")
    ap.add_argument("--offscreen", action="store_true", help="QT_QPA_PLATFORM=offscreen (no tray icon)")
    ap.add_argument("--bt", type=int, default=0, metavar="N",
                    help="v0.14: N new magnets per automatic batch from loopback seeders (127.0.0.1 only)")
    ap.add_argument("--bt-mb", type=int, default=16, metavar="MB", help="MiB per torrent of the BT batch")
    ap.add_argument("--report", default="", help="markdown report path (default docs\\soak\\<date>-fast-soak-<sha>.md)")
    ap.add_argument("--no-report", action="store_true", help="report only inside the work dir")
    ap.add_argument("--analyze", default="", metavar="WORK", help="only analyse a finished run")
    a = ap.parse_args(argv)
    try:
        if a.analyze:
            return analyze(Path(a.analyze), Path(a.report) if a.report else None)
        return run(a)
    except KeyboardInterrupt:
        return 3
    except Exception as e:  # noqa: BLE001
        print(f"[fast-soak] harness error: {type(e).__name__}: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
