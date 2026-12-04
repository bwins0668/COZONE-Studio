"""The platform registry (v0.16 contract C1): one ordered table of the platforms and what each one can do.

The older platform lists are derived from it, with the same contents and order: ``models.PLATFORM_LABELS`` /
``LONG_PLATFORMS`` / ``LIBRARY_PLATFORMS`` and ``settings.PLATFORMS`` / ``LOGIN_PLATFORMS``.  ``probe_urls`` keeps its
own links (``probe`` here says which platforms have one).  This module imports nothing of cozone, so every other
module may import it.

* :data:`REGISTRY`: the platforms in their display order (the web platforms of ``settings.PLATFORMS``, then BT, then
  the platforms added since v0.17).
* :func:`info` / :func:`label` / :func:`short` / :func:`kernel_of`, :func:`keys` (filtered by capability).
* 「我使用的平台」: :func:`used_platforms` (the platforms with tasks, subscriptions, a login file or downloaded
  files: a login file is only checked for existence and size, never opened) and :func:`visible` (what a platform list
  shows for the ``my_platforms`` setting; the platforms in ``always`` are never hidden).

v0.17 (contract C2): each entry is a descriptor.  After the 12 fields of v0.16 come the values the per-platform tables
of other modules hold (``since`` … ``failure_notice``, each with a careful default), so a platform added later is one
entry here plus its engine.  The 10 platforms of v0.16 have every field written out with the value v0.16 used; their
tables elsewhere keep their own literals and only take the new platforms from here (``settings.DEFAULT_LIMITS`` /
``DEFAULT_SLEEP`` / ``DEFAULT_BULK_PACING``, ``scheduler.RATE_MIN_COOLDOWN``, ``task_state.NET_PROBE_HOSTS``,
``engines.REGISTRY``, the ``HANDLE_PLATFORMS`` / ``ID_PLATFORMS`` lists, the theme's ``platform:<key>`` tokens, the
worker's unknown-link text).  Their ``hosts`` / ``domains`` / ``short_hosts`` only say whom a host belongs to
(:func:`host_owner`); ``router.classify`` keeps routing them by its own rules.

* Two entries follow BT: ``bluesky`` (routed by its ``rules``: :class:`LinkRule`, ``router._by_rules``) and ``sites``
  (「其他网站」: no hosts of its own, ``core/sites.py`` decides).  :data:`BLUESKY_BUILTIN` is the switch of the first:
  with the environment variable ``OG_V017_NO_BLUESKY=1`` (tests) the registry has no ``bluesky`` entry, and everything
  derived from it - the enum member, the rules, the tokens, the engine table - goes with it; bsky.app links are then
  links of 「其他网站」.
* :data:`NEW_IN_V017`: the keys added in v0.17, in registry order.
* :func:`owners`: the extractor modules of gallery-dl / yt-dlp that belong to a built-in platform (「其他网站」 never
  downloads through one of them); :func:`host_owner`: the platform a host belongs to.

v0.18 (contract C1): nine more descriptor fields after ``failure_notice`` (``short_profiles`` … ``engine_text``) and
three more :class:`LinkRule` fields (``host``, ``ident_template``, ``section``; kind 'short').  The 12 entries of
v0.17 write each new field out with what v0.17 did.  Four platforms follow Bluesky - niconico, Pinterest, Twitch,
Tumblr: anonymous, public content only, routed by their ``rules`` - and 其他网站 stays last.

* Each has a switch (:data:`V018_ON`; tests: the environment variable ``OG_V018_OFF``).  A platform switched off is
  missing from everything derived from the registry, as Bluesky is under ``OG_V017_NO_BLUESKY=1``; its links are
  「其他网站」's.  So no code names the enum member of one of them (``Platform.<KEY>``) outright: it uses the key,
  or ``Platform(key)`` after :func:`builtin`.
* :data:`NEW_IN_V018` (the keys added in v0.18), :data:`ADDED` (every key added since v0.17, sites last),
  :func:`new_in`.  ``NEW_IN_V017`` is unchanged.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from typing import Iterable, Mapping, Optional

KERNELS = ("gallery-dl", "yt-dlp", "own")
FOLDER_STYLES = ("handle", "account", "none")
# tests only: OG_V017_NO_BLUESKY=1 leaves Bluesky out of the registry (module docstring)
BLUESKY_BUILTIN = os.environ.get("OG_V017_NO_BLUESKY", "") != "1"


@dataclass(frozen=True)
class LinkRule:
    """One link shape of a platform that is routed by rules (``PlatformInfo.rules``, read by ``router._by_rules`` in
    order: the first rule whose ``pattern`` matches the whole path wins).  v0.18: a rule with a ``host`` is only tried
    on a host that pattern fully matches; the named groups of the host and of the path are the ones the templates
    use (``{user}``), next to the path's numbered groups (``{1}``)."""
    pattern: str               # a regular expression for the link's path ('/' + its parts joined by '/', no query)
    kind: str                  # models.LinkKind value: profile | single | collection | short | unknown
    ident_group: int = 1       # the group that is Route.ident (0 = none)
    url_template: str = ""     # Route.url with the groups as {1}, {2} … or {name}; '' = the link as it was pasted
    tab: str = ""              # the Chinese name of a page that is not downloaded (Route.tab); '' = downloaded
    lower: bool = True         # the ident is lower-cased
    # ---- v0.18 (contract C1)
    host: str = ""             # a regular expression the host (router._host) must fully match; '' = any of its hosts
    ident_template: str = ""   # Route.ident from the groups ('{user}/{board}'); '' = the group ident_group
    section: str = ""          # Route.section


@dataclass(frozen=True)
class PlatformInfo:
    key: str               # the platform value of tasks, settings and folders ("instagram" ...)
    label: str             # the name the UI shows (「X / Twitter」, 「哔哩哔哩」 ...)
    short: str             # a two-letter badge (IG / X / Th / 微 / B / 抖 / TT / 红 / YT / BT)
    order: int             # position in REGISTRY
    web: bool              # a web platform (settings.PLATFORMS: 并发 / 网络 / 画质 tables)
    login: bool            # has a login (settings.LOGIN_PLATFORMS)
    long: bool             # hours-long tasks with their own slots (models.LONG_PLATFORMS)
    library: bool          # a platform folder of the download dir (models.LIBRARY_PLATFORMS)
    probe: bool            # has a health-probe link (probe_urls.PROBE_SINGLE)
    kernel: str            # what downloads it: KERNELS (gallery-dl / yt-dlp can be updated automatically)
    auto_probe: bool       # the daily automatic probe may test it (never Instagram: the user's IP is rate-limited)
    anon_risky: bool       # anonymous requests get refused or rate-limited: never sent on the user's behalf
    # ---- v0.17 (contract C2): what the per-platform tables of other modules hold
    since: int = 17                    # the minor version that added it: 13 = the 8 of v0.13, 14 = youtube / bt
    limit: int = 1                     # tasks at a time (settings.DEFAULT_LIMITS)
    sleep: float = 3.0                 # seconds between requests (settings.DEFAULT_SLEEP: the web platforms)
    bulk: Optional[tuple] = None       # (gap_lo, gap_hi, daily_cap) of a bulk import; None = the '*' row
    min_cooldown: float = 0.0          # shortest rate-limit cooldown in seconds (scheduler.RATE_MIN_COOLDOWN; 0 = none)
    net_host: str = ""                 # the host whose name lookup says the network is back ('' = none)
    engine: str = ""                   # 'module:Class' below cozone.engines (engines.REGISTRY)
    folders: str = "none"              # FOLDER_STYLES: author folders named after the handle / found by account id
    named: str = ""                    # its name in the worker's unknown-link text ('' = label)
    colors: Optional[tuple] = None     # (dark hex, light hex) of its dot and chip; None = a neutral grey
    hosts: tuple = ()                  # its hosts by exact name (after a leading 'www.' is dropped)
    domains: tuple = ()                # its hosts by name or sub-domain
    short_hosts: tuple = ()            # its share short-link hosts (exact name)
    rules: tuple = ()                  # LinkRule, in order: only for platforms the router has no branch for
    gdl_modules: tuple = ()            # gallery-dl extractor modules that are this platform's (owners)
    ytdl_modules: tuple = ()           # yt-dlp extractor modules that are this platform's (owners)
    failure_notice: bool = True        # repeated failures raise 「平台多次失败」
    # ---- v0.18 (contract C1)
    short_profiles: bool = False       # a share short link may lead to a profile / list: previews resolve it first
    ascii_links: bool = True           # its links are ASCII: a non-ASCII word glued to a link's end is cut off
    case_keys: bool = False            # Route.key keeps the case of the ident
    account_id: str = ""               # folders 'account': a regular expression of an account id (engines/accounts)
    eta: bool = False                  # the 信息 column shows the time left
    auto_update: bool = False          # repeated failures may start an automatic kernel update
    naming: str = ""                   # where its files go, as an example path (the 「平台」 page)
    links: str = ""                    # the links it downloads (the 「平台」 page)
    engine_text: str = ""              # how it downloads, as shown; '' = the name of its kernel


