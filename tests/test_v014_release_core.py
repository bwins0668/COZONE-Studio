"""Regressions found in the interrupted v0.14 release review."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
import yt_local as YT

from cozone.core import cleanup, library, task_state
from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.engines import base
from cozone.gui.maintenance_dialog import usage_fallback
from cozone.gui.task_model import _web_info_text


def test_discovering_more_videos_does_not_leave_the_bar_at_100_percent():
    st = task_state.TaskState(TaskSpec(url="https://space.bilibili.com/123", platform="bilibili",
                                      kind="profile", out_dir="."))
    st.status, st.total, st.ok = task_state.RUNNING, 1, 1
    assert st.display_progress() == 1.0
    # A lazy listing discovers its next video only after the first one finishes.
    st.total, st.cur_done, st.cur_total = 2, 10, 100
    assert st.display_progress() == pytest.approx(0.55)
    st.cur_total = None                  # no bytes while the streams are being merged
    assert st.display_progress() == pytest.approx(0.55)
    st.total = 10
    assert st.display_progress() == pytest.approx(0.11)
    st.status = task_state.DONE
    assert st.display_progress() == 1.0


@pytest.mark.parametrize("platform", ["bilibili", "tiktok", "youtube"])
def test_a_real_f_number_title_is_indexed_and_survives_cleanup(og_tmp, platform):
    root = og_tmp / "dl"
    folder = root / platform / "author"
    folder.mkdir(parents=True)
    stream = folder / "20240530_abcdefghijk_title.f137.mp4.ogstream"
    stream.write_bytes(b"a finished stream waiting for the other stream")
    assert not library.root_has_files(root)
    media = folder / "20240530_abcdefghijk_Canon 50mm.f18.mp4"
    media.write_bytes(b"a completed video whose title ends in a number")
    old = time.time() - 30 * 86400
    for path in (stream, media):
        os.utime(path, (old, old))
    assert library.root_has_files(root)
    lib = library.Library(og_tmp / "library.db")
    try:
        assert lib.scan(root)["added"] == 1
        assert lib.count_files() == 1
        assert lib.add_file(stream, root) is None
    finally:
        lib.close()
    assert usage_fallback(root)[0]["files"] == 1
    plan = cleanup.scan(root, og_tmp / "app")
    assert {item.path for item in plan.get("parts").items} == {str(stream)}
    assert cleanup.apply(plan, ["parts"]).errors == []
    assert media.exists() and not stream.exists()


def test_a_v013_deleted_stream_name_still_marks_its_whole_work_deleted(og_tmp):
    folder = og_tmp / "bilibili" / "author"
    folder.mkdir(parents=True)
    (folder / base.DELETED_FILE).write_text(
        "20240101_BV1xx411c7mD_title.f30080.mp4\t2026-10-01 10:00:00\n", encoding="utf-8")
    assert base.is_deleted(folder / "20240101_BV1xx411c7mD_title.mp4")
    assert not base.is_deleted(folder / "20240101_BV1xx411c7mE_title.mp4")


def test_fallback_temp_files_are_cleaned_only_in_youtubes_reserved_directory(og_tmp):
    root = og_tmp / "dl"
    paths = [root / "youtube" / "author" / ".ogtmp" / "video.f137.mp4",
             root / "youtube" / "author" / "playlist" / ".ogtmp" / "video.f140.m4a",
             root / "youtube" / "author" / "real title.f137.mp4",
             root / "bilibili" / "author" / ".ogtmp" / "real title.f137.mp4"]
    old = time.time() - 30 * 86400
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"old data")
        os.utime(path, (old, old))
    # A live task's folder protects all its fallback temps as well as its native streams.
    protected = cleanup.scan(root, og_tmp / "app", exclude_dirs=[paths[0].parent.parent])
    assert not protected.get("parts").items
    plan = cleanup.scan(root, og_tmp / "app")
    assert {item.path for item in plan.get("parts").items} == {str(p) for p in paths[:2]}
    assert cleanup.apply(plan, ["parts"]).errors == []
    assert all(not p.exists() for p in paths[:2])
    assert all(p.exists() for p in paths[2:])


def test_a_single_muxed_mp4_stream_needs_no_ffmpeg_after_the_temp_suffix_change(monkeypatch, og_tmp,
                                                                               fresh_appdata):
    world = YT.World(monkeypatch, og_tmp)
    try:
        vid = "muxedvid001"
        data = b"already muxed mp4 bytes" * 1024
        world.gv.add(vid, data)
        fmt = YT.fmt(world.gv, vid, 18, vcodec="avc1.42001E", acodec="mp4a.40.2", width=640, height=360)
        world.fake.videos[vid] = YT.video_info(vid, [fmt])
        spec = world.spec(YT.WATCH.format(id=vid))
        spec.ffmpeg = ""
        result = world.run(spec)
        assert not result.errors and len(result.files("ok")) == 1, result.errors
        assert Path(result.files("ok")[0][1]).read_bytes() == data
        assert not list(world.folder().glob("*.ogstream*"))
    finally:
        world.close()


@pytest.mark.parametrize("streams", [("fv.m4v", "fa.m4a"), ("f137.mp4", "f140.m4a"),
                                    ("f137.mp4.ogstream", "f140.m4a.ogstream")])
def test_a_failed_video_leaves_no_streams_in_the_next_videos_eta(monkeypatch, fresh_appdata, streams):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    monkeypatch.setattr(S, "net_reachable", lambda target: True)
    sched = S.Scheduler(lambda: (6, {}), lambda st: None, auto_retry=lambda: 0)
    mb = 1024 * 1024
    try:
        st = sched.add(TaskSpec(url="https://space.bilibili.com/123", platform="bilibili", kind="profile",
                                out_dir=str(fresh_appdata)))
        st.status = S.RUNNING
        events = [{"t": "total", "n": 3},
                  {"t": "bytes", "name": f"a.{streams[0]}", "done": 30 * mb, "total": 40 * mb},
                  {"t": "bytes", "name": f"a.{streams[1]}", "done": 2 * mb, "total": 8 * mb},
                  {"t": "file", "status": "fail", "path": str(fresh_appdata / "a.mp4"), "msg": "HTTP 403"},
                  {"t": "bytes", "name": f"b.{streams[0]}", "done": 4 * mb, "total": 40 * mb},
                  {"t": "bytes", "name": f"b.{streams[1]}", "done": 4 * mb, "total": 8 * mb}]
        samples = []

        def scripted_events(proc):
            for event in events:
                yield dict(event)
                st.speed, st.last_bytes_at = mb, time.monotonic()
                samples.append((st.inflight(), _web_info_text(st)))

        class Proc:
            pid, returncode = 0, 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        monkeypatch.setattr(S, "spawn_worker", lambda job=None: Proc())
        monkeypatch.setattr(S, "feed_spec", lambda proc, spec: None)
        monkeypatch.setattr(S, "iter_events", scripted_events)
        sched._run(st)
        assert samples[3][0] == (0, 0), "the failed video is no longer downloading"
        assert samples[-1][0] == (8 * mb, 48 * mb)
        assert samples[-1][1].endswith("剩余 40 秒"), samples[-1]
    finally:
        sched.shutdown()
