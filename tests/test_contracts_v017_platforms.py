"""v0.17 contract step, platforms and routing (C2, C3, C5; the router's part C4 is in test_contracts_v017_k1_router.py
and the 订阅 window's question C14 in test_contracts_v017_k1_confirm.py): offline.

* C2  core/platforms.py: the descriptor.  The 10 platforms of v0.16 carry the values of v0.16's tables (compared here
  with those tables as v0.16.0 had them, written out below); ``bluesky`` and ``sites`` follow BT; ``BLUESKY_BUILTIN``,
  ``NEW_IN_V017``, ``owners``, ``host_owner``.
* C3  what derives from it: ``models.Platform`` (= the registry + unknown), ``LIBRARY_PLATFORMS``,
  ``platform_folder_of(parts, root=None)``, relocate's ``root=`` parameters, the ``HANDLE_PLATFORMS`` /
  ``ID_PLATFORMS`` lists, ``NET_PROBE_HOSTS``, ``engines.REGISTRY``, ``gdl_compat.PLATFORM_MODULES`` / ``SITES_NAMES``,
  the worker's unknown-link text, ``task_state.prune_logs_async``.
* C5  core/sites.py (the interface; the matcher is the 其他网站 group's), the worker's path for a 「其他网站」 task, the
  two engine stubs, and the signature the child guard of ``run_gallery_dl`` will have:
  ``run_gallery_dl(..., child_guard: Callable[[str], str] | None = None)`` (None = v0.16's behaviour).

Helpers for the older tests (imported from here, e.g. ``from tests.test_contracts_v017_platforms import
declared_append``):

* :func:`declared_append`: a table only gained the new platforms' keys - the old part is unchanged and first.
* :func:`unknown_link_v017`: the worker's unknown-link text of v0.14 - v0.16 plus the new platforms' names (declared:
  v017-unknown-link-text).
* :func:`is_v017_host`: a link on a host of a platform added in v0.17 - the only links whose route may differ from an
  older release's (declared: v017-bluesky-hosts).
* :func:`link_ends_declared`: a difference of ``extract_urls`` that only moves where links end (declared:
  v017-link-ends).
"""
from __future__ import annotations

import ast
import colorsys
import dataclasses
import importlib
import importlib.util
import inspect
import io
import itertools
import json
import os
import random
import re
import subprocess
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

import pytest

from cozone import engines as E
from cozone.core import models as M
from cozone.core import platforms as P
from cozone.core import relocate as R
from cozone.core import router
from cozone.core import scheduler as S
from cozone.core import settings as SET
from cozone.core import sites
from cozone.core import task_state as TS
from cozone.core import worker
from cozone.core.errors import IN_DEVELOPMENT, PermanentError
from cozone.core.events import Emitter, parse_line
from cozone.core.models import LinkKind, Platform, TaskSpec
from cozone.engines import accounts, base, gdl_compat

ROOT = Path(__file__).resolve().parents[1]


# ====================================================================== helpers for the older tests
def declared_append(old, new, added=P.ADDED):
    """Assert that ``new`` is ``old`` plus keys declared as new: the old part must be there first and unchanged
    (contents, order, values), what follows may only be keys of ``added`` (default: the platforms added since v0.17,
    ``platforms.ADDED``; v0.18 declared v018-new-platforms),
    each at most once and in the order of ``added``.  ``old`` / ``new``: two sequences of keys, or two mappings (their
    items are compared; the appended keys are the new mapping's last ones).  Returns the appended keys, so a test can
    also say which ones it expects::

        assert declared_append(V016_LIST, live_list) == ["bluesky"]
    """
    if isinstance(old, Mapping) != isinstance(new, Mapping):
        raise AssertionError(f"one is a mapping, the other is not: {type(old).__name__} / {type(new).__name__}")
    if isinstance(old, Mapping):
        old_items, new_items = list(old.items()), list(new.items())
        extra = [k for k, _v in new_items[len(old_items):]]
    else:
        old_items, new_items = list(old), list(new)
        extra = new_items[len(old_items):]
    assert new_items[:len(old_items)] == old_items, f"the old part changed: {old_items} -> {new_items[:len(old_items)]}"
    allowed = [k for k in added if k in extra]
    assert extra == allowed, f"appended {extra}: only {list(added)} may follow, each once and in that order"
    return extra


V016_UNKNOWN_LINK = ("无法识别的链接，目前支持 Instagram / X / Threads / 微博 / B站 / 抖音 / TikTok / 小红书 / "
                     "YouTube / 磁力链接")
# v0.26.2: built-in BT retired - worker.UNKNOWN_LINK excludes bt by key, so the live text drops 磁力链接
# (the descriptor still names it for historical records). This is v0.16's text less that retired name.
V016_UNKNOWN_LINK_ACTIVE = V016_UNKNOWN_LINK.replace(" / 磁力链接", "")
# how the unknown-link text names the platforms added in v0.17 (v0.18: and the four of v0.18)
V017_LINK_NAMES = {"bluesky": "Bluesky", "sites": "其他网站", "niconico": "niconico", "pinterest": "Pinterest",
                   "twitch": "Twitch", "tumblr": "Tumblr", "lanzou": "蓝奏云",
                   "quark": "夸克网盘", "uc": "UC网盘", "baidu": "百度网盘", "pan123": "123云盘", "aliyun": "阿里云盘",
                   "ctfile": "城通网盘", "xunlei": "迅雷云盘",  # v0.47-v0.63 netdisk
                   "cloud189": "天翼云盘", "cloud139": "移动云盘", "pikpak": "PikPak",
                   "gofile": "Gofile", "pixeldrain": "Pixeldrain", "mediafire": "MediaFire", "gdrive": "Google Drive",
                   "kuaishou": "快手", "zhihu": "知乎", "wechat": "微信公众号",
                   "telegram": "Telegram", "github": "GitHub", "pixiv": "Pixiv"}


def unknown_link_v017() -> str:
    """The worker's unknown-link text: v0.16's, then the names of the platforms the registry added since v0.17."""
    return V016_UNKNOWN_LINK_ACTIVE + "".join(f" / {V017_LINK_NAMES[k]}" for k in P.ADDED)


def is_v017_host(link) -> bool:
    """``link`` is on a host of a platform added in v0.17 (the registry's ``hosts`` / ``domains`` / ``short_hosts``:
    Bluesky's while it is built in) - an older release called such a link unknown."""
    s = str(link or "").strip()
    try:
        host = urlparse(s if "://" in s else "https://" + s).hostname or ""
    except ValueError:
        return False
    return P.host_owner(host) in P.NEW_IN_V017


_MAGNET_SPAN = re.compile(r"(?<![0-9A-Za-z])magnet:\?[^\s<>\"]+", re.I)
# the v0.17 link-end rules, written out once more for the reference below (not taken from the router)
_REF_OLD_ENDS = "<>\"'，。！？、【】（）"                     # where a link with a scheme ended before v0.17 too
_REF_NEW_ENDS = "；：…「」『』《》“”‘’〈〉｜"
_REF_ZERO_WIDTH = (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF)
_REF_EMOJI = ((0x1F000, 0x1FAFF), (0x2600, 0x27BF), (0x2B00, 0x2BFF))
_REF_TRAIL = ".,;)|!?"
_REF_PAIRS = {")": "(", "]": "[", "}": "{", "）": "（", "】": "【", "」": "「", "』": "『", "》": "《"}
_REF_STARTS = ("http://", "https://", "magnet:?")
_REF_BARE_ROOTS = ("https://youtu.be/", "https://music.youtube.com/")


def _ref_ends(ch: str) -> bool:
    n = ord(ch)
    return ch.isspace() or ch in _REF_OLD_ENDS or ch in _REF_NEW_ENDS or n in _REF_ZERO_WIDTH \
        or any(a <= n <= b for a, b in _REF_EMOJI)


def ref_link_start(u: str) -> str:
    """The reference for one http(s) link an older release found: what the v0.17 rules leave of it - up to the next
    link glued to it (``http(s)://`` / ``magnet:?`` after a character other than ``=`` and ``:``), up to the first
    character that ends a link, without the punctuation at its end.  '' when only the scheme is left."""
    low = u.lower()
    body = low.find("://") + 3
    end = len(u)
    for i in range(body, len(u)):
        if _ref_ends(u[i]) or (low.startswith(_REF_STARTS, i) and u[i - 1] not in "=:"):
            end = i
            break
    u = u[:end]
    while len(u) > body and (u[-1] in _REF_TRAIL
                             or (u[-1] in _REF_PAIRS and u.count(u[-1]) > u.count(_REF_PAIRS[u[-1]]))):
        u = u[:-1]
    return u if len(u) > body else ""


def ref_links(u: str, first: bool = True) -> list:
    """The reference for everything http(s) in a link an older release found: its start (``first``) and each
    ``http(s)://`` that stands behind a character other than ``=`` and ``:`` - the links that were glued to it."""
    low, out = u.lower(), []
    for i in range(0 if first else 1, len(u)):
        if low.startswith(("http://", "https://"), i) and (i == 0 or u[i - 1] not in "=:"):
            piece = ref_link_start(u[i:])
            if piece and piece not in out:
                out.append(piece)
    return out


def _ref_explains(pieces: list, ref: list, inside: str) -> bool:
    """The links the working tree read out of ``inside`` are the reference's - all of them, in that order - plus, at
    most, links that stood in ``inside`` and that the reference leaves as they are."""
    if [p for p in pieces if p in ref] != ref:
        return False
    return all((p in inside or p[8:] in inside) and (p[:7].lower() == "magnet:" or ref_link_start(p) == p)
               for p in pieces if p not in ref)


