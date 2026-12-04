"""v0.11 「下载不漏」: a listing that stops early, a file that fails and a platform that cuts the list short all leave
a trace -- the author folder's ``.og_incomplete`` marker and ``done.incomplete`` -- so the next run fills the gap.

* replayed Instagram / Weibo / Threads listings (tests/fixtures) whose next page raises ``requests.ConnectionError``
  (or Instagram's 「接口已变化」): the files of page 1 stay, the task is incomplete, the folder keeps the marker;
  the same error on page 1 (nothing yet) still fails the task
* Weibo: one anonymous source failing on its first page -> the other one is listed, task incomplete; a rate
  limit, or both sources failing, still fail the task
* a fake engine that raises after reporting files: the worker marks every author folder seen (profile /
  collection tasks only; a dry-run writes nothing)
* ``common.finish_listing``: failed files keep the marker, the same files failing twice -> no more forced full
  scans and their names in the log; ``settle_listings`` counts downloads that failed after ``finish_listing``;
  ``guard`` counts a skipped post as failed
* TikTok ``cap`` / ``short`` markers: which runs they force to scan everything
* X syndication fallback = incomplete; Instagram / Weibo Cookie expired -> a ``need_login`` error event and the
  anonymous listing; B站 arc/search shorter than its own total -> incomplete
"""
from __future__ import annotations

import copy
import io
import json
from pathlib import Path

import pytest
import requests

import test_engine_parsers as tep
from cozone.core import errors as E
from cozone.core import worker
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common
from cozone.engines import ig_api
from cozone.engines import th_api
from cozone.engines import weibo_engine as WBE
from cozone.engines.common import INCOMPLETE_FILE, IncompleteMarker, finish_listing, make_streak
from test_engine_parsers import (FakeDownloader, FakeEm, FakeResponse, bl_session, load, th_posts, th_profile_html,
                                 wb_session, x_session)

# the replay fixtures of test_engine_parsers (sessions routed to tests/fixtures, FakeDownloader, no sleeping)
ig, wb, th, xe, bl, _no_sleep = tep.ig, tep.wb, tep.th, tep.xe, tep.bl, tep._no_sleep


@pytest.fixture(autouse=True)
def _no_dry_run(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)


class KindEm(FakeEm):
    """FakeEm that keeps the kind of every error event."""

    def __init__(self):
        super().__init__()
        self.error_kinds: list[str] = []

    def error(self, msg, need_login=False, kind=None, **k):
        super().error(msg, need_login)
        self.error_kinds.append(str(kind or ("need_login" if need_login else "")))


def marker(folder: Path) -> dict:
    return IncompleteMarker(folder).read()


def events(buf: io.StringIO) -> list[dict]:
    return [parse_line(line) for line in buf.getvalue().splitlines()]


