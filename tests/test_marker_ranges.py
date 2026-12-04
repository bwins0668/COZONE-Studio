"""v0.11 final round 2: what the folder marker (``.og_incomplete``) does with runs limited by 「最多 N 条」 /
「日期范围」, cut-short runs, 「允许重新下载」 and a running task -- offline, on replayed / fake listings.

* engines-1: a limited run that scanned its range completely records it (``limited``): a later run inside that
  range is incremental again (no forced scan, no warning - on 微博 no ``statuses/show`` per image-wall post); the
  marker stays for a run without limits; a new failure / gap drops the record.  ``mark_cut_short`` records the
  killed run's range (``scope``): a later run that scans that range completely closes the marker.
* engines-2: gallery-dl runs (TikTok here) are ``partial`` only when 「最多 N 条」 really cut the listing: a limit the
  profile never reaches is a listing that ran to its end and clears the marker.
* engines-3: a limited anonymous run on a cap folder records its failed files (``failed`` with the cap line): the
  next anonymous run fetches them again.
* engines-4: a cut-short / 「允许重新下载」 marker on a 抖音 folder that records the anonymous limit (also v0.10's
  one-line marker) makes the next anonymous run scan what it can list; logged in, the real reason is shown.
* engines-6: 允许 / cut-short on a ``failed`` / ``gaveup`` marker keep the failed files and their rounds (a limited run
  that fetched them does not drop the intent); a marker written by someone else while a task runs survives it.
"""
from __future__ import annotations

import io
import os
import time
from pathlib import Path

import pytest

import test_engine_parsers as TEP
import test_incremental_tiktok as TIT
import test_weibo_visitor as TWV
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common
from cozone.engines import douyin_engine as de
from cozone.engines.common import (ALLOWED, CAP, FAILED, GAVEUP, INCOMPLETE_FILE, INTERRUPTED, IncompleteMarker,
                                     finish_listing, make_streak, range_covers, run_range, settle_listings)

ig = TEP.ig
_no_sleep = TEP._no_sleep
site = TIT.site
wbrun = TWV.run
IG_URL = "https://www.instagram.com/nasa/"
LIMITED_WARN = "只完整检查这个范围"


@pytest.fixture(autouse=True)
def _real_writes(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)
    base.set_ignore_deleted(False)
    yield
    base.set_ignore_deleted(False)


def _spec(og_tmp, cookies=None, **opts) -> TaskSpec:
    o = dict(stop_on_existing=5)
    o.update(opts)
    return TaskSpec(url="https://x.com/someone", platform="x", kind="profile", out_dir=str(og_tmp), cookies=cookies,
                    options=TaskOptions(**o))


def _run(folder: Path, spec: TaskSpec, fails=(), partial=True, complete=True):
    """One listing of ``folder`` the way an engine does it: the streak first (``make_streak``), then
    ``finish_listing`` and the worker's ``settle_listings``.  Returns (emitter, streak limit)."""
    em = TEP.FakeEm()
    limit = make_streak(spec, em, folder).limit
    for n in fails:
        em.file("fail", str(folder / n), "HTTP 500")
    finish_listing(em, folder, complete=complete, partial=partial, reason="" if complete else "rate_limited: 限流")
    settle_listings(em)
    return em, limit


# ====================================================================== engines-1: the range a limited run covered
def test_range_covers_is_a_newest_first_prefix():
    assert range_covers(None, (3, "", "")) and not range_covers((3, "", ""), None)
    assert range_covers((10, "", ""), (10, "", "")) and range_covers((10, "", ""), (3, "", ""))
    assert not range_covers((10, "", ""), (11, "", "")) and not range_covers((10, "", ""), (0, "20260101", ""))
    assert range_covers((10, "", ""), (5, "20260101", "")), "the newest 5 since a date are among the newest 10"
    assert not range_covers((10, "", ""), (5, "", "20260101")), "an end date skips the newest posts"
    assert range_covers((0, "20260101", ""), (0, "20260301", "")) and range_covers((0, "20260101", ""), (7, "", "")) \
        is False
    assert range_covers((0, "20260101", "20261231"), (0, "20260301", "20260401"))
    assert range_covers((0, "20260101", ""), (3, "20260101", "")) and not range_covers((0, "", "20260101"),
                                                                                     (3, "", ""))
    assert run_range(TaskOptions()) is None and run_range(TaskOptions(max_items=4, date_to="20260102")) == \
        (4, "", "20260102")


