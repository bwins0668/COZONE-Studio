"""Regression (found by the v0.7 soak run): ``common.dash_job`` runs on the MediaDownloader pool and
``download_dash`` used to fetch the video stream with a *nested* ``dl.pool.submit``.  Once the engine
called ``dl.wait()`` (``pool.shutdown(wait=True)``) the still-queued DASH jobs could not schedule that
nested future ("cannot schedule new futures after shutdown"), so every late video silently fell back
to the low-quality progressive URL.  The video stream is now fetched on a plain thread."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import common
from cozone.engines.base import MediaDownloader


class _Rec:
    def __init__(self):
        self.lines: list[str] = []

    def write(self, s):
        self.lines.append(s)

    def flush(self):
        pass


def test_late_dash_jobs_still_merge_after_wait(og_tmp, monkeypatch):
    spec = TaskSpec(url="https://www.threads.com/@x/post/1", platform="threads", kind="single",
                    out_dir=str(og_tmp), options=TaskOptions(file_workers=2, chunks=1, timeout=5))
    rec = _Rec()
    em = Emitter(rec)
    dl = MediaDownloader(spec, em, session=object())

    def fake_fetch(url, path, headers=None):
        time.sleep(0.15)                       # keep jobs queued while wait() is already shutting down
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"A" if "audio" in url else b"V" * 10)

    merged: list[Path] = []

    def fake_merge(ffmpeg, inputs, final, em=None, timeout=900):
        Path(final).write_bytes(b"".join(Path(p).read_bytes() for p in inputs))
        merged.append(Path(final))

    monkeypatch.setattr(dl, "fetch", fake_fetch)
    monkeypatch.setattr(common, "merge_streams", fake_merge)

    out = og_tmp / "threads" / "x"
    for i in range(6):
        dl.submit(common.dash_job, dl, sys.executable, f"https://cdn/video{i}", f"https://cdn/audio{i}",
                  f"https://cdn/progressive{i}", out / f"v{i}.mp4")
    dl.wait()                                  # shutdown(wait=True): jobs 3..6 run *during* the shutdown

    assert len(merged) == 6 and em.ok == 6 and em.fail == 0
    assert all((out / f"v{i}.mp4").read_bytes() == b"V" * 10 + b"A" for i in range(6))
    text = "".join(rec.lines)
    assert "合并失败" not in text and "改下载普通画质" not in text
    assert not list(out.glob("*.fv.m4v")) and not list(out.glob("*.fa.m4a"))


def _dash_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("og-dash-video")]


def test_audio_failure_joins_the_video_thread_and_leaves_no_temp(og_tmp, monkeypatch):
    """Audit E1: an audio failure (expired URL -> 403) used to return at once while the video thread kept
    writing ``.fv.m4v`` in the background, outside the task's lifetime and past the temp cleanup."""
    spec = TaskSpec(url="https://www.threads.com/@x/post/1", platform="threads", kind="single",
                    out_dir=str(og_tmp), options=TaskOptions(file_workers=2, chunks=1, timeout=5))
    rec = _Rec()
    em = Emitter(rec)
    dl = MediaDownloader(spec, em, session=object())
    video_done = threading.Event()

    def fake_fetch(url, path, headers=None):
        if "audio" in url:
            raise RuntimeError("audio 403")
        time.sleep(0.4)                        # the video stream is still being written when audio fails
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"V" * 10)
        video_done.set()

    monkeypatch.setattr(dl, "fetch", fake_fetch)
    monkeypatch.setattr(common, "merge_streams", lambda *a, **k: pytest.fail("nothing to merge"))
    out = og_tmp / "threads" / "x" / "clip.mp4"
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="audio 403"):
        common.download_dash(dl, sys.executable, "https://cdn/video", "https://cdn/audio", out)
    assert video_done.is_set() and time.monotonic() - t0 >= 0.35, "returned only after the video thread ended"
    assert _dash_threads() == []
    assert not out.with_name("clip.fv.m4v").exists() and not out.with_name("clip.fa.m4a").exists()
    assert not out.exists()

    # through dash_job the task falls back to the progressive file and the temp halves are gone as well
    def fetch2(url, path, headers=None):
        if "audio" in url:
            raise RuntimeError("audio 403")
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"P" if "progressive" in url else b"V" * 10)

    monkeypatch.setattr(dl, "fetch", fetch2)
    dl.submit(common.dash_job, dl, sys.executable, "https://cdn/video", "https://cdn/audio", "https://cdn/progressive", out)
    dl.wait()
    assert em.ok == 1 and em.fail == 0 and out.read_bytes() == b"P"
    assert "改下载普通画质" in "".join(rec.lines)
    assert not list(out.parent.glob("*.fv.m4v")) and not list(out.parent.glob("*.fa.m4a"))
    assert _dash_threads() == []
