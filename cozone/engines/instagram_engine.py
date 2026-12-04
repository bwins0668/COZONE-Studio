"""Instagram engine.

Without cookies (default):
  * single post / reel / IGTV  -> logged-out GraphQL post query (images, carousels,
    videos in best quality: DASH video+audio muxed with ffmpeg, else progressive mp4)
  * profile (posts grid, /reels/ tab) -> logged-out "owner timeline" GraphQL query,
    cursor-paginated; works for the whole grid of public accounts
  * stories / highlights / tagged / private accounts -> NeedLogin
With cookies: gallery-dl (posts, reels, stories, highlights); falls back to the anonymous path for posts only when
gallery-dl explicitly reports that the login expired. Rate limits and verification stop the account's requests.

Extras (both modes): options.captions writes <YYYYMMDD>_<code>.txt (caption.text, author,
date, link); options.date_from / date_to filter profile listings (the first 3 entries may
be pinned older posts and are only skipped, later older posts stop paging). Dates are
Asia/Shanghai days (``common.day_str`` / gallery-dl ``{date:O8/...}``).

v0.11: a network error or a changed API in the middle of the anonymous grid ends the listing through
``listing_interrupted`` (files kept, task incomplete) instead of failing the task; when gallery-dl reports a
login problem in Cookie mode and the anonymous path takes over, a ``need_login`` error event says the Cookie
has expired (the anonymous listing's own completeness decides the marker).  ``/saved/`` and ``/tagged/``
need a login: anonymous -> NeedLogin; Cookie mode without content -> NeedLogin, never the profile grid.
v0.13: a grid cut by a rate limit (429) reports how deep it got (``common.ListDepth``, the v0.12 rounds): a listing
stuck at the same depth rests and is scanned in full every 7 days only; the cut also cools Instagram down
(``listing_interrupted`` -> ``Emitter.rate_cut``).
v0.16 (the logged-in account's safety): gallery-dl runs with ``instagram=True`` (``gdl_runner``: a redirect to the
challenge page is ``NeedVerifyError``, one to the home page a soft block, the Reels list answered from disk); after a
redirect the anonymous route is never tried.  A logged-in listing that ended without an error and without a file says
so (``LOGIN_NOTHING``, no anonymous route); when the anonymous route of a logged-in task fails too, the logged-in run's
own reason comes first and a logged-in user is never told to log in for it.  An anonymous task whose first grid page
is refused (``GraphQLServiceError`` before any post) is 「匿名访问受限」: NeedLogin with the reason 'anon_refused',
never retried.  A grid that such an answer cuts after some posts reports its depth like the 429 wall (the rounds: a
listing stuck at the same depth rests and is scanned in full every 7 days only).
"""
from __future__ import annotations

import os
import sys
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

from ..core.errors import (EngineError, ErrorKind, LocalError, NeedVerifyError, SoftBlockError, TransientError,
                           tell_reason)
from .base import (Engine, MediaDownloader, ext_from_url, file_exists, height_cap, make_session, note_quality,
                   safe_name, size_cap, user_dir, write_caption)
from .common import (LISTING_ERRORS, DateGate, ListDepth, NeedLogin, PermanentError, RateLimitedError,
                     as_engine_error, dash_job, day_str, failed_before, finish_listing, guard, listing_interrupted,
                     make_streak)
from .gdl_runner import GDL_DAY
from .ig_api import (Gated, GraphQLServiceError, IGClient, RateLimited, best_image, caption_text, is_video,
                     media_items, video_plan)

_RESERVED = {"p", "reel", "reels", "tv", "stories", "explore", "accounts", "direct", "about",
             "legal", "developer", "web", "api"}
# profile tabs that only a logged-in session can see (the anonymous grid is never a substitute)
LOGIN_TABS = {"saved": "「收藏」(Saved)", "tagged": "「被标记」(Tagged)"}
COOKIE_EXPIRED = ("Instagram 的登录 Cookie 可能已失效（gallery-dl 提示需要登录），已改用匿名方式；"
                  "请在「登录管理」里重新登录 Instagram")
# v0.16: what a logged-in task says (never 「匿名访问受限」, never 「请登录」 for what anonymous access cannot do)
LOGIN_NOTHING = "登录模式：没有符合条件的新作品"
LOGIN_EXPIRED_FAIL = ("Instagram 的登录可能已失效（gallery-dl 提示需要登录）：请在「登录管理」里重新登录 Instagram"
                      "（匿名方式也没有取到：{anon}）")