def test_a_limited_run_scans_its_range_once_and_the_marker_waits_for_a_run_without_limits(og_tmp):
    folder = og_tmp / "x" / "someone"
    folder.mkdir(parents=True)
    m = IncompleteMarker(folder)
    m.set("rate_limited: X 限流")                                      # a gap somewhere in the listing
    em, limit = _run(folder, _spec(og_tmp, max_items=10))
    assert limit == 0 and LIMITED_WARN in em.text("warn"), "the first limited run scans its range completely"
    st = m.read()
    assert st["kind"] == INTERRUPTED and st["reason"] == "rate_limited: X 限流" and st["limited"] == [(10, "", "")]
    for n in (10, 5):                                                  # the same range, or a part of it
        em, limit = _run(folder, _spec(og_tmp, max_items=n), partial=False)
        assert limit == 5 and not em.text("warn"), "incremental again: that range was scanned already"
        assert m.read()["limited"] == [(10, "", "")]
    em, limit = _run(folder, _spec(og_tmp, max_items=20))              # a wider range: forced once more
    assert limit == 0 and LIMITED_WARN in em.text("warn") and m.read()["limited"] == [(20, "", "")]
    # a failure inside the range: recorded, the range is no longer "done" -> the next limited run looks again
    em, limit = _run(folder, _spec(og_tmp, max_items=20, stop_on_existing=0), fails=["20260101_1_1.jpg"])
    st = m.read()
    assert st["kind"] == INTERRUPTED and st["failed"] == ["20260101_1_1.jpg"] and st["limited"] == []
    assert "有 1 个文件下载失败" in em.text()
    (folder / "20260101_1_1.jpg").write_bytes(b"x")                    # fetched by that run
    em, limit = _run(folder, _spec(og_tmp, max_items=20))
    assert limit == 0 and m.read()["failed"] == [] and m.read()["limited"] == [(20, "", "")]
    # a run the scheduler cut short leaves a new gap, maybe inside that range: the record goes
    assert common.mark_cut_short(folder)
    assert m.read()["limited"] == [] and m.forces_full_scan(False, (20, "", ""))
    em, limit = _run(folder, _spec(og_tmp, max_items=20))
    assert limit == 0
    # a run without limits is always forced, and its complete listing clears the marker
    em, limit = _run(folder, _spec(og_tmp), partial=False)
    assert limit == 0 and "本次忽略「只补新内容」做一次完整扫描" in em.text("warn") and not m.exists()


def test_an_interrupted_limited_run_records_no_range(og_tmp):
    folder = og_tmp / "x" / "someone"
    folder.mkdir(parents=True)
    IncompleteMarker(folder).set("rate_limited: X 限流")
    _run(folder, _spec(og_tmp, max_items=10), complete=False)
    assert IncompleteMarker(folder).read()["limited"] == []
    em, limit = _run(folder, _spec(og_tmp, max_items=10))
    assert limit == 0


def _ig_nodes() -> list:
    return [e["node"] for e in
            TEP.load("instagram", "timeline_page1")["xdt_get_owner_to_timeline_media_logged_out"]["edges"]]


def _ig_have(folder: Path, nodes) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for node in nodes:
        for n in TEP._ig_expected(node):
            (folder / n).write_bytes(b"x")


def _ig_materialise() -> None:
    """The fake downloader writes nothing: put every file the run queued on disk."""
    dl = TEP.FakeDownloader.instances[-1]
    paths = [p for _, p, _ in dl.files] + [x for _, a, _ in dl.pool.jobs for x in a if isinstance(x, Path)]
    for p in paths:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")


