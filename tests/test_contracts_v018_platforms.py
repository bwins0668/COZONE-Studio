"""v0.18 contract step, part K1: the platform descriptor, the enum and the four new entries (C1, C2, C9): offline.

* C1  core/platforms.py: nine more descriptor fields and three more ``LinkRule`` fields; the 12 entries of v0.17
  keep every v0.17 value (compared with v0.17.0's own values below) and write the new fields out with what v0.17
  did; niconico / Pinterest / Twitch / Tumblr between Bluesky and 其他网站; Bluesky's new colour (declared
  v018-bluesky-colour: v0.17.0 was released with the purple); the switches ``V018_ON`` / ``OG_V018_OFF`` /
  ``builtin``; ``NEW_IN_V018`` / ``ADDED`` / ``new_in``.
* C2  core/models.py: ``Platform`` made from the registry - compared member by member with a hand-written class.
* engines/accounts.py: the account ids of the platforms added since v0.17 (niconico) come from the descriptor.
* the colour rule (tests/tools/colour_delta.py, CIEDE2000 written from the formula): every pair a platform added
  since v0.17 is part of differs by ΔE00 >= 14 in both themes; its colour reads on the window and on a card.
* the 「加一个平台」 checklist: what every platform added since v0.17 must have.

Helper for the older tests (``from tests.test_contracts_v018_platforms import is_v018_host``):

* :func:`is_v018_host`: a host (or a link) of a platform added in v0.18 that is built in now - the only hosts whose
  route may differ from v0.17.0's (declared: v018-new-hosts).  Hosts are read as ``router.classify`` reads them.
"""
from __future__ import annotations

import copy
import dataclasses
import hashlib
import importlib
import importlib.util
import itertools
import json
import pickle
import re
import subprocess
import sys
from enum import Enum
from urllib.parse import urlparse

import pytest

from cozone import engines as E
from cozone.core import models as M
from cozone.core import platforms as P
from cozone.core.models import LinkKind
from cozone.engines import accounts, base
from tests.tools import colour_delta as CD


# ====================================================================== the helper for the older tests
def _classify_host(link) -> str:
    """The host as ``router.classify`` reads it: ``urlparse`` (https:// added when missing), lower case, one leading
    'www.' dropped; '' for text that is no link."""
    s = str(link or "").strip()
    try:
        h = (urlparse(s if "://" in s else "https://" + s).hostname or "").lower()
    except ValueError:
        return ""
    return h[4:] if h.startswith("www.") else h


def is_v018_host(host) -> bool:
    """``host`` (a host name, or a whole link) belongs to a platform added in v0.18 that is built in now: the first
    registry entry whose ``hosts`` / ``short_hosts`` hold that very name, or whose ``domains`` hold it or a parent
    domain of it, is one with ``since`` 18 - the rule contract C3 gives the router."""
    h = _classify_host(host)
    if not h:
        return False
    for p in P.REGISTRY:
        if h in p.hosts or h in p.short_hosts or any(h == d or h.endswith("." + d) for d in p.domains):
            return p.since == 18
    return False


# ====================================================================== what the plan says, written out
V016_KEYS = ["instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu", "youtube", "bt"]
V017_KEYS = V016_KEYS + ["bluesky", "sites"]
V018_FIELDS = ["short_profiles", "ascii_links", "case_keys", "account_id", "eta", "auto_update", "naming", "links",
               "engine_text"]
V018_RULE_FIELDS = ["host", "ident_template", "section"]
# the v0.17 behaviour the 12 older entries write out (contract C1)
V017_PROFILE_SHORT = ("douyin", "tiktok", "xiaohongshu", "bilibili", "weibo")    # subscriptions.PROFILE_SHORT_PLATFORMS
V017_ETA = ("youtube", "bilibili")                                               # gui.task_model.ETA_PLATFORMS
V017_NOT_ASCII = ("weibo", "youtube", "bt", "sites")
V017_CASE_KEYS = ("youtube",)
# v0.17.0 (a1f8978): a digest per entry of its 28 fields of v0.17 other than ``order`` (rules: the 6 LinkRule fields
# of v0.17) - _v017_view below.  Bluesky's colours are taken as v0.17.0's (BLUESKY_V017_COLORS): declared.
V017_DIGESTS = {
    "instagram": "a0a04017b97a5e3b", "x": "88ac83a1e33185c2", "threads": "e02db448db7e0b98",
    "weibo": "5c1573bc287e0fff", "bilibili": "18cf58512ba169f8", "douyin": "f83e6daa5863e517",
    "tiktok": "e00c1d3d6fc7e15a", "xiaohongshu": "40b5b156d2275c8e", "youtube": "067e57a0b939c385",
    # v0.26.2: built-in BT retired - bt re-pinned to the retired descriptor (label/net_host/engine/failure_notice)
    "bt": "ada77899db0e61ab", "bluesky": "434cbec7bbb38c9c", "sites": "3d41e1f7d0518b50",
}
V017_FIELDS_ALL = ["key", "label", "short", "web", "login", "long", "library", "probe", "kernel", "auto_probe",
                   "anon_risky", "since", "limit", "sleep", "bulk", "min_cooldown", "net_host", "engine", "folders",
                   "named", "colors", "hosts", "domains", "short_hosts", "rules", "gdl_modules", "ytdl_modules",
                   "failure_notice"]
V017_RULE_FIELDS = ["pattern", "kind", "ident_group", "url_template", "tab", "lower"]
BLUESKY_COLORS = ("#019bc2", "#016883")
PINTEREST_DOMAINS = ("pinterest.com", "pinterest.jp", "pinterest.co.uk", "pinterest.ca", "pinterest.de",
                     "pinterest.fr", "pinterest.es", "pinterest.it", "pinterest.com.au", "pinterest.com.mx",
                     "pinterest.ch", "pinterest.at", "pinterest.nz", "pinterest.ie", "pinterest.co.kr", "pinterest.ru",
                     "pinterest.pt", "pinterest.se", "pinterest.dk", "pinterest.cl", "pinterest.ph")
V018_KEYS = ("niconico", "pinterest", "twitch", "tumblr")
# contract C1 for the four new entries
V018_ROWS = {
    "niconico": dict(label="niconico", short="NC", kernel="yt-dlp", hosts=(), domains=("nicovideo.jp",),
                     short_hosts=("nico.ms",), sleep=3.0, bulk=(10, 20, 0), net_host="www.nicovideo.jp",
                     engine="niconico_engine:NiconicoEngine", folders="account", account_id=r"\d+", eta=True,
                     case_keys=False, short_profiles=False, ascii_links=True, colors=("#a98b4b", "#6a4d01"),
                     gdl_modules=(), ytdl_modules=("niconico",)),
    "pinterest": dict(label="Pinterest", short="PI", kernel="gallery-dl", hosts=(), domains=PINTEREST_DOMAINS,
                      short_hosts=("pin.it",), sleep=2.0, bulk=(5, 10, 300), net_host="www.pinterest.com",
                      engine="pinterest_engine:PinterestEngine", folders="handle", account_id="", eta=False,
                      case_keys=False, short_profiles=True, ascii_links=False, colors=("#fdb1ab", "#7d3c3a"),
                      gdl_modules=("pinterest",), ytdl_modules=("pinterest",)),
    "twitch": dict(label="Twitch", short="TW", kernel="yt-dlp", hosts=(), domains=("twitch.tv",), short_hosts=(),
                   sleep=1.0, bulk=(10, 20, 0), net_host="www.twitch.tv", engine="twitch_engine:TwitchEngine",
                   folders="handle",
                   account_id="", eta=True, case_keys=True, short_profiles=False, ascii_links=True,
                   colors=("#ecc3fd", "#664274"), gdl_modules=("twitch",), ytdl_modules=("twitch",)),
    "tumblr": dict(label="Tumblr", short="TB", kernel="gallery-dl", hosts=(), domains=("tumblr.com",),
                   short_hosts=("tmblr.co",), sleep=2.0, bulk=(5, 10, 200), net_host="www.tumblr.com",
                   engine="tumblr_engine:TumblrEngine", folders="handle", account_id="", eta=False, case_keys=False,
                   short_profiles=False, ascii_links=True, colors=("#46a511", "#335825"), gdl_modules=("tumblr",),
                   ytdl_modules=("tumblr",)),
}
# what every platform added this round has (the careful choices of the plan)
V018_SAFE = dict(since=18, web=True, login=False, long=False, library=True, probe=False, auto_probe=False,
                 anon_risky=False, limit=1, min_cooldown=0.0, named="", auto_update=False, failure_notice=True)
