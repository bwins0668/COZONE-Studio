"""v0.18 contract step, the router (C3, K2): offline.

* ``ROUTES`` / ``_owner`` / ``classify``: a magnet link first; else the platform the host belongs to (the first in
  registry order with the host among its ``hosts`` / ``short_hosts``, or among its ``domains`` or below one) routes
  the link with its function (the 9 older web platforms) or its rules; else an UNKNOWN link.
  tests/test_v018_route_corpus.py proves that the older platforms route as in v0.17.0.
* ``_by_rules`` (``LinkRule.host`` / ``ident_template`` / ``section``, kind 'short', named groups), with a made-up
  platform; every rule of the registry is well formed.
* the link table of niconico / Pinterest / Twitch / Tumblr (with their switch off: unknown links, as in v0.17), their
  keys, and ``Route.legacy_key`` keeping the case of a ``case_keys`` platform's ident.
* what stays: the ``X_RESERVED`` line (the pins plant a change in it), the signatures of ``classify`` /
  ``safe_classify`` / ``unsupported_tab`` / ``_by_rules``.
"""
from __future__ import annotations

import inspect
import json
import re
import string
import subprocess
import sys
from pathlib import Path

import pytest

from cozone.core import platforms as P
from cozone.core import router
from cozone.core import subscriptions as SUBS
from cozone.core import task_state as TS
from cozone.core import worker
from cozone.core.models import LinkKind, Platform
from cozone.core.router import ROUTES, Route, classify

ROOT = Path(__file__).resolve().parent.parent
OLDER_WEB = ("instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu", "youtube")
H = "0123456789abcdef0123456789abcdef01234567"


def _owner_by_the_letter(host: str) -> str:
    """C3's rule written out with ``_is`` (the reference ``router._owner`` is compared with)."""
    for p in P.REGISTRY:
        if host in p.hosts or host in p.short_hosts or router._is(host, *p.domains):
            return p.key
    return ""


# ====================================================================== (a) the dispatch
def test_routes_holds_the_older_web_platforms_and_nothing_else():
    assert tuple(ROUTES) == OLDER_WEB
    assert set(ROUTES) == {p.key for p in P.REGISTRY if p.web and p.since <= 14}
    assert ROUTES["youtube"] is router._youtube
    for key, fn in ROUTES.items():
        assert list(inspect.signature(fn).parameters) == ["url", "host", "parts", "q"], key
        assert fn.__name__ == ("_youtube" if key == "youtube" else f"_route_{key}")
        assert not P.info(key).rules, f"{key}: a platform has its function or its rules, not both"


def test_every_platform_with_hosts_has_a_way_to_be_routed():
    """The 「加一个平台」 rule of the router: a platform that owns hosts has a function in ROUTES or rules."""
    for p in P.REGISTRY:
        if p.hosts or p.short_hosts or p.domains:
            assert p.key in ROUTES or p.rules, p.key
        else:
            assert p.key not in ROUTES and not p.rules, p.key
    assert [k for k, *_ in router._CLAIMS] == [p.key for p in P.REGISTRY if p.hosts or p.short_hosts or p.domains]