def link_ends_declared(text: str, old, new) -> bool:
    """Whether ``new`` (the working tree's ``extract_urls(text)``) differs from ``old`` (an older release's) only by
    where links end - the v0.17 rules: links pasted without a gap are split, a link ends at full-width punctuation /
    zero-width characters / an emoji, more punctuation is dropped at its end.

    True when the links of ``new`` are exactly what those rules make of the links the older release found and of what
    it took for one magnet link (which ran to the next white space and swallowed the links glued to it).  Each old
    link is read again by the working tree's ``extract_urls`` and that reading is checked against a reference written
    here by hand (``ref_link_start`` / ``ref_links``): every http(s) link the reference finds in the old link must be
    there, in order - a clean link stays exactly what it was, a glued one is not lost; an old magnet link may only
    have got shorter; anything else read out of an old link or of a magnet-shaped stretch stood in it and is clean.
    (A link the older release gave its https:// is read as it stood in ``text``.)"""
    if not isinstance(old, list) or not isinstance(new, list) or len(set(new)) != len(new):
        return False
    again: list = []
    for u in old:
        if u[:7].lower() == "magnet:":
            # (only checked here: the stretch it was cut from is read below, with what the old trimming dropped)
            pieces = router.extract_urls(u)
            if not pieces or not u.startswith(pieces[0]) or not _ref_explains(pieces[1:], ref_links(u, False), u):
                return False
            continue
        if u[:4].lower() != "http":
            return False
        bare = u.startswith("https://") and u not in text and u[8:] in text
        pieces = [x for x in router.extract_urls(u[8:] if bare else u) if x[:7].lower() != "magnet:"]
        ref = ref_links(u)
        if bare and ref[:1] and ref[0] in _REF_BARE_ROOTS:      # (youtu.be/ with nothing after it is no bare link)
            ref = ref[1:]
        if not _ref_explains(pieces, ref, u):
            return False
        again += pieces
    for m in _MAGNET_SPAN.finditer(text):
        pieces = router.extract_urls(m.group(0))
        magnets = [p for p in pieces if p[:7].lower() == "magnet:"]
        if len(magnets) > 1 or (magnets and not m.group(0).startswith(magnets[0])):
            return False
        if not _ref_explains([p for p in pieces if p not in magnets], ref_links(m.group(0), False), m.group(0)):
            return False
        again += pieces
    return set(new) == set(again)


# ====================================================================== v0.16.0's tables, written out
V016_KEYS = ["instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu", "youtube", "bt"]
V016_FIELDS = ["key", "label", "short", "order", "web", "login", "long", "library", "probe", "kernel", "auto_probe",
               "anon_risky"]
V017_FIELDS = ["since", "limit", "sleep", "bulk", "min_cooldown", "net_host", "engine", "folders", "named", "colors",
               "hosts", "domains", "short_hosts", "rules", "gdl_modules", "ytdl_modules", "failure_notice"]
# key -> (label, short, order, web, login, long, library, probe, kernel, auto_probe, anon_risky), as v0.16's _p() made
# them
V016_ROWS = {
    "instagram": ("Instagram", "IG", 0, True, True, False, True, True, "gallery-dl", False, True),
    "x": ("X / Twitter", "X", 1, True, True, False, True, True, "gallery-dl", True, False),
    "threads": ("Threads", "Th", 2, True, True, False, True, True, "own", True, False),
    "weibo": ("微博", "微", 3, True, True, False, True, True, "own", True, False),
    "bilibili": ("哔哩哔哩", "B", 4, True, True, False, True, True, "yt-dlp", True, False),
    "douyin": ("抖音", "抖", 5, True, True, False, True, True, "own", True, False),
    "tiktok": ("TikTok", "TT", 6, True, True, False, True, True, "gallery-dl", True, False),
    "xiaohongshu": ("小红书", "红", 7, True, True, False, True, True, "own", True, False),
    "youtube": ("YouTube", "YT", 8, True, False, False, True, True, "yt-dlp", True, False),
    "bt": ("BT / 磁力", "BT", 9, False, False, True, False, False, "own", False, False),
}
V016_DEFAULT_LIMITS = {"instagram": 1, "x": 2, "threads": 2, "weibo": 3, "bilibili": 3, "douyin": 3, "tiktok": 2,
                       "xiaohongshu": 1, "youtube": 1, "bt": 2}
V016_DEFAULT_SLEEP = {"instagram": 3.0, "x": 1.0, "threads": 2.0, "weibo": 1.0, "bilibili": 1.0, "douyin": 1.0,
                      "tiktok": 1.0, "xiaohongshu": 3.0, "youtube": 1.0}
V016_BULK_PACING = {"instagram": {"gap_s": [20, 40], "daily_cap": 300}, "youtube": {"gap_s": [10, 20], "daily_cap": 0},
                    "*": {"gap_s": [0, 2], "daily_cap": 0}}
V016_RATE_MIN_COOLDOWN = {"youtube": 3600.0}
V016_NET_PROBE_HOSTS = {"instagram": "www.instagram.com", "x": "x.com", "threads": "www.threads.com",
                        "weibo": "weibo.com", "bilibili": "www.bilibili.com", "douyin": "www.douyin.com",
                        "tiktok": "www.tiktok.com", "xiaohongshu": "www.xiaohongshu.com", "youtube": "www.youtube.com",
                        "bt": "router.bittorrent.com"}
V016_ENGINES = {"instagram": "instagram_engine:InstagramEngine", "x": "x_engine:XEngine",
                "weibo": "weibo_engine:WeiboEngine", "bilibili": "bilibili_engine:BilibiliEngine",
                "tiktok": "tiktok_engine:TikTokEngine", "douyin": "douyin_engine:DouyinEngine",
                "threads": "threads_engine:ThreadsEngine", "xiaohongshu": "xiaohongshu_engine:XiaohongshuEngine",
                "youtube": "youtube_engine:YouTubeEngine"}  # v0.26.2: bt retired, engines.REGISTRY has no bt
V016_HANDLE_PLATFORMS = ("x", "tiktok", "instagram", "threads")
V016_ID_PLATFORMS = ("douyin", "bilibili", "weibo", "xiaohongshu", "youtube")
V016_PLATFORM_MODULES = {"gallery_dl.extractor.twitter": "x", "gallery_dl.extractor.tiktok": "tiktok",
                         "gallery_dl.extractor.instagram": "instagram"}
V016_LIBRARY = ("instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu", "youtube")
V016_LOGIN = ["instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu"]
V016_LABELS = ["Instagram", "X / Twitter", "Threads", "微博", "哔哩哔哩", "抖音", "TikTok", "小红书", "YouTube",
               "BT / 磁力"]  # v0.26.2: BT retired, historical label
# the theme's ``platform:<key>`` tokens of v0.16: key -> (dark, light)
V016_TOKENS = {"instagram": ("#e57ad4", "#b8338f"), "x": ("#d5d8de", "#3b3e45"), "threads": ("#a99bff", "#6c55d8"),
               "weibo": ("#ffa04d", "#b45f0c"), "bilibili": ("#5aa9ff", "#1d74d0"), "douyin": ("#3fd6e4", "#0b8c97"),
               "tiktok": ("#5ad69a", "#1b8a4f"), "xiaohongshu": ("#ff6f91", "#d12a5a"),
               "youtube": ("#ff6b5e", "#c42b1c"), "bt": ("#c9d65a", "#6a7700")}
# the names the unknown-link text of v0.16 gave them
V016_NAMED = ["Instagram", "X", "Threads", "微博", "B站", "抖音", "TikTok", "小红书", "YouTube", "磁力链接"]
BSKY_HOSTS = ("bsky.app", "main.bsky.dev", "fxbsky.app", "vxbsky.app", "cbsky.app", "bskye.app", "bskyx.app")
NEW = list(P.ADDED)                     # (v0.18: every platform added since v0.17)
V018_FIELDS = ["short_profiles", "ascii_links", "case_keys", "account_id", "eta", "auto_update", "naming", "links",
               "engine_text"]


def old_ten() -> list:
    return [p for p in P.REGISTRY if p.since < 17]


# ====================================================================== the helpers themselves
def test_declared_append_takes_an_unchanged_old_part_and_declared_keys_only():
    added = ("bluesky", "sites")
    assert declared_append(["a", "b"], ["a", "b"], added) == []
    assert declared_append(("a",), ["a", "sites"], added) == ["sites"]
    assert declared_append(["a"], ["a", "bluesky", "sites"], added) == ["bluesky", "sites"]
    assert declared_append({"a": 1}, {"a": 1, "bluesky": 2, "sites": 3}, added) == ["bluesky", "sites"]
    assert declared_append([], ["sites"], added) == ["sites"]
    bad = [(["a", "b"], ["b", "a"]), (["a"], ["a", "x"]), (["a"], ["a", "sites", "bluesky"]),
           (["a"], ["a", "sites", "sites"]), ({"a": 1}, {"a": 2}), (["a", "b"], ["a"]), (["a"], ["sites", "a"]),
           ({"a": 1}, {"a": 1, "x": 2}), ({"a": 1, "b": 2}, {"b": 2, "a": 1}), (["a"], {"a": 1}), ({"a": 1}, ["a"])]
    for old, new in bad:
        with pytest.raises(AssertionError):
            declared_append(old, new, added)
    with pytest.raises(AssertionError):
        declared_append(["a"], ["a", "bluesky"], added=("sites",))
    assert declared_append(["youtube", "bt"], ["youtube", "bt"] + NEW) == NEW      # (the default: ADDED)


def test_the_helpers_for_the_older_pins():
    assert unknown_link_v017() == worker.UNKNOWN_LINK and unknown_link_v017().startswith(V016_UNKNOWN_LINK_ACTIVE)
    assert not is_v017_host("https://x.com/nasa") and not is_v017_host("https://example.com/") and not is_v017_host("")
    assert not is_v017_host("http://[x") and not is_v017_host("https://evilbsky.app/profile/a")
    assert is_v017_host("https://bsky.app/profile/a.example") is P.BLUESKY_BUILTIN
    assert is_v017_host("fxbsky.app/profile/a.example/post/3k") is P.BLUESKY_BUILTIN
    a, b = "https://x.com/nasa", "https://x.com/esa"
    # (what v0.16 found -> what v0.17 finds)
    assert link_ends_declared(a + b, [a + b], [a, b])
    assert link_ends_declared(f"{a}；{b}", [f"{a}；{b}"], [a, b])
    assert link_ends_declared(f"{a}!", [a + "!"], [a]) and link_ends_declared(f"[{a}]", [a + "]"], [a])
    assert link_ends_declared("x.com/nasa）", ["https://x.com/nasa）"], [a])
    assert link_ends_declared("youtu.be/…", ["https://youtu.be/…"], [])
    assert link_ends_declared("（magnet:?dn=x）还有" + a, [], [a])
    # not a matter of link ends: a link from nowhere, a lost link, another link, a repeated link
    assert not link_ends_declared("nothing here", [], [a])
    assert not link_ends_declared(f"{a} {b}", [a, b], [a])
    assert not link_ends_declared(a, [a], [b]) and not link_ends_declared(a, [a], [a, a])
    assert not link_ends_declared(a, {"error": "ValueError"}, [a])