# how the worker's unknown-link text names the platforms added since v0.17
LINK_NAMES = {"bluesky": "Bluesky", "niconico": "niconico", "pinterest": "Pinterest", "twitch": "Twitch",
              "tumblr": "Tumblr", "lanzou": "蓝奏云", "quark": "夸克网盘", "uc": "UC网盘", "baidu": "百度网盘",
              "pan123": "123云盘", "aliyun": "阿里云盘", "ctfile": "城通网盘", "xunlei": "迅雷云盘",
              "cloud189": "天翼云盘", "cloud139": "移动云盘", "pikpak": "PikPak",
              "gofile": "Gofile", "pixeldrain": "Pixeldrain", "mediafire": "MediaFire", "gdrive": "Google Drive",
              "kuaishou": "快手", "zhihu": "知乎", "wechat": "微信公众号", "telegram": "Telegram",
              "github": "GitHub", "pixiv": "Pixiv",
              "sites": "其他网站"}  # v0.47-v0.64
V016_UNKNOWN_LINK = ("无法识别的链接，目前支持 Instagram / X / Threads / 微博 / B站 / 抖音 / TikTok / 小红书 / "
                     "YouTube / 磁力链接")
# v0.26.2: built-in BT retired - worker.UNKNOWN_LINK excludes bt by key, so the live text drops 磁力链接
V016_UNKNOWN_LINK_ACTIVE = V016_UNKNOWN_LINK.replace(" / 磁力链接", "")


def _v017_view(p) -> str:
    d = {}
    for f in V017_FIELDS_ALL:
        v = getattr(p, f)
        if f == "rules":
            v = [[getattr(r, g) for g in V017_RULE_FIELDS] for r in v]
        if f == "colors" and p.key == "bluesky":
            v = P.BLUESKY_V017_COLORS                      # (declared v018-bluesky-colour)
        d[f] = v
    return json.dumps(d, sort_keys=True, ensure_ascii=False)


# ====================================================================== C1 the descriptor
def test_the_new_fields_follow_failure_notice_with_careful_defaults():
    names = [f.name for f in dataclasses.fields(P.PlatformInfo)]
    assert names[:29] == ["key", "label", "short", "order"] + V017_FIELDS_ALL[3:]
    assert names.index("failure_notice") == 28 and names[29:] == V018_FIELDS
    p = P._p(99, "new", "新平台", "新")
    assert tuple(getattr(p, f) for f in V018_FIELDS) == (False, True, False, "", False, False, "", "", "")
    assert p.since == 17, "since keeps its v0.17 default: every entry of v0.18 names its own"
    for f in dataclasses.fields(P.PlatformInfo)[29:]:
        assert f.default is not dataclasses.MISSING, f.name
    rule = P.LinkRule(r"/u/([^/]+)", "profile")
    assert [f.name for f in dataclasses.fields(P.LinkRule)] == V017_RULE_FIELDS + V018_RULE_FIELDS
    assert (rule.host, rule.ident_template, rule.section) == ("", "", "")
    with pytest.raises(dataclasses.FrozenInstanceError):
        rule.host = "x"


def test_every_entry_has_the_new_fields_typed_and_written():
    for p in P.REGISTRY:
        for f in ("short_profiles", "ascii_links", "case_keys", "eta", "auto_update"):
            assert type(getattr(p, f)) is bool, (p.key, f)
        for f in ("account_id", "naming", "links", "engine_text"):
            assert type(getattr(p, f)) is str, (p.key, f)
        assert p.naming and p.links and p.engine_text, p.key
        if p.key != "bt":  # v0.26.2: built-in BT retired - historical naming, pinned below
            assert p.naming.startswith("下载目录\\") and "\\" + p.key + "\\" in p.naming, p.key
        if p.account_id:
            assert p.folders == "account" and p.since >= 17, p.key
            re.compile(p.account_id)
        if p.kernel in ("gallery-dl", "yt-dlp"):
            assert p.kernel in p.engine_text, p.key
    # v0.44: built-in BT revived - the descriptor describes a real download platform again
    bt = P.info("bt")
    assert (bt.naming, bt.links, bt.engine_text) == (
        r"下载目录\bt\<种子名>", "磁力链接与 .torrent（内置下载）", "libtorrent")


def test_the_twelve_older_entries_keep_every_value_of_v017():
    by_key = {p.key: p for p in P.REGISTRY}
    for key, want in V017_DIGESTS.items():
        if not P.builtin(key):
            assert key == "bluesky" and not P.BLUESKY_BUILTIN
            continue
        got = hashlib.sha256(_v017_view(by_key[key]).encode("utf-8")).hexdigest()[:16]
        assert got == want, f"{key}: a v0.17 field changed: {_v017_view(by_key[key])}"
    # v0.44: built-in BT revived - the four v0.17 fields the retirement changed, pinned explicitly
    bt = P.info("bt")
    assert (bt.label, bt.net_host, bt.engine, bt.failure_notice) == ("BT / 磁力", "", "", False)
    assert [p.key for p in P.REGISTRY[:10]] == V016_KEYS and [p.order for p in P.REGISTRY[:10]] == list(range(10))
    # Bluesky routes as in v0.17: its rules use none of the new rule fields
    assert all((r.host, r.ident_template, r.section) == ("", "", "") for r in P.BLUESKY_RULES)
    assert all(r.kind != "short" for r in P.BLUESKY_RULES)


def test_the_twelve_older_entries_write_out_what_v017_did():
    old = [p for p in P.REGISTRY if p.since < 18]
    assert [p.key for p in old] == [k for k in V017_KEYS if P.builtin(k)]
    for p in old:
        # v0.26.2: built-in BT retired - the historical entry keeps since=14 but never auto-updates
        assert p.auto_update is (p.since < 17 and p.key != "bt"), p.key
        assert p.ascii_links is (p.key not in V017_NOT_ASCII), p.key
        assert p.case_keys is (p.key in V017_CASE_KEYS), p.key
        assert p.eta is (p.key in V017_ETA), p.key
        assert p.short_profiles is (p.key in V017_PROFILE_SHORT), p.key
        assert p.account_id == "", "the 10 of v0.16 keep their own id rules in engines/accounts.py"
    assert P.info("bt").auto_update is False and P.info("bt").since == 14  # v0.26.2: retired, history kept
    s = P.info("sites")
    assert (s.limit, s.ascii_links, s.auto_update, s.order) == (1, False, False, len(P.REGISTRY) - 1)


def test_bluesky_takes_the_new_colour_and_never_updates_the_kernel():
    assert P.BLUESKY_V017_COLORS == ("#d18ef6", "#872eb8")
    # (why: v0.17.0's purple is only ΔE00 8.9 from Instagram in the dark theme)
    assert CD.delta_e(P.BLUESKY_V017_COLORS[0], P.info("instagram").colors[0]) < CD.MIN_DELTA_E
    if not P.BLUESKY_BUILTIN:
        pytest.skip("Bluesky is switched off (OG_V017_NO_BLUESKY=1)")
    b = P.info("bluesky")
    assert b.colors == BLUESKY_COLORS != P.BLUESKY_V017_COLORS and b.auto_update is False
    from cozone.gui import theme as T
    assert (T.TOKENS["dark"]["platform:bluesky"], T.TOKENS["light"]["platform:bluesky"]) == BLUESKY_COLORS