LOGIN_FAIL = "登录模式没有取到内容（{gdl}）；匿名方式也没有取到（{anon}）"
LOGIN_PRIVATE = "@{user} 是私密账号：你登录的账号没有关注它，无法下载"
# v0.16: an anonymous task whose first grid page Instagram refused (this IP): 「匿名访问受限」
ANON_REFUSED = ("Instagram 在你的网络上拒绝匿名读取 @{user} 的帖子列表（不登录就下不了）："
                "请在程序里登录 Instagram（建议用小号）后重试")

# gallery-dl (Cookie mode): same <YYYYMMDD>_<code>_<n> names and <YYYYMMDD>_<code>.txt captions
GDL_POSTS = "{post_date:O8/%Y%m%d}_{post_shortcode}_{num}.{extension}"
GDL_STORIES = GDL_DAY + "_{media_id}.{extension}"
GDL_CAPTION = {
    "stem": "{post_date:O8/%Y%m%d}_{post_shortcode}",
    "text": "{description}",
    "author": "@{username}",
    "date": "{post_date:O8/%Y%m%d}",
    "url": "https://www.instagram.com/p/{post_shortcode}/",
    "extra": {"点赞": "{likes}"},
}
GDL_PINNED = "locals().get('pinned')"


def _first(e, limit: int = 100) -> str:
    """The first sentence of an error's text (a reason inside another message)."""
    text = str(e or "").strip().splitlines()[0] if str(e or "").strip() else ""
    for stop in ("。", "；"):
        text = text.split(stop, 1)[0]
    return text[:limit] or type(e).__name__


def _parse(url: str) -> tuple[str, str, str]:
    """-> (kind, ident, tab). kind: single | profile | stories | highlight | unknown"""
    parts = [p for p in urlparse(url if "://" in url else "https://" + url).path.split("/") if p]
    if not parts:
        return "unknown", "", ""
    if parts[0] in ("p", "reel", "reels", "tv") and len(parts) > 1:
        return "single", parts[1], ""
    if len(parts) > 2 and parts[1] in ("p", "reel", "tv"):
        return "single", parts[2], ""
    if parts[0] == "stories":
        if len(parts) > 2 and parts[1] == "highlights":
            return "highlight", parts[2], ""
        return "stories", parts[1] if len(parts) > 1 else "", ""
    if parts[0] not in _RESERVED:
        tab = parts[1].lower() if len(parts) > 1 else ""
        return "profile", parts[0], tab
    return "unknown", "", ""


