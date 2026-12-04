"""「其他网站」 (v0.17 contract C5): is a link no built-in platform routes one that gallery-dl / yt-dlp can download?

The matcher asks the bundled extractors (gallery-dl ``extractor.find``, yt-dlp's lazy extractors' ``suitable``),
loaded lazily, cached per link, never a request:

* :data:`VERDICTS` and :class:`SiteMatch` (``label()`` is what the 「识别到」 preview shows).
* :func:`registrable_domain`: the site name of a host - the folder ``<下载目录>\\sites\\<site>``.
* :func:`match` (may block: the first call loads gallery-dl and yt-dlp in the calling thread - never the GUI thread),
  :func:`match_cached` (never blocks; None = not judged yet), :func:`loaded`.  Verdicts: a gallery-dl extractor
  first (not generic / recursive / ytdl / noop / oauth), else a working yt-dlp one (never GenericIE); an extractor
  of a built-in platform - any part of its module path or the start of its name (``platforms.owners``) - and the
  Meta family are ``owned``; the sites in :data:`GDL_LOGIN` are ``login``; a yt-dlp extractor marked as not working
  is ``broken``.  Should a name the matcher relies on be missing (``gdl_compat.SITES_NAMES``) every link it would
  judge is ``undecided`` and the engine refuses it.
* :func:`route`: the Route of a 「其他网站」 task (platform ``sites``, no ident: its key is the link itself, as for an
  unknown link in v0.16) when the verdict is ``ok`` / ``undecided``; None for every other verdict.
* :func:`child_reason`: why a link met inside a 「其他网站」 download must not be followed ('' = it may).  Offline and
  pure: a link ``router.classify`` gives to a built-in platform, a host a built-in platform owns
  (``platforms.host_owner``), the Meta family (:data:`META_DOMAINS`).  The matcher adds: an extractor that belongs
  to a built-in platform (``platforms.owners``).
* :func:`ytdl_allowed` / :func:`ytdl_match_filter`: what a yt-dlp run of 「其他网站」 is limited to.

The child guard of the gallery-dl wrapper (engines/gdl_runner.py, the same group) has this signature::

    run_gallery_dl(..., child_guard: Callable[[str], str] | None = None)

``None`` (the default) is v0.16's behaviour, byte for byte.  With a guard, every link a job would queue - through
``kwdict['_extractor']`` or ``extractor.find`` - and every ``ytdl:`` link is shown to it first; a reason skips the link
and logs 「已跳过指向其他平台的链接（<原因>）：<主机>」.  ``SitesEngine`` passes ``child_guard=child_reason``.

v0.18 (contract C5):

* ``SiteMatch.extractor``: which extractor took the link - ``'gdl:<category>:<subcategory>'`` or ``'ytdl:<ie_key>'``
  ('' = none or not known; filled in by the matcher's group).
* :func:`subscribable`: '' = a 「其他网站」 user page that can be subscribed, else why not (as delivered every link is
  refused with :data:`SITES_NO_SUBSCRIBE`; the input group replaces it with its whitelist).
* :func:`rate_key`: the key a task's cooldown, throttle and pacing are kept under - the platform key, and for
  「其他网站」 ``'sites:<registrable domain>'``, so one site that is rate-limited never holds the others back.  Pure.

Rule: the GUI thread never imports gallery_dl / yt_dlp - this module imports neither at import time, and ``match`` is
called from a worker thread (``FnWorker``) or the download process only.
"""
from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional
from urllib.parse import unquote, urlparse, urlsplit, urlunsplit

from . import platforms as _registry
from .models import LinkKind, Platform
from .router import Route, safe_classify

VERDICTS = ("ok", "undecided", "unsupported", "owned", "login", "broken")
SITES = "sites"                                 # the platform key and the folder below the download dir
LABEL = "其他网站"
LABEL_UNDECIDED = "其他网站·判断中…"
# Meta's hosts, refused as a family (the name or any sub-domain): Facebook mostly needs a login, and a 其他网站 task
# must never reach Instagram's servers or CDN
META_DOMAINS = ("facebook.com", "fb.com", "fb.watch", "instagr.am", "cdninstagram.com", "fbcdn.net")
# child_reason's answers
REASON_BUILTIN = "内置平台「{label}」的链接"
REASON_META = "Meta 旗下网站（Facebook / Instagram）的链接"
REASON_BAD_LINK = "无法解析的链接"
_SECOND_LEVEL = frozenset({"co", "com", "net", "org", "ac", "ne", "or", "go"})
# v0.18: subscribable()'s answer for a link that cannot be subscribed (as delivered: every link)
SITES_NO_SUBSCRIBE = "其他网站的这个链接暂不支持订阅"
RATE_KEY_PREFIX = SITES + ":"                   # rate_key of a 「其他网站」 task: 'sites:<registrable domain>'


