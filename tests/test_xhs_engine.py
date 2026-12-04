"""小红书 engine (engines/xiaohongshu_engine.py), offline: pages come from tests/fixtures/xiaohongshu through a
fake ``requests`` session, media through a second fake session behind the real ``MediaDownloader``.

Covered: single image / 实况图 / video notes (file names with the 北京时间 date, folders per author, caption .txt,
H5 page first with only the access parameters, media without cookies), the uploaded original video with the
stream fallback, 画质上限 / 大小上限, images / videos switches, dry-run, a PNG original renamed after the
download, H5 -> desktop fallback, the error mapping (captcha / 安全限制 / 461 -> rate limited and no further page
request, 404 / security page -> need login anonymously and permanent with login, missing xsec_token ->
permanent without any request, login wall), the stored visitor identity retried once with a fresh one, and
profiles (anonymous = masked ids -> need login; logged in = listing with date filter, max items, incremental
stop, a rate limit half-way -> incomplete, the rest behind the signed API -> warning).
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
from pathlib import Path

import pytest
import requests

from cozone.core.errors import NeedLoginError, NeedVerifyError, PermanentError, RateLimitedError  # v0.11 G4
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common
from cozone.engines import xiaohongshu_engine as XE

FIX = Path(__file__).resolve().parent / "fixtures" / "xiaohongshu"
IMG_ID = "6ae715930000000025019d76"
LIVE_ID = "6ac36e1d000000001802d834"
VID_ID = "6a9e234f00000000250363b5"
USER = "6537bf67000000000400a948"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"j" * 200
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 200
MP4 = b"\x00\x00\x00\x20ftypisom" + b"v" * 300


def load(name: str) -> dict:
    return json.loads((FIX / f"{name}.json").read_text("utf-8"))["data"]


def page(state: dict) -> str:
    js = re.sub(r":\s*null\b", ":undefined", json.dumps(state, ensure_ascii=False))
    return f"<html><body><script>window.__INITIAL_STATE__={js}</script></body></html>"


def note_state(note_id: str, base_name: str = "h5_note_images", time_ms: int | None = None) -> dict:
    """The image fixture re-labelled as another note (for profile listings)."""
    st = copy.deepcopy(load(base_name))
    n = st["noteData"]["data"]["noteData"]
    n["noteId"] = note_id
    if time_ms is not None:
        n["time"] = time_ms
    for i, img in enumerate(n["imageList"]):
        img["fileId"] = f"notes_pre_post/{note_id}img{i}"
    return st


# ---------------------------------------------------------------- doubles
class Em:
    def __init__(self):
        self.logs: list[tuple[str, str]] = []
        self.files: list[tuple[str, str, str]] = []
        self.total = 0
        self.incomplete: list[str] = []

    def log(self, msg, level="info"):
        self.logs.append((level, str(msg)))

    def warn(self, msg):
        self.log(msg, "warn")

    def add_total(self, n=1):
        self.total += n

    def file(self, status, path, msg="", dry_run=False, local=False):
        if local and status not in ("ok", "skip"):
            self.files.append(("local_fail", str(path), msg))    # v0.12: never a failed file of the marker
            return
        self.files.append((status, str(path), msg))

    def bytes(self, *a, **k):
        pass

    def mark_incomplete(self, reason=""):
        self.incomplete.append(reason)

    def text(self, level=None) -> str:
        return "\n".join(m for lv, m in self.logs if level is None or lv == level)

    def names(self, status="ok") -> list[str]:
        return sorted(Path(p).name for s, p, _ in self.files if s == status)


class Resp:
    def __init__(self, status=200, text="", url="", body=b"", headers=None):
        self.status_code = status
        self.text = text
        self.url = url
        self.content = body or text.encode("utf-8")
        self.headers = dict(headers or {})
        if body and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body))

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size=1):
        yield self.content


class Session:
    def __init__(self, handler):
        self.handler = handler
        self.headers: dict = {}
        self.cookies = requests.cookies.RequestsCookieJar()
        self.proxies: dict = {}
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, url, headers=None, **kw):
        self.calls.append(("GET", url, dict(headers or {})))
        return self.handler(url, dict(headers or {}), kw)

    def head(self, url, headers=None, **kw):
        self.calls.append(("HEAD", url, dict(headers or {})))
        r = self.handler(url, dict(headers or {}), kw)
        return Resp(r.status_code, url=url, headers=r.headers)

    def mount(self, *a, **k):
        pass

    def urls(self, method="GET") -> list[str]:
        return [u for m, u, _ in self.calls if m == method]


class AnonSession(Session):
    """The engine's cookie-less fallback session: requests carry ``X-Anon: 1`` so handlers / asserts can tell."""

    def get(self, url, headers=None, **kw):
        return super().get(url, headers=dict(headers or {}, **{"X-Anon": "1"}), **kw)