class InstagramEngine(Engine):
    name = "instagram"

    def run(self, spec, em):
        kind, ident, tab = _parse(spec.url)
        if kind == "unknown":
            raise PermanentError("无法识别的 Instagram 链接")

        self._gdl_login = False
        self._gdl_error = None
        self._gdl_private = False
        logged_in = bool(spec.cookies)
        if logged_in:
            if self._run_gdl(spec, em, kind, ident, tab):
                return
            if kind in ("stories", "highlight"):
                raise NeedLogin("Cookie 无效或已过期：Instagram 快拍 / 精选快拍需要有效的登录 Cookie。")
            if kind == "profile" and tab in LOGIN_TABS:
                raise NeedLogin(f"Cookie 模式没有获取到 Instagram 用户的{LOGIN_TABS[tab]}内容：Cookie 可能已失效，"
                                "或该页面只有账号本人可见；不会改为下载整个主页。")
            gdl = self._gdl_error
            if gdl is not None and as_engine_error(gdl).kind == ErrorKind.RATE_LIMITED:
                raise as_engine_error(gdl)              # v0.16: never the anonymous route right after a rate limit
            if kind == "profile" and self._gdl_private:
                tell_reason(em, "private")              # v0.16: the login does not follow it: no anonymous route
                raise PermanentError(LOGIN_PRIVATE.format(user=ident))
            if kind == "profile" and not self._gdl_login and gdl is None:
                raise PermanentError(LOGIN_NOTHING)     # v0.16: the listing ended, nothing matched: no anonymous route
            if not self._gdl_login:
                # A failed extraction is not evidence that the login expired. In particular gallery-dl may hide
                # a refused API query behind NotFoundError: do not issue a second batch of anonymous requests.
                if gdl is not None:
                    raise as_engine_error(gdl)
                raise PermanentError(LOGIN_NOTHING)
            em.warn("Cookie 模式没有下载到内容，改用匿名模式重试…")
            if self._gdl_login:
                em.error(COOKIE_EXPIRED, kind="need_login")      # contract ④: a hint, the run goes on

        if kind in ("stories", "highlight"):
            raise NeedLogin("Instagram 快拍 (Stories) 和精选快拍 (Highlights) 只有登录后才能查看，"
                            "请导入 Instagram 的 Cookie 后重试。")
        if kind == "profile" and tab in LOGIN_TABS:
            raise NeedLogin(f"Instagram 用户的{LOGIN_TABS[tab]}页面需要登录，请导入 Instagram 的 Cookie。")

        # A known-dead login may fall back to public content, but never reuse its user cookie or browser source.
        public_spec = replace(spec, cookies=None) if logged_in else spec
        session = make_session(public_spec)
        o = spec.options
        self.client = IGClient(session, log=lambda m, lvl="info": em.log(m, lvl),
                               sleep=o.sleep, timeout=o.timeout)
        self.dl = MediaDownloader(public_spec, em, session)
        self.spec, self.em = public_spec, em
        try:
            if kind == "single":
                self._single(ident)
            else:
                self._profile(ident, tab)
        except Exception as e:  # noqa: BLE001
            failed = as_engine_error(e)
            if not logged_in or isinstance(failed, LocalError):
                raise
            raise self._logged_in_failure(failed) from e     # v0.16: the logged-in run's reason first
        finally:
            interrupted = sys.exc_info()[0] is not None
            try:
                try:
                    self.dl.wait()
                except BaseException as exc:
                    if not interrupted:
                        raise
                    em.log(f"任务中断后下载池收尾：{type(exc).__name__}", "debug")
            finally:
                try:
                    session.close()
                except Exception as exc:  # noqa: BLE001 - cleanup must retain the extraction's real outcome
                    em.log(f"关闭下载会话失败：{type(exc).__name__}", "debug")

    def _logged_in_failure(self, anon: EngineError) -> EngineError:
        """v0.16: the anonymous route of a logged-in task failed as well: the error names the logged-in run's reason
        first (an expired login: NeedLogin; else that run's kind) and the anonymous one in short."""
        if anon.kind in (ErrorKind.RATE_LIMITED, ErrorKind.NEED_VERIFY, ErrorKind.LOCAL):
            return anon                         # a later refusal must still cool / hold the account
        if self._gdl_login:
            return NeedLogin(LOGIN_EXPIRED_FAIL.format(anon=_first(anon)))
        gdl = self._gdl_error
        kind = as_engine_error(gdl).kind if gdl is not None else ErrorKind.TRANSIENT
        if kind in (ErrorKind.NEED_LOGIN, ErrorKind.NEED_VERIFY, ErrorKind.LOCAL):
            kind = ErrorKind.TRANSIENT
        return EngineError(LOGIN_FAIL.format(gdl=_first(gdl) if gdl is not None else "gallery-dl 没有找到作品",
                                             anon=_first(anon)), kind)

    # ------------------------------------------------------------ anonymous
    def _single(self, code: str) -> None:
        em = self.em
        try:
            media = self.client.post(code)
        except Gated as gated:
            urls = self.client.embed_images(code)
            if urls and self.spec.options.images:
                em.warn("该帖子对未登录访客隐藏了详细数据，改从嵌入页下载图片（视频需要登录）。")
                folder = user_dir(self.spec, "_embed")
                for n, u in enumerate(urls, 1):
                    self.dl.add(u, folder / safe_name(f"{code}_{n}{ext_from_url(u)}"))
                return
            raise NeedLogin("该 Instagram 帖子需要登录才能查看（可能是私密账号、年龄限制或地区限制），"
                            "请导入 Cookie 后重试。") from gated
        except RateLimited as e:
            raise RateLimitedError(f"Instagram 暂时限制了匿名访问（{e}）。请稍后再试，或导入 Cookie。") from None
        user = ((media.get("user") or {}).get("username")) or "unknown"
        folder = user_dir(self.spec, user)
        n, _ = self._queue_post(media, folder)
        em.log(f"@{user} · {code}: {n} 个文件")

    def _profile(self, username: str, tab: str) -> None:
        em, spec = self.em, self.spec
        try:
            info = self.client.user_info(username)
        except LookupError:
            raise PermanentError(f"找不到 Instagram 用户 @{username}（账号不存在或已改名）") from None
        except RateLimited as e:
            raise RateLimitedError(f"Instagram 暂时限制了匿名访问，无法读取 @{username} 的主页（{e}）。"
                                   "请稍后再试，或导入 Cookie。") from None
        username = info.get("username") or username
        folder = user_dir(spec, username)
        only_reels = tab in ("reels", "reel")
        limit = spec.options.max_items
        em.log(f"匿名模式：读取 @{username} (id {info['id']}) 的"
               + ("Reels" if only_reels else "帖子") + (f"，最多 {limit} 个" if limit else "，全部"))

        o = spec.options
        gate = DateGate(o, em)
        gate.announce()
        posts = seen = 0
        complete = False
        streak = make_streak(spec, em, folder)
        depth = ListDepth()                                       # v0.13: how deep the grid got (rounds)
        try:
            for node in self.client.timeline(info["id"], f"https://www.instagram.com/{username}/"):
                seen += 1
                if only_reels and not (node.get("product_type") == "clips" or node.get("media_type") == 2):
                    depth.post(None)
                    continue
                code = node.get("code") or node.get("pk")
                dc = gate.check(day_str(node.get("taken_at")), ident=str(code))
                if dc == 1:
                    depth.post(None)
                    continue
                if dc == -1:
                    break
                n_files = n_existing = 0
                with guard(em, code):
                    n_files, n_existing = self._queue_post(node, folder)
                # (a post whose files failed in an earlier run is an old one, no new one on top)
                failed = n_existing < n_files and failed_before(em, folder, code)
                depth.post(ListDepth.had(n_files, n_existing, failed))
                if n_files:
                    posts += 1
                    if posts % 12 == 0:
                        em.log(f"已获取 {posts} 个帖子…")
                if limit and posts >= limit:
                    break
                if streak.update(n_files, n_existing):
                    break
            else:
                complete = True
        except RateLimited as e:
            self.dl.wait()
            # v0.13: the rate limit cut the grid at this depth (a round, common.finish_listing)
            listing_interrupted(em, folder, RateLimitedError(f"Instagram 限流（{e}）"), posts, "@" + username,
                                depth=depth, seen_posts=seen)
        except LISTING_ERRORS as e:
            # v0.11: a network error / changed API mid-grid (requests errors, 「接口已变化」): keep what we have
            self.dl.wait()
            if seen == 0 and isinstance(e, GraphQLServiceError) and not spec.cookies:
                # v0.16: the first grid page refused to an anonymous visitor: 「匿名访问受限」, a login problem
                tell_reason(em, "anon_refused")
                raise NeedLogin(ANON_REFUSED.format(user=username)) from e
            # (v0.16: Instagram's refusal of the rest of the grid is a cut at that depth, too)
            refused = as_engine_error(e).kind == ErrorKind.RATE_LIMITED or isinstance(e, GraphQLServiceError)
            cut = depth if refused else None
            listing_interrupted(em, folder, e, posts, "@" + username, depth=cut, seen_posts=seen)
        else:
            # 最多 N 个 / a date range looked at part of the grid only: the folder's marker stays
            finish_listing(em, folder, complete=True, partial=bool(gate.skipped or (limit and posts >= limit)))

        if seen == 0 and info.get("is_private"):
            raise NeedLogin(f"@{username} 是私密账号，只有登录并关注后才能下载，请导入 Cookie。")
        skipped = f"，{gate.skipped} 个不在日期范围内" if gate.skipped else ""
        if complete:
            em.log(f"匿名模式共获取 @{username} 的 {posts} 个帖子（已到主页末尾）{skipped}。"
                   "快拍 / 精选快拍需要登录 Cookie。")
        elif gate.stopped:
            em.log(f"日期筛选完成：获取了 @{username} 的 {posts} 个帖子（已到达起始日期）{skipped}。")
        elif streak.stopped:
            em.log(f"增量更新完成：检查了 @{username} 最新的 {posts} 个帖子{skipped}。")
        elif limit and posts >= limit:
            em.log(f"匿名模式获取了 @{username} 的 {posts} 个帖子（达到数量上限）{skipped}。")

    def _queue_post(self, media: dict, folder: Path) -> tuple[int, int]:
        """Queue the wanted files of one post -> (files queued, files that already existed)."""
        o = self.spec.options
        code = safe_name(str(media.get("code") or media.get("pk")), 40)
        day = day_str(media.get("taken_at"))
        can_mux = bool(self.spec.ffmpeg and os.path.exists(self.spec.ffmpeg))
        n_files = n_existing = 0
        for n, item in enumerate(media_items(media), 1):
            stem = f"{day}_{code}_{n}"
            if is_video(item):
                if not o.videos:
                    continue
                cap = height_cap(self.spec)
                plan = video_plan(item, can_mux, cap)
                if not plan:
                    self.em.warn(f"{code} 第 {n} 项没有可用的视频地址")
                    continue
                note_quality(self.em, cap, plan.get("q") or 0, plan.get("best_q") or 0)
                path = folder / f"{stem}.mp4"
                if plan["dash"]:
                    existed = self._add_dash(plan["dash"], plan["url"], path, plan.get("sizes"))
                else:
                    existed = self.dl.add(plan["url"], path)
            else:
                if not o.images:
                    continue
                url = best_image(item)
                if not url:
                    continue
                existed = self.dl.add(url, folder / f"{stem}{ext_from_url(url)}")
            n_files += 1
            n_existing += int(existed)
        if n_files and o.captions:
            self._caption(media, folder, f"{day}_{code}", code, day)
        return n_files, n_existing

    def _caption(self, media: dict, folder: Path, stem: str, code: str, day: str) -> None:
        """Write <stem>.txt from the post's caption (never overwrites, never counted)."""
        try:
            user = ((media.get("user") or media.get("owner") or {}).get("username")) or folder.name
            write_caption(folder, stem, platform="Instagram", author=f"@{user}", date=day,
                          url=f"https://www.instagram.com/p/{code}/", text=caption_text(media))
        except Exception as e:  # noqa: BLE001  (captions must never break a download)
            self.em.log(f"写入文案失败 {stem}: {type(e).__name__}: {e}", "debug")

    # ------------------------------------------------------------ DASH mux
    def _add_dash(self, dash, fallback, path: Path, sizes=None) -> bool:
        """DASH video (+ audio) through MediaDownloader + ffmpeg (common.dash_job); the
        progressive ``fallback`` URL is used when the mux fails.  ``sizes`` (the manifest's
        ``FBContentLength`` of both streams) lets the size cap decide before anything is fetched."""
        if sizes and size_cap(self.spec):
            self.dl.submit(dash_job, self.dl, self.spec.ffmpeg, dash[0], dash[1], fallback, path, sizes=sizes)
        else:
            self.dl.submit(dash_job, self.dl, self.spec.ffmpeg, dash[0], dash[1], fallback, path)
        return file_exists(path)

    # ------------------------------------------------------------ cookies
    def _run_gdl(self, spec, em, kind, ident, tab) -> bool:
        """Full coverage via gallery-dl when cookies are configured. True if anything was fetched.
        Captions and the date filter apply here too (``caption=`` / ``date_field=``)."""
        from .gdl_runner import run_gallery_dl

        opts = {
            "filename": GDL_POSTS,
            "videos": True if spec.options.videos else False,
            "stories": {"filename": GDL_STORIES},
            "highlights": {"filename": GDL_STORIES},
        }
        url = spec.url
        directory = None
        folder = None
        if kind == "profile":
            if not tab:
                opts["include"] = "posts,reels,stories,highlights"
                url = f"https://www.instagram.com/{ident}/"
            directory = [spec.platform, safe_name(ident, 60)]
            # saved / tagged posts are other people's: their listing never decides the author's marker
            folder = None if tab in LOGIN_TABS else Path(spec.out_dir) / spec.platform / safe_name(ident, 60)
        else:
            directory = [spec.platform, "{username|owner_id|category}"]
        em.log("使用 Cookie 调用 gallery-dl 下载（包含快拍 / 精选快拍）")
        before = em.ok + em.skip
        report: dict = {}
        try:
            status = run_gallery_dl(spec, em, url, extractor_opts={"instagram": opts}, directory=directory,
                                    caption=GDL_CAPTION,
                                    # posts/reels list newest first -> the date filter may stop paging
                                    date_field="date" if kind == "profile" else None, pinned_expr=GDL_PINNED,
                                    post_key_fields=("post_shortcode", "post_id", "media_id", "id"),
                                    incremental_folder=folder, instagram=True, report=report)
        except (NeedVerifyError, SoftBlockError, RateLimitedError):
            raise                                       # protection survives partial success; never an anonymous route
        except NeedLogin as e:
            em.warn(str(e))
            self._gdl_login = True
            return em.ok + em.skip > before
        except Exception as e:  # noqa: BLE001
            em.warn(f"gallery-dl 出错: {type(e).__name__}: {e}")
            self._gdl_error = e
            return em.ok + em.skip > before
        got = em.ok + em.skip > before
        self._gdl_private = bool(report.get("private"))
        if not got and (status or report.get("errors")):
            # (v0.16) gallery-dl logged errors and returned: the logged-in run failed, it did not just find nothing
            last = (report.get("errors") or [""])[-1]
            self._gdl_error = TransientError(f"gallery-dl：{last[:200]}" if last else f"gallery-dl 状态 {status}")
        return got