# ====================================================================== Instagram
def _ig_second_page(sess, err):
    """Timeline page 1 says there is a page 2; asking for it raises ``err``."""
    page1 = copy.deepcopy(load("instagram", "timeline_page1"))
    page1["xdt_get_owner_to_timeline_media_logged_out"]["page_info"] = {"has_next_page": True, "end_cursor": "c1"}
    calls = {"n": 0}

    def gql(m, u, kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeResponse(200, body={"data": page1})
        raise err

    sess.routes.insert(0, (ig_api.ROOT + "/api/graphql", gql))
    return calls


@pytest.mark.parametrize("err", [requests.ConnectionError("Connection aborted (RemoteDisconnected)"),
                                 RuntimeError("Instagram 接口已变化，无法调用 " + ig_api.Q_TIMELINE)],
                         ids=["connection-error", "api-changed"])
def test_instagram_listing_error_on_page_2_keeps_files_and_marks_incomplete(ig, og_tmp, err):
    eng, spec, em, sess = ig(og_tmp, "https://www.instagram.com/nasa/")
    calls = _ig_second_page(sess, err)
    eng.run(spec, em)                                       # no exception: the task completes
    assert calls["n"] == 2
    dl = FakeDownloader.instances[-1]
    assert len(dl.files) == 9, "page 1 is downloaded"
    assert em.incomplete and "获取中断" in em.text("warn")
    folder = og_tmp / "instagram" / "nasa"
    assert marker(folder)["kind"] == common.INTERRUPTED
    assert "已到主页末尾" not in em.text()


def test_instagram_listing_error_on_page_1_still_fails_the_task(ig, og_tmp):
    eng, spec, em, sess = ig(og_tmp, "https://www.instagram.com/nasa/")
    sess.routes.insert(0, (ig_api.ROOT + "/api/graphql", lambda m, u, kw: (_ for _ in ()).throw(
        requests.ConnectionError("Connection refused"))))
    with pytest.raises(E.TransientError):
        eng.run(spec, em)
    assert not (og_tmp / "instagram" / "nasa" / INCOMPLETE_FILE).exists()


# ====================================================================== Weibo
def _wb_waterfall_two_pages(sess, err):
    """The video waterfall says there is a page 2; asking for it raises ``err`` (the image wall is fine)."""
    page1 = copy.deepcopy(load("weibo", "waterfall_page1"))
    page1["data"]["next_cursor"] = "c1"
    calls = {"n": 0}

    def ajax(m, u, kw):
        calls["n"] += 1
        if (kw.get("params") or {}).get("cursor") == "c1":
            raise err
        return FakeResponse(200, body=page1)

    sess.routes.insert(0, (WBE.ROOT + "/ajax/profile/getWaterFallContent", ajax))
    return calls


def test_weibo_network_error_mid_listing_keeps_files_and_marks_incomplete(wb, og_tmp):
    sess = wb_session()
    calls = _wb_waterfall_two_pages(sess, requests.ConnectionError("Read timed out"))
    eng, spec, em, _ = wb(og_tmp, "https://weibo.com/u/2803301701", "profile", sess=sess)
    eng.run(spec, em)
    assert calls["n"] == 2
    assert FakeDownloader.instances[-1].files, "the posts listed before the error are downloaded"
    assert em.incomplete and "获取中断" in em.text("warn")
    assert marker(og_tmp / "weibo" / "人民日报")["kind"] == common.INTERRUPTED


def test_weibo_image_wall_failing_on_page_1_lists_the_waterfall_alone(wb, og_tmp):
    sess = wb_session()
    sess.routes.insert(0, (WBE.ROOT + "/ajax/profile/getImageWall",
                           FakeResponse(200, body={"ok": 0, "message": "接口已下线"})))
    eng, spec, em, _ = wb(og_tmp, "https://weibo.com/u/2803301701", "profile", sess=sess)
    eng.run(spec, em)
    wf = load("weibo", "waterfall_page1")["data"]["list"]
    names = FakeDownloader.instances[-1].names
    assert names and {n.split("_")[1] for n in names} == {st["idstr"] for st in wf}
    assert "图片墙第一页获取失败" in em.text("warn") and em.incomplete
    assert marker(og_tmp / "weibo" / "人民日报")["kind"] == common.INTERRUPTED
    # the video waterfall failing instead: the image wall's posts (via statuses/show) are downloaded
    sess = wb_session()
    sess.routes.insert(0, (WBE.ROOT + "/ajax/profile/getWaterFallContent",
                           FakeResponse(200, body={"ok": 0, "message": "接口已下线"})))
    eng, spec, em, _ = wb(og_tmp / "b", "https://weibo.com/u/2803301701", "profile", sess=sess)
    eng.run(spec, em)
    assert FakeDownloader.instances[-1].files and "视频瀑布流第一页获取失败" in em.text("warn") and em.incomplete


def test_weibo_rate_limit_or_both_sources_failing_still_fail_the_task(wb, og_tmp):
    eng, spec, em, _ = wb(og_tmp, "https://weibo.com/u/2803301701", "profile",
                          sess=wb_session(throttle_path="profile/getImageWall"))
    with pytest.raises(E.RateLimitedError):
        eng.run(spec, em)
    sess = wb_session()
    for path in ("getImageWall", "getWaterFallContent"):
        sess.routes.insert(0, (WBE.ROOT + "/ajax/profile/" + path,
                               FakeResponse(200, body={"ok": 0, "message": "坏了"})))
    eng, spec, em, _ = wb(og_tmp / "b", "https://weibo.com/u/2803301701", "profile", sess=sess)
    with pytest.raises(E.TransientError) as ei:
        eng.run(spec, em)
    assert "接口失败" in str(ei.value)
    assert not (og_tmp / "b" / "weibo" / "人民日报" / INCOMPLETE_FILE).exists()


def test_weibo_expired_login_cookie_reports_need_login_and_lists_anonymously(wb, og_tmp):
    sess = wb_session()
    sess.cookies.set("SUB", "stale", domain=".weibo.com")
    sess.routes.insert(0, (WBE.ROOT + "/ajax/statuses/mymblog",
                           FakeResponse(200, body={"ok": 0, "message": "登录失效"})))
    eng, spec, _, _ = wb(og_tmp, "https://weibo.com/u/2803301701", "profile", sess=sess)
    (og_tmp / "wb.txt").write_text("# Netscape HTTP Cookie File\n", "utf-8")
    spec.cookies = {"file": str(og_tmp / "wb.txt")}
    em = KindEm()
    eng.run(spec, em)
    assert em.error_kinds == ["need_login"] and "Cookie 可能已失效" in em.errors[0]
    assert FakeDownloader.instances[-1].files, "the anonymous listing still downloads"
    assert not em.incomplete, "a complete anonymous listing is not incomplete"
    assert not (og_tmp / "weibo" / "人民日报" / INCOMPLETE_FILE).exists()


# ====================================================================== Threads
def test_threads_network_error_on_page_2_keeps_files_and_marks_incomplete(th, og_tmp):
    fx = load("threads", "profile_page")
    eng, spec, em, sess = th(og_tmp, "https://www.threads.com/@nasa", th_profile_html(fx))
    page1 = copy.deepcopy(load("threads", "profile_page2"))
    page1["mediaData"]["page_info"] = {"has_next_page": True, "end_cursor": "c1"}
    calls = {"n": 0}

    def gql(m, u, kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeResponse(200, body={"data": page1})
        raise requests.ConnectionError("Connection reset by peer")

    sess.routes.insert(0, (th_api.BASE + "/api/graphql", gql))
    eng.run(spec, em)
    assert calls["n"] == 2 and eng.posts == len([p for p in th_posts(page1) if th_api.media_of(p)]) > 0
    assert em.incomplete and "获取中断" in em.text("warn")
    assert marker(og_tmp / "threads" / "nasa")["kind"] == common.INTERRUPTED


# ====================================================================== worker fallback
class _RaisesAfterFiles:
    """Reports two files of one author, then fails in a way no engine planned for."""

    def __init__(self, exc):
        self.exc = exc

    def run(self, spec, em):
        folder = Path(spec.out_dir) / spec.platform / "someone"
        folder.mkdir(parents=True, exist_ok=True)
        em.file("ok", str(folder / "20260101_1_1.jpg"))
        em.file("skip", str(folder / "20260101_2_1.jpg"), "已存在")
        raise self.exc


def _run(monkeypatch, out, url, exc, dry=False):
    import cozone.engines as engines

    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    monkeypatch.setattr(engines, "get_engine", lambda p: _RaisesAfterFiles(exc))
    buf = io.StringIO()
    spec = TaskSpec(url=url, platform="x", kind="profile", out_dir=str(out),
                    options=TaskOptions(dry_run=dry))
    try:
        worker.run_worker(spec, Emitter(buf))
    finally:
        base.set_dry_run(False)
    return events(buf)


@pytest.mark.parametrize("exc", [KeyError("data"), E.RateLimitedError("限流"), E.IncompleteError("列表被截断")],
                         ids=["unknown", "engine-error", "incomplete-error"])
def test_worker_marks_author_folders_when_the_engine_raises_after_files(monkeypatch, og_tmp, exc):
    evs = _run(monkeypatch, og_tmp, "https://x.com/someone", exc)
    done = evs[-1]
    assert done["t"] == "done" and done["ok"] == 1 and done["skip"] == 1 and done["incomplete"] is True
    st = marker(og_tmp / "x" / "someone")
    assert st and st["kind"] == common.INTERRUPTED
    if not isinstance(exc, E.IncompleteError):
        assert [e for e in evs if e["t"] == "error"], "the error itself is still reported"
        assert any("下载中途出错" in e.get("msg", "") for e in evs if e["t"] == "log")


def test_worker_leaves_single_posts_and_dry_runs_alone(monkeypatch, og_tmp):
    evs = _run(monkeypatch, og_tmp / "a", "https://x.com/someone/status/123", KeyError("x"))
    assert evs[-1]["incomplete"] is False and not (og_tmp / "a" / "x" / "someone" / INCOMPLETE_FILE).exists()
    evs = _run(monkeypatch, og_tmp / "b", "https://x.com/someone", KeyError("x"), dry=True)
    assert evs[-1]["incomplete"] is True
    assert not (og_tmp / "b" / "x" / "someone" / INCOMPLETE_FILE).exists(), "a probe writes nothing"


def test_worker_settles_markers_with_failures_that_came_after_finish_listing(monkeypatch, og_tmp):
    """Native engines call finish_listing before their download pool drains: the worker decides again."""
    import cozone.engines as engines

    class Late:
        def run(self, spec, em):
            folder = Path(spec.out_dir) / "x" / "someone"
            folder.mkdir(parents=True)
            em.file("ok", str(folder / "a.jpg"))
            finish_listing(em, folder, complete=True)
            assert not (folder / INCOMPLETE_FILE).exists()
            em.file("fail", str(folder / "b.mp4"), "HTTP 403")          # the pool finishes later

    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    monkeypatch.setattr(engines, "get_engine", lambda p: Late())
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url="https://x.com/someone", platform="x", kind="profile", out_dir=str(og_tmp)),
                      Emitter(buf))
    st = marker(og_tmp / "x" / "someone")
    assert st["kind"] == common.FAILED and st["failed"] == ["b.mp4"]
    assert events(buf)[-1]["incomplete"] is False, "failed files are 「失败 N」, not an incomplete listing"


