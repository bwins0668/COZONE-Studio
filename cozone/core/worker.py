"""Runs one TaskSpec inside its own process and reports events on stdout.

v0.11:
* a profile link that points at a sub-list COZONE does not download (``router.Route.tab``: 「喜欢」「收藏」
  「转发」「动态」…) fails with ``UnsupportedError`` before any engine starts -- also after a short link was
  resolved; nothing is downloaded, no retry, not a platform change
* a profile / collection task whose engine raised after files were already reported: every author folder
  seen in the file events gets the incomplete marker and ``done`` says incomplete (the next run scans all)
* after the engine: ``common.settle_listings`` decides the listing markers again with the final failures
* a single-work task (also a short link that resolved to one work) downloads a work the user deleted from the
  library anyway - the user pasted that very link - and drops the work's deletion record once a file of it was
  saved (``engines.base.IGNORE_DELETED``, reset after every task); profile / collection tasks keep skipping it

v0.12 (this machine's problems): an engine error that is a full disk / a network that is down -- a ``LocalError``, or
a TRANSIENT / RATE_LIMITED one whose text says so (``errors.refine_kind``: B站's RiskControl around a failed name
lookup, 小红书's 「页面请求失败：ConnectionError…」) -- and a task a downloader stopped that way
(``Emitter.local_error``, also when the engine swallowed the error) never go through ``_listing_cut``: once the
listing markers are settled, every author folder the task saved new files in (and one whose local failures met a
marker) gets ``LOCAL_CUT_REASON`` (``common.mark_cut_short``: one full scan next time, never a round), then the
``error`` event says kind ``local``.  A share short link reports what it resolved to (``route`` event).

v0.14 (contract C1): an unknown link's message names YouTube and magnet links too (``UNKNOWN_LINK``); YouTube pages
refused by name and magnet links without a valid hash end like the other refused links (``tab_error``).

v0.14 (contract C3): an engine stopped on the scheduler's request (``events.StopRequested``, a long task's stop
control line) ends with no error event, only ``done(stopped=True)``.  A task of a platform without a login (YouTube,
BT: ``task_state.no_login``) never reports need_login / need_verify: such an error is PERMANENT
(``error_event_for(exc, platform)``).  Tests only: ``fake_long_engine`` (``OG_TEST_LONG_ENGINE``).

v0.17 (contract C3 / C5): ``UNKNOWN_LINK`` names the platforms by the registry (``platforms``: ``named`` or the
label; the 10 older ones read as before, the new ones follow).  A 「其他网站」 task (``spec.platform`` 'sites') whose
link no built-in platform routes takes the Route ``core.sites`` gives it and runs the ``sites`` engine; when sites
refuses the link, the task ends PERMANENT with its reason before any request.  A task of any other platform whose
link is unknown - one stored as 'unknown' by an older version too - still ends with ``UNKNOWN_LINK``.  A 「其他网站」
task whose link a built-in platform routes ends PERMANENT too (``SITES_BUILTIN``), before a short link is resolved:
the scheduler counts it as 其他网站, so that platform's engine would run outside its own slot, pacing and holds.
"""
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path

from . import platforms as _registry
from .errors import (LOCAL_LABELS, NEED_VERIFY_MSG, EngineError, ErrorKind, IncompleteError, LocalError,
                     UnsupportedError, classify_message, local_kind, refine_kind)
from .events import STOP_LABELS, Emitter, StopRequested
from .models import KIND_LABELS, LONG_PLATFORMS, PLATFORM_LABELS, LinkKind, Platform, TaskSpec
from .router import BILI_LIVE, DOUYIN_SELF, YT_PLAYLISTS, Route, classify, resolve_short
from .task_state import no_login

TAB_UNSUPPORTED = "暂不支持下载{platform}的「{tab}」列表，未下载任何内容（要下载该用户自己发布的作品，请粘贴主页链接）"
# (v0.13 final review) the refused links that are no list: a live room, the logged-in user's own page without an id
TAB_LIVE = "暂不支持下载{platform}的「直播」，未下载任何内容（要下载该用户自己发布的作品，请粘贴主页链接）"
TAB_SELF = ("暂不支持下载{platform}的「我的主页」链接，未下载任何内容（链接里没有账号：请粘贴自己主页的完整链接，"
            "douyin.com/user/ 后面带一串字符）")
