"""v0.12 end-to-end tests, part 0: fake sites for the REAL worker subprocess (shared by tests/test_v012_e2e_*.py).

The end-to-end tests run the app's own chain - MainWindow (offscreen) -> Scheduler -> the ``--worker`` subprocess the
scheduler starts -> ``run_worker`` -> the platform engine -> ``engines.accounts`` / markers -> the library - and replace
only the platforms.  The scheduler starts every worker through ``scheduler.worker_command``; the tests point it at
:func:`worker_command`, a child Python that

* refuses every DNS lookup / connection that is not this machine and appends what it refused to ``$OG_E2E_NETLOG``
  (the conftest network guard lives in the pytest process only: a child is guarded here);
* reads the fake sites from the JSON file ``$OG_E2E_SITE`` when the task starts, so a test renames an author or a
  合集 between two runs by rewriting that file (:class:`Site`);
  - B站: the anonymous API (card, arc/search, 合集 / 列表 / 收藏夹) and yt-dlp replaced by a writer of
    ``<date>_<bvid>_<title>.mp4`` (``crash``: yt-dlp fails at that video, after the earlier ones were saved);
    v0.13 the 图文 tab (``opus``: per UP主 a list of :func:`opus_posts`, 20 a page by cursor), the 图文 detail, the
    opus page and the image host; ``reqlog``: a file every 图文 request of every worker is appended to;
    ``opus_refuse_after``: the 图文 details after that many (all workers together) are refused with 412,
    ``opus_refuse_at``: the details with these numbers (1 = the first of all workers) are;
  - 微博: profile/info, the video waterfall, the image wall and the image bytes (saved by the real MediaDownloader);
  - X: gallery-dl's guest timeline is refused (as for an anonymous user), the syndication timeline and the image
    bytes are served (real MediaDownloader);
  - ``hold``: a task whose link contains the key waits (inside the engine) until the named file exists;
* then runs ``cozone.__main__.main()`` with ``--worker`` - what ``OmniGrab.exe --worker`` runs.

``code_root`` picks the package the child imports: the working tree, or v0.11.0 taken from git
(:func:`v011_source`, for the upgrade / rollback tests).
"""
from __future__ import annotations

import builtins
import hashlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from tools.archive_package import ARCHIVE_PACKAGE, scoped_import_for

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
SITE_ENV = "OG_E2E_SITE"
NETLOG_ENV = "OG_E2E_NETLOG"
V011_COMMIT = "c857b0b8a736bc86f259ec9ffc2d911ae122b9e3"      # v0.11.0
IMG = b"\xff\xd8\xff\xe0" + b"OmniGrab e2e fake image" * 8 + b"\xff\xd9"
_WBI = ("https://i0.hdslb.com/bfs/wbi/" + "a" * 32 + ".png", "https://i0.hdslb.com/bfs/wbi/" + "b" * 32 + ".png")
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def driver_builtins():
    """Keep shared driver imports bound to the archive explicitly selected by a child launcher."""
    first = Path(sys.path[0])
    if (first / ARCHIVE_PACKAGE / "__init__.py").is_file():
        return {**vars(builtins), "__import__": scoped_import_for(first)}
    return vars(builtins)


__builtins__ = driver_builtins()


# ====================================================================== the site description (test side)
def bvid(tag: str, i: int) -> str:
    """A B站 video id of the usual shape (BV + 10 characters), one per (tag, i)."""
    return "BV1" + hashlib.md5(tag.encode("utf-8")).hexdigest()[:6] + f"{i:03d}"


def videos(tag: str, n: int, start: int = 0, day0: int = 1735700000) -> list[dict]:
    """``n`` B站 videos, newest first (what the listings answer)."""
    out = [{"bvid": bvid(tag, i), "title": f"{tag}视频{i}", "pubdate": day0 + i * 86400}
           for i in range(start, start + n)]
    return list(reversed(out))


def opus_posts(tag: str, n: int, start: int = 0, day0: int = 1767000000, pics: int = 2, live: int = 0) -> list[dict]:
    """``n`` B站 图文, newest first (what the 图文 tab answers): ids grow with time; ``pics`` images each, the last
    ``live`` of them live photos."""
    base = 1_100_000_000_000_000_000 + int(hashlib.md5(tag.encode("utf-8")).hexdigest()[:6], 16) * 1_000_000
    out = []
    for i in range(start, start + n):
        oid = str(base + i * 1000)
        out.append({"id": oid, "pubdate": day0 + i * 86400, "text": f"{tag}图文{i}",
                    "pics": [{"url": f"https://i0.hdslb.com/bfs/new_dyn/{oid}_{k}.jpg",
                              "live": (f"https://upos-sz-mirrorcos.bilivideo.com/live/{oid}_{k}.mp4"
                                       if k >= pics - live else "")} for k in range(pics)]})
    return list(reversed(out))


def opus_index(opus: dict) -> dict:
    """{图文 id: (mid, post)} of ``{mid: posts}``."""
    return {str(p["id"]): (str(mid), p) for mid, posts in (opus or {}).items() for p in posts or []}


