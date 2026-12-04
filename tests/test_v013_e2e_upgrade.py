"""v0.13 end to end, U1-U3: real v0.12.0 data -> v0.13 -> back to v0.12.0 -> v0.13 again, offline, on one %APPDATA% and
one download directory.

v0.12.0's own code (the release commit 69745f2 from git, tests/test_v013_e2e_upg_v012.py: its MainWindow offscreen,
its scheduler and its workers in a child process) and v0.13 (this process: test_v012_e2e_folders.World, an offscreen
MainWindow -> the real Scheduler -> the ``--worker`` children) take turns on the fake sites of
tests/test_v012_e2e_sites.py (B站 with 图文, X; the worker children refuse any other network).  保存文案 is on.

* U1 v0.12 makes the data: a 动态-page subscription kept from before v0.11 (every v0.12 update ends 「暂不支持」), an
  X 精选 subscription and an X /media one, paused TikTok 直播 / Threads 回复 subscriptions, a B站 run cut by yt-dlp
  (.og_incomplete), a B站 listing v0.12 put to rest (cut twice at one depth), ★ / 标签 / seen, works deleted to the
  recycle bin from 已下载内容, and - with 暂停队列 - queued tasks of tab links in tasks.json.  v0.13 starts on it:
  the one-time link migration with its log lines (once), the queued tab links refused once with the right text, the
  first automatic batch downloads no video again (the cut listing scans in full once, the resting one stays at rest,
  deleted works stay away), adds 图文 within the per-run cap and the day's quota, keeps ★ / 标签 / 新 / 下载时间 and
  已删除的作品; a restart migrates nothing and its batch fetches nothing.
* U2 v0.13 adds what only it knows (a 抖音 subscription paused by the 小号 gate's 「先暂停这些订阅」, a 小红书 gate
  still waiting for the choice in first_login_gate.json with the pasted task it paused, 图文 files and their
  .og_opus.txt, bili_opus_quota.json, the daily userdata snapshot); v0.12 runs on it: start, 订阅 window, an update
  batch, a new X 文章-tab subscription, 删除到回收站 of a 图文, 重建索引, 已下载内容, 已删除的作品, 清理 - no crash,
  nothing downloaded again, ★ / 标签 / 新 kept, v0.13's files left alone; what is lost or different is pinned.
* U3 v0.13 again: no second migration (only the tab subscription v0.12 added is migrated), nothing downloaded twice
  (the 图文 ledger - also for the 图文 deleted in v0.12 - and the quota file still count; 25 图文 posted meanwhile come
  as new), ★ / 标签 / 新 intact, what v0.12 wrote meanwhile (new posts, its cut marker) taken over, the waiting 小红书
  gate back.

Skipped when git or the v0.12.0 commit is not available here.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import time
from copy import deepcopy
from pathlib import Path

import pytest

import test_v012_e2e_sites as SITES
import test_v013_e2e_upg_v012 as V012
from cozone.core import scheduler as S
from cozone.core import subscriptions as SUBS
from cozone.core import trash
from cozone.core.scheduler import DONE, FAILED, PAUSED, QUEUED
from cozone.core.settings import Settings, app_dir, subscriptions_file, tasks_file
from cozone.engines import accounts, bili_opus, common
from cozone.engines.base import DELETED_FILE
from cozone.engines.common import INCOMPLETE_FILE, IncompleteMarker
from cozone.gui import login_dialog as ld
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from test_v012_e2e_folders import World, lib_state, log_text, media, pump
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw, ld)

MID_A, UP_A = "528182630", "叨叨冯聊音乐"
MID_B, UP_B = "3493118", "图文和动态的UP"
MID_C, UP_C = "4000123", "列表歇着的UP"                         # (v0.12 put its listing to rest)
A_URL = f"https://space.bilibili.com/{MID_A}"
C_URL = f"https://space.bilibili.com/{MID_C}"
MID_D, UP_D = "5000456", "只要视频的UP"                         # (「仅视频」 chosen for it in v0.12)
D_URL = f"https://space.bilibili.com/{MID_D}"
B_DYN = f"https://space.bilibili.com/{MID_B}/dynamic"          # (subscribed before v0.11 refused 动态 pages)
B_URL = f"https://space.bilibili.com/{MID_B}"
XH, XM = "hl_fan", "media_fan"
XH_TAB, XH_URL = f"https://x.com/{XH}/highlights", f"https://x.com/{XH}"
XM_URL = f"https://x.com/{XM}/media"                            # (the works page itself: never rewritten)
TT, TH = "tt_live_fan", "th_fan"
TT_TAB, TT_URL = f"https://www.tiktok.com/@{TT}/live", f"https://www.tiktok.com/@{TT}"
TH_TAB, TH_URL = f"https://www.threads.com/@{TH}/replies", f"https://www.threads.com/@{TH}"
TH_REPOSTS = f"https://www.threads.com/@{TH}/reposts"
XN = "new_fan"                                                  # (subscribed during the rollback, by v0.12)
XN_TAB, XN_URL = f"https://x.com/{XN}/articles", f"https://x.com/{XN}"
DY_URL = "https://www.douyin.com/user/MS4wLjABAAAAupgrade013"
XHS_URL = "https://www.xiaohongshu.com/user/profile/6537bf67000000000400a9ff"
XHS_PASTED = "https://www.xiaohongshu.com/user/profile/6537bf67000000000400aaaa"   # (a pasted link, no subscription)
# test-only cookies (never a real account)
DY_COOKIES = "# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tTEST_ONLY_FAKE\n"
XHS_COOKIES = "# Netscape HTTP Cookie File\n.xiaohongshu.com\tTRUE\t/\tTRUE\t0\tweb_session\tTEST_ONLY_FAKE\n"
GATE_DY = "登录：保存了抖音登录：1 个抖音订阅的下次更新会带小号运行"
GATE_XHS = "登录：保存了小红书登录：1 个小红书订阅的下次更新会带小号运行"
GATE_BUTTONS = ["先暂停这些订阅", "照常更新"]
RESTORE_LOGIN = "恢复登录前暂停的订阅"
_TAB_TAIL = "列表，未下载任何内容（要下载该用户自己发布的作品，请粘贴主页链接）"
REFUSED = {XH_TAB: "暂不支持下载 X / Twitter 的「精选」" + _TAB_TAIL,
           TT_TAB: "暂不支持下载 TikTok 的「直播」，未下载任何内容（要下载该用户自己发布的作品，请粘贴主页链接）",
           TH_REPOSTS: "暂不支持下载 Threads 的「转发」" + _TAB_TAIL}
V012_DYN_REFUSED = "暂不支持下载哔哩哔哩的「动态」列表"
FULL_SCAN = "上次扫描未完整（被限流或接口中断），本次忽略「只补新内容」做一次完整扫描"
RESTING = "列表此前连续 2 轮停在约第 3 个作品：每 7 天完整扫描一次"
REWRITTEN = "链接已改为作品页"
LATER = "图文还有更早的，"
DAY = 50                                    # OG_BILI_OPUS_DAY: older 图文 a day, every B站 task together
DAY_USED = f"今天所有 B站 任务共用的补图文额度（每天 {DAY} 篇）已用完："     # (final review: never 「明天」)
CAP = bili_opus.RUN_DEFAULT                 # older 图文 per automatic update
N_OPUS_A, N_OPUS_B, N_OPUS_C = 45, 40, 5    # (A: two pictures, the second a live photo; B, C: one picture)
DAY_A = DAY - CAP - N_OPUS_C                # A's share of the first day: B (first) takes the cap, C all of his
N_NEW = 25                                  # A's new 图文 while v0.12 ran (more than one list page)
GATE_FILE = getattr(MS, "GATE_FILE", "first_login_gate.json")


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
def v012():
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "Temp" / "og"
    base.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="pytest_", dir=base))
    src = V012.v012_source(root)
    if src is None:
        shutil.rmtree(root, ignore_errors=True)
        pytest.skip(f"v0.12.0 (git commit {V012.V012_COMMIT[:7]}) is not available here")
    yield src
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture()
def world(app, fresh_appdata, og_tmp, monkeypatch):
    accounts._reset_for_tests()
    monkeypatch.setenv(bili_opus.ENV_DAY, str(DAY))
    monkeypatch.delenv(bili_opus.ENV_SWITCH, raising=False)
    wd = World(og_tmp, fresh_appdata, monkeypatch)
    wd.opus_log = og_tmp / "opus_req.txt"
    yield wd
    wd.stop()
    wd.no_network()
    accounts._reset_for_tests()


# ====================================================================== helpers
def run_v012(wd: World, v012: Path, child_env, steps: list, tag: str, **settings) -> dict:
    """v0.12.0 on the world's %APPDATA% / download directory (``V012.run_v012``)."""
    cfg = {"out_dir": str(wd.out), "restore_tasks": True, "check_updates": False, "auto_retry": 0,
           "captions": True, "stop_on_existing": 3, "sub_auto_hours": 0, "tray_notify": True, "min_free_gb": 0.0,
           **settings}
    res = V012.run_v012(v012, child_env(wd.appdir.parent), wd.site, wd.netlog, {"settings": cfg, "steps": steps},
                        wd.tmp / tag)
    assert not res["error"], res["error"]
    assert res["version"] == "0.12.0" and res["registry"] == []
    wd.site.data = json.loads(wd.site.path.read_text("utf-8"))     # (a step may have rewritten it)
    return res


