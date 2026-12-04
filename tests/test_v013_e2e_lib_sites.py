"""v0.13 end to end (library side), part 0: what the worker children serve on top of tests/test_v012_e2e_sites.py.

The e2e tests of tests/test_v013_e2e_library.py run the app's own chain (an offscreen MainWindow -> the real Scheduler
-> the ``--worker`` subprocess -> the engines -> the library) on the fake sites of test_v012_e2e_sites.  Their worker
children (:func:`worker_command`) add, from the same site file (``$OG_E2E_SITE``):

* ``site["media"]``: {URL path: a local file} - real bytes for chosen media URLs (a big JPEG with an EXIF orientation,
  a real tiny MP4 as a live photo's motion part ...); every other media URL keeps the fake image bytes
* X single tweets: ``cdn.syndication.twimg.com/tweet-result`` answers ``site["x"]["results"][<tweet id>]`` (a quote
  tweet built by :func:`x_quote_answer` from the recorded fixture); fxtwitter / vxtwitter stay down
* Threads: ``site["threads"]["pages"][<path>]`` (a profile page / a post page built with test_engine_parsers'
  th_profile_html / th_post_html from the recorded fixture, :class:`ThreadsWorld`), ``/api/graphql`` ->
  ``site["threads"]["graphql"][<userID>]`` (the profile's posts, one page) and the CDN

then run test_v012_e2e_sites.child_main (its network guard, the B站 / 微博 / X fakes, ``omnigrab --worker``).  The
builders below run in the test process only (the child imports nothing of the tests but test_v012_e2e_sites).
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

import test_v012_e2e_sites as SITES

ROOT, TESTS = SITES.ROOT, SITES.TESTS


def worker_command() -> list[str]:
    """The worker the scheduler starts (``scheduler.worker_command`` returns ``(this, None)``)."""
    code = ("import sys; sys.path[:0] = [{root!r}, {tests!r}]; import test_v013_e2e_lib_sites as L; "
            "raise SystemExit(L.child_main())").format(root=str(ROOT), tests=str(TESTS))
    return [sys.executable, "-X", "utf8", "-c", code]


# ====================================================================== the child (worker subprocess) side
def child_main() -> int:
    T = SITES
    try:
        site = json.loads(Path(os.environ[T.SITE_ENV]).read_text("utf-8"))
    except (KeyError, OSError, ValueError):
        site = {}
    media = {str(k): str(v) for k, v in (site.get("media") or {}).items()}
    real_media, real_x = T._media, T._x

    def served(url: str):
        src = media.get(urlparse(url).path)
        if src:
            return T._Resp(200, content=Path(src).read_bytes(), url=url)
        return real_media(url)

    def x_and_more(site_, XE, url):
        real_x(site_, XE, url)
        sess = XE.make_session(None)                    # (the fake site's one X session)
        inner, extra = sess.respond, _x_results(site_)
        sess.respond = lambda m, u, kw: extra(m, u, kw) or inner(m, u, kw)
        _threads(site_)

    T._media = served                                   # (looked up when a fake site answers a media URL)
    T._x = x_and_more                                   # (child_main calls it after the B站 / 微博 fakes)
    return T.child_main()


def _x_results(site: dict):
    results = (site.get("x") or {}).get("results") or {}

    def respond(method, url, kw):
        u = urlparse(url)
        if (u.hostname or "").lower() == "cdn.syndication.twimg.com" and u.path == "/tweet-result":
            body = results.get(str((kw.get("params") or {}).get("id") or ""))
            return SITES._Resp(200, body=body) if body else SITES._Resp(404, text="")
        return None
    return respond


def _threads(site: dict) -> None:
    from cozone.engines import threads_engine as THE

    th = site.get("threads") or {}
    pages = {str(k).lower(): v for k, v in (th.get("pages") or {}).items()}      # (@names: any case, as on Threads)
    gql = th.get("graphql") or {}

    def respond(method, url, kw):
        u = urlparse(url)
        host, path = (u.hostname or "").lower(), u.path.rstrip("/")
        if host.endswith("cdninstagram.com") or host.endswith("fbcdn.net"):
            return SITES._media(url)
        if host not in ("www.threads.com", "threads.com"):
            return SITES._Resp(404, text="")
        if path == "/api/graphql":
            try:
                user = str(json.loads((kw.get("data") or {}).get("variables") or "{}").get("userID") or "")
            except ValueError:
                user = ""
            md = gql.get(user)
            if md is None:
                return SITES._Resp(200, body={"errors": [{"message": "e2e: no such user"}]})
            return SITES._Resp(200, body={"data": {"mediaData": md}})
        html = pages.get(path.lower())
        return SITES._Resp(200, text=html) if html is not None else SITES._Resp(404, text="")

    sess = SITES._Session(respond)
    THE.make_session = lambda spec, headers=None: sess
    THE.time = SITES._FastTime()


# ====================================================================== the site description (test side)
def iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def x_media_url(tid: str) -> str:
    """The photo the fake X timeline gives tweet ``tid`` (test_v012_e2e_sites._x)."""
    return f"https://pbs.twimg.com/media/E2E{tid[-6:]}.jpg"


def x_quote_answer(tid: str, ts: int, user: str, nick: str, text: str, quoted: dict, quoted_user: str,
                   quoted_nick: str, own_media: str = "") -> dict:
    """syndication tweet-result of @``user``'s tweet ``tid`` quoting ``quoted`` (a tweet of
    test_v012_e2e_sites.tweets) by @``quoted_user`` - the recorded answer's shape with these ids, dates, users and
    photos: the quoted one is the very photo the fake timeline of @``quoted_user`` has.  ``own_media``: the quote's
    own photo ('' = none)."""
    from test_engine_parsers import load

    syn = load("x", "syndication_tweet")

    def tweet(i: str, t: int, u: str, n: str, words: str, photo: str) -> dict:
        d = copy.deepcopy(syn)
        d.update(id_str=i, created_at=iso(t), text=words, entities={"urls": []},
                 user={"id_str": str(sum(map(ord, u)) * 7919), "name": n, "screen_name": u})
        d.pop("photos", None)
        if photo:
            d["mediaDetails"] = [dict(syn["mediaDetails"][0], media_url_https=photo,
                                      expanded_url=f"https://x.com/{u}/status/{i}/photo/1")]
        else:
            d.pop("mediaDetails", None)
        return d

    q = tweet(tid, ts, user, nick, text, own_media)
    q["quoted_tweet"] = tweet(quoted["id"], quoted["ts"], quoted_user, quoted_nick, f"推文 {quoted['id']}",
                              x_media_url(quoted["id"]))
    return q


class ThreadsWorld:
    """Threads posts made from the recorded profile (tests/fixtures/threads/profile_page.json): ``post`` builds one
    (a photo or a one-file video, its own code / pk / day / author), ``profile`` / ``quote`` put a profile page (and
    its GraphQL page) or a quote post's page into the site description."""

    def __init__(self):
        from test_engine_parsers import load, th_posts
        from cozone.engines import th_api

        self.fx = load("threads", "profile_page")
        self.user_id = str(self.fx["preloader"]["variables"]["userID"])
        self.photo = next(p for p in th_posts(self.fx) if th_api.media_of(p))
        self.pages: dict[str, str] = {}
        self.graphql: dict[str, dict] = {}

    def post(self, code: str, user: str, taken_at: int, text: str, video: bool = False) -> dict:
        p = copy.deepcopy(self.photo)
        p.update(code=code, pk=str(4_100_000_000_000_000_000 + sum(map(ord, code)) * 7919 + len(code)),
                 taken_at=int(taken_at), user=dict(p["user"], username=user, pk=self.user_id),
                 caption=dict(p.get("caption") or {}, text=text))
        for c in (p.get("image_versions2") or {}).get("candidates") or []:
            c["url"] = c["url"].replace("/v/", f"/v/{code}/", 1)       # (a picture of its own)
        if video:
            p.update(media_type=2, video_versions=[{"type": 101, "width": 720, "height": 1280,
                                                    "url": f"https://scontent.cdninstagram.com/v/{code}.mp4"}])
        info = dict(p.get("text_post_app_info") or {})
        info["share_info"] = {}
        p["text_post_app_info"] = info
        return p

    def profile(self, user: str, posts: list[dict]) -> None:
        from test_engine_parsers import th_profile_html

        md = {"edges": [{"node": {"thread_items": [{"post": p}]}} for p in posts],
              "page_info": {"has_next_page": False, "has_previous_page": False, "start_cursor": None,
                            "end_cursor": None}}
        fx = dict(copy.deepcopy(self.fx), mediaData=md)
        self.pages[f"/@{user}"] = th_profile_html(fx)
        self.graphql[self.user_id] = md

    def quote(self, post: dict, quoted: dict) -> str:
        """The page of quote post ``post`` (its share_info quotes ``quoted``) -> the link to paste."""
        from test_engine_parsers import th_post_html

        p = copy.deepcopy(post)
        p["text_post_app_info"]["share_info"] = {"quoted_post": copy.deepcopy(quoted)}
        user = p["user"]["username"]
        self.pages[f"/@{user}/post/{p['code']}"] = th_post_html(p)
        return f"https://www.threads.com/@{user}/post/{p['code']}"

    def install(self, site: SITES.Site) -> None:
        site.data["threads"] = {"pages": dict(self.pages), "graphql": dict(self.graphql)}
        site.save()