def test_the_link_end_reference_does_not_take_the_routers_word(monkeypatch):
    """``link_ends_declared`` reads the old links again with the working tree's ``extract_urls`` - but the start of
    each is checked against ``ref_link_start``, written by hand: a router that loses or cuts a clean link is not
    'declared'."""
    a, b = "https://x.com/nasa", "https://www.instagram.com/p/C_xY-12AbCd/?img_index=2"
    for clean in (a, b, "http://127.0.0.1:8080/a/b.jpg?x=1#frag", "https://example.com/a(b)c[1]",
                  "https://example.com/go?url=https://x.com/nasa", "https://x.com/中文路径/abc"):
        assert ref_link_start(clean) == clean, clean
    for old, want in ((a + b, a), (f"{a}；{b}", a), (a + "!?", a), (a + "]", a), (f"{a},magnet:?xt=urn:btih:1", a),
                      ("https://)", ""), ("https://youtu.be/…", "https://youtu.be/"), (f"{a}（官方）", a),
                      (f"{a}|备注", f"{a}|备注"), ("https://web.archive.org/web/2024/" + a,
                                               "https://web.archive.org/web/2024/")):
        assert ref_link_start(old) == want, old
    real = router.extract_urls
    for broken in (lambda t: [], lambda t: [u[:-1] for u in real(t)], lambda t: [u + "x" for u in real(t)],
                   lambda t: real(t)[:1]):
        monkeypatch.setattr(router, "extract_urls", broken)
        # (what such a router would give for the text, against what the old release gave)
        assert not link_ends_declared(a, [a], broken(a)) or broken(a) == [a]
        assert not link_ends_declared(a + b, [a + b], broken(a + b)) or broken(a + b) == [a, b]
        assert not link_ends_declared(f"{a}！", [a], broken(f"{a}！")) or broken(f"{a}！") == [a]
    monkeypatch.setattr(router, "extract_urls", real)
    assert link_ends_declared(a + b, [a + b], real(a + b)) and real(a + b) == [a, b]


# ====================================================================== C2 the descriptor
def test_descriptor_fields_in_order_and_the_careful_defaults():
    # (v0.18: nine more after failure_notice - tests/test_contracts_v018_platforms.py)
    assert [f.name for f in dataclasses.fields(P.PlatformInfo)] == V016_FIELDS + V017_FIELDS + V018_FIELDS
    p = P._p(99, "new", "新平台", "新")
    assert (p.key, p.label, p.short, p.order) == ("new", "新平台", "新", 99)
    assert (p.web, p.login, p.long, p.library, p.probe, p.kernel, p.auto_probe, p.anon_risky) == \
        (True, False, False, True, False, "own", False, False)
    assert (p.since, p.limit, p.sleep, p.bulk, p.min_cooldown, p.net_host, p.engine, p.folders, p.named, p.colors) == \
        (17, 1, 3.0, None, 0.0, "", "", "none", "", None)
    assert (p.hosts, p.domains, p.short_hosts, p.rules, p.gdl_modules, p.ytdl_modules, p.failure_notice) == \
        ((), (), (), (), (), (), True)
    assert type(p.sleep) is float and type(p.limit) is int and type(p.min_cooldown) is float
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.limit = 2
    assert P.KERNELS == ("gallery-dl", "yt-dlp", "own") and P.FOLDER_STYLES == ("handle", "account", "none")
    rule = P.LinkRule(r"/u/([^/]+)", "profile")
    assert (rule.pattern, rule.kind, rule.ident_group, rule.url_template, rule.tab, rule.lower) == \
        (r"/u/([^/]+)", "profile", 1, "", "", True)
    assert [f.name for f in dataclasses.fields(P.LinkRule)] == ["pattern", "kind", "ident_group", "url_template",
                                                               "tab", "lower", "host", "ident_template", "section"]
    assert router.LinkRule is P.LinkRule
    with pytest.raises(dataclasses.FrozenInstanceError):
        rule.kind = "single"


def test_the_ten_older_platforms_carry_the_values_of_v016():
    old = old_ten()
    assert [p.key for p in old] == V016_KEYS == [p.key for p in P.REGISTRY[:10]]
    for p in old:
        assert tuple(getattr(p, f) for f in V016_FIELDS[1:]) == V016_ROWS[p.key], p.key
    assert [p.since for p in old] == [13] * 8 + [14, 14]
    assert {p.key: p.limit for p in old} == V016_DEFAULT_LIMITS
    assert [p.key for p in old] == list(V016_DEFAULT_LIMITS)
    assert {p.key: p.sleep for p in old if p.web} == V016_DEFAULT_SLEEP and P.info("bt").sleep == 0.0
    assert all(type(p.sleep) is float and type(p.limit) is int for p in old)
    pacing = {p.key: {"gap_s": [p.bulk[0], p.bulk[1]], "daily_cap": p.bulk[2]} for p in old if p.bulk is not None}
    assert dict(pacing, **{"*": V016_BULK_PACING["*"]}) == V016_BULK_PACING
    assert {p.key: p.min_cooldown for p in old if p.min_cooldown} == V016_RATE_MIN_COOLDOWN
    # v0.26.2: retired bt's descriptor probe host is cleared; the frozen v0.14 table keeps the historical host.
    assert {p.key: p.net_host for p in old if p.key != "bt"} == {k: v for k, v in V016_NET_PROBE_HOSTS.items() if k != "bt"}
    assert P.info("bt").net_host == ""
    assert {p.key: p.engine for p in old if p.engine} == V016_ENGINES  # bt's descriptor engine stays "" (the gate owns it)
    assert P.info("bt").engine == "" and E.REGISTRY["bt"] == "bt_engine:BtEngine"  # v0.44: revived behind the gate
    assert {p.key for p in old if p.folders == "handle"} == set(V016_HANDLE_PLATFORMS)
    assert {p.key for p in old if p.folders == "account"} == set(V016_ID_PLATFORMS)
    assert [p.key for p in old if p.folders == "none"] == ["bt"]
    assert [p.named or p.label for p in old] == V016_NAMED
    assert "无法识别的链接，目前支持 " + " / ".join(V016_NAMED) == V016_UNKNOWN_LINK
    assert {p.key: p.colors for p in old} == V016_TOKENS
    assert all(p.failure_notice and p.rules == () for p in old if p.key != "bt")
    assert not P.info("bt").failure_notice  # v0.26.2: retired bt has no failure notice


def test_the_two_new_entries_follow_bt():
    assert [p.key for p in P.REGISTRY] == V016_KEYS + NEW
    assert [p.order for p in P.REGISTRY] == list(range(10 + len(NEW)))
    assert P.BLUESKY_BUILTIN is (os.environ.get("OG_V017_NO_BLUESKY", "") != "1")
    assert list(P.NEW_IN_V017) == (["bluesky", "sites"] if P.BLUESKY_BUILTIN else ["sites"])
    assert P.NEW_IN_V017 == tuple(p.key for p in P.REGISTRY if p.since == 17) and isinstance(P.NEW_IN_V017, tuple)
    s = P.info("sites")
    assert (s.label, s.short, s.web, s.login, s.long, s.library, s.probe, s.kernel, s.auto_probe, s.anon_risky) == \
        ("其他网站", "其", True, False, False, True, False, "own", False, False)
    assert (s.since, s.limit, s.sleep, s.bulk, s.min_cooldown, s.net_host, s.engine, s.folders, s.colors) == \
        (17, 1, 3.0, (15, 30, 200), 0.0, "", "sites_engine:SitesEngine", "none", None)
    assert s.failure_notice is False and (s.hosts, s.domains, s.short_hosts, s.rules) == ((), (), (), ())
    assert (s.gdl_modules, s.ytdl_modules) == ((), ())
    if not P.BLUESKY_BUILTIN:
        assert not P.is_known("bluesky")
        return
    b = P.info("bluesky")
    assert (b.label, b.short, b.web, b.login, b.long, b.library, b.probe, b.kernel, b.auto_probe, b.anon_risky) == \
        ("Bluesky", "BS", True, False, False, True, False, "gallery-dl", False, False)
    assert (b.since, b.limit, b.sleep, b.bulk, b.min_cooldown, b.net_host, b.engine, b.folders) == \
        (17, 1, 1.0, (3, 6, 0), 0.0, "bsky.app", "bluesky_engine:BlueskyEngine", "handle")
    assert b.hosts == BSKY_HOSTS and (b.domains, b.short_hosts) == ((), ()) and b.failure_notice is True
    assert (b.gdl_modules, b.ytdl_modules) == (("bluesky",), ("bluesky",))
    assert b.rules == P.BLUESKY_RULES and all(isinstance(r, P.LinkRule) for r in b.rules) and len(b.rules) >= 9


def test_the_registry_checks_itself():
    reg = P.REGISTRY
    for field in ("key", "label", "short"):
        values = [getattr(p, field) for p in reg]
        assert len(set(values)) == len(values), (field, values)
    assert all(p.order == i for i, p in enumerate(reg))
    assert all(p.kernel in P.KERNELS and p.folders in P.FOLDER_STYLES for p in reg)
    assert all(1 <= len(p.short) <= 2 for p in reg)
    for p in reg:
        assert p.limit >= 1 and p.sleep >= 0 and p.min_cooldown >= 0 and (13 <= p.since <= 18
            or (p.key == "lanzou" and p.since == 47) or (p.key in P.V048_KEYS and p.since == 48)
            or (p.key == "ctfile" and p.since == 56) or (p.key == "xunlei" and p.since == 63)
            or (p.key in P.new_in(64) and p.since == 64)), p.key  # v0.47-v0.64 platforms
        assert p.bulk is None or (len(p.bulk) == 3 and 0 <= p.bulk[0] <= p.bulk[1] and p.bulk[2] >= 0), p.key
        for group in (p.hosts, p.domains, p.short_hosts, p.rules, p.gdl_modules, p.ytdl_modules):
            assert isinstance(group, tuple), p.key
        for name in p.hosts + p.domains + p.short_hosts:
            assert name == name.lower().strip(".") and not name.startswith("www.") and "." in name, name
        # an engine that can be imported and is called after its platform (v0.26.2: retired bt has none)
        if p.engine:
            mod_name, cls_name = p.engine.split(":")
            cls = getattr(importlib.import_module(f"cozone.engines.{mod_name}"), cls_name)
            assert issubclass(cls, base.Engine), p.key
    # the careful choices of everything added since v0.17
    for p in reg:
        if p.since >= 17:
            assert (p.probe, p.auto_probe, p.long, p.limit) == (False, False, False, 1) \
                and p.login is (p.key in P.V048_KEYS), p.key  # v0.48 netdisk logins
            assert p.sleep >= 1.0 and p.bulk is not None, p.key
    assert [p.key for p in reg if not p.failure_notice] == ["bt", "sites"]  # v0.26.2: retired bt + sites