def test_owner_is_c3s_rule_and_never_host_owner(monkeypatch):
    names = []
    for p in P.REGISTRY:
        names += list(p.hosts) + list(p.short_hosts) + list(p.domains)
    hosts = set(names)
    for n in names:
        hosts |= {"a." + n, "a.b." + n, n + ".", "www." + n, "evil" + n, n + ".evil.com", n.upper(), "-" + n}
    hosts |= {"", ".", "com", "localhost", "127.0.0.1", "[::1]", "x.com..", "..x.com", "ｘ.com"}
    for h in sorted(hosts):
        assert router._owner(h) == _owner_by_the_letter(h), h
    for p in P.REGISTRY:
        for n in p.hosts + p.short_hosts:
            assert router._owner(n) == p.key, n
        for d in p.domains:
            assert router._owner(d) == router._owner("m." + d) == router._owner("a.b." + d) == p.key, d
    # no trailing dot is dropped, nor a second 'www.' (platforms.host_owner drops both: not used for routing)
    assert router._owner("x.com.") == "" and router._owner("www.x.com") == "" and router._owner("sub.t.co") == ""
    assert classify("https://x.com./nasa").platform == classify("https://www.www.x.com/nasa").platform \
        == Platform.UNKNOWN
    assert classify("https://www.x.com/nasa").platform == Platform.X        # (_host drops one 'www.')
    monkeypatch.setattr(P, "host_owner", lambda *a, **k: pytest.fail("routing asked platforms.host_owner"))
    for u in ("https://x.com/nasa", "https://bsky.app/profile/a.example", "https://example.com/a", "t.co/abc",
              "https://www.nicovideo.jp/watch/sm9", "https://pin.it/abc", "https://staff.tumblr.com/"):
        classify(u)


def test_the_order_of_classify():
    # a magnet link first, whatever it holds
    r = classify(f"magnet:?xt=urn:btih:{H}&tr=https://x.com/nasa&ws=https://www.instagram.com/p/AbC/")
    assert (r.platform, r.kind, r.ident) == (Platform.BT, LinkKind.SINGLE, H)
    assert classify("magnet:?dn=no-hash").tab == router.BAD_MAGNET
    # no scheme: https:// in front
    assert classify("x.com/nasa") == Route("https://x.com/nasa", Platform.X, LinkKind.PROFILE, "nasa")
    assert classify("  t.co/abc ") == Route("https://t.co/abc", Platform.X, LinkKind.SHORT)
    # a host no platform owns: unknown; a host of a ruled platform no rule names: that platform's unknown link
    assert classify("https://example.com/profile/a") == Route("https://example.com/profile/a", Platform.UNKNOWN,
                                                              LinkKind.UNKNOWN)
    if P.builtin("bluesky"):
        assert classify("https://bsky.app/starter-pack/a/b") == Route("https://bsky.app/starter-pack/a/b",
                                                                      Platform.BLUESKY, LinkKind.UNKNOWN)
    # each older platform's short-link host is looked at first, as before
    assert classify("https://t.cn/A6abc").kind == classify("https://b23.tv/BV1").kind == LinkKind.SHORT
    assert classify("https://v.douyin.com/iRN/").kind == classify("https://vm.tiktok.com/ZM/").kind == LinkKind.SHORT
    assert classify("http://xhslink.com/o/8w").kind == classify("https://a.b.xhslink.cn/x").kind == LinkKind.SHORT
    # an older platform's host never reaches the rules
    assert router._by_rules("https://x.com/nasa", "x.com", ["nasa"], {}) is None
    with pytest.raises(ValueError):
        classify("http://[x")


def test_the_signatures_that_stay():
    def params(fn):
        return [(p.name, p.default) for p in inspect.signature(fn).parameters.values()]

    assert params(router.classify) == [("url", inspect.Parameter.empty)]
    assert params(router.safe_classify) == [("url", inspect.Parameter.empty)]
    assert params(router.unsupported_tab) == [("url", inspect.Parameter.empty)]
    assert [n for n, _d in params(router._by_rules)] == ["url", "host", "parts", "q"]
    assert [f.name for f in router.Route.__dataclass_fields__.values()] == ["url", "platform", "kind", "ident", "tab",
                                                                           "list_id", "section"]


def test_the_x_reserved_line_stays_as_it_was():
    """tests/test_v014_pins.py and tests/test_v016_pins.py plant their change in this line (``MUTANTS``)."""
    text = (ROOT / "cozone" / "core" / "router.py").read_text("utf-8")
    line = ('X_RESERVED = {"i", "home", "explore", "search", "notifications", "messages", "settings", "compose", '
            '"hashtag", "intent", "share"}')
    assert text.count('X_RESERVED = {"i", "home",') == 1 and line + "\n" in text
    assert classify("https://x.com/home").kind == LinkKind.UNKNOWN and router._route_x.__globals__ is vars(router)