# v0.14: a YouTube page that is no channel tab (search, a clip, a mix, Watch later ...); a channel's playlists page
TAB_PAGE = "暂不支持下载{platform}的「{tab}」，未下载任何内容（请粘贴视频、频道或播放列表的链接）"
TAB_PLAYLISTS = "暂不支持下载{platform}频道的「{tab}」，未下载任何内容（请粘贴单个播放列表的链接，或者频道主页链接）"
# v0.14: a magnet link without a valid btih / btmh hash (router.BAD_MAGNET)
TAB_BAD_MAGNET = "无效的磁力链接（没有有效的哈希），未下载任何内容"
# v0.17: the names come from the registry ("… / YouTube" then the platforms added since).
# Magnets are recognized by the router as BT (a download platform, v0.44 revival), not as
# "unknown web links", so the unknown-link message lists the web platforms only.
UNKNOWN_LINK = "无法识别的链接，目前支持 " + " / ".join(p.named or p.label for p in _registry.REGISTRY if p.key != "bt")
# v0.17: a 「其他网站」 link core.sites refuses without saying why
SITES_REFUSED = "其他网站不支持这个链接"
# v0.17: a 「其他网站」 task whose link a built-in platform routes (never made by the window: a list edited by hand, or
# a version that knows the site by now) - it would run that platform's engine outside the platform's own slot and pacing
SITES_BUILTIN = "这是「{label}」的链接，不能按其他网站下载：请把这个链接重新粘贴一次"
LISTING_KINDS = (LinkKind.PROFILE.value, LinkKind.COLLECTION.value)
# v0.14, tests only: the JSON config of tests/fake_long_engine.py (``fake_long_engine``)
FAKE_LONG_ENV = "OG_TEST_LONG_ENGINE"
_PYTEST_ENV = "PYTEST_CURRENT_TEST"


def tab_error(route: Route) -> UnsupportedError | None:
    """The error for a profile sub-list link (``Route.tab``), None for everything else.  v0.14: also the YouTube pages
    refused by name and a magnet link without a valid hash."""
    tab = getattr(route, "tab", "")
    if not tab:
        return None
    if route.platform == Platform.BT:
        return UnsupportedError(TAB_BAD_MAGNET)
    label = PLATFORM_LABELS.get(route.platform, "")
    label = f" {label} " if label.isascii() else label          # "下载 TikTok 的" / "下载抖音的"
    text = {BILI_LIVE: TAB_LIVE, DOUYIN_SELF: TAB_SELF, YT_PLAYLISTS: TAB_PLAYLISTS}.get(tab)
    if text is None:
        youtube_page = route.platform == Platform.YOUTUBE and route.kind != LinkKind.PROFILE
        text = TAB_PAGE if youtube_page else TAB_UNSUPPORTED
    return UnsupportedError(text.format(platform=label, tab=tab))


def _listing_cut(spec: TaskSpec, em: Emitter, reason: str, note: bool = True) -> None:
    """The engine of a profile / collection task raised after files were reported: the listing did not end
    as planned, so every folder that received files keeps the incomplete marker and ``done`` is incomplete."""
    files = sum(int(getattr(em, k, 0) or 0) for k in ("ok", "skip", "fail"))   # (test doubles may lack them)
    if spec.kind not in LISTING_KINDS or files <= 0:
        return
    try:
        from ..engines.common import _mark, finish_listing

        folders = list(getattr(em, "folders", None) or ())
        if note:
            em.warn(f"下载中途出错（{reason[:200]}）：已保存的文件保留，下次运行将完整扫描以补齐缺口")
        for folder in folders:
            finish_listing(em, folder, complete=False, reason=reason)
        _mark(em, reason)
    except Exception as e:  # noqa: BLE001  (the original error is what gets reported)
        em.log(f"标记未完整失败：{type(e).__name__}: {e}", "debug")


def _settle(em: Emitter) -> None:
    try:
        from ..engines.common import settle_listings

        settle_listings(em)
    except Exception as e:  # noqa: BLE001
        em.log(f"settle_listings: {type(e).__name__}: {e}", "debug")


def refined_event(ev: dict, exc: BaseException) -> dict:
    """v0.12: the ``error`` event of ``exc`` with a TRANSIENT / RATE_LIMITED kind turned LOCAL when the exception (or
    its text) is a full disk / a network that is down (``errors.refine_kind``); every other event as it is."""
    kind = ev.get("kind")
    if kind not in (ErrorKind.TRANSIENT.value, ErrorKind.RATE_LIMITED.value):
        return ev
    if refine_kind(kind, exc) != ErrorKind.LOCAL and refine_kind(kind, str(ev.get("msg") or "")) != ErrorKind.LOCAL:
        return ev
    return {**ev, "kind": ErrorKind.LOCAL.value, "need_login": False, "need_verify": False,
            "local": local_kind(exc) or local_kind(str(ev.get("msg") or ""))}