def test_the_four_new_entries_are_contract_c1s():
    on = [k for k in V018_KEYS if P.builtin(k)]
    assert list(P.NEW_IN_V018) == on
    for key in on:
        p = P.info(key)
        for f, want in {**V018_SAFE, **V018_ROWS[key]}.items():
            assert getattr(p, f) == want, (key, f, getattr(p, f))
        assert type(p.sleep) is float and type(p.limit) is int
        assert p.engine == f"{key}_engine:{key.capitalize()}Engine"
        assert p.rules and all(isinstance(r, P.LinkRule) for r in p.rules)
    rules = {"niconico": P.NICONICO_RULES, "pinterest": P.PINTEREST_RULES, "twitch": P.TWITCH_RULES,
             "tumblr": P.TUMBLR_RULES}
    for key in on:
        assert P.info(key).rules == rules[key], key


def test_registry_order_bluesky_then_the_new_four_then_sites():
    keys = [p.key for p in P.REGISTRY]
    # v0.47-v0.63: lanzou + V048 netdisks + ctfile/xunlei sit between the v0.18 four and 其他网站; sites stays last
    want = V016_KEYS + (["bluesky"] if P.BLUESKY_BUILTIN else []) + [k for k in V018_KEYS if P.builtin(k)] \
        + [k for k in P.V047_KEYS if P.builtin(k)] + [k for k in P.V048_KEYS if P.builtin(k)] \
        + [k for k in P.EXTRA_NETDISK_KEYS if P.builtin(k)] + [k for k in P.EXTRA_CONTENT_KEYS if P.builtin(k)] + ["sites"]
    assert keys == want and [p.order for p in P.REGISTRY] == list(range(len(want)))
    assert P.ADDED == tuple(k for k in keys if P.info(k).since >= 17) and P.ADDED[-1] == "sites"
    assert P.NEW_IN_V017 == tuple(k for k in ("bluesky", "sites") if P.builtin(k)), "NEW_IN_V017 is unchanged"
    assert P.NEW_IN_V018 == P.new_in(18) and P.NEW_IN_V017 == P.new_in(17)
    assert P.new_in(13) == tuple(V016_KEYS[:8]) and P.new_in(14) == ("youtube", "bt") and P.new_in(99) == ()
    for t in (P.ADDED, P.NEW_IN_V018, P.new_in(18), P.V018_KEYS):
        assert isinstance(t, tuple)
    for p in P.REGISTRY:
        # v0.47-v0.63: lanzou and the netdisk platforms added since v0.18; older entries keep their range
        assert 13 <= p.since <= 18 or (p.key == "lanzou" and p.since == 47) or (p.key in P.V048_KEYS and p.since == 48) \
            or (p.key == "ctfile" and p.since == 56) or (p.key == "xunlei" and p.since == 63) \
            or (p.key in (*P.EXTRA_NETDISK_KEYS, *P.EXTRA_CONTENT_KEYS) and p.since == 64), p.key


def test_the_switches():
    assert P.V018_KEYS == V018_KEYS and list(P.V018_ON) == list(V018_KEYS)
    assert all(type(v) is bool for v in P.V018_ON.values())
    off = P._v018_off()
    for key in V018_KEYS:
        assert P.builtin(key) is (P.V018_ON[key] and key not in off), key
        assert hasattr(M.Platform, key.upper()) is P.builtin(key), key
    for key in V016_KEYS + ["sites"]:
        assert P.builtin(key) is True and P.builtin(M.Platform(key)) is True
    assert P.builtin("bluesky") is P.BLUESKY_BUILTIN
    for bad in ("unknown", "", None, "reddit", "Instagram", 1):
        assert P.builtin(bad) is False, bad


@pytest.mark.parametrize("raw,want", [
    ("", set()), ("all", set(V018_KEYS)), ("ALL", set(V018_KEYS)), (" twitch , tumblr ", {"twitch", "tumblr"}),
    ("twitch,reddit,instagram", {"twitch"}), ("niconico,all", set(V018_KEYS)), (",,", set()),
])
def test_og_v018_off_reads_keys_or_all(monkeypatch, raw, want):
    monkeypatch.setenv(P.V018_OFF_ENV, raw)
    assert P.V018_OFF_ENV == "OG_V018_OFF" and P._v018_off() == frozenset(want)


def test_keys_filters_by_the_new_yes_no_fields():
    assert set(P.keys(eta=True)) == set(V017_ETA) | {k for k in ("niconico", "twitch") if P.builtin(k)}
    assert set(P.keys(short_profiles=True)) == set(V017_PROFILE_SHORT) | ({"pinterest"} & set(P.ADDED))
    # v0.47-v0.64: lanzou, netdisk share ids, and case-sensitive new content platforms
    assert set(P.keys(case_keys=True)) == {"youtube"} | (({"twitch", "lanzou"} | set(P.V048_KEYS) | set(P.EXTRA_NETDISK_KEYS) | (set(P.EXTRA_CONTENT_KEYS) - {"telegram"})) & set(P.ADDED))
    # v0.26.2: built-in BT retired - bt drops out of auto_update; the other nine of v0.16 keep it
    assert set(P.keys(auto_update=True)) == set(V016_KEYS) - {"bt"}
    assert set(P.keys(ascii_links=False)) == set(V017_NOT_ASCII) | ({"pinterest"} & set(P.ADDED))
    assert P.keys(eta=True, web=True) == tuple(k for k in P.keys(web=True) if P.info(k).eta)
    assert P.keys() == tuple(p.key for p in P.REGISTRY)


def test_badges_names_and_hosts_are_unique():
    reg = P.REGISTRY
    for field in ("key", "label", "short"):
        values = [getattr(p, field) for p in reg]
        assert len(set(values)) == len(values), (field, values)
    assert all(1 <= len(p.short) <= 2 for p in reg)
    names = [(p, n) for p in reg for n in p.hosts + p.domains + p.short_hosts]
    for p, n in names:
        assert n == n.lower().strip(".") and not n.startswith("www.") and "." in n, n
        # the first entry that claims the name by the router's rule is its own
        assert P.host_owner(n) == p.key, n
        first = next(q for q in reg if n in q.hosts or n in q.short_hosts
                     or any(n == d or n.endswith("." + d) for d in q.domains))
        assert first is p, (n, first.key, p.key)
        for q in reg:
            if q is not p:
                assert n not in q.hosts + q.domains + q.short_hosts, (n, p.key, q.key)
                assert not any(n.endswith("." + d) for d in q.domains), (n, p.key, q.key)
    for field in ("gdl_modules", "ytdl_modules"):
        listed = [m for p in reg for m in getattr(p, field)]
        assert len(listed) == len(set(listed)), listed


def test_every_engine_can_be_imported_and_is_registered():
    """(The stubs of the contract count: they end every task at once until their group lands.)"""
    for p in P.REGISTRY:
        if not p.engine:  # v0.26.2: built-in BT retired - no engine to import
            continue
        assert E.REGISTRY[p.key] == p.engine, p.key
        mod_name, cls_name = p.engine.split(":")
        cls = getattr(importlib.import_module(f"cozone.engines.{mod_name}"), cls_name)
        assert issubclass(cls, base.Engine), p.key
    # v0.44: built-in BT revived behind the policy gate - nine active old engines, then bt, then the added
    assert P.info("bt").engine == "" and E.REGISTRY["bt"] == "bt_engine:BtEngine"
    assert list(E.REGISTRY)[:9] == V016_ENGINES and list(E.REGISTRY)[9:] == ["bt"] + list(P.ADDED)


