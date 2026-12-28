"""X / Twitter engine.

Strategy (tested 2026-10):
  * Single tweet, no cookies: public syndication endpoint
    (cdn.syndication.twimg.com/tweet-result) -> api.fxtwitter.com ->
    api.vxtwitter.com -> gallery-dl guest GraphQL (TweetResultByRestId).
  * Single tweet, with cookies: gallery-dl (TweetDetail) first, then the above.
  * Profile, no cookies: gallery-dl on https://x.com/<user>/tweets. X still serves
    the guest-token GraphQL "UserTweets" timeline (deep pagination works); the
    "UserMedia" timeline needs login. Fallback: syndication timeline-profile
    (heavily rate limited, ~20 newest tweets; v0.11: the listing is marked incomplete unless the
    task's max / date range already ends inside those tweets).
  * Profile, with cookies: gallery-dl on https://x.com/<user>/media (UserMedia).

Filenames: {YYYYMMDD}_{tweetid}_{n}.{ext} (Asia/Shanghai date, see common.day_str) for both
gallery-dl and the native paths, so re-runs skip existing files regardless of the source used.

Since v0.6 gallery-dl only *resolves* (gdl_runner): the media files are fetched by the shared
MediaDownloader (speed limit, .part resume, chunked ranges, dry-run), gallery-dl's own downloader
is the fallback for files the CDN refuses (401/403/404) and for ``ytdl:`` URLs.

Quality cap (v0.8, ``options.max_height``): mp4 variants are ranked by the short side of their
``/vid/<w>x<h>/`` URL segment (``variant_q``) - native paths through ``_variant_choice``, gallery-dl
through ``gdl_runner.quality_patches``; vxtwitter returns a single URL (no choice).  The size cap is
the downloader's (Content-Length; X tells no size up front).

Privacy note: for a single tweet without cookies the engine also asks the third-party services
api.fxtwitter.com and api.vxtwitter.com (volunteer-run) when X's own syndication endpoint fails;
only the tweet id is sent to them. Ids they return are validated (digits only) before use.

Quote tweets (v0.13, single links): the quoted tweet's media come from the same answer (syndication
``quoted_tweet``, fxtwitter ``quote``, vxtwitter ``qrt``; no extra request) and are saved like a download of the
quoted author's profile: the quoted author's folder, the quoted tweet's own id and date, its own caption - so a file
that is there already is skipped and the library sees one work.  A quoted work the user deleted from the library is
not brought back (``base.secondary_deleted``).  With cookies gallery-dl gets ``quoted`` (never ``quoted-expand``:
that asks TweetDetail again).  Profile timelines never expand quotes.
"""
from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, UTC
from pathlib import Path
from typing import Optional

from ..core.router import classify, page_refusal
from .base import (Engine, MediaDownloader, ext_from_url, height_cap, make_session, note_quality, pick_quality,
                   quality_of, safe_name, secondary_deleted, user_dir, write_caption)
from .common import DateGate, NeedLogin, PermanentError, RateLimitedError, TransientError, day_str, finish_listing
from .gdl_runner import GDL_DAY, run_gallery_dl

GDL_FILENAME = GDL_DAY + "_{tweet_id}_{num}.{extension}"
# one .txt per tweet: <date>_<tweet_id>.txt next to <date>_<tweet_id>_<n>.<ext>
GDL_CAPTION = {
    "stem": GDL_DAY + "_{tweet_id}",
    "text": "{content}",
    "author": "{author[nick]} (@{author[name]})",
    "date": GDL_DAY,
    "url": "https://x.com/{author[name]}/status/{tweet_id}",
    "extra": {"点赞": "{favorite_count}", "转发": "{retweet_count}"},
}
# pinned tweets sit on top of a timeline regardless of their age (key only present when pinned)
GDL_PINNED = "locals().get('pinned')"
GOOGLEBOT = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"


def close_quietly(obj) -> None:
    fn = getattr(obj, "close", None)
    if callable(fn):
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- helpers
def on_disk(folder: Optional[Path]) -> Optional[Path]:
    """v0.13: an author folder as the download folder already spells it.  Links name a handle in any case (x.com/nasa)
    while the answers spell it as X does (NASA): one folder on Windows, but the library keys folders and files by their
    spelling - files reached through a second spelling would show as another copy of the same works (重复作品)."""
    if folder is None:
        return None
    try:
        names = os.listdir(folder.parent)
    except OSError:
        return folder
    if folder.name in names:
        return folder
    want = folder.name.casefold()
    return next((folder.parent / n for n in names if n.casefold() == want and (folder.parent / n).is_dir()), folder)


