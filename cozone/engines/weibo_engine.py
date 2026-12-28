"""Weibo engine (native, no gallery-dl).

What works anonymously (tested 2026-10) after the Sina "visitor" cookie flow
(passport.weibo.com/visitor/genvisitor2 -> visitor?a=crossdomain, gives SUB/SUBP):
  * weibo.com/ajax/statuses/show?id=<mid|mblogid>   single post (full pic list)
  * weibo.com/ajax/profile/info?uid=|screen_name=|custom=   user lookup
  * weibo.com/ajax/profile/getWaterFallContent?uid=&cursor=  all video / mixed posts
  * weibo.com/ajax/profile/getImageWall?uid=&sinceid=        all pictures (pid+mid)
  * weibo.com/tv/api/component                              /tv/show/<oid> pages
Needs a logged-in cookie: statuses/mymblog (full timeline incl. text-only and
reposts), m.weibo.cn container API (returns ok=-100 for visitors).

Anonymous profile = merge(video waterfall, image wall) ordered by mid (newest
first); image-wall posts are expanded with statuses/show. With cookies the full
mymblog timeline is used (falls back to the anonymous path if it is refused).

Filenames: {YYYYMMDD}_{mid}_{n}.{ext}; reposts get "_rt", Live Photo motion
part "{n}_live". Dates are Beijing time (as shown on Weibo).
Captions (options.captions): {YYYYMMDD}_{mid}[_rt].txt with text_raw (long posts
are expanded via statuses/show), author, date and link; reposts also carry the
original's author + text ("转发自").
Date filter (options.date_from / date_to): applied to profile listings only.

Visitor identity (v0.9): an anonymous task starts with the SUB / SUBP a previous task got
(core/visitor.py, loaded by ``make_session``) and skips the genvisitor2 handshake; only when Weibo
refuses it (redirect to passport.weibo.com / ``ok == -100``) is it dropped (``visitor.forget``) and the
handshake done once.  A stored visitor SUB is never mistaken for a login (``logged_in`` needs the
user's own cookies).
Incremental speed (v0.9): ``<folder>/.og_posts.txt`` caches the media plan (file names) of every post the
image wall contributed (those need one ``statuses/show`` each).  An image-wall post whose recorded files all exist
counts for the streak without that request; a missing file, a newly wanted media kind, a missing caption or an
unknown post still goes through ``statuses/show``.  v0.12: full scans use the cache too (a post deleted from the
library counts as there); ``OG_WEIBO_REFETCH=1`` restores v0.11 (full scans ask every image-wall post again).
``statuses/show`` calls are spaced *before* the next call, so the post that completes the streak is never followed
by a wait.

v0.11: a network error / unexpected API data in the middle of a listing goes through ``listing_interrupted``
(files kept, task incomplete) instead of failing the task.  When one of the two anonymous sources (video
waterfall / image wall) already fails on its first page, the other one is listed alone and the listing is
marked incomplete (both failing, or a rate limit, = the task fails as before).  When the logged-in timeline
(mymblog) is refused and the anonymous path takes over, a ``need_login`` error event says the Cookie has expired.
v0.12: a rate limit half-way reports how deep the listing got (rounds, common.finish_listing; a post whose files
failed in an earlier run counts as one that was there, ``common.failed_before``); a network that is down / a full
disk ends the task as this machine's problem (never a gap, never "one source failed").
"""
from __future__ import annotations

import heapq
import html as htmlmod
import json
import os
import random
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import parse_qs, unquote, urlparse

from ..core import visitor
from .base import (Engine, MediaDownloader, add_media, caption_exists, date_check, ext_from_url, file_exists,
                   height_cap, is_dry_run, make_session, note_quality, pick_quality, report_planned, safe_name,
                   user_dir, write_caption)
from .common import (LISTING_ERRORS, DateGate, ListDepth, NeedLogin, PermanentError, RateLimitedError, TransientError,
                     as_engine_error, day_str, failed_before, finish_listing, guard, listing_interrupted, local_error,
                     make_streak)

ROOT = "https://weibo.com"
API_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "X-Requested-With": "XMLHttpRequest",
}
FILE_HEADERS = {"Referer": "https://weibo.com/"}
B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
DEFAULT_SLEEP = 1.0  # Weibo throttles quickly; be polite by default
# HTTP statuses Weibo answers with when it throttles anonymous / visitor sessions
RATE_STATUSES = {403, 414, 418, 429, 432}
# video qualities (the ``p`` number used by the quality cap) of the keys without a playback list, best
# first: the legacy media_info keys of weibo.com and the ``urls`` dict of m.weibo.cn
LEGACY_QUALITIES = (("mp4_1080p_mp4", 1080), ("mp4_720p_mp4", 720), ("hevc_mp4_720p", 720), ("mp4_hd_url", 480),
                    ("stream_url_hd", 480), ("mp4_sd_url", 360), ("stream_url", 360))
