"""v0.16 C14: what the behaviour-diff gate cannot see, compared with v0.15.0 (6c76890) itself.

The gate (tests/tools/behaviour_diff.py) drives the scheduler and the listing markers only.  These 15 pins run the same
driver (tests/tools/v016_pin_probe.py) on a ``git archive`` of 6c76890 (the gate's cache, ``tree_for_ref``) and on
the working tree, each in its own child interpreter whose ``sys.path`` starts with that tree (its own %APPDATA% under
the pin's scratch folder), and compare the JSON.  A difference no pin declares fails:

1.  ``registry``: settings.PLATFORMS / LOGIN_PLATFORMS, models.LONG_PLATFORMS / LIBRARY_PLATFORMS / PLATFORM_LABELS /
    KIND_LABELS / Platform, task_model.PLATFORM_COLORS (its keys), probe_urls.PLATFORMS / PROBE_SINGLE /
    PROBE_PROFILE, DEFAULT_LIMITS / DEFAULT_SLEEP, and every old settings key's default - contents, order and type.
    Declared: the C12 keys follow the old ones (``V016_KEYS``).
2.  ``routes``: classify (every Route field) / key / legacy_key / _url_key / extract_urls on the v0.14 corpus
    (tests/test_v014_pins.py) and on bulk lines (links with , | ; tab suffixes, two per line).  Nothing declared.
3.  ``gdl_hints``: every ``*_HINT(S)`` pattern of gdl_runner, ``errors.classify_message`` and ``local_kind`` on ~200
    gallery-dl log lines (login / 429 / not found / this machine / one post / a listing page / the size cap).
    Declared: lines with 「redirect to challenge page」 / 「redirect to home page」 (G2's two new classes); a pattern
    only the new tree has matches nothing else.
4.  ``ig_429``: an anonymous Instagram profile (240 posts, HTTP 429 from post 120 on), five 只补新内容 updates 8 h
    apart through run_worker -> InstagramEngine -> IGClient (a fake session, a fake clock): the GraphQL requests per
    run are 13, 13, 13, 1, 1, and every event, marker and file is byte-identical.
5.  ``gdl_x_tt``: X and TikTok through run_gallery_dl with a fake gallery-dl extractor (dry-run, then again with the
    planned files on disk: skips and the per-post streak; a listing cut by a 429): identical events.
6.  ``progress``: TaskState.progress() / display_progress() after every event of an event corpus.
7.  ``worker``: run_worker with a stub engine on the v0.14 worker corpus: identical events.
8.  ``bulk_claim_single``: the claim order of single-platform batches (file order, duplicates, exclusions, settles
    and releases in between).  The fair claim of mixed batches has its own unit tests (G3).
9.  ``tasks_json``: tasks.json written by each side, read by both.  Declared: ``error_reason`` (written by v0.16
    while set, ignored by v0.15).
10. ``settings_roundtrip``: settings.json written by each side, loaded and saved by both.  Declared: v0.16 adds the
    C12 keys (``auto_update_kernel`` takes ``check_updates``, ``health_probe_scope`` follows ``health_probe``); v0.15
    drops them.
11. ``scheduler_state``: export_waits of each side read by both sides' import_waits.
12. ``bulk_db``: a 6c76890 bulk_queue.sqlite3 (batches in every state) in v0.16, and the same database after v0.16's
    ``ensure_v016_schema`` in 6c76890: counts, claims and resuming a paused batch are the same.
13. ``priority_order``: queue_order with NORMAL / AUTO tasks (add, 置顶, 移到队尾, pause, resume).
14. ``subscriptions_roundtrip``: subscriptions.json (an ok, a partial, a failed and a local run, paused, interval,
    a removal undone - v0.16 writes subscriptions.json.bak first -, removal) written by each side, read by both.
15. ``login_guard``: verification holds written by each side are read by both (``held``) and lifted (``release``).

``test_the_pins_see_a_planted_change`` proves several of them are not blind (a copy of the working tree with one changed
line).  Skipped when git or the commit is not at hand.  About a minute (two children per pin, side by side).

v0.17 (the comparison is still with 6c76890).  Declared since, and nothing else: pin 1 - the platform tables only gain
the keys of the platforms added in v0.17 (``V017_GROWN``; the per-platform dicts of the old settings' defaults,
``PLATFORM_TABLES``); pin 2 - a link on one of Bluesky's hosts is no unknown link any more, and ``extract_urls`` may
differ in where links end (``routes_problems``); pin 7 - the unknown-link text names the new platforms after v0.15's
names; pin 10 - the per-platform tables of settings.json gain the new keys (``settings_up_problems``).
"""
from __future__ import annotations

import copy
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
PROBE = TESTS / "tools" / "v016_pin_probe.py"
FIX = TESTS / "fixtures"
T0 = 1_800_000_000.0
# the C12 keys, after the old ones and in this order (pin 1, pin 10)
V016_KEYS = ["my_platforms", "health_probe_scope", "paused_platforms", "ig_pacing", "bulk_pacing", "bulk_breaker",
             "bulk_resume_on_start", "auto_update_kernel", "last_seen_version"]
NEW_REDIRECTS = ("redirect to challenge page", "redirect to home page")


def _gate():
    spec = importlib.util.spec_from_file_location("behaviour_diff_v016_pins", TESTS / "tools" / "behaviour_diff.py")
    bd = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bd                     # (its dataclasses look their module up)
    spec.loader.exec_module(bd)
    return bd


def _old_tree() -> Path:
    bd = _gate()
    try:
        return bd.tree_for_ref(bd.V015_REF)
    except (bd.GateError, OSError) as e:
        pytest.skip(f"{bd.V015_REF} is not available here ({e})")


