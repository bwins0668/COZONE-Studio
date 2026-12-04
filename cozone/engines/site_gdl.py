"""New-platform engines on gallery-dl (v0.18, contract C4): :class:`GdlSiteEngine`, a base class that is configured,
not programmed.  A platform added by a descriptor (``core.platforms``, kernel 'gallery-dl') gets an engine like::

    class PinterestEngine(GdlSiteEngine):
        name = "pinterest"                              # the descriptor's key
        category = "pinterest"                          # gallery-dl's extractor category: ``opts()`` goes there
        directory = ["pinterest", "{board[owner][username]}", "{board[name]}"]
        texts = {**GdlSiteEngine.texts, "not_found": "Pin / 画板不存在、已删除或不公开"}

Rules (C4):

* 新平台引擎只配置、不打补丁: an engine sets what ``run_gallery_dl`` takes (``extractor_opts``, the directory and file
  name templates, the caption, the post keys, the child guard, ``guard=True``) and never patches gallery-dl - so
  ``gdl_compat.TABLES`` stays as it is and a kernel update is never refused because of a new platform.
* ID 里的下划线换成「-」: an id in a file name spells '_' as '-' (:func:`gdl_id`), '_' separates the date, the id and
  the number (``<YYYYMMDD>_<id>_<n>.<ext>``, the Asia/Shanghai day as everywhere: ``GDL_DAY``).
* Anonymous only: the task's cookies are dropped, nothing logs in, nothing probes.

What :meth:`GdlSiteEngine.run` does:

* a link of a kind it does not download (``kinds``; 'unknown' always) or a page with a tab ends PERMANENT before any
  request (``texts['unknown_page']`` / the worker's tab text);
* one ``run_gallery_dl`` with ``guard=True`` (the runaway guard), ``report`` and a child guard: a link to another
  built-in platform or to Meta that a job would follow is skipped (``sites.child_reason``; the platform's own links
  and file links on CDNs are followed);
* errors by the report's booleans - gallery-dl's own error classes, never its status bits (1.32.18 gives
  ``NotFoundError`` the bit 4 of every extraction error): ``not_found`` -> PERMANENT, ``challenge`` -> RATE_LIMITED,
  ``auth`` -> NEED_LOGIN (the worker turns it PERMANENT on a platform without a login), then what ``run_gallery_dl``
  raised from gallery-dl's log lines (a rate limit -> RATE_LIMITED, a login wall -> NEED_LOGIN), then a failed run
  that saved nothing -> TRANSIENT; a run that found nothing at all warns ``texts['nothing']``.

Overridable: :meth:`~GdlSiteEngine.normalize` (the link gallery-dl gets), :meth:`~GdlSiteEngine.opts` (the
extractor options), :meth:`~GdlSiteEngine.incremental_folder` (the folder whose ``.og_incomplete`` marker the run
reads), :meth:`~GdlSiteEngine.child_reason`.  The texts may name the platform as ``{label}``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from ..core import platforms as _registry
from ..core import sites as _sites
from ..core.errors import EngineError, LocalError, PermanentError, RateLimitedError, TransientError
from ..core.events import Emitter
from ..core.models import LinkKind, TaskSpec
from ..core.router import classify, safe_classify
from .base import Engine, safe_name
from .common import NeedLogin
from .gdl_runner import GDL_DAY, run_gallery_dl


def gdl_id(field: str = "id") -> str:
    """The gallery-dl format string of ``field`` as a file name spells an id: as text, '_' -> '-'."""
    return "{" + field + "!s:R_/-/}"


FILENAME = GDL_DAY + "_" + gdl_id() + "_{num}.{extension}"
# the texts of the base class ({label} = the platform's name); an engine replaces any of them
TEXTS = {
    "not_found": "{label}：内容不存在、已删除或不公开",
    "login": "此 {label} 内容需要登录，仅支持匿名下载公开内容",
    "rate": "{label} 请求过于频繁，暂时限制了访问",
    "challenge": "{label} 要求人机验证，拦截了这次请求：按限流处理，稍后再试",
    "nothing": "{label}：没有找到可下载的内容",
    "unknown_page": "暂不支持下载 {label} 的这个页面，未下载任何内容（请粘贴单个作品、主页或合集的链接）",
    # (not one of C4's six: what a run that failed without a known reason says)
    "failed": "{label} 请求失败：网络错误或返回了无法解析的数据，未获取到任何文件（稍后会自动重试）",
}


class GdlSiteEngine(Engine):
    """The gallery-dl engine of a new platform (module docstring); a subclass sets the class attributes below."""

    name = ""                           # the platform key (descriptor, task platform, top folder)
    category = ""                       # gallery-dl's extractor category ('' = ``name``): where ``opts()`` goes
    directory = None                    # gallery-dl directory list, or callable(route, spec) -> list; None = default
    filename = FILENAME                 # gallery-dl file name template
    caption: Optional[dict] = None      # ``run_gallery_dl``'s ``caption`` (None = no .txt)
    date_field = "date"                 # the post's datetime field (the date range of a listing)
    post_keys = ("id",)                 # what tells two posts apart (the 「连续已有」 streak)
    kinds = (LinkKind.SINGLE.value, LinkKind.PROFILE.value, LinkKind.COLLECTION.value)
    texts = TEXTS

    # ------------------------------------------------------------ configuration hooks
    @property
    def label(self) -> str:
        return _registry.label(self.name)

    def text(self, key: str) -> str:
        """``texts[key]`` (the base text when the engine has none) with ``{label}`` filled in."""
        return str(self.texts.get(key) or TEXTS[key]).replace("{label}", self.label)

    def normalize(self, route) -> str:
        """The link gallery-dl is given (default: the route's)."""
        return route.url

    def opts(self, spec: TaskSpec) -> dict:
        """gallery-dl options of the extractor category (``category``) for this task."""
        return {}

    def incremental_folder(self, spec: TaskSpec, route) -> Optional[Path]:
        """The folder whose ``.og_incomplete`` marker the run reads and settles: by default a profile's
        ``<out>/<key>/<ident>`` (right when ``directory`` names the author folder after the link's handle), None
        for anything else.  Override it when the files land elsewhere (a board's own folder)."""
        if route.kind.value != LinkKind.PROFILE.value or not route.ident:
            return None
        return Path(spec.out_dir) / self.name / safe_name(route.ident, 60)

    def child_reason(self, url: str) -> str:
        """The child guard: why a link a job would follow is skipped ('' = followed).  Links to another built-in
        platform or to Meta are never followed (``sites.child_reason``); this platform's own links are."""
        why = _sites.child_reason(url)
        if not why or why == _sites.REASON_BAD_LINK:
            return ""                   # (gallery-dl's own pseudo links pass, as without a guard)
        s = str(url or "").strip()
        s = s[5:] if s[:5].lower() == "ytdl:" else s
        try:
            r = safe_classify(s)
            host = urlparse(s if "://" in s else "https://" + s).hostname or ""
        except ValueError:
            return why
        return "" if (r.platform.value == self.name or _registry.host_owner(host) == self.name) else why

    # ------------------------------------------------------------ the run
    def run(self, spec: TaskSpec, em: Emitter) -> None:
        route = classify(spec.url)
        if route.tab:
            from ..core.worker import tab_error

            raise tab_error(route)
        if route.platform.value != self.name or route.kind.value not in self.kinds:
            raise PermanentError(self.text("unknown_page"))
        spec.cookies = {}                               # anonymous: no cookies, no login
        url = self.normalize(route)
        listing = route.kind.value != LinkKind.SINGLE.value
        directory = self.directory(route, spec) if callable(self.directory) else self.directory
        opts = dict(self.opts(spec) or {})
        report: dict = {}
        before = em.ok + em.skip
        em.log(f"{self.label}：{url}")
        try:
            status = run_gallery_dl(
                spec, em, url,
                extractor_opts={self.category or self.name: opts} if opts else None,
                directory=list(directory) if directory else None,
                filename=self.filename,
                caption=self.caption,
                date_field=self.date_field if (listing and self.date_field) else None,
                post_key_fields=tuple(self.post_keys),
                incremental_folder=self.incremental_folder(spec, route),
                report=report,
                child_guard=self.child_reason,
                guard=True,
            )
        except LocalError:
            raise                                       # this machine's problem: as it is
        except (NeedLogin, RateLimitedError, PermanentError) as e:
            raise self.judge(report, e) from e
        if em.ok + em.skip - before:
            return
        err = self.judge(report, None, status)
        if err is not None:
            raise err
        em.warn(self.text("nothing"))

    def judge(self, report: dict, err: Optional[BaseException] = None, status: int = 0) -> Optional[EngineError]:
        """The error of a run that saved nothing: the report's booleans first (gallery-dl's own error classes), then
        what ``run_gallery_dl`` raised (its log-line hints), then a failed run (``status``) -> TRANSIENT; None = it
        simply found nothing."""
        if report.get("not_found"):
            return PermanentError(self.text("not_found"))
        if report.get("challenge"):
            return RateLimitedError(self.text("challenge"))
        if report.get("auth") or isinstance(err, NeedLogin):
            return NeedLogin(self.text("login"))
        if isinstance(err, RateLimitedError):
            return RateLimitedError(self.text("rate"))
        if isinstance(err, PermanentError):
            return PermanentError(self.text("not_found"))
        if isinstance(err, EngineError):
            return err
        if status:
            return TransientError(self.text("failed"))
        return None