def test_no_host_is_claimed_by_two_descriptors_and_the_old_hosts_route_to_their_platform(monkeypatch):
    names = [(p, n, kind) for p in P.REGISTRY for kind in ("hosts", "domains", "short_hosts") for n in getattr(p, kind)]
    for p, n, _kind in names:
        assert P.host_owner(n) == p.key == P.host_owner("www." + n) == P.host_owner(n.upper() + "."), n
        for q in P.REGISTRY:
            if q is not p:
                assert n not in q.hosts + q.domains + q.short_hosts, (n, p.key, q.key)
                assert not any(n.endswith("." + d) for d in q.domains), (n, p.key, q.key)
    assert P.host_owner("") == P.host_owner(None) == P.host_owner("example.com") == P.host_owner("evilweibo.com") == ""
    assert P.host_owner("m.weibo.cn") == "weibo" and P.host_owner("a.b.xhslink.com") == "xiaohongshu"
    assert P.host_owner("sub.x.com") == "" and P.host_owner("sub.t.co") == "", "hosts and short hosts: that very name"
    # every host of the 10 older platforms is routed to its platform by the router's own rules - never by _by_rules
    monkeypatch.setattr(router, "_by_rules", lambda *a, **k: pytest.fail("an old platform's host reached _by_rules"))
    seen = 0
    for p, n, kind in names:
        if p.since >= 17:
            continue
        hosts = [n, "www." + n] + (["sub." + n] if kind == "domains" else [])
        for host in hosts:
            for path in ("", "/", "/someone", "/a/b/c?x=1"):
                r = router.classify(f"https://{host}{path}")
                assert r.platform.value == p.key, (host, path, r)
                seen += 1
    assert seen >= 200
    # the router's own host tables and the descriptors' say the same
    xhs, yt = P.info("xiaohongshu"), P.info("youtube")
    assert set(router.XHS_SHORT_HOSTS) == set(xhs.short_hosts) and set(router.XHS_SITE_HOSTS) <= set(xhs.domains)
    assert set(router.YT_HOSTS) == set(yt.hosts) and (router.YT_SHORT_HOST,) == yt.short_hosts


def test_host_owner_says_what_the_router_says():
    """For the descriptors' hosts and their look-alikes: the owner is the platform ``classify`` routes the host to
    ('' for an unknown link)."""
    hosts = set()
    for p in P.REGISTRY:
        for n in p.hosts + p.domains + p.short_hosts:
            hosts |= {n, "www." + n, "sub." + n, "evil" + n, n + ".evil.example", "m." + n, n.replace(".", "-")}
    hosts |= {"example.com", "localhost", "127.0.0.1", "weibo.com.cn", "twitter.co", "youtube.co.jp", "bsky.social"}
    for host in sorted(hosts):
        r = router.classify(f"https://{host}/profile/someone")
        want = "" if r.platform == Platform.UNKNOWN else r.platform.value
        assert P.host_owner(host) == want, (host, r)
    assert len(hosts) >= 200


def test_owners_tables_of_the_two_kernels():
    gdl, ytdl = P.owners("gallery-dl"), P.owners("yt-dlp")
    assert gdl == P.owners("gallery_dl") == P.owners("GALLERY-DL") and ytdl == P.owners("yt_dlp")
    assert P.owners("own") == {}
    for bad in ("", None, "ytdl", "gallery", "youtube-dl"):
        with pytest.raises(ValueError):
            P.owners(bad)
    for table in (gdl, ytdl):
        assert table["twitter"] == "x" and table["nitter"] == "x"
        for key in ("instagram", "tiktok", "weibo", "bilibili", "youtube", "xiaohongshu"):
            assert table[key] == key, key
        assert ("bluesky" in table) is P.BLUESKY_BUILTIN
        assert set(table.values()) <= set(P.keys()) and "sites" not in table.values() and "bt" not in table.values()
    # a module name belongs to one platform only (the dict could not hold two)
    for field in ("gdl_modules", "ytdl_modules"):
        listed = [m for p in P.REGISTRY for m in getattr(p, field)]
        assert len(listed) == len(set(listed)), listed
    # the modules of the bundled kernels that carry a built-in platform exist under these names
    for mod in ("gallery_dl.extractor.instagram", "gallery_dl.extractor.twitter", "gallery_dl.extractor.nitter",
                "gallery_dl.extractor.tiktok", "gallery_dl.extractor.weibo", "gallery_dl.extractor.bilibili",
                "gallery_dl.extractor.bluesky", "yt_dlp.extractor.youtube", "yt_dlp.extractor.twitter",
                "yt_dlp.extractor.tiktok", "yt_dlp.extractor.bilibili", "yt_dlp.extractor.xiaohongshu",
                "yt_dlp.extractor.bluesky"):
        assert importlib.util.find_spec(mod) is not None, mod
        name = mod.rsplit(".", 1)[1]
        if name != "bluesky" or P.BLUESKY_BUILTIN:
            assert name in (gdl if mod.startswith("gallery_dl") else ytdl), mod


# ---------------------------------------------------------------- colours
def _hue_sat(hex_colour: str) -> tuple[float, float]:
    r, g, b = (int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5))
    h, s, _v = colorsys.rgb_to_hsv(r, g, b)
    return h * 360, s


def _luminance(hex_colour: str) -> float:
    def ch(v: float) -> float:
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (ch(int(hex_colour[i:i + 2], 16) / 255) for i in (1, 3, 5))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a: str, b: str) -> float:
    la, lb = _luminance(a), _luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def test_platform_colours_are_valid_spaced_and_readable():
    from cozone.gui import theme as T

    coloured = [p for p in P.REGISTRY if p.colors is not None]
    assert [p.key for p in P.REGISTRY if p.colors is None] == ["sites"], "其他网站 is the neutral grey"
    for p in coloured:
        assert len(p.colors) == 2 and all(re.fullmatch(r"#[0-9a-f]{6}", c) for c in p.colors), p.key
    # the 10 older platforms: v0.16's tokens, which the theme still has
    for p in old_ten():
        assert (T.TOKENS["dark"][f"platform:{p.key}"], T.TOKENS["light"][f"platform:{p.key}"]) == p.colors == \
            V016_TOKENS[p.key], p.key
    # v0.18 (declared v018-bluesky-colour): instead of 18° of hue between any two, every pair a platform added since
    # v0.17 is part of differs by ΔE00 >= 14 in both themes (tests/tools/colour_delta.py; X is still a grey)
    from tests.tools import colour_delta as CD

    for i, theme in enumerate(("dark", "light")):
        for a, b in itertools.combinations(coloured, 2):
            if a.since >= 17 or b.since >= 17:
                assert CD.delta_e(a.colors[i], b.colors[i]) >= CD.MIN_DELTA_E, (theme, a.key, b.key)
        assert _hue_sat(P.info("x").colors[i])[1] < 0.15
    # a new platform's colour reads as text on the window and on a card (4.5:1) in both themes
    for p in coloured:
        if p.since >= 17:
            for i, theme in enumerate(("dark", "light")):
                for role in ("bg", "surface"):
                    assert _contrast(p.colors[i], T.TOKENS[theme][role]) >= 4.5, (p.key, theme, role)
    if P.BLUESKY_BUILTIN:
        # (v0.17.0's purple was only ΔE00 8.9 from Instagram: v0.18 draws Bluesky in a sky blue)
        assert P.info("bluesky").colors == ("#019bc2", "#016883") and P.BLUESKY_V017_COLORS == ("#d18ef6", "#872eb8")


def _dict_keys_in_source(path: Path, names: tuple) -> dict:
    """The keys of the module-level dict literals ``names`` of a source file (read, not imported)."""
    out = {}
    for node in ast.parse(path.read_text("utf-8")).body:
        target = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        if isinstance(target, ast.Name) and target.id in names and isinstance(value, ast.Dict):
            out[target.id] = [ast.literal_eval(k) for k in value.keys]
    return out


def test_the_login_tables_name_the_platforms_with_a_login():
    """The login tables stay where they were this round (login_dialog.py, cookies.py): their keys are the platforms
    whose descriptor says ``login`` - v0.16.0's 8."""
    from cozone.core import cookies as CK

    login = list(P.keys(login=True))
    assert login == V016_LOGIN + [k for k in P.V048_KEYS if P.builtin(k)] == SET.LOGIN_PLATFORMS \
        and all(P.info(k).since in (13, 48) for k in login)  # v0.48 netdisk logins
    gui = _dict_keys_in_source(ROOT / "cozone" / "gui" / "login_dialog.py",
                               ("LOGIN_URLS", "COOKIE_DOMAINS", "SESSION_KEYS"))
    assert set(gui) == {"LOGIN_URLS", "COOKIE_DOMAINS", "SESSION_KEYS"}
    for name, keys in gui.items():
        assert keys == login, name
    assert list(CK.SESSION_COOKIES) == login and list(CK.SESSION_DOMAINS) == login
    assert set(CK._CHECKERS) == {"bilibili", "xiaohongshu", "douyin"} and set(CK._CHECKERS) <= set(login)
    assert not any(P.info(k).login for k in NEW if P.info(k).since <= 18)  # v0.17/v0.18 added no login
    assert [k for k in NEW if P.info(k).login] == [k for k in P.V048_KEYS if P.builtin(k)]  # v0.48 netdisk


# ====================================================================== C3 what derives from the registry
def test_the_enum_is_the_registry_plus_unknown():
    assert [p.value for p in Platform] == [p.key for p in P.REGISTRY] + ["unknown"]
    assert [p.name for p in Platform] == [k.upper() for k in V016_KEYS + NEW] + ["UNKNOWN"]
    assert Platform.SITES.value == "sites" and Platform("sites") is Platform.SITES
    assert hasattr(Platform, "BLUESKY") is P.BLUESKY_BUILTIN
    assert list(M.PLATFORM_LABELS) == list(Platform) and M.PLATFORM_LABELS[Platform.SITES] == "其他网站"
    assert list(M.PLATFORM_LABELS.values()) == V016_LABELS + [P.label(k) for k in NEW] + ["未知"]
    assert M.LONG_PLATFORMS == ("bt",)


