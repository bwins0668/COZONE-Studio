"""v0.13 G2: a pasted quote tweet / Threads quote post also downloads the quoted work's media.

The quoted work comes from the answer the engine already has (syndication ``quoted_tweet``, fxtwitter ``quote``,
vxtwitter ``qrt``; Threads ``share_info.quoted_post``) and is saved exactly like a download of the quoted author's
profile: the quoted author's folder, the quoted work's own id and date and caption.  So a file that is there already
is skipped, and the library's 「重复作品」 sees one work.  A quoted work the user deleted from the library is not
brought back (``base.secondary_deleted``): its record stays byte for byte, nothing is revived.  A quoted work that is
gone (deleted / protected) leaves the quote's own media, and the log says so.  Profile listings never expand quotes.

The answers are synthesized from the recorded fixtures (tests/fixtures/x, tests/fixtures/threads), as the v0.13 scout
did; FakeSession / FakeDownloader come from test_engine_parsers; gallery-dl (X with cookies, ``quoted`` on and
``quoted-expand`` off) through test_gdl_media's message replay against a local CDN.
"""
from __future__ import annotations

import copy
import io
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cozone.core import trash, worker
from cozone.core.events import Emitter, parse_line
from cozone.core.library import Library
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base
from cozone.engines.common import day_str
from cozone.engines import gdl_runner as GDL
from cozone.engines import th_api
from cozone.engines import threads_engine as THE
from cozone.engines import x_engine as XE
from test_engine_parsers import (FakeDownloader, FakeEm, FakeResponse, FakeSession, load, spec_for, th_post_html,
                                 th_posts, th_profile_html)
from test_gdl_media import LocalCDN, install_fake_extractor, load_msgs

QID = "2116256206922616862"          # the recorded @NASA tweet: the quoted one
TID = "2116256206922616999"          # the quote tweet (synthetic)
DAY = "20261031"                     # both tweets: 2026-10-30 19:49 UTC = 10-31 in Shanghai
QFILE = f"{DAY}_{QID}_1.jpg"         # what a download of @NASA's profile names the quoted tweet's photo
OWNPIC = "https://pbs.twimg.com/media/OWNPICquoteXYZ.jpg"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)
    base.set_ignore_deleted(False)
    base._deleted_cache.clear()
    FakeDownloader.instances.clear()
    yield
    base.set_ignore_deleted(False)


class WritingDl(FakeDownloader):
    """FakeDownloader that also leaves the file on disk (the worker's 「已删除的作品」 bookkeeping looks there)."""

    def add(self, url, path, headers=None, size=None) -> bool:
        existed = super().add(url, path, headers, size)
        if not existed:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(b"x")
        return existed


# ---------------------------------------------------------------- answers built from the recordings
def synd_answer(own: bool = False, quoted: str = "ok") -> dict:
    """syndication tweet-result of @quoter's tweet TID quoting @NASA's QID (``quoted``: ok / gone / none / text)."""
    syn = load("x", "syndication_tweet")
    q = copy.deepcopy(syn)
    q.update(id_str=TID, text="看这张 https://t.co/quote1", entities={"urls": []},
             user={"id_str": "77", "name": "Quoter", "screen_name": "quoter"})
    q.pop("photos", None)
    if own:
        q["mediaDetails"] = [dict(syn["mediaDetails"][0], media_url_https=OWNPIC)]
    else:
        q.pop("mediaDetails", None)
    if quoted == "ok":
        q["quoted_tweet"] = copy.deepcopy(syn)
    elif quoted == "text":
        q["quoted_tweet"] = {k: v for k, v in syn.items() if k not in ("mediaDetails", "photos")}
    elif quoted == "gone":
        q["quoted_tweet"] = {"__typename": "TweetTombstone",
                             "tombstone": {"text": {"text": "This Post is unavailable."}}}
    return q