# ---------------------------------------------------------------- the rules of the four, read by a reference
def _rule_route(url: str):
    """``(key, kind, ident, tab, section, url)`` the descriptors' rules give ``url``, read the way contract C3 says -
    written here, not taken from the router: the first ruled platform that owns the host; of its rules the first
    whose ``host`` (if any) fully matches the host and whose ``pattern`` fully matches the path; named groups of both
    feed the templates."""
    u = urlparse(url if "://" in url else "https://" + url)
    host = _classify_host(url)
    path = "/" + "/".join(x for x in u.path.split("/") if x)
    for p in P.REGISTRY:
        if not p.rules or not (host in p.hosts or host in p.short_hosts
                               or any(host == d or host.endswith("." + d) for d in p.domains)):
            continue
        for r in p.rules:
            named: dict = {}
            if r.host:
                mh = re.fullmatch(r.host, host)
                if mh is None:
                    continue
                named.update({k: v for k, v in mh.groupdict().items() if v is not None})
            m = re.fullmatch(r.pattern, path)
            if m is None:
                continue
            named.update({k: v for k, v in m.groupdict().items() if v is not None})
            if r.ident_template:
                ident = r.ident_template.format(**named)
            else:
                ident = (m.group(r.ident_group) or "") if r.ident_group else ""
            new = r.url_template.format(path, *(g or "" for g in m.groups()), **named) if r.url_template else url
            return p.key, r.kind, ident.lower() if r.lower else ident, r.tab, r.section, new
        return p.key, "unknown", "", "", "", url
    return "", "unknown", "", "", "", url


NICO, PIN, TW, TUM = "https://www.nicovideo.jp", "https://www.pinterest.com", "https://www.twitch.tv", \
    "https://www.tumblr.com"
# link -> (kind, ident, tab, section, Route.url or None = as pasted): the scouts' 48 samples and a few more
RULE_SAMPLES = {
    "niconico": {
        NICO + "/watch/sm9": ("single", "sm9", "", "", NICO + "/watch/sm9"),
        "https://nico.ms/sm9": ("single", "sm9", "", "", NICO + "/watch/sm9"),
        "https://nico.ms/l/co123": ("short", "", "", "", None),
        "https://sp.nicovideo.jp/watch/sm9": ("single", "sm9", "", "", NICO + "/watch/sm9"),
        NICO + "/watch/so38016254": ("single", "so38016254", "", "", NICO + "/watch/so38016254"),
        NICO + "/user/12345": ("profile", "12345", "", "", NICO + "/user/12345/video"),
        NICO + "/user/12345/video": ("profile", "12345", "", "", NICO + "/user/12345/video"),
        NICO + "/user/12345/mylist/678": ("collection", "mylist/678", "", "", NICO + "/mylist/678"),
        NICO + "/mylist/678": ("collection", "mylist/678", "", "", NICO + "/mylist/678"),
        NICO + "/series/123": ("collection", "series/123", "", "", NICO + "/series/123"),
        NICO + "/user/12345/series/123": ("collection", "series/123", "", "", NICO + "/series/123"),
        "https://live.nicovideo.jp/watch/lv123": ("unknown", "", "直播", "", None),
        "https://live2.nicovideo.jp/watch/lv123": ("unknown", "", "直播", "", None),
        NICO + "/tag/VOCALOID": ("unknown", "", "标签", "", None),
        NICO + "/search/abc": ("unknown", "", "搜索", "", None),
        "https://seiga.nicovideo.jp/seiga/im123": ("unknown", "", "静画（需要登录）", "", None),
        NICO + "/shorts/sm9": ("single", "sm9", "", "", NICO + "/watch/sm9"),
        NICO + "/my/history": ("unknown", "", "我的页面（需要登录）", "", None),
    },
    "twitch": {
        TW + "/videos/123456789": ("single", "123456789", "", "", TW + "/videos/123456789"),
        "https://m.twitch.tv/videos/123456789": ("single", "123456789", "", "", TW + "/videos/123456789"),
        "https://clips.twitch.tv/SomeFunnySlug-abc": ("single", "SomeFunnySlug-abc", "", "",
                                                      "https://clips.twitch.tv/SomeFunnySlug-abc"),
        TW + "/someone/clip/SomeFunnySlug-abc": ("single", "SomeFunnySlug-abc", "", "",
                                                 "https://clips.twitch.tv/SomeFunnySlug-abc"),
        TW + "/someone/v/987": ("single", "987", "", "", TW + "/videos/987"),
        TW + "/someone/videos": ("profile", "someone", "", "videos", None),
        TW + "/someone/videos?filter=archives": ("profile", "someone", "", "videos", None),
        TW + "/someone/clips": ("collection", "someone/clips", "", "", TW + "/someone/clips"),
        TW + "/someone": ("unknown", "", "直播", "", None),
        TW + "/collections/abcdEF123": ("collection", "collection/abcdEF123", "", "", TW + "/collections/abcdEF123"),
        "https://player.twitch.tv/?video=v123": ("unknown", "", "播放器链接（请粘贴 twitch.tv/videos/… 链接）", "",
                                                 None),
        TW + "/directory/game/x": ("unknown", "", "", "", None),
    },
    "pinterest": {
        PIN + "/pin/123456789012345678/": ("single", "123456789012345678", "", "", PIN + "/pin/123456789012345678/"),
        "https://pin.it/abcde": ("short", "", "", "", None),
        PIN + "/url_shortener/4Ab3xYz/redirect/": ("short", "", "", "", None),
        PIN + "/someone/": ("profile", "someone", "", "", PIN + "/someone/"),
        "https://www.pinterest.jp/someone/board-name/": ("collection", "someone/board-name", "", "",
                                                         PIN + "/someone/board-name/"),
        PIN + "/someone/board-name/section-name/": ("collection", "someone/board-name/section-name", "", "",
                                                    PIN + "/someone/board-name/section-name/"),
        PIN + "/someone/pins/": ("profile", "someone", "", "pins", PIN + "/someone/pins/"),
        PIN + "/someone/_created/": ("profile", "someone", "", "created", PIN + "/someone/_created/"),
        "https://jp.pinterest.com/pin/123456789/": ("single", "123456789", "", "", PIN + "/pin/123456789/"),
        PIN + "/search/pins/?q=cat": ("unknown", "", "搜索", "", None),
        "https://www.pinterest.co.uk/someone/board/": ("collection", "someone/board", "", "",
                                                       PIN + "/someone/board/"),
        # a board named in Japanese stays that board (ascii_links is off for Pinterest)
        "https://www.pinterest.jp/hanako/お気に入り": ("collection", "hanako/お気に入り", "", "",
                                                        PIN + "/hanako/お気に入り/"),
        "https://www.pinterest.jp/hanako/お気に入り/": ("collection", "hanako/お気に入り", "", "",
                                                         PIN + "/hanako/お気に入り/"),
        PIN + "/ideas/cats/123/": ("unknown", "", "", "", None),
    },
    "tumblr": {
        "https://staff.tumblr.com/": ("profile", "staff", "", "", TUM + "/staff"),
        "https://staff.tumblr.com/post/123456789": ("single", "123456789", "", "", TUM + "/staff/123456789"),
        TUM + "/staff": ("profile", "staff", "", "", TUM + "/staff"),
        TUM + "/staff/123456789/some-slug": ("single", "123456789", "", "", TUM + "/staff/123456789"),
        "https://staff.tumblr.com/tagged/art": ("unknown", "", "标签", "", None),
        "https://staff.tumblr.com/likes": ("unknown", "", "喜欢", "", None),
        TUM + "/likes": ("unknown", "", "喜欢", "", None),
        TUM + "/search/cats": ("unknown", "", "搜索 / 标签", "", None),
        TUM + "/dashboard": ("unknown", "", "首页 / 关注动态", "", None),
        TUM + "/tagged/cats": ("unknown", "", "搜索 / 标签", "", None),
        TUM + "/blog/view/staff/123456789": ("single", "123456789", "", "", TUM + "/staff/123456789"),
        "https://tmblr.co/ZxYw1a2b3c4": ("short", "", "", "", None),
        "https://64.media.tumblr.com/abc/s640x960/x.jpg": ("unknown", "", "", "", None),
    },
}


