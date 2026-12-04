"""v0.17: the bytes of a file gallery-dl's own downloader handles (Instagram's DASH videos with cookies go through its
yt-dlp downloader, which reports little or no progress).

A fake yt-dlp downloader of gallery-dl saves an 8 MB video; the bytes events are counted live the way the scheduler
counts them (``Scheduler._track_bytes`` on a ``TaskState``) and the 信息 column is read while the streams merge.
"""
from __future__ import annotations

import os
import time

import pytest

from cozone.core.events import Emitter, parse_line
from cozone.core.scheduler import Scheduler
from cozone.core.task_state import RUNNING, TaskState
from cozone.engines import gdl_runner as GDL
from tests.test_gdl_media import spec_for
from tests.test_sites_engine import install_site

MB8 = 8 * 1024 * 1024
URL = "https://fakesite.example/post/1"


class LiveCount:
    """The Emitter's stream: every bytes event goes into a TaskState at once, as the scheduler does it."""

    def __init__(self, spec):
        self.st = TaskState(spec=spec)
        self.st.status = RUNNING
        self.events: list = []

    def write(self, s):
        for line in s.splitlines():
            ev = parse_line(line)
            self.events.append(ev)
            if ev.get("t") == "bytes":
                st = self.st
                st.cur_name, st.cur_done, st.cur_total = ev.get("name", ""), ev.get("done", 0), ev.get("total")
                Scheduler._track_bytes(None, st, ev)

    def flush(self):
        pass


@pytest.fixture
def fake_ytdl(monkeypatch):
    """gallery-dl's yt-dlp downloader replaced: it 'downloads' ``plan['size']`` bytes, reporting ``plan['progress']``
    ((total, done) pairs, possibly two streams) through gallery-dl's output, then runs the postprocessor hooks
    of the raw options as yt-dlp's merger would; ``plan['during_merge']`` gets what ``plan['look']()`` returns."""
    from gallery_dl import config
    from gallery_dl.downloader import ytdl as gdl_ytdl

    plan: dict = {"size": MB8, "progress": [], "look": lambda: None, "during_merge": [], "progress_cfg": []}

    def download(self, url, pathfmt):
        plan["progress_cfg"].append(config.get(("downloader",), "progress"))
        pathfmt.build_path()
        os.makedirs(pathfmt.realdirectory, exist_ok=True)
        self.out.start(pathfmt.path)                      # (as gallery-dl's yt-dlp downloader does)
        for total, done in plan["progress"]:
            self.out.progress(total, done, 1000)
        time.sleep(0.3)
        for hook in (config.get(("downloader", "ytdl"), "raw-options") or {}).get("postprocessor_hooks", ()):
            hook({"status": "started", "postprocessor": "Merger", "info_dict": {}})
        plan["during_merge"].append(plan["look"]())
        with open(pathfmt.temppath, "wb") as f:
            f.write(b"\0" * plan["size"])
        return True

    monkeypatch.setattr(gdl_ytdl.YoutubeDLDownloader, "download", download)
    return plan


def _run(og_tmp, monkeypatch):
    install_site(monkeypatch, [("dir", {"id": 1, "post_id": 1}),
                               ("url", "ytdl:https://fakesite.example/v/1",
                                {"id": 1, "post_id": 1, "filename": "1_video", "extension": "mp4"})])
    spec = spec_for("instagram", URL, og_tmp, captions=False)
    live = LiveCount(spec)
    em = Emitter(live)
    GDL.run_gallery_dl(spec, em, URL, directory=["instagram", "someone"])
    return em, live


def test_a_video_that_reports_no_progress_still_counts_its_bytes(og_tmp, monkeypatch, fake_ytdl):
    from cozone.gui import task_model as TM

    fake_ytdl["look"] = lambda: None
    em, live = _run(og_tmp, monkeypatch)
    st = live.st
    assert em.ok == 1 and (og_tmp / "instagram" / "someone" / "1_video.mp4").stat().st_size == MB8
    assert st.bytes_done == MB8, "the whole file is counted once"
    assert st.speed > 0, "measured from the file's start"
    assert fake_ytdl["progress_cfg"] == [GDL.GDL_PROGRESS_S] == [0.5]
    names = [e["name"] for e in live.events if e.get("t") == "bytes"]
    assert names[0] == "1_video.mp4" and GDL.MERGING_TEXT in names and names[-1] == "1_video.mp4"
    assert TM.info_text(st).startswith("1_video.mp4"), "after the merge the 信息 column names the file again"


def test_the_info_column_says_merging_while_ffmpeg_runs(og_tmp, monkeypatch, fake_ytdl):
    from cozone.gui import task_model as TM

    holder: dict = {}
    fake_ytdl["look"] = lambda: TM.info_text(holder["live"].st)
    real_init = LiveCount.__init__

    def init(self, spec):
        real_init(self, spec)
        holder["live"] = self

    monkeypatch.setattr(LiveCount, "__init__", init)
    _run(og_tmp, monkeypatch)
    assert fake_ytdl["during_merge"] and fake_ytdl["during_merge"][0].startswith("视频合并中…")
    assert GDL.MERGING_TEXT == "视频合并中…"


def test_two_streams_add_up_and_the_rest_comes_from_the_file(og_tmp, monkeypatch, fake_ytdl):
    # the video stream to 5 of 6 MB, then the audio stream to 1.5 of 2 MB; the merged file is 8 MB
    m = 1024 * 1024
    fake_ytdl["progress"] = [(6 * m, 1 * m), (6 * m, 5 * m), (2 * m, m // 2), (2 * m, 3 * m // 2)]
    em, live = _run(og_tmp, monkeypatch)
    st = live.st
    assert st.bytes_done == MB8
    dones = [e["done"] for e in live.events if e.get("t") == "bytes" and e["name"] == "1_video.mp4"]
    assert dones == sorted(dones), "one count per file: it never goes back"
    assert max(dones) == MB8


def test_a_short_file_of_the_http_fallback_counts_too(og_tmp, monkeypatch):
    """gallery-dl's own http downloader (the 401 / 403 fallback): a file finished before its first progress line."""
    from tests.test_gdl_media import LocalCDN

    cdn = LocalCDN({"a.jpg": b"J" * 5000})
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    try:
        install_site(monkeypatch, [("dir", {"id": 1}), ("url", cdn.url("media", "a.jpg"),
                                                         {"id": 1, "filename": "a", "extension": "jpg"})])
        spec = spec_for("x", URL, og_tmp, captions=False)
        live = LiveCount(spec)
        em = Emitter(live)
        GDL.run_gallery_dl(spec, em, URL, directory=["x", "y"], native_download=False)
    finally:
        cdn.close()
    assert em.ok == 1 and live.st.bytes_done == 5000