def test_the_old_lists_only_gain_the_new_keys():
    assert declared_append(V016_LIBRARY, M.LIBRARY_PLATFORMS) == NEW and isinstance(M.LIBRARY_PLATFORMS, tuple)
    assert declared_append(V016_LIBRARY, R.PLATFORMS) == NEW
    assert declared_append(V016_LIBRARY, SET.PLATFORMS) == NEW and isinstance(SET.PLATFORMS, list)
    assert SET.LOGIN_PLATFORMS == V016_LOGIN + [k for k in P.V048_KEYS if P.builtin(k)]  # v0.48 netdisk
    assert M._V013_FOLDERS == frozenset(V016_LIBRARY[:-1]) == R._OLD_PLATFORMS
    assert M.NEW_FOLDERS == frozenset(NEW) and R._V016_PLATFORMS == V016_LIBRARY
    # folders named after the handle / found by the account id
    handle = [k for k in NEW if P.info(k).folders == "handle"]
    assert declared_append(V016_HANDLE_PLATFORMS, R.HANDLE_PLATFORMS) == handle == [
        k for k in ("bluesky", "pinterest", "twitch", "tumblr") if P.builtin(k)]
    assert declared_append(V016_ID_PLATFORMS, accounts.ID_PLATFORMS) == [k for k in ("niconico",) if P.builtin(k)]
    assert isinstance(accounts.ID_PLATFORMS, tuple)
    assert accounts.account_key("bluesky", "did:plc:x") == "" and accounts.account_key("sites", "a") == ""
    # the network gate's hosts, the engines, the per-platform gallery-dl modules
    assert declared_append(V016_NET_PROBE_HOSTS, TS.NET_PROBE_HOSTS) == [k for k in NEW if P.info(k).net_host]
    assert TS.net_target("sites") == () and "sites" not in TS.NET_PROBE_HOSTS
    assert declared_append(V016_ENGINES, E.REGISTRY, added=["bt"] + list(P.ADDED)) == ["bt"] + list(P.ADDED)
    assert all(E.REGISTRY[p.key] == p.engine for p in P.REGISTRY if p.engine)  # bt's descriptor engine stays ""
    assert E.REGISTRY["bt"] == "bt_engine:BtEngine"  # v0.44: revived behind the single-point policy gate
    # (v0.18: and the gallery-dl platforms of v0.18)
    new_modules = [f"gallery_dl.extractor.{k}" for k in ("bluesky", "pinterest", "tumblr", "pixiv") if P.builtin(k)]
    assert declared_append(V016_PLATFORM_MODULES, gdl_compat.PLATFORM_MODULES, added=new_modules) == new_modules
    # no login: the tasks of the new platforms never end as 需要登录 / 需要验证
    assert declared_append(["youtube", "bt"], [p.value for p in Platform if TS.no_login(p.value)]) == \
        [k for k in NEW if k not in P.V048_KEYS]  # v0.48 netdisk platforms carry a login
    assert worker.UNKNOWN_LINK == unknown_link_v017()
    assert worker.UNKNOWN_LINK == V016_UNKNOWN_LINK_ACTIVE + "".join(f" / {P.info(k).named or P.info(k).label}" for k in NEW)


def test_the_handle_list_of_the_subscriptions_window_is_relocates():
    from cozone.gui import mw_subscriptions as MS

    assert MS.HANDLE_PLATFORMS is R.HANDLE_PLATFORMS
    assert MS.SubscriptionsMixin._relink_ask("x", "profile", "a", "b") == MS.RELINK_ASK
    if P.BLUESKY_BUILTIN:
        assert MS.SubscriptionsMixin._relink_ask("bluesky", "profile", "a.example", "b.example") == MS.RELINK_ASK


def test_the_settings_and_scheduler_tables_take_the_new_platforms_from_the_descriptor():
    """The other half of C3 (the settings / scheduler tables): for the 10 older platforms v0.16's literals, for the new
    ones the descriptor's ``limit`` / ``sleep`` / ``bulk`` / ``min_cooldown``."""
    assert declared_append(V016_DEFAULT_LIMITS, SET.DEFAULT_LIMITS) == NEW
    assert declared_append(V016_DEFAULT_SLEEP, SET.DEFAULT_SLEEP) == [k for k in NEW if P.info(k).web]
    assert all(SET.DEFAULT_LIMITS[p.key] == p.limit for p in P.REGISTRY)
    assert all(SET.DEFAULT_SLEEP[p.key] == p.sleep for p in P.REGISTRY if p.web) and "bt" not in SET.DEFAULT_SLEEP
    pacing = dict(SET.DEFAULT_BULK_PACING)
    assert {k: pacing.pop(k) for k in V016_BULK_PACING} == V016_BULK_PACING
    assert pacing == {p.key: {"gap_s": [p.bulk[0], p.bulk[1]], "daily_cap": p.bulk[2]}
                      for p in P.REGISTRY if p.since >= 17 and p.bulk is not None}
    assert S.RATE_MIN_COOLDOWN == {p.key: p.min_cooldown for p in P.REGISTRY if p.min_cooldown} == \
        V016_RATE_MIN_COOLDOWN
    s = SET.Settings()
    assert all(s.limits[k] == 1 for k in NEW) and s.sleep["sites"] == 3.0


# ---------------------------------------------------------------- platform folders
V013_8 = frozenset(V016_LIBRARY[:-1])


def v016_folder_of(parts) -> str:
    """``models.platform_folder_of`` as v0.16.0 had it."""
    low = [str(p).lower() for p in parts]
    for p in reversed(low):
        if p in V013_8:
            return p
    return "youtube" if "youtube" in low else ""


def v016_platform_of(folder) -> str:
    """``relocate.platform_of`` as v0.16.0 had it."""
    parts = os.path.normpath(os.path.abspath(str(folder))).split(os.sep)
    if parts[-1].lower() in V013_8 and not any(p.lower() in V013_8 for p in parts[:-1]):
        return ""
    return v016_folder_of(parts[:-1])


def v016_is_platform_folder(folder) -> bool:
    """``relocate._is_platform_folder`` as v0.16.0 had it."""
    parts = os.path.normpath(os.path.abspath(str(folder))).split(os.sep)
    return parts[-1].lower() in V016_LIBRARY and v016_folder_of(parts) == parts[-1].lower()


def folder_corpus() -> list:
    names = list(V016_LIBRARY) + ["bt", "sites", "bluesky", "SITES", "Bluesky", "YouTube", "X", "nasa", "UP主", "其他",
                                  "tumblr.com", "合集_x"]
    corpus = [list(c) for n in (1, 2, 3) for c in itertools.product(names, repeat=n)]
    rnd = random.Random(17)
    corpus += [[rnd.choice(names) for _ in range(rnd.randint(1, 6))] for _ in range(20000)]
    return corpus


@pytest.mark.parametrize("path,root,want,without", [
    ("D:\\dl\\sites\\tumblr.com\\x", "D:\\dl", "sites", "x"),           # 其他网站, not X's author
    ("D:\\dl\\sites\\tumblr.com", "D:\\dl", "sites", ""),
    ("D:\\dl\\sites", "D:\\dl", "sites", ""),
    ("D:\\dl\\x\\sites", "D:\\dl", "x", "x"),                           # X's author 「sites」
    ("D:\\sites\\dl\\x\\a", "D:\\sites\\dl", "x", "x"),                 # a folder named sites holds the download dir
    ("D:\\sites\\dl\\x\\a", "D:\\dl", "x", "x"),                        # not below that root at all
    ("D:\\dl\\bluesky\\youtube.bsky.social", "D:\\dl", "bluesky", ""),
    ("D:\\dl\\bluesky\\x\\sub", "D:\\dl", "bluesky", "x"),
    ("D:\\dl\\youtube\\bluesky", "D:\\dl", "youtube", "youtube"),       # YouTube's channel 「bluesky」
    ("d:\\DL\\Sites\\a", "D:\\dl", "sites", ""),                        # any case
    ("D:\\dl\\sites\\a", "D:\\dl\\", "sites", ""),
    ("D:\\dl\\sites\\a", "D:/dl", "sites", ""),
    ("D:\\sites\\a", "D:\\", "sites", ""),                              # the download dir is a drive
    ("\\\\nas\\share\\dl\\sites\\a", "\\\\nas\\share\\dl", "sites", ""),
    ("D:\\dl\\instagram\\nasa", "D:\\dl", "instagram", "instagram"),
    ("D:\\dl\\bt\\sites", "D:\\dl", "", ""),
    ("D:\\dl2\\sites\\a", "D:\\dl", "", ""),                            # another folder that starts alike
    ("D:\\dl", "D:\\dl", "", ""),
])
def test_platform_folder_of_with_the_download_dir(path, root, want, without):
    parts = os.path.normpath(path).split(os.sep)
    if not P.BLUESKY_BUILTIN and want == "bluesky":
        want = without
    assert M.platform_folder_of(parts, root) == want
    assert M.platform_folder_of(parts) == M.platform_folder_of(parts, None) == without
    assert M.platform_folder_of(parts, "") == without
    assert without == v016_folder_of(parts)


def test_platform_folders_without_the_download_dir_are_v016s():
    corpus = folder_corpus()
    assert len(corpus) >= 24000
    root, changed = "D:\\dl", 0
    for c in corpus:
        want = v016_folder_of(c)
        assert M.platform_folder_of(c) == want, c
        assert M.platform_folder_of(c, root) == want, (c, "not below the download dir: v0.16's answer")
        full = ["D:", "dl"] + c
        new = full[2].lower() if full[2].lower() in M.NEW_FOLDERS else v016_folder_of(full)
        assert M.platform_folder_of(full, root) == new, full
        assert M.platform_folder_of(full) == v016_folder_of(full), full
        changed += new != v016_folder_of(full)
    assert changed >= 1500, "the corpus has paths below <root>\\sites and <root>\\bluesky"


