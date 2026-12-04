"""Detect platform and link kind (profile / single / collection) from a URL.

``extract_urls`` pulls links out of pasted share text such as
"7.94 复制打开抖音，看看【xxx的作品】... https://v.douyin.com/AbCdE/ ..."

v0.11: a profile link that points at a sub-list OmniGrab does not download (喜欢 / 收藏 / 转发 / 动态 …) is
still a PROFILE route, but ``Route.tab`` names that list; :func:`unsupported_tab` returns the same name.

v0.12 (contract C1): :meth:`Route.key` is the identity of a link (subscriptions, the scheduler's duplicate check,
the library's ``new_src``).  A B站 list (合集 / 列表 / 收藏夹) keeps the UP主's mid as ``ident`` (subscription names
and task file names stay) and adds its typed list id (``Route.list_id``) to the key, so two lists of one UP主 are
two subscriptions; every other link has the key ``subscriptions.sub_key`` gave in v0.11.

v0.13 (contract C1, the link table: tests/test_route_table_v013.py):
* more links are refused by name (``Route.tab``): X 精选 / 文章 / 超级关注, Threads 转发 / 回复, TikTok 直播, 微博
  搜索 (s.weibo.com) / 收藏 / 赞, 抖音 user/self (我的主页), B站 图文收藏夹 (favlist?fid=opus) / 直播 (live.…), 小红书
  专辑 (/board/…).  They keep the kind, ident and key they had in v0.12 (a stored subscription keeps its identity);
  ``tab`` is no longer only on PROFILE routes.
* B站: the 动态 page (space/<mid>/dynamic) and the 图文 page (space/<mid>/upload/opus) are the UP主's PROFILE again
  (key ``bilibili:profile:<mid>``); ``Route.section`` tells them apart from the works page.  m.bilibili.com/space/<mid>
  is that PROFILE and m.bilibili.com/opus|dynamic/<id> one SINGLE 图文; their ``Route.url`` is the www / space link
  (m.bilibili.com/space and /dynamic were unknown links before, keyed by their text).

v0.14 (contract C1, the link table: tests/test_route_table_v014.py; every other link routes as in v0.13,
tests/test_v014_pins.py):
* magnet links (``classify`` looks at them before it adds https://): platform bt, kind SINGLE, ``ident`` the torrent's
  ident (core/torrent_meta.py: the v1 info-hash in 40 lower-case hex, base32 converted, else ``m`` + the v2 SHA-256
  hex), key ``bt:single:<ident>`` whatever the trackers / dn / spelling.  Without a valid hash: kind UNKNOWN, ``tab``
  「无效的磁力链接」.  ``extract_urls`` finds them with their own pattern: up to the next white space, 【】（） inside
  ``dn`` included (a trailing bracket only when it is unbalanced; never trailing punctuation, nor words glued to a
  hash that ends the link).
* YouTube (``_youtube``): videos (watch?v= also with &list=, youtu.be, /shorts/, /live/<id>, /embed/, nocookie, m.,
  music., kids) are SINGLE with ``Route.url`` https://www.youtube.com/watch?v=<id> (no list / si / t); channels
  (@handle, /channel/UC…, /c/, /user/, a bare /name, YouTube Music channels) are PROFILE with ``Route.section`` ''
  (the whole channel: videos, Shorts, live replays) / videos / shorts / streams and ``Route.url`` the www link of that
  page; playlists (PL / OLAK5uy_ / UU …, embed/videoseries, watch?list= without v, YouTube Music playlists and
  albums) are COLLECTION.  Refused by name (``Route.tab``): channel tabs (community / posts / live / playlists /
  releases / podcasts / ...), posts, clips, hashtags, search, home / feeds, mixes (RD…), Watch later and likes
  (WL / LL / LM).  YouTube keys keep the case of video, channel and list ids; an @handle (percent-decoded), c/ and
  user/ names are lower-cased - ``ident`` already has the key's spelling; ``section`` is never part of the key.
* ``extract_urls`` also finds youtu.be/… and music.youtube.com/… written without https://.

v0.17 (contract C4; tests/test_contracts_v017_k1_router.py):
* ``extract_urls`` where links end (what a clean single link gives is unchanged):
  1. two links pasted without a gap are two links: a space goes in front of every ``http(s)://`` / ``magnet:?`` that
     follows a character a link could hold, other than ``=`` and ``:`` (``_GLUE_RE``) - so ``?url=https://…``,
     ``?q=`` / ``?redirectPath=`` and a magnet's ``&tr=http://…`` stay whole, while
     ``web.archive.org/web/2024/https://…`` becomes two links;
  2. a link with a scheme (and a bare youtu.be / music.youtube.com one) also ends at ；：…「」『』《》“”‘’〈〉｜, at a
     zero-width character (U+200B - U+200D, U+2060, U+FEFF) and at an emoji; a Chinese character does not end it;
  3. after that the punctuation at its end goes (``_trim_link``): ``. , ; )`` as before, now also ``| ! ?`` and a
     closing ``] } ） 】 」 』 》`` that has no opening one inside the link (the pairs of ``_trim_magnet``);
  4. the link of a bare ``host.com/path`` line ends where the same link with https:// would (2 and 3; it used to run
     to the end of the line) and before a magnet link glued to it; a link of which only its scheme is left
     (``https://``) is no link.
  Magnet links keep their own rule.  A link ``extract_urls`` returns is found again, alone and unchanged, when it is
  read as text itself (the input box and the bulk import read their own lines again); only a link whose query holds
  a whole magnet link still gives both, as before.
* ``safe_classify``: ``classify`` that answers an UNKNOWN route where ``classify`` raises (``http://[x``: urlparse
  refuses a malformed IPv6 host).  ``classify`` itself still raises.
* ``LinkRule`` / ``_by_rules``: a platform added by a descriptor (core/platforms.py) is routed by its rules, looked at
  only when none of the 10 platforms above took the link - right before UNKNOWN.  Today: Bluesky
  (bsky.app/profile/<handle> is PROFILE with a lower-case ident, …/post/<rkey> SINGLE; likes / feeds / lists / follows
  / followers / search / hashtags / saved are refused by name; ``Route.url`` of the downloaded ones is the bsky.app
  link).  Without that entry (``platforms.BLUESKY_BUILTIN`` off) bsky.app is an unknown link.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from urllib.parse import parse_qs, unquote, urlparse

from cozone.core import platforms as _registry
from cozone.core.models import LinkKind, Platform
from cozone.core.platforms import LinkRule  # noqa: F401  (the rule type lives with the descriptors)
from cozone.core.torrent_meta import is_magnet, parse_magnet

# v0.17: a link also ends at these (full-width punctuation that is never part of a link, zero-width characters) and
# at an emoji
_LINK_STOPS = "；：…「」『』《》“”‘’〈〉｜\u200b\u200c\u200d\u2060\ufeff"
_EMOJI = "\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF"
_LINK_CHARS = "[^\\s<>\"'，。！？、【】（）" + _LINK_STOPS + _EMOJI + "]"
URL_RE = re.compile(r"https?://" + _LINK_CHARS + "+", re.I)
# v0.14: a magnet link runs to the next white space (dn may hold 【】（） unencoded)
MAGNET_RE = re.compile(r"(?<![0-9A-Za-z])magnet:\?[^\s<>\"]+", re.I)
_MAGNET_HASH = re.compile(r"(?:^|[?&])xt(?:\.\d+)?=urn:bt(?:ih|mh):", re.I)
_MAGNET_LAST_XT = re.compile(r"[?&]xt(?:\.\d+)?=urn:bt(?:ih:(?:[0-9a-f]{40}|[a-z2-7]{32})|mh:1220[0-9a-f]{64})"
                             r"(?![0-9a-z])", re.I)
_MAGNET_TRAIL = ".,;:!?。，；：！？、…'\"“”‘’"
_CLOSERS = {")": "(", "]": "[", "}": "{", "）": "（", "】": "【", "」": "「", "』": "『", "》": "《"}
# v0.14: youtu.be/… and music.youtube.com/… pasted without https://
YT_BARE_RE = re.compile(r"(?<![0-9A-Za-z_.@/:%-])(?:youtu\.be|music\.youtube\.com)/" + _LINK_CHARS + "+", re.I)
# v0.17: where a second link starts without a gap: http(s):// or magnet:? right after a character a link could hold
# (v0.16's link characters), other than '=' and ':'
_GLUE_RE = re.compile(r"(?<=[^\s<>\"'，。！？、【】（）=:])(?=https?://|magnet:\?)", re.I)
_LINK_TRAIL = ".,;)|!?"         # punctuation after a link: . , ; ) since v0.5, | ! ? since v0.17


@dataclass
class Route:
    url: str
    platform: Platform
    kind: LinkKind
    ident: str = ""   # username / user id / post id when known
    tab: str = ""     # Chinese name of a list that is not downloaded, e.g. 「喜欢」 ('' = nothing refused)
    # v0.12: the B站 list the link names inside the ident's space: "season:<id>" (合集), "series:<id>" (列表),
    # "fav:<id>" (收藏夹), "list:<id>" (a 播放全部 page that does not say which); '' = none
    list_id: str = ""
    # v0.13: which page of a B站 UP主 a PROFILE link opened (never part of the key): "opus" = 图文
    # (space/<mid>/upload/opus; a one-off task downloads only the 图文), "dynamic" = 动态 (space/<mid>/dynamic;
    # downloaded like the works page); '' = the works page and every other link
    section: str = ""

    def key(self) -> str:
        """``<platform>:<kind>:<ident>`` (ident lower-cased) plus ``:<list_id>`` for a B站 list.  Without platform
        or ident: the URL, stripped, lower-cased, without a trailing slash."""
        k = self.legacy_key()
        return f"{k}:{self.list_id.lower()}" if self.list_id and self._has_ident() else k

    def legacy_key(self) -> str:
        """The key without the list id: what v0.11 stored (``subscriptions.sub_key``, the library's ``new_src``)
        for this link.  Differs from :meth:`key` only for a B站 list link with a list id (v0.12 migration).
        v0.14: a YouTube ident is used as it is (video / channel / list ids are case-sensitive; ``_youtube`` already
        lower-cased the names that are not)."""
        if self._has_ident():
            ident = self.ident if self.platform == Platform.YOUTUBE else self.ident.lower()
            return f"{self.platform.value}:{self.kind.value}:{ident}"
        return self.url.strip().rstrip("/").lower()

    def _has_ident(self) -> bool:
        return self.platform != Platform.UNKNOWN and bool(self.ident)


def _trim_magnet(s: str) -> str:
    """A magnet link found in text without the punctuation after it (a closing bracket only when unbalanced); when
    its last parameter is the hash, without the words glued to the hash (「…btih:<hash>，大家自取」)."""
    while s:
        c = s[-1]
        if c in _MAGNET_TRAIL or (c in _CLOSERS and s.count(c) > s.count(_CLOSERS[c])):
            s = s[:-1]
        else:
            break
    last = _MAGNET_LAST_XT.match(s, max(s.rfind("&"), s.find("?")))
    return s[:last.end()] if last else s


def _inside(pos: int, spans: list) -> bool:
    return any(a <= pos < b for a, b in spans)


def _trim_link(u: str) -> str:
    """A link found in text without the punctuation after it: ``. , ; ) | ! ?`` and a closing ``] } ） 】 」 』 》``
    that has no opening one inside the link."""
    while u:
        c = u[-1]
        if c in _LINK_TRAIL or (c in _CLOSERS and u.count(c) > u.count(_CLOSERS[c])):
            u = u[:-1]
        else:
            break
    return u


def extract_urls(text: str) -> list[str]:
    """The links in pasted text, in order: http(s) links, magnet links that name a btih / btmh hash (v0.14), and
    youtu.be/… / music.youtube.com/… without a scheme (v0.14); then bare ``host.com/path`` lines.  v0.17: links
    pasted without a gap are split, and a link ends as the module docstring says."""
    raw = text or ""
    text = _GLUE_RE.sub(" ", raw)
    found: list = []
    magnets: list = []
    for m in MAGNET_RE.finditer(text):
        u = _trim_magnet(m.group(0))
        magnets.append((m.start(), m.start() + len(u)))
        if _MAGNET_HASH.search(u[7:]):
            found.append((m.start(), u))
    urls: list = []
    for m in URL_RE.finditer(text):
        if not _inside(m.start(), magnets):         # (a tracker / web seed inside a magnet is no link of its own)
            urls.append((m.start(), m.end()))
            u = _trim_link(m.group(0))
            if len(u) > u.find("://") + 3:          # (v0.17: nothing but the scheme is left: no link)
                found.append((m.start(), u))
    for m in YT_BARE_RE.finditer(text):
        if not _inside(m.start(), magnets) and not _inside(m.start(), urls):
            found.append((m.start(), "https://" + _trim_link(m.group(0))))
    seen, out = set(), []
    for _pos, u in sorted(found, key=lambda f: f[0]):
        if u not in seen:
            seen.add(u)
            out.append(u)
    # Bare handles like "instagram.com/nasa" without scheme (v0.17: the link ends where one with a scheme would, and
    # before a magnet link glued to it)
    for line in raw.splitlines():
        line = line.strip()
        if line and "://" not in line and re.match(r"^(www\.|m\.)?[\w-]+\.(com|net|cn|tv)/\S+$", line):
            line = _GLUE_RE.split(line, 1)[0]
            cut = URL_RE.match("https://" + line)
            u = _trim_link(cut.group(0) if cut else "https://" + line)
            if u not in seen:
                seen.add(u)
                out.append(u)
    return out


IG_RESERVED = {"p", "reel", "reels", "tv", "stories", "explore", "accounts", "direct", "about", "legal", "developer"}
# 小红书: share short links (App 「复制链接」, xhslink.cn since 2026-10) and the site (rednote.com = overseas name)
XHS_SHORT_HOSTS = ("xhslink.com", "xhslink.cn", "xhsurl.com", "xhsurl.cn")
XHS_SITE_HOSTS = ("xiaohongshu.com", "rednote.com")
XHS_ID = re.compile(r"[0-9a-f]{24}")
X_RESERVED = {"i", "home", "explore", "search", "notifications", "messages", "settings", "compose", "hashtag", "intent", "share"}
# profile sub-lists OmniGrab does not download -> their Chinese name (Route.tab).  The default works pages
# (抖音 showTab=post, 小红书 tab=note, X /media, B站 /upload/video …) are not listed.  Instagram /saved/ and
# /tagged/ are left to the engine.
# (G1 refinement: TikTok likes / saved / stories are gallery-dl's spellings of the same lists; B站 bangumi /
# cinema are the UP's followed series -- the engines would otherwise download the whole profile for them)
# v0.13: X 精选 / 文章 / 超级关注, Threads 转发 / 回复 and TikTok 直播 used to download the whole account
TIKTOK_TABS = {"liked": "喜欢", "likes": "喜欢", "reposts": "转发", "collection": "收藏夹", "playlist": "合集",
               "saved": "收藏", "stories": "快拍", "live": "直播"}                          # /@user/<tab>
DOUYIN_TABS = {"like": "喜欢", "favorite_collection": "收藏"}                                  # ?showTab=
DOUYIN_SELF = "我的主页"            # douyin.com/user/self: the logged-in user's own page, no id in the link
XHS_TABS = {"fav": "收藏", "liked": "点赞"}                                                     # ?tab=
XHS_BOARD = "专辑"                                                                              # /board/<id>
X_TABS = {"likes": "喜欢", "highlights": "精选", "articles": "文章", "superfollows": "超级关注"}  # /<user>/<tab>
THREADS_TABS = {"reposts": "转发", "replies": "回复"}                                           # /@user/<tab>
WEIBO_SEARCH = "搜索"                                                                           # s.weibo.com
WEIBO_PAGE_TABS = {"fav": "收藏", "like": "赞"}                                  # weibo.com/u/page/<tab>/<uid>
WEIBO_FAV = "收藏"                                                                              # weibo.com/fav
# v0.13: 动态 (/dynamic) and 图文 (/upload/opus) are no tabs any more: Route.section
BILI_TABS = {"article": "专栏", "audio": "音频", "bangumi": "追番", "cinema": "追剧"}  # space.bilibili.com/<mid>/<tab>
BILI_UPLOAD_TABS = {"article": "专栏", "audio": "音频"}                               # …/<mid>/upload/<tab>
BILI_FAV_OPUS = "图文收藏夹"                                                     # space/<mid>/favlist?fid=opus
BILI_LIVE = "直播"                                                                              # live.bilibili.com
# v0.13: the www / space links a m.bilibili.com page is rewritten to (Route.url)
BILI_SPACE_URL = "https://space.bilibili.com/{mid}"
BILI_OPUS_URL = "https://www.bilibili.com/opus/{id}"
# v0.14: a magnet link without a valid btih / btmh hash
BAD_MAGNET = "无效的磁力链接"
# v0.14: YouTube (hosts after _host dropped "www.")
YT_HOSTS = ("youtube.com", "m.youtube.com", "music.youtube.com", "youtubekids.com", "youtube-nocookie.com")
YT_SHORT_HOST = "youtu.be"
YT_ID = re.compile(r"([0-9A-Za-z_-]{11})(?![0-9A-Za-z_-])")         # a video id at the start of a path part / v=
YT_LIST_ID = re.compile(r"[0-9A-Za-z_-]{2,80}")
YT_CHANNEL_ID = re.compile(r"[0-9A-Za-z_-]{2,80}")
YT_WATCH_URL = "https://www.youtube.com/watch?v={id}"
YT_LIST_URL = "https://www.youtube.com/playlist?list={id}"
YT_ROOT = "https://www.youtube.com/"
YT_SECTIONS = ("videos", "shorts", "streams")          # Route.section of a channel page that downloads only that tab
YT_HOME_TABS = ("featured", "home", "about")            # the channel itself (section '')
YT_PLAYLISTS = "播放列表页"
YT_TABS = {"community": "社区帖子", "posts": "社区帖子", "live": "直播", "playlists": YT_PLAYLISTS, "releases": "发行",
           "podcasts": "播客", "courses": "课程", "store": "商店", "membership": "会员专享", "join": "会员专享",
           "channels": "推荐的频道", "search": "搜索"}                      # /@handle/<tab> and the other channel links
YT_POST, YT_CLIP, YT_HASHTAG, YT_SEARCH, YT_HOME = "社区帖子", "剪辑", "话题", "搜索", "首页 / 动态"
YT_MIX = "自动合辑"                                                    # list=RD… (made for the viewer)
YT_PRIVATE_LISTS = {"WL": "稍后观看", "LL": "喜欢", "LM": "喜欢"}       # need a login, belong to the viewer
YT_HOME_PAGES = ("feed", "feeds", "trending", "explore", "gaming", "library")
# first path parts that are no channel name (yt-dlp's reserved names and a few more pages of the site)
YT_RESERVED = {"channel", "c", "user", "playlist", "watch", "w", "v", "embed", "e", "live", "watch_popup", "clip",
               "shorts", "movies", "results", "search", "shared", "hashtag", "trending", "explore", "feed", "feeds",
               "browse", "oembed", "get_video_info", "iframe_api", "s", "source", "storefront", "oops", "index",
               "account", "t", "about", "upload", "signin", "logout", "post", "redirect", "attribution_link",
               "premium", "gaming", "kids", "music", "yt", "ads", "creators", "howyoutubeworks", "intl", "new",
               "paid_memberships", "reporthistory", "library", "playlists", "login", "select_site", "watch_videos"}


def _host(u) -> str:
    h = (u.hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def _is(host: str, *domains: str) -> bool:
    """Exact host or a sub-domain of one of ``domains`` (dot boundary: ``evilweibo.com`` is not
    ``weibo.com``)."""
    return any(host == d or host.endswith("." + d) for d in domains)


def _qv(q: dict, name: str) -> str:
    """First value of query parameter ``name`` (name compared case-insensitively), lower-cased."""
    for k, v in q.items():
        if k.lower() == name and v:
            return v[0].strip().lower()
    return ""


def _path_tab(parts: list, i: int, table: dict) -> str:
    return table.get(parts[i].lower(), "") if len(parts) > i else ""


def _bili_space_tab(parts: list) -> str:
    if len(parts) > 1 and parts[1].lower() == "upload":
        return _path_tab(parts, 2, BILI_UPLOAD_TABS)
    return _path_tab(parts, 1, BILI_TABS)


def _bili_section(parts: list) -> str:
    """``Route.section`` of a space.bilibili.com/<mid>/… PROFILE link: "opus" (图文), "dynamic" (动态) or ''."""
    sub = parts[1].lower() if len(parts) > 1 else ""
    if sub == "dynamic":
        return "dynamic"
    if sub == "upload" and len(parts) > 2 and parts[2].lower() == "opus":
        return "opus"
    return ""


def _bili_mobile(parts: list) -> Route | None:
    """m.bilibili.com/space/<mid> (the UP主) and m.bilibili.com/opus|dynamic/<id> (one 图文), with the www / space
    link as ``Route.url``; None for every other mobile page (handled like the www one)."""
    if len(parts) < 2 or not parts[1].isdigit():
        return None
    if parts[0] == "space":
        return Route(BILI_SPACE_URL.format(mid=parts[1]), Platform.BILIBILI, LinkKind.PROFILE, parts[1])
    if parts[0] in ("opus", "dynamic"):
        return Route(BILI_OPUS_URL.format(id=parts[1]), Platform.BILIBILI, LinkKind.SINGLE, parts[1])
    return None


def _weibo_tab(host: str, parts: list) -> str:
    """微博 pages of other people's posts: s.weibo.com (搜索), weibo.com/fav and /u/page/fav/<uid> (收藏),
    /u/page/like/<uid> (赞).  Any other one-part path stays a 个性域名 profile."""
    if host == "s.weibo.com":
        return WEIBO_SEARCH
    low = [p.lower() for p in parts[:3]]
    if low[:1] == ["fav"]:
        return WEIBO_FAV
    if len(low) > 2 and low[:2] == ["u", "page"]:
        return WEIBO_PAGE_TABS.get(low[2], "")
    return ""


def _douyin_tab(user: str, q: dict) -> str:
    """The tab of a 抖音 user link: 喜欢 / 收藏 (``?showTab=``), else 「我的主页」 for user/self."""
    return DOUYIN_TABS.get(_qv(q, "showtab"), "") or (DOUYIN_SELF if user.lower() == "self" else "")


def _bili_space_list(parts: list, q: dict) -> str:
    """List id of a space.bilibili.com/<mid>/… collection link, read like ``BilibiliEngine.run`` reads it: a
    收藏夹 ``fid`` first, then ``lists/<sid>?type=`` (default season), then ``channel/<…>detail?sid=``.  Typed, so a
    合集 id and a 列表 id never meet; '' = the link names no list (all 收藏夹, the 合集 overview …)."""
    sub = parts[1] if len(parts) > 1 else ""
    if "fid" in q or sub == "favlist":
        fid = (q.get("fid") or [""])[0]
        return f"fav:{fid}" if fid else ""
    if sub == "lists" and len(parts) > 2:
        return ("series:" if (q.get("type") or ["season"])[0] == "series" else "season:") + parts[2]
    if sub == "channel" and len(parts) > 2 and "sid" in q:
        return ("series:" if parts[2].startswith("series") else "season:") + q["sid"][0]
    return ""


# medialist/play/<mid>?business=…&business_id=<id> (the older 播放全部 page): which list kind it names
BILI_BUSINESS_LISTS = {"space_series": "series", "space_collection": "season"}


def _bili_play_list(q: dict) -> str:
    """List id of a 播放全部 page (www.bilibili.com/list/<mid>?sid=<id>, medialist/play/<mid>?business_id=<id>).
    ``list/…?sid=`` does not say whether it is a 合集 or a 列表: "list:<id>"."""
    sid = (q.get("sid") or q.get("business_id") or [""])[0]
    if not sid:
        return ""
    return BILI_BUSINESS_LISTS.get((q.get("business") or [""])[0], "list") + ":" + sid


def _magnet(url: str) -> Route:
    """v0.14: a magnet link -> bt SINGLE by the torrent's ident; without a valid hash refused by name."""
    ident = parse_magnet(url).ident
    if ident:
        return Route(url, Platform.BT, LinkKind.SINGLE, ident)
    return Route(url, Platform.BT, LinkKind.UNKNOWN, tab=BAD_MAGNET)