def test_a_limited_subscription_after_a_cut_short_run_scans_its_range_once(ig, og_tmp):
    """engines-1 on the replayed Instagram grid: the cancelled update saved the newest post, the next two are missing.
    The first update with 最多 3 条 fills that gap; the following ones are incremental (one post looked at, no
    warning) - they used to repeat the forced scan of their range and the warning forever."""
    nodes = _ig_nodes()
    folder = og_tmp / "instagram" / "nasa"
    _ig_have(folder, nodes[:1] + nodes[3:])
    assert common.mark_cut_short(folder)                               # (a run without a limit was killed)
    warns, logs = [], []
    for _ in range(3):
        eng, spec, em, _ = ig(og_tmp, IG_URL, stop_on_existing=1, max_items=3)
        eng.run(spec, em)
        _ig_materialise()
        warns.append(em.text("warn"))
        logs.append(em.text())
    assert all((folder / n).exists() for node in nodes[:3] for n in TEP._ig_expected(node))
    assert LIMITED_WARN in warns[0]
    assert LIMITED_WARN not in warns[1] + warns[2], "the range is done: no forced scan, no warning"
    assert "增量更新完成：检查了 @nasa 最新的 1 个帖子" in logs[1] + logs[2]
    st = IncompleteMarker(folder).read()
    assert st["kind"] == INTERRUPTED and st["limited"] == [(3, "", "")], "the marker waits for a run without limits"
    eng, spec, em, _ = ig(og_tmp, IG_URL, stop_on_existing=1)
    eng.run(spec, em)
    assert "做一次完整扫描" in em.text("warn") and not IncompleteMarker(folder).exists()


def test_a_cut_short_dated_run_is_closed_by_the_next_run_with_that_range(ig, og_tmp):
    """``mark_cut_short`` with the killed run's options: its gap lies inside its 日期范围, so the next run with that
    range, which scans it completely, closes the marker (nothing is left for a run without limits).  A 最多 N 条 is
    no such bound: new works push the gap past the newest N before the next run (test_marker_model: cut-short count
    scope) - the next run with that limit scans it once and the marker waits for a run without limits."""
    nodes = _ig_nodes()                                                # days 1010, 1006, 1003 (pinned slots), 1031
    folder = og_tmp / "instagram" / "nasa"
    _ig_have(folder, nodes[:1] + nodes[2:])                            # the cancelled run (since 1004) missed node 1
    assert common.mark_cut_short(folder, options=TaskOptions(date_from="20261004", stop_on_existing=1))
    assert IncompleteMarker(folder).read()["scope"] == (0, "20261004", "")
    eng, spec, em, _ = ig(og_tmp, IG_URL, stop_on_existing=1, date_from="20261004")
    eng.run(spec, em)
    _ig_materialise()
    assert em.text("warn") == common.CUT_SHORT_REASON + "，本次忽略「只补新内容」做一次完整扫描", \
        "the whole gap lies inside this run's range: no 「留到下次」"
    assert not IncompleteMarker(folder).exists()
    assert all((folder / n).exists() for n in TEP._ig_expected(nodes[1]))
    # a narrower run does not close a wider gap
    assert common.mark_cut_short(folder, options=TaskOptions(date_from="20261004"))
    eng, spec, em, _ = ig(og_tmp, IG_URL, stop_on_existing=1, date_from="20261007")
    eng.run(spec, em)
    assert LIMITED_WARN in em.text("warn")
    st = IncompleteMarker(folder).read()
    assert st["kind"] == INTERRUPTED and st["scope"] == (0, "20261004", "") and st["limited"] == [(0, "20261007", "")]
    # 最多 N 条 bounds nothing
    IncompleteMarker(folder).clear()
    assert common.mark_cut_short(folder, options=TaskOptions(max_items=3, stop_on_existing=1))
    assert IncompleteMarker(folder).read()["scope"] is None
    eng, spec, em, _ = ig(og_tmp, IG_URL, stop_on_existing=1, max_items=3)
    eng.run(spec, em)
    st = IncompleteMarker(folder).read()
    assert LIMITED_WARN in em.text("warn") and st["kind"] == INTERRUPTED and st["limited"] == [(3, "", "")]