def _p(order, key, label, short, *, web=True, login=False, long=False, library=True, probe=False, kernel="own",
       auto_probe=False, anon_risky=False, **more) -> PlatformInfo:
    """One entry.  What is left out is the careful choice for a new platform: no login, no probe, one task at a time,
    3 s between requests, never an automatic kernel update (``PlatformInfo``'s defaults for ``more``)."""
    return PlatformInfo(key, label, short, order, web, login, long, library, probe, kernel, auto_probe, anon_risky,
                        **more)


# The 10 platforms of v0.16: every field with the value v0.16 used (tests/test_contracts_v017_platforms.py compares
# them with the tables of v0.16).
_V016 = (
    _p(0, "instagram", "Instagram", "IG", web=True, login=True, long=False, library=True, probe=True,
       kernel="gallery-dl", auto_probe=False, anon_risky=True, since=13, limit=1, sleep=3.0, bulk=(20, 40, 300),
       min_cooldown=0.0, net_host="www.instagram.com", engine="instagram_engine:InstagramEngine", folders="handle",
       named="", colors=("#e57ad4", "#b8338f"), hosts=(), domains=("instagram.com",), short_hosts=(), rules=(),
       gdl_modules=("instagram",), ytdl_modules=("instagram",), failure_notice=True,
       short_profiles=False, ascii_links=True, case_keys=False, account_id="", eta=False, auto_update=True,
       naming=r"下载目录\instagram\<用户名>\<日期>_<帖子代码>_<序号>.<扩展名>", links="主页、帖子 / Reels、快拍和精选",
       engine_text="gallery-dl"),
    _p(1, "x", "X / Twitter", "X", web=True, login=True, long=False, library=True, probe=True,
       kernel="gallery-dl", auto_probe=True, anon_risky=False, since=13, limit=2, sleep=1.0, bulk=None,
       min_cooldown=0.0, net_host="x.com", engine="x_engine:XEngine", folders="handle", named="X",
       colors=("#d5d8de", "#3b3e45"),
       hosts=("x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com", "fxtwitter.com", "vxtwitter.com",
              "fixupx.com", "nitter.net"),
       domains=(), short_hosts=("t.co",), rules=(), gdl_modules=("twitter", "nitter"),
       ytdl_modules=("twitter", "nitter"), failure_notice=True,
       short_profiles=False, ascii_links=True, case_keys=False, account_id="", eta=False, auto_update=True,
       naming=r"下载目录\x\<用户名>\<日期>_<推文 id>_<序号>.<扩展名>", links="主页、单条推文、列表",
       engine_text="gallery-dl"),
    _p(2, "threads", "Threads", "Th", web=True, login=True, long=False, library=True, probe=True,
       kernel="own", auto_probe=True, anon_risky=False, since=13, limit=2, sleep=2.0, bulk=None,
       min_cooldown=0.0, net_host="www.threads.com", engine="threads_engine:ThreadsEngine", folders="handle",
       named="", colors=("#a99bff", "#6c55d8"), hosts=(), domains=("threads.net", "threads.com"), short_hosts=(),
       rules=(), gdl_modules=("threads",), ytdl_modules=("threads",), failure_notice=True,
       short_profiles=False, ascii_links=True, case_keys=False, account_id="", eta=False, auto_update=True,
       naming=r"下载目录\threads\<用户名>\<日期>_<帖子代码>_<序号>.<扩展名>", links="主页、单个帖子",
       engine_text="自带"),
    _p(3, "weibo", "微博", "微", web=True, login=True, long=False, library=True, probe=True,
       kernel="own", auto_probe=True, anon_risky=False, since=13, limit=3, sleep=1.0, bulk=None,
       min_cooldown=0.0, net_host="weibo.com", engine="weibo_engine:WeiboEngine", folders="account",
       named="", colors=("#ffa04d", "#b45f0c"), hosts=(), domains=("weibo.com", "weibo.cn"), short_hosts=("t.cn",),
       rules=(), gdl_modules=("weibo",), ytdl_modules=("weibo",), failure_notice=True,
       short_profiles=True, ascii_links=False, case_keys=False, account_id="", eta=False, auto_update=True,
       naming=r"下载目录\weibo\<昵称>\<日期>_<微博 id>_<序号>.<扩展名>", links="主页、单条微博",
       engine_text="自带"),
    _p(4, "bilibili", "哔哩哔哩", "B", web=True, login=True, long=False, library=True, probe=True,
       kernel="yt-dlp", auto_probe=True, anon_risky=False, since=13, limit=3, sleep=1.0, bulk=None,
       min_cooldown=0.0, net_host="www.bilibili.com", engine="bilibili_engine:BilibiliEngine", folders="account",
       named="B站", colors=("#5aa9ff", "#1d74d0"), hosts=(), domains=("bilibili.com",),
       short_hosts=("b23.tv", "bili2233.cn"), rules=(), gdl_modules=("bilibili",), ytdl_modules=("bilibili",),
       failure_notice=True,
       short_profiles=True, ascii_links=True, case_keys=False, account_id="", eta=True, auto_update=True,
       naming=r"下载目录\bilibili\<UP主>\<日期>_<BV号>_<标题>.mp4",
       links="UP主主页、单个视频、合集 / 列表 / 收藏夹、图文", engine_text="yt-dlp"),
    _p(5, "douyin", "抖音", "抖", web=True, login=True, long=False, library=True, probe=True,
       kernel="own", auto_probe=True, anon_risky=False, since=13, limit=3, sleep=1.0, bulk=None,
       min_cooldown=0.0, net_host="www.douyin.com", engine="douyin_engine:DouyinEngine", folders="account",
       named="", colors=("#3fd6e4", "#0b8c97"), hosts=(), domains=("douyin.com", "iesdouyin.com"),
       short_hosts=("v.douyin.com",), rules=(), gdl_modules=("douyin",), ytdl_modules=("douyin",),
       failure_notice=True,
       short_profiles=True, ascii_links=True, case_keys=False, account_id="", eta=False, auto_update=True,
       naming=r"下载目录\douyin\<昵称>\<日期>_<作品 id>_<序号>.<扩展名>", links="主页、单个作品、合集",
       engine_text="自带"),
    _p(6, "tiktok", "TikTok", "TT", web=True, login=True, long=False, library=True, probe=True,
       kernel="gallery-dl", auto_probe=True, anon_risky=False, since=13, limit=2, sleep=1.0, bulk=None,
       min_cooldown=0.0, net_host="www.tiktok.com", engine="tiktok_engine:TikTokEngine", folders="handle",
       named="", colors=("#5ad69a", "#1b8a4f"), hosts=(), domains=("tiktok.com",),
       short_hosts=("vm.tiktok.com", "vt.tiktok.com"), rules=(), gdl_modules=("tiktok",), ytdl_modules=("tiktok",),
       failure_notice=True,
       short_profiles=True, ascii_links=True, case_keys=False, account_id="", eta=False, auto_update=True,
       naming=r"下载目录\tiktok\<用户名>\<日期>_<作品 id>_<标题>.<扩展名>", links="主页、单个视频 / 图文",
       engine_text="gallery-dl"),
    # (小红书's short-link hosts count with their sub-domains, as the router reads them: they are domains too)
    _p(7, "xiaohongshu", "小红书", "红", web=True, login=True, long=False, library=True, probe=True,
       kernel="own", auto_probe=True, anon_risky=False, since=13, limit=1, sleep=3.0, bulk=None,
       min_cooldown=0.0, net_host="www.xiaohongshu.com", engine="xiaohongshu_engine:XiaohongshuEngine",
       folders="account", named="", colors=("#ff6f91", "#d12a5a"), hosts=(),
       domains=("xiaohongshu.com", "rednote.com", "xhslink.com", "xhslink.cn", "xhsurl.com", "xhsurl.cn"),
       short_hosts=("xhslink.com", "xhslink.cn", "xhsurl.com", "xhsurl.cn"), rules=(),
       gdl_modules=("xiaohongshu",), ytdl_modules=("xiaohongshu",), failure_notice=True,
       short_profiles=True, ascii_links=True, case_keys=False, account_id="", eta=False, auto_update=True,
       naming=r"下载目录\xiaohongshu\<昵称>\<日期>_<笔记 id>_<序号>.<扩展名>", links="主页、单篇笔记",
       engine_text="自带"),
    _p(8, "youtube", "YouTube", "YT", web=True, login=False, long=False, library=True, probe=True,
       kernel="yt-dlp", auto_probe=True, anon_risky=False, since=14, limit=1, sleep=1.0, bulk=(10, 20, 0),
       min_cooldown=3600.0, net_host="www.youtube.com", engine="youtube_engine:YouTubeEngine", folders="account",
       named="", colors=("#ff6b5e", "#c42b1c"),
       hosts=("youtube.com", "m.youtube.com", "music.youtube.com", "youtubekids.com", "youtube-nocookie.com"),
       domains=(), short_hosts=("youtu.be",), rules=(), gdl_modules=("youtube",), ytdl_modules=("youtube",),
       failure_notice=True,
       short_profiles=False, ascii_links=False, case_keys=True, account_id="", eta=True, auto_update=True,
       naming=r"下载目录\youtube\<频道>\<日期>_<视频 id>_<标题>.mp4", links="频道、单个视频 / Shorts、播放列表",
       engine_text="yt-dlp"),
    # (BT is no web platform: ``sleep`` has no meaning for it and settings.DEFAULT_SLEEP has no entry)
    # v0.44: built-in BT revived behind core/bt_policy.bt_enabled; the descriptor
    # again describes a real download platform (historical records still decode).
    _p(9, "bt", "BT / 磁力", "BT", web=False, login=False, long=True, library=False, probe=False,
       kernel="own", auto_probe=False, anon_risky=False, since=14, limit=2, sleep=0.0, bulk=None,
       min_cooldown=0.0, net_host="", engine="", folders="none",
       named="磁力链接", colors=("#c9d65a", "#6a7700"), hosts=(), domains=(), short_hosts=(), rules=(),
       gdl_modules=(), ytdl_modules=(), failure_notice=False,
       short_profiles=False, ascii_links=False, case_keys=False, account_id="", eta=False, auto_update=False,
       naming=r"下载目录\bt\<种子名>", links="磁力链接与 .torrent（内置下载）",
       engine_text="libtorrent"),
)