def pages(h5=None, web=None, profile=None, notes=None):
    """Page router: ``h5`` / ``web`` = state dict | final URL string (a redirect) | Resp | list of those (one per
    request); ``notes`` = {note id: state} for listings (H5 and desktop answer alike); ``profile`` = state | URL."""
    queues = {k: list(v) if isinstance(v, list) else v for k, v in (("h5", h5), ("web", web), ("profile", profile))}

    def answer(kind, url):
        v = queues[kind]
        if isinstance(v, list):
            v = v.pop(0) if len(v) > 1 else v[0]
        if v is None:
            return Resp(404, "", url)
        if isinstance(v, Resp):
            v.url = v.url or url
            return v
        if isinstance(v, str):
            return Resp(200, "<html>redirected</html>", v)
        return Resp(200, page(v), url)

    def handler(url, headers, kw):
        path = url.split("?", 1)[0]
        if notes is not None:
            for nid, st in notes.items():
                if path.endswith(nid):
                    return Resp(200, page(st), url) if isinstance(st, dict) else answer_value(st, url)
        if "/discovery/item/" in path:
            return answer("h5", url)
        if "/explore/" in path:
            return answer("web", url)
        if "/user/profile/" in path:
            return answer("profile", url)
        return Resp(404, "", url)

    def answer_value(v, url):
        if isinstance(v, str):
            return Resp(200, "<html>redirected</html>", v)
        return v
    return Session(handler)


def media(special=None):
    """CDN double: JPEG for images, MP4 bytes for videos; ``special`` = {url substring: Resp | bytes}."""
    def handler(url, headers, kw):
        for key, v in (special or {}).items():
            if key in url:
                return v if isinstance(v, Resp) else Resp(200, url=url, body=v)
        if "xhscdn.com/stream/" in url or "sns-video" in url:
            return Resp(200, url=url, body=MP4)
        return Resp(200, url=url, body=JPEG)
    return Session(handler)


@pytest.fixture
def run(monkeypatch, og_tmp):
    """run(url, page_session, media_session=None, cookies=None, **options) -> (em, error, page_session, media)."""
    monkeypatch.setattr(XE, "MIN_SLEEP", 0.0)
    monkeypatch.setattr(base, "RETRY_BACKOFF_STEP", 0.01)       # a refused mirror is retried without waiting
    monkeypatch.setattr(base, "RETRY_BACKOFF_MAX", 0.02)

    def go(url, ps, ms=None, logged_in=False, a1=None, **opts):
        ms = ms or media()
        if logged_in:
            ps.cookies.set("web_session", "040069b0fixture", domain=".xiaohongshu.com", path="/")
        if a1:
            ps.cookies.set("a1", a1, domain=".xiaohongshu.com", path="/")
        monkeypatch.setattr(XE, "make_session", lambda spec, headers=None: ms if headers else ps)

        def anonymous(spec):          # the cookie-less fallback session: same pages, same request log
            anon = AnonSession(ps.handler)
            anon.calls = ps.calls
            return anon
        monkeypatch.setattr(XE, "anonymous_session", anonymous)
        o = dict(sleep=0, timeout=5, file_workers=1, chunks=1, captions=True)
        o.update(opts)
        spec = TaskSpec(url=url, platform="xiaohongshu", kind="single", out_dir=str(og_tmp), options=TaskOptions(**o))
        em = Em()
        err = None
        try:
            XE.XiaohongshuEngine().run(spec, em)
        except Exception as e:  # noqa: BLE001 - the tests assert on it
            err = e
        return em, err, ps, ms
    return go


def note_url(nid, token="CBfixtureToken=", source="app_share", extra=""):
    q = f"?xsec_token={token}&xsec_source={source}" if token else ""
    return f"https://www.xiaohongshu.com/discovery/item/{nid}{q}{extra}"