def _js_base36(val: float) -> str:
    """Number.prototype.toString(36) for positive floats (via yt-dlp, Unlicense)."""
    try:
        from yt_dlp.jsinterp import js_number_to_string
        return js_number_to_string(val, 36)
    except Exception:  # pragma: no cover - simple local fallback
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"
        ip, fp = int(val), val - int(val)
        s = ""
        while ip:
            ip, r = divmod(ip, 36)
            s = digits[r] + s
        s = s or "0"
        if fp:
            s += "."
            for _ in range(12):
                fp *= 36
                d = int(fp)
                s += digits[d]
                fp -= d
        return s


def syndication_token(tweet_id: str) -> str:
    # JS: ((Number(id) / 1e15) * Math.PI).toString(36).replace(/(0+|\.)/g, '')
    return re.sub(r"(0+|\.)", "", _js_base36((int(tweet_id) / 1e15) * math.pi))


def _orig_image(url: str) -> tuple[str, str]:
    """pbs.twimg.com/media/XYZ.jpg -> (XYZ?format=jpg&name=orig, .jpg)"""
    base = url.split("?", 1)[0]
    m = re.match(r"(.+)\.(jpe?g|png|webp|gif)$", base, re.I)
    if m:
        ext = m.group(2).lower()
        return f"{m.group(1)}?format={ext}&name=orig", "." + ("jpg" if ext == "jpeg" else ext)
    q = re.search(r"format=(\w+)", url)
    ext = q.group(1).lower() if q else "jpg"
    return f"{base}?format={ext}&name=orig", "." + ext


_VID_RES = re.compile(r"/(\d{2,5})x(\d{2,5})/")


def variant_q(v: dict) -> int:
    """Quality cap ``p`` number of an mp4 variant: width / height fields when the API gives them,
    else the ``/vid/<w>x<h>/`` (``/vid/avc1/1280x720/``) segment of video.twimg.com URLs (short side)."""
    w, h = v.get("width") or 0, v.get("height") or 0
    if not (w and h):
        m = _VID_RES.search((v.get("url") or v.get("src") or "").split("?", 1)[0])
        if m:
            w, h = int(m.group(1)), int(m.group(2))
    return quality_of(w, h)


def _variant_choice(variants: list, max_height: int = 0) -> Optional[dict]:
    """-> {"url", "q", "best_q"} of the mp4 variant to download (m3u8 playlists never), or None.
    Highest bitrate; with ``max_height`` the best variant not above the cap (else the smallest)."""
    cands = []
    for v in variants or []:
        ctype = v.get("content_type") or v.get("type") or v.get("container") or ""
        url = v.get("url") or v.get("src") or ""
        if not url or "m3u8" in url or ("mp4" not in ctype and ".mp4" not in url):
            continue
        br = v.get("bitrate") or v.get("bit_rate") or 0
        cands.append({"url": url, "q": variant_q(v), "br": br, "order": -len(cands)})
    if not cands:
        return None
    if not max_height:
        top = max(cands, key=lambda c: (c["br"], c["order"]))      # first of equal bitrates, as before
        return {"url": top["url"], "q": top["q"], "best_q": max(c["q"] for c in cands)}
    chosen, best = pick_quality(cands, max_height, rank=lambda c: (c["br"], c["order"]))
    return {"url": chosen["url"], "q": chosen["q"], "best_q": best["q"]}


def _best_variant(variants: list, max_height: int = 0, em=None) -> Optional[str]:
    ch = _variant_choice(variants, max_height)
    if ch is None:
        return None
    note_quality(em, max_height, ch["q"], ch["best_q"])
    return ch["url"]


def _ymd_from_iso(s: str) -> str:
    try:  # "2018-10-10T20:19:24.000Z" (UTC)
        return day_str(datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC))
    except Exception:
        return ""


def _ymd_from_twitter(s: str) -> str:
    try:  # "Wed Oct 10 20:19:24 +0000 2018"
        return day_str(datetime.strptime(s, "%a %b %d %H:%M:%S %z %Y"))
    except Exception:
        return ""