@pytest.mark.parametrize("key", V018_KEYS)
def test_the_rules_route_the_scouts_samples(key):
    if not P.builtin(key):
        pytest.skip(f"{key} is switched off")
    for url, (kind, ident, tab, section, new) in RULE_SAMPLES[key].items():
        assert _rule_route(url) == (key, kind, ident, tab, section, new or url), url
    # every kind is a LinkKind; a page that is not downloaded has a kind 'unknown'; templates name groups that exist
    kinds = {k.value for k in LinkKind}
    for r in P.info(key).rules:
        assert r.kind in kinds and (not r.tab or r.kind == "unknown"), r
        rx, hx = re.compile(r.pattern), re.compile(r.host) if r.host else None
        groups = set(rx.groupindex) | (set(hx.groupindex) if hx else set())
        for template in (r.url_template, r.ident_template):
            for name in re.findall(r"\{([^}]*)\}", template):
                assert name in groups or (name.isdigit() and int(name) <= rx.groups), (r, name)
        assert r.ident_group <= rx.groups, r


def test_the_same_content_gets_the_same_ident_and_keys_do_not_collide():
    pairs = [("https://nico.ms/sm9", NICO + "/watch/sm9"), ("https://www.pinterest.jp/pin/1/", PIN + "/pin/1/"),
             ("https://staff.tumblr.com/post/5", TUM + "/staff/5/slug")]
    for a, b in pairs:
        ra, rb = _rule_route(a), _rule_route(b)
        if ra[0] and P.builtin(ra[0]):
            assert ra[:3] == rb[:3] and ra[5] == rb[5], (a, b)
    if P.builtin("niconico"):
        assert _rule_route(NICO + "/mylist/678")[2] != _rule_route(NICO + "/series/678")[2]
    if P.builtin("twitch"):
        assert _rule_route("https://clips.twitch.tv/AbC")[2] == "AbC", "a clip's slug keeps its case"


# ====================================================================== C2 the enum
def _hand_written():
    """``models.Platform`` as a class statement would write it (the members follow the switches)."""
    class Platform(str, Enum):
        INSTAGRAM = "instagram"
        X = "x"
        THREADS = "threads"
        WEIBO = "weibo"
        BILIBILI = "bilibili"
        DOUYIN = "douyin"
        TIKTOK = "tiktok"
        XIAOHONGSHU = "xiaohongshu"
        YOUTUBE = "youtube"
        BT = "bt"
        if P.builtin("bluesky"):
            BLUESKY = "bluesky"
        if P.builtin("niconico"):
            NICONICO = "niconico"
        if P.builtin("pinterest"):
            PINTEREST = "pinterest"
        if P.builtin("twitch"):
            TWITCH = "twitch"
        if P.builtin("tumblr"):
            TUMBLR = "tumblr"
        if P.builtin("lanzou"):  # v0.47: netdisk P2
            LANZOU = "lanzou"
        if P.builtin("quark"):  # v0.48: netdisk P3
            QUARK = "quark"
        if P.builtin("uc"):
            UC = "uc"
        if P.builtin("baidu"):
            BAIDU = "baidu"
        if P.builtin("pan123"):
            PAN123 = "pan123"
        if P.builtin("aliyun"):
            ALIYUN = "aliyun"
        if P.builtin("ctfile"):
            CTFILE = "ctfile"
        if P.builtin("xunlei"):
            XUNLEI = "xunlei"
        if P.builtin("cloud189"):
            CLOUD189 = "cloud189"
        if P.builtin("cloud139"):
            CLOUD139 = "cloud139"
        if P.builtin("pikpak"):
            PIKPAK = "pikpak"
        if P.builtin("gofile"):
            GOFILE = "gofile"
        if P.builtin("pixeldrain"):
            PIXELDRAIN = "pixeldrain"
        if P.builtin("mediafire"):
            MEDIAFIRE = "mediafire"
        if P.builtin("gdrive"):
            GDRIVE = "gdrive"
        if P.builtin("kuaishou"):
            KUAISHOU = "kuaishou"
        if P.builtin("zhihu"):
            ZHIHU = "zhihu"
        if P.builtin("wechat"):
            WECHAT = "wechat"
        if P.builtin("telegram"):
            TELEGRAM = "telegram"
        if P.builtin("github"):
            GITHUB = "github"
        if P.builtin("pixiv"):
            PIXIV = "pixiv"
        SITES = "sites"
        UNKNOWN = "unknown"
    return Platform


def test_the_enum_equals_a_hand_written_class_member_by_member():
    real, ref = M.Platform, _hand_written()
    assert [(m.name, m.value) for m in real] == [(m.name, m.value) for m in ref]
    assert [m.value for m in real] == [p.key for p in P.REGISTRY] + ["unknown"]
    assert list(real.__members__) == list(ref.__members__) and len(real) == len(ref)
    assert [c.__name__ for c in real.__mro__] == [c.__name__ for c in ref.__mro__] == ["Platform", "str", "Enum",
                                                                                         "object"]
    assert (real.__module__, real.__qualname__, real.__name__) == ("cozone.core.models", "Platform", "Platform")
    assert real.__doc__ == ref.__doc__ and isinstance(real, type(ref))
    for a, b in zip(real, ref, strict=True):
        for show in (str, repr, format, lambda m: f"{m}", lambda m: f"{m!s}", lambda m: f"{m:>12}",
                     lambda m: "%s" % m, lambda m: "{}".format(m), json.dumps, lambda m: json.dumps({m: 1}),
                     lambda m: m.value, lambda m: m.name, lambda m: m.upper(), lambda m: m + "!", lambda m: m[:2],
                     lambda m: hash(m) == hash(m.value), lambda m: m == m.value, lambda m: m != m.value,
                     lambda m: {m.value: 1}.get(m), lambda m: m in {m.value}, lambda m: isinstance(m, str),
                     lambda m: m.value in type(m), lambda m: sorted([m, "zz", "a"])):
            assert show(a) == show(b), (a, b)
        assert real(a.value) is a and real[a.name] is a and copy.deepcopy(a) is a and copy.copy(a) is a
    for proto in range(pickle.HIGHEST_PROTOCOL + 1):
        for m in real:
            assert pickle.loads(pickle.dumps(m, proto)) is m
        assert pickle.loads(pickle.dumps(real, proto)) is real
    with pytest.raises(ValueError):
        real("no-such-platform")
    old = [m.value for m in real][:10]
    assert old == V016_KEYS and real.SITES.value == "sites" and list(real)[-1] is real.UNKNOWN
    assert [m.value for m in real][-2:] == ["sites", "unknown"]


def test_no_product_code_names_a_member_that_a_switch_can_remove():
    """The rule of C1: Bluesky and the platforms of v0.18 are named by their key, or ``Platform(key)`` after
    ``platforms.builtin(key)`` - never ``Platform.NICONICO`` & co. (an AttributeError at import while switched off)."""
    from pathlib import Path

    rx = re.compile(r"\bPlatform\.(?:BLUESKY|NICONICO|PINTEREST|TWITCH|TUMBLR|LANZOU|QUARK|UC|BAIDU|PAN123|ALIYUN)\b")  # v0.47: +LANZOU
    root = Path(M.__file__).resolve().parents[1]
    hits = [f"{f.relative_to(root)}:{n}" for f in sorted(root.rglob("*.py"))
            for n, line in enumerate(f.read_text("utf-8").splitlines(), 1) if rx.search(line)]
    assert hits == []


def test_the_enum_derived_tables():
    assert list(M.PLATFORM_LABELS) == list(M.Platform)
    assert list(M.PLATFORM_LABELS.values()) == [p.label for p in P.REGISTRY] + ["未知"]
    assert M.LIBRARY_PLATFORMS == P.keys(library=True) and M.LONG_PLATFORMS == ("bt",)
    assert M.NEW_FOLDERS == frozenset(P.ADDED), "every platform added since v0.17 counts only below the download dir"
    for key in P.NEW_IN_V018:
        assert M.platform_folder_of(["D:", "dl", key, "a"], "D:\\dl") == key
        assert M.platform_folder_of(["D:", "dl", "x", key], "D:\\dl") == "x", "X's author of that name"
        assert M.platform_folder_of(["D:", "dl", key, "a"]) == "", "without the download dir: v0.16's answer"