# ====================================================================== finish_listing: failed files
def _em_with_failures(folder: Path, *names: str) -> Emitter:
    em = Emitter(io.StringIO())
    for n in names:
        em.file("fail", str(folder / n), "HTTP 403")
    return em


def _spec(out, **o) -> TaskSpec:
    return TaskSpec(url="u", platform="x", kind="profile", out_dir=str(out), options=TaskOptions(**o))


def test_failed_files_keep_the_marker_and_twice_the_same_files_give_up(og_tmp):
    folder = og_tmp / "x" / "someone"
    # run 1: two files fail although the listing was complete -> marker kept, next run scans everything
    em = _em_with_failures(folder, "20260101_1_1.mp4", "20260101_2_1.jpg")
    finish_listing(em, folder, complete=True)
    st = marker(folder)
    assert (st["kind"], st["rounds"]) == (common.FAILED, 1)
    assert st["failed"] == ["20260101_1_1.mp4", "20260101_2_1.jpg"]
    assert not em.incomplete, "失败 N is shown by the task itself"
    assert "2 个文件下载失败" in em._stream.getvalue()
    em2 = Emitter(io.StringIO())
    assert make_streak(_spec(og_tmp, stop_on_existing=5), em2, folder).limit == 0
    assert "下载失败" in em2._stream.getvalue() and "完整扫描" in em2._stream.getvalue()
    # run 2 (that full scan): the same files fail again -> give up, the names are logged
    em = _em_with_failures(folder, "20260101_2_1.jpg")
    finish_listing(em, folder, complete=True)
    st = marker(folder)
    assert st["kind"] == common.GAVEUP and st["rounds"] == 2 and st["failed"] == ["20260101_2_1.jpg"]
    log = em._stream.getvalue()
    assert "不再为它们强制完整扫描" in log and "20260101_2_1.jpg" in log
    assert make_streak(_spec(og_tmp, stop_on_existing=5), Emitter(io.StringIO()), folder).limit == 5
    # run 3: still failing -> stays given up (no forced scan), noted quietly
    em = _em_with_failures(folder, "20260101_2_1.jpg")
    finish_listing(em, folder, complete=True)
    assert marker(folder)["kind"] == common.GAVEUP and "之前已多次下载失败" in em._stream.getvalue()
    # a new failure -> a new round 1 (forces one more full scan)
    em = _em_with_failures(folder, "20260101_2_1.jpg", "20260102_9_1.jpg")
    finish_listing(em, folder, complete=True)
    assert marker(folder)["kind"] == common.FAILED and marker(folder)["rounds"] == 1
    # a clean complete run clears everything
    finish_listing(Emitter(io.StringIO()), folder, complete=True)
    assert not (folder / INCOMPLETE_FILE).exists()