def start_v013(wd: World, caplog) -> tuple:
    """v0.13 starts on the world's data (its task list restored, 保存文案 on, automatic retries as by default, B站 one
    task at a time so the quota's order is known); returns the window and the migration's log lines of the start."""
    accounts._reset_for_tests()
    wd._pushed = 0                           # (World counts the files pushed to this window's indexer)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="cozone"):
        w = wd.start(restore_tasks=True)
    lines = [r.getMessage() for r in caplog.records if REWRITTEN in r.getMessage()]
    w.s.captions = True
    w.s.limits = dict(w.s.limits, bilibili=1)
    w.s.auto_retry = Settings().auto_retry          # (the default: a refusal must not be retried all the same)
    return w, lines


def posts_of(state: dict) -> dict:
    """A v0.12 state dump -> work id -> (folder name, ★, 标签, 新, 下载时间), like ``lib_state``."""
    return {p["work_id"]: (Path(p["folder"]).name, p["favorite"], tuple(p["tags"]), p["is_new"], p["added_at"])
            for p in state["posts"]}


def by_url(tasks) -> dict:
    return {t["url"] if isinstance(t, dict) else t.spec.url: t for t in tasks}


def runs(res: dict, op: str) -> list[dict]:
    """The reports of one kind of step, in order."""
    return [r for r in res["runs"] if r["op"] == op]


def saved_subs() -> dict:
    """subscriptions.json as saved: url -> entry."""
    return {d["url"]: d for d in json.loads(subscriptions_file().read_text("utf-8"))}


def requests_of(log: Path, what: str = "") -> list[tuple]:
    """The 图文 requests the worker children sent (``("feed", mid, offset)`` / ``("detail", id)``)."""
    try:
        lines = log.read_text("utf-8").splitlines()
    except OSError:
        return []
    out = [tuple(ln.split()[1:]) for ln in lines if len(ln.split()) >= 3]
    return [r for r in out if not what or r[0] == what]


def stem(post: dict) -> str:
    return f"{common.day_str(post['pubdate'])}_{post['id']}"


def files(folder: Path) -> list[str]:
    """The media files of a folder (no caption .txt, no bookkeeping)."""
    return [n for n in media(folder) if not n.endswith(".txt")]


def opus_files(folder: Path) -> list[str]:
    """The 图文 files of an UP主 folder (pictures and live parts): ``<YYYYMMDD>_<19-digit id>_<n>...``."""
    return [n for n in files(folder) if len(n.split("_")) >= 3 and len(n.split("_")[1]) >= 19]


def video_files(folder: Path) -> list[str]:
    return [n for n in files(folder) if n.endswith(".mp4") and not n.endswith("_live.mp4")]


def snapshot_bytes(paths) -> dict:
    return {str(p): Path(p).read_bytes() for p in paths if Path(p).is_file()}


def today() -> str:
    """The quota's day (Asia/Shanghai), as bili_opus.Quota counts it."""
    return common.day_str(time.time())


def quota() -> dict:
    return json.loads((app_dir() / bili_opus.QUOTA_FILE).read_text("utf-8"))


def check_videos_only(wd: World, t) -> None:
    """The 「仅视频」 UP主 D (chosen in v0.12's 「下载内容…」): its update fetched nothing (its two videos are there),
    asked for no 图文 at all and left no 图文 / ledger in its folder."""
    up_d = wd.out / "bilibili" / UP_D
    assert (t.status, t.ok, t.spec.options.images, t.spec.options.videos) == (DONE, 0, False, True), t.message
    ids_d = {MID_D} | {p["id"] for p in wd.site.data["bilibili"]["opus"][MID_D]}
    assert not [r for r in requests_of(wd.opus_log) if r[1] in ids_d], requests_of(wd.opus_log)
    assert len(video_files(up_d)) == 2 and not opus_files(up_d) and not (up_d / bili_opus.LEDGER_FILE).exists()


def deleted_window(w) -> list[tuple]:
    """已下载内容 → 整理 → 已删除的作品 as it opens (v0.13: the model-backed window): (folder name, names)."""
    dlg = w._open_library()
    assert dlg is not None and dlg.wait_idle(20)
    dd = dlg.open_deleted()
    try:
        return sorted((Path(r["folder"]).name, tuple(r["names"])) for r in dd.records)
    finally:
        dd.close()


# ====================================================================== U1: v0.12 makes the data
class Data:
    """The fake sites' works and v0.12's result."""

    def __init__(self, wd: World):
        site = wd.site
        self.vids_a = site.bili_up(MID_A, UP_A, SITES.videos("ua", 4))["videos"]
        self.vids_b = site.bili_up(MID_B, UP_B, SITES.videos("ub", 3))["videos"]
        self.vids_c = site.bili_up(MID_C, UP_C, SITES.videos("uc", 3))["videos"]
        self.vids_d = site.bili_up(MID_D, UP_D, SITES.videos("ud", 2))["videos"]
        self.tw_h = site.x_user(XH, "精选粉丝", SITES.tweets(3))["tweets"]
        self.tw_m = site.x_user(XM, "媒体粉丝", SITES.tweets(2, start=10))["tweets"]
        self.newer_a = SITES.videos("ua", 2, start=4)            # yt-dlp breaks at the older one of these
        self.res: dict = {}
        self.star, self.seen = self.vids_a[0]["bvid"], self.vids_a[1]["bvid"]
        self.gone_video = self.vids_a[-1]["bvid"]                # (the oldest: only a full scan lists it again)
        self.gone_tweet, self.tagged = self.tw_h[-1]["id"], self.tw_m[0]["id"]

    def later(self, wd: World) -> dict:
        later = deepcopy(wd.site.data)
        later["bilibili"]["ups"][MID_A]["videos"] = self.newer_a + later["bilibili"]["ups"][MID_A]["videos"]
        later["bilibili"]["crash"] = {self.newer_a[1]["bvid"]: "yt-dlp 内部错误（e2e）"}
        return later

    @property
    def state(self) -> dict:
        return self.res["states"][-1]