# ====================================================================== engines/accounts.py
def _v017_subscription_keys(platform: str, kind: str, ident: str, list_id: str = "") -> tuple:
    """engines.accounts.subscription_keys of v0.17.0, written out (the older platforms keep it word for word)."""
    xhs, yt = re.compile(r"[0-9a-f]{24}"), re.compile(r"UC[0-9A-Za-z_-]{22}")
    ids = ("douyin", "bilibili", "weibo", "xiaohongshu", "youtube")

    def akey(p, a):
        a = str(a or "").strip()
        if not a or len(a) > 200 or any(ch.isspace() for ch in a) or p not in ids:
            return ""
        return f"{p}:{a.lower() if p == 'xiaohongshu' else a}"

    def lkey(p, i):
        i = str(i or "").strip()
        return f"{p}:list:{i}" if (i and not len(i) > 200 and not any(c.isspace() for c in i) and p in ids) else ""

    p, k, i = str(platform or "").strip().lower(), str(kind or ""), str(ident or "").strip()
    author = ""
    if p in ("bilibili", "weibo"):
        author = akey(p, i) if (i.isascii() and i.isdigit()) else ""
    elif p == "douyin" and k == "profile":
        author = akey(p, i)
    elif p == "xiaohongshu" and k == "profile" and xhs.fullmatch(i.lower()):
        author = akey(p, i)
    elif p == "youtube" and k == "profile" and yt.fullmatch(i):
        author = akey(p, i)
    lst = ""
    if k == "collection":
        if p in ("douyin", "youtube"):
            lst = lkey(p, i)
        elif p == "bilibili":
            lst = lkey(p, list_id)
    return author, lst


def test_the_older_platforms_account_keys_are_v017s():
    idents = ["123", "１２３", "abc", "0123456789abcdef01234567", "0123456789ABCDEF01234567", "UC" + "a" * 22,
              "MS4wLjABAAAAxyz", "", " 12 ", "a b", "x" * 201, "mylist/678", "sm9"]
    seen = 0
    for platform in V017_KEYS + ["unknown", ""]:
        for kind in ("profile", "single", "collection", "short", "unknown"):
            for ident in idents:
                for list_id in ("", "777"):
                    assert accounts.subscription_keys(platform, kind, ident, list_id) == \
                        _v017_subscription_keys(platform, kind, ident, list_id), (platform, kind, ident, list_id)
                    seen += 1
    assert seen > 1500
    for platform in V017_KEYS:
        for name in idents + ["douyin", "其他"]:
            want = {"bilibili": name.isascii() and name.isdigit(), "weibo": name.isascii() and name.isdigit(),
                    "xiaohongshu": bool(re.fullmatch(r"[0-9a-f]{24}", name.lower())),
                    "youtube": bool(re.fullmatch(r"UC[0-9A-Za-z_-]{22}", name)),
                    "douyin": name.startswith("MS4wLjABAAAA")}.get(platform, False)
            assert accounts.id_named(platform, name) is want, (platform, name)


def test_niconico_folders_go_by_the_uploaders_id():
    if not P.builtin("niconico"):
        assert accounts.subscription_keys("niconico", "profile", "12345") == ("", "")
        assert "niconico" not in accounts.ID_PLATFORMS
        return
    assert "niconico" in accounts.ID_PLATFORMS and accounts.account_key("niconico", "12345") == "niconico:12345"
    assert accounts.subscription_keys("niconico", "profile", "12345") == ("niconico:12345", "")
    for kind, ident in (("profile", "１２３"), ("profile", "12a"), ("profile", ""), ("single", "sm9"),
                        ("single", "12345"), ("collection", "mylist/678"), ("profile", "1 2")):
        assert accounts.subscription_keys("niconico", kind, ident) == ("", ""), (kind, ident)
    assert accounts.id_named("niconico", "12345") and not accounts.id_named("niconico", "１２３")
    assert not accounts.id_named("niconico", "someone") and not accounts.id_named("niconico", "")
    # the handle platforms of this round name no account
    for key in ("pinterest", "twitch", "tumblr"):
        assert accounts.subscription_keys(key, "profile", "12345") == ("", "") and not accounts.id_named(key, "123")


# ====================================================================== colours
SHARMA = [  # (L1, a1, b1, L2, a2, b2, ΔE00): Sharma, Wu, Dalal (2005), table 1
    (50.0000, 2.6772, -79.7751, 50.0000, 0.0000, -82.7485, 2.0425),
    (50.0000, 3.1571, -77.2803, 50.0000, 0.0000, -82.7485, 2.8615),
    (50.0000, -1.3802, -84.2814, 50.0000, 0.0000, -82.7485, 1.0000),
    (50.0000, 0.0000, 0.0000, 50.0000, -1.0000, 2.0000, 2.3669),
    (50.0000, 2.4900, -0.0010, 50.0000, -2.4900, 0.0009, 7.1792),
    (50.0000, 2.4900, -0.0010, 50.0000, -2.4900, 0.0011, 7.2195),
    (50.0000, -0.0010, 2.4900, 50.0000, 0.0009, -2.4900, 4.8045),
    (50.0000, -0.0010, 2.4900, 50.0000, 0.0011, -2.4900, 4.7461),
    (50.0000, 2.5000, 0.0000, 50.0000, 0.0000, -2.5000, 4.3065),
    (50.0000, 2.5000, 0.0000, 73.0000, 25.0000, -18.0000, 27.1492),
    (50.0000, 2.5000, 0.0000, 61.0000, -5.0000, 29.0000, 22.8977),
    (50.0000, 2.5000, 0.0000, 56.0000, -27.0000, -3.0000, 31.9030),
    (50.0000, 2.5000, 0.0000, 58.0000, 24.0000, 15.0000, 19.4535),
    (50.0000, 2.5000, 0.0000, 50.0000, 3.1736, 0.5854, 1.0000),
    (60.2574, -34.0099, 36.2677, 60.4626, -34.1751, 39.4387, 1.2644),
    (63.0109, -31.0961, -5.8663, 62.8187, -29.7946, -4.0864, 1.2630),
    (61.2901, 3.7196, -5.3901, 61.4292, 2.2480, -4.9620, 1.8731),
    (35.0831, -44.1164, 3.7933, 35.0232, -40.0716, 1.5901, 1.8645),
    (22.7233, 20.0904, -46.6940, 23.0331, 14.9730, -42.5619, 2.0373),
    (36.4612, 47.8580, 18.3852, 36.2715, 50.5065, 21.2231, 1.4146),
    (90.8027, -2.0831, 1.4410, 91.1528, -1.6435, 0.0447, 1.4441),
    (90.9257, -0.5406, -0.9208, 88.6381, -0.8985, -0.7239, 1.5381),
    (6.7747, -0.2908, -2.4247, 5.8714, -0.0985, -2.2286, 0.6377),
    (2.0776, 0.0795, -1.1350, 0.9033, -0.0636, -0.5514, 0.9082),
]


def test_ciede2000_matches_the_published_pairs():
    for *ab, want in SHARMA:
        got = CD.delta_e_lab(ab[:3], ab[3:])
        assert abs(got - want) < 1e-4, (ab, got, want)
        assert abs(CD.delta_e_lab(ab[3:], ab[:3]) - want) < 1e-4, "symmetric"
    assert CD.lab("#ffffff") == pytest.approx((100.0, 0.0, 0.0), abs=1e-3)
    assert CD.lab("#000000") == pytest.approx((0.0, 0.0, 0.0), abs=1e-9)
    assert CD.lab("#ff0000") == pytest.approx((53.24, 80.09, 67.20), abs=0.01)
    assert CD.delta_e("#123456", "#123456") == 0.0
    assert CD.contrast("#000000", "#ffffff") == pytest.approx(21.0) and CD.contrast("#777777", "#777777") == 1.0
    with pytest.raises(ValueError):
        CD.lab("#12345")


