"""v0.14 G1: YouTube download speed, offline (127.0.0.1).

* 下载限速 is the whole task's total: a 5 MB/s limit (MB = 2^20 bytes) holds at 4.5-5.5 MB/s while the video and the
  audio stream download in parallel, each in byte ranges (one shared RateLimiter in MediaDownloader).
* kill + resume: a worker killed in the middle of a stream (TerminateProcess, as the scheduler's kill) resumes from the
  .part and its chunk table, and the file comes out byte-identical.
* throughput (report-only until G4's sparse preallocation is in; ``OG_YT_SPEED_GATE=1`` turns on the >= 90 MB/s gate):
  ``OG_YT_BENCH=1`` runs 3 times a 2 GiB video + 128 MiB audio from a fake googlevideo in its own process that
  emulates a 1 Gbps line (40 MB/s per connection, 20 ms per request, 117 MB/s shared) and prints the median.  The
  benchmark needs a quiet machine (run it under C:\\Users\\lvgua\\AppData\\Local\\Temp\\og\\v014_benchlock.py).
"""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

import pytest

import yt_local as YT
from cozone.engines import base
from cozone.engines import youtube_engine as YE

MB = 1024 * 1024
WATCH = "https://www.youtube.com/watch?v={id}"


@pytest.fixture
def world(monkeypatch, og_tmp, fresh_appdata):
    w = YT.World(monkeypatch, og_tmp)
    yield w
    w.close()


def synthetic_video(world, vid: str, sizes: tuple, gv=None) -> None:
    """A video whose two streams are synthetic blobs of ``sizes`` (bytes) - the mux is replaced (no real media)."""
    gv = gv or world.gv
    keys = (f"{vid}-v", f"{vid}-a")
    if isinstance(gv, YT.GoogleVideo):
        for k, n in zip(keys, sizes, strict=True):
            gv.add_size(k, n)
    v = YT.fmt(gv, keys[0], 137, vcodec="avc1.640028", width=1920, height=1080, tbr=4000.0)
    a = YT.fmt(gv, keys[1], 140, acodec="mp4a.40.2", ext="m4a", abr=128.0, tbr=128.0)
    world.fake.videos[vid] = YT.video_info(vid, [v, a])


def no_mux(monkeypatch, record: list):
    """merge_streams -> keep the video stream as the final file (the streams are synthetic)."""
    def fake(ffmpeg, inputs, final, em=None, timeout=900):
        record.append([Path(p).stat().st_size for p in inputs])
        os.replace(inputs[0], final)

    monkeypatch.setattr(YE, "merge_streams", fake)


# ====================================================================== the speed limit
def test_a_5_mb_s_limit_holds_for_the_whole_task(world, monkeypatch):
    sizes = (20 * MB, 9 * MB)                       # both over CHUNK_MIN: each fetched in 4 ranges at once
    synthetic_video(world, "limit000001", sizes)
    merged: list = []
    no_mux(monkeypatch, merged)
    t = {}
    real = YE.YouTubeEngine._fetch

    def timed(self, *a, **k):
        t0 = time.monotonic()
        try:
            return real(self, *a, **k)
        finally:
            t["s"] = time.monotonic() - t0

    monkeypatch.setattr(YE.YouTubeEngine, "_fetch", timed)
    r = world.run(WATCH.format(id="limit000001"), speed_limit_kb=5 * 1024)
    assert len(r.files("ok")) == 1 and merged == [list(sizes)], (r.files(), r.errors)
    rate = sum(sizes) / MB / t["s"]
    print(f"\nspeed limit 5 MB/s: {rate:.2f} MB/s over {t['s']:.1f} s, {world.gv.max_active} connections at most")
    assert 4.5 <= rate <= 5.5, rate
    assert world.gv.max_active >= 4                 # (in parallel, not one stream after the other)


# ====================================================================== kill + resume
def _child(cfg: dict, og_tmp: Path, child_env) -> subprocess.Popen:
    p = og_tmp / "child.json"
    p.write_text(json.dumps(cfg), "utf-8")
    return subprocess.Popen([sys.executable, "-X", "utf8", str(Path(YT.__file__)), "child", str(p)],
                            cwd=str(YT.ROOT), env=child_env(og_tmp / "appdata"), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)