# ====================================================================== self-tests of the fakes
def test_the_extra_routes_answer_from_the_site_file_and_the_child_stays_offline(og_tmp, child_env):
    """A worker child of :func:`worker_command` (no task: it is stopped before ``omnigrab --worker``) answers the
    quote tweet, the Threads pages / GraphQL and the media files of the site file, and still refuses the network."""
    pic = og_tmp / "pic.jpg"
    pic.write_bytes(b"\xff\xd8 real bytes \xff\xd9")
    site = SITES.Site(og_tmp / "site.json")
    tws = SITES.tweets(2)
    site.data["media"] = {"/media/E2E" + tws[0]["id"][-6:]: str(pic)}
    site.data["x"]["results"] = {"77": x_quote_answer("77", tws[0]["ts"] + 86400, "QuoterA", "引用者", "看这张",
                                                      tws[0], "PhotoB", "摄影师")}
    th = ThreadsWorld()
    b = th.post("DfE2eArt1", "artist", 1793000000, "原作")
    th.profile("artist", [b])
    link = th.quote(th.post("DfE2eQte1", "nasa", 1793100000, "引用"), b)
    th.install(site)
    probe = og_tmp / "probe.py"
    probe.write_text(
        "import json, sys\n"
        f"sys.path[:0] = [{str(ROOT)!r}, {str(TESTS)!r}]\n"
        "import test_v012_e2e_sites as T, test_v013_e2e_lib_sites as L\n"
        "T.child_main = lambda: 0\n"
        "L.child_main()\n"
        "T._guard_sockets(__import__('os').environ.get(T.NETLOG_ENV, ''))\n"
        "from cozone.engines import threads_engine as THE, x_engine as XE\n"
        "T._x(json.loads(open(__import__('os').environ[T.SITE_ENV], encoding='utf-8').read()), XE, '')\n"
        "xs, ts = XE.make_session(None), THE.make_session(None)\n"
        "r = xs.get('https://cdn.syndication.twimg.com/tweet-result', params={'id': '77'})\n"
        "out = {'quote': r.json()['quoted_tweet']['id_str'],\n"
        "       'none': xs.get('https://cdn.syndication.twimg.com/tweet-result', params={'id': '78'}).status_code,\n"
        f"       'pic': xs.get({x_media_url(tws[0]['id']).replace('.jpg', '?format=jpg&name=orig')!r}).content.hex(),\n"
        f"       'page': 'DfE2eArt1' in ts.get({link!r}).text,\n"
        "       'gql': len(ts.post('https://www.threads.com/api/graphql',\n"
        f"           data={{'variables': json.dumps({{'userID': {th.user_id!r}}})}})\n"
        "           .json()['data']['mediaData']['edges'])}\n"
        "try:\n    __import__('socket').getaddrinfo('www.threads.com', 443)\n    out['net'] = 'reached'\n"
        "except OSError:\n    out['net'] = 'refused'\n"
        "print(json.dumps(out))\n", "utf-8")
    log = og_tmp / "net.txt"
    p = subprocess.run([sys.executable, "-X", "utf8", str(probe)], capture_output=True, timeout=120,
                       env=child_env(None, **{SITES.SITE_ENV: str(site.path), SITES.NETLOG_ENV: str(log)}))
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")
    out = json.loads(p.stdout.decode("utf-8").strip().splitlines()[-1])
    assert out == {"quote": tws[0]["id"], "none": 404, "pic": pic.read_bytes().hex(), "page": True, "gql": 1,
                   "net": "refused"}, out
    assert len(SITES.refused(log)) == 1 and "www.threads.com" in SITES.refused(log)[0]