def _ymd_from_snowflake(tid: str) -> str:
    try:
        ms = (int(tid) >> 22) + 1288834974657
        return day_str(ms / 1000)
    except Exception:
        return "00000000"


_LOCAL_FAILURE = re.compile(r"certificate bundle|cacert\.pem|CERTIFICATE_VERIFY|SSLError|getaddrinfo|"
                            r"NameResolutionError|NewConnectionError|Max retries exceeded|\[Errno \d+\]|"
                            r"No such file or directory|ProxyError|WinError", re.I)


def _is_local_failure(e: BaseException) -> bool:
    """True for errors that come from this machine / the network path (missing CA bundle, DNS, proxy down),
    never from X itself.  ``requests`` exceptions are ``OSError`` subclasses too, so plain ``OSError`` is
    taken as local unless it carries an HTTP status (``_syndication_timeline`` raises ``OSError("HTTP 4xx")``)."""
    text = f"{type(e).__name__}: {e}"
    if _LOCAL_FAILURE.search(text):
        return True
    return isinstance(e, OSError) and not str(e).startswith("HTTP ")


def _tweet_id(value, fallback: str) -> str:
    """A tweet id coming back from a (third-party) API: digits only, else the id we asked for."""
    s = str(value or "").strip()
    return s if s.isdigit() else fallback


def _tweet_text(text: str, entities: Optional[dict]) -> str:
    """Replace t.co links with their expanded URLs and drop the trailing media t.co link."""
    text = text or ""
    for u in (entities or {}).get("urls") or []:
        if u.get("url") and u.get("expanded_url"):
            text = text.replace(u["url"], u["expanded_url"])
    return re.sub(r"\s*https://t\.co/\w+$", "", text).strip()


def _media_from_legacy(media_list: list, max_height: int = 0, em=None) -> list[tuple[str, str, str]]:
    """Twitter v1.1-style media entities -> [(kind, url, ext)] (videos under the quality cap)."""
    out = []
    for m in media_list or []:
        t = m.get("type")
        if t in ("video", "animated_gif"):
            url = _best_variant((m.get("video_info") or {}).get("variants"), max_height, em)
            if url:
                out.append(("video", url, ".mp4"))
        elif t == "photo":
            src = m.get("media_url_https") or m.get("media_url")
            if src:
                url, ext = _orig_image(src)
                out.append(("image", url, ext))
    return out


# ---------------------------------------------------------------- single-tweet answers (v0.13: also the quoted one)
QUOTE_GONE_NOTE = "被引用的推文已删除或受保护，无法获取：只下载这条推文自己的图片 / 视频"
QUOTED_OPTS = {"quoted": True, "quoted-expand": False}


def _synd_tweet(d: dict, tid: str, max_height: int = 0, em=None) -> Optional[dict]:
    """A syndication tweet object -> the engine's tweet dict (None: a tombstone / no user)."""
    if not d or d.get("__typename") == "TweetTombstone" or "user" not in d:
        return None
    return {
        "id": _tweet_id(d.get("id_str"), tid),
        "user": d["user"].get("screen_name") or "unknown",
        "nick": d["user"].get("name") or "",
        "date": _ymd_from_iso(d.get("created_at", "")) or _ymd_from_snowflake(tid),
        "text": _tweet_text(d.get("text") or "", d.get("entities")),
        "media": _media_from_legacy(d.get("mediaDetails"), max_height, em),
    }


def _fx_tweet(t: dict, tid: str, max_height: int = 0, em=None) -> Optional[dict]:
    """An fxtwitter tweet object -> the engine's tweet dict."""
    if not t:
        return None
    media = []
    for m in (t.get("media") or {}).get("all") or []:
        if m.get("type") == "photo":
            url, ext = _orig_image(m.get("url", ""))
            media.append(("image", url, ext))
        elif m.get("type") in ("video", "gif"):
            url = _best_variant(m.get("variants") or m.get("formats"), max_height, em) or m.get("url")
            if url:
                media.append(("video", url, ".mp4"))
    ts = t.get("created_timestamp")
    date = day_str(ts) if ts else _ymd_from_snowflake(tid)
    return {"id": _tweet_id(t.get("id"), tid), "user": (t.get("author") or {}).get("screen_name") or "unknown",
            "nick": (t.get("author") or {}).get("name") or "",
            "date": date, "text": t.get("text") or "", "media": media}