def test_platform_colours_differ_and_read_in_both_themes():
    from cozone.gui import theme as T

    coloured = [p for p in P.REGISTRY if p.colors is not None]
    assert [p.key for p in P.REGISTRY if p.colors is None] == ["sites"], "其他网站 is the neutral grey"
    for p in coloured:
        assert len(p.colors) == 2 and all(re.fullmatch(r"#[0-9a-f]{6}", c) for c in p.colors), p.key
        assert (T.TOKENS["dark"][f"platform:{p.key}"], T.TOKENS["light"][f"platform:{p.key}"]) == p.colors, p.key
    checked = 0
    for i, theme in enumerate(("dark", "light")):
        for a, b in itertools.combinations(coloured, 2):
            if a.since >= 17 or b.since >= 17:
                d = CD.delta_e(a.colors[i], b.colors[i])
                assert d >= CD.MIN_DELTA_E, (theme, a.key, b.key, round(d, 2))
                checked += 1
        for p in coloured:
            if p.since >= 17:
                for role in ("bg", "surface"):
                    c = CD.contrast(p.colors[i], T.TOKENS[theme][role])
                    assert c >= CD.MIN_CONTRAST, (p.key, theme, role, round(c, 2))
    assert checked >= 2 * (len(coloured) - 10) * 10


# ====================================================================== 「我使用的平台」 and the checklist
def test_my_platforms_auto_hides_the_new_platforms_until_used():
    auto = {"my_platforms": "auto"}
    assert P.visible(auto, {"instagram"}) == ("instagram",)
    assert not set(P.visible(auto, {"instagram", "x"})) & set(P.NEW_IN_V018)
    for key in P.NEW_IN_V018:
        assert key in P.visible(auto, {"instagram", key})
        assert key in P.visible(auto, {"instagram"}, always=[key]), "a platform with tasks is never hidden"
    assert P.visible(auto, set()) == P.keys(), "a new install shows every platform"
    assert P.used_platforms(tasks=[{"platform": k} for k in P.NEW_IN_V018]) == frozenset(P.NEW_IN_V018)


def test_is_v018_host():
    hosts = {
        "niconico": ["nicovideo.jp", "www.nicovideo.jp", "sp.nicovideo.jp", "live.nicovideo.jp", "nico.ms",
                     "https://www.nicovideo.jp/watch/sm9", "nicovideo.jp/watch/sm9", "WWW.NicoVideo.JP",
                     "https://user@www.nicovideo.jp:443/watch/sm9", "www.www.nicovideo.jp"],
        "pinterest": ["pinterest.com", "www.pinterest.jp", "jp.pinterest.com", "pinterest.co.uk", "pin.it",
                      "https://pin.it/abc", "pinterest.com.mx"],
        "twitch": ["twitch.tv", "www.twitch.tv", "clips.twitch.tv", "m.twitch.tv", "https://clips.twitch.tv/AbC"],
        "tumblr": ["tumblr.com", "staff.tumblr.com", "tmblr.co", "https://staff.tumblr.com/post/1"],
    }
    for key, names in hosts.items():
        for h in names:
            assert is_v018_host(h) is P.builtin(key), (key, h)
    for h in ("x.com", "https://x.com/nasa", "bsky.app", "example.com", "evilnicovideo.jp", "nicovideo.jp.evil.com",
              "nicovideo.jp.", "sub.pin.it", "sub.nico.ms", "tmblr.co.uk", "pinterest.net", "", None, "http://[x",
              "https://www.instagram.com/p/AbC/", "magnet:?xt=urn:btih:" + "a" * 40, "weibo.cn"):
        assert is_v018_host(h) is False, h


def test_adding_a_platform_checklist():
    """What every platform added since v0.17 must have - the steps of docs 「加一个平台」: a full descriptor, an engine
    that can be imported, the extractor modules it owns, a colour, hidden until used, and the tables that follow
    the registry."""
    from cozone.core import relocate as R
    from cozone.core import settings as SET
    from cozone.core import task_state as TS
    from cozone.gui import theme as T

    auto = {"my_platforms": "auto"}
    for key in P.ADDED:
        p = P.info(key)
        # the descriptor
        assert p.label and p.short and p.engine and p.naming and p.links and p.engine_text, key
        assert p.kernel in P.KERNELS and p.folders in P.FOLDER_STYLES and p.bulk is not None, key
        assert (p.probe, p.auto_probe, p.long, p.limit, p.auto_update) == \
            (False, False, False, 1, False) and p.login is (key in P.V048_KEYS), key  # v0.48 netdisk logins
        # the engine
        mod_name, cls_name = p.engine.split(":")
        assert importlib.util.find_spec(f"cozone.engines.{mod_name}") is not None, key
        assert E.REGISTRY[key] == p.engine
        # the extractor modules it owns (in the bundled kernel it downloads with)
        if key != "sites":
            assert p.rules or key == "bluesky", key
            for n in p.hosts + p.domains + p.short_hosts:
                assert P.host_owner(n) == key
        # v0.47: an own-kernel platform (lanzou netdisk) owns no SDK extractor modules
        if key != "sites" and p.kernel in ("gallery-dl", "yt-dlp"):
            own = {"gallery-dl": ("gallery_dl.extractor", p.gdl_modules),
                   "yt-dlp": ("yt_dlp.extractor", p.ytdl_modules)}[p.kernel]
            assert own[1] and all(importlib.util.find_spec(f"{own[0]}.{m}") for m in own[1]), key
            for m in p.gdl_modules:
                assert P.owners("gallery-dl")[m] == key
            for m in p.ytdl_modules:
                assert P.owners("yt-dlp")[m] == key
        # a colour
        assert f"platform:{key}" in T.TOKENS["dark"] and f"platform:{key}" in T.TOKENS["light"], key
        assert (p.colors is None) is (key == "sites") and (key in T.NEUTRAL_PLATFORMS) is (key == "sites")
        # hidden until used
        assert key not in P.visible(auto, {"instagram"}) and key in P.visible(auto, {"instagram", key})
        # the tables that follow the registry
        assert M.Platform(key).value == key and key in M.LIBRARY_PLATFORMS and key in M.NEW_FOLDERS
        assert SET.DEFAULT_LIMITS[key] == 1 and SET.DEFAULT_SLEEP[key] == p.sleep and key in SET.PLATFORMS
        assert SET.DEFAULT_BULK_PACING[key] == {"gap_s": [p.bulk[0], p.bulk[1]], "daily_cap": p.bulk[2]}
        # (a network host for the network gate: every built-in platform has one, 其他网站 - many sites - has none)
        assert (key in TS.NET_PROBE_HOSTS) is bool(p.net_host) is (key != "sites")
        assert (key in accounts.ID_PLATFORMS) is (p.folders == "account")
        assert (key in R.HANDLE_PLATFORMS) is (p.folders == "handle")
        assert TS.no_login(key) or key in P.V048_KEYS  # v0.48 netdisk platforms carry a login