def run_pin(pin: str, data: dict, og_tmp: Path, child_env, new_tree: Path = ROOT, sides=("old", "new")) -> dict:
    """``{side: what the probe observed for pin}`` on 6c76890 ("old") and on ``new_tree`` ("new"), side by side."""
    trees = {"old": _old_tree(), "new": new_tree}
    work = og_tmp / pin
    work.mkdir(parents=True, exist_ok=True)
    src = work / "in.json"
    src.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    env = child_env()
    env.pop("PYTHONPATH", None)                     # (each child imports its own tree only)
    procs = {}
    for side in sides:
        scratch = work / side / "s"                 # (one folder name for both sides: paths read the same)
        scratch.mkdir(parents=True, exist_ok=True)
        dst = work / f"{side}.json"
        cmd = [sys.executable, "-I", "-X", "utf8", str(PROBE), str(trees[side]), pin, str(src), str(dst), str(scratch)]
        procs[side] = (subprocess.Popen(cmd, cwd=str(scratch), env=env, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE), dst)
    out = {}
    for side, (p, dst) in procs.items():
        try:
            o, e = p.communicate(timeout=300)
        except subprocess.TimeoutExpired:
            p.kill()
            raise
        text = o.decode("utf-8", "replace") + e.decode("utf-8", "replace")
        assert p.returncode == 0 and f"@@PIN {pin} done" in text, f"{side} probe failed:\n{text[-4000:]}"
        out[side] = json.loads(dst.read_text("utf-8"))
    return out


def run_both(pin: str, data: dict, og_tmp: Path, child_env, new_tree: Path = ROOT) -> tuple[dict, dict]:
    got = run_pin(pin, data, og_tmp, child_env, new_tree)
    return got["old"], got["new"]


def diff_paths(a, b, path: str = "", out=None, limit: int = 12) -> list:
    """Where two JSON values differ (at most ``limit`` paths)."""
    out = [] if out is None else out
    if len(out) >= limit or a == b:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in [*a, *(k for k in b if k not in a)]:
            diff_paths(a.get(k, "<missing>"), b.get(k, "<missing>"), f"{path}.{k}", out, limit)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            diff_paths(x, y, f"{path}[{i}]", out, limit)
    else:
        out.append(f"{path}: {json.dumps(a, ensure_ascii=False)[:300]} -> {json.dumps(b, ensure_ascii=False)[:300]}")
    return out


# ====================================================================== ① registry
# v0.17 (declared): the tables that only gain the keys of the platforms added since (bluesky, sites) - after the old
# entries, which stay as they are; the enum and its labels gain them before ``unknown``, which stays last (name -> how
# many old entries stay last).  The per-platform dicts among the old settings' defaults (PLATFORM_TABLES) gain the
# same keys.
V017_GROWN = {"PLATFORMS": 0, "PLATFORM_COLORS": 0, "LIBRARY_PLATFORMS": 0, "DEFAULT_LIMITS": 0, "DEFAULT_SLEEP": 0,
              "Platform": 1, "PLATFORM_LABELS": 1}


def _grown(old: list, new, tail: int = 0) -> str:
    """'' when ``new`` is ``old`` plus keys the v0.17 registry added (``declared_append``: the old part unchanged and
    first), put in before the last ``tail`` entries; else what is wrong.  Entries: keys or ``[key, value]`` pairs."""
    from tests.test_contracts_v017_platforms import declared_append

    def table(entries: list):
        return dict(map(tuple, entries)) if entries and isinstance(entries[0], list) else list(entries)

    if not isinstance(new, list):
        return f"{old} -> {new}"
    cut_old, cut_new = len(old) - tail, len(new) - tail
    try:
        assert new[cut_new:] == old[cut_old:], f"the last {tail} changed: {old[cut_old:]} -> {new[cut_new:]}"
        declared_append(table(old[:cut_old]), table(new[:cut_new]))
    except AssertionError as e:
        return str(e) or f"{old} -> {new}"
    return ""


def registry_problems(old: dict, new: dict) -> list:
    from cozone.core.platforms import ADDED

    problems = []
    for k in old:
        if k in ("settings_keys", "settings_defaults"):
            continue
        if k in V017_GROWN:
            why = _grown(old[k], new.get(k), V017_GROWN[k])
            if why:
                problems.append(f"{k}: {why}")
        elif new.get(k) != old[k]:
            problems.append(f"{k}: {old[k]} -> {new.get(k)}")
    ok, nk = old["settings_keys"], new["settings_keys"]
    if nk[:len(ok)] != ok:
        problems.append(f"old settings keys moved: {diff_paths(ok, nk[:len(ok)])}")
    if nk[len(ok):] != V016_KEYS:
        problems.append(f"new settings keys {nk[len(ok):]} (declared {V016_KEYS})")
    od, nd = old["settings_defaults"], new["settings_defaults"]
    for k in od:
        o, n = od[k], nd.get(k)
        if k in PLATFORM_TABLES and isinstance(o, dict) and isinstance(n, dict):
            # (the probe sorts keys: the old entries' values and which keys were added)
            if {p: n.get(p) for p in o} != o or not set(n) - set(o) <= set(ADDED):
                problems.append(f"default {k}: {o} -> {n} (only {list(ADDED)} may be added)")
        elif n != o:
            problems.append(f"default {k}: {o} -> {n}")
    return problems