# ====================================================================== (b) the rule mechanism
def _made_up(monkeypatch, rules):
    desc = P._p(99, "made_up", "虚构", "虚", hosts=("site.example",), domains=("site.example",), rules=rules)
    compiled = tuple((r, re.compile(r.pattern), LinkKind(r.kind)) for r in rules)
    monkeypatch.setattr(router, "_RULED", ((Platform.SITES, desc, compiled),))     # (any member stands in)
    return Platform.SITES


def test_host_rules_named_groups_templates_and_sections(monkeypatch):
    rules = (
        P.LinkRule(r"/.+", "short", 0, host=r"s\.site\.example"),
        P.LinkRule(r"/(?P<id>\d+)", "single", 0, "https://site.example/{user}/{id}",
                   host=r"(?P<user>[a-z]+)\.site\.example", ident_template="{user}:{id}"),
        P.LinkRule(r"/p(?:/(?P<user>[^/]+))?", "profile", 0, "https://site.example/p/{user}",
                   host=r"(?P<user>[a-z]+)\.site\.example", ident_template="{user}"),
        P.LinkRule(r"/u/(?P<user>[^/]+)/(\w+)", "collection", 0, "https://site.example{0}#{2}",
                   ident_template="{1}/{user}/{2}", section="albums"),
        P.LinkRule(r"/u/(?P<user>[^/]+)", "profile", 0, ident_template="{user}", lower=False),
        P.LinkRule(r"/x(?P<opt>/y)?", "single", 0, "https://site.example/x{opt}", ident_template="x{opt}"),
        P.LinkRule(r"/old/([^/]+)", "single", 1, "https://site.example/old/{1}"),
    )
    plat = _made_up(monkeypatch, rules)
    # a host rule is tried only on the hosts its pattern matches as a whole; kind 'short' is a SHORT link
    assert classify("https://s.site.example/abc") == Route("https://s.site.example/abc", plat, LinkKind.SHORT)
    assert LinkKind(rules[0].kind) is LinkKind.SHORT
    assert classify("https://WWW.Alice.Site.Example/42?x=1") == Route(
        "https://site.example/alice/42", plat, LinkKind.SINGLE, "alice:42")
    assert classify("https://site.example/42") == Route("https://site.example/42", plat, LinkKind.UNKNOWN)
    assert classify("https://bob-2.site.example/42").kind == LinkKind.UNKNOWN, "a host pattern matches as a whole"
    # the named groups of host and path are merged: the path's wins where both took part, '' where none did
    assert classify("https://carol.site.example/p/Dave") == Route("https://site.example/p/Dave", plat,
                                                                 LinkKind.PROFILE, "dave")
    assert classify("https://carol.site.example/p") == Route("https://site.example/p/carol", plat,
                                                            LinkKind.PROFILE, "carol")
    # numbered groups ({0} the path) and named ones in both templates; section is Route.section
    assert classify("https://site.example/u/Bob/Best") == Route("https://site.example/u/Bob/Best#Best", plat,
                                                               LinkKind.COLLECTION, "bob/bob/best", section="albums")
    assert classify("https://site.example/u/Bob") == Route("https://site.example/u/Bob", plat, LinkKind.PROFILE,
                                                          "Bob")
    assert classify("https://site.example/x") == Route("https://site.example/x", plat, LinkKind.SINGLE, "x")
    assert classify("https://site.example/x/y") == Route("https://site.example/x/y", plat, LinkKind.SINGLE, "x/y")
    # a v0.17 rule (ident_group, no host, no ident_template) reads as before
    assert classify("https://site.example/old/AbC") == Route("https://site.example/old/AbC", plat, LinkKind.SINGLE,
                                                            "abc")
    assert classify("https://sub.site.example/old/AbC").ident == "abc"
    assert classify("https://evilsite.example/old/AbC").platform == Platform.UNKNOWN