def test_limited_weibo_updates_after_a_cut_short_run_need_no_statuses_show(wbrun, og_tmp):
    """engines-1 on 微博: a forced scan turns off the image-wall media plans (one ``statuses/show`` per image-wall
    post).  Only the first limited update after the cut-short run pays that; the next ones use the plans again."""
    st = TWV.statuses()
    wbrun(TWV.session(st))                                             # first full run, every file on disk
    TWV.materialise()
    folder = TWV.folder(og_tmp)
    day = TWV.WBE._ymd({"mid": str(TWV.MIDS[2])})
    gap = folder / f"{day}_{TWV.MIDS[2]}_2.jpg"
    gap.unlink()
    assert common.mark_cut_short(folder)
    shows, warns = [], []
    for _ in range(3):
        sess = TWV.session(st)
        em, _ = wbrun(sess, stop_on_existing=2, max_items=6)
        TWV.materialise()
        shows.append(len(TWV.calls(sess, "statuses/show")))
        warns.append(em.text("warn"))
    assert gap.exists(), "the first limited update filled the gap"
    assert shows[0] > 0 and shows[1:] == [0, 0], shows
    assert LIMITED_WARN in warns[0] and LIMITED_WARN not in warns[1] + warns[2]
    assert IncompleteMarker(folder).read()["limited"] == [(6, "", "")]


# ====================================================================== engines-2: gallery-dl partial
def test_a_limit_the_tiktok_profile_never_reaches_is_a_complete_listing(site, og_tmp):
    TIT.populate(site, og_tmp)                                         # 40 posts, every file on disk
    folder = og_tmp / "tiktok" / TIT.USER
    assert common.mark_cut_short(folder)
    TIT.run(og_tmp, incremental=10, max_items=100)                     # forced: lists to the end (3 pages)
    assert len(site.kinds("list")) == 3 and not IncompleteMarker(folder).exists(), "listed to its end: closed"
    site.requests.clear()
    TIT.run(og_tmp, incremental=10, max_items=100)
    assert len(site.kinds("list")) == 1, "incremental again"
    # a limit the listing does reach cuts it: the marker stays, with the range that run scanned
    assert common.mark_cut_short(folder)
    site.requests.clear()
    TIT.run(og_tmp, incremental=10, max_items=20)
    st = IncompleteMarker(folder).read()
    assert st["kind"] == INTERRUPTED and st["limited"] == [(20, "", "")]
    site.requests.clear()
    em, rec = TIT.run(og_tmp, incremental=10, max_items=20)
    assert len(site.kinds("list")) == 1 and "本次忽略" not in rec.logs() and LIMITED_WARN not in rec.logs()


# ====================================================================== 抖音: cap folders (engines-3 / engines-4)
def _dy(og_tmp, logged_in=False, **opts) -> de.DouyinEngine:
    eng = de.DouyinEngine()
    eng.spec = TaskSpec(url="https://www.douyin.com/user/X", platform="douyin", kind="profile", out_dir=str(og_tmp),
                        options=TaskOptions(stop_on_existing=5, **opts))
    eng.logged_in = logged_in
    eng.em = Emitter(io.StringIO())
    return eng


def _capped(og_tmp, seed="v011") -> Path:
    folder = og_tmp / "douyin" / "某作者"
    folder.mkdir(parents=True)
    if seed == "v010":                                                  # v0.10's one-line marker
        (folder / INCOMPLETE_FILE).write_text(f"2026-10-20 12:00 {de.ANON_CAP_REASON}\n", "utf-8")
    else:
        IncompleteMarker(folder).set(de.ANON_CAP_REASON, CAP)
    return folder


def _log(eng) -> str:
    return eng.em._stream.getvalue()