def _yt_id(s: str) -> str:
    m = YT_ID.match(str(s or ""))
    return m.group(1) if m else ""


def _yt_unknown(url: str, tab: str = "") -> Route:
    return Route(url, Platform.YOUTUBE, LinkKind.UNKNOWN, tab=tab)


def _yt_single(vid: str) -> Route:
    return Route(YT_WATCH_URL.format(id=vid), Platform.YOUTUBE, LinkKind.SINGLE, vid)


def _yt_list(url: str, lid: str) -> Route:
    """A playlist ``list=<lid>``: COLLECTION by its id; a mix (RD…) and the viewer's own lists refused by name."""
    if lid in YT_PRIVATE_LISTS:
        return Route(url, Platform.YOUTUBE, LinkKind.COLLECTION, lid, YT_PRIVATE_LISTS[lid])
    if lid.startswith("RD"):
        return Route(url, Platform.YOUTUBE, LinkKind.COLLECTION, lid, YT_MIX)
    if not YT_LIST_ID.fullmatch(lid):
        return _yt_unknown(url)
    return Route(YT_LIST_URL.format(id=lid), Platform.YOUTUBE, LinkKind.COLLECTION, lid)


def _yt_channel(url: str, base: str, ident: str, rest: list) -> Route:
    """A channel page: ``base`` its path as the link spells it (@handle, channel/UC…, c/name, user/name, name),
    ``rest`` the parts after it.  A refused tab keeps the link; any other page is the channel's videos / shorts /
    streams tab (``section``) or the whole channel (the home / featured / about page, a tab without a rule)."""
    tab = rest[0].lower() if rest else ""
    if tab in YT_TABS:
        return Route(url, Platform.YOUTUBE, LinkKind.PROFILE, ident, YT_TABS[tab])
    section = tab if tab in YT_SECTIONS else ""
    return Route(YT_ROOT + base + (f"/{section}" if section else ""), Platform.YOUTUBE, LinkKind.PROFILE, ident,
                 section=section)