@dataclass(frozen=True)
class SiteMatch:
    """What the matcher says about one link.  ``verdict``: :data:`VERDICTS` - ``ok`` (a bundled extractor takes it),
    ``undecided`` (not judged yet, or the matcher cannot run: the download process decides before any request),
    ``unsupported`` (no extractor), ``owned`` (an extractor of a built-in platform: a mirror or another domain of
    it; ``owner`` is that platform's key), ``login`` (the site needs a login), ``broken`` (the extractor is marked
    as not working).  ``site``: the registrable domain; ``kernel``: 'gallery-dl' / 'yt-dlp' / 'own' ('' = none);
    ``kind``: a ``LinkKind`` value; ``reason``: the Chinese text for every verdict that is refused.  v0.18
    ``extractor``: 'gdl:<category>:<subcategory>' / 'ytdl:<ie_key>' of the extractor that took it ('' = none)."""
    url: str
    verdict: str
    site: str = ""
    kernel: str = ""
    kind: str = "single"
    owner: str = ""
    reason: str = ""
    extractor: str = ""

    def label(self) -> str:
        """The preview's text: 「其他网站·<site>」, 「其他网站·判断中…」 or 「⚠ <reason>」."""
        if self.verdict == "ok":
            return f"{LABEL}·{self.site}" if self.site else LABEL
        if self.verdict == "undecided":
            return f"⚠ {self.reason}" if self.reason else LABEL_UNDECIDED
        return f"⚠ {self.reason}" if self.reason else "⚠"


