"""v0.14 C0: what the behaviour-diff gate cannot see, compared with v0.13.0 (64574b0) itself.

The gate (tests/tools/behaviour_diff.py) drives the scheduler and the listing markers only.  These pins run the same
driver (tests/tools/v014_pin_probe.py) on a ``git archive`` of 64574b0 (the gate's cache, ``tree_for_ref``) and on
the working tree, each in its own child interpreter whose ``sys.path`` starts with that tree, and compare:

* ``routes``: every link string in tests/ (http / www. / bare host shapes, harvested from the files), the YouTube
  scout's 40 shapes and pasted texts (Chinese and ASCII brackets, trailing punctuation, share texts, several links
  per text).  A link v0.13 routed
  to a platform keeps every Route field of 64574b0, ``key()`` / ``legacy_key()`` / ``sub_key`` / ``_url_key``,
  ``subscribe_problem`` and the worker's refusal text; of the links v0.13 called unknown only YouTube and magnet
  shapes may change; ``extract_urls`` gives the same for every text without ``magnet:`` / ``youtu.be`` /
  ``youtube.com``.
* ``ytdl``: the params B站 tasks (profile / single / collection; caps, cookies, proxy, speed limit, dry run, captions,
  dates ...) hand to ``yt_dlp.YoutubeDL`` through ``BilibiliEngine._runner`` and a plain ``YtdlRunner`` - the class
  is replaced in the child, nothing is fetched - are byte-identical JSON.
* ``ids``: the work-id rules of the 8 old platforms on a generated file-name corpus (multi-index files, live photos,
  Instagram / Threads ids with ``_``, captions, ids with ``-`` and digits, temp files, odd names): parse_stem,
  derive_meta, deleted_work_key, common._post_token, relocate.platform_of, userdata's platform folders (PLATFORM_DIRS,
  earlier_roots) and the platform column of 已删除的作品 (library_dialog), for paths under every platform folder
  including the author folders x\\youtube\\<sub> and bilibili\\bt\\<sub>, also with the download dir below a folder
  named youtube.  Declared: a first-level youtube folder is a platform folder now (platform_of / PLATFORM_DIRS), bt
  never is.
* ``worker``: run_worker's events for old-platform links (stub engine) and unknown links are the same, except the
  unknown link's message, which only gains 「 / YouTube / 磁力链接」 (``V014_UNKNOWN``).

Each comparison is a function returning its problems; ``test_the_pins_see_a_planted_change`` proves none of them is
blind (a copy of the working tree with one changed line per pin).  Skipped when git or the commit is not at hand.
About 10 s (two children per pin, side by side).

v0.17 (the comparison is still with 64574b0).  Declared since, and nothing else: ``routes`` - a link v0.13 called
unknown may be on one of Bluesky's hosts, and ``extract_urls`` may differ in where links end (``routes_problems``);
``worker`` - the unknown-link text also names the platforms added in v0.17 (``worker_problems``).
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

import pytest

from cozone.core.router import classify

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
PROBE = TESTS / "tools" / "v014_pin_probe.py"
V013_UNKNOWN = "无法识别的链接，目前支持 Instagram / X / Threads / 微博 / B站 / 抖音 / TikTok / 小红书"
V014_UNKNOWN = V013_UNKNOWN + " / YouTube / 磁力链接"
NEW_MARKERS = ("magnet:", "youtu.be", "youtube.com")

# the YouTube scout's shapes (og\plan014_youtube\probe_offline.py)
PROBE_OFFLINE = [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
    "https://m.youtube.com/watch?v=dQw4w9WgXcQ", "https://youtu.be/dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ?si=abcdEFGH1234", "https://youtu.be/dQw4w9WgXcQ?list=PLBB231211A4F62143",
    "https://www.youtube.com/shorts/aBcD_eFg-12", "https://www.youtube.com/live/aBcD_eFg-12",
    "https://www.youtube.com/embed/dQw4w9WgXcQ", "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLBB231211A4F62143&index=3",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ&start_radio=1",
    "https://www.youtube.com/playlist?list=PLBB231211A4F62143",
    "https://www.youtube.com/playlist?list=UUXuqSBlHAE6Xw-yeJA0Tunw", "https://www.youtube.com/@LinusTechTips",
    "https://www.youtube.com/@LinusTechTips/videos", "https://www.youtube.com/@LinusTechTips/shorts",
    "https://www.youtube.com/@LinusTechTips/streams", "https://www.youtube.com/@LinusTechTips/live",
    "https://www.youtube.com/@LinusTechTips/playlists", "https://www.youtube.com/@LinusTechTips/community",
    "https://www.youtube.com/@LinusTechTips/releases", "https://www.youtube.com/@LinusTechTips/podcasts",
    "https://www.youtube.com/@LinusTechTips/featured", "https://www.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw",
    "https://www.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw/videos", "https://www.youtube.com/c/LinusTechTips",
    "https://www.youtube.com/user/LinusTechTips", "https://www.youtube.com/LinusTechTips",
    "https://www.youtube.com/clip/UgkxU2HSeGL_NvmDJ-nQJrlLwllwMDBdGZFs", "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://music.youtube.com/playlist?list=OLAK5uy_m4xAFdmMC5rX3Ji3g93pQe3hqLZw_9LhM",
    "https://music.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw", "https://music.youtube.com/browse/MPREb_9nqEki4ZDpp",
    "https://www.youtube.com/hashtag/cats", "https://www.youtube.com/results?search_query=cats",
    "https://www.youtube.com/feed/subscriptions", "https://www.youtube.com/post/UgkxABCDEFG",
    "https://www.youtube.com/embed/videoseries?list=PLBB231211A4F62143",
    "https://www.youtube.com/watch?list=PLBB231211A4F62143",
]
SHARE_TEXTS = [
    "7.94 复制打开抖音，看看【NASA的作品】太空视角的地球 # 宇宙 # 科普  "
    "https://v.douyin.com/iRNBho6u/ W@q.Fb 11/15 oyu:/",
    "Check this out! https://vm.tiktok.com/ZMabcdef/ via TikTok",
    "【央视新闻】发布了一条微博 http://t.cn/A6abcDEF （分享自 @微博）",
    "【太空视角看地球】 https://b23.tv/BV1wP4y1P72h 分享给你～",
    "看看 https://x.com/NASA/status/123。还有这个（https://www.threads.com/@zuck）！",
    "https://www.instagram.com/nasa/, https://www.instagram.com/nasa/;",
    "instagram.com/nasa\nwww.tiktok.com/@nasa\nm.weibo.cn/detail/123\nnot a link",
    "64 【小红书】标题 😆 http://xhslink.com/o/8wvDcEylIRP 复制本条信息，打开【小红书】App查看精彩内容！",
    "no links here, just text. example.com", "", "https://x.com/a/status/1\ninstagram.com/b\nhttps://x.com/a/status/1",
    "B站：https://www.bilibili.com/video/BV1xx411c7mD?p=2（第二P）【UP主】https://space.bilibili.com/2/dynamic",
]
_LINK = re.compile(r"(?:\b[a-z][a-z0-9+.-]*://|\bmagnet:\?|\bwww\.)[^\s'\"<>`\\]+"
                   r"|(?<![\w@./:%-])[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|cn|tv|be|jp|io|org|co)/[^\s'\"<>`\\]+",
                   re.I)
_TEXT_FILES = (".py", ".json", ".jsonl", ".txt", ".md", ".ps1")


def harvested_links() -> list[str]:
    """Every link-shaped string of the text files under tests/ (scheme links, www. hosts, bare host/path shapes,
    magnet links), sorted."""
    out: set = set()
    for p in TESTS.rglob("*"):
        if p.is_file() and p.suffix in _TEXT_FILES and "__pycache__" not in p.parts:
            for m in _LINK.finditer(p.read_text("utf-8", errors="replace")):
                u = m.group(0).rstrip(".,;:)]}")
                if u:
                    out.add(u)
    return sorted(out)


def is_new_shape(link: str) -> bool:
    """A YouTube or magnet link: the only links v0.13 called unknown that v0.14 may route."""
    s = link.strip()
    if s[:7].lower() == "magnet:":
        return True
    try:
        host = (urlparse(s if "://" in s else "https://" + s).hostname or "").lower()
    except ValueError:
        return False
    return any(host == d or host.endswith("." + d) for d in ("youtube.com", "youtu.be", "youtube-nocookie.com",
                                                           "youtubekids.com"))


def _gate():
    tool = TESTS / "tools" / "behaviour_diff.py"
    spec = importlib.util.spec_from_file_location("behaviour_diff_v014_pins", tool)
    bd = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bd                     # (its dataclasses look their module up)
    spec.loader.exec_module(bd)
    return bd


def _old_tree() -> Path:
    bd = _gate()
    try:
        return bd.tree_for_ref(bd.V013_REF)
    except (bd.GateError, OSError) as e:
        pytest.skip(f"{bd.V013_REF} is not available here ({e})")


def run_pin(pin: str, data: dict, og_tmp: Path, child_env, new_tree: Path = ROOT) -> tuple[dict, dict]:
    """``(old, new)``: what the probe observed for ``pin`` on 64574b0 and on ``new_tree`` (side by side)."""
    old_tree = _old_tree()
    work = og_tmp / pin
    work.mkdir(parents=True, exist_ok=True)
    src = work / "in.json"
    src.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    env = child_env()
    env.pop("PYTHONPATH", None)                     # (each child imports its own tree only)
    procs = {}
    for side, tree in (("old", old_tree), ("new", new_tree)):
        scratch = work / side / "s"                 # (one folder name for both: derive_meta reads the parents)
        scratch.mkdir(parents=True, exist_ok=True)
        dst = work / f"{side}.json"
        cmd = [sys.executable, "-I", "-X", "utf8", str(PROBE), str(tree), pin, str(src), str(dst), str(scratch)]
        procs[side] = (subprocess.Popen(cmd, cwd=str(scratch), env=env, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE), dst)
    out = {}
    for side, (p, dst) in procs.items():
        try:
            o, e = p.communicate(timeout=240)
        except subprocess.TimeoutExpired:
            p.kill()
            raise
        text = o.decode("utf-8", "replace") + e.decode("utf-8", "replace")
        assert p.returncode == 0 and f"@@PIN {pin} done" in text, f"{side} probe failed:\n{text[-4000:]}"
        out[side] = json.loads(dst.read_text("utf-8"))
    return out["old"], out["new"]


# ====================================================================== ① routes
def route_links() -> list[str]:
    return sorted(set(harvested_links()) | set(PROBE_OFFLINE))


def route_texts(links: list[str]) -> list[str]:
    """Pasted texts: each link alone, in Chinese brackets, in a share text, two links per text, bare lines."""
    texts = list(SHARE_TEXTS)
    for i, u in enumerate(links):
        nxt = links[(i * 7 + 3) % len(links)]
        bare = re.sub(r"^[a-z]+://", "", u, flags=re.I)
        texts += [u, f"【标题】 {u} 分享给你", f"看看（{u}）！还有{nxt}。", f"{u}，{nxt}", f"{bare}\n{nxt}\n  {bare}  ",
                  f"(see {u}) and [{nxt}]; {bare}."]
    return texts


def routes_problems(old: dict, new: dict, links: list[str], texts: list[str]) -> tuple[list, dict]:
    """v0.17 declares two more differences (tests/test_contracts_v017_platforms.py): a link v0.13 called unknown may be
    one of a platform added in v0.17 (``is_v017_host``: Bluesky's hosts), and ``extract_urls`` may differ in where
    links end (``link_ends_declared``: what the new rules make of the links v0.13 found, nothing else).  v0.18 declares
    one more (v018-new-hosts): a link v0.13 called unknown may be one of a platform added in v0.18
    (``is_v018_host``)."""
    from tests.test_contracts_v017_platforms import is_v017_host, link_ends_declared
    from tests.test_contracts_v018_platforms import is_v018_host
    from tests.test_v018_link_ends import link_ends_declared_v018
    from tests.tools.v019_legacy_links import legacy_invalid_magnet_bare_lines
    from tests.tools.v018_pin_rules import identity, site_subscription_refusal
    from tests.tools.studio70_legacy_platforms import declared_route

    problems, counts = [], {"known": 0, "changed": 0, "same_texts": 0, "link_ends": 0}
    for u in links:
        o, n = old["links"][u], new["links"][u]
        if "error" not in o and o["platform"] != "unknown":
            counts["known"] += 1
            if n != o:
                problems.append(f"{u}: {o} -> {n}")
        elif is_new_shape(u) or is_v017_host(u) or is_v018_host(u) or declared_route(u, o, n):
            counts["changed"] += n != o
        elif identity({'url': u}, o, n) or site_subscription_refusal({'url': u}, o, n):
            counts['changed'] += n != o
        elif n != o:
            problems.append(f"{u} (unknown in v0.13, no YouTube / magnet / Bluesky link): {o} -> {n}")
    for t in texts:
        if not any(m in t.lower() for m in NEW_MARKERS):
            counts["same_texts"] += 1
            if new["texts"][t] != old["texts"][t]:
                if (link_ends_declared(t, old["texts"][t], new["texts"][t])
                        or link_ends_declared_v018(old["texts"][t], new["texts"][t], text=t)
                        or legacy_invalid_magnet_bare_lines(old["texts"][t], new["texts"][t], text=t)):
                    counts["link_ends"] += 1
                else:
                    problems.append(f"extract_urls({t!r}): {old['texts'][t]} -> {new['texts'][t]}")
    return problems, counts


def test_routes_of_every_old_link_are_the_v013_ones(og_tmp, child_env):
    links = route_links()
    texts = route_texts(links)
    old, new = run_pin("routes", {"links": links, "texts": texts}, og_tmp, child_env)
    problems, counts = routes_problems(old, new, links, texts)
    assert problems == [], problems[:10]
    assert len(links) >= 1500 and counts["known"] >= 900 and counts["same_texts"] >= 7000, counts
    assert counts["same_texts"] - counts["link_ends"] >= 6000, counts        # (v0.17: most texts read as in v0.13)
    # the scout's shapes were all unknown in v0.13 and are YouTube links now
    assert all(old["links"][u]["platform"] == "unknown" for u in PROBE_OFFLINE)
    assert [u for u in PROBE_OFFLINE if new["links"][u]["platform"] != "youtube"] == []
    assert counts["changed"] >= len(PROBE_OFFLINE)


# ====================================================================== ② B站 through YtdlRunner
_BILI = {"profile": "https://space.bilibili.com/2", "single": "https://www.bilibili.com/video/BV1xx411c7mD",
         "collection": "https://space.bilibili.com/2/lists/123?type=season"}
_VARIANTS = {
    "plain": {},
    "caps": {"options": {"max_height": 1080, "max_file_mb": 500}},
    "caps_small": {"options": {"max_height": 360}},
    "cookies_file": {"cookies": {"file": "bili_cookies.txt"}},
    "proxy": {"proxy": "http://127.0.0.1:7890"},
    "speed": {"options": {"speed_limit_kb": 500}},
    "dry_run": {"options": {"dry_run": True}},
    "pacing": {"options": {"sleep": 1.5, "file_workers": 8, "chunks": 2, "timeout": 12.0}},
    "captions_dates": {"options": {"captions": True, "date_from": "20240101", "date_to": "20241231", "max_items": 5}},
    "ffmpeg": {"ffmpeg": "C:\\ffmpeg\\ffmpeg.exe"},
    "everything": {"options": {"max_height": 720, "max_file_mb": 50, "speed_limit_kb": 64, "dry_run": True,
                               "sleep": 0.5, "file_workers": 2, "captions": True, "date_from": "20230101",
                               "max_items": 3, "stop_on_existing": 5},
                   "cookies": {"file": "bili_cookies.txt"}, "proxy": "socks5h://127.0.0.1:1080",
                   "ffmpeg": "C:\\ffmpeg\\ffmpeg.exe"},
}


def ytdl_cases() -> list[dict]:
    """``BilibiliEngine._runner`` in its three call shapes and a plain ``YtdlRunner``, for every variant."""
    cases = []
    for kind, url in _BILI.items():
        for vname, v in _VARIANTS.items():
            spec = {"url": url, "kind": kind, **v}
            o = v.get("options", {})
            shapes = {"plain": {}, "playlistend": {"playlistend": o.get("max_items")},
                      "dated": {"playlistend": o.get("max_items"), "date_filter": True}}
            for sname, args in shapes.items():
                cases.append({"name": f"engine/{kind}/{vname}/{sname}", "via": "engine", "spec": spec, "args": args})
            cases.append({"name": f"runner/{kind}/{vname}", "via": "runner", "spec": spec,
                          "args": {"date_filter": bool(o.get("date_from"))}})
        # (a browser cookie choice: YtdlRunner only passes it on; the engine path would read the browser)
        cases.append({"name": f"runner/{kind}/cookies_browser", "via": "runner",
                      "spec": {"url": url, "kind": kind, "cookies": {"browser": "firefox"}}, "args": {}})
    return cases


def ytdl_problems(old: list, new: list) -> list:
    from tests.tools.v018_pin_rules import dry_finish
    problems = []
    for o, n in zip(old, new, strict=True):
        if "error" in o or len(o["made"]) != 1 or not o["made"][0]["params"].get("outtmpl"):
            problems.append(f"{o['case']}: the old tree made no runner ({o})")
        elif (json.dumps(n, sort_keys=True, ensure_ascii=False) != json.dumps(o, sort_keys=True, ensure_ascii=False)
              and not dry_finish({}, o, n)):
            problems.append(f"{o['case']}: {o} -> {n}")
    return problems


def test_bilibili_ytdlp_params_are_byte_identical(og_tmp, child_env):
    cases = ytdl_cases()
    old, new = run_pin("ytdl", {"cases": cases}, og_tmp, child_env)
    assert len(old) == len(new) == len(cases) == 3 * (4 * len(_VARIANTS) + 1)
    problems = ytdl_problems(old, new)
    assert problems == [], problems[:5]


# ====================================================================== ③ work ids and platform folders
PLATFORMS8 = ("instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok", "xiaohongshu")
IDS = ["1234567890123456789", "ABCdef123", "C_xY-12AbCd", "abc-123-XYZ", "5f3c1a2b0000000001001234",
       "BV1xx411c7mD", "7082989087535172896", "Nabcdefgh", "ab", "a_b", "-x_", "998134289197432852", "Ddt7cL5EfUG",
       "_Cxyz987", "B-9_"]
DATES = ("20240101", "20261102")
AUTHORS = ("nasa", "youtube", "bt", "x", "UP主", "其他", "bilibili")
SUBS = ("sub", "youtube", "bt", "合集_第一季")


def corpus_names() -> list[str]:
    out = []
    for d in DATES:
        for i in IDS:
            out += [f"{d}_{i}.jpg", f"{d}_{i}_1.jpg", f"{d}_{i}_2.mp4", f"{d}_{i}_10.png", f"{d}_{i}_1_live.mp4",
                    f"{d}_{i}_live.mov", f"{d}_{i}_rt_1.jpg", f"{d}_{i}_标题_带下划线_1.mp4", f"{d}_{i}_Some title.mp4",
                    f"{d}_{i}.txt", f"{d}_{i}_标题.txt", f"{d}_{i}_1.jpg.part", f"{d}_{i}_1.mp4.part.json",
                    f"{d}_{i}.mp4.tmp", f"{d}_{i}_3.webp", f"{d}_{i}_2.fv.m4v"]
    out += ["no_date_name.jpg", "20240101.jpg", "20240101_.jpg", "_x.jpg", "x", "", ".hidden.jpg", "2024010_x_1.jpg",
            "20240101__1.jpg", "202401011_abc_1.jpg", "abc.jpg", "20240101_abc", "20240101_ab_cd_ef.mp4",
            "Episode_01.mkv", "Episode_02.mkv", "20240101_BV1xx411c7mD_【合集】第1集_1080P.mp4"]
    return out


def corpus_tokens() -> list[str]:
    return IDS + ["https://www.instagram.com/p/C_xY-12AbCd/", "https://x.com/nasa/status/2116256206922616862",
                  "https://www.bilibili.com/video/BV1xx411c7mD?p=2", "https://www.douyin.com/video/7082989087535172896#x",
                  "https://www.xiaohongshu.com/explore/5f3c1a2b0000000001001234?xsec_token=AB",
                  "https://www.threads.com/@zuck/post/Ddt7cL5EfUG/", "20240101_ABC123_1.jpg", "a/b", "a\\b",
                  "a" * 64, "a" * 65, "abc def", "ab", "", "  abc-1  "] + corpus_names()[:40]


def corpus_folders() -> list[str]:
    out = []
    for p in PLATFORMS8:
        out.append(p)
        for a in AUTHORS:
            out.append(f"{p}\\{a}")
            out += [f"{p}\\{a}\\{s}" for s in SUBS]
    return out + ["", "x\\youtube\\sub\\deeper", "bilibili\\bt\\sub\\deeper"]


def ids_data() -> dict:
    names = corpus_names()
    sample = [n for n in names if n.startswith("2024")][::7] + ["odd name.jpg"]
    folders = [f for f in corpus_folders() if f]
    paths = [f"{f}\\{n}" for f in folders for n in sample[:6]] + list(sample[:3]) + \
        [f"{p}\\{n}" for p in PLATFORMS8 for n in sample[:2]] + ["youtube\\chan\\" + sample[0], "bt\\x\\" + sample[0]]
    rows = [(f, [n]) for f in folders if "\\" in f for n in sample[:2]]
    earlier_dirs = ["A\\x\\youtube", "A\\x\\nasa", "B\\bilibili\\bt\\sub", "B\\bilibili\\UP", "C\\douyin\\a\\youtube",
                    "D\\threads\\bt", "E\\weibo\\123", "cur\\x\\nasa", "F\\G\\instagram\\nasa", "H\\tiktok\\x"]
    earlier_posts = [(d, d.split("\\")[2 if d.startswith("F\\") else 1], True) for d in earlier_dirs]
    earlier_posts += [("x\\nasa", "x", False), ("A\\x\\youtube", "youtube", True), ("B\\bilibili\\bt\\sub", "bt", True),
                      ("Z\\nowhere\\x", "x", True)]
    dir_names = list(PLATFORMS8) + [p.upper() for p in PLATFORMS8] + ["bt", "BT", "other", "", "X", "Bilibili"]
    return {"root": "root", "names": names, "tokens": corpus_tokens(), "paths": paths, "folders": corpus_folders(),
            "rows": rows, "dir_names": dir_names, "earlier_dirs": earlier_dirs, "earlier_posts": earlier_posts,
            "earlier_root": "cur"}


IDS_PARTS = ("stem", "deleted", "token", "meta", "platform_of", "row", "dirs")


def ids_problems(old: dict, new: dict) -> list:
    problems = []
    for part in IDS_PARTS:
        if set(new[part]) != set(old[part]):
            problems.append(f"{part}: other keys")
            continue
        problems += [f"{part}[{k!r}]: {old[part][k]} -> {new[part][k]}" for k in old[part]
                     if new[part][k] != old[part][k]]
    if new["earlier"] != old["earlier"]:
        problems.append(f"earlier_roots: {old['earlier']} -> {new['earlier']}")
    return problems


def test_old_platforms_work_ids_and_platform_folders_are_the_v013_ones(og_tmp, child_env):
    data = ids_data()
    old, new = run_pin("ids", data, og_tmp, child_env)
    assert not any("~" in s for s in data["names"] + data["tokens"])      # (the corpus is v0.13's world)
    problems = ids_problems(old, new)
    assert problems == [], problems[:10]
    assert len(old["earlier"]) == 7 and all(len(old[p]) >= 20 for p in IDS_PARTS), \
        (old["earlier"], {p: len(old[p]) for p in IDS_PARTS})
    # the v0.13 meaning the new rules keep
    assert new["platform_of"]["x\\youtube\\sub"] == "x" and new["platform_of"]["bilibili\\bt\\sub"] == "bilibili"
    assert new["row"]["x\\youtube\\sub|" + data["rows"][0][1][0]][0] == "X / Twitter"


def test_declared_platform_folder_changes(og_tmp, child_env):
    """The one declared change of these rules: a first-level youtube folder is a platform folder (YouTube's); bt is
    never one."""
    data = {"root": "root", "names": [], "tokens": [], "paths": [], "rows": [], "earlier_dirs": [],
            "earlier_posts": [], "earlier_root": "cur", "dir_names": ["youtube", "YouTube", "bt"],
            "folders": ["youtube\\chan", "youtube\\chan\\sub", "bt\\a", "bt\\a\\b", "x\\youtube", "youtube"]}
    old, new = run_pin("ids", data, og_tmp, child_env)
    assert old["platform_of"] == {"youtube\\chan": "", "youtube\\chan\\sub": "", "bt\\a": "", "bt\\a\\b": "",
                                  "x\\youtube": "x", "youtube": ""}
    assert new["platform_of"] == {"youtube\\chan": "youtube", "youtube\\chan\\sub": "youtube", "bt\\a": "",
                                  "bt\\a\\b": "", "x\\youtube": "x", "youtube": ""}
    assert old["dirs"] == {"youtube": False, "YouTube": False, "bt": False}
    assert new["dirs"] == {"youtube": True, "YouTube": True, "bt": False}


def test_a_download_dir_below_a_folder_named_youtube(og_tmp, child_env):
    """The same rules when a folder named youtube holds the download dir (D:\\YouTube\\OmniGrab): the 8 platforms' own
    folders stay platform folders (文件夹改名 refuses them), never a YouTube channel; only the download dir itself is
    youtube's now (no rule asks about it)."""
    data = ids_data()
    data["root"] = "YouTube\\dl"
    data["dir_names"], data["earlier_dirs"], data["earlier_posts"] = [], [], []
    old, new = run_pin("ids", data, og_tmp, child_env)
    assert (old["platform_of"].pop(""), new["platform_of"].pop("")) == ("", "youtube")
    problems = ids_problems(old, new)
    assert problems == [], problems[:10]
    assert new["platform_of"]["x"] == "" and new["platform_of"]["x\\nasa"] == "x" and len(new["platform_of"]) >= 200


# ====================================================================== ④ worker texts
def worker_links() -> list[str]:
    from tests.test_contracts_v017_platforms import is_v017_host
    from tests.test_contracts_v018_platforms import is_v018_host
    from tests.tools.studio70_legacy_platforms import host_owner

    old_platform, unknown = [], []
    for u in harvested_links():
        if is_new_shape(u) or is_v017_host(u) or is_v018_host(u) or host_owner(u):
            continue
        try:
            r = classify(u)
        except ValueError:
            continue
        if r.platform.value == "unknown":
            unknown.append(u)
        elif r.kind.value != "short":
            old_platform.append(u)
    return old_platform[::max(1, len(old_platform) // 250)] + unknown[::max(1, len(unknown) // 30)]


def _errors_blank(events: list) -> list:
    return [dict(e, msg="") if e.get("t") == "error" else e for e in events]


def worker_problems(old: dict, new: dict, links: list[str], old_text: str = V013_UNKNOWN) -> tuple[list, int]:
    """``old_text``: the unknown-link text of the old side.  The working tree's is v0.14's plus the names of the
    platforms added in v0.17 (declared: v017-unknown-link-text; ``unknown_link_v017``)."""
    from tests.test_contracts_v017_platforms import unknown_link_v017

    new_text = unknown_link_v017()
    # BT was subsequently removed from the generic unknown-link help text;
    # its own closed-gate error remains tested separately.
    assert new_text.startswith(V014_UNKNOWN.replace(" / 磁力链接", "") + " / ")
    problems, unknown = [], 0
    for u in links:
        o, n = old[u], new[u]
        if o == n:
            continue
        msgs_o = [e["msg"] for e in o["events"] if e.get("t") == "error"]
        msgs_n = [e["msg"] for e in n["events"] if e.get("t") == "error"]
        if (msgs_o, msgs_n) != ([old_text], [new_text]) \
                or _errors_blank(o["events"]) != _errors_blank(n["events"]) or o["engine"] or n["engine"]:
            problems.append(f"{u}: {o} -> {n}")
        else:
            unknown += 1
    return problems, unknown


def test_worker_texts_differ_only_by_the_new_platforms(og_tmp, child_env):
    links = worker_links()
    old, new = run_pin("worker", {"links": links}, og_tmp, child_env)
    problems, unknown = worker_problems(old, new, links)
    assert problems == [], problems[:5]
    assert unknown >= 10 and len(links) - unknown >= 200, (unknown, len(links))


# ====================================================================== the pins are not blind
MUTANTS = {
    "routes": ("cozone/core/router.py", 'X_RESERVED = {"i", "home",', 'X_RESERVED = {"i", "homepage",'),
    "ytdl": ("cozone/engines/ytdl_runner.py", '"trim_file_name": 120,', '"trim_file_name": 100,'),
    "ids": ("cozone/core/library.py", "return parts[0], parts[1] or stem", "return parts[0], parts[1][:12] or stem"),
    "worker": ("cozone/core/worker.py", "识别为 {PLATFORM_LABELS[route.platform]}",
               "识别成 {PLATFORM_LABELS[route.platform]}"),
}


def test_the_pins_see_a_planted_change(og_tmp, child_env):
    """One changed line per pin in a copy of the working tree (``behaviour_diff.make_text_mutant``): each comparison
    reports it."""
    bd = _gate()
    links = route_links()
    texts = route_texts(links)[:2000]
    inputs = {"routes": {"links": links, "texts": texts}, "ytdl": {"cases": ytdl_cases()[:8]}, "ids": ids_data(),
              "worker": {"links": worker_links()}}
    for pin, (rel, old_text, new_text) in MUTANTS.items():
        mutant = og_tmp / f"mutant_{pin}"
        bd.make_text_mutant(mutant, rel, old_text, new_text)
        old, new = run_pin(pin, inputs[pin], og_tmp / f"run_{pin}", child_env, new_tree=mutant)
        if pin == "routes":
            problems = routes_problems(old, new, links, texts)[0]
        elif pin == "ytdl":
            problems = ytdl_problems(old, new)
        elif pin == "ids":
            problems = ids_problems(old, new)
        else:
            problems = worker_problems(old, new, inputs[pin]["links"])[0]
        assert problems, f"the {pin} pin did not see: {rel}: {old_text!r} -> {new_text!r}"