MOBILE_QUALITIES = (("mp4_1080p_mp4", 1080), ("mp4_720p_mp4", 720), ("mp4_hd_mp4", 480), ("mp4_ld_mp4", 360))
PLAN_FILE = ".og_posts.txt"   # media plans of image-wall posts (see the module docstring)
_PLAN_STEM = re.compile(r"\d{8}_[0-9A-Za-z]+(?:_rt)?")
_PLAN_NAME = re.compile(r"[iv]\d{1,3}(?:_live)?\.[A-Za-z0-9]{2,5}")
SHOW_GAP = 0.5                # seconds between two statuses/show calls of a listing


def close_quietly(obj) -> None:
    fn = getattr(obj, "close", None)
    if callable(fn):
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass


def _user_cookies(spec) -> bool:
    """Whether the task sends the user's own cookies (``base.make_session``'s rule: a cookies file that
    exists or a browser to read them from).  Without them the session holds at most a visitor identity."""
    c = spec.cookies or {}
    return bool((c.get("file") and os.path.exists(c["file"])) or c.get("browser"))


def _refetch() -> bool:
    """``OG_WEIBO_REFETCH=1`` (diagnostics): full scans ask statuses/show for every image-wall post, as v0.11 did."""
    return os.environ.get("OG_WEIBO_REFETCH", "").strip().lower() in ("1", "true", "yes", "on")


class _Plans:
    """``<folder>/.og_posts.txt``: one line per image-wall post, ``<mid> <stem> <kind+name> ...`` (kind ``i`` =
    image, ``v`` = video / Live Photo part; the file is ``<stem>_<name>``), e.g.
    ``5360812206327600 20261102_5360812206327600 i1.jpg i2.jpg v2_live.mov``.  Append-only, the last line
    of a mid wins; unreadable lines are ignored.  It only records what ``_queue`` laid out -- whether a
    post is complete is always decided from the files on disk (:meth:`complete`)."""

    def __init__(self, folder):
        self.folder = Path(folder) if folder is not None else None
        self.data: dict[str, tuple[str, list[str]]] = {}
        self._loaded = False

    def _load(self) -> None:
        if self._loaded or self.folder is None:
            return
        self._loaded = True
        try:
            text = (self.folder / PLAN_FILE).read_text("utf-8", errors="replace")
        except OSError:
            return
        for line in text.splitlines():
            parts = line.split()
            # strict shapes only: a hand-edited line can never point outside the folder
            if (len(parts) >= 2 and parts[0].isdigit() and _PLAN_STEM.fullmatch(parts[1])
                    and all(_PLAN_NAME.fullmatch(p) for p in parts[2:])):
                self.data[parts[0]] = (parts[1], parts[2:])

    def add(self, mid: str, stem: str, names: list[str]) -> None:
        self._load()
        if self.folder is None or self.data.get(mid) == (stem, names):
            return
        if not (mid.isdigit() and _PLAN_STEM.fullmatch(stem) and all(_PLAN_NAME.fullmatch(n) for n in names)):
            return
        self.data[mid] = (stem, list(names))
        try:
            with open(self.folder / PLAN_FILE, "a", encoding="utf-8") as f:
                f.write(" ".join([mid, stem, *names]) + "\n")
        except OSError:
            pass

    def complete(self, mid: str, images: bool, videos: bool, captions: bool) -> Optional[list[Path]]:
        """The wanted files of ``mid``'s recorded plan when every one of them exists (and its caption, when
        captions are on and the post has wanted files); None when unknown or anything is missing.  A post the
        user deleted from the library counts as complete, caption included (``file_exists`` / ``caption_exists``):
        no ``statuses/show`` request for it."""
        self._load()
        rec = self.data.get(mid)
        if rec is None or self.folder is None:
            return None
        stem, names = rec
        wanted = []
        for code in names:
            if (code[0] == "v" and videos) or (code[0] == "i" and images):
                p = self.folder / f"{stem}_{code[1:]}"
                if not file_exists(p):
                    return None
                wanted.append(p)
        if captions and wanted and not caption_exists(self.folder / f"{stem}.txt"):
            return None
        return wanted


def mblogid_to_mid(code: str) -> str:
    """Base62 mblogid (e.g. 'RpaXyi74t') -> numeric mid ('5360003324317089')."""
    if code.isdigit():
        return code
    parts, i = [], len(code)
    while i > 0:
        chunk = code[max(0, i - 4):i]
        n = 0
        for ch in chunk:
            n = n * 62 + B62.index(ch)
        parts.append(n)
        i -= 4
    parts.reverse()
    return str(parts[0]) + "".join(f"{p:07d}" for p in parts[1:])


def _ymd(status: dict) -> str:
    """Asia/Shanghai day of a status (``created_at`` carries +0800; the mid encodes the time)."""
    try:
        return day_str(datetime.strptime(status["created_at"], "%a %b %d %H:%M:%S %z %Y"))
    except Exception:
        try:  # mid encodes the unix time
            ts = (int(status.get("mid") or status.get("id")) >> 22) + 515483463
            return day_str(ts)
        except Exception:
            return "00000000"


def _https(url: str) -> str:
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http:"):
        return "https:" + url[5:]
    return url