def test_legacy_key_keeps_the_case_of_case_keys_platforms(monkeypatch):
    assert router._CASE_KEYS == frozenset({"youtube"} | {p.key for p in P.REGISTRY if p.case_keys})
    assert Route("u", Platform.YOUTUBE, LinkKind.SINGLE, "dQw4w9WgXcQ").key() == "youtube:single:dQw4w9WgXcQ"
    assert Route("u", Platform.X, LinkKind.SINGLE, "AbC").legacy_key() == "x:single:abc"
    assert Route("u", Platform.BILIBILI, LinkKind.COLLECTION, "2", list_id="Season:1").key() == \
        "bilibili:collection:2:season:1"
    for p in P.REGISTRY:
        if p.key in ("bt", "sites"):
            continue
        r = Route("u", Platform(p.key), LinkKind.SINGLE, "AbC")
        assert r.key() == r.legacy_key() == f"{p.key}:single:" + ("AbC" if p.key in router._CASE_KEYS else "abc")
    monkeypatch.setattr(router, "_CASE_KEYS", frozenset({"youtube", "sites"}))
    assert Route("u", Platform.SITES, LinkKind.PROFILE, "Bob").key() == "sites:profile:Bob"
    assert Route("https://A.example/B/", Platform.SITES, LinkKind.PROFILE).key() == "https://a.example/b"


def test_every_rule_of_the_registry_is_well_formed():
    kinds = {k.value for k in LinkKind}
    for p in P.REGISTRY:
        for r in p.rules:
            where = (p.key, r.pattern, r.host)
            rx = re.compile(r.pattern)
            hx = re.compile(r.host) if r.host else None
            assert r.kind in kinds and isinstance(r.tab, str) and isinstance(r.section, str), where
            assert 0 <= r.ident_group <= rx.groups, where
            names = set(rx.groupindex) | (set(hx.groupindex) if hx else set())
            for tpl in (r.url_template, r.ident_template):
                for _text, field, _spec, _conv in string.Formatter().parse(tpl):
                    if field is not None:
                        assert (field.isdigit() and int(field) <= rx.groups) or field in names, (where, field)
            if r.url_template:
                assert r.url_template.startswith("https://"), where
            if r.kind in ("short", "unknown"):
                assert r.ident_group == 0 and not r.ident_template, (where, "no ident for these")
        compiled = [e for e in router._RULED if e[0].value == p.key]
        assert len(compiled) == (1 if p.rules else 0) and (not p.rules or len(compiled[0][2]) == len(p.rules))


# ====================================================================== (c) the platforms of v0.18
NICO, PIN, TW, TUM = "https://www.nicovideo.jp", "https://www.pinterest.com", "https://www.twitch.tv", \
    "https://www.tumblr.com"