# ---- v0.17: Bluesky (anonymous, the public API only) and 「其他网站」
BLUESKY_URL = "https://bsky.app"
_BSKY_USER = r"/profile/([^/]+)"
# a profile and one post are downloaded; the other pages are refused by name.  Route.url is always the bsky.app link
BLUESKY_RULES = (
    LinkRule(_BSKY_USER + r"/post/([^/]+)", "single", 2, BLUESKY_URL + "/profile/{1}/post/{2}"),
    LinkRule(_BSKY_USER + r"/likes", "profile", 1, BLUESKY_URL + "/profile/{1}/likes", "喜欢"),
    LinkRule(_BSKY_USER + r"/feed/([^/]+)", "profile", 1, BLUESKY_URL + "/profile/{1}/feed/{2}", "自定义动态"),
    LinkRule(_BSKY_USER + r"/lists/([^/]+)", "profile", 1, BLUESKY_URL + "/profile/{1}/lists/{2}", "列表"),
    LinkRule(_BSKY_USER + r"/follows", "profile", 1, BLUESKY_URL + "/profile/{1}/follows", "关注"),
    LinkRule(_BSKY_USER + r"/followers", "profile", 1, BLUESKY_URL + "/profile/{1}/followers", "粉丝"),
    LinkRule(_BSKY_USER, "profile", 1, BLUESKY_URL + "/profile/{1}"),
    LinkRule(r"/search(?:/.*)?", "unknown", 0, "", "搜索"),
    LinkRule(r"/hashtag/.+", "unknown", 0, "", "话题"),
    LinkRule(r"/saved(?:/.*)?", "unknown", 0, "", "收藏"),
)
# v0.18 (declared v018-bluesky-colour, a visible change of the released v0.17.0): v0.17.0 drew Bluesky in the purple
# BLUESKY_V017_COLORS, too near Instagram; now a sky blue.  Nothing stored depends on a colour.  Bluesky never starts
# an automatic kernel update (declared v018-no-kernel-update)
BLUESKY_V017_COLORS = ("#d18ef6", "#872eb8")
_BLUESKY = _p(10, "bluesky", "Bluesky", "BS", kernel="gallery-dl", limit=1, sleep=1.0, bulk=(3, 6, 0),
              net_host="bsky.app", engine="bluesky_engine:BlueskyEngine", folders="handle",
              colors=("#019bc2", "#016883"),
              hosts=("bsky.app", "main.bsky.dev", "fxbsky.app", "vxbsky.app", "cbsky.app", "bskye.app", "bskyx.app"),
              rules=BLUESKY_RULES, gdl_modules=("bluesky",), ytdl_modules=("bluesky",),
              short_profiles=False, ascii_links=True, case_keys=False, account_id="", eta=False, auto_update=False,
              naming=r"下载目录\bluesky\<用户名>\<日期>_<帖子 id>_<序号>.<扩展名>", links="主页、单条帖子",
              engine_text="gallery-dl")
# every other site gallery-dl / yt-dlp know: one slot for all of them, never a login, no 「平台多次失败」
_SITES = _p(11, "sites", "其他网站", "其", kernel="own", limit=1, sleep=3.0, bulk=(15, 30, 200),
            engine="sites_engine:SitesEngine", folders="none", colors=None, failure_notice=False,
            short_profiles=False, ascii_links=False, case_keys=False, account_id="", eta=False, auto_update=False,
            naming=r"下载目录\sites\<网站>\<作者>\…", links="gallery-dl / yt-dlp 认得的其他网站上的公开内容",
            engine_text="gallery-dl / yt-dlp")

# ---- v0.18: niconico, Pinterest, Twitch, Tumblr (anonymous, public content only; rules as the scouts tested them)
NICO_URL = "https://www.nicovideo.jp"
NICONICO_RULES = (
    LinkRule(r"/.*", "unknown", 0, "", "直播", host=r"live2?\.nicovideo\.jp"),
    LinkRule(r"/.*", "unknown", 0, "", "静画（需要登录）", host=r"seiga\.nicovideo\.jp"),
    LinkRule(r"/(?P<id>(?:sm|nm|so)\d+)", "single", 0, NICO_URL + "/watch/{id}", host=r"nico\.ms",
             ident_template="{id}"),
    LinkRule(r"/.+", "short", 0, host=r"nico\.ms"),
    LinkRule(r"/(?:watch|shorts)/(?P<id>(?:[a-z]{2})?\d+)", "single", 0, NICO_URL + "/watch/{id}",
             ident_template="{id}"),
    LinkRule(r"/user/(?P<uid>\d+)(?:/video)?", "profile", 0, NICO_URL + "/user/{uid}/video", ident_template="{uid}"),
    LinkRule(r"/(?:user/\d+/)?mylist/(?P<mid>\d+)", "collection", 0, NICO_URL + "/mylist/{mid}",
             ident_template="mylist/{mid}"),
    LinkRule(r"/(?:user/\d+/)?series/(?P<sid>\d+)", "collection", 0, NICO_URL + "/series/{sid}",
             ident_template="series/{sid}"),
    LinkRule(r"/tag/.+", "unknown", 0, "", "标签"),
    LinkRule(r"/search(?:/.*)?", "unknown", 0, "", "搜索"),
    LinkRule(r"/my(?:/.*)?", "unknown", 0, "", "我的页面（需要登录）"),
)
PIN_URL = "https://www.pinterest.com"
_PIN_PAGES = r"(?:search|ideas|today|explore|categories|business|settings|login|_saved|_tools|news_hub|homefeed)"
PINTEREST_RULES = (
    LinkRule(r"/.+", "short", 0, host=r"pin\.it"),
    LinkRule(r"/url_shortener/[^/]+/redirect/?", "short", 0),
    LinkRule(r"/pin/(?P<id>\d+)/?", "single", 0, PIN_URL + "/pin/{id}/", ident_template="{id}"),
    LinkRule(r"/search/.*", "unknown", 0, "", "搜索"),
    LinkRule("/" + _PIN_PAGES + r"(?:/.*)?", "unknown", 0),
    LinkRule(r"/(?P<user>[^/]+)/_created/?", "profile", 0, PIN_URL + "/{user}/_created/", ident_template="{user}",
             section="created"),
    LinkRule(r"/(?P<user>[^/]+)/pins/?", "profile", 0, PIN_URL + "/{user}/pins/", ident_template="{user}",
             section="pins"),
    LinkRule(r"/(?P<user>[^/]+)(?:/_saved)?/?", "profile", 0, PIN_URL + "/{user}/", ident_template="{user}"),
    LinkRule(r"/(?P<user>[^/]+)/(?P<board>[^/]+)/?", "collection", 0, PIN_URL + "/{user}/{board}/",
             ident_template="{user}/{board}"),
    LinkRule(r"/(?P<user>[^/]+)/(?P<board>[^/]+)/(?P<sec>[^/]+)/?", "collection", 0,
             PIN_URL + "/{user}/{board}/{sec}/", ident_template="{user}/{board}/{sec}"),
)
TWITCH_URL = "https://www.twitch.tv"
_TW_PAGES = r"(?:directory|downloads|settings|search|p|jobs|turbo|subscriptions|inventory|wallet|friends|messages|" \
            r"drops|videos|clip|collections)"