def test_failures_of_other_folders_do_not_count_and_post_ids_do(og_tmp):
    a, b = og_tmp / "x" / "a", og_tmp / "x" / "b"
    em = Emitter(io.StringIO())
    em.file("fail", str(b / "1.jpg"), "x")
    finish_listing(em, a, complete=True)
    assert not (a / INCOMPLETE_FILE).exists()
    em.file("fail", "https://www.tiktok.com/@a/video/7", "作品提取失败")      # a post without a file path
    finish_listing(em, a, complete=True)
    assert marker(a)["failed"] == ["https://www.tiktok.com/@a/video/7"]


def test_interrupted_listing_wins_over_a_later_complete_call(og_tmp):
    folder = og_tmp / "x" / "a"
    em = Emitter(io.StringIO())
    finish_listing(em, folder, complete=False, reason="限流")
    finish_listing(em, folder, complete=True)
    assert marker(folder)["kind"] == common.INTERRUPTED and em.incomplete
    common.settle_listings(em)
    assert marker(folder)["kind"] == common.INTERRUPTED


def test_guard_counts_a_skipped_post_as_failed(og_tmp):
    em = Emitter(io.StringIO())
    with common.guard(em, "post42"):
        raise ValueError("bad item")
    assert em.fail == 1 and em.failed == ["post42"]
    finish_listing(em, og_tmp / "x" / "a", complete=True)
    assert marker(og_tmp / "x" / "a")["failed"] == ["post42"]