def _youtube(url: str, host: str, parts: list, q: dict) -> Route:
    """v0.14: a YouTube link (module docstring).  Ids are read with their case; ``Route.url`` is the www link."""
    first = parts[0].lower() if parts else ""
    v = (q.get("v") or [""])[0].strip()
    lid = (q.get("list") or [""])[0].strip()
    if host == YT_SHORT_HOST:
        vid = _yt_id(parts[0]) if parts else ""
        return _yt_single(vid) if vid else _yt_unknown(url)
    if first in ("watch", "watch_popup"):
        vid = _yt_id(v)
        if vid:
            return _yt_single(vid)                      # (also with &list=: the video only)
        return _yt_list(url, lid) if lid else _yt_unknown(url)
    if first in ("shorts", "live", "embed", "v", "e") and len(parts) > 1:
        sub = parts[1].lower()
        if first == "embed" and sub == "videoseries":
            return _yt_list(url, lid) if lid else _yt_unknown(url)
        if first == "embed" and sub == "live_stream":
            return _yt_unknown(url, YT_TABS["live"])
        vid = _yt_id(parts[1])
        return _yt_single(vid) if vid else _yt_unknown(url)
    if first == "playlist":
        return _yt_list(url, lid) if lid else _yt_unknown(url)
    head = unquote(parts[0]) if parts else ""
    if head.startswith("@"):
        if len(head) == 1:
            return _yt_unknown(url)
        return _yt_channel(url, parts[0], head.lower(), parts[1:])
    if first in ("channel", "browse") and len(parts) > 1 and YT_CHANNEL_ID.fullmatch(parts[1]):
        cid = parts[1]
        if first == "browse":                           # YouTube Music
            if cid.startswith("VL"):
                return _yt_list(url, cid[2:])
            if cid.startswith("MPREb_"):                # an album: yt-dlp finds its playlist
                return Route(f"https://music.youtube.com/browse/{cid}", Platform.YOUTUBE, LinkKind.COLLECTION, cid)
            if not cid.startswith("UC"):
                return _yt_unknown(url)
        return _yt_channel(url, f"channel/{cid}", cid, parts[2:])
    if first in ("c", "user") and len(parts) > 1:
        return _yt_channel(url, f"{first}/{parts[1]}", f"{first}/{unquote(parts[1]).lower()}", parts[2:])
    if first == "post":
        return _yt_unknown(url, YT_POST)
    if first == "clip":
        return _yt_unknown(url, YT_CLIP)
    if first == "hashtag":
        return _yt_unknown(url, YT_HASHTAG)
    if first in ("results", "search"):
        return _yt_unknown(url, YT_SEARCH)
    if not parts or first in YT_HOME_PAGES:
        return _yt_unknown(url, YT_HOME)
    if first in YT_RESERVED or not re.fullmatch(r"[\w-]{1,100}", head):
        return _yt_unknown(url)
    return _yt_channel(url, parts[0], head.lower(), parts[1:])      # a bare channel name


