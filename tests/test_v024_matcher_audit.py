"""Three real loopback boundary regressions; draft only, never executed here.

Use with the existing repository conftest/profile/network guards. The existing
fake extractor yields fixture messages, but GalleryDL's real job, native media
downloader, SitesEngine, worker events and incomplete-marker writes all run.
No fake successful receipts, patched runner results or real platform requests.
"""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

import site_server as SS
from cozone.core import sites, worker
from cozone.core.errors import EngineError
from cozone.core.input_analysis import analyse_input, candidates_from_text
from cozone.engines import base, common
from cozone.engines.sites_engine import NOTHING_TEXT, SitesEngine
from tests.test_gdl_media import make_em
from tests.test_sites_engine import SITE, file_kw, install_ie, install_site, post, sites_spec

PAYLOAD = b"owned actual loopback image bytes" * 200
PRIVATE = "private-matcher-fault-must-not-be-user-text"
CHILD = "https://unresolved-child.example/post/2"


@pytest.fixture(autouse=True)
def isolated_matcher(monkeypatch, fresh_appdata):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)
    sites._reset_for_tests()
    try:
        yield
    finally:
        sites._reset_for_tests()


@pytest.fixture
def server():
    with SS.SiteServer() as instance:
        instance.add("media.fixture.test", "/saved.jpg", PAYLOAD)
        yield instance


def _warm_gallery(monkeypatch, url):
    matched = sites.match(url)
    assert (matched.verdict, matched.kernel) == ("ok", "gallery-dl")
    # Own the minimum table for this vector. Actual gallery find and real jobs
    # remain in use; an unrelated bundled extractor cannot accidentally mask it.
    monkeypatch.setattr(sites._K, "ytdl_owned", [])
    monkeypatch.setattr(sites._K, "ytdl_free", [])
    return matched


def _done(recorder):
    rows = [event for event in recorder.events if event.get("t") == "done"]
    assert len(rows) == 1
    return rows[0]


def test_actual_saved_gallery_file_then_unknown_child_cannot_finish_a_profile_complete(
        monkeypatch, og_tmp, server):
    from gallery_dl.extractor.common import Message

    url = SITE + "/user/alice"
    media = server.url("media.fixture.test", "/saved.jpg")
    saved = threading.Event()
    reached_child = threading.Event()
    matcher_faults = []
    cls = install_site(monkeypatch, [], subcategory="user")

    def messages(self):
        yield Message.Directory, "", post(1)
        yield Message.Url, media, file_kw(1, "saved")
        # Synchronize on the REAL Emitter.file after the downloader wrote bytes,
        # never a sleep or an assumed scheduling order.
        assert saved.wait(10), "first real media file did not finish before child vector"
        reached_child.set()
        yield Message.Queue, CHILD, {}

    monkeypatch.setattr(cls, "items", messages)
    matched = _warm_gallery(monkeypatch, url)
    assert matched.kind == "profile"
    original_find = sites._K.gdl_find

    def find(target):
        if target == CHILD:
            assert saved.is_set()
            matcher_faults.append(target)
            raise RuntimeError(PRIVATE)
        return original_find(target)

    monkeypatch.setattr(sites._K, "gdl_find", find)
    em, rec = make_em()
    original_file = em.file

    def file_event(status, name, *args, **kwargs):
        result = original_file(status, name, *args, **kwargs)
        if status == "ok":
            assert Path(name).read_bytes() == PAYLOAD
            saved.set()
        return result

    monkeypatch.setattr(em, "file", file_event)
    spec = sites_spec(url, og_tmp)
    try:
        with SS.local_only(server) as guard:
            worker.run_worker(spec, em)
        assert guard.attempts == []
        assert reached_child.is_set() and matcher_faults == [CHILD]
        assert em.ok == 1 and len(rec.files("ok")) == 1
        path = Path(rec.files("ok")[0]["path"])
        assert path.read_bytes() == PAYLOAD
        done = _done(rec)
        assert done["ok"] == 1 and done["incomplete"] is True, rec.events
        marker = common.IncompleteMarker(path.parent).read()
        assert marker and "本地" in marker["reason"] and "gallery-dl" in marker["reason"], marker
        assert PRIVATE not in rec.text()
    finally:
        # No blocked fixture generator can survive assertion/runner failure.
        saved.set()


def test_real_empty_gallery_then_working_fault_does_not_claim_the_site_has_no_content(
        monkeypatch, og_tmp, server):
    url = SITE + "/post/empty"
    fallback_faults = []
    extraction_attempts = []

    def never_extract(ie, target):
        extraction_attempts.append(target)
        raise AssertionError("yt-dlp extraction after working() could not be determined")

    ie = install_ie(monkeypatch, r"https?://fakesite\.example/post/(?P<id>\w+)",
                    never_extract, name="AuditFallback")
    cls = install_site(monkeypatch, [])
    matched = sites.match(url)
    assert (matched.verdict, matched.kernel) == ("ok", "gallery-dl")
    monkeypatch.setattr(sites._K, "ytdl_owned", [])
    monkeypatch.setattr(sites._K, "ytdl_free", [ie])
    rows = analyse_input(candidates_from_text(url, 1), site_verdicts={url: matched}).rows
    assert len(rows) == 1 and rows[0].decision == "ready"
    armed = []
    original_items = cls.items

    def working_fault(cls):
        fallback_faults.append(url)
        raise RuntimeError(PRIVATE)

    def empty_then_fault(self):
        yield from original_items(self)
        # Initial input/match was healthy; only the actual completed empty
        # gallery listing arms this SDK failure at the fallback boundary.
        armed.append(True)
        monkeypatch.setattr(ie, "working", classmethod(working_fault))

    monkeypatch.setattr(cls, "items", empty_then_fault)
    em, rec = make_em()
    with SS.local_only(server) as guard:
        with pytest.raises(EngineError) as caught:
            SitesEngine().run(sites_spec(url, og_tmp), em)
    assert guard.attempts == [] and armed and fallback_faults
    assert not extraction_attempts and not server.hits and not rec.files()
    message = str(caught.value)
    assert "本地" in message and "yt-dlp" in message, message
    assert NOTHING_TEXT not in message and PRIVATE not in message
    assert not (og_tmp / "sites").exists()


