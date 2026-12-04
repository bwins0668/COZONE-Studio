"""「其他网站」 engine (v0.17, C5): the download of a link core/sites.py judged.

* The link is judged once more, offline, before any request (``sites.match``): a task the window accepted while the
  matcher was still loading (``undecided``) is decided here; every refusal ends PERMANENT with its reason.
* gallery-dl first (when it knows the site): ``run_gallery_dl`` with the folder ``sites\\<site>\\<author>``
  (``<site>`` = the registrable domain, ``<author>`` = author / user / blog name, username or uploader, else
  「其他」), the extractor's own file names, ``child_guard=sites.child_reason`` (a link to a built-in platform or to
  Meta is never followed) and ``{'whitelist': ['directlink']}`` for the site's category (the children of other sites
  are direct files only; the site's own children go on as gallery-dl does by default).  Its yt-dlp downloader gets
  ``allowed_extractors`` / ``match_filter`` too.  A direct file link is gallery-dl's ``directlink`` and COZONE's own
  downloader.
* yt-dlp when gallery-dl does not know the site, or found nothing (status 0 / 8) while yt-dlp has a working
  extractor for the link: ``YtdlRunner`` with ``allowed_extractors`` (never the generic one, never a built-in
  platform's) and the match filter of ``sites`` in front of the runner's own, one video at a time, into the same
  ``sites\\<site>`` folder.
* Never cookies, never a login: a site that wants one ends PERMANENT (``LOGIN_TEXT``).  A rate limit is a
  RATE_LIMITED error as anywhere (the scheduler cools all of 「其他网站」).
"""
from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

from ..core import comic_downloads, sites
from ..core.errors import IncompleteError, PermanentError, RateLimitedError, TransientError
from ..core.events import Emitter
from ..core.models import TaskSpec
from ..core.worker import SITES_REFUSED
from .base import Engine, safe_name
from .common import NeedLogin

AUTHOR = "{author[name]|user[name]|blog[name]|username|uploader|'其他'}"
FALLBACK_AUTHOR = "其他"
DIRECTLINK = "directlink"
YTDL_TMPL = "%(upload_date)s_%(id)s_%(title).60B.%(ext)s"
YTDL_AUTHOR = "%(uploader,channel,uploader_id|其他)s"
LOGIN_TEXT = "这个网站需要登录才能下载；其他网站目前只下载不用登录的公开内容"
NOTHING_TEXT = "没有找到可下载的内容"
DEGRADED_TEXT = "其他网站的判定与当前 gallery-dl / yt-dlp 版本不兼容（缺少 {what}），暂时不能下载这个链接"
FAILED_TEXT = "其他网站下载失败：未获取到任何文件（{why}）"
NETWORK_TEXT = "其他网站请求失败：网络错误或返回了无法解析的数据，未获取到任何文件（稍后会自动重试）"
GONE_TEXT = "内容不存在或已删除。"
RATE_TEXT = "请求过于频繁，网站暂时限制了访问。"
CHALLENGE_TEXT = "这个网站要求人机验证，已停止请求；稍后再试"
_NO_IE = re.compile(r"No suitable extractor(?: \([^)]*\))? found for URL (\S+)")
_RATE = re.compile(r"(?<![\w/])429(?![\w/])|Too Many Requests|rate.?limit", re.I)
_IMPERSONATE = re.compile(r"TLS.?fingerprint|impersonat|curl_cffi", re.I)
_GONE = re.compile(r"HTTP Error 404|HTTP Error 410|not found|does not exist|has been removed|is unavailable|"
                   r"Video unavailable", re.I)


def _gdl_category(url: str) -> str:
    """gallery-dl's category for ``url`` ('' = none; the download process only)."""
    from gallery_dl import extractor

    try:
        ex = extractor.find(url)
        return str(getattr(ex, "category", "") or "") if ex is not None else ""
    except Exception as exc:  # noqa: BLE001 - an SDK failure is not an empty category
        raise sites.MatcherUnavailable("gallery-dl") from exc