# v0.17: the platforms routed by the rules of their descriptor (core/platforms.py: ``rules``), in registry order
_RULED = tuple((Platform(p.key), p, tuple((r, re.compile(r.pattern), LinkKind(r.kind)) for r in p.rules))
               for p in _registry.REGISTRY if p.rules)


def _by_rules(url: str, host: str, parts: list, q: dict) -> Route | None:
    """v0.17: the route of a link on a host of a platform that is routed by rules (``_RULED``); None when ``host``
    belongs to none of them.  ``classify`` asks only once none of the 10 older platforms took the link.  The first
    rule whose pattern matches the whole path ('/' + ``parts`` joined by '/') wins; a page no rule names is that
    platform's UNKNOWN link.  (``q``, the parsed query, is there for rules to come: none reads it today.)"""
    for platform, p, rules in _RULED:
        if not (host in p.hosts or host in p.short_hosts or _is(host, *p.domains)):
            continue
        path = "/" + "/".join(parts)
        for rule, rx, kind in rules:
            m = rx.fullmatch(path)
            if m is None:
                continue
            ident = (m.group(rule.ident_group) or "") if rule.ident_group else ""
            new_url = rule.url_template.format(path, *(g or "" for g in m.groups())) if rule.url_template else url
            return Route(new_url, platform, kind, ident.lower() if rule.lower else ident, rule.tab)
        return Route(url, platform, LinkKind.UNKNOWN)
    return None


