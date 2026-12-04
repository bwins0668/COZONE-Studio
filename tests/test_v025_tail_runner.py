"""External .25 draft: real SDK/HTTP -> engine -> worker -> marker, not run yet.

Copy only after authorization; repository conftest supplies ownTemp/AppData guards.
The 180-second case budget stays unchanged. No fake runner result or receipt.
"""
from __future__ import annotations

import copy
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

import site_server as SS
import test_incremental_tiktok as TT
from cozone.core import scheduler as S
from cozone.core import worker
from cozone.core.errors import ErrorKind
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common
from cozone.engines import ig_api as API

PAYLOAD = b"owned loopback TAIL media" * 128
START = 1_800_000_000.0


class Clock:
    def __init__(self):
        self.now = START
        self.waits = []

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds

    def sleep(self, seconds):
        # Only the IG API module's sleep namespace is replaced, never global time.
        self.waits.append(seconds)


@pytest.fixture(autouse=True)
def owned_runtime(monkeypatch, fresh_appdata):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    base.set_ignore_deleted(False)
    yield
    base.set_ignore_deleted(False)


@pytest.fixture
def clock(monkeypatch):
    value = Clock()
    monkeypatch.setattr(common, "clock", value)
    return value


@pytest.fixture
def server():
    with SS.SiteServer() as value:
        value.add("media.tail.fixture.test", "/media.mp4", PAYLOAD)
        value.add("media.tail.fixture.test", "/media.jpg", PAYLOAD)
        yield value


def _spec(out, platform, *, excluded=False):
    url = f"https://www.tiktok.com/@{TT.USER}" if platform == "tiktok" else "https://www.instagram.com/tail_author/"
    return TaskSpec(url=url, platform=platform, kind="profile", out_dir=str(out),
                    options=TaskOptions(sleep=0, timeout=3, file_workers=2, chunks=1,
                                        captions=False, stop_on_existing=1,
                                        date_to="20000101" if excluded else None))


def _run(spec, server):
    # Each run has a new emitter and serialized spec, just like an actual worker.
    from gallery_dl.extractor import tiktok as gtt

    gtt.TiktokExtractor.rehydration_data_cache.clear()
    gtt.TiktokExtractor.rehydration_data_app_context_cache.clear()
    before = (gtt.TiktokExtractor._extract_rehydration_data, gtt.TiktokItemListRequest.exit_early,
              gtt.TiktokPaginationRequest.execute)
    rec = TT.Recorder()
    with SS.local_only(server) as guard:
        em = worker.run_worker(TaskSpec.from_json(spec.to_json()), Emitter(rec))
    assert guard.attempts == [] and guard.handed == []
    assert not server.misses and not server.problems
    assert (gtt.TiktokExtractor._extract_rehydration_data, gtt.TiktokItemListRequest.exit_early,
            gtt.TiktokPaginationRequest.execute) == before, "runner must restore every SDK patch"
    done = [event for event in rec.events if event.get("t") == "done"]
    assert len(done) == 1 and rec.events[-1] is done[0], rec.events
    return em, rec, done[0]


def _ui_and_retry(spec, em, rec, done, clock):
    # Exercise the real scheduler finish policy used by the task row, without Qt,
    # a scheduler loop, a subprocess, an update, or a fabricated completion.
    sched = S.Scheduler(lambda: (1, {}), lambda state: None, auto_retry=lambda: 0)
    sched.clock = clock
    try:
        state = sched.add(TaskSpec.from_json(spec.to_json()))
        state.status = S.RUNNING
        state.ok, state.skip, state.fail = em.ok, em.skip, em.fail
        errors = [event for event in rec.events if event.get("t") == "error"]
        kind = ErrorKind(errors[-1]["kind"]) if errors else None
        sched._finish(state, [event["msg"] for event in errors], False, kind=kind,
                      incomplete=done["incomplete"], completed=True, root_ok=True)
        if em.ok + em.skip:
            assert state.status == S.DONE and state.incomplete is True
            assert state.message.startswith(S.INCOMPLETE_PREFIX), state.message
        else:
            assert state.status == S.FAILED and errors, (state.status, state.message)
            assert kind == ErrorKind.RATE_LIMITED or kind == ErrorKind.TRANSIENT
            assert "完成：" not in state.message, state.message
        before_options = copy.deepcopy(state.spec.options)
        sched.retry(state.id, full_scan=True)
        assert state.status == S.QUEUED and state.interrupted is True
        assert state.spec.options == before_options
        assert state.spec.options.date_to == spec.options.date_to, "补齐 respects the user's date range"
    finally:
        sched.shutdown()