def stopped_event(em: Emitter) -> dict | None:
    """v0.12: the ``error`` event of a task a downloader stopped for this machine (``Emitter.local_error`` / local
    failures), None when nothing did."""
    err = getattr(em, "local_error", None)
    if err is None and not int(getattr(em, "local_fail", 0) or 0):
        return None
    msg = str(err) if err is not None else str(getattr(em, "local_msg", "") or "")
    what = (getattr(err, "local", "") if isinstance(err, LocalError) else "") or local_kind(err) or local_kind(msg)
    return {"msg": msg or "本机问题", "kind": ErrorKind.LOCAL.value, "need_login": False, "need_verify": False,
            "local": what}


def _guarded_folders(em: Emitter) -> list[str]:
    """Folders with local failures (and no new file) that carry a marker -- now, or when the task's listing of them
    started (``common``'s listing records): ``settle_listings`` may clear it (it does not see local failures), so
    ``_local_cut`` writes it again afterwards."""
    saved = getattr(em, "saved_folders", None) or {}
    folders = [f for f in (getattr(em, "local_folders", None) or {}) if f not in saved]
    if not folders:
        return []
    try:
        from ..engines.common import IncompleteMarker

        started = {}
        for attr in ("_og_listings", "_og_scans"):          # (best effort: what the marker was when it began)
            for key, rec in dict(getattr(em, attr, None) or {}).items():
                if isinstance(rec, dict) and (rec.get("prev_text") or rec.get("stamp")):
                    started[key] = True
        return [f for f in folders if IncompleteMarker(f).exists()
                or os.path.normcase(os.path.abspath(f)) in started]
    except Exception:  # noqa: BLE001
        return []


def _local_cut(spec: TaskSpec, em: Emitter, ev: dict, guarded: list[str]) -> None:
    """v0.12: the task stopped because of this machine: the author folders it saved new files in -- and ``guarded``
    -- get the ``LOCAL_CUT_REASON`` marker (one full scan next time, never a round) and ``done`` says incomplete."""
    folders = list(getattr(em, "saved_folders", None) or ()) + [f for f in guarded]
    if spec.kind not in LISTING_KINDS or not folders:
        return
    label = LOCAL_LABELS.get(ev.get("local") or "", "本机问题")
    try:
        from ..engines.common import LOCAL_CUT_REASON, mark_cut_short

        for folder in dict.fromkeys(folders):
            mark_cut_short(folder, LOCAL_CUT_REASON, spec.options)
        em.warn(f"{label}，下载停在中途：已保存的文件保留，作者文件夹已记下「因本机问题中断」，问题解决后会完整扫描一次补齐")
        em.mark_incomplete(LOCAL_CUT_REASON)
    except Exception as e:  # noqa: BLE001  (the error itself is what gets reported)
        em.log(f"标记未完整失败：{type(e).__name__}: {e}", "debug")


def _end_ignore_deleted(em: Emitter) -> None:
    """After a single-work task: the deleted works it saved leave 「已删除的作品」 (``trash.forget_redownloaded``), and
    the switch goes off, so nothing else in this process (tests, an in-process probe) ignores the records."""
    from ..engines import base as _base

    try:
        paths = _base.take_revived() if _base.IGNORE_DELETED else []
        if paths:
            from .trash import forget_redownloaded

            n = forget_redownloaded(paths)
            if n:
                em.log(f"重新下载了之前删除到回收站的作品，已从「已删除的作品」中移除（{n} 条记录）")
    except Exception as e:  # noqa: BLE001  (bookkeeping must never fail the task)
        em.log(f"已删除作品记录更新失败：{type(e).__name__}: {e}", "debug")
    finally:
        _base.set_ignore_deleted(False)


