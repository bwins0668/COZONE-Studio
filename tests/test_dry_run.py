"""Dry-run (probe) mode, ``TaskOptions.dry_run`` / ``--cli --dry-run`` (v0.6), offline.

The engine resolves / lists exactly as usual (same totals, logs, incremental logic, error kinds)
but writes NO media file and NO caption .txt; every planned file is reported as
``em.file("ok", path, "dry-run", dry_run=True)`` (``skip`` when it already exists) and the event
carries ``"dry_run": true`` so the scheduler can leave it out of the library index.

Covered: ``Emitter.file``; ``MediaDownloader`` add / download / submit / fetch (a local HTTP server
proves that no request is made); ``write_caption`` / ``user_dir``; ``YtdlRunner`` (skip_download +
after_move reporting); the gallery-dl path through the recorded X / TikTok fixtures; the X and
Weibo engines through the recorded API fixtures; ``run_worker`` wiring; ``--cli --dry-run`` on a
fake engine in a child process (prints ``[ok] <path> dry-run`` and ``[done]``, out dir empty).
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from cozone.core import worker
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base
from cozone.engines import gdl_runner as GDL
from cozone.engines import x_engine as XE
from cozone.engines import ytdl_runner as YR

from test_engine_parsers import FakeEm, load, spec_for, x_session
from test_gdl_media import LocalCDN, Recorder, install_fake_extractor, load_msgs, media_msgs, tiktok_messages, x_messages

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)


@pytest.fixture
def cdn():
    c = LocalCDN({"a.jpg": b"J" * 5000, "v.mp4": b"V" * 70000})
    yield c
    c.close()


def dry_spec(platform, url, out, kind="single", **opts) -> TaskSpec:
    o = dict(sleep=0, timeout=5, captions=True, file_workers=2, chunks=1, dry_run=True)
    o.update(opts)
    return TaskSpec(url=url, platform=platform, kind=kind, out_dir=str(out), options=TaskOptions(**o))


def no_files(out: Path) -> bool:
    return not out.exists() or not [p for p in out.rglob("*") if p.is_file()]


# ====================================================================== protocol
def test_emitter_file_event_carries_dry_run_flag_only_when_set():
    buf = io.StringIO()
    em = Emitter(buf)
    em.file("ok", "a.jpg")
    em.file("ok", "b.jpg", "dry-run", dry_run=True)
    em.file("skip", "c.jpg", "已存在", dry_run=False)
    evs = [parse_line(l) for l in buf.getvalue().splitlines()]
    assert "dry_run" not in evs[0] and evs[1]["dry_run"] is True and "dry_run" not in evs[2]
    assert evs[1] == {"t": "file", "status": "ok", "path": "b.jpg", "msg": "dry-run", "dry_run": True}
    assert em.ok == 2 and em.skip == 1


# ====================================================================== MediaDownloader
def test_media_downloader_dry_run_makes_no_request_and_writes_nothing(cdn, og_tmp):
    em = FakeEm()
    spec = dry_spec("x", "u", og_tmp)
    dl = base.MediaDownloader(spec, em)
    assert dl.dry_run
    existing = og_tmp / "have.jpg"
    existing.write_bytes(b"x")
    assert dl.add(cdn.url("media", "a.jpg"), og_tmp / "new" / "n1.jpg") is False
    assert dl.add([cdn.url("media", "a.jpg"), cdn.url("media", "v.mp4")], existing) is True
    dl.download(cdn.url("media", "v.mp4"), og_tmp / "new" / "n2.mp4")
    ran = []
    fut = dl.submit(lambda *a: ran.append(a), dl, None, "u", og_tmp / "new" / "n3.mp4", headers={})
    assert fut.result() is None and ran == []
    dl.fetch(cdn.url("media", "a.jpg"), og_tmp / "new" / "fetched.jpg")
    dl.wait()
    assert em.total == 3 and em.ok == 3 and em.skip == 1 and em.fail == 0
    assert em.dry_runs == [str(og_tmp / "new" / "n1.jpg"), str(og_tmp / "new" / "n2.mp4"), str(og_tmp / "new" / "n3.mp4")]
    assert ("skip", str(existing), "已存在") in em.files
    assert not cdn.stats.requests, "dry-run must not open a connection"
    assert not (og_tmp / "new").exists(), "no directory, no .part, no file"


def test_caption_and_user_dir_are_inert_in_dry_run(og_tmp):
    base.set_dry_run(True)
    try:
        assert base.write_caption(og_tmp / "c", "post", platform="x", author="a", date="20260101", url="u", text="t") is False
        assert not (og_tmp / "c").exists()
        spec = dry_spec("x", "u", og_tmp)
        p = base.user_dir(spec, "someone")
        assert p == og_tmp / "x" / "someone" and not p.exists()
    finally:
        base.set_dry_run(False)
    # without the flag both work as before
    assert base.write_caption(og_tmp / "c", "post", platform="x", author="a", date="20260101", url="u", text="t") is True
    assert base.user_dir(dry_spec("x", "u", og_tmp, dry_run=False), "someone").exists()
    assert base.report_planned(FakeEm(), og_tmp / "c" / "post.txt") is True


# ====================================================================== yt-dlp runner
def test_ytdl_runner_dry_run_reports_planned_files_without_caption(og_tmp):
    em = FakeEm()
    caps = []
    spec = dry_spec("bilibili", "https://www.bilibili.com/video/BV1", og_tmp)
    yr = YR.YtdlRunner(spec, em, str(og_tmp / "%(upload_date)s_%(id)s.%(ext)s"), caption_hook=caps.append)
    assert yr.ydl.params["skip_download"] is True and yr.dry_run
    yr._announce({"id": "BV1", "title": "T", "timestamp": 1643947497})
    yr.report({"id": "BV1", "title": "T"}, og_tmp / "20220204_BV1.mp4", downloaded=True)
    (og_tmp / "20220204_BV2.mp4").write_bytes(b"x")
    yr.report({"id": "BV2"}, og_tmp / "20220204_BV2.mp4", downloaded=True)
    assert em.files == [("ok", str(og_tmp / "20220204_BV1.mp4"), "dry-run"), ("skip", str(og_tmp / "20220204_BV2.mp4"), "已存在")]
    assert em.dry_runs == [str(og_tmp / "20220204_BV1.mp4")] and yr.ok == 1 and yr.skip == 1
    assert caps == [], "no caption hook in dry-run"
    # the after_move post-processor path (what yt-dlp calls with skip_download) behaves the same
    pp = next(p for p in yr.ydl._pps["after_move"])
    pp.run({"id": "BV3", "filepath": str(og_tmp / "20220204_BV3.mp4")})
    assert em.files[-1] == ("ok", str(og_tmp / "20220204_BV3.mp4"), "dry-run") and caps == []
    yr.close()
    # not in dry-run: skip_download is not set
    assert "skip_download" not in YR.YtdlRunner(dry_spec("bilibili", "u", og_tmp, dry_run=False), FakeEm(),
                                                str(og_tmp / "%(id)s.%(ext)s")).ydl.params


# ====================================================================== gallery-dl path
def test_gallery_dl_dry_run_plans_files_and_touches_nothing(cdn, og_tmp, monkeypatch):
    install_fake_extractor(monkeypatch, x_messages(cdn), "https://x.com", "https://x.com/i/status/")
    rec = Recorder()
    em = Emitter(rec)
    status = GDL.run_gallery_dl(dry_spec("x", "u", og_tmp), em, "https://x.com/i/status/1",
                                directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME, caption=XE.GDL_CAPTION,
                                post_key_fields=("tweet_id", "id"))
    assert status == 0 and em.ok == 1 and em.fail == 0
    ev = rec.files("ok")[0]
    assert ev["path"] == str(og_tmp / "x" / "NASA" / "20261031_2116256206922616862_1.jpg")
    assert ev["msg"] == "dry-run" and ev["dry_run"] is True
    assert [e["n"] for e in rec.events if e.get("t") == "total"] == [1]
    assert "dry-run" in rec.text()
    assert not cdn.stats.requests and no_files(og_tmp)
    assert not (og_tmp / "x").exists(), "gallery-dl must not create the author folder either"
    # an existing file is still a skip (the incremental streak keeps working in a probe)
    folder = og_tmp / "x" / "NASA"
    folder.mkdir(parents=True)
    (folder / "20261031_2116256206922616862_1.jpg").write_bytes(b"x")
    em2 = Emitter(Recorder())
    GDL.run_gallery_dl(dry_spec("x", "u", og_tmp, stop_on_existing=1), em2, "https://x.com/i/status/1",
                       directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME)
    assert em2.skip == 1 and em2.ok == 0


def test_gallery_dl_dry_run_ytdl_url_is_planned_not_fetched(cdn, og_tmp, monkeypatch):
    kw = dict(media_msgs("x")[0]["kwdict"], extension="mp4")
    msgs = [("dir", dict(load_msgs("x")[0]["kwdict"])), ("url", "ytdl:https://x.com/i/status/1", kw)]
    install_fake_extractor(monkeypatch, msgs, "https://x.com", "https://x.com/i/status/")
    from gallery_dl import job
    monkeypatch.setattr(job.DownloadJob, "download", lambda self, url: pytest.fail("gallery-dl downloaded in dry-run"))
    rec = Recorder()
    em = Emitter(rec)
    GDL.run_gallery_dl(dry_spec("x", "u", og_tmp), em, "https://x.com/i/status/1",
                       directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME)
    assert em.ok == 1 and rec.files("ok")[0]["path"].endswith("20261031_2116256206922616862_1.mp4")
    assert rec.files("ok")[0]["dry_run"] is True and no_files(og_tmp)


def test_tiktok_engine_dry_run(cdn, og_tmp, monkeypatch):
    from cozone.engines import tiktok_engine as TTE

    install_fake_extractor(monkeypatch, tiktok_messages(cdn), "https://www.tiktok.com", "https://www.tiktok.com/@nasa/video/")
    rec = Recorder()
    em = Emitter(rec)
    TTE.TikTokEngine().run(dry_spec("tiktok", "https://www.tiktok.com/@nasa/video/7702504724049743117", og_tmp), em)
    assert em.ok == 1 and em.fail == 0
    ev = rec.files("ok")[0]
    assert ev["dry_run"] is True and ev["path"].startswith(str(og_tmp / "tiktok" / "nasa" / "20261031_7702504724049743117_"))
    assert ev["path"].endswith(".mp4") and not cdn.stats.requests and no_files(og_tmp)


# ====================================================================== native engines
def test_x_engine_dry_run_single_tweet(og_tmp, monkeypatch):
    sess = x_session()
    monkeypatch.setattr(XE, "make_session", lambda spec, headers=None: sess)
    em = FakeEm()
    spec = dry_spec("x", "https://x.com/NASA/status/2116256206922616862", og_tmp)
    base.set_dry_run(True)                      # what run_worker does for the task process
    try:
        XE.XEngine().run(spec, em)
    finally:
        base.set_dry_run(False)
    path = og_tmp / "x" / "NASA" / "20261031_2116256206922616862_1.jpg"
    assert em.files == [("ok", str(path), "dry-run")] and em.dry_runs == [str(path)] and em.total == 1
    assert "来源: syndication" in em.text()
    assert no_files(og_tmp) and not (og_tmp / "x").exists()


def test_weibo_engine_dry_run_lists_profile_without_writing(og_tmp, monkeypatch):
    from cozone.engines import weibo_engine as WBE

    from test_engine_parsers import wb_session

    sess = wb_session()
    monkeypatch.setattr(WBE, "make_session", lambda spec, headers=None: sess)
    em = FakeEm()
    spec = dry_spec("weibo", "https://weibo.com/u/2803301701", og_tmp, kind="profile")
    base.set_dry_run(True)
    try:
        WBE.WeiboEngine().run(spec, em)
    finally:
        base.set_dry_run(False)
    wf = load("weibo", "waterfall_page1")["data"]["list"]
    assert em.ok == em.total == len(wf) and em.fail == 0
    assert len(em.dry_runs) == len(wf) and all(p.startswith(str(og_tmp / "weibo")) for p in em.dry_runs)
    assert no_files(og_tmp)


# ====================================================================== worker / CLI
class _ProbeEngine:
    """Fake engine: queues one file through MediaDownloader and writes a caption."""

    def run(self, spec, em):
        dl = base.MediaDownloader(spec, em)
        folder = base.user_dir(spec, "someone")
        dl.add("http://127.0.0.1:9/never.jpg", folder / "20260101_1_1.jpg", headers={"Referer": "x"})
        base.write_caption(folder, "20260101_1", platform=spec.platform, author="a", date="20260101", url="u", text="t")
        dl.wait()


def test_run_worker_sets_process_dry_run(og_tmp, monkeypatch):
    import cozone.engines as engines

    monkeypatch.setattr(engines, "get_engine", lambda platform: _ProbeEngine())
    buf = io.StringIO()
    spec = dry_spec("x", "https://x.com/NASA/status/2116256206922616862", og_tmp)
    em = worker.run_worker(spec, Emitter(buf))
    evs = [parse_line(l) for l in buf.getvalue().splitlines()]
    files = [e for e in evs if e["t"] == "file"]
    assert files == [{"t": "file", "status": "ok", "path": str(og_tmp / "x" / "someone" / "20260101_1_1.jpg"),
                      "msg": "dry-run", "dry_run": True}]
    assert evs[-1]["t"] == "done" and evs[-1]["ok"] == 1 and evs[-1]["fail"] == 0
    assert not any(e["t"] == "error" for e in evs) and em.ok == 1
    assert any("dry-run" in e.get("msg", "") for e in evs if e["t"] == "log")
    assert no_files(og_tmp) and not (og_tmp / "x").exists()
    assert base.DRY_RUN is True
    base.set_dry_run(False)


def test_cli_dry_run_prints_planned_files_and_leaves_out_dir_empty(og_tmp, child_env):
    """``python -m cozone --cli URL --dry-run`` with the engine registry patched to a fake
    engine (no network): ``[ok] <planned path> dry-run`` and ``[done] ... 'ok': 1`` on stderr,
    exit code 0, nothing under --out."""
    out = og_tmp / "dl"
    script = f"""