TWITCH_RULES = (
    LinkRule(r"/(?P<slug>[^/]+)", "single", 0, "https://clips.twitch.tv/{slug}", host=r"clips\.twitch\.tv",
             lower=False, ident_template="{slug}"),
    LinkRule(r"/.*", "unknown", 0, "", "播放器链接（请粘贴 twitch.tv/videos/… 链接）", host=r"player\.twitch\.tv"),
    LinkRule(r"/videos/(?P<id>\d+)", "single", 0, TWITCH_URL + "/videos/{id}", ident_template="{id}"),
    LinkRule(r"/(?P<user>[^/]+)/(?:v|video)/(?P<id>\d+)", "single", 0, TWITCH_URL + "/videos/{id}",
             ident_template="{id}"),
    LinkRule(r"/(?P<user>[^/]+)/clip/(?P<slug>[^/]+)", "single", 0, "https://clips.twitch.tv/{slug}", lower=False,
             ident_template="{slug}"),
    LinkRule(r"/collections/(?P<cid>[^/]+)", "collection", 0, TWITCH_URL + "/collections/{cid}", lower=False,
             ident_template="collection/{cid}"),
    LinkRule("/" + _TW_PAGES + r"(?:/.*)?", "unknown", 0),
    LinkRule(r"/(?P<user>[^/]+)/videos(?:/.*)?", "profile", 0, "", ident_template="{user}", section="videos"),
    LinkRule(r"/(?P<user>[^/]+)/clips/?", "collection", 0, TWITCH_URL + "/{user}/clips",
             ident_template="{user}/clips"),
    LinkRule(r"/(?P<user>[^/]+)/?", "unknown", 0, "", "直播"),
    LinkRule(r"/(?P<user>[^/]+)/.+", "unknown", 0),
)
TUMBLR_URL = "https://www.tumblr.com"
_BLOG_HOST = r"(?!www\.|api\.|assets\.|static\.)(?P<blog>[a-z0-9-]+)\.tumblr\.com"
_TUM_PAGES = r"(?:dashboard|likes|search|tagged|explore|settings|following|inbox|login|register|new|docs)"
TUMBLR_RULES = (
    LinkRule(r"/.+", "short", 0, host=r"tmblr\.co"),
    LinkRule(r"/.*", "unknown", 0, host=r"\d+\.media\.tumblr\.com"),
    LinkRule(r"/post/(?P<id>\d+)(?:/.*)?", "single", 0, TUMBLR_URL + "/{blog}/{id}", host=_BLOG_HOST,
             ident_template="{id}"),
    LinkRule(r"/tagged/.+", "unknown", 0, "", "标签", host=_BLOG_HOST),
    LinkRule(r"/likes(?:/.*)?", "unknown", 0, "", "喜欢", host=_BLOG_HOST),
    LinkRule(r"/(?:archive)?/?", "profile", 0, TUMBLR_URL + "/{blog}", host=_BLOG_HOST, ident_template="{blog}"),
    LinkRule(r"/blog/view/(?P<blog>[^/]+)/(?P<id>\d+)(?:/.*)?", "single", 0, TUMBLR_URL + "/{blog}/{id}",
             ident_template="{id}"),
    LinkRule(r"/likes(?:/.*)?", "unknown", 0, "", "喜欢"),
    LinkRule(r"/dashboard(?:/.*)?", "unknown", 0, "", "首页 / 关注动态"),
    LinkRule(r"/(?:search|tagged)/.+", "unknown", 0, "", "搜索 / 标签"),
    LinkRule("/" + _TUM_PAGES + r"(?:/.*)?", "unknown", 0),
    LinkRule(r"/(?P<blog>[a-z0-9-]+)/(?P<id>\d+)(?:/.*)?", "single", 0, TUMBLR_URL + "/{blog}/{id}",
             ident_template="{id}"),
    LinkRule(r"/(?P<blog>[a-z0-9-]+)/?", "profile", 0, TUMBLR_URL + "/{blog}", ident_template="{blog}"),
)
# Pinterest's country sites, by name (no host pattern: host_owner stays an exact match)
PINTEREST_DOMAINS = ("pinterest.com", "pinterest.jp", "pinterest.co.uk", "pinterest.ca", "pinterest.de",
                     "pinterest.fr", "pinterest.es", "pinterest.it", "pinterest.com.au", "pinterest.com.mx",
                     "pinterest.ch", "pinterest.at", "pinterest.nz", "pinterest.ie", "pinterest.co.kr",
                     "pinterest.ru", "pinterest.pt", "pinterest.se", "pinterest.dk", "pinterest.cl", "pinterest.ph")
# the careful choices of every platform added this round (the descriptor's defaults say the same)
_SAFE18 = dict(since=18, login=False, probe=False, auto_probe=False, anon_risky=False, limit=1, library=True,
               web=True, auto_update=False, failure_notice=True)
