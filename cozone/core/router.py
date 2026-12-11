"""Detect platform and link kind (profile / single / collection) from a URL.

``extract_urls`` pulls links out of pasted share text such as
"7.94 复制打开抖音，看看【xxx的作品】... https://v.douyin.com/AbCdE/ ..."

v0.11: a profile link that points at a sub-list COZONE does not download (喜欢 / 收藏 / 转发 / 动态 …) is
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

v0.18 (contract C3; tests/test_contracts_v018_router.py, tests/test_v018_route_corpus.py):
* ``classify`` routes by the platform a host belongs to: a magnet link first, then ``_owner(host)`` - the first
  platform in registry order with the host among its ``hosts`` / ``short_hosts`` (that very name) or its ``domains``
  (the name or a sub-domain): ``_host`` and ``_is``'s rule, never ``platforms.host_owner`` - then that platform's
  function in :data:`ROUTES` (the 9 older web platforms: v0.17's branches moved as they were) or its rules
  (``_by_rules``); else UNKNOWN.  Every link of the older platforms routes as in v0.17.0
  (tests/tools/router_v017_ref.py is that router).
* ``_by_rules``: a rule with a ``host`` pattern is tried only on a host that pattern matches as a whole; the named
  groups of host and path are merged; ``url_template`` / ``ident_template`` take the groups by number ({0} the path)
  and by name; ``section`` is ``Route.section``; kind 'short' is a SHORT link.
* :meth:`Route.legacy_key` keeps the case of the ident of YouTube and of a platform whose descriptor says
  ``case_keys``.
"""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass, replace
from urllib.parse import parse_qs, unquote, urlparse

from . import platforms as _registry
from .models import LinkKind, Platform
from .platforms import LinkRule  # noqa: F401  (the rule type lives with the descriptors)
from .torrent_meta import is_magnet, parse_magnet

# v0.17: a link also ends at these (full-width punctuation that is never part of a link, zero-width characters) and
# at an emoji
_LINK_STOPS = "；：…「」『』《》“”‘’〈〉｜\u200b\u200c\u200d\u2060\ufeff"
_EMOJI = "\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF"
_LINK_CHARS = "[^\\s<>\"'，。！？、【】（）" + _LINK_STOPS + _EMOJI + "]"
URL_RE = re.compile(r"https?://" + _LINK_CHARS + "+", re.I)
# v0.14: a magnet link runs to the next white space (dn may hold 【】（） unencoded)
MAGNET_RE = re.compile(r"(?<![0-9A-Za-z])magnet:\?[^\s<>\"]+", re.I)
# v0.56: Thunder / FlashGet / QQDL encoded links -> decoded transparently to http(s)/magnet
SPECIAL_LINK_RE = re.compile(r"(?<![0-9A-Za-z])(?:thunder|flashget|qqdl)://[A-Za-z0-9+/=_-]+(?:&[^\s<>\"']*)?", re.I)