def safe_classify(url) -> Route:
    """v0.17: ``classify`` for text that may be no link at all: where ``classify`` raises - a link ``urlparse`` refuses
    (``http://[x``: a malformed IPv6 host), a value that is no text - the answer is an UNKNOWN route of that text.
    ``classify`` itself keeps raising (``task_state._url_key`` and its callers expect it)."""
    try:
        return classify(url)
    except (ValueError, TypeError, AttributeError):
        return Route(str(url or "").strip(), Platform.UNKNOWN, LinkKind.UNKNOWN)


def classify(url: str) -> Route:
    url = url.strip()
    if is_magnet(url):                      # v0.14: before https:// is added
        return _magnet(url)
    if "://" not in url:
        url = "https://" + url
    u = urlparse(url)
    host = _host(u)
    parts = [p for p in u.path.split("/") if p]
    q = parse_qs(u.query)

    # ---- Instagram
    if _is(host, "instagram.com"):
        if not parts:
            return Route(url, Platform.INSTAGRAM, LinkKind.UNKNOWN)
        if parts[0] == "share":
            # instagram.com/share/reel/<token>/ : the token is not a shortcode, follow the redirect
            return Route(url, Platform.INSTAGRAM, LinkKind.SHORT)
        if parts[0] in ("p", "reel", "reels", "tv") and len(parts) > 1:
            return Route(url, Platform.INSTAGRAM, LinkKind.SINGLE, parts[1])
        if parts[0] == "stories":
            if len(parts) > 1 and parts[1] == "highlights":
                return Route(url, Platform.INSTAGRAM, LinkKind.COLLECTION, parts[-1])
            return Route(url, Platform.INSTAGRAM, LinkKind.SINGLE if len(parts) > 2 else LinkKind.COLLECTION,
                         parts[1] if len(parts) > 1 else "")
        if len(parts) > 2 and parts[1] in ("p", "reel"):
            return Route(url, Platform.INSTAGRAM, LinkKind.SINGLE, parts[2])
        if parts[0] not in IG_RESERVED:
            return Route(url, Platform.INSTAGRAM, LinkKind.PROFILE, parts[0])
        return Route(url, Platform.INSTAGRAM, LinkKind.UNKNOWN)

    # ---- X / Twitter
    if host in ("x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com", "fxtwitter.com",
                "vxtwitter.com", "fixupx.com", "nitter.net"):
        if len(parts) >= 3 and parts[1] == "status":
            return Route(url, Platform.X, LinkKind.SINGLE, parts[2])
        if len(parts) >= 3 and parts[0] == "i" and parts[1] in ("status", "web"):
            return Route(url, Platform.X, LinkKind.SINGLE, parts[-1])
        if len(parts) >= 3 and parts[0] == "i" and parts[1] == "lists":
            return Route(url, Platform.X, LinkKind.COLLECTION, parts[2])
        if parts and parts[0].lower() not in X_RESERVED:
            return Route(url, Platform.X, LinkKind.PROFILE, parts[0], _path_tab(parts, 1, X_TABS))
        return Route(url, Platform.X, LinkKind.UNKNOWN)
    if host == "t.co":
        return Route(url, Platform.X, LinkKind.SHORT)

    # ---- Threads
    if _is(host, "threads.net", "threads.com"):
        if len(parts) >= 3 and parts[1] == "post":
            return Route(url, Platform.THREADS, LinkKind.SINGLE, parts[2])
        if len(parts) >= 2 and parts[0] == "t":
            return Route(url, Platform.THREADS, LinkKind.SINGLE, parts[1])
        if parts and parts[0].startswith("@"):
            return Route(url, Platform.THREADS, LinkKind.PROFILE, parts[0][1:], _path_tab(parts, 1, THREADS_TABS))
        return Route(url, Platform.THREADS, LinkKind.UNKNOWN)

    # ---- Weibo
    if _is(host, "weibo.com", "weibo.cn"):
        r = _weibo(url, host, parts, q)
        tab = _weibo_tab(host, parts)
        return replace(r, tab=tab) if tab else r
    if host == "t.cn":
        return Route(url, Platform.WEIBO, LinkKind.SHORT)

    # ---- Bilibili
    if host in ("b23.tv", "bili2233.cn"):
        return Route(url, Platform.BILIBILI, LinkKind.SHORT)
    if _is(host, "bilibili.com"):
        if host.startswith("live."):
            return Route(url, Platform.BILIBILI, LinkKind.UNKNOWN, tab=BILI_LIVE)
        if host == "m.bilibili.com":
            mobile = _bili_mobile(parts)
            if mobile is not None:
                return mobile
        if host.startswith("space."):
            mid = parts[0] if parts else ""
            if len(parts) > 1 and parts[1] in ("favlist", "channel", "lists") or "fid" in q:
                # ident stays the mid (subscription names, task file names); the list goes into the key
                lid = _bili_space_list(parts, q)
                return Route(url, Platform.BILIBILI, LinkKind.COLLECTION, mid,
                             BILI_FAV_OPUS if lid.lower() == "fav:opus" else "", list_id=lid)
            return Route(url, Platform.BILIBILI, LinkKind.PROFILE, mid, _bili_space_tab(parts),
                         section=_bili_section(parts))
        if parts and parts[0] == "video" and len(parts) > 1:
            return Route(url, Platform.BILIBILI, LinkKind.SINGLE, parts[1])
        if parts and parts[0] == "list":
            return Route(url, Platform.BILIBILI, LinkKind.COLLECTION, parts[-1], list_id=_bili_play_list(q))
        if parts and parts[0] == "medialist":
            return Route(url, Platform.BILIBILI, LinkKind.COLLECTION, parts[-1], list_id=_bili_play_list(q))
        if parts and parts[0] == "festival":
            return Route(url, Platform.BILIBILI, LinkKind.COLLECTION, parts[-1])
        if parts and parts[0] == "bangumi":
            return Route(url, Platform.BILIBILI, LinkKind.SINGLE, parts[-1])
        if parts and parts[0] == "opus" or host.startswith("t."):
            return Route(url, Platform.BILIBILI, LinkKind.SINGLE, parts[-1] if parts else "")
        return Route(url, Platform.BILIBILI, LinkKind.UNKNOWN)

    # ---- Douyin
    if host in ("v.douyin.com", "iesdouyin.com") and (host == "v.douyin.com" or not parts or parts[0] != "share"):
        return Route(url, Platform.DOUYIN, LinkKind.SHORT)
    if _is(host, "douyin.com", "iesdouyin.com"):
        if "modal_id" in q:
            return Route(url, Platform.DOUYIN, LinkKind.SINGLE, q["modal_id"][0])
        if "share" in parts:
            i = parts.index("share")
            rest = parts[i + 1:]
            if len(rest) >= 2 and rest[0] in ("video", "note", "slides"):
                return Route(url, Platform.DOUYIN, LinkKind.SINGLE, rest[1])
            if len(rest) >= 2 and rest[0] == "user":
                return Route(url, Platform.DOUYIN, LinkKind.PROFILE, rest[1], _douyin_tab(rest[1], q))
        if parts and parts[0] in ("video", "note", "slides") and len(parts) > 1:
            return Route(url, Platform.DOUYIN, LinkKind.SINGLE, parts[1])
        if parts and parts[0] == "user" and len(parts) > 1:
            return Route(url, Platform.DOUYIN, LinkKind.PROFILE, parts[1], _douyin_tab(parts[1], q))
        if parts and parts[0] == "collection" and len(parts) > 1:
            return Route(url, Platform.DOUYIN, LinkKind.COLLECTION, parts[1])
        return Route(url, Platform.DOUYIN, LinkKind.UNKNOWN)

    # ---- TikTok
    if host in ("vm.tiktok.com", "vt.tiktok.com") or (host == "tiktok.com" and parts and parts[0] == "t"):
        return Route(url, Platform.TIKTOK, LinkKind.SHORT)
    if _is(host, "tiktok.com"):
        if len(parts) >= 3 and parts[0].startswith("@") and parts[1] in ("video", "photo"):
            return Route(url, Platform.TIKTOK, LinkKind.SINGLE, parts[2])
        if parts and parts[0].startswith("@"):
            return Route(url, Platform.TIKTOK, LinkKind.PROFILE, parts[0][1:], _path_tab(parts, 1, TIKTOK_TABS))
        if len(parts) >= 2 and parts[0] in ("v", "video"):
            return Route(url, Platform.TIKTOK, LinkKind.SINGLE, parts[1].split(".")[0])
        return Route(url, Platform.TIKTOK, LinkKind.UNKNOWN)

    # ---- Xiaohongshu (小红书)
    if _is(host, *XHS_SHORT_HOSTS):
        return Route(url, Platform.XIAOHONGSHU, LinkKind.SHORT)
    if _is(host, *XHS_SITE_HOSTS):
        if len(parts) >= 2 and parts[0] == "explore" and XHS_ID.fullmatch(parts[1]):
            return Route(url, Platform.XIAOHONGSHU, LinkKind.SINGLE, parts[1])
        if len(parts) >= 3 and parts[0] == "discovery" and parts[1] == "item" and XHS_ID.fullmatch(parts[2]):
            return Route(url, Platform.XIAOHONGSHU, LinkKind.SINGLE, parts[2])
        if len(parts) >= 3 and parts[0] == "user" and parts[1] == "profile" and XHS_ID.fullmatch(parts[2]):
            if len(parts) >= 4 and XHS_ID.fullmatch(parts[3]):
                # /user/profile/<uid>/<note id>: a note opened from a profile in the browser
                return Route(url, Platform.XIAOHONGSHU, LinkKind.SINGLE, parts[3])
            return Route(url, Platform.XIAOHONGSHU, LinkKind.PROFILE, parts[2], XHS_TABS.get(_qv(q, "tab"), ""))
        if parts and parts[0].lower() == "board":
            return Route(url, Platform.XIAOHONGSHU, LinkKind.UNKNOWN, tab=XHS_BOARD)
        return Route(url, Platform.XIAOHONGSHU, LinkKind.UNKNOWN)

    # ---- YouTube (v0.14)
    if host in YT_HOSTS or host == YT_SHORT_HOST:
        return _youtube(url, host, parts, q)

    # ---- v0.17: the platforms added by a descriptor (Bluesky), only after the 10 above
    ruled = _by_rules(url, host, parts, q)
    if ruled is not None:
        return ruled
    return Route(url, Platform.UNKNOWN, LinkKind.UNKNOWN)