def v012_data(wd: World, v012: Path, child_env) -> Data:
    """v0.12.0 makes the data (see the module docstring)."""
    d = Data(wd)
    # a 动态 page subscribed before v0.11 refused such links: v0.12 keeps it, each of its updates ends 「暂不支持」
    subscriptions_file().write_text(json.dumps([{"url": B_DYN, "platform": "bilibili", "ident": MID_B, "name": MID_B,
                                                 "kind": "profile", "added": time.time() - 90 * 86400}]), "utf-8")
    steps = [{"op": "add", "url": u} for u in (C_URL, A_URL, XH_TAB, XM_URL, TT_TAB, TH_TAB, D_URL)]
    steps += [{"op": "sub_pause", "urls": [TT_TAB, TH_TAB]},          # (no TikTok / Threads site here: never run)
              {"op": "override", "urls": [D_URL], "images": False, "videos": True},      # 「下载内容…」: 仅视频
              {"op": "update", "all": True},
              {"op": "update", "urls": [B_DYN]},
              {"op": "site", "data": d.later(wd)},
              {"op": "update", "urls": [A_URL]},
              # C's listing was cut twice at the same depth: v0.12 rests it (incremental until the re-check)
              {"op": "marker", "folder": str(wd.out / "bilibili" / UP_C),
               "reason": "rate_limited: B站投稿列表被风控拦截（HTTP 412）",
               "fields": {"kind": "interrupted", "depth": 3, "listed": 3, "stuck": 2},
               "times": {"round_at": 0, "recheck": 5 * 86400}},
              {"op": "update", "urls": [C_URL]},
              {"op": "star", "work_ids": [d.star]},
              {"op": "tag", "work_ids": [d.tagged], "tag": "旧版标签"},
              {"op": "seen", "work_ids": [d.seen]},
              {"op": "delete", "work_ids": [d.gone_video, d.gone_tweet]},
              {"op": "state"},
              # quit with tasks still queued: 暂停队列, then an automatic update and three pasted links
              {"op": "queue", "paused": True},
              {"op": "update", "urls": [XH_TAB], "settle": False},
              {"op": "paste", "urls": [TT_TAB, TH_REPOSTS, XM_URL], "settle": False},
              {"op": "state"}]
    d.res = run_v012(wd, v012, child_env, steps, "v012_make")
    return d


def check_v012_data(wd: World, d: Data) -> None:
    """What v0.12 left - the starting point of the upgrade: its own formats, no v0.13 traces."""
    res, out = d.res, wd.out
    upd = runs(res, "update")
    first = by_url(upd[0]["tasks"])
    assert set(first) == {B_DYN, C_URL, A_URL, XH_TAB, XM_URL, D_URL}, "the paused TikTok / Threads ones do not run"
    assert first[B_DYN]["status"] == FAILED and V012_DYN_REFUSED in first[B_DYN]["message"], first[B_DYN]
    assert [(first[u]["status"], first[u]["ok"]) for u in (C_URL, A_URL, XH_TAB, XM_URL, D_URL)] == \
        [(DONE, 3), (DONE, 4), (DONE, 3), (DONE, 2), (DONE, 2)]
    (again,) = upd[1]["tasks"]
    assert again["status"] == FAILED and V012_DYN_REFUSED in again["message"], again
    (cut,) = upd[2]["tasks"]
    assert cut["status"] == DONE and cut["ok"] == 1 and "yt-dlp 内部错误" in cut["message"], cut
    (rest,) = upd[3]["tasks"]
    assert rest["status"] == DONE and rest["ok"] == 0 and RESTING in rest["log"], rest
    (deleted,) = runs(res, "delete")
    assert deleted["started"] and deleted["done"] and len(deleted["bin"]) >= 2, deleted
    saved = saved_subs()
    assert list(saved) == [B_DYN, C_URL, A_URL, XH_TAB, XM_URL, TT_TAB, TH_TAB, D_URL]
    assert (saved[D_URL]["images"], saved[D_URL]["videos"]) == (False, True)
    assert {u: s["key_version"] for u, s in saved.items()} == dict.fromkeys(saved, 1), "v0.12's key version"
    assert saved[B_DYN]["fail_streak"] == 2 and saved[B_DYN]["last_error_kind"] == "unsupported"
    assert saved[TT_TAB]["paused"] and saved[TH_TAB]["paused"]
    up_a, up_b, up_c = out / "bilibili" / UP_A, out / "bilibili" / UP_B, out / "bilibili" / UP_C
    rest_c = IncompleteMarker(up_c).read()
    assert (rest_c["kind"], rest_c["stuck"], rest_c["depth"]) == ("interrupted", 2, 3) and len(video_files(up_c)) == 3
    assert not up_b.exists(), "v0.12 never downloaded the 动态 page"
    assert len(video_files(up_a)) == 4 and (up_a / INCOMPLETE_FILE).is_file() and (up_a / DELETED_FILE).is_file()
    assert not any(d.gone_video in n for n in media(up_a)) and not any(d.newer_a[1]["bvid"] in n for n in media(up_a))
    assert len(files(out / "x" / XH)) == 2 and (out / "x" / XH / DELETED_FILE).is_file()
    posts = posts_of(d.state)
    assert posts[d.star][1] and posts[d.tagged][2] == ("旧版标签",) and not posts[d.seen][3] and posts[d.star][3]
    assert d.gone_video not in posts and d.gone_tweet not in posts
    # tasks.json: the queue was paused with four tasks in it
    queued = [t for t in json.loads(tasks_file().read_text("utf-8")) if t["status"] == QUEUED]
    assert sorted(t["spec"]["url"] for t in queued) == sorted([XH_TAB, TT_TAB, TH_REPOSTS, XM_URL])
    # nothing of v0.13 yet
    assert not list(out.rglob(bili_opus.LEDGER_FILE)) and not (app_dir() / bili_opus.QUOTA_FILE).exists()
    assert not (app_dir() / "userdata").exists()


# ====================================================================== U1: v0.13 takes over
class Upgrade:
    """What the first v0.13 session saw."""

    def __init__(self):
        self.lines: list[str] = []
        self.restored: dict = {}
        self.done_at_start: set = set()
        self.paused_at_start = False
        self.batch: dict = {}
        self.before: dict = {}
        self.after: dict = {}
        self.deleted: list = []
        self.deleted_bytes: dict = {}
        self.rest_c: dict = {}
        self.xh_before: tuple = ()          # the X 精选 subscription's record before the first batch