def error_event_for(exc: BaseException, platform: str = "") -> dict:
    """Map an exception that escaped an engine to the fields of the ``error`` event
    (``{"msg", "kind", "need_login", "need_verify"}``, plus ``"local"`` for kind ``local`` only). Pure function so
    the mapping can be unit-tested.

    * ``EngineError`` subclasses carry their own ``kind`` (``NeedVerifyError`` -> ``need_verify``, with
      ``need_login`` false); v0.12: a ``LocalError`` -> ``local`` with ``"local": exc.local``
    * the legacy ``engines.base.NeedLogin`` (not an EngineError) -> ``need_login``
    * ``KeyboardInterrupt`` -> "已取消" (transient)
    * anything else -> ``classify_message`` keyword fallback on ``"<Type>: <msg>"`` (never need_verify); v0.12: a
      full disk / a network that is down, also in its ``__cause__`` / ``__context__``, -> ``local`` with
      ``"local": "disk" / "net"``
    * v0.14 ``platform`` (the task's): one without a login (YouTube, BT: ``task_state.no_login``) turns need_login /
      need_verify into ``permanent`` (the message stays)
    """
    ev = _error_event(exc)
    if no_login(platform) and ev["kind"] in (ErrorKind.NEED_LOGIN.value, ErrorKind.NEED_VERIFY.value):
        ev.update(kind=ErrorKind.PERMANENT.value, need_login=False, need_verify=False)
    return ev


def _error_event(exc: BaseException) -> dict:
    """``error_event_for`` without the v0.14 platform rule."""
    local = ""
    if isinstance(exc, EngineError):
        kind = exc.kind
        default = {ErrorKind.NEED_LOGIN: "该内容需要登录后才能下载", ErrorKind.NEED_VERIFY: NEED_VERIFY_MSG,
                   ErrorKind.LOCAL: "本机问题"}
        msg = str(exc) or default.get(kind, type(exc).__name__)
        if kind == ErrorKind.LOCAL:
            local = exc.local if isinstance(exc, LocalError) else local_kind(exc)
    elif isinstance(exc, KeyboardInterrupt):
        kind, msg = ErrorKind.TRANSIENT, "已取消"
    else:
        try:
            from ..engines import base as _base

            legacy_login = isinstance(exc, _base.NeedLogin)
        except Exception:  # noqa: BLE001
            legacy_login = False
        if legacy_login:
            kind, msg = ErrorKind.NEED_LOGIN, str(exc) or "该内容需要登录后才能下载"
        else:
            msg = f"{type(exc).__name__}: {exc}"
            local = local_kind(exc)
            kind = ErrorKind.LOCAL if local else classify_message(msg)
    ev = {"msg": msg, "kind": kind.value, "need_login": kind == ErrorKind.NEED_LOGIN,
          "need_verify": kind == ErrorKind.NEED_VERIFY}
    if kind == ErrorKind.LOCAL:
        ev["local"] = local or local_kind(msg)
    return ev


def _setup_stdio() -> None:
    for s in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__):
        try:
            s.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:
            pass


def _find_ffmpeg(spec: TaskSpec) -> None:
    if spec.ffmpeg:
        return
    try:
        import imageio_ffmpeg

        spec.ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        spec.ffmpeg = None


def fake_long_engine(spec: TaskSpec):
    """Tests only (v0.14 contract C3): the fake long engine of tests/fake_long_engine.py for a long task
    (``LONG_PLATFORMS``) when ``OG_TEST_LONG_ENGINE`` holds its JSON config *and* this process runs under pytest
    (``PYTEST_CURRENT_TEST``, which the suite's child processes inherit) from a source tree; None otherwise - always
    in a normal run and in the frozen bundle (which has no tests folder)."""
    from .bt_policy import require_download_supported

    require_download_supported(spec)
    raw = os.environ.get(FAKE_LONG_ENV)
    if not raw or not os.environ.get(_PYTEST_ENV) or getattr(sys, "frozen", False) \
            or spec.platform not in LONG_PLATFORMS:
        return None
    path = Path(__file__).resolve().parents[2] / "tests" / "fake_long_engine.py"
    if not path.is_file():
        return None
    import importlib.util

    mod_spec = importlib.util.spec_from_file_location("og_fake_long_engine", path)
    mod = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(mod)
    return mod.FakeLongEngine(json.loads(raw))


def _sites_only(spec: TaskSpec, route: Route) -> None:
    """v0.17: a 「其他网站」 task (``spec.platform`` 'sites') whose link a built-in platform routes ends PERMANENT here,
    before any request (a share short link is not even resolved).  Every other task passes."""
    from .errors import PermanentError

    if spec.platform == Platform.SITES.value and route.platform not in (Platform.UNKNOWN, Platform.SITES):
        raise PermanentError(SITES_BUILTIN.format(label=PLATFORM_LABELS.get(route.platform, route.platform.value)))