NICO_LOGIN, NICO_MY = "静画（需要登录）", "我的页面（需要登录）"
TW_PLAYER = "播放器链接（请粘贴 twitch.tv/videos/… 链接）"
# (link, platform, kind, ident, tab, section, Route.url) - the scouts' 48 links (og\v018_platforms\rules_proto.py)
# and a few more; Route.url '' = the link as it was pasted
TABLE = [
    # ---- niconico
    (NICO + "/watch/sm9", "niconico", "single", "sm9", "", "", NICO + "/watch/sm9"),
    ("https://nico.ms/sm9", "niconico", "single", "sm9", "", "", NICO + "/watch/sm9"),
    ("https://sp.nicovideo.jp/watch/sm9", "niconico", "single", "sm9", "", "", NICO + "/watch/sm9"),
    (NICO + "/watch/so38016254", "niconico", "single", "so38016254", "", "", NICO + "/watch/so38016254"),
    (NICO + "/user/12345", "niconico", "profile", "12345", "", "", NICO + "/user/12345/video"),
    (NICO + "/user/12345/video", "niconico", "profile", "12345", "", "", NICO + "/user/12345/video"),
    (NICO + "/user/12345/mylist/678", "niconico", "collection", "mylist/678", "", "", NICO + "/mylist/678"),
    (NICO + "/mylist/678", "niconico", "collection", "mylist/678", "", "", NICO + "/mylist/678"),
    (NICO + "/series/123", "niconico", "collection", "series/123", "", "", NICO + "/series/123"),
    (NICO + "/user/12345/series/123", "niconico", "collection", "series/123", "", "", NICO + "/series/123"),
    ("https://live.nicovideo.jp/watch/lv123", "niconico", "unknown", "", "直播", "", ""),
    ("https://live2.nicovideo.jp/watch/lv123", "niconico", "unknown", "", "直播", "", ""),
    (NICO + "/tag/VOCALOID", "niconico", "unknown", "", "标签", "", ""),
    (NICO + "/search/abc", "niconico", "unknown", "", "搜索", "", ""),
    ("https://seiga.nicovideo.jp/seiga/im123", "niconico", "unknown", "", NICO_LOGIN, "", ""),
    (NICO + "/shorts/sm9", "niconico", "single", "sm9", "", "", NICO + "/watch/sm9"),
    (NICO + "/my/history", "niconico", "unknown", "", NICO_MY, "", ""),
    ("https://nico.ms/lv123", "niconico", "short", "", "", "", ""),
    (NICO + "/", "niconico", "unknown", "", "", "", ""),
    # ---- Twitch
    (TW + "/videos/123456789", "twitch", "single", "123456789", "", "", TW + "/videos/123456789"),
    ("https://m.twitch.tv/videos/123456789", "twitch", "single", "123456789", "", "", TW + "/videos/123456789"),
    ("https://clips.twitch.tv/SomeFunnySlug-abc", "twitch", "single", "SomeFunnySlug-abc", "", "",
     "https://clips.twitch.tv/SomeFunnySlug-abc"),
    (TW + "/someone/clip/SomeFunnySlug-abc", "twitch", "single", "SomeFunnySlug-abc", "", "",
     "https://clips.twitch.tv/SomeFunnySlug-abc"),
    (TW + "/someone/v/123", "twitch", "single", "123", "", "", TW + "/videos/123"),
    (TW + "/someone/videos", "twitch", "profile", "someone", "", "videos", ""),
    (TW + "/someone/videos?filter=archives", "twitch", "profile", "someone", "", "videos", ""),
    (TW + "/someone/clips", "twitch", "collection", "someone/clips", "", "", TW + "/someone/clips"),
    (TW + "/someone", "twitch", "unknown", "", "直播", "", ""),
    (TW + "/collections/abcdEF123", "twitch", "collection", "collection/abcdEF123", "", "",
     TW + "/collections/abcdEF123"),
    ("https://player.twitch.tv/?video=v123", "twitch", "unknown", "", TW_PLAYER, "", ""),
    (TW + "/directory", "twitch", "unknown", "", "", "", ""),
    (TW + "/someone/about", "twitch", "unknown", "", "", "", ""),
    # ---- Pinterest
    (PIN + "/pin/123456789012345678/", "pinterest", "single", "123456789012345678", "", "",
     PIN + "/pin/123456789012345678/"),
    ("https://pin.it/abcde", "pinterest", "short", "", "", "", ""),
    (PIN + "/url_shortener/abc123/redirect/", "pinterest", "short", "", "", "", ""),
    (PIN + "/someone/", "pinterest", "profile", "someone", "", "", PIN + "/someone/"),
    (PIN + "/someone/_saved/", "pinterest", "profile", "someone", "", "", PIN + "/someone/"),
    ("https://www.pinterest.jp/someone/board-name/", "pinterest", "collection", "someone/board-name", "", "",
     PIN + "/someone/board-name/"),
    (PIN + "/someone/board-name/section-name/", "pinterest", "collection", "someone/board-name/section-name", "",
     "", PIN + "/someone/board-name/section-name/"),
    (PIN + "/someone/pins/", "pinterest", "profile", "someone", "", "pins", PIN + "/someone/pins/"),
    (PIN + "/someone/_created/", "pinterest", "profile", "someone", "", "created", PIN + "/someone/_created/"),
    ("https://jp.pinterest.com/pin/123456789/", "pinterest", "single", "123456789", "", "", PIN + "/pin/123456789/"),
    (PIN + "/search/pins/?q=cat", "pinterest", "unknown", "", "搜索", "", ""),
    ("https://www.pinterest.co.uk/someone/board/", "pinterest", "collection", "someone/board", "", "",
     PIN + "/someone/board/"),
    ("https://www.pinterest.jp/hanako/お気に入り/", "pinterest", "collection", "hanako/お気に入り", "", "",
     PIN + "/hanako/お気に入り/"),
    (PIN + "/ideas/cats/123/", "pinterest", "unknown", "", "", "", ""),
    # ---- Tumblr
    ("https://staff.tumblr.com/", "tumblr", "profile", "staff", "", "", TUM + "/staff"),
    ("https://staff.tumblr.com/archive", "tumblr", "profile", "staff", "", "", TUM + "/staff"),
    ("https://staff.tumblr.com/post/123456789", "tumblr", "single", "123456789", "", "", TUM + "/staff/123456789"),
    (TUM + "/staff", "tumblr", "profile", "staff", "", "", TUM + "/staff"),
    (TUM + "/staff/123456789/some-slug", "tumblr", "single", "123456789", "", "", TUM + "/staff/123456789"),
    ("https://staff.tumblr.com/tagged/art", "tumblr", "unknown", "", "标签", "", ""),
    ("https://staff.tumblr.com/likes", "tumblr", "unknown", "", "喜欢", "", ""),
    (TUM + "/likes", "tumblr", "unknown", "", "喜欢", "", ""),
    (TUM + "/search/cats", "tumblr", "unknown", "", "搜索 / 标签", "", ""),
    (TUM + "/dashboard", "tumblr", "unknown", "", "首页 / 关注动态", "", ""),
    (TUM + "/tagged/cats", "tumblr", "unknown", "", "搜索 / 标签", "", ""),
    (TUM + "/blog/view/staff/123456789", "tumblr", "single", "123456789", "", "", TUM + "/staff/123456789"),
    ("https://tmblr.co/ZxYw1a2b3c4", "tumblr", "short", "", "", "", ""),
    ("https://64.media.tumblr.com/abc/s640x960/x.jpg", "tumblr", "unknown", "", "", "", ""),
    (TUM + "/explore", "tumblr", "unknown", "", "", "", ""),
]


