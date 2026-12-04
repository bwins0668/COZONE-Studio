"""End-to-end ``omnigrab --cli`` runs on public content.  Two modes, both skipped without their flag:

* ``pytest --network``      full mode: one real download per platform (``--max 1``), ~5 min
* ``pytest --network-dry``  dry mode: every platform's probe link (core/probe_urls.py) with
                            ``--dry-run --max 1``: the engine resolves / lists and reports the planned
                            file(s) but writes nothing; the whole set targets < 60 s

Instagram / X / Threads / TikTok go through the system proxy when one is configured (same as the
GUI: Settings.effective_proxy()).  A failure here usually means the site or the proxy, not the code:
the per-platform output is printed so it can be reported.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from cozone.core.events import parse_line
from cozone.core.probe_urls import PROBE_PROFILE, PROBE_SINGLE
from cozone.core.settings import system_proxy

ROOT = Path(__file__).resolve().parents[1]

NEEDS_PROXY = {"instagram", "x", "threads", "tiktok"}

# ---------------------------------------------------------------- full mode (real downloads)
CASES = {
    "bilibili_video": PROBE_SINGLE["bilibili"],
    "bilibili_short": "https://b23.tv/BV1wP4y1P72h",
    "weibo_post": PROBE_SINGLE["weibo"],
    "weibo_user": PROBE_PROFILE["weibo"],
    "douyin_note": PROBE_SINGLE["douyin"],
    "douyin_user": PROBE_PROFILE["douyin"],
    "threads_post": PROBE_SINGLE["threads"],
    "threads_profile": PROBE_PROFILE["threads"],
    "instagram_post": PROBE_SINGLE["instagram"],
    "instagram_profile": PROBE_PROFILE["instagram"],
    "x_status": PROBE_SINGLE["x"],
    "x_profile": PROBE_PROFILE["x"],
    "tiktok_video": PROBE_SINGLE["tiktok"],
    "tiktok_photo": "https://www.tiktok.com/@nasa/photo/7701866987609197837",
    "xiaohongshu_note": PROBE_SINGLE["xiaohongshu"],
}


def _cmd(platform: str, url: str, out: Path, *extra: str) -> list[str]:
    proxy = system_proxy() if platform in NEEDS_PROXY else None
    cmd = [sys.executable, "-X", "utf8", "-m", "cozone", "--cli", url, "--out", str(out), "--max", "1", *extra]
    if proxy:
        cmd += ["--proxy", proxy]
    return cmd


@pytest.mark.network
@pytest.mark.parametrize("url", list(CASES.values()), ids=list(CASES))
def test_cli_downloads_one_item(url, og_tmp, child_env):
    platform = next(k for k, v in CASES.items() if v == url).split("_")[0]
    out = og_tmp / "dl"
    cmd = _cmd(platform, url, out)
    p = subprocess.run(cmd, cwd=str(ROOT), env=child_env(), capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=420)
    files = [f for f in out.rglob("*") if f.is_file() and f.suffix.lower() != ".txt"] if out.exists() else []
    print(f"\n{platform}: rc={p.returncode} proxy={'--proxy' in cmd} files={[f.name for f in files][:5]}")
    print(p.stderr[-3000:])
    assert p.returncode == 0, f"--cli failed for {url}:\n{p.stderr[-3000:]}"
    assert files, f"no media file downloaded for {url}"


# ---------------------------------------------------------------- dry mode (resolve / list only)
# Douyin profiles need the signing service (a hidden QtWebEngine browser that keeps running for 10 min
# after the task); the dry set must spawn nothing, so the Douyin profile stays in the full mode only.
DRY_CASES: dict[str, str] = {f"{p}_single": u for p, u in PROBE_SINGLE.items()}
DRY_CASES.update({f"{p}_profile": u for p, u in PROBE_PROFILE.items() if p != "douyin"})

# case -> author folder expected in the planned path (lower-cased substring); only where the URL tells
AUTHOR_HINT = {
    "threads_single": "zuck", "threads_profile": "nasa",
    "instagram_profile": "nasa",
    "x_single": "nasa", "x_profile": "nasa",
    "tiktok_single": "nasa", "tiktok_profile": "nasa",
}

def _events(stdout: str) -> list[dict]:
    return [parse_line(ln) for ln in stdout.splitlines() if ln.startswith("@@OG ")]


@pytest.mark.network_dry
@pytest.mark.parametrize("url", list(DRY_CASES.values()), ids=list(DRY_CASES))
def test_cli_dry_run_plans_one_item(url, og_tmp, child_env, dry_run_strict):
    case = next(k for k, v in DRY_CASES.items() if v == url)
    platform = case.split("_")[0]
    out = og_tmp / "dl"
    cmd = _cmd(platform, url, out, "--dry-run", "--raw")
    t0 = time.monotonic()
    p = subprocess.run(cmd, cwd=str(ROOT), env=child_env(), capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=120)
    dt = time.monotonic() - t0
    evs = _events(p.stdout)
    by_type: dict[str, list[dict]] = {}
    for ev in evs:
        by_type.setdefault(ev.get("t", "?"), []).append(ev)
    files = [f for f in out.rglob("*") if f.is_file()] if out.exists() else []
    planned = by_type.get("file", [])
    print(f"\n{case}: rc={p.returncode} {dt:.1f}s proxy={'--proxy' in cmd} planned={[e['path'] for e in planned][:3]} "
          f"files_on_disk={[f.name for f in files][:3]}")
    for ev in by_type.get("log", []):
        if ev.get("level") in ("warn", "error"):
            print(f"  [{ev['level']}] {ev['msg']}")
    for ev in by_type.get("error", []):
        print(f"  [error] {ev}")

    assert p.returncode == 0, f"--cli --dry-run failed for {url}:\n{p.stderr[-2000:]}\n{p.stdout[-2000:]}"
    assert not by_type.get("error"), by_type.get("error")
    assert by_type.get("done"), "no done event"
    done = by_type["done"][-1]
    assert done["fail"] == 0 and done["ok"] >= 1, done
    assert not done.get("incomplete"), done
    assert by_type.get("total") and by_type["total"][-1]["n"] >= 1, by_type.get("total")
    assert planned, "no file event"
    for ev in planned:
        assert ev["status"] == "ok", ev
        try:
            # gallery-dl reports Windows long paths with the \\?\ prefix
            rel = Path(ev["path"].removeprefix("\\\\?\\")).resolve().relative_to(out.resolve()).parts
        except ValueError:
            pytest.fail(f"planned path {ev['path']!r} is not under the --out dir {out}")
        assert rel[0] == platform, f"planned path not under <out>/{platform}/: {ev['path']}"
        assert len(rel) >= 3 and rel[1], f"planned path lacks an author folder: {ev['path']}"
        hint = AUTHOR_HINT.get(case)
        if hint:
            assert hint in rel[1].lower(), f"author folder {rel[1]!r} does not mention {hint!r}: {ev['path']}"
    dry_flags = [bool(ev.get("dry_run")) for ev in planned]
    dry_msgs = [ev.get("msg") for ev in planned]
    if dry_run_strict:
        assert all(dry_flags), planned
        assert all(m == "dry-run" for m in dry_msgs), dry_msgs
        assert not files, f"dry-run wrote files: {[f.name for f in files][:5]}"
    elif not all(dry_flags) or files:
        print(f"  NOTE: engine ignores dry_run yet (dry_run flags={dry_flags}, files={len(files)})")