# ====================================================================== the switches in child interpreters
_DERIVED = r"""
import json
from cozone.core import platforms as P, models as M, settings as SET, relocate as R, task_state as TS, worker
from cozone import engines as E
from cozone.engines import accounts, gdl_compat
from cozone.gui import theme as T


def derived():
    hosts = ["nicovideo.jp", "nico.ms", "pinterest.jp", "pin.it", "clips.twitch.tv", "staff.tumblr.com", "tmblr.co",
             "bsky.app"]
    return {
        "keys": [p.key for p in P.REGISTRY], "orders": [p.order for p in P.REGISTRY],
        "enum": [m.value for m in M.Platform], "names": [m.name for m in M.Platform],
        "labels": [m.value for m in M.PLATFORM_LABELS], "new17": list(P.NEW_IN_V017), "new18": list(P.NEW_IN_V018),
        "added": list(P.ADDED), "builtin": {k: P.builtin(k) for k in P.V018_KEYS + ("bluesky", "sites")},
        "members": {k: hasattr(M.Platform, k.upper()) for k in P.V018_KEYS + ("bluesky",)},
        "tokens": sorted(k for k in T.TOKENS["dark"] if k.startswith("platform:")),
        "tokens_light": sorted(k for k in T.TOKENS["light"] if k.startswith("platform:")),
        "semantic": [k for k in T.SEMANTIC_COLORS if k in P.ADDED],
        "gdl": sorted(set(P.owners("gallery-dl").values())), "ytdl": sorted(set(P.owners("yt-dlp").values())),
        "host_owner": {h: P.host_owner(h) for h in hosts},
        "engines": list(E.REGISTRY), "ids": list(accounts.ID_PLATFORMS), "handle": list(R.HANDLE_PLATFORMS),
        "modules": list(gdl_compat.PLATFORM_MODULES), "net": list(TS.NET_PROBE_HOSTS),
        "unknown_link": worker.UNKNOWN_LINK, "limits": list(SET.DEFAULT_LIMITS), "sleep": list(SET.DEFAULT_SLEEP),
        "pacing": list(SET.DEFAULT_BULK_PACING), "platforms": list(SET.PLATFORMS), "library": list(M.LIBRARY_PLATFORMS),
        "new_folders": sorted(M.NEW_FOLDERS),
        "nico_keys": list(accounts.subscription_keys("niconico", "profile", "123")),
    }
"""
# v0.16's nine web engines; v0.44 re-added the gated bt entry after them.
V016_ENGINES = ["instagram", "x", "weibo", "bilibili", "tiktok", "douyin", "threads", "xiaohongshu", "youtube"]
V016_ID = ["douyin", "bilibili", "weibo", "xiaohongshu", "youtube"]
V016_HANDLE = ["x", "tiktok", "instagram", "threads"]
V016_MODULES = ["gallery_dl.extractor.twitter", "gallery_dl.extractor.tiktok", "gallery_dl.extractor.instagram"]
V016_NET = V016_KEYS
V016_PACING = ["instagram", "youtube", "*"]


def _expected(keys: list) -> dict:
    """What every table derived from the registry holds when the registry has ``keys`` - written out from the plan."""
    added = [k for k in keys if k not in V016_KEYS]
    gdl_kernel = {"bluesky", "pinterest", "tumblr", "pixiv"}
    return {
        "keys": keys, "orders": list(range(len(keys))), "enum": keys + ["unknown"],
        "names": [k.upper() for k in keys] + ["UNKNOWN"], "labels": keys + ["unknown"],
        "new17": [k for k in ("bluesky", "sites") if k in keys], "new18": [k for k in V018_KEYS if k in keys],
        "added": added, "builtin": {k: k in keys for k in V018_KEYS + ("bluesky", "sites")},
        "members": {k: k in keys for k in V018_KEYS + ("bluesky",)},
        "tokens": sorted(f"platform:{k}" for k in keys), "tokens_light": sorted(f"platform:{k}" for k in keys),
        "semantic": added,
        # v0.47-v0.64: own-kernel netdisk / new platforms own no gallery-dl / yt-dlp extractor modules
        "gdl": sorted(set(keys) - {"bt", "sites", "niconico", "lanzou", "quark", "uc", "baidu", "pan123", "aliyun", *P.EXTRA_NETDISK_KEYS, "kuaishou", "zhihu", "wechat", "telegram", "github"}),
        "ytdl": sorted(set(keys) - {"bt", "sites", "lanzou", "quark", "uc", "baidu", "pan123", "aliyun", *P.EXTRA_NETDISK_KEYS, *P.EXTRA_CONTENT_KEYS}),
        "host_owner": {h: (k if k in keys else "") for h, k in (
            ("nicovideo.jp", "niconico"), ("nico.ms", "niconico"), ("pinterest.jp", "pinterest"),
            ("pin.it", "pinterest"), ("clips.twitch.tv", "twitch"), ("staff.tumblr.com", "tumblr"),
            ("tmblr.co", "tumblr"), ("bsky.app", "bluesky"))},
        "engines": V016_ENGINES + ["bt"] + added, "ids": V016_ID + [k for k in ("niconico",) if k in keys],
        "handle": V016_HANDLE + [k for k in ("bluesky", "pinterest", "twitch", "tumblr") if k in keys],
        "modules": V016_MODULES + [f"gallery_dl.extractor.{k}" for k in added if k in gdl_kernel],
        "net": V016_NET + [k for k in added if k != "sites"],
        "unknown_link": V016_UNKNOWN_LINK_ACTIVE + "".join(f" / {LINK_NAMES[k]}" for k in added),
        "limits": V016_KEYS + added, "sleep": V016_KEYS[:9] + added, "pacing": V016_PACING + added,
        "platforms": V016_KEYS[:9] + added, "library": V016_KEYS[:9] + added, "new_folders": sorted(added),
        "nico_keys": ["niconico:123", ""] if "niconico" in keys else ["", ""],
    }


def _child(og_tmp, child_env, **env) -> dict:
    code = _DERIVED + "\nprint('@@' + json.dumps(derived(), ensure_ascii=False))\n"
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=str(og_tmp),
                       env=child_env(og_tmp / "appdata", **env), capture_output=True, timeout=180)
    out = p.stdout.decode("utf-8", "replace")
    assert p.returncode == 0 and "@@" in out, out + p.stderr.decode("utf-8", "replace")
    return json.loads(out.split("@@", 1)[1])


def test_this_process_derives_every_table_from_its_registry():
    ns: dict = {}
    exec(_DERIVED, ns)
    got = ns["derived"]()
    want = _expected([p.key for p in P.REGISTRY])
    for k in want:
        assert got[k] == want[k], k


@pytest.mark.parametrize("env,keys", [
    ({"OG_V018_OFF": "all", "OG_V017_NO_BLUESKY": ""}, V016_KEYS + ["bluesky", "lanzou"] + list(P.V048_KEYS) + list(P.EXTRA_NETDISK_KEYS) + list(P.EXTRA_CONTENT_KEYS) + ["sites"]),
    ({"OG_V018_OFF": "twitch,tumblr", "OG_V017_NO_BLUESKY": ""}, V016_KEYS + ["bluesky", "niconico", "pinterest",
                                                                             "lanzou"] + list(P.V048_KEYS) + list(P.EXTRA_NETDISK_KEYS) + list(P.EXTRA_CONTENT_KEYS) + ["sites"]),
    ({"OG_V018_OFF": "twitch,tumblr", "OG_V017_NO_BLUESKY": "1"}, V016_KEYS + ["niconico", "pinterest", "lanzou"]
                                                                              + list(P.V048_KEYS) + list(P.EXTRA_NETDISK_KEYS) + list(P.EXTRA_CONTENT_KEYS) + ["sites"]),
    ({"OG_V018_OFF": "", "OG_V017_NO_BLUESKY": ""}, V016_KEYS + ["bluesky"] + list(V018_KEYS) + ["lanzou"]
     + list(P.V048_KEYS) + list(P.EXTRA_NETDISK_KEYS) + list(P.EXTRA_CONTENT_KEYS) + ["sites"]),
    # v0.47: the new platform's own switch - off, its links are 「其他网站」's again
    ({"OG_V047_OFF": "lanzou"}, V016_KEYS + ["bluesky"] + list(V018_KEYS) + list(P.V048_KEYS) + list(P.EXTRA_NETDISK_KEYS) + list(P.EXTRA_CONTENT_KEYS) + ["sites"]),
    # v0.48: the netdisk platforms' own switch
    ({"OG_V048_OFF": "all"}, V016_KEYS + ["bluesky"] + list(V018_KEYS) + ["lanzou"] + list(P.EXTRA_NETDISK_KEYS) + list(P.EXTRA_CONTENT_KEYS) + ["sites"]),
], ids=["v018-off", "twitch-tumblr-off", "and-no-bluesky", "all-on", "lanzou-off", "v048-off"])
def test_with_platforms_switched_off_everything_derived_goes_with_them(og_tmp, child_env, env, keys):
    keys = [k for k in keys if (k not in V018_KEYS or P.V018_ON[k]) and (k not in P.V047_KEYS or P.V047_ON[k])
            and (k not in P.V048_KEYS or P.V048_ON[k])]
    got = _child(og_tmp, child_env, **env)
    want = _expected(keys)
    for k in want:
        assert got[k] == want[k], (env, k, got[k])