@pytest.mark.parametrize("row", TABLE, ids=[r[0].split("//")[-1][:48] for r in TABLE])
def test_the_link_table_of_the_new_platforms(row):
    link, key, kind, ident, tab, section, url = row
    r = classify(link)
    if not P.builtin(key):                      # (switched off: its links are 「其他网站」's, as in v0.17)
        assert r == Route(link, Platform.UNKNOWN, LinkKind.UNKNOWN)
        return
    assert (r.platform.value, r.kind.value, r.ident, r.tab, r.section, r.url, r.list_id) == \
        (key, kind, ident, tab, section, url or link, "")
    assert router.unsupported_tab(link) == tab and router.safe_classify(link) == r
    err = worker.tab_error(r)
    assert (err is None) == (not tab) and (not tab or f"「{tab}」" in str(err))
    if ident:
        want = f"{key}:{kind}:" + (ident if P.info(key).case_keys else ident.lower())
        assert r.key() == r.legacy_key() == want == SUBS.sub_key(link) == TS._url_key(link) == SUBS.legacy_key(link)
        assert classify(r.url) == r, "the rewritten link routes to itself"
    else:
        assert r.key() == link.strip().rstrip("/").lower()


def test_the_scouts_48_links_are_in_the_table():
    from_scouts = [r for r in TABLE if r[0] not in {
        "https://nico.ms/lv123", NICO + "/", "https://live2.nicovideo.jp/watch/lv123", TW + "/someone/v/123",
        TW + "/directory", TW + "/someone/about", PIN + "/url_shortener/abc123/redirect/", PIN + "/someone/_saved/",
        "https://www.pinterest.jp/hanako/お気に入り/", PIN + "/ideas/cats/123/", "https://staff.tumblr.com/archive",
        "https://64.media.tumblr.com/abc/s640x960/x.jpg", TUM + "/explore"}]
    assert len(from_scouts) == 48 and len({r[0] for r in TABLE}) == len(TABLE)
    assert {r[1] for r in TABLE} == set(P.V018_KEYS)