def test_a_limited_anonymous_run_on_a_capped_folder_records_its_failed_file(og_tmp):
    """engines-3: the failure of an anonymous 最多 20 条 run used to vanish (the cap marker was kept as it was, and an
    anonymous run is never forced by the cap): now ``failed`` with the cap line - the next anonymous run looks again."""
    folder = _capped(og_tmp)
    bad = "20261101_7000001_1.mp4"
    eng = _dy(og_tmp, max_items=20)
    ls = de._Listing(20, eng._streak(folder, de._capped(folder)))
    ls.n_works = 20                                                     # 最多 20 条 reached
    eng._close_listing(folder, ls, de._capped(folder))
    eng.em.file("fail", str(folder / bad), "HTTP 403")                  # a CDN download failed meanwhile
    settle_listings(eng.em)
    st = IncompleteMarker(folder).read()
    assert (st["kind"], st["failed"], st["cap"]) == (FAILED, [bad], de.ANON_CAP_REASON)
    assert "有 1 个文件下载失败" in _log(eng)
    nxt = _dy(og_tmp, max_items=20)
    assert nxt._streak(folder, de._capped(folder)).limit == 0, "the next anonymous run fetches it again"
    (folder / bad).write_bytes(b"x")                                    # ... and it did
    ls = de._Listing(20, base.ExistingStreak(0, nxt.em))
    ls.n_works = 20
    nxt._close_listing(folder, ls, de._capped(folder))
    settle_listings(nxt.em)
    st = IncompleteMarker(folder).read()
    assert st["kind"] == CAP and st["reason"] == de.ANON_CAP_REASON and st["failed"] == []


@pytest.mark.parametrize("seed", ["v011", "v010"])
@pytest.mark.parametrize("mark", ["cut_short", "allowed"])
def test_cut_short_and_allowed_markers_on_a_capped_folder_force_the_anonymous_run(og_tmp, seed, mark):
    """engines-4: they used to be ignored by anonymous runs (``_capped`` found the cap text and only failed / allowed
    markers counted; v0.10's line was not even written over), and the next incremental run replaced them."""
    folder = _capped(og_tmp, seed)
    assert de._capped(folder) and IncompleteMarker(folder).read()["kind"] == CAP, "v0.10's line is the cap"
    assert (common.mark_cut_short if mark == "cut_short" else common.mark_allowed)(folder)
    st = IncompleteMarker(folder).read()
    assert st["kind"] == (INTERRUPTED if mark == "cut_short" else ALLOWED) and st["cap"] == de.ANON_CAP_REASON
    eng = _dy(og_tmp)
    streak = eng._streak(folder, de._capped(folder))
    want = common.CUT_SHORT_REASON if mark == "cut_short" else "之前删除的作品已「允许重新下载」"
    assert streak.limit == 0 and want in _log(eng), "the anonymous run scans what it can list"
    # that scan reaches the anonymous limit again: the gap is closed, the cap stays on record
    ls = de._Listing(0, streak)
    ls.capped = True
    eng._close_listing(folder, ls, de._capped(folder))
    settle_listings(eng.em)
    st = IncompleteMarker(folder).read()
    assert st["kind"] == CAP and st["reason"] == de.ANON_CAP_REASON
    assert _dy(og_tmp)._streak(folder, True).limit == 5, "anonymous runs are incremental again"


def test_a_logged_in_run_names_the_real_reason_of_a_cut_short_marker_on_a_capped_folder(og_tmp):
    folder = _capped(og_tmp)
    assert common.mark_cut_short(folder)
    eng = _dy(og_tmp, logged_in=True)
    assert eng._streak(folder, de._capped(folder)).limit == 0
    assert common.CUT_SHORT_REASON in _log(eng) and "上次未登录时只获取到" not in _log(eng)
    eng = _dy(og_tmp, logged_in=True)
    IncompleteMarker(folder).set(de.ANON_CAP_REASON, CAP)              # the cap alone: 抖音's own words
    assert eng._streak(folder, True).limit == 0 and "上次未登录时只获取到最新的部分作品：本次已登录" in _log(eng)