def test_registry_lists_and_old_setting_defaults_are_v015s(og_tmp, child_env):
    from tests.tools.v019_settings_rules import legacy_registry
    old, new = run_both("registry", {}, og_tmp, child_env)
    assert registry_problems(old, legacy_registry(new)) == []
    assert old["PLATFORMS"][-1] == "youtube" and old["LONG_PLATFORMS"] == ["bt"] and len(old["settings_keys"]) == 54
    assert old["PLATFORM_COLORS"] == old["PLATFORMS"] + ["bt"] and old["Platform"][-1] == "unknown"


# ====================================================================== ② routes
def bulk_lines(links: list) -> list:
    out = []
    for i, u in enumerate(links):
        nxt = links[(i * 11 + 5) % len(links)]
        out += [f"{u},", f"{u}|备注", f"{u};", f"{u},{nxt}", f"{u} | {nxt}", f"{u};{nxt};", f"作者,{u}", f"{u}\t说明",
                f"\"{u}\",\"x\""]
    return out


def route_inputs() -> tuple[list, list]:
    from tests.test_v014_pins import route_links, route_texts

    links = route_links()
    texts = route_texts(links) + bulk_lines(links[::3])
    return links, texts


def routes_problems(old: dict, new: dict, links: list, texts: list) -> tuple[list, dict]:
    """What differs without being declared.  v0.17 declares two things: a link on a host of a platform added since
    (Bluesky's hosts: v0.15 called it unknown) may route differently (v017-bluesky-hosts), and ``extract_urls`` may
    differ in where links end (v017-link-ends: ``link_ends_declared`` - what the new rules make of the links v0.15
    found, nothing else).  v0.18 declares one more (v018-new-hosts): a link on a host of a platform added in v0.18
    (``is_v018_host``) that v0.15 called unknown (counted apart)."""
    from tests.test_contracts_v017_platforms import is_v017_host, link_ends_declared
    from tests.test_contracts_v018_platforms import is_v018_host
    from tests.test_v018_link_ends import link_ends_declared_v018
    from tests.tools.v019_legacy_links import legacy_ed2k_then_bt_magnet, legacy_invalid_magnet_bare_lines
    from tests.tools.v018_pin_rules import identity
    from tests.tools.studio70_legacy_platforms import declared_route

    problems, counts = [], {"new_hosts": 0, "v018_hosts": 0, "link_ends": 0}
    for u in links:
        o, n = old["links"][u], new["links"][u]
        if n == o:
            continue
        if is_v017_host(u) and o.get("platform") == "unknown":
            counts["new_hosts"] += 1
        elif is_v018_host(u) and o.get("platform") == "unknown":
            counts["v018_hosts"] += 1
        elif declared_route(u, o, n):
            pass  # explicitly declared post-v018 platforms have independent route suites
        elif identity({'url': u}, o, n):
            pass  # v018-bulk-site-url-identity; only existing generic identity fields may differ
        else:
            problems.append(f"{u}: {o} -> {n}")
    for t in texts:
        o, n = old["texts"][t], new["texts"][t]
        if n == o:
            continue
        if (link_ends_declared(t, o, n) or link_ends_declared_v018(o, n, text=t)
                or legacy_invalid_magnet_bare_lines(o, n, text=t)
                or legacy_ed2k_then_bt_magnet(o, n, text=t)):
            counts["link_ends"] += 1
        else:
            problems.append(f"extract_urls({t!r}): {o} -> {n}")
    return problems, counts


def test_routes_of_every_link_and_bulk_line_are_v015s(og_tmp, child_env):
    links, texts = route_inputs()
    old, new = run_both("routes", {"links": links, "texts": texts}, og_tmp, child_env)
    problems, counts = routes_problems(old, new, links, texts)
    assert problems == [], problems[:10]
    assert len(links) >= 1500 and len(texts) >= 9000
    assert sum(1 for v in old["links"].values() if v.get("platform") not in (None, "unknown")) >= 900
    # the declared differences stay what they are: a few links on Bluesky's hosts, link ends in a part of the texts
    assert counts["new_hosts"] <= 100 and len(texts) - counts["link_ends"] >= 12000, counts


# ====================================================================== ③ gallery-dl log hints
_HINT_MESSAGES = [
    # login / authorization
    "AuthenticationError: Invalid username or password", "AuthorizationError: Login required",
    "AuthRequired: this content requires login", "login required", "This account requires login",
    "requires authentication", "requires cookies", "401 Unauthorized", "HTTP redirect to login page (https://www."
    "instagram.com/accounts/login/)", "Unable to retrieve Tweets from this timeline",
    # the two new classes (declared)
    "HTTP redirect to challenge page (https://www.instagram.com/challenge/)",
    "HTTP redirect to home page (https://www.instagram.com/)", "AbortExtraction: HTTP redirect to challenge page",
    "AbortExtraction: HTTP redirect to home page (https://www.instagram.com/)",
    # rate limits
    "HTTP Error 429: Too Many Requests", "429 Too Many Requests", "'429 Too Many Requests' for 'https://x.com/i/api'",
    "rate limit exceeded", "Rate-limit reached", "ratelimit", "Waiting for 5 minutes until 21:10:08 (rate limit)",
    "Waiting until 21:10:08 (rate limit)", "error 4290", "/v4/429/x", "HttpError: 429",
    # not found
    "NotFoundError: Requested user could not be found", "404 Not Found", "The account does not exist",
    "user not found", "account doesn't exist", "This post has been deleted", "Tweet does not exist",
    # this machine
    "OSError: [Errno 28] No space left on device", "[Errno 2] No such file or directory: 'C:\\\\dl\\\\x'",
    "SSLError: certificate verify failed", "Could not find a suitable TLS CA certificate bundle (cacert.pem)",
    "CERTIFICATE_VERIFY_FAILED", "NameResolutionError: Failed to resolve 'x.com'", "getaddrinfo failed",
    "ProxyError: Unable to connect to proxy", "NewConnectionError: Connection refused",
    "Max retries exceeded with url: /api", "ConnectionResetError: [WinError 10054]", "Read timed out",
    # one post / a listing page / the size cap
    "Failed to extract post 1234567890", "Error while extracting media files", "Missing media in post",
    "Login required to access this post", "Requested post not available", "failed to retrieve item_list page 3",
    "Failed to retrieve post page 12", "File size larger than allowed maximum (52428800 > 1048576)",
    # neutral
    "Downloading https://pbs.twimg.com/media/a.jpg", "Skipping 'a.jpg' (already exists)", "No results for query",
    "Unsupported URL 'https://example.com/'", "HTTP Error 500: Internal Server Error", "HTTP Error 503",
    "解析失败", "JSONDecodeError: Expecting value", "KeyError: 'data'", "",
]
_HINT_PREFIXES = ["", "[instagram][error] ", "[twitter][warning] ", "[tiktok][error] "]