def decode_special_link(raw: str) -> str:
    """Decode thunder://, flashget://, or qqdl:// into its underlying http(s)/magnet URL, or ''."""
    s = str(raw or "").strip()
    low = s.lower()
    if low.startswith("thunder://"):
        b64 = s[10:].split("&", 1)[0].strip()
        mode = "thunder"
    elif low.startswith("flashget://"):
        b64 = s[11:].split("&", 1)[0].strip()
        mode = "flashget"
    elif low.startswith("qqdl://"):
        b64 = s[7:].split("&", 1)[0].strip()
        mode = "qqdl"
    else:
        return ""
    if not b64:
        return ""
    pad = (-len(b64)) % 4
    try:
        raw_bytes = base64.urlsafe_b64decode(b64 + ("=" * pad)) if ("-" in b64 or "_" in b64) \
            else base64.b64decode(b64 + ("=" * pad))
    except Exception:
        return ""
    decoded = ""
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            decoded = raw_bytes.decode(enc).strip()
            break
        except UnicodeDecodeError:
            continue
    if not decoded:
        return ""
    if mode == "thunder" and decoded.startswith("AA") and decoded.endswith("ZZ") and len(decoded) > 4:
        decoded = decoded[2:-2].strip()
    elif mode == "flashget" and decoded.startswith("[FLASHGET]") and decoded.endswith("[FLASHGET]"):
        decoded = decoded[10:-10].strip()
    if decoded.lower().startswith(("http://", "https://", "magnet:?")):
        return decoded
    return ""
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
        lower-cased the names that are not).  v0.18: so is the ident of a platform whose descriptor says
        ``case_keys`` (``_CASE_KEYS``)."""
        if self._has_ident():
            ident = self.ident if self.platform.value in _CASE_KEYS else self.ident.lower()
            return f"{self.platform.value}:{self.kind.value}:{ident}"
        return self.url.strip().rstrip("/").lower()

    def _has_ident(self) -> bool:
        return self.platform != Platform.UNKNOWN and bool(self.ident)


def _trim_magnet(s: str) -> str:
    """A magnet link found in text without the punctuation after it (a closing bracket only when unbalanced); when
    its last parameter is the hash, without the words glued to the hash (「…btih:<hash>，大家自取」)."""
    while s:
        c = s[-1]
        if (c in _MAGNET_TRAIL + "|\u200b\u200c\u200d\u2060\ufeff" or _is_emoji(c)
                or (c in _CLOSERS and s.count(c) > s.count(_CLOSERS[c]))
                or (c == "【" and s.count("【") > s.count("】"))):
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
        if c in _LINK_TRAIL + "([{&+" or (c in _CLOSERS and u.count(c) > u.count(_CLOSERS[c])):
            u = u[:-1]
        else:
            break
    # Only descriptors that promise ASCII links opt in.  A Japanese Pinterest board, a Weibo name and a
    # Unicode path on an unknown website must keep their spelling.
    try:
        host = _host(urlparse(u))
        owner = next((p for p in _registry.REGISTRY if host in p.hosts or host in p.short_hosts
                      or any(host == d or host.endswith("." + d) for d in p.domains)), None)
        if owner is not None and owner.ascii_links:
            start = max(u.rfind(c) for c in "/?#&=") + 1
            tail = re.search(r"[^\x00-\x7f]", u[start:])
            if tail:
                return _trim_link(u[:start + tail.start()])
    except ValueError:
        pass
    return u


def _is_emoji(c: str) -> bool:
    n = ord(c)
    return 0x1F000 <= n <= 0x1FAFF or 0x2600 <= n <= 0x27BF or 0x2B00 <= n <= 0x2BFF


def _split_glued(text: str) -> str:
    """Separate pasted schemes, retaining embedded redirect parameters and archive snapshots.

    The second '=' in a query parameter can be base64 padding before another pasted link.  A parameter's first
    '=' (url=, q=, redirect_after_login=), and magnet tracker protocols, are never a boundary.
    """
    out, last, active = [], 0, None
    for m in re.finditer(r"https?://|magnet:\?", text, re.I):
        pos = m.start()
        # A preceding whitespace cannot end the bare-host suffix below. Reset directly instead of
        # repeatedly searching the growing prefix for ordinary multi-line pasted links.
        if pos > 0 and text[pos - 1].isspace():
            active = pos
            continue
        if active is None or any(c.isspace() for c in text[active:pos]):
            bare = re.search(r"(?<![\w.@/=:])(?:[a-z0-9-]+\.)+[a-z]{2,}/[^\s]*\Z", text[:pos], re.I)
            if bare and _registry.host_owner(_host(urlparse("https://" + bare.group(0)))):
                active = bare.start()
            else:
                active = pos
                if pos and m.group(0).lower().startswith("magnet:") and not text[pos - 1].isspace():
                    out += [text[last:pos], " "]
                    last = pos
                continue
        prefix = text[active:pos]
        prev = text[pos - 1] if pos else ""
        nested_archive = bool(re.match(r"https?://(?:www\.)?web\.archive\.org/web/[^/]+/$", prefix, re.I))
        split = bool(prev and not prev.isspace() and prev not in "=:")
        if prev == "=" and "?" in prefix:
            parameter = re.split(r"[?&]", prefix)[-1]
            split = parameter.count("=") >= 2
        if nested_archive:
            split = False
        if split:
            out += [text[last:pos], " "]
            last, active = pos, pos
    out.append(text[last:])
    return "".join(out)


def extract_link_occurrences(text: str) -> list[str]:
    """All link occurrences in text, including repeats (paste and preview use them to report duplicates)."""
    raw = str(text or "")
    # A scheme-less archive wrapper is still a snapshot, never permission to extract its live inner URL.
    raw = re.sub(r'(?<![\w.@/=:%-])(?:www\.)?web\.archive\.org/web/[^/\s<>]+/(?=https?://)',
                 lambda m: 'https://' + m.group(0), raw, flags=re.I)
    text = _split_glued(raw)
    found, magnets, urls = [], [], []
    for m in MAGNET_RE.finditer(text):
        u = _trim_magnet(m.group(0))
        magnets.append((m.start(), m.start() + len(u)))
        if _MAGNET_HASH.search(u[7:]):
            found.append((m.start(), u))
    for m in SPECIAL_LINK_RE.finditer(text):
        dec = decode_special_link(m.group(0))
        if dec:
            if dec.lower().startswith("magnet:?"):
                dec = _trim_magnet(dec)
                if _MAGNET_HASH.search(dec[7:]):
                    found.append((m.start(), dec))
            else:
                found.append((m.start(), _trim_link(dec)))
    for m in URL_RE.finditer(text):
        if not _inside(m.start(), magnets):
            urls.append((m.start(), m.end()))
            u = _trim_link(m.group(0))
            if len(u) > u.find("://") + 3:
                found.append((m.start(), u))
    # Retain the older YouTube exception: its bare forms may directly follow CJK share prose.
    for m in YT_BARE_RE.finditer(text):
        if not _inside(m.start(), magnets) and not _inside(m.start(), urls):
            found.append((m.start(), "https://" + _trim_link(m.group(0))))
    # A bare host inside prose needs a nonempty path and a token boundary; never take an email address, domain
    # mentioned in a sentence, or a host in another URL's query.  The old whole-line fallback remains below.
    bare = re.compile(r"(?<![\w.@/=:%-])(?:[a-z0-9-]+\.)+[a-z]{2,}/" + _LINK_CHARS + "+", re.I)
    for m in bare.finditer(text):
        if _inside(m.start(), magnets) or _inside(m.start(), urls):
            continue
        if any(pos == m.start() for pos, _u in found):
            continue
        u = _trim_link("https://" + m.group(0))
        try:
            h = _host(urlparse(u))
            if urlparse(u).path in ("", "/"):
                continue
        except ValueError:
            continue
        if any(h in p.hosts or h in p.short_hosts or any(h == d or h.endswith("." + d) for d in p.domains)
               for p in _registry.REGISTRY):
            found.append((m.start(), u))
    offset = 0
    for line in raw.splitlines(keepends=True):
        stripped = line.strip()
        if (stripped and "://" not in stripped
                and re.match(r"^(www\.|m\.)?[\w-]+\.(com|net|cn|tv)/\S+$", stripped)):
            cut = URL_RE.match("https://" + _GLUE_RE.split(stripped, 1)[0])
            u = _trim_link(cut.group(0) if cut else "https://" + stripped)
            pos = offset + line.index(stripped)
            if not any(p == pos for p, _u in found):
                found.append((pos, u))
        offset += len(_split_glued(line))
    return [u for _pos, u in sorted(found, key=lambda f: f[0])]


def extract_urls(text: str) -> list[str]:
    """The links in pasted text, in order: http(s) links, magnet links that name a btih / btmh hash (v0.14), and
    youtu.be/… / music.youtube.com/… without a scheme (v0.14); then bare ``host.com/path`` lines.  v0.17: links
    pasted without a gap are split, and a link ends as the module docstring says."""
    seen, out = set(), []
    for u in extract_link_occurrences(text):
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
# profile sub-lists COZONE does not download -> their Chinese name (Route.tab).  The default works pages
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


# ---- v0.18: the branches of v0.17's classify, one function per older web platform (moved as they were; the host
# test of a branch is ``_owner`` now, a short-link host of the platform is looked at first as before)
def _route_instagram(url: str, host: str, parts: list, q: dict) -> Route:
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


def _route_x(url: str, host: str, parts: list, q: dict) -> Route:
    if host == "t.co":
        return Route(url, Platform.X, LinkKind.SHORT)
    if len(parts) >= 3 and parts[1] == "status":
        return Route(url, Platform.X, LinkKind.SINGLE, parts[2])
    if len(parts) >= 3 and parts[0] == "i" and parts[1] in ("status", "web"):
        return Route(url, Platform.X, LinkKind.SINGLE, parts[-1])
    if len(parts) >= 3 and parts[0] == "i" and parts[1] == "lists":
        return Route(url, Platform.X, LinkKind.COLLECTION, parts[2])
    if parts and parts[0].lower() not in X_RESERVED:
        return Route(url, Platform.X, LinkKind.PROFILE, parts[0], _path_tab(parts, 1, X_TABS))
    return Route(url, Platform.X, LinkKind.UNKNOWN)


def _route_threads(url: str, host: str, parts: list, q: dict) -> Route:
    if len(parts) >= 3 and parts[1] == "post":
        return Route(url, Platform.THREADS, LinkKind.SINGLE, parts[2])
    if len(parts) >= 2 and parts[0] == "t":
        return Route(url, Platform.THREADS, LinkKind.SINGLE, parts[1])
    if parts and parts[0].startswith("@"):
        return Route(url, Platform.THREADS, LinkKind.PROFILE, parts[0][1:], _path_tab(parts, 1, THREADS_TABS))
    return Route(url, Platform.THREADS, LinkKind.UNKNOWN)


def _route_weibo(url: str, host: str, parts: list, q: dict) -> Route:
    if host == "t.cn":
        return Route(url, Platform.WEIBO, LinkKind.SHORT)
    r = _weibo(url, host, parts, q)
    tab = _weibo_tab(host, parts)
    return replace(r, tab=tab) if tab else r


def _route_bilibili(url: str, host: str, parts: list, q: dict) -> Route:
    if host in ("b23.tv", "bili2233.cn"):
        return Route(url, Platform.BILIBILI, LinkKind.SHORT)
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


def _route_douyin(url: str, host: str, parts: list, q: dict) -> Route:
    if host in ("v.douyin.com", "iesdouyin.com") and (host == "v.douyin.com" or not parts or parts[0] != "share"):
        return Route(url, Platform.DOUYIN, LinkKind.SHORT)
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


def _route_tiktok(url: str, host: str, parts: list, q: dict) -> Route:
    if host in ("vm.tiktok.com", "vt.tiktok.com") or (host == "tiktok.com" and parts and parts[0] == "t"):
        return Route(url, Platform.TIKTOK, LinkKind.SHORT)
    if len(parts) >= 3 and parts[0].startswith("@") and parts[1] in ("video", "photo"):
        return Route(url, Platform.TIKTOK, LinkKind.SINGLE, parts[2])
    if parts and parts[0].startswith("@"):
        return Route(url, Platform.TIKTOK, LinkKind.PROFILE, parts[0][1:], _path_tab(parts, 1, TIKTOK_TABS))
    if len(parts) >= 2 and parts[0] in ("v", "video"):
        return Route(url, Platform.TIKTOK, LinkKind.SINGLE, parts[1].split(".")[0])
    return Route(url, Platform.TIKTOK, LinkKind.UNKNOWN)


def _route_xiaohongshu(url: str, host: str, parts: list, q: dict) -> Route:
    if _is(host, *XHS_SHORT_HOSTS):
        return Route(url, Platform.XIAOHONGSHU, LinkKind.SHORT)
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


# v0.18 (contract C3): platform key -> its route function (url, host, parts, query); a platform without one is routed
# by the rules of its descriptor (``_by_rules``)
ROUTES = {"instagram": _route_instagram, "x": _route_x, "threads": _route_threads, "weibo": _route_weibo,
          "bilibili": _route_bilibili, "douyin": _route_douyin, "tiktok": _route_tiktok,
          "xiaohongshu": _route_xiaohongshu, "youtube": _youtube}
# v0.18: each platform with hosts, in registry order: (key, its hosts and short hosts by that very name, its domains,
# '.' + each domain) - ``_is(host, *domains)`` is ``host in domains or host.endswith(dotted)``
_CLAIMS = tuple((p.key, frozenset(p.hosts) | frozenset(p.short_hosts), frozenset(p.domains),
                 tuple("." + d for d in p.domains))
                for p in _registry.REGISTRY if p.hosts or p.short_hosts or p.domains)
# v0.18: the platforms whose keys keep the case of the ident (Route.legacy_key): YouTube as since v0.14, and those
# whose descriptor says case_keys
_CASE_KEYS = frozenset((Platform.YOUTUBE.value,) + tuple(p.key for p in _registry.REGISTRY if p.case_keys))


def _owner(host: str) -> str:
    """v0.18: the key of the platform ``host`` belongs to ('' for none): the first one in registry order that has it
    among its ``hosts`` / ``short_hosts`` (that very name) or among its ``domains`` (the name or a sub-domain, as
    ``_is`` says).  ``host`` is ``_host``'s (lower case, one leading 'www.' dropped).  Not ``platforms.host_owner``:
    that one also drops a trailing dot and another 'www.', which routing never did."""
    for key, exact, domains, dotted in _CLAIMS:
        if host in exact or host in domains or (dotted and host.endswith(dotted)):
            return key
    return ""


# v0.17: the platforms routed by the rules of their descriptor (core/platforms.py: ``rules``), in registry order
_RULED = tuple((Platform(p.key), p, tuple((r, re.compile(r.pattern), LinkKind(r.kind)) for r in p.rules))
               for p in _registry.REGISTRY if p.rules)
# v0.18: the host patterns of the rules, compiled once
_HOST_RX: dict = {}


def _host_rx(pattern: str):
    rx = _HOST_RX.get(pattern)
    if rx is None:
        rx = _HOST_RX[pattern] = re.compile(pattern)
    return rx


def _by_rules(url: str, host: str, parts: list, q: dict) -> Route | None:
    """v0.17: the route of a link on a host of a platform that is routed by rules (``_RULED``); None when ``host``
    belongs to none of them.  ``classify`` asks when the platform the host belongs to has no function in ``ROUTES``.
    The first rule whose pattern matches the whole path ('/' + ``parts`` joined by '/') wins; a page no rule names is
    that platform's UNKNOWN link.  (``q``, the parsed query, is there for rules to come: none reads it today.)
    v0.18: a rule with a ``host`` pattern is tried only when it matches the whole host; the named groups of host and
    path fill ``url_template`` / ``ident_template`` by name ({0}, {1} … by number as before: the path, then the
    path's groups; a group that took no part is ''), ``section`` is ``Route.section``."""
    for platform, p, rules in _RULED:
        if not (host in p.hosts or host in p.short_hosts or _is(host, *p.domains)):
            continue
        path = "/" + "/".join(parts)
        for rule, rx, kind in rules:
            named: dict = {}
            if rule.host:
                mh = _host_rx(rule.host).fullmatch(host)
                if mh is None:
                    continue
                named.update(mh.groupdict())
            m = rx.fullmatch(path)
            if m is None:
                continue
            for name, value in m.groupdict().items():
                if value is not None or name not in named:
                    named[name] = value
            named = {name: value or "" for name, value in named.items()}
            groups = (path, *(g or "" for g in m.groups()))
            if rule.ident_template:
                ident = rule.ident_template.format(*groups, **named)
            else:
                ident = (m.group(rule.ident_group) or "") if rule.ident_group else ""
            new_url = rule.url_template.format(*groups, **named) if rule.url_template else url
            return Route(new_url, platform, kind, ident.lower() if rule.lower else ident, rule.tab,
                         section=rule.section)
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
    if url.lower().startswith(("thunder://", "flashget://", "qqdl://")):
        dec = decode_special_link(url)
        if dec:
            url = dec
    if is_magnet(url):                      # v0.14: before https:// is added
        return _magnet(url)
    if "://" not in url:
        url = "https://" + url
    u = urlparse(url)
    host = _host(u)
    parts = [p for p in u.path.split("/") if p]
    q = parse_qs(u.query)
    # v0.18: the platform the host belongs to routes the link - its function (the 9 older web platforms) or the rules
    # of its descriptor (the platforms added since v0.17)
    route = ROUTES.get(_owner(host))
    if route is not None:
        return route(url, host, parts, q)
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
    """Chinese name of the list ``url`` points at that COZONE does not download (「喜欢」「收藏」「转发」…, the
    tables above; v0.13 also 「直播」「搜索」「专辑」「图文收藏夹」「我的主页」; v0.14 the YouTube pages refused by
    name and 「无效的磁力链接」), '' for everything else: works pages, single posts, collections and short links
    (resolve those first).  Instagram /saved/ and /tagged/ are not judged here."""
    try:
        return classify(str(url or "")).tab
    except ValueError:                  # urlparse: a malformed IPv6 host
        return ""


_QR_WRAPPER_HOSTS = frozenset({
    "api.qrserver.com",
    "chart.googleapis.com",
    "chart.apis.google.com",
    "api.pwmqr.com",
    "qr.liantu.com",
    "cli.im",
})


def _extract_embedded_target(p) -> str:
    host = _host(p)
    path = p.path.rstrip("/").lower()
    q = parse_qs(p.query)
    if host in ("weibo.cn", "weibo.com") and path == "/sinaurl":
        return (q.get("u") or [""])[0].strip()
    if host in _QR_WRAPPER_HOSTS or any(seg in path for seg in ("/create-qr-code", "/qrcode", "/qr-code")):
        for key in ("data", "chl", "text", "url", "target", "u"):
            vals = q.get(key)
            if vals:
                cand = vals[0].strip()
                if cand:
                    return cand
    return ""


def unwrap_share_url(url: str) -> str:
    """Unwrap weibo.cn/sinaurl and QR generator wrapper URLs offline; no request or identity change."""
    cur, seen = str(url or ""), set()
    for _ in range(8):
        if cur in seen:
            break
        seen.add(cur)
        try:
            p = urlparse(cur if "://" in cur else "https://" + cur)
            target = _extract_embedded_target(p)
            if not target:
                break
            if target.lower().startswith("magnet:?"):
                cur = target
                continue
            t = urlparse(target)
            if t.scheme.lower() not in ("http", "https") or not t.hostname or t.username or t.password:
                break
        except ValueError:
            break
        cur = target
    return cur


def page_refusal(url: str) -> str:
    """Only explicit non-downloadable pages are refused. Unknown routes may still be valid kernel extractors
    (X i/user, intent/user and communities; TikTok share/video and share/photo).
    """
    r = safe_classify(url)
    if r.platform == Platform.UNKNOWN or r.kind not in (LinkKind.UNKNOWN, LinkKind.PROFILE):
        return ""
    try:
        parts = [unquote(p).lower() for p in urlparse(url if "://" in url else "https://" + url).path.split("/") if p]
    except ValueError:
        return ""
    first = parts[0] if parts else ""
    deny = {
        "x": {"", "home", "explore", "search", "hashtag", "notifications", "messages", "settings", "compose"},
        "tiktok": {"", "foryou", "discover", "search", "login", "passport", "tag"},
        "instagram": {"", "accounts", "direct", "explore"},
        "threads": {"", "search", "login"},
        "douyin": {"", "discover", "search", "passport", "login"},
        "weibo": {"", "login", "search"},
        "xiaohongshu": {"", "login", "website-login", "search_result"},
    }
    blocked = (first in deny.get(r.platform.value, set())
               or (r.platform == Platform.X and parts[:2] == ["i", "bookmarks"]))
    return "这个页面不能下载（不是主页、作品或合集链接）" if blocked else ""


GENERIC_SHORT_HOSTS: frozenset[str] = frozenset({
    "dwz.cn", "suo.im", "mrw.so", "sourl.cn", "mtw.so", "url.cn", "w.url.cn",
    "tb.cn", "m.tb.cn", "3.cn", "u.jd.com", "v.ixigua.com",
    "bit.ly", "tinyurl.com", "is.gd", "v.gd", "rb.gy", "rebrand.ly", "shorturl.at", "surl.li", "u.nu",
})

_JS_REDIRECT_RE = re.compile(
    r"""(?:window\.|self\.|top\.)?(?:location(?:\.href)?\s*=|location\.(?:replace|assign)\s*\(|"""
    r"""["'](?:redirectUrl|jumpUrl|targetUrl)["']\s*:\s*)['"](https?://[^'"\s<>\\]+)['"]""",
    re.I,
)
_CAPTCHA_INTERSTITIAL_RE = re.compile(r"g-recaptcha|hcaptcha|cf-turnstile|geetest|challenge-platform", re.I)
_STATIC_ASSET_EXT = (".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".woff", ".woff2")


def _parse_noncanonical_ipv4(host: str):
    """Parse BSD/legacy integer, hex, octal, or short IPv4 literals (e.g. 2130706433, 0x7f000001, 0177.0.0.1, 127.1)."""
    import ipaddress
    import socket

    if not host or any(c not in "0123456789abcdefx." for c in host):
        return None
    parts = host.split(".")
    if not 1 <= len(parts) <= 4 or any(not part for part in parts):
        return None
    nums: list[int] = []
    for part in parts:
        try:
            if part.startswith("0x"):
                if len(part) < 3:
                    return None
                val = int(part, 16)
            elif len(part) > 1 and part.startswith("0"):
                if any(ch not in "01234567" for ch in part):
                    return None
                val = int(part, 8)
            else:
                if any(ch not in "0123456789" for ch in part):
                    return None
                val = int(part, 10)
        except ValueError:
            return None
        if val < 0:
            return None
        nums.append(val)
    n = len(nums)
    if n == 1:
        if nums[0] > 0xFFFFFFFF:
            return None
        packed = nums[0]
    elif n == 2:
        if nums[0] > 0xFF or nums[1] > 0xFFFFFF:
            return None
        packed = (nums[0] << 24) | nums[1]
    elif n == 3:
        if nums[0] > 0xFF or nums[1] > 0xFF or nums[2] > 0xFFFF:
            return None
        packed = (nums[0] << 24) | (nums[1] << 16) | nums[2]
    else:
        if any(v > 0xFF for v in nums):
            return None
        packed = (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
    try:
        return ipaddress.IPv4Address(packed)
    except ValueError:
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None


def _is_non_global_ip(ip) -> bool:
    import ipaddress

    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.version == 6 and (
        ip.is_site_local
        or ip.sixtofour is not None
        or ip.teredo is not None
        or ip in ipaddress.ip_network("64:ff9b::/96")
    ):
        return True
    return bool(
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _is_unsafe_redirect_target(url: str) -> bool:
    import ipaddress

    try:
        p = urlparse(url if "://" in url else "https://" + url)
    except ValueError:
        return True
    if p.scheme.lower() not in ("http", "https") or p.username is not None or p.password is not None:
        return True
    host = (p.hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = _parse_noncanonical_ipv4(host)
        if ip is None:
            return False
    return _is_non_global_ip(ip)


def is_short_url(url: str) -> bool:
    """Only known share hosts and routes may be requested while resolving; the target page is never fetched."""
    try:
        p = urlparse(url if "://" in url else "https://" + url)
        if p.scheme.lower() not in ("http", "https") or p.username is not None or p.password is not None:
            return False
        host = _host(p)
    except ValueError:
        return False
    return (
        host in GENERIC_SHORT_HOSTS
        or any(host in pl.short_hosts for pl in _registry.REGISTRY)
        or safe_classify(url).kind == LinkKind.SHORT
    )


def resolve_short(url: str, proxy: str | None = None, timeout: float = 15, *, stop=None, deadline=None) -> str:
    """Resolve a share link one hop at a time, stopping before the first content page (at most eight requests)."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    }
    proxies = {"http": proxy, "https": proxy} if proxy else None
    return _follow_until(unwrap_share_url(url), XHS_SITE_HOSTS, headers, proxies, timeout,
                         stop=stop, deadline=deadline)


def _extract_html_jump(body: str) -> str:
    from html import unescape

    tag = re.search(r"<meta\b[^>]*http-equiv\s*=\s*['\"]?refresh\b[^>]*>", body, re.I)
    if tag:
        target = re.search(r"\burl\s*=\s*['\"]?([^'\">\s]+)", tag.group(0), re.I)
        if target:
            cand = unescape(target.group(1).strip())
            if cand and not cand.lower().startswith(("javascript:", "data:")):
                return cand
    if _CAPTCHA_INTERSTITIAL_RE.search(body):
        return ""
    m_js = _JS_REDIRECT_RE.search(body)
    if m_js:
        cand = unescape(m_js.group(1).strip())
        path_low = urlparse(cand).path.lower()
        if not path_low.endswith(_STATIC_ASSET_EXT):
            return cand
    return ""


def _follow_until(url: str, stop_hosts: tuple[str, ...], headers: dict, proxies, timeout: float,
                  max_hops: int = 8, *, stop=None, deadline=None) -> str:
    """Follow redirects one hop at a time and stop at the first URL on ``stop_hosts``.

    小红书: ``xhslink.com|cn/o/<code>`` redirects to ``/discovery/item/<id>?xsec_token=…``; following further
    would end on /login or a security page for a request that is not a browser navigation -- and lose the note
    id and its token.  A security page that still names the original link (``originalUrl`` / ``redirectPath``)
    is unwrapped.
    """
    import requests
    import requests.api as _req_api
    from urllib.parse import urljoin

    cur = url if "://" in url else "https://" + url
    seen = set()
    origin = safe_classify(cur).platform
    use_session = requests.get is _req_api.get
    sess = requests.Session() if use_session else None
    if sess is not None:
        sess.trust_env = False
    try:
        for _ in range(max_hops):
            if stop is not None and stop():
                return ""
            request_timeout = timeout
            if deadline is not None:
                import time

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return ""
                request_timeout = min(timeout, remaining)
            cur = unwrap_share_url(cur)
            if _is_unsafe_redirect_target(cur):
                return cur
            u = urlparse(cur)
            cur_host = _host(u)
            target = safe_classify(cur).platform
            if origin != Platform.UNKNOWN and target != origin and cur_host not in GENERIC_SHORT_HOSTS:
                return cur                         # do not even request a foreign platform's share endpoint
            if _is(cur_host, *stop_hosts):
                if u.path.startswith(("/404", "/login", "/website-login")):
                    q = parse_qs(u.query)
                    inner = (q.get("originalUrl") or q.get("redirectPath") or [""])[0]
                    if inner and _is(_host(urlparse(inner)), *stop_hosts):
                        return inner
                return cur
            if "/login" in u.path.lower() or "/safety" in u.path.lower():
                q = parse_qs(u.query)
                for key in ("originalUrl", "redirectPath", "target", "url", "next", "backUrl"):
                    inner = (q.get(key) or [""])[0].strip()
                    if inner and not _is_unsafe_redirect_target(inner):
                        return inner
            if not is_short_url(cur) or cur in seen:
                return cur
            seen.add(cur)
            getter = sess.get if sess is not None else requests.get
            r = getter(cur, headers=headers, allow_redirects=False, timeout=request_timeout, proxies=proxies, stream=True)
            try:
                status, loc = r.status_code, r.headers.get("Location")
                if status == 200 and not loc:
                    body = next(r.iter_content(chunk_size=16384), b"")[:16384].decode("utf-8", "replace")
                    loc = _extract_html_jump(body) or None
            finally:
                r.close()
            if status not in (200, 301, 302, 303, 307, 308) or not loc:
                return cur
            nxt = urljoin(cur, loc)
            if _is_unsafe_redirect_target(nxt):
                return cur
            cur = nxt
    finally:
        if sess is not None:
            sess.close()
    return cur
