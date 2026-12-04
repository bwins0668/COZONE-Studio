"""TikTok engine.

Uses gallery-dl's TikTok extractors (in-process via run_gallery_dl). They work
anonymously: gallery-dl solves TikTok's JS challenge itself, pages through
creator/item_list for profiles and handles photo/slideshow posts (all images +
background audio). Video URLs come from ``bitrateInfo``/``playAddr`` which are
the un-watermarked streams, highest bitrate first.

yt-dlp's TikTok extractor needs curl_cffi impersonation to get past the same
challenge, so it is not used here.

Since v0.6 gallery-dl only resolves the post list (gdl_runner); the files themselves go through
the shared MediaDownloader with the extractor session's cookies / headers (speed limit, resume,
dry-run), gallery-dl's own downloader being the fallback for a 401/403/404.

Caps (v0.8): ``options.max_height`` picks the ``bitrateInfo`` gear (PlayAddr Width x Height, short side)
not above the cap - only that gear's mirrors are used (``gdl_runner.quality_patches``);
``options.max_file_mb`` uses the gear's ``DataSize`` up front, else the Content-Length.

Subscription checks (v0.9, ``gdl_runner.TiktokListing``): with 「只补新内容」 a listed post whose files all exist
already is checked against its creator/item_list entry instead of requesting its page, and paging stops as soon
as the listing settles the streak -- a "nothing new" check takes ~4 s instead of ~30 s (profile page + one
listing page).  New / partially downloaded posts are requested and downloaded exactly as before.
v0.11: full scans (「只补新内容」 off, or forced by a folder marker) use the same listing check -- every listing
page is still fetched, but a post that is complete on disk (or deleted from the library) needs no post page.
Anonymous tasks keep TikTok's visitor cookies (ttwid, tt_chain_token, msToken, tt_csrf_token) between tasks
(``core/visitor.py``); never with the user's own cookies.

v0.11 (gdl_runner): a post page that fails counts as 「失败 N」; a full profile listing is compared with the
profile's video count (「TikTok 列出 N / 共 M」; clearly fewer while anonymous -> 「TikTok 未登录只列出 N / M 个作品」,
task incomplete, marker ``cap``).  Live 2026-11-03, anonymous @nasa (2 dry-runs): creator/item_list returned all
62 posts in 5 pages (15 x 4 + 2) and ``videoCount`` was 62 -- no cap below 75 with this account, so the reported
~75 cut could not be reproduced here and the listing is not continued by other means.  With nothing downloaded,
gallery-dl status 1 / 128 (unexpected error, bad JSON, network) is a TRANSIENT failure, not 「风控」.
"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

from ..core.events import Emitter
from ..core.models import TaskSpec
from .base import Engine, safe_name
from .common import NeedLogin, PermanentError, RateLimitedError, TransientError
from .gdl_runner import GDL_DAY, run_gallery_dl

ROOT = "https://www.tiktok.com"
# dates are Asia/Shanghai days (GDL_DAY), like every other engine
FILENAME = GDL_DAY + "_{id}{num:?_//>02}_{title[b:60]}.{extension}"
# one .txt per post, same prefix as the media files (minus the per-image _NN)
CAPTION = {
    "stem": GDL_DAY + "_{id}_{title[b:60]}",
    "text": "{desc}",
    "author": "{author[nickname]} (@{user})",
    "date": GDL_DAY,
    "url": "https://www.tiktok.com/@{user}/video/{id}",
    "extra": {"音乐": "{music[title]} - {music[authorName]}", "点赞": "{stats[diggCount]}"},
}
# TikTok item structs carry isPinnedItem for pinned posts (shown first regardless of age)
PINNED = "locals().get('isPinnedItem')"


def _normalize(url: str) -> str:
    """Map every accepted TikTok URL form onto one gallery-dl understands."""
    u = urlparse(url if "://" in url else "https://" + url)
    parts = [p for p in u.path.split("/") if p]
    if len(parts) >= 3 and parts[0].startswith("@") and parts[1] in ("video", "photo"):
        return f"{ROOT}/{parts[0]}/{parts[1]}/{parts[2]}"
    if len(parts) >= 2 and parts[0] in ("v", "video"):
        vid = parts[1].split(".")[0]
        return f"{ROOT}/@/video/{vid}"
    if len(parts) >= 3 and parts[0] == "share" and parts[1] in ("video", "photo"):
        return f"{ROOT}/@/video/{parts[2]}"
    if parts and parts[0].startswith("@"):
        return f"{ROOT}/{parts[0]}"
    return url


class TikTokEngine(Engine):
    name = "tiktok"

    def run(self, spec: TaskSpec, em: Emitter) -> None:
        o = spec.options
        url = _normalize(spec.url)
        is_profile = bool(re.fullmatch(r"https://www\.tiktok\.com/@[\w.-]+", url))

        tk = {
            "videos": bool(o.videos),
            "photos": bool(o.images),
            "audio": bool(o.images),       # background music of photo posts
            "covers": False,
        }
        # Keep the default include ("avatar,posts"): when the posts extractor
        # runs without the avatar step first, TikTok answers every post page
        # with 403 (anonymous session state differs). Just don't save the avatar.
        tk["image-filter"] = "type == 'video'" if not o.images else "type != 'avatar'"
        if is_profile:
            if o.max_items and not (o.date_from or o.date_to):
                # stop paging the item list early instead of fetching everything
                # (not with a date range: it would count posts outside the range;
                # gdl_runner then limits accepted posts and aborts paging itself)
                tk["tiktok-range"] = f"1-{o.max_items}"
        if o.timeout:
            tk["timeout"] = o.timeout

        em.log(f"TikTok: {url}")
        before = em.ok + em.skip
        folder = None
        if is_profile:
            folder = Path(spec.out_dir) / spec.platform / safe_name(url.rsplit("/@", 1)[-1], 60)
        status = run_gallery_dl(
            spec, em, url,
            extractor_opts={"tiktok": tk},
            directory=[spec.platform, "{user|author[uniqueId]|id}"],
            filename=FILENAME,
            caption=CAPTION,
            # profiles list newest first -> date filter can stop paging; a single post is never filtered
            date_field="date" if is_profile else None, pinned_expr=PINNED,
            # a photo post = many files, one post: the incremental streak counts posts (by id)
            post_key_fields=("id",), incremental_folder=folder,
        )
        got = em.ok + em.skip - before
        if got == 0:
            # gallery-dl status bits: 4 = HTTP/download error, 8 = not found, 16 = authentication,
            # 1 = unexpected error / bad JSON, 128 = network (OSError)
            if status & 16:
                raise NeedLogin("TikTok 要求登录才能查看该内容（私密账号或受限内容），请在设置中提供 Cookie 后重试。")
            if status & 8 and not status & 4:
                raise PermanentError("TikTok 内容不存在或已删除（账号/作品不可用）。")
            if status & 4:
                raise TransientError("TikTok 请求失败：未获取到任何文件（可能被地区限制或请求被拦截，"
                                     "可尝试设置代理或提供 Cookie）。")
            if status & (1 | 128):
                # v0.11: a network error or an unreadable answer is no risk control (no platform cooldown)
                raise TransientError("TikTok 请求失败：网络错误或返回了无法解析的数据，未获取到任何文件"
                                     "（稍后会自动重试；如果一直失败，可尝试设置代理）。")
            if status:
                raise RateLimitedError("TikTok 未返回任何内容（可能触发了风控，请稍后再试、设置代理或提供 Cookie）。")
            if is_profile and (o.date_from or o.date_to):
                em.warn("TikTok: 所选日期范围内没有可下载的作品")
                return
            em.warn("TikTok: 没有找到可下载的内容")