def hint_lines() -> list:
    return [p + m for m in _HINT_MESSAGES for p in _HINT_PREFIXES]


def hints_problems(old: dict, new: dict) -> list:
    problems = []
    gone = set(old["patterns"]) - set(new["patterns"])
    if gone:
        problems.append(f"patterns gone: {sorted(gone)}")
    added = set(new["patterns"]) - set(old["patterns"])
    for line, o in old["lines"].items():
        if any(x in line.lower() for x in NEW_REDIRECTS):
            continue                                    # (declared: G2's two new classes)
        n = new["lines"][line]
        changed = {k: (o[k], n.get(k)) for k in o if n.get(k) != o[k]}
        claimed = [k for k in added if n.get(k)]
        if changed or claimed:
            problems.append(f"{line!r}: changed {changed}, new patterns {claimed}")
    return problems


def test_gallery_dl_log_lines_are_classified_as_in_v015(og_tmp, child_env):
    lines = hint_lines()
    old, new = run_both("gdl_hints", {"lines": lines}, og_tmp, child_env)
    assert hints_problems(old, new) == []
    assert len(lines) >= 200 and {"LOGIN_HINTS", "RATE_HINTS", "NOTFOUND_HINTS"} <= set(old["patterns"])
    assert old["lines"]["HTTP Error 429: Too Many Requests"]["RATE_HINTS"]
    assert old["lines"]["[instagram][error] HTTP redirect to login page (https://www.instagram.com/accounts/login/)"][
        "LOGIN_HINTS"]


# ====================================================================== ④ the Instagram 429 wall
IG_WALL = {"user": "wall_user", "posts": 240, "wall": 120, "runs": 5, "gap_h": 8}


def test_the_instagram_429_wall_path_is_byte_identical(og_tmp, child_env):
    old, new = run_both("ig_429", IG_WALL, og_tmp, child_env)
    assert [r["posts"] for r in old["runs"]] == [13, 13, 13, 1, 1]
    assert old["runs"][-1]["marker"]["stuck"] == 2 and old["runs"][-1]["marker"]["depth"] == 120
    assert new == old, diff_paths(old, new)


# ====================================================================== ⑤ X / TikTok through run_gallery_dl
def _fixture_msgs(platform: str) -> list:
    return json.loads((FIX / platform / "gdl_messages.json").read_text("utf-8"))["data"]


def gdl_cases() -> list:
    x_dir, x_url = [m["kwdict"] for m in _fixture_msgs("x")]
    t_dir, t_url = [m["kwdict"] for m in _fixture_msgs("tiktok")]
    single_x = [["dir", x_dir], ["url", "https://media.invalid/a.jpg", x_url]]
    timeline = []
    for tid in range(300, 294, -1):
        timeline += [["dir", dict(x_dir, tweet_id=tid)],
                     ["url", f"https://media.invalid/{tid}.jpg", dict(x_url, tweet_id=tid, num=1, count=1,
                                                                       extension="jpg", filename=f"m{tid}")]]
    cut = timeline[:4] + [["raise", "429 Too Many Requests"]]
    tt_video = [["dir", t_dir], ["url", "https://media.invalid/v.mp4", t_url]]
    tt_profile = []
    for k in range(4):
        pid = str(int(t_url.get("id") or 7702504724049743117) - k)
        tt_profile += [["dir", dict(t_dir, id=pid)], ["url", f"https://media.invalid/{pid}.mp4", dict(t_url, id=pid)]]
    x_root, t_root = "https://x.com", "https://www.tiktok.com"
    return [
        {"name": "x_single", "platform": "x", "kind": "single", "url": "https://x.com/i/status/2116256206922616862",
         "root": x_root, "prefix": "https://x.com/i/status/", "messages": single_x, "captions": True},
        {"name": "x_timeline", "platform": "x", "kind": "profile", "url": "https://x.com/NASA/media", "root": x_root,
         "prefix": "https://x.com/NASA/media", "messages": timeline, "options": {"stop_on_existing": 3},
         "prewrite": 1},
        {"name": "x_cut", "platform": "x", "kind": "profile", "url": "https://x.com/NASA/tweets", "root": x_root,
         "prefix": "https://x.com/NASA/tweets", "messages": cut, "options": {"stop_on_existing": 3}},
        {"name": "tt_video", "platform": "tiktok", "kind": "single", "root": t_root,
         "url": "https://www.tiktok.com/@nasa/video/7702504724049743117", "prefix": "https://www.tiktok.com/@nasa/video/",
         "messages": tt_video, "captions": True},
        {"name": "tt_profile", "platform": "tiktok", "kind": "profile", "url": "https://www.tiktok.com/@nasa",
         "root": t_root, "prefix": "https://www.tiktok.com/@nasa", "messages": tt_profile,
         "options": {"stop_on_existing": 1}, "prewrite": 1},
    ]