def _weibo(url: str, host: str, parts: list, q: dict) -> Route:
    """A 微博 link without its tab (``_weibo_tab``)."""
    if host == "video.weibo.com" and parts and parts[0] == "show" and q.get("fid"):
        # video.weibo.com/show?fid=1034:xxxx -> one video (same object id as /tv/show/<oid>)
        return Route(url, Platform.WEIBO, LinkKind.SINGLE, q["fid"][0])
    if parts and parts[0] in ("detail", "status") and len(parts) > 1:
        return Route(url, Platform.WEIBO, LinkKind.SINGLE, parts[1])
    if parts and parts[0] in ("u", "profile") and len(parts) > 1:
        return Route(url, Platform.WEIBO, LinkKind.PROFILE, parts[1])
    if parts and parts[0] == "n" and len(parts) > 1:
        return Route(url, Platform.WEIBO, LinkKind.PROFILE, parts[1])
    if parts and parts[0] == "p" and len(parts) > 1 and parts[1].isdigit():
        # weibo.com/p/1005055644764907/home : page id = 6-digit type prefix + uid
        pid = parts[1]
        return Route(url, Platform.WEIBO, LinkKind.PROFILE, pid[6:] if len(pid) > 10 else pid)
    if parts and parts[0] == "tv" and len(parts) > 1:
        return Route(url, Platform.WEIBO, LinkKind.SINGLE, parts[-1])
    if len(parts) == 2 and parts[0].isdigit():
        return Route(url, Platform.WEIBO, LinkKind.SINGLE, parts[1])
    if len(parts) >= 1 and parts[0].isdigit():
        return Route(url, Platform.WEIBO, LinkKind.PROFILE, parts[0])
    if len(parts) == 1:
        return Route(url, Platform.WEIBO, LinkKind.PROFILE, parts[0])
    return Route(url, Platform.WEIBO, LinkKind.UNKNOWN)