# ====================================================================== single notes
def test_image_note_files_caption_and_requests(run, og_tmp):
    em, err, ps, ms = run(note_url(IMG_ID, extra="&appuid=6abfeb69000000000301cbad&shareRedId=abc"),
                          pages(h5=load("h5_note_images")))
    assert err is None, err
    day = common.day_str(1793529236000)
    assert day == "20261101"
    folder = og_tmp / "xiaohongshu" / "呆猫八条"
    assert em.names() == [f"{day}_{IMG_ID}_1.jpg", f"{day}_{IMG_ID}_2.jpg"]
    assert (folder / f"{day}_{IMG_ID}_1.jpg").read_bytes() == JPEG
    # one page request: the H5 page with the mobile user agent and only the access parameters
    (method, url, hdr), = ps.calls
    assert url == f"https://www.xiaohongshu.com/discovery/item/{IMG_ID}?xsec_token=CBfixtureToken%3D&xsec_source=app_share"
    assert "iPhone" in hdr["User-Agent"]
    # the originals, with a Referer and without any cookie
    assert ms.urls() == ["https://ci.xiaohongshu.com/notes_pre_post/1040g3k03271bisd76g205p9nntjh1aa8ndc6f5o",
                         "https://ci.xiaohongshu.com/notes_pre_post/1040g3k03271bisd76g2g5p9nntjh1aa84job9b8"]
    assert all(h.get("Referer") == "https://www.xiaohongshu.com/" for _, _, h in ms.calls)
    assert len(ms.cookies) == 0
    txt = (folder / f"{day}_{IMG_ID}.txt").read_text("utf-8")
    assert txt.startswith("平台: 小红书\n作者: 呆猫八条\n发布时间: 2026-11-01\n")
    link = f"https://www.xiaohongshu.com/explore/{IMG_ID}?xsec_token=CBfixtureToken%3D&xsec_source=app_share"
    assert f"链接: {link}" in txt
    assert "标题: 咪秋日常🍂" in txt and "标签: #呆猫八条 #淑熊" in txt
    assert txt.rstrip().endswith("11月壁纸请享用~\n\n#呆猫八条 #淑熊 #萌物 #壁纸")
    assert "appuid" not in txt and "shareRedId" not in txt
    # the anonymous device id the page itself would set: a1 (52 chars) + webId = md5(a1)
    jar = {c.name: c.value for c in ps.cookies}
    assert len(jar["a1"]) == 52 and jar["webId"] == hashlib.md5(jar["a1"].encode()).hexdigest()


def test_rerun_skips_existing_and_png_original_is_renamed(run, og_tmp):
    st = load("h5_note_images")
    png_token = "1040g3k03271bisd76g2g5p9nntjh1aa84job9b8"
    em, err, _, _ = run(note_url(IMG_ID), pages(h5=st), media({png_token: PNG}), captions=False)
    assert err is None, err
    day = "20261101"
    folder = og_tmp / "xiaohongshu" / "呆猫八条"
    assert em.names() == [f"{day}_{IMG_ID}_1.jpg", f"{day}_{IMG_ID}_2.png"]
    assert (folder / f"{day}_{IMG_ID}_2.png").read_bytes() == PNG and not (folder / f"{day}_{IMG_ID}_2.jpg").exists()
    em2, err, _, ms2 = run(note_url(IMG_ID), pages(h5=st), media({png_token: PNG}), captions=False)
    assert err is None and em2.names("skip") == [f"{day}_{IMG_ID}_1.jpg", f"{day}_{IMG_ID}_2.png"]
    assert ms2.calls == [], "existing files (any image extension) are not fetched again"


def test_live_photo_note_and_type_switches(run, og_tmp):
    st = load("h5_note_live")
    em, err, _, ms = run(note_url(LIVE_ID), pages(h5=st))
    assert err is None, err
    day = common.day_str(st["noteData"]["data"]["noteData"]["time"])
    assert em.names() == [f"{day}_{LIVE_ID}_1.jpg", f"{day}_{LIVE_ID}_1_live.mp4",
                          f"{day}_{LIVE_ID}_2.jpg", f"{day}_{LIVE_ID}_2_live.mp4"]
    assert (og_tmp / "xiaohongshu" / "测试作者").is_dir()
    live_urls = [u for u in ms.urls() if "/stream/" in u]
    assert live_urls and all(u.startswith("https://sns-video-zl.xhscdn.com/stream/") for u in live_urls)
    em, err, _, _ = run(note_url(LIVE_ID), pages(h5=st), videos=False, captions=False)
    assert err is None and em.names("skip") == [f"{day}_{LIVE_ID}_1.jpg", f"{day}_{LIVE_ID}_2.jpg"] and not em.names()
    for p in (og_tmp / "xiaohongshu" / "测试作者").glob("*.jpg"):
        p.unlink()
    em, err, _, _ = run(note_url(LIVE_ID), pages(h5=st), images=False, captions=False)
    assert err is None and not em.names() and em.names("skip") == [f"{day}_{LIVE_ID}_1_live.mp4",
                                                                    f"{day}_{LIVE_ID}_2_live.mp4"]