def fx_answer(own: bool = False, quoted: str = "ok") -> dict:
    fx = load("x", "fxtwitter_status")
    t = copy.deepcopy(fx["tweet"])
    t.update(id=TID, text="看这张", author={"screen_name": "quoter", "name": "Quoter"},
             url=f"https://x.com/quoter/status/{TID}")
    t["media"] = ({"all": [dict(fx["tweet"]["media"]["all"][0], url=OWNPIC)]} if own else None)
    if quoted == "ok":
        t["quote"] = copy.deepcopy(fx["tweet"])
    elif quoted == "gone":
        t["quote"] = {}
    return dict(fx, tweet=t)


def vx_answer(own: bool = False, quoted: str = "ok") -> dict:
    vx = load("x", "vxtwitter_status")
    d = copy.deepcopy(vx)
    d.update(tweetID=TID, text="看这张", user_screen_name="quoter", user_name="Quoter",
             tweetURL=f"https://twitter.com/quoter/status/{TID}")
    d["media_extended"] = [dict(vx["media_extended"][0], url=OWNPIC)] if own else []
    if quoted == "ok":
        d.update(qrt=copy.deepcopy(vx), qrtURL=f"https://twitter.com/NASA/status/{QID}")
    elif quoted == "gone":
        d.update(qrt=None, qrtURL=f"https://twitter.com/NASA/status/{QID}")
    return d


ANSWERS = {"syndication": synd_answer, "fxtwitter": fx_answer, "vxtwitter": vx_answer}


def x_session(source: str, body: dict) -> FakeSession:
    """Only ``source`` answers (the ones before it in the engine's order are down)."""
    s = FakeSession()
    s.route("cdn.syndication.twimg.com/tweet-result",
            FakeResponse(200, body=body) if source == "syndication" else FakeResponse(404, ""))
    s.route("api.fxtwitter.com/status/",
            FakeResponse(200, body=body) if source == "fxtwitter" else FakeResponse(500, ""))
    s.route("api.vxtwitter.com/i/status/",
            FakeResponse(200, body=body) if source == "vxtwitter" else FakeResponse(404, ""))
    return s


def run_x(monkeypatch, out: Path, sess: FakeSession, tid: str = TID, user: str = "quoter", dl=FakeDownloader,
          **opts) -> FakeEm:
    monkeypatch.setattr(XE, "make_session", lambda spec, headers=None: sess)
    monkeypatch.setattr(XE, "MediaDownloader", dl)
    monkeypatch.setattr(XE, "run_gallery_dl", lambda *a, **k: 0)
    em = FakeEm()
    XE.XEngine().run(spec_for("x", f"https://x.com/{user}/status/{tid}", out, kind="single", **opts), em)
    return em


def added(root: Path) -> list[str]:
    """The files the downloaders were given, relative to ``root`` (sorted)."""
    return sorted(p.relative_to(root).as_posix() for d in FakeDownloader.instances for _, p, _ in d.files)


# ====================================================================== X: the three anonymous sources
@pytest.mark.parametrize("source", list(ANSWERS))
def test_quote_without_own_media_downloads_the_quoted_tweet_like_its_authors_profile(monkeypatch, og_tmp, source):
    em = run_x(monkeypatch, og_tmp, x_session(source, ANSWERS[source]()))
    assert added(og_tmp) == [f"x/NASA/{QFILE}"]
    txt = (og_tmp / "x" / "NASA" / f"{DAY}_{QID}.txt").read_text("utf-8")
    assert "作者: NASA (@NASA)" in txt and f"链接: https://x.com/NASA/status/{QID}" in txt and "看这张" not in txt
    assert not (og_tmp / "x" / "quoter").exists(), "no own media: no folder, no caption for the quote itself"
    assert f"引用的推文：@NASA · {QID}，1 个媒体（存到 @NASA 的文件夹）" in em.text()
    assert f"来源: {source}（@quoter，0 个媒体）" in em.text() and "没有可下载" not in em.text()
    # pasting the quoted tweet itself gives the very same file (the profile name), so re-runs skip across both
    FakeDownloader.instances.clear()
    plain = {"syndication": load("x", "syndication_tweet"), "fxtwitter": load("x", "fxtwitter_status"),
             "vxtwitter": load("x", "vxtwitter_status")}[source]
    run_x(monkeypatch, og_tmp / "direct", x_session(source, plain), tid=QID, user="NASA")
    assert added(og_tmp / "direct") == [f"x/NASA/{QFILE}"]