def unsupported_tab(url: str) -> str:
    """Chinese name of the list ``url`` points at that OmniGrab does not download (「喜欢」「收藏」「转发」…, the
    tables above; v0.13 also 「直播」「搜索」「专辑」「图文收藏夹」「我的主页」; v0.14 the YouTube pages refused by
    name and 「无效的磁力链接」), '' for everything else: works pages, single posts, collections and short links
    (resolve those first).  Instagram /saved/ and /tagged/ are not judged here."""
    try:
        return classify(str(url or "")).tab
    except ValueError:                  # urlparse: a malformed IPv6 host
        return ""


def resolve_short(url: str, proxy: str | None = None, timeout: float = 15) -> str:
    """Follow redirects of a share short-link and return the final URL."""
    import requests

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    }
    proxies = {"http": proxy, "https": proxy} if proxy else None
    if _is(_host(urlparse(url if "://" in url else "https://" + url)), *XHS_SHORT_HOSTS):
        return _follow_until(url, XHS_SITE_HOSTS, headers, proxies, timeout)
    r = requests.get(url, headers=headers, allow_redirects=True, timeout=timeout, proxies=proxies, stream=True)
    final = r.url
    r.close()
    return final


def _follow_until(url: str, stop_hosts: tuple[str, ...], headers: dict, proxies, timeout: float,
                  max_hops: int = 8) -> str:
    """Follow redirects one hop at a time and stop at the first URL on ``stop_hosts``.

    小红书: ``xhslink.com|cn/o/<code>`` redirects to ``/discovery/item/<id>?xsec_token=…``; following further
    would end on /login or a security page for a request that is not a browser navigation -- and lose the note
    id and its token.  A security page that still names the original link (``originalUrl`` / ``redirectPath``)
    is unwrapped."""
    import requests
    from urllib.parse import urljoin

    cur = url if "://" in url else "https://" + url
    for _ in range(max_hops):
        r = requests.get(cur, headers=headers, allow_redirects=False, timeout=timeout, proxies=proxies, stream=True)
        try:
            status, loc = r.status_code, r.headers.get("Location")
        finally:
            r.close()
        if status not in (301, 302, 303, 307, 308) or not loc:
            return cur
        cur = urljoin(cur, loc)
        u = urlparse(cur)
        if _is(_host(u), *stop_hosts):
            if u.path.startswith(("/404", "/login", "/website-login")):
                q = parse_qs(u.query)
                inner = (q.get("originalUrl") or q.get("redirectPath") or [""])[0]
                if inner and _is(_host(urlparse(inner)), *stop_hosts):
                    return inner
            return cur
    return cur