def _rounds(folder, expected, clock):
    marker = common.IncompleteMarker(folder)
    state = marker.read()
    assert state["kind"] == common.INTERRUPTED, state
    assert state["depth"] == state["listed"] == 3, state
    assert state["stuck"] == expected, state
    if expected >= common.STUCK_ROUNDS:
        assert state["recheck"] == int(clock.now) + common.RECHECK_DAYS * 86400, state
        assert not marker.forces_full_scan(), state
    else:
        assert not state["recheck"] and marker.forces_full_scan(), state
    return state


class TikTokFixture(TT.FakeTikTok):
    """Real gallery-dl TikTok extractor parses the existing captured JSON shape.

    Only its platform request boundary is a fixture. Native media requests use
    real loopback HTTP, guarded against every off-machine connection.
    """
    def __init__(self, media):
        super().__init__(n_posts=8, page_size=3, photo_every=0)
        self.cut = ""
        self.page_cursors = set()
        self.refusals = []
        self.waits = []
        self.real_request = None
        for item in self.items:
            video = item["video"]
            video["playAddr"] = media
            video["bitrateInfo"][0]["PlayAddr"]["UrlList"] = [media]

    def reset_run(self):
        self.requests.clear()
        self.ok_cursors.clear()
        self.page_cursors.clear()
        self.refusals.clear()

    def request(self, extr, url, *args, **kwargs):
        assert urlsplit(url).hostname in {"www.tiktok.com", "tiktok.com"}, url
        if urlsplit(url).path.startswith("/api/creator/item_list"):
            cursor = parse_qs(urlsplit(url).query)["cursor"][0]
            if self.cut and cursor not in self.page_cursors and self.page_cursors:
                self.refusals.append((self.cut, url))
                self.requests.append(("list", url, {}))
                if self.cut == "429":
                    # Real SDK HTTP 429 handling/logging/retry classification.
                    # rewrite_transport sends this exact public URL to loopback.
                    return self.real_request(extr, url, *args, **kwargs)
                return TT.FakeResponse(url, "not-json: owned failed listing page")
            self.page_cursors.add(cursor)
        return super().request(extr, url, *args, **kwargs)


def _tiktok(monkeypatch, server):
    from gallery_dl.extractor import common as gcommon

    site = TikTokFixture(server.url("media.tail.fixture.test", "/media.mp4"))
    server.add("www.tiktok.com", "/api/creator/item_list/", b"owned 429", status=429)
    # The real SDK currently uses the same endpoint without a trailing slash.
    server.add("www.tiktok.com", "/api/creator/item_list", b"owned 429", status=429)
    SS.rewrite_transport(monkeypatch, server, ["www.tiktok.com", "tiktok.com"])
    site.real_request = gcommon.Extractor.request
    # Preserve real wait()/sleep() logging and retry counts; elide only their
    # wall-clock sleeps in this module-local namespace, never global time.
    monkeypatch.setattr(gcommon, "time", SimpleNamespace(time=time.time, localtime=time.localtime,
                                                       sleep=site.waits.append))
    monkeypatch.setattr(gcommon.Extractor, "request", lambda self, url, *a, **kw: site.request(self, url, *a, **kw))
    return site