@pytest.mark.parametrize("source", list(ANSWERS))
def test_quote_with_own_media_downloads_both_with_their_own_captions(monkeypatch, og_tmp, source):
    em = run_x(monkeypatch, og_tmp, x_session(source, ANSWERS[source](own=True)))
    assert added(og_tmp) == [f"x/NASA/{QFILE}", f"x/quoter/{DAY}_{TID}_1.jpg"]
    own = (og_tmp / "x" / "quoter" / f"{DAY}_{TID}.txt").read_text("utf-8")
    quoted = (og_tmp / "x" / "NASA" / f"{DAY}_{QID}.txt").read_text("utf-8")
    assert "作者: Quoter (@quoter)" in own and f"/quoter/status/{TID}" in own and "看这张" in own
    assert "作者: NASA (@NASA)" in quoted and "看这张" not in quoted and "Mars" in quoted
    urls = sorted(u for d in FakeDownloader.instances for u, _, _ in d.files)
    assert urls[0].startswith("https://pbs.twimg.com/media/HV5zzgvXYAAqPJW") and "OWNPIC" in urls[1]
    assert em.fail == 0 and em.ok == 2


@pytest.mark.parametrize("source", list(ANSWERS))
def test_a_quoted_tweet_that_is_gone_leaves_the_own_media_and_says_so(monkeypatch, og_tmp, source):
    em = run_x(monkeypatch, og_tmp / "own", x_session(source, ANSWERS[source](own=True, quoted="gone")))
    assert added(og_tmp / "own") == [f"x/quoter/{DAY}_{TID}_1.jpg"]
    assert XE.QUOTE_GONE_NOTE in em.text() and "没有可下载" not in em.text()
    # nothing of its own either: the warning is the one a tweet without media always got, plus the note
    em = run_x(monkeypatch, og_tmp / "none", x_session(source, ANSWERS[source](quoted="gone")))
    assert not [p for d in FakeDownloader.instances for _, p, _ in d.files if "none" in str(p)]
    assert f"推文 {TID} 没有可下载的图片或视频（@quoter）" in em.text("warn") and XE.QUOTE_GONE_NOTE in em.text()


def test_no_media_on_either_side_keeps_the_old_warning(monkeypatch, og_tmp):
    for quoted in ("none", "text"):
        em = run_x(monkeypatch, og_tmp / quoted, x_session("syndication", synd_answer(quoted=quoted)))
        assert em.text("warn") == f"推文 {TID} 没有可下载的图片或视频（@quoter）"
        assert XE.QUOTE_GONE_NOTE not in em.text() and "引用的推文" not in em.text()
    assert not FakeDownloader.instances or added(og_tmp) == []


def test_filters_apply_to_the_quoted_tweet(monkeypatch, og_tmp):
    em = run_x(monkeypatch, og_tmp, x_session("syndication", synd_answer()), images=False)
    assert added(og_tmp) == [] and not (og_tmp / "x" / "NASA").exists() and em.ok == 0


LATER = 4 * 86400                    # the quote tweet below is 4 days younger than the quoted one