def test_old_markers_and_odd_files_still_force_a_full_scan(og_tmp):
    folder = og_tmp / "x" / "a"
    folder.mkdir(parents=True)
    (folder / INCOMPLETE_FILE).write_text("2026-10-01 12:00 rate_limited: 429\n", "utf-8")     # written by v0.10
    st = marker(folder)
    assert st["kind"] == common.INTERRUPTED and st["reason"] == "rate_limited: 429"
    assert IncompleteMarker(folder).forces_full_scan()
    (folder / INCOMPLETE_FILE).write_bytes("\ufeffjunk\nkind: nonsense\nrounds: x\n".encode())
    assert IncompleteMarker(folder).forces_full_scan() and marker(folder)["kind"] == common.INTERRUPTED
    assert not IncompleteMarker(og_tmp / "nowhere").forces_full_scan()


# ====================================================================== cap / short markers
def test_cap_marker_forces_only_runs_with_cookies(og_tmp):
    folder = og_tmp / "tiktok" / "nasa"
    em = Emitter(io.StringIO())
    finish_listing(em, folder, complete=True, cap="TikTok 未登录只列出 75 / 800 个作品")
    assert em.incomplete and marker(folder)["kind"] == common.CAP
    m = IncompleteMarker(folder)
    assert not m.forces_full_scan(logged_in=False) and m.forces_full_scan(logged_in=True)
    anon = _spec(og_tmp, stop_on_existing=10)
    assert make_streak(anon, Emitter(io.StringIO()), folder).limit == 10
    (og_tmp / "c.txt").write_text("# Netscape HTTP Cookie File\n", "utf-8")
    logged = _spec(og_tmp, stop_on_existing=10)
    logged.cookies = {"file": str(og_tmp / "c.txt")}
    em2 = Emitter(io.StringIO())
    assert make_streak(logged, em2, folder).limit == 0 and "已登录" in em2._stream.getvalue()
    # an anonymous incremental run keeps the cap marker; a run that lists everything decides it anew
    finish_listing(Emitter(io.StringIO()), folder, complete=True, keep_cap=True)
    assert marker(folder)["kind"] == common.CAP
    finish_listing(Emitter(io.StringIO()), folder, complete=True)
    assert not (folder / INCOMPLETE_FILE).exists()