def upgrade(wd: World, d: Data, caplog) -> tuple:
    """v0.13 starts on the v0.12 data, the user lets the restored queue go on (「继续队列」), then the first automatic
    batch.  The UP主's 图文 are on the site from now on (v0.12 never asks for them)."""
    site = wd.site
    site.bili_opus(MID_A, SITES.opus_posts("ua", N_OPUS_A, pics=2, live=1))
    site.bili_opus(MID_B, SITES.opus_posts("ub", N_OPUS_B, pics=1))
    site.bili_opus(MID_C, SITES.opus_posts("uc", N_OPUS_C, pics=1))
    site.bili_opus(MID_D, SITES.opus_posts("ud", 5, pics=1))
    site.data["bilibili"]["crash"] = {}
    site.data["bilibili"]["reqlog"] = str(wd.opus_log)
    site.save()
    u = Upgrade()
    u.deleted_bytes = snapshot_bytes([wd.out / "bilibili" / UP_A / DELETED_FILE, wd.out / "x" / XH / DELETED_FILE])
    u.rest_c = IncompleteMarker(wd.out / "bilibili" / UP_C).read()
    w, u.lines = start_v013(wd, caplog)
    u.before = lib_state(w.library)
    u.restored = {t.spec.url: t for t in w.sched.tasks.values() if t.unfinished}
    u.done_at_start = {t.id for t in w.sched.tasks.values() if not t.unfinished}   # (v0.12's finished ones)
    u.paused_at_start = bool(w.sched.paused)
    w._set_paused(False)
    wd.wait(list(u.restored.values()), 90)
    xh = w.subs.find(XH_URL)
    u.xh_before = (xh.fail_streak, xh.last_ok, xh.last_outcome, xh.last_error_kind)
    u.batch = by_url(wd.update(list(w.subs.items), timeout=240))
    u.after = lib_state(w.library)
    u.deleted = deleted_window(w)
    w._daily_tick()                          # (the window's minute timer: the day's snapshot of ★ / 标签 / 新)
    return w, u


def check_upgrade(wd: World, w, d: Data, u: Upgrade) -> None:
    out = wd.out
    up_a, up_b, up_c = out / "bilibili" / UP_A, out / "bilibili" / UP_B, out / "bilibili" / UP_C
    v012_subs = {s["url"]: s for s in d.state["subs"]}
    # the one-time link migration ran at the start, before anything was queued: one log line each
    assert sorted(u.lines) == sorted([
        f"订阅「{v012_subs[B_DYN]['name']}」的链接已改为作品页 {B_URL}（原链接 {B_DYN}，「暂不支持」的记录已清除）",
        f"订阅「{v012_subs[XH_TAB]['name']}」的链接已改为作品页 {XH_URL}（原链接 {XH_TAB}）",
        f"订阅「{v012_subs[TT_TAB]['name']}」的链接已改为作品页 {TT_URL}（原链接 {TT_TAB}）",
        f"订阅「{v012_subs[TH_TAB]['name']}」的链接已改为作品页 {TH_URL}（原链接 {TH_TAB}）"]), u.lines
    assert [s.url for s in w.subs.items] == [B_URL, C_URL, A_URL, XH_URL, XM_URL, TT_URL, TH_URL, D_URL]
    assert [s.key_version for s in w.subs.items] == [SUBS.KEY_VERSION] * 8
    # names kept; the 动态 one still had its id for a name (it never ran): its first run names it after the folder
    assert [s.name for s in w.subs.items] == [UP_B] + [v012_subs[x]["name"] for x in (C_URL, A_URL, XH_TAB, XM_URL,
                                                                                       TT_TAB, TH_TAB, D_URL)]
    assert v012_subs[B_DYN]["name"] == MID_B and w.subs.find(B_URL).name_auto
    assert w.subs.find(TT_URL).paused and w.subs.find(TH_URL).paused, "暂停 stays"
    # ★ / 标签 / 新 / 下载时间 as v0.12 left them (the index is v0.12's, nothing rebuilt)
    assert u.before == posts_of(d.state)
    # the queued v0.12 tasks: the queue waits for 继续 at a visible start; the tab links are refused once, with the
    # text of the tab - nothing downloaded, never retried; the /media profile runs and finds everything there
    assert u.paused_at_start and sorted(u.restored) == sorted([XH_TAB, TT_TAB, TH_REPOSTS, XM_URL])
    for url, text in REFUSED.items():
        t = u.restored[url]
        assert (t.status, t.ok, t.retries) == (FAILED, 0, 0) and text in t.message, (url, t.message)
        assert [x.status for x in w.sched.tasks.values() if x.spec.url == url and x.id not in u.done_at_start] == \
            [FAILED], "refused once, not queued again"
    m = u.restored[XM_URL]
    assert (m.status, m.ok) == (DONE, 0) and m.skip == 2, m.message
    # the first automatic batch: the paused subscriptions stay out
    assert set(u.batch) == {B_URL, C_URL, A_URL, XH_URL, XM_URL, D_URL}
    assert all(t.status == DONE for t in u.batch.values()), [(t.spec.url, t.status, t.message)
                                                             for t in u.batch.values()]
    ta, tb, tc = u.batch[A_URL], u.batch[B_URL], u.batch[C_URL]
    assert not ta.incomplete and not tb.incomplete and not tc.incomplete, (ta.message, tb.message, tc.message)
    # C: the listing v0.12 put to rest stays at rest (no full scan, the same rounds and re-check), its 图文 come
    assert RESTING in log_text(tc) and FULL_SCAN not in log_text(tc) and len(video_files(up_c)) == 3
    rest = IncompleteMarker(up_c).read()
    assert {k: rest.get(k) for k in ("kind", "depth", "listed", "stuck", "round_at", "recheck")} == \
        {k: u.rest_c.get(k) for k in ("kind", "depth", "listed", "stuck", "round_at", "recheck")}, rest
    opus_c = wd.site.data["bilibili"]["opus"][MID_C]
    assert tc.ok == N_OPUS_C and {f"{stem(p)}_1.jpg" for p in opus_c} <= set(media(up_c))
    # D: 「仅视频」 chosen in v0.12 keeps the 图文 off - not one 图文 request, no 图文 file, no ledger
    check_videos_only(wd, u.batch[D_URL])
    # (X without a login: syndication gives the newest only - 「不完整」 as in v0.12, the same marker kind below)
    first012 = by_url(runs(d.res, "update")[0]["tasks"])
    assert first012[XH_TAB]["message"].startswith("不完整") and u.batch[XH_URL].message.startswith("不完整")
    # B站 A: v0.12's cut listing scans in full once: only the video v0.12 missed, the deleted one stays away
    assert FULL_SCAN in log_text(ta) and not (up_a / INCOMPLETE_FILE).exists()
    assert len(video_files(up_a)) == 5 and any(d.newer_a[1]["bvid"] in n for n in video_files(up_a))
    assert not any(d.gone_video in n for n in media(up_a)), "deleted in v0.12: not downloaded again"
    # B (the 动态 page, now the works page): its videos for the first time, then its 图文
    assert len(video_files(up_b)) == 3 and accounts.folder_keys(up_b) == {f"bilibili:{MID_B}"}
    # X: nothing again, the deleted tweet stays away; the 精选 subscription's one 「暂不支持」 (its queued v0.12 task,
    # refused above) is its failure in a row; v0.16: the update without a login is cut short (「不完整」) - a 「部分
    # 成功」 that keeps the streak as it was (neither reset nor grown) and says so
    assert (u.batch[XH_URL].ok, u.batch[XM_URL].ok) == (0, 0)
    assert u.xh_before == (1, False, "failed", "unsupported"), u.xh_before
    xh = w.subs.find(XH_URL)
    want = (1, False, "partial", "incomplete", MS.PARTIAL_INCOMPLETE.format(ok=0))
    assert (xh.fail_streak, xh.last_ok, xh.last_outcome, xh.last_error_kind, xh.last_error) == want, xh
    assert len(files(out / "x" / XH)) == 2 and len(files(out / "x" / XM)) == 2
    # 图文: B first takes the run's cap, C all of his, A what is left of the day; every detail within the quota
    opus_a, opus_b = wd.site.data["bilibili"]["opus"][MID_A], wd.site.data["bilibili"]["opus"][MID_B]
    details = [r[1] for r in requests_of(wd.opus_log, "detail")]
    assert details == [p["id"] for p in opus_b[:CAP] + opus_c + opus_a[:DAY_A]], details
    assert len(opus_files(up_b)) == CAP and len(opus_files(up_a)) == 3 * DAY_A
    assert {f"{stem(p)}_1.jpg" for p in opus_b[:CAP]} | {f"{stem(p)}.txt" for p in opus_b[:CAP]} <= set(media(up_b))
    assert {f"{stem(p)}_2_live.mp4" for p in opus_a[:DAY_A]} <= set(media(up_a))
    assert LATER + "下次更新接着补" in log_text(tb) and DAY_USED + LATER + "以后接着补" in log_text(ta)
    q = quota()
    assert (q["used"], q["stopped"]) == (DAY, False) and q["day"] == today()
    assert [bili_opus.Ledger(f).top for f in (up_a, up_b, up_c)] == [opus_a[0]["id"], opus_b[0]["id"], opus_c[0]["id"]]
    assert (ta.ok, tb.ok) == (1 + 3 * DAY_A, 3 + CAP), (ta.message, tb.message)
    # the library: what was there is as it was; the new videos and 图文 are 「新」 of their subscription
    assert {k: v for k, v in u.after.items() if k in u.before} == u.before
    new = {k for k in u.after if k not in u.before}
    assert len(new) == 1 + 3 + DAY_A + CAP + N_OPUS_C and all(u.after[k][3] for k in new)
    counts, before = w.library.new_counts(), d.state["new_counts"]
    key_a, key_c = w.subs.find(A_URL).key, w.subs.find(C_URL).key
    assert counts[w.subs.find(B_URL).key] == 3 + CAP
    assert (counts[key_a], counts[key_c]) == (before[key_a] + 1 + DAY_A, before[key_c] + N_OPUS_C)
    # 已删除的作品 as v0.12 left them, .og_deleted.txt byte for byte, and so in the window
    assert snapshot_bytes(u.deleted_bytes) == u.deleted_bytes and len(u.deleted_bytes) == 2
    recs = trash.deleted_records([str(up_a), str(out / "x" / XH)])
    gone = [n for r in recs for n in r["names"]]
    assert any(d.gone_video in n for n in gone) and any(d.gone_tweet in n for n in gone), gone
    assert u.deleted == sorted((Path(r["folder"]).name, tuple(r["names"])) for r in recs)
    # the markers: X's syndication listing is still v0.12's 「只拿到最新的」 (interrupted) marker
    assert IncompleteMarker(out / "x" / XH).read()["kind"] == "interrupted"
    # v0.13's daily snapshot of ★ / 标签 / 新 (the first minute tick): what v0.12 marked and the new 「新」 posts
    (snap,) = (app_dir() / "userdata").glob("userdata-*.json")
    kept = {e["w"] for e in json.loads(snap.read_text("utf-8"))["posts"]}
    assert {d.star, d.tagged} | new <= kept and d.seen not in kept