@pytest.mark.parametrize("cut", ["429", "bad-list-page"])
def test_tiktok_real_runner_repeated_same_cut_rests_without_claiming_complete(monkeypatch, og_tmp, server, clock, cut):
    site = _tiktok(monkeypatch, server)
    spec = _spec(og_tmp, "tiktok")
    seeded, _, seeded_done = _run(spec, server)
    assert seeded.ok == 8 and not seeded_done["incomplete"]
    folder = og_tmp / "tiktok" / TT.USER
    paths = list(folder.glob("*.mp4"))
    assert len(paths) == 8 and all(path.read_bytes() == PAYLOAD for path in paths)
    site.cut = cut
    records = []
    for delay in (0, 120, 8 * 3600):
        clock.advance(delay)
        site.reset_run()
        # First cut explicitly scans all; healthy incremental mode would stop
        # before page two after the complete seed, which is not this vector.
        current = replace(spec, options=replace(spec.options, stop_on_existing=0)) if delay == 0 else spec
        em, rec, done = _run(current, server)
        assert site.refusals and len(site.page_cursors) == 1, site.requests
        assert em.skip == 3 and em.ok == 0 and em.fail == 0
        assert done["incomplete"] is True, rec.events
        _ui_and_retry(current, em, rec, done, clock)
        records.append((em, rec, done))
        state = _rounds(folder, 2 if delay == 8 * 3600 else 1, clock)
    assert "下次运行将完整扫描" in records[0][1].logs()
    assert "下次运行将完整扫描" not in records[-1][1].logs()
    assert "下次完整扫描：" in records[-1][1].logs(), records[-1][1].logs()
    before = dict(state)
    clock.advance(3600)
    site.reset_run()
    em, rec, done = _run(spec, server)
    assert not site.refusals and "增量更新" in rec.logs()
    assert common.IncompleteMarker(folder).read() == before
    assert "下次完整扫描" in rec.logs(), "quiet updates must still disclose the unresolved gap and recheck date"
    clock.advance(8 * 86400)
    site.reset_run()
    em, rec, done = _run(spec, server)
    assert site.refusals and em.skip == 3 and done["incomplete"]
    assert "本次是定期的完整扫描" in rec.logs(), rec.logs()
    _rounds(folder, 3, clock)
    # Once the fixture really permits every page, an explicit full scan closes
    # the gap. A quiet incremental scan above it must never do that.
    site.cut = ""
    site.reset_run()
    em, rec, done = _run(replace(spec, options=replace(spec.options, stop_on_existing=0)), server)
    assert em.skip == 8 and not site.refusals and not done["incomplete"]
    assert common.IncompleteMarker(folder).read() == {}


@pytest.mark.parametrize("cut", ["429", "bad-list-page"])
def test_tiktok_seen_but_date_excluded_cut_records_depth_and_keeps_error(monkeypatch, og_tmp, server, clock, cut):
    site = _tiktok(monkeypatch, server)
    spec = _spec(og_tmp, "tiktok")
    seeded, _, _ = _run(spec, server)
    assert seeded.ok == 8
    site.cut = cut
    # Establish the unresolved gap through the real runner, not a forged marker.
    site.reset_run()
    first, _, _ = _run(replace(spec, options=replace(spec.options, stop_on_existing=0)), server)
    assert first.skip == 3 and site.refusals
    excluded = _spec(og_tmp, "tiktok", excluded=True)
    folder = og_tmp / "tiktok" / TT.USER
    for delay in (8 * 3600, 120):
        clock.advance(delay)
        site.reset_run()
        em, rec, done = _run(excluded, server)
        assert site.refusals and len(site.page_cursors) == 1
        assert em.ok + em.skip + em.fail == 0
        assert done["incomplete"] is True, rec.events
        assert [e for e in rec.events if e.get("t") == "error"], rec.events
        assert "已列出" in rec.logs() and "尚无" in rec.logs(), rec.logs()
        _ui_and_retry(excluded, em, rec, done, clock)
        state = common.IncompleteMarker(folder).read()
        assert state["depth"] == state["listed"] == 3 and state["stuck"] == 2, state
        assert state["recheck"] > clock.now
    # A retry within ROUND_GAP must neither count another round nor move its due date.
    assert state["round_at"] == int(clock.now - 120)