def test_given_up_failures_keep_an_anonymous_cap_on_record(og_tmp):
    """An anonymous listing that hit the cap and kept failing the same file: the failure is given up (it forces
    nothing), but the cap stays on record - the first run with cookies still scans everything once.  An anonymous
    incremental run keeps it; once the file is fine it is a plain cap marker again; a run with cookies decides anew."""
    folder = og_tmp / "tiktok" / "nasa"
    cap = "TikTok 未登录只列出 75 / 800 个作品"
    for kind in (common.FAILED, common.GAVEUP):
        finish_listing(_em_with_failures(folder, "20260101_777_1.mp4"), folder, complete=True, cap=cap)
        st = marker(folder)
        assert st["kind"] == kind and st["cap"] == cap and cap in st["reason"]
    m = IncompleteMarker(folder)
    assert not m.forces_full_scan(logged_in=False), "given-up failures force nothing"
    assert m.forces_full_scan(logged_in=True), "the cap still needs one run with cookies"
    assert "已登录" in common.full_scan_note(folder)
    # an anonymous incremental run (keep_cap: it cannot list that far) still failing the file: the cap stays
    finish_listing(_em_with_failures(folder, "20260101_777_1.mp4"), folder, complete=True, keep_cap=True)
    st = marker(folder)
    assert st["kind"] == common.GAVEUP and st["cap"] == cap
    # the file is fine again: back to the plain cap marker (cleared, the cap would be forgotten)
    finish_listing(Emitter(io.StringIO()), folder, complete=True, keep_cap=True)
    st = marker(folder)
    assert st["kind"] == common.CAP and st["reason"] == cap and st["cap"] == ""
    # runs with cookies decide anew: the same file failing twice is given up without any cap
    for _ in range(2):
        finish_listing(_em_with_failures(folder, "20260101_777_1.mp4"), folder, complete=True)
    st = marker(folder)
    assert st["kind"] == common.GAVEUP and st["cap"] == "" and not IncompleteMarker(folder).forces_full_scan(True)


def test_short_listing_forces_one_more_scan_then_gives_up(og_tmp):
    folder = og_tmp / "bilibili" / "up"
    for kind, rounds in ((common.SHORT, 1), (common.GAVEUP, 2), (common.GAVEUP, 3)):
        em = Emitter(io.StringIO())
        finish_listing(em, folder, complete=True, short="列出 5 / 共 50")
        st = marker(folder)
        assert em.incomplete and (st["kind"], st["rounds"]) == (kind, rounds)
    assert not IncompleteMarker(folder).forces_full_scan(logged_in=True)
    assert common.listing_short(5, 50) and common.listing_short(97, 100) and not common.listing_short(98, 100)
    assert not common.listing_short(18, 20) and common.listing_short(17, 20) and not common.listing_short(80, 75)
    assert not common.listing_short(5, None) and not common.listing_short(5, 0)