def _vx_tweet(d: dict, tid: str, max_height: int = 0, em=None) -> Optional[dict]:
    """A vxtwitter tweet object -> the engine's tweet dict (one mp4 per video: no quality choice)."""
    if not d.get("tweetID") and not d.get("media_extended"):
        return None
    media = []
    for m in d.get("media_extended") or []:
        if m.get("type") == "image":
            url, ext = _orig_image(m.get("url", ""))
            media.append(("image", url, ext))
        elif m.get("type") in ("video", "gif") and m.get("url"):
            media.append(("video", m["url"], ".mp4"))
    ts = d.get("date_epoch")
    date = day_str(ts) if ts else _ymd_from_snowflake(tid)
    return {"id": _tweet_id(d.get("tweetID"), tid), "user": d.get("user_screen_name") or "unknown",
            "nick": d.get("user_name") or "",
            "date": date, "text": _tweet_text(d.get("text") or "", None), "media": media}


def _with_quote(tw: dict, obj, id_field: str, parse, max_height: int, em, gone: bool = False) -> dict:
    """``tw`` plus ``quoted`` (the quoted tweet's dict, or None) and ``quote_gone`` (the answer says it quotes a tweet
    it cannot show: deleted / protected).  ``obj``: the answer's quoted-tweet object (None: no quote)."""
    quoted = None
    if isinstance(obj, dict):
        qid = _tweet_id(obj.get(id_field), "")
        try:
            quoted = parse(obj, qid, max_height, em) if qid else None
        except Exception:  # noqa: BLE001  (an odd quoted object: as if it were gone)
            quoted = None
        if quoted is not None and (quoted["user"] in ("", "unknown") or quoted["id"] == tw["id"]):
            quoted = None
        gone = gone or quoted is None
    elif obj is not None:
        gone = True
    return dict(tw, quoted=quoted, quote_gone=bool(gone and quoted is None))


