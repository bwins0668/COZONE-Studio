"""Independent engine cancellation/resource checks, with real gallery-dl jobs and loopback only."""
from __future__ import annotations

import pytest
import builtins
import errno
from pathlib import Path

import site_server as SS
from cozone.core.events import StopRequested
from cozone.core.errors import DiskFullError, ErrorKind, NeedVerifyError, RateLimitedError
from cozone.engines import gdl_runner as GDL, instagram_engine as IG
from test_contracts_v018_engines import CDN, FAKE, install_gdl, make_em, spec_of
from test_twitch_engine import SLUG, run as twitch_run, site as twitch_site  # noqa: F401


def test_gallery_dl_cancellation_drains_the_native_pool_and_closes_its_session(monkeypatch, og_tmp):
    from gallery_dl.extractor.common import Message

    made, closed = [], []
    original = GDL.MediaDownloader

    def downloader(*args, **kwargs):
        dl = original(*args, **kwargs)
        made.append(dl)
        close = dl.session.close
        dl.session.close = lambda: closed.append(True) or close()
        return dl

    monkeypatch.setattr(GDL, "MediaDownloader", downloader)
    with SS.SiteServer() as server:
        server.add(CDN, "/file.jpg", b"J" * 300)
        SS.rewrite_transport(monkeypatch, server, ["fake.example.test", CDN])

        def items(ex):
            kw = {"id": "1", "user": "alice", "filename": "file", "extension": "jpg"}
            yield Message.Directory, "", kw
            yield Message.Url, f"https://{CDN}/file.jpg", kw
            raise StopRequested("cancel")

        install_gdl(monkeypatch, FAKE, items)
        em, _ = make_em()
        with SS.local_only(server):
            try:
                with pytest.raises(StopRequested):
                    GDL.run_gallery_dl(spec_of(FAKE + "/user", og_tmp, "x"), em, guard=True)
                drained = bool(made) and made[0].pool._shutdown
                was_closed = bool(closed)
            finally:
                for dl in made:
                    dl.wait()
                    dl.session.close()
        assert drained and was_closed, "a cancelled extraction must not leave native file jobs or HTTP pools alive"


def test_anonymous_instagram_closes_the_public_session_after_an_extraction_error(monkeypatch, og_tmp):
    import requests

    session = requests.Session()
    closed = []
    original_close = session.close
    monkeypatch.setattr(session, "close", lambda: closed.append(True) or original_close())
    monkeypatch.setattr(IG, "make_session", lambda spec: session)
    engine = IG.InstagramEngine()

    def interrupted(code):
        raise StopRequested("cancel")

    monkeypatch.setattr(engine, "_single", interrupted)
    em, _ = make_em()
    with SS.local_only(), pytest.raises(StopRequested):
        engine.run(spec_of("https://www.instagram.com/p/ABC/", og_tmp, "instagram"), em)
    assert closed and engine.dl.pool._shutdown


def test_verification_is_not_hidden_by_a_download_pool_disk_error(monkeypatch, og_tmp):
    from gallery_dl.extractor.common import Message

    original = GDL.MediaDownloader

    def downloader(*args, **kwargs):
        dl = original(*args, **kwargs)
        wait = dl.wait

        def disk_error():
            wait()
            raise DiskFullError("No space left on device")

        dl.wait = disk_error
        return dl

    monkeypatch.setattr(GDL, "MediaDownloader", downloader)
    with SS.SiteServer() as server:
        server.add(CDN, "/file.jpg", b"J" * 300)
        server.add_json("fake.example.test", "/api/graphql", {"message": "checkpoint_required"}, status=400)
        SS.rewrite_transport(monkeypatch, server, ["fake.example.test", CDN])

        def items(ex):
            kw = {"id": "1", "user": "alice", "filename": "file", "extension": "jpg"}
            yield Message.Directory, "", kw
            yield Message.Url, f"https://{CDN}/file.jpg", kw
            ex.request(FAKE + "/api/graphql", interval=False)

        install_gdl(monkeypatch, FAKE, items)
        em, _ = make_em()
        with SS.local_only(server), pytest.raises(NeedVerifyError):
            GDL.run_gallery_dl(spec_of(FAKE + "/user", og_tmp, "instagram"), em, instagram=True)


@pytest.mark.parametrize("protection", [NeedVerifyError("checkpoint_required"), RateLimitedError("HTTP 429")])
def test_a_worker_reports_protection_even_when_a_local_write_also_failed(monkeypatch, og_tmp, protection):
    from cozone.core import worker
    from cozone import engines

    class Refused:
        def run(self, spec, em):
            em.stop_local(DiskFullError("No space left on device"))
            raise protection

    monkeypatch.setattr(engines, "get_engine", lambda platform: Refused())
    em, rec = make_em()
    with SS.local_only():
        worker.run_worker(spec_of("https://www.instagram.com/p/ABC/", og_tmp, "instagram"), em)
    errors = [e for e in rec.events if e.get("t") == "error"]
    assert any(e.get("local") == "disk" for e in errors)
    if isinstance(protection, NeedVerifyError):
        assert any(e.get("need_verify") for e in errors), "a disk error must not release a challenged account"
    else:
        assert any(e.get("t") == "rate_limited" and e.get("cut") for e in rec.events)


def test_a_challenge_holds_the_account_even_while_the_task_waits_for_its_drive(monkeypatch, og_tmp, fresh_appdata):
    from cozone.core import scheduler as S, login_guard

    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    login_guard._state = login_guard._sig = None
    s = S.Scheduler(lambda: (2, {}), lambda st: None)
    spec = spec_of("https://www.instagram.com/p/ABC/", og_tmp, "instagram")
    spec.cookies = {"file": "synthetic.txt"}
    st = s.add(spec)
    st.status = S.RUNNING
    try:
        s._finish(st, ["checkpoint_required", "下载目录不可用"], False,
                  kind=ErrorKind.NEED_VERIFY, local="root", root_ok=False, completed=True)
        assert st.status == S.QUEUED and st.local_wait == "root"
        assert login_guard.blocks("instagram", {"file": "synthetic.txt"})
    finally:
        s.shutdown()
        login_guard._state = login_guard._sig = None


def test_real_twitch_short_write_is_local_and_never_marked_done(twitch_site, monkeypatch, og_tmp):  # noqa: F811
    original = builtins.open
    broken = []

    class ShortWrite:
        def __init__(self, file):
            self.file = file

        def __getattr__(self, key):
            return getattr(self.file, key)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self.file.__exit__(*exc)

        def write(self, data):
            self.file.write(data[:8])
            self.file.flush()
            broken.append(True)
            raise OSError(errno.ENOSPC, "No space left on device")

    def disk_full(file, mode="r", *args, **kwargs):
        opened = original(file, mode, *args, **kwargs)
        if isinstance(file, (str, Path)) and str(file).endswith(".mp4.part") and "b" in mode and "w" in mode:
            return ShortWrite(opened)
        return opened

    monkeypatch.setattr(builtins, "open", disk_full)
    with pytest.raises(DiskFullError):
        twitch_run(twitch_site, og_tmp, f"https://clips.twitch.tv/{SLUG}")
    assert broken and not list(og_tmp.rglob("*.mp4"))
    assert not any(SLUG in p.read_text("utf-8") for p in og_tmp.rglob(".og_done.txt"))