class InstagramFixture:
    def __init__(self, server):
        self.cut = False
        self.no_address = False
        self.first_pages = self.refusals = 0
        self.nodes = [{"pk": str(i), "code": f"TAIL{i}", "taken_at": 1_790_000_000 - i * 86400,
                       "media_type": 1, "user": {"username": "tail_author"},
                       "image_versions2": {"candidates": [{"url": server.url("media.tail.fixture.test", "/media.jpg"),
                                                            "width": 10, "height": 10}]}}
                      for i in range(4)]
        server.add("www.instagram.com", "/tail_author/", '<html>"profile_id":"4242","lsd":"owned-lsd"</html>')
        server.add("www.instagram.com", "/api/graphql", self.answer, method="POST")

    def answer(self, hit):
        form = parse_qs(hit.body.decode("utf-8"))
        assert form["fb_api_req_friendly_name"] == [API.Q_TIMELINE], form
        after = json.loads(form["variables"][0])["after"]
        if after is None:
            self.first_pages += 1
            nodes = copy.deepcopy(self.nodes[:3])
            if self.no_address:
                for node in nodes:
                    node.pop("image_versions2")
            conn = {"edges": [{"node": node} for node in nodes],
                    "page_info": {"has_next_page": True, "end_cursor": "owned-page-2"}}
        else:
            assert after == "owned-page-2"
            if self.cut:
                self.refusals += 1
                return 429, {"Content-Type": "application/json"}, b'{"message":"Please wait a few minutes"}'
            conn = {"edges": [{"node": self.nodes[3]}], "page_info": {"has_next_page": False, "end_cursor": None}}
        return 200, {"Content-Type": "application/json"}, json.dumps({"data": {API.ROOTS[API.Q_TIMELINE]: conn}}).encode()


@pytest.mark.parametrize("empty", ["date-excluded", "no-address"])
def test_instagram_real_http_seen_posts_without_files_keep_cut_depth_and_error(
        monkeypatch, og_tmp, server, clock, empty):
    site = InstagramFixture(server)
    SS.rewrite_transport(monkeypatch, server, ["www.instagram.com"])
    monkeypatch.setattr(API, "time", SimpleNamespace(sleep=clock.sleep))
    spec = _spec(og_tmp, "instagram")
    seeded, _, seeded_done = _run(spec, server)
    assert seeded.ok == 4 and not seeded_done["incomplete"]
    site.cut = True
    first, _, _ = _run(replace(spec, options=replace(spec.options, stop_on_existing=0)), server)
    assert first.skip == 3 and site.refusals == 3, "real timeline must hit the owned second-page 429"
    folder = og_tmp / "instagram" / "tail_author"
    empty_spec = _spec(og_tmp, "instagram", excluded=empty == "date-excluded")
    site.no_address = empty == "no-address"
    clock.advance(8 * 3600)
    em, rec, done = _run(empty_spec, server)
    assert site.refusals == 6 and em.ok + em.skip + em.fail == 0
    assert done["incomplete"] is True, rec.events
    errors = [event for event in rec.events if event.get("t") == "error"]
    assert len(errors) == 1 and errors[0]["kind"] == ErrorKind.RATE_LIMITED.value, rec.events
    assert "已列出 3" in rec.logs() and "尚无" in rec.logs(), rec.logs()
    assert "已下载的 3 个作品保留" not in rec.logs(), "seen metadata is not a downloaded work"
    _rounds(folder, 2, clock)
    _ui_and_retry(empty_spec, em, rec, done, clock)
    old = common.IncompleteMarker(folder).read()
    clock.advance(120)
    em, rec, done = _run(empty_spec, server)
    assert site.refusals == 9 and done["incomplete"] and em.ok + em.skip + em.fail == 0
    assert common.IncompleteMarker(folder).read() == old
    # Captured wait policy is still 30/90 for each anonymous 429; only wall time is elided.
    assert clock.waits.count(30) == clock.waits.count(90) == 3, clock.waits

