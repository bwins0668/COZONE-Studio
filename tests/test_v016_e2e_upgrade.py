"""v0.16 end to end, U1-U3: real v0.15.0 data -> v0.16 -> back to v0.15.0 -> v0.16 again, offline, on one %APPDATA% and
one download directory - one user's story, run once per module (``flow``) and checked by the tests below.

v0.15.0's own code (the release commit 6c76890 from git, tests/test_v016_e2e_upgrade_v015.py: its MainWindow
offscreen, its scheduler, its bulk queue and its workers in a child process) and v0.16 (this process: an offscreen
MainWindow on the settings.json as it is -> the real Scheduler and BulkDispatcher -> the real ``--worker`` children ->
``run_worker`` -> the engines -> markers / the library) take turns.  Only the outside world is fake: Instagram's
anonymous web API (the real Instagram engine reads it, ``D._instagram``), B站 / X (tests/test_v012_e2e_sites.py), the
Recycle Bin, and the wall clock of scheduler_state.json once ("an hour later").

* U1 v0.15 makes the data: settings (its own limits / proxy rows / 检查更新 off), Instagram subscriptions and a B站 one,
  Instagram profiles that end 完成 / 不完整 (a field_exception mid-grid, and a 429 wall that cools Instagram down for
  two minutes) / 失败 (no such account), one queued behind the cooldown and one paused, three bulk batches over
  Instagram / B站 / X (one finished, one running at the exit, one paused with 120 rows), the library.  v0.16 starts on
  it: no load_errors note, every task / subscription / batch / library entry as v0.15 left it, the new settings keys at
  their defaults (auto_update_kernel = the old 检查更新), the bulk schema upgraded on the bulk thread, the running batch
  held with the persistent 「继续批量下载」 notice, the cooldown taken over; then the user follows the one-time
  「我使用的平台」 hint into 设置 (the split engine-update switch on, 我使用的平台 by hand, Instagram 节奏 off).
* U2 v0.16 adds what only it knows (a platform pause of X, an error_reason, bulk rows removed from the main list and
  held, a platform held by the breaker, daily start counts, batches held at a start, the theme folder,
  subscriptions.json.bak, its settings keys); v0.15 runs on it: start, the task list, the 订阅 window, an update batch,
  批量管理 (page, 恢复批次 of a batch with held rows, 恢复批次 + 暂停批次 of another), 维护, a pasted link - and what
  v0.15 does with every v0.16 thing is pinned (the docs' 「回退到 v0.15 时」).
* U3 v0.16 again: nothing downloaded twice, what v0.15 wrote meanwhile taken over, the v0.16 settings v0.15 dropped back
  at their defaults, and the bulk holds v0.15 ignored as they are now.

Skipped when git or the v0.15.0 commit is not available here.  Set OG_UPG_DUMP to a file to get what each phase saw.
"""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

import test_v012_e2e_sites as SITES
import test_v016_e2e_upgrade_v015 as D
from cozone import __version__
from cozone.core import bulk_queue as BQ
from cozone.core import scheduler as S
from cozone.core import settings as SET
from cozone.core import task_display as TD
from cozone.core.scheduler import DONE, FAILED, NEED_LOGIN, PAUSED, QUEUED
from cozone.core.settings import Settings, app_dir, scheduler_state_file, subscriptions_file, tasks_file
from cozone.engines import accounts
from cozone.engines.common import INCOMPLETE_FILE
from cozone.gui import main_window as mw
from cozone.gui import mw_input
from cozone.gui import mw_safety as MS
from cozone.gui import settings_dialog as SD
from cozone.gui import theme
from cozone.gui.main_window import MainWindow
from test_v012_e2e_folders import lib_state, pump
from tests import qt_helpers
from tests.test_v016_pins import V016_KEYS
from tests.tools.v019_settings_rules import legacy_document
from tests.tools.studio70_legacy_platforms import ROWS as LATER_PLATFORMS, legacy_table_defaults

qt_helpers.silence_message_boxes(mw, mw_input, SD)

# ---- Instagram (the fake: D.IGSite)
A_USER, B_USER, CUT_USER, GONE_USER = "og_alpha", "og_beta", "og_cut", "og_gone"
WAIT_USER, PAUSE_USER, REFUSED_USER, NEW_USER = "og_wait", "og_pause", "og_refused", "og_new"
B_WALL = 4                                          # og_beta's grid answers 429 from its 5th post on (v0.15)


def ig(user: str) -> str:
    return f"https://www.instagram.com/{user}/"


# ---- B站 / X (tests/test_v012_e2e_sites.py)
MID_SUB, UP_SUB = "61600001", "升级订阅UP"
MID_BULK, UP_BULK = "61600002", "批量视频UP"
X_C, X_A, X_D, X_P, X_E1, X_E2 = "og_xc", "og_xa", "og_xd", "og_xp", "og_xe1", "og_xe2"


def xp(user: str) -> str:
    return f"https://x.com/{user}"


def bv(vid: dict) -> str:
    return f"https://www.bilibili.com/video/{vid['bvid']}"


# ---- the v0.15 settings: its own limits / proxy rows / 检查更新 off (and what the e2e windows need: the download
# directory, no automatic retry, update or probe, no request interval)
V015_LIMITS = {"bilibili": 2, "x": 1, "weibo": 2}
V015_PROXY = {"weibo": "direct", "instagram": "custom"}
V015_PROXY_URL = "http://127.0.0.1:7890"
SUB_BILI = f"https://space.bilibili.com/{MID_SUB}"
FAST_BULK = {"instagram": {"gap_s": [0, 0.2], "daily_cap": 300}, "youtube": {"gap_s": [10, 20], "daily_cap": 0},
             "*": {"gap_s": [0, 0.2], "daily_cap": 0}}
BATCH_A, BATCH_B, BATCH_C, BATCH_D, BATCH_E = "批量A", "批量B", "批量C", "批量D", "批量E"
# ---- texts
HELD_NOTICE = "上次没下完的批量任务已暂停：还有 {n} 条待处理。"
GONE_TEXT = f"找不到 Instagram 用户 @{GONE_USER}（账号不存在或已改名）"
FULL_SCAN = "上次扫描未完整（被限流或接口中断），本次忽略「只补新内容」做一次完整扫描"
DELETED_BULK_TEXT = "已从列表移除 1 个任务（文件保留）；1 个批量导入的任务回到批量管理里暂停"
V015_AUTO_TIP = "自动订阅更新任务：排在手动添加的任务之后开始（右键「置顶」可提前）"       # (v0.15's 状态 tooltip)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


# ====================================================================== helpers
def tree(folder: Path) -> dict:
    """{relative path: size} of the media below ``folder`` (no bookkeeping files)."""
    if not folder.is_dir():
        return {}
    return {p.relative_to(folder).as_posix(): p.stat().st_size for p in sorted(folder.rglob("*"))
            if p.is_file() and not p.name.startswith(".")}


def saved_settings() -> dict:
    return json.loads((app_dir() / "settings.json").read_text("utf-8"))


def saved_tasks() -> list:
    return json.loads(tasks_file().read_text("utf-8"))


def runs(res: dict, op: str) -> list[dict]:
    return [r for r in res["runs"] if r["op"] == op]


def posts_of(state: dict) -> dict:
    """A v0.15 state dump -> work id -> (folder name, ★, 标签, 新, 下载时间), like ``lib_state``."""
    return {p["work_id"]: (Path(p["folder"]).name, p["favorite"], tuple(p["tags"]), p["is_new"], p["added_at"])
            for p in state["posts"]}


def task_of(w, url: str):
    found = [t for t in w.sched.tasks.values() if t.spec.url == url]
    assert found, (url, [t.spec.url for t in w.sched.tasks.values()])
    return found[-1]


def batches(store) -> dict:
    """name -> (status, counts without empty ones) of every batch."""
    return {b["name"]: (b["status"], {k: v for k, v in store.counts(b["id"]).items() if v})
            for b in store.list_batches(100)}