def _sites_route(spec: TaskSpec, route: Route) -> Route:
    """v0.17: the Route of a task whose link no built-in platform routes (``route``: that UNKNOWN route).  A
    「其他网站」 task gets what ``core.sites`` decides - offline, before any request - and ends PERMANENT with the
    reason when the link is refused; a task of any other platform (also 'unknown', stored by an older version) ends
    with ``UNKNOWN_LINK`` as before."""
    from .errors import PermanentError

    if spec.platform != Platform.SITES.value:
        raise PermanentError(UNKNOWN_LINK)
    from . import sites

    m = sites.match(route.url)
    r = sites.route(route.url, m)
    if r is None:
        raise PermanentError(m.reason or SITES_REFUSED)
    return r


def _captured_media_route(spec: TaskSpec) -> Route | None:
    """Preserve a validated payload URL instead of treating it as a webpage.

    The independent anonymous media engines recheck each response and redirect.
    Ordinary sites tasks retain their extractor-owner and short-link rules. A
    malformed nonempty intent is rejected, never retried as an ordinary page.
    """
    if not getattr(spec.options, "media", None):
        return None
    if isinstance(spec.options.media, dict):
        keys = set(spec.options.media.keys())
        if keys <= {"selected_fids", "unpack_password", "github_arch", "yt_start_s", "bili_part"}:
            return None
        if "browser_takeover" in spec.options.media:
            bt = spec.options.media.get("browser_takeover")
            if not isinstance(bt, dict):
                raise UnsupportedError("浏览器接管任务参数无效，请重新触发网页下载")
            bt_url = str(bt.get("url") or spec.url or "").strip()
            if not bt_url.startswith(("http://", "https://")) or spec.url != bt_url:
                raise UnsupportedError("浏览器接管地址不一致，请重新触发网页下载")
            import hashlib
            return Route(bt_url, Platform.SITES, LinkKind.SINGLE, hashlib.sha256(bt_url.encode("utf-8")).hexdigest()[:24])
    if isinstance(spec.options.media, dict) and "connection" in spec.options.media:
        from .collection_connection import connection_from_spec, connection_identity

        try:
            connection = connection_from_spec(spec)
            if connection is None:
                raise ValueError
            ident = connection_identity(connection)
        except Exception:
            raise UnsupportedError("来源连接任务无效，请重新连接") from None
        return Route(spec.url, Platform.SITES, LinkKind.SINGLE, ident[:24])
    from .media_admission import candidate_from_spec

    candidate = candidate_from_spec(spec, allow_streams=True)
    return Route(candidate.url, Platform.SITES, LinkKind.SINGLE, candidate.key[:24])