# ====================================================================== X / Instagram / B站
def test_x_syndication_fallback_is_an_incomplete_listing(xe, og_tmp):
    tweets = [{"content": {"tweet": {"id_str": tid, "created_at": "Mon Jan 05 10:00:00 +0000 2026",
                                     "full_text": "t", "user": {"screen_name": "NASA", "name": "NASA"},
                                     "extended_entities": {"media": [{"type": "photo",
                                                                      "media_url_https": f"https://pbs.twimg.com/media/{tid}.png"}]}}}}
              for tid in ("3000", "2000")]
    page = '<html><script id="__NEXT_DATA__" type="application/json">' + json.dumps(
        {"props": {"pageProps": {"timeline": {"entries": tweets}}}}) + "</script></html>"
    sess = x_session()
    sess.route("syndication.twitter.com/srv/timeline-profile", FakeResponse(200, page))

    def gdl_login(spec, em, url, **k):
        raise common.NeedLogin("Unable to retrieve Tweets from this timeline")
    eng, spec, em, _ = xe(og_tmp, "https://x.com/NASA", sess=sess, gdl=gdl_login, kind="profile")
    eng.run(spec, em)
    assert len(FakeDownloader.instances[-1].files) == 2
    assert em.incomplete and "最近 2 条推文" in em.text("warn")
    assert marker(og_tmp / "x" / "NASA")["kind"] == common.INTERRUPTED
    # max_items reached inside those tweets: complete
    eng, spec, em, _ = xe(og_tmp / "m", "https://x.com/NASA", sess=sess, gdl=gdl_login, kind="profile", max_items=1)
    eng.run(spec, em)
    assert not em.incomplete and not (og_tmp / "m" / "x" / "NASA" / INCOMPLETE_FILE).exists()

    # review: with a Cookie configured the hint says it may have expired (not "import one")
    def gdl_media_empty(spec, em, url, **k):
        if url.endswith("/media"):
            return 0                                            # the Cookie timeline answers nothing
        raise common.NeedLogin("Unable to retrieve Tweets from this timeline")
    eng, spec, em, _ = xe(og_tmp / "c", "https://x.com/NASA", sess=sess, gdl=gdl_media_empty, kind="profile")
    spec.cookies = {"file": str(og_tmp / "x.txt")}
    eng.run(spec, em)
    assert em.incomplete and "Cookie 可能已失效" in em.text("warn") and "导入 X 的 Cookie 后" not in em.text("warn")


def test_instagram_cookie_login_failure_reports_need_login_then_lists_anonymously(ig, og_tmp, monkeypatch):
    from cozone.engines import gdl_runner

    def gdl_login(spec, em, url, **kw):
        raise common.NeedLogin("该内容需要登录（gallery-dl 提示需要 Cookie）")
    monkeypatch.setattr(gdl_runner, "run_gallery_dl", gdl_login)
    eng, spec, _, _ = ig(og_tmp, "https://www.instagram.com/nasa/")
    spec.cookies = {"file": str(og_tmp / "ig.txt")}
    em = KindEm()
    eng.run(spec, em)
    assert em.error_kinds == ["need_login"] and "Cookie 可能已失效" in em.errors[0]
    assert len(FakeDownloader.instances[-1].files) == 9 and not em.incomplete
    # v0.18: an unrelated extraction failure is no proof the Cookie expired. It must fail without any anonymous
    # fallback, rather than issuing another batch of requests (which could hide a refused logged-in API call).
    downloads = len(FakeDownloader.instances)
    monkeypatch.setattr(gdl_runner, "run_gallery_dl", lambda spec, em, url, **kw: (_ for _ in ()).throw(OSError("x")))
    eng, spec, _, _ = ig(og_tmp / "b", "https://www.instagram.com/nasa/")
    spec.cookies = {"file": str(og_tmp / "ig.txt")}
    em = KindEm()
    with pytest.raises(E.TransientError, match="OSError: x"):
        eng.run(spec, em)
    assert em.error_kinds == [] and len(FakeDownloader.instances) == downloads