def _host_of(url) -> str:
    """The host of ``url`` in lower case without a leading ``www.`` ('' when there is none); ValueError as
    ``urlparse`` raises it."""
    s = str(url or "").strip()
    host = (urlparse(s if "://" in s else "https://" + s).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def registrable_domain(host) -> str:
    """The site a host belongs to: without ``www.`` / ``m.``, its last two labels - three when the last one is a
    two-letter country and the one before it is co / com / net / org / ac / ne / or / go (``example.co.jp``).  An IP
    address or a name of one label is returned as it is; lower case."""
    h = str(host or "").strip().strip(".").lower()
    for prefix in ("www.", "m."):
        if h.startswith(prefix) and h.count(".") >= 2:
            h = h[len(prefix):]
    parts = h.split(".")
    if len(parts) <= 2 or ":" in h or all(p.isdigit() for p in parts):
        return h
    n = 3 if len(parts[-1]) == 2 and parts[-2] in _SECOND_LEVEL else 2
    return ".".join(parts[-n:])


def _site_of(url) -> str:
    try:
        return registrable_domain(_host_of(url))
    except ValueError:
        return ""


def is_meta(host) -> bool:
    """``host`` is one of Meta's (:data:`META_DOMAINS`: the name or a sub-domain)."""
    h = str(host or "").strip().strip(".").lower()
    return any(h == d or h.endswith("." + d) for d in META_DOMAINS)


def match(url: str) -> SiteMatch:
    """Judge ``url`` (may block while the extractors load; thread-safe; never a request).  The first call loads
    gallery-dl and yt-dlp in the calling thread (never the GUI thread); the answer is cached per link."""
    s = str(url or "").strip()
    quick = _offline(s)
    if quick is not None:
        return quick
    with _LOCK:
        hit = _CACHE.get(s)
        if hit is not None:
            return hit
        k = _kernels()
        m = SiteMatch(s, "undecided", site=_site_of(s)) if k.degraded else _judge(k, s, _full(s))
        if m.verdict == "undecided" and m.reason:
            return m                       # local call failure: an explicit retry must judge again
        if len(_CACHE) >= CACHE_MAX:
            _CACHE.clear()
        _CACHE[s] = m
        return m


def match_cached(url: str) -> Optional[SiteMatch]:
    """What is known about ``url`` without blocking; None = not judged yet.  The answers that need no extractor
    (a link of a built-in platform, the Meta family, a link that cannot be parsed) are given at once."""
    s = str(url or "").strip()
    quick = _offline(s)
    if quick is not None:
        return quick
    return _CACHE.get(s)


def loaded() -> bool:
    """Whether the extractors are loaded in this process (``match`` no longer blocks)."""
    return _K.ready


def route(url: str, m: Optional[SiteMatch] = None) -> Optional[Route]:
    """The Route of the 「其他网站」 task for ``url``: platform ``sites``, the kind the matcher read, no ident (its key
    is the link, as ``Route.key`` spells it for an unknown link).  ``m``: the verdict to go by (default
    ``match_cached(url)``; a link not judged yet counts as ``undecided`` - the download process decides before any
    request).  None when the verdict is neither ``ok`` nor ``undecided``, and for a link the router gives to a
    built-in platform (never a 「其他网站」 task, whatever ``m`` says)."""
    r = safe_classify(url)
    if r.platform != Platform.UNKNOWN:
        return None
    if m is None:
        m = match_cached(url)
    if m is not None and m.verdict not in ("ok", "undecided"):
        if m.reason != REASON_BAD_LINK:
            return None
        m = None                            # (a link that cannot be parsed: the engine refuses it)
    try:
        kind = LinkKind(m.kind) if m is not None else LinkKind.SINGLE
    except ValueError:
        kind = LinkKind.SINGLE
    return Route(r.url, Platform.SITES, kind, "")


def child_reason(url: str) -> str:
    """Compatibility string guard; a Sites run also records a failed local check."""
    try:
        return require_child_reason(url)
    except MatcherUnavailable as exc:
        _record_matcher_fault(exc)
        return str(exc)


def require_child_reason(url: str) -> str:
    """Why a link met inside a 「其他网站」 download must not be followed; '' = it may.  Pure and offline: the router,
    the descriptors' hosts, the Meta family and - once the extractors are loaded in this process - an extractor that
    belongs to a built-in platform.  A ``ytdl:`` prefix (gallery-dl's hand-over to yt-dlp) is read through.  A link
    that cannot be parsed is refused too."""
    s = str(url or "").strip()
    if s[:5].lower() == "ytdl:":
        s = s[5:]
    try:
        r = safe_classify(s)
        host = _host_of(s)
    except ValueError:
        return REASON_BAD_LINK
    key = r.platform.value if r.platform not in (Platform.UNKNOWN, Platform.SITES) else _registry.host_owner(host)
    if key:
        return REASON_BUILTIN.format(label=_registry.label(key))
    if is_meta(host):
        return REASON_META
    if not host:
        return REASON_BAD_LINK
    if _K.ready and not _K.degraded:
        with _LOCK:
            key = _extractor_owner(_K, _full(s))
        if key:
            return REASON_BUILTIN.format(label=_registry.label(key))
    return ""


def ytdl_allowed() -> list:
    """yt-dlp's ``allowed_extractors`` for a 「其他网站」 run: ``['default', '-generic', '-<IE_NAME>', …]`` - never the
    generic extractor, never one that belongs to a built-in platform (``platforms.owners('yt-dlp')``).  Loads the
    extractors (download process only)."""
    with _LOCK:
        k = _kernels()
        names = sorted({_video_name(c).lower() for c, _key in k.ytdl_owned})
    return ["default", "-generic"] + ["-" + re.escape(n) for n in names]


def ytdl_match_filter(info) -> Optional[str]:
    """Compatibility filter: a local matcher failure refuses the entry as text."""
    try:
        return require_ytdl_match_filter(info)
    except MatcherUnavailable as exc:
        _record_matcher_fault(exc)
        return str(exc)


def require_ytdl_match_filter(info) -> Optional[str]:
    """yt-dlp's ``match_filter`` for a 「其他网站」 run: the reason to skip an entry whose ``extractor_key`` or
    ``webpage_url`` host belongs to a built-in platform or to Meta, else None."""
    if not isinstance(info, dict):
        return None
    if info.get("is_live") or info.get("is_upcoming") or info.get("live_status") in ("is_live", "is_upcoming"):
        return LIVE_TEXT
    ie = str(info.get("extractor_key") or info.get("ie_key") or "")
    page = str(info.get("webpage_url") or "")
    why, where = "", _host_of_safe(page) or ie
    key = _ytdl_key_owner(ie)
    if key:
        why = REASON_BUILTIN.format(label=_registry.label(key))
    elif page:
        why = require_child_reason(page)
        if why == REASON_BAD_LINK:
            why = ""
    return SKIPPED_CHILD.format(reason=why, host=where) if why else None


def subscribable(url: str) -> str:
    """v0.18: '' when ``url`` is a 「其他网站」 user page that can be subscribed, else why not (Chinese).  As delivered
    no link can: every one gets :data:`SITES_NO_SUBSCRIBE` (the input group puts its whitelist here)."""
    m = match_cached(url)                  # never load kernels on the GUI thread
    if m is None or m.verdict != "ok":
        return SITES_NO_SUBSCRIBE
    if m.extractor.startswith("gdl:"):
        sub = m.extractor.rsplit(":", 1)[-1]
        if re.fullmatch(r"(?:user|users|profile|artist|creator|channel|account|author|blog|member|uploads|posts)",
                        sub, re.I):
            return ""
    elif m.extractor.startswith("ytdl:"):
        key = m.extractor.split(":", 1)[1]
        if re.search(r"(?:User|Channel|Playlist|Profile|Uploads)$", key):
            return ""
    return SITES_NO_SUBSCRIBE


def rate_key(platform: str, url: str) -> str:
    """v0.18: the key the cooldown, throttle and pacing of a task of ``platform`` for ``url`` are kept under: the
    platform key itself, and for 「其他网站」 ``'sites:<registrable domain>'`` (``'sites:'`` alone for a link without
    a host: the engine refuses it before any request).  Pure: no request, no extractor, no state."""
    p = str(getattr(platform, "value", platform) or "")
    if p != SITES:
        return p
    return RATE_KEY_PREFIX + _site_of(url)


# ---------------------------------------------------------------- the matcher
CACHE_MAX = 4096
# gallery-dl categories that are no site: generic page scraping, hand-overs and helpers
GDL_EXCLUDED = frozenset({"generic", "recursive", "ytdl", "noop", "oauth"})
# gallery-dl categories of sites that only work with a login (refused when pasted)
GDL_LOGIN = frozenset({"pixiv", "pixiv-novel", "fanbox", "fantia", "patreon", "fansly", "subscribestar",
                       "seiga", "nijie"})
# Capability inventory, checked against the bundled sources. ``impersonate=True`` is optional in yt-dlp common.py;
# even Bandcamp / Dailymotion request mandatory impersonation only on a challenge/retry branch.  None of these
# names alone proves the public link needs curl_cffi, so refusal happens on the actual mandatory runtime error.
IMPERSONATE_IES = frozenset({
    "BandcampBaseIE", "ChaturbateIE", "DailymotionIE", "InstagramIE", "IwaraIE", "KickBaseIE", "Mir24TvIE",
    "MixcloudBaseIE", "NineGagIE", "NYTimesArticleIE", "PornHubBaseIE", "PornHubIE", "PornHubPagedPlaylistBaseIE",
    "PornHubPlaylistIE", "RedditIE", "SampleFocusIE", "SpankBangIE", "SpankBangPlaylistIE", "TelecincoIE",
    "TikTokBaseIE", "TikTokUserIE", "TikTokLiveIE", "TruthIE", "TV5MondePlusIE", "VimeoBaseInfoExtractor",
    "VimeoEventIE", "WSJArticleIE", "XHamsterIE",
})
DIRECTLINK = "directlink"
YTDL_GENERIC = "Generic"
# Only a no-extractor result can use this explicit resource route. Existing
# gallery directlink and concrete video extractors keep their original priority.
_MEDIA_EXTENSIONS = {
    'm4a': 'audio', 'aac': 'audio', 'flac': 'audio', 'aif': 'audio', 'aiff': 'audio',
    'oga': 'audio', 'weba': 'audio', 'amr': 'audio', 'wma': 'audio',
    'vtt': 'subtitle', 'srt': 'subtitle', 'ass': 'subtitle', 'ssa': 'subtitle',
    'ttml': 'subtitle', 'dfxp': 'subtitle', 'lrc': 'subtitle', 'sbv': 'subtitle',
    'epub': 'document', 'm3u8': 'hls', 'mpd': 'dash',
}
# what the verdicts say (the 「识别到」 preview: 「⚠ <reason>」; the engine's error text)
OWNED_TEXT = "这是 {label} 的链接（镜像或其他域名），请改用 {home} 的链接"
META_TEXT = "不支持 Facebook 等 Meta 旗下网站的链接"
LOGIN_TEXT = "{site} 需要登录才能下载；其他网站目前只下载不用登录的公开内容"
BROKEN_TEXT = "yt-dlp 标记该站点的提取器暂时失效，等内核更新后再试"
UNSUPPORTED_TEXT = "不支持的网站：{host}（如果这是分享短链接，请在浏览器打开后复制完整链接）"
SKIPPED_CHILD = "已跳过指向其他平台的链接（{reason}）：{host}"
LIVE_TEXT = "暂不支持下载直播（直播结束、有回放后再下载）"
SEARCH_TEXT = "暂不支持下载搜索结果 / 标签页"
IMPERSONATE_TEXT = "这个网站需要浏览器指纹组件（curl_cffi），本程序没有附带，暂时无法下载"
# the kind of a link by the extractor's name
_GDL_PROFILE = re.compile(r"(?:user|users|profile|artist|creator|channel|account|author|blog|member|uploads|"
                          r"posts|media|likes|favorite|favorites|gallery)$", re.I)
_GDL_SINGLE = re.compile(r"(?:post|image|images|work|status|pin|tweet|video|deviation|submission|illust|artwork|"
                         r"story|photo|note|clip|track|entry|file|issue|episode|item|watch|art|single|"
                         r"direct|page|gif|reel)$", re.I)
_YT_LIST = re.compile(r"(?:user|channel|playlist|set|sets|album|collection|series|tab|list|videos|"
                      r"collections|mylist|search|feed|likes|related|station|show|season|category)$", re.I)
_YT_PROFILE = re.compile(r"(?:user|channel|profile|creator|uploads)$", re.I)

_LOCK = threading.RLock()
_CACHE: dict = {}


class _Kernels:
    """The loaded extractors of this process (``_kernels``).  ``degraded``: a name the matcher relies on is missing
    (``gdl_compat.SITES_NAMES``) or a kernel cannot be imported - every link not judged offline is ``undecided``."""
    ready = False
    degraded = ""
    gdl_find = None
    ytdl_owned: list = []              # [(lazy IE class, platform key)] of the extractors of built-in platforms
    ytdl_free: list = []               # the other IE classes in yt-dlp's order, without the generic one
    ytdl_by_key: dict = {}             # ie_key -> platform key, for the owned ones


_K = _Kernels()


def _kernels() -> _Kernels:
    """Load gallery-dl's and yt-dlp's extractor tables once (the caller holds ``_LOCK``)."""
    if _K.ready:
        return _K
    try:
        from ..engines import gdl_compat

        gone = gdl_compat.missing_names(gdl_compat.SITES_NAMES)
        if gone:
            _K.degraded = gdl_compat.describe(gone) or "?"
        else:
            import gallery_dl.extractor as ge
            from yt_dlp.extractor import gen_extractor_classes

            ytdl_owners = _registry.owners("yt-dlp")
            owned, free, by_key = [], [], {}
            for c in gen_extractor_classes():
                key = c.ie_key()
                if key == YTDL_GENERIC:
                    continue
                o = _owner_of((getattr(c, "_module", "") or "", c.__module__),
                              (str(getattr(c, "IE_NAME", "") or ""), key), ytdl_owners)
                if o:
                    owned.append((c, o))
                    by_key[key] = o
                else:
                    free.append(c)
            # (``find`` is looked up at each call: the module's own name)
            _K.gdl_find = lambda u, _ge=ge: _ge.find(u)
            _K.ytdl_owned, _K.ytdl_free, _K.ytdl_by_key = owned, free, by_key
    except Exception as e:  # noqa: BLE001  (a kernel that cannot load: every link is undecided)
        _K.degraded = f"{type(e).__name__}: {e}"[:200]
    _K.ready = True
    return _K


def _owner_of(modules, names, owners: dict) -> str:
    """The platform key ``owners`` (module name -> key) gives an extractor: any part of one of its ``modules``
    (dotted paths) is an owned module name, or one of its ``names`` (category / IE_NAME / ie_key) starts with one."""
    for path in modules:
        for part in str(path or "").lower().split("."):
            if part in owners:
                return owners[part]
    for name in names:
        n = str(name or "").lower()
        for mod, key in owners.items():
            if n.startswith(mod):
                return key
    return ""


class MatcherUnavailable(RuntimeError):
    """A local SDK call did not answer; never a negative match or a content failure."""
    def __init__(self, kernel):
        self.kernel = kernel
        super().__init__(f"本地 {kernel} 接口未能完成链接检查。可在设置的平台支持详情中检查内核后重试。")


_MATCHER_FAULTS = ContextVar("sites_matcher_faults", default=None)


@contextmanager
def capture_matcher_faults():
    """One synchronous gallery job scope; nested scopes restore their caller.

    gallery-dl handles queued child jobs on the calling thread, before native
    media-pool submission. yt-dlp callbacks additionally receive their own sink
    explicitly, because Python threads do not inherit ContextVar state.
    """
    faults = []
    token = _MATCHER_FAULTS.set(faults)
    try:
        yield faults
    finally:
        _MATCHER_FAULTS.reset(token)


def _record_matcher_fault(exc):
    faults = _MATCHER_FAULTS.get()
    if faults is not None and not faults:
        faults.append(exc)


def _find_gallery(k, url):
    try:
        return k.gdl_find(url)
    except Exception as exc:  # noqa: BLE001 - third-party SDK
        raise MatcherUnavailable("gallery-dl") from exc


def _gallery_field(extractor, name):
    try:
        value = getattr(extractor, name) if name == "category" else getattr(extractor, name, "")
        return str(value or "")
    except Exception as exc:  # noqa: BLE001 - third-party SDK metadata
        raise MatcherUnavailable("gallery-dl") from exc


def _video_suitable(extractor, url):
    try:
        return bool(extractor.suitable(url))
    except Exception as exc:  # noqa: BLE001 - third-party SDK
        raise MatcherUnavailable("yt-dlp") from exc


def _video_working(extractor):
    try:
        return bool(extractor.working())
    except Exception as exc:  # noqa: BLE001 - unknown is not working=True
        raise MatcherUnavailable("yt-dlp") from exc


def _video_key(extractor):
    try:
        key = extractor.ie_key()
        if not isinstance(key, str) or not key:
            raise TypeError("invalid extractor key")
        return key
    except Exception as exc:  # noqa: BLE001 - third-party SDK metadata
        raise MatcherUnavailable("yt-dlp") from exc


def _video_name(extractor):
    try:
        return str(getattr(extractor, "IE_NAME", "") or "")
    except Exception as exc:  # noqa: BLE001 - third-party SDK metadata
        raise MatcherUnavailable("yt-dlp") from exc


def _gdl_owner(ex) -> str:
    return _owner_of((type(ex).__module__,), (_gallery_field(ex, "category"),),
                     _registry.owners("gallery-dl"))


def _extractor_owner(k: _Kernels, url: str) -> str:
    """The built-in platform an extractor that takes ``url`` belongs to ('' = none; the caller holds ``_LOCK``)."""
    ex = _find_gallery(k, url)
    if ex is not None:
        o = _gdl_owner(ex)
        if o:
            return o
    for c, o in k.ytdl_owned:
        if _video_suitable(c, url):
            return o
    return ""


def _ytdl_key_owner(ie: str) -> str:
    """The built-in platform of a yt-dlp extractor named by its ``ie_key`` ('' = none)."""
    if not ie:
        return ""
    if _K.ready and ie in _K.ytdl_by_key:
        return _K.ytdl_by_key[ie]
    return _owner_of((), (ie,), _registry.owners("yt-dlp"))


def _host_of_safe(url) -> str:
    try:
        return _host_of(url) if url else ""
    except ValueError:
        return ""


def _home(key: str) -> str:
    h = _registry.info(key).net_host if _registry.is_known(key) else ""
    return (h[4:] if h.startswith("www.") else h) or _registry.label(key)


def _owned(url: str, site: str, key: str, kernel: str = "") -> SiteMatch:
    return SiteMatch(url, "owned", site=site, kernel=kernel, owner=key,
                     reason=OWNED_TEXT.format(label=_registry.label(key), home=_home(key)))


def _offline(s: str) -> Optional[SiteMatch]:
    """The verdicts that need no extractor: a link that cannot be parsed, a link the router or a descriptor gives to
    a built-in platform, the Meta family.  None = the extractors decide."""
    try:
        host = _host_of(s) if s else ""
        r = safe_classify(s)
    except ValueError:
        host, r = "", None
    if not host:
        return SiteMatch(s, "unsupported", site=_site_of(s), reason=REASON_BAD_LINK)
    site = registrable_domain(host)
    if "://" in s and not s.lower().startswith(("http://", "https://")):
        return SiteMatch(s, "unsupported", site=site, reason=UNSUPPORTED_TEXT.format(host=host))
    if r is not None and r.platform not in (Platform.UNKNOWN, Platform.SITES):
        key = r.platform.value
        return SiteMatch(s, "owned", site=site, owner=key, reason=REASON_BUILTIN.format(label=_registry.label(key)))
    key = _registry.host_owner(host)
    if key:
        return _owned(s, site, key)
    if is_meta(host):
        if site in ("instagr.am", "cdninstagram.com"):
            return _owned(s, site, "instagram")
        return SiteMatch(s, "owned", site=site, reason=META_TEXT)
    return None


def _gdl_kind(sub: str) -> str:
    if _GDL_SINGLE.search(sub or ""):
        return LinkKind.SINGLE.value
    if _GDL_PROFILE.search(sub or ""):
        return LinkKind.PROFILE.value
    return LinkKind.COLLECTION.value if sub else LinkKind.SINGLE.value


def _ytdl_kind(c) -> str:
    key = _video_key(c)
    name = f"{key} {_video_name(c)}".replace(":", " ")
    if _YT_PROFILE.search(key) or re.search(r"(?:user|channel)\b", name, re.I):
        return LinkKind.PROFILE.value
    if _YT_LIST.search(key) or any(_YT_LIST.search(p) for p in name.split()):
        return LinkKind.COLLECTION.value
    return LinkKind.SINGLE.value


def _live_name(name: str) -> bool:
    # CamelCase / colon boundaries retain Streamable, StreamTape, StreamCloud and replay-video extractors.
    words = re.sub(r"([a-z])([A-Z])", r"\1 \2", name)
    return bool(re.search(r"(?:^|[^a-z])(?:live|livestream|stream)(?:$|[^a-z])", words, re.I))


def _ytdl_refusal(c) -> str:
    name = f"{_video_key(c)} {_video_name(c)}"
    if _live_name(name):
        return LIVE_TEXT
    if re.search(r"(?:Search|Tags?)(?:IE)?(?:$|[^a-z])", name):
        return SEARCH_TEXT
    return ""


def _full(s: str) -> str:
    """``s`` with a scheme and the scheme and host in lower case (the extractors' patterns want that)."""
    s = s if "://" in s else "https://" + s
    try:
        p = urlsplit(s)
        return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path, p.query, p.fragment))
    except ValueError:
        return s