# ====================================================================== engines-6: intents on failed markers, races
def test_allow_on_a_failed_marker_keeps_its_files_and_a_limited_run_keeps_the_intent(og_tmp):
    folder = og_tmp / "x" / "someone"
    folder.mkdir(parents=True)
    m = IncompleteMarker(folder)
    m.set("1 个文件下载失败", FAILED, 1, ["a.jpg"])
    assert common.mark_allowed(folder), "it used to write nothing (a failed marker 'already forces')"
    st = m.read()
    assert (st["kind"], st["failed"], st["rounds"]) == (ALLOWED, ["a.jpg"], 1)
    (folder / "a.jpg").write_bytes(b"x")                                # a limited run fetched the failed file ...
    em, limit = _run(folder, _spec(og_tmp, max_items=3))
    st = m.read()
    assert limit == 0 and st["kind"] == ALLOWED, "... which does not drop the 允许 intent (works beyond its limit)"
    assert st["failed"] == [] and st["limited"] == [(3, "", "")]
    em, limit = _run(folder, _spec(og_tmp), partial=False)              # the next run without limits
    assert limit == 0 and not m.exists()


def test_cut_short_on_a_given_up_marker_keeps_the_give_up_count(og_tmp):
    folder = og_tmp / "x" / "someone"
    folder.mkdir(parents=True)
    m = IncompleteMarker(folder)
    m.set("1 个文件下载失败", GAVEUP, 2, ["g.jpg"])
    assert common.mark_cut_short(folder)
    st = m.read()
    assert (st["kind"], st["failed"], st["rounds"]) == (INTERRUPTED, ["g.jpg"], 2)
    em, limit = _run(folder, _spec(og_tmp), fails=["g.jpg"], partial=False)   # the forced scan: g fails again
    st = m.read()
    assert limit == 0 and st["kind"] == GAVEUP and st["failed"] == ["g.jpg"], "given up at once, not counted anew"
    assert "这些文件之前已多次下载失败" in em.text()
    assert not m.forces_full_scan()


def test_a_marker_written_while_a_task_runs_survives_that_task(og_tmp):
    """「允许重新下载」 in the library (or the scheduler for another task) while a task of the same author runs: the
    task's listing may already have passed those works, so its decision (here: complete -> clear) must not remove
    the new marker - neither at finish_listing nor in the worker's settle_listings."""
    folder = og_tmp / "x" / "someone"
    folder.mkdir(parents=True)
    m = IncompleteMarker(folder)
    em = TEP.FakeEm()
    make_streak(_spec(og_tmp), em, folder)                              # the listing starts: no marker
    assert common.mark_allowed(folder)                                  # the user allows works meanwhile
    finish_listing(em, folder, complete=True)
    settle_listings(em)
    assert m.read()["kind"] == ALLOWED
    # the next task's complete listing (the marker was there when it started) clears it
    _run(folder, _spec(og_tmp), partial=False)
    assert not m.exists()
    # allowed again while a task that started with an 允许 marker runs: still there afterwards
    m.set(common.ALLOWED_REASON, ALLOWED)
    old = time.time() - 30
    os.utime(m.path, (old, old))                                        # (written well before the task started)
    em = TEP.FakeEm()
    make_streak(_spec(og_tmp), em, folder)
    assert common.mark_allowed(folder)
    em.file("fail", str(folder / "b.jpg"), "HTTP 500")
    finish_listing(em, folder, complete=True)
    settle_listings(em)
    st = m.read()
    assert st["kind"] == ALLOWED and st["failed"] == ["b.jpg"], "the intent stays, with this task's failure on it"
    # the scheduler's marker for another task cut short meanwhile: kept the same way
    m.clear()
    em = TEP.FakeEm()
    make_streak(_spec(og_tmp), em, folder)
    assert common.mark_cut_short(folder, options=TaskOptions(max_items=7, date_from="20260101"))
    finish_listing(em, folder, complete=True)
    settle_listings(em)
    st = m.read()
    assert st["reason"] == common.CUT_SHORT_REASON and st["scope"] == (0, "20260101", "")
