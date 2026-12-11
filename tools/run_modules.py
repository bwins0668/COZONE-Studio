"""每个测试文件一个独立进程并发跑，产出可逐条对照的结果。

python run_modules.py <仓库根> <输出.json> [--jobs 20] [--timeout 420] [--only 通配]
python run_modules.py --compare <基线.json> <现在.json> [--map 旧名=新名 ...]

不用 pytest -n：本仓库带显式 -n 时各 worker 收集到的用例不一致，整批报错退出（已实测）。
超时的文件记为 TIMEOUT。重度多进程/计时类模块及满载下异常模块在二阶段低并发复核。
"""
from __future__ import annotations

import argparse
import fnmatch
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

LOW_CONTENTION_MODULES = frozenset({
    "tests/test_v024_support_visual.py",
    "tests/test_v019_input_pins.py",
    "tests/test_health.py",
    "tests/test_login_window_real.py",
})
LOW_CONTENTION_JOBS = 2
MAX_PHASE2_RERUNS = 12


def _load_known_bad(root: Path) -> set[str]:
    path = root / "tests" / "KNOWN_FAILURES.json"
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return set(data) if isinstance(data, dict) else set()


def _worker_env(tmp: str, idx: int, base_env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    orig_local = env.get("OG_TEST_ORIGINAL_LOCALAPPDATA") or env.get("LOCALAPPDATA")
    if orig_local:
        env["OG_TEST_ORIGINAL_LOCALAPPDATA"] = orig_local
    env.update(
        PYTHONHASHSEED="0",
        TEMP=tmp,
        TMP=tmp,
        TMPDIR=tmp,
        PYTEST_XDIST_WORKER=f"rm{idx}",
    )
    env.pop("OG_XDIST_DIST", None)
    return env


def run_one(root: Path, rel: str, timeout: int, idx: int = 0) -> dict:
    with tempfile.TemporaryDirectory(prefix=f"rm{idx}_", ignore_cleanup_errors=True) as tmp:
        xml = Path(tmp) / "r.xml"
        env = _worker_env(tmp, idx)
        t0 = time.time()
        p = subprocess.Popen(
            [sys.executable, "-m", "pytest", rel, "-q", "-p", "no:xdist", "-p", "no:cacheprovider",
             f"--junitxml={xml}"],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        try:
            out, _ = p.communicate(timeout=timeout)
            code: int | str = p.returncode
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
            else:
                p.kill()
            try:
                out, _ = p.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                out = b""
            code = "TIMEOUT"
        row = {"file": rel, "code": code, "seconds": round(time.time() - t0, 1), "bad": [], "passed": 0, "skipped": 0}
        try:
            for c in ET.parse(xml).getroot().iter("testcase"):
                kinds = {k.tag for k in c}
                if kinds & {"failure", "error"}:
                    row["bad"].append(f"{rel}::{c.get('name')}")
                elif "skipped" in kinds:
                    row["skipped"] += 1
                else:
                    row["passed"] += 1
        except (OSError, ET.ParseError):
            row["bad"].append(f"{rel}::<no report, exit {code}>")
            row["tail"] = out.decode("utf-8", "replace")[-600:]
        return row


def run_suite(root: Path, files: list[str], *, jobs: int, timeout: int) -> list[dict]:
    if not files:
        return []
    workers = max(1, int(jobs))
    low_workers = max(1, min(workers, LOW_CONTENTION_JOBS))
    phase1_files = [f for f in files if f not in LOW_CONTENTION_MODULES]
    low_files = [f for f in files if f in LOW_CONTENTION_MODULES]
    results: dict[str, dict] = {}
    worker_seq = itertools.count()

    if phase1_files:
        p1_tasks = [(f, next(worker_seq)) for f in phase1_files]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for row in ex.map(lambda item: run_one(root, item[0], timeout, item[1]), p1_tasks):
                results[row["file"]] = row

    known_bad = _load_known_bad(root)
    reruns: list[str] = []
    if workers > 4:
        for f in phase1_files:
            row = results[f]
            if row["code"] == "TIMEOUT" or bool(set(row["bad"]) - known_bad):
                reruns.append(f)
        reruns = reruns[:MAX_PHASE2_RERUNS]

    phase2_files = low_files + reruns
    if phase2_files:
        p2_tasks = [(f, next(worker_seq)) for f in phase2_files]
        with ThreadPoolExecutor(max_workers=low_workers) as ex:
            for row in ex.map(lambda item: run_one(root, item[0], timeout, item[1]), p2_tasks):
                results[row["file"]] = row

    return [results[f] for f in files]


def compare(a: str, b: str, maps: list[str]) -> int:
    old, new = (json.loads(Path(x).read_text(encoding="utf-8")) for x in (a, b))

    def norm(s: str) -> str:
        for m in maps:
            k, v = m.split("=", 1)
            s = s.replace(k, v)
        return re.sub(r"0x[0-9a-f]+", "0x", s)

    before = {norm(x) for r in old["files"] for x in r["bad"]}
    after = {norm(x) for r in new["files"] for x in r["bad"]}
    missing = {r["file"] for r in old["files"]} - {r["file"] for r in new["files"]}
    print("新增失败:", *sorted(after - before), sep="\n  ")
    print("不再失败:", len(before - after), " 两边都失败:", len(before & after))
    print("通过数:", sum(r["passed"] for r in old["files"]), "->", sum(r["passed"] for r in new["files"]))
    print("消失的测试文件:", *sorted(missing), sep="\n  ")
    return 1 if after - before or missing else 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--compare", action="store_true")
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--map", action="append", default=[])
    ap.add_argument("--jobs", type=int, default=20)
    ap.add_argument("--timeout", type=int, default=420)
    ap.add_argument("--only", default="*")
    args = ap.parse_args(argv)
    if args.compare:
        return compare(args.a, args.b, args.map)
    root = Path(args.a).resolve()
    files = [
        p.relative_to(root).as_posix()
        for p in sorted((root / "tests").rglob("test_*.py"))
        if fnmatch.fnmatch(p.name, args.only)
    ]
    t0 = time.time()
    rows = run_suite(root, files, jobs=args.jobs, timeout=args.timeout)
    res = {
        "seconds": round(time.time() - t0),
        "passed": sum(r["passed"] for r in rows),
        "skipped": sum(r["skipped"] for r in rows),
        "bad": sum(len(r["bad"]) for r in rows),
        "timeouts": [r["file"] for r in rows if r["code"] == "TIMEOUT"],
        "files": rows,
    }
    Path(args.b).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print({k: v for k, v in res.items() if k != "files"})
    known_bad = _load_known_bad(root)
    unexpected_bad = sum(len(set(r["bad"]) - known_bad) for r in rows)
    return 1 if (unexpected_bad > 0 or bool(res["timeouts"])) else 0


if __name__ == "__main__":
    raise SystemExit(main())