def kernel_url(url) -> str:
    """``url`` as the extractors are given it: stripped, with a scheme, scheme and host in lower case."""
    return _full(str(url or "").strip())


def direct_media_kind(url: str) -> str:
    """An explicit new media suffix, never a page or query-string guess.

    This is recognition only, not permission to fetch. The media admission and
    anonymous transport revalidate the candidate and every actual destination.
    It is used only after the matcher has preserved all concrete SDK decisions.
    """
    value = str(url or '').strip()
    if not value or len(value) > 8192:
        return ''
    try:
        parsed = urlsplit(_full(value))
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            return ''
        _ = parsed.port
        path = unquote(parsed.path)
    except (ValueError, UnicodeError):
        return ''
    if any(ord(c) < 32 or ord(c) == 127 for c in value + path):
        return ''
    filename = path.rsplit('/', 1)[-1]
    extension = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    return _MEDIA_EXTENSIONS.get(extension, '')


def _capture_hint(url: str) -> str:
    """An unsupported page may offer analysis, never automatic extraction."""
    from .platform_capabilities import lookup_capability

    try:
        capability = lookup_capability(url)
    except (OSError, ValueError):
        return ''
    if (capability is not None and capability.id != 'generic_page'
            and capability.mode in ('public_page', 'conditional_capture')):
        return f'此页面暂不能直接下载，可用「媒体嗅探」分析实际公开资源（{capability.name}）'
    return ''