def restart(wd: World, caplog) -> tuple:
    """v0.13 quits and starts again: returns the window, its migration lines, subscriptions.json before / after the
    start, and the next automatic batch with the 图文 requests it sent."""
    wd.stop()
    subs_before = subscriptions_file().read_bytes()
    w, lines = start_v013(wd, caplog)
    subs_after = subscriptions_file().read_bytes()
    n = len(requests_of(wd.opus_log))
    batch = by_url(wd.update(list(w.subs.items), timeout=120))
    return w, lines, (subs_before, subs_after), batch, requests_of(wd.opus_log)[n:]


def test_u1_upgrade_from_real_v012_data(world, v012, child_env, caplog):
    d = v012_data(world, v012, child_env)
    check_v012_data(world, d)
    w, u = upgrade(world, d, caplog)
    check_upgrade(world, w, d, u)
    # the next start migrates nothing and its batch fetches nothing: the full scan was once, the day's 图文 are used
    w, lines, (before, after), batch, reqs = restart(world, caplog)
    assert lines == [] and after == before
    assert not w.sched.paused and not any(t.unfinished for t in w.sched.tasks.values())
    assert all((t.status, t.ok) == (DONE, 0) for t in batch.values()), [(t.spec.url, t.message) for t in batch.values()]
    assert FULL_SCAN not in log_text(batch[A_URL]) and not any(t.incomplete for t in (batch[A_URL], batch[B_URL]))
    if quota()["day"] == today():          # (not across Shanghai's midnight: then a new day's quota began)
        assert reqs == [("feed", MID_B, "-"), ("feed", MID_C, "-"), ("feed", MID_A, "-")], reqs


# ====================================================================== U2: what only v0.13 knows, then v0.12
class Only013:
    """v0.13's own state before the rollback."""

    def __init__(self):
        self.lib: dict = {}
        self.files: dict = {}
        self.subs: dict = {}
        self.gate_file = False


def v013_only(wd: World, w, og_tmp: Path) -> Only013:
    """Made by v0.13's own code: a 抖音 subscription paused by the 小号 gate (the lite login dialog's cookies.txt, then
    「先暂停这些订阅」), a 小红书 gate still waiting for the choice with the pasted 小红书 task it paused (no 小红书
    site here: a limit of 0 keeps it from starting); next to the 图文 files / ledgers / quota of the batch and the
    daily snapshot."""
    o = Only013()
    w.subs.add(DY_URL)
    w.subs.add(XHS_URL)
    w.s.limits = dict(w.s.limits, xiaohongshu=0)
    w.input.setPlainText(XHS_PASTED)                    # (pasted into the input box, 「开始下载」)
    w._add_tasks()
    (pasted,) = [t for t in w.sched.tasks.values() if t.spec.url == XHS_PASTED]
    assert pasted.status == QUEUED and not pasted.spec.cookies
    for platform, text, notice in (("douyin", DY_COOKIES, GATE_DY), ("xiaohongshu", XHS_COOKIES, GATE_XHS)):
        f = og_tmp / f"{platform}_cookies.txt"
        f.write_text(text, "utf-8")
        dlg = ld.ManualLoginDialog(platform, w)
        try:
            dlg.apply_cookie_file(str(f))
        finally:
            dlg.deleteLater()
        assert w.notices.current.startswith(notice) and w.notices.action_labels == GATE_BUTTONS, w.notices.current
        if platform == "douyin":
            assert w.notices.trigger_action(0)                      # 「先暂停这些订阅」
    assert w.notices.current == GATE_XHS + "；排队中的 1 个任务已先暂停", w.notices.current
    assert (pasted.status, pasted.message) == (PAUSED, MS.GATE_TASK_WAIT)
    dy = w.subs.find(DY_URL)
    assert dy.paused and dy.login_paused > 0 and not w.subs.find(XHS_URL).paused
    sd = w._open_subscriptions()
    try:
        assert sd.btn_restore_login.isVisible() and sd.btn_restore_login.text() == RESTORE_LOGIN
    finally:
        sd.close()
    o.gate_file = (app_dir() / GATE_FILE).is_file()
    assert o.gate_file, "the 小红书 gate waits for the choice: kept on disk"
    out = wd.out
    keep = [out / "bilibili" / up / bili_opus.LEDGER_FILE for up in (UP_A, UP_B, UP_C)]
    keep += [app_dir() / bili_opus.QUOTA_FILE, app_dir() / GATE_FILE, *(app_dir() / "userdata").glob("*.json")]
    o.lib = lib_state(w.library)
    wd.stop()
    o.files = snapshot_bytes(keep)
    assert len(o.files) == len(keep) >= 6, sorted(o.files)
    o.subs = saved_subs()
    assert o.subs[DY_URL]["login_paused"] > 0
    assert any(t.get("side_ok") for t in json.loads(tasks_file().read_text("utf-8"))), "(v0.13's counter of 图文)"
    return o