def _key(link: str) -> str:
    return classify(link).key()


@pytest.mark.skipif(not P.builtin("niconico"), reason="niconico is switched off")
def test_niconico_keys():
    assert _key("https://nico.ms/sm9") == _key(NICO + "/watch/sm9") == _key("nicovideo.jp/shorts/sm9") == \
        _key("https://sp.nicovideo.jp/watch/sm9?ref=x") == "niconico:single:sm9"
    assert _key(NICO + "/mylist/678") == _key(NICO + "/user/1/mylist/678") == "niconico:collection:mylist/678"
    assert _key(NICO + "/series/678") == "niconico:collection:series/678" != _key(NICO + "/mylist/678")
    assert _key(NICO + "/user/678") == _key(NICO + "/user/678/video") == "niconico:profile:678"
    assert len({_key(NICO + p) for p in ("/user/678", "/mylist/678", "/series/678", "/watch/sm678")}) == 4


@pytest.mark.skipif(not P.builtin("pinterest"), reason="Pinterest is switched off")
def test_pinterest_keys():
    assert _key("https://www.pinterest.jp/pin/1") == _key(PIN + "/pin/1/") == _key("https://jp.pinterest.com/pin/1") \
        == _key("pinterest.com.au/pin/1/?utm=1") == "pinterest:single:1"
    assert _key(PIN + "/Someone/Board/") == _key("https://www.pinterest.de/someone/board") == \
        "pinterest:collection:someone/board"
    assert _key(PIN + "/someone/") == _key(PIN + "/someone/pins/") == _key(PIN + "/someone/_created/") == \
        "pinterest:profile:someone", "a section is no part of the key"
    for host in ("pinterest.example", "evilpinterest.com", "pinterest.com.evil.com", "pinterest.cn"):
        assert classify(f"https://{host}/pin/1").platform == Platform.UNKNOWN, host


@pytest.mark.skipif(not P.builtin("twitch"), reason="Twitch is switched off")
def test_twitch_keys_keep_the_case_of_a_clip_slug():
    assert _key("https://clips.twitch.tv/AwkwardHelplessSalamander") == \
        _key(TW + "/someone/clip/AwkwardHelplessSalamander?filter=clips") == \
        "twitch:single:AwkwardHelplessSalamander"
    assert _key("https://clips.twitch.tv/awkwardhelplesssalamander") != \
        _key("https://clips.twitch.tv/AwkwardHelplessSalamander")
    assert _key(TW + "/someone/v/42") == _key(TW + "/videos/42") == _key("https://m.twitch.tv/videos/42") == \
        "twitch:single:42"
    assert _key(TW + "/SomeOne/videos") == _key(TW + "/someone/videos?filter=all") == "twitch:profile:someone"
    assert _key(TW + "/collections/AbC") == "twitch:collection:collection/AbC"


@pytest.mark.skipif(not P.builtin("tumblr"), reason="Tumblr is switched off")
def test_tumblr_keys():
    assert _key("https://staff.tumblr.com/post/1/slug") == _key(TUM + "/staff/1") == \
        _key(TUM + "/blog/view/staff/1") == "tumblr:single:1"
    assert _key("https://staff.tumblr.com") == _key(TUM + "/staff/") == "tumblr:profile:staff"
    assert _key("https://www.staff.tumblr.com/post/1") == "tumblr:single:1", "(_host drops one 'www.')"
    assert classify("https://api.tumblr.com/").kind == classify("https://assets.tumblr.com/").kind == \
        LinkKind.UNKNOWN, "no blog of that name"