def is_quoted_post(kwdict: dict) -> bool:
    """gallery-dl (``quoted`` on): a post that is the quoted tweet of the pasted one (``quote_id`` = the quoting
    tweet), a work the task only carries along."""
    try:
        return bool(int(kwdict.get("quote_id") or 0))
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------- engine
class XEngine(Engine):
    name = "x"

    def run(self, spec, em):
        route = classify(spec.url)
        why = page_refusal(spec.url)
        if why:
            raise PermanentError(f"X / Twitter：{why}，未下载任何内容")
        if route.kind.value == "single":
            return self._single(spec, em, re.sub(r"\D.*$", "", route.ident))
        if route.kind.value == "profile":
            return self._profile(spec, em, route.ident)
        # lists, collections, anything else: let gallery-dl try
        status_before = em.ok + em.skip
        run_gallery_dl(spec, em, extractor_opts=self._gdl_opts(),
                       filename=GDL_FILENAME, caption=GDL_CAPTION)
        if em.ok + em.skip == status_before and not spec.cookies:
            raise NeedLogin("X 的列表/合集需要登录，请导入 X 的 Cookie（含 auth_token、ct0）后重试。")

    # ------------------------------------------------------------ gallery-dl
    @staticmethod
    def _gdl_opts(**extra) -> dict:
        opts = {"videos": True, "retweets": False, "ratelimit": "wait",
                "size": ["orig", "4096x4096", "large", "medium", "small"]}
        opts.update(extra)
        return {"twitter": opts}

    def _gdl(self, spec, em, url: str, dir_key: str, timeline: bool = False, user: str = "",
             quoted: bool = False) -> bool:
        """Run gallery-dl; ``timeline`` enables the date filter (newest-first listing) and the
        per-post incremental streak (``user`` names the author folder for the completeness marker).
        ``quoted`` (a single tweet with cookies): the quoted tweet comes along, into its author's folder."""
        before = em.ok + em.skip + em.fail
        folder = on_disk(user_dir(spec, user)) if (timeline and user) else None
        extra = {"carried": is_quoted_post} if quoted else {}
        run_gallery_dl(spec, em, url, extractor_opts=self._gdl_opts(**(QUOTED_OPTS if quoted else {})),
                       directory=[spec.platform, dir_key], filename=GDL_FILENAME,
                       caption=GDL_CAPTION,
                       date_field="date" if timeline else None, pinned_expr=GDL_PINNED,
                       post_key_fields=("tweet_id", "id"), incremental_folder=folder, **extra)
        return em.ok + em.skip + em.fail > before

    # ------------------------------------------------------------ single
    def _single(self, spec, em, tid: str):
        if not tid.isdigit():
            raise PermanentError(f"无法识别推文 ID: {spec.url}")
        session = make_session(spec)
        try:
            timeout = spec.options.timeout
            native = [("syndication", self._fetch_syndication),
                      ("fxtwitter", self._fetch_fxtwitter),
                      ("vxtwitter", self._fetch_vxtwitter)]
            order: list = ([("gallery-dl", None)] + native) if spec.cookies else (native + [("gallery-dl", None)])

            last_err = ""
            empty_tweet = None
            quote_gone = False
            rate_limited = False
            for name, fn in order:
                if fn is None:
                    try:
                        em.log("尝试 gallery-dl（GraphQL）获取推文" + ("（使用 Cookie）" if spec.cookies else "（游客模式）"))
                        if self._gdl(spec, em, f"https://x.com/i/status/{tid}", "{author[name]}",
                                     quoted=bool(spec.cookies)):
                            em.log("来源: gallery-dl GraphQL")
                            return
                    except NeedLogin as e:
                        last_err = str(e)
                    except RateLimitedError as e:
                        last_err = str(e)
                        rate_limited = True
                    except Exception as e:  # noqa: BLE001
                        last_err = f"gallery-dl: {type(e).__name__}: {e}"
                        em.warn(last_err)
                    continue
                try:
                    tw = fn(session, tid, timeout, height_cap(spec), em)
                except Exception as e:  # noqa: BLE001
                    last_err = f"{name}: {type(e).__name__}: {e}"
                    em.log(last_err, "debug")
                    continue
                if not tw:
                    continue
                quoted = tw.get("quoted")
                quote_gone = quote_gone or bool(tw.get("quote_gone"))
                if not tw["media"] and not (quoted and quoted["media"]):
                    empty_tweet = empty_tweet or tw
                    continue
                em.log(f"来源: {name}（@{tw['user']}，{len(tw['media'])} 个媒体）")
                if tw["media"]:
                    self._download_tweets(spec, em, session, [tw], tw["user"])
                self._download_quoted(spec, em, session, tw)
                return

            if empty_tweet is not None:
                if quote_gone:
                    em.log(QUOTE_GONE_NOTE)
                em.warn(f"推文 {tid} 没有可下载的图片或视频（@{empty_tweet['user']}）")
                return
            if rate_limited:
                raise RateLimitedError(f"X 请求过于频繁，暂时无法获取推文 {tid}：{last_err}")
            if spec.cookies:
                raise TransientError(f"无法获取推文 {tid}：{last_err or '所有来源都失败'}")
            raise NeedLogin("无法匿名获取该推文（可能是敏感内容、受保护账号或已删除），"
                            "请导入 X 的 Cookie（auth_token、ct0）后重试。" + (f"\n{last_err}" if last_err else ""))
        finally:
            close_quietly(session)

    @staticmethod
    def _fetch_syndication(session, tid, timeout, max_height: int = 0, em=None):
        r = session.get("https://cdn.syndication.twimg.com/tweet-result",
                        params={"id": tid, "token": syndication_token(tid), "lang": "en"},
                        headers={"User-Agent": GOOGLEBOT}, timeout=timeout)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        d = r.json() if r.text.strip() else {}
        tw = _synd_tweet(d, tid, max_height, em)
        if tw is None:
            return None
        return _with_quote(tw, d.get("quoted_tweet"), "id_str", _synd_tweet, max_height, em)

    @staticmethod
    def _fetch_fxtwitter(session, tid, timeout, max_height: int = 0, em=None):
        r = session.get(f"https://api.fxtwitter.com/status/{tid}", timeout=timeout,
                        headers={"User-Agent": "COZONE/1.0 (media downloader)"})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        t = (r.json() or {}).get("tweet") or {}
        tw = _fx_tweet(t, tid, max_height, em)
        if tw is None:
            return None
        return _with_quote(tw, t.get("quote"), "id", _fx_tweet, max_height, em)

    @staticmethod
    def _fetch_vxtwitter(session, tid, timeout, max_height: int = 0, em=None):
        """vxtwitter returns one (the best) mp4 per video: the quality cap cannot choose here."""
        r = session.get(f"https://api.vxtwitter.com/i/status/{tid}", timeout=timeout,
                        headers={"User-Agent": "COZONE/1.0 (media downloader)"})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        d = r.json() or {}
        tw = _vx_tweet(d, tid, max_height, em)
        if tw is None:
            return None
        # (``qrtURL`` without ``qrt``: it quotes a tweet vxtwitter cannot show)
        return _with_quote(tw, d.get("qrt"), "tweetID", _vx_tweet, max_height, em, gone=bool(d.get("qrtURL")))

    # ------------------------------------------------------------ profile
    def _profile(self, spec, em, user: str):
        user = user.lstrip("@")
        if spec.cookies:
            em.log(f"使用 Cookie 下载 @{user} 的媒体时间线（UserMedia）")
            try:
                if self._gdl(spec, em, f"https://x.com/{user}/media", "{user[name]}", timeline=True, user=user):
                    return
            except NeedLogin:
                raise NeedLogin("X 拒绝访问该用户的媒体时间线：Cookie 可能已失效，或账号受保护且你未关注。"
                                "请重新导出 X 的 Cookie（含 auth_token、ct0）。") from None
            em.warn("媒体时间线没有返回内容，改用游客模式的推文时间线")

        em.log(f"游客模式：通过 UserTweets 时间线获取 @{user} 的推文（不含转推）")
        local_err: Exception | None = None       # a local / network failure must not end as "需要登录"
        try:
            if self._gdl(spec, em, f"https://x.com/{user}/tweets", "{user[name]}", timeline=True, user=user):
                return
            if spec.options.date_from or spec.options.date_to:
                em.warn("推文时间线在所选日期范围内没有带图片/视频的推文")
                return
            em.warn("推文时间线没有返回任何媒体（用户不存在、已停用，或没有带图片/视频的原创推文）")
            return
        except (RateLimitedError, PermanentError):
            raise
        except NeedLogin as e:
            em.warn(f"游客时间线不可用：{e}")
        except Exception as e:  # noqa: BLE001
            em.warn(f"游客时间线失败：{type(e).__name__}: {e}")
            if _is_local_failure(e):
                local_err = e

        # last resort: syndication embed timeline (newest ~20 tweets)
        self._synd_stopped = False
        try:
            tweets = self._syndication_timeline(spec, em, user)
        except Exception as e:  # noqa: BLE001
            em.log(f"syndication timeline: {type(e).__name__}: {e}", "debug")
            tweets = None
            if local_err is None and _is_local_failure(e):
                local_err = e
        if tweets:
            em.log(f"来源: syndication timeline-profile（仅最近 {len(tweets)} 条推文）")
            dl_session = make_session(spec)
            try:
                self._download_tweets(spec, em, dl_session, tweets, user)
            finally:
                close_quietly(dl_session)
            if self._synd_stopped:
                # max / date reached inside those: a deliberate stop, but the folder's marker stays (partial)
                finish_listing(em, on_disk(user_dir(spec, user)), complete=True, partial=True)
            else:
                # v0.11: only the newest ~20 tweets: the task is incomplete, the next run scans everything
                hint = ("X 的 Cookie 可能已失效，请重新导出 X 的 Cookie（含 auth_token、ct0）" if spec.cookies
                        else "导入 X 的 Cookie 后可获取完整时间线")
                em.warn(f"X 只返回了 @{user} 最近 {len(tweets)} 条推文（未登录的备用来源），列表不完整；{hint}")
                finish_listing(em, on_disk(user_dir(spec, user)), complete=False,
                               reason=f"X syndication 只返回最近 {len(tweets)} 条推文")
            return
        if local_err is not None:
            # soak 2 N1a: a missing CA bundle / DNS failure is not a login problem (would ask for Cookie)
            raise TransientError(f"X 时间线请求失败（本机或网络错误，不是登录问题）：{type(local_err).__name__}: "
                                 f"{local_err}") from local_err
        raise NeedLogin("X 已限制未登录用户浏览该主页的时间线（或账号受保护/不存在）。"
                        "请导入 X 的 Cookie（含 auth_token、ct0）后重试；单条推文链接无需 Cookie。")

    def _syndication_timeline(self, spec, em, user):
        s = make_session(spec)
        try:
            r = s.get(f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{user}",
                      timeout=spec.options.timeout)
            try:
                if r.status_code != 200:
                    raise OSError(f"HTTP {r.status_code}")
                page_text = r.text
            finally:
                close_quietly(r)
        finally:
            close_quietly(s)
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page_text, re.S)
        if not m:
            return None
        data = json.loads(m.group(1))
        entries = (((data.get("props") or {}).get("pageProps") or {}).get("timeline") or {}).get("entries") or []
        out = []
        gate = DateGate(spec.options, em)
        for e in entries:     # newest first (a pinned tweet may come first)
            t = (e.get("content") or {}).get("tweet") or {}
            if not t or t.get("retweeted_status"):
                continue
            media = _media_from_legacy((t.get("extended_entities") or {}).get("media")
                                       or (t.get("entities") or {}).get("media"), height_cap(spec), em)
            if not media:
                continue
            tid = _tweet_id(t.get("id_str"), "")
            if not tid:
                continue
            date = _ymd_from_twitter(t.get("created_at", "")) or _ymd_from_snowflake(tid)
            dc = gate.check(date, pinned=bool(e.get("pinned") or t.get("pinned")), ident=tid)
            if dc == 1:
                continue
            if dc == -1:
                self._synd_stopped = True       # the date range ends inside the newest tweets
                break
            out.append({"id": tid, "user": (t.get("user") or {}).get("screen_name") or user,
                        "nick": (t.get("user") or {}).get("name") or "",
                        "date": date, "text": _tweet_text(t.get("full_text") or t.get("text") or "",
                                                          t.get("entities")),
                        "media": media})
            if spec.options.max_items and len(out) >= spec.options.max_items:
                self._synd_stopped = True
                break
        if gate.skipped:
            em.log(f"日期过滤：跳过 {gate.skipped} 条不在范围内的推文")
        return out

    # ------------------------------------------------------------ download
    def _download_quoted(self, spec, em, session, tw) -> None:
        """The quoted tweet of single tweet ``tw`` (its own media are done): into the quoted author's folder, named
        like a download of that author's profile; or say that the quoted tweet is gone."""
        q = tw.get("quoted")
        if not q:
            if tw.get("quote_gone"):
                em.log(QUOTE_GONE_NOTE)
            return
        o = spec.options
        if not any((kind == "image" and o.images) or (kind == "video" and o.videos) for kind, _, _ in q["media"]):
            return
        em.log(f"引用的推文：@{q['user']} · {q['id']}，{len(q['media'])} 个媒体（存到 @{q['user']} 的文件夹）")
        self._download_tweets(spec, em, session, [q], q["user"], carried=True)

    def _download_tweets(self, spec, em, session, tweets, folder_user, carried: bool = False):
        """``carried``: works the task only carries along (a quoted tweet) - a file or caption of a work the user
        deleted from the library is skipped (``secondary_deleted``), never queued."""
        o = spec.options
        folder = on_disk(user_dir(spec, folder_user))
        dl = MediaDownloader(spec, em, session)
        try:
            try:
                for tw in tweets:
                    queued = 0
                    stem = safe_name(f"{tw['date']}_{tw['id']}", 60)
                    for n, (kind, url, ext) in enumerate(tw["media"], 1):
                        if kind == "image" and not o.images or kind == "video" and not o.videos:
                            continue
                        if kind == "video":
                            ext = ext_from_url(url, ".mp4")
                        name = safe_name(f"{stem}_{n}{ext}")
                        if carried and secondary_deleted(folder / name, em):
                            continue
                        dl.add(url, folder / name, headers={"Referer": "https://x.com/"})
                        queued += 1
                    if queued and o.captions and not (carried and secondary_deleted(folder / f"{stem}.txt", em)):
                        nick = tw.get("nick") or ""
                        write_caption(folder, stem, platform=spec.platform,
                                      author=f"{nick} (@{tw['user']})" if nick else f"@{tw['user']}",
                                      date=tw["date"], url=f"https://x.com/{tw['user']}/status/{tw['id']}",
                                      text=tw.get("text") or "")
            finally:
                dl.wait()
        finally:
            close_quietly(dl)