def _younger_quote(source: str, undated_quoted: bool = False) -> tuple[str, dict]:
    """The quote tweet (own photo) made 4 days younger than the quoted @NASA tweet -> (its id, the answer).
    ``undated_quoted``: the quoted tweet's object has no date field (its id is all there is)."""
    tid = str(int(QID) + ((LATER * 1000) << 22))          # snowflake: the milliseconds sit above bit 22
    ts = load("x", "fxtwitter_status")["tweet"]["created_timestamp"] + LATER
    body = ANSWERS[source](own=True)
    if source == "syndication":
        body.update(id_str=tid, created_at=datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
        quoted, key = body["quoted_tweet"], "created_at"
    elif source == "fxtwitter":
        body["tweet"].update(id=tid, created_timestamp=ts)
        quoted, key = body["tweet"]["quote"], "created_timestamp"
    else:
        body.update(tweetID=tid, date_epoch=ts)
        quoted, key = body["qrt"], "date_epoch"
    if undated_quoted:
        del quoted[key]
    return tid, body


@pytest.mark.parametrize("undated", [False, True], ids=["dated", "id-only"])
@pytest.mark.parametrize("source", list(ANSWERS))
def test_each_tweet_keeps_its_own_date(monkeypatch, og_tmp, source, undated):
    """A quote 4 days younger than the quoted tweet: its own photo and caption carry its day, the quoted ones the
    quoted tweet's day (taken from the quoted tweet's own id when its object has no date)."""
    tid, body = _younger_quote(source, undated)
    own_day = day_str(load("x", "fxtwitter_status")["tweet"]["created_timestamp"] + LATER)
    assert own_day != DAY
    run_x(monkeypatch, og_tmp, x_session(source, body), tid=tid)
    assert added(og_tmp) == [f"x/NASA/{QFILE}", f"x/quoter/{own_day}_{tid}_1.jpg"]
    assert (og_tmp / "x" / "NASA" / f"{DAY}_{QID}.txt").exists()
    assert (og_tmp / "x" / "quoter" / f"{own_day}_{tid}.txt").exists()


def test_without_cookies_gallery_dl_is_not_asked_for_the_quoted_tweet(monkeypatch, og_tmp):
    """Guest mode: gallery-dl is the last resort after the three anonymous sources and gets neither ``quoted`` (it
    would fetch the quoted tweet with another request) nor a ``carried`` predicate."""
    calls = []
    monkeypatch.setattr(XE, "make_session", lambda spec, headers=None: x_session("none", {}))
    monkeypatch.setattr(XE, "run_gallery_dl", lambda spec, em, url=None, **kw: calls.append(kw) or 0)
    with pytest.raises(XE.NeedLogin):
        XE.XEngine().run(spec_for("x", f"https://x.com/quoter/status/{TID}", og_tmp, kind="single"), FakeEm())
    assert len(calls) == 1 and "carried" not in calls[0]
    assert "quoted" not in calls[0]["extractor_opts"]["twitter"]


def test_an_existing_quoted_file_is_skipped_and_the_library_sees_one_work(monkeypatch, og_tmp):
    """@NASA's profile was downloaded before: the quote finds the quoted photo there (已存在) and writes nothing new;
    「重复作品」 (Library.duplicate_groups) has nothing to report.  The same photo kept in the quoter's folder - what
    saving the quote's media under the quote would do - is a duplicate it reports."""
    nasa = og_tmp / "x" / "NASA"
    nasa.mkdir(parents=True)
    (nasa / QFILE).write_bytes(b"\xff\xd8 the profile download")
    em = run_x(monkeypatch, og_tmp, x_session("syndication", synd_answer()), captions=False)
    assert em.files == [("skip", str(nasa / QFILE), "已存在")] and em.ok == 0
    assert sorted(p.relative_to(og_tmp).as_posix() for p in og_tmp.rglob("*.jpg")) == [f"x/NASA/{QFILE}"]
    lib = Library(og_tmp / "lib.db")
    lib.scan(og_tmp)
    assert lib.duplicate_groups() == []
    quoter = og_tmp / "x" / "quoter"
    quoter.mkdir(parents=True)
    (quoter / QFILE).write_bytes(b"\xff\xd8 a copy")
    lib.scan(og_tmp)
    assert [sorted(c["author"] for c in g) for g in lib.duplicate_groups()] == [["NASA", "quoter"]]


def _deleted_quoted(root: Path) -> bytes:
    """The quoted tweet was downloaded and then deleted from the library (to the bin): its record in @NASA's
    folder.  Returns the record's bytes."""
    nasa = root / "x" / "NASA"
    nasa.mkdir(parents=True)
    assert trash.record_deleted([str(nasa / QFILE), str(nasa / f"{DAY}_{QID}.txt")]) == 2
    return (nasa / base.DELETED_FILE).read_bytes()


def test_a_quoted_tweet_deleted_from_the_library_stays_away_in_a_pasted_link(monkeypatch, og_tmp):
    """Through the real worker (IGNORE_DELETED on for the pasted link): the quote's own photo - deleted before too -
    comes back and leaves 「已删除的作品」; the quoted one is neither queued nor revived, its caption is not
    written, its record stays byte for byte, and the log says why once."""
    ledger = _deleted_quoted(og_tmp)
    quoter = og_tmp / "x" / "quoter"
    quoter.mkdir(parents=True)
    trash.record_deleted([str(quoter / f"{DAY}_{TID}_1.jpg")])
    sess = x_session("syndication", synd_answer(own=True))
    monkeypatch.setattr(XE, "make_session", lambda spec, headers=None: sess)
    monkeypatch.setattr(XE, "MediaDownloader", WritingDl)
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url=f"https://x.com/quoter/status/{TID}", platform="x", kind="single",
                               out_dir=str(og_tmp), options=TaskOptions(captions=True, sleep=0)), Emitter(buf))
    evs = [parse_line(x) for x in buf.getvalue().splitlines()]
    logs = [e["msg"] for e in evs if e.get("t") == "log"]
    assert added(og_tmp) == [f"x/quoter/{DAY}_{TID}_1.jpg"]
    assert (og_tmp / "x" / "NASA" / base.DELETED_FILE).read_bytes() == ledger
    assert not (og_tmp / "x" / "NASA" / QFILE).exists() and not (og_tmp / "x" / "NASA" / f"{DAY}_{QID}.txt").exists()
    assert logs.count(base.SECONDARY_DELETED_NOTE) == 1
    assert any("已从「已删除的作品」中移除（1 条记录）" in m for m in logs)
    assert trash.deleted_records([str(quoter)]) == [] and len(trash.deleted_records([str(og_tmp / "x" / "NASA")])) == 1
    assert [e for e in evs if e.get("t") == "done"][0]["ok"] == 1 and base.IGNORE_DELETED is False