# (each has a net_host, as every built-in platform but 其他网站: a task that met a network error waits until that
# host's name can be looked up again)
_V018 = (
    _p(11, "niconico", "niconico", "NC", kernel="yt-dlp", sleep=3.0, bulk=(10, 20, 0), min_cooldown=0.0,
       net_host="www.nicovideo.jp", engine="niconico_engine:NiconicoEngine", folders="account", named="",
       colors=("#a98b4b", "#6a4d01"), hosts=(), domains=("nicovideo.jp",), short_hosts=("nico.ms",),
       rules=NICONICO_RULES, gdl_modules=(), ytdl_modules=("niconico",),
       short_profiles=False, ascii_links=True, case_keys=False, account_id=r"\d+", eta=True,
       naming=r"下载目录\niconico\<投稿者>\<日期>_<sm号>_<标题前 60 字>.mp4",
       links="单个视频、投稿者的全部视频、公开的 mylist 和系列", engine_text="yt-dlp", **_SAFE18),
    # (ascii_links off: a board's or a section's name may be Japanese - cutting it would make the link a profile)
    _p(12, "pinterest", "Pinterest", "PI", kernel="gallery-dl", sleep=2.0, bulk=(5, 10, 300), min_cooldown=0.0,
       net_host="www.pinterest.com", engine="pinterest_engine:PinterestEngine", folders="handle", named="",
       colors=("#fdb1ab", "#7d3c3a"), hosts=(), domains=PINTEREST_DOMAINS, short_hosts=("pin.it",),
       rules=PINTEREST_RULES, gdl_modules=("pinterest",), ytdl_modules=("pinterest",),
       short_profiles=True, ascii_links=False, case_keys=False, account_id="", eta=False,
       naming=r"下载目录\pinterest\<画板主人>\<画板名>\<日期>_<pin号>_<序号>.<扩展名>",
       links="单个 pin、画板、画板分区、用户主页", engine_text="gallery-dl", **_SAFE18),
    _p(13, "twitch", "Twitch", "TW", kernel="yt-dlp", sleep=1.0, bulk=(10, 20, 0), min_cooldown=0.0,
       net_host="www.twitch.tv", engine="twitch_engine:TwitchEngine", folders="handle", named="",
       colors=("#ecc3fd", "#664274"), hosts=(), domains=("twitch.tv",), short_hosts=(),
       rules=TWITCH_RULES, gdl_modules=("twitch",), ytdl_modules=("twitch",),
       short_profiles=False, ascii_links=True, case_keys=True, account_id="", eta=True,
       naming=r"下载目录\twitch\<频道>\<日期>_<v号或 slug>_<标题前 60 字>.mp4",
       links="录像、片段、频道的录像 / 片段列表、合集", engine_text="yt-dlp", **_SAFE18),
    _p(14, "tumblr", "Tumblr", "TB", kernel="gallery-dl", sleep=2.0, bulk=(5, 10, 200), min_cooldown=0.0,
       net_host="www.tumblr.com", engine="tumblr_engine:TumblrEngine", folders="handle", named="",
       colors=("#46a511", "#335825"), hosts=(), domains=("tumblr.com",), short_hosts=("tmblr.co",),
       rules=TUMBLR_RULES, gdl_modules=("tumblr",), ytdl_modules=("tumblr",),
       short_profiles=False, ascii_links=True, case_keys=False, account_id="", eta=False,
       naming=r"下载目录\tumblr\<博客>\<日期>_<帖子 id>_<序号>.<扩展名>",
       links="博客、单帖（不下转发）", engine_text="gallery-dl", **_SAFE18),
)
V018_KEYS: tuple[str, ...] = tuple(p.key for p in _V018)
# the switches of this round's platforms: the merge step sets False where the engine did not land - the registry, the
# enum, the rules, the tokens, the owner tables and the engine table then lack it, and its links are 「其他网站」's
V018_ON: dict[str, bool] = {
    "niconico": True,
    "pinterest": True,
    "twitch": True,
    "tumblr": True,
}
# tests only: OG_V018_OFF=twitch,tumblr (or 'all') leaves those out as well
V018_OFF_ENV = "OG_V018_OFF"


def _v018_off() -> frozenset:
    words = {w.strip().lower() for w in os.environ.get(V018_OFF_ENV, "").split(",") if w.strip()}
    return frozenset(V018_KEYS) if "all" in words else frozenset(words & set(V018_KEYS))


# ---- v0.47: 蓝奏云家族网盘（匿名分享，抓取补强路线 P2）。一个平台统管 lanzou 家族与 ilanzou 优享版，
# engine 按 host 分派。家族变体域名按已知形态枚举（lanzou+单字母后缀等 ×4 TLD）；engine 内部用完整正则
# 校验跳转目标，新变体域名出现时在此补列。ilanzou 规则必须先于 lanzou（ilanzou.com 含 lanzou.com 子串）。
_LANZOU_NAMES = ("lanzou", "lanzox", "lansou", "lansox", "ilanzou", "lanzn", "woozooo") + tuple(
    "lanzou" + chr(c) for c in range(ord("a"), ord("z") + 1))
LANZOU_DOMAINS: tuple[str, ...] = tuple(
    f"{name}.{tld}" for name in _LANZOU_NAMES for tld in ("com", "net", "org", "cn"))
_LANZOU_HOST = r"(?:[a-z0-9-]+\.)*(?:lanzou[a-z0-9-]*|lan[zs]o[ux]|lanzn|woozooo)\.(?:com|net|org|cn)"
_ILANZOU_HOST = r"(?:[a-z0-9-]+\.)*ilanzou\.(?:com|net|org|cn)"
LANZOU_RULES = (
    LinkRule(r"/s/(?P<id>[A-Za-z0-9_-]+)", "single", 0, host=_ILANZOU_HOST, ident_template="{id}", lower=False),
    LinkRule(r"/(?:[A-Za-z0-9_-]+/)?(?P<id>[A-Za-z0-9]+)", "single", 0, host=_LANZOU_HOST,
             ident_template="{id}", lower=False),
)
_LANZOU = _p(15, "lanzou", "蓝奏云", "蓝", since=47, sleep=1.0, bulk=(10, 20, 0), net_host="www.lanzoui.com",
             engine="lanzou_engine:LanzouEngine", colors=("#53ac9d", "#32675e"),
             domains=LANZOU_DOMAINS, rules=LANZOU_RULES, case_keys=True,
             naming=r"下载目录\lanzou\<分享标题>\<文件名>",
             links="蓝奏云 / 蓝奏优享版的分享链接（单文件、文件夹、提取码）", engine_text="自带")
V047_KEYS: tuple[str, ...] = ("lanzou",)
V047_ON: dict[str, bool] = {"lanzou": True}
# tests only: OG_V047_OFF=lanzou (or 'all') leaves it out; its links are 「其他网站」's then
V047_OFF_ENV = "OG_V047_OFF"


def _v047_off() -> frozenset:
    words = {w.strip().lower() for w in os.environ.get(V047_OFF_ENV, "").split(",") if w.strip()}
    return frozenset(V047_KEYS) if "all" in words else frozenset(words & set(V047_KEYS))


# ---- v0.48: 主流登录网盘（抓取补强路线 P3）。凭据一律走既有凭据中心（cookie 文件 / login_meta），
# 不新建存储；临时转存→下载→立即删，不污染用户网盘。游客可下小文件的盘支持匿名直链。
_QUARK = _p(16, "quark", "夸克网盘", "夸", since=48, sleep=1.0, bulk=(10, 20, 0), login=True,
            net_host="pan.quark.cn", engine="quark_engine:QuarkEngine", colors=("#6681cc", "#293f7a"),
            domains=("quark.cn",), rules=(LinkRule(r"/s/(?P<id>[A-Za-z0-9_-]+)", "single", 0,
            ident_template="{id}", lower=False),), case_keys=True,
            naming=r"下载目录\quark\<分享标题>\<文件名>",
            links="夸克网盘分享链接（单文件、文件夹、提取码；游客小文件，登录大文件）", engine_text="自带")
_UC = _p(17, "uc", "UC网盘", "UC", since=48, sleep=1.0, bulk=(10, 20, 0), login=True,
         net_host="drive.uc.cn", engine="quark_engine:UcEngine", colors=("#e66419", "#4c3324"),
         domains=("uc.cn",), rules=(LinkRule(r"/s/(?P<id>[A-Za-z0-9_-]+)", "single", 0,
         ident_template="{id}", lower=False),), case_keys=True,
         naming=r"下载目录\uc\<分享标题>\<文件名>",
         links="UC 网盘分享链接（单文件、文件夹、提取码；视频原画）", engine_text="自带")
_BAIDU = _p(18, "baidu", "百度网盘", "度", since=48, sleep=1.0, bulk=(10, 20, 0), login=True,
            net_host="pan.baidu.com", engine="baidu_engine:BaiduEngine", colors=("#a463ee", "#5c13ae"),
            domains=("baidu.com",), rules=(
            LinkRule(r"/s/1(?P<id>[A-Za-z0-9_-]+)", "single", 0, ident_template="{id}", lower=False),
            LinkRule(r"/share/init", "single", 0, lower=False),), case_keys=True,
            naming=r"下载目录\baidu\<分享标题>\<文件名>",
            links="百度网盘分享链接（单文件、文件夹、提取码；需登录，转存即删）", engine_text="自带")
_PAN123 = _p(19, "pan123", "123云盘", "12", since=48, sleep=1.0, bulk=(10, 20, 0), login=True,
             net_host="www.123pan.com", engine="pan123_engine:Pan123Engine", colors=("#ad8597", "#4b0223"),
             domains=("123pan.com", "123pan.cn", "123684.com", "123865.com", "123912.com"),
             rules=(LinkRule(r"/(?:s|123pan)/(?P<id>[A-Za-z0-9]+-[A-Za-z0-9]+)(?:\.html)?", "single", 0,
             ident_template="{id}", lower=False),), case_keys=True,
             naming=r"下载目录\pan123\<分享标题>\<文件名>",
             links="123 云盘分享链接（单文件、文件夹、提取码；匿名列目录，登录取链）", engine_text="自带")