def test_x_and_tiktok_through_gallery_dl_are_v015s(og_tmp, child_env):
    old, new = run_both("gdl_x_tt", {"cases": gdl_cases()}, og_tmp, child_env)
    assert new == old, diff_paths(old, new)
    assert old["x_single"]["first"]["counts"][0] >= 1 and old["x_single"]["first"]["raised"] is None
    second = old["x_timeline"]["second"]["counts"]
    assert second[0] == 1 and second[1] == 3, ("the streak stops after 3 existing posts", second)
    assert old["tt_profile"]["second"]["counts"][:2] == [1, 1]


# ====================================================================== ⑥ progress
def progress_cases() -> list:
    web = [{"t": "total", "n": 3}, {"t": "bytes", "name": "a.jpg", "done": 0, "total": 100},
           {"t": "bytes", "name": "a.jpg", "done": 50, "total": 100},
           {"t": "file", "status": "ok", "path": "C:\\d\\a.jpg"},
           {"t": "bytes", "name": "b.mp4", "done": 10, "total": 1000}, {"t": "total", "n": 4},
           {"t": "bytes", "name": "b.mp4", "done": 900, "total": 1000},
           {"t": "file", "status": "skip", "path": "C:\\d\\c.jpg"},
           {"t": "file", "status": "ok", "path": "C:\\d\\b.mp4"},
           {"t": "file", "status": "fail", "path": "C:\\d\\d.jpg"},
           {"t": "status", "status": "done"}]
    gdl = []
    for i in range(1, 25):
        gdl.append({"t": "total", "n": i})
        gdl.append({"t": "bytes", "name": f"{i}.jpg", "done": 30, "total": 60})
        if i > 3:
            gdl.append({"t": "file", "status": "ok", "path": f"C:\\d\\{i - 3}.jpg"})
    streams = [{"t": "total", "n": 1}, {"t": "bytes", "name": "v.f137.mp4", "done": 100, "total": 4000},
               {"t": "bytes", "name": "v.f140.m4a", "done": 50, "total": 1000},
               {"t": "bytes", "name": "v.f137.mp4", "done": 4000, "total": 4000},
               {"t": "bytes", "name": "v.f140.m4a", "done": 1000, "total": 1000},
               {"t": "file", "status": "ok", "path": "C:\\d\\v.mp4"}]
    bt = [{"t": "transfer", "state": "metadata", "peers": 3}, {"t": "transfer", "state": "downloading", "done": 0,
                                                                "total": 5000, "got": 0},
          {"t": "transfer", "state": "downloading", "done": 2500, "total": 5000, "got": 2500, "down": 100},
          {"t": "transfer", "state": "finished", "done": 5000, "total": 5000, "got": 5000},
          {"t": "file", "status": "ok", "path": "C:\\bt\\x.iso"}]
    return [{"name": "web", "url": "https://x.com/someone/status/1", "platform": "x", "kind": "single", "events": web},
            {"name": "gdl", "url": "https://www.instagram.com/someone/", "platform": "instagram", "kind": "profile",
             "events": gdl},
            {"name": "streams", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "platform": "youtube",
             "kind": "single", "events": streams},
            {"name": "bt", "url": "magnet:?xt=urn:btih:" + "c" * 40, "platform": "bt", "kind": "single",
             "events": bt}]


def test_task_progress_on_an_event_corpus_is_v015s(og_tmp, child_env):
    cases = progress_cases()
    old, new = run_both("progress", {"cases": cases}, og_tmp, child_env)
    assert new == old, diff_paths(old, new)
    assert old["web"][-1] == [1.0, 1.0] and len(old["gdl"]) == len(cases[1]["events"])


# ====================================================================== ⑦ worker
def test_worker_events_with_a_stub_engine_are_v015s(og_tmp, child_env):
    from tests.test_v014_pins import worker_links

    from tests.test_v014_pins import V014_UNKNOWN, worker_problems

    links = worker_links()
    old, new = run_both("worker", {"links": links}, og_tmp, child_env)
    # v0.17 (declared: v017-unknown-link-text): an unknown link's message names the platforms added since, after
    # v0.15's text; every other event of every link is v0.15's
    problems, unknown = worker_problems(old, new, links, old_text=V014_UNKNOWN)
    assert problems == [], problems[:5]
    assert len(links) >= 200 and sum(1 for u in links if old[u]["engine"]) >= 150 and unknown >= 10


# ====================================================================== ⑧ bulk claim order, one platform
def test_single_platform_bulk_claims_keep_file_order(og_tmp, child_env):
    first = [f"https://x.com/reader/status/{20000 + i}" for i in range(40)]
    text0 = "\n".join(first[:20] + ["not a link", first[3], "  "] + first[20:])
    text1 = "\n".join([f"https://x.com/other/status/{30000 + i}" for i in range(15)] + [first[5]])
    steps = [{"n": 7}, {"n": 7, "exclude": ["x:single:20008", "x:single:20009"], "settle": [0, 1], "release": [2]},
             {"n": 30, "settle": [3, 4, 5]}, {"n": 50}]
    old, new = run_both("bulk_claim_single", {"texts": [text0, text1], "steps": steps}, og_tmp, child_env)
    assert new == old, diff_paths(old, new)
    order = [row[0] for step in old["steps"] for row in step]
    assert order[:7] == first[:7] and len(order) == len(set(order)) + 1, "file order; the released row comes back"