def url_key(url: str) -> str:
    """A generic site's identity: host/scheme ignore case, path/query do not; fragments do not select a resource."""
    s = str(url or "").strip()
    try:
        p = urlsplit(s if "://" in s else "https://" + s)
        if not p.hostname:
            return s
        # User information, when present, is case-sensitive too.  Only the host:port part is normalised.
        auth, separator, host = p.netloc.rpartition("@")
        netloc = auth + separator + host.lower() if separator else p.netloc.lower()
        return urlunsplit((p.scheme.lower(), netloc, p.path.rstrip("/"), p.query, ""))
    except ValueError:
        return s


def _judge(k: _Kernels, url: str, s: str) -> SiteMatch:
    """The verdict of the loaded extractors on ``s`` (``url`` as pasted; the caller holds ``_LOCK``)."""
    try:
        return _judge_available(k, url, s)
    except MatcherUnavailable as exc:
        return SiteMatch(url, "undecided", site=_site_of(s), kernel=exc.kernel, reason=str(exc))


def _judge_available(k: _Kernels, url: str, s: str) -> SiteMatch:
    host = _host_of(s)
    site = registrable_domain(host)
    ex = _find_gallery(k, s)
    cat = _gallery_field(ex, "category") if ex is not None else ""
    if ex is not None and cat in GDL_EXCLUDED:
        ex = None
    if ex is not None:
        o = _gdl_owner(ex)
        if o:
            return _owned(url, site, o, "gallery-dl")
    for c, o in k.ytdl_owned:
        if _video_suitable(c, s):
            return _owned(url, site, o, "yt-dlp")
    ie = None
    if ex is None or cat == DIRECTLINK:
        # A concrete gallery extractor has priority after all owner checks. Only
        # directlink/no-gallery needs the free video matchers to choose a kernel.
        ie = next((c for c in k.ytdl_free if _video_suitable(c, s)), None)
    if ex is not None:
        sub = _gallery_field(ex, "subcategory")
        extractor = f"gdl:{cat}:{sub}"
        if cat in GDL_LOGIN:
            return SiteMatch(url, "login", site=site, kernel="gallery-dl", reason=LOGIN_TEXT.format(site=site),
                             extractor=extractor)
        why = SEARCH_TEXT if re.search(r"(?:^|[-_])(?:search|tags?|tagged)(?:$|[-_])", sub, re.I) else ""
        why = why or (LIVE_TEXT if _live_name(sub) else "")
        if why:
            return SiteMatch(url, "unsupported", site=site, kernel="gallery-dl", kind=_gdl_kind(sub),
                             reason=why, extractor=extractor)
        if cat != DIRECTLINK or ie is None:
            kind = _gdl_kind(sub) if cat != DIRECTLINK else "single"
            return SiteMatch(url, "ok", site=site, kernel="gallery-dl", kind=kind, extractor=extractor)
    if ie is not None:
        extractor = f"ytdl:{_video_key(ie)}"
        working = _video_working(ie)
        if not working:
            return SiteMatch(url, "broken", site=site, kernel="yt-dlp", reason=BROKEN_TEXT, extractor=extractor)
        why = _ytdl_refusal(ie)
        if why:
            return SiteMatch(url, "unsupported", site=site, kernel="yt-dlp", kind=_ytdl_kind(ie),
                             reason=why, extractor=extractor)
        return SiteMatch(url, "ok", site=site, kernel="yt-dlp", kind=_ytdl_kind(ie), extractor=extractor)
    media_kind = direct_media_kind(s)
    if media_kind:
        return SiteMatch(url, 'ok', site=site, kernel='own', kind='single', extractor='media:' + media_kind)
    return SiteMatch(url, "unsupported", site=site, reason=_capture_hint(s) or UNSUPPORTED_TEXT.format(host=host))


def ytdl_working(url: str) -> bool:
    """Compatibility bool API; strict callers must distinguish failure from no match."""
    try:
        return require_ytdl_working(url)
    except MatcherUnavailable:
        return False


def require_ytdl_working(url: str) -> bool:
    """A completed positive fallback match, or a typed local SDK failure."""
    target = _full(str(url or "").strip())
    if _offline(target) is not None:
        return False
    with _LOCK:
        k = _kernels()
        if k.degraded:
            raise MatcherUnavailable("gallery-dl / yt-dlp")
        if _extractor_owner(k, target):
            return False
        for c in k.ytdl_free:
            if _video_suitable(c, target):
                return _video_working(c)
    return False


def degraded() -> str:
    """'' or why the matcher cannot judge in this process (a kernel name it relies on is missing)."""
    return _K.degraded if _K.ready else ""


def _reset_for_tests() -> None:
    """Forget the loaded tables and the cache (tests only)."""
    with _LOCK:
        _CACHE.clear()
        _K.ready, _K.degraded = False, ""
        _K.gdl_find, _K.ytdl_owned, _K.ytdl_free, _K.ytdl_by_key = None, [], [], {}