def _plain_text(st: dict) -> str:
    """Post text without HTML: text_raw when present, else ``text`` stripped of tags."""
    lt = (st.get("longText") or {}).get("longTextContent")  # m.weibo.cn shape
    if lt:
        return str(lt).strip()
    raw = st.get("text_raw")
    if raw:
        return str(raw).strip()
    t = str(st.get("text") or "")
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I)
    t = re.sub(r'<img[^>]*\balt="([^"]*)"[^>]*>', r"\1", t)
    t = re.sub(r"<[^>]+>", "", t)
    return htmlmod.unescape(t).strip()


class WeiboEngine(Engine):
    name = "weibo"

    # ------------------------------------------------------------ plumbing
    def run(self, spec, em):
        self.spec, self.em = spec, em
        self.sleep = spec.options.sleep or DEFAULT_SLEEP
        self.s = make_session(spec, API_HEADERS)
        try:
            # a SUB the session got from the visitor store (anonymous task) is a visitor, not a login
            self.anonymous = not _user_cookies(spec)
            self.logged_in = not self.anonymous and any(c.name == "SUB" and "weibo" in c.domain for c in self.s.cookies)
            if not self.logged_in:
                self._visitor()

            u = urlparse(spec.url if "://" in spec.url else "https://" + spec.url)
            parts = [p for p in u.path.split("/") if p]
            q = parse_qs(u.query)
            kind = spec.kind
            if kind == "single":
                if (u.hostname or "").lower() == "video.weibo.com" and q.get("fid"):
                    parts = ["tv", q["fid"][0]]       # video.weibo.com/show?fid=1034:xxx == /tv/show/1034:xxx
                return self._single(parts)
            return self._profile(parts, u)
        finally:
            close_quietly(self.s)

    def _has_visitor(self) -> bool:
        names = {c.name for c in self.s.cookies if "weibo" in (c.domain or "")}
        return {"SUB", "SUBP"} <= names

    def _visitor(self, force: bool = False) -> None:
        """Sina Visitor System: obtain anonymous SUB/SUBP cookies.  A session that already has them (the
        visitor identity of an earlier task, core/visitor.py) keeps them; ``force`` = Weibo refused the
        current ones: they are dropped (and, for an anonymous task, forgotten) before a new handshake."""
        if not force and self._has_visitor():
            self.em.log("沿用之前的微博访客身份（无需登录）", "debug")
            return
        if force:
            if getattr(self, "anonymous", False):
                visitor.forget("weibo", self.s)
            for c in [c for c in self.s.cookies if c.name in ("SUB", "SUBP") and "weibo" in (c.domain or "")]:
                try:
                    self.s.cookies.clear(c.domain, c.path, c.name)
                except KeyError:
                    pass
        try:
            r = self.s.post("https://passport.weibo.com/visitor/genvisitor2", timeout=self.spec.options.timeout,
                            data={"cb": "visitor_gray_callback", "tid": "", "from": "weibo",
                                  "webdriver": "false", "return_url": ROOT + "/"},
                            headers={"Referer": "https://passport.weibo.com/visitor/visitor"})
            data = json.loads(r.text[r.text.index("(") + 1:r.text.rindex(")")])["data"]
            self.s.get("https://passport.weibo.com/visitor/visitor", allow_redirects=False,
                       timeout=self.spec.options.timeout,
                       params={"a": "crossdomain", "t": data.get("tid") or "", "sp": data["subp"],
                               "s": data["sub"], "from": "weibo", "_rand": random.random()})
            self.em.log("已获取微博访客身份（无需登录）", "debug")
        except Exception as e:  # noqa: BLE001
            self.em.warn(f"获取微博访客 Cookie 失败: {type(e).__name__}: {e}")

    def _api(self, path: str, params: dict, referer: str = ROOT + "/", retry: bool = True) -> dict:
        """GET weibo.com/ajax/<path>. Returns the JSON dict (``_status`` = HTTP status added).

        Raises ``RateLimitedError`` when Weibo throttles (HTTP 403/414/418/429/432, or
        ``ok != 1`` with a "频繁" message) so a listing is never silently truncated."""
        r = self.s.get(ROOT + "/ajax/" + path, params=params, timeout=self.spec.options.timeout,
                       headers={"Referer": referer})
        if "passport.weibo.com" in (r.url or "") and retry:
            # the visitor identity was refused (expired / unknown): a new one, then this request once more
            self.em.log("微博要求重新获取访客身份", "debug")
            self._visitor(force=True)
            return self._api(path, params, referer, False)
        if r.status_code in RATE_STATUSES:
            raise RateLimitedError(f"微博接口 {path} 返回 HTTP {r.status_code}（请求过于频繁 / 风控），请稍后再试")
        try:
            d = r.json()
        except ValueError:
            d = {"ok": 0, "message": f"HTTP {r.status_code}"}
        if not isinstance(d, dict):
            d = {"ok": 0, "message": "非预期的响应", "data": d}
        if d.get("ok") == -100 and retry:
            self.em.log("微博要求重新获取访客身份", "debug")
            self._visitor(force=True)
            return self._api(path, params, referer, False)
        msg = str(d.get("message") or d.get("msg") or "")
        if d.get("ok") != 1 and re.search(r"频繁|limit|too many|稍后", msg, re.I):
            raise RateLimitedError(f"微博接口 {path}: {msg}（请求过于频繁），请稍后再试")
        d.setdefault("_status", r.status_code)
        return d

    def _ok(self, d: dict, what: str) -> dict:
        """``_api`` result of a listing call: ok -> its data, otherwise raise (an interrupted
        listing must be visible, never a silently shorter profile)."""
        if d.get("ok") == 1:
            return d.get("data") or {}
        msg = d.get("message") or d.get("msg") or f"HTTP {d.get('_status')}"
        raise TransientError(f"微博{what}接口失败: {msg}")

    def _show(self, ident: str) -> Optional[dict]:
        """One status, or None when Weibo does not hand it out (deleted / restricted).
        A rate limit propagates as ``RateLimitedError``."""
        d = self._api("statuses/show", {"id": ident, "isGetLongText": "true"})
        if d.get("ok") == 1 and (d.get("idstr") or d.get("id")):
            return d
        self.em.log(f"statuses/show {ident}: {d.get('message') or d.get('msg') or d.get('_status')}", "debug")
        return None

    def _show_mobile(self, ident: str) -> Optional[dict]:
        """m.weibo.cn fallback; converted to the weibo.com shape we use."""
        r = self.s.get("https://m.weibo.cn/statuses/show", params={"id": ident},
                       timeout=self.spec.options.timeout,
                       headers={"Referer": f"https://m.weibo.cn/detail/{ident}", "MWeibo-Pwa": "1"})
        try:
            d = r.json()
        except ValueError:
            return None
        if d.get("ok") != 1:
            return None
        st = d["data"]
        pic_ids, pic_infos = [], {}
        for p in st.get("pics") or []:
            pid = p.get("pid")
            info = {"largest": {"url": (p.get("large") or {}).get("url") or p.get("url")}, "type": "pic"}
            if p.get("videoSrc"):
                info.update(type="livephoto", video=p["videoSrc"])
            pic_ids.append(pid)
            pic_infos[pid] = info
        st["pic_ids"], st["pic_infos"] = pic_ids, pic_infos
        pi = st.get("page_info") or {}
        if pi.get("type") == "video" and pi.get("urls"):
            urls = pi["urls"]
            # every quality of the urls dict as a playback entry, so the quality cap can choose
            playback = [{"play_info": {"url": urls[k], "mime": "video/mp4"}, "meta": {"quality_index": q}}
                        for k, q in MOBILE_QUALITIES if urls.get(k)]
            best = next((urls[k] for k, _ in MOBILE_QUALITIES if urls.get(k)), None)
            st["page_info"] = {"object_type": "video",
                               "media_info": {"stream_url_hd": best, "playback_list": playback}}
        st["idstr"] = str(st.get("id"))
        return st

    # ------------------------------------------------------------ media
    @staticmethod
    def _video_choice(mi: dict, max_height: int = 0) -> Optional[dict]:
        """-> {"url", "q", "best_q", "size"} of the mp4 to download, or None (live / no address).

        ``playback_list`` carries every quality with ``quality_index`` (1080 / 720 / 480 ...) and
        ``play_info.size``: the best one, or with ``max_height`` the best not above the cap, else the
        smallest (``base.pick_quality``).  Without a playback list the legacy keys are used, best first
        (their quality comes from the key name: ``mp4_720p_mp4`` -> 720, ``mp4_hd_url`` -> 480 ...)."""
        if not mi or mi.get("live_status") == 1:
            return None
        cands = []
        for pb in mi.get("playback_list") or []:
            info = pb.get("play_info") or {}
            url = info.get("url") or ""
            q = (pb.get("meta") or {}).get("quality_index")
            if not url or q is None or ".m3u8" in url:
                continue
            if ".mp4" not in url.split("?")[0] and "mp4" not in (info.get("mime") or ""):
                continue
            try:
                size = int(info.get("size") or 0) or None
            except (TypeError, ValueError):
                size = None
            cands.append({"url": url, "q": int(q or 0), "size": size, "order": -len(cands)})
        if not cands:
            for k, q in LEGACY_QUALITIES:
                if mi.get(k) and ".m3u8" not in mi[k]:
                    cands.append({"url": mi[k], "q": q, "size": None, "order": -len(cands)})
        # equal quality: the earlier entry (the platform's own preference) wins
        chosen, best = pick_quality(cands, max_height, rank=lambda c: c["order"])
        if chosen is None:
            return None
        return {"url": _https(chosen["url"]), "q": chosen["q"], "best_q": best["q"], "size": chosen["size"]}

    @classmethod
    def _best_video(cls, mi: dict, max_height: int = 0) -> Optional[str]:
        ch = cls._video_choice(mi, max_height)
        return ch["url"] if ch else None

    def _video(self, mi: dict) -> Optional[str]:
        """The video URL under the task's quality cap; remembers its known size for the size cap and
        logs 「画质上限 …」 once per task."""
        spec = getattr(self, "spec", None)
        cap = height_cap(spec) if spec is not None else 0
        ch = self._video_choice(mi, cap)
        if not ch:
            return None
        note_quality(getattr(self, "em", None), cap, ch["q"], ch["best_q"])
        if ch["size"]:
            self.__dict__.setdefault("_sizes", {})[ch["url"]] = ch["size"]
        return ch["url"]

    def _media(self, st: dict) -> list[tuple[str, str, str]]:
        """status -> [(kind, url, suffix)] in display order; suffix "" or "_live"."""
        out: list[tuple[str, str, str]] = []
        mix = (st.get("mix_media_info") or {}).get("items")
        if mix:
            for it in mix:
                data = it.get("data") or {}
                if it.get("type") == "video":
                    v = self._video(data.get("media_info") or {})
                    if v:
                        out.append(("video", v, ""))
                elif it.get("type") == "pic":
                    url = (data.get("largest") or data.get("mw2000") or data.get("original") or {}).get("url")
                    if url:
                        out.append(("image", _https(url), ""))
                        if data.get("type") == "livephoto" and data.get("video"):
                            out.append(("video", _https(data["video"]), "_live"))
            return out
        infos = st.get("pic_infos") or {}
        for pid in st.get("pic_ids") or []:
            p = infos.get(pid) or {}
            url = (p.get("largest") or p.get("mw2000") or p.get("original") or p.get("large") or {}).get("url")
            if not url:
                url = f"https://wx1.sinaimg.cn/large/{pid}.jpg"
            out.append(("image", _https(url), ""))
            if p.get("type") == "livephoto" and p.get("video"):
                out.append(("video", _https(p["video"]), "_live"))
        pi = st.get("page_info") or {}
        if pi.get("media_info") and (pi.get("object_type") in (None, "video") or pi.get("type") in ("video", "11", "5")):
            v = self._video(pi["media_info"])
            if v:
                out.append(("video", v, ""))
        return out

    def _post_files(self, st: dict) -> tuple[list, bool, dict]:
        """Return (media, is_repost, status). Reposts download the original's media.
        The returned status is the refreshed one when the list entry was truncated."""
        rt = st.get("retweeted_status")
        if rt:
            media = self._media(rt)
            # the repost wrapper can carry the original's video card
            if not any(k == "video" for k, _, _ in media):
                media += [m for m in self._media({"page_info": st.get("page_info")}) if m[0] == "video"]
            return media, True, st
        pic_num = st.get("pic_num") or 0
        if pic_num > len(st.get("pic_ids") or []) and not st.get("mix_media_info"):
            full = self._show(st.get("idstr") or str(st.get("id")))  # >9 pictures are truncated in lists
            if full:
                st = full
        return self._media(st), bool(st.get("ori_mid")), st

    def _queue(self, dl: MediaDownloader, folder, st: dict) -> tuple[int, int]:
        """-> (files queued, files that already existed)"""
        o = self.spec.options
        known = st.get("_og_known")
        if known is not None:
            # an image-wall post whose recorded files all exist (_Plans.complete): reported exactly like
            # MediaDownloader reports existing files, without asking statuses/show again
            for p in known:
                self.em.add_total(1)
                if is_dry_run(self.spec):
                    report_planned(self.em, p, True)
                else:
                    self.em.file("skip", str(p), "已存在")
            return len(known), len(known)
        wall = bool(st.get("_og_wall"))
        media, is_rt, st = self._post_files(st)
        mid = safe_name(str(st.get("idstr") or st.get("mid") or st.get("id")), 40)
        day = _ymd(st)
        base = f"{day}_{mid}" + ("_rt" if is_rt else "")
        entries = []                                  # (kind, url, "<n>[_live].<ext>") in display order
        n = 0
        for kind, url, suffix in media:
            if suffix != "_live":
                n += 1
            ext = ext_from_url(url, ".mp4" if kind == "video" else ".jpg")
            if suffix == "_live" and ext == ".jpg":
                ext = ".mov"
            entries.append((kind, url, f"{n}{suffix}{ext}"))
        plans = self.__dict__.get("_plans")
        if wall and entries and plans is not None and not is_dry_run(self.spec):
            # a post without media is never recorded: it is asked again next time (it may have been refused)
            plans.add(mid, base, [("v" if kind == "video" else "i") + name for kind, _, name in entries])
        if not media:
            return 0, 0
        queued = existing = 0
        for kind, url, name in entries:
            if kind == "image" and not o.images or kind == "video" and not o.videos:
                continue
            existing += int(add_media(dl, url, folder / f"{base}_{name}", FILE_HEADERS,
                                      self.__dict__.get("_sizes", {}).get(url)))
            queued += 1
        if queued and o.captions:
            self._caption(folder, base, st, day, mid)
        return queued, existing

    # ------------------------------------------------------------ captions
    def _full_text(self, st: dict) -> str:
        """Plain text of a status; truncated long posts ("...展开") are re-fetched."""
        text = _plain_text(st)
        if st.get("isLongText") and not (st.get("longText") or {}).get("longTextContent"):
            ident = st.get("mblogid") or st.get("idstr") or st.get("mid") or str(st.get("id") or "")
            full = self._show(ident) if ident else None
            if full:
                t = _plain_text(full)
                if len(t) > len(text):
                    text = t
        return text

    def _caption(self, folder, stem: str, st: dict, day: str, mid: str) -> None:
        try:
            user = st.get("user") or {}
            uid = str(user.get("idstr") or user.get("id") or "")
            mblogid = st.get("mblogid") or mid
            url = f"{ROOT}/{uid}/{mblogid}" if uid else f"{ROOT}/detail/{mid}"
            extra = {}
            rt = st.get("retweeted_status")
            if rt:
                ru = (rt.get("user") or {}).get("screen_name") or ""
                rtext = self._full_text(rt)
                extra["转发自"] = (f"@{ru}: " if ru else "") + rtext
            write_caption(folder, stem, platform="微博", author=user.get("screen_name") or uid or "weibo",
                          date=day, url=url, text=self._full_text(st), extra=extra)
        except Exception as e:  # noqa: BLE001  (captions must never break a download)
            self.em.log(f"写入文案失败 {stem}: {type(e).__name__}: {e}", "debug")

    # ------------------------------------------------------------ single
    def _single(self, parts: list[str]):
        em = self.em
        ident = parts[-1] if parts else ""
        if parts and parts[0] == "tv":  # weibo.com/tv/show/1034:xxxx
            ident = self._tv_to_mid(unquote(ident)) or ident
        ident = ident.split("?")[0]
        st = self._show(ident)
        if st is None:
            mid = mblogid_to_mid(ident) if re.fullmatch(r"[0-9A-Za-z]+", ident) else ident
            st = self._show(mid) if mid != ident else None
            if st is None:
                try:
                    st = self._show_mobile(mid)
                    if st:
                        em.log("来源: m.weibo.cn statuses/show")
                except Exception as e:  # noqa: BLE001
                    em.log(f"m.weibo.cn: {e}", "debug")
        if st is None:
            if self.logged_in:
                raise PermanentError(f"无法获取微博 {ident}（可能已删除或仅粉丝可见）")
            raise NeedLogin("无法匿名获取这条微博（可能仅粉丝/好友可见、已删除或需要登录），请导入微博 Cookie 后重试。")
        u = st.get("user") or {}
        user = u.get("screen_name") or str(u.get("id") or "weibo")
        dl = MediaDownloader(self.spec, em, self.s)
        try:
            try:
                n, _ = self._queue(dl, user_dir(self.spec, user, account=str(u.get("idstr") or u.get("id") or "")), st)
            finally:
                dl.wait()
        finally:
            close_quietly(dl)
        if n == 0:
            em.warn("这条微博没有可下载的图片或视频")

    def _tv_to_mid(self, oid: str) -> Optional[str]:
        try:
            r = self.s.post(ROOT + "/tv/api/component", params={"page": f"/tv/show/{oid}"},
                            data={"data": json.dumps({"Component_Play_Playinfo": {"oid": oid}})},
                            headers={"Referer": f"{ROOT}/tv/show/{oid}", "Origin": ROOT},
                            timeout=self.spec.options.timeout)
            mid = r.json()["data"]["Component_Play_Playinfo"].get("mid")
            return str(mid) if mid else None
        except Exception as e:  # noqa: BLE001
            self.em.log(f"tv component: {e}", "debug")
            return None

    # ------------------------------------------------------------ profile
    def _resolve_user(self, parts: list[str]) -> dict:
        key = parts[0] if parts else ""
        ident = unquote(parts[1] if key in ("u", "n", "profile", "p") and len(parts) > 1 else key)
        if key == "p" and ident.isdigit() and len(ident) > 10:
            ident = ident[6:]        # weibo.com/p/<6-digit page type + uid>/home
        tries = []
        if key == "n":
            tries.append({"screen_name": ident})
        elif ident.isdigit():
            tries.append({"uid": ident})
        else:
            tries += [{"custom": ident}, {"screen_name": ident}]
        for p in tries:
            d = self._api("profile/info", p)
            user = ((d.get("data") or {}).get("user")) if d.get("ok") == 1 else None
            if user and user.get("idstr"):
                return user
        if ident.isdigit():
            return {"idstr": ident, "screen_name": ident}
        raise PermanentError(f"找不到微博用户: {ident}")

    def _profile(self, parts: list[str], u):
        em, o = self.em, self.spec.options
        user = self._resolve_user(parts)
        uid, name = user["idstr"], user.get("screen_name") or user["idstr"]
        em.log(f"微博用户: {name} (uid {uid})" + (f"，共 {user['statuses_count']} 条微博" if user.get("statuses_count") else ""))
        folder = user_dir(self.spec, name, account=uid)
        dl = MediaDownloader(self.spec, em, self.s)
        try:
            posts = seen = 0
            self._dated = 0   # posts _iter_anonymous dropped by date without fetching them
            gate = DateGate(o, em)
            streak = make_streak(self.spec, em, folder)
            # media plans of image-wall posts (v0.12: full scans trust them too, OG_WEIBO_REFETCH=1 = v0.11)
            self._plans = _Plans(folder)
            self._use_plans = streak.limit > 0 or not _refetch()
            self._source_errors: list[tuple[str, Exception]] = []   # anonymous sources that failed on page 1
            depth = ListDepth()                                       # v0.12: how deep the listing got (rounds)
            complete = False
            try:
                source = None
                if self.logged_in:
                    self._mymblog_refused = ""
                    source = self._iter_mymblog(uid)
                    first = next(source, None)
                    if first is None:
                        em.warn("使用 Cookie 读取完整时间线失败（Cookie 可能已失效），改用免登录方式")
                        if self._mymblog_refused:
                            # contract ④: tell the user the Cookie is no good (the anonymous listing decides the rest)
                            em.error(f"微博 Cookie 可能已失效（完整时间线被拒绝：{self._mymblog_refused}），"
                                     "已改用免登录方式；请重新导出微博的 Cookie", kind="need_login")
                        source = None
                        for c in list(self.s.cookies):  # drop stale login cookies, become a visitor
                            if "weibo" in (c.domain or ""):
                                self.s.cookies.clear(c.domain, c.path, c.name)
                        self._visitor()
                    else:
                        em.log("来源: 完整时间线 statuses/mymblog（已登录，包含转发）")
                        source = _chain([first], source)
                if source is None:
                    em.log("来源: 免登录（视频瀑布流 + 图片墙；仅原创的图片/视频微博）")
                    source = self._iter_anonymous(uid)
                gate.announce()
                try:
                    for st in source:
                        seen += 1
                        mid = st.get("idstr") or st.get("mid") or st.get("id")
                        dc = gate.check(_ymd(st), ident=str(mid))
                        if dc == 1:
                            depth.post(None)
                            continue
                        if dc == -1:
                            break
                        n_files = n_existing = 0
                        with guard(em, mid):
                            n_files, n_existing = self._queue(dl, folder, st)
                        # (v0.12: a post whose files failed in an earlier run is an old one, no new one on top: rounds)
                        failed = n_existing < n_files and failed_before(em, folder, mid)
                        depth.post(ListDepth.had(n_files, n_existing, failed))
                        if n_files:
                            posts += 1
                            if o.max_items and posts >= o.max_items:
                                break
                        if streak.update(n_files, n_existing):
                            break
                    else:
                        complete = True
                except LISTING_ERRORS as e:
                    # the listing generator (waterfall / image wall / statuses/show) hit a rate limit, an API
                    # failure or a network error: nothing yet -> raise; otherwise keep what we have, mark incomplete
                    dl.wait()
                    # v0.12: a rate limit cuts the listing at this depth (a round, common.finish_listing)
                    cut = depth if isinstance(e, RateLimitedError) else None
                    listing_interrupted(em, folder, e, posts, f"{name} 的微博列表", depth=cut)
                else:
                    if self._source_errors:
                        dl.wait()
                        self._one_source_failed(folder, posts or dl.added)
                    else:
                        # 最多 N 条 / a date range looked at part of the timeline only: the folder's marker stays
                        limited = bool(gate.skipped or self._dated or (o.max_items and posts >= o.max_items))
                        finish_listing(em, folder, complete=True, partial=limited)
            finally:
                dl.wait()
            skipped = gate.skipped + self._dated
            if skipped:
                em.log(f"日期筛选跳过了 {skipped} 条不在范围内的微博")
            if not complete and (gate.stopped or streak.stopped or (o.max_items and posts >= o.max_items)):
                complete = True  # a deliberate stop is a complete listing
            if posts == 0 and dl.added == 0:
                if skipped or (seen and (o.date_from or o.date_to)):
                    em.warn("没有符合日期范围的图片/视频微博")
                    return
                if self.logged_in:
                    em.warn("没有找到可下载的图片或视频")
                    return
                raise NeedLogin("未登录状态下没有获取到该用户的任何图片/视频（可能设置了仅粉丝可见或需要登录），"
                                "请导入微博 Cookie 后重试。")
        finally:
            close_quietly(dl)

    def _one_source_failed(self, folder, got) -> None:
        """One anonymous source failed on its first page and the other one was listed alone: the listing is
        incomplete.  Both failed, or nothing came from the other one -> the first error ends the task."""
        what, err = self._source_errors[0]
        local = local_error(err)                   # v0.12: this machine's problem is no gap of the listing
        if local is not None:
            raise local
        if len(self._source_errors) > 1 or not got:
            raise as_engine_error(err)
        self.em.warn(f"微博{what}第一页获取失败（{err}），本次只按另一个来源下载，列表不完整：下次运行将完整扫描以补齐")
        finish_listing(self.em, folder, complete=False, reason=f"{what}: {err}")

    def _first_page_tolerant(self, it: Iterator, what: str) -> Iterator:
        """``it`` (one anonymous source); an error before its first item is recorded instead of ending the whole
        listing, so the other source still gets listed (``_one_source_failed`` decides afterwards).  A rate limit
        still ends the task at once: the other endpoint would only add requests the platform is refusing.  v0.12:
        so does this machine's problem (a network that is down, a full disk: ``common.local_error``)."""
        try:
            first = next(it)
        except StopIteration:
            return
        except RateLimitedError:
            raise
        except LISTING_ERRORS as e:
            local = local_error(e)
            if local is not None:
                raise local from e
            self.__dict__.setdefault("_source_errors", []).append((what, e))
            self.em.log(f"{what}第一页获取失败：{type(e).__name__}: {e}", "debug")
            return
        yield first
        yield from it

    def _iter_mymblog(self, uid: str) -> Iterator[dict]:
        page, since_id = 1, None
        ref = f"{ROOT}/u/{uid}"
        while True:
            params = {"uid": uid, "page": page, "feature": 0}
            if since_id:
                params["since_id"] = since_id
            d = self._api("statuses/mymblog", params, ref)
            if d.get("ok") != 1:
                if page == 1:
                    self.em.log(f"mymblog: {d.get('message') or d.get('_status')}", "debug")
                    self._mymblog_refused = str(d.get("message") or d.get("msg") or f"HTTP {d.get('_status')}")
                    return      # the caller falls back to the anonymous listing
                self._ok(d, "完整时间线")
            data = d.get("data") or {}
            lst = data.get("list") or []
            if not lst:
                return
            yield from lst
            since_id = data.get("since_id")
            page += 1
            time.sleep(self.sleep)

    def _iter_waterfall(self, uid: str) -> Iterator[tuple[int, int, dict]]:
        cursor, ref = None, f"{ROOT}/u/{uid}?tabtype=newVideo"
        while True:
            params = {"uid": uid}
            if cursor:
                params["cursor"] = cursor
            data = self._ok(self._api("profile/getWaterFallContent", params, ref), "视频瀑布流")
            lst = data.get("list") or []
            for st in lst:
                raw = st.get("mid") or st.get("id") or st.get("idstr")
                if not raw or not str(raw).isdigit():
                    continue            # ad / live card without a status id
                yield (-int(raw), 0, st)
            cursor = data.get("next_cursor")
            if not lst or not cursor or str(cursor) in ("-1", "0"):
                return
            time.sleep(self.sleep)

    def _iter_imagewall(self, uid: str) -> Iterator[tuple[int, int, Optional[dict]]]:
        since, ref, seen = "0", f"{ROOT}/u/{uid}?tabtype=album", set()
        while True:
            data = self._ok(self._api("profile/getImageWall", {"uid": uid, "sinceid": since}, ref), "图片墙")
            lst = data.get("list") or []
            for it in lst:
                mid = it.get("mid")
                if mid and str(mid).isdigit() and mid not in seen:
                    seen.add(mid)
                    yield (-int(mid), 1, None)
            since = data.get("since_id")
            if not lst or not since or str(since) in ("0", "-1"):
                return
            time.sleep(self.sleep)

    def _pace_show(self) -> None:
        """Keep ``SHOW_GAP`` (at most the task's interval) between two statuses/show calls -- waited *before*
        a call, so the call that completes the incremental streak is never followed by a sleep."""
        gap = min(self.sleep, SHOW_GAP)
        last = self.__dict__.get("_last_show")
        if last is not None:
            wait = last + gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)

    def _iter_anonymous(self, uid: str) -> Iterator[dict]:
        """Video waterfall + image wall merged newest first (by mid).  The two sources overlap but neither
        contains the other: picture posts are only on the wall, many video posts only in the waterfall, some
        video posts in both (the waterfall's full status wins).  So both are always read, each one page at a
        time and only as far as the consumer asks (the incremental stop ends both)."""
        seen: set[int] = set()
        o = self.spec.options
        plans = self.__dict__.get("_plans") if self.__dict__.get("_use_plans") else None
        # the merge needs the first page of both sources before it can hand out the first post: the image
        # wall's is requested in parallel with the waterfall's (one round trip instead of two).  v0.11: a source
        # that fails on its first page drops out (the other one is listed, the listing is marked incomplete)
        for negmid, _, st in heapq.merge(self._first_page_tolerant(self._iter_waterfall(uid), "视频瀑布流"),
                                         self._first_page_tolerant(_prefetched(self._iter_imagewall(uid)), "图片墙"),
                                         key=lambda t: (t[0], t[1])):
            mid = -negmid
            if mid in seen:
                continue
            seen.add(mid)
            if st is None:
                # the mid encodes the post time: posts newer than date_to need no statuses/show call
                if o.date_to and date_check(_ymd({"mid": str(mid)}), o) == 1:
                    self._dated = getattr(self, "_dated", 0) + 1
                    continue
                known = plans.complete(str(mid), o.images, o.videos, o.captions) if plans is not None else None
                if known is not None:
                    yield {"idstr": str(mid), "mid": str(mid), "_og_known": known}
                    continue
                self._pace_show()
                st = self._show(str(mid))
                self._last_show = time.monotonic()
                if st is None:
                    continue
                st["_og_wall"] = True
            yield st


def _chain(*its):
    for it in its:
        yield from it


def _prefetched(gen: Iterator) -> Iterator:
    """``gen`` with its first item already being produced in a background thread (started now); the
    returned iterator yields that item (or re-raises its exception) and then the rest of ``gen``."""
    box: dict = {}

    def first() -> None:
        try:
            box["v"] = next(gen)
        except BaseException as e:  # noqa: BLE001  (handed to the consumer below)
            box["e"] = e

    t = threading.Thread(target=first, daemon=True, name="og-weibo-prefetch")
    t.start()

    def rest() -> Iterator:
        t.join()
        if "e" in box:
            if isinstance(box["e"], StopIteration):
                return
            raise box["e"]
        yield box["v"]
        yield from gen

    return rest()