_ALIYUN = _p(20, "aliyun", "阿里云盘", "阿", since=48, sleep=1.0, bulk=(10, 20, 0), login=True,
             net_host="www.alipan.com", engine="aliyun_engine:AliyunEngine", colors=("#c2c1a3", "#343319"),
             domains=("alipan.com", "aliyundrive.com"),
             rules=(LinkRule(r"/s/(?P<id>[A-Za-z0-9_-]+)/folder/(?P<fid>[A-Za-z0-9_-]+)", "single", 0,
             ident_template="{id}", lower=False),
             LinkRule(r"/s/(?P<id>[A-Za-z0-9_-]+)", "single", 0, ident_template="{id}", lower=False)),
             case_keys=True,
             naming=r"下载目录\aliyun\<分享标题>\<文件名>",
             links="阿里云盘分享链接（单文件、文件夹、提取码；匿名列目录，登录取链）", engine_text="自带")
V048_KEYS: tuple[str, ...] = ("quark", "uc", "baidu", "pan123", "aliyun")
V048_ON: dict[str, bool] = {k: True for k in V048_KEYS}
# tests only: OG_V048_OFF=quark,baidu (or 'all') leaves those out; their links are 「其他网站」's then
V048_OFF_ENV = "OG_V048_OFF"


def _v048_off() -> frozenset:
    words = {w.strip().lower() for w in os.environ.get(V048_OFF_ENV, "").split(",") if w.strip()}
    return frozenset(V048_KEYS) if "all" in words else frozenset(words & set(V048_KEYS))


