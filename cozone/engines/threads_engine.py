"""Threads (threads.com / threads.net) engine — plain HTTP, no login needed for public content.

* single post:  embedded JSON of the post page (fallback: anonymous GraphQL target query)
* profile:      anonymous GraphQL pagination of the profile "Threads" tab (25 threads / page)
* images:       largest candidate; videos: best DASH representation muxed with ffmpeg when it is
                larger than the progressive MP4 (Threads' progressive files are capped ~720p)
* files:        <out>/threads/<user>/<YYYYMMDD>_<code>_<n>.<ext>   (reposts: ..._<n>_repost.<ext>)
                dates are Asia/Shanghai days (``common.day_str``)

Reposts that appear in the Threads tab are skipped (a single repost link downloads the original).
Quote posts: a single link (v0.13) also downloads the quoted post's media - into the quoted author's folder, named
like a download of that author's profile (its own code and date, its own caption), never a work the user deleted
from the library (``base.secondary_deleted``); profile listings save a quote post's own media only (quotes are not
expanded, like reposts).
* captions:     options.captions writes <YYYYMMDD>_<code>.txt (caption.text + author/date/link)
* date filter:  options.date_from / date_to apply to profile listings (newest first); pinned posts
                (``is_pinned_to_profile`` or the first 3 entries) that are older are only skipped,
                later older posts stop paging
* v0.11:        a network error while paging goes through ``listing_interrupted`` (files kept, task
                incomplete) instead of escaping and failing the whole task
* v0.13:        a profile cut by a rate limit (429) reports how deep it got (``common.ListDepth``, the v0.12 rounds:
                a listing stuck at the same depth is scanned in full every 7 days only) and cools Threads down
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from ..core.errors import ErrorKind
from ..core.router import classify
from . import th_api as api
from .base import (Engine, MediaDownloader, ext_from_url, file_exists, height_cap, make_session, note_quality,
                   safe_name, secondary_deleted, size_cap, user_dir, write_caption)
from .common import (DateGate, ListDepth, NeedLogin, PermanentError, RateLimitedError, TransientError,
                     as_engine_error, dash_job, day_str, failed_before, finish_listing, guard, listing_interrupted,
                     make_streak)

CDN_HEADERS = {"Referer": api.BASE + "/", "Origin": api.BASE}
QUOTE_GONE_NOTE = "被引用的帖子已删除或不公开，无法获取：只下载这条帖子自己的图片 / 视频"


def close_quietly(obj) -> None:
    fn = getattr(obj, "close", None)
    if callable(fn):
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass


def on_disk(folder):
    """v0.13: an author folder as the download folder already spells it (a link's @Name vs the post's name: one folder
    on Windows, but the library keys folders by their spelling - see x_engine.on_disk)."""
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


class ThreadsEngine(Engine):
    name = "threads"

    def run(self, spec, em):
        route = classify(spec.url)
        self.spec, self.em = spec, em
        self.dl = None
        self.session = make_session(spec, headers={"Accept-Language": "en-US,en;q=0.9"})
        try:
            # cookies exported from the old threads.net domain also work for threads.com
            for c in list(self.session.cookies):
                if c.domain.lstrip(".").endswith("threads.net"):
                    self.session.cookies.set(c.name, c.value, domain=".threads.com", path=c.path or "/")
            self.logged = any(c.name == "sessionid" and "threads" in c.domain for c in self.session.cookies)
            self.client = api.Client(self.session, spec.options.timeout, em.log)
            self.dl = MediaDownloader(spec, em, self.session)
            self.posts = 0
            try:
                if route.kind.value == "single":
                    self._single(route.ident, spec.url)
                elif route.kind.value == "profile":
                    self._profile(route.ident)
                else:
                    raise PermanentError("无法识别的 Threads 链接（支持 /@用户名 与 /@用户名/post/代码）")
            finally:
                self.dl.wait()
        finally:
            close_quietly(self.dl)
            close_quietly(self.session)

    # ------------------------------------------------------------------ helpers
    def _login_hint(self) -> str:
        return "（已提供的 cookies 可能已失效，请重新导出）" if self.logged else "（可在设置中提供 Threads/Instagram cookies 后重试）"

    def _wanted(self, post: dict) -> bool:
        """``post`` has a media file this task downloads (images / videos options)."""
        o = self.spec.options
        return any((m["kind"] == "image" and o.images) or (m["kind"] == "video" and o.videos)
                   for m in api.media_of(post))

    def _queue_post(self, post: dict, folder: Path, repost: bool = False, carried: bool = False) -> tuple[int, int]:
        """Queue every wanted media file of ``post`` -> (files queued, files that already existed).  ``carried``
        (v0.13): a post the task only carries along (a quoted post) - a file or caption of a work the user deleted
        from the library is skipped (``secondary_deleted``), never queued."""
        opts = self.spec.options
        cap = height_cap(self.spec)
        can_mux = bool(self.spec.ffmpeg and os.path.exists(self.spec.ffmpeg))
        media = api.media_of(post, cap, can_mux) if cap else api.media_of(post)
        wanted = [(m["kind"] == "image" and opts.images) or (m["kind"] == "video" and opts.videos) for m in media]
        if not any(wanted):
            return 0, 0
        day = day_str(post.get("taken_at") or 0)
        code = safe_name(str(post.get("code") or post.get("pk")), 40)
        suffix = "_repost" if repost else ""
        queued = existing = 0
        for n, (m, want) in enumerate(zip(media, wanted, strict=True), 1):
            if not want:
                continue  # keep numbering stable regardless of the image/video filters
            if m["kind"] == "video":
                path = folder / f"{day}_{code}_{n}{suffix}.mp4"
                if carried and secondary_deleted(path, self.em):
                    continue
                note_quality(self.em, cap, m.get("q") or 0, m.get("best_q") or 0)
                existing += int(self._queue_video(m, path))
            else:
                path = folder / f"{day}_{code}_{n}{suffix}{ext_from_url(m['url'], '.jpg')}"
                if carried and secondary_deleted(path, self.em):
                    continue
                existing += int(self.dl.add(m["url"], path, CDN_HEADERS))
            queued += 1
        if opts.captions and not (carried and (not queued or secondary_deleted(folder / f"{day}_{code}.txt",
                                                                               self.em))):
            self._caption(post, folder, f"{day}_{code}", day, repost)
        return queued, existing

    def _caption(self, post: dict, folder: Path, stem: str, day: str, repost: bool) -> None:
        """Write <stem>.txt from the post's caption (never overwrites, never counted)."""
        try:
            user = (post.get("user") or {}).get("username") or "unknown"
            code = post.get("code") or post.get("pk")
            text = (post.get("caption") or {}).get("text") or ""
            extra = {"转发": "是"} if repost else None
            write_caption(folder, stem, platform="Threads", author=f"@{user}", date=day,
                          url=f"{api.BASE}/@{user}/post/{code}", text=text, extra=extra)
        except Exception as e:  # noqa: BLE001  (captions must never break a download)
            self.em.log(f"写入文案失败 {stem}: {type(e).__name__}: {e}", "debug")

    def _queue_video(self, m: dict, path: Path) -> bool:
        """DASH (best representation + audio, muxed by ffmpeg through ``common.dash_job``) when it
        beats the progressive MP4, else the progressive file; the MP4 is the fallback either way."""
        if not m.get("dash") or not self.spec.ffmpeg or not os.path.exists(self.spec.ffmpeg):
            return self.dl.add(m["url"], path, CDN_HEADERS)
        dash = m["dash"]
        label = (f"DASH 画质 {dash['q']}p (长边 {dash['long']}px)" if height_cap(self.spec)
                 else f"DASH 最高画质 (长边 {dash['long']}px)")
        if dash.get("sizes") and size_cap(self.spec):
            self.dl.submit(dash_job, self.dl, self.spec.ffmpeg, dash["video"], dash.get("audio"), m["url"], path,
                           CDN_HEADERS, label, sizes=dash["sizes"])
        else:
            self.dl.submit(dash_job, self.dl, self.spec.ffmpeg, dash["video"], dash.get("audio"), m["url"], path,
                           CDN_HEADERS, label)
        return file_exists(path)

    # ------------------------------------------------------------------ single post
    def _single(self, code: str, url: str) -> None:
        if "/t/" in url or not url.startswith(api.BASE):
            url = f"{api.BASE}/t/{code}"   # normalises threads.net and /t/ links
        html, final = self.client.get_page(url)
        if "/login" in final and "/post/" not in final:
            raise NeedLogin("Threads 要求登录才能查看该帖子，可能是私密账号或已删除" + self._login_hint())
        post = api.find_post(api.sjs_blobs(html), code)
        if post is None:
            pre = api.preloader(html, api.Q_POST)
            doc = (pre or {}).get("queryID") or api.Client.cached_doc(api.Q_POST)
            variables = dict((pre or {}).get("variables") or {})
            variables["postID"] = variables.get("postID") or api.code_to_pk(code)
            try:
                media = self.client.graphql(doc, variables, api.Q_POST)["data"].get("media")
                if media and media.get("code") == code:
                    post = media
            except api.ApiError as e:
                if e.rate_limited:
                    raise RateLimitedError(f"Threads 请求过于频繁（{e}），请稍后再试") from None
                self.em.warn(f"GraphQL 获取帖子失败: {e}")
        if post is None:
            raise NeedLogin("无法匿名获取该 Threads 帖子（私密、已删除或需要登录）" + self._login_hint())
        user = (post.get("user") or {}).get("username") or "unknown"
        folder = on_disk(user_dir(self.spec, user))
        si = api.share_info(post)
        target = post
        if si.get("reposted_post"):
            target = si["reposted_post"]
        n, _ = self._queue_post(target, folder, repost=target is not post)
        self.em.log(f"@{user} · {code}: {n} 个媒体文件")
        quoted = self._quoted(post, si) if target is post else False
        if n == 0 and not quoted:
            self.em.warn("该帖子没有可下载的图片/视频（纯文字帖或已被过滤）")

    def _quoted(self, post: dict, si: dict) -> bool:
        """v0.13: the post quoted by single post ``post``: its files are queued into the quoted author's folder, named
        like a download of that author's profile (``carried``: a work deleted from the library stays away).  -> it has
        files this task wants (queued, or skipped as deleted from the library: the log says so, no warning)."""
        q = si.get("quoted_post") or si.get("quoted_attachment_post")
        quser = ((q.get("user") or {}).get("username") or "") if isinstance(q, dict) else ""
        if not (isinstance(q, dict) and api.is_post(q) and quser and q.get("code") != post.get("code")):
            if si.get("quoted_attachment_post_unavailable"):
                self.em.log(QUOTE_GONE_NOTE)
            return False
        if not self._wanted(q):
            return False
        n, _ = self._queue_post(q, on_disk(user_dir(self.spec, quser)), carried=True)
        self.em.log(f"引用的帖子：@{quser} · {q.get('code')}: {n} 个媒体文件（存到 @{quser} 的文件夹）")
        return True

    # ------------------------------------------------------------------ profile
    def _profile(self, username: str) -> None:
        spec, em = self.spec, self.em
        html, final = self.client.get_page(f"{api.BASE}/@{username}")
        if "/login" in final:
            raise NeedLogin(f"无法匿名访问 @{username}：账号不存在、为私密账号，或 Threads 要求登录" + self._login_hint())
        pre = api.preloader(html, api.Q_PROFILE_DIRECT)
        if not pre:
            raise NeedLogin(f"未在 @{username} 主页中找到帖子数据，Threads 可能要求登录" + self._login_hint())
        base_vars = dict(pre.get("variables") or {})
        user_id = str(base_vars.get("userID") or "")
        blobs = api.sjs_blobs(html)
        embedded = api.find_media_data(blobs)
        if api.is_private(html) and not (embedded and embedded.get("edges")):
            raise NeedLogin(f"@{username} 是私密账号，需要已关注该账号的登录 cookies")
        folder = on_disk(user_dir(spec, username))
        limit = spec.options.max_items
        pause = max(float(spec.options.sleep or 0), 1.0)

        seen: set[str] = set()
        threads_seen = 0
        stats = {"text": 0, "reposts": 0}
        streak = make_streak(spec, em, folder)
        gate = DateGate(spec.options, em)
        gate.announce()
        depth = ListDepth()                       # v0.13: how deep the listing got (rounds)

        def handle(edges: list) -> bool:
            """Process a page of edges; returns False once max_items is reached,
            the incremental update found nothing new, or the date filter reached date_from."""
            nonlocal threads_seen
            for edge in edges:
                items = ((edge or {}).get("node") or {}).get("thread_items") or []
                if items:
                    threads_seen += 1
                for ti in items:
                    post = (ti or {}).get("post") or {}
                    code = post.get("code")
                    if not code or code in seen:
                        continue
                    seen.add(code)
                    if user_id and str((post.get("user") or {}).get("pk")) != user_id:
                        continue
                    # date filter on the listing order (a repost is dated by the repost itself)
                    pinned = bool((((post.get("text_post_app_info") or {}).get("pinned_post_info") or {})
                                   .get("is_pinned_to_profile")))
                    dc = gate.check(day_str(post.get("taken_at")), pinned=pinned, ident=str(code))
                    if dc == 1:
                        depth.post(None)
                        continue
                    if dc == -1:
                        return False
                    if api.share_info(post).get("reposted_post"):
                        stats["reposts"] += 1
                        depth.post(None)
                        continue
                    if limit is not None and self.posts >= limit:
                        return False
                    n_files = n_existing = 0
                    with guard(em, code):
                        n_files, n_existing = self._queue_post(post, folder)
                    # (a post whose files failed in an earlier run is an old one, no new one on top)
                    failed = n_existing < n_files and failed_before(em, folder, code)
                    depth.post(ListDepth.had(n_files, n_existing, failed))
                    if n_files:
                        self.posts += 1
                    else:
                        stats["text"] += 1
                    if streak.update(n_files, n_existing):
                        return False
            return limit is None or self.posts < limit

        doc = api.Client.cached_doc(api.Q_PROFILE_REFETCH)
        rediscovered = False
        cursor, page = None, 0
        complete = False
        while True:
            variables = dict(base_vars)
            variables.update(first=25, after=cursor, before=None, last=None)
            variables.setdefault("allow_page_info_for_lox_user", True)
            try:
                md = self.client.graphql(doc, variables, api.Q_PROFILE_REFETCH)["data"]["mediaData"]
            except OSError as e:
                # v0.11: a network error (requests exceptions are OSErrors): keep what we have and mark the
                # listing incomplete; nothing yet -> the task fails and the scheduler retries
                self.dl.wait()
                cut = depth if as_engine_error(e).kind == ErrorKind.RATE_LIMITED else None
                listing_interrupted(em, folder, e, self.posts, "@" + username, depth=cut)
                break
            except (api.ApiError, KeyError, TypeError) as e:
                if isinstance(e, api.ApiError) and e.rate_limited:
                    # 429: nothing yet -> let the scheduler cool the platform down; otherwise keep
                    # what we have but never treat this run as "caught up" (v0.13: the cut's depth is a round)
                    self.dl.wait()
                    listing_interrupted(em, folder, RateLimitedError(f"Threads 限流（{e}）"), self.posts,
                                        "@" + username, depth=depth)
                    break
                if page == 0 and not rediscovered:
                    rediscovered = True
                    em.warn(f"分页接口失败（{e}），尝试更新 doc_id …")
                    new = self.client.discover_doc(html, api.Q_PROFILE_REFETCH, skip=doc)
                    if new:
                        em.log(f"新的 doc_id: {new}")
                        doc = new
                        continue
                if page == 0:
                    em.warn("无法分页，仅下载主页内嵌的前几条帖子" + ("" if self.logged else "；提供 cookies 可能获取更多"))
                    if embedded:
                        handle(embedded.get("edges") or [])
                    if not self.posts and not embedded:
                        raise TransientError(f"Threads 分页接口失败（{e}）") from None
                    finish_listing(em, folder, complete=False, reason=f"分页接口失败: {e}")
                else:
                    self.dl.wait()
                    listing_interrupted(em, folder, TransientError(f"第 {page + 1} 页获取失败: {e}"), self.posts,
                                        "@" + username)
                break
            page += 1
            edges = md.get("edges") or []
            before = len(seen)
            go_on = handle(edges)
            info = md.get("page_info") or {}
            em.log(f"第 {page} 页: {len(edges)} 条串文，累计 {threads_seen} 条，含媒体帖子 {self.posts} 条")
            cursor = info.get("end_cursor")
            if not go_on or not info.get("has_next_page") or not cursor or len(seen) == before:
                if go_on and page > 0 and not info.get("has_next_page"):
                    em.log("已到达主页末尾")
                elif streak.stopped:
                    em.log(f"增量更新完成：检查了 @{username} 最新的 {threads_seen} 条串文。")
                complete = True
                break
            time.sleep(pause)
        if complete:
            # 最多 N 条 / a date range looked at part of the profile only: the folder's marker stays
            finish_listing(em, folder, complete=True, partial=bool(gate.skipped or (limit and self.posts >= limit)))

        if page == 0 and threads_seen == 0 and not self.posts:
            if api.is_private(html):
                raise NeedLogin(f"@{username} 是私密账号，需要已关注该账号的登录 cookies")
        em.log(f"@{username}: 共扫描 {threads_seen} 条串文，{self.posts} 条含媒体，"
               f"{stats['text']} 条无可下载媒体（纯文字或被过滤）"
               + (f"，转发 {stats['reposts']} 条已跳过" if stats["reposts"] else "")
               + (f"，{gate.skipped} 条不在日期范围内" if gate.skipped else ""))