def test_video_note_original_first_then_stream_fallback(run, og_tmp):
    st = load("h5_note_video")
    em, err, _, ms = run(note_url(VID_ID), pages(h5=st), media({"spectrum/1040g0jg": Resp(403)}))
    assert err is None, err
    day = common.day_str(st["noteData"]["data"]["noteData"]["time"])
    assert em.names() == [f"{day}_{VID_ID}_1.mp4"]
    got = ms.urls()
    assert got[0] == "https://sns-video-bd.xhscdn.com/spectrum/1040g0jg324q3tl27hg005qktb7t4oe05b2m184o"
    assert any("_259.mp4" in u for u in got), "the H.264 stream is the fallback"
    assert "原画视频下载失败" in em.text("warn") and "改下载 720p" in em.text("warn")
    assert not list((og_tmp / "xiaohongshu").rglob("*.part*"))


def test_video_quality_cap_and_size_cap(run, og_tmp):
    st = load("h5_note_video")
    em, err, _, ms = run(note_url(VID_ID), pages(h5=st), max_height=720, captions=False)
    assert err is None and len(em.names()) == 1
    assert ms.urls() and all("_259.mp4" in u for u in ms.urls())             # the 720p H.264 stream, never the original
    assert "画质上限 720p：选择 720p（原画 1056p）" in em.text()
    for p in (og_tmp / "xiaohongshu").rglob("*.mp4"):
        p.unlink()
    # 480p cap: nothing fits -> the smallest stream (720p); its size is known up front (13.9 MB): over a 1 MB
    # cap it is skipped without a single media request
    em, err, _, ms = run(note_url(VID_ID), pages(h5=st), max_height=480, max_file_mb=1, captions=False)
    assert err is None and [(s, m) for s, _, m in em.files] == [("skip", "超过大小上限 1 MB")]
    assert ms.calls == [] and "没有不高于 480p 的画质，选择最低的 720p" in em.text()


def test_size_cap_skips_unknown_size_original_by_content_length(run, og_tmp):
    st = load("h5_note_video")
    big = Resp(200, body=MP4, headers={"Content-Length": str(5 * 1024 * 1024)})
    em, err, _, ms = run(note_url(VID_ID), pages(h5=st), media({"spectrum/1040g0jg": big}), max_file_mb=1,
                         captions=False)
    assert err is None, err
    assert [(s, m) for s, _, m in em.files] == [("skip", "超过大小上限 1 MB")]
    assert not any("/stream/" in u for u in ms.urls()), "大小上限 is no reason to fall back to a stream"
    assert not list((og_tmp / "xiaohongshu").rglob("*.mp4*"))


