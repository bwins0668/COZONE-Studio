"""v0.18 contract step (C3): the older platforms route exactly as in v0.17.0 - offline, in this process.

``classify`` of v0.18 asks the platform a host belongs to (``router._owner``) and then its function in
``router.ROUTES`` (v0.17's branches moved into functions) or its rules (``router._by_rules``).
tests/tools/router_v017_ref.py is v0.17.0's router.py (a1f8978) as it was, only with absolute imports; it reads the
registry of v0.17.0 here (only the platforms with ``since`` <= 17 have rules).

The corpus: every link-shaped string of the text files under tests/ (the regex of tests/test_v014_pins.py), the
YouTube scout's shapes (``PROBE_OFFLINE``) and spelling variants of the host of each http(s) link - http, an
upper-case host, www. / m. in front, :443, user@, a trailing dot, a trailing slash added or dropped, an ``evil``
prefix and suffix, www.www. - about 22,000 links.  Each link is compared on: url / platform / kind / ident / tab /
list_id / section / key / legacy_key (or the error ``classify`` raises), and what ``subscriptions.sub_key`` /
``subscriptions.legacy_key``, ``task_state._url_key`` and ``worker.tab_error`` (its text) make of that route.

Only a link on a host of a platform added in v0.18 (``is_v018_host``; declared v018-new-hosts) may differ, and
v0.17.0 called every such link unknown.  v0.47 declaration (lanzou-new-hosts): the same holds for the hosts of
the lanzou netdisk platform (``v047_host``) - v0.17.0 called them unknown too.
"""
from __future__ import annotations

import importlib.util
import re
import sys
import time
from pathlib import Path

import pytest

from cozone.core import platforms as P
from cozone.core import router
from cozone.core import subscriptions as SUBS
from cozone.core import task_state as TS
from cozone.core import worker

TESTS = Path(__file__).resolve().parent
REF = TESTS / "tools" / "router_v017_ref.py"
FIELDS = ("url", "platform", "kind", "ident", "tab", "list_id", "section", "key", "legacy_key", "sub_key",
          "sub_legacy_key", "url_key", "tab_error")


def load_ref():
    """v0.17.0's router (tests/tools/router_v017_ref.py), with the rules of the platforms v0.17.0 had."""
    name = "router_v017_ref_corpus"
    mod = sys.modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(name, REF)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod                     # (its dataclasses look their module up)
        spec.loader.exec_module(mod)
        mod._RULED = tuple(e for e in mod._RULED if e[1].since <= 17)
    return mod


def v018_host(link: str) -> bool:
    """``link`` is on a host of a platform added in v0.18 (``is_v018_host`` of tests/test_contracts_v018_platforms.py:
    the host as ``classify`` reads it)."""
    from tests.test_contracts_v018_platforms import is_v018_host

    return is_v018_host(link)


def v047_host(link: str) -> bool:
    """v0.47 declaration (lanzou-new-hosts): ``link`` is on a host the lanzou descriptor claims,
    read the way ``classify`` reads it (lower case, one leading www. dropped)."""
    if not P.builtin("lanzou"):
        return False
    from urllib.parse import urlparse
    try:
        host = (urlparse(link if "://" in link else "https://" + link).hostname or "").lower()
    except ValueError:
        return False
    if host.startswith("www."):
        host = host[4:]
    p = P.info("lanzou")
    return host in p.hosts or host in p.short_hosts or any(host == d or host.endswith("." + d) for d in p.domains)


def host_variants(link: str) -> list[str]:
    """The spellings of the host of one http(s) link a host-based dispatch could get wrong (none for a link without a
    scheme, with user info, a port or an IPv6 host already)."""
    m = re.match(r"^(https?)://([^/?#]+)(.*)$", link, re.I)
    if not m:
        return []
    scheme, host, rest = m.groups()
    if "@" in host or ":" in host or "[" in host:
        return []
    bare = host[4:] if host.lower().startswith("www.") else host
    slash = f"{scheme}://{host}{rest[:-1]}" if rest.endswith("/") else f"{scheme}://{host}{rest}/"
    return [f"http://{host}{rest}", f"{scheme}://{host.upper()}{rest}", f"{scheme}://www.{bare}{rest}",
            f"{scheme}://m.{bare}{rest}", f"{scheme}://{host}:443{rest}", f"{scheme}://user@{host}{rest}",
            f"{scheme}://{host}.{rest}", f"{bare}{rest}", slash, f"{scheme}://evil{bare}{rest}",
            f"{scheme}://{bare}.evil.com{rest}", f"{scheme}://www.www.{bare}{rest}"]


def corpus() -> list[str]:
    from tests.test_v014_pins import PROBE_OFFLINE, harvested_links

    links = sorted(set(harvested_links()) | set(PROBE_OFFLINE))
    extra = sorted({v for u in links for v in host_variants(u)} - set(links))
    return links + extra


class _Memo:
    """``classify`` of one side, once per link (the key functions ask it again for the same text)."""

    def __init__(self, fn):
        self.fn, self.seen = fn, {}

    def __call__(self, url):
        hit = self.seen.get(url)
        if hit is None:
            try:
                hit = self.fn(url)
            except Exception as e:  # noqa: BLE001 - the error is what is compared
                hit = e
            self.seen[url] = hit
        if isinstance(hit, Exception):
            raise hit
        return hit


def v048_host(link: str) -> bool:
    """v0.48 declaration (netdisk-new-hosts): ``link`` is on a host a v0.48 netdisk descriptor
    claims (quark/uc/baidu/pan123/aliyun), read the way ``classify`` reads it."""
    if not any(P.builtin(k) for k in P.V048_KEYS):
        return False
    from urllib.parse import urlparse
    try:
        host = (urlparse(link if "://" in link else "https://" + link).hostname or "").lower()
    except ValueError:
        return False
    if host.startswith("www."):
        host = host[4:]
    return P.host_owner(host) in P.V048_KEYS