def test_secondary_check_comes_before_the_downloader(monkeypatch, og_tmp):
    """(IGNORE_DELETED on, the engine alone) nothing of the deleted quoted work ever reaches ``dl.add`` /
    ``file_exists``: ``take_revived`` stays empty."""
    ledger = _deleted_quoted(og_tmp)
    base.set_ignore_deleted(True)
    em = run_x(monkeypatch, og_tmp, x_session("fxtwitter", fx_answer()))
    assert added(og_tmp) == [] and base.take_revived() == []
    assert (og_tmp / "x" / "NASA" / base.DELETED_FILE).read_bytes() == ledger
    assert em.text().count(base.SECONDARY_DELETED_NOTE) == 1 and "没有可下载" not in em.text()


# ====================================================================== X with cookies: gallery-dl ``quoted``
def gdl_messages(cdn, *, own: bool = True) -> list[tuple]:
    """The recorded gallery-dl messages turned into @quoter's tweet TID (its own photo when ``own``) and the quoted
    @NASA tweet QID as gallery-dl yields it with ``quoted`` on (``quote_id`` = the quoting tweet)."""
    rec = load_msgs("x")
    d0, u0 = dict(rec[0]["kwdict"]), dict(rec[1]["kwdict"])
    quoter = dict(d0["author"], id=77, name="quoter", nick="Quoter")
    main = dict(d0, tweet_id=int(TID), conversation_id=int(TID), quoted_id=int(QID), author=quoter, user=quoter,
                content="看这张", count=1 if own else 0)
    quoted = dict(d0, quote_id=int(TID), quote_by="quoter", user=quoter)
    msgs = [("dir", main)]
    if own:
        msgs.append(("url", cdn.url("media", "own.jpg"), dict(u0, **{k: main[k] for k in main if k in u0},
                                                               filename="own")))
    msgs += [("dir", quoted), ("url", cdn.url("media", "q.jpg"), dict(u0, quote_id=int(TID), quote_by="quoter",
                                                                      user=quoter))]
    return msgs