# ====================================================================== ⑨ tasks.json both ways
TASK_CASES = [
    {"id": "q1", "url": "https://www.instagram.com/someone/", "platform": "instagram", "kind": "profile"},
    {"id": "r1", "url": "https://x.com/someone/status/1", "platform": "x", "kind": "single",
     "fields": {"status": "running", "ok": 3, "total": 9}},
    {"id": "p1", "url": "https://www.douyin.com/user/someone", "platform": "douyin", "kind": "profile",
     "fields": {"status": "paused", "message": "已暂停（续传点已保留）", "interrupted": True}},
    {"id": "d1", "url": "https://www.tiktok.com/@someone", "platform": "tiktok", "kind": "profile",
     "fields": {"status": "done", "incomplete": True, "message": "不完整：完成：新下载 3，已存在 0", "ok": 3,
                "total": 3, "priority": 10, "order": 4}},
    {"id": "f1", "url": "https://weibo.com/u/123", "platform": "weibo", "kind": "profile",
     "fields": {"status": "failed", "error_kind": "transient", "message": "下载进程意外退出", "retries": 1},
     "error_reason": "process_lost"},
    {"id": "n1", "url": "https://www.instagram.com/other/", "platform": "instagram", "kind": "profile",
     "fields": {"status": "need_login", "error_kind": "need_login", "message": "匿名访问受限"},
     "error_reason": "anon_refused"},
    {"id": "b1", "url": "https://www.bilibili.com/video/BV1xx411c7mD", "platform": "bilibili", "kind": "single",
     "fields": {"priority": 20, "local_wait": "disk", "band_need": 5000, "side_ok": 1, "settled_ok": 2}},
    {"id": "t1", "url": "magnet:?xt=urn:btih:" + "d" * 40, "platform": "bt", "kind": "single",
     "options": {"bt": {"files": [0, 2]}},
     "fields": {"xfer": {"name": "x.iso", "state": "downloading", "done": 10, "total": 100, "uploaded": 1, "files": 2},
                "status": "paused"}},
]


def test_tasks_json_both_ways(og_tmp, child_env):
    w = run_pin("tasks_write", {"cases": TASK_CASES}, og_tmp / "w", child_env)
    old_file, new_file = w["old"]["file"], w["new"]["file"]
    declared = {c["id"]: c["error_reason"] for c in TASK_CASES if "error_reason" in c}
    bare = [{k: v for k, v in d.items() if k != "error_reason"} for d in json.loads(new_file)]
    assert bare == json.loads(old_file), diff_paths(json.loads(old_file), bare)
    assert {d["spec"]["id"]: d["error_reason"] for d in json.loads(new_file) if "error_reason" in d} == declared
    r = run_pin("tasks_read", {"files": {"old": old_file, "new": new_file}}, og_tmp / "r", child_env)
    o, n = r["old"], r["new"]
    assert o["new"] == o["old"], diff_paths(o["old"], o["new"])            # v0.15 ignores error_reason
    assert n["old"] == o["old"], diff_paths(o["old"], n["old"])            # v0.16 reads a v0.15 file the same
    assert [{k: v for k, v in d.items() if k != "error_reason"} for d in n["new"]] == n["old"]
    assert {d["spec"]["id"]: d["error_reason"] for d in n["new"] if "error_reason" in d} == declared


# ====================================================================== ⑩ settings.json both ways
SETTINGS_OLD = {"max_tasks": 3, "check_updates": False, "health_probe": False, "theme": "dark", "watch_clipboard": True,
                "incremental": False, "stop_on_existing": 25, "yt_pace": "fast", "bt_up_kb": 256, "archive_days": 7,
                "min_free_gb": 5.0, "limits": {"instagram": 1, "x": 1, "bt": 3}, "auto_retry": 2,
                "quality_cap": {"bilibili": 1080, "youtube": 720}, "proxy": "http://127.0.0.1:7890",
                "proxy_policy": {"douyin": "direct"}, "window_enabled": True, "window_start": "01:00"}
SETTINGS_NEW = {"my_platforms": ["instagram", "douyin", "youtube"], "health_probe_scope": "off",
                "ig_pacing": {"mode": "after_block", "rest_s": [40, 80], "session_h": 2, "session_rest_min": 30,
                              "after_block_h": 12},
                "bulk_breaker": 3, "auto_update_kernel": True, "last_seen_version": "0.16.0",
                "paused_platforms": {"instagram": {"reason": "soft_block", "since": T0}}}
# v0.17 (declared): the per-platform tables of settings.json gain the keys of the platforms added since (the probe
# sorts keys: their place after the old ones is the registry pin's and test_contracts_v017_core's); every other old
# key, and every old entry of these tables, keeps its value
PLATFORM_TABLES = ("limits", "sleep", "proxy_policy", "proxy_custom", "cookies", "quality_cap")


def settings_up_problems(old_file: dict, up: dict) -> list:
    """What the working tree changed in a v0.15 settings.json it read and saved (nothing but the declared keys)."""
    from cozone.core.platforms import ADDED

    problems = []
    for k, v in old_file.items():
        new = up[k]
        if k in PLATFORM_TABLES and isinstance(new, dict) and isinstance(v, dict):
            added = sorted(p for p in new if p not in v)
            if {p: new.get(p) for p in v} != v or not set(added) <= set(ADDED):
                problems.append(f"{k}: {v!r} -> {new!r} (only {list(ADDED)} may be added)")
        elif new != v:
            problems.append(f"{k}: {v!r} -> {new!r}")
    return problems