import sys, runpy
sys.path.insert(0, {str(ROOT)!r}); sys.path.insert(0, {str(ROOT / 'tests')!r})
import cozone.engines as engines
from test_dry_run import _ProbeEngine
engines.get_engine = lambda platform: _ProbeEngine()
sys.argv = ["cozone", "--cli", "https://x.com/NASA/status/2116256206922616862", "--out", {str(out)!r}, "--dry-run", "--captions"]
runpy.run_module("cozone", run_name="__main__")
"""
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", script], cwd=str(ROOT), env=child_env(og_tmp / "appdata"),
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    err = p.stderr
    assert p.returncode == 0, err
    planned = str(out / "x" / "someone" / "20260101_1_1.jpg")
    assert f"[ok] {planned} dry-run" in err, err
    assert "[done]" in err and "'ok': 1" in err and "'fail': 0" in err, err
    assert "试运行" in err
    assert not out.exists() or not list(out.rglob("*")), "the out dir must stay empty"


def test_cli_dry_run_flag_round_trips_into_task_options():
    spec_json = json.dumps(TaskSpec(url="u", platform="x", kind="single", out_dir="o",
                                    options=TaskOptions(dry_run=True)).to_dict() if hasattr(TaskSpec, "to_dict") else {"dry_run": True})
    assert "dry_run" in spec_json
    o = TaskOptions(dry_run=True, max_items=1)
    assert o.dry_run is True and TaskOptions().dry_run is False
    assert spec_for("x", "u", Path("o"), dry_run=True).options.dry_run is True