@pytest.fixture
def cdn(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    c = LocalCDN({"own.jpg": b"O" * 3000, "q.jpg": b"Q" * 4000})
    yield c
    c.close()


def _gdl_spy(monkeypatch) -> list:
    calls = []
    real = GDL.run_gallery_dl

    def spy(spec, em, url=None, **kw):
        calls.append(kw)
        return real(spec, em, url, **kw)
    monkeypatch.setattr(XE, "run_gallery_dl", spy)
    return calls


def test_gallery_dl_quoted_tweet_goes_to_its_authors_folder(monkeypatch, og_tmp, cdn):
    install_fake_extractor(monkeypatch, gdl_messages(cdn), "https://x.com", "https://x.com/i/status/")
    calls = _gdl_spy(monkeypatch)
    buf = io.StringIO()
    spec = TaskSpec(url=f"https://x.com/quoter/status/{TID}", platform="x", kind="single", out_dir=str(og_tmp),
                    cookies={"file": str(og_tmp / "nonexistent-cookies.txt")},
                    options=TaskOptions(captions=True, sleep=0, timeout=5, file_workers=2, chunks=1))
    XE.XEngine().run(spec, Emitter(buf))
    opts = calls[0]["extractor_opts"]["twitter"]
    assert opts["quoted"] is True and opts["quoted-expand"] is False and opts["retweets"] is False
    assert calls[0]["carried"] is XE.is_quoted_post and calls[0]["directory"] == ["x", "{author[name]}"]
    assert (og_tmp / "x" / "NASA" / QFILE).read_bytes() == cdn.files["q.jpg"]
    assert (og_tmp / "x" / "quoter" / f"{DAY}_{TID}_1.jpg").read_bytes() == cdn.files["own.jpg"]
    txt = (og_tmp / "x" / "NASA" / f"{DAY}_{QID}.txt").read_text("utf-8")
    assert "作者: NASA (@NASA)" in txt and f"链接: https://x.com/NASA/status/{QID}" in txt
    assert "看这张" in (og_tmp / "x" / "quoter" / f"{DAY}_{TID}.txt").read_text("utf-8")
    # the default options (profiles, lists, guest mode) never ask for quoted tweets
    assert XE.XEngine._gdl_opts()["twitter"].get("quoted") is None


@pytest.mark.parametrize("native", [True, False], ids=["native", "gallery-dl-downloader"])
def test_gallery_dl_skips_a_quoted_work_deleted_from_the_library(monkeypatch, og_tmp, cdn, native):
    ledger = _deleted_quoted(og_tmp)
    install_fake_extractor(monkeypatch, gdl_messages(cdn), "https://x.com", "https://x.com/i/status/")
    buf = io.StringIO()
    em = Emitter(buf)
    base.set_ignore_deleted(True)
    spec = TaskSpec(url=f"https://x.com/quoter/status/{TID}", platform="x", kind="single", out_dir=str(og_tmp),
                    options=TaskOptions(captions=True, sleep=0, timeout=5, file_workers=2, chunks=1))
    GDL.run_gallery_dl(spec, em, f"https://x.com/i/status/{TID}", extractor_opts=XE.XEngine._gdl_opts(**XE.QUOTED_OPTS),
                       directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME, caption=XE.GDL_CAPTION,
                       post_key_fields=("tweet_id", "id"), native_download=native, carried=XE.is_quoted_post)
    evs = [parse_line(x) for x in buf.getvalue().splitlines()]
    files = [(e["status"], Path(e["path"]).name) for e in evs if e.get("t") == "file"]
    assert files == [("ok", f"{DAY}_{TID}_1.jpg")], files
    assert [e["n"] for e in evs if e.get("t") == "total"][-1] == 1
    assert not cdn.stats.for_path("q.jpg"), "the deleted quoted photo is never requested"
    assert base.take_revived() == [] and (og_tmp / "x" / "NASA" / base.DELETED_FILE).read_bytes() == ledger
    assert not (og_tmp / "x" / "NASA" / f"{DAY}_{QID}.txt").exists()
    assert [e["msg"] for e in evs if e.get("t") == "log"].count(base.SECONDARY_DELETED_NOTE) == 1


def test_carried_is_only_the_quoted_post():
    assert XE.is_quoted_post({"quote_id": int(TID)}) and XE.is_quoted_post({"quote_id": TID})
    assert not any(XE.is_quoted_post(k) for k in ({"quote_id": 0}, {}, {"quote_id": None}, {"quote_id": "x"}))


# ====================================================================== Threads
def th_quote(own: bool = False, quoted: str = "ok", repost: bool = False, field: str = "quoted_post",
             video: bool = False) -> tuple[dict, dict]:
    """(the quote post by @nasa, the quoted post by @artist) from the recorded profile page (threads_quote.py).
    ``field``: where share_info carries the quoted post; ``video``: the quoted post is a video (one mp4, no DASH)."""
    posts = th_posts(load("threads", "profile_page"))
    media_post = next(p for p in posts if th_api.media_of(p))
    text_post = next(p for p in posts if not th_api.media_of(p))
    qp = copy.deepcopy(media_post)
    qp.update(code=media_post["code"][:-3] + "Q9z", pk=str(int(media_post["pk"]) + 7),
              user=dict(qp["user"], username="artist", pk="999"))
    if video:
        qp.update(media_type=2, video_versions=[{"type": 101, "width": 720, "height": 1280,
                                                 "url": f"https://scontent.cdninstagram.com/v/{qp['code']}.mp4"}])
    post = copy.deepcopy(media_post if own else text_post)
    si = post.setdefault("text_post_app_info", {}).setdefault("share_info", {})
    if repost:
        si["reposted_post"] = qp
    elif quoted == "ok":
        si[field] = qp
    elif quoted == "gone":
        si.update(quoted_post=None, quoted_attachment_post_unavailable=True)
    return post, qp


def th_expected(post: dict, suffix: str = "") -> list[str]:
    day, code = base_day(post), post["code"]
    return [f"{day}_{code}_{n}{suffix}" + (".mp4" if m["kind"] == "video" else base.ext_from_url(m["url"], ".jpg"))
            for n, m in enumerate(th_api.media_of(post), 1)]


def base_day(post: dict) -> str:
    return day_str(post["taken_at"] or 0)


def run_th(monkeypatch, out: Path, post: dict, dl=FakeDownloader, **opts) -> FakeEm:
    sess = FakeSession()
    sess.route(th_api.BASE, lambda m, u, k: FakeResponse(200, th_post_html(post), u))
    monkeypatch.setattr(THE, "make_session", lambda spec, headers=None: sess)
    monkeypatch.setattr(THE, "MediaDownloader", dl)
    em = FakeEm()
    THE.ThreadsEngine().run(spec_for("threads", f"https://www.threads.com/@nasa/post/{post['code']}", out,
                                     kind="single", **opts), em)
    return em


@pytest.mark.parametrize("field", ["quoted_post", "quoted_attachment_post"])
def test_threads_quote_downloads_the_quoted_post_like_its_authors_profile(monkeypatch, og_tmp, field):
    post, qp = th_quote(field=field)
    em = run_th(monkeypatch, og_tmp, post)
    assert added(og_tmp) == sorted(f"threads/artist/{n}" for n in th_expected(qp))
    txt = (og_tmp / "threads" / "artist" / f"{base_day(qp)}_{qp['code']}.txt").read_text("utf-8")
    assert "作者: @artist" in txt and f"/@artist/post/{qp['code']}" in txt and "转发" not in txt
    n = len(th_expected(qp))
    assert f"引用的帖子：@artist · {qp['code']}: {n} 个媒体文件（存到 @artist 的文件夹）" in em.text()
    assert "没有可下载" not in em.text() and not list((og_tmp / "threads").glob("nasa/*.jpg"))


def test_threads_quote_with_own_media_downloads_both(monkeypatch, og_tmp):
    post, qp = th_quote(own=True)
    run_th(monkeypatch, og_tmp, post)
    assert added(og_tmp) == sorted([f"threads/artist/{n}" for n in th_expected(qp)]
                                   + [f"threads/nasa/{n}" for n in th_expected(post)])


@pytest.mark.parametrize("video", [False, True], ids=["photo", "video"])
def test_threads_quoted_post_deleted_from_the_library_stays_away(monkeypatch, og_tmp, video):
    post, qp = th_quote(video=video)
    folder = og_tmp / "threads" / "artist"
    folder.mkdir(parents=True)
    names = th_expected(qp)
    assert names and all(n.endswith(".mp4") == video for n in names)
    trash.record_deleted([str(folder / n) for n in names])
    ledger = (folder / base.DELETED_FILE).read_bytes()
    base.set_ignore_deleted(True)
    em = run_th(monkeypatch, og_tmp, post)
    assert added(og_tmp) == [] and base.take_revived() == []
    assert (folder / base.DELETED_FILE).read_bytes() == ledger
    assert not (folder / f"{base_day(qp)}_{qp['code']}.txt").exists()
    # the log says why, once; no 「没有可下载」 warning (the quote has media - deleted by the user), as for X
    assert em.text().count(base.SECONDARY_DELETED_NOTE) == 1 and "没有可下载" not in em.text()


def test_threads_a_quoted_object_that_is_no_full_post_is_left_alone(monkeypatch, og_tmp):
    """A quoted object without ``taken_at`` (no full post): nothing of it is queued - it could not be named like a
    download of its author's profile - and the quote's own warning stays."""
    post, qp = th_quote()
    del qp["taken_at"]
    em = run_th(monkeypatch, og_tmp, post)
    assert added(og_tmp) == [] and "引用的帖子" not in em.text()
    assert "该帖子没有可下载的图片/视频（纯文字帖或已被过滤）" in em.text("warn")


def test_threads_quoted_post_that_is_gone(monkeypatch, og_tmp):
    post, _ = th_quote(quoted="gone")
    em = run_th(monkeypatch, og_tmp, post)
    assert added(og_tmp) == [] and THE.QUOTE_GONE_NOTE in em.text()
    assert "该帖子没有可下载的图片/视频（纯文字帖或已被过滤）" in em.text("warn")


def test_threads_reposts_are_unchanged(monkeypatch, og_tmp):
    """A repost link still downloads the original as ``…_repost`` into the reposter's folder, never as a quote - also
    when the original is a quote post itself (what it quotes is not expanded)."""
    post, qp = th_quote(repost=True)
    third = copy.deepcopy(qp)
    third.update(code=qp["code"][:-3] + "T3d", user=dict(qp["user"], username="third", pk="333"))
    qp.setdefault("text_post_app_info", {}).setdefault("share_info", {})["quoted_post"] = third
    em = run_th(monkeypatch, og_tmp, post)
    assert added(og_tmp) == sorted(f"threads/nasa/{n}" for n in th_expected(qp, "_repost"))
    assert "引用的帖子" not in em.text() and not (og_tmp / "threads" / "third").exists()


def test_threads_profile_listing_saves_only_a_quote_posts_own_media(monkeypatch, og_tmp):
    """Profiles do not expand quotes (like reposts): the quoted post's media are not downloaded there."""
    fx = load("threads", "profile_page")
    fx2 = copy.deepcopy(fx)
    posts = th_posts(fx2)
    _, qp = th_quote()
    text_post = next(p for p in posts if not th_api.media_of(p))
    text_post.setdefault("text_post_app_info", {}).setdefault("share_info", {})["quoted_post"] = qp
    page = dict(fx2["mediaData"], page_info={"has_next_page": False, "end_cursor": None})
    sess = FakeSession()
    sess.route(th_api.BASE + "/api/graphql", lambda m, u, k: FakeResponse(200, body={"data": {"mediaData": page}}))
    sess.route(th_api.BASE, lambda m, u, k: FakeResponse(200, th_profile_html(fx2), u))
    monkeypatch.setattr(THE, "make_session", lambda spec, headers=None: sess)
    monkeypatch.setattr(THE, "MediaDownloader", FakeDownloader)
    monkeypatch.setattr(th_api.Client, "cached_doc", staticmethod(lambda name: "doc-" + name))
    monkeypatch.setattr(THE.time, "sleep", lambda s: None)
    em = FakeEm()
    THE.ThreadsEngine().run(spec_for("threads", "https://www.threads.com/@nasa", og_tmp, kind="profile"), em)
    names = added(og_tmp)
    assert names and all(n.startswith("threads/nasa/") for n in names) and "引用的帖子" not in em.text()