def test_settings_both_ways(og_tmp, child_env):
    from tests.tools.v019_settings_rules import legacy_document
    from tests.tools.studio70_legacy_platforms import legacy_table_defaults
    w = run_pin("settings_write", {"old": SETTINGS_OLD, "new": SETTINGS_NEW}, og_tmp / "w", child_env)
    old_file, new_file = json.loads(w["old"]["file"]), legacy_document(json.loads(w["new"]["file"]))
    assert set(new_file) - set(old_file) == set(V016_KEYS) and set(old_file) <= set(new_file)
    r = run_pin("settings_read", {"files": {"old": w["old"]["file"], "new": w["new"]["file"]}}, og_tmp / "r",
                child_env)
    o, n = r["old"], r["new"]
    for read in n.values():
        read["saved"] = legacy_document(read["saved"])
    assert o["old"] == {"saved": old_file, "errors": []} and n["new"] == {"saved": new_file, "errors": []}
    up = n["old"]["saved"]                                   # v0.16 reads and saves a v0.15 file
    assert settings_up_problems(old_file, up) == [] and n["old"]["errors"] == []
    assert up["auto_update_kernel"] is False and up["health_probe_scope"] == "off" and up["my_platforms"] == "auto"
    down = legacy_table_defaults(o["new"]["saved"])            # compare the declared pre-netdisk platform scope
    assert set(down) == set(old_file) and down == {k: new_file[k] for k in old_file} and o["new"]["errors"] == []


# ====================================================================== ⑪ scheduler_state.json both ways
WAITS = {"cooldowns": {"instagram": 600, "x": 30, "weibo": -5, "youtube": 3600}, "throttle": {"bilibili": [2, -100]},
         "paused": True}


def test_scheduler_state_both_ways(og_tmp, child_env):
    w = run_pin("waits_write", WAITS, og_tmp / "w", child_env)
    old_file, new_file = json.loads(w["old"]["file"]), json.loads(w["new"]["file"])
    assert {k: new_file.get(k) for k in old_file} == old_file, "v0.16 may add keys, never change v0.15's"
    r = run_pin("waits_read", {"files": {"old": w["old"]["file"], "new": w["new"]["file"]}, "later": 10},
                og_tmp / "r", child_env)
    views = [r[side][f] for side in ("old", "new") for f in ("old", "new")]
    assert all(v == views[0] for v in views), views
    assert views[0]["cooldown_until"] == {"instagram": 600.0, "x": 30.0, "youtube": 3600.0}
    assert views[0]["throttle"] == {"bilibili": 2}


# ====================================================================== ⑫ bulk_queue.sqlite3 both ways
BULK_BATCHES = [
    {"name": "a_ready", "text": "\n".join(f"https://x.com/r/status/{40000 + i}" for i in range(6)), "claim": 4,
     "settle_done": 1, "settle_failed": 1},
    {"name": "b_paused", "text": "\n".join(f"https://www.douyin.com/video/7{i:018d}" for i in range(5)),
     "then": "pause"},
    {"name": "c_canceled", "text": "\n".join(f"https://www.tiktok.com/@u{i}" for i in range(4)), "then": "cancel"},
    {"name": "d_complete", "text": "https://x.com/c/status/1\nhttps://x.com/c/status/2", "claim": 2,
     "settle_done": 2},
    {"name": "e_start_paused", "text": "https://www.instagram.com/p1/\nhttps://www.instagram.com/p2/",
     "template": {"platforms": {}, "_start_paused": True}},
    {"name": "f_nothing", "text": "no links\nat all"},
]


def test_bulk_database_both_ways(og_tmp, child_env):
    made = run_pin("bulk_make", {"batches": BULK_BATCHES}, og_tmp / "m", child_env, sides=("old",))["old"]
    touched = run_pin("bulk_touch", {"path": made["path"]}, og_tmp / "t", child_env, sides=("new",))["new"]
    assert touched["made"] == ["bulk_items.hold", "bulk_batches.hold", "bulk_platform_holds", "bulk_daily",
                               "bulk_batch_platform"]
    assert touched["view"] == made["view"]
    r = run_pin("bulk_read", {"paths": {"made": made["path"], "touched": touched["path"]}}, og_tmp / "r", child_env)
    assert r["new"]["made"] == r["old"]["made"], diff_paths(r["old"]["made"], r["new"]["made"])
    assert r["old"]["touched"] == r["old"]["made"], diff_paths(r["old"]["made"], r["old"]["touched"])
    assert r["new"]["touched"] == r["old"]["made"]
    m = r["old"]["made"]
    assert len(m["first"]) == 2 and m["resumed"] == [0, 0] and len(m["after"]) == 7, m


# ====================================================================== ⑬ priority order
PRIORITY_OPS = [["add", "https://x.com/a/status/1", "a", 0], ["add", "https://x.com/a/status/2", "b", 10],
                ["add", "https://x.com/a/status/3", "c", 0], ["add", "https://x.com/a/status/4", "d", 10],
                ["front", ["d"]], ["back", ["a"]], ["add", "https://x.com/a/status/5", "e", 10],
                ["pause", "c"], ["add", "https://x.com/a/status/6", "f", 0], ["resume", "c"], ["front", ["e", "b"]],
                ["back", ["f", "zz"]]]


def test_priority_order_of_manual_and_automatic_tasks_is_v015s(og_tmp, child_env):
    old, new = run_both("priority_order", {"ops": PRIORITY_OPS}, og_tmp, child_env)
    assert new == old, diff_paths(old, new)
    assert old["orders"][3] == ["a", "c", "b", "d"]