def test_healthy_non_direct_gallery_route_and_real_download_ignore_unrelated_free_ie_fault(
        monkeypatch, og_tmp, server):
    url = SITE + "/post/healthy"
    media = server.url("media.fixture.test", "/saved.jpg")
    install_site(monkeypatch, [("dir", post(1)), ("url", media, file_kw(1, "saved"))])
    _warm_gallery(monkeypatch, url)
    unrelated_calls = []

    class UnrelatedFreeVideo:
        IE_NAME = "unrelated-free-video"

        @classmethod
        def ie_key(cls):
            return "UnrelatedFreeVideo"

        @classmethod
        def suitable(cls, target):
            unrelated_calls.append(target)
            raise RuntimeError(PRIVATE)

        @classmethod
        def working(cls):
            raise AssertionError("unrelated free extractor must not be used")

    monkeypatch.setattr(sites._K, "ytdl_free", [UnrelatedFreeVideo])
    monkeypatch.setattr(sites, "_CACHE", {})
    matched = sites.match(url)
    assert (matched.verdict, matched.kernel) == ("ok", "gallery-dl"), matched
    assert unrelated_calls == [], "non-direct gallery ownership is already fully checked"
    em, rec = make_em()
    with SS.local_only(server) as guard:
        worker.run_worker(sites_spec(url, og_tmp), em)
    assert guard.attempts == [] and unrelated_calls == []
    assert em.ok == 1 and em.fail == 0 and len(rec.files("ok")) == 1
    assert Path(rec.files("ok")[0]["path"]).read_bytes() == PAYLOAD
    assert _done(rec)["incomplete"] is False
    assert not [e for e in rec.events if e.get("t") == "error"]


def test_foreign_thread_and_handled_nested_matcher_faults_do_not_poison_a_real_gallery_job(
        monkeypatch, og_tmp, server):
    from gallery_dl.extractor.common import Message

    url = SITE + "/post/scoped"
    media = server.url("media.fixture.test", "/saved.jpg")
    thread_url = "https://foreign-scope.example/post/1"
    nested_url = "https://nested-scope.example/post/1"
    foreign_ready = threading.Event()
    engine_entered = threading.Event()
    foreign_checked = threading.Event()
    release = threading.Event()
    foreign_result, thread_errors, nested_result = [], [], []
    cls = install_site(monkeypatch, [])
    _warm_gallery(monkeypatch, url)
    original_find = sites._K.gdl_find

    def find(target):
        if target in (thread_url, nested_url):
            raise RuntimeError(PRIVATE)
        return original_find(target)

    monkeypatch.setattr(sites._K, "gdl_find", find)

    def messages(self):
        engine_entered.set()
        assert foreign_checked.wait(10), "foreign check did not overlap the real gallery scope"
        # The nested operation handles its own failure. It must restore the
        # outer job's collector instead of leaving the failed inner one active.
        with sites.capture_matcher_faults() as nested:
            reason = sites.child_reason(nested_url)
            assert "本地" in reason and "gallery-dl" in reason
        nested_result.extend(nested)
        yield Message.Directory, "", post(1)
        yield Message.Url, media, file_kw(1, "scoped")

    monkeypatch.setattr(cls, "items", messages)

    def foreign_check():
        try:
            with sites.capture_matcher_faults() as faults:
                foreign_ready.set()
                assert engine_entered.wait(10), "real gallery scope never began"
                reason = sites.child_reason(thread_url)
                assert "本地" in reason and "gallery-dl" in reason
                foreign_result.extend(faults)
                foreign_checked.set()
                assert release.wait(10), "owner did not release foreign scope"
        except BaseException as exc:
            thread_errors.append(exc)
            foreign_checked.set()

    thread = threading.Thread(target=foreign_check, name="owned-matcher-scope-audit")
    thread.start()
    em, rec = make_em()
    try:
        assert foreign_ready.wait(10)
        with SS.local_only(server) as guard:
            # Exercise the real runner directly: concurrent SitesNetworkGuard
            # installation is not a supported multi-engine-in-one-process API.
            got, status = SitesEngine()._gallery_dl(sites_spec(url, og_tmp), em, "fakesite.example")
        assert guard.attempts == []
        assert got == 1 and status == 0 and em.ok == 1 and em.fail == 0
        assert len(rec.files("ok")) == 1
        assert Path(rec.files("ok")[0]["path"]).read_bytes() == PAYLOAD
        assert len(foreign_result) == len(nested_result) == 1
        assert all(error.kernel == "gallery-dl" for error in (*foreign_result, *nested_result))
        assert PRIVATE not in rec.text()
    finally:
        engine_entered.set()
        release.set()
        thread.join(15)
        assert not thread.is_alive(), "owned matcher audit thread did not terminate"
    assert thread_errors == []