_CTFILE_DOMAINS: tuple[str, ...] = (
    "ctfile.com", "ctfile.net", "ctdisk.com", "474b.com", "306t.com", "590m.com",
    "089u.com", "n802.com", "pipipan.com", "t00y.com", "d00.cc", "tc5.us", "bego.cc", "400gb.com",
)
_CTFILE = _p(
    21, "ctfile", "城通网盘", "城", since=56, sleep=1.0, bulk=(10, 20, 0), login=False,
    net_host="webapi.ctfile.com", engine="ctfile_engine:CtFileEngine", colors=("#69ff50", "#002828"),
    domains=_CTFILE_DOMAINS,
    rules=(
        LinkRule(r"/(?:f|fs|file)/(?P<id>[A-Za-z0-9_-]+)", "single", 0, ident_template="{id}", lower=False),
        LinkRule(r"/(?:d|dir)/(?P<id>[A-Za-z0-9_-]+)", "collection", 0, ident_template="{id}", lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\ctfile\<分享标题>\<文件名>",
    links="城通网盘公开分享链接（免登录免费通道，支持单文件、文件夹与访问密码）",
    engine_text="自带",
)
_XUNLEI = _p(
    22, "xunlei", "迅雷云盘", "迅", since=63, sleep=1.0, bulk=(10, 20, 0), login=False,
    net_host="pan.xunlei.com", engine="xunlei_engine:XunleiEngine", colors=("#eab308", "#0f002d"),
    domains=("pan.xunlei.com", "pan.xlpan.com", "xlpan.com"),
    rules=(
        LinkRule(r"/(?:s|share)/(?P<id>[A-Za-z0-9_-]+)", "single", 0, ident_template="{id}", lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\xunlei\<分享标题>\<文件名>",
    links="迅雷云盘分享链接（免登录列目录与直链探测；大文件/限流页支持工坊浏览器接管）",
    engine_text="自带",
)
_CLOUD189 = _p(
    23, "cloud189", "天翼云盘", "翼", since=64, sleep=1.0, bulk=(10, 20, 0), login=False,
    net_host="cloud.189.cn", engine="cloud189_engine:Cloud189Engine", colors=("#98b8c0", "#707098"),
    hosts=("cloud.189.cn", "h5.cloud.189.cn"),
    domains=("cloud.189.cn",),
    rules=(
        LinkRule(r"/t/(?P<id>[A-Za-z0-9]+)", "single", 0, ident_template="{id}", lower=False),
        LinkRule(r"/web/share", "single", 0, lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\cloud189\<分享标题>\<文件名>",
    links="天翼云盘公开分享链接（免登录列目录、单文件/文件夹与提取码）",
    engine_text="自带",
)
_CLOUD139 = _p(
    24, "cloud139", "移动云盘", "移", since=64, sleep=1.0, bulk=(10, 20, 0), login=False,
    net_host="yun.139.com", engine="cloud139_engine:Cloud139Engine", colors=("#009860", "#002800"),
    hosts=("caiyun.139.com", "yun.139.com", "mcloud.139.com"),
    domains=("caiyun.139.com", "yun.139.com", "mcloud.139.com"),
    rules=(
        LinkRule(r"/(?:w|m)/i/(?P<id>[A-Za-z0-9_-]+)", "single", 0, ident_template="{id}", lower=False),
        LinkRule(r"/(?:w|m)/i", "single", 0, lower=False),
        LinkRule(r"/shareweb", "single", 0, lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\cloud139\<分享标题>\<文件名>",
    links="中国移动云盘 / 和彩云公开分享链接（单文件、文件夹与提取码）",
    engine_text="自带",
)
_PIKPAK = _p(
    25, "pikpak", "PikPak", "PP", since=64, sleep=1.0, bulk=(10, 20, 0), login=False,
    net_host="mypikpak.com", engine="pikpak_engine:PikPakEngine", colors=("#f810a0", "#c000e8"),
    domains=("mypikpak.com", "mypikpak.net", "pikpak.me"),
    rules=(
        LinkRule(r"/s/(?P<id>[A-Za-z0-9_-]+)/(?P<fid>[A-Za-z0-9_-]+)", "single", 0, ident_template="{id}", lower=False),
        LinkRule(r"/s/(?P<id>[A-Za-z0-9_-]+)", "single", 0, ident_template="{id}", lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\pikpak\<分享标题>\<文件名>",
    links="PikPak 网盘分享链接（单文件、目录树、子目录定位与直链提取）",
    engine_text="自带",
)
_GOFILE = _p(
    26, "gofile", "Gofile", "Gf", since=64, sleep=1.0, bulk=(10, 20, 0), login=False,
    net_host="gofile.io", engine="gofile_engine:GofileEngine", colors=("#c8f0c0", "#687858"),
    domains=("gofile.io",),
    rules=(
        LinkRule(r"/d/(?P<id>[A-Za-z0-9]+)", "single", 0, ident_template="{id}", lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\gofile\<分享标题>\<文件名>",
    links="Gofile 公开分享链接（免登录递归列目录、支持提取密码与多线程直下）",
    engine_text="自带",
)
_PIXELDRAIN = _p(
    27, "pixeldrain", "Pixeldrain", "Pd", since=64, sleep=1.0, bulk=(10, 20, 0), login=False,
    net_host="pixeldrain.com", engine="pixeldrain_engine:PixeldrainEngine", colors=("#d0f8f8", "#480050"),
    domains=("pixeldrain.com",),
    rules=(
        LinkRule(r"/(?:u|d)/(?P<id>[A-Za-z0-9_-]+)", "single", 0, ident_template="{id}", lower=False),
        LinkRule(r"/l/(?P<id>[A-Za-z0-9_-]+)", "collection", 0, ident_template="{id}", lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\pixeldrain\<分享标题>\<文件名>",
    links="Pixeldrain 公开单文件 / 合集分享链接（高速直链与失效自动探测）",
    engine_text="自带",
)
_MEDIAFIRE = _p(
    28, "mediafire", "MediaFire", "MF", since=64, sleep=1.0, bulk=(10, 20, 0), login=False,
    net_host="www.mediafire.com", engine="mediafire_engine:MediaFireEngine", colors=("#9898a0", "#706068"),
    domains=("mediafire.com", "mfi.re"),
    rules=(
        LinkRule(r"/(?:file|file_premium|download|view)/(?P<id>[A-Za-z0-9]+)(?:/.*)?", "single", 0, ident_template="{id}", lower=False),
        LinkRule(r"/folder/(?P<id>[A-Za-z0-9]+)(?:/.*)?", "collection", 0, ident_template="{id}", lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\mediafire\<分享标题>\<文件名>",
    links="MediaFire 公开文件 / 文件夹分享链接（免登录直链与目录树抓取）",
    engine_text="自带",
)
_GDRIVE = _p(
    29, "gdrive", "Google Drive", "GD", since=64, sleep=1.0, bulk=(10, 20, 0), login=False,
    net_host="drive.google.com", engine="gdrive_engine:GDriveEngine", colors=("#98a000", "#786850"),
    hosts=("drive.google.com", "drive.usercontent.google.com"),
    domains=("drive.google.com", "drive.usercontent.google.com"),
    rules=(
        LinkRule(r"/file/d/(?P<id>[A-Za-z0-9_-]+)(?:/.*)?", "single", 0, ident_template="{id}", lower=False),
        LinkRule(r"/drive/(?:u/\d+/)?folders/(?P<id>[A-Za-z0-9_-]+)", "collection", 0, ident_template="{id}", lower=False),
        LinkRule(r"/(?:open|uc)", "single", 0, lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\gdrive\<分享标题>\<文件名>",
    links="Google Drive 公开分享文件 / 文件夹（支持大文件确认直链）",
    engine_text="自带",
)
_KUAISHOU = _p(
    30, "kuaishou", "快手", "快", since=64, sleep=1.0, bulk=(8, 16, 0), login=False,
    net_host="www.kuaishou.com", engine="kuaishou_engine:KuaishouEngine", colors=("#f8d098", "#803000"),
    domains=("kuaishou.com", "gifshow.com", "chenzhongtech.com"),
    short_hosts=("v.kuaishou.com", "kuaishou.onelink.me"),
    rules=(
        LinkRule(r"/short-video/(?P<id>[A-Za-z0-9_-]+)", "single", 0, ident_template="{id}", lower=False),
        LinkRule(r"/fw/photo/(?P<id>[A-Za-z0-9_-]+)", "single", 0, ident_template="{id}", lower=False),
        LinkRule(r"/profile/(?P<id>[A-Za-z0-9_-]+)", "profile", 0, ident_template="{id}", lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\kuaishou\<作者>\<文件名>",
    links="快手短视频、图集及短链（v.kuaishou.com 免水印直采）",
    engine_text="自带",
)
_ZHIHU = _p(
    31, "zhihu", "知乎", "知", since=64, sleep=1.0, bulk=(6, 12, 0), login=False,
    net_host="www.zhihu.com", engine="zhihu_engine:ZhihuEngine", colors=("#708888", "#687070"),
    hosts=("zhihu.com", "zhuanlan.zhihu.com"),
    domains=("zhihu.com",),
    rules=(
        LinkRule(r"/p/(?P<id>\d+)", "single", 0, host=r"(?:www\.)?zhuanlan\.zhihu\.com", ident_template="p-{id}", lower=False),
        LinkRule(r"/question/\d+/answer/(?P<id>\d+)", "single", 0, ident_template="a-{id}", lower=False),
        LinkRule(r"/zvideo/(?P<id>\d+)", "single", 0, ident_template="v-{id}", lower=False),
        LinkRule(r"/pin/(?P<id>\d+)", "single", 0, ident_template="pin-{id}", lower=False),
        LinkRule(r"/people/(?P<id>[A-Za-z0-9_-]+)(?:/.*)?", "profile", 0, ident_template="{id}", lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\zhihu\<作者>\<文件名>",
    links="知乎专栏文章、高赞回答原图、ZVideo 视频与正文文案保存",
    engine_text="自带",
)
_WECHAT = _p(
    32, "wechat", "微信公众号", "公", since=64, sleep=1.0, bulk=(8, 16, 0), login=False,
    net_host="mp.weixin.qq.com", engine="wechat_engine:WechatEngine", colors=("#809868", "#900050"),
    hosts=("mp.weixin.qq.com",),
    domains=("mp.weixin.qq.com",),
    rules=(
        LinkRule(r"/s/(?P<id>[A-Za-z0-9_-]+)", "single", 0, ident_template="{id}", lower=False),
        LinkRule(r"/s", "single", 0, lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\wechat\<公众号>\<文件名>",
    links="微信公众号文章高清原图、语音、嵌入视频与文章全文归档",
    engine_text="自带",
)
_TELEGRAM = _p(
    33, "telegram", "Telegram", "TG", since=64, sleep=1.0, bulk=(8, 16, 0), login=False,
    net_host="t.me", engine="telegram_engine:TelegramEngine", colors=("#b88070", "#986858"),
    hosts=("t.me", "telegram.me"),
    domains=("t.me", "telegram.me"),
    rules=(
        LinkRule(r"/s/(?P<ch>[A-Za-z0-9_]+)/(?P<msg>\d+)", "single", 0, url_template="https://t.me/s/{ch}/{msg}", ident_template="{ch}/{msg}", lower=True),
        LinkRule(r"/s/(?P<ch>[A-Za-z0-9_]+)", "profile", 0, url_template="https://t.me/s/{ch}", ident_template="{ch}", lower=True),
        LinkRule(r"/(?P<ch>[A-Za-z0-9_]{4,})/(?P<msg>\d+)", "single", 0, url_template="https://t.me/s/{ch}/{msg}", ident_template="{ch}/{msg}", lower=True),
    ),
    naming=r"下载目录\telegram\<频道名>\<文件名>",
    links="Telegram 公开频道帖图集、视频与频道正文直采（免登录预览流）",
    engine_text="自带",
)
_GITHUB = _p(
    34, "github", "GitHub", "GH", since=64, sleep=1.0, bulk=(8, 16, 0), login=False,
    net_host="github.com", engine="github_engine:GitHubEngine", colors=("#c0a898", "#180808"),
    hosts=("github.com",),
    domains=("github.com", "githubusercontent.com"),
    rules=(
        LinkRule(r"/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)/releases(?:/tag/(?P<tag>[^/]+)|/latest)?", "collection", 0, ident_template="{owner}/{repo}", lower=False),
        LinkRule(r"/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)/archive/.*", "single", 0, ident_template="{owner}/{repo}", lower=False),
        LinkRule(r"/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)", "collection", 0, ident_template="{owner}/{repo}", lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\github\<仓库>\<文件名>",
    links="GitHub Releases 发行版安装包（自动按系统架构筛选）与源码压缩包",
    engine_text="自带",
)
_PIXIV = _p(
    35, "pixiv", "Pixiv", "Px", since=64, sleep=1.5, bulk=(12, 24, 0), login=False,
    kernel="gallery-dl", gdl_modules=("pixiv",),
    net_host="www.pixiv.net", engine="pixiv_engine:PixivEngine", colors=("#888070", "#500800"),
    hosts=("pixiv.net",),
    domains=("pixiv.net",),
    short_hosts=("pixiv.me",),
    rules=(
        LinkRule(r"/(?:[a-z]{2}/)?artworks/(?P<id>\d+)", "single", 0, ident_template="{id}", lower=False),
        LinkRule(r"/(?:[a-z]{2}/)?users/(?P<id>\d+)(?:/.*)?", "profile", 0, ident_template="{id}", lower=False),
    ),
    case_keys=True,
    naming=r"下载目录\pixiv\<画师名>\<文件名>",
    links="Pixiv 插画作品（单图/多P/动图 ugoira）与画师主页作品（可选 Cookie）",
    engine_text="gallery-dl（pixiv）",
)

_V048 = (_QUARK, _UC, _BAIDU, _PAN123, _ALIYUN)
EXTRA_NETDISK_KEYS: tuple[str, ...] = (
    "ctfile", "xunlei", "cloud189", "cloud139", "pikpak", "gofile", "pixeldrain", "mediafire", "gdrive",
)
EXTRA_CONTENT_KEYS: tuple[str, ...] = (
    "kuaishou", "zhihu", "wechat", "telegram", "github", "pixiv",
)
_AFTER_BT = ((_BLUESKY,) if BLUESKY_BUILTIN else ()) + tuple(
    p for p in _V018 if V018_ON.get(p.key) is True and p.key not in _v018_off()) + tuple(
    p for p in (_LANZOU,) if V047_ON.get(p.key) is True and p.key not in _v047_off()) + tuple(
    p for p in _V048 if V048_ON.get(p.key) is True and p.key not in _v048_off()) + (
    _CTFILE, _XUNLEI, _CLOUD189, _CLOUD139, _PIKPAK, _GOFILE, _PIXELDRAIN, _MEDIAFIRE, _GDRIVE,
    _KUAISHOU, _ZHIHU, _WECHAT, _TELEGRAM, _GITHUB, _PIXIV, _SITES
)

REGISTRY: tuple[PlatformInfo, ...] = _V016 + tuple(replace(p, order=len(_V016) + i) for i, p in enumerate(_AFTER_BT))
_BY_KEY: dict[str, PlatformInfo] = {p.key: p for p in REGISTRY}
NEW_IN_V017: tuple[str, ...] = tuple(p.key for p in REGISTRY if p.since == 17)
NEW_IN_V018: tuple[str, ...] = tuple(p.key for p in REGISTRY if p.since == 18)
# every platform added since v0.17, in registry order (sites last)
ADDED: tuple[str, ...] = tuple(p.key for p in REGISTRY if p.since >= 17)
UNKNOWN_LABEL = "未知"


def new_in(minor: int) -> tuple[str, ...]:
    """The keys the registry added in version 0.<minor>, in registry order (``new_in(17)`` = ``NEW_IN_V017``)."""
    return tuple(p.key for p in REGISTRY if p.since == minor)


def builtin(key) -> bool:
    """``key`` is a platform of this run's registry: the 10 of v0.16 and 其他网站 always, Bluesky and the platforms of
    v0.18 while their switches are on.  Only then does ``models.Platform(key)`` exist."""
    return isinstance(key, str) and key in _BY_KEY


def info(key: str) -> PlatformInfo:
    """The registry entry of ``key``; KeyError for a key that is no platform (``is_known`` first when unsure)."""
    return _BY_KEY[str(key)]


def disabled_platform_label(key: str) -> str:
    """The public name of an optional platform absent from this build's registry."""
    if key in _BY_KEY:
        return ""
    for descriptor in (_BLUESKY, *_V018):
        if descriptor.key == key:
            return descriptor.label
    return ""


def is_known(key) -> bool:
    return isinstance(key, str) and key in _BY_KEY


def label(key) -> str:
    """The UI name of ``key``: 「未知」 for 'unknown' and '', the key itself for anything else unknown."""
    p = _BY_KEY.get(key) if isinstance(key, str) else None
    if p is not None:
        return p.label
    return UNKNOWN_LABEL if key in ("unknown", "", None) else str(key)


def short(key) -> str:
    """The two-letter badge of ``key`` ('?' for an unknown key)."""
    p = _BY_KEY.get(key) if isinstance(key, str) else None
    return p.short if p is not None else "?"


def kernel_of(key) -> str:
    """``'gallery-dl'`` / ``'yt-dlp'`` / ``'own'`` (also for an unknown key: no shared kernel to update)."""
    p = _BY_KEY.get(key) if isinstance(key, str) else None
    return p.kernel if p is not None else "own"


def keys(*, web: Optional[bool] = None, login: Optional[bool] = None, long: Optional[bool] = None,
         library: Optional[bool] = None, probe: Optional[bool] = None, short_profiles: Optional[bool] = None,
         ascii_links: Optional[bool] = None, case_keys: Optional[bool] = None, eta: Optional[bool] = None,
         auto_update: Optional[bool] = None) -> tuple[str, ...]:
    """The platform keys in registry order whose capabilities equal the given ones (None = either; v0.18: also the
    yes / no fields of contract C1, e.g. ``keys(eta=True)``)."""
    want = {"web": web, "login": login, "long": long, "library": library, "probe": probe,
            "short_profiles": short_profiles, "ascii_links": ascii_links, "case_keys": case_keys, "eta": eta,
            "auto_update": auto_update}
    want = {k: v for k, v in want.items() if v is not None}
    return tuple(p.key for p in REGISTRY if all(getattr(p, k) == bool(v) for k, v in want.items()))


def ordered(platforms: Iterable) -> tuple[str, ...]:
    """The registry keys among ``platforms``, in registry order (unknown keys dropped)."""
    have = {p for p in platforms if isinstance(p, str)}
    return tuple(p.key for p in REGISTRY if p.key in have)


# ---------------------------------------------------------------- v0.17: whose extractor, whose host
_OWNER_FIELDS = {"gallery-dl": "gdl_modules", "yt-dlp": "ytdl_modules"}


def owners(kernel: str) -> dict[str, str]:
    """Extractor module name -> platform key for ``kernel`` ('gallery-dl' / 'yt-dlp', also spelled with '_'): the
    modules of that kernel that belong to a built-in platform ('own' has none).  A name the bundled version does not
    have is listed too: a later version that adds the module finds it owned.  ValueError for anything else, so a
    misspelt kernel never looks like "nothing is owned"."""
    k = str(kernel or "").strip().lower().replace("_", "-")
    if k not in KERNELS:
        raise ValueError(f"unknown kernel {kernel!r}")
    field = _OWNER_FIELDS.get(k)
    return {m: p.key for p in REGISTRY for m in getattr(p, field)} if field else {}


def host_owner(host) -> str:
    """The key of the platform ``host`` belongs to by the descriptors (``hosts`` / ``short_hosts``: that very name;
    ``domains``: the name or a sub-domain of it; a leading ``www.`` does not count), '' for every other host."""
    h = str(host or "").strip().strip(".").lower()
    if h.startswith("www."):
        h = h[4:]
    if not h:
        return ""
    for p in REGISTRY:
        if h in p.hosts or h in p.short_hosts or any(h == d or h.endswith("." + d) for d in p.domains):
            return p.key
    return ""


# ---------------------------------------------------------------- 「我使用的平台」
def _platform_of(item) -> str:
    """The platform of a task / subscription / tasks.json entry / bare key ('' when it has none)."""
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping):
        spec = item.get("spec")
        if isinstance(spec, Mapping):
            return str(spec.get("platform") or "")
        return str(item.get("platform") or "")
    spec = getattr(item, "spec", None)
    if spec is not None and getattr(spec, "platform", None):
        return str(spec.platform)
    return str(getattr(item, "platform", "") or "")


def _file_has_data(path) -> bool:
    try:
        return os.path.getsize(path) > 0          # (a stat only: the file is never opened)
    except (OSError, TypeError, ValueError):
        return False


def used_platforms(*, tasks: Iterable = (), subscriptions: Iterable = (), library_counts: Optional[Mapping] = None,
                   login_files=None) -> frozenset:
    """The platforms in use: one of ``tasks`` / ``subscriptions`` is of it (TaskState / tasks.json dicts /
    Subscription objects / bare keys), ``library_counts`` (platform -> number of downloaded files) counts more than 0,
    or it has a login file with data.  ``login_files``: None (not looked at), the folder of the login helper's files
    (``settings.cookies_dir()``: ``<platform>.txt``) or a mapping platform -> file path.  Only known platforms."""
    used = set()
    for group in (tasks, subscriptions):
        for item in group or ():
            p = _platform_of(item)
            if p in _BY_KEY:
                used.add(p)
    for p, n in (library_counts or {}).items():
        try:
            if p in _BY_KEY and int(n) > 0:
                used.add(p)
        except (TypeError, ValueError):
            continue
    if isinstance(login_files, Mapping):
        used.update(p for p, f in login_files.items() if p in _BY_KEY and _file_has_data(f))
    elif login_files is not None:
        folder = os.fspath(login_files)
        used.update(p for p in keys(login=True) if _file_has_data(os.path.join(folder, f"{p}.txt")))
    return frozenset(used)


def my_choice(settings) -> object:
    """The ``my_platforms`` setting of ``settings`` (a Settings object or its dict): 'auto' or a tuple of keys."""
    v = settings.get("my_platforms", "auto") if isinstance(settings, Mapping) else \
        getattr(settings, "my_platforms", "auto")
    if isinstance(v, (list, tuple)):
        return ordered(v)
    return "auto"


def visible(settings, used: Iterable, *, always: Iterable = ()) -> tuple[str, ...]:
    """The platforms a platform list shows, in registry order: ``used`` (``used_platforms``) when ``my_platforms``
    is 'auto', else the platforms ticked there; plus ``always`` (platforms with tasks, a login problem, a cooldown /
    pause / rest: never hidden).  Nothing at all (a new install) shows every platform."""
    choice = my_choice(settings)
    base = set(used) if choice == "auto" else set(choice)
    shown = ordered(base | set(always))
    return shown or tuple(p.key for p in REGISTRY)