# ====================================================================== ⑭ subscriptions.json both ways
SUB_STEPS = [["add", "https://www.instagram.com/someone/", "某人"], ["add", "https://x.com/someone"],
             ["add", "https://space.bilibili.com/2"], ["add", "https://www.youtube.com/@SomeChannel"],
             ["add", "https://www.douyin.com/user/someone"],
             ["run", "https://www.instagram.com/someone/", 5, True, "", "", False],
             ["run", "https://x.com/someone", 2, True, "incomplete", "不完整：列表被截断", True],
             ["run", "https://space.bilibili.com/2", 0, False, "transient", "HTTP 500", False],
             ["run", "https://www.youtube.com/@SomeChannel", 0, False, "local", "磁盘空间不足", False],
             ["pause", "https://x.com/someone"], ["interval", "https://space.bilibili.com/2", 24],
             ["remove_undo", "https://www.youtube.com/@SomeChannel"],
             ["remove", "https://www.douyin.com/user/someone"]]


def test_subscriptions_both_ways(og_tmp, child_env):
    w = run_pin("subs_write", {"steps": SUB_STEPS}, og_tmp / "w", child_env)
    r = run_pin("subs_read", {"files": {"old": w["old"]["file"], "new": w["new"]["file"]}}, og_tmp / "r", child_env)
    o, n = r["old"], r["new"]
    assert o["new"] == o["old"], diff_paths(o["old"], o["new"])
    assert n["old"]["subs"] == o["old"]["subs"] and n["new"]["subs"] == o["old"]["subs"]
    outcomes = [s["last_outcome"] for s in o["old"]["subs"]]
    assert len(outcomes) == 4 and "partial" in outcomes and "failed" in outcomes


# ====================================================================== ⑮ login_guard.json both ways
GUARD = {"holds": [["instagram", "需要人工验证：challenge", "https://www.instagram.com/someone/"],
                   ["douyin", "滑块验证", "https://www.douyin.com/user/someone"]],
         "platforms": ["instagram", "douyin", "x"], "release": ["instagram"]}


def test_verification_holds_both_ways(og_tmp, child_env):
    w = run_pin("guard_write", GUARD, og_tmp / "w", child_env)
    assert json.loads(w["new"]["file"]) == json.loads(w["old"]["file"])
    r = run_pin("guard_read", dict(GUARD, files={"old": w["old"]["file"], "new": w["new"]["file"]}), og_tmp / "r",
                child_env)
    views = [r[side][f] for side in ("old", "new") for f in ("old", "new")]
    assert all(v == views[0] for v in views), views
    v = views[0]
    assert v["released"] == {"instagram": True} and v["before"]["instagram"]["reason"].startswith("需要人工验证")
    assert v["after"]["instagram"] is None and v["after"]["douyin"] is not None and set(v["all"]) == {"douyin"}


# ====================================================================== the pins are not blind
MUTANTS = {
    # (v0.17: the entry goes on with its other fields on the same line)
    "registry": ("cozone/core/platforms.py", '_p(3, "weibo", "微博", "微",', '_p(3, "weibo", "新浪微博", "微",'),
    "routes": ("cozone/core/router.py", 'X_RESERVED = {"i", "home",', 'X_RESERVED = {"i", "homepage",'),
    "progress": ("cozone/core/task_state.py", "SHARE_MAX = 0.999", "SHARE_MAX = 0.99"),
    "priority_order": ("cozone/core/scheduler.py", "return sorted(queued, key=lambda t: (t.priority, t.order or 0,",
                       "return sorted(queued, key=lambda t: (-t.priority, t.order or 0,"),
    "gdl_hints": ("cozone/engines/gdl_runner.py", r'RATE_HINTS = re.compile(r"(?<![\w/])429(?![\w/])|',
                  r'RATE_HINTS = re.compile(r"(?<![\w/])4290(?![\w/])|'),
}


def test_the_pins_see_a_planted_change(og_tmp, child_env):
    """One changed line per pin in a copy of the working tree (``behaviour_diff.make_text_mutant``): each comparison
    reports it."""
    bd = _gate()
    links, texts = route_inputs()
    inputs = {"registry": {}, "routes": {"links": links, "texts": texts[:3000]},
              "progress": {"cases": progress_cases()}, "priority_order": {"ops": PRIORITY_OPS},
              "gdl_hints": {"lines": hint_lines()}}
    for pin, (rel, old_text, new_text) in MUTANTS.items():
        mutant = og_tmp / f"mutant_{pin}"
        bd.make_text_mutant(mutant, rel, old_text, new_text)
        old, new = run_both(pin, inputs[pin], og_tmp / f"run_{pin}", child_env, new_tree=mutant)
        if pin == "registry":
            from tests.tools.v019_settings_rules import legacy_registry
            problems = registry_problems(old, legacy_registry(new))
        elif pin == "gdl_hints":
            problems = hints_problems(old, new)
        elif pin == "routes":
            problems = routes_problems(old, new, links, inputs[pin]["texts"])[0]
        else:
            problems = diff_paths(old, new)
        assert problems, f"the {pin} pin did not see: {rel}: {old_text!r} -> {new_text!r}"


def test_the_corpora_are_what_the_docstring_says():
    lines = hint_lines()
    assert sum(1 for ln in lines if any(x in ln.lower() for x in NEW_REDIRECTS)) == 4 * len(_HINT_PREFIXES)
    assert len(gdl_cases()) == 5 and len(TASK_CASES) == 8 and len(PRIORITY_OPS) == 12
    assert set(SETTINGS_NEW) <= set(V016_KEYS) and not set(SETTINGS_OLD) & set(V016_KEYS)
    assert re.fullmatch(r"\d+", str(int(T0)))
    assert copy.deepcopy(IG_WALL) == {"user": "wall_user", "posts": 240, "wall": 120, "runs": 5, "gap_h": 8}