def test_dry_run_plans_without_writing(run, og_tmp, monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", True)
    em, err, _, ms = run(note_url(LIVE_ID), pages(h5=load("h5_note_live")), dry_run=True)
    assert err is None, err
    assert len(em.names()) == 4 and all(m == "dry-run" for s, _, m in em.files)
    assert ms.calls == [] and not (og_tmp / "xiaohongshu").exists()


def test_h5_failure_falls_back_to_desktop_page(run, og_tmp):
    sec = "https://www.xiaohongshu.com/404/sec_abc?source=xhs_sec_server&originalUrl=x"
    em, err, ps, ms = run(note_url(VID_ID), pages(h5=sec, web=load("web_note_video")), captions=False)
    assert err is None, err
    assert [("iPhone" in h["User-Agent"], h.get("Sec-Fetch-Mode")) for _, _, h in ps.calls] == \
        [(True, None), (False, "navigate")]
    assert ps.urls()[1] == f"https://www.xiaohongshu.com/explore/{VID_ID}?xsec_token=CBfixtureToken%3D&xsec_source=app_share"
    assert len(em.names()) == 1 and all("_258.mp4" in u for u in ms.urls())   # desktop: no original, the stream


# ====================================================================== errors
CAPTCHA = "https://www.xiaohongshu.com/website-login/captcha?redirectPath=x&verifyType=217&verifyBiz=461"
SEC404 = "https://www.xiaohongshu.com/404/sec_x?source=xhs_sec_server&originalUrl=y"
GONE = ("https://www.xiaohongshu.com/404?source=/404/sec_x?redirectPath=z&error_code=300031"
        "&error_msg=%E5%BD%93%E5%89%8D%E7%AC%94%E8%AE%B0%E6%9A%82%E6%97%B6%E6%97%A0%E6%B3%95%E6%B5%8F%E8%A7%88")
LOGIN = "https://www.xiaohongshu.com/login?redirectPath=x"
RISK = "https://www.xiaohongshu.com/website-login/error?error_code=300012&error_msg=IP%E5%AD%98%E5%9C%A8%E9%A3%8E%E9%99%A9"


@pytest.mark.parametrize("h5,web,logged_in,err_type,words,requests_made", [
    (CAPTCHA, None, False, RateLimitedError, ("安全验证", "461"), 1),           # no second request after a captcha
    (RISK, None, False, RateLimitedError, ("安全限制", "300012"), 1),
    (Resp(461), None, False, RateLimitedError, ("461",), 1),
    (Resp(471), None, False, RateLimitedError, ("471",), 1),
    (SEC404, GONE, False, NeedLoginError, ("无法访问", "当前笔记暂时无法浏览", "重新复制分享链接", "登录"), 2),
    (SEC404, GONE, True, PermanentError, ("无法访问", "xsec_token 已过期"), 2),
    (LOGIN, LOGIN, False, NeedLoginError, ("登录",), 2),
    ({"noteData": {"data": {}}}, {"note": {"noteDetailMap": {}}}, False, RateLimitedError, ("没有笔记数据", "风控"), 2),
    (Resp(502), Resp(503), False, Exception, ("服务器错误",), 2),
])
def test_note_error_mapping(run, h5, web, logged_in, err_type, words, requests_made):
    em, err, ps, ms = run(note_url(IMG_ID), pages(h5=h5, web=web), logged_in=logged_in)
    assert isinstance(err, err_type), err
    assert all(w in str(err) for w in words), str(err)
    assert len(ps.calls) == requests_made and ms.calls == []
    if err_type is NeedLoginError:
        assert err.kind.value == "need_login"


def test_missing_token_fails_without_a_request(run):
    em, err, ps, _ = run(f"https://www.xiaohongshu.com/explore/{IMG_ID}", pages(h5=load("h5_note_images")))
    assert isinstance(err, PermanentError) and "xsec_token" in str(err) and ps.calls == []
    # logged in: tried (the site may accept the session), then the same advice
    em, err, ps, _ = run(f"https://www.xiaohongshu.com/explore/{IMG_ID}", pages(h5=GONE, web=GONE), logged_in=True)
    assert isinstance(err, PermanentError) and "xsec_token" in str(err) and len(ps.calls) == 2


def test_stored_identity_rejected_is_replaced_once(run, monkeypatch):
    from cozone.core import visitor

    forgotten = []
    monkeypatch.setattr(visitor, "forget", lambda platform, session=None: forgotten.append(platform))
    stored = "1a19b25b1a9xk9has551e8bcby7yfzxj7laoivfpp50000630825"
    em, err, ps, _ = run(note_url(IMG_ID), pages(h5=[CAPTCHA, load("h5_note_images")]), a1=stored, captions=False)
    assert err is None, err
    assert forgotten == ["xiaohongshu"] and len(ps.calls) == 2 and len(em.names()) == 2
    a1 = {c.name: c.value for c in ps.cookies}["a1"]
    assert a1 != stored and len(a1) == 52
    # a second captcha in the same task: rate limited, no third request
    em, err, ps, _ = run(note_url(IMG_ID), pages(h5=[CAPTCHA, CAPTCHA]), a1=stored)
    assert isinstance(err, RateLimitedError) and len(ps.calls) == 2


def test_login_cookies_are_kept_and_no_device_id_is_made(run):
    em, err, ps, _ = run(note_url(IMG_ID), pages(h5=load("h5_note_images")), logged_in=True, captions=False)
    assert err is None
    names = {c.name for c in ps.cookies}
    assert "web_session" in names and "a1" not in names and "webId" not in names


# ====================================================================== profiles
def masked_profile() -> dict:
    return load("web_profile_masked")


def open_profile(n: int, posted: int | None = None, has_more: bool = False, masked_tail: int = 0) -> tuple[dict, dict]:
    """A logged-in style profile (the shape of the recorded one with real ids + per-note tokens) and its notes."""
    st = copy.deepcopy(masked_profile())
    card0 = st["user"]["notes"][0][1]
    cards, notes = [], {}
    for i in range(n + masked_tail):
        c = copy.deepcopy(card0)
        nid = f"6ae71593000000002501{i:04x}" if i < n else ""
        c["noteCard"]["noteId"] = nid
        c["noteCard"]["time"] = 1793529236000 - i * 86400_000
        c["noteCard"]["interactInfo"]["sticky"] = False
        c["xsecToken"] = f"ABcard{i}="
        cards.append(c)
        if nid:
            notes[nid] = note_state(nid, time_ms=c["noteCard"]["time"])
    st["user"]["notes"][0] = cards
    st["user"]["userPageData"]["posted"] = posted if posted is not None else n + masked_tail
    st["user"]["noteQueries"][0]["hasMore"] = has_more
    return st, notes


PROFILE_URL = f"https://www.xiaohongshu.com/user/profile/{USER}?xsec_token=ABuser=&xsec_source=pc_note"


def test_anonymous_profile_is_masked_need_login(run):
    em, err, ps, ms = run(PROFILE_URL, pages(profile=masked_profile()))
    assert isinstance(err, NeedLoginError), err
    assert "主页显示 4 篇，共 302 篇" in str(err) and "登录 小红书 并重试" in str(err)
    assert len(ps.calls) == 1 and ms.calls == []
    (_, url, hdr), = ps.calls
    assert url == f"https://www.xiaohongshu.com/user/profile/{USER}?xsec_token=ABuser%3D&xsec_source=pc_note"
    assert hdr.get("Sec-Fetch-Mode") == "navigate"
    assert "小红书用户：呆猫八条（共 302 篇笔记），主页列出 4 篇" in em.text()


@pytest.mark.parametrize("answer,logged_in,err_type", [
    # v0.11 G4: a captcha while logged in is a human verification (NeedVerifyError), no longer a rate limit
    (LOGIN, False, NeedLoginError), (CAPTCHA, False, NeedLoginError), (CAPTCHA, True, NeedVerifyError),
    (LOGIN, True, NeedLoginError), (Resp(404), False, PermanentError),
])
def test_profile_page_errors(run, answer, logged_in, err_type):
    em, err, ps, _ = run(PROFILE_URL, pages(profile=answer), logged_in=logged_in)
    assert isinstance(err, err_type), err
    if err_type is NeedLoginError and not logged_in:
        assert "需要登录" in str(err)


def test_logged_in_profile_lists_and_downloads(run, og_tmp):
    st, notes = open_profile(3)
    em, err, ps, _ = run(PROFILE_URL, pages(profile=st, notes=notes), logged_in=True, captions=False)
    assert err is None, err
    folder = og_tmp / "xiaohongshu" / "呆猫八条"
    assert len(em.names()) == 6 and all(p.parent == folder for p in map(Path, (p for _, p, _ in em.files)))
    # each listed note through the desktop page first, with the card's own token and source pc_user
    assert len(ps.calls) == 4 and ps.urls()[1] == \
        "https://www.xiaohongshu.com/explore/6ae715930000000025010000?xsec_token=ABcard0%3D&xsec_source=pc_user"
    assert ps.calls[1][2].get("Sec-Fetch-Mode") == "navigate"
    assert "已获取 3 篇笔记 / 3" in em.text() and not em.text("warn")
    assert not (folder / common.INCOMPLETE_FILE).exists()


def test_logged_in_profile_without_browser_gets_newest_page_and_warns(run):
    """No hidden browser (lite build / OG_XHS_BROWSER=0, as in conftest): the profile page's newest notes only."""
    st, notes = open_profile(2, posted=40, has_more=True)
    em, err, _, _ = run(PROFILE_URL, pages(profile=st, notes=notes), logged_in=True, captions=False)
    assert err is None, err
    assert "已获取最新的 2 篇笔记" in em.text("warn") and "需浏览器翻页" in em.text("warn")
    assert "还有 38 篇" in em.text("warn") and "完整版" in em.text("warn")


def test_partly_masked_profile_downloads_then_needs_login(run):
    st, notes = open_profile(2, masked_tail=3)
    em, err, _, _ = run(PROFILE_URL, pages(profile=st, notes=notes), captions=False)
    assert isinstance(err, NeedLoginError), err
    assert "已下载主页上的 2 篇笔记" in str(err) and "其余 3 篇" in str(err)
    assert len(em.names()) == 4


def test_profile_max_items_date_filter_and_incremental(run, og_tmp):
    st, notes = open_profile(5)
    em, err, ps, _ = run(PROFILE_URL, pages(profile=st, notes=notes), logged_in=True, captions=False, max_items=2)
    assert err is None and len(em.names()) == 4 and len(ps.calls) == 1 + 2
    # date filter: cards carry their date -> notes outside the range are never requested
    day2 = common.day_str(1793529236000 - 2 * 86400_000)
    em, err, ps, _ = run(PROFILE_URL, pages(profile=st, notes=notes), logged_in=True, captions=False,
                         date_to=day2, date_from=day2)
    assert err is None
    assert [Path(p).name.split("_")[1] for s, p, _ in em.files if s == "ok"] == ["6ae715930000000025010002"] * 2
    assert len(ps.calls) == 1 + 1
    # incremental: notes 0-1 exist now (max_items run above) -> stop after 2 existing posts; v0.10: their pages
    # are not requested again (.og_notes.txt says which files they have, the files are on disk)
    em, err, ps, _ = run(PROFILE_URL, pages(profile=st, notes=notes), logged_in=True, captions=False,
                         stop_on_existing=2)
    assert err is None and "增量更新：连续 2 个作品都已下载过" in em.text()
    assert len(ps.calls) == 1 and not em.names() and len(em.names("skip")) == 4


def test_profile_rate_limit_half_way_keeps_files_and_marks_incomplete(run, og_tmp):
    st, notes = open_profile(3)
    notes["6ae715930000000025010001"] = CAPTCHA
    em, err, ps, _ = run(PROFILE_URL, pages(profile=st, notes=notes), logged_in=True, captions=False)
    assert err is None, err
    assert len(em.names()) == 2 and em.incomplete and "获取中断" in em.text("warn")
    assert (og_tmp / "xiaohongshu" / "呆猫八条" / common.INCOMPLETE_FILE).exists()
    # nothing downloaded yet when the first note is refused: the task fails (v0.11 G4: logged in, a captcha is a
    # human verification -> NeedVerifyError, the scheduler holds the platform; anonymous stays rate limited).  (A new
    # folder: v0.12 never asks again for a note it has complete on disk.)
    shutil.rmtree(og_tmp / "xiaohongshu")
    st, notes = open_profile(2)
    notes["6ae715930000000025010000"] = CAPTCHA
    em, err, _, _ = run(PROFILE_URL, pages(profile=st, notes=notes), logged_in=True, captions=False)
    assert isinstance(err, NeedVerifyError)
    # a server error half-way is handled the same way (files kept, listing marked incomplete)
    shutil.rmtree(og_tmp / "xiaohongshu", ignore_errors=True)
    st, notes = open_profile(3)
    notes["6ae715930000000025010002"] = Resp(502)
    em, err, ps, _ = run(PROFILE_URL, pages(profile=st, notes=notes), logged_in=True, captions=False)
    assert err is None and em.incomplete and "服务器错误" in em.text("warn")


def test_worker_routes_and_reports_need_login(monkeypatch, og_tmp):
    """Through core.worker: registry entry, 「识别为 小红书 · 主页」, the error event kind."""
    from cozone.core import worker

    ps = pages(profile=masked_profile())
    monkeypatch.setattr(XE, "make_session", lambda spec, headers=None: media() if headers else ps)
    monkeypatch.setattr(XE, "MIN_SLEEP", 0.0)
    events = []

    class Rec(Em):
        def error(self, msg, kind="", need_login=False, **k):
            events.append(("error", kind, need_login, msg))

        def done(self):
            events.append(("done",))

    em = Rec()
    spec = TaskSpec(url=PROFILE_URL, platform="xiaohongshu", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(sleep=0))
    worker.run_worker(spec, em)
    assert "识别为 小红书 · 主页 · 6537bf67000000000400a948" in em.text()
    assert events[0][:3] == ("error", "need_login", True) and events[-1] == ("done",)

# ====================================================================== v0.12: the hidden browser's page dies
class _Lister:
    """``XhsBrowser`` double: the first batch, then what ``list_next`` gives."""

    def __init__(self, first, rest=()):
        self.first, self.rest = first, list(rest)

    def list_begin(self, url, timeout=45):
        return self.first

    def list_next(self):
        from cozone.engines.xhs_browser import Batch

        return self.rest.pop(0) if self.rest else Batch(has_more=False, idle=True)

    def list_end(self):
        pass

    def close(self):
        pass


def _cards(rng) -> list:
    return [XE.X.Card(note_id=f"6ae71593000000002501{i:04x}", token=f"ABcard{i}=", type="normal",
                      time_ms=1793529236000 - i * 86400_000) for i in rng]


def test_a_crashed_page_ends_the_listing_as_an_interruption(run, og_tmp, monkeypatch):
    """The render process of the hidden page dies half-way (Batch(crashed=True), xhs_browser): the notes so far are
    kept and the listing is marked incomplete - never 「需要登录」 (v0.11: 「页面滚动没有加载出更多笔记」)."""
    from cozone.engines.dy_sign import BROWSER_CRASHED
    from cozone.engines.xhs_browser import Batch

    st, notes = open_profile(6)
    prof = XE.X.Profile(user_id=USER, nickname="呆猫八条", posted=6, has_more=True)
    lister = _Lister(Batch(profile=prof, cards=_cards(range(3)), has_more=True), [Batch(crashed=True, has_more=False)])
    monkeypatch.setattr(XE.XiaohongshuEngine, "_make_lister", lambda self: lister)
    errors = []
    monkeypatch.setattr(Em, "error", lambda self, msg, kind="", **k: errors.append(kind), raising=False)
    em, err, ps, _ = run(PROFILE_URL, pages(notes=notes), logged_in=True, captions=False)
    assert err is None, err
    assert len(em.names()) == 6 and em.incomplete == [BROWSER_CRASHED]
    assert em.text("warn") == f"{BROWSER_CRASHED}（已列出 3 篇 / 共 6 篇）" and errors == []
    marker = common.IncompleteMarker(og_tmp / "xiaohongshu" / "呆猫八条")
    assert marker.read()["reason"] == BROWSER_CRASHED and marker.forces_full_scan(logged_in=True)
    # dead before a single note: the task fails (transient: the scheduler retries), still no login problem
    lister = _Lister(Batch(crashed=True, has_more=False))
    monkeypatch.setattr(XE.XiaohongshuEngine, "_make_lister", lambda self: lister)
    em, err, _, _ = run(PROFILE_URL, pages(notes=notes), logged_in=True, captions=False)
    assert isinstance(err, XE.TransientError) and str(err) == BROWSER_CRASHED and errors == []


# ====================================================================== v0.12: rounds of a listing cut at one depth
def _browse(run, monkeypatch, notes, cards, rest, posted=6):
    """One logged-in profile run through a ``_Lister``: the first batch holds ``cards``, then ``rest``."""
    from cozone.engines.xhs_browser import Batch

    prof = XE.X.Profile(user_id=USER, nickname="呆猫八条", posted=posted, has_more=True)
    lister = _Lister(Batch(profile=prof, cards=_cards(cards), has_more=True), rest)
    monkeypatch.setattr(XE.XiaohongshuEngine, "_make_lister", lambda self: lister)
    em, err, ps, _ = run(PROFILE_URL, pages(notes=notes), logged_in=True, captions=False, stop_on_existing=2)
    return em, err, ps, lister


def test_the_time_cap_at_the_same_depth_rests_after_two_rounds(run, og_tmp, monkeypatch):
    """(reviewer) The whole-profile time cap ends the forced full scan at the same note twice, 7 hours apart: the
    notes on disk are not asked again (ledger), the depth is recorded and the folder rests - the next update is
    incremental and never scrolls.  The first, incremental download that hit the cap counts no round."""
    from cozone.engines.xhs_browser import Batch

    clock = [1_800_000_000.0]
    monkeypatch.setattr(common, "clock", lambda: clock[0])
    _, notes = open_profile(6)
    folder = og_tmp / "xiaohongshu" / "呆猫八条"
    for hours, forced in ((0, False), (7, True), (7, True)):
        clock[0] += hours * 3600
        em, err, ps, _ = _browse(run, monkeypatch, notes, range(3), [Batch(timed_out=True, has_more=False)])
        assert err is None and em.incomplete and "整页列表已运行" in em.text("warn")
        assert ("做一次完整扫描" in em.text("warn")) == forced
        if forced:
            assert [u for u in ps.urls() if "/user/profile/" not in u] == [], "no note page asked again"
    st = common.IncompleteMarker(folder).read()
    assert (st["depth"], st["listed"], st["stuck"]) == (3, 3, 2) and common._resting(st)
    assert "下次完整扫描" in em.text("warn")
    clock[0] += 8 * 3600
    em, err, ps, lister = _browse(run, monkeypatch, notes, range(3), [Batch(timed_out=True, has_more=False)])
    assert err is None and not em.incomplete and "每 7 天完整扫描一次" in em.text()
    assert lister.rest and ps.urls() == [], "the incremental stop came before any scroll or note page"
    assert common._resting(common.IncompleteMarker(folder).read())


def test_a_page_that_stops_loading_and_risk_control_half_way_count_rounds(run, og_tmp, monkeypatch):
    """(reviewer) The page stops giving notes (idle) and a note page refused by risk control half-way report how
    deep the listing got: two rounds at the same depth, 7 hours apart, make the folder rest."""
    from cozone.engines.xhs_browser import Batch

    clock = [1_800_000_000.0]
    monkeypatch.setattr(common, "clock", lambda: clock[0])
    _, notes = open_profile(4)
    folder = og_tmp / "xiaohongshu" / "呆猫八条"
    em, err, _, _ = _browse(run, monkeypatch, notes, range(3), [Batch(idle=True, has_more=False)], posted=10)
    assert err is None and em.incomplete and common.IncompleteMarker(folder).read()["depth"] is None
    clock[0] += 7 * 3600
    em, err, _, _ = _browse(run, monkeypatch, notes, range(3), [Batch(idle=True, has_more=False)], posted=10)
    st = common.IncompleteMarker(folder).read()
    assert err is None and (st["depth"], st["stuck"]) == (3, 1) and not common._resting(st)
    clock[0] += 7 * 3600
    notes["6ae715930000000025010003"] = RISK                        # risk control at the same place
    em, err, _, _ = _browse(run, monkeypatch, notes, range(4), [], posted=10)
    st = common.IncompleteMarker(folder).read()
    assert err is None and "获取中断" in em.text("warn") and "下次完整扫描" in em.text("warn")
    assert (st["depth"], st["stuck"]) == (3, 2) and common._resting(st)