def db_rows(path: Path, sql: str, args=()) -> list:
    conn = sqlite3.connect(str(path))
    try:
        return [tuple(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


def subs_of(w) -> list:
    return [dict(dataclasses.asdict(s), key=s.key) for s in w.subs.items]


def history(w) -> list[str]:
    return [ln.split("  ", 1)[-1] for ln in w.notices.history_lines()]


def hint_told(w) -> bool:
    """The one-time 「我使用的平台」 hint was shown (it may be covered by a later notice at once)."""
    return any(n.startswith(MS.MY_PLATFORMS_HINT[:12]) for n in history(w))


def cells(w) -> dict:
    """url -> the 状态 / 信息 cells of every row of the task list, as shown."""
    m = w.model
    return {m.rows[r].spec.url: (m.data(m.index(r, 3)), m.data(m.index(r, 6))) for r in range(m.rowCount())}


def edit_settings(w, mp, tab: str, edit) -> None:
    """设置 on one page: ``edit(dialog)``, then 保存 (the window's own ``_open_settings_tab``)."""
    def exec_(dlg):
        edit(dlg)
        dlg._save()
        return dlg.result()
    mp.setattr(SD.SettingsDialog, "exec", exec_)
    try:
        w._open_settings_tab(tab)
    finally:
        mp.setattr(SD.SettingsDialog, "exec", _no_exec)


def _no_exec(dlg):
    raise AssertionError("设置 opened without a test's edit")


# ====================================================================== the flow
class Flow:
    """One user's %APPDATA% and download directory through every phase (run once, in order, on first use)."""

    ORDER = ("v015_make", "u1", "v016_only", "v015_back", "u3")

    def __init__(self, root: Path, mp: pytest.MonkeyPatch, v015: Path):
        self.root, self.mp, self.v015 = root, mp, v015
        self.appdata = root / "appdata"
        self.appdata.mkdir()
        mp.setenv("APPDATA", str(self.appdata))
        # Old v0.15 children below write %APPDATA%\OmniGrab: keep the current code on that
        # same sandbox profile for the roundtrip (the real profile split + one-shot
        # migration are covered by test_legacy_data_migration.py).
        from cozone.core import legacy_names
        mp.setattr(legacy_names, "profile_directory", legacy_names.legacy_profile_directory)
        mp.setenv("OG_E2E_LEGACY_PROFILE", "1")
        mp.setenv("OG_TEST_HOME", str(self.appdata))
        assert Path(SET.app_dir()).resolve().is_relative_to(self.appdata.resolve()), SET.app_dir()
        self.out = root / "dl"
        self.out.mkdir()
        self.site = SITES.Site(root / "site.json")
        self.ig = D.IGSite(root / "ig.json", root / "ig_media")
        self.netlog = root / "net.txt"
        mp.setenv(SITES.SITE_ENV, str(self.site.path))
        mp.setenv(SITES.NETLOG_ENV, str(self.netlog))
        mp.setenv(D.IG_ENV, str(self.ig.path))
        mp.setattr(S, "worker_command", lambda: (D.worker_command(SITES.ROOT), None))
        mp.setattr(S, "net_reachable", lambda target: True)
        mp.setattr(SD.SettingsDialog, "exec", _no_exec)
        from cozone.core import autostart

        mp.setattr(autostart, "set_enabled", lambda on: True)
        self.w: MainWindow | None = None
        self.balloons: list = []
        self.done: list[str] = []
        self.failed: BaseException | None = None
        self.o: dict = {}                                  # what each phase saw

    def ensure(self, phase: str) -> None:
        for name in self.ORDER[:self.ORDER.index(phase) + 1]:
            if name in self.done:
                continue
            if self.failed is not None:
                raise RuntimeError(f"an earlier phase failed: {self.failed!r}") from self.failed
            began = time.monotonic()
            try:
                getattr(self, "phase_" + name)()
                self.o.setdefault("seconds", {})[name] = round(time.monotonic() - began, 1)
            except BaseException as e:
                self.failed = e
                self.stop()
                raise
            self.done.append(name)

    def close(self) -> None:
        self.stop()

    # ---------------------------------------------------------------- the v0.16 window
    def _scope_legacy_task_producer(self, window):
        # This Flow's current-side app stands for v016, before the optional v0.21 history existed.
        # Keep the original reader and all old assertions; capture the actual current snapshot before
        # projecting only the strictly validated extension out of this historical producer's data.
        from tests.tools.v021_legacy_task_producer import install_legacy_task_snapshot

        self._v021_producer_epoch = getattr(self, '_v021_producer_epoch', 0) + 1
        base = Path(os.environ.get('OG_V020_E2E_EVIDENCE_DIR', str(self.root))) / 'v016-task-producer'
        base.mkdir(parents=True, exist_ok=True)
        install_legacy_task_snapshot(window.sched, base / f'{self._v021_producer_epoch:03d}')

    def start(self) -> MainWindow:
        """v0.16 as the app starts it (a visible start): MainWindow on settings.json exactly as it is."""
        accounts._reset_for_tests()
        w = MainWindow(Settings.load())
        w._health_timer.stop()                        # (the daily platform probe would ask the real sites)
        self.mp.setattr(w, "_tray_message", lambda title, text, force=False: self.balloons.append((title, text)))
        self.mp.setattr(w, "_confirm", lambda *a, **k: True)        # (Delete's question: 移除)
        if w._indexer is not None:
            w._indexer.retry_after = 0.01
        self.w = w
        self._scope_legacy_task_producer(w)
        return w

    def stop(self) -> None:
        w, self.w = self.w, None
        if w is None:
            return
        for name in ("_subs_dlg", "_lib_dlg", "_bulk_dialog"):
            dlg = getattr(w, name, None)
            if dlg is not None:
                dlg.close()
        QApplication.processEvents()
        w.hide()
        w._shutdown()                                 # the app's own exit: bulk queue, scheduler, tasks.json, waits
        for t in (w._save_timer, w._status_timer):
            t.stop()
        if w.library is not None:
            w.library.close()

    def wait(self, tasks, timeout: float = 90.0, batch: bool = False) -> None:
        w = self.w
        ids = {t.id for t in tasks}

        def settled() -> bool:
            return all(not t.unfinished for t in tasks) and (not batch or (
                ids <= w._sub_done and not any(b.ids & ids for b in w._batch_list())))
        assert pump(settled, timeout), [(t.spec.url, t.status, t.message) for t in tasks]
        self.settle_index()

    def settle_index(self, timeout: float = 20.0) -> None:
        idx = self.w._indexer
        if idx is None:
            return
        stable, last = [0], [-1]

        def quiet() -> bool:
            cur = idx.processed + idx.errors
            stable[0] = stable[0] + 1 if (idx.idle() and cur == last[0]) else 0
            last[0] = cur
            return stable[0] >= 10
        assert pump(quiet, timeout), (idx.processed, idx.errors)

    def update(self, subs, timeout: float = 120.0) -> dict:
        """The automatic update of ``subs`` (the timer / tray path): every task it queued settled, by link."""
        w = self.w
        before = set(w.sched.tasks)
        w.update_subscriptions(list(subs), auto=True)
        tasks = [t for i, t in list(w.sched.tasks.items()) if i not in before]
        assert tasks, w.notices.current
        self.wait(tasks, timeout, batch=True)
        return {t.spec.url: t for t in tasks}

    def paste(self, urls, settle: bool = True) -> list:
        w = self.w
        before = set(w.sched.tasks)
        w.input.setPlainText("\n".join(urls))
        w._add_tasks()
        tasks = [t for i, t in list(w.sched.tasks.items()) if i not in before]
        if settle:
            self.wait(tasks)
        return tasks

    def bulk_import(self, name: str, lines: list) -> str:
        """Receive the exact fixture paused, then explicitly Continue through the real batch UI."""
        w = self.w
        dlg = w._open_bulk()
        assert dlg is not None
        before = {b['id'] for b in w._bulk_store.list_batches(100)}
        receipts = []
        received = receipts.append
        dlg.receipt_ready.connect(received)
        try:
            assert dlg.import_text("\n".join(lines), name)
            assert pump(lambda: dlg._import_worker is None and bool(receipts), 60), dlg.progress_label.text()
            new = [b for b in w._bulk_store.list_batches(100) if b['id'] not in before]
            assert len(new) == 1 and new[0]['name'] == name, new
            batch, = new
            bid = batch['id']
            assert len(receipts) == 1 and receipts[0]['receipt_id'] == bid
            receipt = receipts[0]
            assert (receipt['state'], receipt['detail_state'], receipt['batch_state']) == ('complete', 'complete', 'paused')
            assert receipt['start_requested'] is False
            assert (receipt['accepted'], receipt['duplicates'], receipt['rejected'], receipt['invalid_records']) == (len(lines), 0, 0, 0)
            assert (batch['status'], batch['accepted'], batch['pending'], batch['claimed']) == ('paused', len(lines), len(lines), 0)
            assert not w._bulk_dispatcher.task_ids_for_batches((bid,))
            deadline = time.monotonic() + 30  # preserve the existing post-import readiness budget
            dlg.select_batch(bid)
            assert dlg.wait_idle(max(0, deadline - time.monotonic())) and dlg.resume_btn.isEnabled()
            dlg.resume_btn.click()
            assert pump(lambda: getattr(w, '_bulk_approval_worker', None) is None
                        and w._bulk_store.batch_status(bid) in ("ready", "complete"),
                        max(0, deadline - time.monotonic())), w._bulk_store.batch_status(bid)
            return bid
        finally:
            dlg.receipt_ready.disconnect(received)

    def run_v015(self, steps: list, tag: str, settings: dict | None = None) -> dict:
        env = dict(os.environ, APPDATA=str(self.appdata), OG_TEST_HOME=str(self.appdata))
        res = D.run_v015(self.v015, env, {"settings": settings, "steps": steps}, self.root / tag)
        assert not res["error"], res["error"]
        assert res["version"] == "0.15.0" and res["registry"] == []
        return res

    # ---------------------------------------------------------------- U1: v0.15 makes the data
    def phase_v015_make(self) -> None:
        site, o = self.site, {}
        o["alpha"] = self.ig.user(A_USER, 5, "OGA")
        o["beta"] = self.ig.user(B_USER, 8, "OGB", wall=B_WALL)
        o["cut"] = self.ig.user(CUT_USER, 6, "OGK", page=3, cut=3)
        self.ig.user(GONE_USER, 0, "OGG", missing=True)
        o["wait"] = self.ig.user(WAIT_USER, 3, "OGW")
        o["pause"] = self.ig.user(PAUSE_USER, 2, "OGP")
        o["refused"] = self.ig.user(REFUSED_USER, 3, "OGR", refuse=True)
        o["new"] = self.ig.user(NEW_USER, 3, "OGN")
        o["sub_vids"] = site.bili_up(MID_SUB, UP_SUB, SITES.videos("s16", 3))["videos"]
        o["bulk_vids"] = site.bili_up(MID_BULK, UP_BULK, SITES.videos("k16", 8))["videos"]
        for k, user in enumerate((X_C, X_A, X_D, X_P, X_E1, X_E2)):
            site.x_user(user, f"升级X{k}", SITES.tweets(2, start=10 * k))
        vids = o["bulk_vids"]
        # the bulk batches: C finishes, A is running at the exit (one B站 video held by the fake, its Instagram posts
        # behind the cooldown), B (120 rows) is paused by the user before anything of it starts
        o["c_lines"] = self.ig.posts(["OGC0000"]) + [bv(vids[0]), xp(X_C)]
        o["a_ig"] = self.ig.posts(["OGX0000", "OGX0001"])
        o["a_lines"] = o["a_ig"] + [bv(vids[1]), bv(vids[2]), xp(X_A)]
        o["hold_a"] = str(self.root / "release_a")
        site.data["hold"] = {vids[1]["bvid"]: o["hold_a"]}
        site.save()
        o["b_lines"] = ([f"https://www.instagram.com/p/OGQ{i:04d}/" for i in range(60)]
                        + [f"https://www.bilibili.com/video/BV1Qq{i:06d}" for i in range(60)])
        settings = {"out_dir": str(self.out), "restore_tasks": True, "check_updates": False, "auto_retry": 0,
                    "sub_auto_hours": 0, "min_free_gb": 0.0, "captions": False,
                    "limits": dict(Settings().limits, **V015_LIMITS),
                    "proxy_policy": dict(Settings().proxy_policy, **V015_PROXY),
                    "proxy_custom": dict(Settings().proxy_custom, instagram=V015_PROXY_URL),
                    "sleep": {p: 0.0 for p in Settings().sleep}}
        # The v015 producer predates these platforms. The candidate must add
        # their independently declared defaults, rather than inheriting fake
        # zero pacing for platforms the historical fixture never owned.
        for field in ("limits", "proxy_policy", "proxy_custom", "sleep"):
            settings[field] = {key: value for key, value in settings[field].items() if key not in LATER_PLATFORMS}
        o["settings"] = json.loads(json.dumps(settings))
        steps = [{"op": "add", "url": u} for u in (ig(A_USER), ig(B_USER), SUB_BILI)]
        steps += [{"op": "bulk_import", "name": BATCH_C, "lines": o["c_lines"]},
                  {"op": "bulk_wait", "name": BATCH_C, "counts": {"done": 3}, "no_claims": True},
                  {"op": "paste", "urls": [ig(GONE_USER)]},
                  {"op": "paste", "urls": [ig(CUT_USER)]},
                  {"op": "update", "all": True},                    # og_beta's wall: Instagram cools down
                  {"op": "bulk_import", "name": BATCH_A, "lines": o["a_lines"]},
                  {"op": "until_file", "path": o["hold_a"] + ".waiting"},
                  {"op": "bulk_wait", "name": BATCH_A, "counts": {"done": 2}},
                  {"op": "paste", "urls": [ig(WAIT_USER)], "settle": False},
                  {"op": "paste", "urls": [ig(PAUSE_USER)], "settle": False},
                  {"op": "pause", "urls": [ig(PAUSE_USER)], "settle": False},
                  {"op": "queue", "paused": True},
                  {"op": "bulk_import", "name": BATCH_B, "lines": o["b_lines"]},
                  {"op": "bulk_action", "name": BATCH_B, "action": "pause"},
                  {"op": "bulk_wait", "name": BATCH_B, "no_claims": True},
                  {"op": "queue", "paused": False},
                  {"op": "tasks_view"},
                  {"op": "state"}]
        o["res"] = self.run_v015(steps, "v015_make", settings)
        o["exit_at"] = time.time()
        o["state"] = o["res"]["states"][-1]
        o["waits"] = json.loads(scheduler_state_file().read_text("utf-8"))
        o["tasks_json"] = saved_tasks()
        o["settings_json"] = saved_settings()
        o["schema_before"] = BQ.BulkQueue(app_dir() / "bulk_queue.db").schema_v016()
        o["files"] = tree(self.out)
        o["fetched"] = self.ig.fetched()
        self.o["v015"] = o

    # ---------------------------------------------------------------- U1: v0.16 takes over
    def phase_u1(self) -> None:
        mp, u = self.mp, {}
        loaded = Settings.load()
        u["load_errors"] = list(loaded.load_errors)
        u["settings"] = loaded
        u["subs_json_before"] = subscriptions_file().read_bytes()
        threads: list = []
        real_schema = BQ.BulkQueue.ensure_v016_schema

        def ensure(store):                                  # (a spy: which thread upgrades the database)
            threads.append(threading.current_thread().name)
            return real_schema(store)
        mp.setattr(BQ.BulkQueue, "ensure_v016_schema", ensure)
        # (the one-time hint waits while the bar shows another notice: 10 tries a minute apart, compressed here)
        mp.setattr(MS, "HINT_RETRY_MS", 100)
        w = self.start()
        u["gui_thread"] = threading.current_thread().name
        store = w._bulk_store
        u["cooldown_at_start"] = dict(w.sched.cooldown_until)
        u["paused_at_start"] = bool(w.sched.paused)
        assert pump(lambda: all(store.schema_v016().values()), 30), store.schema_v016()
        u["schema_threads"] = list(threads)
        mp.setattr(BQ.BulkQueue, "ensure_v016_schema", real_schema)
        u["hint_shown"] = pump(lambda: hint_told(w), 20)
        u["hint_actions"] = w.notices.action_labels
        u["waits_rewritten"] = json.loads(scheduler_state_file().read_text("utf-8"))
        u["notices"] = history(w)
        u["held"] = dict(w._bulk_held)
        u["batches"] = batches(store)
        u["startup_held"] = store.startup_held()
        u["tasks"] = {t.spec.url: (t.status, t.message, t.priority, bool(t.incomplete), t.ok)
                      for t in w.sched.tasks.values()}
        u["display"] = {t.spec.url: TD.label(t) for t in w.sched.tasks.values()}
        pump(lambda: str(cells(w).get(ig(WAIT_USER), ("", ""))[1]).startswith("冷却至"), 10)   # (the 1 s refresh)
        u["cells"] = cells(w)
        u["subs"] = subs_of(w)
        u["lib"] = lib_state(w.library)
        u["states"] = w.sched.platform_states()
        u["settings_after_start"] = Settings.load()
        u["settings_json_after_start"] = saved_settings()
        # 设置 as v0.16 shows v0.15's settings: the new switches at their defaults
        sd = SD.SettingsDialog(Settings.load(), w)
        try:
            u["dialog"] = {"check_updates": sd.check_updates.isChecked(),
                           "auto_kernel": sd.auto_update_kernel.isChecked(),
                           "my_mode": sd.my_mode.currentData(), "probe": sd.probe_scope.currentData(),
                           "ig_mode": sd.ig_mode.currentData(),
                           "limits": {p: sd._lim[p].value() for p in ("instagram", "x", "bilibili", "weibo")},
                           "proxy": {p: sd._pxw[p][0].currentData() for p in ("instagram", "weibo")}}
        finally:
            sd.deleteLater()
        # the user follows the hint into 设置 → 常规 (its 「去设置」): 自动更新内核 on (检查更新 stays off),
        # 我使用的平台 by hand, Instagram 节奏 off
        seen: dict = {}

        def first_changes(dlg):
            seen["tab"] = dlg.tabs.tabText(dlg.tabs.currentIndex())
            dlg.auto_update_kernel.setChecked(True)
            dlg.my_mode.setCurrentIndex(dlg.my_mode.findData("manual"))
            for p, cb in dlg.my_boxes.items():
                cb.setChecked(p in ("instagram", "bilibili"))
            dlg.ig_mode.setCurrentIndex(dlg.ig_mode.findData("off"))

        def exec_(dlg):
            first_changes(dlg)
            dlg._save()
            return dlg.result()
        mp.setattr(SD.SettingsDialog, "exec", exec_)
        try:
            if w.notices.action_labels == [MS.ACTION_MY_PLATFORMS]:
                w.notices.trigger_action(0)
            else:
                w._open_settings_tab("my_platforms")
        finally:
            mp.setattr(SD.SettingsDialog, "exec", _no_exec)
        u["settings_tab"] = seen.get("tab")
        u["settings_json_after_edit"] = saved_settings()
        self.stop()
        u["waits_at_exit"] = json.loads(scheduler_state_file().read_text("utf-8"))
        u["tasks_json"] = saved_tasks()
        u["subs_json_after"] = subscriptions_file().read_bytes()
        self.o["u1"] = u

    # ---------------------------------------------------------------- U2: v0.16-only state
    def phase_v016_only(self) -> None:
        mp, site, v, o = self.mp, self.site, {}, self.o["v015"]
        # an hour later: v0.15's cooldown has run out (the wall clock of scheduler_state.json, an hour back)
        f = scheduler_state_file()
        waits = json.loads(f.read_text("utf-8"))
        waits["saved"] = float(waits["saved"]) - 3600
        for k in ("cooldown_until", "throttle_raised"):
            waits[k] = {p: float(t) - 3600 for p, t in (waits.get(k) or {}).items()}
        f.write_text(json.dumps(waits), "utf-8")
        # bulk_pacing has no settings page this round: the user's hand-edited value (faster than the defaults)
        data = saved_settings()
        data["bulk_pacing"] = FAST_BULK
        (app_dir() / "settings.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        # the fakes meanwhile: og_alpha posted 2 more, og_beta's wall is gone, 批量A's held video goes on; one video
        # of 批量D is held (it is removed from the main list while it downloads)
        v["alpha_new"] = self.ig.newer(A_USER, 2, "OGAN")
        self.ig.set(B_USER, wall=None)
        Path(o["hold_a"]).write_text("go", "utf-8")
        vids = o["bulk_vids"]
        v["hold_d"] = str(self.root / "release_d")
        site.data["hold"] = {vids[3]["bvid"]: v["hold_d"]}
        site.save()
        w = self.start()
        store = w._bulk_store
        pump(lambda: False, 1.0)
        v["paused_at_start"] = bool(w.sched.paused)
        v["notices_at_start"] = history(w)
        v["held_at_start"] = dict(w._bulk_held)
        # 暂停本平台 X (the platform chip's menu), then 继续队列: og_wait runs, 批量A goes on
        v["pause_x"] = w._pause_platform("x")
        v["pauses"] = w.sched.paused_platforms()
        pump(lambda: "x" in (saved_settings().get("paused_platforms") or {}), 10)      # (saved at once)
        v["pauses_json"] = saved_settings().get("paused_platforms")
        w._set_paused(False)
        wait_t = task_of(w, ig(WAIT_USER))
        self.wait([wait_t])
        v["wait_task"] = (wait_t.status, wait_t.ok, wait_t.message)
        bid_a = next(b["id"] for b in store.list_batches(100) if b["name"] == BATCH_A)
        assert pump(lambda: store.batch_status(bid_a) == "complete", 90), batches(store)
        self.settle_index()
        # the automatic update: og_alpha's 2 new posts, og_beta's full scan (v0.15's cut marker)
        upd = self.update(list(w.subs.items))
        v["update"] = {u_: (t.status, t.ok, t.skip, t.message, TD.label(t)) for u_, t in upd.items()}
        v["beta_log"] = "\n".join(str(m) for _ts, _lv, m in upd[ig(B_USER)].logs)
        # 订阅: 移除选中 (asked first; subscriptions.json.bak written first) and 撤销
        subs_before = subscriptions_file().read_text("utf-8")
        dlg = w._open_subscriptions()
        row = next(r for r in range(dlg.table.rowCount()) for c in range(dlg.table.columnCount())
                   if dlg.table.item(r, c) is not None and dlg.table.item(r, c).text() == SUB_BILI)
        dlg.table.selectRow(row)
        mp.setattr(dlg, "_confirm_remove", lambda subs: True)
        v["sub_removed"] = (dlg._remove_selected(), dlg.status.text())
        v["sub_undone"] = (dlg.undo_remove(), dlg.status.text())
        dlg.close()
        v["subs_after_undo"] = [s.url for s in w.subs.items]
        v["subs_json_same"] = json.loads(subscriptions_file().read_text("utf-8")) == json.loads(subs_before)
        v["bak"] = [s["url"] for s in json.loads((app_dir() / "subscriptions.json.bak").read_text("utf-8"))]
        # an Instagram profile refused to visitors on its first page: 需要登录, error_reason 'anon_refused'
        (refused,) = self.paste([ig(REFUSED_USER)])
        v["refused"] = (refused.status, refused.error_reason, refused.message, MS.login_kind(refused))
        # an X profile while X is paused: it waits
        (xtask,) = self.paste([xp(X_P)], settle=False)
        pump(lambda: cells(w).get(xp(X_P), ("", ""))[1] == "已暂停本平台", 10)            # (the 1 s refresh)
        v["x_waiting"] = (xtask.status, cells(w).get(xp(X_P)))
        # 批量D: a B站 video removed from the main list while it downloads, Instagram posts that need a login (the
        # breaker holds Instagram in this batch after 5), an X profile (X is paused)
        v["d_ig"] = self.ig.posts([f"OGD{i:04d}" for i in range(6)], gated=True)
        d_lines = [bv(vids[3]), bv(vids[4]), xp(X_D)] + v["d_ig"]
        bid_d = self.bulk_import(BATCH_D, d_lines)
        assert pump(lambda: Path(v["hold_d"] + ".waiting").exists(), 60), batches(store)
        row = task_of(w, bv(vids[3]))
        assert pump(lambda: row.status == "running", 30), (row.status, row.message)
        v["removed"] = w._delete_tasks([row])
        held_sql = "SELECT url,status,hold FROM bulk_items WHERE batch_id=? AND hold<>'' ORDER BY id"
        assert pump(lambda: db_rows(store.path, held_sql, (bid_d,)) == [(bv(vids[3]), "pending", "user_removed")],
                    60), db_rows(store.path, "SELECT url,status,hold FROM bulk_items WHERE batch_id=?", (bid_d,))
        assert pump(lambda: "instagram" in store.platform_holds(bid_d).get(bid_d, {}), 120), batches(store)
        assert pump(lambda: not store.counts(bid_d).get("claimed"), 60), batches(store)
        pump(lambda: False, 1.0)
        v["d_rows"] = db_rows(store.path, "SELECT url,platform,status,hold FROM bulk_items WHERE batch_id=? "
                                          "ORDER BY id", (bid_d,))
        v["d_holds"] = store.platform_holds(bid_d)
        v["breaker_notices"] = [n for n in history(w) if n.startswith("Instagram 需要登录")]
        # 批量E: X profiles only, while X is paused (they wait in the bulk queue)
        bid_e = self.bulk_import(BATCH_E, [xp(X_E1), xp(X_E2)])
        pump(lambda: False, 1.5)
        v["e_counts"] = {k: n for k, n in store.counts(bid_e).items() if n}
        # the theme folder (what v0.16 writes at its start for its style sheet's pictures)
        mp.setattr(theme, "_asset_root", None)
        theme.apply(w.s.theme)
        v["theme_files"] = sorted(p.name for p in (app_dir() / "theme").iterdir())
        # what the list shows now
        v["cells"] = cells(w)
        v["tasks"] = {t.spec.url: (t.status, t.error_reason, t.priority) for t in w.sched.tasks.values()}
        v["lib"] = lib_state(w.library)
        v["batches"] = batches(store)
        v["summary"] = store.summary()
        v["notices"] = history(w)
        self.stop()
        v["tasks_json"] = saved_tasks()
        v["settings_json"] = saved_settings()
        v["waits"] = json.loads(scheduler_state_file().read_text("utf-8"))
        db = app_dir() / "bulk_queue.db"
        v["daily"] = db_rows(db, "SELECT platform,day,n FROM bulk_daily ORDER BY platform")
        v["holds_db"] = db_rows(db, "SELECT b.name,h.platform,h.reason FROM bulk_platform_holds h "
                                    "JOIN bulk_batches b ON b.id=h.batch_id")
        v["batch_holds"] = db_rows(db, "SELECT name,status,hold FROM bulk_batches ORDER BY created_at")
        v["item_holds"] = db_rows(db, "SELECT b.name,i.url,i.status,i.hold FROM bulk_items i JOIN bulk_batches b "
                                      "ON b.id=i.batch_id WHERE i.hold<>''")
        v["snapshots"] = {r[0]: json.loads(r[1]) for r in db_rows(
            db, "SELECT url,snapshot FROM bulk_items WHERE snapshot IS NOT NULL AND status='pending'")}
        v["files"] = tree(self.out)
        v["fetched"] = self.ig.fetched()
        v["ui_state"] = (app_dir() / "ui_state.ini").read_text("utf-8") if (app_dir() / "ui_state.ini").exists() \
            else ""
        # one more start, quit at once (the user goes back to v0.15 right away): 批量D / 批量E held at the start
        w = self.start()
        pump(lambda: False, 1.0)
        v["restart_held"] = {next(b["name"] for b in w._bulk_store.list_batches(100) if b["id"] == k): n
                             for k, n in w._bulk_held.items()}
        v["restart_notices"] = history(w)
        v["restart_paused"] = bool(w.sched.paused)
        self.stop()
        v["restart_batch_holds"] = db_rows(db, "SELECT name,status,hold FROM bulk_batches ORDER BY created_at")
        self.o["v016"] = v

    # ---------------------------------------------------------------- U2: back to v0.15
    def phase_v015_back(self) -> None:
        v, b = self.o["v016"], {}
        Path(v["hold_d"]).write_text("go", "utf-8")         # (the removed video can download now)
        self.site.data["hold"] = {}
        self.site.save()
        b["settings_json_before"] = saved_settings()
        b["files_before"] = tree(self.out)
        b["theme_before"] = sorted(p.name for p in (app_dir() / "theme").iterdir())
        b["ui_state_before"] = (app_dir() / "ui_state.ini").read_text("utf-8")
        steps = [{"op": "tasks_view"},
                 {"op": "state"},
                 {"op": "settings", "keys": ["limits", "check_updates", "health_probe", "proxy_policy"]},
                 {"op": "subs_window"},
                 {"op": "queue", "paused": False},             # 继续队列 (the restored queue waits for it)
                 {"op": "wait", "urls": [xp(X_P)]},
                 {"op": "update", "all": True},
                 {"op": "bulk_window", "select": BATCH_B, "pages": 1},
                 {"op": "queue", "paused": True},
                 {"op": "bulk_window", "select": BATCH_D, "click": "resume_btn"},
                 {"op": "bulk_wait", "name": BATCH_D, "counts": {"claimed": 2}},     # (one claim takes them all)
                 {"op": "tasks_view"},
                 {"op": "queue", "paused": False},
                 {"op": "bulk_wait", "name": BATCH_D, "no_claims": True, "counts": {"done": 3}},
                 # 批量E: 恢复批次 (the queue paused: its rows only wait in the list), then 暂停批次 by hand
                 {"op": "queue", "paused": True},
                 {"op": "bulk_action", "name": BATCH_E, "action": "resume"},
                 {"op": "bulk_wait", "name": BATCH_E, "counts": {"claimed": 2}},
                 {"op": "bulk_action", "name": BATCH_E, "action": "pause"},
                 {"op": "bulk_wait", "name": BATCH_E, "no_claims": True, "counts": {"pending": 2}},
                 {"op": "queue", "paused": False},
                 {"op": "maintenance"},
                 {"op": "paste", "urls": [ig(NEW_USER)]},        # (开始下载 saves settings.json)
                 {"op": "settings", "keys": ["limits", "check_updates", "health_probe", "proxy_policy"]},
                 {"op": "files"},
                 {"op": "tasks_view"},
                 {"op": "state"}]
        b["res"] = self.run_v015(steps, "v015_back")
        b["settings_json"] = saved_settings()
        b["tasks_json"] = saved_tasks()
        b["waits"] = json.loads(scheduler_state_file().read_text("utf-8"))
        db = app_dir() / "bulk_queue.db"
        b["daily"] = db_rows(db, "SELECT platform,day,n FROM bulk_daily ORDER BY platform")
        b["holds_db"] = db_rows(db, "SELECT b.name,h.platform,h.reason FROM bulk_platform_holds h "
                                    "JOIN bulk_batches b ON b.id=h.batch_id")
        b["batch_holds"] = db_rows(db, "SELECT name,status,hold FROM bulk_batches ORDER BY created_at")
        b["item_holds"] = db_rows(db, "SELECT b.name,i.url,i.status,i.hold FROM bulk_items i JOIN bulk_batches b "
                                      "ON b.id=i.batch_id WHERE i.hold<>''")
        b["theme_after"] = sorted(p.name for p in (app_dir() / "theme").iterdir())
        b["files"] = tree(self.out)
        b["fetched"] = self.ig.fetched()
        b["ui_state"] = (app_dir() / "ui_state.ini").read_text("utf-8") if (app_dir() / "ui_state.ini").exists() \
            else ""
        self.o["v015_back"] = b

    # ---------------------------------------------------------------- U3: v0.16 again
    def phase_u3(self) -> None:
        mp, f = self.mp, {}
        loaded = Settings.load()
        f["load_errors"] = list(loaded.load_errors)
        f["settings"] = loaded
        mp.setattr(MS, "HINT_RETRY_MS", 100)
        w = self.start()
        store = w._bulk_store
        f["paused_at_start"] = bool(w.sched.paused)
        f["hint_shown"] = pump(lambda: hint_told(w), 20)
        f["notices_at_start"] = history(w)
        f["held_at_start"] = dict(w._bulk_held)
        f["pauses"] = w.sched.paused_platforms()
        f["tasks"] = {t.spec.url: (t.status, t.error_reason, t.priority, bool(t.incomplete), t.ok)
                      for t in w.sched.tasks.values()}
        f["display"] = {t.spec.url: TD.label(t) for t in w.sched.tasks.values()}
        f["cells"] = cells(w)
        f["subs"] = subs_of(w)
        f["lib_at_start"] = lib_state(w.library)
        f["batches_at_start"] = batches(store)
        f["summary_at_start"] = store.summary()
        f["fetched_before"] = self.ig.fetched()
        f["files_before"] = tree(self.out)
        f["login_kind"] = MS.login_kind(task_of(w, ig(REFUSED_USER)))
        # 设置 shows Instagram 节奏 on again: the user turns it off once more (as in U1)
        seen: dict = {}

        def pacing_off(dlg):
            seen.update(mode=dlg.ig_mode.currentData(), kernel=dlg.auto_update_kernel.isChecked(),
                        mine=dlg.my_mode.currentData())
            dlg.ig_mode.setCurrentIndex(dlg.ig_mode.findData("off"))
        edit_settings(w, mp, "general", pacing_off)
        f["dialog"] = dict(seen)
        # 继续队列 and the automatic update: nothing new anywhere, nothing fetched again
        w._set_paused(False)
        pump(lambda: False, 1.0)
        f["batches_after_resume"] = batches(store)
        upd = self.update(list(w.subs.items))
        f["update"] = {u_: (t.status, t.ok, t.skip, t.message) for u_, t in upd.items()}
        pump(lambda: False, 1.0)
        f["batches_after_update"] = batches(store)
        # 批量D's failed Instagram rows: 重试失败 in 批量管理 puts them back - the breaker's hold of v0.16 (which
        # v0.15 ignored) still holds them
        bid_d = next(b["id"] for b in store.list_batches(100) if b["name"] == BATCH_D)
        dlg = w._open_bulk()
        dlg.select_batch(bid_d)
        assert dlg.wait_idle(20)
        f["d_view"] = {"summary": dlg.summary.text()}
        w._bulk_action(bid_d, "retry", "instagram")
        assert pump(lambda: not store.counts(bid_d).get("failed"), 30), batches(store)
        pump(lambda: False, 1.5)
        f["d_after_retry"] = {k: n for k, n in store.counts(bid_d).items() if n}
        f["d_platforms"] = store.platform_counts(bid_d)
        f["d_holds"] = store.platform_holds(bid_d)
        f["claimed_ig"] = [t.spec.url for t in w.sched.tasks.values() if w._bulk_owns(t.id)]
        f["fetched_after"] = self.ig.fetched()
        f["files_after"] = tree(self.out)
        f["lib_after"] = lib_state(w.library)
        f["notices"] = history(w)
        self.stop()
        f["daily"] = db_rows(app_dir() / "bulk_queue.db", "SELECT platform,day,n FROM bulk_daily ORDER BY platform")
        f["settings_json"] = saved_settings()
        self.o["u3"] = f


@pytest.fixture(scope="module")
def flow(app):
    base = Path(tempfile.gettempdir()) / "og-upgrade"
    base.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="pytest_", dir=base))
    src = D.v015_source(root / "v015")
    if src is None:
        shutil.rmtree(root, ignore_errors=True)
        pytest.skip(f"v0.15.0 (git commit {D.V015_COMMIT[:7]}) is not available here")
    mp = pytest.MonkeyPatch()
    accounts._reset_for_tests()
    f = Flow(root, mp, src)
    try:
        yield f
    finally:
        if os.environ.get("OG_UPG_DUMP"):
            Path(os.environ["OG_UPG_DUMP"]).write_text(json.dumps(f.o, ensure_ascii=False, indent=1, default=str),
                                                       "utf-8")
        try:
            f.close()
        finally:
            mp.undo()
            theme.apply(getattr(theme, "_requested", "system") or "system")   # (the pictures out of this %APPDATA%)
            accounts._reset_for_tests()
            assert SITES.refused(f.netlog) == [], "a worker child tried to reach the network"
            if not os.environ.get("OG_UPG_KEEP"):
                shutil.rmtree(root, ignore_errors=True)


# ====================================================================== U1
def test_u1_upgrade_from_real_v015_data(flow):
    flow.ensure("u1")
    o, u, out = flow.o["v015"], flow.o["u1"], flow.out
    v15 = {t["url"]: t for t in o["state"]["tasks"]}
    # ---- what v0.15 left (its own formats)
    assert [(v15[ig(x)]["status"], v15[ig(x)]["ok"], v15[ig(x)]["incomplete"])
            for x in (A_USER, B_USER, CUT_USER, GONE_USER, WAIT_USER, PAUSE_USER)] == \
        [(DONE, 5, False), (DONE, 4, True), (DONE, 3, True), (FAILED, 0, False), (QUEUED, 0, False), (PAUSED, 0, False)]
    assert v15[ig(GONE_USER)]["message"] == GONE_TEXT
    assert all(v15[ig(x)]["message"].startswith("不完整：完成：") for x in (B_USER, CUT_USER))
    assert all((out / "instagram" / x / INCOMPLETE_FILE).is_file() for x in (B_USER, CUT_USER)), "v0.15's cut markers"
    cool = o["waits"]["cooldown_until"]["instagram"]
    assert cool > o["exit_at"], (o["waits"], o["exit_at"])
    assert {b["name"]: (b["status"], {k: n for k, n in b["counts"].items() if n}) for b in o["state"]["batches"]} == {
        BATCH_A: ("ready", {"claimed": 3, "done": 2, "leased": 3}), BATCH_B: ("paused", {"pending": 120}),
        BATCH_C: ("complete", {"done": 3})}
    running = [t for t in o["state"]["tasks"] if t["bulk"]]
    assert sorted((t["url"], t["status"]) for t in running) == sorted(
        [(x, QUEUED) for x in o["a_ig"]] + [(bv(o["bulk_vids"][1]), "running")]), "批量A at v0.15's exit"
    assert not any(o["schema_before"].values()), o["schema_before"]
    # ---- v0.16 reads v0.15's settings.json without a note: v0.15's values, the new keys at their defaults
    s = u["settings"]
    assert u["load_errors"] == [] and not [n for n in u["notices"] if "设置文件有误" in n], u["notices"]
    assert s.out_dir == str(out) and {k: s.limits[k] for k in V015_LIMITS} == V015_LIMITS
    assert {k: s.proxy_policy[k] for k in V015_PROXY} == V015_PROXY and s.proxy_custom["instagram"] == V015_PROXY_URL
    assert {s.sleep[key] for key in o["settings"]["sleep"]} == {0.0}
    assert (s.check_updates, s.health_probe) == (False, True)
    assert (s.my_platforms, s.health_probe_scope, s.paused_platforms, s.ig_pacing) == \
        ("auto", "mine", {}, SET.DEFAULT_IG_PACING)
    assert (s.auto_update_kernel, s.bulk_pacing, s.bulk_breaker, s.bulk_resume_on_start, s.last_seen_version) == \
        (False, SET.DEFAULT_BULK_PACING, SET.DEFAULT_BULK_BREAKER, False, ""), "自动更新内核 = v0.15's 检查更新 (off)"
    assert u["dialog"] == {"check_updates": False, "auto_kernel": False, "my_mode": "auto", "probe": "mine",
                           "ig_mode": "on", "limits": {"instagram": 1, "x": 1, "bilibili": 2, "weibo": 2},
                           "proxy": {"instagram": "custom", "weibo": "direct"}}
    # ... settings.json keeps every v0.15 key and value (the start's one save - the hint's - adds the new keys)
    before, after = o["settings_json"], legacy_document(u["settings_json_after_start"], expected='')
    # (v0.17, declared: the per-platform tables also gain the keys of the platforms added since - nothing else)
    from tests.test_v016_pins import settings_up_problems

    assert settings_up_problems(before, after) == []
    assert sorted(set(after) - set(before)) == sorted(V016_KEYS)
    defaults = legacy_table_defaults(json.loads(json.dumps(dataclasses.asdict(Settings()))))
    assert {k: after[k] for k in V016_KEYS} == dict({k: defaults[k] for k in V016_KEYS}, auto_update_kernel=False,
                                                    last_seen_version=__version__)
    # ---- every task as v0.15 left it; the cut listings show 不完整, the queued one what it waits for
    mine = {t["spec"]["url"]: t for t in o["tasks_json"]}           # (what v0.15 saved at its exit)
    assert set(u["tasks"]) == set(mine) == {url for url, t in v15.items() if not t["bulk"]}
    for url, t in mine.items():
        assert u["tasks"][url] == (t["status"], t["message"], t["priority"], t["incomplete"], t["ok"]), url
    assert u["display"][ig(B_USER)] == u["display"][ig(CUT_USER)] == "不完整"
    assert (u["cells"][ig(B_USER)], u["cells"][ig(CUT_USER)]) == (("不完整", "新下载 4，已存在 0"),
                                                                ("不完整", "新下载 3，已存在 0"))
    assert (u["cells"][ig(GONE_USER)], u["cells"][ig(PAUSE_USER)][0]) == (("失败", GONE_TEXT), "已暂停")
    assert u["cells"][ig(WAIT_USER)][0] == "排队中" and u["cells"][ig(WAIT_USER)][1].startswith("冷却至 "), u["cells"]
    assert u["paused_at_start"], "a visible start with a queued task: the queue waits for 继续队列 (as in v0.15)"
    # ... the cooldown v0.15 started, taken over and written again at once
    assert u["cooldown_at_start"]["instagram"] == cool and tuple(u["states"]["instagram"]) == ("cooldown", cool)
    assert u["waits_rewritten"]["cooldown_until"] == {"instagram": cool} == u["waits_at_exit"]["cooldown_until"]
    # ---- the subscriptions and the library as v0.15 left them; subscriptions.json untouched
    v15_subs = {d["url"]: d for d in o["state"]["subs"]}
    now_subs = {d["url"]: d for d in u["subs"]}
    assert list(now_subs) == list(v15_subs) == [ig(A_USER), ig(B_USER), SUB_BILI]
    for url, d in v15_subs.items():
        assert {k: now_subs[url].get(k) for k in d} == d, url
    assert u["subs_json_before"] == u["subs_json_after"]
    assert u["lib"] == posts_of(o["state"]) and len(u["lib"]) == 22
    # ---- the bulk queue: the schema upgraded on the bulk thread; the running batch held, with its notice
    assert u["schema_threads"] == ["bulk-queue"] and u["gui_thread"] not in u["schema_threads"]
    assert u["batches"] == {BATCH_A: ("paused", {"pending": 3, "done": 2}), BATCH_B: ("paused", {"pending": 120}),
                            BATCH_C: ("complete", {"done": 3})}
    bid_a = next(b["id"] for b in o["state"]["batches"] if b["name"] == BATCH_A)
    assert u["held"] == {bid_a: 3} and [tuple(x) for x in u["startup_held"]] == [(bid_a, 3)]
    assert HELD_NOTICE.format(n=3) in u["notices"], u["notices"]
    # ---- the one-time 「我使用的平台」 hint, and 设置 → 常规 from its 「去设置」
    assert u["hint_shown"] and u["hint_actions"] == [MS.ACTION_MY_PLATFORMS]
    from cozone.core.platforms import ADDED         # (v0.17: the platforms added since are hidden until used)

    assert MS.MY_PLATFORMS_HINT.format(names="Instagram、X / Twitter、哔哩哔哩",
                                       hidden=6 + len(ADDED)) in u["notices"]
    assert u["settings_tab"] == "常规"
    e = legacy_document(u["settings_json_after_edit"], expected='')
    assert (e["auto_update_kernel"], e["check_updates"], e["my_platforms"], e["ig_pacing"]["mode"]) == \
        (True, False, ["instagram", "bilibili"], "off")
    assert (e["last_seen_version"], e["health_probe_scope"]) == (__version__, "mine")
    assert settings_up_problems(before, e) == [], "设置's 保存 changed nothing else"


def test_u1_the_cooldown_notice_promises_no_start_while_the_queue_waits(flow):
    """At a visible start the restored queue waits for 「继续队列」 (恢复了 N 个未完成的任务，队列已暂停): the cooldown
    notice taken over from v0.15 must not tell the user that the queued tasks start by themselves when it ends."""
    flow.ensure("u1")
    u = flow.o["u1"]
    cool = [n for n in u["notices"] if n.startswith("Instagram 暂时限流，冷却到")]
    assert u["paused_at_start"] and len(cool) == 1, u["notices"]
    assert "；队列处于暂停状态：点「继续队列」后，排队的" in cool[0] and "；排队的" not in cool[0], cool[0]


# ====================================================================== U2
def test_u2_rollback_to_v015_keeps_the_old_data_and_pins_what_it_does_with_v016s(flow):
    flow.ensure("v015_back")
    o, v, b = flow.o["v015"], flow.o["v016"], flow.o["v015_back"]
    res, vids = b["res"], o["bulk_vids"]
    # ---- what v0.16 made (its own formats)
    assert v["pauses"]["x"]["reason"] == "user" and v["pauses_json"] == v["pauses"] == \
        v["settings_json"]["paused_platforms"]
    assert v["x_waiting"] == (QUEUED, ("排队中", "已暂停本平台"))
    assert v["wait_task"][:2] == (DONE, 3) and v["batches"][BATCH_A] == ("complete", {"done": 5})
    upd = v["update"]
    assert (upd[ig(A_USER)][:2], upd[ig(B_USER)][:2], upd[SUB_BILI][:2]) == ((DONE, 2), (DONE, 4), (DONE, 0))
    assert FULL_SCAN in v["beta_log"], "v0.15's cut marker taken over: one full scan"
    assert v["sub_removed"] == (1, "已移除 1 个订阅（移除前的列表已备份到 subscriptions.json.bak）")
    assert v["sub_undone"] == (1, "已撤销：1 个订阅回到列表") and v["subs_json_same"]
    assert v["subs_after_undo"] == v["bak"] == [ig(A_USER), ig(B_USER), SUB_BILI]
    assert v["refused"][:2] == (NEED_LOGIN, "anon_refused") and v["refused"][3] == "anon"
    assert [t["spec"]["url"] for t in v["tasks_json"] if t.get("error_reason")] == [ig(REFUSED_USER)]
    # ... the bulk queue: a row taken out of the main list (held), the breaker's hold, the daily count
    assert v["removed"] == 1 and DELETED_BULK_TEXT in v["notices"], v["notices"]
    d_rows = [tuple(r) for r in v["d_rows"]]
    assert d_rows[:3] == [(bv(vids[3]), "bilibili", "pending", "user_removed"), (bv(vids[4]), "bilibili", "done", ""),
                          (xp(X_D), "x", "pending", "")]
    assert d_rows[3:8] == [(x, "instagram", "failed", "") for x in v["d_ig"][:5]], d_rows
    # (the 6th post: admitted while the 5th ran, it is stopped and held by the breaker - unless it was done first)
    six = d_rows[8]
    assert six[:2] == (v["d_ig"][5], "instagram") and six[2:] in (("pending", ""), ("failed", "")), six
    assert v["breaker_notices"] == ["Instagram 需要登录：这批（批量D）的后续链接已暂停"]
    assert [tuple(r) for r in v["holds_db"]] == [(BATCH_D, "instagram", "need_login")]
    daily = [(p, n) for p, _day, n in v["daily"]]
    assert daily in ([("instagram", 7)], [("instagram", 8)]), "批量A's 2 posts + 批量D's 5 (or 6)"
    assert v["e_counts"] == {"pending": 2}, "X is paused: 批量E waits in the bulk queue"
    assert v["theme_files"] and all(n.endswith(".svg") for n in v["theme_files"])
    snap = v["snapshots"][bv(vids[3])]
    assert (snap["priority"], snap["status"], snap["bulk_user_paused"]) == (20, PAUSED, False)
    # ... one more start, quit at once: 批量D and 批量E held at the start
    pending_d = 2 + int(six[2] == "pending")  # the two fixed pending rows, plus the already-verified sixth IG row
    assert v["restart_held"] == {BATCH_D: pending_d, BATCH_E: 2} \
        and HELD_NOTICE.format(n=pending_d + 2) in v["restart_notices"]
    assert [tuple(r) for r in v["restart_batch_holds"]][-2:] == [(BATCH_D, PAUSED, "startup"),
                                                                 (BATCH_E, PAUSED, "startup")]
    # ---- v0.15 starts on it: no crash, no note; the batches v0.16 held are plain paused batches (no notice)
    assert res["load_errors"] == [] and not [n for n in res["notices"] if "设置文件有误" in n], res["notices"]
    view = runs(res, "tasks_view")
    assert view[0]["status_bar"] == "恢复了 1 个未完成的任务，队列已暂停，点工具栏「继续队列」开始下载"
    assert not [n for n in res["notices"] if "批量队列" in n], res["notices"]
    rows0 = {r["url"]: r for r in view[0]["rows"]}
    assert rows0[ig(CUT_USER)]["cells"][3:] == ["完成", "1.0", "3/3", "不完整：完成：新下载 3，已存在 0"]
    assert rows0[ig(REFUSED_USER)]["cells"][3] == "需要登录" and rows0[ig(GONE_USER)]["cells"][3] == "失败"
    assert (rows0[xp(X_P)]["status"], rows0[xp(X_P)]["cells"][6]) == (QUEUED, ""), "v0.15 knows no platform pause"
    states0 = {x["name"]: x["status"] for x in res["states"][0]["batches"]}
    assert (states0[BATCH_D], states0[BATCH_E]) == (PAUSED, PAUSED)
    # ---- the X pause is not honoured: the X profile that waited for 继续本平台 runs at 继续队列
    (xw,) = runs(res, "wait")[0]["tasks"]
    assert (xw["status"], xw["ok"]) == (DONE, 2)
    # ---- the 订阅 window; an update batch: nothing new, nothing downloaded twice
    (subs_w,) = runs(res, "subs_window")
    assert [r[2] for r in subs_w["rows"]] == [A_USER, B_USER, UP_SUB] and "全部更新" in subs_w["buttons"]
    (upd15,) = runs(res, "update")
    assert {t["url"]: (t["status"], t["ok"]) for t in upd15["tasks"]} == {
        ig(A_USER): (DONE, 0), ig(B_USER): (DONE, 0), SUB_BILI: (DONE, 0)}
    assert upd15["notices"][-1] == "当天自动更新 1 批，均无新内容"
    # ---- 批量管理: page 2 of the 120 rows; 恢复批次 of 批量D: v0.15 claims the rows v0.16 held
    bw = runs(res, "bulk_window")
    assert bw[0]["pages"][0]["page"] == "第 2 / 2 页 · 101–120 / 120 条" and len(bw[0]["pages"][0]["items"]) == 20
    shown = {r[0]: r[1] for r in bw[0]["open"]["batches"]}
    assert (shown[BATCH_D], shown[BATCH_E], shown[BATCH_A]) == ("已暂停", "已暂停", "已结束")
    assert bw[1]["clicked"] == ["恢复批次", True] and not bw[1]["boxes"]
    resident = {r["url"]: r for r in view[1]["rows"] if r["bulk"]}
    assert set(resident) == {bv(vids[3]), xp(X_D)} | ({v["d_ig"][5]} if six[2] == "pending" else set()), sorted(resident)
    rm = resident[bv(vids[3])]
    assert (rm["status"], rm["priority"], rm["auto"], rm["message"], rm["status_tip"]) == \
        (QUEUED, 20, True, "批量任务已重新排队", V015_AUTO_TIP), "a v0.16 bulk row shows as 订阅自动更新"
    assert not resident[xp(X_D)]["auto"] and not any(r["auto"] for u_, r in resident.items() if u_ in v["d_ig"]), \
        "(no v0.16 snapshot)"
    d_end = {r["url"]: r["status"] for r in runs(res, "bulk_wait")[1]["rows"]}
    assert (d_end[bv(vids[3])], d_end[xp(X_D)], d_end[v["d_ig"][5]]) == ("done", "done", "failed")
    assert [(r["name"], r["action"], r["status"]) for r in runs(res, "bulk_action")] == [
        (BATCH_E, "resume", "ready"), (BATCH_E, "pause", PAUSED)]
    # ---- 维护: nothing of v0.16's is offered for cleanup
    (mt,) = runs(res, "maintenance")
    assert all(not items for items in mt["plan"].values()), mt["plan"]
    assert {r[0] for r in mt["usage_text"]} == {"Instagram", "X / Twitter", "哔哩哔哩"}
    # ---- what v0.15 keeps and drops
    # settings.json: as v0.16 left it until v0.15 saves (开始下载 here), then without the 9 C12 keys, the rest as it
    # was; the one declared .19 help key is checked and projected separately below.
    assert b["settings_json_before"] == v["settings_json"]
    s15 = legacy_table_defaults(b["settings_json"])
    current = legacy_document(v["settings_json"], expected='')
    assert sorted(set(current) - set(s15)) == sorted(V016_KEYS) and not set(s15) - set(current)
    assert {k: current[k] for k in s15} == s15
    first, last = runs(res, "settings")
    assert first["errors"] == last["errors"] == [] and first["values"] == last["values"]
    # tasks.json: no error_reason any more; a task both lists have is the same otherwise
    assert not [t for t in b["tasks_json"] if "error_reason" in t]
    old = {t["spec"]["id"]: t for t in v["tasks_json"]}
    for t in b["tasks_json"]:
        if t["spec"]["id"] in old and t["spec"]["url"] != xp(X_P):
            want = {k: x for k, x in old[t["spec"]["id"]].items() if k != "error_reason"}
            assert t == want, t["spec"]["url"]
    # bulk_queue.db: the hold columns and tables as v0.16 left them (v0.15 neither honours nor clears them)
    assert [tuple(r) for r in b["holds_db"]] == [(BATCH_D, "instagram", "need_login")]
    assert [tuple(r) for r in b["item_holds"]] == [(BATCH_D, bv(vids[3]), "done", "user_removed")]
    assert [(p, n) for p, _day, n in b["daily"]] == daily, "v0.15's Instagram starts are not counted"
    holds = {r[0]: (r[1], r[2]) for r in b["batch_holds"]}
    assert (holds[BATCH_D], holds[BATCH_E]) == (("complete", "startup"), (PAUSED, "startup"))
    # the theme folder, subscriptions.json.bak and v0.16's ui_state.ini keys: left as they are
    (files15,) = runs(res, "files")
    assert "subscriptions.json.bak" in files15["names"] and "theme/check.svg" in files15["names"]
    assert b["theme_after"] == b["theme_before"] == v["theme_files"]
    assert b["ui_state"] == b["ui_state_before"] and "[bulk]" in b["ui_state"]
    # nothing fetched twice: v0.15 fetched og_new's posts only
    assert b["fetched"][:len(v["fetched"])] == v["fetched"]
    assert sorted(b["fetched"][len(v["fetched"]):]) == sorted(D.media_url(c) for c in o["new"])


# ====================================================================== U3
def test_u3_forward_again_downloads_nothing_twice_and_takes_over_what_v015_wrote(flow):
    flow.ensure("u3")
    b, f = flow.o["v015_back"], flow.o["u3"]
    v15 = b["res"]["states"][-1]
    # ---- v0.15's settings.json: no note; the C12 keys v0.15 dropped are back at their defaults (the rollback's loss)
    s = f["settings"]
    assert f["load_errors"] == []
    assert (s.my_platforms, s.paused_platforms, s.ig_pacing, s.bulk_pacing, s.last_seen_version) == \
        ("auto", {}, SET.DEFAULT_IG_PACING, SET.DEFAULT_BULK_PACING, "")
    assert (s.auto_update_kernel, s.check_updates, s.health_probe_scope) == (False, False, "mine"), \
        "自动更新内核 takes 检查更新's value again"
    assert f["dialog"] == {"mode": "on", "kernel": False, "mine": "auto"}
    assert f["pauses"] == {}, "the pause of X is gone"
    assert f["hint_shown"], "the one-time hint comes again (last_seen_version was dropped)"
    # ---- what v0.15 wrote meanwhile, taken over
    t = f["tasks"]
    mine = {x["url"]: x for x in v15["tasks"] if not x["bulk"]}
    assert set(t) == set(mine)
    for url, x in mine.items():
        assert (t[url][0], t[url][2], t[url][3], t[url][4]) == (x["status"], x["priority"], x["incomplete"], x["ok"]), \
            url
    assert (t[ig(NEW_USER)][0], t[ig(NEW_USER)][4], t[xp(X_P)][0]) == (DONE, 3, DONE)
    assert t[ig(REFUSED_USER)][:2] == (NEED_LOGIN, "") and f["login_kind"] == "login", \
        "error_reason did not survive v0.15's tasks.json: 匿名访问受限 reads as a plain 需要登录"
    assert f["display"][ig(CUT_USER)] == f["display"][xp(X_P)] == "不完整"
    v15_subs = {d["url"]: d for d in v15["subs"]}
    now = {d["url"]: d for d in f["subs"]}
    assert list(now) == list(v15_subs)
    for url, d in v15_subs.items():
        assert {k: now[url].get(k) for k in d} == d, url
    posts = posts_of(v15)
    assert {k: x for k, x in f["lib_at_start"].items() if k in posts} == posts and set(posts) <= set(f["lib_at_start"])
    # ---- nothing downloaded twice: no media link served twice in the whole story; this update fetched nothing
    fetched = f["fetched_after"]
    assert len(fetched) == len(set(fetched)) == 27 and f["fetched_before"] == fetched
    assert f["update"] == {ig(A_USER): (DONE, 0, 7, "完成：新下载 0，已存在 7"),
                           ig(B_USER): (DONE, 0, 8, "完成：新下载 0，已存在 8"),
                           SUB_BILI: (DONE, 0, 3, "完成：新下载 0，已存在 3")}
    old_media = {k: n for k, n in f["files_before"].items() if k.split("/")[0] in ("instagram", "bilibili")}
    assert {k: n for k, n in f["files_after"].items() if k.split("/")[0] in ("instagram", "bilibili")} == old_media
    # ---- the bulk holds v0.15 ignored
    # 批量D: the breaker's hold is still there - 重试失败 puts its 6 Instagram rows back and they wait (需登录)
    bid_d = next(x["id"] for x in v15["batches"] if x["name"] == BATCH_D)
    assert f["batches_at_start"][BATCH_D] == ("complete", {"done": 3, "failed": 6})
    assert f["d_after_retry"] == {"pending": 6, "done": 3} and f["claimed_ig"] == []
    assert f["d_platforms"]["instagram"] == {"pending": 6, "held": 6} and f["d_holds"] == {
        bid_d: {"instagram": ["need_login"]}}
    # the daily count: v0.16's starts only
    assert [(p, n) for p, _day, n in f["daily"]] == [(p, n) for p, _day, n in b["daily"]]
    assert f["batches_at_start"][BATCH_B] == (PAUSED, {"pending": 120}), "the user's own paused batch stays"


def test_u3_a_batch_paused_by_hand_in_v015_stays_paused(flow):
    """批量E was held at a v0.16 start, then 恢复批次 and 暂停批次 by hand in v0.15 - whose bulk queue never touches the
    hold column, so it still says 'startup'.  Back in v0.16 it is the user's own paused batch: no 「继续批量下载」
    notice, and 继续队列 leaves it paused."""
    flow.ensure("u3")
    f = flow.o["u3"]
    assert f["batches_at_start"][BATCH_E] == (PAUSED, {"pending": 2})
    told = [n for n in f["notices_at_start"] if n.startswith("上次没下完的批量任务")]
    assert f["held_at_start"] == {} and not told, (f["held_at_start"], f["notices_at_start"])
    assert f["batches_after_resume"][BATCH_E][0] == PAUSED, f["batches_after_resume"]