def v056_plus_host(link: str) -> bool:
    """v0.56-v0.64 declaration: ``link`` is on a host of ctfile/xunlei or v0.64 P5-P7 platforms."""
    later_keys = {p.key for p in P.REGISTRY if p.since >= 56 and P.builtin(p.key)}
    if not later_keys:
        return False
    from urllib.parse import urlparse
    try:
        host = (urlparse(link if "://" in link else "https://" + link).hostname or "").lower()
    except ValueError:
        return False
    if host.startswith("www."):
        host = host[4:]
    return P.host_owner(host) in later_keys


def observe(links: list[str], classify, monkeypatch) -> dict:
    """What one side makes of each link: the Route fields and what the key functions and the worker's refusal make
    of that Route (they are this tree's functions, handed the side's ``classify``)."""
    memo = _Memo(classify)
    monkeypatch.setattr(SUBS, "classify", memo)
    monkeypatch.setattr(TS, "classify", memo)
    out = {}
    for u in links:
        try:
            r = memo(u)
        except Exception as e:  # noqa: BLE001
            out[u] = {"error": f"{type(e).__name__}: {e}"}
            continue
        err = worker.tab_error(r)
        out[u] = {"url": r.url, "platform": r.platform.value, "kind": r.kind.value, "ident": r.ident, "tab": r.tab,
                  "list_id": r.list_id, "section": r.section, "key": r.key(), "legacy_key": r.legacy_key(),
                  "sub_key": SUBS.sub_key(u), "sub_legacy_key": SUBS.legacy_key(u), "url_key": TS._url_key(u),
                  "tab_error": f"{type(err).__name__}: {err}" if err is not None else ""}
    monkeypatch.undo()
    return out


@pytest.fixture(scope="module")
def both():
    links = corpus()
    mp = pytest.MonkeyPatch()
    t0 = time.perf_counter()
    old = observe(links, load_ref().classify, mp)
    new = observe(links, router.classify, mp)
    return links, old, new, time.perf_counter() - t0


def test_the_older_platforms_route_as_in_v017(both):
    links, old, new, seconds = both
    problems, changed, counts = [], [], {}
    for u in links:
        o, n = old[u], new[u]
        counts[o.get("platform", "error")] = counts.get(o.get("platform", "error"), 0) + 1
        if n == o:
            continue
        if (v018_host(u) or v047_host(u) or v048_host(u) or v056_plus_host(u)) and o.get("platform") == "unknown":
            changed.append(u)
        else:
            problems.append(f"{u}: {o} -> {n}")
    assert problems == [], problems[:10]
    # the corpus is what the docstring says, and every older platform is in it
    assert len(links) >= 20000, len(links)
    for p in ("instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu", "youtube"):
        assert counts.get(p, 0) >= 300, (p, counts)
    assert counts.get("bt", 0) >= 50, counts        # (a magnet link has no host to spell otherwise)
    if P.builtin("bluesky"):
        assert counts.get("bluesky", 0) >= 50, counts
    assert counts.get("unknown", 0) >= 2000 and counts.get("error", 0) >= 1, counts
    # only the hosts of this round's platforms changed, and they were unknown links in v0.17.0
    # (v0.47: the lanzou netdisk hosts join the declared set)
    assert all(old[u]["platform"] == "unknown" and (new[u]["platform"] in P.NEW_IN_V018
               or new[u]["platform"] in P.new_in(47) or new[u]["platform"] in P.new_in(48)
               or new[u]["platform"] in ("ctfile", "xunlei") or new[u]["platform"] in P.new_in(64))
               for u in changed), changed[:5]
    assert seconds < 60, seconds                    # (a guard against a runaway loop, not a time budget)


def test_every_route_field_is_compared(both):
    links, old, _new, _s = both
    sample = next(v for v in old.values() if "error" not in v and v["tab"])
    assert tuple(sample) == FIELDS
    assert sample["tab_error"].startswith("UnsupportedError: ")


def test_the_new_hosts_route_to_their_platforms_only_with_their_switch_on(both):
    links, old, new, _s = both
    for u in links:
        n = new[u]
        if "error" in n or n["platform"] not in P.NEW_IN_V018:
            continue
        assert v018_host(u) and P.builtin(n["platform"]), u
        assert old[u]["platform"] == "unknown", u


def test_the_reference_is_v017s_router_with_absolute_imports():
    """tests/tools/router_v017_ref.py is a1f8978:omnigrab/core/router.py with its relative imports made absolute
    (skipped where git or that commit is not at hand)."""
    import subprocess

    try:
        blob = subprocess.run(["git", "show", "a1f8978:omnigrab/core/router.py"], cwd=str(TESTS.parent),
                              capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        pytest.skip(f"git is not at hand ({e})")
    if blob.returncode != 0:
        pytest.skip("a1f8978 is not at hand")
    text = blob.stdout.decode("utf-8")
    for rel, absolute in (("from . import platforms", "from cozone.core import platforms"),
                          ("from .models import", "from cozone.core.models import"),
                          ("from .platforms import", "from cozone.core.platforms import"),
                          ("from .torrent_meta import", "from cozone.core.torrent_meta import")):
        assert text.count(rel) == 1, rel
        text = text.replace(rel, absolute)
    assert REF.read_bytes() == text.encode("utf-8")
    ref = load_ref()
    assert [e[0].value for e in ref._RULED] == [p.key for p in P.REGISTRY if p.rules and p.since <= 17]
