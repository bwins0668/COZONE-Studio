"""Runaway limits count offered items, including files already present; all requests stay on loopback."""
from __future__ import annotations

import logging

import pytest

import site_server as SS
from cozone.engines import gdl_runner as GDL
from test_contracts_v018_engines import CDN, FAKE, install_gdl, make_em, spec_of


@pytest.mark.parametrize("mode,expected", [("same-url", 5), ("empty-pages", 50), ("same-file", 6),
                                          ("distinct-existing", 60), ("request-cap", 3)])
def test_guard_stops_empty_or_repeating_pages_but_accepts_distinct_existing_posts(og_tmp, monkeypatch, mode, expected):
    from gallery_dl.extractor.common import Message

    with SS.SiteServer() as server:
        for n in range(70):
            server.add("fake.example.test", f"/page/{n}", b"ok")
        server.add(CDN, "/file.jpg", b"J" * 300)
        SS.rewrite_transport(monkeypatch, server, ["fake.example.test", CDN])
        folder = og_tmp / "x" / "alice"
        folder.mkdir(parents=True)
        for n in range(60):
            (folder / f"{n}.jpg").write_bytes(b"J" * 300)
        def items(ex):
            for n in range(60):
                fixed = mode in ("same-url", "same-file")
                ex.request(FAKE + f"/page/{0 if fixed else n}", interval=False)
                if mode in ("same-file", "distinct-existing", "request-cap"):
                    pid = 0 if mode == "same-file" else n
                    kw = {"id": str(pid), "user": "alice", "filename": str(pid), "extension": "jpg"}
                    yield Message.Directory, "", kw
                    yield Message.Url, f"https://{CDN}/file.jpg", kw
        install_gdl(monkeypatch, FAKE, items)
        if mode == "request-cap":
            monkeypatch.setattr(GDL, "GUARD_REQUESTS", 3)
        em, rec = make_em()
        with SS.local_only(server):
            GDL.run_gallery_dl(spec_of(FAKE + "/user/a", og_tmp, "x", stop_on_existing=0), em,
                               directory=["x", "{user}"], filename="{filename}.{extension}", guard=True)
        assert len([h for h in server.hits if h.path.startswith("/page/")]) == expected
        assert bool(em.incomplete) == (mode != "distinct-existing")
        assert any("原地打转" in s for s in rec.logs()) == (mode != "distinct-existing")


def test_retryable_non_success_responses_do_not_count_as_empty_successes(og_tmp, monkeypatch):
    from gallery_dl.extractor.common import Message

    with SS.SiteServer() as server:
        server.add("fake.example.test", "/retry", b"ok")
        server.add("fake.example.test", "/retry", b"busy", status=429, times=4)
        server.add(CDN, "/a.jpg", b"J" * 300)
        SS.rewrite_transport(monkeypatch, server, ["fake.example.test", CDN])
        def items(ex):
            for _ in range(8):
                ex.request(FAKE + "/retry", fatal=None, interval=False)
            kw = {"id": "a", "user": "alice", "filename": "a", "extension": "jpg"}
            yield Message.Directory, "", kw
            yield Message.Url, f"https://{CDN}/a.jpg", kw
        install_gdl(monkeypatch, FAKE, items)
        em, _ = make_em()
        with SS.local_only(server):
            GDL.run_gallery_dl(spec_of(FAKE + "/user/a", og_tmp, "x"), em, guard=True)
        assert em.ok == 1 and not em.incomplete and server.count("fake.example.test", "/retry") == 8


def test_guard_error_history_is_bounded_without_changing_default():
    for limit, expected in [(0, 220), (200, 200)]:
        em, _ = make_em()
        handler = GDL._EmitterLogHandler(em, max_errors=limit)
        for n in range(220):
            handler.emit(logging.LogRecord("fake", logging.ERROR, "", 0, f"error {n}", (), None))
        assert len(handler.errors) == expected and handler.errors[-1] == "error 219"