def opus_feed_page(posts: list[dict], offset: str = "", size: int = 20) -> dict:
    """The data of one page of an UP主's 图文 tab: the posts older than ``offset`` (the last id of the page before)."""
    start = next((i for i, p in enumerate(posts) if int(p["id"]) < int(offset)), len(posts)) if offset else 0
    page = posts[start:start + size]
    return {"items": [{"opus_id": p["id"], "content": p.get("text", ""), "badge": None, "pub_time": "", "author": None,
                       "cover": {"url": ((p.get("pics") or [{}])[0]).get("url", "")}} for p in page],
            "has_more": start + size < len(posts), "offset": page[-1]["id"] if page else ""}


def opus_detail_item(oid: str, by_id: dict, names: dict) -> dict:
    """``web-dynamic/v1/detail`` ``item`` of a post (opus style, as recorded in
    tests/fixtures/bilibili/opus_detail.json).
    A post's ``kind``: draw (default; no pics = text only) / video (``bvid``) / blocked / forward (``orig`` = an id)."""
    mid, p = by_id[oid]
    author = {"mid": int(mid), "name": names.get(mid) or p.get("author") or mid, "pub_ts": p["pubdate"]}
    kind = p.get("kind", "draw")
    dyn: dict = {"desc": None, "major": None, "additional": None}
    dtype = "DYNAMIC_TYPE_DRAW"
    if kind == "video":
        dtype = "DYNAMIC_TYPE_AV"
        dyn["major"] = {"type": "MAJOR_TYPE_ARCHIVE", "archive": {
            "bvid": p["bvid"], "title": p.get("text", ""), "jump_url": f"//www.bilibili.com/video/{p['bvid']}/"}}
    elif kind == "blocked":
        dyn["major"] = {"type": "MAJOR_TYPE_BLOCKED", "blocked": {"hint_message": "upower专属动态"}}
    elif kind == "forward":
        o = str(p.get("orig") or "")
        orig = opus_detail_item(o, by_id, names) if o in by_id else {
            "id_str": o, "type": "DYNAMIC_TYPE_NONE",
            "modules": {"module_dynamic": {"major": {"type": "MAJOR_TYPE_NONE",
                                                     "none": {"tips": "源动态已被作者删除"}}}}}
        return {"id_str": oid, "type": "DYNAMIC_TYPE_FORWARD", "orig": orig,
                "modules": {"module_author": author, "module_dynamic": {"desc": {"text": p.get("text", "")},
                                                                        "major": None}}}
    else:
        pics = list(p.get("pics") or [])
        if not pics:
            dtype = "DYNAMIC_TYPE_WORD"
        if kind == "article":               # (a 专栏-style 图文: the detail shows the first picture only)
            dtype, pics = "DYNAMIC_TYPE_ARTICLE", pics[:1]
        dyn["major"] = {"type": "MAJOR_TYPE_OPUS", "opus": {
            "pics": [{"url": x["url"].replace("https:", "http:"), "width": 1080, "height": 1440, "size": 1.0,
                      "live_url": x.get("live") or None} for x in pics],
            "summary": {"text": p.get("text", "")}, "title": None}}
    return {"id_str": oid, "type": dtype, "modules": {"module_author": author, "module_dynamic": dyn}}


def opus_page_html(oid: str, by_id: dict, names: dict) -> str:
    """The page www.bilibili.com/opus/<id> (``window.__INITIAL_STATE__.detail`` as recorded in opus_page_state.json)."""
    mid, p = by_id[oid]
    author = opus_detail_item(oid, by_id, names)["modules"]["module_author"]
    mods = [{"module_type": "MODULE_TYPE_AUTHOR", "module_author": dict(author, pub_ts=str(author["pub_ts"]))},
            {"module_type": "MODULE_TYPE_CONTENT", "module_content": {"paragraphs": [
                {"para_type": 1, "text": {"nodes": [{"word": {"words": p.get("text", "")}}]}},
                {"para_type": 2, "pic": {"pics": [{"url": x["url"], "live_url": x.get("live") or ""}
                                                  for x in p.get("pics") or []]}}]}}]
    state = {"detail": {"id_str": oid, "type": 0, "modules": mods}}
    return ("<html><script>window.__INITIAL_STATE__=" + json.dumps(state, ensure_ascii=False)
            + ";(function(){})();</script></html>")


def weibo_posts(n: int, start: int = 0) -> list[str]:
    """``n`` 微博 mids one day apart, newest first (the mid encodes the post time)."""
    base = 5_000_000_000_000_000
    return [str(base + i * 86400 * (1 << 22)) for i in reversed(range(start, start + n))]


def tweets(n: int, start: int = 0, day0: int = 1767600000) -> list[dict]:
    return list(reversed([{"id": str(1_900_000_000_000_000_000 + i), "ts": day0 + i * 86400}
                          for i in range(start, start + n)]))