def test_bilibili_arc_search_shorter_than_its_total_is_incomplete(bl, og_tmp):
    archives = load("bilibili", "space_archives_page1")
    sess = bl_session(wbi_fail=False)
    vlist = [{"bvid": a["bvid"], "title": a["title"], "created": a["pubdate"], "pic": a["pic"], "author": "UP"}
             for a in archives["archives"]]
    sess.routes.insert(0, ("/x/space/wbi/arc/search", FakeResponse(200, body={
        "code": 0, "data": {"page": {"count": 50}, "list": {"vlist": vlist}}})))
    eng, spec, em, grabs = bl(og_tmp, "https://space.bilibili.com/528182630", sess=sess, kind="profile")
    eng.run(spec, em)
    assert len(grabs) == len(vlist)
    assert "本次投稿列表由 arc/search 列出" in em.text() and f"列出 {len(vlist)} / 共 50 个视频" in em.text()
    assert em.incomplete
    st = marker(og_tmp / "bilibili" / "叨叨冯聊音乐")
    assert st["kind"] == common.SHORT and "arc/search" in st["reason"]
    # the fallback sources are logged, never judged (their totals differ slightly from arc/search's)
    eng, spec, em, _ = bl(og_tmp / "f", "https://space.bilibili.com/528182630", kind="profile")
    eng.run(spec, em)
    assert "本次投稿列表由 recArchivesByKeywords 列出" in em.text() and not em.incomplete


# ====================================================================== gallery-dl: extractor error mid-listing
@pytest.mark.parametrize("kind,folder", [("profile", True), ("collection", False), ("single", False)])
def test_gallery_dl_extractor_error_after_files_cuts_the_listing(monkeypatch, og_tmp, kind, folder):
    """Review: the extractor raising after it yielded files (real gallery-dl job, fake extractor) -> the profile's
    folder keeps the marker; a list / collection without an author folder is still flagged incomplete; a single
    post is not a listing."""
    from gallery_dl import exception

    from cozone.engines import gdl_runner as GDL
    from test_gdl_media import LocalCDN, Recorder, install_fake_extractor, spec_for, x_messages

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    cdn = LocalCDN({"a.jpg": b"J" * 5000})
    try:
        fake = install_fake_extractor(monkeypatch, x_messages(cdn), "https://x.com", "https://x.com/")
        orig = fake.items

        def items(self):
            yield from orig(self)
            raise exception.HttpError("'500 Internal Server Error' for 'https://x.com/i/api/graphql/page2'")
        monkeypatch.setattr(fake, "items", items)
        target = og_tmp / "x" / "someone"
        em = Emitter(Recorder())
        GDL.run_gallery_dl(spec_for("x", "https://x.com/someone", og_tmp, kind=kind, stop_on_existing=5), em,
                           "https://x.com/someone/media", directory=["x", "someone"],
                           post_key_fields=("tweet_id", "id"), incremental_folder=target if folder else None)
    finally:
        cdn.close()
    assert em.ok == 1
    assert em.incomplete is (kind != "single")
    st = marker(target)
    assert (st.get("kind") == common.INTERRUPTED) if folder else st == {}


# ====================================================================== gallery-dl log lines
def test_gallery_dl_post_errors_and_listing_failures_are_recognised():
    """What gdl_runner turns into failed files / an interrupted listing (X / Instagram wording too; the TikTok
    path runs through real gallery-dl in tests/test_incremental_tiktok.py)."""
    import logging

    from cozone.engines import gdl_runner as GDL

    h = GDL._EmitterLogHandler(Emitter(io.StringIO()))
    log = logging.getLogger("og_test_post_failures")
    log.propagate = False
    log.addHandler(h)
    log.setLevel(logging.INFO)
    try:
        log.warning("https://www.tiktok.com/@a: failed to retrieve creator/item_list page 3")     # a retry
        assert h.list_failed == ""
        log.error("https://www.tiktok.com/@a/video/7: Failed to extract post (HttpError: '403 Forbidden' for 'x')")
        log.warning("1234: Error while extracting media files (KeyError: 'variants')")
        log.warning("Missing media in post ABC123")
        log.error("https://www.tiktok.com/@a/video/8: Login required to access this post")
        log.warning("Media unavailable (55 - 'Withheld')")                                   # not ours to count
        log.error("https://www.tiktok.com/@a: failed to retrieve creator/item_list page 3")    # retries used up
    finally:
        log.removeHandler(h)
    assert [p for p, _ in h.post_failures] == ["https://www.tiktok.com/@a/video/7", "1234", "ABC123",
                                               "https://www.tiktok.com/@a/video/8"]
    assert "page 3" in h.list_failed