def test_a_killed_worker_resumes_byte_identical(og_tmp, child_env):
    size = 40 * MB
    gv = YT.GoogleVideo(conn_cap=2 * MB)            # 4 ranges x 2 MB/s: about 5 s for the whole file
    try:
        gv.add_size("resume-mux", size)
        cfg = {"port": gv.port, "blob": "resume-mux", "size": size, "vid": "killed00001", "out": str(og_tmp / "dl")}
        first = _child(cfg, og_tmp, child_env)
        assert YT.wait_until(lambda: gv.sent >= size * 0.3 or first.poll() is not None, 60)
        assert first.poll() is None, first.stdout.read().decode("utf-8", "replace")[-2000:]
        time.sleep(1.2)                             # (the chunk table is saved about once a second)
        first.kill()
        first.wait(30)
        sent_first = gv.sent
        assert sent_first < size
        parts = list((og_tmp / "dl").rglob("*.part"))
        assert parts, "no .part left behind by the killed worker"
        second = _child(cfg, og_tmp, child_env)
        out = second.communicate(timeout=120)[0].decode("utf-8", "replace")
        assert second.returncode == 0, out[-2000:]
        files = [f for f in (og_tmp / "dl").rglob("*.mp4")]
        assert len(files) == 1, (files, out[-2000:])
        assert files[0].read_bytes() == YT.pattern_at(0, size)
        resent = gv.sent - sent_first
        print(f"\nkilled after {sent_first / MB:.1f} MB; the resume fetched {resent / MB:.1f} MB of {size / MB:.0f}")
        assert resent < size - sent_first * 0.5     # (it resumed: far from fetching everything again)
        assert not list((og_tmp / "dl").rglob("*.part"))
    finally:
        gv.close()


# ====================================================================== throughput (opt-in benchmark)
@pytest.mark.skipif(os.environ.get("OG_YT_BENCH") != "1", reason="benchmark: set OG_YT_BENCH=1 (needs a quiet "
                                                                 "machine, about 2.2 GB of disk per run)")
def test_throughput_on_an_emulated_1_gbps_line(world, monkeypatch, child_env, og_tmp):
    sizes = (2048 * MB, 128 * MB)
    srv = YT.RemoteGoogleVideo({"bench-v": sizes[0], "bench-a": sizes[1]}, conn_cap=40 * MB, latency=0.02,
                               link_cap=117 * MB, env=child_env(og_tmp / "appdata"))
    results = []
    try:
        v = YT.fmt(srv, "bench-v", 137, vcodec="avc1.640028", width=1920, height=1080, tbr=8000.0)
        a = YT.fmt(srv, "bench-a", 140, acodec="mp4a.40.2", ext="m4a", abr=128.0, tbr=128.0)
        merged: list = []
        no_mux(monkeypatch, merged)
        t = {}
        real = YE.YouTubeEngine._fetch

        def timed(self, *aa, **k):
            t0 = time.monotonic()
            try:
                return real(self, *aa, **k)
            finally:
                t["s"] = time.monotonic() - t0

        monkeypatch.setattr(YE.YouTubeEngine, "_fetch", timed)
        for i in range(3):
            vid = f"bench{i:06d}"
            world.fake.videos[vid] = YT.video_info(vid, [v, a])
            r = world.run(WATCH.format(id=vid))
            assert len(r.files("ok")) == 1, (r.files(), r.errors)
            results.append(sum(sizes) / MB / t["s"])
            for p in world.out.rglob("*.mp4"):
                p.unlink()
    finally:
        srv.close()
    med = statistics.median(results)
    report = {"runs_mb_s": [round(x, 1) for x in results], "median_mb_s": round(med, 1),
              "payload_mb": sum(sizes) // MB, "chunks": 4, "file_workers": 4,
              "sparse_prealloc": hasattr(base, "FSCTL_SET_SPARSE")}
    print("\nYOUTUBE THROUGHPUT " + json.dumps(report))
    if os.environ.get("OG_YT_SPEED_GATE") == "1":
        assert med >= 90.0, report
    assert base.MediaDownloader.CHUNK_MIN <= sizes[1]