def run_worker(spec: TaskSpec, em: Emitter | None = None) -> Emitter:
    from ..engines import base as _base
    from ..engines import get_engine

    _setup_stdio()
    em = em or Emitter()
    _base.set_ignore_deleted(False)         # never left on by an earlier in-process run
    local_ev: dict | None = None            # v0.12: the task stopped because of this machine
    stopped = False                         # v0.14: the engine stopped on the scheduler's request
    try:
        from .errors import PermanentError
        from .bt_policy import require_download_supported

        require_download_supported(spec)

        disabled = _registry.disabled_platform_label(spec.platform)
        if disabled:
            raise PermanentError(f"当前版本未启用「{disabled}」。在任务右键菜单选择「将链接放回输入框重新识别」，"
                                 "可查看这个链接当前支持的方式，再决定是否创建新任务。")
        route = _captured_media_route(spec)
        if route is None:
            route = classify(spec.url)
            require_download_supported(route)
            _sites_only(spec, route)            # ordinary sites never borrow a built-in extractor's owner
            from .router import unwrap_share_url

            unwrapped = unwrap_share_url(spec.url)
            if unwrapped != spec.url:
                route = classify(unwrapped)
                require_download_supported(route)
                if spec.platform not in ("", "unknown", "sites", route.platform.value):
                    label = PLATFORM_LABELS[route.platform] if route.platform != Platform.UNKNOWN else "其他网站"
                    raise PermanentError(f"这个短链接指向 {label} 的内容，请直接粘贴展开后的链接：{unwrapped}")
            if route.kind in (LinkKind.SHORT, LinkKind.UNKNOWN) or route.platform == Platform.UNKNOWN:
                if route.kind == LinkKind.SHORT:
                    em.log(f"解析短链接: {spec.url}")
                    final = resolve_short(spec.url, spec.proxy)
                    em.log(f"→ {final}")
                    route = classify(final)
                    require_download_supported(route)
                    if spec.platform not in ("", "unknown", "sites", route.platform.value):
                        label = PLATFORM_LABELS[route.platform] if route.platform != Platform.UNKNOWN else "其他网站"
                        raise PermanentError(f"这个短链接指向 {label} 的内容，请直接粘贴展开后的链接：{final}")
                    send_route = getattr(em, "route", None)
                    if callable(send_route) and route.kind not in (LinkKind.SHORT, LinkKind.UNKNOWN):
                        send_route(route.url, route.kind.value)         # marks a cut-short profile
            if route.platform == Platform.UNKNOWN:
                route = _sites_route(spec, route)       # ordinary sites keep their concrete matcher
        require_download_supported(route)
        spec.url = route.url
        spec.platform = route.platform.value
        if route.kind != LinkKind.UNKNOWN:
            spec.kind = route.kind.value
        em.log(f"识别为 {PLATFORM_LABELS[route.platform]} · {KIND_LABELS.get(LinkKind(spec.kind), spec.kind)}"
               + (f" · {route.ident}" if route.ident else ""))
        tab = tab_error(route)              # 「喜欢 / 收藏 …」 links: no engine, nothing downloaded
        if tab is not None:
            raise tab
        _find_ffmpeg(spec)
        if getattr(spec.options, "dry_run", False):
            _base.set_dry_run(True)        # process-wide: no media file, no caption .txt is written
            em.log("试运行（dry-run）：只解析 / 列出，不写任何文件")
        # a pasted post / video link: that very work, also when it was deleted from the library (subscriptions,
        # i.e. profiles / collections, keep skipping deleted works)
        _base.set_ignore_deleted(spec.kind == LinkKind.SINGLE.value)
        from ..engines.bandwidth_runtime import worker_media_budget, sdk_media_budget
        with worker_media_budget(spec, em):
            with sdk_media_budget(enabled=spec.platform != "bt"):
                engine = fake_long_engine(spec) or get_engine(spec.platform)
                engine.run(spec, em)
    except StopRequested as e:
        # v0.14: the scheduler asked this long task to stop (暂停 / 取消 / 退出 / 重新开始): no error, done says stopped
        em.log(f"已按要求停止（{STOP_LABELS.get(e.why, '停止')}）")
        stopped = True
    except IncompleteError as e:
        # the listing was cut short but what was downloaded is fine: no error event, the task
        # completes with done.incomplete = true so the incremental state does not advance
        em.warn(str(e) or "列表未完整获取")
        _listing_cut(spec, em, str(e) or "列表未完整获取", note=False)
        em.mark_incomplete(str(e))
    except KeyboardInterrupt as e:
        _listing_cut(spec, em, "已取消", note=False)
        em.error(**error_event_for(e))
    except Exception as e:  # noqa: BLE001
        if not isinstance(e, EngineError):
            em.log(traceback.format_exc(), "debug")
        _media = getattr(getattr(spec, "options", None), "media", None)
        _is_zlib = isinstance(_media, dict) and isinstance(_media.get("collection"), dict) \
            and _media["collection"].get("provider_id") == "zlibrary"
        ev = refined_event(error_event_for(e, "collection" if _is_zlib else spec.platform), e)
        if ev["kind"] != ErrorKind.LOCAL.value and getattr(em, "local_error", None) is not None:
            # a downloader stopped the task for this machine and the engine turned that into another error: the
            # stop still explains the failed write, while account protection must reach the scheduler as well.
            if ev["kind"] == ErrorKind.NEED_VERIFY.value:
                em.error(**ev)
            elif ev["kind"] == ErrorKind.RATE_LIMITED.value:
                em.rate_cut(ev["msg"])
            em.log(f"{ev['kind']}: {ev['msg']}", "warn")
            ev = stopped_event(em) or ev
        if ev["kind"] == ErrorKind.LOCAL.value:
            local_ev = ev                   # (marked and reported once the listing markers are settled)
        else:
            _listing_cut(spec, em, f"{ev['kind']}: {ev['msg']}")
            em.error(**ev)
    finally:
        _end_ignore_deleted(em)
        if local_ev is None:
            local_ev = stopped_event(em)    # an engine that swallowed the stop (its local failures tell)
        guarded = _guarded_folders(em) if local_ev is not None else []
        _settle(em)
        if local_ev is not None:
            _local_cut(spec, em, local_ev, guarded)
            em.error(**local_ev)
        if stopped:
            em.done(stopped=True)
        else:
            em.done()                       # (test doubles' done() takes no argument)
    return em