class Rollback:
    def __init__(self):
        self.res: dict = {}
        self.new_a: dict = {}
        self.new_b: list = []
        self.new_tweet: dict = {}
        self.tweets_n: list = []
        self.gone_opus = ""
        self.reqs = 0


def rollback(wd: World, v012: Path, child_env) -> Rollback:
    """v0.12.0 again, on what v0.13 left.  Meanwhile one more video of A, one more tweet, and two videos of B with
    yt-dlp breaking at the older one (v0.12 leaves its cut marker in B's folder); in v0.12 the user subscribes an X 文章
    tab (v0.12 downloads the whole account for it) and deletes A's newest 图文 in 已下载内容: U3 takes it all over.
    No 小红书 site here: its task (queued by v0.12 with the login, there is no gate in v0.12) waits behind a limit
    of 0."""
    rb = Rollback()
    site = wd.site
    ups = site.data["bilibili"]["ups"]
    (rb.new_a,) = SITES.videos("ua", 1, start=6)
    ups[MID_A]["videos"] = [rb.new_a] + ups[MID_A]["videos"]
    rb.new_b = SITES.videos("ub", 2, start=3)
    ups[MID_B]["videos"] = rb.new_b + ups[MID_B]["videos"]
    site.data["bilibili"]["crash"] = {rb.new_b[1]["bvid"]: "yt-dlp 内部错误（回退到 v0.12）"}
    (rb.new_tweet,) = SITES.tweets(1, start=3)
    site.data["x"]["users"][XH]["tweets"] = [rb.new_tweet] + site.data["x"]["users"][XH]["tweets"]
    rb.tweets_n = site.x_user(XN, "新粉丝", SITES.tweets(2, start=20))["tweets"]
    rb.gone_opus = site.data["bilibili"]["opus"][MID_A][0]["id"]
    site.save()
    rb.reqs = len(requests_of(wd.opus_log))
    steps = [{"op": "state"}, {"op": "subs_window"},
             {"op": "add", "url": XN_TAB},
             {"op": "update", "all": True, "leave": [XHS_URL]},
             {"op": "delete", "work_ids": [rb.gone_opus]},
             {"op": "rebuild"}, {"op": "library"}, {"op": "deleted"}, {"op": "cleanup"}, {"op": "state"}]
    rb.res = run_v012(wd, v012, child_env, steps, "v012_back", limits=dict(Settings().limits, xiaohongshu=0))
    return rb