class Site:
    """The JSON file the worker children read (``$OG_E2E_SITE``): ``data`` is edited, :meth:`save` writes it."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.data: dict = {"bilibili": {"ups": {}, "seasons": {}, "series": {}, "favs": {}, "crash": {}},
                           "weibo": {"users": {}}, "x": {"users": {}}, "hold": {}}
        self.save()

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, self.path)

    # ---- convenience
    def bili_up(self, mid: str, name: str, vids: list[dict]) -> dict:
        self.data["bilibili"]["ups"][str(mid)] = {"name": name, "videos": vids}
        self.save()
        return self.data["bilibili"]["ups"][str(mid)]

    def bili_opus(self, mid: str, posts: list[dict]) -> list[dict]:
        """v0.13: the 图文 of an UP主 (:func:`opus_posts`, newest first)."""
        self.data["bilibili"].setdefault("opus", {})[str(mid)] = posts
        self.save()
        return self.data["bilibili"]["opus"][str(mid)]

    def bili_list(self, kind: str, list_id: str, mid: str, title: str, vids: list[dict]) -> dict:
        """kind: seasons / series / favs."""
        self.data["bilibili"][kind][str(list_id)] = {"mid": str(mid), "title": title, "videos": vids}
        self.save()
        return self.data["bilibili"][kind][str(list_id)]

    def weibo_user(self, uid: str, name: str, mids: list[str]) -> dict:
        self.data["weibo"]["users"][str(uid)] = {"name": name, "posts": mids}
        self.save()
        return self.data["weibo"]["users"][str(uid)]

    def x_user(self, handle: str, nick: str, tws: list[dict]) -> dict:
        self.data["x"]["users"][handle.lower()] = {"handle": handle, "nick": nick, "tweets": tws}
        self.save()
        return self.data["x"]["users"][handle.lower()]


def worker_command(code_root: Path | str = ROOT) -> list[str]:
    """The worker the scheduler starts (``scheduler.worker_command`` returns ``(this, None)``)."""
    code = ("import sys; sys.path[:0] = [{root!r}, {tests!r}]; import test_v012_e2e_sites as T; "
            "raise SystemExit(T.child_main())").format(root=str(code_root), tests=str(TESTS))
    return [sys.executable, "-X", "utf8", "-c", code]


def refused(netlog: Path) -> list[str]:
    """What the worker children tried to reach off this machine (should stay empty)."""
    try:
        return [ln for ln in Path(netlog).read_text("utf-8").splitlines() if ln.strip()]
    except OSError:
        return []


# ====================================================================== v0.11.0 from git (upgrade / rollback)
def v011_source(dest: Path) -> Path | None:
    """The archived package in ``dest`` is the v0.11.0 package (``git archive`` of the release commit, read-only use of git);
    None when git or the commit is not available here."""
    dest = Path(dest)
    if (dest / ARCHIVE_PACKAGE / "__init__.py").is_file():
        return dest
    try:
        p = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", V011_COMMIT, ARCHIVE_PACKAGE],
                           capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0 or not p.stdout:
        return None
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(p.stdout)) as tar:
        tar.extractall(dest, filter="data")
    init = (dest / ARCHIVE_PACKAGE / "__init__.py").read_text("utf-8")
    return dest if '"0.11.0"' in init else None


# ====================================================================== the child (worker subprocess) side
def _guard_sockets(netlog: str) -> None:
    """Refuse lookups / connections off this machine in this process (the test fails on any entry in ``netlog``)."""
    import ipaddress

    def local(host) -> bool:
        if host is None:
            return True
        if isinstance(host, (bytes, bytearray)):
            host = bytes(host).decode("ascii", "replace")
        h = str(host).strip().strip("[]").lower().rstrip(".")
        if h in ("", "localhost") or h.endswith(".localhost"):
            return True
        try:
            ip = ipaddress.ip_address(h.split("%", 1)[0])
        except ValueError:
            return False
        return ip.is_loopback or ip.is_unspecified

    def note(what: str) -> None:
        if netlog:
            try:
                with open(netlog, "a", encoding="utf-8") as f:
                    f.write(f"{os.getpid()} {what}\n")
            except OSError:
                pass

    real_gai, real_connect, real_connect_ex = socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex
    real_ghbn, real_ghbn_ex = socket.gethostbyname, socket.gethostbyname_ex

    def getaddrinfo(host, *a, **k):
        if not local(host):
            note(f"DNS {host!r}")
            raise socket.gaierror(socket.EAI_NONAME, f"e2e worker: no network ({host!r})")
        return real_gai(host, *a, **k)

    def gethostbyname(host):
        if not local(host):
            note(f"DNS {host!r}")
            raise socket.gaierror(socket.EAI_NONAME, f"e2e worker: no network ({host!r})")
        return real_ghbn(host)

    def gethostbyname_ex(host):
        if not local(host):
            note(f"DNS {host!r}")
            raise socket.gaierror(socket.EAI_NONAME, f"e2e worker: no network ({host!r})")
        return real_ghbn_ex(host)

    def connect(self, address):
        if isinstance(address, tuple) and address and not local(address[0]):
            note(f"connect {address!r}")
            raise ConnectionRefusedError(10061, f"e2e worker: no network ({address!r})")
        return real_connect(self, address)

    def connect_ex(self, address):
        if isinstance(address, tuple) and address and not local(address[0]):
            note(f"connect {address!r}")
            return 10061
        return real_connect_ex(self, address)

    socket.getaddrinfo, socket.gethostbyname, socket.gethostbyname_ex = getaddrinfo, gethostbyname, gethostbyname_ex
    socket.socket.connect, socket.socket.connect_ex = connect, connect_ex


class _Resp:
    """The part of ``requests.Response`` the engines and MediaDownloader use."""

    def __init__(self, status: int = 200, body=None, text: str = "", content: bytes | None = None, url: str = ""):
        self.status_code = status
        self.ok = 200 <= status < 300
        self.text = json.dumps(body, ensure_ascii=False) if body is not None else text
        self.content = content if content is not None else self.text.encode("utf-8")
        self.url = url
        self.headers = {"Content-Length": str(len(self.content))} if content is not None else {}

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"{self.status_code} Client Error for url: {self.url}", response=self)

    def iter_content(self, chunk_size: int = 1, decode_unicode: bool = False):
        for i in range(0, len(self.content), max(1, int(chunk_size or 1))):
            yield self.content[i:i + max(1, int(chunk_size or 1))]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Session:
    """``requests.Session`` double: every request goes to ``respond(method, url, kwargs)``."""

    def __init__(self, respond):
        import requests

        self.headers: dict = {}
        self.cookies = requests.cookies.RequestsCookieJar()
        self.proxies: dict = {}
        self.respond = respond
        self.lock = threading.Lock()

    def request(self, method, url, **kw):
        r = self.respond(method.upper(), url, kw)
        if not isinstance(r, _Resp):
            r = _Resp(200, body=r)
        r.url = r.url or url
        return r

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)

    def head(self, url, **kw):
        return self.request("HEAD", url, **kw)

    def mount(self, *a, **k):
        pass

    def close(self):
        pass


def _hold(site: dict, url: str) -> None:
    """``site["hold"]``: {part of a link: file}: wait (at most 60 s) until the file exists."""
    for part, path in (site.get("hold") or {}).items():
        if part and part.lower() in (url or "").lower():
            Path(str(path) + ".waiting").write_text(str(os.getpid()), "utf-8")
            end = time.monotonic() + 60
            while not os.path.exists(path) and time.monotonic() < end:
                time.sleep(0.05)


class _FastTime:
    """The ``time`` module of an engine without its pauses between requests."""

    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(_s):
        time.sleep(0)


def _media(url: str) -> _Resp:
    return _Resp(200, content=IMG + url.encode("utf-8", "replace"), url=url)


def _bili(site: dict, BLE) -> None:
    b = site.get("bilibili") or {}
    ups = {str(k): v for k, v in (b.get("ups") or {}).items()}
    lists = {kind: {str(k): v for k, v in (b.get(kind) or {}).items()} for kind in ("seasons", "series", "favs")}
    known: dict[str, dict] = {}
    for u in ups.values():
        known.update({v["bvid"]: v for v in u.get("videos") or []})
    for group in lists.values():
        for lst in group.values():
            known.update({v["bvid"]: v for v in lst.get("videos") or []})

    def ok(data) -> _Resp:
        return _Resp(200, body={"code": 0, "message": "0", "data": data})

    # v0.13 图文: per UP主 newest first; every request is appended to ``reqlog`` (all workers of a test)
    opus = {str(k): list(v or []) for k, v in (b.get("opus") or {}).items()}
    by_id = opus_index(opus)
    names = {mid: str(u.get("name") or mid) for mid, u in ups.items()}
    reqlog = str(b.get("reqlog") or "")

    def note(what: str) -> int:
        """Log one 图文 request; -> how many detail requests all workers sent so far (this one included).  (Workers
        append at the same time: under a lock, appends to one file are not atomic between processes on Windows.)"""
        if not reqlog:
            return 0
        from cozone.engines.bili_opus import _Lock

        with _Lock(Path(reqlog + ".lock"), timeout=30):
            with open(reqlog, "a", encoding="utf-8") as f:
                f.write(f"{os.getpid()} {what}\n")
            return sum(1 for ln in Path(reqlog).read_text("utf-8").splitlines() if " detail " in ln)

    def respond_opus(path, q):
        if path == "/x/polymer/web-dynamic/v1/opus/feed/space":
            mid, off = str(q.get("host_mid") or ""), str(q.get("offset") or "")
            note(f"feed {mid} {off or '-'}")
            if b.get("opus_list_refused"):
                return _Resp(412, text="")
            return ok(opus_feed_page(opus.get(mid) or [], off))
        oid = str(q.get("id") or "")
        n = note(f"detail {oid}")
        refuse = b.get("opus_refuse_after")
        if (refuse is not None and n > int(refuse)) or n in (b.get("opus_refuse_at") or ()):
            return _Resp(412, text="")
        if oid not in by_id:
            return _Resp(200, body={"code": 4101131, "message": "加载错误，请稍后再试"})
        return ok({"item": opus_detail_item(oid, by_id, names)})

    def respond(method, url, kw):
        u = urlparse(url)
        host, path, q = (u.hostname or "").lower(), u.path, dict(kw.get("params") or {})
        if host == "www.bilibili.com" and path.startswith("/opus/"):
            oid = path.rstrip("/").rsplit("/", 1)[-1]
            note(f"page {oid}")
            if oid not in by_id:
                return _Resp(404, text="")
            return _Resp(200, text=opus_page_html(oid, by_id, names))
        if host in ("www.bilibili.com", "space.bilibili.com") and "/x/" not in path:
            return _Resp(200, text="<html></html>")
        if host.endswith("hdslb.com") or host.endswith("bilivideo.com"):
            return _media(url)
        if path in ("/x/polymer/web-dynamic/v1/opus/feed/space", "/x/polymer/web-dynamic/v1/detail"):
            return respond_opus(path, q)
        if path.endswith("/x/frontend/finger/spi"):
            return ok({"b_3": "B3-e2e", "b_4": "B4-e2e"})
        if "ExClimbWuzhi" in path:
            return ok({})
        if "GenWebTicket" in path:
            return ok({"ticket": "TICKET", "ttl": 259200, "nav": {"img": _WBI[0], "sub": _WBI[1]}})
        if path == "/x/web-interface/nav":
            return ok({"wbi_img": {"img_url": _WBI[0], "sub_url": _WBI[1]}})
        if path == "/x/web-interface/view":           # (v0.13: the video a 动态 shares)
            vid = str(q.get("bvid") or "")
            owner = next(((m, u) for m, u in ups.items() if any(v["bvid"] == vid for v in u.get("videos") or [])),
                         None)
            if owner is None or vid not in known:
                return _Resp(404, text="")                  # (as before v0.13)
            v = known[vid]
            return ok({"bvid": vid, "title": v["title"], "pubdate": v["pubdate"], "videos": 1, "pic": "",
                       "owner": {"mid": int(owner[0]), "name": owner[1]["name"]}})
        mid = str(q.get("mid") or "")
        up = ups.get(mid) or {}
        if path == "/x/web-interface/card":
            code = int(up.get("card_code") or 0)
            if code or not up:
                return _Resp(200, body={"code": code or -404, "message": "啥都木有"})
            return ok({"card": {"mid": mid, "name": up["name"]}})
        if path == "/x/space/wbi/arc/search":
            if up.get("arc_refused"):                 # (risk control: the fallback listings take over)
                return _Resp(412, text="")
            vids, pn = up.get("videos") or [], int(q.get("pn") or 1)
            return ok({"page": {"count": len(vids)}, "list": {"vlist": [
                {"bvid": v["bvid"], "title": v["title"], "created": v["pubdate"], "pic": "", "author": up.get("name")}
                for v in vids[(pn - 1) * 30:pn * 30]]}})
        if path == "/x/series/recArchivesByKeywords":  # (no author name in this listing)
            vids, pn = up.get("videos") or [], int(q.get("pn") or 1)
            return ok({"archives": [{"bvid": v["bvid"], "title": v["title"], "pubdate": v["pubdate"], "pic": ""}
                                    for v in vids[(pn - 1) * 30:pn * 30]], "page": {"total": len(vids)}})
        if path == "/x/polymer/web-space/seasons_archives_list":
            lst = lists["seasons"].get(str(q.get("season_id"))) or {}
            vids = lst.get("videos") or []
            return ok({"meta": {"title": lst.get("title", ""), "mid": lst.get("mid")},
                       "archives": [{"bvid": v["bvid"], "title": v["title"], "pubdate": v["pubdate"], "pic": ""}
                                    for v in vids], "page": {"total": len(vids)}})
        if path == "/x/series/series":
            lst = lists["series"].get(str(q.get("series_id"))) or {}
            return ok({"meta": {"name": lst.get("title", "")}})
        if path == "/x/series/archives":
            vids = (lists["series"].get(str(q.get("series_id"))) or {}).get("videos") or []
            return ok({"archives": [{"bvid": v["bvid"], "title": v["title"], "pubdate": v["pubdate"], "pic": ""}
                                    for v in vids], "page": {"total": len(vids)}})
        if path == "/x/v3/fav/resource/list":
            lst = lists["favs"].get(str(q.get("media_id"))) or {}
            owner = ups.get(str(lst.get("mid"))) or {}
            vids = lst.get("videos") or []
            return ok({"info": {"title": lst.get("title", ""), "media_count": len(vids),
                                "upper": {"mid": int(lst.get("mid") or 0), "name": owner.get("name", "")}},
                       "medias": [{"bvid": v["bvid"], "title": v["title"], "pubtime": v["pubdate"], "cover": "",
                                   "type": 2, "attr": 0} for v in vids], "has_more": False})
        return _Resp(404, text="")

    sess = _Session(respond)

    class Runner:                                  # yt-dlp's YtdlRunner: only the counters the engine reads
        def __init__(self, folder):
            self.folder = Path(folder)
            self.ok = self.skip = self.fail = 0
            self.login_problem = False
            self.last_error = self.quality_note = ""
            self.capped = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def download(self, url):
            return False

    def runner(self, folder, playlistend=None, date_filter=False):
        return Runner(folder)

    def grab(self, yr, url, playlistend=None):
        vid = re.search(r"/video/([0-9A-Za-z]+)", url).group(1)
        crash = (b.get("crash") or {}).get(vid)
        if crash:
            raise RuntimeError(crash)
        v = known.get(vid) or {"title": vid, "pubdate": 0}
        path = yr.folder / f"{BLE._date(v['pubdate'])}_{vid}_{BLE.safe_name(v['title'], 60)}.mp4"
        self.em.add_total(1)
        if BLE.file_exists(path):
            self.em.file("skip", str(path), "已存在")
            yr.skip += 1
            return True
        if BLE.is_dry_run(self.spec):
            self.em.file("ok", str(path), "dry-run", dry_run=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fake video " + vid.encode())
            self.em.file("ok", str(path))
        yr.ok += 1
        return True

    BLE.make_session = lambda spec, headers=None: sess
    BLE.BilibiliEngine._runner = runner
    BLE.BilibiliEngine._grab = grab
    BLE.time = _FastTime()


def _weibo(site: dict, WBE) -> None:
    users = {str(k): v for k, v in ((site.get("weibo") or {}).get("users") or {}).items()}

    def status(uid: str, user: dict, mid: str) -> dict:
        pid = f"e2e{mid[-8:]}"
        return {"idstr": mid, "mid": mid, "id": int(mid), "text_raw": f"微博 {mid}",
                "user": {"idstr": uid, "id": int(uid), "screen_name": user["name"]},
                "pic_ids": [pid], "pic_num": 1,
                "pic_infos": {pid: {"largest": {"url": f"https://wx1.sinaimg.cn/large/{pid}.jpg"}}}}

    def respond(method, url, kw):
        u = urlparse(url)
        host, path, q = (u.hostname or "").lower(), u.path, dict(kw.get("params") or {})
        if host == "passport.weibo.com":
            if path.endswith("genvisitor2"):
                return _Resp(200, text='visitor_gray_callback({"data":{"tid":"t","sub":"S","subp":"P"}})')
            return _Resp(302, text="")
        if host.endswith("sinaimg.cn"):
            return _media(url)
        if not path.startswith("/ajax/"):
            return _Resp(404, text="")
        api, uid = path[len("/ajax/"):], str(q.get("uid") or "")
        user = users.get(uid)
        if api == "profile/info":
            if user is None or user.get("info_refused"):
                return {"ok": 0, "message": "用户不存在"}
            return {"ok": 1, "data": {"user": {"idstr": uid, "id": int(uid), "screen_name": user["name"],
                                               "statuses_count": len(user["posts"])}}}
        if api == "profile/getWaterFallContent":
            posts = [status(uid, user, m) for m in (user or {}).get("posts", [])]
            return {"ok": 1, "data": {"list": posts, "next_cursor": "-1"}}
        if api == "profile/getImageWall":
            return {"ok": 1, "data": {"list": [], "since_id": "0"}}
        return {"ok": 0, "message": "not found"}

    sess = _Session(respond)
    WBE.make_session = lambda spec, headers=None: sess
    WBE.time = _FastTime()


def _x(site: dict, XE, url: str) -> None:
    users = (site.get("x") or {}).get("users") or {}

    def created(ts: int) -> str:
        t = time.gmtime(ts)
        clock = time.strftime("%H:%M:%S", t)
        return f"{_DAYS[t.tm_wday]} {_MONTHS[t.tm_mon - 1]} {t.tm_mday:02d} {clock} +0000 {t.tm_year}"

    def respond(method, url_, kw):
        u = urlparse(url_)
        host, path = (u.hostname or "").lower(), u.path
        if host == "pbs.twimg.com":
            return _media(url_)
        if host == "syndication.twitter.com" and "/timeline-profile/screen-name/" in path:
            user = users.get(path.rsplit("/", 1)[-1].lower())
            if user is None:
                return _Resp(404, text="")
            entries = [{"content": {"tweet": {
                "id_str": t["id"], "created_at": created(t["ts"]), "full_text": f"推文 {t['id']}",
                "user": {"screen_name": user["handle"], "name": user["nick"]},
                "extended_entities": {"media": [{"type": "photo",
                                                 "media_url_https": f"https://pbs.twimg.com/media/E2E{t['id'][-6:]}.jpg"}]},
            }}} for t in user.get("tweets") or []]
            page = ('<html><script id="__NEXT_DATA__" type="application/json">'
                    + json.dumps({"props": {"pageProps": {"timeline": {"entries": entries}}}}) + "</script></html>")
            return _Resp(200, text=page)
        return _Resp(404, text="")

    sess = _Session(respond)

    def gallery_dl(spec, em, url=None, **k):
        _hold(site, url or spec.url)
        raise XE.NeedLogin("Unable to retrieve Tweets from this timeline (e2e: guest timeline refused)")

    XE.make_session = lambda spec, headers=None: sess
    XE.run_gallery_dl = gallery_dl
    XE.time = _FastTime()


_SPEC_FILES: list = []                      # (open until the worker process ends)


def hand_on_spec(data: bytes) -> None:
    """Give the TaskSpec a child read from its stdin to the worker's ``main()``: on fd 0 (v0.14's worker reads
    its spec there with ``os.read``) and as ``sys.stdin`` (the older trees of the upgrade tests read that)."""
    f = tempfile.TemporaryFile()
    f.write(data)
    f.flush()
    f.seek(0)
    os.dup2(f.fileno(), 0)
    _SPEC_FILES.append(f)
    sys.stdin = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")


def child_main() -> int:
    """The worker subprocess: guard, fake sites, then ``cozone --worker`` with the TaskSpec from stdin."""
    # Upgrade e2e flows (test_v01[2346]_e2e_upgrade) pin the in-process current code to the
    # legacy sandbox profile so the archived old versions and the current code agree on one
    # %APPDATA%\<name>; their worker children must do the same. An archived old tree has no
    # cozone.core.legacy_names (its own package name already is the legacy one): skip then.
    if os.environ.get("OG_E2E_LEGACY_PROFILE") == "1":
        try:
            from cozone.core import legacy_names
            legacy_names.profile_directory = legacy_names.legacy_profile_directory
        except ImportError:
            pass
    _guard_sockets(os.environ.get(NETLOG_ENV, ""))
    try:
        site = json.loads(Path(os.environ[SITE_ENV]).read_text("utf-8"))
    except (KeyError, OSError, ValueError):
        site = {}
    data = sys.stdin.buffer.read()
    try:
        url = str(json.loads(data.decode("utf-8-sig")).get("url") or "")
    except ValueError:
        url = ""
    from cozone.engines import bilibili_engine as BLE
    from cozone.engines import weibo_engine as WBE
    from cozone.engines import x_engine as XE

    _bili(site, BLE)
    _weibo(site, WBE)
    _x(site, XE, url)
    if "x.com/" not in url.lower():
        _hold(site, url)
    hand_on_spec(data)
    sys.argv = [sys.argv[0], "--worker"]
    from cozone.__main__ import main

    return int(main() or 0)


# ====================================================================== v0.11's own app on this data (child process)
STEPS_ENV, RESULT_ENV = "OG_E2E_STEPS", "OG_E2E_RESULT"


def run_v011(code_root: Path, appdata: Path, site: Site, netlog: Path, steps: dict, tmp: Path,
             timeout: float = 240) -> dict:
    """Run :func:`v011_main` (v0.11's MainWindow, offscreen, its own scheduler and workers) on ``appdata`` with
    ``steps``; returns its result (``error`` holds a traceback when it failed)."""
    tmp = Path(tmp)
    tmp.mkdir(parents=True, exist_ok=True)
    sp, rp = tmp / "steps.json", tmp / "result.json"
    sp.write_text(json.dumps(steps, ensure_ascii=False), "utf-8")
    rp.unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTEST_CURRENT_TEST")}
    env.update({"APPDATA": str(appdata), "QT_QPA_PLATFORM": "offscreen", "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1", "OG_VISITOR": "0", "OG_XHS_BROWSER": "0", SITE_ENV: str(site.path),
                NETLOG_ENV: str(netlog), STEPS_ENV: str(sp), RESULT_ENV: str(rp)})
    code = ("import sys; sys.path[:0] = [{root!r}, {tests!r}]; import test_v012_e2e_sites as T; T.v011_main()"
            ).format(root=str(code_root), tests=str(TESTS))
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], env=env, capture_output=True, timeout=timeout)
    try:
        res = json.loads(rp.read_text("utf-8"))
    except (OSError, ValueError):
        res = {"error": "no result"}
    if p.returncode != 0 or res.get("error"):
        err = p.stderr.decode("utf-8", "replace")[-4000:]
        res["error"] = (res.get("error") or "") + f"\n[exit {p.returncode}]\n" + err
    return res


def v011_main() -> None:
    """The child: v0.11's MainWindow runs ``$OG_E2E_STEPS`` and writes ``$OG_E2E_RESULT`` (then a hard exit, as the
    GUI test scripts do).  Its scheduler starts v0.11 workers (:func:`worker_command`) on the same fake sites."""
    import traceback

    _guard_sockets(os.environ.get(NETLOG_ENV, ""))
    result: dict = {"error": "", "runs": [], "states": [], "notices": [], "balloons": []}
    try:
        steps = json.loads(Path(os.environ[STEPS_ENV]).read_text("utf-8"))
        _v011_steps(steps, result)
    except BaseException:  # noqa: BLE001 - reported to the test
        result["error"] = traceback.format_exc()
    Path(os.environ[RESULT_ENV]).write_text(json.dumps(result, ensure_ascii=False, indent=1), "utf-8")
    sys.stdout.flush()
    os._exit(0)


def _v011_steps(steps: dict, result: dict) -> None:
    import dataclasses

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([sys.argv[0]])
    import cozone
    from cozone.core import scheduler as S
    from cozone.core.models import TaskSpec
    from cozone.core.router import classify
    from cozone.core.settings import Settings
    from cozone.gui.main_window import MainWindow

    result["version"] = cozone.__version__
    code_root = Path(cozone.__file__).resolve().parents[1]
    S.worker_command = lambda: (worker_command(code_root), None)
    s = Settings.load()
    for k, v in (steps.get("settings") or {}).items():
        if hasattr(s, k):
            setattr(s, k, v)
    s.sleep = {p: 0.0 for p in s.sleep}
    s.save()
    w = MainWindow(s)
    w._tray_message = lambda title, text, force=False: result["balloons"].append([title, text])
    real_notify = w.notify

    def notify(text, *a, **k):
        result["notices"].append(str(text))
        return real_notify(text, *a, **k)
    w.notify = notify
    if w._indexer is not None:
        w._indexer.retry_after = 0.01

    def pump(pred, timeout=120.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            app.processEvents()
            if pred():
                return True
            time.sleep(0.01)
        return pred()

    def settle(tasks) -> None:
        ids = {t.id for t in tasks}
        ok = pump(lambda: all(not t.unfinished for t in tasks) and ids <= w._sub_done
                  and not (set(getattr(w, "_auto_batch", set())) & ids))
        if not ok:
            raise RuntimeError("v0.11 tasks did not finish: "
                               + repr([(t.spec.url, t.status, t.message) for t in tasks]))
        idx, n = w._indexer, [0, -1]

        def quiet():
            cur = idx.processed + idx.errors
            n[0] = n[0] + 1 if (idx.idle() and cur == n[1]) else 0
            n[1] = cur
            return n[0] >= 20
        if idx is not None:
            pump(quiet, 30)

    def run_report(tasks) -> list:
        return [{"url": t.spec.url, "status": t.status, "ok": t.ok, "skip": t.skip, "fail": t.fail,
                 "message": t.message, "folder": t.folder,
                 "log": "\n".join(str(m) for _ts, _lv, m in t.logs)} for t in tasks]

    def state() -> dict:
        lib = w.library
        posts = []
        for i in lib.item_ids():
            r = lib.row(i)
            posts.append({"work_id": r["work_id"], "folder": r["folder"], "favorite": bool(r["favorite"]),
                          "is_new": bool(r["is_new"]), "added_at": r["added_at"], "tags": lib.tags_of(i)})
        return {"subs": [dict(dataclasses.asdict(x), key=x.key) for x in w.subs.items],
                "new_counts": lib.new_counts(), "posts": posts,
                "tasks": [{"url": t.spec.url, "status": t.status} for t in w.sched.tasks.values()]}

    try:
        for step in steps.get("steps") or []:
            op = step["op"]
            if op == "add":
                sub, created = w.subs.add(step["url"], step.get("name", ""))
                result["runs"].append({"op": "add", "url": step["url"], "created": created,
                                       "key": sub.key if sub else ""})
            elif op == "update":
                subs = list(w.subs.items) if step.get("all") else [w.subs.find(u) for u in step["urls"]]
                before = set(w.sched.tasks)
                w.update_subscriptions([x for x in subs if x is not None], auto=step.get("auto", True))
                tasks = [t for i, t in list(w.sched.tasks.items()) if i not in before]
                settle(tasks)
                result["runs"].append({"op": "update", "tasks": run_report(tasks)})
            elif op == "download":                   # a link pasted into the input box (manual task)
                r = classify(step["url"])
                p = r.platform.value
                spec = TaskSpec(url=r.url, platform=p, kind=r.kind.value, out_dir=w.s.out_dir,
                                cookies=w.s.cookie_spec(p), proxy=w.s.proxy_for(p),
                                options=w._options(p, w.s.stop_on_existing, True, True))
                st = w.sched.add(spec)
                settle([st])
                result["runs"].append({"op": "download", "tasks": run_report([st])})
            elif op == "site":
                Path(os.environ[SITE_ENV]).write_text(json.dumps(step["data"], ensure_ascii=False), "utf-8")
            elif op in ("star", "tag", "seen"):
                ids = sorted(w.library.item_ids(step["platform"], step["author"]))[:int(step.get("n", 1))]
                if op == "star":
                    w.library.set_favorite(ids)
                elif op == "tag":
                    w.library.add_tags(ids, step["tag"])
                else:
                    w.library.mark_seen(ids)
            elif op == "state":
                result["states"].append(state())
            elif op == "cleanup":                    # 维护 → 清理: what it would remove
                from cozone.core import cleanup
                from cozone.core.settings import app_dir

                plan = cleanup.scan(w.s.out_dir, app_dir())
                result["cleanup"] = [it.path for c in plan.categories for it in c.items]
            else:
                raise ValueError(f"unknown step {op!r}")
    finally:
        try:
            w._save_tasks(force=True)
        finally:
            w.sched.shutdown()
            if w._indexer is not None:
                w._indexer.stop()


# ====================================================================== self-tests of the fakes
def test_the_worker_child_never_reaches_the_network(og_tmp, child_env):
    """The guard of the worker children: a lookup of a real name is refused and written to the net log."""
    log = og_tmp / "net.txt"
    code = ("import sys, socket; sys.path[:0] = [{tests!r}]; import test_v012_e2e_sites as T; "
            "T._guard_sockets({log!r})\n"
            "try:\n    socket.getaddrinfo('www.bilibili.com', 443)\nexcept OSError as e:\n    print('refused', e)\n"
            "socket.getaddrinfo('localhost', 80)\n").format(tests=str(TESTS), log=str(log))
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], capture_output=True, env=child_env(),
                       timeout=60)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")
    assert b"refused" in p.stdout
    assert len(refused(log)) == 1 and "www.bilibili.com" in refused(log)[0]


def test_site_helpers_make_valid_ids():
    assert re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid("合集甲", 7)) and bvid("ab", 1) != bvid("ab", 2)
    v = videos("up", 3)
    assert [x["pubdate"] for x in v] == sorted((x["pubdate"] for x in v), reverse=True)
    mids = weibo_posts(2)
    assert int(mids[0]) > int(mids[1])