class SitesEngine(Engine):
    name = "sites"

    def run(self, spec: TaskSpec, em: Emitter) -> None:
        from . import huangguo
        from .sites_network import SitesNetworkGuard

        if huangguo.match(spec.url):
            huangguo.run(spec, em)
            return
        if self._media(spec, em):
            return
        before = em.ok + em.skip
        with SitesNetworkGuard():
            try:
                self._run(spec, em)
            except sites.MatcherUnavailable as exc:
                self._check_matcher_faults([exc], em, before)

    @staticmethod
    def _media(spec: TaskSpec, em: Emitter) -> bool:
        """Dispatch only an explicit resource through its independent guard.

        A user-selected captured payload can be hosted on a built-in platform's
        CDN. It does not invoke a generic extractor or inherit account cookies.
        Ordinary website extraction retains its original SitesNetworkGuard.
        """
        from ..core.collection_connection import connection_from_spec

        try:
            connection = connection_from_spec(spec)
        except (TypeError, ValueError) as error:
            raise PermanentError(str(error)) from None
        if connection is not None:
            from .collection_connection_engine import CollectionConnectionEngine

            CollectionConnectionEngine().run(spec, em)
            return True
        payload = getattr(spec.options, 'media', {})
        if payload == {}:
            kind = sites.direct_media_kind(spec.url)
            if not kind:
                return False
            match = sites.match(spec.url)
            if match.verdict != 'ok' or match.kernel != 'own' or match.extractor != 'media:' + kind:
                return False
            from ..core.media_admission import create_media_spec
            from ..core.media_discovery import make_candidate

            candidate = make_candidate(sites.kernel_url(spec.url), kind=kind, evidence=('explicit-url',))
            if candidate is None:
                raise PermanentError('无法验证这个媒体直链，请重新分析后选择资源')
            prepared = create_media_spec(candidate, spec.out_dir, selected=True, options=spec.options,
                                         ffmpeg=spec.ffmpeg)
            # Keep the admitted worker's id, control/budget identity and explicit
            # proxy settings. No captured cookie or session state is forwarded.
            spec = replace(spec, url=prepared.url, options=prepared.options, cookies={})
        from ..core.media_admission import candidate_from_spec

        candidate = candidate_from_spec(spec, allow_streams=True)
        if candidate.kind in ('hls', 'dash'):
            from .media_streams import MediaStreamsEngine

            MediaStreamsEngine().run(spec, em)
        elif candidate.kind in ('image', 'video', 'audio', 'subtitle', 'document'):
            from .media_direct import MediaDirectEngine

            MediaDirectEngine().run(spec, em)
        else:
            raise PermanentError('这个媒体候选不能直接保存，请重新分析')
        return True

    def _run(self, spec: TaskSpec, em: Emitter) -> None:
        url = spec.url
        m = sites.match(url)
        if m.verdict == "undecided":
            if m.reason:
                raise PermanentError(m.reason)
            why = sites.degraded()
            raise PermanentError(DEGRADED_TEXT.format(what=why) if why else SITES_REFUSED)
        if m.verdict != "ok":
            raise PermanentError(m.reason or SITES_REFUSED)
        spec.cookies = {}                               # never cookies, never a login
        spec.url = url = sites.kernel_url(url)
        host = urlparse(url).hostname or ""
        site = safe_name(m.site or sites.registrable_domain(host) or FALLBACK_AUTHOR, 80)
        em.log(f"其他网站：{site}（{m.kernel}）")
        if m.kernel == "gallery-dl":
            got, status = self._gallery_dl(spec, em, site)
            if got:
                return
            if not status & ~8 and sites.require_ytdl_working(url):
                em.log("gallery-dl 没有找到文件，改用 yt-dlp 再试一次")
                if self._ytdl(spec, em, site):
                    return
                raise PermanentError(NOTHING_TEXT)
            self._nothing(status)
            return
        if not self._ytdl(spec, em, site):
            raise PermanentError(NOTHING_TEXT)

    # ------------------------------------------------------------ gallery-dl
    @staticmethod
    def _check_matcher_faults(faults, em: Emitter, before: int) -> None:
        if faults:
            message = str(faults[0])
            if em.ok + em.skip > before:
                raise IncompleteError(message)
            raise PermanentError(message)

    def _gallery_dl(self, spec: TaskSpec, em: Emitter, site: str) -> tuple[int, int]:
        from .gdl_runner import run_gallery_dl

        cat = _gdl_category(spec.url)
        before = em.ok + em.skip
        report: dict = {}
        comic_folder = comic_name = None
        if cat == "mangadex" and spec.folder_hint == comic_downloads.HINT:     # (v0.93: asked for by the comic section)
            comic_folder, comic_name = [sites.SITES, site, *comic_downloads.FOLDER], comic_downloads.FILENAME
        # Preserve the original public guard identity. gallery-dl executes queue
        # checks on this job thread; nested scopes reset to their original owner.
        with sites.capture_matcher_faults() as faults:
            try:
                status = run_gallery_dl(
                    spec, em, spec.url,
                    extractor_opts=self._gdl_opts(cat),
                    directory=comic_folder or [sites.SITES, site, AUTHOR],
                    filename=comic_name,
                    child_guard=sites.child_reason,
                    ytdl_opts=self._ytdl_opts(em, faults=faults, spec=spec),
                    guard=True,
                    report=report,
                )
            except NeedLogin as e:
                self._check_matcher_faults(faults, em, before)
                raise self._reported_error(report) or PermanentError(LOGIN_TEXT) from e
            except (PermanentError, RateLimitedError, TransientError) as exc:
                self._check_matcher_faults(faults, em, before)
                classified = self._reported_error(report)
                if classified is not None:
                    raise classified from exc
                if _IMPERSONATE.search(str(exc)):
                    raise PermanentError(sites.IMPERSONATE_TEXT) from exc
                raise
        self._check_matcher_faults(faults, em, before)  # before any got/status success path
        if em.ok + em.skip == before:
            classified = self._reported_error(report)
            if classified is not None:
                raise classified
        return em.ok + em.skip - before, status

    @staticmethod
    def _reported_error(report: dict):
        """Extractor exceptions carry the meaning; gallery-dl status bit 4 also means NotFoundError."""
        if report.get("challenge"):
            return RateLimitedError(CHALLENGE_TEXT)
        if report.get("auth"):
            return PermanentError(LOGIN_TEXT)
        if report.get("not_found"):
            return PermanentError(GONE_TEXT)
        return None

    @staticmethod
    def _gdl_opts(cat: str) -> dict:
        """The site's children of other sites are direct files only; a direct file keeps its own name (gallery-dl's
        directlink would add the host and the path as folders)."""
        opts: dict = {DIRECTLINK: {"filename": "{filename}.{extension}"}}
        if cat:
            opts.setdefault(cat, {})["whitelist"] = [DIRECTLINK]
        return opts

    @staticmethod
    def _nothing(status: int) -> None:
        """Without a typed extractor error, recognise network failures; a status bit never proves deletion."""
        if status & 4:
            raise TransientError(FAILED_TEXT.format(why="下载出错，稍后会自动重试"))
        if status & (1 | 128):
            raise TransientError(NETWORK_TEXT)
        raise PermanentError(NOTHING_TEXT)

    # ------------------------------------------------------------ yt-dlp
    @staticmethod
    def _filter(em: Emitter, own=None, *, faults=None, media=None):
        """yt-dlp's match filter: ``sites.ytdl_match_filter`` first (an entry of a built-in platform or of Meta is
        skipped with a log line), then ``own`` (the runner's: date range, caps, deleted works)."""
        def check(info, *, incomplete=False):
            try:
                why = sites.require_ytdl_match_filter(info)
            except sites.MatcherUnavailable as exc:
                if faults is not None and not faults:
                    faults.append(exc)
                why = str(exc)
            if why:
                em.log(why)
                return why
            if media is not None and isinstance(info, dict):
                why = media(info, incomplete=incomplete)
                if why:
                    return why
            if own is None:
                return None
            return own(info, incomplete=incomplete)
        return check

    def _ytdl_opts(self, em: Emitter, *, faults=None, spec=None) -> dict:
        from ..core.media_options import ytdl_filter, ytdl_options

        options = ytdl_options(spec.options) if spec is not None else {}
        media = ytdl_filter(spec.options) if spec is not None else None
        return {**options, "allowed_extractors": sites.ytdl_allowed(),
                "match_filter": self._filter(em, faults=faults, media=media),
                "external_downloader": "native", "hls_prefer_native": True}

    def _ytdl(self, spec: TaskSpec, em: Emitter, site: str) -> bool:
        """One yt-dlp run into ``sites\\<site>\\<uploader>``; True when it saved or found a file."""
        from .ytdl_runner import YtdlRunner, literal_output_path
        from ..core.media_options import audio_output_template, ytdl_filter, ytdl_options

        folder = Path(spec.out_dir) / sites.SITES / site
        before = em.ok + em.skip
        faults = []
        initial_path = literal_output_path(folder)
        opts = {**ytdl_options(spec.options), "allowed_extractors": sites.ytdl_allowed(),
                "external_downloader": "native", "hls_prefer_native": True,
                "paths": {"home": initial_path, "temp": initial_path}}

        def set_folder(info):
            # Keep directories outside the filename template: yt-dlp's
            # trim_file_name applies before paths, and must not trim a long root
            # or uploader directory. Preserve its existing author sanitization.
            author = yr.ydl.evaluate_outtmpl(YTDL_AUTHOR, info, sanitize=True)
            target = literal_output_path(folder / author)
            # Native partial files remain next to their eventual media files.
            yr.ydl.params["paths"] = {"home": target, "temp": target}

        with YtdlRunner(spec, em, outtmpl=audio_output_template(spec.options, YTDL_TMPL), extra_opts=opts,
                        info_hook=set_folder, refuse_live=True, guard=True) as yr:
            yr.ydl.params["match_filter"] = self._filter(em, yr.ydl.params.get("match_filter"), faults=faults,
                                                       media=ytdl_filter(spec.options))
            yr.download(spec.url)
        self._check_matcher_faults(faults, em, before)  # skipped unknown children are not a complete success
        if yr.ok + yr.skip > 0 or yr.capped:
            return True
        errors = list(yr.errors) + ([yr.last_error] if yr.last_error else [])
        if any(_IMPERSONATE.search(str(e)) for e in errors):
            raise PermanentError(sites.IMPERSONATE_TEXT)
        for e in errors:
            hit = _NO_IE.search(e)
            if hit:
                why = sites.require_child_reason(hit.group(1))
                if why:
                    raise PermanentError(sites.SKIPPED_CHILD.format(reason=why, host=urlparse(hit.group(1)).hostname
                                                                    or hit.group(1)))
        if yr.login_problem:
            raise PermanentError(LOGIN_TEXT)
        last = yr.last_error or (errors[-1] if errors else "")
        if any(_RATE.search(e) for e in errors):
            raise RateLimitedError(RATE_TEXT + last[:200])
        if any(_GONE.search(e) for e in errors):
            raise PermanentError(GONE_TEXT + last[:200])
        if errors:
            raise TransientError(FAILED_TEXT.format(why=last[:200]))
        return False