def check_rollback(wd: World, d: Data, o: Only013, rb: Rollback) -> None:
    """v0.12 on v0.13's data: no crash anywhere, nothing downloaded again, ★ / 标签 / 新 kept, v0.13's files left
    alone - and what is lost or different (README rollback note)."""
    res, out = rb.res, wd.out
    up_a, up_b = out / "bilibili" / UP_A, out / "bilibili" / UP_B
    loaded, after = res["states"][0], res["states"][-1]
    # start-up: v0.13's task list is restored, nothing of it runs again; the task the 小红书 gate paused stays paused
    # (with v0.13's note naming buttons v0.12 has not got: 继续 by hand would run it with the login); v0.13's index
    # opens as it is
    gated = [(t["status"], t["message"]) for t in loaded["tasks"] if t["url"] == XHS_PASTED]
    assert gated == [(PAUSED, MS.GATE_TASK_WAIT)], loaded["tasks"]
    assert all(t["status"] in (DONE, FAILED) for t in loaded["tasks"] if t["url"] != XHS_PASTED), loaded["tasks"]
    assert [(t["status"], t["message"]) for t in after["tasks"] if t["url"] == XHS_PASTED] == gated
    assert posts_of(loaded) == o.lib
    # the 订阅 window opens with every subscription; v0.12 has no 「恢复登录前暂停的订阅」
    (sw,) = runs(res, "subs_window")
    assert len(sw["rows"]) == 10 and RESTORE_LOGIN not in sw["buttons"], sw["buttons"]
    paused_rows = {r[-1]: "已暂停" in r for r in sw["rows"]}
    assert paused_rows[DY_URL] and paused_rows[TT_URL] and not paused_rows[XHS_URL], paused_rows
    # the update batch: paused ones out (TikTok / Threads / the login-paused 抖音 stays paused); the migrated links
    # stay works pages (X 精选 -> the account as before; the former 动态 page now updates its videos)
    (upd,) = runs(res, "update")
    by = by_url(upd["tasks"])
    assert set(by) == {B_URL, C_URL, A_URL, XH_URL, XM_URL, D_URL, XN_TAB, XHS_URL}, sorted(by)
    assert (by[C_URL]["status"], by[C_URL]["ok"]) == (DONE, 0) and RESTING in by[C_URL]["log"], by[C_URL]
    assert (by[D_URL]["status"], by[D_URL]["ok"]) == (DONE, 0), by[D_URL]
    assert (by[A_URL]["status"], by[A_URL]["ok"]) == (DONE, 1), by[A_URL]
    assert by[B_URL]["status"] == DONE and by[B_URL]["ok"] == 1 and "yt-dlp 内部错误" in by[B_URL]["message"]
    assert (by[XH_URL]["status"], by[XH_URL]["ok"]) == (DONE, 1) and (by[XM_URL]["status"], by[XM_URL]["ok"]) == \
        (DONE, 0)
    assert (by[XN_TAB]["status"], by[XN_TAB]["ok"]) == (DONE, 2), "v0.12: an X 文章 tab is the whole account"
    # ... no 图文: no 图文 request, none of the older ones v0.13 left for later
    assert len(requests_of(wd.opus_log)) == rb.reqs
    # ... the 小红书 gate v0.13 keeps waiting is unknown to v0.12: its subscription is queued with the login
    assert by[XHS_URL]["status"] == QUEUED and by[XHS_URL]["login"]
    assert any(rb.new_a["bvid"] in n for n in video_files(up_a)) and any(rb.new_b[0]["bvid"] in n
                                                                      for n in video_files(up_b))
    assert len(video_files(up_a)) == 6 and len(video_files(up_b)) == 4 and (up_b / INCOMPLETE_FILE).is_file()
    assert not any(d.gone_video in n for n in media(up_a)) and len(files(out / "x" / XH)) == 3
    # 已下载内容 lists the 图文 as plain picture posts (pictures + the live part, the 文案 as the post's text) - and
    # deletes one to the recycle bin like any post; 重建索引 and 已删除的作品 work; 清理 offers none of v0.13's files
    opus_a = wd.site.data["bilibili"]["opus"][MID_A]
    post = next(p for p in loaded["posts"] if p["work_id"] == rb.gone_opus)
    s0 = stem(opus_a[0])
    assert {f"{s0}_1.jpg", f"{s0}_2.jpg", f"{s0}_2_live.mp4"} <= set(post["files"]), post["files"]
    assert opus_a[0]["text"] in (post["caption"] or ""), post
    (gone_run,) = runs(res, "delete")
    assert gone_run["started"] and gone_run["done"], gone_run
    assert not any(n.startswith(s0) for n in media(up_a)), "the 图文's pictures, live part and 文案 went"
    (rbd,) = runs(res, "rebuild")
    assert rbd["done"] and "扫描失败" not in rbd["hint"], rbd
    (lib_rows,) = runs(res, "library")
    shown = {r["work_id"] for r in lib_rows["rows"]}
    assert opus_a[1]["id"] in shown and rb.gone_opus not in shown
    (dele,) = runs(res, "deleted")
    gone = [n for r in dele["records"] for n in r["names"]]
    assert all(any(i in n for n in gone) for i in (d.gone_video, d.gone_tweet, rb.gone_opus)), dele
    keep_names = {Path(p).name for p in o.files} | {"userdata", bili_opus.LEDGER_FILE}
    assert not [p for p in res["cleanup"] if Path(p).name in keep_names or "userdata" in Path(p).parts], res["cleanup"]
    # ★ / 标签 / 新 / 下载时间 kept through v0.12's update, delete and 重建索引; v0.12's new posts are 「新」
    now = posts_of(after)
    kept = {k: v for k, v in o.lib.items() if k != rb.gone_opus}
    assert {k: v for k, v in now.items() if k in kept} == kept and rb.gone_opus not in now
    assert sorted(set(now) - set(o.lib)) == sorted([rb.new_a["bvid"], rb.new_b[0]["bvid"], rb.new_tweet["id"]]
                                                   + [t["id"] for t in rb.tweets_n])
    assert all(now[k][3] for k in set(now) - set(o.lib))
    # subscriptions.json as v0.12 saved it: the login-paused 抖音 subscription stays paused, its record is gone; the
    # X 文章 subscription v0.12 added keeps its tab link and v0.12's key version
    saved = saved_subs()
    assert list(saved) == [B_URL, C_URL, A_URL, XH_URL, XM_URL, TT_URL, TH_URL, D_URL, DY_URL, XHS_URL, XN_TAB]
    assert saved[DY_URL]["paused"] and "login_paused" not in saved[DY_URL]
    assert {u: s["key_version"] for u, s in saved.items()} == dict(dict.fromkeys(saved, SUBS.KEY_VERSION),
                                                                   **{XN_TAB: 1})
    # v0.13's own files (ledgers, quota, snapshots, the waiting gate): byte for byte
    assert snapshot_bytes(o.files) == o.files
    # tasks.json as v0.12 rewrote it: v0.13's counters of side files are not kept
    assert not any("side_ok" in t or "settled_ok" in t for t in json.loads(tasks_file().read_text("utf-8")))


def test_u2_rollback_to_v012_keeps_everything_and_loses_only_v013s_extras(world, v012, child_env, caplog, og_tmp):
    d = v012_data(world, v012, child_env)
    check_v012_data(world, d)
    w, u = upgrade(world, d, caplog)
    check_upgrade(world, w, d, u)
    o = v013_only(world, w, og_tmp)
    rb = rollback(world, v012, child_env)
    check_rollback(world, d, o, rb)