def test_relocate_judges_folders_as_v016_without_the_download_dir():
    root = "D:\\dl"
    for c in folder_corpus()[::3]:
        folder = "D:\\" + "\\".join(c)
        assert R.platform_of(folder) == v016_platform_of(folder), folder
        assert R._is_platform_folder(folder) == v016_is_platform_folder(folder), folder
        above = [p.lower() for p in reversed(c[:-1]) if p.lower() in V016_LIBRARY]
        assert R._platforms_above(folder) == above, folder
        # with the download dir: only what is inside <root>\sites / <root>\bluesky is judged anew
        inside = "D:\\dl\\" + "\\".join(c)
        first = c[0].lower() if len(c) > 1 and c[0].lower() in M.NEW_FOLDERS else ""
        assert R.platform_of(inside, root) == (first or v016_platform_of(inside)), inside
        own = len(c) == 1 and c[0].lower() in M.NEW_FOLDERS
        assert R._is_platform_folder(inside, root) == (own or (not first and v016_is_platform_folder(inside))), inside
    assert R.platform_of("D:\\dl\\sites\\tumblr.com\\x", root) == "sites" and R.platform_of("D:\\dl\\sites", root) == ""
    assert R._platforms_above("D:\\dl\\sites\\tumblr.com\\x", root) == ["sites"]
    assert R._platforms_above("D:\\dl\\x\\sites\\a", root) == ["x"]
    for fn in (R.platform_of, R._is_platform_folder, R._platforms_above):
        assert list(inspect.signature(fn).parameters) == ["folder", "root"]
        assert inspect.signature(fn).parameters["root"].default is None
    assert inspect.signature(R.busy_reason).parameters["root"].default is None
    assert list(inspect.signature(R.rename_folder).parameters) == ["lib", "old_dir", "new_dir", "running", "prepare",
                                                                  "root"]
    assert inspect.signature(R.rename_folder).parameters["root"].default is None
    assert list(inspect.signature(M.platform_folder_of).parameters) == ["parts", "root"]


def test_rename_folder_knows_the_new_platform_folders_only_with_the_download_dir(og_tmp):
    root = og_tmp / "dl"
    new_folder = NEW[0]                     # bluesky (else the first one of v0.18; sites while all are switched off)
    for sub in ("sites", new_folder + "/alice", "x/sites", new_folder + "/bob"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    # with the download dir <root>\sites is a platform folder; an author of X called sites is not
    assert R.rename_folder(None, root / "sites", root / "sites2", root=str(root)) == (False, "平台文件夹不能改名")
    assert (root / "sites").is_dir() and not (root / "sites2").exists()
    ok, _msg = R.rename_folder(None, root / "x" / "sites", root / "x" / "sites_old", root=str(root))
    assert ok and (root / "x" / "sites_old").is_dir()
    if new_folder == "sites":                               # (Bluesky off: nothing inside <root>\sites is renamed)
        pytest.skip("relocate.WHY_SITES_RENAME refuses every rename inside <root>\\sites (test_v017_platform_wiring)")
    # a fallback name below a new platform folder is refused like below an old one
    ok, msg = R.rename_folder(None, root / new_folder / "alice", root / new_folder / "其他", root=str(root))
    assert not ok and "程序自己用的文件夹名" in msg
    # a running task of that platform that has no folder yet holds the rename; another platform's does not
    busy = R.rename_folder(None, root / new_folder / "alice", root / new_folder / "alice2",
                           running=lambda: [(new_folder, "")], root=str(root))
    assert busy[0] is False and "正在运行" in busy[1]
    ok, _msg = R.rename_folder(None, root / new_folder / "alice", root / new_folder / "alice2",
                               running=lambda: [("instagram", "")], root=str(root))
    assert ok and (root / new_folder / "alice2").is_dir()
    # without it: v0.16 - no platform folder above, so any running task without a folder holds the rename, and
    # <root>\sites is a folder like any other
    busy = R.rename_folder(None, root / new_folder / "bob", root / new_folder / "bob2",
                           running=lambda: [("instagram", "")])
    assert busy[0] is False and "Instagram" in busy[1]
    ok, _msg = R.rename_folder(None, root / "sites", root / "sites2")
    assert ok and (root / "sites2").is_dir()


def test_the_deleted_works_window_reads_the_platform_with_the_download_dir():
    from cozone.gui import library_dialog as LD

    rec = {"folder": "D:\\dl\\sites\\tumblr.com\\x", "names": ["20260101_abc_1.jpg"], "key": "abc", "time": ""}
    assert LD._DeletedDialog._row_text(rec, "D:\\dl")[0] == "其他网站"
    assert LD._DeletedDialog._row_text(rec)[0] == LD._DeletedDialog._row_text(rec, "")[0] == "tumblr.com"
    old = {"folder": "D:\\dl\\x\\sites", "names": ["20260101_abc_1.jpg"], "key": "abc", "time": ""}
    assert LD._DeletedDialog._row_text(old, "D:\\dl")[0] == LD._DeletedDialog._row_text(old)[0] == "X / Twitter"
    assert list(inspect.signature(LD._DeletedModel.set_records).parameters) == ["self", "records", "root"]


# ---------------------------------------------------------------- gdl_compat, the log pruning thread
def test_sites_names_exist_in_the_bundled_kernels_and_stay_out_of_the_update_test():
    assert set(gdl_compat.SITES_NAMES) == {"gallery_dl.extractor", "gallery_dl.extractor.common", "yt_dlp.extractor",
                                           "yt_dlp.extractor.common", "yt_dlp.extractor.lazy_extractors"}
    assert gdl_compat.SITES_NAMES["yt_dlp.extractor"] == ("gen_extractor_classes",)
    assert set(gdl_compat.SITES_NAMES["yt_dlp.extractor.common"]) == {
        "InfoExtractor.suitable", "InfoExtractor.working", "InfoExtractor.ie_key", "InfoExtractor.IE_NAME"}
    assert set(gdl_compat.SITES_NAMES['gallery_dl.extractor.common']) == {
        'Extractor.category', 'Extractor.subcategory'}
    assert gdl_compat.SITES_NAMES["yt_dlp.extractor.lazy_extractors"] == ("GenericIE._module",)
    assert "find" in gdl_compat.SITES_NAMES["gallery_dl.extractor"]
    assert gdl_compat.missing_names(gdl_compat.SITES_NAMES) == []
    assert gdl_compat.missing_names({"yt_dlp.extractor": ("no_such_name",)}) == ["yt_dlp.extractor.no_such_name"]
    # never part of what an update is refused for
    assert set(gdl_compat.TABLES) == {"gallery_dl", "yt_dlp"}
    assert "yt_dlp.extractor.lazy_extractors" not in gdl_compat.TABLES["yt_dlp"]
    assert "gen_extractor_classes" not in gdl_compat.TABLES["yt_dlp"].get("yt_dlp.extractor", ())
    assert "Extractor.category" not in gdl_compat.TABLES["gallery_dl"]["gallery_dl.extractor.common"]
    assert not any(t is gdl_compat.SITES_NAMES for t in gdl_compat.TABLES.values())


def test_prune_logs_async_returns_the_thread_that_prunes(fresh_appdata, monkeypatch):
    old = SET.logs_dir() / "2000-01-01"
    old.mkdir(parents=True)
    (old / "a.log").write_text("x", "utf-8")
    os.utime(old, (946684800, 946684800))
    keep = SET.logs_dir() / "today"
    keep.mkdir()
    t = TS.prune_logs_async()
    assert isinstance(t, threading.Thread) and t.daemon and t.name == "og-prune-logs"
    t.join(10)
    assert not t.is_alive() and not old.exists() and keep.is_dir()
    seen = []
    monkeypatch.setattr(TS, "prune_logs", lambda days=14: seen.append((days, threading.current_thread().name)))
    TS.prune_logs_async(days=3).join(10)
    assert seen == [(3, "og-prune-logs")], "the module's prune_logs, on the thread"
    assert list(inspect.signature(TS.prune_logs_async).parameters) == ["days"]


# ====================================================================== C5 其他网站: the interface
def test_sites_verdicts_and_the_match_record():
    assert sites.VERDICTS == ("ok", "undecided", "unsupported", "owned", "login", "broken")
    assert [f.name for f in dataclasses.fields(sites.SiteMatch)] == ["url", "verdict", "site", "kernel", "kind",
                                                                    "owner", "reason", "extractor"]     # (v0.18 C5)
    m = sites.SiteMatch("https://example.com/a", "ok")
    assert (m.site, m.kernel, m.kind, m.owner, m.reason) == ("", "", "single", "", "")
    with pytest.raises(dataclasses.FrozenInstanceError):
        m.verdict = "owned"
    assert sites.SiteMatch("u", "ok", site="tumblr.com", kernel="gallery-dl").label() == "其他网站·tumblr.com"
    assert sites.SiteMatch("u", "undecided", site="tumblr.com").label() == "其他网站·判断中…"
    for verdict in ("unsupported", "owned", "login", "broken"):
        refused = sites.SiteMatch("u", verdict, reason="不支持的网站：example.com")
        assert refused.label() == "⚠ 不支持的网站：example.com"
    assert sites.SITES == "sites" == Platform.SITES.value
    for fn, params in ((sites.match, ["url"]), (sites.match_cached, ["url"]), (sites.loaded, []),
                       (sites.route, ["url", "m"]), (sites.child_reason, ["url"]), (sites.ytdl_allowed, []),
                       (sites.ytdl_match_filter, ["info"]), (sites.registrable_domain, ["host"])):
        assert list(inspect.signature(fn).parameters) == params, fn.__name__
    assert inspect.signature(sites.route).parameters["m"].default is None


@pytest.mark.parametrize("host,want", [
    ("www.tumblr.com", "tumblr.com"), ("blog.tumblr.com", "tumblr.com"), ("tumblr.com", "tumblr.com"),
    ("m.weibo.cn", "weibo.cn"), ("www.nicovideo.jp", "nicovideo.jp"), ("a.b.c.example.org", "example.org"),
    ("www.example.co.jp", "example.co.jp"), ("m.example.com.cn", "example.com.cn"), ("x.ne.jp", "x.ne.jp"),
    ("shop.example.or.jp", "example.or.jp"), ("www.bbc.co.uk", "bbc.co.uk"), ("a.example.ac.uk", "example.ac.uk"),
    ("www.example.go.kr", "example.go.kr"), ("a.b.net.cn", "b.net.cn"), ("a.b.org.tw", "b.org.tw"),
    ("a.co.example", "co.example"), ("a.b.io", "b.io"), ("WWW.Example.COM.", "example.com"),
    ("localhost", "localhost"), ("127.0.0.1", "127.0.0.1"), ("m.com", "m.com"), ("www.com", "www.com"),
    ("", ""), (None, ""),
])
def test_registrable_domain(host, want):
    assert sites.registrable_domain(host) == want


def test_the_contract_stub_answers_undecided_and_loads_nothing():
    """(The contract stub's test, rewritten by the 其他网站 group with the matcher.)  Offline answers load nothing;
    the first real judgement loads the kernels once in the calling thread; the answers are cached per link; yt-dlp
    is limited to the extractors of no built-in platform.  (v0.18: Tumblr is a built-in platform now - DeviantArt
    stands for a site of gallery-dl.)"""
    url = "https://www.deviantart.com/someone/art/some-title-123456789"
    sites._reset_for_tests()
    try:
        assert sites.loaded() is False and sites.match_cached(url) is None
        assert sites.match_cached("https://x.com/nasa").verdict == "owned" and sites.loaded() is False
        for m in (sites.match(url), sites.match(" " + url + " ")):
            assert isinstance(m, sites.SiteMatch)
            assert (m.url, m.verdict, m.site, m.kernel, m.kind) == (url, "ok", "deviantart.com", "gallery-dl",
                                                                    "single")
        assert sites.loaded() is True and sites.match_cached(url) == sites.match(url)
        bad = sites.match("http://[x")
        assert (bad.verdict, bad.site, bad.reason) == ("unsupported", "", sites.REASON_BAD_LINK)
        allowed = sites.ytdl_allowed()
        assert allowed[:2] == ["default", "-generic"] and "-youtube" in allowed and "-vimeo" not in allowed
        assert sites.ytdl_match_filter({"extractor_key": "Youtube"}) == \
            "已跳过指向其他平台的链接（内置平台「YouTube」的链接）：Youtube"
        assert sites.ytdl_match_filter({"extractor_key": "Vimeo", "webpage_url": "https://vimeo.com/1"}) is None
    finally:
        sites._reset_for_tests()


def test_sites_route_is_a_sites_route_keyed_by_the_link():
    url = "https://www.deviantart.com/someone/art/some-title-123/"          # (v0.18: Tumblr is built in now)
    r = sites.route(url)
    assert r == router.Route(url, Platform.SITES, LinkKind.SINGLE, "")
    assert r.key() == r.legacy_key() == "https://www.deviantart.com/someone/art/some-title-123" == TS._url_key(url), \
        "v0.16's unknown key"
    assert sites.route("www.deviantart.com/a").url == "https://www.deviantart.com/a"
    ok = sites.SiteMatch(url, "ok", site="deviantart.com", kernel="gallery-dl", kind="profile")
    assert sites.route(url, ok) == router.Route(url, Platform.SITES, LinkKind.PROFILE, "")
    assert sites.route(url, sites.SiteMatch(url, "undecided", kind="no-such-kind")).kind == LinkKind.SINGLE
    for verdict in ("unsupported", "owned", "login", "broken"):
        assert sites.route(url, sites.SiteMatch(url, verdict, reason="x")) is None
    # a link of a built-in platform is never a 其他网站 task, whatever the verdict says
    assert sites.route("https://x.com/nasa") is None and sites.route("https://x.com/nasa", ok) is None
    assert sites.route("magnet:?xt=urn:btih:" + "a" * 40) is None
    assert sites.route("http://[x").platform == Platform.SITES, "a link that cannot be parsed: the engine refuses it"


@pytest.mark.parametrize("url,want", [
    ("https://www.instagram.com/p/AbC/", "内置平台「Instagram」的链接"),
    ("https://scontent-nrt1-1.cdninstagram.com/v/t51/1.jpg", sites.REASON_META),
    ("https://instagr.am/p/AbC/", sites.REASON_META),
    ("https://www.facebook.com/someone/videos/1", sites.REASON_META),
    ("https://m.facebook.com/x", sites.REASON_META), ("https://mbasic.facebook.com/x", sites.REASON_META),
    ("https://fb.com/x", sites.REASON_META), ("https://fb.watch/abc/", sites.REASON_META),
    ("https://video.xx.fbcdn.net/v/1.mp4", sites.REASON_META),
    ("https://x.com/someone/status/1", "内置平台「X / Twitter」的链接"),
    ("https://t.co/abc", "内置平台「X / Twitter」的链接"),
    ("https://www.youtube.com/watch?v=xxxxxxxxxxx", "内置平台「YouTube」的链接"),
    ("ytdl:https://www.youtube.com/watch?v=xxxxxxxxxxx", "内置平台「YouTube」的链接"),
    ("YTDL:https://youtu.be/xxxxxxxxxxx", "内置平台「YouTube」的链接"),
    ("https://www.threads.com/@someone", "内置平台「Threads」的链接"),
    ("https://www.tiktok.com/@someone", "内置平台「TikTok」的链接"),
    ("https://www.douyin.com/video/1", "内置平台「抖音」的链接"),
    ("https://weibo.com/u/1", "内置平台「微博」的链接"),
    ("https://www.bilibili.com/video/BV1xx411c7mD", "内置平台「哔哩哔哩」的链接"),
    ("https://www.xiaohongshu.com/explore/0123456789abcdef01234567", "内置平台「小红书」的链接"),
    ("magnet:?xt=urn:btih:" + "a" * 40, "内置平台「BT / 磁力」的链接"),
    ("http://[x", sites.REASON_BAD_LINK), ("", sites.REASON_BAD_LINK), (None, sites.REASON_BAD_LINK),
    ("https://www.deviantart.com/someone/art/x-1", ""), ("https://i.imgur.com/a.jpg", ""),
    ("ytdl:https://vimeo.com/1", ""),
    ("https://notfacebook.com/x", ""), ("https://facebook.com.example/x", ""), ("https://evilinstagram.com/x", ""),
])
def test_child_reason_refuses_built_in_platforms_and_the_meta_family(url, want):
    assert sites.child_reason(url) == want
    assert isinstance(sites.child_reason(url), str)


def test_child_reason_for_bluesky_follows_the_switch():
    got = sites.child_reason("https://bsky.app/profile/someone.example/post/3k")
    assert got == ("内置平台「Bluesky」的链接" if P.BLUESKY_BUILTIN else "")
    # (v0.18: the platforms of v0.18 follow their switches the same way)
    for key, url in (("niconico", "https://www.nicovideo.jp/watch/sm9"), ("pinterest", "https://www.pinterest.jp/pin/1/"),
                     ("twitch", "https://www.twitch.tv/videos/1"), ("tumblr", "https://www.tumblr.com/someone/1")):
        assert sites.child_reason(url) == (f"内置平台「{P.label(key)}」的链接" if P.builtin(key) else ""), key
    assert set(sites.META_DOMAINS) == {"facebook.com", "fb.com", "fb.watch", "instagr.am", "cdninstagram.com",
                                       "fbcdn.net"}
    assert sites.is_meta("M.Facebook.com") and not sites.is_meta("facebook.com.example") and not sites.is_meta("")


# ---------------------------------------------------------------- the worker and the engine stubs
def _run(monkeypatch, url: str, platform: str, engine=None, kind: str = "single") -> tuple[list, list]:
    """``(events, engine calls)`` of run_worker for a task of ``platform``; ``engine`` None = no engine may start."""
    calls: list = []

    class Recorder(base.Engine):
        name = "recorder"

        def run(self, spec, em):
            calls.append((spec.platform, spec.url, spec.kind))

    def get(p):
        if engine is None:
            pytest.fail(f"an engine was started for {url}: {p}")
        calls.append(p)
        return Recorder() if engine == "record" else engine

    monkeypatch.setattr(E, "get_engine", get)
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url=url, platform=platform, kind=kind, out_dir="."), Emitter(buf))
    return [parse_line(line) for line in buf.getvalue().splitlines()], calls


