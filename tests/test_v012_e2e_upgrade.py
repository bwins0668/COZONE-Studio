"""v0.12 end-to-end, F4 / F5: upgrade from real v0.11.0 data, and back to v0.11.0, offline.

v0.11.0's own code - the package of the release commit, taken from git (``SITES.v011_source``) - runs in a child
process (``SITES.run_v011``: its MainWindow offscreen, its scheduler and its workers on the same fake sites) and makes
real v0.11 data in one %APPDATA% and one download directory: subscriptions.json (one B站 list subscription, renamed by
v0.11 after a manual download of another list of the UP主), library.db with 「新」 sources / ★ / 标签, tasks.json,
author and list folders without ``.og_account``, ``.og_incomplete`` markers (a B站 run cut by an error, X's
syndication fallback).  Then v0.12 - in this process, the e2e ``World`` of test_v012_e2e_folders - starts on that data:
the one-time B站 key migration, the restored task list, an update that claims the old folders and downloads only what
v0.11 missed.  F5 then changes things only v0.12 knows and runs v0.11 again on what v0.12 left.

Skipped when git or the v0.11.0 commit is not available here.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from copy import deepcopy
from pathlib import Path

import pytest

import test_v012_e2e_sites as SITES
from cozone.core import subscriptions as SUBS
from cozone.core.scheduler import DONE
from cozone.core.settings import app_dir, subscriptions_file
from cozone.engines import accounts
from cozone.engines.accounts import ACCOUNT_FILE
from cozone.engines.common import INCOMPLETE_FILE, IncompleteMarker
from test_v012_e2e_folders import MID, UID, UP, WB, World, lib_state, log_text, media, names
from tests import qt_helpers

UP_URL = f"https://space.bilibili.com/{MID}"
LIST_A = f"https://space.bilibili.com/{MID}/lists/111?type=season"
LIST_B = f"https://space.bilibili.com/{MID}/lists/222?type=series"
WB_URL = f"https://weibo.com/u/{UID}"
X_URL = "https://x.com/nasa_fan"
OLD_LIST_KEY = f"bilibili:collection:{MID}"            # v0.11: every list of the UP主 had this key
FULL_SCAN = "上次扫描未完整（被限流或接口中断），本次忽略「只补新内容」做一次完整扫描"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def legacy_shared_profile(monkeypatch):
    r"""Old releases in this flow write %APPDATA%\OmniGrab; the in-process current code must
    agree on that one sandbox profile so the cross-version data roundtrips stay meaningful.
    (The product's profile split and its one-shot first-start migration are covered by
    test_legacy_data_migration.py; here the current code reads the legacy profile exactly
    like the released versions it is compared with.)"""
    from cozone.core import legacy_names

    monkeypatch.setattr(legacy_names, "profile_directory", legacy_names.legacy_profile_directory)
    monkeypatch.setenv("OG_E2E_LEGACY_PROFILE", "1")


@pytest.fixture(scope="module")
def v011():
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "Temp" / "og"
    base.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="pytest_", dir=base))
    src = SITES.v011_source(root)
    if src is None:
        shutil.rmtree(root, ignore_errors=True)
        pytest.skip(f"v0.11.0 (git commit {SITES.V011_COMMIT[:7]}) is not available here")
    yield src
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture()
def world(app, fresh_appdata, og_tmp, monkeypatch):
    accounts._reset_for_tests()
    wd = World(og_tmp, fresh_appdata, monkeypatch)
    yield wd
    wd.stop()
    wd.no_network()
    accounts._reset_for_tests()


def posts_of(state: dict) -> dict:
    """A v0.11 state dump -> work id -> (folder name, ★, 标签, 新, 下载时间), like ``lib_state``."""
    return {p["work_id"]: (Path(p["folder"]).name, p["favorite"], tuple(p["tags"]), p["is_new"], p["added_at"])
            for p in state["posts"]}


def tree_keys(out: Path) -> dict:
    """Every ``.og_account`` under the download directory: folder (relative) -> keys."""
    return {str(f.parent.relative_to(out)): accounts.folder_keys(f.parent) for f in out.rglob(ACCOUNT_FILE)}


def run_v011(wd: World, v011: Path, steps: list, tag: str, **settings) -> dict:
    cfg = {"out_dir": str(wd.out), "restore_tasks": True, "check_updates": False, "auto_retry": 0,
           "captions": False, "stop_on_existing": 3, "sub_auto_hours": 0, "tray_notify": True, **settings}
    res = SITES.run_v011(v011, wd.appdir.parent, wd.site, wd.netlog, {"settings": cfg, "steps": steps}, wd.tmp / tag)
    assert not res["error"], res["error"]
    assert res["version"] == "0.11.0"
    wd.site.data = json.loads(wd.site.path.read_text("utf-8"))     # (a step may have rewritten it)
    return res


def v011_data(wd: World, v011: Path) -> tuple[dict, list]:
    """v0.11.0 makes the data: subscriptions, two automatic updates, a manual download of another list, ★ / 标签."""
    site = wd.site
    site.bili_up(MID, UP, SITES.videos("up", 4))
    site.bili_list("seasons", "111", MID, "合集A", SITES.videos("sA", 3))
    site.bili_list("series", "222", MID, "列表B", SITES.videos("lB", 2))
    site.weibo_user(UID, WB, SITES.weibo_posts(3))
    site.x_user("nasa_fan", "NASA 粉丝", SITES.tweets(3))
    later = deepcopy(site.data)                     # two new videos; yt-dlp breaks at the older one
    newer = SITES.videos("up", 2, start=4)
    later["bilibili"]["ups"][MID]["videos"] = newer + later["bilibili"]["ups"][MID]["videos"]
    later["bilibili"]["crash"] = {newer[1]["bvid"]: "yt-dlp 内部错误（e2e）"}
    steps = [{"op": "add", "url": u} for u in (UP_URL, LIST_A, WB_URL, X_URL)]
    steps += [{"op": "update", "all": True},
              {"op": "download", "url": LIST_B},              # pasted by hand: v0.11 books it on LIST_A's subscription
              {"op": "site", "data": later},
              {"op": "update", "urls": [UP_URL]},
              {"op": "star", "platform": "bilibili", "author": UP, "n": 1},
              {"op": "tag", "platform": "weibo", "author": WB, "tag": "旧版标签"},
              {"op": "seen", "platform": "bilibili", "author": "合集_合集A", "n": 1},
              {"op": "state"}]
    return run_v011(wd, v011, steps, "v011_make"), newer


def check_v011_data(wd: World, res: dict, newer: list) -> None:
    """What v0.11 left (the starting point of the upgrade): its own formats, no v0.12 traces."""
    first = res["runs"][4]["tasks"]
    assert [(t["status"], t["ok"]) for t in first] == [(DONE, 4), (DONE, 3), (DONE, 3), (DONE, 3)], first
    (manual,) = res["runs"][5]["tasks"]
    assert (manual["status"], manual["ok"]) == (DONE, 2), manual
    (cut,) = res["runs"][6]["tasks"]
    assert cut["status"] == DONE and cut["ok"] == 1 and "yt-dlp 内部错误" in cut["message"], cut
    subs = {s["url"]: s for s in res["states"][-1]["subs"]}
    assert subs[LIST_A]["key"] == OLD_LIST_KEY and subs[LIST_A]["name"] == f"{UP} / 列表_列表B", \
        "v0.11 booked the manual download of 列表B on 合集A's subscription"
    saved = json.loads(subscriptions_file().read_text("utf-8"))
    assert len(saved) == 4 and not any("key_version" in d or "paused" in d for d in saved)
    assert tree_keys(wd.out) == {}, "v0.11 writes no .og_account"
    up = wd.out / "bilibili" / UP
    assert (up / INCOMPLETE_FILE).is_file() and (wd.out / "x" / "nasa_fan" / INCOMPLETE_FILE).is_file()
    assert len(media(up)) == 5 and not any(newer[1]["bvid"] in n for n in media(up))
    assert res["states"][-1]["new_counts"] == {f"bilibili:profile:{MID}": 5, OLD_LIST_KEY: 2,
                                               f"weibo:profile:{UID}": 3, "x:profile:nasa_fan": 3}


def upgrade(wd: World, res: dict, newer: list):
    """v0.12 starts on the v0.11 data (with its task list) and updates every subscription once.  The 微博 author
    renamed meanwhile: its automatic subscription name (v0.11's) leads v0.12 to the old folder (step 3)."""
    wd.site.data["bilibili"]["crash"] = {}
    wd.site.data["weibo"]["users"][UID]["name"] = WB + "新名"
    wd.site.save()
    old_posts = posts_of(res["states"][-1])
    w = wd.start(restore_tasks=True)
    a = w.subs.find(LIST_A)
    # the one-time B站 key migration ran at start: 合集A has its own key, its 「新」 posts moved with it
    assert a.key == f"{OLD_LIST_KEY}:season:111" and [s.key_version for s in w.subs] == [SUBS.KEY_VERSION] * 4
    assert w.library.new_counts() == {f"bilibili:profile:{MID}": 5, a.key: 2, f"weibo:profile:{UID}": 3,
                                      "x:profile:nasa_fan": 3}
    assert [d["key_version"] for d in json.loads(subscriptions_file().read_text("utf-8"))] == [SUBS.KEY_VERSION] * 4
    # v0.11's task list is restored and nothing of it runs again
    restored = list(w.sched.tasks.values())
    assert restored and all(not t.unfinished for t in restored)
    assert lib_state(w.library) == old_posts, "★ / 标签 / 新 / 下载时间 as v0.11 left them"
    tasks = wd.update(list(w.subs.items))
    assert len(tasks) == 4
    return w, {t.spec.url: t for t in tasks}, old_posts


def check_upgrade(wd: World, w, by: dict, old_posts: dict, newer: list) -> None:
    out, up = wd.out, wd.out / "bilibili" / UP
    # B站 UP主: its v0.11 folder is claimed (④), the cut v0.11 run's marker forces one full scan, which fetches the
    # one video v0.11 missed and clears the marker
    t = by[UP_URL]
    assert (t.status, t.ok) == (DONE, 1), t.message
    assert FULL_SCAN in log_text(t) and not (up / INCOMPLETE_FILE).exists()
    assert any(newer[1]["bvid"] in n for n in media(up)) and len(media(up)) == 6
    # 合集A: the hint v0.11 left (「UP / 列表_列表B」) does not take 列表B's folder; its own one is claimed
    t = by[LIST_A]
    assert (t.status, t.ok, t.skip) == (DONE, 0, 3), t.message
    assert t.spec.folder_hint == f"{UP} / 列表_列表B"
    assert w.subs.find(LIST_A).name == f"{UP} / 合集_合集A", "the automatic name follows the right folder again"
    for url in (WB_URL, X_URL):
        assert (by[url].status, by[url].ok) == (DONE, 0), by[url].message
    # 微博: renamed since v0.11; the subscription's automatic name (v0.11's) is the hint to its unmarked folder
    assert by[WB_URL].spec.folder_hint == WB and f"按订阅名称认回原来的作者文件夹：{WB}" in log_text(by[WB_URL])
    assert tree_keys(out) == {f"bilibili\\{UP}": {f"bilibili:{MID}"},
                              f"bilibili\\{UP}\\合集_合集A": {"bilibili:list:season:111"},
                              f"weibo\\{WB}": {f"weibo:{UID}"}}
    assert names(out / "bilibili") == [UP] and names(out / "weibo") == [WB] and names(out / "x") == ["nasa_fan"]
    assert [n for n in names(up) if not n.startswith(".") and (up / n).is_dir()] == ["列表_列表B", "合集_合集A"]
    # nothing downloaded again; ★ / 标签 / 新 / 下载时间 kept; 「新」 +1 for the new video
    now = lib_state(w.library)
    assert {k: v for k, v in now.items() if k in old_posts} == old_posts and len(now) == len(old_posts) + 1
    assert w.library.new_counts()[f"bilibili:profile:{MID}"] == 6
    # the markers: X's (syndication: only the newest) is v0.12's own now
    st = IncompleteMarker(out / "x" / "nasa_fan").read()
    assert st and st["kind"] == "interrupted"


# ====================================================================== F4
def test_f4_upgrade_from_real_v011_data(world, v011):
    res, newer = v011_data(world, v011)
    check_v011_data(world, res, newer)
    w, by, old_posts = upgrade(world, res, newer)
    check_upgrade(world, w, by, old_posts, newer)
    assert any(b[1].startswith("4 个订阅，1 条新作品") for b in world.balloons), world.balloons


def test_f4_a_retitled_list_named_after_another_list_by_v011_keeps_its_own_folder(world, v011):
    """(final review upgrade-1) v0.11 renamed 合集A's subscription after the manual download of 列表B
    (「UP / 列表_列表B」), and 合集A got a new title before v0.12 updated it: that hint (another list type, none of
    合集A's videos) is left alone and 合集A's own v0.11 folder is claimed by its videos - nothing is downloaded again,
    列表B's folder records no id of 合集A (v0.12 used to download 合集A again into 列表B's folder)."""
    res, newer = v011_data(world, v011)
    world.site.data["bilibili"]["seasons"]["111"]["title"] = "合集A（新版）"
    world.site.save()
    w, by, _old = upgrade(world, res, newer)
    t = by[LIST_A]
    assert (t.status, t.ok, t.skip) == (DONE, 0, 3), (t.message, log_text(t))
    assert t.spec.folder_hint == f"{UP} / 列表_列表B" and "合集文件夹：列表_列表B" not in log_text(t)
    assert "按合集里已下载的视频认回原来的合集文件夹：合集_合集A" in log_text(t)
    keys = tree_keys(world.out)
    assert keys[f"bilibili\\{UP}\\合集_合集A"] == {"bilibili:list:season:111"}
    assert f"bilibili\\{UP}\\列表_列表B" not in keys
    assert not (world.out / "bilibili" / UP / "合集_合集A（新版）").exists()
    assert w.subs.find(LIST_A).name == f"{UP} / 合集_合集A", "the automatic name follows its own folder again"


def test_f4_v011_folders_named_by_the_id_are_claimed_once_the_name_can_be_read(world, v011):
    """v0.11 named the folder after the account id when it could not read the nickname (B站: the name card and
    arc/search refused, the listing from recArchivesByKeywords; 微博: profile/info refused) - the plan's
    「读不到昵称时，程序会新建 bilibili/<mid>」.  v0.12 reads the names again: the id folders are the authors' v0.11
    folders and must be claimed, not downloaded again into a new folder of the name."""
    site = world.site
    up = site.bili_up(MID, UP, SITES.videos("idup", 4))
    up.update(card_code=-412, arc_refused=True)
    wbu = site.weibo_user(UID, WB, SITES.weibo_posts(3))
    wbu["info_refused"] = True
    site.save()
    res = run_v011(world, v011, [{"op": "add", "url": UP_URL}, {"op": "add", "url": WB_URL},
                                 {"op": "update", "all": True}, {"op": "state"}], "v011_ids")
    assert [(t["status"], t["ok"]) for t in res["runs"][2]["tasks"]] == [(DONE, 4), (DONE, 3)]
    out = world.out
    assert names(out / "bilibili") == [MID] and names(out / "weibo") == [UID], "v0.11's folders of the ids"
    assert [s["name"] for s in res["states"][-1]["subs"]] == [MID, UID] and \
        not any(s["name_auto"] for s in res["states"][-1]["subs"]), "(no automatic name: no folder_hint later)"
    # v0.12: the platforms answer with the names again
    del site.data["bilibili"]["ups"][MID]["card_code"], site.data["bilibili"]["ups"][MID]["arc_refused"]
    del site.data["weibo"]["users"][UID]["info_refused"]
    site.save()
    w = world.start()
    tasks = {t.spec.url: t for t in world.update(list(w.subs.items))}
    for url in (UP_URL, WB_URL):
        assert (tasks[url].status, tasks[url].ok) == (DONE, 0), (url, tasks[url].message, log_text(tasks[url]))
    assert names(out / "bilibili") == [MID] and names(out / "weibo") == [UID], "no second folder, nothing again"
    assert accounts.folder_keys(out / "bilibili" / MID) == {f"bilibili:{MID}"}
    assert accounts.folder_keys(out / "weibo" / UID) == {f"weibo:{UID}"}
    for url, ident in ((UP_URL, MID), (WB_URL, UID)):
        assert f"按账号认回原来的作者文件夹：{ident}（可在「已下载内容」里右键「文件夹改名…」）" in log_text(tasks[url])
    assert "停止获取更早的投稿" in log_text(tasks[UP_URL]), "the incremental stop worked in the claimed folder"


class _Em:
    """Collects the task-log lines ``engines.accounts`` writes through the caller's ``em``."""

    def __init__(self):
        self.lines: list[str] = []

    def log(self, msg, level="info"):
        self.lines.append(str(msg))


def test_the_id_folder_claim_reads_only_in_dry_runs_and_comes_after_the_hint(og_tmp):
    """The claim step behind the test above (engines.accounts), its edges: a dry run and ``create=False`` only read; a
    current-name folder, the subscription's hint and a folder marked for another account come first / stay alone;
    lists are not affected; a later run names the folder in its log."""
    from cozone.core.models import TaskOptions, TaskSpec

    def spec(hint="", dry=False):
        return TaskSpec(url="u", platform="bilibili", kind="profile", out_dir=str(og_tmp),
                        options=TaskOptions(dry_run=dry), folder_hint=hint)

    plat = og_tmp / "bilibili"
    idf = plat / MID
    idf.mkdir(parents=True)
    (idf / "20250101_BV1xxxxxx001_x.mp4").write_bytes(b"x")
    em = _Em()
    for sp, create in ((spec(dry=True), True), (spec(), False)):
        assert accounts.author_folder(sp, UP, MID, create) == idf
        assert accounts.folder_keys(idf) == frozenset() and names(plat) == [MID], "read only"
    # the hint (an automatic subscription name) comes first; then the current-name folder; then the id folder
    (plat / "旧名字").mkdir()
    assert accounts.author_folder(spec(hint="旧名字"), UP, MID) == plat / "旧名字"
    accounts._reset_for_tests()
    (plat / "旧名字" / ACCOUNT_FILE).unlink()
    (plat / UP).mkdir()
    assert accounts.author_folder(spec(), UP, MID) == plat / UP and accounts.folder_keys(idf) == frozenset()
    accounts._reset_for_tests()
    (plat / UP / ACCOUNT_FILE).unlink()
    (plat / UP).rmdir()
    # a folder of the id that another account marked is not this one's (a new folder is made)
    (idf / ACCOUNT_FILE).write_text("bilibili:999\n", "utf-8")
    assert accounts.author_folder(spec(), UP, MID) == plat / UP
    accounts._reset_for_tests()
    (idf / ACCOUNT_FILE).unlink()
    for d in (plat / UP, plat / "旧名字"):
        shutil.rmtree(d)
    # claimed: the folder's own name is recorded, so a later run says the author's name is not the folder's
    assert accounts.author_folder(spec(), UP, MID) == idf and accounts.recorded_name(idf, f"bilibili:{MID}") == MID
    assert any(f"按账号认回原来的作者文件夹：{MID}" in x for x in em.lines)
    accounts._reset_for_tests()
    em.lines.clear()
    assert accounts.author_folder(spec(), UP, MID) == idf
    assert f"作者已改名为 {UP}，继续使用原文件夹 {MID}（可在「已下载内容」里右键「文件夹改名…」）" in em.lines
    # list folders: no such step (a list folder named after its id is no v0.11 shape)
    assert accounts.list_folder(spec(), idf, "合集_标题", "season:7") == idf / "合集_标题"


# ====================================================================== F5
def test_f5_rollback_to_v011_keeps_the_downloads_and_loses_only_the_new_settings(world, v011):
    res, newer = v011_data(world, v011)
    w, by, old_posts = upgrade(world, res, newer)
    out, lib = world.out, w.library
    # things only v0.12 knows
    b, _ = w.subs.add(LIST_B)                                   # a second list of the UP主: its own subscription
    (tb,) = world.update([b])
    assert (tb.status, tb.ok) == (DONE, 0) and b.name == f"{UP} / 列表_列表B", tb.message
    up_sub, wb_sub, x_sub = (w.subs.find(u) for u in (UP_URL, WB_URL, X_URL))
    w.subs.set_paused([wb_sub.key], True)
    w.subs.set_interval([up_sub.key], 24)
    w.subs.set_notify([x_sub.key], False)
    assert names(out / "weibo") == [WB], "the 微博 author renamed; v0.12 kept the folder"
    w.s.min_free_gb = 5.0                                       # 设置 →「保留空间」
    w.s.save()
    assert json.loads((app_dir() / "settings.json").read_text("utf-8"))["min_free_gb"] == 5.0
    # the X account renamed: 修改链接 renames its folder (library backup + move_folders)
    world.site.x_user("nasa_fan2", "NASA 粉丝", world.site.data["x"]["users"].pop("nasa_fan")["tweets"])
    w._confirm_sub = lambda title, text: True
    msg = w._relink_subscription(x_sub, "https://x.com/nasa_fan2")
    assert "已把文件夹「nasa_fan」改名为「nasa_fan2」，资料库里 3 个作品跟着改好了" in msg, msg
    assert list(app_dir().glob("library-backup-*.db")), "relocate backed the library up first"
    x2 = "https://x.com/nasa_fan2"
    # a listing v0.12 put to rest (cut twice at the same depth): v0.12's own marker lines
    now = int(time.time())
    IncompleteMarker(out / "bilibili" / UP).set("rate_limited: B站投稿列表被风控拦截（HTTP 412）", kind="interrupted",
                                                 depth=4, listed=4, stuck=2, round_at=now, recheck=now + 7 * 86400)
    marker_v012 = (out / "bilibili" / UP / INCOMPLETE_FILE).read_text("utf-8")
    assert "stuck: 2" in marker_v012 and "recheck:" in marker_v012
    notify_state = app_dir() / "notify_state.json"
    reminders = notify_state.read_bytes()                     # (v0.12's reminder state: the quiet batches)
    keys_before = tree_keys(out)
    posts_before = lib_state(lib)
    world.stop()                                              # (the app's exit: tasks.json saved)
    # ---------------------------------------------------------------- v0.11.0 again, on what v0.12 left
    res2 = run_v011(world, v011, [{"op": "state"}, {"op": "cleanup"}, {"op": "update", "all": True},
                                  {"op": "state"}], "v011_back")
    loaded, after = res2["states"]
    subs = {s["url"]: s for s in loaded["subs"]}
    # no crash; v0.12's task list is restored, nothing of it runs again
    assert loaded["tasks"] and all(t["status"] in (DONE, "failed", "canceled") for t in loaded["tasks"])
    # the second list subscription of the UP主 is dropped on load (one v0.11 key for every list of it)
    assert set(subs) == {UP_URL, LIST_A, WB_URL, x2}, sorted(subs)
    assert subs[LIST_A]["key"] == OLD_LIST_KEY
    assert not any(k in subs[u] for u in subs for k in ("paused", "interval_hours", "notify", "key_version"))
    # its 「新 N」 shows nothing: the posts carry the v0.12 key (they are still 「新」 in the library)
    assert loaded["new_counts"].get(OLD_LIST_KEY, 0) == 0 and loaded["new_counts"][f"{OLD_LIST_KEY}:season:111"] == 2
    # 维护 → 清理 leaves the .og_account files alone
    assert not any(ACCOUNT_FILE in p for p in res2["cleanup"]), res2["cleanup"]
    by2 = {t["url"]: t for t in res2["runs"][0]["tasks"]}
    assert set(by2) == {UP_URL, LIST_A, WB_URL, x2}, "the paused subscription is updated again (no 暂停 in v0.11)"
    assert res2["balloons"], "v0.11 pops its batch balloon (the 通知 off of the X subscription is gone)"
    # nothing downloaded again where the folder still has the author's current name (also the X folder 修改链接
    # renamed: X folders are named after the handle) ...
    for url in (UP_URL, LIST_A, x2):
        assert (by2[url]["status"], by2[url]["ok"]) == (DONE, 0), by2[url]
    assert FULL_SCAN in by2[UP_URL]["log"], "v0.11 scans a resting listing in full again"
    assert not (out / "bilibili" / UP / INCOMPLETE_FILE).exists()
    # ... but an author who renamed is downloaded again, into a folder of the new name (v0.11 knows no ids)
    assert (by2[WB_URL]["status"], by2[WB_URL]["ok"]) == (DONE, 3), by2[WB_URL]
    assert names(out / "weibo") == sorted([WB, WB + "新名"])
    # what v0.12 wrote survives v0.11: .og_account files, ★ / 标签 / 新 / 下载时间, notify_state.json
    assert tree_keys(out) == keys_before
    olds = posts_of(after)
    assert {k: v for k, v in olds.items() if k in posts_before} == posts_before
    assert notify_state.read_bytes() == reminders
    assert names(out / "x") == ["nasa_fan2"]
    saved = json.loads(subscriptions_file().read_text("utf-8"))
    assert {d["url"] for d in saved} == {UP_URL, LIST_A, WB_URL, x2}, "v0.11 saved the file: 列表B is gone"
    v012_fields = ("paused", "interval_hours", "last_check", "notify", "alert_kind", "alert_at", "local_at",
                   "local_error", "key_version")
    assert not any(k in d for d in saved for k in v012_fields), "v0.11 writes its own fields only"
    assert "min_free_gb" not in json.loads((app_dir() / "settings.json").read_text("utf-8")), \
        "保留空间 is gone once v0.11 saved its settings"