# ====================================================================== U3: v0.13 again
def test_u3_back_to_v013_downloads_nothing_twice_and_takes_over_what_v012_wrote(world, v012, child_env, caplog,
                                                                                  og_tmp):
    d = v012_data(world, v012, child_env)
    w, u = upgrade(world, d, caplog)
    check_upgrade(world, w, d, u)
    o = v013_only(world, w, og_tmp)
    rb = rollback(world, v012, child_env)
    check_rollback(world, d, o, rb)
    out, site = world.out, world.site
    up_a, up_b = out / "bilibili" / UP_A, out / "bilibili" / UP_B
    v012_after = posts_of(rb.res["states"][-1])
    # A posted 25 图文 during the rollback (more than one list page; new ones never wait for the quota); yt-dlp works
    # again
    new_opus = SITES.opus_posts("ua", N_NEW, start=N_OPUS_A, pics=2, live=1)
    site.data["bilibili"]["opus"][MID_A] = new_opus + site.data["bilibili"]["opus"][MID_A]
    site.data["bilibili"]["crash"] = {}
    site.save()
    subs_before = saved_subs()
    w, lines = start_v013(world, caplog)
    # no second migration: the links v0.12 kept are works pages already; only the X 文章 subscription v0.12 added
    # (its key version 1) takes its account's link now, once
    assert lines == [f"订阅「{XN}」的链接已改为作品页 {XN_URL}（原链接 {XN_TAB}）"], lines
    assert [s.url for s in w.subs.items] == [B_URL, C_URL, A_URL, XH_URL, XM_URL, TT_URL, TH_URL, D_URL, DY_URL,
                                             XHS_URL, XN_URL]
    subs_after = saved_subs()
    assert {u: s for u, s in subs_after.items() if u != XN_URL} == {u: s for u, s in subs_before.items()
                                                                   if u != XN_TAB}
    assert dict(subs_after[XN_URL], url=XN_TAB, key_version=1) == subs_before[XN_TAB]
    assert [s.key_version for s in w.subs.items] == [SUBS.KEY_VERSION] * 11
    # everything v0.12 left is in the index as it left it: ★ / 标签 / 新 / 下载时间 and its new posts
    assert lib_state(w.library) == v012_after
    # the task the 小红书 gate paused, still paused with its note; the one v0.12 queued with the login (it cannot
    # start here: limit 0; whether the gate holds it: the next test); the user lets the queue go on
    restored = {t.spec.url: t for t in w.sched.tasks.values() if t.unfinished}
    assert sorted(restored) == sorted([XHS_PASTED, XHS_URL]) and all(t.spec.cookies for t in restored.values())
    assert (restored[XHS_PASTED].status, restored[XHS_PASTED].message) == (PAUSED, MS.GATE_TASK_WAIT)
    assert restored[XHS_URL].status in (QUEUED, PAUSED) and w.sched.paused
    w._set_paused(False)
    n_req = len(requests_of(world.opus_log))
    batch = by_url(world.update(list(w.subs.items), timeout=240))
    # the 小红书 gate that waited when v0.12 took over is back (first_login_gate.json and the paused task): its notice
    # with its task(s) (what it does with the update v0.12 queued: the next test)
    assert "xiaohongshu" in w._gates() and restored[XHS_PASTED] in w._gate_tasks("xiaohongshu"), w._gates()
    assert restored[XHS_PASTED].status == PAUSED, restored[XHS_PASTED].message
    assert any(x.startswith(GATE_XHS + "；排队中的 ") for x in w.notices.texts()), w.notices.texts()
    assert set(batch) == {B_URL, C_URL, A_URL, XH_URL, XM_URL, D_URL, XN_URL}
    assert all(t.status == DONE for t in batch.values()), [(t.spec.url, t.message) for t in batch.values()]
    ta, tb = batch[A_URL], batch[B_URL]
    # B: v0.12's cut marker is taken over: one full scan fetches only the video its crash missed
    assert FULL_SCAN in log_text(tb) and tb.ok == 1 and not tb.incomplete and not (up_b / INCOMPLETE_FILE).exists()
    assert any(rb.new_b[1]["bvid"] in n for n in video_files(up_b)) and len(video_files(up_b)) == 5
    # A: no video (v0.12 fetched the new one); its new 图文 - the ledger counts every 图文 fetched before, and the
    # one deleted in v0.12 counts as there: never asked for, never downloaded again
    assert FULL_SCAN not in log_text(ta) and len(video_files(up_a)) == 6
    assert {f"{stem(p)}_{n}" for p in new_opus for n in ("1.jpg", "2.jpg", "2_live.mp4")} <= set(media(up_a))
    assert bili_opus.Ledger(up_a).top == new_opus[0]["id"]
    reqs = requests_of(world.opus_log)[n_req:]
    assert ("detail", rb.gone_opus) not in reqs and not any(rb.gone_opus in n for n in media(up_a))
    assert len(deleted_window(w)) == 3, "已删除的作品: v0.12's record of the 图文 too"
    # X: the tweet v0.12 fetched is not fetched again, the deleted one stays away; the account v0.12 subscribed by
    # its 文章 tab is its works page now and has everything
    assert (batch[XH_URL].ok, batch[XM_URL].ok, batch[XN_URL].ok) == (0, 0, 0) and len(files(out / "x" / XH)) == 3
    # C: still resting after v0.12's update too; nothing new.  D: still 「仅视频」, still no 图文
    assert batch[C_URL].ok == 0 and RESTING in log_text(batch[C_URL]) and FULL_SCAN not in log_text(batch[C_URL])
    check_videos_only(world, batch[D_URL])
    now = lib_state(w.library)
    if quota()["day"] == today():          # the quota file v0.12 left alone still counts today's older 图文
        assert [r[1] for r in reqs if r[0] == "detail"] == [p["id"] for p in new_opus], reqs
        assert [r for r in reqs if r[:2] == ("feed", MID_A)] == [("feed", MID_A, "-"),
                                                                ("feed", MID_A, new_opus[19]["id"])], reqs
        assert quota()["used"] == DAY and DAY_USED + LATER + "以后接着补" in log_text(ta)
        assert ta.ok == 3 * N_NEW and len(opus_files(up_a)) == 3 * (DAY_A - 1 + N_NEW)
        assert len(opus_files(up_b)) == CAP
        assert sorted(set(now) - set(v012_after)) == sorted([rb.new_b[1]["bvid"]] + [p["id"] for p in new_opus])
    # ★ / 标签 / 新 of everything before are intact; the new video and 图文 are 「新」
    assert {k: v for k, v in now.items() if k in v012_after} == v012_after
    added = set(now) - set(v012_after)
    assert {rb.new_b[1]["bvid"]} | {p["id"] for p in new_opus} <= added and all(now[k][3] for k in added)
    # lost in the rollback: the 抖音 subscription stays paused, but nothing marks it as paused by the gate now
    dy = w.subs.find(DY_URL)
    assert dy.paused and not dy.login_paused
    sd = w._open_subscriptions()
    try:
        assert not sd.btn_restore_login.isVisible()
    finally:
        sd.close()
    snaps = {p: b for p, b in o.files.items() if Path(p).name.startswith("userdata-")}
    assert snaps and snapshot_bytes(snaps) == snaps, "the daily snapshots v0.12 left alone are v0.13's again"


@pytest.mark.parametrize("first", ["tick", "continue"])
def test_u3_the_login_gate_that_comes_back_holds_the_update_v012_queued_meanwhile(world, v012, child_env, caplog,
                                                                                    og_tmp, monkeypatch, first):
    """A 小红书 gate waits for the choice (first_login_gate.json) when the user goes back to v0.12: v0.12 knows no gate
    and its automatic update queues the 小红书 subscription with the new login (a limit of 0 keeps it queued: no
    小红书 site here).  Back in v0.13 the gate comes back with its notice - and must hold that automatic update too:
    before 「照常更新」 / 「先暂停这些订阅」 it does not start with the 小号, as no automatic update of the platform
    does while the gate waits - whether the window's first minute tick (``first`` "tick") or the user's 「继续队列」
    ("continue") comes first.  (Worker starts are only recorded here.)"""
    w, _ = start_v013(world, caplog)
    w.subs.add(XHS_URL)
    f = og_tmp / "xhs_cookies.txt"
    f.write_text(XHS_COOKIES, "utf-8")
    dlg = ld.ManualLoginDialog("xiaohongshu", w)
    try:
        dlg.apply_cookie_file(str(f))
    finally:
        dlg.deleteLater()
    assert w.notices.current == GATE_XHS and (app_dir() / GATE_FILE).is_file(), w.notices.current
    world.stop()
    res = run_v012(world, v012, child_env, [{"op": "update", "all": True, "leave": [XHS_URL]}, {"op": "state"}],
                   "v012_gate", limits=dict(Settings().limits, xiaohongshu=0))
    (upd,) = runs(res, "update")
    assert [(t["url"], t["status"], t["login"]) for t in upd["tasks"]] == [(XHS_URL, QUEUED, True)]
    # v0.13 again: the window's first minute tick and the user's 「继续队列」 (小红书 has free slots now)
    started: list = []
    monkeypatch.setattr(S.Scheduler, "_run", lambda self, st: started.append(st.id))
    w, _ = start_v013(world, caplog)
    (t,) = [x for x in w.sched.tasks.values() if x.unfinished]
    assert (t.spec.url, bool(t.spec.cookies), t.priority) == (XHS_URL, True, S.PRIORITY_AUTO)
    # (queued until the gate is re-armed, or held at once; at a visible start the queue waits for 「继续队列」)
    assert t.status in (QUEUED, PAUSED) and w.sched.paused
    w.s.limits = dict(w.s.limits, xiaohongshu=2)
    for step in ((w._auto_update_tick, lambda: w._set_paused(False)) if first == "tick" else
                 (lambda: w._set_paused(False), w._auto_update_tick)):
        step()
        assert not pump(lambda: t.id in started, 2.0), \
            f"the 小红书 update v0.12 queued started with the 小号 before the choice ({t.status}: {t.message})"
    assert "xiaohongshu" in w._gates() and any(x.startswith(GATE_XHS) for x in w.notices.texts()), w.notices.texts()
    if w.notices._timer.isActive():                     # (a short notice on top runs out: the gate's is back)
        w.notices._timer.stop()
        w.notices._expire()
    assert w.notices.action_labels == GATE_BUTTONS, (w.notices.current, w.notices.action_labels)
    assert w.notices.trigger_action(1)                  # 「照常更新」: now it goes
    assert pump(lambda: t.id in started, 5.0), (t.status, t.message)