@pytest.mark.parametrize("verdict,kind", [("ok", "single"), ("undecided", "single"), ("ok", "profile")])
def test_the_worker_hands_a_sites_task_to_the_sites_engine(monkeypatch, verdict, kind):
    url = "https://www.deviantart.com/someone/art/some-title-123"          # (v0.18: Tumblr is built in now)
    asked: list = []
    monkeypatch.setattr(sites, "match", lambda u: asked.append(u) or sites.SiteMatch(
        u, verdict, site="deviantart.com", kernel="gallery-dl" if verdict == "ok" else "", kind=kind))
    evs, calls = _run(monkeypatch, url, "sites", engine="record")
    assert asked == [url] and calls == ["sites", ("sites", url, kind)]
    assert not [e for e in evs if e["t"] == "error"]
    label = {"single": "单个", "profile": "主页"}[kind]
    assert any(e["t"] == "log" and e["msg"].startswith(f"识别为 其他网站 · {label}") for e in evs)
    assert evs[-1]["t"] == "done"


def test_a_sites_task_the_matcher_refuses_ends_before_any_engine(monkeypatch):
    url = "https://www.example.com/video/1"
    reason = "不支持的网站：example.com（如果这是分享短链接，请在浏览器打开后复制完整链接）"
    monkeypatch.setattr(sites, "match", lambda u: sites.SiteMatch(u, "unsupported", site="example.com", reason=reason))
    evs, calls = _run(monkeypatch, url, "sites")
    err = [e for e in evs if e["t"] == "error"]
    assert calls == [] and len(err) == 1
    assert (err[0]["msg"], err[0]["kind"], err[0]["need_login"]) == (reason, "permanent", False)
    assert evs[-1] == {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}
    # a refusal without a text still says something
    monkeypatch.setattr(sites, "match", lambda u: sites.SiteMatch(u, "login"))
    evs, _calls = _run(monkeypatch, url, "sites")
    assert [e["msg"] for e in evs if e["t"] == "error"] == [worker.SITES_REFUSED]


@pytest.mark.parametrize("platform", ["unknown", "x", "instagram", ""])
def test_an_unknown_link_of_any_other_task_still_ends_with_the_unknown_link_text(monkeypatch, platform):
    monkeypatch.setattr(sites, "match", lambda u: pytest.fail("only a 其他网站 task asks the matcher"))
    evs, calls = _run(monkeypatch, "https://www.example.com/video/1", platform)
    err = [e for e in evs if e["t"] == "error"]
    assert calls == [] and [(e["msg"], e["kind"]) for e in err] == [(worker.UNKNOWN_LINK, "permanent")]


