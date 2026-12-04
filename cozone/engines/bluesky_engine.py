"""Bluesky engine (v0.17, the first platform added by a descriptor: core/platforms.py).

gallery-dl's Bluesky extractor through ``run_gallery_dl``: anonymous, the public API only (api.bsky.app), never a
login or a cookie, one task at a time (the descriptor: 1 at a time, 1 s between requests, no probe).

* A profile (bsky.app/profile/<handle>) downloads the author's own posts with media - reposts are left out, a quoted
  post is not followed - into ``bluesky\\<handle>``, with the incremental per-post streak of 「只补新内容」 and the
  date range; a post link (…/post/<rkey>) downloads that post.  The other pages (喜欢 / 列表 / 搜索 …) never reach
  the engine (the router names them, the worker refuses them).
* Files: ``<YYYYMMDD>_<post id>_<n>.<ext>`` (the Asia/Shanghai day, as everywhere), a caption .txt per post.
* Errors by what the API said: not found / deleted, a page that needs an account (Bluesky can require one for an
  account's posts), a rate limit, the network.

Tests only: ``API_SERVER`` points the extractor at a fake XRPC server on 127.0.0.1.
"""
from __future__ import annotations

import re
from pathlib import Path

from ..core.errors import PermanentError, RateLimitedError, TransientError
from ..core.events import Emitter
from ..core.models import LinkKind, TaskSpec
from ..core.router import classify
from .base import Engine, safe_name
from .common import NeedLogin
from .gdl_runner import GDL_DAY, run_gallery_dl

KEY = "bluesky"
FILENAME = GDL_DAY + "_{post_id}_{num}.{extension}"
CAPTION = {
    "stem": GDL_DAY + "_{post_id}",
    "text": "{text}",
    "author": "{author[displayName]} (@{author[handle]})",
    "date": GDL_DAY,
    "url": "https://bsky.app/profile/{author[handle]}/post/{post_id}",
    "extra": {"点赞": "{likeCount}", "转发": "{repostCount}"},
}
NOT_A_PAGE = "暂不支持下载 Bluesky 的这个页面，未下载任何内容（请粘贴主页或单条帖子的链接）"
GONE_TEXT = "Bluesky 账号或帖子不存在或已删除。"
LOGIN_TEXT = "此 Bluesky 内容需要登录，仅支持匿名下载公开内容。"
RATE_TEXT = "Bluesky 请求过于频繁，暂时限制了访问。"
NET_TEXT = "Bluesky 请求失败：网络错误或返回了无法解析的数据，未获取到任何文件（稍后会自动重试）。"
NOTHING_TEXT = "Bluesky: 没有找到可下载的内容"
NOTHING_RANGE = "Bluesky: 所选日期范围内没有可下载的作品"
_GONE = re.compile(r"\b404\b|NotFound|not found|could not find|Unable to resolve handle|"
                   r"InvalidRequest: Profile|deleted|Account(?:Deactivated|Takedown)|RecordNotFound", re.I)
_LOGIN = re.compile(r"\b40[13]\b|AuthMissing|AuthRequired|AuthenticationRequired|InvalidToken|ExpiredToken|"
                    r"BlockedActor|BlockedByActor", re.I)
_RATE = re.compile(r"\b429\b|RateLimitExceeded|Too Many Requests|rate.?limit", re.I)


class BlueskyEngine(Engine):
    name = KEY
    API_SERVER = ""          # tests only: the fake XRPC server ('' = gallery-dl's default, the public API)

    def run(self, spec: TaskSpec, em: Emitter) -> None:
        o = spec.options
        r = classify(spec.url)
        if r.platform.value != KEY or r.tab or r.kind not in (LinkKind.PROFILE, LinkKind.SINGLE):
            raise PermanentError(NOT_A_PAGE)
        spec.cookies = {}                               # anonymous: the public API only
        url = r.url
        profile = r.kind == LinkKind.PROFILE
        opts = {"videos": bool(o.videos), "quoted": False, "reposts": False}
        if self.API_SERVER:
            opts["api-server"] = self.API_SERVER
        if o.timeout:
            opts["timeout"] = o.timeout
        folder = Path(spec.out_dir) / KEY / safe_name(r.ident, 80) if profile else None
        em.log(f"Bluesky: {url}")
        before = em.ok + em.skip
        report: dict = {}
        try:
            status = run_gallery_dl(
                spec, em, url,
                extractor_opts={KEY: opts},
                directory=[KEY, "{author[handle]}"],
                filename=FILENAME,
                caption=CAPTION,
                date_field="date" if profile else None,
                post_key_fields=("post_id",),
                incremental_folder=folder,
                report=report,
            )
        except NeedLogin as e:
            raise PermanentError(LOGIN_TEXT) from e
        except PermanentError as e:
            raise PermanentError(GONE_TEXT + _api_said(str(e))) from e
        except RateLimitedError as e:
            raise RateLimitedError(RATE_TEXT) from e
        if em.ok + em.skip - before:
            return
        said = " ".join(report.get("errors") or ())
        if _RATE.search(said):
            raise RateLimitedError(RATE_TEXT)
        if _LOGIN.search(said) or status & 16:
            raise PermanentError(LOGIN_TEXT)
        if _GONE.search(said) or (status & 8 and not status & 4):
            raise PermanentError(GONE_TEXT + _api_said(said))
        if status:
            raise TransientError(NET_TEXT)
        em.warn(NOTHING_RANGE if profile and (o.date_from or o.date_to) else NOTHING_TEXT)


def _api_said(text: str) -> str:
    """What the API said ('InvalidRequest: Profile not found'), for the message; '' when nothing useful."""
    m = re.search(r"\('([^']{1,120})'\)", text or "")
    return f"（{m.group(1)}）" if m else ""