# ====================================================================== (d) the switches, in a child
_CHILD = r"""
import json, sys
from cozone.core import platforms as P
from cozone.core.router import classify
links = json.loads(open(sys.argv[1], encoding="utf-8").read())
def f(r):
    return [r.url, r.platform.value, r.kind.value, r.ident, r.tab, r.list_id, r.section, r.key(), r.legacy_key()]
out = {"registry": [p.key for p in P.REGISTRY], "routes": {u: f(classify(u)) for u in links}}
open(sys.argv[2], "w", encoding="utf-8").write(json.dumps(out, ensure_ascii=False))
print("@@K2 done")
"""
OLD_LINKS = ["https://www.instagram.com/nasa/", "https://x.com/NASA/status/1", "t.co/abc", "https://t.cn/A6abc",
             "https://www.threads.com/@zuck", "https://weibo.com/u/1234567890", "https://space.bilibili.com/2/dynamic",
             "https://b23.tv/BV1", "https://www.douyin.com/user/MS4wLjABAAAA-abc?showTab=like",
             "https://www.tiktok.com/@nasa/video/77", "http://xhslink.com/o/8w",
             "https://www.youtube.com/@LinusTechTips/videos", "https://youtu.be/dQw4w9WgXcQ",
             "https://bsky.app/profile/a.example/post/3k", f"magnet:?xt=urn:btih:{H}", "https://example.com/a",
             "https://www.tumblr.com.evil.com/a", "https://nicovideo.jp./watch/sm9"]


def _child_routes(og_tmp: Path, child_env, **env) -> dict:
    links = OLD_LINKS + [r[0] for r in TABLE]
    src, dst = og_tmp / "links.json", og_tmp / f"out_{len(list(og_tmp.iterdir()))}.json"
    src.write_text(json.dumps(links, ensure_ascii=False), "utf-8")
    home = og_tmp / "home"
    home.mkdir(exist_ok=True)
    e = child_env(home, LOCALAPPDATA=str(home), USERPROFILE=str(home), **env)
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", _CHILD, str(src), str(dst)], cwd=str(ROOT), env=e,
                       capture_output=True, timeout=120)
    text = p.stdout.decode("utf-8", "replace") + p.stderr.decode("utf-8", "replace")
    assert p.returncode == 0 and "@@K2 done" in text, text[-3000:]
    return json.loads(dst.read_text("utf-8"))


@pytest.mark.parametrize("off,no_bluesky", [("all", ""), ("twitch,tumblr", ""), ("all", "1")])
def test_with_the_switches_off_the_new_hosts_are_unknown_and_the_old_ones_unchanged(og_tmp, child_env, off,
                                                                                     no_bluesky):
    env = {"OG_V018_OFF": off, "OG_V017_NO_BLUESKY": no_bluesky}
    got = _child_routes(og_tmp, child_env, **env)
    gone = set(P.V018_KEYS) if off == "all" else set(off.split(","))
    assert not gone & set(got["registry"]) and got["registry"][-1] == "sites"
    for link, key, *_rest in TABLE:
        o = got["routes"][link]
        if key in gone or P.V018_ON.get(key) is not True:          # (off in the child: its env or the code switch)
            assert o[1:3] == ["unknown", "unknown"] and o[0] == link and o[7] == link.strip().rstrip("/").lower(), \
                (link, o)
        elif not P.builtin(key):
            continue        # (switched off here by this run's own OG_V018_OFF, on in the child: no route to compare)
        else:
            r = classify(link)
            assert o == [r.url, r.platform.value, r.kind.value, r.ident, r.tab, r.list_id, r.section, r.key(),
                         r.legacy_key()], link
    for link in OLD_LINKS:
        r = classify(link)
        want = [r.url, r.platform.value, r.kind.value, r.ident, r.tab, r.list_id, r.section, r.key(), r.legacy_key()]
        if no_bluesky and "bsky.app" in link:
            assert got["routes"][link][1] == "unknown", link
        else:
            assert got["routes"][link] == want, link