@pytest.mark.parametrize("url,label", [
    ("https://x.com/someone/status/1700000000000000001", "X / Twitter"),
    ("https://www.instagram.com/nasa/", "Instagram"),
    ("https://b23.tv/AbCdEfG", "哔哩哔哩"),                 # (a share short link: refused before it is resolved)
])
def test_a_sites_task_whose_link_a_built_in_platform_routes_ends_before_any_engine(monkeypatch, url, label):
    """The scheduler counts such a task as 其他网站: that platform's engine would run outside its own slot, pacing and
    holds.  The window never makes one (``sites.route`` gives None); a list edited by hand could."""
    monkeypatch.setattr(sites, "match", lambda u: pytest.fail("the router took the link"))
    monkeypatch.setattr(worker, "resolve_short", lambda *a, **k: pytest.fail("no request for a refused task"))
    evs, calls = _run(monkeypatch, url, "sites")
    err = [e for e in evs if e["t"] == "error"]
    assert calls == [] and [(e["msg"], e["kind"]) for e in err] == [
        (worker.SITES_BUILTIN.format(label=label), "permanent")]
    assert "重新粘贴" in worker.SITES_BUILTIN
    # the same link as a task of its own platform runs that platform's engine, as ever
    if "b23.tv" not in url:
        own = {"X / Twitter": "x", "Instagram": "instagram"}[label]
        evs, calls = _run(monkeypatch, url, own, engine="record")
        assert calls[0] == own and not [e for e in evs if e["t"] == "error"]


def test_the_two_engine_stubs_end_a_task_at_once(monkeypatch):
    """(The contract stubs' test, rewritten by the 其他网站 group with the two engines.)  Both are registered; a link
    either one cannot take ends PERMANENT at once, before any request."""
    from cozone.engines import bluesky_engine, sites_engine

    assert E.REGISTRY["sites"] == "sites_engine:SitesEngine"
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    eng = sites_engine.SitesEngine()
    assert isinstance(eng, base.Engine) and eng.name == "sites"
    spec = TaskSpec(url="https://www.example.com/page", platform="sites", kind="single", out_dir=".")
    with pytest.raises(PermanentError) as err:
        eng.run(spec, Emitter(io.StringIO()))
    assert str(err.value) == "不支持的网站：example.com（如果这是分享短链接，请在浏览器打开后复制完整链接）"
    assert isinstance(E.get_engine("sites"), sites_engine.SitesEngine)
    if P.BLUESKY_BUILTIN:
        eng = E.get_engine("bluesky")
        assert isinstance(eng, bluesky_engine.BlueskyEngine) and eng.name == "bluesky"
        spec = TaskSpec(url="https://bsky.app/search?q=x", platform="bluesky", kind="unknown", out_dir=".")
        with pytest.raises(PermanentError):
            eng.run(spec, Emitter(io.StringIO()))
    else:
        with pytest.raises(ValueError):
            E.get_engine("bluesky")
    # through the worker: PERMANENT, no retry, nothing fetched
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url="https://www.example.com/page", platform="sites", kind="single", out_dir="."),
                      Emitter(buf))
    err = [e for e in map(parse_line, buf.getvalue().splitlines()) if e and e["t"] == "error"]
    assert [e["kind"] for e in err] == ["permanent"] and err[0]["msg"].startswith("不支持的网站：example.com")
    assert IN_DEVELOPMENT not in err[0]["msg"]


# ====================================================================== child interpreters
_SWITCH_OFF = r"""
import json, sys
from cozone.core import platforms as P, models as M, router, relocate as R, task_state as TS, worker, sites
from cozone.core import settings as SET
from cozone import engines as E
from cozone.engines import gdl_compat
from cozone.gui import theme as T
from cozone.gui import task_model as TM
r = router.classify("https://bsky.app/profile/someone.example")
out = {
    "builtin": P.BLUESKY_BUILTIN, "keys": [p.key for p in P.REGISTRY], "orders": [p.order for p in P.REGISTRY],
    "new": list(P.NEW_IN_V017), "enum": [p.value for p in M.Platform], "has_member": hasattr(M.Platform, "BLUESKY"),
    "labels": [k.value for k in M.PLATFORM_LABELS], "library": list(M.LIBRARY_PLATFORMS),
    "new_folders": sorted(M.NEW_FOLDERS), "route": [r.platform.value, r.kind.value, r.ident],
    "ruled": len(router._RULED),
    "host_owner": P.host_owner("bsky.app"), "owners": sorted(set(P.owners("gallery-dl").values())),
    "engines": list(E.REGISTRY), "net": list(TS.NET_PROBE_HOSTS), "handle": list(R.HANDLE_PLATFORMS),
    "modules": list(gdl_compat.PLATFORM_MODULES), "unknown_link": worker.UNKNOWN_LINK,
    "child": sites.child_reason("https://bsky.app/profile/someone.example"),
    "sites_route": getattr(sites.route("https://bsky.app/profile/someone.example"), "platform", None),
    "limits": list(SET.DEFAULT_LIMITS), "sleep": list(SET.DEFAULT_SLEEP), "platforms": list(SET.PLATFORMS),
    "tokens": sorted(k for k in T.TOKENS["dark"] if k.startswith("platform:")),
    "tokens_light": sorted(k for k in T.TOKENS["light"] if k.startswith("platform:")),
    "colors": list(TM.PLATFORM_COLORS),
    "folder": M.platform_folder_of(["D:", "dl", "bluesky", "a"], "D:\\dl"),
    "folder_sites": M.platform_folder_of(["D:", "dl", "sites", "a"], "D:\\dl"),
}
print("@@" + json.dumps(out, ensure_ascii=False))
"""


def _child(code: str, og_tmp, child_env, **env) -> dict:
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=str(og_tmp),
                       env=child_env(og_tmp / "appdata", **env), capture_output=True, timeout=180)
    out = p.stdout.decode("utf-8", "replace")
    assert p.returncode == 0 and "@@" in out, out + p.stderr.decode("utf-8", "replace")
    return json.loads(out.split("@@", 1)[1])


def test_with_bluesky_switched_off_everything_derived_goes_with_it(og_tmp, child_env):
    # (v0.18: the platforms of v0.18 switched off too - tests/test_contracts_v018_platforms.py has them)
    got = _child(_SWITCH_OFF, og_tmp, child_env, OG_V017_NO_BLUESKY="1", OG_V018_OFF="all", OG_V047_OFF="lanzou", OG_V048_OFF="all")
    old = V016_KEYS
    extra = list(P.EXTRA_NETDISK_KEYS) + [k for k in P.new_in(64) if k not in P.EXTRA_NETDISK_KEYS]
    assert got["builtin"] is False and got["keys"] == old + extra + ["sites"] and got["orders"] == list(range(len(old) + len(extra) + 1))
    assert got["new"] == ["sites"] and got["enum"] == old + extra + ["sites", "unknown"] == got["labels"]
    assert got["has_member"] is False
    assert got["library"] == list(V016_LIBRARY) + extra + ["sites"] and got["new_folders"] == sorted(extra + ["sites"])
    assert got["route"] == ["unknown", "unknown", ""] and got["ruled"] == len(extra), "bsky.app is an unknown link"
    assert got["host_owner"] == "" and "bluesky" not in got["owners"] and got["child"] == ""
    assert got["sites_route"] == "sites", "bsky.app links are 其他网站's"
    assert got["engines"] == list(V016_ENGINES) + ["bt"] + extra + ["sites"]
    assert got["net"] == list(V016_NET_PROBE_HOSTS) + extra
    assert got["handle"] == list(V016_HANDLE_PLATFORMS) and got["modules"] == list(V016_PLATFORM_MODULES) + ["gallery_dl.extractor.pixiv"]
    assert got["unknown_link"] == V016_UNKNOWN_LINK_ACTIVE + "".join(f" / {V017_LINK_NAMES[k]}" for k in extra) + " / 其他网站"
    assert got["limits"] == list(V016_DEFAULT_LIMITS) + extra + ["sites"]
    assert got["sleep"] == list(V016_DEFAULT_SLEEP) + extra + ["sites"]
    assert got["platforms"] == list(V016_LIBRARY) + extra + ["sites"]
    want_tokens = sorted(f"platform:{k}" for k in old + extra + ["sites"])
    assert got["tokens"] == want_tokens == got["tokens_light"] and got["colors"] == old[:9] + ["bt"] + extra + ["sites"]
    assert got["folder"] == "" and got["folder_sites"] == "sites"


def test_with_the_switch_on_the_child_sees_bluesky(og_tmp, child_env):
    got = _child(_SWITCH_OFF, og_tmp, child_env, OG_V017_NO_BLUESKY="", OG_V018_OFF="all", OG_V047_OFF="lanzou", OG_V048_OFF="all")
    extra = list(P.EXTRA_NETDISK_KEYS) + [k for k in P.new_in(64) if k not in P.EXTRA_NETDISK_KEYS]
    assert got["builtin"] is True and got["keys"] == V016_KEYS + ["bluesky"] + extra + ["sites"]
    assert got["enum"] == V016_KEYS + ["bluesky"] + extra + ["sites", "unknown"] and got["has_member"] is True
    assert got["route"] == ["bluesky", "profile", "someone.example"] and got["ruled"] == 1 + len(extra)
    assert got["host_owner"] == "bluesky" and got["child"] == "内置平台「Bluesky」的链接" and got["sites_route"] is None
    assert "platform:bluesky" in got["tokens"] and "platform:bluesky" in got["tokens_light"]
    assert got["folder"] == "bluesky" and got["unknown_link"] == (
        V016_UNKNOWN_LINK_ACTIVE + " / Bluesky" + "".join(f" / {V017_LINK_NAMES[k]}" for k in extra) + " / 其他网站"
    )


_GUI_IMPORTS = r"""
import json, sys
import cozone.gui.main_window                  # the whole GUI import chain
from cozone.core import platforms, models, router, relocate, task_state, worker, sites
from cozone import engines
from cozone.engines import accounts, gdl_compat
url = "https://www.tumblr.com/someone/123"
sites.match_cached(url); sites.loaded(); sites.route(url)      # (never sites.match: that one may load the kernels)
sites.child_reason("https://www.instagram.com/p/AbC/"); sites.registrable_domain("www.tumblr.com")
router.safe_classify("http://[x"); router.extract_urls(url + url); router.classify("https://bsky.app/profile/a.example")
platforms.owners("yt-dlp"); platforms.host_owner("bsky.app")
kernels = sorted({m.split(".")[0] for m in sys.modules} & {"gallery_dl", "yt_dlp"})
print("@@" + json.dumps({"kernels": kernels, "sites": "cozone.core.sites" in sys.modules}))
"""


def test_the_gui_process_imports_neither_gallery_dl_nor_yt_dlp(og_tmp, child_env):
    """The rule of C5: the matcher's kernels are imported in a worker thread or in the download process only - the
    GUI's import chain and what the GUI thread may call of 其他网站 (everything but ``sites.match``) load neither."""
    got = _child(_GUI_IMPORTS, og_tmp, child_env)
    assert got == {"kernels": [], "sites": True}
